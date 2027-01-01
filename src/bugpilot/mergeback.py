"""Merge an accepted repair commit into a registered local baseline branch."""

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
import json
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
_RECENT_COMMITS = 2048
_DRAFT_LIMIT = 1024 * 1024
_DIRTY_ENTRY = re.compile(
    rb"error: Entry '([^\r\n]+)' not uptodate\. Cannot merge\.\n?"
)


@dataclass(frozen=True)
class MergeResult:
    result: Literal["merged", "waiting", "manual"]
    tip: str = ""
    error: str = ""
    conflict: bool = False
    refresh: repair.MergeWork | None = None

    @property
    def merged(self) -> bool:
        return self.result == "merged"


def repository(item: dict, branch: str) -> repair.Repo:
    return repair.Repo(
        name=item["name"],
        source=Path(item["path"]).resolve(),
        worktree=Path("/nonexistent"),
        branch=item["branch"],
        stack=item.get("stack", ""),
        checks=[],
        guides=[],
        work_branch=branch,
    )


def _oid(value: bytes) -> str:
    oid = value.decode("ascii").strip()
    if not _OID.fullmatch(oid):
        raise repair.RepairError("Git 返回了无效的提交编号", blocker=True)
    return oid.lower()


def _git_result(
    repo: repair.Repo, home, *args, timeout=120
) -> subprocess.CompletedProcess:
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
        timeout=timeout,
        check=False,
    )


def merged_fixes(repo: repair.Repo, fixes: set[str]) -> set[str]:
    """Read a validated project head. The original repair ref may already be gone."""
    try:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            ref = f"refs/heads/{repo.branch}"
            # Require the exact local branch, not a tag or a symbolic alias.
            current = _git_result(
                repo,
                home,
                "for-each-ref",
                "--count=1",
                "--format=%(refname) %(objectname) %(symref)",
                ref,
                timeout=2,
            )
            if current.returncode or current.stdout.split() != [
                ref.encode(),
                repo.base.encode(),
            ]:
                return set()
            # One bounded history walk for a whole page. Never treat a missing
            # hash in a truncated walk as proof that it has not been merged.
            found = set()
            if len(fixes) > 1:
                history = _git_result(
                    repo,
                    home,
                    "rev-list",
                    f"--max-count={_RECENT_COMMITS}",
                    repo.base,
                    timeout=2,
                )
                if history.returncode:
                    return set()
                recent = history.stdout.decode("ascii").splitlines()
                found = fixes.intersection(recent)
                if len(recent) < _RECENT_COMMITS:
                    return found
            for fix in fixes - found:
                if not _OID.fullmatch(fix):
                    continue
                check = _git_result(
                    repo, home, "merge-base", "--is-ancestor", fix, repo.base, timeout=2
                )
                if check.returncode == 0:
                    found.add(fix)
            return found
    except (OSError, subprocess.SubprocessError):
        # Unavailable Git evidence must never erase the original merge warning.
        return set()


class _ContentConflict(repair.RepairError):
    """Only regular, both-modified UTF-8 files are eligible."""


def _text_conflicts(repo, home, tip, fix, fields):
    # --write-tree -z: stage records, empty separator, structured messages.
    # Never parse the localized human-readable message, which also lists clean merges.
    end = fields.index(b"")
    stages = {}
    for part in fields[:end]:
        info, raw = part.split(b"\t", 1)
        mode, blob, stage = info.split()
        name = raw.decode()
        if (
            not repair._posix_path(name)
            or repair.runlog.contains_credential(name)
            or mode not in (b"100644", b"100755")
        ):
            raise ValueError
        stages.setdefault(name, {})[int(stage)] = (mode, _oid(blob))
    if not stages or len(stages) > repair._MAX_PATHS:
        raise ValueError
    reported = set()
    i = end + 1
    while i < len(fields):
        count = int(fields[i])
        i += 1
        kind = fields[i + count]
        if kind == b"CONFLICT (contents)" and count == 1:
            reported.add(fields[i].decode())
        elif kind != b"Auto-merging":
            raise ValueError
        i += count + 2
    if reported != stages.keys():
        raise ValueError
    common = _oid(repair._git(repo.source, home, "merge-base", "--all", tip, fix))
    for name, entries in stages.items():
        if set(entries) != {1, 2, 3} or len({v[0] for v in entries.values()}) != 1:
            raise ValueError
        for stage, commit in enumerate((common, tip, fix), 1):
            oid = entries[stage][1]
            # A rename can leave three stages under the destination name.
            if (
                _oid(
                    repair._git(
                        repo.source,
                        home,
                        "rev-parse",
                        "--verify",
                        "--end-of-options",
                        f"{commit}:{name}",
                    )
                )
                != oid
            ):
                raise ValueError
            if (
                int(repair._git(repo.source, home, "cat-file", "-s", oid))
                > repair._MAX_CHANGE
            ):
                raise ValueError
            if "\0" in repair._git(repo.source, home, "cat-file", "blob", oid).decode():
                raise ValueError
    return sorted(stages)


