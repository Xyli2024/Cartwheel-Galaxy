# Changelog

## Unreleased

- Docs: Gemini through the Antigravity CLI can also be the lead; Antigravity loads skills from `~/.agents/skills`. The architecture diagram lists Gemini as a lead and names the worker types.
- Docs: Gemini review runs are protected by denied write, command, and MCP permissions (Antigravity ignores plan mode while slash commands are disabled).

## 0.2.0

- **Gemini worker.** `gemini` is a built-in worker that runs through the Antigravity CLI (`agy`) and its signed-in subscription. Review runs are denied write, command, and MCP permissions; `--write` runs are sandboxed to `--cwd`. Gemini API keys are stripped from its environment so subscription work is not billed to an API key.
- **Separate accounts.** `agent add NAME --type codex|claude --home DIR` registers another signed-in Codex or Claude account (for example an institution-provided plan) with its own `CODEX_HOME` or `CLAUDE_CONFIG_DIR`.
- **Model and effort routing.** CLI profiles can store a default `--model` and `--effort`; `run --model/--effort`, split-plan `model`/`effort` fields, and discussion `--model NAME=ID` / `--effort NAME=LEVEL` override them per task. Gemini's `auto` picks the newest listed family. Results report the model and effort used.
- **`agent models NAME`** lists the models a Gemini account, Ollama server, or OpenAI-compatible endpoint offers.
- **Read-only file access for API workers.** `--allow-path` gives API models list, read, and search tools limited to the shared paths, excluding credential and agent-configuration files.
- **Run history.** Results carry a `session` ID; `history` and `history --session ID` replay runs, splits, and discussions from local state. `CARTWHEEL_HISTORY=0` disables recording.
- **Status.** `status --check-login` reports whether each Codex profile is signed in.
- CLI workers are told their workspace boundary and not to send messages, enable paid services, or delegate further unless the task says so. Gemini failures no longer surface raw sign-in diagnostics.

## 0.1.0

- First release: Codex CLI and Claude Code workers, OpenAI-compatible API and Ollama profiles, handoff, split, and discuss modes, scoped memory, and detached runs.
