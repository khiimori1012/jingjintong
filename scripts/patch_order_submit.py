"""区分确认页读取失败与最终提交后的未知结果，避免重复下单。"""

import sys
from pathlib import Path


PATCHES = (
    (
        "from .client import RailwayClient\n",
        "from .client import RailwayClient\n"
        "from .order_page_parser import OrderPageParseError\n",
    ),
    (
        '        except AppError as exc:\n'
        '            logging.warning("初始化确认订单页失败: %s", exc)\n',
        '        except OrderPageParseError:\n'
        '            raise AppError("[ORDER_PAGE_PARSE_FAILED] 确认订单页内容无法读取") from None\n'
        '        except AppError as exc:\n'
        '            logging.warning("初始化确认订单页失败: %s", exc)\n',
    ),
    (
        '        ok, message = self.client.confirm_single_for_queue(passengers, ticket_info, left_ticket, token)\n',
        '        logging.info("[FINAL_CONFIRM_STARTED] 开始最终确认购票")\n'
        '        ok, message = self.client.confirm_single_for_queue(passengers, ticket_info, left_ticket, token)\n',
    ),
    (
        '        logging.warning("出票等待超时，请手动到 12306 订单中心确认")\n'
        '        return False\n',
        '        raise AppError("[ORDER_RESULT_UNCERTAIN] 出票等待超时，请到 12306 核实订单")\n',
    ),
)


CLIENT_OLD = '''        payload = response.json()
        if payload.get("status") and payload.get("data", {}).get("submitStatus"):
            return True, "OK"
        return False, _message_from_payload(payload)

    def query_order_wait_time'''
CLIENT_NEW = '''        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict):
            data = payload.get("data")
            if payload.get("status") is True and isinstance(data, dict):
                if data.get("submitStatus") is True:
                    return True, "OK"
                if data.get("submitStatus") is False:
                    return False, _message_from_payload(payload)
            if payload.get("status") is False:
                return False, _message_from_payload(payload)
        raise AppError("[ORDER_RESULT_UNCERTAIN] 最终确认返回信息不完整，请到 12306 核实订单")

    def query_order_wait_time'''


