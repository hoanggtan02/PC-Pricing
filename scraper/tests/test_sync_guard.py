from scraper import sync_prices as sp


def test_redirected_to_home():
    assert sp._redirected_to_home("https://www.anphatpc.com.vn/ups-apc-srt8k.html", "https://www.anphatpc.com.vn/")
    assert sp._redirected_to_home("https://a.vn/p/x", "https://a.vn")
    assert not sp._redirected_to_home("https://a.vn/p/x", "https://a.vn/p/x")
    assert not sp._redirected_to_home("https://a.vn/p/x", "https://a.vn/p/y")
    assert not sp._redirected_to_home("https://a.vn/", "https://a.vn/")
    assert not sp._redirected_to_home("https://a.vn/p/x", None)


def test_price_is_implausible():
    sp._REF_PRICES.clear()
    sp._REF_PRICES["AL16"] = {"Thành Nhân": 25_990_000, "CellphoneS": 24_990_000, "GearVN": 1_000_000}
    assert sp.price_is_implausible("AL16", "GearVN", 1_000_000) is not None
    assert sp.price_is_implausible("AL16", "GearVN", 25_990_000) is None
    assert sp.price_is_implausible("AL16", "An Phát PC", 30_000_000) is None
    assert sp.price_is_implausible("AL16", "An Phát PC", 200_000_000) is not None
    assert sp.price_is_implausible("AL16", "Thành Nhân", 286_000_869) is not None  # chặn cả TNC
    assert sp.price_is_implausible("AL16", "Thành Nhân", 23_990_000) is None
    assert sp.price_is_implausible("NEW", "GearVN", 1) is None  # chưa có mốc
    sp._REF_PRICES["ONE"] = {"Thành Nhân": 25_990_000, "GearVN": 1_000_000}
    assert sp.price_is_implausible("ONE", "Thành Nhân", 25_990_000) is None  # 1 đối thủ: không chặn TNC
    assert sp.price_is_implausible("AL16", "GearVN", 0) is None


def test_generic_sku():
    from scraper.db import is_generic_sku, _drop_generic
    for s in ["RAZER-V2", "CORSAIR-V2", "DEN", "SAMSUNG-2TB-PCIE", "MSI-1TB-PCIE", "TP-LINK-AC1200-1PACK"]:
        assert is_generic_sku(s), s
    for s in ["TP-LINK-X20-1PACK", "AL16-74P-534W", "DAREU-EK87", "LOGITECH-G512", "SAMSUNG-MZ-77E2T0BW"]:
        assert not is_generic_sku(s), s
    rows = [{"product_sku": "RAZER-V2", "competitor": "GearVN"},
            {"product_sku": "RAZER-V2", "competitor": "Thành Nhân"},
            {"product_sku": "DAREU-EK87", "competitor": "GearVN"}]
    assert [(r["product_sku"], r["competitor"]) for r in _drop_generic(rows)] == [
        ("RAZER-V2", "Thành Nhân"), ("DAREU-EK87", "GearVN")]
