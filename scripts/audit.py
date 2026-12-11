"""残留可见文本审计。

**独立于 `entries` 的第二条读档路径。** 它不复用 `detect` 的条目流水线、也不看
`cmdkit` 的 `collected` 判据 —— 只看「这段文字在不在文本载体上、形状像不像要翻的
英文」，然后把结论拿回 `entries.json` 核对。这样才兜得住**整段没建条目**（那类
漏扫）与**有条目但始终没写回**（漏写）：直接复用提取层，等于让漏扫点一起漏。

五个桶（顺序即报告顺序，与 `BUCKETS` 同源）：

* **A 漏扫** —— 源里有可见英文，`entries.json` 里根本没有对应条目（真缺陷）；
* **B 漏写** —— 有译文（`accepted` / `translated`）但源里没写进去；
* **C 白名单** —— `lists/audit_allow.txt` 人工放行（`source_file|field_path|原文` 每行一条），只列不计；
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
    → classify.visible_english（≥1 个 ASCII 单词且不含 CJK）

文本抽取这一层：`command_texts()` 是 `cmdkit.scan_line()` 的薄封装 —— **不许**
在此模块内另写一套「哪些键的值算文本」的实现。要改「收哪些」，改 `registry` 的键表
（那是唯一权威）。2026-12-02 之前本模块自己写了一套括号栈扫描器，与提取侧各判一套，
实测同一行 `summon minecraft:block_display …`：提取侧一个都不收、审计侧报 80+ 个
（`fixed` / `textures` / base64 值）。两份实现必然分叉，已删。

但「完全共用一份实现」的代价是：提取链整段漏扫时，审计跟着一起看不见 —— 交叉验证
就只剩一句口号。所以另有一条**范围刻意很窄**的独立复算 `_bare_positional()`：它自带
一张前缀表（不从 `registry` 取），只认「命令正文是行尾整段裸文本」这一类，命中就报。
两条路径的产出行按 `(field_path, 文本)` 合并去重（`_command_file_rows()`），谁也没
多报、谁漏了另一个补上；覆盖面由 `audit()` 返回的 `coverage` 字段如实标出。

`visible_english` 的档位是 1（不是 2）：不得因「≥N 个 ASCII 单词」把两词 /
单词 UI 文案漏出清单。原先的 2 让单单词一律 `skip:one-word`，而 `dispatchable()`
没有这道门 ⇒ 审计侧永远报不出单单词漏翻。
"""

from __future__ import annotations

import json
import pathlib
import re
from typing import TYPE_CHECKING, Dict, Iterable, Iterator, List, Mapping, Sequence, Tuple

if TYPE_CHECKING:  # 仅用于注解：`Reader` 在 `apply` 里，运行时导入会把两个阶段绑死
    import apply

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

#: 人工白名单文件名（`<source_file>|<field_path>|<原文>`，每行一条；`#` 开头为注释）。
ALLOW_NAME = "audit_allow.txt"

#: 桶名的**唯一清单**：计数初始化、报告桶表的行数都从它派生 —— 曾经模块头写
#: 「四个桶」、实际五个，就是因为「有几个桶」在文档里另写了一份。加一个桶：改这里 +
#: 报告那段的分桶说明，用例会核对两边条数。
BUCKETS: Tuple[str, ...] = ("A", "B", "C", "D", "E")

#: 报告里的**排列顺序**：C（人工白名单）垫底 —— 它只列不计，排在真缺陷中间会让人
#: 以为「这些也要处理」。与 `BUCKETS` 分工：那边是「有哪些桶」，这边是「怎么排」。
BUCKET_REPORT_ORDER: Tuple[str, ...] = ("A", "B", "D", "E", "C")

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

