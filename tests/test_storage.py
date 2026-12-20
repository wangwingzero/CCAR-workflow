import hashlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.crawler import Document
from src.storage import Storage, StorageState


def make_doc(url: str, title: str) -> Document:
    return Document(
        title=title,
        url=url,
        category="民航规章",
        category_id="13",
        doc_number="",
        office_unit="",
    )


class StorageUpdateStateTests(unittest.TestCase):
    def test_update_state_keeps_previous_docs_missing_from_partial_current_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp) / "regulations.json"
            storage = Storage(str(data_path))
            storage.save(StorageState(
                last_check="2026-06-19T00:00:00",
                documents={
                    "13": [
                        make_doc("https://example.test/kept", "Old title").to_dict(),
                        make_doc("https://example.test/missing-this-run", "Historical").to_dict(),
                    ],
                },
            ))

            storage.update_state({
                "13": [
                    make_doc("https://example.test/kept", "Updated title"),
                ],
            })

            reloaded = Storage(str(data_path)).load()
            docs = reloaded.documents["13"]

            self.assertEqual(
                ["https://example.test/kept", "https://example.test/missing-this-run"],
                [doc["url"] for doc in docs],
            )
            self.assertEqual("Updated title", docs[0]["title"])
            self.assertEqual("Historical", docs[1]["title"])


class StoragePdfUrlPreservationTests(unittest.TestCase):
    def test_update_state_preserves_pdf_url_for_seen_urls(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp) / "regulations.json"
            storage = Storage(str(data_path))
            prev_doc = make_doc("https://example.test/kept", "Old title").to_dict()
            prev_doc["pdf_url"] = "https://flighttoolbox.hudawang.cn/regulation/CCAR-1.pdf"
            storage.save(StorageState(
                last_check="2026-06-19T00:00:00",
                documents={"13": [prev_doc]},
            ))

            storage.update_state({"13": [make_doc("https://example.test/kept", "Updated title")]})

            reloaded = Storage(str(data_path)).load()
            doc = reloaded.documents["13"][0]
            self.assertEqual("Updated title", doc["title"])
            self.assertEqual(
                "https://flighttoolbox.hudawang.cn/regulation/CCAR-1.pdf",
                doc["pdf_url"],
            )

    def test_build_pdf_url_fallback_matches_downloads_and_r2_filenames(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp) / "regulations.json"
            (Path(tmp) / "downloads.json").write_text(
                json.dumps({"records": {
                    "http://www.caac.gov.cn/a.html": {"relative_path": "regulation/CCAR-91-R4一般运行和飞行规则.pdf"},
                }}),
                encoding="utf-8",
            )
            (Path(tmp) / "r2_uploads.json").write_text(
                json.dumps({"records": {
                    "regulation/CCAR-91-R4一般运行和飞行规则.pdf": {
                        "r2_url": "https://flighttoolbox.hudawang.cn/regulation/CCAR-91-R4一般运行和飞行规则.pdf",
                    },
                    "normative/失效!AC-66-R1民用航空器维修人员执照.pdf": {
                        "r2_url": "https://flighttoolbox.hudawang.cn/normative/失效!AC-66-R1民用航空器维修人员执照.pdf",
                    },
                }}),
                encoding="utf-8",
            )

            from src.storage import build_pdf_url_fallback

            by_url, by_filename = build_pdf_url_fallback(str(data_path))

            self.assertEqual(
                "https://flighttoolbox.hudawang.cn/regulation/CCAR-91-R4一般运行和飞行规则.pdf",
                by_url["http://www.caac.gov.cn/a.html"],
            )
            self.assertIn("AC-66-R1民用航空器维修人员执照", by_filename)
            self.assertEqual(
                "https://flighttoolbox.hudawang.cn/normative/失效!AC-66-R1民用航空器维修人员执照.pdf",
                by_filename["AC-66-R1民用航空器维修人员执照"],
            )

    def test_read_js_data_accepts_named_export_variable(self):
        from src.storage import _read_js_data

        with tempfile.TemporaryDirectory() as tmp:
            js_path = Path(tmp) / "regulation.js"
            js_path.write_text(
                "var regulationData = [\n"
                '  {"title": "A", "url": "http://example.test/a", "pdf_url": "https://flighttoolbox.hudawang.cn/a.pdf"}\n'
                "];\n",
                encoding="utf-8",
            )
            parsed = _read_js_data(js_path)
            self.assertEqual(1, len(parsed))
            self.assertEqual("https://flighttoolbox.hudawang.cn/a.pdf", parsed[0]["pdf_url"])


