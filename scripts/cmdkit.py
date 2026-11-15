"""命令文本提取与**整行重建**纯函数（规格 4.5 / 8.4 / A.3 / A.4 / A.5 / 8.5）。

职责边界（3.4）：

* 本模块只做「行 → 骨架 / 字面量列表」与「行 + 新文本 → 新行」的**纯函数**变换，
  **不读文件、不写文件、不改入参**（8.8 落盘协议属 `apply`）。
* `skeleton()` 是 4.5 行骨架的**唯一定义式**：把每个字符串字面量的**内容**换成哨兵
  `\\x00`、保留引号字符本身；裸文本（`say …` 的整段）整段换成哨兵。骨架只由结构
  决定，与字面量取值无关（4.5 性质 1）。
* `scan_line()` 是「一行里有哪些字面量、各属哪个键」的唯一实现；`detect` 用它建
  `Entry`，`apply` 用 `rebuild_line()` 一次性重建整行（8.4：**不得逐条重建**）。
* `rebuild_line()` 满足 5.5 #4 的往返恒等式：
  `rebuild_line(line, [l["text"] for l in scan_line(line)["literals"]]) == line`。

解析口径（写死在本模块，不得另立一套）：

1. `family` 由 `registry.COMMAND_PATTERNS`（A.3 七条，原样对照）**前缀**匹配，另加
   `say` / `give` / `setblock` 三条自有前缀；前导 `/` 与空白只影响前缀判定、不改行内
   偏移（K1 / D33）。前缀未命中时查 `registry.COMMAND_FAMILIES`（与 `check` 第 2 道
   census 同源，I8）：已登记的族一律「已认出」，`structural` 族 0 字面量、
   `component` 族走通用扫描器；**完全未登记**才 ⇒ `family="other"`、
   `recognized=False`、`literals=[]`。
2. 字面量由**手写单遍扫描器**收集（不用正则切引号）：状态机跟踪 `"` / `'` 与转义，
   每结束一个字符串回看它的键名（`"key":` / `key:` / `key=` 三种形态），键名落在
   `registry.INLINE_TEXT_KEYS ∪ registry.ARRAY_TEXT_KEYS` 才收；数组元素继承容器键。
   `translate` 键的值与 `LastOutput` **一律不收**（8.5）。
3. **位置参数（A.3 七条正则的存在理由）**：`team` / `bossbar` / `scoreboard` / `title`
   四族的显示名是**没有键名**的位置参数，须按 A.3 切出的 `rest` 单独收：
   `rest` 为空 ⇒ 0 条（`team add red` 不带显示名是合法写法）；`rest` 以 `{` / `[` /
   `"` / `'` 开头 ⇒ 走组件键名路径；否则整段裸文本作为一个字面量收（`quote=None`）。
4. `say` 之后整段为一个裸字面量（不解析引号、不收选择器）。
5. `hoverEvent` / `hover_event` 的 `value` 与主 `text` 同收（9.2 #4）。
6. `setblock … messages:[…]`、`title … subtitle …` 等的宽度按 A.5 归键。
7. 深度优先、按源码出现顺序编号 `slot`；同一字面量只收一次（9.2 #6）。
8. 骨架对「位置参数的裸文本」同样掩码 —— 否则改显示名会改行身份（4.5 性质 1）。

自测：`python scripts/cmdkit.py`，全过打印 `PASS cmdkit` 并以 0 退出。
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import registry

#: 4.5 骨架哨兵：字面量内容一律替换成它（`\x00` 不会出现在合法命令文本里）。
SENTINEL = "\x00"

#: A.3 之外的三条自有前缀（`say` 纯文本、`give` / `setblock` 的组件/SNBT 参数）。
EXTRA_PATTERNS: Sequence[tuple] = (
    (r"\bsay\s+", "say"),
    (r"\bgive\s+", "give"),
    (r"\bsetblock\s+", "setblock"),
)

#: A.3 `title` 族的模式参数（决定默认宽度档，A.5）。
_TITLE_MODE = re.compile(r"^\s*title\s+\S+\s+(title|subtitle|actionbar)\s+", re.IGNORECASE)

#: A.4 可收键集合：`INLINE_TEXT_KEYS ∪ ARRAY_TEXT_KEYS`（`with` 已在后者内）。
COLLECT_KEYS: frozenset = frozenset(registry.INLINE_TEXT_KEYS) | frozenset(
    registry.ARRAY_TEXT_KEYS
)

#: 8.5：这些键的值是翻译键 / 命令输出快照，**不得 patch**。
NEVER_COLLECT_KEYS: frozenset = frozenset({"translate", "LastOutput"})

#: `hoverEvent` / `hover_event` 下的 `value` 属悬停文本（9.2 #4）。
HOVER_CONTAINERS: frozenset = frozenset({"hoverEvent", "hover_event"})

#: A.5 宽度档：键 → 档位（`text` 等没列的键取 family 的默认档）。
WIDTH_BY_KEY: Dict[str, str] = {
    "messages": "sign_line",
    "item_name": "name",
    "custom_name": "name",
    "CustomName": "name",
    "pages": "book",
    "title": "title",
    "subtitle": "subtitle",
    "actionbar": "none",
}

#: T05/R19：命令写牌 / 写书族。施工单原文是「`setblock/fill` 里 …」，其中 `fill`
#: 已归 structural（`registry.COMMAND_FAMILIES`，0 字面量），实际到不了宽度判定；
#: 列在这里只为与施工单措辞对齐，不是第二套行为。
#: 真图形态：`setblock … crimson_wall_sign{front_text:{…,messages:["",{text:"METALLIC",
#: bold:1b,…}]}}` —— `text` 字面量的**直接容器**是无键内层 compound（`container=None`），
#: 自身键 `text` 又不在 `WIDTH_BY_KEY`，于是落到族默认档 `none` ⇒ V3 完全不查宽度，
#: 运行时被英文整面覆盖无人知晓。按 A.5 给 `sign`（88px / 4 行 / hard）与 `book`
#: 档（`layout.LIMITS` 既有数值，接 `checks_wrapped_lines()` 的折行判据；
#: book 档是 112px/14 行 —— D35 有意定案不改 114，见 layout.py 自测）。
CMD_SIGN_BOOK_FAMILIES: frozenset = frozenset({"setblock", "fill"})

#: T05/R19：容器键 → 宽度档（只对 `CMD_SIGN_BOOK_FAMILIES` 生效）。
#: `messages` 数组（告示牌 front_text/back_text 的消息，含 `{text:…}` 复合元素）按
#: 整面档 `sign`；`pages` 数组（成书页，含 `{raw:…}` 复合元素）按 `book`。
#: 直接引号元素（`messages:['Hello']` / `pages:['"…"']`）键本身在 `WIDTH_BY_KEY`
#: （`sign_line` / `book`），优先走原有路径，行为不变 —— 施工单「none → sign」
#: 只针对原先落到 `none` 的复合元素。
CONTAINER_WIDTH_TIERS: Dict[str, str] = {"messages": "sign", "pages": "book"}

#: 键名可带命名空间前缀（`minecraft:item_name`），归宽度时剥掉（A.2 预筛词同形）。
_NAMESPACE = re.compile(r"^minecraft:")

#: A.3 里「显示名是**位置参数**」的四族（其文本参数没有键名，不能按键名过滤）。
POSITIONAL_FAMILIES: frozenset = frozenset({"team", "bossbar", "scoreboard", "title"})

#: 主参数**本身就是组件**的族（`tellraw <目标> <组件>`）。这些族的裸引号串
#: （`tellraw @a "纯文本"`）是组件本体，不是「碰巧带引号的裸词」—— I-13 的补收
#: 只看 `[`/`{`，漏掉了这种合法写法（I-20，真图审计 A 桶实证）。
COMPONENT_ARG_FAMILIES: frozenset = frozenset({"tellraw"})

#: 组件形态的开头字符：`{` / `[`。**引号不算**——引号只是「文本的边界」，
#: `title @p title "X"` 是位置参数的**引号写法**，不是 JSON 组件（I-19）。
#: 把 `"`/`'` 算进来会让 `_positional_span()` 早退、退回键名扫描器，整条静默丢失。
_COMPONENT_HEADS = "{["

#: 单引号 / 双引号包住的「组件字符串」：`item_name='"Magic Wand"'`（9.2 #5）。
_INNER_QUOTED = re.compile(r"^([\"'])(.*)\1$", re.DOTALL)


class CmdkitError(Exception):
    """调用参数错误（字面量个数不符等）。"""


@dataclass
class Literal:
    """一个已提取的字符串字面量（内部结构；对外只暴露 5 个键）。"""

    slot: int
    key: str | None
    text: str
    quote: str | None
    start: int
    end: int
    cstart: int
    cend: int
    wrap: str | None = None
    container: str | None = None
    collected: bool = True
    width_override: str | None = None
    #: T05/R19：最近一个**带键**的祖先容器键。`messages:[{text:"X"}]` 里 `text` 的
    #: 直接容器是无键内层 compound（`container=None`），`outer` 回溯到 `messages`；
    #: `_width_of()` 靠它判「这条字面量运行时会写进牌面 / 书页」。只读不回写，
    #: 不参与 `as_public()` 输出与骨架 / 重建（8.4 的行为零变化）。
    outer: str | None = None
    #: 引号是否闭合（8.4 Q：`False` ⇒ 该字面量一路吞到行尾仍未收引号）。
    closed: bool = True

    def as_public(self, width: str) -> dict:
        """对外的 5 键形态（`detect` / `apply` 只依赖这 5 个键）。"""
        return {
            "slot": self.slot,
            "key": self.key,
            "text": self.text,
            "quote": self.quote,
            "width": width,
        }


# --------------------------------------------------------------------------
# 转义
# --------------------------------------------------------------------------


def _unescape(raw: str) -> str:
    """命令串内容解码：只认 `\\\\ \\" \\' \\n \\t \\r`，其余转义原样保留。"""
    out: List[str] = []
    index = 0
    length = len(raw)
    while index < length:
        char = raw[index]
        if char == "\\" and index + 1 < length:
            nxt = raw[index + 1]
            if nxt in "\\\"'":
                out.append(nxt)
                index += 2
                continue
            if nxt == "n":
                out.append("\n")
                index += 2
                continue
            if nxt == "t":
                out.append("\t")
                index += 2
                continue
            if nxt == "r":
                out.append("\r")
                index += 2
                continue
        out.append(char)
        index += 1
    return "".join(out)


def escape_text(text: str, quote: str | None) -> str:
    """按引号风格转义（**只输出内容，不加引号**）。

    * `quote` 为 `"` / `'`：`\\` → `\\\\`、引号本身 → `\\<quote>`、换行 → `\\n`、制表 → `\\t`；
    * `quote is None`（`say` 裸文本）：只处理换行，不加引号、不转义反斜杠。

    与 `_unescape()` 对已知识别的转义互为逆运算；未知转义（如 `\\u00e9`）由
    `rebuild_line()` 的原样回写路径保真（见 `rebuild_line` 的文档）。
    """
    body = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if quote is None:
        return body.replace("\n", "\\n")
    body = body.replace("\\", "\\\\")
    body = body.replace(quote, "\\" + quote)
    body = body.replace("\n", "\\n").replace("\t", "\\t")
    return body


# --------------------------------------------------------------------------
# 词法扫描（手写单遍状态机）
# --------------------------------------------------------------------------


def _peek_significant(text: str, index: int) -> str | None:
    """跳过空格后返回下一个字符（用于判定「这是键还是值」）。"""
    while index < len(text) and text[index] in " \t":
        index += 1
    return text[index] if index < len(text) else None


#: 裸值扫描的终止字符集：结构分隔符（含开括号）+ 引号 + 键值分隔符。
_BARE_STOP = frozenset(',}][{ \t"\'):=')


def _scan_literals(
    line: str,
    start: int,
    stop: int,
    key_spans: List[tuple] | None = None,
    component_root: bool = False,
) -> List[Literal]:
    """从 `start` 扫到 `stop`，返回这段里**全部**字符串字面量（含未收的）。

    `collected` 标记该字面量是否在可收键集合内；`skeleton()` 用全部字面量，
    `scan_line()` 只用 `collected` 的。

    `key_spans` 非 `None` 时，顺手把**键名区间的 `(start, end)`** 追加进去
    （8.4 的 M 判据要知道「键」也是引号单元）。这是同一次扫描的第二项输出，
    不构成第二套引号识别（I8）。

    `component_root`（I-13）为真表示这段是**组件本体**（`[/{` 已出现）：组件数组的
    裸串元素（`tellraw @a ["",{"text":"a"}, "：中文…"]` 里的第三个）没有键名，
    靠键名过滤永远收不到，交给 `_make_token` 按「无键且祖先全无键」补收。
    """
    tokens: List[Literal] = []
    stack: List[Dict[str, object]] = []
    pending_key: str | None = None
    index = start

    while index < stop:
        char = line[index]

        if char in "{[":
            stack.append({"open": char, "key": pending_key})
            pending_key = None
            index += 1
            continue

        if char in "}]":
            if stack:
                stack.pop()
            pending_key = None
            index += 1
            continue

        if char in ",;":
            pending_key = None
            index += 1
            continue

        if char in " \t":
            index += 1
            continue

        if char in "\"'":
            quote = char
            cursor = index + 1
            closed = False
            while cursor < stop:
                if line[cursor] == "\\" and cursor + 1 < stop:
                    cursor += 2
                    continue
                if line[cursor] == quote:
                    closed = True
                    break
                cursor += 1
            content_end = cursor if closed else stop
            raw_end = cursor + 1 if closed else stop
            raw_content = line[index + 1 : content_end]
            decoded = _unescape(raw_content)

            is_key = _peek_significant(line, raw_end) in (":", "=")
            if is_key:
                if key_spans is not None:
                    key_spans.append((index, min(raw_end, stop)))
                pending_key = decoded
                index = raw_end
                while index < stop and line[index] in " \t":
                    index += 1
                if index < stop and line[index] in ":=":
                    index += 1
                continue

            tokens.append(
                _make_token(
                    line=line,
                    slot=len(tokens),
                    key=pending_key,
                    text=decoded,
                    quote=quote,
                    start=index,
                    end=raw_end,
                    cstart=index + 1,
                    cend=content_end,
                    stack=stack,
                    closed=closed,
                    component_root=component_root,
                )
            )
            pending_key = None
            index = raw_end
            continue

        # 裸值（SNBT 里未加引号的字符串 / 数字 / 选择器）：到任何分隔符为止
        cursor = index
        while cursor < stop and line[cursor] not in _BARE_STOP:
            cursor += 1
        word = line[index:cursor]
        if not word:
            # 落单的 `:` / `=` / `)`：跳过单字符，不动 pending_key
            index += 1
            continue
        if cursor < stop and line[cursor] in ":=":
            pending_key = word
            index = cursor + 1
            while index < stop and line[index] in " \t":
                index += 1
            continue
        tokens.append(
            _make_token(
                line=line,
                slot=len(tokens),
                key=pending_key,
                text=word,
                quote=None,
                start=index,
                end=cursor,
                cstart=index,
                cend=cursor,
                stack=stack,
                component_root=component_root,
            )
        )
        pending_key = None
        index = cursor if cursor > index else index + 1

    return tokens


def _make_token(
    line: str,
    slot: int,
    key: str | None,
    text: str,
    quote: str | None,
    start: int,
    end: int,
    cstart: int,
    cend: int,
    stack: Sequence[Dict[str, object]],
    closed: bool = True,
    component_root: bool = False,
) -> Literal:
    """构造一个字面量：套用「数组元素继承容器键」与「组件字符串剥一层引号」。"""
    container_key = None
    if stack:
        raw_key = stack[-1].get("key")
        container_key = raw_key if isinstance(raw_key, str) else None

    # T05/R19：向栈底回溯最近一个带键的祖先帧。内层 `{text:…}` compound 无键，
    # 但它外层的 `messages:[…]` / `pages:[…]` 帧有 —— 这就是「这条字面量属于哪个
    # 数组」的唯一可靠判据（只读，不改 `container` 的既有语义）。
    outer_key: str | None = None
    for frame in reversed(stack):
        frame_key = frame.get("key")
        if isinstance(frame_key, str) and frame_key:
            outer_key = frame_key
            break

    effective_key = key
    if effective_key is None and container_key in registry.ARRAY_TEXT_KEYS:
        effective_key = container_key

    # I-16：hover 的 `value` 算不算可见文本取决于同层 `action`（只有 show_text 才有文本）。
    # 记在容器帧上：字面量按出现顺序构造，`action` 总在 `value` 之前。
    if key == "action" and stack and stack[-1].get("key") in HOVER_CONTAINERS:
        stack[-1]["action"] = text

    wrap: str | None = None
    inner_text = text
    match = _INNER_QUOTED.match(text)
    if match and quote is not None:
        candidate = match.group(2)
        marker = match.group(1)
        if marker not in candidate.replace("\\" + marker, ""):
            wrap = marker
            inner_text = _unescape(candidate)

    bare_key = _NAMESPACE.sub("", effective_key) if effective_key else None
    collected = bool(effective_key) and (
        effective_key in COLLECT_KEYS or (bare_key in COLLECT_KEYS if bare_key else False)
    )
    if effective_key in NEVER_COLLECT_KEYS:
        collected = False
    if effective_key == "value" and container_key is not None:
        if container_key in HOVER_CONTAINERS:
            action = stack[-1].get("action") if stack else None
            # I-16：`show_item` / `show_entity` 的 value 是 SNBT 物品/实体串，不是文本
            collected = action is None or action == "show_text"
        else:
            collected = False
    elif effective_key == "value":
        collected = False

    # I-13：组件本体里的**无键引号串**（`tellraw @a ["",{"text":"a"}, "：…"]` 的
    # 第三个元素）没有键名可继承，只能按「自身与全部祖先帧都无键」认。只认引号串：
    # `execute` 这类组件族的裸词（`stone` / `0` / `@e`）满地都是，放进来只是噪音。
    if (
        not collected
        and component_root
        and quote is not None
        and text.strip()
        and key is None
        and all(frame.get("key") is None for frame in stack)
    ):
        collected = True

    return Literal(
        slot=slot,
        key=effective_key,
        text=inner_text,
        quote=quote,
        start=start,
        end=end,
        cstart=cstart,
        cend=cend,
        wrap=wrap,
        container=container_key,
        outer=outer_key,
        collected=collected,
        closed=closed,
    )


# --------------------------------------------------------------------------
# family 判定
# --------------------------------------------------------------------------

_COMPILED_PATTERNS = tuple(
    (re.compile(pattern, re.IGNORECASE), family) for pattern, family, _note in registry.COMMAND_PATTERNS
) + tuple((re.compile(pattern, re.IGNORECASE), family) for pattern, family in EXTRA_PATTERNS)

#: `say` 的行首前缀（A.3 之外，9.2 #2）。
_SAY_PATTERN = re.compile(r"^\s*say\s+", re.IGNORECASE)


def _detect(line: str) -> tuple:
    """返回 `(family, mode, region_start)`；`mode` 只对 `title` 族有意义。

    A.3 的正则以 `\\s+` 结尾，而 `team add red`（不带显示名）行尾没有空格；故匹配
    时在右侧补一个空格再匹配，`region` 夹回原行长度 —— 这样「合法但省略显示名」
    的写法也判为已识别、字面量为 0 条（不得因缺尾随空格掉进 `other`）。

    K1 / D33：

    * 命令方块 / `.mcfunction` 里常见的**前导斜杠**（`/tellraw …`、`/setblock …`）
      只影响前缀判定：把它从 `probe` 去掉，`region` 仍按**原文下标**返回（加上
      `lead + slash`），保证 `rebuild_line()` 逐字节保真、不吞掉斜杠。
    * A.3 / A.4 前缀未命中时改查 `registry.COMMAND_FAMILIES`（与 `check` 第 2 道
      census 同源，I8）：已登记的族一律判「已认出」，未登记的才落 `other`。
      `"pattern"` 类的合法子命令（`scoreboard players reset …`）判「已认出、无字面量」；
      `"component"` / `"structural"` 类把 `region` 落在首词之后交给 `_collect`。
    """
    text = line or ""
    stripped = text.lstrip()
    lead = len(text) - len(stripped)
    slash = 1 if stripped.startswith("/") else 0
    probe = stripped[slash:].rstrip() + " "
    # D46：`.mcfunction` 宏行（行首 `$`）。宏参数 `$(var)` 可以落在引号内或 NBT 里，
    # 剥掉 `$` 再当普通命令解析会把宏变量当字面量、写回时把命令撕开 —— 所以整体判
    # 「已认出、无字面量」，**不**做任何后续解析。region 取行尾 ⇒ `_collect` 见空 raw。
    if probe.startswith("$"):
        return registry.MACRO_FAMILY, None, len(text)
    for pattern, family in _COMPILED_PATTERNS:
        match = pattern.match(probe)
        if match is None:
            continue
        mode = None
        if family == "title":
            title_match = _TITLE_MODE.match(probe)
            mode = title_match.group(1).lower() if title_match else None
        return family, mode, min(lead + slash + match.end(), len(text))

    say_match = _SAY_PATTERN.match(probe)
    if say_match is not None:
        return "say", None, min(lead + slash + say_match.end(), len(text))

    first = registry.command_word(probe)
    # I-02：`family_class()` = 登记表 + 配置追加的 structural 词（不许另抄一张清单）
    known_class = registry.family_class(first)
    if known_class is None:
        return "other", None, 0
    if known_class == "pattern":
        # 已登记但 A.3 前缀未命中的合法子命令形态：已认出、无字面量。
        # region 取到行尾 ⇒ `_collect` 见空 raw ⇒ 0 条，绝不掉回 other。
        return first, None, len(text)
    # component / structural：region 落在首词之后（+1 吞掉分隔空白）
    return first, None, min(lead + slash + len(first) + 1, len(text))


def _positional_span(text: str, family: str, mode: str | None, region: int) -> tuple | None:
    """A.3 位置参数的字符区间；不适用时返回 `None`。

    返回 `(start, end, quote)`：`start`/`end` 覆盖整段（**含引号**），`quote` 为
    `None`（裸文本）或引号字符（整段被一对引号包住）。

    `rest` 为空（`team add red` 这类合法省略）或以组件（`{` / `[`）开头时返回
    `None` —— 前者 0 条、后者走键名路径。

    I-19：引号写法在这里解掉。只认「整段一对引号」：`"a" b`（多段）、`"a" + "b"`
    （引号中途闭合）、`""` / `"  "`（无可见文本）一律返回 `None`，交回通用扫描器
    —— 它们都不是「一条文本」，硬收会写出错误的边界或空条目。
    """
    if family not in POSITIONAL_FAMILIES:
        return None
    raw = text[region:]
    rest = raw.strip()
    if not rest or rest[0] in _COMPONENT_HEADS:
        return None
    lead = len(raw) - len(raw.lstrip())
    start = region + lead
    end = start + len(rest)
    body = text[start:end]
    if body[0] not in "\"'":
        return start, end, None
    match = _INNER_QUOTED.match(body)
    if match is None:
        return None
    quote, candidate = match.group(1), match.group(2)
    # 与 `_make_token()` 同一判据：引号若在中间提前闭合，就不是「整段一对引号」。
    if quote in candidate.replace("\\" + quote, ""):
        return None
    if not _unescape(candidate).strip():
        return None
    return start, end, quote


def _positional_key(family: str, mode: str | None) -> tuple:
    """位置参数的 `key` 与 `width`（A.3 各族参数名 / A.5 宽度档）。"""
    if family == "title":
        if mode == "subtitle":
            return "subtitle", "subtitle"
        if mode == "actionbar":
            return "actionbar", "none"
        return "title", "title"
    if family == "bossbar":
        return "name", "none"
    # team / scoreboard 的显示名
    return "display_name", "none"


def _filter_component_tokens(family: str, tokens: List[Literal]) -> List[Literal]:
    """K1 / D33：文本组件族丢掉空串字面量，避免把 `messages:['','','','']`
    之类的纯结构空槽误建成 `todo` 条目。`scan_line()` 与 `rebuild_line()` 都经
    `_collect()` 走本函数，过滤口径一致，整行重建仍逐字节保真（8.4）。
    """
    if registry.family_class(family) != "component":
        return tokens
    return [token for token in tokens if str(token.text).strip()]


#: P0-C：`data … storage …` 的形态前缀（`modify` / `merge` 才可能带字面量值；
#: `get` / `remove` 不写值）。
_STORAGE_CMD = re.compile(r"^\s*(?:modify|merge)\s+storage\s", re.IGNORECASE)


def _collect_storage_bare(family: str, text: str, region: int, tokens: List[Literal]) -> List[Literal]:
    """P0-C：`data … storage … set value "纯文本"` 的**裸字符串**取值。

    为什么只有这一种形态需要补：

    * `data merge storage <id> {text:"…"}` 这种**带 SNBT 包裹**的写法，键名 `text`
      本来就进 `COLLECT_KEYS`，早已被 `data` 族的通用扫描器收走（P0-A 已核实）；
    * 真正漏的是**裸字符串**：`data modify storage <id> <path> set value "纯文本"` ——
      它的键名是 SNBT 关键字 `value`，而 `value` 只在 `hoverEvent` / `hover_event`
      容器下才 collected（9.2 #4 的悬停文本口径），所以这条值一直被丢掉。

    判据刻意**只看键名 `value` + 引号存在**：不按「值像不像文本」去猜，长度/字符判定交给
    `classify.looks_text()`（I8 单一来源）—— 本函数只负责「让它有机会被判定」。
    """
    if family != "data":
        return tokens
    if not _STORAGE_CMD.match(text[region:]):
        return tokens
    previous: Literal | None = None
    for token in tokens:
        # `set value "…"` / `insert 0 value "…"` / `append value "…"`：
        # `value` 是 SNBT 关键字（裸词、无引号、后面不跟 `:`），它的下一个字面量
        # 才是真正被写进去的值。`merge storage <id> {…}` 走键名路径，不在这里。
        if (
            previous is not None
            and previous.quote is None
            and previous.key is None
            and str(previous.text) == "value"
            and token.quote is not None
        ):
            token.collected = True
        previous = token
    return tokens


def _collect(text: str, family: str, mode: str | None, region: int) -> List[Literal]:
    """组件入口：按键名过滤的组件路径 + A.3 位置参数路径（唯一实现）。

    `scan_line()` 与 `rebuild_line()` 必须共用本函数，否则「扫到的」与「重建的」
    字面量集合会分叉（8.4 整行重建的前提）。

    K1 / D33：`structural` 族（纯结构命令、无玩家可见文本）直接 0 字面量；
    `component` 族复用既有通用扫描器并过滤空串，不新造逐族重建器。
    P0-C：`data … storage …` 的裸字符串值额外补收（见 `_collect_storage_bare()`）——
    必须在**过滤 `collected` 之前**跑，否则那条 `value` 早被丢掉了。
    """
    if family in ("other", "say") or family == registry.MACRO_FAMILY:
        return []
    if registry.family_class(family) == "structural":
        return []
    raw = text[region:]
    if not raw.strip():
        return []

    # I-13：这段里有组件本体（`[/{`）才启用「无键引号串」补收 —— 没有数组/对象语义的
    # 位置参数字面量不会走到这里，故不按族再划一次线（`tellraw` 归 pattern 也带组件）。
    # I-20：`tellraw <目标> <组件>` 的主参数**就是**组件，裸引号串同样算组件本体。
    component_root = "[" in raw or "{" in raw or family in COMPONENT_ARG_FAMILIES

    def _picked(all_tokens: List[Literal]) -> List[Literal]:
        """补收 storage 裸串 ⇒ 只留 collected ⇒ 组件族再滤空串（顺序不可换）。"""
        _collect_storage_bare(family, text, region, all_tokens)
        return _filter_component_tokens(
            family, [token for token in all_tokens if token.collected]
        )

    if raw.strip()[0] in _COMPONENT_HEADS:
        return _picked(_scan_literals(text, region, len(text), component_root=component_root))

    span = _positional_span(text, family, mode, region)
    if span is None:
        return _picked(_scan_literals(text, region, len(text), component_root=component_root))
    start, end, quote = span
    key, width = _positional_key(family, mode)
    # I-19：引号写法取内层（`_unescape` 与 `_scan_literals` 同一套解码），重建时由
    # `escape_text(body, quote)` 按原引号风格加回，字节保真不受影响。
    value = _unescape(text[start + 1 : end - 1]) if quote else text[start:end]
    return [
        Literal(
            slot=0,
            key=key,
            text=value,
            quote=quote,
            start=start,
            end=end,
            cstart=start + 1 if quote else start,
            cend=end - 1 if quote else end,
            collected=True,
            width_override=width,
        )
    ]


def _default_width(family: str, mode: str | None) -> str:
    """A.5：`title` 族按模式参数取档，其余族默认 `none`（`actionbar` 不进表）。"""
    if family == "title":
        return {"title": "title", "subtitle": "subtitle"}.get(str(mode), "none")
    return "none"


def _width_of(literal: Literal, family: str, mode: str | None) -> str:
    """位置参数显式给档优先；否则键优先（`messages` → `sign_line`）；再否则族默认档。

    T05/R19 增补一层：`setblock`（`fill` 归 structural，见 `CMD_SIGN_BOOK_FAMILIES`）
    里 `messages:[{text:"…"}]` / `pages:[{raw:"…"}]` 的**复合元素**——自身键
    （`text` / `raw`）不在 `WIDTH_BY_KEY`，原先落到族默认 `none` ⇒ V3 完全不查宽度。
    这类字面量的归属用 `container` / `outer`（最近带键祖先）判：落在 `messages`
    ⇒ `sign`，落在 `pages` ⇒ `book`（施工单 T05：`none → sign` / `book`）。
    """
    if literal.width_override:
        return literal.width_override
    key = literal.key or ""
    bare = _NAMESPACE.sub("", key)
    if key in WIDTH_BY_KEY:
        return WIDTH_BY_KEY[key]
    if bare in WIDTH_BY_KEY:
        return WIDTH_BY_KEY[bare]
    if family in CMD_SIGN_BOOK_FAMILIES:
        for candidate in (literal.container, literal.outer):
            if not candidate:
                continue
            tier = CONTAINER_WIDTH_TIERS.get(candidate) or CONTAINER_WIDTH_TIERS.get(
                _NAMESPACE.sub("", candidate)
            )
            if tier:
                return tier
    return _default_width(family, mode)


# --------------------------------------------------------------------------
# 公开 API
# --------------------------------------------------------------------------


#: P1-D：选择器实体引用（`@e[...]` / `@a[...]` 里的 `name=` 与 `nbt={CustomName:...}`）。
#: 被引用的名字若被翻掉，红石 / 交易 / `clear` / `kill` 这些按名匹配的命令会全部落空。
_SELECTOR = re.compile(r"@[a-z]\[(?:[^\[\]]|\[[^\[\]]*\])*\]", re.IGNORECASE)
#: `name=Guide` / `name="Guide"`（选择器参数，不是 NBT 键）。
_SELECTOR_NAME = re.compile(r"(?<![\w.])name\s*=\s*(\"[^\"]*\"|'[^']*'|[^,\]\s]+)")
#: `nbt={...CustomName:...}` —— 先切 `nbt=` 的值，再在值里找 `CustomName`。
_SELECTOR_NBT = re.compile(r"(?<![\w.])nbt\s*=\s*\{", re.IGNORECASE)
_CUSTOM_NAME_KEY = re.compile(
    r"(?<![\w.])CustomName\s*[:=]\s*(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*')"
)


#: `_unquote()` 最多剥几层引号。
#:
#: 为什么是 2 而不是 1：SNBT 里 `CustomName` 的值是**字符串化的 JSON 组件**，写法是
#: 单引号包双引号 —— `nbt={CustomName:'"Guard Benzilla"'}``（P1-D）。只剥一层会留下
#: `"Guard Benzilla"`，而条目 `original` 是从 NBT 读出的裸文本 `Guard Benzilla`，
#: `classify._is_coupled()` 的集合成员判定就永远不成立 ⇒ 保护静默失效。
#:
#: 为什么必须设上限：无限剥会把真带引号的原文剥空（真图有 96 条 `'" "'` 单空格形态，
#: 剥一层应得 `" "`，剥两层得 ` `，再剥就没了）。
_UNQUOTE_MAX_DEPTH = 2


def _unquote(raw: str) -> str:
    """去掉配对的引号并解转义；最多剥 `_UNQUOTE_MAX_DEPTH` 层。

    不带引号时原样返回。`'\"X\"'`（SNBT 字符串化 JSON）会剥成 `X`；
    `"X"` 与 `'X'` 各剥成 `X`。
    """
    text = (raw or "").strip()
    for _ in range(_UNQUOTE_MAX_DEPTH):
        if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
            text = _unescape(text[1:-1])
        else:
            break
    return text


def _component_text_of(value: str) -> str:
    """把选择器里 `CustomName` 的值折成**条目原文**该有的形态（P1-D）。

    选择器里 `CustomName` 有三种写法，但条目 `original` 只有一个形态（裸文本）：

    * `CustomName:"Guide"` —— 裸字符串，`_unquote` 后即原文；
    * `CustomName:{text:"Guide"}` —— 组件 compound，`text` 才是原文；
    * `CustomName:'{"text":"Guide"}'` —— **字符串化的 JSON 组件**（常见于 mcfunction）。

    第三种如果只剥引号，得到的是 `{"text":"Guide"}` 整串，而条目原文是 `Guide` ——
    `classify._is_coupled()` 的集合成员判定永远不成立，保护静默失效。所以这里把
    JSON 解析一次、取 `text`（缺 `text` 时退 `translate` 之外的第一个能用的字段）。

    解析失败就原样返回：宁可漏保护，也不要因为选择器写坏而抛异常中断整图扫描。
    """
    text = _unquote(value)
    head = text.lstrip()
    if not head.startswith("{"):
        return text
    try:
        parsed = json.loads(head)
    except (ValueError, TypeError):
        return text
    if isinstance(parsed, str):
        return parsed
    if isinstance(parsed, dict):
        leaf = parsed.get("text")
        if isinstance(leaf, str):
            return leaf
        # 无 `text` 的组件（如只有 `extra`）：把所有可见文本拼起来，够用于成员判定。
        parts = []
        for item in parsed.get("extra") or []:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        if parts:
            return "".join(parts)
    return text


def _balanced_object(text: str, start: int) -> str:
    """从 `text[start] == "{"` 起做括号配对，返回含花括号的子串（跳过字符串）。"""
    depth = 0
    in_string = False
    quote = ""
    escaped = False
    index = start
    while index < len(text):
        ch = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                in_string = False
        elif ch in "\"'":
            in_string = True
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
        index += 1
    return text[start:]


def selector_coupled_names(line: str) -> List[str]:
    """P1-D：该行所有选择器里**被引用的实体名**（去重、保首次出现顺序）。

    覆盖两种写法：

    * `@e[name=Guide]` / `@e[name="Guide"]` —— 选择器的 `name` 参数；
    * `@e[nbt={CustomName:"Guide"}]` / `nbt={CustomName:{text:"Guide"}}` —— NBT 里的
      `CustomName`。组件形态取 `text` 值；纯字符串形态取字面量。

    返回的是**被引用的原文**，由 `classify` 拿来与 `CustomName` 条目的 `original` 比对，
    命中即判 `kept / coupled`（不翻）。本函数只做提取，不做任何「该不该翻」判断（I8）。
    """
    text = line or ""
    if "@" not in text:
        return []
    found: List[str] = []
    seen: set = set()

    def _add(value: str) -> None:
        # `_component_text_of` 把「字符串化 JSON 组件」折成裸文本，与条目 `original` 同形
        # （见该函数 docstring：不折会让 `classify._is_coupled()` 的集合判定永远不成立）。
        name = _component_text_of(value).strip()
        if name and name not in seen:
            seen.add(name)
            found.append(name)

    for selector in _SELECTOR.finditer(text):
        body = selector.group(0)
        for match in _SELECTOR_NAME.finditer(body):
            _add(_unquote(match.group(1)))
        for match in _SELECTOR_NBT.finditer(body):
            obj = _balanced_object(body, match.end() - 1)
            for name_match in _CUSTOM_NAME_KEY.finditer(obj):
                _add(_unquote(name_match.group(1)))
            # 组件形态 `CustomName:{text:"…"}`：再在 CustomName 的值里找 text
            for name_match in re.finditer(
                r"(?<![\w.])CustomName\s*:\s*\{", obj
            ):
                inner = _balanced_object(obj, name_match.end() - 1)
                for text_match in re.finditer(
                    r"(?<![\w.])text\s*:\s*(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*')",
                    inner,
                ):
                    _add(_unquote(text_match.group(1)))
    return found


def skeleton(line: str) -> str:
    """4.5 行骨架：每个字符串字面量的**内容**换成 `\\x00`，引号字符保留。

    `say` 之后整段裸文本整段换成哨兵（无引号）；已含哨兵的串再次调用结果不变
    （幂等）。骨架只由结构决定，与字面量取值无关（4.5 性质 1）。
    """
    text = line or ""
    family, mode, region = _detect(text)
    if family == "say":
        # `say` 之后整段是一个裸字面量（9.2 #2），整段换成哨兵
        return text[:region] + SENTINEL
    # 其余族（含未识别的 other）都按结构替换字符串值，键名保持原样
    spans = [
        (token.cstart, token.cend)
        for token in _scan_literals(text, 0, len(text))
        if token.quote is not None
    ]
    bare = _positional_span(text, family, mode, region)
    if bare is not None and bare[2] is None:
        # 位置参数的裸文本同样进骨架：否则改显示名会改行身份（4.5 性质 1）。
        # 引号写法**不用补**：`_scan_literals` 已按内容区间掩码，再追加会出两个哨兵。
        spans.append((bare[0], bare[1]))
    spans.sort()

    pieces: List[str] = []
    cursor = 0
    for start, end in spans:
        pieces.append(text[cursor:start])
        pieces.append(SENTINEL)
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def skeleton_hash(line_or_skeleton: str) -> str:
    """4.5 行身份：`sha1(骨架)[:8]`。

    入参可以是原始行，也可以已经是骨架（`skeleton()` 幂等，重复施加无副作用），
    因此 `skeleton_hash(line) == skeleton_hash(skeleton(line))`。
    """
    shape = skeleton(line_or_skeleton or "")
    return hashlib.sha1(shape.encode("utf-8")).hexdigest()[:8]


def scan_line(line: str) -> dict:
    """提取一行里的可译字面量（纯函数，不改入参、不写文件）。

    返回 `{"family", "skeleton", "literals", "recognized"}`；`literals` 的元素为
    `{"slot", "key", "text", "quote", "width"}`，`slot` 按字面量在行内出现顺序从 0 起。
    只有**完全未登记**的族返回空列表 + `recognized=False`；`execute … run tellraw …`
    这类嵌套命令自 K1 / D33 起判为已认出，并把内嵌组件里的可见文本一并按通用扫描器收出。
    """
    text = line or ""
    family, mode, region = _detect(text)
    recognized = family != "other"
    if not recognized:
        return {
            "family": "other",
            "skeleton": skeleton(text),
            "literals": [],
            "recognized": False,
        }

    if family == "say":
        body = text[region:]
        literals = (
            [
                {
                    "slot": 0,
                    "key": "say",
                    "text": body.strip(),
                    "quote": None,
                    "width": "none",
                }
            ]
            if body.strip()
            else []
        )
    else:
        tokens = _collect(text, family, mode, region)
        literals = [token.as_public(_width_of(token, family, mode)) for token in tokens]
        for order, item in enumerate(literals):
            item["slot"] = order

    return {
        "family": family,
        "skeleton": skeleton(text),
        "literals": literals,
        "recognized": True,
    }


def rebuild_line(line: str, new_texts: Sequence[str]) -> str:
    """按 `scan_line(line)["literals"]` 的顺序整行重建（8.4：**一次重构整行**）。

    * `len(new_texts)` 必须等于字面量个数，否则抛 `CmdkitError`；
    * 保持原引号风格与其它字节不变；
    * 新文本与原文本**逐字符相同**时，原样回写原始片段 —— 这样
      `rebuild_line(line, [l["text"] for l in scan_line(line)["literals"]]) == line`
      对含未知转义（`\\u00e9`）的行也成立（5.5 #4 往返恒等式）。
    """
    text = line or ""
    scan = scan_line(text)
    expected = len(scan["literals"])
    if len(new_texts) != expected:
        raise CmdkitError(
            f"new_texts 个数 {len(new_texts)} 与行内字面量个数 {expected} 不符（8.4 整行重建）"
        )

    family, _mode, region = _detect(text)
    if family == "say":
        if expected != 1:
            return text
        raw = text[region:]
        lead = raw[: len(raw) - len(raw.lstrip())]
        trail = raw[len(raw.rstrip()) :]
        value = str(new_texts[0])
        if value == raw.strip():
            return text  # 原样回写，保字节保真
        return text[:region] + lead + escape_text(value, None) + trail

    tokens = _collect(text, family, _mode, region)
    pieces: List[str] = []
    cursor = 0
    for token, value in zip(tokens, new_texts):
        pieces.append(text[cursor : token.start])
        new_value = str(value)
        if new_value == token.text:
            pieces.append(text[token.start : token.end])  # 原样回写，保字节保真
        else:
            body = new_value
            if token.wrap:
                body = escape_text(body, token.wrap)
                body = token.wrap + body + token.wrap
            content = escape_text(body, token.quote)
            if token.quote:
                pieces.append(token.quote + content + token.quote)
            else:
                pieces.append(content)
        cursor = token.end
    pieces.append(text[cursor:])
    return "".join(pieces)


# --------------------------------------------------------------------------
# 行级语法体检（8.4 的 Q / C / B / K / M + 组件 JSON 可解析性）
# --------------------------------------------------------------------------

#: 8.4 C：CJK 判定（基本区 + 扩展 A + 兼容区）。
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

#: 掩码字符：字符串**值**单元 / 字符串**键**单元各用一个字符代表，串内字符不再干扰结构判定。
_MASK_VALUE = "\x00"
_MASK_KEY = "\x01"
_QUOTED_UNITS = (_MASK_VALUE, _MASK_KEY)

#: 组件位**按 JSON 或 SNBT 判**的命令族：A.3 五族的位置参数（D23）。
_JSON_FAMILIES: frozenset = frozenset(family for _p, family, _e in registry.COMMAND_PATTERNS)


def _unit_view(
    text: str, value_spans: Sequence[tuple], key_spans: Sequence[tuple]
) -> Tuple[str, List[int]]:
    """把每个引号单元压成**一个**掩码字符，返回 `(视图, 视图下标 → 原文下标)`。

    压成单字符（而非等长掩码）是为了保住「两个单元直接相邻」这个事实 —— 8.4 的
    M 判据正是靠它区分 `"a""b"`（缺逗号）与 `"a","b"`（合法）。
    """
    units: List[Tuple[int, int, str]] = [
        (start, end, _MASK_VALUE) for start, end in value_spans
    ]
    units.extend((start, end, _MASK_KEY) for start, end in key_spans)
    units.sort()

    chars: List[str] = []
    origin: List[int] = []
    cursor = 0
    for start, end, marker in units:
        for index in range(cursor, start):
            chars.append(text[index])
            origin.append(index)
        chars.append(marker)
        origin.append(start)
        cursor = max(cursor, end)
    for index in range(cursor, len(text)):
        chars.append(text[index])
        origin.append(index)
    return "".join(chars), origin


def _pairing(view: str, opening: str, closing: str) -> int:
    """`view` 里某类括号的净深度；出现更早的闭括号即返回 `-1`（错配）。"""
    depth = 0
    for char in view:
        if char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth < 0:
                return -1
    return depth


def _top_level_spans(text: str, spans: Sequence[tuple]) -> List[Tuple[int, int]]:
    """引号外的顶层 `{...}` / `[...]` 区间（成对、跳过字面量内部）。"""
    inside = set()
    for start, end in spans:
        inside.update(range(start, min(end, len(text))))
    found: List[Tuple[int, int]] = []
    index = 0
    length = len(text)
    while index < length:
        if index in inside or text[index] not in "{[":
            index += 1
            continue
        depth = 0
        cursor = index
        while cursor < length:
            if cursor in inside:
                cursor += 1
                continue
            char = text[cursor]
            if char in "{[":
                depth += 1
            elif char in "}]":
                depth -= 1
                if depth == 0:
                    break
            cursor += 1
        found.append((index, min(cursor + 1, length)))
        index = cursor + 1
    return found


def _missing_comma(view: str, origin: Sequence[int]) -> List[str]:
    """8.4 M：`}`/`]` 或某个引号单元后，紧接（仅隔空白）下一个引号单元 / 开括号。

    **括号深度感知（T01）**：闭括号后紧跟 `{`/`[` 并不总是「缺逗号」—— 命令里这三种
    形态都是合法的，它们分属**命令参数级**而非某个容器内部：

    * `setblock … minecraft:crimson_wall_sign[facing=south]{front_text:{…}}`（方块状态 → NBT）
    * `data merge entity @e[type=item,limit=1] {block_state:{…}}`（选择器 → NBT）
    * `tellraw @a[tag=X] ["a","b"]`（选择器 → 组件数组）

    判据：维护 `{` / `[` 的**显式栈**，遇闭括号**先出栈再判** —— 出栈后栈空 ⇒ 该闭括号
    属命令参数级，后面跟 `{`/`[` 合法，不报；出栈后栈非空（仍在某个容器内）⇒ 才按
    「同层紧接值」判。类型错配（`[` 配 `}`）不在这里报，交给 `_pairing()` 的 `B` / `K`。

    这条改动**只放宽、不收紧**：所有仍然报出的 `M` 都是改动前就报的（判据是旧判据的
    子集），因此不会产生任何新增报警。

    已知假阴性（有意不补特例）：顶层双对象缺逗号
    `tellraw @a {"text":"a"} {"text":"b"}` 不再报 `M` —— 掩码视图上「顶层闭括号」与
    「参数级闭括号」不可区分（`tellraw @a[…]` 与 `tellraw @a …` 同形），两害相权取
    漏判：真图 32 条 `syntax_bad` 全是误判，而顶层双对象缺逗号在真图里 0 例。
    """
    length = len(view)
    stack: List[str] = []
    for index, char in enumerate(view):
        if char in "{[":
            stack.append(char)
            continue
        if char in "}]":
            if not stack:
                # 命令参数级的闭括号（`id[state]` / `@e[sel]`）：后面跟 `{`/`[` 合法
                continue
            top = stack[-1]
            if (top == "{" and char == "}") or (top == "[" and char == "]"):
                stack.pop()
            else:
                # 类型错配：不在此报（`_pairing` 已经报了 B / K），也不出栈
                continue
            if not stack:
                # 刚出栈的是**最外层**容器 / 参数级括号 ⇒ 后面跟值不算缺逗号
                continue
            cursor = index + 1
            while cursor < length and view[cursor] in " \t":
                cursor += 1
            if cursor >= length:
                continue
            if view[cursor] in "{[\"'":
                return [f"M: 缺逗号（原文位置 {origin[index]} 的 {char!r} 后紧跟值）"]
            continue
        if char in _QUOTED_UNITS:
            cursor = index + 1
            while cursor < length and view[cursor] in " \t":
                cursor += 1
            if cursor >= length:
                continue
            following = view[cursor]
            if following in _QUOTED_UNITS or following in "{[":
                return [f"M: 缺逗号（原文位置 {origin[index]} 的字符串后紧跟 {following!r}）"]
    return []


#: 裸键的合法形态（SNBT 允许不带引号的键名）。
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

#: 值位上 SNBT 无引号字符串的字符集（对应 MC `StringNBTReader` 在分隔符前读到的部分）。
#: 故意**不含** `:`、`'`、`"`、括号与空白 —— 保守：带冒号的 `minecraft:stone` 在 SNBT 里
#: 本就该加引号，宁可漏判「可解析」也不要放过真正坏的组件。
_BARE_VALUE = re.compile(r"[A-Za-z0-9_.+\-]+")

#: 值位上**不得**补引号的 JSON 字面量 / 数字（补了就把 `5` 悄悄变成 `"5"`）。
_JSON_LITERAL = re.compile(
    r"(?:true|false|null|-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?)\Z"
)


def _last_sig(pieces: Sequence[str]) -> str:
    """`out` 里最后一个非空白字符（没有则返回空串）。用来判「当前 token 在不在值位」。"""
    for piece in reversed(pieces):
        stripped = piece.strip()
        if stripped:
            return stripped[-1]
    return ""


def _snbt_as_json(text: str) -> str:
    """把 SNBT 片段归一化成 JSON 文本（**只为可解析性判定**，不用于提取 / 重建）。

    D23 只做三件事，且必须**在括号配对扫描里边走边改**：

    1. 键位上的裸键补双引号（键名须形如 `[A-Za-z_][A-Za-z0-9_]*` 且后面紧跟 `:`）；
    2. 字符串的单引号转双引号（内部 `"` 转义成 `\\"`，内部 `\\'` 还原成 `'`）；
    3. 值位上的无引号字符串补双引号（`{color:red}` / `["a",b]`）——
       数字与 `true` / `false` / `null` **不动**。这是 SNBT 的合法写法
       （`color:red` 在 SNBT 里就是字符串 `red`），不补就会把好的判成坏的（P2）。

    **故意不做**的事：不补尾逗号、不补缺逗号、不改数字 / 布尔字面量 ——
    尾逗号与缺逗号归 `cmd_issue` 的 M 项管，这里顺手修掉就等于把 M 项废掉。

    字符串 / 转义感知：遇到 `'…'` / `"…"` 整段吞掉，串内的括号与逗号不参与结构判定。
    括号不配对、类型不匹配、字符串未闭合、转义符结尾 ⇒ `ValueError`
    （调用方**不得**把这里抛的异常当成「通过」）。
    """
    out: List[str] = []
    stack: List[str] = []  # "object" / "array"
    expect_key = False  # 位于对象内、且下一处标识符是键
    index = 0
    length = len(text)
    while index < length:
        ch = text[index]
        if ch in "\"'":
            quote = ch
            index += 1
            body: List[str] = []
            closed = False
            while index < length:
                cur = text[index]
                if cur == "\\":
                    if index + 1 >= length:
                        raise ValueError("字符串以转义符结尾")
                    nxt = text[index + 1]
                    if quote == "'" and nxt == "'":
                        body.append("'")  # 单引号里的 `\'` 就是 `'`（P2）
                    else:
                        body.append("\\" + nxt)  # 其余转义序列原样保留（`\\` 不被吃）
                    index += 2
                    continue
                if cur == quote:
                    closed = True
                    index += 1
                    break
                body.append(cur)
                index += 1
            if not closed:
                raise ValueError("字符串未闭合")
            inner = "".join(body)
            if quote == "'":
                inner = inner.replace('"', '\\"')  # 抬进双引号串必须转义
            out.append('"' + inner + '"')
            expect_key = False
            continue
        if ch in "{[":
            stack.append("object" if ch == "{" else "array")
            expect_key = ch == "{"
            out.append(ch)
            index += 1
            continue
        if ch in "}]":
            if not stack:
                raise ValueError("多出的闭括号")
            kind = stack.pop()
            if (kind == "object") != (ch == "}"):
                raise ValueError("括号类型不匹配")
            expect_key = False
            out.append(ch)
            index += 1
            continue
        if ch == ",":
            expect_key = bool(stack) and stack[-1] == "object"
            out.append(ch)
            index += 1
            continue
        if ch == ":":
            expect_key = False
            out.append(ch)
            index += 1
            continue
        if ch.isspace():
            out.append(ch)
            index += 1
            continue
        if expect_key:
            match = _IDENT.match(text, index)
            if match is not None:
                probe = match.end()
                while probe < length and text[probe].isspace():
                    probe += 1
                if probe < length and text[probe] == ":":
                    out.append('"' + match.group(0) + '"')
                    index = match.end()
                    expect_key = False
                    continue
            expect_key = False  # 不是键 ⇒ 原样输出，让 json.loads 去判失败
        # ③ 值位上的无引号字符串：只在容器内、且上一个有效字符是 `:` / `,` / `[` 时补引号。
        if stack and _last_sig(out) in (":", ",", "["):
            match = _BARE_VALUE.match(text, index)
            if match is not None and not _JSON_LITERAL.match(match.group(0)):
                out.append('"' + match.group(0) + '"')
                index = match.end()
                continue
        out.append(ch)
        index += 1
    if stack:
        raise ValueError("括号不配对")
    return "".join(out)


def _json_parsable(chunk: str) -> bool:
    """紧凑 JSON 能否直接解析。"""
    try:
        json.loads(chunk)
    except (ValueError, TypeError):
        return False
    return True


def _snbt_parsable(chunk: str) -> bool:
    """SNBT 归一化后能否解析；**归一化失败也算不过**（异常不外泄、更不当通过）。"""
    try:
        json.loads(_snbt_as_json(chunk))
    except (ValueError, TypeError):
        return False
    return True


def _load_json_or_snbt(chunk: str) -> object:
    """JSON 优先、失败后退 SNBT 归一化；两种都不过返回 `_UNPARSABLE`。

    `strict=False` 是必需的：成书页有两种存法 —— 源码形态（`\\n` 是两字符转义）与
    **渲染形态**（`\\n` 已是裸换行，写回存档后重扫就是这一种）。裸换行落在 JSON 字符串
    内部时，默认的严格解析会报 `Invalid control character`，于是一个货真价实的组件页会
    被当成普通文本。`strict=False` 只放宽「字符串内的控制字符」这一条，结构与非字符串
    位置的非法字符一律照旧失败，不会把普通文本放进来。
    """
    try:
        return json.loads(chunk, strict=False)
    except (ValueError, TypeError):
        pass
    try:
        return json.loads(_snbt_as_json(chunk), strict=False)
    except (ValueError, TypeError):
        return _UNPARSABLE


#: `_load_json_or_snbt()` 的「两种都不通」哨兵（与任何合法解析结果都不相等）。
_UNPARSABLE = object()


def is_component_literal(text: str) -> bool:
    """这段文本是不是**文本组件字面量**（JSON / SNBT 形态），而不是给人看的纯文本。

    D35 补漏（**I8 单一来源：全仓只此一份**，`validate` 与 `translate` 都调它）：
    `WrittenBookContent.pages` 的元素是 `Filterable<Component>`（26.3 `javap -p`），
    客户端渲染的是**解析后的文本**，不是页字符串的 JSON 源码。成书页若在源码里写成
    组件字面量（如 `["---\\n",{"translate":"book.iskerside.rules.madeby"}]`），按源码
    量像素/行数只会得到**假溢出**（真图 `5025fb5f109f6624` 就是这种页）。

    判定：`stripped` 以 `[` / `{` 开头，**且**能按 JSON **或** SNBT 解析成功，
    **且**解析结果是 `dict` / `list`。以 `[` 开头但两种都解析不通的普通文本
    （`[WARNING] plain text`、`{not json`）一律 `False` —— 守卫不得把普通文本放过。
    """
    stripped = text.strip()
    if not stripped or stripped[0] not in "[{":
        return False
    return isinstance(_load_json_or_snbt(stripped), (dict, list))


#: 组件里承载可见文本的键（JSON 的 `"text":` 与 SNBT 的 `text:` 两种写法）。
_COMPONENT_TEXT_KEY = re.compile(r'(?:"text"|(?<![A-Za-z0-9_"])text)\s*:\s*')


def _collect_component_text(node: object) -> Tuple[List[str], bool]:
    """递归收集组件里 `text` 键的字符串值；第二个返回值 = 结构是否「单一且可定位」。

    `translate:…` 出现即 `False`：那种节点的可见文本由语言文件决定，改它没有意义
    （与 `inline_literals` 排除 `translate` 值同一条纪律）。
    """
    values: List[str] = []
    ok = True
    if isinstance(node, Mapping):
        for key, value in node.items():
            name = str(key)
            if name == "translate":
                ok = False
            if name == "text":
                if isinstance(value, str):
                    values.append(value)
                else:
                    ok = False
            sub_values, sub_ok = _collect_component_text(value)
            values.extend(sub_values)
            ok = ok and sub_ok
    elif isinstance(node, (list, tuple)):
        for item in node:
            sub_values, sub_ok = _collect_component_text(item)
            values.extend(sub_values)
            ok = ok and sub_ok
    return values, ok


def component_text_span(text: str) -> Optional[Tuple[str, Tuple[int, int]]]:
    """整条组件字面量里**唯一**那个 `text` 节点的 `(内层文本, 引号串的字符区间)`。

    I-03（真图 10 条 `["",{"text":"Fishing Net","italic":false}]` 原样返回被 V4/V5 拒收）：
    这种条目整条都是组件，模型看到的是 JSON 源码，很难「只改 text 值」而不重排结构。
    请求侧只下发内层文本、回包侧按**原字节位置**回填（不重新序列化），骨架因此逐字节
    不变 —— 兄弟字段（`italic` / `color` / `click_event`）不可能被模型改坏。

    返回 `None` 的四种情形（都退回整串下发的旧路径，**不报错**）：
    * 不是组件字面量 / 解析不出 `dict|list`；
    * `text` 节点不是恰好一个（多个 text、含 `translate`、text 非字符串）；
    * 原文里 `text` 键出现不止一次（无法确定是哪一个）；
    * 值不是双引号串（SNBT 裸串 / 单引号串）或与解析结果对不上。

    区间**含引号**（`"Fishing Net"` 整段），回填时整段替换成新的引号串。
    """
    stripped = str(text or "").strip()
    if not stripped or stripped[0] not in "[{":
        return None
    loaded = _load_json_or_snbt(stripped)
    if not isinstance(loaded, (dict, list)):
        return None
    values, ok = _collect_component_text(loaded)
    if not ok or len(values) != 1 or not values[0].strip():
        return None
    inner = values[0]
    matches = list(_COMPONENT_TEXT_KEY.finditer(text))
    if len(matches) != 1:
        return None
    start = matches[0].end()
    if start >= len(text) or text[start] != '"':
        return None
    try:
        # `json.decoder.scanstring` 的第二个参数是**开引号之后**的下标（解码器内部约定），
        # 返回 `(解出的字符串, 闭引号之后的下标)`。
        value, end = json.decoder.scanstring(text, start + 1)
    except ValueError:
        return None
    if value != inner:
        return None
    return inner, (start, end)


def component_inner_text(text: str) -> Optional[str]:
    """整条组件字面量的可见文本（不可定位 ⇒ `None`）。

    宽度/行数判据用它：量 JSON 源码只会得到假溢出（`name` / `title` 档同理）。
    """
    span = component_text_span(text)
    return span[0] if span is not None else None


def is_translate_only_component(text: str) -> bool:
    """I-03d：这段文本是不是**纯 `translate` 组件**（有 `translate` 键、没有任何 `text`）。

    例：`{"italic":false,"translate":"tool.iskerside.ruler"}`。可见文本由语言文件决定，
    改这个组件毫无意义 —— 送翻只会被模型原样抄回、再判 V5 空转（真图 96 条）。

    与 `component_text_span()` 的关系：那边要求「恰好一个 `text`」才可定位下发；本函数
    是它的反面档 —— **有 `translate` 且一个 `text` 都没有**。两者都 `False` 的
    （`translate` + `with:[{"text":…}]` 混写）交回常规流程，不在此拦：那种条目的
    `with` 参数里确实有需要翻的字符串。

    判据落在这里而不是 `classify`：组件解析只有这一份实现（D35 / I8）。
    """
    stripped = str(text or "").strip()
    if not stripped or stripped[0] not in "[{":
        return False
    loaded = _load_json_or_snbt(stripped)
    if not isinstance(loaded, (dict, list)):
        return False
    values, ok = _collect_component_text(loaded)
    return (not ok) and not values


def splice_component_text(text: str, inner: str) -> Optional[str]:
    """把译文写回**原字符串**里那个 `text` 值的位置，其余字节逐字不动。

    模板不可定位 ⇒ `None`（调用方按 shape 失败处理，绝不猜一个位置乱插）。
    """
    span = component_text_span(text)
    if span is None:
        return None
    _old, (start, end) = span
    return text[:start] + json.dumps(str(inner), ensure_ascii=False) + text[end:]


def _component_json_issue(
    text: str, spans: Sequence[tuple], region: int
) -> List[str]:
    """8.4 末句（D23）：A.3 五族的组件位**必须 JSON 或 SNBT 任一种可解析**。

    两种都不过才报；同一行只报第一处（避免长行刷屏）。
    """
    for start, end in _top_level_spans(text, spans):
        if start < region:
            continue
        chunk = text[start:end]
        if _json_parsable(chunk) or _snbt_parsable(chunk):
            continue
        head = chunk.replace("\n", " ")[:40]
        return [f"JSON: 组件无法解析（位置 {start}）{head!r}"]
    return []


def _masked_equal(text: str, spans: Sequence[tuple]) -> str:
    """等长掩码：`spans` 内字符换成 `_MASK_VALUE`，下标与原文一一对应（C 判据用）。"""
    if not spans:
        return text
    cells = list(text)
    for start, end in spans:
        for index in range(start, min(end, len(text))):
            cells[index] = _MASK_VALUE
    return "".join(cells)


def cmd_issue(line: str) -> List[str]:
    """8.4 行级体检：返回问题串列表，空列表 = 通过（只查「结构上必然执行不了」）。

    五项 + 组件 JSON 可解析性：

    * **Q** 引号未闭合 —— 由 `_scan_literals` 的 `closed` 标记给出（与
      `scan_line` / `rebuild_line` **同一套字面量识别**，不另写扫描器，I8）；
    * **C** 引号外出现中文 —— 引号单元压成掩码后查 CJK，串内的中文是译文本身、不算问题；
    * **B** / **K** 大括号 / 方括号不配对 —— 掩码后按类分别求净深度，**跳过串内**；
    * **M** 缺逗号 —— `}` / `]` 后紧跟值，或两个字面量之间没有分隔符；
    * **组件可解析性**（D23：JSON **或** SNBT 任一种可解析即通过）—— 只对 A.3 五族
      （`tellraw` / `title` / `scoreboard` / `bossbar` / `team`）的组件位判。
      8.4 的判据是「结构上**必然执行不了**才报」：`{text:'…'}`、`{text:"hi"}`
      这类裸键 / 单引号是游戏里跑得通的 SNBT，报它就是误报。
      `give` / `setblock` 的位置参数根本不在判定范围内（它们本身就是 SNBT），
      `say` 是裸文本、未识别族无从判断，一律**不判**。
    """
    text = line or ""
    issues: List[str] = []
    family, mode, region = _detect(text)
    key_spans: List[tuple] = []
    tokens = _scan_literals(text, 0, len(text), key_spans)

    for token in tokens:
        if token.quote is not None and not token.closed:
            issues.append(f"Q: 引号 {token.quote} 未闭合")

    value_spans = sorted(
        (token.start, min(token.end, len(text))) for token in tokens if token.quote is not None
    )
    normalized_keys = sorted((start, min(end, len(text))) for start, end in key_spans)
    spans = sorted(value_spans + normalized_keys)
    view, origin = _unit_view(text, value_spans, normalized_keys)

    # C 的「引号内」还要算上两类**不带引号**的正文位：`say` 之后的整段裸文本、
    # A.3 四族的位置参数（`team add red 红队`）。它们的中文是译文本身，不是语法错误。
    c_spans: List[tuple] = list(spans)
    if family == "say":
        c_spans.append((region, len(text)))
    bare = _positional_span(text, family, mode, region)
    if bare is not None and bare[2] is None:
        # 引号写法不必补：引号内的中文已被 value_spans 掩掉（补了会重复）
        c_spans.append((bare[0], bare[1]))
    for match in _CJK.finditer(_masked_equal(text, c_spans)):
        issues.append(f"C: 引号外出现中文 {text[match.start():match.end()]!r}（位置 {match.start()}）")
        break  # 同类问题只报一次，避免长行刷屏

    net = _pairing(view, "{", "}")
    if net != 0:
        detail = f"多 {net} 个 '{{'" if net > 0 else f"多 {-net} 个 '}}'"
        issues.append(f"B: 大括号 {{}} 不配对（{detail}）")

    net = _pairing(view, "[", "]")
    if net != 0:
        detail = f"多 {net} 个 '['" if net > 0 else f"多 {-net} 个 ']'"
        issues.append(f"K: 方括号 [] 不配对（{detail}）")

    issues.extend(_missing_comma(view, origin))

    if family in _JSON_FAMILIES:
        issues.extend(_component_json_issue(text, spans, region))
    return issues


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------

_CASES: List = []


def _case(fn):
    _CASES.append(fn)
    return fn


def _texts(line: str) -> List[str]:
    return [item["text"] for item in scan_line(line)["literals"]]


def _roundtrip(line: str) -> str:
    """5.5 #4 往返恒等式：原样重建必须逐字节相同。"""
    rebuilt = rebuild_line(line, _texts(line))
    assert rebuilt == line, f"往返不一致:\n  原: {line!r}\n  新: {rebuilt!r}"
    return rebuilt


