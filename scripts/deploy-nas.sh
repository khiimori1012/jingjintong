#!/usr/bin/env bash
# 京津通 NAS 一键部署
#
# 用法：
#   bash scripts/deploy-nas.sh --setup                    # 首次：建 NAS 目录 + 上传 .env（交互式）
#   bash scripts/deploy-nas.sh                            # 默认 --deploy：测试 → 备份 → 标记 :prev → 同步 → 重建
#   bash scripts/deploy-nas.sh --deploy [--skip-tests] [--force]
#   bash scripts/deploy-nas.sh --rollback [--force]       # 回滚到上一次部署前标记的 train-grabber:prev
#   bash scripts/deploy-nas.sh --restart [--force]        # 仅 restart，不重建镜像（改 .env 后用）
#   bash scripts/deploy-nas.sh --logs                     # tail 远程日志
#   bash scripts/deploy-nas.sh --status                   # 容器状态 + 健康检查 + 认证入口（兼容访问口令锁）
#   bash scripts/deploy-nas.sh --backup                   # 远程 backup.sh + 拉回 backups/
#
# 配置：
#   复制 .env.deploy.example 为 .env.deploy（chmod 600）填写 NAS_USER / NAS_HOST / NAS_PORT；
#   也可以直接通过环境变量传入，环境变量始终优先覆盖 .env.deploy。

set -euo pipefail

# cd 到项目根（先定位目录以便加载 .env.deploy）
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

# 颜色
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
BLUE='\033[0;34m'
NC='\033[0m'

log()   { echo -e "${BLUE}[$(date +%H:%M:%S)]${NC} $*"; }
ok()    { echo -e "${GREEN}[$(date +%H:%M:%S)] ✓${NC} $*"; }
warn()  { echo -e "${YELLOW}[$(date +%H:%M:%S)] ⚠${NC} $*"; }
error() { echo -e "${RED}[$(date +%H:%M:%S)] ✗${NC} $*" >&2; }
step()  { echo -e "\n${BLUE}━━━ $* ━━━${NC}"; }

# ═══ 解析参数（在校验配置前完成，保证 --help 随时可用）════════════════
MODE="deploy"
FORCE=0
SKIP_TESTS=0
for arg in "$@"; do
  case "$arg" in
    --setup)      MODE="setup" ;;
    --deploy)     MODE="deploy" ;;
    --rollback)   MODE="rollback" ;;
    --restart)    MODE="restart" ;;
    --logs)       MODE="logs" ;;
    --status)     MODE="status" ;;
    --backup)     MODE="backup" ;;
    --force)      FORCE=1 ;;
    --skip-tests) SKIP_TESTS=1 ;;
    --help|-h)
      sed -n '2,16p' "$0"
      exit 0
      ;;
    *)
      error "未知参数: $arg（--help 看用法）"
      exit 1
      ;;
  esac
done

# ═══ 配置加载（优先级：环境变量 > .env.deploy > 安全默认值）══════════
_ENV_NAS_USER="${NAS_USER-}"
_ENV_NAS_HOST="${NAS_HOST-}"
_ENV_NAS_CONNECT_HOST="${NAS_CONNECT_HOST-}"
_ENV_NAS_PORT="${NAS_PORT-}"
_ENV_NAS_DIR="${NAS_DIR-}"
_ENV_CONTAINER_NAME="${CONTAINER_NAME-}"
_ENV_HOST_PORT="${HOST_PORT-}"
_ENV_HEALTH_TIMEOUT="${HEALTH_TIMEOUT-}"
_ENV_KEEP_DAYS="${KEEP_DAYS-}"
_ENV_GATE_TOKEN="${GATE_TOKEN-}"
_ENV_REMOTE_ACCESS_PASSWORD="${REMOTE_ACCESS_PASSWORD-}"

DEPLOY_ENV_FILE="${DEPLOY_ENV_FILE:-$ROOT_DIR/.env.deploy}"
if [ -f "$DEPLOY_ENV_FILE" ]; then
  # shellcheck disable=SC1090
  set -a
  source "$DEPLOY_ENV_FILE"
  set +a
fi

