#!/usr/bin/env python3
"""Run one explicitly selected Antigravity CLI turn over ACP v1."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import queue
import shutil
import subprocess
import tempfile
import threading
import time


DEFAULT_MODEL = "gemini-4-neon"
DEFAULT_EFFORT = "xhigh"


class AcpError(Exception):
    def __init__(self, message, *, code=None):
        super().__init__(message)
        self.code = code


class AcpClient:
    def __init__(self, process, timeout):
        self.process = process
        self.deadline = time.monotonic() + timeout
        self.inbox = queue.Queue()
        self.request_id = 0
        self.session_id = None
        self.text_chunks = []
        self.cancelled_permissions = 0
        self.prompt_submitted = False
        self.write_abandoned = False
        self.active_prompt = False
        self.config = None
        self.reader = threading.Thread(target=self.read_stdout, daemon=True)
        self.reader.start()

    def read_stdout(self):
        try:
            with self.process.stdout as stdout:
                for line in stdout:
                    self.inbox.put(line)
        except (OSError, UnicodeError) as exc:
            self.inbox.put(exc)
        finally:
            self.inbox.put(None)

    def send(self, message, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AcpError("Timed out before writing to ACP stdin")
        outcome = queue.Queue()

        def write():
            error = None
            try:
                self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
                self.process.stdin.flush()
            except (OSError, ValueError) as exc:
                error = exc
            finally:
                if self.write_abandoned:
                    try:
                        self.process.stdin.close()
                    except OSError:
                        pass
            outcome.put(error)

        try:
            threading.Thread(target=write, daemon=True).start()
            error = outcome.get(timeout=remaining)
        except queue.Empty:
            self.write_abandoned = True
            raise AcpError("Timed out writing to ACP stdin") from None
        except KeyboardInterrupt:
            self.write_abandoned = True
            raise
        if error is not None:
            raise AcpError("ACP stdin closed before the message was written") from error

    def cancel_prompt(self, deadline):
        self.send({"method": "session/cancel", "params": {"sessionId": self.session_id}}, deadline)

    def handle_agent_message(self, message, deadline):
        method = message["method"]
        params = message.get("params", {})
        if "id" in message:
            reply = {"id": message["id"]}
            if method == "session/request_permission":
                self.cancelled_permissions += 1
                reply["result"] = {"outcome": {"outcome": "cancelled"}}
                self.send(reply, deadline)
                if self.active_prompt:
                    self.cancel_prompt(deadline)
                raise AcpError("ACP permission request cancelled by the noninteractive client")
            reply["error"] = {"code": -32601, "message": "ACP client capability not available"}
            self.send(reply, deadline)
            return
        if method != "session/update" or params.get("sessionId") != self.session_id:
            return
        update = params.get("update", {})
        if update.get("sessionUpdate") == "config_option_update" and self.active_prompt:
            self.config = update
        if update.get("sessionUpdate") == "agent_message_chunk" and self.active_prompt:
            content = update.get("content", {})
            if content.get("type") == "text" and isinstance(content.get("text"), str):
                self.text_chunks.append(content["text"])

    def call(self, method, params, *, cleanup=False):
        self.request_id += 1
        request_id = self.request_id
        deadline = time.monotonic() + 5 if cleanup else self.deadline
        if time.monotonic() >= deadline:
            raise AcpError("Timed out before " + method)
        self.send({"id": request_id, "method": method, "params": params}, deadline)
        if method == "session/prompt":
            self.prompt_submitted = True
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AcpError("Timed out waiting for " + method)
            try:
                line = self.inbox.get(timeout=remaining)
            except queue.Empty:
                raise AcpError("Timed out waiting for " + method) from None
            if line is None or isinstance(line, Exception):
                raise AcpError("ACP stdout closed or could not be decoded")
            try:
                message = json.loads(line)
            except ValueError:
                raise AcpError("Antigravity returned an invalid JSON-RPC message") from None
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise AcpError("Antigravity returned an invalid JSON-RPC envelope")
            if isinstance(message.get("method"), str):
                self.handle_agent_message(message, deadline)
                continue
            if message.get("id") != request_id:
                continue
            error = message.get("error")
            if isinstance(error, dict):
                code = error.get("code")
                description = "Antigravity authentication required" if code == -32000 else "Antigravity rejected " + method
                raise AcpError(description, code=code)
            result = message.get("result")
            if not isinstance(result, dict):
                raise AcpError("Antigravity returned an invalid result for " + method)
            return result


def config_option(state, category):
    options = state.get("configOptions")
    if not isinstance(options, list):
        raise AcpError("Antigravity did not return ACP configOptions")
    matches = [
        item for item in options
        if isinstance(item, dict) and item.get("category") == category and item.get("type") == "select"
    ]
    if len(matches) != 1 or not isinstance(matches[0].get("id"), str) or not matches[0]["id"]:
        raise AcpError("Antigravity did not expose a unique ACP selector for " + category)
    return matches[0]


def permitted_values(options):
    for option in options:
        if not isinstance(option, dict):
            continue
        if isinstance(option.get("value"), str):
            yield option["value"]
        elif isinstance(option.get("options"), list):
            yield from permitted_values(option["options"])


def set_option(client, state, category, value):
    option = config_option(state, category)
    choices = option.get("options")
    if not isinstance(choices, list) or value not in set(permitted_values(choices)):
        raise AcpError("Antigravity does not offer the requested " + category + " value: " + value)
    if option.get("currentValue") != value:
        state = client.call(
            "session/set_config_option",
            {"sessionId": client.session_id, "configId": option["id"], "value": value},
        )
    if config_option(state, category).get("currentValue") != value:
        raise AcpError("Antigravity did not confirm the requested " + category + " value: " + value)
    return state


def verify_route(state, model, effort, report):
    report["model"] = config_option(state, "model").get("currentValue")
    report["effort"] = config_option(state, "thought_level").get("currentValue")
    if (report["model"], report["effort"]) != (model, effort):
        raise AcpError("Antigravity reported a different model or reasoning effort")


def safe_mode(state):
    mode = config_option(state, "mode").get("currentValue")
    if mode not in {"default", "plan"}:
        raise AcpError("ACP execution needs an Antigravity session in default or plan mode")
    return mode


def finish_process(process, *, write_abandoned=False):
    # A stalled writer may still hold the stdin lock if a descendant inherited
    # the pipe. Only terminate the direct ACP process and leave that pipe to its owner.
    if not write_abandoned:
        try:
            process.stdin.close()
        except OSError:
            pass
    if process.poll() is not None:
        return
    if not write_abandoned:
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        else:
            return
    process.terminate()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=2)


def run(command, args, prompt):
    report = {
        "status": "failed",
        "phase": "launch",
        "surface": "agy_acp",
        "agent": None,
        "protocol_version": None,
        "session_id": None,
        "model": None,
        "effort": None,
        "stop_reason": None,
        "result_text": "",
        "prompt_attempted": False,
        "prompt_submitted": False,
        "session_closed": False,
        "cancelled_permissions": 0,
    }
    with tempfile.TemporaryDirectory(prefix="project-handoff-agy-") as logs:
        argv = [
            *command, "acp", "--stdio", "--sandbox", "--disable-telemetry",
            "--log-file", str(Path(logs) / "agy.log"),
            "--cli_log_file", str(Path(logs) / "cli.log"),
        ]
        try:
            process = subprocess.Popen(
                argv, cwd=args.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, encoding="utf-8",
            )
        except OSError as exc:
            report["error"] = str(exc)
            return report
        client = AcpClient(process, args.timeout)
        supports_close = False
        try:
            report["phase"] = "initialize"
            info = client.call("initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "project-handoff", "version": "1.0.0"},
            })
            report["agent"] = info.get("agentInfo")
            report["protocol_version"] = info.get("protocolVersion")
            if report["protocol_version"] != 1:
                raise AcpError("Antigravity did not negotiate ACP protocol version 1")
            if not isinstance(report["agent"], dict) or report["agent"].get("name") != "Antigravity ACP Server":
                raise AcpError("Unexpected ACP server identity")
            supports_close = "close" in info.get("agentCapabilities", {}).get("sessionCapabilities", {})
            if not supports_close:
                raise AcpError("Antigravity did not advertise ACP session close")
            report["phase"] = "session/new"
            state = client.call("session/new", {"cwd": str(args.cwd), "mcpServers": []})
            session_id = state.get("sessionId")
            if not isinstance(session_id, str) or not session_id:
                raise AcpError("Antigravity returned no ACP session ID")
            client.session_id = report["session_id"] = session_id
            report["phase"] = "configure_model"
            state = set_option(client, state, "model", args.model)
            report["phase"] = "configure_effort"
            state = set_option(client, state, "thought_level", args.effort)
            verify_route(state, args.model, args.effort, report)
            if prompt is not None:
                report["phase"] = "check_mode"
                report["mode"] = safe_mode(state)
                report["phase"] = "session/prompt"
                client.active_prompt = True
                report["prompt_attempted"] = True
                client.config = state
                response = client.call("session/prompt", {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": prompt}],
                })
                client.active_prompt = False
                report["stop_reason"] = response.get("stopReason")
                verify_route(client.config, args.model, args.effort, report)
                report["mode"] = safe_mode(client.config)
                if report["stop_reason"] != "end_turn":
                    raise AcpError("Antigravity did not finish with stopReason=end_turn")
            report["status"] = "probed" if prompt is None else "completed"
        except (AcpError, OSError, KeyboardInterrupt) as exc:
            report["error"] = str(exc) or type(exc).__name__
            if isinstance(exc, AcpError) and exc.code is not None:
                report["rpc_error_code"] = exc.code
        finally:
            try:
                if client.session_id and supports_close and not client.write_abandoned:
                    client.active_prompt = False
                    client.call("session/close", {"sessionId": client.session_id}, cleanup=True)
                    report["session_closed"] = True
            except (AcpError, OSError, KeyboardInterrupt) as exc:
                report["cleanup_error"] = str(exc) or type(exc).__name__
            finally:
                try:
                    finish_process(process, write_abandoned=client.write_abandoned)
                    # The reader closes stdout once its own read returns. A descendant
                    # may delay EOF after the direct process exits.
                    client.reader.join(timeout=1)
                except (OSError, subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
                    report.setdefault("cleanup_error", str(exc) or type(exc).__name__)
            report["cancelled_permissions"] = client.cancelled_permissions
            report["prompt_submitted"] = client.prompt_submitted
            report["result_text"] = "".join(client.text_chunks)
    if "cleanup_error" in report and report["status"] != "failed":
        report["status"] = "failed"
        report["phase"] = "cleanup_process" if report["session_closed"] else "session/close"
    elif report["status"] != "failed":
        report["phase"] = "complete"
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cwd", type=Path, required=True, help="absolute working directory for the ACP session")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--probe", action="store_true", help="verify session configuration without sending a prompt")
    action.add_argument("--prompt-file", type=Path, help="UTF-8 prompt for one explicitly authorized ACP turn")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="model value advertised by the ACP session")
    parser.add_argument("--effort", default=DEFAULT_EFFORT, help="thought level advertised by the ACP session")
    parser.add_argument("--agy", default="agy", help="Antigravity CLI executable (defaults to agy on PATH)")
    parser.add_argument("--timeout", type=float, default=120, help="overall timeout in seconds before bounded cleanup")
    args = parser.parse_args()
    if not args.cwd.is_absolute() or not args.cwd.is_dir():
        parser.error("--cwd must be an existing absolute directory")
    args.cwd = args.cwd.resolve()
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be a finite positive number")
    command = shutil.which(args.agy)
    if not command:
        parser.error("Antigravity CLI executable was not found: " + args.agy)
    prompt = None
    if args.prompt_file is not None:
        try:
            prompt = args.prompt_file.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            parser.error("cannot read --prompt-file: " + str(exc))
        if not prompt.strip():
            parser.error("--prompt-file must contain a prompt")
    report = run([str(Path(command).resolve())], args, prompt)
    print(json.dumps(report))
    return 1 if report["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
