"""NBT 二进制读写（证据等级 `STANDARD` + `MEASURED`）。

设计要点（与逐条对应）：

* 写回流程为「整树 `parse` → 按 `field_path` 导航到目标 Tag → 整串替换 `val` →
  整树 `dump` → 重新压缩落盘」，**不记录任何字节或字符位置**。
* Node 表示保留 NBT 类型号 1–12（含 byte/short/int/long/float/double 区分、
  `TAG_List` 的元素类型、`TAG_Byte_Array` / `TAG_Int_Array` / `TAG_Long_Array`），
  否则 `dump` 无法保证与原始字节一致。
* Compound 以「保序的 `(name, Tag)` 列表」保存，`dump` 按原顺序写回，
  因此 `dump(parse(raw)) == raw` 成立（`MEASURED`，用例 1）。
* 字符串编解码为 **Java modified UTF-8**（`STANDARD`：Oracle `java.io.DataInput.readUTF`）：
  读侧先走标准 `utf-8`，仅 `UnicodeDecodeError` 时走兜底（`C0 80` → `U+0000`、
  `surrogatepass` 解码、合并成对代理）；写侧无 `U+0000` 且无 BMP 外字符时用标准
  `utf-8`，否则逐字符 `_encode_modified()`。**两条路径都必须保留**：`readUTF`
  只识别 1/2/3 字节组，首字节 `1111xxxx`（标准 4 字节序列的 `F0`）会抛
  `UTFDataFormatException`。
"""

from __future__ import annotations

import struct
from typing import Iterator, List, Sequence, Tuple

TAG_END = 0
TAG_BYTE = 1
TAG_SHORT = 2
TAG_INT = 3
TAG_LONG = 4
TAG_FLOAT = 5
TAG_DOUBLE = 6
TAG_BYTE_ARRAY = 7
TAG_STRING = 8
TAG_LIST = 9
TAG_COMPOUND = 10
TAG_INT_ARRAY = 11
TAG_LONG_ARRAY = 12

TAG_NAMES = {
    TAG_END: "TAG_End",
    TAG_BYTE: "TAG_Byte",
    TAG_SHORT: "TAG_Short",
    TAG_INT: "TAG_Int",
    TAG_LONG: "TAG_Long",
    TAG_FLOAT: "TAG_Float",
    TAG_DOUBLE: "TAG_Double",
    TAG_BYTE_ARRAY: "TAG_Byte_Array",
    TAG_STRING: "TAG_String",
    TAG_LIST: "TAG_List",
    TAG_COMPOUND: "TAG_Compound",
    TAG_INT_ARRAY: "TAG_Int_Array",
    TAG_LONG_ARRAY: "TAG_Long_Array",
}

#: `TAG_String` 的 2 字节长度头决定的硬上限（MUST）。
MAX_STRING_BYTES = 0xFFFF


class NbtError(Exception):
    """NBT 结构、路径或长度错误。"""


class ListValue:
    """`TAG_List` 的载荷：元素类型号 + 保序元素数组。"""

    __slots__ = ("elem_type", "items")

    def __init__(self, elem_type: int, items: Sequence["Tag"] | None = None) -> None:
        self.elem_type = int(elem_type)
        self.items: List["Tag"] = list(items) if items is not None else []

    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self) -> Iterator["Tag"]:
        return iter(self.items)

    def __getitem__(self, index: int) -> "Tag":
        return self.items[index]

    def __repr__(self) -> str:
        return f"ListValue({TAG_NAMES.get(self.elem_type, self.elem_type)}, {self.items!r})"


class Tag:
    """一个带类型号的 NBT 标签。

    `value` 的形态随 `type_id` 而定：

    * 1 / 2 / 3 / 4：`int`（有符号）
    * 5 / 6：`float`
    * 7 / 11 / 12：`bytes` / `tuple[int]` / `tuple[int]`
    * 8：`str`
    * 9：`ListValue`
    * 10：`list[tuple[str, Tag]]`（保序）
    """

    __slots__ = ("type_id", "value")

    def __init__(self, type_id: int, value: object) -> None:
        self.type_id = int(type_id)
        self.value = value

    def __repr__(self) -> str:
        return f"Tag({TAG_NAMES.get(self.type_id, self.type_id)}, {self.value!r})"


