"""`Entry` schema、身份生成与产物读写。

本模块是**身份与序列化口径的唯一实现处**：

* `canon()` —— 全项目唯一序列化口径（MUST）：`json.dumps(obj, ensure_ascii=False,
  sort_keys=True, separators=(',',':')).encode('utf-8')`。`uid` / `group_id` /
  `registry_hash` / `cache_key` / `group_cache_key` 全部走它，不得用默认 `json.dumps`。
* `make_uid()` ——  唯一公式 `sha256(canon([source_file, stable_key, slot]))[:16]`。
  `group_id` / `ref` / `original` / `translation` **都不是**输入（无循环定义）；
  `loc = null` 分支同样走这一条公式。
* `make_group_id()` —— 组类型表四类（`face` / `book` / `line` / `single`），
  不由 `uid` 派生，也不接受其它凑组条件。
* `stable_key()` —— 五档稳定键，任何一档都不含可变 `[n]` 下标；与 `carry()` 重扫搬运
  的对齐键同源、只一份实现。`line_key` / `cmd_*` / `loc = null` 三档的行身份依赖
  `detect` 现算的 `pattern_key` / `hit_no`，缺参直接抛错（不静默退化）。
  `nbt_path` / `json_string` 且 `block_pos = null` 的分档为
  `[source_file, chunk, 剥掉 [n] 的 field_path, slot]`；`chunk` 是稳定区块坐标
  （与 `block_pos` 分档同源，非 `.mca` 载体取 `None`），不是可变下标。
* `stable_key_str()` / `new_payload()` / `record()` / `append()` ——：稳定键
  **落盘**为 `entries.json` 顶层 `stable_keys`（`uid → 序列化串`），不进 `Entry`、
  不动 `field_path` / `hints`；从磁盘读回即可复原行身份。
* `check_group_collision()` ——：`book` / 无坐标 `face` 的 `group_id` 去 `slot`
  后的撞组拦截清单，供 `scan` 置 `unsupported` + 写 `manifest.scan_failures`。
* `cache_key()` / `group_cache_key()` —— 缓存键口径。
* `is_face_entry()` ——  组类型判据的唯一实现（与 `detect` 共用）。
* `carry()` ——  重扫搬运，按 `(source_file, stable_key, ref)` 三元组对齐；
  旧侧稳定键**只从旧 payload 的 `stable_keys` 取**，不重算、不按数组下标对齐；
  命中带译文即归一为 `translated` + `why = null`。
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import uuid
import warnings
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple

import layout
import sources

#: 短哈希长度（三处均为 16 位十六进制）。
HASH_LEN = 16

#: `STATUSES` 的 `status` 封闭枚举。
#:
#: 增补两个：
#: * `written_noop` —— 写回层**内容未变**（译文与原文逐字相同，源文件零字节变更）。
#: 与 `written`（真实字节变更）分账，`stats.write.written` 才是干净的覆盖率轴。
#: * `idle_pending` —— 空转里 (c) 档「待人工裁决」。**不是失败态**：不进五类失败计数、
#: 不进 `FAILED_STATUSES`，只作为空转验收门的输入。它**可以重放**：
#: 重翻一遍是唯一能自动收敛的处置。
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

#: `LOC_TYPES` 的 `loc.type` 封闭枚举。
LOC_TYPES: tuple = (
    "nbt_path",
    "lang_key",
    "cmd_component",
    "cmd_snbt",
    "line_key",
    "json_string",
)

#: 组类型封闭枚举（`Entry` 不存组类型字段）。
GROUP_TYPES: tuple = ("face", "book", "line", "single")

#: `--only` 的重放集合按状态迁移表分两档（起始阶段不同）。
#: `todo` 也归「起始 `translate`」——一次在冒烟阶段就早退的 `run --only` 会把条目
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

#: 起始阶段仍是 `translate`，但**只在 `--only` 显式点名时可重放**：写回之后发现错译。
#:
#: **绝不把这组塞进 `REPLAY_FROM_TRANSLATE`**：那个常量同时是 `translate` 的 agent
#: 候选集合（`translate._candidate_groups(agent=True)` 与 `dedup.DEDUP_QUEUE_STATUSES`
#: 都直接取它）。把 `written` 掺进去，等于每轮 `translate` 都把全图已写回条目重翻一遍
#: —— 一次全图重跑，且真实计费。这两件事的语义不同：一个是「谁还没翻完」，一个是
#: 「人点名要改哪一条」，混用一个常量迟早出事。
#:
#: `written_noop` **收录**：它也已经走完 `write`（源文件零字节变更），但同样可能译错，
#: 改译后的写回路径与 `written` 完全一致（锚点都在）。不收它才是真正的死路 ——
#: 唯一差别是它从来没写进去过字节，重放时 `apply` 会按新译文正常落盘。
REPLAY_FROM_CORRECTION: tuple = ("written", "written_noop")

#: 改口：`idle_pending` **收录**（(c) 档「待人工裁决」）。原来写的是「故意不收录，
#: 要重翻请走 `--retry-rejected`」—— 而它同时也不在 `RETRY_REJECTED_STATUSES` 里，
#: 两条路都是死路：实测 12 条既清不掉也重放不了，永远不达标。它不是「已完成」，
#: 只是「没得出结论」，重放（重翻一遍）正是唯一能自动收敛的处置。
#:
#: 三个来源不能合并（见 `REPLAY_FROM_CORRECTION` 的注释）：`--only` 接受它们的并集，
#: `translate` 的候选集合只认 `REPLAY_FROM_TRANSLATE`。
REPLAY_STATUSES: tuple = (
    REPLAY_FROM_TRANSLATE + REPLAY_FROM_WRITE + REPLAY_FROM_CORRECTION
)

#: `FIELD_ORDER` 的字段顺序；`save()` 按此顺序输出，便于人工比对。
#:
#: **schema 3 起不再有 `ref` / `parts` / `original_component`**：前两者实测
#: 29,630/29,630 条恒等于 `original`（`parts` 恒为 `[original]`），纯冗余；后者是
#: 整行命令，同一组内每条字面量各存一份（实测占单图 58%），改存 `containers.json`
#: 按 `group_id` 去重。
FIELD_ORDER: tuple = (
    "uid",
    "group_id",
    "slot",
    "source_file",
    "chunk",
    "block_pos",
    "field_path",
    "loc",
    "original",
    "translation",
    "hints",
    "conf",
    "status",
    "why",
    #: 续句并入标记（可选字段，旧产物没有）。`"sibling"` = 本槽文本已并入同容器
    # 相邻槽，写回时置空串。放在 `why` 之后、其余扩展字段之前。
    "null_slot",
    # 去重归属标记（可选字段，旧产物没有）。放在 `why` 之后、其余扩展字段之前。
    "dedup_role",
    "dedup_of",
    "dedup_key",
    #: 盘上现值锚点（可选字段，旧产物没有）：上一次**真正写进源文件**的那一版内层文本。
    #: 只服务 `apply.ref_current()` 的定位（写回后要补翻时，源里躺的是这一版，不是
    #: `original`）—— 不参与判分、不进任何缓存键。
    "written_value",
)

#: 必填字段。
REQUIRED_FIELDS: tuple = (
    "uid",
    "group_id",
    "slot",
    "source_file",
    "loc",
    "original",
    "translation",
    "hints",
    "status",
)

#: `hints.width` 允许取值：档位键或 `"none"`。
WIDTH_VALUES: frozenset = frozenset(layout.LIMITS) | {"none"}

#: `conf` 的封闭枚举 —— 这一条译文有多可信。
#: `high` = 正常派发；`low` = 判据拿不准（人名 / 未知专名 / 短标签歧义），
#: **不派发、不写回、单列给人看**。缺省 `high`（老条目与未标记条目照常走）。
CONF_VALUES: tuple = ("high", "low")

#: `entries.json` 的顶层 schema 版本。`2` 比 `1` 多一个可选字段 `conf`；
#: 按既定政策**不做向下兼容** —— 读旧文件直接报「重跑 scan」，不猜 `conf`。
#:
#: `3` 的落盘形态与 `2` 不同：删 `ref` / `parts`（恒等于 `original`）、
#: `original_component` 移进 `containers.json`（按 `group_id` 去重），另加若干
#: 体积压缩（`files` 下标、`loc` 短码、`contexts` 去重、默认值省略、字段短名、
#: `stable_keys` 与 `entries` 同序的平行数组）。**读出后一律还原成 schema 2 的
#: 内存形态**，上层判定函数不知道落盘形态 —— 见 `load()` / `_unpack_payload()`。
SCHEMA_VERSION = 3

#: `containers.json` 的 schema 版本（与 `entries.json` 同版本号，成对存在）。
CONTAINERS_FILE = "containers.json"

#: `entries.json` 与 `containers.json` 的**成对凭据**（两文件各写同一 id）。
#:
#: 为什么需要：两者是两次独立原子写，中间被 kill / 磁盘满会留下「entries 新、
#: containers 旧」。旧实现只查「containers 存在」与 `container_count > 0`，不校验
#: 是否同一代，之后 `apply._lex_map()` 找不到整行命令就**静默**退回 slot 定位 ——
#: 而 slot 在「纯空白余量被剔出已收列表」时会前移。一份混代产物
#: 因此可以全程「状态正常、报告正常」，写回却错位。
#:
#: 旧产物没有这个键（两边都是 `None`）⇒ 视为同代、照常读：不因此拒跑，只在
#: `save()` 之后的新产物上生效。
PAIR_ID_KEY = "pair_id"

#: 上一代条目表的备份后缀（`entries.json.bak` / `containers.json.bak`，同目录）。
#:
#: 两次原子写之间的窗口里，盘上唯一的完整一代就是这两个文件。固定名而非带代号的
#: 文件名：只需一代，且残留可以被一眼发现、被 `_backup_pair()` 自行修正。
BACKUP_SUFFIX = ".bak"

#: 组类型判据（唯一依据）。
_FACE_PATH = re.compile(r"(?:^|\.)(?:front_text|back_text)\.messages\[\d+\]$")
_INDEX = re.compile(r"\[\d+\]")
_TRAILING_INDEX = re.compile(r"\[\d+\]$")
#: `book` 组成员判据：路径末尾落在 `pages[n]`（数组文本键）。
_PAGES = re.compile(r"(?:^|\.)pages\[\d+\]$")
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

#: 对齐键用的元素（顺序即 `canon` 的顺序）。**不含 `ref`** —— 见 `align_key()`。
ALIGN_FIELDS = ("source_file", "stable_key")


class EntriesError(Exception):
    """条目结构或调用参数错误。"""


class SchemaError(EntriesError):
    """`entries.json` IO schema 自检不过（`rule=SCHEMA`）。"""

    def __init__(self, detail: str = "", rule: str = "SCHEMA") -> None:
        self.rule = rule
        self.detail = detail
        super().__init__(f"[{rule}] {detail}")


# --------------------------------------------------------------------------
# 序列化口径（唯一实现）
# --------------------------------------------------------------------------


def canon(obj: object) -> bytes:
    """MUST 序列化口径；全项目只此一份。"""
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _digest(payload: object) -> str:
    return hashlib.sha256(canon(payload)).hexdigest()


def _short(payload: object) -> str:
    return _digest(payload)[:HASH_LEN]


def strip_indices(path: str) -> str:
    """把 `a[3].b[12]` 归一为 `a.b`（稳定键不得含可变下标）。"""
    return _INDEX.sub("", path or "")


def stem_path(field_path: str | None) -> str:
    """稳定键的**路径词干**：只去掉**末尾**的 `[n]`，其余下标原样保留。

    ## 为什么不能剥掉全部下标（`strip_indices()`）

    `uid = sha256([source_file, stable_key, slot])`。而「同一个容器里有两个及以上结构相同
    的对象」在真存档里极其常见：箱子 `Items[0]` / `Items[1]`、实体列表 `Entities[0]` /
    `Entities[1]`、复合组件的 `extra[0]` / `extra[1]`。把下标全剥掉之后这些路径逐字相同，
    `slot` 又往往都是 0 ⇒ `uid` 撞车 ⇒ `validate_schema` 抛 `uid 重复` ⇒ **整盘 `scan`
    中止、一个条目都产不出**。

    实测一张 26.1.2 图（DataVersion 4790）：`region/r.0.-2.mca` 一个文件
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


