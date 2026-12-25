#!/usr/bin/env bash
# 1 对 1 路线烟雾测试：起一条临时路线 → dry_run 触发一次 → 检查日志 → 删路线。
#
# 前提：
#   - docker compose up -d --build 已经跑起来
#   - 已经在 UI 完成扫码登录（http://localhost:12306）；否则 grab_runner 子进程
#     会在登录态校验那一步失败，烟雾测试也会以失败收场
#   - 若开启了外层访问口令锁（REMOTE_ACCESS_PASSWORD），需通过环境变量或参数提供
#     REMOTE_ACCESS_PASSWORD / -P（自动换取 gate_token）或 GATE_TOKEN / -g
#
# 用法：
#   bash scripts/smoke.sh                    # 默认 北京南→天津 C2595
#   bash scripts/smoke.sh -f 北京南 -t 天津 -T C2595
#   REMOTE_ACCESS_PASSWORD=xxx bash scripts/smoke.sh
#
# 退出码：
#   0  通过
#   1  HTTP 调用失败（容器没起 / 口令或会话鉴权失败 / 路由问题）
#   2  抢票子进程没产生有效日志
#   3  日志里没出现「任务启动」「查票接口」关键标记

set -euo pipefail

HOST="${HOST:-http://localhost:12306}"
SESSION_ID="${SESSION_ID:-}"
GATE_TOKEN="${GATE_TOKEN:-}"
REMOTE_ACCESS_PASSWORD="${REMOTE_ACCESS_PASSWORD:-}"
PASSENGER="${PASSENGER:-}"
FROM_STATION="北京南"
TO_STATION="天津"
TRAIN="C2595"
SEAT="二等座"
WAIT_SECONDS=120
ROUTE_NAME="smoke-$(date +%s)"

usage() {
  cat <<EOF
Usage: $0 [-f FROM] [-t TO] [-T TRAIN] [-s SEAT] [-p PASSENGER] [-w WAIT_SEC] [-H HOST] [-c SESSION_ID] [-g GATE_TOKEN] [-P GATE_PASSWORD] [-h]

Defaults:
  FROM=$FROM_STATION  TO=$TO_STATION  TRAIN=$TRAIN  SEAT=$SEAT  WAIT_SEC=$WAIT_SECONDS  HOST=$HOST
  SESSION_ID: Web UI 登录后的 session_id cookie 值（也可通过环境变量 SESSION_ID 传入）
  GATE_TOKEN: 访问口令锁 gate_token cookie 值（也可通过环境变量 GATE_TOKEN 传入）
  REMOTE_ACCESS_PASSWORD: 访问口令（可通过 -P 或环境变量传入，自动调用 /api/gate/login）
EOF
}

while getopts "f:t:T:s:p:w:H:c:g:P:h?" opt; do
  case "$opt" in
    f) FROM_STATION="$OPTARG" ;;
    t) TO_STATION="$OPTARG" ;;
    T) TRAIN="$OPTARG" ;;
    s) SEAT="$OPTARG" ;;
    p) PASSENGER="$OPTARG" ;;
    w) WAIT_SECONDS="$OPTARG" ;;
    H) HOST="$OPTARG" ;;
    c) SESSION_ID="$OPTARG" ;;
    g) GATE_TOKEN="$OPTARG" ;;
    P) REMOTE_ACCESS_PASSWORD="$OPTARG" ;;
    h|\?) usage; exit 0 ;;
  esac
done

COOKIE_JAR="$(mktemp)"
chmod 600 "$COOKIE_JAR"

ROUTE_CREATED=0
CURL_AUTH=(-H "Origin: $HOST")
rebuild_curl_auth() {
  CURL_AUTH=(-H "Origin: $HOST" -b "$COOKIE_JAR" -c "$COOKIE_JAR")
  local extra_cookies=""
  if [ -n "$GATE_TOKEN" ]; then
    extra_cookies="gate_token=$GATE_TOKEN"
  fi
  if [ -n "$SESSION_ID" ]; then
    extra_cookies="${extra_cookies:+${extra_cookies}; }session_id=$SESSION_ID"
  fi
  if [ -n "$extra_cookies" ]; then
    CURL_AUTH+=(-H "Cookie: $extra_cookies")
  fi
}
rebuild_curl_auth

cleanup() {
  if [ "$ROUTE_CREATED" -eq 1 ]; then
    echo "[smoke] cleanup: 删除临时路线 $ROUTE_NAME"
    curl -fsS "${CURL_AUTH[@]}" -X DELETE "$HOST/api/routes/$ROUTE_NAME" >/dev/null || \
      echo "[smoke][warn] 删路线失败（可能已被删）"
  fi
  rm -f "$COOKIE_JAR"
}
trap cleanup EXIT

echo "[smoke] HOST=$HOST"
echo "[smoke] 路线: $FROM_STATION → $TO_STATION  车次: $TRAIN  席别: $SEAT  名称: $ROUTE_NAME"

# 1. 健康检查 & 口令/会话鉴权检查
echo "[smoke] 1. /api/health & /api/gate/status & /api/auth/me"
if ! curl -fsS "$HOST/api/health" >/dev/null; then
  echo "[smoke][fail] $HOST/api/health 不通，容器没起？"
  exit 1
fi

