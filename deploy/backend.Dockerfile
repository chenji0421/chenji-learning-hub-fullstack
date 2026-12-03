FROM python:3.12-slim

ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
ARG PIP_TRUSTED_HOST=mirrors.aliyun.com

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PIP_INDEX_URL=${PIP_INDEX_URL}
ENV PIP_TRUSTED_HOST=${PIP_TRUSTED_HOST}
ENV PIP_DEFAULT_TIMEOUT=120

WORKDIR /app/backend

# 本地 OCR / 扫描 PDF 渲染所需系统组件（tesseract 简体中文 + 英文，poppler 渲染 PDF 页面）。
# 仅本地识别，不上传任何内容到第三方 OCR 服务。
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng poppler-utils \
    && rm -rf /var/lib/apt/lists/*

COPY backend/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir --retries 5 --upgrade pip \
    && pip install --no-cache-dir --retries 5 -r requirements.txt

COPY backend/app ./app
# 管理脚本（本地密码初始化 / 重置），线上用 docker compose exec backend 调用
COPY backend/scripts ./scripts

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