@_case
def case_01_tellraw_single_quote() -> None:
    """9.2 #1：单引号 SNBT 组件。"""
    line = "tellraw @a {text:'Hello brave adventurer'}"
    scan = scan_line(line)
    assert scan["family"] == "tellraw", f"family 错误: {scan['family']}"
    assert scan["recognized"] is True, "tellraw 必须识别"
    assert _texts(line) == ["Hello brave adventurer"], f"提取错误: {_texts(line)}"
    assert scan["literals"][0]["quote"] == "'", "必须记录单引号风格"
    assert _roundtrip(line) == line, "重建必须逐字节相同"
    assert skeleton(line) == "tellraw @a {text:'\x00'}", f"骨架错误: {skeleton(line)!r}"


@_case
def case_02_say_bare_text() -> None:
    """9.2 #2：`say` 纯文本路径（整段一个裸字面量）。"""
    line = "say Hello brave adventurer"
    scan = scan_line(line)
    assert scan["family"] == "say", f"family 错误: {scan['family']}"
    assert scan["recognized"] is True, "say 必须识别"
    assert _texts(line) == ["Hello brave adventurer"], f"提取错误: {_texts(line)}"
    assert scan["literals"][0]["quote"] is None, "裸文本不得带引号"
    assert scan["literals"][0]["width"] == "none", "say 不查宽度（A.5）"
    assert _roundtrip(line) == line, "重建必须逐字节相同"
    assert skeleton(line) == "say \x00", f"骨架错误: {skeleton(line)!r}"
    rebuilt = rebuild_line(line, ["你好，勇敢的冒险者"])
    assert rebuilt == "say 你好，勇敢的冒险者", f"重建错误: {rebuilt!r}"


