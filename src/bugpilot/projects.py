import hashlib
import json
import sqlite3
from pathlib import Path

from . import db
from .models import Project, Repo


def grants(conn: sqlite3.Connection, uid: int) -> set[str]:
    return {
        row[0]
        for row in conn.execute(
            "SELECT project_id FROM members WHERE user_id=?", (uid,)
        )
    }


def set_grants(
    conn: sqlite3.Connection,
    uid: int,
    before: set[str],
    after: set[str],
    *,
    scope: str | None = None,
) -> None:
    """Apply an authorized membership change and invalidate affected resources together."""
    from . import notify

    if before == after:
        return
    removed = [(pid, uid) for pid in before - after]
    conn.executemany("DELETE FROM members WHERE project_id=? AND user_id=?", removed)
    # Prune before regranting so a revoked install link can never become valid again.
    db.prune_install_tokens(conn, uid)
    conn.executemany(
        "INSERT INTO members VALUES(?,?)",
        [(pid, uid) for pid in sorted(after - before)],
    )
    if removed:
        # 仅撤销本人在该项目发起的刷新。保留旧码和冷却时间，重新授权不会复活请求。
        conn.executemany(
            "UPDATE wechat_runs SET qr_refreshing=0,qr_refresh_member_id=NULL,"
            "qr_error='刷新请求已取消，成员的项目权限已撤销' "
            "WHERE run_id IN (SELECT id FROM runs WHERE project_id=? "
            "AND number IS NULL AND stage='wechat' AND result='ready') "
            "AND qr_refresh_member_id=? AND qr_refreshing=1",
            removed,
        )
        # 已认领的任务也可能因草稿返回等待。重新授权不能恢复原确认。
        conn.executemany(
            "UPDATE merge_authorizations SET revoked=1 WHERE kind='reporter' AND run_id IN "
            "(SELECT r.id FROM runs r JOIN bugs b ON b.project_id=r.project_id AND b.number=r.number "
            "WHERE r.project_id=? AND b.reporter_id=? AND r.stage='merge' "
            "AND r.result IN ('queued','waiting','running'))",
            removed,
        )
        notify.recheck_pending(conn, pid=scope, user_id=uid)
        conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))


def checked_repos(repos: list[dict]) -> str:
    if not 1 <= len(repos) <= 20:
        raise ValueError("需要关联 1 到 20 个仓库")
    roots = [Path(r["path"]) for r in repos]
    if len({p.name.casefold() for p in roots}) != len(roots):
        raise ValueError("仓库目录名必须唯一")
    if len({p.parent for p in roots}) > 1:
        for repo in repos:
            warning = "仓库不在同一父目录，无法确保隔离目录的相对路径"
            if warning not in repo["blockers"]:
                repo["blockers"].append(warning)
    return json.dumps(
        [Repo.model_validate(r).model_dump() for r in repos], ensure_ascii=False
    )


def classify(info: dict) -> dict:
    """Use the tool-enabled Agent by default for repositories with a local baseline."""
    from . import detect

    if info["branch"]:
        git_blockers = [
            msg
            for msg in info.get("blockers", [])
            if detect.is_reserved_branch_blocker(msg)
        ]
        return {
            **info,
            "verify": "agent",
            "unverified": [],
            "blockers": git_blockers,
            "checks": [],
        }
    return info


def apply_main_branch(repos: list[dict], chosen: str) -> list[dict]:
    """Give every registered repository the project's main branch as its baseline.

    An empty `chosen` takes the default: develop, master or main, else the first local branch.
    """
    from . import detect

    if chosen and detect.reserved_branch_conflict([chosen]):
        raise ValueError(
            f"主分支不能命名为 {chosen}（与修复分支前缀 {detect.BRANCH_PREFIX} 冲突），请先重命名该分支"
        )
    results = []
    for repo in repos:
        names = detect.branches(Path(repo["path"]))
        branch = chosen or detect.default_branch(names)
        if branch not in names:
            raise ValueError(
                f"仓库 {repo['name']} 没有可用作主分支的本地分支 {branch}".rstrip()
            )
        results.append({**repo, "branch": branch})
    return results


