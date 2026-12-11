"""命令文本提取与**整行重建**纯函数。

职责边界：

* 本模块只做「行 → 骨架 / 字面量列表」与「行 + 新文本 → 新行」的**纯函数**变换，
  **不读文件、不写文件、不改入参**（落盘协议属 `apply`）。
* `skeleton()` 是命令**行骨架的唯一定义式**：把每个字符串字面量的**内容**换成哨兵
  `\\x00`、保留引号字符本身；裸文本（`say …` 的整段）整段换成哨兵。骨架只由结构
  决定，与字面量取值无关（性质 1）。
* `scan_line()` 是「一行里有哪些字面量、各属哪个键」的唯一实现；`detect` 用它建
  `Entry`，`apply` 用 `rebuild_line()` 一次性重建整行（**不得逐条重建**）。
* `rebuild_line()` 满足往返恒等式：
  `rebuild_line(line, [l["text"] for l in scan_line(line)["literals"]]) == line`。

解析口径（写死在本模块，不得另立一套）：

1. `family` 由 `registry.COMMAND_PATTERNS`（七条，原样对照）**前缀**匹配，另加
   `message`（`say` / `tell` / `msg` / `w` 等纯文本族）/ `give` / `setblock` 自有前缀；
   前导 `/` 与空白只影响前缀判定、不改行内
   偏移。前缀未命中时查 `registry.COMMAND_FAMILIES`（与 `check` 第 2 道
   census 同源）：已登记的族一律「已认出」，`structural` 族 0 字面量、
   `component` 族走通用扫描器；**完全未登记**才 ⇒ `family="other"`、
   `recognized=False`、`literals=[]`。
2. 字面量由**手写单遍扫描器**收集（不用正则切引号）：状态机跟踪 `"` / `'` 与转义，
   每结束一个字符串回看它的键名（`"key":` / `key:` / `key=` 三种形态），键名落在
   `registry.INLINE_TEXT_KEYS ∪ registry.ARRAY_TEXT_KEYS` 才收；数组元素继承容器键。
   `translate` 键的值与 `LastOutput` **一律不收**。
3. **位置参数（七条正则的存在理由）**：`team` / `bossbar` / `scoreboard` / `title`
   四族的显示名是**没有键名**的位置参数，须按命令族前缀切出的 `rest` 单独收：
   `rest` 为空 ⇒ 0 条（`team add red` 不带显示名是合法写法）；`rest` 以 `{` / `[` /
   `"` / `'` 开头 ⇒ 走组件键名路径；否则整段裸文本作为一个字面量收（`quote=None`）。
4. `message` 族（`say` / `me` / `teammsg` / `tm` 直接、`tell` / `msg` / `w` 跳过目标）
   之后整段为一个裸字面量（不解析引号、不收选择器）。
5. `hoverEvent` / `hover_event` 的 `value` 与主 `text` 同收。
6. `setblock … messages:[…]`、`title … subtitle …` 等的宽度按字面量所在键归键。
7. 深度优先、按源码出现顺序编号 `slot`；同一字面量只收一次。
8. 骨架对「位置参数的裸文本」同样掩码 —— 否则改显示名会改行身份（性质 1）。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import registry

#: 骨架哨兵：字面量内容一律替换成它（`\x00` 不会出现在合法命令文本里）。
SENTINEL = "\x00"

#: 之外的自有前缀（`message` 族纯文本、`give` / `setblock` 的组件/SNBT 参数）。
#: message 族的命令词表在 `registry.MESSAGE_WORDS_*`（与登记表同源，不在这里另抄一份），
#: 族内共用一条处理链：正文整段是裸字面量（`quote=None`，宽度档 `none`）。
#: 带目标组的前缀必须吃掉目标，否则 `@a` 会被当成正文；`\s+\S+\s+` 要求目标两侧都
#: 有空白，`tell @a`（无正文）仍命中、正文为空 ⇒ 0 条而不是判成未识别。
#: 编译后的形态：`\bsay\s+`、`\btell\s+\S+\s+`、`\bmsg\s+\S+\s+`、`\bw\s+\S+\s+`。
EXTRA_PATTERNS: Sequence[tuple] = (
    tuple((rf"\b{word}\s+", "message") for word in registry.MESSAGE_WORDS_NO_TARGET)
    + tuple((rf"\b{word}\s+\S+\s+", "message") for word in registry.MESSAGE_WORDS_WITH_TARGET)
    + (
        (r"\bgive\s+", "give"),
        (r"\bsetblock\s+", "setblock"),
    )
)

#: `title` 族的模式参数（决定默认宽度档）。
_TITLE_MODE = re.compile(r"^\s*title\s+\S+\s+(title|subtitle|actionbar)\s+", re.IGNORECASE)

#: 可收键集合：`INLINE_TEXT_KEYS ∪ ARRAY_TEXT_KEYS`（`with` 已在后者内）。
COLLECT_KEYS: frozenset = frozenset(registry.INLINE_TEXT_KEYS) | frozenset(
    registry.ARRAY_TEXT_KEYS
)

#: 这些键的值是翻译键 / 命令输出快照，**不得 patch**。
NEVER_COLLECT_KEYS: frozenset = frozenset({"translate", "LastOutput"})

#: `hoverEvent` / `hover_event` 下的 `value` 属悬停文本。
HOVER_CONTAINERS: frozenset = frozenset({"hoverEvent", "hover_event"})

#: 宽度档：键 → 档位（`text` 等没列的键取 family 的默认档）。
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

#: 命令写牌 / 写书族。原文是「`setblock/fill` 里 …」，其中 `fill`
#: 已归 structural（`registry.COMMAND_FAMILIES`，0 字面量），实际到不了宽度判定；
#: 列在这里只为与措辞对齐，不是第二套行为。
#: 实测形态：`setblock … crimson_wall_sign{front_text:{…,messages:["",{text:"METALLIC",
#: bold:1b,…}]}}` —— `text` 字面量的**直接容器**是无键内层 compound（`container=None`），
#: 自身键 `text` 又不在 `WIDTH_BY_KEY`，于是落到族默认档 `none` ⇒ V3 完全不查宽度，
#: 运行时被英文整面覆盖无人知晓。按显示载体给 `sign`（88px / 4 行 / hard）与 `book`
#: 档（`layout.LIMITS` 既有数值，接 `checks_wrapped_lines()` 的折行判据；
#: book 档是 112px/14 行 ——  有意定案不改 114，见 layout.py 自测）。
CMD_SIGN_BOOK_FAMILIES: frozenset = frozenset({"setblock", "fill"})

#: 容器键 → 宽度档（只对 `CMD_SIGN_BOOK_FAMILIES` 生效）。
#: `messages` 数组（告示牌 front_text/back_text 的消息，含 `{text:…}` 复合元素）按
#: 整面档 `sign`；`pages` 数组（成书页，含 `{raw:…}` 复合元素）按 `book`。
#: 直接引号元素（`messages:['Hello']` / `pages:['"…"']`）键本身在 `WIDTH_BY_KEY`
#: （`sign_line` / `book`），优先走原有路径，行为不变 —— 「none → sign」
#: 只针对原先落到 `none` 的复合元素。
CONTAINER_WIDTH_TIERS: Dict[str, str] = {"messages": "sign", "pages": "book"}

#: 键名可带命名空间前缀（`minecraft:item_name`），归宽度时剥掉（预筛词同形）。
_NAMESPACE = re.compile(r"^minecraft:")

#: 里「显示名是**位置参数**」的四族（其文本参数没有键名，不能按键名过滤）。
POSITIONAL_FAMILIES: frozenset = frozenset({"team", "bossbar", "scoreboard", "title"})

#: 主参数**本身就是组件**的族（`tellraw <目标> <组件>`）。这些族的裸引号串
#: （`tellraw @a "纯文本"`）是组件本体，不是「碰巧带引号的裸词」——  的补收
#: 只看 `[`/`{`，漏掉了这种合法写法（实测审计 A 桶实证）。
COMPONENT_ARG_FAMILIES: frozenset = frozenset({"tellraw"})

#: 组件形态的开头字符：`{` / `[`。**引号不算**——引号只是「文本的边界」，
#: `title @p title "X"` 是位置参数的**引号写法**，不是 JSON 组件。
#: 把 `"`/`'` 算进来会让 `_positional_span()` 早退、退回键名扫描器，整条静默丢失。
_COMPONENT_HEADS = "{["

#: 被 `registry` 归为 `structural`、但**参数是 SNBT 复合**的族。
#:
#: `function <命名空间:路径> {line1:"…",line2:"…"}` 是地图对话的标准写法：参数里的
#: `line1` / `line2` 就是玩家逐帧看到的对白。`structural` 的语义是「纯结构命令、
#: 无玩家可见文本」，这一族在**带 SNBT 参数**时不成立 —— 同一族不带参数（
#: `function demo:noop`）本来也收不到任何字面量，所以放行不会带来噪音。
#: 只放 `function` 一个：其余 structural 族（`tag` / `advancement` …）的参数是
#: 资源位置或计分项，把它们的引号串收进来只会送翻机器标识。
SNBT_ARG_FAMILIES: frozenset = frozenset({"function"})
#: 单引号 / 双引号包住的「组件字符串」：`item_name='"Magic Wand"'`。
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
    #: 最近一个**带键**的祖先容器键。`messages:[{text:"X"}]` 里 `text` 的
    #: 直接容器是无键内层 compound（`container=None`），`outer` 回溯到 `messages`；
    #: `_width_of()` 靠它判「这条字面量运行时会写进牌面 / 书页」。只读不回写，
    #: 不参与 `as_public()` 输出与骨架 / 重建（行为零变化）。
    outer: str | None = None
    #: 引号是否闭合（Q：`False` ⇒ 该字面量一路吞到行尾仍未收引号）。
    closed: bool = True
    #: 管着这个字面量的**最近一个带键数组帧**在行内的字符下标。
    #:
    #: `custom_name=[{"text":"Ancient"},{"text":" Silver"},…]` 的四个碎片属于
    #: 同一个数组（同一个名字），但它们在 `entries` 里是四条互不可见的 `todo`，
    #: 模型会把这个名字压进前几条、末条留空。`detect` 靠这个下标把同数组成员归到
    #: 一起、把整串写进 `hints.context`。**只读、只进 `as_public()` 给 detect 用**：
    #: 不进 `entries.hints` schema、不参与骨架 / 重建（行为零变化）。
    array_start: int | None = None
    #: **物理序号**：本字面量在「整行全部字符串字面量」（含未收、含空串）里的下标。
    #:
    #: 与 `slot` 的区别是这一条存在的全部理由：`slot` 数的是**已收**列表，一条译文的
    #: 余量变成纯空白后（`'\n\n The '` → `'\n\n '`），`_filter_component_tokens()`
    #: 会把它从已收列表里剔掉，后续 `slot` 整体前移 ⇒ 写回把译文怼进下一个槽。
    #: 物理序号不受内容影响（只随引号单元增减），是**跨写回稳定**的定位键。
    #: `slot` 语义保持不变（`stable_key` / `uid` 不漂）。
    lex: int = 0
    #: 本字面量属于**哪个外层载体字面量**（嵌套命令下钻）。
    #:
    #: `{Command:"give @a …[fallback:\"8 Digits\"]"}` 里 `8 Digits` 是外层 `Command`
    #: 值的**内层文本**：它的 `start` / `end` 是**内层命令串自己的**下标，不是整行的。
    #: 所以它不参与整行的线性拼接（`rebuild_line_tokens()` 见到 `nest_of is not None`
    #: 就跳过），而是由外层节点先重建内层串、再整体转义回写。值是外层的 `lex`。
    nest_of: int | None = None

    def as_public(self, width: str) -> dict:
        """对外形态（`detect` / `apply` 依赖前 5 个键；后两个只给分组与定位用）。"""
        return {
            "slot": self.slot,
            "key": self.key,
            "text": self.text,
            "quote": self.quote,
            "width": width,
            "array_start": self.array_start,
            "lex": self.lex,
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


def unescape(raw: str) -> str:
    """命令串内容解码的**公开入口**（审计侧也要同一套，别再各写一份）。

    语义与 `_unescape()` 完全一致：只认 `\\\\ \\" \\' \\n \\t \\r`，其余转义
    （`\\uE063` 这类）原样保留。审计原先自带一份「`\\X` → `X`」的解码，于是
    同一个字面量在提取侧是 `\\uE063`、在审计侧是 `uE063` —— 对不上条目则判漏扫、
    又被 `looks_text` 认成待翻文本，一条串同时制造「漏扫 + 假翻」两个结论。
    """
    return _unescape(raw)


def escape_text(text: str, quote: str | None) -> str:
    """按引号风格转义（**只输出内容，不加引号**）。

    * `quote` 为 `"` / `'`：`\\` → `\\\\`、引号本身 → `\\<quote>`、换行 → `\\n`、制表 → `\\t`；
    * `quote is None`（`message` 族裸文本）：只处理换行，不加引号、不转义反斜杠。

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
    （M 判据要知道「键」也是引号单元）。这是同一次扫描的第二项输出，
    不构成第二套引号识别。

    `component_root`为真表示这段是**组件本体**（`[/{` 已出现）：组件数组的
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
            # `at` 只给 `Literal.array_start` 用（同数组成员归组），不参与任何判据。
            stack.append({"open": char, "key": pending_key, "at": index})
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


