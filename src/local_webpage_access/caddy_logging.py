"""Caddy 访问/错误日志的共享脱敏渲染。

所有 LWA 生成的静态站、统一网关与主配置全局选项都使用同一段 Caddy
``format filter``：先 ``wrap json`` 保持与原 ``format json`` 相同的 JSON 行
结构（``pageviews`` 解析依赖 ``request.uri`` / 状态码等字段），再删除会泄露
访问凭据的字段：

- URL 查询参数 ``token``；
- 请求头 ``X-Lwa-Token``；
- 请求头 ``Referer``（可能带分享 token）；
- 响应头 ``Location``（目录补斜杠 308 会携带查询 token）。

全局 ``log default`` 复用同一格式，覆盖 ``http.log.error.*`` 错误日志。
``Authorization`` / ``Cookie`` 由 Caddy 默认 JSON 编码器隐藏，无需重复处理。
"""

from __future__ import annotations

import re
from collections.abc import Sequence

_ACCESS_LOG_FORMAT_LINES: tuple[str, ...] = (
    "format filter {",
    "\twrap json",
    "\tfields {",
    "\t\trequest>uri query {",
    "\t\t\tdelete token",
    "\t\t}",
    "\t\trequest>headers>X-Lwa-Token delete",
    "\t\trequest>headers>Referer delete",
    "\t\tresp_headers>Location delete",
    "\t}",
    "}",
)

_REDACTION_MARKERS: tuple[str, ...] = (
    "format filter",
    "request>headers>X-Lwa-Token delete",
    "request>headers>Referer delete",
    "resp_headers>Location delete",
)

