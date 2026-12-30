import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

from src.crawler import (
    CaacCrawler,
    Document,
    _looks_like_waf_block,
    find_detail_hit_for_attachment,
    generate_filename,
    is_attachment_url,
    parse_detail_metadata,
    strip_attachment_extension,
)
from src.jpaas_api import HealthIssue, JpaasItem
from src.search_api import SearchBannedError, SearchHit


STANDARD_DETAIL_HTML = """
<div class="content_nav">
  <ul id="li_ztfl"><li class="content_nav_left special"><b>主题分类：</b>行业标准</li></ul>
  <ul>
    <li class="content_nav_left" id="libwdw"><b>办文单位：</b>航空器适航审定司</li>
    <li id="lifwrq"><b>发文日期：</b>2026-10-23</li>
    <li id="lichengwen" style="display:none"><b>成文日期：</b>2026-10-23</li>
  </ul>
  <ul>
    <li id="lifwrq2" style="display:none"><b>发文日期：</b>2026-10-23</li>
    <li id="liyouxiao2" style="display:none"><b>有效性：</b>有效</li>
  </ul>
  <ul>
    <li class="content_nav_left"><b>名称：</b></li><li>航班唯一飞行标识符数据规范</li>
  </ul>
  <ul><li id="normWenHao" style="display:none"><b>字号：</b></li></ul>
  <ul>
    <li class="content_nav_left" id="liwenhao"><b>文号：</b>MH/T 4067-2026</li>
    <li id="liyouxiao"><b>有效性：</b>有效</li>
  </ul>
  <ul id="ulBuhao" style="display:none">
    <li class="content_nav_left"><b><span id="CCAR"></span>部号：</b></li>
  </ul>
</div>
"""

REGULATION_DETAIL_HTML = """
<div class="other_wrapper">
  <ul>
    <li class="content_nav_left" id="libwdw"><b>办文单位：</b>政策法规司</li>
    <li id="lifwrq"><b>发文日期：</b>2026-07-01</li>
  </ul>
  <ul>
    <li class="content_nav_left" id="liwenhao" style="display: none;"><b>文号：</b>交通运输部令2026年第14号</li>
    <li class="content_nav_left" id="liyouxiao"><b>有效性：</b>有效</li>
  </ul>
  <ul id="ulBuhao">
    <li class="content_nav_left"><b><span id="CCAR">CCAR</span>部号：</b>CCAR-290-R4</li>
  </ul>
</div>
"""


NEW_DETAIL_HTML = """
<div class="artcle-content mt-30">
  <div class="xxgkxx_top">
    <p><b>主题分类：</b><span>民航规章</span></p>
    <p><b>办文单位：</b><span>政策法规司</span></p>
    <p><b>成文日期：</b><span>2026-12-16</span></p>
    <p><b>发文日期：</b><span>2026-12-16</span></p>
    <p><b>名称：</b><span>民用航空器驾驶员学校合格审定规则</span></p>
    <p><b>文号：</b><span>交通运输部令2026年第27号</span></p>
    <p><b>有效性：</b><span>有效</span></p>
  </div>
  <p>正文内容</p>
</div>
"""


class DetailMetadataParsingTests(unittest.TestCase):
    def test_standard_page_yields_doc_number_and_validity(self):
        metadata = parse_detail_metadata(STANDARD_DETAIL_HTML, "15")

        self.assertEqual("MH/T 4067-2026", metadata["doc_number"])
        self.assertEqual("有效", metadata["validity"])
        self.assertEqual("航空器适航审定司", metadata["office_unit"])
        self.assertEqual("2026-10-23", metadata["publish_date"])
        self.assertEqual("2026-10-23", metadata["sign_date"])

    def test_regulation_page_prefers_ccar_part_number(self):
        metadata = parse_detail_metadata(REGULATION_DETAIL_HTML, "13")

        self.assertEqual("CCAR-290-R4", metadata["doc_number"])
        self.assertEqual("有效", metadata["validity"])
        self.assertEqual("政策法规司", metadata["office_unit"])

    def test_page_without_metadata_returns_empty(self):
        self.assertEqual({}, parse_detail_metadata("<html><body>无</body></html>", "15"))
        self.assertEqual({}, parse_detail_metadata("", "15"))

    def test_filename_uses_parsed_doc_number(self):
        document = Document(
            title="航班唯一飞行标识符数据规范",
            url="http://www.caac.gov.cn/XXGK/XXGK/BZGF/HYBZ/202611/t20261109_232033.html",
            category="标准规范",
            category_id="15",
            doc_number="",
            office_unit="",
        )
        for field_name, value in parse_detail_metadata(STANDARD_DETAIL_HTML, "15").items():
            setattr(document, field_name, value)

        self.assertEqual("MH_T 4067-2026航班唯一飞行标识符数据规范.pdf", generate_filename(document))

    def test_new_jpaas_xxgkxx_top_metadata_is_parsed(self):
        metadata = parse_detail_metadata(NEW_DETAIL_HTML, "13")

        self.assertEqual("交通运输部令2026年第27号", metadata["doc_number"])
        self.assertEqual("有效", metadata["validity"])
        self.assertEqual("政策法规司", metadata["office_unit"])
        self.assertEqual("2026-12-16", metadata["sign_date"])
        self.assertEqual("2026-12-16", metadata["publish_date"])


