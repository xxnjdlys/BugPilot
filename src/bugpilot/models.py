from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, StringConstraints

Access = Literal["lan", "both"]
Status = Literal["pending", "fixing", "modified", "retest", "closed", "more", "manual"]
StatusFilter = Literal["", "open", Status]
# 构建预览的端：微信、Android 与 iOS；项目主分支预览另含网页静态预览（static）
Platform = Literal["wechat", "android", "ios"]
ProjectPlatform = Literal["static", "wechat", "android", "ios"]
Text = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12000)
]
Short = Annotated[str, StringConstraints(strip_whitespace=True, max_length=160)]
Email = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, max_length=254, pattern=r"^$|^[^\s@]+@[^\s@]+\.[^\s@]+$"
    ),
]
WecomId = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, max_length=256, pattern=r"^$|^[A-Za-z0-9._-]+$"
    ),
]
WecomName = Annotated[str, StringConstraints(strip_whitespace=True, max_length=128)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Login(Input):
    code: str = Field(min_length=1, max_length=128)


class Invite(Input):
    name: str = Field(min_length=1, max_length=64)
    email: Email = ""
    wecom_userid: WecomId = ""
    wecom_name: WecomName = ""


class InviteResult(BaseModel):
    code: str
    access_sync: Literal["synced", "failed", "manual"] | None = None


class User(BaseModel):
    id: int
    name: str
    email: str
    admin: bool
    preview: bool = False
    entry: Literal["lan", "external"] = "lan"
    wecom_userid: str = ""
    wecom_name: str = ""


class ProfileUpdate(Input):
    name: str = Field(min_length=1, max_length=64)


class MemberNotifyUpdate(Input):
    wecom_userid: WecomId = ""
    wecom_name: WecomName = ""


class TeamInvite(Input):
    name: str = Field(min_length=1, max_length=64)
    email: Email = ""
    projects: list[str] = Field(min_length=1)


class TeamGrants(Input):
    projects: list[str]


class TeamMember(User):
    projects: list[str]


class Repo(BaseModel):
    path: str
    name: str
    stack: str
    branch: str
    checks: list[str]
    blockers: list[str]
    managers: list[str]
    guides: list[str]
    guide_dir: str | None = None
    # "agent": BugPilot cannot verify here; the Agent repairs and verifies itself.
    verify: Literal["checks", "agent"] = "checks"
    unverified: list[str] = []


class WechatProject(BaseModel):
    # 只对管理员返回：脚本、产物路径与 AppID 只能经 CLI 登记，网页不能填写。
    configured: bool = False
    enabled: bool = False
    auto_preview: bool = False
    test_script: str = ""
    test_dist: str = ""
    test_appid: str = ""
    prod_script: str = ""
    prod_dist: str = ""
    prod_appid: str = ""
    robot: int = 30
    robots: str = "1-30"
    node_fallback: str = ""
    # 小程序 npm 工程相对仓库根的子目录，空串表示仓库根
    project_dir: str = ""
    # 挂回快照的仓库内被忽略路径与编译网络策略
    restore: list[str] = []
    build_network: Literal["none", "https"] = "none"
    # 自动出码触发监听路径前缀列表；空列表表示不过滤
    watch: list[str] = []
    # 占位出码模式不联网、不加载 miniprogram-ci，因此不需要工具和私钥。
    placeholder: bool = False
    tool_ready: bool = False
    key_ready: bool = False
    # 仓库声明了 Node 版本，或已登记兜底版本
    node_ready: bool = False
    single_repo: bool = False
    reasons: list[str] = []


class AndroidProject(BaseModel):
    # 只对管理员返回：包名与签名证书指纹只能经 CLI 登记，网页只能切换开关。
    configured: bool = False
    enabled: bool = False
    auto_build: bool = False
    package_name: str = ""
    # 已用命令行登记构建命令：没有它只能附上上传的安装包，不能构建
    build_ready: bool = False
    restore: list[str] = []
    watch: list[str] = []
    single_repo: bool = False
    reasons: list[str] = []


class IosProject(BaseModel):
    # 只对管理员返回：Bundle ID 与签名证书指纹只能经 CLI 登记，网页只能切换开关。
    configured: bool = False
    enabled: bool = False
    auto_build: bool = False
    bundle_id: str = ""
    build_ready: bool = False
    restore: list[str] = []
    watch: list[str] = []
    single_repo: bool = False
    reasons: list[str] = []


class StaticPreviewProject(BaseModel):
    # 只对管理员返回：构建配方只能经 CLI 登记，网页只能切换启用与自动构建开关。
    configured: bool = False
    enabled: bool = False
    auto_preview: bool = False
    mode: str = ""
    dir: str = "."
    script: str = ""
    dist: str = ""
    access: Literal["loopback", "lan"] = "loopback"
    spa: bool = True
    install_network: str = ""
    build_network: str = ""
    watch: list[str] = []
    single_repo: bool = False
    reasons: list[str] = []


class Project(BaseModel):
    id: str
    name: str
    access: Access
    enabled: bool
    blockers: list[str]
    unverified: list[str] = []
    repos: list[Repo]
    counts: dict[str, int]
    url: str
    lan_url: str | None = None
    auto_merge: bool = False
    # 管理员选择的主分支（修复起点与合入目标）；空串表示按默认顺序解析。非管理员为空串
    main_branch: str = ""
    # 非管理员为 None，与 repos 脱敏一致
    wechat: WechatProject | None = None
    android: AndroidProject | None = None
    ios: IosProject | None = None
    static_preview: StaticPreviewProject | None = None
    # 单仓库项目的技术栈匹配预览端推荐列表（仅管理员返回，如 ['android', 'ios'] 或 ['static']）
    recommended_previews: list[Literal["wechat", "android", "ios", "static"]] = Field(
        default_factory=list
    )
    # 企业微信项目群抄送与项目级事件开关（非管理员为空/None）
    wecom_chatid: str = ""
    wecom_chat_name: str = ""
    notify_events: list[str] | None = None


class MainBranch(BaseModel):
    # 主仓库可选的本地分支（git branch 顺序，不含 bugpilot/*）与默认解析结果
    branches: list[str]
    default: str


class Settings(Input):
    # 项目名称/别名；空串表示恢复为主仓库目录名
    name: str | None = Field(default=None, max_length=100)
    enabled: bool | None = None
    access: Access | None = None
    auto_merge: bool | None = None
    # 空串恢复为按默认顺序解析
    main_branch: str | None = Field(default=None, max_length=255)
    repo_paths: list[str] | None = Field(default=None, min_length=1, max_length=20)
    model_data_paths: list[str] | None = Field(default=None, max_length=20)
    shared_repos: dict[str, list[str]] | None = Field(default=None, max_length=20)
    wechat_enabled: bool | None = None
    wechat_auto_preview: bool | None = None
    wechat_expected_placeholder: bool | None = None
    android_enabled: bool | None = None
    android_auto_build: bool | None = None
    ios_enabled: bool | None = None
    ios_auto_build: bool | None = None
    static_preview_enabled: bool | None = None
    static_preview_auto_preview: bool | None = None
    wecom_chatid: WecomId | None = None
    wecom_chat_name: WecomName | None = None
    notify_events: list[str] | None = None


class WecomUser(BaseModel):
    userid: str
    name: str
    alias: str = ""
    departments: list[str] = []
    email: str = ""


class WecomSession(BaseModel):
    chat_id: str
    chat_name: str
    chat_type: str = ""
    last_msg_time: str = ""


class NotifyEventOption(BaseModel):
    code: str
    label: str
    default_target: str


class NotifyStatus(BaseModel):
    enabled: bool
    cli_ready: bool
    cli_version: str = ""
    auth_ready: bool = False
    auth_detail: str = ""
    bot_qr_ready: bool = False
    admin_wecom_userid: str = ""
    admin_wecom_name: str = ""
    events: list[NotifyEventOption] = []
    queued: int = 0
    sent_24h: int = 0
    failed_24h: int = 0
    last_attempt_at: str = ""
    last_success_at: str = ""
    last_failure_at: str = ""
    last_error: str = ""
    next_retry_at: str = ""
    cooldown_reason: str = ""
    group_warning: str = ""
    mail_enabled: bool = False
    mail_queued: int = 0
    mail_sent_24h: int = 0
    mail_failed_24h: int = 0
    mail_last_attempt_at: str = ""
    mail_last_success_at: str = ""
    mail_last_failure_at: str = ""
    mail_last_error: str = ""
    mail_next_retry_at: str = ""
    mail_cooldown_reason: str = ""


class NotifyUpdate(Input):
    enabled: bool | None = None
    admin_wecom_userid: WecomId | None = None
    admin_wecom_name: WecomName | None = None
    mail_enabled: bool | None = None


class NotifyTestRequest(Input):
    chat_id: WecomId = Field(min_length=1)
    label: WecomName = ""


class NotifyTestResult(BaseModel):
    ok: bool
    detail: str = ""


class MeWecomStatus(BaseModel):
    notify_enabled: bool
    cli_ready: bool
    bound: bool
    wecom_name: str = ""
    bot_qr_ready: bool = False


class WecomBindStart(BaseModel):
    bind_id: str
    expires_at: str
    bot_qr_ready: bool = False


class WecomBindPoll(BaseModel):
    status: Literal["waiting", "code_sent", "verified", "expired"]
    candidate_name: str = ""
    detail: str = ""


class WecomBindVerify(Input):
    code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")


class WecomBindResult(BaseModel):
    bound: bool
    wecom_name: str = ""
    detail: str = ""


ScanMinutes = Annotated[int, Field(strict=True, ge=1, le=1440)]
ThinkingLevel = Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"]
RepairTimeoutMinutes = Annotated[int, Field(strict=True, ge=5, le=30)]


class AgentConfig(Input):
    active: str
    favorites: list[str]
    interval_minutes: ScanMinutes
    thinking_level: ThinkingLevel = "medium"
    timeout_minutes: RepairTimeoutMinutes = 15


class AgentUpdate(Input):
    active: str | None = None
    description_model: str | None = None
    favorites: list[str] | None = None
    interval_minutes: ScanMinutes | None = None
    thinking_level: ThinkingLevel | None = None
    timeout_minutes: RepairTimeoutMinutes | None = None


class AgentOption(BaseModel):
    id: str
    cli: str
    provider: str
    model: str
    images: bool
    thinking: bool = False
    thinking_levels: list[ThinkingLevel] = Field(default_factory=lambda: ["off"])
    # Pi reports the provider as ready; no credential ever reaches BugPilot.
    ready: bool


class AgentSettings(AgentConfig):
    description_model: str
    options: list[AgentOption]
    next_scan_at: str


class ScanSchedule(BaseModel):
    next_scan_at: str
    server_time: str
    running: bool = False


class DescriptionRequest(Input):
    description: Text
    # Check the recipient shown before the click, never select a provider from the request.
    provider: str = Field(min_length=1)


class DescriptionChoice(Input):
    label: str = Field(min_length=1, max_length=24)
    text: str = Field(min_length=1, max_length=160)


class DescriptionQuestion(Input):
    text: str = Field(min_length=1, max_length=160)
    choices: list[DescriptionChoice] = Field(min_length=2, max_length=3)


class DescriptionDraft(Input):
    description: Text
    question: DescriptionQuestion | None = None
    needs_details: bool = False


class Submission(Input):
    description: Text
    priority: Literal[0, 1, 2, 3] = 2
    module: Short = ""
    device: Short = ""
    version: Short = ""
    steps: str = Field(default="", max_length=12000)
    expected: str = Field(default="", max_length=12000)


class Bug(Submission):
    priority: Literal[0, 1, 2, 3]
    module: str
    device: str
    version: str
    steps: str
    expected: str
    project_id: str
    number: int
    status: Status
    reporter_id: int
    reporter: str
    created_at: str
    updated_at: str
    test_version: str


MergeHint = Literal["manual", "waiting", "manually_merged"]
PreviewHintState = Literal["failed", "queued", "starting", "building", "uploading"]
PreviewHintChannel = Literal["preview", "wechat", "android", "ios", "multi"]


class PreviewHint(BaseModel):
    state: PreviewHintState
    channel: PreviewHintChannel
    count: int = Field(default=1, ge=1)


class BugListItem(Bug):
    merge_hint: MergeHint | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    preview_hint: PreviewHint | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class BugPage(BaseModel):
    bugs: list[BugListItem]
    total: int
    available: int
    reporters: dict[int, str]
    next_cursor: str = ""


class Comment(Input):
    text: Text


WechatTarget = Literal["test", "prod"]


class Transition(Input):
    action: Literal[
        "release",
        "close",
        "cancel_merge",
        "resolve_conflict",
        "reopen",
        "retry",
        "approve_repair",
        "manual",
        "more",
        "start_preview",
        "stop_preview",
        "refresh_qr",
    ]
    version: Short = ""
    text: str = Field(default="", max_length=12000)
    expected_run_id: int | None = Field(default=None, strict=True, gt=0)
    expected_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    # 只用于微信预览的 start_preview；初始生成缺省为测试构建。
    target: WechatTarget | None = None
    # 生成、停止与重新出码所作用的端；Web/static 单槽可用时省略表示单槽，
    # 否则只登记了一个端时可以省略。
    platform: Platform | None = None
    # 只用于 release：发布复测时附带的安装包，值为上传接口返回的凭证。
    apk: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,64}$")
    ipa: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,64}$")
    # 仅管理员执行 close 时可用：是否把单仓库唯一修复提交排入本地主分支合入队列；
    # 省略或为 False 时默认不合入；普通成员不允许传入此字段。
    merge: bool | None = Field(default=None, strict=True)


