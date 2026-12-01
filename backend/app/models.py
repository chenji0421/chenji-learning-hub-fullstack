"""数据库模型。

没有浏览量字段——不生成假浏览量、假阅读时间，只有真实内容。
"""
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, Column, Date, DateTime, Float, Integer, String, Text

from app.database import Base


def utcnow() -> datetime:
    """返回 UTC 时间的 naive datetime（SQLite 不存时区，统一用 naive 避免不一致）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Article(Base):
    """文章。status 控制可见性：published 访客可读，draft 仅管理员可见。"""

    __tablename__ = "articles"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(200), nullable=False)
    summary = Column(String(500), default="")
    content = Column(Text, default="")
    category = Column(String(100), default="")
    tags = Column(JSON, default=list)  # 数组，如 ["GitHub Pages", "前端"]
    status = Column(String(20), default="draft")  # draft / published
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class Plan(Base):
    """每日计划。访客可读，管理员可增删改。"""

    __tablename__ = "plans"

    id = Column(Integer, primary_key=True, index=True)
    date = Column(Date, unique=True, index=True, nullable=False)  # 一天一条计划
    title = Column(String(200), nullable=False)
    goal = Column(String(500), default="")
    morning = Column(Text, default="")
    afternoon = Column(Text, default="")
    evening = Column(Text, default="")
    review = Column(Text, default="")
    status = Column(String(50), default="进行中")
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class User(Base):
    """登录用户。

    本站账号 + 密码是主要登录方式：登录账号就是 username，密码哈希
    password_hash 由管理员用 CLI 脚本（backend/scripts/set_local_password.py）
    初始化，登录全程只查本站数据库，不依赖任何第三方身份服务。

    权限归属这个用户本身（is_admin），不再由 GitHub 用户名推导——
    这样换了登录方式，管理员依然是同一个 User（id 不变），历史数据不受影响。

    github_id 仅为迁移期兼容保留：老的 GitHub OAuth 账号仍能用它找到同一个
    User；纯本地账号该字段为 NULL。等 GitHub OAuth 彻底下线后再删掉这一列。
    """

    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    # 可选资料字段：邮箱（统一小写存储）。本地登录不依赖它，仅留给将来找回密码用
    email = Column(String(200), unique=True, index=True, nullable=True)
    # Argon2id 哈希，未设置本地密码时为 NULL（此时该账号不能本地登录）
    password_hash = Column(String(255), nullable=True)
    # 管理员标记。权限属于 User 本身，不依赖 GitHub 用户名
    is_admin = Column(Boolean, default=False, nullable=False)
    # 迁移期保留：GitHub 用户 id，纯本地账号为 NULL
    github_id = Column(Integer, unique=True, index=True, nullable=True)
    username = Column(String(100), unique=True, index=True, nullable=False)
    name = Column(String(200), default="")
    avatar_url = Column(String(500), default="")
    # 会话代次：重置 / 修改密码时 +1，旧 token 的 ep 对不上即失效。
    # 与内存版 jti 黑名单不同，这个值存在数据库里，服务重启后依然有效。
    session_epoch = Column(Integer, default=0, nullable=False)
    # 已验证的手机号（统一存 +86XXXXXXXXXXX），未绑定为 NULL。
    # 只有通过短信验证码验证后才写入，不能仅凭填写就视为已绑定。
    phone_number = Column(String(20), unique=True, index=True, nullable=True)
    phone_verified_at = Column(DateTime, nullable=True)
    # 已验证的恢复邮箱（统一小写存储），未绑定为 NULL。
    # 注意：不使用 users.email（GitHub 资料字段），那个不代表已验证的恢复邮箱。
    recovery_email = Column(String(200), unique=True, index=True, nullable=True)
    email_verified_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)


class VerificationChallenge(Base):
    """一次性验证码挑战：绑定手机 / 绑定邮箱 / 换绑确认 / 找回密码共用。

    每条记录绑定「用户 + 用途 + 渠道 + 接收地址」，token 随机且一次性。
    邮箱验证码由本站生成，库里只存 HMAC（不存明文）；短信验证码由阿里云
    短信认证服务生成和核验，这里只记录挑战生命周期（有效期 / 尝试次数 / 消费状态）。
    重新发送会先作废该用户同用途同渠道的旧挑战，旧验证码随即失效。
    """

    __tablename__ = "verification_challenges"

    id = Column(Integer, primary_key=True, index=True)
    # 随机挑战令牌（URL 安全随机串），返回给前端，校验时原样带回
    token = Column(String(64), unique=True, index=True, nullable=False)
    user_id = Column(Integer, nullable=False, index=True)  # 只关联已存在的用户
    purpose = Column(String(30), nullable=False)  # bind_phone / bind_email / rebind_confirm / reset_phone / reset_email
    channel = Column(String(10), nullable=False)  # sms / email
    target = Column(String(200), nullable=False)  # 归一后的手机号或小写邮箱
    code_hash = Column(String(64), nullable=True)  # 仅邮箱渠道：HMAC(密钥, token+target+code)
    attempts = Column(Integer, default=0, nullable=False)  # 已尝试验证次数
    created_at = Column(DateTime, default=utcnow)
    expires_at = Column(DateTime, nullable=False)
    consumed_at = Column(DateTime, nullable=True, index=True)  # 已消费标记，NULL 表示可用


class NoteSection(Base):
    """学习笔记分区。parent_id 为空表示大分区，非空表示挂在某大分区下的子分区。"""

    __tablename__ = "note_sections"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(200), nullable=False)
    description = Column(String(500), default="")
    parent_id = Column(Integer, nullable=True, index=True)  # 父分区 id，null = 大分区
    sort_order = Column(Integer, default=0)
    is_public = Column(Boolean, default=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class NoteItem(Base):
    """学习笔记条目，一般对应一个 PDF 文件。"""

    __tablename__ = "note_items"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(200), nullable=False)
    description = Column(String(500), default="")
    section_id = Column(Integer, nullable=False, index=True)
    file_name = Column(String(255), default="")  # 原始文件名（展示用）
    file_path = Column(String(500), default="")  # 服务端存储路径（不对外暴露）
    file_size = Column(Integer, default=0)  # 字节
    file_type = Column(String(20), default="pdf")
    tags = Column(JSON, default=list)  # 数组，如 ["高等数学", "极限"]
    is_public = Column(Boolean, default=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class PlanTimeBlock(Base):
    """阶段冲刺计划：每日时间段安排。

    一天可以有多条时间段（早上 / 上午 / 下午 / 晚上…），用 sort_order 控制顺序。
    访客只读公开数据；管理员登录后可以增删改。
    """

    __tablename__ = "plan_time_blocks"

    id = Column(Integer, primary_key=True, index=True)
    date = Column(Date, index=True, nullable=False)
    time_range = Column(String(100), default="")  # 时间段，如 "08:00-09:00"
    task = Column(String(500), default="")  # 要做什么
    note = Column(String(500), default="")  # 重点 / 说明
    category = Column(String(100), default="")  # 类型，如 学习 / 生活
    sort_order = Column(Integer, default=0)
    is_public = Column(Boolean, default=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class PlanCompletionRecord(Base):
    """阶段冲刺计划：完成记录。

    status 取值：完成 / 部分 / 未完成。完成度按真实记录计算，不做假统计。
    """

    __tablename__ = "plan_completion_records"

    id = Column(Integer, primary_key=True, index=True)
    date = Column(Date, index=True, nullable=False)
    time_range = Column(String(100), default="")
    planned_task = Column(String(500), default="")  # 计划做什么
    actual_done = Column(String(500), default="")  # 实际做了什么
    status = Column(String(20), default="未完成")  # 完成 / 部分 / 未完成
    note = Column(String(500), default="")
    sort_order = Column(Integer, default=0)
    is_public = Column(Boolean, default=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class SleepRecord(Base):
    """阶段冲刺计划：睡眠记录。

    一天一条，按入睡日期 date 记录入睡 / 起床时间和睡眠时长，不做假数据。
    """

    __tablename__ = "sleep_records"

    id = Column(Integer, primary_key=True, index=True)
    date = Column(Date, index=True, nullable=False)  # 入睡日期
    sleep_time = Column(String(50), default="")  # 入睡时间，如 "23:30"
    wake_time = Column(String(50), default="")  # 起床时间，如 "07:00"
    duration_hours = Column(Float, default=0.0)  # 睡眠时长（小时）
    quality = Column(String(100), default="")  # 睡眠质量 / 备注
    note = Column(String(500), default="")
    is_public = Column(Boolean, default=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class BodyWeightRecord(Base):
    """体重记录。访客只读公开记录，管理员可增删改。

    体重是真实可保存的数据，不生成假体重。note 可为空。
    """

    __tablename__ = "body_weight_records"

    id = Column(Integer, primary_key=True, index=True)
    date = Column(Date, index=True, nullable=False)  # 记录日期
    weight = Column(Float, nullable=False)  # 体重（kg）
    note = Column(String(500), default="")  # 备注，可为空
    is_public = Column(Boolean, default=True)  # 是否公开给访客
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class ExerciseRecord(Base):
    """运动记录。访客只读公开记录，管理员可增删改。

    运动是真实可保存的数据，不生成假运动。distance_km / duration_min / intensity / note 可为空。
    """

    __tablename__ = "exercise_records"

    id = Column(Integer, primary_key=True, index=True)
    date = Column(Date, index=True, nullable=False)  # 运动日期
    exercise_type = Column(String(100), nullable=False)  # 运动类型：长跑 / 力量 / 拉伸 / 其他
    distance_km = Column(Float, nullable=True)  # 距离（km），可选
    duration_min = Column(Integer, nullable=True)  # 时长（分钟），可选
    intensity = Column(String(50), default="")  # 强度：轻松 / 中等 / 较强 / 其他
    note = Column(String(500), default="")  # 备注，可为空
    is_public = Column(Boolean, default=True)  # 是否公开给访客
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class DietRecord(Base):
    """饮食记录。访客只读公开记录，管理员可增删改。

    饮食是真实可保存的数据，不生成假饮食。content 必填，note 可为空。
    """

    __tablename__ = "diet_records"

    id = Column(Integer, primary_key=True, index=True)
    date = Column(Date, index=True, nullable=False)  # 记录日期
    meal_type = Column(String(50), nullable=False)  # 餐次：早餐 / 午餐 / 晚餐 / 加餐 / 其他
    content = Column(String(500), nullable=False)  # 吃了什么，必填
    note = Column(String(500), default="")  # 备注，可为空
    is_public = Column(Boolean, default=True)  # 是否公开给访客
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class AboutProfile(Base):
    """关于我：整页内容存一条记录（id 恒为 1），数组类字段用 JSON 列。

    公开 GET /api/about-profile 只返回 is_public=True 的内容；
    管理员可编辑 / 恢复为默认。默认值只写确认过的真实信息，
    不生成假经历、假荣誉、假奖项、假论文、假比赛。
    """

    __tablename__ = "about_profiles"

    id = Column(Integer, primary_key=True, index=True)  # 恒为 1，全站单条
    # Hero 区
    kicker = Column(String(100), default="About Me")
    title = Column(String(200), default="你好，我是沉积")
    subtitle = Column(String(300), default="")
    description = Column(Text, default="")
    # 基本信息
    name = Column(String(100), default="沉积")
    school = Column(String(200), default="浙江大学")
    grade = Column(String(100), default="25 级本科生")
    stage = Column(String(100), default="准大二")
    interests = Column(String(300), default="长跑、画画")
    current_status = Column(String(100), default="学习中")
    # 兴趣习惯（[{icon, title, desc}]）
    hobby_cards = Column(JSON, default=list)
    # 正在学习（[{name, desc}]）
    learning_items = Column(JSON, default=list)
    # 网站用途（字符串数组）
    site_usage = Column(JSON, default=list)
    # 这个网站是什么
    site_desc = Column(Text, default="")
    # 想做的事（字符串数组）
    goal_items = Column(JSON, default=list)
    is_public = Column(Boolean, default=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
