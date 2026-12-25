"""Tests for BugPilot CLI terminal UI engine and interactive workflows."""

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pi_stub
from bugpilot import cli_ui, db
from bugpilot.__main__ import format_root_help, main
from bugpilot.cli_ui import (
    Option,
    UI,
    display_width,
    pad,
    shorten_path,
    strip_ansi,
    truncate,
)


class _TTYBuffer(io.StringIO):
    def isatty(self) -> bool:
        return True


class WidthAndModeTest(unittest.TestCase):
    def test_wide_character_width_padding_and_truncation(self):
        self.assertEqual(display_width("abc"), 3)
        self.assertEqual(display_width("中文"), 4)
        self.assertEqual(display_width("\033[33m中文a\033[0m"), 5)
        self.assertEqual(strip_ansi("\033[1;36mhello\033[0m"), "hello")
        self.assertEqual(display_width(pad("状态", 8)), 8)
        self.assertEqual(truncate("中文标题很长需要截断", 7), "中文标…")
        self.assertEqual(truncate("short", 10), "short")

    def test_shorten_path_replaces_home_prefix(self):
        home = Path.home()
        self.assertEqual(shorten_path(home), "~")
        self.assertEqual(shorten_path(home / "work/app"), "~/work/app")
        self.assertEqual(shorten_path("/tmp/demo"), "/tmp/demo")

    def test_ui_mode_detection_respects_tty_and_env_flags(self):
        out_tty = _TTYBuffer()
        in_tty = _TTYBuffer()
        out_plain = io.StringIO()
        in_plain = io.StringIO()

        with patch.dict(os.environ, {}, clear=True):
            styled = UI(stdin=in_tty, stdout=out_tty)
            self.assertTrue(styled.styled)
            self.assertTrue(styled.color)
            self.assertTrue(styled.interactive)
            self.assertFalse(styled.raw_tty)

            piped = UI(stdin=in_plain, stdout=out_plain)
            self.assertFalse(piped.styled)
            self.assertFalse(piped.color)
            self.assertFalse(piped.interactive)

            forced_plain = UI(plain=True, stdin=in_tty, stdout=out_tty)
            self.assertFalse(forced_plain.styled)
            self.assertFalse(forced_plain.color)
            self.assertFalse(forced_plain.interactive)

            no_input = UI(no_input=True, stdin=in_tty, stdout=out_tty)
            self.assertTrue(no_input.styled)
            self.assertFalse(no_input.interactive)

        with patch.dict(os.environ, {"NO_COLOR": "1"}, clear=True):
            ui = UI(stdin=in_tty, stdout=out_tty)
            self.assertTrue(ui.styled)
            self.assertFalse(ui.color)

        with patch.dict(os.environ, {"FORCE_COLOR": "1"}, clear=True):
            ui = UI(stdin=in_plain, stdout=out_plain)
            self.assertTrue(ui.styled)
            self.assertTrue(ui.color)
            self.assertFalse(ui.interactive)

        with patch.dict(os.environ, {"BUGPILOT_NO_PROMPT": "1"}, clear=True):
            ui = UI(stdin=in_tty, stdout=out_tty)
            self.assertTrue(ui.styled)
            self.assertFalse(ui.interactive)

    def test_format_counts_renders_chinese_in_styled_mode_and_keys_in_plain(self):
        styled = UI(stdin=_TTYBuffer(), stdout=_TTYBuffer())
        plain = UI(plain=True, stdin=io.StringIO(), stdout=io.StringIO())
        counts = {"pending": 2, "fixing": 1, "retest": 3}
        styled_text = strip_ansi(styled.format_counts(counts))
        self.assertIn("待处理 2", styled_text)
        self.assertIn("修复中 1", styled_text)
        self.assertIn("待复测 3", styled_text)
        self.assertEqual(plain.format_counts(counts), "pending 2 · fixing 1 · retest 3")


