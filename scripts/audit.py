"""残留可见文本审计。

**独立于 `entries` 的第二条读档路径。** 它不复用 `detect` 的条目流水线、也不看
`cmdkit` 的 `collected` 判据 —— 只看「这段文字在不在文本载体上、形状像不像要翻的
英文」，然后把结论拿回 `entries.json` 核对。这样才兜得住**整段没建条目**（那类
漏扫）与**有条目但始终没写回**（漏写）：直接复用提取层，等于让漏扫点一起漏。

四个桶（顺序即报告顺序）：

* **A 漏扫** —— 源里有可见英文，`entries.json` 里根本没有对应条目（真缺陷）；
* **B 漏写** —— 有译文（`accepted` / `translated`）但源里没写进去；
* **C 白名单** —— `lists/audit_allow.txt` 人工放行（`路径|原文` 每行一条），只列不计；
* **D 已裁决** —— 有条目且 `status ∈ {kept, skipped, version_exempt, unsupported}`：
  规则或人工已判「不该翻」（专名耦合 / 原版闸门 / 无载体），列出来供复核、不计入；
* **E 未写成** —— 已建档但这轮没写成：`todo` / `idle_pending` / `rejected` /
  `capacity_rejected` / `ref_mismatch` / `syntax_bad` / `translate_failed`。
  它们**不计入** `audit_residual`：校验没过是故意的，已由 `rejects_now` 与
  「该翻未翻」各挡一次；B 只留真漏写，否则一条拒收就让 B 恒 > 0、达标判定失效。

`audit_residual = A + B` 单独成一个计数键，**不并进 `should_translate`**：B 里绝大多数
条目本来就已在 `still_english` / `missing` 里统计过，相加会重复计数。要的是
「不得只告警」—— 这一项非 0 直接让全量段不达标，效果相同而数字不虚高。

判据链全部复用既有函数（不另立第二套口径）：

    looks_text → auto_skip → keep_shape → protect → is_decoration → is_fixed_slot
    → classify.visible_english（≥2 个 ASCII 单词且不含 CJK）

最后一条是唯一的**新增**门限，刻意又窄又硬：单个英文词（`Exampleton` / `CXXIV`）
放给人工 —— 那是最难自动裁决的一档，宽判据只会把它淹成噪音。
"""

from __future__ import annotations

import gzip
import json
import pathlib
import re
from typing import Dict, Iterable, Iterator, List, Mapping, Sequence, Tuple

import classify
import cmdkit
import nbt
import packs
import prefilter
import region
import registry
import sources

#: 文本载体的**末段键名**白名单（键名已剥命名空间与数组下标）。
TEXT_KEYS = frozenset(
    {
        "Command",
        "command",
        "messages",
        "text",
        "raw",
        "pages",
        "lore",
        "custom_name",
        "item_name",
        "CustomName",
        "DisplayName",
        # 1.13 之前的告示牌四行（`Text1`–`Text4`）。scan 侧走
        # `detect.LEGACY_SIGN_TEXT_KEYS` 建条目，这里必须同口径认成文本载体 —
        # 否则同一条目在 scan 是 high、在残留审计是「不该翻」，两条链结论相反。
        "Text1",
        "Text2",
        "Text3",
        "Text4",
    }
)

#: `Name` 单用太宽（`Data.Version.Name` 是版本号、`Objectives.*.Name` 是内部标识），
#: 只在「显示名语境」里才算文本载体。
_NAME_HINTS = frozenset(
    {"display", "text_display", "item", "inventory", "Items", "components", "banners"}
)

#: 人工白名单文件名（`<path>|<原文>`，每行一条；`#` 开头为注释）。
ALLOW_NAME = "audit_allow.txt"

#: A / B 两个桶计入 `audit_residual`；`decided` 是已裁决状态（不计入）。
DECIDED_STATUSES = frozenset({"kept", "skipped", "version_exempt", "unsupported"})

#: E 桶：**已建档但本轮没写成**的状态 —— 待办（`todo`）、校验没过（`rejected` 等
#: `report.FIVE_FAILURES`）、待人工裁决（`idle_pending`）。
#:
#: 为什么单列、不计入 `audit_residual`：B 的原意是「**该写却漏写**」（有译文、校验
#: 通过、源里却没有），这类才是提取/写回链的缺陷。而校验没过是**故意的**——它已经
#: 进 `rejects.json`、由 `rejects_now` 与「该翻未翻」两道门各挡一次；再算进残留
#: 就是同一件事记三遍，且会让 `audit_residual == 0` 在存在任何拒收时恒不成立，
#: 达标判定退化成「永远不达标」。实测实证：228 条 B 里 177+ 条是 `rejected` 的
#: 书页（跨条目两种译法），把真漏写全淹了。
UNSETTLED_STATUSES = frozenset(
    {
        "todo",
        "idle_pending",
        "rejected",
        "capacity_rejected",
        "ref_mismatch",
        "syntax_bad",
        "translate_failed",
    }
)

#: 源里已经是译文、`write` 走完但没有字节变更 ⇒ 等价于 `written`，不进任何桶。
#: （另一面：它在 `translate` 的候选集合里**也必须**缺席 —— 那是「每轮自动重翻谁」；
#:  `--only` 点名改译是另一条路，走 `entries.REPLAY_FROM_CORRECTION`，与本判据无关。）
NOOP_STATUS = "written_noop"

