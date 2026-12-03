# -*- coding: utf-8 -*-
"""浏览器端到端验证（Playwright + Chromium，真实后端 + 已构建前端）。

覆盖：管理员登录、四入口导航、深浅色切换、移动端抽屉、资料库上传、
知识库页面、知识 Agent 未配置状态。截图保存到 tests/v180_live/screenshots/。

AI 流式输出 / 停止生成依赖真实额度，由 run_agent_live_smoke.py 在 API 层验证；
本脚本不消耗任何 AI 额度。
"""
import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="chl_e2e_"))
BACKEND_PORT = 18000
FRONTEND_PORT = 4173
BACKEND_URL = f"http://127.0.0.1:{BACKEND_PORT}"
FRONTEND_URL = f"http://127.0.0.1:{FRONTEND_PORT}"
SHOTS = Path(__file__).resolve().parent / "screenshots"
SHOTS.mkdir(exist_ok=True)

STUB_PORT = 18001
os.environ.update({
    "DATABASE_URL": f"sqlite:///{TMP}/e2e.db",
    "DATA_DIR": str(TMP / "data"),
    "AI_ENABLED": "true",
    "DEEPSEEK_API_KEY": "stub-key-not-real",
    "DEEPSEEK_BASE_URL": f"http://127.0.0.1:{STUB_PORT}",
    "DEEPSEEK_MODEL": "deepseek-flash",
    "AUTH_SECRET": "e2e-secret-not-production-0123456789abcdef",
    "FRONTEND_URL": FRONTEND_URL,
    "COOKIE_SECURE": "false",
    "CORS_ORIGINS": f'["{FRONTEND_URL}"]',
    "INGEST_OCR_ENABLED": "false",
    "AGENT_QUERY_EXPANSION": "false",
})
sys.path.insert(0, str(REPO / "backend"))

from app.database import Base, SessionLocal, engine  # noqa: E402
import app.kb_models  # noqa: F401,E402
from app.models import User  # noqa: E402
from app.security import hash_password  # noqa: E402
from app.services import indexing, ingest  # noqa: E402
from app.kb_models import IngestJob  # noqa: E402

PASSWORD = "E2e-passw0rd!"