class Node:
    """根标签：保留根名（`.mca` 区块根名为空串）与根 Tag。"""

    __slots__ = ("name", "tag")

    def __init__(self, name: str = "", tag: Tag | None = None) -> None:
        self.name = name
        self.tag = tag

    def __repr__(self) -> str:
        return f"Node(name={self.name!r}, tag={self.tag!r})"


# --------------------------------------------------------------------------
# Java modified UTF-8
# --------------------------------------------------------------------------


def _encode_modified(text: str) -> bytes:
    """逐字符编码为 Java modified UTF-8（写侧兜底路径）。"""
    out = bytearray()
    for ch in text:
        code = ord(ch)
        if code == 0x0000:
            out += b"\xc0\x80"
        elif code < 0x80:
            out.append(code)
        elif code < 0x800:
            out.append(0xC0 | (code >> 6))
            out.append(0x80 | (code & 0x3F))
        elif code < 0x10000:
            out.append(0xE0 | (code >> 12))
            out.append(0x80 | ((code >> 6) & 0x3F))
            out.append(0x80 | (code & 0x3F))
        else:
            # BMP 外字符拆成两个 3 字节代理（UTF-16 代理对）
            value = code - 0x10000
            high = 0xD800 + (value >> 10)
            low = 0xDC00 + (value & 0x3FF)
            for unit in (high, low):
                out.append(0xE0 | (unit >> 12))
                out.append(0x80 | ((unit >> 6) & 0x3F))
                out.append(0x80 | (unit & 0x3F))
    return bytes(out)


def _decode_modified(raw: bytes) -> str:
    """标准 `utf-8` 解码失败时的兜底路径（读侧兜底）。"""
    if b"\xc0\x80" in raw:
        raw = raw.replace(b"\xc0\x80", b"\x00")
    decoded = raw.decode("utf-8", "surrogatepass")
    out: List[str] = []
    index = 0
    length = len(decoded)
    while index < length:
        code = ord(decoded[index])
        if (
            0xD800 <= code <= 0xDBFF
            and index + 1 < length
            and 0xDC00 <= ord(decoded[index + 1]) <= 0xDFFF
        ):
            low = ord(decoded[index + 1])
            out.append(chr(0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)))
            index += 2
        else:
            out.append(decoded[index])
            index += 1
    return "".join(out)


def _encode_string(text: str) -> bytes:
    """写出带 2 字节长度头的字符串（写侧两条路径）。"""
    raw: bytes | None = None
    if "\x00" not in text and all(ord(ch) < 0x10000 for ch in text):
        try:
            raw = text.encode("utf-8")
        except UnicodeEncodeError:
            raw = None
    if raw is None:
        raw = _encode_modified(text)
    if len(raw) > MAX_STRING_BYTES:
        raise NbtError(
            f"字符串编码后 {len(raw)} 字节，超过 TAG_String 上限 {MAX_STRING_BYTES}"
        )
    return struct.pack(">H", len(raw)) + raw


def _decode_string(raw: bytes) -> str:
    """读入字符串载荷字节（长度头已剥掉）。"""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return _decode_modified(raw)


# --------------------------------------------------------------------------
# 读取
# --------------------------------------------------------------------------


class _Reader:
    __slots__ = ("buf", "pos")

    def __init__(self, buf: bytes) -> None:
        self.buf = buf
        self.pos = 0

    def take(self, count: int) -> bytes:
        end = self.pos + count
        if count < 0 or end > len(self.buf):
            raise NbtError(
                f"数据被截断：偏移 {self.pos} 需要 {count} 字节，剩余 {len(self.buf) - self.pos}"
            )
        out = self.buf[self.pos:end]
        self.pos = end
        return out

    def u8(self) -> int:
        if self.pos >= len(self.buf):
            raise NbtError(f"数据被截断：偏移 {self.pos} 处缺少 1 字节")
        value = self.buf[self.pos]
        self.pos += 1
        return value

    def i32(self) -> int:
        return struct.unpack(">i", self.take(4))[0]

    def string(self) -> str:
        length = struct.unpack(">H", self.take(2))[0]
        return _decode_string(self.take(length))


