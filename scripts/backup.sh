#!/usr/bin/env bash
# 多租户备份：把 data/ + runtime/users/ 打包到 backups/<timestamp>.tar.gz
# 12306 cookies / 白名单 / 路由配置都在这两个目录里。log/ 不打包（体积大且可丢）。
#
# 用法：
#   bash scripts/backup.sh                # 写到 backups/（默认保留最近 30 天）
#   bash scripts/backup.sh /path/to/dir   # 写到指定目录
#   KEEP_DAYS=60 bash scripts/backup.sh   # 自定义保留天数（KEEP_DAYS=0 表示不自动清理）
#
# 跨设备迁移恢复：tar -xzf <tarball> -C <new-train-dir>
set -euo pipefail
umask 077

cd "$(dirname "$0")/.."

OUT_DIR="${1:-backups}"
KEEP_DAYS="${KEEP_DAYS:-30}"
CONTAINER_NAME="${CONTAINER_NAME:-train-grabber}"
mkdir -p "$OUT_DIR"

ts="$(date +%Y%m%d-%H%M%S)"
out="$OUT_DIR/train-grabber-$ts.tar.gz"
tmp_out="$OUT_DIR/.train-grabber-$ts.$$.tar.gz.tmp"

TARGETS=()
[ -d data ] && TARGETS+=("data")
[ -d runtime/users ] && TARGETS+=("runtime/users")
if [ "${#TARGETS[@]}" -eq 0 ]; then
    echo "✗ 未找到 data/ 或 runtime/users/，无法备份" >&2
    exit 1
fi

STAGE_DIR="$(mktemp -d)"
cleanup() {
    rm -rf "$STAGE_DIR" "$tmp_out"
}
trap cleanup EXIT

# 若存在容器内 root 创建的 600 权限文件（如 session.cookies），宿主机普通用户无法直接读取；
# 此时优先通过运行中的容器只读快照打包并流式输出到宿主机，避免权限拒绝或漏备凭证。
backup_via_container() {
    local docker_bin=""
    if command -v docker >/dev/null 2>&1; then
        docker_bin="$(command -v docker)"
    elif [ -x /usr/local/bin/docker ]; then
        docker_bin="/usr/local/bin/docker"
    else
        return 1
    fi
    local running=""
    if sudo -n "$docker_bin" inspect -f '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null | grep -qx true; then
        running="sudo"
    elif "$docker_bin" inspect -f '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null | grep -qx true; then
        running="direct"
    else
        return 1
    fi
    local cmd=("$docker_bin" exec -i "$CONTAINER_NAME" python -)
    if [ "$running" = "sudo" ]; then
        cmd=(sudo -n "${cmd[@]}")
    fi
    "${cmd[@]}" >"$tmp_out" <<'PY'
import fnmatch
import os
import shutil
import sys
import tarfile
import tempfile

def _ignore(dirpath, names):
    ignored = set()
    for name in names:
        if name == "__pycache__" or name == "login_qr.png":
            ignored.add(name)
        elif fnmatch.fnmatch(name, "*.tmp") or fnmatch.fnmatch(name, "*.lock"):
            ignored.add(name)
        elif fnmatch.fnmatch(name, "config_*.py"):
            ignored.add(name)
    return ignored

with tempfile.TemporaryDirectory(prefix="train-backup-") as stage:
    for rel in ("data", "runtime/users"):
        src = os.path.join("/app", rel)
        if os.path.isdir(src):
            dst = os.path.join(stage, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copytree(src, dst, ignore=_ignore, dirs_exist_ok=True)
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as tf:
        for rel in ("data", "runtime/users"):
            path = os.path.join(stage, rel)
            if os.path.exists(path):
                tf.add(path, arcname=rel)
PY
}

# 先将活跃目录快照到隔离临时目录，再对静态快照打包，避免容器并发写 JSON 时
# 导致 tar 报 "file changed as we read it" (exit 1) 失败或产出半截归档。
stage_snapshot() {
    if command -v rsync >/dev/null 2>&1; then
        local t rc
        for t in "${TARGETS[@]}"; do
            mkdir -p "$STAGE_DIR/$t"
            set +e
            rsync -a \
                --exclude='*.tmp' \
                --exclude='*.lock' \
                --exclude='__pycache__/' \
                --exclude='login_qr.png' \
                --exclude='config_*.py' \
                "$t/" "$STAGE_DIR/$t/"
            rc=$?
            set -e
            # rsync exit 24 = 部分临时文件在同步瞬间消失（原子替换正常现象）
            if [ "$rc" -ne 0 ] && [ "$rc" -ne 24 ]; then
                return "$rc"
            fi
        done
        return 0
    fi
    return 127
}

HAS_UNREADABLE="$(find "${TARGETS[@]}" -type f ! -readable -print -quit 2>/dev/null || true)"
if [ -n "$HAS_UNREADABLE" ] && backup_via_container; then
    :
elif stage_snapshot; then
    tar -czf "$tmp_out" -C "$STAGE_DIR" "${TARGETS[@]}"
else
    # 无 rsync 时直接用 tar 打包，并对 GNU tar 并发写入告警（exit 1）做安全兜底
    tar_err="$(mktemp)"
    set +e
    tar -czf "$tmp_out" \
        --exclude='*.tmp' \
        --exclude='*.lock' \
        --exclude='runtime/users/*/__pycache__' \
        --exclude='runtime/users/*/login_qr.png' \
        --exclude='runtime/users/*/config_*.py' \
        "${TARGETS[@]}" 2>"$tar_err"
    tar_rc=$?
    set -e
    if [ "$tar_rc" -eq 1 ] && [ -s "$tmp_out" ] && grep -qiE 'file changed as we read it|file removed before we read it' "$tar_err"; then
        echo "⚠ 备份期间检测到并发写入，tar 已完成归档（告警已忽略）" >&2
    elif [ "$tar_rc" -ne 0 ]; then
        cat "$tar_err" >&2
        rm -f "$tar_err"
        exit "$tar_rc"
    fi
    rm -f "$tar_err"
fi

chmod 600 "$tmp_out"
mv "$tmp_out" "$out"
echo "✓ 备份完成: $out"
ls -lh "$out"

# 默认保留 30 天（可通过 KEEP_DAYS 覆盖；KEEP_DAYS=0 关闭自动清理）
if [[ "${KEEP_DAYS}" =~ ^[1-9][0-9]*$ ]]; then
    find "$OUT_DIR" -maxdepth 1 -type f -name 'train-grabber-*.tar.gz' -mtime "+${KEEP_DAYS}" -delete
fi
