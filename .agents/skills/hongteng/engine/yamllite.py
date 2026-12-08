"""YAML 子集的读取。引擎自己写出的记录一律是 JSON（JSON 是合法的 YAML）。

支持的写法：块映射、块序列、行内 { } 和 [ ]、单双引号字符串、数字、true/false/null、# 注释。
不支持：多行字符串（| 和 >）、锚点、别名、标签、复杂键。遇到不支持的写法直接报错，不猜。
"""
import json
import re

_WORD_MAP = {"true": True, "false": False, "null": None, "True": True, "False": False,
            "None": None, "TRUE": True, "FALSE": False, "NULL": None, "~": None}
_NUM = re.compile(r"-?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?\Z")
_KV = re.compile(r"([^:\s][^:]*?)\s*:(?:\s+(.*))?\Z", re.S)
_KV_HEAD = re.compile(r"[^:\s][^:]*?:(?:\s|$)")
# 块字符串的指示符：| 或 > 后面只跟缩进指示，例如 |、>2、|-。">= 8.0" 不算。
_BLOCK = re.compile(r"[|>][+-]?[1-9]?[+-]?\Z")


def _is_kv(s: str) -> bool:
    """「键: 值」或「键:」。键里不能有冒号，所以 http://x 这种值不会被当成键。"""
    return bool(_KV_HEAD.match(s))


def _skip_ws(s, i):
    while i < len(s) and s[i] in " \t\r\n":
        i += 1
    return i


def _flow_val(s, i):
    """解析行内的 [ ] 或 { }，元素可以是裸标量。返回（值，下一个下标）。"""
    i = _skip_ws(s, i)
    if i >= len(s):
        raise YamlError("行内结构没写完：" + s)
    ch = s[i]
    if ch not in "[{":
        return _flow_scalar(s, i)
    close = "]" if ch == "[" else "}"
    i, items = _skip_ws(s, i + 1), ([] if ch == "[" else {})
    if i < len(s) and s[i] == close:
        return items, i + 1
    while True:
        i = _skip_ws(s, i)
        v, i = _flow_val(s, i)
        if ch == "[":
            items.append(v)
        else:
            i = _skip_ws(s, i)
            if i >= len(s) or s[i] != ":":
                raise YamlError("行内映射缺冒号：" + s)
            v2, i = _flow_val(s, i + 1)
            items[v] = v2
        i = _skip_ws(s, i)
        if i < len(s) and s[i] == close:
            return items, i + 1
        if i >= len(s) or s[i] != ",":
            raise YamlError("行内结构缺逗号或括号：" + s)
        i += 1


def _flow_scalar(s, i):
    i = _skip_ws(s, i)
    if i >= len(s):
        raise YamlError("行内结构没写完：" + s)
    q = s[i]
    if q in "\"'":
        j = i + 1
        while j < len(s):
            if s[j] == "\\" and q == '"':
                j += 2
                continue
            if s[j] == q:
                return _scalar(s[i:j + 1]), j + 1
            j += 1
        raise YamlError("引号没闭合：" + s)
    j = i
    while j < len(s) and s[j] not in ",]}:\r\n":
        j += 1
    tok = s[i:j].strip()
    if not tok:
        raise YamlError("行内结构里有空值：" + s)
    return _scalar(tok), j


class YamlError(ValueError):
    pass


def _strip_comment(line: str) -> str:
    out, quote, escaped = [], None, False
    for i, ch in enumerate(line):
        if quote:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            out.append(ch)
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            break
        else:
            out.append(ch)
    return "".join(out).rstrip()


def _flow_depth(s: str) -> int:
    """行内结构没闭合的深度。引号里的括号不算。"""
    depth, quote, esc = 0, None, False
    for ch in s:
        if quote:
            if esc:
                esc = False
            elif ch == "\\" and quote == '"':
                esc = True
            elif ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
    return depth


def _bare_tab(s: str) -> bool:
    """引号外有没有制表符。缩进里的在 _clean 里已经拦了，这里是「a:<TAB>b」这种当分隔符用的。"""
    quote = None
    for ch in s:
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "\t":
            return True
    return False