def _keyed_array_frame(stack: Sequence[Dict[str, object]]) -> Dict[str, object] | None:
    """从栈顶往回找**最近的带键数组帧**；返回该帧（含键名与行内下标），找不到返回 `None`。

    「找到带键数组帧但键不在 `COLLECT_KEYS` 里」也算找到了（调用方按 `None` 键判），
    因为这时**不能**再往外观望，否则 `{custom_name:[{x:["a"]}]}` 里的 `a` 会被误收。

    取「最近」而不是「栈顶」：`custom_name=[[["a"]]]` 的中间层数组帧没有键，
    只有再往里一层才能碰到 `custom_name` 那个帧。
    """
    for frame in reversed(stack):
        if frame.get("open") != "[":
            continue
        frame_key = frame.get("key")
        if not isinstance(frame_key, str) or not frame_key:
            continue
        return frame
    return None


def _nearest_array_frame(stack: Sequence[Dict[str, object]]) -> Dict[str, object] | None:
    """从栈顶往回找**最近的数组帧**（`[`），不看它带不带键。

    这是 `Literal.array_start` 的取法：`custom_name=[[["a"],["b"]]]` 里 `a` 与 `b`
    各自属于一个内层数组，不该被当成同一串的两段；而 `custom_name=[{"text":"A"},
    {"text":" B"}]` 的复合元素会被跳过，两段都落到 `custom_name` 那一个数组上。
    """
    for frame in reversed(stack):
        if frame.get("open") == "[":
            return frame
    return None


def _keyed_array_slot(stack: Sequence[Dict[str, object]]) -> str | None:
    """`_keyed_array_frame()` 的薄封装：键是文本键返回键名，否则返回 `None`。

    返回 `None` 有两种含义（调用方还需再判「全链无键」，不能一律当失败）：

    * 全程没有带键的数组帧 —— `tellraw @a ["",{…},"：…"]`，靠「全链无键」认；
    * 找到了带键数组帧，但键不在 `COLLECT_KEYS` 里 —— `Tags:[…]` / `id:[…]`。
    """
    frame = _keyed_array_frame(stack)
    if frame is None:
        return None
    frame_key = str(frame.get("key"))
    bare = _NAMESPACE.sub("", frame_key)
    return frame_key if (frame_key in COLLECT_KEYS or bare in COLLECT_KEYS) else None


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

    #: 向栈底回溯最近一个带键的祖先帧。内层 `{text:…}` compound 无键，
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

    # hover 的 `value` 算不算可见文本取决于同层 `action`（只有 show_text 才有文本）。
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
    # 1.20.4 之前的物品 NBT 显示名是 `tag.display.Name`（值是字符串化组件
    # `"\"Sword Book\""`）。`Name` 不能进 `COLLECT_KEYS` —— `Data.Version.Name`、
    # `Objectives.*.Name` 这些内部标识满地都是 —— 只认「父键正好是 `display`」这一种
    # 语境。实测实证：`give … display:{Name:"\"a bad potion\""}` 与
    # `summon villager … Offers.Recipes[].sell.tag.display.Name` 共 21 条书名 / 药水名
    # 因此从未建条目，`audit` 侧（它按载体白名单读）判成 A 漏扫。
    if not collected and bare_key == "Name" and container_key:
        collected = _NAMESPACE.sub("", str(container_key)) == "display"
    if effective_key in NEVER_COLLECT_KEYS:
        collected = False
    if effective_key == "value" and container_key is not None:
        if container_key in HOVER_CONTAINERS:
            action = stack[-1].get("action") if stack else None
            # `show_item` / `show_entity` 的 value 是 SNBT 物品/实体串，不是文本
            collected = action is None or action == "show_text"
        else:
            collected = False
    elif effective_key == "value":
        collected = False

    # 组件本体里的**无键引号串**有两种形态，都必须收：
    #
    # 1. 祖先帧全无键（`tellraw @a ["",{"text":"a"}, "：…"]` 的第三个元素）；
    # 2. 落在某个**文本键**的数组里（`custom_name=[{"text":"A"}," B"]` /
    #    `CustomName:["a","b"]` / `text:[…]`）。数组键就是它的键名，只是
    #    `custom_name` / `CustomName` / `text` 这些只在 `INLINE_TEXT_KEYS` 里，
    #    不在 `ARRAY_TEXT_KEYS`，上面那步「数组元素继承容器键」接不住 —— 于是
    #    `give @s clock[custom_name=[{"text":"A"}," B"," C"," D"]]` 只收到 `A`。
    #
    # 只认引号串：`execute` 这类组件族的裸词（`stone` / `0` / `@e`）满地都是，
    # 放进来只是噪音；而带空格的片段（`" B"`）在 SNBT 里本来就必须加引号。
    if not collected and component_root and quote is not None and text.strip() and key is None:
        array_key = _keyed_array_slot(stack)
        if array_key is None:
            collected = all(frame.get("key") is None for frame in stack)
        else:
            collected = True
            effective_key = array_key

    #: 同数组成员归组用。取「最近的数组帧」的行内下标 —— 是不是文本数组由
    # `detect` 按「成员都是已收字面量」隐式保证（`Tags:[…]` 这类根本不进 literals）。
    array_frame = _nearest_array_frame(stack)
    array_start = array_frame.get("at") if array_frame is not None else None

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
        array_start=array_start if isinstance(array_start, int) else None,
    )


