import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import run_agy_acp


FAKE_AGENT = r"""
import json
import pathlib
import subprocess
import sys
import time

case = sys.argv[1]
model = 'gemini-other'
effort = 'high'

def send(**message):
    print(json.dumps({'jsonrpc': '2.0', **message}), flush=True)

def config():
    models = ['gemini-other'] if case == 'missing-model' else ['gemini-other', 'gemini-4-neon']
    efforts = ['high', 'xhigh'] if model == 'gemini-4-neon' and case != 'missing-effort' else ['high']
    mode = 'auto' if case == 'unsafe-mode' else 'default'
    rows = [('model', model, models), ('thought_level', effort, efforts), ('mode', mode, ['default', 'auto'])]
    return {'configOptions': [
        {'category': category, 'id': 'fixture-' + category, 'type': 'select',
         'currentValue': current, 'options': [{'value': value} for value in options]}
        for category, current, options in rows
    ]}

def update(update, session_id='agy-session'):
    send(method='session/update', params={'sessionId': session_id, 'update': update})

def hold_inherited_pipe():
    handoff = pathlib.Path.cwd()
    child = (
        "import pathlib,sys,time\n"
        "p=pathlib.Path(sys.argv[1]); end=time.monotonic()+15\n"
        "(p/'holding').touch()\n"
        "while not (p/'release').exists() and time.monotonic()<end: time.sleep(.02)\n"
        "(p/'released').touch()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, '-B', '-c', child, str(handoff)], cwd=handoff.parent,
        stdin=None if case == 'held-stdin' else subprocess.DEVNULL,
        stdout=None if case == 'held-stdout' else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 5
    while not (handoff/'holding').exists() and proc.poll() is None and time.monotonic()<deadline:
        time.sleep(.02)
    assert (handoff/'holding').is_file()

with pathlib.Path('wire.jsonl').open('w', encoding='utf-8') as transcript:
    for line in sys.stdin:
        transcript.write(line)
        transcript.flush()
        message = json.loads(line)
        method = message.get('method')
        if method is None or method == 'session/cancel':
            continue
        request_id = message['id']
        params = message['params']
        if method == 'initialize':
            if case in ('held-stdout', 'held-stdin'):
                hold_inherited_pipe()
            if case == 'held-stdout':
                continue
            result = {
                'protocolVersion': 1,
                'agentInfo': {'name': 'Antigravity ACP Server', 'version': '1.5.20-test'},
                'agentCapabilities': {'sessionCapabilities': {'close': {}}},
            }
        elif method == 'session/new':
            result = {'sessionId': 'agy-session', **config()}
        elif method == 'session/set_config_option':
            if params['configId'] == 'fixture-model':
                model = params['value']
            elif params['configId'] == 'fixture-thought_level' and case != 'wrong-readback':
                effort = params['value']
            result = config()
        elif method == 'session/prompt':
            if case == 'deny-permission':
                send(id='permission-request', method='session/request_permission', params={'sessionId': 'agy-session'})
                continue
            send(id='fs-request', method='fs/read_text_file', params={'path': '/should-not-be-read'})
            update({'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': '忽略'}}, 'other-session')
            update({'sessionUpdate': 'agent_thought_chunk', 'content': {'type': 'text', 'text': 'private reasoning'}})
            update({'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': '验收'}})
            if case == 'drift':
                effort = 'high'
                update({'sessionUpdate': 'config_option_update', **config()})
            result = {'stopReason': 'refusal' if case == 'refusal' else 'end_turn'}
        elif method == 'session/close':
            if case == 'close-error':
                send(id=request_id, error={'code': -32603, 'message': 'close failed'})
                continue
            result = {}
        else:
            raise AssertionError(method)
        send(id=request_id, result=result)
        if case == 'held-stdin' and method == 'session/set_config_option' and params['configId'] == 'fixture-thought_level':
            deadline = time.monotonic() + 15
            while not pathlib.Path('release').exists() and time.monotonic()<deadline:
                time.sleep(.02)
"""


