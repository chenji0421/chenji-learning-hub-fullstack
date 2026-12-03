"""Pydantic 请求 / 响应模型。

注意：date 字段与 datetime.date 类型同名时，Pydantic 会把类 dict 里的字段默认值
当成注解求值的局部命名空间，导致 `date: date | None` 里的 date 被解析成 None。
所以这里给类型起别名 date_type，避免与计划系统的 date 字段名冲突。
"""
from datetime import date as date_type
from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_serializer

# 必填且不能为空字符串（去首尾空白后再判空，避免 "   " 这种纯空白通过校验）
RequiredNonEmpty = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1)
]


def _utc_aware(dt: datetime) -> datetime:
    """把 naive UTC 时间补上 UTC 时区。

    数据库按 UTC 存 naive datetime，序列化时不带时区会导致前端
    new Date() 按本地时区解析，早晨 8 点前发布的文章日期差一天。
    补上时区后输出形如 2026-08-09T12:31:30Z，前端能正确转本地时间。
    """
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


# ---------------- 文章 ----------------
# 文章状态：published 对访客可见，draft 仅管理员可见
ArticleStatus = Literal["draft", "published"]


class ArticleBase(BaseModel):
    title: str
    summary: str = ""
    content: str = ""
    category: str = ""
    tags: list[str] = []
    status: ArticleStatus = "draft"


class ArticleCreate(ArticleBase):
    pass


class ArticleUpdate(BaseModel):
    title: str | None = None
    summary: str | None = None
    content: str | None = None
    category: str | None = None
    tags: list[str] | None = None
    status: ArticleStatus | None = None


