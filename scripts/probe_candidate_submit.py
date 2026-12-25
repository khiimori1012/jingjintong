"""一次性探测：12306 候补 submitOrderRequest 的端点 + payload 形态。

目的：摸清当前 12306 候补的真实 submit 接口路径和 secretList 格式，
让 [app/candidate_purchase.py](app/candidate_purchase.py) 用对的形态。

容器内运行：
    docker cp scripts train-grabber:/app/scripts
    docker compose exec train-grabber python -m scripts.probe_candidate_submit \
        --from 北京南 --to 滨海 --date 2026-05-15 --train C2595

会先 GET /lcquery/init 建上下文，再 query_tickets 拿 secret_str，最后挨个
端点 + payload 组合 POST 一次，**只 submitOrderRequest 这一步**——不会真正 confirmHB
占用名额。
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from app import config as cfg
from app import login_service, owner_store
from app.candidate_purchase import _select_seat_type_code

sys.path.insert(0, str(cfg.FAIRTICKET_DIR))
from ticket_app.configuration import BASE_URL  # noqa: E402

import urllib.parse


def _stations_map(user_id: str) -> dict[str, str]:
    return login_service.load_station_codes(user_id)


def _make_secret_lists(secret: str, seat: str, date: str) -> list[tuple[str, str]]:
    """已知 12306 候补 secretList 拼写形态，按可能性排序。"""
    raw = secret  # query_tickets 已经 unquote 过
    quoted = urllib.parse.quote(secret)
    return [
        ("a) raw + #seat|", f"{raw}#{seat}|"),
        ("b) quoted + #seat|", f"{quoted}#{seat}|"),
        ("c) raw + #seat#date|", f"{raw}#{seat}#{date}|"),
        ("d) quoted + #seat#date|", f"{quoted}#{seat}#{date}|"),
        ("e) raw + #seat#0|", f"{raw}#{seat}#0|"),
        ("f) quoted + #seat#0|", f"{quoted}#{seat}#0|"),
    ]


def _post(client, path, data, label):
    url = BASE_URL + path
    print(f"\n  -- {label}")
    print(f"     POST {url}")
    print(f"     BODY: {json.dumps(data, ensure_ascii=False)[:300]}")
    try:
        r = client.session.post(
            url, data=data,
            headers={"Referer": f"{BASE_URL}/lcquery/init"},
            timeout=client.cfg.request_timeout_seconds,
        )
        print(f"     HTTP {r.status_code}, len={len(r.text)}")
        if "json" in r.headers.get("Content-Type", "") or r.text.startswith("{"):
            try:
                payload = r.json()
                print(f"     PAYLOAD: {json.dumps(payload, ensure_ascii=False)[:600]}")
                return payload
            except Exception:
                print(f"     [non-json] {r.text[:300]}")
        else:
            print(f"     [non-json] {r.text[:300]}")
    except Exception as e:
        print(f"     ERROR: {e}")
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user-id", default="", help="目标 user_id，默认使用当前 Owner")
    ap.add_argument("--from", dest="frm", required=True)
    ap.add_argument("--to", required=True)
    ap.add_argument("--date", required=True, help="YYYY-MM-DD")
    ap.add_argument("--train", required=True, help="车次 e.g. C2595")
    ap.add_argument("--seat", default="二等座")
    args = ap.parse_args()

    uid = args.user_id or owner_store.get_owner_user_id()
    if not uid:
        print("未指定 --user-id 且系统尚无 Owner，请先扫码认领")
        return 1

    sm = _stations_map(uid)
    fc, tc = sm.get(args.frm), sm.get(args.to)
    if not fc or not tc:
        print(f"未知车站: {args.frm} / {args.to}")
        return 1

    with login_service.authed_session(uid) as client:
        if not client.check_session():
            print(f"用户 {uid} 未登录，先扫码")
            return 1

        # GET /lcquery/init 建上下文
        try:
            client.session.get(
                f"{BASE_URL}/lcquery/init",
                timeout=client.cfg.request_timeout_seconds,
            )
            print("[probe] GET /lcquery/init OK")
        except Exception as e:
            print(f"[probe] /lcquery/init warn: {e}")

        client.cfg.train_date = args.date
        tickets = client.query_tickets(fc, tc)
        print(f"[probe] query_tickets 返回 {len(tickets)} 条")
        target = None
        for t in tickets:
            if (t.get("station_train_code") or "").upper() == args.train.upper():
                target = t
                break
        if not target:
            print(f"未在余票里找到 {args.train}")
            return 1
        secret = target["secret_str"]
        seat_code = _select_seat_type_code([args.seat])
        print(f"[probe] 命中 {args.train}: secret={secret[:60]}... seat_code={seat_code}")

        # 路径候选（按可能性）
        paths = [
            "/otn/afterNate/submitOrderRequest",       # 老 path（项目当前用的）
            "/lcquery/submitOrderRequest",             # 新 lcquery path
            "/otn/leftTicket/submitOrderRequestForLcOrder",  # 偶见的另一种
        ]

        secret_lists = _make_secret_lists(secret, seat_code, args.date)

        for path in paths:
            print(f"\n========== {path} ==========")
            for label, sl in secret_lists:
                payload = _post(client, path, {
                    "secretList": sl, "_json_att": "",
                }, label)
                if not payload:
                    continue
                # 12306 接受的标志：data.flag == True 且 messages 为空 / status==True
                data = (payload.get("data") or {})
                if payload.get("status") and (data.get("flag") is True or data.get("flag") == "true"):
                    print(f"  >>> WIN: 这个组合被 12306 接受！path={path} list={label}")
                    return 0

    print("\n[probe] 没有任何组合被接受。检查 cookies 与上下文是否完整。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
