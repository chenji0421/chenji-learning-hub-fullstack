"""应用配置。

所有敏感信息（会话密钥、邮件 / 短信凭证等）都从环境变量读取，
不会写死在代码里。本地开发时从项目根目录的 .env 文件加载。
"""
from hashlib import sha256
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/app/config.py -> backend -> 项目根目录
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 遗留配置：老管理员对应的历史用户名，仅在首次升级时用来把权限落到
    # users.is_admin，以及 CLI 脚本按用户名定位账号。
    # v1.6.2 起登录不再依赖任何第三方账号；管理员身份只由数据库里的 is_admin 决定。
    admin_github_login: str = "chenji0421"

    # 会话密钥（用于签发/验证 JWT，部署时务必改成随机长字符串，至少 32 字节）
    auth_secret: str = "dev-secret-change-me-please-use-a-long-random-string"
    auth_algorithm: str = "HS256"
    auth_expire_minutes: int = 60 * 24 * 7  # 7 天

    # ---- 本地登录会话 Cookie ----
    # 登录凭证只放在 HttpOnly Cookie 里，前端 JavaScript 读不到，避免 XSS 直接偷走长期凭证
    cookie_name: str = "chl_session"
    cookie_same_site: str = "lax"
    # Secure 标记：留空则按 FRONTEND_URL 是否 https 自动判断
    # （线上 https 自动开启；本地 http://localhost 开发自动关掉，否则浏览器不会回传 Cookie）
    cookie_secure: bool | None = None

    # ---- 登录限速（内存版，防暴力破解）----
    # 同一来源在窗口期内失败次数超限后拒绝登录，直到窗口滑过
    login_max_attempts: int = 5
    login_window_seconds: int = 300

    # ---- 验证码 / 账号恢复 ----
    # 邮箱验证码 6 位数字，有效期 5 分钟；同一接收地址 60 秒内只能发一次
    verify_code_ttl_seconds: int = 300
    verify_send_interval_seconds: int = 60
    # 每个挑战最多验证 5 次，超过即作废（防暴力猜码）
    verify_max_attempts: int = 5
    # 发送频率：按来源 IP / 账号 / 接收地址分别计数
    verify_send_max_attempts: int = 5
    verify_send_window_seconds: int = 300
    # 验证频率：按来源 IP / 账号分别计数（与单挑战次数上限叠加）
    verify_check_max_attempts: int = 10
    # 每日发送上限与全局费用保护（跨进程无效，单进程部署够用）
    verify_daily_send_limit: int = 100
    verify_daily_target_limit: int = 10
    # 邮箱验证码 HMAC 独立密钥。生产必须单独配置；未配置时回退用 AUTH_SECRET
    # 派生（本地开发/测试够用，但生产不应依赖回退）。
    verify_code_hmac_secret: str = ""

    # ---- 短信服务（阿里云号码认证服务「短信认证」）----
    # 未配置或关闭时：手机绑定/手机找回明确显示「暂不可用」，绝不假装发送成功。
    sms_enabled: bool = False
    aliyun_access_key_id: str = ""
    aliyun_access_key_secret: str = ""
    aliyun_sms_sign_name: str = ""  # 号码认证控制台的系统赠送签名
    aliyun_sms_template_code: str = ""  # 必须与赠送签名配套的赠送模板
    aliyun_sms_scheme_name: str = ""  # 可选，留空用默认方案
    aliyun_sms_endpoint: str = "https://dypnsapi.aliyuncs.com/"
    aliyun_sms_country_code: str = "86"

    # ---- 邮件服务（QQ 邮箱 SMTP）----
    # 未启用时：邮箱绑定/邮箱找回明确显示「暂不可用」，绝不假装发送成功。
    smtp_enabled: bool = False
    smtp_host: str = "smtp.qq.com"
    smtp_port: int = 465
    smtp_ssl: bool = True
    smtp_user: str = ""  # 发件 QQ 邮箱地址
    smtp_password: str = ""  # SMTP 授权码（不是 QQ 登录密码）
    smtp_from_name: str = "沉积 Learning Hub"

    # 前端地址（用于 CORS 白名单与 Cookie Secure 判断）
    frontend_url: str = "http://localhost:5173"

    # CORS 白名单：放行 localhost 和 127.0.0.1 两种写法的开发地址
    cors_origins: list[str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]

    # SQLite 数据库文件路径
    database_url: str = "sqlite:///./chenji_hub.db"

    # 数据目录（学习笔记 PDF / 资料库文件等上传文件）。本地默认 backend/data，
    # Docker 部署时通过 DATA_DIR=/app/data 指向已挂载的 volume
    data_dir: str = ""

    # ---- 个人资料库 ----
    # 单文件大小上限（MB）与资料库总容量保护（GB）。上传前检查磁盘剩余空间，
    # 不执行上传文件、不自动解压不可信归档。
    library_max_file_mb: int = 50
    library_total_limit_gb: float = 5.0
    # 单次上传超时（秒），前端与后端都在这个量级考虑中断
    library_upload_timeout_seconds: int = 300

    # ---- DeepSeek AI 学习助手 ----
    # API Key 只从服务端环境变量读取，绝不进入前端 / 数据库 / 日志 / 普通备份。
    # AI_ENABLED 关闭或未配置 Key 时，AI 页面明确显示「未配置」，其余功能照常。
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    # 官方现行模型名：deepseek-flash / deepseek-v4-pro
    # （旧名 deepseek-chat / deepseek-reasoner 已停用，见官方文档）
    deepseek_model: str = "deepseek-flash"
    ai_enabled: bool = False
    ai_timeout_seconds: int = 120
    # 单次请求输入 / 输出上限（token，估算值，用于截断与保护）
    ai_max_input_tokens: int = 12000
    ai_max_output_tokens: int = 2000
    # 思考模式：普通问答默认非思考；用户可在界面上按需开启深度思考。
    # 官方 API 在 thinking 与 reasoning_effort 都缺省时默认开启思考，
    # 因此后端在非思考模式下会显式传 thinking={"type": "disabled"}。
    ai_default_thinking: bool = False
    # 开启思考时使用的推理强度：low / high / max（官方取值）
    ai_reasoning_effort: str = "high"
    # 每日用量保护：token 上限与预算上限（美元，按官方 USD 单价估算）。可配置软保护。
    # 运行时以数据库 app_settings 中的 AI 额度为准（管理员可在知识 Agent 页面修改）；
    # 这里只是「数据库未覆盖时」的默认值。0 表示不限制该维度。
    ai_daily_token_limit: int = 2_000_000
    ai_daily_budget_usd: float = 1.0
    # 前台问答预留：后台自动整理最多只能用到「每日上限 − 前台预留」，
    # 从而保证后台批量整理不会把前台问答额度吃光。0 表示不预留。
    ai_foreground_reserve_tokens: int = 200_000
    ai_foreground_reserve_cost_usd: float = 0.20
    # 并发 / 频率限制（内存版，单进程部署够用）
    ai_max_concurrency: int = 2
    ai_max_requests_per_min: int = 10
    # 官方价格在「中国法定节假日」全天按非高峰计费；节日安排每年由国务院发布，
    # 无法内置，按需配置 YYYY-MM-DD（逗号分隔），留空表示不减免。
    ai_peak_holidays: str = ""

    # ---- v1.8.0 自主知识库 Agent ----
    # 本地语义向量：默认关闭。可设为 fastembed 并额外安装 fastembed 后才启用；
    # 未启用时检索使用「全文 FTS5 + AI 查询扩展」，绝不伪造向量索引。
    ai_embedding_provider: str = "none"  # none / fastembed
    ai_embedding_model: str = "BAAI/bge-small-zh-v1.5"
    # 固定模型的向量维度（bge-small-zh-v1.5 = 512）。加载后会用一句探测文本
    # 真实校验维度，不一致即拒绝写入索引，防止模型文件损坏 / 换错版本后
    # 把错误维度的向量静默写进库。0 表示跳过校验（不建议）。
    ai_embedding_expected_dim: int = 512
    # 单次送入模型的文本条数。一份长文档可能有很多分块，一次性送入会让
    # onnxruntime 的单批张量峰值顶爆 512MB 容器（生产实测：单条嵌入正常，
    # 16 条长分块即被 OOM kill）。4 条在 512MB 容器内实测安全。
    ai_embedding_batch_size: int = 4
    # 模型推理线程数与缓存目录（限制 CPU 占用，避免拖慢网站）
    ai_embedding_threads: int = 1
    ai_embedding_cache_dir: str = ""
    # 加载模型前检查系统可用内存；低于该值直接拒绝加载并回退全文检索，
    # 避免在 1.6GB 小内存服务器上因加载模型触发 OOM。
    ai_embedding_min_free_mb: int = 350
    # 模型加载后的预估占用与安全余量：实际门槛 = max(min_free, 预估 + 余量)。
    # 只有单个数字不足以防止「API 与 Worker 各加载一份」的叠加风险；
    # 真正的单实例由 resource_gate 的跨进程文件锁保证。
    # 生产实测（2026-12-03，bge-small-zh-v1.5 / threads=1）：进程 RSS 由
    # 约 60MB 增到 165MB，即模型本身约 +105MB；取 160MB 作保守预估。
    ai_embedding_estimated_mb: int = 160
    ai_embedding_safety_mb: int = 80
    # 用完立即卸载模型并释放闸门（服务器默认开启）。查询时会重新加载，
    # 换来的是「任何时刻只有一个进程持有模型」，对 1.6GB 机器是必要取舍。
    ai_embedding_unload_after_use: bool = True
    # 等待其它进程释放重资源闸门的最长时间（秒）；超时则回退全文检索。
    ai_embedding_lock_wait_seconds: float = 3.0
    # 首次下载模型可走镜像（例如 https://hf-mirror.com）；留空用官方源
    hf_endpoint: str = ""
    # Agent 工具调用循环上限（单次问答）
    agent_max_tool_calls: int = 8
    agent_timeout_seconds: int = 180
    ai_max_tool_result_chars: int = 8000
    # Agent 检索时用模型扩展同义 / 相关词（真实查询扩展，不伪造向量）
    agent_query_expansion: bool = True
    # 自动整理流水线（阶段级预算 / 重试 / 限流）
    ingest_max_attempts: int = 5
    ingest_worker_poll_seconds: int = 5
    ingest_retry_base_seconds: int = 60
    ingest_max_pages: int = 500
    ingest_max_chars: int = 2_000_000
    ingest_parse_timeout_seconds: int = 120
    ingest_max_file_mb: int = 50
    # 每份资料 AI 整理的输入字符上限（约 = token*2），防止一次批量上传失控
    ingest_max_input_chars: int = 30000
    ingest_ai_max_tokens: int = 4000
    # 每份资料的处理预算（token 上限），超出即暂停而不是继续烧钱。
    # 检查时会连带「下一次调用的预计输入 + 最大输出」，避免刚好越界。
    ingest_doc_token_budget: int = 20000
    # 任务锁与心跳：长任务按阶段刷新锁；启动恢复见 ingest_single_worker_mode
    ingest_lock_seconds: int = 1800
    # 单 Worker 部署（默认）：进程启动时把所有遗留 processing 任务立即回队。
    # Docker 重建容器后 hostname 会变化，单 Worker 模式下无需依赖 hostname。
    ingest_single_worker_mode: bool = True
    # 图片 / 扫描件 OCR。默认关闭：必须在镜像中真实安装 tesseract + 中文语言包
    # 才开启；未安装时流水线如实标记「无法提取文字」，绝不假装已理解图片内容。
    ingest_ocr_enabled: bool = False
    ingest_ocr_lang: str = "chi_sim+eng"
    # OCR 资源保护：最多识别多少页、渲染 DPI、单次总时长（秒）
    ingest_ocr_max_pages: int = 30
    ingest_ocr_dpi: int = 200
    ingest_ocr_timeout_seconds: int = 120
    # 单张图片像素上限（宽×高），超过则等比缩小，避免超大图吃光内存
    ingest_ocr_max_pixels: int = 20_000_000
    # OCR 与向量模型共用跨进程重资源闸门：OCR 愿意多等一会儿（它是任务主流程），
    # 避免与向量模型加载同时把内存顶到 OOM。
    ingest_ocr_resource_wait_seconds: int = 300
    # ---------------- v1.8.1 多级知识分类 ----------------
    # 分类树最大深度（含顶层）
    category_max_depth: int = 4
    # 给模型的现有分类上下文最大字符数（避免把整棵历史树塞进提示词）
    category_context_max_chars: int = 6000
    # 一次全库整理方案最多包含的操作数
    category_optimize_max_ops: int = 30

    @field_validator("cookie_secure", mode="before")
    @classmethod
    def _blank_cookie_secure_means_auto(cls, value):
        """环境变量写成空字符串时按「未设置」处理，走 https 自动判断。

        docker-compose 里 ${COOKIE_SECURE:-} 传进来就是空串，
        不这样处理会让 bool | None 字段直接校验失败。
        """
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator(
        "sms_enabled",
        "smtp_enabled",
        "smtp_ssl",
        "ai_enabled",
        "ai_embedding_unload_after_use",
        mode="before",
    )
    @classmethod
    def _blank_bool_means_false(cls, value):
        """docker-compose 里 ${SMS_ENABLED:-} 传空串时按关闭处理。"""
        if isinstance(value, str) and not value.strip():
            return False
        return value

    @property
    def verify_code_key(self) -> bytes:
        """邮箱验证码 HMAC 密钥（独立配置优先，否则由 AUTH_SECRET 派生）。"""
        raw = self.verify_code_hmac_secret or self.auth_secret
        return sha256(raw.encode("utf-8")).digest()

    @property
    def use_secure_cookie(self) -> bool:
        """会话 Cookie 是否带 Secure 标记。

        显式配了 COOKIE_SECURE 就用配置值；没配就按前端地址自动判断——
        线上是 https://chenji.felixfu.xyz 自动开启，本地 http 开发自动关闭。
        """
        if self.cookie_secure is not None:
            return self.cookie_secure
        return self.frontend_url.startswith("https://")


settings = Settings()

# 上传数据目录：Docker 部署时 DATA_DIR 指向挂载的 /app/data，本地默认 backend/data
DATA_DIR = Path(settings.data_dir) if settings.data_dir else PROJECT_ROOT / "backend" / "data"
# 学习笔记 PDF 上传目录
NOTES_UPLOAD_DIR = DATA_DIR / "uploads" / "notes"
# 个人资料库文件存储目录（位于 uploads 下，因此现有的 L1/L2 备份会自动覆盖）
LIBRARY_UPLOAD_DIR = DATA_DIR / "uploads" / "library"
