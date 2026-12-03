"""v1.8.0 知识索引与检索。

方案：SQLite FTS5 全文索引 + 中文逐字归一。

* 中文没有空格分词，FTS5 默认 tokenizer 会把连续汉字当一个 token，短查询 / 同义
  查询很难命中。这里在入库前把每个汉字拆成独立 token（「知识库」→「知 识 库」），
  查询时把连续汉字写成短语（`"知 识 库"`），从而同时支持短词与连续短语匹配；
* 英文 / 数字按整词匹配；
* FTS 无结果时回退 LIKE 子串匹配，保证短查询可用；
* 可选本地语义向量见 embeddings.py；未启用时检索 = FTS + AI 查询扩展，绝不伪造向量。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models import utcnow

CJK_RANGES = (
    r"㐀-䶿"
    r"一-鿿"
    r"豈-﫿"
    r"぀-ヿ"
    r"가-힯"
)
_CJK_RE = re.compile(f"[{CJK_RANGES}]")
_CJK_RUN_RE = re.compile(f"[{CJK_RANGES}]+")
_TERM_RE = re.compile(f"[{CJK_RANGES}]+|[A-Za-z0-9_]+")

# 常见停用词（中文二元组筛选用），避免关键词全是「我们」「可以」之类
STOPWORDS = {
    "我们", "你们", "他们", "这个", "那个", "什么", "怎么", "可以", "如果",
    "因为", "所以", "没有", "就是", "这些", "那些", "以及", "或者", "但是",
    "一个", "一种", "通过", "进行", "使用", "需要", "已经", "可能", "对于",
    "不是", "还是", "然后", "其中", "这样", "那样", "自己", "这里", "那里",
}

CHUNK_TARGET = 900
CHUNK_OVERLAP = 120

# 索引版本：分块 / 归一算法变化时提升，便于识别需要重建的旧索引。
INDEX_VERSION = "fts-cjk-v1"


def normalize_fts(value: str) -> str:
    """把文本转成 FTS 可用的归一形式：汉字逐字分开、小写。"""
    if not value:
        return ""
    chars: list[str] = []
    for ch in value.lower():
        if _CJK_RE.match(ch):
            chars.append(f" {ch} ")
        else:
            chars.append(ch)
    return re.sub(r"\s+", " ", "".join(chars)).strip()


def fts_query(value: str) -> str:
    """把用户查询转成 FTS5 MATCH 表达式。返回空串表示无法构成查询。"""
    parts: list[str] = []
    for run in _TERM_RE.findall(value or ""):
        if _CJK_RE.match(run[0]):
            # 连续汉字 → 短语，要求相邻
            parts.append('"' + " ".join(run) + '"')
        else:
            parts.append('"' + run.replace('"', "") + '"')
    return " AND ".join(parts)


_FTS_READY = False


def ensure_fts_schema(engine) -> None:
    """创建 FTS5 虚拟表（幂等）。SQLite 未启用 FTS5 时安静跳过，检索回退 LIKE。"""
    global _FTS_READY
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5("
                "fts_text, chunk_id UNINDEXED, document_id UNINDEXED, "
                "tokenize='unicode61')"
            )
        _FTS_READY = True
    except Exception:
        # 极少数 SQLite 未编译 FTS5；此时 search_chunks 会走 LIKE 回退
        _FTS_READY = False


def fts_ready() -> bool:
    return _FTS_READY


@dataclass
class ChunkDraft:
    text: str
    page_start: int | None
    page_end: int | None
    section: str
    char_start: int
    char_end: int
    token_estimate: int


def _split_segment(seg_text: str, target: int, overlap: int) -> list[tuple[int, int]]:
    """把一段文本按段落切成 [(start, end)] 字符区间。"""
    spans: list[tuple[int, int]] = []
    n = len(seg_text)
    start = 0
    while start < n:
        end = min(n, start + target)
        if end < n:
            # 尽量在换行处断开
            nl = seg_text.rfind("\n", start + target // 2, end)
            if nl != -1:
                end = nl + 1
        spans.append((start, end))
        if end >= n:
            break
        start = max(end - overlap, start + 1)
    return spans


def chunk_segments(segments, target: int = CHUNK_TARGET, overlap: int = CHUNK_OVERLAP):
    """把解析段切成带来源锚点的分块。segments 为 parsing.Segment 列表。"""
    drafts: list[ChunkDraft] = []
    cursor = 0
    for seg in segments:
        seg_text = seg.text or ""
        if not seg_text.strip():
            cursor += len(seg_text) + 2
            continue
        for local_start, local_end in _split_segment(seg_text, target, overlap):
            piece = seg_text[local_start:local_end].strip()
            if not piece:
                continue
            # 去掉 leading strip 造成的偏移误差可接受（引用按页/章节定位为主）
            drafts.append(
                ChunkDraft(
                    text=piece,
                    page_start=getattr(seg, "page", None),
                    page_end=getattr(seg, "page", None),
                    section=getattr(seg, "section", "") or "",
                    char_start=cursor + local_start,
                    char_end=cursor + local_end,
                    token_estimate=max(1, len(piece) // 2),
                )
            )
        cursor += len(seg_text) + 2
    return drafts


def write_document_index(db: Session, document_id: int, drafts: list[ChunkDraft], engine=None) -> list[int]:
    """写入分块并重建 FTS 索引。返回 chunk id 列表。"""
    from app.kb_models import DocumentChunk

    engine = engine or db.get_bind()
    db.query(DocumentChunk).filter(DocumentChunk.document_id == document_id).delete()
    db.flush()

    rows = []
    chunk_ids: list[int] = []
    for ord_i, d in enumerate(drafts):
        row = DocumentChunk(
            document_id=document_id,
            ord=ord_i,
            text=d.text,
            page_start=d.page_start,
            page_end=d.page_end,
            section=d.section[:300],
            char_start=d.char_start,
            char_end=d.char_end,
            token_estimate=d.token_estimate,
        )
        db.add(row)
        rows.append((row, d))
    db.flush()
    for row, _d in rows:
        chunk_ids.append(row.id)

    # 重建 FTS：必须走同一个 ORM 连接（SQLite 同一时刻只有一个写事务，
    # 另开连接写 FTS 会和本会话的写锁互相等待）。
    if _FTS_READY:
        db.execute(
            text("DELETE FROM chunk_fts WHERE document_id = :d"), {"d": document_id}
        )
        for row in rows:
            db.execute(
                text(
                    "INSERT INTO chunk_fts (fts_text, chunk_id, document_id) "
                    "VALUES (:t, :c, :d)"
                ),
                {"t": normalize_fts(row[0].text), "c": row[0].id, "d": document_id},
            )
    return chunk_ids


def delete_document_index(db: Session, document_id: int, engine=None) -> None:
    from app.kb_models import DocumentChunk

    db.query(DocumentChunk).filter(DocumentChunk.document_id == document_id).delete()
    if _FTS_READY:
        db.execute(
            text("DELETE FROM chunk_fts WHERE document_id = :d"), {"d": document_id}
        )


def _row_to_hit(row, score: float) -> dict:
    return {
        "chunk_id": row.id,
        "document_id": row.document_id,
        "text": row.text,
        "page_start": row.page_start,
        "page_end": row.page_end,
        "section": row.section,
        "char_start": row.char_start,
        "char_end": row.char_end,
        "score": score,
    }


def search_chunks(
    db: Session,
    query: str,
    limit: int = 8,
    document_ids: list[int] | None = None,
) -> list[dict]:
    """全文检索分块。返回带来源定位的命中列表，按相关度降序。"""
    from app.kb_models import DocumentChunk

    query = (query or "").strip()
    if not query:
        return []
    engine = db.get_bind()
    hits: list[dict] = []
    expr = fts_query(query)
    if expr:
        sql = (
            "SELECT chunk_id, bm25(chunk_fts) AS rank FROM chunk_fts "
            "WHERE chunk_fts MATCH ?"
        )
        params: list = [expr]
        if document_ids:
            placeholders = ",".join("?" for _ in document_ids)
            sql += f" AND document_id IN ({placeholders})"
            params.extend(document_ids)
        sql += " ORDER BY rank LIMIT ?"
        params.append(max(limit * 3, limit))
        try:
            with engine.connect() as conn:
                raw = conn.exec_driver_sql(sql, tuple(params)).fetchall()
            if raw:
                id_to_rank = {r[0]: -float(r[1]) for r in raw}  # bm25 越小越好 → 取负
                rows = (
                    db.query(DocumentChunk)
                    .filter(DocumentChunk.id.in_(list(id_to_rank)))
                    .all()
                )
                for row in rows:
                    hits.append(_row_to_hit(row, id_to_rank.get(row.id, 0.0)))
                hits.sort(key=lambda h: h["score"], reverse=True)
        except Exception:
            hits = []

    if not hits:
        # LIKE 回退：短查询 / 中文连续串在 FTS 未命中时兜底
        like = f"%{query}%"
        q = db.query(DocumentChunk).filter(DocumentChunk.text.like(like))
        if document_ids:
            q = q.filter(DocumentChunk.document_id.in_(document_ids))
        for row in q.limit(limit).all():
            hits.append(_row_to_hit(row, 0.0))

    return hits[:limit]


def top_terms(value: str, limit: int = 12) -> list[str]:
    """粗粒度关键词（中文二元组 + 英文词），用于相关资料推荐。"""
    freq: dict[str, int] = {}
    for run in _CJK_RUN_RE.findall(value or ""):
        if len(run) == 1:
            continue
        for i in range(len(run) - 1):
            gram = run[i : i + 2]
            if gram in STOPWORDS:
                continue
            freq[gram] = freq.get(gram, 0) + 1
    for word in re.findall(r"[A-Za-z][A-Za-z0-9_]{2,}", value or ""):
        w = word.lower()
        if w in STOPWORDS:
            continue
        freq[w] = freq.get(w, 0) + 1
    ranked = sorted(freq.items(), key=lambda kv: (-kv[1], kv[0]))
    return [term for term, _ in ranked[:limit]]


def mark_indexed(db: Session, document_id: int) -> None:
    from app.kb_models import Document

    doc = db.get(Document, document_id)
    if doc is not None:
        doc.indexed_at = utcnow()