def check_access(conn: sqlite3.Connection, value: str) -> None:
    if value not in ("lan", "both"):
        raise ValueError("不支持的访问模式")
    if value == "both" and not db.cloud(conn):
        raise ValueError(
            "外网尚未配置。请在 Mac 上运行 bugpilot site 检查免域名接入，或用 bugpilot cloudflare 登记已有域名。局域网仍可用。"
        )


def check_sharing(
    conn: sqlite3.Connection, pid: str, access: str, payload: str
) -> None:
    # A public queue must never be an indirect way to run repairs on a private project.
    paths = {r["path"] for r in json.loads(payload)}
    rows = conn.execute(
        "SELECT repos FROM projects WHERE id<>? AND (access='both' OR ?='both')",
        (pid, access),
    )
    if any(r["path"] in paths for row in rows for r in json.loads(row[0])):
        raise ValueError("外网项目不能与其他项目共享仓库，请先在本机解除重复关联")


def set_access(pid: str, mode: str, *, expected: str | None = None) -> Project:
    with db.connect(write=True) as conn:
        row = find(conn, pid)
        root = Path(row["root"])
        if (
            expected is not None
            and registration_snapshot(root, root, [row]) != expected
        ):
            raise ValueError("登记信息已变化，未开启项目外网访问，请重新核对")
        check_access(conn, mode)
        check_sharing(conn, pid, mode, row["repos"])
        conn.execute("UPDATE projects SET access=? WHERE id=?", (mode, pid))
        return db.project(conn, find(conn, pid))


def repo_matches(conn: sqlite3.Connection, root: Path) -> list[sqlite3.Row]:
    """Prefer an exact primary root, then list projects sharing this repository."""
    path = str(root)
    return [
        row
        for row in conn.execute(
            "SELECT * FROM projects ORDER BY root=? DESC,id", (path,)
        )
        if row["root"] == path
        or any(r["path"] == path for r in json.loads(row["repos"]))
    ]


def registration_changes(conn: sqlite3.Connection, root: Path, extra: list[Path]):
    row = conn.execute("SELECT * FROM projects WHERE root=?", (str(root),)).fetchone()
    existing = {Path(r["path"]) for r in json.loads(row["repos"])} if row else set()
    added = [path for path in dict.fromkeys([root, *extra]) if path not in existing]
    shared = {path: matches for path in added if (matches := repo_matches(conn, path))}
    return row, added, shared