# --------------------------------------------------------------------------
# 形态判据：这个值**是不是**命令
# --------------------------------------------------------------------------

#: 命令首词的字符集。命令字面量（含命名空间 `mod:cmd`、带点的插件命令）只由
#: ASCII 字母 / 数字 / `_` / `-` / `.` / `:` 组成。
_COMMAND_TOKEN = re.compile(r"[A-Za-z0-9_.:\-]+")


def is_command_shaped(text: str) -> bool:
    """这个值是否具备命令的**形态**（首词是命令字面量）。

    只判形态、**不判认不认识** —— 「认不认识」归 `_detect()` + `registry.COMMAND_FAMILIES`
    （那才是 `census` 与 `unsupported` 的口径）。实测反例（某图 chunk [23,29] 的
    命令方块）：`{Items:[{Slot:13b,id:"minecraft:ghast_tear",count:1}` —— 作者把 SNBT
    片段粘进了 `Command`。它不可能被执行，也不可能是玩家可见文本：首词不是命令
    ⇒ 不该进 `census`（census 数的是命令首词），也不该判 `unsupported`（那是「未知命令」
    的桶，专等着人去补登记表）。

    **不猜自然语言**：`bewahren. Unmittelbar …` 这类散文首词仍落在字符集内，照旧判
    「命令形态」→ `unsupported` 交人工。收紧只认「命令字面量里不可能出现的字符」
    （`{ } [ ] " ' , = ! ?` 等）。

    自然语言整句另由 `looks_like_prose()` 判 —— 那个判据要求「顶层无命令语法字符 +
    至少 3 个纯字母词 + 至少 2 个词内部有大写」，只覆盖大小写混写的叙事句，不与本函数
    的字符集判断冲突。
    """
    stripped = (text or "").strip()
    if not stripped:
        return False
    if stripped.startswith("$"):
        return True  # `.mcfunction` 宏行归 `MACRO_FAMILY`，形态判据不介入
    probe = stripped[1:] if stripped.startswith("/") else stripped
    probe = probe.lstrip()
    if not probe:
        return False
    return _COMMAND_TOKEN.fullmatch(probe.split()[0]) is not None


#: 散文判据里「顶层出现即算命令语法」的字符。数字同理，另外单独判。
_PROSE_SYNTAX = frozenset("@~^=:{}[]\"'")

#: 纯字母 token（首尾标点已在切词时剥掉）。
_PROSE_WORD = re.compile(r"[A-Za-z]+")

#: 「词内部还带大写」——大小写混写的标志（`WILl` / `LEAVINg` / `NOw`）。
_PROSE_INNER_CAP = re.compile(r"[A-Z]")


def looks_like_prose(text: str) -> bool:
    """整段是否像**自然语言叙事句**而非命令（只判大小写混写那一类）。

    场景：作者把整句台词写进命令方块的 `Command`（实测
    `I WILl Be LEAVINg NOw!` 等 10 条）。这类值首词 `I` / `HELLo` 恰落在
    `_COMMAND_TOKEN` 字符集内 ⇒ 会被当命令下钻，`scan_line()` 不认识 ⇒ `unsupported`，
    闸门第 1/2 道直接阻断；而它既不可能被执行，也不是玩家正常游玩能看到的文本。

    判据：

    1. 出现 `@ ~ ^ = : { } [ ] " '` 或任何数字 ⇒ **不是**散文（交原逻辑）。这些字符
       同时是引号 / 括号的开字符，所以「顶层」判定不需要维护嵌套状态；
    2. 按空白切词、剥首尾 `,.;:!?`，统计纯字母词数 `words` 与「除首字母外还有大写」的
       词数 `mixed`；
    3. `words >= 3 且 mixed >= 2` ⇒ 散文。

    只覆盖大小写混写（喊叫体）这一类，全小写散文（`bewahren. Unmittelbar …`）照旧判
    「命令形态」交人工 —— 宁可漏放，不误把未知 mod 命令（全小写）静默跳过。
    **已登记族一律判否**（`say I WILl Be LEAVINg NOw!` 是正常命令，不在这里拦），
    所以调用点不必自己再判一遍族表。
    """
    stripped = (text or "").strip()
    if not stripped:
        return False
    if stripped.startswith(("/", "$")):
        return False  # 显式命令前缀 / 宏行，形态判据已定论
    if _detect(stripped)[0] != "other":
        return False  # 已登记族：整行就是命令，字面量归 scan_line
    # 顶层扫描：引号 / 括号本身就在拦截集里，命中即返回，无需维护嵌套状态
    # （嵌套内部的字符必然先遇到它的开引号 / 开括号）。
    for ch in stripped:
        if ch in _PROSE_SYNTAX or ch.isdigit():
            return False
    tokens = [token.strip(",.;:!?") for token in stripped.split()]
    words = [token for token in tokens if _PROSE_WORD.fullmatch(token)]
    mixed = [word for word in words if _PROSE_INNER_CAP.search(word[1:])]
    return len(words) >= 3 and len(mixed) >= 2


# --------------------------------------------------------------------------
# 嵌套命令串：`data … {Command:"<整条命令>"}` 里的可见文本
# --------------------------------------------------------------------------

#: 命令串下钻的深度上限。`audit.command_texts()` 已改为复用 `scan_line()`，
#: 所以「同源」由结构保证，深度只在本模块维护一份。
CMD_NEST_DEPTH = 2

#: 命令的**子命令**词（`execute as` / `data merge` / `data modify storage` …）。
#: 这些词不是参数、也不是可见文本，但它们的出现证明「这串是一条命令」。
_SUBCOMMANDS = frozenset(
    {
        "as", "at", "if", "unless", "run", "in", "positioned", "facing", "rotated",
        "anchored", "align", "on", "summon", "store",
        "merge", "modify", "get", "remove", "insert", "append", "prepend", "set",
        "block", "entity", "storage",
    }
)

#: 第二个 token 形似命令参数（选择器 / 数字 / SNBT / 资源位置 / 引号串）。
_ARG_LIKE = re.compile(r"@[apresn]|^-?\d|\{|\[|:|/|\"|'")


def _looks_like_command(text: str) -> bool:
    """判「这段字面量是不是一条命令」——**不做形状猜测**，只认三种硬证据。

    为什么不能只看首词：`give` 是命令族，但 `"give me a break"` 是一句台词。
    实测这一条会把它当命令去解析，然后把 `me` / `break` 当参数丢掉。

    三条证据任一成立才算：
    1. 以 `/` 开头且去掉斜杠后的首词是已登记命令族；
    2. 第二个 token 是**子命令词**（`execute as` / `data merge`）；
    3. 第二个 token 形似参数（`@a` / 数字 / `{` / `[` / `:` / `/` / 引号）。

    12 个边界样本实测全过（`give me a break` / `say hi` / `Kill the boss` 全判否）。
    """
    s = (text or "").strip()
    if not s:
        return False
    if s.startswith("/"):
        return _detect(s[1:].split(" ", 1)[0])[0] != "other"
    tokens = s.split()
    if len(tokens) < 2 or _detect(tokens[0])[0] == "other":
        return False
    return tokens[1] in _SUBCOMMANDS or bool(_ARG_LIKE.search(tokens[1]))


# --------------------------------------------------------------------------
# family 判定
# --------------------------------------------------------------------------

_COMPILED_PATTERNS = tuple(
    (re.compile(pattern, re.IGNORECASE), family) for pattern, family, _note in registry.COMMAND_PATTERNS
) + tuple((re.compile(pattern, re.IGNORECASE), family) for pattern, family in EXTRA_PATTERNS)

#: 宏变量 `$(name)`。名字只由 `[A-Za-z0-9_]` 组成（官方宏语法），不会嵌套括号。
_MACRO_REF = re.compile(r"\$\([^()]*\)")


def is_macro_line(line: str) -> bool:
    """这一行是不是 `.mcfunction` 宏行（行首 `$`，允许前导空白）。

    `.mcfunction` 的宏行以 `$` 起头，`$(name)` 之类的宏变量在**运行期**展开 ——
    静态看不到它会被替换成什么。`_detect()`（是否剥 `$` 解析内层）与 `_collect()`
    （引号内含宏变量的字面量不收）共用这一份判据，两处不得各写一个 `startswith`。
    """
    return (line or "").lstrip().startswith("$")


