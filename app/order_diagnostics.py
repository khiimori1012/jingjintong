"""观察已有购票请求，不追加请求；仅记录经过筛选和隐去私密内容的诊断。"""
from contextlib import contextmanager
from http.cookies import SimpleCookie
import json
import logging
import re
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4


_STEPS = {
    "/otn/leftTicket/submitOrderRequest", "/otn/confirmPassenger/initDc",
    "/otn/confirmPassenger/checkOrderInfo", "/otn/confirmPassenger/getQueueCount",
    "/otn/confirmPassenger/confirmSingleForQueue", "/otn/confirmPassenger/queryOrderWaitTime",
    "/otn/confirmPassenger/resultOrderForDcQueue",
}
_FLAGS = ("submitStatus", "ifShowPassCode", "ifShowPassCodeTime", "isRelogin",
          "canChooseSeats", "canChooseBeds", "choose_Seats", "checkSeatNum", "isAsync",
          "op_1", "op_2", "count", "countT", "waitTime", "waitCount", "queryOrderWaitTimeStatus", "errorcode")
_PRIVATE = ("REPEAT_SUBMIT_TOKEN", "secretStr", "leftTicketStr", "leftTicket", "key_check_isChange",
            "passenger_name", "passenger_id_no", "mobile_no", "allEncStr", "allEncstr", "email",
            "encryptedData", "sessionId", "sig", "randCode")


def _login_cookie(header):
    cookies = SimpleCookie()
    try:
        cookies.load(header or "")
        return cookies["JSESSIONID"].value if "JSESSIONID" in cookies else None
    except Exception:
        return None