def _read_payload(reader: _Reader, type_id: int) -> Tag:
    if type_id == TAG_BYTE:
        return Tag(TAG_BYTE, struct.unpack(">b", reader.take(1))[0])
    if type_id == TAG_SHORT:
        return Tag(TAG_SHORT, struct.unpack(">h", reader.take(2))[0])
    if type_id == TAG_INT:
        return Tag(TAG_INT, struct.unpack(">i", reader.take(4))[0])
    if type_id == TAG_LONG:
        return Tag(TAG_LONG, struct.unpack(">q", reader.take(8))[0])
    if type_id == TAG_FLOAT:
        return Tag(TAG_FLOAT, struct.unpack(">f", reader.take(4))[0])
    if type_id == TAG_DOUBLE:
        return Tag(TAG_DOUBLE, struct.unpack(">d", reader.take(8))[0])
    if type_id == TAG_BYTE_ARRAY:
        length = reader.i32()
        return Tag(TAG_BYTE_ARRAY, reader.take(length))
    if type_id == TAG_STRING:
        return Tag(TAG_STRING, reader.string())
    if type_id == TAG_LIST:
        elem_type = reader.u8()
        length = reader.i32()
        if elem_type == TAG_END:
            if length:
                raise NbtError(f"TAG_List 元素类型为 TAG_End 但长度为 {length}")
            return Tag(TAG_LIST, ListValue(TAG_END, []))
        items = [_read_payload(reader, elem_type) for _ in range(length)]
        return Tag(TAG_LIST, ListValue(elem_type, items))
    if type_id == TAG_COMPOUND:
        pairs: List[Tuple[str, Tag]] = []
        while True:
            child_type = reader.u8()
            if child_type == TAG_END:
                break
            name = reader.string()
            pairs.append((name, _read_payload(reader, child_type)))
        return Tag(TAG_COMPOUND, pairs)
    if type_id == TAG_INT_ARRAY:
        length = reader.i32()
        values = tuple(struct.unpack(">i", reader.take(4))[0] for _ in range(length))
        return Tag(TAG_INT_ARRAY, values)
    if type_id == TAG_LONG_ARRAY:
        length = reader.i32()
        values = tuple(struct.unpack(">q", reader.take(8))[0] for _ in range(length))
        return Tag(TAG_LONG_ARRAY, values)
    raise NbtError(f"未知或非法的标签类型号 {type_id}")


def parse(data: bytes) -> Node:
    """解析完整 NBT 字节流；保留根标签名。"""
    if not data:
        raise NbtError("空数据，无法解析 NBT")
    reader = _Reader(bytes(data))
    type_id = reader.u8()
    if type_id == TAG_END:
        raise NbtError("根标签为 TAG_End，非法")
    name = reader.string()
    tag = _read_payload(reader, type_id)
    if reader.pos != len(reader.buf):
        raise NbtError(
            f"根标签后仍有 {len(reader.buf) - reader.pos} 字节未消费，尾随数据无法保真"
        )
    return Node(name, tag)


# --------------------------------------------------------------------------
# 写出
# --------------------------------------------------------------------------


