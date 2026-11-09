"""显示宽度预算与整面断行（规格 A.5，证据等级 `STANDARD`）。

* `LIMITS` 逐行落地 A.5 的七行数值，**数值一个不改**（D.5 #2）。
* `width()` 默认可见 ASCII 6 px，`_NARROW` 例外表逐项照 A.5，全角字符
  （汉字 / 全角标点 / 假名）9 px。
* `check()` 只做单串判定，宽度必须在**占位符还原后**的字符串上计算；
  本函数只接收最终字符串，不做还原（6.4 V3 口径）。
* `fit()` **仅**供 `face` 组整面排版调用（4.3 / A.5）：把整面译文按 `limit`
  切成 `<= slots` 行，`§` 颜色码与 `__MC_KEEP_n__` 占位符不得被切断。
  工具不对单条 `Entry` 的译文自动折行（V3 不变）。

自测：`python scripts/layout.py`，全过打印 `PASS layout` 并以 0 退出。
"""

from __future__ import annotations

import re
import sys
import unicodedata
from typing import Dict, List, Tuple

#: A.5 七行，`(limit_px, lines, enforce)`；数值不得改动。
LIMITS: Dict[str, Tuple[int, int, str]] = {
    "sign": (88, 4, "hard"),
    "hanging": (88, 4, "hard"),
    "sign_line": (88, 1, "hard"),
    "book": (112, 14, "hard"),
    "name": (120, 1, "soft"),
    "title": (160, 1, "soft"),
    "subtitle": (320, 1, "soft"),
    # P1-C：`text_display` 的**默认档**。行宽 200 来自 26.3 字节码
    # `net/minecraft/world/entity/Display$TextDisplay.class` 的两个 `sipush 200`
    # （`defineSynchedData` 与 `readAdditionalSaveData` 的默认 `line_width`），
    # 常量池里除 200 外没有别的行宽常量（plan 原写的 112 是书档，不是这个）。
    #
    # 实际预算按**实例**的 `line_width` 覆盖（`detect` 把实例值作为 `hints.width`
    # 的覆盖档发出，见 `TEXT_DISPLAY_WIDTH_PREFIX`）；读不到字段才回落到本档。
    #
    # `lines = 0` 表示**不设行数上限**：26.3 的 `CachedInfo` 只有 `List<CachedLine>`，
    # 客户端按 `line_width` 自动折行、行数不设限，所以行数预算取 0（= 不限）。
    # `enforce = "soft"`：展示实体的文本没有硬性箱体，超宽只是被客户端折行，不截断。
    "text_display": (200, 0, "soft"),
}

#: A.5 的窄字符例外表（其余 ASCII 按 6 px）。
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

#: A.5 断行禁则（D4–D6）。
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
    """字符串的渲染像素宽度（`§` 记 0，全角记 9，其余按 A.5）。"""
    total = 0
    for ch in text:
        total += _char_width(ch)
    return total


def limit_of(kind: str, override: int | None = None) -> Tuple[int, int, str]:
    """取 `(limit_px, lines, enforce)`；`override` 为实例值（P1-C）。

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
    必须为 1，A.5）。`lines == 0` 表示**不设行数上限**（`text_display`，P1-C）。
    `enforce` 只描述超限后果，由调用方（V3）决定拒收或告警。
    """
    limit, lines, enforce = limit_of(kind, limit_override)
    if lines <= 0:
        # `lines == 0` ⇒ 行数不限（`text_display`，P1-C）：客户端按 `line_width` 自动折行，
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
    """该档位是否做「单行像素宽度」检查（D35，I8 单一来源）。

    `book` 只判页数 ≤ `lines`、不按单行像素宽度拒收（与 `validate._v3()` 的 `book`
    分支同口径）；`none` 与表外档位无宽度约束 ⇒ 均返回 `False`；其余 A.5 档位
    （`sign` / `hanging` / `sign_line` / `name` / `title` / `subtitle`）返回 `True`。

    `translate._width_issue()` 据此决定是否做宽度自检：返回 `False` ⇒ 不检查、不进
    `_reemit`。判据只此一份，`translate` 不再自写 `if`（D35 / I8）。
    """
    return kind in LIMITS and kind != "book"


def checks_wrapped_lines(kind: str) -> bool:
    """该档位是否做「按折行宽度模拟行数」检查（D35 第二步，I8 单一来源）。

    目前仅 `book` 返回 `True`：26.3 客户端 `Font.split(页, 112)` 折行后每页最多渲染
    `min(14, 行数)` 行、第 15 行起静默不画，故须按折行后的行数判定（`LIMITS[kind].lines`
    是每页行数上限，不是显式换行数）。其余档位仍走单行像素路径，不发折行判据。
    """
    return kind == "book"


