"""一次性探测：12306 候补订单查询接口。

目的：定位到正确的 endpoint + payload + 返回字段，便于在
order_history.py 里加 candidate-order 抓取逻辑。

容器内运行（scripts/ 不在镜像里，先 cp 进去）：
    docker cp scripts train-grabber:/app/scripts
    docker compose exec train-grabber python -m scripts.probe_candidate_orders [--user-id <uid>]

需要先扫码登录（cookies 在 runtime/users/<uid>/session.cookies）。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta

from app import login_service, owner_store

_BASE = "https://kyfw.12306.cn"

# 候选端点：从 web 抓包 + 历史项目里搜集，按可能性排序。
# 每项: (label, method, path, payload-builder)
_today = date.today()
_start = (_today - timedelta(days=30)).isoformat()
_end = (_today + timedelta(days=60)).isoformat()


def _payload_lcquery_my_orders():
    return {
        "queryStartDate": _start,
        "queryEndDate": _end,
        "queryType": "1",
        "pageIndex": "0",
        "pageSize": "20",
        "_json_att": "",
    }


def _payload_lcquery_simple():
    return {"_json_att": ""}


PROBES = [
    ("init lcquery (GET, 建立上下文)", "GET", "/lcquery/init", None),
    ("queryMyOrders (POST)", "POST", "/lcquery/queryMyOrders", _payload_lcquery_my_orders),
    ("listSimple (POST)", "POST", "/lcquery/listSimple", _payload_lcquery_simple),
    ("queryMyAfterNate (POST, 老接口)", "POST", "/otn/queryOrder/queryMyAfterNate",
     _payload_lcquery_my_orders),
    ("lcQueryMyAfterNate (POST, 老接口)", "POST", "/otn/lcQuery/lcQueryMyAfterNate",
     _payload_lcquery_my_orders),
]


def _fmt(payload) -> str:
    if payload is None:
        return "(no body)"
    try:
        return json.dumps(payload, ensure_ascii=False, indent=2)[:8000]
    except Exception:
        return repr(payload)[:8000]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user-id", default="", help="目标 user_id，默认使用当前 Owner")
    args = ap.parse_args()

    uid = args.user_id or owner_store.get_owner_user_id()
    if not uid:
        print("ERROR: 未指定 --user-id 且系统尚无 Owner，请先扫码认领")
        return 1

    with login_service.authed_session(uid) as client:
        if not client.check_session():
            print(f"ERROR: 用户 {uid} 未登录或 cookies 已失效，先在 UI 扫码再来")
            return 1
        print(f"[probe] user={uid} login ok, window {_start} ~ {_end}\n")

        # 先 GET 一下订单 init 让会话进入"订单查询"上下文，跟现有 order_history 一致
        try:
            client.session.get(f"{_BASE}/otn/queryOrder/init",
                               timeout=client.cfg.request_timeout_seconds)
        except Exception as e:
            print(f"[probe] /otn/queryOrder/init warn: {e}")

        headers = {"Referer": f"{_BASE}/otn/queryOrder/init"}

        for label, method, path, builder in PROBES:
            url = _BASE + path
            body = builder() if builder else None
            print(f"\n========== {label} ==========")
            print(f"{method} {url}")
            if body is not None:
                print(f"BODY: {_fmt(body)}")
            try:
                if method == "GET":
                    r = client.session.get(url, timeout=client.cfg.request_timeout_seconds,
                                           headers=headers)
                else:
                    r = client.session.post(url, data=body or {},
                                            timeout=client.cfg.request_timeout_seconds,
                                            headers=headers)
                print(f"HTTP {r.status_code}, len={len(r.text)}")
                ct = r.headers.get("Content-Type", "")
                if "json" in ct or r.text.startswith("{"):
                    try:
                        print(_fmt(r.json()))
                    except Exception:
                        print(r.text[:8000])
                else:
                    # 非 JSON（多半是被踢到登录页 HTML），只打头 500 字
                    print(f"[non-json] {r.text[:500]}")
            except Exception as e:
                print(f"ERROR: {e}")

    print("\n[probe] done. cookies saved.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
