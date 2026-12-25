"""扫码登录、cookie 状态、获取常用联系人（多租户）。

一切公开 API 都需要 `user_id` 作为第一个参数。状态以 `_login_states[user_id]`
管理；cookies 写到 `runtime/users/<user_id>/session.cookies`（per-user）。

12306FairTicket 复用：每次构造 RailwayClient 都是 per-user 的 seed config，
SESSION_FILE 在配置里就是绝对路径，不会跟其他 user 互相覆盖。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import secrets
import sys
import logging
import re
import threading
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta
from http.cookiejar import LoadError, MozillaCookieJar
from pathlib import Path
from typing import Iterator, Optional
from urllib.parse import quote, urljoin, urlsplit

import requests

from . import config as cfg
from . import fairticket_config
from . import whitelist_store

__all__ = [
    "is_logged_in", "session_cookies_path", "logout_notice_path", "login_status",
    "build_qr_auth_url",
    "start_login_async", "qr_image_bytes", "get_passengers",
    "logout", "get_cached_passengers",
    "save_session_cookies",
    "mark_business_ok", "mark_business_failed", "mark_business_failed_silent",
    "clear_logout_notice_state",
    "all_logged_in_user_ids",
    "check_session_live",
    "refresh_passport_session",
    "authed_session", "check_session_with_recovery",
]

# 登录态判定的软窗口：最近 N 秒内有过成功的 12306 业务调用即视为在线。
LOGIN_FRESH_SECONDS = 25 * 60

# mark_business_failed 宽限窗口：刚 mark_business_ok 后 N 秒内的单次失败视为 LB 抖动，不翻 state。
# 场景：扫码成功 / get_passengers 成功后立刻被 loadOrders → _preflight_orders 调 check_session，
# 12306 LB 后端 session 复制偶尔有 1-3s 延迟，新 requests.Session 一上来 checkUser 回 flag=False，
# 但 5 min 后 auto_refresh 跑同样的接口能稳定 200。真挂了的 case：auto_refresh 5min 后会再 fail，
# 那次 last_ok 已经过窗口，正常翻 state。
FRESH_OK_GRACE_SECONDS = 30

# 注入 12306FairTicket 路径
sys.path.insert(0, str(cfg.FAIRTICKET_DIR))
from ticket_app.configuration import load_config as _load_cfg  # noqa: E402
from ticket_app.client import RailwayClient  # noqa: E402

log = logging.getLogger("train.login")
RECOVERY_INTERVAL_SECONDS = 30 * 60
NIGHT_PASSPORT_REFRESH_INTERVAL_SECONDS = 30 * 60
_PROFILE_RETRY_DELAYS = (0, 2, 4)
_BASE_URL = "https://kyfw.12306.cn"
_LOGIN_CONF = "/otn/login/conf"
_ACCOUNT_DETAILS = "/otn/modifyUser/initQueryUserInfoApi"
_QR_AUTH_URL_TEMPLATE = "https://mobile.12306.cn/otsmobile/h5/otsbussiness/downloadapp/downloadapp.html?loginUUID={uuid}"


def build_qr_auth_url(uuid: Optional[str]) -> Optional[str]:
    if not isinstance(uuid, str):
        return None
    cleaned = uuid.strip()
    if not cleaned:
        return None
    return _QR_AUTH_URL_TEMPLATE.format(uuid=quote(cleaned, safe=""))


def _active_qr_auth_url(state: dict) -> Optional[str]:
    if state.get("in_progress") and state.get("qr_path") and state.get("uuid"):
        return build_qr_auth_url(state.get("uuid"))
    return None
_AUTH_PUBLIC_NOTICES = re.compile(
    r"用户未登录|尚未登录|请您先登录|请先登录|请重新登录|请登录后重试|其他设备登录|异地登录"
    r"|登录(?:状态|信息|凭证)?(?:已?失效|已?过期|超时)|会话(?:已失效|已过期|超时)"
    r"|凭证(?:无效|已?失效|已?过期)|认证(?:失败|失效|过期)|验证(?:失败|不通过)"
    r"|系统(?:正在维护|维护中|维护|繁忙|忙)|服务(?:暂不可用|不可用|繁忙|异常)"
    r"|网络(?:可能存在问题|异常|错误|繁忙)|(?:请)?稍后(?:再试|重试)|请稍候再试"
    r"|访问(?:受限|频繁)|拒绝访问|身份核验|请完成验证|验证码|操作频繁|请求过于频繁",
    re.I,
)
_AUTH_PUBLIC_WORDS = re.compile(
    r"中国铁路|12306|当前|暂时|目前|该|此|系统|网络|服务|业务|用户|账号|登录|会话|购票"
    r"|状态|凭证|认证|验证|核验|有效|无效|失效|过期|超时|升级|维护|检修|繁忙|异常|错误|故障"
    r"|失败|成功|稍后|稍候|重新|重试|再试|频繁|受限|拒绝|访问|操作|请求|正在|无法|不可用"
    r"|可用|尚未|暂停|恢复|其他设备|异地|请您|请|已|未|中|不"
)


def _safe_auth_reject_detail(payload: dict) -> str:
    """提取脱敏后的 result_code 与公共提示摘录（≤60 字），绝不泄露 Cookie/Token/个人隐私。"""
    raw_code = str(payload.get("result_code", "")).strip()
    code = raw_code if re.fullmatch(r"-?[0-9]{1,4}", raw_code) else "unknown"
    raw_msg = payload.get("result_message")
    if not raw_msg:
        raw_msg = payload.get("messages")
    if isinstance(raw_msg, list):
        candidates = [item for item in raw_msg if isinstance(item, str)]
    elif isinstance(raw_msg, str):
        candidates = [raw_msg]
    else:
        candidates = []
    parts: list[str] = []
    for item in candidates:
        text = re.sub(r"\s+", " ", item).strip()
        if not text:
            continue
        if len(text) <= 60 and _AUTH_PUBLIC_WORDS.search(text):
            if not _AUTH_PUBLIC_WORDS.sub("", text).strip(" ，。！？、：；,.:;!?()（）"):
                parts.append(text)
                continue
        parts.extend(m.group() for m in _AUTH_PUBLIC_NOTICES.finditer(text))
    excerpt = "；".join(dict.fromkeys(parts))[:60]
    if excerpt:
        return f"result_code={code}，提示={excerpt}"
    return f"result_code={code}"


def _parse_iso_dt(value) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _night_backoff_until(now: datetime) -> datetime:
    target = now.replace(hour=5, minute=15, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


class RailwayResponseError(Exception):
    """12306 响应无法用于判断结果；不能据此认定用户掉线。"""


class AccountProfileRefused(RailwayResponseError):
    """账号资料请求被明确拒绝，本次扫码不再重复请求。"""


class LoginRequiredError(RuntimeError):
    """已确认未登录，且现有凭证未能恢复登录。"""


class ScanLimitError(RuntimeError):
    """公开扫码当前没有可用名额，或请求过于频繁。"""


def response_json(response, operation: str) -> dict:
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError:
        raise RailwayResponseError(f"{operation}返回了无法识别的内容") from None
    if not isinstance(payload, dict):
        raise RailwayResponseError(f"{operation}返回格式异常")
    return payload


def _login_accepted(payload: dict, operation: str) -> bool:
    code = str(payload.get("result_code", ""))
    if code == "0":
        return True
    if not re.fullmatch(r"-?[0-9]{1,4}", code):
        raise RailwayResponseError(f"{operation}未返回明确结果")
    message = str(payload.get("result_message") or payload.get("messages") or "")
    if re.search(r"维护|繁忙|稍后|频繁|网络|超时|验证码|核验|限制", message):
        raise RailwayResponseError(f"{operation}暂未确认，请稍后复查")
    if (code == "1" and not message) or re.search(r"未登录|请重新登录|登录.{0,4}(?:失效|过期)|凭证.{0,4}(?:无效|失效|过期)", message):
        return False
    raise RailwayResponseError(f"{operation}返回结果 {code}，尚不能确认登录是否失效")


@contextmanager
def _cookie_file_lock(session_file: Path, *, exclusive: bool):
    lock_path = session_file.with_name(f"{session_file.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _atomic_save_cookies(session: requests.Session, session_file: Path) -> None:
    session_file.parent.mkdir(parents=True, exist_ok=True)
    with _cookie_file_lock(session_file, exclusive=True):
        tmp = session_file.with_name(f".{session_file.name}.{secrets.token_hex(6)}.tmp")
        try:
            jar = MozillaCookieJar(str(tmp))
            for cookie in session.cookies:
                jar.set_cookie(cookie)
            jar.save(ignore_discard=True, ignore_expires=True)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            tmp.replace(session_file)
        finally:
            tmp.unlink(missing_ok=True)


def _locked_load_cookies(session: requests.Session, session_file: Path) -> None:
    if not session_file.exists():
        return
    with _cookie_file_lock(session_file, exclusive=False):
        if not session_file.exists():
            return
        jar = MozillaCookieJar(str(session_file))
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
        except (LoadError, OSError) as exc:
            log.warning("读取会话凭证文件跳过损坏内容 %s: %s", session_file, exc)
            return
        for cookie in jar:
            session.cookies.set_cookie(cookie)


LOGIN_COOKIE_NAMES = frozenset({"JSESSIONID", "uamtk", "tk", "_passport_session"})


def login_cookie_values(session) -> dict:
    return {(c.domain, c.path, c.name): c.value for c in session.cookies if c.name in LOGIN_COOKIE_NAMES}


class SessionClient(RailwayClient):
    """保留上游购票功能，但不把请求异常吞掉并当作未登录；cookies 读写带跨进程原子锁。"""

    login_verified = False
    recovered_login = False

    def __init__(self, cfg, *, session=None):
        if session is None:
            super().__init__(cfg)
        else:
            self.cfg = cfg
            self.session = session

    def load_cookies(self) -> None:
        session_file = getattr(self.cfg, "session_file", None)
        if session_file:
            _locked_load_cookies(self.session, Path(session_file))

    def save_cookies(self) -> None:
        session_file = getattr(self.cfg, "session_file", None)
        if session_file:
            _atomic_save_cookies(self.session, Path(session_file))

    def query_tickets(self, from_code: str, to_code: str) -> list[dict]:
        """失败立即返回异常，避免上游把失败当空结果并覆盖已保存的登录。"""
        before = login_cookie_values(self.session)
        path = "/otn/leftTicket/queryG"
        params = {
            "leftTicketDTO.train_date": self.cfg.train_date,
            "leftTicketDTO.from_station": from_code,
            "leftTicketDTO.to_station": to_code,
            "purpose_codes": self.cfg.purpose_codes,
        }
        try:
            for attempt in range(2):
                response = self.session.get(
                    f"{_BASE_URL}{path}", params=params,
                    timeout=self.cfg.request_timeout_seconds,
                )
                payload = response_json(response, "余票查询")
                if payload.get("status") is not True:
                    destination = payload.get("c_url")
                    # 只有官网明确指定新接口才换一次，不在报错时连试四个地址。
                    if (attempt == 0 and isinstance(destination, str)
                            and re.fullmatch(r"leftTicket/query[A-Za-z0-9]*", destination)
                            and "/otn/" + destination != path):
                        path = "/otn/" + destination
                        continue
                    raise RailwayResponseError("余票查询未成功，已保留原登录信息")
                data = payload.get("data")
                if (not isinstance(data, dict) or not isinstance(data.get("result"), list)
                        or not all(isinstance(row, str) for row in data["result"])
                        or not isinstance(data.get("map", {}), dict)):
                    raise RailwayResponseError("余票查询返回格式异常，已保留原登录信息")
                tickets = self._parse_tickets(data["result"], data.get("map", {}))
                # 余票返回正常也不代表新的登录信息有效；只有变化时才额外核对。
                if self.login_verified and login_cookie_values(self.session) != before:
                    self.login_verified = False
                    if not self.check_session():
                        raise RailwayResponseError("查票后登录信息发生变化，尚未确认有效，已保留原登录信息")
                log.info("余票查询完成：车次=%d", len(tickets))
                return tickets
        except Exception:
            self.login_verified = False
            raise

    def check_session(self) -> bool:
        response = self.session.post(
            f"{_BASE_URL}/otn/login/checkUser", data={"_json_att": ""},
            timeout=self.cfg.request_timeout_seconds,
        )
        payload = response_json(response, "登录检查")
        data = payload.get("data")
        flag = data.get("flag") if isinstance(data, dict) else None
        if payload.get("status") is not True or not isinstance(flag, bool):
            raise RailwayResponseError("登录检查未返回明确的登录状态")
        self.login_verified = flag
        return flag

    def check_account_status(self) -> bool:
        """只读当前账号是否登录，不读取个人资料或联系人。"""
        self.login_verified = False
        flag = _request_account_data(self, _LOGIN_CONF).get("is_login")
        if flag not in ("Y", "N"):
            raise RailwayResponseError("当前账号查询未返回明确的登录状态")
        self.login_verified = flag == "Y"
        return self.login_verified

    def _complete_login(self) -> tuple[bool, str]:
        # 使用已有的统一登录凭证换取购票会话，不创建二维码、不提交订单。
        payload = response_json(self.session.post(
            f"{_BASE_URL}/passport/web/auth/uamtk", data={"appid": "otn"},
            timeout=self.cfg.request_timeout_seconds,
        ), "登录凭证验证")
        if not _login_accepted(payload, "登录凭证验证"):
            log.warning("登录凭证验证（uamtk）被拒绝：%s", _safe_auth_reject_detail(payload))
            return False, "12306 不接受现有登录凭证，请重新扫码"
        token = payload.get("newapptk")
        if not isinstance(token, str) or not token:
            raise RailwayResponseError("登录凭证验证未返回新的购票凭证")
        payload = response_json(self.session.post(
            f"{_BASE_URL}/otn/uamauthclient", data={"tk": token},
            timeout=self.cfg.request_timeout_seconds,
        ), "购票登录恢复")
        if not _login_accepted(payload, "购票登录恢复"):
            log.warning("购票登录恢复（uamauthclient）被拒绝：%s", _safe_auth_reject_detail(payload))
            return False, "12306 未能恢复购票登录，请重新扫码"
        return True, "登录凭证验证通过"


def _new_state() -> dict:
    return {
        "in_progress": False,
        "uuid": None,
        "qr_path": None,
        "started_at": None,
        "result": None,
        "user_name": None,
        "account_name": None,
        "passengers_cache": None,
        "last_business_ok_at": None,
        "last_session_verified_at": None,
        "business_failed": False,
        "business_failed_reason": None,
        # 失效起点（首次 False→True 翻转时打），供每日重提醒算「失效时长」。内存态，重启丢。
        "business_failed_at": None,
        "failed_cookie_sig": None,
        "pending_logout_notice": None,
        "notified_logout": False,
        "last_logout_notified_at": None,
        "last_recovery_attempt_at": None,
        "order_login_refused_at": None,
        "last_passport_refresh_at": None,
        "night_passport_backoff_until": None,
    }


_login_states: dict[str, dict] = {}
_states_lock = threading.RLock()
_MAX_ANONYMOUS_SCANS = 5
_MAX_SCAN_STARTS_PER_MINUTE = 20
_MAX_SCAN_STARTS_PER_CLIENT = 5
_anonymous_scan_workers: dict[str, threading.Event] = {}
_user_scan_workers: dict[str, threading.Event] = {}
_anonymous_scan_starts: deque[tuple[float, str]] = deque()
# cookies 落盘必须串行：MozillaCookieJar.save 不是原子写。全局一把锁即可（写频次低）。
_cookie_save_lock = threading.Lock()
# 同一 user 的所有 12306 真实接口调用必须串行：每个 RailwayClient 是独立的 requests.Session，
# 并发跑会出现 client A rotate 走 JSESSIONID 后 client B 还在用旧的 → 12306 返回登出。
# RLock 因为 candidate flow 内部嵌套调用过 authed_session 不能死锁。
_per_user_call_locks: dict[str, threading.RLock] = {}
_call_locks_meta_lock = threading.Lock()


def _state_for(user_id: str) -> dict:
    """读 state 引用（注意：调用方修改前应持 _states_lock）。"""
    with _states_lock:
        s = _login_states.get(user_id)
        if s is None:
            s = _new_state()
            _login_states[user_id] = s
        return s


def _state_set(user_id: str, **kwargs) -> None:
    with _states_lock:
        s = _login_states.get(user_id)
        if s is None:
            s = _new_state()
            _login_states[user_id] = s
        s.update(kwargs)


def session_cookies_path(user_id: str) -> Path:
    return cfg.user_session_cookies_file(user_id)


def logout_notice_path(user_id: str) -> Path:
    configured = cfg.user_logout_notice_file(user_id)
    default_path = cfg.user_runtime_dir(user_id) / "logout_notice_state.json"
    actual_cookies = session_cookies_path(user_id)
    if configured == default_path and actual_cookies != cfg.user_session_cookies_file(user_id):
        return actual_cookies.parent / "logout_notice_state.json"
    return configured


def _cookie_file_sha256(user_id: str) -> Optional[str]:
    if not user_id or user_id.startswith("pending_"):
        return None
    p = session_cookies_path(user_id)
    if not p.exists():
        return None
    try:
        with _cookie_file_lock(p, exclusive=False):
            if not p.exists():
                return None
            data = p.read_bytes()
    except OSError:
        return None
    return hashlib.sha256(data).hexdigest()


def _load_logout_notice_state(user_id: str) -> Optional[dict]:
    current_sig = _cookie_file_sha256(user_id)
    if not current_sig:
        return None
    path = logout_notice_path(user_id)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    sig = raw.get("cookie_sig")
    if not isinstance(sig, str) or not re.fullmatch(r"[0-9a-f]{64}", sig) or sig != current_sig:
        return None
    failed_since = raw.get("failed_since")
    last_notified_at = raw.get("last_notified_at")
    return {
        "cookie_sig": sig,
        "failed_since": failed_since if isinstance(failed_since, str) and failed_since else None,
        "last_notified_at": last_notified_at if isinstance(last_notified_at, str) and last_notified_at else None,
        "notified": bool(raw.get("notified")),
    }


def _save_logout_notice_state(
    user_id: str,
    *,
    failed_since: Optional[str],
    last_notified_at: Optional[str],
    notified: bool,
) -> None:
    sig = _cookie_file_sha256(user_id)
    if not sig:
        return
    path = logout_notice_path(user_id)
    payload = {
        "cookie_sig": sig,
        "failed_since": failed_since,
        "last_notified_at": last_notified_at,
        "notified": bool(notified),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
    except OSError:
        log.warning("保存掉线提醒去重状态失败 user=%s", user_id, exc_info=True)


def clear_logout_notice_state(user_id: str) -> None:
    if not user_id or user_id.startswith("pending_"):
        return
    try:
        logout_notice_path(user_id).unlink(missing_ok=True)
    except OSError:
        pass


def save_session_cookies(client, user_id: str) -> None:
    """带锁的 client.save_cookies()。user_id 仅用于审计/日志；实际路径在 client.cfg 里。"""
    with _cookie_save_lock:
        try:
            client.save_cookies()
        except Exception:
            log.exception("登录凭证保存失败 user=%s，不能确认本次保活已保存", user_id)
            raise


def mark_business_ok(user_id: str) -> None:
    now_iso = datetime.now().isoformat(timespec="seconds")
    _state_set(
        user_id,
        last_business_ok_at=now_iso,
        last_session_verified_at=now_iso,
        business_failed=False,
        business_failed_reason=None,
        business_failed_at=None,
        failed_cookie_sig=None,
        pending_logout_notice=None,
        notified_logout=False,
        last_logout_notified_at=None,
        logout_notice_token=None,
        last_recovery_attempt_at=None,
        order_login_refused_at=None,
    )
    clear_logout_notice_state(user_id)


def _mark_session_verified(user_id: str) -> None:
    """仅在真正向 12306 核实在线且不处于订单拒登冷却期时，记录独立登录核实时间。"""
    with _states_lock:
        if _order_login_recently_refused(user_id):
            return
        s = _state_for(user_id)
        s["last_session_verified_at"] = datetime.now().isoformat(timespec="seconds")


def _latest_online_activity(state: dict) -> tuple[Optional[datetime], Optional[str], bool]:
    """返回 (最新有效时间, 对应 ISO 字符串, 是否存在任一在线记录)。"""
    best_ts: Optional[datetime] = None
    best_raw: Optional[str] = None
    has_any = False
    for key in ("last_business_ok_at", "last_session_verified_at"):
        raw = state.get(key)
        if not raw:
            continue
        has_any = True
        try:
            ts = datetime.fromisoformat(raw)
        except Exception:
            continue
        if best_ts is None or ts > best_ts:
            best_ts = ts
            best_raw = raw
    return best_ts, best_raw, has_any


def _in_fresh_ok_grace(user_id: str) -> bool:
    """最近 FRESH_OK_GRACE_SECONDS 秒内有 mark_business_ok 成功记录。"""
    s = _state_for(user_id)
    last_ok = s.get("last_business_ok_at")
    if not last_ok:
        return False
    try:
        ts = datetime.fromisoformat(last_ok)
    except Exception:
        return False
    return (datetime.now() - ts).total_seconds() < FRESH_OK_GRACE_SECONDS


def mark_business_failed(user_id: str, reason: str, *, notice: tuple[str, str] | None = None,
                         confirmed: bool = False) -> bool:
    """业务调用判失活后调用：UI 立刻显示掉线 + 首次进入掉线时推送一次告警（per-user）。

    宽限窗口：刚 mark_business_ok 后 FRESH_OK_GRACE_SECONDS 秒内的单次失败不翻 state
    （视为 12306 LB session 复制延迟造成的假阴性，下一次业务调用大概率会成功）。

    首条告警被免打扰拦下或发送失败时保留待发状态。后续检查和每日巡检都可以补发。
    重启后若磁盘 session.cookies 摘要与 logout_notice_state.json 一致且已通知，不再重复推送。
    """
    if not confirmed and _in_fresh_ok_grace(user_id):
        log.warning(
            "business call failed user=%s → 登录已失效: %s（在 %ds fresh-ok 窗口内，视为 LB 抖动，不翻 state）",
            user_id, reason, FRESH_OK_GRACE_SECONDS,
        )
        return False
    now = datetime.now()
    now_iso = now.isoformat(timespec="seconds")
    current_sig = _cookie_file_sha256(user_id)
    persisted = _load_logout_notice_state(user_id)
    with _states_lock:
        s = _state_for(user_id)
        was_failed = s.get("business_failed")
        s["business_failed"] = True
        s["business_failed_reason"] = reason
        s["last_session_verified_at"] = None
        s["failed_cookie_sig"] = current_sig
        if not was_failed:
            if persisted:
                s["business_failed_at"] = persisted.get("failed_since") or s.get("business_failed_at") or now_iso
                if persisted.get("notified"):
                    s["notified_logout"] = True
                    if persisted.get("last_notified_at"):
                        s["last_logout_notified_at"] = persisted["last_notified_at"]
            elif not s.get("business_failed_at"):
                s["business_failed_at"] = now_iso
        elif not s.get("business_failed_at"):
            s["business_failed_at"] = now_iso
        last_ok = s.get("last_business_ok_at")
        failed_at = s.get("business_failed_at")
        last_notified_at = s.get("last_logout_notified_at")
        already_notified = bool(s.get("notified_logout"))
    if not already_notified:
        _save_logout_notice_state(
            user_id,
            failed_since=failed_at,
            last_notified_at=last_notified_at,
            notified=False,
        )
    log.warning("business call failed user=%s → 登录已失效: %s", user_id, reason)
    if notice is None:
        from . import notifier
        body = f"12306 登录态已失效（{reason}）。在重新扫码登录前，定时抢票都会被跳过。"
        if last_ok:
            body += f"\n最后一次在线：{last_ok}"
        body += "\n请尽快到 Web UI 重新扫码登录。" + notifier.web_ui_link_suffix()
        notice = ("🚨 12306 登录已失效，请重新扫码", body)
    if not already_notified:
        _state_set(user_id, pending_logout_notice=notice)
    return send_logout_notice(user_id, *notice)


def send_logout_notice(user_id: str, title: str, body: str, *,
                       repeat: bool = False, now: datetime | None = None) -> bool:
    """同一掉线期间只让一个检查发送；收到推送服务的确认后记录时间并落盘摘要。"""
    from . import notifier

    with _states_lock:
        s = _state_for(user_id)
        if (not s.get("business_failed") or s.get("logout_notice_token")
                or (s.get("notified_logout") and not repeat)):
            return False
        token = s["logout_notice_token"] = object()
    accepted = skipped = False
    try:
        accepted = notifier.was_accepted(notifier.push(user_id, "login", title, body))
        skipped = not accepted and notifier.skip_reason(user_id, "login") is not None
    except Exception:
        log.warning("失活通知推送失败 user=%s", user_id, exc_info=True)
    finally:
        persist_args = None
        with _states_lock:
            if s.get("logout_notice_token") is token:
                s["logout_notice_token"] = None
                if accepted or skipped:
                    s["notified_logout"] = True
                    s["pending_logout_notice"] = None
                if accepted:
                    s["last_logout_notified_at"] = (now or datetime.now()).isoformat(timespec="seconds")
                if accepted or skipped:
                    persist_args = (
                        s.get("business_failed_at"),
                        s.get("last_logout_notified_at"),
                        True,
                    )
        if persist_args is not None:
            _save_logout_notice_state(
                user_id,
                failed_since=persist_args[0],
                last_notified_at=persist_args[1],
                notified=persist_args[2],
            )
    return accepted


def mark_business_failed_silent(user_id: str, reason: str) -> None:
    """像 mark_business_failed 但不推通知（caller 已自己推过特定文案）。
    顺便把 notified_logout 置 True，抑制后续 mark_business_failed 在同一掉线窗口内重复推。

    同样走 fresh-ok 宽限窗口：极少数情况会和 fresh-ok 同 user 撞上（启动自检 vs 用户主动调用），
    宽限期内 silent 也跳过，保持语义一致。
    """
    import logging
    log = logging.getLogger("train.login")
    if _in_fresh_ok_grace(user_id):
        log.warning(
            "business call failed (silent) user=%s → 登录已失效: %s（在 %ds fresh-ok 窗口内，视为 LB 抖动，不翻 state）",
            user_id, reason, FRESH_OK_GRACE_SECONDS,
        )
        return
    now = datetime.now()
    now_iso = now.isoformat(timespec="seconds")
    current_sig = _cookie_file_sha256(user_id)
    persisted = _load_logout_notice_state(user_id)
    with _states_lock:
        s = _state_for(user_id)
        was_failed = s.get("business_failed")
        s["business_failed"] = True
        s["business_failed_reason"] = reason
        s["last_session_verified_at"] = None
        s["failed_cookie_sig"] = current_sig
        s["pending_logout_notice"] = None
        if not was_failed or not s.get("business_failed_at"):
            s["business_failed_at"] = (persisted or {}).get("failed_since") or now_iso
        s["notified_logout"] = True
        s["last_logout_notified_at"] = now_iso
        failed_at = s.get("business_failed_at")
    _save_logout_notice_state(
        user_id,
        failed_since=failed_at,
        last_notified_at=now_iso,
        notified=True,
    )
    log.warning("business call failed (silent) user=%s → 登录已失效: %s", user_id, reason)


def business_failed_state(user_id: str) -> Optional[dict]:
    """供后台任务读取某 user 的掉线快照；未掉线返回 None。

    failed_since / last_notified_at 为 ISO 字符串或 None（_login_states 是内存态，容器重启
    会丢，可接受重启后由启动自检重新打点、当天最多再推一次）。
    """
    with _states_lock:
        s = _state_for(user_id)
        if not s.get("business_failed"):
            return None
        return {
            "reason": s.get("business_failed_reason"),
            "failed_since": s.get("business_failed_at"),
            "last_notified_at": s.get("last_logout_notified_at"),
            "notified": s.get("notified_logout", False),
        }


def is_confirmed_logged_out(user_id: str) -> bool:
    """已确认登录失效且磁盘 session.cookies 未发生变化时返回 True，供后台暂停死凭证轮询。"""
    with _states_lock:
        s = _login_states.get(user_id)
        if not s or not s.get("business_failed"):
            return False
        failed_sig = s.get("failed_cookie_sig")
    current_sig = _cookie_file_sha256(user_id)
    if not current_sig:
        return False
    if failed_sig:
        return failed_sig == current_sig
    persisted = _load_logout_notice_state(user_id)
    return bool(persisted and persisted.get("cookie_sig") == current_sig)


def flush_pending_logout_notice(user_id: str, *, now: datetime | None = None) -> bool:
    """不联网访问 12306，仅补发夜间免打扰或推送失败留下的首次掉线提醒。"""
    with _states_lock:
        s = _login_states.get(user_id)
        if not s or not s.get("business_failed") or s.get("notified_logout"):
            return False
        notice = s.get("pending_logout_notice")
        reason = s.get("business_failed_reason") or "登录态已失效"
        last_ok = s.get("last_business_ok_at")
    if not notice:
        from . import notifier
        body = f"12306 登录态已失效（{reason}）。在重新扫码登录前，定时抢票都会被跳过。"
        if last_ok:
            body += f"\n最后一次在线：{last_ok}"
        body += "\n请尽快到 Web UI 重新扫码登录。" + notifier.web_ui_link_suffix()
        notice = ("🚨 12306 登录已失效，请重新扫码", body)
    return send_logout_notice(user_id, *notice, repeat=False, now=now)


def _ensure_seed_config(user_id: str) -> Path:
    """每次都重写：FairTicket 的 AppConfig.validate() 会拒绝早于今天的 TRAIN_DATE。"""
    return fairticket_config.render(
        user_id=user_id,
        name="seed",
        from_station="北京南",
        to_station="天津",
        train_date=datetime.now().date().isoformat(),
        passengers=["TBD"],
        trains=["C2595"],
        only_preferred=True,
    )


def _client(user_id: str) -> RailwayClient:
    return SessionClient(_load_cfg(_ensure_seed_config(user_id)))


def load_station_codes(user_id: str) -> dict[str, str]:
    """首次查票时获取公共车站编码；已有缓存按上游规则复用或更新。"""
    from ticket_app.stations import StationStore
    with authed_session(user_id) as client:
        stations = StationStore(client.session, client.cfg)
        try:
            stations.load()
        except Exception as exc:
            raise RuntimeError("12306 车站编码暂时无法获取，请稍后重试") from exc
        return dict(stations.stations)


def _12306_call_lock(user_id: str) -> threading.RLock:
    with _call_locks_meta_lock:
        lock = _per_user_call_locks.get(user_id)
        if lock is None:
            lock = threading.RLock()
            _per_user_call_locks[user_id] = lock
        return lock


@contextmanager
def authed_session(user_id: str) -> Iterator[RailwayClient]:
    """Per-user 持锁的 RailwayClient。成功且验证在线后才保存 cookies。

    所有跑 12306 真实接口的代码都应该用这个 context manager，不要再裸调 `_client()`。
    锁保证 load→call→save 整段对同一 user 是原子的，消除多个 RailwayClient 实例
    互相 rotate 走 JSESSIONID 的竞争。
    """
    with _12306_call_lock(user_id):
        client = _client(user_id)
        try:
            yield client
            # 异常会直接跳到 finally，保留此前验证有效的凭证。
            if client.login_verified:
                save_session_cookies(client, user_id)
        finally:
            client.session.close()


def check_session_with_recovery(client, user_id: str, *, lenient: bool = False,
                                account_status: bool = False) -> bool:
    """先检查、重读凭证复查，再用尚有效的统一登录凭证尝试恢复一次。

    网络或响应异常直接向上传递，不标记掉线，也不触发 30 分钟等待。
    仅在 12306 明确不接受已有凭证时，30 分钟内不重复恢复。

    lenient=True：仍然失败但在 fresh-ok 宽限期内 → 返回 True（避开 12306 LB session 复制
    延迟造成的假阴性）。业务调用类 caller（_preflight_orders / get_passengers）用 lenient，
    严格自检类 caller（check_session_live / 启动自检）保持默认 strict。
    """
    check = client.check_account_status if account_status else client.check_session
    client.recovered_login = False
    if check():
        save_session_cookies(client, user_id)
        with _states_lock:
            _state_set(user_id, last_recovery_attempt_at=None)
            _mark_session_verified(user_id)
        return True
    p = session_cookies_path(user_id)
    if not p.exists():
        return False
    try:
        client.session.cookies.clear()
        client.load_cookies()
    except Exception:
        return False
    saved_cookies = client.session.cookies.copy()
    if check():
        save_session_cookies(client, user_id)
        with _states_lock:
            _state_set(user_id, last_recovery_attempt_at=None)
            _mark_session_verified(user_id)
        return True
    if lenient and _in_fresh_ok_grace(user_id):
        import logging
        logging.getLogger("train.login").warning(
            "check_session 两次都失败 user=%s 但在 fresh-ok 窗口内，lenient 视为通过（LB 抖动概率高）",
            user_id,
        )
        return True
    # 未登录回复也可能下发匿名凭证。恢复仍使用复查前从文件读出的那一份。
    client.session.cookies = saved_cookies
    return _exchange_saved_login(client, user_id, check)


def recover_order_login(client, user_id: str) -> None:
    """订单明确要求登录。丢弃跳转时收到的凭证，只用本机已核实的登录恢复一次。"""
    client.login_verified = False
    worker = client if isinstance(client, SessionClient) else SessionClient(client.cfg, session=client.session)
    worker.login_verified = False
    worker.session.cookies.clear()
    worker.load_cookies()
    if not _exchange_saved_login(worker, user_id, worker.check_session, order_redirect=True):
        reason = "订单页要求登录，已保存的登录信息无法恢复，请重新扫码"
        mark_business_failed(user_id, reason, confirmed=True)
        raise LoginRequiredError(reason)
    client.login_verified = worker.login_verified
    client.recovered_login = True


def _order_login_recently_refused(user_id: str) -> bool:
    refused_at = _state_for(user_id).get("order_login_refused_at")
    return refused_at is not None and time.monotonic() - refused_at < RECOVERY_INTERVAL_SECONDS


def _exchange_saved_login(client, user_id: str, check, *, order_redirect: bool = False) -> bool:
    if not any(c.name == "uamtk" and c.value and not c.is_expired() for c in client.session.cookies):
        log.warning("登录恢复 user=%s：没有可用的统一登录凭证，需要重新扫码", user_id)
        return False
    now = time.monotonic()
    with _states_lock:
        state = _state_for(user_id)
        last = state.get("last_recovery_attempt_at")
        # 普通登录检查仍可能返回在线。它不能解除订单页对同一凭证的明确拒绝。
        if _order_login_recently_refused(user_id):
            return False
        backoff_dt = _parse_iso_dt(state.get("night_passport_backoff_until"))
        if backoff_dt is not None and datetime.now() < backoff_dt:
            log.info("登录恢复 user=%s：处于夜间退避期（至 %s），暂不重复换票",
                     user_id, backoff_dt.isoformat(timespec="seconds"))
            return False
        if last is not None and now - last < RECOVERY_INTERVAL_SECONDS:
            return False
        state["last_recovery_attempt_at"] = now
    log.info("登录恢复 user=%s：尝试用已有凭证恢复购票登录", user_id)
    try:
        restored, message = client._complete_login()
        if restored:
            if not check():
                raise RailwayResponseError("12306 已接受登录凭证，但尚未确认购票登录，稍后复查")
            # 先保存已验证的新凭证；后续订单接口失败也不能丢掉恢复结果。
            save_session_cookies(client, user_id)
            client.recovered_login = True
            now_iso = datetime.now().isoformat(timespec="seconds")
            _state_set(
                user_id,
                last_recovery_attempt_at=None,
                order_login_refused_at=None,
                last_session_verified_at=now_iso,
                last_passport_refresh_at=now_iso,
                night_passport_backoff_until=None,
            )
            log.info("登录恢复 user=%s：成功，已重新检查确认在线", user_id)
            return True
    except (requests.exceptions.RequestException, OSError, RailwayResponseError):
        with _states_lock:
            state = _state_for(user_id)
            if state.get("last_recovery_attempt_at") == now:
                state["last_recovery_attempt_at"] = last
        raise
    if order_redirect:
        _state_set(user_id, order_login_refused_at=now)
    log.warning("登录恢复 user=%s：未成功（%s），需要重新扫码；30 分钟内不重复尝试", user_id, message)
    return False


def refresh_passport_session(user_id: str, *, now: Optional[datetime] = None) -> tuple[str, Optional[str]]:
    """凌晨空闲保活的低频统一登录续活（默认满 30 分钟触发一次）。

    安全护栏：
    - 仅当磁盘存在有效 uamtk、未处于当晚退避期内、且距上次刷新满 30 分钟（或为空）时才执行；
    - 必须完成 _complete_login() 且经 client.check_session() 复核在线后才写回磁盘并更新时间戳；
    - 遇到任何拒绝、维护提示、超时、网络错误或复核失败，绝不覆写磁盘旧凭证，不翻 business_failed，
      并立刻将 night_passport_backoff_until 置为当天 05:15:00 整夜停手。
    """
    current_now = now or datetime.now()
    if not session_cookies_path(user_id).exists():
        return "no_cookies", None
    with _states_lock:
        state = _state_for(user_id)
        if _order_login_recently_refused(user_id):
            return "backoff", "order_login_refused"
        backoff_raw = state.get("night_passport_backoff_until")
        backoff_dt = _parse_iso_dt(backoff_raw)
        if backoff_dt is not None and current_now < backoff_dt:
            return "backoff", backoff_dt.isoformat(timespec="seconds")
        last_raw = state.get("last_passport_refresh_at")
        last_dt = _parse_iso_dt(last_raw)
        if last_dt is not None and (current_now - last_dt).total_seconds() < NIGHT_PASSPORT_REFRESH_INTERVAL_SECONDS:
            return "recent", last_dt.isoformat(timespec="seconds")

    try:
        with authed_session(user_id) as client:
            client.login_verified = False
            if not any(c.name == "uamtk" and c.value and not c.is_expired() for c in client.session.cookies):
                return "no_uamtk", None
            restored, message = client._complete_login()
            if not restored:
                client.login_verified = False
                backoff_iso = _night_backoff_until(current_now).isoformat(timespec="seconds")
                _state_set(user_id, night_passport_backoff_until=backoff_iso)
                log.warning("夜间统一登录续活 user=%s：12306 未接受凭证（%s），保留原凭证并退避至 %s",
                            user_id, message, backoff_iso)
                return "rejected", message
            if not client.check_session():
                client.login_verified = False
                backoff_iso = _night_backoff_until(current_now).isoformat(timespec="seconds")
                _state_set(user_id, night_passport_backoff_until=backoff_iso)
                log.warning("夜间统一登录续活 user=%s：换票后复核未确认在线，保留原凭证并退避至 %s",
                            user_id, backoff_iso)
                return "unverified", "换票后复核未确认在线"
            # client.login_verified 为 True，退出 authed_session 时原子保存凭证。
    except (requests.exceptions.RequestException, OSError, RailwayResponseError) as exc:
        reason = str(exc) if isinstance(exc, RailwayResponseError) else type(exc).__name__
        backoff_iso = _night_backoff_until(current_now).isoformat(timespec="seconds")
        _state_set(user_id, night_passport_backoff_until=backoff_iso)
        log.warning("夜间统一登录续活 user=%s：遇异常或维护提示（%s），保留原凭证并退避至 %s",
                    user_id, reason, backoff_iso)
        return "error", reason

    now_iso = current_now.isoformat(timespec="seconds")
    with _states_lock:
        mark_business_ok(user_id)
        _state_set(
            user_id,
            last_passport_refresh_at=now_iso,
            night_passport_backoff_until=None,
        )
    log.info("夜间统一登录续活 user=%s：成功，已复核在线并保存凭证", user_id)
    return "refreshed", None


def _active_polling_elapsed_seconds(since: datetime, now: datetime) -> float:
    """扣除 01:00～05:15 夜间暂停常规查单窗口后的有效经过秒数，避免夜间停查期间页面误判掉线。"""
    if now <= since:
        return 0.0
    total = (now - since).total_seconds()
    if (now - since) > timedelta(days=2):
        return total
    paused = 0.0
    day = since.date()
    end_day = now.date()
    while day <= end_day:
        win_start = datetime(day.year, day.month, day.day, 1, 0, 0, tzinfo=since.tzinfo)
        win_end = datetime(day.year, day.month, day.day, 5, 15, 0, tzinfo=since.tzinfo)
        overlap_start = max(since, win_start)
        overlap_end = min(now, win_end)
        if overlap_end > overlap_start:
            paused += (overlap_end - overlap_start).total_seconds()
        day += timedelta(days=1)
    return max(0.0, total - paused)


def is_logged_in(user_id: str) -> bool:
    """软检查：cookie 文件存在 + 未被判失效 + 最近 LOGIN_FRESH_SECONDS 内有过成功业务调用或真实登录核实。"""
    if not session_cookies_path(user_id).exists():
        return False
    with _states_lock:
        s = dict(_state_for(user_id))
    if s.get("business_failed"):
        return False
    ts, _, has_any = _latest_online_activity(s)
    if not has_any:
        return True
    if ts is None:
        return False
    return _active_polling_elapsed_seconds(ts, datetime.now()) < LOGIN_FRESH_SECONDS


def check_session_live(user_id: str, *, account_status: bool = False) -> tuple[bool, Optional[str]]:
    """向 12306 核对购票登录或当前账号的登录状态。
    返回 (ok, reason)。
    - ok=True：登录有效，已 mark_business_ok
    - ok=False, reason='no_cookies'：cookie 文件不存在
    - ok=False, reason='logged_out'：12306 返回未登录，已 mark_business_failed
    - ok=False, reason='network'：网络/HTTP 异常，未变更登录态
    - ok=False, reason='verification'：响应无法判断，未变更登录态
    """
    if not session_cookies_path(user_id).exists():
        return False, "no_cookies"
    try:
        with authed_session(user_id) as client:
            ok = check_session_with_recovery(client, user_id, account_status=account_status)
    except (requests.exceptions.RequestException, OSError) as exc:
        log.warning("抢票前登录检查 user=%s：网络或 HTTP 异常（%s），未判定掉线", user_id, type(exc).__name__)
        return False, "network"
    except RailwayResponseError as exc:
        log.warning("抢票前登录检查 user=%s：%s，未判定掉线", user_id, exc)
        return False, "verification"
    if ok:
        with _states_lock:
            if _order_login_recently_refused(user_id):
                log.info("登录检查通过，但最近的订单登录被拒绝，等待真实查单确认 user=%s", user_id)
                return False, "verification"
            mark_business_ok(user_id)
        return True, None
    mark_business_failed(user_id, "12306 确认未登录，现有凭证未能恢复，请重新扫码")
    return False, "logged_out"


def login_status(user_id: str) -> dict:
    if user_id.startswith("pending_"):
        # 匿名轮询只读已有扫码状态，未知的临时身份不创建新记录。
        with _states_lock:
            snap = dict(_login_states.get(user_id) or {})
        if snap:
            snap["qr_auth_url"] = _active_qr_auth_url(snap)
        return snap
    logged = is_logged_in(user_id)
    s = _state_for(user_id)
    if not logged and not s["in_progress"]:
        _state_set(user_id, user_name=None, passengers_cache=None)
    elif logged and not s["in_progress"] and not s.get("account_name") and s.get("passengers_cache") is None:
        try:
            get_cached_passengers(user_id)
        except Exception:
            pass
    with _states_lock:
        s = dict(_state_for(user_id))
    if s.get("business_failed"):
        last_ok = s.get("last_business_ok_at")
    else:
        _, last_ok, _ = _latest_online_activity(s)
    return {
        "logged_in": logged,
        "in_progress": s["in_progress"],
        "result": s["result"],
        "started_at": s["started_at"],
        "qr_path": s.get("qr_path"),
        "qr_auth_url": _active_qr_auth_url(s),
        "user_name": s.get("user_name"),
        "account_name": s.get("account_name") if logged and not s["in_progress"] else None,
        "last_keepalive_at": last_ok,
        "last_keepalive_ok": (logged and not s.get("business_failed")),
        "business_failed_reason": s.get("business_failed_reason"),
    }


def _finish_scan_login(client, user_id: str, result: str) -> None:
    total = len(_PROFILE_RETRY_DELAYS)
    for attempt, delay in enumerate(_PROFILE_RETRY_DELAYS, 1):
        _state_set(user_id, result=f"12306 已确认登录，正在核对账号资料（第 {attempt}/{total} 次）")
        if delay:
            time.sleep(delay)
        try:
            info = _read_account_identity(client)
            break
        except AccountProfileRefused as exc:
            log.warning("扫码核对账号资料被拒绝：%s", exc)
            raise
        except RailwayResponseError as exc:
            log.warning("扫码核对账号资料第 %d/%d 次失败：%s", attempt, total, exc)
            if attempt == total:
                raise RailwayResponseError(f"{exc}。已尝试 {total} 次，请稍后刷新二维码再试") from None

    # 正在查旧登录的后台任务先结束，避免它稍后把刚核实的新凭证覆盖掉。
    with _12306_call_lock(user_id):
        _require_bound_account(user_id, info)
        save_session_cookies(client, user_id)
        mark_business_ok(user_id)
        now_iso = datetime.now().isoformat(timespec="seconds")
        _state_set(
            user_id,
            user_name=info.get("self_name") or info["account_name"],
            account_name=info["account_name"],
            passengers_cache=None,
            result=result,
            in_progress=False,
            qr_path=None,
            uuid=None,
            last_passport_refresh_at=now_iso,
            night_passport_backoff_until=None,
        )
        log.info("已核实当前账号并保存购票登录")


def _reserve_anonymous_scan(user_id: str, source: str, cancelled: threading.Event) -> None:
    """调用方持有 _states_lock，直到新扫码状态登记完成。"""
    now = time.monotonic()
    while _anonymous_scan_starts and now - _anonymous_scan_starts[0][0] >= 60:
        _anonymous_scan_starts.popleft()
    if (len(_anonymous_scan_starts) >= _MAX_SCAN_STARTS_PER_MINUTE
            or sum(host == source for _, host in _anonymous_scan_starts) >= _MAX_SCAN_STARTS_PER_CLIENT):
        raise ScanLimitError("启动扫码过于频繁，请稍后再试")
    if user_id in _anonymous_scan_workers or len(_anonymous_scan_workers) >= _MAX_ANONYMOUS_SCANS:
        raise ScanLimitError("正在扫码的人较多，请稍后再试")
    _anonymous_scan_workers[user_id] = cancelled
    _anonymous_scan_starts.append((now, source))


def cancel_anonymous_scan(user_id: str) -> None:
    with _states_lock:
        cancelled = _anonymous_scan_workers.get(user_id)
        if cancelled is not None:
            cancelled.set()
        s = _login_states.get(user_id)
        if s and s.get("in_progress"):
            s.update(in_progress=False, qr_path=None, uuid=None, result="cancelled")


def cancel_user_scan(user_id: str) -> None:
    with _states_lock:
        cancelled = _user_scan_workers.pop(user_id, None)
        if cancelled is not None:
            cancelled.set()
        s = _login_states.get(user_id)
        if s and s.get("in_progress"):
            s.update(in_progress=False, qr_path=None, uuid=None, result="cancelled")


def start_login_async(user_id: str, *, anonymous_client: str | None = None, force: bool = False) -> dict:
    """启动扫码线程。公开扫码由页面轮询二维码是否就绪；force=True 时取消旧二维码重开。"""
    cancelled = threading.Event()
    with _states_lock:
        s = _login_states.get(user_id)
        if s and s["in_progress"]:
            if not force:
                return {
                    "already_running": True,
                    "in_progress": True,
                    "qr_path": s["qr_path"],
                    "qr_auth_url": _active_qr_auth_url(s),
                }
            prev = _user_scan_workers.pop(user_id, None)
            if prev is not None:
                prev.set()
            if anonymous_client is not None:
                prev_anon = _anonymous_scan_workers.pop(user_id, None)
                if prev_anon is not None:
                    prev_anon.set()
        if anonymous_client is not None:
            _reserve_anonymous_scan(user_id, anonymous_client, cancelled)
        else:
            _user_scan_workers[user_id] = cancelled
        s = _state_for(user_id)
        s.update(
            in_progress=True,
            qr_path=None,
            uuid=None,
            started_at=datetime.now().isoformat(),
            result=None,
        )

    def _worker():
        client = None
        try:
            if cancelled.is_set():
                return
            with _12306_call_lock(user_id):
                client = _client(user_id)
                if force:
                    client.session.cookies.clear()
                elif client.check_session():
                    if not cancelled.is_set():
                        _finish_scan_login(client, user_id, "already-logged-in")
                    return
                else:
                    client.session.cookies.clear()
            client._prefetch_login_cookies()  # noqa
            if cancelled.is_set():
                return
            qr_path, uuid = client._create_qr_code()  # noqa
            if cancelled.is_set():
                return
            with _states_lock:
                if not cancelled.is_set():
                    s.update(qr_path=str(qr_path), uuid=uuid)
            deadline = time.monotonic() + client.cfg.login_qr_timeout_seconds
            while not cancelled.is_set() and time.monotonic() < deadline:
                code, msg = client._check_qr_status(uuid)  # noqa
                if cancelled.is_set():
                    return
                if code in {"2"}:
                    with _12306_call_lock(user_id):
                        if cancelled.is_set():
                            return
                        ok, login_msg = client._complete_login()  # noqa
                        if ok:
                            if not cancelled.is_set():
                                _finish_scan_login(client, user_id, "success")
                            return
                    if not cancelled.is_set():
                        _state_set(user_id, in_progress=False, qr_path=None, uuid=None, result=f"error: {login_msg}")
                    return
                if code == "3":
                    if not cancelled.is_set():
                        _state_set(user_id, in_progress=False, qr_path=None, uuid=None, result="expired")
                    return
                cancelled.wait(client.cfg.login_qr_poll_seconds)
            if not cancelled.is_set():
                _state_set(user_id, in_progress=False, qr_path=None, uuid=None, result="timeout")
        except (RailwayResponseError, LoginRequiredError) as exc:
            if not cancelled.is_set():
                _state_set(user_id, in_progress=False, qr_path=None, uuid=None, result=f"error: {exc}")
        except Exception as e:
            if not cancelled.is_set():
                _state_set(user_id, in_progress=False, qr_path=None, uuid=None, result=f"error: {type(e).__name__}: {e}")
        finally:
            try:
                if client is not None:
                    client.session.close()
            finally:
                with _states_lock:
                    if anonymous_client is not None:
                        if _anonymous_scan_workers.get(user_id) is cancelled:
                            _anonymous_scan_workers.pop(user_id, None)
                    elif _user_scan_workers.get(user_id) is cancelled:
                        _user_scan_workers.pop(user_id, None)

    try:
        threading.Thread(target=_worker, daemon=True).start()
    except Exception:
        with _states_lock:
            if anonymous_client is not None:
                _anonymous_scan_workers.pop(user_id, None)
            elif _user_scan_workers.get(user_id) is cancelled:
                _user_scan_workers.pop(user_id, None)
            s.update(in_progress=False, qr_path=None, uuid=None, result="error: 暂时无法启动扫码")
        raise

    if anonymous_client is None:
        for _ in range(50):
            if s.get("qr_path") or not s.get("in_progress"):
                break
            time.sleep(0.1)
    with _states_lock:
        snap = dict(s)
    return {
        "in_progress": snap["in_progress"],
        "qr_path": snap.get("qr_path"),
        "qr_auth_url": _active_qr_auth_url(snap),
    }


def qr_image_bytes(user_id: str) -> Optional[bytes]:
    with _states_lock:
        p = (_login_states.get(user_id) or {}).get("qr_path")
    if p:
        try:
            return Path(p).read_bytes()
        except FileNotFoundError:
            pass
    return None


def _request_account_data(client, path: str) -> dict:
    """只接受这次请求的资料回复。跳转到登录、错误或其他页面时就停下。"""
    operation = "当前登录查询" if path == _LOGIN_CONF else "个人资料查询"
    try:
        response = client.session.post(
            _BASE_URL + path, timeout=client.cfg.request_timeout_seconds, allow_redirects=False,
        )
        if 300 <= response.status_code < 400:
            target = urlsplit(urljoin(_BASE_URL + path, response.headers.get("Location", "")))
            if target.hostname == "www.12306.cn" and target.path == "/mormhweb/logFiles/error.html":
                raise AccountProfileRefused(f"12306 的{operation}转到了官网网络错误页，未提供账号信息，请稍后再试")
            raise AccountProfileRefused(f"12306 的{operation}转到了其他页面，请打开官网查看登录或核验提示")
        if response.ok and response.content.lstrip()[:16].lower().startswith((b"<!doctype html", b"<html", b"<head", b"<body")):
            raise AccountProfileRefused(f"12306 的{operation}返回了网页，未提供账号信息，请打开官网查看提示")
        payload = response_json(response, f"12306 {operation}")
    except requests.Timeout:
        raise RailwayResponseError("等待 12306 返回账号资料超时") from None
    except requests.exceptions.SSLError:
        raise RailwayResponseError("读取账号资料时，与 12306 的安全连接失败") from None
    except requests.HTTPError as exc:
        code = exc.response.status_code
        if code == 429:
            raise AccountProfileRefused("12306 要求稍后再查询账号资料（429），请稍后再扫码") from None
        if 400 <= code < 500 and code != 408:
            raise AccountProfileRefused(f"12306 拒绝了账号资料请求（{code}），请稍后再扫码") from None
        raise RailwayResponseError(f"12306 账号资料服务暂时无法处理请求（{code}）") from None
    except requests.RequestException:
        raise RailwayResponseError("读取账号资料时未能连上 12306") from None

    messages = payload.get("messages")
    lines = messages if isinstance(messages, list) else [messages]
    notice = " ".join(m for m in [*lines, payload.get("message"), payload.get("result_message")] if isinstance(m, str))
    verification = any(word in notice for word in ("验证", "核验", "人脸识别"))
    requires_action = any(word in notice for word in ("请", "需", "须", "失败", "未通过", "未完成"))
    if verification and (requires_action or payload.get("status") is False):
        raise AccountProfileRefused("12306 要求本人验证，请按官网或 12306 App 的提示完成核验")
    if any(word in notice for word in ("拒绝访问", "访问受限", "禁止访问")):
        raise AccountProfileRefused("12306 暂不允许访问账号资料，请按官网提示处理")
    if "维护" in notice:
        raise AccountProfileRefused("12306 提示账号资料服务正在维护，请稍后再扫码")
    # 旧个人资料回复有时仅含 data；进入该分支前已确认当前会话为已登录。
    if payload.get("status", path == _ACCOUNT_DETAILS) is not True:
        raise RailwayResponseError("12306 返回查询失败，未提供账号资料")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RailwayResponseError("12306 回复中缺少账号资料")
    return data


def _read_account_identity(client) -> dict:
    """按官网的当前登录信息核对账号；只在确认已登录但没有用户名时读取个人资料。"""
    current = _request_account_data(client, _LOGIN_CONF)
    if current.get("is_login") != "Y":
        raise RailwayResponseError("12306 尚未确认当前购票登录")
    username = current.get("user_name")
    name = current.get("name")
    if username is None or (isinstance(username, str) and not username.strip()):
        details = _request_account_data(client, _ACCOUNT_DETAILS)
        user = details.get("userDTO")
        profile = user.get("loginUserDTO") if isinstance(user, dict) else None
        if not isinstance(profile, dict):
            raise RailwayResponseError("12306 回复中缺少账号资料")
        username = profile.get("user_name")
        name = profile.get("name") or user.get("name")
    if not isinstance(username, str) or not username.strip():
        raise RailwayResponseError("12306 返回的账号资料缺少登录用户名")
    if "*" in username or "＊" in username:
        raise AccountProfileRefused("12306 只返回了部分用户名，暂不能核对账号")
    return {"account_name": username.strip(), "self_name": name if isinstance(name, str) else None}


def _read_passengers(client) -> list[dict]:
    rows = []
    for url, key, payload in [
        (
            "https://kyfw.12306.cn/otn/passengers/query",
            "datas",
            {"pageIndex": 1, "pageSize": 50},
        ),
        (
            "https://kyfw.12306.cn/otn/confirmPassenger/getPassengerDTOs",
            "normal_passengers",
            {"_json_att": ""},
        ),
    ]:
        try:
            r = client.session.post(url, data=payload, timeout=client.cfg.request_timeout_seconds)
            data = (r.json() or {}).get("data") or {}
            candidates = data.get(key)
            if isinstance(candidates, list) and candidates:
                rows = candidates
                break
        except Exception:
            continue
    return [
        {
            "name": p.get("passenger_name", "?"),
            "type": p.get("passenger_type_name", p.get("passenger_type", "?")),
            "id_tail": str(p.get("passenger_id_no") or "")[-4:],
        }
        for p in rows if isinstance(p, dict)
    ]


def _require_bound_account(user_id: str, info: dict) -> None:
    if not info.get("account_name"):
        raise RailwayResponseError("12306 返回的账号资料缺少登录用户名")
    if user_id.startswith("pending_"):
        return
    entry = whitelist_store.get_by_user_id(user_id)
    if (not entry or entry.get("disabled") or entry.get("identity_kind") != "username"
            or entry.get("user_name_12306") != info["account_name"]):
        raise LoginRequiredError("扫码账号与已绑定的 12306 账号不一致，请重新核对")


def get_passengers(user_id: str, use_cache: bool = False) -> dict:
    """返回 {self_name, passengers: [...]}.

    use_cache=True 时若内存里已有缓存，直接返回，跳过 check_session()。
    """
    s = _state_for(user_id)
    if use_cache:
        cached = s.get("passengers_cache")
        if cached is not None:
            return {
                "self_name": s.get("user_name"),
                "account_name": s.get("account_name"),
                "passengers": cached,
            }
    with authed_session(user_id) as client:
        if not check_session_with_recovery(client, user_id, lenient=True):
            mark_business_failed(user_id, "check_session=False")
            raise RuntimeError("登录已失效，请先扫码")
        out = _read_account_identity(client)
        _require_bound_account(user_id, out)
        out["passengers"] = _read_passengers(client)
    update = {"passengers_cache": out["passengers"], "account_name": out.get("account_name")}
    if out["self_name"]:
        update["user_name"] = out["self_name"]
    _state_set(user_id, **update)
    mark_business_ok(user_id)
    return out


def logout(user_id: str) -> None:
    """串行化退出登录：取消进行中的扫码、原子删凭证并清空登录状态，防止并发任务复活会话。"""
    cancel_user_scan(user_id)
    if user_id.startswith("pending_"):
        cancel_anonymous_scan(user_id)
    with _12306_call_lock(user_id):
        cancel_user_scan(user_id)
        if user_id.startswith("pending_"):
            cancel_anonymous_scan(user_id)
        p = session_cookies_path(user_id)
        with _cookie_save_lock:
            p.unlink(missing_ok=True)
        clear_logout_notice_state(user_id)
        with _states_lock:
            _login_states.pop(user_id, None)


def forget_state(user_id: str) -> None:
    """清掉某 user 在内存里的全部 login state（用于临时 user_id 扫码完成后的 GC）。"""
    with _states_lock:
        _login_states.pop(user_id, None)
    with _call_locks_meta_lock:
        _per_user_call_locks.pop(user_id, None)


def inherit_state(from_uid: str, to_uid: str) -> None:
    """把 from 的内存 state（user_name / passengers_cache）继承到 to，并 mark_business_ok。

    用于匿名扫码成功后，把临时 user_id (pending_xxx) 的扫码结果迁到正式 user_id。
    关键作用：
      - 若 to_uid 之前因启动自检失败而 business_failed=True，必须在这里清掉，
        否则主页 /api/login/status 仍然显示"12306 未登录"
      - 同时把刚 get_passengers 拿到的 user_name 和 passengers 缓存搬过去，
        主页打开后无需再次访问 12306 接口
    """
    if not from_uid or not to_uid:
        return
    with _states_lock:
        src = dict(_login_states.get(from_uid) or {})
    now_iso = datetime.now().isoformat(timespec="seconds")
    _state_set(
        to_uid,
        in_progress=False,
        qr_path=None,
        uuid=None,
        user_name=src.get("user_name"),
        account_name=src.get("account_name"),
        passengers_cache=src.get("passengers_cache"),
        last_recovery_attempt_at=None,
        order_login_refused_at=None,
        last_business_ok_at=now_iso,
        last_session_verified_at=now_iso,
        last_passport_refresh_at=src.get("last_passport_refresh_at") or now_iso,
        night_passport_backoff_until=None,
        business_failed=False,
        business_failed_reason=None,
        business_failed_at=None,
        failed_cookie_sig=None,
        pending_logout_notice=None,
        notified_logout=False,
        last_logout_notified_at=None,
        logout_notice_token=None,
    )
    clear_logout_notice_state(to_uid)


def get_cached_passengers(user_id: str) -> list[dict]:
    """读取已缓存的常用联系人；如果尚未缓存，会触发一次拉取。"""
    s = _state_for(user_id)
    cached = s.get("passengers_cache")
    if cached:
        return cached
    info = get_passengers(user_id)
    passengers = info.get("passengers") or []
    _state_set(user_id, passengers_cache=passengers, user_name=info.get("self_name"))
    return passengers


def all_logged_in_user_ids() -> list[str]:
    """从白名单拉所有 user，过滤出当前在线的，供 background jobs 迭代。"""
    out = []
    for uid in whitelist_store.all_user_ids():
        if is_logged_in(uid):
            out.append(uid)
    return out
