#!/usr/bin/env bash
# 京津通统一离线测试入口：自动运行全部 Python 单元测试与 Node.js 前端测试。
#
# Python 运行环境优先级：
#   1. 本地 Docker 离线容器（docker run --rm --network=none train-grabber:latest，默认）
#   2. 本地 .venv/bin/python（传 --local 或 Docker/镜像不可用时）
#   3. 宿主机 python3（兜底，部分依赖 fastapi/apscheduler 的用例可能需要容器或 venv）
#
# 用法：
#   bash scripts/test.sh                       # 跑全部 Python + JS 测试
#   bash scripts/test.sh --python-only         # 只跑 Python 测试
#   bash scripts/test.sh --js-only             # 只跑 JS 测试
#   bash scripts/test.sh --local               # 强制用本地 .venv / python3
#   bash scripts/test.sh tests/test_route_expiry.py tests/test_ops_and_store.py
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

TEST_IMAGE="${TEST_IMAGE:-train-grabber:latest}"
RUN_PYTHON=1
RUN_JS=1
FORCE_LOCAL=0
TARGETS=()
LOCAL_TEST_ROOT=""

cleanup_local_test_root() {
    if [ -n "$LOCAL_TEST_ROOT" ] && [ -d "$LOCAL_TEST_ROOT" ]; then
        rm -rf "$LOCAL_TEST_ROOT"
    fi
}
trap cleanup_local_test_root EXIT

for arg in "$@"; do
    case "$arg" in
        --python-only) RUN_JS=0 ;;
        --js-only)     RUN_PYTHON=0 ;;
        --local)       FORCE_LOCAL=1 ;;
        -h|--help)
            sed -n '2,16p' "$0"
            exit 0
            ;;
        *)
            TARGETS+=("$arg")
            ;;
    esac
done

run_python_tests() {
    local py_targets=()
    if [ "${#TARGETS[@]}" -gt 0 ]; then
        local t
        for t in "${TARGETS[@]}"; do
            [[ "$t" == *.py ]] && py_targets+=("$t")
        done
        if [ "${#py_targets[@]}" -eq 0 ]; then
            return 0
        fi
    fi

    local use_docker=0
    if [ "$FORCE_LOCAL" -eq 0 ] \
        && command -v docker >/dev/null 2>&1 \
        && docker image inspect "$TEST_IMAGE" >/dev/null 2>&1; then
        use_docker=1
    fi

    if [ "$use_docker" -eq 1 ]; then
        echo "[test] Python tests via offline Docker ($TEST_IMAGE, --network=none)"
        if [ "${#py_targets[@]}" -gt 0 ]; then
            docker run --rm --network=none \
                -e PYTHONDONTWRITEBYTECODE=1 \
                -e TRAIN_ROOT=/tmp/train-test-root \
                -e PYTHONPATH=/workspace:/app/12306FairTicket \
                -v "$ROOT_DIR:/workspace:ro" \
                -w /workspace \
                "$TEST_IMAGE" \
                python -m unittest -v "${py_targets[@]}"
        else
            docker run --rm --network=none \
                -e PYTHONDONTWRITEBYTECODE=1 \
                -e TRAIN_ROOT=/tmp/train-test-root \
                -e PYTHONPATH=/workspace:/app/12306FairTicket \
                -v "$ROOT_DIR:/workspace:ro" \
                -w /workspace \
                "$TEST_IMAGE" \
                python -m unittest discover -s tests -p 'test_*.py'
        fi
        return 0
    fi

    local py_bin=""
    if [ -x "$ROOT_DIR/.venv/bin/python" ]; then
        py_bin="$ROOT_DIR/.venv/bin/python"
    elif command -v python3 >/dev/null 2>&1; then
        py_bin="$(command -v python3)"
    else
        echo "[test][error] 未找到可用 Docker 镜像 ($TEST_IMAGE)、.venv 或 python3" >&2
        exit 1
    fi

    LOCAL_TEST_ROOT="$(mktemp -d)"

    echo "[test] Python tests via local $py_bin (isolated TRAIN_ROOT)"
    if [ "${#py_targets[@]}" -gt 0 ]; then
        PYTHONDONTWRITEBYTECODE=1 TRAIN_ROOT="$LOCAL_TEST_ROOT" \
            PYTHONPATH="$ROOT_DIR:$ROOT_DIR/vendor/12306FairTicket${PYTHONPATH:+:$PYTHONPATH}" \
            "$py_bin" -m unittest -v "${py_targets[@]}"
    else
        PYTHONDONTWRITEBYTECODE=1 TRAIN_ROOT="$LOCAL_TEST_ROOT" \
            PYTHONPATH="$ROOT_DIR:$ROOT_DIR/vendor/12306FairTicket${PYTHONPATH:+:$PYTHONPATH}" \
            "$py_bin" -m unittest discover -s tests -p 'test_*.py'
    fi
}

run_js_tests() {
    local js_targets=()
    if [ "${#TARGETS[@]}" -gt 0 ]; then
        local t
        for t in "${TARGETS[@]}"; do
            [[ "$t" == *.js ]] && js_targets+=("$t")
        done
        if [ "${#js_targets[@]}" -eq 0 ]; then
            return 0
        fi
    else
        local f
        for f in tests/test_*.js; do
            [ -f "$f" ] && js_targets+=("$f")
        done
    fi

    if [ "${#js_targets[@]}" -eq 0 ]; then
        return 0
    fi

    if ! command -v node >/dev/null 2>&1; then
        echo "[test][error] 未找到 node，无法运行 JS 测试" >&2
        exit 1
    fi

    echo "[test] JS tests via node ($(node --version)) (${#js_targets[@]} files)"
    local f
    for f in "${js_targets[@]}"; do
        echo "  -> $f"
        node "$f"
    done
}

if [ "$RUN_PYTHON" -eq 1 ]; then
    run_python_tests
fi

if [ "$RUN_JS" -eq 1 ]; then
    run_js_tests
fi

echo "[test] ALL PASSED"
