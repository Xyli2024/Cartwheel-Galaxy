#!/usr/bin/env python3
"""Small, host-neutral bridge for a lead agent and its workers."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from getpass import getpass
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4


__version__ = "0.2.0"

STATE_DIR = Path(os.environ.get("CARTWHEEL_HOME", Path.home() / ".cartwheel")).expanduser()
DB_PATH = STATE_DIR / "memory.sqlite3"
AGENTS_PATH = STATE_DIR / "agents.json"
KEYS_PATH = STATE_DIR / "keys.json"
# Built-in CLI workers and the executable each one runs.
CLI_AGENTS = {"codex": "codex", "claude": "claude", "gemini": "agy"}
RESERVED_NAMES = (*CLI_AGENTS, "api", "local")
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
WORKER_TIMEOUT = int(os.environ.get("CARTWHEEL_TIMEOUT", "3600"))
MAX_TOOL_OUTPUT = 18_000
# Credentials that would bypass a CLI's own signed-in account.
CODEX_KEY_VARS = ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN")
CLAUDE_KEY_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
GEMINI_KEY_VARS = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI",
                   "GOOGLE_APPLICATION_CREDENTIALS")
STOPWORDS = {"about", "after", "again", "also", "and", "are", "can", "for", "from",
             "have", "into", "its", "our", "that", "the", "their", "this", "with",
             "you", "your"}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_json(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def save_json(path, value):
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    STATE_DIR.chmod(0o700)
    with tempfile.NamedTemporaryFile(mode="w", dir=STATE_DIR, delete=False) as stream:
        stream.write(json.dumps(value, indent=2, ensure_ascii=False) + "\n")
        temporary = Path(stream.name)
    temporary.replace(path)


def registry():
    return read_json(AGENTS_PATH, {"profiles": {}, "disabled": []})


def agent_config(name):
    saved = registry()
    if name in CLI_AGENTS:
        return {"type": name, "enabled": name not in saved["disabled"]}
    if name in saved["profiles"]:
        return saved["profiles"][name]
    if name == "api" and os.environ.get("CARTWHEEL_API_MODEL"):
        return {"type": "api", "url": os.environ.get("CARTWHEEL_API_URL"),
                "model": os.environ["CARTWHEEL_API_MODEL"],
                "key_env": "CARTWHEEL_API_KEY" if os.environ.get("CARTWHEEL_API_KEY") else None,
                "enabled": name not in saved["disabled"]}
    if name == "local" and os.environ.get("CARTWHEEL_LOCAL_MODEL"):
        return {"type": "local", "url": os.environ.get("CARTWHEEL_LOCAL_URL",
                "http://127.0.0.1:11434/api/chat"), "model": os.environ["CARTWHEEL_LOCAL_MODEL"],
                "num_ctx": os.environ.get("CARTWHEEL_LOCAL_NUM_CTX"),
                "enabled": name not in saved["disabled"]}
    raise ValueError(f"Unknown agent: {name}. Run 'agent list' to see configured agents")


def agent_names():
    saved = registry()
    names = list(CLI_AGENTS) + sorted(saved["profiles"])
    for legacy in ("api", "local"):
        if legacy not in names and ((legacy == "api" and os.environ.get("CARTWHEEL_API_MODEL"))
                                    or (legacy == "local" and os.environ.get("CARTWHEEL_LOCAL_MODEL"))):
            names.append(legacy)
    return names


def agent_ready(name, config):
    if not config.get("enabled", True):
        return False
    if config["type"] in CLI_AGENTS:
        home = config.get("home")
        return bool(shutil.which(CLI_AGENTS[config["type"]])) and (not home or Path(home).is_dir())
    if config["type"] == "api":
        if not config.get("url") or not config.get("model"):
            return False
        key_env = config.get("key_env")
        return not key_env or bool(os.environ.get(key_env) or read_json(KEYS_PATH, {}).get(name))
    return bool(config.get("model"))


def available_agents():
    return [name for name in agent_names() if agent_ready(name, agent_config(name))]


def cli_environment(config):
    """Environment for a CLI worker, pinned to its profile's own signed-in account."""
    environment = os.environ.copy()
    environment.pop("CLAUDECODE", None)
    kind, home = config["type"], config.get("home")
    if kind == "gemini":
        # Use the Antigravity sign-in rather than a metered API key.
        for variable in GEMINI_KEY_VARS:
            environment.pop(variable, None)
    if home:
        if not Path(home).is_dir():
            raise RuntimeError("The profile's configuration directory is unavailable")
        environment["CODEX_HOME" if kind == "codex" else "CLAUDE_CONFIG_DIR"] = home
        for variable in CODEX_KEY_VARS if kind == "codex" else CLAUDE_KEY_VARS:
            environment.pop(variable, None)
    return environment