def _inspect_tree(repo, home, tip, fix) -> tuple[str, list[str]]:
    proc = _git_result(repo, home, "merge-tree", "--write-tree", "-z", tip, fix)
    if proc.returncode not in (0, 1) or not proc.stdout.endswith(b"\0"):
        raise repair.RepairError("merge-tree 预检失败")
    tree, *fields = proc.stdout.split(b"\0")[:-1]
    if not proc.returncode:
        return _oid(tree), []
    try:
        return _oid(tree), _text_conflicts(repo, home, tip, fix, fields)
    except (ValueError, IndexError, repair.RepairError):
        raise repair.RepairError("合并冲突包含非普通文本内容冲突，请人工处理") from None


def _merge_tree(repo: repair.Repo, home, tip: str, fix: str) -> str:
    tree, conflicts = _inspect_tree(repo, home, tip, fix)
    if conflicts:
        raise _ContentConflict("合并冲突：" + ", ".join(conflicts)[:800])
    return tree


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
        head_ref = _git_result(repo, home, "symbolic-ref", "-q", "HEAD")
        head_oid = _git_result(repo, home, "rev-parse", "--verify", "HEAD")
        if (
            head_ref.returncode != 0
            or head_ref.stdout.decode().strip() != ref
            or head_oid.returncode != 0
            or head_oid.stdout.decode().strip().lower() != tip
        ):
            raise repair.RepairError("基线工作区当前分支或提交已变化，请核查后人工合并")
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
        verified = _git_result(repo, home, "show-ref", "--verify", "--hash", "--", ref)
        if (
            verified.returncode != 0
            or verified.stdout.decode().strip().lower() != result
        ):
            raise repair.RepairError(
                "合并后基线分支指向与预期不符，请人工核查本地工作区"
            )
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


def observed_direct(repo: repair.Repo, home: Path, fix: str) -> str:
    """Return baseline tip if an authorized direct merge commit is already an ancestor."""
    if not _OID.fullmatch(fix):
        return ""
    fix = fix.lower()
    baseline_ref = f"refs/heads/{repo.branch}"
    if repo.branch.startswith("refs/heads/"):
        literal = _git_result(
            repo, home, "show-ref", "--verify", "--quiet", "--", baseline_ref
        )
        if literal.returncode != 1:
            return ""
        baseline_ref = repo.branch
    if (
        _git_result(repo, home, "symbolic-ref", "-q", "--", baseline_ref).returncode
        != 1
    ):
        return ""
    tip_res = _git_result(
        repo, home, "show-ref", "--verify", "--hash", "--", baseline_ref
    )
    if tip_res.returncode != 0:
        return ""
    tip = _oid(tip_res.stdout)
    anc = _git_result(repo, home, "merge-base", "--is-ancestor", fix, tip)
    return tip if anc.returncode == 0 else ""


def _refs(repo: repair.Repo, home, fix: str) -> tuple[str, str]:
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
    return branch_ref, baseline_ref


def _parents(repo, home, commit):
    return (
        repair._git(repo.source, home, "show", "-s", "--format=%P", commit)
        .decode()
        .split()
    )


def _check_origin(repo, home, state):
    branch = state["original_branch"]
    if not repair._BRANCH.fullmatch(branch):
        raise repair.RepairError("原修复分支不受管理")
    ref = "refs/heads/" + branch
    expected = state["written"] or state["original_fix"]
    if (
        _git_result(repo, home, "symbolic-ref", "-q", "--", ref).returncode != 1
        or _oid(repair._git(repo.source, home, "show-ref", "--verify", "--hash", ref))
        != expected
    ):
        raise repair.RepairError("原修复分支已变化，请人工核查")
    return ref, expected


def check_candidate(repo, home, fix, state):
    """Dual-parent commits are only valid for this exact Worker-produced candidate."""
    if (
        state["candidate"] != fix
        or state["target_branch"] != repo.branch
        or _parents(repo, home, fix) != [state["base"], state["incoming"]]
    ):
        raise repair.RepairError("冲突修复提交与本轮记录不一致")
    _check_origin(repo, home, state)


