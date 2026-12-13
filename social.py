"""Whatnot and TikTok Shop: connect, link their listings to your inventory, bring orders in as sales, keep stock in step.

Whatnot: paste a personal access token (whatnot.com/dashboard/developer). Orders don't include Whatnot's fees, so
they're worked out from Whatnot's published UK rates (commission, payment processing, per-order fee, VAT on fees),
which you can change in Settings → Other shops → Whatnot.

TikTok Shop: your own Partner Center app (App key, App secret, Service ID), authorised on your shop. Fees come from
each order's statement once TikTok settles it; until then they're estimated from the rate in settings.

Both shops send instant order alerts only to public web addresses, and Flip stays private, so Flip checks for new
orders every few minutes instead (every minute while a Whatnot show is live).
"""
import difflib
import json
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

from flask import flash, redirect, render_template, request, session, url_for

import fx
from common import login_required, parse_float
from db import Settings, add_event, connect, now_iso, write_lock
from tiktok_api import TikTokClient, TikTokError, authorize_url, num
from whatnot_api import WhatnotClient, WhatnotError, amount
from whatnot_api import raw_keeper as wn_keeper
from tiktok_api import raw_keeper as tt_keeper

WN_DEFAULTS = {"whatnot_commission_pct": 8.0, "whatnot_processing_pct": 2.42, "whatnot_fixed_fee": 0.25,
               "whatnot_vat_pct": 20.0}
TT_DEFAULT_FEE = 9.0
SHOW_SOON_HOURS = 24


def _demo() -> bool:
    from common import demo_active
    return demo_active()


# --------------------------------------------------------------------------- #
# Connections
# --------------------------------------------------------------------------- #
def whatnot_client() -> WhatnotClient | None:
    s = Settings()
    tok = s.get("whatnot_token")
    return WhatnotClient(tok, keep_raw=wn_keeper(s)) if tok else None


def tiktok_client(refresh_ok: bool = True) -> TikTokClient | None:
    s = Settings()
    v = s.get_many(["tiktok_app_key", "tiktok_app_secret", "tiktok_access_token", "tiktok_access_expires",
                    "tiktok_refresh_token", "tiktok_shop_cipher"])
    if not (v.get("tiktok_app_key") and v.get("tiktok_app_secret") and v.get("tiktok_access_token")):
        return None
    c = TikTokClient(v["tiktok_app_key"], v["tiktok_app_secret"], v["tiktok_access_token"],
                     v.get("tiktok_shop_cipher"), keep_raw=tt_keeper(s))
    exp = int(num(v.get("tiktok_access_expires")))
    if refresh_ok and v.get("tiktok_refresh_token") and exp and exp - time.time() < 86400:
        tok = c.refresh(v["tiktok_refresh_token"])
        _save_tiktok_tokens(tok)
        c.access_token = tok.get("access_token")
    return c


def _save_tiktok_tokens(tok: dict) -> None:
    Settings().set_many({"tiktok_access_token": tok.get("access_token"),
                         "tiktok_access_expires": str(tok.get("access_token_expire_in") or ""),
                         "tiktok_refresh_token": tok.get("refresh_token"),
                         "tiktok_refresh_expires": str(tok.get("refresh_token_expire_in") or ""),
                         "tiktok_seller": tok.get("seller_name")})


def status() -> dict:
    s = Settings().get_many(["whatnot_token", "whatnot_last_sync", "whatnot_live", "tiktok_app_key",
                             "tiktok_app_secret", "tiktok_service_id", "tiktok_access_token", "tiktok_shop_name",
                             "tiktok_seller", "tiktok_last_sync", *WN_DEFAULTS, "tiktok_fee_pct",
                             "whatnot_last_raw", "tiktok_last_raw"])
    return {
        "whatnot": bool(s.get("whatnot_token")), "whatnot_last": s.get("whatnot_last_sync"),
        "whatnot_live": s.get("whatnot_live") == "1",
        "tiktok_app": bool(s.get("tiktok_app_key") and s.get("tiktok_app_secret") and s.get("tiktok_service_id")),
        "tiktok": bool(s.get("tiktok_access_token")), "tiktok_shop": s.get("tiktok_shop_name") or s.get("tiktok_seller"),
        "tiktok_app_key": s.get("tiktok_app_key") or "", "tiktok_service_id": s.get("tiktok_service_id") or "",
        "tiktok_last": s.get("tiktok_last_sync"),
        "fees": {k: s.get(k) if s.get(k) not in (None, "") else v for k, v in WN_DEFAULTS.items()},
        "tiktok_fee_pct": s.get("tiktok_fee_pct") or TT_DEFAULT_FEE,
        "whatnot_raw": json.loads(s.get("whatnot_last_raw") or "{}"),
        "tiktok_raw": json.loads(s.get("tiktok_last_raw") or "{}"),
    }


