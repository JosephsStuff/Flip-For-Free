"""Shared stock: one count per inventory item, shared by every listing on every shop.

* A "sell point" is anything a buyer can buy: an eBay listing, one option of a multi-variation eBay listing, or a
  listing on another shop (CardTrader, Shopify, Whatnot, TikTok Shop). Its key is 'ebay:<id>', 'ebay:<id>:<option>'
  or 'cl:<channel_listings id>'.
* Its contents (table listing_components) say which items one sale uses, and how many of each. No contents = the
  listing's own item x1. A bundle has several items; a 10-pack option can be 10 x one item.
* Each item's stock left = bought - sold - (written off). Bundle sales take every item they contain
  (table sale_components).
* A sell point's quantity is worked out, never guessed: the smallest (stock left / needed per sale) across its
  contents. Stock held for a Whatnot show is kept off the other shops until the show ends.
* `plan()` lists what every listing should be set to; `apply()` sends the changes. With shared stock switched on
  (Settings → Other shops → Stock across shops), a quick check every few minutes brings new sales in from every shop and
  applies the plan straight away.
"""
import json
import threading
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from flask import abort, flash, redirect, render_template, request, url_for

from common import login_required, parse_int
from db import Settings, add_event, connect, notify, now_iso, write_lock

CHANNEL_ORDER = ["eBay", "Whatnot", "TikTok Shop", "Shopify", "CardTrader"]
QUICK = {"running": False, "last": None, "message": ""}
_quick_lock = threading.Lock()


def enabled() -> bool:
    return Settings().get("shared_stock") == "on"


def _demo() -> bool:
    from common import demo_active
    return demo_active()


# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #
def stock_left(conn) -> dict:
    """{item_id: {'title', 'left', 'vinted'}} for every item."""
    out = {}
    for r in conn.execute("""
        SELECT i.id, i.title, COALESCE(i.quantity, 1) AS qty, i.written_off_at, i.vinted_listed_at, i.vinted_url,
          (SELECT COALESCE(SUM(quantity), 0) FROM sales s WHERE s.item_id = i.id
              AND COALESCE(s.status, '') <> 'cancelled' AND COALESCE(s.back_in_stock, 0) = 0
              AND NOT EXISTS (SELECT 1 FROM sale_components c WHERE c.line_item_id = s.line_item_id))
          + (SELECT COALESCE(SUM(c.qty), 0) FROM sale_components c JOIN sales s ON s.line_item_id = c.line_item_id
              WHERE c.item_id = i.id AND COALESCE(s.status, '') <> 'cancelled'
              AND COALESCE(s.back_in_stock, 0) = 0) AS sold
        FROM items i"""):
        left = 0 if r["written_off_at"] else max(r["qty"] - r["sold"], 0)
        out[r["id"]] = {"title": r["title"], "left": left, "sold": r["sold"],
                        "vinted": bool(r["vinted_listed_at"]), "vinted_url": r["vinted_url"]}
    return out


def explicit_contents(conn) -> dict:
    out = defaultdict(list)
    for r in conn.execute("SELECT sell_key, item_id, qty, created_at FROM listing_components ORDER BY rowid"):
        out[r["sell_key"]].append({"item_id": r["item_id"], "qty": max(r["qty"] or 1, 1), "since": r["created_at"]})
    return out


def _extra(row) -> dict:
    try:
        return json.loads(row["extra"] or "{}")
    except (ValueError, TypeError, KeyError, IndexError):
        return {}