def _write_payload(out: bytearray, tag: Tag) -> None:
    type_id = tag.type_id
    if type_id == TAG_BYTE:
        out += struct.pack(">b", int(tag.value))
    elif type_id == TAG_SHORT:
        out += struct.pack(">h", int(tag.value))
    elif type_id == TAG_INT:
        out += struct.pack(">i", int(tag.value))
    elif type_id == TAG_LONG:
        out += struct.pack(">q", int(tag.value))
    elif type_id == TAG_FLOAT:
        out += struct.pack(">f", float(tag.value))
    elif type_id == TAG_DOUBLE:
        out += struct.pack(">d", float(tag.value))
    elif type_id == TAG_BYTE_ARRAY:
        raw = bytes(tag.value)
        out += struct.pack(">i", len(raw))
        out += raw
    elif type_id == TAG_STRING:
        out += _encode_string(str(tag.value))
    elif type_id == TAG_LIST:
        value = tag.value
        if not isinstance(value, ListValue):
            raise NbtError("TAG_List 的载荷不是 ListValue")
        out.append(value.elem_type)
        out += struct.pack(">i", len(value.items))
        for item in value.items:
            if item.type_id != value.elem_type:
                raise NbtError(
                    f"TAG_List 元素类型不一致：声明 {TAG_NAMES.get(value.elem_type)}，"
                    f"实际 {TAG_NAMES.get(item.type_id)}"
                )
            _write_payload(out, item)
    elif type_id == TAG_COMPOUND:
        for name, child in tag.value:
            if child.type_id == TAG_END:
                raise NbtError(f"compound 字段 {name!r} 的类型号为 TAG_End")
            out.append(child.type_id)
            out += _encode_string(name)
            _write_payload(out, child)
        out.append(TAG_END)
    elif type_id == TAG_INT_ARRAY:
        values = tuple(tag.value)
        out += struct.pack(">i", len(values))
        for item in values:
            out += struct.pack(">i", int(item))
    elif type_id == TAG_LONG_ARRAY:
        values = tuple(tag.value)
        out += struct.pack(">i", len(values))
        for item in values:
            out += struct.pack(">q", int(item))
    else:
        raise NbtError(f"未知或非法的标签类型号 {type_id}")


def dump(node: Node) -> bytes:
    """把 Node 序列化为完整 NBT 字节流（保留根名与字段顺序）。"""
    if node.tag is None:
        raise NbtError("Node 没有根 Tag")
    if node.tag.type_id == TAG_END:
        raise NbtError("根 Tag 为 TAG_End")
    out = bytearray()
    out.append(node.tag.type_id)
    out += _encode_string(node.name)
    _write_payload(out, node.tag)
    return bytes(out)


# --------------------------------------------------------------------------
# field_path 导航
# --------------------------------------------------------------------------


def parse_path(path: str) -> List[str | int]:
    """把 `a.b[3].c` 切成 token 序列；点号宽容，下标必须是整数。

    键名里含 `.` / `[` / `"` 时必须用双引号包住该段 —— 与 Minecraft `/data` 的路径
    语法同形：`Data.CustomBossEvents."minecraft:ccf.render".Name`。段内 `\\"` / `\\\\`
    还原成 `"` / `\\`。实图里 Boss 栏 id 就带点（`minecraft:ccf.render` /
    `minecraft:ccf.project`），不加引号会被切成两段键、写回时导航失败。
    """
    tokens: List[str | int] = []
    index = 0
    length = len(path)
    while index < length:
        char = path[index]
        if char == ".":
            index += 1
            continue
        if char == "[":
            close = path.find("]", index)
            if close < 0:
                raise NbtError(f"field_path 下标未闭合: {path!r}")
            digits = path[index + 1:close].strip()
            if not digits.isdigit():
                raise NbtError(f"field_path 下标不是非负整数: {path!r}")
            tokens.append(int(digits))
            index = close + 1
            continue
        if char == '"':
            index += 1
            chars: List[str] = []
            while index < length:
                current = path[index]
                if current == "\\" and index + 1 < length and path[index + 1] in ('"', "\\"):
                    chars.append(path[index + 1])
                    index += 2
                    continue
                if current == '"':
                    index += 1
                    break
                chars.append(current)
                index += 1
            else:
                raise NbtError(f"field_path 引号未闭合: {path!r}")
            tokens.append("".join(chars))
            continue
        start = index
        while index < length and path[index] not in ".[":
            index += 1
        tokens.append(path[start:index])
    return tokens