class ApplyDetailMetadataProtectionTests(unittest.TestCase):
    def test_preserves_ccar_number_when_detail_page_only_has_decree_number(self):
        crawler = CaacCrawler()
        document = Document(
            title="民用航空器驾驶员学校合格审定规则",
            url="https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/art/2026/art_1.html",
            category="民航规章",
            category_id="13",
            doc_number="CCAR-141-R4",
            office_unit="",
            validity="有效",
            publish_date="2026-12-16",
        )
        with (
            mock.patch.object(crawler, "_random_delay"),
            mock.patch.object(crawler, "_fetch_detail_html", return_value=NEW_DETAIL_HTML),
        ):
            ok = crawler.apply_detail_metadata(document)

        self.assertTrue(ok)
        self.assertEqual("CCAR-141-R4", document.doc_number)
        self.assertEqual("政策法规司", document.office_unit)
        self.assertEqual("2026-12-16", document.sign_date)
        self.assertIn(document.url, crawler._detail_html_by_url)

    def test_fills_doc_number_when_missing_or_newer_ccar(self):
        crawler = CaacCrawler()
        empty_doc = Document(
            title="规章",
            url="https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/art/2026/art_2.html",
            category="民航规章",
            category_id="13",
            doc_number="",
            office_unit="",
        )
        with (
            mock.patch.object(crawler, "_random_delay"),
            mock.patch.object(crawler, "_fetch_detail_html", return_value=NEW_DETAIL_HTML),
        ):
            crawler.apply_detail_metadata(empty_doc)
        self.assertEqual("交通运输部令2026年第27号", empty_doc.doc_number)

        ccar_doc = Document(
            title="规章",
            url="https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/art/2026/art_3.html",
            category="民航规章",
            category_id="13",
            doc_number="CCAR-290-R3",
            office_unit="",
        )
        with (
            mock.patch.object(crawler, "_random_delay"),
            mock.patch.object(crawler, "_fetch_detail_html", return_value=REGULATION_DETAIL_HTML),
        ):
            crawler.apply_detail_metadata(ccar_doc)
        self.assertEqual("CCAR-290-R4", ccar_doc.doc_number)


class AttachmentUrlTests(unittest.TestCase):
    def test_detects_attachment_urls(self):
        self.assertTrue(is_attachment_url(
            "http://www.caac.gov.cn/XXGK/XXGK/BZGF/HYBZ/202611/P020261109628802830918.pdf"
        ))
        self.assertTrue(is_attachment_url("http://www.caac.gov.cn/a/b/file.DOCX?x=1"))

    def test_detail_pages_are_not_attachments(self):
        self.assertFalse(is_attachment_url(
            "http://www.caac.gov.cn/XXGK/XXGK/BZGF/HYBZ/202611/t20261109_232033.html"
        ))
        self.assertFalse(is_attachment_url(""))

    def test_needs_detail_metadata_only_for_bare_13_14_15_pages(self):
        bare_standard = Document(
            title="t", url="http://x/XXGK/XXGK/BZGF/t1_1.html", category="标准规范",
            category_id="15", doc_number="", office_unit="",
        )
        numbered_standard = Document(
            title="t", url="http://x/XXGK/XXGK/BZGF/t1_2.html", category="标准规范",
            category_id="15", doc_number="MH/T 1-2026", office_unit="",
        )
        notice = Document(
            title="t", url="http://x/XXGK/XXGK/TZTG/t1_3.html", category="通知公告",
            category_id="9", doc_number="", office_unit="",
        )

        self.assertTrue(CaacCrawler.needs_detail_metadata(bare_standard))
        self.assertFalse(CaacCrawler.needs_detail_metadata(numbered_standard))
        self.assertFalse(CaacCrawler.needs_detail_metadata(notice))


HYBZ_DIRECTORY = "http://www.caac.gov.cn/XXGK/XXGK/BZGF/HYBZ/202611"


def make_hit(title, url):
    return SearchHit(title=title, url=url, doc_date="2026-11-09", site_name="", file_type="")


class FakeTitleSearcher:
    def __init__(self, hits_by_title):
        self.hits_by_title = hits_by_title
        self.searched_titles = []

    def search_title(self, title):
        self.searched_titles.append(title)
        return self.hits_by_title.get(title, [])