def _count_wrapped_segment(segment: str, limit: int) -> int:
    """单个软段落（不含 `\\n`）按 `limit` 折行后的行数。

    与 26.3 `StringSplitter$LineBreakFinder.accept` 同口径：贪心累加宽度，超宽时
    **优先断在空格**（更靠前 ⇒ 行数更多，不能省）；行内无空格才按字符硬断。
    逐字符宽度复用 `_char_width()`（`§` 仍 0 px，I8）。空段落按 1 行计（客户端空行也占位）。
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
    不改成 114）。空段按 1 行计。用于 `book` 的「每页折行 ≤ lines」判定（D35）。
    """
    if kind not in LIMITS:
        raise LayoutError(f"未知宽度档: {kind!r}，合法档位为 {sorted(LIMITS)}")
    limit = LIMITS[kind][0]
    total = 0
    for segment in text.split("\n"):
        total += _count_wrapped_segment(segment, limit)
    return total


def split_pages(text: str, kind: str = "book", lines: int | None = None) -> List[str]:
    """把一段译文切成若干**整页**文本，每页渲染行数 `<= lines`（`book` 专用，D40）。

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
    """末行只剩 1 个字符且并回上一行不超宽时并回（A.5）。"""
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


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------

_CASES: List = []


def _case(fn):
    _CASES.append(fn)
    return fn


@_case
def case_limits_match_appendix_a5() -> None:
    """A.5 的七行数值一个不改；P1-C 追加的 `text_display` 档单独校验。

    追加档不属 A.5（A.5 没有展示实体这一行），所以拆成两个断言：七行必须与 A.5
    逐项相等，`text_display` 必须存在且等于字节码实测值。
    """
    expected = {
        "sign": (88, 4, "hard"),
        "hanging": (88, 4, "hard"),
        "sign_line": (88, 1, "hard"),
        "book": (112, 14, "hard"),
        "name": (120, 1, "soft"),
        "title": (160, 1, "soft"),
        "subtitle": (320, 1, "soft"),
    }
    actual_a5 = {name: LIMITS[name] for name in expected}
    assert actual_a5 == expected, f"LIMITS 与 A.5 不一致: {actual_a5}"
    assert LIMITS["sign_line"][1] == 1, "sign_line 的 lines 必须为 1"
    # P1-C：`Display$TextDisplay` 的 `sipush 200`（defineSynchedData / readAdditionalSaveData）
    assert LIMITS["text_display"] == (200, 0, "soft"), (
        f"text_display 预算应为 (200, 0, soft)，实际 {LIMITS.get('text_display')}"
    )
    assert LIMITS["text_display"][1] == 0, "text_display 的行数预算必须为 0（不限）"


@_case
def case_width_table() -> None:
    assert width("") == 0, "空串宽度应为 0"
    assert width("W") == 6, "默认 ASCII 应为 6 px"
    assert width(" ") == 4, "空格的例外值应为 4"
    assert width("l") == 3, "l 的例外值应为 3"
    assert width("i") == 2, "i 的例外值应为 2"
    assert width("|") == 3, "| 的例外值应为 3"
    assert width("\u00a7") == 0, "颜色码前缀宽度应为 0"
    assert width("Hello") == 24, f"Hello 应为 24 px，实际 {width('Hello')}"
    assert width("Welcome to") == 53, f"Welcome to 应为 53 px，实际 {width('Welcome to')}"
    assert width("你好") == 18, "汉字按 9 px"
    assert width("，") == 9, "全角标点按 9 px"
    assert width("ア") == 9, "假名按 9 px"


@_case
def case_check_returns_limit_and_enforce() -> None:
    ok, measured, limit, lines, enforce = check("Hello", "sign")
    assert (ok, measured, limit, lines, enforce) == (True, 24, 88, 4, "hard"), "sign 判定错误"
    ok, measured, limit, lines, enforce = check("x" * 20, "sign_line")
    assert ok is False and measured == 120 and limit == 88 and lines == 1, "超宽必须判不通过"
    assert enforce == "hard", "sign_line 的 enforce 必须是 hard"
    ok, _measured, limit, lines, enforce = check("A" * 21, "name")
    assert ok is False and limit == 120 and lines == 1 and enforce == "soft", "name 只告警不拒收"
    ok, _m, _l, _n, _e = check("第一行\n第二行", "sign_line")
    assert ok is False, "sign_line 只允许 1 行"
    try:
        check("x", "nope")
    except LayoutError:
        pass
    else:
        raise AssertionError("未知宽度档必须抛 LayoutError")


@_case
def case_checks_single_line_matches_d35() -> None:
    """D35：`book` 不做单行像素宽度检查；`none` / 表外档位同样不查；其余档位要查。"""
    for kind in ("sign", "hanging", "sign_line", "name", "title", "subtitle"):
        assert checks_single_line(kind) is True, f"{kind} 必须做单行宽度检查"
    assert checks_single_line("book") is False, "book 只判页数、不判单行像素宽度"
    assert checks_single_line("none") is False, "none 无宽度约束"
    assert checks_single_line("nope") is False, "表外档位不臆判"


def _char_hard_break_lines(text: str, limit: int) -> int:
    """仅供用例对比：**纯字符硬断**（不做空格优先）的行数下界。"""
    total = 0
    for segment in text.split("\n"):
        if segment == "":
            total += 1
            continue
        used = 0
        count = 1
        for ch in segment:
            step = _char_width(ch)
            if used + step > limit:
                count += 1
                used = step
            else:
                used += step
        total += count
    return total


@_case
def case_wrap_lines_counts_explicit_newlines() -> None:
    """① 显式 `\\n` 是硬断；空段也各计 1 行；空串按 1 行。"""
    assert wrap_lines("a\nb\nc", "book") == 3, "3 段显式换行应计 3 行"
    assert wrap_lines("a\n\nb", "book") == 3, "中间空段也占 1 行"
    assert wrap_lines("", "book") == 1, "空串按 1 行计"


@_case
def case_wrap_lines_prefers_space_break_not_underestimate() -> None:
    """② 超宽时优先断在空格（行数更多），不得按字符硬断低估。"""
    text = "WWWWWWWWWW WWWWWWWWWW WWWWWWWWWW"  # 每词 60px，空格 4px，正文 188px
    limit = LIMITS["book"][0]
    wrapped = wrap_lines(text, "book")
    hard = _char_hard_break_lines(text, limit)
    assert wrapped == 3, f"空格优先应断成 3 行，实际 {wrapped} 行"
    assert hard == 2, f"纯字符硬断只会有 2 行（故不能省空格优先），实际 {hard}"
    assert wrapped > hard, "空格优先的行数必须严格多于字符硬断（否则漏报）"


@_case
def case_wrap_lines_hard_break_no_char_loss() -> None:
    """③ 超长无空格串按字符硬断、不丢字符：行数恰为 `ceil(总宽 / limit)`。"""
    text = "a" * 250  # 每字 6px ⇒ 1500px
    limit = LIMITS["book"][0]
    expected = -(-width(text) // limit)  # 向上取整 = 14
    assert wrap_lines(text, "book") == expected, "无空格串行数必须等于 ceil(总宽/limit)"
    assert expected == 14, f"1500px / 112px 向上取整应为 14，实际 {expected}"
    assert (expected - 1) * limit < width(text), "少一行装不下 ⇒ 未丢字符"


@_case
def case_wrap_lines_uses_112_not_114() -> None:
    """④ 折行宽度用 `LIMITS["book"][0] == 112`（不是官方 114）：113/114px 都要断成 2 行。"""
    assert LIMITS["book"][0] == 112, "book 折行宽度必须是 112"
    edge113 = "W" * 18 + "f"  # 18*6 + 5 = 113px，跨 112/114 之间
    assert width(edge113) == 113, f"夹具宽度应为 113px，实际 {width(edge113)}"
    assert wrap_lines(edge113, "book") == 2, "113px > 112px ⇒ 必须断成 2 行（若用 114 会误判 1 行）"
    assert width("W" * 19) == 114, "19 个 W 应为 114px"
    assert wrap_lines("W" * 19, "book") == 2, "114px > 112px ⇒ 2 行（用 114 会把 114px 当 1 行）"


@_case
def case_fit_prefers_break_after_punctuation() -> None:
    text = "一二三四五。六七八九十。"
    lines = fit(text, "sign", 4)
    assert lines[0] == "一二三四五。", f"应优先断在标点后，实际 {lines!r}"
    assert "".join(lines) == text, "fit 不得增删字符"
    for line in lines:
        assert width(line) <= 88, f"行宽超限: {line!r}"
    assert len(lines) <= 4, "不得超过槽位数"


@_case
def case_fit_keeps_color_codes_and_placeholders() -> None:
    text = "\u00a7a" + "一" * 6 + "__MC_KEEP_0__" + "二" * 6
    lines = fit(text, "sign", 4)
    assert "".join(lines) == text, "fit 不得增删字符（含颜色码与占位符）"
    for line in lines:
        assert not line.endswith("\u00a7"), f"颜色码被切断: {line!r}"
    assert any("__MC_KEEP_0__" in line for line in lines), "占位符被切断"
    assert not any(line.startswith("__MC_KEEP") and line.count("__MC_KEEP_0__") == 0 for line in lines)


@_case
def case_fit_respects_slots_and_overflow() -> None:
    text = "一" * 40
    lines = fit(text, "sign", 2)
    assert len(lines) == 2, f"不得超过 slots，实际 {len(lines)} 行"
    assert "".join(lines) == text, "溢出内容必须并入最后一槽，不得截断"
    assert fit(text, "sign", 0) == [], "slots 为 0 时返回空列表"


@_case
def case_fit_handles_newline_as_hard_break() -> None:
    lines = fit("甲\n乙", "sign", 4)
    assert lines == ["甲", "乙"], f"换行必须是硬断行，实际 {lines!r}"


@_case
def case_merge_widow_rule() -> None:
    assert _merge_widow(["i" * 40, "x"], 88) == ["i" * 40 + "x"], "可并回时必须并回"
    assert _merge_widow(["a" * 14, "b"], 88) == ["a" * 14, "b"], "并回会超宽时不得并回"
    assert _merge_widow(["ab", "cd"], 88) == ["ab", "cd"], "末行多于 1 字不得并回"
    assert _merge_widow(["单行"], 88) == ["单行"], "单行不得改动"


def _strip_ws(text: str) -> str:
    """去掉全部空白字符（`split_pages()` 不变量①的比对口径：只比非空白字符）。"""
    return "".join(ch for ch in text if not ch.isspace())


@_case
def case_split_pages_keeps_every_char() -> None:
    """D40 不变量①：折页后**非空白字符逐字保留**，显式 `\\n` 仍然是硬换行。"""
    text = (
        "第一行有内容\n"
        + "长" * 200
        + "\n"
        + "Word " * 40
        + "末尾。"
    )
    pages = split_pages(text, "book")
    assert len(pages) >= 2, f"超长文本必须拆成多页，实际 {len(pages)} 页"
    flatten = "\n".join(pages)
    assert _strip_ws(flatten) == _strip_ws(text), "拆页不得丢字 / 加字（非空白字符必须逐字一致）"
    assert flatten.count("\n") >= text.count("\n"), "显式换行必须保留"
    assert "末尾。" in pages[-1], f"最后一段必须落在末页: {pages[-1][-20:]!r}"
    # 空文本 ⇒ 1 个空页（与 `wrap_lines("") == 1` 同口径）
    assert split_pages("", "book") == [""], "空文本应给 1 个空页"


@_case
def case_split_pages_respects_line_budget() -> None:
    """D40 不变量②：每页 `wrap_lines(page) <= lines`（客户端第 15 行起不画）。"""
    budget = LIMITS["book"][1]
    text = "a" * 350  # 6px/字 ⇒ 每行 18 字，共 20 行
    pages = split_pages(text, "book")
    assert len(pages) == 2, f"20 行应按每页 {budget} 行拆成 2 页，实际 {len(pages)} 页"
    for index, page in enumerate(pages):
        wrapped = wrap_lines(page, "book")
        assert wrapped <= budget, f"第 {index} 页折行 {wrapped} 行，超过 {budget} 行预算"
        assert max_line_width(page) <= 112, f"第 {index} 页有行超过 112px 折行宽度"
    assert wrap_lines(pages[0], "book") == budget, "首页必须用满预算（否则会多出空页）"
    assert _strip_ws("".join(pages)) == text, "无空白文本拆页后必须逐字拼回原串"
    # 显式 `lines` 覆盖
    for page in split_pages(text, "book", 3):
        assert wrap_lines(page, "book") <= 3, "显式 lines 必须生效"
    assert len(split_pages(text, "book", 3)) == 7, "20 行按 3 行/页应为 7 页"
    try:
        split_pages("x", "book", 0)
    except LayoutError:
        pass
    else:
        raise AssertionError("lines=0 必须报 LayoutError")
    try:
        split_pages("x", "nope")
    except LayoutError:
        pass
    else:
        raise AssertionError("未知宽度档必须报 LayoutError")


@_case
def case_split_pages_keeps_color_codes_whole() -> None:
    """D40 不变量③：`§x` 颜色码与 `__MC_KEEP_n__` 占位符不跨页被切开。"""
    text = "\u00a7c" + "红" * 180  # 12 字/行 ⇒ 15 行 ⇒ 2 页
    pages = split_pages(text, "book")
    assert len(pages) == 2, f"15 行应拆成 2 页，实际 {len(pages)} 页"
    assert sum(page.count("\u00a7") for page in pages) == text.count("\u00a7"), "颜色码前缀被丢"
    for page in pages:
        assert not page.endswith("\u00a7"), f"颜色码被切在页尾: {page[-4:]!r}"
        assert not page.startswith("c"), "颜色码被切在页首（第二字符单独成页）"
    kept = "__MC_KEEP_0__" + "尾" * 180
    holder = [page for page in split_pages(kept, "book") if "__MC_KEEP_0__" in page]
    assert len(holder) == 1, f"占位符必须完整落在某一页内，实际 {len(holder)} 页含它"
    assert not any("__MC_KEEP" in page and "__MC_KEEP_0__" not in page for page in split_pages(kept, "book")), (
        "占位符被截断"
    )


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
    print("PASS layout")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
