"""查单失败时保留可公开的回复信息，并用当时的凭证立即做一次只读登录检查。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from datetime import datetime
from html import unescape
from http.cookiejar import CookieJar
import json
import logging
import re
from urllib.parse import urljoin, urlsplit

import requests

from . import login_service

log = logging.getLogger("train.orders")
_current = ContextVar("order_query_diagnostics", default=None)
_LOGIN_PATHS = {"/otn/login/init", "/otn/login/login", "/otn/login/userlogin",
                "/otn/resources/login.html", "/otn/view/login.html", "/otn/passport", "/passport/web/login"}
# 只摘取回复里实际出现的公共提示。其他原文可能混有姓名、订单号、网址或登录凭证。
_NOTICES = re.compile(
    r"用户未登录|尚未登录|请您先登录|请先登录|请重新登录|请登录后重试|其他设备登录|异地登录"
    r"|登录(?:状态|信息|凭证)?(?:已?失效|已?过期|超时)|会话(?:已失效|已过期|超时)"
    r"|系统(?:正在维护|维护中|维护|繁忙|忙)|服务(?:暂不可用|不可用|繁忙|异常)"
    r"|网络(?:可能存在问题|异常|错误|繁忙)|(?:请)?稍后(?:再试|重试)|请稍候再试"
    r"|访问(?:受限|频繁)|拒绝访问|身份核验|请完成验证|验证码|订单查询失败|订单不存在|业务办理时间"
    r"|没有足够的票|余票不足|排队中|出票失败|订单已取消|取消订单"
    r"|Bad Gateway|Service Unavailable|Gateway Timeout|Access Denied|Internal Server Error", re.I)
_PUBLIC_WORDS = re.compile(
    r"中国铁路|12306|当前|暂时|目前|该|此|历史|订单|购票|查询|铁路|系统|网络|服务|业务|用户|登录"
    r"|状态|凭证|有效|失效|过期|升级|维护|检修|繁忙|异常|错误|故障|失败|成功|稍后|重新|重试|再试"
    r"|正在|无法|不可用|可用|未完成|尚未|暂停|恢复|通知|请您|请|已|未|中")
_MIME_TYPES = {"text/html", "application/xhtml+xml", "application/json", "text/json",
               "text/plain", "application/xml", "text/xml", "application/octet-stream"}
_LOGIN_NAVIGATION = re.compile(
    r"""(?:location(?:\.href)?\s*=|location\.(?:replace|assign)\s*\(|url\s*=)\s*"""
    r"""(?:ctx\s*\+\s*)?['"]?(?:https?://kyfw\.12306\.cn)?/(?:otn/)?"""
    r"""(?:login/init|resources/login\.html)(?:['"?#;\s<>)]|$)""", re.I)
_SAFE_TOKEN = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")
_SHORT_INT_RE = re.compile(r"^-?[0-9]{1,6}$")
_SAFE_CODE_RE = re.compile(r"^(?:-?[0-9]{1,6}|[A-Za-z_][A-Za-z0-9_.-]{0,15})$")
_ORDER_NO_LIKE_RE = re.compile(r"^[A-Z]{1,2}\d{8,}$")
_PUBLIC_PAGE_NAMES = frozenset({"fail", "queue", "db", "cache"})
_ORDER_NO_KEYS = (
    "sequence_no", "order_no", "order_id", "sequenceNo",
    "orderSequenceNo", "sequence_no_str", "orderNo", "orderId",
)
_QUEUE_COUNT_KEYS = ("waitTime", "waitCount", "queueOffset", "ticketCount")


def has_order_number(mapping) -> bool:
    """判断字典顶层是否出现任意订单号键的非空/非空白值（fail-closed：仅缺失、None 或空白字符串视为不含订单号）。"""
    if not isinstance(mapping, dict):
        return False
    for key in _ORDER_NO_KEYS:
        if key not in mapping:
            continue
        value = mapping.get(key)
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return True
    return False


def _safe_page_token(value) -> str:
    """仅保留已知的 12306 公开业务页名，防止短车次/订单号/手机号/用户名混入脱敏摘要。"""
    return value if isinstance(value, str) and value in _PUBLIC_PAGE_NAMES else "其他"


def _safe_short_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and -999999 <= value <= 999999:
        return value
    if isinstance(value, str):
        text = value.strip()
        if _SHORT_INT_RE.fullmatch(text):
            return int(text)
    return None


def _safe_status_value(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and -999999 <= value <= 999999:
        return value
    if isinstance(value, str):
        text = value.strip()
        if _SHORT_INT_RE.fullmatch(text):
            return text
    return None


def _safe_error_code(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and -999999 <= value <= 999999:
        return value
    if isinstance(value, str):
        text = value.strip()
        if _SAFE_CODE_RE.fullmatch(text) and not _ORDER_NO_LIKE_RE.fullmatch(text):
            return text
    return None


def _order_cache_summary(data: dict) -> dict:
    """按严格白名单提取未完成订单排队缓存及排队确认页的脱敏结构摘要（零隐私原文）。"""
    if not any(
        k in data
        for k in (
            "to_page", "orderCacheDTO", "orderDBList", "orderCacheDTOList",
            "current_page", "errorMsgInfo",
        )
    ):
        return {}
    out: dict = {}
    if "to_page" in data and data["to_page"] is not None:
        out["订单返回页型"] = _safe_page_token(data["to_page"])
    if "current_page" in data and data["current_page"] is not None:
        out["排队页状态"] = _safe_page_token(data["current_page"])
    if "errorMsgInfo" in data and data["errorMsgInfo"] is not None:
        out["排队页提示摘录"] = _notices(data.get("errorMsgInfo"))
    if "current_page" in data or "errorMsgInfo" in data:
        out["排队页含订单号"] = has_order_number(data)
    if isinstance(data.get("orderDBList"), list):
        out["未完成订单条数"] = len(data["orderDBList"])
    if isinstance(data.get("orderCacheDTOList"), list):
        out["缓存订单列表条数"] = len(data["orderCacheDTOList"])
    cache_dto = data.get("orderCacheDTO")
    if isinstance(cache_dto, dict):
        summary: dict = {
            "字段名列表": sorted({k for k in cache_dto if isinstance(k, str) and _SAFE_TOKEN.fullmatch(k)})[:30],
        }
        status_val = _safe_status_value(cache_dto.get("status"))
        if status_val is not None:
            summary["状态码"] = status_val
        code_candidates = []
        msg_obj = cache_dto.get("message")
        if isinstance(msg_obj, dict):
            code_candidates.extend(msg_obj.get(k) for k in ("code", "errCode", "errorCode"))
        code_candidates.extend(cache_dto.get(k) for k in ("code", "errCode", "errorCode", "result_code"))
        for candidate in code_candidates:
            safe_code = _safe_error_code(candidate)
            if safe_code is not None:
                summary["排队错误码"] = safe_code
                break
        summary["排队提示摘录"] = _notices([cache_dto.get(k) for k in ("message", "msg", "errMsg", "errorMsg")])
        summary["含订单号"] = has_order_number(cache_dto)
        queue_counts = {}
        for key in _QUEUE_COUNT_KEYS:
            if key not in cache_dto:
                continue
            val = _safe_short_int(cache_dto.get(key))
            if val is not None:
                queue_counts[key] = val
        summary["排队计数"] = queue_counts
        out["排队缓存摘要"] = summary
    return out


def _cookies(client):
    session = getattr(client, "session", None)
    if isinstance(getattr(session, "cookies", None), CookieJar):
        return login_service.login_cookie_values(session)
    return None


def _changes(before, after):
    if before is None or after is None:
        return "未知"
    names = {key[2] for key in before.keys() | after.keys()
             if key not in before or key not in after or before[key] != after[key]}
    return sorted(names) or "无"


def _cleared_cookies(before, after):
    if before is None or after is None:
        return "未知"
    before_names = {key[2] for key, value in before.items() if value}
    after_names = {key[2] for key, value in after.items() if value}
    return sorted(before_names - after_names) or "无"


def _page(url, requested):
    parts = urlsplit(url)
    if not parts.hostname:
        return "未知"
    if parts.hostname != "12306.cn" and not parts.hostname.endswith(".12306.cn"):
        return "其他网站"
    path = parts.path.lower().split(";", 1)[0].rstrip("/")
    if path in _LOGIN_PATHS:
        return "登录页"
    if path == "/mormhweb/logfiles/error.html":
        return "铁路网络错误页"
    return "原查单地址" if path == urlsplit(requested).path.lower() else "铁路其他页面"


def _notices(value):
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return list(dict.fromkeys(s for item in value for s in _notices(item)))[:8]
    if not isinstance(value, str):
        return []
    text = value.strip()
    # 完全由公共业务用语组成的短提示可以原样保留；夹带私密内容时只取能确认的原文片段。
    if 0 < len(text) <= 120 and _PUBLIC_WORDS.search(text):
        if not _PUBLIC_WORDS.sub("", text).strip(" ，。！？、：；,.:;!?"):
            return [text]
    return list(dict.fromkeys(m.group() for m in _NOTICES.finditer(text)))[:8]


def _redirects(reply, requested):
    hops = [*reply.history, reply]
    redirects = [{"HTTP": h.status_code, "目标": _page(urljoin(h.url or requested, h.headers["Location"]), requested)}
                 for h in hops if h.is_redirect]
    final = _page(reply.url or "", requested)
    reached_login = final == "登录页" or any(h["目标"] == "登录页" for h in redirects)
    return {"跳转经过": redirects, "最终页面": final, "跳转到登录页": "是" if reached_login else "否"}


def _reply_summary(reply, requested):
    if not isinstance(reply, requests.Response):
        return {"回复": "未取得可读取的回复", "跳转到登录页": "未知"}
    mime = reply.headers.get("Content-Type", "").partition(";")[0].strip().lower()
    body = reply.content
    issued = sorted({c.name for hop in [*reply.history, reply] for c in hop.cookies
                     if c.name in login_service.LOGIN_COOKIE_NAMES})
    details = {"HTTP": reply.status_code, "内容类型": mime if mime in _MIME_TYPES else "其他或未提供",
               "字节数": len(body), "回复设置过的登录凭证": issued, **_redirects(reply, requested)}
    if not body.strip():
        return {**details, "回复": "空正文"}
    try:
        payload = reply.json()
    except ValueError:
        # 页面和错误正文只在内存中识别，日志不输出标题全文、表单或脚本。
        encoding = (reply.encoding or "").lower()
        encoding = encoding if encoding in {"gbk", "gb18030", "gb2312", "big5"} else "utf-8"
        sample = unescape(body[:32768].decode(encoding, errors="replace"))
        html = mime in {"text/html", "application/xhtml+xml"} or bool(
            re.search(r"<!doctype\s+html|<html\b|<head\b|<body\b|<form\b", sample, re.I))
        login_form = (re.search(r"<input\b[^>]*\btype\s*=\s*['\"]?password\b", sample, re.I)
                      or "欢迎登录12306" in sample or ("扫码登录" in sample and "账号登录" in sample))
        if html:
            kind = "登录网页" if login_form or details["最终页面"] == "登录页" else "网页"
            details["网页要求跳转登录"] = bool(_LOGIN_NAVIGATION.search(sample))
            sample = re.sub(r"<(script|style)\b[^>]*>.*?(?:</\1\s*>|$)|<[^>]+>", " ", sample, flags=re.I | re.S)
        else:
            kind = "无效的 JSON" if mime in {"application/json", "text/json"} else "非 JSON 正文"
        return {**details, "回复": kind, "铁路提示摘录": _notices(sample)}
    details["回复"] = "JSON"
    if isinstance(payload, dict):
        data = payload.get("data")
        fields = [payload.get(k) for k in ("messages", "message", "result_message", "validateMessages", "msg")]
        if isinstance(data, dict):
            fields.extend(data.get(k) for k in ("msg", "errMsg", "message"))
        details["铁路提供了提示"] = any(fields)
        details["铁路提示摘录"] = _notices(fields)
        if isinstance(payload.get("status"), bool):
            details["铁路成功标志"] = payload["status"]
        for key in ("result_code", "httpstatus"):
            value = payload.get(key)
            if isinstance(value, (str, int)) and re.fullmatch(r"-?[0-9]{1,4}", str(value)):
                details[key] = value
        if isinstance(data, dict):
            details.update(_order_cache_summary(data))
    return details


def _requires_login(reply, url, route, opening):
    if opening or reply.status_code >= 400:
        return False  # 入口页暖热或 HTTP 错误响应不触发换票据或阻断查单。
    if route["最终页面"] == "登录页" or route["跳转到登录页"] == "是":
        return True
    if route["最终页面"] != "原查单地址":
        return False
    mime = reply.headers.get("Content-Type", "").partition(";")[0].strip().lower()
    if mime in {"text/html", "application/xhtml+xml"}:
        details = _reply_summary(reply, url)
        return details["回复"] == "登录网页" or details.get("网页要求跳转登录") is True
    if mime in {"application/json", "text/json"} and re.search(rb'"status"\s*:\s*false', reply.content):
        try:
            payload = reply.json()
        except ValueError:
            return False
        if isinstance(payload, dict) and payload.get("status") is False:
            notices = _notices([payload.get("messages"), payload.get("message"), payload.get("result_message")])
            return any(s in ("用户未登录", "尚未登录", "请您先登录", "请先登录", "请重新登录") for s in notices)
    return False


def check_queue_reply(reply, url):
    """未绑定账号的只读调用也须识别登录页；非 2xx 或跳转至非预期官方地址不能用于放行。"""
    if not isinstance(reply, requests.Response):
        return
    route = _redirects(reply, url)
    if _requires_login(reply, url, route, opening=False):
        trace = _current.get()
        if trace is not None and trace.url is not None and trace.reply is reply:
            trace.failed(login_service.RailwayResponseError("铁路订单页要求登录"))
        raise login_service.LoginRequiredError("12306 排队页要求登录，请重新登录后核对")
    if not 200 <= reply.status_code < 300:
        raise login_service.RailwayResponseError("12306 排队页未返回成功状态")
    final = urlsplit(reply.url or "")
    expected = urlsplit(url)
    if (
        route["最终页面"] != "原查单地址"
        or any(h["目标"] == "其他网站" for h in route["跳转经过"])
        or final.scheme.lower() != expected.scheme.lower()
        or (final.hostname or "").lower() != (expected.hostname or "").lower()
        or final.port != expected.port
    ):
        raise login_service.RailwayResponseError("12306 排队页未返回预期官方地址")


def _check_now(client):
    # 共享同一个连接池、请求头与网络设置；检查回复只能更新临时的凭证副本。
    # 连接池由原 client 关闭。此处不读写凭证文件，也不触发自动恢复。
    verifier = None
    before = _cookies(client)
    try:
        session = copy(client.session)
        session.cookies = client.session.cookies.copy()
        verifier = login_service.SessionClient(client.cfg, session=session)
        status = "在线" if verifier.check_session() else "未登录"
    except Exception as exc:
        status = f"无法确认（{type(exc).__name__}）"
    return status, _changes(before, _cookies(verifier))


class _OrderQuery:
    def __init__(self, client, user_id):
        self.client = client
        self.user_id = user_id
        self.start = _cookies(client)
        self.before = None
        self.url = None
        self.reply = None
        self.preflight = {}
        self.login_redirected = False

    def request(self, send, url, kwargs, *, opening=False):
        for attempt in range(2):
            self.url, self.before, self.reply = url, _cookies(self.client), None
            if opening:
                self.preflight["前置登录检查凭证变化"] = _changes(self.start, self.before)
            try:
                self.reply = send(url, **kwargs)
            except (requests.RequestException, OSError) as exc:
                if opening and attempt == 0:
                    # 打开订单首页是可选的，实际查单仍可能成功。
                    log.warning("打开订单页失败（继续查单） user=%s: %s", self.user_id, type(exc).__name__)
                    return None
                raise
            if not isinstance(self.reply, requests.Response):
                return self.reply
            try:
                route = _redirects(self.reply, url)
            except ValueError:
                return self.reply
            if opening:
                self.preflight["打开订单页凭证变化"] = _changes(self.before, _cookies(self.client))
                self.preflight["打开订单页HTTP"] = self.reply.status_code
                self.preflight["打开订单页跳转到登录页"] = route["跳转到登录页"]
            # 抢票子进程复用自己的连接查单。只有持账号锁的网页/后台查询可恢复登录。
            if self.user_id is None or not _requires_login(self.reply, url, route, opening):
                return self.reply
            self.login_redirected = True
            self.client.login_verified = False
            self.failed(login_service.RailwayResponseError("铁路订单页要求登录"))
            if attempt or self.client.recovered_login:
                raise login_service.RailwayResponseError("已恢复购票登录，但订单页仍要求登录，订单暂未核实")
            login_service.recover_order_login(self.client, self.user_id)

    def failed(self, exc):
        if self.url is None:
            return  # 尚未发起查单，例如前置登录检查已经失败。
        failure_time = datetime.now().isoformat(timespec="milliseconds")
        after = _cookies(self.client)
        login, probe_changes = _check_now(self.client)
        if login != "在线" and isinstance(self.client, login_service.SessionClient):
            # 候补失败仍会返回普通订单。此时保留前置检查已保存的凭证。
            self.client.login_verified = False
        reply = self.reply if self.reply is not None else getattr(exc, "response", None)
        try:
            details = _reply_summary(reply, self.url)
        except Exception as detail_error:
            details = {"回复": f"摘要无法读取（{type(detail_error).__name__}）"}
        details.update(self.preflight)
        details.update(查单失败时间=failure_time, 最近的查单接口=urlsplit(self.url).path, 异常=type(exc).__name__,
                       本次请求前累计凭证变化=_changes(self.start, self.before),
                       本次请求凭证变化=_changes(self.before, after),
                       本次请求清除的登录凭证=_cleared_cookies(self.before, after),
                       即时登录复查=login, 复查凭证变化=probe_changes)
        log.warning("[ORDER_QUERY_FAILURE] 查单失败诊断 %s", json.dumps(details, ensure_ascii=False))
        self.url = None  # 已记录；恢复失败时不要对同一回复再次探测。


@contextmanager
def observe(client, user_id=None):
    """每次查单独立记录；手动、后台和抢票前查单可并发使用。"""
    trace = _OrderQuery(client, user_id)
    token = _current.set(trace)
    try:
        yield trace
    except (requests.RequestException, OSError, login_service.RailwayResponseError) as exc:
        trace.failed(exc)
        raise
    finally:
        _current.reset(token)


def post(client, url, **kwargs):
    trace = _current.get()
    if trace is None or trace.client is not client:
        return client.session.post(url, **kwargs)
    return trace.request(client.session.post, url, kwargs)


def open_order_page(client, url, **kwargs):
    trace = _current.get()
    if trace is None or trace.client is not client:
        return client.session.get(url, **kwargs)
    return trace.request(client.session.get, url, kwargs, opening=True)
