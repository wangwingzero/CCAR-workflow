import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import main as src_main
from src.crawler import Document
from src.jpaas_api import CrawlHealthReport, HealthIssue
from src.main import (
    MAX_DOWNLOAD_ATTEMPTS,
    _carry_over_known_metadata,
    _collect_metadata_repair_targets,
    _filter_documents_by_category,
    _find_missing_r2_urls,
    _has_health_issues,
    _load_download_retries,
    _parse_category_filter,
    _retry_documents_by_category,
    _save_download_retries,
    _select_download_documents,
    _select_metadata_backfilled_documents,
    _select_notify_attachments,
    _update_download_retries,
    _write_health_report,
)
from src.storage import ChangeResult, StorageState


def make_doc(url: str, category_id: str = "13") -> Document:
    return Document(
        title=f"Doc {url}",
        url=url,
        category="民航规章",
        category_id=category_id,
        doc_number="",
        office_unit="",
    )


class DownloadSelectionTests(unittest.TestCase):
    def test_updated_documents_are_skipped_by_default(self):
        new_doc = make_doc("https://example.test/new")
        updated_doc = make_doc("https://example.test/updated")

        selected = _select_download_documents(
            {"13": [new_doc]},
            {"13": [updated_doc]},
        )

        self.assertEqual({"13": [new_doc]}, selected)

    def test_updated_documents_can_be_included_explicitly(self):
        new_doc = make_doc("https://example.test/new")
        updated_doc = make_doc("https://example.test/updated")

        selected = _select_download_documents(
            {"13": [new_doc]},
            {"13": [updated_doc]},
            include_updated=True,
        )

        self.assertEqual({"13": [new_doc, updated_doc]}, selected)


class R2UrlValidationTests(unittest.TestCase):
    def test_reports_downloaded_pdf_urls_missing_from_r2_map(self):
        missing = _find_missing_r2_urls(
            {
                "https://example.test/has-url",
                "https://example.test/missing-url",
            },
            {
                "https://example.test/has-url": "https://files.example.test/doc.pdf",
            },
        )

        self.assertEqual(["https://example.test/missing-url"], missing)


class NotifyCategoryFilterTests(unittest.TestCase):
    def test_parse_category_filter_ignores_blank_items(self):
        self.assertEqual({"13", "14", "15"}, _parse_category_filter(" 13,14 , 15 , "))

    def test_parse_category_filter_empty_means_no_filter(self):
        self.assertEqual(set(), _parse_category_filter(None))
        self.assertEqual(set(), _parse_category_filter(""))

    def test_filter_keeps_only_selected_categories(self):
        documents = {
            "9": [make_doc("https://example.test/notice", "9")],
            "13": [make_doc("https://example.test/ccar", "13")],
            "15": [make_doc("https://example.test/standard", "15")],
        }

        filtered = _filter_documents_by_category(documents, {"13", "15"})

        self.assertEqual(["13", "15"], sorted(filtered))
        self.assertEqual(documents["13"], filtered["13"])

    def test_empty_filter_keeps_every_category(self):
        documents = {
            "9": [make_doc("https://example.test/notice", "9")],
            "13": [make_doc("https://example.test/ccar", "13")],
        }

        self.assertEqual(documents, _filter_documents_by_category(documents, set()))

    def test_filter_without_matches_returns_empty_mapping(self):
        documents = {"9": [make_doc("https://example.test/notice", "9")]}

        self.assertEqual({}, _filter_documents_by_category(documents, {"13", "14", "15"}))

    def test_attachments_without_filter_keep_everything(self):
        by_category = {
            "9": ["downloads/other/notice.pdf"],
            "13": ["downloads/regulation/ccar.pdf"],
        }

        selected = _select_notify_attachments(
            ["downloads/other/notice.pdf", "downloads/regulation/ccar.pdf"],
            by_category,
            set(),
        )

        self.assertEqual(
            ["downloads/other/notice.pdf", "downloads/regulation/ccar.pdf"], selected
        )

    def test_attachments_are_limited_to_notified_categories(self):
        selected = _select_notify_attachments(
            [
                "downloads/other/notice.pdf",
                "downloads/regulation/ccar.pdf",
                "downloads/specification/standard.pdf",
            ],
            {
                "9": ["downloads/other/notice.pdf"],
                "13": ["downloads/regulation/ccar.pdf"],
                "15": ["downloads/specification/standard.pdf"],
            },
            {"13", "14", "15"},
        )

        self.assertEqual(
            ["downloads/regulation/ccar.pdf", "downloads/specification/standard.pdf"],
            selected,
        )