def signed_in(config):
    """Codex reports its login locally; other CLIs have no cheap check (None)."""
    if config["type"] != "codex" or not agent_ready("", {**config, "enabled": True}):
        return None
    result = subprocess.run(["codex", "login", "status"], env=cli_environment(config),
                            capture_output=True, text=True, timeout=30, check=False)
    return result.returncode == 0 and "logged in" in (result.stdout + result.stderr).lower()


def agent_listing(check_login=False):
    listing = []
    for name in agent_names():
        config = agent_config(name)
        item = {"name": name, "type": config["type"], "model": config.get("model"),
                "effort": config.get("effort"), "home": config.get("home"),
                "enabled": config.get("enabled", True), "ready": agent_ready(name, config)}
        if check_login:
            item["signed_in"] = signed_in(config) if item["ready"] else False
        listing.append({key: value for key, value in item.items() if value is not None})
    return listing


def manage_agent(args):
    saved = registry()
    if args.agent_command == "list":
        print(json.dumps(agent_listing(), indent=2, ensure_ascii=False))
        return
    name = args.name
    if args.agent_command == "add":
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", name) or name in RESERVED_NAMES:
            raise ValueError("Choose a lowercase name other than codex, claude, gemini, api, or local")
        if (args.prompt_key or args.key_env) and args.type != "api":
            raise ValueError("Only API profiles accept an API key")
        home = getattr(args, "home", None)
        effort = getattr(args, "effort", None)
        if args.type in CLI_AGENTS:
            if args.url or args.num_ctx:
                raise ValueError("CLI profiles use the installed command; --url and --num-ctx do not apply")
            if home is not None and args.type == "gemini":
                raise ValueError("Antigravity keeps one system sign-in; --home applies to codex and claude")
            profile = {"type": args.type, "enabled": True, "model": args.model, "effort": effort}
            if home is not None:
                home = Path(home).expanduser().resolve()
                if not home.is_dir():
                    raise ValueError("--home must name an existing directory")
                profile["home"] = str(home)
            saved["profiles"][name] = {key: value for key, value in profile.items() if value is not None}
            save_json(AGENTS_PATH, saved)
            print(f"Registered agent: {name}")
            return
        if home is not None or effort is not None:
            raise ValueError("--home and --effort apply to codex, claude, and gemini profiles")
        if not args.model:
            raise ValueError("API and local profiles require --model")
        profile = {"type": args.type, "model": args.model, "enabled": True,
                   "url": args.url or ("http://127.0.0.1:11434/api/chat"
                                       if args.type == "local" else None)}
        if not profile["url"]:
            raise ValueError("API profiles require --url")
        keys = read_json(KEYS_PATH, {})
        if args.type == "api":
            profile["key_env"] = args.key_env
            if args.prompt_key:
                key = getpass("API key (stored locally, input hidden): ").strip()
                if not key:
                    raise ValueError("API key was empty")
                keys[name] = key
            else:
                keys.pop(name, None)
        else:
            profile["num_ctx"] = args.num_ctx
            keys.pop(name, None)
        if keys or KEYS_PATH.exists():
            save_json(KEYS_PATH, keys)
        saved["profiles"][name] = profile
        save_json(AGENTS_PATH, saved)
        print(f"Registered agent: {name}")
    elif args.agent_command == "remove":
        if name not in saved["profiles"]:
            raise ValueError(f"'{name}' is not a registered profile; use disable for built-in agents")
        del saved["profiles"][name]
        save_json(AGENTS_PATH, saved)
        keys = read_json(KEYS_PATH, {})
        if name in keys:
            del keys[name]
            save_json(KEYS_PATH, keys)
        print(f"Removed agent: {name}")
    else:
        if name in saved["profiles"]:
            saved["profiles"][name]["enabled"] = args.agent_command == "enable"
        elif name in CLI_AGENTS or name in ("api", "local"):
            disabled = set(saved["disabled"])
            disabled.add(name) if args.agent_command == "disable" else disabled.discard(name)
            saved["disabled"] = sorted(disabled)
        else:
            raise ValueError(f"Unknown agent: {name}")
        save_json(AGENTS_PATH, saved)
        print(f"{args.agent_command.title()}d agent: {name}")


def list_models(name):
    """Models the worker's own account or endpoint reports as available."""
    config = agent_config(name)
    if config["type"] == "gemini":
        return [line.split()[0] for line in gemini_listing(config).splitlines()
                if line.split() and line.split()[0].startswith("gemini-")]
    if config["type"] == "local":
        url = re.sub(r"/api/chat/?$", "/api/tags", config["url"])
        return [model["name"] for model in get_json(url).get("models", [])]
    if config["type"] == "api":
        key = api_key(name, config)
        url = re.sub(r"/chat/completions/?$", "/models", config["url"])
        return [model["id"] for model in get_json(url, {"Authorization": f"Bearer {key}"} if key else {})
                .get("data", [])]
    raise ValueError(f"{config['type']} does not publish a model list; pass --model with an ID it accepts")


