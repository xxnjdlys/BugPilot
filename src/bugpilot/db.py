import fcntl
import hashlib
import ipaddress
import json
import logging
import os
import secrets
import socket
import sqlite3
import stat
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path

from . import __version__
from .models import Cloudflare, Project, Run

SCHEMA_VERSION = 1
SCHEMA_MIN_VERSION = "0.1.1"
RELEASE = Path(__file__).resolve().parents[2]
PRIVATE_LAN = tuple(
    map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
)


def _runs_table(name: str, *, if_not_exists: bool = True) -> str:
    guard = "IF NOT EXISTS " if if_not_exists else ""
    return f"""CREATE TABLE {guard}{name} (
    id INTEGER PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), number INTEGER,
    stage TEXT NOT NULL, result TEXT NOT NULL DEFAULT 'running', started_at TEXT NOT NULL,
    heartbeat INTEGER NOT NULL, finished_at TEXT NOT NULL DEFAULT '', analysis TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '', tests TEXT NOT NULL DEFAULT '[]', commits TEXT NOT NULL DEFAULT '[]',
    error TEXT NOT NULL DEFAULT '', branch TEXT NOT NULL,
    CHECK(number IS NOT NULL OR stage IN ('wechat','build','preview')),
    FOREIGN KEY(project_id,number) REFERENCES bugs
);
"""


def _install_tokens_table(name: str, *, if_not_exists: bool = True) -> str:
    guard = "IF NOT EXISTS " if if_not_exists else ""
    return f"""CREATE TABLE {guard}{name} (
    -- 随机令牌 SHA-256 散列（不存明文）
    token_hash TEXT PRIMARY KEY,
    -- 所属项目编号（项目删除时级联清理）
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    -- 关联的问题编号；项目主分支预览没有编号，为空
    number INTEGER,
    -- 目标平台：android 或 ios
    platform TEXT NOT NULL CHECK(platform IN ('android','ios')),
    -- 绑定的就绪运行编号（运行删除时级联清理）
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    -- 签发令牌的已登录用户 ID（用户删除时级联清理）
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    -- 创建时间（UTC ISO）
    created_at TEXT NOT NULL,
    -- 过期时间（UTC ISO，有效期 30 分钟）
    expires_at TEXT NOT NULL
);
"""


SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL DEFAULT '',
    admin INTEGER NOT NULL DEFAULT 0, code_hash TEXT NOT NULL UNIQUE,
    code TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS sessions (
    key TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users,
    entry TEXT NOT NULL, expires INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, root TEXT UNIQUE NOT NULL,
    access TEXT NOT NULL CHECK(access IN ('lan','both')), enabled INTEGER NOT NULL DEFAULT 1,
    repos TEXT NOT NULL, fault TEXT NOT NULL DEFAULT '', round INTEGER NOT NULL DEFAULT 0,
    -- 确认后自动合入本地基线：0 关，1 开
    auto_merge INTEGER NOT NULL DEFAULT 0,
    -- 管理员选择的主分支（修复起点与合入目标）；空串表示按默认顺序解析
    main_branch TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS members (
    project_id TEXT REFERENCES projects, user_id INTEGER REFERENCES users,
    PRIMARY KEY(project_id,user_id)
);
CREATE TABLE IF NOT EXISTS bugs (
    project_id TEXT NOT NULL REFERENCES projects, number INTEGER NOT NULL,
    reporter_id INTEGER NOT NULL REFERENCES users, reporter TEXT NOT NULL,
    description TEXT NOT NULL, priority INTEGER NOT NULL CHECK(priority BETWEEN 0 AND 3),
    module TEXT NOT NULL, device TEXT NOT NULL, version TEXT NOT NULL,
    steps TEXT NOT NULL, expected TEXT NOT NULL, test_version TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN
        ('pending','fixing','modified','retest','closed','more','manual')),
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(project_id,number)
);
CREATE INDEX IF NOT EXISTS queue ON bugs(project_id,status,priority,number);
CREATE TABLE IF NOT EXISTS attachments (
    id INTEGER PRIMARY KEY, project_id TEXT NOT NULL, number INTEGER NOT NULL,
    filename TEXT NOT NULL UNIQUE, media_type TEXT NOT NULL,
    FOREIGN KEY(project_id,number) REFERENCES bugs
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, project_id TEXT NOT NULL, number INTEGER NOT NULL,
    kind TEXT NOT NULL, actor TEXT NOT NULL, text TEXT NOT NULL, created_at TEXT NOT NULL,
    attachment_id INTEGER REFERENCES attachments, FOREIGN KEY(project_id,number) REFERENCES bugs
);
CREATE INDEX IF NOT EXISTS timeline ON events(project_id,number,id);
"""
    + _runs_table("runs")
    + """CREATE UNIQUE INDEX IF NOT EXISTS serial_worker ON runs(result)
    WHERE result='running' AND stage!='merge';
CREATE UNIQUE INDEX IF NOT EXISTS serial_merge ON runs(result)
    WHERE result='running' AND stage='merge';