@_case
def case_03_give_lore_two_entries() -> None:
    """9.2 #3：`lore` 数组两个元素各一条。"""
    line = 'give @s stick[lore=["Line one","Line two"]]'
    scan = scan_line(line)
    assert scan["family"] == "give", f"family 错误: {scan['family']}"
    texts = _texts(line)
    assert texts == ["Line one", "Line two"], f"提取错误: {texts}"
    assert [item["slot"] for item in scan["literals"]] == [0, 1], "slot 必须是 0/1"
    assert {item["key"] for item in scan["literals"]} == {"lore"}, "key 必须是 lore"
    assert _roundtrip(line) == line, "重建必须逐字节相同"
    rebuilt = rebuild_line(line, ["第一行", "第二行"])
    assert rebuilt == 'give @s stick[lore=["第一行","第二行"]]', f"重建错误: {rebuilt!r}"


@_case
def case_04_hover_event_both_spellings() -> None:
    """9.2 #4：主 `text` 与 `hoverEvent.value` / `hover_event.value` 都收。"""
    camel = (
        'tellraw @a {"text":"Hover me","hoverEvent":{"action":"show_text",'
        '"value":"Secret hint here"}}'
    )
    snake = (
        'tellraw @a {"text":"Hover me","hover_event":{"action":"show_text",'
        '"value":"Secret hint here"}}'
    )
    for line in (camel, snake):
        texts = _texts(line)
        assert texts == ["Hover me", "Secret hint here"], f"提取错误: {texts}"
        assert _roundtrip(line) == line, f"重建不一致: {line!r}"
        # 三个字符串值（text / action / value）都被掩码，但只有两个是**可译**字面量
        assert skeleton(line).count(SENTINEL) == 3, f"骨架掩码数错误: {skeleton(line)!r}"
        assert skeleton(line) == skeleton(skeleton(line)), "骨架必须幂等"
    # 4.5 性质 1：`action` 取值变化不得改骨架（值不进身份）
    other_action = camel.replace("show_text", "show_item")
    assert skeleton(camel) == skeleton(other_action), "改 action 取值不得改骨架"
    # I-16：`show_item` 的 value 是 SNBT 物品串，不是可见文本 ⇒ 只收主 text
    assert _texts(other_action) == ["Hover me"], f"show_item 的 value 不得被收: {_texts(other_action)}"
    # 两种写法是**结构不同**的行（键名本身属结构），骨架不要求相同，只要求各自稳定
    assert skeleton(camel) != skeleton(snake), "键名属结构，两种写法骨架应不同（不得互相覆盖）"