class DetailMetadataHelperTests(unittest.TestCase):
    def test_carry_over_reuses_stored_doc_number_for_known_url(self):
        crawled = make_doc("https://example.test/15/known", "15")
        stored_rows = {
            "15": [{
                "url": "https://example.test/15/known",
                "doc_number": "MH/T 4067-2026",
                "validity": "有效",
                "office_unit": "航空器适航审定司",
                "publish_date": "2026-10-23",
            }],
        }

        carried_count = _carry_over_known_metadata({"15": [crawled]}, stored_rows)

        self.assertEqual(1, carried_count)
        self.assertEqual("MH/T 4067-2026", crawled.doc_number)
        self.assertEqual("有效", crawled.validity)
        self.assertEqual("2026-10-23", crawled.publish_date)

    def test_carry_over_ignores_rows_that_never_had_metadata(self):
        crawled = make_doc("https://example.test/15/known", "15")
        stored_rows = {"15": [{"url": "https://example.test/15/known", "doc_number": ""}]}

        self.assertEqual(0, _carry_over_known_metadata({"15": [crawled]}, stored_rows))
        self.assertEqual("", crawled.doc_number)

    def test_backfilled_selection_only_picks_newly_numbered_rows(self):
        newly_numbered = make_doc("https://example.test/15/a", "15")
        newly_numbered.doc_number = "MH/T 4067-2026"
        already_numbered = make_doc("https://example.test/15/b", "15")
        already_numbered.doc_number = "MH/T 4068-2026"
        stored_rows = {
            "15": [
                {"url": "https://example.test/15/a", "doc_number": ""},
                {"url": "https://example.test/15/b", "doc_number": "MH/T 4068-2026"},
            ],
        }

        selected = _select_metadata_backfilled_documents(
            {"15": [newly_numbered, already_numbered]}, stored_rows
        )

        self.assertEqual({"15": [newly_numbered]}, selected)

    def test_repair_targets_split_attachments_from_rows_missing_metadata(self):
        stored_rows = {
            "15": [
                {"url": "http://www.caac.gov.cn/XXGK/XXGK/BZGF/HYBZ/202611/P020261109628802830918.pdf",
                 "category_id": "15", "title": "航班唯一飞行标识符数据规范.pdf"},
                {"url": "http://www.caac.gov.cn/XXGK/XXGK/BZGF/HYBZ/202611/t20261109_232033.html",
                 "category_id": "15", "title": "航班唯一飞行标识符数据规范"},
                {"url": "http://www.caac.gov.cn/XXGK/XXGK/BZGF/HYBZ/202610/t20261015_231865.html",
                 "category_id": "15", "title": "已有文号", "doc_number": "MH/T 4066-2026"},
            ],
            "9": [
                {"url": "http://www.caac.gov.cn/XXGK/XXGK/TZTG/202611/P020261109449420328523.pdf",
                 "category_id": "9", "title": "通知公告附件.pdf"},
            ],
        }

        missing_metadata, attachment_urls = _collect_metadata_repair_targets(stored_rows)

        self.assertEqual(
            {"http://www.caac.gov.cn/XXGK/XXGK/BZGF/HYBZ/202611/P020261109628802830918.pdf"},
            attachment_urls,
        )
        self.assertEqual(
            ["http://www.caac.gov.cn/XXGK/XXGK/BZGF/HYBZ/202611/t20261109_232033.html"],
            [document.url for document in missing_metadata["15"]],
        )


class _FakeStorage:
    """Storage stub: one known doc per stored category, no download index."""

    def __init__(self, path, stored_categories=("9", "13", "15")):
        self.data_path = path
        self.stored_categories = tuple(stored_categories)
        self.updated_state = None
        self.new_documents = {}
        self.updated_documents = {}

    def load(self):
        state = StorageState()
        state.documents = {
            cat: [make_doc(f"https://example.test/{cat}/known", cat)]
            for cat in self.stored_categories
        }
        return state

    def detect_changes(self, current_documents):
        return ChangeResult(
            new_documents=self.new_documents,
            updated_documents=self.updated_documents,
        )

    def load_download_index(self):
        return {}

    def save_download_index(self, index):
        pass

    def sync_js_files(self, documents, js_dir, r2_url_map=None):
        return {}

    def update_state(self, documents):
        self.updated_state = documents


class _FakeCrawler:
    def __init__(self, storage):
        self.storage = storage
        self.downloaded: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def fetch_all_categories(self, category_ids, perpage):
        return {cat: list(docs) for cat, docs in self.storage.new_documents.items()}

    def enrich_documents_with_detail_metadata(self, documents_by_category):
        return 0

    def download_document_file(self, doc, save_base_path):
        self.downloaded.append(doc.url)
        return f"{save_base_path}.pdf"


class _FakeNotifier:
    sent = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def format_update_message(
        self, docs_by_category, updated_urls=None, other_updates=None
    ):
        self.sent = {
            "categories": sorted(docs_by_category),
            "attachments": [],
            "document_urls": sorted(
                doc.url for docs in docs_by_category.values() for doc in docs
            ),
            "updated_urls": set(updated_urls or ()),
            "other_updates": dict(other_updates or {}),
        }
        return ("title", "text", "html")

    def send_all(self, title, text, html, attachments=None):
        self.sent["attachments"] = attachments or []
        return {"Email": True}


