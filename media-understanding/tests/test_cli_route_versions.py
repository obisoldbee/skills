import importlib.util
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location("route_versions", Path(__file__).resolve().parents[1] / "scripts/check_routes.py")
routes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(routes)


class CliVersionTests(unittest.TestCase):
    def test_host_mmx_entry_is_the_one_reported_for_both_routes(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            slot = home / ".codex/secrets/minimax.env"
            slot.parent.mkdir(parents=True)
            slot.write_text("MINIMAX_API_KEY=fixture-only\n")
            slot.chmod(0o600)
            default = home / ".agents/skills/mmx-cli/SKILL.md"
            alternate = home / "other-host/skills/mmx-cli/SKILL.md"
            absent = home / "absent/mmx-cli/SKILL.md"
            for entry in (default, alternate):
                entry.parent.mkdir(parents=True)
                entry.write_text("---\nname: mmx-cli\n---\n")
            for route in ("minimax-mmx-image", "minimax-mmx-asr"):
                for selected, expected in ((None, default), (alternate, alternate), (absent, absent)):
                    argv = ["checker", "--home", str(home), "--route", route]
                    if selected is not None:
                        argv += ["--mmx-skill", str(selected)]
                    with self.subTest(route=route, selected=selected), mock.patch.object(sys, "argv", argv), \
                            mock.patch.object(routes.shutil, "which", return_value="/fixture/mmx"), \
                            mock.patch.object(routes.subprocess, "run", return_value=subprocess.CompletedProcess(
                                [], 0, stdout="mmx 1.0.28")) as run, redirect_stdout(io.StringIO()) as stdout:
                        routes.main()
                        report = json.loads(stdout.getvalue())
                        self.assertFalse(report["provider_calls"])
                        checked = report["routes"][0]
                        self.assertEqual(checked["executor"]["skill_path"], str(expected))
                        self.assertEqual(checked["executor"]["resolved"], "/fixture/mmx")
                        self.assertEqual(checked["readiness"], "configured_not_called" if expected.is_file() else "missing_executor")
                        for call in run.call_args_list:
                            self.assertEqual(call.args[0], ["/fixture/mmx", "--version"])

    def test_asr_requires_a_compatible_cli_without_provider_requests(self):
        executor = {"kind": "cli", "command": "mmx", "minimum_version": "1.0.26"}
        for output, supported in (("mmx 1.0.25", False), ("mmx 1.0.26", True),
                                  ("mmx 1.0.28", True), ("mmx 1.0.26-rc.1", False),
                                  ("mmx 1.0.28-canary", False), ("unknown", False)):
            with self.subTest(output=output), mock.patch.object(routes.shutil, "which", return_value="/fixture/mmx"), mock.patch.object(routes.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=output)) as run:
                result = routes.inspect_executor(executor, Path("/fixture"))
            self.assertEqual(result["present"], supported)
            self.assertEqual(result["version_supported"], supported)
            run.assert_called_once_with(["/fixture/mmx", "--version"], text=True, capture_output=True, timeout=5, check=False)

    def test_version_probe_failure_is_not_an_available_executor(self):
        with mock.patch.object(routes.shutil, "which", return_value="/fixture/mmx"), mock.patch.object(routes.subprocess, "run", side_effect=subprocess.TimeoutExpired("mmx", 5)):
            result = routes.inspect_executor({"kind": "cli", "command": "mmx", "minimum_version": "1.0.26"}, Path("/fixture"))
        self.assertFalse(result["present"])
        self.assertFalse(result["version_supported"])


if __name__ == "__main__":
    unittest.main()