@_case
def case_i03_component_text_span() -> None:
    """I-03：整条组件字面量的「唯一 text 节点」定位 + 原字节回填。

    `translate` 请求侧只发内层文本、回包侧按这个区间回填；`validate` 的 V3 也用它把
    宽度改成量内层。三处共用这一份判据（I8），所以边界必须在这里守住。
    """
    literal = '["",{"text":"Fishing Net","italic":false}]'
    inner, (start, end) = component_text_span(literal)
    assert inner == "Fishing Net", f"内层文本不符: {inner!r}"
    assert literal[start:end] == '"Fishing Net"', (
        f"区间必须正好圈住那个引号串: {literal[start:end]!r}"
    )
    assert component_inner_text(literal) == "Fishing Net"
    assert splice_component_text(literal, "渔网") == '["",{"text":"渔网","italic":false}]', (
        "回填只换内层，骨架逐字节不变"
    )

    # 转义值：回填必须重新正确转义，且结果仍可解析
    escaped = '{"text":"He said \\"hi\\""}'
    assert component_inner_text(escaped) == 'He said "hi"', "解出的必须是真文本"
    spliced = splice_component_text(escaped, '他说“你好”')
    assert spliced == '{"text":"他说“你好”"}', f"回填不符: {spliced!r}"
    assert is_component_literal(spliced), "回填结果必须仍是可解析组件"

    # SNBT 的引号值同样可定位
    assert component_inner_text('{text:"Bare",color:"red"}') == "Bare"

    # 四种退回：多 text 节点 / 含 translate / 非引号值 / 解析失败
    for text in (
        '{"text":"A","extra":[{"text":"B"}]}',
        '{"translate":"book.madeby"}',
        "{text:Plain value}",
        "[WARNING] plain text",
        '{"text":"   "}',
        '{"text":"A"} {"text":"B"}',
    ):
        assert component_text_span(text) is None, f"不可定位必须返回 None: {text!r}"
        assert splice_component_text(text, "x") is None, f"定位不到就不许猜位置: {text!r}"


