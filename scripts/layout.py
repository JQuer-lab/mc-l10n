"""显示宽度预算与整面断行（证据等级 `STANDARD`）。

* `LIMITS` 逐档落地宽度预算表，**数值一个不改**。
* `width()` 默认可见 ASCII 6 px，`_NARROW` 例外表逐项照，全角字符
  （汉字 / 全角标点 / 假名）9 px；`§` 与其后的格式码是**一个零宽序列**，整段记 0。
* `check()` 只做单串判定，宽度必须在**占位符还原后**的字符串上计算；
  本函数只接收最终字符串，不做还原（口径）。
* `fit()` **仅**供 `face` 组整面排版调用：把整面译文按 `limit`
  切成 `<= slots` 行，`§` 颜色码与 `__MC_KEEP_n__` 占位符不得被切断。
  工具不对单条 `Entry` 的译文自动折行（不变）。
"""

from __future__ import annotations

import re
import unicodedata
from typing import Dict, List, Tuple

#: 每档一行，`(limit_px, lines, enforce)`；数值不得改动。
LIMITS: Dict[str, Tuple[int, int, str]] = {
    "sign": (88, 4, "hard"),
    "hanging": (88, 4, "hard"),
    "sign_line": (88, 1, "hard"),
    "book": (112, 14, "hard"),
    "name": (120, 1, "soft"),
    "title": (160, 1, "soft"),
    "subtitle": (320, 1, "soft"),
    # `text_display` 的**默认档**。行宽 200 来自 26.3 字节码
    # `net/minecraft/world/entity/Display$TextDisplay.class` 的两个 `sipush 200`
    # （`defineSynchedData` 与 `readAdditionalSaveData` 的默认 `line_width`），
    # 常量池里除 200 外没有别的行宽常量。
    #
    # 实际预算按**实例**的 `line_width` 覆盖（`detect` 把实例值作为 `hints.width`
    # 的覆盖档发出，见 `TEXT_DISPLAY_WIDTH_PREFIX`）；读不到字段才回落到本档。
    #
    # `lines = 0` 表示**不设行数上限**：26.3 的 `CachedInfo` 只有 `List<CachedLine>`，
    # 客户端按 `line_width` 自动折行、行数不设限，所以行数预算取 0（= 不限）。
    # `enforce = "soft"`：展示实体的文本没有硬性箱体，超宽只是被客户端折行，不截断。
    "text_display": (200, 0, "soft"),
}

#: `_NARROW` 窄字符例外表（其余 ASCII 按 6 px）。
_NARROW: Dict[str, int] = {
    " ": 4,
    "!": 2,
    '"': 4,
    "'": 3,
    "(": 4,
    ")": 4,
    "*": 4,
    ",": 2,
    ".": 2,
    ":": 2,
    ";": 2,
    "<": 5,
    ">": 5,
    "[": 4,
    "\\": 6,
    "]": 4,
    "`": 3,
    "i": 2,
    "l": 3,
    "I": 4,
    "t": 4,
    "f": 5,
    "k": 5,
    "r": 6,
    "{": 5,
    "|": 3,
    "}": 5,
    "\u00a7": 0,
}

DEFAULT_WIDTH = 6
FULLWIDTH_WIDTH = 9

#: 断行禁则：这些标点不得落在行首或行尾。
_PUNCT_CUT = "，。、；：？！…—,.;:?!）)》」』"
_NO_HEAD = "，。、；：？！）》」』】…—·,.;:?!)]}%"
_NO_TAIL = "（《「『【([{“‘"

_PLACEHOLDER = re.compile(r"__MC_KEEP_\d+__")


class LayoutError(Exception):
    """未知宽度档或非法参数。"""


def _char_width(ch: str) -> int:
    narrow = _NARROW.get(ch)
    if narrow is not None:
        return narrow
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return FULLWIDTH_WIDTH
    return DEFAULT_WIDTH


