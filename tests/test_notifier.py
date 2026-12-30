import email
import os
import unittest
from datetime import timedelta
from email.utils import parsedate_to_datetime
from types import SimpleNamespace
from unittest.mock import patch

from src.crawler import Document
from src.jpaas_api import CrawlHealthReport, HealthIssue
from src.notifier import Notifier


def make_doc(url: str, title: str = "", doc_number: str = "") -> Document:
    return Document(
        title=title or f"Doc {url}",
        url=url,
        category="民航规章",
        category_id="13",
        doc_number=doc_number,
        office_unit="",
    )


class UpdateMarkingTests(unittest.TestCase):
    """Documents whose metadata changed are visibly marked as updates."""

    def setUp(self):
        self.new_doc = make_doc("https://example.test/13/new", "新增规章")
        self.updated_doc = make_doc(
            "https://example.test/13/updated", "更新规章", "CCAR-91-R5"
        )
        self.documents = {"民航规章": [self.new_doc, self.updated_doc]}

    def test_plain_text_marks_only_updated_documents(self):
        notifier = Notifier()
        _, plain, _ = notifier.format_update_message(
            self.documents, updated_urls={self.updated_doc.url}
        )

        self.assertIn("其中更新 1 条", plain)
        updated_lines = [line for line in plain.splitlines() if "🔄 [更新]" in line]
        self.assertEqual(1, len(updated_lines))
        self.assertIn("更新规章", updated_lines[0])
        self.assertNotIn(f"🔄 [更新] {self.new_doc.title}", plain)

    def test_html_shows_update_badge_only_for_updated_documents(self):
        notifier = Notifier()
        _, _, html = notifier.format_update_message(
            self.documents, updated_urls={self.updated_doc.url}
        )

        self.assertEqual(1, html.count(">更新</span>"))

    def test_no_marking_without_updated_urls(self):
        notifier = Notifier()
        _, plain, html = notifier.format_update_message(self.documents)

        self.assertNotIn("🔄 [更新]", plain)
        self.assertNotIn("其中更新", plain)
        self.assertNotIn(">更新</span>", html)


class OtherCategorySummaryTests(unittest.TestCase):
    """A heartbeat still tells the reader how many other-category docs were seen."""

    def test_plain_and_html_include_other_category_summary(self):
        notifier = Notifier()
        title, plain, html = notifier.format_update_message(
            {},
            other_updates={"通知公告": 2, "政策发布": 1},
        )

        self.assertIn("0 条", title)
        self.assertIn("其他分类新增: 3 条", plain)
        self.assertIn("通知公告 2", plain)
        self.assertIn("政策发布 1", plain)
        self.assertIn("未展开", plain)
        self.assertIn("其他分类新增 3 条", html)
        self.assertIn("未展开", html)

    def test_other_category_summary_appears_next_to_notified_documents(self):
        notifier = Notifier()
        _, plain, html = notifier.format_update_message(
            {"民航规章": [make_doc("https://example.test/13/new", "新增规章")]},
            other_updates={"通知公告": 1},
        )

        self.assertIn("新增文件: 1 条", plain)
        self.assertIn("其他分类新增: 1 条", plain)
        self.assertIn("其他分类新增 1 条", html)

    def test_no_other_category_summary_without_other_updates(self):
        notifier = Notifier()
        _, plain, html = notifier.format_update_message(
            {"民航规章": [make_doc("https://example.test/13/new", "新增规章")]}
        )

        self.assertNotIn("其他分类新增", plain)
        self.assertNotIn("其他分类新增", html)