class _FakeR2:
    enabled = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class NotifyCategoryFlowTests(unittest.TestCase):
    """Run main() with stubbed collaborators to check the end-to-end filtering."""

    def _run(self, new_documents, argv, stored_categories=("9", "13", "15")):
        storage = _FakeStorage("data/regulations.json", stored_categories)
        storage.new_documents = new_documents
        crawler = _FakeCrawler(storage)
        self.crawler = crawler
        notifier = _FakeNotifier()
        notifier.sent = None

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(src_main, "JS_DIR", Path(tmp) / "JS"), \
             mock.patch.object(src_main, "Storage", return_value=storage), \
             mock.patch.object(src_main, "CaacCrawler", lambda: crawler), \
             mock.patch.object(src_main, "Notifier", lambda: notifier), \
             mock.patch.object(src_main, "R2Uploader", lambda: _FakeR2()), \
             mock.patch("sys.argv", ["main", *argv, "--notify", "1"]), \
             mock.patch.dict("os.environ", {"NOTIFY_CATEGORIES": ""}):
            exit_code = src_main.main()

        self.assertEqual(0, exit_code)
        return notifier.sent, storage.updated_state

    def test_notification_is_limited_to_selected_categories(self):
        new_documents = {
            "9": [make_doc("https://example.test/9/notice", "9")],
            "13": [make_doc("https://example.test/13/ccar", "13")],
            "15": [make_doc("https://example.test/15/standard", "15")],
        }

        sent, updated_state = self._run(new_documents, ["--notify-categories", "13,14,15"])

        self.assertEqual(["标准规范", "民航规章"], sent["categories"])
        self.assertEqual(2, len(sent["attachments"]))
        self.assertTrue(all("notice" not in path for path in sent["attachments"]))
        self.assertEqual({"通知公告": 1}, sent["other_updates"])
        # Crawling/state must stay complete even though only 13/15 were emailed.
        self.assertEqual(["13", "15", "9"], sorted(updated_state))

    def test_sends_heartbeat_when_only_other_categories_changed(self):
        sent, updated_state = self._run(
            {"9": [make_doc("https://example.test/9/notice", "9")]},
            ["--notify-categories", "13,14,15"],
        )

        # --notify 1 means a daily "暂无更新" email even when nothing in
        # the notified categories changed; the summary line still reports the
        # documents that were detected outside the notified categories.
        self.assertIsNotNone(sent)
        self.assertEqual([], sent["categories"])
        self.assertEqual([], sent["attachments"])
        self.assertEqual({"通知公告": 1}, sent["other_updates"])
        self.assertEqual(["9"], sorted(updated_state))

    def test_stays_quiet_with_notify_zero_when_nothing_relevant_changed(self):
        storage = _FakeStorage("data/regulations.json")
        storage.new_documents = {"9": [make_doc("https://example.test/9/notice", "9")]}
        notifier = _FakeNotifier()
        notifier.sent = None

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(src_main, "JS_DIR", Path(tmp) / "JS"), \
             mock.patch.object(src_main, "Storage", return_value=storage), \
             mock.patch.object(src_main, "CaacCrawler", lambda: _FakeCrawler(storage)), \
             mock.patch.object(src_main, "Notifier", lambda: notifier), \
             mock.patch.object(src_main, "R2Uploader", lambda: _FakeR2()), \
             mock.patch("sys.argv", ["main", "--notify-categories", "13,14,15", "--notify", "0"]), \
             mock.patch.dict("os.environ", {"NOTIFY_CATEGORIES": ""}):
            self.assertEqual(0, src_main.main())

        self.assertIsNone(notifier.sent)

    def test_without_filter_every_category_is_notified(self):
        new_documents = {
            "9": [make_doc("https://example.test/9/notice", "9")],
            "13": [make_doc("https://example.test/13/ccar", "13")],
        }

        sent, _ = self._run(new_documents, [])

        self.assertEqual(["民航规章", "通知公告"], sent["categories"])


class DownloadRetryQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "download_retry.json")

    def test_load_missing_file_returns_empty(self):
        self.assertEqual({}, _load_download_retries(self.path))

    def test_succeeded_url_is_removed(self):
        doc_a = make_doc("https://example.test/a", "13")
        doc_b = make_doc("https://example.test/b", "13")
        _save_download_retries(self.path, {
            doc_a.url: {"attempts": 1, "document": doc_a.to_dict()},
            doc_b.url: {"attempts": 2, "document": doc_b.to_dict()},
        })

        _update_download_retries(
            self.path, _load_download_retries(self.path), {doc_a.url}, []
        )

        records = _load_download_retries(self.path)
        self.assertEqual([doc_b.url], list(records))
        self.assertEqual(2, records[doc_b.url]["attempts"])

    def test_failed_attempts_are_counted_then_given_up(self):
        doc = make_doc("https://example.test/fail", "13")

        for attempt in range(1, MAX_DOWNLOAD_ATTEMPTS):
            _update_download_retries(
                self.path, _load_download_retries(self.path), set(), [doc]
            )
            records = _load_download_retries(self.path)
            self.assertEqual(attempt, records[doc.url]["attempts"])

        _update_download_retries(
            self.path, _load_download_retries(self.path), set(), [doc]
        )
        self.assertEqual({}, _load_download_retries(self.path))

    def test_retry_documents_are_limited_to_crawled_categories(self):
        doc_13 = make_doc("https://example.test/13/retry", "13")
        doc_14 = make_doc("https://example.test/14/retry", "14")
        retries = {
            doc_13.url: {"attempts": 1, "document": doc_13.to_dict()},
            doc_14.url: {"attempts": 1, "document": doc_14.to_dict()},
        }

        result = _retry_documents_by_category(retries, {"13": []})

        self.assertEqual(
            [doc_13.url], [doc.url for docs in result.values() for doc in docs]
        )


class MetadataValidityResyncTests(unittest.TestCase):
    def test_validity_change_affecting_filename_prefix_is_resynced(self):
        doc = make_doc("https://example.test/15/a", "15")
        doc.validity = "失效"
        stored = {"15": [{"url": doc.url, "doc_number": "", "validity": "有效"}]}

        selected = _select_metadata_backfilled_documents({"15": [doc]}, stored)

        self.assertEqual([doc], selected["15"])

    def test_empty_to_effective_validity_does_not_need_resync(self):
        doc = make_doc("https://example.test/15/b", "15")
        doc.validity = "有效"
        stored = {"15": [{"url": doc.url, "doc_number": "", "validity": ""}]}

        self.assertEqual({}, _select_metadata_backfilled_documents({"15": [doc]}, stored))


class BaselineCategoryFlowTests(unittest.TestCase):
    def test_new_category_is_recorded_without_notifying_or_downloading(self):
        storage = _FakeStorage("data/regulations.json", stored_categories=("13",))
        existing_doc = make_doc("https://example.test/13/new", "13")
        new_category_doc = make_doc("https://example.test/14/first", "14")
        storage.new_documents = {"13": [existing_doc], "14": [new_category_doc]}
        crawler = _FakeCrawler(storage)
        notifier = _FakeNotifier()
        notifier.sent = None

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(src_main, "JS_DIR", Path(tmp) / "JS"), \
             mock.patch.object(src_main, "Storage", return_value=storage), \
             mock.patch.object(src_main, "CaacCrawler", lambda: crawler), \
             mock.patch.object(src_main, "Notifier", lambda: notifier), \
             mock.patch.object(src_main, "R2Uploader", lambda: _FakeR2()), \
             mock.patch("sys.argv", ["main", "--notify", "1"]), \
             mock.patch.dict("os.environ", {"NOTIFY_CATEGORIES": ""}):
            self.assertEqual(0, src_main.main())

        # Only the genuinely new document in the already-known category is
        # notified/downloaded; the new category is baseline-only.
        self.assertEqual(["民航规章"], notifier.sent["categories"])
        self.assertEqual([existing_doc.url], crawler.downloaded)
        self.assertEqual(["13", "14"], sorted(storage.updated_state))


