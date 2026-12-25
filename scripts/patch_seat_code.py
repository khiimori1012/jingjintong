"""Apply the standing-ticket seat-code fix for 2026 EMU train prefixes."""
from __future__ import annotations

import sys
from pathlib import Path


OLD_FUNC = '''def _resolve_submit_seat_code(seat_label: str, ticket: Dict[str, Any]) -> str:
    if seat_label != "无座":
        return SEAT_SPECS[seat_label].submit_code
    train_code = ticket["station_train_code"].upper()
    return "O" if train_code.startswith(("G", "D", "C")) else "1"
'''

NEW_FUNC = '''def _resolve_submit_seat_code(seat_label: str, ticket: Dict[str, Any]) -> str:
    if seat_label != "无座":
        return SEAT_SPECS[seat_label].submit_code
    seats = ticket.get("seats") if isinstance(ticket, dict) else None
    if isinstance(seats, dict):
        has_edz = seats.get("edz") not in (None, "", "--")
        has_yz = seats.get("yz") not in (None, "", "--")
        if has_edz and not has_yz:
            return "O"
        if has_yz and not has_edz:
            return "1"
    train_code = str(ticket.get("station_train_code") or "").upper()
    return "O" if train_code.startswith(("C", "G", "D", "T", "K", "X")) else "1"
'''


def patch_helpers(path: Path) -> bool:
    source = path.read_text(encoding="utf-8")
    old_count = source.count(OLD_FUNC)
    new_count = source.count(NEW_FUNC)
    if old_count == 1 and new_count == 0:
        updated = source.replace(OLD_FUNC, NEW_FUNC, 1)
    elif old_count == 0 and new_count == 1:
        return False
    else:
        raise RuntimeError("上游 helpers.py 已变化，无法安全应用无座席别编码修补")

    path.write_text(updated, encoding="utf-8")
    return True


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/app/12306FairTicket/ticket_app/helpers.py")
    print("无座席别编码修补：已应用" if patch_helpers(target) else "无座席别编码修补：已存在")
