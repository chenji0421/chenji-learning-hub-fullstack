"""v1.8.0 自主知识库 Agent 数据模型。

新增持久化对象：
* AppSetting           —— 键值设置（自动整理授权、同意时间等）
* KnowledgeCategory    —— Agent 动态建立的分类树（可复用、可锁定）
* IngestJob            —— 持久化处理队列（独立 Worker 领取，重启可恢复）
* Document             —— 文档解析结果（完整文本、结构、sha256）
* DocumentChunk        —— 文本分块（页码 / 章节 / 字符定位）
* DocumentEmbedding    —— 可选本地语义向量（默认不启用，绝不伪造）
* KnowledgePoint       —— 自动提取的知识点
* DocumentRelation     —— 资料之间的关联
* AgentRun / AgentToolCall —— Agent 工具调用执行记录

全部为追加表，不修改、不删除 v1.7.0 及更早的已有表与数据。
"""
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Float,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)

from app.database import Base
from app.models import utcnow


class AppSetting(Base):
    """键值设置（单行覆盖式）。自动整理授权、同意时间等。"""

    __tablename__ = "app_settings"

    key = Column(String(100), primary_key=True)
    value = Column(Text, default="")
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class KnowledgeCategory(Base):
    """知识分类树。parent_id 为空表示顶层。

    created_by: ai（Agent 自动创建）/ manual（人工创建）。
    locked=True 时 Agent 不得再修改其归属或自动重分类。
    自动分类优先复用同名同父级分类，避免近义 / 过细的重复文件夹。
    """

    __tablename__ = "knowledge_categories"
    __table_args__ = (
        UniqueConstraint("parent_id", "name", name="uq_category_parent_name"),
    )

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(120), nullable=False)
    parent_id = Column(Integer, nullable=True, index=True)
    slug = Column(String(160), default="")
    description = Column(String(500), default="")
    created_by = Column(String(20), default="ai")
    locked = Column(Boolean, default=False)
    sort_order = Column(Integer, default=0)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class IngestJob(Base):
    """资料自动处理任务（持久化队列）。

    status: queued / processing / completed / partial / failed / paused / cancelled
    stage:  任务级阶段，用于阶段级断点续处理：
            parse → index → classify → summarize → relate → done
    """

    __tablename__ = "ingest_jobs"

    id = Column(Integer, primary_key=True, index=True)
    library_file_id = Column(Integer, nullable=True, index=True)
    # 来源：file（资料库文件）/ legacy_note（旧 PDF 笔记）/ legacy_article / text（粘贴）
    source_kind = Column(String(30), default="file")
    source_id = Column(Integer, nullable=True)
    sha256 = Column(String(64), nullable=True, index=True)
    status = Column(String(20), default="queued", index=True)
    stage = Column(String(20), default="parse")
    attempts = Column(Integer, default=0, nullable=False)
    max_attempts = Column(Integer, default=5, nullable=False)
    next_run_at = Column(DateTime, default=utcnow, index=True)
    locked_until = Column(DateTime, nullable=True)
    worker_id = Column(String(80), default="")
    error = Column(Text, default="")
    result_document_id = Column(Integer, nullable=True)
    # 该任务已消耗的 token（按资料级预算控制）
    tokens_used = Column(Integer, default=0)
    # 阶段结果缓存：上游已返回但本地尚未完成阶段提交时写入，重试直接复用，
    # 避免「上游已收费、本地结果没落库」导致重复调用扣费。
    classify_cache = Column(Text, default="")
    summarize_cache = Column(Text, default="")
    # 最近一次心跳（长任务刷新锁，便于多 Worker / 运维判断存活）
    heartbeat_at = Column(DateTime, nullable=True)
    # 用户主动发起（批量授权）还是自动触发
    triggered_by = Column(String(20), default="auto")
    created_at = Column(DateTime, default=utcnow, index=True)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)


class AiBudgetReservation(Base):
    """跨进程 AI 预算预留（v1.8.0 收口）。

    API 与 Worker 是独立进程，进程内 dict 无法共享每日预算。本表用
    BEGIN IMMEDIATE 在同一事务里检查「已用 + 有效预留」再插入，跨进程原子。
    预留带 TTL，进程崩溃后自动过期，不会永久占用预算。
    """

    __tablename__ = "ai_budget_reservations"

    id = Column(Integer, primary_key=True, index=True)
    rid = Column(String(64), nullable=False, unique=True, index=True)
    owner = Column(String(120), default="")
    user_id = Column(Integer, default=0)
    tokens = Column(Integer, default=0)
    cost = Column(Float, default=0.0)
    created_at = Column(DateTime, default=utcnow, index=True)
    expires_at = Column(DateTime, index=True)