def width(text: str) -> int:
    """字符串的渲染像素宽度（`§` 与其后的格式码都记 0，全角记 9，其余按 6）。

    `§` 是**两字符**的零宽序列（`§a` / `§x§R§R…`），不是「一个零宽字符」—— 逐字符
    累加会把格式码按 6 px 算进去（`§a` + 14 个 `a` 实测 90 px，比真实宽多 6）。
    逐对跳过还能自然覆盖 `§x` 后面那 6 个 `§r§r…` 写法。
    """
    total = 0
    index = 0
    size = len(text)
    while index < size:
        if text[index] == "\u00a7" and index + 1 < size:
            index += 2
            continue
        total += _char_width(text[index])
        index += 1
    return total


def limit_of(kind: str, override: int | None = None) -> Tuple[int, int, str]:
    """取 `(limit_px, lines, enforce)`；`override` 为实例值。

    `override` 只覆盖**像素行宽**，`lines` / `enforce` 仍取档位定义 —— 展示实体的
    `line_width` 是逐实例配置的，而「行数不设限」是客户端行为，两者不该混。
    `override` 必须为正整数，否则忽略（防止 0 / 负数把判据变成「永远超限」）。
    """
    if kind not in LIMITS:
        raise LayoutError(f"未知宽度档: {kind!r}，合法档位为 {sorted(LIMITS)}")
    limit, lines, enforce = LIMITS[kind]
    if isinstance(override, int) and not isinstance(override, bool) and override > 0:
        limit = int(override)
    return limit, lines, enforce


def max_line_width(text: str) -> int:
    """多行文本里**最宽那一行**的像素宽度（按 `\\n` 切；空串记 0）。"""
    return max((width(segment) for segment in (text or "").split("\n")), default=0)


def check(
    text: str, kind: str, limit_override: int | None = None
) -> Tuple[bool, int, int, int, str]:
    """单串宽度判定，返回 `(ok, width, limit, lines, enforce)`。

    `ok` 同时要求宽度不超限、渲染行数不超 `lines` 预算（`sign_line` 的 `lines`
    必须为 1）。`lines == 0` 表示**不设行数上限**（`text_display`）。
    `enforce` 只描述超限后果，由调用方决定拒收或告警。
    """
    limit, lines, enforce = limit_of(kind, limit_override)
    if lines <= 0:
        # `lines == 0` ⇒ 行数不限（`text_display`）：客户端按 `line_width` 自动折行，
        # 所以预算作用于**单行** —— 量最长那一行的像素宽，而不是把多行宽度求和
        #（求和会让「10 行各 20px 的合法文本」被判成超限，纯属假阳性）。
        measured = max_line_width(text)
        ok = measured <= limit
    else:
        measured = width(text)
        rendered_lines = text.count("\n") + 1
        ok = measured <= limit and rendered_lines <= lines
    return ok, measured, limit, lines, enforce


def checks_single_line(kind: str) -> bool:
    """该档位是否做「单行像素宽度」检查（单一来源）。

    `book` 只判页数 ≤ `lines`、不按单行像素宽度拒收（与 `validate._v3()` 的 `book`
    分支同口径）；`none` 与表外档位无宽度约束 ⇒ 均返回 `False`；其余宽度档位
    （`sign` / `hanging` / `sign_line` / `name` / `title` / `subtitle`）返回 `True`。

    `translate._width_issue()` 据此决定是否做宽度自检：返回 `False` ⇒ 不检查、不进
    `_reemit`。判据只此一份，`translate` 不再自写 `if`。
    """
    return kind in LIMITS and kind != "book"


def checks_wrapped_lines(kind: str) -> bool:
    """该档位是否做「按折行宽度模拟行数」检查（`validate` 折行判据的唯一来源）。

    目前仅 `book` 返回 `True`：26.3 客户端 `Font.split(页, 112)` 折行后每页最多渲染
    `min(14, 行数)` 行、第 15 行起静默不画，故须按折行后的行数判定（`LIMITS[kind].lines`
    是每页行数上限，不是显式换行数）。其余档位仍走单行像素路径，不发折行判据。
    """
    return kind == "book"