-- 只在管理员确认与下一次领取之间存在。预览副本不复制授权记录。
CREATE TABLE IF NOT EXISTS repair_approvals (
    project_id TEXT NOT NULL, number INTEGER NOT NULL,
    admin_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    revision TEXT NOT NULL, PRIMARY KEY(project_id,number),
    FOREIGN KEY(project_id,number) REFERENCES bugs ON DELETE CASCADE
);
-- 与合入运行同事务写入，不从旧运行的展示文本推断授权。预览副本不复制本表。
CREATE TABLE IF NOT EXISTS merge_authorizations (
    run_id INTEGER PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('admin','reporter')),
    repair_id INTEGER NOT NULL, acceptance_id INTEGER,
    repository TEXT NOT NULL, target_branch TEXT NOT NULL,
    failure TEXT NOT NULL DEFAULT '',
    revoked INTEGER NOT NULL DEFAULT 0,
    CHECK(kind='admin' OR acceptance_id IS NOT NULL)
);
-- 每个问题只有一份当前冲突上下文。历史修复、预览、授权和合入结果仍归各自的运行。
CREATE TABLE IF NOT EXISTS merge_repairs (
    project_id TEXT NOT NULL, number INTEGER NOT NULL,
    source_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    admin_id INTEGER NOT NULL, repository TEXT NOT NULL, target_branch TEXT NOT NULL,
    original_branch TEXT NOT NULL, original_fix TEXT NOT NULL,
    base TEXT NOT NULL, incoming TEXT NOT NULL, incoming_branch TEXT NOT NULL,
    paths TEXT NOT NULL, conflicts TEXT NOT NULL, tree TEXT NOT NULL,
    run_id INTEGER, candidate TEXT NOT NULL DEFAULT '', merge_id INTEGER,
    written TEXT NOT NULL DEFAULT '', planned_tip TEXT NOT NULL DEFAULT '', feedback INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(project_id,number),
    FOREIGN KEY(project_id,number) REFERENCES bugs ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS run_requests (
    project_id TEXT PRIMARY KEY REFERENCES projects, created_at TEXT NOT NULL
);
-- 微信小程序预览：每个问题最多一个排队/构建/出码/就绪的运行（queued 本身不是崩溃证据）；
-- 项目主分支预览没有问题编号，另按项目唯一约束同一时间只有一个活动运行。
CREATE UNIQUE INDEX IF NOT EXISTS wechat_active_run ON runs(project_id,number)
    WHERE stage='wechat' AND result IN ('queued','building','uploading','ready');
CREATE UNIQUE INDEX IF NOT EXISTS wechat_project_active_run ON runs(project_id)
    WHERE stage='wechat' AND number IS NULL AND result IN ('queued','building','uploading','ready');
CREATE TABLE IF NOT EXISTS wechat_configs (
    project_id TEXT PRIMARY KEY REFERENCES projects(id),
    -- enabled：项目启用微信预览；auto_preview：修复完成后自动用测试构建出码（默认关闭）
    enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
    auto_preview INTEGER NOT NULL DEFAULT 0 CHECK(auto_preview IN (0,1)),
    test_script TEXT NOT NULL, test_dist TEXT NOT NULL, test_appid TEXT NOT NULL,
    -- 正式构建未登记时为空串；私钥按 AppID 托管在数据根，不在这里保存
    prod_script TEXT NOT NULL DEFAULT '', prod_dist TEXT NOT NULL DEFAULT '', prod_appid TEXT NOT NULL DEFAULT '',
    -- robot：兼容旧版的代表编号；robots：可用 CI 机器人单值或区间（1–30，默认 1-30）
    robot INTEGER NOT NULL DEFAULT 30 CHECK(robot BETWEEN 1 AND 30),
    robots TEXT NOT NULL DEFAULT '1-30',
    -- node_fallback：仓库没有 Node 版本声明时才使用的兜底版本，空串表示未登记
    node_fallback TEXT NOT NULL DEFAULT '',
    -- project_dir：小程序 npm 工程相对仓库根的子目录，空串表示仓库根
    project_dir TEXT NOT NULL DEFAULT '',
    -- restore：挂回快照的仓库内被忽略路径列表（JSON 数组）
    restore TEXT NOT NULL DEFAULT '[]',
    -- build_network：编译阶段网络策略（none 断网、https 仅放行 443 与 DNS）
    build_network TEXT NOT NULL DEFAULT 'none' CHECK(build_network IN ('none','https')),
    -- watch：自动出码触发监听路径前缀列表（JSON 数组，空表示不过滤）
    watch TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS wechat_runs (
    run_id INTEGER PRIMARY KEY REFERENCES runs(id),
    target TEXT NOT NULL CHECK(target IN ('test','prod')),
    origin TEXT NOT NULL CHECK(origin IN ('auto','manual')),
    appid TEXT NOT NULL,
    -- ready_slot：历史兼容列，不再占用唯一槽位；manifest_sha256 为 64 位十六进制或空
    ready_slot INTEGER NOT NULL DEFAULT 0 CHECK(ready_slot IN (0,1)),
    -- robot：本次出码实际使用的 CI 机器人编号（1–30，0 表示未分配或历史记录）
    robot INTEGER NOT NULL DEFAULT 0 CHECK(robot BETWEEN 0 AND 30),
    manifest_sha256 TEXT NOT NULL DEFAULT '' CHECK(length(manifest_sha256) IN (0,64)),
    qr_generated_at TEXT NOT NULL DEFAULT '', qr_refresh_requested_at TEXT NOT NULL DEFAULT '',
    -- 只在项目成员的刷新请求待处理时记录。旧版项目请求均由管理员发起。
    qr_refresh_member_id INTEGER,
    qr_count INTEGER NOT NULL DEFAULT 0 CHECK(qr_count>=0),
    qr_refreshing INTEGER NOT NULL DEFAULT 0 CHECK(qr_refreshing IN (0,1)),
    qr_error TEXT NOT NULL DEFAULT ''
);
-- 构建类预览（Android；iOS 以后复用同一组表）：每个项目按端登记，可与微信预览并存
CREATE TABLE IF NOT EXISTS build_configs (
    project_id TEXT NOT NULL REFERENCES projects(id),
    platform TEXT NOT NULL CHECK(platform IN ('android','ios')),
    -- enabled：项目启用该端预览；auto_build：修复完成后自动从修复提交构建（默认关闭）
    enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
    auto_build INTEGER NOT NULL DEFAULT 0 CHECK(auto_build IN (0,1)),
    -- 验收身份：构建或上传的安装包必须与登记值一致
    package_name TEXT NOT NULL DEFAULT '',
    cert_sha256 TEXT NOT NULL DEFAULT '',
    -- 构建配方：登记的构建命令（JSON 参数表）、挂回快照的忽略路径与安装包产物的匹配规则（JSON 列表）
    command TEXT NOT NULL DEFAULT '',
    restore TEXT NOT NULL DEFAULT '[]',
    apk TEXT NOT NULL DEFAULT '[]',
    -- watch：自动构建触发监听路径前缀列表（JSON 数组，空表示不过滤）
    watch TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL,
    PRIMARY KEY(project_id, platform)
);
-- 每个问题的每个构建端至多一个排队、构建或就绪的运行，由写事务内的入队检查保证
CREATE TABLE IF NOT EXISTS build_runs (
    run_id INTEGER PRIMARY KEY REFERENCES runs(id),
    platform TEXT NOT NULL CHECK(platform IN ('android','ios')),
    origin TEXT NOT NULL CHECK(origin IN ('auto','manual')),
    -- 构建走到哪一步：执行器依次写入 install、compile、pack，就绪后为 ready；失败时停在出错的那一步
    step TEXT NOT NULL DEFAULT ''
);
-- 安装包：管理员发布复测时附带的，挂在发布记录（stage='release'）上；执行器从修复提交
-- 构建出的，挂在构建运行（stage='build'）上。都随替换、停止、打回与关闭清理；
-- removed_at 非空表示文件已删除，只留记录说明它被移除过
CREATE TABLE IF NOT EXISTS apks (
    run_id INTEGER PRIMARY KEY REFERENCES runs(id),
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    package_name TEXT NOT NULL,
    version_name TEXT NOT NULL,
    version_code INTEGER NOT NULL,
    label TEXT NOT NULL,
    cert_sha256 TEXT NOT NULL,
    ready_at TEXT NOT NULL,
    removed_at TEXT NOT NULL DEFAULT ''
);
-- 已上传并通过校验、还没随发布附上的安装包；超时未用的由下一次上传清理
CREATE TABLE IF NOT EXISTS apk_uploads (
    token TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    package_name TEXT NOT NULL,
    version_name TEXT NOT NULL,
    version_code INTEGER NOT NULL,
    label TEXT NOT NULL,
    created_at TEXT NOT NULL
);
-- iOS 安装包表：保存隔离构建或随发布复测上传的已校验 IPA 元数据与移除状态
CREATE TABLE IF NOT EXISTS ipas (
    -- 关联运行编号（runs.id，stage 为 build 或 release）
    run_id INTEGER PRIMARY KEY REFERENCES runs(id),
    -- 安装包字节大小
    size INTEGER NOT NULL,
    -- 安装包文件 SHA-256 摘要
    sha256 TEXT NOT NULL,
    -- 应用 Bundle ID（CFBundleIdentifier）
    bundle_id TEXT NOT NULL,
    -- 显示版本号（CFBundleShortVersionString）
    version_name TEXT NOT NULL,
    -- 构建版本号（CFBundleVersion）
    build_number TEXT NOT NULL,
    -- 应用展示名称（CFBundleDisplayName / CFBundleName）
    label TEXT NOT NULL,
    -- Apple 开发者团队标识（TeamIdentifier）
    team_id TEXT NOT NULL DEFAULT '',
    -- 签名叶子证书 SHA-256 指纹
    cert_sha256 TEXT NOT NULL,
    -- 描述文件分发方式：development、ad-hoc 或 enterprise
    export_method TEXT NOT NULL,
    -- 描述文件内已登记测试设备台数（不保存设备 UDID）
    device_count INTEGER NOT NULL DEFAULT 0,
    -- 描述文件到期时间（UTC ISO）
    profile_expires_at TEXT NOT NULL DEFAULT '',
    -- 就绪时间（UTC ISO）
    ready_at TEXT NOT NULL,
    -- 移除时间（UTC ISO，空串表示仍在提供安装）
    removed_at TEXT NOT NULL DEFAULT ''
);
-- iOS 安装包上传暂存表：保存已通过断网签名校验、待随发布复测绑定的 IPA
CREATE TABLE IF NOT EXISTS ipa_uploads (
    -- 一次性暂存凭证
    token TEXT PRIMARY KEY,
    -- 所属项目编号
    project_id TEXT NOT NULL,
    -- 上传管理员用户 ID
    user_id INTEGER NOT NULL,
    -- 安装包字节大小
    size INTEGER NOT NULL,
    -- 安装包文件 SHA-256 摘要
    sha256 TEXT NOT NULL,
    -- 校验提取的应用 Bundle ID
    bundle_id TEXT NOT NULL,
    -- 显示版本号（CFBundleShortVersionString）
    version_name TEXT NOT NULL,
    -- 构建版本号（CFBundleVersion）
    build_number TEXT NOT NULL,
    -- 应用展示名称
    label TEXT NOT NULL,
    -- Apple 开发者团队标识
    team_id TEXT NOT NULL DEFAULT '',
    -- 签名叶子证书 SHA-256 指纹
    cert_sha256 TEXT NOT NULL,
    -- 描述文件分发方式：development、ad-hoc 或 enterprise
    export_method TEXT NOT NULL,
    -- 描述文件内已登记测试设备台数
    device_count INTEGER NOT NULL DEFAULT 0,
    -- 描述文件到期时间（UTC ISO）
    profile_expires_at TEXT NOT NULL DEFAULT '',
    -- 暂存创建时间（超过 24 小时自动清理）
    created_at TEXT NOT NULL
);
-- iOS 无线 OTA 安装短期令牌表：供 iPhone 系统 appstored 无 Cookie 拉取 manifest.plist 与 IPA
CREATE TABLE IF NOT EXISTS ipa_ota_tokens (
    -- 随机令牌 SHA-256 散列（不存明文）
    token_hash TEXT PRIMARY KEY,
    -- 绑定的运行编号（关联 runs.id）
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    -- 所属项目编号
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    -- 申请安装的登录用户 ID
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    -- 创建时间（UTC ISO）
    created_at TEXT NOT NULL,
    -- 过期时间（UTC ISO，有效期 5 分钟）
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ipa_ota_expiry ON ipa_ota_tokens(expires_at);
-- 移动端扫码直装短期令牌表：供手机免登录访问单端安装页、下载 APK 及 iOS 无线 OTA 拉取
"""
    + _install_tokens_table("install_tokens")
    + """CREATE INDEX IF NOT EXISTS install_tokens_expiry ON install_tokens(expires_at);
CREATE INDEX IF NOT EXISTS install_tokens_run ON install_tokens(run_id);
-- 成员企业微信绑定表：保存单聊 userid 与可读展示名（用户删除时级联清理）
CREATE TABLE IF NOT EXISTS user_wecom (
    -- 关联 users.id 的主键
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    -- 企业微信成员 ID（单聊 chat_id）
    wecom_userid TEXT NOT NULL DEFAULT '',
    -- 企业微信成员可读展示名
    wecom_name TEXT NOT NULL DEFAULT ''
);
-- 项目企业微信通知配置表：保存可选项目群与事件订阅（项目删除时级联清理）
CREATE TABLE IF NOT EXISTS project_notify (
    -- 关联 projects.id 的主键
    project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    -- 可选项目群会话 ID
    wecom_chatid TEXT NOT NULL DEFAULT '',
    -- 可选项目群展示名
    wecom_chat_name TEXT NOT NULL DEFAULT '',
    -- 项目级通知事件开关（JSON 数组，空串表示沿用默认全开）
    notify_events TEXT NOT NULL DEFAULT '',
    -- 当前群明确拒收后暂停，解除或变更绑定时清除
    group_rejected INTEGER NOT NULL DEFAULT 0 CHECK(group_rejected IN (0,1))
);
-- 企业微信通知派发队列：短写事务入队，后台异步调用 wecom-cli 发送
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY,
    -- 所属项目 ID（项目删除时级联清理）与 Bug 编号
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    number INTEGER NOT NULL,
    -- 触发事件代码（如 preview.qr_ready、bug.closed）
    event TEXT NOT NULL,
    -- 目标企业微信会话 ID（单聊 userid 或群 chat_id）
    chat_id TEXT NOT NULL,
    -- 入队时的会话 ID → 本地用户 ID（JSON 对象，0 表示项目群，空串表示旧记录无凭据）
    target_users TEXT NOT NULL DEFAULT '',
    -- 消息类型：markdown 文本或 image 图片
    msg_type TEXT NOT NULL CHECK(msg_type IN ('markdown','image')),
    -- Markdown 正文（≤20480 字节）或图片说明
    content TEXT NOT NULL DEFAULT '',
    -- 受管图片相对路径（仅允许指向数据根受管预览目录内的 qr.png）
    image_path TEXT NOT NULL DEFAULT '',
    -- 派发状态：queued 待发、sending 发送中、sent 已发、failed 失败
    status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','sending','sent','failed')),
    -- 已尝试发送次数、脱敏失败原因、创建时间、发送完成时间与下次重试时间
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    normal_failures INTEGER NOT NULL DEFAULT 0 CHECK(normal_failures >= 0),
    error TEXT NOT NULL DEFAULT '',
    failed_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    sent_at TEXT NOT NULL DEFAULT '',
    next_retry_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS notify_queue ON notifications(status, next_retry_at, id);
-- 企业邮箱通知派发队列：与企业微信通知同时机入队，后台异步调用 wecom-cli mail send 投递到成员企业邮箱
CREATE TABLE IF NOT EXISTS mail_notifications (
    id INTEGER PRIMARY KEY,
    -- 所属项目 ID（项目删除时级联清理）与 Bug 编号
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    number INTEGER NOT NULL,
    -- 触发事件代码（与 notifications.event 相同）
    event TEXT NOT NULL,
    -- 收件企业微信成员 userid（JSON 数组；责任人规则与企业微信单聊一致，不含项目群）
    recipients TEXT NOT NULL,
    -- 入队时的企业微信 userid → 本地用户 ID，逐人核对原绑定
    target_users TEXT NOT NULL DEFAULT '',
    -- 邮件主题与渲染好的 HTML 正文
    subject TEXT NOT NULL,
    html TEXT NOT NULL,
    -- 派发状态：queued 待发、sending 发送中、sent 已发、failed 失败
    status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','sending','sent','failed')),
    -- 已尝试发送次数、脱敏失败原因、创建时间、发送完成时间与下次重试时间
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    normal_failures INTEGER NOT NULL DEFAULT 0 CHECK(normal_failures >= 0),
    error TEXT NOT NULL DEFAULT '',
    failed_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    sent_at TEXT NOT NULL DEFAULT '',
    next_retry_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS mail_notify_queue ON mail_notifications(status, next_retry_at, id);
-- 企业微信扫码绑定临时会话表：记录基线快照与一次性 6 位验证码散列
CREATE TABLE IF NOT EXISTS wecom_binds (
    -- 绑定会话随机 ID
    id TEXT PRIMARY KEY,
    -- 发起绑定的 BugPilot 用户 ID（用户删除时级联清理）
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    -- 发起时机器人已有单聊会话时间戳快照（JSON 对象：chat_id -> last_msg_time）
    baseline TEXT NOT NULL DEFAULT '{}',
    -- 感应到的候选单聊 chat_id 与可读展示名
    candidate_chat_id TEXT NOT NULL DEFAULT '',
    candidate_name TEXT NOT NULL DEFAULT '',
    -- 一次性 6 位验证码 SHA-256 散列
    code_hash TEXT NOT NULL DEFAULT '',
    -- 状态：waiting 等待扫码发消息、code_sent 已发验证码待核验、verified 已绑定、expired 已过期
    status TEXT NOT NULL DEFAULT 'waiting' CHECK(status IN ('waiting','code_sent','verified','expired')),
    -- 验证码错误尝试次数
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    -- 创建时间与过期时间（UTC ISO）
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
-- 项目关联仓库的托管开发规范与工具链兜底表：仅由本机 CLI 写入，不侵入业务仓库（项目删除时级联清理）
CREATE TABLE IF NOT EXISTS repo_guides (
    -- 所属项目编号（关联 projects.id）
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    -- 关联仓库的规范化绝对路径（与 projects.repos[].path 对齐）
    repo_path TEXT NOT NULL,
    -- 托管开发规范 Markdown 正文（空串表示未配置托管规范）
    content TEXT NOT NULL DEFAULT '',
    -- 仓库缺少版本声明文件时的沙箱工具链兜底版本（JSON 对象，如 {"node":"18.20.8"}）
    toolchains TEXT NOT NULL DEFAULT '{}',
    -- 最后更新时间（UTC ISO）
    updated_at TEXT NOT NULL,
    PRIMARY KEY(project_id, repo_path)
);
"""
)


def _rebuild_table(
    conn: sqlite3.Connection, table: str, temp: str, create_temp: str
) -> None:
    """In-place table rebuild keeping IDs, rows, indexes and child FK references."""
    columns = ", ".join(
        f'"{row[1]}"' for row in conn.execute(f"PRAGMA table_info({table})")
    )
    indexes = [
        row[0]
        for row in conn.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",
            (table,),
        )
    ]
    conn.execute(create_temp)
    conn.execute(f"INSERT INTO {temp} ({columns}) SELECT {columns} FROM {table}")
    conn.execute(f"DROP TABLE {table}")
    conn.execute(f"ALTER TABLE {temp} RENAME TO {table}")
    for statement in indexes:
        conn.execute(statement)


def home() -> Path:
    configured = os.getenv("BUGPILOT_HOME")
    if configured:
        return Path(configured)
    from . import host

    return host.default_data_home()


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def maintenance() -> bool:
    return os.path.lexists(home() / ".upgrade.json")


def _check_version(conn: sqlite3.Connection, *, installing: bool = False) -> int:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if not 0 <= version <= SCHEMA_VERSION:
        raise ValueError("数据库版本不兼容，请使用匹配的 BugPilot 发行包")
    if not installing:
        if maintenance():
            raise ValueError("BugPilot 正在升级维护，请稍后重试")
        root = home()
        if (root / ".installed-by-bugpilot").exists() and (
            (root / "current").resolve() != RELEASE
            or version != SCHEMA_VERSION
            or setting(conn, "db_release") != RELEASE.name
            or setting(conn, "db_min_version") != SCHEMA_MIN_VERSION
            or tuple(map(int, __version__.split(".")))
            < tuple(map(int, SCHEMA_MIN_VERSION.split(".")))
        ):
            raise ValueError("当前程序与数据库版本不匹配，请使用安装器恢复")
    return version


_read_only = ContextVar("bugpilot_read_only", default=False)


def is_read_only() -> bool:
    return _read_only.get()


@contextmanager
def read_only() -> Iterator[None]:
    """Guard all database opens in a diagnostic command, including nested helpers."""
    token = _read_only.set(True)
    try:
        yield
    finally:
        _read_only.reset(token)


class _Connection(sqlite3.Connection):
    """File cleanup belongs to one transaction, even across FastAPI thread hops."""

    committed: list[Callable[[], None]]
    aborted: list[Callable[[], None]]


def on_commit(conn: sqlite3.Connection, callback: Callable[[], None]) -> None:
    if not isinstance(conn, _Connection) or not conn.in_transaction:
        raise RuntimeError("文件操作需要有效事务")
    conn.committed.append(callback)


def on_rollback(conn: sqlite3.Connection, callback: Callable[[], None]) -> None:
    if not isinstance(conn, _Connection) or not conn.in_transaction:
        raise RuntimeError("文件操作需要有效事务")
    conn.aborted.append(callback)


def unlink_owned(path: Path, expected: os.stat_result) -> None:
    """Never remove a replacement or turn a committed upload into a failed response."""
    try:
        if os.path.samestat(path.lstat(), expected):
            path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        logging.getLogger(__name__).warning("上传文件清理未完成，请检查数据目录权限")


def _cleanup(callbacks: Iterable[Callable[[], None]]) -> None:
    for callback in callbacks:
        try:
            callback()
        except OSError:
            # The database outcome is authoritative. Leave interrupted cleanup to recovery.
            logging.getLogger(__name__).warning(
                "事务文件清理未完成，请检查数据目录权限"
            )


@contextmanager
def connect(*, write: bool = False) -> Iterator[sqlite3.Connection]:
    if maintenance():
        raise ValueError("BugPilot 正在升级维护，请稍后重试")
    path = home() / "bugpilot.sqlite3"
    readonly = _read_only.get()
    if write and readonly:
        raise ValueError("只读检查不能写入数据库")
    conn = sqlite3.connect(
        path.absolute().as_uri() + "?mode=ro" if readonly else path,
        uri=readonly,
        timeout=10,
        isolation_level=None,
        check_same_thread=False,
        factory=_Connection,
    )
    conn.committed = []
    conn.aborted = []
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        _check_version(conn)
        try:
            yield conn
            conn.commit()
        except BaseException:
            # Clean up before close releases a writer's lock and row IDs can be reused.
            _cleanup(reversed(conn.aborted))
            raise
        else:
            _cleanup(conn.committed)
    finally:
        conn.close()


_PRIVATE_DIRS = ("wechat", "tools", "logs", "notify")


def validate_data_root(*, upgrading: bool = False) -> Path:
    """Validate existing paths without creating the data root or applying migrations."""
    root = home()
    if not upgrading and maintenance():
        raise ValueError("BugPilot 正在升级维护，请稍后重试")
    if root.is_symlink() or root.stat().st_uid != os.getuid():
        raise ValueError("数据目录必须归当前用户所有且不能是符号链接")
    if root.stat().st_mode & 0o077:
        raise ValueError(f"数据目录权限过宽，请设置为 0700：{root}")
    for name in (
        "attachments",
        "qr",
        *_PRIVATE_DIRS,
        "schema.lock",
        "worker.lock",
        "merge.lock",
        "notify.lock",
        "bugpilot.sqlite3",
        "bugpilot.sqlite3-shm",
        "bugpilot.sqlite3-wal",
        "bugpilot.sqlite3-journal",
    ):
        try:
            info = (root / name).lstat()
        except FileNotFoundError:
            continue
        if name in _PRIVATE_DIRS:
            safe = (
                stat.S_ISDIR(info.st_mode)
                and info.st_uid == os.getuid()
                and not info.st_mode & 0o077
            )
        elif name in {"attachments", "qr"}:
            safe = stat.S_ISDIR(info.st_mode)
        else:
            safe = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        if not safe:
            raise ValueError(f"拒绝使用异常的受管路径：{name}")
    return root


def setup(*, upgrade: Callable[[], None] | None = None) -> None:
    if _read_only.get():
        raise ValueError("只读检查不能初始化数据库")
    home().mkdir(mode=0o700, parents=True, exist_ok=True)
    root = validate_data_root(upgrading=bool(upgrade))
    for name in ("attachments", *_PRIVATE_DIRS):
        (root / name).mkdir(mode=0o700, exist_ok=True)
    # Both launch agents start together. WAL selection needs an exclusive first open.
    with (root / "schema.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = root / "bugpilot.sqlite3"
        fresh = not path.exists()
        # 邀请码保存在数据库中。主文件和由 SQLite 继承权限的日志仅供当前用户读取。
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
            ):
                raise ValueError("数据库必须是归当前用户所有的独立文件")
            if info.st_mode & 0o077:
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        # Explicit transaction control prevents executescript from committing an
        # incomplete migration. Closing on any error rolls back schema and data.
        conn = sqlite3.connect(path, timeout=10, autocommit=True)
        try:
            version = _check_version(conn, installing=fresh or bool(upgrade))
            if not upgrade:
                conn.execute("PRAGMA journal_mode=WAL")
            # Rebuilding referenced tables must not cascade into still-valid tokens.
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN IMMEDIATE")
            if upgrade:
                upgrade()
            elif maintenance():
                raise ValueError("BugPilot 正在升级维护，请稍后重试")
            conn.executescript(SCHEMA)
            if not any(
                row[1] == "failure"
                for row in conn.execute("PRAGMA table_info(merge_authorizations)")
            ):
                conn.execute(
                    "ALTER TABLE merge_authorizations ADD COLUMN failure TEXT NOT NULL DEFAULT ''"
                )
            # 旧队列只有地址，无法证明入队时的身份或群聊。保留已完成记录，取消其余派发。
            for table in ("notifications", "mail_notifications"):
                columns = {
                    row[1] for row in conn.execute(f"PRAGMA table_info({table})")
                }
                if "target_users" not in columns:
                    conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN target_users TEXT NOT NULL DEFAULT ''"
                    )
                    conn.execute(
                        f"DELETE FROM {table} WHERE status IN ('queued','sending')"
                    )
                # 旧 attempts 混有权限与频控退避，不能据此扣减普通重试次数。
                if "normal_failures" not in columns:
                    conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN normal_failures INTEGER "
                        "NOT NULL DEFAULT 0 CHECK(normal_failures >= 0)"
                    )
                if "failed_at" not in columns:
                    conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN failed_at TEXT NOT NULL DEFAULT ''"
                    )
            if "group_rejected" not in {
                row[1] for row in conn.execute("PRAGMA table_info(project_notify)")
            }:
                conn.execute(
                    "ALTER TABLE project_notify ADD COLUMN group_rejected INTEGER "
                    "NOT NULL DEFAULT 0 CHECK(group_rejected IN (0,1))"
                )
            # 旧库升级：users.code 存明文邀请码以便管理员随时查看；旧数据无法恢复，留空待重置。
            columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
            if "code" not in columns:
                conn.execute(
                    "ALTER TABLE users ADD COLUMN code TEXT NOT NULL DEFAULT ''"
                )
            # 旧库升级：早期每次邀请都新建身份，同一位成员按多个项目邀请后会留下多份同邮箱身份。
            # 并到最早的一份上，项目授权、企业微信绑定与提报历史一并归过去，其余邀请码作废。
            if conn.execute(
                "SELECT 1 FROM users WHERE admin=0 AND email!='' "
                "GROUP BY email HAVING count(*)>1 LIMIT 1"
            ).fetchone():
                merge_identities(conn)
            # 旧库升级：projects.auto_merge 表示确认后自动合入本地基线；新增时
            # BugPilot 自身项目设为 1，保持它原有的“预览确认后合入”行为，其余默认关闭。
            columns = {row[1] for row in conn.execute("PRAGMA table_info(projects)")}
            if "auto_merge" not in columns:
                from .preview import is_bugpilot_source

                conn.execute(
                    "ALTER TABLE projects ADD COLUMN auto_merge INTEGER NOT NULL DEFAULT 0"
                )
                for pid, raw in conn.execute(
                    "SELECT id, repos FROM projects"
                ).fetchall():
                    try:
                        repos = json.loads(raw)
                    except ValueError:
                        continue
                    if len(repos) == 1 and is_bugpilot_source(
                        Path(repos[0].get("path", ""))
                    ):
                        conn.execute(
                            "UPDATE projects SET auto_merge=1 WHERE id=?", (pid,)
                        )
            # 旧库升级：projects.main_branch 记录管理员选择的主分支；已有项目一律视为未选择，
            # 登记的主分支按新的默认顺序重算，任一仓库读不到的项目保持原登记。
            columns = {row[1] for row in conn.execute("PRAGMA table_info(projects)")}
            if "main_branch" not in columns:
                from . import projects

                conn.execute(
                    "ALTER TABLE projects ADD COLUMN main_branch TEXT NOT NULL DEFAULT ''"
                )
                for pid, raw in conn.execute(
                    "SELECT id, repos FROM projects"
                ).fetchall():
                    try:
                        repos = json.loads(raw)
                        for repo in repos:
                            repo.update(projects.apply_main_branch([repo], "")[0])
                    except (OSError, ValueError, KeyError, TypeError, AttributeError):
                        continue
                    conn.execute(
                        "UPDATE projects SET repos=? WHERE id=?",
                        (json.dumps(repos, ensure_ascii=False), pid),
                    )
            # 旧库升级：构建配方三列与监听路径（登记命令之前登记的行一律视为尚未登记构建命令）。
            build_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(build_configs)")
            }
            for name, default in (
                ("command", "''"),
                ("restore", "'[]'"),
                ("apk", "'[]'"),
                ("watch", "'[]'"),
            ):
                if name not in build_columns:
                    conn.execute(
                        f"ALTER TABLE build_configs ADD COLUMN {name} TEXT NOT NULL DEFAULT {default}"
                    )
            # 旧库升级：微信预览补充工程子目录、挂回路径、编译网络策略与监听路径列。
            wechat_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(wechat_configs)")
            }
            for name, spec in (
                ("project_dir", "TEXT NOT NULL DEFAULT ''"),
                ("restore", "TEXT NOT NULL DEFAULT '[]'"),
                (
                    "build_network",
                    "TEXT NOT NULL DEFAULT 'none' CHECK(build_network IN ('none','https'))",
                ),
                ("watch", "TEXT NOT NULL DEFAULT '[]'"),
            ):
                if name not in wechat_cols:
                    conn.execute(f"ALTER TABLE wechat_configs ADD COLUMN {name} {spec}")
            # 旧库升级：移除微信预览同 AppID 单就绪槽位唯一索引，补齐 robot 池与运行级 robot 字段。
            has_slot_index = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name='wechat_ready_slot'"
                ).fetchone()
            )
            has_slot_rows = bool(
                conn.execute(
                    "SELECT 1 FROM wechat_runs WHERE ready_slot=1 LIMIT 1"
                ).fetchone()
            )
            cfg_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(wechat_configs)")
            }
            run_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(wechat_runs)")
            }
            if "qr_refresh_member_id" not in run_cols:
                conn.execute(
                    "ALTER TABLE wechat_runs ADD COLUMN qr_refresh_member_id INTEGER"
                )
            if (
                has_slot_index
                or has_slot_rows
                or "robots" not in cfg_cols
                or "robot" not in run_cols
            ):
                conn.execute("DROP INDEX IF EXISTS wechat_ready_slot")
                conn.execute("UPDATE wechat_runs SET ready_slot=0 WHERE ready_slot=1")
                if "robots" not in cfg_cols:
                    conn.execute(
                        "ALTER TABLE wechat_configs ADD COLUMN robots TEXT NOT NULL DEFAULT ''"
                    )
                    conn.execute(
                        "UPDATE wechat_configs SET robots="
                        "CASE WHEN robot=30 THEN '1-30' ELSE CAST(robot AS TEXT) END "
                        "WHERE robots=''"
                    )
                if "robot" not in run_cols:
                    conn.execute(
                        "ALTER TABLE wechat_runs ADD COLUMN robot INTEGER NOT NULL DEFAULT 0 "
                        "CHECK(robot BETWEEN 0 AND 30)"
                    )
            # 旧库升级：runs.number 允许为空表示项目主分支预览（wechat/build/preview），
            # install_tokens.number 同步允许为空。原地事务重建并保留编号、全部数据、
            # 原有索引与外键引用；重复启动不重复迁移。
            runs_ddl = (
                conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='runs'"
                ).fetchone()
                or ("",)
            )[0] or ""
            rebuild = [
                (table, schema)
                for table, schema in (
                    ("runs", _runs_table),
                    ("install_tokens", _install_tokens_table),
                )
                if any(
                    col[1] == "number" and col[3]
                    for col in conn.execute(f"PRAGMA table_info({table})")
                )
                or (
                    table == "runs"
                    and "stage IN ('wechat','build','preview')" not in runs_ddl
                )
            ]
            for table, schema in rebuild:
                temp = f"{table}_new"
                _rebuild_table(conn, table, temp, schema(temp, if_not_exists=False))
            for table, _ in rebuild:
                issues = conn.execute(f"PRAGMA foreign_key_check({table})").fetchall()
                if issues:
                    raise sqlite3.IntegrityError(
                        f"{table} 有 {len(issues)} 处无效关联，请检查旧库；项目预览升级已回滚"
                    )
            # 旧库升级：将 runs 唯一运行槽拆分为修复（serial_worker）与合入（serial_merge），
            # 使本地基线合入不再被耗时 AI 修复阻塞，同时各自保持全局串行。
            serial_sql = (
                conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND name='serial_worker'"
                ).fetchone()
                or ("",)
            )[0] or ""
            if "stage!='merge'" not in serial_sql:
                conn.execute("DROP INDEX IF EXISTS serial_worker")
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS serial_worker ON runs(result) "
                    "WHERE result='running' AND stage!='merge'"
                )
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS serial_merge ON runs(result) "
                    "WHERE result='running' AND stage='merge'"
                )
            columns = {row[1] for row in conn.execute("PRAGMA table_info(bugs)")}
            if "updated_at" not in columns:
                conn.execute(
                    "ALTER TABLE bugs ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''"
                )
                if "created_at" in columns:
                    conn.execute("UPDATE bugs SET updated_at=coalesce(created_at,'')")
            # Rebuilds of legacy runs tables remove their secondary indexes.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS project_bugs ON bugs(project_id,updated_at DESC,number DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS recent_bugs ON bugs(updated_at DESC,number DESC,project_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS project_runs ON runs(project_id,id DESC)"
            )
            if version == 0:
                # 旧进程可能已经在等待合入锁。升级提交时先摘掉缺少授权的旧任务，
                # 避免进程恢复后根据旧文案或当时的项目设置执行。
                reason = (
                    "升级前的合入缺少可核对的授权，已停止自动重试，请人工核对修复分支"
                )
                stopped = conn.execute(
                    "UPDATE runs SET result='manual',error=?,finished_at=? WHERE stage='merge' "
                    "AND result IN ('queued','waiting') AND NOT EXISTS "
                    "(SELECT 1 FROM merge_authorizations a WHERE a.run_id=runs.id) "
                    "RETURNING project_id,number,branch",
                    (reason, now()),
                ).fetchall()
                for pid, number, branch in stopped:
                    event(conn, pid, number, "merge", "BugPilot", f"{reason} {branch}")
            if version != SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if (fresh or upgrade) and RELEASE.parent == root / "versions":
                save_setting(conn, "db_release", RELEASE.name)
                save_setting(conn, "db_min_version", SCHEMA_MIN_VERSION)
            if upgrade and (
                conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                or conn.execute("PRAGMA foreign_key_check").fetchone()
            ):
                raise sqlite3.IntegrityError("升级后的数据库校验失败")
            conn.execute("COMMIT")
            if upgrade:
                conn.execute("PRAGMA journal_mode=WAL")
        finally:
            conn.close()


def merge_identities(conn: sqlite3.Connection) -> int:
    """把同邮箱的重复成员身份并到最早的一份上；返回并掉的身份数。"""
    merged = 0
    groups = conn.execute(
        "SELECT email, min(id) FROM users WHERE admin=0 AND email!='' "
        "GROUP BY email HAVING count(*)>1"
    ).fetchall()
    for email, keep in groups:
        dupes = [
            row[0]
            for row in conn.execute(
                "SELECT id FROM users WHERE admin=0 AND email=? AND id!=?",
                (email, keep),
            )
        ]
        marks = ",".join("?" * len(dupes))
        # 必须在合并授权之前判断旧令牌。合并后的项目并集不能恢复已撤销的链接。
        prune_install_tokens(conn, keep)
        conn.execute(
            f"INSERT OR IGNORE INTO members(project_id,user_id) "
            f"SELECT project_id,? FROM members WHERE user_id IN ({marks})",
            (keep, *dupes),
        )
        conn.execute(
            f"UPDATE bugs SET reporter_id=? WHERE reporter_id IN ({marks})",
            (keep, *dupes),
        )
        # 企业微信绑定只留一份：保留的身份尚未绑定时，沿用被并身份已有的绑定。
        binding = conn.execute(
            f"SELECT wecom_userid, wecom_name FROM user_wecom "
            f"WHERE wecom_userid!='' AND user_id IN ({marks}) ORDER BY user_id LIMIT 1",
            dupes,
        ).fetchone()
        if (
            binding
            and not conn.execute(
                "SELECT 1 FROM user_wecom WHERE user_id=? AND wecom_userid!=''", (keep,)
            ).fetchone()
        ):
            conn.execute(
                "INSERT OR REPLACE INTO user_wecom(user_id,wecom_userid,wecom_name) "
                "VALUES(?,?,?)",
                (keep, binding[0], binding[1]),
            )
        # 迁移连接未开启外键级联，逐表清理。
        for table in (
            "sessions",
            "members",
            "user_wecom",
            "wecom_binds",
            "install_tokens",
            "ipa_ota_tokens",
        ):
            conn.execute(f"DELETE FROM {table} WHERE user_id IN ({marks})", dupes)
        conn.execute(f"DELETE FROM users WHERE id IN ({marks})", dupes)
        merged += len(dupes)
    return merged


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def has_admin() -> bool:
    with connect() as conn:
        return (
            conn.execute("SELECT 1 FROM users WHERE admin=1 LIMIT 1").fetchone()
            is not None
        )


def admin_code(*, rotate: bool = False) -> str:
    code = secrets.token_urlsafe(24)
    with connect(write=True) as conn:
        row = conn.execute("SELECT id FROM users WHERE admin=1").fetchone()
        if row:
            if not rotate:
                raise ValueError(
                    "管理员已存在，请用 bugpilot admin 查看，换码须在交互终端确认"
                )
            conn.execute(
                "UPDATE users SET code_hash=?, code=? WHERE id=?",
                (digest(code), code, row[0]),
            )
            conn.execute("DELETE FROM sessions WHERE user_id=?", (row[0],))
        else:
            conn.execute(
                "INSERT INTO users(name,admin,code_hash,code) VALUES('管理员',1,?,?)",
                (digest(code), code),
            )
    return code


def admin_initialized() -> bool:
    """Only return whether an administrator code is available for local display."""
    with connect() as conn:
        row = conn.execute(
            "SELECT length(code)>0 FROM users WHERE admin=1 ORDER BY id LIMIT 1"
        ).fetchone()
    return bool(row and row[0])


def admin_identity() -> tuple[str, str]:
    """返回管理员的（名字, 邀请码）；码为空表示旧数据，需运行 admin-code 重新生成。"""
    with connect() as conn:
        row = conn.execute(
            "SELECT name, code FROM users WHERE admin=1 ORDER BY id LIMIT 1"
        ).fetchone()
    return (row["name"], row["code"]) if row else ("管理员", "")


# 两种免登安装链接都以签发人当前的项目授权为准。t 是令牌表的别名。
INSTALL_GRANT = """EXISTS (
    SELECT 1 FROM users u WHERE u.id=t.user_id AND (
        u.admin=1 OR EXISTS (
            SELECT 1 FROM members m WHERE m.user_id=u.id AND m.project_id=t.project_id
        )
    )
)"""


def prune_install_tokens(conn: sqlite3.Connection, uid: int) -> None:
    """撤权后、再次授权前清除失效令牌，防止历史链接在重新邀请时复活。"""
    for table in ("install_tokens", "ipa_ota_tokens"):
        conn.execute(
            f"DELETE FROM {table} AS t WHERE t.user_id=? AND NOT {INSTALL_GRANT}",
            (uid,),
        )


def setting(conn: sqlite3.Connection, key: str) -> str:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else ""


def save_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, value))


def cloud(conn: sqlite3.Connection) -> Cloudflare | None:
    value = setting(conn, "cloudflare")
    return Cloudflare.model_validate_json(value) if value else None


def active_lan_domain() -> str:
    """Return the active custom LAN domain hostname if its real certificate is ready."""
    from . import domain

    return domain.active_hostname()


def lan_host() -> str:
    return (
        active_lan_domain()
        or os.getenv("BUGPILOT_LAN_HOST")
        or socket.gethostname().split(".")[0] + ".local"
    )


def lan_ip() -> str:
    # Only source runs lack the installer's Caddy binding. Empty means loopback only.
    binding = os.getenv("BUGPILOT_LAN_IP")
    if binding is None:
        try:
            addresses = socket.gethostbyname_ex(socket.gethostname())[2]
        except OSError:
            return ""
    else:
        addresses = [binding]
    for address in addresses:
        try:
            ip = ipaddress.IPv4Address(address)
        except ipaddress.AddressValueError:
            continue
        if any(ip in network for network in PRIVATE_LAN):
            return address
    return ""


def _port(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 必须是 1–65535 之间的端口") from exc
    if not 1 <= value <= 65535:
        raise ValueError(f"{name} 必须是 1–65535 之间的端口")
    return value


def lan_port() -> int:
    return _port("BUGPILOT_LAN_PORT", 8443)


def api_port() -> int:
    return _port("BUGPILOT_API_PORT", 18761)


def external_port() -> int:
    return _port("BUGPILOT_EXTERNAL_PORT", 18762)


def lan_url() -> str:
    configured = os.getenv("BUGPILOT_LAN_URL", "").strip()
    if configured:
        return configured.rstrip("/")
    ip = lan_ip()
    custom = active_lan_domain() if ip else ""
    return f"https://{custom or ip or '127.0.0.1'}:{lan_port()}"


def lan_cert_url() -> str:
    return f"{lan_url()}/cert"


def project(
    conn: sqlite3.Connection, row: sqlite3.Row, *, admin: bool = True
) -> Project:
    from .project_views import project as assemble

    return assemble(conn, row, admin=admin)


def merge_repair(conn: sqlite3.Connection, pid: str, number: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM merge_repairs WHERE project_id=? AND number=?", (pid, number)
    ).fetchone()


def run_view(row: sqlite3.Row) -> Run:
    fields = dict(row)
    for key in ("tests", "commits"):
        fields[key] = json.loads(fields[key])
    # 微信与构建运行标出所属的端；`platform` 来自 build_runs 的联接，其余运行没有。
    joined = fields.pop("platform", "")
    fields["platform"] = {
        "wechat": "wechat",
        "build": joined,
    }.get(fields["stage"], "")
    # `apk` / `ipa` 同样来自与安装包表的联接；没有联接的查询一律当作没有安装包。
    fields["apk"] = bool(fields.pop("apk", 0))
    fields["ipa"] = bool(fields.pop("ipa", 0))
    return Run.model_validate(fields)


def event(
    conn: sqlite3.Connection,
    pid: str,
    number: int,
    kind: str,
    actor: str,
    text: str,
    attachment_id: int | None = None,
) -> None:
    stamp = now()
    conn.execute(
        "INSERT INTO events(project_id,number,kind,actor,text,created_at,attachment_id) "
        "VALUES(?,?,?,?,?,?,?)",
        (pid, number, kind, actor, text, stamp, attachment_id),
    )
    conn.execute(
        "UPDATE bugs SET updated_at=? WHERE project_id=? AND number=?",
        (stamp, pid, number),
    )