GUARD_PATCHES = (
    ("import time\n", "import time\nimport requests\n"),
    (
        '        candidates: List[Dict[str, Any]] = []\n',
        '        from_code = self.stations.code(self.cfg.from_station)\n'
        '        to_code = self.stations.code(self.cfg.to_station)\n'
        '        candidates: List[Dict[str, Any]] = []\n',
    ),
    (
        '        for ticket in sorted(tickets, key=sort_key):\n',
        '        passenger_count = len(getattr(self.cfg, "passenger_names", None) or [])\n'
        '        for ticket in sorted(tickets, key=sort_key):\n'
        '            if (ticket.get("from_station_telecode") != from_code\n'
        '                    or ticket.get("to_station_telecode") != to_code):\n'
        '                continue\n',
    ),
    (
        '                if not _stock_available(stock):\n'
        '                    continue\n',
        '                if not _stock_available(stock):\n'
        '                    continue\n'
        '                stock_text = str(stock or "").strip()\n'
        '                if passenger_count > 1 and stock_text.isdigit() and int(stock_text) < passenger_count:\n'
        '                    continue\n',
    ),
    (
        '    def _book_ticket(self, candidate: Dict[str, Any], prepared_passengers: Dict[str, PreparedPassengerSet]) -> bool:\n',
        '''    def _order_wait_sleep_seconds(self, attempt: int) -> float:
        cap = max(0.35, float(self.cfg.order_wait_interval_seconds))
        if attempt < 2:
            return min(0.35, cap)
        if attempt < 4:
            return min(0.5, cap)
        if attempt < 6:
            return min(1.0, cap)
        return cap

    def _book_ticket(self, candidate: Dict[str, Any], prepared_passengers: Dict[str, PreparedPassengerSet]) -> bool:
        if getattr(self, "_final_confirmation_pending", False):
            raise AppError("[ORDER_RESULT_UNCERTAIN] 前次购票结果未确认，请到 12306 核实订单")
        for attempt in range(3):
            try:
                return self._book_ticket_once(candidate, prepared_passengers)
            except (requests.RequestException, ValueError) as exc:
                if getattr(self, "_final_confirmation_pending", False):
                    raise AppError("[ORDER_RESULT_UNCERTAIN] 最终确认后网络或回复异常，请到 12306 核实订单") from None
                logging.warning("[ORDER_PRECONFIRM_RETRY] 最终确认前请求异常，第 %s/3 次，类型=%s", attempt + 1, type(exc).__name__)
                if attempt == 2:
                    raise AppError("[ORDER_PRECONFIRM_FAILED] 最终确认前连续三次请求异常，先核实订单再尝试候补") from None
                time.sleep(0.15 * (attempt + 1))
        return False

    def _book_ticket_once(self, candidate: Dict[str, Any], prepared_passengers: Dict[str, PreparedPassengerSet]) -> bool:
''',
    ),
    (
        '        for _ in range(self.cfg.order_wait_attempts):\n',
        '        for wait_attempt in range(self.cfg.order_wait_attempts):\n',
    ),
    (
        '                logging.warning("查询出票结果失败: %s", message)\n'
        '                time.sleep(self.cfg.order_wait_interval_seconds)\n',
        '                logging.warning("查询出票结果失败: %s", message)\n'
        '                time.sleep(self._order_wait_sleep_seconds(wait_attempt))\n',
    ),
    (
        '            elif wait_time is not None:\n'
        '                logging.info("排队中，预计等待 %s 秒", wait_time)\n'
        '            time.sleep(self.cfg.order_wait_interval_seconds)\n',
        '            elif wait_time is not None:\n'
        '                logging.info("排队中，预计等待 %s 秒", wait_time)\n'
        '            time.sleep(self._order_wait_sleep_seconds(wait_attempt))\n',
    ),
    (
        '        logging.info("[FINAL_CONFIRM_STARTED] 开始最终确认购票")\n',
        '        self._final_confirmation_pending = True\n'
        '        logging.info("[FINAL_CONFIRM_STARTED] 开始最终确认购票")\n',
    ),
    (
        '            logging.warning("确认排队失败: %s", message)\n',
        '            self._final_confirmation_pending = False\n'
        '            logging.info("[FINAL_CONFIRM_REJECTED] 12306 已明确拒绝本次购票")\n'
        '            logging.warning("确认排队失败: %s", message)\n',
    ),
    (
        '                    logging.warning("出票失败，放弃当前候选票: %s", message)\n',
        '                    self._final_confirmation_pending = False\n'
        '                    logging.info("[FINAL_CONFIRM_REJECTED] 12306 已确认本次出票失败")\n'
        '                    logging.warning("出票失败，放弃当前候选票: %s", message)\n',
    ),
    (
        '                logging.warning("出票失败，放弃当前候选票: %s", message or f"waitTime={wait_time}")\n',
        '                self._final_confirmation_pending = False\n'
        '                logging.info("[FINAL_CONFIRM_REJECTED] 12306 已确认本次出票失败")\n'
        '                logging.warning("出票失败，放弃当前候选票: %s", message or f"waitTime={wait_time}")\n',
    ),
)

CHECK_OLD = '''        payload = response.json()
        if payload.get("status") and payload.get("data", {}).get("submitStatus"):
            return True, "OK"
        return False, _message_from_payload(payload)

    def get_queue_count'''
CHECK_NEW = '''        try:
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("订单校验格式异常")
            data = payload.get("data")
            if payload.get("status") is True and isinstance(data, dict):
                if data.get("submitStatus") is True:
                    return True, "OK"
                if data.get("submitStatus") is False:
                    return False, _message_from_payload(payload)
            if payload.get("status") is False:
                return False, _message_from_payload(payload)
            raise ValueError("订单校验结果不完整")
        except (requests.RequestException, ValueError):
            logging.warning("订单校验回复异常：HTTP=%s，类型=%s，字节数=%s",
                            getattr(response, "status_code", None),
                            getattr(response, "headers", {}).get("Content-Type"),
                            len(getattr(response, "content", b"")))
            raise ValueError("订单校验回复无法读取") from None

    def get_queue_count'''


