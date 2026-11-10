#!/usr/bin/env python3
"""Small, host-neutral bridge for a lead agent and its workers."""

import argparse
from contextlib import contextmanager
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


STATE_DIR = Path(os.environ.get("CARTWHEEL_HOME", Path.home() / ".cartwheel")).expanduser()
DB_PATH = STATE_DIR / "memory.sqlite3"
AGENTS_PATH = STATE_DIR / "agents.json"
KEYS_PATH = STATE_DIR / "keys.json"
CLI_AGENTS = ("codex", "claude")
RESERVED_NAMES = (*CLI_AGENTS, "api", "local")
WORKER_TIMEOUT = int(os.environ.get("CARTWHEEL_TIMEOUT", "3600"))
STOPWORDS = {"about", "after", "again", "also", "and", "are", "can", "for", "from",
             "have", "into", "its", "our", "that", "the", "their", "this", "with",
             "you", "your"}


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
        return bool(shutil.which(config["type"]))
    if config["type"] == "api":
        if not config.get("url") or not config.get("model"):
            return False
        key_env = config.get("key_env")
        return not key_env or bool(os.environ.get(key_env) or read_json(KEYS_PATH, {}).get(name))
    return bool(config.get("model"))


def available_agents():
    return [name for name in agent_names() if agent_ready(name, agent_config(name))]


def agent_listing():
    return [{"name": name, "type": config["type"], "model": config.get("model"),
             "enabled": config.get("enabled", True), "ready": agent_ready(name, config)}
            for name in agent_names() for config in [agent_config(name)]]


def manage_agent(args):
    saved = registry()
    if args.agent_command == "list":
        print(json.dumps(agent_listing(), indent=2, ensure_ascii=False))
        return
    name = args.name
    if args.agent_command == "add":
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", name) or name in RESERVED_NAMES:
            raise ValueError("Choose a lowercase name other than codex, claude, api, or local")
        if (args.prompt_key or args.key_env) and args.type != "api":
            raise ValueError("Only API profiles accept an API key")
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


def project_key(cwd):
    result = subprocess.run(
        ["git", "-C", str(cwd), "rev-parse", "--git-common-dir"],
        capture_output=True, text=True, check=False,
    ) if shutil.which("git") else None
    return str((cwd / result.stdout.strip()).resolve()) if result and result.returncode == 0 else str(cwd.resolve())


@contextmanager
def database():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS memories ("
        "scope TEXT NOT NULL, project TEXT NOT NULL, title TEXT NOT NULL, "
        "body TEXT NOT NULL, PRIMARY KEY (scope, project, title))"
    )
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def terms(text):
    words = [word for word in re.findall(r"[a-z0-9_]{3,}", text.lower())
             if word not in STOPWORDS]
    chinese = re.findall(r"[\u3400-\u9fff]+", text)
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


def run_cli(agent, prompt, cwd, write):
    if agent == "codex":
        command = ["codex", "exec", "--skip-git-repo-check", "--sandbox",
                   "workspace-write" if write else "read-only", "-C", str(cwd), "-"]
        result = subprocess.run(command, input=prompt, capture_output=True, text=True,
                                timeout=WORKER_TIMEOUT, check=False)
        if result.returncode:
            raise RuntimeError(f"Codex CLI failed (exit {result.returncode}): {result.stderr[-1000:]}")
        return result.stdout.strip()
    allowed = "Read,Glob,Grep,Edit,Write,Bash" if write else "Read,Glob,Grep"
    disallowed = "NotebookEdit" if write else "Edit,Write,Bash,NotebookEdit"
    command = ["claude", "-p", "--output-format", "json",
               "--permission-mode", "dontAsk", "--allowedTools", allowed,
               "--disallowedTools", disallowed]
    environment = os.environ.copy()
    environment.pop("CLAUDECODE", None)
    result = subprocess.run(command, input=prompt, cwd=cwd, env=environment,
                            capture_output=True, text=True,
                            timeout=WORKER_TIMEOUT, check=False)
    if result.returncode:
        raise RuntimeError(f"Claude Code failed (exit {result.returncode}): {result.stderr[-1000:]}")
    reply = json.loads(result.stdout)
    if reply.get("is_error"):
        raise RuntimeError(f"Claude Code reported: {reply.get('result', 'unknown error')}")
    return reply.get("result", "")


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