def registration_snapshot(root: Path, location: Path, matches) -> str:
    """Optimistic concurrency check, never a substitute for consent."""
    identity = (root / ".git").lstat()
    state = [
        (
            r["id"],
            r["root"],
            r["name"],
            r["access"],
            r["enabled"],
            r["main_branch"],
            r["auto_merge"],
            r["repos"],
        )
        for r in matches
    ]
    raw = json.dumps(
        [str(root), str(location), identity.st_dev, identity.st_ino, state]
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def registration_snapshots(conn, targets):
    return [
        registration_snapshot(root, location, repo_matches(conn, root))
        for root, location in targets
    ]


def repository_settings(
    conn,
    pid,
    row,
    values,
    branch,
    auto_merge,
    access,
    *,
    model_paths,
    shared_repos,
    reset_branch=False,
    enabling_preview=False,
    disabling_wechat=False,
    disabling_android=False,
    disabling_ios=False,
    disabling_static=False,
):
    """Apply the same repository policy to CLI registration and Web edits."""
    from .previews import android, ios, static, wechat

    existing = {r["path"] for r in json.loads(row["repos"])} if row else set()
    added = {r["path"] for r in values} - existing
    multiple = len(values) > 1
    if row and multiple and added:
        if not disabling_wechat and wechat.enabled(conn, pid):
            raise ValueError("已启用微信预览的项目不能新增关联仓库，请先停用微信预览")
        if not disabling_android and android.enabled(conn, pid):
            raise ValueError(
                "已启用 Android 预览的项目不能新增关联仓库，请先停用 Android 预览"
            )
        if not disabling_ios and ios.enabled(conn, pid):
            raise ValueError("已启用 iOS 预览的项目不能新增关联仓库，请先停用 iOS 预览")
        if not disabling_static and static.enabled(conn, pid):
            raise ValueError("已启用静态预览的项目不能新增关联仓库，请先停用静态预览")
    if multiple and enabling_preview:
        raise ValueError("多仓库项目不支持启用微信、Android、iOS 或静态预览")
    if multiple and auto_merge:
        raise ValueError("多仓库项目不支持确认后自动合入本地基线")
    if added:
        shared = {
            path: sorted(r["id"] for r in matches)
            for path in added
            if (matches := repo_matches(conn, Path(path)))
        }
        if shared != shared_repos:
            ids = sorted({pid for owners in shared.values() for pid in owners})
            raise ValueError(
                f"仓库已关联项目 {', '.join(ids)}，请从所属主仓管理。确认独立共享后才可传 --allow-shared-repo"
            )
        if added != model_paths:
            raise ValueError(
                "首次登记或追加仓库须先取得模型数据授权，再传 --allow-model-data"
            )
    elif model_paths or shared_repos:
        raise ValueError("仓库关联已变化，请刷新并重新确认")
    if branch or reset_branch:
        values = apply_main_branch(values, branch)
    payload = checked_repos(values)
    check_sharing(conn, pid, access, payload)
    merge = bool(row and row["auto_merge"]) if auto_merge is None else auto_merge
    if row and row["auto_merge"] and not merge:
        # 已领取的任务可能正在写 Git，不能让停用操作宣称已经撤销了它。
        if conn.execute(
            "SELECT 1 FROM merge_authorizations a JOIN runs r ON r.id=a.run_id "
            "WHERE r.project_id=? AND r.stage='merge' AND r.result='running' AND a.kind='reporter'",
            (pid,),
        ).fetchone():
            raise ValueError("正在合入成员确认的修复，请在本次合入结束后再停用自动合入")
        # 重新开启只授权以后确认的工单，不能复活关闭开关前尚未执行的成员合入。
        conn.execute(
            "UPDATE merge_authorizations SET revoked=1 WHERE kind='reporter' AND run_id IN "
            "(SELECT id FROM runs WHERE project_id=? AND stage='merge' AND result IN ('queued','waiting'))",
            (pid,),
        )
    return payload, int(merge and not multiple)


def _registered_repo(root, location, previous=None):
    from .detect import detect, independent_git_root

    if not independent_git_root(root):
        raise ValueError("请选择独立的 Git 工作目录，不能登记链接工作树")
    if location == root and previous:
        directory = previous.get("guide_dir")
        if not directory:
            # Old rows retained only the resolved guide filenames.
            dirs = [
                Path(name).parent
                for name in previous.get("guides", [])
                if not name.endswith(".github/copilot-instructions.md")
            ]
            directory = max(dirs, key=lambda d: len(d.parts), default=Path("."))
        location = root / directory
        if not location.is_relative_to(root) or location.resolve() != location:
            raise ValueError("规范目录已变化，请核对仓库路径")
    info = detect(location)
    if info["path"] != str(root):
        raise ValueError("仓库根已变化，请重新确认")
    return {**classify(info), "guide_dir": location.relative_to(root).as_posix()}


def register(
    root: Path,
    extra: list[Path],
    name: str | None = None,
    access: str | None = None,
    *,
    main_branch: str | None = None,
    reset_branch: bool = False,
    auto_merge: bool | None = None,
    allow_model_data: bool = False,
    allow_shared_repo: bool = False,
    expected: list[str] | None = None,
) -> Project:
    from .detect import _git_root

    targets = [_git_root(item) for item in [root, *extra]]
    root = targets[0][0]
    path = str(root)
    with db.connect() as conn:
        row, added, shared = registration_changes(
            conn, root, [r for r, _ in targets[1:]]
        )
        before = registration_snapshots(conn, targets)
        if expected is not None and expected != before:
            raise ValueError("仓库或项目归属已变化，请重新体检并确认")
        previous = {r["path"]: r for r in json.loads(row["repos"])} if row else {}
    primary, *others = [
        _registered_repo(r, loc, previous.get(str(r))) for r, loc in targets
    ]
    with db.connect(write=True) as conn:
        if before != registration_snapshots(conn, targets):
            raise ValueError("仓库或项目归属已变化，请重新体检并确认")
        access = access or (row["access"] if row else "lan")
        check_access(conn, access)
        title = (
            name if name is not None else row["name"] if row else primary["name"]
        ).strip()
        if not title or len(title) > 100 or not title.isprintable():
            raise ValueError("项目名称须为 1 至 100 个可打印字符")
        if row:
            pid = row["id"]
            repos = {r["path"]: r for r in json.loads(row["repos"])}
        else:
            pid = next_id(conn)
            repos = {}
        repos.update({r["path"]: r for r in [primary, *others]})
        values = list(repos.values())
        chosen_branch = row["main_branch"] if row else ""
        if reset_branch:
            if main_branch is not None:
                raise ValueError("恢复自动选择和固定主分支不能同时使用")
            chosen_branch = ""
        elif main_branch is not None:
            chosen_branch = main_branch.strip()
            if not chosen_branch:
                raise ValueError("主分支不能为空")
        payload, chosen_auto_merge = repository_settings(
            conn,
            pid,
            row,
            values,
            chosen_branch,
            auto_merge,
            access,
            reset_branch=reset_branch,
            model_paths={str(p) for p in added} if allow_model_data else set(),
            shared_repos={
                str(p): sorted(r["id"] for r in matches)
                for p, matches in shared.items()
            }
            if allow_shared_repo
            else {},
        )
        if row:
            ensure_idle(conn, pid, new_repos=payload)
        conn.execute(
            "INSERT INTO projects(id,name,root,access,repos,auto_merge,main_branch) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(root) DO UPDATE SET name=excluded.name,access=excluded.access,"
            "repos=excluded.repos,auto_merge=excluded.auto_merge,main_branch=excluded.main_branch",
            (pid, title, path, access, payload, chosen_auto_merge, chosen_branch),
        )
        prune_repo_guides(conn, pid, values)
        return db.project(conn, find(conn, pid))


def prune_repo_guides(conn: sqlite3.Connection, pid: str, repos: list[dict]) -> None:
    """Remove managed guides for repositories that are no longer linked to `pid`."""
    paths = [str(r["path"]) for r in repos if isinstance(r.get("path"), str)]
    if not paths:
        conn.execute("DELETE FROM repo_guides WHERE project_id=?", (pid,))
        return
    marks = ",".join("?" for _ in paths)
    conn.execute(
        f"DELETE FROM repo_guides WHERE project_id=? AND repo_path NOT IN ({marks})",
        (pid, *paths),
    )


def next_id(conn: sqlite3.Connection) -> str:
    # IDs are never reused: a deleted project may leave worktrees and branches behind.
    used = conn.execute(
        "SELECT coalesce(max(CAST(substr(id,2) AS INTEGER)),0) FROM projects"
    ).fetchone()[0]
    seq = max(int(db.setting(conn, "project_seq") or 0), used) + 1
    db.save_setting(conn, "project_seq", str(seq))
    return f"P{seq:04d}"


def ensure_idle(
    conn: sqlite3.Connection,
    pid: str,
    action: str = "变更关联仓库",
    *,
    new_repos: str | None = None,
) -> None:
    waiting = conn.execute(
        "SELECT r.number,p.repos FROM runs r JOIN projects p ON r.project_id=p.id "
        "WHERE r.project_id=? AND r.stage='merge' AND r.result='waiting' LIMIT 1",
        (pid,),
    ).fetchone()
    if waiting:

        def targets(repos):
            return [(r["path"], r["name"], r["branch"]) for r in json.loads(repos)]

        if not new_repos or targets(new_repos) != targets(waiting["repos"]):
            raise ValueError(
                f"问题 #{waiting['number']} 正在等待合入，请先处理草稿或在问题详情取消等待，再{action}"
            )
    if conn.execute(
        "SELECT 1 FROM runs WHERE project_id=? AND (result='running' OR (stage='merge' AND result='queued'))",
        (pid,),
    ).fetchone():
        raise ValueError(f"项目有运行中的任务，请结束后再{action}")
    if conn.execute(
        "SELECT 1 FROM runs WHERE project_id=? AND stage='preview' AND result='starting'",
        (pid,),
    ).fetchone():
        raise ValueError(f"项目有正在启动的隔离预览，请结束后再{action}")
    # 微信预览的排队、构建、出码与刷码同样算“进行中”；就绪但无进程的预览不阻塞。
    if conn.execute(
        "SELECT 1 FROM runs r JOIN wechat_runs w ON w.run_id=r.id WHERE r.project_id=? "
        "AND (r.result IN ('queued','building','uploading') OR w.qr_refreshing=1)",
        (pid,),
    ).fetchone():
        raise ValueError(f"项目有进行中的微信预览任务，请结束后再{action}")
    # Android 与 iOS 构建同理：排队或构建中算“进行中”，就绪的安装包不阻塞。
    from .previews import android, ios

    if android.pending(conn, pid):
        raise ValueError(f"项目有进行中的 Android 构建任务，请结束后再{action}")
    if ios.pending(conn, pid):
        raise ValueError(f"项目有进行中的 iOS 构建任务，请结束后再{action}")


def remove(conn: sqlite3.Connection, pid: str) -> list[Path]:
    # Foreign keys have no cascade. Callers unlink the returned files after commit.
    ensure_idle(conn, pid, "删除项目")
    if conn.execute(
        "SELECT 1 FROM runs WHERE project_id=? AND stage='preview' AND result IN ('starting','ready')",
        (pid,),
    ).fetchone():
        raise ValueError("项目有正在运行的隔离预览，请先停止预览后再删除项目")
    files = [
        db.home() / "attachments" / name
        for (name,) in conn.execute(
            "SELECT filename FROM attachments WHERE project_id=?", (pid,)
        )
        if name == Path(name).name
    ]
    # 微信与构建的运行明细经 run_id 关联，必须先于 runs 删除；就绪预览可随项目删除。
    conn.execute(
        "DELETE FROM wechat_runs WHERE run_id IN (SELECT id FROM runs WHERE project_id=?)",
        (pid,),
    )
    conn.execute(
        "DELETE FROM build_runs WHERE run_id IN (SELECT id FROM runs WHERE project_id=?)",
        (pid,),
    )
    # 安装包：已附上的随运行记录删除，还没发布的暂存上传一并清掉。
    from .previews import android, ios

    packages = [
        android.apk_path(run_id)
        for (run_id,) in conn.execute(
            "SELECT a.run_id FROM apks a JOIN runs r ON r.id=a.run_id "
            "WHERE r.project_id=?",
            (pid,),
        )
    ]
    packages.extend(
        android.staged_path(token)
        for (token,) in conn.execute(
            "SELECT token FROM apk_uploads WHERE project_id=?", (pid,)
        )
    )
    packages.extend(
        ios.ipa_path(run_id)
        for (run_id,) in conn.execute(
            "SELECT i.run_id FROM ipas i JOIN runs r ON r.id=i.run_id "
            "WHERE r.project_id=?",
            (pid,),
        )
    )
    packages.extend(
        ios.staged_path(token)
        for (token,) in conn.execute(
            "SELECT token FROM ipa_uploads WHERE project_id=?", (pid,)
        )
    )
    conn.execute("DELETE FROM ipa_ota_tokens WHERE project_id=?", (pid,))
    conn.execute("DELETE FROM install_tokens WHERE project_id=?", (pid,))
    conn.execute(
        "DELETE FROM apks WHERE run_id IN (SELECT id FROM runs WHERE project_id=?)",
        (pid,),
    )
    conn.execute("DELETE FROM apk_uploads WHERE project_id=?", (pid,))
    conn.execute(
        "DELETE FROM ipas WHERE run_id IN (SELECT id FROM runs WHERE project_id=?)",
        (pid,),
    )
    conn.execute("DELETE FROM ipa_uploads WHERE project_id=?", (pid,))
    for table in (
        "events",
        "runs",
        "attachments",
        "bugs",
        "members",
        "run_requests",
        "wechat_configs",
        "build_configs",
        "project_notify",
        "repo_guides",
    ):
        conn.execute(f"DELETE FROM {table} WHERE project_id=?", (pid,))
    # Ex-members lose their sessions; their identity stays only while a bug cites it.
    lonely = "admin=0 AND NOT EXISTS (SELECT 1 FROM members m WHERE m.user_id=users.id)"
    conn.execute(
        f"DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE {lonely})"
    )
    conn.execute(
        f"DELETE FROM users WHERE {lonely} AND NOT EXISTS ("
        "SELECT 1 FROM bugs WHERE reporter_id=users.id)"
    )
    conn.execute("DELETE FROM settings WHERE key=?", (f"static_preview:{pid}",))
    conn.execute("DELETE FROM projects WHERE id=?", (pid,))
    return [*files, *packages, db.home() / "qr" / f"{pid}.png"]


def cleanup_removed_files(pid: str, files: list[Path]) -> None:
    """Unlink managed attachments, QR codes and preview directories after `remove()` commits."""
    from .previews import android, ios, wechat

    for path in files:
        path.unlink(missing_ok=True)
    wechat.cleanup_project(pid)
    android.cleanup_project(pid)
    ios.cleanup_project(pid)


def delete_project(pid: str) -> Project:
    """Delete a registered project in one write transaction and clean managed files after commit."""
    with db.connect(write=True) as conn:
        row = find(conn, pid)
        actual_pid = row["id"]
        snapshot = db.project(conn, row)
        files = remove(conn, actual_pid)
    cleanup_removed_files(actual_pid, files)
    return snapshot


def find(conn: sqlite3.Connection, pid: str | None) -> sqlite3.Row:
    if pid:
        row = conn.execute(
            "SELECT * FROM projects WHERE id=?", (pid.upper(),)
        ).fetchone()
        if row:
            return row
        raise ValueError("项目编号不存在，请运行 bugpilot projects")
    from .detect import _git_root

    try:
        root, _ = _git_root(Path.cwd())
    except ValueError:
        # Keep status accessible at the registered root if the Git checkout is broken.
        root = Path.cwd().resolve()
    matched = repo_matches(conn, root)
    if not matched:
        raise ValueError("当前目录未登记，请运行 bugpilot init 或用 --project 指定编号")
    if len(matched) > 1 and matched[0]["root"] != str(root):
        raise ValueError("目录关联多个项目，请用 --project 指定编号")
    return matched[0]


def refreshed(repos: list[dict], main_branch: str = "") -> list[dict]:
    results = []
    for repo in repos:
        try:
            root = Path(repo["path"])
            info = _registered_repo(root, root, repo)
            if main_branch:
                # 管理员选择的主分支不随默认顺序或检出分支变化
                info = apply_main_branch([info], main_branch)[0]
            elif info["branch"] != repo["branch"]:
                raise ValueError("仓库根或基线已改变，请在确认后重新 init")
        except (OSError, ValueError) as exc:
            results.append({**repo, "blockers": [str(exc)]})
            continue
        results.append(info)
    return json.loads(checked_repos(results))
