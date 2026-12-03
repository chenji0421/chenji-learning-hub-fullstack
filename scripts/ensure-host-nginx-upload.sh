#!/usr/bin/env bash
# 宿主机 Nginx 上传上限修复：nginx 默认 client_max_body_size 只有 1MB，
# 上传 PDF / 图片会得到 413 Request Entity Too Large（容器内 nginx 是 64m，
# 但请求在宿主机这一层就被拒绝了）。
#
# 用法（在服务器上以可 sudo 的部署用户执行）：
#   APPLY=no  bash ensure-host-nginx-upload.sh   # 只读检查（默认）
#   APPLY=yes bash ensure-host-nginx-upload.sh   # 备份 → 修改 → nginx -t → reload → 2MB 探测
#
# 安全边界：
#   * 只处理同时包含本站域名与 127.0.0.1:18080 反代的配置文件；
#   * 修改前逐文件备份；nginx -t 失败立即从备份回滚；
#   * 不改动其他站点、证书、代理目标或其他容器的配置。
set -euo pipefail

DOMAIN="${DOMAIN:-chenji.felixfu.xyz}"
UPSTREAM="${UPSTREAM:-127.0.0.1:18080}"
LIMIT="${LIMIT:-64m}"
APPLY="${APPLY:-no}"

log() { printf '%s\n' "$*"; }

if ! command -v nginx >/dev/null 2>&1; then
  log "ERROR: 宿主机未找到 nginx"
  exit 1
fi

log "host=$(hostname) user=$(id -un)"
if sudo -n true 2>/dev/null; then
  log "passwordless_sudo=yes"
  SUDO="sudo -n"
else
  log "passwordless_sudo=no"
  SUDO=""
fi

log "--- nginx version ---"
$SUDO nginx -v 2>&1 || true

# 收集配置文件，按 realpath 去重（sites-enabled 的软链接与 sites-available 指向同一文件）。
declare -A SEEN=()
FILES=()
while IFS= read -r raw; do
  [ -n "$raw" ] || continue
  real="$(readlink -f "$raw" 2>/dev/null || printf '%s' "$raw")"
  [ -n "$real" ] || continue
  if [ -n "${SEEN[$real]:-}" ]; then
    continue
  fi
  SEEN["$real"]=1
  if $SUDO grep -qF "$DOMAIN" "$real" 2>/dev/null; then
    FILES+=("$real")
  fi
done < <($SUDO grep -RlF -- "$UPSTREAM" /etc/nginx 2>/dev/null || true)

# 反代目标写法可能不同，再按域名兜底找一次。
if [ "${#FILES[@]}" -eq 0 ]; then
  while IFS= read -r raw; do
    [ -n "$raw" ] || continue
    real="$(readlink -f "$raw" 2>/dev/null || printf '%s' "$raw")"
    [ -n "$real" ] || continue
    if [ -n "${SEEN[$real]:-}" ]; then
      continue
    fi
    SEEN["$real"]=1
    FILES+=("$real")
  done < <($SUDO grep -RlF -- "$DOMAIN" /etc/nginx 2>/dev/null || true)
fi

if [ "${#FILES[@]}" -eq 0 ]; then
  log "ERROR: /etc/nginx 下没有找到包含 $DOMAIN 的配置"
  exit 1
fi

log "--- 本站 vhost 配置文件 ---"
printf '  %s\n' "${FILES[@]}"
log "--- vhost 结构（listen / server_name / client_max_body_size / proxy_pass）---"
$SUDO grep -nE '^[[:space:]]*(listen|server_name|client_max_body_size|proxy_pass)' "${FILES[@]}" 2>/dev/null || true
log "--- 当前生效配置中的相关行（nginx -T）---"
$SUDO nginx -T 2>/dev/null | grep -nE "server_name .*${DOMAIN}|client_max_body_size" | head -40 || true

if [ "$APPLY" != "yes" ]; then
  log "READ_ONLY：未做任何修改。确认后再用 APPLY=yes 执行。"
  exit 0
fi

if [ -z "$SUDO" ]; then
  log "ERROR: 需要免密 sudo 才能修改宿主机 nginx。请在服务器上以 root 执行："
  log "  APPLY=yes bash $0"
  exit 2
fi