def inspect(repo, home, fix, state=None) -> repair.MergeWork:
    """Check the original authorization's Git inputs again before showing or starting a repair."""
    _refs(repo, home, fix)
    if state:
        check_candidate(repo, home, fix, state)
        parent = state["base"]
        paths = set(json.loads(state["paths"]))
    else:
        parents = _parents(repo, home, fix)
        if len(parents) != 1 or not repair._BRANCH.fullmatch(repo.work_branch):
            raise repair.RepairError("只能处理有唯一基线父提交的受管修复")
        parent = parents[0]
        paths = repair.changed_paths(repo, home, parent, fix)
    if (
        _oid(repair._git(repo.source, home, "merge-base", "--all", repo.base, fix))
        != parent
    ):
        raise repair.RepairError("修复与当前基线的共同祖先已变化")
    tree, conflicts = _inspect_tree(repo, home, repo.base, fix)
    _check_scope(repo, home, parent, tree, paths, conflicts)
    return repair.MergeWork(repo.base, fix, tree, conflicts, sorted(paths))


def _check_scope(repo, home, parent, tree, paths, conflicts):
    repair._tracked_tree(repo, home, tree)
    own_project = (
        repair._SELF_MARK in repo.tracked
        or repair._SELF_MARK in repair._tracked_tree(repo, home, parent)
    )
    if (
        not (repair.changed_paths(repo, home, repo.base, tree) | set(conflicts))
        <= paths
    ):
        raise repair.RepairError("合并涉及原修复以外的路径或文件重命名")
    if (
        not paths
        or len(paths) > repair._MAX_PATHS
        or any(
            not repair._posix_path(path)
            or repair._ARTIFACT.search(path)
            or repair.runlog.contains_credential(path)
            or (own_project and path.casefold() in repair._PROTECTED)
            or (
                not repair._INERT.search(path)
                and repair._SENSITIVE.search(re.sub(r"([a-z])([A-Z])", r"\1-\2", path))
            )
            or Path(path).name in {"pubspec.yaml", "pubspec.yml"}
            for path in paths
        )
    ):
        raise repair.RepairError("修复涉及禁区或不支持的路径，请人工处理")


def observed(repo, home, state):
    """Recover only exact, recorded outcomes, never replay a write."""
    fix = state["candidate"]
    _refs(repo, home, fix)
    check_candidate(repo, home, fix, {**state, "written": fix})
    return repo.base if repo.base == state["planned_tip"] else ""


def prepare(repo, home, state):
    """Reproduce the server-side merge before giving a worktree to the agent."""
    incoming = state["incoming"]
    _refs(repo, home, incoming)
    _check_origin(repo, home, state)
    if repo.base != state["base"] or repo.branch != state["target_branch"]:
        raise repair.RepairError("排队期间合入基线已变化，请重新核对")
    tree, conflicts = _inspect_tree(repo, home, repo.base, incoming)
    paths = json.loads(state["paths"])
    if tree != state["tree"] or conflicts != json.loads(state["conflicts"]):
        raise repair.RepairError("排队期间合入内容已变化")
    _check_scope(repo, home, state["original_fix"], tree, set(paths), conflicts)
    return repair.MergeWork(
        repo.base, incoming, tree, conflicts, paths, bool(state["feedback"])
    )


def _origin_worktree(repo, home, ref):
    matches = [
        e.get("worktree") for e in _worktrees(repo, home) if e.get("branch") == ref
    ]
    if not matches:
        return None
    configured = os.environ.get("BUGPILOT_WORKTREES")
    root = (
        Path(configured or Path.home() / ".bugpilot" / "worktrees")
        .expanduser()
        .absolute()
    )
    work = root.resolve() / ref.removeprefix(_FIX_REF) / repo.name
    if (
        root.is_symlink()
        or work.resolve() != work
        or matches != [str(work)]
        or any(p.stat().st_uid != os.getuid() for p in (root, work.parent, work))
        or (work / ".git").is_symlink()
        or not (work / ".git").is_file()
    ):
        raise repair.RepairError("原修复分支在未知或非受管工作树检出")
    # Never invoke Git in a worktree pointing at a different repository.
    gitdir = Path((work / ".git").read_text().strip().removeprefix("gitdir: "))
    if (
        gitdir.parent != repo.source / ".git" / "worktrees"
        or gitdir.resolve() != gitdir
        or (gitdir / "commondir").is_symlink()
        or (gitdir / "commondir").read_text().strip() != "../.."
        or (gitdir / "gitdir").read_text().strip() != str(work / ".git")
        or any(
            os.path.lexists(gitdir / p)
            for p in (
                "MERGE_HEAD",
                "CHERRY_PICK_HEAD",
                "REVERT_HEAD",
                "rebase-apply",
                "rebase-merge",
                "sequencer",
            )
        )
        or repair._git(work, home, "symbolic-ref", "--no-recurse", "HEAD")
        .decode()
        .strip()
        != ref
        or repair._git(
            work, home, "status", "--porcelain=v1", "-z", "--untracked-files=all"
        )
    ):
        raise repair.RepairError("原修复工作树不干净或归属不明")
    return work


