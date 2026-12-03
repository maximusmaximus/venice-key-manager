"""
Unit & integration tests for:
1. True Venice wallet balance (/billing/balance) + bot key cap separation
2. Deduplicated 24h account-wide usage history (/billing/usage-history)
3. Progressive >=10% key quota milestones (10%, 50%, 80%, 100%) + auto-reset per period
4. Key expiration notifications (immediate SET + 7D, 24H, 1H, EXPIRED)
5. Smart project key auto-grouping (poaswap, poa-domains, sp2a, allegory, etc.)
6. Telegram /key_alerts, Self-Improve Q&A buttons, Web API, and MCP tool
"""

from datetime import datetime, timedelta, timezone
import json
import shutil
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.key_monitor import KeyQuotaExpiryMonitor
from core.reporter import AgentInferenceReporter
from core.vault import KeyVault
from core.venice_client import VeniceClient
from mcp.server import VeniceMCPServer
from telegram.bot import VeniceTelegramBot
from web.server import DashboardRequestHandler, start_web_server

MOCK_ADMIN = "VENICE_ADMIN_KEY_MOCK_UNIT_TEST_001"
MOCK_INF = "VENICE_INFERENCE_KEY_MOCK_UNIT_TEST_002"
MOCK_BOT_TOKEN = "100000555:MOCK_BOT_TOKEN_UNIT_TEST_ONLY_VALUE"
MOCK_CHAT_ID = "100000777"
MOCK_PAIR = "VK-KEYALERTS1"