#: 机器标识类的键。**已不参与 `command_texts()` 判定**（2026-12-02 起该函数只是
#: `cmdkit.scan_line()` 的薄封装，收哪些键由 `registry` 的键表决定），仅作文档留存 ——
#: 删它要连带改 `_IDENTIFIER` 附近的注释引用，不值得动。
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

    **与 `dispatchable()` 的对账由 `cases_classify.case_chain_parity_scan_vs_audit`
    机械保证** —— 改判据必须两侧同时改，那条用例会立刻变红（已反向验证：把词数门
    改回 2 就能抓出 `HUNT` / `Level 5` / `8 Digits`）。

    **本函数看不到的两档由 status 兜**（不是缺陷，是签名决定的）：
    `scope:vanilla` / `scoreboard:unreferenced` 要全图上下文（官方词库快照 /
    `setdisplay` 引用并集），`judge(text, path)` 拿不到；机器代号档（`shape` /
    `shape:id`）按设计不由 `judge()` 判，`classify()` 判 `kept` 后由审计的 `Index`
    归 D 桶。实测本图 5251 + 41 + 142 条全属这几类，见
    `case_chain_parity_context_bound_statuses`。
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
        # `minecraft:item/custom/$(model)`：变量只是资源位置 / 文件名的一段（`$tellraw`
        # 会对宏行解析内层之后，这类值在提取侧由宏护栏整条剔掉，审计侧必须
        # 同结论 —— 否则闸门 1 挂着一条换机也修不掉的 `unsupported`）。
        return "skip:macro"
    if classify.is_mixed_latin(s):
        # 与 `classify()` 同一判据：混排串不是「该翻」，但也不是「干净」——
        # 它进 `lists/mixed-residue.txt`，不进 A/B 桶（否则残留永远不为 0）。
        # 排在 `is_blob` / `looks_text` 之前：`looks_text` 的 CJK 拦截会把它判成
        # `skip:looks-text`，那样就分不出「本来就该留的专名」与「翻了一半的残留英文」。
        return "mixed:latin"
    if classify.is_blob(s):
        # base64 载荷（盔甲架皮肤 `properties.value`）。收的是 `value` 这个键下的串，
        # 不拦就成 A 漏扫假缺陷。与 `dispatchable()` 同判据。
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
    if classify.protect(s):
        return "skip:protect"
    if classify.is_decoration(s):
        return "skip:decoration"
    if classify.is_fixed_slot(s):
        return classify.fixed_slot_why(s)
    if cmdkit.is_translate_only_component(s):
        # 纯 `translate` 组件与 scan 侧同结论（可见文本由语言文件决定）。
        return registry.EXEMPT_KEYS["translate"]["why"]
    if not classify.visible_english(s, 1):
        # 不得因「≥N 个 ASCII 单词」把两词 / 单词 UI 文案漏出清单。
        # 原来这里是 `2`（方括号标签特例降到 1），于是单单词一律 `skip:one-word`，
        # 而 `dispatchable()` 没有这道门 ⇒ 审计侧永远报不出单单词漏翻。
        # 与 `report.RESIDUAL_MIN_WORDS = 1` 同档，两处口径只剩一份。
        return "skip:one-word"
    return None


# --------------------------------------------------------------------------
# 引号串（`.mcfunction` / `Command` 的最薄扫描，不重建）
# --------------------------------------------------------------------------


