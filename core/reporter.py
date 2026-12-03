"""
Agent Inference Usage & Service Resilience Reporter for Venice Key Manager.

Aggregates live Venice.ai wallet balance (/billing/balance), 24h account-wide
API usage (/billing/usage-history), trailing 7-day key spend, per-project/agent
auto-grouped metrics, key quota (>=10%) & expiration watch alerts, anti-abuse
guard quotas, and 24/7 supervisor/tunnel uptime into structured reports.
"""

import re
import time
import logging
from datetime import datetime
from typing import Dict, Any, List, Optional

from core.vault import KeyVault
from core.venice_client import VeniceClient
from core.guard import KeyCreationGuard
from core.key_monitor import KeyQuotaExpiryMonitor
from core.supervisor import ServiceSupervisor
from core.tunnel import CloudflareTunnelManager

logger = logging.getLogger("venice_reporter")

KNOWN_AGENT_SLUGS = (
    "v3n15pe_bot",
    "hermes-music",
    "a2a-node",
    "dawagent",
    "worker-audio",
    "poaswap",
    "poa-domains",
    "sp2a",
    "allegory",
)

MC_FLEET_PREFIXES = (
    "mcblab",
    "mcdecipher",
    "mcforge",
    "mcgroove",
    "mcjuggle",
    "mclurk",
    "mcmuse",
    "mcruminate",
    "mcscrounge",
    "mcstumble",
    "mctinker",
    "mctumble",
    "mcclaw",
    "controller mcmini",
)


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _format_uptime(seconds: float) -> str:
    sec = max(0, int(seconds or 0))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m"
    if mins > 0:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def _format_tokens_compact(tokens: int) -> str:
    t = int(tokens or 0)
    if t >= 1_000_000:
        return f"{t / 1_000_000:.2f}M tok"
    if t >= 10_000:
        return f"{t / 1_000:.1f}k tok"
    return f"{t:,} tok"


def _mask_key_id_or_tail(key_obj: Dict[str, Any]) -> str:
    last6 = str(key_obj.get("last6Chars") or "").strip()
    if last6:
        return f"...{last6}"
    raw = str(key_obj.get("apiKey") or key_obj.get("api_key") or key_obj.get("key_string") or "").strip()
    if len(raw) >= 4:
        return f"...{raw[-4:]}"
    kid = str(key_obj.get("id") or "")
    return kid[-6:] if len(kid) > 6 else (kid or "••••")