class BackfillGuardTests(unittest.TestCase):
    def _run(self, argv, r2_enabled):
        storage = _FakeStorage("data/regulations.json")
        storage.new_documents = {"13": [make_doc("https://example.test/13/known", "13")]}
        crawler = _FakeCrawler(storage)
        notifier = _FakeNotifier()
        notifier.sent = None
        r2 = _FakeR2()
        r2.enabled = r2_enabled

        with mock.patch.object(src_main, "Storage", return_value=storage), \
             mock.patch.object(src_main, "CaacCrawler", lambda: crawler), \
             mock.patch.object(src_main, "Notifier", lambda: notifier), \
             mock.patch.object(src_main, "R2Uploader", lambda: r2), \
             mock.patch("sys.argv", ["main", *argv]), \
             mock.patch.dict("os.environ", {"NOTIFY_CATEGORIES": ""}):
            exit_code = src_main.main()

        self.assertIsNone(notifier.sent)
        return exit_code

    def test_backfill_requires_configured_r2(self):
        self.assertEqual(1, self._run(["--backfill-r2"], r2_enabled=False))

    def test_backfill_rejects_no_download(self):
        self.assertEqual(1, self._run(["--backfill-r2", "--no-download"], r2_enabled=True))


class NotifyUpdatedFlowTests(unittest.TestCase):
    """--notify-updated surfaces metadata-only changes in the notification."""

    def _run(self, argv):
        storage = _FakeStorage("data/regulations.json", stored_categories=("13",))
        new_doc = make_doc("https://example.test/13/new", "13")
        updated_doc = make_doc("https://example.test/13/updated", "13")
        storage.new_documents = {"13": [new_doc]}
        storage.updated_documents = {"13": [updated_doc]}
        crawler = _FakeCrawler(storage)
        notifier = _FakeNotifier()
        notifier.sent = None

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(src_main, "JS_DIR", Path(tmp) / "JS"), \
             mock.patch.object(src_main, "Storage", return_value=storage), \
             mock.patch.object(src_main, "CaacCrawler", lambda: crawler), \
             mock.patch.object(src_main, "Notifier", lambda: notifier), \
             mock.patch.object(src_main, "R2Uploader", lambda: _FakeR2()), \
             mock.patch("sys.argv", ["main", *argv]), \
             mock.patch.dict("os.environ", {"NOTIFY_CATEGORIES": ""}):
            self.assertEqual(0, src_main.main())

        return notifier.sent

    def test_updated_documents_are_not_notified_by_default(self):
        sent = self._run([])

        self.assertEqual(["https://example.test/13/new"], sent["document_urls"])
        self.assertEqual(set(), sent["updated_urls"])

    def test_notify_updated_merges_updated_documents_into_notification(self):
        sent = self._run(["--notify-updated"])

        self.assertEqual(
            {
                "https://example.test/13/new",
                "https://example.test/13/updated",
            },
            set(sent["document_urls"]),
        )
        self.assertEqual({"https://example.test/13/updated"}, sent["updated_urls"])


class RepoPathDefaultsTests(unittest.TestCase):
    """Paths default to the repository root so the CLI works from any cwd."""

    def test_defaults_are_absolute_repo_paths(self):
        with mock.patch("sys.argv", ["main"]):
            args = src_main.parse_args()

        self.assertEqual(str(src_main.DEFAULT_DOWNLOAD_DIR), args.download_dir)
        self.assertTrue(Path(args.download_dir).is_absolute())
        self.assertEqual(src_main.PROJECT_ROOT, src_main.DATA_DIR.parent)
        self.assertEqual(src_main.PROJECT_ROOT, src_main.JS_DIR.parent)
        self.assertEqual(src_main.PROJECT_ROOT, src_main.DEFAULT_DOWNLOAD_DIR.parent)
        self.assertEqual(src_main.DATA_DIR, src_main.PROJECT_ROOT / "data")


