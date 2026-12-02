"""Prepare and recover course segments under the course adapter's output lock."""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from typing import Callable

from minimax_request_state import atomic_write_json, load_operation, validate_operation_chain


COURSE_FIELDS = (
    "kind", "source", "source_duration_seconds", "segment_seconds", "overlap_seconds",
    "encode_fps", "max_width", "crf",
)
SEGMENT_FIELDS = (
    "index", "file", "start_seconds", "end_seconds", "start_time", "end_time",
    "duration_seconds", "size_bytes", "sha256", "muted", "audio_wrapped_as_video",
)

class CourseOutputError(ValueError):
    pass


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_manifest(output: Path, folder: str) -> dict | None:
    other_folder, notes, other_notes = (
        ("video_segments", "audio_notes.md", "video_notes.md")
        if folder == "av_segments"
        else ("av_segments", "video_notes.md", "audio_notes.md")
    )
    if any((output / name).exists() or (output / name).is_symlink() for name in (other_folder, other_notes)):
        raise CourseOutputError(f"output contains another course adapter's evidence: {output}")
    for name in (folder, notes, "responses", "manifest.json"):
        path = output / name
        if path.is_symlink():
            raise CourseOutputError(f"unexpected symlink in course output: {path}")
        if path.exists():
            expected_type = path.is_dir() if name in (folder, "responses") else path.is_file()
            if not expected_type:
                raise CourseOutputError(f"unexpected entry type in course output: {path}")
    path = output / "manifest.json"
    if not path.exists():
        if (output / notes).exists():
            raise CourseOutputError(f"restore the course manifest before using existing analysis notes: {output / notes}")
        return None
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CourseOutputError(f"cannot read existing course manifest: {path}") from exc
    if not isinstance(saved, dict) or not isinstance(saved.get("segments"), list):
        raise CourseOutputError(f"unrecognized course manifest: {path}")
    return saved


def prepare_course(
    output: Path, folder: str, manifest: dict, render: Callable[[Path], list], *, resume_analysis: bool
) -> dict | None:
    """Publish a recoverable manifest before moving any new segment into place."""
    saved = read_manifest(output, folder)
    segment_dir = output / folder
    existing = set(segment_dir.iterdir()) if segment_dir.exists() else set()
    if any(path.is_symlink() or not path.is_file() for path in existing):
        raise CourseOutputError(f"unexpected entries in course segment directory: {segment_dir}")
    identity = manifest["preparation"]
    source = Path(manifest["source"])
    if saved is not None:
        for key in COURSE_FIELDS:
            if saved.get(key) != manifest.get(key):
                raise CourseOutputError(f"existing course manifest differs in {key}: {output}")
        if "preparation" in saved and saved["preparation"] != identity:
            raise CourseOutputError(f"source bytes or encoding options differ from the saved course: {output}")

    recorded = saved["segments"] if saved is not None else []
    expected_paths = [segment_dir / f"segment_{i:03d}.mp4" for i in range(len(recorded))]
    for index, (segment, path) in enumerate(zip(recorded, expected_paths)):
        if not isinstance(segment, dict) or segment.get("index") != index or segment.get("file") != str(path):
            raise CourseOutputError(f"invalid segment entry in existing course manifest: {path}")
    hashes = {path: file_digest(path) for path in existing}
    if saved is not None:
        if existing.difference(expected_paths):
            raise CourseOutputError(f"unexpected segment files outside the saved manifest: {segment_dir}")
        for path, segment in zip(expected_paths, recorded):
            if path in hashes and "sha256" in segment and hashes[path] != segment["sha256"]:
                raise CourseOutputError(f"existing segment differs from recorded SHA-256: {path}")

    if saved is not None and "preparation" in saved and all(
        path in hashes and hashes[path] == segment.get("sha256") for path, segment in zip(expected_paths, recorded)
    ):
        # Rebuild the analysis fields from operation evidence on explicit resume.
        manifest["segments"] = [
            {key: segment[key] for key in SEGMENT_FIELDS if key in segment} for segment in recorded
        ]
        return saved

    # Missing immutable hashes in legacy manifests require matching the original
    # bytes. Without the original or its hash, a missing legacy segment is ambiguous.
    if any(path not in hashes and "sha256" not in segment for path, segment in zip(expected_paths, recorded)):
        raise CourseOutputError("restore the missing legacy segments from backup before resuming")
    legacy_responses = saved is None and (output / "responses").exists()
    if legacy_responses and not resume_analysis:
        raise CourseOutputError("use --analyze --resume with the original request to verify interrupted legacy responses")
    if legacy_responses and not existing:
        raise CourseOutputError(f"existing course responses have no matching manifest or segments: {output}")

    with tempfile.TemporaryDirectory(prefix=".minimax-prepare-", dir=output) as temporary:
        staging = Path(temporary)
        segments = render(staging)
        if file_digest(source) != identity["source_sha256"]:
            raise CourseOutputError(f"source changed during course preparation: {source}")
        if saved is not None and len(segments) != len(recorded):
            raise CourseOutputError("regenerated segment count differs from the existing course")
        candidates = {}
        for index, segment in enumerate(segments):
            name = f"segment_{index:03d}.mp4"
            candidate = staging / folder / name
            target = segment_dir / name
            if (segment.get("index") != index or Path(segment["file"]) != candidate
                    or candidate.is_symlink() or not candidate.is_file()):
                raise CourseOutputError(f"unexpected generated segment: {candidate}")
            segment.update(file=str(target), sha256=file_digest(candidate))
            if target in hashes and hashes[target] != segment["sha256"]:
                raise CourseOutputError(f"regenerated bytes differ from existing segment: {target}")
            if saved is not None:
                previous = recorded[index]
                for key, value in segment.items():
                    if key == "sha256" and key not in previous:  # Legacy manifests stored sizes only.
                        continue
                    if previous.get(key) != value:
                        raise CourseOutputError(f"regenerated segment differs in {key}: {target}")
            candidates[target] = candidate
        if existing.difference(candidates):
            raise CourseOutputError(f"existing segments do not match this source: {segment_dir}")
        if legacy_responses and not set(candidates).issubset(existing):
            raise CourseOutputError("restore all original segments before recovering an interrupted legacy analysis")
        manifest["segments"] = segments
        if saved is None and not legacy_responses:
            # Even if moving a segment is interrupted, the next run can verify
            # or regenerate every byte before any provider call.
            atomic_write_json(output / "manifest.json", manifest)
        if candidates:
            segment_dir.mkdir(exist_ok=True)
        for target, candidate in candidates.items():
            if target not in existing:
                candidate.rename(target)
    return saved