def _clean(text: str):
    """去掉空行和注释；行内结构没闭合时把后续行接上来（JSON 的多行写法就是这种）。"""
    res, pending = [], []
    for raw in text.splitlines():
        lead = raw[: len(raw) - len(raw.lstrip())]
        if "\t" in lead:
            raise YamlError("缩进不能用制表符")
        s = _strip_comment(raw)
        if _bare_tab(s):
            raise YamlError("键和值之间不能用制表符，用空格：" + s.strip()[:40])
        if not pending and not s.strip():
            continue
        if s.strip():
            pending.append(s)
        joined = " ".join(pending)
        if _flow_depth(joined) > 0:
            continue
        if pending:
            res.append((len(joined) - len(joined.lstrip()), joined.strip()))
            pending = []
    if pending:
        raise YamlError("行内结构没有闭合：" + pending[0][:60])
    return res


def _scalar(s: str):
    t = s.strip()
    if t in _WORD_MAP:
        return _WORD_MAP[t]
    if _NUM.match(t):
        return float(t) if any(c in t for c in ".eE") else int(t)
    if t.startswith(("{", "[")):
        val, i = _flow_val(t, 0)
        if t[i:].strip():
            raise YamlError("解析不了行内结构：" + t)
        return val
    if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'":
        body = t[1:-1]
        if t[0] == '"':
            try:
                return json.loads(t)
            except ValueError:
                return body
        return body.replace("''", "'")
    if _BLOCK.match(t):
        raise YamlError("不支持多行字符串（| 和 >）")
    if t.startswith("&") or t.startswith("*") or t.startswith("!"):
        raise YamlError("不支持锚点、别名、标签：" + t)
    return t


def _is_seq(s: str) -> bool:
    return s == "-" or s.startswith("- ")


def _parse(lines, i, indent):
    """从第 i 行起解析一个节点，行缩进必须大于 indent。返回（值，下一个下标）。"""
    ind, s = lines[i]
    if ind <= indent:
        raise YamlError("第 %d 行缩进不对" % (i + 1))
    if _is_seq(s):
        items = []
        while i < len(lines) and lines[i][0] == ind and _is_seq(lines[i][1]):
            rest = lines[i][1][1:].strip()
            if not rest:
                if i + 1 < len(lines) and lines[i + 1][0] > ind:
                    v, i = _parse(lines, i + 1, ind)
                else:
                    v, i = None, i + 1
            elif _is_kv(rest):
                # "- 键: 值" 开头的行内映射，后面缩进更深的行是它的续行，各键要和第一个键对齐
                j = i + 1
                while j < len(lines) and lines[j][0] > ind:
                    j += 1
                v, used = _parse([(ind + 2, rest)] + lines[i + 1:j], 0, ind)
                if used != j - i:  # 有续行没接上，不能悄悄丢掉
                    raise YamlError("第 %d 行：列表项里的映射，各键的缩进要和第一个键对齐" % (i + 2))
                i = j
            else:
                v, i = _scalar(rest), i + 1
            items.append(v)
        return items, i
    if s[0] in "{[":
        return _scalar(s), i + 1
    d = {}
    while i < len(lines) and lines[i][0] == ind:
        s2 = lines[i][1]
        if _is_seq(s2):
            raise YamlError("第 %d 行：映射里混进了列表项" % (i + 1))
        if not _is_kv(s2):
            raise YamlError("第 %d 行不是「键: 值」：%s" % (i + 1, s2))
        m = _KV.match(s2)
        key, rest = _scalar(m.group(1)), m.group(2)
        i += 1
        if rest is None or not rest.strip():
            if i < len(lines) and lines[i][0] > ind:
                v, i = _parse(lines, i, ind)
            else:
                v = None
        else:
            v = _scalar(rest)
        if key in d:
            raise YamlError("键重复：" + str(key))
        d[key] = v
    return d, i


def loads(text: str):
    lines = _clean(text)
    if not lines:
        return None
    val, idx = _parse(lines, 0, -1)
    if idx != len(lines):
        raise YamlError("第 %d 行起的内容接不上上面的结构" % (idx + 1))
    return val


def load_file(path):
    with open(path, encoding="utf-8") as f:
        return loads(f.read())