class EmailSendingTests(unittest.TestCase):
    """_send_email sets required headers and validates parsed recipients."""

    def test_send_email_sets_beijing_rfc2822_date_header(self):
        env = {
            "EMAIL_USER": "sender@example.test",
            "EMAIL_PASS": "test-password",
            "EMAIL_TO": "reader@example.test",
        }
        with patch.dict(os.environ, env, clear=True), patch(
            "smtplib.SMTP_SSL"
        ) as mock_smtp:
            server = mock_smtp.return_value.__enter__.return_value
            Notifier()._send_email("测试主题", "测试正文")

        mock_smtp.assert_called_once()
        server.sendmail.assert_called_once()
        raw_message = server.sendmail.call_args.args[2]
        parsed = email.message_from_string(raw_message)
        self.assertIsNotNone(parsed["Date"])
        parsed_dt = parsedate_to_datetime(parsed["Date"])
        self.assertEqual(timedelta(hours=8), parsed_dt.utcoffset())

    def test_send_email_strips_multiple_recipients_and_trailing_comma(self):
        env = {
            "EMAIL_USER": "sender@example.test",
            "EMAIL_PASS": "test-password",
            "EMAIL_TO": " alice@example.test , bob@example.test , ",
        }
        with patch.dict(os.environ, env, clear=True), patch(
            "smtplib.SMTP_SSL"
        ) as mock_smtp:
            server = mock_smtp.return_value.__enter__.return_value
            Notifier()._send_email("测试主题", "测试正文")

        server.sendmail.assert_called_once()
        sender, recipients, raw_message = server.sendmail.call_args.args
        parsed = email.message_from_string(raw_message)
        self.assertEqual("sender@example.test", sender)
        self.assertEqual(
            ["alice@example.test", "bob@example.test"], recipients
        )
        self.assertEqual("alice@example.test, bob@example.test", parsed["To"])

    def test_send_email_rejects_whitespace_and_commas_only_recipients(self):
        env = {
            "EMAIL_USER": "sender@example.test",
            "EMAIL_PASS": "test-password",
            "EMAIL_TO": " , , ",
        }
        with patch.dict(os.environ, env, clear=True), patch(
            "smtplib.SMTP_SSL"
        ) as mock_smtp:
            with self.assertRaises(ValueError):
                Notifier()._send_email("测试主题", "测试正文")

        mock_smtp.assert_not_called()

    def test_send_email_explicit_empty_to_addrs_does_not_fallback_to_email_to(self):
        env = {
            "EMAIL_USER": "sender@example.test",
            "EMAIL_PASS": "test-password",
            "EMAIL_TO": "subscriber@example.test",
        }
        with patch.dict(os.environ, env, clear=True), patch(
            "smtplib.SMTP_SSL"
        ) as mock_smtp:
            with self.assertRaises(ValueError):
                Notifier()._send_email("测试主题", "测试正文", to_addrs="")

        mock_smtp.assert_not_called()


