import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
import sys
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

from scripts import cartwheel


def echo(agent, task, cwd, write=False, memory=True, **options):
    return {"result": task}


class CartwheelTests(unittest.TestCase):
    def setUp(self):
        # Keep every test's registry, memory and run history out of the real state directory.
        self._state = tempfile.TemporaryDirectory()
        root = Path(self._state.name)
        self._patches = [patch.object(cartwheel, "STATE_DIR", root),
                         patch.object(cartwheel, "DB_PATH", root / "memory.sqlite3"),
                         patch.object(cartwheel, "AGENTS_PATH", root / "agents.json"),
                         patch.object(cartwheel, "KEYS_PATH", root / "keys.json")]
        for item in self._patches:
            item.start()

    def tearDown(self):
        for item in reversed(self._patches):
            item.stop()
        self._state.cleanup()

    def test_register_disable_enable_and_remove_api(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(cartwheel, "STATE_DIR", root), patch.object(
                cartwheel, "AGENTS_PATH", root / "agents.json"
            ), patch.object(cartwheel, "KEYS_PATH", root / "keys.json"):
                add = Namespace(agent_command="add", name="model_a", type="api",
                                url="https://example.invalid/v1/chat/completions",
                                model="example-model", key_env=None, prompt_key=True, num_ctx=None)
                with patch.object(cartwheel, "getpass", return_value="test-key"):
                    cartwheel.manage_agent(add)
                self.assertNotIn("test-key", (root / "agents.json").read_text())
                self.assertEqual(cartwheel.read_json(root / "keys.json", {})["model_a"], "test-key")
                self.assertEqual((root / "keys.json").stat().st_mode & 0o777, 0o600)
                self.assertIn("model_a", cartwheel.available_agents())

                changed = Namespace(agent_command="add", name="model_a", type="api",
                                    url="https://other.example.invalid/v1/chat/completions",
                                    model="other-model", key_env="NEW_KEY", prompt_key=False,
                                    num_ctx=None)
                cartwheel.manage_agent(changed)
                self.assertNotIn("model_a", cartwheel.read_json(root / "keys.json", {}))
                with patch.dict("os.environ", {"NEW_KEY": "new-test-key"}):
                    self.assertIn("model_a", cartwheel.available_agents())

                cartwheel.manage_agent(Namespace(agent_command="disable", name="model_a"))
                self.assertNotIn("model_a", cartwheel.available_agents())
                cartwheel.manage_agent(Namespace(agent_command="enable", name="model_a"))
                with patch.dict("os.environ", {"NEW_KEY": "new-test-key"}):
                    self.assertIn("model_a", cartwheel.available_agents())
                cartwheel.manage_agent(Namespace(agent_command="remove", name="model_a"))
                self.assertNotIn("model_a", cartwheel.agent_names())
                self.assertNotIn("model_a", cartwheel.read_json(root / "keys.json", {}))

    def test_named_api_uses_its_own_model_and_key(self):
        config = {"type": "api", "url": "https://example.invalid/chat/completions",
                  "model": "specific-model", "key_env": None}
        with tempfile.TemporaryDirectory() as directory, patch.object(
            cartwheel, "STATE_DIR", Path(directory)
        ), patch.object(cartwheel, "KEYS_PATH", Path(directory) / "keys.json"), patch.object(
            cartwheel, "post_json", return_value={
            "choices": [{"message": {"content": "reply"}}]
        }) as request:
            cartwheel.save_json(Path(directory) / "keys.json", {"model_a": "test-key"})
            result = cartwheel.run_model("model_a", config, "question")
        self.assertEqual(result, "reply")
        self.assertEqual(request.call_args.args[1], {"Authorization": "Bearer test-key"})
        self.assertEqual(request.call_args.args[2]["model"], "specific-model")

    def test_memory_stays_scoped_and_matches_task(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first"
            second = root / "second"
            first.mkdir()
            second.mkdir()
            with patch.object(cartwheel, "STATE_DIR", root / "state"), patch.object(
                cartwheel, "DB_PATH", root / "state" / "memory.sqlite3"
            ), patch.object(cartwheel, "project_key", side_effect=lambda cwd: str(cwd)):
                with cartwheel.database() as connection:
                    connection.executemany(
                        "INSERT INTO memories VALUES (?, ?, ?, ?)",
                        [("project", str(first), "Cache decision", "Use Redis for cache"),
                         ("project", str(second), "Cache decision", "Use files for cache"),
                         ("global", "", "Style", "Keep responses concise")],
                    )
                self.assertIn("Use Redis", cartwheel.packet("Review the cache decision", first))
                self.assertNotIn("Use files", cartwheel.packet("Review the cache decision", first))
                self.assertEqual(cartwheel.packet("Unrelated task", first), "Unrelated task")

    def test_split_sends_distinct_context_to_each_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.md").write_text("Context A")
            (root / "b.md").write_text("Context B")
            plan = root / "plan.json"
            plan.write_text('{"parts": ['
                            '{"name": "a", "agent": "codex", "task_file": "a.md"},'
                            '{"name": "b", "agent": "claude", "task_file": "b.md"}]}')
            with patch.object(cartwheel, "worker", side_effect=echo):
                result = cartwheel.split(plan, root)
            self.assertEqual({part["part"]: part["result"] for part in result},
                             {"a": "Context A", "b": "Context B"})

    def test_discussion_shares_attributed_views_in_second_round(self):
        with patch.object(cartwheel, "worker", side_effect=echo):
            result = cartwheel.discuss(["codex", "claude"], "Full context", Path("."), 2)
        self.assertEqual(len(result), 4)
        first_round = {part["agent"]: part["result"] for part in result if part["round"] == 1}
        second_round = {part["agent"]: part["result"] for part in result if part["round"] == 2}
        self.assertEqual(first_round["codex"], "You are codex.\n\nFull context")
        self.assertIn("codex: You are codex.", second_round["claude"])
        self.assertIn("claude: You are claude.", second_round["codex"])

    def test_failed_worker_keeps_other_result(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.md").write_text("A")
            (root / "b.md").write_text("B")
            plan = root / "plan.json"
            plan.write_text('{"parts": ['
                            '{"name": "a", "agent": "codex", "task_file": "a.md"},'
                            '{"name": "b", "agent": "claude", "task_file": "b.md"}]}')

            def worker(agent, task, cwd, write, memory, **options):
                if agent == "codex":
                    raise RuntimeError("worker unavailable")
                return {"result": "finished"}

            with patch.object(cartwheel, "worker", side_effect=worker):
                result = cartwheel.split(plan, root)
            by_part = {part["part"]: part for part in result}
            self.assertIn("worker unavailable", by_part["a"]["error"])
            self.assertEqual(by_part["b"]["result"], "finished")

    def test_interactive_split_collects_tasks_until_stop(self):
        answers = iter(["codex", "Task one", "END", "n", "", "claude", "Task two",
                        "END", "n", "", "done"])
        with patch("builtins.input", side_effect=lambda prompt="": next(answers)), patch.object(
            cartwheel, "worker", side_effect=echo
        ):
            result = cartwheel.split_interactive(Path.cwd())
        self.assertEqual({part["agent"]: part["result"] for part in result},
                         {"codex": "Task one", "claude": "Task two"})

    def test_discuss_uses_all_ready_agents_when_no_subset_given(self):
        with tempfile.TemporaryDirectory() as directory:
            task = Path(directory) / "task.md"
            task.write_text("Shared context")
            with patch.object(sys, "argv", ["cartwheel.py", "discuss", "--task-file", str(task)]), patch.object(
                cartwheel, "available_agents", return_value=["codex", "claude", "model_a"]
            ), patch.object(cartwheel, "agent_config", return_value={"type": "api", "enabled": True,
                                                                      "url": "https://example.invalid", "model": "m"}), patch.object(
                cartwheel, "agent_ready", return_value=True
            ), patch.object(cartwheel, "discuss", return_value=[]) as discussion:
                cartwheel.main()
            self.assertEqual(discussion.call_args.args[0], ["codex", "claude", "model_a"])


if __name__ == "__main__":
    unittest.main()