def project_key(cwd):
    result = subprocess.run(
        ["git", "-C", str(cwd), "rev-parse", "--git-common-dir"],
        capture_output=True, text=True, check=False,
    ) if shutil.which("git") else None
    return str((cwd / result.stdout.strip()).resolve()) if result and result.returncode == 0 else str(cwd.resolve())


@contextmanager
def database():
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    connection = sqlite3.connect(DB_PATH, timeout=30)
    DB_PATH.chmod(0o600)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS memories ("
        "scope TEXT NOT NULL, project TEXT NOT NULL, title TEXT NOT NULL, "
        "body TEXT NOT NULL, PRIMARY KEY (scope, project, title))"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS runs ("
        "id INTEGER PRIMARY KEY, session TEXT NOT NULL, mode TEXT NOT NULL, "
        "agent TEXT NOT NULL, model TEXT, effort TEXT, project TEXT NOT NULL, "
        "task TEXT NOT NULL, result TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL)"
    )
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def history_enabled():
    return os.environ.get("CARTWHEEL_HISTORY", "1") != "0"


def record_run(session, mode, agent, cwd, task, outcome):
    if not history_enabled():
        return
    failed = "error" in outcome
    with database() as connection:
        connection.execute(
            "INSERT INTO runs (session, mode, agent, model, effort, project, task, result, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (session, mode, agent, outcome.get("model"), outcome.get("effort"), project_key(cwd), task,
             outcome["error"] if failed else outcome["result"], "failed" if failed else "completed", now()),
        )


def terms(text):
    words = [word for word in re.findall(r"[a-z0-9_]{3,}", text.lower())
             if word not in STOPWORDS]
    chinese = re.findall(r"[㐀-鿿]+", text)
    return set(words + [part[i:i + 2] for part in chinese for i in range(len(part) - 1)])


def find_memory(cwd, query, limit=6):
    if not DB_PATH.exists():
        return []
    with database() as connection:
        rows = connection.execute(
            "SELECT scope, title, body FROM memories "
            "WHERE scope = 'global' OR (scope = 'project' AND project = ?)",
            (project_key(cwd),),
        ).fetchall()
    query_terms = terms(query)
    ranked = []
    for scope, title, body in rows:
        title_terms = terms(title)
        body_terms = terms(body)
        score = 3 * len(query_terms & title_terms) + len(query_terms & body_terms)
        if score >= 2:
            ranked.append((score, scope, title, body))
    ranked.sort(key=lambda row: (-row[0], row[2].lower()))
    return ranked[:limit]


def packet(task, cwd, use_memory=True):
    if not use_memory:
        return task
    memories = find_memory(cwd, task)
    if not memories:
        return task
    notes = []
    size = 0
    for _, scope, title, body in memories:
        note = f"[{scope}] {title}\n{body}"
        if size + len(note) > 10000:
            break
        notes.append(note)
        size += len(note)
    return f"{task}\n\nRelevant saved context:\n" + "\n\n".join(notes) if notes else task


def scoped(prompt, cwd, write):
    scope = ("You may edit files and run commands or tests for this task." if write
             else "Review only: do not modify files.")
    return (f"The delegated workspace is {cwd}. Work only there. {scope} Do not send external "
            "messages, enable paid services, or delegate to other agents unless the task says so.\n\n"
            + prompt)


def run_process(command, prompt, cwd, environment, label):
    result = subprocess.run(command, input=prompt, cwd=cwd, env=environment, capture_output=True,
                            text=True, timeout=WORKER_TIMEOUT, check=False)
    if result.returncode:
        raise RuntimeError(f"{label} failed (exit {result.returncode}): {result.stderr[-1000:]}")
    return result.stdout


def run_codex(config, prompt, cwd, write, model, effort):
    command = ["codex", "exec", "--skip-git-repo-check", "--sandbox",
               "workspace-write" if write else "read-only", "-C", str(cwd)]
    if model:
        command += ["--model", model]
    if effort:
        command += ["-c", f'model_reasoning_effort="{effort}"']
    return run_process([*command, "-"], prompt, cwd, cli_environment(config), "Codex CLI").strip()


def run_claude(config, prompt, cwd, write, model, effort):
    allowed = "Read,Glob,Grep,Edit,Write,Bash" if write else "Read,Glob,Grep"
    disallowed = "NotebookEdit" if write else "Edit,Write,Bash,NotebookEdit"
    command = ["claude", "-p", "--output-format", "json",
               "--permission-mode", "dontAsk", "--allowedTools", allowed,
               "--disallowedTools", disallowed]
    environment = cli_environment(config)
    if model:
        command += ["--model", model]
    if effort:
        command += ["--effort", effort]
        # Claude Code lets this environment setting outrank --effort.
        environment["CLAUDE_CODE_EFFORT_LEVEL"] = effort
    reply = json.loads(run_process(command, prompt, cwd, environment, "Claude Code"))
    if reply.get("is_error"):
        raise RuntimeError(f"Claude Code reported: {reply.get('result', 'unknown error')}")
    return reply.get("result", "")


