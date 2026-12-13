"""Shared stock across shops: contents (bundles, packs), worked-out quantities, show holds, Whatnot and TikTok Shop."""
import json

import pytest

import db
import social
import stock
import stores
import tiktok_api
from db import now_iso


def _item(conn, title, qty):
    cur = conn.execute("INSERT INTO items(title, quantity, cost, created_at, updated_at) VALUES (?,?,?,?,?)",
                       (title, qty, 1.0, now_iso(), now_iso()))
    return cur.lastrowid


def _cl(conn, channel, ext, item_id, qty, extra=None, product="p1", variant=None):
    cur = conn.execute("""INSERT INTO channel_listings(item_id, channel, external_id, inventory_item_id, variant_id,
                          title, quantity, status, created_at, updated_at, extra)
                          VALUES (?,?,?,?,?,?,?,'active',?,?,?)""",
                       (item_id, channel, ext, product, variant, f"{channel} {ext}", qty, now_iso(), now_iso(),
                        json.dumps(extra or {})))
    return f"cl:{cur.lastrowid}"


def _contents(conn, key, parts, since="2000-01-01T00:00:00Z"):
    for iid, q in parts:
        conn.execute("INSERT INTO listing_components(sell_key, item_id, qty, created_at) VALUES (?,?,?,?)",
                     (key, iid, q, since))


@pytest.fixture()
def shop(conn):
    a, b, c = _item(conn, "Game A", 3), _item(conn, "Game B", 1), _item(conn, "Game C", 2)
    tl = _item(conn, "Toploader", 25)
    keys = {"wn_a": _cl(conn, "Whatnot", "wv-a", a, 3), "tt_b": _cl(conn, "TikTok Shop", "sku-b", b, 1),
            "bundle": _cl(conn, "Shopify", "gid://Product/9", a, 5), "pack": _cl(conn, "Whatnot", "wv-tl", tl, 9)}
    _contents(conn, keys["bundle"], [(a, 1), (b, 1), (c, 1)])
    _contents(conn, keys["pack"], [(tl, 10)])
    conn.commit()
    return {"a": a, "b": b, "c": c, "tl": tl, **keys}


def _by_key(conn):
    return {sp["key"]: sp for sp in stock.plan(conn)}


def test_quantities_are_worked_out(conn, shop):
    p = _by_key(conn)
    assert p[shop["wn_a"]]["desired"] == 3 and not p[shop["wn_a"]]["change"]
    assert p[shop["tt_b"]]["desired"] == 1
    assert p[shop["bundle"]]["desired"] == 1 and p[shop["bundle"]]["change"]       # B has only 1
    assert p[shop["pack"]]["desired"] == 2                                          # 25 toploaders / 10 per pack


def test_bundle_sale_takes_every_item_once(conn, shop):
    conn.execute("""INSERT INTO sales(line_item_id, order_id, title, quantity, item_price, sold_at, source, channel,
                    sku, item_id) VALUES ('SH-1', 'SH-o1', 'Bundle', 1, 20, ?, 'shopify', 'Shopify',
                    'gid://Product/9', ?)""", (now_iso(), shop["a"]))
    conn.commit()
    assert stock.record_bundle_sales(conn) == 1
    assert stock.record_bundle_sales(conn) == 0                      # the same sale seen again changes nothing
    left = stock.stock_left(conn)
    assert (left[shop["a"]]["left"], left[shop["b"]]["left"], left[shop["c"]]["left"]) == (2, 0, 1)
    p = _by_key(conn)
    assert p[shop["tt_b"]]["desired"] == 0 and p[shop["bundle"]]["desired"] == 0 and p[shop["wn_a"]]["desired"] == 2
    s = [x for x in __import__("profit").compute_sales(conn, "s.line_item_id='SH-1'")][0]
    assert s["cost_source"] == "bundle contents" and s["item_cost"] == 3.0