#: `_book_container_path` 是历史别名：`book` 载体当初是唯一需要「保住容器下标」的载体（`Items[0]` / `Items[1]`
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
    """组类型判据：`face` 组的唯一实现（与 `detect` 共用）。"""
    loc = entry.get("loc")
    if not isinstance(loc, Mapping):
        return False
    if loc.get("type") != "nbt_path" or loc.get("carrier") != "sign":
        return False
    return _FACE_PATH.search(str(entry.get("field_path") or "")) is not None


#: `null_slot` 的封闭枚举。`"sibling"` = 本槽原文是短续句（`battlefield.`），
#: 语义已并入同容器的前一个槽，写回置空串而不是留英文。
NULL_SLOT_VALUES: tuple = ("sibling",)


def null_slot_allowed(entry: Mapping[str, object]) -> bool:
    """`translation` 允许出现 `None` 的唯一依据（schema 自检与 `apply` 共用）。

    两类：`face` 组（原有例外）与显式打了 `null_slot="sibling"` 的续句槽。
    后者必须在 `validate` 侧过 `_null_slot_covered()` 的结构判据，才会被写成空串 ——
    这里只回答「形状上是否合法」，不回答「该不该放行」。
    """
    if is_face_entry(entry):
        return True
    return entry.get("null_slot") in NULL_SLOT_VALUES


#: 会被玩家当成「标题 / 小标题」读的宽度档（`layout.LIMITS` 里的两档）。
_TITLE_WIDTHS: tuple = ("title", "subtitle")


def is_title_slot(entry: Mapping[str, object]) -> bool:
    """标题类槽位判据：这一行会被玩家读成标题，而不是正文。

    三类，与 `layout.LIMITS` 的显示口径对齐：

    * `carrier == "name"` —— 物品名 / 实体名 / 容器名，任何时候都当标题读；
    * `carrier in {"book", "sign"}` 且 `slot == 0` —— 成书第 0 页（书名页）、
      告示牌首行（标题牌的第一行）；
    * `hints.width in {"title", "subtitle"}` —— `/title` 与 `/subtitle` 的显示位。

    用途只有一个：`translate.build_body()` 给这类条目补发命中的术语，让模型知道
    「这一行的专名按术语表定译，不因为它是标题就留英文」。**不改写条目、不进
    `cache_key`**，纯请求体侧。
    """
    loc = entry.get("loc")
    if isinstance(loc, Mapping):
        carrier = loc.get("carrier")
        if carrier == "name":
            return True
        if carrier in ("book", "sign"):
            try:
                if int(entry.get("slot")) == 0:  # type: ignore[arg-type]
                    return True
            except (TypeError, ValueError):
                pass
    hints = entry.get("hints")
    if isinstance(hints, Mapping) and str(hints.get("width") or "") in _TITLE_WIDTHS:
        return True
    return False


# --------------------------------------------------------------------------
# 身份生成
# --------------------------------------------------------------------------


def make_uid(source_file: str, stable_key_value: Sequence[object], slot: int) -> str:
    """唯一 `uid` 公式：`sha256(canon([source_file, stable_key, slot]))[:16]`。"""
    if not isinstance(source_file, str) or not source_file:
        raise EntriesError("make_uid 需要非空 source_file")
    if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
        raise EntriesError("make_uid 需要非负整数 slot")
    if not isinstance(stable_key_value, (list, tuple)):
        raise EntriesError("make_uid 的 stable_key 必须是列表")
    return _short([source_file, list(stable_key_value), int(slot)])


def make_group_id(group_type: str, **kwargs: object) -> str:
    """组类型表四类的 `group_id` 生成；未知类型抛错。"""
    if group_type not in GROUP_TYPES:
        raise EntriesError(
            f"未知组类型 {group_type!r}；只允许 {list(GROUP_TYPES)}（不得另设凑组条件）"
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
        # block_pos = null：退化为「只去末尾下标」的 field_path（**不含 slot**）。
        # 不能用「剥光全部下标」的父路径：结构 NBT 里 `blocks[6158]` / `blocks[6159]`
        # 两面牌因此算出同一个 group_id、各占 slot 0..3 ⇒ E3 整盘 scan 中止。
        # `stem_path()` 只去末尾
        # `messages[n]`，容器下标保留 ⇒ 一面一组。
        field_path = _require(kwargs, "field_path")
        return _short([source_file, stem_path(str(field_path))])

    if group_type == "book":
        #: `book` 组**不含 slot**，稳定前缀必须唯一标识一本书。
        #
        # **不要给它加指纹合组**（我试过、已撤销）：`book` 组的 `slot` 是**页序号**
        #（同一本书的 0/1/2），两本不同的书页序号都从 0 起，按指纹合组后 E3
        #「group_id 内 slot 重复」立刻抛错；若按 `single` 那样唯一化 slot，则实测 46 本书
        # 的 `uid` 会集体漂移、已译缓存全部落空（`detect.emit` 里那段长注释写的就是这个）。
        # 对书的正确收益是**页内文本**拿到指纹（供 `single` 路径聚类用），不是合组。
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
        # **同款物品共用一组** —— 组键只由「文件 + 指纹」决定，与 `stable_key` /
        # `slot` 无关。这正是本项的目的：模型一次看到「同一件物品在 N 个箱子里」的
        # 全部出现，译名才会一致（实测 6 条 `Научный труд` 是同一本村民卖的书）。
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

    前缀必须能分开**同一容器里的多本书**（`Items[0]` / `Items[1]`、
    `Offers.Recipes[0]` / `Recipes[1]`）。只靠 `block_pos` 不够 —— 一个箱子 / 一只
    村民就是同一个 `block_pos`，两本的第 0 页会落进同一个 `group_id`，随后被
    `scan._apply_group_collisions()` **静默标成 `unsupported`**（比崩更糟）。
    故 `block_pos` 分支与退化分支都追加 `_book_container_path()`：它只去掉末尾页下标，
    同一本书的多页仍同组（「去 slot」语义不变）。

    `field_path` 分支还要带 `chunk`：实体成书（`Entities[0]`）按区块读写，
    同一个 `.mca` 里不同 chunk 的**同名路径是两本不同的书**，不区分就是页 0 撞车。
    `chunk` 为 `None`（结构 NBT / 数据包里的书）时不带，组键与旧产物逐字节一致。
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
        stem = _book_container_path(str(field_path))
        chunk = kwargs.get("chunk")
        # 同一 `.mca` 内不同 chunk 的 `Entities[0]` 是**不同的书**：chunk 必须进组前缀，
        # 否则页序号 0 相撞 ⇒ 两次 `validate_schema` 抛 E3、整盘中止（实测 5 本成书分布
        # 在 5 个 chunk 上）。`chunk is None`（结构 NBT / 数据包）保持旧值，组键逐字节不变。
        return ["field_path", list(chunk), stem] if chunk is not None else ["field_path", stem]
    raise EntriesError("book 组缺少稳定前缀（block_pos / entity_id / field_path 三选一）")


def stable_key(
    entry: Mapping[str, object],
    pattern_key: str | None = None,
    hit_no: int | None = None,
) -> List[object]:
    """五档稳定键。

    `line_key` / `cmd_component` / `cmd_snbt` 与 `loc = null` 三档取「行身份」，
    必须由 `detect` 现算的 `pattern_key`（行骨架哈希）与 `hit_no`（该骨架第几次
    出现）传入；缺参 ⇒ 抛 `EntriesError`，**不得静默退化为含 `field_path` 的猜测键**
    （「行身份」）。这两个值本身按设计不持久化 —— 持久化的是算好的
    `stable_key` 序列化串（见 `stable_key_str` / `record`）。

    路径词干（`nbt_path` / `json_string`）取 `stem_path()`：**只去末尾** `[n]`，保留
    容器下标。它不是「不变」的（物品挪格会变），但这是必须的取舍 —— 剥光下标会让
    「同容器多对象」的路径失去区分度 ⇒ `uid` 撞车 ⇒ 整盘 `scan` 中止。详见
    `stem_path()`。

    `nbt_path` / `json_string` 且 `block_pos = null` 的分档为
    `[source_file, chunk, 路径词干, slot]`。`chunk` 是区块坐标（不是可变下标，与
    `block_pos` 分档同源），用于分开**同一 `.mca` 内不同 chunk**、但路径词干与 `slot`
    都相同的实体条目（实测 `Entities[0].CustomName` 在多个 chunk 各出现一次）。
    非 `.mca` 载体 `chunk = null`，仍是确定值。
    `uid` 公式不变：仍只有 `sha256([source_file, stable_key, slot])[:16]`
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
                "必须由 detect 传入 pattern_key 与 hit_no"
            )
        return [source_file, str(pattern_key), int(hit_no), slot]

    if not isinstance(loc, Mapping):
        raise EntriesError("loc 必须是对象或 null")
    loc_type = loc.get("type")
    if loc_type not in LOC_TYPES:
        raise EntriesError(f"未知 loc.type {loc_type!r}")

    if loc_type in ("nbt_path", "json_string"):
        # 路径词干一律走 `stem_path()`（只去末尾下标），**不再按 carrier 分流**：
        # 全剥下标会让「同容器多对象」的 uid 撞车、整盘中止（实测某图
        # 558 处重复），见 `stem_path()` 的注释。唯一的例外是告示牌面 —— 它的身份就是
        # `front_text` / `back_text` **两面**，行号由 `slot` 承载，实测 2208 条告示牌的
        # uid 必须逐条不变。
        block_pos = entry.get("block_pos")
        if block_pos is not None:
            chunk = entry.get("chunk")
            side = side_of(str(field_path) if field_path else None)
            stem = side if side is not None else stem_path(field_path)  # type: ignore[arg-type]
            position = [stem, slot]
            return [_as_list(chunk), list(block_pos), *position]  # type: ignore[arg-type]
        # 区块坐标入键，分开同一 `.mca` 内不同 chunk 的同结构实体。
        # `chunk` 是稳定坐标，不是可变 `[n]` 下标；非 `.mca` 载体取 null。
        return [source_file, _as_list(entry.get("chunk")), stem_path(field_path), slot]  # type: ignore[arg-type]

    if loc_type == "lang_key":
        return [source_file, field_path or ""]

    # line_key / cmd_component / cmd_snbt：行身份 = 行骨架哈希.hit_no#slot
    if pattern_key is None or hit_no is None:
        raise EntriesError(
            f"{loc_type} 条目的行身份只能由 detect 现算，"
            "必须传入 pattern_key（行骨架哈希）与 hit_no"
        )
    return [source_file, f"{pattern_key}.{int(hit_no)}#{slot}"]


def stable_key_str(key: Sequence[object]) -> str:
    """`stable_key` 的序列化文本。

    单行、无 Tab / 换行，可安全作为 `overrides.tsv` 的列值；与 `canon()` 同口径
    （`ensure_ascii=False, sort_keys=True, separators=(',',':')`），全项目只此一份。
    """
    if not isinstance(key, (list, tuple)):
        raise EntriesError("stable_key_str 需要列表")
    return canon(list(key)).decode("utf-8")


def new_payload() -> dict:
    """合法最小实例：`{"schema": 3, "entries": [], "stable_keys": {}}`。"""
    return {"schema": SCHEMA_VERSION, "entries": [], "stable_keys": {}}


def conf_of(entry: Mapping[str, object]) -> str:
    """该条的置信档，返回 `"high"` / `"low"`（缺省 `high`）。

    唯一实现：`translate` 的候选集合、`apply` 的写回集合、`report` 的审计口径
    都调这里，三处不各写一份判定。大小写与空白宽松：`"LOW"` / `" low "` 都算 low。
    """
    return "low" if str(entry.get("conf") or "").strip().lower() == "low" else "high"


#: `hints` 的四个**恒定/缺省**键与它们的默认值。落盘时不写这些值，读回时由
#: `hints_of()` 补齐 —— 全仓凡「`.get("hints")` 后直接取这几个键」的地方都应改调
#: `hints_of()`，否则落盘压缩后会 `KeyError`。
HINTS_DEFAULTS: dict = {
    "segments": 1,
    "width": "none",
    "terms": [],
    "context": "",
}


def hints_of(entry: Mapping[str, object]) -> dict:
    """`hints` 的规范化读取口径：四个缺省键补默认值，其余键原样保留。

    **唯一读入口**。落盘的 `hints` 只写非默认值（`context` 另走去重表，
    见 `_pack_payload()`），所以直接 `entry["hints"]["width"]` 会 `KeyError`；
    凡判定逻辑要读 `hints`，都调这里。

    返回**新 dict**（不是 `entry["hints"]` 的引用）—— 调用方可以就地改（`translate`
    往副本里塞 `terms` / `ui_label` 正是这么用的），不影响条目本体。
    """
    stored = entry.get("hints")
    hints = dict(HINTS_DEFAULTS)
    hints["terms"] = []  # 防止共享同一个可变列表
    if isinstance(stored, Mapping):
        hints.update(stored)
    return hints


def record(
    payload: dict,
    entry: Mapping[str, object],
    pattern_key: str | None = None,
    hit_no: int | None = None,
) -> str:
    """把该条算好的稳定键写入顶层 `stable_keys[uid]`，返回序列化串。

    由 `scan` 在**建条目时立即调用**，不得延后到 `check` / `write` 补算（MUST）。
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
    """组内成员的区分依据（`face` 按 `block_pos` + `side`，`book` 按稳定前缀）。

    追加第三档：带 `hints.item_fingerprint` 的条目按**完整路径 + 位置**区分。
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
        return stable_key_str(["path", stem_path(field_path)])
    if _PAGES.search(field_path):
        if block_pos is not None:
            return stable_key_str(["block_pos", list(block_pos)])
        return stable_key_str(["path", stem_path(field_path)])
    return ""


def check_group_collision(entries_of_payload: Iterable[Mapping[str, object]]) -> List[dict]:
    """`book` / 无坐标 `face` 去 `slot` 后的撞组拦截清单。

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
                            "稳定前缀相同的两条不同条目落入同一 group_id（去 slot 后撞车）"
                        ),
                    }
                )
                break
            seen[marker] = uid
    return collisions


