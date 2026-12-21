"""IDNA 域名入冊（Ed 12-21 裁定：中文域名要能入冊）。

登記端與比對端共用 host_to_ascii（單一來源，演算法不可能漂移）：
中文鍵正規化成 ACE 入冊、碰撞∕無效鍵載入即拒、比對端無法正規化＝未在册
（fail-closed，維持裁 (b) 的拒發語意）。純函数測＋policy.validate，無網路。

Run: python -m unittest discover -s tests -p 'test_idna_domains.py' -v
"""
import unittest

from egressd.core import _match_domain
from egressd.policy import PolicyError, host_to_ascii, validate


def base_policy(domains):
    return {"version": 1,
            "buckets": {"btest": {"rate_per_min": 60, "burst": 1}},
            "domains": domains}


def ace(host: str) -> str:
    got = host_to_ascii(host)
    assert got is not None
    return got


class HostToAscii(unittest.TestCase):
    def test_unicode_to_ace(self):
        got = host_to_ascii("政府計畫.tw")
        self.assertIsNotNone(got)
        self.assertEqual(got, "xn--mxtq1m56ocot.tw")
        self.assertTrue(got.isascii())

    def test_ascii_identity_and_normal_forms(self):
        self.assertEqual(host_to_ascii("WWW.Sinyi.com.TW."), "www.sinyi.com.tw")
        self.assertEqual(host_to_ascii("  xn--mxtq1m56ocot.tw "),
                         "xn--mxtq1m56ocot.tw")

    def test_ace_validation_rejects_garbage(self):
        # 尾點＝FQDN 正字（連多重尾點一并去），其餘非法標籤 fail-closed。
        self.assertEqual(host_to_ascii("tw.."), "tw")
        for bad in ("xn--!bad.tw", "xn--.tw", "a..tw", "", "  ", ".tw"):
            self.assertIsNone(host_to_ascii(bad), bad)


class Registration(unittest.TestCase):
    def test_unicode_key_registered_as_ace(self):
        pol = validate(base_policy({"政府計畫.tw": "btest",
                                    "*.台北.tw": "btest"}))
        self.assertIn("xn--mxtq1m56ocot.tw", pol["domains"])
        self.assertIn("*." + ace("台北.tw"), pol["domains"])

    def test_dual_form_registration_is_collision(self):
        with self.assertRaises(PolicyError):
            validate(base_policy({"政府計畫.tw": "btest",
                                  "xn--mxtq1m56ocot.tw": "btest"}))

    def test_invalid_key_fails_load(self):
        with self.assertRaises(PolicyError):
            validate(base_policy({"xn--!bad.tw": "btest"}))


class Matching(unittest.TestCase):
    def setUp(self):
        self.domains = validate(base_policy({"政府計畫.tw": "btest",
                                             "*.tw": "btest"}))["domains"]

    def test_both_forms_hit_same_bucket(self):
        self.assertEqual(_match_domain(self.domains, "政府計畫.tw"), "btest")
        self.assertEqual(_match_domain(self.domains, "xn--mxtq1m56ocot.tw"),
                         "btest")
        self.assertEqual(_match_domain(self.domains, "XN--MXTQ1M56OCOT.TW"),
                         "btest")

    def test_unmappable_host_is_unmapped(self):
        self.assertIsNone(_match_domain(self.domains, "xn--!bad.com"))
        self.assertIsNone(_match_domain(self.domains, ""))

    def test_ascii_behaviour_unchanged(self):
        d = validate(base_policy({"*.sinyi.com.tw": "btest"}))["domains"]
        self.assertEqual(_match_domain(d, "www.sinyi.com.tw"), "btest")
        self.assertIsNone(_match_domain(d, "evil.example"))


if __name__ == "__main__":
    unittest.main()