def component_texts(text: str) -> List[str] | None:
    """JSON 组件里的 `text` / `raw` 值；不是 JSON 返回 `None`（调用方自己决定怎么办）。

    **不要与另外三处「组件文本」实现合并**：本处是**独立复算**，刻意不复用 `cmdkit`
    的解析 —— 同源错误两边一起错，交叉验证就失效了；键集取 `text` + `raw`（26.3
    `Filterable` 的包装内层才是真文本）。口径差异是设计。
    """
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
    """一行命令里的可见文本 —— **直接复用提取侧唯一实现** `cmdkit.scan_line()`。

    **2026-12-02 重写**（修的是「两条链各判一套」）：本函数原先自己写了一套括号栈扫描器，与
    `cmdkit.scan_line()` 各判一套「哪个键的值算文本」。两份实现必然分叉，实测同一行
    `summon minecraft:block_display …`：提取侧返回空表，本函数返回 80+ 个串
    （`fixed` / `textures` / `minecraft:brown_terracotta` / base64 皮肤值）。于是
    审计报出一批「扫描阶段根本没收、也不该收」的假缺陷，而真漏扫被词数门挡掉。

    现在只剩一份实现：`scan_line()` 收什么，本函数就报什么；它不收，本函数也不报。
    两条链**结构上不可能再分叉** —— 这是 `case_chain_parity_scan_vs_audit`
    能机械对账的前提。

    `_depth` 保留为兼容位（`cmdkit` 自己管递归深度 `CMD_NEST_DEPTH`），不再使用。
    """
    try:
        scan = cmdkit.scan_line(str(line or ""), keep_all=True)
    except Exception:  # pragma: no cover - `scan_line` 是纯函数，不该抛
        return []
    out: List[str] = []
    for literal in scan.get("literals") or []:
        _append_text(out, str(literal.get("text") or ""))
    return out


#: 独立复算的前缀表 —— **刻意与 `registry.COMMAND_PATTERNS` / `cmdkit.EXTRA_PATTERNS`
#: 各写一份**：这条路径存在的意义就是「不经过提取链也看得见正文」，共用同一张表等于
#: 同源，漏扫时两边一起漏，交叉验证只剩口号。语法照 Minecraft Wiki `Commands` 独立写，
#: 每条前缀都必须把参数吃到正文之前（正文是行尾 greedy 整段）。
#:
#: 防误报的唯一防线是「子命令与参数个数写进前缀」：`team add red`（无显示名）、
#: `team modify red color blue`（`blue` 是颜色值）、`scoreboard objectives add x dummy`
#: （无显示名）三条都不命中 ⇒ 0 条候选。
_BARE_PREFIXES: Tuple["re.Pattern", ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"^say\s+",
        r"^me\s+",
        r"^teammsg\s+",
        r"^tm\s+",
        r"^tell\s+\S+\s+",
        r"^msg\s+\S+\s+",
        r"^w\s+\S+\s+",
        r"^title\s+\S+\s+(?:title|subtitle|actionbar)\s+",
        r"^team\s+add\s+\S+\s+",
        r"^team\s+modify\s+\S+\s+(?:prefix|suffix|displayname)\s+",
        r"^bossbar\s+add\s+\S+\s+",
        r"^bossbar\s+set\s+\S+\s+name\s+",
        r"^scoreboard\s+objectives\s+add\s+\S+\s+\S+\s+",
        r"^scoreboard\s+objectives\s+modify\s+\S+\s+displayname\s+",
    )
)

#: 正文以这些字符开头 ⇒ 是组件本体或引号写法，归提取侧按键名收内层，这条路径不重复报。
_BODY_NOT_BARE = '{["\''

#: 独立复算覆盖的命令词（与 `_BARE_PREFIXES` 同源：每个词至少有一条前缀）。
#: 报告逐字印这一串；用例逐词验「代表行确实报得出」，两边不会静默分叉。
_BARE_FAMILY_LABELS: tuple = (
    "say", "me", "teammsg", "tm", "tell", "msg", "w",
    "title", "team", "bossbar", "scoreboard",
)


def coverage() -> Dict[str, List[str]]:
    """独立复算覆盖了哪些命令族、其余哪些只与提取侧共用一份实现（如实上报，不吹）。

    `independent` 是「`.mcfunction` 的行尾裸正文自己能看见」的族；`shared_only` 是
    其余已登记族 —— 它们仍然被审计，但走的是提取侧同一份实现，提取链整段漏扫时
    审计也看不见。报告必须把这条差别写出来，否则「独立第二读法」会被读成全量独立。
    """
    independent = list(_BARE_FAMILY_LABELS)
    return {
        "independent": independent,
        "shared_only": sorted(set(registry.COMMAND_FAMILIES) - set(independent)),
    }