def test_sales_before_contents_were_set_are_left_alone(conn, shop):
    conn.execute("UPDATE listing_components SET created_at='2099-01-01T00:00:00Z'")
    conn.execute("""INSERT INTO sales(line_item_id, order_id, title, quantity, sold_at, source, sku)
                    VALUES ('SH-2', 'SH-o2', 'Bundle', 1, ?, 'shopify', 'gid://Product/9')""", (now_iso(),))
    conn.commit()
    assert stock.record_bundle_sales(conn) == 0


def test_whatnot_show_hold(conn, shop):
    conn.execute("UPDATE channel_listings SET extra=?, quantity=2 WHERE external_id='wv-a'",
                 (json.dumps({"held_show": "s1", "held_title": "Friday show"}),))
    conn.commit()
    p = _by_key(conn)
    assert p[shop["wn_a"]]["desired"] == 3                          # the show keeps its own stock
    assert p[shop["bundle"]]["parts"][0]["available"] == 1          # 3 left - 2 held for the show


def test_variation_without_contents_is_not_managed(conn):
    lid = conn.execute("SELECT legacy_item_id FROM listings WHERE status='active' LIMIT 1").fetchone()[0]
    conn.execute("INSERT INTO listing_variations(legacy_item_id, var_key, label, quantity_available) "
                 "VALUES (?, 'size=10', 'Size: 10', 4)", (lid,))
    conn.commit()
    sp = _by_key(conn)[f"ebay:{lid}:size=10"]
    assert sp["desired"] is None and "contains" in sp["reason"]


def test_leave_alone(conn, shop):
    conn.execute("INSERT INTO sell_point_prefs(sell_key, managed) VALUES (?, 0)", (shop["bundle"],))
    conn.commit()
    assert _by_key(conn)[shop["bundle"]]["desired"] is None


class FakeWhatnot:
    sets = []

    def set_quantities(self, pairs):
        FakeWhatnot.sets += pairs
        return {v: {"variant_id": v, "status": "applied", "new_quantity": q} for v, q in pairs}


class FakeTikTok:
    sets = []

    def set_inventory(self, product_id, sku, warehouse, n):
        FakeTikTok.sets.append((product_id, sku, n))


def test_apply_sends_changes(flask_app, conn, shop, monkeypatch):
    flask_app.config["DEMO"] = False
    monkeypatch.setattr(social, "whatnot_client", lambda: FakeWhatnot())
    monkeypatch.setattr(social, "tiktok_client", lambda refresh_ok=True: FakeTikTok())
    conn.execute("UPDATE items SET quantity=0 WHERE id=?", (shop["b"],))
    conn.execute("UPDATE channel_listings SET quantity=4 WHERE external_id='wv-tl'")
    conn.commit()
    mine = {shop["tt_b"], shop["pack"]}
    with flask_app.test_request_context():
        res = stock.apply(conn, [sp for sp in stock.plan(conn) if sp["key"] in mine])
    assert res == {"changed": 2, "failed": 0, "notes": []}
    assert ("wv-tl", 2) in FakeWhatnot.sets and ("p1", "sku-b", 0) in FakeTikTok.sets
    assert conn.execute("SELECT status FROM channel_listings WHERE external_id='sku-b'").fetchone()[0] == "sold out"
    assert conn.execute("SELECT COUNT(*) FROM stock_log").fetchone()[0] == 2


def test_shared_stock_replaces_take_off(flask_app, conn, shop, monkeypatch):
    calls = []
    monkeypatch.setattr(stock, "run", lambda c, why="": calls.append(why) or {"changed": 1, "failed": 0, "notes": []})
    db.Settings().set("shared_stock", "on")
    assert "1 listing" in stores.propagate_sale(conn, "M-1", shop["a"], 1, "Vinted")
    assert calls == ["sale on Vinted"]