def run_model(name, config, prompt):
    if config["type"] == "api":
        url = config["url"]
        model = config["model"]
        key = os.environ.get(config.get("key_env") or "") or read_json(KEYS_PATH, {}).get(name)
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        response = post_json(url, headers, {"model": model, "messages": [
            {"role": "user", "content": prompt}]})
        return response["choices"][0]["message"]["content"]
    url = config["url"]
    model = config["model"]
    num_ctx = config.get("num_ctx")
    response = post_json(url, {}, {"model": model, "stream": False, "messages": [
        {"role": "user", "content": prompt}],
        **({"options": {"num_ctx": int(num_ctx)}} if num_ctx else {})})
    return response["message"]["content"]


def worker(agent, task, cwd, write=False, use_memory=True):
    config = agent_config(agent)
    if not config.get("enabled", True):
        raise ValueError(f"Agent '{agent}' is disabled")
    if not agent_ready(agent, config):
        raise RuntimeError(f"Agent '{agent}' is not ready; run 'agent list'")
    if write and config["type"] in ("api", "local"):
        raise ValueError(f"{agent} is text-only; choose a CLI agent for edits")
    prompt = packet(task, cwd, use_memory)
    return (run_cli(config["type"], prompt, cwd, write)
            if config["type"] in CLI_AGENTS else run_model(agent, config, prompt))


def safe_worker(agent, task, cwd, write=False, use_memory=True):
    try:
        return {"result": worker(agent, task, cwd, write, use_memory)}
    except Exception as error:
        return {"error": f"{type(error).__name__}: {error}"}


def emit(event, out=None):
    line = json.dumps(event, ensure_ascii=False)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("a") as stream:
            stream.write(line + "\n")
    else:
        print(line, flush=True)


def execute_parts(jobs, out=None):
    writable_dirs = []
    for _, _, _, cwd, write, _ in jobs:
        if write:
            writable_dirs.append(cwd)
    if any(first == second or first in second.parents or second in first.parents
           for index, first in enumerate(writable_dirs) for second in writable_dirs[index + 1:]):
        raise ValueError("Writable parts need separate worktrees or directories")
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {pool.submit(safe_worker, agent, task, cwd, write, memory): (name, agent)
                   for name, agent, task, cwd, write, memory in jobs}
        results = []
        for future in as_completed(futures):
            name, agent = futures[future]
            item = {"part": name, "agent": agent, **future.result()}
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
        jobs.append((part["name"], part["agent"], task, cwd, part.get("write", False),
                     part.get("memory", use_memory)))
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
        jobs.append((f"part-{len(jobs) + 1}", agent, task, cwd, write, use_memory))
    if not jobs:
        raise ValueError("No parts were entered")
    return execute_parts(jobs, out)


def discuss(agents, task, cwd, rounds, use_memory=True, out=None):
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
            futures = {pool.submit(safe_worker, agent, f"You are {agent}.\n\n{prompt}",
                                   cwd, False, use_memory): agent for agent in agents}
            for future in as_completed(futures):
                item = {"round": round_number, "agent": futures[future], **future.result()}
                emit(item, out)
                views.append(item)
    return views


def main():
    parser = argparse.ArgumentParser(description="Coordinate workers with scoped context")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")

    agents_command = commands.add_parser("agent", help="Register and manage worker profiles")
    agent_actions = agents_command.add_subparsers(dest="agent_command", required=True)
    agent_actions.add_parser("list")
    agent_add = agent_actions.add_parser("add")
    agent_add.add_argument("name")
    agent_add.add_argument("--type", choices=("api", "local"), required=True)
    agent_add.add_argument("--url")
    agent_add.add_argument("--model", required=True)
    keys = agent_add.add_mutually_exclusive_group()
    keys.add_argument("--key-env", help="Name of an environment variable holding the API key")
    keys.add_argument("--prompt-key", action="store_true", help="Prompt once and store the key locally")
    agent_add.add_argument("--num-ctx", type=int, help="Ollama context window")
    for action in ("enable", "disable", "remove"):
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

    run = commands.add_parser("run")
    run.add_argument("--agent", required=True, help="A built-in agent or registered profile name")
    run.add_argument("--task-file", type=Path, required=True)
    run.add_argument("--cwd", type=Path, default=Path.cwd())
    run.add_argument("--write", action="store_true")
    run.add_argument("--no-memory", action="store_true")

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
        print(json.dumps(agent_listing(), indent=2, ensure_ascii=False))
    elif args.command == "agent":
        manage_agent(args)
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
        emit({"agent": args.agent, **safe_worker(args.agent, args.task_file.read_text(),
             args.cwd.expanduser().resolve(), args.write, not args.no_memory)}, out)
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
        out = args.out.expanduser().resolve() if args.out else None
        discuss(agents, args.task_file.read_text(), args.cwd.expanduser().resolve(),
                args.rounds, not args.no_memory, out)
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
