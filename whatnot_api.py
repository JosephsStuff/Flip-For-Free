"""Whatnot Seller API (REST v2), with your own personal access token.

Docs: https://developers.whatnot.com. Whatnot calls this API beta, so every field is read defensively and the first
replies are kept (Settings key `whatnot_last_raw`) to make fixing changes quick.

Used here:
  GET  /products, /products/{id}/variants      your products and their variants (price, available quantity)
  POST /inventory/set                          set a variant's available quantity (up to 10 per request)
  GET  /orders, /orders/{id}/items             orders, newest first, cursor pages
  GET  /shows?status=...                       scheduled / live shows
  GET  /merchandising/products/{id}/shows      the shows a product is lined up for
"""
import json
import time
import uuid

import requests

BASE = "https://api.whatnot.com/seller-api/rest/v2"
TIMEOUT = 30


class WhatnotError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _reason(r) -> str:
    """Whatnot's own error message, if it sent one."""
    try:
        d = r.json()
    except ValueError:
        return (r.text or "")[:160]
    if isinstance(d, dict):
        for k in ("message", "error_description", "error", "detail"):
            v = d.get(k)
            if isinstance(v, str) and v:
                return v[:160]
            if isinstance(v, dict) and v.get("message"):
                return str(v["message"])[:160]
        errs = d.get("errors")
        if isinstance(errs, list) and errs and isinstance(errs[0], dict):
            return str(errs[0].get("message") or errs[0])[:160]
    return ""


def amount(m) -> tuple[float, str | None]:
    """{'amount': '12.50', 'currency': 'GBP'} -> (12.5, 'GBP')."""
    if not isinstance(m, dict):
        return 0.0, None
    try:
        return float(m.get("amount") or 0), m.get("currency")
    except (TypeError, ValueError):
        return 0.0, m.get("currency")


def clean_token(token) -> str:
    """Tidy a pasted token: spaces, line breaks, quotes, and a leading 'Bearer '."""
    t = "".join((token or "").split()).strip("'\"")
    if t.lower().startswith("bearer"):
        t = t[6:]
    return t


class WhatnotClient:
    def __init__(self, token: str, keep_raw=None):
        self.token = clean_token(token)
        self.keep_raw = keep_raw          # callable(path, data) to keep a sample reply

    def _req(self, method, path, params=None, body=None, _retry=2):
        try:
            r = requests.request(method, BASE + path, params=params, json=body, timeout=TIMEOUT,
                                 headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"})
        except requests.RequestException as e:
            raise WhatnotError(f"Couldn't reach Whatnot: {e}") from e
        if r.status_code == 429 and _retry:
            time.sleep(min(float(r.headers.get("Retry-After") or 1), 10))
            return self._req(method, path, params, body, _retry - 1)
        why = _reason(r)
        if r.status_code == 401:
            hint = ""
            if not self.token.startswith("wn_"):
                hint = " It doesn't look like a Whatnot token (they start with wn_pat_tk_): copy the whole token again."
            raise WhatnotError(f"Whatnot didn't accept the token{f' ({why})' if why else ''}.{hint} Check it hasn't "
                               "expired or been revoked, or make a new one in Whatnot's developer dashboard and "
                               "connect again.", 401)
        if r.status_code == 403:
            raise WhatnotError(f"The Whatnot token doesn't have permission for this{f' ({why})' if why else ''}. "
                               "Make a token with read and write inventory and read orders.", 403)
        if r.status_code >= 400 and r.status_code != 207:
            raise WhatnotError(f"Whatnot said {r.status_code}: {r.text[:300]}", r.status_code)
        try:
            data = r.json() if r.content else {}
        except ValueError:
            raise WhatnotError("Whatnot sent a reply Flip couldn't read.", r.status_code) from None
        if self.keep_raw:
            try:
                self.keep_raw(path, data)
            except Exception:  # noqa: BLE001 - keeping samples must never break a call
                pass
        return data

    def _pages(self, path, params=None, max_pages=200):
        params = dict(params or {}, limit=50)
        for _ in range(max_pages):
            d = self._req("GET", path, params)
            for x in d.get("data") or []:
                yield x
            cur = d.get("next_cursor")
            if not cur or not d.get("data"):
                return
            params["cursor"] = cur

    # ------------------------------------------------------------------ products
    def check(self) -> dict:
        d = self._req("GET", "/products", {"limit": 1})
        return {"products": len(d.get("data") or [])}

    def products(self):
        return self._pages("/products")

    def variants(self, product_id):
        return list(self._pages(f"/products/{product_id}/variants"))

    def set_quantities(self, pairs: list[tuple[str, int]]) -> dict:
        """[(variant_id, quantity)] -> {variant_id: result dict}. Sent 10 at a time."""
        out = {}
        for i in range(0, len(pairs), 10):
            chunk = pairs[i:i + 10]
            d = self._req("POST", "/inventory/set", body={"items": [
                {"variant_id": str(v), "quantity": max(int(q), 0), "idempotency_key": str(uuid.uuid4())}
                for v, q in chunk]})
            for r in d.get("results") or []:
                out[str(r.get("variant_id"))] = r
        return out

    # ------------------------------------------------------------------ orders
    def iter_orders(self, since_iso: str):
        """Orders created since `since_iso`, newest first (stops at the first older one)."""
        for o in self._pages("/orders", {"reverse": "true"}):
            if (o.get("created_at") or "") < since_iso and (o.get("updated_at") or "") < since_iso:
                return
            yield o

    def order_items(self, order_id):
        return list(self._pages(f"/orders/{order_id}/items"))

    # ------------------------------------------------------------------ shows
    def shows(self, status: str):
        return list(self._pages("/shows", {"status": status}, max_pages=5))

    def product_shows(self, product_id):
        return list(self._pages(f"/merchandising/products/{product_id}/shows", max_pages=3))


def raw_keeper(settings):
    """Keep the first reply of each kind (products, variants, orders, items, shows) for troubleshooting."""
    def keep(path, data):
        kind = path.strip("/").split("/")[0] + ("-items" if path.endswith("/items") else "") + \
            ("-variants" if path.endswith("/variants") else "")
        cur = json.loads(settings.get("whatnot_last_raw") or "{}")
        if kind in cur:
            return
        cur[kind] = json.dumps(data)[:4000]
        settings.set("whatnot_last_raw", json.dumps(cur))
    return keep