class UrlMigrationIntegrationTests(unittest.TestCase):
    """Verify main() upgrades legacy URLs in place and update_state keeps them."""

    OLD_URL = "http://www.caac.gov.cn/XXGK/XXGK/MHGZ/202612/t20261201_232155.html"
    NEW_URL = "https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/202612/t20261201_232155.html"
    PDF_URL = "https://flighttoolbox.hudawang.cn/regulation/CCAR-21-R6.pdf"

    def _prepare_storage(self, tmp: str):
        from src.storage import Storage, _write_js_data, _write_json_data

        data_dir = Path(tmp) / "data"
        js_dir = Path(tmp) / "JS"
        data_dir.mkdir()
        js_dir.mkdir()
        storage = Storage(str(data_dir / "regulations.json"))
        storage.save(StorageState(
            last_check="2026-12-01T00:00:00",
            documents={
                "13": [{
                    "title": "交通运输部关于修改《民用航空产品和零部件合格审定规定》的决定",
                    "url": self.OLD_URL,
                    "category": "民航规章",
                    "category_id": "13",
                    "doc_number": "CCAR-21-R6",
                    "validity": "有效",
                    "office_unit": "政策法规司",
                    "pdf_url": self.PDF_URL,
                }],
            },
        ))
        storage.save_download_index({
            self.OLD_URL: {"relative_path": "regulation/CCAR-21-R6.pdf", "updated_at": "2026-12-01"},
        })
        js_rows = [{
            "title": "交通运输部关于修改《民用航空产品和零部件合格审定规定》的决定",
            "url": self.OLD_URL,
            "doc_type": "CCAR规章",
            "validity": "有效",
            "doc_number": "CCAR-21-R6",
            "office_unit": "政策法规司",
            "pdf_url": self.PDF_URL,
        }]
        _write_js_data(js_dir / "regulation.js", js_rows, "regulationData")
        _write_json_data(js_dir / "regulation.json", js_rows)
        return data_dir, js_dir, storage

    def test_main_migrates_legacy_url_without_rollback_or_notification(self):
        from src.storage import Storage

        with tempfile.TemporaryDirectory() as tmp:
            data_dir, js_dir, _ = self._prepare_storage(tmp)
            crawled_doc = Document(
                title="交通运输部关于修改《民用航空产品和零部件合格审定规定》的决定",
                url=self.NEW_URL,
                category="民航规章",
                category_id="13",
                doc_number="CCAR-21-R6",
                validity="有效",
                office_unit="政策法规司",
            )
            crawler = mock.MagicMock()
            crawler.__enter__.return_value = crawler
            crawler.__exit__.return_value = False
            crawler.fetch_all_categories.return_value = {"13": [crawled_doc]}
            crawler.enrich_documents_with_detail_metadata.return_value = 0

            notifier = _FakeNotifier()
            notifier.sent = None

            with mock.patch.object(src_main, "DATA_DIR", data_dir), \
                 mock.patch.object(src_main, "JS_DIR", js_dir), \
                 mock.patch.object(src_main, "CaacCrawler", lambda: crawler), \
                 mock.patch.object(src_main, "Notifier", lambda: notifier), \
                 mock.patch.object(src_main, "R2Uploader", lambda: _FakeR2()), \
                 mock.patch("sys.argv", ["main", "--notify", "0", "--no-download"]), \
                 mock.patch.dict("os.environ", {"NOTIFY_CATEGORIES": ""}):
                exit_code = src_main.main()

            self.assertEqual(0, exit_code)
            self.assertIsNone(notifier.sent)

            reloaded = Storage(str(data_dir / "regulations.json")).load()
            urls = [row["url"] for row in reloaded.documents["13"]]
            self.assertEqual([self.NEW_URL], urls)
            self.assertEqual(self.PDF_URL, reloaded.documents["13"][0]["pdf_url"])

            js_rows = json.loads((js_dir / "regulation.json").read_text(encoding="utf-8"))
            self.assertEqual([self.NEW_URL], [row["url"] for row in js_rows])
            self.assertEqual(self.PDF_URL, js_rows[0]["pdf_url"])

            manifest_path = js_dir / "manifest.json"
            self.assertTrue(manifest_path.is_file())
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            expected_sha = hashlib.sha256((js_dir / "regulation.json").read_bytes()).hexdigest()
            self.assertEqual(expected_sha, manifest["files"]["regulation"]["sha256"])

            dl = Storage(str(data_dir / "regulations.json")).load_download_index()
            self.assertEqual([self.NEW_URL], list(dl))

    def test_main_dry_run_does_not_apply_url_migration(self):
        from src.storage import Storage

        with tempfile.TemporaryDirectory() as tmp:
            data_dir, js_dir, _ = self._prepare_storage(tmp)
            crawled_doc = Document(
                title="交通运输部关于修改《民用航空产品和零部件合格审定规定》的决定",
                url=self.NEW_URL,
                category="民航规章",
                category_id="13",
                doc_number="CCAR-21-R6",
                validity="有效",
                office_unit="政策法规司",
            )
            crawler = mock.MagicMock()
            crawler.__enter__.return_value = crawler
            crawler.__exit__.return_value = False
            crawler.fetch_all_categories.return_value = {"13": [crawled_doc]}
            crawler.enrich_documents_with_detail_metadata.return_value = 0

            with mock.patch.object(src_main, "DATA_DIR", data_dir), \
                 mock.patch.object(src_main, "JS_DIR", js_dir), \
                 mock.patch.object(src_main, "CaacCrawler", lambda: crawler), \
                 mock.patch.object(src_main, "Notifier", lambda: _FakeNotifier()), \
                 mock.patch.object(src_main, "R2Uploader", lambda: _FakeR2()), \
                 mock.patch("sys.argv", ["main", "--notify", "0", "--dry-run"]), \
                 mock.patch.dict("os.environ", {"NOTIFY_CATEGORIES": ""}):
                exit_code = src_main.main()

            self.assertEqual(0, exit_code)
            reloaded = Storage(str(data_dir / "regulations.json")).load()
            self.assertEqual([self.OLD_URL], [row["url"] for row in reloaded.documents["13"]])
            js_rows = json.loads((js_dir / "regulation.json").read_text(encoding="utf-8"))
            self.assertEqual([self.OLD_URL], [row["url"] for row in js_rows])
            self.assertFalse((js_dir / "manifest.json").exists())


