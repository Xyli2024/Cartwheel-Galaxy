# Cartwheel

**Bring your agents together. Keep project context moving with the work.**

### Sound familiar?

- **Your $20 plan runs out**, while a $100 subscription still has room.
- **One agent gets stuck**, but another might be better suited to the job.
- **Switching agents means starting over**: project background, constraints, and earlier decisions all need explaining again.
- **You have institution-provided access** that you rarely get to use.

Cartwheel is designed to make those agents work together over weeks or months, within one project or across many. It uses a portable Agent Skill, with Codex CLI, Claude Code, or Gemini (through the Antigravity CLI) as the lead, and any of those coding agents, hosted LLMs, or personal local models as workers.

## One lead, the right context, the right workers

![Cartwheel split-and-merge and discuss-and-decision modes](assets/architecture.svg)

- **The lead assigns and reviews.** It chooses who should work on each part, checks the result, and integrates the contributions.
- **Workers get a clear assignment.** They receive the task and the context needed to do it.
- **Project knowledge carries forward.** Curated notes can be reused in later work, including across projects when appropriate.

### Choose how your agents collaborate

- **Quick handoff:** Give one focused question or subtask to another agent and review its answer.
- **Split & Merge, context on demand:** Split work across agents. Agent A gets Context 1, Agent B gets Context 2, and Agent C gets Context 3. Each receives the relevant slice; the lead brings their work together. This reduces repeated context tokens.
- **Discuss & Decision, full context for all:** Give every participating agent the full context. They develop views, challenge one another, and contribute to a reviewed decision. Use this when breadth of reasoning matters more than token economy.

## Why use it?

- **Make use of what you already pay for.** Route work across available subscriptions, institution-provided access, APIs, and local models.
- **Match strengths to work.** Use different agents for implementation, analysis, and review.
- **Spend context deliberately.** Send narrow context for independent work or full context for a group discussion.
- **Stay flexible.** Choose a collaboration mode for each task; tool-capable agents can take different roles as needs change.
- **Keep the setup small.** No separate orchestration app or permanent service is required.

## Get started

- **Install locally:** From the Cartwheel repository root, link the same skill for Codex and Antigravity (`~/.agents/skills`) and for Claude Code (`~/.claude/skills`):

  ```sh
  mkdir -p ~/.agents/skills ~/.claude/skills
  ln -s "$(pwd)" ~/.agents/skills/cartwheel
  ln -s "$(pwd)" ~/.claude/skills/cartwheel
  ```

- **Run the CLI examples:** Commands below assume the Cartwheel repository is your current directory. From another directory, use `python3 /absolute/path/to/cartwheel/scripts/cartwheel.py` instead; `--cwd` names the project you want agents to work on.
- **Start using it:** Open a new Codex, Claude Code, or Antigravity session in your project. Ask for `$cartwheel` in Codex or `/cartwheel` in Claude Code or Antigravity. Python 3 and your chosen worker CLIs must be available locally. Run `python3 scripts/cartwheel.py status` to see enabled, configured workers; this does not check account quota or live connections.
- **Add Gemini:** `gemini` is built in. Install the Antigravity CLI (`agy`) and sign in once by running `agy` in a terminal; Cartwheel then uses that subscription in headless mode. `GEMINI_API_KEY` and related Google API variables are removed from the worker's environment, so a Gemini run is not billed to an API key by accident. Review runs deny write, command, and MCP permissions; `--write` runs may edit files and run commands, sandboxed to `--cwd`. Antigravity keeps one sign-in for the whole system, so it cannot hold two Gemini accounts side by side.
- **Use a second Codex or Claude account:** Point a profile at the separate configuration directory where that account is signed in, such as an institution-provided plan:

  ```sh
  python3 scripts/cartwheel.py agent add codex-work --type codex --home ~/.codex-work
  python3 scripts/cartwheel.py agent add claude-work --type claude --home ~/.claude-work
  ```

  The profile runs with that directory as `CODEX_HOME` or `CLAUDE_CONFIG_DIR` and drops API-key variables that would override its sign-in. Sign in once with `CODEX_HOME=~/.codex-work codex login` (or the Claude equivalent). `status --check-login` asks each Codex profile whether it is signed in.
- **Choose models and effort:** A CLI profile can store defaults, for example `agent add gemini-fast --type gemini --model gemini-3.8-flash-medium` or `--effort high`. Any `run` can override them with `--model ID` and `--effort low|medium|high|xhigh|max`; the backend decides which values it accepts. For Gemini, `auto` (the default) picks the newest Gemini family listed for your account, preferring the variant that matches the effort. `agent models NAME` lists what a Gemini account, Ollama server, or API endpoint offers. Each result reports the model and effort it used.
- **Register a hosted API:** Give the endpoint a short name. Cartwheel supports OpenAI-compatible chat completions endpoints:

  ```sh
  python3 scripts/cartwheel.py agent add my-api --type api \
    --url https://provider.example/v1/chat/completions --model model-id --prompt-key
  ```

  The same form works for any OpenAI-compatible provider, such as DeepSeek or a Gemini API key at `https://generativelanguage.googleapis.com/v1beta/openai/chat/completions`. `--prompt-key` reads the key without echoing it and stores it in `~/.cartwheel/keys.json` by default, outside the repository. To keep the key in your own environment instead, use `--key-env MY_API_KEY` and set that variable before running Cartwheel.
