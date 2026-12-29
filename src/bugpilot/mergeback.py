"""Merge an accepted repair commit into a registered local baseline branch."""

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from typing import Literal

from . import repair

_OID = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?\Z")
_FIX_REF = "refs/heads/bugpilot/"
_DRAFT_LIMIT = 1024 * 1024
_DIRTY_ENTRY = re.compile(
    rb"error: Entry '([^\r\n]+)' not uptodate\. Cannot merge\.\n?"
)


@dataclass(frozen=True)
class MergeResult:
    result: Literal["merged", "waiting", "manual"]
    tip: str = ""
    error: str = ""

    @property
    def merged(self) -> bool:
        return self.result == "merged"


def _oid(value: bytes) -> str:
    oid = value.decode("ascii").strip()
    if not _OID.fullmatch(oid):
        raise repair.RepairError("Git 返回了无效的提交编号", blocker=True)
    return oid.lower()


def _git_result(repo: repair.Repo, home, *args) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            repair._GIT,
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.protectHFS=true",
            "-c",
            "commit.gpgSign=false",
            "-c",
            "maintenance.auto=false",
            "-c",
            "gc.auto=0",
            "-c",
            "protocol.allow=never",
            "-C",
            str(repo.source),
            *args,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=repair._git_env(home),
        timeout=120,
        check=False,
    )


def _merge_tree(repo: repair.Repo, home, tip: str, fix: str) -> str:
    proc = _git_result(
        repo, home, "merge-tree", "--write-tree", "--name-only", tip, fix
    )
    lines = proc.stdout.decode("utf-8", "replace").splitlines()
    if proc.returncode == 1:
        files = ", ".join(dict.fromkeys(line for line in lines[1:] if line))[:800]
        raise repair.RepairError(f"合并冲突{('：' + files) if files else ''}")
    if proc.returncode or not lines:
        detail = proc.stderr.decode("utf-8", "replace").strip()[-800:]
        raise repair.RepairError(
            f"merge-tree 预检失败{('：' + detail) if detail else ''}"
        )
    tree = lines[0].strip()
    if not _OID.fullmatch(tree):
        raise repair.RepairError("merge-tree 返回了无效的对象编号")
    return tree.lower()


def _worktrees(repo: repair.Repo, home) -> list[dict[str, str]]:
    raw = repair._git(repo.source, home, "worktree", "list", "--porcelain", "-z")
    entries = []
    current = {}
    for item in raw.decode("utf-8", "strict").split("\0"):
        if not item:
            if current:
                entries.append(current)
                current = {}
            continue
        key, _, value = item.partition(" ")
        current[key] = value
    if current:
        entries.append(current)
    return entries