[ -n "$_ENV_NAS_USER" ] && NAS_USER="$_ENV_NAS_USER"
[ -n "$_ENV_NAS_HOST" ] && NAS_HOST="$_ENV_NAS_HOST"
[ -n "$_ENV_NAS_CONNECT_HOST" ] && NAS_CONNECT_HOST="$_ENV_NAS_CONNECT_HOST"
[ -n "$_ENV_NAS_PORT" ] && NAS_PORT="$_ENV_NAS_PORT"
[ -n "$_ENV_NAS_DIR" ] && NAS_DIR="$_ENV_NAS_DIR"
[ -n "$_ENV_CONTAINER_NAME" ] && CONTAINER_NAME="$_ENV_CONTAINER_NAME"
[ -n "$_ENV_HOST_PORT" ] && HOST_PORT="$_ENV_HOST_PORT"
[ -n "$_ENV_HEALTH_TIMEOUT" ] && HEALTH_TIMEOUT="$_ENV_HEALTH_TIMEOUT"
[ -n "$_ENV_KEEP_DAYS" ] && KEEP_DAYS="$_ENV_KEEP_DAYS"
[ -n "$_ENV_GATE_TOKEN" ] && GATE_TOKEN="$_ENV_GATE_TOKEN"
[ -n "$_ENV_REMOTE_ACCESS_PASSWORD" ] && REMOTE_ACCESS_PASSWORD="$_ENV_REMOTE_ACCESS_PASSWORD"

NAS_USER="${NAS_USER:-}"
NAS_HOST="${NAS_HOST:-}"
NAS_CONNECT_HOST="${NAS_CONNECT_HOST:-}"
NAS_PORT="${NAS_PORT:-22}"
NAS_DIR="${NAS_DIR:-train}"
CONTAINER_NAME="${CONTAINER_NAME:-train-grabber}"
IMAGE_NAME="${IMAGE_NAME:-train-grabber}"
HOST_PORT="${HOST_PORT:-12306}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-60}"
KEEP_DAYS="${KEEP_DAYS:-30}"
GATE_TOKEN="${GATE_TOKEN:-}"
REMOTE_ACCESS_PASSWORD="${REMOTE_ACCESS_PASSWORD:-}"

if [ -z "$NAS_USER" ] || [ -z "$NAS_HOST" ]; then
  error "缺少 NAS_USER 或 NAS_HOST 配置！"
  error "请复制模板并填写（不会进入 git）："
  echo "  cp .env.deploy.example .env.deploy && chmod 600 .env.deploy" >&2
  echo "或在命令行显式传入环境变量：NAS_USER=... NAS_HOST=... bash scripts/deploy-nas.sh" >&2
  exit 1
fi

NAS_SSH="$NAS_USER@$NAS_HOST"
NAS_SSH_EXTRA=()
if [ -n "$NAS_CONNECT_HOST" ]; then
  NAS_SSH_EXTRA+=(-o "HostName=$NAS_CONNECT_HOST")
fi

nas_ssh() {
  ssh -p "$NAS_PORT" "${NAS_SSH_EXTRA[@]}" -o ConnectTimeout=10 -o ServerAliveInterval=60 -o LogLevel=ERROR "$NAS_SSH" "$@"
}

# 群晖 sshd 默认 PATH 不含 /usr/local/bin（docker 装在那），所以每次显式 export
nas_exec() {
  nas_ssh "export PATH=/usr/local/bin:/usr/bin:\$PATH; $1"
}

nas_compose() {
  # sudo docker compose v2（群晖 DSM 7 默认装了 docker-compose-plugin）
  # 双 -f：docker-compose.nas.yml 覆盖主文件，加 network_mode:host 绕过 bridge DNS 拦截
  nas_exec "cd ~/$NAS_DIR && sudo docker compose -f docker-compose.yml -f docker-compose.nas.yml $1"
}

nas_rsync() {
  local rsh="ssh -p $NAS_PORT -o ConnectTimeout=10 -o ServerAliveInterval=60 -o LogLevel=ERROR"
  if [ -n "$NAS_CONNECT_HOST" ]; then
    rsh="$rsh -o HostName=$NAS_CONNECT_HOST"
  fi
  rsync -avz -e "$rsh" "$@"
}

# ═══ 工具函数：健康检查 / 活跃抢票守卫 / 本地测试 / 镜像回滚标签 ═══════
wait_for_health() {
  step "健康检查"
  log "等待 /api/health（最多 ${HEALTH_TIMEOUT}s）..."
  # 用 GET 不用 --spider：FastAPI 默认不注册 HEAD 路由，--spider 会拿到 404 误判。
  local elapsed=0
  while [ "$elapsed" -lt "$HEALTH_TIMEOUT" ]; do
    if nas_exec "wget -q -O /dev/null --no-proxy --tries=1 --timeout=5 http://localhost:$HOST_PORT/api/health" 2>/dev/null; then
      ok "/api/health 200"
      return 0
    fi
    sleep 2
    elapsed=$((elapsed + 2))
  done
  error "健康检查超时，容器日志:"
  nas_compose "logs --tail 30 $CONTAINER_NAME" || true
  return 1
}

