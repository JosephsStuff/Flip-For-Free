"""Multi-variation eBay listings (10-pack, 20-pack…): each option has its own price paid, stock and sales."""
import xml.etree.ElementTree as ET

import pytest

import automation
import crosslist
import db
import ebay_api
import profit
import sync

NS = ebay_api.TRADING_NS
ITEM = f"""<Item xmlns="{NS}"><ItemID>555000111</ItemID><Title>Toploaders 35pt</Title><Quantity>40</Quantity>
<SellingStatus><CurrentPrice currencyID="GBP">3.99</CurrentPrice><QuantitySold>7</QuantitySold></SellingStatus>
<Variations>
 <Variation><SKU>TL-10</SKU><StartPrice>3.99</StartPrice><Quantity>25</Quantity><SellingStatus><QuantitySold>5</QuantitySold></SellingStatus>
  <VariationSpecifics><NameValueList><Name>Pack Size</Name><Value>10</Value></NameValueList></VariationSpecifics></Variation>
 <Variation><SKU>TL-25</SKU><StartPrice>7.49</StartPrice><Quantity>15</Quantity><SellingStatus><QuantitySold>2</QuantitySold></SellingStatus>
  <VariationSpecifics><NameValueList><Name>Pack Size</Name><Value>25</Value></NameValueList></VariationSpecifics></Variation>
</Variations></Item>"""


def parsed():
    return ebay_api._parse_item(ET.fromstring(ITEM))


def test_parse_variations():
    v = parsed()["variations"]
    assert [(x["label"], x["price"], x["quantity_available"], x["sku"]) for x in v] == [
        ("Pack Size: 10", 3.99, 20, "TL-10"), ("Pack Size: 25", 7.49, 13, "TL-25")]
    assert v[0]["key"] == "pack size=10"


@pytest.fixture()
def var_listing(conn):
    sync.sync_listings(conn, [parsed()])
    item_id = conn.execute("SELECT item_id FROM listings WHERE legacy_item_id='555000111'").fetchone()[0]
    return conn, item_id


def order(line_id, size, qty, price):
    return {"orderId": f"O-{line_id}", "creationDate": "2026-12-01T10:00:00.000Z", "orderPaymentStatus": "PAID",
            "pricingSummary": {"priceSubtotal": {"value": str(price), "currency": "GBP"}, "total": {"value": str(price), "currency": "GBP"}},
            "lineItems": [{"lineItemId": line_id, "legacyItemId": "555000111", "title": "Toploaders 35pt", "quantity": qty,
                           "lineItemCost": {"value": str(price), "currency": "GBP"},
                           "variationAspects": [{"name": "Pack Size", "value": str(size)}]}]}


def test_sales_use_each_variations_price_paid(var_listing, client):
    conn, item_id = var_listing
    assert {r["var_key"] for r in conn.execute("SELECT var_key FROM item_variations WHERE item_id=?", (item_id,))} == {
        "pack size=10", "pack size=25"}
    with db.write_lock():
        sync._save_order(conn, order("L1", 10, 2, 7.98))
        sync._save_order(conn, order("L2", 25, 1, 7.49))
        conn.commit()
    sync.link_sales_to_items(conn)
    conn.commit()                       # a real sync commits straight after this step
    r = client.post(f"/inventory/{item_id}/variations", data={"cost_pack size=10": "3.90", "cost_pack size=25": "9.75"})
    assert r.status_code == 302
    sales = {s["line_item_id"]: s for s in profit.compute_sales(conn, "s.line_item_id IN ('L1','L2')")}
    assert sales["L1"]["variation"] == "Pack Size: 10" and sales["L1"]["item_cost"] == pytest.approx(7.80)   # 2 × 3.90
    assert sales["L2"]["item_cost"] == pytest.approx(9.75)
    page = client.get(f"/inventory/{item_id}").get_data(as_text=True)
    assert 'id="variations"' in page and "Pack Size: 25" in page


def test_old_sales_get_their_variation_once(var_listing):
    conn, _ = var_listing
    o = order("L9", 25, 1, 7.49)
    with db.write_lock():
        sync._save_order(conn, o)
        conn.execute("UPDATE sales SET var_key=NULL, variation=NULL WHERE line_item_id='L9'")
        conn.commit()
    db.Settings().set("variations_backfilled", None)
    assert sync.backfill_variations(conn) == 1
    assert conn.execute("SELECT variation FROM sales WHERE line_item_id='L9'").fetchone()[0] == "Pack Size: 25"
    assert sync.backfill_variations(conn) == 0                     # only once


def test_relisting_keeps_variation_prices(var_listing):
    conn, _ = var_listing
    L = dict(conn.execute("SELECT * FROM listings WHERE legacy_item_id='555000111'").fetchone())
    new, _, why = automation.plan_price(conn, L, automation.DEFAULTS["relist"])
    assert new is None and "variations" in why


def test_sale_elsewhere_asks_you_to_lower_the_right_variation(var_listing, flask_app, monkeypatch):
    conn, item_id = var_listing
    flask_app.config["DEMO"] = False
    monkeypatch.setattr(ebay_api, "EbayClient", lambda *a, **k: object())
    try:
        with flask_app.test_request_context():
            msg = crosslist.take_off_ebay(conn, item_id, 1, "Vinted")
    finally:
        flask_app.config["DEMO"] = True
    assert "variations" in msg
    assert conn.execute("SELECT 1 FROM notifications WHERE title LIKE 'Lower the stock of the right variation%'").fetchone()


def test_no_single_price_change_on_a_variation_listing(var_listing, client):
    assert client.post("/listings/555000111/price", data={"price": "5"}).status_code == 400
    assert client.get("/listings/555000111/market").status_code == 302
