"""TikTok Shop Open API (version 202309), for your own shop through your own Partner Center app.

You create the app in TikTok Shop Partner Center (partner.tiktokshop.com), paste its App key, App secret and Service
ID into Flip, then authorise it on your shop. Flip keeps the access token fresh with the refresh token.

Every call is signed (HMAC-SHA256 with the App secret) as TikTok's docs describe:
  sign = hex(HMAC(secret, secret + path + sorted(key+value, without sign/access_token) + body + secret))
"""
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import requests

API = "https://open-api.tiktokglobalshop.com"
AUTH = "https://auth.tiktok-shops.com"
AUTHORIZE = "https://services.tiktokshop.com/open/authorize"      # UK, EU and the rest of the world (not the US)
TIMEOUT = 30


class TikTokError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def sign(secret: str, path: str, params: dict, body: str = "") -> str:
    keys = sorted(k for k in params if k not in ("sign", "access_token"))
    base = path + "".join(f"{k}{params[k]}" for k in keys) + (body or "")
    wrapped = secret + base + secret
    return hmac.new(secret.encode(), wrapped.encode(), hashlib.sha256).hexdigest()


def authorize_url(service_id: str, state: str) -> str:
    return f"{AUTHORIZE}?{urlencode({'service_id': service_id, 'state': state})}"


def num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


class TikTokClient:
    def __init__(self, app_key, app_secret, access_token=None, shop_cipher=None, keep_raw=None):
        self.app_key, self.app_secret = (app_key or "").strip(), (app_secret or "").strip()
        self.access_token, self.shop_cipher = access_token, shop_cipher
        self.keep_raw = keep_raw

    # ------------------------------------------------------------------ tokens
    def _token(self, path, params):
        try:
            r = requests.get(AUTH + path, params={"app_key": self.app_key, "app_secret": self.app_secret, **params},
                             timeout=TIMEOUT)
            d = r.json()
        except (requests.RequestException, ValueError) as e:
            raise TikTokError(f"Couldn't reach TikTok Shop: {e}") from e
        if d.get("code") != 0:
            raise TikTokError(f"TikTok Shop sign-in failed: {d.get('message') or d}", d.get("code"))
        return d.get("data") or {}

    def exchange_code(self, code: str) -> dict:
        return self._token("/api/v2/token/get", {"auth_code": code, "grant_type": "authorized_code"})

    def refresh(self, refresh_token: str) -> dict:
        return self._token("/api/v2/token/refresh", {"refresh_token": refresh_token, "grant_type": "refresh_token"})

    # ------------------------------------------------------------------ calls
    def call(self, method, path, query=None, body=None, with_shop=True):
        params = {"app_key": self.app_key, "timestamp": str(int(time.time())), **(query or {})}
        if with_shop and self.shop_cipher:
            params["shop_cipher"] = self.shop_cipher
        params = {k: str(v) for k, v in params.items() if v is not None}
        payload = json.dumps(body, separators=(",", ":")) if body is not None else ""
        params["sign"] = sign(self.app_secret, path, params, payload)
        headers = {"Content-Type": "application/json", "x-tts-access-token": self.access_token or ""}
        try:
            r = requests.request(method, API + path, params=params, data=payload or None, headers=headers,
                                 timeout=TIMEOUT)
            d = r.json()
        except (requests.RequestException, ValueError) as e:
            raise TikTokError(f"Couldn't reach TikTok Shop: {e}") from e
        if self.keep_raw:
            try:
                self.keep_raw(path, d)
            except Exception:  # noqa: BLE001
                pass
        if d.get("code") != 0:
            msg = d.get("message") or "unknown error"
            if d.get("code") in (105001, 105002, 36004004):
                msg = "TikTok Shop's sign-in has expired. Connect TikTok Shop again in Settings → Other shops."
            raise TikTokError(f"TikTok Shop said: {msg}", d.get("code"))
        return d.get("data") or {}

    def shops(self) -> list[dict]:
        return self.call("GET", "/authorization/202309/shops", with_shop=False).get("shops") or []

    def products(self):
        token = None
        for _ in range(100):
            q = {"page_size": 100}
            if token:
                q["page_token"] = token
            d = self.call("POST", "/product/202309/products/search", q, {"status": "ACTIVATE"})
            for p in d.get("products") or []:
                yield p
            token = d.get("next_page_token")
            if not token:
                return

    def set_inventory(self, product_id, sku_id, warehouse_id, quantity) -> None:
        inv = {"quantity": max(int(quantity), 0)}
        if warehouse_id:
            inv["warehouse_id"] = str(warehouse_id)
        self.call("POST", f"/product/202309/products/{product_id}/inventory/update",
                  body={"skus": [{"id": str(sku_id), "inventory": [inv]}]})

    def iter_orders(self, since_unix: int):
        token = None
        for _ in range(100):
            q = {"page_size": 50, "sort_field": "create_time", "sort_order": "DESC"}
            if token:
                q["page_token"] = token
            d = self.call("POST", "/order/202309/orders/search", q, {"update_time_ge": int(since_unix)})
            for o in d.get("orders") or []:
                yield o
            token = d.get("next_page_token")
            if not token:
                return

    def order_fees(self, order_id) -> float | None:
        """TikTok's fees for one order from its statement (None if not settled yet or not readable)."""
        try:
            d = self.call("GET", f"/finance/202309/orders/{order_id}/statement_transactions")
        except TikTokError:
            return None
        rows = d.get("statement_transactions") or []
        if not rows:
            return None
        revenue = sum(num(r.get("revenue_amount")) for r in rows)
        settled = sum(num(r.get("settlement_amount")) for r in rows)
        if not revenue and not settled:
            return None
        return round(max(revenue - settled, 0.0), 2)


def raw_keeper(settings):
    def keep(path, data):
        kind = path.split("/")[1] + ("-" + path.rstrip("/").split("/")[-1] if path.count("/") > 2 else "")
        cur = json.loads(settings.get("tiktok_last_raw") or "{}")
        if kind in cur:
            return
        cur[kind] = json.dumps(data)[:4000]
        settings.set("tiktok_last_raw", json.dumps(cur))
    return keep