def has_macro_ref(text: str) -> bool:
    """`text` 里是否含宏变量 `$(…)`。

    引号**内**的宏变量同样算：替换发生在命令解析之前，`{text:"Hello $(name)"}` 到游戏里
    是一句完整的话 —— 但静态只有「变量名 + 固定文本」混在一起的一个片段。整条不收
    （宁可留着英文让人看见），绝不把 `$(name)` 当译文的一部分翻掉或写坏。
    """
    return _MACRO_REF.search(text or "") is not None


def _detect(line: str, _allow_macro: bool = True) -> tuple:
    """返回 `(family, mode, region_start)`；`mode` 只对 `title` 族有意义。

     的正则以 `\\s+` 结尾，而 `team add red`（不带显示名）行尾没有空格；故匹配
    时在右侧补一个空格再匹配，`region` 夹回原行长度 —— 这样「合法但省略显示名」
    的写法也判为已识别、字面量为 0 条（不得因缺尾随空格掉进 `other`）。

    以下几种写法同样算已识别：

    * 命令方块 / `.mcfunction` 里常见的**前导斜杠**（`/tellraw …`、`/setblock …`）
      只影响前缀判定：把它从 `probe` 去掉，`region` 仍按**原文下标**返回（加上
      `lead + slash`），保证 `rebuild_line()` 逐字节保真、不吞掉斜杠。
    * 前缀未命中时改查 `registry.COMMAND_FAMILIES`（与 `check` 第 2 道
      census 同源）：已登记的族一律判「已认出」，未登记的才落 `other`。
      `"pattern"` 类的合法子命令（`scoreboard players reset …`）判「已认出、无字面量」；
      `"component"` / `"structural"` 类把 `region` 落在首词之后交给 `_collect`。

    **`$` 宏行剥掉一层 `$` 后按内层命令解析**：`$tellraw @s {…}` 与 `tellraw @s {…}`
    的组件结构完全一样，`region` 加上 `$` 的偏移后仍是**原文下标**，所以写回天然保留
    `$`（token 带绝对下标，`rebuild_line_tokens()` 原样回写）。三条退化路径退回
    `MACRO_FAMILY`（已认出、0 字面量）而不是硬猜：

    * 内层仍以 `$` 开头（`$$(cmd)` / `$(thecommand)`）—— 整条命令由运行期决定；
    * 内层首词未登记（`$(x) foo`）—— 认不出就没有可信的字面量边界；
    * 内层非宏但 `_detect()` 判 `other`（同上，另含空内层）。

    引号内含宏变量的字面量由 `_collect()` 逐条剔掉（见 `has_macro_ref()`）—— 覆盖的
    是**文本**，不是宏：`$tellraw` 里的 `[Click to save]` 该翻，`{text:"$(name)"}`
    整条不动。
    """
    text = line or ""
    stripped = text.lstrip()
    lead = len(text) - len(stripped)
    slash = 1 if stripped.startswith("/") else 0
    probe = stripped[slash:].rstrip() + " "
    # `.mcfunction` 宏行（行首 `$`）：剥一层 `$` 后按内层命令解析（见 docstring）。
    if probe.startswith("$"):
        inner_start = lead + slash + 1
        inner = text[inner_start:]
        if not _allow_macro or not inner.strip() or is_macro_line(inner):
            return registry.MACRO_FAMILY, None, len(text)
        family, mode, inner_region = _detect(inner, _allow_macro=False)
        if family == "other":
            return registry.MACRO_FAMILY, None, len(text)
        return family, mode, min(inner_start + inner_region, len(text))
    for pattern, family in _COMPILED_PATTERNS:
        match = pattern.match(probe)
        if match is None:
            continue
        mode = None
        if family == "title":
            title_match = _TITLE_MODE.match(probe)
            mode = title_match.group(1).lower() if title_match else None
        return family, mode, min(lead + slash + match.end(), len(text))

    first = registry.command_word(probe)
    # `family_class()` = 登记表 + 配置追加的 structural 词（不许另抄一张清单）
    known_class = registry.family_class(first)
    if known_class is None:
        return "other", None, 0
    if known_class == "pattern":
        # 已登记但族前缀未命中的合法子命令形态：已认出、无字面量。
        # region 取到行尾 ⇒ `_collect` 见空 raw ⇒ 0 条，绝不掉回 other。
        return first, None, len(text)
    # component / structural：region 落在首词之后（+1 吞掉分隔空白）
    return first, None, min(lead + slash + len(first) + 1, len(text))


def _positional_span(text: str, family: str, mode: str | None, region: int) -> tuple | None:
    """位置参数的字符区间；不适用时返回 `None`。

    返回 `(start, end, quote)`：`start`/`end` 覆盖整段（**含引号**），`quote` 为
    `None`（裸文本）或引号字符（整段被一对引号包住）。

    `rest` 为空（`team add red` 这类合法省略）或以组件（`{` / `[`）开头时返回
    `None` —— 前者 0 条、后者走键名路径。

    引号写法在这里解掉。只认「整段一对引号」：`"a" b`（多段）、`"a" + "b"`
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
    """位置参数的 `key` 与 `width`（各族参数名 → 宽度档）。"""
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
    """文本组件族丢掉空串字面量，避免把 `messages:['','','','']`
    之类的纯结构空槽误建成 `todo` 条目。`scan_line()` 与 `rebuild_line()` 都经
    `_collect()` 走本函数，过滤口径一致，整行重建仍逐字节保真。
    """
    if registry.family_class(family) != "component":
        return tokens
    return [token for token in tokens if str(token.text).strip()]


#: `data … storage …` 的形态前缀（`modify` / `merge` 才可能带字面量值；
#: `get` / `remove` 不写值）。
_STORAGE_CMD = re.compile(r"^\s*(?:modify|merge)\s+storage\s", re.IGNORECASE)


def _collect_storage_bare(family: str, text: str, region: int, tokens: List[Literal]) -> List[Literal]:
    """`data … storage … set value "纯文本"` 的**裸字符串**取值。

    为什么只有这一种形态需要补：

    * `data merge storage <id> {text:"…"}` 这种**带 SNBT 包裹**的写法，键名 `text`
      本来就进 `COLLECT_KEYS`，早已被 `data` 族的通用扫描器收走（已核实）；
    * 真正漏的是**裸字符串**：`data modify storage <id> <path> set value "纯文本"` ——
      它的键名是 SNBT 关键字 `value`，而 `value` 只在 `hoverEvent` / `hover_event`
      容器下才 collected（悬停文本口径），所以这条值一直被丢掉。

    判据刻意**只看键名 `value` + 引号存在**：不按「值像不像文本」去猜，长度/字符判定交给
    `classify.looks_text()`（单一来源）—— 本函数只负责「让它有机会被判定」。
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


def _expand_nested(text: str, outer: Sequence[Literal]) -> List[Literal]:
    """对「载体键的值是一条命令」的字面量做**一层下钻**，收出内层可见文本。

    现场：`data merge block … {Command:"/give @a cyan_dye[custom_name=
    {translate:"ftt.item.digits8",fallback:"8 Digits",…}]"}` 里 `Command` 的值是
    **另一条命令**，串内还有 SNBT（`fallback:"8 Digits"`）。`_scan_literals()` 遇到
    `\\"` 就跳过两个字符，于是把整串当一个字面量收下、**不递归进串内的引号** ——
    `fallback:"8 Digits"` 从来没被收集，真图 11 条语言分支（`8 Digits` / `8 dígitos` /
    `8 chiffres` / …）与 `reset.mcfunction` 里 7 条全属此类。

    为什么必须下钻而不是「整串当文本」：`Command` 的值本身不是可见文本，是命令。
    整串收进来会被 `looks_text` 判成英文、送翻、再写回成中文 ⇒ 命令直接废掉。

    **只收内层、不收外层**：外层那个 `Command` 字面量保持 `collected=False`，
    它的任务是「当内层重建的容器」（见 `rebuild_line_tokens()` 的 `nest_of` 分支）。

    深度上限 `CMD_NEST_DEPTH`，且**只认 `_looks_like_command()` 判为命令的串** ——
    `Command:"give me a break"` 是一句台词，下钻会把 `me` / `break` 当参数丢掉。
    内层串在**它自己的一串下标**里扫描（`start` 从 0 起），所以 `nest_of` 必须带外层
    `lex`：内层的 `start` / `end` 不能拿去拼整行。
    """
    if CMD_NEST_DEPTH <= 0:
        return []
    out: List[Literal] = []
    for index, token in enumerate(outer):
        holder = str(token.outer or token.key or "")
        if holder not in registry.CMD_CARRIER_KEYS:
            # `command` / `Command` 两种形态都在 `CMD_CARRIER_KEYS` 里；其余键的值
            # 不是命令串（`LastOutput` 是输出快照，明确不碰）。
            continue
        if token.quote is None:
            continue
        inner = str(token.text or "")
        if not inner.strip() or not _looks_like_command(inner):
            continue
        family, mode, region = _detect(inner)
        if family in ("other", "message") or family == registry.MACRO_FAMILY:
            # 认不出族 ⇒ 内层没有可信的字面量边界。`message` 同理：整段正文由
            # `scan_line()` 自己的裸文本分支处理，这里只做「一层」的展开。
            continue
        if registry.family_class(family) == "structural" and family not in SNBT_ARG_FAMILIES:
            continue
        if not inner[region:].strip():
            continue
        component_root = (
            "[" in inner[region:] or "{" in inner[region:] or family in COMPONENT_ARG_FAMILIES
        )
        children = _scan_literals(
            inner, region, len(inner), component_root=component_root
        )
        _collect_storage_bare(family, inner, region, children)
        for child in children:
            if not child.collected:
                continue
            child.nest_of = index
            out.append(child)
    return out


