import unittest

from scraper.pc_builds import PcConfig, best_match, compare, parse_config


class ParseConfigTest(unittest.TestCase):
    def check(self, title, key):
        self.assertEqual(parse_config(title).key, key, title)

    def test_gpu_variants(self):
        # "S" = SUPER; "VGA A1000" là card workstation, không phải RTX 1000; "VGA 4GB" = có card, không ghi model
        self.check("Máy bộ TNC x MSI DRAGON LEGEND (i9 14900KF/ Ram 32GB/ SSD 500 GB/ RTX 4070S 12GB/ 3Y)",
                   "i9-14900kf|32|512|rtx4070super|dos")
        self.check("PC GAMING PCAP EVO GM ADVANCED GTX 1660S 6GB / AMD Ryzen 5 5500 / RAM 16GB / SSD 256GB / FreeDOS",
                   "r5-5500|16|256|gtx1660super|dos")
        self.check("Máy bộ TNC Workstation 14700F (I7 14700F/ Ram 16GB/ SSD 500GB/ VGA A1000 8GB)",
                   "i7-14700f|16|512|a1000|dos")
        self.check("Máy bộ TNC Workstation AI (Ryzen 9 9900X/ Ram 64GB/ SSD 1TB/ VGA 4500 ADA 24GB ECC)",
                   "r9-9900x|64|1024|rtx4500ada|dos")
        self.check("Máy bộ TNC I5412F (I5 12400F/ Ram 8GB/ SSD 500GB/ VGA 4GB)", "i5-12400f|8|512|vga|dos")

    def test_mini_pc_and_ssd_without_unit(self):
        self.check("Máy bộ TNC Mini PC MPCN97R8S256 (N97/ Ram 8GB/ SSD 256GB)", "n97|8|256|-|dos")
        self.check("Máy bộ TNC x Gigabyte AORUS ELITE (i7-14700KF/ Ram 16GB/ SSD 500/ VGA 5070 12GB OC)",
                   "i7-14700kf|16|512|rtx5070|dos")

    def test_ssd_ignores_small_numbers(self):
        # mô tả có "16GB PCIe" không được hiểu là SSD 16GB
        self.check("HHPC ULTRA 7 270K | 32G DDR5 | RTX 5070 12GB / Bus 16GB PCIe / SSD 1TB NVMe",
                   "u7-270k|32|1024|rtx5070|dos")

    def test_tnc_titles(self):
        self.check("Máy bộ TNC Văn Phòng I510400-16G-1T-W11H (I5 10400/ Ram 16GB/ SSD 1TB/ Windows 11 Home)",
                   "i5-10400|16|1024|-|win")
        self.check("Máy bộ TNC Văn Phòng I3114 (I3 14100/ Ram 8GB/ SSD 500GB)", "i3-14100|8|512|-|dos")
        self.check("Máy bộ TNC Gaming 14700F (I7 14700F/ Ram 16GB/ SSD 500GB/ VGA 3060 12GB OC)",
                   "i7-14700f|16|512|rtx3060|dos")
        self.check("Máy bộ TNC Gaming U7265KFR32S1TV5070T (Ultra 7 265KF/ Ram 32GB/ SSD 1TB/ VGA 5070 Ti 16GB OC)",
                   "u7-265kf|32|1024|rtx5070ti|dos")
        self.check("Máy bộ TNC Workstation 12400F (I5 12400F/ Ram 32GB/ SSD 1TB/ VGA T400 4GB)",
                   "i5-12400f|32|1024|t400|dos")
        self.check("Máy bộ TNC Văn Phòng (Ryzen 3 3200G/ Ram 8GB/ SSD 256GB)", "r3-3200g|8|256|-|dos")

    def test_phongvu_titles(self):
        self.check("PC PV Home Office MT I50249 (i5-14400/ 1 x 16GB/ 1TB SSD/ Free DOS)", "i5-14400|16|1024|-|dos")
        self.check("PC PV Pro Office MT A50257 (AMD Ryzen™ 5 3400G/ 1 x 16GB/ 256GB SSD/ Free DOS)",
                   "r5-3400g|16|256|-|dos")
        self.check("PC PV Gaming Apollo TM032 (AMD Ryzen 5 7500F/ GeForce RTX 3050/ 1 x 16GB/ 1TB SSD/ Free DOS)",
                   "r5-7500f|16|1024|rtx3050|dos")
        self.check("PC PV Pro Office MT A50256 (AMD Ryzen 5 5500/ Radeon RX 6500 XT/ 1 x 16GB/ 512GB SSD/ Free DOS)",
                   "r5-5500|16|512|rx6500xt|dos")

    def test_x3d_cpus(self):
        self.check("PC PV Gaming Hera H018 (AMD Ryzen™ 7 7800X3D/ GeForce RTX 5070Ti/ 2 x 16GB/ 1TB SSD/ Free DOS)",
                   "r7-7800x3d|32|1024|rtx5070ti|dos")
        self.check("PC PV Gaming Hera TH023 (AMD Ryzen™ 9 9950X3D2/ GeForce RTX 5090/ 2 x 32GB/ 1TB SSD/ Free DOS)",
                   "r9-9950x3d2|64|1024|rtx5090|dos")

    def test_hdd_only_is_incomplete(self):
        self.assertFalse(parse_config("Máy bộ TNC Văn Phòng I5412 (I5 12400/ Ram 16GB/ HDD 1TB)").complete)


