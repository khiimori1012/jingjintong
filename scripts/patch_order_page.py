"""Apply the order-page reader fix to the downloaded FairTicket helpers."""

import sys
from pathlib import Path


OLD_PARSER = '''def _parse_js_object(text: str) -> Dict[str, Any]:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        cleaned = re.sub(r"([,{]\\s*)([A-Za-z_]\\w*)(\\s*:)", r'\\1"\\2"\\3', text)
        cleaned = cleaned.replace("'", '"').replace("undefined", "null")
        return json.loads(cleaned)
'''
NEW_PARSER = '''def _parse_js_object(text: str) -> Dict[str, Any]:
    from .order_page_parser import parse_order_page_object

    return parse_order_page_object(text)
'''


def patch_helpers(path: Path) -> bool:
    source = path.read_text(encoding="utf-8")
    old_count = source.count(OLD_PARSER)
    new_count = source.count(NEW_PARSER)
    if old_count == 1 and new_count == 0:
        updated = source.replace(OLD_PARSER, NEW_PARSER, 1)
    elif old_count == 0 and new_count == 1:
        updated = source
    else:
        raise RuntimeError("上游 helpers.py 已变化，无法安全应用订单确认页修补")

    companion_source = Path(__file__).with_name("order_page_parser.py").read_text(encoding="utf-8")
    companion_path = path.with_name("order_page_parser.py")
    companion_changed = (
        not companion_path.exists()
        or companion_path.read_text(encoding="utf-8") != companion_source
    )
    if companion_changed:
        companion_path.write_text(companion_source, encoding="utf-8")
    if updated != source:
        path.write_text(updated, encoding="utf-8")
    return updated != source or companion_changed


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/app/12306FairTicket/ticket_app/helpers.py")
    print("订单确认页修补：已应用" if patch_helpers(target) else "订单确认页修补：已存在")
