import json
import unittest

from bs4 import BeautifulSoup

from scraper.discover_xgear import item_from_card, pick_price, variants_from_html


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


def _page(node):
    return f'<script type="application/ld+json">{json.dumps({"@graph": [{"@type": "LocalBusiness"}, node]})}</script>'


def _offer(price, stock):
    return {"@type": "Offer", "price": price, "availability": f"https://schema.org/{stock}"}


class ProductPageTest(unittest.TestCase):
    def test_single_product(self):
        v = variants_from_html(_page({"@type": "Product", "offers": _offer("9890000", "InStock")}))
        self.assertEqual(pick_price(v), (9890000, True))

    def test_out_of_stock(self):
        v = variants_from_html(_page({"@type": "Product", "offers": _offer("395000", "OutOfStock")}))
        self.assertEqual(pick_price(v), (395000, False))

    def test_product_group_variants(self):
        v = variants_from_html(_page({"@type": "ProductGroup", "hasVariant": [
            {"offers": _offer("22990000", "OutOfStock")}, {"offers": _offer("23590000", "InStock")}]}))
        self.assertEqual(pick_price(v), (23590000, True))

    def test_no_product_data(self):
        self.assertIsNone(variants_from_html("<html><body>404</body></html>"))
        self.assertEqual(variants_from_html(_page({"@type": "Product"})), [])  # có SP, không có giá

    def test_contact_page(self):
        self.assertEqual(variants_from_html('<div class="product-info-main">Samsung G5 <b>Liên hệ</b></div>'), [])


def _card(price_html, extra=""):
    return BeautifulSoup(f'''<li class="xgear-recently-viewed__item">
      <a href="https://xgear.net/products/x?variant=1"><span class="xgear-recently-viewed__name"
        title="Laptop  Asus X">Laptop Asus X</span>{price_html}</a>{extra}</li>''', "html.parser").li


PRICE = ('<span data-price-amount="56490000" data-price-type="oldPrice"></span>'
         '<span data-price-amount="55890000" data-price-type="finalPrice"></span>')
BUTTON = '<button class="xgear-card-add"></button>'


class CardTest(unittest.TestCase):
    def test_in_stock(self):
        self.assertEqual(item_from_card(_card(PRICE, BUTTON)), {
            "name": "Laptop Asus X", "price": 55890000, "url": "https://xgear.net/products/x", "in_stock": True})

    def test_stock_signals(self):
        self.assertFalse(item_from_card(_card(PRICE))["in_stock"])
        self.assertFalse(item_from_card(_card(PRICE, "<b>Hết hàng</b>" + BUTTON))["in_stock"])
        self.assertTrue(item_from_card(_card(PRICE, "As low as"))["in_stock"])

    def test_sold_out_card_has_text_price_only(self):
        it = item_from_card(_card("<b>Hết hàng</b> <span>25.790.000₫</span>"))
        self.assertEqual((it["price"], it["in_stock"]), (25790000, False))

    def test_contact_price_skipped(self):
        self.assertIsNone(item_from_card(_card("Liên hệ", BUTTON)))


if __name__ == "__main__":
    unittest.main()
