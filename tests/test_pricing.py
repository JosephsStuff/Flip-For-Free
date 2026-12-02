"""Market price check (eBay comps) and the relist 'Match the market' mode."""
import pytest

import automation
import pricing


def comp(title, price, ship="0", lid="1"):
    return {"legacyItemId": lid, "title": title, "price": {"value": str(price)},
            "shippingOptions": [{"shippingCost": {"value": ship}}], "itemWebUrl": "https://ebay"}


def test_keywords_drop_seller_filler():
    assert pricing.keywords("Samsung 870 EVO 1TB SSD SATA - FREE POST UK L@@K") == ["samsung", "870", "evo", "1tb", "ssd", "sata"]


def test_analyse_keeps_close_matches_and_drops_outliers_and_own():
    words = pricing.keywords("Samsung 870 EVO 1TB SSD")
    raw = [comp(f"Samsung 870 EVO 1TB SSD #{i}", p, lid=str(i)) for i, p in enumerate([60, 62, 64, 65, 66, 68, 70])]
    raw += [comp("Samsung 870 EVO 1TB SSD broken", 5, lid="90"),            # outlier
            comp("Kingston A400 240GB", 20, lid="91"),                     # not a match
            comp("Samsung 870 EVO 1TB SSD mine", 64, lid="mine")]          # your own listing
    r = pricing.analyse(words, raw, {"mine"})
    assert r["stats"]["count"] == 7 and r["stats"]["median"] == 65
    assert any(c.get("outlier") for c in r["comps"])


def test_totals_include_postage():
    assert pricing._total(comp("x", 10, "2.99")) == 12.99


CFG = {**automation.DEFAULTS["relist"], "price_mode": "market"}


def result(median, n=8, postage=0):
    return {"stats": {"count": n, "median": median}, "your_postage": postage}


def test_market_rises_so_does_the_price_within_the_step():
    new, why = pricing.suggest({"price": 50}, result(80), CFG, floor=10)
    assert new == 57.5 and "market median" in why                      # +15% max per relist


def test_no_increase_when_switched_off():
    new, _ = pricing.suggest({"price": 50}, result(80), {**CFG, "allow_increase": False}, floor=10)
    assert new is None


def test_market_falls_but_never_below_floor():
    new, _ = pricing.suggest({"price": 50}, result(30), {**CFG, "max_change_pct": 50}, floor=40)
    assert new == 40


def test_postage_and_offset_are_taken_into_account():
    new, _ = pricing.suggest({"price": 50}, result(55, postage=3), {**CFG, "market_offset_pct": -2}, floor=0)
    assert new == pytest.approx(55 * 0.98 - 3, abs=0.01)


def test_already_in_line_keeps_the_price():
    assert pricing.suggest({"price": 50}, result(50.2), CFG, floor=0)[0] is None


def test_too_few_comps_falls_back_to_the_percent_cut(conn, monkeypatch):
    monkeypatch.setattr(pricing, "check", lambda *a, **k: {"stats": {"count": 2, "median": 99}})
    L = {"price": 100, "original_price": 100, "item_id": None, "relist_count": 0}
    new, floor, why = automation.plan_price(conn, L, {**CFG, "price_drop_pct": 10}, fetch=True)
    assert new == 90 and "cut by 10%" in why
    new, _, _ = automation.plan_price(conn, L, {**CFG, "price_drop_pct": 10, "market_fallback_drop": False}, fetch=True)
    assert new is None


def test_market_page_and_set_price_in_demo(client, conn):
    lid = conn.execute("SELECT legacy_item_id FROM listings WHERE status='active' LIMIT 1").fetchone()[0]
    page = client.get(f"/listings/{lid}/market").get_data(as_text=True)
    assert "Similar listings on eBay now" in page and "Typical price now" in page
    r = client.post(f"/listings/{lid}/price", data={"price": "12.34"})
    assert r.status_code == 302
    assert conn.execute("SELECT price FROM listings WHERE legacy_item_id=?", (lid,)).fetchone()[0] == 12.34


def test_relist_settings_accept_a_negative_offset(client, conn):
    rid = conn.execute("SELECT id FROM automation_rules WHERE kind='relist'").fetchone()[0]
    client.post(f"/automations/{rid}", data={"price_mode": "market", "market_offset_pct": "-3", "max_change_pct": "99",
                                              "allow_increase": "1"})
    cfg = automation.rule_config(conn.execute("SELECT * FROM automation_rules WHERE id=?", (rid,)).fetchone())
    assert cfg["price_mode"] == "market" and cfg["market_offset_pct"] == -3 and cfg["max_change_pct"] == 50


def test_terapeak_link_uses_the_item_words_and_your_ebay_site(demo_db):
    import db
    import markets
    url = markets.terapeak_url("Samsung 870 EVO 1TB SSD - FREE POST")
    assert url == ("https://www.ebay.co.uk/sh/research?marketplace=EBAY-GB&keywords=samsung+870+evo+1tb+ssd"
                   "&dayRange=90&tabName=SOLD")
    db.Settings().set("marketplace_id", "EBAY_US")
    try:
        assert markets.terapeak_url("Sony PSP").startswith("https://www.ebay.com/sh/research?marketplace=EBAY-US&")
    finally:
        db.Settings().set("marketplace_id", "EBAY_GB")


def test_terapeak_link_on_pages(client, conn):
    it = conn.execute("SELECT id FROM items WHERE status='listed' LIMIT 1").fetchone()[0]
    assert "/sh/research?" in client.get(f"/inventory/{it}").get_data(as_text=True)