def coverage_line() -> str:
    """报告用的覆盖说明（一句话）：谁独立复算、谁只共用实现，各自意味着什么。"""
    cov = coverage()
    return (
        "覆盖面：`.mcfunction` 的行尾裸正文另有一条**独立复算**（自带前缀表、不经过"
        f"提取链）：{' / '.join(cov['independent'])}；其余 {len(cov['shared_only'])} 个"
        "已登记命令族与提取侧共用同一份实现 —— 共用意味着提取链整段漏扫时本段也看不见。"
    )


def _bare_positional(line: str) -> str | None:
    """独立复算一条命令的**行尾裸文本**：命中返回正文，否则 `None`（纯函数）。

    与 `command_texts()` 的关系是「交叉验证」而不是「同一份实现」：

    * `command_texts()` 走提取链（`cmdkit.scan_line()`），覆盖组件键、引号、嵌套命令；
    * 本函数只看「命令正文是行尾整段裸文本」这一类（`say` / `tell` / `title` /
      `team add` 的显示名 …），前缀表自带、不看登记表 —— 提取链整段漏扫时它仍报。

    边界：`#` 整行注释与空行跳过；`$` 宏行剥一层 `$` 看内层（与提取侧的宏边界同线）；
    正文为空、或以 `{` / `[` / 引号开头 ⇒ 不报（组件本体与引号写法由提取侧负责）。
    """
    text = (line or "").strip()
    if text.startswith("/"):
        text = text[1:].lstrip()
    if not text or text.startswith("#"):
        return None
    if text.startswith("$"):
        text = text[1:].lstrip()
    for pattern in _BARE_PREFIXES:
        match = pattern.match(text)
        if match is None:
            continue
        body = text[match.end() :].strip()
        if not body or body[0] in _BODY_NOT_BARE:
            return None
        return body
    return None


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
    return sources.maybe_gunzip(raw)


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


def _region_rows(
    source: sources.Source, reader: "apply.Reader | None" = None
) -> Iterator[Tuple[str, str]]:
    """逐 chunk 产出 NBT 文本；`reader` 给了就复用它**已缓存**的平面与 chunk 树。

    `reader` 只作缓存查询（`cached_plane` / `cached_chunk_node`），取不到一律走本函数
    原来的读法 —— 遍历顺序、`prefilter` 过滤、`nbt_bytes is None` 三条判据一个字未动，
    所以「有没有 reader」产出的行完全相同（`case_audit_reader_parity` 钉住）。
    """
    plane = reader.cached_plane(source) if reader is not None else None
    if plane is None:
        try:
            plane = region.read(source.abs_path)
        except (OSError, region.RegionError):
            return
    for index in sorted(plane.chunks):
        chunk = plane.chunks[index]
        # 类型 4 / 127（LZ4 / 自定义）解不出来 ⇒ `nbt_bytes is None`，与 `scan` 同口径跳过
        if chunk.nbt_bytes is None:
            continue
        # 预筛**始终**照跑（只是子串比对的廉价操作）：若跳过它而直接吃缓存节点，
        # 缓存里那些「预筛不命中」的 chunk 会突然多出可见文本，审计结论就变了。
        if not prefilter.match(chunk.nbt_bytes):
            continue
        node = (
            reader.cached_chunk_node(source, index) if reader is not None else None
        )
        if node is None:
            try:
                node = nbt.parse(chunk.nbt_bytes)
            except nbt.NbtError:
                continue
        yield from _nbt_rows("", node)


def _nbt_file_rows(
    source: sources.Source, reader: "apply.Reader | None" = None
) -> Iterator[Tuple[str, str]]:
    """整份 NBT 文件（`.dat` / `level.dat` / `.nbt`）：有缓存树就复用，否则自己解压解析。"""
    node = reader.cached_tree(source) if reader is not None else None
    if node is None:
        try:
            raw = _gunzip_if_needed(source.read_bytes())
            node = nbt.parse(raw)
        except (OSError, nbt.NbtError, sources.SourcesError):
            return
    yield from _nbt_rows("", node)