def format_key(name: str) -> str:
    """单个 compound 键名 → 一个路径段；含 `.` / `[` / `"` / `\\` 或为空时加双引号。

    与 `parse_path()` 的引号段互逆：`parse_path(format_key(name)) == [name]`。
    含这四类字符的键名不加引号会被当成两段键（Boss 栏 id 实测带点）。
    """
    if name and not any(char in name for char in '.["\\'):
        return name
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def join_path(prefix: str, name: str) -> str:
    """在 `prefix` 后接一个键名段（`discover` 的 `walk()` 与 `format_path()` 同源）。"""
    segment = format_key(name)
    return f"{prefix}.{segment}" if prefix else segment



def _as_tag(node: Node | Tag) -> Tag:
    if isinstance(node, Node):
        if node.tag is None:
            raise NbtError("Node 没有根 Tag")
        return node.tag
    return node


def compound_get(tag: Tag, name: str) -> Tag | None:
    """在 compound 中按键名取子 Tag；不存在返回 None。"""
    if tag.type_id != TAG_COMPOUND:
        return None
    for child_name, child in tag.value:
        if child_name == name:
            return child
    return None


def get_path(node: Node | Tag, path: str) -> Tag:
    """按 `field_path` 导航到目标 Tag（`block_entities[5]...` 形态）。"""
    tag = _as_tag(node)
    walked: List[str] = []
    for token in parse_path(path):
        if isinstance(token, int):
            if tag.type_id != TAG_LIST:
                raise NbtError(f"路径 {path!r} 在 {'.'.join(walked) or '<root>'} 处期待列表")
            items = tag.value.items
            if token >= len(items):
                raise NbtError(f"路径 {path!r} 的列表下标 {token} 越界（长度 {len(items)}）")
            tag = items[token]
            walked.append(f"[{token}]")
        else:
            if tag.type_id != TAG_COMPOUND:
                raise NbtError(f"路径 {path!r} 在 {'.'.join(walked) or '<root>'} 处期待 compound")
            child = compound_get(tag, token)
            if child is None:
                raise NbtError(f"路径 {path!r} 在 {'.'.join(walked) or '<root>'} 处缺少键 {token!r}")
            tag = child
            walked.append(token)
    return tag


# --------------------------------------------------------------------------
# 26.3 告示牌 text-component 一行的读写解析（唯一实现）
# --------------------------------------------------------------------------

#: 26.3 文本组件里承载「玩家可见文本」的子键，按优先级。
#:
#: 字节码证据（26.3-Fabric 0.19.5.jar，`javap -c -p`）：
#: * `net.minecraft.world.level.block.entity.SignText.CODEC` =
#: `ComponentSerialization.CODEC.listOf(4, 4).fieldOf("messages")`，另有
#: `filtered_messages` / `color` / `has_glowing_text`；即一行是 `Component`，
#: **不再是** `TAG_String`。
#: * `ComponentSerialization.bootstrap` 注册
#: `text → PlainTextContents.MAP_CODEC`（`Codec.STRING.fieldOf("text")`）、
#: `translate → TranslatableContents.MAP_CODEC`、`extra → Style` 等。
#:
#: 实测 NBT dump（本模块 `parse` / `compound_get` + `region.read()`，90 个 `.mca`、
#: 552 个面、2208 个 `messages` 元素）实测到 4 种复合形态，除 `text` 外还见
#: **空键 `""` 压缩形态**（`{"": "1:1"}`），故两键都在此登记：
#: * `('',)`                   408 个（405 空 + 3 个 `'1:1'` / `'↓'` / `'--------->'`）
#: * `('text', 'obfuscated')`  131 个（`text` 是可见文本，须保住 `obfuscated` 兄弟字段）
#: * `('translate',)`          212 个（客户端翻译键 / 不得 patch）
#: * `('click_event','translate')` 1 个（同上，且须保住 `click_event`）
COMPONENT_TEXT_KEYS: tuple = ("text", "")

#: `Filterable<Component>` 的序列化包装键（按优先级）。26.3 的成书页就是这么落的：
#: `pages` 元素是 `{raw: <component>, [filtered: <component>]}`，真文本在 `raw` 里
#: （实测 `entities/r.-1.0.mca` 的 `Offers.Recipes[0].sell…written_book_content` 实证）。
FILTERABLE_KEYS: tuple = ("raw", "filtered")


