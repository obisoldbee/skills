#!/usr/bin/env python3
"""Create a runtime-neutral serial/resumable multi-URL evidence plan."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
from urllib.parse import urlparse

from common import ensure_within, file_reference_matches, package_relative, read_json, resolve_declared_path, sha256_file, stable_id, utc_now, write_json
from assess_capture_evidence import bound_regular_file, declared_case_root, mapping, validate_persisted_assessment
from intake_case import canonical_url

TERMINAL_STATES = {"captured", "blocked", "failed"}
PASSING_ASSESSMENT_STATES = {"full_body", "full_body_with_media_supplement", "needs_image_supplement"}
SHARED_CAPTURE_PIPELINE = "runtime_browser_or_case_local_html"
LEGACY_BATCH_SCHEMA = "web-bookmark-intelligence/batch/v2"
LEGACY_ADAPTER_ONLY_BLOCKERS = {
    "missing_network_authorization_or_workbuddy_script",
    "missing_network_authorization",
    "missing_workbuddy_script",
    "unrecognized_workbuddy_implementation_hash",
    "executor_does_not_prove_redirect_rebind_protection",
    "executor_does_not_prove_per_hop_dns_revalidation_or_ip_pinning",
}
LEGACY_ATTEMPT_FIELDS = (
    "status",
    "blocked_reason",
    "capture_pipeline",
    "capture_adapter",
    "workbuddy_adapter",
    "capture_mode",
    "capture_receipt",
    "execution_receipt",
    "execution_returncode",
    "network_executed",
    "required_implementation",
    "observed_implementation",
)


def load_urls(values: list[str], url_file: Path | None) -> list[str]:
    collected = [value.strip() for value in values if value.strip()]
    if url_file:
        collected.extend(line.strip() for line in url_file.read_text(encoding="utf-8").splitlines() if line.strip() and not line.lstrip().startswith("#"))
    return collected


def shoulong_host_matches(canonical: str | None) -> bool:
    host = (urlparse(canonical).hostname or "").lower() if canonical else ""
    return host == "chinalowcarb.com" or host.endswith(".chinalowcarb.com")


def is_legacy_adapter_item(batch_schema: object, item: dict[str, object]) -> bool:
    pipeline = str(item.get("capture_pipeline") or "")
    return (
        batch_schema == LEGACY_BATCH_SCHEMA
        or "workbuddy_adapter" in item
        or pipeline.startswith("workbuddy_")
    )


def is_legacy_adapter_only_blocker(item: dict[str, object]) -> bool:
    reason = item.get("blocked_reason")
    return isinstance(reason, str) and (
        reason in LEGACY_ADAPTER_ONLY_BLOCKERS
        or reason.startswith("implementation_unreadable:")
    )


def previous_legacy_attempt(batch_schema: object, item: dict[str, object]) -> dict[str, object]:
    snapshot = {key: item[key] for key in LEGACY_ATTEMPT_FIELDS if key in item}
    snapshot["batch_schema"] = batch_schema
    return snapshot


def has_bound_capture(case_dir: Path, item: dict[str, object], root: Path) -> bool:
    path = case_dir / "capture.json"
    if path.is_symlink() or not path.is_file():
        return False
    capture = mapping(read_json(path))
    intake_path = bound_regular_file(mapping(capture.get("intake")), root, case_dir)
    source = mapping(capture.get("source"))
    if (capture.get("schema") != "web-bookmark-intelligence/capture-record/v3"
            or capture.get("case_id") != item["case_id"] or declared_case_root(capture, root) != case_dir
            or source.get("url") != item["source_url"] or intake_path is None
            or not file_reference_matches(source, root, case_dir, path_key="local_html")):
        return False
    intake = mapping(read_json(intake_path))
    return (intake.get("schema") == "web-bookmark-intelligence/intake/v2"
            and intake.get("case_id") == item["case_id"] and declared_case_root(intake, root) == case_dir
            and intake.get("source_locator") == item["source_url"])


def passing_case_assessment(case_dir: Path, item: dict[str, object], root: Path) -> dict[str, object] | None:
    """Return a bound assessment receipt only when it closes the quality gate."""
    assessment_path = case_dir / "evidence-assessment.json"
    if not assessment_path.is_file() or assessment_path.is_symlink():
        return None
    assessment = read_json(assessment_path)
    if not isinstance(assessment, dict):
        return None
    binding = assessment.get("case_binding")
    try:
        declared_root = resolve_declared_path(assessment.get("case_root"), root)
    except (TypeError, ValueError):
        return None
    if (
        assessment.get("schema") != "web-bookmark-intelligence/evidence-assessment/v2"
        or assessment.get("case_id") != item.get("case_id")
        or declared_root != case_dir.resolve()
        or not isinstance(binding, dict)
        or binding.get("valid") is not True
        or assessment.get("page_purpose_ready") is not True
        or assessment.get("final_status") not in PASSING_ASSESSMENT_STATES
    ):
        return None
    intake = assessment.get("intake")
    dom = assessment.get("dom")
    media = assessment.get("media")
    dom_reference = {
        "path": dom.get("capture_path") if isinstance(dom, dict) else None,
        "sha256": dom.get("sha256") if isinstance(dom, dict) else None,
    }
    if not file_reference_matches(intake, root, case_dir) or not file_reference_matches(dom_reference, root, case_dir):
        return None
    if isinstance(media, dict) and media.get("provided") is True and not file_reference_matches(media, root, case_dir):
        return None
    if validate_persisted_assessment(
        assessment_path,
        root,
        case_dir,
        str(item.get("case_id") or ""),
        str(item.get("source_url") or ""),
    ):
        return None
    return {
        "path": package_relative(assessment_path, root),
        "sha256": sha256_file(assessment_path),
        "final_status": assessment.get("final_status"),
    }


def read_batch(path: Path, profile: str, batch_dir: str) -> dict[str, object]:
    """Validate the entire saved batch, including rows outside the requested subset."""
    if not path.exists():
        return {"cases": []}
    batch = read_json(path)
    if not isinstance(batch, dict) or not isinstance(batch.get("cases"), list):
        raise SystemExit(f"invalid batch in {path}: expected a list of cases")
    if batch.get("batch_dir", batch_dir) != batch_dir:
        raise SystemExit(f"{path} belongs to a different batch directory; resume in its original directory or use a new state file")

    declared_profiles = []
    if "profile" in batch:
        declared_profiles.append(batch["profile"])
    for case in batch["cases"]:
        if not isinstance(case, dict) or not isinstance(case.get("source_url"), str):
            raise SystemExit(f"invalid case in {path}")
        if "profile" in case:
            declared_profiles.append(case["profile"])
        # WorkBuddy-era rows can retain a profile-specific blocker or continuity key.
        if case.get("blocked_reason") == "shoulong_profile_host_mismatch" or case.get("continuity_key"):
            declared_profiles.append("shoulong")
        if profile == "shoulong" and case.get("status") != "blocked":
            canonical, _ = canonical_url(case["source_url"])
            if not shoulong_host_matches(canonical):
                raise SystemExit(f"batch profile mismatch in {path}: case outside shoulong hosts; use a new batch directory and state file")
    if not declared_profiles:
        declared_profiles.append("generic")  # Historical default for an unlabelled batch.
    if any(value != profile for value in declared_profiles):
        raise SystemExit(f"batch profile mismatch in {path}; use a new batch directory and state file for --profile {profile}")
    return batch


@contextmanager
def batch_write_lock(*paths: Path):
    """Hold stable OS locks across the read and both writes. Closing releases each lock."""
    with ExitStack() as handles:
        for path in sorted(set(paths)):
            lock = path.with_name("." + path.name + ".lock")
            lock.parent.mkdir(parents=True, exist_ok=True)
            if lock.is_symlink():
                raise SystemExit(f"batch lock is a symlink: {lock}")
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            handle = handles.enter_context(os.fdopen(os.open(lock, flags, 0o600), "r+b"))
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise SystemExit(f"cannot acquire batch write lock for {path}: {exc}") from exc
        yield


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--urls", nargs="*", default=[])
    parser.add_argument("--url-file", type=Path)
    parser.add_argument("--profile", choices=["generic", "shoulong"], default="generic")
    parser.add_argument("--package-root", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--state", type=Path)
    args = parser.parse_args()

    urls = load_urls(args.urls, args.url_file)
    if not urls:
        raise SystemExit("provide --urls or --url-file")
    root = args.package_root.resolve()
    out_dir = ensure_within(args.out_dir, root)
    state_path = ensure_within(args.state or out_dir / "batch-state.json", root)
    plan_path = ensure_within(out_dir / "batch-plan.json", root)
    if plan_path == state_path:
        raise SystemExit("--state must be separate from batch-plan.json")
    batch_dir = out_dir.relative_to(root).as_posix()
    # Preflight before creating directories/lock files, then reread under the locks.
    for path in (state_path, plan_path):
        read_batch(path, args.profile, batch_dir)
    with batch_write_lock(state_path, plan_path):
        return plan_batch(args.profile, urls, root, out_dir, state_path, plan_path)


def plan_batch(profile: str, urls: list[str], root: Path, out_dir: Path, state_path: Path, plan_path: Path) -> int:
    batch_dir = out_dir.relative_to(root).as_posix()
    read_batch(plan_path, profile, batch_dir)
    prior = read_batch(state_path, profile, batch_dir)
    prior_by_url = {item.get("source_url"): item for item in prior.get("cases", []) if isinstance(item, dict)}
    prior_schema = prior.get("schema")

    cases: list[dict[str, object]] = []
    selected: set[str] = set()
    for raw_url in urls:
        canonical, unsafe_reason = canonical_url(raw_url)
        source_url = canonical or raw_url
        if source_url in selected:
            continue
        selected.add(source_url)
        existing = prior_by_url.get(source_url)
        recovered_legacy_attempt: dict[str, object] | None = None
        if existing:
            existing = dict(existing)
            case_dir = out_dir / "cases" / str(existing.get("case_id"))
            prior_status = existing.get("status")
            batch_identity_valid = existing.get("case_id") == stable_id("case", source_url)
            recoverable_legacy_block = (
                prior_status in {"blocked", "needs_compatible_executor"}
                and is_legacy_adapter_item(prior_schema, existing)
                and is_legacy_adapter_only_blocker(existing)
            )
            assessment = None
            capture_found = False
            if (batch_identity_valid and prior_status in {"planned", "pending_quality", "captured"}
                    and case_dir.resolve() == case_dir):
                try:
                    assessment = passing_case_assessment(case_dir, existing, root)
                except (OSError, ValueError):
                    pass
                if not assessment and prior_status == "planned":
                    try:
                        capture_found = has_bound_capture(case_dir, existing, root)
                    except (OSError, ValueError):
                        pass
            if assessment:
                existing["status"] = "captured"
                existing["quality_assessment"] = assessment
                existing["blocked_reason"] = None
            elif prior_status in {"pending_quality", "captured"}:
                existing["status"] = "pending_quality"
                existing.pop("quality_assessment", None)
                existing["blocked_reason"] = "stale_or_invalid_quality_assessment"
            elif capture_found:
                existing["status"] = "pending_quality"
                existing["blocked_reason"] = "quality_assessment_required"
            if recoverable_legacy_block:
                recovered_legacy_attempt = previous_legacy_attempt(prior_schema, existing)
            elif existing.get("status") in TERMINAL_STATES or existing.get("status") in {
                "pending_quality",
                "needs_compatible_executor",
            }:
                cases.append(existing)
                continue
        status = "planned"
        blocked_reason = unsafe_reason
        if profile == "shoulong" and not shoulong_host_matches(canonical):
            status, blocked_reason = "blocked", "shoulong_profile_host_mismatch"
        elif unsafe_reason:
            status = "blocked"
        planned_case: dict[str, object] = {
            "case_id": stable_id("case", source_url),
            "source_url": source_url,
            "status": status,
            "blocked_reason": blocked_reason,
            "profile": profile,
            "capture_pipeline": SHARED_CAPTURE_PIPELINE,
            "capture_adapter": "runtime_selected",
            "capture_mode": "rendered_browser_or_case_local_html",
            "quality_gate": "capture_pipeline.py",
            "media_route_on_text_failure": "media_understanding_then_ocr",
            "continuity_key": stable_id("batch", source_url) if profile == "shoulong" else None,
            "quality_assessment_required": True,
        }
        if recovered_legacy_attempt:
            planned_case["previous_legacy_capture_attempt"] = recovered_legacy_attempt
        cases.append(planned_case)

    batch = {
        "schema": "web-bookmark-intelligence/batch/v3",
        "created_at": prior.get("created_at") or utc_now(),
        "profile": profile,
        "batch_dir": batch_dir,
        "capture_pipeline": SHARED_CAPTURE_PIPELINE,
        "capture_adapter": "runtime_selected",
        "max_workers": 1,
        "resume_policy": "preserve_terminal_states_except_legacy_adapter_only_blockers",
        "capture_completion_gate": "case-bound evidence-assessment/v2 with a passing final_status",
        "formal_write_authorized": False,
        "cases": cases,
    }
    prior_by_url.update((item["source_url"], item) for item in cases)
    write_json(state_path, {**batch, "cases": list(prior_by_url.values())}, root)
    write_json(plan_path, batch, root)
    print(f"cases={len(cases)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
