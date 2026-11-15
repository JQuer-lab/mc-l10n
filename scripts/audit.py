"""残留可见文本审计（B6 / R34 / R41）。

**独立于 `entries` 的第二条读档路径。** 它不复用 `detect` 的条目流水线、也不看
`cmdkit` 的 `collected` 判据 —— 只看「这段文字在不在文本载体上、形状像不像要翻的
英文」，然后把结论拿回 `entries.json` 核对。这样才兜得住**整段没建条目**（I-13 那类
漏扫）与**有条目但始终没写回**（漏写）：直接复用提取层，等于让漏扫点一起漏。

四个桶（顺序即报告顺序）：

* **A 漏扫** —— 源里有可见英文，`entries.json` 里根本没有对应条目（R34 / R41 真缺陷）；
* **B 漏写** —— 有条目但状态不是 `written`（`todo` / 拒收 / 失败态 / `written_noop` 等）；
* **C 白名单** —— `lists/audit_allow.txt` 人工放行（`路径|原文` 每行一条），只列不计；
* **D 已裁决** —— 有条目且 `status ∈ {kept, skipped, version_exempt, unsupported}`：
  规则或人工已判「不该翻」（专名耦合 / 原版闸门 / 无载体），列出来供复核、不计入。

`audit_residual = A + B` 单独成一个计数键，**不并进 `should_translate`**：B 里绝大多数
条目本来就已在 `still_english` / `missing` 里统计过，相加会重复计数。R41 要的是
「不得只告警」—— 这一项非 0 直接让全量段不达标，效果相同而数字不虚高。

判据链全部复用既有函数（I8，不另立第二套口径）：

    looks_text → auto_skip → keep_shape → protect → is_decoration → is_fixed_slot
    → classify.visible_english（≥2 个 ASCII 单词且不含 CJK）

最后一条是 B6 唯一的**新增**门限，刻意又窄又硬：单个英文词（`Iskerside` / `CXXIV`）
放给人工 —— 那是最难自动裁决的一档，宽判据只会把它淹成噪音。

自测：`python scripts/audit.py`，全过打印 `PASS audit` 并以 0 退出。
"""

from __future__ import annotations

import gzip
import json
import pathlib
import re
import sys
import tempfile
from typing import Dict, Iterable, Iterator, List, Mapping, Sequence, Tuple

import classify
import cmdkit
import nbt
import packs
import prefilter
import region
import registry
import sources

#: 文本载体的**末段键名**白名单（B6 §7.1 的那张表；键名已剥命名空间与数组下标）。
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
    }
)

#: `Name` 单用太宽（`Data.Version.Name` 是版本号、`Objectives.*.Name` 是内部标识），
#: 只在「显示名语境」里才算文本载体。
_NAME_HINTS = frozenset({"display", "text_display", "item", "inventory", "Items", "components"})

#: 人工白名单文件名（`<path>|<原文>`，每行一条；`#` 开头为注释）。
ALLOW_NAME = "audit_allow.txt"

#: A / B 两个桶计入 `audit_residual`；`decided` 是已裁决状态（不计入）。
DECIDED_STATUSES = frozenset({"kept", "skipped", "version_exempt", "unsupported"})

#: 名字里带下标的末段（`messages[0]` → `messages`）。
_INDEX_TAIL = re.compile(r"(?:\[\d+\])+$")

#: 选择器 `@e[tag="x y"]` 里的引号串不是玩家可见文本，先整段抹掉再取引号串。
_SELECTOR = re.compile(r"@[A-Za-z_]+\[[^\]]*\]")

#: 机器标识类的键：值必须与命令/实体逐一对应，翻了这个命令就断（真图实证：
#: `summon … {Tags:["Grégoire"]}` 会被当成「漏扫」）。只收**确定不能翻**的几个，
#: 不做「像不像标识符」的猜测 —— 猜错会遮住真漏翻。
TECH_KEYS = frozenset(
    {
        "Tags", "tag", "Team", "team", "id", "uuid", "UUID", "Objective", "criteria", "trigger",
        "color", "font", "insertion", "rotation",
    }
)