# --------------------------------------------------------------------------- #
# Fees
# --------------------------------------------------------------------------- #
def whatnot_fee(price: float, shipping: float, tax: float, first_line: bool) -> float:
    s = Settings()
    f = {k: parse_float(s.get(k)) if s.get(k) not in (None, "") else v for k, v in WN_DEFAULTS.items()}
    fee = price * f["whatnot_commission_pct"] / 100
    fee += (price + shipping + tax) * f["whatnot_processing_pct"] / 100
    if first_line:
        fee += f["whatnot_fixed_fee"]
    return round(fee * (1 + f["whatnot_vat_pct"] / 100), 2)


def _link(conn, channel, external_id):
    r = conn.execute("SELECT item_id FROM channel_listings WHERE channel=? AND external_id=?",
                     (channel, str(external_id))).fetchone()
    return r["item_id"] if r else None


# --------------------------------------------------------------------------- #
# Orders -> sales
# --------------------------------------------------------------------------- #
WN_CANCELLED = {"cancelled", "canceled", "failed"}


def import_whatnot(conn, client, since_iso: str) -> int:
    import stores
    new = 0
    for o in client.iter_orders(since_iso):
        oid = str(o.get("id"))
        status = (o.get("status") or "").lower().replace(" ", "_")
        status = "cancelled" if status in WN_CANCELLED else status
        if conn.execute("SELECT 1 FROM sales WHERE order_id=?", (f"WN-{oid}",)).fetchone():
            with write_lock():
                conn.execute("UPDATE sales SET status=?, updated_at=? WHERE order_id=?", (status, now_iso(), f"WN-{oid}"))
                conn.commit()
            continue
        if status in ("pending",):
            continue                                  # not paid yet
        am = o.get("amounts") or {}
        shipping, scur = amount(am.get("shipping"))
        tax, _ = amount(am.get("tax"))
        items = client.order_items(oid)
        total_items = sum(amount(it.get("unit_price"))[0] * (it.get("quantity") or 1) for it in items) or 1
        for n, it in enumerate(items):
            unit, cur = amount(it.get("unit_price"))
            qty = it.get("quantity") or 1
            price = unit * qty
            share = price / total_items
            fee = whatnot_fee(price, shipping * share, tax * share, n == 0)
            vid = str(it.get("variant_id") or "")
            pid = str(it.get("product_id") or "")
            if not vid and pid:          # auction slots have no variant: find the listing by its product
                row = conn.execute("SELECT external_id FROM channel_listings WHERE channel='Whatnot' AND "
                                   "inventory_item_id=? AND status <> 'unlinked'", (pid,)).fetchone()
                vid = row["external_id"] if row else ""
            sku = vid or (f"product:{pid}" if pid else None)
            title = (it.get("purchased_item") or {}).get("title") or "Whatnot sale"
            fmt = (o.get("transaction_type") or "").replace("_", " ")
            new += stores._upsert_sale(conn, {
                "line_item_id": f"WN-{it.get('id')}", "order_id": f"WN-{oid}", "title": title, "quantity": qty,
                "item_price": fx.to_home(price, cur), "delivery_charged": fx.to_home(shipping, scur) if n == 0 else 0.0,
                "manual_fees": fx.to_home(fee, cur), "channel": "Whatnot",
                "sold_at": o.get("created_at") or now_iso(), "item_id": _link(conn, "Whatnot", vid) if vid else None,
                "status": status, "source": "whatnot", "sku": sku,
                "notes": f"Whatnot order {oid}" + (f" ({fmt})" if fmt else "") +
                         ". Fees worked out from Whatnot's rates in Settings → Other shops → Whatnot."})
    return new


