#!/usr/bin/env python3
"""
CAAC Document Crawler Module

Uses Patchright (anti-detection Playwright) to crawl CAAC website documents.
Supports all categories under "法定主动公开内容".
"""

import random
import re
import time
from datetime import datetime
from dataclasses import dataclass, asdict
import os
from typing import Optional
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from loguru import logger
from patchright.sync_api import sync_playwright

from .search_api import SoGovSearch, SearchHit, SearchBannedError, classify_url, UNCLASSIFIED
from .jpaas_api import (
    CORE_CATEGORY_NAMES,
    CORE_GUARDED_CATEGORIES,
    CrawlHealthReport,
    HealthIssue,
    JPAAS_CATEGORY_KEYS,
    JpaasListFetcher,
)

# CAAC website configuration
BASE_URL = "https://www.caac.gov.cn"
WAS5_SEARCH_URL = "https://www.caac.gov.cn/was5/web/search"

# Channel ID for search
SEARCH_CHANNEL = "211383"
SPECIAL_SEARCH_CHANNELS = {
    "13": "269689",
    "14": "238066",
}
WAF_BLOCK_MARKERS = (
    "502 Bad Gateway",
    "云防护节点",
    "源站服务器",
    "Event ID:",
    "您的IP",
)

# Category definitions (fl parameter values and names)
# Based on the website's "法定主动公开内容 > 主题分类"
CATEGORIES = {
    "9": "通知公告",
    "10": "政策发布",
    "11": "政策解读",
    "12": "统计数据",
    "47": "法律法规",
    "13": "民航规章",
    "14": "规范性文件",
    "15": "标准规范",
    "16": "对外关系",
    "17": "港澳台合作",
    "18": "国际公约",
    "19": "人事信息",
    "20": "财政信息",
    "21": "发展规划",
    "22": "重大项目",
    "23": "行政权力",
    "24": "政府公文",
    "25": "机构职能",
    "26": "对外政策",
    "27": "执法典型案例",
    "28": "建议提案答复",
    "29": "政府网站年度报表",
}

DOWNLOAD_SUBDIRS = {
    "13": "regulation",
    "14": "normative",
    "15": "specification",
}

# 中文子目录名映射（用于 --cn-dirs 模式）
DOWNLOAD_SUBDIRS_CN = {
    "13": "CCAR规章",
    "14": "规范性文件",
    "15": "标准规范",
}

# so-gov 检索会把详情页的附件（P0xxxx.pdf 等）当成独立结果返回。
# 对规章/规范性文件/标准规范，附件只能经由详情页获取，否则同一文件会出现两条、
# 且附件条目没有文号/有效性，命名也就丢了文号。
ATTACHMENT_URL_PATTERN = re.compile(r"\.(pdf|docx?|xlsx?|wps|ofd|zip|rar)$", re.I)

# 这三类文件按 {文号}{标题}.pdf 命名，而 so-gov 检索结果不带文号/有效性等字段，
# 必须回详情页的 <li><b>标签：</b>值</li> 元数据里取。
DETAIL_METADATA_CATEGORIES = frozenset({"13", "14", "15"})
DETAIL_METADATA_FIELDS = ("doc_number", "validity", "office_unit", "sign_date", "publish_date")
# Only documents published within this many days are worth a detail-page visit
# purely to fill 办文单位/成文日期 (jpaas list rows omit 办文单位 and 成文日期).
DETAIL_VISIT_MAX_AGE_DAYS = 30
# The jpaas list source widens the lookback window for 13/14/15 so a skipped
# run cannot permanently lose documents (the state file dedupes the overlap).
JPAAS_MIN_WINDOW_DAYS = 30
DETAIL_HTML_MARKERS = (
    "article-content",
    "artcle-content",
    "xxgkxx_top",
    "content_nav",
    "TRS_Editor",
)
DETAIL_METADATA_LABELS = frozenset({"主题分类", "文号", "有效性", "办文单位", "成文日期", "发文日期"})


def is_attachment_url(url: str) -> bool:
    """True if the URL points to a file attachment rather than a detail page."""
    if not url:
        return False
    return bool(ATTACHMENT_URL_PATTERN.search(urlparse(url).path))


# 一轮最多为多少个孤立附件做标题反查，防止异常情况下请求量失控
MAX_ORPHAN_ATTACHMENT_LOOKUPS = 30


def strip_attachment_extension(title: str) -> str:
    """Drop a trailing file extension such as ``.pdf`` from an attachment title."""
    return ATTACHMENT_URL_PATTERN.sub("", (title or "").strip()).strip()


def normalize_title_for_match(title: str) -> str:
    """Comparable form of a title: no extension, no whitespace, ASCII colons."""
    without_extension = strip_attachment_extension(title)
    return re.sub(r"\s+", "", without_extension).replace("：", ":").lower()


def url_directory(url: str) -> str:
    """Directory part of a URL path, e.g. ``/XXGK/XXGK/BZGF/HYBZ/202611``."""
    return urlparse(url or "").path.rsplit("/", 1)[0]


def find_detail_hit_for_attachment(attachment_hit, candidate_hits):
    """Return the detail-page hit that owns ``attachment_hit``, if any.

    CAAC stores an attachment (``P0xxxx.pdf``) in the same directory as its
    detail page (``t2026xxxx_nnnnnn.html``), and for standards the attachment
    title is the detail title plus ``.pdf``. An exact (normalized) title match
    wins; otherwise a title that contains the other one is accepted.
    """
    attachment_directory = url_directory(attachment_hit.url)
    attachment_title = normalize_title_for_match(attachment_hit.title)
    if not attachment_title:
        return None

    same_directory_detail_hits = [
        candidate
        for candidate in candidate_hits
        if candidate.url
        and not is_attachment_url(candidate.url)
        and url_directory(candidate.url) == attachment_directory
        and normalize_title_for_match(candidate.title)
    ]
    for candidate in same_directory_detail_hits:
        if normalize_title_for_match(candidate.title) == attachment_title:
            return candidate
    for candidate in same_directory_detail_hits:
        candidate_title = normalize_title_for_match(candidate.title)
        if candidate_title in attachment_title or attachment_title in candidate_title:
            return candidate
    return None


