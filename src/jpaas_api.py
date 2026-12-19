#!/usr/bin/env python3
"""CAAC 新版 jpaas 信息公开列表服务客户端。

2026-12 起民航局网站改版为 JPAAS 门户，旧 ``/was5/web/search`` 返回 HTTP 404，
``/XXGK/XXGK/`` 栏目已迁移到 ``/xxgk/fdzdgknr/``。全部 22 个信息公开分类均由
``/api-gateway/jpaas-publish-server/front/page/build/unit`` 接口按日期倒序提供。

- 通用分类使用 ``tagId="组配分类list"``，``paramJson.search`` 为 JSON 字符串：
  ``{"xxgkId": "<key>", "xxgkType": "xxgk_combination", "className": ""}``；
- ``民航规章(13)`` 额外合并 ``tagId="民航规章_list"`` 补齐 ``CCAR部号`` 与 ``有效性``。
"""

from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup
from loguru import logger

from .search_api import normalize_caac_url
from .was5_api import normalize_date

BASE_URL = "https://www.caac.gov.cn"
JPAAS_UNIT_URL = "https://www.caac.gov.cn/api-gateway/jpaas-publish-server/front/page/build/unit"
# 注意官方接口参数拼写就是 "bulidstatic"，不可改为 "buildstatic"
JPAAS_BASE_PARAMS: dict[str, str] = {
    "parseType": "bulidstatic",
    "webId": "K80A50hQWWMiQ0fSgpGOd",
    "tplSetId": "amnivboUaoS4g1mqd2u8A",
    "pageType": "column",
    "editType": "null",
    "pageId": "bM9vZhCHZxG2o47yi2M4p",
    "unitType": "ajax-xxgk",
}
JPAAS_CATEGORY_KEYS: dict[str, tuple[str, ...]] = {
    "9": ("1",),
    "10": ("2", "25", "26"),
    "11": ("3",),
    "12": ("4",),
    "47": ("5", "24"),
    "13": ("6",),
    "14": ("7",),
    "15": ("8",),
    "16": ("9",),
    "17": ("10",),
    "18": ("9-5",),
    "19": ("12",),
    "20": ("13",),
    "21": ("14",),
    "22": ("15",),
    "23": ("16",),
    "24": ("17",),
    "25": ("18",),
    "26": ("19",),
    "27": ("20",),
    "28": ("21",),
    "29": ("22",),
}

TAG_COMBINATION = "组配分类list"
TAG_REGULATION = "民航规章_list"
DEFAULT_REFERER = "https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/index.html"
DEFAULT_TIMEOUT = 25.0
DEFAULT_MAX_PAGES = 10
DEFAULT_REG_MAX_PAGES = 30
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


@dataclass
class JpaasItem:
    """One row parsed from a JPAAS category or regulation table."""

    title: str
    url: str
    publish_date: str = ""
    doc_number: str = ""
    validity: str = ""
    office_unit: str = ""
    category_id: str = ""


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").replace("\xa0", " ")).strip()


def _today() -> date:
    """Today's date; separated so tests can pin the clock."""
    return date.today()


def _normalize_href(href: str) -> str:
    raw = (href or "").strip()
    if not raw or raw.startswith("#"):
        return ""
    joined = urljoin(BASE_URL, raw)
    normalized = normalize_caac_url(joined)
    if not normalized.startswith(("http://", "https://")):
        return ""
    return normalized


def _iter_table_rows(html: str):
    soup = BeautifulSoup(html, "lxml")
    table = soup.find("table", class_="doc-table") or soup.find("table")
    if table is None:
        return []
    tbody = table.find("tbody")
    return tbody.find_all("tr") if tbody else table.find_all("tr")


def _extract_title_and_url(row) -> tuple[str, str]:
    link = row.find("a", href=True)
    if link is None:
        return "", ""
    url = _normalize_href(link.get("href") or "")
    if not url:
        return "", ""
    title = _clean(link.get("title") or "") or _clean(link.get_text(" ", strip=True))
    return title, url


def parse_combination_rows(html: str, category_id: str) -> list[JpaasItem]:
    """解析 ``组配分类list`` 返回的 HTML 表格（序号 | 名称 | 发文日期 | [文号]）。"""
    if not html:
        return []
    items: list[JpaasItem] = []
    seen_urls: set[str] = set()

    for row in _iter_table_rows(html):
        cells = row.find_all("td")
        if len(cells) < 3:
            continue
        title, url = _extract_title_and_url(row)
        if not title or url in seen_urls:
            continue
        seen_urls.add(url)

        publish_date = normalize_date(_clean(cells[2].get_text(" ", strip=True)))
        doc_number = _clean(cells[3].get_text(" ", strip=True)) if len(cells) >= 4 else ""
        items.append(
            JpaasItem(
                title=title,
                url=url,
                publish_date=publish_date,
                doc_number=doc_number,
                category_id=category_id,
            )
        )
    return items