class PromptInteractionTest(unittest.TestCase):
    def test_select_fallback_supports_number_default_and_cancel(self):
        options = [
            Option("a", "第一项", "说明 A"),
            Option("b", "第二项", "说明 B", disabled=True),
            Option("c", "第三项", "说明 C"),
        ]
        out = _TTYBuffer()
        ui = UI(stdin=_TTYBuffer("bad\n3\n"), stdout=out)
        self.assertEqual(ui.select("选一个", options), "c")
        self.assertIn("请输入有效序号", out.getvalue())

        ui_cancel = UI(stdin=_TTYBuffer("q\n"), stdout=_TTYBuffer())
        self.assertIsNone(ui_cancel.select("选一个", options, allow_cancel=True))

        ui_default = UI(stdin=_TTYBuffer("\n"), stdout=_TTYBuffer())
        self.assertEqual(ui_default.select("选一个", options), "a")

    def test_select_raw_tty_handles_arrow_keys_skip_disabled_and_fold(self):
        options = [
            Option("a", "第一项", "说明 A"),
            Option("b", "禁用项", "不可选", disabled=True),
            Option("c", "第三项", "说明 C"),
        ]
        out = _TTYBuffer()
        fake_in = _TTYBuffer()
        fake_in.fileno = lambda: 0  # type: ignore[method-assign]
        ui = UI(stdin=fake_in, stdout=out)
        ui.raw_tty = True

        keys = iter(["down", "enter"])
        with (
            patch.object(cli_ui.termios, "tcgetattr", return_value=[]),
            patch.object(cli_ui.termios, "tcsetattr"),
            patch.object(cli_ui.tty, "setcbreak"),
            patch.object(cli_ui, "_read_key", side_effect=lambda _fd: next(keys)),
        ):
            picked = ui.select("测试选择", options)
        self.assertEqual(picked, "c")
        rendered = strip_ansi(out.getvalue())
        self.assertIn("测试选择", rendered)
        self.assertIn("第三项", rendered)

    def test_select_raw_tty_supports_number_shortcut_and_esc_cancel(self):
        options = [Option("x", "甲"), Option("y", "乙")]
        out = _TTYBuffer()
        fake_in = _TTYBuffer()
        fake_in.fileno = lambda: 0  # type: ignore[method-assign]
        ui = UI(stdin=fake_in, stdout=out)
        ui.raw_tty = True

        with (
            patch.object(cli_ui.termios, "tcgetattr", return_value=[]),
            patch.object(cli_ui.termios, "tcsetattr"),
            patch.object(cli_ui.tty, "setcbreak"),
            patch.object(cli_ui, "_read_key", return_value="2"),
        ):
            self.assertEqual(ui.select("快捷", options), "y")

        with (
            patch.object(cli_ui.termios, "tcgetattr", return_value=[]),
            patch.object(cli_ui.termios, "tcsetattr"),
            patch.object(cli_ui.tty, "setcbreak"),
            patch.object(cli_ui, "_read_key", return_value="esc"),
        ):
            self.assertIsNone(ui.select("快捷", options, allow_cancel=True))

    def test_confirm_raw_tty_toggles_with_arrows_and_shortcuts(self):
        out = _TTYBuffer()
        fake_in = _TTYBuffer()
        fake_in.fileno = lambda: 0  # type: ignore[method-assign]
        ui = UI(stdin=fake_in, stdout=out)
        ui.raw_tty = True

        keys = iter(["right", "enter"])
        with (
            patch.object(cli_ui.termios, "tcgetattr", return_value=[]),
            patch.object(cli_ui.termios, "tcsetattr"),
            patch.object(cli_ui.tty, "setcbreak"),
            patch.object(cli_ui, "_read_key", side_effect=lambda _fd: next(keys)),
        ):
            self.assertTrue(ui.confirm("确认继续？", default=False))

        with (
            patch.object(cli_ui.termios, "tcgetattr", return_value=[]),
            patch.object(cli_ui.termios, "tcsetattr"),
            patch.object(cli_ui.tty, "setcbreak"),
            patch.object(cli_ui, "_read_key", return_value="n"),
        ):
            self.assertFalse(ui.confirm("确认继续？", default=True))


class CLIEnhancedFlowTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = root
        self.repo = root / "sample-app"
        self.other_dir = root / "outside"
        self.other_dir.mkdir()
        self.home = root / "data"
        stand_in_bin, agent_dir = pi_stub.standalone(root / "pi-stand-in")
        self.env = dict(
            os.environ,
            PATH=str(stand_in_bin) + os.pathsep + os.environ.get("PATH", ""),
            BUGPILOT_PI_AGENT_DIR=str(agent_dir),
            BUGPILOT_HOME=str(self.home),
            BUGPILOT_LAN_HOST="demo.local",
            BUGPILOT_LAN_IP="192.168.9.6",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
        )
        subprocess.run(["git", "init", "-q", self.repo], env=self.env, check=True)
        (self.repo / "app.py").write_text("print('ok')\n")
        for args in (
            ("add", "."),
            (
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-qm",
                "init",
            ),
        ):
            subprocess.run(
                ["git", "-C", str(self.repo), *args], env=self.env, check=True
            )

    def run_cli(
        self,
        argv: list[str],
        *,
        cwd: Path | None = None,
        tty_mode: bool = False,
        stdin_text: str = "",
        raw_tty: bool = False,
        select_returns: list[str | None] | None = None,
    ) -> tuple[int, str, str]:
        out = _TTYBuffer() if tty_mode else io.StringIO()
        err = _TTYBuffer() if tty_mode else io.StringIO()
        inp = _TTYBuffer(stdin_text) if tty_mode else io.StringIO(stdin_text)
        previous = os.umask(0o077)
        patches = [
            chdir(cwd or self.repo),
            patch.dict(os.environ, self.env, clear=True),
            patch("sys.stdin", inp),
            redirect_stdout(out),
            redirect_stderr(err),
        ]
        if raw_tty:
            patches.append(patch.object(cli_ui, "_has_raw_tty", return_value=True))
        if select_returns is not None:
            it = iter(select_returns)
            patches.append(
                patch.object(UI, "select", side_effect=lambda *a, **kw: next(it))
            )
        try:
            with patches[0], patches[1], patches[2], patches[3], patches[4]:
                if len(patches) == 5:
                    code = main(argv)
                elif len(patches) == 6:
                    with patches[5]:
                        code = main(argv)
                else:
                    with patches[5], patches[6]:
                        code = main(argv)
        finally:
            os.umask(previous)
        return code, out.getvalue(), err.getvalue()

    def test_no_args_non_tty_prints_grouped_help_and_exits_zero(self):
        code, out, err = self.run_cli([], tty_mode=False)
        self.assertEqual(code, 0, err)
        self.assertIn("项目与状态", out)
        self.assertIn("自动修复与日志", out)
        self.assertIn("服务与诊断", out)
        self.assertIn("--plain", out)
        self.assertNotIn("\033[", out)

    def test_root_help_styled_includes_brand_and_groups(self):
        with patch.dict(os.environ, {}, clear=True):
            ui = UI(stdin=_TTYBuffer(), stdout=_TTYBuffer())
            text = format_root_help(ui)
        self.assertIn("\033[", text)
        plain = strip_ansi(text)
        self.assertIn("BugPilot", plain)
        self.assertIn("直接运行 bugpilot 可进入交互式命令菜单", plain)
        self.assertIn("外网与预览", plain)

    def test_no_args_tty_home_menu_can_route_to_projects_and_exit(self):
        self.run_cli(["init", "--no-input", "--allow-model-data"])
        code, out, err = self.run_cli(
            [],
            tty_mode=True,
            raw_tty=True,
            select_returns=["projects", "exit"],
        )
        self.assertEqual(code, 0, err)
        plain = strip_ansi(out)
        self.assertIn("BugPilot", plain)
        self.assertIn("本机项目", plain)
        self.assertIn("P0001", plain)

    def test_missing_project_cwd_prompts_picker_on_tty_and_fails_on_plain(self):
        self.run_cli(["init", "--no-input", "--allow-model-data"])
        # Non-TTY outside project directory still errors cleanly.
        code, _, err = self.run_cli(["status"], cwd=self.other_dir, tty_mode=False)
        self.assertEqual(code, 1)
        self.assertIn("BugPilot：", err)

        # Interactive TTY outside project directory opens project picker.
        code, out, err = self.run_cli(
            ["status"],
            cwd=self.other_dir,
            tty_mode=True,
            raw_tty=True,
            select_returns=["P0001", "exit"],
        )
        self.assertEqual(code, 0, err)
        plain = strip_ansi(out)
        self.assertIn("项目状态", plain)
        self.assertIn("P0001", plain)
        self.assertIn("Agent 已启用", plain)

    def test_status_followup_copy_uses_pbcopy(self):
        self.run_cli(["init", "--no-input", "--allow-model-data"])
        copied: list[str] = []
        with patch.object(
            cli_ui, "copy_to_clipboard", side_effect=lambda s: copied.append(s) or True
        ):
            code, out, err = self.run_cli(
                ["status"],
                tty_mode=True,
                raw_tty=True,
                select_returns=["copy"],
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(copied, ["https://192.168.9.6:8443/p/P0001"])
        self.assertIn("已复制项目链接到剪贴板", strip_ansi(out))

    def test_open_on_a_tty_asks_which_entry_to_open(self):
        self.run_cli(["init", "--no-input", "--allow-model-data"])
        code, _, err = self.run_cli(
            [
                "cloudflare",
                "--team",
                "demo",
                "--aud",
                "a" * 32,
                "--hostname",
                "bugs.example.com",
                "--admin-email",
                "admin@example.com",
            ]
        )
        self.assertEqual(code, 0, err)
        code, _, err = self.run_cli(["access", "both", "--project", "P0001"])
        self.assertEqual(code, 0, err)
        lan = "https://192.168.9.6:8443/p/P0001"
        external = "https://bugs.example.com/p/P0001"

        # 不带 --entry：先选入口，选局域网时不检查隧道。
        select = self.enterContext(patch.object(UI, "select", return_value="lan"))
        opened = self.enterContext(patch("webbrowser.open"))
        tunnel = self.enterContext(
            patch("bugpilot.__main__.tunnel_running", side_effect=AssertionError)
        )
        code, _, err = self.run_cli(["open"], tty_mode=True, raw_tty=True)
        self.assertEqual(code, 0, err)
        select.assert_called_once_with(
            "打开哪个入口",
            [Option("external", "外网", external), Option("lan", "局域网", lan)],
            allow_cancel=False,
        )
        self.assertEqual(opened.call_args.args, (lan,))

        # 显式 --entry：不再询问。
        tunnel.return_value = True
        tunnel.side_effect = None
        for entry, url in (("external", external), ("lan", lan)):
            with self.subTest(entry=entry):
                opened.reset_mock()
                tunnel.reset_mock()
                code, _, err = self.run_cli(
                    ["open", "--entry", entry], tty_mode=True, raw_tty=True
                )
                self.assertEqual(code, 0, err)
                self.assertEqual(opened.call_args.args, (url,))
                self.assertEqual(tunnel.call_count, 0 if entry == "lan" else 1)
        self.assertEqual(select.call_count, 1)

    def test_no_prompt_env_does_not_authorize_registration(self):
        self.env["BUGPILOT_NO_PROMPT"] = "1"
        code, output, err = self.run_cli(
            ["init", "--plain"], tty_mode=True, stdin_text="y\n"
        )
        self.assertNotEqual(code, 0)
        self.assertIn("--allow-model-data", output + err)
        self.assertEqual(self.run_cli(["projects"])[1], "")

    def test_admin_rotation_requires_confirmation_and_admin_is_read_only(self):
        token = self.run_cli(["admin-code"])[1].strip()
        for flags in ([], ["--no-input"], ["--plain"]):
            code, output, err = self.run_cli(["admin-code", *flags])
            self.assertNotEqual(code, 0)
            self.assertNotIn(token, output + err)
        for flags in ([], ["--plain"]):
            code, output, err = self.run_cli(
                ["admin-code", *flags], tty_mode=True, stdin_text="\n"
            )
            self.assertNotEqual(code, 0)
            self.assertIn("会话", output)
            self.assertIn(token, self.run_cli(["admin"])[1])
        code, output, err = self.run_cli(
            ["admin-code", "--plain"], tty_mode=True, stdin_text="y\n"
        )
        self.assertEqual(code, 0, err)
        self.assertNotIn(token, self.run_cli(["admin"])[1])

    def test_admin_code_is_raw_in_pipe_and_styled_with_copy_on_tty(self):
        code, raw_out, err = self.run_cli(["admin-code"], tty_mode=False)
        self.assertEqual(code, 0, err)
        token = raw_out.strip()
        self.assertTrue(token)
        self.assertEqual(len(raw_out.splitlines()), 1)

        copied: list[str] = []
        with (
            patch.object(
                cli_ui,
                "copy_to_clipboard",
                side_effect=lambda s: copied.append(s) or True,
            ),
            patch.object(UI, "confirm", return_value=True) as confirm,
        ):
            code, tty_out, err = self.run_cli(
                ["admin-code"],
                tty_mode=True,
                raw_tty=True,
                select_returns=["copy"],
            )
        self.assertEqual(code, 0, err)
        plain = strip_ansi(tty_out)
        confirm.assert_called_once()
        self.assertIn("已生成新管理员邀请码", plain)
        self.assertEqual(len(copied), 1)
        self.assertIn(copied[0], plain)

    def test_doctor_styled_hides_path_by_default_and_offers_restart_on_failure(self):
        self.run_cli(["init", "--no-input", "--allow-model-data"])
        with (
            patch("httpx.get", side_effect=OSError("refused")),
            patch("bugpilot.__main__.service_command", return_value=0) as svc,
        ):
            code, out, err = self.run_cli(
                ["doctor"],
                tty_mode=True,
                raw_tty=True,
                select_returns=["restart"],
            )
        self.assertEqual(code, 0, err)
        svc.assert_called_once_with("restart")
        plain = strip_ansi(out)
        self.assertIn("BugPilot 系统体检", plain)
        self.assertIn("运行环境与 Agent", plain)
        self.assertIn("查看完整路径", plain)

        with patch("httpx.get", side_effect=OSError("refused")):
            code, verbose_out, _ = self.run_cli(
                ["doctor", "--verbose", "--no-input"],
                tty_mode=True,
            )
        self.assertEqual(code, 1)
        self.assertIn("pi-stand-in", strip_ansi(verbose_out))

    def test_static_preview_renders_card_on_tty_and_json_with_flag(self):
        self.run_cli(["init", "--no-input", "--allow-model-data"])
        code, tty_out, err = self.run_cli(
            ["static-preview", "show", "--no-input"], tty_mode=True
        )
        self.assertEqual(code, 0, err)
        plain = strip_ansi(tty_out)
        self.assertIn("静态预览配置", plain)
        self.assertIn("未登记", plain)

        code, json_out, err = self.run_cli(
            ["static-preview", "show", "--json"], tty_mode=True
        )
        self.assertEqual(code, 0, err)
        data = json.loads(json_out)
        self.assertEqual(data["project_id"], "P0001")
        self.assertFalse(data["configured"])

    def test_log_pick_lists_recent_runs_and_renders_styled_events(self):
        self.run_cli(["init", "--no-input", "--allow-model-data"])
        with patch.dict(os.environ, self.env), db.connect(write=True) as conn:
            conn.executescript(
                "INSERT INTO users(id,name,code_hash) VALUES(1,'管理员','x');"
                "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,"
                "priority,module,device,version,steps,expected,created_at,updated_at) "
                "VALUES('P0001',1,1,'管理员','崩溃',1,'core','mac','1.0',"
                "'步骤','预期','2026-12-19T00:00:00+00:00','2026-12-19T00:00:00+00:00');"
                "INSERT INTO runs(id,project_id,number,stage,result,started_at,heartbeat,branch) "
                "VALUES(5,'P0001',1,'agent','modified','2026-12-19T10:00:00+00:00',1,'bugpilot/bug-P0001-1');"
            )
        log_file = self.home / "logs/agent/run-5.log"
        log_file.parent.mkdir(mode=0o700, parents=True)
        log_file.write_text(
            '{"type":"tool_execution_start","toolName":"bash","args":{"command":"pytest -q"}}\n'
            '{"type":"message_end","message":{"role":"assistant","content":"已修复"}}\n',
            encoding="utf-8",
        )
        code, out, err = self.run_cli(
            ["log", "-i"],
            tty_mode=True,
            raw_tty=True,
            select_returns=["5"],
        )
        self.assertEqual(code, 0, err)
        plain = strip_ansi(out)
        self.assertIn("运行 #5", plain)
        self.assertIn("pytest -q", plain)
        self.assertIn("已修复", plain)

    def test_code_copy_formats_lan_and_external_links_with_email(self):
        self.run_cli(["init", "--no-input", "--allow-model-data"])
        code, _, err = self.run_cli(
            [
                "cloudflare",
                "--team",
                "demo",
                "--aud",
                "a" * 32,
                "--hostname",
                "bugs.example.com",
                "--admin-email",
                "admin@example.com",
            ]
        )
        self.assertEqual(code, 0, err)
        code, _, err = self.run_cli(["access", "both", "--project", "P0001"])
        self.assertEqual(code, 0, err)
        with patch.dict(os.environ, self.env), db.connect(write=True) as conn:
            conn.executescript(
                "INSERT INTO users(id,name,email,admin,code_hash,code) VALUES"
                "(2,'王琳','lin@example.org',0,'h2','code-lin'),"
                "(3,'陈明','',0,'h3','code-chen');"
                "INSERT INTO members(project_id,user_id) VALUES('P0001',2),('P0001',3);"
            )

        # 非 TTY 保持原有单行格式
        code, raw_out, err = self.run_cli(["code"], tty_mode=False)
        self.assertEqual(code, 0, err)
        self.assertIn("sample-app · 王琳（lin@example.org）：code-lin", raw_out)
        self.assertIn("sample-app · 陈明：code-chen", raw_out)

        # 双入口项目 + 带邮箱成员：包含局域网链接、外网链接、外网登录邮箱和邀请码
        copied: list[str] = []
        with (
            patch.object(
                cli_ui,
                "copy_to_clipboard",
                side_effect=lambda s: copied.append(s) or True,
            ),
            patch("bugpilot.__main__.binding_stale", return_value=False),
        ):
            code, tty_out, err = self.run_cli(
                ["code"],
                tty_mode=True,
                raw_tty=True,
                select_returns=["copy", "0"],
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            copied,
            [
                "\n".join(
                    [
                        "sample-app",
                        "局域网链接：https://192.168.9.6:8443/p/P0001",
                        "外网链接：https://bugs.example.com/p/P0001",
                        "外网登录邮箱：lin@example.org",
                        "邀请码：code-lin",
                    ]
                )
            ],
        )
        plain = strip_ansi(tty_out)
        self.assertIn("已复制 sample-app · 王琳 的邀请信息到剪贴板", plain)
        self.assertNotIn("bugpilot restart", plain)

        # 双入口项目 + 无邮箱成员：仅局域网链接和邀请码，不含外网链接；若绑定失效则给提示
        copied.clear()
        with (
            patch.object(
                cli_ui,
                "copy_to_clipboard",
                side_effect=lambda s: copied.append(s) or True,
            ),
            patch("bugpilot.__main__.binding_stale", return_value=True),
        ):
            code, tty_out, err = self.run_cli(
                ["code"],
                tty_mode=True,
                raw_tty=True,
                select_returns=["copy", "1"],
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            copied,
            [
                "\n".join(
                    [
                        "sample-app",
                        "局域网链接：https://192.168.9.6:8443/p/P0001",
                        "邀请码：code-chen",
                    ]
                )
            ],
        )
        self.assertIn("bugpilot restart", strip_ansi(tty_out))

        # 切回仅局域网 + 纯回环地址：带邮箱成员也不输出外网链接与邮箱，标签为「仅本机链接」
        self.run_cli(["access", "lan", "--project", "P0001"])
        copied.clear()
        saved_ip = self.env["BUGPILOT_LAN_IP"]
        self.env["BUGPILOT_LAN_IP"] = ""
        try:
            with patch.object(
                cli_ui,
                "copy_to_clipboard",
                side_effect=lambda s: copied.append(s) or True,
            ):
                code, _, err = self.run_cli(
                    ["code"],
                    tty_mode=True,
                    raw_tty=True,
                    select_returns=["copy", "0"],
                )
        finally:
            self.env["BUGPILOT_LAN_IP"] = saved_ip
        self.assertEqual(code, 0, err)
        self.assertEqual(
            copied,
            [
                "\n".join(
                    [
                        "sample-app",
                        "仅本机链接：https://127.0.0.1:8443/p/P0001",
                        "邀请码：code-lin",
                    ]
                )
            ],
        )

    def test_code_copy_all_members_single_and_multi_project(self):
        self.run_cli(["init", "--no-input", "--allow-model-data"])
        code, _, err = self.run_cli(
            [
                "cloudflare",
                "--team",
                "demo",
                "--aud",
                "a" * 32,
                "--hostname",
                "bugs.example.com",
                "--admin-email",
                "admin@example.com",
            ]
        )
        self.assertEqual(code, 0, err)
        code, _, err = self.run_cli(["access", "both", "--project", "P0001"])
        self.assertEqual(code, 0, err)
        with patch.dict(os.environ, self.env), db.connect(write=True) as conn:
            conn.executescript(
                "INSERT INTO users(id,name,email,admin,code_hash,code) VALUES"
                "(2,'王琳','lin@example.org',0,'h2','code-lin'),"
                "(3,'陈明','',0,'h3','code-chen'),"
                "(4,'旧成员','old@example.org',0,'h4','');"
                "INSERT INTO members(project_id,user_id) VALUES"
                "('P0001',2),('P0001',3),('P0001',4);"
            )

        # 单项目一键复制全部成员列表（无需二次选项目，自动跳过无明文码的旧成员）
        copied: list[str] = []
        with (
            patch.object(
                cli_ui,
                "copy_to_clipboard",
                side_effect=lambda s: copied.append(s) or True,
            ),
            patch("bugpilot.__main__.binding_stale", return_value=False),
        ):
            code, tty_out, err = self.run_cli(
                ["code"],
                tty_mode=True,
                raw_tty=True,
                select_returns=["copy_all"],
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            copied,
            [
                "\n".join(
                    [
                        "sample-app",
                        "局域网链接：https://192.168.9.6:8443/p/P0001",
                        "外网链接：https://bugs.example.com/p/P0001",
                        "成员邀请码：",
                        "- lin@example.org：code-lin",
                        "- 陈明（仅局域网）：code-chen",
                    ]
                )
            ],
        )
        plain = strip_ansi(tty_out)
        self.assertIn("已复制 sample-app 全部成员邀请列表（共 2 人）到剪贴板", plain)
        self.assertNotIn("bugpilot restart", plain)

        # 新增第二个仅局域网项目 P0002，测试多项目选择「全部项目」与「单个项目」
        repo2 = self.root / "second-app"
        repo2.mkdir()
        subprocess.run(
            ["git", "init", "-b", "develop"],
            cwd=repo2,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.run(
            ["git", "config", "user.email", "t@example.com"], cwd=repo2, check=True
        )
        subprocess.run(["git", "config", "user.name", "T"], cwd=repo2, check=True)
        (repo2 / "README.md").write_text("# second\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=repo2, check=True)
        subprocess.run(
            ["git", "commit", "-m", "init"],
            cwd=repo2,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        code, _, err = self.run_cli(
            ["init", "--no-input", "--allow-model-data"], cwd=repo2
        )
        self.assertEqual(code, 0, err)
        with patch.dict(os.environ, self.env), db.connect(write=True) as conn:
            conn.executescript(
                "INSERT INTO users(id,name,email,admin,code_hash,code) VALUES"
                "(5,'赵伟','',0,'h5','code-zhao');"
                "INSERT INTO members(project_id,user_id) VALUES('P0002',5);"
            )

        # 多项目选择「全部项目」：按项目分段，共用各自链接，同时验证 binding_stale 警告
        copied.clear()
        with (
            patch.object(
                cli_ui,
                "copy_to_clipboard",
                side_effect=lambda s: copied.append(s) or True,
            ),
            patch("bugpilot.__main__.binding_stale", return_value=True),
        ):
            code, tty_out, err = self.run_cli(
                ["code"],
                tty_mode=True,
                raw_tty=True,
                select_returns=["copy_all", "all"],
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            copied,
            [
                "\n".join(
                    [
                        "sample-app",
                        "局域网链接：https://192.168.9.6:8443/p/P0001",
                        "外网链接：https://bugs.example.com/p/P0001",
                        "成员邀请码：",
                        "- lin@example.org：code-lin",
                        "- 陈明（仅局域网）：code-chen",
                        "",
                        "second-app",
                        "局域网链接：https://192.168.9.6:8443/p/P0002",
                        "成员邀请码：",
                        "- 赵伟：code-zhao",
                    ]
                )
            ],
        )
        plain = strip_ansi(tty_out)
        self.assertIn("已复制全部项目成员邀请列表（共 2 个项目 / 3 人）到剪贴板", plain)
        self.assertIn("bugpilot restart", plain)

        # 多项目仅选择第二个项目 + 纯回环地址（仅本机链接）
        copied.clear()
        saved_ip = self.env["BUGPILOT_LAN_IP"]
        self.env["BUGPILOT_LAN_IP"] = ""
        try:
            with (
                patch.object(
                    cli_ui,
                    "copy_to_clipboard",
                    side_effect=lambda s: copied.append(s) or True,
                ),
                patch("bugpilot.__main__.binding_stale", return_value=False),
            ):
                code, tty_out, err = self.run_cli(
                    ["code"],
                    tty_mode=True,
                    raw_tty=True,
                    select_returns=["copy_all", "1"],
                )
        finally:
            self.env["BUGPILOT_LAN_IP"] = saved_ip
        self.assertEqual(code, 0, err)
        self.assertEqual(
            copied,
            [
                "\n".join(
                    [
                        "second-app",
                        "仅本机链接：https://127.0.0.1:8443/p/P0002",
                        "成员邀请码：",
                        "- 赵伟：code-zhao",
                    ]
                )
            ],
        )
        self.assertIn(
            "已复制 second-app 全部成员邀请列表（共 1 人）到剪贴板",
            strip_ansi(tty_out),
        )


if __name__ == "__main__":
    unittest.main()