def _count_wrapped_segment(segment: str, limit: int) -> int:
    """单个软段落（不含 `\\n`）按 `limit` 折行后的行数。

    与 26.3 `StringSplitter$LineBreakFinder.accept` 同口径：贪心累加宽度，超宽时
    **优先断在空格**（更靠前 ⇒ 行数更多，不能省）；行内无空格才按字符硬断。
    逐字符宽度复用 `_char_width()`（`§` 仍 0 px）。**格式码的字母按 6 px 计**是有意的：
    折行只用于「会不会排不下」，多算宽度只会更早换行（保守），不会让实际溢出；
    像素判据在 `width()`，那里必须按 `§` 序列跳过。空段落按 1 行计（客户端空行也占位）。
    """
    if segment == "":
        return 1
    lines = 0
    index = 0
    length = len(segment)
    while index < length:
        used = 0
        last_space = -1
        cursor = index
        while cursor < length:
            step = _char_width(segment[cursor])
            if used + step > limit:
                break
            used += step
            if segment[cursor] == " ":
                last_space = cursor
            cursor += 1
        if cursor >= length:
            lines += 1
            index = length
        elif cursor == index:
            # 单字符宽度已超 limit：独占一行，避免死循环、不丢字符
            lines += 1
            index += 1
        elif last_space >= index:
            # 优先断在空格处（空格归前一行，下一行从其后开始）
            lines += 1
            index = last_space + 1
        else:
            # 行内无空格：按字符硬断
            lines += 1
            index = cursor
    return lines


def wrap_lines(text: str, kind: str) -> int:
    """客户端口径的渲染行数：`\\n` 硬断，逐段按 `LIMITS[kind][0]` 折行后累加。

    折行宽度取 `LIMITS[kind][0]`（`book` 即 `112`，比官方 114 紧 2px，属保守方向，
    不改成 114）。空段按 1 行计。用于 `book` 的「每页折行 ≤ lines」判定。
    """
    if kind not in LIMITS:
        raise LayoutError(f"未知宽度档: {kind!r}，合法档位为 {sorted(LIMITS)}")
    limit = LIMITS[kind][0]
    total = 0
    for segment in text.split("\n"):
        total += _count_wrapped_segment(segment, limit)
    return total


def split_pages(text: str, kind: str = "book", lines: int | None = None) -> List[str]:
    """把一段译文切成若干**整页**文本，每页渲染行数 `<= lines`（`book` 专用）。

    这是「超长页拆成原页 + 溢出页」的唯一实现：`apply` 用它决定插入几页，
    `validate` / `translate` 用它数「这段译文要占几页」。**不是**独立的重分页阶段，
    也不改任何既有页 —— 调用方只把第 1 页写回原页、把其余页作为新页插在它后面。

    三条不变量（自测逐条守住）：

    1. **非空白字符逐字保留**：`"".join(result)` 去掉空白后与 `text` 去掉空白后完全相同
       —— 折行只在空白处断，绝不切字符串、绝不丢字；显式 `\\n` 保留成硬换行。
    2. **每页不超行数预算**：`wrap_lines(page, kind) <= lines`。这条守的是客户端行为：
       26.3 的成书对每页折行后只画前 `LIMITS[kind][1]`（14）行，第 15 行起静默不画。
    3. **`§` 颜色码不被拆开**：`§x` 两字符作为一个不可分单元参与折行，不会分在两页。

    `lines` 缺省取 `LIMITS[kind][1]`；显式传入必须是正整数（`0` / 负数会让下面的
    打包步进变成 `range(0, n, 0)` 抛 `ValueError`，故在此显式拒掉）。
    """
    if kind not in LIMITS:
        raise LayoutError(f"未知宽度档: {kind!r}，合法档位为 {sorted(LIMITS)}")
    limit, budget, _enforce = LIMITS[kind]
    page_lines = budget if lines is None else int(lines)
    if page_lines <= 0:
        raise LayoutError(f"split_pages 需要正整数行数上限，收到 {lines!r}")

    # ① 先按硬换行切段，再逐段按渲染宽度折行 —— 与 `wrap_lines()` 的口径一致，
    #    所以「行数」这里的算法和判据那边数出来的是同一个数。
    segments: List[List[object]] = [[]]
    for unit in _units(text):
        if unit is _HARD:
            segments.append([])
        else:
            segments[-1].append(unit)
    rendered: List[str] = []
    for segment in segments:
        rendered.extend(_merge_widow(_break_segment(segment, limit), limit))

    # ② 按页容量打包。空文本 ⇒ 1 个空页（与 `wrap_lines("") == 1` 同口径）。
    pages = [
        "\n".join(rendered[start:start + page_lines])
        for start in range(0, len(rendered), page_lines)
    ]
    return pages or [""]