class OrphanAttachmentTests(unittest.TestCase):
    def setUp(self):
        self.attachment_hit = make_hit(
            "航空5G AeroMACS地面终端技术要求.pdf", f"{HYBZ_DIRECTORY}/P020261109629772719885.pdf"
        )
        self.detail_hit = make_hit(
            "航空5G AeroMACS地面终端技术要求", f"{HYBZ_DIRECTORY}/t20261109_232034.html"
        )

    def test_strip_attachment_extension(self):
        self.assertEqual("标准A", strip_attachment_extension("标准A.pdf"))
        self.assertEqual("标准A", strip_attachment_extension("标准A"))

    def test_matches_detail_page_in_same_directory(self):
        comment_attachment = make_hit(
            "附件10：航空5G AeroMACS地面终端技术要求（征求意见稿）.pdf",
            "http://www.caac.gov.cn/HDJL/YJZJ/202511/P020251104612414641962.pdf",
        )
        candidates = [comment_attachment, self.attachment_hit, self.detail_hit]

        self.assertIs(self.detail_hit, find_detail_hit_for_attachment(self.attachment_hit, candidates))

    def test_ignores_detail_page_in_other_directory(self):
        other_directory_hit = make_hit(
            "航空5G AeroMACS地面终端技术要求",
            "http://www.caac.gov.cn/XXGK/XXGK/BZGF/HYBZ/202610/t20261009_1.html",
        )
        self.assertIsNone(find_detail_hit_for_attachment(self.attachment_hit, [other_directory_hit]))

    def test_detail_already_in_hits_needs_no_lookup(self):
        searcher = FakeTitleSearcher({})
        resolved, outcomes = CaacCrawler()._resolve_orphan_attachments(
            [self.attachment_hit], [self.detail_hit], searcher
        )

        self.assertEqual([], resolved)
        self.assertEqual(1, outcomes["already_listed"])
        self.assertEqual([], searcher.searched_titles)

    def test_title_lookup_recovers_missing_detail_page(self):
        searcher = FakeTitleSearcher({
            "航空5G AeroMACS地面终端技术要求": [self.attachment_hit, self.detail_hit],
        })
        resolved, outcomes = CaacCrawler()._resolve_orphan_attachments(
            [self.attachment_hit], [], searcher
        )

        self.assertEqual([self.detail_hit], resolved)
        self.assertEqual(1, outcomes["detail_found"])

    def test_unresolved_attachment_is_kept_without_extension(self):
        resolved, outcomes = CaacCrawler()._resolve_orphan_attachments(
            [self.attachment_hit], [], FakeTitleSearcher({})
        )

        self.assertEqual(1, outcomes["kept_attachment"])
        self.assertEqual("航空5G AeroMACS地面终端技术要求", resolved[0].title)
        self.assertTrue(resolved[0].url.endswith(".pdf"))

    def test_supporting_file_attachments_are_skipped(self):
        supporting_file = make_hit("附件1：意见反馈表.pdf", f"{HYBZ_DIRECTORY}/P0202611090001.pdf")
        searcher = FakeTitleSearcher({})
        resolved, outcomes = CaacCrawler()._resolve_orphan_attachments([supporting_file], [], searcher)

        self.assertEqual([], resolved)
        self.assertEqual(1, outcomes["skipped"])
        self.assertEqual([], searcher.searched_titles)


class WafDetectionTests(unittest.TestCase):
    def test_detects_caac_cloud_protection_page(self):
        html = """
        <html>
          <head><title>502 Bad Gateway</title></head>
          <body>
            <p>您的IP: 62.243.189.100</p>
            <p>网站访问者 云防护节点 源站服务器</p>
            <p>Event ID: abcdef.waf</p>
          </body>
        </html>
        """

        self.assertTrue(_looks_like_waf_block(html))

    def test_normal_search_page_is_not_waf_block(self):
        html = """
        <html>
          <body>
            <table class="t_table">
              <tr><td><a href="/XXGK/XXGK/MHGZ/202606/t20260618.html">公共航空运输企业经营许可规定</a></td></tr>
            </table>
          </body>
        </html>
        """

        self.assertFalse(_looks_like_waf_block(html))


class UrlResolutionTests(unittest.TestCase):
    DETAIL_URL = "http://www.caac.gov.cn/XXGK/XXGK/BZGF/HYBZ/202611/t20261109_232033.html"

    def setUp(self):
        self.crawler = CaacCrawler()

    def test_protocol_relative_link_uses_page_scheme(self):
        self.assertEqual(
            "http://www.caac.gov.cn/a.pdf",
            self.crawler._build_full_url("//www.caac.gov.cn/a.pdf", self.DETAIL_URL),
        )

    def test_query_only_link_keeps_detail_path(self):
        self.assertEqual(
            f"{self.DETAIL_URL}?download=1",
            self.crawler._build_full_url("?download=1", self.DETAIL_URL),
        )

    def test_parent_directory_link_is_resolved(self):
        self.assertEqual(
            "http://www.caac.gov.cn/XXGK/XXGK/BZGF/HYBZ/202610/P1.pdf",
            self.crawler._build_full_url("../202610/P1.pdf", self.DETAIL_URL),
        )

    def test_non_http_scheme_is_rejected(self):
        self.assertEqual("", self.crawler._build_full_url("javascript:void(0)", self.DETAIL_URL))
        self.assertEqual("", self.crawler._build_full_url("#top", self.DETAIL_URL))


class BinaryValidationTests(unittest.TestCase):
    def setUp(self):
        self.crawler = CaacCrawler()

    def test_valid_pdf_is_accepted(self):
        self.assertTrue(self.crawler._is_valid_binary(b"%PDF-1.7" + b"\x00" * 2000, ".pdf"))

    def test_html_disguised_as_pdf_is_rejected(self):
        body = b"<html><body>WAF challenge</body></html>" + b" " * 2000
        self.assertFalse(self.crawler._is_valid_binary(body, ".pdf"))

    def test_html_disguised_as_zip_is_rejected(self):
        body = b"<!DOCTYPE html><html><body>error</body></html>" + b" " * 2000
        self.assertFalse(self.crawler._is_valid_binary(body, ".zip"))

    def test_valid_docx_is_accepted(self):
        body = b"PK\x03\x04" + b"\x00" * 2000
        self.assertTrue(self.crawler._is_valid_binary(body, ".docx"))

    def test_tiny_response_is_rejected(self):
        self.assertFalse(self.crawler._is_valid_binary(b"%PDF-1.7", ".pdf"))


