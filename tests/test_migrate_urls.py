from dataclasses import dataclass
import hashlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from scripts import migrate_urls
from src.storage import Storage, StorageState, _write_js_data, _write_json_data


@dataclass
class _FakeJpaasItem:
    title: str
    url: str
    publish_date: str = ""
    doc_number: str = ""
    validity: str = ""
    office_unit: str = ""
    category_id: str = ""


class PlanUrlMigrationsTests(unittest.TestCase):
    def test_tier1_matches_doc_number_with_whitespace_and_bracket_variants(self):
        old_url = "http://www.caac.gov.cn/XXGK/XXGK/GFXWJ/202610/t20261027_1.html"
        new_url = "https://www.caac.gov.cn/xxgk/fdzdgknr/gfxwj/202610/t20261027_1.html"
        state_docs = {
            "14": [{
                "title": "关于加强民航专业工程施工工期管理的通知",
                "url": old_url,
                "doc_number": "民航规〔2026〕24 号",
                "publish_date": "2026-10-23",
            }],
        }
        new_items = {
            "14": [
                _FakeJpaasItem(
                    title="关于加强民航专业工程施工工期管理的通知",
                    url=new_url,
                    doc_number="民航规[2026]24号",
                    publish_date="2026-10-23",
                    category_id="14",
                ),
            ],
        }

        url_map, stats = migrate_urls.plan_url_migrations(state_docs, new_items)

        self.assertEqual({old_url: new_url}, url_map)
        self.assertEqual(1, stats["14"]["tier1"])
        self.assertEqual(1, stats["14"]["matched"])
        self.assertEqual(0, stats["14"]["ambiguous"])
        self.assertEqual([f"{old_url} -> {new_url}"], stats["14"]["samples"])

    def test_tier1_disambiguates_multiple_hits_or_marks_ambiguous(self):
        old_a = "http://www.caac.gov.cn/XXGK/XXGK/TZTG/202601/t1.html"
        old_b = "http://www.caac.gov.cn/XXGK/XXGK/TZTG/202602/t2.html"
        new_a = "https://www.caac.gov.cn/xxgk/fdzdgknr/tzgg/202601/t1.html"
        new_a2 = "https://www.caac.gov.cn/xxgk/fdzdgknr/tzgg/202601/t1_dup.html"
        state_docs = {
            "9": [
                {
                    "title": "关于开展冬季保障专项检查的通知",
                    "url": old_a,
                    "doc_number": "民航电〔2026〕8号",
                    "publish_date": "2026-01-10",
                },
                {
                    "title": "关于补充说明有关事项的通知文件",
                    "url": old_b,
                    "doc_number": "民航电〔2026〕8号",
                    "publish_date": "2026-02-10",
                },
            ],
        }
        new_items = {
            "9": [
                _FakeJpaasItem(
                    title="关于开展冬季保障专项检查的通知",
                    url=new_a,
                    doc_number="民航电〔2026〕8号",
                    publish_date="2026-01-10",
                ),
                _FakeJpaasItem(
                    title="关于其他冬季保障专项工作的通知",
                    url=new_a2,
                    doc_number="民航电〔2026〕8号",
                    publish_date="2026-01-11",
                ),
            ],
        }

        url_map, stats = migrate_urls.plan_url_migrations(state_docs, new_items)

        self.assertEqual({old_a: new_a}, url_map)
        self.assertEqual(1, stats["9"]["tier1"])
        self.assertEqual(1, stats["9"]["ambiguous"])

    def test_tier2_matches_js_chinese_date_and_handles_short_title_guard(self):
        old_js_only = "http://www.caac.gov.cn/XXGK/XXGK/GFXWJ/202505/t9.html"
        new_js_only = "https://www.caac.gov.cn/xxgk/fdzdgknr/gfxwj/202505/t9.html"
        old_short = "http://www.caac.gov.cn/XXGK/XXGK/GFXWJ/202505/t10.html"
        new_short = "https://www.caac.gov.cn/xxgk/fdzdgknr/gfxwj/202505/t10.html"

        state_docs = {"14": []}
        js_rows = {
            "14": [
                {
                    "title": "民航局关于印发机场运行管理指南的通知",
                    "url": old_js_only,
                    "doc_number": "交通运输部令2025年第9号",
                    "publish_date": "2025年5月9日",
                },
                {
                    "title": "通知公告",
                    "url": old_short,
                    "doc_number": "",
                    "publish_date": "2025年5月9日",
                },
            ],
        }
        new_items = {
            "14": [
                _FakeJpaasItem(
                    title="民航局关于印发机场运行管理指南的通知",
                    url=new_js_only,
                    doc_number="CCAR-999",
                    publish_date="2025-05-09",
                ),
                _FakeJpaasItem(
                    title="通知公告",
                    url=new_short,
                    doc_number="",
                    publish_date="2025-05-09",
                ),
            ],
        }

        url_map, stats = migrate_urls.plan_url_migrations(
            state_docs, new_items, js_rows_by_cat=js_rows
        )

        self.assertEqual({old_js_only: new_js_only}, url_map)
        self.assertEqual(2, stats["14"]["total_legacy"])
        self.assertEqual(1, stats["14"]["tier2"])
        self.assertEqual(1, stats["14"]["unmatched"])

    def test_tier3_matches_only_when_unique_in_both_lists(self):
        old_unique = "http://www.caac.gov.cn/XXGK/XXGK/MHGZ/202001/t1.html"
        new_unique = "https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/202001/t1.html"
        old_dup1 = "http://www.caac.gov.cn/XXGK/XXGK/MHGZ/202101/t2.html"
        old_dup2 = "http://www.caac.gov.cn/XXGK/XXGK/MHGZ/202201/t3.html"
        new_dup = "https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/202201/t3.html"

        js_rows = {
            "13": [
                {"title": "民用航空器适航审定特殊管理规定", "url": old_unique, "doc_number": ""},
                {"title": "通用航空安全运行监督管理办法", "url": old_dup1, "doc_number": ""},
                {"title": "通用航空安全运行监督管理办法", "url": old_dup2, "doc_number": ""},
            ],
        }
        new_items = {
            "13": [
                _FakeJpaasItem(title="民用航空器适航审定特殊管理规定", url=new_unique),
                _FakeJpaasItem(title="通用航空安全运行监督管理办法", url=new_dup),
            ],
        }

        url_map, stats = migrate_urls.plan_url_migrations(
            {"13": []}, new_items, js_rows_by_cat=js_rows
        )

        self.assertEqual({old_unique: new_unique}, url_map)
        self.assertEqual(1, stats["13"]["tier3"])
        self.assertEqual(2, stats["13"]["ambiguous"])

    def test_tier3_rejects_conflicting_non_empty_doc_numbers(self):
        old_url = "http://www.caac.gov.cn/XXGK/XXGK/MHGZ/202001/t1.html"
        new_url = "https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/202601/t2.html"
        state_docs = {
            "13": [{
                "title": "民用航空器驾驶员合格审定规则",
                "url": old_url,
                "doc_number": "CCAR-61-R5",
                "publish_date": "2020-01-01",
            }],
        }
        new_items = {
            "13": [
                _FakeJpaasItem(
                    title="民用航空器驾驶员合格审定规则",
                    url=new_url,
                    doc_number="CCAR-61-R6",
                    publish_date="2026-12-16",
                ),
            ],
        }

        url_map, stats = migrate_urls.plan_url_migrations(state_docs, new_items)

        self.assertEqual({}, url_map)
        self.assertEqual(0, stats["13"]["tier3"])
        self.assertEqual(1, stats["13"]["ambiguous"])

    def test_many_to_one_different_titles_marked_ambiguous_same_title_allowed(self):
        old_diff1 = "http://www.caac.gov.cn/XXGK/XXGK/BZGF/202601/t1.html"
        old_diff2 = "http://www.caac.gov.cn/XXGK/XXGK/BZGF/202601/t2.html"
        new_diff = "https://www.caac.gov.cn/xxgk/fdzdgknr/bzgf/202601/t1.html"

        old_same1 = "http://www.caac.gov.cn/XXGK/XXGK/BZGF/202602/t3.html"
        old_same2 = "http://www.caac.gov.cn/XXGK/XXGK/BZGF/202602/t4.html"
        new_same = "https://www.caac.gov.cn/xxgk/fdzdgknr/bzgf/202602/t3.html"

        state_docs = {
            "15": [
                {"title": "行业标准甲技术规范要求", "url": old_diff1, "doc_number": "MH/T 1-2026", "publish_date": "2026-01-01"},
                {"title": "行业标准乙技术规范要求", "url": old_diff2, "doc_number": "MH/T 1-2026", "publish_date": "2026-01-01"},
                {"title": "行业标准丙重复发布规范", "url": old_same1, "doc_number": "MH/T 2-2026", "publish_date": "2026-02-01"},
                {"title": "行业标准丙重复发布规范", "url": old_same2, "doc_number": "MH/T 2-2026", "publish_date": "2026-02-01"},
            ],
        }
        new_items = {
            "15": [
                _FakeJpaasItem(title="行业标准甲技术规范要求", url=new_diff, doc_number="MH/T 1-2026", publish_date="2026-01-01"),
                _FakeJpaasItem(title="行业标准丙重复发布规范", url=new_same, doc_number="MH/T 2-2026", publish_date="2026-02-01"),
            ],
        }

        url_map, stats = migrate_urls.plan_url_migrations(state_docs, new_items)

        self.assertEqual({old_same1: new_same, old_same2: new_same}, url_map)
        self.assertEqual(2, stats["15"]["matched"])
        self.assertEqual(2, stats["15"]["ambiguous"])