class StubLLMHandler(BaseHTTPRequestHandler):
    """OpenAI 兼容 stub：分类 / 摘要 / Agent 工具调用，不访问外网。"""

    def log_message(self, *args):  # 静默
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            payload = {}
        messages = payload.get("messages") or []
        tools = payload.get("tools")
        system = (messages[0].get("content") or "") if messages else ""
        usage = {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70}
        if "知识整理助手" in system:
            content = json.dumps(
                {"path": ["测试", "自动分类"], "tags": ["测试", "量子"]},
                ensure_ascii=False,
            )
        elif "学习资料整理助手" in system:
            content = json.dumps(
                {
                    "title": "量子纠缠测试笔记",
                    "summary": "介绍量子纠缠的基本概念。",
                    "tags": ["测试", "量子"],
                    "keypoints": [
                        {"title": "纠缠", "content": "两个粒子的关联。", "source_ref": "第 1 页"}
                    ],
                    "note_markdown": "# 量子纠缠\n\n两个粒子的关联。",
                },
                ensure_ascii=False,
            )
        elif tools:
            used_tool = any(m.get("role") == "tool" for m in messages)
            if used_tool:
                content = "根据资料，量子纠缠描述两个粒子之间的关联（第 1 页）。"
                message = {"role": "assistant", "content": content}
            else:
                message = {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_e2e_1",
                            "type": "function",
                            "function": {
                                "name": "search_knowledge",
                                "arguments": json.dumps({"query": "量子纠缠"}, ensure_ascii=False),
                            },
                        }
                    ],
                }
            return self._send(message, usage)
        else:
            content = "OK"
        return self._send({"role": "assistant", "content": content}, usage)

    def _send(self, message, usage):
        body = json.dumps(
            {
                "id": "stub",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                "usage": usage,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start_stub():
    server = ThreadingHTTPServer(("127.0.0.1", STUB_PORT), StubLLMHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def process_pending_jobs():
    db = SessionLocal()
    try:
        ids = [
            r[0]
            for r in db.query(IngestJob.id)
            .filter(IngestJob.status == "queued")
            .order_by(IngestJob.id.asc())
            .all()
        ]
    finally:
        db.close()
    for jid in ids:
        ingest.process_job(jid)
    return len(ids)


def seed_admin():
    Base.metadata.create_all(bind=engine)
    indexing.ensure_fts_schema(engine)
    db = SessionLocal()
    try:
        u = db.query(User).filter(User.username == "e2e_admin").first()
        if u is None:
            u = User(username="e2e_admin", is_admin=True, password_hash=hash_password(PASSWORD))
            db.add(u)
            db.commit()
        ingest.set_auto_ingest(db, True)
        db.commit()
    finally:
        db.close()


def wait_backend(timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        try:
            with urllib.request.urlopen(BACKEND_URL + "/api/health", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(1)
    raise RuntimeError("后端未就绪")


def make_upload_samples(tmp: Path):
    """生成真实可解析的上传样本：>1MB PDF（覆盖宿主机 nginx 默认 1MB 限制）、PNG、WebP。"""
    from PIL import Image, ImageDraw
    from pypdf import PdfWriter

    pdf = tmp / "e2e-large.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    # 用大块元数据把文件撑到 1MB 以上，模拟用户真实的教材 / 扫描件体积。
    writer.add_metadata({"/Title": "E2E large upload", "/Subject": "A" * 1_300_000})
    with open(pdf, "wb") as fh:
        writer.write(fh)

    img = Image.new("RGB", (900, 640), (250, 250, 250))
    draw = ImageDraw.Draw(img)
    draw.rectangle((40, 40, 860, 600), outline=(30, 30, 30), width=4)
    draw.text((80, 120), "E2E SCREENSHOT 2026", fill=(20, 20, 20))
    draw.text((80, 180), "OCR sample: Arduino sensor pinout", fill=(20, 20, 20))
    png = tmp / "e2e-shot.png"
    img.save(png)
    jpg = tmp / "e2e-shot.jpg"
    img.save(jpg, "JPEG", quality=90)

    webp = tmp / "e2e-shot.webp"
    try:
        img.save(webp, "WEBP")
    except Exception:
        webp = None
    return pdf, png, webp, jpg


def main() -> int:
    from playwright.sync_api import sync_playwright

    seed_admin()
    stub = start_stub()
    backend = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(BACKEND_PORT)],
        cwd=str(REPO / "backend"), env=os.environ.copy(),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    frontend = subprocess.Popen(
        [sys.executable, "-m", "http.server", str(FRONTEND_PORT),
         "--bind", "127.0.0.1", "--directory", str(REPO / "frontend" / "dist")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        wait_backend()
        time.sleep(1)
        with sync_playwright() as p:
            channel = os.environ.get("PW_CHANNEL") or None
            browser = p.chromium.launch(channel=channel) if channel else p.chromium.launch()

            # ---------- 桌面端 ----------
            ctx = browser.new_context(viewport={"width": 1440, "height": 960})
            page = ctx.new_page()
            page.goto(FRONTEND_URL + "/#/login", wait_until="networkidle")
            page.fill("input[name=username]", "e2e_admin")
            page.fill("input[name=password]", PASSWORD)
            page.click("button[type=submit]")
            page.wait_for_function("window.location.hash.startsWith('#/admin')", timeout=15000)
            print("login ok")

            page.goto(FRONTEND_URL + "/#/", wait_until="networkidle")
            page.wait_for_timeout(1200)
            nav_text = page.locator(".sidebar-nav").inner_text()
            sidebar_text = page.locator(".sidebar").inner_text()
            for label in ("首页", "资料库", "知识库", "知识 Agent"):
                assert label in nav_text, f"缺少导航：{label}"
            for gone in ("音乐", "游戏", "友人", "工具箱"):
                assert gone not in nav_text, f"已下线入口仍然存在：{gone}"
            assert "个人账户" in sidebar_text or "退出" in sidebar_text, "登录状态未保持"
            box = page.locator(".sidebar").bounding_box()
            assert box and box["width"] >= 200, f"桌面端侧栏宽度异常：{box}"
            assert page.locator(".sidebar-nav-label").first.is_visible(), "侧栏分组标题被裁切"
            print("desktop nav ok; sidebar width", round(box["width"]))

            theme_before = page.evaluate("document.documentElement.dataset.theme")
            page.click(".topbar-theme")
            page.wait_for_timeout(400)
            theme_after = page.evaluate("document.documentElement.dataset.theme")
            assert theme_before != theme_after, "深浅色切换无效"
            print("theme toggle ok:", theme_before, "->", theme_after)
            page.screenshot(path=str(SHOTS / "desktop-home.png"), full_page=True)

            # 资料库：批量上传 + 粘贴文字
            page.goto(FRONTEND_URL + "/#/library", wait_until="networkidle")
            page.wait_for_timeout(800)
            sample1 = TMP / "e2e-quantum.md"
            sample1.write_text(
                "# 量子纠缠测试资料\n\n量子纠缠描述两个粒子之间的关联，第 1 页给出定义。",
                encoding="utf-8",
            )
            sample2 = TMP / "e2e-second.md"
            sample2.write_text("# 第二份资料\n\n用于验证批量上传。", encoding="utf-8")
            inputs = page.locator("input[type=file]")
            assert inputs.count() >= 1, "资料库缺少上传控件"
            inputs.first.set_input_files([str(sample1), str(sample2)])
            page.wait_for_timeout(2500)
            body = page.locator("body").inner_text()
            assert "e2e-quantum" in body and "e2e-second" in body, "批量上传后列表不完整"
            print("batch upload ok")

            page.get_by_role("button", name="粘贴文字").click()
            page.fill('input[placeholder="例如：Arduino 资料摘录"]', "粘贴测试资料")
            page.fill(".modal textarea", "粘贴的文本：傅里叶变换用于频域分析。")
            page.locator(".modal-foot .btn-primary").click()
            page.wait_for_timeout(1500)
            assert "粘贴测试资料" in page.locator("body").inner_text(), "粘贴文字未出现在资料列表"
            print("paste text ok")

            # v1.8.1：资料库文件夹树（新建子文件夹 / 缩进 / 更多菜单）
            page.get_by_role("button", name="新建文件夹").click()
            page.wait_for_selector(".modal input", timeout=10000)
            page.locator(".modal input").first.fill("E2E顶级")
            page.locator(".modal-foot .btn-primary").click()
            page.wait_for_timeout(1000)
            assert "E2E顶级" in page.locator("body").inner_text(), "新建文件夹未出现"
            page.locator(".library-folder-row", has_text="E2E顶级").locator(
                ".cat-more > .icon-btn"
            ).first.click()
            page.get_by_role("button", name="新建子文件夹").click()
            page.wait_for_selector(".modal input", timeout=10000)
            page.locator(".modal input").first.fill("E2E子级")
            page.locator(".modal-foot .btn-primary").click()
            page.wait_for_timeout(1000)
            assert "E2E子级" in page.locator("body").inner_text(), "新建子文件夹未出现"
            child_style = page.locator(
                ".library-folder-row", has_text="E2E子级"
            ).get_attribute("style") or ""
            assert "padding-left" in child_style and "padding-left: 0px" not in child_style, (
                f"子文件夹没有缩进：{child_style}"
            )
            page.locator(".library-folder-row", has_text="E2E子级").locator(
                ".cat-more > .icon-btn"
            ).first.click()
            page.get_by_role("button", name="重命名").click()
            page.wait_for_selector(".modal input", timeout=10000)
            page.locator(".modal-foot .btn").first.click()
            page.wait_for_timeout(300)
            print("library folder tree ok")
            processed = process_pending_jobs()
            assert processed >= 2, f"自动整理队列异常：{processed}"
            print("auto ingest jobs processed:", processed)
            page.screenshot(path=str(SHOTS / "desktop-library.png"), full_page=True)

            page.goto(FRONTEND_URL + "/#/knowledge", wait_until="networkidle")
            page.wait_for_timeout(800)
            assert "量子纠缠测试笔记" in page.locator("body").inner_text(), "自动生成的知识笔记未出现"
            page.screenshot(path=str(SHOTS / "desktop-knowledge.png"), full_page=True)
            print("knowledge note ok")

            # 知识 Agent：自动整理成果 / 分类重命名 / 全库提问 / 工具轨迹 / 引用原文
            page.goto(FRONTEND_URL + "/#/ai", wait_until="networkidle")
            page.wait_for_timeout(1200)
            ai_text = page.locator("body").inner_text()
            assert "知识 Agent" in ai_text
            assert "还没有已整理的资料" not in ai_text, "自动整理结果未显示"
            assert "量子" in ai_text or "e2e-quantum" in ai_text
            assert "自动整理" in ai_text

            # 真实上传：>1MB PDF + PNG + WebP（走页面隐藏 input，等同点击选择文件）
            pdf, png, webp, jpg = make_upload_samples(TMP)
            assert pdf.stat().st_size > 1_000_000, f"测试 PDF 未超过 1MB：{pdf.stat().st_size}"
            agent_files = [pdf, png, jpg] + ([webp] if webp else [])
            page.locator(".ai-page input[type=file]").first.set_input_files(
                [str(p) for p in agent_files]
            )
            page.wait_for_function(
                "(n) => document.body.innerText.includes(`已上传 ${n} 份资料`)",
                arg=len(agent_files),
                timeout=180000,
            )
            print(
                "agent upload ok:",
                [(p.name, p.stat().st_size) for p in agent_files],
            )

            # Ctrl+V 粘贴剪贴板截图：用真实 paste 事件携带 image/png
            png_b64 = base64.b64encode(png.read_bytes()).decode()
            page.evaluate(
                """
                (b64) => {
                  const bin = atob(b64);
                  const bytes = new Uint8Array(bin.length);
                  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
                  const dt = new DataTransfer();
                  dt.items.add(new File([bytes], "clipboard-shot.png", { type: "image/png" }));
                  const ev = new Event("paste", { bubbles: true, cancelable: true });
                  Object.defineProperty(ev, "clipboardData", { value: dt });
                  document.querySelector(".ai-page").dispatchEvent(ev);
                }
                """,
                png_b64,
            )
            page.wait_for_function(
                "() => document.body.innerText.includes('已上传 1 份资料')", timeout=60000
            )
            assert "粘贴截图" in page.locator("body").inner_text() or "已上传 1 份资料" in page.locator("body").inner_text()
            print("clipboard image paste ok")

            # nginx 413（HTML 错误页）必须转成清晰中文，而不是“请求失败（413）”
            page.route(
                "**/api/admin/library/upload",
                lambda route: route.fulfill(
                    status=413,
                    content_type="text/html; charset=utf-8",
                    body="<html><body><h1>413 Request Entity Too Large</h1></body></html>",
                ),
            )
            page.locator(".ai-page input[type=file]").first.set_input_files([str(png)])
            page.wait_for_function(
                "() => document.body.innerText.includes('文件过大')", timeout=30000
            )
            page.unroute("**/api/admin/library/upload")
            page.screenshot(path=str(SHOTS / "desktop-agent-413.png"), full_page=True)
            print("413 error hint ok")

            queued = process_pending_jobs()
            assert queued >= len(agent_files) + 1, f"上传后自动入队数量不足：{queued}"
            print("uploaded files auto-ingested:", queued)
            page.wait_for_timeout(1500)
            page.screenshot(path=str(SHOTS / "desktop-agent-uploads.png"), full_page=True)

            # v1.8.1：真正的多级分类树（缩进 / 菜单重命名 / 移动弹窗 / 整理预览）
            page.wait_for_selector(".cat-tree .cat-tree-item", timeout=20000)
            items = page.locator(".cat-tree .cat-tree-item")
            assert items.count() >= 2, "分类树节点不足"
            pads = [
                items.nth(i).get_attribute("style") or ""
                for i in range(items.count())
            ]
            assert any("padding-left: 24px" in p or "padding-left: 40px" in p for p in pads), (
                f"分类树没有多级缩进：{pads[:5]}"
            )
            page.locator(".cat-tree-item", has_text="自动分类").locator(
                ".cat-more > .icon-btn"
            ).first.click()
            page.once("dialog", lambda d: d.accept("测试分类新名"))
            page.get_by_role("button", name="重命名").click()
            page.wait_for_timeout(1200)
            assert "测试分类新名" in page.locator("body").inner_text(), "分类重命名未生效"
            print("category tree + rename ok")

            # 移动弹窗（选父分类）出现并可取消
            page.locator(".cat-tree-item", has_text="测试分类新名").locator(
                ".cat-more > .icon-btn"
            ).first.click()
            page.get_by_role("button", name="移到其他分类").click()
            page.wait_for_selector(".modal select", timeout=10000)
            page.locator(".modal-foot .btn").first.click()
            page.wait_for_timeout(300)
            print("category move dialog ok")

            # 全库整理：本地分析生成方案（不消耗额度）
            page.get_by_role("button", name="优化知识分类").click()
            page.wait_for_selector(".cat-optimize-modal", timeout=10000)
            page.get_by_role("button", name="本地分析（不耗额度）").click()
            page.wait_for_selector(".cat-optimize-plan", timeout=30000)
            page.screenshot(path=str(SHOTS / "desktop-category-optimize.png"), full_page=True)
            page.locator(".cat-optimize-modal .modal-head .icon-btn").click()
            page.wait_for_timeout(300)
            print("category optimize preview ok")

            page.fill(".ai-composer textarea", "量子纠缠是什么？请引用资料。")
            page.click(".ai-send")
            page.wait_for_selector(".agent-cite", timeout=30000)
            answer_text = page.locator(".ai-msg-assistant").last.inner_text()
            assert "根据资料" in answer_text, "Agent 未给出综合回答"
            page.locator(".agent-cite").first.click()
            page.wait_for_selector(".citation-view-text", timeout=10000)
            cite_text = page.locator(".citation-view-text").inner_text()
            assert "量子纠缠" in cite_text, f"引用原文不可见：{cite_text[:80]}"
            page.locator(".agent-tools summary").click()
            tools_text = page.locator(".agent-tools").inner_text()
            assert "search_knowledge" in tools_text, "工具执行记录缺失"
            assert "tokens" in page.locator("body").inner_text(), "用量信息缺失"
            print("ask + citations + tool trace ok")
            page.screenshot(path=str(SHOTS / "desktop-agent.png"), full_page=True)
            ctx.close()

            # ---------- 移动端 ----------
            mctx = browser.new_context(viewport={"width": 390, "height": 844},
                                       is_mobile=True, has_touch=True)
            mpage = mctx.new_page()
            mpage.goto(FRONTEND_URL + "/#/login", wait_until="networkidle")
            mpage.fill("input[name=username]", "e2e_admin")
            mpage.fill("input[name=password]", PASSWORD)
            mpage.click("button[type=submit]")
            mpage.wait_for_function("window.location.hash.startsWith('#/admin')", timeout=15000)
            mpage.goto(FRONTEND_URL + "/#/", wait_until="networkidle")
            mpage.click("[aria-label=菜单]")
            mpage.wait_for_timeout(500)
            assert mpage.locator(".mobile-open").count() >= 1 or "资料库" in mpage.locator("body").inner_text()
            mpage.screenshot(path=str(SHOTS / "mobile-drawer.png"), full_page=True)
            mpage.goto(FRONTEND_URL + "/#/ai", wait_until="networkidle")
            mpage.wait_for_timeout(800)
            mpage.screenshot(path=str(SHOTS / "mobile-agent.png"), full_page=True)
            # 横向溢出检查
            overflow = mpage.evaluate(
                "document.documentElement.scrollWidth - document.documentElement.clientWidth"
            )
            assert overflow <= 2, f"移动端存在横向溢出：{overflow}px"
            mctx.close()
            browser.close()
        print("BROWSER_E2E_PASS")
        return 0
    finally:
        try:
            stub.shutdown()
        except Exception:
            pass
        backend.terminate()
        frontend.terminate()
        try:
            backend.wait(timeout=10)
            frontend.wait(timeout=10)
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
