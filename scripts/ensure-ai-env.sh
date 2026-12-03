#!/usr/bin/env bash
# ============================================================
# v1.9.1 生产 AI 配置迁移（幂等，只动 AI 相关键）
#
#   bash scripts/ensure-ai-env.sh <生产 .env 路径>
#
# 背景：部署流程会保留服务器上已有的 .env。如果它是在旧版本生成的，
# 里面的 AI_DAILY_TOKEN_LIMIT=200000 会盖掉代码里的新默认值（2,000,000），
# AI_EMBEDDING_CACHE_DIR 为空也会让模型每次重建都重下。
#
# 规则（保守）：
#   * 只在「键缺失」或「值仍是已知旧默认值」时更新；管理员改过的值一律保留；
#   * 不碰任何密钥 / 数据库 / 认证配置；
#   * 修改前先备份 .env（600）；
#   * 可重复执行，第二次运行不会产生任何改动。
# ============================================================
set -euo pipefail

ENV_FILE="${1:?用法: ensure-ai-env.sh <env 文件>}"

if [ ! -f "$ENV_FILE" ]; then
  echo "✗ 未找到生产 .env：$ENV_FILE" >&2
  exit 1
fi

umask 077

env_value() {
  local file="$1" key="$2"
  KEY_NAME="$key" awk '
    BEGIN { k = ENVIRON["KEY_NAME"] }
    index($0, k "=") == 1 { sub("^" k "=", ""); print; exit }
  ' "$file"
}

trim_value() {
  printf '%s' "$1" | tr -d "\"' \t\r\n"
}

upsert() {
  local file="$1" key="$2" value="$3" tmp
  tmp="$(mktemp "${file}.XXXXXX")"
  K="$key" V="$value" awk '
    BEGIN { k = ENVIRON["K"]; v = ENVIRON["V"]; done = 0 }
    index($0, k "=") == 1 { if (!done) { print k "=" v; done = 1 } ; next }
    { print }
    END { if (!done) print k "=" v }
  ' "$file" > "$tmp"
  mv "$tmp" "$file"
}

# 仅在缺失 / 空值时设置
set_if_blank() {
  local key="$1" value="$2" cur
  cur="$(trim_value "$(env_value "$ENV_FILE" "$key")")"
  if [ -z "$cur" ]; then
    upsert "$ENV_FILE" "$key" "$value"
    echo "  + $key 缺失 → 设为 $value"
  fi
}

# 仅在缺失 / 等于某个旧值集合时设置（保持管理员改过的值）
set_if_legacy() {
  local key="$1" value="$2" cur
  shift 2
  cur="$(trim_value "$(env_value "$ENV_FILE" "$key")")"
  if [ -z "$cur" ]; then
    upsert "$ENV_FILE" "$key" "$value"
    echo "  + $key 缺失 → 设为 $value"
    return
  fi
  local legacy
  for legacy in "$@"; do
    if [ "$cur" = "$legacy" ]; then
      upsert "$ENV_FILE" "$key" "$value"
      echo "  ~ $key 由旧值 $cur 更新为 $value"
      return
    fi
  done
}

before_hash="$(sha256sum "$ENV_FILE" | awk '{print $1}')"
backup="${ENV_FILE}.bak.$(date +%Y%m%d%H%M%S)"
cp -p "$ENV_FILE" "$backup"
chmod 600 "$backup" || true

echo "AI 配置迁移：$ENV_FILE"
# 每日额度：旧默认 200,000 提升到 2,000,000；管理员自定义值保留
set_if_legacy AI_DAILY_TOKEN_LIMIT 2000000 200000
set_if_blank AI_DAILY_BUDGET_USD 1
set_if_blank AI_FOREGROUND_RESERVE_TOKENS 200000
set_if_blank AI_FOREGROUND_RESERVE_COST_USD 0.20
# 向量：none / 缺失 → fastembed；缓存目录落到数据卷；国内镜像
set_if_legacy AI_EMBEDDING_PROVIDER fastembed none ""
set_if_blank AI_EMBEDDING_MODEL BAAI/bge-small-zh-v1.5
set_if_blank AI_EMBEDDING_EXPECTED_DIM 512
set_if_blank AI_EMBEDDING_THREADS 1
set_if_legacy AI_EMBEDDING_BATCH_SIZE 4 16
set_if_legacy AI_EMBEDDING_ESTIMATED_MB 160 260
set_if_legacy AI_EMBEDDING_SAFETY_MB 80 120
set_if_blank AI_EMBEDDING_CACHE_DIR /app/data/models
set_if_blank HF_ENDPOINT https://hf-mirror.com

after_hash="$(sha256sum "$ENV_FILE" | awk '{print $1}')"
if [ "$before_hash" = "$after_hash" ]; then
  echo "  = 无需改动（已是目标配置）"
  # 没有改动则不留多余备份
  rm -f "$backup"
else
  echo "  已更新，备份：$backup"
fi