def sell_points(conn) -> list[dict]:
    """Every live listing on every shop, with what one sale of it uses."""
    contents = explicit_contents(conn)
    prefs = {r["sell_key"]: r["managed"] for r in conn.execute("SELECT * FROM sell_point_prefs")}
    variations = defaultdict(list)
    for v in conn.execute("SELECT * FROM listing_variations ORDER BY legacy_item_id, label"):
        variations[v["legacy_item_id"]].append(dict(v))
    out = []

    def add(sp, default_item):
        comps = contents.get(sp["key"])
        if comps:
            sp["components"], sp["explicit"] = comps, True
        elif default_item:
            sp["components"], sp["explicit"] = [{"item_id": default_item, "qty": 1, "since": None}], False
        else:
            sp["components"], sp["explicit"] = [], False
        sp["managed"] = prefs.get(sp["key"], 1) == 1
        sp.setdefault("reason", None)
        if not sp["components"] and not sp["reason"]:
            sp["reason"] = "Not linked to an inventory item"
        if not sp["managed"]:
            sp["reason"] = "Left alone (you chose this)"
        out.append(sp)

    for L in conn.execute("SELECT * FROM listings WHERE status='active' ORDER BY title"):
        lid = L["legacy_item_id"]
        base = {"channel": "eBay", "url": L["url"] or f"https://www.ebay.co.uk/itm/{lid}", "legacy_id": lid}
        if variations.get(lid):
            for v in variations[lid]:
                key = f"ebay:{lid}:{v['var_key']}"
                sp = dict(base, key=key, kind="ebay_var", title=f"{L['title']} ({v['label']})", sku=v["sku"],
                          current=v["quantity_available"] or 0, var_key=v["var_key"], item_id=L["item_id"])
                if not contents.get(key):
                    sp["reason"] = "Set what this option contains"
                elif not v["sku"]:
                    sp["reason"] = "This option has no SKU on eBay, so Flip can't change its stock. Add a SKU on eBay."
                add(sp, None)
            continue
        sp = dict(base, key=f"ebay:{lid}", kind="ebay", title=L["title"], current=L["quantity_available"] or 0,
                  item_id=L["item_id"])
        if (L["listing_type"] or "") in ("Chinese", "Auction"):
            sp["reason"] = "Auction: eBay doesn't allow changing its quantity"
        add(sp, L["item_id"])

    for c in conn.execute("""SELECT * FROM channel_listings WHERE status IN ('active', 'sold out')
                             AND NOT (channel='CardTrader' AND status='sold out') ORDER BY channel, title"""):
        ex = _extra(c)
        sp = {"key": f"cl:{c['id']}", "kind": "cl", "channel": c["channel"], "title": c["title"], "url": c["url"],
              "current": c["quantity"] or 0, "cl_id": c["id"], "external_id": c["external_id"],
              "variant_id": c["variant_id"], "inventory_item_id": c["inventory_item_id"], "item_id": c["item_id"],
              "held_show": ex.get("held_show"), "held_title": ex.get("held_title")}
        add(sp, c["item_id"])
    return out


