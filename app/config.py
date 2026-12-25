"""应用级配置常量（路径、环境变量）。

多租户改造（v0.7+）：所有用户专属数据放在 `data/users/<user_id>/` 与
`runtime/users/<user_id>/` 下；老的根目录路径作为 LEGACY_* 保留，仅供启动时迁移使用。
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import urlsplit

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CONTAINER_ROOT = Path("/app")
ROOT = Path(
    os.environ.get("TRAIN_ROOT")
    or (_CONTAINER_ROOT if (_CONTAINER_ROOT / "app").is_dir() else _REPO_ROOT)
)
APP_DIR = ROOT  # 我们的 FastAPI 代码所在目录（容器内为 /app，本机为仓库根）
FAIRTICKET_DIR = (
    ROOT / "12306FairTicket"
    if (ROOT / "12306FairTicket").is_dir() or not (ROOT / "vendor" / "12306FairTicket").is_dir()
    else ROOT / "vendor" / "12306FairTicket"
)
LOG_DIR = ROOT / "log"

_VALID_USER_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}\Z")

# 2026 版《列车车次编排规定》下北京—天津—滨海走廊的高铁/城际/动车组字头：
# C(城际)、G(350km/h 复兴号)、D(动集)、T(300km/h 动车组)、K(200-250km/h 动车组)、X(>350km/h 复兴号)；
# 不含市郊 S 与普速 Z/N/V/Y。
EMU_TRAIN_PREFIXES: tuple[str, ...] = ("C", "G", "D", "T", "K", "X")
EMU_TRAIN_PREFIX_RE = re.compile(r"^[CGDTKX]\d", re.IGNORECASE)


def validate_user_id(user_id: str) -> str:
    if not isinstance(user_id, str) or not _VALID_USER_ID.fullmatch(user_id):
        raise ValueError(f"非法 user_id: {user_id!r}")
    return user_id

# ---- 全局共享 ----
DATA_DIR = ROOT / "data"
USERS_DIR = DATA_DIR / "users"            # data/users/<user_id>/
RUNTIME_USERS_DIR = ROOT / "runtime" / "users"  # runtime/users/<user_id>/
LOG_USERS_DIR = LOG_DIR / "users"          # log/users/<user_id>/

# 全局共享配置
SESSIONS_FILE = DATA_DIR / "sessions.json"
OWNER_FILE = DATA_DIR / "owner.json"
APP_SETTINGS_FILE = DATA_DIR / "app_settings.json"
WHITELIST_FILE = DATA_DIR / "whitelist.json"
WHITELIST_MIGRATED_MARKER = DATA_DIR / ".whitelist_migrated"

# 老 invites.json 路径（仅 migration 模块用于一次性数据迁移）
INVITES_FILE = DATA_DIR / "invites.json"

# 12306 公开数据 / 系统级，不分用户
SALE_TIME_OVERRIDES = DATA_DIR / "sale_time_overrides.json"
SALE_TIME_OFFICIAL_FILE = DATA_DIR / "sale_time_official.json"
PRESALE_FILE = DATA_DIR / "presale.json"
ROUTE_WATCH_FILE = DATA_DIR / "route_watch.json"
JINGJIN_CATALOG_FILE = DATA_DIR / "jingjin_catalog.json"
VERSION_CHECK_STATE = DATA_DIR / "version_check_state.json"

# ---- 兼容老路径（仅用于迁移检测） ----
LEGACY_ROUTES_FILE = DATA_DIR / "routes.json"
LEGACY_PREFERENCES_FILE = DATA_DIR / "preferences.json"
LEGACY_GRAB_HISTORY_FILE = DATA_DIR / "grab_history.json"
LEGACY_ORDERS_CACHE_FILE = DATA_DIR / "orders_cache.json"
LEGACY_PENDING_PAYMENT_FILE = DATA_DIR / "pending_payment.json"
LEGACY_ROUTE_EXPIRY_FILE = DATA_DIR / "route_expiry_state.json"
LEGACY_CALENDAR_OVERRIDES_FILE = DATA_DIR / "calendar_overrides.json"
LEGACY_NOTIFY_CONFIG_FILE = DATA_DIR / "notify_config.json"
LEGACY_RUNTIME_DIR = FAIRTICKET_DIR / ".runtime"
LEGACY_SESSION_COOKIES = LEGACY_RUNTIME_DIR / "session.cookies"


def user_data_dir(user_id: str) -> Path:
    return USERS_DIR / validate_user_id(user_id)


def user_runtime_dir(user_id: str) -> Path:
    return RUNTIME_USERS_DIR / validate_user_id(user_id)


def user_log_dir(user_id: str) -> Path:
    return LOG_USERS_DIR / validate_user_id(user_id)


def user_routes_file(user_id: str) -> Path:
    return user_data_dir(user_id) / "routes.json"


def user_preferences_file(user_id: str) -> Path:
    return user_data_dir(user_id) / "preferences.json"


def user_grab_history_file(user_id: str) -> Path:
    return user_data_dir(user_id) / "grab_history.json"


def user_candidate_history_file(user_id: str) -> Path:
    return user_data_dir(user_id) / "candidate_history.json"


def user_orders_cache_file(user_id: str) -> Path:
    return user_data_dir(user_id) / "orders_cache.json"


def user_pending_payment_file(user_id: str) -> Path:
    return user_data_dir(user_id) / "pending_payment.json"


def user_route_expiry_file(user_id: str) -> Path:
    return user_data_dir(user_id) / "route_expiry_state.json"


def user_calendar_overrides_file(user_id: str) -> Path:
    return user_data_dir(user_id) / "calendar_overrides.json"


def user_notify_config_file(user_id: str) -> Path:
    return user_data_dir(user_id) / "notify_config.json"


def user_sale_alert_file(user_id: str) -> Path:
    return user_data_dir(user_id) / "sale_alert_state.json"


def user_session_cookies_file(user_id: str) -> Path:
    return user_runtime_dir(user_id) / "session.cookies"


def user_logout_notice_file(user_id: str) -> Path:
    return user_runtime_dir(user_id) / "logout_notice_state.json"


def normalize_public_url(raw: str | None) -> str:
    """校验并规范化外部访问入口地址，仅接受 http:// 或 https://，去掉末尾斜杠。"""
    value = (raw or "").strip()
    if not value or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return ""
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return value.rstrip("/")


# ---- 通用环境变量 ----
PASSENGER_NAME_DEFAULT = os.environ.get("PASSENGER_NAME", "").strip()
DRY_RUN_DEFAULT = os.environ.get("DRY_RUN", "false").lower() == "true"
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO")

# 公网直连外层访问口令（留空表示关闭，保持本地与单测 100% 向后兼容）
REMOTE_ACCESS_PASSWORD = os.environ.get("REMOTE_ACCESS_PASSWORD", "").strip()
# 公网访问入口地址（可选，配置后在登录失效提醒末尾附上直达链接）
APP_PUBLIC_URL = normalize_public_url(os.environ.get("APP_PUBLIC_URL", ""))

# 通知 - 渠道（只支持 Server 酱）
SERVERCHAN_KEY = os.environ.get("SERVERCHAN_KEY", "").strip()

# 通知 - 事件订阅（逗号分隔，留空则订阅全部默认事件）
_default_events = (
    "success,failed,error,login,network,"
    "payment_pending,candidate_success,candidate_submitted,candidate_failed,candidate_ended,train_update,"
    "route_expiring,calendar_outdated"
)
NOTIFY_EVENTS = [
    e.strip() for e in
    (os.environ.get("NOTIFY_EVENTS", "").strip() or _default_events).split(",")
    if e.strip()
]
