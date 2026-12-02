"""Offline CLI regressions for reusing course slices without losing prior results."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock


PROVIDERS = Path(__file__).resolve().parents[1] / "scripts" / "providers"


def adapter(kind):
    name = f"minimax_m3_course_{kind}"
    spec = importlib.util.spec_from_file_location(name, PROVIDERS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Course:
    def __init__(self, kind, root, stack, explicit_endpoint):
        stack.enter_context(mock.patch.dict(os.environ, {"HOME": str(root), "USERPROFILE": str(root)}, clear=True))
        self.module = adapter(kind)
        self.source = root / "course.mp4"
        self.source.write_bytes(b"synthetic source")
        self.output = root / "output"
        self.segment_dir = self.output / ("av_segments" if kind == "audio" else "video_segments")
        self.notes = self.output / f"{kind}_notes.md"
        self.manifest = self.output / "manifest.json"
        self.env_file = root / "fixture.env"
        self.env_file.write_text("MINIMAX_API_KEY=offline-fixture\n", encoding="utf-8")
        self.argv = [
            kind, "--input", str(self.source), "--output-dir", str(self.output),
            "--env-file", str(self.env_file),
            "--segment-seconds", "2", "--overlap-seconds", "0",
        ]
        if explicit_endpoint:
            self.argv += ["--endpoint", "https://fixture.invalid/v1/messages"]
        self.encoded = []
        self.encoding_suffix = b""
        self.interrupt_after = None

        parse_env = self.module.read_env

        def fixture_env(path):
            if path != self.env_file:
                raise AssertionError(f"unexpected configuration path {path}")
            return parse_env(path)

        probe = {"format": {"duration": "3"}, "streams": [
            {"codec_type": "video", "width": 640, "height": 320}, {"codec_type": "audio"},
        ]}
        stack.enter_context(mock.patch.object(self.module, "read_env", side_effect=fixture_env))
        stack.enter_context(mock.patch.object(self.module, "ffprobe", return_value=probe))
        stack.enter_context(mock.patch.object(self.module, "ensure_tool"))
        stack.enter_context(mock.patch.object(self.module, "run", side_effect=self.encode))
        stack.enter_context(mock.patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("network forbidden")))
        self.post = stack.enter_context(mock.patch.object(self.module, "call_m3", side_effect=self.reply))

    def encode(self, cmd):
        if cmd[0] != "ffmpeg":
            raise AssertionError(f"unexpected binary {cmd[0]}")
        output = Path(cmd[-1])
        self.encoded.append(output)
        output.write_bytes(self.source.read_bytes() + output.name.encode() + self.encoding_suffix)
        if self.interrupt_after == len(self.encoded):
            raise KeyboardInterrupt("interrupted after a partial encode")

    @staticmethod
    def reply(*args):
        return {
            "ok": True, "status_code": 200,
            "body": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "fixture notes"}]},
        }

    def run(self, *args):
        with mock.patch.object(sys, "argv", self.argv + list(args)):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.module.main()

    def snapshot(self):
        files = [self.manifest, self.notes, *self.segment_dir.glob("*.mp4"),
                 *(self.output / "responses").rglob("*.json")]
        return {path: path.read_bytes() for path in files if path.is_file()}

    def list_slices(self):
        manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
        return [Path(segment["file"]) for segment in manifest["segments"]]

    def legacy_manifest(self):
        manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
        manifest.pop("preparation", None)
        for segment in manifest["segments"]:
            segment.pop("sha256", None)
        self.manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")


class MiniMaxPreparationTests(unittest.TestCase):
    @contextlib.contextmanager
    def course(self, kind, *, explicit_endpoint=True):
        with tempfile.TemporaryDirectory() as temp, contextlib.ExitStack() as stack:
            yield Course(kind, Path(temp).resolve(), stack, explicit_endpoint)

    def test_preprocess_uses_only_explicit_endpoint_or_base_without_reading_config(self):
        exact = "https://exact.invalid/custom"
        base = "https://cli.invalid/anthropic"
        for kind in ("audio", "video"):
            for options, endpoint in [
                ([], None), (["--endpoint", exact], exact),
                (["--base-url", base], base + "/v1/messages"),
                (["--endpoint", exact, "--base-url", base], exact),
            ]:
                with self.subTest(kind=kind, options=options), self.course(kind, explicit_endpoint=False) as course:
                    os.environ["MINIMAX_BASE_URL"] = "https://ignored.invalid"
                    with mock.patch.object(course.module, "read_env",
                                           side_effect=AssertionError("prepare-only read provider config")) as read:
                        course.run(*options)
                        read.assert_not_called()
                    prepared = json.loads(course.manifest.read_text(encoding="utf-8"))
                    self.assertEqual(prepared["endpoint"], endpoint)
                    self.assertFalse(prepared["api_called"])
                    course.post.assert_not_called()

    def test_first_analyze_resolves_endpoint_in_existing_priority_order(self):
        file_base = "https://file.invalid"
        env_base = "https://env.invalid"
        cli_base = "https://cli.invalid"
        exact = "https://exact.invalid/custom"
        suffix = "/anthropic/v1/messages"
        for kind in ("audio", "video"):
            for file_url, process_url, options, expected in [
                (None, None, [], None),
                (file_base, None, [], file_base + suffix),
                (file_base, env_base, [], env_base + suffix),
                (file_base, env_base, ["--base-url", cli_base], cli_base + suffix),
                (file_base, env_base, ["--base-url", cli_base, "--endpoint", exact], exact),
            ]:
                with self.subTest(kind=kind, expected=expected), self.course(kind, explicit_endpoint=False) as course:
                    course.run()
                    if file_url:
                        with course.env_file.open("a", encoding="utf-8") as env:
                            env.write(f"MINIMAX_BASE_URL={file_url}\n")
                    if process_url:
                        os.environ["MINIMAX_BASE_URL"] = process_url
                    course.run("--analyze", *options)
                    bound = expected or course.module.DEFAULT_ENDPOINT
                    self.assertEqual([call.args[1] for call in course.post.call_args_list], [bound, bound])
                    manifest = json.loads(course.manifest.read_text(encoding="utf-8"))
                    self.assertEqual(manifest["endpoint"], bound)

    def test_binding_survives_interruption_before_first_submission(self):
        for kind in ("audio", "video"):
            with self.subTest(kind=kind), self.course(kind, explicit_endpoint=False) as course:
                course.run()
                os.environ["MINIMAX_BASE_URL"] = "https://original.invalid"
                original = "https://original.invalid/anthropic/v1/messages"
                write_json = course.module.atomic_write_json

                def interrupt_before_marker(path, payload):
                    if payload.get("state") == "acceptance_unknown":
                        raise KeyboardInterrupt("before the first submission marker")
                    write_json(path, payload)

                with mock.patch.object(course.module, "atomic_write_json", side_effect=interrupt_before_marker):
                    with self.assertRaises(KeyboardInterrupt):
                        course.run("--analyze")
                course.post.assert_not_called()
                self.assertEqual(json.loads(course.manifest.read_text(encoding="utf-8"))["endpoint"], original)
                before = course.snapshot()
                os.environ["MINIMAX_BASE_URL"] = "https://changed.invalid"
                with self.assertRaises(SystemExit):
                    course.run("--analyze", "--resume")
                self.assertEqual(course.snapshot(), before)
                course.post.assert_not_called()
                course.run("--analyze", "--resume", "--endpoint", original)
                self.assertEqual([call.args[1] for call in course.post.call_args_list], [original, original])

    def test_saved_and_legacy_endpoint_conflicts_preserve_original_output(self):
        original = "https://original.invalid/custom"
        drifted = "https://changed.invalid/custom"
        for kind in ("audio", "video"):
            for legacy in (False, True):
                with self.subTest(kind=kind, legacy=legacy), self.course(kind, explicit_endpoint=False) as course:
                    course.run("--endpoint", original)
                    if legacy:
                        course.legacy_manifest()
                    prepared = course.snapshot()
                    os.environ["MINIMAX_BASE_URL"] = "https://changed.invalid"
                    with self.assertRaises(SystemExit):
                        course.run("--analyze")
                    self.assertEqual(course.snapshot(), prepared)
                    course.post.assert_not_called()
                    course.run("--analyze", "--endpoint", original)
                    analyzed = course.snapshot()
                    with self.assertRaises(SystemExit):
                        course.run("--analyze", "--resume", "--endpoint", drifted)
                    self.assertEqual(course.snapshot(), analyzed)
                    course.run("--analyze", "--resume", "--endpoint", original)
                    self.assertEqual([call.args[1] for call in course.post.call_args_list], [original, original])

    def test_first_analysis_can_explicitly_change_a_prepared_endpoint(self):
        original = "https://prepared.invalid/custom"
        cli_base = "https://selected.invalid/anthropic"
        exact = "https://selected.invalid/custom"
        for kind in ("audio", "video"):
            for flag, value, selected in [
                ("--base-url", cli_base, cli_base + "/v1/messages"), ("--endpoint", exact, exact),
            ]:
                with self.subTest(kind=kind, flag=flag), self.course(kind, explicit_endpoint=False) as course:
                    course.run("--endpoint", original)
                    course.post.assert_not_called()
                    course.run("--analyze", flag, value)
                    self.assertEqual([call.args[1] for call in course.post.call_args_list], [selected, selected])
                    self.assertEqual(json.loads(course.manifest.read_text(encoding="utf-8"))["endpoint"], selected)
                    charged = course.snapshot()
                    with self.assertRaises(SystemExit):
                        course.run("--analyze", "--resume", "--endpoint", original)
                    self.assertEqual(course.snapshot(), charged)
                    self.assertEqual(course.post.call_count, 2)

    def test_legacy_interrupted_analysis_uses_submitted_fingerprint_over_prepare_endpoint(self):
        requested = "https://submitted.invalid/custom"
        stale = "https://prepare-only.invalid/custom"
        for kind in ("audio", "video"):
            with self.subTest(kind=kind), self.course(kind, explicit_endpoint=False) as course:
                course.post.side_effect = KeyboardInterrupt("interrupted during first POST")
                with self.assertRaises(KeyboardInterrupt):
                    course.run("--analyze", "--endpoint", requested)
                course.legacy_manifest()
                manifest = json.loads(course.manifest.read_text(encoding="utf-8"))
                manifest["endpoint"] = stale
                course.manifest.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
                marker = course.output / "responses" / "segment_000" / "operation.json"
                pre_submit = marker.read_bytes()
                before = course.snapshot()
                with self.assertRaises(SystemExit):
                    course.run("--analyze", "--resume", "--endpoint", stale)
                self.assertEqual(course.snapshot(), before)
                with self.assertRaises(SystemExit):  # The first POST still has unknown acceptance.
                    course.run("--analyze", "--resume", "--endpoint", requested)
                manifest = json.loads(course.manifest.read_text(encoding="utf-8"))
                self.assertEqual(manifest["endpoint"], requested)
                self.assertEqual([part["request_state"] for part in manifest["segments"]],
                                 ["acceptance_unknown", "not_sent"])
                self.assertEqual(marker.read_bytes(), pre_submit)
                self.assertEqual(course.post.call_count, 1)

    def test_prepare_analyze_resume_reuses_same_slices_and_paid_results(self):
        for kind in ("audio", "video"):
            with self.subTest(kind=kind), self.course(kind) as course:
                course.run()
                first = course.snapshot()
                slices = course.list_slices()
                self.assertEqual(len(slices), 2)
                self.assertTrue(all(path.is_file() for path in slices))
                course.run()
                self.assertEqual(course.snapshot(), first)
                course.post.assert_not_called()

                course.run("--analyze")
                self.assertEqual(course.post.call_count, 2)
                self.assertIn("fixture notes", course.notes.read_text(encoding="utf-8"))
                analyzed = course.snapshot()
                course.run()
                self.assertEqual(course.snapshot(), analyzed)
                course.run("--analyze", "--resume")
                self.assertEqual(len(course.encoded), 2)
                self.assertEqual(course.post.call_count, 2)
                for path in analyzed:
                    if path != course.manifest:
                        self.assertEqual(path.read_bytes(), analyzed[path])

    def test_prepare_only_preserves_failed_analysis(self):
        for kind in ("audio", "video"):
            with self.subTest(kind=kind), self.course(kind) as course:
                course.post.side_effect = lambda *args: {"ok": False, "status_code": 503, "body": {}}
                with self.assertRaises(SystemExit):
                    course.run("--analyze")
                failed = course.snapshot()
                self.assertIn(course.notes, failed)
                self.assertIn(course.manifest, failed)
                course.run()
                self.assertEqual(course.snapshot(), failed)
                self.assertEqual(course.post.call_count, 1)
                self.assertEqual(len(course.encoded), 2)

    def test_changed_source_or_parameters_preserve_original_evidence(self):
        for kind in ("audio", "video"):
            with self.subTest(kind=kind), self.course(kind) as course:
                course.run("--analyze")
                analyzed = course.snapshot()
                for flags in (("--preset", "slow"), ("--segment-seconds", "1"), ("--prompt", "different")):
                    with self.subTest(flags=flags), self.assertRaises(SystemExit):
                        course.run("--analyze", "--resume", *flags)
                    self.assertEqual(course.snapshot(), analyzed)
                source_bytes = course.source.read_bytes()
                course.source.write_bytes(b"x" * len(source_bytes))
                with self.assertRaises(SystemExit):
                    course.run("--analyze", "--resume")
                self.assertEqual(course.snapshot(), analyzed)
                self.assertEqual(course.post.call_count, 2)

    def test_missing_slice_is_restored_only_after_matching_original_bytes(self):
        for kind in ("audio", "video"):
            with self.subTest(kind=kind), self.course(kind) as course:
                course.run("--analyze")
                slices = course.list_slices()
                intact, missing = slices
                previous = course.snapshot()
                intact_time = intact.stat().st_mtime_ns
                missing.unlink()
                before_repair = len(course.encoded)
                course.encoding_suffix = b"non-reproducible encoder output"
                with self.assertRaises(SystemExit):
                    course.run("--analyze", "--resume")
                self.assertFalse(missing.exists())
                self.assertEqual(course.snapshot(), {path: data for path, data in previous.items() if path != missing})
                course.encoding_suffix = b""
                course.run("--analyze", "--resume")
                self.assertEqual(missing.read_bytes(), previous[missing])
                self.assertEqual(intact.stat().st_mtime_ns, intact_time)
                self.assertTrue(course.encoded[before_repair:])
                self.assertTrue(set(slices).isdisjoint(course.encoded[before_repair:]))
                self.assertEqual(course.post.call_count, 2)

    def test_corrupt_existing_slice_is_preserved_for_inspection(self):
        for kind in ("audio", "video"):
            with self.subTest(kind=kind), self.course(kind) as course:
                course.run("--analyze")
                slice_path = course.list_slices()[0]
                slice_path.write_bytes(b"z" * slice_path.stat().st_size)
                after_corruption = course.snapshot()
                with self.assertRaises(SystemExit):
                    course.run("--analyze", "--resume")
                self.assertEqual(course.snapshot(), after_corruption)
                self.assertEqual(course.post.call_count, 2)

    def test_legacy_manifest_verifies_existing_slices_before_reuse(self):
        for kind in ("audio", "video"):
            with self.subTest(kind=kind), self.course(kind) as course:
                course.run("--analyze")
                course.legacy_manifest()
                legacy = course.snapshot()
                slices = course.list_slices()
                before_verify = len(course.encoded)
                course.run("--analyze", "--resume")
                verify_paths = course.encoded[before_verify:]
                self.assertTrue(verify_paths)
                self.assertTrue(set(slices).isdisjoint(verify_paths))
                self.assertEqual(course.post.call_count, 2)
                for path in legacy:
                    if path != course.manifest:
                        self.assertEqual(path.read_bytes(), legacy[path])

    def test_legacy_missing_slice_preserves_remaining_evidence(self):
        for kind in ("audio", "video"):
            with self.subTest(kind=kind), self.course(kind) as course:
                course.run("--analyze")
                course.legacy_manifest()
                missing = course.list_slices()[1]
                missing.unlink()
                damaged = course.snapshot()
                with self.assertRaises(SystemExit):
                    course.run("--analyze", "--resume")
                self.assertEqual(course.snapshot(), damaged)
                self.assertFalse(missing.exists())
                self.assertEqual(course.post.call_count, 2)

    def test_orphan_notes_do_not_authorize_fresh_submissions(self):
        for kind in ("audio", "video"):
            with self.subTest(kind=kind), self.course(kind) as course:
                course.run("--analyze")
                course.manifest.unlink()
                shutil.rmtree(course.output / "responses")
                orphaned = course.snapshot()
                for flags in ((), ("--analyze", "--resume")):
                    with self.subTest(flags=flags), self.assertRaises(SystemExit):
                        course.run(*flags)
                    self.assertEqual(course.snapshot(), orphaned)
                    self.assertEqual(course.post.call_count, 2)

    def test_missing_paid_operation_cannot_be_submitted_again(self):
        for kind in ("audio", "video"):
            with self.subTest(kind=kind), self.course(kind) as course:
                course.run("--analyze")
                missing = course.output / "responses" / "segment_000" / "operation.json"
                missing.unlink()
                damaged = course.snapshot()
                with self.assertRaises(SystemExit):
                    course.run("--analyze", "--resume")
                self.assertEqual(course.snapshot(), damaged)
                self.assertEqual(course.post.call_count, 2)

    def test_interrupted_paid_analysis_resumes_without_reencoding_or_resending(self):
        for kind in ("audio", "video"):
            with self.subTest(kind=kind), self.course(kind) as course:
                course.post.side_effect = KeyboardInterrupt("provider acceptance unknown")
                with self.assertRaises(KeyboardInterrupt):
                    course.run("--analyze")
                markers = list((course.output / "responses").rglob("operation.json"))
                self.assertEqual(len(markers), 1)
                marker = markers[0].read_bytes()
                self.assertEqual(json.loads(marker)["state"], "acceptance_unknown")
                with self.assertRaises(SystemExit):
                    course.run("--analyze", "--resume")
                self.assertEqual(markers[0].read_bytes(), marker)
                manifest = json.loads(course.manifest.read_text(encoding="utf-8"))
                self.assertEqual([item["request_state"] for item in manifest["segments"]],
                                 ["acceptance_unknown", "not_sent"])
                self.assertEqual(course.post.call_count, 1)
                self.assertEqual(len(course.encoded), 2)

    def test_interrupted_first_encodes_can_be_restarted_without_post(self):
        for kind in ("audio", "video"):
            with self.subTest(kind=kind), self.course(kind) as course:
                course.interrupt_after = 2
                with self.assertRaises(KeyboardInterrupt):
                    course.run("--analyze")
                course.post.assert_not_called()
                course.interrupt_after = None
                course.run()
                self.assertEqual(len(course.list_slices()), 2)
                course.post.assert_not_called()
                course.run("--analyze")
                self.assertEqual(course.post.call_count, 2)


if __name__ == "__main__":
    unittest.main()
