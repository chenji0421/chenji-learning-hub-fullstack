"""v1.8.0 文档解析。

把上传资料提取成「带来源锚点的文本段」：

* 每段记录 page（页码）/ section（章节、幻灯片、工作表）等定位信息；
* 返回完整文本与结构锚点，供分块、全文索引与答案引用使用；
* 解析不可信文件时限制文件大小、解压体积、页数、字符数与执行时间；
* 不执行上传的代码 / 宏；归档文件只存储、不自动解压。

无法可靠解析的格式（含扫描件、图片、旧版 Office、压缩包）不会伪造内容，
而是返回 status=unsupported / partial 并写明真实原因。
"""
from __future__ import annotations

import html
import importlib.util
import io
import re
import shutil
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from app.config import settings
from app.services import resource_gate

# 支持的「可提取文字」扩展名
TEXT_EXT = {"md", "markdown", "txt"}
PDF_EXT = {"pdf"}
DOCX_EXT = {"docx"}
PPTX_EXT = {"pptx"}
XLSX_EXT = {"xlsx"}
EPUB_EXT = {"epub"}
IMAGE_EXT = {"png", "jpg", "jpeg", "gif", "webp", "bmp"}
# 仅存储、不索引
STORE_ONLY_EXT = {
    "doc", "ppt", "xls", "zip", "rar", "7z", "tar", "gz", "tgz", "svg",
}


@dataclass
class Segment:
    text: str
    page: int | None = None
    section: str = ""


@dataclass
class ParseResult:
    status: str = "ok"  # ok / partial / unsupported / failed
    note: str = ""
    segments: list[Segment] = field(default_factory=list)
    page_count: int = 0

    @property
    def text(self) -> str:
        return "\n\n".join(s.text for s in self.segments if s.text.strip())


class _Deadline:
    def __init__(self, seconds: float):
        self.end = time.monotonic() + max(1.0, seconds)

    def expired(self) -> bool:
        return time.monotonic() > self.end


def _clean(text: str) -> str:
    # 去掉控制字符（保留换行 / 制表），压缩空白
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# 本地 OCR（tesseract）。未真实安装时不伪造任何文字。
# ---------------------------------------------------------------------------
def ocr_availability() -> tuple[bool, str]:
    if not settings.ingest_ocr_enabled:
        return False, "未启用本地 OCR（INGEST_OCR_ENABLED=false）"
    if importlib.util.find_spec("pytesseract") is None or importlib.util.find_spec("PIL") is None:
        return False, "服务器未安装 OCR 组件（pytesseract / Pillow）"
    if shutil.which("tesseract") is None:
        return False, "服务器未安装 tesseract 可执行程序"
    return True, ""


def _ocr_pil_image(img) -> str:
    """对单张 PIL 图片做 OCR；限制像素、彩色模式与单次超时。"""
    from PIL import Image  # noqa: F401

    w, h = img.size
    max_pixels = max(1_000_000, settings.ingest_ocr_max_pixels)
    if w * h > max_pixels:
        scale = (max_pixels / float(w * h)) ** 0.5
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))))
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    import pytesseract

    # 与向量模型共用重资源闸门：OCR 是任务主流程，愿意等待更久；避免
    # 「tesseract 进程 + fastembed 模型」同时拉升内存峰值。
    with resource_gate.heavy_gate(
        settings.ingest_ocr_resource_wait_seconds, "ocr"
    ):
        return pytesseract.image_to_string(
            img,
            lang=settings.ingest_ocr_lang,
            timeout=max(5, settings.ingest_ocr_timeout_seconds),
        )


def _render_pdf_page(path: Path, page_number: int):
    """用 pdf2image（poppler）把单页渲染为图片；未安装返回 None。"""
    if importlib.util.find_spec("pdf2image") is None:
        return None
    try:
        from pdf2image import convert_from_path

        images = convert_from_path(
            str(path),
            dpi=max(72, min(400, settings.ingest_ocr_dpi)),
            first_page=page_number,
            last_page=page_number,
            thread_count=1,
            fmt="png",
        )
        return images[0] if images else None
    except Exception:
        return None


def _zip_uncompressed_size(zf: zipfile.ZipFile) -> int:
    return sum(info.file_size for info in zf.infolist() if not info.is_dir())


def _guard_zip(zf: zipfile.ZipFile) -> None:
    """解压体积保护，防止 zip 炸弹。"""
    limit = settings.ingest_max_chars * 4  # 粗略：字符上限的 4 倍字节
    if _zip_uncompressed_size(zf) > limit:
        raise ValueError("压缩包解压体积超过安全上限，已拒绝解析")


