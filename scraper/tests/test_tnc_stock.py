import unittest

from scraper import sync_tnc_stock as s


class TncStockTest(unittest.TestCase):
    def test_prefixes(self):
        self.assertEqual(s.prefixes({"tn64493", "tn64401", "tnd-123", "abc"}), ["abc", "tn644", "tnd-1"])

    def test_sweep_chi_lay_ma_can_va_ton_am_thanh_0(self):
        api = {"tn644": [{"maso": "TN64493", "tton": 5}, {"maso": "tn64401", "tton": -2}, {"maso": "tn64402", "tton": 9}]}
        self.assertEqual(s.sweep({"tn64493", "tn64401"}, api.__getitem__), {"tn64493": 5, "tn64401": 0})

    def test_sweep_chia_nho_khi_cham_tran(self):
        full = [{"maso": f"x{i}", "tton": 1} for i in range(s.API_LIMIT)]
        calls = []

        def fetch(kw):
            calls.append(kw)
            return [{"maso": "tnd4012", "tton": 3}] if kw == "tnd401" else full

        self.assertEqual(s.sweep({"tnd4012"}, fetch), {"tnd4012": 3})
        self.assertEqual(calls, ["tnd40", "tnd401"])

    def test_sweep_khong_lap_vo_han(self):
        full = [{"maso": f"x{i}", "tton": 1} for i in range(s.API_LIMIT)]
        self.assertEqual(s.sweep({"tnd4012"}, lambda kw: full), {})

    def test_thu_lai_roi_moi_bao_loi(self):
        class Client:
            n = 0

            def get(self, *a, **k):
                self.n += 1
                raise RuntimeError("rớt mạng")

        c, waits = Client(), []
        with self.assertRaises(RuntimeError):
            s.fetch_keyword(c, "tn644", sleep=waits.append)
        self.assertEqual((c.n, waits), (3, [3, 10]))


if __name__ == "__main__":
    unittest.main()
