# Antigravity CLI over ACP

Use this route when the user selects `agy` or Antigravity CLI execution. The default pair for this route is Gemini 4 Neon and Extra High, shown as **Extra** in Antigravity and exposed as `xhigh`. Preserve explicit model and effort overrides and confirm the selected pair in the destination session.

## Call the adapter

1. Resolve the installed Antigravity CLI on the executing host. Check `agy --version` and `agy acp --help`. The host needs an account with access to the selected model. For first-time sign-in, follow the official interactive sign-in flow on that host.
2. Bind the working directory to the authorized project checkout or isolated worktree. For a capability check, use an empty temporary directory and run the probe. The probe creates and closes an ACP session and returns its settings without sending a prompt.
3. For execution, prepare the authorized one-lane handoff as a UTF-8 prompt file. Include the scope, readable inputs, writable paths, expected result and validation. Use an isolated checkout and host enforcement when the stated write boundary requires isolation. Any content in the handoff goes to the selected provider.

```bash
python3 -B scripts/run_agy_acp.py --cwd "$task_worktree" --probe
python3 -B scripts/run_agy_acp.py --cwd "$task_worktree" --prompt-file "$task_prompt" --timeout 300
```

Run the script by its absolute package path when working outside the Skill directory. Use `--agy` when the executable is outside the host's PATH. Use `--model` and `--effort` for an explicitly requested pair.

## Protocol and evidence

- The client launches `agy acp` and exchanges newline-delimited JSON-RPC on stdio. It negotiates ACP v1 and creates the session with the exact working directory and an empty `mcpServers` list.
- On `agy` 1.5.20 the ACP configuration exposes separate `model` and `thought_level` options. Select `gemini-4-neon` and `xhigh` with `session/set_config_option` as needed. Require the session's returned values to match before `session/prompt`. The regular CLI alias `gemini-4-neon-xhigh` combines the two values. The ACP server subcommand uses the session options.
- The adapter submits one prompt in the reported `default` or `plan` mode, collects agent text and the final ACP stop reason, and closes the session. For a lane that must write files, confirm the mode allows edits and inspect the resulting files. The adapter cancels interactive permission requests. Use an interactive ACP client if the authorized work needs a permission decision.
- Keep the adapter's JSON with the result. It records the ACP agent, protocol version, session ID, observed model and effort, prompt submission, stop reason and closure. Confirm the actual result and artifacts in the Controller review. An ACP session ID belongs to this CLI route. Visible Codex lanes still require their own `create_thread` receipt.
- On setup failure or a model mismatch, stop before sending the prompt. On timeout or transport loss with `prompt_attempted=true`, retain the session ID and reconcile delivery before another run. A failed flush may leave delivery uncertain even when `prompt_submitted=false`.

In a mixed plan use this route for the default pair. For each explicitly overridden axis, record `explicit_user` and its exact `requested_model` or `requested_reasoning` alongside the effective plan value.

```json
{
  "requested_route": "agy-acp",
  "surface": "agy_acp",
  "model": "gemini-4-neon",
  "reasoning": "xhigh",
  "model_basis": "explicit_skill_route",
  "reasoning_basis": "explicit_skill_route"
}
```

For the formal binding check, use the actual session ID as `execution_id`, `agy acp` as `actual_tool`, and `agy_acp` as `surface`. Use the adapter's configuration readback as `session_settings` evidence for the selected pair. A probe alone establishes capability. Accept a delegated result only after a real prompt submission, its completion and the lane's output checks.

[Antigravity ACP guide](https://antigravity.google/docs/cli/acp/) · [Neon reasoning levels](https://antigravity.google/docs/models?app=antigravity#gemini-4-neon) · [ACP v1 session options](https://agentclientprotocol.com/protocol/v1/session-config-options)