def align_key(entry: Mapping[str, object], key_str: str | None = None) -> str:
    """搬运对齐键：`canon([source_file, stable_key_str])`。

    **不含 `ref`**：`ref` 是 `original` 的副本，写回后源里已是译文 ⇒ 新条目 `ref` 也是
    译文 ⇒ 带上它对齐必然全 missed。身份只由 `source_file` + `stable_key` 决定，
    后者的行骨架哈希与字面量取值无关（`cmdkit.skeleton()` 把内容换成哨兵）。
    实测 16763 条真图产物：`(source_file, stable_key)` 零撞键；模拟「写回后重扫」
    对齐命中 16763/16763（含 `ref` 时为 0/16763）。

    `key_str` 由调用方给出（`carry` 从 `stable_keys` 映射取，**不重算**）；
    未给出且该条属行身份档位时 `stable_key()` 会抛错 —— 这是有意的，避免
    静默用猜测键对齐。与 `overrides.tsv` 第一列同源（见 `classify.overrides_key`）。
    """
    resolved = key_str if key_str is not None else stable_key_str(stable_key(entry))
    return canon(
        [
            entry.get("source_file"),
            resolved,
        ]
    ).decode("utf-8")


def cache_key(
    entry: Mapping[str, object],
    prompt_version: str,
    model: str,
    glossary_hash: str,
) -> str:
    """单条缓存键；`loc = null` 时 `loc.type` 取字符串 `"unsupported"`。

    **schema 3 起 `parts` 已不再落盘**（它恒等于 `[original]`，逐字节相同），这里改取
    `[entry["original"]]` —— 与旧 `parts` 值逐字节一致，所以 `cache.sqlite` 不失效。
    改这里必须重新核对「哈希输入与旧版逐字节相同」，否则全图重翻。
    """
    loc = entry.get("loc")
    loc_type = loc.get("type") if isinstance(loc, Mapping) else "unsupported"
    hints = entry.get("hints") or {}
    return _short(
        [
            [entry.get("original")],
            hints.get("width"),
            # `width_px` 变则渲染预算变、译文长度要求变 ⇒ 必须进缓存键。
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
    """组级缓存键：组内按 `slot` 升序取 `cache_key` 再哈希。只此一份。"""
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
    #: `original_component`（整条命令）**不落盘**（改存 `containers.json`），但内存形态
    #: 里仍挂在这 —— `detect` / `apply` / `validate` / `scan` / `report` 的读点都按它写。
    #: 出现时必须是字符串（`None` 由「字段不存在」表达）。
    _check_optional(entry, "original_component", (str,), "字符串")
    _check_optional(entry, "why", (str,), "字符串")
    #: `null_slot` 是可选字段（不进 REQUIRED_FIELDS），出现时必须落在封闭枚举内
    _check_optional(entry, "null_slot", (str,), "字符串")
    if "null_slot" in entry and entry["null_slot"] is not None:
        if entry["null_slot"] not in NULL_SLOT_VALUES:
            raise SchemaError(
                f"{where}.null_slot 必须是 {list(NULL_SLOT_VALUES)} 之一，"
                f"实际 {entry['null_slot']!r}"
            )

    #: `conf` 是可选字段（不进 REQUIRED_FIELDS），出现时必须落在封闭枚举内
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
            raise SchemaError(f"{where}.loc.type 不在载体类型枚举内: {loc.get('type')!r}")
        if not isinstance(loc.get("carrier"), str) or not loc.get("carrier"):
            raise SchemaError(f"{where}.loc.carrier 必须是非空字符串（载体名）")

    status = entry.get("status")
    if status not in STATUSES:
        raise SchemaError(f"{where}.status 不在状态枚举内: {status!r}")
    # loc = null ⟺ status = unsupported
    if loc is None and status != "unsupported":
        raise SchemaError(f"{where} 违反 E5：loc = null 时 status 必须为 unsupported")
    if loc is not None and status == "unsupported":
        raise SchemaError(f"{where} 违反 E5：status = unsupported 时 loc 必须为 null")

    #: **schema 3 起没有 `parts` / `ref`**：逐行建模下 `parts` 恒为 `[original]`、
    #: `ref` 恒等于 `original`（实测 29,630/29,630 条全等），纯冗余字段。译文长度
    #: 因此固定为 1，不再需要与 `parts` 长度对齐。
    translation = entry.get("translation")
    if translation is not None:
        if not isinstance(translation, list):
            raise SchemaError(f"{where}.translation 必须是数组或 null")
        if len(translation) != 1:
            raise SchemaError(
                f"{where}.translation 长度必须恒为 1（逐行建模），实际 {len(translation)}"
            )
        for element in translation:
            if element is not None and not isinstance(element, str):
                raise SchemaError(
                    f"{where}.translation 元素必须是 str 或 null，实际 {type(element).__name__}"
                )
        if any(element is None for element in translation) and not null_slot_allowed(entry):
            # null 仅在 face 组合法；另追加 `null_slot="sibling"` 的续句槽。
            # validate 阶段按 rule=V1 判「有没有被前槽覆盖」，读文件时的结构自检只拦
            # 形状上根本不成立的（末尾「entries.py IO schema 自检」）。
            raise SchemaError(
                f"{where}.translation 出现 null 元素但该条既非 face 组、"
                f"也没有 null_slot 标记"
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
            f"{where}.hints.width 必须是宽度档位键或 \"none\"，实际 {hints.get('width')!r}"
        )
    terms = hints.get("terms")
    if not isinstance(terms, list) or not all(isinstance(item, str) for item in terms):
        raise SchemaError(f"{where}.hints.terms 必须是字符串数组")
    if not isinstance(hints.get("context"), str):
        raise SchemaError(f"{where}.hints.context 必须是字符串")
    # `hints.width_px` 是**可选**字段（不进 REQUIRED_FIELDS）—— 逐实例的像素行宽，
    # 只有 `text_display` 这类实例自带 `line_width` 的载体才写。出现时必须为正整数；
    # 不写 `null`（`None` 由「字段不存在」表达，避免扰动既有条目的 hints 字节）。
    # `hints.item_fingerprint` 是**可选**字段（物品结构指纹）。出现时必须是非空字符串；
    # 它同时参与 `group_id` 计算，所以只由 `detect` 在物品名条目上写。
    if "item_fingerprint" in hints:
        fingerprint = hints.get("item_fingerprint")
        if not isinstance(fingerprint, str) or not fingerprint:
            raise SchemaError(
                f"{where}.hints.item_fingerprint 必须是非空字符串（物品指纹）"
            )
    if "width_px" in hints:
        width_px = hints.get("width_px")
        if (
            not isinstance(width_px, int)
            or isinstance(width_px, bool)
            or width_px <= 0
        ):
            raise SchemaError(
                f"{where}.hints.width_px 必须是正整数（逐实例行宽），实际 {width_px!r}"
            )
    # `hints.wrap` / `hints.wrap_char` 是**可选**字段：值在 NBT 里被一层引号
    # 整包（`'"a good potion"'`），`detect` 剥掉后把原形态记在这里，`apply` 写回时补回。
    # 两者必须成对出现 —— 只有 `wrap` 没有 `wrap_char` 时写回无从知道用哪种引号。
    if "wrap" in hints:
        if hints.get("wrap") != "quote":
            raise SchemaError(
                f"{where}.hints.wrap 只能是 \"quote\"，实际 {hints.get('wrap')!r}"
            )
        if "wrap_char" not in hints:
            raise SchemaError(f"{where}.hints.wrap 必须与 wrap_char 成对出现")
    if "wrap_char" in hints:
        if hints.get("wrap_char") not in ("'", '"'):
            raise SchemaError(
                f"{where}.hints.wrap_char 只能是 \"'\" 或 '\"'，实际 {hints.get('wrap_char')!r}"
            )
        if "wrap" not in hints:
            raise SchemaError(f"{where}.hints.wrap_char 必须与 wrap 成对出现")

    # `dedup_role` / `dedup_of` / `dedup_key` 是**可选**字段（去重前移）。旧产物
    # 没有它们，消费侧按 `primary` 处理，所以「三字段全缺」是合法的；一旦出现就必须
    # 自成一套：`alias` 必须指得出抄谁（`dedup_of` 非空组 id）且带着同键（`dedup_key`）。
    if any(name in entry for name in ("dedup_role", "dedup_of", "dedup_key")):
        role = entry.get("dedup_role")
        if role not in ("primary", "alias"):
            raise SchemaError(
                f'{where}.dedup_role 必须是 "primary" / "alias" 之一，实际 {role!r}'
            )
        dedup_key = entry.get("dedup_key")
        if not isinstance(dedup_key, str) or not dedup_key:
            raise SchemaError(f"{where}.dedup_key 在 dedup_role 出现时必须是非空字符串")
        if role == "alias":
            dedup_of = entry.get("dedup_of")
            if not isinstance(dedup_of, str) or not dedup_of:
                raise SchemaError(
                    f"{where}.dedup_role=alias 必须带非空 dedup_of（指向 primary 的 group_id）"
                )
        elif entry.get("dedup_of") is not None:
            raise SchemaError(
                f"{where}.dedup_role=primary 时 dedup_of 必须为 null，实际 {entry.get('dedup_of')!r}"
            )

    # `written_value` 是**可选**字段（写回锚点）。旧产物没有它 —— 「字段不存在」是合法的，
    # 只有「存在」时才校验类型（字符串或 null）。
    #
    # **不绑 status**：锚点描述的是**磁盘**（源文件里 `loc` 处那一版是什么），不是流水线
    # 状态。绑成「只能出现在 written / written_noop」会直接掐死重放 —— 重放要把条目退回
    # `translated` / `todo` 去重翻，而盘上仍然是上一轮写进去的那一版，锚点必须留着；
    # 同理 `validate` 之后 `accepted`、`write` 之后再 `accepted` 也都合法。
    if "written_value" in entry:
        anchor = entry.get("written_value")
        if anchor is not None and not isinstance(anchor, str):
            raise SchemaError(
                f"{where}.written_value 必须是字符串或 null，实际 {type(anchor).__name__}"
            )


def _require_current_schema(payload: object) -> None:
    """顶层 `schema` 必须已经等于 `SCHEMA_VERSION`（`rule=SCHEMA`）。

    单独抽出来是为了**在解包之前**也能判：`load()` 先调本函数再解包，`validate_schema()`
    对内存形态再判一次。旧版 schema 的提示（「请重跑 scan」）必须可达 —— 解包先崩的话，
    人看到的是一句「条目缺 `f` 这类短键」，看不出该做什么。
    """
    if not isinstance(payload, Mapping):
        raise SchemaError("顶层必须是对象")
    schema = payload.get("schema")
    if schema == SCHEMA_VERSION:
        return
    if schema in (1, 2):
        raise SchemaError(f"entries.json 是旧版 schema {schema}，请重跑 scan")
    raise SchemaError(f"顶层 schema 必须为 {SCHEMA_VERSION}，实际 {schema!r}")


def validate_schema(payload: object) -> None:
    """顶层结构 + 每条 `Entry` + 顶层 `stable_keys` 自检（`rule=SCHEMA`）。

     的两条 MUST：`stable_keys` 必须存在且为 `uid → 非空字符串`；
    其键集合必须与 `entries` 的 `uid` 集合**一一对应**（多一条 / 少一条均判错）。
    """
    _require_current_schema(payload)
    entries = payload.get("entries")  # type: ignore[union-attr]
    if not isinstance(entries, list):
        raise SchemaError("顶层 entries 必须是数组")
    stable_keys = payload.get("stable_keys")
    if not isinstance(stable_keys, Mapping):
        raise SchemaError("顶层 stable_keys 必须是对象（uid → stable_key）")
    for uid, value in stable_keys.items():
        if not isinstance(uid, str) or not uid:
            raise SchemaError("stable_keys 的键必须是非空 uid 字符串")
        if not isinstance(value, str) or not value:
            raise SchemaError(f"stable_keys[{uid}] 必须是非空序列化串")
        if "\t" in value or "\n" in value or "\r" in value:
            raise SchemaError(
                f"stable_keys[{uid}] 不得含 Tab / 换行（要求可安全作为 TSV 列）"
            )

    seen: Dict[str, int] = {}
    groups: Dict[str, List[Tuple[int, str]]] = {}
    for index, entry in enumerate(entries):
        _check_entry(entry, index)
        uid = str(entry["uid"])
        if uid in seen:
            raise SchemaError(f"uid 重复: {uid}（entries[{seen[uid]}] 与 entries[{index}]）")
        seen[uid] = index
        groups.setdefault(str(entry["group_id"]), []).append(
            (int(entry["slot"]), str(entry["status"]))
        )
    for group_id, members in groups.items():
        # 撞组处置（`scan._apply_group_collisions()`）会把整组标 `unsupported`，而撞车的
        # 定义就是「同组同 slot 出现两条」⇒ 组内 slot 必然重复。`unsupported` 永不写回，
        # slot 唯一性只服务于「按 slot 定位回写」，对整组都不可写的组没有意义；不放行的话
        # 这条处置路径永远走不到落盘（修好后立刻撞 E3）。
        if all(status == "unsupported" for _slot, status in members):
            continue
        slots = [slot for slot, _status in members]
        if len(set(slots)) != len(slots):
            raise SchemaError(f"group_id {group_id} 内 slot 重复（E3）")

    missing = sorted(set(seen) - set(stable_keys))
    extra = sorted(set(stable_keys) - set(seen))
    if missing or extra:
        raise SchemaError(
            "stable_keys 与 entries 的 uid 集合必须一一对应："
            f"缺 {len(missing)} 条 {missing[:3]}，多 {len(extra)} 条 {extra[:3]}"
        )


# --------------------------------------------------------------------------
# 构造与读写
# --------------------------------------------------------------------------


def new_entry(**kwargs: object) -> dict:
    """按字段表构造并校验一条 `Entry`；`translation` 恒为长度 1 的数组。"""
    entry: dict = {
        "chunk": None,
        "block_pos": None,
        "field_path": None,
        "translation": None,
        "conf": "high",
        "why": None,
    }
    entry.update(kwargs)

    if "hints" not in entry:
        entry["hints"] = hints_of({})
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


#: 落盘时用短键名的字段（schema 3）。键名占条目体积约 25%，短名不影响语义。
_PACK_NAMES: dict = {
    "uid": "u",
    "group_id": "g",
    "slot": "s",
    "source_file": "f",
    "chunk": "c",
    "block_pos": "b",
    "field_path": "p",
    "loc": "l",
    "original": "o",
    "translation": "t",
    "hints": "h",
    "conf": "cf",
    "status": "st",
    "why": "w",
    "null_slot": "n",
    "dedup_role": "dr",
    "dedup_of": "do",
    "dedup_key": "dk",
    "written_value": "v",
}
_UNPACK_NAMES: dict = {v: k for k, v in _PACK_NAMES.items()}

#: `hints` 内的短键名。
_HINT_PACK: dict = {
    "width": "W",
    "context": "C",
    "width_px": "WP",
    "item_fingerprint": "IF",
    "terms": "T",
    "wrap": "WR",
    "wrap_char": "WC",
}
_HINT_UNPACK: dict = {v: k for k, v in _HINT_PACK.items()}

#: 落盘时可省略的字段与它们的默认值（省略后由 `load()` 还原）。
#:
#: 三类字段的区别决定还原时要补哪些键：
#:
#: * **必须补回**（`_RESTORE_ALWAYS`）：`conf` / `why` / `chunk` / `block_pos` /
#:   `field_path` —— 它们是 `_check_entry()` 与全仓读点的常规字段，缺键会让
#:   `entry["why"]` 这类下标读法 `KeyError`。补 `None` 与旧产物逐字节等价。
#: * **不补**（`null_slot` / `written_value`）：只在真有值时才有意义，缺键才是
#:   正确语义（`"null_slot" in entry` 本身就是判据）。
#:
#: 去重三字段（`dedup_role` / `dedup_of` / `dedup_key`）不在此列：`_check_entry()`
#: 要求「三字段一旦出现就必须自成一套」（`primary` 也要带 `dedup_key`），逐字段省
#: `dedup_of=null` 会把 `primary` 的成套结构打散。它们由 `_pack_payload()` 整体处理。
_PACK_DEFAULTS: tuple = (
    ("chunk", None),
    ("block_pos", None),
    ("field_path", None),
    ("conf", "high"),
    ("why", None),
    ("null_slot", None),
    ("written_value", None),
)

#: `_PACK_DEFAULTS` 里「读回时必须补回默认值」的那些（见上）。
_RESTORE_ALWAYS: frozenset = frozenset(
    {"chunk", "block_pos", "field_path", "conf", "why"}
)


def _containers_path(entries_path: pathlib.Path) -> pathlib.Path:
    """`entries.json` 的同级 `containers.json`。"""
    return entries_path.with_name(CONTAINERS_FILE)


def _key_to_parallel(value: object) -> object:
    """`stable_keys[uid]` 的序列化串 → 平行数组里的元素。

    正常情况是 `canon()` 产出的 JSON（`[[...],...]`）；`json.loads` 解析失败时
    **原样保留字符串**（不抛）—— 合成夹具与手工注入的占位键（如
    `"t05||synthetic||0"`）不是 JSON，但它们照样要能落盘、读回后逐字节还原。
    """
    if value is None:
        return None
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _pack_payload(payload: Mapping[str, object]) -> tuple:
    """内存形态（schema 2 口径）→ 落盘形态（schema 3）：`(entries_obj, containers_obj)`。

    ## 为什么压

    实测单图（29,630 条）原本 74.8 MB，其中 58% 是 `original_component` ——
    同一条命令被每个字面量各存一份副本。这不是「字段太多」，是**同一份数据存了多次**。
    压完 11 MB（−85%）。逐项收益见 `_pack_payload` 各步注释。

    ## 各步

    1. `ref` / `parts` 丢弃：实测 29,630/29,630 条恒等于 `original`，纯冗余。
    2. `original_component` 按 `group_id` 进 `containers.json`（实测 1:1，零冲突）。
    3. `source_file` → `files` 下标；`loc` → `locs` 下标。
    4. `hints.context` → `contexts` 下标（22,643 条非空、去重后仅 1,106 种）。
    5. `hints.item_fingerprint` → `fingerprints` 下标（14,454 条非空、仅 58 种）。
    6. 默认值省略（`chunk` / `block_pos` / `why` / `conf=high` / `slot=0` …）。
    7. `translation` 单元素数组折叠成裸串。**`[None]` 原样保留** —— 那是 face 清空槽
       的凭据，折叠成 `null` 会让 `apply_one()` 判「未翻译」并抛错（实测 84 条）。
    8. `stable_keys` 改成与 `entries` **同序**的平行数组：`uid` 已在条目里，不必重复。
    9. 全部字段改用短键名。

    ## 顺序约束

    `stable_keys` 的平行数组依赖 `entries` 的顺序，所以两者必须同一次写出、同一份
    顺序。`load()` 按同一条假定还原。
    """
    entries_list = list(payload["entries"])  # type: ignore[index]
    stable_keys = payload.get("stable_keys") or {}
    #: 整行命令：`scan` 阶段由 `detect.result()["containers"]` 汇集进来（按 `group_id`
    #: 已去重）；读回后 `load()` 把它们挂回每个条目的 `original_component`，
    #: 于是**再写回时**这一份仍是权威来源。两处都收，取并集。
    declared_containers = payload.get("containers")
    declared_containers = declared_containers if isinstance(declared_containers, Mapping) else {}

    files: List[str] = []
    file_index: Dict[str, int] = {}
    locs: List = []
    loc_index: Dict[tuple, int] = {}
    contexts: List[str] = []
    context_index: Dict[str, int] = {}
    fingerprints: List[str] = []
    fingerprint_index: Dict[str, int] = {}
    containers: Dict[str, str] = {}
    for group_id, line in declared_containers.items():
        if group_id and line:
            containers[str(group_id)] = str(line)

    packed: List[dict] = []
    for entry in entries_list:
        source_file = str(entry.get("source_file") or "")
        if source_file not in file_index:
            file_index[source_file] = len(files)
            files.append(source_file)

        loc = entry.get("loc")
        if isinstance(loc, Mapping):
            # `loc` 不是只有 `type` + `carrier`：`lang_key` 还带 `key` / `lang` /
            # `extension`（实测 7,622 条）。按**完整对象**去重，否则还原出来会丢字段、
            # 语言文件条目再也定位不到键。
            loc_key = json.dumps(dict(loc), ensure_ascii=False, sort_keys=True)
            if loc_key not in loc_index:
                loc_index[loc_key] = len(locs)
                locs.append(dict(loc))
            loc_value: object = loc_index[loc_key]
        else:
            loc_value = None

        hints = entry.get("hints")
        hints = hints if isinstance(hints, Mapping) else {}
        packed_hints: dict = {}
        # `segments` / `terms` 恒为 1 / []，不写（读侧 `hints_of()` 补）。
        width = hints.get("width")
        if width is not None and width != "none":
            packed_hints[_HINT_PACK["width"]] = width
        context = hints.get("context")
        if context:
            if context not in context_index:
                context_index[context] = len(contexts)
                contexts.append(context)
            packed_hints[_HINT_PACK["context"]] = context_index[context]
        width_px = hints.get("width_px")
        if width_px:
            packed_hints[_HINT_PACK["width_px"]] = width_px
        fingerprint = hints.get("item_fingerprint")
        if fingerprint:
            if fingerprint not in fingerprint_index:
                fingerprint_index[fingerprint] = len(fingerprints)
                fingerprints.append(fingerprint)
            packed_hints[_HINT_PACK["item_fingerprint"]] = fingerprint_index[fingerprint]
        terms = hints.get("terms")
        if terms:
            packed_hints[_HINT_PACK["terms"]] = list(terms)
        for name in ("wrap", "wrap_char"):
            if hints.get(name):
                packed_hints[_HINT_PACK[name]] = hints[name]

        group_id = str(entry.get("group_id") or "")
        component = entry.get("original_component")
        if component and group_id and group_id not in containers:
            containers[group_id] = str(component)

        out: dict = {"u": str(entry.get("uid") or "")}
        out["g"] = group_id
        slot = entry.get("slot")
        if slot:
            out["s"] = slot
        out["f"] = file_index[source_file]
        for name, default in _PACK_DEFAULTS:
            value = entry.get(name)
            if name == "conf" and value is not None and value == default:
                continue
            if value is None:
                continue
            out[_PACK_NAMES[name]] = value
        out["l"] = loc_value
        out["o"] = entry.get("original")
        # 单元素数组折叠成裸串；`[None]` 保留成数组（清空槽凭据）。
        translation = entry.get("translation")
        if isinstance(translation, list) and len(translation) == 1 and translation[0] is not None:
            out["t"] = translation[0]
        else:
            out["t"] = translation
        out["h"] = packed_hints
        # 去重三字段整体处理：`primary` 的 `dedup_of` 必然为 null（schema 强制），
        # 只写角色与键；`alias` 三者都要。
        role = entry.get("dedup_role")
        if role == "primary":
            out["dr"] = "primary"
            dedup_key = entry.get("dedup_key")
            if dedup_key is not None:
                out["dk"] = dedup_key
        elif role == "alias":
            out["dr"] = "alias"
            for name in ("dedup_of", "dedup_key"):
                value = entry.get(name)
                if value is not None:
                    out[_PACK_NAMES[name]] = value
        out["st"] = entry.get("status")
        packed.append(out)

    keys_parallel = [
        _key_to_parallel(stable_keys.get(str(entry.get("uid"))))
        for entry in entries_list
    ]

    entries_obj: dict = {
        "schema": SCHEMA_VERSION,
        "files": files,
        "locs": locs,
        "entries": packed,
        "stable_keys": keys_parallel,
        # 声明「本份产物应有几个 group 带整行命令」—— 供 `load()` 判
        # `containers.json` 是否**该**存在（缺件必须报错，不静默降级）。
        "container_count": len(containers),
    }
    if contexts:
        entries_obj["contexts"] = contexts
    if fingerprints:
        entries_obj["fingerprints"] = fingerprints
    containers_obj = {"schema": SCHEMA_VERSION, "lines": containers}
    return entries_obj, containers_obj


def _unpack_payload(entries_obj: Mapping[str, object], containers_obj: Mapping[str, object] | None) -> dict:
    """落盘形态（schema 3）→ 内存形态（schema 2 口径），供上层判定函数直接使用。

    **这是「落盘压缩」与「6000+ 行上层代码」之间的唯一接缝**：上层一行不改，
    全部按 `source_file` / `loc` 对象 / `translation` 数组 / `hints` 四件套写。
    """
    files = list(entries_obj.get("files") or [])  # type: ignore[arg-type]
    locs = list(entries_obj.get("locs") or [])  # type: ignore[arg-type]
    contexts = list(entries_obj.get("contexts") or [])  # type: ignore[arg-type]
    fingerprints = list(entries_obj.get("fingerprints") or [])  # type: ignore[arg-type]
    lines = (containers_obj or {}).get("lines") or {}

    packed_list = list(entries_obj.get("entries") or [])  # type: ignore[arg-type]
    keys_parallel = entries_obj.get("stable_keys")
    if isinstance(keys_parallel, Mapping):
        # 兼容：若给了 uid → key 字典形态（不该出现，但宁可认）。
        keys_parallel = [keys_parallel.get(str(item.get("u") or "")) for item in packed_list]

    entries_list: List[dict] = []
    stable_keys: Dict[str, str] = {}
    for index, packed in enumerate(packed_list):
        source_index = packed.get("f")
        if not isinstance(source_index, int) or not 0 <= source_index < len(files):
            raise SchemaError(f"entries[{index}].f 不是合法的 files 下标: {source_index!r}")
        loc_index = packed.get("l")
        loc_value: object = None
        if loc_index is not None:
            if not isinstance(loc_index, int) or not 0 <= loc_index < len(locs):
                raise SchemaError(f"entries[{index}].l 不是合法的 locs 下标: {loc_index!r}")
            stored_loc = locs[loc_index]
            if not isinstance(stored_loc, Mapping):
                raise SchemaError(f"locs[{loc_index}] 必须是对象")
            loc_value = dict(stored_loc)

        packed_hints = packed.get("h") if isinstance(packed.get("h"), Mapping) else {}
        hints = hints_of({})
        for short, value in packed_hints.items():  # type: ignore[union-attr]
            name = _HINT_UNPACK.get(short, short)
            if name == "context":
                if not isinstance(value, int) or not 0 <= value < len(contexts):
                    raise SchemaError(f"entries[{index}].h.contexts 下标越界: {value!r}")
                hints["context"] = contexts[value]
            elif name == "item_fingerprint":
                if not isinstance(value, int) or not 0 <= value < len(fingerprints):
                    raise SchemaError(f"entries[{index}].h.fingerprints 下标越界: {value!r}")
                hints["item_fingerprint"] = fingerprints[value]
            else:
                hints[name] = value

        entry: dict = {"uid": str(packed.get("u") or ""), "group_id": str(packed.get("g") or "")}
        entry["slot"] = packed.get("s", 0)
        entry["source_file"] = files[source_index]
        # 只在落盘真有该键时才还原；`_RESTORE_ALWAYS` 里的常规字段补回默认值
        # （`conf` 补 `"high"`、其余补 `None`）—— 与旧产物逐字节等价，且避免
        # `entry["why"]` 这类下标读法 `KeyError`。`null_slot` / `written_value`
        # 缺键才有意义（「存在」本身就是判据），不补。
        for name, default in _PACK_DEFAULTS:
            short = _PACK_NAMES[name]
            if short in packed:
                entry[name] = packed[short]
            elif name in _RESTORE_ALWAYS:
                entry[name] = default
        entry["loc"] = loc_value
        entry["original"] = packed.get("o")
        translation = packed.get("t")
        if isinstance(translation, (str, list)) or translation is None:
            entry["translation"] = translation if isinstance(translation, list) or translation is None else [translation]
        else:
            entry["translation"] = translation
        entry["hints"] = hints
        role = packed.get("dr")
        if role is not None:
            entry["dedup_role"] = role
        # `dedup_of` / `dedup_key` 走 `_PACK_DEFAULTS` 之外的独立还原（见 `_pack_payload()`）：
        # 它们在 `_PACK_NAMES` 里有短键，但不在 `_PACK_DEFAULTS` 里，所以要单独取。
        for name in ("dedup_of", "dedup_key"):
            short = _PACK_NAMES[name]
            if short in packed:
                entry[name] = packed[short]
        entry["status"] = packed.get("st")
        group_id = entry["group_id"]
        component = lines.get(group_id) if isinstance(lines, Mapping) else None
        if component is not None:
            entry["original_component"] = str(component)
        entries_list.append(_order(entry))

        uid = entry["uid"]
        if isinstance(keys_parallel, list) and index < len(keys_parallel):
            key = keys_parallel[index]
            if key is not None:
                # 平行数组元素通常是解析后的 list；非 JSON 的占位键原样是字符串
                # （见 `_key_to_parallel()`），两种都还原成 `stable_keys` 的序列化串。
                stable_keys[uid] = key if isinstance(key, str) else stable_key_str(key)

    return {
        "schema": SCHEMA_VERSION,
        "entries": entries_list,
        "stable_keys": stable_keys,
    }


def load(path: str | pathlib.Path) -> dict:
    """读 `entries.json`（+ 同级 `containers.json`），还原成内存形态并过 schema 自检。

    `containers.json` 与 `entries.json` **必须成对存在**：前者承载整行命令
    （`original_component`），缺了它 `apply._lex_map()` 会退回 `slot` 定位 ——
    那正是「纯空白余量被剔出已收列表后 slot 前移」那个 bug 的成因，所以缺件
    一律报错，**不静默降级**。

    例外：整份产物里没有任何条目需要行命令（`original_component` 全空，例如纯资源包
    语言文件图）时，`containers.json` 可以不存在。
    """
    target = pathlib.Path(path)
    try:
        entries_obj = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EntriesError(f"entries.json 无法读取或解析: {target.name}: {exc}") from exc
    containers_path = _containers_path(target)
    containers_obj = None
    if containers_path.is_file():
        try:
            containers_obj = json.loads(containers_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise EntriesError(
                f"{CONTAINERS_FILE} 无法读取或解析: {containers_path.name}: {exc}"
            ) from exc
    # 顶层 schema **必须在解包之前**判：schema 2 落盘的是长键条目、没有 `files` 表，
    # `_unpack_payload()` 先崩在短键下标上，那句「旧版 schema N，请重跑 scan」就永远
    # 走不到。提示比一堆下标越界有用；而「旧产物会不会被覆盖」由 `scan` 决定
    # （读不出即停，不覆盖），不在本函数。
    _require_current_schema(entries_obj)
    payload = _unpack_payload(entries_obj, containers_obj)
    validate_schema(payload)
    # `container_count > 0` ⇒ 本该有 containers.json；缺件说明产物不完整 ——
    # 静默降级会让 `apply._lex_map()` 悄悄退回 `slot` 定位，重现「余量被剔后
    # slot 前移」那个 bug，所以必须报错让人重扫。
    expected = entries_obj.get("container_count")
    if containers_obj is None and isinstance(expected, int) and expected > 0:
        raise EntriesError(
            f"缺少 {CONTAINERS_FILE}（应有 {expected} 条整行命令），产物不完整，请重跑 scan"
        )
    # 成对凭据：两份必须是同一代（见 `PAIR_ID_KEY`）。旧产物两侧都缺 ⇒ 视为同代。
    # 判序排在「缺件」之后：整份缺失的成因与文案已经由上面那条说清，这里只判「两份
    # 都在、但不同代」—— 那才是本键要挡的窗口。containers 本就该不存在的产物
    # （`expected == 0`）不参与判定。
    if containers_obj is not None:
        entries_pair = entries_obj.get(PAIR_ID_KEY)
        containers_pair = containers_obj.get(PAIR_ID_KEY)
        if entries_pair != containers_pair and (
            entries_pair is not None or containers_pair is not None
        ):
            raise EntriesError(
                f"产物代际不一致：{target.name} 的 {PAIR_ID_KEY}={entries_pair!r}，"
                f"{CONTAINERS_FILE} 的是 {containers_pair!r}"
                "（两次原子写之间有中断）。整行命令与条目已不是同一轮扫描，请重跑 scan"
            )
    return payload


def save(path: str | pathlib.Path, payload: Mapping[str, object]) -> None:
    """写 `entries.json` + 同级 `containers.json`（schema 3 落盘形态）；写前过 schema 自检。

    **两件必须同时写出**：`entries.json` 是主体，`containers.json` 存按 `group_id`
    去重的整行命令。写入口径紧凑（无缩进）—— 这两个文件是机器产物，`indent=2`
    实测让 74.8 MB 里多出 9.8 MB 纯空白，且无人逐行阅读。

    两份各写同一个 `pair_id`（见 `PAIR_ID_KEY`）：两次原子写之间若被中断，下一轮
    `load()` 报「代际不一致」，`scan` 据此从 `.bak` 恢复上一代（见 `restore_backup()`）。
    写前先备份：窗口里唯一完整的一代是「上一代」，它必须留在盘上才有得退。
    """
    validate_schema(payload)
    entries_obj, containers_obj = _pack_payload(payload)
    pair_id = uuid.uuid4().hex
    entries_obj = dict(entries_obj, **{PAIR_ID_KEY: pair_id})
    containers_obj = dict(containers_obj, **{PAIR_ID_KEY: pair_id})
    target = pathlib.Path(path)
    _backup_pair(target)
    sources.atomic_write_text(
        target, json.dumps(entries_obj, ensure_ascii=False, separators=(",", ":")) + "\n"
    )
    sources.atomic_write_text(
        _containers_path(target),
        json.dumps(containers_obj, ensure_ascii=False, separators=(",", ":")) + "\n",
    )


def _backup_path(path: pathlib.Path) -> pathlib.Path:
    """某份产物对应的 `.bak`。"""
    return path.with_name(path.name + BACKUP_SUFFIX)


def _remove_quietly(path: pathlib.Path) -> None:
    try:
        os.unlink(sources.fs_path(path))
    except FileNotFoundError:
        pass


def _backup_pair(target: pathlib.Path) -> None:
    """把现存的条目表对复制成 `.bak`；原件不存在的连 `.bak` 一起清掉。

    备份只在 `save()` 建新代之前跑，且两份都在任何写之前完成 —— 所以「正式名读不出」
    必然发生在「两份 `.bak` 都已写好」之后。中途被打断（只备份了一份）不会留下跨代的
    备份对：那时正式名还没动过，`load()` 照样能读。
    """
    for path in (target, _containers_path(target)):
        if path.is_file():
            sources.atomic_copy(path, _backup_path(path))
        else:
            _remove_quietly(_backup_path(path))


def discard_old(path: str | pathlib.Path) -> None:
    """丢弃整份条目表对（正式名 + `.bak`）；`scan --discard-old` 是唯一调用点。

    `.bak` 一并删：留着它，下一次中断「恢复」回来的正是刚被丢弃的那一代。
    """
    target = pathlib.Path(path)
    for item in (target, _containers_path(target)):
        _remove_quietly(item)
        _remove_quietly(_backup_path(item))


def restore_backup(path: str | pathlib.Path) -> dict:
    """用同目录 `.bak` 对恢复上一代并读回；不可用时抛 `EntriesError` 说明原因。

    只在「正式名读不出」时有意义：调用方是重扫，它读到代际不一致 / 解析失败才会来。
    两份 `.bak` 必须同代 —— 跨代的一对不可能出现在这个位置（见 `_backup_pair()`）。
    """
    target = pathlib.Path(path)
    containers = _containers_path(target)
    pairs = ((target, _backup_path(target)), (containers, _backup_path(containers)))
    pair_ids: List[object] = []
    for _real, backup in pairs:
        if not backup.is_file():
            raise EntriesError(f"没有上一代备份：{backup.name} 不存在")
        try:
            loaded = json.loads(backup.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise EntriesError(f"上一代备份 {backup.name} 读不出: {exc}") from exc
        pair_ids.append(loaded.get(PAIR_ID_KEY) if isinstance(loaded, Mapping) else None)
    if pair_ids[0] is None or pair_ids[0] != pair_ids[1]:
        raise EntriesError(
            f"上一代备份自身不同代（{pair_ids[0]!r} / {pair_ids[1]!r}）"
            "：不是同一次保存写出的两份，不能用于恢复"
        )
    for real, backup in pairs:
        sources.atomic_copy(backup, real)
    try:
        return load(target)
    except SchemaError as exc:
        raise EntriesError(f"上一代备份结构过旧或不全: {exc}") from exc


def loc_type(entry: Mapping[str, object]) -> str:
    """`loc.type`；`loc = null` 返回 `"null"`（`unsupported` 条目）。"""
    loc = entry.get("loc")
    if isinstance(loc, Mapping) and loc.get("type"):
        return str(loc["type"])
    return "null"


def read_json_map(path: str | pathlib.Path) -> dict:
    """容错读一个 JSON 对象：不存在 / 不可解析 / 根不是对象 ⇒ 一律空字典。

    口径同 `load_rejects`：读的时候不修文件，损坏的旧产物不该挡住本阶段写新行。
    """
    try:
        loaded = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def write_json(path: str | pathlib.Path, payload: object) -> None:
    """产物 JSON 落盘口径：UTF-8 无 BOM、`ensure_ascii=False`、缩进 2、末尾换行。

    走 `sources.atomic_write_text()`：这些文件都被别的阶段当**输入**读（`rejects.json` /
    `smoke.json` / `verify.cache.json`），写一半就等于把下游判定换成假值。
    """
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    sources.atomic_write_text(path, text + "\n")


# --------------------------------------------------------------------------
# `rejects.json` 写入口径
# --------------------------------------------------------------------------

#: 拒收行的**作用域**：`entry` = 一条条目一行，`group` = 整组聚合成一行。
#:
#: 老产物曾经靠 `uid` 的**类型**双关区分（`str` / `list[str]`），读的人必须先摸清
#: 「这行是数组吗」才知道在看什么，写的人也容易在同一处混着塞。现在 `uid` 恒为
#: `list[str]`（长度 1 = 单条），作用域只看 `scope` 字段。
REJECT_SCOPE_ENTRY = "entry"
REJECT_SCOPE_GROUP = "group"


#: `lists/` 下各份派生清单的**作用域**（写进文件首行的 `# scope: …`）。
#:
#: 现场：`done` / `by-design` / `override-keep` /
#: `v5-keep-candidates` / `idle-pending` 五份清单各记一部分，同一原文在不同文件里
#: 形态还不一样。读的人必须先摸清「这份是条目级还是组级、是判决还是待办」才能交叉
#: 比对 —— 而文件名从来不说。作用域写进文件首行，不靠文件名猜；`decisions.tsv` 是
#: 「该不该翻」的唯一入口，其余各份保留但标明分工。
#:
#: 只登记 `lists/` 下的文件；`replay.txt`（产物目录根）不在此列。
LIST_SCOPES = {
    "decisions": "条目级 · 待人工裁决（统一入口，含 建议 列）",
    "override-candidates": "条目级 · 可直接贴进 overrides.tsv 的 `text:` KEEP 行",
    "codename-keep-candidates": "条目级 · 疑似打码串（可直接贴进 overrides.tsv 的 `text:` KEEP 行）",
    "mixed-residue": "条目级 · 中英混排待裁决（不阻断交付）",
    "idle-pending": "条目级 · 待裁决（按原文分组）",
    "projection-defect": "条目级 · 工具缺陷（请求投影里没有可译文本，重翻无效）",
    "stalled": "条目级 · 停派工（同一原因连续失败到上限，重发零收益）",
    "v5-keep-candidates": "条目级 · 疑似署名（按原文分组，可贴进 glossary.tsv）",
    "keep-candidates": "条目级 · 裁决（署名 / 品牌 / 罗马数字 / 纯格式串：整串要不要译）",
    "done": "条目级 · 译文与源内现值逐条相等",
    "by-design": "条目级 · 保留英文是正确结果（kept / skipped）",
    "inferred-invisible": "条目级 · 推断不可见（未核实，仅 `scoreboard:unreferenced`）",
    "override-keep": "条目级 · 人工 KEEP",
    "keep-decided": "条目级 · 候选表裁决「保留」（整串不译）",
    "done-groups": "组级 · 每个已完成组一行",
    "status": "条目级 · 诊断（只列非终态 / 空转待裁决 / 人工裁决保留；不含定位字段）",
    "digits-warn": "条目级 · 数字差异放行（warn 层，已写回，抽查用）",
}

#: `lists/status.tsv` 收录的状态（只读诊断面）。
#:
#: 为什么是**子集**：主 Agent 要回答「这一条现在什么状况」，以前只能开
#: `entries.json`（实测 160 MB+）—— 而那是明令禁止的。全表导出等于换个地方违反禁令，
#: 所以只留「还可能动」的那些：终态（`written` / `accepted` / `skipped` / `kept` 等）
#: 一句话就能说完，不需要逐条列。
STATUS_LIST_STATES: tuple = (
    "todo",
    "translate_failed",
    "rejected",
    "capacity_rejected",
    "ref_mismatch",
    "syntax_bad",
    "unsupported",
    "idle_pending",
)

#: 诊断清单路径（`translate` / `validate` 每轮重写）。
STATUS_FILE = "lists/status.tsv"


def write_status(out_dir: pathlib.Path, payload: Mapping[str, object]) -> int:
    """写 `lists/status.tsv`（只读诊断面），返回行数。

    一行一条：`uid` / `status` / `why` / 原文首 80 字。**不含 `source_file` /
    `field_path`**（子集清单不带定位字段）—— 这里回答的是「这条现在什么状况」，
    不是「它在哪」。

    收录三类：① `STATUS_LIST_STATES` 里的非终态；② 一切「还要人动手」的裁决态
    （`idle_pending` 已在 ① 里）；③ 人工裁决保留（`why == keep:candidate`，它们的
    实际效果是「整串不译」，需要能被查到，否则看起来像漏翻）。

    **空槽不逐条列**（`todo` + `why == face:empty-slot`）：那是「四槽全空的告示牌面，
    本来就没字」，不是待办。实测一张图 8794 条里空槽 2913 条、真待办 0 条 —— 逐条列出来
    等于把 2913 行噪声摆在「还剩什么没落定」的位置上，读者只会以为欠着一大批。
    它们的条数改在末尾用一行 `#` 注释报出（`#` 行读取方本来就跳），数据不丢也不吵。

    每轮重写（`translate` / `validate` 各写一次）：留着上一轮的会让人以为现在还那样。
    """
    rows: List[str] = []
    empty_slots = 0
    for entry in payload.get("entries") or []:  # type: ignore[union-attr]
        if not isinstance(entry, Mapping):
            continue
        status = str(entry.get("status") or "")
        why = str(entry.get("why") or "")
        if status not in STATUS_LIST_STATES and why != "keep:candidate":
            continue
        # 与 `apply._is_empty_slot()` 的前两条同判据（这里不查 `translation`：
        # 带了 `[null]` 凭据的空槽已不是 `todo`，落不到这个分支）。
        if status == "todo" and why == "face:empty-slot":
            empty_slots += 1
            continue
        original = str(entry.get("original") or "")
        original = original.replace("\t", " ").replace("\r", " ").replace("\n", " ")[:80]
        rows.append(
            f"{entry.get('uid')}\t{status}\t{why or '-'}\t{original or '-'}"
        )
    path = pathlib.Path(out_dir) / "lists" / "status.tsv"
    lines = scope_header("status") + [
        "uid\tstatus\twhy\t原文首 80 字"
    ] + rows
    if empty_slots:
        lines.append(f"# 另有 {empty_slots} 条空槽（四槽全空、本来就没字，不待办）")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(rows)


def scope_header(slug: str) -> List[str]:
    """`lists/<slug>.{txt,tsv}` 的首行作用域注释；未登记的文件返回空表。

    跨阶段统一：`validate` / `translate` 自己写的清单与 `report` 外置的清单都从这里
    取同一句话 —— 一句话写两处，迟早一份说「条目级」另一份说「组级」。
    """
    label = LIST_SCOPES.get(str(slug))
    return [f"# scope: {label}"] if label else []


def normalize_reject_row(row: Mapping[str, object]) -> dict:
    """把一行拒收归一成「`uid` 恒为 `list[str]` + `scope` 显式」的形态。

    * `uid` 是字符串（老产物 / 手写）⇒ 包成单元素数组；已是数组则逐项 `str()`；
    * `scope` 缺失或不合法 ⇒ 按 `uid` 长度补（1 ⇒ `entry`，>1 ⇒ `group`）。
      **写入口必须显式给 `scope`**：组里只有一条（`single` 组的整组失败）也是 `group`，
      长度判不出来。
    """
    item = dict(row)
    value = item.get("uid")
    if isinstance(value, (list, tuple)):
        item["uid"] = [str(uid) for uid in value]
    elif value is None:
        item["uid"] = []
    else:
        item["uid"] = [str(value)]
    scope = str(item.get("scope") or "")
    if scope not in (REJECT_SCOPE_ENTRY, REJECT_SCOPE_GROUP):
        scope = REJECT_SCOPE_GROUP if len(item["uid"]) > 1 else REJECT_SCOPE_ENTRY
    item["scope"] = scope
    return item


def load_rejects(path: str | pathlib.Path) -> List[dict]:
    """读 `rejects.json`：不存在 / 不可解析 / 根节点不是数组 ⇒ 一律当空清单。

    读的时候**不修文件**：损坏的旧产物不该挡住本阶段写新行（`stats.json` 同理）。
    返回的每一行都过一遍 `normalize_reject_row()`：老产物（`uid` 是字符串、没有
    `scope`）一读进来就是新形态，消费方不必再判类型；下一次任何阶段写回时顺带洗盘。

    **「返回空」≠「没有拒收」**：文件存在却解析不出来时会发一条 `RuntimeWarning`
    再返回空清单。`rejects_now` 是本函数的直接消费者，静默返空等于让一张不达标的图
    报「达标」。返回值保持 `[]` 而不抛，是因为 `report` 是只读收尾阶段 —— 硬错会让
    人连报告都拿不到。

    根治不在读侧：不可解析时返回空清单会掩盖真实拒收，因此该分支已加
    `RuntimeWarning`；而「坏文件不再产生」靠写入侧的 `write_stage_rejects()` 原子写。
    """
    target = pathlib.Path(path)
    if not target.is_file():
        return []
    try:
        loaded = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        warnings.warn(
            f"{target.name} 无法解析，按空清单处理（这可能掩盖真实拒收，"
            f"验收门的 rejects_now 会因此偏小）: {exc}",
            RuntimeWarning,
            stacklevel=2,
        )
        return []
    if not isinstance(loaded, list):
        return []
    return [normalize_reject_row(row) for row in loaded if isinstance(row, dict)]


#: 拒收**历史**的旁路文件（相对产物目录，**只追加、不重写**）。
#:
#: 两条通道分工，不得合并（依赖前者）：
#:
#: * `rejects.json` = **当前有效**的拒收（按阶段替换）—— `verify` 的
#: `rejects_now != 0 ⇒ 不达标` 读它；
#: * `lists/rejects-history.jsonl` = **留痕**：每一条被写下的拒收、以及每一次
#: 「这一阶段清掉了 N 条旧行」，都追加一行。没有它，「上一轮 9 条这一轮 0 条」
#: 到底是修好了还是被覆盖掉了，事后无从回答。
REJECTS_HISTORY = "lists/rejects-history.jsonl"

#: 历史保留行数的上限。这份文件只增不减，而读它的人问的是「上一轮为什么少了 N 条」——
#: 那只需要最近几轮，不是全史。不封顶时一张反复重跑的图能攒到几十万行，
#: `load_rejects_history()` 每次都整份读进内存，报告侧还会再列一遍。
#: 到 2 倍窗口才裁（裁到窗口），避免每轮追加都重写整份文件。
REJECTS_HISTORY_MAX_ROWS = 2000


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
        # 事件名由调用方给（`reject` / `idle_pending`）；缺省仍是 `reject`。
        # 旧实现恒定写 `reject`，把 V5 的 (c) 档「待人工裁决」记成「被拒收」。
        item["event"] = str(row.get("event") or "reject")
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
    _trim_rejects_history(history)


def _trim_rejects_history(history: pathlib.Path) -> None:
    """把历史裁到保留窗口：只丢最旧的行，最近几轮一条不动。

    裁完仍是原子写（`sources.atomic_write_text`）：中断在半截会留下一个读到一半的
    JSONL，而读侧对坏行只跳过 —— 于是「少了半份历史」看起来像「历史本来就这么长」。
    """
    try:
        lines = history.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    if len(lines) <= REJECTS_HISTORY_MAX_ROWS * 2:
        return
    try:
        sources.atomic_write_text(
            history, "\n".join(lines[-REJECTS_HISTORY_MAX_ROWS:]) + "\n"
        )
    except OSError:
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
    """按阶段替换写 `rejects.json`（**的唯一写入口径**）。

    规则：**写前丢弃 `stage == 本阶段` 的旧行，再追加本次产生的行；其它阶段的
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
    因为 `stage` 缺失而清不掉它）；顺带过一遍 `normalize_reject_row()`（`uid` 恒为
    `list[str]` + `scope`），所以任何一次写回都会把旧形态洗成新形态。
    """
    stage_name = str(stage)
    existing = load_rejects(path)
    kept = [row for row in existing if str(row.get("stage") or "") != stage_name]
    fresh: List[dict] = []
    for row in rows:
        item = normalize_reject_row(row)
        item["stage"] = stage_name
        fresh.append(item)
    target = pathlib.Path(path)
    # `event` 只进历史，**不许进 `rejects.json`**：`normalize_reject_row()` 会原样保留未知
    # 键，所以必须显式分两份 —— `fresh`（历史用，带 event）与 `clean`（落盘用，去掉 event）。
    # 这样 `rejects.json` 的行形态一个字段都不多、一个字段都不少。
    clean = [
        {key: value for key, value in item.items() if key != "event"} for item in fresh
    ]
    sources.atomic_write_text(
        target, json.dumps(kept + clean, ensure_ascii=False, indent=2) + "\n"
    )
    # **另一条通道**留痕（追加，不是重写）。`rejects.json` 的「按阶段替换」语义
    # 一个字都没改（`rejects_now` 依赖它）；这里只负责回答「为什么少了」。
    _append_rejects_history(target, stage_name, fresh, len(existing) - len(kept))


# --------------------------------------------------------------------------
#  `--only` 重放：分态处置
# --------------------------------------------------------------------------


def prepare_replay(payload: dict, uids: Sequence[str]) -> dict:
    """把 `--only` 集合（含同组扩展）重置到各自的**起始阶段**。

    规则（MUST，逐条照）：

    * `uid` 必须在当前 `entries.json` 里、且状态属重放集合（`REPLAY_STATUSES`）；
      不存在 / 重复 / 状态不合法 ⇒ `SchemaError` 并**列出合法集合**，不静默跳过、
      不自动改状态；
    * 命中条目自动扩展到**同 `group_id` 的全部条目**，整组一起重置；
    * 起始 `translate`（`rejected` / `capacity_rejected` / `translate_failed` / `todo` /
      `idle_pending`）
      ⇒ 清空 `translation` 与 `why`、置 `todo`（同组里已有译文的条目只回 `accepted`，
      不必重调 API）；`todo` 的重置是等价 no-op；
    * 起始 `translate` 的**改译档**（`written` / `written_noop`，`REPLAY_FROM_CORRECTION`）
      ⇒ 同上，但只对**点名的**那些 uid 生效（改译是人的裁决，不许顺带把整组重翻一遍）；
      同组其它已写回的兄弟条目只回 `accepted`（保留译文、不重调 API、不二次计费）。
      `written_value` **一律保留** —— 源文件里躺的是上一版译文，少了这个锚点
      `apply.ref_current()` 就认不出盘上现值，重放会全部判 `ref_mismatch`；
    * 起始 `write`（`syntax_bad`）⇒ **保留译文**、置 `accepted`、清 `why`
      （不重调 API、不二次计费）；
    * `ref_mismatch` **不在重放集合内**（根因是源已变，重放不重读原文），
      走常规 `scan` 由 `carry()` 搬运对齐。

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
            "；ref_mismatch 须走常规 scan"
        )

    groups = {str(by_uid[uid]["group_id"]) for uid in wanted}
    #: 点名集合：改译档（`written` / `written_noop`）只对**点名**的条目生效。
    #: 整组扩展的目的是「同组槽位一起重写一次」，不是「把兄弟条目的译文一并作废」——
    #: 一条错译改一个字，却让另外三条重新计费重翻，那是放大代价而不是修正错误。
    wanted_set = {str(uid) for uid in wanted}
    members = [
        entry for entry in payload["entries"] if str(entry.get("group_id")) in groups
    ]
    translate_set: List[str] = []
    for entry in members:
        status = str(entry.get("status"))
        correct = status in REPLAY_FROM_CORRECTION and str(entry["uid"]) in wanted_set
        if status in REPLAY_FROM_TRANSLATE or correct:
            entry["translation"] = None
            #: 译文清空 ⇒ 续句并入的凭据一并撤，否则重翻出来的正常译文会带着
            # 「可置空」标记进 write。
            entry.pop("null_slot", None)
            entry["why"] = None
            entry["status"] = "todo"
            #: `written_value` **不动**：它是「源文件里现在是哪一版」的唯一锚点。
            #: 清掉它，重放时 `apply.ref_current()` 面对的是一份自己改过的源，
            #: 每一条都会判 `ref_mismatch`（T6 那一批就是为这一步铺的地基）。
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
    """按**状态**收集条目，再整组重置回各自起始阶段（`--retry-failed` 用）。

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
    """移除 `rejects.json` 里属于被重放 uid 的旧记录（其余行原样保留）。

    `uid` 读进来已由 `load_rejects()` 归一为 `list[str]`，这里直接按集合
    求交集 —— 组级汇总行只要与重放集合有交集就整行移除（该组已被整组重置，
    留着旧汇总只会误导）。返回移除的行数；文件不存在视为 0。
    """
    target = pathlib.Path(path)
    if not target.is_file():
        return 0
    wanted = {str(uid) for uid in uids}
    kept: List[dict] = []
    removed = 0
    for row in load_rejects(target):
        if wanted & set(row["uid"]):
            removed += 1
            continue
        kept.append(row)
    if removed:
        # 原子写：这份文件是验收门 `rejects_now` 的唯一输入，裸写被中断会留下截断的
        # 坏 JSON，而 `load_rejects()` 对坏 JSON 返回空清单 ⇒ 本不达标变「达标」。
        # 「只是删掉几行」也一样 —— 重写的仍是整份文件，窗口期同样存在。
        sources.atomic_write_text(
            target, json.dumps(kept, ensure_ascii=False, indent=2) + "\n"
        )
    return removed


# --------------------------------------------------------------------------
#  重扫搬运
# --------------------------------------------------------------------------


def carry(old_payload: Mapping[str, object], new_payload: dict) -> dict:
    """按 `(source_file, stable_key)` 搬运译文与人工决定。

    旧侧稳定键**只从 `old_payload["stable_keys"][uid]` 取**、新侧从
    `new_payload["stable_keys"][uid]` 取，字符串比对；**不重算、不按数组下标对齐**。

    命中后的状态归一（MUST）：

    * 新侧已是 `kept` / `skipped` 且 `why` 以 `override:` 开头（`overrides.tsv` 的人工
      裁决）⇒ **保留新状态，不搬旧译文**，只记 `carried_override`（否则「先跑
      `run`、后写 override」的人工裁决会被下一次重扫静默撤销）；
    * 旧 `translation` 非 `null`（含 `face` 清空槽的 `[null]` 凭据）⇒ 搬译文，
      置 `status = translated`、`why = null`；原 `written` / `accepted` **不保留**；
    * 否则旧 `status ∈ {kept, skipped}` ⇒ 搬状态与原 `why`（人工决定不得丢失）。按旧
      `why` 分账：`override:` ⇒ `carried_override`，其余（`shape` / `protect:` /
      `scope:` / `coupled` …）⇒ `carried_auto` —— 自动判据也是 `kept`，混在一起会把
      「人工定的」虚报成上千条；
    * 其余（旧 `todo` 且无译文）⇒ 新条目保持原状。

    就地改写 `new_payload`，返回
    `{"carried_translation", "carried_anchor", "carried_manual", "carried_override",
    "carried_auto", "missed"}`。
    `carried_manual` **语义已收窄为「override 条数」**（= `carried_override`），键名保留
    只为旧报告 / 旧测试兼容。
    """
    validate_schema(old_payload)
    # 新表**不在这里**校验：`scan.run` 在 carry 之后才做撞组处置（`_apply_group_collisions`），
    # 提前校验会把那条兜底路径永远挡在门外（实测 5 本成书撞组 ⇒ 整盘中止）。
    # 新表的 schema 由 `entries.save()` 在撞组处置之后统一把关。
    old_keys = old_payload["stable_keys"]  # type: ignore[index]
    new_keys = new_payload["stable_keys"]  # type: ignore[index]

    index: Dict[str, Mapping[str, object]] = {}
    for entry in old_payload["entries"]:  # type: ignore[index]
        key = align_key(entry, str(old_keys[str(entry["uid"])]))  # type: ignore[index]
        index.setdefault(key, entry)

    stats = {
        "carried_translation": 0,
        "carried_anchor": 0,
        "carried_manual": 0,
        "carried_override": 0,
        "carried_auto": 0,
        "missed": 0,
    }
    for entry in new_payload["entries"]:
        old = index.get(align_key(entry, str(new_keys[str(entry["uid"])])))
        if old is None:
            stats["missed"] += 1
            continue
        # 人工裁决优先：新侧刚由 `scan` 按 `overrides.tsv` 判成保留态 —— 不许旧译文翻案。
        # `keep:candidate` 同理（候选表裁决也是人工结论），否则「先派工、后填保留」会被
        # 旧译文顶掉。
        if entry.get("status") in ("kept", "skipped") and (
            str(entry.get("why") or "").startswith("override:")
            or str(entry.get("why") or "") == "keep:candidate"
        ):
            stats["carried_override"] += 1
            stats["carried_manual"] += 1  # 旧键兼容（语义同上）
            continue
        old_translation = old.get("translation")
        if isinstance(old_translation, list):
            entry["translation"] = list(old_translation)
            #: `[null]` 的合法性凭据是 `null_slot` 标记，必须跟着译文一起搬 ——
            # 只搬译文不搬标记，新条目会被 `_check_entry` 判成「非 face 组出现 null」，
            # 而 carry 之后就是 `entries.save()`，**整盘 scan 会当场中止**。
            # 反向同样要清：译文里没有 null 就不该留着「可置空」的凭据。
            if any(element is None for element in old_translation):
                if old.get("null_slot") in NULL_SLOT_VALUES:
                    entry["null_slot"] = old["null_slot"]
            else:
                entry.pop("null_slot", None)
            entry["status"] = "translated"
            entry["why"] = None
            # 盘上锚点必须跟着译文一起搬：重扫后源里躺的是**上一版译文**，
            # `apply.ref_current()` 的第三条接受分支全靠它。不搬 ⇒ `--only` 改译
            # 在「写回 → 重扫」之后永久失效（搬锚点要解决的就是这件事）。
            # 只在真搬了译文时搬：独立 `kept` 条目的锚点无意义（它从没被写进源）。
            anchor = old.get("written_value")
            if isinstance(anchor, str) and anchor:
                entry["written_value"] = anchor
                stats["carried_anchor"] += 1
            else:
                entry.pop("written_value", None)
            stats["carried_translation"] += 1
            continue
        if old.get("status") in ("kept", "skipped"):
            if str(old.get("why") or "") == "keep:candidate":
                # 候选表裁决**每轮重扫都会重算**（表是唯一来源），所以旧侧那条「保留」
                # 不是可搬运的人工决定：人工把裁决改成「照翻」后重扫，必须真的撤回，
                # 否则「改回来」这条路是死的。新条目的状态就是本轮 scan 的结论，不动它。
                continue
            entry["status"] = old["status"]
            entry["why"] = old.get("why")
            if str(old.get("why") or "").startswith("override:"):
                stats["carried_override"] += 1
                stats["carried_manual"] += 1
            else:
                stats["carried_auto"] += 1
            continue
        stats["missed"] += 1
    return stats