class AttachmentLinkScoringTests(unittest.TestCase):
    DETAIL_URL = "http://www.caac.gov.cn/XXGK/XXGK/BZGF/HYBZ/202611/t20261109_232033.html"

    def setUp(self):
        self.crawler = CaacCrawler()

    def test_prefers_same_directory_attachment_over_related_pdf(self):
        from bs4 import BeautifulSoup

        html = """
        <div class="related">
          <a href="/XXGK/XXGK/BZGF/HYBZ/202501/P0202501010001.pdf">相关链接：旧标准</a>
        </div>
        <div class="article">
          <p>附件：<a href="P020261109628802830918.pdf">点击下载</a></p>
        </div>
        """
        soup = BeautifulSoup(html, "lxml")

        link = self.crawler._find_attachment_link(soup, self.DETAIL_URL)

        self.assertEqual(
            "http://www.caac.gov.cn/XXGK/XXGK/BZGF/HYBZ/202611/P020261109628802830918.pdf",
            link,
        )

    def test_returns_empty_without_attachment_links(self):
        from bs4 import BeautifulSoup

        soup = BeautifulSoup("<p>无附件</p>", "lxml")
        self.assertEqual("", self.crawler._find_attachment_link(soup, self.DETAIL_URL))


class MergeSearchHitsTests(unittest.TestCase):
    def test_merges_by_url_and_fills_missing_metadata(self):
        primary = [SearchHit(title="标准", url="https://x/a.html", doc_date="", site_name="", file_type="")]
        extra = [
            SearchHit(
                title="标准",
                url="https://x/a.html",
                doc_date="2026-11-09",
                site_name="中国民用航空局",
                file_type="",
                doc_number="MH/T 1-2026",
                validity="有效",
                office_unit="适航司",
            ),
            SearchHit(title="只有was5有", url="https://x/b.html", doc_date="2026-11-10", site_name="", file_type=""),
        ]

        merged = CaacCrawler._merge_search_hits(primary, extra)

        self.assertEqual(2, len(merged))
        by_url = {hit.url: hit for hit in merged}
        self.assertEqual("2026-11-09", by_url["https://x/a.html"].doc_date)
        self.assertEqual("MH/T 1-2026", by_url["https://x/a.html"].doc_number)
        self.assertEqual("适航司", by_url["https://x/a.html"].office_unit)
        self.assertEqual("只有was5有", by_url["https://x/b.html"].title)

    def test_primary_values_win_over_extra(self):
        primary = [
            SearchHit(title="so-gov 标题", url="https://x/a.html", doc_date="2026-11-09", site_name="", file_type="")
        ]
        extra = [
            SearchHit(title="was5 标题", url="https://x/a.html", doc_date="2026-11-01", site_name="", file_type="")
        ]

        merged = CaacCrawler._merge_search_hits(primary, extra)

        self.assertEqual("so-gov 标题", merged[0].title)
        self.assertEqual("2026-11-09", merged[0].doc_date)


class Was5DocumentConversionTests(unittest.TestCase):
    def test_was5_hit_keeps_list_metadata(self):
        crawler = CaacCrawler()
        hit = SearchHit(
            title="关于加强民航专业工程施工工期管理的通知",
            url="https://www.caac.gov.cn/XXGK/XXGK/GFXWJ/202610/t20261027_231948.html",
            doc_date="2026-10-23",
            site_name="中国民用航空局",
            file_type="",
            doc_number="民航规〔2026〕24 号",
            validity="有效",
            office_unit="机场司",
        )

        document = crawler._hit_to_document(hit, "14")

        self.assertEqual("民航规〔2026〕24 号", document.doc_number)
        self.assertEqual("有效", document.validity)
        self.assertEqual("机场司", document.office_unit)
        self.assertEqual("2026-10-23", document.publish_date)
        self.assertFalse(document.has_pdf)

    def test_so_gov_hit_defaults_to_empty_metadata(self):
        crawler = CaacCrawler()
        hit = SearchHit(title="t", url="https://x/a.html", doc_date="", site_name="", file_type="")

        document = crawler._hit_to_document(hit, "13")

        self.assertEqual("", document.doc_number)
        self.assertEqual("", document.validity)
        self.assertEqual("", document.office_unit)