check_active_grab() {
  step "活跃抢票守卫检查"
  local running
  running="$(nas_exec "sudo docker inspect -f '{{.State.Running}}' $CONTAINER_NAME 2>/dev/null || echo false")"
  if [ "$running" != "true" ]; then
    ok "容器当前未运行，无需避让"
    return 0
  fi

  local probe_out rc
  set +e
  probe_out="$(nas_exec "sudo docker exec $CONTAINER_NAME python -c \"import fcntl, glob, os, sys
active = []
for p in sorted(glob.glob('/app/data/users/*/booking_session.lock')):
    with open(p, 'a') as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except BlockingIOError:
            active.append(os.path.basename(os.path.dirname(p)))
if active:
    print(','.join(active))
    sys.exit(2)
\"" 2>&1)"
  rc=$?
  set -e

  if [ "$rc" -eq 0 ]; then
    ok "当前无活跃抢票任务，可以安全重启/重建"
    return 0
  elif [ "$rc" -eq 2 ]; then
    if [ "$FORCE" -eq 1 ]; then
      warn "检测到活跃抢票锁（users: ${probe_out:-unknown}），已传入 --force 强制继续"
      return 0
    fi
    error "检测到正在进行的抢票任务（users: ${probe_out:-unknown}），中止操作以免中断下单！"
    error "如确认需要强制中断，请显式传入 --force"
    exit 1
  else
    if [ "$FORCE" -eq 1 ]; then
      warn "活跃抢票状态探测失败（rc=$rc），已传入 --force 强制继续"
      return 0
    fi
    error "活跃抢票状态探测失败（rc=$rc），默认安全拦截；如需覆盖请显式传入 --force"
    [ -n "$probe_out" ] && echo "  详情: $probe_out" >&2
    exit 1
  fi
}

run_local_tests() {
  step "部署前本地离线测试"
  if [ "$SKIP_TESTS" -eq 1 ]; then
    warn "已显式传入 --skip-tests，跳过部署前本地测试"
    return 0
  fi
  if [ ! -f "$ROOT_DIR/scripts/test.sh" ]; then
    error "缺少 scripts/test.sh，无法执行部署前测试（如需跳过请传 --skip-tests）"
    exit 1
  fi
  bash "$ROOT_DIR/scripts/test.sh"
  ok "本地离线测试全部通过"
}

run_predeploy_nas_backup() {
  step "部署前 NAS 自动备份"
  if ! nas_exec "test -d ~/$NAS_DIR/data || test -d ~/$NAS_DIR/runtime/users" 2>/dev/null; then
    warn "NAS 尚无 data/ 或 runtime/users/（首次部署），跳过部署前备份"
    return 0
  fi
  nas_exec "cd ~/$NAS_DIR && KEEP_DAYS='$KEEP_DAYS' CONTAINER_NAME='$CONTAINER_NAME' bash scripts/backup.sh"
  ok "部署前 NAS 备份完成"
}

tag_prev_image() {
  if nas_exec "sudo docker image inspect ${IMAGE_NAME}:latest >/dev/null 2>&1"; then
    nas_exec "sudo docker tag ${IMAGE_NAME}:latest ${IMAGE_NAME}:prev"
    ok "已标记回滚镜像 ${IMAGE_NAME}:prev"
  else
    warn "NAS 尚无现有 ${IMAGE_NAME}:latest 镜像（首次部署），跳过 :prev 标记"
  fi
}