def parse_regulation_rows(html: str) -> list[JpaasItem]:
    """解析 ``民航规章_list`` 返回的 HTML 表格（序号 | 名称 | CCAR部号 | 有效性）。"""
    if not html:
        return []
    items: list[JpaasItem] = []
    seen_urls: set[str] = set()

    for row in _iter_table_rows(html):
        cells = row.find_all("td")
        if len(cells) < 3:
            continue
        title, url = _extract_title_and_url(row)
        if not title or url in seen_urls:
            continue
        seen_urls.add(url)

        doc_number = _clean(cells[2].get_text(" ", strip=True))
        validity = _clean(cells[3].get_text(" ", strip=True)) if len(cells) >= 4 else ""
        items.append(
            JpaasItem(
                title=title,
                url=url,
                doc_number=doc_number,
                validity=validity,
                category_id="13",
            )
        )
    return items


def _is_short_page(row_count: int, page_size: int) -> bool:
    # 实测 pageSize=100 时服务端可能仅返回 99 行，大页尺寸预留 2 行容差。
    if page_size >= 50:
        return row_count < page_size - 2
    return row_count < page_size


class JpaasListFetcher:
    """抓取新版 JPAAS 信息公开分类列表（覆盖全部 22 分类）。"""

    def __init__(
        self,
        timeout: float = DEFAULT_TIMEOUT,
        min_delay: float = 0.5,
        max_delay: float = 1.2,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self.timeout = timeout
        self.min_delay = min_delay
        self.max_delay = max_delay
        self._client = client
        self._has_requested = False

    def __enter__(self) -> "JpaasListFetcher":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self.close()
        return False

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                timeout=self.timeout,
                follow_redirects=True,
                headers={"User-Agent": UA, "Referer": DEFAULT_REFERER},
            )
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def _pace(self) -> None:
        if not self._has_requested or self.max_delay <= 0:
            return
        low = max(0.0, min(self.min_delay, self.max_delay))
        high = max(low, self.max_delay)
        time.sleep(random.uniform(low, high))

    def _fetch_unit_html(self, tag_id: str, param_json: dict, retries: int = 3) -> str:
        params = dict(JPAAS_BASE_PARAMS)
        params["tagId"] = tag_id
        params["paramJson"] = json.dumps(param_json, ensure_ascii=False)
        last_error: Optional[Exception] = None
        response = None
        for attempt in range(1, max(1, retries) + 1):
            self._pace()
            try:
                response = self.client.get(JPAAS_UNIT_URL, params=params)
                self._has_requested = True
                break
            except (httpx.TransportError,) as exc:
                self._has_requested = True
                last_error = exc
                if attempt >= retries:
                    raise
                logger.warning(
                    f"[jpaas] transient transport error for tagId={tag_id} "
                    f"(attempt {attempt}/{retries}): {exc}; retrying..."
                )
                time.sleep(attempt * 1.5)
        if response is None:
            raise last_error or RuntimeError(f"jpaas unit failed for tagId={tag_id}")

        if response.status_code != 200:
            raise RuntimeError(f"jpaas unit HTTP {response.status_code} for tagId={tag_id}")

        payload = response.json()
        if not isinstance(payload, dict) or not payload.get("success"):
            msg = payload.get("message", "") if isinstance(payload, dict) else ""
            raise RuntimeError(f"jpaas unit rejected for tagId={tag_id}: {msg or 'success=false'}")

        data = payload.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("html"), str):
            raise RuntimeError(f"jpaas unit missing data.html for tagId={tag_id}")
        return data["html"]

    @staticmethod
    def _combination_param(key: str, page: int, page_size: int) -> dict:
        return {
            "pageNo": page,
            "pageSize": page_size,
            "search": json.dumps(
                {"xxgkId": key, "xxgkType": "xxgk_combination", "className": ""},
                ensure_ascii=False,
            ),
        }

    def _merge_regulation_metadata(
        self,
        collected: dict[str, JpaasItem],
        page_size: int,
        max_pages: int,
        stop_on_short_page: bool,
    ) -> None:
        target_urls = set(collected.keys())
        matched_urls: set[str] = set()
        seen_urls: set[str] = set()
        reg_page_size = max(page_size, 20)

        for page in range(1, max_pages + 1):
            try:
                html = self._fetch_unit_html(
                    TAG_REGULATION,
                    {"pageNo": page, "pageSize": reg_page_size, "search": "{}"},
                )
            except Exception as error:  # noqa: BLE001 - 保留已抓到的组配列表条目
                logger.warning(f"[jpaas] regulation list page {page} failed: {error}")
                break

            rows = parse_regulation_rows(html)
            if not rows:
                break

            added_new = False
            for row in rows:
                if row.url not in seen_urls:
                    seen_urls.add(row.url)
                    added_new = True
                target = collected.get(row.url)
                if target is None:
                    continue
                if row.doc_number:
                    target.doc_number = row.doc_number
                if row.validity:
                    target.validity = row.validity
                matched_urls.add(row.url)

            logger.debug(
                f"[jpaas] regulation list page {page}: {len(rows)} rows, "
                f"matched={len(matched_urls)}/{len(target_urls)}"
            )
            if matched_urls >= target_urls or not added_new:
                break
            if stop_on_short_page and _is_short_page(len(rows), reg_page_size):
                break

    def fetch_recent(
        self,
        category_id: str,
        days: Optional[int] = None,
        page_size: int = 20,
        max_pages: Optional[int] = None,
    ) -> list[JpaasItem]:
        """按日期窗口抓取指定分类的最新条目（日期倒序）。"""
        keys = JPAAS_CATEGORY_KEYS.get(category_id)
        if not keys:
            return []

        cutoff = ""
        if days is not None and days > 0:
            cutoff = (_today() - timedelta(days=days)).isoformat()
        page_limit = max_pages if max_pages is not None and max_pages > 0 else DEFAULT_MAX_PAGES
        collected: dict[str, JpaasItem] = {}

        for key in keys:
            seen_for_key: set[str] = set()
            for page in range(1, page_limit + 1):
                html = self._fetch_unit_html(
                    TAG_COMBINATION,
                    self._combination_param(key, page, page_size),
                )
                rows = parse_combination_rows(html, category_id)
                if not rows:
                    break

                added_new = False
                page_fresh = 0
                for row in rows:
                    if row.url not in seen_for_key:
                        seen_for_key.add(row.url)
                        added_new = True
                    if not row.publish_date:
                        if page <= 2 and row.url not in collected:
                            collected[row.url] = row
                            page_fresh += 1
                        continue
                    if cutoff and row.publish_date < cutoff:
                        continue
                    if row.url not in collected:
                        collected[row.url] = row
                        page_fresh += 1

                dated = [row.publish_date for row in rows if row.publish_date]
                logger.debug(
                    f"[jpaas] category {category_id} key={key} page={page}: "
                    f"{len(rows)} rows, {page_fresh} in window"
                )
                if not added_new or _is_short_page(len(rows), page_size):
                    break
                if cutoff and dated and max(dated) < cutoff:
                    break
                if not dated and page >= 2:
                    break

        if category_id == "13" and collected:
            reg_limit = (
                max_pages if max_pages is not None and max_pages > 0 else DEFAULT_REG_MAX_PAGES
            )
            self._merge_regulation_metadata(
                collected,
                page_size=page_size,
                max_pages=reg_limit,
                stop_on_short_page=True,
            )

        items = list(collected.values())
        items.sort(key=lambda item: item.publish_date, reverse=True)
        return items

    def fetch_all_items(
        self,
        category_id: str,
        page_size: int = 100,
        max_pages: int = 50,
    ) -> list[JpaasItem]:
        """全量翻页抓取某分类全部条目（供历史 URL 迁移脚本使用）。"""
        keys = JPAAS_CATEGORY_KEYS.get(category_id)
        if not keys:
            return []

        collected: dict[str, JpaasItem] = {}
        for key in keys:
            seen_for_key: set[str] = set()
            for page in range(1, max_pages + 1):
                html = self._fetch_unit_html(
                    TAG_COMBINATION,
                    self._combination_param(key, page, page_size),
                )
                rows = parse_combination_rows(html, category_id)
                if not rows:
                    break

                added_new = False
                for row in rows:
                    if row.url not in seen_for_key:
                        seen_for_key.add(row.url)
                        added_new = True
                    collected.setdefault(row.url, row)

                logger.debug(
                    f"[jpaas] fetch_all category {category_id} key={key} page={page}: "
                    f"{len(rows)} rows, total={len(collected)}"
                )
                # 实测 pageSize=100 可能返回 99 行，仅当空页或无新增 URL 或达上限时停止
                if not added_new:
                    break

        if category_id == "13" and collected:
            self._merge_regulation_metadata(
                collected,
                page_size=page_size,
                max_pages=max_pages,
                stop_on_short_page=False,
            )

        items = list(collected.values())
        items.sort(key=lambda item: item.publish_date, reverse=True)
        return items
