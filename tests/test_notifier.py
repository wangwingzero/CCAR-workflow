import email
import os
import unittest
from datetime import timedelta
from email.utils import parsedate_to_datetime
from unittest.mock import patch

from src.crawler import Document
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


if __name__ == "__main__":
    unittest.main()
