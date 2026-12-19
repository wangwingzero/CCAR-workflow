import unittest

from src.search_api import (
    SearchBannedError,
    SearchHit,
    SoGovSearch,
    classify_url,
    normalize_caac_url,
)


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    def __init__(self, response: _FakeResponse):
        self.response = response
        self.calls = 0

    def post(self, *args, **kwargs):
        self.calls += 1
        return self.response


class ClassifyUrlTests(unittest.TestCase):
    def test_new_column_codes_map_to_their_categories(self):
        cases = {
            "http://www.caac.gov.cn/XXGK/XXGK/DWGX/202611/t1.html": "16",
            "http://www.caac.gov.cn/XXGK/XXGK/GATSHHZ/202611/t1.html": "17",
            "http://www.caac.gov.cn/XXGK/XXGK/GJGY/202611/t1.html": "18",
            "http://www.caac.gov.cn/XXGK/XXGK/JYTNDF/202611/t1.html": "28",
            "http://www.caac.gov.cn/XXGK/XXGK/ZFWZNDBB/202611/t1.html": "29",
        }

        for url, expected in cases.items():
            self.assertEqual(expected, classify_url(url))

    def test_unknown_column_is_unclassified(self):
        self.assertEqual(
            "0",
            classify_url("http://www.caac.gov.cn/XXGK/XXGK/UNKNOWN/202611/t1.html"),
        )

    def test_all_new_xxgk_column_codes_map_to_categories(self):
        cases = {
            "tzgg": "9",
            "zcfb": "10",
            "zcjd": "11",
            "tjsj": "12",
            "flfg": "47",
            "mhgz": "13",
            "gfxwj": "14",
            "bzgf": "15",
            "dwgx": "16",
            "gathz": "17",
            "gjgy": "18",
            "rsxx": "19",
            "czxx": "20",
            "fzgh": "21",
            "zdxm": "22",
            "xzql": "23",
            "zfgw": "24",
            "jgzn": "25",
            "dwzc": "26",
            "zfdxal": "27",
            "jytadf": "28",
            "zfwzndbb": "29",
        }
        for code, expected in cases.items():
            url = f"https://www.caac.gov.cn/xxgk/fdzdgknr/{code}/202612/t20261201_1.html"
            self.assertEqual(expected, classify_url(url), msg=code)
            upper_url = f"http://caac.gov.cn/XXGK/FDZDGKNR/{code.upper()}/sub/202612/t1.html"
            self.assertEqual(expected, classify_url(upper_url), msg=code.upper())

    def test_new_xxgk_filters_regional_hosts_and_index_pages(self):
        self.assertEqual(
            "0",
            classify_url("https://xn.caac.gov.cn/xxgk/fdzdgknr/tzgg/202612/t1.html"),
        )
        self.assertEqual(
            "0",
            classify_url("https://hd.caac.gov.cn/xxgk/fdzdgknr/mhgz/202612/t1.html"),
        )
        self.assertEqual(
            "0",
            classify_url("https://zn.caac.gov.cn/xxgk/fdzdgknr/gfxwj/202612/t1.html"),
        )
        self.assertEqual(
            "0",
            classify_url("https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/index.html"),
        )
        self.assertEqual(
            "0",
            classify_url("https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/index.html?page=2"),
        )
        self.assertEqual(
            "0",
            classify_url("https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/"),
        )
        self.assertEqual(
            "0",
            classify_url("https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz"),
        )
        self.assertEqual(
            "0",
            classify_url("https://www.caac.gov.cn/xxgk/fdzdgknr/unknown/202612/t1.html"),
        )
        self.assertEqual(
            "13",
            classify_url("/xxgk/fdzdgknr/mhgz/202612/t1.html"),
        )