class Document(Base):
    """文档解析结果。完整提取文本持久化到 full_text（供检索与原文核对）。"""

    __tablename__ = "documents"

    id = Column(Integer, primary_key=True, index=True)
    library_file_id = Column(Integer, nullable=True, index=True)
    source_kind = Column(String(30), default="file")
    # 非文件来源（knowledge_note）指向 KnowledgeNote.id，便于追溯
    source_id = Column(Integer, nullable=True, index=True)
    index_version = Column(String(80), default="")
    title = Column(String(255), default="")
    original_name = Column(String(255), default="")
    sha256 = Column(String(64), nullable=True, index=True)
    ext = Column(String(20), default="")
    mime_type = Column(String(200), default="")
    # ok / partial / unsupported / failed
    parse_status = Column(String(20), default="ok")
    # 无法完整解析时的真实原因（绝不声称已理解）
    parse_note = Column(Text, default="")
    page_count = Column(Integer, default=0)
    char_count = Column(Integer, default=0)
    full_text = Column(Text, default="")
    # 结构锚点：[{page, section, char_start, char_end, ...}]
    structure = Column(JSON, default=list)
    indexed_at = Column(DateTime, nullable=True)
    embedding_status = Column(String(30), default="disabled")
    category_id = Column(Integer, nullable=True, index=True)
    ai_note_id = Column(Integer, nullable=True, index=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class DocumentChunk(Base):
    """文本分块，带来源定位（页码 / 章节 / 字符区间）。"""

    __tablename__ = "document_chunks"

    id = Column(Integer, primary_key=True, index=True)
    document_id = Column(Integer, nullable=False, index=True)
    ord = Column(Integer, default=0)
    text = Column(Text, default="")
    page_start = Column(Integer, nullable=True)
    page_end = Column(Integer, nullable=True)
    section = Column(String(300), default="")
    char_start = Column(Integer, default=0)
    char_end = Column(Integer, default=0)
    token_estimate = Column(Integer, default=0)
    created_at = Column(DateTime, default=utcnow)


class DocumentEmbedding(Base):
    """可选本地语义向量。vector 为 float32 小端字节串。

    只有真实本地 Embedding 模型可用时才会写入；默认关闭，不做任何伪造。
    """

    __tablename__ = "document_embeddings"
    __table_args__ = (
        UniqueConstraint("chunk_id", "model", name="uq_embedding_chunk_model"),
    )

    id = Column(Integer, primary_key=True, index=True)
    document_id = Column(Integer, nullable=False, index=True)
    chunk_id = Column(Integer, nullable=False, index=True)
    model = Column(String(120), nullable=False)
    dim = Column(Integer, default=0)
    vector = Column(LargeBinary)
    created_at = Column(DateTime, default=utcnow)


class KnowledgePoint(Base):
    """从资料中提取的知识点。source 标注由 AI 生成，可撤销。"""

    __tablename__ = "knowledge_points"

    id = Column(Integer, primary_key=True, index=True)
    document_id = Column(Integer, nullable=True, index=True)
    category_id = Column(Integer, nullable=True, index=True)
    title = Column(String(300), default="")
    content = Column(Text, default="")
    source_ref = Column(String(300), default="")  # 页码 / 章节等来源定位
    created_at = Column(DateTime, default=utcnow)


class DocumentRelation(Base):
    """资料关联（相关度）。双向各存一条，便于查询。"""

    __tablename__ = "document_relations"
    __table_args__ = (
        UniqueConstraint("src_document_id", "dst_document_id", name="uq_doc_relation"),
    )

    id = Column(Integer, primary_key=True, index=True)
    src_document_id = Column(Integer, nullable=False, index=True)
    dst_document_id = Column(Integer, nullable=False, index=True)
    score = Column(Float, default=0.0)
    reason = Column(String(500), default="")
    created_at = Column(DateTime, default=utcnow)


class AgentRun(Base):
    """一次 Agent 问答执行记录（含工具调用轨迹）。"""

    __tablename__ = "agent_runs"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, nullable=False, index=True)
    conversation_id = Column(Integer, nullable=True)
    question = Column(Text, default="")
    answer = Column(Text, default="")
    # 引用的真实来源：[{document_id, title, page, section, chunk_id}]
    citations = Column(JSON, default=list)
    status = Column(String(20), default="running")
    tool_calls = Column(Integer, default=0)
    prompt_tokens = Column(Integer, default=0)
    completion_tokens = Column(Integer, default=0)
    cached_tokens = Column(Integer, default=0)
    total_tokens = Column(Integer, default=0)
    estimated_cost = Column(Float, default=0.0)
    error = Column(Text, default="")
    created_at = Column(DateTime, default=utcnow, index=True)
    finished_at = Column(DateTime, nullable=True)


class AgentToolCall(Base):
    """Agent 单次工具调用记录：名称、参数、结果摘要、耗时。"""

    __tablename__ = "agent_tool_calls"

    id = Column(Integer, primary_key=True, index=True)
    run_id = Column(Integer, nullable=False, index=True)
    step = Column(Integer, default=0)
    tool_name = Column(String(80), default="")
    arguments = Column(JSON, default=dict)
    result_summary = Column(Text, default="")
    ok = Column(Boolean, default=True)
    duration_ms = Column(Integer, default=0)
    created_at = Column(DateTime, default=utcnow)


V180_TABLES = (
    "app_settings",
    "knowledge_categories",
    "ingest_jobs",
    "documents",
    "document_chunks",
    "document_embeddings",
    "knowledge_points",
    "document_relations",
    "agent_runs",
    "agent_tool_calls",
    "ai_budget_reservations",
)