TT_SKIP = {"UNPAID"}


def import_tiktok(conn, client, since_unix: int) -> int:
    import stores
    s = Settings()
    pct = parse_float(s.get("tiktok_fee_pct")) or TT_DEFAULT_FEE
    new = 0
    for o in client.iter_orders(since_unix):
        oid = str(o.get("id"))
        raw = (o.get("status") or "").upper()
        status = "cancelled" if raw == "CANCELLED" else raw.lower()
        if raw in TT_SKIP:
            continue
        existing = conn.execute("SELECT line_item_id, notes FROM sales WHERE order_id=?", (f"TT-{oid}",)).fetchall()
        if existing:
            real = None
            if raw in ("DELIVERED", "COMPLETED") and any("estimated" in (r["notes"] or "") for r in existing):
                real = client.order_fees(oid)
            with write_lock():
                conn.execute("UPDATE sales SET status=?, updated_at=? WHERE order_id=?", (status, now_iso(), f"TT-{oid}"))
                if real is not None:
                    n = len(existing)
                    for r in existing:
                        conn.execute("UPDATE sales SET manual_fees=?, notes=REPLACE(notes, 'estimated', 'from TikTok') "
                                     "WHERE line_item_id=?", (round(real / n, 2), r["line_item_id"]))
                conn.commit()
            continue
        pay = o.get("payment") or {}
        cur = pay.get("currency") or "GBP"
        shipping = num(pay.get("shipping_fee"))
        groups = {}
        for li in o.get("line_items") or []:
            key = str(li.get("sku_id") or li.get("id"))
            g = groups.setdefault(key, {"qty": 0, "price": 0.0, "li": li})
            g["qty"] += 1
            g["price"] += num(li.get("sale_price"))
        total = sum(g["price"] for g in groups.values()) or 1
        ts = o.get("paid_time") or o.get("create_time") or time.time()
        sold_at = datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        addr = o.get("recipient_address") or {}
        for n, (sku, g) in enumerate(groups.items()):
            share = g["price"] / total
            fee = (g["price"] + shipping * share) * pct / 100
            li = g["li"]
            title = li.get("product_name") or "TikTok Shop sale"
            if li.get("sku_name") and li["sku_name"].lower() not in ("default", ""):
                title += f" ({li['sku_name']})"
            new += stores._upsert_sale(conn, {
                "line_item_id": f"TT-{oid}-{sku}", "order_id": f"TT-{oid}", "title": title, "quantity": g["qty"],
                "item_price": fx.to_home(g["price"], cur), "delivery_charged": fx.to_home(shipping, cur) if n == 0 else 0.0,
                "manual_fees": fx.to_home(round(fee, 2), cur), "channel": "TikTok Shop", "sold_at": sold_at,
                "item_id": _link(conn, "TikTok Shop", sku), "status": status, "source": "tiktok", "sku": sku,
                "ship_country": addr.get("region_code"),
                "notes": f"TikTok Shop order {oid}. Fees estimated at {pct:g}% until TikTok settles the order."})
    return new


def _first_since(key):
    last = Settings().get(key)
    if last:
        return datetime.fromisoformat(last.replace("Z", "+00:00")) - timedelta(days=7)
    return datetime.now(timezone.utc) - timedelta(days=int(Settings().get("first_sync_days") or 730))


