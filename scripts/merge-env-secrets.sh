#!/usr/bin/env bash
# ============================================================
# 把 GitHub Actions Secrets 安全合并进服务器上的生产 .env
#
#   bash scripts/merge-env-secrets.sh <生产 .env 路径> <密钥载荷文件>
#
# 载荷文件由 deploy.yml 在 runner 上生成，每行 KEY=<base64 编码的值>，
# 只包含白名单里的键，且只包含非空值。用 base64 是为了彻底避开引号 / 特殊
# 字符的转义问题，同时保证值不会以明文形式出现在命令行或日志里。
#
# 安全约束（与需求一一对应）：
#   * 只 upsert 下方白名单里的键；AUTH_SECRET / DATABASE_URL / FRONTEND_URL
#     等其它配置一律不碰（不覆盖原有生产配置）。
#   * 缺失某组凭证时不会“假开启”：SMTP / SMS 只有在整组齐全时才 ENABLED=true。
#   * VERIFY_CODE_HMAC_SECRET 永远在服务器本地生成并持久化，不经 GitHub。
#   * 不打印任何值，只打印被更新的键名。
#   * 合并前先把 .env 备份一份（600 权限）。
# ============================================================
set -euo pipefail

ENV_FILE="${1:?用法: merge-env-secrets.sh <env 文件> <载荷文件>}"
SECRETS_FILE="${2:?用法: merge-env-secrets.sh <env 文件> <载荷文件>}"

if [ ! -f "$ENV_FILE" ]; then
  echo "✗ 未找到生产 .env：$ENV_FILE" >&2
  exit 1
fi
if [ ! -s "$SECRETS_FILE" ]; then
  echo "没有需要注入的密钥载荷，生产 .env 保持不变。"
  exit 0
fi

umask 077

ALLOWED="SMTP_USER SMTP_PASSWORD ALIYUN_ACCESS_KEY_ID ALIYUN_ACCESS_KEY_SECRET ALIYUN_SMS_SIGN_NAME ALIYUN_SMS_TEMPLATE_CODE DEEPSEEK_API_KEY DEEPSEEK_MODEL DEEPSEEK_BASE_URL"

# 读取 .env 中某个键当前的值（去掉首尾空白与成对引号；不存在则输出空）
env_value() {
  local file="$1" key="$2"
  KEY_NAME="$key" awk '
    BEGIN { k = ENVIRON["KEY_NAME"] }
    index($0, k "=") == 1 { sub("^" k "=", ""); print; exit }
  ' "$file"
}

value_is_set() {
  # 非空且去掉引号 / 空白后仍有内容
  local raw="$1"
  [ -n "$(printf '%s' "$raw" | tr -d "\"' \t\r\n")" ]
}

# 原子 upsert：存在则替换整行，不存在则追加。用 ENVIRON 传值，避免 awk -v
# 对反斜杠做转义处理。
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

gen_hmac_secret() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  else
    head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'
  fi
}

backup="${ENV_FILE}.bak.$(date +%Y%m%d%H%M%S)"
cp -p "$ENV_FILE" "$backup"
chmod 600 "$backup" || true
echo "已备份原 .env → $backup"

# ---- 逐个读取载荷里的白名单键 ----
got_smtp_user=0
got_smtp_password=0
got_ak_id=0
got_ak_secret=0
got_sign=0
got_template=0
got_deepseek_key=0