@_case
def case_i13_component_array_bare_string() -> None:
    """I-13：组件数组里的**无键引号串**必须建条（`tellraw @a ["",{…}, "：中文…"]`）。

    只认引号串、只认「自身与祖先帧都无键」：选择器参数（`@e[tag="x"]`）与裸词
    （`stone` / `0`）不得因此进条目，否则 `execute` 一类的行会被噪音灌满。
    """
    line = 'tellraw @a ["",{"text":"Sensor"}, ": Oxidizing chamber offline"]'
    texts = _texts(line)
    assert texts == ["Sensor", ": Oxidizing chamber offline"], f"裸串元素漏收: {texts}"
    assert _roundtrip(line) == line, "重建必须逐字节相同"
    rebuilt = rebuild_line(line, ["传感器", "：氧化室离线"])
    assert rebuilt == 'tellraw @a ["",{"text":"传感器"}, "：氧化室离线"]', f"重建错误: {rebuilt!r}"

    # 反例一：选择器参数有键（`tag`），不得收
    assert _texts('execute if entity @e[tag="x"] run say hi') == [], "选择器参数不得被收"
    # 反例二：裸词没有引号，不是文本组件写法
    assert _texts("execute if block 0 0 0 minecraft:stone run say hi") == [], "裸词不得被收"
    # 反例三：带键数组不受新规则影响（原有 ARRAY_TEXT_KEYS 路径，不得重复建条）
    assert _texts('data merge storage x {text:"a"}') == ["a"], "带键字面量不得重复建条"
    # 空串元素照旧过滤
    assert _texts('tellraw @a ["","  "]') == [], "空串/纯空白不得建条"


@_case
def case_i19_positional_quoted_args() -> None:
    """I-19：位置参数族的**引号写法**必须收（引号是文本边界，不是 JSON 组件）。

    修复前这 9 种写法全部 0 条：`_COMPONENT_HEADS` 把 `"` 当组件开头，`_positional_span()`
    早退后落键名路径，而引号串没有键名 ⇒ 静默丢失（报告上看不见，既不算 unsupported
    也不进「该翻未翻」）。
    """
    cases = {
        'title @p title "Main Title"': ("title", "title"),
        'title @p subtitle "Second line"': ("subtitle", "subtitle"),
        'title @p actionbar "Action Bar"': ("actionbar", "none"),
        'bossbar set minecraft:x name "Boss Name"': ("name", "none"),
        'bossbar add minecraft:boss "Boss Name"': ("name", "none"),
        'scoreboard objectives add foo dummy "Board Name"': ("display_name", "none"),
        'scoreboard objectives modify foo displayName "Board Name"': ("display_name", "none"),
        'team add red "Red Team"': ("display_name", "none"),
        'team modify red displayName "Red Team"': ("display_name", "none"),
    }
    for line, (key, width) in cases.items():
        scan = scan_line(line)
        assert len(scan["literals"]) == 1, (
            f"引号写法必须出 1 条: {line!r} -> {scan['literals']}"
        )
        literal = scan["literals"][0]
        assert (literal["key"], literal["quote"], literal["width"]) == (key, '"', width), (
            f"key/quote/width 不符: {line!r} -> {(literal['key'], literal['quote'], literal['width'])}"
        )
        assert _roundtrip(line) == line, f"往返必须逐字节相同: {line!r}"
        rebuilt = rebuild_line(line, ["译文"])
        assert scan_line(rebuilt)["literals"][0]["text"] == "译文", (
            f"译文回读失败: {line!r} -> {rebuilt!r}"
        )
        assert cmd_issue(rebuilt) == [], f"重建行体检必须干净: {rebuilt!r} -> {cmd_issue(rebuilt)}"

    # 引号风格与转义：单引号写法、`\"` 转义都按原样加回
    assert rebuild_line("team add red 'Red Team'", ["红队"]) == "team add red '红队'"
    escaped = 'title @p title "He said \\"hi\\""'
    assert _texts(escaped) == ['He said "hi"'], f"转义解码错误: {_texts(escaped)}"
    assert _roundtrip(escaped) == escaped
    assert rebuild_line(escaped, ['他说"你好"']) == 'title @p title "他说\\"你好\\""'


@_case
def case_i19_team_displayname() -> None:
    """I-19：`team modify … displayName` 连 JSON 写法一起收；`color` 是枚举，仍 0 条。

    修复前该子命令根本没登记（只有 `prefix|suffix`），`_detect()` 落到「已认出、
    region=行尾」兜底 ⇒ 连 `{"text":"Red Team"}` 这种标准写法也一条不出。
    """
    json_line = 'team modify red displayName {"text":"Red Team"}'
    assert _texts(json_line) == ["Red Team"], f"JSON 显示名漏收: {_texts(json_line)}"
    assert _roundtrip(json_line) == json_line
    assert _texts('team modify red prefix "[Admin] "') == ["[Admin] "], "prefix 回归失败"
    # 合法的「只改枚举 / 不带值」形态保持 0 条：枚举值不是可见文本
    assert _texts('team modify red color "red"') == [], "color 是枚举值，不得收"
    assert _texts("team modify red displayName") == [], "缺显示名不得收"


@_case
def case_i19_positional_quoted_edges() -> None:
    """I-19 边界：只认「整段一对引号」；空串 / 多段 / 裸写法不受影响；骨架不漂移。"""
    assert _texts('title @p title ""') == [], "空显示名不得建条"
    assert _texts('team add red ""') == [], "空显示名不得建条"
    assert _texts('title @p title "a" b') == [], "多段不是一条文本，不得硬收"
    # 引号内含花括号：修复前靠 I-13 捞到半条（key=None），现在必须带键
    curly = 'title @p title "abc {def}"'
    assert _texts(curly) == ["abc {def}"]
    assert scan_line(curly)["literals"][0]["key"] == "title", "引号写法的 key 不得退化成 None"
    # 裸写法（原本就正常）不得被挤掉
    assert _texts("title @p title Main Title") == ["Main Title"]
    assert _texts('title @p title {"text":"Main Title"}') == ["Main Title"]
    # 4.5 性质 1：骨架只由结构决定，换文本不改行身份
    assert skeleton('title @p title "A"') == skeleton('title @p title "B"')
    assert skeleton("team add red 'A'") == skeleton("team add red 'B'")
    # 嵌套命令不在本批：`execute … run` 后的引号位置参数仍不收（另案）
    assert _texts('execute as @a run title @a title "Nested"') == []


@_case
def case_i20_tellraw_bare_quoted_component() -> None:
    """I-20：`tellraw <目标> <组件>` 的裸引号串就是组件本体，必须收。

    I-13 的补收只看 `[`/`{`，`tellraw @p "What are you up to??"` 这种合法写法一条
    不出（B6 残留审计 A 桶实证，真图 3 条）。
    """
    line = 'tellraw @p "What are you up to??"'
    assert _texts(line) == ["What are you up to??"], f"裸引号组件漏收: {_texts(line)}"
    assert _roundtrip(line) == line
    assert rebuild_line(line, ["你到底在干什么？？"]) == 'tellraw @p "你到底在干什么？？"'
    # 选择器参数不是文本（region 之外的引号串本就不在扫描范围）
    assert _texts('tellraw @a[tag="x"] "Hi"') == ["Hi"], "选择器参数不得混进来"
    # 空串与数组形态行为不变
    assert _texts('tellraw @a ""') == []
    assert _texts('tellraw @a ["",{"text":"X"}]') == ["X"]


@_case
def case_i16_hover_value_by_action() -> None:
    """I-16：hover 的 `value` 只有 `show_text`（或缺省）才是可见文本。"""
    show_text = 'tellraw @a {"text":"X","hoverEvent":{"action":"show_text","value":"Hint"}}'
    show_item = (
        'tellraw @a {"text":"X","hoverEvent":{"action":"show_item",'
        '"value":"{id:\\"minecraft:cod\\",Count:1b}"}}'
    )
    show_entity = (
        'tellraw @a {"text":"X","hoverEvent":{"action":"show_entity",'
        '"value":"{type:\\"minecraft:pig\\"}"}}'
    )
    no_action = 'tellraw @a {"text":"X","hoverEvent":{"value":"Hint"}}'
    assert _texts(show_text) == ["X", "Hint"], f"show_text 必须收: {_texts(show_text)}"
    assert _texts(show_item) == ["X"], f"show_item 的物品串不得收: {_texts(show_item)}"
    assert _texts(show_entity) == ["X"], f"show_entity 的实体串不得收: {_texts(show_entity)}"
    assert _texts(no_action) == ["X", "Hint"], f"缺省 action 即 show_text: {_texts(no_action)}"
    for line in (show_text, show_item, show_entity, no_action):
        assert _roundtrip(line) == line, f"重建必须逐字节相同: {line!r}"


@_case
def case_05_item_name_inner_quotes_stripped() -> None:
    """9.2 #5：单引号组件写法，内层引号必须剥掉。"""
    line = "give @s stick[item_name='\"Magic Wand\"']"
    scan = scan_line(line)
    texts = _texts(line)
    assert texts == ["Magic Wand"], f"提取错误（内层引号未剥）: {texts}"
    assert scan["literals"][0]["key"] == "item_name", "key 错误"
    assert scan["literals"][0]["width"] == "name", "A.5：item_name → name"
    assert scan["literals"][0]["quote"] == "'", "外层必须记录单引号"
    assert _roundtrip(line) == line, "重建必须逐字节相同"
    rebuilt = rebuild_line(line, ["魔法杖"])
    assert rebuilt == "give @s stick[item_name='\"魔法杖\"']", f"重建错误: {rebuilt!r}"


@_case
def case_06_extra_chain_two_ok() -> None:
    """9.2 #6：值相同的两个字面量各一条、slot 0/1、骨架与哈希相同。"""
    line = 'tellraw @a {"text":"OK","extra":[{"text":"OK"}]}'
    scan = scan_line(line)
    texts = _texts(line)
    assert texts == ["OK", "OK"], f"提取错误: {texts}"
    assert [item["slot"] for item in scan["literals"]] == [0, 1], "slot 必须是 0/1"
    assert skeleton(line) == 'tellraw @a {"text":"\x00","extra":[{"text":"\x00"}]}', (
        f"骨架错误: {skeleton(line)!r}"
    )
    rebuilt = rebuild_line(line, ["好", "好"])
    assert rebuilt == 'tellraw @a {"text":"好","extra":[{"text":"好"}]}', f"重建错误: {rebuilt!r}"
    assert rebuild_line(line, ["好", "好"]).count("好") == 2, "两条译文各写一次（B8）"


@_case
def case_07_control_group_single_text() -> None:
    """对照组：已能处理的形态不得回归。"""
    line = 'tellraw @a {"text":"The gate is sealed"}'
    assert _texts(line) == ["The gate is sealed"], f"提取错误: {_texts(line)}"
    assert len(scan_line(line)["literals"]) == 1, "对照组只应有 1 条"
    assert _roundtrip(line) == line, "重建必须逐字节相同"


@_case
def case_08_skeleton_three_properties() -> None:
    """4.5 三条性质：取值无关 / 重扫稳定 / 结构变动即变。"""
    a = 'tellraw @a {"text":"Hello"}'
    b = 'tellraw @a {"text":"World"}'
    assert skeleton(a) == skeleton(b), "4.5 性质 1：改取值不得改骨架"
    assert skeleton_hash(a) == skeleton_hash(b), "骨架哈希也必须相同"
    assert skeleton(a) == skeleton(skeleton(a)), "骨架必须幂等（重扫稳定）"
    assert skeleton_hash(a) == skeleton_hash(a), "同一行重复取哈希必须相同"
    c = 'tellraw @a {"text":"Hello","extra":[{"text":"x"}]}'
    assert skeleton(a) != skeleton(c), "4.5 性质 3：改结构必须改骨架"
    assert skeleton_hash(a) != skeleton_hash(c), "结构一变哈希必须一变"
    assert len(skeleton_hash(a)) == 8, "行身份必须是 8 位"
    assert all(char in "0123456789abcdef" for char in skeleton_hash(a)), "必须是十六进制"


