"""查询某日某 OD 的可买车次列表。默认仅返回高铁/城际/动车组（C/G/D/T/K/X，per-user）。"""
from __future__ import annotations

import sys

from . import config as cfg
from . import login_service

sys.path.insert(0, str(cfg.FAIRTICKET_DIR))

ALLOWED_PREFIXES = cfg.EMU_TRAIN_PREFIXES


def _stations_map(user_id: str) -> dict[str, str]:
    return login_service.load_station_codes(user_id)


def list_trains(user_id: str, from_station: str, to_station: str, train_date: str, *, all_trains: bool = False) -> dict:
    sm = _stations_map(user_id)
    fc = sm.get(from_station)
    tc = sm.get(to_station)
    if not fc:
        raise RuntimeError(f"未知车站: {from_station}")
    if not tc:
        raise RuntimeError(f"未知车站: {to_station}")

    with login_service.authed_session(user_id) as client:
        # 在锁内修改 cfg 是安全的——同一 user 的 12306 调用都走这把锁。
        client.cfg.train_date = train_date
        if not login_service.check_session_with_recovery(client, user_id):
            login_service.mark_business_failed(user_id, "train_query: check_session=False")
            raise RuntimeError("登录已失效，请重新扫码")
        tickets = client.query_tickets(fc, tc)

    out: list[dict] = []
    seen = set()
    skipped = 0
    for t in tickets:
        train_no = (t.get("station_train_code") or "").upper()
        if not all_trains and not train_no.startswith(ALLOWED_PREFIXES):
            continue
        from_st = t.get("from_station") or ""
        to_st = t.get("to_station") or ""
        if from_st != from_station or to_st != to_station:
            skipped += 1
            continue
        start_time = t.get("start_time")
        arrive_time = t.get("arrive_time")
        if not start_time or not arrive_time:
            skipped += 1
            continue

        key = (train_no, from_st, to_st)
        if key in seen:
            continue
        seen.add(key)

        out.append(
            {
                "train_no": train_no,
                "from_station": from_st,
                "to_station": to_st,
                "from_time": start_time,
                "to_time": arrive_time,
                "duration": t.get("duration"),
            }
        )
    out.sort(key=lambda x: x["from_time"] or "")
    return {"trains": out, "total": len(out), "skipped": skipped}