_JSON_LEAD = ("[", "{")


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
    """I-04：审计侧的「显示位」判据 —— 与 `classify.is_display_slot()` 同口径。

    审计只有路径、没有 `loc.carrier`，故按路径末键判：命中文本键、且不在命令载体里。
    `Command` / `command` 排除是硬要求 —— 命令里 `name=` 与正文混排，放宽 `len<3`
    会把选择器参数与标识符一起放进审计结果。
    """
    return is_text_path(path) and last_key(path) not in ("Command", "command")


#: B6 / I-03b：未引用的 objective 显示名，`{(field_path, 原文)}`。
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

    I-04：`display` 由路径自己判（`is_display_path`），不设形参 —— 判据只取决于路径，
    多一个参数就多一处传错 / 忘传，而 `classify.dispatchable()` 走的是 `is_display_slot()`。
    两条链必须同结论，否则同一条在 scan 与审计侧会得出相反答案。
    """
    s = str(text or "").strip()
    if not s:
        return "skip:empty"
    if classify.is_blob(s):
        # I-03a：base64 载荷（盔甲架皮肤 `properties.value`）。`command_texts()` 会把
        # `value` 一并收进来，不拦就成 A 漏扫假缺陷。与 `dispatchable()` 同判据。
        return "skip:nontext"
    if not classify.looks_text(s, is_display_path(path)):
        return "skip:looks-text"
    if (
        _UNREFERENCED_DISPLAYS
        and last_key(path) == "DisplayName"
        and (path, s) in _UNREFERENCED_DISPLAYS
    ):
        # B6 / I-03b：没被 `setdisplay` / `objectives list` 引用的 objective 显示名，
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
        # I-03d：纯 `translate` 组件与 scan 侧同结论（可见文本由语言文件决定）。
        return registry.EXEMPT_KEYS["translate"]["why"]
    if not classify.visible_english(s):
        return "skip:one-word"
    return None


# --------------------------------------------------------------------------
# 引号串（`.mcfunction` / `Command` 的最薄扫描，不重建）
# --------------------------------------------------------------------------


def quoted_strings(text: str) -> Iterator[str]:
    """逐段产出引号串的**内容**（支持 `\\"` 转义与单双引号）。"""
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char not in "\"'":
            index += 1
            continue
        content, index = _read_quoted(text, index)
        yield content


def _read_quoted(text: str, index: int) -> Tuple[str, int]:
    """从 `index`（引号本身）读出一段引号串，返回 `(内容, 下一个下标)`。"""
    quote = text[index]
    cursor = index + 1
    buffer: List[str] = []
    while cursor < len(text):
        char = text[cursor]
        if char == "\\" and cursor + 1 < len(text):
            buffer.append(text[cursor + 1])
            cursor += 2
            continue
        if char == quote:
            return "".join(buffer), cursor + 1
        buffer.append(char)
        cursor += 1
    return "".join(buffer), cursor  # 未闭合：吃到行尾（行级体检另有专职判据）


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


def command_texts(line: str) -> List[str]:
    """一行命令里的可见文本（SNBT / JSON 结构里的**值**，不含键名与机器标识）。

    为什么不能「把引号串照单全收」：`{"text":"Oxidizing chamber"}` 里 `"text"` 也是
    引号串（键名）、`@e[tag="Secret Base"]` 里的引号串是**选择器参数**、
    `{Tags:["Grégoire"]}` 里的引号串是实体标签。所以这里按括号栈走一遍，并记住
    **引入每个容器的键**（SNBT 的键不带引号，必须按裸词 + 冒号识别）：

    * `{` 下「引号串 + 冒号」是键名 ⇒ 跳过，记成下一个值的键；
    * 键 ∈ `translate` / `LastOutput`（8.5）或 `TECH_KEYS`（机器标识）⇒ 值跳过；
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
                if holder not in ("translate", "LastOutput") and holder not in TECH_KEYS:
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
        if inner is None:
            # 结构开头但不是合法 JSON ⇒ 是 NBT 片段，不是可见文本
            return
        out.extend(text for text in inner if text.strip())
        return
    out.append(s)