def _collect(
    text: str, family: str, mode: str | None, region: int, keep_all: bool = False
) -> List[Literal]:
    """按族收字面量 + 宏行护栏（`_collect_raw()` 的唯一外层）。

    宏行的护栏**只从「可翻」一侧剔**，物理序号一律不动：

    * `keep_all=False`：含 `$(…)` 的字面量整条丢掉 —— 它不该进条目、不该被翻；
    * `keep_all=True`：**保留 token**（`lex` 是整行字面量的物理序号，剔一个就让后面
      全部前移、写回串位），只把它的 `collected` 置 `False` —— `scan_line()` 的
      `literals` 与 `tokens` 都据此过滤，两侧同序。

    这就是「slot 会漂、lex 不漂」的同一条分工。
    """
    tokens = _collect_raw(text, family, mode, region, keep_all=keep_all)
    if not is_macro_line(text):
        return tokens
    if keep_all:
        for token in tokens:
            if has_macro_ref(str(token.text)):
                token.collected = False
        return tokens
    return [token for token in tokens if not has_macro_ref(str(token.text))]


def _collect_raw(
    text: str, family: str, mode: str | None, region: int, keep_all: bool = False
) -> List[Literal]:
    """组件入口：按键名过滤的组件路径 + 位置参数路径（唯一实现）。

    `scan_line()` 与 `rebuild_line()` / `rebuild_line_tokens()` 必须共用本函数，否则
    「扫到的」与「重建的」字面量集合会分叉（整行重建的前提）。

    `structural` 族（纯结构命令、无玩家可见文本）直接 0 字面量；
    `component` 族复用既有通用扫描器并过滤空串，不新造逐族重建器。
    `data … storage …` 的裸字符串值额外补收（见 `_collect_storage_bare()`）——
    必须在**过滤 `collected` 之前**跑，否则那条 `value` 早被丢掉了。

    `keep_all=True` 时**不做任何过滤**（未收的、空串的、纯空白的全留），并按物理顺序
    给每个 token 打上 `lex`。这是写回侧的定位轴：内容变了只要引号单元数不变，`lex`
    就不变（`slot` 是已收列表下标，纯空白余量会被剔掉而整体前移）。
    """
    if family in ("other", "message") or family == registry.MACRO_FAMILY:
        return []
    if registry.family_class(family) == "structural" and family not in SNBT_ARG_FAMILIES:
        return []
    raw = text[region:]
    if not raw.strip():
        return []

    # 这段里有组件本体（`[/{`）才启用「无键引号串」补收 —— 没有数组/对象语义的
    # 位置参数字面量不会走到这里，故不按族再划一次线（`tellraw` 归 pattern 也带组件）。
    # `tellraw <目标> <组件>` 的主参数**就是**组件，裸引号串同样算组件本体。
    component_root = "[" in raw or "{" in raw or family in COMPONENT_ARG_FAMILIES

    def _picked(all_tokens: List[Literal]) -> List[Literal]:
        """补收 storage 裸串 ⇒ 嵌套下钻 ⇒ 打物理序号 ⇒（非 keep_all）只留 collected。"""
        _collect_storage_bare(family, text, region, all_tokens)
        nested = _expand_nested(text, all_tokens)
        for order, token in enumerate(all_tokens):
            token.lex = order
        for order, token in enumerate(nested):
            # 内层字面量的物理序号接在外层之后（互不重叠：它们属于另一条串）
            token.lex = len(all_tokens) + order
        if keep_all:
            return list(all_tokens) + list(nested)
        return _filter_component_tokens(
            family, [token for token in all_tokens if token.collected]
        ) + [token for token in nested if token.collected]

    if raw.strip()[0] in _COMPONENT_HEADS:
        return _picked(_scan_literals(text, region, len(text), component_root=component_root))

    span = _positional_span(text, family, mode, region)
    if span is None:
        return _picked(_scan_literals(text, region, len(text), component_root=component_root))
    start, end, quote = span
    key, width = _positional_key(family, mode)
    # 引号写法取内层（`_unescape` 与 `_scan_literals` 同一套解码），重建时由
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
    """`title` 族按模式参数取档，其余族默认 `none`（`actionbar` 不进表）。"""
    if family == "title":
        return {"title": "title", "subtitle": "subtitle"}.get(str(mode), "none")
    return "none"