@_case
def case_09_setblock_messages_sign_line() -> None:
    """A.5：`setblock … messages:[…]` 每个元素都按 `sign_line` 查宽。"""
    line = 'setblock 0 0 0 oak_sign{messages:["a","b","c","d"]}'
    scan = scan_line(line)
    assert scan["family"] == "setblock", f"family 错误: {scan['family']}"
    texts = _texts(line)
    assert texts == ["a", "b", "c", "d"], f"提取错误: {texts}"
    assert [item["slot"] for item in scan["literals"]] == [0, 1, 2, 3], "slot 必须是 0..3"
    widths = {item["width"] for item in scan["literals"]}
    assert widths == {"sign_line"}, f"width 必须是 sign_line，实际 {widths}"
    assert _roundtrip(line) == line, "重建必须逐字节相同"


@_case
def case_10_nested_command_recognized() -> None:
    """K1 / D33 契约变更：`execute … run tellraw …` 不再落 `other`。

    K1 前 A.3 只匹配行首族，这种嵌套命令被判 `other`、发 `unsupported`（真图
    1090 条 `execute` 全落在这一档）。K1 把 `execute` 登记为 `component` 族后，
    判「已认出」并由既有通用扫描器收出内嵌组件的可见文本，整行重建仍逐字节相同。
    """
    line = 'execute as @a run tellraw @a {"text":"Nested"}'
    scan = scan_line(line)
    assert scan["recognized"] is True, "K1 后嵌套命令必须已认出（不发 unsupported）"
    assert scan["family"] == "execute", f"family 应为 execute，实际 {scan['family']}"
    assert [item["text"] for item in scan["literals"]] == ["Nested"], (
        f"内嵌 tellraw 的可见文本必须收出: {scan['literals']}"
    )
    assert rebuild_line(line, ["Nested"]) == line, "已认出族的整行重建必须逐字节相同"


@_case
def case_11_translate_and_lastoutput_not_collected() -> None:
    """8.5：`translate:"X"` 是翻译键、`LastOutput` 是输出快照，均不得 patch。"""
    key_only = 'tellraw @a {"translate":"some.key"}'
    assert _texts(key_only) == [], f"translate 值不得收: {_texts(key_only)}"
    mixed = 'tellraw @a {"text":"A","translate":"B"}'
    assert _texts(mixed) == ["A"], f"混合时只收 text: {_texts(mixed)}"
    assert len(scan_line(mixed)["literals"]) == 1, "只应有 1 条"
    output = 'setblock 0 0 0 command_block{Command:"say hi",LastOutput:"[x]"}'
    # `Command` 属 A.4 `CMD_CARRIER_KEYS`，其值是**另一条命令**，由 detect 递归下钻，
    # 不在本模块的可收键集合内；`LastOutput` 是输出快照，8.5 明确不处理。
    assert _texts(output) == [], f"Command / LastOutput 都不得在本层收: {_texts(output)}"


@_case
def case_12_family_table() -> None:
    """A.3 五类 + say / give / setblock 的 family 判定。"""
    table = [
        ('tellraw @a {"text":"x"}', "tellraw"),
        ('title @a subtitle {"text":"x"}', "title"),
        ('title @a actionbar {"text":"x"}', "title"),
        ("scoreboard objectives add deaths dummy Deaths", "scoreboard"),
        ('scoreboard objectives modify deaths displayName {"text":"Deaths"}', "scoreboard"),
        ("bossbar add demo:new Demo", "bossbar"),
        ('bossbar set demo:new name {"text":"Demo"}', "bossbar"),
        ('team add red {"text":"Red Team"}', "team"),
        ('team modify red prefix {"text":"[R]"}', "team"),
        ("say hello", "say"),
        ('give @s stick[lore=["x"]]', "give"),
        ('setblock 0 0 0 oak_sign{messages:["x"]}', "setblock"),
        # K1 / D33：这 3 个此前落 `other` 的族已按真图实测登记 ⇒ 已认出
        ("kill @a", "kill"),
        ("fill -51 307 20 -51 307 22 air", "fill"),
        ("playsound block.note_block.bass master @a -49 306 24", "playsound"),
    ]
    for line, expected in table:
        actual = scan_line(line)["family"]
        assert actual == expected, f"{line!r} 的 family 应为 {expected}，实际 {actual}"


@_case
def case_13_width_table() -> None:
    """A.5 / 任务表：键 → 宽度档。"""
    cases = [
        ('setblock 0 0 0 oak_sign{messages:["a"]}', "sign_line"),
        ("give @s stick[item_name='\"A\"']", "name"),
        ('give @s stick[custom_name=\'"B"\']', "name"),
        ('title @a title {"text":"A"}', "title"),
        ('title @a subtitle {"text":"A"}', "subtitle"),
        ('title @a actionbar {"text":"A"}', "none"),
        ('tellraw @a {"text":"A"}', "none"),
    ]
    for line, expected in cases:
        widths = [item["width"] for item in scan_line(line)["literals"]]
        assert widths and set(widths) == {expected}, f"{line!r} 的 width 应为 {expected}，实际 {widths}"


@_case
def case_14_escape_roundtrip() -> None:
    """`escape_text` 与解析互逆；重建后语法仍合法（引号闭合）。"""
    line = 'tellraw @a {"text":"He said \\"hi\\"\\nnext"}'
    texts = _texts(line)
    assert texts == ['He said "hi"\nnext'], f"解码错误: {texts!r}"
    assert _roundtrip(line) == line, "含转义的行重建必须逐字节相同"
    escaped = escape_text('He said "hi"\nnext', '"')
    assert escaped == 'He said \\"hi\\"\\nnext', f"转义错误: {escaped!r}"
    assert escape_text("换行\n测试", None) == "换行\\n测试", "裸文本只处理换行"
    assert escape_text("a'b", "'") == "a\\'b", "单引号必须转义"
    assert escape_text("a\\b", '"') == "a\\\\b", "反斜杠必须转义"


@_case
def case_15_rebuild_arity_and_purity() -> None:
    """`rebuild_line` 个数校验 + `scan_line` 纯函数（不改入参）。"""
    line = 'tellraw @a {"text":"A","extra":[{"text":"B"}]}'
    original = line
    try:
        rebuild_line(line, ["只有一条"])
    except CmdkitError as exc:
        assert "个数" in str(exc), f"报错不符: {exc}"
    else:
        raise AssertionError("个数不符必须抛 CmdkitError")
    scan_line(line)
    assert line == original, "scan_line 不得改入参"
    assert rebuild_line(line, ["甲", "乙"]) == 'tellraw @a {"text":"甲","extra":[{"text":"乙"}]}'
    quoted = 'tellraw @a {"text":"x"}'
    assert rebuild_line(quoted, ['带"引号"']) == 'tellraw @a {"text":"带\\"引号\\""}', (
        f"重建未转义: {rebuild_line(quoted, ['带\"引号\"'])!r}"
    )


@_case
def case_16_empty_and_plain() -> None:
    """空行 / 无命令文本：不得抛错，且骨架稳定。"""
    assert scan_line("")["family"] == "other", "空行应归 other"
    assert scan_line("")["literals"] == [], "空行不得有字面量"
    assert skeleton("") == "", "空行骨架为空串"
    assert skeleton_hash("") == hashlib.sha1(b"").hexdigest()[:8], "空串哈希错误"
    # K1 / D33：只有「完全未登记」的族才不识别；kill 已登记为 structural。
    assert scan_line("kill @a")["recognized"] is True, "已登记族必须已认出"
    assert scan_line("kill @a")["literals"] == [], "structural 族无字面量"
    assert scan_line("bogusverb @a")["recognized"] is False, "未登记族仍判 other"


@_case
def case_17_positional_bare_text() -> None:
    """A.3 四族的**位置参数**（无键名）必须收，省略显示名时必须 0 条（不得漏收）。

    这是 A.3 七条位置型正则存在的理由：`team add red Red Team` 的 `Red Team`、
    `bossbar add id Name` 的 `Name`、`scoreboard … displayName My Objective`、
    `title … title Victory` 都没有键名，按键名过滤会整条漏成「该翻未翻」。
    """
    table = [
        ("team add red Red Team", ["Red Team"], "display_name", "none"),
        ("team add red", [], None, None),
        ("bossbar add demo:new Demo Bossbar", ["Demo Bossbar"], "name", "none"),
        ("bossbar add demo:new", [], None, None),
        ("scoreboard objectives add deaths dummy Deaths", ["Deaths"], "display_name", "none"),
        ("scoreboard objectives add deaths dummy", [], None, None),
        (
            "scoreboard objectives modify obj displayName My Objective",
            ["My Objective"],
            "display_name",
            "none",
        ),
        ("team modify red prefix Red Team", ["Red Team"], "display_name", "none"),
        ('team modify red prefix {text:"Red Team"}', ["Red Team"], "text", "none"),
        ('title @a title {"text":"Victory"}', ["Victory"], "text", "title"),
        ('title @a subtitle {"text":"Sub"}', ["Sub"], "text", "subtitle"),
    ]
    for line, expected, key, width in table:
        scan = scan_line(line)
        texts = [item["text"] for item in scan["literals"]]
        rebuilt = rebuild_line(line, texts)
        roundtrip = rebuilt == line
        assert scan["recognized"] is True, f"{line!r} 必须判为已识别（A.3 覆盖的形态）"
        assert texts == expected, f"{line!r} 的 got 应为 {expected}，实际 {texts}"
        assert roundtrip, f"{line!r} 重建不一致:\n  原: {line!r}\n  新: {rebuilt!r}"
        if key is not None:
            assert scan["literals"][0]["key"] == key, (
                f"{line!r} 的 key 应为 {key}，实际 {scan['literals'][0]['key']}"
            )
            assert scan["literals"][0]["width"] == width, (
                f"{line!r} 的 width 应为 {width}，实际 {scan['literals'][0]['width']}"
            )

    # 位置参数同样进骨架：改显示名不得改行身份（4.5 性质 1）
    assert skeleton("team add red Red Team") == skeleton("team add red Blue Team"), (
        "位置参数取值不得进骨架"
    )
    assert skeleton("team add red Red Team") == "team add red \x00", (
        f"骨架错误: {skeleton('team add red Red Team')!r}"
    )
    # 省略显示名的写法：0 字面量、骨架与原行一致
    assert skeleton("team add red") == "team add red", "无处可掩码时骨架应保持原样"
    # 改名重建：位置参数必须落在原位置
    assert rebuild_line("team add red Red Team", ["红队"]) == "team add red 红队", (
        f"位置参数重建错误: {rebuild_line('team add red Red Team', ['红队'])!r}"
    )
    assert rebuild_line("team add red", []) == "team add red", "0 条时不得改动原行"


@_case
def case_cmd_issue_five_kinds() -> None:
    """Q / C / B / K / M 各一个坏例 + 一个全好例（8.4 五项）。"""
    good = [
        'tellraw @a {"text":"The gate is sealed"}',
        'tellraw @a {"text":"你好，旅人","extra":[{"text":"门"}]}',
        'give @s stick[lore=["Line one","Line two"]]',
        "say Hello brave adventurer",
        "setblock ~ ~ ~ minecraft:stone",
        "",
    ]
    for line in good:
        assert cmd_issue(line) == [], f"好例不该报问题: {line!r} -> {cmd_issue(line)}"

    cases = [
        ('tellraw @a {"text":"unclosed}', "Q"),
        ('tellraw @a {"text":"门",}中文', "C"),
        ('tellraw @a {"text":"a"', "B"),
        ('give @s stick[lore=["a"]', "K"),
        ('tellraw @a {"text":"a" "extra":[]}', "M"),
    ]
    for line, kind in cases:
        found = cmd_issue(line)
        assert found, f"{kind} 类坏例必须报问题: {line!r}"
        assert any(item.startswith(f"{kind}:") for item in found), (
            f"{line!r} 应报 {kind} 类问题，实际 {found}"
        )

    # 坏例的判定不得被字面量内部干扰：串内的中文 / 括号 / 引号都不算问题
    inner = 'tellraw @a {"text":"中文}「」\'\'"}' 
    assert cmd_issue(inner) == [], f"串内字符不该报问题: {cmd_issue(inner)}"


@_case
def case_cmd_issue_m_is_bracket_depth_aware() -> None:
    """T01：`M` 判据必须**括号深度感知** —— 命令参数级的闭括号后跟值不算缺逗号。

    真图 17 个 `syntax_bad` 组 / 32 条全部是同一条误判：`id[state]{nbt}`、
    `@e[sel] {nbt}`、`@a[tag=X] [...]` 这三种合法形态被当成「容器内缺逗号」。
    它们共同的特征是**闭括号出栈后栈已空**（不在任何容器内部），所以判据要「先出栈再判」。
    """
    # 正例（改前全部误报 M）：三种合法形态各一条，外加嵌套 NBT
    accepted = [
        "setblock 0 0 0 minecraft:crimson_wall_sign[facing=south]{front_text:{messages:['\"a\"']}}",
        "setblock 550 192 -888 minecraft:lectern[facing=west,has_book=true]"
        '{Book:{components:{"minecraft:written_book_content":{title:{raw:"x"}}}}}',
        'data merge entity @e[type=minecraft:item,limit=1] {block_state:{"Name":"minecraft:stone"}}',
        'tellraw @a[tag=X] ["a","b"]',
        "data get entity @e[nbt={a:1b}] Health",
        'data merge entity @e[scores={genericTimer=10}] {Tags:["a"]}',
    ]
    for line in accepted:
        found = cmd_issue(line)
        assert not any(item.startswith("M:") for item in found), (
            f"参数级闭括号后跟值不得报 M: {line!r} -> {found}"
        )
        assert found == [], f"这些形态整行必须合法: {line!r} -> {found}"

    # 负例（改前改后都必须报）：容器内真缺逗号 / 引号外中文 / 引号未闭合
    kept = [
        ('tellraw @a {"text":"a" "extra":[]}', "M"),   # 容器内两个引号单元紧邻
        ('tellraw @a ["a" "b"]', "M"),                 # 数组内两个值紧邻
        ('tellraw @a {text:"a" {text:"b"}}', "M"),     # 容器内缺逗号后紧跟对象
        ('tellraw @a {"text":"门",}中文', "C"),        # 引号外中文
        ('tellraw @a {"text":"unclosed}', "Q"),        # 引号未闭合
    ]
    for line, kind in kept:
        found = cmd_issue(line)
        assert any(item.startswith(f"{kind}:") for item in found), (
            f"{line!r} 仍须报 {kind} 类问题，实际 {found}"
        )

    # 已知假阴性（有意不补特例，写进 `_missing_comma` 的 docstring）：
    # 顶层双对象缺逗号与「参数级闭括号后跟 NBT」在掩码视图上同形，取漏判
    assert cmd_issue('tellraw @a {"text":"a"} {"text":"b"}') == [], (
        "顶层双对象缺逗号是有意放行的假阴性（见 _missing_comma）"
    )


@_case
def case_cmd_issue_component_json_unparsable() -> None:
    """组件可解析性（D23）：JSON **或** SNBT 任一种可解析即通过，两种都不过才报。

    只判 A.3 五族的组件位；`give` 的 SNBT 方括号、`say` 的裸文本不判。
    """
    broken = [
        'tellraw @a {"text":"a",}',          # 尾逗号（归一化不修尾逗号 ⇒ 仍必报）
        'title @a title ["a"',               # 不配对且不可解析
    ]
    for line in broken:
        found = cmd_issue(line)
        assert any(item.startswith("JSON:") for item in found), (
            f"{line!r} 必须报组件不可解析，实际 {found}"
        )

    # 裸键 / 单引号是合法 SNBT（游戏里跑得通）⇒ 不得误报（D23 推翻 M3 的旧判据）
    accepted = [
        'tellraw @a {text:"hi"}',            # 裸键 + 双引号
        "tellraw @a {text:'hi'}",            # 裸键 + 单引号
    ]
    for line in accepted:
        assert cmd_issue(line) == [], f"合法 SNBT 组件不得误报: {line!r} -> {cmd_issue(line)}"

    # 但「归一化顺手修尾逗号」是被禁止的：那等于废掉 M 项
    trailing = "tellraw @a {text:'hi',}"
    assert any(item.startswith("JSON:") for item in cmd_issue(trailing)), (
        f"尾逗号必须仍被报出: {cmd_issue(trailing)}"
    )

    ok = [
        'tellraw @a {"text":"hi","color":"red"}',
        'tellraw @a ["a","b"]',
        'title @a title {"text":"hi"}',
        'scoreboard objectives add demo dummy {"text":"Demo"}',
        'bossbar set demo name {"text":"Boss"}',
        'team modify red prefix {"text":"[R]"}',
    ]
    for line in ok:
        assert cmd_issue(line) == [], f"合法 JSON 组件不该报问题: {line!r} -> {cmd_issue(line)}"

    # SNBT 侧（give / setblock）不判：`{text:"hi"}` 这类裸键是合法 SNBT
    for line in (
        'give @s stick[lore=["a"],custom_name={text:"hi"}]',
        'setblock ~ ~ ~ minecraft:sign{front_text:{messages:[\'"a"\']}}',
    ):
        assert not any(item.startswith("JSON:") for item in cmd_issue(line)), (
            f"SNBT 不该被当成 JSON 判: {line!r} -> {cmd_issue(line)}"
        )