def _parse_text(path: Path) -> ParseResult:
    raw = path.read_bytes()[: settings.ingest_max_chars * 4]
    text = raw.decode("utf-8", errors="replace")
    return ParseResult(segments=[Segment(text=_clean(text)[: settings.ingest_max_chars])])


def _parse_pdf(path: Path, deadline: _Deadline) -> ParseResult:
    try:
        from pypdf import PdfReader
    except ImportError:
        return ParseResult(status="unsupported", note="服务器未安装 PDF 解析组件")
    try:
        reader = PdfReader(str(path))
    except Exception:
        return ParseResult(status="failed", note="无法解析该 PDF 文件")

    ocr_ok, ocr_reason = ocr_availability()
    ocr_done_pages: list[int] = []
    ocr_errors = 0
    ocr_skipped_limit = 0

    segments: list[Segment] = []
    total_chars = 0
    pages = reader.pages
    page_count = len(pages)
    for idx, page in enumerate(pages[: settings.ingest_max_pages], start=1):
        if deadline.expired():
            return ParseResult(
                status="partial",
                note=f"解析超时，仅处理前 {idx - 1} 页",
                segments=segments,
                page_count=page_count,
            )
        try:
            txt = page.extract_text() or ""
        except Exception:
            txt = ""
        txt = _clean(txt)

        # 混合 / 扫描 PDF：该页没有可提取文字时，用本地 OCR 识别该页，保留页码
        if not txt and ocr_ok:
            if len(ocr_done_pages) >= settings.ingest_ocr_max_pages:
                ocr_skipped_limit += 1
            elif deadline.expired():
                ocr_skipped_limit += 1
            else:
                rendered = _render_pdf_page(path, idx)
                if rendered is None:
                    ocr_errors += 1
                else:
                    try:
                        txt = _clean(_ocr_pil_image(rendered))
                        if txt:
                            ocr_done_pages.append(idx)
                        else:
                            ocr_errors += 1
                    except Exception:
                        ocr_errors += 1
                    finally:
                        try:
                            rendered.close()
                        except Exception:
                            pass

        if txt:
            segments.append(Segment(text=txt, page=idx))
            total_chars += len(txt)
            if total_chars >= settings.ingest_max_chars:
                return ParseResult(
                    status="partial",
                    note="文本超过上限，已截断",
                    segments=segments,
                    page_count=page_count,
                )
    if not segments:
        if ocr_ok:
            note = "该 PDF 未提取到文字，本地 OCR 也未识别出文字（可能为空白页或复杂排版）"
            if ocr_errors:
                note += f"；{ocr_errors} 页 OCR 失败"
        else:
            note = f"该 PDF 未提取到文字（可能是扫描件 / 图片型 PDF；{ocr_reason}）"
        return ParseResult(status="unsupported", note=note, page_count=page_count)

    notes: list[str] = []
    if ocr_done_pages:
        shown = "、".join(str(p) for p in ocr_done_pages[:10])
        if len(ocr_done_pages) > 10:
            shown += "…"
        notes.append(f"第 {shown} 页为扫描内容，已用本地 OCR 识别")
    if ocr_errors:
        notes.append(f"{ocr_errors} 页 OCR 未能识别")
    if ocr_skipped_limit:
        notes.append(
            f"另有 {ocr_skipped_limit} 页因超过 OCR 页数上限或超时未识别"
        )
    if page_count > settings.ingest_max_pages:
        notes.append(f"PDF 共 {page_count} 页，仅解析前 {settings.ingest_max_pages} 页")
    note = "；".join(notes)
    return ParseResult(
        status="partial" if note else "ok",
        note=note,
        segments=segments,
        page_count=page_count,
    )


