import asyncio
import unittest
from unittest import mock

from scraper import sync_prices as sp

SHOP = "An Phát PC"


def source(i, shop=SHOP):
    return {"competitor": shop, "product_sku": f"S{i}", "url": f"https://x/{i}"}


def run_worker(n, outcome):
    """Chạy worker thật với _process_source giả; trả về (results, số link đã mở)."""
    opened = []

    async def fake(src, browser, contexts, dry, client, results):
        opened.append(src["product_sku"])
        reason = outcome(len(opened))
        if reason:
            sp._record_failure(results["failures"], src["competitor"], src["product_sku"], src["url"], reason)
        return not reason

    async def go():
        q = asyncio.Queue()
        for i in range(n):
            q.put_nowait(source(i))
        q.put_nowait(None)
        res = {"success": 0, "failed": 0, "failures": [], "by_competitor": {SHOP: {"success": 0, "failed": 0}}}
        await sp.worker(q, None, {}, True, None, res)
        await asyncio.wait_for(q.join(), 1)
        return res

    with mock.patch.object(sp, "_process_source", fake), mock.patch.object(sp, "_BLOCK_GUARD", sp.BlockGuard()), \
            mock.patch.object(sp, "CRAWL_DELAY_S", {}):
        return asyncio.run(go()), len(opened)


class BlockGuardTest(unittest.TestCase):
    def test_ngung_khi_bi_chan_lien_tiep(self):
        for reason in ("HTTP 403", "[NGHI BOT-BLOCK] Không tìm thấy giá trên trang (html=13509 ký tự)"):
            res, opened = run_worker(100, lambda k: reason)
            self.assertEqual(opened, sp.BLOCK_STOP_AFTER)
            self.assertEqual((res["failed"], len(res["failures"])), (100, 100))
            self.assertTrue(sp._low_success_competitors(res["by_competitor"]))  # job vẫn báo đỏ

    def test_khong_ngung_khi_van_doc_duoc_xen_ke(self):
        _, opened = run_worker(100, lambda k: None if k % 10 == 0 else "HTTP 403")
        self.assertEqual(opened, 100)

    def test_loi_khac_khong_tinh_la_bi_chan(self):
        _, opened = run_worker(60, lambda k: "HTTP 404 (sản phẩm đã gỡ?)")
        self.assertEqual(opened, 60)


class PaceTest(unittest.TestCase):
    def test_gian_cach_chung_cho_moi_worker(self):
        async def go():
            pacer, loop, at = sp._Pacer(), asyncio.get_running_loop(), []

            async def one(shop):
                await pacer.wait(shop)
                at.append((shop, loop.time()))

            start = loop.time()
            await asyncio.gather(one("A"), one("A"), one("A"), one("B"))
            return {s: [round(t - start, 2) for k, t in at if k == s] for s in "AB"}

        with mock.patch.object(sp, "CRAWL_DELAY_S", {"A": 0.1}):
            got = asyncio.run(go())
        self.assertLess(got["B"][0], 0.05)
        self.assertGreaterEqual(got["A"][2], 0.18)

    def test_uu_tien_link_cu_nhat(self):
        class Q:
            def __getattr__(self, _):
                return lambda *a, **k: self

            def execute(self):
                return mock.Mock(data=[{"sku": "S0", "scraped_at": "2026-12-29"}, {"sku": "S1", "scraped_at": "2026-12-27"}])

        with mock.patch.object(sp, "MAX_LINKS_PER_RUN", {SHOP: 2}):
            got = sp._oldest_first(Q(), [source(0), source(1), source(2), source(9, "GearVN")])
        self.assertEqual([s["product_sku"] for s in got], ["S9", "S2", "S1"])


if __name__ == "__main__":
    unittest.main()