def _advance_origin(repo, home, state, fix, recheck):
    ref, expected = _check_origin(repo, home, state)
    if expected == fix:
        return
    if ref in {"refs/heads/" + repo.branch, "refs/heads/" + repo.work_branch}:
        raise repair.RepairError("原修复分支与候选或基线冲突")
    repair._git(repo.source, home, "merge-base", "--is-ancestor", expected, fix)
    work = _origin_worktree(repo, home, ref)
    recheck()
    if work:
        repair._git(
            work, home, "merge", "--ff-only", "--no-edit", "--no-overwrite-ignore", fix
        )
    else:
        repair._git(repo.source, home, "update-ref", "--no-deref", ref, fix, expected)
    state["written"] = fix
    _check_origin(repo, home, state)


def _touched(repo, home, base, tip, paths):
    # A file may have been edited and reverted, even when the endpoint diff is empty.
    return bool(
        repair._git(
            repo.source,
            home,
            "rev-list",
            "--full-history",
            "-1",
            f"{base}..{tip}",
            "--",
            *paths,
        )
    )


def retest_work(repo, home, state):
    """Avoid announcing a close if a clean, related change is already visible."""
    if repo.base == state["base"] or not _touched(
        repo, home, state["base"], repo.base, json.loads(state["paths"])
    ):
        return None
    try:
        work = inspect(repo, home, state["candidate"], state)
    except repair.RepairError:
        # The serial merge worker records unmergeable inputs for manual review.
        return None
    return None if work.conflicts else work


def merge(
    repo: repair.Repo,
    home,
    fix: str,
    ticket: str,
    *,
    recheck: Callable[[], None] | None = None,
    state: dict | None = None,
    recorded: Callable[[str], None] | None = None,
) -> MergeResult:
    """Merge exactly one recorded fix; every refusal leaves the baseline unchanged."""
    try:
        branch_ref, baseline_ref = _refs(repo, home, fix)
        tip = repo.base
        fix = fix.lower()
        parents = _parents(repo, home, fix)
        if state:
            check_candidate(repo, home, fix, state)
            if not recheck or not recorded:
                raise repair.RepairError("缺少分支写入核验")
        elif len(parents) != 1 or not _OID.fullmatch(parents[0]):
            raise repair.RepairError("修复提交必须只有一个领取时基线父提交")
        base = parents[0].lower()
        if (
            tip == fix
            or repair._git(repo.source, home, "merge-base", fix, tip).decode().strip()
            == fix
        ):
            if state and state["written"] != fix:
                raise repair.RepairError("基线已包含候选，但原分支未更新，请核查")
            return MergeResult("merged", tip=tip)
        if (
            repair._git(repo.source, home, "merge-base", base, tip).decode().strip()
            != base
        ):
            raise repair.RepairError("当前基线不是领取时基线的后代，拒绝自动合并")
        result = fix
        if (
            state
            and _oid(repair._git(repo.source, home, "merge-base", "--all", fix, tip))
            != base
        ):
            raise repair.RepairError("候选与基线的共同祖先已变化")
        tree = _merge_tree(repo, home, tip, fix) if tip != base else None
        if state and tree:
            paths = json.loads(state["paths"])
            _check_scope(repo, home, base, tree, set(paths), [])
            if _touched(repo, home, base, tip, paths):
                recheck()
                return MergeResult(
                    "manual",
                    error="基线涉及本次修复的文件已更新，需重新复测",
                    refresh=repair.MergeWork(tip, fix, tree, [], paths),
                )
        if _baseline_checked_out(repo, home, baseline_ref) and _drafts_can_wait(
            repo, home, tip, tree or fix
        ):
            return MergeResult(
                "waiting", error=f"仓库 {repo.name}：未提交改动暂时挡住合入。"
            )
        if tree is not None:
            short_branch = (
                state["original_branch"]
                if state
                else branch_ref.removeprefix("refs/heads/")
            )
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
        if state:

            def verify_write():
                _refs(repo, home, fix)
                check_candidate(repo, home, fix, state)
                if repo.base != tip:
                    raise repair.RepairError("写入前基线已变化，请重新核对")
                recheck()

            if state["written"] != fix:
                _advance_origin(repo, home, state, fix, verify_write)
            recorded(result)
            _apply(repo, home, baseline_ref, tip, result, verify_write)
        else:
            _apply(repo, home, baseline_ref, tip, result, recheck)
        return MergeResult("merged", tip=result)
    except _ContentConflict as exc:
        return MergeResult("manual", error=str(exc), conflict=True)
    except (OSError, subprocess.SubprocessError, repair.RepairError, ValueError) as exc:
        return MergeResult("manual", error=f"仓库 {repo.name}：{exc}")