def sync_all(conn) -> dict:
    """Full sync step: orders from Whatnot and TikTok Shop (since the last sync, less a week for status changes)."""
    out = {"parts": [], "errors": [], "connected": False}
    if _demo():
        return out
    wn = whatnot_client()
    if wn:
        out["connected"] = True
        try:
            since = _first_since("whatnot_last_sync")
            out["parts"].append(f"{import_whatnot(conn, wn, since.strftime('%Y-%m-%dT%H:%M:%SZ'))} new Whatnot sales")
            Settings().set("whatnot_last_sync", now_iso())
        except (WhatnotError, fx.FxError) as e:
            out["errors"].append(f"Whatnot: {e}")
    try:
        tt = tiktok_client()
    except TikTokError as e:
        tt = None
        out["errors"].append(f"TikTok Shop: {e}")
    if tt:
        out["connected"] = True
        try:
            since = _first_since("tiktok_last_sync")
            out["parts"].append(f"{import_tiktok(conn, tt, int(since.timestamp()))} new TikTok Shop sales")
            Settings().set("tiktok_last_sync", now_iso())
        except (TikTokError, fx.FxError) as e:
            out["errors"].append(f"TikTok Shop: {e}")
    return out


def import_recent(conn, since: datetime) -> list[str]:
    notes = []
    if _demo():
        return notes
    wn = whatnot_client()
    if wn:
        try:
            notes.append(f"Whatnot: {import_whatnot(conn, wn, since.strftime('%Y-%m-%dT%H:%M:%SZ'))} new")
        except (WhatnotError, fx.FxError) as e:
            notes.append(f"Whatnot failed: {str(e)[:120]}")
    try:
        tt = tiktok_client()
        if tt:
            notes.append(f"TikTok Shop: {import_tiktok(conn, tt, int(since.timestamp()))} new")
    except (TikTokError, fx.FxError) as e:
        notes.append(f"TikTok Shop failed: {str(e)[:120]}")
    return notes


# --------------------------------------------------------------------------- #
# Whatnot shows: hold stock for items lined up in a show
# --------------------------------------------------------------------------- #
def active_shows(client) -> tuple[dict, bool]:
    """{show_id: title} for live shows and those starting within a day; and whether one is live."""
    live = client.shows("live")
    soon = []
    horizon = (datetime.now(timezone.utc) + timedelta(hours=SHOW_SOON_HOURS)).strftime("%Y-%m-%dT%H:%M:%S")
    for sh in client.shows("scheduled"):
        if (sh.get("scheduled_start_at") or "9999") <= horizon:
            soon.append(sh)
    return {str(s.get("id")): s.get("title") or "Whatnot show" for s in live + soon}, bool(live)


def refresh_whatnot_holds(conn) -> None:
    client = whatnot_client()
    rows = conn.execute("SELECT id, inventory_item_id, extra FROM channel_listings WHERE channel='Whatnot' AND "
                        "status IN ('active', 'sold out')").fetchall()
    if not client or not rows or _demo():
        return
    hold_on = Settings().get("whatnot_show_hold", "1") == "1"
    shows, live = active_shows(client) if hold_on else ({}, False)
    Settings().set("whatnot_live", "1" if live else "0")
    in_show = {}
    if shows:
        for pid in {r["inventory_item_id"] for r in rows if r["inventory_item_id"]}:
            for sh in client.product_shows(pid):
                sid = str(sh.get("id") or sh.get("show_id") or "")
                if sid in shows:
                    in_show[pid] = (sid, shows[sid])
                    break
    with write_lock():
        for r in rows:
            ex = json.loads(r["extra"] or "{}")
            hold = in_show.get(r["inventory_item_id"])
            new = dict(ex, held_show=hold[0], held_title=hold[1]) if hold else \
                {k: v for k, v in ex.items() if k not in ("held_show", "held_title")}
            if new != ex:
                conn.execute("UPDATE channel_listings SET extra=? WHERE id=?", (json.dumps(new), r["id"]))
        conn.commit()


# --------------------------------------------------------------------------- #
# Linking a shop's listings to inventory
# --------------------------------------------------------------------------- #
def _suggest(title, choices):
    best, score = None, 0.0
    t = (title or "").lower()
    for c in choices:
        sc = difflib.SequenceMatcher(None, (c["title"] or "").lower(), t).ratio()
        if sc > score:
            best, score = c, sc
    return best if score >= 0.6 else None


SHOW_SLOT = re.compile(r"^\s*\d+\s*(st|nd|rd|th)\s+item\s*$", re.I)
_CACHE = {}


def is_show_slot(title) -> bool:
    """Whatnot shows make a placeholder product per auction slot ('1st item', '2nd item'...)."""
    return bool(SHOW_SLOT.match(title or ""))