class Event(BaseModel):
    id: int
    kind: str
    actor: str
    text: str
    created_at: str
    attachment_id: int | None


class ManualRun(BaseModel):
    queued: bool


class Run(BaseModel):
    id: int
    project_id: str
    # 主分支预览属于项目，不占用问题编号。
    number: int | None
    stage: str
    result: str
    # 分页运行记录的当前合入状态，保留原始 result 和 error。
    merge_hint: Literal["manually_merged"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    started_at: str
    finished_at: str
    analysis: str
    summary: str
    tests: list[str]
    commits: list[str]
    error: str
    branch: str
    # 微信、Android 或 iOS；其余运行为空串
    platform: str = ""
    # 这次发布是否附着安装包
    apk: bool = False
    ipa: bool = False


class RunPage(BaseModel):
    runs: list[Run]
    total: int
    running_count: int
    next_before: int | None


class WechatPreview(BaseModel):
    # 当前（最新一次）微信预览运行的明细；没有运行时各字段为默认值。
    target: WechatTarget = "test"
    # 已登记的构建目标：测试必有，正式需 CLI 登记
    targets: list[WechatTarget] = ["test"]
    origin: Literal["auto", "manual"] = "manual"
    appid: str = ""
    qr_url: str = ""
    qr_generated_at: str = ""
    qr_refresh_requested_at: str = ""
    qr_count: int = 0
    qr_refreshing: bool = False
    qr_error: str = ""
    auto_preview: bool = False
    # 本次预览实际使用的 CI 机器人编号（1–30，未分配或历史记录为 0）
    robot: int = 0
    # 数据根的占位出码标记：二维码未上传微信，不可扫码
    placeholder: bool = False
    # 仅提示界面：测试构建提报人或管理员可刷新，正式构建仅管理员；服务端另行校验
    can_refresh: bool = False


BuildStatus = Literal[
    "idle", "queued", "building", "uploading", "ready", "failed", "stopped"
]


class AndroidPreview(BaseModel):
    # 构建走到哪一步：install、compile 或 pack；失败时停在出错的那一步
    step: str = ""
    # BugPilot 构建，或管理员在发布复测时上传
    source: Literal["build", "upload"] = "build"
    origin: Literal["auto", "manual"] = "manual"
    label: str = ""
    version_name: str = ""
    version_code: int = 0
    # 安装包的字节数与 SHA-256
    size: int = 0
    sha256: str = ""
    package_name: str = ""
    # 签名证书的 SHA-256 指纹，与登记值核对过
    cert_sha256: str = ""
    ready_at: str = ""
    # 仅就绪时有值：会话鉴权的下载与指向下载页的二维码
    download_url: str = ""
    qr_url: str = ""


IosExportMethod = Literal["development", "ad-hoc", "enterprise"]


class IosPreview(BaseModel):
    # 构建走到哪一步：install、compile 或 export；失败时停在出错的那一步
    step: str = ""
    source: Literal["build", "upload"] = "build"
    origin: Literal["auto", "manual"] = "manual"
    label: str = ""
    version_name: str = ""
    build_number: str = ""
    size: int = 0
    sha256: str = ""
    bundle_id: str = ""
    team_id: str = ""
    cert_sha256: str = ""
    export_method: IosExportMethod = "development"
    device_count: int = 0
    profile_expires_at: str = ""
    ready_at: str = ""
    download_url: str = ""
    qr_url: str = ""


class ApkUpload(BaseModel):
    """一份已通过校验、等待随发布复测一起附上的安装包。"""

    token: str
    package_name: str
    version_name: str
    version_code: int
    label: str
    size: int
    sha256: str


class IpaUpload(BaseModel):
    """一份已通过校验、等待随发布复测一起附上的 iOS 安装包。"""

    token: str
    bundle_id: str
    version_name: str
    build_number: str
    label: str
    team_id: str = ""
    export_method: IosExportMethod
    device_count: int = 0
    profile_expires_at: str = ""
    size: int
    sha256: str


class IpaOtaLink(BaseModel):
    """供 iPhone Safari 唤起无线 OTA 安装的短期签名链接。"""

    install_url: str
    manifest_url: str
    expires_at: str


class InstallLinkRequest(Input):
    """签发 30 分钟局域网免登直装二维码的参数。"""

    platform: Literal["android", "ios"] | None = None
    revoke_previous: bool = False


class InstallLink(BaseModel):
    """30 分钟有效的局域网免登直装链接与内嵌 PNG 二维码。"""

    install_url: str
    qr_data_url: str
    expires_at: str
    platform: Literal["android", "ios"]
    run_id: int
    trusted_cert: bool = False


class LanCertInfo(BaseModel):
    """BugPilot 局域网公开根证书（仅公钥）及设备安装引导信息。"""

    available: bool
    loopback_only: bool = False
    subject: str = ""
    not_before: str = ""
    not_after: str = ""
    sha256: str = ""
    fingerprint: str = ""
    short_code: str = ""
    setup_url: str = ""
    qr_url: str = ""
    mobileconfig_url: str = ""
    crt_url: str = ""
    cer_url: str = ""
    mac_command: str = ""
    windows_command: str = ""
    linux_command: str = ""
    trusted_domain: str = ""


class AgentPluginInfo(BaseModel):
    """外部 AI 助手插件（Plugin / Skill / MCP）接入元数据。"""

    entry: Literal["lan", "external"] = "lan"
    mcp_url: str
    base_url: str
    download_url: str = "/api/agent-plugin.zip"
    loopback_only: bool = False
    trusted_cert: bool = False
    ca_available: bool = False
    ca_setup_url: str = ""


class BuildPreview(BaseModel):
    """一个已登记的端在这条问题上的最新运行，以及界面上能做什么。"""

    platform: Platform
    # 项目的该端开关；停用后已就绪的预览仍可查看、停止、关闭或打回
    enabled: bool = False
    # 修复完成后自动出码或自动构建
    auto: bool = False
    status: BuildStatus = "idle"
    run_id: int | None = None
    error: str = ""
    # 只预留位置、尚未登记完整构建身份的端
    reserved: bool = False
    wechat: WechatPreview | None = None
    android: AndroidPreview | None = None
    ios: IosPreview | None = None


class StaticProjectPreview(BaseModel):
    mode: Literal["direct", "script", "node"] = "node"
    dist: str = ""
    access: Literal["loopback", "lan"] = "loopback"
    url: str = ""
    qr_url: str = ""
    trusted_cert: bool = False


class ProjectBuildPreview(BaseModel):
    platform: ProjectPlatform
    enabled: bool = False
    auto: bool = False
    status: BuildStatus = "idle"
    run_id: int | None = None
    error: str = ""
    reserved: bool = False
    wechat: WechatPreview | None = None
    android: AndroidPreview | None = None
    ios: IosPreview | None = None
    static: StaticProjectPreview | None = None
    # 这一端上次构建的来源，不一定等于主分支现在的提交。
    branch: str
    commit: str
    configured: bool
    build_ready: bool
    # 成员只需知道产物是否仍匹配主分支，不返回当前分支头或仓库诊断。
    source_current: bool | None = None
    can_view_log: bool = False


class ProjectPreview(BaseModel):
    branch: str
    commit: str
    error: str
    platforms: list[ProjectBuildPreview]


class ProjectPreviewAction(Input):
    action: Literal["start", "stop", "refresh_qr"]
    platform: ProjectPlatform
    expected_run_id: int | None = Field(strict=True, gt=0)
    expected_status: BuildStatus | None = None
    expected_commit: str = Field(default="", pattern=r"^[0-9a-f]{40}([0-9a-f]{24})?$")


class Preview(BaseModel):
    # 供确认弹窗原样回传的版本，仓库路径和文件系统身份不对外公开。
    revision: str = ""
    _repository: str = PrivateAttr(default="")
    # 单槽自身预览（BugPilot 自身或本机静态预览）；微信与 Android 走 platforms
    kind: Literal["web", "static"] = "web"
    enabled: bool = False
    status: Literal["idle", "starting", "ready", "failed", "stopped"] = "idle"
    run_id: int | None = None
    repair_run_id: int | None = None
    # 当前复测绑定的运行；与是否开启自动合入无关。
    acceptance_run_id: int | None = None
    # 当前验收由谁提供：发布复测、某个端，或单槽自身预览
    acceptance_platform: (
        Literal["release", "wechat", "android", "ios", "web", "static"] | None
    ) = None
    url: str = ""
    # 静态预览访问方式：仅本机回环 (loopback) 或局域网 HTTPS (lan)
    access: Literal["loopback", "lan"] = "lan"
    # 局域网静态预览二维码接口路径（手机扫码打开）
    qr_url: str = ""
    # 管理员可查看静态预览构建日志
    has_log: bool = False
    branch: str = ""
    commit: str = ""
    target_branch: str = ""
    login_code: str = ""
    error: str = ""
    # 项目开启确认后自动合入，且本单是单仓库、唯一修复提交
    auto_merge: bool = False
    # 成员在待复测态确认关闭就会合入：已有与当前修复提交绑定的预览或测试版本
    merge_on_close: bool = False
    # 管理员关闭时是否可选合入本地主分支：非隔离预览实例、单仓库且存在唯一修复提交
    can_merge_on_close: bool = False
    # 已登记的端，固定顺序：微信、Android、iOS
    platforms: list[BuildPreview] = Field(default_factory=list)


class RiskMatch(BaseModel):
    source: str
    keywords: list[str]
    text: str


class RepairRisk(BaseModel):
    revision: str
    matches: list[RiskMatch]


class MergeConflict(BaseModel):
    run_id: int
    branch: str
    target: str
    files: list[str]
    revision: str


class ConflictProgress(BaseModel):
    branch: str
    merge_id: int | None
    written: bool


class Detail(BaseModel):
    bug: Bug
    events: list[Event]
    runs: list[Run]
    merge_hint: MergeHint | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    preview: Preview = Field(default_factory=Preview)
    repair_risk: RepairRisk | None = None
    conflict_run_id: int | None = None
    conflict_progress: ConflictProgress | None = None


class Cloudflare(Input):
    team: str = Field(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
    hostname: str = Field(
        max_length=253, pattern=r"^([a-z0-9][a-z0-9-]{0,62}\.)+[a-z]{2,63}$"
    )
    aud: str = Field(pattern=r"^[a-zA-Z0-9_-]{16,256}$")
    admin_email: Email = Field(min_length=5)
