"""
End-to-end tests for Stateful Key Adjustments, Contextual Smart Buttons,
In-Place PATCH /api_keys Updates, and Reasoning-Token Leak Prevention.
"""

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

from core.vault import KeyVault
from core.venice_client import VeniceClient
from mcp.server import VeniceMCPServer
from telegram.bot import VeniceTelegramBot
from web.server import DashboardRequestHandler, start_web_server

MOCK_ADMIN = "VENICE_ADMIN_KEY_MOCK_ADJUST_TEST_01"
MOCK_INF = "VENICE_INFERENCE_KEY_MOCK_ADJUST_TEST_02"
MOCK_TG_TOKEN = "100000888:MOCK_ADJUST_BOT_TOKEN_UNIT_TEST"
MOCK_CHAT = "100000999"
MOCK_PAIR = "VK-ADJUSTTEST"


class TestStatefulKeyAdjustAndButtons(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vkm_adj_test_"))
        self.vault = KeyVault(vault_path=self.tmp / "venice_vault.json")
        self.vault.set_pairing_code(MOCK_PAIR)
        self.vault.set_venice_inference_key(MOCK_INF)
        self.vault.set_agent_admin_key("v3n15PE_bot", MOCK_ADMIN)
        self.vault.set_telegram_master_token(MOCK_TG_TOKEN)
        self.vault.set_authorized_chat_id(MOCK_CHAT)

        self.spray_key = {
            "id": "643c67fe-8af5-4009-9267-3044c0afca83",
            "apiKeyType": "INFERENCE",
            "description": "sprayland (M Tier $3/day)",
            "last6Chars": "EEKXxW",
            "limitPeriod": "EPOCH",
            "consumptionLimits": {"usd": 3.0},
            "currentPeriodUsage": {"usd": "2.9214"},
            "usage": {"trailingSevenDays": {"usd": "5.8197"}},
            "expiresAt": None,
        }

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_1_screenshot_scenario_direct_and_followup_adjust_with_smart_buttons(self):
        """
        Reproduces the exact Telegram flow:
        1. 'update sprayland to have 4/day' -> PATCH /api_keys to $4.00 EPOCH + smart buttons
        2. 'no keep the request the same, we want to update it to have $6/day now' -> resolves 'it'
           from session memory and updates sprayland in-place to $6.00 EPOCH!
        """
        bot = VeniceTelegramBot(vault=self.vault)
        sent = []
        edited = []
        bot.send_message = lambda cid, txt, reply_markup=None, parse_mode="Markdown": (
            sent.append({"text": txt, "kb": reply_markup}) or {"ok": True}
        )
        bot.edit_message = lambda cid, mid, txt, reply_markup=None, parse_mode="Markdown": (
            edited.append({"text": txt, "kb": reply_markup}) or {"ok": True}
        )
        bot.answer_callback = lambda *a, **kw: None

        patch_payloads = []

        def fake_patch(url, headers=None, json=None, timeout=20):
            patch_payloads.append(json)
            # Reflect updated limit in our mocked remote key
            if json.get("consumptionLimit"):
                self.spray_key["consumptionLimits"]["usd"] = json["consumptionLimit"]["usd"]
            if json.get("limitPeriod"):
                self.spray_key["limitPeriod"] = json["limitPeriod"]
            if json.get("description"):
                self.spray_key["description"] = json["description"]
            resp = MagicMock()
            resp.status_code = 200
            resp.text = '{"data": {}}'
            resp.json.return_value = {"data": dict(self.spray_key)}
            return resp

        with patch.object(VeniceClient, "list_keys", side_effect=lambda **kw: {"success": True, "keys": [dict(self.spray_key)]}), \
             patch("core.venice_client.requests.patch", side_effect=fake_patch):

            # Turn 1: 'update sprayland to have 4/day' (no '$' sign!)
            bot.handle_message({"chat": {"id": MOCK_CHAT}, "text": "update sprayland to have 4/day"})
            self.assertEqual(len(patch_payloads), 1)
            self.assertEqual(patch_payloads[-1]["id"], self.spray_key["id"])
            self.assertEqual(patch_payloads[-1]["consumptionLimit"]["usd"], 4.0)
            self.assertEqual(patch_payloads[-1]["limitPeriod"], "EPOCH")
            self.assertEqual(patch_payloads[-1]["description"], "sprayland (M Tier $4/day)")
            self.assertIn("KEY LIMIT & QUOTA CONTROLLER", sent[-1]["text"])
            self.assertIn("$4.00 USD / Daily (EPOCH)", sent[-1]["text"])

            # Verify smart buttons exist and fit within Telegram's 64-byte callback_data limit
            kb_rows = sent[-1]["kb"]["inline_keyboard"]
            all_cb_data = [btn["callback_data"] for row in kb_rows for btn in row]
            self.assertTrue(any("kadj_s_643c67fe_4_E" == cb for cb in all_cb_data))
            for cb in all_cb_data:
                self.assertLessEqual(len(cb.encode("utf-8")), 64)

            # Turn 2: Follow-up 'no keep the request the same, we want to update it to have $6/day now'
            bot.handle_message({
                "chat": {"id": MOCK_CHAT},
                "text": "no keep the request the same, we want to update it to have $6/day now",
            })
            self.assertEqual(len(patch_payloads), 2)
            self.assertEqual(patch_payloads[-1]["consumptionLimit"]["usd"], 6.0)
            self.assertEqual(patch_payloads[-1]["limitPeriod"], "EPOCH")
            self.assertIn("$6.00 USD / Daily (EPOCH)", sent[-1]["text"])

            # Turn 3: Tap '+$1 Cap' inline button -> bumps $6 -> $7 in-place
            bot.handle_callback_query({
                "id": "cb_bump",
                "data": "kadj_b_643c67fe_1",
                "message": {"message_id": 55, "chat": {"id": MOCK_CHAT}},
            })
            self.assertEqual(patch_payloads[-1]["consumptionLimit"]["usd"], 7.0)
            self.assertIn("$7.00 USD / Daily (EPOCH)", edited[-1]["text"])

    def test_2_cold_session_shows_one_tap_key_picker_buttons(self):
        """When no prior key is in session, 'update it to have $4/day now' shows 1-tap key picker buttons."""
        bot = VeniceTelegramBot(vault=self.vault)
        sent = []
        bot.send_message = lambda cid, txt, reply_markup=None, parse_mode="Markdown": (
            sent.append({"text": txt, "kb": reply_markup}) or {"ok": True}
        )
        with patch.object(VeniceClient, "list_keys", return_value={"success": True, "keys": [dict(self.spray_key)]}):
            bot.handle_message({
                "chat": {"id": MOCK_CHAT},
                "text": "no keep the request the same, we want to update it to have $4/day now",
            })
            self.assertEqual(len(sent), 1)
            self.assertIn("Apply `$4.00` / day", sent[-1]["text"])
            first_btn = sent[-1]["kb"]["inline_keyboard"][0][0]
            self.assertIn("sprayland", first_btn["text"])
            self.assertEqual(first_btn["callback_data"], "kadj_s_643c67fe_4_E")

    def test_3_reasoning_content_never_leaks_when_disable_thinking_enabled(self):
        """Ensures raw chain-of-thought reasoning_content never leaks into chat replies."""
        client = VeniceClient(inference_key=MOCK_INF)
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = {
            "choices": [{
                "message": {
                    "content": "",
                    "reasoning_content": "We need to parse the user's request. Internal chain of thought...",
                },
                "finish_reason": "length",
            }],
            "usage": {"total_tokens": 300},
        }
        captured_payload = {}

        def fake_post(url, headers=None, json=None, timeout=30):
            captured_payload.update(json or {})
            return fake_resp

        with patch("core.venice_client.requests.post", side_effect=fake_post):
            res = client.test_inference(prompt="hello", disable_thinking=True)
            self.assertTrue(captured_payload["venice_parameters"]["disable_thinking"])
            self.assertEqual(res["content"], "")
            self.assertEqual(res["reply"], "")
            self.assertNotIn("We need to parse", res["reply"])

    def test_4_mcp_and_web_update_key_endpoints_and_admin_guard(self):
        """MCP venice_update_key_limits enforces caller scoping and Web POST /api/keys/update works."""
        mcp = VeniceMCPServer(vault=self.vault)
        # Unauthorized caller -> blocked
        anon_res = mcp.execute_tool("venice_update_key_limits", {"key_id_or_name": "sprayland", "limit_usd": 4.0})
        self.assertFalse(anon_res["success"])
        self.assertTrue(anon_res.get("requires_admin"))

        with patch.object(VeniceClient, "list_keys", return_value={"success": True, "keys": [dict(self.spray_key)]}), \
             patch.object(VeniceClient, "update_key", return_value={"success": True, "key": dict(self.spray_key)}):
            # Authorized caller -> succeeds
            ok_res = mcp.execute_tool("venice_update_key_limits", {
                "key_id_or_name": "sprayland",
                "limit_usd": 4.0,
                "limit_period": "EPOCH",
                "caller_agent": "v3n15PE_bot",
            })
            self.assertTrue(ok_res["success"])
            self.assertEqual(ok_res["key_entry"]["limit_usd"], 4.0)

            # Web POST /api/keys/update
            old_vault = DashboardRequestHandler.vault
            httpd = start_web_server(port=0, host="127.0.0.1", daemon=True, vault=self.vault)
            try:
                port = httpd.server_address[1]
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/keys/update",
                    data=json.dumps({"key_id": self.spray_key["id"], "limit_usd": 4.0, "limit_period": "EPOCH"}).encode("utf-8"),
                    method="POST",
                    headers={"Content-Type": "application/json", "X-Pairing-Code": MOCK_PAIR},
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    web_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(web_data["success"])
                self.assertEqual(web_data["key_entry"]["limit_usd"], 4.0)
            finally:
                httpd.shutdown()
                httpd.server_close()
                DashboardRequestHandler.vault = old_vault

    def test_5_nlp_list_key_names_and_agent_allocation_balance(self):
        """'List key names' and 'What's the bal poa swap token allocation?' return live data without chat AI."""
        self.vault.mint_allocation(
            label="poaswap (M Tier Main)",
            target_agent="poaswap",
            allocated_keys_count=1,
            quality_tier="m",
            budget_usd=10.0,
            limit_period="DAY",
        )
        poaswap_key = {
            "id": "99043dfe-29c7-4b3f-8939-5a167dc638eb",
            "apiKeyType": "INFERENCE",
            "description": "poaswap (M Tier Main)",
            "last6Chars": "1NQm70",
            "limitPeriod": "EPOCH",
            "consumptionLimits": {"usd": 10.0},
            "currentPeriodUsage": {"usd": "0.0387"},
            "usage": {"trailingSevenDays": {"usd": "0.1684"}},
        }
        bot = VeniceTelegramBot(vault=self.vault)
        sent = []
        bot.send_message = lambda cid, txt, reply_markup=None, parse_mode="Markdown": (
            sent.append({"text": txt, "kb": reply_markup}) or {"ok": True}
        )

        with patch.object(VeniceClient, "list_keys", return_value={"success": True, "keys": [dict(self.spray_key), poaswap_key]}), \
             patch.object(VeniceClient, "test_inference", side_effect=AssertionError("Should not fall back to chat AI")):
            # 1. 'List key names' -> live key inventory
            bot.handle_message({"chat": {"id": MOCK_CHAT}, "text": "List key names"})
            self.assertIn("Active Venice Key Names (2 Inference keys)", sent[-1]["text"])
            self.assertIn("sprayland (M Tier $3/day)", sent[-1]["text"])
            self.assertIn("poaswap (M Tier Main)", sent[-1]["text"])

            # 2. 'What's the bal poa swap token allocation?' -> live poaswap keys + allocation
            bot.handle_message({"chat": {"id": MOCK_CHAT}, "text": "What's the bal poa swap token allocation?"})
            self.assertIn("Live Keys & Allocations for `poaswap`", sent[-1]["text"])
            self.assertIn("...1NQm70", sent[-1]["text"])
            self.assertIn("Cloud DNS Allocations", sent[-1]["text"])


if __name__ == "__main__":
    unittest.main()
