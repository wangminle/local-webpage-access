"""工作区配置文件共享写锁与保格式编辑辅助。"""

from __future__ import annotations

import contextlib
import json
import os
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode

from local_webpage_access import file_lock
from local_webpage_access.errors import ConfigError

_SAVE_LOCK_TIMEOUT_S = 10.0
_SAVE_LOCK_INTERVAL_S = 0.05
# flow 条目必须保持单行：PyYAML 默认按 80 列折行，长嵌套值会被拆成多行。
_FLOW_NO_WRAP_WIDTH = 1_000_000


@contextlib.contextmanager
def config_save_lock(path: Path) -> Iterator[None]:
    """配置保存互斥：保护「读-改-校验-替换」全程（BUG-1000）。

    锁文件与配置同目录、独立 inode，持锁期间不 unlink（见
    :mod:`local_webpage_access.file_lock` 约定）。flock 按 open-file-description
    互斥，同进程线程与跨进程由同一把锁覆盖。
    """
    lock_path = path.with_name(f".{path.name}.save-lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + _SAVE_LOCK_TIMEOUT_S
        while True:
            try:
                file_lock.try_acquire_exclusive(fd)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ConfigError(
                        "另一个配置保存操作进行中，请稍后重试"
                    ) from None
                time.sleep(_SAVE_LOCK_INTERVAL_S)
        file_lock.ensure_lockable(fd)
        try:
            yield
        finally:
            file_lock.release_exclusive(fd)
    finally:
        os.close(fd)


# ---- 保格式编辑辅助 ----------------------------------------------------------
#
# 顶层为 flow 映射（含 JSON 写法）的 local-web.yml，块状文本只能并进 ``}`` 之内；
# 追加在闭合括号之后会得到两个文档，直接写坏配置（BUG-1054/1055）。以下辅助按 YAML 节点位置
# 改写，原文其余部分（注释、键顺序、引号风格）原样保留。


def compose_mapping(text: str) -> MappingNode | None:
    """配置全文的顶层映射节点；空文档返回 ``None``，解析失败抛 ``yaml.YAMLError``。"""
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    return root if isinstance(root, MappingNode) else None


def mapping_pair(root: MappingNode, key: str) -> tuple[Node, Node] | None:
    """顶层映射中 ``key`` 的 (键节点, 值节点)；不存在返回 ``None``。

    重复键取最后一个，与 YAML「后值覆盖前值」的加载结果一致。
    """
    found: tuple[Node, Node] | None = None
    for key_node, value_node in root.value:
        if isinstance(key_node, ScalarNode) and key_node.value == key:
            found = (key_node, value_node)
    return found


def mapping_key_count(root: MappingNode, key: str) -> int:
    return sum(
        1
        for key_node, _value_node in root.value
        if isinstance(key_node, ScalarNode) and key_node.value == key
    )


def uses_json_keys(root: MappingNode) -> bool:
    """顶层键是否全部带双引号（JSON 写法）——新增条目沿用同样的写法。"""
    return bool(root.value) and all(
        isinstance(key_node, ScalarNode) and key_node.style == '"'
        for key_node, _value_node in root.value
    )


def flow_value(value: Any, *, json_style: bool) -> str:
    """flow 映射里某个键的单行取值（标量或集合）。"""
    if json_style:
        return json.dumps([value], ensure_ascii=False)[1:-1]
    dumped = yaml.safe_dump(
        [value],
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=True,
        width=_FLOW_NO_WRAP_WIDTH,
    ).strip()
    return dumped[1:-1]


def flow_entry(key: str, value: Any, *, json_style: bool) -> str:
    """flow 映射里的单行条目 ``key: value``（不含外层花括号）。"""
    if json_style:
        return json.dumps({key: value}, ensure_ascii=False)[1:-1]
    dumped = yaml.safe_dump(
        {key: value},
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=True,
        width=_FLOW_NO_WRAP_WIDTH,
    ).strip()
    return dumped[1:-1]


def flow_mapping_insert_edit(
    text: str, node: MappingNode, entries: Iterable[str]
) -> tuple[int, int, str] | None:
    """在 flow 映射 ``node`` 末尾并入若干条目，返回 ``(start, end, replacement)``。

    条目接在最后一个值之后（已有尾逗号则接在逗号后），闭合括号前的注释留在
    原位。映射内容原本跨行时新条目各占一行、沿用原缩进与换行符；单行映射保持
    单行。无法安全定位（闭合括号不在节点末尾）时返回 ``None``，调用方不得写盘。
    """
    close = node.end_mark.index - 1
    if close < node.start_mark.index or text[close] != "}":
        return None
    rendered = list(entries)
    if not rendered:
        return None
    body = text[node.start_mark.index:close]
    if "\n" in body:
        eol = "\r\n" if "\r\n" in body else "\n"
        indent = " " * (node.value[0][0].start_mark.column if node.value else 2)
        joiner = "," + eol + indent
    else:
        eol = indent = ""
        joiner = ", "
    if not node.value:
        # 空映射：条目直接替换括号内的空白，闭合括号保持独占一行。
        inner = eol + indent + joiner.join(rendered) + eol if eol else " " + joiner.join(rendered)
        return node.start_mark.index + 1, close, inner
    pos = node.value[-1][1].end_mark.index
    # 最后一个值与 ``}`` 之间只可能是空白、注释和逗号；逗号须在注释之外。
    code = text[pos:close].split("#", 1)[0]
    comma = code.find(",")
    if comma >= 0:
        pos += comma + 1
        lead = ""
    else:
        lead = ","
    lead += (eol + indent) if eol else " "
    return pos, pos, lead + joiner.join(rendered)


def replace_span_edit(node: Node, replacement: str) -> tuple[int, int, str]:
    """把节点自身的跨度替换为 ``replacement``（行内注释等前后文不受影响）。"""
    return node.start_mark.index, node.end_mark.index, replacement


def apply_edits(text: str, edits: Iterable[tuple[int, int, str]]) -> str:
    """从后往前套用互不重叠的 ``(start, end, replacement)``，先前的偏移不受影响。"""
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text
