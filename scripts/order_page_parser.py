"""Read order-page object literals as data, without executing JavaScript."""

import json
import re
from typing import Any, Dict

import json5


class OrderPageParseError(ValueError):
    """The confirmation page did not contain a readable data object."""


class _DuplicateKeyError(ValueError):
    """Raised when an object literal contains duplicate property keys."""


# Keep strings and comments untouched before considering bare undefined values.
_TOKENS = re.compile(
    r'''"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|'''
    r'''//[^\r\n\u2028\u2029]*|/\*[\s\S]*?\*/|'''
    r'''(?P<undefined>(?<![\w$\\\u200c\u200d])undefined(?![\w$\\\u200c\u200d]))'''
)
_KEY_SUFFIX = re.compile(
    r"\s*(?:(?://[^\r\n\u2028\u2029]*(?:[\r\n\u2028\u2029]|$)|/\*[\s\S]*?\*/)\s*)*:"
)
_JS_LEXER = re.compile(
    r'(?P<dq>"(?:\\[\s\S]|[^"\\])*")'
    r"|(?P<sq>'(?:\\[\s\S]|[^'\\])*')"
    r"|(?P<cmt>//[^\r\n\u2028\u2029]*|/\*[\s\S]*?\*/)"
    r"|(?P<ws>\s+)"
    r"|(?P<id>[A-Za-z_$\u200c\u200d][\w$\u200c\u200d]*)"
    r"|(?P<punct>[{}\[\]:,])"
    r"|(?P<other>[^\s{}\[\]:,\"'/]+|/)"
    r'|(?P<bad>["\'])'
)
_SQ_ESCAPES = re.compile(r'\\(?:x([0-9a-fA-F]{2})|([\r\n\u2028\u2029])|([\s\S]))|(")')
_DQ_ESCAPES = re.compile(r'\\(?:x([0-9a-fA-F]{2})|([\r\n\u2028\u2029])|([\s\S]))')
_VALID_JSON_ESCAPES = frozenset({'"', "\\", "/", "b", "f", "n", "r", "t", "u"})


def _replace_undefined(text: str) -> str:
    def replace(match: re.Match) -> str:
        if match.group("undefined") and not _KEY_SUFFIX.match(text, match.end()):
            return "null"
        return match.group(0)

    return _TOKENS.sub(replace, text)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError("重复字段")
        result[key] = value
    return result


def _reject_constant(value: str):
    raise ValueError(f"不支持的常量: {value}")


def _sq_to_dq(raw: str) -> str:
    def replace(match: re.Match) -> str:
        hx, nl, esc, dq = match.groups()
        if dq is not None:
            return r'\"'
        if hx is not None:
            return f"\\u00{hx}"
        if nl is not None:
            raise ValueError("多行续行需回退")
        if esc == "'":
            return "'"
        if esc in _VALID_JSON_ESCAPES:
            return "\\" + esc
        raise ValueError("非常规转义需回退")

    return '"' + _SQ_ESCAPES.sub(replace, raw[1:-1]) + '"'


def _dq_normalize(raw: str) -> str:
    def replace(match: re.Match) -> str:
        hx, nl, esc = match.groups()
        if hx is not None:
            return f"\\u00{hx}"
        if nl is not None:
            raise ValueError("多行续行需回退")
        if esc == "'":
            return "'"
        if esc in _VALID_JSON_ESCAPES:
            return "\\" + esc
        raise ValueError("非常规转义需回退")

    return '"' + _DQ_ESCAPES.sub(replace, raw[1:-1]) + '"'


def _js_literal_to_json(text: str) -> str:
    tokens = []
    cursor = 0
    for m in _JS_LEXER.finditer(text):
        if m.start() != cursor:
            raise ValueError("存在无法识别字符")
        cursor = m.end()
        kind = m.lastgroup
        if kind == "bad":
            raise ValueError("字符串未闭合")
        tokens.append((kind, m.group()))
    if cursor != len(text):
        raise ValueError("尾部存在无法识别字符")
    non_ws = [i for i, (kind, _) in enumerate(tokens) if kind not in ("ws", "cmt")]
    pos_by_index = {idx: pos for pos, idx in enumerate(non_ws)}
    total_non_ws = len(non_ws)
    out = []
    for i, (kind, val) in enumerate(tokens):
        if kind in ("ws", "cmt"):
            out.append(" ")
            continue
        pos = pos_by_index[i]
        prev_val = tokens[non_ws[pos - 1]][1] if pos > 0 else ""
        next_val = tokens[non_ws[pos + 1]][1] if pos + 1 < total_non_ws else ""
        if (kind == "punct" and val == ","
                and prev_val not in ("", "{", "[", ",", ":")
                and next_val in ("}", "]")):
            continue
        if kind == "sq":
            out.append(_sq_to_dq(val))
        elif kind == "dq":
            out.append(_dq_normalize(val))
        elif kind == "id":
            if prev_val in ("{", ",") and next_val == ":":
                out.append(f'"{val}"')
            elif val == "undefined" and next_val != ":":
                out.append("null")
            else:
                out.append(val)
        else:
            out.append(val)
    return "".join(out)


def parse_order_page_object(text: str) -> Dict[str, Any]:
    """Accept JSON and JSON5 object literals; expose no page contents on error."""
    try:
        if not isinstance(text, str):
            raise ValueError("数据类型错误")
        try:
            parsed = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
        except _DuplicateKeyError:
            raise
        except ValueError:
            try:
                converted = _js_literal_to_json(text)
                parsed = json.loads(converted, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
            except _DuplicateKeyError:
                raise
            except ValueError:
                parsed = json5.loads(_replace_undefined(text), allow_duplicate_keys=False)
        if not isinstance(parsed, dict):
            raise ValueError("不是数据对象")
        return parsed
    except (ValueError, TypeError, RecursionError):
        raise OrderPageParseError("无法读取订单确认页数据") from None
