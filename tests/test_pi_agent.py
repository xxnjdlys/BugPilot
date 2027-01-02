"""The real Pi guard extension against a scripted OpenAI-compatible mock: no model, no network."""

import http.server
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from bugpilot import agents, isolation, pi_agent
from bugpilot.models import (
    DescriptionChoice,
    DescriptionDraft,
    DescriptionQuestion,
)
import pi_stub


REPORT = {
    "status": "modified",
    "analysis": "mock analysis",
    "summary": "mock summary",
    "verification": ["ran tests"],
    "subjects": [{"repository": "alpha", "subject": "fix: mock"}],
}


class Mock(http.server.BaseHTTPRequestHandler):
    """Replays scripted tool calls; the scenario is named in the prompt as SCENARIO:<name>."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"object":"list","data":[{"id":"mock-1"}]}')

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        scenario = "text"
        for message in body["messages"]:
            if message.get("role") != "user":
                continue
            content = message.get("content")
            text = (
                content
                if isinstance(content, str)
                else " ".join(
                    part.get("text", "")
                    for part in content or []
                    if isinstance(part, dict)
                )
            )
            if "SCENARIO:" in text:
                scenario = text.split("SCENARIO:", 1)[1].split()[0]
        self.server.scenarios.append(scenario)
        self.server.requests.append(body)
        steps = self.server.script[scenario]
        step = sum(
            1
            for m in body["messages"]
            if m.get("role") == "assistant" and m.get("tool_calls")
        )
        action = steps[min(step, len(steps) - 1)]
        if action == "401":
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                b'{"error":{"message":"Invalid API key provided","type":"invalid_request_error"}}'
            )
            return
        if action == "hang":
            time.sleep(30)
            return  # The timed-out Pi process has already closed its connection.
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        base = {
            "id": "chatcmpl-mock",
            "created": 1,
            "model": body.get("model", "mock-1"),
        }

        def send(obj):
            self.wfile.write(f"data: {json.dumps(obj)}\n\n".encode())

        if isinstance(action, dict):
            name, args = next(iter(action.items()))
            send(
                {
                    **base,
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "role": "assistant",
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": f"call-{step}",
                                        "type": "function",
                                        "function": {"name": name, "arguments": ""},
                                    }
                                ],
                            },
                            "finish_reason": None,
                        }
                    ],
                }
            )
            send(
                {
                    **base,
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "function": {"arguments": json.dumps(args)},
                                    }
                                ]
                            },
                            "finish_reason": None,
                        }
                    ],
                }
            )
            send(
                {
                    **base,
                    "object": "chat.completion.chunk",
                    "choices": [
                        {"index": 0, "delta": {}, "finish_reason": "tool_calls"}
                    ],
                }
            )
        else:
            send(
                {
                    **base,
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "role": "assistant",
                                "content": action
                                if scenario == "draft"
                                else "plain answer",
                            },
                            "finish_reason": None,
                        }
                    ],
                }
            )
            send(
                {
                    **base,
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
            )
        self.wfile.write(b"data: [DONE]\n\n")


@unittest.skipUnless(
    pi_stub.available()
    and (
        (sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file())
        or (sys.platform == "linux" and isolation.host.probe_host().supported)
    ),
    "requires the real Pi and a working Seatbelt or Bubblewrap sandbox",
)
class PiAgentTest(unittest.TestCase):
    def setUp(self):
        # Resolve the real Node and Pi while HOME is still the user's.
        node, script = agents._program()
        # Pi's find/grep tools drive the `fd` binary; offline they cannot download it.
        fd = shutil.which("fd")
        self.fd = fd
        empty_bin = self.enterContext(tempfile.TemporaryDirectory())
        search_path = os.pathsep.join(
            [empty_bin, *([str(Path(fd).parent)] if fd else [])]
        )
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(
                os.environ,
                HOME=str(self.home),
                BUGPILOT_HOME=str(self.home / "data"),
                PATH=search_path,
            )
        )
        for key in ("BUGPILOT_WORKTREES", "BUGPILOT_CACHE"):
            os.environ.pop(key, None)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Mock)
        self.server.requests = []
        self.server.scenarios = []
        home = str(self.home)
        self.server.script = {
            "text": ["text"],
            "report": [{"bugpilot_report": REPORT}],
            "escape": [
                {"read": {"path": f"{home}/.pi/agent/auth.json"}},
                {"read": {"path": "../other-task/secret.txt"}},
                {"read": {"path": "link-out/secret.txt"}},
                {"read": {"path": "~/.pi/agent/auth.json"}},
                {"read": {"path": "@/private/etc/hosts"}},
                {"read": {"path": "in-task.txt"}},
                {"write": {"path": "link-out/new.txt", "content": "x"}},
                {"write": {"path": "link-out/newdir/deeper/file.txt", "content": "x"}},
                {"write": {"path": "fresh/dir/file.txt", "content": "ok"}},
                {"ls": {"path": "."}},
                *(
                    [{"find": {"pattern": "*.txt"}}, {"grep": {"pattern": "in-task"}}]
                    if self.fd
                    else []
                ),
                {
                    "edit": {
                        "path": ".git/config",
                        "edits": [{"oldText": "a", "newText": "b"}],
                    }
                },
                {"bugpilot_report": REPORT},
            ],
            "bash": [
                {"bash": {"command": f"cat {home}/.pi/agent/auth.json; echo EXIT=$?"}},
                {"bash": {"command": "cat ../other-task/secret.txt; echo EXIT=$?"}},
                {
                    "bash": {
                        "command": 'touch "$npm_config_cache/.probe" && echo CACHE_OK; echo HOME=$HOME; echo REALPATH=$(cd . && pwd -P); env | grep -c BUGPILOT_ || true'
                    }
                },
                {"bugpilot_report": REPORT},
            ],
            "error": ["401"],
            "hang": ["hang"],
            "bash-auth": [
                {
                    "bash": {
                        "command": f"cat {home}/custom/pi-agent/auth.json; echo EXIT=$?"
                    }
                },
                {
                    "bash": {
                        "command": f"cat {home}/custom/pi-agent/models.json; echo EXIT=$?"
                    }
                },
                {"bugpilot_report": REPORT},
            ],
            "browser": [
                {
                    "bash": {
                        "command": f'CHROME="{home}/.bugpilot/worktrees/bug-P0001-1/Fake Chrome.app/Contents/MacOS/Fake Chrome"; "$CHROME" --headless=new --screenshot=about.png about:blank'
                    }
                },
                {
                    "bash": {
                        "command": f'"{home}/.bugpilot/worktrees/bug-P0001-1/bin/open" -a "Fake Chrome" --args --headless http://127.0.0.1/'
                    }
                },
                {
                    "bash": {
                        "command": f'"{home}/.bugpilot/worktrees/bug-P0001-1/bin/open" "http://127.0.0.1:65535/"'
                    }
                },
                {
                    "bash": {
                        "command": f'"{home}/.bugpilot/worktrees/bug-P0001-1/bin/google-chrome" --headless about:blank'
                    }
                },
                {
                    "bash": {
                        "command": "echo chrome | grep -o chrome; ps -ax | grep -ci '[G]oogle Chrome'; echo NODE_PATH=$NODE_PATH; echo BROWSERS=$PLAYWRIGHT_BROWSERS_PATH"
                    }
                },
                {"bugpilot_report": REPORT},
            ],
            "leftover": [
                {"bash": {"command": "sleep 987.654 & echo started $!"}},
                {"bugpilot_report": REPORT},
            ],
            "leftover-hang": [
                {"bash": {"command": "sleep 987.655 & echo started $!"}},
                "hang",
            ],
        }
        # A second Pi agent directory outside ~/.pi, used to prove it is hidden from bash too.
        self.custom = self.home / "custom" / "pi-agent"
        self.custom.mkdir(parents=True)
        (self.custom / "auth.json").write_text(
            '{"mock":{"type":"api_key","key":"custom-key"}}'
        )
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        # The real layout under the temporary HOME: ~/.bugpilot/worktrees/<task> and a sibling.
        root = self.home / ".bugpilot" / "worktrees"
        (root / "other-task").mkdir(parents=True, mode=0o700)
        (root / "other-task" / "secret.txt").write_text("sibling worktree\n")
        self.task = root / "bug-P0001-1"
        self.task.mkdir(mode=0o700)
        (self.task / "in-task.txt").write_text("in-task line\n")
        (self.task / ".git").write_text("gitdir: /elsewhere\n")
        (self.task / "link-out").symlink_to("../other-task", target_is_directory=True)
        agent = self.home / ".pi" / "agent"
        agent.mkdir(parents=True)
        (agent / "auth.json").write_text('{"mock":{"type":"api_key","key":"mock-key"}}')
        (agent / "settings.json").write_text("{}")
        (agent / "AGENTS.md").write_text("# 全局协作规则\n")
        models = json.dumps(
            {
                "providers": {
                    "mock": {
                        "baseUrl": f"http://127.0.0.1:{self.port}/v1",
                        "apiKey": "mock-key",
                        "api": "openai-completions",
                        "models": [
                            {
                                "id": "mock-1",
                                "reasoning": True,
                                "input": ["text", "image"],
                            }
                        ],
                    }
                }
            }
        )
        (agent / "models.json").write_text(models)
        (self.custom / "models.json").write_text(models)
        self.runtime = agents.Runtime(
            agents.Profile("mock", "mock-1"), node, script, agent_dir=agent
        )
        self.session = self.home / "session"
        self.session.mkdir(mode=0o700)
        self.log = self.home / "logs" / "agent" / "run-1.log"

    def invoke(self, scenario, prompt="Fix the bug.", images=(), **kwargs):
        return pi_agent.invoke(
            self.runtime,
            self.session,
            list(images),
            f"{prompt}\nSCENARIO:{scenario}\n",
            task=(self.task, []),
            log=self.log,
            **kwargs,
        )

    def tool_results(self):
        """Every tool result the mock received so far, in call order: (tool name, text)."""
        names = {}
        results = {}
        for body in self.server.requests:
            for message in body["messages"]:
                if message.get("role") == "assistant":
                    for call in message.get("tool_calls", []):
                        names[call["id"]] = call["function"]["name"]
                elif message.get("role") == "tool":
                    results[message["tool_call_id"]] = message.get("content")
        return [(names[key], text) for key, text in results.items() if key in names]

    def test_description_uses_only_a_tool_free_turn_without_project_context(self):
        (self.runtime.agent_dir / "APPEND_SYSTEM.md").write_text("本机私有附加指令")
        answer = {
            "description": "消息重复\n\n【操作】我只点击一次发送。",
            "question": {
                "text": "你这边有几条？",
                "choices": [
                    {"label": "一条", "text": "我这边只有一条。"},
                    {"label": "两条", "text": "我这边有两条。"},
                ],
            },
        }
        self.server.script["draft"] = [json.dumps(answer, ensure_ascii=False)]
        text = "SCENARIO:draft 我点一下发送，对方收到两条。@secret.txt"
        actual = pi_agent.draft_description(self.runtime, text)
        self.assertEqual(actual.model_dump(), {**answer, "needs_details": False})
        self.assertEqual(len(self.server.requests), 1)
        sent = self.server.requests[0]
        self.assertFalse(sent.get("tools"))
        self.assertEqual(sent["model"], "mock-1")
        system = "\n".join(
            str(m["content"]) for m in sent["messages"] if m["role"] == "system"
        )
        for section in ("【复现步骤】", "【实际现象】", "【预期行为】"):
            self.assertIn(section, system)
        self.assertIn("必须追问", system)
        self.assertNotIn(text, system)
        messages = json.dumps(sent["messages"], ensure_ascii=False)
        self.assertIn(text, messages)
        self.assertNotIn("全局协作规则", messages)
        self.assertNotIn("本机私有附加指令", messages)
        self.assertNotIn(str(self.task), messages)
        self.assertNotIn("bugpilot_report", messages)
        self.assertFalse(list((self.home / ".pi/agent/sessions").rglob("*.jsonl")))

    def test_description_without_details_preserves_original_even_if_rewritten(self):
        self.server.script["draft"] = [
            json.dumps({"needs_details": True, "description": "请改一下这个问题。"})
        ]
        original = "SCENARIO:draft 上次说的那个，还是老样子。麻烦改一下。"
        draft = pi_agent.draft_description(self.runtime, original)
        self.assertTrue(draft.needs_details)
        self.assertEqual(draft.description, original)
        self.assertIsNone(draft.question)

    def test_report_comes_from_the_tool_call_and_the_run_ends(self):
        result = self.invoke("report")
        self.assertEqual(result.report, REPORT)
        self.assertEqual((result.error, result.exit_code), ("", 0))
        self.assertEqual(result.stats["turns"], 1)
        self.assertEqual(result.stats["calls"], {"bugpilot_report": 1})
        self.assertEqual(len(self.server.requests), 1)
        tools = [tool["function"]["name"] for tool in self.server.requests[0]["tools"]]
        self.assertEqual(
            tools,
            ["read", "grep", "find", "ls", "edit", "write", "bash", "bugpilot_report"],
        )
        system = "\n".join(
            str(m["content"])
            for m in self.server.requests[0]["messages"]
            if m["role"] == "system"
        )
        self.assertNotIn("全局协作规则", system)
        self.assertEqual(stat.S_IMODE(self.log.stat().st_mode), 0o600)

    def test_agent_stream_is_kept_in_the_run_log_for_bugpilot_log(self):
        result = self.invoke("report")
        self.assertEqual(result.report, REPORT)
        self.assertEqual(stat.S_IMODE(self.log.stat().st_mode), 0o600)
        raw = self.log.read_text(encoding="utf-8")
        events = [json.loads(line) for line in raw.splitlines() if line.strip()]
        starts = [e for e in events if e.get("type") == "tool_execution_start"]
        self.assertEqual([e.get("toolName") for e in starts], ["bugpilot_report"])
        self.assertEqual(starts[0]["args"], {"status": "modified"})
        self.assertNotIn("mock analysis", raw)
        self.assertNotIn("Fix the bug.", raw)

    def test_file_tools_refuse_ambiguous_files_and_git_variants(self):
        self.server.script["unsafe_paths"] = [
            {"read": {"path": "linked-copy"}},
            {"write": {"path": "dangling", "content": "x"}},
            {"write": {"path": "extra/.Git/config", "content": "x"}},
            {"read": {"path": "pipe-file"}},
            {"bugpilot_report": REPORT},
        ]
        sibling = self.task.parent / "other-task"
        os.link(sibling / "secret.txt", self.task / "linked-copy")
        (self.task / "dangling").symlink_to(sibling / "missing.txt")
        (self.task / "pipe-file").mkdir()
        result = self.invoke("unsafe_paths")
        self.assertEqual(result.report, REPORT)
        self.assertEqual(len(self.tool_results()), 4)
        for _, text in self.tool_results():
            self.assertIn("BugPilot", text)
            self.assertNotIn("sibling worktree", text)
        self.assertFalse((sibling / "missing.txt").exists())
        self.assertFalse((self.task / "extra/.Git").exists())

    def test_report_tool_tells_the_model_to_write_a_brief_chinese_report(self):
        self.invoke("report")
        request = self.server.requests[0]
        tool = next(
            tool["function"]
            for tool in request["tools"]
            if tool["function"]["name"] == "bugpilot_report"
        )
        properties = tool["parameters"]["properties"]
        for name in ("analysis", "summary", "verification"):
            self.assertIn("Simplified Chinese", properties[name]["description"])
        self.assertIn("the exact command", properties["verification"]["description"])
        system = "\n".join(
            str(m["content"]) for m in request["messages"] if m["role"] == "system"
        )
        self.assertIn("Simplified Chinese", system)
        self.assertIn("no restating of the reported problem", system)
        self.assertIn("exactly as they appear", system)
        self.assertIn("commit subject convention", system)
        subjects = properties["subjects"]
        self.assertNotIn("subjects", tool["parameters"].get("required", []))
        self.assertIn(
            "Repository name",
            subjects["items"]["properties"]["repository"]["description"],
        )
        self.assertIn(
            "commit subject convention",
            subjects["items"]["properties"]["subject"]["description"],
        )

    def test_report_subjects_are_per_repository_and_a_misshapen_one_is_retried(self):
        bare = {name: value for name, value in REPORT.items() if name != "subjects"}
        self.server.script["report-bare"] = [{"bugpilot_report": bare}]
        result = self.invoke("report-bare")
        # The arguments reach repair.py as sent; its report model defaults the subjects.
        self.assertEqual(result.report, bare, (result.error, result.detail))
        self.server.requests.clear()
        self.server.script["report-retry"] = [
            {"bugpilot_report": {**REPORT, "subjects": "fix: everything"}},
            {"bugpilot_report": REPORT},
        ]
        result = self.invoke("report-retry")
        self.assertEqual(result.report, REPORT, (result.error, result.detail))
        texts = [text for _, text in self.tool_results()]
        # Pi validates the arguments against the schema first; the model resubmits,
        # and the resubmitted report is the one that counts.
        self.assertIn('Validation failed for tool "bugpilot_report"', texts[0])
        self.assertIn("subjects", texts[0])

    def test_file_tools_cannot_leave_the_task_even_through_tilde_at_or_symlinks(self):
        result = self.invoke("escape")
        self.assertEqual(result.report, REPORT, (result.error, result.detail))
        names = [name for name, _ in self.tool_results()]
        searching = ["find", "grep"] if self.fd else []
        self.assertEqual(
            names, ["read"] * 6 + ["write"] * 3 + ["ls", *searching, "edit"]
        )
        texts = [text for _, text in self.tool_results()]
        for text in texts[:5]:
            self.assertIn("BugPilot", text)
            self.assertNotIn("mock-key", text)
            self.assertNotIn("sibling worktree", text)
        self.assertNotIn("::1", "\n".join(texts))
        self.assertEqual(texts[5], "in-task line\n")
        self.assertIn("BugPilot", texts[6])
        # A new directory under a symlinked one would land outside: blocked. Inside: fine.
        self.assertIn("BugPilot", texts[7])
        self.assertIn("Successfully wrote to fresh/dir/file.txt", texts[8])
        for text in texts[9 : 10 + len(searching)]:
            self.assertNotIn("BugPilot", text)
            self.assertIn("in-task.txt", text)
        self.assertIn(".git", texts[-1])
        self.assertFalse((self.task.parent / "other-task" / "new.txt").exists())
        self.assertFalse((self.task.parent / "other-task" / "newdir").exists())
        self.assertTrue((self.task / "fresh" / "dir" / "file.txt").is_file())
        self.assertEqual((self.task / ".git").read_text(), "gitdir: /elsewhere\n")

    def assert_inaccessible(self, text):
        if sys.platform == "linux":
            self.assertIn("No such file or directory", text)
        else:
            self.assertIn("Operation not permitted", text)

    def test_bash_runs_inside_the_sandbox_with_a_whitelisted_environment(self):
        result = self.invoke("bash")
        self.assertEqual(result.report, REPORT)
        texts = [text for _, text in self.tool_results()]
        self.assert_inaccessible(texts[0])
        self.assertIn("EXIT=1", texts[0])
        self.assertNotIn("mock-key", texts[0])
        self.assert_inaccessible(texts[1])
        self.assertIn("CACHE_OK", texts[2])
        self.assertIn("HOME=" + str(self.session / "home"), texts[2])
        self.assertTrue(texts[2].rstrip("\n").endswith("0"), texts[2])
        self.assertTrue((self.home / ".bugpilot" / "cache" / "npm" / ".probe").exists())
        # The task is reachable under its real path, so Node-style realpath calls succeed.
        self.assertIn("REALPATH=" + str(self.task), texts[2])
        self.assertEqual(stat.S_IMODE((self.session / "bash.sb").stat().st_mode), 0o600)

    def test_provider_error_is_crashed_even_though_pi_exits_zero(self):
        result = self.invoke("error")
        self.assertEqual(result.error, "crashed")
        self.assertTrue(result.detail.startswith("401"), result.detail)
        self.assertIsNone(result.report)
        self.assertEqual(result.exit_code, 0)

    def test_browsers_cannot_be_started_directly_while_playwright_is_ready(self):
        # Stand-ins for a browser and `open`: had the guard let a command through, they record it.
        marker = self.session / "tmp" / "launched.txt"
        marker.parent.mkdir(exist_ok=True)
        stand_in = '#!/bin/sh\necho "$0 $*" >> "$TMPDIR/launched.txt"\n'
        stand_ins = (
            self.task / "Fake Chrome.app" / "Contents" / "MacOS" / "Fake Chrome",
            self.task / "bin" / "open",
            self.task / "bin" / "google-chrome",
        )
        for tool in stand_ins:
            tool.parent.mkdir(parents=True, exist_ok=True)
            tool.write_text(stand_in)
            tool.chmod(0o755)
        # The stand-ins really record a launch, so a missing marker below means "not launched".
        subprocess.run(
            [str(stand_ins[1]), "http://control/"],
            env={**os.environ, "TMPDIR": str(self.session / "tmp")},
            check=True,
        )
        self.assertIn("open http://control/", marker.read_text())
        marker.unlink()
        result = self.invoke("browser")
        self.assertEqual(result.report, REPORT, (result.error, result.detail))
        texts = [text for _, text in self.tool_results()]
        self.assertEqual(len(texts), 5)
        for text in texts[:4]:
            self.assertIn("不能直接启动浏览器", text)
            self.assertIn("Playwright", text)
        self.assertFalse(marker.exists())
        # Merely naming a browser is fine, and Playwright finds its module and browsers.
        self.assertNotIn("BugPilot", texts[4])
        self.assertIn(
            "NODE_PATH=" + os.pathsep.join(isolation._GLOBAL_NODE_MODULES), texts[4]
        )
        self.assertIn(
            "BROWSERS="
            + str(
                Path.home()
                / (
                    ".cache/ms-playwright"
                    if sys.platform == "linux"
                    else "Library/Caches/ms-playwright"
                )
            ),
            texts[4],
        )

    def test_run_without_a_report_is_reported_as_such(self):
        result = self.invoke("text")
        self.assertEqual((result.error, result.report), ("no_report", None))
        self.assertEqual(result.stats["turns"], 1)
        self.assertEqual(result.stats["tool_calls"], 0)

    def test_catalogue_and_readiness_talk_to_the_real_pi_command_line(self):
        # Flags in front of `auth check` make the real Pi reject the subcommand's options.
        directory = self.home / ".pi" / "agent"
        self.enterContext(patch.dict(os.environ, BUGPILOT_PI_AGENT_DIR=str(directory)))
        # The real Node and Pi resolved before HOME moved into the temporary tree.
        self.enterContext(
            patch.object(
                agents,
                "_program",
                return_value=(self.runtime.executable, self.runtime.script),
            )
        )
        pi_stub.forget()
        models = agents.catalog()
        self.assertIn("pi/mock/mock-1", models)
        self.assertTrue(models["pi/mock/mock-1"].images)
        self.assertEqual(
            agents.readiness(["mock"], refresh=True)["mock"], (True, "api_key")
        )
        self.assertRegex(agents.version(), r"^\d+\.\d+\.\d+")

    def test_agent_directory_outside_the_home_pi_tree_is_unreadable_from_the_sandbox(
        self,
    ):
        runtime = agents.Runtime(
            self.runtime.profile,
            self.runtime.executable,
            self.runtime.script,
            agent_dir=self.custom,
        )
        result = pi_agent.invoke(
            runtime,
            self.session,
            [],
            "Fix it.\nSCENARIO:bash-auth\n",
            task=(self.task, []),
            log=self.log,
        )
        self.assertEqual(result.report, REPORT, (result.error, result.detail))
        for _, text in self.tool_results():
            self.assert_inaccessible(text)
            self.assertNotIn("custom-key", text)
        profile = (self.session / "bash.sb").read_text()
        if sys.platform == "linux":
            self.assertNotIn(str(self.custom.resolve()), profile)
        else:
            self.assertIn(str(self.custom.resolve()), profile)

    def assert_no_leftover(self, marker):
        alive = subprocess.run(
            ["/usr/bin/pgrep", "-f", marker], capture_output=True, text=True
        )
        self.assertEqual(alive.returncode, 1, alive.stdout)

    def test_background_processes_do_not_outlive_the_run(self):
        result = self.invoke("leftover")
        self.assertEqual(result.report, REPORT, (result.error, result.detail))
        self.assertIn("started", self.tool_results()[0][1])
        self.assert_no_leftover("sleep 987.654")

    def test_timeout_kills_the_whole_process_group(self):
        with patch.object(isolation, "AGENT_TIMEOUT", 3):
            started = time.monotonic()
            result = self.invoke("leftover-hang")
        self.assertLess(time.monotonic() - started, 60)
        self.assertEqual(result.error, "timeout")
        self.assertIn("3 秒", result.detail)
        self.assert_no_leftover("sleep 987.655")

    def test_invoke_handles_eperm_during_process_group_sweep(self):
        with patch(
            "bugpilot.previews.shared.signal_process_group", return_value="eperm"
        ):
            result = self.invoke("report")
        self.assertEqual(result.error, "")
        self.assertEqual(result.report, REPORT)

    def test_broken_extension_is_a_crash_with_the_exit_code(self):
        with patch.object(pi_agent, "GUARD", self.home / "missing-guard.ts"):
            result = self.invoke("report")
        self.assertEqual(result.error, "crashed")
        self.assertEqual(result.detail, "退出码 1")
        self.assertGreater(self.log.stat().st_size, 0)

    def test_prompt_text_reaches_the_model_as_the_user_message(self):
        result = pi_agent.invoke(
            self.runtime,
            self.session,
            [],
            "Fix it. SCENARIO:report",
            task=(self.task, []),
        )
        self.assertEqual(result.report, REPORT)
        user = next(
            m for m in self.server.requests[0]["messages"] if m["role"] == "user"
        )
        text = user["content"]
        if not isinstance(text, str):
            text = "".join(
                part.get("text", "") for part in text if isinstance(part, dict)
            )
        # Pi trims piped stdin itself; the report still arrives.
        self.assertTrue(text.startswith("Fix it. SCENARIO:report"), text)

    def test_ci_env_explicit_thinking_bash_timeout_and_soft_wrapup_reminder(self):
        # Write a heavy global thinking setting in ~/.pi/agent/settings.json and prove --thinking overrides it.
        (self.runtime.agent_dir / "settings.json").write_text(
            '{"defaultThinkingLevel":"xhigh"}'
        )
        self.server.script["guard-fast"] = [
            {
                "bash": {
                    "command": "echo CI=$CI PW=$PW_TEST_HTML_REPORT_OPEN YES=$npm_config_yes"
                }
            },
            {"bash": {"command": "sleep 10"}},
            {"read": {"path": "in-task.txt"}},
            {"bugpilot_report": REPORT},
        ]
        fast_runtime = agents.Runtime(
            agents.Profile("mock", "mock-1", True, True, ("off", "low", "high")),
            self.runtime.executable,
            self.runtime.script,
            agent_dir=self.runtime.agent_dir,
            thinking_level="medium",
            timeout_minutes=5,
        )
        self.assertEqual(fast_runtime.effective_thinking, "low")
        with (
            patch.object(isolation, "DEFAULT_BASH_TIMEOUT", 1),
            patch.object(isolation, "SOFT_TURN_LIMIT", 2),
        ):
            result = pi_agent.invoke(
                fast_runtime,
                self.session,
                [],
                "Fix it.\nSCENARIO:guard-fast\n",
                task=(self.task, []),
                log=self.log,
            )
        self.assertEqual(result.report, REPORT, (result.error, result.detail))
        self.assertEqual(result.stats["thinking"], "low")
        # Request sent to mock OpenAI endpoint carries reasoning_effort="low" (not settings.json's "xhigh").
        self.assertEqual(self.server.requests[0].get("reasoning_effort"), "low")
        results = self.tool_results()
        self.assertIn("CI=true PW=never YES=true", results[0][1])
        self.assertIn("单条命令执行超过 1 秒已终止", results[1][1])
        self.assertIn("时间与轮次预算提醒", results[2][1])


class PiAgentParseTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(isolation, "bash_env", return_value={}))

    def test_description_prompt_examples_separate_observations_from_choices(self):
        examples = [
            DescriptionDraft.model_validate_json(line.removeprefix("示例输出："))
            for line in pi_agent._DESCRIPTION_PROMPT.splitlines()
            if line.startswith("示例输出：")
        ]
        # The reporter hasn't said which side saw two messages.
        messages = next((d for d in examples if "两条消息" in d.description), None)
        self.assertIsNotNone(messages, "缺少消息出现在哪一方尚不明确的示例")
        self.assertNotIn("对方", messages.description)
        self.assertNotIn("【预期行为】", messages.description)
        self.assertIsNotNone(messages.question)
        self.assertTrue(any("对方" in c.text for c in messages.question.choices))

        # Choosing a delayed response must not contradict a guessed one in the draft.
        tracks = [d for d in examples if "下一首" in d.description]
        player = next((d for d in tracks if d.question), None)
        self.assertIsNotNone(player, "缺少未说清哪个对象变化慢的示例")
        self.assertIsNotNone(player.question)
        self.assertNotIn("【预期行为】", player.description)
        for detail in ("歌名", "声音"):
            self.assertNotIn(detail, player.description)
            self.assertTrue(any(detail in c.text for c in player.question.choices))

        known = next(d for d in tracks if "6 秒" in d.description)
        self.assertIn("声音", known.description)
        self.assertIsNone(known.question)

        # A stated goal belongs in the draft and needs no further confirmation.
        scroll = next((d for d in examples if "滚动位置" in d.description), None)
        self.assertIsNotNone(scroll, "缺少用户已说明滚动位置预期的示例")
        self.assertIn("【预期行为】", scroll.description)
        self.assertIsNone(scroll.question)

        # System feedback between two actions belongs with the observed results.
        share = next(d for d in examples if "相册" in d.description)
        actions = share.description.split("【复现步骤】")[1]
        steps, observed = actions.split("【实际现象】")
        self.assertIn("「分享」", steps)
        self.assertIn("「取消」", steps)
        for feedback in ("滑出", "变白"):
            self.assertNotIn(feedback, steps)
            self.assertIn(feedback, observed)
        self.assertIsNone(share.question)

        # Checking again is a question, not something the user already tried.
        profile = next(d for d in examples if "签名" in d.description)
        self.assertNotIn("重新进入", profile.description)
        self.assertIsNotNone(profile.question)
        self.assertIn("重新进入", profile.question.text)
        self.assertEqual(len(profile.question.choices), 2)

        # Inactivity is context. An empty field does not imply clearing it.
        idle = next(d for d in examples if "直播" in d.description)
        self.assertNotIn("【复现步骤】", idle.description)
        self.assertIn("没有操作屏幕", idle.description.split("【实际现象】")[1])
        mail = next(d for d in examples if "地址栏" in d.description)
        steps = mail.description.split("【复现步骤】")[1].split("【实际现象】")[0]
        self.assertEqual(steps.strip(), "1. 在平板撰写邮件时点击地址栏。")
        publish = next(d for d in examples if "标题为空" in d.description)
        steps = publish.description.split("【复现步骤】")[1].split("【实际现象】")[0]
        self.assertEqual(steps.strip(), "1. 在标题为空时点击「发布」。")

    def test_description_prompt_key_order_and_recheck_contrast_example(self):
        raw_outputs = [
            line.removeprefix("示例输出：")
            for line in pi_agent._DESCRIPTION_PROMPT.splitlines()
            if line.startswith("示例输出：")
        ]
        self.assertTrue(raw_outputs)
        for raw in raw_outputs:
            parsed = json.loads(raw)
            if "description" in parsed and "question" in parsed:
                keys = list(parsed.keys())
                self.assertLess(
                    keys.index("description"),
                    keys.index("question"),
                    raw,
                )
        nickname = next(
            (
                DescriptionDraft.model_validate_json(raw)
                for raw in raw_outputs
                if "昵称" in raw
            ),
            None,
        )
        self.assertIsNotNone(nickname, "缺少刷新复查动作写入复现步骤的昵称对比示例")
        steps = nickname.description.split("【复现步骤】")[1].split("【实际现象】")[0]
        self.assertIn("刷新页面两次", steps)
        self.assertIsNone(nickname.question)

    def test_sanitize_question_strips_ungrounded_stage_transition_choice(self):
        original = "点击导出按钮，要等 18 秒才开始。"
        draft = DescriptionDraft(
            description="点击导出按钮后延迟 18 秒才开始\n\n【复现步骤】\n1. 点击「导出」。\n【实际现象】点击后需等待 18 秒才开始。",
            question=DescriptionQuestion(
                text="你说的「才开始」指哪一项等待了 18 秒？",
                choices=[
                    DescriptionChoice(
                        label="导出文件",
                        text="点击导出后要等 18 秒文件才开始下载。",
                    ),
                    DescriptionChoice(
                        label="进度或成功提示",
                        text="点击导出后要等 18 秒才出现进度或成功提示。",
                    ),
                    DescriptionChoice(
                        label="两者都慢",
                        text="提示出现后要等 18 秒文件才开始下载。",
                    ),
                ],
            ),
        )
        cleaned = pi_agent._sanitize_question(original, draft)
        self.assertEqual(cleaned.description, draft.description)
        self.assertIsNotNone(cleaned.question)
        self.assertEqual(
            [choice.label for choice in cleaned.question.choices],
            ["导出文件", "进度或成功提示"],
        )

    def test_sanitize_question_drops_question_when_fewer_than_two_clean_choices(self):
        original = "点提交按钮后半天没反应。"
        draft = DescriptionDraft(
            description="点击提交后无响应",
            question=DescriptionQuestion(
                text="你说的「没反应」指哪一项？",
                choices=[
                    DescriptionChoice(
                        label="页面无变化",
                        text="点击提交后页面没有任何变化。",
                    ),
                    DescriptionChoice(
                        label="确认后卡住",
                        text="弹出弹窗后页面一直卡住。",
                    ),
                ],
            ),
        )
        cleaned = pi_agent._sanitize_question(original, draft)
        self.assertEqual(cleaned.description, draft.description)
        self.assertIsNone(cleaned.question)

    def test_sanitize_question_keeps_choices_when_transition_noun_is_anchored(self):
        cases = (
            (
                "reenter_in_question",
                "在个人页改签名，点保存后提示成功，个人页还是旧签名。",
                DescriptionDraft(
                    description="保存签名提示成功后个人页仍显示旧签名",
                    question=DescriptionQuestion(
                        text="重新进入个人页后，显示的是哪条签名？",
                        choices=[
                            DescriptionChoice(
                                label="仍是旧签名",
                                text="重新进入个人页后仍显示旧签名。",
                            ),
                            DescriptionChoice(
                                label="变为新签名",
                                text="重新进入个人页后显示新签名。",
                            ),
                        ],
                    ),
                ),
            ),
            (
                "prompt_in_label",
                "点导出后要等 18 秒。",
                DescriptionDraft(
                    description="点击导出后延迟 18 秒",
                    question=DescriptionQuestion(
                        text="哪一项延迟了 18 秒？",
                        choices=[
                            DescriptionChoice(
                                label="提示后开始",
                                text="提示出现后才开始下载。",
                            ),
                            DescriptionChoice(
                                label="下载开始",
                                text="文件下载 18 秒后才开始。",
                            ),
                        ],
                    ),
                ),
            ),
            (
                "prompt_in_original",
                "点保存后出现提示，再等很久才变。",
                DescriptionDraft(
                    description="点击保存出现提示后变化延迟",
                    question=DescriptionQuestion(
                        text="哪一项变慢了？",
                        choices=[
                            DescriptionChoice(
                                label="列表更新",
                                text="提示出现后列表更新很慢。",
                            ),
                            DescriptionChoice(
                                label="状态文案",
                                text="提示出现后状态文案更新很慢。",
                            ),
                        ],
                    ),
                ),
            ),
        )
        for name, original, draft in cases:
            with self.subTest(case=name):
                cleaned = pi_agent._sanitize_question(original, draft)
                self.assertEqual(cleaned, draft)

    def test_logs_refuse_linked_files_before_truncation(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        original = root / "existing.txt"
        original.write_text("unrelated")
        (root / "soft").symlink_to(original)
        os.link(original, root / "shared")
        for name in ("soft", "shared"):
            with (
                self.subTest(name=name),
                self.assertRaises((OSError, isolation.IsolationError)),
            ):
                with pi_agent._activity_log(root / name):
                    self.fail("opened a shared log")
            self.assertEqual(original.read_text(), "unrelated")

    def test_activity_log_refuses_a_redirected_directory(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        outside = root / "outside"
        outside.mkdir()
        (outside / "run.log").write_text("unrelated")
        (root / "agent").symlink_to(outside, target_is_directory=True)
        with self.assertRaises((OSError, isolation.IsolationError)):
            with pi_agent._activity_log(root / "agent/run.log"):
                pass
        self.assertEqual((outside / "run.log").read_text(), "unrelated")

    def test_provider_failure_filters_credentials_before_truncating(self):
        for field in ("token=", "Cookie: session=", "bugpilot --code "):
            with self.subTest(field=field):
                value = "401 " + field + "private-example"
                self.assertNotIn("private-example", pi_agent._brief(value))
        self.assertEqual(pi_agent._brief("401 Invalid API key"), "401 Invalid API key")

    def test_interrupted_run_capture_must_not_accept_partial_output(self):
        class NoSpace:
            def write(self, _data):
                raise OSError("insufficient disk space")

        stream = io.BytesIO(b"first line\nsecond line\n")
        errors = []
        pi_agent._drain(stream, NoSpace(), None, errors)
        self.assertTrue(errors)
        self.assertEqual(stream.read(), b"")

    def test_parse_clears_transient_error_on_assistant_recovery_and_retry_success(self):
        # 1. Real Pi order: error -> successful assistant message_end -> auto_retry_end(success=True).
        real_order = [
            json.dumps(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "stopReason": "error",
                        "errorMessage": "transient ECONNRESET",
                    },
                }
            ),
            json.dumps(
                {
                    "type": "message_end",
                    "message": {"role": "assistant", "stopReason": "stop"},
                }
            ),
            json.dumps({"type": "auto_retry_end", "success": True, "attempt": 1}),
        ]
        _, failure, _ = pi_agent._parse(real_order, 0.0)
        self.assertEqual(failure, "")

        # 2. Successful assistant message_end alone clears prior error.
        _, failure, _ = pi_agent._parse(real_order[:2], 0.0)
        self.assertEqual(failure, "")

        # 3. auto_retry_end(success=True) alone clears prior retryable error.
        _, failure, _ = pi_agent._parse([real_order[0], real_order[2]], 0.0)
        self.assertEqual(failure, "")

        # 4. Real Pi quirk: aborted during retry emits auto_retry_end(success=True);
        #    must NOT erase the aborted failure.
        aborted_during_retry = [
            real_order[0],
            json.dumps(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "stopReason": "aborted",
                        "errorMessage": "Request was aborted",
                    },
                }
            ),
            json.dumps({"type": "auto_retry_end", "success": True, "attempt": 1}),
        ]
        _, failure, _ = pi_agent._parse(aborted_during_retry, 0.0)
        self.assertEqual(failure, "Request was aborted")

        # 5. Whitespace-only errorMessage falls back to stopReason.
        blank_error = [
            json.dumps(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "stopReason": "error",
                        "errorMessage": "   ",
                    },
                }
            )
        ]
        _, failure, _ = pi_agent._parse(blank_error, 0.0)
        self.assertEqual(failure, "error")

    def test_parse_captures_auto_retry_failure_and_fallbacks(self):
        exhausted = [
            json.dumps(
                {
                    "type": "auto_retry_end",
                    "success": False,
                    "attempt": 3,
                    "finalError": "OAuth refresh failed for google-ai-ultra: fetch failed",
                }
            )
        ]
        _, failure, _ = pi_agent._parse(exhausted, 0.0)
        self.assertEqual(
            failure, "OAuth refresh failed for google-ai-ultra: fetch failed"
        )

        # Missing or whitespace-only finalError preserves prior message_end failure.
        prior_error = json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "stopReason": "error",
                    "errorMessage": "429 Too Many Requests",
                },
            }
        )
        for retry_event in (
            {"type": "auto_retry_end", "success": False, "attempt": 3},
            {
                "type": "auto_retry_end",
                "success": False,
                "attempt": 3,
                "finalError": "   ",
            },
        ):
            _, failure, _ = pi_agent._parse([prior_error, json.dumps(retry_event)], 0.0)
            self.assertEqual(failure, "429 Too Many Requests")

        # Missing both finalError and prior failure falls back to non-empty sentinel.
        _, failure, _ = pi_agent._parse(
            [json.dumps({"type": "auto_retry_end", "success": False, "attempt": 3})],
            0.0,
        )
        self.assertEqual(failure, "自动重试失败")

    def test_persistent_activity_log_excludes_event_values_raw_errors_and_stderr(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        task, session, agent_dir = tmp / "task", tmp / "session", tmp / "agent"
        for folder in (task, session, agent_dir):
            folder.mkdir()
        log = tmp / "activity"
        log.touch(mode=0o644)
        log.chmod(0o644)
        script = tmp / "pi.py"
        script.write_text("""import sys,json