class NeedsDetailVisitTests(unittest.TestCase):
    def _doc(self, category_id, **overrides):
        recent = (datetime.now().date() - timedelta(days=5)).isoformat()
        base = dict(
            title="t",
            url="https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/art/2026/art_1.html",
            category="c",
            category_id=category_id,
            doc_number="",
            validity="",
            office_unit="",
            sign_date="",
            publish_date=recent,
        )
        base.update(overrides)
        return Document(**base)

    def test_bare_page_always_needs_visit(self):
        self.assertTrue(CaacCrawler._needs_detail_visit(self._doc("13")))

    def test_complete_13_list_row_needs_no_visit(self):
        document = self._doc("13", doc_number="CCAR-290-R4", validity="有效", office_unit="政策法规司")

        self.assertFalse(CaacCrawler._needs_detail_visit(document))
        self.assertFalse(CaacCrawler.needs_detail_metadata(document))

    def test_fresh_jpaas_row_missing_office_unit_gets_one_visit(self):
        doc_13 = self._doc("13", doc_number="CCAR-141-R4", validity="有效", office_unit="")
        doc_14 = self._doc("14", doc_number="民航规〔2026〕24号", validity="", office_unit="")
        stale_13 = self._doc(
            "13", doc_number="CCAR-141-R4", validity="有效", office_unit="", publish_date="2020-01-01"
        )

        self.assertTrue(CaacCrawler._needs_detail_visit(doc_13))
        self.assertTrue(CaacCrawler._needs_detail_visit(doc_14))
        self.assertFalse(CaacCrawler._needs_detail_visit(stale_13))

    def test_complete_15_list_row_without_sign_date_still_gets_one_visit(self):
        document = self._doc(
            "15", doc_number="MH/T 4067-2026", validity="有效", office_unit="适航司"
        )

        self.assertTrue(CaacCrawler._needs_detail_visit(document))
        self.assertFalse(CaacCrawler.needs_detail_metadata(document))

    def test_complete_row_with_sign_date_needs_no_visit(self):
        recent_sign = (datetime.now().date() - timedelta(days=6)).isoformat()
        document = self._doc(
            "15",
            doc_number="MH/T 4067-2026",
            validity="有效",
            office_unit="适航司",
            sign_date=recent_sign,
        )

        self.assertFalse(CaacCrawler._needs_detail_visit(document))

    def test_stale_document_is_not_revisited_for_sign_date(self):
        document = self._doc(
            "15",
            doc_number="MH/T 4067-2026",
            validity="有效",
            office_unit="适航司",
            publish_date="2020-01-01",
        )

        self.assertFalse(CaacCrawler._needs_detail_visit(document))

    def test_attachment_rows_are_never_visited(self):
        document = self._doc("15", url="https://www.caac.gov.cn/xxgk/fdzdgknr/bzgf/P0202611.pdf")

        self.assertFalse(CaacCrawler._needs_detail_visit(document))