# ═══ Preflight：sync 前的环境检查 ══════════════════════════════
do_preflight() {
  step "Preflight 环境检查"

  log "本地必要文件..."
  local missing=""
  for f in Dockerfile docker-compose.yml requirements.txt .env app/main.py vendor/12306FairTicket/ticket_app/client.py; do
    [ -e "$f" ] || missing="$missing $f"
  done
  if [ -n "$missing" ]; then
    error "缺少:$missing"
    error "提示：vendor/ 没东西就先跑 bash prepare.sh"
    exit 1
  fi
  ok "本地文件齐"

  log "检查 .env 关键字段..."
  if ! grep -q "^ALLOW_ORIGINS=" .env || ! grep -q "ALLOW_ORIGINS=\".*$NAS_HOST" .env; then
    warn ".env 里 ALLOW_ORIGINS 未包含 $NAS_HOST —— 浏览器跨主机访问会被 CORS 拦"
    warn "继续 5s（Ctrl+C 取消）..."
    sleep 5
  else
    ok ".env ALLOW_ORIGINS 已含 $NAS_HOST"
  fi

  log "SSH 连通性..."
  if ! nas_ssh "echo ok" >/dev/null 2>&1; then
    error "SSH 连接失败: $NAS_SSH:$NAS_PORT"
    error "确认：1) 网络通 2) ssh key 已加入 NAS 3) NAS SSH 服务已开"
    exit 1
  fi
  ok "SSH 通"

  log "NAS Docker 权限..."
  if ! nas_exec "sudo -n docker ps" >/dev/null 2>&1; then
    error "NAS 上 'sudo docker' 不能免密执行"
    error "在 NAS 上运行（一次性）:"
    echo "  sudo sh -c 'echo \"$NAS_USER ALL=(ALL) NOPASSWD: /usr/local/bin/docker, /usr/local/bin/docker-compose\" > /etc/sudoers.d/docker-nopasswd'"
    exit 1
  fi
  ok "NAS sudo docker 免密可用"

  log "NAS 目录..."
  if ! nas_exec "test -d ~/$NAS_DIR" 2>/dev/null; then
    error "NAS 上 ~/$NAS_DIR 不存在 —— 先跑 --setup"
    exit 1
  fi
  ok "~/$NAS_DIR 存在"
}

# ═══ --setup：首次初始化 ═════════════════════════════════════
do_setup() {
  step "首次初始化 NAS 环境"

  log "SSH 连通性..."
  if ! nas_ssh "echo ok" >/dev/null 2>&1; then
    error "SSH 不通 $NAS_SSH:$NAS_PORT，setup 中止"
    exit 1
  fi
  ok "SSH 通"

  log "创建 NAS 目录结构..."
  nas_exec "mkdir -p ~/$NAS_DIR/{data,runtime,log,backups}"
  ok "~/$NAS_DIR/{data,runtime,log,backups} 已创建"

  log "验证 sudo docker 权限..."
  if nas_exec "sudo -n docker ps" >/dev/null 2>&1; then
    ok "sudo docker 免密可用"
  else
    warn "sudo docker 需要密码 —— 在 NAS 上执行（一次性）:"
    echo "  sudo sh -c 'echo \"$NAS_USER ALL=(ALL) NOPASSWD: /usr/local/bin/docker, /usr/local/bin/docker-compose\" > /etc/sudoers.d/docker-nopasswd'"
    echo ""
    read -rp "配置完成后按回车继续，或 Ctrl+C 退出: " _
    if ! nas_exec "sudo -n docker ps" >/dev/null 2>&1; then
      error "仍不可用，请手动检查"
      exit 1
    fi
    ok "现在可用了"
  fi

  # 检查 NAS 上是否已有 .env
  if nas_exec "test -f ~/$NAS_DIR/.env" 2>/dev/null; then
    warn "NAS 上已有 .env"
    read -rp "覆盖？[y/N] " yn
    if [[ ! "$yn" =~ ^[Yy]$ ]]; then
      log "保留 NAS 上原 .env，不上传"
    else
      nas_rsync .env "$NAS_SSH:~/$NAS_DIR/.env"
      ok ".env 已覆盖上传"
    fi
  else
    log "上传本地 .env 到 NAS..."
    nas_rsync .env "$NAS_SSH:~/$NAS_DIR/.env"
    ok ".env 已上传"
  fi

  echo ""
  ok "Setup 完成"
  echo ""
  echo "下一步："
  echo "  bash scripts/deploy-nas.sh --deploy   # 同步代码 + 首次 build + 启动"
}