def _command_file_rows(source: sources.Source) -> Iterator[Tuple[str, str]]:
    """`.mcfunction`：逐行取候选文本，`field_path` 是 `line[n]`（与 `detect` 同口径，1 起）。

    一行里两个来源合并：提取链（`command_texts()`）与独立复算（`_bare_positional()`），
    按文本去重 —— 两者重合是常态，重合的只报一次；只被其中一个看见的照报，这正是
    「整段漏扫」与「复算缺口」都跑不掉的原因。
    """
    try:
        text = source.read_bytes().decode("utf-8", "replace")
    except (OSError, sources.SourcesError):
        return
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        values = command_texts(line)
        bare = _bare_positional(line)
        if bare is not None and bare not in values:
            values.append(bare)
        seen: set = set()
        for value in values:
            if value in seen:
                continue
            seen.add(value)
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


def iter_hits(
    source_list: Sequence[sources.Source], reader: "apply.Reader | None" = None
) -> Iterator[dict]:
    """逐条产出候选：`{carrier, source_file, field_path, text}`（已去重）。

    `reader` 只在 NBT 两类载体上有意义：给了就复用 `report` 已解析的平面 / chunk 树 /
    整棵 NBT 树（见 `_region_rows` / `_nbt_file_rows`），遍历与去重逻辑不变。
    """
    seen: set = set()
    for source in source_list:
        kind = source.file_kind
        if kind == "mca":
            carrier, rows = "nbt", _region_rows(source, reader)
        elif kind in ("level_dat", "dat", "nbt"):
            carrier, rows = "nbt", _nbt_file_rows(source, reader)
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


def load_allow(out_dir: pathlib.Path | str | None) -> Tuple[set, int]:
    """读 `lists/audit_allow.txt`：`source_file|field_path|原文` 三段，返回 `(集合, 旧格式行数)`。

    **三段是必须的**：只写一个路径时（旧两段格式），`_allowed()` 只能拿它跟
    `source_file` / `field_path` 两边比 —— 写 `line[1]` 会**跨文件**放行所有同 `line[1]`，
    写某个 `source_file` 会放行它下面所有片段。实测三个不同 `source_file` 的 `line[1]`
    全被一条白名单命中，白名单成了「放行一整片」的口子。

    两段行（旧格式）**不再生效**，但计数返回给调用方 —— 静默失效是最坏的结果：
    人以为写进去了、报告也不说，残留凭空多出来一批。
    """
    if out_dir is None:
        return set(), 0
    path = pathlib.Path(out_dir) / "lists" / ALLOW_NAME
    if not path.is_file():
        return set(), 0
    allowed: set = set()
    legacy = 0
    try:
        #: 人工维护的清单多半带 BOM；按 `utf-8` 读会让每行路径都带 `\ufeff`，
        # `_allowed()` 精确比对永远失配 —— 白名单写了等于没写。
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return set(), 0
    for line in lines:
        row = line.strip()
        if not row or row.startswith("#"):
            continue
        parts = row.split("|")
        if len(parts) < 3:
            legacy += 1
            continue
        # `"|".join(parts[2:])` 不能换成 `split("|", 2)` 后直接取 parts[2] 以外的写法：
        # 原文里可能含 `|`（`a|b` 形态的告示牌文字），切少了会截断整串。
        where_file = parts[0].strip()
        where_path = parts[1].strip()
        text = "|".join(parts[2:]).strip()
        if not text:
            continue
        allowed.add((where_file, where_path, text))
    return allowed, legacy


def _allowed(allowed: set, hit: Mapping[str, object]) -> bool:
    """白名单命中：`(source_file, field_path)` 必须**同时**对上，再比原文。

    原文要求**完全相同**或**是命中串的前缀**。前缀那一档是：报告内联与
    `lists/residual-audit.txt` 都按 120 字符截断，684 字符的 base64 从报告里抄永远
    拼不全，白名单于是「写了也不生效」。允许抄前 40 字即可放行；下限 32 是防
    「写个 `[` 就放行一片」。
    """
    if not allowed:
        return False
    text = str(hit.get("text") or "").strip()
    where = (str(hit.get("source_file") or ""), str(hit.get("field_path") or ""))
    for where_file, where_path, allowed_text in allowed:
        if (where_file, where_path) != where:
            continue
        if allowed_text == text:
            return True
        if len(allowed_text) >= 32 and text.startswith(allowed_text):
            return True
    return False


