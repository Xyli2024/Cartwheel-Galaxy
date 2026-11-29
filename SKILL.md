---
name: cartwheel
description: Coordinate Codex CLI, Claude Code, Gemini (Antigravity CLI), compatible LLM APIs, and local Ollama models with focused context, independent work, and attributed discussion. Use when another agent's work or perspective would materially help.
---
# Cartwheel

You are the lead agent in the current conversation. Assign work, supply context, review every contribution, and report the integrated result. Keep the user in the current conversation.

Use the Python script in this skill's `scripts/` directory. Resolve its path from this `SKILL.md`, then run `python3 <skill-dir>/scripts/cartwheel.py`. Check `status` for enabled, ready workers. Do a simple task yourself when a handoff would add no value.

## Set up workers

- `codex`, `claude`, and `gemini` are built-in worker names. `gemini` runs through the Antigravity CLI (`agy`) and its signed-in subscription; Gemini API keys are removed from its environment.
- Register more workers under distinct names with `agent add NAME --type codex|claude|gemini|api|local`. A second Codex or Claude account uses `--home DIR` (its own `CODEX_HOME` or `CLAUDE_CONFIG_DIR`). CLI profiles can carry a default `--model` and `--effort`. API and local profiles need `--model` and the endpoint options in README.md.
- For a hosted API, use `--prompt-key` in a user's terminal or `--key-env VAR`. Never ask the user to paste a key into the chat. `agent disable NAME` temporarily excludes a worker; `agent enable NAME` restores it; `agent remove NAME` deletes a registered profile and its locally stored key.
- `agent models NAME` lists the models a Gemini account, Ollama server, or API endpoint reports. `status --check-login` also asks each Codex profile whether it is signed in. Neither checks remaining quota.
- Sign-in is the user's job, in their own terminal. Never log out, switch accounts, or handle authorization codes for them.

## Choose a mode

- **Handoff:** Write a focused task packet outside the skill directory. Use `run --agent NAME --task-file FILE --cwd PROJECT`. Add `--model ID` or `--effort low|medium|high|xhigh|max` for this run only; `--model auto` picks the newest Gemini family listed for the account. The worker receives that packet plus relevant saved memory.
- **Split:** When the user asks for split mode, accept an agent name and its task/context for each part, across messages if needed. Treat `done` as the signal that the list is complete. Do not ask the user to write JSON. Save each part's context in a task file and run `split --plan FILE --cwd PROJECT`; a part may set `model` and `effort`. In a human terminal, `split --interactive` collects the same entries. Give writable agents separate worktrees or directories.
- **Discuss:** Write one complete shared-context packet. Use `discuss --task-file FILE --cwd PROJECT` for every enabled, ready agent, or add `--agents NAME1,NAME2` for a selected group. Per-agent settings use repeatable `--model NAME=ID` and `--effort NAME=LEVEL`. The second round shares attributed first-round views for critique. Report each agent's substantive view and disagreement before your assessment.

Use `--write` with `run` only when edits are authorized. In a split plan, set `"write": true` for a writable part. API and local workers are text-only; `--allow-path PATH` (inside `--cwd`) gives API workers read-only list, read, and search tools for those paths, excluding credential and agent-configuration files. Selecting a registered API, including through an all-agent discussion, may incur provider charges.

For work that may outlast the host's shell time limit, add `--detach --out /path/to/results.jsonl` and check that file until its final `complete` or `failed` status line appears. `CARTWHEEL_TIMEOUT` controls each worker's time limit. Keep task packets and result files outside a repository when they contain private context. In a sandboxed host, give the command access to its state directory and the network needed by selected workers.

## Carry context forward

- Save only confirmed, reusable facts or decisions with `memory add --title TITLE --file FILE --cwd PROJECT`. Use `--scope global` only for knowledge useful across projects.
- Search with `memory search --query TEXT --cwd PROJECT`; use `memory list` and `memory delete` to maintain notes. Relevant saved entries are attached automatically to worker packets. Add `--no-memory` to a worker command when those notes should not be shared.
- Every result carries a `session` ID. `history` lists recent runs; `history --session ID` replays a whole run, split, or discussion with its task packets. Runs stay in local state; `CARTWHEEL_HISTORY=0` turns recording off.
- Include current instructions, necessary file paths, constraints, and the expected result in each task packet. The worker does not inherit this conversation. Keep credentials and unrelated private files out of packets and memory.

Read each worker's reply, including the `model` and `effort` it reports, and inspect any edits. If a worker fails or reports a quota error, say so and choose another worker or do the work yourself; do not switch to a paid API without the user's agreement. Attribute substantial opinions and disagreements in discussions before giving your assessment. See [README.md](README.md) for installation, plan format, and examples.