# --------------------------------------------------------------------------
# 读档：NBT / 命令 / 数据包 JSON
# --------------------------------------------------------------------------


def _gunzip_if_needed(raw: bytes) -> bytes:
    """8.2：`.dat` / `level.dat` / `.nbt` 可能是 gzip（只认魔数，不猜）。"""
    return gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw


def _rows_of_string(path: str, value: str) -> Iterator[Tuple[str, str]]:
    """一个 NBT/JSON 字符串值产出的候选文本（`Command` 拆成命令里的引号串）。"""
    if not value.strip():
        return
    # 8.5：`LastOutput` 是命令输出快照，工具从不 patch（翻它等于伪造输出）——
    # 真图里它占 D 桶全部 40 条，留在名单里只会把真缺陷埋掉。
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

    只认 `data/` 下的 JSON（与 8.1 的 `json_string` 载体同界）：资源包 `assets/**.json`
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
        for entry in self.by_path.get((source_file, str(hit.get("field_path") or "")), ()):
            if _entry_has(entry, text):
                return entry
        candidates = self.by_text.get((source_file, text))
        return candidates[0] if candidates else None


def _entry_has(entry: Mapping[str, object], text: str) -> bool:
    original = str(entry.get("original") or "")
    if not original:
        return False
    if original == text or text in original:
        return True
    inner = component_texts(original)
    return bool(inner and text in inner)