class ArticleRead(ArticleBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _ser_utc(self, dt: datetime) -> datetime:
        return _utc_aware(dt)


# ---------------- 计划 ----------------
class PlanBase(BaseModel):
    date: date_type
    title: str
    goal: str = ""
    morning: str = ""
    afternoon: str = ""
    evening: str = ""
    review: str = ""
    status: str = "进行中"


class PlanCreate(PlanBase):
    pass


class PlanUpdate(BaseModel):
    date: date_type | None = None
    title: str | None = None
    goal: str | None = None
    morning: str | None = None
    afternoon: str | None = None
    evening: str | None = None
    review: str | None = None
    status: str | None = None


class PlanRead(PlanBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _ser_utc(self, dt: datetime) -> datetime:
        return _utc_aware(dt)


# ---------------- 阶段冲刺计划：时间安排 ----------------
class TimeBlockBase(BaseModel):
    date: date_type
    time_range: str = ""
    task: str = ""
    note: str = ""
    category: str = ""
    sort_order: int = 0
    is_public: bool = True


class TimeBlockCreate(TimeBlockBase):
    pass


class TimeBlockUpdate(BaseModel):
    date: date_type | None = None
    time_range: str | None = None
    task: str | None = None
    note: str | None = None
    category: str | None = None
    sort_order: int | None = None
    is_public: bool | None = None


class TimeBlockRead(TimeBlockBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _ser_utc(self, dt: datetime) -> datetime:
        return _utc_aware(dt)


# ---------------- 阶段冲刺计划：完成记录 ----------------
class CompletionBase(BaseModel):
    date: date_type
    time_range: str = ""
    planned_task: str = ""
    actual_done: str = ""
    status: str = "未完成"  # 完成 / 部分 / 未完成
    note: str = ""
    sort_order: int = 0
    is_public: bool = True


class CompletionCreate(CompletionBase):
    pass


class CompletionUpdate(BaseModel):
    date: date_type | None = None
    time_range: str | None = None
    planned_task: str | None = None
    actual_done: str | None = None
    status: str | None = None
    note: str | None = None
    sort_order: int | None = None
    is_public: bool | None = None


class CompletionRead(CompletionBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _ser_utc(self, dt: datetime) -> datetime:
        return _utc_aware(dt)


# ---------------- 阶段冲刺计划：睡眠记录 ----------------
class SleepBase(BaseModel):
    date: date_type
    sleep_time: str = ""
    wake_time: str = ""
    duration_hours: float = 0.0
    quality: str = ""
    note: str = ""
    is_public: bool = True


class SleepCreate(SleepBase):
    pass


class SleepUpdate(BaseModel):
    date: date_type | None = None
    sleep_time: str | None = None
    wake_time: str | None = None
    duration_hours: float | None = None
    quality: str | None = None
    note: str | None = None
    is_public: bool | None = None


class SleepRead(SleepBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _ser_utc(self, dt: datetime) -> datetime:
        return _utc_aware(dt)


# ---------------- 体重记录 ----------------
# 注意：date 字段沿用 date_type 别名，避免与类型名冲突（见文件头部注释）
class BodyWeightRecordBase(BaseModel):
    date: date_type
    weight: float = Field(..., gt=0, le=300, description="体重（kg），须为正数且不超过 300")
    note: str = ""
    is_public: bool = True


class BodyWeightRecordCreate(BodyWeightRecordBase):
    pass


class BodyWeightRecordUpdate(BaseModel):
    date: date_type | None = None
    weight: float | None = Field(None, gt=0, le=300, description="体重（kg），须为正数且不超过 300")
    note: str | None = None
    is_public: bool | None = None


class BodyWeightRecordRead(BodyWeightRecordBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _ser_utc(self, dt: datetime) -> datetime:
        return _utc_aware(dt)


# ---------------- 运动记录 ----------------
class ExerciseRecordBase(BaseModel):
    date: date_type
    exercise_type: str = Field(..., min_length=1, description="运动类型，必填：长跑 / 力量 / 拉伸 / 其他")
    distance_km: float | None = Field(None, ge=0, le=300, description="距离（km），可选，0~300")
    duration_min: int | None = Field(None, ge=0, le=1440, description="时长（分钟），可选，0~1440")
    intensity: str = ""  # 强度：轻松 / 中等 / 较强 / 其他，可选
    note: str = ""
    is_public: bool = True


class ExerciseRecordCreate(ExerciseRecordBase):
    pass


class ExerciseRecordUpdate(BaseModel):
    date: date_type | None = None
    exercise_type: str | None = Field(None, min_length=1, description="运动类型不能为空字符串")
    distance_km: float | None = Field(None, ge=0, le=300, description="距离（km），0~300")
    duration_min: int | None = Field(None, ge=0, le=1440, description="时长（分钟），0~1440")
    intensity: str | None = None
    note: str | None = None
    is_public: bool | None = None


class ExerciseRecordRead(ExerciseRecordBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _ser_utc(self, dt: datetime) -> datetime:
        return _utc_aware(dt)


# ---------------- 睡眠记录（生活记录） ----------------
# 与阶段冲刺计划里的 sprint Sleep 是两个接口体系：生活记录走独立的 /api/sleep-records，
# 复用同一个 sleep_records 表（字段已匹配），但校验更严格（duration_hours 0~24 可选）。
class SleepRecordBase(BaseModel):
    """睡眠记录输出基类。

    注意：duration_hours 在输出基类里不做 gt/le 校验——表里已有的旧 sprint 记录
    默认 duration_hours=0.0，若在响应校验时要求 >0 会让 GET /api/sleep-records 直接 500。
    gt=0 / le=24 的严格校验只在 Create / Update 输入时生效。
    """
    date: date_type
    sleep_time: str = ""  # 入睡时间，如 "23:30"
    wake_time: str = ""  # 起床时间，如 "07:10"
    duration_hours: float | None = None  # 睡眠时长（小时），可选
    quality: str = ""  # 睡眠质量：很好 / 还行 / 一般 / 较差 / 其他
    note: str = ""
    is_public: bool = True


class SleepRecordCreate(SleepRecordBase):
    """新增睡眠记录：duration_hours 若填写必须 0 < d <= 24。"""
    duration_hours: float | None = Field(None, gt=0, le=24, description="睡眠时长（小时），可选，0~24")


class SleepRecordUpdate(BaseModel):
    date: date_type | None = None
    sleep_time: str | None = None
    wake_time: str | None = None
    duration_hours: float | None = Field(None, gt=0, le=24, description="睡眠时长（小时），0~24")
    quality: str | None = None
    note: str | None = None
    is_public: bool | None = None


class SleepRecordRead(SleepRecordBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _ser_utc(self, dt: datetime) -> datetime:
        return _utc_aware(dt)


# ---------------- 饮食记录 ----------------
class DietRecordBase(BaseModel):
    date: date_type
    meal_type: str = Field(..., min_length=1, description="餐次，必填：早餐 / 午餐 / 晚餐 / 加餐 / 其他")
    content: RequiredNonEmpty = Field(..., description="吃了什么，必填，不能为空字符串")
    note: str = ""
    is_public: bool = True


class DietRecordCreate(DietRecordBase):
    pass


class DietRecordUpdate(BaseModel):
    date: date_type | None = None
    meal_type: str | None = Field(None, min_length=1, description="餐次不能为空字符串")
    content: RequiredNonEmpty | None = Field(None, description="吃了什么不能为空字符串")
    note: str | None = None
    is_public: bool | None = None


class DietRecordRead(DietRecordBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _ser_utc(self, dt: datetime) -> datetime:
        return _utc_aware(dt)


# ---------------- 关于我 ----------------
# About 整页内容存一条记录（id=1）。输出基类不做严格约束，避免响应校验误伤存量数据。
class AboutProfileBase(BaseModel):
    """关于我整页内容（公开读 + 管理员写共用同一组字段）。"""
    kicker: str = "About Me"
    title: str = "你好，我是沉积"
    subtitle: str = ""
    description: str = ""
    name: str = "沉积"
    school: str = "浙江大学"
    grade: str = "25 级本科生"
    stage: str = "准大二"
    interests: str = "长跑、画画"
    current_status: str = "学习中"
    hobby_cards: list[dict] = Field(default_factory=list)  # [{icon, title, desc}]
    learning_items: list[dict] = Field(default_factory=list)  # [{name, desc}]
    site_usage: list[str] = Field(default_factory=list)
    site_desc: str = ""
    goal_items: list[str] = Field(default_factory=list)
    # v1.7.0 首页可编辑字段
    site_title: str = "沉积 Learning Hub"
    site_subtitle: str = ""
    avatar_url: str = ""
    cover_url: str = ""
    home_markdown: str = ""
    links: list[dict] = Field(default_factory=list)  # [{label, url}]
    quick_links: list[dict] = Field(default_factory=list)  # [{label, url}]
    home_modules: list[dict] = Field(default_factory=list)  # [{key, title, visible, order}]


class AboutProfileUpdate(BaseModel):
    """管理员编辑关于我 / 首页：所有字段可选，只更新提交的部分。"""
    kicker: str | None = None
    title: str | None = None
    subtitle: str | None = None
    description: str | None = None
    name: str | None = None
    school: str | None = None
    grade: str | None = None
    stage: str | None = None
    interests: str | None = None
    current_status: str | None = None
    hobby_cards: list[dict] | None = None
    learning_items: list[dict] | None = None
    site_usage: list[str] | None = None
    site_desc: str | None = None
    goal_items: list[str] | None = None
    site_title: str | None = None
    site_subtitle: str | None = None
    avatar_url: str | None = None
    cover_url: str | None = None
    home_markdown: str | None = None
    links: list[dict] | None = None
    quick_links: list[dict] | None = None
    home_modules: list[dict] | None = None
    is_public: bool | None = None


class AboutProfileRead(AboutProfileBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    is_public: bool
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _ser_utc(self, dt: datetime) -> datetime:
        return _utc_aware(dt)


# ---------------- 认证 / 用户 ----------------
# 本地登录密码长度下限：太短容易被撞库，同时给一个宽松上限避免超长输入拖慢哈希
PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128


class LoginRequest(BaseModel):
    """本地登录：账号 + 密码。

    登录账号直接用 users.username（已有字段，不新增 account / login_name 之类
    的重复字段），因此历史账号设置密码后还是同一个 User。
    """

    username: RequiredNonEmpty = Field(..., description="登录账号（用户名），大小写不敏感")
    password: str = Field(..., min_length=1, description="登录密码")


class ChangePasswordRequest(BaseModel):
    """修改密码：必须提供当前密码，并两次输入新密码。"""

    current_password: str = Field(..., min_length=1, description="当前密码")
    new_password: str = Field(
        ...,
        min_length=PASSWORD_MIN_LENGTH,
        max_length=PASSWORD_MAX_LENGTH,
        description=f"新密码，至少 {PASSWORD_MIN_LENGTH} 位",
    )
    confirm_new_password: str = Field(..., min_length=1, description="确认新密码")


class SetPasswordRequest(BaseModel):
    """首次设置本地密码：给还没有本地密码的账号补一份。

    用途只有一个——password_hash 仍为 NULL 的历史账号，第一次给自己设置本地密码。
    所以这里**不要求当前密码**（它本来就没有）。

    这不是「忘记密码重置」：只能作用于当前登录 session 对应的那个 User，
    且只在 password_hash 为 NULL 时可用；已有密码的账号必须走
    ChangePasswordRequest 并校验当前密码，不能从这里绕过去。
    """

    new_password: str = Field(
        ...,
        min_length=PASSWORD_MIN_LENGTH,
        max_length=PASSWORD_MAX_LENGTH,
        description=f"新密码，至少 {PASSWORD_MIN_LENGTH} 位",
    )
    confirm_new_password: str = Field(..., min_length=1, description="确认新密码")


# ---------------- 账号安全：手机 / 邮箱绑定与验证码 ----------------

# 验证码渠道：短信 / 邮件
VerifyChannel = Literal["sms", "email"]


class SecurityAvailability(BaseModel):
    """当前站点有哪些找回方式可用（前端据此禁用不可用入口）。"""

    sms_enabled: bool = False
    email_enabled: bool = False


class PhoneBindSendRequest(BaseModel):
    """发送绑定/换绑手机验证码：必须先验证当前密码。"""

    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(..., min_length=1, description="当前密码")
    phone: str = Field(..., min_length=3, max_length=30, description="中国大陆手机号")


class EmailBindSendRequest(BaseModel):
    """发送绑定/换绑邮箱验证码：必须先验证当前密码。"""

    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(..., min_length=1, description="当前密码")
    email: str = Field(..., min_length=3, max_length=200, description="邮箱地址")


class BindSendResponse(BaseModel):
    """验证码已发送：challenge_token 用于后续确认；联系方式只返回脱敏形式。

    requires_existing_code 为真时说明该账号已有其他已验证联系方式，
    换绑还需要向旧联系方式再发送一次验证码，确认 existing_challenge_token。
    """

    challenge_token: str
    masked_target: str
    requires_existing_code: bool = False
    existing_challenge_token: str | None = None
    existing_channel: str | None = None
    existing_masked: str | None = None
    expires_in: int


class PhoneBindConfirmRequest(BaseModel):
    """确认绑定手机：验证码 + 挑战 token；换绑时还需旧联系方式验证码。"""

    model_config = ConfigDict(extra="forbid")

    phone: str = Field(..., min_length=3, max_length=30)
    code: str = Field(..., min_length=4, max_length=10)
    challenge_token: str = Field(..., min_length=8, max_length=64)
    existing_code: str | None = Field(None, max_length=10)
    existing_challenge_token: str | None = Field(None, max_length=64)


class EmailBindConfirmRequest(BaseModel):
    """确认绑定邮箱：验证码 + 挑战 token；换绑时还需旧联系方式验证码。"""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(..., min_length=3, max_length=200)
    code: str = Field(..., min_length=4, max_length=10)
    challenge_token: str = Field(..., min_length=8, max_length=64)
    existing_code: str | None = Field(None, max_length=10)
    existing_challenge_token: str | None = Field(None, max_length=64)


class RecoverySendRequest(BaseModel):
    """忘记密码：向「该账号已绑定的」手机 / 邮箱发送验证码。"""

    model_config = ConfigDict(extra="forbid")

    username: RequiredNonEmpty = Field(..., description="登录账号（用户名），大小写不敏感")
    channel: VerifyChannel


class RecoverySendResponse(BaseModel):
    """统一响应：无论账号是否存在都返回同一种形态，避免枚举账号。"""

    ok: bool = True
    challenge_token: str


class RecoveryConfirmRequest(BaseModel):
    """忘记密码：账号 + 已绑定联系方式 + 验证码 + 新密码。

    未登录接口：不接受 user_id，不能改 username / is_admin 或历史 github_id，
    也不会创建新用户。
    """

    model_config = ConfigDict(extra="forbid")

    username: RequiredNonEmpty = Field(..., description="登录账号（用户名），大小写不敏感")
    channel: VerifyChannel
    contact: RequiredNonEmpty = Field(..., description="已绑定的手机号或邮箱")
    code: str = Field(..., min_length=4, max_length=10)
    challenge_token: str = Field(..., min_length=8, max_length=64)
    new_password: str = Field(
        ...,
        min_length=PASSWORD_MIN_LENGTH,
        max_length=PASSWORD_MAX_LENGTH,
        description=f"新密码，至少 {PASSWORD_MIN_LENGTH} 位",
    )
    confirm_new_password: str = Field(..., min_length=1, description="确认新密码")


class UserRead(BaseModel):
    """返回给前端的当前用户信息。

    不含历史 github_id、更不含 password_hash——前端只需要身份与权限。
    email 是可选的资料字段（本地登录不依赖它），可为空。
    has_password 只暴露一个布尔值，前端据此在账号页区分「设置本地密码」和
    「修改密码」两种表单，密码哈希永远不会离开服务端。

    手机号 / 恢复邮箱只返回脱敏形式与「是否已绑定」布尔值，
    完整号码永远不离开服务端。
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str | None = None
    username: str
    name: str = ""
    avatar_url: str = ""
    role: str = "reader"  # admin / reader
    is_admin: bool = False
    has_password: bool = False  # 是否已设置本地密码（仅布尔值，绝不返回 hash）
    phone_masked: str = ""  # 如 138****1234，未绑定为空串
    phone_bound: bool = False
    recovery_email_masked: str = ""  # 如 12****89@qq.com，未绑定为空串
    email_bound: bool = False


# ---------------- 学习笔记 ----------------
class NoteSectionBase(BaseModel):
    name: str
    description: str = ""
    parent_id: int | None = None
    sort_order: int = 0
    is_public: bool = True


class NoteSectionCreate(NoteSectionBase):
    pass


class NoteSectionUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    parent_id: int | None = None
    sort_order: int | None = None
    is_public: bool | None = None


class NoteSectionRead(NoteSectionBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _ser_utc(self, dt: datetime) -> datetime:
        return _utc_aware(dt)


class NoteItemBase(BaseModel):
    title: str
    description: str = ""
    section_id: int
    file_name: str = ""
    file_size: int = 0
    file_type: str = "pdf"
    tags: list[str] = []
    is_public: bool = True


class NoteItemCreate(NoteItemBase):
    pass


class NoteItemUpdate(BaseModel):
    title: str | None = None
    description: str | None = None
    section_id: int | None = None
    file_name: str | None = None
    file_size: int | None = None
    file_type: str | None = None
    tags: list[str] | None = None
    is_public: bool | None = None


class NoteItemRead(NoteItemBase):
    """不含 file_path——服务器内部路径不对前端暴露。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _ser_utc(self, dt: datetime) -> datetime:
        return _utc_aware(dt)


# ==================== v1.7.0 个人资料库 ====================
class LibraryFolderBase(BaseModel):
    name: str
    parent_id: int | None = None
    sort_order: int = 0
    # v1.8.0：该文件夹禁止 AI 自动整理
    ai_disabled: bool = False


class LibraryFolderCreate(LibraryFolderBase):
    pass


class LibraryFolderUpdate(BaseModel):
    name: str | None = None
    parent_id: int | None = None
    sort_order: int | None = None
    ai_disabled: bool | None = None


class LibraryFolderRead(LibraryFolderBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _ser_utc(self, dt: datetime) -> datetime:
        return _utc_aware(dt)


class LibraryFileRead(BaseModel):
    """资料库条目（不含服务器内部存储路径 / 内部文件名）。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: str
    original_name: str
    mime_type: str
    ext: str
    size: int
    folder_id: int | None = None
    tags: list[str] = []
    note: str = ""
    link_url: str = ""
    is_favorite: bool = False
    is_public: bool = False
    is_deleted: bool = False
    ai_excluded: bool = False
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _ser_utc(self, dt: datetime) -> datetime:
        return _utc_aware(dt)


class LibraryFileUpdate(BaseModel):
    original_name: str | None = None
    folder_id: int | None = None
    tags: list[str] | None = None
    note: str | None = None
    is_favorite: bool | None = None
    is_public: bool | None = None
    ai_excluded: bool | None = None


class LibraryLinkCreate(BaseModel):
    """保存网络资源链接到资料库。"""

    original_name: str
    link_url: str
    folder_id: int | None = None
    tags: list[str] = []
    note: str = ""
    is_public: bool = False


class LibraryTextCreate(BaseModel):
    """直接粘贴文字到资料库（保存为 .txt，复用解析 / 索引 / 自动整理管线）。"""

    title: str = "粘贴文本"
    content: str
    folder_id: int | None = None
    tags: list[str] = []
    is_public: bool = False


# ==================== v1.7.0 统一知识笔记 ====================
class KnowledgeNoteBase(BaseModel):
    title: str
    summary: str = ""
    content: str = ""
    folder: str = ""
    tags: list[str] = []
    is_public: bool = False


class KnowledgeNoteCreate(KnowledgeNoteBase):
    library_file_id: int | None = None


class KnowledgeNoteUpdate(BaseModel):
    title: str | None = None
    summary: str | None = None
    content: str | None = None
    folder: str | None = None
    tags: list[str] | None = None
    is_public: bool | None = None
    library_file_id: int | None = None


class KnowledgeNoteRead(BaseModel):
    """不含服务器内部 file_path。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    summary: str
    content: str
    folder: str
    tags: list[str] = []
    source: str = "manual"
    file_name: str = ""
    file_size: int = 0
    file_type: str = ""
    library_file_id: int | None = None
    is_public: bool
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _ser_utc(self, dt: datetime) -> datetime:
        return _utc_aware(dt)


# ==================== v1.7.0 DeepSeek AI ====================
class AiConversationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    created_at: datetime
    updated_at: datetime

    @field_serializer("created_at", "updated_at")
    def _ser_utc(self, dt: datetime) -> datetime:
        return _utc_aware(dt)


class AiConversationCreate(BaseModel):
    title: str = "新对话"


class AiConversationUpdate(BaseModel):
    title: str


class AiMessageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    conversation_id: int
    role: str
    content: str
    created_at: datetime

    @field_serializer("created_at")
    def _ser_utc(self, dt: datetime) -> datetime:
        return _utc_aware(dt)


# AI 对话模式：自由问答 + 资料整理动作
AiMode = Literal[
    "chat",
    "summarize",
    "keypoints",
    "outline",
    "questions",
    "tags",
]


class AiChatRequest(BaseModel):
    """一次 AI 对话请求。

    file_ids 为用户**主动选择**的资料库文件；只有这些文件会被读取并发送给外部 AI。
    conversation_id 为空时后端自动新建会话。
    """

    conversation_id: int | None = None
    message: str
    file_ids: list[int] = []
    mode: AiMode = "chat"
    # 是否开启深度思考。缺省时不传，由后端 AI_DEFAULT_THINKING 决定（默认关闭）。
    thinking: bool | None = None


class AiSaveNoteRequest(BaseModel):
    """把 AI 回答 / 整段对话保存为知识笔记（必须由用户主动确认后调用）。"""

    conversation_id: int | None = None
    message_id: int | None = None
    title: str = "AI 整理笔记"
    content: str = ""
    folder: str = "AI 整理"
    tags: list[str] = []


class AiUsageRead(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0
    estimated_cost: float = 0.0


class AiStatusRead(BaseModel):
    enabled: bool
    configured: bool
    model: str = ""
    known_model: bool = True
    default_thinking: bool = False
    daily_token_limit: int = 0
    # 预算与用量费用均按官方 USD 单价估算（不是真实账单）
    daily_budget_usd: float = 0.0
    max_input_tokens: int = 0
    max_output_tokens: int = 0
    # 当前模型在非高峰时段的单价（美元 / 百万 token）；高峰时段为 2 倍
    price_cache_hit_per_m: float = 0.0
    price_cache_miss_per_m: float = 0.0
    price_output_per_m: float = 0.0
    peak_hours_utc: str = "Mon-Fri 01:00-04:00, 06:00-10:00"
    used_today_tokens: int = 0
    used_today_cost: float = 0.0
    used_today_cost_estimated: bool = True


# ==================== v1.8.0 自主知识库 Agent ====================
class AgentAskRequest(BaseModel):
    """全库知识问答：不再要求手动选择文件。"""

    question: str
    conversation_id: int | None = None
    thinking: bool | None = None


class IngestSettingsUpdate(BaseModel):
    auto_ingest_enabled: bool


class AiQuotaUpdate(BaseModel):
    """AI 每日额度设置（管理员可改，运行时以数据库为准）。

    0 表示该维度不限制；前台预留不能超过对应的每日上限。
    """

    daily_token_limit: int = Field(default=2_000_000, ge=0)
    daily_budget_usd: float = Field(default=1.0, ge=0)
    foreground_reserve_tokens: int = Field(default=200_000, ge=0)
    foreground_reserve_cost_usd: float = Field(default=0.20, ge=0)


class EnqueueAllRequest(BaseModel):
    """批量整理现有资料：必须先确认，接口会返回预计处理范围。"""

    confirm: bool = False
    include_legacy_notes: bool = False


class CategoryUpdate(BaseModel):
    name: str | None = None
    locked: bool | None = None
    description: str | None = None
    aliases: list[str] | None = None


class CategoryMoveRequest(BaseModel):
    parent_id: int | None = None


class CategoryMergeRequest(BaseModel):
    target_ids: list[int] = []


class CategoryOptimizeRequest(BaseModel):
    use_ai: bool = False


class CategoryApplyRequest(BaseModel):
    plan: dict
    summary: str = ""


class LogoutResponse(BaseModel):
    ok: bool
