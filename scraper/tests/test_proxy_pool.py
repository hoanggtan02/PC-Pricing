import json
import unittest

from scraper import proxy_pool as pp


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def make_pool(n=2):
    clock = FakeClock()
    proxies = [{"server": f"http://10.0.0.{i}:80"} for i in range(n)]
    return pp.ProxyPool(proxies, clock=clock), proxies, clock


class ProxyPoolTest(unittest.TestCase):
    def test_one_failure_does_not_remove_proxy(self):
        pool, proxies, _ = make_pool()
        pool.mark_dead(proxies[0])
        self.assertEqual(pool.current(), proxies[0])

    def test_benched_after_consecutive_failures(self):
        pool, proxies, _ = make_pool()
        for _ in range(pp.FAIL_THRESHOLD):
            pool.mark_dead(proxies[0])
        self.assertEqual(pool.current(), proxies[1])

    def test_success_resets_failure_count(self):
        pool, proxies, _ = make_pool()
        for _ in range(pp.FAIL_THRESHOLD - 1):
            pool.mark_dead(proxies[0])
        pool.mark_ok(proxies[0])
        pool.mark_dead(proxies[0])
        self.assertEqual(pool.current(), proxies[0])

    def test_benched_proxy_comes_back_after_cooldown(self):
        pool, proxies, clock = make_pool(1)
        for _ in range(pp.FAIL_THRESHOLD):
            pool.mark_dead(proxies[0])
        self.assertIsNone(pool.current())
        self.assertAlmostEqual(pool.seconds_until_revive(), pp.REVIVE_AFTER_S)
        clock.t += pp.REVIVE_AFTER_S
        self.assertEqual(pool.current(), proxies[0])

    def test_dead_for_good_after_max_revives(self):
        pool, proxies, clock = make_pool(1)
        for _ in range(pp.MAX_REVIVES + 1):
            for _ in range(pp.FAIL_THRESHOLD):
                pool.mark_dead(proxies[0])
            clock.t += pp.REVIVE_AFTER_S
            pool.current()
        self.assertIsNone(pool.current())
        self.assertIsNone(pool.seconds_until_revive())
        self.assertFalse(pool.has_live_proxy())

    def test_unknown_proxy_is_ignored(self):
        pool, proxies, _ = make_pool()
        pool.mark_dead({"server": "http://1.1.1.1:1"})
        pool.mark_ok(None)
        self.assertEqual(pool.current(), proxies[0])


class MonosansParserTest(unittest.TestCase):
    def test_keeps_only_vn_http_and_socks5(self):
        raw = json.dumps([
            {"protocol": "http", "host": "1.2.3.4", "port": 8080,
             "geolocation": {"country": {"iso_code": "VN"}}},
            {"protocol": "socks5", "host": "5.6.7.8", "port": 1080,
             "geolocation": {"country": {"iso_code": "VN"}}},
            {"protocol": "socks4", "host": "9.9.9.9", "port": 4145,
             "geolocation": {"country": {"iso_code": "VN"}}},
            {"protocol": "http", "host": "8.8.8.8", "port": 80,
             "geolocation": {"country": {"iso_code": "US"}}},
            {"protocol": "http", "host": "7.7.7.7", "port": 80, "geolocation": None},
        ])
        self.assertEqual(
            pp._parse_monosans_response(raw),
            [{"server": "http://1.2.3.4:8080"}, {"server": "socks5://5.6.7.8:1080"}],
        )

    def test_bad_json_returns_empty(self):
        self.assertEqual(pp._parse_monosans_response("not json"), [])
        self.assertEqual(pp._parse_monosans_response('{"a": 1}'), [])


class HealthCheckTest(unittest.TestCase):
    def test_returns_empty_instead_of_original_list(self):
        orig = pp._fetches_real_page
        pp._fetches_real_page = lambda p, url, timeout: False
        try:
            self.assertEqual(pp._health_check_proxies([{"server": "http://1.1.1.1:1"}]), [])
        finally:
            pp._fetches_real_page = orig

    def test_keeps_proxy_that_loads_any_test_page(self):
        orig = pp._fetches_real_page
        pp._fetches_real_page = lambda p, url, timeout: url == pp.HEALTH_TEST_URLS[-1]
        try:
            p = {"server": "http://1.1.1.1:1"}
            self.assertEqual(pp._health_check_proxies([p]), [p])
        finally:
            pp._fetches_real_page = orig


if __name__ == "__main__":
    unittest.main()
