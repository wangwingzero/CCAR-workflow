"""新版 jpaas 信息公开列表服务客户端的单元测试（全离线）。"""

import json
import unittest
from datetime import date as _DATE
from unittest import mock

from src.jpaas_api import (
    DEFAULT_PAGE_ID,
    DEFAULT_REFERER,
    JPAAS_BASE_PARAMS,
    JPAAS_CATEGORY_KEYS,
    TAG_COMBINATION,
    TAG_COMBINATION_TREE,
    TAG_POLICY_TREE,
    TAG_REGULATION,
    XXGK_INDEX_URL,
    CrawlHealthReport,
    HealthIssue,
    JpaasItem,
    JpaasListFetcher,
    extract_page_id_from_xxgk_html,
    parse_combination_rows,
    parse_regulation_rows,
    parse_sidebar_tree,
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
    def __init__(self, status_code: int = 200, payload=None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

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

    def test_default_page_id_and_referer(self):
        self.assertEqual("DOezZMFu10VTHYdG98M94", DEFAULT_PAGE_ID)
        self.assertEqual(DEFAULT_PAGE_ID, JPAAS_BASE_PARAMS["pageId"])
        self.assertEqual(XXGK_INDEX_URL, DEFAULT_REFERER)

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


def _tree_html(nodes: list[dict]) -> str:
    encoded = json.dumps(nodes, ensure_ascii=False).replace('"', "#")
    return f"<script>var treeStr = '{encoded}';</script>"


class HealthModelsAndParsersTests(unittest.TestCase):
    def test_crawl_health_report_dedup_and_to_dict(self):
        report = CrawlHealthReport(checked_categories=["13", "14"])
        issue = HealthIssue("error", "list_empty_raw", "13", "民航规章", "空表", "raw=0")
        report.add_issue(issue)
        report.add_issue(issue)
        report.add_issue(HealthIssue("warning", "page_id_drifted", "", "核心栏目接口", "漂移", "new"))

        self.assertTrue(report.has_errors)
        self.assertTrue(report.has_warnings)
        self.assertTrue(report.has_issues)
        self.assertEqual(1, len(report.errors))
        self.assertEqual(1, len(report.warnings))

        data = report.to_dict()
        self.assertTrue(data["checked_at"].endswith("+08:00"))
        self.assertEqual(["13", "14"], data["checked_categories"])
        self.assertEqual(1, data["error_count"])
        self.assertEqual(1, data["warning_count"])
        self.assertEqual("list_empty_raw", data["errors"][0]["code"])
        self.assertEqual("page_id_drifted", data["warnings"][0]["code"])

    def test_extract_page_id_prefers_combination_or_regulation_block(self):
        html = (
            '<div queryData="tagId=\'其他\',pageId=\'OTHER123456\'"></div>'
            '<div queryData="{&quot;tagId&quot;:&quot;组配分类list&quot;,&quot;pageId&quot;:&quot;NEWPAGE987654&quot;}"></div>'
        )
        self.assertEqual("NEWPAGE987654", extract_page_id_from_xxgk_html(html))

        html_reg = '<div queryData="tagId=民航规章_list; pageId=\'REGPAGE111\'"></div>'
        self.assertEqual("REGPAGE111", extract_page_id_from_xxgk_html(html_reg))

        html_hex = '<div queryData="{&#x22;tagId&#x22;:&#x22;组配分类list&#x22;,&#x22;subpageId&#x22;:&#x22;WRONG&#x22;,&#x22;pageId&#x22;:&#x22;HEXPAGE333&#x22;}"></div>'
        self.assertEqual("HEXPAGE333", extract_page_id_from_xxgk_html(html_hex))
        self.assertEqual("", extract_page_id_from_xxgk_html('<div queryData="subpageId=\'WRONG\'"></div>'))
        self.assertEqual("", extract_page_id_from_xxgk_html(None))

        html_fallback = '<div queryData="{\'pageId\': \'FALLBACK222\'}"></div>'
        self.assertEqual("FALLBACK222", extract_page_id_from_xxgk_html(html_fallback))
        self.assertEqual("", extract_page_id_from_xxgk_html("<html>no queryData</html>"))
        self.assertEqual("", extract_page_id_from_xxgk_html(""))

    def test_parse_sidebar_tree_nested_and_invalid(self):
        html = _tree_html(
            [
                {
                    "key": "0",
                    "title": "根目录",
                    "infoNum": 999,
                    "enable": True,
                    "children": [
                        {"key": "6", "title": "民航规章", "infoNum": 120, "enable": True},
                        {"key": "7", "title": "规范性文件", "infoNum": "bad", "enable": False},
                        {"key": "8", "title": "标准规范", "infoNum": 45, "enable": True},
                    ],
                }
            ]
        )
        nodes = parse_sidebar_tree(html)
        self.assertNotIn("0", nodes)
        self.assertEqual({"title": "民航规章", "infoNum": 120, "enable": True}, nodes["6"])
        self.assertEqual({"title": "规范性文件", "infoNum": 0, "enable": False}, nodes["7"])
        self.assertEqual({"title": "标准规范", "infoNum": 45, "enable": True}, nodes["8"])
        self.assertEqual({}, parse_sidebar_tree(""))
        self.assertEqual({}, parse_sidebar_tree("<script>var treeStr = '{broken#';</script>"))

        std_json_with_hash = (
            '<script>var treeStr = \'[{"key": "6", "title": "规章#A", "url": "#top", '
            '"infoNum": Infinity, "enable": "false"}]\';</script>'
        )
        std_nodes = parse_sidebar_tree(std_json_with_hash)
        self.assertEqual({"title": "规章#A", "infoNum": 0, "enable": False}, std_nodes["6"])


class JpaasSelfHealAndHealthTests(unittest.TestCase):
    def _ok(self, html: str) -> _FakeResponse:
        return _FakeResponse(200, {"success": True, "data": {"html": html}})

    def _index_html(self, page_id: str) -> str:
        return f'<div queryData="tagId=\'组配分类list\', pageId=\'{page_id}\'"></div>'

    def test_page_id_error_self_heals_once(self):
        new_pid = "HealedPageId999"

        def handler(call):
            if call["url"] == XXGK_INDEX_URL:
                return _FakeResponse(200, text=self._index_html(new_pid))
            if call["params"]["pageId"] == DEFAULT_PAGE_ID:
                return _FakeResponse(200, {"success": False, "message": "pageId expired"})
            self.assertEqual(new_pid, call["params"]["pageId"])
            return self._ok(_combo_html(_combo_row(1, "已恢复", "/xxgk/a.html", "2026年12月18日")))

        client = _FakeClient(handler)
        fetcher = JpaasListFetcher(min_delay=0, max_delay=0, client=client)
        html = fetcher._fetch_unit_html(TAG_COMBINATION, {"pageNo": 1, "pageSize": 20})

        self.assertIn("已恢复", html)
        self.assertTrue(fetcher._page_id_refreshed)
        self.assertEqual(new_pid, fetcher.page_id)
        self.assertEqual(1, sum(1 for c in client.calls if c["url"] == XXGK_INDEX_URL))

    def test_first_page_empty_table_self_heals_once_for_core_category(self):
        new_pid = "HealedEmptyPid888"

        def handler(call):
            if call["url"] == XXGK_INDEX_URL:
                return _FakeResponse(200, text=self._index_html(new_pid))
            if call["params"]["pageId"] == DEFAULT_PAGE_ID:
                return self._ok(_combo_html())
            return self._ok(_combo_html(_combo_row(1, "规范文件A", "/xxgk/gf.html", "2026年12月18日", "民航发1号")))

        client = _FakeClient(handler)
        fetcher = JpaasListFetcher(min_delay=0, max_delay=0, client=client)
        with mock.patch("src.jpaas_api._today", return_value=_DATE(2026, 12, 19)):
            items = fetcher.fetch_recent("14", days=30, page_size=20)

        self.assertEqual(["规范文件A"], [item.title for item in items])
        self.assertEqual(1, fetcher.last_raw_counts["14"])
        self.assertTrue(fetcher._page_id_refreshed)
        self.assertEqual(new_pid, fetcher.page_id)

    def test_self_heal_failure_does_not_loop_and_preserves_original_error(self):
        import httpx

        def handler(call):
            if call["url"] == XXGK_INDEX_URL:
                raise httpx.ConnectError("index unreachable")
            return _FakeResponse(500, {})

        client = _FakeClient(handler)
        fetcher = JpaasListFetcher(min_delay=0, max_delay=0, client=client)
        with mock.patch("src.jpaas_api.time.sleep"):
            with self.assertRaises(RuntimeError) as ctx:
                fetcher._fetch_unit_html(TAG_COMBINATION, {"pageNo": 1})
        self.assertIn("HTTP 500", str(ctx.exception))
        self.assertFalse(fetcher._page_id_refreshed)
        self.assertEqual(2, sum(1 for c in client.calls if c["url"] == XXGK_INDEX_URL))

    def test_signal_a_off_season_old_rows_trigger_reg_probe_without_empty_raw(self):
        def handler(call):
            if call["params"]["tagId"] == TAG_COMBINATION:
                return self._ok(
                    _combo_html(
                        _combo_row(1, "旧规章", "/xxgk/old.html", "2025年01月01日", "部令旧")
                    )
                )
            param = json.loads(call["params"]["paramJson"])
            self.assertEqual(1, param["pageNo"])
            self.assertEqual(5, param["pageSize"])
            return self._ok(_reg_html(_reg_row(1, "旧规章", "/xxgk/old.html", "CCAR-91-R4", "有效")))

        client = _FakeClient(handler)
        fetcher = JpaasListFetcher(min_delay=0, max_delay=0, client=client)
        with mock.patch("src.jpaas_api._today", return_value=_DATE(2026, 12, 19)):
            items = fetcher.fetch_recent("13", days=30, page_size=20)

        self.assertEqual([], items)
        self.assertEqual(1, fetcher.last_raw_counts["13"])
        self.assertTrue(fetcher.last_reg_list_ok)
        self.assertEqual(1, fetcher.last_reg_list_rows)
        self.assertEqual("", fetcher.last_reg_list_error)

    def test_signal_a_empty_raw_and_reg_list_failures(self):
        empty_client = _FakeClient(
            lambda call: _FakeResponse(200, text="<html></html>")
            if call["url"] == XXGK_INDEX_URL
            else self._ok(_combo_html())
        )
        fetcher = JpaasListFetcher(min_delay=0, max_delay=0, client=empty_client)
        self.assertEqual([], fetcher.fetch_recent("15", days=30))
        self.assertEqual(0, fetcher.last_raw_counts["15"])

        def reg_empty_handler(call):
            if call["url"] == XXGK_INDEX_URL:
                return _FakeResponse(200, text="<html></html>")
            if call["params"]["tagId"] == TAG_COMBINATION:
                return self._ok(_combo_html(_combo_row(1, "规章", "/xxgk/r.html", "2026年12月18日")))
            return self._ok(_reg_html(_reg_row(1, "规章", "/xxgk/r.html", "", "")))

        fetcher_empty_reg = JpaasListFetcher(
            min_delay=0, max_delay=0, client=_FakeClient(reg_empty_handler)
        )
        with mock.patch("src.jpaas_api._today", return_value=_DATE(2026, 12, 19)):
            fetcher_empty_reg.fetch_recent("13", days=30)
        self.assertFalse(fetcher_empty_reg.last_reg_list_ok)
        self.assertEqual(1, fetcher_empty_reg.last_reg_list_rows)
        self.assertEqual("", fetcher_empty_reg.last_reg_list_error)

        def reg_fail_handler(call):
            if call["url"] == XXGK_INDEX_URL:
                return _FakeResponse(200, text="<html></html>")
            if call["params"]["tagId"] == TAG_COMBINATION:
                return self._ok(_combo_html(_combo_row(1, "规章", "/xxgk/r.html", "2026年12月18日")))
            return _FakeResponse(503, {})

        fetcher_fail_reg = JpaasListFetcher(
            min_delay=0, max_delay=0, client=_FakeClient(reg_fail_handler)
        )
        with mock.patch("src.jpaas_api._today", return_value=_DATE(2026, 12, 19)):
            fetcher_fail_reg.fetch_recent("13", days=30)
        self.assertFalse(fetcher_fail_reg.last_reg_list_ok)
        self.assertEqual(0, fetcher_fail_reg.last_reg_list_rows)
        self.assertIn("HTTP 503", fetcher_fail_reg.last_reg_list_error)

    def test_signal_b_sidebar_trees_ok_missing_empty_and_partial_failure(self):
        combo_ok = _tree_html(
            [{"key": "0", "children": [{"key": "6", "title": "民航规章", "infoNum": 50}]}]
        )
        policy_ok = _tree_html(
            [{"key": "7", "title": "规范性文件", "infoNum": 10}, {"key": "8", "title": "标准规范", "infoNum": 20}]
        )

        def ok_handler(call):
            self.assertNotIn("paramJson", call["params"])
            self.assertNotIn("unitType", call["params"])
            tag = call["params"]["tagId"]
            return self._ok(combo_ok if tag == TAG_COMBINATION_TREE else policy_ok)

        fetcher_ok = JpaasListFetcher(min_delay=0, max_delay=0, client=_FakeClient(ok_handler))
        self.assertEqual([], fetcher_ok.check_sidebar_trees({"13", "14", "15"}))

        policy_missing_and_zero = _tree_html([{"key": "7", "title": "规范性文件", "infoNum": 0}])
        fetcher_warn = JpaasListFetcher(
            min_delay=0,
            max_delay=0,
            client=_FakeClient(
                lambda call: self._ok(combo_ok if call["params"]["tagId"] == TAG_COMBINATION_TREE else policy_missing_and_zero)
            ),
        )
        issues = fetcher_warn.check_sidebar_trees({"13", "14", "15"})
        self.assertEqual({("14", "tree_key_empty"), ("15", "tree_key_missing")}, {(i.category_id, i.code) for i in issues})

        # 单树失败：不误报 tree_key_missing，但另一棵树已解析出的 infoNum=0 仍要报 tree_key_empty
        def partial_handler(call):
            if call["url"] == XXGK_INDEX_URL:
                return _FakeResponse(200, text="<html></html>")
            if call["params"]["tagId"] == TAG_COMBINATION_TREE:
                return _FakeResponse(502, {})
            return self._ok(policy_missing_and_zero)

        fetcher_partial = JpaasListFetcher(min_delay=0, max_delay=0, client=_FakeClient(partial_handler))
        partial_issues = fetcher_partial.check_sidebar_trees({"13", "14", "15"})
        codes = {(i.category_id, i.code) for i in partial_issues}
        self.assertIn(("", "tree_fetch_failed"), codes)
        self.assertIn(("14", "tree_key_empty"), codes)
        self.assertNotIn(("13", "tree_key_missing"), codes)
        self.assertNotIn(("15", "tree_key_missing"), codes)

        # 双树同时有同一 key 时按 infoNum 择优保留（0 不覆盖 50）
        policy_dup_zero = _tree_html(
            [
                {"key": "6", "title": "民航规章占位", "infoNum": 0},
                {"key": "7", "title": "规范性文件", "infoNum": 10},
                {"key": "8", "title": "标准规范", "infoNum": 20},
            ]
        )
        fetcher_dup = JpaasListFetcher(
            min_delay=0,
            max_delay=0,
            client=_FakeClient(
                lambda call: self._ok(combo_ok if call["params"]["tagId"] == TAG_COMBINATION_TREE else policy_dup_zero)
            ),
        )
        self.assertEqual([], fetcher_dup.check_sidebar_trees({"13", "14", "15"}))

        # 双树同时失败：上报 2 条 tree_fetch_failed，不误报 tree_key_missing
        fetcher_both_fail = JpaasListFetcher(
            min_delay=0,
            max_delay=0,
            client=_FakeClient(
                lambda call: _FakeResponse(200, text="<html></html>")
                if call["url"] == XXGK_INDEX_URL
                else _FakeResponse(502, {})
            ),
        )
        both_fail_issues = fetcher_both_fail.check_sidebar_trees({"13", "14", "15"})
        self.assertEqual([("", "tree_fetch_failed"), ("", "tree_fetch_failed")], [(i.category_id, i.code) for i in both_fail_issues])

    def test_invalid_json_self_heals_or_raises_runtime_error(self):
        class _BadJsonResp:
            status_code = 200
            text = "<html>waf</html>"

            def json(self):
                raise ValueError("Expecting value")

        new_pid = "JsonHealPid555"

        def heal_handler(call):
            if call["url"] == XXGK_INDEX_URL:
                return _FakeResponse(200, text=self._index_html(new_pid))
            if call["params"]["pageId"] == DEFAULT_PAGE_ID:
                return _BadJsonResp()
            return self._ok(_combo_html(_combo_row(1, "JSON已自愈", "/xxgk/j.html", "2026年12月18日")))

        fetcher_heal = JpaasListFetcher(min_delay=0, max_delay=0, client=_FakeClient(heal_handler))
        self.assertIn("JSON已自愈", fetcher_heal._fetch_unit_html(TAG_COMBINATION, {"pageNo": 1}))
        self.assertTrue(fetcher_heal._page_id_refreshed)

        def fail_handler(call):
            if call["url"] == XXGK_INDEX_URL:
                return _FakeResponse(200, text="<html></html>")
            return _BadJsonResp()

        fetcher_fail = JpaasListFetcher(min_delay=0, max_delay=0, client=_FakeClient(fail_handler))
        with self.assertRaises(RuntimeError) as ctx:
            fetcher_fail._fetch_unit_html(TAG_COMBINATION, {"pageNo": 1})
        self.assertIn("invalid JSON", str(ctx.exception))

    def test_refresh_only_once_across_repeated_failures_and_handles_missing_text_or_mock(self):
        client = _FakeClient(
            lambda call: _FakeResponse(200, text="<html></html>")
            if call["url"] == XXGK_INDEX_URL
            else _FakeResponse(500, {})
        )
        fetcher = JpaasListFetcher(min_delay=0, max_delay=0, client=client)
        with self.assertRaises(RuntimeError):
            fetcher._fetch_unit_html(TAG_COMBINATION, {"pageNo": 1})
        with self.assertRaises(RuntimeError):
            fetcher._fetch_unit_html(TAG_COMBINATION, {"pageNo": 2})
        self.assertEqual(1, sum(1 for c in client.calls if c["url"] == XXGK_INDEX_URL))

        class _NoTextResp:
            status_code = 200

        fetcher_no_text = JpaasListFetcher(
            min_delay=0, max_delay=0, client=_FakeClient(lambda call: _NoTextResp())
        )
        self.assertIsNone(fetcher_no_text._refresh_page_id())

        fetcher_mock = JpaasListFetcher(
            min_delay=0,
            max_delay=0,
            client=_FakeClient(lambda call: mock.MagicMock(status_code=200)),
        )
        self.assertIsNone(fetcher_mock._refresh_page_id())

    def test_reg_page2_failure_keeps_ok_and_off_season_probe_failures_and_stale_count_cleared(self):
        combo_html = _combo_html(
            _combo_row(1, "新规章1", "/xxgk/r1.html", "2026年12月18日"),
            _combo_row(2, "新规章2", "/xxgk/r2.html", "2026年12月18日"),
        )
        reg_p1 = _reg_html(
            *[
                _reg_row(i, f"其他{i}", f"/xxgk/other_{i}.html", f"CCAR-{i}", "有效")
                for i in range(1, 21)
            ]
        )

        def page2_fail_handler(call):
            if call["url"] == XXGK_INDEX_URL:
                return _FakeResponse(200, text="<html></html>")
            if call["params"]["tagId"] == TAG_COMBINATION:
                return self._ok(combo_html)
            page = json.loads(call["params"]["paramJson"])["pageNo"]
            if page == 1:
                return self._ok(reg_p1)
            return _FakeResponse(503, {})

        fetcher_p2 = JpaasListFetcher(min_delay=0, max_delay=0, client=_FakeClient(page2_fail_handler))
        with mock.patch("src.jpaas_api._today", return_value=_DATE(2026, 12, 19)):
            fetcher_p2.fetch_recent("13", days=30, page_size=20)
        self.assertTrue(fetcher_p2.last_reg_list_ok)
        self.assertEqual(20, fetcher_p2.last_reg_list_rows)
        self.assertEqual("", fetcher_p2.last_reg_list_error)

        # 淡季 13 探测失败与空表
        old_combo = _combo_html(_combo_row(1, "旧规章", "/xxgk/old.html", "2025年01月01日"))

        def probe_fail_handler(call):
            if call["url"] == XXGK_INDEX_URL:
                return _FakeResponse(200, text="<html></html>")
            if call["params"]["tagId"] == TAG_COMBINATION:
                return self._ok(old_combo)
            return _FakeResponse(503, {})

        fetcher_pf = JpaasListFetcher(min_delay=0, max_delay=0, client=_FakeClient(probe_fail_handler))
        with mock.patch("src.jpaas_api._today", return_value=_DATE(2026, 12, 19)):
            fetcher_pf.fetch_recent("13", days=30)
        self.assertFalse(fetcher_pf.last_reg_list_ok)
        self.assertIn("HTTP 503", fetcher_pf.last_reg_list_error)

        def probe_empty_handler(call):
            if call["url"] == XXGK_INDEX_URL:
                return _FakeResponse(200, text="<html></html>")
            if call["params"]["tagId"] == TAG_COMBINATION:
                return self._ok(old_combo)
            return self._ok(_reg_html())

        fetcher_pe = JpaasListFetcher(min_delay=0, max_delay=0, client=_FakeClient(probe_empty_handler))
        with mock.patch("src.jpaas_api._today", return_value=_DATE(2026, 12, 19)):
            fetcher_pe.fetch_recent("13", days=30)
        self.assertFalse(fetcher_pe.last_reg_list_ok)
        self.assertEqual(0, fetcher_pe.last_reg_list_rows)
        self.assertEqual("", fetcher_pe.last_reg_list_error)

        # 复调 fetch_recent 抛错时清掉上次残留的 last_raw_counts
        fail_state = {"boom": False}

        def reuse_handler(call):
            if fail_state["boom"]:
                return _FakeResponse(500, {})
            return self._ok(_combo_html(_combo_row(1, "首轮正常", "/xxgk/ok.html", "2026年12月18日")))

        fetcher_reuse = JpaasListFetcher(min_delay=0, max_delay=0, client=_FakeClient(reuse_handler))
        with mock.patch("src.jpaas_api._today", return_value=_DATE(2026, 12, 19)):
            fetcher_reuse.fetch_recent("14", days=30)
        self.assertEqual(1, fetcher_reuse.last_raw_counts["14"])
        fail_state["boom"] = True
        with self.assertRaises(RuntimeError):
            fetcher_reuse.fetch_recent("14", days=30)
        self.assertNotIn("14", fetcher_reuse.last_raw_counts)


if __name__ == "__main__":
    unittest.main()