class TestKeyQuotaExpiryAndWalletBalance(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vkm_quota_exp_"))
        self.vault = KeyVault(vault_path=self.tmp / "venice_vault.json")
        self.vault.set_pairing_code(MOCK_PAIR)
        self.vault.set_venice_inference_key(MOCK_INF)
        self.vault.set_agent_admin_key("v3n15PE_bot", MOCK_ADMIN)
        self.vault.set_telegram_master_token(MOCK_BOT_TOKEN)
        self.vault.set_authorized_chat_id(MOCK_CHAT_ID)
        VeniceClient._usage_history_cache.clear()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        VeniceClient._usage_history_cache.clear()

    def test_1_wallet_balance_and_usage_history_deduplication(self):
        """VeniceClient prefers /billing/balance over per-key cap and deduplicates requestIds."""
        client = VeniceClient(admin_key=MOCK_ADMIN, inference_key=MOCK_INF)

        def fake_get(url, headers=None, params=None, timeout=12):
            resp = MagicMock()
            resp.status_code = 200
            if url.endswith("/billing/balance"):
                resp.json.return_value = {
                    "canConsume": True,
                    "consumptionCurrency": "USD",
                    "balances": {"usd": 39.7826, "diem": 0.0, "bundledCredits": 0.0, "earnedCredits": 0.0},
                }
            elif url.endswith("/api_keys/rate_limits"):
                resp.json.return_value = {
                    "data": {
                        "balances": {"USD": 4.6027, "DIEM": 0.0, "BUNDLED_CREDITS": 0.0},
                        "apiTier": {"id": "paid", "isCharged": True},
                        "accessPermitted": True,
                        "nextEpochBegins": "2026-12-04T00:00:00.000Z",
                        "rateLimits": [],
                    }
                }
            elif url.endswith("/billing/usage-history"):
                # Same requestId across input + output + cache rows -> must count 1 request & 1050 tokens, sum USD
                resp.json.return_value = {
                    "data": [
                        {
                            "sku": "deepseek-v4-1-flash-api-llm-input-mtoken",
                            "amount": -0.0010,
                            "apiKeyId": "key_poa_1",
                            "currency": "USD",
                            "inferenceDetails": {
                                "requestId": "req-abc-1",
                                "promptTokens": 1000,
                                "completionTokens": 50,
                                "inferenceExecutionTime": 400,
                            },
                        },
                        {
                            "sku": "deepseek-v4-1-flash-api-llm-output-mtoken",
                            "amount": -0.0025,
                            "apiKeyId": "key_poa_1",
                            "currency": "USD",
                            "inferenceDetails": {
                                "requestId": "req-abc-1",
                                "promptTokens": 1000,
                                "completionTokens": 50,
                                "inferenceExecutionTime": 400,
                            },
                        },
                    ],
                    "nextCursor": None,
                }
            return resp

        with patch("core.venice_client.requests.get", side_effect=fake_get):
            bal = client.check_balance_status()
            self.assertEqual(bal["balance_source"], "billing_wallet")
            self.assertAlmostEqual(bal["usd"], 39.7826, places=4)
            self.assertAlmostEqual(bal["bot_key_remaining_usd"], 4.6027, places=4)
            self.assertEqual(bal["status"], "HEALTHY")

            uh = client.get_usage_history_24h(force_refresh=True)
            self.assertTrue(uh["success"])
            self.assertEqual(uh["total_requests"], 1)
            self.assertEqual(uh["total_tokens"], 1050)
            self.assertAlmostEqual(uh["spend_usd"], 0.0035, places=4)
            self.assertEqual(uh["by_key"]["key_poa_1"]["requests"], 1)
            self.assertEqual(uh["by_key"]["key_poa_1"]["tokens"], 1050)

    def test_2_progressive_10_pct_quota_milestones_and_period_reset(self):
        """Quota monitor fires at 10%, steps up at 50%/80%/100%, deduplicates, and resets next period."""
        mon = KeyQuotaExpiryMonitor(vault=self.vault)
        day1 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
        day2 = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)

        remote_keys = [
            {
                "id": "k_poaswap",
                "description": "poaswap (M Tier Main)",
                "last6Chars": "1NQm70",
                "apiKeyType": "INFERENCE",
                "limitPeriod": "EPOCH",
                "consumptionLimits": {"usd": 5.0},
                "currentPeriodUsage": {"usd": "0.60"},  # 12% -> crosses 10%
            }
        ]

        with patch.object(VeniceClient, "list_keys", return_value={"success": True, "keys": remote_keys}):
            # 1. Crosses 10% -> notifies milestone 10
            r1 = mon.evaluate(commit_state=True, now_dt=day1)
            self.assertEqual(len(r1["pending_notifications"]), 1)
            self.assertEqual(r1["pending_notifications"][0]["milestone"], 10)
            self.assertEqual(r1["pending_notifications"][0]["agent"], "poaswap")

            # 2. Re-evaluate at 25% same day -> below 50%, so 0 new notifications
            remote_keys[0]["currentPeriodUsage"]["usd"] = "1.25"
            r2 = mon.evaluate(commit_state=True, now_dt=day1)
            self.assertEqual(len(r2["pending_notifications"]), 0)
            self.assertEqual(len(r2["quota_keys"]), 1)

            # 3. Jumps to 85% same day -> crosses 80% milestone -> notifies once for 80%
            remote_keys[0]["currentPeriodUsage"]["usd"] = "4.25"
            r3 = mon.evaluate(commit_state=True, now_dt=day1)
            self.assertEqual(len(r3["pending_notifications"]), 1)
            self.assertEqual(r3["pending_notifications"][0]["milestone"], 80)

            # 4. Next EPOCH day starts at 15% -> auto-resets and fires 10% milestone again!
            remote_keys[0]["currentPeriodUsage"]["usd"] = "0.75"
            r4 = mon.evaluate(commit_state=True, now_dt=day2)
            self.assertEqual(len(r4["pending_notifications"]), 1)
            self.assertEqual(r4["pending_notifications"][0]["milestone"], 10)

    def test_3_expiration_stages_from_set_to_expired(self):
        """Expiration monitor notifies immediately when expiresAt is set, then at 7D, 24H, 1H, EXPIRED."""
        mon = KeyQuotaExpiryMonitor(vault=self.vault)
        exp_iso = "2026-12-20T08:00:00.000Z"
        remote_keys = [
            {
                "id": "k_exp_1",
                "description": "xero emoji world",
                "last6Chars": "ucu4pb",
                "apiKeyType": "INFERENCE",
                "expiresAt": exp_iso,
                "consumptionLimits": {"usd": 1.0},
                "currentPeriodUsage": {"usd": "0.00"},
            }
        ]

        with patch.object(VeniceClient, "list_keys", return_value={"success": True, "keys": remote_keys}):
            # 16 days before expiry -> SET stage fires once
            t_set = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
            res_set = mon.evaluate(commit_state=True, now_dt=t_set)
            self.assertEqual(len(res_set["pending_notifications"]), 1)
            self.assertEqual(res_set["pending_notifications"][0]["stage"], "SET")
            self.assertEqual(res_set["pending_notifications"][0]["agent"], "xero-emoji")

            # Same window -> deduplicated
            res_dup = mon.evaluate(commit_state=True, now_dt=t_set + timedelta(hours=2))
            self.assertEqual(len(res_dup["pending_notifications"]), 0)

            # 5 days before expiry -> 7D stage fires
            t_7d = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)
            res_7d = mon.evaluate(commit_state=True, now_dt=t_7d)
            self.assertEqual(len(res_7d["pending_notifications"]), 1)
            self.assertEqual(res_7d["pending_notifications"][0]["stage"], "7D")

            # 12 hours before expiry -> 24H stage fires
            t_24h = datetime(2026, 12, 19, 20, 0, tzinfo=timezone.utc)
            res_24h = mon.evaluate(commit_state=True, now_dt=t_24h)
            self.assertEqual(len(res_24h["pending_notifications"]), 1)
            self.assertEqual(res_24h["pending_notifications"][0]["stage"], "24H")

            # 30 mins before expiry -> 1H stage fires
            t_1h = datetime(2026, 12, 20, 7, 30, tzinfo=timezone.utc)
            res_1h = mon.evaluate(commit_state=True, now_dt=t_1h)
            self.assertEqual(len(res_1h["pending_notifications"]), 1)
            self.assertEqual(res_1h["pending_notifications"][0]["stage"], "1H")

            # Past expiry -> EXPIRED stage fires
            t_exp = datetime(2026, 12, 20, 8, 5, tzinfo=timezone.utc)
            res_exp = mon.evaluate(commit_state=True, now_dt=t_exp)
            self.assertEqual(len(res_exp["pending_notifications"]), 1)
            self.assertEqual(res_exp["pending_notifications"][0]["stage"], "EXPIRED")

    def test_4_auto_group_project_keys_and_top_bal_markdown(self):
        """Reporter auto-groups project keys instead of 'shared' and renders Wallet + Bot Key Cap."""
        remote_keys = [
            {"id": "k1", "description": "poaswap (M Tier Main)", "usage": {"trailingSevenDays": {"usd": "2.15"}}, "currentPeriodUsage": {"usd": "2.11"}, "consumptionLimits": {"usd": 5.0}},
            {"id": "k2", "description": "poaswap-planner (M Tier Planner)", "usage": {"trailingSevenDays": {"usd": "0.05"}}, "currentPeriodUsage": {"usd": "0.05"}, "consumptionLimits": {"usd": 5.0}},
            {"id": "k3", "description": "poa-domains (M Tier)", "usage": {"trailingSevenDays": {"usd": "7.38"}}, "currentPeriodUsage": {"usd": "3.02"}, "consumptionLimits": {"usd": 5.0}},
            {"id": "k4", "description": "sp2a", "usage": {"trailingSevenDays": {"usd": "19.40"}}, "currentPeriodUsage": {"usd": "19.40"}, "consumptionLimits": {"usd": 40.0}},
            {"id": "k5", "description": "allegory", "usage": {"trailingSevenDays": {"usd": "9.45"}}, "currentPeriodUsage": {"usd": "0.91"}, "consumptionLimits": {"usd": 1.0}},
        ]
        with patch.object(VeniceClient, "get_billing_balance", return_value={
            "success": True, "can_consume": True, "usd": 39.7826, "diem": 0.0, "bundled_credits": 0.0, "earned_credits": 0.0
        }), patch.object(VeniceClient, "get_rate_limits", return_value={
            "success": True, "balances": {"USD": 4.6027, "DIEM": 0.0}, "apiTier": {"id": "paid"}, "accessPermitted": True
        }), patch.object(VeniceClient, "get_usage_history_24h", return_value={
            "success": True, "total_requests": 68, "total_tokens": 3697000, "spend_usd": 4.12, "truncated": False,
            "by_key": {"k3": {"requests": 48, "tokens": 2700000, "spend_usd": 3.0, "avg_latency_ms": 420}},
        }), patch.object(VeniceClient, "list_keys", return_value={"success": True, "keys": remote_keys}):
            reporter = AgentInferenceReporter(vault=self.vault)
            rpt = reporter.generate_report(include_service=False)
            agents_by_name = {a["agent"]: a for a in rpt["agents"]}
            self.assertIn("poaswap", agents_by_name)
            self.assertEqual(agents_by_name["poaswap"]["active_keys_count"], 2)
            self.assertIn("poa-domains", agents_by_name)
            self.assertEqual(agents_by_name["poa-domains"]["calls_24h"], 48)
            self.assertIn("sp2a", agents_by_name)
            self.assertIn("allegory", agents_by_name)
            self.assertNotIn("shared", agents_by_name)

            md = reporter.format_telegram_markdown(rpt)
            self.assertIn("*Wallet Balance*: `$39.7826 USD`", md)
            self.assertIn("*Local Bot Key Cap*: `$4.6027 USD` remaining", md)
            self.assertIn("*24h API Activity*: `68 reqs`", md)
            self.assertIn("▓▓▓▓", md)  # visual quota bar
            self.assertNotIn("*allegory* (`allegory`)", md)  # no redundant duplicate agent suffix
            self.assertNotIn("next in `0s`", md)
            self.assertNotIn(MOCK_ADMIN, md)
            self.assertNotIn(MOCK_INF, md)

    def test_5_telegram_self_improve_and_key_alerts_dispatch(self):
        """Telegram bot dispatches key alerts and handles Self-Improve Q&A tap buttons."""
        bot = VeniceTelegramBot(vault=self.vault)
        sent_msgs = []
        edited_msgs = []
        bot.send_message = lambda cid, txt, reply_markup=None, parse_mode="Markdown": (
            sent_msgs.append((cid, txt, reply_markup)) or {"ok": True}
        )
        bot.edit_message = lambda cid, mid, txt, reply_markup=None, parse_mode="Markdown": (
            edited_msgs.append((cid, mid, txt, reply_markup)) or {"ok": True}
        )
        bot.answer_callback = lambda *a, **kw: None

        remote_keys = [
            {
                "id": "k_alert_1",
                "description": "allegory",
                "last6Chars": "abc123",
                "limitPeriod": "EPOCH",
                "consumptionLimits": {"usd": 1.0},
                "currentPeriodUsage": {"usd": "0.91"},
                "expiresAt": "2026-12-19T08:00:00.000Z",
            }
        ]
        with patch.object(VeniceClient, "list_keys", return_value={"success": True, "keys": remote_keys}):
            res = bot.check_and_notify_key_alerts()
            self.assertEqual(len(res["pending_notifications"]), 2)  # quota (80%) + expiration (SET)
            self.assertEqual(len(sent_msgs), 1)
            self.assertIn("VENICE KEY QUOTA & EXPIRATION ALERT", sent_msgs[0][1])

            # Second poll -> deduplicated, no duplicate spam
            res2 = bot.check_and_notify_key_alerts()
            self.assertEqual(len(res2["pending_notifications"]), 0)
            self.assertEqual(len(sent_msgs), 1)

            # Self-Improve interactive Q&A button updates milestones & threshold
            bot.handle_callback_query({
                "id": "cb1",
                "data": "si_ms_single",
                "message": {"message_id": 10, "chat": {"id": MOCK_CHAT_ID}},
            })
            self.assertEqual(self.vault.get_key_alert_settings()["quota_milestones"], [10])
            self.assertIn("SELF-IMPROVE", edited_msgs[-1][2])

            bot.handle_callback_query({
                "id": "cb2",
                "data": "si_low_5",
                "message": {"message_id": 10, "chat": {"id": MOCK_CHAT_ID}},
            })
            self.assertEqual(self.vault.get_balance_thresholds()["low_usd"], 5.0)

    def test_6_web_and_mcp_key_alert_endpoints(self):
        """Web /api/keys/alerts and MCP venice_key_quota_expiry_alerts return redacted watch data."""
        mcp = VeniceMCPServer(vault=self.vault)
        remote_keys = [
            {
                "id": "k_mcp_1",
                "apiKey": MOCK_INF,
                "description": "poa-domains (M Tier)",
                "limitPeriod": "MONTH",
                "consumptionLimits": {"usd": 5.0},
                "currentPeriodUsage": {"usd": "3.02"},
            }
        ]
        with patch.object(VeniceClient, "list_keys", return_value={"success": True, "keys": remote_keys}):
            mcp_res = mcp.execute_tool("venice_key_quota_expiry_alerts", {"quota_milestones": [10, 50, 80, 100]})
            self.assertTrue(mcp_res["success"])
            self.assertEqual(mcp_res["counts"]["quota_watch_count"], 1)
            self.assertNotIn(MOCK_INF, json.dumps(mcp_res))

            old_vault = DashboardRequestHandler.vault
            httpd = start_web_server(port=0, host="127.0.0.1", daemon=True, vault=self.vault)
            try:
                port = httpd.server_address[1]
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/keys/alerts",
                    headers={"X-Pairing-Code": MOCK_PAIR},
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["success"])
                self.assertEqual(data["counts"]["quota_watch_count"], 1)
                self.assertNotIn(MOCK_INF, json.dumps(data))
            finally:
                httpd.shutdown()
                httpd.server_close()
                DashboardRequestHandler.vault = old_vault


if __name__ == "__main__":
    unittest.main()