def parse_detail_metadata(html_content: str, category_id: str) -> dict[str, str]:
    """Extract 文号/有效性/办文单位/日期 from a CAAC detail page.

    Compatible with both legacy ``<li><b>标签：</b>值</li>`` items and the new
    JPAAS ``<div class="xxgkxx_top"><p><b>标签：</b><span>值</span></p></div>``
    layout.  The first non-empty value per label wins, and regulations prefer
    the ``CCAR部号`` field over the ministry decree number.

    Returns only the fields that were found, keyed by Document attribute.
    """
    if not html_content:
        return {}

    soup = BeautifulSoup(html_content, "lxml")
    value_by_label: dict[str, str] = {}
    for label_tag in soup.select("li > b, div.xxgkxx_top p > b"):
        label_match = re.match(r"^(.*?)[：:]\s*$", label_tag.get_text("", strip=True))
        if not label_match:
            continue
        label = re.sub(r"\s+", "", label_match.group(1))
        if label not in DETAIL_METADATA_LABELS and not label.endswith("部号"):
            continue
        sibling_span = label_tag.find_next_sibling("span")
        if sibling_span is not None:
            value = sibling_span.get_text(" ", strip=True)
        else:
            item_text = label_tag.parent.get_text("", strip=True)
            value = re.sub(r"^.*?[：:]", "", item_text, count=1).strip()
        if value and label not in value_by_label:
            value_by_label[label] = value

    regulation_part_number = next(
        (value for label, value in value_by_label.items() if label.endswith("部号")),
        "",
    )
    document_number = value_by_label.get("文号", "")
    if category_id == "13" and regulation_part_number:
        document_number = regulation_part_number

    metadata = {
        "doc_number": document_number,
        "validity": value_by_label.get("有效性", ""),
        "office_unit": value_by_label.get("办文单位", ""),
        "sign_date": normalize_date(value_by_label.get("成文日期", "")),
        "publish_date": normalize_date(value_by_label.get("发文日期", "")),
    }
    return {field_name: value for field_name, value in metadata.items() if value}


@dataclass
class Document:
    """Document data model"""
    title: str
    url: str
    category: str  # Category name (e.g., "通知公告", "民航规章")
    category_id: str  # Category ID (fl parameter)
    doc_number: str  # Document number (文号)
    office_unit: str  # Publishing unit (办文单位)
    sign_date: str = ""  # Signing date (成文日期)
    publish_date: str = ""  # Publishing date (发文日期)
    validity: str = ""  # Validity status (有效性)
    pdf_url: str = ""  # PDF attachment URL
    has_pdf: bool = False  # Whether document has PDF attachment

    def to_dict(self) -> dict:
        """Convert to dictionary"""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Document":
        """Create from dictionary"""
        return cls(
            title=data.get("title", ""),
            url=data.get("url", ""),
            category=data.get("category", ""),
            category_id=data.get("category_id", ""),
            doc_number=data.get("doc_number", ""),
            office_unit=data.get("office_unit", ""),
            sign_date=data.get("sign_date", ""),
            publish_date=data.get("publish_date", ""),
            validity=data.get("validity", ""),
            pdf_url=data.get("pdf_url", ""),
            has_pdf=data.get("has_pdf", False),
        )


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate a string to at most max_bytes UTF-8 bytes without splitting a char."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def generate_filename(document: Document, extension: str = ".pdf") -> str:
    """Generate local filename
    
    Format: {validity!}{doc_number}{title}{ext}
    Validity prefix is only added when validity is not "有效".
    """
    def sanitize(text: str) -> str:
        """Replace illegal filename characters"""
        return re.sub(r'[<>:"/\\|?*]', '_', text)

    parts = []

    validity = document.validity.strip()
    if validity and validity != "有效":
        parts.append(f"{sanitize(validity)}!")

    doc_number = sanitize(document.doc_number.strip())
    if doc_number:
        parts.append(doc_number)

    title = sanitize(document.title.strip())
    parts.append(title or "未命名文件")

    ext = extension.strip()
    if ext and not ext.startswith("."):
        ext = f".{ext}"
    ext_tail = ext.lstrip(".")

    filename = "".join(parts)
    if ext_tail:
        filename = f"{filename}.{ext_tail}"

    # Filesystem limit is 255 *bytes* on ext4 (CI runner); Chinese chars are
    # 3 bytes in UTF-8, so a 200-character cap could still produce a ~600-byte
    # name. Truncate the base on a byte budget, preserving the extension.
    max_bytes = 200
    if len(filename.encode("utf-8")) > max_bytes:
        base = "".join(parts)
        if ext_tail:
            budget = max(1, max_bytes - len(ext_tail.encode("utf-8")) - 1)
            filename = f"{_truncate_utf8(base, budget)}.{ext_tail}"
        else:
            filename = _truncate_utf8(base, max_bytes)

    return filename


def get_download_subdir(category_id: str, use_cn: bool = False) -> str:
    """Map category ID to local download subdirectory
    
    Args:
        category_id: 分类 ID
        use_cn: 是否使用中文目录名
    """
    mapping = DOWNLOAD_SUBDIRS_CN if use_cn else DOWNLOAD_SUBDIRS
    return mapping.get(category_id, "other")


def normalize_date(date_str: str) -> str:
    """Normalize date format: 2024年01月15日 -> 2024-01-15"""
    if not date_str:
        return ""
    
    match = re.match(r'(\d{4})年(\d{1,2})月(\d{1,2})日', date_str)
    if match:
        year, month, day = match.groups()
        return f"{year}-{month.zfill(2)}-{day.zfill(2)}"

    match = re.match(r'(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})', date_str)
    if match:
        year, month, day = match.groups()
        return f"{year}-{month.zfill(2)}-{day.zfill(2)}"

    if re.fullmatch(r'\d{8}', date_str):
        return f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"

    return date_str


def extract_date_from_url(url: str) -> str:
    """Extract date from URL"""
    match = re.search(r'/t(\d{4})(\d{2})(\d{2})_', url)
    if match:
        year, month, day = match.groups()
        return f"{year}-{month}-{day}"
    return ""


def _looks_like_waf_block(html_content: str) -> bool:
    """Detect CAAC cloud-protection error pages."""
    if not html_content:
        return False
    marker_count = sum(1 for marker in WAF_BLOCK_MARKERS if marker in html_content)
    return marker_count >= 2