def _bucket_of(entry: Mapping[str, object] | None) -> str | None:
    """`A` / `B` / `D`；`None` 表示「已写回，不用管」。"""
    if entry is None:
        return "A"
    status = str(entry.get("status") or "")
    if status == "written":
        return None
    if status in DECIDED_STATUSES:
        return "D"
    return "B"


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
        lines = path.read_text(encoding="utf-8").splitlines()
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
    if not allowed:
        return False
    text = str(hit.get("text") or "").strip()
    return (
        (str(hit.get("source_file") or ""), text) in allowed
        or (str(hit.get("field_path") or ""), text) in allowed
    )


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

    `counts`：`{"A","B","C","D","residual"}`；`rows` 已按 A → B → D → C 排序。
    只读：不改 `entries.json`、不写源文件（`lists/audit_allow.txt` 是人写的输入）。
    """
    try:
        source_list = list(sources.iter_sources(root))
    except sources.SourcesError as exc:
        raise AuditError(str(exc)) from exc
    index = Index(payload)
    allowed = load_allow(out_dir)
    # B6：每次入口都重设，避免上一次审计的名单残留（`out_dir` 换了图也不会串）。
    set_unreferenced_displays(load_unreferenced(out_dir))
    counts = {"A": 0, "B": 0, "C": 0, "D": 0}
    rows: List[dict] = []
    for hit in iter_hits(source_list):
        if judge(str(hit["text"]), str(hit["field_path"])) is not None:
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
    rows.sort(key=lambda row: ("ABDC".index(str(row["bucket"])), str(row["source_file"]), str(row["field_path"])))
    counts["residual"] = counts["A"] + counts["B"]
    return {"rows": rows, "counts": counts, "lang": lang_summary(source_list)}


def row_line(row: Mapping[str, object]) -> str:
    """`lists/residual-audit.txt` 与报告内联共用的一行（逐字节相同）。"""
    status = str(row.get("status") or "")
    tail = f" [{status}]" if status else ""
    return (
        f"- [{row.get('bucket')}]{tail} `{row.get('source_file')}` · "
        f"{row.get('field_path')} · {str(row.get('text') or '')[:120]!r}"
        f"（{row.get('carrier')}）"
    )


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------

_CASES: List = []
_FIXTURES: object | None = None


def _fixtures():
    """惰性导入 `fixtures.py`（自测专用，生产路径永不调用）。路径只认环境变量。"""
    import os  # noqa: PLC0415 - 只在自测分支里用

    global _FIXTURES
    if _FIXTURES is None:
        raw = os.environ.get("MC_L10N_TESTS")
        if not raw:
            raise RuntimeError(
                "跑自测需要先设 MC_L10N_TESTS=<测试目录>（里面要有 fixtures.py）。"
                "生产路径不需要它；这只是开发期跑自测用的。"
            )
        tests_dir = pathlib.Path(raw).expanduser()
        if not (tests_dir / "fixtures.py").is_file():
            raise RuntimeError(f"MC_L10N_TESTS={tests_dir} 下没有 fixtures.py")
        if str(tests_dir) not in sys.path:
            sys.path.insert(0, str(tests_dir))
        import fixtures as module  # noqa: PLC0415 - 故意延迟到自测

        _FIXTURES = module
    return _FIXTURES


def _case(fn):
    _CASES.append(fn)
    return fn


@_case
def case_b6_shape_examples_not_flagged() -> None:
    """`Iskerside` / `YouTube.com` / `CXXIV` / `----====----` 四例**不得**进审计。"""
    for text in ("Iskerside", "YouTube.com", "CXXIV", "----====----"):
        assert judge(text, "block_entities[0].front_text.messages[0]") is not None, (
            f"{text!r} 不该被判为「该翻」"
        )
    # 正例：真正的英文句子必须被判为该翻
    assert judge("Oxidizing chamber", "line[3]") is None, "英文句子必须进审计"
    assert judge("Cooking Pot", "line[4]") is None, "两词短语必须进审计"


@_case
def case_i04_display_short_text_not_skipped() -> None:
    """I-04：显示位上的短词 / 点缩写 / 尾部省略号不再被判「不像文本」。

    注意审计侧的可观测差异只到 `looks-text` 这一层：单词残留随后还会被 B6 的
    「≥2 个 ASCII 单词」门限单独拦（`skip:one-word`，交给人工）。所以这里同时钉住
    「不再 skip:looks-text」与「命令键位仍 skip:looks-text」两个方向 —— 前者是 I-04
    修的点，后者是没被放宽的点。
    """
    board = "block_entities[0].front_text.messages[0]"
    command = "block_entities[0].Command"
    assert is_display_path(board), "告示牌 messages 是显示位"
    assert not is_display_path(command), "Command 不是显示位"
    assert not is_display_path("line[3]"), "mcfunction 行不是显示位"
    # 短词：显示位过 looks-text（再被 B6 单词门限拦），命令键位仍是标识符
    assert judge("to", board) == "skip:one-word", "显示位短词不该停在 looks-text"
    assert judge("to", command) == "skip:looks-text", "命令里的 to 仍是标识符"
    # 点缩写 / 尾部省略号：形态修正在两种键位都生效（不再走 looks-text）
    for prose in ("R.I.P", "anymore..."):
        for path in (board, command):
            assert judge(prose, path) == "skip:one-word", (
                f"{prose!r} 在 {path} 不该被判 look-text"
            )
    # 收紧面不动：标识符形状在显示位仍不是文本
    assert judge("my_ident", board) == "skip:looks-text", "显示位上的标识符仍不翻"
    assert judge("minecraft:villager", board) == "skip:looks-text", "带冒号的 ID 仍不翻"


@_case
def case_i03_blob_and_translate_only_not_audited() -> None:
    """I-03a / I-03d：编码载荷与纯 `translate` 组件都不得进审计结果。

    这两类是「A 漏扫」的假缺陷来源：`command_texts()` 会把盔甲架 `properties.value`
    （base64 皮肤）与组件字面量一并收进来，不过滤就会报成「该翻未翻」。
    """
    skin = (
        "eyJ0ZXh0dXJlcyI6eyJTS0lOIjp7InVybCI6Imh0dHA6Ly90ZXh0dXJlcy5taW5lY3JhZnQubmV0"
        "L3RleHR1cmUvYWJjZGVmIn19fQ=="
    )
    assert judge(skin, "block_entities[0].nbt.Properties.value") == "skip:nontext", (
        "base64 皮肤值必须跳过（与 scan 侧同判据）"
    )
    assert judge('{"italic":false,"translate":"tool.x"}', "block_entities[0].Command") == (
        "exempt:translate"
    ), "纯 translate 组件必须跳过"
    # 反面：带 text 的组件仍要进审计（那不是纯 translate）
    assert judge('{"text":"Fishing Net"}', "block_entities[0].Command") is None, (
        "带 text 的组件仍该翻"
    )


@_case
def case_i03b_unreferenced_display_not_audited() -> None:
    """B6 / I-03b：没被引用的 objective 显示名不进审计（否则必然报成漏扫）。

    名单按 `(field_path, 原文)` 匹配：同一段文字出现在别处（告示牌 / 命令）仍然要审，
    只有 `manifest.scoreboard.unreferenced_displays` 里那几条才豁免。
    """
    path = "data.Objectives[0].DisplayName"
    set_unreferenced_displays([{"field_path": path, "text": "Arena 2 Attempts"}])
    try:
        assert judge("Arena 2 Attempts", path) == "scoreboard:unreferenced", (
            "名单内的显示名必须跳过"
        )
        assert judge("Arena 2 Attempts", "data.Objectives[1].DisplayName") is None, (
            "同一段文字换个 path 仍要审（名单按路径匹配，不按文本）"
        )
        assert judge("Arena 2 Attempts", "block_entities[0].front_text.messages[0]") is None, (
            "同一段文字出现在告示牌上仍然要审"
        )
        assert judge("Side Objective", path) is None, "不在名单里的显示名照常审"
    finally:
        set_unreferenced_displays([])
    assert judge("Arena 2 Attempts", path) is None, "清空名单后不得残留豁免"


@_case
def case_b6_key_whitelist() -> None:
    """键名白名单：`messages` / `Command` / `lore` 收；`DataVersion` / `Name` 不收。"""
    assert is_text_path("block_entities[0].front_text.messages[2]"), "messages 是文本载体"
    assert is_text_path("block_entities[1].Command"), "Command 是文本载体"
    assert is_text_path("Items[0].components.minecraft:lore[1]"), "lore 剥命名空间后要认"
    assert is_text_path("display.Name"), "display.Name 是显示名"
    assert not is_text_path("Data.Version.Name"), "Version.Name 是版本号"
    assert not is_text_path("Data.GameRules.doDaylightCycle"), "GameRules 不是文本载体"


@_case
def case_b6_command_texts_extracts_inner_text() -> None:
    """命令里的可见文本：组件取内层 `text`，选择器参数不算，裸词不算。"""
    got = command_texts('tellraw @a ["",{"text":"Oxidizing chamber"}]')
    assert got == ["Oxidizing chamber"], f"组件组件取内层: {got}"
    got = command_texts('execute if entity @e[tag="Secret Base"] run say hi')
    assert "Secret Base" not in got, f"选择器参数不得当文本: {got}"
    got = command_texts('tellraw @a {"translate":"item.foo"}')
    assert got == [], f"translate 键不得当字面量: {got}"
    # 机器标识（真图实证：`summon … {Tags:["Grégoire"]}`）不得当文本
    got = command_texts('summon villager ~ ~ ~ {Tags:["Grégoire"]}')
    assert got == [], f"Tags 是机器标识、不得当文本: {got}"
    # 已知边界：**裸位置参数**（`say Hello`、`title @p title Victory`）不在本函数范围内
    # —— 那是 cmdkit 的 A.3 位置参数路径，审计只扫引号串；这类漏扫由 B 桶兜。
    assert command_texts("say Hello brave adventurer") == [], "裸位置参数不在此层扫描"


def _prepare(tmpdir: str) -> Tuple[pathlib.Path, str, pathlib.Path, dict]:
    """world 夹具 → scan → 返回 `(world, work, out_dir, payload)`。"""
    import entries  # noqa: PLC0415 - 自测专用
    import scan  # noqa: PLC0415

    fx = _fixtures()
    world = fx.make_world(pathlib.Path(tmpdir) / "in")
    work = str(pathlib.Path(tmpdir) / "work")
    scan.run(str(world), work=work)
    out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
    return world, work, out_dir, entries.load(out_dir / "entries.json")


@_case
def case_b6_missing_entry_is_bucket_a() -> None:
    """删掉那条条目 ⇒ A 桶 +1（「整段没建条目」的漏扫必须被看见）。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, payload = _prepare(tmpdir)
        target = "The gate is sealed"
        before = audit(str(world), payload, out_dir)["counts"]
        assert before["A"] == 0, f"干净夹具不该有漏扫: {before}"

        payload["entries"] = [
            entry
            for entry in payload["entries"]
            if str(entry.get("original") or "") != target
        ]
        after = audit(str(world), payload, out_dir)
        assert after["counts"]["A"] == 1, f"应有 1 条漏扫: {after['counts']}"
        row = next(item for item in after["rows"] if item["text"] == target)
        assert row["bucket"] == "A" and row["field_path"] == "line[2]", row
        assert row["carrier"] == "command", row
        # 夹具是 scan-only（全部 todo）⇒ B 桶本来就有内容；A + B 才是 `audit_residual`
        assert after["counts"]["residual"] == after["counts"]["A"] + after["counts"]["B"], (
            after["counts"]
        )