class JpaasListHitFetchTests(unittest.TestCase):
    def test_returns_empty_when_category_not_requested(self):
        crawler = CaacCrawler()

        self.assertEqual([], crawler._fetch_jpaas_list_hits({"999"}, days=7))

    def test_failure_is_tolerated(self):
        crawler = CaacCrawler()
        with mock.patch("src.crawler.JpaasListFetcher", side_effect=RuntimeError("down")):
            self.assertEqual([], crawler._fetch_jpaas_list_hits({"13"}, days=7))
        self.assertTrue(crawler.last_health_report.has_errors)
        self.assertEqual(
            [("13", "list_fetch_failed")],
            [(i.category_id, i.code) for i in crawler.last_health_report.errors],
        )

    def test_converts_items_into_hits_with_category_and_window(self):
        seen_windows = {}

        class FakeFetcher:
            def fetch_recent(self, category_id, days=None):
                seen_windows[category_id] = days
                return [
                    JpaasItem(
                        title="规定",
                        url="https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/art/2026/art_1.html",
                        publish_date="2026-12-16",
                        doc_number="CCAR-141-R4",
                        validity="有效",
                        office_unit="",
                        category_id=category_id,
                    )
                ]

            def close(self):
                pass

        crawler = CaacCrawler()
        with mock.patch("src.crawler.JpaasListFetcher", return_value=FakeFetcher()):
            hits = crawler._fetch_jpaas_list_hits({"9", "13"}, days=7)

        self.assertEqual({"9": 14, "13": 30}, seen_windows)
        self.assertEqual(2, len(hits))
        by_cat = {hit.category_id: hit for hit in hits}
        self.assertEqual("CCAR-141-R4", by_cat["13"].doc_number)
        self.assertEqual("有效", by_cat["13"].validity)
        self.assertEqual("2026-12-16", by_cat["13"].doc_date)
        self.assertFalse(crawler.last_health_report.has_issues)

    def test_populates_health_report_for_signal_a_and_b_issues(self):
        class HealthySignalFakeFetcher:
            page_id = "DriftedPageId123"
            _page_id_refreshed = True
            last_raw_counts = {"13": 5, "14": 0, "15": 2}
            last_reg_list_ok = False
            last_reg_list_rows = 0
            last_reg_list_error = "HTTP 503"

            def fetch_recent(self, category_id, days=None):
                if category_id == "15":
                    raise RuntimeError("boom 15")
                return []

            def check_sidebar_trees(self, guarded_categories):
                return [
                    HealthIssue(
                        severity="warning",
                        code="tree_key_empty",
                        category_id="14",
                        category_name="规范性文件",
                        summary="计数归零",
                        detail="key=7 infoNum=0",
                    )
                ]

            def close(self):
                pass

        crawler = CaacCrawler()
        with mock.patch("src.crawler.JpaasListFetcher", return_value=HealthySignalFakeFetcher()):
            crawler._fetch_jpaas_list_hits({"13", "14", "15"}, days=7)

        report = crawler.last_health_report
        self.assertEqual("DriftedPageId123", report.page_id_used)
        self.assertTrue(report.page_id_refreshed)
        self.assertEqual(["13", "14", "15"], report.checked_categories)
        self.assertEqual(
            {("13", "reg_list_failed"), ("14", "list_empty_raw"), ("15", "list_fetch_failed")},
            {(i.category_id, i.code) for i in report.errors},
        )
        self.assertEqual(
            {("", "page_id_drifted"), ("14", "tree_key_empty")},
            {(i.category_id, i.code) for i in report.warnings},
        )

    def test_populates_reg_list_empty_and_tree_check_exception(self):
        class RegEmptyAndTreeErrorFetcher:
            page_id = "DOezZMFu10VTHYdG98M94"
            _page_id_refreshed = False
            last_raw_counts = {"13": 2}
            last_reg_list_ok = False
            last_reg_list_rows = 0
            last_reg_list_error = ""

            def fetch_recent(self, category_id, days=None):
                return []

            def check_sidebar_trees(self, guarded_categories):
                raise RuntimeError("tree timeout")

            def close(self):
                pass

        crawler = CaacCrawler()
        with mock.patch("src.crawler.JpaasListFetcher", return_value=RegEmptyAndTreeErrorFetcher()):
            crawler._fetch_jpaas_list_hits({"13"}, days=7)

        report = crawler.last_health_report
        self.assertEqual([("13", "reg_list_empty")], [(i.category_id, i.code) for i in report.errors])
        self.assertEqual([("", "tree_fetch_failed")], [(i.category_id, i.code) for i in report.warnings])

    def test_sidebar_tree_triggered_drift_and_core_category_priority(self):
        fetch_order = []

        class TreeDriftFetcher:
            def __init__(self):
                self.page_id = "DOezZMFu10VTHYdG98M94"
                self._page_id_refreshed = False
                self.last_raw_counts = {}

            def fetch_recent(self, category_id, days=None):
                fetch_order.append(category_id)
                self.last_raw_counts[category_id] = 1
                return []

            def check_sidebar_trees(self, guarded_categories):
                self.page_id = "NEW_PID_777"
                self._page_id_refreshed = True
                return []

            def close(self):
                pass

        crawler = CaacCrawler()
        with mock.patch("src.crawler.JpaasListFetcher", return_value=TreeDriftFetcher()):
            crawler._fetch_jpaas_list_hits({"9", "10", "13", "14", "15"}, days=7)

        self.assertEqual(["13", "14", "15", "9", "10"], fetch_order)
        report = crawler.last_health_report
        self.assertEqual("NEW_PID_777", report.page_id_used)
        self.assertTrue(report.page_id_refreshed)
        self.assertEqual([("", "page_id_drifted")], [(i.category_id, i.code) for i in report.warnings])

    def test_magic_mock_fetcher_does_not_false_positive_drift(self):
        fake_fetcher = mock.MagicMock()
        fake_fetcher.fetch_recent.return_value = []
        fake_fetcher.check_sidebar_trees.return_value = []

        crawler = CaacCrawler()
        with mock.patch("src.crawler.JpaasListFetcher", return_value=fake_fetcher):
            crawler._fetch_jpaas_list_hits({"13"}, days=7)

        report = crawler.last_health_report
        self.assertFalse(report.page_id_refreshed)
        self.assertIsInstance(report.page_id_used, str)
        self.assertEqual([], report.warnings)

    def test_outer_exception_only_reports_unhandled_core_categories(self):
        class LateOuterErrorFetcher:
            def __init__(self):
                self.last_raw_counts = {}

            def fetch_recent(self, category_id, days=None):
                self.last_raw_counts[category_id] = 1
                if category_id == "13":
                    return []
                if category_id == "14":
                    raise RuntimeError("inner boom 14")
                return [
                    JpaasItem(title="ok", url="https://www.caac.gov.cn/15.html", category_id="15")
                ]

            def close(self):
                pass

        crawler = CaacCrawler()
        with (
            mock.patch("src.crawler.JpaasListFetcher", return_value=LateOuterErrorFetcher()),
            mock.patch("src.crawler.SearchHit", side_effect=RuntimeError("outer hit boom")),
        ):
            crawler._fetch_jpaas_list_hits({"13", "14", "15"}, days=7)

        self.assertEqual(
            {("14", "list_fetch_failed"), ("15", "list_fetch_failed")},
            {(i.category_id, i.code) for i in crawler.last_health_report.errors},
        )

    def test_fetch_all_categories_resets_health_report_each_run(self):
        crawler = CaacCrawler()
        crawler.last_health_report.add_issue(
            HealthIssue("error", "list_empty_raw", "13", "民航规章", "stale", "old")
        )
        with (
            mock.patch.object(crawler, "_fetch_jpaas_list_hits", return_value=[]),
            mock.patch("src.crawler.SoGovSearch") as sogov_cls,
        ):
            sogov_cls.return_value.__enter__.return_value.search_recent.return_value = []
            crawler.fetch_all_categories(category_ids=["9"], days=7)

        self.assertFalse(crawler.last_health_report.has_issues)