def make_spec_doc(url: str, doc_number: str, title: str, publish_date: str) -> Document:
    return Document(
        title=title,
        url=url,
        category="标准规范",
        category_id="15",
        doc_number=doc_number,
        office_unit="航空器适航审定司",
        sign_date=publish_date,
        publish_date=publish_date,
    )


class DetectChangesRepostTests(unittest.TestCase):
    """CAAC re-publishes documents under new URLs; re-posts must not be new."""

    KNOWN_URL = "http://www.caac.gov.cn/a/t20260916_1.html"
    KNOWN_TITLE = "小型、中型民用无人驾驶航空器操控员训练要求"

    def _storage(self, tmp: str) -> Storage:
        storage = Storage(str(Path(tmp) / "regulations.json"))
        storage.save(StorageState(
            last_check="2026-09-16T00:00:00",
            documents={
                "15": [
                    make_spec_doc(
                        self.KNOWN_URL, "MH/T 2021-2026",
                        self.KNOWN_TITLE, "2026-08-04",
                    ).to_dict(),
                ],
            },
        ))
        return storage

    def test_same_doc_number_new_url_is_reposted(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = self._storage(tmp)
            repost = make_spec_doc(
                "http://www.caac.gov.cn/a/t20260930_2.html",
                "MH/T 2021-2026", self.KNOWN_TITLE, "2026-08-04",
            )
            changes = storage.detect_changes({"15": [repost]})
            self.assertEqual(0, changes.new_count)
            self.assertEqual(1, changes.reposted_count)

    def test_typo_doc_number_same_title_and_date_is_reposted(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = self._storage(tmp)
            repost = make_spec_doc(
                "http://www.caac.gov.cn/a/t20260930_2.html",
                "MH/T 1021-2026", self.KNOWN_TITLE, "2026-08-04",
            )
            changes = storage.detect_changes({"15": [repost]})
            self.assertEqual(0, changes.new_count)
            self.assertEqual(1, changes.reposted_count)

    def test_same_title_different_date_is_new(self):
        """A revised standard keeps its title but gets a new date — still new."""
        with tempfile.TemporaryDirectory() as tmp:
            storage = self._storage(tmp)
            revision = make_spec_doc(
                "http://www.caac.gov.cn/a/t20271001_3.html",
                "MH/T 2021-2027", self.KNOWN_TITLE, "2027-08-04",
            )
            changes = storage.detect_changes({"15": [revision]})
            self.assertEqual(1, changes.new_count)
            self.assertEqual(0, changes.reposted_count)

    def test_title_whitespace_variation_still_reposted(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = self._storage(tmp)
            repost = make_spec_doc(
                "http://www.caac.gov.cn/a/t20260930_2.html",
                "MH/T 1087-2026",
                "小型、中型民用无人驾驶航空器操控员训练要求 ",
                "2026-08-04",
            )
            changes = storage.detect_changes({"15": [repost]})
            self.assertEqual(1, changes.reposted_count)

    def test_unrelated_new_url_is_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = self._storage(tmp)
            novel = make_spec_doc(
                "http://www.caac.gov.cn/a/t20260930_9.html",
                "MH/T 5093-2026", "民航相干多普勒测风激光雷达建设规范", "2026-09-01",
            )
            changes = storage.detect_changes({"15": [novel]})
            self.assertEqual(1, changes.new_count)
            self.assertEqual(0, changes.reposted_count)


class PurgeDocumentsTests(unittest.TestCase):
    ATTACHMENT_URL = "http://www.caac.gov.cn/XXGK/XXGK/BZGF/HYBZ/202611/P020261109628802830918.pdf"
    DETAIL_URL = "http://www.caac.gov.cn/XXGK/XXGK/BZGF/HYBZ/202611/t20261109_232033.html"

    def test_purge_removes_row_from_state_indexes_and_js(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            js_dir = Path(tmp) / "JS"
            storage = Storage(str(data_dir / "regulations.json"))
            storage.save(StorageState(
                last_check="2026-11-09T00:00:00",
                documents={
                    "15": [
                        make_spec_doc(self.ATTACHMENT_URL, "", "航班唯一飞行标识符数据规范.pdf", "2026-11-09").to_dict(),
                        make_spec_doc(self.DETAIL_URL, "", "航班唯一飞行标识符数据规范", "2026-11-09").to_dict(),
                    ],
                },
            ))
            attachment_relative_path = "specification/航班唯一飞行标识符数据规范.pdf.pdf"
            detail_relative_path = "specification/航班唯一飞行标识符数据规范.pdf"
            storage.save_download_index({
                self.ATTACHMENT_URL: {"relative_path": attachment_relative_path, "updated_at": ""},
                self.DETAIL_URL: {"relative_path": detail_relative_path, "updated_at": ""},
            })
            (data_dir / "r2_uploads.json").write_text(json.dumps({"records": {
                attachment_relative_path: {"r2_url": "https://r2.test/a", "file_size": 1},
                detail_relative_path: {"r2_url": "https://r2.test/b", "file_size": 1},
            }}, ensure_ascii=False), encoding="utf-8")
            js_dir.mkdir()
            js_rows = [{"url": self.ATTACHMENT_URL}, {"url": self.DETAIL_URL}]
            (js_dir / "specification.js").write_text(
                "var data = " + json.dumps(js_rows) + ";\n\nmodule.exports = {\n  standardData: data\n};\n",
                encoding="utf-8",
            )

            removal_counts = storage.purge_documents({self.ATTACHMENT_URL}, js_dir=str(js_dir))

            self.assertEqual({"state": 1, "downloads": 1, "r2_index": 1, "js": 1}, removal_counts)
            remaining_state_urls = [row["url"] for row in storage.load().documents["15"]]
            self.assertEqual([self.DETAIL_URL], remaining_state_urls)
            self.assertEqual([self.DETAIL_URL], list(storage.load_download_index()))
            remaining_r2 = json.loads((data_dir / "r2_uploads.json").read_text(encoding="utf-8"))["records"]
            self.assertEqual([detail_relative_path], list(remaining_r2))
            remaining_json = json.loads((js_dir / "specification.json").read_text(encoding="utf-8"))
            self.assertEqual([self.DETAIL_URL], [row["url"] for row in remaining_json])


class RepostCategoryScopeTests(unittest.TestCase):
    def _storage(self, tmp: str) -> Storage:
        storage = Storage(str(Path(tmp) / "regulations.json"))
        notice = Document(
            title="关于开展专项检查的通知",
            url="http://www.caac.gov.cn/old/notice.html",
            category="通知公告",
            category_id="9",
            doc_number="",
            office_unit="",
            publish_date="2026-11-11",
        )
        storage.save(StorageState(
            last_check="2026-11-11T00:00:00",
            documents={"9": [notice.to_dict()]},
        ))
        return storage

    def test_same_title_and_date_in_notice_category_is_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = self._storage(tmp)
            notice = Document(
                title="关于开展专项检查的通知",
                url="http://www.caac.gov.cn/new/notice.html",
                category="通知公告",
                category_id="9",
                doc_number="",
                office_unit="",
                publish_date="2026-11-11",
            )

            changes = storage.detect_changes({"9": [notice]})

            self.assertEqual(1, changes.new_count)
            self.assertEqual(0, changes.reposted_count)

    def test_same_title_and_date_in_export_category_is_reposted(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = Storage(str(Path(tmp) / "regulations.json"))
            storage.save(StorageState(
                last_check="2026-11-11T00:00:00",
                documents={"15": [make_spec_doc(
                    "http://www.caac.gov.cn/old/t1.html", "MH/T 1-2026",
                    "同标题标准", "2026-11-11",
                ).to_dict()]},
            ))
            repost = make_spec_doc(
                "http://www.caac.gov.cn/new/t2.html", "MH/T 9-2026",
                "同标题标准", "2026-11-11",
            )

            changes = storage.detect_changes({"15": [repost]})

            self.assertEqual(0, changes.new_count)
            self.assertEqual(1, changes.reposted_count)

    def test_same_doc_number_is_reposted_in_any_category(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = Storage(str(Path(tmp) / "regulations.json"))
            known = Document(
                title="甲通知", url="http://www.caac.gov.cn/old/a.html",
                category="通知公告", category_id="9", doc_number="民航局函〔2026〕1号",
                office_unit="", publish_date="2026-01-01",
            )
            storage.save(StorageState(last_check="", documents={"9": [known.to_dict()]}))
            repost = Document(
                title="乙通知", url="http://www.caac.gov.cn/new/b.html",
                category="通知公告", category_id="9", doc_number="民航局函〔2026〕1号",
                office_unit="", publish_date="2026-02-02",
            )

            changes = storage.detect_changes({"9": [repost]})

            self.assertEqual(1, changes.reposted_count)


class StorageLoadFailureTests(unittest.TestCase):
    def test_unreadable_state_raises_instead_of_returning_empty_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "regulations.json"
            path.write_text("{}", encoding="utf-8")
            storage = Storage(str(path))

            with mock.patch("builtins.open", side_effect=OSError("disk error")):
                with self.assertRaises(OSError):
                    storage.load()


class LegacyUrlMigrationDetectionTests(unittest.TestCase):
    def test_url_path_helpers(self):
        from src.storage import is_legacy_xxgk_url, is_new_xxgk_url

        self.assertTrue(is_legacy_xxgk_url("http://www.caac.gov.cn/XXGK/XXGK/MHGZ/202612/t1.html"))
        self.assertFalse(is_legacy_xxgk_url("https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/202612/t1.html"))
        self.assertTrue(is_new_xxgk_url("https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/202612/t1.html"))
        self.assertFalse(is_new_xxgk_url("http://www.caac.gov.cn/XXGK/XXGK/MHGZ/202612/t1.html"))

    def test_detect_changes_migrates_by_doc_number_and_suppresses_notification(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = Storage(str(Path(tmp) / "regulations.json"))
            old_url = "http://www.caac.gov.cn/XXGK/XXGK/GFXWJ/202610/t20261027_231948.html"
            new_url = "https://www.caac.gov.cn/xxgk/fdzdgknr/gfxwj/202610/t20261027_231948.html"
            storage.save(StorageState(
                last_check="2026-10-27T00:00:00",
                documents={
                    "14": [{
                        "title": "关于加强民航专业工程施工工期管理的通知",
                        "url": old_url,
                        "category": "规范性文件",
                        "category_id": "14",
                        "doc_number": "民航规〔2026〕24 号",
                        "publish_date": "2026-10-23",
                    }],
                },
            ))
            incoming = Document(
                title="关于加强民航专业工程施工工期管理的通知",
                url=new_url,
                category="规范性文件",
                category_id="14",
                doc_number="民航规〔2026〕24号",
                office_unit="",
                publish_date="2026-10-23",
            )

            changes = storage.detect_changes({"14": [incoming]})

            self.assertEqual(0, changes.new_count)
            self.assertEqual(1, changes.reposted_count)
            self.assertEqual({old_url: new_url}, changes.migrated_urls)

    def test_detect_changes_disambiguates_duplicate_doc_number_or_skips(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = Storage(str(Path(tmp) / "regulations.json"))
            old_a = "http://www.caac.gov.cn/XXGK/XXGK/TZTG/202601/t1.html"
            old_b = "http://www.caac.gov.cn/XXGK/XXGK/TZTG/202602/t2.html"
            storage.save(StorageState(
                last_check="2026-02-01T00:00:00",
                documents={
                    "9": [
                        {
                            "title": "关于开展冬季运行保障专项检查的通知",
                            "url": old_a,
                            "category_id": "9",
                            "doc_number": "民航电〔2026〕1号",
                            "publish_date": "2026-01-10",
                        },
                        {
                            "title": "关于开展春季运行保障专项检查的通知",
                            "url": old_b,
                            "category_id": "9",
                            "doc_number": "民航电〔2026〕1号",
                            "publish_date": "2026-02-10",
                        },
                    ],
                },
            ))
            unique_match = Document(
                title="关于开展春季运行保障专项检查的通知",
                url="https://www.caac.gov.cn/xxgk/fdzdgknr/tzgg/202602/t2.html",
                category="通知公告",
                category_id="9",
                doc_number="民航电〔2026〕1号",
                office_unit="",
                publish_date="2026-02-10",
            )
            changes = storage.detect_changes({"9": [unique_match]})
            self.assertEqual({old_b: unique_match.url}, changes.migrated_urls)
            self.assertEqual(0, changes.new_count)

            ambiguous = Document(
                title="关于其他事项的补充通知文件",
                url="https://www.caac.gov.cn/xxgk/fdzdgknr/tzgg/202603/t3.html",
                category="通知公告",
                category_id="9",
                doc_number="民航电〔2026〕1号",
                office_unit="",
                publish_date="2026-03-10",
            )
            changes_amb = storage.detect_changes({"9": [ambiguous]})
            self.assertEqual({}, changes_amb.migrated_urls)

    def test_detect_changes_migrates_title_and_date_across_all_categories(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = Storage(str(Path(tmp) / "regulations.json"))
            old_notice = "http://www.caac.gov.cn/XXGK/XXGK/TZTG/202611/t100.html"
            new_notice = "https://www.caac.gov.cn/xxgk/fdzdgknr/tzgg/202611/t100.html"
            old_short = "http://www.caac.gov.cn/XXGK/XXGK/TZTG/202611/t101.html"
            new_short = "https://www.caac.gov.cn/xxgk/fdzdgknr/tzgg/202611/t101.html"
            old_reply = "http://www.caac.gov.cn/XXGK/XXGK/JYTADF/202611/t200.html"
            new_reply = "https://www.caac.gov.cn/xxgk/fdzdgknr/jytadf/202611/t200.html"
            storage.save(StorageState(
                last_check="2026-11-11T00:00:00",
                documents={
                    "9": [
                        {
                            "title": "关于开展专项检查的通知",
                            "url": old_notice,
                            "category_id": "9",
                            "doc_number": "",
                            "publish_date": "2026-11-11",
                        },
                        {
                            "title": "重要通知",
                            "url": old_short,
                            "category_id": "9",
                            "doc_number": "",
                            "publish_date": "2026-11-11",
                        },
                    ],
                    "28": [{
                        "title": "对十四届全国人大三次会议第1234号建议的答复",
                        "url": old_reply,
                        "category_id": "28",
                        "doc_number": "",
                        "sign_date": "2026-11-05",
                    }],
                },
            ))

            changes = storage.detect_changes({
                "9": [
                    Document(
                        title="关于开展专项检查的通知",
                        url=new_notice,
                        category="通知公告",
                        category_id="9",
                        doc_number="",
                        office_unit="",
                        publish_date="2026-11-11",
                    ),
                    Document(
                        title="重要通知",
                        url=new_short,
                        category="通知公告",
                        category_id="9",
                        doc_number="",
                        office_unit="",
                        publish_date="2026-11-11",
                    ),
                ],
                "28": [
                    Document(
                        title="对十四届全国人大三次会议第1234号建议的答复",
                        url=new_reply,
                        category="建议提案答复",
                        category_id="28",
                        doc_number="",
                        office_unit="",
                        sign_date="2026-11-05",
                    ),
                ],
            })

            self.assertEqual(
                {old_notice: new_notice, old_reply: new_reply},
                changes.migrated_urls,
            )
            self.assertEqual(1, changes.new_count)
            self.assertEqual(new_short, changes.new_documents["9"][0].url)
            self.assertEqual(2, changes.reposted_count)

    def test_non_legacy_to_new_in_notice_category_still_counts_as_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = Storage(str(Path(tmp) / "regulations.json"))
            storage.save(StorageState(
                last_check="2026-11-11T00:00:00",
                documents={
                    "9": [{
                        "title": "关于开展专项检查的通知",
                        "url": "https://www.caac.gov.cn/xxgk/fdzdgknr/tzgg/202611/t1.html",
                        "category_id": "9",
                        "doc_number": "",
                        "publish_date": "2026-11-11",
                    }],
                },
            ))
            changes = storage.detect_changes({
                "9": [Document(
                    title="关于开展专项检查的通知",
                    url="https://www.caac.gov.cn/xxgk/fdzdgknr/tzgg/202611/t2.html",
                    category="通知公告",
                    category_id="9",
                    doc_number="",
                    office_unit="",
                    publish_date="2026-11-11",
                )],
            })
            self.assertEqual({}, changes.migrated_urls)
            self.assertEqual(1, changes.new_count)
            self.assertEqual(0, changes.reposted_count)


class ApplyUrlMigrationsTests(unittest.TestCase):
    def test_updates_state_downloads_js_preserves_pdf_and_leaves_r2_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            js_dir = Path(tmp) / "JS"
            data_dir.mkdir()
            js_dir.mkdir()
            storage = Storage(str(data_dir / "regulations.json"))

            old_reg = "http://www.caac.gov.cn/XXGK/XXGK/MHGZ/202612/t1.html"
            new_reg = "https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/202612/t1.html"
            old_norm = "http://www.caac.gov.cn/XXGK/XXGK/GFXWJ/202610/t2.html"
            new_norm = "https://www.caac.gov.cn/xxgk/fdzdgknr/gfxwj/202610/t2.html"
            old_coll = "http://www.caac.gov.cn/XXGK/XXGK/BZGF/202611/t3.html"
            new_coll = "https://www.caac.gov.cn/xxgk/fdzdgknr/bzgf/202611/t3.html"

            storage.save(StorageState(
                last_check="2026-12-01T00:00:00",
                documents={
                    "13": [{
                        "title": "规章一",
                        "url": old_reg,
                        "doc_number": "CCAR-21-R6",
                        "validity": "有效",
                        "office_unit": "政策法规司",
                        "pdf_url": "https://flighttoolbox.hudawang.cn/regulation/ccar21.pdf",
                    }],
                    "14": [{
                        "title": "规范一",
                        "url": old_norm,
                        "doc_number": "民航规〔2026〕24号",
                        "validity": "有效",
                        "publish_date": "2026-10-23",
                    }],
                    "15": [
                        {
                            "title": "标准三（旧）",
                            "url": old_coll,
                            "doc_number": "MH/T 100-2026",
                            "office_unit": "适航司",
                            "pdf_url": "https://flighttoolbox.hudawang.cn/specification/mht100.pdf",
                        },
                        {
                            "title": "标准三（新）",
                            "url": new_coll,
                            "doc_number": "MH/T 100-2026",
                            "office_unit": "",
                        },
                        # Unrelated preexisting duplicate should not be touched
                        {"title": "无关重复1", "url": "https://example.test/keep-dup"},
                        {"title": "无关重复2", "url": "https://example.test/keep-dup"},
                    ],
                },
            ))

            storage.save_download_index({
                old_reg: {"relative_path": "regulation/ccar21.pdf", "updated_at": "2026-12-01"},
                old_coll: {"relative_path": "specification/old.pdf", "updated_at": "2026-11-01"},
                new_coll: {"relative_path": "specification/new.pdf", "updated_at": "2026-11-02"},
            })

            r2_path = data_dir / "r2_uploads.json"
            r2_raw = '{"records": {"regulation/ccar21.pdf": {"r2_url": "https://flighttoolbox.hudawang.cn/regulation/ccar21.pdf"}}}\n'
            r2_path.write_text(r2_raw, encoding="utf-8", newline="\n")

            from src.storage import _write_js_data, _write_json_data

            norm_rows = [{
                "title": "规范一",
                "url": old_norm,
                "doc_type": "规范性文件",
                "validity": "有效",
                "sign_date": "2026年10月23日",
                "publish_date": "2026年10月23日",
                "doc_number": "民航规〔2026〕24号",
                "office_unit": "机场司",
                "file_number": "文号：民航规〔2026〕24号",
                "pdf_url": "https://flighttoolbox.hudawang.cn/normative/n1.pdf",
            }]
            _write_js_data(js_dir / "normative.js", norm_rows, "normativeData")
            _write_json_data(js_dir / "normative.json", norm_rows)

            spec_rows = [
                {
                    "title": "标准三（旧）",
                    "url": old_coll,
                    "doc_type": "标准规范",
                    "validity": "有效",
                    "publish_date": "2026年11月01日",
                    "doc_number": "MH/T 100-2026",
                    "office_unit": "适航司",
                    "pdf_url": "https://flighttoolbox.hudawang.cn/specification/mht100.pdf",
                },
                {
                    "title": "标准三（新）",
                    "url": new_coll,
                    "doc_type": "标准规范",
                    "validity": "有效",
                    "publish_date": "2026年11月01日",
                    "doc_number": "MH/T 100-2026",
                    "office_unit": "",
                },
            ]
            _write_js_data(js_dir / "specification.js", spec_rows, "standardData")
            _write_json_data(js_dir / "specification.json", spec_rows)

            counts = storage.apply_url_migrations(
                {old_reg: new_reg, old_norm: new_norm, old_coll: new_coll},
                js_dir=str(js_dir),
            )

            self.assertEqual({"state": 3, "downloads": 2, "js": 2}, counts)
            self.assertEqual(r2_raw, r2_path.read_text(encoding="utf-8"))

            # Verify state documents + legacy top-level arrays
            raw_state = json.loads((data_dir / "regulations.json").read_text(encoding="utf-8"))
            self.assertEqual([new_reg], [r["url"] for r in raw_state["documents"]["13"]])
            self.assertEqual([new_reg], [r["url"] for r in raw_state["regulations"]])
            self.assertEqual([new_norm], [r["url"] for r in raw_state["normatives"]])
            spec_state = raw_state["documents"]["15"]
            self.assertEqual(3, len(spec_state))
            self.assertEqual(new_coll, spec_state[0]["url"])
            self.assertEqual("标准三（新）", spec_state[0]["title"])
            self.assertEqual("适航司", spec_state[0]["office_unit"])
            self.assertEqual(
                "https://flighttoolbox.hudawang.cn/specification/mht100.pdf",
                spec_state[0]["pdf_url"],
            )
            # In-memory cache refreshed too
            self.assertEqual([new_reg], [r["url"] for r in storage.load().documents["13"]])

            # Verify downloads.json: relative_path kept, existing new_coll not overwritten
            dl = storage.load_download_index()
            self.assertNotIn(old_reg, dl)
            self.assertNotIn(old_coll, dl)
            self.assertEqual("regulation/ccar21.pdf", dl[new_reg]["relative_path"])
            self.assertEqual("specification/new.pdf", dl[new_coll]["relative_path"])

            # Verify JS preserves key order, file_number, and pdf_url
            migrated_norm = json.loads((js_dir / "normative.json").read_text(encoding="utf-8"))
            self.assertEqual(new_norm, migrated_norm[0]["url"])
            self.assertEqual(list(norm_rows[0].keys()), list(migrated_norm[0].keys()))
            self.assertEqual("文号：民航规〔2026〕24号", migrated_norm[0]["file_number"])
            self.assertEqual(
                "https://flighttoolbox.hudawang.cn/normative/n1.pdf",
                migrated_norm[0]["pdf_url"],
            )
            migrated_spec = json.loads((js_dir / "specification.json").read_text(encoding="utf-8"))
            self.assertEqual(1, len(migrated_spec))
            self.assertEqual(new_coll, migrated_spec[0]["url"])
            self.assertEqual(
                "https://flighttoolbox.hudawang.cn/specification/mht100.pdf",
                migrated_spec[0]["pdf_url"],
            )
            # Confirm JS file is LF only
            self.assertNotIn("\r\n", (js_dir / "normative.js").read_text(encoding="utf-8"))


class WriteDataManifestTests(unittest.TestCase):
    def test_writes_exact_schema_counts_sha256_lf_and_mode(self):
        from src.storage import _write_json_data, write_data_manifest

        with tempfile.TemporaryDirectory() as tmp:
            js_dir = Path(tmp) / "JS"
            _write_json_data(js_dir / "regulation.json", [{"title": "R1"}])
            _write_json_data(js_dir / "normative.json", [{"title": "N1"}, {"title": "N2"}])
            _write_json_data(js_dir / "specification.json", [])

            chmod_calls = []
            real_chmod = os.chmod

            def _spy_chmod(path, mode):
                chmod_calls.append((str(path), mode))
                return real_chmod(path, mode)

            with mock.patch("src.storage.os.chmod", side_effect=_spy_chmod):
                manifest = write_data_manifest(js_dir)

            manifest_path = js_dir / "manifest.json"
            raw_text = manifest_path.read_text(encoding="utf-8")
            self.assertNotIn("\r\n", raw_text)
            self.assertTrue(raw_text.endswith("\n"))
            self.assertEqual(manifest, json.loads(raw_text))
            self.assertTrue(chmod_calls)
            self.assertEqual(0o644, chmod_calls[-1][1])
            if os.name != "nt":
                self.assertEqual(0o644, stat.S_IMODE(manifest_path.stat().st_mode))

            self.assertEqual(
                ["version", "source", "lastUpdated", "basePath", "files", "totalCount"],
                list(manifest.keys()),
            )
            self.assertEqual(1, manifest["version"])
            self.assertEqual("CAAC", manifest["source"])
            self.assertEqual("data/v1", manifest["basePath"])
            self.assertRegex(manifest["lastUpdated"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
            self.assertEqual(3, manifest["totalCount"])
            self.assertEqual(
                ["regulation", "normative", "specification"],
                list(manifest["files"].keys()),
            )

            for key, label, filename, count in (
                ("regulation", "民航规章", "regulation.json", 1),
                ("normative", "规范性文件", "normative.json", 2),
                ("specification", "标准规范", "specification.json", 0),
            ):
                entry = manifest["files"][key]
                expected_sha = hashlib.sha256((js_dir / filename).read_bytes()).hexdigest()
                self.assertEqual(
                    {
                        "label": label,
                        "filename": filename,
                        "path": f"data/v1/{filename}",
                        "count": count,
                        "sha256": expected_sha,
                    },
                    entry,
                )

    def test_handles_missing_files_and_non_list_json_gracefully(self):
        from src.storage import write_data_manifest

        with tempfile.TemporaryDirectory() as tmp:
            js_dir = Path(tmp) / "JS"
            js_dir.mkdir(parents=True)
            non_list_path = js_dir / "regulation.json"
            non_list_bytes = b'{"not": "a list"}\n'
            non_list_path.write_bytes(non_list_bytes)

            manifest = write_data_manifest(js_dir)

            self.assertEqual(0, manifest["totalCount"])
            self.assertEqual(0, manifest["files"]["regulation"]["count"])
            self.assertEqual(
                hashlib.sha256(non_list_bytes).hexdigest(),
                manifest["files"]["regulation"]["sha256"],
            )
            for missing_key in ("normative", "specification"):
                self.assertEqual(0, manifest["files"][missing_key]["count"])
                self.assertEqual("", manifest["files"][missing_key]["sha256"])


if __name__ == "__main__":
    unittest.main()