PY_SCRIPT="$(mktemp /tmp/chenji-nginx-patch.XXXXXX.py)"
MANIFEST="/tmp/chenji-nginx-upload-patched.txt"
trap 'rm -f "$PY_SCRIPT"' EXIT

cat > "$PY_SCRIPT" <<'PY'
import re
import shutil
import sys
import time
from pathlib import Path

domain, limit, files = sys.argv[1], sys.argv[2], sys.argv[3:]
stamp = time.strftime("%Y%m%d%H%M%S")
changed = []


def size_bytes(num: str, unit: str) -> int:
    scale = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[unit.lower()]
    return int(num) * scale


for fp in files:
    path = Path(fp)
    text = path.read_text(encoding="utf-8", errors="replace")
    existing = re.findall(r"client_max_body_size\s+([0-9]+)\s*([kKmMgG]?)\s*;", text)

    if existing and all(size_bytes(n, u) >= 64 * 1024 * 1024 for n, u in existing):
        print(f"OK    {fp}: 已是 {existing[0][0]}{existing[0][1] or ''}，无需修改")
        continue

    if existing:
        new_text = re.sub(
            r"client_max_body_size\s+[0-9]+\s*[kKmMgG]?\s*;",
            f"client_max_body_size {limit};",
            text,
        )
        print(f"BUMP  {fp}: {existing} -> {limit}")
    else:
        out = []
        inserted = 0
        name_re = re.compile(r"\bserver_name\b[^;]*" + re.escape(domain))
        for line in text.splitlines(keepends=True):
            out.append(line)
            if name_re.search(line):
                indent = re.match(r"\s*", line).group(0)
                out.append(f"{indent}# chenji-upload-limit: PDF / 图片上传\n")
                out.append(f"{indent}client_max_body_size {limit};\n")
                inserted += 1
        if inserted == 0:
            print(f"SKIP  {fp}: 未找到 server_name {domain}", file=sys.stderr)
            continue
        new_text = "".join(out)
        print(f"PATCH {fp}: 在 {inserted} 个 server 块插入 {limit}")

    backup = path.with_name(path.name + f".bak-{stamp}")
    shutil.copy2(path, backup)
    path.write_text(new_text, encoding="utf-8")
    changed.append((str(path), str(backup)))

Path("/tmp/chenji-nginx-upload-patched.txt").write_text(
    "".join(f"{a}\t{b}\n" for a, b in changed), encoding="utf-8"
)
print(f"changed_files={len(changed)}")
PY

$SUDO python3 "$PY_SCRIPT" "$DOMAIN" "$LIMIT" "${FILES[@]}"

if ! $SUDO nginx -t; then
  log "ERROR: nginx -t 失败，正在从备份回滚"
  while IFS=$'\t' read -r orig bak; do
    [ -n "${orig:-}" ] && [ -n "${bak:-}" ] && $SUDO cp -p "$bak" "$orig"
  done < "$MANIFEST"
  $SUDO nginx -t || true
  exit 1
fi

$SUDO systemctl reload nginx
log "nginx reload 完成"

log "--- reload 后配置 ---"
$SUDO grep -RFn "client_max_body_size" "${FILES[@]}" 2>/dev/null || true

# 真实探测：2MB 匿名上传若被 nginx 放行会到后端并返回 401（未登录），不应再是 413。
PROBE="$(mktemp /tmp/chenji-nginx-probe.XXXXXX.pdf)"
head -c 2000000 /dev/zero > "$PROBE"
printf '%%PDF-1.4\n' | dd of="$PROBE" bs=1 seek=0 conv=notrunc status=none
CODE="$(curl -s -o /dev/null -w '%{http_code}' --max-time 60 \
  --resolve "$DOMAIN:443:127.0.0.1" \
  -X POST "https://$DOMAIN/api/admin/library/upload" \
  -F "file=@$PROBE;type=application/pdf" || true)"
rm -f "$PROBE"
log "edge_probe_2mb_http=$CODE"
if [ "$CODE" = "413" ]; then
  log "ERROR: 2MB 上传仍被 nginx 以 413 拒绝"
  exit 1
fi
if [ "$CODE" = "401" ] || [ "$CODE" = "400" ] || [ "$CODE" = "422" ]; then
  log "OK: nginx 已放行 2MB 请求体（后端返回 $CODE，证明请求到达应用层）"
else
  log "WARN: 探测返回 $CODE；请人工确认该值是否为预期（401 表示请求已到达后端）"
fi