class HealthAlertRenderingTests(unittest.TestCase):
    """Signal A (errors) and signal B (warnings) render clearly and escape HTML."""

    def test_error_signal_renders_title_plain_and_html_with_escaping(self):
        report = SimpleNamespace(
            checked_at="2026-12-30T10:00:00+08:00",
            checked_categories=["13", "14", "15"],
            page_id_used="page-1",
            page_id_refreshed=False,
            has_errors=True,
            has_warnings=False,
            has_issues=True,
            errors=[
                SimpleNamespace(
                    severity="error",
                    code="empty_page",
                    category_id="13",
                    category_name="民航规章",
                    summary="民航规章第1页为空 <script>alert(1)</script>",
                    detail="raw_count=0",
                )
            ],
            warnings=[],
        )
        notifier = Notifier()

        title_zero, plain_zero, html_zero = notifier.format_update_message(
            {}, health_report=report
        )
        self.assertEqual("⚠️ [栏目采集异常] CAAC 文件更新通知 (0 条)", title_zero)
        self.assertIn("【栏目采集异常提醒】", plain_zero)
        self.assertIn("民航规章第1页为空 <script>alert(1)</script>", plain_zero)
        self.assertIn("其余正常分类文件采集与推送不受影响", plain_zero)
        self.assertIn("background: #FF3B30;", html_zero)
        self.assertIn(">!</span>", html_zero)
        self.assertIn("部分栏目采集异常", html_zero)
        self.assertIn("background: #FFF2F2; border: 1px solid #FFCCC7; color: #CF1322;", html_zero)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_zero)
        self.assertNotIn("<script>alert(1)</script>", html_zero)
        self.assertIn("其余正常分类文件采集与推送不受影响", html_zero)

        _, _, html_nonzero = notifier.format_update_message(
            {"规范性文件": [make_doc("https://example.test/14/doc", "新文件")]},
            health_report=report,
        )
        self.assertIn("检测完成（部分栏目异常）", html_nonzero)

    def test_warning_signal_renders_amber_banner_for_dict_report(self):
        report = {
            "checked_at": "2026-12-30T10:00:00+08:00",
            "checked_categories": ["13", "14", "15"],
            "page_id_used": "page-2",
            "page_id_refreshed": True,
            "has_errors": False,
            "has_warnings": True,
            "has_issues": True,
            "errors": [],
            "warnings": [
                {
                    "severity": "warning",
                    "code": "page_id_drift",
                    "category_id": "14",
                    "category_name": "规范性文件",
                    "summary": "栏目 pageId 发生漂移 <b>check</b>",
                    "detail": "old->new",
                }
            ],
        }
        notifier = Notifier()
        title, plain, html = notifier.format_update_message({}, health_report=report)

        self.assertEqual("⚠️ [栏目结构预警] CAAC 文件更新通知 (0 条)", title)
        self.assertIn("【栏目结构预警】", plain)
        self.assertIn("当前采集暂未中断，请留意官网栏目变动", plain)
        self.assertIn("background: #FFFBE6; border: 1px solid #FFE58F; color: #AD6800;", html)
        self.assertIn("&lt;b&gt;check&lt;/b&gt;", html)
        self.assertNotIn("<b>check</b>", html)
        self.assertNotIn("background: #FF3B30;", html)

    def test_no_issues_keeps_default_title_and_no_alert_cards(self):
        report = {
            "errors": [],
            "warnings": [],
            "has_errors": False,
            "has_warnings": False,
            "has_issues": False,
        }
        notifier = Notifier()
        title, plain, html = notifier.format_update_message({}, health_report=report)

        self.assertEqual("📋 CAAC 文件更新通知 (0 条)", title)
        self.assertNotIn("栏目采集异常提醒", plain)
        self.assertNotIn("栏目结构预警", plain)
        self.assertNotIn("#FFF2F2", html)
        self.assertNotIn("#FFFBE6", html)

        title_none, plain_none, html_none = notifier.format_update_message({}, health_report=None)
        self.assertEqual("📋 CAAC 文件更新通知 (0 条)", title_none)
        self.assertNotIn("栏目采集异常提醒", plain_none)
        self.assertNotIn("#FFF2F2", html_none)

    def test_real_crawl_health_report_renders_error_and_warning_together(self):
        report = CrawlHealthReport(
            checked_categories=["13", "14", "15"],
            page_id_used="DOezZMFu10VTHYdG98M94",
            page_id_refreshed=True,
            issues=[
                HealthIssue(
                    severity="error",
                    code="list_empty_raw",
                    category_id="13",
                    category_name="民航规章",
                    summary="民航规章首包为空",
                    detail="raw_page1_total=0",
                ),
                HealthIssue(
                    severity="warning",
                    code="page_id_drifted",
                    category_id="",
                    category_name="核心栏目",
                    summary="pageId 已自动刷新",
                    detail="old->new",
                ),
            ],
        )
        title, plain, html = Notifier().format_update_message({}, health_report=report)

        self.assertEqual("⚠️ [栏目采集异常] CAAC 文件更新通知 (0 条)", title)
        self.assertIn("【栏目采集异常提醒】", plain)
        self.assertIn("民航规章首包为空", plain)
        self.assertIn("【栏目结构预警】", plain)
        self.assertIn("pageId 已自动刷新", plain)
        self.assertIn("#FFF2F2", html)
        self.assertIn("#FFFBE6", html)

    def test_malformed_report_fields_do_not_crash_or_split_strings(self):
        malformed = {
            "checked_at": "",
            "checked_categories": "13",
            "errors": "oops",
            "warnings": "warn",
        }
        notifier = Notifier()
        title, _, _ = notifier.format_update_message({}, health_report=malformed)
        self.assertEqual("📋 CAAC 文件更新通知 (0 条)", title)
        _, plain_admin, _ = notifier.format_admin_alert_email(malformed)
        self.assertIn("checked_categories: \n", plain_admin)
        self.assertIn("+08:00", plain_admin)