def preflight_analysis(
    output: Path, manifest: dict, saved: dict | None, resume: bool, fingerprint: Callable[[dict], str],
    *, explicit_endpoint: bool,
) -> None:
    """Check the whole saved course before allowing a POST or replacing notes."""
    responses = output / "responses"
    operations = set(responses.iterdir()) if responses.exists() else set()
    expected = {responses / f"segment_{s['index']:03d}" for s in manifest["segments"]}
    if operations - expected or any(path.is_symlink() or not path.is_dir() for path in operations):
        raise CourseOutputError(f"unexpected entries in existing course responses: {responses}")
    notes_path = output / ("audio_notes.md" if "audio_input_mode" in manifest else "video_notes.md")
    if notes_path.exists() and manifest["segments"] and not operations:
        raise CourseOutputError(f"restore missing operation evidence before using the analysis notes: {notes_path}")
    if not resume and (operations or (saved and saved.get("api_called"))):
        raise CourseOutputError("course already has an analysis; use --analyze --resume with the original request")
    verified_operation = False
    for index, segment in enumerate(manifest["segments"]):
        directory = responses / f"segment_{index:03d}"
        path = directory / "operation.json"
        if path.is_symlink():
            raise CourseOutputError(f"unexpected operation symlink: {path}")
        try:
            operation = load_operation(path)
        except (OSError, ValueError) as exc:
            raise CourseOutputError(f"cannot read existing operation: {path}") from exc
        previous = saved["segments"][index] if saved is not None else {}
        if operation is None:
            was_submitted = previous.get("request_state") in {"accepted", "acceptance_unknown", "completed", "rejected"}
            if previous.get("attempts") or was_submitted or (directory.exists() and any(directory.iterdir())):
                raise CourseOutputError(f"restore the original operation evidence before resuming: {path}")
            continue
        if operation.get("operation_fingerprint") != fingerprint(segment):
            raise CourseOutputError(f"existing operation differs from this request: {path}")
        if operation.get("attempts") or operation["state"] == "completed":
            try:
                validate_operation_chain(operation, directory)
            except (OSError, ValueError) as exc:
                raise CourseOutputError(f"cannot verify saved response evidence: {path}") from exc
        verified_operation = True
    # An interrupted legacy run can retain its earlier preparation endpoint.
    # Its submitted operation fingerprints bind the actual endpoint in that case.
    if not verified_operation and saved and saved.get("endpoint") not in (None, manifest["endpoint"]):
        if saved.get("api_called") or not explicit_endpoint:
            raise CourseOutputError(
                "resolved endpoint differs from the saved manifest; confirm the intended --endpoint before analysis"
            )