class ManifestAndR2JsonUploadTests(unittest.TestCase):
    def _run_with_r2(
        self,
        js_dir: Path,
        fail_keys: set[str] | None = None,
        has_changes: bool = True,
        extra_argv: list[str] | None = None,
    ):
        from src.storage import _write_json_data

        fail_keys = fail_keys or set()
        upload_calls: list[tuple[str, str]] = []

        class _RecordingR2:
            enabled = True

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def upload_downloads(self, download_index, download_dir, r2_index_path):
                return {}

            def upload_file(self, local_path: str, r2_key: str):
                upload_calls.append((local_path, r2_key))
                if r2_key in fail_keys:
                    return None
                return f"https://files.test/{r2_key}"

        storage = _FakeStorage("data/regulations.json", stored_categories=("13",))
        if has_changes:
            storage.new_documents = {"13": [make_doc("https://example.test/13/new", "13")]}
            crawled_docs = dict(storage.new_documents)
        else:
            storage.new_documents = {}
            crawled_docs = {"13": [make_doc("https://example.test/13/known", "13")]}

        def _sync_js(documents, target_js_dir, r2_url_map=None):
            target = Path(target_js_dir)
            _write_json_data(target / "regulation.json", [{"title": "R1"}])
            _write_json_data(target / "normative.json", [{"title": "N1"}])
            _write_json_data(target / "specification.json", [{"title": "S1"}, {"title": "S2"}])
            return {"regulation.js": 1, "normative.js": 1, "specification.js": 2}

        storage.sync_js_files = _sync_js
        crawler = _FakeCrawler(storage)
        crawler.fetch_all_categories = lambda category_ids, perpage: crawled_docs
        notifier = _FakeNotifier()
        notifier.sent = None
        argv = ["main", "--notify", "0", "--no-download", *(extra_argv or [])]

        with mock.patch.object(src_main, "JS_DIR", js_dir), \
             mock.patch.object(src_main, "Storage", return_value=storage), \
             mock.patch.object(src_main, "CaacCrawler", lambda: crawler), \
             mock.patch.object(src_main, "Notifier", lambda: notifier), \
             mock.patch.object(src_main, "R2Uploader", lambda: _RecordingR2()), \
             mock.patch("sys.argv", argv), \
             mock.patch.dict("os.environ", {"NOTIFY_CATEGORIES": ""}):
            exit_code = src_main.main()

        self.assertEqual(0, exit_code)
        return upload_calls, notifier.sent

    def test_step5_writes_manifest_and_step5b_uploads_manifest_last(self):
        with tempfile.TemporaryDirectory() as tmp:
            js_dir = Path(tmp) / "JS"
            upload_calls, _ = self._run_with_r2(js_dir)

            manifest_path = js_dir / "manifest.json"
            self.assertTrue(manifest_path.is_file())
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(4, manifest["totalCount"])
            self.assertEqual(
                [
                    "data/v1/regulation.json",
                    "data/v1/normative.json",
                    "data/v1/specification.json",
                    "data/v1/manifest.json",
                ],
                [key for _, key in upload_calls],
            )
            self.assertEqual(str(manifest_path), upload_calls[-1][0])

    def test_step5b_skips_manifest_upload_when_any_data_json_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            js_dir = Path(tmp) / "JS"
            upload_calls, _ = self._run_with_r2(js_dir, fail_keys={"data/v1/normative.json"})

            self.assertTrue((js_dir / "manifest.json").is_file())
            self.assertEqual(
                [
                    "data/v1/regulation.json",
                    "data/v1/normative.json",
                    "data/v1/specification.json",
                ],
                [key for _, key in upload_calls],
            )

    def test_no_changes_with_notify_zero_still_syncs_manifest_and_r2_json_quietly(self):
        with tempfile.TemporaryDirectory() as tmp:
            js_dir = Path(tmp) / "JS"
            upload_calls, sent = self._run_with_r2(js_dir, has_changes=False)

            self.assertIsNone(sent)
            self.assertTrue((js_dir / "manifest.json").is_file())
            self.assertEqual(
                [
                    "data/v1/regulation.json",
                    "data/v1/normative.json",
                    "data/v1/specification.json",
                    "data/v1/manifest.json",
                ],
                [key for _, key in upload_calls],
            )

    def test_dry_run_with_r2_enabled_skips_manifest_and_r2_json_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            js_dir = Path(tmp) / "JS"
            upload_calls, sent = self._run_with_r2(
                js_dir, has_changes=False, extra_argv=["--dry-run"]
            )

            self.assertIsNone(sent)
            self.assertFalse((js_dir / "manifest.json").exists())
            self.assertEqual([], upload_calls)


class _HealthReportStub:
    def __init__(self, errors=None, warnings=None):
        self.checked_at = "2026-12-30T10:00:00+08:00"
        self.checked_categories = ["13", "14", "15"]
        self.page_id_used = "DOezZMFu10VTHYdG98M94"
        self.page_id_refreshed = False
        self.errors = list(errors or [])
        self.warnings = list(warnings or [])
        self.has_errors = bool(self.errors)
        self.has_warnings = bool(self.warnings)
        self.has_issues = self.has_errors or self.has_warnings

    def to_dict(self):
        return {
            "checked_at": self.checked_at,
            "checked_categories": self.checked_categories,
            "page_id_used": self.page_id_used,
            "page_id_refreshed": self.page_id_refreshed,
            "has_errors": self.has_errors,
            "has_warnings": self.has_warnings,
            "has_issues": self.has_issues,
            "errors": self.errors,
            "warnings": self.warnings,
        }


class _HealthFakeNotifier:
    def __init__(self, fail_send=False):
        self.sent = None
        self.admin_alerts = []
        self.fail_send = fail_send

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def format_update_message(
        self, docs_by_category, updated_urls=None, other_updates=None, health_report=None
    ):
        self.sent = {
            "categories": sorted(docs_by_category),
            "health_report": health_report,
        }
        return ("title", "text", "html")

    def send_all(self, title, text, html, attachments=None):
        if self.fail_send:
            raise RuntimeError("notify down")
        return {"Email": True}

    def send_admin_alert(self, health_report):
        self.admin_alerts.append(health_report)
        return True