class FetchDetailHtmlFallbackTests(unittest.TestCase):
    def test_returns_http_html_without_browser_when_markers_present(self):
        crawler = CaacCrawler()
        fake_resp = mock.Mock(status_code=200, text=NEW_DETAIL_HTML)
        fake_client = mock.Mock()
        fake_client.get.return_value = fake_resp

        with (
            mock.patch.object(crawler, "_get_http_client", return_value=fake_client),
            mock.patch.object(crawler, "_fetch_with_browser") as browser_mock,
        ):
            html = crawler._fetch_detail_html("https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/art/1.html")

        self.assertEqual(NEW_DETAIL_HTML, html)
        browser_mock.assert_not_called()

    def test_falls_back_to_browser_on_waf_or_missing_markers_or_error(self):
        waf_html = "<html>502 Bad Gateway 云防护节点 Event ID: 1</html>"
        for side_effect, resp in (
            (None, mock.Mock(status_code=200, text=waf_html)),
            (None, mock.Mock(status_code=200, text="<html><body>loading</body></html>")),
            (RuntimeError("network"), None),
        ):
            crawler = CaacCrawler()
            fake_client = mock.Mock()
            if side_effect is not None:
                fake_client.get.side_effect = side_effect
            else:
                fake_client.get.return_value = resp
            with (
                mock.patch.object(crawler, "_get_http_client", return_value=fake_client),
                mock.patch.object(crawler, "_fetch_with_browser", return_value=NEW_DETAIL_HTML) as browser_mock,
            ):
                html = crawler._fetch_detail_html("https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/art/1.html")

            self.assertEqual(NEW_DETAIL_HTML, html)
            browser_mock.assert_called_once()


class FetchAllCategoriesDualSourceTests(unittest.TestCase):
    def test_jpaas_fields_win_and_stat_pdf_uses_hit_category_id(self):
        reg_url = "https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/art/2026/art_1.html"
        stat_pdf_url = "https://www.caac.gov.cn/cms_files/filemanager/1/attach/202611/stat.pdf"
        misc_pdf_url = "https://www.caac.gov.cn/cms_files/filemanager/1/attach/202611/misc.pdf"
        regional_url = "https://xn.caac.gov.cn/xxgk/fdzdgknr/tzgg/art/2026/art_2.html"

        class FakeSearcher:
            def fetch_recent(self, days):
                return [
                    SearchHit(
                        title="so-gov 旧标题",
                        url=reg_url,
                        doc_date="2026-12-01",
                        site_name="",
                        file_type="",
                        doc_number="交通运输部令2026年第27号",
                    ),
                    SearchHit(title="杂项附件", url=misc_pdf_url, doc_date="2026-12-10", site_name="", file_type="pdf"),
                    SearchHit(title="地区局通知", url=regional_url, doc_date="2026-12-10", site_name="", file_type=""),
                ]

            def close(self):
                pass

        jpaas_hits = [
            SearchHit(
                title="权威规章标题",
                url=reg_url,
                doc_date="2026-12-16",
                site_name="中国民用航空局",
                file_type="",
                doc_number="CCAR-141-R4",
                validity="有效",
                category_id="13",
            ),
            SearchHit(
                title="2026年10月份主要生产指标统计",
                url=stat_pdf_url,
                doc_date="2026-11-21",
                site_name="中国民用航空局",
                file_type="",
                category_id="12",
            ),
        ]
        crawler = CaacCrawler()
        with (
            mock.patch("src.crawler.SoGovSearch", return_value=FakeSearcher()),
            mock.patch.object(crawler, "_fetch_jpaas_list_hits", return_value=jpaas_hits),
        ):
            results = crawler.fetch_all_categories(["9", "12", "13"], days=7)

        self.assertEqual(1, len(results["13"]))
        self.assertEqual("CCAR-141-R4", results["13"][0].doc_number)
        self.assertEqual("权威规章标题", results["13"][0].title)
        self.assertEqual("2026-12-16", results["13"][0].publish_date)
        self.assertEqual("有效", results["13"][0].validity)
        self.assertEqual(1, len(results["12"]))
        self.assertTrue(results["12"][0].has_pdf)
        self.assertEqual([], results["9"])

    def test_so_gov_ban_survives_when_jpaas_returns_hits(self):
        class BannedSearcher:
            def fetch_recent(self, days):
                raise SearchBannedError("HTTP 403")

            def close(self):
                pass

        jpaas_hits = [
            SearchHit(
                title="规章",
                url="https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/art/2026/art_1.html",
                doc_date="2026-12-16",
                site_name="中国民用航空局",
                file_type="",
                doc_number="CCAR-141-R4",
                validity="有效",
                category_id="13",
            )
        ]
        crawler = CaacCrawler()
        with (
            mock.patch("src.crawler.SoGovSearch", return_value=BannedSearcher()),
            mock.patch.object(crawler, "_fetch_jpaas_list_hits", return_value=jpaas_hits),
        ):
            results = crawler.fetch_all_categories(["13"], days=7)

        self.assertEqual(1, len(results["13"]))

    def test_so_gov_ban_raises_when_jpaas_returns_empty(self):
        class BannedSearcher:
            def fetch_recent(self, days):
                raise SearchBannedError("HTTP 403")

            def close(self):
                pass

        crawler = CaacCrawler()
        with (
            mock.patch("src.crawler.SoGovSearch", return_value=BannedSearcher()),
            mock.patch.object(crawler, "_fetch_jpaas_list_hits", return_value=[]),
            self.assertRaises(SearchBannedError),
        ):
            crawler.fetch_all_categories(["13"], days=7)