def filterable_wrapped(tag: Tag) -> Tuple[str | None, Tag]:
    """`Filterable<Component>` 只解一层，返回 `(包装键名, 内部节点)`；无包装时键名为 `None`。

    `raw` 优先、无 `raw` 时回退 `filtered`；两者都没有（或类型不是复合/字符串）⇒
    键名 `None`、节点原样返回。不递归：包装套包装不是客户端的形态，多解一层只会掩盖
    异常数据。告示牌组件里没有 `raw` / `filtered`，故此函数对它们恒等于恒等变换。

    **唯一实现**：`book` 需要包装键名去拼 `raw.text` 这类相对路径，`component_text_tag`
    只要内部节点 —— 两边都从这里取，不再各写一份「只解一层」。
    """
    if tag is None or tag.type_id != TAG_COMPOUND:
        return None, tag
    for name in FILTERABLE_KEYS:
        child = compound_get(tag, name)
        if child is not None and child.type_id in (TAG_COMPOUND, TAG_STRING):
            return name, child
    return None, tag


def _unwrap_filterable(tag: Tag) -> Tag:
    """把 `Filterable<Component>` 包装**只解一层**，返回内部的组件节点（无包装即原样）。"""
    return filterable_wrapped(tag)[1]


def component_text_tag(tag: Tag) -> Tag | None:
    """解析一行 26.3 文本组件，返回承载可见文本的 `TAG_String`。

    * `TAG_String` → 原样返回（旧版 / 简单组件）；
    * `TAG_Compound` → **先解 `Filterable` 包装**（`raw` / `filtered`，只一层），
      再按 `COMPONENT_TEXT_KEYS` 顺序找第一个 `TAG_String` 子键；
    * `translate` 键值是客户端翻译键（不得 patch），`click_event` /
      `obfuscated` / `extra` / `color` 等兄弟字段不渲染；这类组件没有可见字面量
      ⇒ 返回 `None`，调用方按**空槽**处理（`original` / 当前值都是 `""`）。
    * 其它 TAG 类型 ⇒ `None`（绝不静默写入）。

    返回的是**子 Tag 本身**，写回时只改它的 `value`，复合标签的兄弟字段一律不动。

    解包装放在这里而不是 `detect` —— 本函数是**读侧**（`detect` 告示牌与成书页）、
    **写侧**（`set_str`）、**检侧**（`component_text_at`）的公共底座，改一处三边同源；
    否则 `{raw:{text}}` 的成书页会「读不到 text、也写不进 text」。
    """
    if tag.type_id == TAG_STRING:
        return tag
    if tag.type_id != TAG_COMPOUND:
        return None
    inner = _unwrap_filterable(tag)
    if inner.type_id == TAG_STRING:
        return inner
    for name in COMPONENT_TEXT_KEYS:
        child = compound_get(inner, name)
        if child is not None and child.type_id == TAG_STRING:
            return child
    return None


def component_text_at(node: Node | Tag, path: str) -> str:
    """按 `field_path` 取该槽的可见文本；无可见文本返回空串。

    `apply._nbt_value_of()` 与 `detect._build_face()` 都走这一个解析器，
    保证「读侧抽出的 `original`」与「写侧比对 `ref` 的当前值」永远一致。
    """
    target = component_text_tag(get_path(node, path))
    return "" if target is None else str(target.value)


def set_str(node: Node | Tag, path: str, value: str) -> None:
    """只改目标可见文本 `TAG_String` 的 `value`，兄弟字段不动。

    路径末端若为 26.3 文本组件 `TAG_Compound`，先由
    `component_text_tag()` 解析出承载可见文本的 `TAG_String` 再写；`TAG_String`
    路径则直接写 —— 它本身就是承载可见文本的那一格。`color` / `extra` /
    `obfuscated` / `click_event` / `translate` 等兄弟字段一律不动（`dump()` 后逐字节保留）。
    """
    tag = get_path(node, path)
    target = component_text_tag(tag)
    if target is None:
        raise NbtError(
            f"路径 {path!r} 指向 {TAG_NAMES.get(tag.type_id, tag.type_id)}，"
            "不是 TAG_String / 可写回的文本组件"
        )
    target.value = str(value)