#: 名字里带下标的末段（`messages[0]` → `messages`）。
_INDEX_TAIL = re.compile(r"(?:\[\d+\])+$")

#: 选择器 `@e[tag="x y"]` 里的引号串不是玩家可见文本，先整段抹掉再取引号串。
_SELECTOR = re.compile(r"@[A-Za-z_]+\[[^\]]*\]")

#: 机器标识类的键：值必须与命令/实体逐一对应，翻了这个命令就断（实测实证：
#: `summon … {Tags:["Grégoire"]}` 会被当成「漏扫」）。只收**确定不能翻**的几个，
#: 不做「像不像标识符」的猜测 —— 猜错会遮住真漏翻。
TECH_KEYS = frozenset(
    {
        "Tags", "tag", "Team", "team", "id", "uuid", "UUID", "Objective", "criteria", "trigger",
        "color", "font", "insertion", "rotation",
        #: 小写 `objective`（`{"score":{"objective":"playerGameType_result"}}`）与
        # `action`（`run_command` / `show_text` 这类枚举值）同样是机器标识 —— 只有大写
        # `Objective` 在册时，前者的名字会被当成「一个英文单词」计入残留。
        "objective", "action",
    }
)

_JSON_LEAD = ("[", "{")

#: 资源位置形态的**引用**：`#minecraft:is_fire`（物品/方块标签）、`#cb_ok`（计分板
#: 假玩家名）。`#` 前缀在命令语法里就是「这是标识符，不是文本」，玩家永远看不到它。
#: 只认「整串就是标识符」（不含空格），所以 `#1 best seller` 这类真文本不会被顺手放过。
_IDENTIFIER = re.compile(r"#[A-Za-z0-9_.\-]+(?::[A-Za-z0-9_./\-]+)?")

#: 宏占位 `$(name)`。判「整串是不是纯占位」用的是**去掉占位后残渣里还有没有字母**；
#: 只按「含 `$(`」一刀切会把 `"Click $(key) to continue"` 这种真文本一起丢掉。
_MACRO = re.compile(r"\$\([^)]*\)")

#: 宏变量与**资源位置 / 文件路径**模板混排：`minecraft:item/custom/$(model)`、
#: `file/$(name)`。去掉占位后残渣仍是「带 `:` 或 `/` 的标识符」（无空白、无大写句子
#: 结构）—— 变量展开后是资源 ID 的一段，永远不会成为玩家要读的一句话。
#: 与纯占位同一处置（`skip:macro`）；带空格的 `"Hello $(name)"` 不命中，照旧报。
_MACRO_TEMPLATE = re.compile(r"[A-Za-z0-9_.\-]+[:/][A-Za-z0-9_./\-]*")

#: 方括号 UI 标签的整体形状（`[Next]` / `[ Rounds ]` / `[CLICK HERE]`）。这类文本
#: 在 scan 侧本来就会进队列（`dispatchable()` 没有 `visible_english` 那道门），审计侧
#: 却按默认 `min_words=2` 把单个英文词一律放过 ⇒ 同一个串两条链结论相反。只对**这一种
#: 形状**把门槛降到 1 个词，其它文本仍要求 ≥2 个（单英文专名 / 缩写照旧交人工）。
_BRACKET_LABEL = re.compile(r"\[[^\[\]]{1,40}\]")


class AuditError(Exception):
    """审计无法进行（源目录读不出来等）。生产路径不抛，只降级成空结果。"""


# --------------------------------------------------------------------------
# 键名 / 路径
# --------------------------------------------------------------------------


def last_key(path: str) -> str:
    """路径的末段键名：剥数组下标，再剥命名空间（`minecraft:lore` → `lore`）。"""
    last = _INDEX_TAIL.sub("", str(path or "").rsplit(".", 1)[-1])
    if ":" in last:
        last = last.rsplit(":", 1)[-1]
    return last


def is_text_path(path: str) -> bool:
    """这个 NBT / JSON 路径指向的字符串是不是玩家可见文本。"""
    key = last_key(path)
    if key in TEXT_KEYS:
        return True
    if key != "Name":
        return False
    segments = {_INDEX_TAIL.sub("", part) for part in str(path or "").split(".")}
    return bool(segments & _NAME_HINTS)


# --------------------------------------------------------------------------
# 判据（复用既有函数，只加一道词数门限）
# --------------------------------------------------------------------------


def is_display_path(path: str) -> bool:
    """审计侧的「显示位」判据 —— 与 `classify.is_display_slot()` 同口径。

    审计只有路径、没有 `loc.carrier`，故按路径末键判：命中文本键、且不在命令载体里。
    `Command` / `command` 排除是硬要求 —— 命令里 `name=` 与正文混排，放宽 `len<3`
    会把选择器参数与标识符一起放进审计结果。
    """
    return is_text_path(path) and last_key(path) not in ("Command", "command")


