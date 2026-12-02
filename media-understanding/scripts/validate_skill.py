#!/usr/bin/env python3
"""Validate the portable media-understanding package."""

from __future__ import annotations

import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
REQUIRED = [
    "SKILL.md",
    "agents/openai.yaml",
    "config/routes.json",
    "references/provider-routing.md",
    "references/image-understanding.md",
    "references/audio-understanding.md",
    "references/video-understanding.md",
    "references/ocr-and-document-understanding.md",
    "references/minimax-shared-api.md",
    "references/minimax-cli.md",
    "scripts/providers/minimax_model_options.py",
    "references/official-sources.md",
    "scripts/check_routes.py",
    "scripts/providers/agnes_vision.py",
    "scripts/providers/kimi_readmedia.py",
    "references/kimi-readmedia.md",
    "scripts/providers/kimi_trimodal.py",
    "references/kimi-trimodal.md",
    "scripts/providers/minimax_request_state.py",
    "scripts/providers/minimax_preparation.py",
    "scripts/providers/minimax_m3_course_audio.py",
    "scripts/providers/minimax_m3_course_video.py",
]
ALLOWED_STATUS = {"active_if_configured", "disabled", "external_configuration", "discovery_required"}
STALE_ACTIVE_BINDINGS = {
    "13-course-video-understanding",
    "14-video-visual-understanding",
    "15-video-audio-understanding",
    "16-video-timed-transcription",
    "mimo-course-audio-understanding",
    "agnes-image-understanding",
    "volcengine-ark-image-understanding",
    "minimax-m3-course-audio-understanding",
    "minimax-m3-course-video-understanding",
}


def fail(errors: list[str]) -> None:
    print(json.dumps({"valid": False, "errors": errors}, ensure_ascii=False, indent=2))
    raise SystemExit(1)