class ManifestAndCliTests(unittest.TestCase):
    def test_regenerate_manifest_matches_workflow_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            js_dir = Path(tmp) / "JS"
            reg_rows = [{"title": "A", "url": "https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/t1.html"}]
            norm_rows = [
                {"title": "B1", "url": "https://www.caac.gov.cn/xxgk/fdzdgknr/gfxwj/t1.html"},
                {"title": "B2", "url": "https://www.caac.gov.cn/xxgk/fdzdgknr/gfxwj/t2.html"},
            ]
            _write_json_data(js_dir / "regulation.json", reg_rows)
            _write_json_data(js_dir / "normative.json", norm_rows)
            _write_json_data(js_dir / "specification.json", [])

            manifest = migrate_urls.regenerate_manifest(js_dir)
            raw_text = (js_dir / "manifest.json").read_text(encoding="utf-8")
            self.assertNotIn("\r\n", raw_text)
            self.assertTrue(raw_text.endswith("\n"))

            self.assertEqual(1, manifest["version"])
            self.assertEqual("CAAC", manifest["source"])
            self.assertEqual("data/v1", manifest["basePath"])
            self.assertTrue(manifest["lastUpdated"].endswith("Z"))
            self.assertEqual(3, manifest["totalCount"])
            self.assertEqual(["regulation", "normative", "specification"], list(manifest["files"]))
            for key, label, filename, count in (
                ("regulation", "民航规章", "regulation.json", 1),
                ("normative", "规范性文件", "normative.json", 2),
                ("specification", "标准规范", "specification.json", 0),
            ):
                entry = manifest["files"][key]
                self.assertEqual(label, entry["label"])
                self.assertEqual(filename, entry["filename"])
                self.assertEqual(f"data/v1/{filename}", entry["path"])
                self.assertEqual(count, entry["count"])
                expected_sha = hashlib.sha256((js_dir / filename).read_bytes()).hexdigest()
                self.assertEqual(expected_sha, entry["sha256"])

    def _make_fake_jpaas_module(self, items_by_cat: dict[str, list]):
        fake_mod = types.ModuleType("src.jpaas_api")
        fake_mod.JPAAS_CATEGORY_KEYS = {"13": ("6",), "14": ("7",), "15": ("8",)}

        class _Fetcher:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def fetch_all_items(self, category_id: str, page_size: int = 100, max_pages: int = 50):
                return list(items_by_cat.get(category_id, []))

        fake_mod.JpaasListFetcher = _Fetcher
        return fake_mod

    def test_cli_dry_run_and_apply_preserve_pdf_urls_and_r2_index(self):
        old_url = "http://www.caac.gov.cn/XXGK/XXGK/MHGZ/202612/t1.html"
        new_url = "https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/202612/t1.html"
        pdf_url = "https://flighttoolbox.hudawang.cn/regulation/ccar21.pdf"

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            js_dir = Path(tmp) / "JS"
            data_dir.mkdir()
            js_dir.mkdir()
            state_path = data_dir / "regulations.json"
            storage = Storage(str(state_path))
            storage.save(StorageState(
                last_check="2026-12-01T00:00:00",
                documents={
                    "13": [{
                        "title": "民用航空产品和零部件合格审定规定",
                        "url": old_url,
                        "doc_number": "CCAR-21-R6",
                        "validity": "有效",
                        "office_unit": "政策法规司",
                        "pdf_url": pdf_url,
                    }],
                },
            ))
            storage.save_download_index({
                old_url: {"relative_path": "regulation/ccar21.pdf", "updated_at": "2026-12-01"},
            })
            r2_path = data_dir / "r2_uploads.json"
            r2_raw = '{"records": {"regulation/ccar21.pdf": {"r2_url": "' + pdf_url + '"}}}\n'
            r2_path.write_text(r2_raw, encoding="utf-8", newline="\n")

            reg_rows = [{
                "title": "民用航空产品和零部件合格审定规定",
                "url": old_url,
                "doc_type": "CCAR规章",
                "validity": "有效",
                "doc_number": "CCAR-21-R6",
                "office_unit": "政策法规司",
                "pdf_url": pdf_url,
            }]
            _write_js_data(js_dir / "regulation.js", reg_rows, "regulationData")
            _write_json_data(js_dir / "regulation.json", reg_rows)

            state_before = state_path.read_text(encoding="utf-8")
            js_before = (js_dir / "regulation.json").read_text(encoding="utf-8")

            fake_mod = self._make_fake_jpaas_module({
                "13": [_FakeJpaasItem(
                    title="民用航空产品和零部件合格审定规定",
                    url=new_url,
                    doc_number="CCAR-21-R6",
                    validity="有效",
                    category_id="13",
                )],
            })

            with mock.patch.dict(sys.modules, {"src.jpaas_api": fake_mod}):
                rc_dry = migrate_urls.main([
                    "--state", str(state_path),
                    "--js-dir", str(js_dir),
                    "--categories", "13",
                ])
                self.assertEqual(0, rc_dry)
                self.assertEqual(state_before, state_path.read_text(encoding="utf-8"))
                self.assertEqual(js_before, (js_dir / "regulation.json").read_text(encoding="utf-8"))
                self.assertFalse((js_dir / "manifest.json").exists())

                rc_apply = migrate_urls.main([
                    "--state", str(state_path),
                    "--js-dir", str(js_dir),
                    "--categories", "13",
                    "--apply",
                ])
                self.assertEqual(0, rc_apply)

            self.assertEqual(r2_raw, r2_path.read_text(encoding="utf-8"))
            updated_state = Storage(str(state_path)).load()
            self.assertEqual([new_url], [r["url"] for r in updated_state.documents["13"]])
            updated_js = json.loads((js_dir / "regulation.json").read_text(encoding="utf-8"))
            self.assertEqual([new_url], [r["url"] for r in updated_js])
            self.assertEqual(pdf_url, updated_js[0]["pdf_url"])
            updated_dl = Storage(str(state_path)).load_download_index()
            self.assertEqual([new_url], list(updated_dl))
            manifest = json.loads((js_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(1, manifest["files"]["regulation"]["count"])

    def test_verify_js_pdf_urls_detects_loss(self):
        with tempfile.TemporaryDirectory() as tmp:
            js_dir = Path(tmp) / "JS"
            old_url = "http://www.caac.gov.cn/XXGK/XXGK/MHGZ/202612/t1.html"
            new_url = "https://www.caac.gov.cn/xxgk/fdzdgknr/mhgz/202612/t1.html"
            _write_json_data(js_dir / "regulation.json", [
                {"url": old_url, "pdf_url": "https://flighttoolbox.hudawang.cn/a.pdf"},
            ])
            snapshot = migrate_urls._snapshot_js_pdf_urls(js_dir, {old_url: new_url})

            # Simulate accidental pdf_url loss
            _write_json_data(js_dir / "regulation.json", [{"url": new_url}])
            errors = migrate_urls._verify_js_pdf_urls(js_dir, snapshot)
            self.assertEqual(1, len(errors))
            self.assertIn(new_url, errors[0])


if __name__ == "__main__":
    unittest.main()