#: 未引用的 objective 显示名，`{(field_path, 原文)}`。
#: 这一条**必须**依赖跨文件上下文（`setdisplay` 引用可能写在别的文件里），路径本身
#: 判不出来，所以只能走模块级状态：`audit()` 每次入口按 `manifest.scoreboard` 重设，
#: 自测用 `set_unreferenced_displays()` 直接给。空集 = 没有豁免（默认行为）。
_UNREFERENCED_DISPLAYS: frozenset = frozenset()


def set_unreferenced_displays(rows: Iterable[Mapping[str, object]]) -> None:
    """设置本轮的「未引用 objective 显示名」名单；传空即清空。"""
    global _UNREFERENCED_DISPLAYS
    _UNREFERENCED_DISPLAYS = frozenset(
        (str(row.get("field_path") or ""), str(row.get("text") or ""))
        for row in rows
        if str(row.get("field_path") or "") and str(row.get("text") or "")
    )


def load_unreferenced(out_dir: pathlib.Path | str | None) -> List[Mapping[str, object]]:
    """从 `manifest.json` 的 `scoreboard.unreferenced_displays` 读名单（读不到 ⇒ 空）。"""
    if out_dir is None:
        return []
    try:
        manifest = json.loads(
            (pathlib.Path(out_dir) / "manifest.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return []
    board = manifest.get("scoreboard") if isinstance(manifest, Mapping) else None
    rows = (board or {}).get("unreferenced_displays") if isinstance(board, Mapping) else None
    return [row for row in rows or () if isinstance(row, Mapping)]


def judge(text: str, path: str = "") -> str | None:
    """`None` = 该翻（应进审计结果）；否则返回跳过原因（`skip:*`，与 `classify` 同码）。

    `display` 由路径自己判（`is_display_path`），不设形参 —— 判据只取决于路径，
    多一个参数就多一处传错 / 忘传，而 `classify.dispatchable()` 走的是 `is_display_slot()`。
    两条链必须同结论，否则同一条在 scan 与审计侧会得出相反答案。
    """
    s = str(text or "").strip()
    if not s:
        return "skip:empty"
    if _IDENTIFIER.fullmatch(s):
        # `{"score":{"name":"#cb_ok"}}` / `#minecraft:is_fire`：标识符引用，不是可见文本。
        # 实测本图 1055 处 A 桶（占 32%）全是这一种 —— 提取侧从来不收（`name` 不在
        # 可收键集合、`#` 值也不在文本键上），审计侧却当英文残留报。
        return "skip:identifier"
    if _MACRO.search(s) and not re.search(r"[A-Za-z]", _MACRO.sub(" ", s)):
        # 整串是宏占位（`$(finish_command)` / `{load:["$(name)"]}` 这类片段）：
        # 宏在**运行期**展开成玩家名之类，逐图不同，翻它既翻不出也写不回。
        return "skip:macro"
    if _MACRO.search(s) and _MACRO_TEMPLATE.fullmatch(_MACRO.sub("", s).strip()):
        # `minecraft:item/custom/$(model)`：变量只是资源位置 / 文件名的一段（B12 后
        # `$tellraw` 会对宏行解析内层，这类值在提取侧由宏护栏整条剔掉，审计侧必须
        # 同结论 —— 否则闸门 1 挂着一条换机也修不掉的 `unsupported`）。
        return "skip:macro"
    if classify.is_blob(s):
        # base64 载荷（盔甲架皮肤 `properties.value`）。`command_texts()` 会把
        # `value` 一并收进来，不拦就成 A 漏扫假缺陷。与 `dispatchable()` 同判据。
        return "skip:nontext"
    if not classify.looks_text(s, is_display_path(path)):
        return "skip:looks-text"
    if (
        _UNREFERENCED_DISPLAYS
        and last_key(path) == "DisplayName"
        and (path, s) in _UNREFERENCED_DISPLAYS
    ):
        # 没被 `setdisplay` / `objectives list` 引用的 objective 显示名，
        # 玩家看不到。名单由 `audit()` 入口从 `manifest.scoreboard` 载入 —— 与 `scan`
        # 判 `skipped / scoreboard:unreferenced` 是同一份名单，两条链同结论。
        return "scoreboard:unreferenced"
    reason = classify.auto_skip(s, path)
    if reason:
        return reason
    if classify.keep_shape(s):
        return "skip:keep-shape"
    if classify.protect(s, path):
        return "skip:protect"
    if classify.is_decoration(s):
        return "skip:decoration"
    if classify.is_fixed_slot(s):
        return classify.fixed_slot_why(s)
    if cmdkit.is_translate_only_component(s):
        # 纯 `translate` 组件与 scan 侧同结论（可见文本由语言文件决定）。
        return registry.EXEMPT_KEYS["translate"]["why"]
    if not classify.visible_english(
        s, 1 if _BRACKET_LABEL.fullmatch(s) else 2
    ):
        return "skip:one-word"
    return None


# --------------------------------------------------------------------------
# 引号串（`.mcfunction` / `Command` 的最薄扫描，不重建）
# --------------------------------------------------------------------------


def _read_quoted(text: str, index: int) -> Tuple[str, int]:
    """从 `index`（引号本身）读出一段引号串，返回 `(内容, 下一个下标)`。

    解码走 `cmdkit.unescape()` —— 与提取/重建层**同一套**（`\\\\ \\" \\' \\n \\r \\t`），
    未知转义（`\\uE063`）原样保留。原先这里把 `\\X` 一律压成 `X`，于是

    * `"\\uE063 \\uE062"` 被读成 `"uE063 uE062"`：既不是源里的字面量（对不上条目，
      恒判 A 漏扫），又是一串「长得像英文」的东西（1055 处假缺陷里它占 210 处）；
    * `\\"` 被读成裸 `"`，后续解析的引号配对整体错位，一条 tellraw 能被切成
      `'The new'` / `'function adds the'` 这类碎片（实测 253 条 `other` 多半是这么来的）。

    这两件事都属「审计侧解码与提取侧不一致」，不是判据问题 —— 判据再调也修不掉。
    """
    quote = text[index]
    cursor = index + 1
    while cursor < len(text):
        char = text[cursor]
        if char == "\\" and cursor + 1 < len(text):
            cursor += 2
            continue
        if char == quote:
            return cmdkit.unescape(text[index + 1 : cursor]), cursor + 1
        cursor += 1
    return cmdkit.unescape(text[index + 1 :]), cursor  # 未闭合：吃到行尾（行级体检另有专职判据）


def component_texts(text: str) -> List[str] | None:
    """JSON 组件里的 `text` / `raw` 值；不是 JSON 返回 `None`（调用方自己决定怎么办）。"""
    try:
        document = json.loads(text)
    except (ValueError, TypeError):
        return None
    found: List[str] = []

    def walk(node: object) -> None:
        if isinstance(node, Mapping):
            for key, value in node.items():
                if key in ("text", "raw") and isinstance(value, str):
                    found.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(document)
    return found


def command_texts(line: str, _depth: int = 0) -> List[str]:
    """一行命令里的可见文本（SNBT / JSON 结构里的**值**，不含键名与机器标识）。

    为什么不能「把引号串照单全收」：`{"text":"Oxidizing chamber"}` 里 `"text"` 也是
    引号串（键名）、`@e[tag="Secret Base"]` 里的引号串是**选择器参数**、
    `{Tags:["Grégoire"]}` 里的引号串是实体标签。所以这里按括号栈走一遍，并记住
    **引入每个容器的键**（SNBT 的键不带引号，必须按裸词 + 冒号识别）：

    * `{` 下「引号串 + 冒号」是键名 ⇒ 跳过，记成下一个值的键；
    * 键 ∈ `translate` / `LastOutput`或 `TECH_KEYS`（机器标识）⇒ 值跳过；
    * 键 ∈ `registry.CMD_CARRIER_KEYS`（`Command` / `command` / `CommandBlockOutput`）
      ⇒ 值是**一条命令**，递归取它自己的可见文本（整串当文本会把
      `trigger story_next add 1` / `tellraw @s {…}` 误报成英文残留）；
    * 其余引号串是候选文本；组件 JSON 取内层 `text`。
    """
    body = _SELECTOR.sub(" ", str(line or ""))
    out: List[str] = []
    stack: List[str] = []
    keys: List[str | None] = []  # 与 `stack` 平行：引入该容器的键名
    pending: str | None = None
    index = 0
    length = len(body)
    while index < length:
        char = body[index]
        if char in "[{":
            stack.append(char)
            keys.append(pending)
            pending = None
            index += 1
            continue
        if char in "]}":
            if stack:
                stack.pop()
                keys.pop()
            index += 1
            continue
        if char in "\"'":
            content, end = _read_quoted(body, index)
            probe = end
            while probe < length and body[probe] in " \t":
                probe += 1
            if stack and stack[-1] == "{" and probe < length and body[probe] == ":":
                pending = content.strip()
            else:
                # 值的「持有键」：在 `{…}` 里是紧邻的那个键名（`pending`），
                # 在 `[…]` 里是引入这个数组的键（`keys[-1]`）。
                holder = pending if (stack and stack[-1] == "{") else (keys[-1] if keys else None)
                if holder == "LastOutput":
                    pass  # 命令输出快照，工具从不 patch —— 翻它等于伪造输出
                elif holder in registry.CMD_CARRIER_KEYS and _depth < 2:
                    # 深度上限 2：`Command` 里套 `click_event.command` 已经是极端写法，
                    # 再深只会是自引用式垃圾，不追。
                    out.extend(command_texts(content, _depth + 1))
                elif holder != "translate" and holder not in TECH_KEYS:
                    _append_text(out, content)
                pending = None
            index = end
            continue
        # 裸词：SNBT 的键名（`Tags:` / `text:`）以及裸值（`stone` / `@p`）
        start = index
        while index < length and body[index] not in " \t\r\n,{}[]:=()":
            index += 1
        word = body[start:index]
        probe = index
        while probe < length and body[probe] in " \t":
            probe += 1
        if word and probe < length and body[probe] == ":":
            pending = word
            index = probe + 1
            continue
        if word:
            pending = None
            continue
        index += 1  # 落单的分隔符（`,` / `:` / `(` …）
    return out


def _append_text(out: List[str], content: str) -> None:
    """一个引号串的去向：组件（JSON）取内层文本，其余整串当候选。"""
    s = str(content or "").strip()
    if not s:
        return
    if s[0] in _JSON_LEAD:
        inner = component_texts(s)
        if inner is not None:
            out.extend(text for text in inner if text.strip())
            return
        # `[Next]` / `[ Rounds ]` / `[CLICK HERE]` 不是合法 JSON，但确实是玩家
        # 能看见的方括号 UI 文案（要求必须译）。原先一律按「NBT 碎片」丢弃，于是
        # 审计这一层天生看不见这类文本（漏扫 + 空转双盲）。真正的 NBT / JSON 碎片里
        # 一定有 `{` / `:` / `"` 之一（键名冒号、带引号的值、嵌套对象），按这条分开；
        # 分不出来的（`[1,2,3]` 这类无引号结构）维持丢弃，`{` 开头也维持原判。
        if s[0] == "[" and not any(char in s for char in '{:"'):
            out.append(s)
        return
    out.append(s)


# --------------------------------------------------------------------------
# 读档：NBT / 命令 / 数据包 JSON
# --------------------------------------------------------------------------


def _gunzip_if_needed(raw: bytes) -> bytes:
    """`.dat` / `level.dat` / `.nbt` 可能是 gzip（只认魔数，不猜）。"""
    return gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw


def _rows_of_string(path: str, value: str) -> Iterator[Tuple[str, str]]:
    """一个 NBT/JSON 字符串值产出的候选文本（`Command` 拆成命令里的引号串）。"""
    if not value.strip():
        return
    #: `LastOutput` 是命令输出快照，工具从不 patch（翻它等于伪造输出）——
    # 实测里它占 D 桶全部 40 条，留在名单里只会把真缺陷埋掉。
    if "LastOutput" in str(path):
        return
    if last_key(path) in ("Command", "command"):
        for text in command_texts(value):
            yield path, text
        return
    if is_text_path(path):
        yield path, value


def _nbt_rows(path: str, node: nbt.Node) -> Iterator[Tuple[str, str]]:
    for field_path, value in nbt.iter_strings(node):
        yield from _rows_of_string(field_path, value)


def _region_rows(source: sources.Source) -> Iterator[Tuple[str, str]]:
    try:
        plane = region.read(source.abs_path)
    except (OSError, region.RegionError):
        return
    for index in sorted(plane.chunks):
        chunk = plane.chunks[index]
        # 类型 4 / 127（LZ4 / 自定义）解不出来 ⇒ `nbt_bytes is None`，与 `scan` 同口径跳过
        if chunk.nbt_bytes is None:
            continue
        if not prefilter.match(chunk.nbt_bytes):
            continue
        try:
            node = nbt.parse(chunk.nbt_bytes)
        except nbt.NbtError:
            continue
        yield from _nbt_rows("", node)


def _nbt_file_rows(source: sources.Source) -> Iterator[Tuple[str, str]]:
    try:
        raw = _gunzip_if_needed(source.read_bytes())
        node = nbt.parse(raw)
    except (OSError, nbt.NbtError, sources.SourcesError):
        return
    yield from _nbt_rows("", node)


def _command_file_rows(source: sources.Source) -> Iterator[Tuple[str, str]]:
    """`.mcfunction`：逐行取引号串，`field_path` 是 `line[n]`（与 `detect` 同口径，1 起）。"""
    try:
        text = source.read_bytes().decode("utf-8", "replace")
    except (OSError, sources.SourcesError):
        return
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        for value in command_texts(line):
            yield f"line[{lineno}]", value


def _json_rows(source: sources.Source) -> Iterator[Tuple[str, str]]:
    """数据包 JSON：解析后只取文本载体键（键名白名单见 `TEXT_KEYS`）。

    只认 `data/` 下的 JSON（与 `apply` 的 `json_string` 载体同界）：资源包 `assets/**.json`
    里的 `subtitle` 等是**翻译键**不是字面量，按可译文本收会把它们毁掉。
    """
    name = str(source.entry or source.rel)
    if not packs.strip_pack_prefix(name).startswith("data/"):
        return
    try:
        document = json.loads(source.read_bytes().decode("utf-8-sig"))
    except (OSError, sources.SourcesError, UnicodeDecodeError, ValueError):
        return

    def walk(node: object, path: str) -> Iterator[Tuple[str, str]]:
        if isinstance(node, Mapping):
            for key in sorted(node):
                child = node[key]
                child_path = f"{path}.{key}" if path else str(key)
                if isinstance(child, str):
                    yield from _rows_of_string(child_path, child)
                elif is_text_path(child_path) and isinstance(child, list):
                    for index, item in enumerate(child):
                        if isinstance(item, str):
                            yield from _rows_of_string(f"{child_path}[{index}]", item)
                        else:
                            yield from walk(item, f"{child_path}[{index}]")
                else:
                    yield from walk(child, child_path)
        elif isinstance(node, list):
            for index, item in enumerate(node):
                yield from walk(item, f"{path}[{index}]")

    yield from walk(document, "")


def iter_hits(source_list: Sequence[sources.Source]) -> Iterator[dict]:
    """逐条产出候选：`{carrier, source_file, field_path, text}`（已去重）。"""
    seen: set = set()
    for source in source_list:
        kind = source.file_kind
        if kind == "mca":
            carrier, rows = "nbt", _region_rows(source)
        elif kind in ("level_dat", "dat", "nbt"):
            carrier, rows = "nbt", _nbt_file_rows(source)
        elif kind == "mcfunction":
            carrier, rows = "command", _command_file_rows(source)
        elif kind == "json":
            carrier, rows = "json", _json_rows(source)
        else:
            continue
        for field_path, text in rows:
            key = (source.rel, field_path, text)
            if key in seen:
                continue
            seen.add(key)
            yield {
                "carrier": carrier,
                "source_file": source.rel,
                "field_path": field_path,
                "text": text,
            }


# --------------------------------------------------------------------------
# 与 entries 对账
# --------------------------------------------------------------------------


class Index:
    """`entries.json` 的双侧索引：`(source_file, field_path)` 与 `(source_file, original)`。"""

    def __init__(self, payload: Mapping[str, object]) -> None:
        self.by_path: Dict[Tuple[str, str], List[dict]] = {}
        self.by_text: Dict[Tuple[str, str], List[dict]] = {}
        for entry in payload.get("entries") or []:  # type: ignore[union-attr]
            item = entry if isinstance(entry, dict) else {}
            source_file = str(item.get("source_file") or "")
            field_path = str(item.get("field_path") or "")
            if field_path:
                self.by_path.setdefault((source_file, field_path), []).append(item)
            original = str(item.get("original") or "")
            if original:
                self.by_text.setdefault((source_file, original), []).append(item)
                for inner in component_texts(original) or ():
                    if inner and inner != original:
                        self.by_text.setdefault((source_file, inner), []).append(item)

    def find(self, hit: Mapping[str, object]) -> dict | None:
        """找到与该命中最可能对应的条目（先按行身份，再按原文兜底）。"""
        source_file = str(hit.get("source_file") or "")
        text = str(hit.get("text") or "")
        path = str(hit.get("field_path") or "")
        for entry in self.by_path.get((source_file, path), ()):
            if _entry_has(entry, text):
                return entry
        for entry in self.by_text.get((source_file, text)) or ():
            if _covers(entry, path):
                return entry
        return self._find_face_slot(source_file, path)

    def _find_face_slot(self, source_file: str, path: str) -> dict | None:
        """告示牌 **面槽** 的路径前缀回退（`…messages[0].extra[1].text` → `…messages[0]`）。

        `detect` 对一面只在 `…messages[N]` 建**一个**条目，取的是组件的 `text` 字段
        （`nbt.component_text_tag`），**不看 `extra` 数组**；而审计按 `nbt.iter_strings`
        逐字符串节点读，`extra[i].text` 是独立命中。于是同一处文字：scan 侧一个条目都
        没有、audit 侧判 A 漏扫。实测实证 2 条（`XX COOL GUY XX` / `LA Part Helper LA`,
        都是打码玩家名，本来就不该翻）。

        只对**面槽（carrier=sign）**做这个回退，且只回退到严格前缀：跨载体（物品
        `Items[0]` 之类）一律不回退 —— 那里每个键都建了独立条目，回退等于制造错配。
        命中的多半是空槽条目（`original == ""`），`_bucket_of` 会按它的状态归 D 或
        不计；**条目里看不见的文本至少进了 D 桶被列出来**，比印成 A 假缺陷诚实。
        """
        if not path:
            return None
        parts = path.split(".")
        for cut in range(len(parts) - 1, 0, -1):
            for entry in self.by_path.get((source_file, ".".join(parts[:cut])), ()):
                loc = entry.get("loc")
                if isinstance(loc, Mapping) and str(loc.get("carrier") or "") == "sign":
                    return entry
        return None


def _covers(entry: Mapping[str, object], path: str) -> bool:
    """条目路径是否是命中路径的**祖先或本身**（`…messages[0]` 覆盖 `…messages[0].text`）。

    `by_text` 兜底只按「同文件 + 同原文」配对，本来会把**任何**同名的另一处文本认成
    已覆盖：书页悬停 `…hover_event.value.text` 被同文件某个同名告示牌条目顶掉，
    A 桶因此少报（实测同图 A 从 172 条被压到 0）。加上这条结构约束后，只有「命中
    文本本来就长在这个条目底下」才算覆盖 —— 跨载体同名不再互相掩护。

    相等也算覆盖：`by_path` 那一支已经用 `_entry_has()` 判过内容，这里只是兜底，
    路径完全相同且原文相同（`component_texts()` 拆出来的内层文本）必须继续认。
    """
    entry_path = str(entry.get("field_path") or "")
    if not entry_path:
        return False
    if entry_path == path:
        return True
    if not path.startswith(entry_path):
        return False
    return path[len(entry_path)] in ".["


def _entry_has(entry: Mapping[str, object], text: str) -> bool:
    original = str(entry.get("original") or "")
    if not original:
        return False
    if original == text or text in original:
        return True
    inner = component_texts(original)
    return bool(inner and text in inner)


def _bucket_of(entry: Mapping[str, object] | None) -> str | None:
    """`A` / `B` / `D` / `E`；`None` 表示「已写回，不用管」。

    * `None` —— `written`（真写进去了）与 `written_noop`（源里本来就是译文）；
    * `A` —— 压根没条目；
    * `D` —— 规则或人工已判「不该翻」；
    * `E` —— 已建档、但这轮没写成（待办 / 校验没过 / 待裁决），详见
      `UNSETTLED_STATUSES` 的注释；
    * `B` —— 剩下的才是真漏写：有译文（`accepted` / `translated`）却没进源。
    """
    if entry is None:
        return "A"
    status = str(entry.get("status") or "")
    if status == "written" or status == NOOP_STATUS:
        return None
    if status in DECIDED_STATUSES:
        return "D"
    if status in UNSETTLED_STATUSES:
        return "E"
    return "B"


def _override_kept_single_word(
    hit: Mapping[str, object],
    reason: str | None,
    index: "Index",
    allowed: set,
) -> dict | None:
    """`skip:one-word` 但对账到**人工保留**的条目 ⇒ 返回该条目。

    `judge()` 对单英文词返回 `skip:one-word`（专名 / 缩写交人工），于是 41 条人工 KEEP
    的单词串既不在 A/B、也不进 D —— 报告印「残留 0」，读的人以为是「画面里一个英文词
    都没有」。只对人工保留的两种归因（`override:KEEP` / `glossary:keep`）开这个口：
    自动判据（`shape` / `skip:*`）留下的单词照旧跳过，否则整片英文单词会退回噪音。
    """
    if reason != "skip:one-word":
        return None
    entry = index.find(hit)
    if entry is None or str(entry.get("why") or "") not in classify.KEEP_WHY_CODES:
        return None
    if _allowed(allowed, hit):
        return None
    return entry


# --------------------------------------------------------------------------
# 白名单
# --------------------------------------------------------------------------


def load_allow(out_dir: pathlib.Path | str | None) -> set:
    """读 `lists/audit_allow.txt`：`路径|原文`，返回 `{(路径, 原文)}`。"""
    if out_dir is None:
        return set()
    path = pathlib.Path(out_dir) / "lists" / ALLOW_NAME
    if not path.is_file():
        return set()
    allowed: set = set()
    try:
        #: 人工维护的清单多半带 BOM；按 `utf-8` 读会让每行路径都带 `\ufeff`，
        # `_allowed()` 精确比对永远失配 —— 白名单写了等于没写。
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return set()
    for line in lines:
        row = line.strip()
        if not row or row.startswith("#"):
            continue
        if "|" not in row:
            continue
        where, text = row.split("|", 1)
        allowed.add((where.strip(), text.strip()))
    return allowed


def _allowed(allowed: set, hit: Mapping[str, object]) -> bool:
    """白名单命中：路径必须对上，原文要求**完全相同**或**是命中串的前缀**。

    前缀那一档是：报告内联与 `lists/residual-audit.txt` 都按 120 字符截断，
    684 字符的 base64 从报告里抄永远拼不全，白名单于是「写了也不生效」。允许抄前
    40 字即可放行；下限 32 是防「写个 `[` 就放行一片」。
    """
    if not allowed:
        return False
    text = str(hit.get("text") or "").strip()
    places = (str(hit.get("source_file") or ""), str(hit.get("field_path") or ""))
    for where, allowed_text in allowed:
        if where not in places:
            continue
        if allowed_text == text:
            return True
        if len(allowed_text) >= 32 and text.startswith(allowed_text):
            return True
    return False


# --------------------------------------------------------------------------
# 语言文件键覆盖（只报键数，不逐条列）
# --------------------------------------------------------------------------


def lang_summary(source_list: Sequence[sources.Source]) -> dict:
    """`en_us.*` 与同目录 `zh_cn.*` 的键差。

    只统计「**已经有** `zh_cn` 兄弟文件」的那些包：没有中文文件说明这一包整体没写回，
    由 `entries` 侧负责，混进来只会重复计数。缺键 / 值仍与英文相同 ⇒ 该键在这张图里
    没有中文（可能回落官方词库，故**不计入** `audit_residual`，只作观测）。
    """
    by_dir: Dict[Tuple[str, str], Dict[str, sources.Source]] = {}
    for source in source_list:
        if source.file_kind not in ("lang", "json"):
            continue
        # 键必须是**包内完整路径**：`packs.is_source_lang()` / `target_name_of()` 都按
        # `assets/<ns>/lang/<code>.<ext>` 匹配，只拿文件名会判成「不是语言文件」。
        name = str(source.entry or source.rel)
        if not packs.is_lang_path(name):
            continue
        key = (str(source.container or ""), name.rsplit("/", 1)[0] if "/" in name else "")
        by_dir.setdefault(key, {})[name] = source

    total = {"files": 0, "keys": 0, "missing": 0, "same": 0}
    for members in by_dir.values():
        for name, source in sorted(members.items()):
            if not packs.is_source_lang(name):
                continue
            mate = members.get(packs.target_name_of(name))
            if mate is None:
                continue
            try:
                english = packs.parse(name, source.read_bytes())
                chinese = packs.parse(packs.target_name_of(name), mate.read_bytes())
            except (OSError, sources.SourcesError, packs.LangError):
                continue
            total["files"] += 1
            total["keys"] += len(english)
            for key, value in english.items():
                if key not in chinese:
                    total["missing"] += 1
                elif chinese[key] == value and not packs.keep_shape(value):
                    total["same"] += 1
    return total


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------


def audit(root: str, payload: Mapping[str, object], out_dir: pathlib.Path | str | None = None) -> dict:
    """跑一遍审计，返回 `{"rows", "counts", "lang"}`。

    `counts`：`{"A","B","C","D","E","residual","lines"}`（`residual = A + B`；
    `lines` 是 A/B 按 `(source_file, field_path)` 去重后的行数）；`rows` 已按
    A → B → D → E → C 排序（报告顺序，E 在 D 之后：先看真缺陷，再看该翻没翻的）。
    只读：不改 `entries.json`、不写源文件（`lists/audit_allow.txt` 是人写的输入）。
    """
    try:
        source_list = list(sources.iter_sources(root))
    except sources.SourcesError as exc:
        raise AuditError(str(exc)) from exc
    index = Index(payload)
    allowed = load_allow(out_dir)
    # 每次入口都重设，避免上一次审计的名单残留（`out_dir` 换了图也不会串）。
    set_unreferenced_displays(load_unreferenced(out_dir))
    counts = {"A": 0, "B": 0, "C": 0, "D": 0, "E": 0}
    rows: List[dict] = []
    for hit in iter_hits(source_list):
        reason = judge(str(hit["text"]), str(hit["field_path"]))
        if reason is not None:
            entry = _override_kept_single_word(hit, reason, index, allowed)
            if entry is None:
                continue
            counts["D"] += 1
            rows.append(
                {
                    **hit,
                    "bucket": "D",
                    "status": str(entry.get("status") or ""),
                    "why": str(entry.get("why") or ""),
                }
            )
            continue
        if _allowed(allowed, hit):
            bucket, entry = "C", index.find(hit)
        else:
            entry = index.find(hit)
            bucket = _bucket_of(entry)
            if bucket is None:
                continue
        counts[bucket] += 1
        rows.append(
            {
                **hit,
                "bucket": bucket,
                "status": str((entry or {}).get("status") or ""),
                "why": str((entry or {}).get("why") or ""),
            }
        )
    rows.sort(key=lambda row: ("ABDEC".index(str(row["bucket"])), str(row["source_file"]), str(row["field_path"])))
    counts["residual"] = counts["A"] + counts["B"]
    #: 「处」与「行」两个口径必须都给：`residual` 数的是**文本片段**，一条 tellraw 里
    #: 三个组件碎片算三处；外置清单却是按 `(文件, 行)` 列人看的。只报「处」会让人
    #: 打开清单发现行数只有一半，以为清单被截断（实测 2266 处落在 1761 行）。
    counts["lines"] = len(
        {
            (str(row.get("source_file") or ""), str(row.get("field_path") or ""))
            for row in rows
            if row.get("bucket") in ("A", "B")
        }
    )
    return {"rows": rows, "counts": counts, "lang": lang_summary(source_list)}


def group_rows(rows: Sequence[Mapping[str, object]]) -> List[dict]:
    """按 `(桶, 文件, 行)` 聚合审计明细：一行一条路径，`count` 记同路径的片段数。

    为什么聚合：一条 `tellraw` 里的三个组件碎片是**同一行**的三个片段（本图 2266 处
    落在 1761 行，504 行有多个片段）。报告里逐个片段列一遍，人看到的是「同一行刷了
    三遍」，反而看不出「这一行有 3 个地方要处理」。外置清单
    （`lists/residual-audit.txt`）仍按片段**逐条**列出 —— 它的用途是照着抄进白名单，
    聚合会把 `路径|原文` 抄错。
    """
    grouped: Dict[tuple, dict] = {}
    order: List[tuple] = []
    for row in rows:
        key = (
            str(row.get("bucket") or ""),
            str(row.get("source_file") or ""),
            str(row.get("field_path") or ""),
        )
        item = grouped.get(key)
        if item is None:
            item = dict(row)
            item["count"] = 1
            item["texts"] = [str(row.get("text") or "")]
            grouped[key] = item
            order.append(key)
        else:
            item["count"] = int(item["count"]) + 1
            item["texts"].append(str(row.get("text") or ""))
    return [grouped[key] for key in order]


def row_line(row: Mapping[str, object], full: bool = False) -> str:
    """`lists/residual-audit.txt` 与报告内联共用的一行（逐字节相同）。

    `full=True` 不打码：外置清单的用途就是「照着抄进白名单」，截断 120 字会让长串
    永远抄不全。报告内联仍按 120 字截，体积不变。
    `row["count"] > 1`（聚合行）时行尾补 `×N`：同一路径下 N 个文本片段，
    逐个片段的全量清单仍在外置文件里。
    """
    status = str(row.get("status") or "")
    tail = f" [{status}]" if status else ""
    text = str(row.get("text") or "")
    if not full:
        text = text[:120]
    count = int(row.get("count") or 1)
    repeat = f" ×{count}" if count > 1 else ""
    return (
        f"- [{row.get('bucket')}]{tail} `{row.get('source_file')}` · "
        f"{row.get('field_path')} · {text!r}{repeat}"
        f"（{row.get('carrier')}）"
    )