# ═══ --deploy：测试 + 守卫 + 同步 + 备份 + 标记 :prev + 重建 ══════
do_deploy() {
  run_local_tests
  check_active_grab

  step "Phase 1: 同步代码到 NAS"

  # 与 .dockerignore 对齐：排除运行时数据、测试、文档、IDE/代理元数据与本地配置文件
  nas_rsync --delete \
    --exclude='.env' \
    --exclude='.env.example' \
    --exclude='.env.deploy' \
    --exclude='.env.deploy.example' \
    --exclude='data/' \
    --exclude='runtime/' \
    --exclude='log/' \
    --exclude='backups/' \
    --exclude='tests/' \
    --exclude='docs/' \
    --exclude='.agents/' \
    --exclude='.claude/' \
    --exclude='TODO.md' \
    --exclude='*.md' \
    --exclude='Caddyfile.example' \
    --exclude='.dummy_ignore_check' \
    --exclude='docker-compose.override.yml' \
    --exclude='.git/' \
    --exclude='.gitignore' \
    --exclude='__pycache__' \
    --exclude='**/__pycache__' \
    --exclude='*.pyc' \
    --exclude='.venv/' \
    --exclude='.DS_Store' \
    --exclude='* [2-9]' \
    --exclude='* [2-9].*' \
    --exclude='vendor/supercronic-*' \
    --exclude='vendor/12306FairTicket/.git/' \
    --exclude='vendor/12306FairTicket/.runtime/' \
    --exclude='vendor/12306FairTicket/__pycache__/' \
    ./ "$NAS_SSH:~/$NAS_DIR/"
  ok "代码同步完成"

  # .env 单独检查：本地有改动时提示要不要上传（非交互模式下绝不覆盖 NAS .env）
  if ! nas_exec "diff -q ~/$NAS_DIR/.env -" < .env >/dev/null 2>&1; then
    warn "本地 .env 与 NAS 上不同"
    if [ -t 0 ]; then
      read -rp "上传本地 .env？[y/N] " yn
      if [[ "$yn" =~ ^[Yy]$ ]]; then
        nas_rsync .env "$NAS_SSH:~/$NAS_DIR/.env"
        ok ".env 已同步"
      fi
    else
      log "非交互模式：保留 NAS 上原 .env，不覆盖"
    fi
  fi

  run_predeploy_nas_backup

  step "Phase 2: 标记回滚镜像 + NAS 上 build + 启动"
  tag_prev_image
  log "docker compose up -d --build（首次 1-2 分钟，后续秒级）..."
  nas_compose "up -d --build"
  ok "容器已启动"

  wait_for_health

  log "容器最近 10 行日志："
  nas_compose "logs --tail 10 $CONTAINER_NAME" 2>&1 | head -30

  echo ""
  ok "部署完成"
  echo "  浏览器访问: http://$NAS_HOST:$HOST_PORT"
  echo "  局域网访问: http://<NAS_LAN_IP>:$HOST_PORT"
  echo ""
  echo "  回滚上版:   bash scripts/deploy-nas.sh --rollback"
  echo "  tail 日志:  bash scripts/deploy-nas.sh --logs"
  echo "  容器状态:   bash scripts/deploy-nas.sh --status"
}

# ═══ --rollback：恢复到上一次部署前标记的 :prev 镜像 ═══════════
do_rollback() {
  step "回滚到 ${IMAGE_NAME}:prev"

  if ! nas_exec "sudo docker image inspect ${IMAGE_NAME}:prev >/dev/null 2>&1"; then
    error "NAS 上不存在回滚镜像 ${IMAGE_NAME}:prev，无法回滚"
    exit 1
  fi

  check_active_grab

  log "将 ${IMAGE_NAME}:prev 恢复为 ${IMAGE_NAME}:latest ..."
  nas_exec "sudo docker tag ${IMAGE_NAME}:prev ${IMAGE_NAME}:latest"
  log "以 --no-build 重建并启动容器..."
  nas_compose "up -d --no-build"
  ok "已切换回上一版镜像"

  wait_for_health
  ok "回滚完成"
}

# ═══ --restart：仅 restart（改 .env 后用） ═══════════════════
do_restart() {
  check_active_grab
  step "重启容器（不重建镜像）"

  # .env 改了的话需要先同步过去
  if ! nas_exec "diff -q ~/$NAS_DIR/.env -" < .env >/dev/null 2>&1; then
    log "检测到本地 .env 与 NAS 不同，先同步..."
    nas_rsync .env "$NAS_SSH:~/$NAS_DIR/.env"
    ok ".env 已同步"
    # 注意：env_file 改动需要 up -d 重建容器才生效，restart 不够
    log "docker compose up -d（env_file 改动需要重建容器才生效）..."
    nas_compose "up -d --no-build"
  else
    log "docker compose restart..."
    nas_compose "restart $CONTAINER_NAME"
  fi
  wait_for_health
  ok "重启完成"
}