def _width_of(literal: Literal, family: str, mode: str | None) -> str:
    """位置参数显式给档优先；否则键优先（`messages` → `sign_line`）；再否则族默认档。

     增补一层：`setblock`（`fill` 归 structural，见 `CMD_SIGN_BOOK_FAMILIES`）
    里 `messages:[{text:"…"}]` / `pages:[{raw:"…"}]` 的**复合元素**——自身键
    （`text` / `raw`）不在 `WIDTH_BY_KEY`，原先落到族默认 `none` ⇒ V3 完全不查宽度。
    这类字面量的归属用 `container` / `outer`（最近带键祖先）判：落在 `messages`
    ⇒ `sign`，落在 `pages` ⇒ `book`（`none → sign` / `book`）。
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


#: 选择器实体引用（`@e[...]` / `@a[...]` 里的 `name=` 与 `nbt={CustomName:...}`）。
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
#: 单引号包双引号 —— `nbt={CustomName:'"Guard Benzilla"'}`。只剥一层会留下
#: `"Guard Benzilla"`，而条目 `original` 是从 NBT 读出的裸文本 `Guard Benzilla`，
#: `classify._is_coupled()` 的集合成员判定就永远不成立 ⇒ 保护静默失效。
#:
#: 为什么必须设上限：无限剥会把真带引号的原文剥空（实测有 96 条 `'" "'` 单空格形态，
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
    """把选择器里 `CustomName` 的值折成**条目原文**该有的形态。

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
    """该行所有选择器里**被引用的实体名**（去重、保首次出现顺序）。

    覆盖两种写法：

    * `@e[name=Guide]` / `@e[name="Guide"]` —— 选择器的 `name` 参数；
    * `@e[nbt={CustomName:"Guide"}]` / `nbt={CustomName:{text:"Guide"}}` —— NBT 里的
      `CustomName`。组件形态取 `text` 值；纯字符串形态取字面量。

    返回的是**被引用的原文**，由 `classify` 拿来与 `CustomName` 条目的 `original` 比对，
    命中即判 `kept / coupled`（不翻）。本函数只做提取，不做任何「该不该翻」判断。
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
    """行骨架：每个字符串字面量的**内容**换成 `\\x00`，引号字符保留。

    `message` 族（`say` / `tell` / `msg` / `w` …）的正文整段换成哨兵（无引号）；
    已含哨兵的串再次调用结果不变（幂等）。骨架只由结构决定，与字面量取值无关（性质 1）。
    """
    text = line or ""
    family, mode, region = _detect(text)
    if family == "message":
        # 命令词与目标参数之后整段是一个裸字面量，整段换成哨兵
        return text[:region] + SENTINEL
    # 其余族（含未识别的 other）都按结构替换字符串值，键名保持原样
    spans = [
        (token.cstart, token.cend)
        for token in _scan_literals(text, 0, len(text))
        if token.quote is not None
    ]
    bare = _positional_span(text, family, mode, region)
    if bare is not None and bare[2] is None:
        # 位置参数的裸文本同样进骨架：否则改显示名会改行身份（性质 1）。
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
    """行身份：`sha1(骨架)[:8]`。

    入参可以是原始行，也可以已经是骨架（`skeleton()` 幂等，重复施加无副作用），
    因此 `skeleton_hash(line) == skeleton_hash(skeleton(line))`。
    """
    shape = skeleton(line_or_skeleton or "")
    return hashlib.sha1(shape.encode("utf-8")).hexdigest()[:8]


def loose_texts(line: str, skip_holders: Iterable[str] = ()) -> List[str]:
    """一行里**不认识的写法也能收**的候选文本 —— 只给 `detect._note_unregistered()` 当绊线。

    与 `scan_line()` 的分歧只有一处、且有方向性：

    * `scan_line()` 按**已登记的族与键表**严格收（宁缺）—— 载体键没登记（`greeting:`）
      就一个字面量都收不到；
    * 本函数不看族、不看键表（宁滥）—— 只要「带引号 + 键名不是 `NEVER_COLLECT_KEYS`」
      就算候选，`greeting:"…"` 也能收出来。

    前者漏的正是后者多出来的，这就是「绊线」的全部作用：**发现**提取层漏了东西，
    再交给 `judge()` 判该不该翻。它不参与建条目、不参与重建、不改任何既有输出。

    为什么必须有这一份：`detect._note_unregistered()` 原先拿
    `audit.command_texts()` 当「独立第二意见」，而那个函数已被改成 `scan_line()`
    的薄封装 —— 同源之后绊线永远看不见「提取层没收」的东西，`carrier:unregistered`
    这条路径就彻底失效了（`case_b5_unregistered_carrier_is_unsupported` 当场变红）。
    所以「宽松看一遍原文」这件事必须由提取层自己提供，且**不能**与严格路径共用判据。

    `skip_holders`：已知的机器标识键（调用方传 `audit.TECH_KEYS`）。这些键下的引号串
    是实体标签 / 资源 ID（`Tags:["CRT_TV"]`），不是玩家可见文本 —— 不跳过就会把
    每一行展示实体召唤都判成漏扫（实测本图 174 行里 173 行是这一类）。键名知识**不**
    在这里复制一份：`audit.TECH_KEYS` 是唯一来源，调用方负责传。

    只看引号串：裸值（`function demo:noop` 的 `noop`）是命令参数，不是文本。
    """
    skip = frozenset(skip_holders)
    text = str(line or "")
    out: List[str] = []
    for token in _scan_literals(text, 0, len(text)):
        if token.quote is None:
            continue
        key = str(token.key or "")
        holder = str(token.outer or "")
        if key in NEVER_COLLECT_KEYS or holder in NEVER_COLLECT_KEYS:
            continue  # `translate` 翻译键 / `LastOutput` 输出快照
        if key in registry.CMD_CARRIER_KEYS or holder in registry.CMD_CARRIER_KEYS:
            # `{Command:"execute as @a run …"}` 的值**是一条命令**，不是可见文本 ——
            # 整串当文本会把每一行命令都判成漏扫。内层可见文本由 `scan_line()`
            # 的递归负责，那部分不属「漏收」范畴。
            continue
        if holder in skip:
            continue
        value = str(token.text or "").strip()
        if value:
            out.append(value)
    return out


def scan_line(line: str, keep_all: bool = False) -> dict:
    """提取一行里的可译字面量（纯函数，不改入参、不写文件）。

    返回 `{"family", "skeleton", "literals", "recognized"}`；`literals` 的元素为
    `{"slot", "key", "text", "quote", "width", "array_start", "lex"}`，`slot` 按字面量在
    **已收**列表里的出现顺序从 0 起；`lex` 是它在**整行全部字符串字面量**里的物理序号
    （见 `Literal.lex`）。只有**完全未登记**的族返回空列表 + `recognized=False`；
    `execute … run tellraw …` 这类嵌套命令一律判为已认出，并把内嵌组件里的可见文本
    一并按通用扫描器收出。

    `keep_all=True` 时额外返回 `"tokens"`：整行全部字符串字面量的 `lex` / `text` /
    `collected`（按物理顺序），供写回侧按物理序号取值与重建。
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
            **({"tokens": []} if keep_all else {}),
        }

    tokens: List[dict] = []
    if family == "message":
        body = text[region:]
        # 宏行的正文里若含 `$(…)`，整段不收（与 `_collect()` 同一护栏：
        # 变量名进了译文就等于翻掉了运行期内容）。
        held = is_macro_line(text) and has_macro_ref(body)
        literals = (
            [
                {
                    "slot": 0,
                    "key": "message",
                    "text": body.strip(),
                    "quote": None,
                    "width": "none",
                    "array_start": None,
                    "lex": 0,
                }
            ]
            if body.strip() and not held
            else []
        )
        if keep_all and body.strip():
            # 物理序号 0 恒在（`message` 的整段就是一个字面量单元），被护栏挡住时只置
            # `collected=False` —— 与 `_collect()` 的 keep_all 一侧同一条规矩。
            tokens = [{"lex": 0, "text": body.strip(), "collected": not held}]
    else:
        collected = _collect(text, family, mode, region, keep_all=keep_all)
        literals = [
            token.as_public(_width_of(token, family, mode))
            for token in collected
            if token.collected
        ]
        for order, item in enumerate(literals):
            item["slot"] = order
        if keep_all:
            tokens = [
                {"lex": token.lex, "text": token.text, "collected": token.collected}
                for token in collected
            ]

    result = {
        "family": family,
        "skeleton": skeleton(text),
        "literals": literals,
        "recognized": True,
    }
    if keep_all:
        result["tokens"] = tokens
    return result


def _render_token(token: Literal, new_value: str) -> str:
    """把一个字面量的新值渲染成命令行片段（`rebuild_line*` 共用的一份写法）。

    原样回写的判断在调用方：这里只管「值确实变了」时的转义与补引号。
    """
    body = new_value
    if token.wrap:
        body = escape_text(body, token.wrap)
        body = token.wrap + body + token.wrap
    content = escape_text(body, token.quote)
    if token.quote:
        return token.quote + content + token.quote
    if token.wrap:
        return content
    if _needs_quote(new_value):
        # 裸值（SNBT `text:Test` / 位置参数显示名）：译文含中文、空格或引号时
        # 按裸词写回会解析失败，补双引号并转义。
        return '"' + escape_text(new_value, '"') + '"'
    return content


def rebuild_line_tokens(line: str, new_by_lex: Mapping[int, str]) -> str:
    """按**物理序号**重建整行：`{lex: 新值}`，未给值的位置逐字节原样回写。

    定位轴是 `Literal.lex`（整行全部字符串字面量的物理下标），不是 `slot`
    （已收列表下标）。这一条差别就是本函数存在的理由：某条译文的余量变成纯空白后
    （`'\\n\\n The '` → `'\\n\\n '`），`_filter_component_tokens()` 会把它从已收列表
    剔掉、后续 `slot` 整体前移；物理序号不受内容影响，写回不会串槽。

    `new_by_lex` 为空时**恒等返回**（第 4 道闸门的 `.mcfunction` 往返判据即
    `rebuild_line_tokens(line, {}) == line`）。
    """
    text = line or ""
    family, _mode, region = _detect(text)
    if family == "other":
        # 未登记族没有可信的字面量序列：不重建（恒等），交给闸门 1/2 去报。
        return text
    if family == "message":
        raw = text[region:]
        body = raw.strip()
        if 0 not in new_by_lex or not body:
            return text
        value = str(new_by_lex[0])
        if value == body:
            return text  # 原样回写，保字节保真
        lead = raw[: len(raw) - len(raw.lstrip())]
        trail = raw[len(raw.rstrip()) :]
        return text[:region] + lead + escape_text(value, None) + trail

    tokens = _collect(text, family, _mode, region, keep_all=True)
    if not tokens:
        return text
    # 内层字面量（`nest_of is not None`）不参与整行的线性拼接：它的 `start` / `end`
    # 是**内层命令串自己的**下标，拿去拼整行会切错位。它的新值先按 `nest_of` 归到
    # 外层节点，由外层节点重建内层串、再整体转义回写（见下面的 `nested` 分支）。
    nested: Dict[int, Dict[int, str]] = {}
    for token in tokens:
        if token.nest_of is None:
            continue
        value = new_by_lex.get(token.lex)
        if value is not None:
            nested.setdefault(token.nest_of, {})[token.lex] = str(value)
    pieces: List[str] = []
    cursor = 0
    for token in tokens:
        if token.nest_of is not None:
            continue  # 内层：由它的外层节点负责写回
        pieces.append(text[cursor : token.start])
        inner_map = nested.get(token.lex)
        value = new_by_lex.get(token.lex)
        if inner_map:
            # 外层是命令载体：先在内层串自己的下标里重建，再按外层引号风格整体转义。
            rebuilt_inner = _rebuild_inner(str(token.text), inner_map, tokens, token.lex)
            pieces.append(_render_token(token, rebuilt_inner))
        elif value is None or str(value) == token.text:
            pieces.append(text[token.start : token.end])  # 原样回写，保字节保真
        else:
            pieces.append(_render_token(token, str(value)))
        cursor = token.end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _rebuild_inner(
    inner: str, new_by_lex: Mapping[int, str], tokens: Sequence[Literal], outer_lex: int
) -> str:
    """在内层命令串**自己的下标**里重建（嵌套下钻的配套）。

    内层字面量的 `start` / `end` 相对于内层串，所以这里对 `inner` 独立跑一遍重建 ——
    不能复用整行那份 `tokens` 的下标。`lex` 映射按 `nest_of == outer_lex` 过滤后
    重新编号成内层局部序号。
    """
    members = [token for token in tokens if token.nest_of == outer_lex]
    if not members:
        return inner
    base = min(token.lex for token in members)
    local = {token.lex - base: new_by_lex[token.lex] for token in members if token.lex in new_by_lex}
    if not local:
        return inner
    pieces: List[str] = []
    cursor = 0
    for token in sorted(members, key=lambda item: item.start):
        pieces.append(inner[cursor : token.start])
        value = local.get(token.lex - base)
        if value is None or value == token.text:
            pieces.append(inner[token.start : token.end])
        else:
            pieces.append(_render_token(token, value))
        cursor = token.end
    pieces.append(inner[cursor:])
    return "".join(pieces)


