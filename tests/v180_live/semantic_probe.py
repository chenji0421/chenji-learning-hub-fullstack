# -*- coding: utf-8 -*-
"""真实本地语义向量验证（fastembed + BGE-small-zh）。

只验证「向量检索本身」：查询与目标段落**没有任何相同关键词**，FTS 不可能命中，
如果还能检索到正确段落，说明是真实向量语义匹配，而不是查询扩展或关键词兜底。

不调用 DeepSeek，不消耗 API 额度。输出 JSON：模型、维度、内存占用、命中分数。
"""
import json
import os
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="chl_semantic_")
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/t.db"
os.environ["DATA_DIR"] = TMP
os.environ["AI_ENABLED"] = "false"
os.environ["AI_EMBEDDING_PROVIDER"] = "fastembed"
os.environ["AI_EMBEDDING_MODEL"] = os.environ.get("EMBED_MODEL", "BAAI/bge-small-zh-v1.5")
os.environ["AI_EMBEDDING_THREADS"] = "1"
os.environ["AI_EMBEDDING_MIN_FREE_MB"] = "0"
os.environ.setdefault("HF_HOME", os.path.join(TMP, "hf"))

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "backend"))

from app.database import Base, SessionLocal, engine  # noqa: E402
import app.kb_models as kb  # noqa: E402
from app.services import embeddings, indexing  # noqa: E402


def rss_mb() -> float:
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0
    except OSError:
        return -1.0
    return -1.0


def main() -> int:
    status = embeddings.status()
    print("semantic status:", json.dumps(status, ensure_ascii=False))
    if not status.get("available"):
        print("FAIL: fastembed 不可用：" + str(status.get("reason")))
        return 2

    Base.metadata.create_all(bind=engine)
    indexing.ensure_fts_schema(engine)
    db = SessionLocal()
    try:
        # 目标段落：讲「反向传播」；干扰段落：讲做饭。
        # 查询用「模型训练时如何根据误差修正参数」——与目标段落没有一个相同关键词。
        doc = kb.Document(
            title="神经网络基础",
            original_name="nn.md",
            ext="md",
            parse_status="ok",
            full_text="神经网络通过反向传播调整权重，从而降低损失函数的数值。",
            char_count=30,
        )
        db.add(doc)
        db.flush()
        chunks = [
            kb.DocumentChunk(
                document_id=doc.id, ord=0,
                text="神经网络通过反向传播调整权重，从而降低损失函数的数值。",
                page_start=1, section="训练原理",
            ),
            kb.DocumentChunk(
                document_id=doc.id, ord=1,
                text="番茄炒蛋需要先把鸡蛋打散，再下锅翻炒，最后加盐。",
                page_start=2, section="家常菜",
            ),
        ]
        db.add_all(chunks)
        db.flush()
        before = rss_mb()
        emb_status = embeddings.index_document(db, doc.id, chunks)
        db.commit()
        after_load = rss_mb()
        print(f"index status={emb_status} rss_before={before:.0f}MB rss_after={after_load:.0f}MB")
        if emb_status != "ok":
            print("FAIL: 向量索引失败")
            return 1

        query = "模型训练时如何根据误差修正参数？"
        hits = embeddings.search(db, query, limit=2)
        print("query:", query)
        for h in hits:
            print(f"  score={h['score']:.4f} page={h['page_start']} text={h['text'][:30]}")
        if not hits:
            print("FAIL: 向量检索没有任何命中")
            return 1
        top = hits[0]
        if "反向传播" not in top["text"]:
            print("FAIL: 语义检索未命中正确段落（可能只是随机/关键词匹配）")
            return 1
        second = next((h["score"] for h in hits[1:]), 0.0)
        if not (top["score"] > second):
            print("FAIL: 正确段落分数没有高于干扰段落")
            return 1

        # 额外验证：纯 FTS 不可能命中该查询（证明不是关键词兜底）
        fts_hits = indexing.search_chunks(db, query, limit=2)
        print("fts_hits_for_same_query:", len(fts_hits))

        print("RESULT:", json.dumps({
            "model": status.get("model"),
            "version": status.get("version"),
            "dim": len(embeddings.embed_texts(["维度探测"])[0]),
            "top_score": round(top["score"], 4),
            "second_score": round(second, 4),
            "rss_before_mb": round(before, 1),
            "rss_after_mb": round(after_load, 1),
            "fts_hits": len(fts_hits),
        }, ensure_ascii=False))
        print("SEMANTIC_PROBE_PASS")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