def format_path(tokens: Sequence[str | int]) -> str:
    """把 `parse_path()` 的 token 序列拼回 `field_path` 字符串（`set_tag` 的逆运算）。

    `parse_path(format_path(tokens)) == list(tokens)` 恒成立（`nbt` 自测用例守住）：
    字符串 token 之间用 `.`、整数 token 用 `[n]` 且**紧跟**前一个 token（首 token
    是整数时直接以 `[n]` 开头）。含 `.` / `[` / `"` / `\\` 的键名由 `format_key()`
    加双引号 —— 实图 `Data.CustomBossEvents` 的 id 带点，不加引号会被 `parse_path()`
    切成两段键，写回时导航失败。
    """
    out: List[str] = []
    for token in tokens:
        if isinstance(token, int):
            out.append(f"[{int(token)}]")
        else:
            if out:
                out.append(".")
            out.append(format_key(str(token)))
    return "".join(out)


def set_tag(node: Node | Tag, path: str, tag: Tag) -> None:
    """把 `path` 处的子 Tag **整体替换**成给定 `tag`；兄弟字段一律不动。

    目标可以落在 compound 子键（`a.b`）或 `TAG_List` 元素（`a[3]`）上：compound 走
    「原位替换、保持键序」，列表走「原位替换 + 元素类型号一致」。

    与 `set_str()` 的分工：`set_str` 只改**叶子字符串的 value**（保住组件兄弟字段），
    本函数换的是**整棵子树**，用于「重建成书 `pages` 列表」这类结构性写回 —— 书页
    超长时要往列表中间**插入**溢出页，`set_str` 表达不了。

    路径不存在、父容器类型不匹配、新 Tag 与列表元素类型号不符 ⇒ `NbtError`。绝不
    静默新建键或改元素类型：那会把「写错路径 / 写错类型」变成「往存档里塞垃圾」，
    而客户端遇到非法 `pages` 元素会整本书读不出来。
    """
    if not isinstance(tag, Tag):
        raise NbtError(f"set_tag 需要 Tag，收到 {type(tag).__name__}")
    if tag.type_id == TAG_END:
        raise NbtError("set_tag 不接受 TAG_End（会写出非法 NBT）")
    tokens = parse_path(path)
    if not tokens:
        raise NbtError(f"set_tag 需要指向子节点的路径，收到 {path!r}")
    parent_path = format_path(tokens[:-1])
    parent = get_path(node, parent_path) if parent_path else _as_tag(node)
    last = tokens[-1]
    if isinstance(last, int):
        if parent.type_id != TAG_LIST:
            raise NbtError(
                f"路径 {path!r} 的父容器是 {TAG_NAMES.get(parent.type_id, parent.type_id)}，"
                "不是 TAG_List"
            )
        value = parent.value
        if not isinstance(value, ListValue):
            raise NbtError("TAG_List 的载荷不是 ListValue")
        if last >= len(value.items):
            raise NbtError(f"路径 {path!r} 的列表下标 {last} 越界（长度 {len(value.items)}）")
        if value.elem_type not in (TAG_END, tag.type_id):
            raise NbtError(
                f"路径 {path!r} 所在列表的元素类型是 {TAG_NAMES.get(value.elem_type)}，"
                f"不能替换成 {TAG_NAMES.get(tag.type_id)}"
            )
        value.items[last] = tag
        if value.elem_type == TAG_END:
            value.elem_type = tag.type_id  # 空列表（elem_type=TAG_End）首个元素定类型
        return
    if parent.type_id != TAG_COMPOUND:
        raise NbtError(
            f"路径 {path!r} 的父容器是 {TAG_NAMES.get(parent.type_id, parent.type_id)}，"
            "不是 TAG_Compound"
        )
    for index, (name, _child) in enumerate(parent.value):
        if name == last:
            parent.value[index] = (name, tag)  # 原位替换：键序不变 ⇒ dump 保序
            return
    raise NbtError(f"路径 {path!r} 在 {parent_path or '<root>'} 处缺少键 {last!r}")