_LEGACY_FORMAT_JSON_RE = re.compile(r"^([ \t]*)format json[ \t]*\r?$", re.MULTILINE)
_FORMAT_JSON_DIRECTIVE_RE = re.compile(
    r"^([ \t]*)format[ \t]+json(?:[ \t]*\{)?[ \t]*(?:#.*)?$"
)
_FORMAT_DIRECTIVE_RE = re.compile(
    r"^([ \t]*)format(?:[ \t]+[^\s{]+)?(?:[ \t]*\{)?[ \t]*(?:#.*)?$"
)
_LOG_DIRECTIVE_RE = re.compile(
    r"^([ \t]*)log(?:[ \t]+([^\s{]+))?[ \t]*\{[ \t]*(?:#.*)?$"
)
_BARE_LOG_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?P<directive>log(?:[ \t]+[^\s{}#]+)?)[ \t]*(?P<comment>#.*)?$"
)


def render_redacted_format(indent: str = "\t") -> str:
    """返回带指定缩进的 Caddy 脱敏访问日志 ``format`` 片段（无尾换行）。"""
    lines: list[str] = []
    for line in _ACCESS_LOG_FORMAT_LINES:
        for sub in line.splitlines():
            lines.append(f"{indent}{sub}" if sub else indent)
    return "\n".join(lines)


def render_global_log_options(indent: str = "\t") -> str:
    """返回全局选项块中的 ``log default`` 脱敏片段（无尾换行）。

    错误日志（``http.log.error.*``）不经过站点级 ``log`` 块，必须在全局选项
    配置默认 logger 的 format filter，才能同步遮蔽查询 token 与请求头。
    """
    inner = f"{indent}\t"
    lines = [f"{indent}log default {{"]
    lines.extend(render_redacted_format(inner).splitlines())
    lines.append(f"{indent}}}")
    return "\n".join(lines)


def render_access_log_block(quoted_access_log: str, indent: str = "\t") -> str:
    """返回完整 ``log { ... }`` 配置块（保留 10MB/3 份轮转）。

    ``quoted_access_log`` 必须已按 Caddyfile 规则引用（反引号或双引号）。
    """
    inner = f"{indent}\t"
    lines = [
        f"{indent}log {{",
        f"{inner}output file {quoted_access_log} {{",
        f"{inner}\troll_size 10mb",
        f"{inner}\troll_keep 3",
        f"{inner}}}",
        *render_redacted_format(inner).splitlines(),
        f"{indent}}}",
    ]
    return "\n".join(lines)


def _line_code_and_ending(line: str) -> tuple[str, str]:
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith("\n"):
        return line[:-1], "\n"
    if line.endswith("\r"):
        return line[:-1], "\r"
    return line, ""


def _code_part(code: str) -> str:
    return code.split("#", 1)[0].rstrip()


def _has_open_brace(code: str) -> bool:
    return _code_part(code).endswith("{")


def _brace_delta(line: str) -> int:
    """统计 Caddyfile 行中的花括号变化（忽略引号内的内容与注释）。"""
    delta = 0
    quote: str | None = None
    escaped = False
    for index, char in enumerate(line):
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\" and quote == '"':
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in ('"', "`"):
            quote = char
            continue
        if char == "#" and (index == 0 or line[index - 1].isspace()):
            break
        if char == "{":
            delta += 1
        elif char == "}":
            delta -= 1
    return delta


def _find_block_end(lines: Sequence[str], open_index: int) -> int | None:
    depth = 0
    for index in range(open_index, len(lines)):
        code, _ = _line_code_and_ending(lines[index])
        depth += _brace_delta(code)
        if depth <= 0:
            return index
    return None


def _format_is_redacted(text: str) -> bool:
    # 不能将已注释的规则或 delete token_backup 当成有效的 delete token。
    lines = [" ".join(_code_part(line).split()) for line in text.splitlines()]
    directives = {line.removesuffix(" {") for line in lines}
    if not all(marker in directives for marker in _REDACTION_MARKERS):
        return False
    for index, line in enumerate(lines):
        if line == "request>uri query {":
            close = _find_block_end(lines, index)
            if close is not None and "delete token" in lines[index + 1 : close]:
                return True
    return False


def _replace_with_redacted_format(
    lines: list[str], start: int, end: int, indent: str
) -> int:
    """用脱敏 format 片段替换 ``lines[start:end]``，返回替换后的结束下标。"""
    _, first_ending = _line_code_and_ending(lines[start])
    _, last_ending = _line_code_and_ending(lines[end - 1])
    newline = first_ending or last_ending or "\n"
    rendered = render_redacted_format(indent).splitlines()
    replacement = [line + newline for line in rendered]
    if not last_ending and replacement:
        replacement[-1] = rendered[-1]
    lines[start:end] = replacement
    return start + len(replacement)


def _replace_format_json_directives(lines: list[str]) -> list[str]:
    index = 0
    while index < len(lines):
        code, _ = _line_code_and_ending(lines[index])
        match = _FORMAT_JSON_DIRECTIVE_RE.match(code)
        if match is None:
            index += 1
            continue
        indent = match.group(1)
        if _has_open_brace(code):
            block_end = _find_block_end(lines, index)
            if block_end is None:
                index += 1
                continue
            index = _replace_with_redacted_format(lines, index, block_end + 1, indent)
        else:
            index = _replace_with_redacted_format(lines, index, index + 1, indent)
    return lines


def _child_indent(lines: Sequence[str], start: int, end: int, base: str) -> str:
    for line in lines[start:end]:
        code, _ = _line_code_and_ending(line)
        if not code.strip():
            continue
        leading = code[: len(code) - len(code.lstrip(" \t"))]
        if leading and leading.startswith(base) and len(leading) > len(base):
            return leading
        break
    return f"{base}\t"


def _insert_format_lines(lines: list[str], close_index: int, indent: str) -> int:
    _, close_ending = _line_code_and_ending(lines[close_index])
    newline = close_ending or "\n"
    if close_index > 0:
        _, previous_ending = _line_code_and_ending(lines[close_index - 1])
        if not previous_ending:
            lines[close_index - 1] += newline
    rendered = render_redacted_format(indent).splitlines()
    lines[close_index:close_index] = [line + newline for line in rendered]
    return close_index + len(rendered)


_FORMAT_FILTER_OPEN_RE = re.compile(
    r"^([ \t]*)format[ \t]+filter[ \t]*\{[ \t]*(?:#.*)?$"
)

_REQUIRED_FIELD_DELETE_RULES: tuple[str, ...] = (
    "request>headers>X-Lwa-Token delete",
    "request>headers>Referer delete",
    "resp_headers>Location delete",
)


def _merge_redacted_format_filter(
    lines: list[str], start: int, end: int, indent: str
) -> int | None:
    """对已有 ``format filter { ... }`` 增量补齐缺失脱敏规则，保留用户自定义规则。

    返回替换后的结束下标；若结构不是可安全合并的 ``format filter { ... }``，
    返回 None 交由调用方整块替换。
    """
    first_code, first_ending = _line_code_and_ending(lines[start])
    if _FORMAT_FILTER_OPEN_RE.match(first_code) is None:
        return None
    block = list(lines[start:end])
    if len(block) < 2:
        return None
    _, last_ending = _line_code_and_ending(block[-1])
    newline = first_ending or last_ending or "\n"
    trailing_newline = "" if not block[-1].endswith(("\n", "\r")) else newline
    inner_indent = _child_indent(block, 1, len(block) - 1, indent)

    has_wrap = False
    fields_open: int | None = None
    fields_close: int | None = None
    depth = 0
    for idx, line in enumerate(block):
        code, _ = _line_code_and_ending(line)
        stripped = " ".join(_code_part(code).split())
        if depth == 1:
            if stripped == "wrap" or stripped.startswith("wrap "):
                has_wrap = True
            elif stripped == "fields {":
                fields_open = idx
                fields_close = _find_block_end(block, idx)
        depth += _brace_delta(code)

    if fields_open is not None and fields_close is not None:
        field_indent = _child_indent(
            block,
            fields_open + 1,
            fields_close,
            block[fields_open][
                : len(block[fields_open]) - len(block[fields_open].lstrip(" \t"))
            ],
        )
        existing_directives: set[str] = set()
        query_open: int | None = None
        query_close: int | None = None
        fdepth = 0
        for idx in range(fields_open, fields_close + 1):
            code, _ = _line_code_and_ending(block[idx])
            stripped = " ".join(_code_part(code).split())
            if fdepth == 1:
                existing_directives.add(stripped.removesuffix(" {"))
                if stripped == "request>uri query {" and query_open is None:
                    query_open = idx
                    query_close = _find_block_end(block, idx)
            fdepth += _brace_delta(code)

        if query_open is not None and query_close is not None:
            query_lines = [
                " ".join(_code_part(_line_code_and_ending(item)[0]).split())
                for item in block[query_open + 1 : query_close]
            ]
            if "delete token" not in query_lines:
                q_base = block[query_open][
                    : len(block[query_open]) - len(block[query_open].lstrip(" \t"))
                ]
                q_child = _child_indent(block, query_open + 1, query_close, q_base)
                block.insert(query_close, f"{q_child}delete token{newline}")
                fields_close += 1
        else:
            query_block = [
                f"{field_indent}request>uri query {{{newline}",
                f"{field_indent}\tdelete token{newline}",
                f"{field_indent}}}{newline}",
            ]
            block[fields_close:fields_close] = query_block
            fields_close += len(query_block)

        missing_rules = [
            f"{field_indent}{rule}{newline}"
            for rule in _REQUIRED_FIELD_DELETE_RULES
            if rule not in existing_directives
        ]
        if missing_rules:
            block[fields_close:fields_close] = missing_rules
            fields_close += len(missing_rules)
    else:
        fields_block = [
            f"{inner_indent}fields {{{newline}",
            f"{inner_indent}\trequest>uri query {{{newline}",
            f"{inner_indent}\t\tdelete token{newline}",
            f"{inner_indent}\t}}{newline}",
            *(
                f"{inner_indent}\t{rule}{newline}"
                for rule in _REQUIRED_FIELD_DELETE_RULES
            ),
            f"{inner_indent}}}{newline}",
        ]
        block[len(block) - 1 : len(block) - 1] = fields_block

    if not has_wrap:
        block.insert(1, f"{inner_indent}wrap json{newline}")

    if block and not trailing_newline:
        code_last, _ = _line_code_and_ending(block[-1])
        block[-1] = code_last

    merged_text = "".join(block)
    if not _format_is_redacted(merged_text):
        return None
    lines[start:end] = block
    return start + len(block)


def _normalize_log_blocks(lines: list[str]) -> list[str]:
    index = 0
    while index < len(lines):
        code, _ = _line_code_and_ending(lines[index])
        match = _LOG_DIRECTIVE_RE.match(code)
        if match is None:
            bare = _BARE_LOG_RE.match(code)
            if bare:
                # 旧模板的 log / log name 可能没有全局过滤器可继承。
                indent = bare["indent"]
                comment = " " + bare["comment"] if bare["comment"] else ""
                _, ending = _line_code_and_ending(lines[index])
                newline = ending or "\n"
                lines[index] = (
                    indent + bare["directive"] + " {" + comment + newline
                    + render_redacted_format(indent + "\t").replace("\n", newline)
                    + newline + indent + "}" + ending
                )
            index += 1
            continue
        log_indent = match.group(1)
        close = _find_block_end(lines, index)
        if close is None:
            index += 1
            continue

        depth = 0
        format_start: int | None = None
        format_end: int | None = None
        format_indent: str | None = None
        scan = index + 1
        while scan < close:
            inner_code, _ = _line_code_and_ending(lines[scan])
            if depth == 0:
                format_match = _FORMAT_DIRECTIVE_RE.match(inner_code)
                if format_match is not None:
                    format_start = scan
                    format_indent = format_match.group(1)
                    if _has_open_brace(inner_code):
                        format_close = _find_block_end(lines, scan)
                        if format_close is not None and format_close < close:
                            format_end = format_close + 1
                        else:
                            format_end = scan + 1
                    else:
                        format_end = scan + 1
                    break
            depth += _brace_delta(inner_code)
            scan += 1

        if format_start is None or format_end is None:
            child_indent = _child_indent(lines, index + 1, close, log_indent)
            new_close = _insert_format_lines(lines, close, child_indent)
            index = new_close + 1
            continue

        block_text = "".join(lines[format_start:format_end])
        if not _format_is_redacted(block_text):
            indent = format_indent if format_indent is not None else f"{log_indent}\t"
            merged_end = _merge_redacted_format_filter(
                lines, format_start, format_end, indent
            )
            if merged_end is not None:
                new_end = merged_end
            else:
                new_end = _replace_with_redacted_format(
                    lines, format_start, format_end, indent
                )
            close += new_end - format_end
        index = close + 1
    return lines


def redact_legacy_format_json(content: str) -> str:
    """把旧模板/旧工作区中的日志配置规范为脱敏 filter 片段。

    覆盖：
    - 单行 ``format json``；
    - 块状 ``format json { ... }``（连同子选项一起替换）；
    - 缺少 ``format`` 的 ``log`` 块（在块内补齐脱敏 format）；
    - 已存在但缺少必要删除字段的 ``format`` 片段（升级为当前完整规则）。

    保留原有缩进、行尾换行与其余内容；对已规范内容幂等。
    """
    lines = content.splitlines(keepends=True)
    lines = _replace_format_json_directives(lines)
    lines = _normalize_log_blocks(lines)
    text = "".join(lines)

    def _replace(match: re.Match[str]) -> str:
        return render_redacted_format(match.group(1))

    return _LEGACY_FORMAT_JSON_RE.sub(_replace, text)


def has_unredacted_log_config(content: str) -> bool:
    """判断配置中是否仍有无法确定脱敏的日志块或 ``format json``。"""
    return redact_legacy_format_json(content) != content


def has_redacted_global_log(content: str) -> bool:
    """主 Caddyfile 是否在全局选项块中配置了脱敏的默认 logger。"""
    lines = content.splitlines(keepends=True)
    global_open: int | None = None
    for index, line in enumerate(lines):
        code, _ = _line_code_and_ending(line)
        stripped = code.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped == "{":
            global_open = index
        break
    if global_open is None:
        return False
    global_close = _find_block_end(lines, global_open)
    if global_close is None:
        return False
    index = global_open + 1
    while index < global_close:
        code, _ = _line_code_and_ending(lines[index])
        match = _LOG_DIRECTIVE_RE.match(code)
        if match is None:
            index += 1
            continue
        block_end = _find_block_end(lines, index)
        if block_end is None or block_end > global_close:
            return False
        name = match.group(2)
        if name in (None, "default"):
            return _format_is_redacted("".join(lines[index : block_end + 1]))
        index = block_end + 1
    return False