class CaacCrawler:
    """CAAC Document Crawler"""

    def __init__(self):
        self._http_client: Optional[httpx.Client] = None
        self._playwright = None
        self._browser = None
        # Detail pages fetched for metadata are reused by the download step,
        # so each new document costs one page load instead of two.
        self._detail_html_by_url: dict[str, str] = {}
        self.last_health_report: CrawlHealthReport = CrawlHealthReport()

    def _get_http_client(self) -> httpx.Client:
        """Get HTTP client (lazy loading)"""
        if self._http_client is None:
            timeout = httpx.Timeout(
                connect=10.0,
                read=60.0,
                write=30.0,
                pool=10.0,
            )
            self._http_client = httpx.Client(
                timeout=timeout,
                headers={
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                    'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
                },
                follow_redirects=True,
            )
        return self._http_client

    def _get_browser(self):
        """Get browser instance (reuse)"""
        if self._playwright is None:
            self._playwright = sync_playwright().start()

        if self._browser is None:
            try:
                self._browser = self._playwright.chromium.launch(headless=True)
                logger.info("Browser instance started")
            except Exception:
                if self._playwright is not None:
                    self._playwright.stop()
                    self._playwright = None
                self._browser = None
                raise
        return self._browser

    def close(self):
        """Close resources"""
        if self._http_client is not None:
            self._http_client.close()
            self._http_client = None
        
        if self._browser is not None:
            self._browser.close()
            self._browser = None
        
        if self._playwright is not None:
            self._playwright.stop()
            self._playwright = None
            logger.info("Browser instance closed")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False

    def _fetch_with_browser(self, url: str, retry_count: int = 3) -> str:
        """Fetch page content using Patchright (anti-detection)"""
        last_error = None
        
        for attempt in range(retry_count):
            try:
                logger.info(f"Fetching page (attempt {attempt + 1}/{retry_count}): {url}")
                
                browser = self._get_browser()
                context = browser.new_context()
                try:
                    page = context.new_page()
                    page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    
                    try:
                        page.wait_for_selector(
                            "table.t_table, #article-content, .artcle-content, .xxgkxx_top, "
                            ".article-content, .TRS_Editor, .content",
                            timeout=10000
                        )
                    except Exception:
                        page.wait_for_timeout(2000)
                    
                    content = page.content()
                    if _looks_like_waf_block(content):
                        last_error = RuntimeError("CAAC WAF/cloud protection page returned")
                        logger.warning(
                            f"CAAC WAF/cloud protection page returned "
                            f"(attempt {attempt + 1}/{retry_count}): {len(content)} characters"
                        )
                        if attempt < retry_count - 1:
                            time.sleep(2 ** attempt)
                            continue
                        return ""
                    logger.info(f"Page fetched successfully: {len(content)} characters")
                    return content
                finally:
                    context.close()
                    
            except Exception as e:
                last_error = e
                logger.warning(f"Failed to fetch page (attempt {attempt + 1}/{retry_count}): {e}")
                if attempt < retry_count - 1:
                    time.sleep(2 ** attempt)
        
        logger.error(f"Failed to fetch page after all retries: {last_error}")
        return ""

    def _fetch_detail_html(self, url: str) -> str:
        """Fetch a detail page via httpx first, falling back to Patchright."""
        try:
            response = self._get_http_client().get(url)
            if response.status_code == 200:
                html_content = response.text or ""
                if (
                    html_content
                    and not _looks_like_waf_block(html_content)
                    and any(marker in html_content for marker in DETAIL_HTML_MARKERS)
                ):
                    return html_content
        except Exception as error:  # noqa: BLE001 - fall back to browser
            logger.debug(f"HTTP detail fetch failed, falling back to browser: {url} ({error})")
        return self._fetch_with_browser(url)

    def _random_delay(self, min_sec: float = 1.0, max_sec: float = 3.0):
        """Random delay to avoid rate limiting"""
        delay = random.uniform(min_sec, max_sec)
        logger.debug(f"Random delay {delay:.1f} seconds")
        time.sleep(delay)

    # ------------------------------------------------------------------
    # 取数层：jpaas 栏目列表（主源，覆盖 22 分类） + so-gov 统一检索（兜底）
    # ------------------------------------------------------------------

    @staticmethod
    def _merge_search_hits(primary: list[SearchHit], extra: list[SearchHit]) -> list[SearchHit]:
        """Merge two hit lists by URL, filling missing metadata from ``extra``."""
        merged: dict[str, SearchHit] = {}
        for hit in primary:
            merged.setdefault(hit.url, hit)
        for hit in extra:
            existing = merged.get(hit.url)
            if existing is None:
                merged[hit.url] = hit
                continue
            for field in ("title", "doc_date", "doc_number", "validity", "office_unit", "category_id"):
                if not getattr(existing, field, "") and getattr(hit, field, ""):
                    setattr(existing, field, getattr(hit, field))
        return list(merged.values())

    def _hit_to_document(self, hit, category_id: str) -> Document:
        """把检索结果转换成 Document。"""
        category_name = CATEGORIES.get(category_id, f"未知分类({category_id})")
        url = hit.url or ""
        is_pdf = url.lower().split("?")[0].endswith(".pdf") or hit.file_type == "pdf"
        return Document(
            title=hit.title or "",
            url=url,
            category=category_name,
            category_id=category_id,
            doc_number=hit.doc_number or "",
            office_unit=hit.office_unit or "",
            sign_date="",
            publish_date=hit.doc_date or "",
            validity=hit.validity or "",
            pdf_url=url if is_pdf else "",
            has_pdf=is_pdf,
        )

    def fetch_category(self, category_id: str, perpage: int = 50, days: Optional[int] = None) -> list[Document]:
        """抓取单个分类（内部委托给 fetch_all_categories）。"""
        return self.fetch_all_categories([category_id], perpage=perpage, days=days).get(category_id, [])

    @staticmethod
    def needs_detail_metadata(document: Document) -> bool:
        """True for 13/14/15 detail pages that have never had their metadata read."""
        if document.category_id not in DETAIL_METADATA_CATEGORIES:
            return False
        if is_attachment_url(document.url):
            return False
        return not (document.doc_number or document.validity or document.office_unit)

    @staticmethod
    def _needs_detail_visit(document: Document) -> bool:
        """True when spending a detail-page visit on this document adds information.

        JPAAS list rows omit ``办文单位`` (for 13/14/15) and ``成文日期`` (for
        14/15).  Fresh documents still missing either field get one visit;
        stale documents are skipped so a page that genuinely lacks a field is
        not re-visited on every run.
        """
        if CaacCrawler.needs_detail_metadata(document):
            return True
        if document.category_id not in DETAIL_METADATA_CATEGORIES:
            return False
        if is_attachment_url(document.url):
            return False
        missing_office_unit = not document.office_unit
        missing_sign_date = document.category_id in ("14", "15") and not document.sign_date
        if not (missing_office_unit or missing_sign_date):
            return False
        try:
            published = datetime.strptime(document.publish_date[:10], "%Y-%m-%d").date()
        except (ValueError, AttributeError):
            return False
        return (datetime.now().date() - published).days <= DETAIL_VISIT_MAX_AGE_DAYS

    def apply_detail_metadata(self, document: Document) -> bool:
        """Read 文号/有效性/办文单位/日期 from the detail page into the document."""
        self._random_delay(2.0, 5.0)
        html_content = self._fetch_detail_html(document.url)
        if not html_content:
            logger.warning(f"Detail page unavailable, metadata not filled: {document.url}")
            return False

        self._detail_html_by_url[document.url] = html_content
        metadata = parse_detail_metadata(html_content, document.category_id)
        if not metadata:
            logger.warning(f"No metadata block on detail page: {document.url}")
            return False

        for field_name, value in metadata.items():
            # 保护来自民航规章_list 的 CCAR 部号，避免被详情页部令文号覆盖
            if (
                field_name == "doc_number"
                and document.category_id == "13"
                and document.doc_number.strip().upper().startswith("CCAR")
                and not value.strip().upper().startswith("CCAR")
            ):
                continue
            setattr(document, field_name, value)
        logger.info(
            f"Detail metadata: [{document.category}] {document.doc_number or '(无文号)'} "
            f"{document.title} | 有效性={document.validity or '-'}"
        )
        return True

    def enrich_documents_with_detail_metadata(
        self,
        documents_by_category: dict[str, list[Document]],
    ) -> int:
        """Fill detail-page metadata for every 13/14/15 document still missing it.

        Returns the number of documents successfully enriched.
        """
        pending_documents = [
            document
            for category_id in DETAIL_METADATA_CATEGORIES
            for document in documents_by_category.get(category_id, [])
            if self._needs_detail_visit(document)
        ]
        if not pending_documents:
            return 0

        logger.info(f"Reading detail-page metadata for {len(pending_documents)} documents...")
        enriched_count = sum(1 for document in pending_documents if self.apply_detail_metadata(document))
        logger.info(f"Detail metadata filled: {enriched_count}/{len(pending_documents)}")
        return enriched_count

    def _resolve_orphan_attachments(
        self,
        attachment_hits: list,
        all_hits: list,
        searcher: SoGovSearch,
    ) -> tuple[list, dict[str, int]]:
        """Turn 13/14/15 attachment hits into the hits that should become documents.

        so-gov sometimes returns only the P0xxxx.pdf attachment of a standard and
        not its detail page. Dropping such hits loses the document entirely, so
        each one is resolved in this order:

        1. its detail page is already among this run's hits -> nothing to add;
        2. a title search finds the detail page -> add that detail page hit;
        3. otherwise keep the attachment itself, with the .pdf suffix removed.

        Titles starting with 附件 are supporting files of a notice; keeping them
        on their own would recreate the duplicate entries, so they are skipped.
        """
        resolved_hits = []
        outcome_counts = {"already_listed": 0, "detail_found": 0, "kept_attachment": 0, "skipped": 0}
        lookup_count = 0

        for attachment_hit in attachment_hits:
            if find_detail_hit_for_attachment(attachment_hit, all_hits):
                outcome_counts["already_listed"] += 1
                continue

            bare_title = strip_attachment_extension(attachment_hit.title)
            if not bare_title or bare_title.startswith("附件"):
                outcome_counts["skipped"] += 1
                continue

            detail_hit = None
            if lookup_count < MAX_ORPHAN_ATTACHMENT_LOOKUPS:
                lookup_count += 1
                try:
                    title_search_hits = searcher.search_title(bare_title)
                except Exception as error:  # noqa: BLE001 - fall back to the attachment
                    logger.warning(f"[so-gov] title lookup failed for {bare_title}: {error}")
                    title_search_hits = []
                detail_hit = find_detail_hit_for_attachment(attachment_hit, title_search_hits)

            if detail_hit:
                logger.info(f"[so-gov] attachment -> detail page: {bare_title} -> {detail_hit.url}")
                all_hits.append(detail_hit)
                resolved_hits.append(detail_hit)
                outcome_counts["detail_found"] += 1
                continue

            logger.warning(f"[so-gov] detail page not found, keeping attachment: {attachment_hit.url}")
            attachment_hit.title = bare_title
            resolved_hits.append(attachment_hit)
            outcome_counts["kept_attachment"] += 1

        return resolved_hits, outcome_counts

    def _fetch_jpaas_list_hits(self, wanted: set[str], days: int) -> list[SearchHit]:
        """Pull the authoritative JPAAS lists for all requested categories.

        Categories 13/14/15 widen the lookback window to
        ``JPAAS_MIN_WINDOW_DAYS`` so a skipped run cannot permanently lose
        documents; other categories use ``max(days, 14)``.  Any per-category or
        source-wide error logs a WARNING and returns whatever rows succeeded so
        the so-gov fallback can keep the run alive.
        """
        core_first = [cid for cid in ("13", "14", "15") if cid in wanted and cid in JPAAS_CATEGORY_KEYS]
        other_cats = [cid for cid in JPAAS_CATEGORY_KEYS if cid in wanted and cid not in CORE_GUARDED_CATEGORIES]
        categories = core_first + other_cats
        if not categories:
            self.last_health_report = CrawlHealthReport()
            return []
        report = CrawlHealthReport(
            checked_categories=[cid for cid in ("13", "14", "15") if cid in wanted]
        )
        self.last_health_report = report
        hits: list[SearchHit] = []
        handled_core: set[str] = set()
        fetcher = None
        try:
            fetcher = JpaasListFetcher()
            for category_id in categories:
                min_window = JPAAS_MIN_WINDOW_DAYS if category_id in DETAIL_METADATA_CATEGORIES else 14
                window = max(days, min_window)
                try:
                    items = fetcher.fetch_recent(category_id, days=window)
                except Exception as error:  # noqa: BLE001 - keep other categories and so-gov alive
                    logger.warning(f"[jpaas] list fetch failed for category {category_id}: {error}")
                    if category_id in CORE_GUARDED_CATEGORIES:
                        handled_core.add(category_id)
                        cat_name = CORE_CATEGORY_NAMES.get(
                            category_id, CATEGORIES.get(category_id, category_id)
                        )
                        report.add_issue(
                            HealthIssue(
                                severity="error",
                                code="list_fetch_failed",
                                category_id=category_id,
                                category_name=cat_name,
                                summary=f"{cat_name}({category_id}) 列表接口拉取失败",
                                detail=f"category_id={category_id} window={window}d: {error}",
                            )
                        )
                    continue
                if category_id in CORE_GUARDED_CATEGORIES:
                    raw_counts = getattr(fetcher, "last_raw_counts", None)
                    if (
                        isinstance(raw_counts, dict)
                        and category_id in raw_counts
                        and raw_counts[category_id] == 0
                    ):
                        cat_name = CORE_CATEGORY_NAMES.get(
                            category_id, CATEGORIES.get(category_id, category_id)
                        )
                        report.add_issue(
                            HealthIssue(
                                severity="error",
                                code="list_empty_raw",
                                category_id=category_id,
                                category_name=cat_name,
                                summary=f"{cat_name}({category_id}) 首包过滤前解析为 0 条",
                                detail=(
                                    f"category_id={category_id} "
                                    f"keys={JPAAS_CATEGORY_KEYS.get(category_id, ())} "
                                    "raw_page1_total=0"
                                ),
                            )
                        )
                    if category_id == "13" and getattr(fetcher, "last_reg_list_ok", None) is False:
                        reg_error = str(getattr(fetcher, "last_reg_list_error", "") or "").strip()
                        reg_rows = getattr(fetcher, "last_reg_list_rows", 0)
                        cat_name = CORE_CATEGORY_NAMES.get("13", "民航规章")
                        if reg_error:
                            report.add_issue(
                                HealthIssue(
                                    severity="error",
                                    code="reg_list_failed",
                                    category_id="13",
                                    category_name=cat_name,
                                    summary=f"{cat_name}(13) 规章元数据列表接口拉取失败",
                                    detail=f"tagId=民航规章_list: {reg_error}",
                                )
                            )
                        else:
                            report.add_issue(
                                HealthIssue(
                                    severity="error",
                                    code="reg_list_empty",
                                    category_id="13",
                                    category_name=cat_name,
                                    summary=f"{cat_name}(13) 规章元数据列表返回异常或空表",
                                    detail=f"tagId=民航规章_list: rows={reg_rows}, valid_metadata=False",
                                )
                            )
                logger.info(
                    f"[jpaas] category {CATEGORIES.get(category_id, category_id)} "
                    f"(ID: {category_id}): {len(items)} items in last {window} day(s)"
                )
                for item in items:
                    hits.append(
                        SearchHit(
                            title=item.title,
                            url=item.url,
                            doc_date=item.publish_date,
                            site_name="中国民用航空局",
                            file_type="",
                            doc_number=item.doc_number,
                            validity=item.validity,
                            office_unit=item.office_unit,
                            category_id=item.category_id or category_id,
                        )
                    )
                if category_id in CORE_GUARDED_CATEGORIES:
                    handled_core.add(category_id)
            if report.checked_categories:
                if callable(getattr(fetcher, "check_sidebar_trees", None)):
                    try:
                        tree_issues = fetcher.check_sidebar_trees(report.checked_categories)
                        for issue in tree_issues:
                            report.add_issue(issue)
                    except Exception as tree_error:  # noqa: BLE001 - keep crawl alive
                        report.add_issue(
                            HealthIssue(
                                severity="warning",
                                code="tree_fetch_failed",
                                category_id="",
                                category_name="侧边栏栏目树",
                                summary="侧边栏栏目树巡检异常",
                                detail=str(tree_error),
                            )
                        )
                pid = getattr(fetcher, "page_id", None)
                if isinstance(pid, str) and pid:
                    report.page_id_used = pid
                if getattr(fetcher, "_page_id_refreshed", False) is True:
                    report.page_id_refreshed = True
                    report.add_issue(
                        HealthIssue(
                            severity="warning",
                            code="page_id_drifted",
                            category_id="",
                            category_name="核心栏目接口",
                            summary=f"JPAAS pageId 已漂移并自动切换至 {report.page_id_used}",
                            detail=f"page_id_used={report.page_id_used}",
                        )
                    )
        except Exception as error:  # noqa: BLE001 - keep so-gov fallback alive
            logger.warning(f"[jpaas] list source unavailable: {error}")
            for category_id in report.checked_categories:
                if category_id in handled_core:
                    continue
                cat_name = CORE_CATEGORY_NAMES.get(
                    category_id, CATEGORIES.get(category_id, category_id)
                )
                report.add_issue(
                    HealthIssue(
                        severity="error",
                        code="list_fetch_failed",
                        category_id=category_id,
                        category_name=cat_name,
                        summary=f"{cat_name}({category_id}) 列表源不可用",
                        detail=f"jpaas list source unavailable: {error}",
                    )
                )
        finally:
            if fetcher is not None:
                fetcher.close()

        if report.has_errors:
            codes = ", ".join(f"{i.category_id or '-'}:{i.code}" for i in report.errors)
            logger.error(f"[jpaas] core health check ERRORS ({len(report.errors)}): {codes}")
        if report.has_warnings:
            codes = ", ".join(f"{i.category_id or '-'}:{i.code}" for i in report.warnings)
            logger.warning(f"[jpaas] core health check WARNINGS ({len(report.warnings)}): {codes}")
        return hits

    def fetch_all_categories(
        self,
        category_ids: list[str] = None,
        perpage: int = 50,
        days: Optional[int] = None,
    ) -> dict[str, list[Document]]:
        """双源拉取近 N 天文档：so-gov 统一检索 + JPAAS 官方栏目列表。

        合并时 JPAAS 权威字段（文号/有效性/发文日期/分类 ID/标题）优先于 so-gov。
        仅当 so-gov 抛出 ``SearchBannedError`` 且 JPAAS 返回 0 条时才向上抛出封禁异常。

        Args:
            category_ids: 需要返回的分类 ID 列表；None = 全部已定义分类
            perpage: 兼容旧签名，不再对新 API 生效
            days: 时间窗口天数；None 时读 SO_GOV_DAYS，再不行默认 7

        Returns:
            {category_id: [Document, ...]}
        """
        self.last_health_report = CrawlHealthReport()
        if category_ids is None:
            category_ids = list(CATEGORIES.keys())
        wanted = set(category_ids)

        if days is None:
            try:
                days = int(os.getenv("SO_GOV_DAYS", "7") or "7")
            except ValueError:
                days = 7
        if days <= 0:
            days = 7

        logger.info(f"[so-gov] Fetching last {days} day(s) via unified search...")

        hits: list[SearchHit] = []
        regular_hits: list[SearchHit] = []
        resolved_hits: list[SearchHit] = []
        orphan_attachment_hits: list[SearchHit] = []
        attachment_outcomes = {
            "already_listed": 0,
            "detail_found": 0,
            "kept_attachment": 0,
            "skipped": 0,
        }
        so_gov_ban_error: Optional[SearchBannedError] = None

        searcher = None
        try:
            searcher = SoGovSearch()
            hits = searcher.fetch_recent(days=days)

            # 13/14/15 的附件结果要先找回所属详情页，否则文号/有效性无从读取
            orphan_attachment_hits = [
                hit
                for hit in hits
                if classify_url(hit.url) in DETAIL_METADATA_CATEGORIES
                and classify_url(hit.url) in wanted
                and is_attachment_url(hit.url)
            ]
            orphan_attachment_urls = {hit.url for hit in orphan_attachment_hits}
            regular_hits = [hit for hit in hits if hit.url not in orphan_attachment_urls]
            resolved_hits, attachment_outcomes = self._resolve_orphan_attachments(
                orphan_attachment_hits, list(regular_hits), searcher
            )
        except SearchBannedError as error:
            so_gov_ban_error = error
            logger.warning(f"[so-gov] search blocked, trying jpaas list source: {error}")
        except Exception as error:  # noqa: BLE001 - fall back to jpaas
            logger.warning(f"[so-gov] search failed, falling back to jpaas: {error}")
        finally:
            if searcher is not None:
                searcher.close()

        # JPAAS 官方栏目列表覆盖全部 22 分类，且字段更权威，作为合并主源。
        jpaas_hits = self._fetch_jpaas_list_hits(wanted, days)
        jpaas_row_count = len(jpaas_hits)

        if so_gov_ban_error is not None and not jpaas_hits:
            raise so_gov_ban_error

        if jpaas_hits:
            before = len(regular_hits) + len(resolved_hits)
            merged = self._merge_search_hits(jpaas_hits, regular_hits + resolved_hits)
            logger.info(
                f"[jpaas] merged {jpaas_row_count} list rows with search hits "
                f"({before} -> {len(merged)})"
            )
            regular_hits = merged
            resolved_hits = []

        results: dict[str, list[Document]] = {cid: [] for cid in category_ids}
        counters: dict[str, int] = {}
        skipped_unknown = 0
        skipped_other = 0
        seen_urls: set[str] = set()

        for hit in regular_hits + resolved_hits:
            if hit.url in seen_urls:
                continue
            seen_urls.add(hit.url)
            cid = classify_url(hit.url)
            if (cid == UNCLASSIFIED or cid not in CATEGORIES) and hit.category_id in CATEGORIES:
                cid = hit.category_id
            if cid == UNCLASSIFIED or cid not in CATEGORIES:
                skipped_unknown += 1
                if UNCLASSIFIED in wanted:
                    results.setdefault(UNCLASSIFIED, []).append(
                        self._hit_to_document(hit, UNCLASSIFIED)
                    )
                continue
            if cid not in wanted:
                skipped_other += 1
                continue
            results[cid].append(self._hit_to_document(hit, cid))
            counters[cid] = counters.get(cid, 0) + 1

        for cid, docs in sorted(results.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 999):
            if docs:
                logger.info(
                    f"Category {CATEGORIES.get(cid, cid)} (ID: {cid}): {len(docs)} documents"
                )

        total = sum(len(v) for v in results.values())
        logger.info(
            f"Total: {total} documents from {len([k for k, v in results.items() if v])} "
            f"categories (so_gov_hits={len(hits)}, jpaas_rows={jpaas_row_count}, "
            f"unmapped_url={skipped_unknown}, "
            f"other_category={skipped_other}, attachments={len(orphan_attachment_hits)} "
            f"{attachment_outcomes})"
        )

        if total == 0:
            logger.error(
                "No documents matched any monitored category. "
                "Either both discovery sources failed, or no updates in the window. "
                "Check the [so-gov] and [jpaas] log lines above."
            )

        return results

    def _parse_list_page(self, html_content: str, category_id: str, category_name: str) -> list[Document]:
        """Parse document list page"""
        documents = []

        try:
            soup = BeautifulSoup(html_content, "lxml")
            
            # Find the main table
            table = soup.find("table", class_="t_table")
            if not table:
                tables = soup.find_all("table")
                for t in tables:
                    if t.find("th") or t.find("td", class_="tdMC"):
                        table = t
                        break

            if not table:
                logger.warning(f"Table not found for category {category_name}")
                return documents

            tbody = table.find("tbody")
            rows = tbody.find_all("tr") if tbody else table.find_all("tr")[1:]

            for row in rows:
                cells = row.find_all("td")
                if len(cells) < 2:
                    continue

                try:
                    # Find title cell (may have different class names)
                    title_cell = row.find("td", class_="tdMC") or row.find("td", class_="t_l")
                    if not title_cell and len(cells) > 1:
                        title_cell = cells[1]
                    if not title_cell:
                        continue

                    link = title_cell.find("a", href=True)
                    if not link:
                        continue

                    title = link.get_text(strip=True)
                    href = link.get("href", "")
                    full_url = urljoin(BASE_URL, href)

                    # Get document number
                    doc_number = ""
                    doc_number_cell = row.find("td", class_="strFL")
                    if doc_number_cell:
                        doc_number = doc_number_cell.get_text(strip=True)
                    elif len(cells) > 2:
                        doc_number = cells[2].get_text(strip=True)

                    # Get validity
                    validity = ""
                    validity_cell = row.find("td", class_="strGF")
                    if validity_cell:
                        validity = validity_cell.get_text(strip=True)
                    elif len(cells) > 3:
                        validity = cells[3].get_text(strip=True)

                    # Get dates
                    sign_date = ""
                    publish_date = ""
                    date_cells = row.find_all("td", class_="tdRQ")
                    if len(date_cells) >= 1:
                        sign_date = normalize_date(date_cells[0].get_text(strip=True))
                    if len(date_cells) >= 2:
                        publish_date = normalize_date(date_cells[1].get_text(strip=True))
                    
                    # Fallback: extract date from URL
                    if not publish_date:
                        publish_date = extract_date_from_url(full_url)

                    # Get office unit from detail div
                    office_unit = ""
                    detail_div = title_cell.find("div", class_="t_l_content")
                    if detail_div:
                        for li in detail_div.find_all("li"):
                            li_text = li.get_text(strip=True)
                            if "办文单位：" in li_text:
                                office_unit = li_text.replace("办文单位：", "").strip()
                            elif "发文日期：" in li_text or "发文日期:" in li_text:
                                date_text = re.sub(r"发文日期[：:]", "", li_text).strip()
                                publish_date = normalize_date(date_text) or publish_date
                            elif "有效性" in li_text and not validity:
                                validity = re.sub(r"有\s*效\s*性\s*[：:]", "", li_text).strip()

                    if title:
                        documents.append(Document(
                            title=title,
                            url=full_url,
                            category=category_name,
                            category_id=category_id,
                            doc_number=doc_number,
                            office_unit=office_unit,
                            sign_date=sign_date,
                            publish_date=publish_date,
                            validity=validity,
                        ))
                except Exception as e:
                    logger.warning(f"Failed to parse row: {e}")
                    continue

        except Exception as e:
            logger.error(f"Failed to parse list page: {e}")

        return documents

    def check_pdf_and_download(self, document: Document, save_path: str) -> bool:
        """Backward-compatible helper: download file and report PDF-only success"""
        base_path, _ = os.path.splitext(save_path)
        saved_path = self.download_document_file(document, base_path, preferred_ext=".pdf")
        return bool(saved_path and saved_path.lower().endswith(".pdf"))

    def download_document_file(
        self,
        document: Document,
        save_base_path: str,
        preferred_ext: str = ".pdf",
    ) -> Optional[str]:
        """Download attachment or fallback to text extraction.

        Returns:
            Saved local path if success, otherwise None.
        """
        logger.info(f"Checking attachment: [{document.category}] {document.doc_number} {document.title}")

        try:
            # 检索结果本身就是附件直链时（pdf/doc/docx/xls/zip/...），跳过
            # 详情页直接下载。此前只认 .pdf，导致孤立 doc/docx 附件被当成
            # 详情页解析，最终错误地保存成 .txt。
            if document.url and is_attachment_url(document.url):
                ext = self._guess_file_extension(document.url, preferred_ext)
                direct_path = f"{save_base_path}{ext}"
                if self._download_binary_file(document.url, direct_path):
                    if ext.lower() == ".pdf":
                        document.pdf_url = document.url
                        document.has_pdf = True
                    else:
                        document.pdf_url = ""
                        document.has_pdf = False
                    return direct_path
                logger.warning(f"Direct attachment download failed: {document.url}")

            html_content = self._detail_html_by_url.get(document.url, "")
            if not html_content:
                self._random_delay(0.5, 1.5)
                html_content = self._fetch_detail_html(document.url)

            if not html_content:
                logger.warning("Failed to access detail page")
                return None

            soup = BeautifulSoup(html_content, "lxml")
            file_links = self._collect_attachment_links(soup, document.url)
            if self._is_partial_annex_page(soup, document.title, file_links):
                logger.info(
                    f"Partial annex page detected ({len(file_links)} non-PDF attachment(s)), "
                    f"saving full text instead: {document.url}"
                )
                attachment_link = None
            else:
                attachment_link = self._find_attachment_link(soup, document.url)

            if attachment_link:
                file_ext = self._guess_file_extension(attachment_link, preferred_ext)
                save_path = f"{save_base_path}{file_ext}"

                if self._download_binary_file(attachment_link, save_path, referer=document.url):
                    if file_ext.lower() == ".pdf":
                        document.pdf_url = attachment_link
                        document.has_pdf = True
                    else:
                        document.pdf_url = ""
                        document.has_pdf = False
                    return save_path

                logger.warning(f"Attachment download failed, fallback to text: {attachment_link}")
            else:
                logger.debug(f"No attachment link found: {document.url}")

            txt_path = f"{save_base_path}.txt"
            if self._extract_and_save_text_content(document, soup, txt_path):
                document.pdf_url = ""
                document.has_pdf = False
                return txt_path

            return None
        except Exception as e:
            logger.error(f"Failed to download document file: {e}")
            return None

    def _is_valid_binary(self, body: bytes, ext: str) -> bool:
        """Validate downloaded binary content (reject WAF/HTML responses)."""
        if len(body) < 1024:
            return False

        ext = ext.lower()
        if ext == ".pdf":
            return body[:4] == b"%PDF"
        if ext in (".docx", ".xlsx", ".pptx", ".ofd", ".zip"):
            return body[:2] == b"PK"
        if ext in (".doc", ".xls", ".ppt", ".wps"):
            return body[:4] == b"\xd0\xcf\x11\xe0"
        if ext == ".rar":
            return body[:4] == b"Rar!"
        # Unknown extension: still reject obvious HTML/XML error pages, which
        # the WAF returns with HTTP 200 and which used to be saved as if valid.
        head = body[:512].lstrip().lower()
        if head.startswith(b"<") or b"<html" in head or b"<!doctype" in head:
            return False
        return True

    def _save_binary_body(self, body: bytes, save_path: str) -> bool:
        """Write and validate binary content to disk."""
        ext = os.path.splitext(save_path)[1]
        if not self._is_valid_binary(body, ext):
            logger.warning(f"Downloaded content invalid ({len(body)} bytes): {save_path}")
            return False

        os.makedirs(os.path.dirname(save_path) or ".", exist_ok=True)
        with open(save_path, "wb") as f:
            f.write(body)
        logger.info(f"File saved: {save_path} ({len(body) / 1024:.1f} KB)")
        return True

    def _download_via_browser_context(
        self,
        context,
        file_url: str,
        save_path: str,
        referer: str = "",
    ) -> bool:
        """Download binary file using browser request context (WAF-safe)."""
        logger.info(f"Downloading via browser: {file_url}")
        try:
            headers = {"Referer": referer} if referer else None
            response = context.request.get(file_url, timeout=60000, headers=headers)
            if response.status != 200:
                logger.warning(f"Browser download failed: HTTP {response.status}")
                return False
            return self._save_binary_body(response.body(), save_path)
        except Exception as e:
            logger.warning(f"Browser download exception: {e}")
            if os.path.exists(save_path):
                os.remove(save_path)
            return False

    def _download_binary_file(
        self,
        file_url: str,
        save_path: str,
        referer: str = "",
    ) -> bool:
        """Download binary file: browser session first, httpx as fallback."""
        if referer:
            context = None
            try:
                browser = self._get_browser()
                context = browser.new_context()
                page = context.new_page()
                page.goto(referer, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(1000)
                if self._download_via_browser_context(context, file_url, save_path, referer=referer):
                    return True
            except Exception as e:
                logger.warning(f"Browser download setup failed: {e}")
            finally:
                if context is not None:
                    context.close()

        logger.info(f"Downloading via HTTP: {file_url}")
        try:
            headers = {"Referer": referer} if referer else None
            timeout = httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=10.0)
            with self._get_http_client().stream(
                "GET", file_url, headers=headers, timeout=timeout
            ) as response:
                if response.status_code != 200:
                    logger.warning(f"Download failed: HTTP {response.status_code}")
                    return False

                content_length = response.headers.get("content-length")
                if content_length:
                    logger.info(f"File size: {int(content_length) / 1024:.1f} KB")

                chunks = []
                for chunk in response.iter_bytes(chunk_size=8192):
                    chunks.append(chunk)

            body = b"".join(chunks)
            if not self._save_binary_body(body, save_path):
                if os.path.exists(save_path):
                    os.remove(save_path)
                return False
            return True
        except Exception as e:
            logger.warning(f"Download exception: {e}")
            if os.path.exists(save_path):
                os.remove(save_path)
            return False

    def _guess_file_extension(self, file_url: str, default_ext: str = ".pdf") -> str:
        """Guess extension from URL, fallback to default"""
        match = re.search(
            r"\.(pdf|docx?|xlsx?|pptx?|wps|ofd|zip|rar)($|[?#])", file_url, re.I
        )
        if match:
            return f".{match.group(1).lower()}"

        ext = default_ext.strip() if default_ext else ".pdf"
        if ext and not ext.startswith("."):
            ext = f".{ext}"
        return ext or ".pdf"

    def _find_attachment_link(self, soup: BeautifulSoup, doc_url: str) -> Optional[str]:
        """Find the most likely downloadable attachment link in a detail page.

        Links are scored rather than taking the first match: CAAC detail pages
        mix real attachments with "related document" links, and a container may
        hold several file links. Preference order: same directory as the detail
        page, anchor text mentioning 附件/下载, and PDF files.
        """
        doc_dir = url_directory(doc_url)
        best_url = ""
        best_score = 0

        def score_link(href: str, text: str) -> int:
            if not href:
                return 0
            full_url = self._build_full_url(href, doc_url)
            if not full_url:
                return 0
            path = urlparse(full_url).path.lower()
            is_file = bool(ATTACHMENT_URL_PATTERN.search(path))
            if not is_file and not any(k in text for k in ("附件", "下载")):
                return 0
            score = 0
            if is_file:
                score += 2
            if path.endswith(".pdf"):
                score += 1
            if url_directory(full_url) == doc_dir:
                score += 2
            if "附件" in text or "下载" in text:
                score += 2
            if "/xxgk/" in href.lower():
                score += 1
            if "/cms_files/" in path or "/attach/" in path:
                score += 2
            if href.lower().startswith("http"):
                score += 1
            if any(k in text for k in ("相关链接", "相关政策", "相关新闻")):
                score -= 5
            return score

        def consider(href: str, text: str) -> None:
            nonlocal best_url, best_score
            score = score_link(href, text)
            if score > best_score:
                full_url = self._build_full_url(href, doc_url)
                if full_url:
                    best_url = full_url
                    best_score = score

        # 1) Links in the container that holds an "附件" label (usual layout).
        for text_node in soup.find_all(string=re.compile(r"附件[：:]?")):
            parent = text_node.parent
            if not parent:
                continue
            container = parent.parent or parent
            for link in container.find_all("a", limit=10):
                consider(link.get("href", ""), link.get_text(" ", strip=True))

        # 2) Every link on the page, including onclick-embedded URLs.
        for link in soup.find_all("a"):
            href = link.get("href", "") or ""
            text = link.get_text(" ", strip=True)
            consider(href, text)
            onclick = link.get("onclick", "") or ""
            if not onclick:
                continue
            match = re.search(
                r"['\"]([^'\"]*(?:\.pdf|\.docx?|\.xlsx?|\.wps|\.ofd|\.zip|\.rar|download|attachment)[^'\"]*)['\"]",
                onclick,
                re.I,
            )
            if match:
                consider(match.group(1), text)

        # 3) Last resort: a file-looking link even without useful anchor text.
        if best_score < 2:
            for link in soup.find_all("a", href=ATTACHMENT_URL_PATTERN):
                full_url = self._build_full_url(link.get("href", ""), doc_url)
                if full_url:
                    return full_url

        return best_url

    def _collect_attachment_links(self, soup: BeautifulSoup, doc_url: str) -> list[tuple[str, str]]:
        """Collect deduplicated downloadable attachment links (name, full_url)."""
        collected: list[tuple[str, str]] = []
        seen_urls: set[str] = set()
        for link in soup.find_all("a", href=True):
            href = link.get("href", "") or ""
            text = re.sub(r"\s+", " ", link.get_text(" ", strip=True)).strip()
            if any(k in text for k in ("相关链接", "相关政策", "相关新闻")):
                continue
            full_url = self._build_full_url(href, doc_url)
            if not full_url or full_url in seen_urls:
                continue
            path = urlparse(full_url).path.lower()
            if not (ATTACHMENT_URL_PATTERN.search(path) or "/attach/" in path):
                continue
            seen_urls.add(full_url)
            name = text or os.path.basename(path) or full_url
            collected.append((name, full_url))
        return collected

    @staticmethod
    def _extract_body_node_text(node) -> str:
        """Return text of a content container after removing ``div.xxgkxx_top``."""
        cloned = BeautifulSoup(str(node), "lxml")
        for top in cloned.select("div.xxgkxx_top"):
            top.decompose()
        return cloned.get_text(separator="\n", strip=True)

    def _is_partial_annex_page(
        self,
        soup: BeautifulSoup,
        document_title: str,
        file_links: list[tuple[str, str]],
    ) -> bool:
        """True when a page has full article text plus partial non-PDF annex files."""
        if not file_links:
            return False
        if any(urlparse(url).path.lower().endswith(".pdf") for _, url in file_links):
            return False

        container = (
            soup.find("div", class_="artcle-content")
            or soup.find(id="article-content")
            or soup.find("div", class_="content")
            or soup.find("div", class_="article")
        )
        if container is None:
            return False
        body_text = self._extract_body_node_text(container)
        if len(body_text) < 1000:
            return False

        if len(file_links) >= 2:
            return True
        if any(re.sub(r"\s+", "", name).startswith("附件") for name, _ in file_links):
            return True

        norm_title = normalize_title_for_match(document_title)
        has_regulation_markers = any(m in body_text for m in ("第一条", "第一章", "总则"))
        if has_regulation_markers and norm_title:
            for name, _ in file_links:
                norm_name = normalize_title_for_match(name)
                if norm_name and norm_name not in norm_title and norm_title not in norm_name:
                    return True
        return False

    def _extract_and_save_text_content(self, document: Document, soup: BeautifulSoup, txt_path: str) -> bool:
        """Extract main text from detail page and save as .txt"""
        try:
            attachment_links = self._collect_attachment_links(soup, document.url)
            content_text = ""

            main_content = (
                soup.find("div", class_="artcle-content")
                or soup.find(id="article-content")
                or soup.find("div", class_="content")
                or soup.find("div", class_="main-content")
            )
            if main_content:
                content_text = self._extract_body_node_text(main_content)

            if not content_text:
                article_content = soup.find("div", class_="article") or soup.find("article")
                if article_content:
                    content_text = self._extract_body_node_text(article_content)

            if not content_text:
                for div in soup.find_all("div"):
                    div_text = div.get_text(strip=True)
                    if len(div_text) > 500 and ("第一条" in div_text or "总则" in div_text or "第一章" in div_text):
                        content_text = self._extract_body_node_text(div)
                        break

            if not content_text:
                for element in soup.find_all(["nav", "header", "footer", "aside"]):
                    element.decompose()
                body_content = soup.find("body")
                if body_content:
                    full_text = body_content.get_text(separator="\n", strip=True)
                    title = document.title or ""
                    if title and title in full_text:
                        content_text = full_text[full_text.find(title):]
                    else:
                        content_text = full_text

            if not content_text:
                logger.warning(f"No text content extracted: {document.url}")
                return False

            lines = [line.strip() for line in content_text.split("\n") if line.strip()]
            normalized = "\n".join(lines)
            if len(normalized) > 50000:
                normalized = normalized[:50000] + "\n\n[内容过长，已截取前50KB]"
            if attachment_links:
                annex_lines = [f"- {name}: {url}" for name, url in attachment_links]
                normalized = f"{normalized}\n\n相关附件链接:\n" + "\n".join(annex_lines)

            os.makedirs(os.path.dirname(txt_path) or ".", exist_ok=True)
            with open(txt_path, "w", encoding="utf-8", newline="\n") as f:
                f.write(f"文档标题: {document.title}\n")
                f.write(f"文档链接: {document.url}\n")
                f.write(f"提取时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write("=" * 50 + "\n\n")
                f.write(normalized)

            logger.info(f"Text saved: {txt_path}")
            return True
        except Exception as e:
            logger.warning(f"Failed to extract text content: {e}")
            return False

    def _build_full_url(self, link: str, doc_url: str) -> str:
        """Resolve a possibly relative link against the detail-page URL."""
        if not link:
            return ""

        link = link.strip()
        if link.startswith("#"):
            return ""
        scheme = urlparse(link).scheme.lower()
        if scheme and scheme not in ("http", "https"):
            return ""

        # urljoin handles absolute/protocol-relative/relative-query links,
        # "../" segments and doc_urls that already carry a query string.
        full_url = urljoin(doc_url, link)
        parsed = urlparse(full_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return ""
        return full_url


# Legacy compatibility - map old types to new categories
def get_legacy_doc_type(category_id: str) -> str:
    """Map category ID to legacy doc_type for backward compatibility"""
    mapping = {
        "13": "regulation",
        "14": "normative",
        "15": "standard",
    }
    return mapping.get(category_id, "document")
