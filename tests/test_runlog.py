"""`bugpilot log` reads one run's private log and prints it as short activity lines."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from bugpilot import db, runlog
from bugpilot.__main__ import main


class FormatTest(unittest.TestCase):
    def test_credential_labels_and_prefixed_flags_survive_long_separators(self):
        for label in (
            "API_TOKEN=",
            "x-auth-token: ",
            "--client-secret ",
            "--registry-token ",
            "--password ",
        ):
            with self.subTest(label=label):
                text = "-" * 256 + " " + label + "private-example"
                self.assertNotIn("private-example", runlog.safe_line(text))
        self.assertEqual(
            runlog.safe_line("npm run build -- --mode dev"),
            "npm run build -- --mode dev",
        )

    def test_legacy_tool_credentials_are_filtered_before_shortening(self):
        # A literal shortened before checking can look like an ordinary prefix.
        command = "echo " + "x" * (runlog._TOOL_LIMIT - 14) + " " + "sk-" + "a" * 30
        event = {
            "type": "tool_execution_start",
            "toolName": "bash",
            "args": {"command": command},
        }
        shown = runlog._format(json.dumps(event))
        self.assertNotIn("sk-", shown)
        self.assertIn("已隐藏", shown)

    def test_tool_calls_become_short_action_lines(self):
        cases = (
            (
                '{"type":"tool_execution_start","toolName":"bash",'
                '"args":{"command":"pytest -q\\nand   more"}}',
                "▶ bash pytest -q and more",
            ),
            (
                '{"type":"tool_execution_start","toolName":"edit","args":{"path":"src/a.py"}}',
                "▶ edit src/a.py",
            ),
            (
                '{"type":"tool_execution_start","toolName":"grep","args":{"pattern":"todo"}}',
                "▶ grep todo",
            ),
            (
                '{"type":"tool_execution_start","toolName":"bugpilot_report",'
                '"args":{"status":"modified"}}',
                "▶ 报告 modified",
            ),
            ('{"type":"tool_execution_start","toolName":"mystery"}', "▶ mystery"),
            ('{"type":"tool_execution_start","toolName":"ls","args":{}}', "▶ ls"),
        )
        for line, expected in cases:
            with self.subTest(line=line):
                self.assertEqual(runlog._format(line), expected)

    def test_long_arguments_are_truncated(self):
        line = json.dumps(
            {
                "type": "tool_execution_start",
                "toolName": "bash",
                "args": {"command": "x" * 400},
            }
        )
        shown = runlog._format(line)
        self.assertEqual(shown, "▶ bash " + "x" * runlog._TOOL_LIMIT)

    def test_assistant_text_becomes_one_brief_line_and_other_events_are_dropped(self):
        self.assertEqual(
            runlog._format(
                '{"type":"message_end","message":{"role":"assistant","content":'
                '[{"type":"text","text":"先 看 src/a.py\\n再改"},{"type":"text","text":"完了"}]}}'
            ),
            "● 先 看 src/a.py 再改 完了",
        )
        self.assertEqual(
            runlog._format(
                '{"type":"message_end","message":{"role":"assistant","content":"plain"}}'
            ),
            "● plain",
        )
        self.assertIsNone(
            runlog._format(
                '{"type":"message_end","message":{"role":"user","content":"hi"}}'
            )
        )
        self.assertIsNone(runlog._format('{"type":"turn_end"}'))

    def test_non_json_lines_pass_through_for_old_stderr_tails(self):
        self.assertEqual(
            runlog._format("pi exited with code 1"), "pi exited with code 1"
        )


class StreamTest(unittest.TestCase):
    def feed(self, *chunks):
        out = io.StringIO()
        state = {"pending": ""}
        with redirect_stdout(out):
            for chunk in chunks:
                runlog._emit(io.BytesIO(chunk), state)
        return out.getvalue(), state["pending"]

    def test_complete_lines_are_printed_and_partial_lines_are_buffered(self):
        line = (
            b'{"type":"tool_execution_start","toolName":"bash",'
            b'"args":{"command":"ls"}}\n'
        )
        self.assertEqual(self.feed(line)[0], "▶ bash ls\n")
        printed, pending = self.feed(line[:20])
        self.assertEqual((printed, pending), ("", line[:20].decode()))
        printed, pending = self.feed(line[:20], line[20:])
        self.assertEqual(printed, "▶ bash ls\n")
        self.assertEqual(pending, "")

    def test_blank_and_uninteresting_lines_print_nothing(self):
        self.assertEqual(self.feed(b'\n{"type":"turn_end"}\n'), ("", ""))


class CommandTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = root / "data"
        self.enterContext(patch.dict(os.environ, BUGPILOT_HOME=str(self.home)))
        db.setup()
        with db.connect(write=True) as conn:
            conn.executescript(
                "INSERT INTO users(id,name,code_hash) VALUES(1,'管理员','x');"
                "INSERT INTO projects(id,name,root,access,repos) "
                "VALUES('P0001','样例','/tmp/sample','lan','[]');"
                "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,"
                "priority,module,device,version,steps,expected,created_at,updated_at) "
                "VALUES('P0001',7,1,'管理员','崩溃',1,'core','mac','1.0',"
                "'步骤','预期','2026-12-19T00:00:00+00:00','2026-12-19T00:00:00+00:00');"
                "INSERT INTO runs(id,project_id,number,stage,started_at,heartbeat,branch) "
                "VALUES(3,'P0001',7,'agent','2026-12-19T10:00:00+00:00',1,'bugpilot/bug-P0001-1');"
            )
        self.log = self.home / "logs/agent/run-3.log"
        self.log.parent.mkdir(mode=0o700, parents=True)
        self.log.write_text(
            '{"type":"tool_execution_start","toolName":"bash","args":{"command":"pytest -q"}}\n'
            '{"type":"message_end","message":{"role":"assistant","content":"修复了 core 模块"}}\n',
            encoding="utf-8",
        )

    def cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(["log", *args])
        return code, out.getvalue()

    def test_log_prints_the_latest_run_header_and_events(self):
        code, output = self.cli()
        self.assertEqual(code, 0)
        self.assertIn("运行 #3 · 样例 · Bug #7 · 阶段 agent", output)
        self.assertIn("▶ bash pytest -q", output)
        self.assertIn("● 修复了 core 模块", output)

    def test_project_preview_log_has_no_issue_number(self):
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch) "
                "VALUES('P0001',NULL,'wechat','queued',?,1,'main')",
                (db.now(),),
            )
        self.assertIn("样例 · 主分支预览 · 阶段 wechat", self.cli()[1])

    def test_a_named_run_is_used_and_unknown_ids_are_reported(self):
        self.assertIn("运行 #3", self.cli("3")[1])
        code, output = self.cli("9")
        self.assertEqual(code, 1)
        self.assertIn("没有找到", output)

    def test_a_missing_log_file_is_reported_without_failing(self):
        self.log.unlink()
        code, output = self.cli()
        self.assertEqual(code, 0)
        self.assertIn("还没有日志文件", output)

    def test_without_any_run_the_command_says_so(self):
        with db.connect(write=True) as conn:
            conn.execute("DELETE FROM runs")
        code, output = self.cli()
        self.assertEqual(code, 1)
        self.assertIn("还没有运行记录", output)

    def test_follow_stops_on_ctrl_c_like_a_terminal(self):
        following = io.StringIO()
        sleeps = []

        def stop_after_first_wait(_seconds):
            sleeps.append(_seconds)
            if len(sleeps) > 1:
                raise KeyboardInterrupt

        with (
            redirect_stdout(following),
            patch.object(runlog.time, "sleep", stop_after_first_wait),
        ):
            self.assertEqual(main(["log", "-f"]), 130)
        self.assertIn("▶ bash pytest -q", following.getvalue())
        self.assertIn("—— 跟随中，Ctrl+C 退出 ——", following.getvalue())

    def test_follow_prefers_a_running_run_and_selection_falls_back_to_latest(self):
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO runs(id,project_id,number,stage,result,started_at,"
                "heartbeat,branch,finished_at) VALUES(1,'P0001',7,'prepare','finished',"
                "'2026-12-19T09:00:00+00:00',1,'bugpilot/bug-P0001-0','2026-12-19T09:05:00+00:00')"
            )
            conn.execute(
                "INSERT INTO runs(id,project_id,number,stage,result,started_at,"
                "heartbeat,branch,finished_at) VALUES(4,'P0001',7,'commit','finished',"
                "'2026-12-19T11:00:00+00:00',1,'bugpilot/bug-P0001-2','2026-12-19T11:30:00+00:00')"
            )
        with db.connect() as conn:
            self.assertEqual(runlog._pick(conn, None, True)["id"], 3)
            self.assertEqual(runlog._pick(conn, None, False)["id"], 4)
            self.assertEqual(runlog._pick(conn, 1, True)["id"], 1)

    def test_failed_preview_run_displays_error_line_after_log_content(self):
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO runs(id,project_id,number,stage,result,started_at,"
                "heartbeat,branch,error) VALUES(182,'P0001',7,'wechat','failed',"
                "'2026-12-31T10:00:00+00:00',1,'bugpilot/bug-P0001-1',"
                "'本机执行异常（PermissionError），请查看 bugpilot log')"
            )
        log = self.home / "logs/wechat/run-182.log"
        log.parent.mkdir(mode=0o700, parents=True)
        log.write_text("Qrcode image saved\n", encoding="utf-8")
        code, output = self.cli("182")
        self.assertEqual(code, 0)
        self.assertIn("Qrcode image saved", output)
        self.assertIn(
            "失败原因: 本机执行异常（PermissionError），请查看 bugpilot log", output
        )

    def test_failed_run_without_log_file_still_displays_sanitized_error_reason(self):
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO runs(id,project_id,number,stage,result,started_at,"
                "heartbeat,branch,error) VALUES(183,'P0001',7,'wechat','failed',"
                "'2026-12-31T10:05:00+00:00',1,'bugpilot/bug-P0001-1',"
                "'执行失败 token=super-secret-value')"
            )
        code, output = self.cli("183")
        self.assertEqual(code, 0)
        self.assertIn("还没有日志文件", output)
        self.assertIn("失败原因: ", output)
        self.assertNotIn("super-secret-value", output)


if __name__ == "__main__":
    unittest.main()
