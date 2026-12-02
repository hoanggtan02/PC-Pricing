import os
import unittest
from unittest import mock

from scraper import vn_relay


class RelayHostTest(unittest.TestCase):
    def test_allowed_hosts_and_subdomains(self):
        for url in ("https://fptshop.com.vn/x", "https://www.phucanh.vn/a.html", "https://www.thegioididong.com/l",
                    "https://phongvu.vn/p", "https://www.ankhang.vn/v.html"):
            self.assertTrue(vn_relay.is_relay_host(url), url)

    def test_other_hosts_go_direct(self):
        for url in ("https://cdn.tgdd.vn/a.js", "https://evilphongvu.vn/", "https://phongvu.vn.evil.com/",
                    "https://www.google.com/"):
            self.assertFalse(vn_relay.is_relay_host(url), url)

    def test_enabled_needs_url_and_key(self):
        with mock.patch.dict(os.environ, {"VN_RELAY_URL": "https://x/vn-relay.php", "VN_RELAY_KEY": ""}):
            self.assertFalse(vn_relay.enabled())
        with mock.patch.dict(os.environ, {"VN_RELAY_URL": "https://x/vn-relay.php", "VN_RELAY_KEY": "k"}):
            self.assertTrue(vn_relay.enabled())


if __name__ == "__main__":
    unittest.main()
