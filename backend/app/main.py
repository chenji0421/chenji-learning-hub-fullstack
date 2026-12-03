"""Chenji Learning Hub API 入口。

启动：
    cd backend
    uvicorn app.main:app --reload
"""
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import kb_models  # noqa: F401  （注册 v1.8.0 新表，必须在 create_all 之前）
from app.config import LIBRARY_UPLOAD_DIR, NOTES_UPLOAD_DIR, settings
from app.database import (
    Base,
    engine,
    run_migrations,
    run_v170_migrations,
    run_v180_migrations,
)
from app.routers import (
    about_profile,
    agent,
    ai,
    articles,
    auth,
    body_weight,
    diet_records,
    exercise_records,
    health,
    knowledge,
    library,
    notes,
    plans,
    sleep_records,
    sprint,
)

# 第一版直接建表即可；内容变复杂后再引入 Alembic 做迁移
Base.metadata.create_all(bind=engine)

# 轻量幂等迁移：给已有库补上本地账号登录字段（全新库由上面建表即可，这里自动跳过）
run_migrations()

# v1.7.0 幂等迁移：首页可编辑字段 + 旧文章 / PDF 笔记迁移为统一知识笔记
run_v170_migrations()

# v1.8.0 幂等迁移：AI 授权标记列 + FTS 索引 + 默认设置
run_v180_migrations()

# 确保上传目录存在（学习笔记 PDF、资料库文件）
NOTES_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
LIBRARY_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(
    title="Chenji Learning Hub API",
    description="访客看文章和计划，管理员用本站账号 + 密码登录后管理内容。",
    version="0.1.0",
)

# CORS 白名单：开发默认放行 localhost；部署时通过 FRONTEND_URL 添加线上前端域名
allow_origins = list(settings.cors_origins)
if settings.frontend_url and settings.frontend_url not in allow_origins:
    allow_origins.append(settings.frontend_url)

_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_allowed_origins_norm = {
    f"{urlparse(o).scheme}://{urlparse(o).netloc}" for o in allow_origins
}


def _origin_matches(value: str) -> bool:
    parsed = urlparse(value)
    return f"{parsed.scheme}://{parsed.netloc}" in _allowed_origins_norm


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    """跨站写入防护 + 通用安全响应头。

    * 写操作若携带 Origin / Referer，必须精确等于本站来源（Cookie 认证下防 CSRF）；
    * 缺失 Origin / Referer 时不拦截非浏览器客户端（curl / 测试），
      浏览器跨站 POST 一定会带 Origin，因此仍会被挡住；
    * 所有响应加 X-Content-Type-Options: nosniff，避免浏览器猜类型后执行上传内容。
    """
    if request.method in _UNSAFE_METHODS and request.url.path.startswith("/api/"):
        origin = request.headers.get("origin")
        if origin is not None:
            if origin.strip().lower() == "null" or not _origin_matches(origin):
                return JSONResponse({"detail": "跨站请求已被拒绝"}, status_code=403)
        else:
            referer = request.headers.get("referer")
            if referer and not _origin_matches(referer):
                return JSONResponse({"detail": "跨站请求已被拒绝"}, status_code=403)
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


# CORS 最后加入，保证是最外层中间件：预检与错误响应都带正确的跨域头
app.add_middleware(
    CORSMiddleware,
    allow_origins=allow_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _legacy_writes_disabled(request: Request) -> None:
    """旧文章 / 学习笔记写入接口已由知识笔记取代，禁止再写，避免双份数据分叉。"""
    if request.method in _UNSAFE_METHODS:
        raise HTTPException(
            status_code=410,
            detail="旧的写文章 / 学习笔记接口已停用，请使用「知识笔记」和「资料库」。",
        )


app.include_router(health.router)
app.include_router(auth.router)
# 旧表只保留只读（历史深链 / 归档查看），写入一律 410
app.include_router(articles.router, dependencies=[Depends(_legacy_writes_disabled)])
app.include_router(plans.router)
app.include_router(notes.router, dependencies=[Depends(_legacy_writes_disabled)])
app.include_router(sprint.router)
app.include_router(body_weight.router)
app.include_router(exercise_records.router)
app.include_router(sleep_records.router)
app.include_router(diet_records.router)
app.include_router(about_profile.router)
app.include_router(library.router)
app.include_router(knowledge.router)
app.include_router(ai.router)
app.include_router(agent.router)


@app.get("/")
def root():
    return {"message": "Chenji Learning Hub API 运行中", "docs": "/docs"}
