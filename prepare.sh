#!/usr/bin/env bash
# 在宿主机预下载所有外部依赖到 vendor/。docker build 时不再联网。
# 跑 docker compose build 之前先跑这个。再跑一次也是幂等的。
#
# 用法：
#   bash prepare.sh          # 若 vendor/12306FairTicket 已存在且完好则保留，缺失时按固定 SHA 拉取
#   bash prepare.sh --force  # 强制重新按固定 SHA 拉取干净的上游源码
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
VENDOR="$ROOT/vendor"
mkdir -p "$VENDOR"

FT_REPO="https://github.com/Tuan-Space/12306FairTicket"
# 固定上游提交 SHA：与 Dockerfile 内 5 处构建补丁完全匹配的基线版本
# （上游后续升级为 v2.x GUI 重写并移除了 requirements.txt，不可再浮动拉取 HEAD）。
# 如需升级上游基线，请先核对 scripts/patch_*.py 与 Dockerfile 补丁再更新此 SHA。
FAIRTICKET_COMMIT="${FAIRTICKET_COMMIT:-347629c3edc4b2c0d7c08daa6f0c61c3233ebe19}"

FORCE=0
for arg in "$@"; do
    case "$arg" in
        --force) FORCE=1 ;;
        -h|--help)
            sed -n '2,8p' "$0"
            exit 0
            ;;
        *)
            echo "[error] 未知参数: $arg" >&2
            exit 1
            ;;
    esac
done

# GitHub 国内直连经常超时；按顺序尝试 mirror，第一个能用就停
GH_PROXIES=("" "https://ghfast.top/" "https://ghproxy.com/" "https://gh-proxy.com/" "https://mirror.ghproxy.com/")

# 清理 v0.3 之前的 supercronic 二进制（已被 apscheduler 替代，不再需要）
rm -f "$VENDOR/supercronic-linux-"*

# 拉取并锁定 12306FairTicket 源码
echo "[1/1] 准备 12306FairTicket 源码（锁定提交 ${FAIRTICKET_COMMIT:0:12}）"
FT_DIR="$VENDOR/12306FairTicket"

_has_core_files() {
    [ -f "$FT_DIR/ticket_app/client.py" ] \
        && [ -f "$FT_DIR/ticket_app/helpers.py" ] \
        && [ -f "$FT_DIR/ticket_app/runner.py" ]
}

_checkout_pinned_into() {
    local url="$1"
    local dst="$2"
    rm -rf "$dst"
    mkdir -p "$dst"
    if git -C "$dst" init -q \
        && git -C "$dst" remote add origin "$url" \
        && git -C "$dst" fetch --depth=1 origin "$FAIRTICKET_COMMIT" >/dev/null 2>&1 \
        && git -C "$dst" checkout --quiet --detach FETCH_HEAD >/dev/null 2>&1; then
        [ "$(git -C "$dst" rev-parse HEAD)" = "$FAIRTICKET_COMMIT" ]
        return $?
    fi
    # 某些镜像站不支持按 commit SHA shallow fetch，回退为完整克隆再切指定提交
    rm -rf "$dst"
    if git clone --quiet "$url" "$dst" >/dev/null 2>&1 \
        && git -C "$dst" checkout --quiet --detach "$FAIRTICKET_COMMIT" >/dev/null 2>&1; then
        [ "$(git -C "$dst" rev-parse HEAD)" = "$FAIRTICKET_COMMIT" ]
        return $?
    fi
    rm -rf "$dst"
    return 1
}

if [ "$FORCE" -eq 0 ] && [ -d "$FT_DIR/.git" ]; then
    current_sha="$(git -C "$FT_DIR" rev-parse HEAD 2>/dev/null || true)"
    if [ "$current_sha" = "$FAIRTICKET_COMMIT" ]; then
        echo "  [ok] 已锁定在目标提交 ${FAIRTICKET_COMMIT:0:12}"
    else
        echo "  [update] 切换本地仓库到锁定提交 ${FAIRTICKET_COMMIT:0:12}"
        if git -C "$FT_DIR" fetch --depth=1 origin "$FAIRTICKET_COMMIT" >/dev/null 2>&1 \
            && git -C "$FT_DIR" checkout --quiet --detach "$FAIRTICKET_COMMIT" >/dev/null 2>&1; then
            echo "  [ok] 已切换到 ${FAIRTICKET_COMMIT:0:12}"
        else
            echo "  [warn] 切换失败，请离线保留或加 --force 重新拉取" >&2
            exit 1
        fi
    fi
elif [ "$FORCE" -eq 0 ] && _has_core_files; then
    echo "  [ok] 检测到现有 vendor/12306FairTicket（无 .git 元数据），保持离线可用（如需重新按 ${FAIRTICKET_COMMIT:0:12} 拉取请传 --force）"
else
    tmp_dir="$(mktemp -d "${VENDOR}/.12306FairTicket.tmp.XXXXXX")"
    trap 'rm -rf "$tmp_dir"' EXIT
    success=""
    for p in "${GH_PROXIES[@]}"; do
        printf "  尝试按 SHA 克隆 via %-30s ... " "${p:-direct}"
        if _checkout_pinned_into "${p}${FT_REPO}" "$tmp_dir/ft"; then
            echo "OK (${FAIRTICKET_COMMIT:0:12})"
            success=1
            break
        else
            echo "fail"
        fi
    done
    [ -z "$success" ] && { echo "  [error] 按锁定提交 ${FAIRTICKET_COMMIT} 拉取全部失败" >&2; exit 1; }
    rm -rf "$FT_DIR"
    mv "$tmp_dir/ft" "$FT_DIR"
    rm -rf "$tmp_dir"
    trap - EXIT
fi

# 清理可能存在的运行时遗留物
rm -rf "$FT_DIR/.runtime" "$FT_DIR/__pycache__"

echo ""
echo "vendor/ 准备完成："
for entry in "$VENDOR"/*; do
    [ -e "$entry" ] || continue
    size="$(du -sh "$entry" | awk '{print $1}')"
    printf "  %-40s %s\n" "$(basename "$entry")" "$size"
done
echo ""
echo "下一步：docker compose build"