def _parse_docx(path: Path, deadline: _Deadline) -> ParseResult:
    try:
        import docx
    except ImportError:
        return ParseResult(status="unsupported", note="服务器未安装 DOCX 解析组件")
    try:
        with zipfile.ZipFile(path) as zf:
            _guard_zip(zf)
        document = docx.Document(str(path))
    except Exception:
        return ParseResult(status="failed", note="无法解析该 DOCX 文件")

    segments: list[Segment] = []
    section = ""
    total = 0
    for para in document.paragraphs:
        if deadline.expired():
            return ParseResult(status="partial", note="解析超时，已截断", segments=segments)
        text = _clean(para.text or "")
        if not text:
            continue
        style = (para.style.name or "") if para.style is not None else ""
        if style.lower().startswith(("heading", "标题")):
            section = text[:200]
        segments.append(Segment(text=text, section=section))
        total += len(text)
        if total >= settings.ingest_max_chars:
            return ParseResult(status="partial", note="文本超过上限，已截断", segments=segments)
    # 表格按行拼接
    for ti, table in enumerate(document.tables, start=1):
        if deadline.expired():
            break
        rows: list[str] = []
        for row in table.rows:
            cells = [_clean(c.text or "") for c in row.cells]
            if any(cells):
                rows.append(" | ".join(cells))
        if rows:
            seg_text = "\n".join(rows)
            segments.append(Segment(text=seg_text, section=section or f"表格 {ti}"))
            total += len(seg_text)
            if total >= settings.ingest_max_chars:
                return ParseResult(status="partial", note="文本超过上限，已截断", segments=segments)
    if not segments:
        return ParseResult(status="unsupported", note="DOCX 中未提取到文字内容")
    return ParseResult(segments=segments)


def _parse_pptx(path: Path, deadline: _Deadline) -> ParseResult:
    try:
        from pptx import Presentation
    except ImportError:
        return ParseResult(status="unsupported", note="服务器未安装 PPTX 解析组件")
    try:
        with zipfile.ZipFile(path) as zf:
            _guard_zip(zf)
        prs = Presentation(str(path))
    except Exception:
        return ParseResult(status="failed", note="无法解析该 PPTX 文件")

    segments: list[Segment] = []
    total = 0
    slides = list(prs.slides)
    for idx, slide in enumerate(slides[: settings.ingest_max_pages], start=1):
        if deadline.expired():
            return ParseResult(status="partial", note="解析超时，已截断", segments=segments)
        parts: list[str] = []
        title = ""
        for shape in slide.shapes:
            if not getattr(shape, "has_text_frame", False):
                continue
            for para in shape.text_frame.paragraphs:
                t = _clean("".join(r.text for r in para.runs) or para.text or "")
                if t:
                    parts.append(t)
            if not title and getattr(shape, "is_placeholder", False):
                try:
                    if shape.placeholder_format.idx == 0:
                        title = parts[-1][:120] if parts else ""
                except Exception:
                    pass
        if parts:
            segments.append(
                Segment(text="\n".join(parts), page=idx, section=title or f"第 {idx} 张幻灯片")
            )
            total += sum(len(p) for p in parts)
            if total >= settings.ingest_max_chars:
                return ParseResult(status="partial", note="文本超过上限，已截断", segments=segments)
    if not segments:
        return ParseResult(status="unsupported", note="PPTX 中未提取到文字内容")
    return ParseResult(segments=segments, page_count=len(slides))


def _parse_xlsx(path: Path, deadline: _Deadline) -> ParseResult:
    try:
        import openpyxl
    except ImportError:
        return ParseResult(status="unsupported", note="服务器未安装 XLSX 解析组件")
    try:
        with zipfile.ZipFile(path) as zf:
            _guard_zip(zf)
        wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    except Exception:
        return ParseResult(status="failed", note="无法解析该 XLSX 文件")

    segments: list[Segment] = []
    total = 0
    try:
        for ws in wb.worksheets:
            if deadline.expired():
                return ParseResult(status="partial", note="解析超时，已截断", segments=segments)
            rows: list[str] = []
            for ri, row in enumerate(ws.iter_rows(values_only=True), start=1):
                if ri > settings.ingest_max_pages * 10:  # 行数上限
                    break
                cells = ["" if v is None else str(v) for v in row]
                if any(c.strip() for c in cells):
                    rows.append(f"第{ri}行: " + " | ".join(cells))
                if total + sum(len(r) for r in rows) >= settings.ingest_max_chars:
                    break
            if rows:
                seg = "\n".join(rows)
                segments.append(Segment(text=seg, section=f"工作表：{ws.title}"))
                total += len(seg)
            if total >= settings.ingest_max_chars:
                return ParseResult(status="partial", note="文本超过上限，已截断", segments=segments)
    finally:
        try:
            wb.close()
        except Exception:
            pass
    if not segments:
        return ParseResult(status="unsupported", note="XLSX 中未提取到文字内容")
    return ParseResult(segments=segments)


