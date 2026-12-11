"""Regression tests for archive collection, day boundaries, and report validation."""

import base64
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from daily import SHANGHAI, day_window
from wecom_daily import (decrypt_key, generate_report, install_service, locked_state,
                         parse_model_output, publish_report, sync_archive)
from wecom_zone import ZoneError


def message(msg_id, at, *, group="archive-target", msgtype=1, sender=1):
    return {
        "msgid": msg_id,
        "chatid": group,
        "send_time": at,
        "msgtype": msgtype,
        "sender": {"type": sender},
        "service_encrypt_info": {"public_key_ver": 1, "encrypted_secret_key": "fixture"},
    }


def page(cursor, records, *, more=0):
    return {"msg_list": records, "has_more": more, "next_cursor": cursor}


class WeComDailyTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        scratch = stack.enter_context(tempfile.TemporaryDirectory())
        self.config = {
            "corp_id": "enterprise",
            "archive_group_id": "archive-target",
            "bot_id": "test-bot",
            "bot_group_id": "bot-target",
            "model_id": "configured-model",
            "public_key_version": 1,
            "private_key": "fixture.pem",
        }
        self.db = stack.enter_context(locked_state(Path(scratch) / "digest.json", self.config))
        self.today = datetime.now(SHANGHAI).date()
        self.start, self.end = day_window(self.today)
        self.client = Mock()

    def test_report_filters_and_deduplicates_before_model(self):
        self.client.call.side_effect = [
            page("p1", [message("previous", self.start - 1), message("first", self.start)], more=1),
            page("p2", [
                message("first", self.start),
                message("wrong-room", self.start, group="bot-target"),
                message("picture", self.start, msgtype=2),
                message("bot", self.start, sender=3),
                message("last", self.end - 1),
                message("tomorrow", self.end),
            ]),
            {"jobid": "task"},
            {"status": 1, "response_data": json.dumps(
                {"进展": ["页面已完成测试"], "已确认": [], "待跟进": []}, ensure_ascii=False)},
        ]
        with patch("wecom_daily.decrypt_key", return_value="test-session-key"):
            result = generate_report(self.db, self.client, self.config, self.today)
        self.assertIn("页面已完成测试", result)
        self.assertIn("2 条普通文本", result)
        self.assertNotIn("test-session-key", result)
        submit = self.client.call.call_args_list[2]
        self.assertEqual(submit.args[0], "create_ww_model_task")
        self.assertEqual([record["msgid"] for record in submit.args[1]["msg_list"]], ["first", "last"])
        self.assertEqual(submit.args[1]["model_id"], "configured-model")

    def test_cursor_only_moves_after_writing_valid_page(self):
        invalid = message("missing-key", self.start)
        invalid["service_encrypt_info"] = {}
        self.client.call.side_effect = [
            page("p1", [message("first", self.start)], more=1),
            page("p2", [invalid]),
        ]
        with self.assertRaises(ZoneError):
            sync_archive(self.db, self.client, "archive-target")
        self.client.call.reset_mock(side_effect=True)
        self.client.call.return_value = page("p2", [message("last", self.end - 1)])
        sync_archive(self.db, self.client, "archive-target")
        self.client.call.assert_called_once_with("sync_msg", {"limit": 200, "mode": 0, "cursor": "p1"})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM archive_messages").fetchone()[0], 2)

    def test_rejects_raw_output_and_common_sensitive_content(self):
        for report in ("unclear result", '{"进展":[]}', '{"进展":["联系 13812345678"],"已确认":[],"待跟进":[]}'):
            with self.subTest(report=report), self.assertRaises(ValueError):
                parse_model_output(report)

    def test_test_send_does_not_mark_regular_digest_sent(self):
        when = self.today - timedelta(days=1)
        with (patch("wecom_daily.new_client"), patch("wecom_daily.generate_report", return_value="日报内容"),
              patch("wecom_daily.publish_lkai") as sender, redirect_stdout(io.StringIO())):
            self.assertTrue(publish_report(self.db, self.config, when, test=True))
            self.assertTrue(publish_report(self.db, self.config, when))
            self.assertTrue(publish_report(self.db, self.config, when))
        self.assertEqual(sender.call_count, 2)
        self.assertIn("日报推送测试", sender.call_args_list[0].args[1])
        self.assertEqual(sender.call_args_list[1].args[1], "日报内容")

    def test_launch_agent_uses_same_python_and_keeps_secrets_out_of_arguments(self):
        with tempfile.TemporaryDirectory() as scratch:
            home = Path(scratch)
            config = home / "digest.json"
            with (patch("wecom_daily.Path.home", return_value=home),
                  patch("wecom_daily.sys.platform", "darwin"),
                  patch("wecom_daily.find_spec", return_value=True),
                  patch("wecom_daily.subprocess.run", side_effect=[Mock(returncode=1), Mock(returncode=0)]) as ctl,
                  redirect_stdout(io.StringIO())):
                install_service(config)
            plist, = (home / "Library" / "LaunchAgents").glob("*.plist")
            commands = plistlib.loads(plist.read_bytes())["ProgramArguments"]
            self.assertEqual(commands[0], sys.executable)
            self.assertEqual(commands[3:], ["--config", str(config), "serve"])
            self.assertEqual(plist.stat().st_mode & 0o777, 0o600)
            self.assertEqual(ctl.call_args.args[0][1], "bootstrap")

    @unittest.skipUnless(shutil.which("openssl"), "requires openssl")
    def test_decrypts_a_synthetic_message_key(self):
        with tempfile.TemporaryDirectory() as scratch:
            private_key = str(Path(scratch) / "fixture.pem")
            public_key = str(Path(scratch) / "fixture.pub")
            subprocess.run(["openssl", "genrsa", "-out", private_key, "2048"], check=True,
                           capture_output=True)
            subprocess.run(["openssl", "rsa", "-in", private_key, "-pubout", "-out", public_key],
                           check=True, capture_output=True)
            ciphertext = subprocess.run(
                ["openssl", "pkeyutl", "-encrypt", "-pubin", "-inkey", public_key,
                 "-pkeyopt", "rsa_padding_mode:pkcs1"],
                input=b"synthetic-key", check=True, capture_output=True).stdout
            self.assertEqual(decrypt_key(base64.b64encode(ciphertext), private_key), "synthetic-key")


if __name__ == "__main__":
    unittest.main()