def cached(channel, fetch, fresh=False, ttl=600):
    hit = _CACHE.get(channel)
    if hit and not fresh and time.time() - hit[0] < ttl:
        return hit[1]
    data = fetch()
    _CACHE[channel] = (time.time(), data)
    return data


def whatnot_listings(client, include_slots=False) -> list[dict]:
    from concurrent.futures import ThreadPoolExecutor
    products = [p for p in client.products() if include_slots or not is_show_slot(p.get("title"))]
    with ThreadPoolExecutor(max_workers=6) as pool:
        variants = list(pool.map(lambda p: client.variants(p["id"]), products))
    out = []
    for p, vs in zip(products, variants):
        for v in vs:
            opts = ", ".join(f"{o.get('name')}: {o.get('value')}" for o in v.get("selected_options") or [])
            price, cur = amount(v.get("price"))
            out.append({"external_id": str(v.get("id")), "product_id": str(p.get("id")),
                        "title": p.get("title") + (f" ({opts})" if opts else ""), "sku": v.get("sku"),
                        "price": price, "currency": cur,
                        "quantity": int((v.get("inventory") or {}).get("available_quantity") or 0),
                        "url": p.get("url"), "warehouse_id": None})
    return out


def tiktok_listings(client) -> list[dict]:
    out = []
    for p in client.products():
        skus = p.get("skus") or []
        for s in skus:
            inv = s.get("inventory") or []
            price = s.get("price") or {}
            attrs = ", ".join(a.get("value_name") or "" for a in s.get("sales_attributes") or [] if a.get("value_name"))
            out.append({"external_id": str(s.get("id")), "product_id": str(p.get("id")),
                        "title": (p.get("title") or "TikTok product") + (f" ({attrs})" if attrs else ""),
                        "sku": s.get("seller_sku"), "price": num(price.get("sale_price") or price.get("tax_exclusive_price")),
                        "currency": price.get("currency"), "quantity": int(sum(num(i.get("quantity")) for i in inv)),
                        "url": f"https://shop.tiktok.com/view/product/{p.get('id')}",
                        "warehouse_id": inv[0].get("warehouse_id") if inv else None})
    return out


def save_links(conn, channel, listings, form) -> int:
    """Link (or unlink) a shop's listings to inventory items from the link page's form."""
    import stock
    by_id = {x["external_id"]: x for x in listings}
    n = 0
    with write_lock():
        for ext, x in by_id.items():
            ref = (form.get(f"item_{ext}") or "").strip()
            if ref == "":
                continue
            row = conn.execute("SELECT id FROM channel_listings WHERE channel=? AND external_id=?", (channel, ext)).fetchone()
            if ref == "-":
                if row:
                    conn.execute("UPDATE channel_listings SET status='unlinked' WHERE id=?", (row["id"],))
                    n += 1
                continue
            iid = stock.parse_item_ref(ref)
            if not iid or not conn.execute("SELECT 1 FROM items WHERE id=?", (iid,)).fetchone():
                continue
            vals = (iid, x["product_id"], x["warehouse_id"], x["title"], x["quantity"], x["price"], x["currency"],
                    x["url"], "active" if x["quantity"] > 0 else "sold out", now_iso())
            if row:
                conn.execute("""UPDATE channel_listings SET item_id=?, inventory_item_id=?, variant_id=?, title=?,
                                quantity=?, price=?, currency=?, url=?, status=?, updated_at=? WHERE id=?""",
                             (*vals, row["id"]))
            else:
                conn.execute("""INSERT INTO channel_listings(item_id, inventory_item_id, variant_id, title, quantity,
                                price, currency, url, status, updated_at, channel, external_id, created_at)
                                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""", (*vals, channel, ext, now_iso()))
            add_event(conn, iid, channel.lower().replace(" ", ""), f"Linked to {channel} listing '{x['title'][:60]}'")
            src = {"Whatnot": "whatnot", "TikTok Shop": "tiktok"}[channel]
            conn.execute("UPDATE sales SET item_id=? WHERE source=? AND item_id IS NULL AND sku IN (?, ?)",
                         (iid, src, ext, f"product:{x['product_id']}"))
            n += 1
        conn.commit()
    return n