def rebuild_line(line: str, new_texts: Sequence[str]) -> str:
    """按 `scan_line(line)["literals"]` 的顺序整行重建（**一次重构整行**）。

    * `len(new_texts)` 必须等于字面量个数，否则抛 `CmdkitError`；
    * 保持原引号风格与其它字节不变；
    * 新文本与原文本**逐字符相同**时，原样回写原始片段 —— 这样
      `rebuild_line(line, [l["text"] for l in scan_line(line)["literals"]]) == line`
      对含未知转义（`\\u00e9`）的行也成立（往返恒等式）。
    * 裸字面量（SNBT 裸键值 `text:Test`、位置参数显示名 `team add red red`）的新值
      不能作裸词时（含中文 / 空格 / 引号）补双引号并转义 —— 否则 `text:测试` 在游戏里
      解析失败。原文不变时仍走上面的逐字节回写，往返恒等式不受影响。

    写回侧**优先用 `rebuild_line_tokens()`**（物理序号定位，不受纯空白余量影响）；
    本函数保留给「按已收顺序逐个给值」的场合（测试与整行恒等自检）。
    """
    text = line or ""
    scan = scan_line(text)
    expected = len(scan["literals"])
    if len(new_texts) != expected:
        raise CmdkitError(
            f"new_texts 个数 {len(new_texts)} 与行内字面量个数 {expected} 不符（整行重建）"
        )

    family, _mode, region = _detect(text)
    if family == "message":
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
            pieces.append(_render_token(token, new_value))
        cursor = token.end
    pieces.append(text[cursor:])
    return "".join(pieces)


# --------------------------------------------------------------------------
# 行级语法体检（Q / C / B / K / M + 组件 JSON 可解析性）
# --------------------------------------------------------------------------

#: C：CJK 判定（基本区 + 扩展 A + 兼容区）。
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def has_cjk(text: str) -> bool:
    """文本里是否出现中日韩统一表意文字（基本区 + 扩展 A + 兼容区）。

    **判据只有 `_CJK` 这一份**：`validate` 的「已写回条目能否改判 `kept`」与
    `check` 第 6 道的只读镜像必须同口径 —— 各抄一条正则，迟早一边放宽一边收紧，
    同一条 KEEP 行就会在闸门与 validate 之间来回打架。
    """
    return _CJK.search(text or "") is not None

#: 掩码字符：字符串**值**单元 / 字符串**键**单元各用一个字符代表，串内字符不再干扰结构判定。
_MASK_VALUE = "\x00"
_MASK_KEY = "\x01"
_QUOTED_UNITS = (_MASK_VALUE, _MASK_KEY)

#: 裸字面量里**不需要引号**的字符集：SNBT 裸词与位置参数按这个集合判「能不能裸写」。
#: 中文、空格、引号、反斜杠等一律落在集合外 ⇒ 写回时必须补引号。
_BARE_SAFE = re.compile(r"^[0-9A-Za-z_.+\-]+$")


def _needs_quote(value: str) -> bool:
    """裸字面量的新值是否必须加引号才能保持「字符串」语义（空值同样要加）。"""
    return not value or _BARE_SAFE.match(value) is None

#: 组件位**按 JSON 或 SNBT 判**的命令族：五族的位置参数。
_JSON_FAMILIES: frozenset = frozenset(family for _p, family, _e in registry.COMMAND_PATTERNS)


def _unit_view(
    text: str, value_spans: Sequence[tuple], key_spans: Sequence[tuple]
) -> str:
    """把每个引号单元压成**一个**掩码字符，返回掩码视图。

    压成单字符（而非等长掩码）是为了保住「两个单元直接相邻」这个事实 ——  M 判据
    正是靠它区分 `"a""b"`（缺逗号）与 `"a","b"`（合法）。

    视图下标**不与原文对齐**（差值是前面被压缩掉的字符数），因此这里不返回下标映射：
    问题串一律不带位置（见 `_component_json_issue()`），定位靠 `rejects.json` 的
    `source_file` / `field_path` / 原文与 `check_line()` 的逐槽体检。
    """
    units: List[Tuple[int, int, str]] = [
        (start, end, _MASK_VALUE) for start, end in value_spans
    ]
    units.extend((start, end, _MASK_KEY) for start, end in key_spans)
    units.sort()

    chars: List[str] = []
    cursor = 0
    for start, end, marker in units:
        for index in range(cursor, start):
            chars.append(text[index])
        chars.append(marker)
        cursor = max(cursor, end)
    for index in range(cursor, len(text)):
        chars.append(text[index])
    return "".join(chars)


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


