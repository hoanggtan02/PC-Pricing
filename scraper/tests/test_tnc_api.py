import unittest
from datetime import date, datetime, timedelta, timezone

from bs4 import BeautifulSoup

from scraper import sync_tnc as t

NOW = datetime(2026, 12, 29, 5, tzinfo=timezone.utc)


def html(s):
    return BeautifulSoup(s, "html.parser")


def item(code, title="x", price="100", cat="Laptop", tton=0):
    return {"maso": code, "title": title, "price": price, "friendly_url": f"p-{code}", "cat_name": cat, "tton": tton}


def last(price, hours=1, flash=False):
    return {"price": price, "is_flash_sale": flash, "scraped_at": (NOW - timedelta(hours=hours)).isoformat()}


class PriceTest(unittest.TestCase):
    def rows(self, it, old=None, deals=None, unknown=(), bad=None):
        return t.price_rows({"S": it}, deals or {}, set(unknown), {"S": old} if old else {}, NOW, lambda s, p: bad)[0]

    def test_chi_ghi_khi_doi_gia_hoac_qua_cu(self):
        self.assertEqual(self.rows(item("a"), last(100)), [])
        self.assertEqual(self.rows(item("a"), last(90))[0]["price"], 100)
        self.assertEqual(self.rows(item("a"), last(100, hours=17))[0]["price"], 100)
        self.assertEqual(self.rows(item("a"))[0]["price"], 100)

    def test_lien_he_la_gia_0_khong_ban(self):
        row = self.rows(item("a", price="0"), last(100))[0]
        self.assertEqual((row["price"], row["in_stock"]), (0, False))

    def test_gia_cuoi(self):
        row = self.rows(item("a"), last(100), {"p-a": 80})[0]
        self.assertEqual((row["price"], row["is_flash_sale"]), (80, True))
        self.assertEqual(self.rows(item("a"), last(80, flash=True), {"p-a": 80}), [])
        self.assertEqual(self.rows(item("a"), last(80, flash=True))[0]["price"], 100)  # hết khuyến mãi

    def test_khong_ghi_khi_chua_ro_khuyen_mai_hoac_gia_bat_thuong(self):
        self.assertEqual(self.rows(item("a"), last(80), unknown=["p-a"]), [])
        self.assertEqual(self.rows(item("a"), last(80), bad=5000), [])


class DealTest(unittest.TestCase):
    def test_hot_deal_bo_deal_het_han(self):
        card = '<div class="cr-product-details"><a href="/{}.html">x</a>{}</div>'
        p = '<p class="expiry-date">Kết thúc: {}</p>'
        soup = html(card.format("cu", p.format("28-12-2026")) + card.format("nay", p.format("29-12-2026"))
                    + card.format("khong-han", ""))
        self.assertEqual(t.hot_deal_slugs(soup, date(2026, 12, 29)), {"nay", "khong-han"})
        with self.assertRaises(RuntimeError):
            t.hot_deal_slugs(html("<p>bảo trì</p>"), date(2026, 12, 29))

    def test_xac_nhan_o_trang_san_pham(self):
        pages = {
            "co": html('<b class="new-price">100đ</b><b class="deal-price-value">80</b>'),
            "tat": html('<b class="new-price">100đ</b>'),
            "an": None,
        }

        def page(slug):
            if slug == "loi":
                raise RuntimeError("rớt mạng")
            return pages[slug]

        self.assertEqual(t.fetch_deals({"co", "tat", "an", "loi"}, page), ({"co": 80}, {"loi"}))


class MappingTest(unittest.TestCase):
    def test_ghep_theo_ma_hang_truoc_roi_moi_theo_link(self):
        items = {"tn1": item("tn1"), "tn2": item("tn2")}
        products = [{"sku": "A", "shop_sku": "TN1"}, {"sku": "B", "shop_sku": None}, {"sku": "C", "shop_sku": "tn9"}]
        sources = [{"product_sku": "A", "url": f"{t.BASE_URL}/p-tn2.html"},
                   {"product_sku": "B", "url": f"{t.BASE_URL}/p-tn2.html"},
                   {"product_sku": "C", "url": f"{t.BASE_URL}/khac.html"}]
        got = t.map_targets(sources, products, items)
        self.assertEqual({k: v["maso"] for k, v in got.items()}, {"A": "tn1", "B": "tn2"})

    def test_phan_danh_muc(self):
        coarse = {"Linh Kiện Máy Tính": {"mainboard", "ram", "vga"}, "Laptop": {"laptop"}}
        lk = "Linh Kiện Máy Tính"
        self.assertEqual(t.classify(item("a", "Mainboard ASUS PRIME B760M-A (4 x DDR5/ RAM 192GB)", cat=lk), coarse), "mainboard")
        self.assertIsNone(t.classify(item("a", "Quạt tản nhiệt Xigmatek", cat=lk), coarse))
        self.assertIsNone(t.classify(
            item("a", "Tản nhiệt nước Cooler Master MasterLiquid Core LCD 4 360", cat=lk), {lk: {"monitor"}}))
        self.assertEqual(t.classify(item("a", "Màn hình LCD EDRA EGM25F180P", cat=lk), {lk: {"monitor"}}), "monitor")
        self.assertEqual(t.classify(item("a", "Laptop Dell 15 DC15250 (i7)"), coarse), "laptop")
        self.assertIsNone(t.classify(item("a", "Túi chống sốc Laptop Dell 15.6 inch"), coarse))

    def test_san_pham_moi(self):
        old = [{"sku": "OLD", "shop_sku": "tn68000", "category": "Laptop"}]
        coarse = {"Laptop": {"laptop"}}
        ten = "Laptop Dell 15 DC15250 {} (i7-1355U/ Ram 16GB)"
        items = {
            "tn68000": item("tn68000", ten.format("CPH990")),
            "tn68001": item("tn68001", ten.format("CPH991")),
            "tn68002": item("tn68002", ten.format("CPH992"), price="0"),  # Liên hệ
            "tn68003": item("tn68003", ten.format("CPH993")),  # đã ẩn trên web
            "tn50001": item("tn50001", ten.format("CPH994")),  # mã cũ
        }

        def page(slug):
            code = slug.removeprefix("p-")
            return None if code == "tn68003" else html(f'<div class="cr-review-star"><p>Mã <b>{code}</b></p></div>')

        got = t.new_products(items, old, coarse, page)
        self.assertEqual([(p["shop_sku"], p["category"], p["brand"]) for p, _ in got], [("tn68001", "Laptop", "Dell")])


if __name__ == "__main__":
    unittest.main()