def main() -> None:
    errors: list[str] = []
    for relative in REQUIRED:
        if not (ROOT / relative).is_file():
            errors.append(f"missing required file: {relative}")

    env_files = [path.relative_to(ROOT).as_posix() for path in ROOT.rglob("*.env")]
    if env_files:
        errors.append(f"credential files must not be stored in package: {env_files}")

    binding_files = list(ROOT.rglob("*.md")) + list(ROOT.rglob("*.json")) + list(ROOT.rglob("*.yaml"))
    portable_files = binding_files + [path for path in ROOT.rglob("*.py") if path.resolve() != Path(__file__).resolve()]
    portable_text = "\n".join(path.read_text(encoding="utf-8") for path in portable_files)
    binding_text = "\n".join(path.read_text(encoding="utf-8") for path in binding_files)
    if "/" + "Users/" in portable_text:
        errors.append("portable package contains an absolute /Users path")
    for stale in sorted(STALE_ACTIVE_BINDINGS):
        if stale in binding_text:
            errors.append(f"stale active binding remains: {stale}")

    skill_text = (ROOT / "SKILL.md").read_text(encoding="utf-8") if (ROOT / "SKILL.md").is_file() else ""
    for stale_entry in (
        "这类请求由 Codex 原生视觉直接完成",
        "直接用 Codex 原生视觉回答并停止",
        "只有一张普通图片或截图",
    ):
        if stale_entry in skill_text:
            errors.append(f"host-specific entry rule remains in SKILL.md: {stale_entry}")
    for required_entry in (
        "用户明确点名 `$media-understanding`",
        "不假定宿主是 Codex",
        "不能实际读取本次附件",
        "不要仅因普通单图或多图",
        "显式点名只决定进入路由",
        "仍优先使用 `execution_path=host_native`",
        "用户提供单张图片并要求",
        "当前请求已授权",
    ):
        if required_entry not in skill_text:
            errors.append(f"missing host-neutral entry contract in SKILL.md: {required_entry}")
    frontmatter = re.match(r"\A---\n(?P<body>.*?)\n---", skill_text, re.DOTALL)
    description = ""
    if frontmatter:
        description_match = re.search(r"^description:\s*(.+)$", frontmatter.group("body"), re.MULTILINE)
        description = description_match.group(1).strip() if description_match else ""
    for required_description in ("普通单图或多图", "不要", "host_native", "MiniMax"):
        if required_description not in description:
            errors.append(f"frontmatter description misses native-first routing: {required_description}")
    openai_text = (ROOT / "agents" / "openai.yaml").read_text(encoding="utf-8") if (ROOT / "agents" / "openai.yaml").is_file() else ""
    if "不要调用本 Skill" in openai_text or "Codex 原生视觉" in openai_text:
        errors.append("agents/openai.yaml still exposes a host-specific image-entry rule")
    if (
        "原生可读时走 host_native" not in openai_text
        or "显式调用也不强制外部服务" not in openai_text
        or "原生不可读的单图才默认走 MiniMax" not in openai_text
        or "allow_implicit_invocation: false" in openai_text
    ):
        errors.append("agents/openai.yaml must preserve native-first routing and non-vision implicit entry")
    for target in re.findall(r"\[[^]]+\]\((references/[^)]+)\)", skill_text):
        if not (ROOT / target).is_file():
            errors.append(f"broken SKILL reference: {target}")

    routes_path = ROOT / "config" / "routes.json"
    routes: list[dict] = []
    route_config: dict = {}
    if routes_path.is_file():
        try:
            route_config = json.loads(routes_path.read_text(encoding="utf-8"))
            routes = route_config["routes"]
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            errors.append(f"invalid route registry: {exc}")
    ids = [route.get("id") for route in routes]
    if len(ids) != len(set(ids)):
        errors.append("route ids are not unique")
    routing_text = (ROOT / "references" / "provider-routing.md").read_text(encoding="utf-8") if (ROOT / "references" / "provider-routing.md").is_file() else ""
    for route_id in ids:
        if route_id and f"`{route_id}`" not in routing_text:
            errors.append(f"route missing from provider-routing reference: {route_id}")
    for route in routes:
        if route.get("status") not in ALLOWED_STATUS:
            errors.append(f"invalid status for {route.get('id')}: {route.get('status')}")
        provider = str(route.get("provider") or "")
        if (
            route.get("id") == "codex-native-image"
            or provider.endswith("_native")
            or route.get("authorization") == "session_native"
            or route.get("executor", {}).get("kind") == "native"
        ):
            errors.append(f"host-native capability must not be a portable route: {route.get('id')}")
        credentials = route.get("credentials")
        if credentials and not str(credentials.get("file", "")).startswith("~/.codex/secrets/"):
            errors.append(f"nonstandard credential path for {route.get('id')}")

    request_contract = route_config.get("provider_request_contract", {})
    if (
        request_contract.get("states")
        != ["not_sent", "rejected", "accepted", "acceptance_unknown", "completed"]
        or request_contract.get("automatic_retry_requires")
        != ["proven_not_sent", "proven_not_accepted"]
        or request_contract.get("acceptance_unknown_no_resubmit") is not True
        or request_contract.get("accepted_empty_result_no_resubmit") is not True
        or request_contract.get("resume_preserves_no_resubmit") is not True
        or request_contract.get("provider_idempotency_key") != "not_assumed"
    ):
        errors.append("provider request contract must preserve the billing-safe shared state matrix")

    provider_sources = [
        ROOT / "scripts/providers/minimax_m3_course_audio.py",
        ROOT / "scripts/providers/minimax_m3_course_video.py",
    ]
    for source in provider_sources:
        text = source.read_text(encoding="utf-8") if source.is_file() else ""
        for required_term in (
            "operation_fingerprint",
            "provider_request_id",
            "retry_disposition",
            "attempt_{attempt:02d}.json",
        ):
            if required_term not in text:
                errors.append(f"provider executor misses request evidence term {required_term}: {source.name}")
        if "Idempotency-Key" in text:
            errors.append(f"provider executor assumes an undocumented idempotency key: {source.name}")

    internal_executors = {
        "agnes-image": "scripts/providers/agnes_vision.py",
        "minimax-m3-course-audio-via-video-experimental": "scripts/providers/minimax_m3_course_audio.py",
        "minimax-m3-course-video": "scripts/providers/minimax_m3_course_video.py",
    }
    for route_id, path in internal_executors.items():
        route = next((item for item in routes if item.get("id") == route_id), {})
        if route.get("executor") != {"kind": "script", "path": path}:
            errors.append(f"route must use its package-owned script executor: {route_id}")

    agnes = next((route for route in routes if route.get("id") == "agnes-image"), None)
    if not agnes or agnes.get("model") != "agnes-3.0-flash":
        errors.append("Agnes route must target agnes-3.0-flash")
    for route_id, mode in (("kimi-readmedia", "single"), ("kimi-readmedia-swarm", "swarm")):
        route = next((r for r in routes if r.get("id") == route_id), {})
        if (route.get("model") != "MiniMax-M3" or route.get("known_models") != ["MiniMax-M3", "agnes-3.0-flash"]
            or route.get("mode") != mode or route.get("configuration_owner") != "kimi_code"
            or route.get("executor") != {"kind": "script", "path": "scripts/providers/kimi_readmedia.py"}
            or mode == "swarm" and route.get("default_observers") != 3):
            errors.append(f"Kimi route loses model/mode/profile contract: {route_id}")
    trimodal = next((r for r in routes if r.get("id") == "kimi-trimodal-swarm"), {})
    if (trimodal.get("model") != "MiniMax-M3" or trimodal.get("default_observers") != 3
        or trimodal.get("frames_per_second") != 2 or trimodal.get("mode") != "swarm"
        or trimodal.get("configuration_owner") != "kimi_code"
        or trimodal.get("output_convention") != "video_parent/frames_<video_stem>"
        or trimodal.get("executor") != {"kind": "script", "path": "scripts/providers/kimi_trimodal.py"}):
        errors.append("Kimi trimodal route loses dense-frame/swarm/output contract")
    mmx = next((route for route in routes if route.get("id") == "minimax-mmx-image"), None)
    if (
        not mmx
        or mmx.get("model") is not None
        or mmx.get("authorization") != "implicit_current_attachment_request"
        or mmx.get("default_for") != ["nonvision_host_single_image_understanding"]
        or mmx.get("authorization_scope") != "current_request_single_image_only"
        or mmx.get("cost_scope") != "one_default_minimax_image_call"
        or mmx.get("fallback_policy") != "requires_user_opt_in"
    ):
        errors.append("mmx vision route must be the scoped non-vision-host image default without claiming a model id")
    minimax_m3_ids = {
        "minimax-m3-image",
        "minimax-m3-course-video",
        "minimax-m3-course-audio-via-video-experimental",
        "minimax-m3-transcript-semantics",
    }
    if not minimax_m3_ids.issubset(set(ids)):
        errors.append("all direct MiniMax-M3 routes must be present")
    for route in (route for route in routes if route.get("id") in minimax_m3_ids):
        interface = route.get("interface", {})
        if (
            route.get("model") != "MiniMax-M3"
            or interface.get("default") != "anthropic_messages"
            or route.get("known_models") != ["MiniMax-M3", "MiniMax-M3.1-Flash"]
            or interface.get("base_url") != "https://api.minimax.cn/anthropic"
            or interface.get("endpoint") != "https://api.minimax.cn/anthropic/v1/messages"
            or interface.get("openai_compatible_fallback") != "https://api.minimax.cn/v1/chat/completions"
            or interface.get("openai_fallback_policy") != "only for a project already bound to the OpenAI SDK"
        ):
            errors.append(f"MiniMax-M3 route must default to the recommended Anthropic Messages endpoint: {route.get('id')}")
    mimo_ids = {"mimo-v2.5-image", "mimo-v2.5-audio", "mimo-v2.5-video"}
    mimo = [route for route in routes if route.get("id") in mimo_ids]
    if {route.get("id") for route in mimo} != mimo_ids:
        errors.append("all three MiMo media routes must be preserved")
    for route in mimo:
        if (
            route.get("status") != "disabled"
            or route.get("model") != "mimo-v2.5"
            or route.get("executor", {}).get("kind") != "none"
            or route.get("runtime_state") != "not_run/unverified_capability"
            or not str(route.get("stop_reason", "")).startswith("local_route_not_ready:")
        ):
            errors.append(f"MiMo route must stay disabled with model mimo-v2.5 and no executable: {route.get('id')}")
    mimo_image = next((route for route in mimo if route.get("id") == "mimo-v2.5-image"), {})
    input_contract = mimo_image.get("input_contract", {})
    local_image = input_contract.get("local_image", "")
    required_local_terms = ("client_reads_and_embeds_base64", "local path", "file://", "file object", "separate upload reference")
    if (
        input_contract.get("api_key_role") != "authentication_only"
        or input_contract.get("public_url") is not True
        or any(term not in local_image for term in required_local_terms)
        or input_contract.get("openai") != "image_url.url=data:{MIME_TYPE};base64,..."
        or input_contract.get("anthropic") != "source.type=base64 with media_type and data"
        or input_contract.get("limits") != "URL file <=50MB; encoded Base64 string <=50MB"
    ):
        errors.append("MiMo image contract must preserve client-side Base64 input while forbidding direct local paths")

    if errors:
        fail(errors)
    print(json.dumps({
        "valid": True,
        "routes": len(routes),
        "disabled_routes": [route["id"] for route in routes if route["status"] == "disabled"],
        "credential_files_in_package": 0,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