class OrderDiagnostics:
    def __init__(self, client):
        self.client = client
        self.run_id = uuid4().hex[:12]
        self.attempt_no = 0
        self.page_token = None
        self.page_cookie = None
        self.last_step = None
        self.result = None
        self.active = False
        self.private = set(client.cfg.passenger_names)
        self.original_send = client.session.send

    def _capture(self, request):
        body = request.body or ""
        if isinstance(body, bytes):
            body = body.decode("utf-8", errors="replace")
        form = parse_qs(body, keep_blank_values=True) if isinstance(body, str) else {}
        form.update(parse_qs(urlsplit(request.url).query, keep_blank_values=True))
        for key in _PRIVATE:
            self.private.update(v for v in form.get(key, []) if v)
        for key in ("passengerTicketStr", "oldPassengerStr"):
            for value in form.get(key, []):
                self.private.add(value)
                self.private.update(v for v in re.split(r"[,_]", value) if len(v) >= 2)
        self.private.update(c.value for c in self.client.session.cookies if c.value)
        return form

    def safe(self, value):
        secrets = sorted(self.private, key=len, reverse=True)
        def scrub(item):
            if isinstance(item, str):
                for secret in secrets:
                    if secret:
                        item = item.replace(secret, "[隐去]")
                item = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[隐去邮箱]", item)
                return re.sub(r"[A-Za-z0-9_+/%=-]{20,}|\d{8,}[Xx]?", "[隐去编号]", item)
            if isinstance(item, dict):
                return {scrub(str(key)): scrub(val) for key, val in item.items()}
            if isinstance(item, (list, tuple)):
                return [scrub(val) for val in item]
            return item if item is None or isinstance(item, (bool, int, float)) else "[无法读取]"
        return json.dumps(scrub(value), ensure_ascii=False)[:1600]

    def send(self, request, **kwargs):
        path = urlsplit(request.url).path
        tracked = path in _STEPS
        if tracked:
            self.last_step = path.rsplit("/", 1)[-1]
            request._train_diag_started = time.perf_counter()
            logging.info("[ORDER_REQUEST] 任务=%s，下单=%s，步骤=%s", self.run_id, self.attempt_no, self.last_step)
        elif self.active and path in ("/otn/queryOrder/init", "/otn/queryOrder/queryMyOrder"):
            logging.error("[ORDER_CONTEXT_QUERY] 任务=%s，下单=%s，提交过程中出现历史订单查询=%s",
                          self.run_id, self.attempt_no, path.rsplit("/", 1)[-1])
        try:
            return self.original_send(request, **kwargs)
        except Exception as exc:
            if tracked:
                logging.warning("[ORDER_NETWORK_ERROR] 任务=%s，下单=%s，步骤=%s，异常类型=%s，耗时=%.1fms",
                                self.run_id, self.attempt_no, self.last_step, type(exc).__name__,
                                (time.perf_counter() - request._train_diag_started) * 1000)
            raise

    def observe(self, response, *args, **kwargs):
        try:
            path = urlsplit(response.url).path
            if path not in _STEPS and not path.endswith("/getPassengerDTOs"):
                return response
            form = self._capture(response.request)
            self.private.update(c.value for c in response.cookies if c.value)
            if path.endswith("/initDc"):
                match = re.search(r"globalRepeatSubmitToken\s*=\s*'([^']+)'", response.text)
                self.page_token = match.group(1) if match else None
                if self.page_token:
                    self.private.add(self.page_token)
                self.page_cookie = _login_cookie(response.request.headers.get("Cookie"))
                for cookie in response.cookies:
                    if cookie.name == "JSESSIONID":
                        self.page_cookie = cookie.value
                logging.info("[ORDER_PAGE] 任务=%s，下单=%s，HTTP=%s，已取得购票凭证=%s",
                             self.run_id, self.attempt_no, response.status_code, bool(self.page_token))
                payload = {}
            else:
                try:
                    payload = response.json()
                except ValueError:
                    logging.warning("[ORDER_REPLY_UNREADABLE] 任务=%s，下单=%s，步骤=%s，HTTP=%s，回复类型=%s，长度=%s",
                                    self.run_id, self.attempt_no, path.rsplit("/", 1)[-1], response.status_code,
                                    self.safe(response.headers.get("Content-Type", "未知")), len(response.content))
                    return response
            if not isinstance(payload, dict):
                logging.warning("[ORDER_REPLY_UNREADABLE] 任务=%s，下单=%s，步骤=%s，HTTP=%s，回复不是对象",
                                self.run_id, self.attempt_no, path.rsplit("/", 1)[-1], response.status_code)
                return response
            data = payload.get("data")
            data = data if isinstance(data, dict) else {}
            if path.endswith("/getPassengerDTOs"):
                for passenger in data.get("normal_passengers") or []:
                    if isinstance(passenger, dict):
                        self.private.update(str(passenger[k]) for k in _PRIVATE if passenger.get(k))
                return response
            new_token = payload.get("repeatSubmitToken")
            if isinstance(new_token, str) and new_token:
                self.private.add(new_token)
            reasons = {key: payload[key] for key in ("messages", "validateMessages") if payload.get(key)}
            reasons.update({key: data[key] for key in ("errMsg", "msg") if data.get(key)})
            flags = {key: data[key] for key in _FLAGS if isinstance(data.get(key), (bool, int, str))}
            flags.update(返回新购票凭证=bool(new_token), 返回订单号=bool(data.get("orderId")),
                         返回登录会话="JSESSIONID" in response.cookies)
            flags["新购票凭证与确认页一致"] = new_token == self.page_token if new_token and self.page_token else None
            sent_cookie = _login_cookie(response.request.headers.get("Cookie"))
            flags["登录会话与确认页一致"] = sent_cookie == self.page_cookie if self.page_cookie else None
            started = getattr(response.request, "_train_diag_started", None)
            elapsed = ((time.perf_counter() - started) * 1000 if isinstance(started, (int, float))
                       else response.elapsed.total_seconds() * 1000)
            status = payload.get("status") if isinstance(payload.get("status"), bool) else None
            submit = data.get("submitStatus") if isinstance(data.get("submitStatus"), bool) else None
            level = logging.WARNING if status is False or submit is False else logging.INFO
            logging.log(level,
                        "[ORDER_REPLY] 任务=%s，下单=%s，步骤=%s，HTTP=%s，耗时=%.1fms，status=%s，submitStatus=%s，"
                        "要求验证码=%s，允许选座=%s，购票凭证与确认页一致=%s，其他结果=%s，具体原因=%s",
                        self.run_id, self.attempt_no, path.rsplit("/", 1)[-1], response.status_code, elapsed, status, submit,
                        data.get("ifShowPassCode") if data.get("ifShowPassCode") in ("Y", "N") else None,
                        data.get("canChooseSeats") if data.get("canChooseSeats") in ("Y", "N") else None,
                        bool(self.page_token) and form.get("REPEAT_SUBMIT_TOKEN") == [self.page_token],
                        self.safe(flags), self.safe(reasons) if reasons else "未提供")
            if path.endswith("/confirmSingleForQueue") and (status is False or submit is False) and not reasons:
                logging.warning("[ORDER_REJECT_NO_REASON] 任务=%s，下单=%s，12306 拒绝最终确认但未说明原因，不能据此认定余票不足",
                                self.run_id, self.attempt_no)
        except Exception as exc:
            logging.warning("购票诊断记录未完成：%s", type(exc).__name__)
        return response

    @contextmanager
    def attempt(self, candidate):
        self.attempt_no += 1
        self.active = True
        self.page_token = self.page_cookie = self.last_step = self.result = None
        started = time.perf_counter()
        ticket = candidate.get("ticket") or {}
        context = {key: ticket.get(key) for key in ("station_train_code", "date", "from_station", "to_station")}
        context.update(席别=candidate.get("seat_label"), 余票=candidate.get("stock"))
        logging.info("[ORDER_ATTEMPT_START] 任务=%s，下单=%s，目标=%s", self.run_id, self.attempt_no, self.safe(context))
        try:
            yield
        except Exception as exc:
            self.result = "结果待核实" if "[ORDER_RESULT_UNCERTAIN]" in str(exc) else "异常停止"
            raise
        finally:
            self.active = False
            logging.info("[ORDER_ATTEMPT_END] 任务=%s，下单=%s，结果=%s，最后步骤=%s，总耗时=%.1fms",
                         self.run_id, self.attempt_no, self.result or "未完成", self.last_step or "本地检查",
                         (time.perf_counter() - started) * 1000)


def install(client):
    current = getattr(client, "_order_diagnostics", None)
    if isinstance(current, OrderDiagnostics):
        return current
    diagnostics = OrderDiagnostics(client)
    client.session.hooks.setdefault("response", []).append(diagnostics.observe)
    client.session.send = diagnostics.send
    client.session._order_diagnostics_installed = True
    client._order_diagnostics = diagnostics
    choice = client.cfg.choose_seats
    choice_label = choice if re.fullmatch(r"[1-9A-F]{0,40}", choice) else "格式无法识别"
    logging.info("[ORDER_SETTINGS] 诊断版本=2，任务=%s，乘车人数=%s，选座内容=%s",
                 diagnostics.run_id, len(client.cfg.passenger_names), choice_label or "不指定")
    return diagnostics