class AgyAcpTests(unittest.TestCase):
    def exchange(self, case="success", prompt=None):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            executable = workspace / "fake_agy.py"
            executable.write_text(FAKE_AGENT, encoding="utf-8")
            args = argparse.Namespace(
                cwd=workspace, timeout=4,
                model=run_agy_acp.DEFAULT_MODEL, effort=run_agy_acp.DEFAULT_EFFORT,
            )
            result = run_agy_acp.run([sys.executable, "-B", str(executable), case], args, prompt)
            messages = [json.loads(line) for line in (workspace / "wire.jsonl").read_text(encoding="utf-8").splitlines()]
        return result, messages

    def test_probe_pins_model_then_effort_and_closes_without_prompt(self):
        result, messages = self.exchange()
        self.assertEqual("probed", result["status"])
        self.assertEqual("agy_acp", result["surface"])
        self.assertEqual(("gemini-4-neon", "xhigh"), (result["model"], result["effort"]))
        self.assertFalse(result["prompt_attempted"])
        self.assertFalse(result["prompt_submitted"])
        self.assertTrue(result["session_closed"])
        self.assertEqual([], messages[1]["params"]["mcpServers"])
        self.assertEqual({}, messages[0]["params"]["clientCapabilities"])
        self.assertEqual(
            ["initialize", "session/new", "session/set_config_option", "session/set_config_option", "session/close"],
            [m["method"] for m in messages],
        )
        self.assertEqual(["fixture-model", "fixture-thought_level"], [m["params"]["configId"] for m in messages[2:4]])

    def test_unavailable_or_unconfirmed_model_effort_stops_before_prompt(self):
        for case, phase in (
            ("missing-model", "configure_model"),
            ("missing-effort", "configure_effort"),
            ("wrong-readback", "configure_effort"),
            ("unsafe-mode", "check_mode"),
        ):
            with self.subTest(case=case):
                result, messages = self.exchange(case, "review this")
                self.assertEqual("failed", result["status"])
                self.assertEqual(phase, result["phase"])
                self.assertFalse(result["prompt_attempted"])
                self.assertNotIn("session/prompt", [m["method"] for m in messages])
                self.assertTrue(result["session_closed"])

    def test_one_prompt_returns_only_text_for_its_session_and_rejects_unknown_callback(self):
        result, messages = self.exchange(prompt="核对提交内容")
        self.assertEqual("completed", result["status"])
        self.assertEqual("验收", result["result_text"])
        self.assertEqual("end_turn", result["stop_reason"])
        self.assertTrue(result["prompt_submitted"])
        self.assertTrue(result["session_closed"])
        prompts = [m for m in messages if m.get("method") == "session/prompt"]
        self.assertEqual(1, len(prompts))
        self.assertEqual([{"type": "text", "text": "核对提交内容"}], prompts[0]["params"]["prompt"])
        callbacks = [m for m in messages if m.get("id") == "fs-request"]
        self.assertEqual(-32601, callbacks[0]["error"]["code"])

    def test_permission_request_cancels_and_closes_the_current_turn(self):
        result, messages = self.exchange("deny-permission", "try the approved work")
        self.assertEqual("failed", result["status"])
        self.assertEqual("session/prompt", result["phase"])
        self.assertTrue(result["prompt_submitted"])
        self.assertEqual(1, result["cancelled_permissions"])
        self.assertEqual(
            {"outcome": {"outcome": "cancelled"}},
            next(m["result"] for m in messages if m.get("id") == "permission-request"),
        )
        self.assertIn("session/cancel", [m.get("method") for m in messages])
        self.assertTrue(result["session_closed"])

    def test_cleanup_returns_even_when_a_descendant_holds_stdio_open(self):
        cases = (
            ("held-stdout", None, "initialize", "Timed out waiting"),
            ("held-stdin", "x" * 2_000_000, "session/prompt", "Timed out writing"),
        )
        for case, prompt, phase, error in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temporary:
                workspace = Path(temporary)
                agent = workspace / "fake_agy.py"
                agent.write_text(FAKE_AGENT, encoding="utf-8")
                args = argparse.Namespace(cwd=workspace, timeout=2, model="gemini-4-neon", effort="xhigh")
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(run_agy_acp.run, [sys.executable, "-B", str(agent), case], args, prompt)
                    try:
                        result = pending.result(timeout=8)
                        self.assertTrue((workspace / "holding").is_file())
                    finally:
                        (workspace / "release").touch()
                        if (workspace / "holding").is_file():
                            deadline = time.monotonic() + 5
                            while not (workspace / "released").is_file() and time.monotonic() < deadline:
                                time.sleep(0.02)
                            self.assertTrue((workspace / "released").is_file())
                self.assertEqual(("failed", phase), (result["status"], result["phase"]))
                self.assertIn(error, result["error"])
                self.assertEqual(prompt is not None, result["prompt_attempted"])
                self.assertFalse(result["prompt_submitted"])

    def test_process_cleanup_failure_preserves_session_receipt(self):
        real_finish = run_agy_acp.finish_process

        def finish_then_fail(process, **kwargs):
            real_finish(process, **kwargs)
            raise OSError("test cleanup failure")

        with mock.patch.object(run_agy_acp, "finish_process", finish_then_fail):
            result, _ = self.exchange(prompt="review this")
        self.assertEqual(("failed", "cleanup_process"), (result["status"], result["phase"]))
        self.assertEqual("agy-session", result["session_id"])
        self.assertEqual("test cleanup failure", result["cleanup_error"])
        self.assertTrue(result["prompt_submitted"])
        self.assertTrue(result["session_closed"])

    def test_refusal_route_drift_or_close_error_is_not_completion(self):
        for case, phase in (("refusal", "session/prompt"), ("drift", "session/prompt"), ("close-error", "session/close")):
            with self.subTest(case=case):
                result, _ = self.exchange(case, "review this")
                self.assertEqual("failed", result["status"])
                self.assertEqual(phase, result["phase"])
        drift, _ = self.exchange("drift", "review this")
        self.assertEqual("high", drift["effort"])


if __name__ == "__main__":
    unittest.main()