CLIENT_TIMEOUT_PATCHES = (
    (
        '    def submit_order_request(self, ticket: Dict[str, Any]) -> Tuple[bool, str]:\n',
        '    def _step_timeout(self, *, is_confirm: bool = False) -> Tuple[float, float]:\n'
        '        read_s = float(self.cfg.request_timeout_seconds)\n'
        '        if is_confirm:\n'
        '            return (min(2.5, read_s), max(10.0, read_s))\n'
        '        return (min(1.5, read_s), min(3.5, read_s))\n\n'
        '    def submit_order_request(self, ticket: Dict[str, Any]) -> Tuple[bool, str]:\n',
    ),
    (
        '        response = self.session.post(\n'
        '            f"{BASE_URL}/otn/leftTicket/submitOrderRequest",\n'
        '            data=data,\n'
        '            timeout=self.cfg.request_timeout_seconds,\n'
        '        )\n',
        '        response = self.session.post(\n'
        '            f"{BASE_URL}/otn/leftTicket/submitOrderRequest",\n'
        '            data=data,\n'
        '            timeout=self._step_timeout(),\n'
        '        )\n',
    ),
    (
        '        response = self.session.post(\n'
        '            f"{BASE_URL}/otn/confirmPassenger/initDc",\n'
        '            data={"_json_att": ""},\n'
        '            timeout=self.cfg.request_timeout_seconds,\n'
        '        )\n',
        '        response = self.session.post(\n'
        '            f"{BASE_URL}/otn/confirmPassenger/initDc",\n'
        '            data={"_json_att": ""},\n'
        '            timeout=self._step_timeout(),\n'
        '        )\n',
    ),
    (
        '        response = self.session.post(\n'
        '            f"{BASE_URL}/otn/confirmPassenger/checkOrderInfo",\n'
        '            data=data,\n'
        '            timeout=self.cfg.request_timeout_seconds,\n'
        '        )\n',
        '        response = self.session.post(\n'
        '            f"{BASE_URL}/otn/confirmPassenger/checkOrderInfo",\n'
        '            data=data,\n'
        '            timeout=self._step_timeout(),\n'
        '        )\n',
    ),
    (
        '        response = self.session.post(\n'
        '            f"{BASE_URL}/otn/confirmPassenger/getQueueCount",\n'
        '            data=data,\n'
        '            timeout=self.cfg.request_timeout_seconds,\n'
        '        )\n',
        '        response = self.session.post(\n'
        '            f"{BASE_URL}/otn/confirmPassenger/getQueueCount",\n'
        '            data=data,\n'
        '            timeout=self._step_timeout(),\n'
        '        )\n',
    ),
    (
        '        response = self.session.post(\n'
        '            f"{BASE_URL}/otn/confirmPassenger/confirmSingleForQueue",\n'
        '            data=data,\n'
        '            timeout=self.cfg.request_timeout_seconds,\n'
        '        )\n',
        '        response = self.session.post(\n'
        '            f"{BASE_URL}/otn/confirmPassenger/confirmSingleForQueue",\n'
        '            data=data,\n'
        '            timeout=self._step_timeout(is_confirm=True),\n'
        '        )\n',
    ),
    (
        '        response = self.session.get(\n'
        '            f"{BASE_URL}/otn/confirmPassenger/queryOrderWaitTime",\n'
        '            params={\n'
        '                "random": int(time.time() * 1000),\n'
        '                "tourFlag": "dc",\n'
        '                "_json_att": "",\n'
        '                "REPEAT_SUBMIT_TOKEN": token,\n'
        '            },\n'
        '            timeout=self.cfg.request_timeout_seconds,\n'
        '        )\n',
        '        response = self.session.get(\n'
        '            f"{BASE_URL}/otn/confirmPassenger/queryOrderWaitTime",\n'
        '            params={\n'
        '                "random": int(time.time() * 1000),\n'
        '                "tourFlag": "dc",\n'
        '                "_json_att": "",\n'
        '                "REPEAT_SUBMIT_TOKEN": token,\n'
        '            },\n'
        '            timeout=self._step_timeout(),\n'
        '        )\n',
    ),
)


def _patched_source(source: str, patches: tuple) -> str:
    updated = source
    for old, new in patches:
        # 新内容包含旧内容，须先判断是否已经修补。
        if updated.count(new) == 1:
            if updated.count(old) == new.count(old):
                continue
            raise RuntimeError("上游购票代码出现额外旧分支，无法安全应用订单提交修补")
        if updated.count(old) != 1:
            raise RuntimeError("上游购票代码已变化，无法安全应用订单提交修补")
        updated = updated.replace(old, new, 1)
    return updated


def patch_runner(path: Path) -> bool:
    client_path = path.with_name("client.py")
    source = path.read_text(encoding="utf-8")
    client_source = client_path.read_text(encoding="utf-8")
    updated = _patched_source(source, PATCHES)
    updated = _patched_source(updated, GUARD_PATCHES)
    client_updated = _patched_source(client_source, ((CLIENT_OLD, CLIENT_NEW),))
    client_updated = _patched_source(client_updated, ((CHECK_OLD, CHECK_NEW),))
    client_updated = _patched_source(client_updated, CLIENT_TIMEOUT_PATCHES)
    # 两个文件都通过检查后才写入，避免上游变化时留下半套修补。
    if updated != source:
        path.write_text(updated, encoding="utf-8")
    if client_updated != client_source:
        client_path.write_text(client_updated, encoding="utf-8")
    return updated != source or client_updated != client_source


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/app/12306FairTicket/ticket_app/runner.py")
    print("订单提交修补：已应用" if patch_runner(target) else "订单提交修补：已存在")