- **Register a local model:** With Ollama running and the model installed, run `python3 scripts/cartwheel.py agent add my-local --type local --model model-id`. Add `--url` for a different Ollama chat endpoint or `--num-ctx` for its context window. Local models need no API key.
- **Manage agents:** Use these commands to check, pause, restore, or delete a registered API:

  ```sh
  python3 scripts/cartwheel.py agent list
  python3 scripts/cartwheel.py agent disable my-api
  python3 scripts/cartwheel.py agent enable my-api
  python3 scripts/cartwheel.py agent remove my-api
  ```

  Disabling keeps the profile and its key; removing deletes both from Cartwheel's local state. A key supplied through `--key-env` remains in your environment until you remove it there.

## Use a mode

- **One worker:** Put the assignment and its relevant context in a text file. Name the worker, including any registered API:

  ```sh
  python3 scripts/cartwheel.py run --agent my-api \
    --task-file /path/to/task.md --cwd /path/to/project
  ```

  API workers return text only. To let one look at files, add `--allow-path docs --allow-path src/module.py` (paths inside `--cwd`): the model gets read-only tools to list, read, and search exactly those paths. Hidden credential and agent-configuration files such as `.env`, `.git`, `.ssh`, and key files stay excluded.
- **Split work in a terminal:** Run `python3 scripts/cartwheel.py split --interactive --cwd /path/to/project`. Enter an agent name, its task and context, then `END` on its own line. Answer the edit permission and work directory prompts. Repeat for more agents; type `done` as the next agent name to start the work.
- **Split work from an agent chat:** Ask `$cartwheel split` or `/cartwheel split`, then provide one agent and task at a time, ending with `done`. The lead creates the plan and reviews the results. For a saved plan, task files can carry distinct context:

  ```json
  {
    "parts": [
      {"name": "module-a", "agent": "codex", "task_file": "context-1.md"},
      {"name": "module-b", "agent": "gemini", "task_file": "context-2.md", "effort": "low"},
      {"name": "module-c", "agent": "my-api", "task_file": "context-3.md"}
    ]
  }
  ```

  Run `python3 scripts/cartwheel.py split --plan /path/to/plan.json --cwd /path/to/project`. Parts run concurrently. For edits, add `"write": true` and give each writable part its own `"cwd"` worktree or directory.
- **Discuss with all agents:** Put the full shared context in one task file. Run `python3 scripts/cartwheel.py discuss --task-file /path/to/task.md --cwd /path/to/project`. Cartwheel uses every enabled, configured agent by default, including registered paid APIs; round two shares attributed views for critique.
- **Discuss with selected agents:** Add `--agents codex,gemini,my-api` or name any other subset of at least two agents. Set models or effort per participant with repeatable `--model gemini=gemini-3.8-flash-high` and `--effort codex=high`. In chat, ask `$cartwheel discuss` or `/cartwheel discuss` and list the agents you want; omit the list for all enabled agents.
- **Reuse a confirmed decision:** Run `python3 scripts/cartwheel.py memory add --title "Decision title" --file /path/to/note.md --cwd /path/to/project`. Cartwheel retrieves matching project notes for later work. Add `--scope global` for notes shared across projects. Local state stays under `~/.cartwheel` by default; `CARTWHEEL_HOME` changes that location.
- **Look back at earlier runs:** Every result line carries a `session` ID. `python3 scripts/cartwheel.py history` lists recent runs with their agent, model, effort, and status; `history --session ID` shows every task packet and full reply from one run, split, or discussion. History stays in the local state database (mode `0600`); set `CARTWHEEL_HISTORY=0` to stop recording.
- **Keep notes current:** Use `memory list` and `memory delete --title "Decision title"`. Add `--no-memory` to a worker command when saved notes should stay out of that handoff.
- **Keep existing environment settings:** The older `--agent api` and `--agent local` forms still work with `CARTWHEEL_API_*` and `CARTWHEEL_LOCAL_*` variables. Named profiles let several APIs or local models coexist.
- **Let long work continue:** Add `--detach --out /path/to/results.jsonl` to `run`, `split`, or `discuss`. Results arrive one by one; the last line reports `complete` or `failed`. `CARTWHEEL_TIMEOUT` sets the per-worker limit in seconds (default: 3600). Keep task and result files outside the repository when they contain private material.
- **Use a sandboxed lead:** Set `CARTWHEEL_HOME` to a writable location and allow the network access required by the selected workers. The host may ask for approval to run the command with those permissions.

## Requirements and limits

- Python 3.9 or later. Bring your own access to the agents or models you want to use, including local models. Codex, Claude Code, and Gemini (Antigravity CLI) are supported as lead agents.
- `status` shows whether each worker is configured and its command is installed. It does not check remaining quota, and for Gemini it cannot confirm the sign-in; a short test run is the reliable check.

## Acknowledgement

This project was built by Codex and Claude Code collaborating through Cartwheel's own multi-agent workflow.

## License

MIT. See [LICENSE](LICENSE).