@_case
def case_b6_unwritten_entry_is_bucket_b() -> None:
    """有条目但状态 `todo` ⇒ B 桶 +1（漏写）；其余条目置已写回，隔离出这一条。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, payload = _prepare(tmpdir)
        target = "The gate is sealed"
        for entry in payload["entries"]:
            if str(entry.get("original") or "") == target:
                entry["status"] = "todo"
                entry["translation"] = None
            else:
                entry["status"] = "written"
        result = audit(str(world), payload, out_dir)
        assert result["counts"]["A"] == 0, result["counts"]
        assert result["counts"]["B"] == 1, f"应有 1 条漏写: {result['counts']}"
        assert result["counts"]["residual"] == 1, result["counts"]
        row = next(item for item in result["rows"] if item["text"] == target)
        assert row["bucket"] == "B" and row["status"] == "todo", row


@_case
def case_b6_allowlist_suppresses() -> None:
    """`lists/audit_allow.txt` 命中 ⇒ C 桶、A 桶与 `audit_residual` 都不增。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, payload = _prepare(tmpdir)
        target = "The gate is sealed"
        payload["entries"] = [
            entry
            for entry in payload["entries"]
            if str(entry.get("original") or "") != target
        ]
        before = audit(str(world), payload, out_dir)["counts"]
        assert before["A"] == 1, before

        allow_path = out_dir / "lists" / ALLOW_NAME
        allow_path.parent.mkdir(parents=True, exist_ok=True)
        allow_path.write_text(f"line[2]|{target}\n", encoding="utf-8")
        allowed = audit(str(world), payload, out_dir)
        assert allowed["counts"]["A"] == 0, f"白名单命中后 A 必须归零: {allowed['counts']}"
        assert allowed["counts"]["C"] == 1, f"应进白名单桶: {allowed['counts']}"
        assert allowed["counts"]["residual"] == before["residual"] - 1, allowed["counts"]


@_case
def case_b6_lang_summary_counts_keys() -> None:
    """语言文件只报键数（缺键 / 值仍英文），不逐条列。"""
    import apply as apply_mod  # noqa: PLC0415 - 自测专用
    import entries  # noqa: PLC0415

    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, payload = _prepare(tmpdir)
        for entry in payload["entries"]:
            if entry.get("status") != "todo" or not str(entry.get("original") or ""):
                continue
            entry["translation"] = ["中" + str(entry["original"])]
            entry["status"] = "accepted"
        entries.save(out_dir / "entries.json", payload)
        written = apply_mod.run(str(world), work=work)
        assert written["ok"], f"夹具写回必须成功: {written['messages']}"

        summary = audit(str(world), entries.load(out_dir / "entries.json"), out_dir)["lang"]
        assert summary["files"] >= 1, f"应至少读到一对 en/zh: {summary}"
        assert summary["keys"] >= summary["missing"], summary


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
    print("PASS audit")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