def refresh_quantities(conn, channel, listings) -> None:
    """Keep Flip's copy of each linked listing's quantity (and title/price) up to date."""
    with write_lock():
        for x in listings:
            conn.execute("""UPDATE channel_listings SET quantity=?, price=?, title=?, updated_at=?,
                            status=CASE WHEN status='unlinked' THEN status WHEN ?>0 THEN 'active' ELSE 'sold out' END
                            WHERE channel=? AND external_id=?""",
                         (x["quantity"], x["price"], x["title"], now_iso(), x["quantity"], channel, x["external_id"]))
        conn.commit()


# --------------------------------------------------------------------------- #
# Pages
# --------------------------------------------------------------------------- #
def register(app):
    @app.route("/settings/shops/whatnot", methods=["GET", "POST"])
    @login_required
    def whatnot_page():
        s = Settings()
        conn = connect()
        try:
            if request.method == "POST":
                act = request.form.get("action")
                try:
                    if act == "connect":
                        from whatnot_api import clean_token
                        tok = clean_token(request.form.get("whatnot_token"))
                        WhatnotClient(tok).check()
                        s.set_many({"whatnot_token": tok, "whatnot_last_raw": None})
                        flash("Whatnot connected. Now link your Whatnot listings to your inventory below.", "ok")
                    elif act == "disconnect":
                        s.set_many({"whatnot_token": None, "whatnot_live": "0"})
                        flash("Whatnot disconnected. Your listings there are unchanged.", "ok")
                    elif act == "fees":
                        s.set_many({k: parse_float(request.form.get(k)) if request.form.get(k) not in (None, "")
                                    else "" for k in WN_DEFAULTS})
                        flash("Whatnot fee rates saved. They're used for new Whatnot sales.", "ok")
                    elif act == "link":
                        slots = bool(request.args.get("slots"))
                        listings = cached(f"Whatnot{slots}", lambda: whatnot_listings(whatnot_client(), slots))
                        n = save_links(conn, "Whatnot", listings, request.form)
                        flash(f"{n} Whatnot listing(s) linked.", "ok")
                except WhatnotError as e:
                    flash(str(e), "warn")
                return redirect(url_for("whatnot_page", load=request.args.get("load"), slots=request.args.get("slots")))
            st, listings, error = status(), [], None
            slots = bool(request.args.get("slots"))
            if st["whatnot"] and request.args.get("load"):
                try:
                    listings = cached(f"Whatnot{slots}", lambda: whatnot_listings(whatnot_client(), slots),
                                      fresh=request.args.get("load") == "fresh")
                    refresh_quantities(conn, "Whatnot", listings)
                except WhatnotError as e:
                    error = str(e)
            ctx = _link_ctx(conn, "Whatnot", listings)
        finally:
            conn.close()
        return render_template("social_shop.html", shop="Whatnot", st=st, error=error, slots=slots, **ctx)

    @app.route("/settings/shops/tiktok", methods=["GET", "POST"])
    @login_required
    def tiktok_page():
        s = Settings()
        conn = connect()
        try:
            if request.method == "POST":
                act = request.form.get("action")
                try:
                    if act == "app":
                        key = (request.form.get("tiktok_app_key") or "").strip()
                        sec = (request.form.get("tiktok_app_secret") or "").strip() or s.get("tiktok_app_secret")
                        sid = (request.form.get("tiktok_service_id") or "").strip()
                        if not (key and sec and sid):
                            raise TikTokError("Enter the App key, App secret and Service ID from Partner Center.")
                        s.set_many({"tiktok_app_key": key, "tiktok_app_secret": sec, "tiktok_service_id": sid})
                        flash("Saved. Now press 'Authorise on TikTok Shop' and approve Flip on your shop.", "ok")
                    elif act == "disconnect":
                        s.set_many({k: None for k in ("tiktok_access_token", "tiktok_refresh_token",
                                                      "tiktok_access_expires", "tiktok_shop_cipher",
                                                      "tiktok_shop_name")})
                        flash("TikTok Shop disconnected. Your products there are unchanged.", "ok")
                    elif act == "fee":
                        s.set("tiktok_fee_pct", parse_float(request.form.get("tiktok_fee_pct")) or "")
                        flash("Saved.", "ok")
                    elif act == "link":
                        listings = cached("TikTok", lambda: tiktok_listings(tiktok_client()))
                        n = save_links(conn, "TikTok Shop", listings, request.form)
                        flash(f"{n} TikTok Shop listing(s) linked.", "ok")
                except TikTokError as e:
                    flash(str(e), "warn")
                return redirect(url_for("tiktok_page", load=request.args.get("load")))
            st, listings, error = status(), [], None
            if st["tiktok"] and request.args.get("load"):
                try:
                    listings = cached("TikTok", lambda: tiktok_listings(tiktok_client()),
                                      fresh=request.args.get("load") == "fresh")
                    refresh_quantities(conn, "TikTok Shop", listings)
                except TikTokError as e:
                    error = str(e)
            ctx = _link_ctx(conn, "TikTok Shop", listings)
        finally:
            conn.close()
        return render_template("social_shop.html", shop="TikTok Shop", st=st, error=error,
                               callback=url_for("tiktok_callback", _external=True), **ctx)

    @app.route("/tiktok/authorise")
    @login_required
    def tiktok_authorise():
        sid = Settings().get("tiktok_service_id")
        if not sid:
            return redirect(url_for("tiktok_page"))
        session["tiktok_state"] = secrets.token_urlsafe(24)
        return redirect(authorize_url(sid, session["tiktok_state"]))

    @app.route("/tiktok/callback")
    @login_required
    def tiktok_callback():
        state, code = request.args.get("state"), request.args.get("code")
        if not code or not state or state != session.pop("tiktok_state", None):
            flash("TikTok Shop didn't finish connecting (the sign-in link expired or was used twice). Try again.",
                  "warn")
            return redirect(url_for("tiktok_page"))
        s = Settings()
        try:
            c = TikTokClient(s.get("tiktok_app_key"), s.get("tiktok_app_secret"))
            tok = c.exchange_code(code)
            _save_tiktok_tokens(tok)
            c.access_token = tok.get("access_token")
            shops = c.shops()
            if not shops:
                raise TikTokError("No shop is authorised for this app.")
            shop = next((x for x in shops if (x.get("region") or "").upper() in ("GB", "UK")), shops[0])
            s.set_many({"tiktok_shop_cipher": shop.get("cipher"), "tiktok_shop_name": shop.get("name"),
                        "tiktok_shop_id": shop.get("id"), "tiktok_last_raw": None})
            flash(f"TikTok Shop connected: {shop.get('name')}. Now link your TikTok products to your inventory.", "ok")
        except TikTokError as e:
            flash(str(e), "warn")
        return redirect(url_for("tiktok_page"))


def _link_ctx(conn, channel, listings):
    import stock
    choices = stock.item_choices(conn)
    linked = {r["external_id"]: dict(r) for r in conn.execute(
        "SELECT * FROM channel_listings WHERE channel=? AND status <> 'unlinked'", (channel,))}
    names = {r["id"]: r["title"] for r in conn.execute("SELECT id, title FROM items")}
    for x in listings:
        L = linked.get(x["external_id"])
        x["linked_item"] = L["item_id"] if L else None
        x["linked_name"] = names.get(L["item_id"]) if L else None
        sug = None if L else _suggest(x["title"], choices)
        x["suggest"] = f"#{sug['id']} {sug['title']}" if sug else ""
    if not listings:
        listings_linked = [{"external_id": k, "title": v["title"], "quantity": v["quantity"], "price": v["price"],
                            "currency": v["currency"], "linked_item": v["item_id"], "linked_name": names.get(v["item_id"]),
                            "url": v["url"], "held": json.loads(v.get("extra") or "{}").get("held_title")}
                           for k, v in linked.items()]
    else:
        listings_linked = None
    return {"listings": listings, "linked": listings_linked, "choices": choices,
            "count": len(linked)}

