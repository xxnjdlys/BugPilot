"""Lightweight, zero-dependency terminal UI toolkit for BugPilot CLI.

Visual language:
- Inspired by modern CLI tools (npx / @clack/prompts / Vite): minimal rail guides
  (`┌`, `│`, `◇`, `◆`, `└`), subtle status glyphs (`✓`, `✗`, `▲`, `■`), and clean
  folded prompts.
- Color tokens echo BugPilot's DESIGN.md square status lamps (yellow=action needed,
  cyan=active/running, magenta/red=manual/error, green=ready/ok, dim=paused/closed).
- Strictly TTY-aware: degrades cleanly to plain text with zero ANSI escapes in pipes,
  under NO_COLOR / TERM=dumb / --plain, and safely falls back to line input when stdin
  is a fake TTY (e.g. StringIO in tests) without termios support.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
import io
import os
from pathlib import Path
import re
import select
import shutil
import sys
import threading
import time
import unicodedata

try:
    import termios
    import tty
except ImportError:  # pragma: no cover - non-POSIX fallback
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

BUG_STATUS_META: dict[str, tuple[str, str]] = {
    "pending": ("待处理", "dim"),
    "fixing": ("修复中", "cyan"),
    "modified": ("已修改", "yellow"),
    "retest": ("待复测", "yellow"),
    "more": ("待补充", "yellow"),
    "manual": ("待人工确认", "magenta"),
    "closed": ("已关闭", "dim"),
}

RUN_RESULT_META: dict[str, tuple[str, str]] = {
    "running": ("运行中", "cyan"),
    "queued": ("排队中", "yellow"),
    "starting": ("启动中", "cyan"),
    "building": ("构建中", "cyan"),
    "uploading": ("上传中", "cyan"),
    "finished": ("已完成", "green"),
    "modified": ("已修改", "green"),
    "ready": ("就绪", "green"),
    "released": ("已发布", "green"),
    "merged": ("已合入", "green"),
    "retest": ("待复测", "yellow"),
    "more": ("待补充", "yellow"),
    "waiting": ("等待中", "yellow"),
    "manual": ("转人工", "magenta"),
    "interrupted": ("已中断", "yellow"),
    "failed": ("失败", "red"),
    "error": ("异常", "red"),
    "stopped": ("已停止", "dim"),
}

RUN_STAGE_LABELS: dict[str, str] = {
    "prepare": "准备",
    "agent": "修复",
    "validate": "校验",
    "commit": "提交",
    "preview": "Web 预览",
    "wechat": "微信预览",
    "build": "构建预览",
    "static": "静态预览",
    "release": "发布复测",
    "merge": "合入基线",
}


@dataclass(frozen=True)
class Option:
    """One selectable item in an interactive list."""

    value: str
    label: str
    hint: str = ""
    disabled: bool = False


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def char_width(ch: str) -> int:
    if not ch or ord(ch) < 32 or ord(ch) == 127:
        return 0
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def display_width(text: str) -> int:
    return sum(char_width(ch) for ch in strip_ansi(text))


def pad(text: str, width: int) -> str:
    gap = width - display_width(text)
    return text + (" " * gap if gap > 0 else "")


def truncate(text: str, max_width: int) -> str:
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text
    if max_width == 1:
        return "…"
    budget = max_width - 1
    out: list[str] = []
    used = 0
    i = 0
    n = len(text)
    had_ansi = False
    while i < n:
        if text[i] == "\x1b":
            match = _ANSI_RE.match(text, i)
            if match:
                out.append(match.group())
                i = match.end()
                had_ansi = True
                continue
        w = char_width(text[i])
        if used + w > budget:
            break
        out.append(text[i])
        used += w
        i += 1
    out.append("…")
    if had_ansi:
        out.append("\033[0m")
    return "".join(out)


def shorten_path(raw: str | Path) -> str:
    text = str(raw)
    try:
        home = str(Path.home())
    except RuntimeError:
        return text
    if text == home:
        return "~"
    if text.startswith(home + os.sep):
        return "~" + text[len(home) :]
    return text


def _stream_isatty(stream) -> bool:
    try:
        return bool(stream and stream.isatty())
    except (OSError, ValueError, AttributeError):
        return False


def _has_tty_fd(stream) -> bool:
    try:
        return os.isatty(stream.fileno())
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _has_raw_tty(stream) -> bool:
    if termios is None or tty is None or not _stream_isatty(stream):
        return False
    try:
        fd = stream.fileno()
        termios.tcgetattr(fd)
        return True
    except (
        OSError,
        ValueError,
        AttributeError,
        io.UnsupportedOperation,
        termios.error,
    ):
        return False


def _is_host_stdin(stream, explicit_stdin) -> bool:
    if explicit_stdin is None:
        return True
    orig = getattr(sys, "__stdin__", None)
    if orig is None or stream is orig:
        return stream is orig
    try:
        return stream.fileno() == orig.fileno()
    except (OSError, ValueError, AttributeError, io.UnsupportedOperation):
        return False


def _read_key(fd: int) -> str:
    """Read one logical key press from a cbreak-mode TTY file descriptor."""
    ch = os.read(fd, 1)
    if not ch:
        return "eof"
    if ch == b"\x03":
        return "ctrl_c"
    if ch == b"\x04":
        return "eof"
    if ch in (b"\r", b"\n"):
        return "enter"
    if ch == b"\t":
        return "tab"
    if ch in (b"\x7f", b"\x08"):
        return "backspace"
    if ch == b"\x1b":
        # Distinguish bare Esc from CSI arrow sequences (\x1b[A .. \x1b[D).
        ready, _, _ = select.select([fd], [], [], 0.04)
        if not ready:
            return "esc"
        seq = os.read(fd, 1)
        if seq in (b"[", b"O"):
            ready2, _, _ = select.select([fd], [], [], 0.04)
            if ready2:
                code = os.read(fd, 1)
                mapping = {
                    b"A": "up",
                    b"B": "down",
                    b"C": "right",
                    b"D": "left",
                }
                return mapping.get(code, "esc")
        return "esc"
    try:
        return ch.decode("utf-8", "ignore")
    except UnicodeDecodeError:
        return ""


def copy_to_clipboard(text: str) -> bool:
    """Copy text to the host system clipboard."""
    from . import host

    return host.copy_to_clipboard(text)


class UI:
    """Terminal presenter and interactive prompt helper."""

    def __init__(
        self,
        *,
        plain: bool = False,
        no_input: bool = False,
        stdin=None,
        stdout=None,
        stderr=None,
    ) -> None:
        self.stdin = sys.stdin if stdin is None else stdin
        self.stdout = sys.stdout if stdout is None else stdout
        self.stderr = sys.stderr if stderr is None else stderr

        out_tty = _stream_isatty(self.stdout)
        err_tty = _stream_isatty(self.stderr)
        in_tty = _stream_isatty(self.stdin)
        no_color = bool(os.environ.get("NO_COLOR"))
        force_color = os.environ.get("FORCE_COLOR", "").strip() not in ("", "0")
        dumb_term = os.environ.get("TERM", "").lower() == "dumb"
        no_prompt_env = os.environ.get("BUGPILOT_NO_PROMPT", "").strip() not in (
            "",
            "0",
        )

        self.plain = plain or (not out_tty and not force_color)
        self.color = (
            not plain and not no_color and not dumb_term and (out_tty or force_color)
        )
        self.err_tty = err_tty
        self.err_color = (
            not plain and not no_color and not dumb_term and (err_tty or force_color)
        )
        self.styled = not self.plain
        # A captured stream can report isatty() without showing prompts to the
        # person at the terminal. Never read their input, even in line mode.
        host_tty = _is_host_stdin(self.stdin, stdin) and _has_tty_fd(self.stdin)
        self.can_confirm = (
            not no_input
            and not no_prompt_env
            and in_tty
            and out_tty
            and (not host_tty or _has_tty_fd(self.stdout))
        )
        self.interactive = not plain and self.can_confirm
        self.raw_tty = (
            self.interactive
            and _has_raw_tty(self.stdin)
            and (not host_tty or _has_raw_tty(self.stdout))
        )
        self.can_animate = (
            not plain and not dumb_term and err_tty and _has_raw_tty(self.stderr)
        )

    @property
    def width(self) -> int:
        try:
            cols = shutil.get_terminal_size(fallback=(96, 28)).columns
        except OSError:
            cols = 96
        return max(50, cols)

    # ---- ANSI styling helpers ------------------------------------------------

    def style(self, text: str, *codes: str) -> str:
        if not self.color or not codes or not text:
            return text
        return f"\033[{';'.join(codes)}m{text}\033[0m"

    def _err_style(self, text: str, *codes: str) -> str:
        if not self.err_color or not codes or not text:
            return text
        return f"\033[{';'.join(codes)}m{text}\033[0m"

    def bold(self, text: str) -> str:
        return self.style(text, "1")

    def dim(self, text: str) -> str:
        return self.style(text, "2")

    def green(self, text: str) -> str:
        return self.style(text, "32")

    def yellow(self, text: str) -> str:
        return self.style(text, "33")

    def cyan(self, text: str) -> str:
        return self.style(text, "36")

    def red(self, text: str) -> str:
        return self.style(text, "31")

    def magenta(self, text: str) -> str:
        return self.style(text, "35")

    def brand_tag(self, text: str) -> str:
        # Echoes DESIGN.md Lamp Yellow block with black ink.
        return self.style(f" {text} ", "43", "30", "1")

    def tone_text(self, text: str, tone: str, *, bold: bool = False) -> str:
        mapping = {
            "green": ("32",),
            "yellow": ("33",),
            "cyan": ("36",),
            "red": ("31",),
            "magenta": ("35",),
            "dim": ("2",),
            "plain": (),
        }
        codes = list(mapping.get(tone, ()))
        if bold:
            codes.insert(0, "1")
        return self.style(text, *codes)

    def lamp(self, label: str, tone: str) -> str:
        """Square status lamp matching BugPilot DESIGN.md."""
        square = self.tone_text("■", tone)
        text = self.tone_text(label, tone, bold=tone in ("red", "magenta"))
        return f"{square} {text}"

    def tag(self, label: str, tone: str = "dim") -> str:
        return self.tone_text(f"[{label}]", tone)

    def glyph(self, status: str) -> str:
        if status == "ok":
            return self.green("✓")
        if status == "warn":
            return self.yellow("▲")
        if status == "err":
            return self.red("✗")
        if status == "info":
            return self.cyan("▶")
        return self.dim("·")

    def format_counts(self, counts: dict[str, int]) -> str:
        parts: list[str] = []
        order = ("pending", "fixing", "modified", "retest", "more", "manual", "closed")
        keys = [k for k in order if k in counts] + [k for k in counts if k not in order]
        for key in keys:
            val = counts[key]
            label, tone = BUG_STATUS_META.get(key, (key, "dim"))
            num = self.tone_text(str(val), tone, bold=val > 0 and tone != "dim")
            if self.styled:
                parts.append(f"{self.tone_text('■', tone)} {label} {num}")
            else:
                parts.append(f"{key} {val}")
        return (" " + self.dim("·") + " ").join(parts)

    # ---- Rail output primitives ----------------------------------------------

    def write(self, text: str = "", *, err: bool = False, flush: bool = False) -> None:
        stream = self.stderr if err else self.stdout
        print(text, file=stream, flush=flush)

    def banner(self, title: str, subtitle: str = "") -> None:
        if not self.styled:
            line = f"{title} · {subtitle}" if subtitle else title
            self.write(line)
            return
        rail = self.dim("┌")
        head = f"{rail}  {self.brand_tag(title)}"
        if subtitle:
            head += f"  {self.dim(subtitle)}"
        self.write(head)

    def bar(self, text: str = "") -> None:
        if not self.styled:
            if text:
                self.write(text)
            return
        prefix = self.dim("│")
        self.write(f"{prefix}  {text}" if text else prefix)

    def section(self, title: str, hint: str = "") -> None:
        if not self.styled:
            self.write(f"{title} ({hint})" if hint else title)
            return
        self.write(self.dim("│"))
        line = f"{self.cyan('◇')}  {self.bold(title)}"
        if hint:
            line += f"  {self.dim(hint)}"
        self.write(line)

    def kv(
        self,
        label: str,
        value: str,
        *,
        status: str | None = None,
        label_width: int = 12,
    ) -> None:
        if not self.styled:
            self.write(f"{label}：{value}")
            return
        lead = f"{self.glyph(status)} " if status else ""
        key_text = self.dim(pad(label, label_width))
        self.bar(f"{lead}{key_text}  {value}")

    def step(self, index: int, total: int, title: str) -> None:
        if not self.styled:
            self.write(f"{index}/{total}  {title}")
            return
        self.write(self.dim("│"))
        badge = self.cyan(f"{index}/{total}")
        self.write(f"{self.cyan('◇')}  {badge}  {self.bold(title)}")

    def ok(self, text: str) -> None:
        if not self.styled:
            self.write(text)
            return
        self.bar(f"{self.green('✓')} {text}")

    def warn(self, text: str) -> None:
        if not self.styled:
            self.write(text)
            return
        self.bar(f"{self.yellow('▲')} {self.yellow(text)}")

    def note(self, text: str) -> None:
        if not self.styled:
            self.write(text)
            return
        self.bar(self.dim(text))

    def end(self, text: str = "", *, tone: str = "dim") -> None:
        if not self.styled:
            if text:
                self.write(text)
            return
        tail = self.dim("└")
        if text:
            self.write(f"{tail}  {self.tone_text(text, tone)}")
        else:
            self.write(tail)

    def error(self, message: str, *, hint: str = "") -> None:
        if not self.styled:
            self.write(f"BugPilot：{message}", err=True)
            if hint:
                self.write(hint, err=True)
            return
        self.write(
            f"{self.red('✗')}  {self.bold(self.red('错误'))}  {message}", err=True
        )
        if hint:
            self.write(f"   {self.dim(hint)}", err=True)

    # ---- Progress & Spinner (stderr TTY only) --------------------------------

    @contextmanager
    def _suppress_echo(self):
        """Temporarily disable TTY input echo during progress rendering while keeping
        ISIG (Ctrl+C) active, and discard buffered impatient keystrokes on exit."""
        if termios is None or not (self.can_confirm and _has_raw_tty(self.stdin)):
            yield
            return
        try:
            fd = self.stdin.fileno()
            old_attrs = termios.tcgetattr(fd)
        except (
            OSError,
            ValueError,
            AttributeError,
            io.UnsupportedOperation,
            termios.error,
        ):
            yield
            return
        new_attrs = list(old_attrs)
        new_attrs[3] = new_attrs[3] & ~termios.ECHO & ~getattr(termios, "ECHONL", 0)
        try:
            termios.tcsetattr(fd, termios.TCSANOW, new_attrs)
        except (OSError, termios.error):
            yield
            return
        try:
            yield
        finally:
            try:
                termios.tcflush(fd, termios.TCIFLUSH)
            except (OSError, termios.error):
                pass
            try:
                termios.tcsetattr(fd, termios.TCSANOW, old_attrs)
            except (OSError, termios.error):
                pass

    def _format_progress_line(
        self,
        frame_char: str,
        text: str,
        current: int | None,
        total: int | None,
    ) -> str:
        rail = self._err_style("│", "2")
        frame = self._err_style(frame_char, "36")
        if total is not None and total > 0:
            cur = max(0, min(current or 0, total))
            bar_w = 12
            filled = int(round(bar_w * cur / total))
            bar = self._err_style("█" * filled, "36") + self._err_style(
                "░" * (bar_w - filled), "2"
            )
            counter = self._err_style(f"{cur}/{total}", "1")
            body = f"{rail}  {frame} [{bar}] {counter}"
            if text:
                body += f"  {text}"
        else:
            body = f"{rail}  {frame} {text}" if text else f"{rail}  {frame}"
        return truncate(body, self.width - 1)

    @contextmanager
    def progress(
        self,
        text: str = "",
        *,
        min_interval: float = 0.08,
        enabled: bool = True,
    ):
        """Render transient indeterminate/determinate progress on stderr TTY.

        Automatically degrades to a no-op when stderr is not a real TTY, when
        --plain / TERM=dumb is active, or when enabled=False (e.g. --json).
        Redraws are throttled to at most once per min_interval seconds unless a
        forced phase transition arrives.
        """
        lock = threading.Lock()
        state: dict[str, object] = {
            "text": text,
            "current": None,
            "total": None,
            "force": False,
        }
        wake = threading.Event()
        active = enabled and self.can_animate

        class _ProgressHandle:
            def update(
                self,
                new_text: str,
                *,
                current: int | None = None,
                total: int | None = None,
                force: bool = False,
            ) -> None:
                if not active:
                    return
                with lock:
                    state["text"] = new_text
                    state["current"] = current
                    state["total"] = total
                    if force:
                        state["force"] = True
                if force:
                    wake.set()

        handle = _ProgressHandle()
        if not active:
            yield handle
            return

        stop = threading.Event()
        stream = self.stderr
        interval = max(0.05, float(min_interval))

        def _render_loop() -> None:
            idx = 0
            last_draw = 0.0
            try:
                stream.write("\033[?25l")
                stream.flush()
                while not stop.is_set():
                    with lock:
                        cur_text = str(state["text"])
                        cur_val = state["current"]
                        cur_tot = state["total"]
                        forced = bool(state["force"])
                        state["force"] = False
                    now = time.monotonic()
                    if last_draw == 0.0 or forced or (now - last_draw) >= interval:
                        line = self._format_progress_line(
                            _FRAMES[idx % len(_FRAMES)],
                            cur_text,
                            cur_val if isinstance(cur_val, int) else None,
                            cur_tot if isinstance(cur_tot, int) else None,
                        )
                        stream.write(f"\r\033[2K{line}")
                        stream.flush()
                        last_draw = now
                        idx += 1
                    wake.clear()
                    remaining = max(0.01, interval - (time.monotonic() - last_draw))
                    if wake.wait(remaining):
                        continue
            finally:
                stream.write("\r\033[2K\033[?25h")
                stream.flush()

        with self._suppress_echo():
            worker = threading.Thread(target=_render_loop, daemon=True)
            worker.start()
            try:
                yield handle
            finally:
                stop.set()
                wake.set()
                worker.join(timeout=1.0)

    @contextmanager
    def spinner(self, text: str):
        with self.progress(text):
            yield

    # ---- Interactive prompts -------------------------------------------------

    def _first_enabled(self, options: list[Option], preferred: int = 0) -> int:
        if 0 <= preferred < len(options) and not options[preferred].disabled:
            return preferred
        for idx, opt in enumerate(options):
            if not opt.disabled:
                return idx
        return 0

    def _move(self, options: list[Option], current: int, delta: int) -> int:
        total = len(options)
        if total <= 1:
            return current
        pos = current
        for _ in range(total):
            pos = (pos + delta) % total
            if not options[pos].disabled:
                return pos
        return current

    def _render_select_block(
        self,
        title: str,
        options: list[Option],
        index: int,
        *,
        hint: str,
        max_visible: int,
    ) -> list[str]:
        cols = self.width - 1
        lines: list[str] = []
        header = f"{self.yellow('◆')}  {self.bold(title)}"
        if hint:
            header += f"  {self.dim(hint)}"
        lines.append(truncate(header, cols))

        total = len(options)
        if total <= max_visible:
            start, end = 0, total
        else:
            half = max_visible // 2
            start = max(0, min(index - half, total - max_visible))
            end = start + max_visible

        rail = self.dim("│")
        if start > 0:
            lines.append(truncate(f"{rail}  {self.dim(f'↑ 还有 {start} 项')}", cols))

        visible_opts = options[start:end]
        label_w = min(
            max((display_width(o.label) for o in visible_opts), default=12),
            max(16, cols // 2),
        )
        for idx in range(start, end):
            opt = options[idx]
            is_active = idx == index
            num = self.dim(f"{idx + 1}.") if total <= 9 else ""
            prefix_num = f"{num} " if num else ""
            if opt.disabled:
                bullet = self.dim("×")
                label = self.dim(pad(opt.label, label_w))
                desc = self.dim(opt.hint) if opt.hint else ""
            elif is_active:
                bullet = self.yellow("●")
                label = self.bold(self.cyan(pad(opt.label, label_w)))
                desc = self.dim(opt.hint) if opt.hint else ""
            else:
                bullet = self.dim("○")
                label = pad(opt.label, label_w)
                desc = self.dim(opt.hint) if opt.hint else ""
            body = f"{rail}  {bullet} {prefix_num}{label}"
            if desc:
                body += f"  {desc}"
            lines.append(truncate(body, cols))

        if end < total:
            lines.append(
                truncate(f"{rail}  {self.dim(f'↓ 还有 {total - end} 项')}", cols)
            )
        lines.append(self.dim("└"))
        return lines

    def _erase_lines(self, count: int) -> None:
        if count <= 0:
            return
        stream = self.stdout
        if count > 1:
            stream.write(f"\033[{count - 1}A")
        stream.write("\r\033[J")
        stream.flush()

    def select(
        self,
        title: str,
        options: list[Option],
        *,
        default: int = 0,
        allow_cancel: bool = True,
        hint: str = "",
        fold: bool = True,
    ) -> str | None:
        """Render a single-choice selector; returns chosen option.value or None."""
        if not options:
            return None
        if not self.interactive:
            return None
        index = self._first_enabled(options, default)

        if not self.raw_tty:
            # Safe line-input fallback for non-termios TTYs (e.g. unit test StringIO).
            self.write(title)
            for idx, opt in enumerate(options, 1):
                mark = "*" if idx - 1 == index else " "
                suffix = f"  ({opt.hint})" if opt.hint else ""
                self.write(f"  {mark} {idx}. {opt.label}{suffix}")
            prompt_hint = f"1-{len(options)}，回车默认 {index + 1}" + (
                "，q 退出" if allow_cancel else ""
            )
            while True:
                raw = self._read_line(f"请选择 [{prompt_hint}]：").strip().lower()
                if not raw:
                    return options[index].value
                if allow_cancel and raw in ("q", "quit", "exit"):
                    return None
                if raw.isdigit():
                    picked = int(raw) - 1
                    if 0 <= picked < len(options) and not options[picked].disabled:
                        return options[picked].value
                self.write("请输入有效序号。")

        nav_hint = hint or (
            "↑↓ 选择 · Enter 确认 · Esc 退出"
            if allow_cancel
            else "↑↓ 选择 · Enter 确认"
        )
        max_visible = max(
            5, min(12, shutil.get_terminal_size(fallback=(96, 28)).lines - 6)
        )
        fd = self.stdin.fileno()
        old_attrs = termios.tcgetattr(fd)
        drawn = 0
        chosen: Option | None = None
        cancelled = False
        try:
            self.stdout.write("\033[?25l")
            self.stdout.flush()
            tty.setcbreak(fd)
            while True:
                if drawn:
                    self._erase_lines(drawn)
                lines = self._render_select_block(
                    title, options, index, hint=nav_hint, max_visible=max_visible
                )
                self.stdout.write("\n".join(lines))
                self.stdout.flush()
                drawn = len(lines)

                key = _read_key(fd)
                if key in ("up", "k"):
                    index = self._move(options, index, -1)
                elif key in ("down", "j"):
                    index = self._move(options, index, 1)
                elif key == "enter":
                    chosen = options[index]
                    break
                elif key == "ctrl_c":
                    raise KeyboardInterrupt
                elif key == "eof":
                    raise EOFError
                elif allow_cancel and key in ("esc", "q", "Q"):
                    cancelled = True
                    break
                elif len(key) == 1 and "1" <= key <= "9" and len(options) <= 9:
                    target = int(key) - 1
                    if target < len(options) and not options[target].disabled:
                        chosen = options[target]
                        break
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
            if drawn:
                self._erase_lines(drawn)
            self.stdout.write("\033[?25h")
            self.stdout.flush()

        if cancelled or chosen is None:
            if fold:
                self.write(
                    f"{self.dim('◇')}  {self.dim(title)}  {self.dim('· 已跳过')}"
                )
            return None
        if fold:
            self.write(
                f"{self.green('◇')}  {self.bold(title)}  {self.dim('›')}  {self.cyan(chosen.label)}"
            )
        return chosen.value

    def _render_multiselect_block(
        self,
        title: str,
        options: list[Option],
        index: int,
        selected: set[str],
        *,
        hint: str,
        max_visible: int,
    ) -> list[str]:
        cols = self.width - 1
        lines: list[str] = []
        header = f"{self.yellow('◆')}  {self.bold(title)}"
        if hint:
            header += f"  {self.dim(hint)}"
        lines.append(truncate(header, cols))

        total = len(options)
        if total <= max_visible:
            start, end = 0, total
        else:
            half = max_visible // 2
            start = max(0, min(index - half, total - max_visible))
            end = start + max_visible

        rail = self.dim("│")
        if start > 0:
            lines.append(truncate(f"{rail}  {self.dim(f'↑ 还有 {start} 项')}", cols))

        visible_opts = options[start:end]
        label_w = min(
            max((display_width(o.label) for o in visible_opts), default=12),
            max(16, cols // 2),
        )
        for idx in range(start, end):
            opt = options[idx]
            is_active = idx == index
            is_checked = opt.value in selected
            cursor = self.yellow("›") if is_active else " "
            box = self.green("[✓]") if is_checked else self.dim("[ ]")
            if opt.disabled:
                label = self.dim(pad(opt.label, label_w))
                desc = self.dim(opt.hint) if opt.hint else ""
            elif is_active:
                label = self.bold(self.cyan(pad(opt.label, label_w)))
                desc = self.dim(opt.hint) if opt.hint else ""
            else:
                label = pad(opt.label, label_w)
                desc = self.dim(opt.hint) if opt.hint else ""
            body = f"{rail}  {cursor} {box} {label}"
            if desc:
                body += f"  {desc}"
            lines.append(truncate(body, cols))

        if end < total:
            lines.append(
                truncate(f"{rail}  {self.dim(f'↓ 还有 {total - end} 项')}", cols)
            )
        lines.append(self.dim("└"))
        return lines

    def multiselect(
        self,
        title: str,
        options: list[Option],
        *,
        defaults: Iterable[str] = (),
        allow_cancel: bool = True,
        hint: str = "",
        fold: bool = True,
    ) -> list[str] | None:
        """Render a multi-choice selector; returns selected option values in order or None."""
        if not options:
            return []
        if not self.interactive:
            return None
        enabled_values = {opt.value for opt in options if not opt.disabled}
        selected = {val for val in defaults if val in enabled_values}
        index = self._first_enabled(options, 0)

        if not self.raw_tty:
            self.write(title)
            for idx, opt in enumerate(options, 1):
                mark = "✓" if opt.value in selected else " "
                suffix = f"  ({opt.hint})" if opt.hint else ""
                self.write(f"  [{mark}] {idx}. {opt.label}{suffix}")
            prompt_hint = "逗号分隔序号，回车保持默认，0 清空" + (
                "，q 退出" if allow_cancel else ""
            )
            while True:
                raw = self._read_line(f"请选择 [{prompt_hint}]：").strip().lower()
                if not raw:
                    return [opt.value for opt in options if opt.value in selected]
                if allow_cancel and raw in ("q", "quit", "exit"):
                    return None
                if raw in ("0", "none", "-"):
                    return []
                tokens = [
                    part.strip()
                    for part in raw.replace("，", ",").split(",")
                    if part.strip()
                ]
                if tokens and all(
                    tok.isdigit() and 1 <= int(tok) <= len(options) for tok in tokens
                ):
                    picked = {
                        options[int(tok) - 1].value
                        for tok in tokens
                        if not options[int(tok) - 1].disabled
                    }
                    return [opt.value for opt in options if opt.value in picked]
                self.write("请输入有效序号（如 1,3），或输入 0 清空。")

        nav_hint = hint or (
            "↑↓ 移动 · 空格 勾选 · a 全选 · Enter 确认 · Esc 取消"
            if allow_cancel
            else "↑↓ 移动 · 空格 勾选 · a 全选 · Enter 确认"
        )
        max_visible = max(
            5, min(12, shutil.get_terminal_size(fallback=(96, 28)).lines - 6)
        )
        fd = self.stdin.fileno()
        old_attrs = termios.tcgetattr(fd)
        drawn = 0
        cancelled = False
        try:
            self.stdout.write("\033[?25l")
            self.stdout.flush()
            tty.setcbreak(fd)
            while True:
                if drawn:
                    self._erase_lines(drawn)
                lines = self._render_multiselect_block(
                    title,
                    options,
                    index,
                    selected,
                    hint=nav_hint,
                    max_visible=max_visible,
                )
                self.stdout.write("\n".join(lines))
                self.stdout.flush()
                drawn = len(lines)

                key = _read_key(fd)
                if key in ("up", "k"):
                    index = self._move(options, index, -1)
                elif key in ("down", "j"):
                    index = self._move(options, index, 1)
                elif key == " ":
                    cur = options[index]
                    if not cur.disabled:
                        if cur.value in selected:
                            selected.remove(cur.value)
                        else:
                            selected.add(cur.value)
                elif key in ("a", "A"):
                    if selected == enabled_values:
                        selected.clear()
                    else:
                        selected = set(enabled_values)
                elif key == "enter":
                    break
                elif key == "ctrl_c":
                    raise KeyboardInterrupt
                elif key == "eof":
                    raise EOFError
                elif allow_cancel and key in ("esc", "q", "Q"):
                    cancelled = True
                    break
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
            if drawn:
                self._erase_lines(drawn)
            self.stdout.write("\033[?25h")
            self.stdout.flush()

        if cancelled:
            if fold:
                self.write(
                    f"{self.dim('◇')}  {self.dim(title)}  {self.dim('· 已取消')}"
                )
            return None
        chosen = [opt for opt in options if opt.value in selected]
        if fold:
            summary = "、".join(opt.label for opt in chosen) if chosen else "无"
            self.write(
                f"{self.green('◇')}  {self.bold(title)}  {self.dim('›')}  {self.cyan(summary)}"
            )
        return [opt.value for opt in chosen]

    def confirm(self, question: str, *, default: bool = False) -> bool:
        """Confirm a yes/no prompt with modern inline toggle on real TTYs."""
        if not self.can_confirm:
            return False
        if not self.raw_tty:
            # Keep exact legacy prompt behavior for fake TTY tests and non-termios stdin.
            choices = "Y/n" if default else "y/N"
            while True:
                reply = self._read_line(f"{question} [{choices}] ").strip().lower()
                if not reply:
                    return default
                if reply in ("y", "yes", "n", "no"):
                    return reply.startswith("y")
                self.write("请输入 y 或 n，直接回车使用默认值。")

        value = default
        fd = self.stdin.fileno()
        old_attrs = termios.tcgetattr(fd)
        # 提示独占一行并由终端自动换行，窄屏上不能截掉动作、接收方或默认选择。
        self.write(f"{self.yellow('◆')}  {self.bold(question)}")
        try:
            self.stdout.write("\033[?25l")
            self.stdout.flush()
            tty.setcbreak(fd)
            while True:
                yes_part = (
                    f"{self.yellow('●')} {self.bold(self.cyan('是'))}"
                    if value
                    else f"{self.dim('○ 是')}"
                )
                no_part = (
                    f"{self.yellow('●')} {self.bold(self.cyan('否'))}"
                    if not value
                    else f"{self.dim('○ 否')}"
                )
                line = (
                    f"   {yes_part}  {self.dim('/')}  {no_part}  "
                    f"{self.dim('←→ / y/n / Enter / Esc 取消')}"
                )
                self.stdout.write(f"\r\033[2K{line}")
                self.stdout.flush()
                key = _read_key(fd)
                if key in ("left", "right", "tab", "h", "l"):
                    value = not value
                elif key in ("y", "Y"):
                    value = True
                    break
                elif key in ("n", "N"):
                    value = False
                    break
                elif key == "enter":
                    break
                elif key in ("esc", "ctrl_c"):
                    raise KeyboardInterrupt
                elif key == "eof":
                    raise EOFError
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
            self.stdout.write("\r\033[2K\033[?25h")
            self.stdout.flush()

        answer = self.cyan("是") if value else self.dim("否")
        self.write(f"{self.green('◇')}  {answer}")
        return value

    def text_input(
        self,
        prompt: str,
        *,
        default: str = "",
        placeholder: str = "",
        allow_cancel: bool = False,
        validator: Callable[[str], bool] | None = None,
        error_msg: str = "输入格式不正确，请重试。",
    ) -> str | None:
        """Read a single line with rail prompt, optional default/placeholder and validation."""
        hints: list[str] = []
        if default:
            hints.append(f"默认 {default}")
        elif placeholder:
            hints.append(placeholder)
        if allow_cancel:
            hints.append("q 取消")
        hint_suffix = f" ({' · '.join(hints)})" if hints else ""
        label = prompt.rstrip("：: ")
        full_prompt = f"{label}{hint_suffix}："
        while True:
            if self.styled and self.raw_tty:
                raw = self._read_line(f"{self.yellow('◆')}  {self.bold(full_prompt)} ")
            else:
                raw = self._read_line(full_prompt if hint_suffix else prompt)
            value = raw.strip()
            if allow_cancel and value.lower() in ("q", "quit", "exit"):
                return None
            if not value and default:
                value = default
            if validator is None or validator(value):
                return value
            if self.styled:
                self.warn(error_msg)
            else:
                self.write(error_msg)

    def _read_line(self, prompt: str) -> str:
        if not self.can_confirm:
            raise ValueError("非交互模式下请通过参数提供所需信息")
        # Use built-in input() when bound to standard streams so mocks/redirections work.
        if self.stdin is sys.stdin and self.stdout is sys.stdout:
            line = input(prompt)
        else:
            self.stdout.write(prompt)
            self.stdout.flush()
            line = self.stdin.readline()
            if line == "":
                raise EOFError
        if "\x1b" in line or "\x03" in line:
            raise KeyboardInterrupt
        if "\x04" in line:
            raise EOFError
        return line.rstrip("\r\n")

    def copy_action(self, label: str, secret_text: str) -> None:
        if copy_to_clipboard(secret_text):
            self.ok(f"已复制{label}到剪贴板")
        elif sys.platform == "darwin":
            self.warn("无法调用 pbcopy，请手动选中复制。")
        else:
            self.warn("当前环境不支持自动复制到剪贴板，请手动选中复制。")

    def table_lines(
        self, rows: Iterable[tuple[str, str]], *, indent: int = 2
    ) -> list[str]:
        items = list(rows)
        if not items:
            return []
        col1 = max(display_width(left) for left, _ in items)
        prefix = " " * indent
        return [f"{prefix}{pad(left, col1)}  {right}" for left, right in items]