class FakeWNOrders:
    def __init__(self, status="completed"):
        self.status = status

    def iter_orders(self, since):
        yield {"id": "77", "status": self.status, "transaction_type": "auction", "created_at": "2026-12-12T20:00:00Z",
               "amounts": {"shipping": {"amount": "3.00", "currency": "GBP"}, "tax": {"amount": "0", "currency": "GBP"}}}

    def order_items(self, oid):
        return [{"id": "901", "variant_id": "wv-a", "quantity": 1, "unit_price": {"amount": "10.00", "currency": "GBP"},
                 "purchased_item": {"title": "Game A"}}]


def test_whatnot_orders_become_sales(conn, shop):
    assert social.import_whatnot(conn, FakeWNOrders(), "2026-12-01T00:00:00Z") == 1
    s = dict(conn.execute("SELECT * FROM sales WHERE line_item_id='WN-901'").fetchone())
    assert s["item_id"] == shop["a"] and s["sku"] == "wv-a" and s["channel"] == "Whatnot" and s["delivery_charged"] == 3
    # 8% of 10 + 2.42% of 13 + 0.25, plus 20% VAT
    assert s["manual_fees"] == round((0.8 + 13 * 0.0242 + 0.25) * 1.2, 2)
    assert social.import_whatnot(conn, FakeWNOrders("cancelled"), "2026-12-01T00:00:00Z") == 0
    assert conn.execute("SELECT status FROM sales WHERE line_item_id='WN-901'").fetchone()[0] == "cancelled"


class FakeTTOrders:
    def iter_orders(self, since):
        yield {"id": "5001", "status": "AWAITING_SHIPMENT", "paid_time": 1765500000,
               "payment": {"currency": "GBP", "shipping_fee": "2.50"}, "recipient_address": {"region_code": "GB"},
               "line_items": [{"id": "l1", "sku_id": "sku-b", "product_name": "Game B", "sale_price": "6.00"},
                              {"id": "l2", "sku_id": "sku-b", "product_name": "Game B", "sale_price": "6.00"}]}
        yield {"id": "5002", "status": "UNPAID", "line_items": []}

    def order_fees(self, oid):
        return None


def test_tiktok_orders_become_sales(conn, shop):
    assert social.import_tiktok(conn, FakeTTOrders(), 0) == 1
    s = dict(conn.execute("SELECT * FROM sales WHERE order_id='TT-5001'").fetchone())
    assert s["quantity"] == 2 and s["item_price"] == 12 and s["item_id"] == shop["b"] and s["ship_country"] == "GB"
    assert s["manual_fees"] == round(14.5 * 0.09, 2)


def test_tiktok_signature():
    params = {"app_key": "k", "timestamp": "1", "shop_cipher": "c", "access_token": "x", "sign": "old"}
    a = tiktok_api.sign("s", "/order/202309/orders/search", params, '{"a":1}')
    b = tiktok_api.sign("s", "/order/202309/orders/search", {"timestamp": "1", "shop_cipher": "c", "app_key": "k"},
                        '{"a":1}')
    assert a == b and len(a) == 64
    import hashlib
    import hmac
    expect = hmac.new(b"s", b"s/order/202309/orders/searchapp_keykshop_cipherctimestamp1{\"a\":1}s",
                      hashlib.sha256).hexdigest()
    assert a == expect


def test_pages(client, conn, shop):
    for url in ("/stock", "/stock?show=all", "/stock?show=left", f"/stock/contents?key={shop['bundle']}",
                "/settings/shops/whatnot", "/settings/shops/tiktok", "/settings/shops", f"/inventory/{shop['a']}"):
        r = client.get(url)
        assert r.status_code == 200, url
    assert b"Listed in" in client.get(f"/inventory/{shop['a']}").data
    r = client.post("/stock/contents", data={"key": shop["wn_a"], "item": [f"#{shop['a']} Game A", f"#{shop['c']}"],
                                             "qty": ["1", "2"]})
    assert r.status_code == 302
    rows = conn.execute("SELECT item_id, qty FROM listing_components WHERE sell_key=? ORDER BY item_id",
                        (shop["wn_a"],)).fetchall()
    assert [tuple(r) for r in rows] == [(shop["a"], 1), (shop["c"], 2)]
    client.post("/stock", data={"action": "settings", "shared_stock": "on", "quick_check_minutes": "5"})
    assert stock.enabled()