class CompareTest(unittest.TestCase):
    a = PcConfig("i5-14400", 16, 512, None, True)

    def test_levels(self):
        self.assertEqual(compare(self.a, PcConfig("i5-14400", 16, 512, None, True)).level, "exact")
        near = compare(self.a, PcConfig("i5-14400", 16, 512, None, False))
        self.assertEqual((near.level, near.diffs), ("near", ["TNC có Windows"]))
        self.assertEqual(compare(self.a, PcConfig("i5-12400", 16, 512, None, True)).level, "segment")
        self.assertIsNone(compare(self.a, PcConfig("i5-12400", 16, 512, "rtx3050", True)))
        self.assertIsNone(compare(self.a, PcConfig("i7-14700", 16, 512, None, True)))

    def test_best_match_prefers_fewer_diffs(self):
        cands = [{"config": PcConfig("i5-14400", 8, 256, None, False), "price": 9e6},
                 {"config": PcConfig("i5-14400", 16, 512, None, False), "price": 12e6}]
        m, c = best_match(self.a, cands)
        self.assertEqual(c["price"], 12e6)


class AnPhatListTest(unittest.TestCase):
    HTML = """
<div class='p-item js-p-item  js-p-item' data-id="57628">
    <a href="/pc-van-phong-pcap-evo-office-pro-o226.html" class="p-img"><img alt="x"/></a>
    <div class="p-text">
        <a href="/pc-van-phong-pcap-evo-office-pro-o226.html" class="p-name"> <h3>PC Văn Phòng PCAP EVO Office PRO O226 / Intel Core i5 14400 / RAM 8GB / SSD 256GB / WINDOWS 11 HOME</h3> </a>
        <del class="p-old-price"> 16.000.000 đ </del>
        <span class="p-price">
                12.590.000 đ
        </span>
    </div>
</div>
<div class='p-item js-p-item' data-id="52306">
    <div class="p-text">
        <a href="/pc-gaming-x.html" class="p-name"> <h3>PC GAMING PCAP EVO GM PERFORMANCE RTX 5060 8GB / AMD Ryzen R5 7500F / RAM 16GB / SSD 512GB / FreeDOS</h3> </a>
        <span class="p-price"> Liên hệ </span>
    </div>
</div>
"""

    def test_parse(self):
        from scraper.sync_pc_builds import parse_anphat_list
        rows = parse_anphat_list(self.HTML)
        self.assertEqual([r["shop_id"] for r in rows], ["57628", "52306"])
        self.assertEqual(rows[0]["price"], 12590000)
        self.assertEqual(rows[0]["url"], "https://www.anphatpc.com.vn/pc-van-phong-pcap-evo-office-pro-o226.html")
        self.assertEqual(rows[0]["config"].key, "i5-14400|8|256|-|win")
        self.assertIsNone(rows[1]["price"])
        self.assertEqual(rows[1]["config"].key, "r5-7500f|16|512|rtx5060|dos")


class HoangHaTest(unittest.TestCase):
    def test_ssd_from_page_skips_menu(self):
        from scraper.sync_pc_builds import hoangha_ssd_from_page
        page = """<ul><li>Ổ Cứng SSD</li><li>SSD Samsung</li></ul>
        <div>CPU : AMD RYZEN 7 7800X3D</div><div>RAM : DDR5 32GB</div>
        <h3>Ổ SSD</h3><p>, HDD: SSD TeamGroup G50 512GB M.2 PCIe Gen4 x4</p>
        <div>Đánh giá và bình luận</div><div>SSD Samsung 990 Pro 2TB</div>"""
        self.assertEqual(hoangha_ssd_from_page(page), 512)

    def test_ssd_from_heading_then_next_line(self):
        from scraper.sync_pc_builds import hoangha_ssd_from_page
        page = """<div>CPU: AMD RYZEN 9 9950X</div><p>hỗ trợ SSD Gen5, USB4 40Gbps</p>
        <h3>Ổ SSD</h3><p>990 Pro 1TB PCIe NVMe 4.0x4</p><div>Đánh giá và bình luận</div>"""
        self.assertEqual(hoangha_ssd_from_page(page), 1024)

    def test_names(self):
        self.assertEqual(parse_config("HHPC CORE i5 12400F | 16G | NVIDIA RTX 3050 6G / SSD 512GB").key,
                         "i5-12400f|16|512|rtx3050|dos")
        self.assertEqual(parse_config("HH AI PC ULTRA 9 285K | 64GB DDR5 | NVIDIA RTX PRO 4000 BLACKWELL 24G / SSD 1TB").key,
                         "u9-285k|64|1024|rtxpro4000|dos")


if __name__ == "__main__":
    unittest.main()