class HealthReportFlowTests(unittest.TestCase):
    def _error_report(self):
        return _HealthReportStub(
            errors=[
                {
                    "severity": "error",
                    "code": "empty_page",
                    "category_id": "13",
                    "category_name": "民航规章",
                    "summary": "民航规章第1页为空",
                    "detail": "raw_count=0",
                }
            ]
        )

    def _warning_report(self):
        return _HealthReportStub(
            warnings=[
                {
                    "severity": "warning",
                    "code": "page_id_drift",
                    "category_id": "14",
                    "category_name": "规范性文件",
                    "summary": "pageId 漂移",
                    "detail": "old->new",
                }
            ]
        )

    def test_notify_zero_with_zero_new_still_sends_alert_and_writes_report(self):
        for report in (self._error_report(), self._warning_report()):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                report_path = tmp_path / "health.json"
                storage = _FakeStorage("data/regulations.json", stored_categories=("14",))
                crawler = _FakeCrawler(storage)
                crawler.fetch_all_categories = lambda category_ids, perpage: {
                    "14": [make_doc("https://example.test/14/known", "14")]
                }
                crawler.last_health_report = report
                notifier = _HealthFakeNotifier()

                with mock.patch.object(src_main, "JS_DIR", tmp_path / "JS"), \
                     mock.patch.object(src_main, "Storage", return_value=storage), \
                     mock.patch.object(src_main, "CaacCrawler", lambda: crawler), \
                     mock.patch.object(src_main, "Notifier", lambda: notifier), \
                     mock.patch.object(src_main, "R2Uploader", lambda: _FakeR2()), \
                     mock.patch(
                         "sys.argv",
                         [
                             "main",
                             "--notify",
                             "0",
                             "--no-download",
                             "--health-report",
                             str(report_path),
                         ],
                     ), \
                     mock.patch.dict("os.environ", {"NOTIFY_CATEGORIES": ""}):
                    exit_code = src_main.main()

                self.assertEqual(0, exit_code)
                self.assertIsNotNone(notifier.sent)
                self.assertIs(report, notifier.sent["health_report"])
                self.assertEqual([report], notifier.admin_alerts)
                self.assertIsNotNone(storage.updated_state)
                self.assertTrue(report_path.is_file())
                written = json.loads(report_path.read_text(encoding="utf-8"))
                self.assertEqual(report.has_errors, written["has_errors"])
                self.assertEqual(report.has_warnings, written["has_warnings"])

    def test_zero_docs_with_health_issues_writes_report_alerts_and_returns_one(self):
        for fail_send in (False, True):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                report_path = tmp_path / "health.json"
                storage = _FakeStorage("data/regulations.json", stored_categories=("13",))
                crawler = _FakeCrawler(storage)
                crawler.fetch_all_categories = lambda category_ids, perpage: {}
                report = self._error_report()
                crawler.last_health_report = report
                notifier = _HealthFakeNotifier(fail_send=fail_send)

                with mock.patch.object(src_main, "JS_DIR", tmp_path / "JS"), \
                     mock.patch.object(src_main, "Storage", return_value=storage), \
                     mock.patch.object(src_main, "CaacCrawler", lambda: crawler), \
                     mock.patch.object(src_main, "Notifier", lambda: notifier), \
                     mock.patch.object(src_main, "R2Uploader", lambda: _FakeR2()), \
                     mock.patch(
                         "sys.argv",
                         [
                             "main",
                             "--notify",
                             "0",
                             "--no-download",
                             "--health-report",
                             str(report_path),
                         ],
                     ), \
                     mock.patch.dict("os.environ", {"NOTIFY_CATEGORIES": ""}):
                    exit_code = src_main.main()

                self.assertEqual(1, exit_code)
                self.assertTrue(report_path.is_file())
                self.assertIsNotNone(notifier.sent)
                self.assertIs(report, notifier.sent["health_report"])
                self.assertEqual([report], notifier.admin_alerts)
                self.assertIsNone(storage.updated_state)

    def test_zero_docs_report_write_failure_still_sends_both_alerts(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            storage = _FakeStorage("data/regulations.json", stored_categories=("13",))
            crawler = _FakeCrawler(storage)
            crawler.fetch_all_categories = lambda category_ids, perpage: {}
            report = self._error_report()
            crawler.last_health_report = report
            notifier = _HealthFakeNotifier()

            with mock.patch.object(src_main, "JS_DIR", tmp_path / "JS"), \
                 mock.patch.object(src_main, "Storage", return_value=storage), \
                 mock.patch.object(src_main, "CaacCrawler", lambda: crawler), \
                 mock.patch.object(src_main, "Notifier", lambda: notifier), \
                 mock.patch.object(src_main, "R2Uploader", lambda: _FakeR2()), \
                 mock.patch.object(src_main, "_write_health_report", side_effect=OSError("disk full")), \
                 mock.patch("sys.argv", ["main", "--notify", "0", "--no-download", "--health-report", str(tmp_path / "h.json")]), \
                 mock.patch.dict("os.environ", {"NOTIFY_CATEGORIES": ""}):
                exit_code = src_main.main()

            self.assertEqual(1, exit_code)
            self.assertIsNotNone(notifier.sent)
            self.assertEqual([report], notifier.admin_alerts)

    def test_zero_docs_skips_alerts_on_dry_run_or_no_notify(self):
        for flag in ("--dry-run", "--no-notify"):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                report_path = tmp_path / "health.json"
                storage = _FakeStorage("data/regulations.json", stored_categories=("13",))
                crawler = _FakeCrawler(storage)
                crawler.fetch_all_categories = lambda category_ids, perpage: {}
                crawler.last_health_report = self._error_report()
                notifier = _HealthFakeNotifier()

                with mock.patch.object(src_main, "JS_DIR", tmp_path / "JS"), \
                     mock.patch.object(src_main, "Storage", return_value=storage), \
                     mock.patch.object(src_main, "CaacCrawler", lambda: crawler), \
                     mock.patch.object(src_main, "Notifier", lambda: notifier), \
                     mock.patch.object(src_main, "R2Uploader", lambda: _FakeR2()), \
                     mock.patch("sys.argv", ["main", flag, "--no-download", "--health-report", str(report_path)]), \
                     mock.patch.dict("os.environ", {"NOTIFY_CATEGORIES": ""}):
                    exit_code = src_main.main()

                self.assertEqual(1, exit_code)
                self.assertTrue(report_path.is_file())
                self.assertIsNone(notifier.sent)
                self.assertEqual([], notifier.admin_alerts)

    def test_has_health_issues_handles_magicmock_and_real_report_dict(self):
        self.assertFalse(_has_health_issues(mock.MagicMock()))
        clean_real = CrawlHealthReport(checked_categories=["13", "14", "15"])
        self.assertFalse(_has_health_issues(clean_real))
        self.assertFalse(_has_health_issues(clean_real.to_dict()))
        warn_real = CrawlHealthReport(
            checked_categories=["13"],
            issues=[HealthIssue("warning", "page_id_drifted", "", "核心栏目", "漂移", "old->new")],
        )
        self.assertTrue(_has_health_issues(warn_real))
        self.assertTrue(_has_health_issues(warn_real.to_dict()))

    def test_cli_health_report_overrides_env_creates_parents_and_uses_lf(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env_path = tmp_path / "env_report.json"
            cli_path = tmp_path / "nested" / "dir" / "cli_report.json"
            storage = _FakeStorage("data/regulations.json", stored_categories=("14",))
            crawler = _FakeCrawler(storage)
            crawler.fetch_all_categories = lambda category_ids, perpage: {
                "14": [make_doc("https://example.test/14/known", "14")]
            }
            crawler.last_health_report = self._warning_report()
            notifier = _HealthFakeNotifier()

            with mock.patch.object(src_main, "JS_DIR", tmp_path / "JS"), \
                 mock.patch.object(src_main, "Storage", return_value=storage), \
                 mock.patch.object(src_main, "CaacCrawler", lambda: crawler), \
                 mock.patch.object(src_main, "Notifier", lambda: notifier), \
                 mock.patch.object(src_main, "R2Uploader", lambda: _FakeR2()), \
                 mock.patch("sys.argv", ["main", "--notify", "0", "--no-download", "--health-report", str(cli_path)]), \
                 mock.patch.dict("os.environ", {"NOTIFY_CATEGORIES": "", "HEALTH_REPORT_PATH": str(env_path)}):
                exit_code = src_main.main()

            self.assertEqual(0, exit_code)
            self.assertFalse(env_path.exists())
            self.assertTrue(cli_path.is_file())
            self.assertNotIn(b"\r", cli_path.read_bytes())

    def test_write_health_report_skips_blank_path_and_step7_write_failure_returns_zero(self):
        _write_health_report("   ", self._error_report())
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            storage = _FakeStorage("data/regulations.json", stored_categories=("14",))
            crawler = _FakeCrawler(storage)
            crawler.fetch_all_categories = lambda category_ids, perpage: {
                "14": [make_doc("https://example.test/14/known", "14")]
            }
            crawler.last_health_report = self._warning_report()
            notifier = _HealthFakeNotifier()

            with mock.patch.object(src_main, "JS_DIR", tmp_path / "JS"), \
                 mock.patch.object(src_main, "Storage", return_value=storage), \
                 mock.patch.object(src_main, "CaacCrawler", lambda: crawler), \
                 mock.patch.object(src_main, "Notifier", lambda: notifier), \
                 mock.patch.object(src_main, "R2Uploader", lambda: _FakeR2()), \
                 mock.patch.object(src_main, "_write_health_report", side_effect=OSError("readonly")), \
                 mock.patch("sys.argv", ["main", "--notify", "0", "--no-download", "--health-report", str(tmp_path / "h.json")]), \
                 mock.patch.dict("os.environ", {"NOTIFY_CATEGORIES": ""}):
                self.assertEqual(0, src_main.main())

    def test_repair_metadata_does_not_alert_or_write_health_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            report_path = tmp_path / "health.json"
            storage = _FakeStorage("data/regulations.json", stored_categories=("13",))
            crawler = _FakeCrawler(storage)
            crawler.last_health_report = self._error_report()
            notifier = _HealthFakeNotifier()

            with mock.patch.object(src_main, "JS_DIR", tmp_path / "JS"), \
                 mock.patch.object(src_main, "Storage", return_value=storage), \
                 mock.patch.object(src_main, "CaacCrawler", lambda: crawler), \
                 mock.patch.object(src_main, "Notifier", lambda: notifier), \
                 mock.patch.object(src_main, "R2Uploader", lambda: _FakeR2()), \
                 mock.patch.object(src_main, "_collect_metadata_repair_targets", return_value=({}, set())), \
                 mock.patch("sys.argv", ["main", "--repair-metadata", "--health-report", str(report_path)]), \
                 mock.patch.dict("os.environ", {"NOTIFY_CATEGORIES": ""}):
                exit_code = src_main.main()

            self.assertEqual(0, exit_code)
            self.assertFalse(report_path.exists())
            self.assertIsNone(notifier.sent)
            self.assertEqual([], notifier.admin_alerts)

    def test_days_mode_with_zero_filtered_still_writes_health_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            report_path = tmp_path / "health.json"
            storage = _FakeStorage("data/regulations.json", stored_categories=("14",))
            crawler = _FakeCrawler(storage)
            doc = make_doc("https://example.test/14/old", "14")
            doc.publish_date = "2020-01-01"
            crawler.fetch_all_categories = lambda category_ids, perpage: {"14": [doc]}
            report = self._warning_report()
            crawler.last_health_report = report
            notifier = _HealthFakeNotifier()

            with mock.patch.object(src_main, "JS_DIR", tmp_path / "JS"), \
                 mock.patch.object(src_main, "Storage", return_value=storage), \
                 mock.patch.object(src_main, "CaacCrawler", lambda: crawler), \
                 mock.patch.object(src_main, "Notifier", lambda: notifier), \
                 mock.patch.object(src_main, "R2Uploader", lambda: _FakeR2()), \
                 mock.patch(
                     "sys.argv",
                     [
                         "main",
                         "--days",
                         "3",
                         "--no-download",
                         "--health-report",
                         str(report_path),
                     ],
                 ), \
                 mock.patch.dict("os.environ", {"NOTIFY_CATEGORIES": ""}):
                exit_code = src_main.main()

            self.assertEqual(0, exit_code)
            self.assertTrue(report_path.is_file())
            written = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertTrue(written["has_warnings"])


if __name__ == "__main__":
    unittest.main()