def test_back_in_stock(client, conn, shop):
    conn.execute("""INSERT INTO sales(line_item_id, order_id, title, quantity, sold_at, source, item_id, status)
                    VALUES ('M-r', 'M-r', 'Game C', 1, ?, 'manual', ?, 'refunded')""", (now_iso(), shop["c"]))
    conn.commit()
    assert stock.stock_left(conn)[shop["c"]]["left"] == 1
    assert client.post("/sales/M-r/back-in-stock").status_code == 302
    assert stock.stock_left(conn)[shop["c"]]["left"] == 2


def test_whatnot_token_tidy_and_reason(monkeypatch):
    import whatnot_api

    assert whatnot_api.clean_token(' "Bearer wn_pat_tk_ab\ncd " ') == "wn_pat_tk_abcd"

    class R:
        status_code, headers, content, text = 401, {}, b"x", ""

        def json(self):
            return {"error": {"message": "Token expired"}}

    monkeypatch.setattr(whatnot_api.requests, "request", lambda *a, **k: R())
    with pytest.raises(whatnot_api.WhatnotError) as e:
        whatnot_api.WhatnotClient("wn_pat_tk_x").check()
    assert "Token expired" in str(e.value)


class FakeWNAuction(FakeWNOrders):
    def order_items(self, oid):
        return [{"id": "902", "variant_id": None, "product_id": "612322132", "quantity": 1,
                 "unit_price": {"amount": "1", "currency": "GBP"}, "purchased_item": {"title": "2nd item"}}]


def test_whatnot_auction_sale_links_by_product(conn, shop):
    conn.execute("UPDATE channel_listings SET inventory_item_id='612322132' WHERE external_id='wv-a'")
    conn.commit()
    social.import_whatnot(conn, FakeWNAuction(), "2026-12-01T00:00:00Z")
    s = conn.execute("SELECT item_id, sku FROM sales WHERE line_item_id='WN-902'").fetchone()
    assert (s["item_id"], s["sku"]) == (shop["a"], "wv-a")


def test_linking_later_links_earlier_sales(conn, shop):
    social.import_whatnot(conn, FakeWNAuction(), "2026-12-01T00:00:00Z")
    assert conn.execute("SELECT sku FROM sales WHERE line_item_id='WN-902'").fetchone()[0] == "product:612322132"
    x = {"external_id": "v-new", "product_id": "612322132", "warehouse_id": None, "title": "2nd item",
         "quantity": 1, "price": 1.0, "currency": "GBP", "url": None}
    assert social.save_links(conn, "Whatnot", [x], {"item_v-new": f"#{shop['c']}"}) == 1
    assert conn.execute("SELECT item_id FROM sales WHERE line_item_id='WN-902'").fetchone()[0] == shop["c"]


def test_show_slots_are_hidden():
    assert social.is_show_slot("1st item") and social.is_show_slot("43rd item") and social.is_show_slot(" 2nd Item ")
    assert not social.is_show_slot("Grading Prep Pack - 50 Toploaders")

    class C:
        def products(self):
            return iter([{"id": "1", "title": "1st item"}, {"id": "2", "title": "Chase Card Pack"}])

        def variants(self, pid):
            return [{"id": f"v{pid}", "price": {"amount": "5", "currency": "GBP"},
                     "inventory": {"available_quantity": 3}, "selected_options": []}]

    assert [x["external_id"] for x in social.whatnot_listings(C())] == ["v2"]
    assert len(social.whatnot_listings(C(), include_slots=True)) == 2