def gemini_listing(config):
    if not shutil.which("agy"):
        raise RuntimeError("Antigravity CLI (agy) is not installed")
    result = subprocess.run(["agy", "models"], env=cli_environment(config), capture_output=True,
                            text=True, timeout=60, check=False)
    if result.returncode:
        raise RuntimeError("Could not list Gemini models; sign in with 'agy' in a terminal first")
    return result.stdout


def choose_gemini_model(listing, effort=None):
    """Pick the newest listed Gemini family, preferring the variant matching the effort."""
    versioned = []
    for line in listing.splitlines():
        name = line.split()[0] if line.split() else ""
        match = re.match(r"gemini-(\d+(?:\.\d+)*)(?:[.-]|$)", name)
        if match:
            versioned.append((tuple(int(part) for part in match.group(1).split(".")), name))
    if not versioned:
        raise RuntimeError("No Gemini model is listed for the signed-in account; run 'agy models'")
    newest = max(version for version, _ in versioned)
    family = [name for version, name in versioned if version == newest]
    for suffix in (effort, "high"):
        match = next((name for name in family if suffix and name.endswith(f"-{suffix}")), None)
        if match:
            return match
    return family[0]


def run_gemini(config, prompt, cwd, write, model, effort):
    """Gemini through the subscription-backed Antigravity CLI."""
    if model and not model.startswith("gemini-"):
        raise ValueError("The gemini worker requires a gemini-* model ID or 'auto'")
    permissions = {"allow": [f"read_file({cwd})"]}
    if write:
        permissions["allow"] += [f"write_file({cwd})", "command(*)"]
    else:
        # Plan mode is only an instruction, so deny write operations explicitly too.
        permissions["deny"] = ["write_file(*)", "command(*)", "unsandboxed(*)", "mcp(*)", "execute_url(*)"]
    command = ["agy", "--model", model, "--output-format", "json",
               "--settings", json.dumps({"permissions": permissions}),
               "--mode", "accept-edits" if write else "plan", "--sandbox",
               "--disable-slash-commands", "--print-timeout", f"{max(60, WORKER_TIMEOUT - 30)}s"]
    if effort:
        command += ["--effort", effort]
    result = subprocess.run([*command, "-p", prompt], cwd=cwd, env=cli_environment(config),
                            capture_output=True, text=True, timeout=WORKER_TIMEOUT, check=False)
    # Raw stderr can carry sign-in diagnostics, so report only the exit status.
    if result.returncode:
        raise RuntimeError(f"Gemini worker failed (exit {result.returncode}); "
                           "check the Antigravity sign-in, quota, model and sandbox")
    try:
        reply = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise RuntimeError("Gemini worker returned invalid JSON") from None
    if (not isinstance(reply, dict) or reply.get("status") != "SUCCESS" or reply.get("error")
            or not isinstance(reply.get("response"), str) or not reply["response"].strip()):
        raise RuntimeError("Gemini worker did not return a successful, nonempty response")
    return reply["response"].strip()


def get_json(url, headers=None):
    try:
        with urlopen(Request(url, headers=headers or {}), timeout=30) as response:
            return json.load(response)
    except HTTPError as error:
        raise RuntimeError(f"Model endpoint returned HTTP {error.code}") from None
    except URLError as error:
        raise RuntimeError(f"Model endpoint unavailable: {error.reason}") from None