def allow_candidate_lines(
    rows: Sequence[Mapping[str, object]],
) -> Tuple[List[str], int]:
    """A 桶明细 → 可直接追加进 `lists/audit_allow.txt` 的行，返回 `(行, 跳过数)`。

    **只出 A 桶**：B 是「有译文没写进去」，那是写回链的真缺陷，放行它等于把漏写盖章
    成正常；D / E 本来就不计入残留。A 桶才是「这条文本其实不该翻 / 审计判据误报」
    的那一类，也正是人现在一条条手抄 `source_file|field_path|原文` 的对象。

    为什么值得导出：`lists/residual-audit.txt` 的行是给人**读**的
    （`- [A] `文件` · 路径 · '原文'（载体）`），抄成白名单要剥前缀、反引号、引号
    与尾注四处，抄错一处就静默不生效（`load_allow()` 精确比对三段）。

    跳过含换行 / 回车的原文：`audit_allow.txt` 按行读，这类文本写进去会把一行撑成
    两行、后半截变成没有 `|` 的废行。`skipped` 计数让调用方如实报出来，不静默丢。
    """
    lines: List[str] = []
    skipped = 0
    for row in rows:
        if str(row.get("bucket") or "") != "A":
            continue
        text = str(row.get("text") or "")
        if not text.strip() or "\n" in text or "\r" in text:
            skipped += 1
            continue
        where_file = str(row.get("source_file") or "")
        where_path = str(row.get("field_path") or "")
        if not where_file or not where_path:
            skipped += 1
            continue
        lines.append(f"{where_file}|{where_path}|{text}")
    return lines, skipped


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


def audit(
    root: str,
    payload: Mapping[str, object],
    out_dir: pathlib.Path | str | None = None,
    reader: "apply.Reader | None" = None,
) -> dict:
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
    allowed, allow_legacy = load_allow(out_dir)
    # 每次入口都重设，避免上一次审计的名单残留（`out_dir` 换了图也不会串）。
    set_unreferenced_displays(load_unreferenced(out_dir))
    counts = {name: 0 for name in BUCKETS}
    rows: List[dict] = []
    for hit in iter_hits(source_list, reader):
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
    rows.sort(
        key=lambda row: (
            BUCKET_REPORT_ORDER.index(str(row["bucket"])),
            str(row["source_file"]),
            str(row["field_path"]),
        )
    )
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
    return {
        "rows": rows,
        "counts": counts,
        "lang": lang_summary(source_list),
        # 旧两段格式的白名单行数：**不进 `counts`**（那里的键集合被用例与报告钉住），
        # 单列一个字段让报告能说「这 N 行不生效」。静默失效是最坏结果。
        "allow_legacy": allow_legacy,
        # 独立复算的覆盖范围：报告照此印一行，别让「第二条读法」被读成全量独立。
        "coverage": coverage(),
    }


def group_rows(rows: Sequence[Mapping[str, object]]) -> List[dict]:
    """按 `(桶, 文件, 行)` 聚合审计明细：一行一条路径，`count` 记同路径的片段数。

    为什么聚合：一条 `tellraw` 里的三个组件碎片是**同一行**的三个片段（本图 2266 处
    落在 1761 行，504 行有多个片段）。报告里逐个片段列一遍，人看到的是「同一行刷了
    三遍」，反而看不出「这一行有 3 个地方要处理」。外置清单
    （`lists/residual-audit.txt`）仍按片段**逐条**列出 —— 它的用途是照着抄进白名单，
    聚合会把 `source_file|field_path|原文` 抄错。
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