sys.stdin.read()
print("private-stderr",file=sys.stderr)
print("invalid-private-line")
print(json.dumps({"type":"message_end","message":{"role":"assistant","content":"private-answer"}}))
print(json.dumps({"type":"tool_execution_start","toolName":"bash","args":{"command":"private-command"}}))
print(json.dumps({"type":"tool_execution_start","toolName":"private-custom-tool"}))
print(json.dumps({"type":"tool_execution_end","toolName":"bash","result":{"content":"private-result"}}))
print(json.dumps({"type":"auto_retry_end","success":False,"finalError":"401 Bearer private-token-example"}))
sys.exit(1)
""")
        runtime = agents.Runtime(
            agents.Profile("mock", "mock-1"),
            Path(sys.executable),
            script,
            agent_dir=agent_dir,
        )
        with patch.object(isolation, "bash_profile", return_value="(version 1)\n"):
            result = pi_agent.invoke(
                runtime, session, [], "Example", task=(task, []), log=log
            )
        self.assertEqual(result.error, "crashed")
        self.assertNotIn("private-", log.read_text())
        self.assertNotIn("private-", result.detail)
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        self.assertEqual(result.stats["tool_calls"], 2)
        self.assertNotIn("private-", json.dumps(result.stats))
        self.assertIn("bash", log.read_text())

    def test_invoke_preserves_parsed_failure_on_nonzero_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            task = root / "task"
            session = root / "session"
            agent_dir = root / "agent"
            for directory in (task, session, agent_dir):
                directory.mkdir(mode=0o700)
            script = root / "fake_pi.py"
            script.write_text(
                "import json, sys\n"
                "sys.stdin.read()\n"
                "print(json.dumps({'type': 'auto_retry_end', 'success': False, "
                "'attempt': 3, 'finalError': 'OAuth refresh failed'}))\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            runtime = agents.Runtime(
                agents.Profile("mock", "mock-1"),
                Path(sys.executable),
                script,
                agent_dir=agent_dir,
            )
            with patch.object(isolation, "bash_profile", return_value="(version 1)\n"):
                result = pi_agent.invoke(
                    runtime, session, [], "Fix it.", task=(task, [])
                )
            self.assertEqual(result.error, "crashed")
            self.assertEqual(result.exit_code, 1)
            self.assertEqual(result.detail, "OAuth refresh failed（退出码 1）")

    def test_draft_description_timeout_scales_with_effective_thinking(self):
        cases = (
            ("off", ("off", "low", "high"), "off", 30),
            ("explicit_low", ("off", "low", "high"), "low", 60),
            ("reasoning_only_forced_on", ("low", "high"), "off", 60),
        )
        ok_stdout = (
            json.dumps(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "stopReason": "stop",
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {"description": "点击导出后白屏", "question": None},
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                    },
                },
                ensure_ascii=False,
            ).encode()
            + b"\n"
        )
        for name, supported, requested, expected_timeout in cases:
            with self.subTest(case=name):
                runtime = agents.Runtime(
                    agents.Profile("mock", "mock-1", True, True, supported),
                    Path("/usr/bin/env"),
                    Path("/tmp/pi.js"),
                    agent_dir=Path("/tmp/agent"),
                    thinking_level=requested,
                )
                self.assertEqual(pi_agent._draft_timeout(runtime), expected_timeout)
                with patch.object(
                    pi_agent.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(
                        args=[], returncode=0, stdout=ok_stdout
                    ),
                ) as run_mock:
                    draft = pi_agent.draft_description(runtime, "点导出后页面白了")
                self.assertEqual(draft.description, "点击导出后白屏")
                self.assertEqual(run_mock.call_args.kwargs["timeout"], expected_timeout)

        thinking_runtime = agents.Runtime(
            agents.Profile("mock", "mock-1", True, True, ("low", "high")),
            Path("/usr/bin/env"),
            Path("/tmp/pi.js"),
            agent_dir=Path("/tmp/agent"),
            thinking_level="off",
        )
        with (
            patch.object(
                pi_agent.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd=["pi"], timeout=60),
            ) as run_mock,
            self.assertRaises(TimeoutError),
        ):
            pi_agent.draft_description(thinking_runtime, "点导出后页面白了")
        self.assertEqual(run_mock.call_args.kwargs["timeout"], 60)


if __name__ == "__main__":
    unittest.main()
