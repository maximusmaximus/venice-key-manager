"""
Venice.ai API Client for Key Management, Rate Limits, and Inference.
Complies with official Venice.ai REST API specifications.
"""

from datetime import datetime, timedelta, timezone
import re
import time
import requests
from typing import Dict, Any, List, Optional, Tuple

_UNSET = object()


class VeniceClient:
    DEFAULT_BASE_URL = "https://api.venice.ai/api/v1"
    _usage_history_cache: Dict[Tuple[str, float], Tuple[float, Dict[str, Any]]] = {}
    _USAGE_CACHE_TTL_SEC = 60.0

    def __init__(self, admin_key: str = "", inference_key: str = "", base_url: str = ""):
        self.admin_key = admin_key
        self.inference_key = inference_key
        self.base_url = (base_url or self.DEFAULT_BASE_URL).rstrip("/")

    def _get_headers(self, key: Optional[str] = None, require_admin: bool = False) -> Dict[str, str]:
        selected = key
        if not selected:
            if require_admin:
                selected = self.admin_key
            else:
                selected = self.inference_key or self.admin_key

        if not selected:
            raise ValueError(f"{'Admin' if require_admin else 'Inference or Admin'} API Key is not configured")

        return {
            "Authorization": f"Bearer {selected.strip()}",
            "Content-Type": "application/json"
        }

    # --- Rate Limits & Balances ---

    def get_rate_limits(self, key: Optional[str] = None) -> Dict[str, Any]:
        """
        Retrieves API key rate limits, live USD/DIEM balances, and API tier.
        Supported by both INFERENCE and ADMIN keys.
        """
        url = f"{self.base_url}/api_keys/rate_limits"
        headers = self._get_headers(key=key, require_admin=False)
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            if resp.status_code == 200:
                data = resp.json().get("data", {})
                return {
                    "success": True,
                    "balances": data.get("balances", {}),
                    "apiTier": data.get("apiTier", {}),
                    "accessPermitted": data.get("accessPermitted", True),
                    "keyExpiration": data.get("keyExpiration"),
                    "nextEpochBegins": data.get("nextEpochBegins"),
                    "rateLimitsCount": len(data.get("rateLimits", [])),
                    "raw": data
                }
            return {
                "success": False,
                "status_code": resp.status_code,
                "error": resp.text
            }
        except Exception as e:
            return {"success": False, "error": str(e)}

    def get_billing_balance(self, admin_key: Optional[str] = None) -> Dict[str, Any]:
        """
        Retrieves the true account-wide Venice wallet balance via GET /billing/balance.
        Requires ADMIN key. Unlike /api_keys/rate_limits (which reflects an individual key's
        remaining consumption cap), /billing/balance returns the real account USD/DIEM wallet.
        """
        url = f"{self.base_url}/billing/balance"
        try:
            headers = self._get_headers(key=admin_key, require_admin=True)
        except ValueError as ve:
            return {"success": False, "error": str(ve), "requires_admin": True}

        try:
            resp = requests.get(url, headers=headers, timeout=12)
            if resp.status_code == 200:
                body = resp.json() or {}
                data = body.get("data", body) if isinstance(body.get("data"), dict) else body
                balances = data.get("balances") or {}
                return {
                    "success": True,
                    "source": "billing_balance",
                    "can_consume": bool(data.get("canConsume", True)),
                    "currency": str(data.get("consumptionCurrency") or "USD"),
                    "usd": float(balances.get("usd") or balances.get("USD") or 0.0),
                    "diem": float(balances.get("diem") or balances.get("DIEM") or 0.0),
                    "bundled_credits": float(balances.get("bundledCredits") or balances.get("BUNDLED_CREDITS") or 0.0),
                    "earned_credits": float(balances.get("earnedCredits") or 0.0),
                    "diem_epoch_allocation": float(data.get("diemEpochAllocation") or 0.0),
                    "raw": data,
                }
            return {
                "success": False,
                "status_code": resp.status_code,
                "error": resp.text,
            }
        except Exception as e:
            return {"success": False, "error": str(e)}

    def get_usage_history_24h(
        self,
        admin_key: Optional[str] = None,
        hours: float = 24.0,
        max_pages: int = 8,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """
        Retrieves account-wide API inference calls, prompt/completion tokens, latency,
        and USD spend over the trailing `hours` window via GET /billing/usage-history.
        Deduplicates multi-SKU ledger rows sharing the same `inferenceDetails.requestId`.
        """
        cache_key = (self.base_url, round(float(hours), 2))
        now_mono = time.time()
        if not force_refresh and cache_key in self._usage_history_cache:
            cached_ts, cached_val = self._usage_history_cache[cache_key]
            if now_mono - cached_ts <= self._USAGE_CACHE_TTL_SEC:
                return cached_val

        try:
            headers = self._get_headers(key=admin_key, require_admin=True)
        except ValueError as ve:
            return {"success": False, "error": str(ve), "requires_admin": True}

        start_dt = datetime.now(timezone.utc) - timedelta(hours=float(hours))
        start_iso = start_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        seen_requests: Dict[str, Dict[str, Any]] = {}
        by_key: Dict[str, Dict[str, Any]] = {}
        total_spend_usd = 0.0
        cursor: Optional[str] = None
        pages_fetched = 0

        try:
            while pages_fetched < max_pages:
                params: Dict[str, Any] = {
                    "pageSize": 1000,
                    "startTimestamp": start_iso,
                }
                if cursor:
                    params["cursor"] = cursor

                resp = requests.get(
                    f"{self.base_url}/billing/usage-history",
                    headers=headers,
                    params=params,
                    timeout=12,
                )
                if resp.status_code != 200:
                    if pages_fetched == 0:
                        return {
                            "success": False,
                            "status_code": resp.status_code,
                            "error": resp.text,
                        }
                    break

                payload = resp.json() or {}
                rows = payload.get("data") or []
                pages_fetched += 1

                for idx, row in enumerate(rows):
                    key_id = str(row.get("apiKeyId") or "account")
                    amt = float(row.get("amount") or 0.0)
                    currency = str(row.get("currency") or "USD").upper()
                    inf = row.get("inferenceDetails")
                    sku = str(row.get("sku") or "")

                    kb = by_key.setdefault(key_id, {
                        "requests": 0,
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "tokens": 0,
                        "spend_usd": 0.0,
                        "_latencies": [],
                        "_models": set(),
                    })

                    # Negative amount represents inference consumption charge
                    if amt < 0 and currency == "USD":
                        spend_inc = abs(amt)
                        total_spend_usd += spend_inc
                        kb["spend_usd"] += spend_inc

                    if sku:
                        model_slug = sku.split("-api-")[0] if "-api-" in sku else sku
                        if model_slug and "credit" not in model_slug:
                            kb["_models"].add(model_slug)

                    if isinstance(inf, dict):
                        req_id = str(inf.get("requestId") or f"{key_id}:{row.get('timestamp')}:{idx}")
                        if req_id not in seen_requests:
                            p_tok = int(inf.get("promptTokens") or 0)
                            c_tok = int(inf.get("completionTokens") or 0)
                            lat_ms = int(inf.get("inferenceExecutionTime") or 0)
                            seen_requests[req_id] = {
                                "key_id": key_id,
                                "prompt_tokens": p_tok,
                                "completion_tokens": c_tok,
                                "latency_ms": lat_ms,
                            }
                            kb["requests"] += 1
                            kb["prompt_tokens"] += p_tok
                            kb["completion_tokens"] += c_tok
                            kb["tokens"] += (p_tok + c_tok)
                            if lat_ms > 0:
                                kb["_latencies"].append(lat_ms)

                cursor = payload.get("nextCursor")
                if not cursor or not rows:
                    cursor = None
                    break

            total_prompt = sum(r["prompt_tokens"] for r in seen_requests.values())
            total_comp = sum(r["completion_tokens"] for r in seen_requests.values())
            all_lats = [r["latency_ms"] for r in seen_requests.values() if r["latency_ms"] > 0]
            clean_by_key: Dict[str, Dict[str, Any]] = {}
            for kid, kb in by_key.items():
                lats = kb.pop("_latencies", [])
                models = sorted(kb.pop("_models", set()))
                kb["spend_usd"] = round(kb["spend_usd"], 4)
                kb["avg_latency_ms"] = int(round(sum(lats) / len(lats))) if lats else 0
                kb["models"] = models[:5]
                clean_by_key[kid] = kb

            result = {
                "success": True,
                "hours": float(hours),
                "total_requests": len(seen_requests),
                "prompt_tokens": total_prompt,
                "completion_tokens": total_comp,
                "total_tokens": total_prompt + total_comp,
                "spend_usd": round(total_spend_usd, 4),
                "avg_latency_ms": int(round(sum(all_lats) / len(all_lats))) if all_lats else 0,
                "pages_fetched": pages_fetched,
                "truncated": bool(cursor),
                "by_key": clean_by_key,
            }
            self._usage_history_cache[cache_key] = (now_mono, result)
            return result
        except Exception as e:
            return {"success": False, "error": str(e)}

    def check_balance_status(
        self,
        key: Optional[str] = None,
        admin_key: Optional[str] = None,
        low_threshold_usd: float = 1.0,
        out_threshold_usd: float = 0.05
    ) -> Dict[str, Any]:
        """
        Evaluates current Venice.ai inference balance health.
        Prefers GET /billing/balance (true account wallet USD/DIEM) when an admin key is
        available and no single inference `key` override was supplied, while also capturing
        per-key remaining cap (`bot_key_remaining_usd`) from /api_keys/rate_limits.
        """
        effective_admin = admin_key or (self.admin_key if not key else "")
        wallet_res: Optional[Dict[str, Any]] = None
        if effective_admin:
            wallet_res = self.get_billing_balance(admin_key=effective_admin)
            if not wallet_res.get("success"):
                wallet_res = None

        limits_res = self.get_rate_limits(key=key)
        if not limits_res.get("success") and not wallet_res:
            status_code = limits_res.get("status_code", 0)
            err = limits_res.get("error", "Failed to retrieve rate limits")
            if status_code == 402 or "insufficient" in str(err).lower():
                return {
                    "success": True,
                    "status": "OUT",
                    "balance_source": "key_rate_limits",
                    "is_low": False,
                    "is_out": True,
                    "usd": 0.0,
                    "diem": 0.0,
                    "bundled_credits": 0.0,
                    "earned_credits": 0.0,
                    "bot_key_remaining_usd": 0.0,
                    "api_tier": "unknown",
                    "badge": "🔴 OUT OF CREDITS",
                    "warning": "Venice AI credits depleted. Inference will fail with 402 Insufficient Balance.",
                    "message": "Venice AI credits depleted. Visit https://venice.ai/settings/api to recharge.",
                    "recharge_url": "https://venice.ai/settings/api"
                }
            return {
                "success": False,
                "status": "UNKNOWN",
                "balance_source": "unknown",
                "is_low": False,
                "is_out": False,
                "usd": 0.0,
                "diem": 0.0,
                "bundled_credits": 0.0,
                "earned_credits": 0.0,
                "bot_key_remaining_usd": None,
                "api_tier": "unknown",
                "badge": "⚪ UNKNOWN",
                "warning": None,
                "error": err,
                "recharge_url": "https://venice.ai/settings/api"
            }

        rl_balances = limits_res.get("balances", {}) if limits_res.get("success") else {}
        api_tier = (limits_res.get("apiTier", {}) or {}).get("id", "paid") if limits_res.get("success") else "paid"
        rl_usd = float(rl_balances.get("USD", 0.0) or 0.0) if limits_res.get("success") else None

        if wallet_res:
            balance_source = "billing_wallet"
            usd = float(wallet_res.get("usd", 0.0) or 0.0)
            diem = float(wallet_res.get("diem", 0.0) or 0.0)
            bundled = float(wallet_res.get("bundled_credits", 0.0) or 0.0)
            earned = float(wallet_res.get("earned_credits", 0.0) or 0.0)
            can_consume = bool(wallet_res.get("can_consume", True))
            bot_key_remaining_usd = round(rl_usd, 4) if rl_usd is not None else None
        else:
            balance_source = "key_rate_limits"
            usd = float(rl_balances.get("USD", 0.0) or 0.0)
            diem = float(rl_balances.get("DIEM", 0.0) or 0.0)
            bundled = float(rl_balances.get("BUNDLED_CREDITS", 0.0) or 0.0)
            earned = 0.0
            can_consume = bool(limits_res.get("accessPermitted", True))
            bot_key_remaining_usd = None

        total_spendable_Pool = usd + diem + bundled + earned

        # Evaluate thresholds against true spendable account balance
        if (not can_consume and total_spendable_Pool <= out_threshold_usd) or (
            usd <= out_threshold_usd and diem <= 0.0 and bundled <= 0.0 and earned <= 0.0
        ):
            status = "OUT"
            is_low = False
            is_out = True
            badge = "🔴 OUT OF CREDITS"
            warning = f"Venice AI credits depleted (${usd:.4f} USD). Inference will fail with 402 Insufficient Balance."
            msg = f"Inference credits depleted (${usd:.4f} USD). Visit https://venice.ai/settings/api to add credits."
        elif usd < low_threshold_usd and diem <= 0.0 and bundled <= 0.0 and earned <= 0.0:
            status = "LOW"
            is_low = True
            is_out = False
            badge = "🟡 LOW CREDITS"
            warning = f"Venice AI credits running low (${usd:.4f} USD remaining, threshold < ${low_threshold_usd:.2f})."
            msg = f"Inference credits running low (${usd:.4f} USD remaining). Top-up recommended."
        else:
            status = "HEALTHY"
            is_low = False
            is_out = False
            badge = "🟢 HEALTHY"
            warning = None
            msg = f"Inference balance operational (${usd:.4f} USD, {diem:.2f} DIEM)."

        return {
            "success": True,
            "status": status,
            "balance_source": balance_source,
            "is_low": is_low,
            "is_out": is_out,
            "usd": usd,
            "diem": diem,
            "bundled_credits": bundled,
            "earned_credits": earned,
            "bot_key_remaining_usd": bot_key_remaining_usd,
            "next_epoch_begins": limits_res.get("nextEpochBegins") if limits_res.get("success") else None,
            "api_tier": api_tier,
            "badge": badge,
            "warning": warning,
            "message": msg,
            "recharge_url": "https://venice.ai/settings/api"
        }

    # --- API Key Management (ADMIN Key Required) ---

    def list_keys(self, admin_key: Optional[str] = None) -> Dict[str, Any]:
        """
        Lists all active API keys associated with the account.
        Requires ADMIN key.
        """
        url = f"{self.base_url}/api_keys"
        try:
            headers = self._get_headers(key=admin_key, require_admin=True)
        except ValueError as ve:
            return {"success": False, "error": str(ve), "requires_admin": True}

        try:
            resp = requests.get(url, headers=headers, timeout=15)
            if resp.status_code == 200:
                data = resp.json().get("data", [])
                return {"success": True, "keys": data, "count": len(data)}
            elif resp.status_code == 401:
                return {
                    "success": False,
                    "status_code": 401,
                    "error": "Admin API key required. Current key is unauthorized for key management.",
                    "requires_admin": True
                }
            return {"success": False, "status_code": resp.status_code, "error": resp.text}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def create_key(
        self,
        description: str,
        key_type: str = "INFERENCE",
        limit_usd: Optional[float] = None,
        limit_period: str = "MONTH",
        model_privacy: str = "ALL",
        expires_at: Optional[str] = None,
        admin_key: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Creates a new API key (INFERENCE or ADMIN).
        Requires ADMIN key.
        """
        url = f"{self.base_url}/api_keys"
        try:
            headers = self._get_headers(key=admin_key, require_admin=True)
        except ValueError as ve:
            return {"success": False, "error": str(ve), "requires_admin": True}

        payload: Dict[str, Any] = {
            "apiKeyType": key_type.upper(),
            "description": description,
            "limitPeriod": limit_period,
            "modelPrivacy": model_privacy
        }

        if limit_usd is not None and limit_usd > 0:
            payload["consumptionLimit"] = {"usd": float(limit_usd)}

        if expires_at:
            payload["expiresAt"] = expires_at

        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=20)
            if resp.status_code in (200, 201):
                data = resp.json()
                key_obj = data.get("data", data)
                return {"success": True, "key": key_obj}
            return {"success": False, "status_code": resp.status_code, "error": resp.text}
        except Exception as e:
            return {"success": False, "error": str(e)}

    @staticmethod
    def normalize_limit_period(period: Optional[str]) -> str:
        """Maps friendly period aliases (DAY, DAILY, EPOCH, MONTH) to Venice API values."""
        p = str(period or "MONTH").strip().upper()
        if p in ("DAY", "DAILY", "EPOCH", "24H", "D"):
            return "EPOCH"
        if p in ("MONTH", "MONTHLY", "MO", "M", "30D"):
            return "MONTH"
        return p

    def update_key(
        self,
        key_id: str,
        limit_usd: Optional[float] = None,
        limit_period: Optional[str] = None,
        description: Optional[str] = None,
        expires_at: Any = _UNSET,
        model_privacy: Optional[str] = None,
        admin_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Updates an existing Venice API key in-place via PATCH /api_keys without rotating
        or invalidating the deployed secret key string. Requires ADMIN key.
        """
        if not key_id or not str(key_id).strip():
            return {"success": False, "error": "Missing key_id for update"}

        url = f"{self.base_url}/api_keys"
        try:
            headers = self._get_headers(key=admin_key, require_admin=True)
        except ValueError as ve:
            return {"success": False, "error": str(ve), "requires_admin": True}

        payload: Dict[str, Any] = {"id": str(key_id).strip()}
        if limit_usd is not None:
            payload["consumptionLimit"] = {
                "usd": float(limit_usd) if float(limit_usd) > 0 else None
            }
        if limit_period:
            payload["limitPeriod"] = self.normalize_limit_period(limit_period)
        if description is not None and str(description).strip():
            payload["description"] = str(description).strip()
        if expires_at is not _UNSET:
            payload["expiresAt"] = expires_at
        if model_privacy:
            payload["modelPrivacy"] = str(model_privacy).upper()

        try:
            resp = requests.patch(url, headers=headers, json=payload, timeout=20)
            if resp.status_code in (200, 201):
                body = resp.json() if resp.text else {}
                key_obj = body.get("data", body) if isinstance(body, dict) else {"id": key_id}
                return {"success": True, "key": key_obj, "updated_fields": payload}
            if resp.status_code == 401:
                return {
                    "success": False,
                    "status_code": 401,
                    "error": "Admin API key required to update key limits.",
                    "requires_admin": True,
                }
            return {"success": False, "status_code": resp.status_code, "error": resp.text}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def get_key(self, key_id: str, admin_key: Optional[str] = None) -> Dict[str, Any]:
        """Retrieves details of a specific API key by ID."""
        url = f"{self.base_url}/api_keys/{key_id}"
        try:
            headers = self._get_headers(key=admin_key, require_admin=True)
            resp = requests.get(url, headers=headers, timeout=15)
            if resp.status_code == 200:
                return {"success": True, "key": resp.json().get("data", resp.json())}
            return {"success": False, "status_code": resp.status_code, "error": resp.text}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def delete_key(self, key_id: str, admin_key: Optional[str] = None) -> Dict[str, Any]:
        """Deletes/Revokes an API key by ID."""
        try:
            headers = self._get_headers(key=admin_key, require_admin=True)
            # Venice API expects DELETE /api_keys?id={key_id}
            url_query = f"{self.base_url}/api_keys?id={key_id}"
            resp = requests.delete(url_query, headers=headers, json={"id": key_id}, timeout=15)
            if resp.status_code in (200, 204):
                return {"success": True, "key_id": key_id, "message": "Key revoked successfully"}
            
            # Fallback to path parameter /api_keys/{key_id}
            url_path = f"{self.base_url}/api_keys/{key_id}"
            resp_path = requests.delete(url_path, headers=headers, timeout=15)
            if resp_path.status_code in (200, 204):
                return {"success": True, "key_id": key_id, "message": "Key revoked successfully"}

            return {"success": False, "status_code": resp.status_code, "error": resp.text}
        except Exception as e:
            return {"success": False, "error": str(e)}

    # --- Models & Light Inference ---

    def list_models(self, key: Optional[str] = None) -> Dict[str, Any]:
        """Retrieves all available Venice models."""
        url = f"{self.base_url}/models"
        headers = self._get_headers(key=key, require_admin=False)
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            if resp.status_code == 200:
                models = resp.json().get("data", [])
                model_ids = [m.get("id") for m in models if "id" in m]
                return {"success": True, "models": models, "model_ids": model_ids}
            return {"success": False, "status_code": resp.status_code, "error": resp.text}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def test_inference(
        self,
        prompt: str = "",
        model: str = "deepseek-v4-flash",
        max_tokens: int = 120,
        temperature: float = 0.7,
        key: Optional[str] = None,
        disable_thinking: bool = False,
        messages: Optional[List[Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """
        Executes a light inference request to verify key functionality,
        latency, and token consumption. When `disable_thinking=True`, disables
        chain-of-thought reasoning tokens so internal reasoning never leaks into chat.
        """
        url = f"{self.base_url}/chat/completions"
        headers = self._get_headers(key=key, require_admin=False)

        chat_messages = messages if messages else [{"role": "user", "content": prompt}]
        payload: Dict[str, Any] = {
            "model": model,
            "messages": chat_messages,
            "max_tokens": max_tokens,
            "temperature": temperature
        }
        if disable_thinking:
            payload["venice_parameters"] = {
                "disable_thinking": True,
                "strip_thinking_response": True,
            }

        start_time = time.time()
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=30)
            latency_ms = int((time.time() - start_time) * 1000)

            if resp.status_code == 200:
                data = resp.json()
                choice = data.get("choices", [{}])[0]
                message = choice.get("message", {})
                content = message.get("content") or ""
                reasoning = message.get("reasoning_content") or ""
                if disable_thinking and content:
                    content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
                usage = data.get("usage", {})
                cost = data.get("cost", {})
                # Never fall back to internal chain-of-thought reasoning when disable_thinking=True
                reply_text = content if disable_thinking else (content or reasoning)

                return {
                    "success": True,
                    "model": model,
                    "latency_ms": latency_ms,
                    "content": content,
                    "reasoning": reasoning,
                    "reply": reply_text,
                    "usage": usage,
                    "cost": cost,
                    "finish_reason": choice.get("finish_reason")
                }
            elif resp.status_code == 402 or "insufficient" in (resp.text or "").lower():
                return {
                    "success": False,
                    "latency_ms": latency_ms,
                    "status_code": 402,
                    "out_of_credits": True,
                    "error": "Insufficient USD or Diem balance to complete inference request. Visit https://venice.ai/settings/api to add credits.",
                    "recharge_url": "https://venice.ai/settings/api"
                }
            return {
                "success": False,
                "latency_ms": latency_ms,
                "status_code": resp.status_code,
                "error": resp.text
            }
        except Exception as e:
            latency_ms = int((time.time() - start_time) * 1000)
            return {"success": False, "latency_ms": latency_ms, "error": str(e)}

    def test_key(self, candidate_key: str) -> Dict[str, Any]:
        """
        Validates a candidate Venice API key by querying rate limits / live balances
        and running a tiny token inference test.
        Returns status, live balances, quality tier, and latency without saving the key.
        """
        if not candidate_key or not candidate_key.strip():
            return {"success": False, "valid": False, "error": "Empty API key provided"}

        cleaned_key = candidate_key.strip()
        masked = cleaned_key[:8] + "..." + cleaned_key[-4:] if len(cleaned_key) > 12 else "venice-***"

        # 1. Check rate limits & balances
        limits_res = self.get_rate_limits(key=cleaned_key)
        if not limits_res.get("success"):
            err = limits_res.get("error", "Key validation failed")
            return {
                "success": False,
                "valid": False,
                "masked_key": masked,
                "error": err
            }

        balances = limits_res.get("balances", {})
        tier = limits_res.get("apiTier", {}).get("id", "paid")
        status_res = self.check_balance_status(key=cleaned_key)

        # 2. Run small ping inference test (15 tokens)
        infer_res = self.test_inference(
            prompt="respond with 'OK'",
            model="deepseek-v4-flash",
            max_tokens=15,
            key=cleaned_key
        )
        latency = infer_res.get("latency_ms", 0)

        return {
            "success": True,
            "valid": True,
            "masked_key": masked,
            "balances": balances,
            "tier": tier,
            "balance_status": status_res.get("status", "HEALTHY"),
            "badge": status_res.get("badge", "🟢 HEALTHY"),
            "warning": status_res.get("warning"),
            "latency_ms": latency,
            "inference_test": infer_res.get("content") or infer_res.get("reply", "OK"),
            "out_of_credits": infer_res.get("out_of_credits", False),
            "recharge_url": "https://venice.ai/settings/api"
        }

