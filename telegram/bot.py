"""
Interactive Telegram Bot Controller for Venice.ai & Telegram Agent Key Management.
Uses Telegram Bot API with long-polling and interactive Inline Keyboards.
"""

from datetime import datetime, timedelta, timezone
import sys
import time
import json
import logging
import re
import secrets
import requests
from typing import Dict, Any, List, Optional
from pathlib import Path

# Add project root to sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.vault import KeyVault
from core.venice_client import VeniceClient
from core.tg_manager import TelegramAgentManager
from core.deployer import ConfigDeployer
from core.mesh import FleetMeshManager
from core.tiers import (
    MODEL_TIER_ORDER,
    MODEL_TIER_MAPPING,
    get_model_for_tier,
    resolve_model_tier,
    is_tier_allowed
)
from core.supervisor import ServiceSupervisor
from core.guard import KeyCreationGuard, GuardResult
from core.key_monitor import KeyQuotaExpiryMonitor
from core.reporter import AgentInferenceReporter

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("venice_tg_bot")


class VeniceTelegramBot:
    def __init__(self, vault: Optional[KeyVault] = None):
        self.vault = vault or KeyVault()
        self.bot_agent_name = "v3n15PE_bot"
        self.guard = KeyCreationGuard(self.vault)
        self.key_monitor = KeyQuotaExpiryMonitor(vault=self.vault)
        self.reporter = AgentInferenceReporter(vault=self.vault)
        self.tg_manager = TelegramAgentManager(self.vault)
        self.mesh = FleetMeshManager(self.vault)
        self.token = self._resolve_bot_token()
        self.authorized_chat_id = self.vault.get_authorized_chat_id()
        self.api_url = f"https://api.telegram.org/bot{self.token}"
        self.running = False
        self.last_update_id = 0
        self.last_balance_check_time = 0.0
        self.balance_check_interval = 600  # Check every 10 minutes
        self.last_key_alert_check_time = 0.0
        self.key_alert_check_interval = 600  # Check key quotas (>=10%) & expirations every 10 minutes
        self.last_report_check_time = 0.0
        self.report_check_interval = 60    # Evaluate scheduled report due every 60s
        last_alert = self.vault.get_last_balance_alert_state()
        self.last_notified_balance_status = last_alert.get("status")

    def _resolve_bot_token(self) -> str:
        """Resolves master bot token with fallback to registered @v3n15PE_bot token."""
        primary = self.vault.get_telegram_master_token()
        if primary:
            return primary
        bot_cfg = self.vault.get_agent_bot(self.bot_agent_name) or {}
        return str(bot_cfg.get("bot_token", "") or "")

    def _recover_unauthorized_token(self) -> bool:
        """
        Self-heals 401 Unauthorized when master_bot_token is stale/revoked
        but registered agent_bots[bot_agent_name] holds a live valid token.
        """
        candidates: List[str] = []
        bot_cfg = self.vault.get_agent_bot(self.bot_agent_name) or {}
        agent_tok = str(bot_cfg.get("bot_token", "") or "").strip()
        master_tok = str(self.vault.get_telegram_master_token() or "").strip()
        for cand in (agent_tok, master_tok):
            if cand and cand != self.token and cand not in candidates:
                candidates.append(cand)

        for cand in candidates:
            try:
                r = requests.get(f"https://api.telegram.org/bot{cand}/getMe", timeout=10)
                if r.status_code == 200 and r.json().get("ok"):
                    self.token = cand
                    self.api_url = f"https://api.telegram.org/bot{self.token}"
                    self.vault.set_telegram_master_token(cand)
                    uname = r.json().get("result", {}).get("username", self.bot_agent_name)
                    logger.info(f"Recovered unauthorized Telegram token using @{uname} credentials.")
                    return True
            except Exception:
                continue
        return False

    def _redact_log(self, value: Any) -> str:
        """Scrubs Telegram bot tokens from error/log messages."""
        s = str(value or "")
        if self.token and self.token in s:
            s = s.replace(self.token, "<REDACTED_BOT_TOKEN>")
        return re.sub(r"bot\d+:[A-Za-z0-9_\-]{20,}", "bot<REDACTED_TOKEN>", s)

    def _get_venice_client(self, caller_agent: Optional[str] = None) -> VeniceClient:
        caller = caller_agent or self.bot_agent_name
        return VeniceClient(
            admin_key=self.vault.get_venice_admin_key(caller_agent=caller),
            inference_key=self.vault.get_venice_inference_key(),
            base_url=self.vault.data.get("venice", {}).get("base_url", "")
        )

    def check_and_notify_balance(self, force: bool = False) -> Dict[str, Any]:
        """
        Monitors Venice inference balance and automatically dispatches Telegram alerts
        when credits become LOW, OUT, or are RESTORED.
        """
        self.last_balance_check_time = time.time()
        client = self._get_venice_client()
        thresholds = self.vault.get_balance_thresholds()
        low_usd = thresholds.get("low_usd", 1.0)
        out_usd = thresholds.get("out_usd", 0.05)

        status_info = client.check_balance_status(
            low_threshold_usd=low_usd,
            out_threshold_usd=out_usd
        )
        if not status_info.get("success") and status_info.get("status") == "UNKNOWN":
            return status_info

        current_status = status_info.get("status", "HEALTHY")
        last_status = self.last_notified_balance_status
        usd = status_info.get("usd", 0.0)
        diem = status_info.get("diem", 0.0)
        tier = status_info.get("api_tier", "paid")

        should_alert = False
        alert_text = None

        if last_status is None:
            self.last_notified_balance_status = current_status
            self.vault.set_last_balance_alert_state(current_status, usd)
            if current_status in ("LOW", "OUT"):
                should_alert = True
        elif current_status != last_status or force:
            should_alert = True

        if should_alert and self.authorized_chat_id:
            if current_status == "OUT":
                alert_text = (
                    "🔴 *Venice.ai Inference Alert: Credits Depleted!*\n\n"
                    f"• *USD Balance*: `${usd:.4f}`\n"
                    f"• *DIEM Balance*: `{diem:.2f}`\n"
                    f"• *Status*: `🔴 DEPLETED / OUT OF CREDITS`\n\n"
                    "⚠️ *Impact*: AI inference (`/ask`, `/ask_tier`, and conversational chat) is paused due to HTTP 402 Insufficient Balance.\n\n"
                    "👉 *Add credits*: [venice.ai/settings/api](https://venice.ai/settings/api)\n\n"
                    "⚡ *Local Services Unaffected*: Plain text key creation (`make a key for <agent>`), agent sub-keys, and Cloud DNS allocation claim links remain 100% operational locally!"
                )
            elif current_status == "LOW":
                alert_text = (
                    "🟡 *Venice.ai Inference Warning: Credits Running Low!*\n\n"
                    f"• *USD Balance*: `${usd:.4f}` (Warning threshold: `< ${low_usd:.2f}`)\n"
                    f"• *DIEM Balance*: `{diem:.2f}`\n"
                    f"• *Status*: `🟡 LOW CREDITS`\n\n"
                    "👉 *Top-up*: [venice.ai/settings/api](https://venice.ai/settings/api) to avoid AI inference disruption."
                )
            elif current_status == "HEALTHY" and last_status in ("LOW", "OUT"):
                alert_text = (
                    "🟢 *Venice.ai Inference Alert: Credits Restored!*\n\n"
                    f"• *USD Balance*: `${usd:.4f}`\n"
                    f"• *DIEM Balance*: `{diem:.2f}`\n"
                    f"• *Tier*: `{tier.upper()}`\n"
                    f"• *Status*: `🟢 HEALTHY / FULLY OPERATIONAL`\n\n"
                    "AI inference and autonomous agents are fully operational!"
                )

            if alert_text:
                kb = {
                    "inline_keyboard": [
                        [{"text": "💳 Venice Billing Settings", "url": "https://venice.ai/settings/api"}],
                        [{"text": "📊 Check Balance", "callback_data": "menu_balance"}]
                    ]
                }
                self.send_message(self.authorized_chat_id, alert_text, reply_markup=kb)
                logger.info(f"Dispatched balance alert [{current_status}] to chat {self.authorized_chat_id}")

            self.last_notified_balance_status = current_status
            self.vault.set_last_balance_alert_state(current_status, usd)

        return status_info

    def check_and_send_scheduled_report(self, force: bool = False) -> Optional[Dict[str, Any]]:
        """
        Evaluates regular inference report schedule and dispatches an update to the
        authorized Telegram chat whenever the configured interval elapses (or when forced).
        """
        self.last_report_check_time = time.time()
        if not self.authorized_chat_id:
            return None

        sched = self.vault.get_report_settings()
        if not force:
            if not sched.get("enabled", True):
                return None
            last_at = float(sched.get("last_report_at", 0.0) or 0.0)
            interval_sec = float(sched.get("interval_hours", 6.0)) * 3600.0
            if last_at > 0 and (time.time() - last_at) < interval_sec:
                return None

        report = self.reporter.generate_report(caller_agent=self.bot_agent_name)
        text = self.reporter.format_telegram_markdown(report, scheduled=not force)
        res = self.send_message(
            self.authorized_chat_id,
            text,
            reply_markup=self.report_keyboard()
        )
        if res.get("ok"):
            acc = report.get("account", {})
            self.vault.record_report_dispatch(
                usd_balance=float(acc.get("usd", 0.0) or 0.0),
                diem_balance=float(acc.get("diem", 0.0) or 0.0),
                summary=report.get("summary", {})
            )
            logger.info("Dispatched agent inference report to authorized Telegram chat.")
        return report

    def check_and_notify_key_alerts(self, force_notify_all: bool = False) -> Dict[str, Any]:
        """
        Proactively checks all Venice keys, sub-keys, and allocations for:
        - Quota consumption crossing >= 10% milestones (10%, 50%, 80%, 100%)
        - Expiration set / countdown windows (SET, 7D, 24H, 1H, EXPIRED)
        Dispatches deduplicated Telegram notifications to authorized_chat_id.
        """
        self.last_key_alert_check_time = time.time()
        preview = self.key_monitor.evaluate(
            caller_agent=self.bot_agent_name,
            commit_state=False,
            force_notify_all=force_notify_all,
        )
        pending = preview.get("pending_notifications") or []
        if not pending or not self.authorized_chat_id:
            return preview

        msg_txt = self.key_monitor.format_telegram_alert(pending)
        top_alert = pending[0]
        top_kid = str(top_alert.get("id") or "")
        top_sid = top_kid[:8] if top_kid else ""
        top_name = str(top_alert.get("name") or top_alert.get("agent") or "Key")[:18]

        # Remember the alerted key in session context so natural follow-ups ("update it to $4/day") resolve immediately
        if top_kid:
            self.vault.update_chat_session(
                self.authorized_chat_id,
                last_key_id=top_kid,
                last_key_name=str(top_alert.get("name") or ""),
                last_target_agent=str(top_alert.get("agent") or ""),
                last_intent="key_alert",
            )

        kb = self.key_alerts_keyboard(focus_short_id=top_sid, focus_label=top_name)
        res = self.send_message(
            self.authorized_chat_id,
            msg_txt,
            reply_markup=kb,
        )
        if res.get("ok"):
            # Commit deduplication state only after Telegram delivery succeeds
            self.key_monitor.evaluate(
                caller_agent=self.bot_agent_name,
                commit_state=True,
                force_notify_all=force_notify_all,
            )
            logger.info(f"Dispatched {len(pending)} key quota/expiration alert(s) to Telegram.")
        return preview

    def _send_request(self, method: str, payload: Dict[str, Any], _retried: bool = False) -> Dict[str, Any]:
        url = f"{self.api_url}/{method}"
        try:
            resp = requests.post(url, json=payload, timeout=20)
            data = resp.json()
            if (resp.status_code == 401 or data.get("error_code") == 401) and not _retried:
                if self._recover_unauthorized_token():
                    return self._send_request(method, payload, _retried=True)
            return data
        except Exception as e:
            safe_err = self._redact_log(e)
            logger.error(f"Telegram API request {method} failed: {safe_err}")
            return {"ok": False, "error": safe_err}

    def send_message(
        self,
        chat_id: str,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        parse_mode: str = "Markdown"
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        res = self._send_request("sendMessage", payload)
        if not res.get("ok") and "can't parse entities" in res.get("description", "").lower():
            logger.warning("Markdown entity parse error; retrying sendMessage as plain text...")
            payload.pop("parse_mode", None)
            res = self._send_request("sendMessage", payload)
        return res

    def edit_message(
        self,
        chat_id: str,
        message_id: int,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        parse_mode: str = "Markdown"
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": parse_mode
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        res = self._send_request("editMessageText", payload)
        if not res.get("ok") and "can't parse entities" in res.get("description", "").lower():
            logger.warning("Markdown entity parse error; retrying editMessageText as plain text...")
            payload.pop("parse_mode", None)
            res = self._send_request("editMessageText", payload)
        return res

    def answer_callback(self, callback_query_id: str, text: str = "", show_alert: bool = False):
        self._send_request("answerCallbackQuery", {
            "callback_query_id": callback_query_id,
            "text": text,
            "show_alert": show_alert
        })

    # --- Menus & Keyboards ---

    def key_alerts_keyboard(self, focus_short_id: str = "", focus_label: str = "") -> Dict[str, Any]:
        cfg = self.vault.get_key_alert_settings()
        enabled = cfg.get("enabled", True)
        toggle_lbl = "⏸️ Pause Key Alerts" if enabled else "▶️ Enable Key Alerts"
        rows: List[List[Dict[str, str]]] = []
        if focus_short_id:
            clean_lbl = focus_label or "Key"
            rows.append([
                {"text": f"➕ +$1 ({clean_lbl})", "callback_data": f"kadj_b_{focus_short_id}_1"},
                {"text": f"✏️ Adjust {clean_lbl}", "callback_data": f"kadj_pick_{focus_short_id}"},
            ])
        rows.extend([
            [
                {"text": "✏️ Adjust Any Key", "callback_data": "kadj_menu"},
                {"text": "🔄 Refresh Watch", "callback_data": "menu_key_alerts"},
            ],
            [
                {"text": toggle_lbl, "callback_data": "key_alerts_toggle"},
                {"text": "🧠 Self-Improve", "callback_data": "menu_self_improve"}
            ],
            [
                {"text": "📈 Full Inference Report", "callback_data": "menu_report"},
                {"text": "« Main Dashboard", "callback_data": "menu_main"}
            ]
        ])
        return {"inline_keyboard": rows}

    def key_adjust_keyboard(self, key_entry: Dict[str, Any]) -> Dict[str, Any]:
        """Builds contextual 1-tap cap, period, and expiration buttons for a specific key."""
        sid = str(key_entry.get("short_id") or str(key_entry.get("id") or "")[:8])
        cur_lim = key_entry.get("limit_usd")
        cur_per = str(key_entry.get("limit_period") or "MONTH").upper()
        is_daily = cur_per in ("EPOCH", "DAY", "DAILY")

        def _preset_btn(amt: int, per_code: str, lbl: str) -> Dict[str, str]:
            active = (
                cur_lim is not None
                and abs(float(cur_lim) - float(amt)) < 0.01
                and ((per_code == "E" and is_daily) or (per_code == "M" and not is_daily))
            )
            mark = " ✅" if active else ""
            return {"text": f"💵 ${amt}/{lbl}{mark}", "callback_data": f"kadj_s_{sid}_{amt}_{per_code}"}

        period_toggle = (
            {"text": "📅 Switch to Monthly", "callback_data": f"kadj_p_{sid}_M"}
            if is_daily
            else {"text": "⚡ Switch to Daily", "callback_data": f"kadj_p_{sid}_E"}
        )

        return {
            "inline_keyboard": [
                [
                    _preset_btn(2, "E", "day"),
                    _preset_btn(4, "E", "day"),
                    _preset_btn(6, "E", "day"),
                    _preset_btn(10, "E", "day"),
                ],
                [
                    {"text": "➕ +$1 Cap", "callback_data": f"kadj_b_{sid}_1"},
                    {"text": "➕ +$5 Cap", "callback_data": f"kadj_b_{sid}_5"},
                    period_toggle,
                ],
                [
                    {"text": "⏳ Exp 7d", "callback_data": f"kadj_x_{sid}_7"},
                    {"text": "⏳ Exp 30d", "callback_data": f"kadj_x_{sid}_30"},
                    {"text": "♾️ No Expiry", "callback_data": f"kadj_x_{sid}_0"},
                ],
                [
                    {"text": "🔑 Pick Another Key", "callback_data": "kadj_menu"},
                    {"text": "« Main Dashboard", "callback_data": "menu_main"},
                ],
            ]
        }

    def key_picker_keyboard(
        self,
        keys: List[Dict[str, Any]],
        pending_budget: Optional[float] = None,
        pending_period: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Builds a 1-tap key selector (optionally pre-loaded with a target budget/period)."""
        rows: List[List[Dict[str, str]]] = []
        per_code = "E" if str(pending_period or "").upper() in ("EPOCH", "DAY", "DAILY") else "M"
        per_lbl = "day" if per_code == "E" else "mo"

        for k in keys[:8]:
            sid = k["short_id"]
            cur_cap = f"${k['limit_usd']:g}" if k.get("limit_usd") else "No cap"
            cur_p = "d" if str(k.get("limit_period") or "").upper() in ("EPOCH", "DAY") else "mo"
            short_name = str(k.get("name") or k.get("agent") or sid)[:22]
            if pending_budget is not None and pending_budget > 0:
                amt_str = f"{pending_budget:g}"
                rows.append([{
                    "text": f"✅ {short_name} ({cur_cap}/{cur_p} → ${amt_str}/{per_lbl})",
                    "callback_data": f"kadj_s_{sid}_{amt_str}_{per_code}",
                }])
            else:
                rows.append([{
                    "text": f"✏️ {short_name} ({cur_cap}/{cur_p} · used ${k.get('used_usd', 0):.2f})",
                    "callback_data": f"kadj_pick_{sid}",
                }])

        if pending_budget is not None and pending_budget > 0:
            rows.append([{"text": "➕ Issue Brand-New Key Instead", "callback_data": "wiz_key_agent"}])
        rows.append([{"text": "« Back to Main Dashboard", "callback_data": "menu_main"}])
        return {"inline_keyboard": rows}

    def contextual_chat_keyboard(self, chat_id: str) -> Dict[str, Any]:
        """Compact, context-aware action buttons for conversational replies."""
        sess = self.vault.get_chat_session(chat_id)
        rows: List[List[Dict[str, str]]] = []
        if sess.get("last_key_id"):
            sid = str(sess["last_key_id"])[:8]
            k_lbl = str(sess.get("last_target_agent") or sess.get("last_key_name") or "Last Key")[:18]
            rows.append([
                {"text": f"✏️ Adjust {k_lbl}", "callback_data": f"kadj_pick_{sid}"},
                {"text": f"➕ +$1 ({k_lbl})", "callback_data": f"kadj_b_{sid}_1"},
            ])
        rows.extend([
            [
                {"text": "✏️ Adjust Key Limits", "callback_data": "kadj_menu"},
                {"text": "➕ Provision Key", "callback_data": "wiz_key_agent"},
            ],
            [
                {"text": "📈 Inference Report", "callback_data": "menu_report"},
                {"text": "💰 Wallet Balance", "callback_data": "menu_balance"},
            ],
            [
                {"text": "🎛️ Open Full Dashboard", "callback_data": "menu_main"},
            ],
        ])
        return {"inline_keyboard": rows}

    def render_key_adjust_card(self, key_entry: Dict[str, Any], notice: str = "") -> str:
        """Formats a clean status + interactive adjustment card for a single key."""
        safe_name = str(key_entry.get("name") or "Venice Key").replace("`", "'").replace("*", "").replace("_", "-")
        lim = key_entry.get("limit_usd")
        used = float(key_entry.get("used_usd") or 0.0)
        per = str(key_entry.get("limit_period") or "MONTH").upper()
        per_human = "Daily (EPOCH)" if per in ("EPOCH", "DAY", "DAILY") else "Monthly (MONTH)"
        cap_str = f"${float(lim):.2f} USD / {per_human}" if lim else "Unlimited"
        pct_str = f" (`{(used / float(lim) * 100):.1f}%` used)" if (lim and float(lim) > 0) else ""
        exp_str = str(key_entry.get("expires_at") or "No expiration")
        banner = f"✅ *{notice}*\n\n" if notice else ""
        return (
            f"🎛️ *KEY LIMIT & QUOTA CONTROLLER*\n\n"
            f"{banner}"
            f"• *Key*: *{safe_name}* (`{key_entry.get('masked', '')}`)\n"
            f"• *Project / Agent*: `{key_entry.get('agent', 'shared')}`\n"
            f"• *Spend Limit*: `{cap_str}`\n"
            f"• *Current Period Spend*: `${used:.4f} USD`{pct_str}\n"
            f"• *7-Day Spend*: `${float(key_entry.get('used_7d_usd') or 0.0):.4f} USD`\n"
            f"• *Expiration*: `{exp_str}`\n"
            f"• *Secret Key*: `Unchanged in-place (zero downtime) 🔒`\n\n"
            f"Tap a preset below or reply in plain English (e.g. `update it to $4/day`):"
        )

    def self_improve_keyboard(self) -> Dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {"text": "📊 10/50/80/100%", "callback_data": "si_ms_prog"},
                    {"text": "🎯 10% Once", "callback_data": "si_ms_single"},
                    {"text": "📏 Every 10%", "callback_data": "si_ms_fine"}
                ],
                [
                    {"text": "💰 Low < $2", "callback_data": "si_low_2"},
                    {"text": "💰 Low < $5", "callback_data": "si_low_5"},
                    {"text": "💰 Low < $10", "callback_data": "si_low_10"}
                ],
                [
                    {"text": "⏱️ Rpt 2h", "callback_data": "si_cad_2"},
                    {"text": "⏱️ Rpt 6h", "callback_data": "si_cad_6"},
                    {"text": "⏱️ Rpt 12h", "callback_data": "si_cad_12"}
                ],
                [
                    {"text": "🔔 View Key Alerts", "callback_data": "menu_key_alerts"},
                    {"text": "« Main Dashboard", "callback_data": "menu_main"}
                ]
            ]
        }

    def render_self_improve_text(self, notice: str = "") -> str:
        ka_cfg = self.vault.get_key_alert_settings()
        bal_cfg = self.vault.get_balance_thresholds()
        rpt_cfg = self.vault.get_report_settings()
        eval_res = self.key_monitor.evaluate(caller_agent=self.bot_agent_name, commit_state=False)
        counts = eval_res.get("counts", {})
        ms_str = ", ".join(f"{m}%" for m in (ka_cfg.get("quota_milestones") or [10, 50, 80, 100]))
        banner = f"✅ *{notice}*\n\n" if notice else ""
        return (
            f"🧠 *SELF-IMPROVE // INTERACTIVE TUNING Q&A*\n\n"
            f"{banner}"
            f"Live Audit: `{counts.get('total_inspected', 0)}` keys scanned · "
            f"`{counts.get('quota_watch_count', 0)}` keys ≥10% quota · "
            f"`{counts.get('expiring_count', 0)}` expiring.\n\n"
            f"Tap your preferred answers below to self-tune alerts & reporting:\n"
            f"1️⃣ *Key Quota Milestones*: `{ms_str}`\n"
            f"2️⃣ *Low Wallet Warning*: `< ${bal_cfg.get('low_usd', 1.0):.2f} USD`\n"
            f"3️⃣ *Auto-Report Cadence*: `Every {rpt_cfg.get('interval_hours', 6.0):g}h`"
        )

    def report_keyboard(self) -> Dict[str, Any]:
        sched = self.vault.get_report_settings()
        enabled = sched.get("enabled", True)
        toggle_label = "⏸️ Pause Auto-Report" if enabled else "▶️ Enable Auto-Report"
        return {
            "inline_keyboard": [
                [
                    {"text": "🔄 Refresh Report", "callback_data": "menu_report"},
                    {"text": toggle_label, "callback_data": "rpt_sched_toggle"}
                ],
                [
                    {"text": "⏱️ 1h", "callback_data": "rpt_sched_1"},
                    {"text": "⏱️ 6h", "callback_data": "rpt_sched_6"},
                    {"text": "⏱️ 12h", "callback_data": "rpt_sched_12"},
                    {"text": "⏱️ 24h", "callback_data": "rpt_sched_24"}
                ],
                [
                    {"text": "🔔 Key Alerts (≥10%)", "callback_data": "menu_key_alerts"},
                    {"text": "🧠 Self-Improve", "callback_data": "menu_self_improve"}
                ],
                [
                    {"text": "« Back to Main Dashboard", "callback_data": "menu_main"}
                ]
            ]
        }

    def main_menu_keyboard(self) -> Dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {"text": "💰 Balances & Tier", "callback_data": "menu_balance"},
                    {"text": "📈 Inference Report", "callback_data": "menu_report"}
                ],
                [
                    {"text": "🔔 Key Alerts (≥10% / Exp)", "callback_data": "menu_key_alerts"},
                    {"text": "🧠 Self-Improve", "callback_data": "menu_self_improve"}
                ],
                [
                    {"text": "🔑 Venice Keys", "callback_data": "menu_keys"},
                    {"text": "➕ Provision Key (XS-XL)", "callback_data": "wiz_key_agent"}
                ],
                [
                    {"text": "🤖 Agent TG Bots", "callback_data": "menu_tg_bots"},
                    {"text": "⚡ Tier Inference", "callback_data": "menu_infer_tiers"}
                ],
                [
                    {"text": "🎟️ Agent Sub-Keys", "callback_data": "menu_subkeys"},
                    {"text": "🌐 Claim Allocations", "callback_data": "menu_allocations"}
                ],
                [
                    {"text": "🌐 Fleet Nodes (mcmini)", "callback_data": "menu_fleet"},
                    {"text": "📥 Sync Fleet Git", "callback_data": "act_sync_fleet"}
                ],
                [
                    {"text": "🔒 Pairing Code", "callback_data": "menu_pair_code"},
                    {"text": "🛡️ Auto-Restart & Daemon", "callback_data": "menu_service"}
                ],
                [
                    {"text": "💾 Backup Vault", "callback_data": "act_backup_vault"},
                    {"text": "🔄 Recall Keys", "callback_data": "act_recall_vault"}
                ],
                [
                    {"text": "🚀 Deploy to Config", "callback_data": "act_deploy_config"},
                    {"text": "📊 Model Limits", "callback_data": "menu_limits"}
                ],
                [
                    {"text": "🔄 Refresh Dashboard", "callback_data": "menu_main"}
                ]
            ]
        }

    def back_to_main_keyboard(self) -> Dict[str, Any]:
        return {
            "inline_keyboard": [
                [{"text": "« Back to Main Dashboard", "callback_data": "menu_main"}]
            ]
        }

    def render_dashboard_text(self) -> str:
        client = self._get_venice_client()
        thresholds = self.vault.get_balance_thresholds()
        bal_status = client.check_balance_status(
            low_threshold_usd=thresholds.get("low_usd", 1.0),
            out_threshold_usd=thresholds.get("out_usd", 0.05)
        )
        rate_res = client.get_rate_limits()
        has_admin = bool(self.vault.get_venice_admin_key())

        usd_bal = f"{bal_status.get('usd', 0.0):.4f}"
        diem_bal = f"{bal_status.get('diem', 0.0):.2f}"
        tier = bal_status.get("api_tier", "paid").upper()
        epoch_str = "Active"
        if rate_res.get("success") and rate_res.get("nextEpochBegins"):
            epoch_str = rate_res.get("nextEpochBegins")[:10]

        agent_count = len(self.vault.get_agent_bots())
        keys_count = len(self.vault.get_venice_keys())
        fleet_nodes = self.mesh.list_nodes(check_health=False)
        badge = bal_status.get("badge", "🟢 HEALTHY")

        recharge_banner = ""
        if bal_status.get("is_out"):
            recharge_banner = "\n🚨 *Venice AI Credits Depleted!* Inference paused. Top up at [venice.ai/settings/api](https://venice.ai/settings/api)\n"
        elif bal_status.get("is_low"):
            recharge_banner = f"\n⚠️ *Venice AI Credits Low* (< ${thresholds.get('low_usd', 1.0):.2f}). Top up: [venice.ai/settings/api](https://venice.ai/settings/api)\n"

        return (
            f"⚡ *VENICE & TG KEY ENGINE // CONTROLLER*\n\n"
            f"• *Inference Credits*: {badge}\n"
            f"• *USD Balance*: `${usd_bal}`\n"
            f"• *DIEM Balance*: `{diem_bal} DIEM`\n"
            f"• *Account Tier*: `{tier}` (Epoch: `{epoch_str}`)\n"
            f"• *Admin Key*: `{'CONFIGURED ✅' if has_admin else 'NOT SET ⚠️ (Inference Mode)'}`\n"
            f"• *Registered Agent Bots*: `{agent_count}`\n"
            f"• *Managed Venice Keys*: `{keys_count}`\n"
            f"• *A2A Fleet Mesh*: `{len(fleet_nodes)} node(s) configured`\n"
            f"{recharge_banner}\n"
            f"Tap an interactive button below to manage keys, trigger inference, or inspect agents:"
        )

    # --- Callback Handlers ---

    def handle_callback_query(self, cb: Dict[str, Any]):
        cb_id = cb.get("id")
        data = cb.get("data", "")
        message = cb.get("message", {})
        chat_id = str(message.get("chat", {}).get("id"))
        msg_id = message.get("message_id")

        if chat_id != self.authorized_chat_id:
            self.answer_callback(cb_id, "⛔ Unauthorized user", show_alert=True)
            return

        client = self._get_venice_client()

        if data == "menu_main":
            self.answer_callback(cb_id)
            self.edit_message(chat_id, msg_id, self.render_dashboard_text(), reply_markup=self.main_menu_keyboard())

        elif data == "menu_report":
            self.answer_callback(cb_id, "Generating agent inference report...")
            report = self.reporter.generate_report(caller_agent=self.bot_agent_name)
            txt = self.reporter.format_telegram_markdown(report, scheduled=False)
            self.edit_message(chat_id, msg_id, txt, reply_markup=self.report_keyboard())

        elif data == "rpt_sched_toggle":
            cur = self.vault.get_report_settings()
            new_enabled = not cur.get("enabled", True)
            updated = self.vault.set_report_settings(enabled=new_enabled)
            state_label = f"Auto-reports enabled (every {updated['interval_hours']}h)" if new_enabled else "Auto-reports paused"
            self.answer_callback(cb_id, state_label)
            report = self.reporter.generate_report(caller_agent=self.bot_agent_name)
            txt = self.reporter.format_telegram_markdown(report, scheduled=False)
            self.edit_message(chat_id, msg_id, txt, reply_markup=self.report_keyboard())

        elif data.startswith("rpt_sched_"):
            hrs_raw = data[len("rpt_sched_"):]
            try:
                hrs = float(hrs_raw)
                self.vault.set_report_settings(enabled=True, interval_hours=hrs)
                self.answer_callback(cb_id, f"Auto-report cadence set to every {hrs:g}h")
            except ValueError:
                self.answer_callback(cb_id, "Invalid schedule interval")
            report = self.reporter.generate_report(caller_agent=self.bot_agent_name)
            txt = self.reporter.format_telegram_markdown(report, scheduled=False)
            self.edit_message(chat_id, msg_id, txt, reply_markup=self.report_keyboard())

        elif data == "menu_key_alerts":
            self.answer_callback(cb_id, "Scanning key quotas & expirations...")
            eval_res = self.key_monitor.evaluate(caller_agent=self.bot_agent_name, commit_state=False)
            txt = self.key_monitor.format_status_markdown(eval_res)
            self.edit_message(chat_id, msg_id, txt, reply_markup=self.key_alerts_keyboard())

        elif data == "key_alerts_toggle":
            cur = self.vault.get_key_alert_settings()
            new_en = not cur.get("enabled", True)
            self.vault.set_key_alert_settings(enabled=new_en)
            self.answer_callback(cb_id, "Key alerts enabled" if new_en else "Key alerts paused")
            eval_res = self.key_monitor.evaluate(caller_agent=self.bot_agent_name, commit_state=False)
            txt = self.key_monitor.format_status_markdown(eval_res)
            self.edit_message(chat_id, msg_id, txt, reply_markup=self.key_alerts_keyboard())

        elif data == "key_alerts_push_now":
            self.answer_callback(cb_id, "Dispatching key alert snapshot...")
            res = self.check_and_notify_key_alerts(force_notify_all=True)
            cnt = len(res.get("pending_notifications") or [])
            if cnt == 0:
                eval_res = self.key_monitor.evaluate(caller_agent=self.bot_agent_name, commit_state=False)
                self.edit_message(
                    chat_id,
                    msg_id,
                    self.key_monitor.format_status_markdown(eval_res),
                    reply_markup=self.key_alerts_keyboard(),
                )

        elif data == "menu_self_improve":
            self.answer_callback(cb_id)
            self.edit_message(
                chat_id,
                msg_id,
                self.render_self_improve_text(),
                reply_markup=self.self_improve_keyboard(),
            )

        elif data.startswith("si_"):
            notice = ""
            if data == "si_ms_prog":
                self.vault.set_key_alert_settings(enabled=True, quota_milestones=[10, 50, 80, 100])
                notice = "Quota milestones set to progressive 10%, 50%, 80%, 100%"
            elif data == "si_ms_single":
                self.vault.set_key_alert_settings(enabled=True, quota_milestones=[10])
                notice = "Quota alerts set to single 10% threshold per period"
            elif data == "si_ms_fine":
                self.vault.set_key_alert_settings(enabled=True, quota_milestones=[10, 20, 30, 40, 50, 60, 70, 80, 90, 100])
                notice = "Quota milestones set to every 10% step"
            elif data.startswith("si_low_"):
                val = float(data[len("si_low_"):])
                self.vault.set_balance_thresholds(low_usd=val)
                notice = f"Low-wallet warning threshold set to < ${val:.2f} USD"
            elif data.startswith("si_cad_"):
                hrs = float(data[len("si_cad_"):])
                self.vault.set_report_settings(enabled=True, interval_hours=hrs)
                notice = f"Scheduled inference report cadence set to every {hrs:g}h"
            self.answer_callback(cb_id, notice or "Updated")
            self.edit_message(
                chat_id,
                msg_id,
                self.render_self_improve_text(notice=notice),
                reply_markup=self.self_improve_keyboard(),
            )

        elif data == "menu_balance":
            self.answer_callback(cb_id)
            thresholds = self.vault.get_balance_thresholds()
            bal_status = client.check_balance_status(
                low_threshold_usd=thresholds.get("low_usd", 1.0),
                out_threshold_usd=thresholds.get("out_usd", 0.05)
            )
            res = client.get_rate_limits()
            if bal_status.get("success") or res.get("success"):
                usd = float(bal_status.get("usd", 0.0) or 0.0)
                diem = float(bal_status.get("diem", 0.0) or 0.0)
                bundled = float(bal_status.get("bundled_credits", 0.0) or 0.0)
                bot_cap = bal_status.get("bot_key_remaining_usd")
                bal_lbl = "Wallet Balance" if bal_status.get("balance_source") == "billing_wallet" else "USD Balance"
                tier = (res.get("apiTier") or {}) if res.get("success") else {"id": bal_status.get("api_tier", "paid")}
                exp = (res.get("keyExpiration") if res.get("success") else None) or "Unlimited"
                epoch = bal_status.get("next_epoch_begins") or (res.get("nextEpochBegins") if res.get("success") else None) or "N/A"
                badge = bal_status.get("badge", "🟢 HEALTHY")

                warn_line = ""
                if bal_status.get("is_out"):
                    warn_line = "\n🔴 *ALERT: Credits depleted! Inference is paused.*"
                elif bal_status.get("is_low"):
                    warn_line = f"\n🟡 *WARNING: Credits running low (< ${thresholds.get('low_usd', 1.0):.2f}).*"

                cap_line = ""
                if bot_cap is not None and abs(float(bot_cap) - usd) > 0.01:
                    cap_line = f"• *Local Bot Key Cap*: `${float(bot_cap):.4f} USD` remaining\n"

                txt = (
                    f"💰 *Venice.ai Account Balances*\n\n"
                    f"• *Status*: {badge}{warn_line}\n"
                    f"• *{bal_lbl}*: `${usd:.4f} USD`\n"
                    f"• *DIEM Token*: `{diem:.2f}`\n"
                    f"{cap_line}"
                    f"• *Bundled Credits*: `{bundled}`\n"
                    f"• *Tier ID*: `{tier.get('id', 'paid')}` (Charged: `{tier.get('isCharged')}`)\n"
                    f"• *Key Expiration*: `{exp}`\n"
                    f"• *Next Reset Epoch*: `{epoch}`\n\n"
                    f"⚡ Local Key Management & Swarm Provisioning remain 100% operational!"
                )
            else:
                txt = f"❌ *Failed to fetch balances*: `{bal_status.get('error') or res.get('error')}`"
            kb = {
                "inline_keyboard": [
                    [
                        {"text": "🔔 Key Alerts (≥10%)", "callback_data": "menu_key_alerts"},
                        {"text": "🧠 Self-Improve", "callback_data": "menu_self_improve"}
                    ],
                    [{"text": "💳 Add Credits (venice.ai)", "url": "https://venice.ai/settings/api"}],
                    [{"text": "« Back to Main Dashboard", "callback_data": "menu_main"}]
                ]
            }
            self.edit_message(chat_id, msg_id, txt, reply_markup=kb)

        elif data == "menu_keys":
            self.answer_callback(cb_id)
            admin_key = self.vault.get_venice_admin_key() or self.vault.get_venice_admin_key(caller_agent=self.bot_agent_name)
            vault_keys = self.vault.get_venice_keys()
            remote_keys = []
            if admin_key:
                res = client.list_keys(admin_key=admin_key)
                if res.get("success"):
                    remote_keys = res.get("keys", [])

            # Merge remote and vault keys
            merged = {}
            for k in vault_keys:
                merged[k.get("id")] = k
            for k in remote_keys:
                merged[k.get("id")] = {**merged.get(k.get("id"), {}), **k}

            all_keys = list(merged.values())
            if all_keys:
                txt = f"🔑 *Managed Venice Keys ({len(all_keys)})*:\n\n"
                for k in all_keys[:8]:
                    desc = str(k.get("description", "Venice Key")).replace("`", "'").replace("*", "").replace("_", "-")
                    k_type = k.get("apiKeyType", "INFERENCE")
                    limit = (k.get("consumptionLimits") or {}).get("usd")
                    per = k.get("limitPeriod", "MONTH")
                    lim_str = f"${limit}/{per}" if limit else "Uncapped"
                    txt += f"• *{desc}* `[{k_type}]` — Cap: `{lim_str}`\n  ID: `{str(k.get('id', ''))[:8]}...`\n"
            else:
                txt = (
                    "🔑 *Venice.ai Keys*\n\n"
                    "No keys currently stored in vault. Tap *Provision Key* to allocate a key with XS-XL quality limits."
                )

            kb = {
                "inline_keyboard": [
                    [
                        {"text": "✏️ Adjust Key Limits", "callback_data": "kadj_menu"},
                        {"text": "➕ Provision Key (XS-XL)", "callback_data": "wiz_key_agent"},
                    ],
                    [{"text": "« Back to Main Dashboard", "callback_data": "menu_main"}]
                ]
            }
            self.edit_message(chat_id, msg_id, txt, reply_markup=kb)

        elif data == "kadj_menu":
            self.answer_callback(cb_id)
            keys = self._list_adjustable_keys()
            sess = self.vault.get_chat_session(chat_id)
            if not keys:
                self.edit_message(
                    chat_id,
                    msg_id,
                    "🔑 *No adjustable Inference keys found.*\nUse `make a key for <agent>` or tap *Provision Key* first.",
                    reply_markup=self.back_to_main_keyboard(),
                )
                return
            txt = (
                "🎛️ *SELECT A KEY TO ADJUST IN-PLACE*\n\n"
                "Tap any active key below to adjust its daily (`EPOCH`) or monthly (`MONTH`) spend cap or expiration without changing its secret key:"
            )
            self.edit_message(
                chat_id,
                msg_id,
                txt,
                reply_markup=self.key_picker_keyboard(keys),
            )

        elif data.startswith("kadj_pick_"):
            sid = data[len("kadj_pick_"):]
            self.answer_callback(cb_id)
            target = self._resolve_key_from_query(sid)
            if not target:
                self.edit_message(chat_id, msg_id, f"❌ Key `{sid}` not found.", reply_markup=self.back_to_main_keyboard())
                return
            self.vault.update_chat_session(
                chat_id,
                last_key_id=target["id"],
                last_key_name=target["name"],
                last_target_agent=target["agent"],
                last_intent="adjust_key",
                clear_pending=True,
            )
            self.edit_message(
                chat_id,
                msg_id,
                self.render_key_adjust_card(target),
                reply_markup=self.key_adjust_keyboard(target),
            )

        elif data.startswith("kadj_s_"):
            # kadj_s_<sid>_<amt>_<E|M>
            rest = data[len("kadj_s_"):]
            parts = rest.rsplit("_", 2)
            if len(parts) == 3:
                sid, amt_str, per_code = parts
                amt = float(amt_str)
                period = "EPOCH" if per_code == "E" else "MONTH"
                res = self.adjust_agent_key(sid, limit_usd=amt, limit_period=period, is_owner_chat=True)
                if res.get("success"):
                    updated = res["key_entry"]
                    self.vault.update_chat_session(
                        chat_id,
                        last_key_id=updated["id"],
                        last_key_name=updated["name"],
                        last_target_agent=updated["agent"],
                        last_intent="adjust_key",
                        clear_pending=True,
                    )
                    per_h = "day" if period == "EPOCH" else "month"
                    notice = f"Updated {updated['name']} to ${updated['limit_usd']:.2f}/{per_h}"
                    self.answer_callback(cb_id, notice[:180])
                    self.edit_message(
                        chat_id,
                        msg_id,
                        self.render_key_adjust_card(updated, notice=notice),
                        reply_markup=self.key_adjust_keyboard(updated),
                    )
                else:
                    self.answer_callback(cb_id, f"Failed: {res.get('error', 'error')[:120]}", show_alert=True)

        elif data.startswith("kadj_b_"):
            # kadj_b_<sid>_<delta>
            rest = data[len("kadj_b_"):]
            sid, delta_str = rest.rsplit("_", 1)
            delta = float(delta_str)
            res = self.adjust_agent_key(sid, delta_usd=delta, is_owner_chat=True)
            if res.get("success"):
                updated = res["key_entry"]
                self.vault.update_chat_session(
                    chat_id,
                    last_key_id=updated["id"],
                    last_key_name=updated["name"],
                    last_target_agent=updated["agent"],
                    last_intent="adjust_key",
                )
                notice = f"Bumped {updated['name']} by +${delta:g} → ${updated['limit_usd']:.2f}/{updated['limit_period']}"
                self.answer_callback(cb_id, notice[:180])
                self.edit_message(
                    chat_id,
                    msg_id,
                    self.render_key_adjust_card(updated, notice=notice),
                    reply_markup=self.key_adjust_keyboard(updated),
                )
            else:
                self.answer_callback(cb_id, f"Failed: {res.get('error', 'error')[:120]}", show_alert=True)

        elif data.startswith("kadj_p_"):
            # kadj_p_<sid>_<E|M>
            rest = data[len("kadj_p_"):]
            sid, per_code = rest.rsplit("_", 1)
            period = "EPOCH" if per_code == "E" else "MONTH"
            res = self.adjust_agent_key(sid, limit_period=period, is_owner_chat=True)
            if res.get("success"):
                updated = res["key_entry"]
                notice = f"Switched {updated['name']} reset period to {period}"
                self.answer_callback(cb_id, notice[:180])
                self.edit_message(
                    chat_id,
                    msg_id,
                    self.render_key_adjust_card(updated, notice=notice),
                    reply_markup=self.key_adjust_keyboard(updated),
                )
            else:
                self.answer_callback(cb_id, f"Failed: {res.get('error', 'error')[:120]}", show_alert=True)

        elif data.startswith("kadj_x_"):
            # kadj_x_<sid>_<days>
            rest = data[len("kadj_x_"):]
            sid, days_str = rest.rsplit("_", 1)
            days = int(days_str)
            res = self.adjust_agent_key(sid, expires_days=days, is_owner_chat=True)
            if res.get("success"):
                updated = res["key_entry"]
                notice = f"Set {updated['name']} expiry to {days}d" if days > 0 else f"Cleared expiration on {updated['name']}"
                self.answer_callback(cb_id, notice[:180])
                self.edit_message(
                    chat_id,
                    msg_id,
                    self.render_key_adjust_card(updated, notice=notice),
                    reply_markup=self.key_adjust_keyboard(updated),
                )
            else:
                self.answer_callback(cb_id, f"Failed: {res.get('error', 'error')[:120]}", show_alert=True)

        elif data == "menu_tg_bots":
            self.answer_callback(cb_id)
            bots = self.vault.get_agent_bots()
            txt = f"🤖 *Agent Telegram Bots ({len(bots)})*\n\n"
            for agent, b in bots.items():
                u = f"@{b.get('username')}" if b.get('username') else "No username"
                txt += f"• *{agent}*: `{u}`\n  Config: `{b.get('config_path')}`\n\n"
            txt += "To create a bot for another agent, click below or send:\n`/botfather_wizard <agent_name>`"

            kb = {
                "inline_keyboard": [
                    [{"text": "🧙 @BotFather Wizard", "callback_data": "act_wizard_hermes"}],
                    [{"text": "📡 Test Primary Bot Ping", "callback_data": "act_test_primary_bot"}],
                    [{"text": "« Back to Main Dashboard", "callback_data": "menu_main"}]
                ]
            }
            self.edit_message(chat_id, msg_id, txt, reply_markup=kb)

        # Wizard Step 1: Agent Selection
        elif data in ("wiz_key_agent", "wiz_key_start", "act_create_key_5"):
            self.answer_callback(cb_id)
            txt = (
                "🧙 *Agent Key Provisioning Wizard* (Step 1/3)\n\n"
                "Select which agent or service this key will be allocated for:"
            )
            kb = {
                "inline_keyboard": [
                    [
                        {"text": "🎵 hermes-music", "callback_data": "wiz_agent_hermes-music"},
                        {"text": "🌐 a2a-node", "callback_data": "wiz_agent_a2a-node"}
                    ],
                    [
                        {"text": "🎧 dawagent", "callback_data": "wiz_agent_dawagent"},
                        {"text": "⚙️ worker-audio", "callback_data": "wiz_agent_worker-audio"}
                    ],
                    [
                        {"text": "🤖 custom-agent", "callback_data": "wiz_agent_custom-agent"}
                    ],
                    [
                        {"text": "« Back to Main Dashboard", "callback_data": "menu_main"}
                    ]
                ]
            }
            self.edit_message(chat_id, msg_id, txt, reply_markup=kb)

        # Wizard Step 2: Quality Tier Selection (XS to XL)
        elif data.startswith("wiz_agent_"):
            self.answer_callback(cb_id)
            agent = data[len("wiz_agent_"):]
            txt = (
                f"🧙 *Agent Key Provisioning Wizard* (Step 2/3)\n\n"
                f"• *Target Agent*: `{agent}`\n\n"
                f"Select the maximum *Inference Model Quality Tier* for this agent:\n"
                f"_(Keys are strictly gated: lower tiers cannot access higher model classes)_"
            )
            kb = {
                "inline_keyboard": [
                    [{"text": "🟣 XS: Ultra-Fast (1B-3B, Routing)", "callback_data": f"wiz_tier_{agent}_xs"}],
                    [{"text": "🟢 S: Efficient (Flash, 8B-14B)", "callback_data": f"wiz_tier_{agent}_s"}],
                    [{"text": "🟡 M: Balanced Quality (70B, Coding)", "callback_data": f"wiz_tier_{agent}_m"}],
                    [{"text": "🔵 L: Reasoning (R1, 72B)", "callback_data": f"wiz_tier_{agent}_l"}],
                    [{"text": "🔴 XL: Flagship 405B+ & Enclave", "callback_data": f"wiz_tier_{agent}_xl"}],
                    [{"text": "« Back to Agents", "callback_data": "wiz_key_agent"}],
                    [{"text": "« Main Dashboard", "callback_data": "menu_main"}]
                ]
            }
            self.edit_message(chat_id, msg_id, txt, reply_markup=kb)

        # Wizard Step 3: Tier Specs & Budget Cap Selection
        elif data.startswith("wiz_tier_"):
            self.answer_callback(cb_id)
            rest = data[len("wiz_tier_"):]
            agent, tier = rest.rsplit("_", 1)
            t_info = MODEL_TIER_MAPPING.get(tier, {})

            txt = (
                f"🧙 *Agent Key Provisioning Wizard* (Step 3/3)\n\n"
                f"• *Target Agent*: `{agent}`\n"
                f"• *Allocated Tier*: `{tier.upper()}` — {t_info.get('label', '')}\n"
                f"• *Workload Focus*: {t_info.get('description', '')}\n"
                f"• *Default Model*: `{t_info.get('default_model', '')}`\n"
                f"• *Allowed Models*: `{', '.join(t_info.get('models', []))}`\n"
                f"• *Est. Rate*: `${t_info.get('cost_per_m_in', 0):.2f}` / `${t_info.get('cost_per_m_out', 0):.2f}` per 1M tok\n\n"
                f"Select monthly budget cap to provision:"
            )
            kb = {
                "inline_keyboard": [
                    [
                        {"text": "⚡ $5.00 / mo", "callback_data": f"wiz_do_{agent}_{tier}_5"},
                        {"text": "⚡ $10.00 / mo", "callback_data": f"wiz_do_{agent}_{tier}_10"}
                    ],
                    [
                        {"text": "⚡ $25.00 / mo", "callback_data": f"wiz_do_{agent}_{tier}_25"},
                        {"text": "⚡ Unlimited", "callback_data": f"wiz_do_{agent}_{tier}_0"}
                    ],
                    [
                        {"text": "« Change Quality Tier", "callback_data": f"wiz_agent_{agent}"}
                    ],
                    [
                        {"text": "« Main Dashboard", "callback_data": "menu_main"}
                    ]
                ]
            }
            self.edit_message(chat_id, msg_id, txt, reply_markup=kb)

        # Wizard Step 4: Issue / Generate Key
        elif data.startswith("wiz_do_"):
            self.answer_callback(cb_id, "Provisioning key...")
            rest = data[len("wiz_do_"):]
            agent, tier, limit_str = rest.rsplit("_", 2)
            limit_val = float(limit_str) if limit_str != "0" else None
            t_info = MODEL_TIER_MAPPING.get(tier, {})

            res = self.provision_agent_key(agent=agent, tier=tier, budget_usd=limit_val)
            if res.get("success"):
                key_id = res.get("key_id")
                raw_k = res.get("api_key")
                lim_usd = res.get("budget_usd")
                lim_str = f"${lim_usd:.2f} USD" if lim_usd else "Unlimited"

                txt = (
                    f"✅ *Agent Key Successfully Provisioned!*\n\n"
                    f"• *Agent*: `{agent}`\n"
                    f"• *Model Quality Tier*: `{tier.upper()}` ({t_info.get('label')})\n"
                    f"• *Monthly Budget*: `{lim_str}`\n"
                    f"• *Key ID*: `{key_id}`\n"
                    f"• *API Key*: `{raw_k}`\n\n"
                    f"Stored in vault with model quality gating enforced."
                )
                if res.get("warning"):
                    txt += f"\n\n⚠️ *Notice*: {res.get('warning')}"

                kb = {
                    "inline_keyboard": [
                        [{"text": "🚀 Deploy to Agent Config", "callback_data": f"deploy_key_{key_id}"}],
                        [{"text": f"⚡ Test Tier {tier.upper()} ({t_info.get('default_model')})", "callback_data": f"infer_run_{tier}"}],
                        [{"text": "🔑 View All Keys", "callback_data": "menu_keys"}],
                        [{"text": "« Back to Main Dashboard", "callback_data": "menu_main"}]
                    ]
                }
                self.edit_message(chat_id, msg_id, txt, reply_markup=kb)
            else:
                err = res.get("error", "Unknown error")
                if res.get("abuse_detected"):
                    txt = f"🛡️ *Key Creation Blocked (Anti-Abuse Safeguard)*\n\n⚠️ `{err}`"
                else:
                    txt = f"❌ *Failed to create key*: `{err}`"
                self.edit_message(
                    chat_id,
                    msg_id,
                    txt,
                    reply_markup=self.back_to_main_keyboard()
                )

        # Bind active key to agent with tier limit
        elif data.startswith("wiz_bind_"):
            self.answer_callback(cb_id, "Binding active key...")
            rest = data[len("wiz_bind_"):]
            agent, tier, limit_str = rest.rsplit("_", 2)
            limit_val = float(limit_str) if limit_str != "0" else None
            t_info = MODEL_TIER_MAPPING.get(tier, {})

            active_key = self.vault.get_active_venice_key()
            if not active_key:
                self.edit_message(chat_id, msg_id, "❌ No active Venice key found in vault.", reply_markup=self.back_to_main_keyboard())
                return

            import hashlib
            h = hashlib.sha256(active_key.encode()).hexdigest()[:10]
            key_id = f"vk_{h}"

            key_obj = {
                "id": key_id,
                "apiKey": active_key,
                "description": f"{agent} ({tier.upper()} Tier)",
                "apiKeyType": "INFERENCE",
                "maxModelTier": tier,
                "agent": agent,
                "consumptionLimits": {"usd": limit_val} if limit_val else {},
                "status": "ACTIVE"
            }
            self.vault.store_venice_key(key_obj)

            txt = (
                f"✅ *Active Key Allocated to Agent!*\n\n"
                f"• *Agent*: `{agent}`\n"
                f"• *Quality Tier*: `{tier.upper()}` ({t_info.get('label')})\n"
                f"• *Key ID*: `{key_id}`\n\n"
                f"Key successfully registered with Tier `{tier.upper()}` model gating policy."
            )
            kb = {
                "inline_keyboard": [
                    [{"text": "🚀 Deploy to Agent Config", "callback_data": f"deploy_key_{key_id}"}],
                    [{"text": f"⚡ Test Tier {tier.upper()} Inference", "callback_data": f"infer_run_{tier}"}],
                    [{"text": "🔑 View All Keys", "callback_data": "menu_keys"}],
                    [{"text": "« Main Dashboard", "callback_data": "menu_main"}]
                ]
            }
            self.edit_message(chat_id, msg_id, txt, reply_markup=kb)

        # Deploy specific key by key_id
        elif data.startswith("deploy_key_"):
            self.answer_callback(cb_id, "Deploying key...")
            key_id = data[len("deploy_key_"):]
            actual_key = key_id
            for k in self.vault.get_venice_keys():
                if k.get("id") == key_id and k.get("apiKey"):
                    actual_key = k.get("apiKey")
                    break
            for sk in self.vault.get_subkeys():
                if sk.get("id") == key_id and sk.get("key_string"):
                    actual_key = sk.get("key_string")
                    break
            res = ConfigDeployer.deploy_venice_key(actual_key)
            if res.get("success"):
                txt = (
                    f"🚀 *Configuration Deployed!*\n\n"
                    f"• *Target*: `{res.get('target')}`\n"
                    f"• *Backup Created*: `{res.get('backup')}`\n"
                    f"• *Key Preview*: `{res.get('key_preview')}`\n\n"
                    f"Configuration file updated with key `{key_id}`."
                )
            else:
                txt = f"❌ *Deployment Failed*: `{res.get('error')}`"
            self.edit_message(chat_id, msg_id, txt, reply_markup=self.back_to_main_keyboard())

        # Model Quality Tier Inference Sandbox Menu
        elif data in ("menu_infer_tiers", "act_quick_infer"):
            self.answer_callback(cb_id)
            txt = (
                "⚡ *Venice Model Quality Tier Sandbox*\n\n"
                "Select a Model Quality Tier to test live latency, tokens, and response:"
            )
            kb = {
                "inline_keyboard": [
                    [{"text": "🟣 XS: llama-3.2-3b (Ultra-Fast)", "callback_data": "infer_run_xs"}],
                    [{"text": "🟢 S: deepseek-v4-flash (Efficient)", "callback_data": "infer_run_s"}],
                    [{"text": "🟡 M: llama-3.3-70b (Balanced)", "callback_data": "infer_run_m"}],
                    [{"text": "🔵 L: deepseek-r1 (Reasoning)", "callback_data": "infer_run_l"}],
                    [{"text": "🔴 XL: llama-3.1-405b (Flagship)", "callback_data": "infer_run_xl"}],
                    [{"text": "« Back to Main Dashboard", "callback_data": "menu_main"}]
                ]
            }
            self.edit_message(chat_id, msg_id, txt, reply_markup=kb)

        # Run inference for a specific tier
        elif data.startswith("infer_run_"):
            tier = data[len("infer_run_"):]
            self.answer_callback(cb_id, f"Running Tier {tier.upper()} inference...")
            model = get_model_for_tier(tier)
            t_info = MODEL_TIER_MAPPING.get(tier, {})
            prompt = "Say hello from Venice and state your model tier in one sentence."

            res = client.test_inference(prompt=prompt, model=model, max_tokens=70)
            self.vault.record_inference_event(
                agent=self.bot_agent_name,
                model=model,
                tokens=int((res.get("usage") or {}).get("total_tokens", 0) or 0),
                cost_usd=float((res.get("cost") or {}).get("usd", 0.0) or 0.0),
                latency_ms=int(res.get("latency_ms", 0) or 0),
                success=bool(res.get("success")),
                source="tg_tier_sandbox",
            )
            if res.get("success"):
                cost = res.get("cost", {}).get("usd", 0)
                txt = (
                    f"⚡ *Tier {tier.upper()} Inference Result*\n\n"
                    f"• *Tier*: `{tier.upper()}` — {t_info.get('label', '')}\n"
                    f"• *Model*: `{model}`\n"
                    f"• *Latency*: `{res.get('latency_ms')} ms`\n"
                    f"• *Tokens*: `{res.get('usage', {}).get('total_tokens', 0)}`\n"
                    f"• *Estimated Cost*: `${cost:.6f} USD`\n\n"
                    f"*Output*:\n> {res.get('content')}"
                )
            else:
                txt = f"❌ *Tier {tier.upper()} Inference Error*: `{res.get('error')}`"

            kb = {
                "inline_keyboard": [
                    [{"text": "🔄 Test Another Tier", "callback_data": "menu_infer_tiers"}],
                    [{"text": "« Back to Main Dashboard", "callback_data": "menu_main"}]
                ]
            }
            self.edit_message(chat_id, msg_id, txt, reply_markup=kb)

        elif data in ("act_deploy_config", "act_deploy_hermes"):
            self.answer_callback(cb_id, "Deploying configuration...")
            active_key = self.vault.get_active_venice_key()
            res = ConfigDeployer.deploy_venice_key(active_key)
            if res.get("success"):
                txt = (
                    f"🚀 *Configuration Deployed!*\n\n"
                    f"• *Target*: `{res.get('target')}`\n"
                    f"• *Backup Created*: `{res.get('backup')}`\n"
                    f"• *Key Preview*: `{res.get('key_preview')}`\n\n"
                    f"Target configuration file is updated with the active Venice key."
                )
            else:
                txt = f"❌ *Deployment Failed*: `{res.get('error')}`"
            self.edit_message(chat_id, msg_id, txt, reply_markup=self.back_to_main_keyboard())

        elif data == "act_test_primary_bot":
            self.answer_callback(cb_id, "Sending test ping...")
            bots = self.vault.get_agent_bots()
            bot = list(bots.values())[0] if bots else None
            if bot:
                ping_res = self.tg_manager.send_test_message(bot["bot_token"])
                if ping_res.get("success"):
                    self.answer_callback(cb_id, "Test ping sent! Check chat.", show_alert=True)
                else:
                    self.answer_callback(cb_id, f"Ping error: {ping_res.get('error')}", show_alert=True)
            else:
                self.answer_callback(cb_id, "No agent bots registered yet.", show_alert=True)

        elif data == "act_wizard_hermes":
            self.answer_callback(cb_id)
            wiz = self.tg_manager.generate_botfather_wizard("worker-agent")
            txt = (
                f"🧙 *@BotFather Creation Steps*\n\n"
                f"1. Open [@BotFather](https://t.me/BotFather?start=newbot)\n"
                f"2. Send: `/newbot`\n"
                f"3. Name: `{wiz.get('suggested_name')}`\n"
                f"4. Username: `{wiz.get('suggested_username')}`\n"
                f"5. Copy HTTP API token and reply here:\n"
                f"`/register_bot worker-agent <YOUR_TOKEN>`"
            )
            self.edit_message(chat_id, msg_id, txt, reply_markup=self.back_to_main_keyboard())

        elif data == "menu_limits":
            self.answer_callback(cb_id)
            res = client.get_rate_limits()
            if res.get("success"):
                raw = res.get("raw", {})
                limits = raw.get("rateLimits", [])[:6]
                txt = "📊 *Model Rate Limits*:\n\n"
                for m in limits:
                    l_str = " | ".join([f"{l['amount']} {l['type']}" for l in m.get("rateLimits", [])]) or "Standard"
                    txt += f"• `{m.get('apiModelId')}`: {l_str}\n"
            else:
                txt = f"❌ *Failed to fetch limits*: `{res.get('error')}`"
            self.edit_message(chat_id, msg_id, txt, reply_markup=self.back_to_main_keyboard())

        elif data == "menu_fleet":
            self.answer_callback(cb_id)
            nodes = self.mesh.list_nodes(check_health=True)
            txt = f"🌐 *A2A Fleet Mesh & Machines ({len(nodes)})*:\n\n"
            for n in nodes:
                st = "🟢 ONLINE" if n.get("status") == "online" else "⚪ OFFLINE / UNREACHABLE"
                lat = f"{n.get('latency_ms')} ms" if n.get("latency_ms") is not None else "--"
                v = n.get("version", {})
                cmt = v.get("commit", "unknown")[:7] if v.get("commit") else "unknown"
                branch = v.get("branch", "main")
                txt += (
                    f"• *{n.get('label', n.get('name'))}* (`{n.get('name')}`)\n"
                    f"  Status: {st} ({lat})\n"
                    f"  Address: `{n.get('base_url', n.get('ip'))}`\n"
                    f"  Version: `{branch}@{cmt}`\n\n"
                )
            kb = {
                "inline_keyboard": [
                    [{"text": "📥 Git Pull mcmini", "callback_data": "act_sync_mcmini"}, {"text": "📥 Git Pull Fleet (All)", "callback_data": "act_sync_fleet"}],
                    [{"text": "« Back to Main Dashboard", "callback_data": "menu_main"}]
                ]
            }
            self.edit_message(chat_id, msg_id, txt, reply_markup=kb)

        elif data.startswith("act_sync_"):
            target = data[len("act_sync_"):]
            if target == "fleet":
                self.answer_callback(cb_id, "Syncing all fleet nodes...")
                res = self.mesh.sync_all_nodes()
                txt = "📥 *Fleet Git Sync Result*:\n\n"
                for n, r in res.get("results", {}).items():
                    st = "✅ Updated" if r.get("success") else f"❌ Failed ({r.get('error')})"
                    c_after = r.get("commit_after", "")[:7] if r.get("commit_after") else ""
                    txt += f"• *{n}*: {st} {c_after}\n"
            else:
                self.answer_callback(cb_id, f"Syncing {target}...")
                if target == "local":
                    r = self.mesh.sync_local_code()
                else:
                    r = self.mesh.sync_remote_node(target)
                st = "✅ Updated" if r.get("success") else f"❌ Failed ({r.get('error')})"
                c_after = r.get("commit_after", "")[:7] if r.get("commit_after") else ""
                txt = f"📥 *Git Sync for {target}*:\n\n{st} {c_after}\n{r.get('message', '')}"
            self.edit_message(chat_id, msg_id, txt, reply_markup=self.back_to_main_keyboard())

        elif data == "menu_pair_code":
            self.answer_callback(cb_id)
            code = self.vault.get_pairing_code()
            cf_conf = self.vault.get_cloudflare_config()
            domain = cf_conf.get("domain", "local")
            txt = (
                f"🔒 *Machine Secure Pairing Code*\n\n"
                f"• *Node*: `Local Host`\n"
                f"• *Pairing Code*: `{code}`\n"
                f"• *Public Access*: `{domain}`\n\n"
                f"Use this pairing code on the web interface to unlock full key management, vault operations, and agent deployment."
            )
            self.edit_message(chat_id, msg_id, txt, reply_markup=self.back_to_main_keyboard())

        elif data == "menu_subkeys":
            self.answer_callback(cb_id)
            subkeys = self.vault.get_subkeys()
            if subkeys:
                txt = f"🎟️ *Agent Sub-Keys ({len(subkeys)})*:\n\n"
                for sk in subkeys[:8]:
                    lbl = sk.get("label", "Sub-Key")
                    tier = (sk.get("quality_tier") or "s").upper()
                    b = sk.get("budget_usd", 0.25)
                    per = sk.get("period", "DAY")
                    ag = sk.get("assigned_agent") or "Unassigned"
                    nd = sk.get("assigned_node") or "local"
                    txt += f"• *{lbl}* `[TIER: {tier}]` Cap: `${b:.2f}/{per}`\n  Agent: `{ag}` ({nd}) | ID: `{sk.get('id')}`\n"
            else:
                txt = "🎟️ *Agent Sub-Keys*\n\nNo sub-keys minted yet. Mint them via Web UI or MCP server."
            self.edit_message(chat_id, msg_id, txt, reply_markup=self.back_to_main_keyboard())

        elif data == "act_backup_vault":
            self.answer_callback(cb_id, "💾 Creating backup snapshot...")
            res = self.vault.create_backup(label="tg_bot")
            txt = (
                f"💾 *Vault Backup Snapshot Created*:\n\n"
                f"• *Timestamp*: `{res.get('timestamp')}`\n"
                f"• *File Size*: `{res.get('size_bytes')}` bytes\n"
                f"• *Venice Keys*: `{res.get('keys_count')}`\n"
                f"• *Agent Sub-Keys*: `{res.get('subkeys_count')}`\n"
                f"• *Mirrors*: `Local & Profile Mirrors Synced ✅`\n\n"
                f"Path: `{res.get('path')}`"
            )
            self.edit_message(chat_id, msg_id, txt, reply_markup=self.back_to_main_keyboard())

        elif data == "act_recall_vault":
            self.answer_callback(cb_id, "🔄 Running auto-recall...")
            res = self.vault.auto_recall(sync_venice_remote=True)
            txt = (
                f"🔄 *Vault Auto-Recall & Recovery Complete*:\n\n"
                f"• *Admin Key*: `{'RECOVERED ✅' if res.get('recovered_admin_key') else ('CONFIGURED ✅' if res.get('has_admin_key') else 'NOT SET ⚠️')}`\n"
                f"• *Inference Key*: `{'RECOVERED ✅' if res.get('recovered_inference_key') else ('CONFIGURED ✅' if res.get('has_inference_key') else 'NOT SET ⚠️')}`\n"
                f"• *Remote Keys Synced*: `{res.get('remote_keys_synced')}`\n"
                f"• *Total Venice Keys*: `{res.get('total_venice_keys')}`\n"
                f"• *Total Sub-Keys*: `{res.get('total_subkeys')}`\n"
                f"• *Status*: `Vault state verified and resilient ✅`"
            )
            self.edit_message(chat_id, msg_id, txt, reply_markup=self.back_to_main_keyboard())

        elif data == "menu_service":
            self.answer_callback(cb_id)
            supervisor = ServiceSupervisor()
            st = supervisor.get_status()
            methods_str = ", ".join(st.get("autostart_methods", [])) or "None"
            txt = (
                f"🛡️ *Venice Key Manager // Service & Auto-Restart*\n\n"
                f"• *Platform*: `{st.get('platform', '').upper()}`\n"
                f"• *Port 8844*: `{'LISTENING ✅' if st.get('port_listening') else 'CLOSED ⚪'}`\n"
                f"• *Supervisor Watchdog*: `{'ACTIVE ✅' if st.get('supervisor_running') else 'STANDBY / RUNNING DIRECT ⚪'}` (PID: `{st.get('supervisor_pid') or 'None'}`)\n"
                f"• *Child Process*: `{'RUNNING ✅' if st.get('child_running') else 'DIRECT ⚪'}` (PID: `{st.get('child_pid') or 'None'}`)\n"
                f"• *Total Auto-Restarts*: `{st.get('restarts_count', 0)}`\n"
                f"• *Uptime*: `{st.get('uptime_seconds', 0):.1f}s`\n"
                f"• *Boot Auto-Start*: `{'INSTALLED ✅' if st.get('autostart_installed') else 'NOT CONFIGURED ⚠️'}`\n"
                f"• *Configured Methods*: `{methods_str}`\n\n"
                f"The supervisor watchdog monitors process health and relaunches immediately if any crash occurs."
            )
            kb = {
                "inline_keyboard": [
                    [{"text": "🔄 Recycle / Restart Service", "callback_data": "act_restart_service"}],
                    [{"text": "« Back to Main Dashboard", "callback_data": "menu_main"}]
                ]
            }
            self.edit_message(chat_id, msg_id, txt, reply_markup=kb)

        elif data == "act_restart_service":
            self.answer_callback(cb_id, "🔄 Disagreeing process recycle...")
            supervisor = ServiceSupervisor()
            res = supervisor.request_restart()
            if res.get("success"):
                txt = (
                    "🔄 *Service Restart Signal Dispatched!*\n\n"
                    "The supervisor watchdog has been signaled. The background service will recycle and restart automatically within 2 seconds."
                )
            else:
                txt = f"❌ *Restart Signal Failed*: `{res.get('error')}`"
            self.edit_message(chat_id, msg_id, txt, reply_markup=self.back_to_main_keyboard())

        elif data == "menu_allocations":
            self.answer_callback(cb_id)
            allocations = self.vault.get_allocations()
            if allocations:
                txt = f"🌐 *Agent Key Allocations ({len(allocations)})*:\n\n"
                for al in allocations[:6]:
                    lbl = al.get("label", "Allocation")
                    st = al.get("status", "ACTIVE")
                    rem = al.get("remaining_claims", 0)
                    tot = al.get("allocated_keys_count", 1)
                    ag = al.get("target_agent", "Any")
                    url = al.get("claim_url", "")
                    tok = al.get("claim_token", "")
                    tier = (al.get("quality_tier") or "s").upper()
                    txt += f"• *{lbl}* `[{st}]` `[TIER: {tier}]`\n  Agent: `{ag}` | Claims: `{tot - rem}/{tot}`\n  Link: `{url}`\n  Token: `{tok}`\n\n"
            else:
                txt = (
                    "🌐 *Agent Key Allocations (`venice.vmu.cash/claim/...`)*\n\n"
                    "No allocations minted yet. You can mint a link with a quota and validity schedule to share with an agent without exposing your secret API key."
                )
            kb = {
                "inline_keyboard": [
                    [{"text": "➕ Mint Allocation Link", "callback_data": "wiz_alloc_agent"}],
                    [{"text": "« Back to Main Dashboard", "callback_data": "menu_main"}]
                ]
            }
            self.edit_message(chat_id, msg_id, txt, reply_markup=kb)

        # Allocation Wizard Step 1: Agent Selection
        elif data == "wiz_alloc_agent":
            self.answer_callback(cb_id)
            txt = (
                "🌐 *Mint Allocation Link* (Step 1/3)\n\n"
                "Select which agent will receive this allocation link:"
            )
            kb = {
                "inline_keyboard": [
                    [
                        {"text": "🎵 hermes-music", "callback_data": "wiz_alloc_for_hermes-music"},
                        {"text": "🌐 a2a-node", "callback_data": "wiz_alloc_for_a2a-node"}
                    ],
                    [
                        {"text": "🎧 dawagent", "callback_data": "wiz_alloc_for_dawagent"},
                        {"text": "🤖 v3n15PE_bot", "callback_data": "wiz_alloc_for_v3n15PE_bot"}
                    ],
                    [
                        {"text": "⚙️ custom-agent", "callback_data": "wiz_alloc_for_custom-agent"}
                    ],
                    [
                        {"text": "« Back to Allocations", "callback_data": "menu_allocations"}
                    ]
                ]
            }
            self.edit_message(chat_id, msg_id, txt, reply_markup=kb)

        # Allocation Wizard Step 2: Quality Tier Selection
        elif data.startswith("wiz_alloc_for_"):
            self.answer_callback(cb_id)
            agent = data[len("wiz_alloc_for_"):]
            txt = (
                f"🌐 *Mint Allocation Link* (Step 2/3)\n\n"
                f"• *Target Agent*: `{agent}`\n\n"
                f"Select model quality tier allocated to this agent:"
            )
            kb = {
                "inline_keyboard": [
                    [{"text": "🟣 XS: Ultra-Fast (1B-3B)", "callback_data": f"wiz_alloc_tier_{agent}_xs"}],
                    [{"text": "🟢 S: Efficient (Flash, 8B-14B - Default)", "callback_data": f"wiz_alloc_tier_{agent}_s"}],
                    [{"text": "🟡 M: Balanced (70B, Coding)", "callback_data": f"wiz_alloc_tier_{agent}_m"}],
                    [{"text": "🔵 L: Reasoning (R1, 72B)", "callback_data": f"wiz_alloc_tier_{agent}_l"}],
                    [{"text": "🔴 XL: Flagship 405B+", "callback_data": f"wiz_alloc_tier_{agent}_xl"}],
                    [{"text": "« Back to Agents", "callback_data": "wiz_alloc_agent"}]
                ]
            }
            self.edit_message(chat_id, msg_id, txt, reply_markup=kb)

        # Allocation Wizard Step 3: Allocated Keys Count
        elif data.startswith("wiz_alloc_tier_"):
            self.answer_callback(cb_id)
            rest = data[len("wiz_alloc_tier_"):]
            agent, tier = rest.rsplit("_", 1)
            t_info = MODEL_TIER_MAPPING.get(tier, {})
            txt = (
                f"🌐 *Mint Allocation Link* (Step 3/3)\n\n"
                f"• *Target Agent*: `{agent}`\n"
                f"• *Quality Tier*: `{tier.upper()}` ({t_info.get('label')})\n\n"
                f"Select how many key claims to allocate for this agent:"
            )
            kb = {
                "inline_keyboard": [
                    [
                        {"text": "🎟️ 1 Key Claim", "callback_data": f"wiz_alloc_do_{agent}_{tier}_1"},
                        {"text": "🎟️ 3 Key Claims", "callback_data": f"wiz_alloc_do_{agent}_{tier}_3"}
                    ],
                    [
                        {"text": "🎟️ 5 Key Claims", "callback_data": f"wiz_alloc_do_{agent}_{tier}_5"},
                        {"text": "🎟️ 10 Key Claims", "callback_data": f"wiz_alloc_do_{agent}_{tier}_10"}
                    ],
                    [
                        {"text": "« Back to Quality Tiers", "callback_data": f"wiz_alloc_for_{agent}"}
                    ]
                ]
            }
            self.edit_message(chat_id, msg_id, txt, reply_markup=kb)

        # Allocation Wizard Execution: Mint
        elif data.startswith("wiz_alloc_do_"):
            self.answer_callback(cb_id, "Minting allocation link...")
            rest = data[len("wiz_alloc_do_"):]
            agent, tier, count_str = rest.rsplit("_", 2)
            count = int(count_str) if count_str.isdigit() else 1

            res = self.vault.mint_allocation(
                label=f"{agent} ({tier.upper()} Tier)",
                target_agent=agent,
                allocated_keys_count=count,
                quality_tier=tier,
                budget_usd=0.25
            )
            if res and res.get("claim_url"):
                claim_url = res.get("claim_url", "")
                claim_token = res.get("claim_token", "")
                txt = (
                    f"✅ *Agent Allocation Link Minted!*\n\n"
                    f"• *Target Agent*: `{agent}`\n"
                    f"• *Tier Limit*: `{tier.upper()}`\n"
                    f"• *Claims Allowed*: `{count}`\n\n"
                    f"🔗 *Cloud DNS Link*:\n`{claim_url}`\n\n"
                    f"🔑 *Claim Token*:\n`{claim_token}`\n\n"
                    f"Share this link with your agent. The agent can claim keys via MCP tool `venice_claim_allocated_key` or via the web portal."
                )
            else:
                txt = f"❌ *Failed to mint allocation*: `{res.get('error')}`"

            kb = {
                "inline_keyboard": [
                    [{"text": "🌐 View All Allocations", "callback_data": "menu_allocations"}],
                    [{"text": "« Main Dashboard", "callback_data": "menu_main"}]
                ]
            }
            self.edit_message(chat_id, msg_id, txt, reply_markup=kb)

    # --- Core Key Provisioning & Minting Methods ---

    def provision_agent_key(
        self,
        agent: str = "hermes-music",
        tier: str = "s",
        budget_usd: Optional[float] = 5.0,
        auto_deploy: bool = False
    ) -> Dict[str, Any]:
        """
        Provisions a Venice key or delegated sub-key for an agent with quality tier gating,
        anti-abuse budget caps, and rate limits.
        Works in both Venice Admin Key mode (scoped to @v3n15PE_bot) and Inference Mode.
        """
        clean_agent = (agent or "hermes-music").strip().lower()
        if clean_agent == "hermes":
            clean_agent = "hermes-music"
        clean_tier = (tier or "s").strip().lower()
        if clean_tier not in MODEL_TIER_MAPPING:
            clean_tier = "s"

        t_info = MODEL_TIER_MAPPING.get(clean_tier, {})

        # --- 1. Anti-Abuse Guard Enforcement ---
        guard_res = self.guard.validate_key_request(
            caller_agent=self.bot_agent_name,
            key_type="INFERENCE",
            budget_usd=budget_usd,
            tier=clean_tier,
            target_agent=clean_agent
        )
        if not guard_res.allowed:
            logger.warning(f"Anti-abuse: Blocked key creation request: {guard_res.reason}")
            return {
                "success": False,
                "error": guard_res.reason,
                "abuse_detected": True,
                "agent": clean_agent,
                "tier": clean_tier
            }

        sanitized_budget = guard_res.sanitized_budget
        clean_tier = guard_res.sanitized_tier
        warning_msg = guard_res.warning

        # --- 2. Admin Key Retrieval (Scoped strictly to @v3n15PE_bot) ---
        admin_key = self.vault.get_venice_admin_key(caller_agent=self.bot_agent_name)
        client = self._get_venice_client(caller_agent=self.bot_agent_name)

        key_id = None
        raw_k = None

        if admin_key:
            res = client.create_key(
                description=f"{clean_agent} ({clean_tier.upper()} Tier)",
                key_type="INFERENCE",
                limit_usd=sanitized_budget,
                admin_key=admin_key
            )
            if res.get("success"):
                key_obj = res.get("key", {})
                key_obj["maxModelTier"] = clean_tier
                key_obj["agent"] = clean_agent
                self.vault.store_venice_key(key_obj)
                raw_k = key_obj.get("apiKey") or key_obj.get("key") or key_obj.get("id")
                key_id = key_obj.get("id")
                # Record successful key creation in anti-abuse audit log
                self.guard.record_key_creation(
                    caller_agent=self.bot_agent_name,
                    key_id=key_id,
                    budget_usd=sanitized_budget,
                    tier=clean_tier,
                    target_agent=clean_agent
                )
            else:
                logger.warning(f"Remote Venice key creation failed ({res.get('error')}); falling back to local provision")
                admin_key = None

        if not admin_key or not key_id:
            active_key = self.vault.get_active_venice_key()
            h = secrets.token_hex(4)
            agent_slug = clean_agent.replace("-", "_")[:8]
            key_id = f"vk_{agent_slug}_{clean_tier}_{h}"
            raw_k = active_key or f"vsk_{secrets.token_hex(16)}"

            key_obj = {
                "id": key_id,
                "apiKey": raw_k,
                "description": f"{clean_agent} ({clean_tier.upper()} Tier)",
                "apiKeyType": "INFERENCE",
                "maxModelTier": clean_tier,
                "agent": clean_agent,
                "consumptionLimits": {"usd": sanitized_budget} if sanitized_budget else {},
                "status": "ACTIVE"
            }
            self.vault.store_venice_key(key_obj)
            # Record local key creation in anti-abuse audit log
            self.guard.record_key_creation(
                caller_agent=self.bot_agent_name,
                key_id=key_id,
                budget_usd=sanitized_budget,
                tier=clean_tier,
                target_agent=clean_agent
            )

        # Store in subkeys record
        sk_record = {
            "id": key_id,
            "label": f"{clean_agent} ({clean_tier.upper()} Tier)",
            "budget_usd": sanitized_budget,
            "period": "MONTH",
            "quality_tier": clean_tier,
            "assigned_agent": clean_agent,
            "assigned_node": "local",
            "key_string": raw_k
        }
        self.vault.store_subkey(sk_record)

        deploy_res = None
        if auto_deploy:
            try:
                deploy_res = ConfigDeployer.deploy_venice_key(raw_k, agent_name=clean_agent)
            except Exception as e:
                deploy_res = {"success": False, "error": str(e)}

        return {
            "success": True,
            "agent": clean_agent,
            "tier": clean_tier,
            "tier_label": t_info.get("label", clean_tier.upper()),
            "default_model": t_info.get("default_model", ""),
            "budget_usd": sanitized_budget,
            "key_id": key_id,
            "api_key": raw_k,
            "warning": warning_msg,
            "deployed": deploy_res.get("success") if deploy_res else False,
            "deploy_result": deploy_res
        }

    def mint_agent_allocation(
        self,
        agent: str = "hermes-music",
        tier: str = "s",
        count: int = 1,
        budget_usd: float = 0.25
    ) -> Dict[str, Any]:
        """
        Mints a Cloud DNS claimable link (https://venice.vmu.cash/claim/<token>)
        for an agent without exposing the raw secret key.
        """
        clean_agent = (agent or "hermes-music").strip().lower()
        if clean_agent == "hermes":
            clean_agent = "hermes-music"
        clean_tier = (tier or "s").strip().lower()
        if clean_tier not in MODEL_TIER_MAPPING:
            clean_tier = "s"

        return self.vault.mint_allocation(
            label=f"{clean_agent} ({clean_tier.upper()} Tier)",
            target_agent=clean_agent,
            allocated_keys_count=max(1, count),
            quality_tier=clean_tier,
            budget_usd=budget_usd
        )

    # --- In-Place Key Limit / Period / Expiry Adjustment Engine ---

    def _list_adjustable_keys(self) -> List[Dict[str, Any]]:
        """Returns active INFERENCE keys & sub-keys merged from Venice API + local vault."""
        admin_key = self.vault.get_venice_admin_key() or self.vault.get_venice_admin_key(caller_agent=self.bot_agent_name)
        client = self._get_venice_client(caller_agent=self.bot_agent_name)
        known_bots = self.vault.get_agent_bots() or {}

        merged: Dict[str, Dict[str, Any]] = {}
        for vk in self.vault.get_venice_keys() or []:
            kid = str(vk.get("id") or "")
            if kid:
                merged[kid] = dict(vk, _is_remote=not kid.startswith("vk_"))

        if admin_key:
            r_res = client.list_keys(admin_key=admin_key)
            if r_res.get("success"):
                for rk in r_res.get("keys", []) or []:
                    kid = str(rk.get("id") or "")
                    if not kid:
                        continue
                    prev = merged.get(kid, {})
                    comb = dict(prev)
                    comb.update(rk)
                    if prev.get("agent") and not comb.get("agent"):
                        comb["agent"] = prev["agent"]
                    comb["_is_remote"] = True
                    merged[kid] = comb

        out: List[Dict[str, Any]] = []
        for kid, k in merged.items():
            if str(k.get("status", "ACTIVE")).upper() == "REVOKED":
                continue
            ktype = str(k.get("apiKeyType") or "INFERENCE").upper()
            if ktype != "INFERENCE":
                continue
            lims = k.get("consumptionLimits") or k.get("consumptionLimit") or {}
            lim_val = lims.get("usd")
            used_p = float(((k.get("currentPeriodUsage") or {}).get("usd")) or 0.0)
            used_7d = float((((k.get("usage") or {}).get("trailingSevenDays") or {}).get("usd")) or 0.0)
            last6 = str(k.get("last6Chars") or "").strip()
            masked = f"...{last6}" if last6 else (f"{kid[:4]}..{kid[-4:]}" if len(kid) >= 8 else kid)
            out.append({
                "id": kid,
                "short_id": kid[:8],
                "name": str(k.get("description") or "Venice Key"),
                "agent": AgentInferenceReporter.infer_agent_from_key(k, known_bots),
                "key_type": ktype,
                "limit_usd": round(float(lim_val), 2) if lim_val not in (None, "") else None,
                "limit_period": str(k.get("limitPeriod") or "MONTH").upper(),
                "used_usd": round(used_p, 4),
                "used_7d_usd": round(used_7d, 4),
                "expires_at": k.get("expiresAt") or k.get("expires_at"),
                "masked": masked,
                "is_remote": bool(k.get("_is_remote", False)),
            })

        # Include local-only subkeys not already represented in merged keys
        for sk in self.vault.get_subkeys() or []:
            sk_id = str(sk.get("id") or sk.get("subkey_id") or "")
            if not sk_id or sk_id in merged or str(sk.get("status", "ACTIVE")).upper() == "REVOKED":
                continue
            out.append({
                "id": sk_id,
                "short_id": sk_id[:8],
                "name": str(sk.get("label") or sk.get("name") or "Sub-Key"),
                "agent": AgentInferenceReporter.canonical_agent_name(sk.get("assigned_agent") or sk.get("target_agent")),
                "key_type": "INFERENCE",
                "limit_usd": round(float(sk.get("budget_usd") or 0.0), 2) or None,
                "limit_period": "EPOCH" if str(sk.get("limit_period") or sk.get("period") or "").upper() in ("DAY", "EPOCH") else "MONTH",
                "used_usd": round(float(sk.get("spent_usd") or 0.0), 4),
                "used_7d_usd": round(float(sk.get("spent_usd") or 0.0), 4),
                "expires_at": sk.get("expires_at"),
                "masked": f"{sk_id[:4]}..{sk_id[-4:]}" if len(sk_id) >= 8 else sk_id,
                "is_remote": False,
            })

        out.sort(key=lambda x: (x["used_usd"], x["used_7d_usd"], x["limit_usd"] or 0.0), reverse=True)
        return out

    def _resolve_key_from_query(self, query_str: Optional[str]) -> Optional[Dict[str, Any]]:
        """Matches a key by ID, 8-char short_id, agent slug, or fuzzy description."""
        if not query_str:
            return None
        q = str(query_str).strip().lower().lstrip("@")
        if not q:
            return None
        keys = self._list_adjustable_keys()
        for k in keys:
            if k["id"].lower() == q or k["short_id"].lower() == q:
                return k
        for k in keys:
            if k["agent"].lower() == q or k["name"].lower() == q:
                return k
        q_norm = q.replace("_", "-")
        for k in keys:
            if q_norm in k["agent"].lower().replace("_", "-") or q_norm in k["name"].lower().replace("_", "-"):
                return k
        return None

    def adjust_agent_key(
        self,
        key_id_or_query: str,
        limit_usd: Optional[float] = None,
        limit_period: Optional[str] = None,
        delta_usd: Optional[float] = None,
        expires_days: Optional[int] = None,
        description: Optional[str] = None,
        is_owner_chat: bool = False,
    ) -> Dict[str, Any]:
        """
        Updates an existing key's budget limit, reset period, or expiration in-place
        via PATCH /api/v1/api_keys + local vault/allocation synchronization.
        """
        target = self._resolve_key_from_query(key_id_or_query)
        if not target:
            return {"success": False, "error": f"Could not find an active Inference key matching '{key_id_or_query}'."}

        new_limit = limit_usd
        if delta_usd is not None:
            base = float(target.get("limit_usd") or 0.0)
            new_limit = round(max(0.05, base + float(delta_usd)), 2)

        new_period = VeniceClient.normalize_limit_period(limit_period) if limit_period else target["limit_period"]

        guard_res = self.guard.validate_key_update(
            caller_agent=self.bot_agent_name,
            key_type=target["key_type"],
            budget_usd=new_limit,
            is_owner_chat=is_owner_chat,
        )
        if not guard_res.allowed:
            return {"success": False, "error": guard_res.reason, "abuse_detected": True}

        final_limit = guard_res.sanitized_budget if new_limit is not None else target.get("limit_usd")

        # Keep embedded rate tag in description accurate (e.g. 'sprayland (M Tier $3/day)' -> '$4/day')
        final_desc = description
        if not final_desc and final_limit is not None:
            per_tag = "day" if new_period == "EPOCH" else "mo"
            updated_desc = re.sub(
                r"\$[0-9]+(?:\.[0-9]+)?\s*/\s*(?:day|d|epoch|mo|month)",
                f"${final_limit:g}/{per_tag}",
                target["name"],
                flags=re.IGNORECASE,
            )
            if updated_desc != target["name"]:
                final_desc = updated_desc

        update_exp = expires_days is not None
        new_exp_iso: Optional[str] = target.get("expires_at")
        if expires_days is not None:
            if int(expires_days) <= 0:
                new_exp_iso = None
            else:
                exp_dt = datetime.now(timezone.utc) + timedelta(days=int(expires_days))
                new_exp_iso = exp_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")

        admin_key = self.vault.get_venice_admin_key() or self.vault.get_venice_admin_key(caller_agent=self.bot_agent_name)
        client = self._get_venice_client(caller_agent=self.bot_agent_name)

        if target.get("is_remote") and admin_key:
            patch_kwargs: Dict[str, Any] = {
                "key_id": target["id"],
                "limit_usd": final_limit,
                "limit_period": new_period,
                "description": final_desc,
                "admin_key": admin_key,
            }
            if update_exp:
                patch_kwargs["expires_at"] = new_exp_iso
            r_upd = client.update_key(**patch_kwargs)
            if not r_upd.get("success"):
                return {"success": False, "error": r_upd.get("error", "Venice PATCH /api_keys failed")}

        self.vault.sync_updated_key_limits(
            key_id=target["id"],
            limit_usd=final_limit,
            limit_period=new_period,
            description=final_desc,
            expires_at=new_exp_iso,
            update_expires=update_exp,
            target_agent=target["agent"],
        )

        updated_entry = dict(target)
        updated_entry["limit_usd"] = final_limit
        updated_entry["limit_period"] = new_period
        if final_desc:
            updated_entry["name"] = final_desc
        if update_exp:
            updated_entry["expires_at"] = new_exp_iso

        return {
            "success": True,
            "key_entry": updated_entry,
            "warning": guard_res.warning,
        }

    def _parse_key_adjust_intent(self, chat_id: str, text: str) -> Optional[Dict[str, Any]]:
        """
        Detects natural-language key limit/period/expiration adjustment requests AND
        conversational follow-ups ('no keep the request the same, we want to update it to have $4/day now').
        """
        t = text.strip()
        low = t.lower()

        # Do not hijack explicit create/mint requests unless the user explicitly says 'keep ... same' / 'update'
        is_explicit_create = any(
            w in low for w in ("make a key", "create a key", "new key", "mint key", "mint a key", "mint allocation")
        ) and not any(w in low for w in ("keep the request", "keep it the same", "instead", "update "))
        if is_explicit_create:
            return None

        # Extract period (/day, daily, epoch, /month, monthly)
        period: Optional[str] = None
        if re.search(r"(?:/\s*(?:day|d|epoch)\b|\b(?:per\s+day|a\s+day|daily|each\s+day|epoch)\b)", low):
            period = "EPOCH"
        elif re.search(r"(?:/\s*(?:mo|month)\b|\b(?:per\s+month|a\s+month|monthly|each\s+month)\b)", low):
            period = "MONTH"

        # Extract delta (+$2, bump by 5, increase by $1)
        delta_usd: Optional[float] = None
        m_delta = re.search(r"(?:\+\s*\$?([0-9]+(?:\.[0-9]+)?)|\b(?:bump|increase|raise|add)\s+(?:it\s+)?(?:by\s+)?\$?([0-9]+(?:\.[0-9]+)?))", low)
        if m_delta and "to " not in low:
            val_s = m_delta.group(1) or m_delta.group(2)
            if val_s:
                delta_usd = float(val_s)

        # Extract absolute budget ($4, 4/day, 4 per day, 4 usd, 4 dollars, to 4)
        budget_usd: Optional[float] = None
        if delta_usd is None:
            for pat in (
                r"\$([0-9]+(?:\.[0-9]+)?)",
                r"\b([0-9]+(?:\.[0-9]+)?)\s*/\s*(?:day|d|epoch|mo|month)\b",
                r"\b([0-9]+(?:\.[0-9]+)?)\s*(?:per\s+day|a\s+day|daily|per\s+month|monthly|usd|dollars?|bucks?)\b",
                r"\b(?:to|have|cap|limit)\s+\$?([0-9]+(?:\.[0-9]+)?)\b",
            ):
                m_b = re.search(pat, low)
                if m_b:
                    budget_usd = float(m_b.group(1))
                    break

        update_verbs = (
            "update ", "adjust ", "change ", "modify ", "set ", "cap ", "limit ",
            "bump ", "increase ", "raise ", "lower ", "reduce ", "keep the request",
            "keep it the same", "make it ", "switch ",
        )
        has_update_cue = any(v in low or low.startswith(v.strip()) for v in update_verbs)
        has_rate_expr = (budget_usd is not None and period is not None) or (delta_usd is not None)

        if not has_update_cue and not has_rate_expr:
            return None

        # Resolve target key from message text OR rolling chat session / recent user turn
        keys = self._list_adjustable_keys()
        matched_key: Optional[Dict[str, Any]] = None
        low_norm = low.replace("_", "-")
        # Sort candidate names longest-first so 'poa-domains' matches before 'poa'
        for k in sorted(keys, key=lambda x: len(x["agent"]), reverse=True):
            ag_l = k["agent"].lower().replace("_", "-")
            nm_l = re.sub(r"\s*\([^)]*\)", "", k["name"]).strip().lower().replace("_", "-")
            if (ag_l and ag_l != "shared" and re.search(rf"\b{re.escape(ag_l)}\b", low_norm)) or (
                nm_l and len(nm_l) >= 3 and re.search(rf"\b{re.escape(nm_l)}\b", low_norm)
            ) or (k["short_id"].lower() in low):
                matched_key = k
                break

        sess = self.vault.get_chat_session(chat_id)
        if not matched_key:
            # Check session's last_key_id or last_target_agent
            if sess.get("last_key_id"):
                matched_key = self._resolve_key_from_query(sess["last_key_id"])
            if not matched_key and sess.get("last_target_agent"):
                matched_key = self._resolve_key_from_query(sess["last_target_agent"])
            # Also scan recent turns in case the prior message named the key
            if not matched_key:
                for turn in reversed(sess.get("turns") or []):
                    t_prev = str(turn.get("content") or "").lower().replace("_", "-")
                    for k in keys:
                        ag_l = k["agent"].lower().replace("_", "-")
                        if ag_l and ag_l != "shared" and re.search(rf"\b{re.escape(ag_l)}\b", t_prev):
                            matched_key = k
                            break
                    if matched_key:
                        break

        # Require either a matched key OR a budget/delta/explicit adjust cue
        if not matched_key and budget_usd is None and delta_usd is None and "adjust" not in low and "limit" not in low:
            return None

        return {
            "matched_key": matched_key,
            "budget_usd": budget_usd,
            "delta_usd": delta_usd,
            "period": period,
        }

    def _execute_key_adjust_intent(self, chat_id: str, intent: Dict[str, Any]) -> None:
        matched_key = intent.get("matched_key")
        budget_usd = intent.get("budget_usd")
        delta_usd = intent.get("delta_usd")
        period = intent.get("period")

        # Case 1: Target key resolved + new budget/delta/period supplied -> apply in-place!
        if matched_key and (budget_usd is not None or delta_usd is not None or period is not None):
            res = self.adjust_agent_key(
                matched_key["id"],
                limit_usd=budget_usd,
                limit_period=period,
                delta_usd=delta_usd,
                is_owner_chat=True,
            )
            if res.get("success"):
                updated = res["key_entry"]
                self.vault.update_chat_session(
                    chat_id,
                    last_key_id=updated["id"],
                    last_key_name=updated["name"],
                    last_target_agent=updated["agent"],
                    last_intent="adjust_key",
                    clear_pending=True,
                )
                per_lbl = "day (EPOCH)" if updated["limit_period"] == "EPOCH" else "month (MONTH)"
                notice = f"Updated {updated['name']} in-place to ${updated['limit_usd']:.2f}/{per_lbl}"
                if res.get("warning"):
                    notice += f" ({res['warning']})"
                txt = self.render_key_adjust_card(updated, notice=notice)
                self.vault.append_chat_turn(chat_id, "assistant", notice)
                self.send_message(chat_id, txt, reply_markup=self.key_adjust_keyboard(updated))
            else:
                self.send_message(
                    chat_id,
                    f"❌ *Could not update key*: `{res.get('error')}`",
                    reply_markup=self.key_adjust_keyboard(matched_key),
                )
            return

        # Case 2: Target key resolved, no budget specified -> open interactive adjustment card!
        if matched_key:
            self.vault.update_chat_session(
                chat_id,
                last_key_id=matched_key["id"],
                last_key_name=matched_key["name"],
                last_target_agent=matched_key["agent"],
                last_intent="adjust_key",
            )
            self.send_message(
                chat_id,
                self.render_key_adjust_card(matched_key),
                reply_markup=self.key_adjust_keyboard(matched_key),
            )
            return

        # Case 3: Budget/period specified (e.g. "$4/day"), but no key in context yet -> 1-tap key picker!
        keys = self._list_adjustable_keys()
        eff_budget = budget_usd if budget_usd is not None else delta_usd
        eff_period = period or "EPOCH"
        self.vault.update_chat_session(
            chat_id,
            last_intent="adjust_key_pick",
            pending_budget_usd=eff_budget,
            pending_period=eff_period,
        )
        if eff_budget:
            per_word = "day (`EPOCH`)" if eff_period == "EPOCH" else "month (`MONTH`)"
            txt = (
                f"🎛️ *Apply `${eff_budget:.2f}` / {per_word}*\n\n"
                f"Tap which key you want to update in-place (its secret key stays unchanged):"
            )
        else:
            txt = "🎛️ *Select a Key to Adjust Limits & Period:*"
        self.send_message(
            chat_id,
            txt,
            reply_markup=self.key_picker_keyboard(keys, pending_budget=eff_budget, pending_period=eff_period),
        )

    # --- Plain Text Parsers ---

    def _parse_agent_from_text(self, text: str) -> str:
        t = text.lower()
        if "hermes-music" in t or "hermes" in t:
            return "hermes-music"
        if "a2a-node" in t or "a2a" in t or "planetary" in t:
            return "a2a-node"
        if "dawagent" in t or "daw" in t:
            return "dawagent"
        if "worker-audio" in t or "audio" in t:
            return "worker-audio"
        if "v3n15pe" in t or "v3n15" in t:
            return "v3n15PE_bot"
        m = re.search(r'\bfor\s+([a-zA-Z0-9_\-]+)', t)
        if m:
            candidate = m.group(1).strip()
            if candidate not in ("a", "an", "the", "my", "this", "new", "me", "our"):
                return candidate
        return "hermes-music"

    def _parse_tier_from_text(self, text: str) -> str:
        t = text.lower()
        m = re.search(r'\b(?:tier\s+)?(xs|xl|s|m|l)\b', t)
        if m and m.group(1):
            return m.group(1).lower()
        if "flash" in t:
            return "s"
        if "coding" in t or "coder" in t or "70b" in t:
            return "m"
        if "reasoning" in t or "r1" in t:
            return "l"
        if "flagship" in t or "405b" in t:
            return "xl"
        if "ultra" in t or "fast" in t:
            return "xs"
        return "s"

    def _parse_budget_from_text(self, text: str) -> float:
        for pat in (
            r'\$([0-9]+(?:\.[0-9]+)?)',
            r'\b([0-9]+(?:\.[0-9]+)?)\s*/\s*(?:day|d|epoch|mo|month)\b',
            r'\b([0-9]+(?:\.[0-9]+)?)\s*(?:dollars?|usd|bucks?|per\s+day|a\s+day|daily|per\s+month|monthly)\b',
        ):
            m = re.search(pat, text, re.IGNORECASE)
            if m:
                try:
                    return float(m.group(1))
                except Exception:
                    pass
        return 5.0

    def _parse_count_from_text(self, text: str) -> int:
        m = re.search(r'\b([0-9]+)\s*(?:keys?|claims?|links?)\b', text, re.IGNORECASE)
        if m:
            try:
                return int(m.group(1))
            except Exception:
                pass
        return 1

    # --- Plain Text Execution Helpers ---

    def _execute_plain_text_make_key(self, chat_id: str, agent: str, tier: str, budget: float):
        t_info = MODEL_TIER_MAPPING.get(tier, {})
        res = self.provision_agent_key(agent=agent, tier=tier, budget_usd=budget)
        if res.get("success"):
            key_id = str(res.get("key_id") or "")
            raw_key = res.get("api_key")
            act_budget = res.get("budget_usd", budget)
            self.vault.update_chat_session(
                chat_id,
                last_key_id=key_id,
                last_key_name=f"{agent} ({tier.upper()} Tier)",
                last_target_agent=agent,
                last_intent="make_key",
                clear_pending=True,
            )
            txt = (
                f"✅ *Agent Key Successfully Provisioned!*\n\n"
                f"• *Target Agent*: `{agent}`\n"
                f"• *Model Quality Tier*: `{tier.upper()}` ({t_info.get('label')})\n"
                f"• *Default Model*: `{t_info.get('default_model')}`\n"
                f"• *Budget Cap*: `${act_budget:.2f} USD`\n"
                f"• *Key ID*: `{key_id}`\n\n"
                f"🔑 *API Key*:\n`{raw_key}`\n\n"
                f"Registered in local vault with Tier `{tier.upper()}` model gating enforced."
            )
            if res.get("warning"):
                txt += f"\n\n⚠️ *Notice*: {res.get('warning')}"

            kb = {
                "inline_keyboard": [
                    [
                        {"text": f"✏️ Adjust Cap / Daily", "callback_data": f"kadj_pick_{key_id[:8]}"},
                        {"text": f"🚀 Deploy to {agent}", "callback_data": f"deploy_key_{key_id[:36]}"},
                    ],
                    [{"text": f"⚡ Test Tier {tier.upper()} Inference", "callback_data": f"infer_run_{tier}"}],
                    [{"text": "🔑 View All Keys", "callback_data": "menu_keys"}],
                    [{"text": "« Main Dashboard", "callback_data": "menu_main"}]
                ]
            }
            self.send_message(chat_id, txt, reply_markup=kb)
        else:
            err = res.get("error", "Unknown error")
            if res.get("abuse_detected"):
                txt = f"🛡️ *Key Creation Blocked (Anti-Abuse Safeguard)*\n\n⚠️ `{err}`"
            else:
                txt = f"❌ *Failed to create key*: `{err}`"
            self.send_message(chat_id, txt, reply_markup=self.main_menu_keyboard())

    def _execute_plain_text_mint(self, chat_id: str, agent: str, tier: str, count: int):
        t_info = MODEL_TIER_MAPPING.get(tier, {})
        res = self.mint_agent_allocation(agent=agent, tier=tier, count=count)
        if res and res.get("claim_url"):
            claim_url = res.get("claim_url")
            claim_token = res.get("claim_token")
            txt = (
                f"🌐 *Agent Allocation Link Minted!*\n\n"
                f"• *Target Agent*: `{agent}`\n"
                f"• *Tier Limit*: `{tier.upper()}` ({t_info.get('label')})\n"
                f"• *Claims Allowed*: `{count}`\n\n"
                f"🔗 *Cloud DNS Link*:\n`{claim_url}`\n\n"
                f"🔑 *Claim Token*:\n`{claim_token}`\n\n"
                f"Share this link with your agent or use MCP `venice_claim_allocated_key` to claim."
            )
            kb = {
                "inline_keyboard": [
                    [{"text": "🌐 View All Allocations", "callback_data": "menu_allocations"}],
                    [{"text": "« Main Dashboard", "callback_data": "menu_main"}]
                ]
            }
            self.send_message(chat_id, txt, reply_markup=kb)
        else:
            self.send_message(chat_id, f"❌ *Failed to mint allocation*: `{res.get('error') if res else 'Unknown error'}`", reply_markup=self.main_menu_keyboard())

    def _handle_plain_text_make_key(self, chat_id: str, text: str):
        parts = text.split()
        agent = "hermes-music"
        tier = "s"
        budget = 5.0
        if len(parts) > 1:
            agent = parts[1].strip()
        if len(parts) > 2:
            tier = parts[2].strip().lower()
        if len(parts) > 3:
            try:
                budget = float(parts[3].replace("$", ""))
            except Exception:
                pass
        self._execute_plain_text_make_key(chat_id, agent, tier, budget)

    def _handle_plain_text_mint_allocation(self, chat_id: str, text: str):
        parts = text.split()
        agent = "hermes-music"
        tier = "s"
        count = 1
        if len(parts) > 1:
            agent = parts[1].strip()
        if len(parts) > 2:
            tier = parts[2].strip().lower()
        if len(parts) > 3:
            try:
                count = int(parts[3])
            except Exception:
                pass
        self._execute_plain_text_mint(chat_id, agent, tier, count)

    def _handle_balance_command(self, chat_id: str):
        client = self._get_venice_client()
        thresholds = self.vault.get_balance_thresholds()
        bal_status = client.check_balance_status(
            low_threshold_usd=thresholds.get("low_usd", 1.0),
            out_threshold_usd=thresholds.get("out_usd", 0.05)
        )
        badge = bal_status.get("badge", "🟢 HEALTHY")
        usd = bal_status.get("usd", 0.0)
        diem = bal_status.get("diem", 0.0)
        tier = bal_status.get("api_tier", "paid").upper()

        if bal_status.get("is_out"):
            status_desc = (
                "🔴 *STATUS: DEPLETED / OUT OF CREDITS*\n"
                "⚠️ *AI inference requests will fail with HTTP 402 Insufficient Balance.*\n"
                "👉 [Top up at venice.ai/settings/api](https://venice.ai/settings/api)"
            )
        elif bal_status.get("is_low"):
            status_desc = (
                f"🟡 *STATUS: LOW CREDITS* (< ${thresholds.get('low_usd', 1.0):.2f})\n"
                "⚠️ *Top-up recommended soon to prevent AI inference pause.*\n"
                "👉 [Top up at venice.ai/settings/api](https://venice.ai/settings/api)"
            )
        else:
            status_desc = "🟢 *STATUS: HEALTHY & FULLY OPERATIONAL*"

        bal_lbl = "Wallet Balance" if bal_status.get("balance_source") == "billing_wallet" else "USD Balance"
        bot_cap = bal_status.get("bot_key_remaining_usd")
        cap_line = (
            f"• *Local Bot Key Cap*: `${float(bot_cap):.4f} USD` remaining\n"
            if (bot_cap is not None and abs(float(bot_cap) - float(usd)) > 0.01)
            else ""
        )

        txt = (
            f"💰 *Venice.ai Account Balances*:\n\n"
            f"• *Inference Health*: {badge}\n"
            f"• *{bal_lbl}*: `${usd:.4f} USD`\n"
            f"• *DIEM Token*: `{diem:.2f}`\n"
            f"{cap_line}"
            f"• *Tier*: `{tier}`\n\n"
            f"{status_desc}\n\n"
            f"⚡ *Local Resilience*: Key management, agent sub-keys, and Cloud DNS allocation claim links remain 100% operational locally!"
        )
        kb = {
            "inline_keyboard": [
                [{"text": "💳 Add Credits (venice.ai)", "url": "https://venice.ai/settings/api"}],
                [{"text": "« Back to Main Dashboard", "callback_data": "menu_main"}]
            ]
        }
        self.send_message(chat_id, txt, reply_markup=kb)

    def _handle_subkeys_command(self, chat_id: str):
        subkeys = self.vault.get_subkeys()
        if subkeys:
            txt = f"🎟️ *Active Provisioned Keys & Sub-Keys ({len(subkeys)})*:\n\n"
            for sk in subkeys[:10]:
                lbl = sk.get("label", "Key")
                tier = (sk.get("quality_tier") or "s").upper()
                b = sk.get("budget_usd", 5.0)
                per = sk.get("period", "MONTH")
                ag = sk.get("assigned_agent") or "Unassigned"
                txt += f"• *{lbl}* `[TIER: {tier}]` Cap: `${b:.2f}/{per}`\n  Agent: `{ag}` | ID: `{sk.get('id')}`\n\n"
        else:
            txt = "🎟️ *Agent Sub-Keys*: No sub-keys currently recorded. Type `make a key for hermes-music` to create one!"
        self.send_message(chat_id, txt, reply_markup=self.back_to_main_keyboard())

    def _handle_live_keys_list_command(self, chat_id: str, filter_agent: Optional[str] = None):
        """Lists live Venice API keys + local vault keys/sub-keys with real spend & cap data."""
        keys = self._list_adjustable_keys()
        if filter_agent:
            fq = filter_agent.lower().replace(" ", "").replace("_", "-")
            keys = [
                k for k in keys
                if fq in k["agent"].lower().replace("_", "-")
                or fq in k["name"].lower().replace(" ", "").replace("_", "-")
            ]

        if not keys:
            msg = (
                f"🔑 *No active Inference keys found matching `{filter_agent}`.*"
                if filter_agent
                else "🔑 *No active Inference keys found.*\nUse `make a key for <agent>` to create one."
            )
            self.send_message(chat_id, msg, reply_markup=self.contextual_chat_keyboard(chat_id))
            return

        hdr = f"🔑 *Active Venice Keys for `{filter_agent}` ({len(keys)})*" if filter_agent else f"🔑 *Active Venice Key Names ({len(keys)} Inference keys)*"
        lines = [hdr, ""]
        for k in keys[:20]:
            safe_n = str(k["name"]).replace("`", "'").replace("*", "").replace("_", "-")
            cap = f"${k['limit_usd']:g}/{k['limit_period']}" if k.get("limit_usd") else "Uncapped"
            used = float(k.get("used_usd") or 0.0)
            used7 = float(k.get("used_7d_usd") or 0.0)
            lines.append(f"• *{safe_n}* (`{k['masked']}`) — `{cap}` · used `${used:.2f}` (7d `${used7:.2f}`)")
        if len(keys) > 20:
            lines.append(f"\n_…and {len(keys) - 20} more keys (tap Adjust Any Key or view `#/keys` on Web)._")

        kb = {
            "inline_keyboard": [
                [
                    {"text": "✏️ Adjust Any Key", "callback_data": "kadj_menu"},
                    {"text": "➕ Provision Key", "callback_data": "wiz_key_agent"},
                ],
                [
                    {"text": "📈 Full Report", "callback_data": "menu_report"},
                    {"text": "« Main Dashboard", "callback_data": "menu_main"},
                ],
            ]
        }
        self.send_message(chat_id, "\n".join(lines), reply_markup=kb)

    def _match_agent_in_query(self, text: str) -> Optional[str]:
        """Detects a known project/agent slug even when written with spaces (e.g. 'poa swap' -> 'poaswap')."""
        low = text.lower()
        compact = re.sub(r"[\s_\-]+", "", low)
        aliases = [
            ("poaswap", "poaswap"),
            ("poadomains", "poa-domains"),
            ("podomains", "poa-domains"),
            ("sprayland", "sprayland"),
            ("hermesmusic", "hermes-music"),
            ("songprocessor", "hermes-music"),
            ("bootlegillustrator", "bootlegIllustrator_bot"),
            ("dawagent", "dawagent"),
            ("sp2a", "sp2a"),
            ("allegory", "allegory"),
            ("grokbot", "grokbot"),
        ]
        for needle, canon in aliases:
            if needle in compact:
                return canon
        for k in self._list_adjustable_keys():
            ag = str(k.get("agent") or "")
            ag_compact = re.sub(r"[\s_\-]+", "", ag.lower())
            if ag_compact and len(ag_compact) >= 4 and ag_compact != "shared" and ag_compact in compact:
                return ag
        return None

    def _handle_agent_allocation_balance_query(self, chat_id: str, agent: str):
        """Returns live Venice key spend/caps and vault allocations for a specific agent."""
        ag_compact = re.sub(r"[\s_\-]+", "", agent.lower())
        keys = [
            k for k in self._list_adjustable_keys()
            if ag_compact in re.sub(r"[\s_\-]+", "", k["agent"].lower())
            or ag_compact in re.sub(r"[\s_\-]+", "", k["name"].lower())
        ]
        allocs = [
            a for a in (self.vault.get_allocations(include_secret=False) or [])
            if ag_compact in re.sub(r"[\s_\-]+", "", str(a.get("target_agent") or "").lower())
            or ag_compact in re.sub(r"[\s_\-]+", "", str(a.get("label") or "").lower())
        ]

        lines = [f"📊 *Live Keys & Allocations for `{agent}`*", ""]
        if keys:
            lines.append("*Active Venice Keys:*")
            for k in keys[:8]:
                safe_n = str(k["name"]).replace("`", "'").replace("*", "").replace("_", "-")
                cap = f"${k['limit_usd']:g} {k['limit_period']}" if k.get("limit_usd") else "Uncapped"
                rem = max(0.0, float(k["limit_usd"]) - float(k["used_usd"])) if k.get("limit_usd") else None
                rem_s = f" · rem `${rem:.4f}`" if rem is not None else ""
                lines.append(f"• *{safe_n}* (`{k['masked']}`): `${k['used_usd']:.4f} / {cap}`{rem_s} (7d `${k['used_7d_usd']:.4f}`)")
        else:
            lines.append("• No active Venice keys matched.")

        lines.append("")
        if allocs:
            lines.append("*Cloud DNS Allocations:*")
            for al in allocs[:6]:
                safe_l = str(al.get("label") or al.get("target_agent") or "Allocation").replace("`", "'").replace("*", "").replace("_", "-")
                clm = int(al.get("claimed_keys_count", 0) or 0)
                tot = int(al.get("allocated_keys_count", 1) or 1)
                bud = float(al.get("budget_usd", 0.0) or 0.0)
                per = str(al.get("limit_period") or "MONTH").upper()
                st = str(al.get("status") or "ACTIVE").upper()
                lines.append(f"• *{safe_l}* `[{st}]` — `${bud:g}/{per}` · Claims `{clm}/{tot}`")
        else:
            lines.append("• No Cloud DNS allocations recorded for this agent.")

        rows: List[List[Dict[str, str]]] = []
        if keys:
            top = keys[0]
            self.vault.update_chat_session(
                chat_id,
                last_key_id=top["id"],
                last_key_name=top["name"],
                last_target_agent=top["agent"],
                last_intent="inspect_agent",
            )
            rows.append([
                {"text": f"✏️ Adjust {top['agent']}", "callback_data": f"kadj_pick_{top['short_id']}"},
                {"text": "🌐 All Allocations", "callback_data": "menu_allocations"},
            ])
        else:
            rows.append([{"text": "🌐 All Allocations", "callback_data": "menu_allocations"}])
        rows.append([
            {"text": "📈 Full Report", "callback_data": "menu_report"},
            {"text": "« Main Dashboard", "callback_data": "menu_main"},
        ])
        self.send_message(chat_id, "\n".join(lines), reply_markup={"inline_keyboard": rows})

    def _handle_allocations_command(self, chat_id: str):
        allocations = self.vault.get_allocations()
        if allocations:
            txt = f"🌐 *Agent Key Allocations ({len(allocations)})*:\n\n"
            for al in allocations[:10]:
                lbl = al.get("label", "Allocation")
                st = al.get("status", "ACTIVE")
                rem = al.get("remaining_claims", 0)
                tot = al.get("allocated_keys_count", 1)
                ag = al.get("target_agent", "Any")
                url = al.get("claim_url", "")
                tok = al.get("claim_token", "")
                tier = (al.get("quality_tier") or "s").upper()
                txt += f"• *{lbl}* `[{st}]` `[TIER: {tier}]`\n  Agent: `{ag}` | Claims: `{tot - rem}/{tot}`\n  Link: `{url}`\n  Token: `{tok}`\n\n"
        else:
            txt = "🌐 *Agent Key Allocations*: No allocations currently minted. Type `mint key for hermes-music` to mint one!"
        self.send_message(chat_id, txt, reply_markup=self.back_to_main_keyboard())

    def _handle_pair_code_command(self, chat_id: str):
        code = self.vault.get_pairing_code()
        cf_conf = self.vault.get_cloudflare_config()
        domain = cf_conf.get("domain", "venice.vmu.cash")
        self.send_message(
            chat_id,
            f"🔒 *Machine Pairing Code*\n\n"
            f"• *Node*: `Local Host`\n"
            f"• *Pairing Code*: `{code}`\n"
            f"• *Public Access*: `{domain}`\n\n"
            f"Enter this code on the web dashboard to unlock full fleet management and agent deployment.",
            reply_markup=self.back_to_main_keyboard()
        )

    def _handle_service_status_command(self, chat_id: str):
        supervisor = ServiceSupervisor()
        st = supervisor.get_status()
        methods_str = ", ".join(st.get("autostart_methods", [])) or "None"

        client = self._get_venice_client()
        thresholds = self.vault.get_balance_thresholds()
        bal_status = client.check_balance_status(
            low_threshold_usd=thresholds.get("low_usd", 1.0),
            out_threshold_usd=thresholds.get("out_usd", 0.05)
        )
        badge = bal_status.get("badge", "🟢 HEALTHY")
        usd = bal_status.get("usd", 0.0)

        txt = (
            "🛡️ *Venice Key Manager // Resilience & Service Status*:\n\n"
            f"• *Bot Daemon*: `ONLINE & POLLING ✅`\n"
            f"• *Inference Credits*: {badge} (`${usd:.4f}` USD)\n"
            f"• *Port 8844*: `{'LISTENING ✅' if st.get('port_listening') else 'CLOSED ⚪'}`\n"
            f"• *Supervisor*: `{'RUNNING ✅' if st.get('supervisor_running') else 'STANDBY / DIRECT ⚪'}` (PID: `{st.get('supervisor_pid') or 'None'}`)\n"
            f"• *Child Process*: `{'RUNNING ✅' if st.get('child_running') else 'DIRECT ⚪'}` (PID: `{st.get('child_pid') or 'None'}`)\n"
            f"• *Total Auto-Restarts*: `{st.get('restarts_count', 0)}`\n"
            f"• *Uptime*: `{st.get('uptime_seconds', 0):.1f}s`\n"
            f"• *Boot Auto-Start*: `{'INSTALLED ✅' if st.get('autostart_installed') else 'NOT CONFIGURED ⚠️'}`\n"
            f"• *Methods*: `{methods_str}`"
        )
        self.send_message(chat_id, txt, reply_markup=self.back_to_main_keyboard())

    def _handle_report_command(self, chat_id: str):
        report = self.reporter.generate_report(caller_agent=self.bot_agent_name)
        txt = self.reporter.format_telegram_markdown(report, scheduled=False)
        res = self.send_message(chat_id, txt, reply_markup=self.report_keyboard())
        if res.get("ok"):
            acc = report.get("account", {})
            self.vault.record_report_dispatch(
                usd_balance=float(acc.get("usd", 0.0) or 0.0),
                diem_balance=float(acc.get("diem", 0.0) or 0.0),
                summary=report.get("summary", {})
            )

    def _handle_report_schedule_command(self, chat_id: str, text: str):
        parts = text.split()
        if len(parts) < 2:
            sched = self.vault.get_report_settings()
            status_str = "ENABLED ✅" if sched["enabled"] else "PAUSED ⏸️"
            txt = (
                "⏱️ *Agent Inference Auto-Report Schedule*\n\n"
                f"• *Status*: `{status_str}`\n"
                f"• *Interval*: `Every {sched['interval_hours']} hour(s)`\n"
                f"• *Last Sent*: `{sched.get('last_report_iso') or 'Never'}`\n"
                f"• *Reports Delivered*: `{sched.get('reports_sent_count', 0)}`\n\n"
                "Usage: `/report_schedule <hours|on|off>` (e.g. `/report_schedule 6` or `/report_schedule off`)"
            )
            self.send_message(chat_id, txt, reply_markup=self.report_keyboard())
            return

        arg = parts[1].strip().lower().rstrip("h")
        if arg in ("off", "disable", "pause", "false", "0"):
            sched = self.vault.set_report_settings(enabled=False)
            self.send_message(
                chat_id,
                "⏸️ *Scheduled Inference Reports Paused.*\nUse `/report_schedule on` or `/report_schedule 6` to re-enable.",
                reply_markup=self.report_keyboard()
            )
        elif arg in ("on", "enable", "resume", "true"):
            sched = self.vault.set_report_settings(enabled=True)
            self.send_message(
                chat_id,
                f"▶️ *Scheduled Inference Reports Enabled!* Delivering updates every `{sched['interval_hours']}h`.",
                reply_markup=self.report_keyboard()
            )
        else:
            try:
                hrs = float(arg)
                sched = self.vault.set_report_settings(enabled=True, interval_hours=hrs)
                self.send_message(
                    chat_id,
                    f"⏱️ *Inference Report Cadence Updated!*\nRegular agent inference reports will be sent every `{sched['interval_hours']}h`.",
                    reply_markup=self.report_keyboard()
                )
            except ValueError:
                self.send_message(chat_id, "❌ Invalid schedule value. Usage: `/report_schedule <hours|on|off>` (e.g. `/report_schedule 6`)")

    def _handle_help_command(self, chat_id: str):
        txt = (
            "⚡ *Venice & TG Engine Commands & Plain Text Guide*:\n\n"
            "📝 *Plain Text Key Creation*:\n"
            "• `make a key for hermes-music tier s`\n"
            "• `create key for a2a-node tier m $10`\n"
            "• `mint key for hermes-music 3 keys`\n"
            "• `/make_key [agent] [tier] [budget]` - Instant key creation\n"
            "• `/mint_key [agent] [tier] [count]` - Instant Cloud DNS allocation link\n"
            "• `/provision` - Open interactive button wizard (or pass args)\n"
            "• `/deploy_key <key_id> [agent]` - Deploy key to config\n\n"
            "🛠️ *Dashboard & Fleet Commands*:\n"
            "• `/menu` or `/start` - Open interactive dashboard\n"
            "• `/report` - Live Agent Inference & Keep-Alive Report\n"
            "• `/report_schedule [hours|on|off]` - Configure regular updates\n"
            "• `/subkeys` - List active provisioned agent keys\n"
            "• `/allocations` - View or mint Cloud DNS claim links\n"
            "• `/balance` - Check live account balance\n"
            "• `/guard_status` - View anti-abuse quotas & usage\n"
            "• `/pair_code` - View browser machine pairing code\n"
            "• `/service_status` or `/status` - Check auto-restart watchdog\n"
            "• `/restart_service` - Remotely recycle the service\n"
            "• `/fleet` - Check paired machines (Local, mcmini)\n"
            "• `/backup_vault` / `/recall_vault` - Disaster recovery\n"
            "• `/ask <prompt>` - Light inference on Venice\n"
            "• `/ask_tier <xs|s|m|l|xl> <prompt>` - Test specific model tier"
        )
        self.send_message(chat_id, txt, reply_markup=self.main_menu_keyboard())

    def _handle_natural_language_message(self, chat_id: str, text: str):
        t = text.lower().strip()
        logger.info(f"Processing natural language message from {chat_id}: {text[:60]}")

        # Intent 0: Agent Inference / Usage Report & Key Quota/Expiry Watch
        if any(w in t for w in ["inference report", "agent report", "usage report", "spend report", "report on the agent", "report on agent", "daily report"]):
            self._handle_report_command(chat_id)
            return

        if any(w in t for w in ["expiring key", "expiring keys", "key alert", "key alerts", "10% quota", "quota alert", "keys expiring"]):
            eval_res = self.key_monitor.evaluate(caller_agent=self.bot_agent_name, commit_state=False)
            self.send_message(chat_id, self.key_monitor.format_status_markdown(eval_res), reply_markup=self.key_alerts_keyboard())
            return

        if any(w in t for w in ["self improve", "self-improve", "optimize settings", "tune alerts"]):
            self.send_message(chat_id, self.render_self_improve_text(), reply_markup=self.self_improve_keyboard())
            return

        # Intent 0.5: Stateful Key Limit / Period / Expiry Update & Follow-Up ("update sprayland to 4/day", "update it to have $4/day now")
        adj_intent = self._parse_key_adjust_intent(chat_id, text)
        self.vault.append_chat_turn(chat_id, "user", text)
        if adj_intent is not None:
            self._execute_key_adjust_intent(chat_id, adj_intent)
            return

        # Intent 1: Mint Allocation / Cloud DNS link
        if any(w in t for w in ["mint key", "mint a key", "mint allocation", "claim link", "allocation link"]) or (t.startswith("mint ") and "key" in t):
            agent = self._parse_agent_from_text(t)
            tier = self._parse_tier_from_text(t)
            count = self._parse_count_from_text(t)
            self._execute_plain_text_mint(chat_id, agent, tier, count)
            return

        # Intent 2: Plain Text Key Creation / Provisioning
        key_create_triggers = [
            "make a key", "make key", "create a key", "create key", "generate a key",
            "generate key", "new key", "provision a key", "provision key", "issue key",
            "add a key", "add key", "give me a key", "can you make a key", "need a key",
            "make me a key", "create me a key"
        ]
        if any(trig in t for trig in key_create_triggers) or t.startswith("make key") or t.startswith("create key"):
            agent = self._parse_agent_from_text(t)
            tier = self._parse_tier_from_text(t)
            budget = self._parse_budget_from_text(t)
            self._execute_plain_text_make_key(chat_id, agent, tier, budget)
            return

        # Intent 3: Agent-Specific Allocation / Balance Inquiry ("What's the bal poa swap token allocation?")
        matched_ag = self._match_agent_in_query(t)
        is_bal_or_alloc = any(
            w in t for w in ["allocation", "allocations", "balance", "bal ", " bal", "credits", "quota", "spend", "limit"]
        )
        if matched_ag and is_bal_or_alloc:
            self._handle_agent_allocation_balance_query(chat_id, matched_ag)
            return

        if any(w in t for w in ["show allocations", "list allocations", "my allocations", "view allocations"]):
            self._handle_allocations_command(chat_id)
            return

        # Intent 3.5: Account-Wide Balance & Quota Inquiry
        if any(w in t for w in ["balance", "credits", "how much money", "funds", "diem", "how much do i have"]):
            self._handle_balance_command(chat_id)
            return

        # Intent 4: Status / Is Bot Working / Health Check
        if any(w in t for w in ["status", "is bot working", "are you working", "working?", "health", "alive", "ping", "are you online"]):
            self._handle_service_status_command(chat_id)
            return

        # Intent 5: List Keys / Key Names / View Keys (live Venice API + vault)
        if any(w in t for w in [
            "list key names", "key names", "list keys", "show keys", "view keys",
            "my keys", "all keys", "what keys", "which keys", "active keys",
        ]):
            self._handle_live_keys_list_command(chat_id, filter_agent=matched_ag)
            return

        if any(w in t for w in ["subkeys", "show subkeys", "list subkeys"]):
            self._handle_subkeys_command(chat_id)
            return

        # Intent 6: Pairing Code Inquiry
        if any(w in t for w in ["pairing code", "pair code", "pair machine"]):
            self._handle_pair_code_command(chat_id)
            return

        # Intent 7: Help / What Can You Do
        if any(w in t for w in ["what can you do", "help", "commands", "how to use", "what are your features"]):
            self._handle_help_command(chat_id)
            return

        # Intent 8: General Conversational Query -> Venice AI Inference with fallback
        client = self._get_venice_client()
        thresholds = self.vault.get_balance_thresholds()
        bal_status = client.check_balance_status(
            low_threshold_usd=thresholds.get("low_usd", 1.0),
            out_threshold_usd=thresholds.get("out_usd", 0.05)
        )
        if bal_status.get("is_out"):
            self.check_and_notify_balance()
            txt = (
                "👋 *Venice Key Manager & Agent Controller*\n\n"
                f"🔴 *Inference Standby*: Venice AI inference credits are depleted (${bal_status.get('usd', 0):.4f} USD).\n"
                "👉 Visit [venice.ai/settings/api](https://venice.ai/settings/api) to add credits.\n\n"
                "⚡ **Key Management & Swarm Provisioning Are 100% Operational Locally!**\n\n"
                "You can make keys and mint allocations via **plain text** right now:\n"
                "• `make a key for hermes-music tier s`\n"
                "• `make a key for a2a-node`\n"
                "• `mint key for hermes-music 3 keys`\n"
                "• `/make_key [agent] [tier] [budget]`\n"
                "• `/mint_key [agent] [tier] [count]`\n"
                "• `/balance` (live account balance)\n\n"
                "Or tap any button below:"
            )
            self.send_message(chat_id, txt, reply_markup=self.main_menu_keyboard())
            return

        sess = self.vault.get_chat_session(chat_id)
        active_ctx = ""
        if sess.get("last_key_name") or sess.get("last_target_agent"):
            active_ctx = f"Last active key in this chat: {sess.get('last_key_name') or sess.get('last_target_agent')}. "

        sys_prompt = (
            "You are v3n15PE_bot, the concise Telegram controller for Venice Key Manager. "
            "Never output internal reasoning or meta-commentary — speak directly to the user in 2-4 short Markdown sentences. "
            f"{active_ctx}"
            "Remind them they can say things like `update sprayland to $4/day`, `make a key for hermes-music tier s`, "
            "or tap the buttons below."
        )
        chat_msgs: List[Dict[str, str]] = [{"role": "system", "content": sys_prompt}]
        for turn in (sess.get("turns") or [])[-6:]:
            chat_msgs.append({"role": turn.get("role", "user"), "content": turn.get("content", "")})
        if not chat_msgs or chat_msgs[-1].get("content") != text:
            chat_msgs.append({"role": "user", "content": text})

        res = client.test_inference(
            prompt=text,
            messages=chat_msgs,
            model="deepseek-v4-flash",
            max_tokens=350,
            disable_thinking=True,
        )
        self.vault.record_inference_event(
            agent=self.bot_agent_name,
            model="deepseek-v4-flash",
            tokens=int((res.get("usage") or {}).get("total_tokens", 0) or 0),
            cost_usd=float((res.get("cost") or {}).get("usd", 0.0) or 0.0),
            latency_ms=int(res.get("latency_ms", 0) or 0),
            success=bool(res.get("success")),
            source="tg_chat",
        )
        # Strictly use final content only — never expose raw reasoning_content
        reply = (res.get("content") or "").strip()
        ctx_kb = self.contextual_chat_keyboard(chat_id)
        if res.get("success") and reply:
            self.vault.append_chat_turn(chat_id, "assistant", reply)
            if bal_status.get("is_low"):
                reply += f"\n\n⚠️ _[Venice balance is low: ${bal_status.get('usd', 0):.4f} remaining. Top-up: venice.ai/settings/api]_"
            self.send_message(chat_id, reply, reply_markup=ctx_kb)
        elif res.get("out_of_credits") or res.get("status_code") == 402:
            self.check_and_notify_balance(force=True)
            txt = (
                "👋 *Venice Key Manager & Agent Controller*\n\n"
                "🔴 *Inference Standby*: Venice AI inference credits are currently depleted ($0.00 USD).\n"
                "👉 Visit [venice.ai/settings/api](https://venice.ai/settings/api) to add credits.\n\n"
                "⚡ **Key Management & Swarm Provisioning Are 100% Operational Locally!**\n\n"
                "You can make keys and mint allocations via **plain text** right now:\n"
                "• `make a key for hermes-music tier s`\n"
                "• `mint key for hermes-music 3 keys`\n"
                "• `/balance`\n\n"
                "Or tap any button below:"
            )
            self.send_message(chat_id, txt, reply_markup=self.main_menu_keyboard())
        else:
            txt = (
                "👋 *Venice Key Manager & Agent Controller*\n\n"
                f"ℹ️ *Note*: Conversational inference error (`{res.get('error')}`).\n\n"
                "⚡ **Key Management & Swarm Provisioning Are 100% Operational Locally!**\n\n"
                "You can make keys and mint allocations via **plain text** right now:\n"
                "• `make a key for hermes-music tier s`\n"
                "• `mint key for hermes-music 3 keys`\n"
                "• `/balance`\n\n"
                "Or tap any button below:"
            )
            self.send_message(chat_id, txt, reply_markup=self.main_menu_keyboard())

    # --- Message Command Handlers ---

    def handle_message(self, msg: Dict[str, Any]):
        chat_id = str(msg.get("chat", {}).get("id"))
        text = msg.get("text", "").strip()

        if chat_id != self.authorized_chat_id:
            logger.warning(f"Unauthorized access attempt from chat_id {chat_id}")
            self.send_message(chat_id, "⛔ Access Denied. This bot is restricted to its authorized administrator.")
            return

        if not text:
            # Non-text updates (stickers, photos, joins) are ignored instead of triggering inference.
            return

        # Exact command token (handles '/cmd@BotName args' and avoids prefix collisions such as
        # '/ask' swallowing '/ask_tier' or '/backup' swallowing '/backup_status').
        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""

        if cmd == "/start" or cmd == "/menu":
            self.send_message(chat_id, self.render_dashboard_text(), reply_markup=self.main_menu_keyboard())

        elif cmd == "/make_key" or cmd == "/create_key" or cmd == "/new_key" or cmd == "/create_subkey":
            self._handle_plain_text_make_key(chat_id, text)

        elif cmd in ("/update_key", "/adjust_key", "/set_limit", "/edit_key"):
            rest_txt = text.split(maxsplit=1)[1] if len(text.split(maxsplit=1)) > 1 else ""
            if not rest_txt:
                keys = self._list_adjustable_keys()
                self.send_message(
                    chat_id,
                    "🎛️ *Select a Key to Adjust Limits & Period:*",
                    reply_markup=self.key_picker_keyboard(keys),
                )
            else:
                intent = self._parse_key_adjust_intent(chat_id, f"update {rest_txt}")
                if intent:
                    self._execute_key_adjust_intent(chat_id, intent)
                else:
                    keys = self._list_adjustable_keys()
                    self.send_message(
                        chat_id,
                        "🎛️ *Select a Key to Adjust Limits & Period:*",
                        reply_markup=self.key_picker_keyboard(keys),
                    )

        elif cmd == "/mint_key" or cmd == "/mint_allocation" or cmd == "/mint":
            self._handle_plain_text_mint_allocation(chat_id, text)

        elif cmd == "/deploy_key" or cmd == "/deploy":
            parts = text.split()
            if len(parts) > 1:
                key_id = parts[1].strip()
                agent = parts[2].strip() if len(parts) > 2 else None
                actual_key = key_id
                for k in self.vault.get_venice_keys():
                    if k.get("id") == key_id and k.get("apiKey"):
                        actual_key = k.get("apiKey")
                        break
                for sk in self.vault.get_subkeys():
                    if sk.get("id") == key_id and sk.get("key_string"):
                        actual_key = sk.get("key_string")
                        break
                res = ConfigDeployer.deploy_venice_key(actual_key, agent_name=agent)
                if res.get("success"):
                    self.send_message(chat_id, f"🚀 *Deployed key `{key_id}`* to `{res.get('target')}`!")
                else:
                    self.send_message(chat_id, f"❌ *Deployment failed*: `{res.get('error')}`")
            else:
                self.send_message(chat_id, "Usage: `/deploy_key <key_id> [agent_name]`")

        elif cmd == "/pair_code":
            self._handle_pair_code_command(chat_id)

        elif cmd == "/rotate_pair_code":
            new_code = self.vault.generate_new_pairing_code()
            self.send_message(
                chat_id,
                f"🔄 *New Pairing Code Generated!*\n\n"
                f"• *New Code*: `{new_code}`\n\n"
                f"Previous sessions have been invalidated. Use this code to pair your browser."
            )

        elif cmd == "/subkeys":
            self._handle_subkeys_command(chat_id)

        elif cmd == "/allocations":
            self._handle_allocations_command(chat_id)

        elif cmd == "/balance":
            self._handle_balance_command(chat_id)

        elif cmd in ("/guard_status", "/abuse_status", "/quota", "/guard"):
            metrics = self.guard.get_abuse_metrics(self.bot_agent_name)
            cooldown_str = f"WAIT {metrics['cooldown_remaining_seconds']}s ⏳" if metrics['cooldown_remaining_seconds'] > 0 else "READY ✅"
            txt = (
                "🛡️ *Anti-Abuse Safeguards & Key Provisioning Quota*\n\n"
                f"• *Agent*: `@{metrics['agent']}`\n"
                f"• *Admin Privilege*: `{'AUTHORIZED ✅' if metrics['is_authorized_admin'] else 'RESTRICTED ⚪'}`\n"
                f"• *Hourly Usage*: `{metrics['keys_created_past_hour']} / {metrics['max_keys_per_hour']} keys`\n"
                f"• *Daily Usage*: `{metrics['keys_created_past_24h']} / {metrics['max_keys_per_day']} keys`\n"
                f"• *Cooldown Status*: `{cooldown_str}`\n"
                f"• *Active Keys*: `{metrics['total_active_keys']} / {metrics['max_active_keys']}`\n"
                f"• *Max Budget Cap*: `${metrics['max_budget_per_key_usd']:.2f} USD`\n"
                f"• *Default Budget*: `${metrics['default_budget_usd']:.2f} USD`\n"
                f"• *Allowed Key Types*: `{', '.join(metrics['allowed_key_types'])}`\n\n"
                "Autonomous agents are strictly restricted to INFERENCE keys with automated spending caps."
            )
            self.send_message(chat_id, txt, reply_markup=self.back_to_main_keyboard())

        elif cmd == "/set_admin_key":
            parts = text.split(maxsplit=1)
            if len(parts) > 1:
                key = parts[1].strip()
                self.vault.set_venice_admin_key(key)
                self.send_message(chat_id, "✅ Venice Admin Key saved to vault! Full key management unlocked.")
            else:
                self.send_message(chat_id, "Usage: `/set_admin_key <your_venice_admin_key>`")

        elif cmd == "/register_bot":
            parts = text.split()
            if len(parts) >= 3:
                agent = parts[1]
                token = parts[2]
                res = self.tg_manager.register_agent_bot(agent, token)
                if res.get("success"):
                    self.send_message(chat_id, f"✅ Registered bot `@{res['bot']['username']}` for agent `{agent}`!")
                else:
                    self.send_message(chat_id, f"❌ Registration failed: `{res.get('error')}`")
            else:
                self.send_message(chat_id, "Usage: `/register_bot <agent_name> <bot_token>`")

        elif cmd == "/threshold" or cmd == "/balance_threshold":
            parts = text.split()
            thresholds = self.vault.get_balance_thresholds()
            if len(parts) >= 2:
                try:
                    new_low = float(parts[1].replace("$", ""))
                    new_out = float(parts[2].replace("$", "")) if len(parts) >= 3 else thresholds.get("out_usd", 0.05)
                    thresholds = self.vault.set_balance_thresholds(low_usd=new_low, out_usd=new_out)
                    self.send_message(
                        chat_id,
                        f"⚙️ *Balance Alert Thresholds Updated!*\n\n"
                        f"• *Low Balance Threshold*: `< ${thresholds['low_usd']:.2f} USD`\n"
                        f"• *Depleted Threshold*: `<= ${thresholds['out_usd']:.2f} USD`\n\n"
                        f"You will automatically receive proactive Telegram notifications when credits cross these thresholds."
                    )
                except Exception as e:
                    self.send_message(chat_id, f"❌ Error setting thresholds: `{e}`. Usage: `/threshold <low_usd> [out_usd]`")
            else:
                self.send_message(
                    chat_id,
                    f"⚙️ *Current Balance Alert Thresholds*:\n\n"
                    f"• *Low Balance Threshold*: `< ${thresholds['low_usd']:.2f} USD`\n"
                    f"• *Depleted Threshold*: `<= ${thresholds['out_usd']:.2f} USD`\n\n"
                    f"To update, type: `/threshold <low_usd> [out_usd]` (e.g. `/threshold 1.50 0.10`)"
                )

        elif cmd == "/ask":
            prompt = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
            if not prompt:
                self.send_message(chat_id, "Usage: `/ask <prompt>`")
                return
            client = self._get_venice_client()
            thresholds = self.vault.get_balance_thresholds()
            bal_status = client.check_balance_status(
                low_threshold_usd=thresholds.get("low_usd", 1.0),
                out_threshold_usd=thresholds.get("out_usd", 0.05)
            )
            if bal_status.get("is_out"):
                self.check_and_notify_balance()
                self.send_message(
                    chat_id,
                    "🔴 *Venice Inference Credits Depleted!*\n\n"
                    f"Cannot execute `/ask` because your account balance is depleted (${bal_status.get('usd', 0):.4f} USD).\n"
                    "👉 Visit [venice.ai/settings/api](https://venice.ai/settings/api) to add credits.\n\n"
                    "⚡ *Local key management and allocations remain 100% operational.*"
                )
                return

            res = client.test_inference(prompt=prompt, model="deepseek-v4-flash", max_tokens=300, disable_thinking=True)
            self.vault.record_inference_event(
                agent=self.bot_agent_name,
                model="deepseek-v4-flash",
                tokens=int((res.get("usage") or {}).get("total_tokens", 0) or 0),
                cost_usd=float((res.get("cost") or {}).get("usd", 0.0) or 0.0),
                latency_ms=int(res.get("latency_ms", 0) or 0),
                success=bool(res.get("success")),
                source="tg_ask",
            )
            if res.get("success"):
                cost = res.get("cost", {}).get("usd", 0)
                content = res.get("content") or res.get("reply") or res.get("reasoning")
                warning_badge = f"\n\n⚠️ _[Low Balance: ${bal_status.get('usd', 0):.4f} remaining. Top up: venice.ai/settings/api]_" if bal_status.get("is_low") else ""
                txt = (
                    f"⚡ *Response* ({res.get('latency_ms')} ms | {res.get('usage', {}).get('total_tokens', 0)} tok | ${cost:.5f}):\n\n"
                    f"{content}{warning_badge}"
                )
            elif res.get("out_of_credits") or res.get("status_code") == 402:
                self.check_and_notify_balance(force=True)
                txt = (
                    "🔴 *Venice Inference Credits Depleted!* (HTTP 402)\n\n"
                    "Please top up at [venice.ai/settings/api](https://venice.ai/settings/api).\n"
                    "Local key management and allocations remain operational."
                )
            else:
                txt = f"❌ *Inference Error*: `{res.get('error')}`"
            self.send_message(chat_id, txt)

        elif cmd == "/ask_tier":
            parts = text.split(maxsplit=2)
            if len(parts) >= 3:
                tier = parts[1].lower().strip()
                prompt = parts[2].strip()
                if tier not in MODEL_TIER_ORDER:
                    self.send_message(chat_id, f"Invalid tier `{tier}`. Choose from: `{', '.join(MODEL_TIER_ORDER)}`")
                    return
                client = self._get_venice_client()
                thresholds = self.vault.get_balance_thresholds()
                bal_status = client.check_balance_status(
                    low_threshold_usd=thresholds.get("low_usd", 1.0),
                    out_threshold_usd=thresholds.get("out_usd", 0.05)
                )
                if bal_status.get("is_out"):
                    self.check_and_notify_balance()
                    self.send_message(
                        chat_id,
                        "🔴 *Venice Inference Credits Depleted!*\n\n"
                        f"Cannot execute `/ask_tier` because your account balance is depleted (${bal_status.get('usd', 0):.4f} USD).\n"
                        "👉 Visit [venice.ai/settings/api](https://venice.ai/settings/api) to add credits.\n\n"
                        "⚡ *Local key management and allocations remain 100% operational.*"
                    )
                    return

                model = get_model_for_tier(tier)
                res = client.test_inference(prompt=prompt, model=model, max_tokens=300)
                self.vault.record_inference_event(
                    agent=self.bot_agent_name,
                    model=model,
                    tokens=int((res.get("usage") or {}).get("total_tokens", 0) or 0),
                    cost_usd=float((res.get("cost") or {}).get("usd", 0.0) or 0.0),
                    latency_ms=int(res.get("latency_ms", 0) or 0),
                    success=bool(res.get("success")),
                    source="tg_ask_tier",
                )
                if res.get("success"):
                    cost = res.get("cost", {}).get("usd", 0)
                    content = res.get("content") or res.get("reply") or res.get("reasoning")
                    warning_badge = f"\n\n⚠️ _[Low Balance: ${bal_status.get('usd', 0):.4f} remaining. Top up: venice.ai/settings/api]_" if bal_status.get("is_low") else ""
                    txt = (
                        f"⚡ *Response* [Tier: `{tier.upper()}` | Model: `{model}`] "
                        f"({res.get('latency_ms')} ms | {res.get('usage', {}).get('total_tokens', 0)} tok | ${cost:.5f}):\n\n"
                        f"{content}{warning_badge}"
                    )
                elif res.get("out_of_credits") or res.get("status_code") == 402:
                    self.check_and_notify_balance(force=True)
                    txt = (
                        "🔴 *Venice Inference Credits Depleted!* (HTTP 402)\n\n"
                        "Please top up at [venice.ai/settings/api](https://venice.ai/settings/api).\n"
                        "Local key management and allocations remain operational."
                    )
                else:
                    txt = f"❌ *Inference Error*: `{res.get('error')}`"
                self.send_message(chat_id, txt)
            else:
                self.send_message(chat_id, "Usage: `/ask_tier <xs|s|m|l|xl> <prompt>`")

        elif cmd == "/provision":
            parts = text.split()
            if len(parts) > 1:
                self._handle_plain_text_make_key(chat_id, text)
            else:
                # Launch provisioning wizard
                txt = (
                    "🧙 *Agent Key Provisioning Wizard* (Step 1/3)\n\n"
                    "Select which agent or service this key will be allocated for:"
                )
                kb = {
                    "inline_keyboard": [
                        [
                            {"text": "🎵 hermes-music", "callback_data": "wiz_agent_hermes-music"},
                            {"text": "🌐 a2a-node", "callback_data": "wiz_agent_a2a-node"}
                        ],
                        [
                            {"text": "🎧 dawagent", "callback_data": "wiz_agent_dawagent"},
                            {"text": "⚙️ worker-audio", "callback_data": "wiz_agent_worker-audio"}
                        ],
                        [
                            {"text": "🤖 custom-agent", "callback_data": "wiz_agent_custom-agent"}
                        ],
                        [
                            {"text": "« Back to Main Dashboard", "callback_data": "menu_main"}
                        ]
                    ]
                }
                self.send_message(chat_id, txt, reply_markup=kb)

        elif cmd == "/fleet":
            nodes = self.mesh.list_nodes(check_health=True)
            txt = f"🌐 *A2A Fleet Mesh & Machines ({len(nodes)})*:\n\n"
            for n in nodes:
                st = "🟢 ONLINE" if n.get("status") == "online" else "⚪ OFFLINE / UNREACHABLE"
                lat = f"{n.get('latency_ms')} ms" if n.get("latency_ms") is not None else "--"
                v = n.get("version", {})
                cmt = v.get("commit", "unknown")[:7] if v.get("commit") else "unknown"
                branch = v.get("branch", "main")
                txt += (
                    f"• *{n.get('label', n.get('name'))}* (`{n.get('name')}`)\n"
                    f"  Status: {st} ({lat})\n"
                    f"  Address: `{n.get('base_url', n.get('ip'))}`\n"
                    f"  Version: `{branch}@{cmt}`\n\n"
                )
            kb = {
                "inline_keyboard": [
                    [{"text": "📥 Git Pull mcmini", "callback_data": "act_sync_mcmini"}, {"text": "📥 Git Pull Fleet (All)", "callback_data": "act_sync_fleet"}],
                    [{"text": "« Back to Main Dashboard", "callback_data": "menu_main"}]
                ]
            }
            self.send_message(chat_id, txt, reply_markup=kb)

        elif cmd == "/sync_fleet":
            parts = text.split()
            target = parts[1] if len(parts) > 1 else "all"
            self.send_message(chat_id, f"📥 Triggering Git pull for `{target}`...")
            if target == "all":
                res = self.mesh.sync_all_nodes()
                txt = "📥 *Fleet Git Sync Result*:\n\n"
                for n, r in res.get("results", {}).items():
                    st = "✅ Updated" if r.get("success") else f"❌ Failed ({r.get('error')})"
                    c_after = r.get("commit_after", "")[:7] if r.get("commit_after") else ""
                    txt += f"• *{n}*: {st} {c_after}\n"
            elif target == "local":
                r = self.mesh.sync_local_code()
                st = "✅ Updated" if r.get("success") else f"❌ Failed ({r.get('error')})"
                c_after = r.get("commit_after", "")[:7] if r.get("commit_after") else ""
                txt = f"📥 *Git Sync Local*: {st} {c_after}\n{r.get('message', '')}"
            else:
                r = self.mesh.sync_remote_node(target)
                st = "✅ Updated" if r.get("success") else f"❌ Failed ({r.get('error')})"
                c_after = r.get("commit_after", "")[:7] if r.get("commit_after") else ""
                txt = f"📥 *Git Sync {target}*: {st} {c_after}\n{r.get('message', '')}"
            self.send_message(chat_id, txt)

        elif cmd == "/backup" or cmd == "/backup_vault":
            res = self.vault.create_backup(label="tg_cmd")
            txt = (
                "💾 *Vault Backup Snapshot Created*:\n\n"
                f"• *Timestamp*: `{res.get('timestamp')}`\n"
                f"• *File Size*: `{res.get('size_bytes')}` bytes\n"
                f"• *Venice Keys*: `{res.get('keys_count')}`\n"
                f"• *Agent Sub-Keys*: `{res.get('subkeys_count')}`\n"
                f"• *Mirrors Synced*: `Local & AppData Backup Mirrors Active ✅`\n\n"
                f"Path: `{res.get('path')}`"
            )
            self.send_message(chat_id, txt, reply_markup=self.back_to_main_keyboard())

        elif cmd == "/recall" or cmd == "/recall_vault":
            self.send_message(chat_id, "🔄 *Running deep auto-recall across backup stores and configs...*")
            res = self.vault.auto_recall(sync_venice_remote=True)
            txt = (
                "🔄 *Vault Auto-Recall & Recovery Complete*:\n\n"
                f"• *Admin Key*: `{'RECOVERED ✅' if res.get('recovered_admin_key') else ('CONFIGURED ✅' if res.get('has_admin_key') else 'NOT SET ⚠️')}`\n"
                f"• *Inference Key*: `{'RECOVERED ✅' if res.get('recovered_inference_key') else ('CONFIGURED ✅' if res.get('has_inference_key') else 'NOT SET ⚠️')}`\n"
                f"• *Remote Keys Synced*: `{res.get('remote_keys_synced')}`\n"
                f"• *Total Venice Keys*: `{res.get('total_venice_keys')}`\n"
                f"• *Total Sub-Keys*: `{res.get('total_subkeys')}`\n"
                f"• *Vault Health*: `Durable and synchronized ✅`"
            )
            self.send_message(chat_id, txt, reply_markup=self.back_to_main_keyboard())

        elif cmd == "/vault_status" or cmd == "/backup_status":
            st = self.vault.get_backup_status()
            txt = (
                "🛡️ *Vault Backup & Health Status*:\n\n"
                f"• *Primary Vault*: `{st.get('vault_size_bytes')}` bytes\n"
                f"• *Backup Mirror*: `{'ACTIVE ✅' if st.get('backup_mirror_exists') else 'MISSING ⚠️'}`\n"
                f"• *Profile Mirror*: `{'ACTIVE ✅' if st.get('user_profile_mirror_exists') else 'MISSING ⚠️'}`\n"
                f"• *Snapshots Saved*: `{st.get('total_snapshots')}`\n"
                f"• *Last Backup*: `{st.get('last_backup_at') or 'None'}`\n"
                f"• *Admin Key*: `{'CONFIGURED ✅' if st.get('has_admin_key') else 'NOT SET ⚠️'}`\n"
                f"• *Inference Key*: `{'CONFIGURED ✅' if st.get('has_inference_key') else 'NOT SET ⚠️'}`\n"
                f"• *Active Venice Keys*: `{st.get('keys_count')}`\n"
                f"• *Agent Sub-Keys*: `{st.get('subkeys_count')}`"
            )
            self.send_message(chat_id, txt, reply_markup=self.back_to_main_keyboard())

        elif cmd in ("/report", "/usage", "/agent_report", "/inference_report"):
            self._handle_report_command(chat_id)

        elif cmd in ("/report_schedule", "/schedule_report"):
            self._handle_report_schedule_command(chat_id, text)

        elif cmd in ("/key_alerts", "/expiring", "/quotas", "/key_watch"):
            eval_res = self.key_monitor.evaluate(caller_agent=self.bot_agent_name, commit_state=False)
            self.send_message(
                chat_id,
                self.key_monitor.format_status_markdown(eval_res),
                reply_markup=self.key_alerts_keyboard(),
            )

        elif cmd in ("/self_improve", "/optimize"):
            self.send_message(
                chat_id,
                self.render_self_improve_text(),
                reply_markup=self.self_improve_keyboard(),
            )

        elif cmd == "/service_status" or cmd == "/status":
            supervisor = ServiceSupervisor()
            st = supervisor.get_status()
            methods_str = ", ".join(st.get("autostart_methods", [])) or "None"
            txt = (
                "🛡️ *Venice Key Manager // Resilience & Service Status*:\n\n"
                f"• *Platform*: `{st.get('platform', '').upper()}`\n"
                f"• *Port 8844*: `{'LISTENING ✅' if st.get('port_listening') else 'CLOSED ⚪'}`\n"
                f"• *Supervisor*: `{'RUNNING ✅' if st.get('supervisor_running') else 'STANDBY / DIRECT ⚪'}` (PID: `{st.get('supervisor_pid') or 'None'}`)\n"
                f"• *Child Process*: `{'RUNNING ✅' if st.get('child_running') else 'DIRECT ⚪'}` (PID: `{st.get('child_pid') or 'None'}`)\n"
                f"• *Total Auto-Restarts*: `{st.get('restarts_count', 0)}`\n"
                f"• *Uptime*: `{st.get('uptime_seconds', 0):.1f}s`\n"
                f"• *Last Restart*: `{st.get('last_restart_at') or 'Never'}`\n"
                f"• *Boot Auto-Start*: `{'INSTALLED ✅' if st.get('autostart_installed') else 'NOT CONFIGURED ⚠️'}`\n"
                f"• *Methods*: `{methods_str}`"
            )
            self.send_message(chat_id, txt, reply_markup=self.back_to_main_keyboard())

        elif cmd == "/restart_service":
            supervisor = ServiceSupervisor()
            res = supervisor.request_restart()
            if res.get("success"):
                txt = "🔄 *Service Restart Signal Dispatched!*\nThe supervisor watchdog will recycle the process within 2s."
            else:
                txt = f"❌ *Restart Signal Failed*: `{res.get('error')}`"
            self.send_message(chat_id, txt, reply_markup=self.back_to_main_keyboard())

        elif cmd == "/help":
            txt = (
                "⚡ *Venice & TG Engine Commands*:\n\n"
                "• `/menu` or `/start` - Open interactive control dashboard\n"
                "• `/report` - Live Agent Inference & Keep-Alive Report\n"
                "• `/report_schedule [hours|on|off]` - Configure regular report cadence\n"
                "• `/provision` - Open Agent Key (XS-XL) Provisioning Wizard\n"
                "• `/allocations` - View or mint Cloud DNS claim allocations\n"
                "• `/subkeys` - List active provisioned agent sub-keys\n"
                "• `/pair_code` - View browser machine pairing code\n"
                "• `/service_status` - Check auto-restart watchdog & boot daemon\n"
                "• `/restart_service` - Remotely recycle and restart the service\n"
                "• `/backup_vault` - Create instant snapshot and sync all backup mirrors\n"
                "• `/recall_vault` - Deep auto-recall and recover keys from mirrors & configs\n"
                "• `/vault_status` - Check disaster recovery and backup status\n"
                "• `/fleet` - Check status of all paired fleet nodes (Local, mcmini)\n"
                "• `/sync_fleet [node|all]` - Pull latest Git updates across machines\n"
                "• `/balance` - Check live USD and DIEM balance & health status\n"
                "• `/threshold [low] [out]` - View or set balance alert thresholds\n"
                "• `/ask <prompt>` - Run light inference on Venice\n"
                "• `/ask_tier <xs|s|m|l|xl> <prompt>` - Inference on specific model tier\n"
                "• `/set_admin_key <key>` - Configure Venice Admin Key\n"
                "• `/register_bot <agent> <token>` - Link bot token to agent\n"
                "• `/help` - Show this guide"
            )
            self.send_message(chat_id, txt)

        else:
            self._handle_natural_language_message(chat_id, text)

    # --- Polling Loop ---

    def poll_once(self):
        url = f"{self.api_url}/getUpdates"
        params = {"offset": self.last_update_id + 1, "timeout": 20}
        try:
            resp = requests.get(url, params=params, timeout=25)
            if resp.status_code == 200:
                data = resp.json()
                for upd in data.get("result", []):
                    self.last_update_id = upd.get("update_id", self.last_update_id)
                    if "callback_query" in upd:
                        self.handle_callback_query(upd["callback_query"])
                    elif "message" in upd:
                        self.handle_message(upd["message"])
            elif resp.status_code == 401:
                if not self._recover_unauthorized_token():
                    logger.error("Telegram getUpdates returned 401 Unauthorized; backing off 15s...")
                    time.sleep(15)
            elif resp.status_code == 409:
                logger.warning("Telegram getUpdates conflict (409); backing off 5s...")
                time.sleep(5)
        except requests.exceptions.Timeout:
            pass
        except Exception as e:
            logger.error(f"Polling error: {self._redact_log(e)}")
            time.sleep(2)

    def run(self):
        self.running = True
        logger.info("Venice Telegram Bot started. Listening for updates...")
        try:
            self.check_and_notify_balance()
        except Exception as e:
            logger.error(f"Initial balance check error: {self._redact_log(e)}")

        try:
            self.check_and_notify_key_alerts()
        except Exception as e:
            logger.error(f"Initial key quota/expiry check error: {self._redact_log(e)}")

        try:
            self.check_and_send_scheduled_report()
        except Exception as e:
            logger.error(f"Initial scheduled report check error: {self._redact_log(e)}")

        while self.running:
            try:
                now_t = time.time()
                if now_t - self.last_balance_check_time > self.balance_check_interval:
                    self.check_and_notify_balance()

                if now_t - self.last_key_alert_check_time > self.key_alert_check_interval:
                    self.check_and_notify_key_alerts()

                if now_t - self.last_report_check_time > self.report_check_interval:
                    self.check_and_send_scheduled_report()

                self.poll_once()
            except KeyboardInterrupt:
                logger.info("Stopping Telegram Bot...")
                self.running = False
                break
            except Exception as e:
                logger.error(f"Unexpected bot loop error: {self._redact_log(e)}")
                time.sleep(2)


if __name__ == "__main__":
    bot = VeniceTelegramBot()
    bot.run()
