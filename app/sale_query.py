"""为定时查票对时、准备连接与分流查票节点，并记录目标车次在每一轮的状态。"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import socket
import struct
import threading
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter, select_proxy


_TIME_SERVERS = ("ntp.aliyun.com", "time.apple.com", "ntp.tencent.com")
_NTP_EPOCH = 2_208_988_800
_NTP_ERA = 2**32
_QUERY_PATHS = {f"/otn/leftTicket/{name}" for name in ("queryG", "query", "queryA", "queryZ")}
_REDIRECT_PATTERN = re.compile(r"leftTicket/query[A-Za-z0-9]*")
_SAFE_NODE_HEADERS = ("User-Agent", "Referer", "Origin", "Accept", "Accept-Language")

MAX_QUERY_NODES = 3
WARMUP_LEAD_SECONDS = 5.0
KEEPALIVE_LEAD_SECONDS = 0.8
MAX_PRE_QUERY_LEAD_SECONDS = 0.06
BOOKING_WARMUP_WAIT_SECONDS = 0.85
SALE_BURST_WINDOW_SECONDS = 2.5
SALE_BURST_INTERVAL_SECONDS = 0.09
SALE_FLIP_WINDOW_SECONDS = 2.0
SALE_UNOPENED_BURST_INTERVAL_SECONDS = 0.04
FAST_NODE_RTT_RATIO = 1.45
FAST_NODE_MAX_DELTA_MS = 35.0
FAST_NODE_MIN_ROTATION_COUNT = 2
FAST_NODE_ROTATION_MAX_DELTA_MS = 40.0
_FAST_IP_CACHE_TTL_SECONDS = 600.0
_NODE_INIT_TIMEOUT = (0.45, 0.45)
_NODE_QUERY_TIMEOUT = (0.8, 1.2)
PRECONFIRM_TIMEOUT = (1.5, 3.5)
CONFIRM_TIMEOUT = (2.5, 10.0)
_CONFIRM_PATH_MARKERS = ("/confirmSingleForQueue", "/afterNate/confirmHB")
_PRECONFIRM_PATH_MARKERS = (
    "/submitOrderRequest",
    "/initDc",
    "/checkOrderInfo",
    "/getQueueCount",
    "/queryOrderWaitTime",
    "/getPassengerDTOs",
    "/afterNate/passengerInitApi",
    "/afterNate/queryQueue",
    "/lcquery/init",
)
_UNPIN_HTTP_STATUSES = frozenset({403, 502, 503, 504})
_HTML_ALLOWED_SUFFIXES = ("/init", "/initDc", ".html", ".htm", ".js")
_WAF_HTML_MARKERS = (
    "操作频率过快",
    "访问过于频繁",
    "网络可能存在问题",
    "拒绝访问",
    "403 forbidden",
    "502 bad gateway",
    "503 service",
    "504 gateway",
    "access denied",
    "waf",
    "<html",
    "<!doctype html",
)
_fast_ip_cache_lock = threading.Lock()
_fast_ip_cache: dict[str, tuple[str, float, float]] = {}


@dataclass(frozen=True)
class ClockSample:
    server: str
    timestamp: float
    measured_at: float
    offset: float
    round_trip: float


@dataclass
class QueryNode:
    ip: str
    rtt_ms: float
    session: requests.Session
    endpoint: str = "queryG"
    warm_measured: bool = True
    busy: bool = False


def timeout_for_url(
    url: str,
    fallback: float | tuple[float, float] = 10.0,
) -> tuple[float, float]:
    """区分提交前快速失败与最终确认的充足读超时，绝不截断在途 confirmSingleForQueue / confirmHB。"""
    path = urlsplit(str(url or "")).path
    read_s = float(fallback[1] if isinstance(fallback, tuple) else fallback)
    if any(path.endswith(marker) for marker in _CONFIRM_PATH_MARKERS):
        return (min(CONFIRM_TIMEOUT[0], read_s), max(CONFIRM_TIMEOUT[1], read_s))
    if any(path.endswith(marker) for marker in _PRECONFIRM_PATH_MARKERS):
        return (min(PRECONFIRM_TIMEOUT[0], read_s), min(PRECONFIRM_TIMEOUT[1], read_s))
    if isinstance(fallback, tuple):
        return (float(fallback[0]), float(fallback[1]))
    return (min(2.5, read_s), read_s)


class PinnedHostAdapter(HTTPAdapter):
    """将指定域名的直连请求固定到特定 CDN IP，同时完整保留 Host 与 TLS SNI/证书校验。"""

    def __init__(
        self,
        target_host: str,
        target_ip: str,
        *,
        unpin_on_error: bool = False,
        cache_path: Path | None = None,
        on_unpin=None,
        split_timeouts: bool = True,
        **kwargs,
    ):
        self.target_host = target_host
        self.target_ip = target_ip
        self.unpin_on_error = unpin_on_error
        self.cache_path = cache_path
        self._on_unpin = on_unpin
        self.split_timeouts = split_timeouts
        self._unpinned = False
        super().__init__(**kwargs)

    def get_connection_with_tls_context(self, request, verify, proxies=None, cert=None):
        if self._unpinned or select_proxy(request.url, proxies):
            return super().get_connection_with_tls_context(request, verify, proxies=proxies, cert=cert)
        host_params, pool_kwargs = self.build_connection_pool_key_attributes(request, verify, cert)
        if host_params.get("host") == self.target_host:
            request.headers.setdefault("Host", self.target_host)
            host_params = {**host_params, "host": self.target_ip}
            if host_params.get("scheme") == "https":
                pool_kwargs = {
                    **pool_kwargs,
                    "server_hostname": self.target_host,
                    "assert_hostname": self.target_host,
                }
        return self.poolmanager.connection_from_host(**host_params, pool_kwargs=pool_kwargs)

    def _is_bad_response(self, request, response, *, stream: bool = False) -> str | None:
        status = getattr(response, "status_code", None)
        if status in _UNPIN_HTTP_STATUSES:
            return f"HTTP {status}"
        if stream:
            return None
        headers = getattr(response, "headers", None) or {}
        content_type = str(headers.get("Content-Type") or "").lower()
        if "text/html" not in content_type:
            return None
        req_path = urlsplit(str(getattr(request, "url", "") or "")).path
        resp_path = urlsplit(str(getattr(response, "url", "") or getattr(request, "url", "") or "")).path
        if req_path.endswith(_HTML_ALLOWED_SUFFIXES) or "/login/" in resp_path:
            return None
        raw_content = getattr(response, "content", None)
        if isinstance(raw_content, (bytes, bytearray)) and raw_content:
            snippet = raw_content[:2048].decode("utf-8", errors="ignore").lower()
            if any(marker in snippet for marker in _WAF_HTML_MARKERS):
                return "WAF/HTML 拦截响应"
        return None

    def _trigger_unpin(self, reason: str) -> None:
        if not self.unpin_on_error or self._unpinned:
            return
        self._unpinned = True
        invalidate_fastest_ip(self.target_host, self.target_ip, cache_path=self.cache_path)
        logging.warning(
            "[SALE_NODE] 主通道绑定节点 %s 遇到%s，后续请求自动回退默认解析",
            self.target_ip,
            reason,
        )
        if callable(self._on_unpin):
            try:
                self._on_unpin(self.target_ip)
            except Exception:
                pass

    def send(self, request, *args, **kwargs):
        if self.split_timeouts and "timeout" in kwargs and isinstance(kwargs["timeout"], (int, float)):
            req_path = urlsplit(str(getattr(request, "url", "") or "")).path
            if any(req_path.endswith(m) for m in _CONFIRM_PATH_MARKERS + _PRECONFIRM_PATH_MARKERS):
                kwargs = {**kwargs, "timeout": timeout_for_url(request.url, kwargs["timeout"])}
        try:
            response = super().send(request, *args, **kwargs)
        except requests.RequestException:
            self._trigger_unpin("通信异常")
            raise
        bad_reason = self._is_bad_response(request, response, stream=bool(kwargs.get("stream")))
        if bad_reason:
            self._trigger_unpin(bad_reason)
        return response


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _can_direct_pin_session(session: object, url: str) -> tuple[bool, str]:
    if not isinstance(session, requests.Session):
        return False, ""
    for attr in ("send", "get", "post"):
        fn = getattr(session, attr, None)
        if type(fn).__module__.startswith("unittest.mock"):
            return False, ""
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or _is_ip_literal(parsed.hostname):
        return False, ""
    if select_proxy(url, session.proxies):
        return False, ""
    if session.trust_env and select_proxy(url, requests.utils.get_environ_proxies(url)):
        return False, ""
    return True, parsed.hostname


def _write_fast_ip_disk_cache(cache_path: Path, host: str, ip: str, rtt_ms: float | None = None) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "host": host,
            "ip": ip,
            "rtt_ms": round(float(rtt_ms), 2) if rtt_ms is not None else None,
            "updated_at": time.time(),
        }
        tmp = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, cache_path)
    except OSError:
        pass


def _read_fast_ip_disk_cache(cache_path: Path, host: str) -> tuple[str, float] | None:
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("host") != host:
            return None
        ip = str(raw.get("ip") or "").strip()
        if not ip or not _is_ip_literal(ip):
            return None
        updated_at = float(raw.get("updated_at") or 0.0)
        age = time.time() - updated_at
        if age < -5.0 or age > _FAST_IP_CACHE_TTL_SECONDS:
            return None
        return ip, updated_at
    except (OSError, ValueError, TypeError):
        return None


def _remember_fastest_ip(
    host: str,
    ip: str,
    *,
    cache_path: Path | None = None,
    rtt_ms: float | None = None,
) -> None:
    if not host or not ip:
        return
    now_wall = time.time()
    now_mono = time.monotonic()
    with _fast_ip_cache_lock:
        _fast_ip_cache[host] = (ip, now_mono, now_wall)
    if cache_path is not None:
        _write_fast_ip_disk_cache(cache_path, host, ip, rtt_ms=rtt_ms)


def _cached_fastest_ip(host: str, *, cache_path: Path | None = None) -> str | None:
    mem_ip: str | None = None
    mem_wall = 0.0
    with _fast_ip_cache_lock:
        entry = _fast_ip_cache.get(host)
        if entry:
            ip, mono_ts = entry[0], entry[1]
            wall_ts = entry[2] if len(entry) >= 3 else 0.0
            if time.monotonic() - mono_ts <= _FAST_IP_CACHE_TTL_SECONDS:
                mem_ip = ip
                mem_wall = wall_ts
            else:
                _fast_ip_cache.pop(host, None)
    if cache_path is not None:
        disk = _read_fast_ip_disk_cache(cache_path, host)
        if disk is not None:
            disk_ip, disk_wall = disk
            if mem_ip is None or disk_wall > mem_wall:
                with _fast_ip_cache_lock:
                    _fast_ip_cache[host] = (disk_ip, time.monotonic(), disk_wall)
                return disk_ip
    return mem_ip


def invalidate_fastest_ip(
    host: str,
    ip: str | None = None,
    *,
    cache_path: Path | None = None,
) -> None:
    """清除失效节点的内存与跨进程磁盘缓存，防止后续候补或重试继续命中坏节点。"""
    if not host:
        return
    with _fast_ip_cache_lock:
        entry = _fast_ip_cache.get(host)
        if entry and (ip is None or entry[0] == ip):
            _fast_ip_cache.pop(host, None)
    if cache_path is not None:
        try:
            if cache_path.exists():
                should_remove = ip is None
                if not should_remove:
                    raw = json.loads(cache_path.read_text(encoding="utf-8"))
                    should_remove = not isinstance(raw, dict) or raw.get("ip") == ip
                if should_remove:
                    cache_path.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError):
            try:
                cache_path.unlink(missing_ok=True)
            except OSError:
                pass


def unpin_session(session: requests.Session, url: str) -> bool:
    """解除主会话的节点绑定，回退默认 DNS 解析。"""
    ok, host = _can_direct_pin_session(session, url)
    if not ok:
        return False
    prefix = f"https://{host}"
    existing = session.adapters.get(prefix)
    if isinstance(existing, PinnedHostAdapter):
        existing._unpinned = True
        return True
    return False


def pin_session_to_node(
    session: requests.Session,
    url: str,
    ip: str,
    *,
    cache_path: Path | None = None,
    on_unpin=None,
) -> bool:
    """将主下单或候补会话的 HTTPS 直连绑定到实测最快节点，异常时自动解绑回退。"""
    ok, host = _can_direct_pin_session(session, url)
    if not ok or not ip:
        return False
    prefix = f"https://{host}"
    existing = session.adapters.get(prefix)
    if isinstance(existing, PinnedHostAdapter) and not existing._unpinned and existing.target_ip == ip:
        if cache_path is not None and existing.cache_path is None:
            existing.cache_path = cache_path
        return True
    session.mount(
        prefix,
        PinnedHostAdapter(host, ip, unpin_on_error=True, cache_path=cache_path, on_unpin=on_unpin),
    )
    logging.info("[SALE_NODE] 主交易通道已绑定最快节点=%s", ip)
    return True


def pin_session_to_fastest_ip(
    session: requests.Session,
    base_or_init_url: str,
    timeout: float = 0.35,
    *,
    cache_path: Path | None = None,
) -> bool:
    """为候补等独立会话绑定最快 12306 节点（优先复用内存或跨进程磁盘缓存，冷启动快速并发测速）。"""
    init_url = (
        base_or_init_url
        if "/otn/" in base_or_init_url
        else f"{base_or_init_url.rstrip('/')}/otn/leftTicket/init"
    )
    ok, host = _can_direct_pin_session(session, init_url)
    if not ok:
        return False
    cached = _cached_fastest_ip(host, cache_path=cache_path)
    if cached:
        return pin_session_to_node(session, init_url, cached, cache_path=cache_path)
    pool = QueryNodePool(session, init_url, cache_path=cache_path)
    try:
        pool.start_warmup()
        best = pool.wait_fastest(timeout=timeout)
        if best is not None:
            return pin_session_to_node(session, init_url, best.ip, cache_path=cache_path)
        return False
    finally:
        pool.close()


class QueryNodePool:
    """管理多个匿名分流查票节点，只读余票绝不接触主会话登录凭据。"""

    def __init__(
        self,
        template_session: requests.Session,
        init_url: str,
        max_nodes: int = MAX_QUERY_NODES,
        *,
        cache_path: Path | None = None,
    ) -> None:
        self.template_session = template_session
        self.init_url = init_url
        self.max_nodes = max(1, int(max_nodes))
        self.cache_path = cache_path
        self._lock = threading.Lock()
        self._nodes: list[QueryNode] = []
        self._cursor = 0
        self._started = False
        self._closed = False
        self._first_ready = threading.Event()
        self._warmup_done = threading.Event()
        self._booking_session: requests.Session | None = None
        self._booking_url: str = ""
        self._booking_ip: str | None = None

    def register_booking_session(self, session: requests.Session, url: str, ip: str) -> None:
        with self._lock:
            self._booking_session = session
            self._booking_url = url
            self._booking_ip = ip

    def ensure_booking_node(self) -> None:
        """只看已完成的测速。已绑定时避免为几毫秒的波动重建交易连接。"""
        with self._lock:
            if self._closed or not self._nodes:
                return
            best = self._nodes[0]
            current = next((n for n in self._nodes if n.ip == self._booking_ip), None)
            if current is not None and current.rtt_ms <= best.rtt_ms + FAST_NODE_MAX_DELTA_MS:
                return
            if pin_session_to_node(self.template_session, self.init_url, best.ip, cache_path=self.cache_path):
                self._booking_session = self.template_session
                self._booking_url = self.init_url
                self._booking_ip = best.ip

    def reserve(self, node: QueryNode) -> bool:
        with self._lock:
            if self._closed or node.busy or node not in self._nodes:
                return False
            node.busy = True
            return True

    def release(self, node: QueryNode) -> None:
        with self._lock:
            node.busy = False
            removed = node not in self._nodes
        if removed:
            try:
                node.session.close()
            except Exception:
                pass

    def _can_use_direct_nodes(self) -> bool:
        ok, _ = _can_direct_pin_session(self.template_session, self.init_url)
        return ok

    @staticmethod
    def _resolve_ips(host: str, port: int) -> list[str]:
        try:
            infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
        except OSError:
            return []
        ips: list[str] = []
        seen: set[str] = set()
        for info in infos:
            ip = info[4][0]
            if ip not in seen:
                seen.add(ip)
                ips.append(ip)
        return ips

    def _warm_single_node(self, host: str, ip: str) -> None:
        node_session = requests.Session()
        node_session.trust_env = self.template_session.trust_env
        node_session.verify = self.template_session.verify
        node_session.proxies.update(self.template_session.proxies)
        for header_name in _SAFE_NODE_HEADERS:
            if header_name in self.template_session.headers:
                node_session.headers[header_name] = self.template_session.headers[header_name]
        node_session.mount(f"https://{host}", PinnedHostAdapter(host, ip, split_timeouts=False))
        started = time.perf_counter()
        keep = False
        evicted: list[QueryNode] = []
        try:
            response = node_session.get(self.init_url, timeout=_NODE_INIT_TIMEOUT, allow_redirects=False)
            elapsed_ms = (time.perf_counter() - started) * 1000
            if 200 <= response.status_code < 400:
                # 复用已建好的 TLS 连接测一次温连接 HTTP RTT，剔除冷握手抖动。
                warm_started = time.perf_counter()
                warm_measured = False
                try:
                    probe = node_session.head(self.init_url, timeout=_NODE_INIT_TIMEOUT, allow_redirects=False)
                    if probe.status_code in _UNPIN_HTTP_STATUSES:
                        logging.info(
                            "[SALE_NODE] 分流查票节点温探测返回 HTTP=%d，跳过节点=%s",
                            probe.status_code,
                            ip,
                        )
                        return
                    if 200 <= probe.status_code < 400:
                        elapsed_ms = (time.perf_counter() - warm_started) * 1000
                        warm_measured = True
                except requests.RequestException:
                    pass
                candidate = QueryNode(ip=ip, rtt_ms=elapsed_ms, session=node_session, warm_measured=warm_measured)
                best_ip_to_save: tuple[str, float] | None = None
                with self._lock:
                    if not self._closed:
                        self._nodes.append(candidate)
                        self._nodes.sort(key=lambda item: item.rtt_ms)
                        while len(self._nodes) > self.max_nodes:
                            dropped = self._nodes.pop()
                            if not dropped.busy:
                                evicted.append(dropped)
                        keep = candidate in self._nodes
                        if self._nodes:
                            best_ip_to_save = (self._nodes[0].ip, self._nodes[0].rtt_ms)
                            self._first_ready.set()
                if best_ip_to_save is not None:
                    _remember_fastest_ip(
                        host,
                        best_ip_to_save[0],
                        cache_path=self.cache_path,
                        rtt_ms=best_ip_to_save[1],
                    )
                if keep:
                    logging.info("[SALE_NODE] 分流查票节点准备完成，节点=%s，HTTP=%d，温耗时=%.1fms",
                                 ip, response.status_code, elapsed_ms)
        except requests.RequestException as exc:
            logging.info("[SALE_NODE] 分流查票节点准备未完成，节点=%s，原因=%s", ip, type(exc).__name__)
        finally:
            if not keep:
                try:
                    node_session.close()
                except Exception:
                    pass
            for dropped in evicted:
                if dropped.session is not node_session:
                    try:
                        dropped.session.close()
                    except Exception:
                        pass

    def start_warmup(self) -> None:
        with self._lock:
            if self._started or self._closed:
                return
            if not self._can_use_direct_nodes():
                self._first_ready.set()
                self._warmup_done.set()
                return
            self._started = True

        parsed = urlsplit(self.init_url)
        host = parsed.hostname or ""
        port = parsed.port or 443

        def discover_and_warm() -> None:
            workers: list[Thread] = []
            try:
                ips = self._resolve_ips(host, port)[: self.max_nodes + 1]
                for ip in ips:
                    with self._lock:
                        if self._closed:
                            return
                    try:
                        worker = Thread(
                            target=self._warm_single_node,
                            args=(host, ip),
                            name=f"sale-node-{ip}",
                            daemon=True,
                        )
                        worker.start()
                        workers.append(worker)
                    except RuntimeError:
                        break
                deadline = time.monotonic() + 1.2
                for worker in workers:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    worker.join(timeout=remaining)
            finally:
                self._first_ready.set()
                self._warmup_done.set()

        try:
            Thread(target=discover_and_warm, name="sale-node-discover", daemon=True).start()
        except RuntimeError:
            self._first_ready.set()
            self._warmup_done.set()
            logging.info("[SALE_NODE] 未能启动分流查票节点准备")

    def fastest_node(self) -> QueryNode | None:
        with self._lock:
            if self._closed or not self._nodes:
                return None
            return self._nodes[0]

    def wait_fastest(self, timeout: float = 0.35) -> QueryNode | None:
        """首个最快节点就绪即返回（带极短汇总窗口），不被慢节点拖死。"""
        deadline = time.monotonic() + max(0.0, timeout)
        if self._nodes or self._warmup_done.is_set():
            return self.fastest_node()
        ready = self._first_ready.wait(timeout=max(0.0, timeout))
        if ready and not self._warmup_done.is_set():
            settle = min(0.06, max(0.0, deadline - time.monotonic()))
            if settle > 0:
                self._warmup_done.wait(timeout=settle)
        return self.fastest_node()

    def keepalive(self) -> None:
        """开售前轻量保活当前快节点长连接，防止 T-5s 预热的 TLS 连接空闲断开。"""
        with self._lock:
            if self._closed or not self._nodes:
                return
            targets = list(self._nodes[: max(FAST_NODE_MIN_ROTATION_COUNT, 2)])

        for node in targets:
            try:
                # 保活可能与首查重叠，只借连接池，不共用会话。
                Thread(target=_warm_connection, args=(node.session, self.init_url),
                       name=f"sale-node-ka-{node.ip}", daemon=True).start()
            except RuntimeError:
                break

    def record_latency(self, node: QueryNode, request_ms: float) -> None:
        if request_ms <= 0 or not isinstance(node.session, requests.Session):
            return
        parsed = urlsplit(self.init_url)
        host = parsed.hostname or ""
        best_ip_to_save: tuple[str, float] | None = None
        with self._lock:
            if self._closed or node not in self._nodes:
                return
            node.rtt_ms = round(node.rtt_ms * 0.4 + request_ms * 0.6 if node.warm_measured else request_ms, 2)
            node.warm_measured = True
            self._nodes.sort(key=lambda item: item.rtt_ms)
            if host and self._nodes:
                best_ip_to_save = (self._nodes[0].ip, self._nodes[0].rtt_ms)
        if best_ip_to_save is not None:
            _remember_fastest_ip(
                host,
                best_ip_to_save[0],
                cache_path=self.cache_path,
                rtt_ms=best_ip_to_save[1],
            )

    def next_nodes(self, *, burst: bool = False) -> list[QueryNode]:
        with self._lock:
            if self._closed or not self._nodes:
                return []
            if burst:
                return [node for node in self._nodes if not node.busy]
            best_rtt = self._nodes[0].rtt_ms
            fast_cutoff = min(
                best_rtt + FAST_NODE_MAX_DELTA_MS,
                max(best_rtt * FAST_NODE_RTT_RATIO, best_rtt + 15.0),
            )
            fast = [n for n in self._nodes if n.rtt_ms <= fast_cutoff] or [self._nodes[0]]
            # 只要有 2 个以上健康快节点（差距 <= 40ms），至少保留 2 个参与轮询，避免 40ms 突发全部打死单 IP。
            if len(fast) < FAST_NODE_MIN_ROTATION_COUNT and len(self._nodes) >= 2:
                second = self._nodes[1]
                if second not in fast and second.rtt_ms <= best_rtt + FAST_NODE_ROTATION_MAX_DELTA_MS:
                    fast.append(second)
            # 当有 >=3 个快节点且主下单通道已绑定某节点时，查票优先轮询其余 >=2 个快节点，降低主下单 IP 限流风险。
            booking_node = None
            if self._booking_ip and len(fast) >= 3:
                non_booking = [n for n in fast if n.ip != self._booking_ip]
                if len(non_booking) >= FAST_NODE_MIN_ROTATION_COUNT:
                    booking_node = next((n for n in fast if n.ip == self._booking_ip), None)
                    fast = non_booking
            slow = [n for n in self._nodes if n not in fast and n is not booking_node]
            start = self._cursor % len(fast)
            self._cursor += 1
            rotated = fast[start:] + fast[:start]
            if booking_node is not None:
                rotated.append(booking_node)
            return [node for node in rotated + slow if not node.busy]

    def retire(self, node: QueryNode) -> None:
        parsed = urlsplit(self.init_url)
        host = parsed.hostname or ""
        booking_session: requests.Session | None = None
        booking_url = ""
        booking_matched = False
        next_best: QueryNode | None = None
        with self._lock:
            if node in self._nodes:
                self._nodes.remove(node)
            next_best = self._nodes[0] if self._nodes else None
            if self._booking_session is not None and self._booking_ip == node.ip:
                booking_matched = True
                booking_session = self._booking_session
                booking_url = self._booking_url
                self._booking_ip = next_best.ip if next_best is not None else None
        if host:
            invalidate_fastest_ip(host, node.ip, cache_path=self.cache_path)
            if next_best is not None:
                _remember_fastest_ip(host, next_best.ip, cache_path=self.cache_path, rtt_ms=next_best.rtt_ms)
        if booking_matched and booking_session is not None:
            if next_best is not None:
                pin_session_to_node(
                    booking_session,
                    booking_url,
                    next_best.ip,
                    cache_path=self.cache_path,
                )
                logging.warning(
                    "[SALE_NODE] 淘汰节点 %s 为主交易通道当前节点，已切换主通道至 %s",
                    node.ip,
                    next_best.ip,
                )
            else:
                unpin_session(booking_session, booking_url)
                logging.warning(
                    "[SALE_NODE] 淘汰节点 %s 为主交易通道当前节点且无备选节点，主通道已回退默认解析",
                    node.ip,
                )
        try:
            node.session.close()
        except Exception:
            pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            nodes = [node for node in self._nodes if not node.busy]
            self._nodes = []
        self._first_ready.set()
        self._warmup_done.set()
        for node in nodes:
            try:
                node.session.close()
            except Exception:
                pass


def _ntp_timestamp(reply: bytes, start: int, reference: float) -> float:
    seconds, fraction = struct.unpack_from("!II", reply, start)
    timestamp = seconds - _NTP_EPOCH + fraction / _NTP_ERA
    return timestamp + round((reference - timestamp) / _NTP_ERA) * _NTP_ERA


def _sample_clock(server: str) -> ClockSample | None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(0.35)
        sock.connect((server, 123))
        packet = bytearray(48)
        packet[0] = 0x23  # NTP v4 客户端请求。
        sent_at = time.time()
        started = time.perf_counter()
        seconds = int(sent_at)
        struct.pack_into("!II", packet, 40, (seconds + _NTP_EPOCH) % _NTP_ERA,
                         int((sent_at - seconds) * _NTP_ERA))
        sock.send(packet)
        reply = sock.recv(512)
        measured_at = time.perf_counter()

    if (len(reply) < 48 or reply[0] >> 6 == 3 or (reply[0] & 7) != 4
            or not 1 <= reply[1] <= 15 or reply[24:32] != packet[40:48]
            or not any(reply[32:40]) or not any(reply[40:48])):
        return None
    server_received = _ntp_timestamp(reply, 32, sent_at)
    server_sent = _ntp_timestamp(reply, 40, sent_at)
    elapsed = measured_at - started
    round_trip = elapsed - (server_sent - server_received)
    if server_sent < server_received or not 0 <= round_trip <= 0.2:
        return None
    received_at = sent_at + elapsed
    offset = ((server_received - sent_at) + (server_sent - received_at)) / 2
    return ClockSample(server, received_at + offset, measured_at, offset, round_trip)


def _sample_http_date(url: str) -> ClockSample | None:
    """UDP/123 受限时，通过轻量 HTTP HEAD 的 Date 响应头做降级对时。"""
    try:
        started_perf = time.perf_counter()
        with requests.Session() as probe:
            response = probe.head(url, timeout=(0.4, 0.4), allow_redirects=False)
        measured_at = time.perf_counter()
        ended_wall = time.time()
        date_hdr = response.headers.get("Date")
        if not date_hdr:
            return None
        round_trip = measured_at - started_perf
        if not 0 <= round_trip <= 1.0:
            return None
        server_dt = parsedate_to_datetime(date_hdr)
        estimated_ts = server_dt.timestamp() + round_trip / 2.0
        offset = estimated_ts - ended_wall
        host = urlsplit(url).hostname or "http-date"
        return ClockSample(f"http:{host}", estimated_ts, measured_at, offset, round_trip)
    except (requests.RequestException, ValueError, TypeError, OverflowError):
        return None


def _pick_median_sample(samples: list[ClockSample]) -> ClockSample:
    ordered = sorted(samples, key=lambda item: item.offset)
    if len(ordered) % 2 == 1:
        return ordered[len(ordered) // 2]
    return min(ordered, key=lambda item: item.round_trip)


def read_network_time(
    samples: int = 3,
    *,
    fallback_url: str | None = "https://kyfw.12306.cn/otn/leftTicket/init",
) -> ClockSample | None:
    """采集最多 3 次 NTP 样本取中位数；若 UDP/123 全失败则回退 HTTP Date 头，仍失败由调用方沿用系统时间。"""
    target_samples = max(1, int(samples))
    result = Queue(maxsize=1)

    def collect():
        collected: list[ClockSample] = []
        for server in _TIME_SERVERS:
            while len(collected) < target_samples:
                try:
                    sample = _sample_clock(server)
                except (OSError, StopIteration):
                    break
                if sample is None:
                    break
                collected.append(sample)
            if len(collected) >= target_samples:
                break
        if collected:
            result.put(_pick_median_sample(collected))
            return
        if fallback_url:
            http_sample = _sample_http_date(fallback_url)
            if http_sample is not None:
                result.put(http_sample)
                return
        result.put(None)

    try:
        Thread(target=collect, name="sale-clock-sync", daemon=True).start()
        return result.get(timeout=1.2)
    except (Empty, RuntimeError):
        return None


def compute_pre_query_lead(node_pool: QueryNodePool | None) -> float:
    """按实测温连接 RTT/2 计算安全提前量（上限 60ms），让首包尽量在 T+0.000 到达 12306。"""
    if node_pool is None:
        return 0.0
    best = node_pool.fastest_node()
    if best is None or not (0.0 < best.rtt_ms <= 200.0):
        return 0.0
    return min(MAX_PRE_QUERY_LEAD_SECONDS, round((best.rtt_ms / 1000.0) / 2.0, 4))


def _warm_connection(session: requests.Session, url: str) -> None:
    # 只共用连接池，准备请求使用独立的会话，不读取购票会话的 cookies。
    started = time.perf_counter()
    with requests.Session() as probe:
        probe.trust_env = session.trust_env
        probe.verify = session.verify
        probe.proxies.update(session.proxies)
        for header_name in ("User-Agent", "Accept", "Accept-Language"):
            if header_name in session.headers:
                probe.headers[header_name] = session.headers[header_name]
        probe.mount(url, session.get_adapter(url))
        try:
            response = probe.head(url, timeout=(0.4, 0.4), allow_redirects=False)
            logging.info("[SALE_CONNECTION] 连接准备完成，HTTP=%d，耗时=%.1fms",
                         response.status_code, (time.perf_counter() - started) * 1000)
        except requests.RequestException as exc:
            logging.info("[SALE_CONNECTION] 连接准备未完成，原因=%s", type(exc).__name__)
        finally:
            probe.adapters.pop(url)  # 退出时不能关闭借来的连接池。


def prepare_connection(
    session: requests.Session,
    url: str,
    node_pool: QueryNodePool | None = None,
    remaining_seconds: float = WARMUP_LEAD_SECONDS,
) -> None:
    """首查无需等待准备请求完成；若启用分流查票池，优先测速并将主下单通道绑定到最快节点后再预热连接。"""
    deadline = time.monotonic() + remaining_seconds - MAX_PRE_QUERY_LEAD_SECONDS - 0.04
    if node_pool is not None:
        node_pool.start_warmup()

    def _prepare_main() -> None:
        if node_pool is not None and _can_direct_pin_session(session, url)[0]:
            budget = min(BOOKING_WARMUP_WAIT_SECONDS, max(0.0, deadline - time.monotonic()))
            if node_pool.wait_fastest(timeout=budget) is not None:
                node_pool.ensure_booking_node()
        _warm_connection(session, url)

    try:
        Thread(target=_prepare_main, name="sale-connection", daemon=True).start()
    except RuntimeError:
        logging.info("[SALE_CONNECTION] 未能启动连接准备")


def keepalive_connection(
    session: requests.Session,
    url: str,
    node_pool: QueryNodePool | None = None,
) -> None:
    """T-0.8s 轻量保活主通道及查票池热连接，确保 T-5s 预热的 TLS 会话在开售瞬间保持活跃。"""
    if node_pool is not None:
        node_pool.ensure_booking_node()
        node_pool.keepalive()
    if not isinstance(session, requests.Session):
        return
    try:
        Thread(target=_warm_connection, args=(session, url), name="sale-keepalive", daemon=True).start()
    except RuntimeError:
        pass


def _stock_for_log(value: str | None) -> str:
    if value in ("有", "无", "--", "*") or (isinstance(value, str) and len(value) <= 4 and value.isdecimal()):
        return value
    return "未提供" if not value else "其他状态"


def _target_tickets(tickets, from_code, to_code, trains, seat_keys):
    matches = {train: [] for train in trains}
    other_segments = set()
    for ticket in tickets:
        train = ticket["station_train_code"].upper()
        if train not in matches:
            continue
        if ticket.get("from_station_telecode") != from_code or ticket.get("to_station_telecode") != to_code:
            other_segments.add(train)
            continue
        stock = ticket["seats"]
        matches[train].append({
            "可订标志": bool(ticket["can_buy"]),
            **{label: _stock_for_log(stock.get(key)) for label, key in seat_keys.items()},
        })
    return {train: rows or ("仅返回其他站段" if train in other_segments else "未返回车次")
            for train, rows in matches.items()}


def _query_via_node(
    client,
    clock,
    node_pool: QueryNodePool,
    node: QueryNode,
    from_code: str,
    to_code: str,
    requests_seen: list[dict],
    done: threading.Event | None = None,
) -> tuple[list, float] | None:
    parsed_init = urlsplit(node_pool.init_url)
    base = (f"{parsed_init.scheme}://{parsed_init.netloc}"
            if parsed_init.scheme and parsed_init.netloc else "https://kyfw.12306.cn")
    params = {
        "leftTicketDTO.train_date": client.cfg.train_date,
        "leftTicketDTO.from_station": from_code,
        "leftTicketDTO.to_station": to_code,
        "purpose_codes": getattr(client.cfg, "purpose_codes", "ADULT"),
    }
    for attempt in range(2):
        endpoint = node.endpoint
        event = {
            "接口": endpoint,
            "节点": node.ip,
            "发出": clock.now().isoformat(timespec="milliseconds"),
        }
        started = time.perf_counter()
        try:
            response = node.session.get(
                f"{base}/otn/leftTicket/{endpoint}",
                params=params,
                timeout=_NODE_QUERY_TIMEOUT,
            )
        except Exception as exc:
            event["耗时毫秒"] = round((time.perf_counter() - started) * 1000, 1)
            event["请求异常"] = type(exc).__name__
            requests_seen.append(event)
            return None
        request_ms = (time.perf_counter() - started) * 1000
        event["耗时毫秒"] = round(request_ms, 1)
        event["回包"] = clock.now().isoformat(timespec="milliseconds")
        event["HTTP"] = response.status_code
        requests_seen.append(event)
        if response.status_code != 200:
            return None
        try:
            payload = response.json()
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("status") is not True:
            destination = payload.get("c_url")
            if attempt == 0 and isinstance(destination, str) and _REDIRECT_PATTERN.fullmatch(destination):
                new_endpoint = destination.rsplit("/", 1)[-1]
                if new_endpoint != endpoint and not (done and done.is_set()):
                    node.endpoint = new_endpoint
                    continue
            return None
        data = payload.get("data")
        if (not isinstance(data, dict)
                or not isinstance(data.get("result"), list)
                or not isinstance(data.get("map", {}), dict)):
            return None
        parse_start = time.perf_counter()
        try:
            tickets = client._parse_tickets(data["result"], data.get("map") or {})
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            return None
        if not isinstance(tickets, list) or any(
            not isinstance(row, dict) or not row.get("station_train_code") for row in tickets
        ):
            return None
        if getattr(client.cfg, "perf_log", False):
            logging.info(
                "[PERF] 查票接口 %s(节点 %s): 请求 %.1fms，解析 %.1fms，结果 %s 条",
                endpoint,
                node.ip,
                request_ms,
                (time.perf_counter() - parse_start) * 1000,
                len(tickets),
            )
        return tickets, request_ms
    return None


def _hedge_delay_seconds(warm_ms: float) -> float:
    if not warm_ms or warm_ms <= 0:
        return 0.065
    return max(50.0, min(90.0, warm_ms * 1.4)) / 1000


def _hedged_query(client, clock, pool, nodes, from_code, to_code, requests_seen, round_number):
    """只竞速两条匿名查票连接。每路独立记时，迟到的回包不参与后续轮次或切换交易连接。"""
    primary, backup = nodes[:2]
    delay = _hedge_delay_seconds(primary.rtt_ms if primary.warm_measured else 0)
    ready = threading.Condition()
    started = []
    completed = {}
    decided = threading.Event()

    def run(node):
        events = []
        reply = None
        try:
            reply = _query_via_node(client, clock, pool, node, from_code, to_code, events, decided)
        except Exception as exc:
            events.append({"节点": node.ip, "请求异常": type(exc).__name__})
        finally:
            pool.release(node)
        with ready:
            late = decided.is_set()
            if not late:
                completed[node.ip] = (reply[0] if reply is not None else None, events)
                ready.notify()
        if late:
            logging.info("[SALE_QUERY] 第%d轮，迟到回包已忽略，请求=%s", round_number,
                         json.dumps(events, ensure_ascii=False, separators=(",", ":")))
        # 先交出有效结果，再更新耗时和磁盘缓存，避免写盘慢导致误发第二路。
        if reply is not None:
            pool.record_latency(node, reply[1])

    def launch(node):
        if not pool.reserve(node):
            return False
        try:
            Thread(target=run, args=(node,), name=f"sale-query-{node.ip}", daemon=True).start()
        except RuntimeError:
            pool.release(node)
            return False
        started.append(node)
        return True

    with ready:
        if not launch(primary):
            return None, 0
        ready.wait_for(lambda: bool(completed), timeout=delay)
        if not completed or completed[primary.ip][0] is None:
            launch(backup)
            ready.wait_for(lambda: len(completed) == len(started)
                           or any(rows is not None for rows, _ in completed.values()))
        decided.set()

    # 按发出顺序记录请求，按完成顺序选结果。空列表也是合法的查票结果。
    for node in started:
        if node.ip not in completed:
            requests_seen.append({"节点": node.ip, "接口": node.endpoint, "状态": "等待回包"})
            continue
        rows, events = completed[node.ip]
        requests_seen.extend(events)
        if rows is None:
            logging.warning("[SALE_NODE] 分流节点 %s 查票异常，淘汰本节点", node.ip)
            pool.retire(node)
    winner = next((rows for rows, _ in completed.values() if rows is not None), None)
    return winner, len(started)


def record_queries(client, clock, seat_specs, node_pool: QueryNodePool | None = None) -> None:
    """复用上游解析好的车票列表，支持多节点分流查票并记录每轮耗时与余票状态。"""
    query_tickets = client.query_tickets
    trains = client.cfg.preferred_trains
    seat_keys = {label: seat_specs[label].stock_key for label in client.cfg.seat_types}
    round_number = 0

    def observed_query(from_code, to_code):
        nonlocal round_number
        round_number += 1
        requests_seen = []
        tickets = None
        try:
            if node_pool is not None and callable(getattr(client, "_parse_tickets", None)):
                target = getattr(clock, "target_start", None)
                burst = False
                if target is not None:
                    elapsed = (clock.now() - target).total_seconds()
                    burst = -MAX_PRE_QUERY_LEAD_SECONDS - 0.04 <= elapsed <= SALE_BURST_WINDOW_SECONDS
                    node_pool.ensure_booking_node()
                nodes = node_pool.next_nodes(burst=burst)
                if burst and len(nodes) >= 2:
                    tickets, used = _hedged_query(
                        client, clock, node_pool, nodes, from_code, to_code, requests_seen, round_number
                    )
                    if tickets is not None:
                        return tickets
                    nodes = nodes[used:]
                for node in nodes:
                    if not node_pool.reserve(node):
                        continue
                    try:
                        reply = _query_via_node(
                            client, clock, node_pool, node, from_code, to_code, requests_seen
                        )
                    finally:
                        node_pool.release(node)
                    if reply is not None:
                        tickets, request_ms = reply
                        node_pool.record_latency(node, request_ms)
                        return tickets
                    logging.warning("[SALE_NODE] 分流节点 %s 查票异常，立即切换下一节点", node.ip)
                    node_pool.retire(node)

            send = client.session.send

            def measure(request, **kwargs):
                path = urlsplit(request.url).path
                if path not in _QUERY_PATHS:
                    return send(request, **kwargs)
                event = {"接口": path.rsplit("/", 1)[-1], "发出": clock.now().isoformat(timespec="milliseconds")}
                started = time.perf_counter()
                try:
                    response = send(request, **kwargs)
                except Exception as exc:
                    event["耗时毫秒"] = round((time.perf_counter() - started) * 1000, 1)
                    event["请求异常"] = type(exc).__name__
                    raise
                else:
                    event["耗时毫秒"] = round((time.perf_counter() - started) * 1000, 1)
                    event["回包"] = clock.now().isoformat(timespec="milliseconds")
                    event["HTTP"] = response.status_code
                    return response
                finally:
                    requests_seen.append(event)

            client.session.send = measure
            try:
                tickets = query_tickets(from_code, to_code)
                return tickets
            finally:
                client.session.send = send
        finally:
            targets = ("查询中断" if tickets is None
                       else _target_tickets(tickets, from_code, to_code, trains, seat_keys))
            logging.info("[SALE_QUERY] 第%d轮，请求=%s，目标车次=%s", round_number,
                         json.dumps(requests_seen, ensure_ascii=False, separators=(",", ":")),
                         json.dumps(targets, ensure_ascii=False, separators=(",", ":")))

    client.query_tickets = observed_query