class NormalizeUrlTests(unittest.TestCase):
    def test_normalizes_new_xxgk_urls_to_https_www(self):
        expected = "https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/202612/t20261201_1.html"
        self.assertEqual(expected, normalize_caac_url("/xxgk/fdzdgknr/mhgz/202612/t20261201_1.html"))
        self.assertEqual(
            expected,
            normalize_caac_url("http://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/202612/t20261201_1.html"),
        )
        self.assertEqual(
            expected,
            normalize_caac_url("http://caac.gov.cn/xxgk/fdzdgknr/mhgz/202612/t20261201_1.html"),
        )
        self.assertEqual(
            expected,
            normalize_caac_url("https://caac.gov.cn/xxgk/fdzdgknr/mhgz/202612/t20261201_1.html"),
        )
        # 大写 path 仅统一 scheme+host，保留原始 path 大小写
        self.assertEqual(
            "https://www.caac.gov.cn/XXGK/FDZDGKNR/MHGZ/202612/t1.html",
            normalize_caac_url("http://caac.gov.cn/XXGK/FDZDGKNR/MHGZ/202612/t1.html"),
        )

    def test_keeps_legacy_xxgk_urls_on_http_www(self):
        expected = "http://www.caac.gov.cn/XXGK/XXGK/MHGZ/202607/t20260717_231321.html"
        self.assertEqual(expected, normalize_caac_url(expected))
        self.assertEqual(
            expected,
            normalize_caac_url("https://www.caac.gov.cn/XXGK/XXGK/MHGZ/202607/t20260717_231321.html"),
        )
        self.assertEqual(
            expected,
            normalize_caac_url("https://caac.gov.cn/XXGK/XXGK/MHGZ/202607/t20260717_231321.html"),
        )

    def test_preserves_other_hosts_and_empty_string(self):
        self.assertEqual("", normalize_caac_url(""))
        for url in (
            "https://xn.caac.gov.cn/xxgk/fdzdgknr/tzgg/202612/t1.html",
            "https://hd.caac.gov.cn/xxgk/fdzdgknr/tzgg/202612/t1.html",
            "https://zn.caac.gov.cn/xxgk/fdzdgknr/tzgg/202612/t1.html",
            "https://other.example/a/b.html",
        ):
            self.assertEqual(url, normalize_caac_url(url))


class SearchHitNormalizationTests(unittest.TestCase):
    def _search(self, docs: list[dict]) -> SoGovSearch:
        searcher = object.__new__(SoGovSearch)
        searcher._client = _FakeClient(_FakeResponse(200, {"ok": True, "resultDocs": docs}))
        searcher.request_count = 0
        searcher._last_request = 0.0
        searcher.min_delay = 0
        searcher.max_delay = 0
        return searcher

    def test_search_hit_category_id_defaults_empty(self):
        hit = SearchHit(title="t", url="u", doc_date="2026-12-01", site_name="", file_type="")
        self.assertEqual("", hit.category_id)
        hit_with_cat = SearchHit(
            title="t", url="u", doc_date="2026-12-01", site_name="", file_type="", category_id="13"
        )
        self.assertEqual("13", hit_with_cat.category_id)

    def test_all_search_methods_normalize_urls(self):
        docs = [
            {
                "data": {
                    "titleO": "规章",
                    "url": "http://caac.gov.cn/xxgk/fdzdgknr/mhgz/202612/t20261215_1.html",
                    "docDate": "2026-12-15",
                    "siteLabel": {"value": "中国民用航空局"},
                    "fileType": "",
                }
            }
        ]
        expected = "https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/202612/t20261215_1.html"

        self.assertEqual(expected, self._search(docs).fetch_keyword("规章", 7, max_pages=1)[0].url)
        self.assertEqual(
            expected,
            self._search(docs).fetch_keyword_wide("规章", cutoff="2026-12-01", max_pages=1)[0].url,
        )
        self.assertEqual(expected, self._search(docs).search_title("规章")[0].url)


class QueryBanDetectionTests(unittest.TestCase):
    def _search(self, response: _FakeResponse) -> SoGovSearch:
        searcher = object.__new__(SoGovSearch)
        searcher._client = _FakeClient(response)
        searcher.request_count = 0
        searcher._last_request = 0.0
        searcher.min_delay = 0
        searcher.max_delay = 0
        return searcher

    def test_http_403_raises_search_banned(self):
        with self.assertRaises(SearchBannedError):
            self._search(_FakeResponse(403))._query("kw", 1, 7)

    def test_http_429_raises_search_banned(self):
        with self.assertRaises(SearchBannedError):
            self._search(_FakeResponse(429))._query("kw", 1, 7)

    def test_ip_ban_code_raises_search_banned(self):
        response = _FakeResponse(200, {"ok": False, "code": -101, "msg": "banned"})
        with self.assertRaises(SearchBannedError):
            self._search(response)._query("kw", 1, 7)

    def test_other_api_error_is_not_treated_as_ban(self):
        response = _FakeResponse(200, {"ok": False, "code": 500, "msg": "oops"})
        with self.assertRaises(RuntimeError) as raised:
            self._search(response)._query("kw", 1, 7)
        self.assertNotIsInstance(raised.exception, SearchBannedError)

    def test_fetch_keyword_propagates_ban_instead_of_stopping_quietly(self):
        with self.assertRaises(SearchBannedError):
            self._search(_FakeResponse(403)).fetch_keyword("kw", 7, max_pages=1)


if __name__ == "__main__":
    unittest.main()
