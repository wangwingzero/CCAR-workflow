"""新版 jpaas 信息公开列表服务客户端的单元测试（全离线）。"""

import json
import unittest
from datetime import date as _DATE
from unittest import mock

from src.jpaas_api import (
    JPAAS_BASE_PARAMS,
    JPAAS_CATEGORY_KEYS,
    TAG_COMBINATION,
    TAG_REGULATION,
    JpaasItem,
    JpaasListFetcher,
    parse_combination_rows,
    parse_regulation_rows,
)


def _combo_html(*rows: str) -> str:
    return (
        "<div id='tree-ajax'><table class='doc-table'>"
        "<thead><tr><th>序号</th><th>名称</th><th>发文日期</th><th>文号</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></div>"
    )


def _combo_row(idx: int, title: str, href: str, pub_date: str, doc_number: str = "", include_doc_col: bool = True) -> str:
    doc_td = f"<td class='center'>{doc_number}</td>" if include_doc_col else ""
    return (
        f"<tr><td class='center'>{idx}</td>"
        f"<td><a href='{href}' target='_blank' title='{title}'>{title}</a></td>"
        f"<td class='center'>{pub_date}</td>{doc_td}</tr>"
    )


def _reg_html(*rows: str) -> str:
    return (
        "<table class='doc-table'>"
        "<thead><tr><th>序号</th><th>名称</th><th>CCAR部号</th><th>有效性</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )


def _reg_row(idx: int, title: str, href: str, ccar: str, validity: str) -> str:
    return (
        f"<tr><td class='center'>{idx}</td>"
        f"<td><a href='{href}' target='_blank' title='{title}'>{title}</a></td>"
        f"<td class='center'>{ccar}</td><td class='center'>{validity}</td></tr>"
    )


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []
        self.closed = False

    def get(self, url, params=None):
        call = {"url": url, "params": dict(params or {})}
        self.calls.append(call)
        return self.handler(call)

    def close(self):
        self.closed = True


class JpaasConstantsTests(unittest.TestCase):
    def test_base_params_keeps_official_bulidstatic_spelling(self):
        self.assertEqual("bulidstatic", JPAAS_BASE_PARAMS["parseType"])

    def test_covers_all_22_categories(self):
        self.assertEqual(22, len(JPAAS_CATEGORY_KEYS))
        self.assertEqual(("2", "25", "26"), JPAAS_CATEGORY_KEYS["10"])
        self.assertEqual(("5", "24"), JPAAS_CATEGORY_KEYS["47"])
        self.assertEqual(("9-5",), JPAAS_CATEGORY_KEYS["18"])
        self.assertEqual(("6",), JPAAS_CATEGORY_KEYS["13"])


class ParseRowsTests(unittest.TestCase):
    def test_parse_combination_rows_standard_4_cols_and_normalization(self):
        html = _combo_html(
            _combo_row(
                1,
                "民用航空器驾驶员学校合格审定规则",
                "/xxgk/fdzdgknr/mhgz/art/2026/art_1.html",
                "2026年12月16日",
                "交通运输部令2026年第27号",
            ),
            _combo_row(
                2,
                "民用航空器驾驶员学校合格审定规则",
                "http://caac.gov.cn/xxgk/fdzdgknr/mhgz/art/2026/art_1.html",
                "2026年12月16日",
                "重复链接应被忽略",
            ),
            _combo_row(
                3,
                "中国民航2026年10月份主要生产指标统计",
                "/cms_files/filemanager/2113174473/attach/202611/stat.pdf",
                "2026-11-21",
                "",
            ),
            "<tr><td class='center'>4</td><td><a href='/xxgk/fdzdgknr/mhgz/art/2.html'>  </a></td><td>2026-11-01</td><td></td></tr>",
        )

        items = parse_combination_rows(html, "13")

        self.assertEqual(2, len(items))
        self.assertEqual(
            "https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/art/2026/art_1.html",
            items[0].url,
        )
        self.assertEqual("2026-12-16", items[0].publish_date)
        self.assertEqual("交通运输部令2026年第27号", items[0].doc_number)
        self.assertEqual("13", items[0].category_id)
        self.assertEqual(
            "https://www.caac.gov.cn/cms_files/filemanager/2113174473/attach/202611/stat.pdf",
            items[1].url,
        )
        self.assertEqual("2026-11-21", items[1].publish_date)

    def test_parse_combination_rows_supports_3_cols_without_doc_number(self):
        html = (
            "<table><thead><tr><th>序号</th><th>名称</th><th>发文日期</th></tr></thead><tbody>"
            + _combo_row(
                1,
                "只有三列的公告",
                "/xxgk/fdzdgknr/tzgg/art/2026/art_9.html",
                "2026年12月17日",
                include_doc_col=False,
            )
            + "</tbody></table>"
        )

        items = parse_combination_rows(html, "9")

        self.assertEqual(1, len(items))
        self.assertEqual("只有三列的公告", items[0].title)
        self.assertEqual("2026-12-17", items[0].publish_date)
        self.assertEqual("", items[0].doc_number)
        self.assertEqual("9", items[0].category_id)

    def test_parse_combination_rows_handles_empty_or_invalid_html(self):
        self.assertEqual([], parse_combination_rows("", "9"))
        self.assertEqual([], parse_combination_rows("<html><body>无表格</body></html>", "9"))

    def test_parse_regulation_rows(self):
        html = _reg_html(
            _reg_row(
                1,
                "民用航空器驾驶员学校合格审定规则",
                "/xxgk/fdzdgknr/mhgz/art/2026/art_1.html",
                "CCAR-141-R4",
                "有效",
            ),
            _reg_row(
                2,
                "重复规章",
                "http://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/art/2026/art_1.html",
                "CCAR-141-R3",
                "历史版本",
            ),
        )

        items = parse_regulation_rows(html)

        self.assertEqual(1, len(items))
        self.assertEqual("CCAR-141-R4", items[0].doc_number)
        self.assertEqual("有效", items[0].validity)
        self.assertEqual("13", items[0].category_id)
        self.assertEqual(
            "https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/art/2026/art_1.html",
            items[0].url,
        )


class JpaasFetcherTests(unittest.TestCase):
    def _ok(self, html: str) -> _FakeResponse:
        return _FakeResponse(200, {"success": True, "data": {"html": html}})

    def test_unknown_category_returns_empty_without_request(self):
        client = _FakeClient(lambda call: self._ok(""))
        with JpaasListFetcher(min_delay=0, max_delay=0, client=client) as fetcher:
            self.assertEqual([], fetcher.fetch_recent("999", days=7))
            self.assertEqual([], fetcher.fetch_all_items("999"))
        self.assertEqual([], client.calls)
        self.assertTrue(client.closed)

    def test_fetch_unit_html_errors_raise_runtime_error(self):
        for bad_resp in (
            _FakeResponse(502, {}),
            _FakeResponse(200, {"success": False, "message": "bad param"}),
            _FakeResponse(200, {"success": True, "data": {}}),
        ):
            client = _FakeClient(lambda call, resp=bad_resp: resp)
            fetcher = JpaasListFetcher(min_delay=0, max_delay=0, client=client)
            with self.assertRaises(RuntimeError):
                fetcher._fetch_unit_html(TAG_COMBINATION, {"pageNo": 1})

    def test_fetch_recent_filters_window_and_merges_multi_keys(self):
        def handler(call):
            param = json.loads(call["params"]["paramJson"])
            search = json.loads(param["search"])
            self.assertEqual("bulidstatic", call["params"]["parseType"])
            self.assertEqual(TAG_COMBINATION, call["params"]["tagId"])
            self.assertEqual("xxgk_combination", search["xxgkType"])
            key = search["xxgkId"]
            if key == "2":
                return self._ok(
                    _combo_html(
                        _combo_row(1, "政策A", "/xxgk/fdzdgknr/zcfb/art/a.html", "2026年12月15日", "民航发1号"),
                        _combo_row(2, "过期政策", "/xxgk/fdzdgknr/zcfb/art/old.html", "2025年01月01日", "旧"),
                    )
                )
            if key == "25":
                return self._ok(
                    _combo_html(
                        _combo_row(1, "政策A", "/xxgk/fdzdgknr/zcfb/art/a.html", "2026年12月15日", "民航发1号"),
                        _combo_row(2, "政策B", "/xxgk/fdzdgknr/zcfb/art/b.html", "2026年12月18日", "民航发2号"),
                    )
                )
            return self._ok(_combo_html())

        client = _FakeClient(handler)
        fetcher = JpaasListFetcher(min_delay=0, max_delay=0, client=client)
        with mock.patch("src.jpaas_api._today", return_value=_DATE(2026, 12, 19)):
            items = fetcher.fetch_recent("10", days=14, page_size=20)

        self.assertEqual(["政策B", "政策A"], [item.title for item in items])
        self.assertEqual(3, len(client.calls))

    def test_fetch_recent_stops_after_second_page_for_undated_rows(self):
        def handler(call):
            param = json.loads(call["params"]["paramJson"])
            page = param["pageNo"]
            rows = [
                _combo_row(i, f"无日期{page}-{i}", f"/xxgk/fdzdgknr/tzgg/art/p{page}_{i}.html", "")
                for i in range(1, 21)
            ]
            return self._ok(_combo_html(*rows))

        client = _FakeClient(handler)
        fetcher = JpaasListFetcher(min_delay=0, max_delay=0, client=client)
        items = fetcher.fetch_recent("9", days=14, page_size=20, max_pages=5)

        self.assertEqual(2, len(client.calls))
        self.assertEqual(40, len(items))

    def test_fetch_unit_html_retries_transient_transport_error(self):
        import httpx

        calls = {"n": 0}

        def handler(call):
            calls["n"] += 1
            if calls["n"] == 1:
                raise httpx.RemoteProtocolError("Server disconnected")
            return self._ok(
                _combo_html(
                    _combo_row(1, "标题A", "/xxgk/fdzdgknr/tzgg/art/1.html", "2026年12月18日")
                )
            )

        client = _FakeClient(handler)
        fetcher = JpaasListFetcher(min_delay=0, max_delay=0, client=client)
        with mock.patch("src.jpaas_api.time.sleep"):
            html = fetcher._fetch_unit_html(TAG_COMBINATION, {"pageNo": 1, "pageSize": 20, "search": "{}"})

        self.assertEqual(2, calls["n"])
        self.assertIn("标题A", html)

    def test_fetch_recent_category_13_merges_ccar_and_validity(self):
        def handler(call):
            tag = call["params"]["tagId"]
            if tag == TAG_COMBINATION:
                return self._ok(
                    _combo_html(
                        _combo_row(
                            1,
                            "民用航空器驾驶员学校合格审定规则",
                            "/xxgk/fdzdgknr/mhgz/art/2026/art_1.html",
                            "2026年12月16日",
                            "交通运输部令2026年第27号",
                        )
                    )
                )
            self.assertEqual(TAG_REGULATION, tag)
            return self._ok(
                _reg_html(
                    _reg_row(
                        1,
                        "民用航空器驾驶员学校合格审定规则",
                        "/xxgk/fdzdgknr/mhgz/art/2026/art_1.html",
                        "CCAR-141-R4",
                        "有效",
                    )
                )
            )

        client = _FakeClient(handler)
        fetcher = JpaasListFetcher(min_delay=0, max_delay=0, client=client)
        with mock.patch("src.jpaas_api._today", return_value=_DATE(2026, 12, 19)):
            items = fetcher.fetch_recent("13", days=30, page_size=20)

        self.assertEqual(1, len(items))
        self.assertEqual("CCAR-141-R4", items[0].doc_number)
        self.assertEqual("有效", items[0].validity)
        self.assertEqual("2026-12-16", items[0].publish_date)

    def test_fetch_recent_category_13_keeps_items_when_reg_list_fails(self):
        def handler(call):
            if call["params"]["tagId"] == TAG_COMBINATION:
                return self._ok(
                    _combo_html(
                        _combo_row(
                            1,
                            "规章甲",
                            "/xxgk/fdzdgknr/mhgz/art/2026/art_1.html",
                            "2026年12月16日",
                            "交通运输部令2026年第27号",
                        )
                    )
                )
            return _FakeResponse(503, {})

        client = _FakeClient(handler)
        fetcher = JpaasListFetcher(min_delay=0, max_delay=0, client=client)
        with mock.patch("src.jpaas_api._today", return_value=_DATE(2026, 12, 19)):
            items = fetcher.fetch_recent("13", days=30, page_size=20)

        self.assertEqual(1, len(items))
        self.assertEqual("交通运输部令2026年第27号", items[0].doc_number)

    def test_fetch_all_items_does_not_stop_on_99_rows_for_page_size_100(self):
        combo_p1 = _combo_html(
            *[
                _combo_row(i, f"规章{i}", f"/xxgk/fdzdgknr/mhgz/art/2026/art_{i}.html", "2026年12月01日")
                for i in range(1, 100)  # 实测 99 行
            ]
        )
        combo_p2 = _combo_html(
            _combo_row(100, "规章100", "/xxgk/fdzdgknr/mhgz/art/2026/art_100.html", "2026年11月01日")
        )
        reg_p1 = _reg_html(
            *[
                _reg_row(i, f"规章{i}", f"/xxgk/fdzdgknr/mhgz/art/2026/art_{i}.html", f"CCAR-{i}", "有效")
                for i in range(1, 100)
            ]
        )
        reg_p2 = _reg_html(
            _reg_row(100, "规章100", "/xxgk/fdzdgknr/mhgz/art/2026/art_100.html", "CCAR-100", "历史版本")
        )

        def handler(call):
            tag = call["params"]["tagId"]
            page = json.loads(call["params"]["paramJson"])["pageNo"]
            if tag == TAG_COMBINATION:
                return self._ok({1: combo_p1, 2: combo_p2}.get(page, _combo_html()))
            return self._ok({1: reg_p1, 2: reg_p2}.get(page, _reg_html()))

        client = _FakeClient(handler)
        fetcher = JpaasListFetcher(min_delay=0, max_delay=0, client=client)
        items = fetcher.fetch_all_items("13", page_size=100, max_pages=10)

        self.assertEqual(100, len(items))
        by_title = {item.title: item for item in items}
        self.assertEqual("CCAR-1", by_title["规章1"].doc_number)
        self.assertEqual("CCAR-100", by_title["规章100"].doc_number)
        self.assertEqual("历史版本", by_title["规章100"].validity)
        combo_pages = [
            json.loads(c["params"]["paramJson"])["pageNo"]
            for c in client.calls
            if c["params"]["tagId"] == TAG_COMBINATION
        ]
        self.assertEqual([1, 2, 3], combo_pages)


class JpaasItemTests(unittest.TestCase):
    def test_defaults(self):
        item = JpaasItem(title="t", url="u")
        self.assertEqual("", item.publish_date)
        self.assertEqual("", item.doc_number)
        self.assertEqual("", item.validity)
        self.assertEqual("", item.office_unit)
        self.assertEqual("", item.category_id)


if __name__ == "__main__":
    unittest.main()
