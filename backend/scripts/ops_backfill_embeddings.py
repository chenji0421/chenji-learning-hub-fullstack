# -*- coding: utf-8 -*-
"""生产存量向量增量补建（串行小批量，遵守 AI 授权边界）。

在容器内执行：
    docker exec chenji_hub_backend python scripts/ops_backfill_embeddings.py --batch 5
    docker exec chenji_hub_backend python scripts/ops_backfill_embeddings.py --dry-run

* 只补「已解析、有正文、有分块但缺少当前模型向量」的文档；
* 复用已提取文本与分块，不重新 OCR、不调用 DeepSeek；
* 跳过已撤回 AI 授权的文件 / 文件夹资料（access.document_ai_allowed）；
* 每次只处理 --batch 份，重复调用即可续跑；模型用完即卸，避免 OOM。

输出一行 JSON，便于运维工作流采集。返回码：0 全部成功；3 部分失败；2 模型不可用。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

# 容器内以 `python scripts/xxx.py` 运行时，sys.path[0] 是 scripts/，
# 需要把 /app/backend 加回来才能 import app。
_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

from app.database import SessionLocal
from app.kb_models import Document, DocumentChunk
from app.services import access, embeddings


def _excluded_ids(db) -> set[int]:
    out: set[int] = set()
    for (did,) in db.query(Document.id).all():
        doc = db.get(Document, did)
        if not access.document_ai_allowed(db, doc):
            out.add(did)
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch", type=int, default=5)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        status = embeddings.status()
        if not status.get("available"):
            print(json.dumps({
                "ok": False,
                "reason": status.get("reason") or "语义向量不可用",
                "semantic": status,
            }, ensure_ascii=False))
            return 2

        excluded = _excluded_ids(db)
        stale = embeddings.stale_document_ids(db, limit=1000, skip_ids=excluded)
        result = {
            "stale_allowed": len(stale),
            "excluded": len(excluded),
            "batch": max(1, int(args.batch)),
            "model": status.get("version", ""),
        }
        if args.dry_run:
            print(json.dumps(result, ensure_ascii=False))
            return 0

        done = ok = 0
        for did in stale[: max(1, int(args.batch))]:
            doc = db.get(Document, did)
            if doc is None:
                continue
            chunks = (
                db.query(DocumentChunk)
                .filter(DocumentChunk.document_id == did)
                .order_by(DocumentChunk.ord.asc())
                .all()
            )
            if not chunks:
                continue
            emb_status = embeddings.index_document(db, did, chunks)
            doc.embedding_status = emb_status
            db.commit()
            done += 1
            ok += 1 if emb_status == "ok" else 0

        remaining = embeddings.stale_document_ids(db, limit=1000, skip_ids=excluded)
        result.update(processed=done, ok=ok, remaining=len(remaining))
        print(json.dumps(result, ensure_ascii=False))
        return 0 if ok == done else 3
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