# --------------------------------------------------------------------------
# 整面断行（仅 face 组）
# --------------------------------------------------------------------------

_HARD = object()  # 硬换行哨兵


def _units(text: str) -> List[object]:
    """切成不可再分的排版单元：占位符 / `§x` 颜色码 / 单字符 / 硬换行。"""
    units: List[object] = []
    index = 0
    length = len(text)
    while index < length:
        ch = text[index]
        if ch == "\n":
            units.append(_HARD)
            index += 1
            continue
        matched = _PLACEHOLDER.match(text, index)
        if matched:
            units.append(matched.group(0))
            index = matched.end()
            continue
        if ch == "\u00a7" and index + 1 < length:
            units.append(text[index:index + 2])
            index += 2
            continue
        units.append(ch)
        index += 1
    return units


def _starts_bad(unit: str) -> bool:
    return bool(unit) and unit[0] in _NO_HEAD


def _ends_bad(unit: str) -> bool:
    return bool(unit) and unit[-1] in _NO_TAIL


def _is_punct_end(unit: str) -> bool:
    return bool(unit) and unit[-1] in _PUNCT_CUT


def _retreat(units: List[str], widths: List[int], start: int, end: int) -> int:
    """在 `(start, end]` 内回退断点：优先断在标点后，并避开禁行首 / 禁行尾。"""
    fallback: int | None = None
    for cut in range(end, start, -1):
        if _starts_bad(units[cut]) or _ends_bad(units[cut - 1]):
            continue
        if _is_punct_end(units[cut - 1]):
            return cut
        if fallback is None:
            fallback = cut
    return fallback if fallback is not None else end


def _break_segment(units: List[str], limit: int) -> List[str]:
    """把单个软段落按 `limit` 贪心切行，应用禁则回退。"""
    widths = [width(unit) for unit in units]
    lines: List[str] = []
    start = 0
    total = len(units)
    while start < total:
        used = 0
        end = start
        while end < total and used + widths[end] <= limit:
            used += widths[end]
            end += 1
        if end == start:
            # 单个单元自身超宽：独占一行，工具不切字符串、不截断
            end = start + 1
        elif end < total:
            end = _retreat(units, widths, start, end)
        lines.append("".join(units[start:end]))
        start = end
    if not lines:
        lines.append("")
    return lines


def _merge_widow(lines: List[str], limit: int) -> List[str]:
    """末行只剩 1 个字符且并回上一行不超宽时并回。"""
    if len(lines) < 2:
        return lines
    last = lines[-1]
    if len(last) != 1:
        return lines
    if width(lines[-2] + last) <= limit:
        return lines[:-2] + [lines[-2] + last]
    return lines


def fit(text: str, kind: str, slots: int) -> List[str]:
    """把整面译文排成 `<= slots` 行（仅 `face` 组整面排版调用）。

    `slots` 为扣除边框 / 固定槽后的可写槽数；实际容量取
    `min(slots, LIMITS[kind].lines)`。行数仍超出容量时，多出的内容整体并入
    最后一槽（**不截断、不切字符串**）。工具不修改字符串内容，`§` 颜色码与
    `__MC_KEEP_n__` 占位符不会跨行被切开。
    """
    if kind not in LIMITS:
        raise LayoutError(f"未知宽度档: {kind!r}，合法档位为 {sorted(LIMITS)}")
    limit, budget, _enforce = LIMITS[kind]
    capacity = min(int(slots), budget)
    if capacity <= 0:
        return []

    units = _units(text)
    segments: List[List[str]] = []
    current: List[str] = []
    for unit in units:
        if unit is _HARD:
            segments.append(current)
            current = []
        else:
            current.append(unit)
    segments.append(current)

    lines: List[str] = []
    for segment in segments:
        # 末行单字并回只在软段落内部生效，不得跨越硬换行
        lines.extend(_merge_widow(_break_segment(segment, limit), limit))
    if len(lines) > capacity:
        lines = lines[:capacity - 1] + ["".join(lines[capacity - 1:])]
    return lines