def set_int(node: Node | Tag, path: str, value: int) -> None:
    """只改 `path` 处 `TAG_Int` 的 `value`（类型号必须是 `TAG_Int`）。

    `TAG_Byte` / `TAG_Short` 也装得下小整数，但把类型号悄悄改掉会让同一字段在
    两份存档里类型不同；本函数**只**接受 `TAG_Int`，别的一律 `NbtError`。
    用途：讲台 `Page` 指针在插入溢出页后按偏移量修正（caveat）。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise NbtError(f"set_int 需要 int，收到 {type(value).__name__}")
    if not -(2**31) <= value < 2**31:
        raise NbtError(f"set_int 的值 {value} 超出 TAG_Int 范围")
    target = get_path(node, path)
    if target.type_id != TAG_INT:
        raise NbtError(
            f"路径 {path!r} 指向 {TAG_NAMES.get(target.type_id, target.type_id)}，"
            "不是 TAG_Int"
        )
    target.value = int(value)


def clone(node: Node) -> Node:
    """结构克隆：返回一棵新树，容器逐层复制，标量（int / float / str / bytes / tuple）共享。

    用途是**缓存隔离**：`apply.Reader` 把解析结果当成只读模板反复复用，写回方改的必须
    是克隆体，否则模板会变成「上一次改过的样子」，同一文件第二次 `plan_file` 就会读到
    假值（第 4 道闸门对同一文件逐组复用同一个 `Reader`）。

    保序、保类型号：`dump(clone(n)) == dump(n)`。
    """
    return Node(node.name, None if node.tag is None else _clone_tag(node.tag))


def _clone_tag(tag: Tag) -> Tag:
    type_id = tag.type_id
    if type_id == TAG_LIST:
        value = tag.value
        return Tag(
            TAG_LIST, ListValue(value.elem_type, [_clone_tag(item) for item in value.items])
        )
    if type_id == TAG_COMPOUND:
        return Tag(TAG_COMPOUND, [(name, _clone_tag(child)) for name, child in tag.value])
    # 8 / 1 / 2 / 3 / 4 / 5 / 6 / 7 / 11 / 12 的载荷不可变，直接共享
    return Tag(type_id, tag.value)


def iter_strings(node: Node | Tag, prefix: str = "") -> Iterator[Tuple[str, str]]:
    """深度优先遍历所有 `TAG_String`，产出 `(path, value)`。

    扫描顺序口径：同一层键名按字典序、数组下标升序。
    """
    yield from _walk_strings(_as_tag(node), prefix)


def _walk_strings(tag: Tag, path: str) -> Iterator[Tuple[str, str]]:
    type_id = tag.type_id
    if type_id == TAG_STRING:
        yield (path, str(tag.value))
    elif type_id == TAG_COMPOUND:
        for name, child in sorted(tag.value, key=lambda pair: pair[0]):
            child_path = f"{path}.{name}" if path else name
            yield from _walk_strings(child, child_path)
    elif type_id == TAG_LIST:
        for index, child in enumerate(tag.value.items):
            yield from _walk_strings(child, f"{path}[{index}]")


# --------------------------------------------------------------------------
# 构造辅助（写回与测试共用）
# --------------------------------------------------------------------------


def make_string(value: str) -> Tag:
    return Tag(TAG_STRING, value)


def make_int(value: int) -> Tag:
    return Tag(TAG_INT, int(value))


def make_compound(pairs: Sequence[Tuple[str, Tag]]) -> Tag:
    return Tag(TAG_COMPOUND, list(pairs))


def make_list(elem_type: int, items: Sequence[Tag]) -> Tag:
    return Tag(TAG_LIST, ListValue(elem_type, list(items)))