class PartialAnnexAndTextExtractionTests(unittest.TestCase):
    DETAIL_URL = "https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/art/2026/art_1.html"

    def test_scores_cms_files_attach_links_higher(self):
        from bs4 import BeautifulSoup

        html = """
        <div>
          <a href="/xxgk/fdzdgknr/mhgz/art/2025/old.pdf">相关链接：旧文件</a>
          <a href="/cms_files/filemanager/2113174473/attach/202612/main.pdf">标准正文.pdf</a>
        </div>
        """
        crawler = CaacCrawler()
        link = crawler._find_attachment_link(BeautifulSoup(html, "lxml"), self.DETAIL_URL)
        self.assertEqual(
            "https://www.caac.gov.cn/cms_files/filemanager/2113174473/attach/202612/main.pdf",
            link,
        )

    def test_partial_annex_page_saves_full_text_with_annex_links(self):
        long_body = "第一章 总则\n" + ("第一条 为了规范民用航空器驾驶员学校合格审定，制定本规则。\n" * 60)
        html = f"""
        <html><body>
          <div class="artcle-content mt-30">
            <div class="xxgkxx_top">
              <p><b>办文单位：</b><span>政策法规司</span></p>
              <p><b>文号：</b><span>交通运输部令2026年第27号</span></p>
            </div>
            <p>{long_body}</p>
            <p><a href="/cms_files/filemanager/2113174473/attach/202612/A.docx">附件A：定义.docx</a></p>
            <p><a href="/cms_files/filemanager/2113174473/attach/202612/B.docx">附件B：训练管理手册.docx</a></p>
          </div>
        </body></html>
        """
        crawler = CaacCrawler()
        crawler._detail_html_by_url[self.DETAIL_URL] = html
        document = Document(
            title="民用航空器驾驶员学校合格审定规则",
            url=self.DETAIL_URL,
            category="民航规章",
            category_id="13",
            doc_number="CCAR-141-R4",
            office_unit="政策法规司",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            base_path = os.path.join(tmpdir, "CCAR-141-R4")
            with mock.patch.object(crawler, "_download_binary_file") as dl_mock:
                saved = crawler.download_document_file(document, base_path)

            dl_mock.assert_not_called()
            self.assertEqual(f"{base_path}.txt", saved)
            self.assertFalse(document.has_pdf)
            with open(saved, "r", encoding="utf-8") as fh:
                content = fh.read()

        self.assertIn("第一章 总则", content)
        self.assertNotIn("办文单位：", content)
        self.assertIn("相关附件链接:", content)
        self.assertIn("附件A：定义.docx: https://www.caac.gov.cn/cms_files/filemanager/2113174473/attach/202612/A.docx", content)
        self.assertIn("附件B：训练管理手册.docx: https://www.caac.gov.cn/cms_files/filemanager/2113174473/attach/202612/B.docx", content)

    def test_pdf_attachment_is_not_treated_as_partial_annex(self):
        from bs4 import BeautifulSoup

        long_body = "第一章 总则\n" + ("条文内容" * 400)
        html = f"""
        <div class="artcle-content">
          <p>{long_body}</p>
          <a href="/cms_files/filemanager/1/attach/202612/full.pdf">附件1：全文.pdf</a>
          <a href="/cms_files/filemanager/1/attach/202612/a.docx">附件2：表格.docx</a>
        </div>
        """
        crawler = CaacCrawler()
        soup = BeautifulSoup(html, "lxml")
        links = crawler._collect_attachment_links(soup, self.DETAIL_URL)
        self.assertFalse(crawler._is_partial_annex_page(soup, "某规定", links))

    def test_overlong_text_keeps_annex_links_after_truncation(self):
        from bs4 import BeautifulSoup

        huge_body = "甲" * 51000
        html = f"""
        <div class="artcle-content">
          <p>{huge_body}</p>
          <a href="/cms_files/filemanager/1/attach/202612/A.docx">附件A：定义.docx</a>
        </div>
        """
        crawler = CaacCrawler()
        document = Document(
            title="超长规章",
            url=self.DETAIL_URL,
            category="民航规章",
            category_id="13",
            doc_number="CCAR-141-R4",
            office_unit="政策法规司",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            txt_path = os.path.join(tmpdir, "out.txt")
            ok = crawler._extract_and_save_text_content(document, BeautifulSoup(html, "lxml"), txt_path)
            self.assertTrue(ok)
            with open(txt_path, "r", encoding="utf-8") as fh:
                content = fh.read()

        self.assertIn("[内容过长，已截取前50KB]", content)
        self.assertIn("相关附件链接:", content)
        self.assertIn("附件A：定义.docx", content)


if __name__ == "__main__":
    unittest.main()