@_case
def case_cmd_issue_accepts_snbt() -> None:
    """D23 的归一化边界：裸键 / 单引号 / 值位裸串 / 嵌套 / 转义都放行，且**不动**提取与重建。

    归一化只在括号配对扫描里边走边改（键位补引号、单引号转双引号、值位无引号字符串补引号），
    串内的括号 / 逗号 / 引号不参与结构判定；它**不参与** `scan_line` 与
    `rebuild_line`，所以往返恒等式必须仍然成立。
    """
    accepted = [
        'tellraw @a {text:"hi",nested:{bare:1,two:[1,2]}}',     # 嵌套裸键
        'tellraw @a {text:\'He said "hi"\'}',                   # 单引号串里有双引号
        'tellraw @a {' + "text:'it\\'s ok'" + "}",               # 单引号串里有转义单引号
        'tellraw @a {' + "text:'it\\'s',color:red" + "}",        # 值位裸串（SNBT 合法）P2
        "tellraw @a {text:'it\\'s'}",                            # 同上，去掉值位裸串
        'tellraw @a {text:"a[}}],b",color:"red"}',              # 串内的括号不干扰配对
        'title @a title {text:"hi",extra:[{text:"x"}]}',        # 数组里再套对象
        'tellraw @a {text:"hi",bold:true,count:5}',             # 字面量不得被当成字符串
    ]
    for line in accepted:
        assert cmd_issue(line) == [], f"合法 SNBT 必须放行: {line!r} -> {cmd_issue(line)}"

    # 值位归一化的三条硬边界：数字 / 布尔 / null 原样，裸串才补引号
    assert json.loads(_snbt_as_json('{a:1,b:true,c:null,d:red,e:[1,x]}')) == {
        "a": 1,
        "b": True,
        "c": None,
        "d": "red",
        "e": [1, "x"],
    }, "值位归一化只能补裸串，不能改数字 / 布尔 / null"

    rejected = [
        "tellraw @a {text:'hi',}",           # 尾逗号：归一化不修，仍报
        "tellraw @a {text:'it\\'s',}",       # 转义单引号 + 尾逗号：仍必报（P2）
        'tellraw @a {"text":"a", "extra"[1]}',  # 缺冒号，归一化救不回来
        "tellraw @a {text:'unclosed}",        # 单引号未闭合
        'tellraw @a {"text":"a"',             # 花括号不配对
    ]
    for line in rejected:
        found = cmd_issue(line)
        assert found, f"结构必然执行不了的行必须报出: {line!r}"
        assert any(item.startswith("JSON:") or item[:2] in ("Q:", "B:", "K:", "M:") for item in found), (
            f"{line!r} 的报错类别不符: {found}"
        )

    # 归一化不参与提取 / 重建：SNBT 组件的往返仍须逐字相等
    for line in ('tellraw @a {text:"hi"}', "tellraw @a {text:'hi'}"):
        texts = [literal["text"] for literal in scan_line(line)["literals"]]
        assert rebuild_line(line, texts) == line, f"往返必须逐字相等: {line!r}"


# --------------------------------------------------------------------------
# K1 / D33：此前缺失命令族的回归用例（真图 `Against Iskerside [26.3]` 实测形态）
# --------------------------------------------------------------------------


@_case
def case_k1_structural_families_recognized_no_literals() -> None:
    """35 族里的「纯结构、无文本」类：已认出、0 字面量、整行往返逐字节相同。

    真图逐族实测这些族的非空可收字面量都是 0（见交付报告 ④）；它们不该发
    `unsupported`，也不该凭空造出 `todo`。这里覆盖 ≥3 个此前缺失的命令族。
    """
    lines = [
        "fill -51 307 20 -51 307 22 air",
        "playsound block.note_block.bass master @a -49 306 24",
        "schedule function iskerside:chapter1/arrow_blocks_start2 60t",
        "tp @p[tag=Person] -27 308 -13",
        "function iskerside:chapter1/unload",
        "kill @s",
        "gamemode spectator @a",
        "gamerule block_drops true",
        "particle explosion_emitter -27 309 -13 1 1 1 5 5 force",
        "execute if block -49 305 22 stone_button[powered=true] run setblock -51 307 22 redstone_block",
        "data merge block -27 310 -12 {is_waxed:0b}",
        "scoreboard players reset Fasading ActiveChapter",
        "bossbar set iskeside value 7",
        "team modify teamPlayer collisionRule pushOtherTeams",
    ]
    families = set()
    for line in lines:
        scan = scan_line(line)
        assert scan["recognized"] is True, f"已登记族必须已认出: {line!r}"
        families.add(scan["family"])
        assert scan["literals"] == [], f"纯结构命令不得收出字面量: {line!r} → {scan['literals']}"
        assert rebuild_line(line, []) == line, f"0 字面量整行重建必须逐字节相同: {line!r}"
    # 至少覆盖 3 个此前缺失的命令族（不含 A.3 已有族）
    new_families = families & registry.STRUCTURAL_FAMILIES
    assert len(new_families) >= 3, f"须覆盖 ≥3 个此前缺失的族，实际 {sorted(new_families)}"


@_case
def case_k1_component_families_collect_visible_text() -> None:
    """`component` 三族（execute / data / summon）：内嵌组件文本收得出、写回得回。

    复用既有 `_scan_literals()` + `rebuild_line()`，不新造逐族重建器；空串字面量
    一律不收，避免 `messages:['','','','']` 变成一堆空 `todo`。
    """
    cases = [
        ('execute as @a run tellraw @a {"text":"Ultra super cool sword 220"}',
         ["Ultra super cool sword 220"]),
        ('execute as @a run give @s diamond_sword[custom_name={text:"Ultra super cool sword 220"}]',
         ["Ultra super cool sword 220"]),
        ('data merge block -27 310 -12 {front_text:{messages:[{text:"1:1"}]}}',
         ["1:1"]),
        ('summon wither -553 145 442 {CustomName:{text:"Iskersoid"}}',
         ["Iskersoid"]),
    ]
    for line, expected in cases:
        scan = scan_line(line)
        assert scan["recognized"] is True, f"component 族必须已认出: {line!r}"
        assert scan["family"] in registry.COMPONENT_FAMILIES, (
            f"family 应属 component 三族: {scan['family']}"
        )
        assert _texts(line) == expected, f"{line!r} 应收出 {expected}，实际 {_texts(line)}"
        _roundtrip(line)
        rebuilt = rebuild_line(line, ["译文" for _ in expected])
        assert rebuilt != line, "替换译文后整行必须变化"
        assert "译文" in rebuilt, f"译文必须落在组件文本位: {rebuilt!r}"
        # 结构骨架保持：只换字符串内容，不吞掉花括号 / 引号 / 兄弟键
        for marker in ("custom_name", "front_text", "messages", "CustomName", "run"):
            if marker in line:
                assert marker in rebuilt, f"重建不得丢失结构键 {marker!r}: {rebuilt!r}"

    # 空串 / 纯结构字符串不得建成字面量
    empty = 'data merge block 0 0 0 {front_text:{messages:["","","",""]}}'
    assert _texts(empty) == [], f"空串字面量必须被过滤: {_texts(empty)}"
    assert scan_line(empty)["recognized"] is True, "data 仍须已认出"
    _roundtrip(empty)


@_case
def case_k1_leading_slash_prefix_roundtrip() -> None:
    """命令方块 / 存档里的前导 `/`：只影响前缀判定，整行偏移与字节必须保真。

    真图有 115 条 leading-slash `unsupported`（`/setblock` 59、`/summon` 14、
    `/tellraw` 9 …），根因是 A.3 正则从行首匹配、斜杠把首词顶掉了。
    """
    lines = [
        "/setblock -428 40 734 minecraft:redstone_block",
        "/spawnpoint @a -56 32 456",
        "/tell Fasading ",
        '/tellraw @p ["",{"text":"[CARETAKERIO] The main idea was the tower."}]',
        "/fill -51 307 20 -51 307 22 air",
        "/kill @s",
    ]
    for line in lines:
        scan = scan_line(line)
        assert scan["recognized"] is True, f"前导斜杠行必须已认出: {line!r}"
        assert scan["family"] == registry.command_word(line), (
            f"family 应等于去斜杠首词: {scan['family']} vs {registry.command_word(line)}"
        )
        _roundtrip(line)
    # 斜杠本身不能被吞掉
    assert rebuild_line("/kill @s", []) == "/kill @s", "斜杠必须原样保留"
    prose = '/tellraw @p ["",{"text":"[CARETAKERIO] The main idea was the tower."}]'
    assert _texts(prose) == ["[CARETAKERIO] The main idea was the tower."], (
        "斜杠 tellraw 的正文仍须收出（真图 9 条玩家可见文本）"
    )
    assert rebuild_line(prose, ["[管理员] 最初的构思是那座塔。"]).startswith("/tellraw "), (
        "重建后前导斜杠必须仍在"
    )


@_case
def case_k1_family_table_is_single_source() -> None:
    """I8：census 白名单（check 第 2 道）与本模块识别（第 1 道）共用一张表。"""
    import check as check_mod  # noqa: PLC0415 - 延迟导入，避免 registry↔check 循环

    assert check_mod.known_prefixes() == frozenset(registry.COMMAND_FAMILIES) | {
        registry.MACRO_FAMILY
    } | registry.extra_structural(), (
        "表外前缀与 unsupported 必须同源收敛（5.5 #2 / I8；D46 额外认 macro 桶；"
        "I-02 再并上配置追加的 structural 词）"
    )
    assert len(registry.COMMAND_FAMILIES) == 97, (
        "8 pattern + 5 component + 84 structural = 97 族（I-01；clear 已提为 component）"
    )
    # I-02：配置追加的词必须**在本模块也**认成 structural（0 字面量），否则会掉回 other
    #（临时改动用完复原，不清空：`check` 的 gate 内会调 selftest，清空会擦掉配置追加）
    previous_extra = registry.extra_structural()
    registry.set_extra_structural(["setworldspawn", "totally_new"])
    try:
        for line in ("totally_new @s 0 0 0", "setworldspawn 0 64 0"):
            scan = scan_line(line)
            assert scan["recognized"] is True, f"追加词必须已认出: {line!r}"
            assert scan["literals"] == [], f"追加词按 structural ⇒ 0 字面量: {line!r}"
            assert rebuild_line(line, []) == line, f"追加词整行重建必须逐字节相同: {line!r}"
        assert "totally_new" in check_mod.known_prefixes(), "追加词必须进 census 白名单"
    finally:
        registry.set_extra_structural(sorted(previous_extra))
    # `pattern` 八族仍由 A.3 / A.4 的既有前缀驱动，行为不回退
    for line, family in (
        ('tellraw @a {"text":"x"}', "tellraw"),
        ("say hello", "say"),
        ('give @s stick[lore=["x"]]', "give"),
        ("setblock 0 0 0 oak_sign{messages:[\"x\"]}", "setblock"),
    ):
        assert scan_line(line)["family"] == family, f"A.3/A.4 既有族判定不得回退: {line!r}"
    assert len(registry.COMMAND_PATTERNS) == 7, "A.3 七条正则不得因 K1 改动"


@_case
def case_d46_macro_lines_are_structural() -> None:
    """D46：`.mcfunction` 宏行整体判「已认出、零字面量」，且重建逐字节不变。

    真图 Timeless 有 140 条宏行（`$execute …` 42、`$$(command1)` 6、`$scoreboard` 等 33、
    6 个原版命令 59 条另计）。宏参数 `$(var)` 可以落在引号内或 NBT 里，静态解析不可靠 ——
    剥掉 `$` 再当普通命令解析，会把 `$(ladder_pos)` 当字面量、写回时把命令撕开。
    """
    lines = (
        "$execute if block $(ladder_pos) minecraft:ladder run say hi",
        '$scoreboard players set $(key) obj 1 {"text":"not a literal"}',
        "$$(command1)",
        '$summon zombie ~ ~ ~ {CustomName:\'"$(n)"\'}',
        "/$execute run tellraw @a {\"text\":\"hello\"}",
    )
    for line in lines:
        scan = scan_line(line)
        assert scan["family"] == registry.MACRO_FAMILY, f"宏行须归 macro: {line!r} → {scan['family']}"
        assert scan["recognized"] is True, f"宏行必须判「已认出」，否则进 unsupported: {line!r}"
        assert scan["literals"] == [], f"宏行不得抽任何字面量: {line!r} → {scan['literals']}"
        assert rebuild_line(line, []) == line, f"宏行重建必须逐字节不变: {line!r}"

    # 非宏行不受影响：`$` 只在**行首**（可带一个前导斜杠）才算宏
    assert scan_line("say $not_a_macro")["family"] == "say", "行内 $ 不是宏标记"
    assert scan_line("execute run say $x")["family"] == "execute", "行中 $ 不得改判族"


@_case
def case_d35_is_component_literal_single_source() -> None:
    """D35 补漏：`is_component_literal()` 只认「以 `[`/`{` 开头 + 两种解析任一生效 +
    结果是 dict/list」的组件字面量；以 `[` 开头但解析不通的普通文本必须 `False`。"""
    # ① 真图 `5025fb5f109f6624` 那一页的组件字面量（JSON 形态）
    page = (
        '["-------------------\\n",{"translate":"book.iskerside.rules.madeby"},'
        '"\\n-------------------"]'
    )
    assert is_component_literal(page) is True, "JSON 数组形态的组件字面量必须认出"
    # ② 单个组件对象 / SNBT 形态（键不带引号）
    assert is_component_literal('{"text":"hi","color":"red"}') is True, "JSON 对象须认出"
    assert is_component_literal('{text:"hi",color:"red"}') is True, "SNBT 对象须认出"
    assert is_component_literal('[{text:"hi"}]') is True, "SNBT 数组须认出"
    # ③ 反例：以 `[` / `{` 开头但两种都解析不通的普通文本
    assert is_component_literal("[WARNING] plain text") is False, "解析失败不得认成组件"
    assert is_component_literal("{not json") is False, "残缺 JSON 不得认成组件"
    # 已知边界（记录在案，不额外加判据）：`[WARNING]` 单独成段时 SNBT 归一会把它变成
    # 合法数组 `["WARNING"]` ⇒ 返回 True。只有「整页恰好是一个 SNBT 数组」才可能命中，
    # 且命中的效果是**跳过**行数判据（放宽），不会误杀真实页面。
    # ④ 非字面量开头：纯文本 / 空串 / 只有标量
    assert is_component_literal("普通说明文字") is False, "纯文本不是组件"
    assert is_component_literal("") is False, "空串不是组件"
    assert is_component_literal("   ") is False, "全空白不是组件"
    assert is_component_literal('"hi"') is False, "裸标量不是组件（须 dict/list）"


@_case
def case_p0a_item_family_collects_inline_components() -> None:
    """P0-A：`item` 归 component 后，内联 `item_name` / `custom_name` 必须收得出。

    改前 `item` 是 structural ⇒ `_collect()` 直接 `return []`，一条都收不到（真漏点）。
    """
    cases = [
        (
            'item replace entity @s weapon.mainhand with stick[item_name="Magic Wand"]',
            ["Magic Wand"],
        ),
        (
            'item replace block 0 0 0 container.0 with diamond[custom_name="{\'text\':\'Gem\'}"]',
            ["{'text':'Gem'}"],
        ),
        (
            "item replace entity @s armor.head with player_head"
            "[minecraft:custom_name='{\"text\":\"Helmet\"}']",
            ['{"text":"Helmet"}'],
        ),
    ]
    for line, expected in cases:
        scan = scan_line(line)
        assert scan["recognized"] is True, f"item 族必须已认出: {line!r}"
        assert scan["family"] == "item", f"family 必须是 item: {scan['family']}"
        assert scan["family"] in registry.COMPONENT_FAMILIES, (
            "P0-A：item 必须归 component 族"
        )
        assert _texts(line) == expected, f"{line!r} 应收出 {expected}，实际 {_texts(line)}"
        _roundtrip(line)
        rebuilt = rebuild_line(line, ["译文" for _ in expected])
        assert "译文" in rebuilt, f"译文必须落在组件文本位: {rebuilt!r}"
    # 无内联组件的 item 命令仍判已认出、0 字面量（不产生 unsupported）
    plain = "item replace entity @s weapon.mainhand with stone"
    assert scan_line(plain)["family"] == "item", "纯 item 命令也必须认族"
    assert _texts(plain) == [], f"无内联组件不得造字面量: {_texts(plain)}"
    assert rebuild_line(plain, []) == plain, "0 字面量整行重建必须逐字节相同"


