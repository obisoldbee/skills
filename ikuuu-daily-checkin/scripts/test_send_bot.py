"""Check the actual sender boundary with a fake bot; never send a real message."""
import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import patch


class NoticeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config_dir = Path(directory.name)
        self.cli = self.config_dir / "fake-cli"
        self.cli.touch()
        self.config = self.config_dir / "skill-automations" / "lark-bot.json"
        self.config.parent.mkdir()
        self.config.write_text(json.dumps({"cli": str(self.cli), "profile": "fixture"}))
        self.identity = subprocess.CompletedProcess([], 0, '{"identity":"bot","available":true}')
        self.sent = subprocess.CompletedProcess([], 0, '{"ok":true,"data":{"message_id":"sample"}}\n')
        self.args = ["send-bot.py", "--chat-id", "oc_fixture", "--text", "Ikuuu 签到异常。",
                     "--idempotency-key", "fixture-notice"]

    def invoke(self, args, cli_results):
        output = io.StringIO()
        with patch("sys.argv", args), patch("subprocess.run", side_effect=cli_results) as run:
            with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as exit_code:
                runpy.run_path(str(Path(__file__).with_name("send-bot.py")), run_name="__main__")
        return exit_code.exception.code, output.getvalue(), run

    def test_only_approved_one_sentence_text_reaches_bot(self):
        for text in ("Ikuuu 签到异常。", "Ikuuu 流量不足。"):
            with self.subTest(text=text):
                args = self.args + ["--config", str(self.config)]
                args[args.index("--text") + 1] = text
                code, output, run = self.invoke(args, [self.identity, self.sent])
                self.assertEqual((code, output), (0, self.sent.stdout))
                self.assertEqual(run.call_count, 2)
                command = run.call_args.args[0]
                self.assertEqual(command[command.index("--text") + 1], text)
                self.assertIn("bot", command)

    def test_ordinary_notice_reads_the_same_external_config_as_maintenance(self):
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.config_dir)}):
            code, _, run = self.invoke(self.args, [self.identity, self.sent])
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.args[0][:3], [str(self.cli), "--profile", "fixture"])

    def test_identity_timeout_does_not_send(self):
        args = self.args + ["--config", str(self.config)]
        code, output, run = self.invoke(args, [subprocess.TimeoutExpired("whoami", 30)])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output)["status"], "failed")
        run.assert_called_once()
        self.assertIn("whoami", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["timeout"], 30)

    def test_delivery_timeout_is_unknown_and_attempted_once(self):
        args = self.args + ["--config", str(self.config)]
        timeout = subprocess.TimeoutExpired("send", 45, output=b'{"ok":')
        code, output, run = self.invoke(args, [self.identity, timeout])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output)["status"], "unknown")
        self.assertEqual(run.call_count, 2)
        self.assertIn("+messages-send", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["timeout"], 45)

    def test_diagnostic_paragraph_rejected_before_any_bot_call(self):
        args = self.args + ["--config", str(self.config)]
        args[args.index("--text") + 1] = "Ikuuu 签到异常；剩余流量未确认；空间 60；原因详情"
        with contextlib.redirect_stderr(io.StringIO()):
            code, _, run = self.invoke(args, [])
        self.assertEqual(code, 2)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
