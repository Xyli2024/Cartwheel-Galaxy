import json
import os
from argparse import Namespace
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import cartwheel


ROOT = Path(__file__).resolve().parents[1]
LISTING = """Fetching available models...
gemini-4-pro-high\tGemini 4 Pro (High)
gemini-4-pro-low\tGemini 4 Pro (Low)
gemini-3.8-flash-high\tGemini 3.8 Flash (High)
other-model-medium\tSomething else
"""


def fake_cli(directory, name, body):
    """Write a stand-in executable that records its arguments and environment."""
    path = directory / name
    path.write_text(f"#!{sys.executable}\nimport json, os, sys\n{body}\n")
    path.chmod(0o700)
    return path


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name).resolve()
        self.state = self.root / "state"
        self.bin = self.root / "bin"
        self.project = self.root / "project"
        for directory in (self.bin, self.project):
            directory.mkdir()
        self._patches = [patch.object(cartwheel, "STATE_DIR", self.state),
                         patch.object(cartwheel, "DB_PATH", self.state / "memory.sqlite3"),
                         patch.object(cartwheel, "AGENTS_PATH", self.state / "agents.json"),
                         patch.object(cartwheel, "KEYS_PATH", self.state / "keys.json"),
                         patch.dict(os.environ, {"PATH": f"{self.bin}:{os.environ['PATH']}"})]
        for item in self._patches:
            item.start()

    def tearDown(self):
        for item in reversed(self._patches):
            item.stop()
        self._directory.cleanup()

    def add(self, name, kind, **options):
        values = {"agent_command": "add", "name": name, "type": kind, "url": None, "model": None,
                  "effort": None, "home": None, "key_env": None, "prompt_key": False, "num_ctx": None}
        cartwheel.manage_agent(Namespace(**{**values, **options}))

    def test_choose_gemini_model_prefers_newest_family_and_matching_effort(self):
        self.assertEqual(cartwheel.choose_gemini_model(LISTING), "gemini-4-pro-high")
        self.assertEqual(cartwheel.choose_gemini_model(LISTING, "low"), "gemini-4-pro-low")
        self.assertEqual(cartwheel.choose_gemini_model("gemini-3.8-flash-medium x\n"), "gemini-3.8-flash-medium")
        with self.assertRaises(RuntimeError):
            cartwheel.choose_gemini_model("Fetching available models...\nother-model x\n")

    def test_gemini_worker_uses_signed_in_cli_and_review_permissions(self):
        record = self.root / "gemini.json"
        fake_cli(self.bin, "agy", f"""
if sys.argv[1:] == ["models"]:
    print({LISTING!r})
    sys.exit(0)
json.dump({{"argv": sys.argv[1:], "key": os.environ.get("GEMINI_API_KEY")}}, open({str(record)!r}, "w"))
print(json.dumps({{"status": "SUCCESS", "response": "gemini reply"}}))
""")
        with patch.dict(os.environ, {"GEMINI_API_KEY": "should-not-pass"}):
            outcome = cartwheel.worker("gemini", "Review the plan", self.project, use_memory=False)
        self.assertEqual(outcome, {"result": "gemini reply", "model": "gemini-4-pro-high", "effort": None})
        call = json.loads(record.read_text())
        self.assertIsNone(call["key"])
        argv = call["argv"]
        self.assertEqual(argv[argv.index("--mode") + 1], "plan")
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertIn("write_file(*)", settings["permissions"]["deny"])
        self.assertIn(f"The delegated workspace is {self.project}", argv[-1])

        cartwheel.worker("gemini", "Fix it", self.project, write=True, use_memory=False,
                         model="gemini-3.8-flash-high", effort="medium")
        argv = json.loads(record.read_text())["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-3.8-flash-high")
        self.assertEqual(argv[argv.index("--effort") + 1], "medium")
        self.assertEqual(argv[argv.index("--mode") + 1], "accept-edits")
        with self.assertRaises(ValueError):
            cartwheel.worker("gemini", "x", self.project, use_memory=False, model="gpt-x")

    def test_gemini_failure_hides_raw_diagnostics(self):
        fake_cli(self.bin, "agy", "sys.stderr.write('token=secret-value'); sys.exit(3)")
        with self.assertRaises(RuntimeError) as failure:
            cartwheel.worker("gemini", "x", self.project, use_memory=False, model="gemini-4-pro-high")
        self.assertNotIn("secret-value", str(failure.exception))

    def test_codex_profile_runs_with_its_own_home_model_and_effort(self):
        second = self.root / "second-codex-home"
        second.mkdir()
        fake_cli(self.bin, "codex", """
print(json.dumps({"home": os.environ.get("CODEX_HOME"), "key": os.environ.get("OPENAI_API_KEY"),
                  "argv": sys.argv[1:]}))
""")
        self.add("codex-second", "codex", home=second, model="model-b", effort="high")
        environment = {"CODEX_HOME": str(self.root / "default-home"), "OPENAI_API_KEY": "default-key"}
        with patch.dict(os.environ, environment):
            profile = cartwheel.worker("codex-second", "task", self.project, use_memory=False)
            default = cartwheel.worker("codex", "task", self.project, use_memory=False)
            override = cartwheel.worker("codex-second", "task", self.project, use_memory=False,
                                        model="model-c", effort="low")
        reply = json.loads(profile["result"])
        self.assertEqual((reply["home"], reply["key"]), (str(second), None))
        self.assertIn("--model", reply["argv"])
        self.assertIn('model_reasoning_effort="high"', reply["argv"])
        self.assertEqual((profile["model"], profile["effort"]), ("model-b", "high"))
        self.assertEqual(json.loads(default["result"])["home"], environment["CODEX_HOME"])
        self.assertEqual((override["model"], override["effort"]), ("model-c", "low"))
        self.assertIn('model_reasoning_effort="low"', json.loads(override["result"])["argv"])

    def test_profile_validation(self):
        with self.assertRaises(ValueError):
            self.add("gem2", "gemini", home=self.root)
        with self.assertRaises(ValueError):
            self.add("codex2", "codex", home=self.root / "missing")
        with self.assertRaises(ValueError):
            self.add("api2", "api", url="https://example.invalid/v1/chat/completions", model="m", effort="high")
        with self.assertRaises(ValueError):
            self.add("gemini", "gemini")
        self.add("claude-second", "claude", home=self.root)
        self.assertEqual(cartwheel.agent_config("claude-second")["home"], str(self.root))
        self.add("api3", "api", url="https://example.invalid/v1/chat/completions", model="m")
        with self.assertRaises(ValueError):
            cartwheel.worker("api3", "x", self.project, use_memory=False, effort="high")

    def test_claude_profile_gets_its_config_directory(self):
        record = self.root / "claude.json"
        fake_cli(self.bin, "claude", f"""
json.dump({{"dir": os.environ.get("CLAUDE_CONFIG_DIR"), "effort": os.environ.get("CLAUDE_CODE_EFFORT_LEVEL"),
           "argv": sys.argv[1:]}}, open({str(record)!r}, "w"))
print(json.dumps({{"result": "claude reply"}}))
""")
        self.add("claude-second", "claude", home=self.root)
        outcome = cartwheel.worker("claude-second", "x", self.project, use_memory=False, effort="max")
        call = json.loads(record.read_text())
        self.assertEqual(outcome["result"], "claude reply")
        self.assertEqual((call["dir"], call["effort"]), (str(self.root), "max"))
        self.assertIn("Edit,Write,Bash,NotebookEdit", call["argv"])

    def test_api_worker_reads_only_shared_files(self):
        (self.project / "notes").mkdir()
        (self.project / "notes" / "plan.md").write_text("alpha line\nbeta line\n")
        (self.project / ".env").write_text("SECRET=1\n")
        (self.project / "private.md").write_text("not shared\n")
        allowed = [self.project / "notes"]
        self.assertEqual(cartwheel.file_tool(self.project, allowed, "list_files", {"directory": "notes"}),
                         "notes/plan.md")
        self.assertIn("beta line", cartwheel.file_tool(self.project, allowed, "read_file", {"path": "notes/plan.md"}))
        self.assertEqual(cartwheel.file_tool(self.project, allowed, "search_text", {"text": "beta"}),
                         "notes/plan.md:2:beta line")
        for path in ("private.md", ".env", "../outside.md"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                cartwheel.file_tool(self.project, allowed, "read_file", {"path": path})

        replies = iter([
            {"choices": [{"message": {"content": None, "tool_calls": [
                {"id": "1", "function": {"name": "read_file", "arguments": '{"path": "notes/plan.md"}'}},
                {"id": "2", "function": {"name": "read_file", "arguments": '{"path": "private.md"}'}}]}}]},
            {"choices": [{"message": {"content": "done"}}]},
        ])
        payloads = []

        def post(url, headers, payload):
            payloads.append(json.loads(json.dumps(payload)))
            return next(replies)

        config = {"type": "api", "url": "https://example.invalid/v1/chat/completions", "model": "m"}
        with patch.object(cartwheel, "post_json", side_effect=post):
            self.assertEqual(cartwheel.run_model("api", config, "Review", None, self.project, allowed), "done")
        self.assertIn("tools", payloads[0])
        tool_messages = [message["content"] for message in payloads[1]["messages"] if message["role"] == "tool"]
        self.assertIn("alpha line", tool_messages[0])
        self.assertIn("Tool error", tool_messages[1])
        with patch.object(cartwheel, "post_json", return_value={"choices": [{"message": {"content": "x"}}]}) as plain:
            cartwheel.run_model("api", config, "Review")
        self.assertNotIn("tools", plain.call_args.args[2])

    def test_history_records_runs_and_can_be_disabled(self):
        fake_cli(self.bin, "codex", "print('codex reply')")
        task = self.root / "task.md"
        task.write_text("Summarize the module")
        cli = [sys.executable, "-B", str(ROOT / "scripts" / "cartwheel.py")]
        environment = {**os.environ, "CARTWHEEL_HOME": str(self.state)}
        result = subprocess.run([*cli, "run", "--agent", "codex", "--task-file", str(task),
                                 "--cwd", str(self.project), "--effort", "medium"],
                                capture_output=True, text=True, env=environment, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        reply = json.loads(result.stdout)
        self.assertEqual((reply["result"], reply["effort"]), ("codex reply", "medium"))
        history = subprocess.run([*cli, "history", "--session", reply["session"]],
                                 capture_output=True, text=True, env=environment, timeout=30)
        entries = json.loads(history.stdout)
        self.assertEqual(len(entries), 1)
        self.assertEqual((entries[0]["agent"], entries[0]["status"]), ("codex", "completed"))
        self.assertIn("Summarize the module", entries[0]["task"])
        self.assertEqual((self.state / "memory.sqlite3").stat().st_mode & 0o777, 0o600)

        subprocess.run([*cli, "run", "--agent", "codex", "--task-file", str(task), "--cwd", str(self.project)],
                       capture_output=True, text=True, env={**environment, "CARTWHEEL_HISTORY": "0"}, timeout=30)
        recent = json.loads(subprocess.run([*cli, "history"], capture_output=True, text=True,
                                           env=environment, timeout=30).stdout)
        self.assertEqual(len(recent), 1)
        self.assertNotIn("task", recent[0])

    def test_discussion_passes_per_agent_models_and_efforts(self):
        calls = {}

        def worker(agent, task, cwd, write=False, memory=True, **options):
            calls[agent] = options
            return {"result": "view"}

        with patch.object(cartwheel, "worker", side_effect=worker):
            cartwheel.discuss(["codex", "gemini"], "context", self.project, 1,
                              models={"gemini": "gemini-4-pro-high"}, efforts={"codex": "xhigh"})
        self.assertEqual(calls["gemini"]["model"], "gemini-4-pro-high")
        self.assertEqual(calls["codex"]["effort"], "xhigh")
        self.assertIsNone(calls["codex"]["model"])
        options = cartwheel.worker_options(["codex=model-a"], ["codex", "gemini"], "model")
        self.assertEqual(options, {"codex": "model-a"})
        for values in (["claude=x"], ["codex=x", "codex=y"], ["codex"]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                cartwheel.worker_options(values, ["codex", "gemini"], "model")
        with self.assertRaises(ValueError):
            cartwheel.worker_options(["codex=extreme"], ["codex"], "effort")

    def test_split_plan_carries_model_and_effort(self):
        plan = self.root / "plan.json"
        plan.write_text(json.dumps({"parts": [
            {"name": "a", "agent": "gemini", "task": "A", "model": "auto", "effort": "low"},
            {"name": "b", "agent": "codex", "task": "B"}]}))
        seen = {}

        def worker(agent, task, cwd, write=False, memory=True, **options):
            seen[agent] = options
            return {"result": task}

        with patch.object(cartwheel, "worker", side_effect=worker):
            cartwheel.split(plan, self.project)
        self.assertEqual((seen["gemini"]["model"], seen["gemini"]["effort"]), ("auto", "low"))
        self.assertIsNone(seen["codex"]["effort"])

    def test_status_reports_gemini_and_codex_login(self):
        fake_cli(self.bin, "agy", "print('ok')")
        fake_cli(self.bin, "codex", "print('Logged in using ChatGPT')")
        listing = {item["name"]: item for item in cartwheel.agent_listing(check_login=True)}
        self.assertTrue(listing["gemini"]["ready"])
        self.assertTrue(listing["codex"]["signed_in"])
        self.assertNotIn("signed_in", listing["gemini"])


if __name__ == "__main__":
    unittest.main()
