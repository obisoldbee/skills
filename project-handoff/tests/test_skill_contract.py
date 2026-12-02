#!/usr/bin/env python3
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import os
import tempfile
import unittest


TEST_ROOT = Path(__file__).resolve().parent
SKILL_ROOT = TEST_ROOT.parent
WORKSPACE_ROOT = SKILL_ROOT
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

from validate_dispatch_route import resolve_request_case, validate_route, validate_attempt, resolve_family
from validate_orchestration_plan import validate_plan


class ProjectHandoffContractTests(unittest.TestCase):
    def catalog(self, *models):
        return {'source': 'fixture task capability', 'host_id': 'fixture-host',
                'observed_at': '2026-09-30T00:00:00Z',
                'models': [{'model': m, 'hidden': False,
                            'reasoning_efforts': ['low', 'medium', 'high', 'xhigh', 'max', 'ultra']}
                           for m in models]}

    def test_scaffold_reads_git_status_from_checkout_worktree_and_subdirectory(self):
        scaffold = SKILL_ROOT / "scripts" / "make_handoff.py"
        with tempfile.TemporaryDirectory() as raw:
            parent = Path(raw).resolve()
            checkout, linked = parent / "checkout", parent / "linked"
            subprocess.run(["git", "init", "-q", str(checkout)], check=True)
            (checkout / "sub").mkdir()
            (checkout / "sub" / "sample.txt").write_text("fixture")
            git = ["git", "-C", str(checkout)]
            subprocess.run(git + ["add", "."], check=True)
            subprocess.run(git + ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                  "-c", "commit.gpgsign=false", "commit", "-qm", "fixture"], check=True)
            subprocess.run(git + ["worktree", "add", "-q", "--detach", str(linked)], check=True)
            for root in (checkout, linked):
                (root / "sub" / "sample.txt").write_text("updated")
                for cwd in (root, root / "sub"):
                    with self.subTest(cwd=cwd):
                        expected = subprocess.check_output(["git", "-C", str(cwd), "status", "--short"], text=True)
                        report = subprocess.check_output(
                            [sys.executable, str(scaffold), "--cwd", str(cwd)], encoding="utf-8"
                        )
                        self.assertIn("- git status: " + expected, report)
            report = subprocess.check_output(
                [sys.executable, str(scaffold), "--cwd", str(parent)], encoding="utf-8"
            )
            self.assertIn("- git status: unavailable:", report)

    def test_role_defaults_preserve_independent_axes(self):
        roles = {'top_difficulty': ('gpt-6.2-astra', 'ultra'),
                 'orchestration': ('gpt-6.2-astra', 'high'),
                 'writing': ('gpt-6.2-sol', 'ultra'),
                 'development': ('gpt-6.2-sol', 'ultra'),
                 'astra_planned_execution': ('gpt-6.2-sol', 'ultra'),
                 'computer_operation': ('gpt-6.1-terra', 'max'),
                 'browser_operation': ('gpt-6.1-terra', 'medium'),
                 'mechanical': ('gpt-6-luna', 'max')}
        for kind, (model, effort) in roles.items():
            with self.subTest(kind=kind):
                route = resolve_request_case('创建任务，模型和推理都自动选。', {'task_kind': kind})
                self.assertEqual(route['create_thread_arguments'], {'model': model, 'thinking': effort})
                route = resolve_request_case('创建任务，模型自动选。', {'task_kind': kind})
                self.assertEqual(route['create_thread_arguments'], {'model': model})
                route = resolve_request_case('创建任务，推理自动选。', {'task_kind': kind})
                self.assertEqual(route['create_thread_arguments'], {'thinking': effort})
                route = resolve_request_case('创建任务，模型自动选，推理用 high。', {'task_kind': kind})
                self.assertEqual(route['create_thread_arguments'], {'model': model, 'thinking': 'high'})
        self.assertEqual(resolve_request_case('用 astra-high 创建任务')['reasoning'], 'high')
        self.assertEqual(resolve_request_case('用 sol-medium 创建任务')['model'], 'gpt-6.2-sol')
        self.assertEqual(resolve_request_case('用 sol-max 创建任务')['create_thread_arguments'],
                         {'model': 'gpt-6.2-sol', 'thinking': 'max'})

    def test_terra_aliases_model_only_and_destination_catalog(self):
        for effort in ('medium', 'xhigh', 'max', 'ultra'):
            actual = resolve_request_case(f'用 TERRA-{effort.upper()} 创建任务。')
            self.assertEqual(actual['create_thread_arguments'], {'model': 'gpt-6.1-terra', 'thinking': effort})
        for request in ('用 Terra 创建任务。', '创建任务，模型用 Terra。'):
            actual = resolve_request_case(request)
            self.assertEqual(actual['create_thread_arguments'], {'model': 'gpt-6.1-terra'})
            self.assertEqual(actual['omitted_create_thread_fields'], ['thinking'])
        cat = self.catalog('gpt-5.6-terra', 'gpt-6.1-terra', 'gpt-6.2-terra')
        self.assertEqual(resolve_request_case('用 terra-ultra 创建任务', {'model_catalog': cat})['model'], 'gpt-6.2-terra')
        exact = resolve_request_case('创建任务，模型用 gpt-5.6-terra，推理用 max。', {'model_catalog': cat})
        self.assertEqual(exact['model'], 'gpt-5.6-terra')
        with self.assertRaisesRegex(ValueError, 'model_catalog_stale'):
            resolve_family('terra', self.catalog('gpt-5.6-terra'))
        cat['models'][-1]['reasoning_efforts'] = ['medium']
        with self.assertRaisesRegex(ValueError, 'unsupported_reasoning'):
            resolve_request_case('用 terra-ultra 创建任务', {'model_catalog': cat})

    def test_modao_selected_surfaces_keep_alias_pair_without_visible_receipt(self):
        for alias, model in (('astra-xhigh', 'gpt-6.2-astra'), ('terra-xhigh', 'gpt-6.1-terra')):
            route = resolve_request_case(f'用 {alias} 创建子智能体。')
            self.assertEqual((route['model'], route['reasoning'], route['surface']), (model, 'xhigh', 'internal_agent'))
            self.assertEqual(route['create_thread_arguments'], {})
            attempt = {'operation': 'initial_dispatch', 'action': 'create_visible_task',
                       'tool': 'collaboration.spawn_agent', 'failure_class': 'none',
                       'route_changed': False, 'explicit_user_route_change': False, 'route': route}
            self.assertFalse(validate_attempt(attempt)['valid'])
            attempt['tool'] = 'codex_app__create_thread'
            self.assertTrue(any('visible_dispatch_required' in e for e in validate_attempt(attempt)['errors']))
        qa = resolve_request_case('用 terra-ultra 创建可见任务。')
        self.assertEqual(qa['create_thread_arguments'], {'model': 'gpt-6.1-terra', 'thinking': 'ultra'})
        visible_attempt = {'operation': 'initial_dispatch', 'action': 'create_visible_task',
                           'tool': 'codex_app__create_thread', 'failure_class': 'none',
                           'route_changed': False, 'explicit_user_route_change': False, 'route': qa}
        self.assertTrue(validate_attempt(visible_attempt)['valid'])
        visible_attempt['tool'] = 'collaboration.spawn_agent'
        self.assertFalse(validate_attempt(visible_attempt)['valid'])
        with self.assertRaisesRegex(ValueError, 'surface conflicts'):
            resolve_request_case('用 terra-ultra 创建可见任务。', {'surface': 'internal_agent'})
        plan = {'run_id': 'modao', 'integration_owner': 'controller', 'lanes': []}
        for lane_id, alias, surface in (('thinking', 'astra-xhigh', 'internal_agent'),
                                        ('ui', 'terra-xhigh', 'internal_agent'),
                                        ('qa', 'terra-ultra', 'visible_thread')):
            route = resolve_request_case(f'用 {alias} 创建任务。', {'surface': surface})
            plan['lanes'].append({'id': lane_id, 'goal': lane_id, 'depends_on': [],
                                  'read_paths': [], 'write_paths': [], 'mutable_resources': [],
                                  'expected_outputs': [lane_id + '-response'], 'validation': 'review response', 'route': route})
        self.assertTrue(validate_plan(plan)['valid'])

    def test_explicit_agy_lane_uses_its_own_pair_and_plan_gates(self):
        plan = json.loads((TEST_ROOT / "orchestration-cases.json").read_text(encoding="utf-8"))
        sample = next(case["plan"] for case in plan if len(case["plan"]["lanes"]) > 1
                      and validate_plan(case["plan"])["valid"])
        source = copy.deepcopy(sample)
        route = {"requested_route": "agy-acp", "surface": "agy_acp",
                 "model": "gemini-4-neon", "reasoning": "xhigh",
                 "model_basis": "explicit_skill_route", "reasoning_basis": "explicit_skill_route"}
        source["lanes"][0]["route"] = route
        self.assertTrue(validate_plan(source)["valid"])
        attempt = {"operation": "initial_dispatch", "action": "create_visible_task",
                   "tool": "codex_app__create_thread", "failure_class": "none",
                   "route_changed": False, "explicit_user_route_change": False, "route": route}
        self.assertFalse(validate_attempt(attempt)["valid"])
        route["reasoning"] = "high"
        self.assertFalse(validate_plan(source)["valid"])
        route.update(reasoning_basis="explicit_user", requested_reasoning="high")
        self.assertTrue(validate_plan(source)["valid"])
        route["requested_route"] = "auto"
        self.assertFalse(validate_plan(source)["valid"])

    def test_operation_followups_preserve_historical_routes(self):
        for route in (
            {'requested_route': 'terra-max', 'model': 'gpt-5.6-terra', 'reasoning': 'max',
             'model_basis': 'explicit_skill_route', 'reasoning_basis': 'explicit_skill_route'},
            {'requested_route': 'auto', 'task_kind': 'computer_operation', 'model': 'gpt-6.1-sol', 'reasoning': 'medium',
             'model_basis': 'explicit_auto', 'reasoning_basis': 'explicit_auto'},
            {'requested_route': 'auto', 'task_kind': 'computer_operation', 'model': 'gpt-6.1-terra', 'reasoning': 'ultra',
             'model_basis': 'explicit_auto', 'reasoning_basis': 'explicit_auto'},
            {'requested_route': 'auto', 'task_kind': 'browser_operation', 'model': 'gpt-6-luna', 'reasoning': 'max',
             'model_basis': 'explicit_auto', 'reasoning_basis': 'explicit_auto'},
            {'requested_route': 'auto', 'task_kind': 'development', 'model': 'gpt-6.1-sol', 'reasoning': 'max',
             'model_basis': 'explicit_auto', 'reasoning_basis': 'explicit_auto'},
            {'requested_route': 'auto', 'task_kind': 'top_difficulty', 'model': 'gpt-6-astra', 'reasoning': 'ultra',
             'model_basis': 'explicit_auto', 'reasoning_basis': 'explicit_auto'},
        ):
            attempt = {'operation': 'followup', 'action': 'send_followup',
                       'tool': 'codex_app__send_message_to_thread', 'failure_class': 'none',
                       'route_changed': False, 'explicit_user_route_change': False,
                       'route': dict(route, surface='visible_thread')}
            self.assertTrue(validate_attempt(attempt)['valid'], route)
            self.assertFalse(validate_attempt(dict(attempt, route_changed=True,
                                                   explicit_user_route_change=True))['valid'], route)
            attempt.update(operation='initial_dispatch', action='create_visible_task', tool='codex_app__create_thread')
            self.assertFalse(validate_attempt(attempt)['valid'], route)

    def test_family_resolution_numeric_newest_and_pins(self):
        # Synthetic future releases test sorting, not actual model availability.
        cat = self.catalog('gpt-6-sol', 'gpt-6.1-sol', 'gpt-6.9-sol', 'gpt-6.10-sol',
                           'gpt-99-sol-preview', 'gpt-100-luna')
        self.assertEqual(resolve_family('sol', cat), 'gpt-6.10-sol')
        route = resolve_request_case('用 sol-max 创建任务', {'model_catalog': cat})
        self.assertEqual(route['create_thread_arguments']['model'], 'gpt-6.10-sol')
        self.assertEqual(route['model_catalog'], cat)
        auto = resolve_request_case('创建任务，模型和推理都自动选。',
                                    {'task_kind': 'writing', 'model_catalog': cat})
        self.assertEqual(auto['create_thread_arguments'], {'model': 'gpt-6.10-sol', 'thinking': 'ultra'})
        exact = resolve_request_case('创建任务，模型用 gpt-6-sol，推理用 max。', {'model_catalog': cat})
        self.assertEqual(exact['model'], 'gpt-6-sol')
        exact = resolve_request_case('创建任务，模型用 gpt-6-sol，推理自动选。',
                                     {'task_kind': 'orchestration', 'model_catalog': cat})
        self.assertEqual(exact['create_thread_arguments'], {'model': 'gpt-6-sol', 'thinking': 'high'})
        name = resolve_request_case('创建任务，模型用 Sol。', {'model_catalog': cat})
        self.assertEqual(name['create_thread_arguments'], {'model': 'gpt-6.10-sol'})
        name = resolve_request_case('创建任务，模型用 Luna。')
        self.assertEqual(name['create_thread_arguments'], {'model': 'gpt-6-luna'})
        astra_catalog = self.catalog('gpt-6-astra', 'gpt-6.2-astra', 'gpt-6.3-astra')
        for alias, model in (('astra-ultra', 'gpt-6.3-astra'), ('gpt6-ultra', 'gpt-6-astra')):
            with self.subTest(alias=alias):
                route = resolve_request_case(f'用 {alias} 创建任务', {'model_catalog': astra_catalog})
                self.assertEqual(route['create_thread_arguments'], {'model': model, 'thinking': 'ultra'})

    def test_catalog_hidden_stale_malformed_and_effort_mismatch(self):
        cat = self.catalog('gpt-6.2-sol', 'gpt-6.3-sol')
        cat['models'][1]['hidden'] = True
        self.assertEqual(resolve_family('sol', cat), 'gpt-6.2-sol')
        cat['models'][1]['hidden'] = False
        cat['models'][1]['reasoning_efforts'] = ['high']
        with self.assertRaisesRegex(ValueError, 'unsupported_reasoning'):
            resolve_request_case('用 sol-max 创建任务', {'model_catalog': cat})
        cat = self.catalog('gpt-6.2-astra', 'gpt-6.2-sol', 'gpt-6.3-sol')
        cat['models'][-1]['reasoning_efforts'] = ['max']
        with self.assertRaisesRegex(ValueError, 'unsupported_reasoning'):
            resolve_request_case('模型和推理都自动选；先设计同步协议，方案验收后再自动交给开发任务。',
                                 {'model_catalog': cat, 'task_kind': 'top_difficulty'})
        for broken in [[], {}, self.catalog('gpt-6.1-sol'),
                       self.catalog('gpt-6.2-sol', 'gpt-6.2-sol')]:
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                resolve_family('sol', broken)
        route = resolve_request_case('用 sol-max 创建任务')
        route.update(model_catalog=[], task_kind=[])
        self.assertTrue(validate_route(route)[1])

    def test_old_alias_followup_keeps_exact_pair_not_new_default(self):
        for alias, model in (('sol-max', 'gpt-6.1-sol'), ('sol-max', 'gpt-6-sol'),
                             ('sol-max', 'gpt-5.6-sol'), ('astra-max', 'gpt-6-astra')):
            attempt = {'operation': 'followup', 'action': 'send_followup',
                       'tool': 'codex_app__send_message_to_thread', 'failure_class': 'none',
                       'route_changed': False, 'explicit_user_route_change': False,
                       'route': {'requested_route': alias, 'model': model, 'reasoning': 'max',
                                 'surface': 'visible_thread', 'model_basis': 'explicit_skill_route',
                                 'reasoning_basis': 'explicit_skill_route'}}
            self.assertTrue(validate_attempt(attempt)['valid'])
            attempt.update(operation='initial_dispatch', action='create_visible_task',
                           tool='codex_app__create_thread')
            self.assertFalse(validate_attempt(attempt)['valid'])

    def test_role_mismatch_and_unsupported_future_pair_rejected(self):
        route = resolve_request_case('创建任务，模型和推理都自动选。', {'task_kind': 'orchestration'})
        route['model'] = 'gpt-6.2-sol'
        self.assertTrue(any('automatic_model_not_allowed' in e for e in validate_route(route)[1]))
        route = resolve_request_case('创建任务，模型和推理都自动选。', {'task_kind': 'computer_operation'})
        route['reasoning'] = 'ultra'
        self.assertTrue(any('automatic_reasoning_not_allowed' in e for e in validate_route(route)[1]))
        route['reasoning'] = 'high'
        self.assertTrue(any('automatic_reasoning_not_allowed' in e
                            for e in validate_route(route, allow_legacy_continuation=True)[1]))

    def test_astra_rejects_explicit_and_inherited_invalid_effort(self):
        route = {"requested_route": "gpt-6-astra", "model": "gpt-6-astra",
                 "requested_model": "gpt-6-astra", "model_basis": "explicit_user",
                 "reasoning": "minimal", "requested_reasoning": "minimal",
                 "reasoning_basis": "explicit_user", "surface": "visible_thread"}
        self.assertTrue(any("unsupported_reasoning" in e for e in validate_route(route)[1]))
        inherited = {"requested_route": "platform-default", "model_basis": "platform_default",
                     "reasoning_basis": "platform_default", "surface": "visible_thread",
                     "destination_state": {"model": "gpt-6-astra", "reasoning": "minimal"}}
        self.assertTrue(any("unsupported_inherited_reasoning" in e for e in validate_route(inherited)[1]))
        inherited["destination_state"]["reasoning"] = "medium"
        result, errors = validate_route(inherited)
        self.assertEqual(errors, [])
        self.assertEqual(result["create_thread_arguments"], {})
        route.update(reasoning="ultra", requested_reasoning="ultra",
                     destination_state={"model": "gpt-6-astra", "supported_reasoning": ["low", "medium", "high", "xhigh", "max"]})
        self.assertTrue(any("capability evidence" in e for e in validate_route(route)[1]))

    def test_gpt6_model_effort_matrix_and_removed_executor(self):
        for model in ("gpt-6.2-astra", "gpt-6-astra", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-luna"):
            for effort in ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"):
                route = {"requested_route": model, "requested_model": model,
                         "model": model, "model_basis": "explicit_user",
                         "reasoning": effort, "requested_reasoning": effort,
                         "reasoning_basis": "explicit_user", "surface": "visible_thread"}
                expected_valid = effort not in {"none", "minimal"} and not (model == "gpt-6-luna" and effort == "ultra")
                self.assertEqual(expected_valid, not validate_route(route)[1], (model, effort))
                inherited = {"requested_route": "platform-default", "surface": "visible_thread",
                             "model_basis": "platform_default", "reasoning_basis": "platform_default",
                             "destination_state": {"model": model, "reasoning": effort}}
                self.assertEqual(expected_valid, not validate_route(inherited)[1], (model, effort, "inherited"))
        self.assertFalse((SKILL_ROOT / "scripts/run-spark-cli.sh").exists())
        self.assertFalse((SKILL_ROOT / "references/spark-cli-route.md").exists())

    def test_malformed_destination_evidence_returns_validation_errors(self):
        for axis in ("model", "reasoning"):
            for value in ([], {}, 1, ""):
                route = {"requested_route": "platform-default", "model_basis": "platform_default",
                         "reasoning_basis": "platform_default", "surface": "visible_thread",
                         "destination_state": {"model": "gpt-6-astra", axis: value}}
                self.assertTrue(any(f"destination_state.{axis}" in e for e in validate_route(route)[1]))

    def test_skill_frontmatter_and_triggers(self):
        text = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"))
        frontmatter = text.split("---", 2)[1]
        self.assertIn("name: project-handoff", frontmatter)
        for required in (
            "astra-ultra",
            "astra-max",
            "gpt6-max",
            "sol-ultra",
            "sol-max",
            "terra-max",
            "luna-max",
            "完整交接",
            "任务分解",
            "并行 Agent",
            "编排派发",
            "可见任务派发",
            "阶段交接",
            "新对话",
        ):
            self.assertIn(required, frontmatter)

        self.assertIn("references/orchestration-control.md", text)
        self.assertIn("scripts/validate_dispatch_route.py", text)
        self.assertIn("scripts/validate_orchestration_plan.py", text)
        self.assertIn("Using multiple Agents", text)
        self.assertIn("Spark execution has been removed", text)
        self.assertIn("classify the failed stage", text)
        self.assertIn("create_thread", text)
        self.assertIn("references/model-routing.md#executor-surface", text)
        self.assertIn("scripts/validate_visible_task_receipt.py", text)
        self.assertIn("platform_default", text)
        self.assertIn("silent_default_override", text)

    def test_openai_metadata_invokes_skill(self):
        text = (SKILL_ROOT / "agents" / "openai.yaml").read_text(encoding="utf-8")
        self.assertIn('display_name: "Project Handoff Controller"', text)
        self.assertIn("$project-handoff", text)
        self.assertIn("complete portable handoff", text)
        self.assertIn("visible Codex tasks", text)
        self.assertIn("never substitute subagents", text)
        self.assertIn("diagnose without silent fallback", text)

    def test_public_package_validator_passes(self):
        script = SKILL_ROOT / "scripts" / "validate_package.py"
        self.assertTrue(os.access(script, os.X_OK))
        proc = subprocess.run(
            [sys.executable, "-B", str(script), str(SKILL_ROOT)],
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        result = json.loads(proc.stdout)
        self.assertEqual("validated", result["status"])
        self.assertEqual("project-handoff", result["package"])

    def test_natural_language_routing_cases_preserve_field_authority(self):
        cases = json.loads(
            (TEST_ROOT / "routing-cases.json").read_text(encoding="utf-8")
        )
        self.assertEqual(len(cases), len({case["id"] for case in cases}))

        allowed = {
            ("gpt-6.2-astra", "ultra", "visible_thread"),
            ("gpt-6.2-sol", "ultra", "visible_thread"),
            ("gpt-6-luna", "max", "visible_thread"),
        }

        for case in cases:
            if "error_contains" in case["expected"]:
                with self.assertRaisesRegex(ValueError, case["expected"]["error_contains"]):
                    resolve_request_case(case["request"], case.get("context"))
                continue
            actual = resolve_request_case(case["request"], case.get("context"))
            expected = case["expected"]
            self.assertEqual(
                expected,
                {key: actual.get(key) for key in expected},
                case["id"],
            )
            if expected.get("mode") == "complete_handoff":
                self.assertEqual("portable_prompt_or_file", actual["surface"])
                continue
            if "sequence" in expected:
                self.assertEqual("visible_thread_pipeline", actual["surface"])
                self.assertEqual("explicit_auto", actual["model_basis"])
                self.assertEqual("explicit_auto", actual["reasoning_basis"])
                self.assertEqual(
                    [
                        {"model": "gpt-6.2-astra", "reasoning": "ultra"},
                        {"model": "gpt-6.2-sol", "reasoning": "ultra"},
                    ],
                    actual["sequence"],
                )
                continue

            if expected.get("requested_route") == "platform-default":
                self.assertIsNone(actual["model"])
                self.assertIsNone(actual["reasoning"])
                self.assertEqual("platform_default", actual["model_basis"])
                self.assertEqual("platform_default", actual["reasoning_basis"])
                self.assertEqual({}, actual["create_thread_arguments"])
                continue

            if "create_thread_arguments" in expected:
                arguments = actual["create_thread_arguments"]
                if actual["model_basis"] == "platform_default":
                    self.assertNotIn("model", arguments)
                if actual["reasoning_basis"] == "platform_default":
                    self.assertNotIn("thinking", arguments)
                for axis in ("model", "reasoning"):
                    authority = actual["requested_axes"][axis]
                    self.assertEqual(actual[f"{axis}_basis"], authority["basis"])
                    self.assertEqual(actual[axis], authority["effective"])
                continue

            contract = (
                actual["model"],
                actual["reasoning"],
                actual["surface"],
            )
            self.assertIn(contract, allowed)
            self.assertIn("模型和推理都自动选", case["request"])
            self.assertEqual("explicit_auto", actual["model_basis"])
            self.assertEqual("explicit_auto", actual["reasoning_basis"])

        large_case = next(
            case for case in cases
            if case["id"] == "sol-ultra-controller-development"
        )
        self.assertEqual(
            {
                "controller_model": "gpt-6.1-sol",
                "controller_reasoning": "ultra",
                "project_scale": "super-large",
                "lane_difficulty": "high",
            },
            large_case["context"],
        )

        alias_case = next(
            case for case in cases if case["id"] == "explicit-sol-ultra-alias"
        )["expected"]
        self.assertEqual("explicit_skill_route", alias_case["model_basis"])
        self.assertEqual("explicit_skill_route", alias_case["reasoning_basis"])

        auto_case = next(
            case for case in cases if case["id"] == "explicit-auto-route"
        )["expected"]
        self.assertEqual("explicit_auto", auto_case["model_basis"])
        self.assertEqual("explicit_auto", auto_case["reasoning_basis"])

        for case in cases:
            if "error_contains" in case["expected"]:
                with self.assertRaisesRegex(ValueError, case["expected"]["error_contains"]):
                    resolve_request_case(case["request"], case.get("context"))
                continue
            actual = resolve_request_case(case["request"], case.get("context"))
            if actual.get("model_basis") == "explicit_auto":
                self.assertNotEqual("gpt-5.6-terra", actual.get("model"), case["id"])
                for step in actual.get("sequence", []):
                    self.assertNotEqual("gpt-5.6-terra", step["model"], case["id"])

    def test_partial_auto_and_model_names_do_not_invent_axis_authority(self):
        for name, model in (("Astra", "gpt-6.2-astra"), ("GPT6", "gpt-6-astra")):
            for request in (
                f"创建任务，模型用 {name}，其他用平台默认。",
                f"用 {name} 创建任务。",
                f"使用 {name} 创建任务。",
                f"{name} 创建任务。",
                f"use {name} to create a task.",
            ):
                actual = resolve_request_case(request)
                self.assertEqual({"model": model}, actual["create_thread_arguments"], request)
                self.assertEqual(name.lower(), actual["requested_axes"]["model"]["requested"])
                self.assertEqual(["thinking"], actual["omitted_create_thread_fields"])

        mechanical = resolve_request_case("创建任务，模型自动选，只读检查 manifest 的 SHA。")
        self.assertEqual({"model": "gpt-6-luna"}, mechanical["create_thread_arguments"])
        self.assertEqual(["thinking"], mechanical["omitted_create_thread_fields"])
        with self.assertRaisesRegex(ValueError, "conflicting explicit and auto"):
            resolve_request_case("创建任务，模型用 gpt-5.6-sol，模型自动选。")
        with self.assertRaisesRegex(ValueError, "conflicting explicit and auto"):
            resolve_request_case("创建任务，推理用 high，推理自动选。")
        for unsupported_name in ("Astra2", "Astra-ultra", "GPT6-next"):
            with self.assertRaisesRegex(ValueError, "unrecognized explicit model"):
                resolve_request_case(f"创建任务，模型用 {unsupported_name}。")
        with self.assertRaisesRegex(ValueError, "alias plus separate axis selection"):
            resolve_request_case("用 astra-max 创建任务，推理用 low。")
        with self.assertRaisesRegex(ValueError, "alias plus separate axis selection"):
            resolve_request_case("用 astra-max 创建任务，模型和推理都自动选。")
        with self.assertRaisesRegex(ValueError, "unrecognized explicit reasoning"):
            resolve_request_case("创建任务，推理用 highness。")
        with self.assertRaisesRegex(ValueError, "multiple explicit selections"):
            resolve_request_case("创建任务，模型用 Astra，模型用 gpt-5.6-sol。")

    def test_orchestration_cases_and_validator(self):
        cases = json.loads(
            (TEST_ROOT / "orchestration-cases.json").read_text(encoding="utf-8")
        )
        self.assertEqual(len(cases), len({case["id"] for case in cases}))

        script = SKILL_ROOT / "scripts" / "validate_orchestration_plan.py"
        self.assertTrue(os.access(script, os.X_OK))

        with tempfile.TemporaryDirectory() as temp_dir:
            for case in cases:
                plan_path = Path(temp_dir) / f"{case['id']}.json"
                plan_path.write_text(
                    json.dumps(case["plan"], ensure_ascii=False), encoding="utf-8"
                )
                proc = subprocess.run(
                    [sys.executable, "-B", str(script), str(plan_path), "--format", "json"],
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=10,
                )
                result = json.loads(proc.stdout)
                expected = case["expected"]
                self.assertEqual(expected["valid"], result["valid"], case["id"])
                self.assertEqual(0 if expected["valid"] else 2, proc.returncode)
                if expected["valid"]:
                    self.assertEqual(
                        expected["ready_groups"], result["ready_groups"], case["id"]
                    )
                else:
                    self.assertTrue(
                        any(
                            expected["error_contains"] in error
                            for error in result["errors"]
                        ),
                        f"{case['id']}: {result['errors']}",
                    )

        partial_route = next(
            case for case in cases if case["id"] == "final-integration-lane"
        )["plan"]["lanes"][0]["route"]
        self.assertEqual("explicit_user", partial_route["model_basis"])
        self.assertEqual("explicit_user", partial_route["reasoning_basis"])

    def test_plan_compares_mixed_scopes_against_declared_root(self):
        fixture = json.loads((TEST_ROOT / "orchestration-cases.json").read_text())[0]["plan"]
        for root, absolute in (
            ("/mnt/run", "/mnt/run/reports/item.md"),
            ("C:/Run", r"c:\run\Reports\Item.md"),
            (r"\\server\share\run", "//SERVER/share/run/Reports/Item.md"),
        ):
            with self.subTest(root=root):
                plan = copy.deepcopy(fixture)
                writer, other = plan["lanes"]
                writer["write_paths"] = ["reports/item.md"]
                other["write_paths"] = [absolute]
                unbound = validate_plan(plan)
                self.assertFalse(unbound["valid"])
                self.assertIn("project_root", " ".join(unbound["errors"]))
                self.assertEqual([], unbound["ready_groups"])

                plan["project_root"] = root
                same_file = validate_plan(plan)
                self.assertEqual(["write/write"], [c["kind"] for c in same_file["resource_conflicts"]])
                self.assertFalse(same_file["valid"])
                self.assertEqual([], same_file["ready_groups"])

                writer["write_paths"] = ["temp/../reports"]
                other["read_paths"] = [absolute]
                other["write_paths"] = ["summary.md"]
                self.assertFalse(validate_plan(plan)["valid"])
                other["depends_on"] = [writer["id"]]
                serial = validate_plan(plan)
                self.assertTrue(serial["valid"], serial)
                self.assertEqual([[writer["id"]], [other["id"]]], serial["ready_groups"])
                self.assertEqual(["write/read"], [c["kind"] for c in serial["resource_conflicts"]])

                other["depends_on"] = []
                writer["write_paths"] = ["reports-old"]
                separate = validate_plan(plan)
                self.assertTrue(separate["valid"], separate)
                self.assertEqual([], separate["resource_conflicts"])

        plan = copy.deepcopy(fixture)
        for lane in plan["lanes"]:
            lane["read_paths"] = ["/mnt/run/shared"]
            lane["write_paths"] = ["/mnt/run/" + lane["id"]]
        self.assertTrue(validate_plan(plan)["valid"])
        for root in (None, "relative", "C:folder", "/run/*", 10):
            with self.subTest(invalid_root=root):
                plan["project_root"] = root
                self.assertFalse(validate_plan(plan)["valid"])

    def test_dispatch_route_guard_rejects_route_drift_and_bad_retries(self):
        cases = json.loads(
            (TEST_ROOT / "dispatch-route-cases.json").read_text(encoding="utf-8")
        )
        self.assertEqual(len(cases), len({case["id"] for case in cases}))

        script = SKILL_ROOT / "scripts" / "validate_dispatch_route.py"
        self.assertTrue(os.access(script, os.X_OK))

        with tempfile.TemporaryDirectory() as temp_dir:
            for case in cases:
                attempt_path = Path(temp_dir) / f"{case['id']}.json"
                attempt_path.write_text(
                    json.dumps(case["attempt"], ensure_ascii=False), encoding="utf-8"
                )
                proc = subprocess.run(
                    [sys.executable, "-B", str(script), str(attempt_path), "--format", "json"],
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=10,
                )
                result = json.loads(proc.stdout)
                expected = case["expected"]
                self.assertEqual(expected["valid"], result["valid"], case["id"])
                self.assertRegex(result["attempt_sha256"], r"^[0-9a-f]{64}$")
                self.assertEqual(0 if expected["valid"] else 2, proc.returncode)
                disposition = result["failure_disposition"]
                self.assertEqual(
                    expected["classification"], disposition["classification"], case["id"]
                )
                self.assertEqual(
                    expected["model_unavailable_supported"],
                    disposition["model_unavailable_supported"],
                    case["id"],
                )
                if "create_thread_arguments" in expected:
                    self.assertEqual(
                        expected["create_thread_arguments"],
                        result["route"]["create_thread_arguments"],
                        case["id"],
                    )
                    self.assertEqual(
                        expected["omitted_create_thread_fields"],
                        result["route"]["omitted_create_thread_fields"],
                        case["id"],
                    )
                for field in (
                    "terminal",
                    "next_action",
                    "visible_task_allowed",
                    "same_lane_retry_allowed",
                    "automatic_fallback_allowed",
                    "route_change_requires_new_user_request",
                ):
                    if field in expected:
                        self.assertEqual(
                            expected[field], disposition[field], case["id"]
                        )
                if not expected["valid"]:
                    self.assertTrue(
                        any(
                            expected["error_contains"] in error
                            for error in result["errors"]
                        ),
                        f"{case['id']}: {result['errors']}",
                    )

    def test_visible_task_receipt_guard_binds_attempt_tool_route_and_arguments(self):
        fixture = json.loads(
            (TEST_ROOT / "visible-task-receipt-cases.json").read_text(
                encoding="utf-8"
            )
        )
        attempts = fixture["attempts"]
        cases = fixture["cases"]
        self.assertIn("astra-max", attempts)
        self.assertIn("gpt6-model-only", attempts)
        self.assertEqual(len(cases), len({case["id"] for case in cases}))

        script = SKILL_ROOT / "scripts" / "validate_visible_task_receipt.py"
        self.assertTrue(os.access(script, os.X_OK))

        with tempfile.TemporaryDirectory() as temp_dir:
            for case in cases:
                attempt = attempts[case["attempt"]]
                attempt_path = Path(temp_dir) / f"{case['id']}-attempt.json"
                attempt_path.write_text(
                    json.dumps(attempt, ensure_ascii=False), encoding="utf-8"
                )
                receipt = copy.deepcopy(case["receipt"])
                if receipt["dispatch_attempt_sha256"] == "$ATTEMPT_SHA256":
                    canonical_attempt = json.dumps(
                        attempt,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                    receipt["dispatch_attempt_sha256"] = hashlib.sha256(
                        canonical_attempt
                    ).hexdigest()
                receipt_path = Path(temp_dir) / f"{case['id']}.json"
                receipt_path.write_text(
                    json.dumps(receipt, ensure_ascii=False), encoding="utf-8"
                )
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        str(script),
                        str(receipt_path),
                        "--dispatch-attempt",
                        str(attempt_path),
                        "--format",
                        "json",
                    ],
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=10,
                )
                result = json.loads(proc.stdout)
                expected = case["expected"]
                self.assertEqual(expected["valid"], result["valid"], case["id"])
                self.assertEqual(
                    expected["classification"], result["classification"], case["id"]
                )
                self.assertEqual(
                    expected["registerable"], result["registerable"], case["id"]
                )
                self.assertEqual(0 if expected["valid"] else 2, proc.returncode)
                if not expected["valid"]:
                    self.assertTrue(
                        any(
                            expected["error_contains"] in error
                            for error in result["errors"]
                        ),
                        f"{case['id']}: {result['errors']}",
                    )

            attempt = attempts["sol-max"]
            attempt_path = Path(temp_dir) / "invalid-root-attempt.json"
            attempt_path.write_text(
                json.dumps(attempt, ensure_ascii=False), encoding="utf-8"
            )
            invalid_root_path = Path(temp_dir) / "invalid-root.json"
            invalid_root_path.write_text("[]", encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(script),
                    str(invalid_root_path),
                    "--dispatch-attempt",
                    str(attempt_path),
                    "--format",
                    "json",
                ],
                text=True,
                capture_output=True,
                check=False,
                timeout=10,
            )
            result = json.loads(proc.stdout)
            self.assertFalse(result["valid"])
            self.assertEqual("invalid_visible_task_evidence", result["classification"])
            self.assertFalse(result["registerable"])

    def test_orchestration_reference_closes_control_lifecycle(self):
        text = (
            SKILL_ROOT / "references" / "orchestration-control.md"
        ).read_text(encoding="utf-8")
        for required in (
            "dependency graph",
            "controller/plan.json",
            "controller/thread-registry.md",
            "controller/status.md",
            "controller/router-log.jsonl",
            "integration owner",
            "succeeded_pending_integration",
            "Retry rules",
            "Abort rules",
            "Archive rules",
            "Creating many tasks",
        ):
            self.assertIn(required, text)

    def test_model_routing_preserves_explicit_fields_independently(self):
        text = (
            SKILL_ROOT / "references" / "model-routing.md"
        ).read_text(encoding="utf-8")
        self.assertIn("Resolve `model` and `reasoning` independently", text)
        self.assertIn("model_basis: explicit_user", text)
        self.assertIn("reasoning_basis: explicit_user", text)
        self.assertIn("explicit_skill_route", text)
        self.assertIn("explicit_auto", text)
        self.assertIn("platform_default", text)
        self.assertIn("silent_default_override", text)
        self.assertIn("create_thread_arguments", text)
        self.assertIn("requested_axes", text)
        self.assertIn("requested_model", text)
        self.assertIn("requested_reasoning", text)
        self.assertIn("attempt_sha256", text)
        self.assertIn("dispatch the full ready, conflict-free wave", text)
        self.assertIn("capability is not route authority", text)
        self.assertIn("luna-max", text)

    def test_thread_dispatch_has_sync_abort_and_archive_contracts(self):
        text = (
            SKILL_ROOT / "references" / "thread-dispatch.md"
        ).read_text(encoding="utf-8")
        for required in (
            "direct user-to-worker intervention",
            "set_thread_archived",
            "marking the old task superseded",
            "On abort",
            "integration owner",
            "unsupported_parameter",
            "must not be retried",
            "validate_visible_task_receipt.py",
            "collaboration.spawn_agent",
            "platform_default",
            "create_thread_arguments",
            "dispatch_attempt_sha256",
            "actual_create_thread_arguments",
        ):
            self.assertIn(required, text)

    def test_internal_prompt_uses_flat_sections_in_order(self):
        text = (
            TEST_ROOT / "fixtures" / "internal-handoff-prompt.txt"
        ).read_text(encoding="utf-8")
        required_sections = [
            "Background:",
            "Materials:",
            "Constraints:",
            "Tools:",
            "Task:",
            "Output format:",
            "Success criteria:",
            "Progress state:",
        ]
        positions = [text.index(section) for section in required_sections]
        self.assertEqual(sorted(positions), positions)
        self.assertLess(text.index("Materials:"), text.index("Task:"))
        self.assertIn("NEEDS_CONTEXT", text)
        self.assertIn("Run id / lane id:", text)
        self.assertIn("Write scope:", text)
        self.assertIn("integration owner", text)
        self.assertIn("Task creation or multi-Agent use alone is not success", text)

    def test_complete_handoff_scaffold_remains_runnable(self):
        script = SKILL_ROOT / "scripts" / "make_handoff.py"
        proc = subprocess.run(
            [sys.executable, "-B", str(script), "--cwd", str(WORKSPACE_ROOT)],
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=True,
            timeout=10,
        )
        self.assertIn(f"cwd: {WORKSPACE_ROOT}", proc.stdout)
        self.assertIn("## 风险/需复核", proc.stdout)
        self.assertIn("# Complete Project Handoff", proc.stdout)
        self.assertIn("## 交接类型与接收方", proc.stdout)
        self.assertIn("## 任务图、路由与负责人", proc.stdout)
        self.assertIn("## 验证与集成状态", proc.stdout)
        self.assertIn("## 失败、重试、中止与归档", proc.stdout)
        self.assertIn("## 接收 Agent 第一动作", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
