"""`Entry` schema、身份生成与产物读写（规格 4.2 / 4.3 / 4.7 / 8.6）。

本模块是**身份与序列化口径的唯一实现处**（I8）：

* `canon()` —— 全项目唯一序列化口径（4.7 MUST）：`json.dumps(obj, ensure_ascii=False,
  sort_keys=True, separators=(',',':')).encode('utf-8')`。`uid` / `group_id` /
  `registry_hash` / `cache_key` / `group_cache_key` 全部走它，不得用默认 `json.dumps`。
* `make_uid()` —— 4.2 唯一公式 `sha256(canon([source_file, stable_key, slot]))[:16]`。
  `group_id` / `ref` / `original` / `translation` **都不是**输入（无循环定义）；
  `loc = null` 分支同样走这一条公式。
* `make_group_id()` —— 4.3 组类型表四类（`face` / `book` / `line` / `single`），
  不由 `uid` 派生，也不接受其它凑组条件。
* `stable_key()` —— 4.7 五档稳定键，任何一档都不含可变 `[n]` 下标；与 8.6 重扫搬运
  的对齐键同源、只一份实现。`line_key` / `cmd_*` / `loc = null` 三档的行身份依赖
  `detect` 现算的 `pattern_key` / `hit_no`，缺参直接抛错（不静默退化）。
  **D31**：`nbt_path` / `json_string` 且 `block_pos = null` 的分档为
  `[source_file, chunk, 剥掉 [n] 的 field_path, slot]`；`chunk` 是稳定区块坐标
  （与 `block_pos` 分档同源，非 `.mca` 载体取 `None`），不是可变下标。
* `stable_key_str()` / `new_payload()` / `record()` / `append()` —— D17：稳定键
  **落盘**为 `entries.json` 顶层 `stable_keys`（`uid → 序列化串`），不进 `Entry`、
  不动 `field_path` / `hints`；从磁盘读回即可复原行身份。
* `check_group_collision()` —— D20：`book` / 无坐标 `face` 的 `group_id` 去 `slot`
  后的撞组拦截清单，供 `scan` 置 `unsupported` + 写 `manifest.scan_failures`。
* `cache_key()` / `group_cache_key()` —— 4.7 缓存键口径。
* `is_face_entry()` —— 4.3 组类型判据的唯一实现（6.4 V1 与 D11 共用）。
* `carry()` —— 8.6 重扫搬运，按 `(source_file, stable_key, ref)` 三元组对齐；
  旧侧稳定键**只从旧 payload 的 `stable_keys` 取**，不重算、不按数组下标对齐；
  命中带译文即归一为 `translated` + `why = null`（D19）。

自测：`python scripts/entries.py`，全过打印 `PASS entries` 并以 0 退出。
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
import sys
import tempfile
from typing import Dict, Iterable, List, Mapping, Sequence

import layout

#: 短哈希长度（4.2 / 4.3 / 4.7 三处均为 16 位十六进制）。
HASH_LEN = 16

#: 4.4 的 `status` 封闭枚举。
#:
#: T02 增补两个（issue 13）：
#: * `written_noop` —— 写回层**内容未变**（译文与原文逐字相同，源文件零字节变更）。
#:   与 `written`（真实字节变更）分账，`stats.write.written` 才是干净的覆盖率轴。
#: * `idle_pending` —— 空转里 (c) 档「待人工裁决」。**不是失败态**：不进五类失败计数、
#:   不进 `FAILED_STATUSES`，只作为 R35 那个独立验收门的输入。它**可以重放**（I-09）：
#:   重翻一遍是唯一能自动收敛的处置。
STATUSES: tuple = (
    "todo",
    "translated",
    "accepted",
    "kept",
    "skipped",
    "unsupported",
    "rejected",
    "translate_failed",
    "ref_mismatch",
    "syntax_bad",
    "capacity_rejected",
    "written",
    "written_noop",
    "idle_pending",
    "version_exempt",
)

#: 4.5 的 `loc.type` 封闭枚举。
LOC_TYPES: tuple = (
    "nbt_path",
    "lang_key",
    "cmd_component",
    "cmd_snbt",
    "line_key",
    "json_string",
)

#: 4.3 组类型封闭枚举（`Entry` 不存组类型字段，D.5 #2）。
GROUP_TYPES: tuple = ("face", "book", "line", "single")

#: 3.6 `--only` 的重放集合按 4.4 分态处置表分两档（起始阶段不同）。
#: D37：`todo` 也归「起始 `translate`」——一次在冒烟阶段就早退的 `run --only` 会把条目
#: 留在 `todo`（`cli` 在进流水线**之前**就做好了重置），此前它不在集合内 ⇒ 永久卡死。
#: 对 `todo` 的重置（清 `translation` / `why` → `todo`）是**等价 no-op**，不改状态机。
REPLAY_FROM_TRANSLATE: tuple = (
    "rejected",
    "capacity_rejected",
    "translate_failed",
    "todo",
    "idle_pending",
)
REPLAY_FROM_WRITE: tuple = ("syntax_bad",)
#: T02：`written_noop` **故意不收录** —— 它已经走完 `write`（源文件零字节变更），
#: 进重放集合会让 `run --only` 重写已 noop 的条目。
#:
#: I-09 改口：`idle_pending` **收录**（V5 (c) 档「待人工裁决」）。原来写的是「故意不收录，
#: 要重翻请走 `--retry-rejected`」—— 而它同时也不在 `RETRY_REJECTED_STATUSES` 里，
#: 两条路都是死路：真图 12 条既清不掉也重放不了，R35 永远不达标。它不是「已完成」，
#: 只是「没得出结论」，重放（重翻一遍）正是唯一能自动收敛的处置。
REPLAY_STATUSES: tuple = REPLAY_FROM_TRANSLATE + REPLAY_FROM_WRITE

#: 4.2 的字段顺序；`save()` 按此顺序输出，便于人工比对。
FIELD_ORDER: tuple = (
    "uid",
    "group_id",
    "slot",
    "source_file",
    "chunk",
    "block_pos",
    "field_path",
    "loc",
    "ref",
    "original",
    "original_component",
    "parts",
    "translation",
    "hints",
    "conf",
    "status",
    "why",
)

#: 4.2 必填字段。
REQUIRED_FIELDS: tuple = (
    "uid",
    "group_id",
    "slot",
    "source_file",
    "loc",
    "ref",
    "original",
    "parts",
    "translation",
    "hints",
    "status",
)

#: A.5 的 `hints.width` 允许取值：A.5 键或 `"none"`。
WIDTH_VALUES: frozenset = frozenset(layout.LIMITS) | {"none"}

#: B1-2：`conf` 的封闭枚举 —— 这一条译文有多可信。
#: `high` = 正常派发；`low` = 判据拿不准（人名 / 未知专名 / 短标签歧义），
#: **不派发、不写回、单列给人看**。缺省 `high`（老条目与未标记条目照常走）。
CONF_VALUES: tuple = ("high", "low")

#: B1-2：`entries.json` 的顶层 schema 版本。`2` 比 `1` 多一个可选字段 `conf`；
#: 按既定政策**不做向下兼容** —— 读旧文件直接报「重跑 scan」，不猜 `conf`。
SCHEMA_VERSION = 2

#: 4.3 组类型判据（6.4 / D11 唯一依据）。
_FACE_PATH = re.compile(r"(?:^|\.)(?:front_text|back_text)\.messages\[\d+\]$")
_INDEX = re.compile(r"\[\d+\]")
_TRAILING_INDEX = re.compile(r"\[\d+\]$")
#: `book` 组成员判据：路径末尾落在 `pages[n]`（A.4 数组文本键）。
_PAGES = re.compile(r"(?:^|\.)pages\[\d+\]$")
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

#: 8.6 对齐键用的三元组元素个数。
ALIGN_FIELDS = ("source_file", "stable_key", "ref")


class EntriesError(Exception):
    """条目结构或调用参数错误。"""


class SchemaError(EntriesError):
    """`entries.json` IO schema 自检不过（6.4 `rule=SCHEMA`）。"""

    def __init__(self, detail: str = "", rule: str = "SCHEMA") -> None:
        self.rule = rule
        self.detail = detail
        super().__init__(f"[{rule}] {detail}")


# --------------------------------------------------------------------------
# 序列化口径（唯一实现）
# --------------------------------------------------------------------------


def canon(obj: object) -> bytes:
    """4.7 MUST 序列化口径；全项目只此一份。"""
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _digest(payload: object) -> str:
    return hashlib.sha256(canon(payload)).hexdigest()


def _short(payload: object) -> str:
    return _digest(payload)[:HASH_LEN]


def strip_indices(path: str) -> str:
    """把 `a[3].b[12]` 归一为 `a.b`（4.7：稳定键不得含可变下标）。"""
    return _INDEX.sub("", path or "")


def parent_path(path: str | None) -> str:
    """去掉末尾下标后的父路径串（4.3 `face` 退化分支 / `book` 稳定前缀）。"""
    if not path:
        return ""
    return strip_indices(_TRAILING_INDEX.sub("", str(path)))


def stem_path(field_path: str | None) -> str:
    """稳定键的**路径词干**：只去掉**末尾**的 `[n]`，其余下标原样保留。

    ## 为什么不能剥掉全部下标（`strip_indices()`）

    `uid = sha256([source_file, stable_key, slot])`。而「同一个容器里有两个及以上结构相同
    的对象」在真存档里极其常见：箱子 `Items[0]` / `Items[1]`、实体列表 `Entities[0]` /
    `Entities[1]`、复合组件的 `extra[0]` / `extra[1]`。把下标全剥掉之后这些路径逐字相同，
    `slot` 又往往都是 0 ⇒ `uid` 撞车 ⇒ `validate_schema` 抛 `uid 重复` ⇒ **整盘 `scan`
    中止、一个条目都产不出**。

    真图 Timeless（26.1.2 / DataVersion 4790）实测：`region/r.0.-2.mca` 一个文件
    558 处重复 / 159 个重复 uid，最严重的一条 uid 出现 25 次；
    `entities/r.1.-2.mca` 的 `Entities[0].CustomName.extra[0].text` 与
    `Entities[1].CustomName.extra[0].text` 也撞在一起。

    ## 为什么只去末尾下标

    末尾那个下标是被我们**改写**的可变位置（成书 `pages[N]` 是页序号，翻页/插溢出页都会
    变），它进键会让「页数一变 uid 就变」。去掉它，保住的是「容器内第几格」这一层身份 ——
    恰好就是同一容器多对象之间唯一不同的那一层。

    ## 代价（已写进 `SKILL.md` 的「已知限制」）

    物品在容器内换格会换 `uid`，已译内容需重放。「挪格后复用译文」与「同容器多对象必须
    可区分」在数学上不可兼得；取后者，因为前者只是省钱，后者不满足就根本跑不出条目。
    """
    if not field_path:
        return ""
    return _TRAILING_INDEX.sub("", str(field_path))


#: D39 时代的名字：`book` 载体当初是唯一需要「保住容器下标」的载体（`Items[0]` / `Items[1]`
#: 里两本书的第 0 页）。现在这条规则推广到了**全部** `nbt_path` / `json_string`（见
#: `stem_path()`），旧名字保留为别名，调用点与注释不必跟着改名。
_book_container_path = stem_path


def side_of(field_path: str | None) -> str | None:
    """从 `field_path` 取告示牌面的 `side`；非告示牌路径返回 None。"""
    if not field_path:
        return None
    if "front_text" in field_path:
        return "front_text"
    if "back_text" in field_path:
        return "back_text"
    return None


def is_face_entry(entry: Mapping[str, object]) -> bool:
    """4.3 组类型判据：`face` 组的唯一实现（6.4 V1 与 D11 共用）。"""
    loc = entry.get("loc")
    if not isinstance(loc, Mapping):
        return False
    if loc.get("type") != "nbt_path" or loc.get("carrier") != "sign":
        return False
    return _FACE_PATH.search(str(entry.get("field_path") or "")) is not None


# --------------------------------------------------------------------------
# 身份生成
# --------------------------------------------------------------------------


def make_uid(source_file: str, stable_key_value: Sequence[object], slot: int) -> str:
    """4.2 唯一 `uid` 公式：`sha256(canon([source_file, stable_key, slot]))[:16]`。"""
    if not isinstance(source_file, str) or not source_file:
        raise EntriesError("make_uid 需要非空 source_file")
    if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
        raise EntriesError("make_uid 需要非负整数 slot")
    if not isinstance(stable_key_value, (list, tuple)):
        raise EntriesError("make_uid 的 stable_key 必须是列表")
    return _short([source_file, list(stable_key_value), int(slot)])


def make_group_id(group_type: str, **kwargs: object) -> str:
    """4.3 组类型表四类的 `group_id` 生成；未知类型抛错。"""
    if group_type not in GROUP_TYPES:
        raise EntriesError(
            f"未知组类型 {group_type!r}；4.3 只允许 {list(GROUP_TYPES)}（不得另设凑组条件）"
        )
    source_file = _require(kwargs, "source_file")

    if group_type == "face":
        block_pos = kwargs.get("block_pos")
        if block_pos is not None:
            side = kwargs.get("side")
            if side not in ("front_text", "back_text"):
                raise EntriesError("face 组带 block_pos 时必须给 side = front_text / back_text")
            chunk = kwargs.get("chunk")
            return _short(
                [source_file, _as_list(chunk), list(block_pos), side]  # type: ignore[arg-type]
            )
        # block_pos = null：退化为「去掉所有 [n] 的 field_path 父路径」，**不含 slot**（D20）
        field_path = _require(kwargs, "field_path")
        return _short([source_file, parent_path(str(field_path))])

    if group_type == "book":
        # 4.3 / D20：`book` 组**不含 slot**，稳定前缀必须唯一标识一本书。
        #
        # **不要给它加指纹合组**（我试过、已撤销）：`book` 组的 `slot` 是**页序号**
        #（同一本书的 0/1/2），两本不同的书页序号都从 0 起，按指纹合组后 E3
        #「group_id 内 slot 重复」立刻抛错；若按 `single` 那样唯一化 slot，则真图 46 本书
        # 的 `uid` 会集体漂移、已译缓存全部落空（`detect.emit` 里那段长注释写的就是这个）。
        # P1-E 对书的正确收益是**页内文本**拿到指纹（供 `single` 路径聚类用），不是合组。
        return _short([source_file, _book_prefix(kwargs)])

    if group_type == "line":
        skeleton = _require(kwargs, "skeleton")
        hit_no = _require(kwargs, "hit_no")
        return _short([source_file, skeleton, int(hit_no)])  # type: ignore[arg-type]

    # single
    stable = _require(kwargs, "stable_key")
    slot = _require(kwargs, "slot")
    fingerprint = kwargs.get("fingerprint")
    if isinstance(fingerprint, str) and fingerprint:
        # P1-E：**同款物品共用一组** —— 组键只由「文件 + 指纹」决定，与 `stable_key` /
        # `slot` 无关。这正是本项的目的：模型一次看到「同一件物品在 N 个箱子里」的
        # 全部出现，译名才会一致（真图 6 条 `Научный труд` 是同一本村民卖的书）。
        #
        # 注意：同组多条的 `slot` 可能相同，`check_group_collision()` 会把它们判成撞车。
        # 所以 `_group_discriminator()` 对带指纹的条目改用**完整路径**做区分依据
        #（见该函数注释），两边必须配套改。
        return _short(["single_item", source_file, fingerprint])
    return _short(["single", source_file, list(stable), int(slot)])  # type: ignore[arg-type]


def _require(kwargs: Mapping[str, object], name: str) -> object:
    if name not in kwargs or kwargs[name] is None:
        raise EntriesError(f"生成 group_id 缺少参数 {name!r}")
    return kwargs[name]


def _as_list(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        return list(value)
    raise EntriesError(f"坐标必须是列表或 null，收到 {type(value).__name__}")


def _book_prefix(kwargs: Mapping[str, object]) -> object:
    """`book` 组的稳定前缀：`block_pos` > 实体 `id` > 去掉 `[n]` 的 `field_path`。

    D39：前缀必须能分开**同一容器里的多本书**（`Items[0]` / `Items[1]`、
    `Offers.Recipes[0]` / `Recipes[1]`）。只靠 `block_pos` 不够 —— 一个箱子 / 一只
    村民就是同一个 `block_pos`，两本的第 0 页会落进同一个 `group_id`，随后被
    `scan._apply_group_collisions()` **静默标成 `unsupported`**（比崩更糟）。
    故 `block_pos` 分支与退化分支都追加 `_book_container_path()`：它只去掉末尾页下标，
    同一本书的多页仍同组（D20「去 slot」语义不变）。
    """
    block_pos = kwargs.get("block_pos")
    if block_pos is not None:
        return [
            "block_pos",
            *list(block_pos),  # type: ignore[arg-type]
            _book_container_path(kwargs.get("field_path")),  # type: ignore[arg-type]
        ]
    entity_id = kwargs.get("entity_id")
    if entity_id:
        return ["entity", str(entity_id)]
    field_path = kwargs.get("field_path")
    if field_path:
        return ["field_path", _book_container_path(str(field_path))]
    raise EntriesError("book 组缺少稳定前缀（block_pos / entity_id / field_path 三选一）")


def stable_key(
    entry: Mapping[str, object],
    pattern_key: str | None = None,
    hit_no: int | None = None,
) -> List[object]:
    """4.7 五档稳定键。

    `line_key` / `cmd_component` / `cmd_snbt` 与 `loc = null` 三档取「行身份」，
    必须由 `detect` 现算的 `pattern_key`（行骨架哈希）与 `hit_no`（该骨架第几次
    出现）传入；缺参 ⇒ 抛 `EntriesError`，**不得静默退化为含 `field_path` 的猜测键**
    （4.7「行身份」/ D17）。这两个值本身按 4.2 不持久化 —— 持久化的是算好的
    `stable_key` 序列化串（见 `stable_key_str` / `record`）。

    路径词干（`nbt_path` / `json_string`）取 `stem_path()`：**只去末尾** `[n]`，保留
    容器下标。它不是「不变」的（物品挪格会变），但这是必须的取舍 —— 剥光下标会让
    「同容器多对象」的路径失去区分度 ⇒ `uid` 撞车 ⇒ 整盘 `scan` 中止。详见
    `stem_path()`。

    **D31**：`nbt_path` / `json_string` 且 `block_pos = null` 的分档为
    `[source_file, chunk, 路径词干, slot]`。`chunk` 是区块坐标（不是可变下标，与
    `block_pos` 分档同源），用于分开**同一 `.mca` 内不同 chunk**、但路径词干与 `slot`
    都相同的实体条目（真图 `Entities[0].CustomName` 在多个 chunk 各出现一次）。
    非 `.mca` 载体 `chunk = null`，仍是确定值。
    `uid` 公式不变（4.2 / I8）：仍只有 `sha256([source_file, stable_key, slot])[:16]`
    一条，本函数只是让 `stable_key` 的分档输入多一个稳定字段。
    """
    source_file = str(entry.get("source_file") or "")
    slot = entry.get("slot")
    if not isinstance(slot, int):
        raise EntriesError("stable_key 需要整数 slot")
    loc = entry.get("loc")
    field_path = entry.get("field_path")

    if loc is None:
        if pattern_key is None or hit_no is None:
            raise EntriesError(
                "loc = null 的稳定键取 [source_file, pattern_key, hit_no, slot]，"
                "必须由 detect 传入 pattern_key 与 hit_no（4.7 / D17）"
            )
        return [source_file, str(pattern_key), int(hit_no), slot]

    if not isinstance(loc, Mapping):
        raise EntriesError("loc 必须是对象或 null")
    loc_type = loc.get("type")
    if loc_type not in LOC_TYPES:
        raise EntriesError(f"未知 loc.type {loc_type!r}")

    if loc_type in ("nbt_path", "json_string"):
        # 路径词干一律走 `stem_path()`（只去末尾下标），**不再按 carrier 分流**：
        # 全剥下标会让「同容器多对象」的 uid 撞车、整盘中止（真图 Timeless 实测
        # 558 处重复），见 `stem_path()` 的注释。唯一的例外是告示牌面 —— 它的身份就是
        # `front_text` / `back_text` **两面**，行号由 `slot` 承载，真图 2208 条告示牌的
        # uid 必须逐条不变。
        block_pos = entry.get("block_pos")
        if block_pos is not None:
            chunk = entry.get("chunk")
            side = side_of(str(field_path) if field_path else None)
            stem = side if side is not None else stem_path(field_path)  # type: ignore[arg-type]
            position = [stem, slot]
            return [_as_list(chunk), list(block_pos), *position]  # type: ignore[arg-type]
        # D31：区块坐标入键，分开同一 `.mca` 内不同 chunk 的同结构实体。
        # `chunk` 是稳定坐标，不是可变 `[n]` 下标；非 `.mca` 载体取 null。
        return [source_file, _as_list(entry.get("chunk")), stem_path(field_path), slot]  # type: ignore[arg-type]

    if loc_type == "lang_key":
        return [source_file, field_path or ""]

    # line_key / cmd_component / cmd_snbt：行身份 = 行骨架哈希.hit_no#slot（4.5）
    if pattern_key is None or hit_no is None:
        raise EntriesError(
            f"{loc_type} 条目的行身份只能由 detect 现算，"
            "必须传入 pattern_key（行骨架哈希）与 hit_no（4.5 / 4.7）"
        )
    return [source_file, f"{pattern_key}.{int(hit_no)}#{slot}"]


def stable_key_str(key: Sequence[object]) -> str:
    """4.7 / D17：`stable_key` 的序列化文本。

    单行、无 Tab / 换行，可安全作为 `overrides.tsv` 的列值；与 `canon()` 同口径
    （`ensure_ascii=False, sort_keys=True, separators=(',',':')`），全项目只此一份。
    """
    if not isinstance(key, (list, tuple)):
        raise EntriesError("stable_key_str 需要列表")
    return canon(list(key)).decode("utf-8")


def new_payload() -> dict:
    """4.1 合法最小实例：`{"schema": 2, "entries": [], "stable_keys": {}}`。"""
    return {"schema": SCHEMA_VERSION, "entries": [], "stable_keys": {}}


def conf_of(entry: Mapping[str, object]) -> str:
    """B1-2：该条的置信档，返回 `"high"` / `"low"`（缺省 `high`）。

    唯一实现（I8）：`translate` 的候选集合、`apply` 的写回集合、`report` 的审计口径
    都调这里，三处不各写一份判定。大小写与空白宽松：`"LOW"` / `" low "` 都算 low。
    """
    return "low" if str(entry.get("conf") or "").strip().lower() == "low" else "high"


def record(
    payload: dict,
    entry: Mapping[str, object],
    pattern_key: str | None = None,
    hit_no: int | None = None,
) -> str:
    """D17：把该条算好的稳定键写入顶层 `stable_keys[uid]`，返回序列化串。

    由 `scan` 在**建条目时立即调用**，不得延后到 `check` / `write` 补算（6.1 MUST）。
    """
    uid = entry.get("uid")
    if not isinstance(uid, str) or not uid:
        raise EntriesError("record 需要已带非空 uid 的条目")
    key_str = stable_key_str(stable_key(entry, pattern_key=pattern_key, hit_no=hit_no))
    stable_keys = payload.setdefault("stable_keys", {})
    if not isinstance(stable_keys, dict):
        raise EntriesError("payload['stable_keys'] 必须是字典")
    stable_keys[uid] = key_str
    return key_str


def append(
    payload: dict,
    entry: Mapping[str, object],
    pattern_key: str | None = None,
    hit_no: int | None = None,
) -> Mapping[str, object]:
    """把一条已构造好的 `Entry` 追加进 payload 并登记稳定键（`scan` 的唯一入口）。"""
    entries_list = payload.setdefault("entries", [])
    if not isinstance(entries_list, list):
        raise EntriesError("payload['entries'] 必须是数组")
    entries_list.append(entry)
    record(payload, entry, pattern_key=pattern_key, hit_no=hit_no)
    return entry


def _group_discriminator(entry: Mapping[str, object]) -> str:
    """4.3：组内成员的区分依据（`face` 按 `block_pos` + `side`，`book` 按稳定前缀）。

    P1-E 追加第三档：带 `hints.item_fingerprint` 的条目按**完整路径 + 位置**区分。
    它们会因「同款物品共组」而落进同一个 `group_id`（组键只由指纹决定），而组内多条的
    `slot` 常常相同 —— 不换区分依据就会被 `check_group_collision()` 误判成撞车、
    整组静默标成 `unsupported`。用完整 `field_path`（含 `[n]` 下标）+ 位置，同组内必然
    互不相同，撞车判据仍能抓住**真的**撞车（同一处被两条不同条目占用）。
    """
    field_path = str(entry.get("field_path") or "")
    block_pos = entry.get("block_pos")
    hints = entry.get("hints")
    if isinstance(hints, Mapping) and hints.get("item_fingerprint"):
        return stable_key_str(
            [
                "item",
                field_path,
                list(entry.get("chunk") or []),
                list(block_pos) if block_pos is not None else [],
            ]
        )
    if is_face_entry(entry):
        if block_pos is not None:
            return stable_key_str(["block_pos", list(block_pos), side_of(field_path)])
        return stable_key_str(["path", parent_path(field_path)])
    if _PAGES.search(field_path):
        if block_pos is not None:
            return stable_key_str(["block_pos", list(block_pos)])
        return stable_key_str(["path", parent_path(field_path)])
    return ""


def check_group_collision(entries_of_payload: Iterable[Mapping[str, object]]) -> List[dict]:
    """D20：`book` / 无坐标 `face` 去 `slot` 后的撞组拦截清单。

    按 `group_id` 聚合，组内成员的「区分依据 + `slot`」必须唯一；不唯一即稳定前缀
    撞车（两本书 / 两面牌落进同一 `group_id`），返回
    `[{"group_id":…, "members":[uid, uid], "reason":…}]`，由 `scan` 置该组
    `status = unsupported` 并写 `manifest.scan_failures`（不得留到 `check`）。
    """
    groups: Dict[str, List[Mapping[str, object]]] = {}
    for entry in entries_of_payload:
        groups.setdefault(str(entry.get("group_id")), []).append(entry)

    collisions: List[dict] = []
    for group_id, members in groups.items():
        seen: Dict[tuple, str] = {}
        for entry in members:
            slot = entry.get("slot")
            marker = (_group_discriminator(entry), int(slot) if isinstance(slot, int) else -1)
            uid = str(entry.get("uid"))
            if marker in seen:
                collisions.append(
                    {
                        "group_id": group_id,
                        "members": [seen[marker], uid],
                        "reason": (
                            "稳定前缀相同的两条不同条目落入同一 group_id（D20 去 slot 后撞车）"
                        ),
                    }
                )
                break
            seen[marker] = uid
    return collisions


def align_key(entry: Mapping[str, object], key_str: str | None = None) -> str:
    """8.6 搬运对齐键的文本形式：`canon([source_file, stable_key_str, ref])`。

    `key_str` 由调用方给出（`carry` 从 `stable_keys` 映射取，**不重算**）；
    未给出且该条属行身份档位时 `stable_key()` 会抛错 —— 这是有意的，避免
    静默用猜测键对齐。与 `overrides.tsv` 第一列同源（见 `classify.overrides_key`）。
    """
    resolved = key_str if key_str is not None else stable_key_str(stable_key(entry))
    return canon(
        [
            entry.get("source_file"),
            resolved,
            entry.get("ref"),
        ]
    ).decode("utf-8")


def cache_key(
    entry: Mapping[str, object],
    prompt_version: str,
    model: str,
    glossary_hash: str,
) -> str:
    """4.7 单条缓存键；`loc = null` 时 `loc.type` 取字符串 `"unsupported"`。"""
    loc = entry.get("loc")
    loc_type = loc.get("type") if isinstance(loc, Mapping) else "unsupported"
    hints = entry.get("hints") or {}
    return _short(
        [
            entry.get("parts"),
            hints.get("width"),
            # P1-C：`width_px` 变则渲染预算变、译文长度要求变 ⇒ 必须进缓存键。
            hints.get("width_px"),
            hints.get("context"),
            loc_type,
            prompt_version,
            model,
            glossary_hash,
        ]
    )


def group_cache_key(
    entries_of_group: Iterable[Mapping[str, object]],
    prompt_version: str,
    model: str,
    glossary_hash: str,
) -> str:
    """4.7 组级缓存键：组内按 `slot` 升序取 `cache_key` 再哈希。只此一份。"""
    ordered = sorted(entries_of_group, key=lambda item: int(item.get("slot") or 0))
    return _short(
        [cache_key(entry, prompt_version, model, glossary_hash) for entry in ordered]
    )


# --------------------------------------------------------------------------
# schema 校验
# --------------------------------------------------------------------------


def _check_str(entry: Mapping[str, object], name: str, allow_empty: bool = False) -> None:
    value = entry.get(name)
    if not isinstance(value, str):
        raise SchemaError(f"字段 {name} 必须是字符串，实际 {type(value).__name__}")
    if not allow_empty and not value:
        raise SchemaError(f"字段 {name} 不得为空串")


def _check_optional(
    entry: Mapping[str, object], name: str, kinds: tuple, label: str
) -> None:
    if name not in entry:
        return
    value = entry[name]
    if value is None:
        return
    if not isinstance(value, kinds) or isinstance(value, bool):
        raise SchemaError(f"字段 {name} 必须为 {label} 或 null")


def _check_entry(entry: Mapping[str, object], index: int) -> None:
    where = f"entries[{index}]"
    if not isinstance(entry, Mapping):
        raise SchemaError(f"{where} 必须是对象，实际 {type(entry).__name__}")
    for name in REQUIRED_FIELDS:
        if name not in entry:
            raise SchemaError(f"{where} 缺少必填字段 {name}")

    _check_str(entry, "uid")
    _check_str(entry, "group_id")
    _check_str(entry, "source_file")
    _check_str(entry, "ref", allow_empty=True)
    _check_str(entry, "original", allow_empty=True)

    slot = entry.get("slot")
    if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
        raise SchemaError(f"{where}.slot 必须是非负整数")

    _check_optional(entry, "chunk", (list, tuple), "长度为 2 的整数列表")
    chunk = entry.get("chunk")
    if isinstance(chunk, (list, tuple)) and len(chunk) != 2:
        raise SchemaError(f"{where}.chunk 长度必须为 2")
    if isinstance(chunk, (list, tuple)) and not all(
        isinstance(item, int) and not isinstance(item, bool) for item in chunk
    ):
        raise SchemaError(f"{where}.chunk 元素必须是整数")

    _check_optional(entry, "block_pos", (list, tuple), "长度为 3 的整数列表")
    block_pos = entry.get("block_pos")
    if isinstance(block_pos, (list, tuple)) and len(block_pos) != 3:
        raise SchemaError(f"{where}.block_pos 长度必须为 3")
    if isinstance(block_pos, (list, tuple)) and not all(
        isinstance(item, int) and not isinstance(item, bool) for item in block_pos
    ):
        raise SchemaError(f"{where}.block_pos 元素必须是整数")

    _check_optional(entry, "field_path", (str,), "字符串")
    _check_optional(entry, "original_component", (str,), "字符串")
    _check_optional(entry, "why", (str,), "字符串")
    # B1-2：`conf` 是可选字段（不进 REQUIRED_FIELDS），出现时必须落在封闭枚举内
    _check_optional(entry, "conf", (str,), "字符串")
    if "conf" in entry and entry["conf"] is not None and entry["conf"] not in CONF_VALUES:
        raise SchemaError(
            f"{where}.conf 必须是 {list(CONF_VALUES)} 之一，实际 {entry['conf']!r}"
        )

    loc = entry.get("loc")
    if loc is not None:
        if not isinstance(loc, Mapping):
            raise SchemaError(f"{where}.loc 必须是对象或 null")
        if loc.get("type") not in LOC_TYPES:
            raise SchemaError(f"{where}.loc.type 不在 4.5 枚举内: {loc.get('type')!r}")
        if not isinstance(loc.get("carrier"), str) or not loc.get("carrier"):
            raise SchemaError(f"{where}.loc.carrier 必须是非空字符串（A.1 载体名）")

    status = entry.get("status")
    if status not in STATUSES:
        raise SchemaError(f"{where}.status 不在 4.4 枚举内: {status!r}")
    # E5：loc = null ⟺ status = unsupported
    if loc is None and status != "unsupported":
        raise SchemaError(f"{where} 违反 E5：loc = null 时 status 必须为 unsupported")
    if loc is not None and status == "unsupported":
        raise SchemaError(f"{where} 违反 E5：status = unsupported 时 loc 必须为 null")

    parts = entry.get("parts")
    if not isinstance(parts, list):
        raise SchemaError(f"{where}.parts 必须是数组")
    if len(parts) != 1:
        raise SchemaError(f"{where}.parts 长度必须恒为 1（D4 逐行建模）")
    if not all(isinstance(item, str) for item in parts):
        raise SchemaError(f"{where}.parts 元素必须是字符串")

    translation = entry.get("translation")
    if translation is not None:
        if not isinstance(translation, list):
            raise SchemaError(f"{where}.translation 必须是数组或 null")
        if len(translation) != len(parts):
            raise SchemaError(
                f"{where}.translation 长度 {len(translation)} 与 parts 长度 {len(parts)} 不等（E2）"
            )
        for element in translation:
            if element is not None and not isinstance(element, str):
                raise SchemaError(
                    f"{where}.translation 元素必须是 str 或 null，实际 {type(element).__name__}"
                )
        if any(element is None for element in translation) and not is_face_entry(entry):
            # 4.3 #2：null 仅在 face 组合法；validate 阶段按 rule=V1 整组拒收，
            # 读文件时的结构自检按 SCHEMA 拦下（6.4 末尾「entries.py IO schema 自检」）。
            raise SchemaError(
                f"{where}.translation 出现 null 元素但该条不属 face 组（4.3 #2）"
            )

    hints = entry.get("hints")
    if not isinstance(hints, Mapping):
        raise SchemaError(f"{where}.hints 必须是对象")
    for name in ("segments", "width", "terms", "context"):
        if name not in hints:
            raise SchemaError(f"{where}.hints 缺少键 {name}")
    if hints.get("segments") != 1 or isinstance(hints.get("segments"), bool):
        raise SchemaError(f"{where}.hints.segments 必须恒为 1")
    if hints.get("width") not in WIDTH_VALUES:
        raise SchemaError(
            f"{where}.hints.width 必须是 A.5 键或 \"none\"，实际 {hints.get('width')!r}"
        )
    terms = hints.get("terms")
    if not isinstance(terms, list) or not all(isinstance(item, str) for item in terms):
        raise SchemaError(f"{where}.hints.terms 必须是字符串数组")
    if not isinstance(hints.get("context"), str):
        raise SchemaError(f"{where}.hints.context 必须是字符串")
    # P1-C：`hints.width_px` 是**可选**字段（不进 REQUIRED_FIELDS）—— 逐实例的像素行宽，
    # 只有 `text_display` 这类实例自带 `line_width` 的载体才写。出现时必须为正整数；
    # 不写 `null`（`None` 由「字段不存在」表达，避免扰动既有条目的 hints 字节）。
    # P1-E：`hints.item_fingerprint` 是**可选**字段（物品结构指纹）。出现时必须是非空字符串；
    # 它同时参与 `group_id` 计算，所以只由 `detect` 在物品名条目上写。
    if "item_fingerprint" in hints:
        fingerprint = hints.get("item_fingerprint")
        if not isinstance(fingerprint, str) or not fingerprint:
            raise SchemaError(
                f"{where}.hints.item_fingerprint 必须是非空字符串（P1-E 物品指纹）"
            )
    if "width_px" in hints:
        width_px = hints.get("width_px")
        if (
            not isinstance(width_px, int)
            or isinstance(width_px, bool)
            or width_px <= 0
        ):
            raise SchemaError(
                f"{where}.hints.width_px 必须是正整数（P1-C 逐实例行宽），实际 {width_px!r}"
            )


def validate_schema(payload: object) -> None:
    """顶层结构 + 每条 `Entry` + 顶层 `stable_keys` 自检（6.4 `rule=SCHEMA`）。

    D17 的两条 MUST：`stable_keys` 必须存在且为 `uid → 非空字符串`；
    其键集合必须与 `entries` 的 `uid` 集合**一一对应**（多一条 / 少一条均判错）。
    """
    if not isinstance(payload, Mapping):
        raise SchemaError("顶层必须是对象")
    if payload.get("schema") != SCHEMA_VERSION:
        if payload.get("schema") == 1:
            raise SchemaError("entries.json 是旧版 schema 1（无 conf 字段），请重跑 scan")
        raise SchemaError(
            f"顶层 schema 必须为 {SCHEMA_VERSION}，实际 {payload.get('schema')!r}"
        )
    entries = payload.get("entries")
    if not isinstance(entries, list):
        raise SchemaError("顶层 entries 必须是数组")
    stable_keys = payload.get("stable_keys")
    if not isinstance(stable_keys, Mapping):
        raise SchemaError("顶层 stable_keys 必须是对象（uid → stable_key，D17）")
    for uid, value in stable_keys.items():
        if not isinstance(uid, str) or not uid:
            raise SchemaError("stable_keys 的键必须是非空 uid 字符串（D17）")
        if not isinstance(value, str) or not value:
            raise SchemaError(f"stable_keys[{uid}] 必须是非空序列化串（D17）")
        if "\t" in value or "\n" in value or "\r" in value:
            raise SchemaError(
                f"stable_keys[{uid}] 不得含 Tab / 换行（4.7 要求可安全作为 TSV 列）"
            )

    seen: Dict[str, int] = {}
    groups: Dict[str, List[int]] = {}
    for index, entry in enumerate(entries):
        _check_entry(entry, index)
        uid = str(entry["uid"])
        if uid in seen:
            raise SchemaError(f"uid 重复: {uid}（entries[{seen[uid]}] 与 entries[{index}]）")
        seen[uid] = index
        groups.setdefault(str(entry["group_id"]), []).append(int(entry["slot"]))
    for group_id, slots in groups.items():
        if len(set(slots)) != len(slots):
            raise SchemaError(f"group_id {group_id} 内 slot 重复（E3）")

    missing = sorted(set(seen) - set(stable_keys))
    extra = sorted(set(stable_keys) - set(seen))
    if missing or extra:
        raise SchemaError(
            "stable_keys 与 entries 的 uid 集合必须一一对应（D17）："
            f"缺 {len(missing)} 条 {missing[:3]}，多 {len(extra)} 条 {extra[:3]}"
        )


# --------------------------------------------------------------------------
# 构造与读写
# --------------------------------------------------------------------------


def new_entry(**kwargs: object) -> dict:
    """按 4.2 表构造并校验一条 `Entry`；`parts` 恒为长度 1 的数组（D4）。"""
    entry: dict = {
        "chunk": None,
        "block_pos": None,
        "field_path": None,
        "original_component": None,
        "translation": None,
        "conf": "high",
        "why": None,
    }
    entry.update(kwargs)

    if "parts" not in entry:
        original = entry.get("original")
        if not isinstance(original, str):
            raise EntriesError("new_entry 需要 original（字符串）或显式 parts")
        entry["parts"] = [original]
    if "ref" not in entry:
        original = entry.get("original")
        if not isinstance(original, str):
            raise EntriesError("new_entry 需要 original（字符串）或显式 ref")
        entry["ref"] = original
    if "hints" not in entry:
        entry["hints"] = {"segments": 1, "width": "none", "terms": [], "context": ""}
    if "status" not in entry:
        entry["status"] = "unsupported" if entry.get("loc") is None else "todo"
    _check_entry(entry, 0)
    return _order(entry)


def _order(entry: Mapping[str, object]) -> dict:
    ordered = {name: entry[name] for name in FIELD_ORDER if name in entry}
    for name, value in entry.items():
        if name not in ordered:
            ordered[name] = value
    return ordered


def load(path: str | pathlib.Path) -> dict:
    """读 `entries.json` 并过 schema 自检。"""
    target = pathlib.Path(path)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EntriesError(f"entries.json 无法读取或解析: {target.name}: {exc}") from exc
    validate_schema(payload)
    return payload


def save(path: str | pathlib.Path, payload: Mapping[str, object]) -> None:
    """写 `entries.json`：UTF-8 无 BOM、`ensure_ascii=False`、缩进 2；写前过 schema 自检。

    顶层固定三段 `schema` / `entries` / `stable_keys`（4.1 + D17），`stable_keys`
    按 `uid` 升序输出，便于人工比对与 diff。
    """
    validate_schema(payload)
    stable_keys = payload.get("stable_keys") or {}
    ordered = {
        "schema": payload.get("schema", SCHEMA_VERSION),
        "entries": [_order(entry) for entry in payload["entries"]],  # type: ignore[index]
        "stable_keys": {str(uid): str(stable_keys[uid]) for uid in sorted(stable_keys)},  # type: ignore[index]
    }
    for name, value in payload.items():
        if name not in ordered:
            ordered[name] = value
    text = json.dumps(ordered, ensure_ascii=False, indent=2)
    pathlib.Path(path).write_text(text + "\n", encoding="utf-8")


# --------------------------------------------------------------------------
# `rejects.json` 写入口径（4.7 / D29）
# --------------------------------------------------------------------------


def load_rejects(path: str | pathlib.Path) -> List[dict]:
    """读 `rejects.json`：不存在 / 不可解析 / 根节点不是数组 ⇒ 一律当空清单。

    读的时候**不修文件**：损坏的旧产物不该挡住本阶段写新行（`stats.json` 同理）。
    """
    target = pathlib.Path(path)
    if not target.is_file():
        return []
    try:
        loaded = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [row for row in loaded if isinstance(row, dict)] if isinstance(loaded, list) else []


#: T07：拒收**历史**的旁路文件（相对产物目录，**只追加、不重写**）。
#:
#: 两条通道分工，不得合并（R35 依赖前者）：
#:
#: * `rejects.json` = **当前有效**的拒收（D29 按阶段替换）—— `verify` 的
#:   `rejects_now != 0 ⇒ 不达标` 读它；
#: * `lists/rejects-history.jsonl` = **留痕**：每一条被写下的拒收、以及每一次
#:   「这一阶段清掉了 N 条旧行」，都追加一行。没有它，「上一轮 9 条这一轮 0 条」
#:   到底是修好了还是被覆盖掉了，事后无从回答。
REJECTS_HISTORY = "lists/rejects-history.jsonl"


def _append_rejects_history(
    path: pathlib.Path, stage: str, rows: Sequence[Mapping[str, object]], cleared: int
) -> None:
    """把本次写入口径追加进 `lists/rejects-history.jsonl`（写失败只跳过）。

    `cleared` 事件排在前面：它描述的是「写之前」发生了什么，读历史的人先看到
    「清掉 9 条」再看到「新写 0 条」，顺序与因果一致。
    """
    events: List[dict] = []
    if cleared:
        events.append({"event": "cleared", "stage": str(stage), "cleared": int(cleared)})
    for row in rows:
        item = {key: value for key, value in row.items() if key != "stage"}
        item["event"] = "reject"
        item["stage"] = str(stage)
        events.append(item)
    if not events:
        return
    history = path.parent / REJECTS_HISTORY
    try:
        history.parent.mkdir(parents=True, exist_ok=True)
        with history.open("a", encoding="utf-8") as handle:
            for event in events:
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError:
        # 旁路文件：磁盘只读 / 路径被占都不该把一次已经写成功的阶段弄成异常。
        return


def load_rejects_history(path: str | pathlib.Path) -> List[dict]:
    """读 `lists/rejects-history.jsonl`（按 `rejects.json` 的路径推同目录）。

    不存在 / 某行坏 ⇒ 跳过那一行，其余照读（历史是旁路，读不全也不该炸）。
    """
    history = pathlib.Path(path).parent / REJECTS_HISTORY
    if not history.is_file():
        return []
    rows: List[dict] = []
    try:
        for line in history.read_text(encoding="utf-8").splitlines():
            text = line.strip()
            if not text:
                continue
            try:
                loaded = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(loaded, dict):
                rows.append(loaded)
    except OSError:
        return rows
    return rows


def write_stage_rejects(
    path: str | pathlib.Path, rows: Sequence[Mapping[str, object]], stage: str
) -> None:
    """按阶段替换写 `rejects.json`（**D29 的唯一写入口径**）。

    规则（4.7）：**写前丢弃 `stage == 本阶段` 的旧行，再追加本次产生的行；其它阶段的
    行原样保留。** 三个写入方必须走这一条：

    * `translate` ⇒ `stage="translate"`（本次没失败就传空 `rows`，等于**清掉**上一轮
      遗留的 translate 行 —— 「失败后重试成功要清旧行」）
    * `validate`  ⇒ `stage="validate"`
    * `write`     ⇒ `stage="write"`

    为什么不能各写各的：
      * 纯追加 ⇒ 同一组每重试失败一次就多一行，失败后重试成功也不清旧行；
      * 整体覆盖 ⇒ 把别的阶段留下的行全部抹掉（`write` 跑完之后 `RESP_TRUNCATED`
        与 V1 的行就没了，补表导出会缺料）。

    写出的每一行都强制带上 `stage` 字段（调用方漏填也算本阶段的行，避免下一轮
    因为 `stage` 缺失而清不掉它）。
    """
    stage_name = str(stage)
    existing = load_rejects(path)
    kept = [row for row in existing if str(row.get("stage") or "") != stage_name]
    fresh: List[dict] = []
    for row in rows:
        item = dict(row)
        item["stage"] = stage_name
        fresh.append(item)
    target = pathlib.Path(path)
    target.write_text(json.dumps(kept + fresh, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # T07：**另一条通道**留痕（追加，不是重写）。`rejects.json` 的「按阶段替换」语义
    # 一个字都没改（R35 的 `rejects_now` 依赖它）；这里只负责回答「为什么少了」。
    _append_rejects_history(target, stage_name, fresh, len(existing) - len(kept))


# --------------------------------------------------------------------------
# 3.6 `--only` 重放：分态处置
# --------------------------------------------------------------------------


def prepare_replay(payload: dict, uids: Sequence[str]) -> dict:
    """按 3.6 / 4.4 把 `--only` 集合（含同组扩展）重置到各自的**起始阶段**。

    规则（MUST，逐条照 3.6）：

    * `uid` 必须在当前 `entries.json` 里、且状态属重放集合（`REPLAY_STATUSES`）；
      不存在 / 重复 / 状态不合法 ⇒ `SchemaError` 并**列出合法集合**，不静默跳过、
      不自动改状态；
    * 命中条目自动扩展到**同 `group_id` 的全部条目**（4.3），整组一起重置；
    * 起始 `translate`（`rejected` / `capacity_rejected` / `translate_failed` / `todo` /
      `idle_pending`）
      ⇒ 清空 `translation` 与 `why`、置 `todo`（同组里已有译文的条目只回 `accepted`，
      不必重调 API）；`todo` 的重置是等价 no-op（D37）；
    * 起始 `write`（`syntax_bad`）⇒ **保留译文**、置 `accepted`、清 `why`
      （不重调 API、不二次计费）；
    * `ref_mismatch` **不在重放集合内**（根因是源已变，重放不重读原文），
      走常规 `scan` 由 8.6 搬运对齐。

    就地改写 `payload`，返回 `{"uids", "groups", "start", "expanded", "translate_set"}`；
    `start` 取 `"translate"` / `"write"`（整组里只要有一条要重翻，整组从 `translate` 起）。
    """
    if not uids:
        raise SchemaError("--only 至少要给一个 uid")
    wanted = [str(uid) for uid in uids]
    duplicated = sorted({uid for uid in wanted if wanted.count(uid) > 1})
    if duplicated:
        raise SchemaError(f"--only 有重复 uid: {duplicated}")

    by_uid = {str(entry["uid"]): entry for entry in payload["entries"]}
    absent = [uid for uid in wanted if uid not in by_uid]
    if absent:
        raise SchemaError(f"--only 的 uid 不在 entries.json 里: {absent}")

    illegal = {
        uid: str(by_uid[uid].get("status"))
        for uid in wanted
        if str(by_uid[uid].get("status")) not in REPLAY_STATUSES
    }
    if illegal:
        legal = sorted(
            str(entry["uid"])
            for entry in payload["entries"]
            if str(entry.get("status")) in REPLAY_STATUSES
        )
        detail = " / ".join(f"{uid}={status}" for uid, status in sorted(illegal.items()))
        raise SchemaError(
            f"--only 的条目状态不在重放集合内（{detail}）；合法集合: {legal or '（空）'}"
            "；ref_mismatch 须走常规 scan（3.6）"
        )

    groups = {str(by_uid[uid]["group_id"]) for uid in wanted}
    members = [
        entry for entry in payload["entries"] if str(entry.get("group_id")) in groups
    ]
    translate_set: List[str] = []
    for entry in members:
        status = str(entry.get("status"))
        if status in REPLAY_FROM_TRANSLATE:
            entry["translation"] = None
            entry["why"] = None
            entry["status"] = "todo"
            translate_set.append(str(entry["uid"]))
            continue
        if status in REPLAY_FROM_WRITE:
            entry["why"] = None
            entry["status"] = "accepted"
            continue
        if isinstance(entry.get("translation"), list):
            # 同组里已经写过 / 已接受的兄弟条目：只回 `accepted` 让它被重写一次
            entry["status"] = "accepted"
    validate_schema(payload)
    return {
        "uids": wanted,
        "groups": len(groups),
        "start": "translate" if translate_set else "write",
        "expanded": [str(entry["uid"]) for entry in members],
        "translate_set": translate_set,
    }


def reset_statuses(payload: dict, statuses: Iterable[str]) -> dict:
    """P2-2：按**状态**收集条目，再整组重置回各自起始阶段（`--retry-failed` 用）。

    与 `prepare_replay()` 的唯一区别是**集合怎么来**：那个按 `uid` 清单，这个按状态扫。
    收集完就交给 `prepare_replay()`，因此「同组扩展 / 起始阶段判定 / `validate_schema`
    自检」一个字都不另写 —— 两条入口的重置语义必须逐字节相同，否则「重试失败条目」
    会走出一条和 `--only` 不一样的路，这种分叉最难查。

    空集合**不抛**（返回全零结构）：`--retry-failed` 遇到「上一轮全成功」是正常结果，
    不是用法错误。返回结构与 `prepare_replay()` 一致，另加 `translate_set`。
    """
    wanted = {str(item) for item in statuses}
    uids = [
        str(entry["uid"])
        for entry in payload["entries"]
        if str(entry.get("status")) in wanted
    ]
    if not uids:
        return {
            "uids": [],
            "groups": 0,
            "start": "",
            "expanded": [],
            "translate_set": [],
        }
    return prepare_replay(payload, uids)


def drop_rejects(path: str | pathlib.Path, uids: Iterable[str]) -> int:
    """3.6：移除 `rejects.json` 里属于被重放 uid 的旧记录（其余行原样保留）。

    组级汇总行的 `uid` 是 `list[str]`，只要与重放集合有交集就整行移除 —— 该组已被
    整组重置，留着旧汇总只会误导。返回移除的行数；文件不存在视为 0。
    """
    target = pathlib.Path(path)
    if not target.is_file():
        return 0
    wanted = {str(uid) for uid in uids}
    kept: List[dict] = []
    removed = 0
    for row in load_rejects(target):
        value = row.get("uid")
        row_uids = [str(item) for item in value] if isinstance(value, list) else [str(value)]
        if wanted & set(row_uids):
            removed += 1
            continue
        kept.append(row)
    if removed:
        target.write_text(
            json.dumps(kept, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return removed


# --------------------------------------------------------------------------
# 8.6 重扫搬运
# --------------------------------------------------------------------------


def carry(old_payload: Mapping[str, object], new_payload: dict) -> dict:
    """按 `(source_file, stable_key, ref)` 搬运译文与人工决定（8.6 / D17 / D19）。

    旧侧稳定键**只从 `old_payload["stable_keys"][uid]` 取**、新侧从
    `new_payload["stable_keys"][uid]` 取，字符串比对；**不重算、不按数组下标对齐**。

    命中后的状态归一（D19 MUST）：

    * 旧 `translation` 非 `null`（含 `face` 清空槽的 `[null]` 凭据）⇒ 搬译文，
      置 `status = translated`、`why = null`；原 `written` / `accepted` **不保留**；
    * 否则旧 `status ∈ {kept, skipped}` ⇒ 搬状态与原 `why`（人工决定不得丢失）；
    * 其余（旧 `todo` 且无译文）⇒ 新条目保持原状。

    就地改写 `new_payload`，返回 `{"carried_translation", "carried_manual", "missed"}`。
    """
    validate_schema(old_payload)
    validate_schema(new_payload)
    old_keys = old_payload["stable_keys"]  # type: ignore[index]
    new_keys = new_payload["stable_keys"]  # type: ignore[index]

    index: Dict[str, Mapping[str, object]] = {}
    for entry in old_payload["entries"]:  # type: ignore[index]
        key = align_key(entry, str(old_keys[str(entry["uid"])]))  # type: ignore[index]
        index.setdefault(key, entry)

    stats = {"carried_translation": 0, "carried_manual": 0, "missed": 0}
    for entry in new_payload["entries"]:
        old = index.get(align_key(entry, str(new_keys[str(entry["uid"])])))
        if old is None:
            stats["missed"] += 1
            continue
        old_translation = old.get("translation")
        if isinstance(old_translation, list):
            entry["translation"] = list(old_translation)
            entry["status"] = "translated"
            entry["why"] = None
            stats["carried_translation"] += 1
            continue
        if old.get("status") in ("kept", "skipped"):
            entry["status"] = old["status"]
            entry["why"] = old.get("why")
            stats["carried_manual"] += 1
            continue
        stats["missed"] += 1
    validate_schema(new_payload)
    return stats


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------

_CASES: List = []


def _case(fn):
    _CASES.append(fn)
    return fn


_SIGN_LOC = {"type": "nbt_path", "carrier": "sign"}
_NAME_LOC = {"type": "nbt_path", "carrier": "name"}
_LINE_LOC = {"type": "line_key", "carrier": "mcfunction"}

#: 4.2 要求 `uid = sha256(canon([source_file, stable_key, slot]))`；自测条目一律按
#: 该公式由**真实稳定键**反算 uid，避免示例里的 uid 与稳定键各自为政。
_PLACEHOLDER_UID = "0000000000000000"


def _payload(entries_list: Sequence[dict], **keyargs: object) -> dict:
    """把若干条目装成合法 payload（4.1 + D17），逐条登记稳定键。"""
    payload = new_payload()
    for entry in entries_list:
        append(payload, entry, **keyargs)
    return payload


def _payload_raw(entries_list: Sequence[Mapping[str, object]]) -> dict:
    """构造**只用于 schema 反例**的 payload：稳定键填占位串。

    反例条目本身可能算不出稳定键（`slot` 类型错、`hints` 缺键等），此时若走
    `_payload()` 会先抛 `EntriesError` 而测不到 `SchemaError`。
    """
    payload = new_payload()
    for entry in entries_list:
        payload["entries"].append(entry)
        uid = entry.get("uid")
        if isinstance(uid, str) and uid:
            payload["stable_keys"][uid] = '["placeholder"]'
    return payload


def _sign_entry(slot: int, text: str, **extra: object) -> dict:
    field_path = f"block_entities[5].front_text.messages[{slot}]"
    group = make_group_id(
        "face",
        source_file="w/r.0.0.mca",
        chunk=[0, 0],
        block_pos=[10, 64, 10],
        side="front_text",
    )
    payload = {
        "uid": _PLACEHOLDER_UID,
        "group_id": group,
        "slot": slot,
        "source_file": "w/r.0.0.mca",
        "chunk": [0, 0],
        "block_pos": [10, 64, 10],
        "field_path": field_path,
        "loc": dict(_SIGN_LOC),
        "original": text,
        "parts": [text],
        "hints": {"segments": 1, "width": "sign_line", "terms": [], "context": ""},
        "status": "todo",
    }
    payload.update(extra)
    entry = new_entry(**payload)
    entry["uid"] = make_uid(entry["source_file"], stable_key(entry), int(entry["slot"]))
    return entry


def _name_entry(slot: int = 0, text: str = "Magic Wand", index: int = 0) -> dict:
    entry = new_entry(
        uid=_PLACEHOLDER_UID,
        group_id=make_group_id(
            "single",
            source_file="w/r.0.0.mca",
            stable_key=["w/r.0.0.mca", "block_entities.custom_name", slot],
            slot=slot,
        ),
        slot=slot,
        source_file="w/r.0.0.mca",
        field_path=f"block_entities[{index}].custom_name",
        loc=dict(_NAME_LOC),
        original=text,
        hints={"segments": 1, "width": "name", "terms": [], "context": ""},
        status="todo",
    )
    entry["uid"] = make_uid(entry["source_file"], stable_key(entry), slot)
    return entry


def _line_entry(slot: int, text: str, line_no: int = 0) -> dict:
    """`line_key` 条目：行身份只能由 detect 现算（4.5）。"""
    entry = new_entry(
        uid=_PLACEHOLDER_UID,
        group_id=make_group_id(
            "line", source_file="d/f.mcfunction", skeleton="deadbeef", hit_no=0
        ),
        slot=slot,
        source_file="d/f.mcfunction",
        field_path=f"line[{line_no}]",
        loc=dict(_LINE_LOC),
        original=text,
        hints={"segments": 1, "width": "none", "terms": [], "context": ""},
        status="todo",
    )
    entry["uid"] = make_uid(
        entry["source_file"], stable_key(entry, "deadbeef", 0), slot
    )
    return entry


@_case
def case_rejects_stage_replace() -> None:
    """D29：`write_stage_rejects` 只替换自己阶段的行，且对损坏旧文件宽容。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        path = pathlib.Path(tmpdir) / "rejects.json"

        # 文件不存在 ⇒ 直接写本次行
        write_stage_rejects(path, [{"uid": ["a"], "rule": "RESP_SHAPE"}], "translate")
        rows = load_rejects(path)
        assert len(rows) == 1 and rows[0]["stage"] == "translate", f"首写不符: {rows}"

        # 同阶段再写一次 ⇒ 旧的被替换（不是累加）
        write_stage_rejects(path, [{"uid": ["b"], "rule": "RESP_TRUNCATED"}], "translate")
        rows = load_rejects(path)
        assert len(rows) == 1 and rows[0]["uid"] == ["b"], f"同阶段必须替换: {rows}"

        # 别的阶段的行必须原样保留
        write_stage_rejects(path, [{"uid": ["c"], "rule": "V1"}], "validate")
        rows = load_rejects(path)
        assert sorted(row["stage"] for row in rows) == ["translate", "validate"], (
            f"跨阶段必须共存: {rows}"
        )
        write_stage_rejects(path, [{"uid": ["d"], "rule": "NBT_LEN"}], "write")
        assert sorted(row["stage"] for row in load_rejects(path)) == [
            "translate",
            "validate",
            "write",
        ], "三个阶段的行必须同时存在"

        # 空 rows ⇒ 等于清掉本阶段的行
        write_stage_rejects(path, [], "translate")
        assert sorted(row["stage"] for row in load_rejects(path)) == ["validate", "write"], (
            "空 rows 必须清掉该阶段的旧行（重试成功要清）"
        )
        # T07：清掉的这条事实必须留在历史里（**改判据，不删断言**）。
        # `rejects.json` 只会告诉你「现在剩 2 行」，不会告诉你「上一轮那 2 号/1 号行
        # 是被谁清掉的」—— 历史里的 `cleared` 事件就是那个答案。
        cleared = [row for row in load_rejects_history(path) if row.get("event") == "cleared"]
        assert cleared, f"清旧行必须留 cleared 事件: {load_rejects_history(path)}"
        assert cleared[-1]["cleared"] == 1, f"清掉的行数应记 1: {cleared[-1]}"
        assert cleared[-1]["stage"] == "translate", f"事件必须带阶段名: {cleared[-1]}"

        # 行里没带 stage ⇒ 强制补成本阶段的，避免下一轮清不掉
        write_stage_rejects(path, [{"uid": ["e"], "rule": "V2"}], "validate")
        assert all(
            row["stage"] == "validate" for row in load_rejects(path) if row["uid"] == ["e"]
        ), "写了 stage 字段才能被下一轮替换"

        # 旧文件损坏（不是 JSON / 不是数组）⇒ 当空处理，不抛
        path.write_text("{ not json", encoding="utf-8")
        assert load_rejects(path) == [], "损坏的旧文件当空清单，不得抛"
        write_stage_rejects(path, [{"uid": ["f"], "rule": "V3"}], "validate")
        assert len(load_rejects(path)) == 1, "损坏文件之后仍能正常写"