class AdminAlertEmailTests(unittest.TestCase):
    """Technical alerts go exclusively to ALERT_EMAIL_TO when configured."""

    def _sample_report(self):
        return {
            "checked_at": "2026-12-30T10:00:00+08:00",
            "checked_categories": ["13", "14", "15"],
            "page_id_used": "DOezZMFu10VTHYdG98M94",
            "page_id_refreshed": True,
            "has_errors": True,
            "has_warnings": True,
            "has_issues": True,
            "errors": [
                {
                    "severity": "error",
                    "code": "empty_page",
                    "category_id": "13",
                    "category_name": "民航规章",
                    "summary": "规章列表为空",
                    "detail": "<raw error='1'>",
                }
            ],
            "warnings": [
                {
                    "severity": "warning",
                    "code": "tree_key_missing",
                    "category_id": "15",
                    "category_name": "标准规范",
                    "summary": "目录节点缺失",
                    "detail": "key=8 missing",
                }
            ],
        }

    def test_skips_when_alert_email_to_missing_or_blank(self):
        for alert_to in ("", " , , "):
            env = {
                "EMAIL_USER": "sender@example.test",
                "EMAIL_PASS": "test-password",
                "EMAIL_TO": "subscriber@example.test",
                "ALERT_EMAIL_TO": alert_to,
            }
            with patch.dict(os.environ, env, clear=True), patch(
                "smtplib.SMTP_SSL"
            ) as mock_smtp:
                self.assertFalse(Notifier().send_admin_alert(self._sample_report()))
                mock_smtp.assert_not_called()

        for missing_env in (
            {"EMAIL_USER": "sender@example.test", "EMAIL_PASS": "pw"},
            {"EMAIL_USER": "sender@example.test", "ALERT_EMAIL_TO": "ops@example.test"},
            {"EMAIL_PASS": "pw", "ALERT_EMAIL_TO": "ops@example.test"},
        ):
            with patch.dict(os.environ, missing_env, clear=True), patch(
                "smtplib.SMTP_SSL"
            ) as mock_smtp:
                self.assertFalse(Notifier().send_admin_alert(self._sample_report()))
                mock_smtp.assert_not_called()

    def test_real_crawl_health_report_populates_beijing_checked_at(self):
        report = CrawlHealthReport(
            checked_categories=["13", "14", "15"],
            page_id_used="DOezZMFu10VTHYdG98M94",
            page_id_refreshed=False,
            issues=[
                HealthIssue(
                    severity="warning",
                    code="tree_key_empty",
                    category_id="15",
                    category_name="标准规范",
                    summary="标准规范计数为 0",
                    detail="infoNum=0",
                )
            ],
        )
        env = {
            "EMAIL_USER": "sender@example.test",
            "EMAIL_PASS": "test-password",
            "EMAIL_TO": "subscriber@example.test",
            "ALERT_EMAIL_TO": "ops@example.test",
        }
        with patch.dict(os.environ, env, clear=True), patch(
            "smtplib.SMTP_SSL"
        ) as mock_smtp:
            server = mock_smtp.return_value.__enter__.return_value
            self.assertTrue(Notifier().send_admin_alert(report))

        raw_message = server.sendmail.call_args.args[2]
        parsed = email.message_from_string(raw_message)
        html_body = next(
            part.get_payload(decode=True).decode("utf-8")
            for part in parsed.walk()
            if part.get_content_type() == "text/html"
        )
        self.assertIn("CAAC 核心栏目结构技术预警", html_body)
        self.assertIn("+08:00", html_body)
        self.assertIn("#FFFBE6", html_body)
        self.assertIn("[warning] tree_key_empty | 15 标准规范 | 标准规范计数为 0 | infoNum=0", html_body)

    def test_sends_technical_details_only_to_alert_recipients(self):
        env = {
            "EMAIL_USER": "sender@example.test",
            "EMAIL_PASS": "test-password",
            "EMAIL_TO": "subscriber@example.test",
            "ALERT_EMAIL_TO": "ops1@example.test, ops2@example.test, ",
        }
        with patch.dict(os.environ, env, clear=True), patch(
            "smtplib.SMTP_SSL"
        ) as mock_smtp:
            server = mock_smtp.return_value.__enter__.return_value
            notifier = Notifier()
            sent = notifier.send_admin_alert(self._sample_report())

        self.assertTrue(sent)
        self.assertEqual("subscriber@example.test", notifier.email_to)
        sender, recipients, raw_message = server.sendmail.call_args.args
        self.assertEqual("sender@example.test", sender)
        self.assertEqual(["ops1@example.test", "ops2@example.test"], recipients)

        parsed = email.message_from_string(raw_message)
        html_body = next(
            part.get_payload(decode=True).decode("utf-8")
            for part in parsed.walk()
            if part.get_content_type() == "text/html"
        )
        self.assertIn("2026-12-30T10:00:00+08:00", html_body)
        self.assertIn("13, 14, 15", html_body)
        self.assertIn("DOezZMFu10VTHYdG98M94", html_body)
        self.assertIn("True", html_body)
        self.assertIn("[error] empty_page | 13 民航规章 | 规章列表为空", html_body)
        self.assertIn("&lt;raw error=&#x27;1&#x27;&gt;", html_body)
        self.assertIn("[warning] tree_key_missing | 15 标准规范 | 目录节点缺失 | key=8 missing", html_body)

    def test_returns_false_without_raising_on_smtp_error_or_clean_report(self):
        env = {
            "EMAIL_USER": "sender@example.test",
            "EMAIL_PASS": "test-password",
            "ALERT_EMAIL_TO": "ops@example.test",
        }
        clean_report = {"errors": [], "warnings": [], "has_issues": False}
        with patch.dict(os.environ, env, clear=True), patch(
            "smtplib.SMTP_SSL", side_effect=RuntimeError("smtp down")
        ) as mock_smtp:
            notifier = Notifier()
            self.assertFalse(notifier.send_admin_alert(clean_report))
            mock_smtp.assert_not_called()
            self.assertFalse(notifier.send_admin_alert(self._sample_report()))
            mock_smtp.assert_called_once()


if __name__ == "__main__":
    unittest.main()