@_case
def case_i03d_translate_only_component() -> None:
    """I-03d：纯 `translate` 组件的判定（有 `translate`、一个 `text` 都没有）。

    与 `component_text_span()` 互补：那边要求「恰好一个 `text`」才可定位下发；
    本判据是反面的那一档 —— 可见文本完全由语言文件决定，送翻只会被原样抄回。
    """
    assert is_translate_only_component('{"italic":false,"translate":"tool.x"}') is True
    assert is_translate_only_component('["",{"translate":"book.page"}]') is True
    assert is_translate_only_component("{translate:'tool.x'}") is True, "SNBT 写法同样算"
    assert is_translate_only_component('{"text":"Fishing Net"}') is False, "有 text 不算"
    assert is_translate_only_component('{"translate":"tool.x","with":[{"text":"A"}]}') is False, (
        "带 text 参数的混写不算纯 translate（参数里确实有要翻的串）"
    )
    assert is_translate_only_component("plain text") is False, "不是组件字面量"
    assert is_translate_only_component("{not json") is False, "解析不通不算"


@_case
def case_i01_clear_family_collects_predicate_components() -> None:
    """I-01（P0）：`clear` 归 component 后，物品谓词里的 `lore` / `item_name` 必须收得出。

    改前 `clear` 是 structural ⇒ `_collect()` 直接 `return []`，而物品端同文照翻 ⇒
    谓词里的英文 lore 匹配不到已翻成中文的瓶子，`clear` 不生效、条件链断。
    """
    cases = [
        (
            'clear @p glass_bottle[lore=[{"text":"A dusty bottle"}]] 1',
            ["A dusty bottle"],
        ),
        (
            'clear @a minecraft:potion[item_name=\'{"text":"Elixir"}\']',
            ['{"text":"Elixir"}'],
        ),
        (
            "clear @s[*] stone[custom_name=\"Cursed Brick\"]",
            ["Cursed Brick"],
        ),
    ]
    for line, expected in cases:
        scan = scan_line(line)
        assert scan["recognized"] is True, f"clear 族必须已认出: {line!r}"
        assert scan["family"] == "clear", f"family 必须是 clear: {scan['family']}"
        assert scan["family"] in registry.COMPONENT_FAMILIES, "I-01：clear 必须归 component 族"
        assert _texts(line) == expected, f"{line!r} 应收出 {expected}，实际 {_texts(line)}"
        _roundtrip(line)
        rebuilt = rebuild_line(line, ["译文" for _ in expected])
        assert "译文" in rebuilt, f"译文必须落在谓词组件文本位: {rebuilt!r}"
    # 无谓词组件 / 只带选择器的 clear 仍判已认出、0 字面量（选择器参数不得被误收）
    for plain in (
        "clear @p",
        "clear @p minecraft:stone 1",
        "clear @p #minecraft:flowers",
        "clear @a[x=-49,y=303,z=18,dx=10,dy=8,dz=6] bow",
    ):
        assert scan_line(plain)["family"] == "clear", f"纯 clear 命令也必须认族: {plain!r}"
        assert _texts(plain) == [], f"无谓词组件不得造字面量: {plain!r} -> {_texts(plain)}"
        assert rebuild_line(plain, []) == plain, "0 字面量整行重建必须逐字节相同"


@_case
def case_p0c_storage_bare_string_collected() -> None:
    """P0-C：`data … storage … set value "纯文本"` 的裸字符串必须收得出。

    JSON / SNBT 包裹形态（`{text:"…"}`）本来就归 `data` 族的键名路径，早就收得到；
    真正漏的是**裸字符串** —— 它的键名是 SNBT 关键字 `value`，只在 `hoverEvent`
    容器下才 collected，所以一直被丢。
    """
    bare = 'data modify storage demo:test greet set value "Hello there"'
    scan = scan_line(bare)
    assert scan["family"] == "data", f"family 必须是 data: {scan['family']}"
    assert _texts(bare) == ["Hello there"], f"裸串必须收出: {_texts(bare)}"
    _roundtrip(bare)
    assert "译文" in rebuild_line(bare, ["译文"]), "裸串必须能写回"
    # `append` / `insert` 形态同样带 `value` 关键字
    assert _texts('data modify storage a:b path append value "Tail"') == ["Tail"]
    assert _texts('data modify storage a:b path insert 0 value "Head"') == ["Head"]
    # SNBT 包裹形态仍按键名收（行为不变，不算新增）
    assert _texts('data modify storage a:b cfg set value {text:"Hello"}') == ["Hello"]
    # 不是 storage 的 data 命令不受影响（`value` 仍是 hover 专用）
    entity = 'data modify entity @s CustomName set value "Bob"'
    assert _texts(entity) == [], f"非 storage 的 value 不得被收: {_texts(entity)}"
    get_cmd = "data get storage demo:test greet"
    assert _texts(get_cmd) == [], f"get 不写值，不得收: {_texts(get_cmd)}"


@_case
def case_p1d_selector_coupled_names() -> None:
    """P1-D：选择器里被按名引用的实体名（`name=` / `nbt={CustomName:…}`）必须提取出来。"""
    assert selector_coupled_names("execute as @e[name=Guide] run say hi") == ["Guide"]
    assert selector_coupled_names('tp @e[type=villager,name="Bob the Trader"] 0 0 0') == [
        "Bob the Trader"
    ]
    assert selector_coupled_names('kill @e[nbt={CustomName:"Guide"}]') == ["Guide"]
    assert selector_coupled_names('kill @e[nbt={CustomName:{text:"Guide"}}]') == ["Guide"]
    # 组件字符串形态：NBT 里是**字符串化 JSON**（单引号包双引号）。必须折成裸文本，
    # 否则 `classify._is_coupled()` 拿带引号/整串 JSON 去和条目 `original`（裸文本）比，
    # 集合成员永远不成立 ⇒ 保护静默失效。这是本用例的核心断言。
    json_quoted = 'execute as @e[nbt={CustomName:\'"Guard Benzilla"\'}] run say hi'
    assert selector_coupled_names(json_quoted) == ["Guard Benzilla"], (
        f"SNBT 字符串化 JSON 必须折成裸文本: {selector_coupled_names(json_quoted)}"
    )
    # 组件 JSON 串（带 text 键）：取 text 值，不是整串
    nested = 'execute if entity @e[nbt={CustomName:\'{"text":"Big Boss"}\'}] run say hi'
    assert selector_coupled_names(nested) == ["Big Boss"], (
        f"组件 JSON 串必须取 text 值: {selector_coupled_names(nested)}"
    )
    # 只有 extra 的组件：把可见文本拼起来
    extra_only = 'execute as @e[nbt={CustomName:\'{"extra":[{"text":"A"},{"text":"B"}]}\'}]'
    assert selector_coupled_names(extra_only) == ["AB"], (
        f"无 text 的组件应拼 extra: {selector_coupled_names(extra_only)}"
    )
    # 数字串
    numeric = 'execute as @e[nbt={CustomName:\'"1"\'}] run say hi'
    assert selector_coupled_names(numeric) == ["1"], (
        f"数字串也要剥干净: {selector_coupled_names(numeric)}"
    )
    # 去重 + 保首次出现顺序
    assert selector_coupled_names(
        "kill @e[name=Guide]\nkilla @e[name=Guide]"
    ) == ["Guide"], "同一名字只应出现一次"
    # 反例：没有选择器名 / 没有选择器 / 非选择器语境
    assert selector_coupled_names("kill @e[type=item]") == []
    assert selector_coupled_names('tellraw @a {"text":"hi"}') == []
    assert selector_coupled_names("say name=Guide") == [], "非选择器里的 name= 不算耦合"
    assert selector_coupled_names("") == []


@_case
def case_p1d_selector_in_execute_prefix_only() -> None:
    """P1-D：真图形状 —— `execute as @e[nbt=…]` 前置段，`run` 之后的同名文本不得被保护。

    真图 `datapacks/**/*.mcfunction` 的 37 处 `nbt=` 选择器几乎全在 `execute` 的
    **前置段**（`as` / `at` / `if entity` 参数），真正带文本的命令在 `run` 之后。
    首版实现扫的是「整行里的 `@e[...]`」，这没问题；但补用例必须钉住**边界**：

    1. 前置段里的 `nbt={CustomName:…}` 要收（哪怕它不在 `run` 之后）；
    2. `run` 之后的 `data merge entity @s {CustomName:…}` **不**收 —— 那是要写进去的
       新名字（会被正常翻译），不是「按名匹配实体」的引用。收了会导致该条目被
       误判 `kept/coupled`，玩家看到的名字永远不翻；
    3. 组件三形态（裸字符串 / `{text:…}` / 字符串化 JSON）都要折成裸文本；
    4. 无 `CustomName` 的 `nbt=`（`Tags` / `Item.id`）一律不收，避免 `@e[type=item]`
       这类高频选择器把整张图的 `minecraft:bow` 之类全冻结。
    """
    # ① 前置段（真图原型，取自 IskersidePack 的写法）
    prefix = (
        '''execute as @e[type=minecraft:armor_stand,nbt={CustomName:'"Guard Benzilla"'}]'''
        " run say hi"
    )
    assert selector_coupled_names(prefix) == ["Guard Benzilla"], (
        f"execute 前置段的 CustomName 必须收: {selector_coupled_names(prefix)}"
    )
    # ② `run` 之后的同名文本不收（不同名字，测试「不是整行都收」）
    both = (
        '''execute as @e[type=minecraft:armor_stand,nbt={CustomName:'"Guard Benzilla"'}]'''
        ''' run data merge entity @s {CustomName:'"Other Name"'}'''
    )
    got = selector_coupled_names(both)
    assert got == ["Guard Benzilla"], (
        f"只收选择器里的引用，run 之后要写进去的名字不得收: {got}"
    )
    # ②-b 同一行里 `name=` 与 `nbt=` 都在：两个都要收（都是引用）
    two_refs = 'execute as @e[name=Guide,nbt={CustomName:"Boss"}] run say hi'
    assert selector_coupled_names(two_refs) == ["Guide", "Boss"], (
        f"name= 与 nbt= 都是引用，必须都收: {selector_coupled_names(two_refs)}"
    )
    # ③ 组件三形态归一
    forms = {
        '''execute as @e[nbt={CustomName:'"Villager Smith"'}] run say hi''': "Villager Smith",
        'execute as @e[nbt={CustomName:{text:"Villager Smith"}}] run say hi': "Villager Smith",
        '''execute as @e[nbt={CustomName:'{"text":"Villager Smith"}'}] run say hi''': (
            "Villager Smith"
        ),
    }
    for line, want in forms.items():
        assert selector_coupled_names(line) == [want], (
            f"组件形态必须归一到裸文本 {want!r}: {line!r} -> {selector_coupled_names(line)}"
        )
    # ④ 反例：无 CustomName 的 nbt=（真图 37 处里绝大多数是这类）
    for line in (
        "kill @e[nbt={Tags:[\"x\"]}]",
        'kill @e[type=item,nbt={Item:{id:"minecraft:bow"}}]',
        "execute as @e[nbt={Offers:{Recipes:[{uses:1}]}}] run say hi",
        "tp @s[nbt={Rotation:[0.0f,-90.0f]}] ~ ~ ~ 0 0",
    ):
        assert selector_coupled_names(line) == [], (
            f"不含 CustomName 的 nbt= 不得产生耦合名: {line!r} -> {selector_coupled_names(line)}"
        )


@_case
def case_p1d_coupled_names_reach_nbt_command() -> None:
    """P1-D：NBT 里 `Command` 字段的选择器也必须进 `coupled_names`（跨来源一致性）。

    这是 P1-C 同型缺陷的现场：耦合名首版只在 `.mcfunction` 文本入口
    （`detect._Context.scan_lines()`）采集，`_build_command()`（NBT 的 `Command` /
    `command` 字段）那条路径**从来没接过采集**。真图实测：
    `.mcfunction` 里 `CustomName` 选择器 **0 处**，而 `.mca` 的
    `block_entities[x].Command` 里有 21 条命令条目 —— 也就是说首版在这张图上
    **保护覆盖率为 0**，但门禁全绿（用例只测了 `selector_coupled_names()` 这个
    纯函数，没测它有没有被接线到 NBT 路径）。
    """
    line = (
        '''execute as @e[type=armor_stand,nbt={CustomName:'"Guard Benzilla"'}]'''
        " run say hi"
    )
    assert selector_coupled_names(line) == ["Guard Benzilla"], "纯函数层的底线"
    # 接线：`detect` 的 NBT 命令路径必须调用它（见 `scripts/detect.py` 的
    # `case_p1d_coupled_names_from_nbt_command`，那里用 `detect_nbt()` 走整条链路）。
    # 本函数只断言纯函数在「Command 字符串」这种输入上仍然正确（值里没有行首 `/`）。
    assert selector_coupled_names("/" + line) == ["Guard Benzilla"], (
        "带前导斜杠的命令串同样要收"
    )


@_case
def case_t05_command_sign_book_width_tiers() -> None:
    """T05/R19：`setblock` 里 `messages` / `pages` 复合元素的宽度档位 `none → sign` / `book`。

    真图锚点（Timeless `setblock 550 192 -888 …`）：`messages:["",{text:"METALLIC",
    bold:1b,…}]` —— `""` 直接引号元素键继承 `messages` ⇒ `sign_line`（原行为不变）；
    `text:"METALLIC"` 复合元素自身键 `text` 不在 `WIDTH_BY_KEY`、直接容器是无键内层
    compound ⇒ 原先落族默认 `none`，现按 `outer` 归到 `messages` ⇒ `sign`。
    成书页 `pages:[{raw:"…"}]` 同理 ⇒ `book`。对照组钉住范围边界：
    `tellraw` / `say` / `data` 族的同类字面量**不变**（施工单只授权 setblock/fill；
    `fill` 归 structural 0 字面量，一并钉住）。
    """
    # ① 真图原型：空槽仍 sign_line、复合元素 text → sign
    sign_line = (
        "setblock 550 192 -888 minecraft:crimson_wall_sign[facing=south]"
        '{front_text:{color:"pink",has_glowing_text:1b,messages:["",{text:"METALLIC"}]}}'
    )
    scan = scan_line(sign_line)
    widths = {item["text"]: item["width"] for item in scan["literals"]}
    assert widths[""] == "sign_line", f"直接引号元素须保持 sign_line: {widths}"
    assert widths["METALLIC"] == "sign", (
        f"复合元素 text 必须从 none 升到 sign（真图锚点）: {widths}"
    )

    # ② 成书页：pages 复合元素 raw → book
    book_line = (
        "setblock ~ ~ ~ minecraft:chest"
        '{components:{"minecraft:written_book_content":{pages:[{raw:"PAGE TEXT"}]}}}'
    )
    scan = scan_line(book_line)
    widths = {item["text"]: item["width"] for item in scan["literals"]}
    assert widths["PAGE TEXT"] == "book", f"pages 复合元素必须归 book 档: {widths}"

    # ③ 对照组：范围外的族一律维持原档（none）—— 施工单只授权 setblock/fill
    control = {
        # tellraw 的 text 组件：显示宽度没有告示牌箱体约束（原 none）
        'tellraw @a {text:"METALLIC"}': "none",
        # say 裸文本：A.5 明令不查宽度
        "say METALLIC": "none",
        # data 族的同类复合元素：不在本批授权范围，保持 none（差异已上报施工单）
        'data merge block 0 0 0 {front_text:{messages:[{text:"METALLIC"}]}}': "none",
    }
    for line, want in control.items():
        scan = scan_line(line)
        for item in scan["literals"]:
            assert item["width"] == want, (
                f"对照组档位不得变化: {line!r} -> {item['text']!r}={item['width']}"
            )

    # ④ fill 归 structural：整行 0 字面量（宽度判定根本到不了，钉住这个前提）
    fill_line = (
        "fill 0 0 0 1 1 1 minecraft:oak_sign"
        "{front_text:{messages:[{text:\"METALLIC\"}]}}"
    )
    scan = scan_line(fill_line)
    assert scan["recognized"] and scan["literals"] == [], (
        f"fill 仍是 structural 0 字面量: {scan}"
    )

    # ⑤ 往返恒等式不因新字段受影响（8.4 #4）
    rebuilt = rebuild_line(sign_line, [item["text"] for item in scan_line(sign_line)["literals"]])
    assert rebuilt == sign_line, "加 outer 字段不得影响整行重建"


def selftest() -> None:
    for case in _CASES:
        try:
            case()
        except AssertionError as exc:
            raise AssertionError(f"{case.__name__}: {exc}") from exc
        except Exception as exc:  # noqa: BLE001 - 自测需把任何异常转成失败原因
            raise AssertionError(f"{case.__name__}: {exc!r}") from exc


def _main() -> int:
    try:
        selftest()
    except AssertionError as exc:
        print(f"FAIL {exc}")
        return 1
    print("PASS cmdkit")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