def _strip_html(raw: str) -> str:
    # 轻量 HTML → 文本：去脚本/样式，保留换行
    raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>", "\n", raw)
    raw = re.sub(r"(?i)</(p|div|h[1-6]|li|tr)>", "\n", raw)
    text = re.sub(r"(?s)<[^>]+>", " ", raw)
    return _clean(html.unescape(text))


def _parse_epub(path: Path, deadline: _Deadline) -> ParseResult:
    try:
        with zipfile.ZipFile(path) as zf:
            _guard_zip(zf)
            names = [
                n
                for n in zf.namelist()
                if n.lower().endswith((".xhtml", ".html", ".htm"))
            ]
            names.sort()
            segments: list[Segment] = []
            total = 0
            for idx, name in enumerate(names, start=1):
                if deadline.expired():
                    return ParseResult(status="partial", note="解析超时，已截断", segments=segments)
                try:
                    raw = zf.read(name).decode("utf-8", errors="replace")
                except Exception:
                    continue
                text = _strip_html(raw)
                if text:
                    segments.append(Segment(text=text, page=idx, section=name))
                    total += len(text)
                    if total >= settings.ingest_max_chars:
                        return ParseResult(
                            status="partial", note="文本超过上限，已截断", segments=segments
                        )
    except zipfile.BadZipFile:
        return ParseResult(status="failed", note="该 EPUB 文件结构损坏")
    if not segments:
        return ParseResult(status="unsupported", note="EPUB 中未提取到文字内容")
    return ParseResult(segments=segments, page_count=len(segments))


def _parse_image(path: Path) -> ParseResult:
    ok, reason = ocr_availability()
    if not ok:
        return ParseResult(
            status="unsupported",
            note=f"图片资料已保存，{reason}，暂无法提取文字（不臆测图片内容）",
        )
    try:
        from PIL import Image

        img = Image.open(path)
        try:
            text = _ocr_pil_image(img)
        finally:
            try:
                img.close()
            except Exception:
                pass
    except Exception as exc:
        return ParseResult(status="unsupported", note=f"OCR 失败：{type(exc).__name__}")
    text = _clean(text)
    if not text:
        return ParseResult(status="unsupported", note="本地 OCR 未识别出文字")
    return ParseResult(segments=[Segment(text=text, page=1)])


def parse_file(path: Path, ext: str) -> ParseResult:
    """按扩展名解析文件。返回 ParseResult，绝不抛异常给调用方。"""
    ext = (ext or "").lower().lstrip(".")
    deadline = _Deadline(settings.ingest_parse_timeout_seconds)
    try:
        if path.stat().st_size > settings.ingest_max_file_mb * 1024 * 1024:
            return ParseResult(
                status="unsupported",
                note=f"文件超过 {settings.ingest_max_file_mb}MB 解析上限，已保存但不索引",
            )
    except OSError:
        return ParseResult(status="failed", note="文件读取失败")

    try:
        if ext in TEXT_EXT:
            result = _parse_text(path)
        elif ext in PDF_EXT:
            result = _parse_pdf(path, deadline)
        elif ext in DOCX_EXT:
            result = _parse_docx(path, deadline)
        elif ext in PPTX_EXT:
            result = _parse_pptx(path, deadline)
        elif ext in XLSX_EXT:
            result = _parse_xlsx(path, deadline)
        elif ext in EPUB_EXT:
            result = _parse_epub(path, deadline)
        elif ext in IMAGE_EXT:
            result = _parse_image(path)
        elif ext in STORE_ONLY_EXT:
            return ParseResult(
                status="unsupported",
                note=f".{ext} 格式已安全保存，但暂不支持全文解析与索引",
            )
        else:
            return ParseResult(status="unsupported", note=f".{ext or '未知'} 格式暂不支持解析")
    except ValueError as exc:
        return ParseResult(status="unsupported", note=str(exc))
    except Exception:
        return ParseResult(status="failed", note="解析时发生意外错误")

    # 字符上限兜底
    total = sum(len(s.text) for s in result.segments)
    if total > settings.ingest_max_chars:
        result.segments = result.segments[:1]
        result.segments[0].text = result.segments[0].text[: settings.ingest_max_chars]
        result.status = "partial"
        result.note = (result.note + "；文本超过上限，已截断").strip("；")
    return result


def make_text_result(text: str) -> ParseResult:
    """用户粘贴的网页文字 / 对话文本。"""
    text = _clean(text or "")[: settings.ingest_max_chars]
    if not text:
        return ParseResult(status="unsupported", note="没有可用文字")
    return ParseResult(segments=[Segment(text=text)])
