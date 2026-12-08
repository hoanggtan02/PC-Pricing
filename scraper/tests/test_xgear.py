import unittest

from scraper.discover_xgear import item_from_product, pick_price


class PickPriceTest(unittest.TestCase):
    def test_lowest_in_stock_variant(self):
        # "Giá sốc không quà" rẻ hơn "tặng màn hình" -> lấy giá thấp nhất còn hàng
        v = [{"price": "117990000", "available": True}, {"price": "112990000", "available": True}]
        self.assertEqual(pick_price(v), (112990000, True))

    def test_ignores_out_of_stock_when_other_in_stock(self):
        v = [{"price": "9000000", "available": False}, {"price": "9500000", "available": True}]
        self.assertEqual(pick_price(v), (9500000, True))

    def test_all_out_of_stock(self):
        v = [{"price": "9000000", "available": False}, {"price": "9500000", "available": False}]
        self.assertEqual(pick_price(v), (9000000, False))

    def test_contact_price(self):
        self.assertEqual(pick_price([{"price": "0", "available": True}]), (None, False))
        self.assertEqual(pick_price([]), (None, False))


class ItemTest(unittest.TestCase):
    def test_item(self):
        p = {"title": "Laptop Asus TUF  F16 FX608JHI-TU209W", "handle": "laptop-asus-tuf-f16",
             "product_type": "Laptop",
             "variants": [{"price": "40990000", "available": True, "sku": "FX608JHI-TU209W"},
                          {"price": "41990000", "available": True, "sku": " "}]}
        it = item_from_product(p)
        self.assertEqual(it["name"], "Laptop Asus TUF F16 FX608JHI-TU209W")
        self.assertEqual(it["price"], 40990000)
        self.assertEqual(it["url"], "https://xgear.net/products/laptop-asus-tuf-f16")
        self.assertEqual(it["skus"], ["FX608JHI-TU209W"])

    def test_contact_price_skipped(self):
        p = {"title": "Màn hình X", "handle": "x", "variants": [{"price": "0", "available": True}]}
        self.assertIsNone(item_from_product(p))


if __name__ == "__main__":
    unittest.main()
