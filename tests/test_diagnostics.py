"""Relatórios simulados: não acessam o Telegram nem o log da instalação real."""
import asyncio
import io
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telegram.error import Forbidden, RetryAfter
import diagnostics as diag


class RedactionTests(unittest.TestCase):
    def test_configured_credentials_and_url_encoded_values_are_removed(self):
        token = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdef"
        with patch.dict(os.environ, {"BOT_TOKEN": token, "YOUTUBE_API_KEY": "test-key-value"}):
            text = diag.redact(
                f"https://api.telegram.org/bot{token}/sendMessage "
                f"https://example.org/?key=test-key-value token={diag.quote(token, safe='')}")
        self.assertNotIn(token, text)
        self.assertNotIn(diag.quote(token, safe=""), text)
        self.assertNotIn("test-key-value", text)

    def test_headers_netscape_cookies_and_signed_urls_are_removed(self):
        samples = [
            "Authorization: Bearer header-secret",
            "{'Cookie': 'SID=cookie-secret'}",
            '{"access_token": "json-secret"}',
            '{"api_key": "apikey-secret"}',
            ".youtube.com\tTRUE\t/\tTRUE\t0\tSID\tnetscape-secret",
            repr(".youtube.com\tTRUE\t/\tTRUE\t0\tSID\tescaped-secret"),
            "https://example.org/a?signature=signed-secret&key=query-secret",
            "https://user:password-secret@example.org/a",
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertNotIn("-secret", diag.redact(sample))

    def test_error_context_excludes_message_and_callback_contents(self):
        update = NS(update_id=9, effective_user=NS(id=1), effective_chat=NS(id=-10),
                    effective_message=NS(text="private content"), callback_query=NS(data="private token"))
        context = diag.update_context(update)
        self.assertIn("chat=-10", context)
        self.assertNotIn("private", context)


class DiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.console = io.StringIO()
        self.service = diag.Diagnostics(self.directory.name, owner=1, revision="abc123")
        self.service.install(capture=False, console=self.console)
        self.bot = NS(send_document=AsyncMock())
        self.log = logging.getLogger("bot.test")

    async def asyncTearDown(self):
        await self.service.stop()
        self.service.close()
        self.directory.cleanup()

    def command(self, uid=1, chat_id=1, args=()):
        msg = NS(reply_text=AsyncMock())
        update = NS(effective_user=NS(id=uid), effective_chat=NS(id=chat_id),
                    effective_message=msg)
        context = NS(bot=self.bot, args=list(args),
                     application=NS(bot_data={"_diagnostics": self.service}))
        return update, context

    async def test_exception_traceback_is_saved_and_redacted_in_file_and_report(self):
        with patch.dict(os.environ, {"BOT_TOKEN": "test-sensitive-token"}):
            try:
                raise RuntimeError("failure test-sensitive-token")
            except RuntimeError:
                self.log.exception("Download failed")
            await self.service.send_report(self.bot)
        local = Path(self.directory.name, "bot.log").read_text()
        sent = self.bot.send_document.call_args.kwargs
        content = sent["document"].getvalue().decode()
        for text in (local, content, self.console.getvalue()):
            self.assertIn("Traceback", text)
            self.assertIn("RuntimeError", text)
            self.assertNotIn("test-sensitive-token", text)
        self.assertIn("abc123", content)
        self.assertEqual(sent["chat_id"], 1)
        self.assertTrue(sent["filename"].endswith(".txt"))
        self.assertEqual(self.service.pending_count, 1)

    async def test_console_capture_joins_partial_writes_before_redaction(self):
        capture = diag.ConsoleCapture("console.test", logging.INFO, io.StringIO())
        with patch.dict(os.environ, {"BOT_TOKEN": "split-sensitive-token"}):
            capture.write("value=split-sensitive")
            capture.write("-token\n")
            capture.flush()
        self.assertNotIn("split-sensitive", Path(self.directory.name, "bot.log").read_text())
        self.assertIn("REMOVIDO", self.console.getvalue())

    async def test_rotation_limits_number_of_log_files(self):
        handler = next(h for h in self.service.handlers if isinstance(h, diag.SafeRotatingFileHandler))
        handler.maxBytes = 350
        for index in range(40):
            self.log.info("entry %s %s", index, "x" * 70)
        files = list(Path(self.directory.name).glob("bot.log*"))
        self.assertEqual(len(files), 3)
        self.assertIn("entry 39", self.service.report().decode())

    async def test_logs_can_be_read_after_service_restart(self):
        self.log.info("before restart")
        another = diag.Diagnostics(self.directory.name, owner=1)
        self.assertIn("before restart", another.report().decode())

    async def test_manual_command_only_sends_to_owner_private_chat(self):
        self.log.info("recent operation")
        update, context = self.command(chat_id=-999, args=("500",))
        await diag.cmd_logs(update, context)
        self.assertEqual(self.bot.send_document.call_args.kwargs["chat_id"], 1)
        update.effective_message.reply_text.assert_awaited_once()
        self.assertIn("privado", update.effective_message.reply_text.call_args.args[0])

    async def test_other_user_cannot_request_logs(self):
        update, context = self.command(uid=2)
        await diag.cmd_logs(update, context)
        self.bot.send_document.assert_not_awaited()

    async def test_invalid_line_count_and_repeated_requests_are_rejected(self):
        for arg in ("-1", "2001", "../../.env"):
            update, context = self.command(args=(arg,))
            await diag.cmd_logs(update, context)
        self.bot.send_document.assert_not_awaited()
        update, context = self.command()
        await diag.cmd_logs(update, context)
        await diag.cmd_logs(update, context)
        self.bot.send_document.assert_awaited_once()

    async def test_private_delivery_failure_does_not_expose_report_in_group(self):
        self.bot.send_document.side_effect = Forbidden("bot blocked")
        update, context = self.command(chat_id=-10)
        await diag.cmd_logs(update, context)
        self.assertEqual(self.bot.send_document.await_count, 1)
        self.assertIn("/start", update.effective_message.reply_text.call_args.args[0])
        self.assertEqual(self.service.pending_count, 0)

    async def test_reporter_groups_errors_and_waits_between_reports(self):
        clock, waits, sent = [100.0], [], []
        done = asyncio.Event()
        real_sleep = asyncio.sleep
        async def sleep(delay):
            waits.append(delay)
            clock[0] += delay
            await real_sleep(0)
        async def send(**kwargs):
            sent.append(kwargs)
            if len(sent) == 1:
                self.log.error("another error during delivery")
            else:
                done.set()
        self.bot.send_document.side_effect = send
        self.log.error("first error")
        self.log.error("second error")
        with patch.object(diag, "time", NS(monotonic=lambda: clock[0])), \
                patch.object(diag.asyncio, "sleep", side_effect=sleep):
            self.service.start(self.bot)
            await asyncio.wait_for(done.wait(), 10)
            await self.service.stop()
        self.assertEqual(len(sent), 2)
        self.assertIn("⚠️ erro", sent[0]["caption"])
        self.assertIn("outro erro (2)", sent[0]["caption"])
        self.assertIn("first error", sent[0]["document"].getvalue().decode())
        self.assertIn("second error", sent[0]["document"].getvalue().decode())
        self.assertIn("⚠️ erro", sent[1]["caption"])
        self.assertGreaterEqual(waits[1], self.service.interval)

    async def test_failed_alert_is_retried_without_generating_an_error_loop(self):
        clock, waits, sent = [100.0], [], []
        done = asyncio.Event()
        real_sleep = asyncio.sleep
        async def sleep(delay):
            waits.append(delay)
            clock[0] += delay
            await real_sleep(0)
        async def send(**kwargs):
            sent.append(kwargs)
            if len(sent) == 1:
                raise RetryAfter(420)
            done.set()
        self.bot.send_document.side_effect = send
        self.log.error("original failure")
        with patch.object(diag, "time", NS(monotonic=lambda: clock[0])), \
                patch.object(diag.asyncio, "sleep", side_effect=sleep):
            self.service.start(self.bot)
            await asyncio.wait_for(done.wait(), 10)
            await self.service.stop()
        self.assertEqual(len(sent), 2)
        self.assertGreaterEqual(waits[1], 420)
        self.assertIn("⚠️ erro", sent[1]["caption"])
        self.assertEqual(self.service.pending_count, 0)

    async def test_disk_write_failure_does_not_recurse_into_captured_stderr(self):
        self.log.info("older log entry already on disk")
        handler = next(h for h in self.service.handlers if isinstance(h, diag.SafeRotatingFileHandler))
        capture = diag.ConsoleCapture("console.test", logging.WARNING, io.StringIO())
        with patch.object(handler, "shouldRollover", side_effect=OSError("disk full")), \
                patch.object(sys, "stderr", capture):
            self.log.error("failure while disk is full")
        self.assertEqual(self.service.pending_count, 2)
        self.assertIn("failure while disk is full", "\n".join(self.service.recent))
        await self.service.send_report(self.bot)
        self.assertIn("failure while disk is full",
                      self.bot.send_document.call_args.kwargs["document"].getvalue().decode())

    async def test_background_thread_errors_reach_reporter(self):
        await asyncio.to_thread(self.log.error, "worker thread failure")
        self.assertEqual(self.service.pending_count, 1)

    async def test_missing_owner_or_disabled_alerts_never_send_automatically(self):
        for owner, enabled in ((0, True), (-10, True), (1, False)):
            service = diag.Diagnostics(self.directory.name, owner=owner, alerts=enabled)
            service.record_error("error")
            service.start(self.bot)
            self.assertIsNone(service.task)
            self.assertEqual(service.pending_count, 0)
        self.bot.send_document.assert_not_awaited()

    async def test_missing_log_directory_permissions_keep_memory_logging_available(self):
        service = diag.Diagnostics(Path(self.directory.name) / "denied", owner=1)
        with patch.object(Path, "mkdir", side_effect=PermissionError("read only")):
            service.install(capture=False, console=io.StringIO())
        try:
            self.log.error("memory fallback")
            self.assertIn("memory fallback", service.report().decode())
            self.assertEqual(service.pending_count, 2)
        finally:
            service.close()

    async def test_capture_restores_streams_after_close(self):
        previous = (sys.stdout, sys.stderr)
        service = diag.Diagnostics(Path(self.directory.name) / "capture", owner=1)
        service.install(capture=True, console=io.StringIO())
        try:
            print("startup captured")
            sys.stderr.write("library warning\n")
            self.assertIn("startup captured", service.report().decode())
            self.assertIn("library warning", service.report().decode())
        finally:
            service.close()
        self.assertEqual((sys.stdout, sys.stderr), previous)

    async def test_closed_terminal_does_not_prevent_file_logging(self):
        self.console.close()
        capture = diag.ConsoleCapture("console.test", logging.WARNING, io.StringIO())
        with patch.object(sys, "stderr", capture):
            self.log.error("terminal disconnected")
        self.assertIn("terminal disconnected", self.service.report().decode())
        self.assertEqual(self.service.pending_count, 1)

    async def test_large_reports_are_bounded(self):
        errors = ("x" * 16000,) * 20
        with patch.object(diag, "MAX_REPORT", 16000):
            report = self.service.report(errors=errors, count=20)
        self.assertLessEqual(len(report), 16000)
        self.assertIn("MonkeyDhBot", report.decode())

    async def test_shutdown_cancels_pending_notification(self):
        self.service.start(self.bot)
        task = self.service.task
        await self.service.stop()
        self.assertTrue(task.cancelled())
        self.assertIsNone(self.service.task)