def _draft_bytes(root: Path, name: str) -> bytes:
    # Do not follow links in the drafted path, even if it changes after status.
    parts = Path(name).parts
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        directory = os.open(root, flags)
        stack.callback(os.close, directory)
        for part in parts[:-1]:
            directory = os.open(part, flags, dir_fd=directory)
            stack.callback(os.close, directory)
        fd = os.open(
            parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("非普通文本草稿")
            return stream.read(_DRAFT_LIMIT + 1)


def _drafts_can_wait(repo: repair.Repo, home, tip: str, target: str) -> bool:
    # A fast-forward can restore a locally deleted file without reporting a conflict.
    diff = (
        "diff",
        "--name-only",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "-z",
    )
    deleted = repair._git(repo.source, home, *diff, "--diff-filter=D", tip, "--")
    if deleted:
        incoming = repair._git(repo.source, home, *diff, tip, target, "--")
        if set(deleted.split(b"\0")[:-1]).intersection(incoming.split(b"\0")[:-1]):
            raise repair.RepairError("修复触及本地未提交的删除，请人工合并")
    proc = _git_result(repo, home, "read-tree", "--dry-run", "-u", "-m", tip, target)
    blocked = _DIRTY_ENTRY.fullmatch(proc.stderr)
    if not proc.returncode or not blocked:
        return False
    try:
        raw = repair._git(
            repo.source,
            home,
            "diff",
            "--raw",
            "--no-abbrev",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "-z",
            tip,
            target,
            "--",
        ).split(b"\0")[:-1]
        changes = dict(zip(raw[1::2], raw[::2], strict=True))
        names = [name.decode("utf-8") for name in changes]
        if blocked[1] not in changes or not all(
            repair._posix_path(name) for name in names
        ):
            return False
        status = repair._git(
            repo.source,
            home,
            "status",
            "--porcelain=v1",
            "-z",
            "--no-renames",
            "--untracked-files=all",
            "--ignored=matching",
            "--",
            *names,
        ).split(b"\0")[:-1]
        if not any(entry[3:] == blocked[1] for entry in status):
            return False
        with tempfile.TemporaryDirectory(dir=home) as directory:
            scratch = Path(directory)
            for entry in status:
                name = entry[3:]
                if entry[:3] != b" M " or name not in changes:
                    return False
                old, new, base, incoming, kind = (
                    changes[name].removeprefix(b":").split()
                )
                if old != new or old not in (b"100644", b"100755") or kind != b"M":
                    return False
                path = name.decode("utf-8")
                draft = _draft_bytes(repo.source, path)
                if len(draft) > _DRAFT_LIMIT or b"\0" in draft:
                    return False
                # Compare the same bytes Git would check in; fall back for EOL/encoding conversion.
                plain = repair._git(
                    repo.source, home, "hash-object", "--stdin", data=draft
                )
                filtered = repair._git(
                    repo.source,
                    home,
                    "hash-object",
                    "--stdin",
                    f"--path={path}",
                    data=draft,
                )
                if plain != filtered:
                    return False
                contents = [draft]
                for oid in (base.decode("ascii"), incoming.decode("ascii")):
                    size = repair._git(repo.source, home, "cat-file", "-s", oid)
                    if int(size) > _DRAFT_LIMIT:
                        return False
                    contents.append(
                        repair._git(repo.source, home, "cat-file", "blob", oid)
                    )
                for index, content in enumerate(contents):
                    if len(content) > _DRAFT_LIMIT or b"\0" in content:
                        return False
                    content.decode("utf-8")
                    (scratch / str(index)).write_bytes(content)
                repair._git(scratch, home, "merge-file", "-p", "0", "1", "2")
        return True
    except (OSError, ValueError, repair.RepairError):
        return False


def _baseline_checked_out(repo: repair.Repo, home, ref: str) -> bool:
    checked_out = [
        entry for entry in _worktrees(repo, home) if entry.get("branch") == ref
    ]
    if len(checked_out) > 1:
        raise repair.RepairError("基线分支同时被多个 worktree 检出")
    if not checked_out:
        return False
    location = checked_out[0].get("worktree", "")
    if location != str(repo.source):
        raise repair.RepairError(f"基线分支已在其他 worktree 检出：{location}")
    if any(
        os.path.lexists(repo.source / ".git" / state)
        for state in (
            "MERGE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "rebase-apply",
            "rebase-merge",
            "sequencer",
        )
    ):
        raise repair.RepairError("基线工作区有未完成的 Git 操作，请人工核查")
    return True


def _apply(
    repo: repair.Repo,
    home,
    ref: str,
    tip: str,
    result: str,
    recheck: Callable[[], None] | None = None,
) -> None:
    checked_out = _baseline_checked_out(repo, home, ref)
    if recheck is not None:
        recheck()
    if checked_out:
        try:
            repair._git(
                repo.source,
                home,
                "merge",
                "--ff-only",
                "--no-edit",
                "--no-overwrite-ignore",
                result,
            )
        except repair.RepairError:
            raise repair.RepairError(
                "基线工作区不能 fast-forward；请检查未提交改动后人工合并"
            ) from None
        return
    repair._git(
        repo.source,
        home,
        "update-ref",
        "--no-deref",
        "-m",
        "BugPilot merge",
        ref,
        result,
        tip,
    )


def merge(
    repo: repair.Repo,
    home,
    fix: str,
    ticket: str,
    *,
    recheck: Callable[[], None] | None = None,
) -> MergeResult:
    """Merge exactly one recorded fix; every refusal leaves the baseline unchanged."""
    try:
        if not _OID.fullmatch(fix):
            raise repair.RepairError("修复提交不是完整的 Git 对象编号")
        fix = fix.lower()
        branch_ref = repo.work_branch
        if branch_ref.startswith("refs/heads/"):
            if not branch_ref.startswith(_FIX_REF):
                raise repair.RepairError("修复分支不在受管的 bugpilot/ 前缀内")
        else:
            if not branch_ref.startswith("bugpilot/"):
                raise repair.RepairError("修复分支不在受管的 bugpilot/ 前缀内")
            branch_ref = f"refs/heads/{branch_ref}"
        repair._git(repo.source, home, "check-ref-format", branch_ref)
        repair._baseline(repo, home)
        tip = repo.base
        baseline_ref = f"refs/heads/{repo.branch}"
        if repo.branch.startswith("refs/heads/"):
            # A literal branch named "refs/heads/x" collides with the full
            # name of "x". Never silently substitute one for the other.
            literal = _git_result(
                repo, home, "show-ref", "--verify", "--quiet", "--", baseline_ref
            )
            if literal.returncode != 1:
                raise repair.RepairError("基线分支名与完整引用有歧义")
            baseline_ref = repo.branch
        if branch_ref == baseline_ref:
            raise repair.RepairError("修复分支与基线分支相同")
        # Git follows symbolic refs on reads and writes. A matching tip alone
        # cannot prove that the named branch is still the authorized branch.
        for ref in (baseline_ref, branch_ref):
            if _git_result(repo, home, "symbolic-ref", "-q", "--", ref).returncode != 1:
                raise repair.RepairError("基线或修复分支不是可核对的直接引用")
        actual = _oid(
            repair._git(
                repo.source,
                home,
                "rev-parse",
                "--verify",
                "--end-of-options",
                f"{branch_ref}^{{commit}}",
            )
        )
        if actual != fix:
            raise repair.RepairError("修复分支已变化，与验收提交不一致")
        parents = (
            repair._git(repo.source, home, "show", "-s", "--format=%P", fix)
            .decode("ascii")
            .split()
        )
        if len(parents) != 1 or not _OID.fullmatch(parents[0]):
            raise repair.RepairError("修复提交必须只有一个领取时基线父提交")
        base = parents[0].lower()
        if (
            tip == fix
            or repair._git(repo.source, home, "merge-base", fix, tip).decode().strip()
            == fix
        ):
            return MergeResult("merged", tip=tip)
        if (
            repair._git(repo.source, home, "merge-base", base, tip).decode().strip()
            != base
        ):
            raise repair.RepairError("当前基线不是领取时基线的后代，拒绝自动合并")
        result = fix
        tree = _merge_tree(repo, home, tip, fix) if tip != base else None
        if _baseline_checked_out(repo, home, baseline_ref) and _drafts_can_wait(
            repo, home, tip, tree or fix
        ):
            return MergeResult(
                "waiting", error=f"仓库 {repo.name}：未提交改动暂时挡住合入。"
            )
        if tree is not None:
            short_branch = branch_ref.removeprefix("refs/heads/")
            short_baseline = baseline_ref.removeprefix("refs/heads/")
            label = " ".join(ticket.split())[:100]
            message = f"Merge {short_branch} into {short_baseline}"
            if label:
                message += f" ({label})"
            result = _oid(
                repair._git(
                    repo.source,
                    home,
                    "commit-tree",
                    tree,
                    "-p",
                    tip,
                    "-p",
                    fix,
                    "-m",
                    message,
                )
            )
        _apply(repo, home, baseline_ref, tip, result, recheck)
        return MergeResult("merged", tip=result)
    except (OSError, subprocess.SubprocessError, repair.RepairError, ValueError) as exc:
        return MergeResult("manual", error=f"仓库 {repo.name}：{exc}")