class AgentInferenceReporter:
    """Builds per-agent inference usage and keep-alive health reports."""

    PRIMARY_AGENT = "v3n15PE_bot"

    def __init__(self, vault: Optional[KeyVault] = None, client: Optional[VeniceClient] = None):
        self.vault = vault if vault is not None else KeyVault()
        self._explicit_client = client
        self.guard = KeyCreationGuard(self.vault)

    def _get_read_only_client(self, caller_agent: str = PRIMARY_AGENT) -> VeniceClient:
        if self._explicit_client is not None:
            return self._explicit_client
        admin_key = self.vault.get_venice_admin_key() or self.vault.get_venice_admin_key(caller_agent=caller_agent)
        return VeniceClient(
            admin_key=admin_key,
            inference_key=self.vault.get_venice_inference_key(),
            base_url=self.vault.data.get("venice", {}).get("base_url", ""),
        )

    @staticmethod
    def canonical_agent_name(raw_name: Optional[str], known_bots: Optional[Dict[str, Any]] = None) -> str:
        if not raw_name:
            return "shared"
        cleaned = str(raw_name).strip().lstrip("@")
        if not cleaned:
            return "shared"
        low = cleaned.lower()
        if low in ("shared", "unnamed", "unnamed key", "default"):
            return "shared"
        if low in ("v3n15pe_bot", "v3n15pe", "v3n15_bot"):
            return "v3n15PE_bot"
        if low in ("hermes", "hermes-music", "hermes_music", "song-processing", "songprocessor_bot", "hermes raspi"):
            return "hermes-music"
        if low in ("a2a", "a2a-node", "a2a_node"):
            return "a2a-node"
        if low in ("daw", "dawagent"):
            return "dawagent"
        if low in ("worker-audio", "worker_audio"):
            return "worker-audio"
        if low.startswith("poaswap"):
            return "poaswap"
        if low.startswith("poa-domains") or low.startswith("poa_domains"):
            return "poa-domains"
        if low.startswith("sp2a"):
            return "sp2a"
        if low.startswith("allegory"):
            return "allegory"
        if low.startswith("bootlegillustrator") or low.startswith("auto illustrator"):
            return "bootlegIllustrator_bot"
        if low.startswith("fleet-agent"):
            return "fleet-agents"
        if any(low.startswith(p) for p in MC_FLEET_PREFIXES):
            return "mc-agents"
        if low.startswith("grok app") or low.startswith("grok-") or "grokbot" in low:
            return "grokbot"
        if "xero emoji" in low or "emoji world" in low:
            return "xero-emoji"
        if low.startswith("planetary video"):
            return "planetary-video"
        if known_bots:
            for k in known_bots.keys():
                if str(k).strip().lower().lstrip("@") == low:
                    return str(k).strip().lstrip("@")
        return cleaned

    @classmethod
    def infer_agent_from_key(cls, key_obj: Dict[str, Any], known_bots: Optional[Dict[str, Any]] = None) -> str:
        bots = known_bots or {}
        explicit = key_obj.get("agent") or key_obj.get("assigned_agent") or key_obj.get("target_agent")
        if explicit and str(explicit).strip().lower() not in ("", "shared"):
            return cls.canonical_agent_name(str(explicit), bots)

        desc = str(key_obj.get("description") or key_obj.get("label") or key_obj.get("name") or "").strip()
        if not desc:
            return "shared"
        desc_low = desc.lower()

        m = re.search(r"\[agent:\s*([^\]]+)\]", desc, re.IGNORECASE)
        if m:
            return cls.canonical_agent_name(m.group(1), bots)

        # Match "<agent> (M Tier...)" style descriptions
        m_paren = re.match(r"^([a-zA-Z0-9_\-]+)\s*\((?:XS|S|M|L|XL)\s+Tier[^)]*\)", desc, re.IGNORECASE)
        if m_paren:
            return cls.canonical_agent_name(m_paren.group(1), bots)

        # Family & registered bot matching
        if "v3n15" in desc_low:
            return "v3n15PE_bot"
        if "hermes" in desc_low or "song-processing" in desc_low or "songprocessor" in desc_low:
            return "hermes-music"
        if "poaswap" in desc_low:
            return "poaswap"
        if "poa-domains" in desc_low or "poa_domains" in desc_low:
            return "poa-domains"
        if desc_low.startswith("sp2a"):
            return "sp2a"
        if "allegory" in desc_low:
            return "allegory"
        if "bootlegillustrator" in desc_low or "auto illustrator" in desc_low:
            return "bootlegIllustrator_bot"
        if desc_low.startswith("fleet-agent"):
            return "fleet-agents"
        if any(desc_low.startswith(p) for p in MC_FLEET_PREFIXES):
            return "mc-agents"
        if desc_low.startswith("grok app") or desc_low.startswith("grok-") or "grokbot" in desc_low:
            return "grokbot"
        if "xero emoji" in desc_low or "emoji world" in desc_low:
            return "xero-emoji"
        if desc_low.startswith("planetary video"):
            return "planetary-video"

        for slug in KNOWN_AGENT_SLUGS:
            if slug in desc_low:
                return cls.canonical_agent_name(slug, bots)

        for bot_agent in bots.keys():
            clean_bot = str(bot_agent).strip().lower().lstrip("@")
            if clean_bot and clean_bot in desc_low:
                return cls.canonical_agent_name(bot_agent, bots)

        # Auto-group distinct named project keys instead of lumping them into 'shared'
        stripped = re.sub(r"\s*\([^)]*\)\s*$", "", desc).strip()
        if stripped.lower() in ("", "unnamed", "unnamed key", "shared", "default", "anon key"):
            return "shared"
        slug_candidate = re.sub(r"[^a-zA-Z0-9_\-]+", "-", stripped).strip("-").lower()
        return cls.canonical_agent_name(slug_candidate or "shared", bots)

    def generate_report(
        self,
        caller_agent: str = PRIMARY_AGENT,
        include_service: bool = True
    ) -> Dict[str, Any]:
        """Generates a complete, secret-redacted agent inference & service report."""
        now_ts = time.time()
        now_dt = datetime.utcnow()
        now_iso = now_dt.isoformat() + "Z"
        now_human = now_dt.strftime("%Y-%m-%d %H:%M:%S UTC")

        client = self._get_read_only_client(caller_agent=caller_agent)
        admin_key = self.vault.get_venice_admin_key() or self.vault.get_venice_admin_key(caller_agent=caller_agent)
        thresholds = self.vault.get_balance_thresholds()
        low_usd = thresholds.get("low_usd", 1.0)
        out_usd = thresholds.get("out_usd", 0.05)

        bal_status = client.check_balance_status(
            admin_key=admin_key or None,
            low_threshold_usd=low_usd,
            out_threshold_usd=out_usd,
        )
        rate_res = client.get_rate_limits()
        next_epoch = (
            bal_status.get("next_epoch_begins")
            or (rate_res.get("nextEpochBegins") if rate_res.get("success") else None)
        )
        access_permitted = bool(rate_res.get("accessPermitted", not bal_status.get("is_out", False)))

        usd_now = round(_safe_float(bal_status.get("usd", 0.0)), 4)
        diem_now = round(_safe_float(bal_status.get("diem", 0.0)), 4)
        bundled_now = round(_safe_float(bal_status.get("bundled_credits", 0.0)), 4)
        earned_now = round(_safe_float(bal_status.get("earned_credits", 0.0)), 4)
        balance_source = str(bal_status.get("balance_source") or "key_rate_limits")
        bot_key_rem = bal_status.get("bot_key_remaining_usd")
        bot_key_remaining_usd = round(_safe_float(bot_key_rem), 4) if bot_key_rem is not None else None
        api_tier = str(bal_status.get("api_tier") or "paid")

        # Schedule & delta from previous report
        sched = self.vault.get_report_settings()
        prev_usd = sched.get("last_usd_balance")
        prev_diem = sched.get("last_diem_balance")
        usd_delta = round(usd_now - prev_usd, 4) if prev_usd is not None else None
        diem_delta = round(diem_now - prev_diem, 4) if prev_diem is not None else None
        spend_since_last = round(max(0.0, -usd_delta), 4) if usd_delta is not None else 0.0

        # Account-wide 24h usage-history (/billing/usage-history) when admin key is available
        usage_hist_24h: Dict[str, Any] = {}
        usage_by_key_24h: Dict[str, Dict[str, Any]] = {}
        if admin_key:
            uh_res = client.get_usage_history_24h(admin_key=admin_key, hours=24.0)
            if uh_res.get("success"):
                usage_hist_24h = uh_res
                usage_by_key_24h = uh_res.get("by_key") or {}

        # Merge local vault keys + live remote Venice keys
        known_bots = self.vault.get_agent_bots() or {}
        merged_keys: Dict[str, Dict[str, Any]] = {}
        for vk in self.vault.get_venice_keys():
            kid = str(vk.get("id") or "")
            if kid:
                merged_keys[kid] = dict(vk, _source="vault")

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
                    if existing.get("maxModelTier") and not combined.get("maxModelTier"):
                        combined["maxModelTier"] = existing["maxModelTier"]
                    combined["_source"] = "venice_api"
                    merged_keys[kid] = combined

        agents_map: Dict[str, Dict[str, Any]] = {}

        def ensure_agent(name: str) -> Dict[str, Any]:
            canon = self.canonical_agent_name(name, known_bots)
            if canon not in agents_map:
                bot_entry = None
                for bk, bv in known_bots.items():
                    if self.canonical_agent_name(bk, known_bots) == canon:
                        bot_entry = bv
                        break
                agents_map[canon] = {
                    "agent": canon,
                    "bot_username": ("@" + str(bot_entry.get("username")).lstrip("@")) if (bot_entry and bot_entry.get("username")) else None,
                    "has_scoped_admin": self.guard.is_agent_authorized_for_admin(canon),
                    "active_keys_count": 0,
                    "subkeys_count": 0,
                    "allocations_total": 0,
                    "allocations_claimed": 0,
                    "allocations_remaining": 0,
                    "tiers": set(),
                    "budget_cap_usd": 0.0,
                    "spend_period_usd": 0.0,
                    "spend_7d_usd": 0.0,
                    "spend_7d_diem": 0.0,
                    "api_calls_24h": 0,
                    "api_tokens_24h": 0,
                    "api_spend_24h_usd": 0.0,
                    "local_calls_24h": 0,
                    "local_calls_7d": 0,
                    "local_tokens_24h": 0,
                    "local_cost_24h_usd": 0.0,
                    "local_errors_24h": 0,
                    "avg_latency_ms_24h": 0,
                    "_latencies_24h": [],
                    "last_used_at": None,
                    "keys": [],
                }
            return agents_map[canon]

        ensure_agent(self.PRIMARY_AGENT)
        for bot_agent in known_bots.keys():
            ensure_agent(bot_agent)

        sanitized_keys: List[Dict[str, Any]] = []
        total_spend_period = 0.0
        total_spend_7d = 0.0
        total_spend_7d_diem = 0.0

        for kid, k in merged_keys.items():
            ktype = str(k.get("apiKeyType") or "INFERENCE").upper()
            agent_name = self.infer_agent_from_key(k, known_bots)
            bucket = ensure_agent(agent_name)

            usage_7d = (k.get("usage") or {}).get("trailingSevenDays") or {}
            spend_7d_usd = _safe_float(usage_7d.get("usd"), 0.0)
            spend_7d_diem = _safe_float(usage_7d.get("diem"), 0.0)

            period_usage = k.get("currentPeriodUsage") or {}
            spend_period_usd = _safe_float(period_usage.get("usd"), 0.0)

            limits_obj = k.get("consumptionLimits") or k.get("consumptionLimit") or {}
            limit_usd = limits_obj.get("usd")
            limit_val = _safe_float(limit_usd, 0.0) if limit_usd is not None else None
            pct_quota_used = round((spend_period_usd / limit_val) * 100.0, 1) if (limit_val and limit_val > 0) else 0.0

            key_24h = usage_by_key_24h.get(kid) or {}
            k_calls_24h = int(key_24h.get("requests", 0) or 0)
            k_tokens_24h = int(key_24h.get("tokens", 0) or 0)
            k_spend_24h = _safe_float(key_24h.get("spend_usd"), 0.0)
            k_lat_24h = int(key_24h.get("avg_latency_ms", 0) or 0)

            tier = str(k.get("maxModelTier") or "xl").lower()
            last_used = k.get("lastUsedAt") or k.get("createdAt")

            if k.get("status", "ACTIVE") != "REVOKED":
                bucket["active_keys_count"] += 1
            bucket["tiers"].add(tier.upper())
            if limit_val is not None and limit_val > 0:
                bucket["budget_cap_usd"] = round(bucket["budget_cap_usd"] + limit_val, 2)
            bucket["spend_period_usd"] = round(bucket["spend_period_usd"] + spend_period_usd, 4)
            bucket["spend_7d_usd"] = round(bucket["spend_7d_usd"] + spend_7d_usd, 4)
            bucket["spend_7d_diem"] = round(bucket["spend_7d_diem"] + spend_7d_diem, 4)
            bucket["api_calls_24h"] += k_calls_24h
            bucket["api_tokens_24h"] += k_tokens_24h
            bucket["api_spend_24h_usd"] = round(bucket["api_spend_24h_usd"] + k_spend_24h, 4)
            if k_lat_24h > 0:
                bucket["_latencies_24h"].append(k_lat_24h)
            if last_used and (not bucket["last_used_at"] or str(last_used) > str(bucket["last_used_at"])):
                bucket["last_used_at"] = last_used

            total_spend_period += spend_period_usd
            total_spend_7d += spend_7d_usd
            total_spend_7d_diem += spend_7d_diem

            clean_key = {
                "id": kid,
                "name": str(k.get("description") or "Unnamed Key"),
                "masked": _mask_key_id_or_tail(k),
                "agent": agent_name,
                "key_type": ktype,
                "tier": tier.upper(),
                "limit_usd": round(limit_val, 2) if limit_val is not None else None,
                "limit_period": k.get("limitPeriod") or "MONTH",
                "spend_period_usd": round(spend_period_usd, 4),
                "pct_quota_used": pct_quota_used,
                "spend_7d_usd": round(spend_7d_usd, 4),
                "spend_7d_diem": round(spend_7d_diem, 4),
                "api_calls_24h": k_calls_24h,
                "api_tokens_24h": k_tokens_24h,
                "api_spend_24h_usd": round(k_spend_24h, 4),
                "expires_at": k.get("expiresAt") or k.get("expires_at"),
                "last_used_at": k.get("lastUsedAt"),
                "created_at": k.get("createdAt"),
                "source": k.get("_source", "vault"),
            }
            sanitized_keys.append(clean_key)
            bucket["keys"].append(clean_key)

        # Sub-keys
        subkeys = self.vault.get_subkeys() or []
        for sk in subkeys:
            ag = sk.get("assigned_agent") or sk.get("target_agent") or "shared"
            bucket = ensure_agent(ag)
            bucket["subkeys_count"] += 1
            sk_tier = str(sk.get("quality_tier") or sk.get("maxModelTier") or "s").upper()
            bucket["tiers"].add(sk_tier)
            b_usd = _safe_float(sk.get("budget_usd"), 0.0)
            if b_usd > 0 and bucket["active_keys_count"] == 0:
                bucket["budget_cap_usd"] = round(bucket["budget_cap_usd"] + b_usd, 2)

        # Cloud DNS Allocations
        allocations = self.vault.get_allocations(include_secret=False) or []
        total_alloc_claimed = 0
        total_alloc_remaining = 0
        for al in allocations:
            ag = al.get("target_agent") or "shared"
            bucket = ensure_agent(ag)
            allocated_cnt = int(al.get("allocated_keys_count", 1) or 1)
            claimed_cnt = int(al.get("claimed_keys_count", 0) or 0)
            rem_cnt = int(al.get("remaining_claims", max(0, allocated_cnt - claimed_cnt)) or 0)
            bucket["allocations_total"] += allocated_cnt
            bucket["allocations_claimed"] += claimed_cnt
            bucket["allocations_remaining"] += rem_cnt
            total_alloc_claimed += claimed_cnt
            total_alloc_remaining += rem_cnt
            for ch in al.get("claims_history", []) or []:
                c_at = ch.get("claimed_at")
                if c_at and (not bucket["last_used_at"] or str(c_at) > str(bucket["last_used_at"])):
                    bucket["last_used_at"] = c_at

        # Local inference telemetry events (24h & 7d)
        cutoff_24h = now_ts - 86400.0
        cutoff_7d = now_ts - (7 * 86400.0)
        events_7d = self.vault.get_inference_events(since_ts=cutoff_7d)
        total_local_calls_24h = 0
        total_local_tokens_24h = 0
        total_local_cost_24h = 0.0

        for ev in events_7d:
            ag = ev.get("agent") or "shared"
            bucket = ensure_agent(ag)
            bucket["local_calls_7d"] += 1
            ev_ts = _safe_float(ev.get("timestamp"), 0.0)
            ev_iso = ev.get("iso")
            if ev_iso and (not bucket["last_used_at"] or str(ev_iso) > str(bucket["last_used_at"])):
                bucket["last_used_at"] = ev_iso
            if ev_ts >= cutoff_24h:
                bucket["local_calls_24h"] += 1
                total_local_calls_24h += 1
                toks = int(ev.get("tokens", 0) or 0)
                cost = _safe_float(ev.get("cost_usd"), 0.0)
                lat = int(ev.get("latency_ms", 0) or 0)
                bucket["local_tokens_24h"] += toks
                total_local_tokens_24h += toks
                bucket["local_cost_24h_usd"] = round(bucket["local_cost_24h_usd"] + cost, 6)
                total_local_cost_24h += cost
                if not ev.get("success", True):
                    bucket["local_errors_24h"] += 1
                if lat > 0:
                    bucket["_latencies_24h"].append(lat)

        # Effective 24h totals (prefer real Venice /billing/usage-history when available, else local)
        has_remote_24h = bool(usage_hist_24h.get("success"))
        effective_calls_24h = (
            max(int(usage_hist_24h.get("total_requests", 0)), total_local_calls_24h)
            if has_remote_24h
            else total_local_calls_24h
        )
        effective_tokens_24h = (
            max(int(usage_hist_24h.get("total_tokens", 0)), total_local_tokens_24h)
            if has_remote_24h
            else total_local_tokens_24h
        )
        effective_spend_24h_usd = (
            round(max(_safe_float(usage_hist_24h.get("spend_usd"), 0.0), total_local_cost_24h), 4)
            if has_remote_24h
            else round(total_local_cost_24h, 4)
        )

        # Finalize per-agent rows & guard metrics
        agents_list: List[Dict[str, Any]] = []
        for canon, bucket in agents_map.items():
            lats = bucket.pop("_latencies_24h", [])
            bucket["avg_latency_ms_24h"] = int(sum(lats) / len(lats)) if lats else 0
            bucket["tiers"] = sorted(list(bucket["tiers"]))
            bucket["calls_24h"] = max(bucket["api_calls_24h"], bucket["local_calls_24h"])
            bucket["tokens_24h"] = max(bucket["api_tokens_24h"], bucket["local_tokens_24h"])
            bucket["spend_24h_usd"] = round(max(bucket["api_spend_24h_usd"], bucket["local_cost_24h_usd"]), 4)

            if bucket["has_scoped_admin"] or canon == self.PRIMARY_AGENT:
                gm = self.guard.get_abuse_metrics(canon)
                bucket["guard"] = {
                    "keys_created_1h": gm["keys_created_past_hour"],
                    "max_keys_1h": gm["max_keys_per_hour"],
                    "keys_created_24h": gm["keys_created_past_24h"],
                    "max_keys_24h": gm["max_keys_per_day"],
                    "max_budget_per_key_usd": gm["max_budget_per_key_usd"],
                }
            else:
                bucket["guard"] = None

            has_activity = (
                canon == self.PRIMARY_AGENT
                or bucket["bot_username"] is not None
                or bucket["active_keys_count"] > 0
                or bucket["subkeys_count"] > 0
                or bucket["allocations_total"] > 0
                or bucket["local_calls_7d"] > 0
                or bucket["calls_24h"] > 0
            )
            if has_activity:
                agents_list.append(bucket)

        agents_list.sort(
            key=lambda a: (
                1 if a["agent"] == self.PRIMARY_AGENT else 0,
                a["spend_7d_usd"] + a["spend_24h_usd"],
                a["calls_24h"],
                a["active_keys_count"] + a["subkeys_count"],
            ),
            reverse=True,
        )

        sanitized_keys.sort(
            key=lambda k: (k["spend_7d_usd"], k["spend_period_usd"]),
            reverse=True,
        )

        # Evaluate Key Quota (>=10%) & Expiration Watch (read-only snapshot for reports)
        key_alerts_res = KeyQuotaExpiryMonitor(vault=self.vault).evaluate(
            caller_agent=caller_agent,
            commit_state=False,
        )

        service_info: Dict[str, Any] = {}
        tunnel_info: Dict[str, Any] = {}
        if include_service:
            try:
                sup_st = ServiceSupervisor().get_status()
                sup_st["uptime_human"] = _format_uptime(sup_st.get("uptime_seconds", 0.0))
                service_info = sup_st
            except Exception as e:
                service_info = {"success": False, "error": str(e)}
            try:
                tunnel_info = CloudflareTunnelManager(self.vault).get_status()
            except Exception as e:
                tunnel_info = {"status": "UNKNOWN", "error": str(e)}

        interval_sec = sched["interval_hours"] * 3600.0
        next_report_in_sec = None
        if sched["enabled"]:
            if sched["last_report_at"] > 0:
                next_report_in_sec = max(0, int((sched["last_report_at"] + interval_sec) - now_ts))
            else:
                next_report_in_sec = 0

        return {
            "success": True,
            "timestamp": now_iso,
            "timestamp_human": now_human,
            "account": {
                "status": bal_status.get("status", "UNKNOWN"),
                "badge": bal_status.get("badge", "⚪ UNKNOWN"),
                "balance_source": balance_source,
                "usd": usd_now,
                "diem": diem_now,
                "bundled_credits": bundled_now,
                "earned_credits": earned_now,
                "bot_key_remaining_usd": bot_key_remaining_usd,
                "api_tier": api_tier,
                "access_permitted": access_permitted,
                "next_epoch_begins": next_epoch,
                "low_threshold_usd": low_usd,
                "out_threshold_usd": out_usd,
                "warning": bal_status.get("warning"),
                "recharge_url": bal_status.get("recharge_url", "https://venice.ai/settings/api"),
                "usd_delta_since_last_report": usd_delta,
                "diem_delta_since_last_report": diem_delta,
                "spend_since_last_report_usd": spend_since_last,
            },
            "summary": {
                "active_agents": len(agents_list),
                "total_keys": len(sanitized_keys),
                "remote_keys_synced": remote_synced,
                "total_subkeys": len(subkeys),
                "allocations_count": len(allocations),
                "allocations_claimed": total_alloc_claimed,
                "allocations_remaining": total_alloc_remaining,
                "spend_period_usd": round(total_spend_period, 4),
                "spend_7d_usd": round(total_spend_7d, 4),
                "spend_7d_diem": round(total_spend_7d_diem, 4),
                "calls_24h": effective_calls_24h,
                "tokens_24h": effective_tokens_24h,
                "spend_24h_usd": effective_spend_24h_usd,
                "usage_24h_source": "billing_usage_history" if has_remote_24h else "local_proxy",
                "usage_24h_truncated": bool(usage_hist_24h.get("truncated")),
                "local_calls_24h": total_local_calls_24h,
                "local_tokens_24h": total_local_tokens_24h,
                "local_cost_24h_usd": round(total_local_cost_24h, 6),
                "quota_watch_count": key_alerts_res["counts"]["quota_watch_count"],
                "expiring_keys_count": key_alerts_res["counts"]["expiring_count"],
            },
            "key_alerts": {
                "counts": key_alerts_res["counts"],
                "settings": key_alerts_res["settings"],
                "quota_keys": key_alerts_res["quota_keys"],
                "expiring_keys": key_alerts_res["expiring_keys"],
            },
            "agents": agents_list,
            "top_keys": sanitized_keys[:10],
            "schedule": {
                "enabled": sched["enabled"],
                "interval_hours": sched["interval_hours"],
                "last_report_iso": sched["last_report_iso"],
                "reports_sent_count": sched["reports_sent_count"],
                "next_report_in_seconds": next_report_in_sec,
                "next_report_in_human": _format_uptime(next_report_in_sec) if next_report_in_sec is not None else "Paused",
            },
            "service": service_info,
            "tunnel": tunnel_info,
        }

    def format_telegram_markdown(self, report: Dict[str, Any], scheduled: bool = False) -> str:
        """Renders the agent inference report into clean, scannable Telegram Markdown."""
        acc = report.get("account", {})
        summ = report.get("summary", {})
        sched = report.get("schedule", {})
        svc = report.get("service", {})
        tun = report.get("tunnel", {})
        agents = report.get("agents", [])
        top_keys = report.get("top_keys", [])
        k_alerts = report.get("key_alerts", {})

        def _bar(pct: float, width: int = 8) -> str:
            clamped = max(0.0, min(100.0, float(pct or 0.0)))
            filled = int(round((clamped / 100.0) * width))
            return ("▓" * filled) + ("░" * (width - filled))

        def _clean_md(val: Any) -> str:
            return str(val or "").replace("_", "-").replace("*", "").replace("`", "")

        def _agent_header(name: str, bot_u: Optional[str]) -> str:
            if not bot_u:
                return f"`{name}`"
            if bot_u.lstrip("@").lower() == name.lower():
                return f"`@{name}`"
            return f"`{name}` (`{bot_u}`)"

        def _key_agent_suffix(kname: str, ag: str) -> str:
            if not ag or ag == "shared":
                return ""
            if ag.lower().replace("_", "-") in str(kname or "").lower().replace("_", "-"):
                return ""
            return f" → `{ag}`"

        mode_tag = "⏰ Scheduled" if scheduled else "⚡ Live"
        usd_delta = acc.get("usd_delta_since_last_report")
        if usd_delta is None:
            delta_str = "Baseline snapshot"
        elif usd_delta < 0:
            delta_str = f"-${abs(usd_delta):.4f} USD spent since last report"
        elif usd_delta > 0:
            delta_str = f"+${usd_delta:.4f} USD recharged"
        else:
            delta_str = "$0.0000 change"

        bal_label = "Wallet Balance" if acc.get("balance_source") == "billing_wallet" else "USD Balance"
        bot_cap = acc.get("bot_key_remaining_usd")
        calls_24h = summ.get("calls_24h", summ.get("local_calls_24h", 0))
        tokens_24h = summ.get("tokens_24h", summ.get("local_tokens_24h", 0))
        spend_24h = summ.get("spend_24h_usd", 0.0)
        plus_mark = "+" if summ.get("usage_24h_truncated") else ""

        lines = [
            f"📈 *VENICE AGENT INFERENCE REPORT* · `{mode_tag}`",
            f"📅 `{report.get('timestamp_human', '')}`",
            "",
            "💰 *Balance & Inference Health*",
            f"• *Status*: {acc.get('badge', '🟢 HEALTHY')} (`{str(acc.get('api_tier', 'paid')).upper()}`)",
            f"• *{bal_label}*: `${acc.get('usd', 0.0):.4f} USD` ({delta_str})",
            f"• *DIEM Balance*: `{acc.get('diem', 0.0):.2f} DIEM`",
        ]
        if bot_cap is not None and abs(float(bot_cap) - float(acc.get("usd", 0.0))) > 0.01:
            lines.append(f"• *Local Bot Key Cap*: `${bot_cap:.4f} USD` remaining")

        lines.extend([
            f"• *7-Day Key Spend*: `${summ.get('spend_7d_usd', 0.0):.4f} USD`"
            + (f" / `{summ.get('spend_7d_diem', 0.0):.2f} DIEM`" if summ.get("spend_7d_diem", 0) > 0 else ""),
            f"• *24h API Activity*: `{calls_24h}{plus_mark} reqs` (`{_format_tokens_compact(tokens_24h)}`"
            + (f" · `${spend_24h:.4f}`)" if spend_24h > 0 else ")"),
        ])

        if acc.get("warning"):
            lines.append(f"⚠️ *{acc.get('warning')}*")

        # Active Quota (>=10%) & Expiration Highlights with visual bars
        q_watch = k_alerts.get("quota_keys") or []
        e_watch = k_alerts.get("expiring_keys") or []
        if q_watch or e_watch:
            lines.append("")
            lines.append(
                f"🔔 *Quota Watch (≥10%) & Expirations* (`{len(q_watch)}` quota · `{len(e_watch)}` exp)"
            )
            for qk in q_watch[:5]:
                pct = qk["pct_used"]
                icon = "🔴" if pct >= 95 else ("🟠" if pct >= 80 else ("🟡" if pct >= 50 else "🔵"))
                safe_n = _clean_md(qk.get("name", ""))
                ag_sfx = _key_agent_suffix(qk.get("name", ""), qk.get("agent", ""))
                lines.append(
                    f"{icon} `{_bar(pct)} {pct:>5.1f}%` *{safe_n}*{ag_sfx} — `${qk['used']:.2f}/${qk['limit']:.2f}` (`{qk['limit_period']}`)"
                )
            for ek in e_watch[:4]:
                safe_n = _clean_md(ek.get("name", ""))
                ag_sfx = _key_agent_suffix(ek.get("name", ""), ek.get("agent", ""))
                lines.append(
                    f"🗓️ *{safe_n}*{ag_sfx} — expires in `{ek['countdown']}`"
                )

        # Separate Controller, Active Projects, and Idle $0 Pools
        controller_ag = None
        active_agents = []
        idle_agents = []
        for ag in agents:
            c24 = ag.get("calls_24h", ag.get("local_calls_24h", 0))
            s7d = ag.get("spend_7d_usd", 0.0)
            if ag.get("agent") == self.PRIMARY_AGENT and s7d <= 0 and c24 <= 0:
                controller_ag = ag
            elif s7d > 0 or c24 > 0 or ag.get("allocations_claimed", 0) > 0:
                active_agents.append(ag)
            else:
                idle_agents.append(ag)

        lines.append("")
        lines.append(
            f"🤖 *Active Projects & Agents* (`{len(active_agents)}` active"
            + (f" · `{len(idle_agents)}` idle)" if idle_agents else ")")
        )
        if active_agents:
            for ag in active_agents[:9]:
                hdr = _agent_header(ag.get("agent", "agent"), ag.get("bot_username"))
                tiers = ",".join(ag.get("tiers") or []) or "—"
                k_cnt = ag.get("active_keys_count", 0)
                sk_cnt = ag.get("subkeys_count", 0)
                key_lbl = f"`{k_cnt} {'key' if k_cnt == 1 else 'keys'}`" + (f" + `{sk_cnt} sub`" if sk_cnt else "")
                s7d = ag.get("spend_7d_usd", 0.0)
                c24 = ag.get("calls_24h", ag.get("local_calls_24h", 0))
                tok24 = ag.get("tokens_24h", ag.get("local_tokens_24h", 0))
                clm = ag.get("allocations_claimed", 0)
                tot_al = ag.get("allocations_total", 0)

                lines.append(f"• {hdr} · {key_lbl} `[{tiers}]`")
                metrics_parts = [f"7d: `${s7d:.2f}`"]
                if c24 > 0:
                    metrics_parts.append(f"24h: `{c24} reqs` (`{_format_tokens_compact(tok24)}`)")
                if tot_al > 0:
                    metrics_parts.append(f"Claims: `{clm}/{tot_al}`")
                lines.append("   └ " + " · ".join(metrics_parts))
        else:
            lines.append("• No active inference spend recorded in the trailing 7 days.")

        if controller_ag:
            c_hdr = _agent_header(controller_ag.get("agent", self.PRIMARY_AGENT), controller_ag.get("bot_username"))
            c_parts = []
            guard = controller_ag.get("guard")
            if guard:
                c_parts.append(
                    f"Guard `{guard['keys_created_1h']}/{guard['max_keys_1h']} hr` · `{guard['keys_created_24h']}/{guard['max_keys_24h']} day` (`${guard['max_budget_per_key_usd']:.0f}` cap)"
                )
            if controller_ag.get("allocations_total", 0) > 0:
                c_parts.append(f"Claims `{controller_ag['allocations_claimed']}/{controller_ag['allocations_total']}`")
            lines.append(f"• 🛡️ *Controller* {c_hdr}")
            if c_parts:
                lines.append("   └ " + " · ".join(c_parts))

        if idle_agents:
            idle_preview = []
            for ia in idle_agents[:5]:
                tot_k = ia.get("active_keys_count", 0) + ia.get("subkeys_count", 0)
                idle_preview.append(f"`{ia['agent']} ({tot_k})`")
            extra_cnt = len(idle_agents) - len(idle_preview)
            extra_str = f", `+{extra_cnt} more`" if extra_cnt > 0 else ""
            lines.append(f"• 💤 _Idle ($0 spend):_ {', '.join(idle_preview)}{extra_str}")

        active_top = [k for k in top_keys if k.get("spend_7d_usd", 0) > 0 or k.get("spend_period_usd", 0) > 0]
        if active_top:
            lines.append("")
            lines.append("🔑 *Top Consuming Keys (7d)*")
            for tk in active_top[:5]:
                safe_kname = _clean_md(tk.get("name", ""))
                ag_sfx = _key_agent_suffix(tk.get("name", ""), tk.get("agent", ""))
                if tk.get("limit_usd"):
                    pct_k = tk.get("pct_quota_used", 0.0)
                    cap_str = (
                        f" · Cap: `${tk['spend_period_usd']:.2f}/${tk['limit_usd']:.2f}` "
                        f"`{tk.get('limit_period', 'MONTH')}` (`{pct_k:.0f}%`)"
                    )
                else:
                    cap_str = ""
                lines.append(
                    f"• `{tk['masked']}` *{safe_kname}*{ag_sfx} — 7d: `${tk['spend_7d_usd']:.2f}`{cap_str}"
                )

        if svc:
            port_ok = "ONLINE ✅" if (svc.get("port_listening") or svc.get("service_active")) else "CHECK ⚠️"
            sup_ok = "ACTIVE ✅" if svc.get("supervisor_running") else ("AUTOSTART ✅" if svc.get("autostart_installed") else "DIRECT ⚪")
            tun_url = tun.get("active_url") or self.vault.get_cloudflare_config().get("domain", "venice.vmu.cash")
            iv_hrs = float(sched.get("interval_hours") or 6.0)
            iv_lbl = f"{iv_hrs:g}h"
            next_sec = sched.get("next_report_in_seconds")
            if sched.get("enabled"):
                # Avoid displaying 'next in 0s' when rendering a report right as it is dispatched
                effective_next = _format_uptime(next_sec if (next_sec and next_sec > 0) else iv_hrs * 3600.0)
                sched_str = f"Every `{iv_lbl}` (next in `{effective_next}`)"
            else:
                sched_str = "`PAUSED ⏸️`"
            lines.extend([
                "",
                "🛡️ *Online & Keep-Alive Status*",
                f"• *Port {svc.get('port', 8844)}*: `{port_ok}` · *Watchdog*: `{sup_ok}`",
                f"• *Uptime*: `{svc.get('uptime_human', '0s')}` · *Auto-Restarts*: `{svc.get('restarts_count', 0)}`",
                f"• *Endpoint*: `{tun_url}`",
                f"• *Report Cadence*: {sched_str}",
            ])

        return "\n".join(lines)

    def format_cli_text(self, report: Dict[str, Any]) -> str:
        """Renders a clean terminal summary for `python run.py report`."""
        acc = report.get("account", {})
        summ = report.get("summary", {})
        sched = report.get("schedule", {})
        svc = report.get("service", {})
        k_alerts = report.get("key_alerts", {})

        bal_label = "Wallet Balance:" if acc.get("balance_source") == "billing_wallet" else "USD Balance:   "
        calls_24h = summ.get("calls_24h", summ.get("local_calls_24h", 0))
        tokens_24h = summ.get("tokens_24h", summ.get("local_tokens_24h", 0))
        plus_mark = "+" if summ.get("usage_24h_truncated") else ""

        lines = [
            "=" * 66,
            f"VENICE AGENT INFERENCE & UPTIME REPORT ({report.get('timestamp_human')})",
            "=" * 66,
            f"  Account Health:   {acc.get('badge')} (Tier: {str(acc.get('api_tier', 'paid')).upper()})",
            f"  {bal_label:<17} ${acc.get('usd', 0.0):.4f} USD",
            f"  DIEM Balance:     {acc.get('diem', 0.0):.2f} DIEM",
        ]
        bot_cap = acc.get("bot_key_remaining_usd")
        if bot_cap is not None and abs(float(bot_cap) - float(acc.get("usd", 0.0))) > 0.01:
            lines.append(f"  Bot Key Cap:      ${bot_cap:.4f} USD remaining")

        lines.extend([
            f"  7-Day Key Spend:  ${summ.get('spend_7d_usd', 0.0):.4f} USD",
            f"  24h API Activity: {calls_24h}{plus_mark} requests ({tokens_24h:,} tokens · ${summ.get('spend_24h_usd', 0.0):.4f} USD)",
            f"  Key Watch Alerts: {summ.get('quota_watch_count', 0)} keys >=10% quota | {summ.get('expiring_keys_count', 0)} expiring",
            f"  Provisioned Keys: {summ.get('total_keys', 0)} keys | {summ.get('total_subkeys', 0)} sub-keys | {summ.get('allocations_claimed', 0)}/{summ.get('allocations_count', 0)} allocations",
            "-" * 66,
        ])

        q_watch = k_alerts.get("quota_keys") or []
        e_watch = k_alerts.get("expiring_keys") or []
        if q_watch or e_watch:
            lines.append("  KEY QUOTA (>=10%) & EXPIRATION WATCH:")
            for qk in q_watch[:8]:
                ag_sfx = "" if qk["agent"].lower() in qk["name"].lower() else f" [{qk['agent']}]"
                lines.append(
                    f"    • [QUOTA {qk['pct_used']:>5.1f}%] {qk['name']}{ag_sfx}: "
                    f"${qk['used']:.2f} / ${qk['limit']:.2f} {qk['currency']} ({qk['limit_period']})"
                )
            for ek in e_watch[:5]:
                ag_sfx = "" if ek["agent"].lower() in ek["name"].lower() else f" [{ek['agent']}]"
                lines.append(
                    f"    • [EXPIRING]     {ek['name']}{ag_sfx}: {ek['countdown']} ({ek['expires_at']})"
                )
            lines.append("-" * 66)

        agents = report.get("agents", [])
        active_cli = [a for a in agents if a.get("spend_7d_usd", 0) > 0 or a.get("calls_24h", 0) > 0 or a.get("agent") == self.PRIMARY_AGENT]
        idle_cli = [a for a in agents if a not in active_cli]
        lines.append(f"  ACTIVE PROJECTS & AGENTS ({len(active_cli)} active, {len(idle_cli)} idle):")
        for ag in active_cli[:12]:
            bot_u = ag.get("bot_username")
            hdr = f"@{ag['agent']}" if (bot_u and bot_u.lstrip("@").lower() == ag["agent"].lower()) else (
                f"{ag['agent']} ({bot_u})" if bot_u else ag["agent"]
            )
            c24 = ag.get("calls_24h", ag.get("local_calls_24h", 0))
            tok24 = ag.get("tokens_24h", ag.get("local_tokens_24h", 0))
            lines.append(
                f"    • {hdr}: {ag['active_keys_count']} keys | 7d=${ag['spend_7d_usd']:.2f} | 24h={c24} reqs ({tok24:,} tok)"
            )
            if ag.get("guard"):
                g = ag["guard"]
                lines.append(
                    f"      └ Guard Quota: {g['keys_created_1h']}/{g['max_keys_1h']} hr, {g['keys_created_24h']}/{g['max_keys_24h']} 24h"
                )
        if idle_cli:
            idle_summary = ", ".join(f"{ia['agent']} ({ia.get('active_keys_count', 0)})" for ia in idle_cli[:6])
            more_s = f", +{len(idle_cli) - 6} more" if len(idle_cli) > 6 else ""
            lines.append(f"    • Idle ($0 spend): {idle_summary}{more_s}")
        if svc:
            iv_hrs = float(sched.get("interval_hours") or 6.0)
            lines.extend([
                "-" * 66,
                f"  Keep-Alive:       Port {svc.get('port', 8844)}={'LISTENING' if svc.get('port_listening') else 'CLOSED'} | "
                f"Supervisor={'RUNNING' if svc.get('supervisor_running') else 'STANDBY'} | Uptime={svc.get('uptime_human', '0s')}",
                f"  Auto-Report:      {'ENABLED' if sched.get('enabled') else 'PAUSED'} (every {iv_hrs:g}h)",
            ])
        lines.append("=" * 66)
        return "\n".join(lines)