# ═══ --logs：tail 远程日志 ═════════════════════════════════
do_logs() {
  log "tail 远程容器日志（Ctrl+C 退出）..."
  nas_compose "logs -f --tail 100 $CONTAINER_NAME"
}

# ═══ --status：容器状态 + 健康检查 + 兼容口令锁的认证检查 ═══════
do_status() {
  step "容器状态"
  nas_compose "ps"

  echo ""
  step "健康检查"
  if nas_exec "wget -q -O - --no-proxy http://localhost:$HOST_PORT/api/health" 2>/dev/null; then
    echo ""
    ok "/api/health 200"
  else
    error "/api/health 不通"
  fi

  echo ""
  step "认证入口状态"
  # 在容器内通过 stdlib urllib 探测 /api/gate/status 与 /api/auth/me；
  # 若开启了 REMOTE_ACCESS_PASSWORD，自动复用容器内环境变量（或传入的 GATE_TOKEN）
  # 换取 gate_token，避免口令锁开启时误报 401 且不经 SSH 命令行暴露口令。
  nas_exec "sudo docker exec -e STATUS_PORT='$HOST_PORT' -e STATUS_GATE_TOKEN='$GATE_TOKEN' -i $CONTAINER_NAME python -" <<'PY' || echo "请求失败"
import http.cookiejar
import json
import os
import urllib.error
import urllib.request

port = os.environ.get("STATUS_PORT", "12306")
base = f"http://127.0.0.1:{port}"
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPCookieProcessor(jar),
)

def req(path, method="GET", body=None, extra_headers=None):
    headers = {"Origin": base}
    if extra_headers:
        headers.update(extra_headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    r = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    with opener.open(r, timeout=5) as resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")

gate_status = {}
try:
    _, raw = req("/api/gate/status")
    gate_status = json.loads(raw)
except Exception as exc:
    print(f"gate_status 检查失败: {exc}")

extra = {}
gate_token = os.environ.get("STATUS_GATE_TOKEN", "").strip()
if gate_token:
    extra["Cookie"] = f"gate_token={gate_token}"
elif gate_status.get("enabled") and not gate_status.get("authenticated"):
    pw = os.environ.get("REMOTE_ACCESS_PASSWORD", "").strip()
    if pw:
        try:
            req("/api/gate/login", method="POST", body={"password": pw})
        except urllib.error.HTTPError as exc:
            print(f"gate 登录失败: HTTP {exc.code}")
    else:
        print("访问口令锁已开启，且未提供 GATE_TOKEN / REMOTE_ACCESS_PASSWORD")

try:
    status, raw = req("/api/auth/me", extra_headers=extra)
    print(f"gate_enabled={bool(gate_status.get('enabled'))} http={status} body={raw}")
except urllib.error.HTTPError as exc:
    print(f"gate_enabled={bool(gate_status.get('enabled'))} http={exc.code} detail={exc.read().decode('utf-8', errors='replace')}")
PY
  echo ""
}

# ═══ --backup：远程跑 backup.sh + rsync 回来 ════════════════
do_backup() {
  step "NAS 上跑 backup.sh"

  if ! nas_exec "test -f ~/$NAS_DIR/scripts/backup.sh" 2>/dev/null; then
    error "NAS 上 ~/$NAS_DIR/scripts/backup.sh 不存在 —— 先 --deploy 同步代码"
    exit 1
  fi

  nas_exec "cd ~/$NAS_DIR && KEEP_DAYS='$KEEP_DAYS' CONTAINER_NAME='$CONTAINER_NAME' bash scripts/backup.sh"

  step "rsync 拉回本地 backups/"
  mkdir -p backups
  nas_rsync "$NAS_SSH:~/$NAS_DIR/backups/" backups/

  echo ""
  ok "备份完成"
  ls -lht backups/ | head -5
}

echo -e "${BLUE}═══ train-grabber NAS 部署 ═══${NC}"
echo "  模式: $MODE"
echo "  目标: $NAS_SSH:$NAS_PORT → ~/$NAS_DIR"
echo ""

case "$MODE" in
  setup)    do_setup ;;
  deploy)   do_preflight; do_deploy ;;
  rollback) do_preflight; do_rollback ;;
  restart)  do_preflight; do_restart ;;
  logs)     do_logs ;;
  status)   do_status ;;
  backup)   do_backup ;;
esac
