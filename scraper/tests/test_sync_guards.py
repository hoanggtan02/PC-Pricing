import asyncio
import unittest
from unittest import mock

from scraper import sync_prices as sp


class LowSuccessTest(unittest.TestCase):
    def test_flags_shop_below_threshold(self):
        by = {"A": {"success": 0, "failed": 100}, "B": {"success": 90, "failed": 10}}
        self.assertEqual(sp._low_success_competitors(by), [("A", 0, 100)])

    def test_ignores_tiny_runs(self):
        by = {"A": {"success": 0, "failed": sp.MIN_SOURCES_TO_JUDGE - 1}}
        self.assertEqual(sp._low_success_competitors(by), [])

    def test_exactly_at_threshold_passes(self):
        by = {"A": {"success": 50, "failed": 50}}
        self.assertEqual(sp._low_success_competitors(by), [])


class FakeQuery:
    def __init__(self, data):
        self._data = data

    def select(self, *a, **k): return self
    def eq(self, *a, **k): return self
    def execute(self): return mock.Mock(data=self._data)


class FakeClient:
    def __init__(self, selves, zero_skus, fail=False):
        self.selves, self.zero_skus, self.fail = selves, zero_skus, fail
        self.rpc_calls = []

    def table(self, name):
        if self.fail:
            raise RuntimeError("boom")
        return FakeQuery([{"name": n} for n in self.selves])

    def rpc(self, fn, params):
        self.rpc_calls.append((fn, params))
        return FakeQuery(self.zero_skus)


SOURCES = [
    {"competitor": "TNC", "product_sku": "A"},
    {"competitor": "TNC", "product_sku": "B"},
    {"competitor": "GearVN", "product_sku": "A"},
]


class SkipZeroSelfTest(unittest.TestCase):
    def test_drops_only_self_zero_skus(self):
        out = sp._skip_recent_zero_self(FakeClient({"TNC"}, ["A"]), SOURCES)
        self.assertEqual(out, [SOURCES[1], SOURCES[2]])

    def test_no_self_competitor_in_run_skips_rpc(self):
        client = FakeClient({"TNC"}, ["A"])
        out = sp._skip_recent_zero_self(client, [SOURCES[2]])
        self.assertEqual(out, [SOURCES[2]])
        self.assertEqual(client.rpc_calls, [])

    def test_errors_keep_everything(self):
        self.assertEqual(sp._skip_recent_zero_self(FakeClient({"TNC"}, [], fail=True), SOURCES), SOURCES)

    def test_disabled_by_zero_hours(self):
        with mock.patch.object(sp, "ZERO_RECHECK_HOURS", 0):
            self.assertEqual(sp._skip_recent_zero_self(FakeClient({"TNC"}, ["A"]), SOURCES), SOURCES)


class WorkerGuardTest(unittest.TestCase):
    """Một source treo hoặc ném lỗi không được làm queue.join() chờ mãi."""

    def _run(self, behaviour):
        async def fake_process(source, *a, **k):
            return await behaviour(source)

        async def main():
            q = asyncio.Queue()
            for sku in ("hang", "boom", "ok"):
                await q.put({"competitor": "GearVN", "product_sku": sku, "url": "u"})
            await q.put(None)
            results = {"success": 0, "failed": 0, "failures": [],
                       "by_competitor": {"GearVN": {"success": 0, "failed": 0}}}
            with mock.patch.object(sp, "_process_source", fake_process), \
                 mock.patch.object(sp, "SOURCE_TIMEOUT_S", 0.2):
                await asyncio.wait_for(asyncio.gather(sp.worker(q, None, {}, True, None, results),
                                                      q.join()), timeout=5)
            return results

        return asyncio.run(main())

    def test_hang_and_crash_are_recorded_and_queue_finishes(self):
        async def behaviour(source):
            if source["product_sku"] == "hang":
                await asyncio.sleep(60)
            if source["product_sku"] == "boom":
                raise RuntimeError("Target page, context or browser has been closed")
            return True

        r = self._run(behaviour)
        self.assertEqual((r["success"], r["failed"]), (1, 2))
        reasons = sorted(f["reason"].split("]")[0] + "]" for f in r["failures"])
        self.assertEqual(reasons, ["[LỖI NỘI BỘ]", "[QUÁ GIỜ]"])


if __name__ == "__main__":
    unittest.main()