def plan(conn, points=None, left=None) -> list[dict]:
    """What every listing should be set to, with the reason when Flip leaves it alone."""
    points = points if points is not None else sell_points(conn)
    left = left if left is not None else stock_left(conn)
    held = defaultdict(int)                      # stock kept for a Whatnot show
    for sp in points:
        if sp.get("held_show") and sp["managed"] and not sp["reason"]:
            for c in sp["components"]:
                held[c["item_id"]] += c["qty"] * max(sp["current"], 0)
    for sp in points:
        sp["parts"] = []
        for c in sp["components"]:
            it = left.get(c["item_id"])
            avail = (it or {}).get("left", 0) - held[c["item_id"]]
            if sp.get("held_show"):
                avail += c["qty"] * max(sp["current"], 0)          # its own hold is for itself
            sp["parts"].append({"item_id": c["item_id"], "qty": c["qty"], "title": (it or {}).get("title", "?"),
                                "left": (it or {}).get("left", 0), "available": max(avail, 0),
                                "held": held[c["item_id"]]})
        if sp["components"] and not any(p["title"] != "?" for p in sp["parts"]):
            sp["reason"] = sp["reason"] or "Its inventory item was deleted"
        if sp["reason"] or not sp["components"]:
            sp["desired"], sp["change"] = None, False
            continue
        sp["desired"] = min(p["available"] // p["qty"] for p in sp["parts"])
        sp["change"] = sp["desired"] != sp["current"]
    return points


# --------------------------------------------------------------------------- #
# Sending changes to each shop
# --------------------------------------------------------------------------- #
def _log(conn, sp, new, result):
    with write_lock():
        conn.execute("INSERT INTO stock_log(at, sell_key, channel, title, old_qty, new_qty, result) "
                     "VALUES (?,?,?,?,?,?,?)", (now_iso(), sp["key"], sp["channel"], sp["title"], sp["current"],
                                                new, result))
        for p in sp.get("parts") or []:
            add_event(conn, p["item_id"], (sp["channel"] or "").lower().replace(" ", ""),
                      f"Stock across shops: {sp['channel']} '{sp['title'][:60]}' {sp['current']} → {new} ({result})",
                      sp.get("legacy_id"))
        conn.commit()


def _set_cl(conn, sp, qty, status=None):
    with write_lock():
        conn.execute("UPDATE channel_listings SET quantity=?, status=?, updated_at=? WHERE id=?",
                     (qty, status or ("active" if qty > 0 else "sold out"), now_iso(), sp["cl_id"]))
        conn.commit()


def _push_ebay(conn, sp, n, client):
    lid = sp["legacy_id"]
    if sp["kind"] == "ebay_var":
        got = client.set_variation_available(lid, sp["sku"], n)
        with write_lock():
            conn.execute("UPDATE listing_variations SET quantity_available=? WHERE legacy_item_id=? AND var_key=?",
                         (got, lid, sp["var_key"]))
            conn.commit()
        return f"set to {got}"
    from ebay_api import EbayError
    if n <= 0 and Settings().get("stock_zero_ebay", "keep") == "end":
        client.end_listing(lid)
        status, msg, got = "ended", "ended (none left)", 0
    elif n <= 0:
        try:
            got = client.set_available(lid, 0)
            status, msg = "active", "kept live at 0 (out of stock)"
        except EbayError as e:
            client.end_listing(lid)
            status, msg, got = "ended", "ended: eBay wouldn't keep it at 0", 0
            with write_lock():
                notify(conn, "issue", "Turn on eBay's out-of-stock option",
                       f"Flip ended '{sp['title'][:60]}' because eBay wouldn't set it to 0 ({str(e)[:120]}). In eBay "
                       "Seller Hub → Selling preferences, turn on 'Out-of-stock control' so listings can stay live "
                       "at 0 and keep their watchers.", "/stock", key="ebay-oos-control")
                conn.commit()
    else:
        got = client.set_available(lid, n)
        status, msg = "active", f"set to {got}"
    with write_lock():
        conn.execute("UPDATE listings SET quantity_available=?, status=? WHERE legacy_item_id=?", (got, status, lid))
        conn.commit()
    return msg


def _push_cardtrader(conn, sp, n):
    import stores
    client = stores.ct_client()
    if not client:
        return "CardTrader isn't connected"
    if n <= 0:
        try:
            client.delete_product(sp["external_id"])
        except stores.CardTraderError as e:
            if e.status != 404:
                raise
        _set_cl(conn, sp, 0, "sold out")
        return "removed (none left)"
    client.update_product(sp["external_id"], quantity=n)
    _set_cl(conn, sp, n)
    return f"set to {n}"


def _push_shopify(conn, sp, n):
    import stores
    client, loc = stores.shopify_client(), Settings().get("shopify_location_id")
    if not client or not loc:
        return "Shopify isn't connected"
    now = client.available(sp["inventory_item_id"], loc)
    got = client.adjust(sp["inventory_item_id"], loc, n - now) if now != n else now
    _set_cl(conn, sp, got)
    return f"set to {got}"


def _push_tiktok(conn, sp, n):
    import social
    client = social.tiktok_client()
    if not client:
        return "TikTok Shop isn't connected"
    client.set_inventory(sp["inventory_item_id"], sp["external_id"], sp["variant_id"], n)
    _set_cl(conn, sp, n)
    return f"set to {n}"


def apply(conn, points: list[dict], why: str = "") -> dict:
    """Send every planned change. Returns {'changed', 'failed', 'notes'}. Never raises for a shop's error."""
    todo = [sp for sp in points if sp.get("change") and sp.get("desired") is not None]
    res = {"changed": 0, "failed": 0, "notes": []}
    if not todo:
        return res
    if _demo():
        res["notes"].append(f"Showcase: {len(todo)} listing(s) would change")
        return res
    ebay = None
    wn = [sp for sp in todo if sp["channel"] == "Whatnot"]
    for sp in todo:
        if sp["channel"] == "Whatnot":
            continue
        n = sp["desired"]
        try:
            if sp["channel"] == "eBay":
                if ebay is None:
                    from ebay_api import EbayClient
                    ebay = EbayClient()
                msg = _push_ebay(conn, sp, n, ebay)
            elif sp["channel"] == "CardTrader":
                msg = _push_cardtrader(conn, sp, n)
            elif sp["channel"] == "Shopify":
                msg = _push_shopify(conn, sp, n)
            elif sp["channel"] == "TikTok Shop":
                msg = _push_tiktok(conn, sp, n)
            else:
                continue
            ok = "isn't connected" not in msg
        except Exception as e:  # noqa: BLE001 - one shop's error must not stop the others
            msg, ok = f"failed: {str(e)[:200]}", False
        _log(conn, sp, n, msg)
        res["changed" if ok else "failed"] += 1
        if not ok:
            res["notes"].append(f"{sp['channel']} '{sp['title'][:40]}': {msg}")
    if wn:
        import social
        client = social.whatnot_client()
        if not client:
            res["failed"] += len(wn)
            res["notes"].append("Whatnot isn't connected")
        else:
            try:
                results = client.set_quantities([(sp["external_id"], sp["desired"]) for sp in wn])
            except Exception as e:  # noqa: BLE001
                results, err = {}, str(e)[:200]
            else:
                err = None
            for sp in wn:
                r = results.get(str(sp["external_id"])) or {}
                if r.get("status") == "applied":
                    got = int(r.get("new_quantity", sp["desired"]))
                    _set_cl(conn, sp, got)
                    _log(conn, sp, got, f"set to {got}")
                    res["changed"] += 1
                else:
                    why_not = err or r.get("status") or "no reply"
                    if why_not == "not_editable":
                        why_not = "Whatnot says this product's stock can't be changed (it may be in a live auction)"
                    _log(conn, sp, sp["desired"], f"failed: {why_not}")
                    res["failed"] += 1
                    res["notes"].append(f"Whatnot '{sp['title'][:40]}': {why_not}")
    if res["failed"]:
        with write_lock():
            notify(conn, "issue", "Some shops couldn't be updated",
                   "; ".join(res["notes"])[:400] + ". Check them so nothing is sold twice.", "/stock",
                   key=f"stock-fail-{now_iso()[:15]}")
            conn.commit()
    return res


def vinted_reminders(conn, left: dict) -> None:
    """Anything on Vinted that has none left gets a take-down task (Vinted can't be changed automatically)."""
    with write_lock():
        for item_id, it in left.items():
            if it["vinted"] and it["left"] <= 0:
                notify(conn, "issue", f"Take it off Vinted: {it['title']}",
                       "None left in stock: it sold somewhere else. Delete it or mark it sold on Vinted.",
                       f"/inventory/{item_id}/vinted", key=f"vinted-out-{item_id}-{it['sold']}")
        conn.commit()


# --------------------------------------------------------------------------- #
# Bundle sales
# --------------------------------------------------------------------------- #
def sale_sell_key(sale: dict, cl_by_ext: dict) -> str | None:
    src = sale.get("source") or "ebay"
    if src == "ebay" and sale.get("legacy_item_id"):
        if sale.get("var_key"):
            return f"ebay:{sale['legacy_item_id']}:{sale['var_key']}"
        return f"ebay:{sale['legacy_item_id']}"
    ch = {"cardtrader": "CardTrader", "shopify": "Shopify", "whatnot": "Whatnot", "tiktok": "TikTok Shop"}.get(src)
    if ch and sale.get("sku"):
        cid = cl_by_ext.get((ch, str(sale["sku"])))
        return f"cl:{cid}" if cid else None
    return None


def record_bundle_sales(conn) -> int:
    """Sales of listings with contents take each item they contain (once per sale, only sales made after the
    contents were set)."""
    contents = explicit_contents(conn)
    if not contents:
        return 0
    cl_by_ext = {}
    for r in conn.execute("SELECT id, channel, external_id, inventory_item_id FROM channel_listings"):
        cl_by_ext[(r["channel"], str(r["external_id"]))] = r["id"]
        if r["channel"] == "Whatnot" and r["inventory_item_id"]:
            cl_by_ext.setdefault((r["channel"], f"product:{r['inventory_item_id']}"), r["id"])
    since = min((c["since"] or "") for comps in contents.values() for c in comps)
    rows = [dict(r) for r in conn.execute(
        """SELECT * FROM sales s WHERE sold_at >= ? AND COALESCE(status, '') <> 'cancelled'
           AND NOT EXISTS (SELECT 1 FROM sale_components c WHERE c.line_item_id = s.line_item_id)""", (since,))]
    n = 0
    bulk_of = {r["id"]: r["bulk_buy_id"] for r in conn.execute("SELECT id, bulk_buy_id FROM items")}
    with write_lock():
        for s in rows:
            key = sale_sell_key(s, cl_by_ext)
            comps = contents.get(key or "")
            if not comps or (s["sold_at"] or "") < min((c["since"] or "") for c in comps):
                continue
            q = max(s["quantity"] or 1, 1)
            for c in comps:
                conn.execute("INSERT OR IGNORE INTO sale_components(line_item_id, item_id, qty) VALUES (?,?,?)",
                             (s["line_item_id"], c["item_id"], c["qty"] * q))
                add_event(conn, c["item_id"], "sold",
                          f"{c['qty'] * q} used by a sale of '{(s['title'] or '')[:60]}' (line {s['line_item_id']})",
                          at=s["sold_at"])
            if not s["item_id"]:
                conn.execute("UPDATE sales SET item_id=? WHERE line_item_id=?", (comps[0]["item_id"], s["line_item_id"]))
            bulks = {bulk_of.get(c["item_id"]) for c in comps}
            if len(bulks) == 1 and None not in bulks and not s["bulk_buy_id"]:
                conn.execute("UPDATE sales SET bulk_buy_id=? WHERE line_item_id=?", (bulks.pop(), s["line_item_id"]))
            n += 1
        conn.commit()
    return n


# --------------------------------------------------------------------------- #
# Running it
# --------------------------------------------------------------------------- #
def run(conn, why: str = "") -> dict:
    """Bring bundle sales in, work out every listing's quantity, send the changes, add Vinted tasks."""
    record_bundle_sales(conn)
    left = stock_left(conn)
    points = plan(conn, left=left)
    res = apply(conn, points, why)
    vinted_reminders(conn, left)
    # sales up to now are in step: the old "take the sold quantity off" method must never repeat them
    with write_lock():
        conn.execute("""INSERT OR IGNORE INTO stock_sync_done(line_item_id, at, result)
                        SELECT line_item_id, ?, 'shared stock' FROM sales WHERE sold_at >= ?""",
                     (now_iso(), (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()))
        conn.commit()
    return res


def quick_interval_minutes() -> int:
    st = Settings()
    if st.get("whatnot_live") == "1":
        return 1
    return max(parse_int(st.get("quick_check_minutes")) or 5, 1)


def quick_check(force: bool = False) -> str:
    """New sales from every connected shop (recent orders only), then stock in step everywhere."""
    import sync
    if sync.STATUS.get("running"):
        return "A full sync is running."
    if not _quick_lock.acquire(blocking=False):
        return "Already checking."
    QUICK["running"] = True
    conn = connect()
    notes = []
    try:
        st = Settings()
        last = st.get("quick_check_at")
        since = datetime.now(timezone.utc) - timedelta(hours=6)
        if last:
            since = max(min(datetime.fromisoformat(last.replace("Z", "+00:00")) - timedelta(minutes=30), since),
                        datetime.now(timezone.utc) - timedelta(days=2))
        if st.get("refresh_token"):
            try:
                from ebay_api import EbayClient
                client = EbayClient(st)
                n = 0
                for o in client.iter_orders(since, by_modified=True):
                    n += sync._save_order(conn, o)
                    conn.commit()
                notes.append(f"eBay: {n} new")
            except Exception as e:  # noqa: BLE001
                notes.append(f"eBay failed: {str(e)[:120]}")
        import social
        import stores
        notes += stores.import_recent(conn, since)
        notes += social.import_recent(conn, since)
        sync.link_sales_to_items(conn)
        conn.commit()
        try:
            social.refresh_whatnot_holds(conn)
        except Exception as e:  # noqa: BLE001
            notes.append(f"Whatnot shows: {str(e)[:120]}")
        res = run(conn, "quick check")
        notes.append(f"{res['changed']} listing(s) changed" + (f", {res['failed']} failed" if res["failed"] else ""))
        st.set("quick_check_at", now_iso())
    finally:
        conn.close()
        QUICK.update(running=False, last=now_iso(), message="; ".join(notes))
        _quick_lock.release()
    return "; ".join(notes)


# --------------------------------------------------------------------------- #
# Pages
# --------------------------------------------------------------------------- #
def item_choices(conn) -> list[dict]:
    left = stock_left(conn)
    return [{"id": r["id"], "title": r["title"], "left": left.get(r["id"], {}).get("left", 0)}
            for r in conn.execute("SELECT id, title FROM items WHERE COALESCE(archived, 0) = 0 "
                                  "ORDER BY COALESCE(purchased_at, created_at) DESC, id DESC")]


def parse_item_ref(text: str) -> int | None:
    """'#12 Dark Magician' -> 12."""
    text = (text or "").strip()
    if text.startswith("#"):
        return parse_int(text[1:].split()[0]) if text[1:].split() else None
    return parse_int(text)


def listed_in(conn, item_id: int) -> list[dict]:
    """Every live listing on every shop that uses this item (for the item page)."""
    out = []
    for sp in plan(conn):
        for p in sp.get("parts") or []:
            if p["item_id"] == item_id:
                out.append({**sp, "uses": p["qty"]})
    return out


def register(app):
    @app.route("/stock", methods=["GET", "POST"])
    @login_required
    def stock_page():
        conn = connect()
        try:
            if request.method == "POST":
                act = request.form.get("action")
                st = Settings()
                if act == "apply":
                    keys = set(request.form.getlist("key"))
                    points = [sp for sp in plan(conn) if sp["key"] in keys]
                    res = apply(conn, points, "stock page")
                    flash(f"{res['changed']} listing(s) updated" + (f", {res['failed']} failed: "
                          + "; ".join(res["notes"])[:300] if res["failed"] else "") + ".",
                          "warn" if res["failed"] else "ok")
                elif act == "settings":
                    on = bool(request.form.get("shared_stock"))
                    st.set_many({"shared_stock": "on" if on else "off",
                                 "stock_zero_ebay": "end" if request.form.get("stock_zero_ebay") == "end" else "keep",
                                 "quick_check_minutes": str(min(max(parse_int(request.form.get(
                                     "quick_check_minutes")) or 5, 1), 60)),
                                 "whatnot_show_hold": "1" if request.form.get("whatnot_show_hold") else "0"})
                    flash("Shared stock is on: every few minutes Flip brings new sales in and keeps every shop in "
                          "step." if on else "Saved. Shared stock is off.", "ok")
                elif act in ("leave", "manage"):
                    key = request.form.get("key") or ""
                    with write_lock():
                        conn.execute("INSERT INTO sell_point_prefs(sell_key, managed) VALUES (?,?) ON CONFLICT(sell_key) "
                                     "DO UPDATE SET managed=excluded.managed", (key, 0 if act == "leave" else 1))
                        conn.commit()
                elif act == "check":
                    threading.Thread(target=quick_check, daemon=True).start()
                    flash("Checking every shop for new sales now. Refresh in a minute.", "ok")
                return redirect(url_for("stock_page", show=request.args.get("show")))
            points = plan(conn)
            show = request.args.get("show") or "changes"
            order = {c: i for i, c in enumerate(CHANNEL_ORDER)}
            points.sort(key=lambda sp: (not sp["change"], sp["reason"] is not None, order.get(sp["channel"], 9),
                                        sp["title"] or ""))
            counts = {"changes": sum(sp["change"] for sp in points),
                      "ok": sum(1 for sp in points if not sp["change"] and not sp["reason"]),
                      "left": sum(1 for sp in points if sp["reason"]), "all": len(points)}
            if show == "changes":
                shown = [sp for sp in points if sp["change"]]
            elif show == "left":
                shown = [sp for sp in points if sp["reason"]]
            elif show == "ok":
                shown = [sp for sp in points if not sp["change"] and not sp["reason"]]
            else:
                shown = points
            log = [dict(r) for r in conn.execute("SELECT * FROM stock_log ORDER BY id DESC LIMIT 30")]
            st = Settings().get_many(["shared_stock", "stock_zero_ebay", "quick_check_minutes", "whatnot_show_hold",
                                      "quick_check_at"])
        finally:
            conn.close()
        return render_template("stock.html", points=shown, counts=counts, show=show, log=log, st=st, quick=QUICK)

    @app.route("/stock/contents", methods=["GET", "POST"])
    @login_required
    def stock_contents():
        key = request.values.get("key") or ""
        if not key.startswith(("ebay:", "cl:")):
            abort(404)
        conn = connect()
        try:
            sp = next((p for p in plan(conn) if p["key"] == key), None)
            if not sp:
                abort(404)
            if request.method == "POST":
                rows = []
                for ref, q in zip(request.form.getlist("item"), request.form.getlist("qty")):
                    iid = parse_item_ref(ref)
                    if iid and conn.execute("SELECT 1 FROM items WHERE id=?", (iid,)).fetchone():
                        rows.append((iid, max(parse_int(q) or 1, 1)))
                merged = {}
                for iid, q in rows:
                    merged[iid] = merged.get(iid, 0) + q
                with write_lock():
                    old = {r["item_id"]: r["created_at"] for r in conn.execute(
                        "SELECT item_id, created_at FROM listing_components WHERE sell_key=?", (key,))}
                    conn.execute("DELETE FROM listing_components WHERE sell_key=?", (key,))
                    for iid, q in merged.items():
                        conn.execute("INSERT INTO listing_components(sell_key, item_id, qty, created_at) "
                                     "VALUES (?,?,?,?)", (key, iid, q, old.get(iid) or now_iso()))
                    conn.commit()
                flash("Contents saved." + (" Its quantity is worked out from these items from now on." if merged
                                           else " It's back to using its own item."), "ok")
                return redirect(url_for("stock_contents", key=key))
            choices = item_choices(conn)
            names = {c["id"]: c["title"] for c in choices}
            for r in conn.execute("SELECT id, title FROM items"):
                names.setdefault(r["id"], r["title"])
        finally:
            conn.close()
        return render_template("stock_contents.html", sp=sp, choices=choices, names=names)