def _missing_comma(view: str) -> List[str]:
    """缺逗号：`}`/`]` 或某个引号单元后，紧接（仅隔空白）下一个引号单元 / 开括号。

    **括号深度感知**：闭括号后紧跟 `{`/`[` 并不总是「缺逗号」—— 命令里这三种
    形态都是合法的，它们分属**命令参数级**而非某个容器内部：

    * `setblock … minecraft:crimson_wall_sign[facing=south]{front_text:{…}}`（方块状态 → NBT）
    * `data merge entity @e[type=item,limit=1] {block_state:{…}}`（选择器 → NBT）
    * `tellraw @a[tag=X] ["a","b"]`（选择器 → 组件数组）

    判据：维护 `{` / `[` 的**显式栈**，遇闭括号**先出栈再判** —— 出栈后栈空 ⇒ 该闭括号
    属命令参数级，后面跟 `{`/`[` 合法，不报；出栈后栈非空（仍在某个容器内）⇒ 才按
    「同层紧接值」判。类型错配（`[` 配 `}`）不在这里报，交给 `_pairing()` 的 `B` / `K`。

    这条判据**只放宽、不收紧**：所有报出的 `M` 在原判据下同样会报（新判据是旧判据的
    子集），因此不会产生任何新增报警。

    已知假阴性（有意不补特例）：顶层双对象缺逗号
    `tellraw @a {"text":"a"} {"text":"b"}` 不再报 `M` —— 掩码视图上「顶层闭括号」与
    「参数级闭括号」不可区分（`tellraw @a[…]` 与 `tellraw @a …` 同形），两害相权取
    漏判：实测 32 条 `syntax_bad` 全是误判，而顶层双对象缺逗号在实测里 0 例。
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
                return [f"M: 缺逗号（'{char}' 后紧跟值）"]
            continue
        if char in _QUOTED_UNITS:
            cursor = index + 1
            while cursor < length and view[cursor] in " \t":
                cursor += 1
            if cursor >= length:
                continue
            following = view[cursor]
            if following in _QUOTED_UNITS or following in "{[":
                # 掩码字符换成可读说法（`\x00` 是值单元、`\x01` 是键单元），不影响差分
                if following == _MASK_VALUE:
                    what = "另一段文本"
                elif following == _MASK_KEY:
                    what = "一个键"
                else:
                    what = f"'{following}'"
                return [f"M: 缺逗号（字符串后紧跟{what}）"]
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

     只做三件事，且必须**在括号配对扫描里边走边改**：

    1. 键位上的裸键补双引号（键名须形如 `[A-Za-z_][A-Za-z0-9_]*` 且后面紧跟 `:`）；
    2. 字符串的单引号转双引号（内部 `"` 转义成 `\\"`，内部 `\\'` 还原成 `'`）；
    3. 值位上的无引号字符串补双引号（`{color:red}` / `["a",b]`）——
       数字与 `true` / `false` / `null` **不动**。这是 SNBT 的合法写法
       （`color:red` 在 SNBT 里就是字符串 `red`），不补就会把好的判成坏的。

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
                        body.append("'")  # 单引号里的 `\'` 就是 `'`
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

    补漏（**单一来源：全仓只此一份**，`validate` 与 `translate` 都调它）：
    `WrittenBookContent.pages` 的元素是 `Filterable<Component>`（26.3 `javap -p`），
    客户端渲染的是**解析后的文本**，不是页字符串的 JSON 源码。成书页若在源码里写成
    组件字面量（如 `["---\\n",{"translate":"book.example.rules.madeby"}]`），按源码
    量像素/行数只会得到**假溢出**（实测 `5025fb5f109f6624` 就是这种页）。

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

    **不要与另外三处「组件文本」实现合并**（各回答不同问题，合并即错判）：这里问的是
    「结构是否单一且可定位」（写回前置），键集 = `text` + 空键；`report` 问「屏幕上还有
    没有英文」（`text` + `fallback` + `extra`，不收键名）；`audit` 问「独立复算一遍」
    （`text` + `raw`，刻意不复用本函数以保留交叉验证）；`detect` 问「旧档能取到哪个
    `text`」。四份键集不同是设计。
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


def component_text_spans(text: str) -> Optional[List[Tuple[str, Tuple[int, int]]]]:
    """整条组件字面量里**每一个** `text` 节点的 `(内层文本, 引号串的字符区间)`，按源码顺序。

    与 `component_text_span()` 同一套定位判据，只是不再要求「恰好一个」。多节点组件
    （`{"text":"A","extra":[{"text":"B"}]}`）整串下发时会被 `excavate()` 整块当 JSON
    碎片保护起来 —— 请求体里一个可译片段都不剩，模型只能照抄原文，V5 空转（实测
    131 条 100% 失败）。调用方据此把骨架挖成占位符、各段内层文本留在明处逐段译。

    返回 `None` 的四种情形（**不猜**，调用方退回整串下发）：
    * 不是组件字面量 / 解析不出 `dict|list` / 一个 `text` 都没有；
    * 结构里含 `translate`，或某个 `text` 不是字符串（判据在 `_collect_component_text()`）；
    * 源码里 `text` 键的出现次数与解析出的值个数不等（对不上就配不出一一对应）；
    * 任一处值不是双引号串，或 `scanstring` 解出来的值与解析结果不一致。
    """
    stripped = str(text or "").strip()
    if not stripped or stripped[0] not in "[{":
        return None
    loaded = _load_json_or_snbt(stripped)
    if not isinstance(loaded, (dict, list)):
        return None
    values, ok = _collect_component_text(loaded)
    if not ok or not values:
        return None
    matches = list(_COMPONENT_TEXT_KEY.finditer(text))
    if len(matches) != len(values):
        return None
    spans: List[Tuple[str, Tuple[int, int]]] = []
    for match, inner in zip(matches, values):
        start = match.end()
        if start >= len(text) or text[start] != '"':
            return None
        try:
            # `scanstring` 的第二个参数是**开引号之后**的下标（解码器内部约定），
            # 返回 `(解出的字符串, 闭引号之后的下标)`。
            value, end = json.decoder.scanstring(text, start + 1)
        except ValueError:
            return None
        if value != inner:
            return None
        spans.append((inner, (start, end)))
    return spans


def component_text_span(text: str) -> Optional[Tuple[str, Tuple[int, int]]]:
    """整条组件字面量里**唯一**那个 `text` 节点的 `(内层文本, 引号串的字符区间)`。

    （实测 10 条 `["",{"text":"Fishing Net","italic":false}]` 原样返回被 V4/V5 拒收）：
    这种条目整条都是组件，模型看到的是 JSON 源码，很难「只改 text 值」而不重排结构。
    请求侧只下发内层文本、回包侧按**原字节位置**回填（不重新序列化），骨架因此逐字节
    不变 —— 兄弟字段（`italic` / `color` / `click_event`）不可能被模型改坏。

    只有**恰好一个**非空 `text` 时才返回；多个 / 空 / 含 `translate` 一律 `None`
    （定位判据本体在 `component_text_spans()`，这里只加「唯一且非空」这一层）。

    区间**含引号**（`"Fishing Net"` 整段），回填时整段替换成新的引号串。
    """
    spans = component_text_spans(text)
    if not spans or len(spans) != 1 or not spans[0][0].strip():
        return None
    return spans[0]


def component_inner_text(text: str) -> Optional[str]:
    """整条组件字面量的可见文本（不可定位 ⇒ `None`）。

    宽度/行数判据用它：量 JSON 源码只会得到假溢出（`name` / `title` 档同理）。

    定位不到**唯一** `text` 时不直接认输：`{"extra":[{"text":"Best Block"}],"text":""}`
    这类「外层空 `text` + 内层有字」是原版就有的写法，按源码量会把引号 / 键名 / `false`
    全算成像素（实测 14 条物品名 352px 假超宽）。此时退回「所有非空 `text` 拼接」——
    只服务度量，**不**用于写回（回填仍只走 `component_text_span()`，定位不到就放弃）。
    """
    span = component_text_span(text)
    if span is not None:
        return span[0]
    stripped = str(text or "").strip()
    if not stripped or stripped[0] not in "[{":
        return None
    loaded = _load_json_or_snbt(stripped)
    if not isinstance(loaded, (dict, list)):
        return None
    values, _ok = _collect_component_text(loaded)
    parts = [value for value in values if value.strip()]
    return "".join(parts) if parts else None


def is_translate_only_component(text: str) -> bool:
    """这段文本是不是**纯 `translate` 组件**（有 `translate` 键、没有任何 `text`）。

    例：`{"italic":false,"translate":"tool.example.ruler"}`。可见文本由语言文件决定，
    改这个组件毫无意义 —— 送翻只会被模型原样抄回、再判 V5 空转（实测 96 条）。

    与 `component_text_span()` 的关系：那边要求「恰好一个 `text`」才可定位下发；本函数
    是它的反面档 —— **有 `translate` 且一个 `text` 都没有**。两者都 `False` 的
    （`translate` + `with:[{"text":…}]` 混写）交回常规流程，不在此拦：那种条目的
    `with` 参数里确实有需要翻的字符串。

    判据落在这里而不是 `classify`：组件解析只有这一份实现。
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
    """末句：五族的组件位**必须 JSON 或 SNBT 任一种可解析**。

    两种都不过才报；同一行只报第一处（避免长行刷屏）。

    **问题串只写判据身份，不写位置与片段**：`apply._rebuild_lines()` 用
    `fresh = set(cmd_issue(rebuilt)) - set(cmd_issue(raw))` 判「译文有没有引入新问题」，
    字符串就是差分键。一旦把源片段或字符下标嵌进去，同一处缺陷在原文与重建行里
    必然是两串（片段跟着译文变、下标跟着长度变）⇒ 原文本来就坏的行（如作者写了
    尾逗号的 `tellraw`）每一版译文都被算成「新引入」，永远翻不了。
    要定位哪一处，用 `rejects.json` 的 `source_file` / `field_path` / `original`，或走
    `check_line()` 的逐槽体检。
    """
    for start, end in _top_level_spans(text, spans):
        if start < region:
            continue
        chunk = text[start:end]
        if _json_parsable(chunk) or _snbt_parsable(chunk):
            continue
        return ["JSON: 组件无法解析"]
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
    """行级体检：返回问题串列表，空列表 = 通过（只查「结构上必然执行不了」）。

    五项 + 组件 JSON 可解析性：

    * **Q** 引号未闭合 —— 由 `_scan_literals` 的 `closed` 标记给出（与
      `scan_line` / `rebuild_line` **同一套字面量识别**，不另写扫描器）；
    * **C** 引号外出现中文 —— 引号单元压成掩码后查 CJK，串内的中文是译文本身、不算问题；
    * **B** / **K** 大括号 / 方括号不配对 —— 掩码后按类分别求净深度，**跳过串内**；
    * **M** 缺逗号 —— `}` / `]` 后紧跟值，或两个字面量之间没有分隔符；
    * **组件可解析性**（JSON **或** SNBT 任一种可解析即通过）—— 只对显示载体五族
      （`tellraw` / `title` / `scoreboard` / `bossbar` / `team`）的组件位判。
       `cmd_issue()` 的判据是「结构上**必然执行不了**才报」：`{text:'…'}`、`{text:"hi"}`
      这类裸键 / 单引号是游戏里跑得通的 SNBT，报它就是误报。
      `give` / `setblock` 的位置参数根本不在判定范围内（它们本身就是 SNBT），
      `message` 族是裸文本、未识别族无从判断，一律**不判**。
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
    view = _unit_view(text, value_spans, normalized_keys)

    # C 的「引号内」还要算上两类**不带引号**的正文位：`message` 族前缀之后的整段裸文本、
    # 四族的位置参数（`team add red 红队`）。它们的中文是译文本身，不是语法错误。
    c_spans: List[tuple] = list(spans)
    if family == "message":
        c_spans.append((region, len(text)))
    bare = _positional_span(text, family, mode, region)
    if bare is not None and bare[2] is None:
        # 引号写法不必补：引号内的中文已被 value_spans 掩掉（补了会重复）
        c_spans.append((bare[0], bare[1]))
    if _CJK.search(_masked_equal(text, c_spans)):
        # 同类问题只报一次（避免长行刷屏）；不带片段与位置：理由见 `_component_json_issue`
        issues.append("C: 引号外出现中文")

    net = _pairing(view, "{", "}")
    if net != 0:
        detail = f"多 {net} 个 '{{'" if net > 0 else f"多 {-net} 个 '}}'"
        issues.append(f"B: 大括号 {{}} 不配对（{detail}）")

    net = _pairing(view, "[", "]")
    if net != 0:
        detail = f"多 {net} 个 '['" if net > 0 else f"多 {-net} 个 ']'"
        issues.append(f"K: 方括号 [] 不配对（{detail}）")

    issues.extend(_missing_comma(view))

    if family in _JSON_FAMILIES:
        issues.extend(_component_json_issue(text, spans, region))
    return issues