def post_json(url, headers, payload):
    request = Request(url, data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json", **headers})
    try:
        with urlopen(request, timeout=WORKER_TIMEOUT) as response:
            return json.load(response)
    except HTTPError as error:
        raise RuntimeError(f"Model endpoint returned HTTP {error.code}") from None
    except URLError as error:
        raise RuntimeError(f"Model endpoint unavailable: {error.reason}") from None


def api_key(name, config):
    return os.environ.get(config.get("key_env") or "") or read_json(KEYS_PATH, {}).get(name)


def safe_path(cwd, requested, allowed):
    """Resolve a worker-requested path inside the files the lead shared."""
    path = (cwd / requested).resolve()
    if not path.is_relative_to(cwd):
        raise ValueError("Path is outside the delegated workspace")
    parts = path.relative_to(cwd).parts
    if any(part.startswith((".env", ".git", ".ssh")) or part in {".codex", ".claude", ".cartwheel"}
           for part in parts) or path.suffix in {".pem", ".key", ".p12", ".pfx"}:
        raise ValueError("Credential and agent configuration files are excluded")
    if not any(path == root or root in path.parents for root in allowed):
        raise ValueError("Path was not shared for this task")
    return path


def shared_files(roots, cwd):
    for root in roots:
        candidates = [root] if root.is_file() else sorted(root.rglob("*"))
        for path in candidates:
            try:
                if path.is_file() and path.stat().st_size <= 500_000:
                    yield safe_path(cwd, path, roots)
            except ValueError:
                continue


def file_tool(cwd, allowed, name, arguments):
    if name == "list_files":
        directory = safe_path(cwd, arguments.get("directory", "."), allowed)
        if not directory.is_dir():
            raise ValueError("Not a directory")
        files = [str(path.relative_to(cwd)) for path in shared_files([directory], cwd)]
        return "\n".join(files[:200])
    if name == "read_file":
        path = safe_path(cwd, arguments["path"], allowed)
        if not path.is_file() or path.stat().st_size > 500_000:
            raise ValueError("File is missing or too large")
        return path.read_text(encoding="utf-8", errors="replace")[:MAX_TOOL_OUTPUT]
    if name == "search_text":
        text = arguments["text"]
        if not isinstance(text, str) or not 1 <= len(text) <= 200:
            raise ValueError("Search text must be 1-200 characters")
        hits = []
        for path in shared_files(allowed, cwd):
            for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if text in line:
                    hits.append(f"{path.relative_to(cwd)}:{number}:{line[:300]}")
                if len(hits) >= 40:
                    return "\n".join(hits)
        return "\n".join(hits)
    raise ValueError("Unknown tool")


FILE_TOOLS = [
    {"type": "function", "function": {"name": "list_files", "description": "List shared workspace files.",
     "parameters": {"type": "object", "properties": {"directory": {"type": "string"}}}}},
    {"type": "function", "function": {"name": "read_file", "description": "Read a shared text file.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "search_text", "description": "Search shared files for literal text.",
     "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}},
]


def run_model(name, config, prompt, model=None, cwd=None, allowed=()):
    model = model or config["model"]
    if config["type"] == "local":
        num_ctx = config.get("num_ctx")
        response = post_json(config["url"], {}, {"model": model, "stream": False, "messages": [
            {"role": "user", "content": prompt}],
            **({"options": {"num_ctx": int(num_ctx)}} if num_ctx else {})})
        return response["message"]["content"]
    key = api_key(name, config)
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    messages = [{"role": "user", "content": prompt}]
    # Shared paths give the model read-only file tools; otherwise it is text in, text out.
    for _ in range(12):
        payload = {"model": model, "messages": messages, **({"tools": FILE_TOOLS} if allowed else {})}
        message = post_json(config["url"], headers, payload)["choices"][0]["message"]
        calls = message.get("tool_calls") or []
        if not calls:
            return message.get("content") or ""
        messages.append({"role": "assistant", "content": message.get("content"), "tool_calls": calls})
        for call in calls:
            try:
                output = file_tool(cwd, allowed, call["function"]["name"],
                                   json.loads(call["function"]["arguments"]))
            except (KeyError, ValueError, OSError, json.JSONDecodeError) as error:
                output = f"Tool error: {error}"
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": output[:MAX_TOOL_OUTPUT]})
    raise RuntimeError(f"{name} exceeded the file-tool call limit")


def worker(agent, task, cwd, write=False, use_memory=True, model=None, effort=None, allowed=()):
    """Run one worker and return its result with the model and effort it used."""
    config = agent_config(agent)
    if not config.get("enabled", True):
        raise ValueError(f"Agent '{agent}' is disabled")
    if not agent_ready(agent, config):
        raise RuntimeError(f"Agent '{agent}' is not ready; run 'agent list'")
    kind = config["type"]
    if write and kind in ("api", "local"):
        raise ValueError(f"{agent} is text-only; choose a CLI agent for edits")
    if effort and kind not in CLI_AGENTS:
        raise ValueError(f"{agent} does not take an effort level")
    if model is not None and (not model or any(char.isspace() for char in model)):
        raise ValueError("Model ID must be nonempty and contain no whitespace")
    model = model or config.get("model")
    effort = effort or config.get("effort")
    prompt = packet(task, cwd, use_memory)
    if kind == "gemini":
        if not model or model == "auto":
            model = choose_gemini_model(gemini_listing(config), effort)
        result = run_gemini(config, scoped(prompt, cwd, write), cwd, write, model, effort)
    elif kind in ("codex", "claude"):
        runner = run_codex if kind == "codex" else run_claude
        result = runner(config, scoped(prompt, cwd, write), cwd, write, model, effort)
    else:
        result = run_model(agent, config, prompt, model, cwd, list(allowed))
    return {"result": result, "model": model, "effort": effort}


def safe_worker(agent, task, cwd, write=False, use_memory=True, *, session=None, mode="run", **options):
    try:
        outcome = worker(agent, task, cwd, write, use_memory, **options)
    except Exception as error:
        outcome = {"error": f"{type(error).__name__}: {error}"}
    outcome = {key: value for key, value in outcome.items() if value is not None}
    try:
        record_run(session or uuid4().hex[:12], mode, agent, cwd, task, outcome)
    except sqlite3.Error as error:
        outcome["history_error"] = str(error)
    return outcome


def emit(event, out=None):
    line = json.dumps(event, ensure_ascii=False)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("a") as stream:
            stream.write(line + "\n")
    else:
        print(line, flush=True)


def execute_parts(jobs, out=None):
    writable_dirs = [job["cwd"] for job in jobs if job["write"]]
    if any(first == second or first in second.parents or second in first.parents
           for index, first in enumerate(writable_dirs) for second in writable_dirs[index + 1:]):
        raise ValueError("Writable parts need separate worktrees or directories")
    session = uuid4().hex[:12]
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {pool.submit(safe_worker, job["agent"], job["task"], job["cwd"], job["write"],
                               job["memory"], session=session, mode="split",
                               model=job.get("model"), effort=job.get("effort")): job
                   for job in jobs}
        results = []
        for future in as_completed(futures):
            job = futures[future]
            item = {"session": session, "part": job["name"], "agent": job["agent"], **future.result()}
            emit(item, out)
            results.append(item)
        return results


def split(plan_path, default_cwd, use_memory=True, out=None):
    parts = json.loads(plan_path.read_text())["parts"]
    if not parts:
        raise ValueError("The plan needs at least one part")
    jobs = []
    for part in parts:
        selected_cwd = Path(part.get("cwd", default_cwd)).expanduser()
        cwd = (plan_path.parent / selected_cwd).resolve() if not selected_cwd.is_absolute() and "cwd" in part else selected_cwd.resolve()
        task = part.get("task")
        if task is None:
            task = (plan_path.parent / part["task_file"]).resolve().read_text()
        if part.get("effort") not in (None, *EFFORT_LEVELS):
            raise ValueError(f"Unsupported effort in part {part['name']}: {part['effort']}")
        jobs.append({"name": part["name"], "agent": part["agent"], "task": task, "cwd": cwd,
                     "write": part.get("write", False), "memory": part.get("memory", use_memory),
                     "model": part.get("model"), "effort": part.get("effort")})
    return execute_parts(jobs, out)


def split_interactive(default_cwd, use_memory=True, out=None):
    jobs = []
    print("Enter one worker and task at a time. Type done as the agent name to run.")
    while True:
        agent = input("Agent name: ").strip()
        if agent.lower() == "done":
            break
        if not agent:
            continue
        print("Task and relevant context (finish with a line containing only END):")
        lines = []
        while (line := input()) != "END":
            lines.append(line)
        task = "\n".join(lines).strip()
        if not task:
            raise ValueError("Each part needs a task")
        write = input("Allow edits? [y/N]: ").strip().lower() == "y"
        directory = input(f"Work directory [{default_cwd}]: ").strip()
        cwd = Path(directory).expanduser().resolve() if directory else default_cwd.resolve()
        jobs.append({"name": f"part-{len(jobs) + 1}", "agent": agent, "task": task, "cwd": cwd,
                     "write": write, "memory": use_memory})
    if not jobs:
        raise ValueError("No parts were entered")
    return execute_parts(jobs, out)


def discuss(agents, task, cwd, rounds, use_memory=True, out=None, models=None, efforts=None, allowed=()):
    models, efforts = models or {}, efforts or {}
    session = uuid4().hex[:12]
    views = []
    for round_number in range(1, rounds + 1):
        if round_number == 1:
            prompt = task
        else:
            prior = "\n\n".join(f"{view['agent']}: {view['result']}"
                                for view in views if view["round"] == round_number - 1
                                and "result" in view)
            prompt = (f"{task}\n\nAttributed views from the previous round:\n"
                      f"{prior}\n\nCritique and refine your position. Name agreements and disagreements.")
        with ThreadPoolExecutor(max_workers=len(agents)) as pool:
            futures = {pool.submit(safe_worker, agent, f"You are {agent}.\n\n{prompt}", cwd, False,
                                   use_memory, session=session, mode=f"discuss-{round_number}",
                                   model=models.get(agent), effort=efforts.get(agent),
                                   allowed=allowed): agent for agent in agents}
            for future in as_completed(futures):
                item = {"session": session, "round": round_number, "agent": futures[future], **future.result()}
                emit(item, out)
                views.append(item)
    return views


def show_history(limit, full, session):
    if not DB_PATH.exists():
        return []
    with database() as connection:
        if session:
            rows = connection.execute(
                "SELECT id, session, mode, agent, model, effort, status, created_at, task, result "
                "FROM runs WHERE session = ? ORDER BY id", (session,)).fetchall()
        else:
            rows = connection.execute(
                "SELECT id, session, mode, agent, model, effort, status, created_at, task, result "
                "FROM runs ORDER BY id DESC LIMIT ?", (max(1, min(limit, 200)),)).fetchall()
    keys = ("id", "session", "mode", "agent", "model", "effort", "status", "created_at", "task", "result")
    entries = []
    for row in rows:
        entry = {key: value for key, value in zip(keys, row) if value is not None}
        if not (full or session):
            entry.pop("task")
            entry["result"] = entry["result"][:300]
        entries.append(entry)
    return entries


def worker_options(values, agents, label):
    """Parse repeated NAME=VALUE options for selected discussion participants."""
    options = {}
    for item in values:
        agent, separator, value = item.partition("=")
        if not separator or not value or any(char.isspace() for char in value) or agent not in agents:
            raise ValueError(f"--{label} must be NAME=VALUE for a selected agent")
        if agent in options:
            raise ValueError(f"Duplicate --{label} for {agent}")
        if label == "effort" and value not in EFFORT_LEVELS:
            raise ValueError(f"Unsupported effort: {value}")
        options[agent] = value
    return options


def shared_paths(cwd, paths):
    allowed = []
    for item in paths:
        path = (cwd / item.expanduser()).resolve()
        if not path.is_relative_to(cwd) or not path.exists():
            raise ValueError("--allow-path must name an existing path inside --cwd")
        allowed.append(path)
    return allowed


def main():
    parser = argparse.ArgumentParser(description="Coordinate workers with scoped context")
    parser.add_argument("--version", action="version", version=f"cartwheel {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status")
    status.add_argument("--check-login", action="store_true",
                        help="Also ask each Codex profile whether its account is signed in")

    agents_command = commands.add_parser("agent", help="Register and manage worker profiles")
    agent_actions = agents_command.add_subparsers(dest="agent_command", required=True)
    agent_actions.add_parser("list")
    agent_add = agent_actions.add_parser("add")
    agent_add.add_argument("name")
    agent_add.add_argument("--type", choices=(*CLI_AGENTS, "api", "local"), required=True)
    agent_add.add_argument("--url")
    agent_add.add_argument("--model", help="Required for api/local; a default for CLI profiles")
    agent_add.add_argument("--effort", choices=EFFORT_LEVELS, help="Default effort for a CLI profile")
    agent_add.add_argument("--home", type=Path,
                           help="Existing CODEX_HOME or CLAUDE_CONFIG_DIR holding a separate sign-in")
    keys = agent_add.add_mutually_exclusive_group()
    keys.add_argument("--key-env", help="Name of an environment variable holding the API key")
    keys.add_argument("--prompt-key", action="store_true", help="Prompt once and store the key locally")
    agent_add.add_argument("--num-ctx", type=int, help="Ollama context window")
    for action in ("enable", "disable", "remove", "models"):
        agent_actions.add_parser(action).add_argument("name")

    memory = commands.add_parser("memory")
    memory_commands = memory.add_subparsers(dest="memory_command", required=True)
    add = memory_commands.add_parser("add")
    add.add_argument("--title", required=True)
    add.add_argument("--file", type=Path, required=True)
    add.add_argument("--scope", choices=("project", "global"), default="project")
    add.add_argument("--cwd", type=Path, default=Path.cwd())
    search = memory_commands.add_parser("search")
    search.add_argument("--query", required=True)
    search.add_argument("--cwd", type=Path, default=Path.cwd())
    listing = memory_commands.add_parser("list")
    listing.add_argument("--cwd", type=Path, default=Path.cwd())
    delete = memory_commands.add_parser("delete")
    delete.add_argument("--title", required=True)
    delete.add_argument("--scope", choices=("project", "global"), default="project")
    delete.add_argument("--cwd", type=Path, default=Path.cwd())

    history = commands.add_parser("history", help="Show recent worker runs recorded locally")
    history.add_argument("--limit", type=int, default=10)
    history.add_argument("--full", action="store_true", help="Include task packets and whole results")
    history.add_argument("--session", help="Show every run of one run, split, or discussion")

    run = commands.add_parser("run")
    run.add_argument("--agent", required=True, help="A built-in agent or registered profile name")
    run.add_argument("--task-file", type=Path, required=True)
    run.add_argument("--cwd", type=Path, default=Path.cwd())
    run.add_argument("--write", action="store_true")
    run.add_argument("--no-memory", action="store_true")
    run.add_argument("--model", help="Model for this run; 'auto' picks the newest listed Gemini")
    run.add_argument("--effort", choices=EFFORT_LEVELS, help="Reasoning effort for a CLI worker")

    split_command = commands.add_parser("split")
    split_input = split_command.add_mutually_exclusive_group(required=True)
    split_input.add_argument("--plan", type=Path)
    split_input.add_argument("--interactive", action="store_true")
    split_command.add_argument("--cwd", type=Path, default=Path.cwd())
    split_command.add_argument("--no-memory", action="store_true")

    discussion = commands.add_parser("discuss")
    discussion.add_argument("--agents", help="Comma-separated names; default: all enabled, ready agents")
    discussion.add_argument("--task-file", type=Path, required=True)
    discussion.add_argument("--cwd", type=Path, default=Path.cwd())
    discussion.add_argument("--rounds", type=int, choices=(1, 2), default=2)
    discussion.add_argument("--no-memory", action="store_true")
    discussion.add_argument("--model", action="append", default=[], metavar="NAME=MODEL")
    discussion.add_argument("--effort", action="append", default=[], metavar="NAME=LEVEL")
    for command in (run, discussion):
        command.add_argument("--allow-path", action="append", default=[], type=Path,
                             help="Give API workers read-only access to this path inside --cwd")
    for command in (run, split_command, discussion):
        command.add_argument("--out", type=Path, help="Append JSONL results to this file")
        command.add_argument("--detach", action="store_true", help="Run in background; requires --out")
    args = parser.parse_args()

    if args.command == "split" and args.interactive and args.detach:
        parser.error("Interactive split runs in the foreground; use --plan for detached work")

    if args.command in ("run", "split", "discuss") and args.out and not args.detach:
        out = args.out.expanduser().resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("")

    if args.command in ("run", "split", "discuss") and args.detach:
        if not args.out:
            parser.error("--detach requires --out")
        out = args.out.expanduser().resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("")
        error_log = out.with_name(out.name + ".errors.log")
        with error_log.open("w") as errors:
            process = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()),
                 *[argument for argument in sys.argv[1:] if argument != "--detach"]],
                cwd=Path.cwd(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=errors, start_new_session=True,
            )
        print(json.dumps({"pid": process.pid, "out": str(out), "errors": str(error_log)}))
        return

    if args.command == "status":
        print(json.dumps(agent_listing(args.check_login), indent=2, ensure_ascii=False))
    elif args.command == "agent":
        if args.agent_command == "models":
            print(json.dumps(list_models(args.name), indent=2, ensure_ascii=False))
        else:
            manage_agent(args)
    elif args.command == "history":
        print(json.dumps(show_history(args.limit, args.full, args.session), indent=2, ensure_ascii=False))
    elif args.command == "memory":
        cwd = args.cwd.expanduser().resolve()
        if args.memory_command == "add":
            with database() as connection:
                connection.execute(
                    "INSERT INTO memories (scope, project, title, body) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (scope, project, title) DO UPDATE SET body = excluded.body",
                    (args.scope, project_key(cwd) if args.scope == "project" else "",
                     args.title, args.file.read_text()),
                )
            print(f"Saved {args.scope} memory: {args.title}")
        elif args.memory_command == "search":
            print(json.dumps([{"scope": scope, "title": title, "body": body}
                              for _, scope, title, body in find_memory(cwd, args.query)],
                             indent=2, ensure_ascii=False))
        elif args.memory_command == "list":
            if not DB_PATH.exists():
                print("[]")
            else:
                with database() as connection:
                    rows = connection.execute(
                        "SELECT scope, title, body FROM memories "
                        "WHERE scope = 'global' OR (scope = 'project' AND project = ?) "
                        "ORDER BY scope, title", (project_key(cwd),),
                    ).fetchall()
                print(json.dumps([{"scope": scope, "title": title, "body": body}
                                  for scope, title, body in rows], indent=2, ensure_ascii=False))
        else:
            with database() as connection:
                cursor = connection.execute(
                    "DELETE FROM memories WHERE scope = ? AND project = ? AND title = ?",
                    (args.scope, project_key(cwd) if args.scope == "project" else "", args.title),
                )
            print(f"Deleted {cursor.rowcount} memory entry")
    elif args.command == "run":
        out = args.out.expanduser().resolve() if args.out else None
        cwd = args.cwd.expanduser().resolve()
        session = uuid4().hex[:12]
        emit({"session": session, "agent": args.agent,
              **safe_worker(args.agent, args.task_file.read_text(), cwd, args.write, not args.no_memory,
                            session=session, model=args.model, effort=args.effort,
                            allowed=shared_paths(cwd, args.allow_path))}, out)
        if out:
            emit({"status": "complete"}, out)
    elif args.command == "split":
        out = args.out.expanduser().resolve() if args.out else None
        if args.interactive:
            split_interactive(args.cwd.expanduser().resolve(), not args.no_memory, out)
        else:
            split(args.plan.expanduser().resolve(), args.cwd, not args.no_memory, out)
        if out:
            emit({"status": "complete"}, out)
    else:
        agents = [name.strip() for name in args.agents.split(",")] if args.agents else available_agents()
        if len(agents) < 2 or len(agents) != len(set(agents)):
            raise ValueError("Discuss needs at least two distinct enabled agents")
        for name in agents:
            config = agent_config(name)
            if not agent_ready(name, config):
                raise ValueError(f"Agent '{name}' is disabled or not ready; run 'agent list'")
        models = worker_options(args.model, agents, "model")
        efforts = worker_options(args.effort, agents, "effort")
        out = args.out.expanduser().resolve() if args.out else None
        cwd = args.cwd.expanduser().resolve()
        discuss(agents, args.task_file.read_text(), cwd, args.rounds, not args.no_memory, out,
                models, efforts, shared_paths(cwd, args.allow_path))
        if out:
            emit({"status": "complete"}, out)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        if "--out" in sys.argv:
            output_index = sys.argv.index("--out") + 1
            if output_index < len(sys.argv):
                emit({"status": "failed", "error": f"{type(error).__name__}: {error}"},
                     Path(sys.argv[output_index]).expanduser().resolve())
        raise
