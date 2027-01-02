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
    def raw_ui(self, out):
        # A stub claiming fd 0 would be the host terminal under a real PTY.
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        inp = self.enterContext(os.fdopen(slave, "r"))
        ui = UI(stdin=inp, stdout=out)
        self.assertTrue(ui.raw_tty)
        return ui

    def test_host_pty_never_reads_into_a_captured_prompt(self):
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        with (
            os.fdopen(slave, "r") as inp,
            patch("sys.__stdin__", inp),
            patch("sys.stdin", inp),
            patch("sys.stdout", _TTYBuffer()),
            patch.dict(os.environ, BUGPILOT_NO_PROMPT="0"),
            patch("builtins.input", side_effect=AssertionError("invisible prompt")),
        ):
            for ui in (UI(), UI(plain=True), UI(stdin=inp)):
                self.assertFalse(ui.can_confirm)
                self.assertFalse(ui.interactive)
                self.assertFalse(ui.raw_tty)
                self.assertFalse(ui.confirm("继续？", default=True))
                self.assertIsNone(ui.multiselect("选择", [Option("a", "A")]))
                with self.assertRaisesRegex(ValueError, "非交互"):
                    ui.text_input("输入")

    def test_confirmation_on_real_pty_shows_risk_and_cancels_before_effect(self):
        question = "修复后自动执行仓库构建脚本并向微信发送测试构建包（可能经 COS）？"
        setcbreak = cli_ui.tty.setcbreak
        for width, key, default, result in (
            (50, b"\x1b", True, KeyboardInterrupt),
            (80, b"\x04", True, EOFError),
            (110, b"\x03", True, KeyboardInterrupt),
            (50, b"\r", False, False),
            (80, b"n", True, False),
            (110, b"y", False, True),
        ):
            with self.subTest(width=width, key=key):
                master, slave = os.openpty()
                try:

                    def feed(fd):
                        setcbreak(fd)
                        # 无控制终端的 PTY 直接传递 Ctrl+C 字节给 _read_key。
                        attrs = cli_ui.termios.tcgetattr(fd)
                        attrs[3] &= ~cli_ui.termios.ISIG
                        cli_ui.termios.tcsetattr(fd, cli_ui.termios.TCSANOW, attrs)
                        os.write(master, key)

                    with (
                        os.fdopen(slave, "r", closefd=False) as inp,
                        _TTYBuffer() as out,
                        patch.dict(
                            os.environ, COLUMNS=str(width), BUGPILOT_NO_PROMPT="0"
                        ),
                        patch.object(cli_ui.tty, "setcbreak", side_effect=feed),
                    ):
                        ui = UI(stdin=inp, stdout=out)
                        self.assertTrue(ui.raw_tty)
                        before = cli_ui.termios.tcgetattr(slave)
                        if isinstance(result, bool):
                            self.assertIs(ui.confirm(question, default=default), result)
                        else:
                            with self.assertRaises(result):
                                ui.confirm(question, default=default)
                        after = cli_ui.termios.tcgetattr(slave)
                        # macOS 在恢复 ICANON 时自动标记 PENDIN，下一次读取即清空。
                        after[3] &= ~getattr(cli_ui.termios, "PENDIN", 0)
                        self.assertEqual(after, before)
                        rendered = out.getvalue()
                        prompt = strip_ansi(rendered.split("\033[?25h")[0])
                        self.assertIn(question, prompt)
                        self.assertIn("Enter", prompt)
                        self.assertIn("Esc", prompt)
                finally:
                    os.close(master)
                    os.close(slave)

    def test_no_input_and_disabled_prompts_do_not_read_defaults(self):
        ui = UI(no_input=True, stdin=_TTYBuffer("y\n"), stdout=_TTYBuffer())
        self.assertFalse(ui.confirm("执行？", default=True))
        self.assertEqual(ui.stdin.tell(), 0)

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
        ui = self.raw_ui(out)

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
        ui = self.raw_ui(out)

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
        ui = self.raw_ui(out)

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

    def test_progress_and_spinner_write_only_to_stderr_and_degrade_when_disabled(self):
        import time

        out = _TTYBuffer()
        err = _TTYBuffer()
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(cli_ui, "_has_raw_tty", return_value=True),
        ):
            ui = UI(stdin=_TTYBuffer(), stdout=out, stderr=err)
            self.assertTrue(ui.can_animate)
            with ui.progress("正在扫描…", min_interval=0.05) as prog:
                time.sleep(0.06)
                prog.update("清理工作树：bug-P0001-1", current=1, total=2, force=True)
                time.sleep(0.06)
            self.assertEqual(out.getvalue(), "")
            rendered = strip_ansi(err.getvalue())
            self.assertIn("正在扫描…", rendered)
            self.assertIn("1/2", rendered)
            self.assertIn("bug-P0001-1", rendered)
            self.assertIn("\033[2K\033[?25h", err.getvalue())

            # Spinner also renders strictly to stderr.
            err_spin = _TTYBuffer()
            out_spin = _TTYBuffer()
            ui_spin = UI(stdin=_TTYBuffer(), stdout=out_spin, stderr=err_spin)
            with ui_spin.spinner("检测中…"):
                time.sleep(0.06)
            self.assertEqual(out_spin.getvalue(), "")
            self.assertIn("检测中…", strip_ansi(err_spin.getvalue()))

            # --plain / enabled=False / non-TTY stderr emit zero animation bytes.
            for label, kwargs, enabled in (
                ("plain", dict(plain=True, stderr=_TTYBuffer()), True),
                ("disabled", dict(plain=False, stderr=_TTYBuffer()), False),
                ("non_tty_err", dict(plain=False, stderr=io.StringIO()), True),
            ):
                with self.subTest(label=label):
                    err_buf = kwargs["stderr"]
                    ui_off = UI(stdin=_TTYBuffer(), stdout=_TTYBuffer(), **kwargs)
                    with ui_off.progress("静默测试", enabled=enabled) as p:
                        p.update("步骤 1", current=1, total=3, force=True)
                        time.sleep(0.02)
                    self.assertEqual(err_buf.getvalue(), "")

    def test_progress_suppresses_echo_and_flushes_buffered_keys_on_real_pty(self):
        import select
        import time

        master, slave = os.openpty()
        try:
            with (
                os.fdopen(slave, "r", closefd=False) as inp,
                _TTYBuffer() as out,
                _TTYBuffer() as err,
                patch.dict(os.environ, BUGPILOT_NO_PROMPT="0", TERM="xterm-256color"),
            ):
                before = cli_ui.termios.tcgetattr(slave)
                real_has_raw = cli_ui._has_raw_tty

                def _allow_err_tty(stream):
                    return True if stream is err else real_has_raw(stream)

                with patch.object(cli_ui, "_has_raw_tty", side_effect=_allow_err_tty):
                    ui = UI(stdin=inp, stdout=out, stderr=err)
                    self.assertTrue(ui.can_confirm)
                    self.assertTrue(ui.can_animate)
                    with ui.progress("正在清理…", min_interval=0.05):
                        during = cli_ui.termios.tcgetattr(slave)
                        # ECHO disabled while ISIG stays enabled for Ctrl+C.
                        self.assertEqual(during[3] & cli_ui.termios.ECHO, 0)
                        self.assertNotEqual(during[3] & cli_ui.termios.ISIG, 0)
                        # Simulate impatient keystrokes pressed during wait.
                        os.write(master, b"yy\n")
                        time.sleep(0.06)
                after = cli_ui.termios.tcgetattr(slave)
                after[3] &= ~getattr(cli_ui.termios, "PENDIN", 0)
                self.assertEqual(after, before)
                # Buffered impatient input must have been flushed.
                ready, _, _ = select.select([slave], [], [], 0.0)
                self.assertEqual(ready, [])
        finally:
            os.close(master)
            os.close(slave)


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
            BUGPILOT_PREVIEWS=str(root / "previews"),
            BUGPILOT_CACHE=str(root / "cache"),
            BUGPILOT_WORKTREES=str(root / "worktrees"),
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

    def test_new_repo_menu_and_parser_exit_contract(self):
        with patch.object(UI, "select", return_value="exit") as menu:
            code, _, err = self.run_cli([], tty_mode=True, raw_tty=True)
        self.assertEqual(code, 0, err)
        self.assertEqual(
            [item.value for item in menu.call_args.args[1]],
            [
                "init_cur",
                "projects",
                "connect",
                "cert_domain",
                "log",
                "doctor",
                "codes",
                "service",
                "help",
                "exit",
            ],
        )
        for argv, expected in (
            (["--plain", "--help"], 0),
            (["init", "--help"], 0),
            (["init", "--allow-model"], 2),
            (["doctor", "--bad-option", "--json"], 2),
        ):
            with self.subTest(argv=argv):
                output, errors = io.StringIO(), io.StringIO()
                with (
                    patch.dict(os.environ, self.env, clear=True),
                    redirect_stdout(output),
                    redirect_stderr(errors),
                    self.assertRaises(SystemExit) as raised,
                ):
                    main(argv)
                self.assertEqual(raised.exception.code, expected)
                if "--json" in argv:
                    self.assertEqual(
                        json.loads(output.getvalue())["error_kind"], "argument"
                    )
                    self.assertEqual(errors.getvalue(), "")
                elif expected:
                    self.assertIn("--allow-model", errors.getvalue())
                elif "init" in argv:
                    self.assertIn("--expect-registration", output.getvalue())
                    self.assertIn("--allow-model-data", output.getvalue())
                else:
                    self.assertEqual(
                        output.getvalue(), format_root_help(UI(plain=True))
                    )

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
        from bugpilot.__main__ import _doctor_report

        self.run_cli(["init", "--no-input", "--allow-model-data"])

        def recheck(**kwargs):
            report = _doctor_report(**kwargs)
            if svc.called:
                for state in report["services"].values():
                    state.update(healthy=True, error="")
                report["ok"] = True
            return report

        with (
            patch("httpx.get", side_effect=OSError("refused")),
            patch("bugpilot.__main__.service_command", return_value=0) as svc,
            patch("bugpilot.__main__._doctor_report", side_effect=recheck) as checks,
        ):
            code, out, err = self.run_cli(
                ["doctor"],
                tty_mode=True,
                raw_tty=True,
                select_returns=["restart"],
            )
        self.assertEqual(code, 0, err)
        svc.assert_called_once_with("restart")
        self.assertEqual(checks.call_count, 2)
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

        with (
            patch("httpx.get", side_effect=OSError("refused")),
            patch("bugpilot.__main__.service_command", return_value=0) as svc,
        ):
            code, out, err = self.run_cli(
                ["doctor"], tty_mode=True, raw_tty=True, select_returns=["start"]
            )
        self.assertEqual(code, 1, out + err)
        svc.assert_called_once_with("start")
        self.assertIn("重新检查服务", strip_ansi(out))

    def test_doctor_status_and_projects_keep_all_database_opens_read_only(self):
        self.run_cli(["init", "--no-input", "--allow-model-data"])
        connect = db.connect

        def checked_connect(**kwargs):
            self.assertTrue(db.is_read_only())
            return connect(**kwargs)

        def saved_files():
            # WAL readers take transient locks in -shm even when opened with mode=ro.
            return {
                f.relative_to(self.home): (
                    None if f.name == "bugpilot.sqlite3-shm" else f.stat().st_mtime_ns
                )
                for f in self.home.rglob("*")
                if f.is_file()
            }

        # Keep a service connection open throughout the comparison. Some SQLite
        # builds create WAL sidecars on the first reader after the last close.
        with patch.dict(os.environ, self.env):
            self.enterContext(db.connect())
        before = saved_files()
        with (
            patch.object(db, "setup") as setup,
            patch.object(db, "connect", side_effect=checked_connect),
        ):
            for command in ("projects", "doctor", "status"):
                with self.subTest(command=command):
                    for tty in (False, True):
                        _, out, err = self.run_cli(
                            [command, "--no-input"], tty_mode=tty, raw_tty=tty
                        )
                        self.assertIn("P0001", out + err)
            setup.assert_not_called()
        self.assertEqual(before, saved_files())

    def test_storage_hints_are_read_only_and_do_not_change_cleanup_authorization(self):
        from bugpilot import repair
        from bugpilot.cli import diagnostics

        with (
            patch("httpx.get", side_effect=OSError("refused")),
            patch.object(
                diagnostics, "_storage_report", wraps=diagnostics._storage_report
            ) as scan,
            patch.object(
                repair, "clean_worktrees", wraps=repair.clean_worktrees
            ) as clean,
        ):
            self.assertEqual(
                self.run_cli(["init", "--allow-model-data", "--no-input"])[0], 0
            )
            code, out, err = self.run_cli(["status", "--no-input"])
            self.assertEqual(code, 0, err)
            self.assertIn("数据盘可用空间", out)
            self.assertIn("bugpilot doctor", out)
            self.assertIn("bugpilot clean --dry-run", out)
            clean.assert_not_called()
            scan.assert_not_called()
            for tty in (True, False):
                code, out, err = self.run_cli(["doctor", "--no-input"], tty_mode=tty)
                self.assertEqual(code, 1, err)
                self.assertIn("数据库快照文件 0 个（未校验）", out)
                self.assertIn("勿直接覆盖现库", out)
                self.assertIn("bugpilot clean --dry-run", out)
            code, out, err = self.run_cli(["doctor", "--json"])
            report = json.loads(out)
            self.assertEqual(code, 1, err)
            self.assertFalse(report["ok"])
            self.assertGreater(report["storage"]["usage"]["database"]["bytes"], 0)
            self.assertNotIn(str(self.root), json.dumps(report["storage"]))
            self.assertEqual(scan.call_count, 3)
            clean.assert_not_called()
            for tty in (True, False):
                code, out, err = self.run_cli(["clean", "--dry-run"], tty_mode=tty)
                self.assertEqual(code, 0, err)
                self.assertIn("另行备份", out)
            self.assertEqual(clean.call_count, 2)
            self.assertTrue(
                all(call.kwargs["dry_run"] for call in clean.call_args_list)
            )
            self.assertEqual(scan.call_count, 3)

    def test_site_local_check_never_creates_or_migrates_storage(self):
        with (
            patch("bugpilot.site.connector", return_value="/usr/bin/cloudflared"),
            patch.object(db, "setup", wraps=db.setup) as setup,
            patch.object(db, "connect", wraps=db.connect) as connect,
        ):
            code, out, err = self.run_cli(["site", "--no-input"])
            self.assertEqual(code, 0, err)
            self.assertIn("本机检查", out)
            self.assertFalse(self.home.exists())
            setup.assert_not_called()
            connect.assert_not_called()

            with patch.dict(os.environ, self.env, clear=True):
                db.setup()
            setup.reset_mock()
            connect.reset_mock()
            code, out, err = self.run_cli(["site"])
            self.assertEqual(code, 0, err)
            self.assertIn("本机检查", out)
            setup.assert_not_called()
            connect.assert_called_once_with()

    def test_notify_search_and_sessions_do_not_initialize_local_storage(self):
        from bugpilot import notify

        with (
            patch.object(notify, "search_users", return_value=[]) as search,
            patch.object(notify, "list_sessions", return_value=[]) as sessions,
            patch.object(notify, "drain") as drain,
        ):
            for args in (["search", "sample"], ["sessions"]):
                code, out, err = self.run_cli(["notify", *args])
                self.assertEqual(code, 0, out + err)
                self.assertFalse(self.home.exists())
            search.assert_called_once_with("sample")
            sessions.assert_called_once_with()
            drain.assert_not_called()
            code, out, err = self.run_cli(["notify", "--drain"])
            self.assertEqual(code, 0, out + err)
            drain.assert_called_once_with()
            self.assertTrue((self.home / "bugpilot.sqlite3").is_file())

    def test_domain_json_never_prompts_or_prints_progress(self):
        from types import SimpleNamespace
        from bugpilot import domain

        self.env["BUGPILOT_CF_DNS_TOKEN"] = "fake-key-for-dns-test"
        self.env["FORCE_COLOR"] = "1"
        with (
            patch.object(
                domain,
                "setup_domain",
                return_value=SimpleNamespace(wildcard=True, days_left=80),
            ),
            patch.object(domain, "status_summary", return_value={"configured": True}),
            patch.object(domain, "active_hostname", return_value="demo.example.org"),
            patch.object(domain, "diagnose_dns", return_value={"ok": True}),
            patch("bugpilot.cli.domain_cert.refresh_qr_codes"),
            patch("bugpilot.cli.domain_cert._prompt_secret") as prompt,
        ):
            for flags in (["--json", "set"], ["set", "--json"]):
                code, out, err = self.run_cli(
                    [
                        "domain",
                        *flags,
                        "--provider",
                        "cloudflare",
                        "--hostname",
                        "demo.example.org",
                    ],
                    tty_mode=True,
                    raw_tty=True,
                )
                self.assertEqual(code, 0, out + err)
                self.assertTrue(json.loads(out)["configured"])
                self.assertNotIn(self.env["BUGPILOT_CF_DNS_TOKEN"], out + err)
            prompt.assert_not_called()

    def test_init_cancellation_after_registration_retains_settings_and_repeats_read_only(
        self,
    ):
        with (
            patch.object(UI, "confirm", return_value=False),
            patch(
                "bugpilot.__main__._init_step_guides_and_verify",
                side_effect=KeyboardInterrupt,
            ) as optional,
        ):
            code, out, err = self.run_cli(
                ["init", "--allow-model-data", "--name", "sample"],
                tty_mode=True,
                raw_tty=True,
                select_returns=["lan"],
            )
            self.assertEqual(code, 130, out + err)
            self.assertIn("已保存项目登记 P0001", strip_ansi(out))
            code, out, err = self.run_cli(
                ["init"], tty_mode=True, raw_tty=True, select_returns=["status"]
            )
            self.assertEqual(code, 0, out + err)
            self.assertIn("保留已有登记与设置", strip_ansi(out))
            self.assertIn("sample", strip_ansi(out))
            optional.assert_called_once()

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
        (self.repo / "index.html").write_text("<p>sample</p>")
        code, out, err = self.run_cli(
            ["static-preview", "set", "--mode", "direct", "--dist", ".", "--json"]
        )
        self.assertEqual(code, 0, out + err)
        for command in ("projects", "status", "doctor"):
            _, out, err = self.run_cli([command, "--no-input"], tty_mode=True)
            self.assertIn("网页静态预览", strip_ansi(out + err))
        _, out, err = self.run_cli(["doctor", "--json"])
        preview = json.loads(out)["projects"][0]["readiness"]["previews"]["static"]
        self.assertTrue(preview["configured"])
        self.assertFalse(preview["enabled"])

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
            '{"type":"tool_execution_start","toolName":"bash","args":{"command":"echo token=aaaaaaaaaaaaaaaaaaaaaaa"}}\n'
            "Authorization: Bearer bbbbbbbbbbbbbbbbbbbbbbbb\n"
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
        self.assertNotIn("aaaaaaaaaaa", plain)
        self.assertNotIn("bbbbbbbbbbb", plain)
        private = self.root / "private"
        private.write_text("unrelated content\n")
        log_file.unlink()
        log_file.symlink_to(private)
        code, out, err = self.run_cli(["log", "5"])
        self.assertEqual(code, 1, out + err)
        self.assertNotIn("unrelated content", out + err)

    def test_preview_tail_ignores_redirected_and_shared_files(self):
        from bugpilot import runlog

        with patch.dict(os.environ, self.env):
            path = runlog.log_path("wechat", 5)
            path.parent.mkdir(mode=0o700, parents=True)
            path.write_text("ordinary log\n")
            self.assertEqual(runlog.tail("wechat", 5), "ordinary log\n")
            outside = self.root / "outside-logs"
            outside.mkdir()
            private = outside / path.name
            private.write_text("unrelated content\n")
            path.unlink()
            path.symlink_to(private)
            self.assertIsNone(runlog.tail("wechat", 5))
            path.unlink()
            path.hardlink_to(private)
            self.assertIsNone(runlog.tail("wechat", 5))
            path.unlink()
            path.parent.rmdir()
            path.parent.symlink_to(outside, target_is_directory=True)
            self.assertIsNone(runlog.tail("wechat", 5))

    def test_run_targets_the_actual_repair_log_after_a_global_merge(self):
        self.run_cli(["init", "--no-input", "--allow-model-data"])
        results = [
            dict(
                task="merge-P0002-1",
                project_id="P0002",
                number=1,
                run_id=51,
                stage="merge",
                error="",
                commits=[],
                result="merged",
            ),
            dict(
                task="P0001-1",
                project_id="P0001",
                number=1,
                run_id=43,
                stage="repair",
                error="",
                commits=[],
                result="modified",
            ),
        ]
        with (
            patch("bugpilot.worker.run", return_value=results),
            patch("bugpilot.runlog.run_log") as log,
        ):
            code, out, err = self.run_cli(
                ["run"], tty_mode=True, raw_tty=True, select_returns=["log"]
            )
        self.assertEqual(code, 0, out + err)
        self.assertIn("全部项目", strip_ansi(out))
        self.assertIn("运行 #51", strip_ansi(out))
        self.assertIn("运行 #43", strip_ansi(out))
        self.assertEqual(log.call_args.args[0].run, 43)

    def test_nested_gradle_candidates_use_argv_and_safe_npm_names(self):
        from bugpilot.__main__ import _detect_android_build_commands

        (self.repo / "android").mkdir()
        wrapper = self.repo / "android/gradlew"
        wrapper.write_text("#!/bin/sh\n")
        wrapper.chmod(0o755)
        (self.repo / "package.json").write_text(
            json.dumps(
                {
                    "scripts": {
                        "build:apk": "do",
                        "android && rm": "skip",
                        "--android": "skip",
                    }
                }
            )
        )
        commands = [item[0] for item in _detect_android_build_commands(self.repo, "")]
        self.assertIn("npm run build:apk", commands)
        self.assertIn("./android/gradlew -p android assembleRelease", commands)
        self.assertTrue(all("&&" not in c and "--android" not in c for c in commands))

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

    def test_guided_init_enter_neither_executes_nor_grants_optional_actions(self):
        from bugpilot import guides
        from bugpilot.previews import android, ios

        report = {
            "git": {"branches": ["main"]},
            "stacks": [
                {
                    "stack": "Flutter",
                    "subdir": ".",
                    "sdk_ready": False,
                    "recommended_manager": "fvm",
                    "manager_installed": True,
                    "required_spec": "3",
                    "install_actions": [{"tool": "flutter"}],
                    "install_sdk_cmd": "fvm install 3",
                }
            ],
            "recommendations": {"preview_candidates": ["android", "ios"]},
        }

        def choose_default(_ui, title, options, **kwargs):
            if title == "下一步操作":
                return "exit"
            return options[kwargs.get("default", 0)].value

        def confirm(_ui, question, *, default=False):
            if "发送上述数据" in question:
                self.assertFalse(default)
                return True
            self.assertFalse(default, question)
            return default

        def choose_none(_ui, title, options, **kwargs):
            self.assertFalse(kwargs.get("defaults"), title)
            return []

        with (
            patch("bugpilot.inspect_env.inspect_project", return_value=report),
            patch("bugpilot.__main__._execute_sdk_install_action") as install,
            patch.object(UI, "select", choose_default),
            patch.object(UI, "multiselect", choose_none),
            patch.object(UI, "confirm", confirm),
            patch.object(
                guides, "detect_validation_commands", return_value=[("npm test", "")]
            ),
            patch.object(guides, "verify_in_sandbox") as run,
            patch.object(guides, "save_repo_guide") as save,
            patch.object(android, "discover_signing_candidates") as apk,
            patch.object(ios, "discover_signing_candidates") as ipa,
        ):
            for _ in range(2):
                code, out, err = self.run_cli(["init"], tty_mode=True, raw_tty=True)
                self.assertEqual(code, 0, out + err)
            for step in (install, run, save, apk, ipa):
                step.assert_not_called()
        with patch.dict(os.environ, self.env), db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT auto_merge,access FROM projects").fetchone()[:],
                (0, "lan"),
            )

    def test_manual_signing_fingerprints_require_no_secret_discovery(self):
        from bugpilot.__main__ import _pick_android_cert, _pick_ios_cert
        from bugpilot.previews import android, ios

        digest = "ab" * 32
        ui = UI(stdin=_TTYBuffer(), stdout=_TTYBuffer())
        with (
            patch.object(UI, "confirm", return_value=False),
            patch.object(UI, "text_input", return_value=digest),
            patch.object(UI, "select", return_value="__manual__"),
            patch.object(
                android, "discover_signing_candidates", return_value=[]
            ) as apk,
            patch.object(ios, "discover_signing_candidates", return_value=[]) as ipa,
            patch(
                "bugpilot.cli.preview_wizards._recent_download_certs", return_value=[]
            ) as certs,
        ):
            self.assertEqual(
                _pick_android_cert(self.repo, "org.test", "", None, None, ui),
                (None, digest, "hex"),
            )
            self.assertEqual(
                _pick_ios_cert("org.test", "", None, None, ui), (None, digest)
            )
            apk.assert_not_called()
            ipa.assert_not_called()
            certs.assert_not_called()

    def test_mobile_automation_needs_separate_choices(self):
        from bugpilot.__main__ import _ask_build_preview_enable_choice

        for platform in ("Android", "iOS"):
            for answers, expected in (
                ([False], (False, False, False)),
                ([True, False, False], (True, False, False)),
                ([True, True, False, False], (True, False, False)),
                ([True, True, True, False, False], (True, False, False)),
                ([True, True, True, True, False], (True, True, False)),
                ([True, True, True, True, True], (True, True, True)),
            ):
                ui = UI(stdin=_TTYBuffer(), stdout=_TTYBuffer())
                ui.raw_tty = True
                with (
                    self.subTest(platform=platform, answers=answers),
                    patch.object(ui, "confirm", side_effect=answers) as ask,
                    patch.object(ui, "select", return_value="all_with_merge"),
                ):
                    actual = _ask_build_preview_enable_choice(
                        platform_label=platform,
                        has_build_cmd=True,
                        single_repo=True,
                        already_enabled=False,
                        already_auto_build=False,
                        already_auto_merge=False,
                        ui=ui,
                    )
                    self.assertEqual(actual, expected)
                    self.assertEqual(ask.call_count, len(answers))
                    self.assertTrue(
                        all(
                            not call.kwargs.get("default")
                            for call in ask.call_args_list
                        )
                    )

    def test_mobile_disabled_auto_requires_fresh_grants_even_on_enable(self):
        from bugpilot.__main__ import _ask_build_preview_enable_choice
        from bugpilot.previews import android, ios

        self.assertEqual(
            self.run_cli(["init", "--no-input", "--allow-model-data"])[0], 0
        )
        with patch.dict(os.environ, self.env):
            for platform, module in (("Android", android), ("iOS", ios)):
                ui = UI(stdin=_TTYBuffer(), stdout=_TTYBuffer())
                ui.raw_tty = True
                for answers, expected in (
                    ([True, False], (False, False, False)),
                    ([True, True, False], (False, False, False)),
                    ([True, True, True, False], (False, False, False)),
                    ([True] * 4, (True, True, False)),
                ):
                    with (
                        self.subTest(platform=platform, answers=answers),
                        patch.object(ui, "confirm", side_effect=answers) as ask,
                    ):
                        actual = _ask_build_preview_enable_choice(
                            platform_label=platform,
                            has_build_cmd=True,
                            single_repo=True,
                            already_enabled=False,
                            already_auto_build=True,
                            already_auto_merge=True,
                            ui=ui,
                        )
                        self.assertEqual(actual, expected)
                        self.assertEqual(ask.call_count, len(answers))
                base = [platform.lower(), "set", "--project", "P0001", "--no-input"]
                flags = [
                    "--package" if module is android else "--bundle-id",
                    "org.test.app",
                    "--cert-sha256",
                    "ab" * 32,
                    "--build-command",
                    "build",
                    "--auto-build",
                ]
                self.assertEqual(self.run_cli(base + flags)[0], 0)
                with db.connect(write=True) as conn:
                    module.set_enabled(conn, "P0001", False, "管理员")
                code, out, err = self.run_cli(base + ["--enable"])
                self.assertEqual(code, 1, out + err)
                self.assertIn("--auto-build", out + err)
                with db.connect() as conn:
                    cfg = module.config(conn, "P0001")
                    self.assertEqual((cfg["enabled"], cfg["auto_build"]), (0, 1))
                self.assertEqual(self.run_cli(base + ["--auto-build"])[0], 0)
                with db.connect() as conn:
                    cfg = module.config(conn, "P0001")
                    self.assertEqual((cfg["enabled"], cfg["auto_build"]), (1, 1))

    def test_mobile_set_wizard_respects_concurrent_disable(self):
        from bugpilot.previews import android, ios

        self.assertEqual(
            self.run_cli(["init", "--no-input", "--allow-model-data"])[0], 0
        )
        for module in (android, ios):
            base = [module.BUILDER, "set", "--project", "P0001"]
            flags = [
                "--package" if module is android else "--bundle-id",
                "org.test.app",
                "--cert-sha256",
                "ab" * 32,
                "--build-command",
                "build",
                "--enable",
            ]
            self.assertEqual(self.run_cli(base + flags)[0], 0)

            def confirm(question, **kwargs):
                if "自动构建读取" in question:
                    with db.connect(write=True) as conn:
                        module.set_enabled(conn, "P0001", False, "管理员")
                return "只读检查" not in question and "合入" not in question

            with (
                self.subTest(platform=module.BUILDER),
                patch.dict(os.environ, self.env),
                patch.object(UI, "confirm", side_effect=confirm),
                patch.object(
                    UI,
                    "select",
                    side_effect=lambda _, opts, **kw: opts[kw.get("default", 0)].value,
                ),
            ):
                code, out, err = self.run_cli(base, tty_mode=True, raw_tty=True)
                self.assertEqual(code, 1, out + err)
                self.assertIn("已变化", out + err)
                with db.connect() as conn:
                    cfg = module.config(conn, "P0001")
                    self.assertEqual((cfg["enabled"], cfg["auto_build"]), (0, 0))

    def test_init_switches_recheck_config_and_placeholder_before_write(self):
        from bugpilot.__main__ import _init_step_switches
        from bugpilot.previews import wechat

        self.assertEqual(
            self.run_cli(["init", "--no-input", "--allow-model-data"])[0], 0
        )
        ui = UI(stdin=_TTYBuffer(), stdout=_TTYBuffer())
        with patch.dict(os.environ, self.env), db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO wechat_configs(project_id,test_script,test_dist,test_appid,updated_at) "
                "VALUES('P0001','build','dist','wx1111111111111111','same-time')"
            )
        for change in ("placeholder", "script", "repos"):

            def choose(_title, options, **kwargs):
                self.assertIn("wechat_auto", [opt.value for opt in options])
                if change == "placeholder":
                    mode.return_value = False
                elif change == "script":
                    with db.connect(write=True) as conn:
                        conn.execute("UPDATE wechat_configs SET test_script='changed'")
                else:
                    with db.connect(write=True) as conn:
                        conn.execute(
                            "UPDATE projects SET repos=json_set(repos,'$[0].branch','other')"
                        )
                return ["wechat_auto", "auto_merge"]

            with (
                self.subTest(change=change),
                patch.dict(os.environ, self.env),
                patch.object(wechat, "placeholder", return_value=True) as mode,
                patch.object(wechat, "resolve_node", return_value=(None, None, "24")),
                patch.object(
                    wechat, "tool_status", return_value=type("Tool", (), {"ok": True})()
                ),
                patch.object(wechat, "key_ok", return_value=True),
                patch.object(ui, "multiselect", side_effect=choose),
                patch.object(ui, "confirm", return_value=True),
            ):
                info = _init_step_switches("P0001", ui, explicit_auto_merge=None)
                self.assertFalse(
                    info.wechat.enabled or info.wechat.auto_preview or info.auto_merge
                )
                self.assertIn("已变化", ui.stdout.getvalue())

    def test_guided_init_one_stop_flutter_binds_android_and_ios_and_enables_automation(
        self,
    ):
        from bugpilot import guides
        from bugpilot.previews import android, ios

        flutter_repo = self.root / "flutter-starter"
        (flutter_repo / "lib").mkdir(parents=True)
        (flutter_repo / "test").mkdir(parents=True)
        (flutter_repo / "android/app").mkdir(parents=True)
        (flutter_repo / "ios/Runner.xcodeproj").mkdir(parents=True)
        (flutter_repo / "pubspec.yaml").write_text(
            "name: flutter_starter\n"
            "environment:\n"
            "  sdk: ^3.5.0\n"
            "dependencies:\n"
            "  flutter:\n"
            "    sdk: flutter\n",
            encoding="utf-8",
        )
        (flutter_repo / "lib/main.dart").write_text(
            "void main() {}\n", encoding="utf-8"
        )
        (flutter_repo / "test/widget_test.dart").write_text(
            "void main() {}\n", encoding="utf-8"
        )
        (flutter_repo / "android/app/build.gradle").write_text(
            "android {\n"
            '  defaultConfig { applicationId "com.example.flutter_starter" }\n'
            "  buildTypes { release { signingConfig signingConfigs.debug } }\n"
            "}\n",
            encoding="utf-8",
        )
        (flutter_repo / "ios/Podfile").write_text(
            "platform :ios, '13.0'\n", encoding="utf-8"
        )
        (flutter_repo / "ios/Runner.xcodeproj/project.pbxproj").write_text(
            "PRODUCT_BUNDLE_IDENTIFIER = com.example.flutterStarter;\n",
            encoding="utf-8",
        )
        (flutter_repo / ".gitignore").write_text(
            "android/key.properties\nandroid/local.properties\n.env\n",
            encoding="utf-8",
        )
        subprocess.run(
            ["git", "init", "-q", "-b", "main", flutter_repo], env=self.env, check=True
        )
        subprocess.run(
            ["git", "-C", str(flutter_repo), "add", "."], env=self.env, check=True
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(flutter_repo),
                "-c",
                "user.name=T",
                "-c",
                "user.email=t@example.invalid",
                "commit",
                "-qm",
                "flutter init",
            ],
            env=self.env,
            check=True,
        )
        # 存在被 Git 忽略的本地签名与配置文件时，真实终端向导也自动关联、不打扰用户询问 --restore
        (flutter_repo / "android/key.properties").write_text(
            "keyAlias=upload\n", encoding="utf-8"
        )
        (flutter_repo / "android/local.properties").write_text(
            "sdk.dir=/tmp/sdk\n", encoding="utf-8"
        )
        (flutter_repo / ".env").write_text("API_ENV=dev\n", encoding="utf-8")
        tracked_before = subprocess.check_output(
            ["git", "-C", str(flutter_repo), "status", "--porcelain"],
            env=self.env,
            text=True,
        )
        self.assertEqual(tracked_before, "")

        dbg_digest = "33" * 32
        ios_digest = "44" * 32

        # 明确选择验证命令、两个平台和相应的自动化授权。
        # 1. 选择本项目访问范围 -> "lan"
        # 2. 确认项目的自动化测试/检查命令 -> "flutter pub get && flutter analyze && flutter test"
        # 3. Android 包名 -> "com.example.flutter_starter"
        # 4. Android 签名 -> f"ready:debug:{dbg_digest}"
        # 5. Android 构建配方 -> "configure"
        # 6. Android 构建命令 -> "flutter build apk --release --no-pub"
        # 7. Android APK 产物规则 -> "build/app/outputs/flutter-apk/app-release.apk"
        # 8. iOS Bundle ID -> "com.example.flutterStarter"
        # 9. iOS 签名 -> f"hex:{ios_digest}"
        # 10. iOS 构建配方 -> "configure"
        # 11. iOS 构建命令 -> "flutter build ipa --release --no-pub --export-method development"
        # 12. iOS IPA 产物规则 -> "build/ios/ipa/*.ipa"
        # 13. 下一步操作 -> "exit"
        def pick_first_select(self_ui, title, options, **kwargs):
            if title == "下一步操作":
                return "exit"
            if "验证命令" in title or "自动构建配方" in title:
                return options[0].value
            return options[kwargs.get("default", 0)].value

        def grant_platforms_and_automation(self_ui, title, options, **kwargs):
            self.assertFalse(kwargs.get("defaults"), title)
            grants = {"android", "ios", "android_auto", "ios_auto", "auto_merge"}
            return [opt.value for opt in options if opt.value in grants]

        with (
            patch.object(UI, "select", pick_first_select),
            patch.object(UI, "multiselect", grant_platforms_and_automation),
            patch.object(
                UI,
                "confirm",
                side_effect=lambda q, **_: "别名" not in q and "邀请码" not in q,
            ),
            patch.object(cli_ui, "copy_to_clipboard", return_value=True),
            patch.object(
                android,
                "tools",
                return_value=(
                    Path("/tmp/aapt2"),
                    Path("/tmp/apksigner.jar"),
                    Path("/tmp/bin/java"),
                ),
            ),
            patch.object(
                android,
                "discover_signing_candidates",
                return_value=[
                    {
                        "kind": "ready",
                        "source": "debug",
                        "cert_sha256": dbg_digest,
                        "subject": "本机 Android Debug 默认签名（~/.android/debug.keystore）",
                        "hint": "零配置开箱即用",
                    }
                ],
            ),
            patch.object(
                ios,
                "discover_signing_candidates",
                return_value=[
                    {
                        "cert_sha256": ios_digest,
                        "subject": "Apple Development: Tester",
                        "team_id": "TEAM123",
                        "export_method": "development",
                        "profile_name": "iOS Team Provisioning Profile",
                        "device_count": 2,
                        "expires_at": "2027-12-31",
                    }
                ],
            ),
            patch.object(
                guides,
                "verify_in_sandbox",
                return_value={
                    "ok": True,
                    "project_id": "P0002",
                    "repo": "flutter-starter",
                    "branch": "main",
                    "command": "flutter pub get && flutter analyze && flutter test",
                    "exit_code": 0,
                    "timed_out": False,
                    "duration_seconds": 1.2,
                    "output": "All tests passed!",
                },
            ) as mock_verify,
        ):
            code, out, err = self.run_cli(
                ["init"],
                cwd=flutter_repo,
                tty_mode=True,
                raw_tty=True,
            )

        self.assertEqual(code, 0, out + err)
        plain = strip_ansi(out)
        self.assertIn("BugPilot 一站式项目接入向导", plain)
        self.assertIn("隔离沙箱自动化测试通过", plain)
        self.assertIn("编译时自动只读关联未入库", plain)
        self.assertNotIn("构建前是否需要只读挂回", plain)
        self.assertIn("项目一站式接入完成", plain)
        mock_verify.assert_called_once()
        self.assertEqual(
            mock_verify.call_args.args[1],
            "flutter pub get && flutter analyze && flutter test",
        )

        # 业务仓库保持 100% 干净只读，未写入任何配置文件
        status_after = subprocess.check_output(
            ["git", "-C", str(flutter_repo), "status", "--porcelain"],
            env=self.env,
            text=True,
        )
        self.assertEqual(status_after, "")

        # 数据库中双端预览、自动构建、自动合入与托管规范全部一次就绪
        with patch.dict(os.environ, self.env, clear=True), db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM projects WHERE root=?", (str(flutter_repo),)
            ).fetchone()
            self.assertIsNotNone(row)
            proj = db.project(conn, row)
            self.assertTrue(proj.auto_merge)
            self.assertEqual(proj.recommended_previews, ["android", "ios"])
            self.assertTrue(proj.android and proj.android.configured)
            self.assertTrue(proj.android.enabled and proj.android.auto_build)
            self.assertEqual(proj.android.package_name, "com.example.flutter_starter")
            self.assertTrue(proj.ios and proj.ios.configured)
            self.assertTrue(proj.ios.enabled and proj.ios.auto_build)
            self.assertEqual(proj.ios.bundle_id, "com.example.flutterStarter")
            g_rep = guides.project_guides_report(proj.id)
            self.assertEqual(g_rep["repositories"][0]["effective_source"], "managed")
            self.assertIn(
                "flutter pub get && flutter analyze && flutter test",
                g_rep["repositories"][0]["managed_content"],
            )

    def test_empty_project_never_expands_to_current_or_all_projects(self):
        from bugpilot import projects, repair

        with patch("httpx.get", side_effect=OSError("refused")):
            self.assertEqual(self.run_cli(["init", "--allow-model-data"])[0], 0)
        with (
            patch.object(
                repair, "clean_worktrees", wraps=repair.clean_worktrees
            ) as clean,
            patch.object(projects, "delete_project") as remove,
        ):
            for target in ("", "  "):
                for command in (
                    ["clean", "--project", target],
                    ["remove", "--project", target],
                    ["remove", target],
                ):
                    with self.subTest(command=command):
                        code, out, _ = self.run_cli([*command, "--yes", "--json"])
                        self.assertEqual(code, 1)
                        self.assertIn("项目编号不能为空", json.loads(out)["error"])
            clean.assert_not_called()
            remove.assert_not_called()

    def test_remove_project_cli_requires_confirmation_respects_busy_and_preserves_git_repo(
        self,
    ):
        code, _, err = self.run_cli(["init", "--no-input", "--allow-model-data"])
        self.assertEqual(code, 0, err)
        code, _, err = self.run_cli(
            ["guide", "set", "--project", "P0001", "--toolchain", "python=3.13.13"]
        )
        self.assertEqual(code, 0, err)
        qr_file = self.home / "qr" / "P0001.png"
        self.assertTrue(qr_file.is_file())

        # 1. 非交互模式未传 --yes 一律拒绝，防止脚本误删
        code, out, err = self.run_cli(["remove", "P0001"], tty_mode=False)
        self.assertEqual(code, 1)
        self.assertIn("--yes", out + err)

        code, out, _ = self.run_cli(["remove", "P0001", "--json"], tty_mode=False)
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])

        # 2. 位置参数与 --project 不一致时报错拦截
        code, out, err = self.run_cli(
            ["remove", "P0001", "--project", "P0009", "--yes"], tty_mode=False
        )
        self.assertEqual(code, 1)
        self.assertIn("不一致", out + err)

        # 3. 交互终端默认聚焦“否”：直接回车取消，项目完好无损
        code, _, _ = self.run_cli(
            ["remove"],
            tty_mode=True,
            stdin_text="\n",
        )
        self.assertEqual(code, 130)
        self.assertTrue(qr_file.is_file())

        # 4. 存在运行中任务时拒绝删除
        with (
            patch.dict(os.environ, self.env, clear=True),
            db.connect(write=True) as conn,
        ):
            uid = conn.execute(
                "INSERT INTO users(name,code_hash,admin) VALUES('A','h',1)"
            ).lastrowid
            conn.execute(
                "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,priority,"
                "module,device,version,steps,expected,status,created_at,updated_at) "
                "VALUES('P0001',1,?,'A','bug',1,'','','','','','fixing','2026-01-01','2026-01-01')",
                (uid,),
            )
            run_id = conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch) "
                "VALUES('P0001',1,'agent','running','2026-01-01',1,'bugpilot/bug-P0001-1')"
            ).lastrowid

        code, out, _ = self.run_cli(
            ["remove", "P0001", "--yes", "--json"], tty_mode=False
        )
        self.assertEqual(code, 1)
        busy_payload = json.loads(out)
        self.assertFalse(busy_payload["ok"])
        self.assertIn("请结束后再删除项目", busy_payload["error"])
        self.assertTrue(qr_file.is_file())

        with (
            patch.dict(os.environ, self.env, clear=True),
            db.connect(write=True) as conn,
        ):
            conn.execute("UPDATE runs SET result='manual' WHERE id=?", (run_id,))

        # 5. 在非仓库目录交互选择项目并输入 y 确认删除：本机受管数据清空，原 Git 仓库完好
        code, out, err = self.run_cli(
            ["remove"],
            cwd=self.other_dir,
            tty_mode=True,
            stdin_text="1\ny\n",
        )
        self.assertEqual(code, 0, out + err)
        plain = strip_ansi(out)
        self.assertIn("已从 BugPilot 移除项目 P0001", plain)
        self.assertFalse(qr_file.exists())
        self.assertTrue((self.repo / "app.py").is_file())

        # 6. 重新登记分配新编号 P0002（编号不复用），并支持 --yes --json 非交互删除
        code, _, err = self.run_cli(["init", "--no-input", "--allow-model-data"])
        self.assertEqual(code, 0, err)
        code, out, err = self.run_cli(
            ["remove", "--project", "P0002", "--yes", "--json"], tty_mode=False
        )
        self.assertEqual(code, 0, out + err)
        deleted_payload = json.loads(out)
        self.assertEqual(
            (deleted_payload["ok"], deleted_payload["deleted"]), (True, "P0002")
        )
        with patch.dict(os.environ, self.env, clear=True), db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM projects").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM repo_guides").fetchone()[0], 0
            )

    def test_static_preview_set_custom_wizard_uses_text_input_without_crash(self):
        (self.repo / "site").mkdir()
        (self.repo / "site/index.html").write_text("<!doctype html><h1>Hi</h1>\n")
        subprocess.run(
            ["git", "-C", str(self.repo), "add", "site/index.html"],
            env=self.env,
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-qm",
                "add site",
            ],
            env=self.env,
            check=True,
        )
        code, _, err = self.run_cli(["init", "--no-input", "--allow-model-data"])
        self.assertEqual(code, 0, err)

        # Enter custom direct-HTML mode, setting dir="site", dist=".", access="lan", auto=no
        inputs = iter(["site", "."])
        with (
            patch.object(UI, "text_input", side_effect=lambda *a, **kw: next(inputs)),
            patch.object(
                UI, "confirm", side_effect=lambda q, **_: "启用" in q or "保存" in q
            ),
        ):
            code, out, err = self.run_cli(
                ["static-preview", "set", "--project", "P0001"],
                tty_mode=True,
                raw_tty=True,
                select_returns=["custom", "direct", "lan"],
            )
        self.assertEqual(code, 0, out + err)
        self.assertIn("已登记并启用网页静态预览", strip_ansi(out))
        with patch.object(UI, "confirm", return_value=False):
            self.assertEqual(
                self.run_cli(["static-preview", "set"], tty_mode=True)[0], 0
            )
        for flags in ([], ["--mode", "direct", "--dir", "site"]):
            code, data, err = self.run_cli(
                ["static-preview", "set", "--json", *flags], tty_mode=True
            )
            self.assertEqual(code, 0, err)
            saved = json.loads(data)
            self.assertTrue(saved["enabled"])
            self.assertFalse(saved["auto_preview"])
            self.assertEqual(saved["access"], "lan")
            self.assertEqual(saved["dir"], "site")

    def test_agents_refresh_styled_tty_handles_success_and_error_without_ui_crash(self):
        # Success path uses ui.note (previously crashed on ui.info)
        code, out, err = self.run_cli(
            ["agents", "refresh"],
            tty_mode=True,
            raw_tty=True,
        )
        self.assertEqual(code, 0, out + err)
        self.assertIn("已刷新 Pi 模型目录", strip_ansi(out))

        # Error path uses ui.error (previously crashed on ui.err)
        from bugpilot import agents as agents_mod

        with patch.object(
            agents_mod,
            "catalog",
            side_effect=agents_mod.Unavailable("未找到本机 Pi"),
        ):
            code, out, err = self.run_cli(
                ["agents", "refresh"],
                tty_mode=True,
                raw_tty=True,
            )
        self.assertEqual(code, 1)
        self.assertIn("Pi", strip_ansi(out + err))

    def test_init_optional_path_arg_and_preflight_git_blocker_fail_fast(self):
        # 1. `bugpilot init <path>` from outside the repo registers target repo.
        code, out, err = self.run_cli(
            ["init", str(self.repo), "--no-input", "--allow-model-data"],
            cwd=self.other_dir,
        )
        self.assertEqual(code, 0, out + err)
        self.assertIn("P0001", out)

        # 2. Empty Git repo (no commits) fails fast in Step 1 before any confirmation.
        empty_repo = self.root / "empty-git"
        subprocess.run(["git", "init", "-q", empty_repo], env=self.env, check=True)
        confirm = patch.object(
            UI, "confirm", side_effect=AssertionError("must fail fast before confirm")
        )
        with confirm:
            code, out, err = self.run_cli(
                ["init"],
                cwd=empty_repo,
                tty_mode=True,
                raw_tty=True,
            )
        self.assertEqual(code, 1)
        self.assertIn("首次提交", strip_ansi(out + err))

    def test_guided_init_can_replace_a_missing_branch_explicitly(self):
        code, out, err = self.run_cli(["init", "--no-input", "--allow-model-data"])
        self.assertEqual(code, 0, out + err)
        subprocess.run(
            ["git", "-C", str(self.repo), "branch", "-m", "replacement"],
            env=self.env,
            check=True,
        )
        code, out, err = self.run_cli(["init"], tty_mode=True, raw_tty=True)
        self.assertEqual(code, 1)
        self.assertIn("已登记的主分支已不存在", strip_ansi(out + err))
        with (
            patch.object(UI, "confirm", return_value=False),
            patch.object(UI, "multiselect", return_value=[]),
            patch("bugpilot.__main__._init_step_guides_and_verify", return_value=False),
        ):
            code, out, err = self.run_cli(
                ["init", "--branch", "replacement"],
                tty_mode=True,
                raw_tty=True,
                select_returns=["lan", None],
            )
        self.assertEqual(code, 0, out + err)
        with patch.dict(os.environ, self.env, clear=True), db.connect() as conn:
            row = conn.execute("SELECT * FROM projects WHERE id='P0001'").fetchone()
            self.assertEqual(row["main_branch"], "replacement")

    def test_sandbox_requires_command_and_network_permissions_on_every_attempt(self):
        from bugpilot import guides
        from bugpilot.__main__ import _run_sandbox_verify_loop

        for replies in ("\n", "y\n\n", "y\nn\n"):
            with (
                self.subTest(replies=replies),
                patch.object(guides, "verify_in_sandbox") as run,
            ):
                ui = UI(stdin=_TTYBuffer(replies), stdout=_TTYBuffer())
                self.assertEqual(
                    _run_sandbox_verify_loop("P", "npm test", ui), ("npm test", False)
                )
                run.assert_not_called()
                if replies.startswith("y"):
                    self.assertIn("下载依赖", ui.stdout.getvalue())

    def test_verify_does_not_display_or_run_commands_containing_credentials(self):
        from bugpilot import guides
        from bugpilot.__main__ import _run_sandbox_verify_loop

        self.run_cli(["init", "--no-input", "--allow-model-data"])
        secret = "test-only-value-299889"
        with (
            patch.object(guides, "verify_in_sandbox") as execute,
            patch.object(UI, "confirm") as confirm,
            patch.object(UI, "spinner") as spinner,
        ):
            for command in (
                f"CI=1 API_KEY={secret} npm test",
                f"run --token {secret}",
                f"curl -H 'Authorization: Bearer {secret}' https://example.invalid",
                f"curl https://name:{secret}@example.invalid",
            ):
                with self.subTest(command=command):
                    for flags in (["--json"], []):
                        code, out, err = self.run_cli(
                            ["guide", "verify", "--command", command, *flags],
                            tty_mode=True,
                            raw_tty=True,
                        )
                        self.assertEqual(code, 1, out + err)
                        self.assertNotIn(secret, out + err)
                        if flags:
                            self.assertIn("凭据", json.loads(out)["error"])
                    ui = UI(stdin=_TTYBuffer(), stdout=_TTYBuffer())
                    with self.assertRaisesRegex(ValueError, "凭据"):
                        _run_sandbox_verify_loop("P0001", command, ui)
                    self.assertNotIn(secret, ui.stdout.getvalue())
            confirm.assert_not_called()
            spinner.assert_not_called()
            execute.assert_not_called()
        checked = "CI=1 NODE_ENV=test python -m unittest"
        self.assertEqual(guides.validate_verify_command(checked), checked)

    def test_init_only_counts_successful_sandbox_runs_for_auto_merge(self):
        from bugpilot import guides
        from bugpilot.__main__ import _init_step_guides_and_verify

        code, _, err = self.run_cli(["init", "--no-input", "--allow-model-data"])
        self.assertEqual(code, 0, err)
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        with db.connect() as conn:
            row = conn.execute("SELECT * FROM projects WHERE id='P0001'").fetchone()
            info = db.project(conn, row)
        ui = UI(stdin=_TTYBuffer(), stdout=_TTYBuffer())
        failed = dict(ok=False, exit_code=1, duration_seconds=1, timed_out=False)
        passed = dict(ok=True, duration_seconds=1)
        for source in ("none", "repository", "managed"):
            for attempts, actions, expected in (
                ([failed], ["continue"], False),
                ([ValueError("无法验证")], [], False),
                ([failed], ["edit"], False),
                ([failed, passed], ["edit"], True),
            ):
                with (
                    self.subTest(source=source, actions=actions, expected=expected),
                    patch.object(
                        guides,
                        "project_guides_report",
                        return_value={"repositories": [{"effective_source": source}]},
                    ),
                    patch.object(
                        guides,
                        "detect_validation_commands",
                        return_value=[("first", "")],
                    ),
                    patch.object(guides, "verify_in_sandbox", side_effect=attempts),
                    patch.object(guides, "save_repo_guide") as save,
                    patch.object(UI, "confirm", return_value=True),
                    patch.object(
                        UI,
                        "select",
                        side_effect=(["first"] if source == "none" else []) + actions,
                    ),
                    patch.object(
                        UI, "text_input", return_value="retry" if expected else ""
                    ),
                ):
                    self.assertEqual(
                        _init_step_guides_and_verify(info, self.repo, {}, ui), expected
                    )
                    if source == "none":
                        self.assertIn(
                            "retry" if expected else "first",
                            save.call_args.kwargs["content"],
                        )
                        content = save.call_args.kwargs["content"]
                        self.assertEqual("标准自动化验证命令" in content, expected)
                        self.assertEqual("未验证通过" in content, not expected)
                    else:
                        save.assert_not_called()

    def test_init_legacy_toolchain_fallback_defaults_to_unlocked_and_static_skips_test_prompt(
        self,
    ):
        from bugpilot.__main__ import (
            _init_step_guides_and_verify,
            _prompt_fallback_toolchains,
        )

        # 1. `_prompt_fallback_toolchains` defaults to "__none__" (do not lock legacy repo silently)
        ui = UI(stdin=_TTYBuffer(), stdout=_TTYBuffer())
        with (
            patch(
                "bugpilot.__main__._installed_versions_for_ecosystem",
                return_value=["24.20.0", "20.19.0"],
            ),
            patch.object(UI, "select", return_value="__none__") as sel,
        ):
            picked = _prompt_fallback_toolchains(self.repo, {"node": "24.20.0"}, ui)
        self.assertEqual(picked, {})
        self.assertEqual(sel.call_args.kwargs["default"], 0)
        self.assertEqual(sel.call_args.args[1][0].value, "__none__")

        with (
            patch(
                "bugpilot.__main__._installed_versions_for_ecosystem",
                return_value=["24.20.0", "20.19.0"],
            ),
            patch.object(UI, "select", return_value="20.19.0"),
        ):
            picked = _prompt_fallback_toolchains(self.repo, {"node": "24.20.0"}, ui)
        self.assertEqual(picked, {"node": "20.19.0"})

        # 2. Pure static HTML project skips forced test command input
        static_repo = self.root / "static-site"
        subprocess.run(["git", "init", "-q", static_repo], env=self.env, check=True)
        (static_repo / "index.html").write_text("<!doctype html><h1>Static</h1>\n")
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
                ["git", "-C", str(static_repo), *args], env=self.env, check=True
            )
        code, _, err = self.run_cli(
            ["init", str(static_repo), "--no-input", "--allow-model-data"],
            cwd=static_repo,
        )
        self.assertEqual(code, 0, err)
        with (
            patch.dict(os.environ, self.env, clear=True),
            patch.object(
                UI,
                "text_input",
                side_effect=AssertionError("static-html must not force test command"),
            ),
            patch.object(UI, "confirm", return_value=False),
        ):
            with db.connect() as conn:
                row = conn.execute("SELECT * FROM projects WHERE id='P0001'").fetchone()
                info = db.project(conn, row)
            _init_step_guides_and_verify(
                info, static_repo, {"stacks": [{"stack": "static-html"}]}, ui
            )

    def test_clean_cli_json_stays_pure_on_tty_and_interrupt_reports_partial_result(
        self,
    ):
        from bugpilot import repair

        code, _, err = self.run_cli(["init", "--no-input", "--allow-model-data"])
        self.assertEqual(code, 0, err)
        wt_root = Path(self.env["BUGPILOT_WORKTREES"])
        wt_root.mkdir(mode=0o700, exist_ok=True)
        for idx in (1, 2):
            d = wt_root / f"bug-P0001-{idx}"
            d.mkdir(mode=0o700)
            (d / "f.bin").write_bytes(b"z" * 4096)
        with patch.dict(os.environ, self.env, clear=True):
            with db.connect(write=True) as conn:
                uid = conn.execute(
                    "INSERT INTO users(name,code_hash,admin) VALUES('Admin','h',1)"
                ).lastrowid
                for idx in (1, 2):
                    conn.execute(
                        "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,priority,"
                        "module,device,version,steps,expected,status,created_at,updated_at) "
                        "VALUES('P0001',?,?,'Admin','desc',2,'','','','','','closed','2026-01-01','2026-01-01')",
                        (idx, uid),
                    )
                    conn.execute(
                        "INSERT INTO runs(id,project_id,number,stage,result,started_at,finished_at,heartbeat,branch) "
                        "VALUES(?,'P0001',?,'finished','modified','2026-01-01','2026-01-01',0,?)",
                        (idx, idx, f"bugpilot/bug-P0001-{idx}"),
                    )

        # 1. --dry-run --json on TTY keeps stdout pure JSON and stderr completely clean.
        code, out, err = self.run_cli(
            ["clean", "--dry-run", "--json"], tty_mode=True, raw_tty=True
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        dry_payload = json.loads(out)
        self.assertEqual(
            [c["task"] for c in dry_payload["candidates"]],
            ["bug-P0001-1", "bug-P0001-2"],
        )

        # 2. Interrupt during apply exits 130 and prints partial completion summary.
        import shutil as shutil_mod

        real_rmtree = shutil_mod.rmtree

        def _interrupt_second(path, *a, **kw):
            if Path(path).name == "bug-P0001-2":
                raise KeyboardInterrupt
            return real_rmtree(path, *a, **kw)

        with patch.object(repair.shutil, "rmtree", side_effect=_interrupt_second):
            code, out, err = self.run_cli(
                ["clean", "--yes"], tty_mode=True, raw_tty=True
            )
        self.assertEqual(code, 130, out + err)
        plain_out = strip_ansi(out)
        self.assertIn("已中断历史工作树清理", plain_out)
        self.assertIn("1/2", plain_out)
        self.assertIn("剩余 1 个未处理", plain_out)


if __name__ == "__main__":
    unittest.main()