@_case
def case_rejects_history_never_lost() -> None:
    """T07：`rejects.json` 会被后续阶段覆盖，**历史一行都不许丢**。

    真图现场（G1 复审发现 2）：「`rejects.json` 整体覆盖，连跑两次 `apply` 第二次把
    warning 冲成空，报告里的『体检器误判（已放行）』由 1 变 0」—— 当前有效清单按设计
    就该被替换（R35 读它），但「曾经有过 1 条」这件事必须留得下来，否则永远查不清
    「是修好了还是被冲掉了」。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        path = pathlib.Path(tmpdir) / "rejects.json"
        write_stage_rejects(path, [{"uid": ["a"], "rule": "RESP_SHAPE"}], "translate")
        write_stage_rejects(path, [{"uid": ["a2"], "rule": "V1"}], "validate")
        first_len = len(load_rejects_history(path))
        assert first_len == 2, f"两次写入应留 2 条历史: {load_rejects_history(path)}"

        # 本阶段清空（重试成功）⇒ current 变 0，历史仍增不减
        write_stage_rejects(path, [], "translate")
        second = load_rejects_history(path)
        assert len(second) > first_len, "清旧行必须**追加**（不是重写）历史"
        assert second[:first_len] == load_rejects_history(path)[:first_len]
        assert [row["event"] for row in second[:first_len]] == ["reject", "reject"], (
            f"前两条历史必须原样保留: {second}"
        )
        assert {"event": "cleared", "stage": "translate", "cleared": 1} in second, (
            f"cleared 事件必须记录清掉几条: {second}"
        )

        # 全部清空之后历史仍在（current 为空 ≠ 历史为空）
        write_stage_rejects(path, [], "validate")
        assert load_rejects(path) == [], "当前有效拒收应已清空"
        assert len(load_rejects_history(path)) >= len(second), "历史不得因清空而缩短"

        # 损坏的历史行只跳过那一行，其余照读
        before_bad = len(load_rejects_history(path))
        history = pathlib.Path(tmpdir) / REJECTS_HISTORY
        history.write_text(
            history.read_text(encoding="utf-8") + "{ not json\n", encoding="utf-8"
        )
        assert len(load_rejects_history(path)) == before_bad, "坏行必须被跳过，不牵连其余"


@_case
def case_uid_formula_and_independence() -> None:
    key = ["w/r.0.0.mca", "block_entities.front_text.messages", 0]
    first = make_uid("w/r.0.0.mca", key, 0)
    assert len(first) == 16, f"uid 必须是 16 位，实际 {first!r}"
    assert all(char in "0123456789abcdef" for char in first), "uid 必须是十六进制"
    assert make_uid("w/r.0.0.mca", key, 0) == first, "同输入必须得同 uid"
    assert make_uid("w/r.0.0.mca", key, 1) != first, "slot 变则 uid 应变"
    a = _sign_entry(0, "Hello")
    b = dict(a, ref="改写后的 ref", translation=["你好"], status="translated")
    assert make_uid(a["source_file"], [0, 0, [10, 64, 10], "front_text", 0], 0) == make_uid(
        b["source_file"], [0, 0, [10, 64, 10], "front_text", 0], 0
    ), "ref / translation 不得进 uid（改译文身份不变）"


@_case
def case_uid_distinguishes_slots_and_groups() -> None:
    first = _sign_entry(0, "Same text")
    second = _sign_entry(1, "Same text")
    assert first["uid"] != second["uid"], "同 source_file 不同 slot 的同原文 uid 必须不同"
    assert first["group_id"] == second["group_id"], "同一面 4 槽必须共享 group_id"
    singles = [_name_entry(0, "Wand", 0), _name_entry(1, "Wand", 1)]
    assert singles[0]["group_id"] != singles[1]["group_id"], "single 组各不相同"
    assert len(singles[0]["group_id"]) == 16, "group_id 必须是 16 位"


@_case
def case_face_group_covers_four_slots() -> None:
    entries = [_sign_entry(slot, f"line {slot}") for slot in range(4)]
    assert len({entry["group_id"] for entry in entries}) == 1, "4 槽必须同组"
    assert sorted(entry["slot"] for entry in entries) == [0, 1, 2, 3], "slot 必须 0..3"


@_case
def case_strip_indices() -> None:
    assert (
        strip_indices("block_entities[5].front_text.messages[0]")
        == "block_entities.front_text.messages"
    ), "strip_indices 归一错误"
    assert strip_indices("a[10].b[2].c") == "a.b.c", "多级下标都要去掉"
    assert strip_indices("plain.path") == "plain.path", "无下标时原样返回"


@_case
def case_d41_stable_key_strips_only_trailing_index() -> None:
    """D41：稳定键的路径词干**只去末尾** `[n]`，容器下标必须保住。

    **本轮口径变更（原用例名 `case_stable_key_has_no_variable_index`）**：原来断言
    「路径里一个 `[n]` 都不许有」，这条在第二张真图上直接崩盘 —— 剥光下标后
    「同容器多对象」的路径完全相同、`slot` 又都是 0 ⇒ `uid` 撞车 ⇒ `scan` 整盘中止。
    现在保留的是**真正该守的那条**：会被我们改写的**末尾**下标不得进键。

    逐条对照（旧断言值 → 新断言值）：

    * 告示牌 `block_entities[5].front_text.messages[3]` → `front_text`：**不变**
      （`side` 分支本来就不用路径）；
    * `block_entities[0].custom_name` → 旧 `block_entities.custom_name`
      ⇒ 新 `block_entities[0].custom_name`。
    """
    entry = _sign_entry(3, "x")
    key = stable_key(entry)
    assert key == [[0, 0], [10, 64, 10], "front_text", 3], f"带 block_pos 的稳定键错误: {key}"
    assert "[3]" not in canon(key).decode("utf-8"), "末尾槽下标不得进稳定键"
    name = _name_entry()
    # D31：block_pos = null 的分档为 `[source_file, chunk, 路径词干, slot]`；
    # 非 .mca 载体 chunk = null，仍是确定值。
    assert stable_key(name) == ["w/r.0.0.mca", None, "block_entities[0].custom_name", 0], (
        f"nbt_path 稳定键错误: {stable_key(name)}"
    )
    chunked = _name_entry()
    chunked["chunk"] = [3, 7]
    assert stable_key(chunked) == [
        "w/r.0.0.mca",
        [3, 7],
        "block_entities[0].custom_name",
        0,
    ], f"D31 带 chunk 的稳定键错误: {stable_key(chunked)}"
    assert stable_key(chunked) != stable_key(name), "D31：不同 chunk 的稳定键必须不同"
    assert make_uid("w/r.0.0.mca", stable_key(chunked), 0) != make_uid(
        "w/r.0.0.mca", stable_key(name), 0
    ), "D31：不同 chunk 的 uid 必须不同"
    unsupported = new_entry(
        uid="0123456789abcdef",
        group_id="fedcba9876543210",
        slot=0,
        source_file="w/datapacks/x.mcfunction",
        loc=None,
        field_path=None,
        original="Mystery",
        hints={"segments": 1, "width": "none", "terms": [], "context": ""},
        status="unsupported",
    )
    # 4.7 / D17：`loc = null` 档必须由 detect 传 pattern_key / hit_no，缺参不得静默退化
    try:
        stable_key(unsupported)
    except EntriesError as exc:
        assert "pattern_key" in str(exc), f"缺参报错不符: {exc}"
    else:
        raise AssertionError("loc=null 缺 pattern_key / hit_no 必须抛 EntriesError")
    with_ctx = stable_key(unsupported, pattern_key="deadbeef", hit_no=2)
    assert with_ctx == ["w/datapacks/x.mcfunction", "deadbeef", 2, 0], (
        f"loc=null 档取值错误: {with_ctx}"
    )


@_case
def case_cache_key_dimensions() -> None:
    base = _sign_entry(0, "Welcome to")
    key = cache_key(base, "v1", "qwen3.8-flash", "glossaryhash")
    assert len(key) == 16, "cache_key 必须是 16 位"
    assert cache_key(base, "v1", "qwen3.8-flash", "glossaryhash") == key, "同输入必须同键"
    wide = dict(base, hints=dict(base["hints"], width="book"))
    assert cache_key(wide, "v1", "qwen3.8-flash", "glossaryhash") != key, (
        "hints.width 变则 cache_key 必须变（A.5）"
    )
    contextual = dict(base, hints=dict(base["hints"], context="↳邻「To open the gate」"))
    assert cache_key(contextual, "v1", "qwen3.8-flash", "glossaryhash") != key, (
        "hints.context 变则 cache_key 必须变（A.9）"
    )
    assert cache_key(base, "v2", "qwen3.8-flash", "glossaryhash") != key, "prompt_version 变应变"
    assert cache_key(base, "v1", "other", "glossaryhash") != key, "model 变应变"
    assert cache_key(base, "v1", "qwen3.8-flash", "other") != key, "glossary_hash 变应变"
    unsupported = new_entry(
        uid="0123456789abcdef",
        group_id="fedcba9876543210",
        slot=0,
        source_file="a",
        loc=None,
        original="X",
        hints={"segments": 1, "width": "none", "terms": [], "context": ""},
        status="unsupported",
    )
    assert cache_key(unsupported, "v1", "m", "g") != key, "loc=null 走 unsupported 分支"


@_case
def case_group_cache_key_sorted_by_slot() -> None:
    entries = [_sign_entry(slot, f"t{slot}") for slot in range(4)]
    forward = group_cache_key(entries, "v1", "m", "g")
    backward = group_cache_key(list(reversed(entries)), "v1", "m", "g")
    assert forward == backward, "组键必须按 slot 升序，与传入顺序无关"
    shorter = group_cache_key(entries[:3], "v1", "m", "g")
    assert shorter != forward, "组内条数变则组键应变"


@_case
def case_validate_schema_rejects() -> None:
    good = _sign_entry(0, "Hello")
    payload = _payload([good])
    validate_schema(payload)
    missing = dict(good)
    del missing["group_id"]
    try:
        validate_schema(_payload_raw([missing]))
    except SchemaError as exc:
        assert exc.rule == "SCHEMA" and "group_id" in str(exc), f"缺字段报错不符: {exc}"
    else:
        raise AssertionError("缺字段必须抛 SchemaError")
    wrong_type = dict(good, slot="0")
    try:
        validate_schema(_payload_raw([wrong_type]))
    except SchemaError:
        pass
    else:
        raise AssertionError("类型错误必须抛 SchemaError")
    uneven = dict(good, translation=["一", "二"])
    try:
        validate_schema(_payload_raw([uneven]))
    except SchemaError as exc:
        assert "长度" in str(exc), f"数组不等长报错不符: {exc}"
    else:
        raise AssertionError("translation 与 parts 不等长必须抛 SchemaError")
    no_context = dict(good, hints={"segments": 1, "width": "sign_line", "terms": []})
    try:
        validate_schema(_payload_raw([no_context]))
    except SchemaError as exc:
        assert "context" in str(exc), f"缺 context 报错不符: {exc}"
    else:
        raise AssertionError("hints 缺 context 必须抛 SchemaError")


@_case
def case_null_translation_only_in_face_group() -> None:
    face = _sign_entry(0, "Hello", translation=[None])
    assert is_face_entry(face), "告示牌 messages 槽必须判为 face 组"
    validate_schema(_payload([face]))
    name = _name_entry()
    name["translation"] = [None]
    assert not is_face_entry(name), "物品名不得判为 face 组"
    try:
        validate_schema(_payload([name]))
    except SchemaError as exc:
        assert "null" in str(exc), f"非 face 组 null 报错不符: {exc}"
    else:
        raise AssertionError("非 face 组出现 null 元素必须抛 SchemaError")


@_case
def case_new_entry_defaults() -> None:
    entry = new_entry(
        uid="0123456789abcdef",
        group_id="fedcba9876543210",
        slot=0,
        source_file="a.mca",
        loc=_NAME_LOC,
        original="Hello",
    )
    assert entry["parts"] == ["Hello"], "parts 必须由 original 派生且恒为 1 段"
    assert entry["ref"] == "Hello", "E1：ref 默认等于 original"
    assert entry["status"] == "todo", "loc 有效时默认 todo"
    unsupported = new_entry(
        uid="0123456789abcdee",
        group_id="fedcba9876543211",
        slot=0,
        source_file="a.mca",
        loc=None,
        original="X",
    )
    assert unsupported["status"] == "unsupported", "E5：loc=null 默认 unsupported"
    for bad in ({"parts": ["a", "b"]}, {"hints": {"segments": 1, "width": "none", "terms": []}}):
        payload = {
            "uid": "0123456789abcdee",
            "group_id": "fedcba9876543211",
            "slot": 0,
            "source_file": "a.mca",
            "loc": _NAME_LOC,
            "original": "Hello",
        }
        payload.update(bad)
        try:
            new_entry(**payload)
        except EntriesError:
            pass
        else:
            raise AssertionError(f"{bad} 必须被 new_entry 拒绝")


@_case
def case_canon_is_deterministic() -> None:
    first = canon({"b": 1, "a": "中文"})
    second = canon({"a": "中文", "b": 1})
    assert first == second, "canon 必须与键顺序无关"
    assert b" " not in first, "canon 不得含分隔空格"
    assert "中文".encode("utf-8") in first, "canon 必须 ensure_ascii=False"


@_case
def case_load_save_roundtrip() -> None:
    payload = _payload([_sign_entry(0, "Hello"), _name_entry()])
    with tempfile.TemporaryDirectory() as tmpdir:
        path = pathlib.Path(tmpdir) / "entries.json"
        save(path, payload)
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), "不得写 BOM"
        assert "Hello".encode("utf-8") in raw, "不得转义非 ASCII"
        assert b'"stable_keys"' in raw, "顶层必须写 stable_keys（D17）"
        back = load(path)
    assert back == payload, "往返后内容必须一致"
    assert set(back["stable_keys"]) == {entry["uid"] for entry in back["entries"]}, (
        "stable_keys 的键集合必须与 entries 的 uid 一一对应"
    )


@_case
def case_payload_records_stable_keys() -> None:
    payload = new_payload()
    assert payload == {"schema": 2, "entries": [], "stable_keys": {}}, "4.1 最小实例不符"
    first = _sign_entry(0, "To open the gate")
    second = _name_entry(0, "Magic Wand", 3)
    append(payload, first)
    payload["entries"].append(second)  # `record` 只登记稳定键，不负责追加条目
    key_str = record(payload, second)
    assert payload["stable_keys"][first["uid"]] == stable_key_str(stable_key(first)), (
        "record 必须写入该条的稳定键序列化串"
    )
    assert key_str == stable_key_str(stable_key(second)), "record 必须回传序列化串"
    assert "\t" not in key_str and "\n" not in key_str, "序列化串必须可安全作为 TSV 列"
    assert key_str.startswith("["), "稳定键序列化必须保持数组形状"
    validate_schema(payload)

    # D17 ②：少一条 ⇒ SchemaError
    dropped = dict(payload, stable_keys=dict(payload["stable_keys"]))
    del dropped["stable_keys"][first["uid"]]
    try:
        validate_schema(dropped)
    except SchemaError as exc:
        assert "一一对应" in str(exc), f"缺条报错不符: {exc}"
    else:
        raise AssertionError("stable_keys 少一条必须抛 SchemaError")

    # D17 ②：多一条 ⇒ SchemaError
    surplus = dict(payload, stable_keys=dict(payload["stable_keys"]))
    surplus["stable_keys"]["ffffffffffffffff"] = '["x",0]'
    try:
        validate_schema(surplus)
    except SchemaError as exc:
        assert "一一对应" in str(exc), f"多条报错不符: {exc}"
    else:
        raise AssertionError("stable_keys 多一条必须抛 SchemaError")


@_case
def case_line_key_requires_identity_context() -> None:
    entry = _line_entry(0, "say hello")
    try:
        stable_key(entry)
    except EntriesError as exc:
        assert "行骨架" in str(exc) or "pattern_key" in str(exc), f"缺参报错不符: {exc}"
    else:
        raise AssertionError("line_key 缺 pattern_key / hit_no 必须抛 EntriesError")
    key = stable_key(entry, "deadbeef", 0)
    assert key == ["d/f.mcfunction", "deadbeef.0#0"], f"行身份取值错误: {key}"
    other = stable_key(entry, "deadbeef", 1)
    assert key != other, "hit_no 变则行身份必须变（4.5 性质 4）"
    payload = _payload([_line_entry(0, "say hello")], pattern_key="deadbeef", hit_no=0)
    assert payload["stable_keys"][payload["entries"][0]["uid"]] == stable_key_str(key), (
        "line_key 条目落盘后必须能凭 stable_keys 复原行身份"
    )
    validate_schema(payload)


@_case
def case_book_group_ignores_slot() -> None:
    prefix = {"source_file": "d/book.nbt", "block_pos": [1, 2, 3], "field_path": "pages[0]"}
    groups = {make_group_id("book", **prefix) for _ in range(3)}
    assert len(groups) == 1, f"同一本书的 3 页必须同组（D20 去 slot）: {groups}"
    other = make_group_id(
        "book", source_file="d/book.nbt", block_pos=[1, 2, 9], field_path="pages[0]"
    )
    assert other not in groups, "不同书必须不同组"
    pages = [
        new_entry(
            uid=make_uid(
                "d/book.nbt",
                ["d/book.nbt", "book", 0, page],
                page,
            ),
            group_id=next(iter(groups)),
            slot=page,
            source_file="d/book.nbt",
            block_pos=[1, 2, 3],
            field_path=f"pages[{page}]",
            loc=_NAME_LOC,
            original=f"page {page}",
            hints={"segments": 1, "width": "book", "terms": [], "context": ""},
            status="todo",
        )
        for page in range(3)
    ]
    assert check_group_collision(pages) == [], "正常 book 组 slot 0..2 连续，不得判撞车"


def _book_page_entry(field_path: str, slot: int, **extra: object) -> dict:
    """D39 夹具：一本成书的一页（`carrier="book"`，`block_pos` / `chunk` 齐备）。"""
    payload = {
        "uid": "0" * 16,
        "group_id": "g",
        "slot": slot,
        "source_file": "w/r.1.0.mca",
        "chunk": [4, 1],
        "block_pos": [579, 147, 29],
        "field_path": field_path,
        "loc": {"type": "nbt_path", "carrier": "book"},
        "original": "page",
        "hints": {"segments": 1, "width": "book", "terms": [], "context": ""},
        "status": "todo",
    }
    payload.update(extra)
    return new_entry(**payload)


def _uid_of(entry: Mapping[str, object], **kwargs: object) -> str:
    """按 4.2 公式现算 uid（`stable_key` + `make_uid`，不依赖 `_emit_*` 写入的值）。"""
    key = stable_key(entry, kwargs.get("pattern_key"), kwargs.get("hit_no"))  # type: ignore[arg-type]
    return make_uid(str(entry["source_file"]), key, int(entry["slot"]))  # type: ignore[arg-type]


@_case
def case_d39_book_keeps_container_index() -> None:
    """D39：同一容器放两本书（`Items[0]` / `Items[1]`）时 uid 必须不同。

    真图 `r.1.0.mca` 的 `block_entities[9]` 就是一个箱子里两本成书，两本的第 0 页
    路径只差 `Items[0]` / `Items[1]`；`parent_path()` 会把所有下标剥光 ⇒ 键相同、
    `slot` 又都是 0 ⇒ uid 撞车（`entries.SchemaError: uid 重复`）。路径照抄真图。
    """
    prefix = "block_entities[9].{}.components.minecraft:written_book_content.pages[{}]"
    first = _book_page_entry(prefix.format("Items[0]", 0), 0)
    second = _book_page_entry(prefix.format("Items[1]", 0), 0)
    third = _book_page_entry(prefix.format("Items[0]", 1), 1)
    first_uid, second_uid, third_uid = _uid_of(first), _uid_of(second), _uid_of(third)
    assert first_uid != second_uid, (
        f"同一容器两本书的第 0 页不得同 uid: {first_uid}"
    )
    assert len({first_uid, second_uid, third_uid}) == 3, "三页（含同书第 1 页）uid 必须互不相同"
    # 稳定键必须保住容器下标：只去末尾页下标，其余原样
    key = stable_key(first)
    assert key[2] == "block_entities[9].Items[0].components.minecraft:written_book_content.pages", (
        f"book 稳定键只该去末尾页下标: {key[2]}"
    )
    # 幂等：同路径重复构造 ⇒ 同 uid
    assert _uid_of(_book_page_entry(prefix.format("Items[0]", 0), 0)) == first_uid, "必须幂等"
    # `block_pos = null` 的退化分支同样要保住容器下标
    loose_a = _book_page_entry("Offers.Recipes[0].sell.pages[0]", 0, block_pos=None, chunk=None)
    loose_b = _book_page_entry("Offers.Recipes[1].sell.pages[0]", 0, block_pos=None, chunk=None)
    assert _uid_of(loose_a) != _uid_of(loose_b), "无 block_pos 时也必须按容器下标分开"


@_case
def case_d41_uid_matrix_after_stem_change() -> None:
    """D41：路径词干改成「只去末尾下标」后，各类载体的 uid 变化面必须**逐条钉死**。

    **原用例名 `case_d39_non_book_uids_unchanged`，原断言是「非 book 载体 uid 一个都不许
    变」**。那条在第二张真图上不成立也无法成立：`CustomName` / `item_name` / `lore` 之类
    的路径里带容器下标（`Items[0]`、`Entities[0]`、`extra[0]`），剥光就与兄弟撞车
    ⇒ `scan` 整盘中止。于是本用例改成**矩阵**：哪些变、哪些不变，一个个钉住。

    实测对照（旧值 → 新值）：

    | 载体 / 路径形态 | 旧 uid | 新 uid | 结论 |
    | --- | --- | --- | --- |
    | `sign` `block_entities[5].front_text.messages[0]` | `240673e7c7b13b53` | 同 | **不变**（`side` 分支） |
    | `sign` `…messages[1]` | `78559ac8b0e65889` | 同 | **不变** |
    | `name` `block_entities[0].custom_name` | `3900ef97f893ef26` | `b988d5e76c08b336` | **变**（路径含 `[0]`） |
    | `text` `block_entities[0].CustomName` | `f8bf9232dd62d183` | `e6f56a88642b3c9b` | **变**（同上） |
    | `cmd_component`（行身份） | `c1483f73508716f9` | 同 | **不变**（行骨架 + hit_no） |

    真图 2208 条告示牌与全部命令行条目因此**一条都不漂**；会漂的只有「路径里含容器下标」
    的那批（箱子里的 `custom_name` / `lore` / `item_name`、实体的 `CustomName`、复合组件的
    `extra[i]`）——这是「挪格复用译文」与「同容器多对象必须可区分」不可兼得时，选后者的
    必然代价，已写进 `SKILL.md` 的「已知限制」。
    """
    sign_slot0 = _sign_entry(0, "Alpha")
    sign_slot1 = _sign_entry(1, "Beta")
    assert sign_slot0["uid"] == "240673e7c7b13b53", f"告示牌 slot0 uid 变了: {sign_slot0['uid']}"
    assert sign_slot1["uid"] == "78559ac8b0e65889", f"告示牌 slot1 uid 变了: {sign_slot1['uid']}"

    # `name` / `text`：D41 起路径里的容器下标进键 ⇒ uid 必然变（旧值写在上面的表里）
    name_entry = _name_entry(0, "Magic Wand", 0)
    assert name_entry["uid"] == "b988d5e76c08b336", (
        f"name 载体 uid 与 D41 口径不符: {name_entry['uid']}"
    )

    text_entry = new_entry(
        uid="0" * 16,
        group_id="g",
        slot=0,
        source_file="w/r.0.0.mca",
        chunk=[0, 0],
        block_pos=[10, 64, 10],
        field_path="block_entities[0].CustomName",
        loc={"type": "nbt_path", "carrier": "text"},
        original="Hello",
        status="todo",
    )
    assert _uid_of(text_entry) == "e6f56a88642b3c9b", (
        f"text 载体 uid 与 D41 口径不符: {_uid_of(text_entry)}"
    )
    text_key = stable_key(text_entry)
    assert text_key[2] == "block_entities[0].CustomName", (
        f"text 载体的键必须保住容器下标: {text_key[2]}"
    )

    # 行身份类（`cmd_component`）不读 `field_path` ⇒ 一个都不许变
    cmd_entry = new_entry(
        uid="0" * 16,
        group_id="g",
        slot=0,
        source_file="dimensions/minecraft/overworld/region/r.0.2.mca",
        chunk=None,
        block_pos=[579, 147, 29],
        field_path="block_entities[9].Command",
        loc={"type": "cmd_component", "carrier": "component"},
        original="[CARETAKERIO] hi",
        status="todo",
    )
    assert _uid_of(cmd_entry, pattern_key="abc123", hit_no=1) == "c1483f73508716f9", (
        f"cmd_component uid 变了（D34 基线会丢映射）: {_uid_of(cmd_entry, pattern_key='abc123', hit_no=1)}"
    )


@_case
def case_d39_book_group_splits_per_container() -> None:
    """D39：`book` 的 `group_id` 必须按**容器内第几格**分开，同书多页仍同组。

    只靠 `block_pos` 时，一个箱子 / 一只村民里的多本书共用一个 `group_id`，
    `scan._apply_group_collisions()` 会把它们静默标成 `unsupported`（不漏声的漏翻）。
    真图那一对路径照抄：`block_entities[9].Items[0]` 与 `Items[1]`，同 `block_pos`。
    """
    template = "block_entities[9].{}.components.minecraft:written_book_content.pages[{}]"

    def gid(item: str, page: int) -> str:
        return make_group_id(
            "book",
            source_file="w/r.1.0.mca",
            block_pos=[579, 147, 29],
            field_path=template.format(item, page),
        )

    def entry_of(item: str, page: int) -> dict:
        path = template.format(item, page)
        entry = _book_page_entry(path, page, group_id=gid(item, page))
        entry["uid"] = make_uid("w/r.1.0.mca", stable_key(entry), page)
        return entry

    first_book, second_book = gid("Items[0]", 0), gid("Items[1]", 0)
    assert first_book != second_book, f"同容器两本书不得同组: {first_book}"
    assert gid("Items[0]", 0) == gid("Items[0]", 1), "同一本书的多页必须同组（D20 去 slot）"
    pair = [entry_of("Items[0]", 0), entry_of("Items[1]", 0)]
    assert len({str(item["uid"]) for item in pair}) == 2, "两条 uid 也必须不同（D39 稳定键那一半）"
    assert check_group_collision(pair) == [], (
        f"同容器两本书不得判撞车（否则会被静默置 unsupported）: {check_group_collision(pair)}"
    )
    # `block_pos = null` 的退化分支同样按容器下标分开（`Offers.Recipes[0]` / `[1]`）
    loose_a = make_group_id(
        "book", source_file="w/e.nbt", field_path="Offers.Recipes[0].sell.pages[0]"
    )
    loose_b = make_group_id(
        "book", source_file="w/e.nbt", field_path="Offers.Recipes[1].sell.pages[0]"
    )
    assert loose_a != loose_b, f"无 block_pos 时也必须分开: {loose_a} / {loose_b}"
    assert loose_a == make_group_id(
        "book", source_file="w/e.nbt", field_path="Offers.Recipes[0].sell.pages[3]"
    ), "退化分支同样只去末尾页下标"


@_case
def case_d39_group_ids_unchanged_for_other_types() -> None:
    """D39 的另一半：`face` / `line` / `single`（含 `cmd_component`）分组逐条不变。

    真图 2208 条告示牌与 D34 基线里已翻的命令条目都按这些分组，`group_id` 一变就丢映射。
    """
    assert (
        make_group_id(
            "face",
            source_file="w/r.0.0.mca",
            chunk=[0, 0],
            block_pos=[10, 64, 10],
            side="front_text",
        )
        == "234b868e35e0f5df"
    ), "face（block_pos 分支）group_id 变了"
    assert (
        make_group_id(
            "face", source_file="d/x.nbt", field_path="block_entities[0].front_text.messages[0]"
        )
        == "1ac7e88ac62418b6"
    ), "face（block_pos=null 退化分支）group_id 变了"
    assert (
        make_group_id("line", source_file="w/f.mcfunction", skeleton="abc", hit_no=1)
        == "057412d1dcf98bfa"
    ), "line 分支 group_id 变了（cmd_component 命令条目也走这里）"
    assert (
        make_group_id("single", source_file="w/r.0.0.mca", stable_key=["a"], slot=0)
        == "cdc4ea8b4a4a3811"
    ), "single 分支 group_id 变了"


@_case
def case_b1_conf_field_and_schema2() -> None:
    """B1-2：`conf` 字段（可选、封闭枚举、缺省 high）与 `schema` 升 2。

    政策是**不做向下兼容**：旧 `entries.json`（schema 1）直接报「重跑 scan」，
    不猜 `conf`。`conf` 不进 `REQUIRED_FIELDS`（可选），出现时必须落在枚举内。
    """
    assert CONF_VALUES == ("high", "low"), f"conf 枚举必须是 (high, low): {CONF_VALUES}"
    assert SCHEMA_VERSION == 2, "schema 必须为 2（B1-2）"
    assert "conf" not in REQUIRED_FIELDS, "conf 必须可选，不得进 REQUIRED_FIELDS"
    order = list(FIELD_ORDER)
    assert order.index("hints") < order.index("conf") < order.index("status"), (
        f"FIELD_ORDER 里 conf 必须夹在 hints 与 status 之间: {order}"
    )

    entry = _sign_entry(0, "Welcome to")
    assert entry["conf"] == "high", f"new_entry 必须写缺省 conf=high: {entry['conf']}"
    assert list(entry) == [name for name in FIELD_ORDER], f"输出顺序必须按 FIELD_ORDER: {list(entry)}"
    assert conf_of(entry) == "high", "缺省档必须是 high"
    assert conf_of({}) == "high", "缺 conf 字段一律当 high（老条目不受影响）"
    assert conf_of({"conf": None}) == "high", "conf=null 一律当 high"
    assert conf_of({"conf": "low"}) == "low"
    assert conf_of({"conf": "LOW"}) == "low", "大小写不敏感"
    assert conf_of({"conf": " low "}) == "low", "前后空白不敏感"
    assert conf_of({"conf": "medium"}) == "high", "非法值一律回落 high（写侧才拦）"

    # 合法：conf=low 通过 schema 自检
    low_entry = _sign_entry(1, "the gate", conf="low")
    validate_schema(_payload([entry, low_entry]))
    # 非法：conf 不在枚举内必须抛 SchemaError
    bad = _sign_entry(1, "the gate")
    bad["conf"] = "medium"
    try:
        validate_schema(_payload_raw([bad]))
    except SchemaError as exc:
        assert "conf" in str(exc), f"报错文案必须点名 conf: {exc}"
    else:
        raise AssertionError("conf=medium 必须被 schema 拦下")

    # 顶层 schema：1 走「旧版」分支（文案含「重跑 scan」），其它值只说必须为 2
    payload = _payload([entry])
    payload["schema"] = 1
    try:
        validate_schema(payload)
    except SchemaError as exc:
        assert "重跑 scan" in str(exc), f"schema 1 的文案必须要求重跑 scan: {exc}"
    else:
        raise AssertionError("schema == 1 必须被拦下（不做向下兼容）")
    payload["schema"] = 3
    try:
        validate_schema(payload)
    except SchemaError as exc:
        assert "必须为 2" in str(exc), f"schema 3 的文案应说必须为 2: {exc}"
    else:
        raise AssertionError("schema == 3 必须被拦下")


@_case
def case_face_degenerate_branch_and_collision() -> None:
    # block_pos = null：两面同路径的牌都会落到同一 group_id（D20 去 slot 的代价）
    kwargs = {"source_file": "d/x.nbt", "field_path": "block_entities[0].front_text.messages[0]"}
    assert make_group_id("face", **kwargs) == make_group_id(
        "face", source_file="d/x.nbt", field_path="block_entities[1].front_text.messages[2]"
    ), "去下标后同路径的退化 face 必须同组（撞车由 scan 拦）"

    def degenerate(uid: str, slot: int, index: int) -> dict:
        return new_entry(
            uid=uid,
            group_id=make_group_id(
                "face",
                source_file="d/x.nbt",
                field_path=f"block_entities[{index}].front_text.messages[{slot}]",
            ),
            slot=slot,
            source_file="d/x.nbt",
            field_path=f"block_entities[{index}].front_text.messages[{slot}]",
            loc=dict(_SIGN_LOC),
            original=f"t{index}{slot}",
            hints={"segments": 1, "width": "sign_line", "terms": [], "context": ""},
            status="todo",
        )

    ok = [degenerate(f"00000000000000{s}", s, 0) for s in range(4)]
    assert check_group_collision(ok) == [], "同一面 4 槽（slot 0..3）不得判撞车"
    clash = ok + [degenerate("0000000000000100", 0, 1)]
    collisions = check_group_collision(clash)
    assert len(collisions) == 1, f"两面牌撞组必须报 1 条冲突: {collisions}"
    assert collisions[0]["group_id"] == make_group_id(
        "face", source_file="d/x.nbt", field_path="block_entities[0].front_text.messages[0]"
    ), "冲突清单必须带上撞车的 group_id"
    assert len(collisions[0]["members"]) == 2, "冲突清单必须列出两条成员 uid"
    assert "D20" in collisions[0]["reason"], "冲突必须指明 D20 撞车"


@_case
def case_carry_status_branches() -> None:
    """D19：三条状态分支（written→translated / kept 保留 / todo 不动）。"""
    sources = [
        ("To open the gate", {"translation": ["打开大门"], "status": "written"}),
        ("Welcome home", {"translation": ["欢迎回家"], "status": "accepted"}),
        ("----====----", {"status": "kept", "why": "protect:border"}),
        ("place the key", {}),
    ]
    old_entries = [_sign_entry(slot, text, **extra) for slot, (text, extra) in enumerate(sources)]
    new_entries = [_sign_entry(slot, text) for slot, (text, _extra) in enumerate(sources)]
    old_payload = _payload(old_entries)
    new_payload = _payload(new_entries)
    stats = carry(old_payload, new_payload)
    assert stats == {"carried_translation": 2, "carried_manual": 1, "missed": 1}, (
        f"搬运计数错误: {stats}"
    )
    written, accepted, kept, untouched = new_payload["entries"]
    assert (written["status"], written["why"]) == ("translated", None), (
        f"旧 written 必须归一为 translated + why=null，实际 {written['status']}/{written['why']}"
    )
    assert written["translation"] == ["打开大门"], "译文必须原样搬运"
    assert (accepted["status"], accepted["why"]) == ("translated", None), (
        f"旧 accepted 必须归一为 translated，实际 {accepted['status']}/{accepted['why']}"
    )
    assert (kept["status"], kept["why"]) == ("kept", "protect:border"), (
        f"kept 必须保留原状态与原 why，实际 {kept['status']}/{kept['why']}"
    )
    assert (untouched["status"], untouched["why"]) == ("todo", None), "旧 todo 无译文 ⇒ 新 todo"


@_case
def case_carry_moves_translation_and_manual() -> None:
    face_old = [
        _sign_entry(0, "To open the gate", translation=["打开大门"], status="translated"),
        _sign_entry(1, "", translation=[None], status="translated"),
        _sign_entry(2, "----====----", status="kept", why="protect:border"),
        _sign_entry(3, "place the key", status="todo"),
    ]
    old_payload = _payload(face_old)
    face_new = [
        _sign_entry(0, "To open the gate"),
        _sign_entry(1, ""),
        _sign_entry(2, "----====----"),
        _sign_entry(3, "place the key"),
    ]
    inserted = _name_entry(0, "New Item", 9)
    new_payload = _payload([inserted] + face_new)
    stats = carry(old_payload, new_payload)
    assert stats["carried_translation"] == 2, f"应搬 2 条译文，实际 {stats}"
    assert new_payload["entries"][1]["translation"] == ["打开大门"], "译文未搬"
    assert new_payload["entries"][2]["translation"] == [None], (
        "face 清空槽必须搬 [null] 凭据，不得回填为空串"
    )
    assert new_payload["entries"][2]["status"] == "translated", (
        "face 清空槽 [null] 凭据同样置 translated（D19）"
    )
    assert new_payload["entries"][3]["status"] == "kept", "人工 KEEP 未搬"
    assert new_payload["entries"][3]["why"] == "protect:border", "人工 why 未搬"
    assert stats["carried_manual"] == 1, "人工决定计数错误"
    assert new_payload["entries"][0]["translation"] is None, "未命中条目不得改动"
    assert stats["missed"] >= 1, "未命中必须计数"


@_case
def case_carry_not_by_index() -> None:
    old = _payload([_sign_entry(0, "Alpha", translation=["甲"], status="translated")])
    reordered = [
        _name_entry(0, "Other", 7),
        _sign_entry(0, "Alpha"),
    ]
    new = _payload(reordered)
    stats = carry(old, new)
    assert stats["carried_translation"] == 1, "顺序变化后仍须按稳定键搬中"
    assert new["entries"][1]["translation"] == ["甲"], "不得按下标对齐"
    assert new["entries"][0]["translation"] is None, "不同条目不得被误搬"


@_case
def case_prepare_replay_start_stages() -> None:
    """3.6：`rejected` 起 `translate`（清译文）、`syntax_bad` 起 `write`（留译文）。"""
    group_a = make_group_id("single", source_file="w/r.0.0.mca", stable_key=["a"], slot=0)
    group_b = make_group_id("single", source_file="w/r.0.0.mca", stable_key=["b"], slot=0)
    rows = [
        _sign_entry(0, "Alpha", group_id=group_a, status="rejected", why="V1"),
        _sign_entry(
            1, "Beta", group_id=group_b, translation=["乙"], status="syntax_bad", why="H1_LINE"
        ),
    ]
    payload = _payload(rows)
    first, second = payload["entries"]

    plan = prepare_replay(payload, [str(first["uid"])])
    assert plan["start"] == "translate", f"rejected 必须从 translate 起: {plan['start']}"
    assert (first["status"], first["why"], first["translation"]) == ("todo", None, None), (
        f"rejected 必须清译文并回 todo: {first['status']}/{first['why']}/{first['translation']}"
    )

    plan = prepare_replay(payload, [str(second["uid"])])
    assert plan["start"] == "write", f"syntax_bad 必须从 write 起: {plan['start']}"
    assert (second["status"], second["why"]) == ("accepted", None), (
        f"syntax_bad 必须保留译文并回 accepted: {second['status']}/{second['why']}"
    )
    assert second["translation"] == ["乙"], "起始 write 不得丢译文（不二次计费）"


@_case
def case_prepare_replay_group_expansion_and_errors() -> None:
    """3.6：整组扩展、重复 / 不存在 / 状态不合法一律报错并列出合法集合。"""
    face = make_group_id(
        "face", source_file="w/r.0.0.mca", chunk=[0, 0], block_pos=[10, 64, 10], side="front_text"
    )
    rows = [
        _sign_entry(0, "Alpha", group_id=face, translation=["甲"], status="written"),
        _sign_entry(1, "Beta", group_id=face, status="rejected", why="V2"),
        _sign_entry(
            2,
            "Gamma",
            group_id=make_group_id("single", source_file="w/r.0.0.mca", stable_key=["c"], slot=0),
            status="written",
            translation=["丙"],
        ),
    ]
    payload = _payload(rows)
    first, second, third = payload["entries"]

    plan = prepare_replay(payload, [str(second["uid"])])
    assert plan["groups"] == 1 and len(plan["expanded"]) == 2, f"必须整组扩展: {plan}"
    assert first["status"] == "accepted", "同组已写条目要回 accepted 一起重写"
    assert third["status"] == "written", "别的组一条都不许动"

    for bad, hint in (
        ([str(first["uid"]), str(first["uid"])], "重复"),
        (["deadbeefdeadbeef"], "不在 entries.json"),
        ([str(third["uid"])], "状态不在重放集合"),
    ):
        try:
            prepare_replay(payload, bad)
        except SchemaError as exc:
            assert hint in str(exc) or "合法集合" in str(exc), f"{hint} 的报错要能看懂: {exc}"
        else:
            raise AssertionError(f"{hint} 必须抛 SchemaError")


@_case
def case_d37_replay_accepts_todo() -> None:
    """D37：`todo` 入重放集合 —— 冒烟早退留 `todo` 的条目必须能再 `--only` 一次。

    现场：`run --only` 在冒烟阶段失败 ⇒ `translate` 早退、条目停在 `todo`（`cli` 在进
    流水线**之前**已做完重置）。此前 `todo` 不在 `REPLAY_STATUSES` 内 ⇒ 永久卡死。
    """
    group = make_group_id("single", source_file="w/r.0.0.mca", stable_key=["b"], slot=0)
    rows = [_sign_entry(0, "Beta", group_id=group, status="todo")]
    payload = _payload(rows)
    first = payload["entries"][0]
    assert "todo" in REPLAY_STATUSES, "D37：todo 必须属重放集合"
    plan = prepare_replay(payload, [str(first["uid"])])  # 不得抛 SchemaError
    assert plan["start"] == "translate", f"todo 必须从 translate 起: {plan['start']}"
    assert (first["status"], first["why"], first["translation"]) == ("todo", None, None), (
        f"todo 的重置必须是等价 no-op: {first['status']}/{first['why']}/{first['translation']}"
    )
    assert plan["translate_set"] == [str(first["uid"])], f"todo 要进 translate 集合: {plan}"


@_case
def case_d37_replay_rejects_written_and_accepted() -> None:
    """D37 的另一半：只放开 `todo`，`written` / `accepted` / `kept` / `skipped` 仍不可重放。"""
    group_a = make_group_id("single", source_file="w/r.0.0.mca", stable_key=["a"], slot=0)
    group_b = make_group_id("single", source_file="w/r.0.0.mca", stable_key=["c"], slot=0)
    group_c = make_group_id("single", source_file="w/r.0.0.mca", stable_key=["d"], slot=0)
    rows = [
        _sign_entry(0, "Alpha", group_id=group_a, status="written", translation=["甲"]),
        _sign_entry(1, "Gamma", group_id=group_b, status="accepted", translation=["丙"]),
        _sign_entry(2, "Delta", group_id=group_c, status="kept", translation=["丁"]),
    ]
    payload = _payload(rows)
    for index, status in enumerate(("written", "accepted", "kept")):
        uid = str(payload["entries"][index]["uid"])
        try:
            prepare_replay(payload, [uid])
        except SchemaError as exc:
            assert "状态不在重放集合" in str(exc), f"{status} 的报错要能看懂: {exc}"
        else:
            raise AssertionError(f"{status} 仍不可重放（D37 只放开 todo）")


@_case
def case_drop_rejects_by_uid() -> None:
    """3.6：被重放 uid 的旧 `rejects.json` 行移除，其它阶段的行原样保留。"""
    import tempfile as tempfile_mod  # noqa: PLC0415 - 仅本用例需要

    with tempfile_mod.TemporaryDirectory() as tmpdir:
        path = pathlib.Path(tmpdir) / "rejects.json"
        rows = [
            {"uid": "u1", "rule": "V1", "stage": "validate", "group_id": "g1"},
            {"uid": ["u2", "u3"], "rule": "CHUNK_SECTORS", "stage": "write", "group_id": "g2"},
            {"uid": "u9", "rule": "V3", "stage": "validate", "group_id": "g9"},
        ]
        write_stage_rejects(path, rows, "validate")
        assert drop_rejects(path, ["u1"]) == 1, "命中单条 uid 的行应移除 1 行"
        left = load_rejects(path)
        assert [row["uid"] for row in left] == [["u2", "u3"], "u9"], f"其余行必须原样保留: {left}"
        assert drop_rejects(path, ["u3"]) == 1, "组级汇总行按交集整行移除"
        assert [row["uid"] for row in load_rejects(path)] == ["u9"], "只剩无关行"
        assert drop_rejects(path, ["nobody"]) == 0, "没命中就一行都不动"


@_case
def case_p2_reset_statuses_by_state() -> None:
    """P2-2：按**状态**整组重置（`--retry-failed` / `--retry-rejected` 的唯一入口）。

    钉住三件事：

    * 只挑指定状态，且**自动扩到同组**（组内已 accepted 的兄弟一起回 `todo` 起点，
      否则半组待翻、半组已接受，`write` 侧会写出不一致的文件）；
    * 空集合**不抛**，返回全零结构（「上一轮全成功」是正常结果，不是用法错误）；
    * 重置语义与 `prepare_replay()` **逐字段相同**（它就是同一份实现）。
    """
    group = make_group_id("single", source_file="w/r.0.0.mca", stable_key=["a"], slot=0)
    other = make_group_id("single", source_file="w/r.0.0.mca", stable_key=["b"], slot=0)
    rows = [
        _sign_entry(0, "Alpha", group_id=group, status="translate_failed", why="translate:api"),
        _sign_entry(1, "Beta", group_id=group, translation=["乙"], status="accepted"),
        _sign_entry(2, "Gamma", group_id=other, translation=["丙"], status="written"),
    ]
    payload = _payload(rows)
    plan = reset_statuses(payload, ("translate_failed",))
    entries_list = payload["entries"]
    assert plan["uids"] == [str(entries_list[0]["uid"])], f"只该命中那一条: {plan['uids']}"
    assert plan["groups"] == 1, "只该命中一组"
    assert plan["start"] == "translate", f"translate_failed 必须从 translate 起: {plan['start']}"
    assert entries_list[0]["status"] == "todo", "失败条目必须回 todo"
    assert entries_list[0]["why"] is None and entries_list[0]["translation"] is None, (
        "重置必须清 why 与 translation"
    )
    assert entries_list[1]["status"] == "accepted", "同组兄弟条目回 accepted（不重调 API）"
    assert entries_list[2]["status"] == "written", "不同组的条目一个字都不该动"

    # 空集合：不抛、返回全零结构
    empty = reset_statuses(payload, ("capacity_rejected",))
    assert empty == {
        "uids": [],
        "groups": 0,
        "start": "",
        "expanded": [],
        "translate_set": [],
    }, f"空集合必须返回全零结构: {empty}"

    # 一次给多个状态
    payload2 = _payload(
        [
            _sign_entry(0, "Delta", status="rejected", why="V1"),
            _sign_entry(1, "Epsilon", status="capacity_rejected", why="CHUNK_SECTORS"),
            _sign_entry(2, "Zeta", status="todo"),
        ]
    )
    plan2 = reset_statuses(payload2, ("rejected", "capacity_rejected"))
    assert len(plan2["uids"]) == 2, f"两个状态都该命中: {plan2['uids']}"
    assert all(
        entry["status"] == "todo" for entry in payload2["entries"][:2]
    ), "两条都必须回 todo"
    assert payload2["entries"][2]["status"] == "todo", "todo 条目本就在起点，不受影响"


@_case
def case_i09_idle_pending_is_replayable() -> None:
    """I-09：`idle_pending` 必须能从两条路走掉 —— `--only` 与 `--retry-rejected`。

    现场：V5 的 (c) 档「待人工裁决」既不在 `REPLAY_STATUSES`（`--only` 报 SchemaError），
    也不在 `validate.RETRY_REJECTED_STATUSES`（`--retry-rejected` 空操作）⇒ 真图 12 条
    永久卡住，R35 永远不可能达标。它不是「已完成」（`written_noop` 才是），是「没结论」。
    """
    group = make_group_id("single", source_file="w/r.0.0.mca", stable_key=["c"], slot=0)
    rows = [_sign_entry(0, "Gamma", group_id=group, status="idle_pending")]
    payload = _payload(rows)
    first = payload["entries"][0]
    first["translation"] = ["Gamma"]  # 空转：译文 == 原文
    first["why"] = "V5"
    assert "idle_pending" in REPLAY_STATUSES, "I-09：idle_pending 必须属重放集合"
    assert "idle_pending" in REPLAY_FROM_TRANSLATE, "必须归「起始 translate」那一档"
    plan = prepare_replay(payload, [str(first["uid"])])  # 不得抛 SchemaError
    assert plan["start"] == "translate", f"idle_pending 必须从 translate 起: {plan['start']}"
    assert (first["status"], first["why"], first["translation"]) == ("todo", None, None), (
        f"重置必须清掉空转译文: {first['status']}/{first['why']}/{first['translation']}"
    )
    assert plan["translate_set"] == [str(first["uid"])], f"必须进重翻集合: {plan}"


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
    print("PASS entries")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
