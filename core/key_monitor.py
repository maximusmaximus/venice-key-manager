"""
Proactive Key Quota (>=10%) and Key Expiration Notification Monitor.

Monitors all Venice API keys, local vault keys, sub-keys, and Cloud DNS allocations for:
1. Quota consumption reaching >= 10% (with progressive milestones [10%, 50%, 80%, 100%]
   that automatically reset each new EPOCH / DAY / MONTH billing period).
2. Keys set to expire (immediate notification when an expiration timestamp is configured,
   plus progressive countdown reminders at <= 7d, <= 24h, <= 1h, and EXPIRED).
All secrets and raw tokens are strictly redacted from outputs and notifications.
"""

from datetime import datetime, timezone
import time
from typing import Any, Dict, List, Optional, Tuple

from core.vault import KeyVault
from core.venice_client import VeniceClient


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _parse_utc_iso(value: Any) -> Optional[datetime]:
    """Parses ISO-8601 UTC timestamp strings into timezone-aware UTC datetime objects."""
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass
    clean = s.split("+")[0].rstrip("Z")
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(clean, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _human_countdown(seconds_remaining: float) -> str:
    if seconds_remaining <= 0:
        ago = abs(int(seconds_remaining))
        if ago < 3600:
            return f"EXPIRED ({max(1, ago // 60)}m ago)"
        if ago < 86400:
            return f"EXPIRED ({ago // 3600}h ago)"
        return f"EXPIRED ({ago // 86400}d ago)"
    sec = int(seconds_remaining)
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{max(1, mins)}m"


def _mask_key_ref(k: Dict[str, Any]) -> str:
    last6 = str(k.get("last6Chars") or "").strip()
    if last6:
        return f"...{last6}"
    kid = str(k.get("id") or k.get("allocation_id") or "")
    if len(kid) >= 8:
        return f"{kid[:4]}..{kid[-4:]}"
    return kid or "key"


def _escape_tg_md(value: Any) -> str:
    """Safely strips/replaces legacy Telegram Markdown control chars outside backticks."""
    return str(value or "").replace("`", "'").replace("*", "").replace("_", "-")


def _quota_bar(pct: float, width: int = 8) -> str:
    clamped = max(0.0, min(100.0, float(pct or 0.0)))
    filled = int(round((clamped / 100.0) * width))
    return ("▓" * filled) + ("░" * (width - filled))


def _dedup_agent_tag(name: str, agent: str) -> str:
    if not agent or agent == "shared":
        return ""
    if agent.lower().replace("_", "-") in str(name or "").lower().replace("_", "-"):
        return ""
    return f" → `{agent}`"


EXPIRY_STAGE_ORDER = ["SET", "7D", "24H", "1H", "EXPIRED"]
EXPIRY_STAGE_LABELS = {
    "SET": "🗓️ Expiration Set",
    "7D": "⏳ Expires in <= 7 Days",
    "24H": "⚠️ Expires in <= 24 Hours",
    "1H": "🚨 Expires in <= 1 Hour",
    "EXPIRED": "🔴 Key Expired",
}


class KeyQuotaExpiryMonitor:
    PRIMARY_AGENT = "v3n15PE_bot"

    def __init__(self, vault: Optional[KeyVault] = None):
        self.vault = vault or KeyVault()

    def _get_read_only_client(self, caller_agent: str = PRIMARY_AGENT) -> Tuple[VeniceClient, str]:
        admin_key = (
            self.vault.get_venice_admin_key()
            or self.vault.get_venice_admin_key(caller_agent=caller_agent)
        )
        inf_key = self.vault.get_venice_inference_key()
        base_url = self.vault.data.get("venice", {}).get("base_url", "")
        return VeniceClient(admin_key=admin_key, inference_key=inf_key, base_url=base_url), admin_key

    @staticmethod
    def _quota_period_bucket(limit_period: str, now_dt: datetime) -> str:
        lp = str(limit_period or "MONTH").strip().upper()
        if lp in ("EPOCH", "DAY", "DAILY"):
            return f"{lp}:{now_dt.strftime('%Y-%m-%d')}"
        if lp in ("WEEK", "WEEKLY"):
            iso_yr, iso_wk, _ = now_dt.isocalendar()
            return f"{lp}:{iso_yr}-W{iso_wk:02d}"
        if lp in ("MONTH", "MONTHLY"):
            return f"{lp}:{now_dt.strftime('%Y-%m')}"
        return f"{lp}:LIFETIME"

    @staticmethod
    def _current_expiry_stage(seconds_remaining: float, notify_on_set: bool = True) -> Optional[str]:
        if seconds_remaining <= 0:
            return "EXPIRED"
        if seconds_remaining <= 3600:
            return "1H"
        if seconds_remaining <= 86400:
            return "24H"
        if seconds_remaining <= 7 * 86400:
            return "7D"
        if notify_on_set:
            return "SET"
        return None

    def evaluate(
        self,
        caller_agent: str = PRIMARY_AGENT,
        commit_state: bool = False,
        force_notify_all: bool = False,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Inspects all keys, sub-keys, and allocations for >=10% quota usage or expiration.
        When `commit_state=True`, updates deduplication state in vault so each milestone
        notifies once per period / expiry stage unless `force_notify_all=True`.
        """
        now_utc = now_dt or datetime.now(timezone.utc)
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)

        settings = self.vault.get_key_alert_settings()
        milestones: List[int] = settings.get("quota_milestones") or [10, 50, 80, 100]
        min_pct = float(settings.get("min_quota_pct", min(milestones) if milestones else 10.0))
        notify_on_set = bool(settings.get("notify_on_expiration_set", True))
        states = self.vault.get_key_alert_states()

        # Lazy import to share canonical project/agent inference logic without circular import
        from core.reporter import AgentInferenceReporter
        known_bots = self.vault.get_agent_bots() or {}

        # 1. Merge local + remote Venice API keys
        merged_keys: Dict[str, Dict[str, Any]] = {}
        for vk in self.vault.get_venice_keys() or []:
            kid = str(vk.get("id") or "")
            if kid:
                merged_keys[kid] = dict(vk, _kind="venice_key")

        client, admin_key = self._get_read_only_client(caller_agent=caller_agent)
        remote_synced = False
        if admin_key:
            remote_res = client.list_keys(admin_key=admin_key)
            if remote_res.get("success"):
                remote_synced = True
                for rk in remote_res.get("keys", []) or []:
                    kid = str(rk.get("id") or "")
                    if not kid:
                        continue
                    existing = merged_keys.get(kid, {})
                    combined = dict(existing)
                    combined.update(rk)
                    if existing.get("agent") and not combined.get("agent"):
                        combined["agent"] = existing["agent"]
                    combined["_kind"] = "venice_key"
                    merged_keys[kid] = combined

        # 2. Build unified candidate items (Venice keys + subkeys + expiring allocations)
        items: List[Dict[str, Any]] = []
        for kid, k in merged_keys.items():
            if str(k.get("status", "ACTIVE")).upper() == "REVOKED":
                continue
            limits_obj = k.get("consumptionLimits") or k.get("consumptionLimit") or {}
            limit_usd = _safe_float(limits_obj.get("usd"), 0.0)
            limit_diem = _safe_float(limits_obj.get("diem"), 0.0)
            period_usage = k.get("currentPeriodUsage") or {}
            used_usd = _safe_float(period_usage.get("usd"), 0.0)
            used_diem = _safe_float(period_usage.get("diem"), 0.0)
            used_7d_usd = _safe_float(((k.get("usage") or {}).get("trailingSevenDays") or {}).get("usd"), 0.0)

            currency = "USD"
            limit_val = limit_usd
            used_val = used_usd
            if limit_usd <= 0 and limit_diem > 0:
                currency = "DIEM"
                limit_val = limit_diem
                used_val = used_diem

            agent_name = AgentInferenceReporter.infer_agent_from_key(k, known_bots)
            items.append({
                "state_id": f"vkey:{kid}",
                "id": kid,
                "kind": "venice_key",
                "name": str(k.get("description") or "Unnamed Key"),
                "masked": _mask_key_ref(k),
                "agent": agent_name,
                "key_type": str(k.get("apiKeyType") or "INFERENCE").upper(),
                "limit_period": str(k.get("limitPeriod") or "MONTH").upper(),
                "currency": currency,
                "limit": round(limit_val, 4) if limit_val > 0 else None,
                "used": round(used_val, 4),
                "used_7d_usd": round(used_7d_usd, 4),
                "expires_at": k.get("expiresAt") or k.get("expires_at"),
            })

        for sk in self.vault.get_subkeys() or []:
            if str(sk.get("status", "ACTIVE")).upper() == "REVOKED":
                continue
            sk_id = str(sk.get("id") or sk.get("subkey_id") or "")
            if not sk_id:
                continue
            b_usd = _safe_float(sk.get("budget_usd"), 0.0)
            s_usd = _safe_float(sk.get("spent_usd") or sk.get("used_usd"), 0.0)
            items.append({
                "state_id": f"subkey:{sk_id}",
                "id": sk_id,
                "kind": "subkey",
                "name": str(sk.get("label") or sk.get("assigned_agent") or "Agent Sub-Key"),
                "masked": _mask_key_ref(sk),
                "agent": AgentInferenceReporter.canonical_agent_name(
                    sk.get("assigned_agent") or sk.get("target_agent") or "shared",
                    known_bots,
                ),
                "key_type": "SUBKEY",
                "limit_period": str(sk.get("limit_period") or "MONTH").upper(),
                "currency": "USD",
                "limit": round(b_usd, 4) if b_usd > 0 else None,
                "used": round(s_usd, 4),
                "used_7d_usd": round(s_usd, 4),
                "expires_at": sk.get("expires_at") or sk.get("expiresAt"),
            })

        for al in self.vault.get_allocations(include_secret=False) or []:
            if str(al.get("status", "ACTIVE")).upper() in ("REVOKED", "CANCELLED"):
                continue
            al_id = str(al.get("allocation_id") or al.get("id") or "")
            exp_at = al.get("expires_at") or al.get("expiresAt")
            if not al_id or not exp_at:
                continue
            tot_cnt = int(al.get("allocated_keys_count", 1) or 1)
            clm_cnt = int(al.get("claimed_keys_count", 0) or 0)
            items.append({
                "state_id": f"alloc:{al_id}",
                "id": al_id,
                "kind": "allocation",
                "name": str(al.get("label") or f"DNS Allocation ({al.get('target_agent', 'agent')})"),
                "masked": _mask_key_ref(al),
                "agent": AgentInferenceReporter.canonical_agent_name(
                    al.get("target_agent") or "shared",
                    known_bots,
                ),
                "key_type": "DNS_ALLOCATION",
                "limit_period": "LIFETIME",
                "currency": "KEYS",
                "limit": float(tot_cnt) if tot_cnt > 0 else None,
                "used": float(clm_cnt),
                "used_7d_usd": 0.0,
                "expires_at": exp_at,
            })

        quota_keys: List[Dict[str, Any]] = []
        expiring_keys: List[Dict[str, Any]] = []
        pending_notifications: List[Dict[str, Any]] = []
        next_states: Dict[str, Dict[str, Any]] = dict(states)

        for item in items:
            sid = item["state_id"]
            st = dict(next_states.get(sid) or {})

            # --- A. Quota Evaluation (>= 10% default) ---
            lim = item.get("limit")
            used = _safe_float(item.get("used"), 0.0)
            pct_used = round((used / lim) * 100.0, 1) if (lim and lim > 0) else 0.0
            period_bucket = self._quota_period_bucket(item["limit_period"], now_utc)

            if st.get("quota_period_bucket") != period_bucket:
                st["quota_period_bucket"] = period_bucket
                st["highest_quota_milestone"] = 0

            crossed_milestones = [m for m in milestones if pct_used >= float(m)]
            highest_crossed = max(crossed_milestones) if crossed_milestones else 0
            prev_notified_ms = int(st.get("highest_quota_milestone") or 0)

            if lim and lim > 0 and item["kind"] != "allocation" and pct_used >= min_pct:
                remaining_val = round(max(0.0, lim - used), 4)
                q_entry = {
                    "id": item["id"],
                    "kind": item["kind"],
                    "name": item["name"],
                    "masked": item["masked"],
                    "agent": item["agent"],
                    "key_type": item["key_type"],
                    "currency": item["currency"],
                    "used": used,
                    "limit": lim,
                    "remaining": remaining_val,
                    "pct_used": pct_used,
                    "milestone": highest_crossed or int(min_pct),
                    "limit_period": item["limit_period"],
                    "severity": (
                        "critical" if pct_used >= 95.0
                        else ("high" if pct_used >= 80.0 else ("medium" if pct_used >= 50.0 else "watch"))
                    ),
                }
                quota_keys.append(q_entry)

                if settings.get("enabled", True) and highest_crossed > 0 and (
                    force_notify_all or highest_crossed > prev_notified_ms
                ):
                    pending_notifications.append({
                        "alert_type": "quota",
                        "milestone": highest_crossed,
                        **q_entry,
                    })
                    st["highest_quota_milestone"] = highest_crossed
                    st["last_quota_alert_at"] = now_utc.isoformat().replace("+00:00", "Z")

            # --- B. Expiration Evaluation ---
            exp_raw = item.get("expires_at")
            exp_dt = _parse_utc_iso(exp_raw)
            if exp_dt is not None:
                exp_iso = exp_dt.isoformat().replace("+00:00", "Z")
                secs_left = (exp_dt - now_utc).total_seconds()
                stage = self._current_expiry_stage(secs_left, notify_on_set=notify_on_set)

                if st.get("expires_at_iso") != exp_iso:
                    st["expires_at_iso"] = exp_iso
                    st["notified_expiry_stages"] = []

                notified_stages: List[str] = list(st.get("notified_expiry_stages") or [])
                e_entry = {
                    "id": item["id"],
                    "kind": item["kind"],
                    "name": item["name"],
                    "masked": item["masked"],
                    "agent": item["agent"],
                    "key_type": item["key_type"],
                    "expires_at": exp_iso,
                    "seconds_remaining": int(secs_left),
                    "countdown": _human_countdown(secs_left),
                    "is_expired": secs_left <= 0,
                    "stage": stage or "SET",
                    "stage_label": EXPIRY_STAGE_LABELS.get(stage or "SET", "🗓️ Expiration Set"),
                    "severity": (
                        "critical" if secs_left <= 3600
                        else ("high" if secs_left <= 86400 else ("medium" if secs_left <= 7 * 86400 else "watch"))
                    ),
                }
                expiring_keys.append(e_entry)

                if settings.get("enabled", True) and stage and (
                    force_notify_all or stage not in notified_stages
                ):
                    pending_notifications.append({
                        "alert_type": "expiration",
                        **e_entry,
                    })
                    # Mark current stage and all earlier stages so we don't retroactively fire older stages
                    stage_idx = EXPIRY_STAGE_ORDER.index(stage)
                    for prior in EXPIRY_STAGE_ORDER[: stage_idx + 1]:
                        if prior not in notified_stages:
                            notified_stages.append(prior)
                    st["notified_expiry_stages"] = notified_stages
                    st["last_expiry_alert_at"] = now_utc.isoformat().replace("+00:00", "Z")

            if st:
                next_states[sid] = st

        quota_keys.sort(key=lambda x: (-x["pct_used"], -x["used"]))
        expiring_keys.sort(key=lambda x: x["seconds_remaining"])

        if commit_state:
            self.vault.update_key_alert_states(
                next_states,
                dispatched_count=len(pending_notifications),
            )

        return {
            "success": True,
            "checked_at": now_utc.isoformat().replace("+00:00", "Z"),
            "remote_synced": remote_synced,
            "settings": self.vault.get_key_alert_settings(),
            "counts": {
                "total_inspected": len(items),
                "quota_watch_count": len(quota_keys),
                "expiring_count": len(expiring_keys),
                "expired_count": sum(1 for e in expiring_keys if e["is_expired"]),
                "pending_notifications_count": len(pending_notifications),
            },
            "quota_keys": quota_keys,
            "expiring_keys": expiring_keys,
            "pending_notifications": pending_notifications,
        }

    @staticmethod
    def format_telegram_alert(notifications: List[Dict[str, Any]]) -> str:
        """Formats pending quota (>=10%) and expiration alerts into a clean Telegram card."""
        quota_alerts = [n for n in notifications if n.get("alert_type") == "quota"]
        exp_alerts = [n for n in notifications if n.get("alert_type") == "expiration"]

        lines: List[str] = ["🔔 *VENICE KEY QUOTA & EXPIRATION ALERT*"]

        if quota_alerts:
            lines.append("")
            lines.append(f"📊 *Quota Milestones Crossed ({len(quota_alerts)})*")
            for qa in quota_alerts[:12]:
                pct = qa["pct_used"]
                icon = "🔴" if pct >= 95 else ("🟠" if pct >= 80 else ("🟡" if pct >= 50 else "🔵"))
                safe_name = _escape_tg_md(qa["name"])
                ag_tag = _dedup_agent_tag(qa["name"], qa["agent"])
                bar = _quota_bar(pct)
                lines.append(
                    f"{icon} `{bar} {pct:>5.1f}%` *{safe_name}* (`{qa['masked']}`){ag_tag}\n"
                    f"   └ `${qa['used']:.2f} / ${qa['limit']:.2f} {qa['currency']}` · `{qa['limit_period']}` (≥`{qa['milestone']}%`)"
                )

        if exp_alerts:
            lines.append("")
            lines.append(f"⏳ *Expiring Keys ({len(exp_alerts)})*")
            for ea in exp_alerts[:12]:
                safe_name = _escape_tg_md(ea["name"])
                ag_tag = _dedup_agent_tag(ea["name"], ea["agent"])
                exp_short = str(ea["expires_at"])[:16].replace("T", " ") + " UTC"
                lines.append(
                    f"• {ea['stage_label']}: *{safe_name}* (`{ea['masked']}`){ag_tag}\n"
                    f"   └ Countdown: `{ea['countdown']}` · `{exp_short}`"
                )

        lines.append("")
        lines.append("💡 _Tap_ *🔔 Key Alerts* _or_ *🧠 Self-Improve* _below to tune milestones._")
        return "\n".join(lines)

    @staticmethod
    def format_status_markdown(eval_res: Dict[str, Any]) -> str:
        """Formats a complete on-demand summary of all keys >=10% quota or set to expire."""
        counts = eval_res.get("counts", {})
        settings = eval_res.get("settings", {})
        q_keys = eval_res.get("quota_keys", [])
        e_keys = eval_res.get("expiring_keys", [])
        ms_str = ", ".join(f"{m}%" for m in (settings.get("quota_milestones") or [10, 50, 80, 100]))
        status_tag = "ENABLED ✅" if settings.get("enabled", True) else "PAUSED ⏸️"

        lines = [
            "🔔 *KEY QUOTA (≥10%) & EXPIRATION WATCH*",
            f"• *Alerts*: `{status_tag}` · *Milestones*: `{ms_str}`",
            f"• *Scanned*: `{counts.get('total_inspected', 0)} keys` · *≥10% Quota*: `{counts.get('quota_watch_count', 0)}` · *Expiring*: `{counts.get('expiring_count', 0)}`",
        ]

        lines.append("")
        lines.append(f"📊 *Keys ≥ {int(settings.get('min_quota_pct', 10))}% Quota ({len(q_keys)})*")
        if q_keys:
            for qk in q_keys[:12]:
                pct = qk["pct_used"]
                icon = "🔴" if pct >= 95 else ("🟠" if pct >= 80 else ("🟡" if pct >= 50 else "🔵"))
                safe_name = _escape_tg_md(qk["name"])
                ag_tag = _dedup_agent_tag(qk["name"], qk["agent"])
                bar = _quota_bar(pct)
                lines.append(
                    f"{icon} `{bar} {pct:>5.1f}%` *{safe_name}* (`{qk['masked']}`){ag_tag}\n"
                    f"   └ `${qk['used']:.2f} / ${qk['limit']:.2f}` (`{qk['limit_period']}`)"
                )
        else:
            lines.append("• All capped keys are currently under 10% usage.")

        lines.append("")
        lines.append(f"⏳ *Keys With Expiration Set ({len(e_keys)})*")
        if e_keys:
            for ek in e_keys[:12]:
                safe_name = _escape_tg_md(ek["name"])
                ag_tag = _dedup_agent_tag(ek["name"], ek["agent"])
                exp_short = str(ek["expires_at"])[:16].replace("T", " ") + " UTC"
                lines.append(
                    f"• {ek['stage_label']}: *{safe_name}* (`{ek['masked']}`){ag_tag}\n"
                    f"   └ `{ek['countdown']}` (`{exp_short}`)"
                )
        else:
            lines.append("• No active keys have an expiration date set.")

        return "\n".join(lines)