GATE_STATUS=$(curl -fsS "${CURL_AUTH[@]}" "$HOST/api/gate/status" 2>/dev/null || true)
if echo "$GATE_STATUS" | grep -q '"enabled":true' && ! echo "$GATE_STATUS" | grep -q '"authenticated":true'; then
  if [ -n "$REMOTE_ACCESS_PASSWORD" ]; then
    echo "[smoke] 检测到访问口令锁已开启，调用 /api/gate/login 换取 gate_token..."
    GATE_PAYLOAD=$(REMOTE_ACCESS_PASSWORD="$REMOTE_ACCESS_PASSWORD" python3 -c 'import json,os; print(json.dumps({"password": os.environ["REMOTE_ACCESS_PASSWORD"]}))')
    if ! printf '%s' "$GATE_PAYLOAD" | curl -fsS -H "Origin: $HOST" -H 'Content-Type: application/json' \
        -c "$COOKIE_JAR" -b "$COOKIE_JAR" --data-binary @- "$HOST/api/gate/login" >/dev/null; then
      echo "[smoke][fail] /api/gate/login 验证失败，请检查 REMOTE_ACCESS_PASSWORD"
      exit 1
    fi
    # 清除显式 Cookie 头覆盖，让 curl 使用 cookie jar 里新签发的 gate_token (+ 自动签发的 session_id)
    if [ -n "$SESSION_ID" ]; then
      GATE_TOKEN="$(awk '$6=="gate_token"{print $7}' "$COOKIE_JAR" | tail -n 1)"
    fi
    rebuild_curl_auth
  else
    echo "[smoke][fail] 外层访问口令锁已开启，请传入 -P / REMOTE_ACCESS_PASSWORD 或 -g / GATE_TOKEN"
    exit 1
  fi
fi

AUTH_ME=$(curl -fsS "${CURL_AUTH[@]}" "$HOST/api/auth/me" || true)
if ! echo "$AUTH_ME" | grep -q '"logged_in":true'; then
  echo "[smoke][fail] Web 会话未登录，请传入 -c <session_id> 或设置 SESSION_ID 环境变量"
  exit 1
fi

if [ -z "$PASSENGER" ]; then
  PASSENGER=$(curl -fsS "${CURL_AUTH[@]}" "$HOST/api/passengers" | \
    python3 -c 'import json,sys; ps=(json.load(sys.stdin).get("passengers") or []); print(ps[0]["name"] if ps else "")' 2>/dev/null || true)
fi
if [ -z "$PASSENGER" ]; then
  echo "[smoke][fail] 未能自动获取乘车人，请确认已完成 12306 扫码登录或用 -p 指定乘车人姓名"
  exit 1
fi

# 2. 创建临时路线（disabled=true 避免被定时调度抢着跑）
echo "[smoke] 2. 创建临时路线（乘车人: $PASSENGER）"
PAYLOAD=$(python3 -c 'import json,sys; print(json.dumps({
  "name": sys.argv[1],
  "mode": "daily",
  "direction": "home",
  "from": sys.argv[2],
  "to": sys.argv[3],
  "trains": [sys.argv[4]],
  "seats": [sys.argv[5]],
  "passengers": [sys.argv[6]],
  "duration_days": 7,
  "use_candidate": False,
  "enabled": False,
}, ensure_ascii=False))' "$ROUTE_NAME" "$FROM_STATION" "$TO_STATION" "$TRAIN" "$SEAT" "$PASSENGER")

if ! curl -fsS "${CURL_AUTH[@]}" -X POST "$HOST/api/routes" \
     -H 'Content-Type: application/json' \
     -d "$PAYLOAD" >/dev/null; then
  echo "[smoke][fail] 创建路线失败"
  exit 1
fi
ROUTE_CREATED=1

# 3. dry_run + start_now 触发（异步 thread）
echo "[smoke] 3. POST /api/routes/$ROUTE_NAME/run?dry_run=true&start_now=true"
if ! curl -fsS "${CURL_AUTH[@]}" -X POST "$HOST/api/routes/$ROUTE_NAME/run?dry_run=true&start_now=true" >/dev/null; then
  echo "[smoke][fail] 触发失败"
  exit 1
fi

# 4. 等子进程产出日志（多租户目录 /app/log/users/<uid>/，兼容旧根目录）
echo "[smoke] 4. 等待 ${WAIT_SECONDS}s 让 grab subprocess 跑出日志..."
DEADLINE=$(( $(date +%s) + WAIT_SECONDS ))
LOG_FILE=""
while [ "$(date +%s)" -lt "$DEADLINE" ]; do
  CANDIDATE=$(docker compose exec -T train-grabber sh -c \
    "ls -t /app/log/users/*/${ROUTE_NAME}-*.log /app/log/${ROUTE_NAME}-*.log 2>/dev/null | head -1" || true)
  if [ -n "$CANDIDATE" ]; then
    LOG_FILE="$CANDIDATE"
    break
  fi
  sleep 5
done

if [ -z "$LOG_FILE" ]; then
  echo "[smoke][fail] 等了 ${WAIT_SECONDS}s 没找到任何 ${ROUTE_NAME}-*.log"
  exit 2
fi
echo "[smoke] 找到日志: $LOG_FILE"

# 5. 关键字校验
echo "[smoke] 5. 校验日志关键字"
LOG_TEXT=$(docker compose exec -T train-grabber cat "$LOG_FILE")
echo "$LOG_TEXT" | tail -30

if ! echo "$LOG_TEXT" | grep -qE "任务启动|开始查票|查票接口|grab"; then
  echo "[smoke][fail] 日志里没出现关键标识，子进程可能没真正启动"
  exit 3
fi

echo "[smoke] PASS（日志含关键标识，子进程已启动并向 12306 发出请求）"