while IFS= read -r line || [ -n "${line:-}" ]; do
  [ -z "${line:-}" ] && continue
  # 手工按第一个 '=' 切分：base64 末尾可能带 '=' 填充，不能当分隔符用
  key="${line%%=*}"
  b64="${line#*=}"
  case " $ALLOWED " in
    *" $key "*) : ;;
    *) echo "  跳过未知键：$key" ; continue ;;
  esac
  value="$(printf '%s' "$b64" | base64 -d 2>/dev/null || true)"
  if ! value_is_set "$value"; then
    echo "  ⚠ 跳过无法解码的键：$key" >&2
    continue
  fi
  upsert "$ENV_FILE" "$key" "$value"
  echo "  已更新 $key"
  case "$key" in
    SMTP_USER) got_smtp_user=1 ;;
    SMTP_PASSWORD) got_smtp_password=1 ;;
    ALIYUN_ACCESS_KEY_ID) got_ak_id=1 ;;
    ALIYUN_ACCESS_KEY_SECRET) got_ak_secret=1 ;;
    ALIYUN_SMS_SIGN_NAME) got_sign=1 ;;
    ALIYUN_SMS_TEMPLATE_CODE) got_template=1 ;;
    DEEPSEEK_API_KEY) got_deepseek_key=1 ;;
  esac
done < "$SECRETS_FILE"

# ---- 邮件：只有账号 + 授权码都齐全才开启，否则显式关闭并说明缺哪项 ----
if [ "$got_smtp_user" = 1 ] || [ "$got_smtp_password" = 1 ]; then
  if [ "$got_smtp_user" = 1 ] && [ "$got_smtp_password" = 1 ]; then
    upsert "$ENV_FILE" SMTP_ENABLED true
    echo "  SMTP_ENABLED=true（账号与授权码齐全）"
  else
    upsert "$ENV_FILE" SMTP_ENABLED false
    missing=""
    [ "$got_smtp_user" = 1 ] || missing="$missing SMTP_USER"
    [ "$got_smtp_password" = 1 ] || missing="$missing SMTP_PASSWORD"
    echo "  ⚠ SMTP 凭证不完整（缺少：$missing），SMTP_ENABLED=false" >&2
  fi
fi

# ---- 短信：AccessKey + 签名 + 模板都齐全才开启 ----
if [ "$got_ak_id" = 1 ] || [ "$got_ak_secret" = 1 ] || [ "$got_sign" = 1 ] || [ "$got_template" = 1 ]; then
  if [ "$got_ak_id" = 1 ] && [ "$got_ak_secret" = 1 ] && [ "$got_sign" = 1 ] && [ "$got_template" = 1 ]; then
    upsert "$ENV_FILE" SMS_ENABLED true
    echo "  SMS_ENABLED=true（AccessKey / 签名 / 模板齐全）"
  else
    upsert "$ENV_FILE" SMS_ENABLED false
    missing=""
    [ "$got_ak_id" = 1 ] || missing="$missing ALIYUN_ACCESS_KEY_ID"
    [ "$got_ak_secret" = 1 ] || missing="$missing ALIYUN_ACCESS_KEY_SECRET"
    [ "$got_sign" = 1 ] || missing="$missing ALIYUN_SMS_SIGN_NAME"
    [ "$got_template" = 1 ] || missing="$missing ALIYUN_SMS_TEMPLATE_CODE"
    echo "  ⚠ 短信凭证不完整（缺少：$missing），SMS_ENABLED=false" >&2
  fi
fi

# ---- DeepSeek AI：只有拿到 Key 才开启；未提供时保持未配置，绝不假开启 ----
if [ "$got_deepseek_key" = 1 ]; then
  upsert "$ENV_FILE" AI_ENABLED true
  echo "  AI_ENABLED=true（已注入 DeepSeek API Key）"
else
  echo "  未提供 DEEPSEEK_API_KEY，AI 保持未配置（不影响其它功能）"
fi

# ---- 验证码 HMAC 密钥：服务器本地生成并持久化，绝不来自 GitHub ----
if value_is_set "$(env_value "$ENV_FILE" VERIFY_CODE_HMAC_SECRET)"; then
  echo "  VERIFY_CODE_HMAC_SECRET 已存在，保持不变"
else
  upsert "$ENV_FILE" VERIFY_CODE_HMAC_SECRET "$(gen_hmac_secret)"
  echo "  VERIFY_CODE_HMAC_SECRET 已在服务器生成并写入 .env"
fi

chmod 600 "$ENV_FILE" || true
echo "密钥注入完成（AUTH_SECRET / DATABASE_URL / FRONTEND_URL 未被修改）。"
