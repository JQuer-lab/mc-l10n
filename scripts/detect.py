"""NBT / 命令串的文本探测（规格 6.1 / 4.2 / 4.3 / 4.5 / A.1 / A.4 / A.9 / 8.2）。

职责边界（3.4）：

* `detect` 是**宽**的：凡疑似玩家可见文本一律建 `Entry`（6.1）；`locate` 是**窄**的：
  查 `registry`，无重建器 ⇒ `loc = null` + `status = unsupported`（I9：必须是正式条目）。
* 本模块只产出「条目 + 稳定键 + 面对象 + census + 失败清单」，**不写文件、不碰
  `classify` 的人工/保护判定**（`scan` 下一批调用 `classify.classify()` 定 `todo/kept/skipped`）。
  例外：`face` 空槽的 `why = face:empty-slot`（4.3 D11 #1）与 `level.dat` 的
  `scope:level-dat`（6.1 / A.6）由本模块直接给出，因为它们是**结构性**归属而非内容判定。
* 身份三段 `uid` / `group_id` / `stable_keys`（D17）在本模块**建条目时立即写全**，
  不得延后（6.1 扫描期落盘）。

扫描顺序（6.1，id 稳定性的唯一来源）：

1. 同一文件内 NBT 树**深度优先**，同层键名**字典序**，数组按**下标升序**；
   `.mcfunction` 按文件内行序、行内按字面量出现顺序。
2. 局部计数器 `(source_file, pattern_key) -> hit_count`，`hit_no` 从 1 起；
   `line_key` 取 `cmdkit.skeleton_hash(行骨架)`，未识别命令取 `cmd:<首词小写>`，
   其余载体**不用计数器**。计数器是局部上下文，算完 id 即丢弃（4.2 稳定性边界）。

自测：`python scripts/detect.py`，全过打印 `PASS detect` 并以 0 退出。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import pathlib
import re
import sys
import tempfile
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple

import book
import cmdkit
import entries
import packs
import nbt
import prefilter
import region
import registry
import sources

# --------------------------------------------------------------------------
# A.1 载体键（14 条路由的键名集合；`Command` / `command` 两种形态都在册）
# --------------------------------------------------------------------------

SIGN_KEYS: Tuple[str, ...] = ("front_text", "back_text")
NAME_KEYS: Tuple[str, ...] = (
    "minecraft:custom_name",
    "CustomName",
    "minecraft:item_name",
    "custom_name",
    "item_name",
)
BOOK_STRING_KEYS: Tuple[str, ...] = ("raw",)
TEXT_KEYS: Tuple[str, ...] = ("text",)
COMMAND_KEYS: Tuple[str, ...] = ("Command", "command")
BOOK_LIST_KEYS: Tuple[str, ...] = ("pages",)
LIST_KEYS: Tuple[str, ...] = ("lore", "separator")

#: D40 / 需求 §2.4：成书的作者字段。**必须**限定在成书内容复合之下才建条目 ——
#: `author` 是极常见的键名（书、模组数据、记分板存档都可能用），无条件建条目会
#: 把无关字符串送进翻译。真图基线里 `author` 0 条（此前没有任何分支认它）。
BOOK_AUTHOR_KEY = "author"

#: 4.3 D11 #1：每面**固定** 4 个槽。
FACE_SLOTS = 4

#: 6.1 `level.dat` 唯一放行的字段（A.6 `scope_exempt` 的 `allow`）。
LEVEL_NAME = "LevelName"

#: A.9 语境判据常量。
CHAIN_SPAN = 3
BUCKET_SIZE = 5
NEIGHBOR_DY = 2
NEIGHBOR_DIST = 5
NEIGHBOR_TOP = 4
ENTITY_RADIUS = 8
FACE_TEXT_MAX = 36
CONNECT_WORDS: frozenset = frozenset(
    "and but or so to of the with which that then if when for in on at by from as".split()
)

#: 语境分隔前缀（A.9 三档）。
CONNECT_PREV = "↳上"
CONNECT_NEXT = "↳下"
NEAR_PREV = "↳邻"
BESIDE_PREV = "↳旁"

#: 8.2：不可解压、只原样保留的压缩类型。
UNSUPPORTED_COMPRESSION = (region.COMPRESSION_LZ4, region.COMPRESSION_CUSTOM)

#: `manifest.scan_failures[].reason` 的原因码前缀（9.1 解析失败 / 9.1 压缩契约）。
SCAN_PARSE = "SCAN_PARSE"

_WORD_SPLIT = re.compile(r"[\s,.;:!?…—]+")
_PUNCT_STRIP = "，。、；：？！…—·,.;:?!\"'()[]{}《》「」『』【】"
_PLACEHOLDER_UID = "0000000000000000"

#: `field_path` 中的数组下标。`walk()` 的 path 是**累积**的：进 TAG_LIST 子元素时拼
#: `path[index]`，进 TAG_COMPOUND 时 path 不变 —— 所以最后一个 `[n]` 就是「最近一次
#: 进入数组的下标」，与 `_walk_json()` 的 `slot` 语义一致（4.7 / 6.1 / D17）。
_ARRAY_INDEX = re.compile(r"\[(\d+)\]")

#: B2 / I-01：`scoreboard.dat` 里「一条记录 compound」的父路径。
#: 只看路径，不依赖 source rel —— `data/minecraft/scoreboard.dat` 走的是 `dat` 形态，
#: `walk()` 的 path 从 `data.Teams[i]` 起算，两条族都落在这里。
#: 本图的 `data` 下没有 `DisplaySlots`，所以这些 `DisplayName` 一个都不会显示给玩家，
#: 值也与同项的 `Name` 相同 —— I-07 护栏会把它们判 `kept / shape:id`，属预期。
_AUX_PARENT = re.compile(r"(?:^|\.)data\.(?:Teams|Objectives)\[\d+\]$")

#: B2 / I-07：纯形态判据 —— snake_case 小写标识符（`killmonster` / `milk_bucket`）。
#: **只在 scoreboard 辅助键位置**生效，绝不进 `classify()` 的全局链。
_AUX_IDENT = re.compile(r"^[a-z][a-z0-9_]*$")

#: B6 / I-03b：`Objectives[i]` 的父路径（**不含** Teams —— 队伍显示名的可见性另有
#: 口径，本条只处理 objective 显示名）。
_OBJECTIVE_PARENT = re.compile(r"(?:^|\.)data\.Objectives\[\d+\]$")

#: B6 / I-03b：`scoreboard objectives setdisplay <slot> [<objective>]` —— 被引用的
#: objective，其显示名玩家真的看得到（侧边栏 / 玩家列表 / 名牌下方）。命令可能嵌在
#: `execute … run` 后面，故只按词边界定位，不锚定行首。
_OBJ_SETDISPLAY = re.compile(
    r"(?:^|\s)scoreboard\s+objectives\s+setdisplay\s+(\S+)(?:\s+(\S+))?"
)

#: B6 / I-03b：`scoreboard objectives list` 会把**全部** objective 的显示名打进聊天栏。
#: 只要全图出现过一次就把所有显示名当「可见」处理（保守方向：宁可多翻）。
_OBJ_LISTED = re.compile(r"(?:^|\s)scoreboard\s+objectives\s+list(?:\s|$)")



#: 语言文件的 `loc.carrier`：A.1 的六个载体都不含语言文件，`packs.py` 自己就是重建器，
#: 所以这里用 `"lang"`（`registry.APPLIES_TO` 里也有这一档），不得往 `CARRIERS` 里塞
#: 第七个载体 —— 那会让 `DERIVED_KEYS` 从 14 变多（A.2 定死）。
LANG_CARRIER = "lang"

#: 数据包 JSON 的 `loc.carrier`：理由同上。8.1 把 `json_string` 的写回器登记为
#: 「命令结构重建，与存档共用 `cmdkit` 语法层」，而 JSON 里没有命令串 —— 它写的是
#: **纯字符串值**（`apply.BLOCK_LOCS`），所以重建器是 `apply.plan_json`。
JSON_CARRIER = "json"

#: JSON 文本键 → A.5 显示宽度档（未列出的按 `"none"`：JSON 里没有渲染槽宽）。
JSON_WIDTHS: Dict[str, str] = {"title": "title", "subtitle": "subtitle"}

#: JSON 路径的键名分隔符与下标分隔符；含这些字符的键名无法用 `a.b[0].c` 表达，
#: 一律跳过（数据包的可译键从不含它们，见 A.4 的键集合）。
_JSON_PATH_RESERVED = (".", "[", "]")


class DetectError(Exception):
    """探测参数或结构错误（不改入参、不写文件）。"""


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------


def _first_word(text: str) -> str:
    """命令首词（小写、去前导斜杠）；无词返回空串。census 的桶键。

    K1 / D33：与 `cmdkit._detect()` / `check.known_prefixes()` 共用
    `registry.command_word()` 一份实现（I8），避免首词归一化漂移。
    """
    return registry.command_word(text)


def _nearest_slot(field_path: str | None, fallback: int = 0) -> int:
    """NBT 载体 `slot` = path 里**最近的数组下标**（与 `_walk_json` 同口径）。

    4.7 的 `stable_key()` 把 `nbt_path` / `json_string` 路径里的 `[n]` 全剥掉，
    因此剥完之后的兄弟条目只能靠 `slot` 区分。JSON 链路（`_walk_json`）早就把
    `index` 往下传了；NBT 链路各发射点却把 `slot` 恒置 0 —— 同一 `.mca` 里的
    `Items[0].xxx` / `Items[1].xxx`、`Entities[0].CustomName` / `Entities[2]...`
    会算出一模一样的 `(source_file, stripped, 0)`，`make_uid()` 撞车，
    `validate_schema()` 抛 `SchemaError: uid 重复`，整轮 `scan` 零产物（P0）。
    同一 `.mca` 内**不同 chunk** 的同结构条目（`slot` 仍相同）由 D31 的
    `stable_key` 中的 `chunk` 坐标分开，本函数只负责 chunk 内部的兄弟消歧。

    只解析**最后一个** `[n]`：复合标签递归时 path 不变，最后一个下标正是最近一次
    进入数组的下标；没有下标（如 `level.dat` 的标量字段）退回 `fallback`（0），
    行为与修复前完全一致。`face` 的 slot 是行号 0–3，走 `_build_face()` 直接 emit，
    **不经过本函数**（4.3 / D20）；`line_key` / `cmd_*` / `loc = null` 三档同理。
    """
    if not field_path:
        return fallback
    found = _ARRAY_INDEX.findall(str(field_path))
    return int(found[-1]) if found else fallback


def _compound_child(tag: nbt.Tag, name: str) -> nbt.Tag | None:
    """从 compound 取子标签（`nbt.compound_get` 的薄包装，保持单一实现）。"""
    if tag is None or tag.type_id != nbt.TAG_COMPOUND:
        return None
    return nbt.compound_get(tag, name)


def _int_field(tag: nbt.Tag, name: str) -> int | None:
    child = _compound_child(tag, name)
    if child is None or child.type_id != nbt.TAG_INT:
        return None
    return int(child.value)


def _block_pos_of(tag: nbt.Tag) -> List[int] | None:
    """方块实体自身的 `x` / `y` / `z`（三个 int 齐全且带 `id` 才认）。"""
    if tag.type_id != nbt.TAG_COMPOUND:
        return None
    entity_id = _compound_child(tag, "id")
    if entity_id is None or entity_id.type_id != nbt.TAG_STRING:
        return None
    positions = [_int_field(tag, axis) for axis in ("x", "y", "z")]
    if any(value is None for value in positions):
        return None
    return [int(value) for value in positions]  # type: ignore[arg-type]


def _entity_id_of(tag: nbt.Tag) -> str | None:
    """方块实体类型（去掉 `minecraft:` 前缀）。"""
    child = _compound_child(tag, "id")
    if child is None or child.type_id != nbt.TAG_STRING:
        return None
    return str(child.value).split(":", 1)[-1]


def _loc_type_for(family: str) -> str:
    """4.5：`give` / `setblock` 走 SNBT 重建，其余命令族走组件重建。"""
    return "cmd_snbt" if family in ("give", "setblock") else "cmd_component"


#: P2-B：bossbar 持久化文件的**唯一权威路径**。
#:
#: 26.3 里 bossbar 的持久化文件是 `data/minecraft/custom_boss_events.dat`，**不是**
#: plan 原文写的旧路径 `bossbars.dat`。字节码证据（`26.3-Fabric 0.19.5.jar`）：
#:
#: * `net/minecraft/server/bossevents/CustomBossEvents.class` 里的文件名常量是
#:   `custom_boss_events`；全 jar 搜不到 `bossbars.dat`；
#: * `net/minecraft/server/bossevents/CustomBossEvent$Packed.class` 的 Codec 字段名
#:   （静态初始化，顺序即原文）为
#:   `Name / Visible / Value / Max / Color / Overlay / DarkenScreen / PlayBossMusic /
#:    CreateWorldFog / Players`。**`Name` 是顶层字段名**（不是 `Name.translate`），
#:   但它是 `Component`，落 NBT 时会展开成组件形态。
#:
#: 真图实测（`data/minecraft/custom_boss_events.dat`）只有两个字符串字段：
#: `.data.minecraft:iskerside.Overlay = 'notched_10'` 与
#: `.data.minecraft:iskerside.Name.translate = 'text.iskerside.robot_bossbar'`。
#: 即本图的 `Name` 已经是 `{translate: …}` 组件，`translate` 由 `cmdkit` 的
#: `NEVER_COLLECT_KEYS` 拦住（翻译键不得 patch）⇒ 本图 +0 条，这是**正确结果**。
#:
#: 真正需要覆盖的是作者直接写 `Name:{text:"…"}` 的形态 —— 见 `_BOSSBAR_TEXT_PATH`。
BOSSBAR_SOURCE = "data/minecraft/custom_boss_events.dat"

#: bossbar 记录里 `Name` 字段本身的路径终点：`data.<命名空间:id>.Name`。
_BOSSBAR_NAME_PATH = re.compile(r"(?:^|\.)data\.[^.\[\]]+\.Name$")
#: `Name` 是组件容器时，其下的字面文本 `data.<命名空间:id>.Name.text`。
_BOSSBAR_TEXT_PATH = re.compile(r"(?:^|\.)data\.[^.\[\]]+\.Name\.text$")


def _is_bossbar_source(rel: str) -> bool:
    """P2-B：该 source rel 是否是 bossbar 的持久化文件（26.3 只有一条路径）。"""
    normalized = (rel or "").replace("\\", "/")
    return normalized.endswith(BOSSBAR_SOURCE)


def _aux_bossbar_key(rel: str, path: str, name: str) -> bool:
    """P2-B：该 `TAG_STRING` 是否是 bossbar 持久化记录里的**玩家可见文本**。

    两道都要过：

    * **source rel** 必须是 `data/minecraft/custom_boss_events.dat` —— `Name` 这个名字
      在全图到处都有（`Teams[].Name` / `Objectives[].Name` / 实体 `CustomName` 的父键），
      只看键名会大面积误收，所以这一项必须靠 rel 收口；
    * **路径终点**命中两处之一：
      - `data.<命名空间:id>.Name` —— `Name` 直接存成字符串（非组件形态）；
      - `data.<命名空间:id>.Name.text` —— `Name` 是组件容器，其下的 `text` 才是字面。

    `Name.translate` **不算**：`translate` 是翻译键，翻它等于改坏指向（`cmdkit` 的
    `NEVER_COLLECT_KEYS` 也拦着），本图正是这一形态 ⇒ 预期 +0。
    """
    if not _is_bossbar_source(rel):
        return False
    if name in registry.AUX_TEXT_KEYS["bossbar"] and _BOSSBAR_NAME_PATH.search(path):
        return True
    return _BOSSBAR_TEXT_PATH.search(path) is not None


def _aux_scoreboard_key(path: str, name: str) -> bool:
    """I-01：该 `TAG_STRING` 是否是 `scoreboard.dat` 里的辅助文本键（`DisplayName` 等）。

    判据只看路径：父路径命中 `data.Teams[n]` / `data.Objectives[n]`，且键名在
    `registry.AUX_TEXT_KEYS["scoreboard"]` 内。**不扫** `Teams[].Name` /
    `Objectives[].Name` / `PlayerScores[].Name` / `CriteriaName`（内部 ID / 假玩家名）。

    bossbar 的持久化 `Name` 由 `_aux_bossbar_key()` 单独判（它必须看 source rel）。
    """
    parent = path.rsplit(".", 1)[0] if "." in path else ""
    if not _AUX_PARENT.search(parent):
        return False
    return name in registry.AUX_TEXT_KEYS["scoreboard"]


def _sibling_string(siblings: Mapping[str, nbt.Tag] | None, key: str) -> str | None:
    """同层 `key` 的字符串值；不是 `TAG_String` 或没有该键 ⇒ `None`。"""
    if siblings is None:
        return None
    tag = siblings.get(key)
    if tag is None or tag.type_id != nbt.TAG_STRING:
        return None
    return str(tag.value)


def _aux_id_status(
    siblings: Mapping[str, nbt.Tag] | None, name: str, value: str
) -> Tuple[str, str | None]:
    """I-07 护栏：`DisplayName` 与内部 `Name` 逐字相同 ⇒ `kept / shape:id`。

    依据是**身份**而不是形态：本图 14 条 `DisplayName` 的值都等于同项 `Name`，
    说明作者没给人话标题，翻了也没人看见（本图 `data` 下无 `DisplaySlots`）。
    不能用全局「全大写 + 下划线 ⇒ ID」的正则 —— 那会把玩家可见的
    `ISKERSIDE_EXPELLED` 一起保护成英文，正是要翻的真英文之一。

    第二档纯形态判据只覆盖「拿不到 `Name`」的场合（snake_case 小写标识符）；
    只要能拿到 `Name` 且两者不同，就说明作者给了人话标题 ⇒ 照常 `todo`。
    """
    if name != "DisplayName":
        return "todo", None
    internal = _sibling_string(siblings, "Name")
    if internal is not None:
        if internal == value:
            return "kept", "shape:id"
        return "todo", None
    if _AUX_IDENT.fullmatch(value):
        return "kept", "shape:id"
    return "todo", None



def _json_component_text(raw: str) -> str:
    """pre-1.21.5 的 `messages` 元素可能是 JSON 文本组件，取其中的 `text`。

    TODO(spec-gap)：1.21.5 前后的写法差异（JSON 字符串 ↔ 裸 SNBT 文本组件）由
    `mc_band` 分档处理（A.1 注），但规格未给出**逐档精确变换**；此处只做「能解析
    出 `{"text": …}` 就取该 `text`，否则原样」的最小实现，不猜其它键。
    """
    stripped = (raw or "").strip()
    if not stripped.startswith("{"):
        return raw
    try:
        payload = json.loads(stripped)
    except (ValueError, TypeError):
        return raw
    if isinstance(payload, Mapping) and isinstance(payload.get("text"), str):
        return str(payload["text"])
    return raw


def face_text(face: Mapping[str, object]) -> str:
    """A.9 面文本摘要：`' '.join(非空槽).strip()[:36]`。"""
    texts = [str(item) for item in face.get("txt") or [] if str(item).strip()]
    return " ".join(texts).strip()[:FACE_TEXT_MAX]


#: I-03：文本展示实体的实体类型（`_entity_id_of()` 去掉 `minecraft:` 之后的值）。
TEXT_DISPLAY_KIND = "text_display"

#: I-03：`obfuscated` 为真时该段文本是**乱码装饰**，翻了会毁效果 ⇒ `skipped`。
OBFUSCATED_WHY = "skip:obfuscated"

#: I-05：组件 compound「有可显示文本」的判定键（任意一个存在即算）。
_COMPONENT_FALLBACK_KEYS = ("text", "extra", "with")


#: P1-E：物品身份指纹取这几个字段（`id` 决定是什么物品，其余决定「哪一款」）。
#:
#: 真图实况：518 条 `carrier=name` 里，同一原文分散在多个组的有 11 个，其中
#: `'@'` 373 组、`'"1"'` 64 组 —— 全是 `skip:nontext` 的乱码，本来就不会派发，
#: 指纹对它们零影响（这是预期的：本项的价值在下一张有大量同款物品的图）。
#:
#: **刻意不把 `display` 下的 `Name`/`Lore` 计入指纹**：那正是要被翻译的东西，
#: 计进去会让「同款物品但名字不同」分裂成不同组，反而破坏聚类目的。
_ITEM_FINGERPRINT_KEYS: tuple = (
    "id",
    "Enchantments",
    "enchantments",
    "custom_model_data",
    "custom_data",
    "components",
)


#: P1-E：物品堆栈的**必要条件**（`count` / `Count` 之一）。
#:
#: 这条判据不能省：实体（`Entities[i]`）与方块实体（`block_entities[i]`）**也有 `id`**
#:（实体类型 / 方块实体类型），只按 `id` 判会把全图 400 条实体 `CustomName` 一起并组。
#: 真图实测：真物品堆栈是 `{count, Slot, id[, components]}`，实体是 `{id, CustomName, …}`，
#: 用 `count` 有无区分既准又零成本。
_ITEM_STACK_COUNT_KEYS: tuple = ("count", "Count")

#: I-13：`item replace <容器> with <id>[组件]` 里的物品 id（第三个语境来源）。
_ITEM_WITH = re.compile(r"\bitem\s+(?:replace|modify)\b[^\n]*?\bwith\s+(\S+)")


#: P1-E：指纹里**必须剔除**的「内容字段」。
#:
#: 指纹的语义是「这是哪一款物品」，不是「这个物品里装了什么」。同一款书装不同的页
#: 仍是同一款书（翻译时译名、术语要一致），所以页内容不能参与指纹 —— 否则
#: 「同款两本书」的指纹必然不同，P1-E 在最常见的书本场景上完全失效。
#:
#: 同一道理适用于其他「装载内容」：`pages` / `contents`（成书与书的页）、
#: `Lore` / `lore`（物品描述，是要翻的文本）、`display`（旧版名字/描述的容器）。
#: 只剔这些**已知是文本内容**的键，不剔其他（附魔、属性、颜色这些才是「款式」）。
#:
#: **组件形态的名字也必须剔**（`minecraft:custom_name` / `custom_name` /
#: `minecraft:item_name` / `item_name`）：26.3 的物品名写在 `components` 里，与
#: `display.Name` 是同一个语义位。不剔的话「同款物品但名字不同」指纹必然不同，
#: 正好把本项要合并的对象拆开（实测两把同 id 同附魔的钻石剑，只因名字不同就分两组）。
_ITEM_CONTENT_KEYS: frozenset = frozenset(
    {
        "pages",
        "contents",
        "Lore",
        "lore",
        "display",
        "written_book_content",
        "writable_book_content",
        "minecraft:written_book_content",
        "minecraft:writable_book_content",
        "minecraft:lore",
        "minecraft:custom_name",
        "custom_name",
        "minecraft:item_name",
        "item_name",
    }
)


def _item_signature(tag: nbt.Tag) -> object:
    """指纹专用签名：与 `_tag_signature` 同形，但**跳过 `_ITEM_CONTENT_KEYS`**。

    只在复合层剔除键；列表里的元素照常递归（列表元素本身没有键名，无法按名剔除，
    但列表内容通常已经是被剔除的复合的孩子）。
    """
    if tag.type_id == nbt.TAG_COMPOUND:
        return {
            str(name): _item_signature(child)
            for name, child in tag.value  # type: ignore[union-attr]
            if str(name) not in _ITEM_CONTENT_KEYS
        }
    if tag.type_id == nbt.TAG_LIST:
        return [_item_signature(item) for item in tag.value.items]  # type: ignore[union-attr]
    return _tag_signature(tag)


def item_fingerprint(parent: Mapping[str, nbt.Tag] | None) -> str | None:
    """P1-E：**物品堆栈**的结构指纹；不是物品堆栈返回 `None`。

    判据（两道都要过）：① 有 `id` 且是字符串；② 有 `count` / `Count`（真物品堆栈的
    必备字段，实体与方块实体没有）。

    指纹 = `sha1(canon(该 compound 里 `_ITEM_FINGERPRINT_KEYS` 的值))[:12]`，
    其中 `components` / `custom_data` 走 `_item_signature()` —— **剔除可翻译内容**
    （书页、lore、display 名字）。不计入内容字段是必须的：同款书装不同的页仍是同一款，
    计进去会让每本书各自成组，P1-E 在书本场景上完全失效（实测两本同款书指纹不同）。

    只做**结构**聚类，不读任何可翻译文本，因此「同款物品在 100 个箱子里」会落进
    同一组（模型一次看到全部上下文，译名一致），而「同 id 但附魔 / 组件不同的两款」
    会分开（不会被强行统一）。
    """
    if not parent:
        return None
    id_tag = parent.get("id")
    if id_tag is None or id_tag.type_id != nbt.TAG_STRING:
        return None
    if not any(key in parent for key in _ITEM_STACK_COUNT_KEYS):
        return None
    picked: List[object] = [str(id_tag.value)]
    for key in _ITEM_FINGERPRINT_KEYS[1:]:
        tag = parent.get(key)
        if tag is not None:
            picked.append([key, _item_signature(tag)])
    digest = hashlib.sha1(
        json.dumps(picked, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    return digest[:12]


def _item_id_of(parent: Mapping[str, nbt.Tag] | None) -> str | None:
    """I-13：物品栈的 `id`（`minecraft:stone_pickaxe`），不是物品栈返回 `None`。

    判据与 `item_fingerprint()` 同源（有字符串 `id` + 有 `count` / `Count`），只是这里
    要的是**可读的名字**而不是哈希：它要进 `hints.context` 给模型看，模型才能判断
    「这个名字属于哪件物品」（真图几百条 `minecraft:*` 物品的 `custom_name` / `lore`
    彼此同名，没有语境时会译出互相冲突的写法）。
    """
    if not parent:
        return None
    id_tag = parent.get("id")
    if id_tag is None or id_tag.type_id != nbt.TAG_STRING:
        return None
    if not any(key in parent for key in _ITEM_STACK_COUNT_KEYS):
        return None
    return str(id_tag.value)


def _command_item_id(command: str) -> str | None:
    """I-13：`item replace … with <id>` / `item modify` 里给出的物品 id。

    只在命令里真的写了 `with <id>` 时返回；`with` 后面跟的是物品谓词（`#tag` / 带 `[`
    组件）时取到 `[` 之前的部分，取不到返回 `None`（宁可不给语境，也不给假语境）。
    """
    matched = _ITEM_WITH.search(command)
    if not matched:
        return None
    token = matched.group(1).strip()
    if not token or token.startswith("#"):
        return None
    return token.split("[", 1)[0].strip() or None


def _tag_signature(tag: nbt.Tag) -> object:
    """Tag 的确定性签名（指纹用）：只保留类型号与值，复合/列表递归。"""
    if tag.type_id == nbt.TAG_COMPOUND:
        return {
            str(name): _tag_signature(child)
            for name, child in tag.value  # type: ignore[union-attr]
        }
    if tag.type_id == nbt.TAG_LIST:
        return [
            _tag_signature(item) for item in tag.value.items  # type: ignore[union-attr]
        ]
    if tag.type_id == nbt.TAG_BYTE_ARRAY:
        return [tag.type_id, bytes(tag.value).hex()]  # type: ignore[arg-type]
    if tag.type_id in (nbt.TAG_INT_ARRAY, nbt.TAG_LONG_ARRAY):
        return [tag.type_id, list(tag.value)]  # type: ignore[arg-type]
    return [tag.type_id, tag.value]


#: P1-C：`text_display` 的 `line_width` 字段名（26.3 `Display$TextDisplay` 的 synched data）。
TEXT_DISPLAY_LINE_WIDTH = "line_width"


def _text_display_line_width(siblings: Mapping[str, nbt.Tag] | None) -> int | None:
    """P1-C：取该展示实体实例的 `line_width`（像素），取不到返回 `None`。

    只认 `TAG_INT`：`line_width` 在 26.3 是 `int` 型 synched data，写成别的类型
    说明结构不是我们认识的形态，宁可回落默认档也不猜。
    """
    if not siblings:
        return None
    tag = siblings.get(TEXT_DISPLAY_LINE_WIDTH)
    if tag is None or tag.type_id != nbt.TAG_INT:
        return None
    value = int(tag.value)
    return value if value > 0 else None


def _is_obfuscated(siblings: Mapping[str, nbt.Tag] | None) -> bool:
    """I-03：同层 `obfuscated` 是 `TAG_BYTE` 且值为 1 ⇒ 该段是乱码装饰。

    判据位必须在**父 compound**（`component_text_tag()` 只返回可见文本、拿不到兄弟
    字节，而它被 `apply` 写侧共用，不能加参数）。
    """
    if not siblings:
        return False
    tag = siblings.get("obfuscated")
    if tag is None or tag.type_id != nbt.TAG_BYTE:
        return False
    return int(tag.value) == 1


def _has_component_key(node: object) -> bool:
    """该解析结果是否「带着文本组件的可显示键」（`text` / `extra` / `with`）。"""
    return isinstance(node, Mapping) and any(
        key in node for key in _COMPONENT_FALLBACK_KEYS
    )


def is_component_json(raw: str) -> bool:
    """I-05：该字符串像不像一个**文本组件 JSON**（用于低置信兜底）。

    命中即建 `conf="low"` 条目 —— **不派发、不写回**，单列给人看（护栏在
    `translate` / `apply` / `report` 三处，B1 已完成；用户在 B1 后明确裁决
    「未知键兜底 → 进 todo 但标低置信、默认不写回」，所以这里**不开放**派发）。

    判据（P1-B 扩口径）：

    ① **对象形态**：首字符 `{`，`json.loads(..., strict=False)` 成功，非空 `dict`，
       且含 `text` / `extra` / `with` 任一键；
    ② **数组形态**（P1-B 新增）：首字符 `[`，解析成功，非空 `list`，且**任一元素**是
       dict 并含 `text` / `extra` / `with`。这是 `[{"text":"a"},{"text":"b"}]` 这种
       「组件列表」被挂在未知键上的形态，旧口径完全兜不到。

    **刻意不做**的两种：裸组件串（`{` 开头但 JSON 解析失败）不猜 —— SNBT 里的
    `{text:"…"}` 走 `cmdkit` 的正规路径，在 NBT/JSON 字符串里按「像就翻」会把
    非 JSON 的 SNBT 片段误判成组件；空对象 / 空数组也不认（没有可显示文本）。
    """
    stripped = (raw or "").strip()
    if not stripped or stripped[0] not in "{[":
        return False
    try:
        parsed = json.loads(stripped, strict=False)
    except (ValueError, TypeError):
        return False
    if isinstance(parsed, dict):
        return bool(parsed) and _has_component_key(parsed)
    if isinstance(parsed, list):
        return any(_has_component_key(item) for item in parsed)
    return False



def _starts_continuation(text: str) -> bool:
    """A.9 ①：「明显接续」= 首字符小写，或首词去标点后 ∈ `_CONNECT`。"""
    stripped = (text or "").strip()
    if not stripped:
        return False
    if stripped[0].islower():
        return True
    head = _WORD_SPLIT.split(stripped, 1)[0].strip(_PUNCT_STRIP).lower()
    return head in CONNECT_WORDS


# --------------------------------------------------------------------------
# 探测上下文（条目 / 面 / 计数器 / 失败清单的累积器）
# --------------------------------------------------------------------------


class _Context:
    """一次探测的累加器：**不落盘**，跑完由调用方取 `result()`。"""

    def __init__(
        self,
        source_file: str,
        mc_band: str,
        level_dat: bool = False,
        source_rel: str | None = None,
    ) -> None:
        self.source_file = source_file
        #: P2-B：source 的**相对路径**（`data/minecraft/custom_boss_events.dat` 这类）。
        #:
        #: 与 `source_file` 语义相同（构造时两者都是 rel），但独立成一个**带默认值**的
        #: 形参：`_Context` 在 `detect` 里有三处构造点、测试夹具里还有若干处，加默认值
        #: 兜住旧调用，不让它们炸。判据只读 `source_rel`，不再依赖 `source_file` 的
        #: 具体含义 —— 将来若有调用方把 `source_file` 换成绝对路径也不会悄悄失效。
        self.source_rel = source_rel if source_rel is not None else source_file
        self.mc_band = mc_band
        self.level_dat = level_dat
        self.payload: dict = entries.new_payload()
        self.faces: List[dict] = []
        self.face_links: List[Tuple[dict, List[dict]]] = []
        #: 四槽全空、未建条目的面数（`scan` 记进 `stats.scan.skipped_empty_faces`）。
        self.skipped_empty_faces = 0
        self.census: Dict[str, int] = {}
        self.scan_failures: List[dict] = []
        self.skipped_compression: List[dict] = []
        self.entities: List[Tuple[Tuple[int, int, int], str]] = []
        self.hits: Dict[str, int] = {}
        #: I-13：当前所在的**物品栈**语境（`item=minecraft:stone_pickaxe`）。
        #: `walk()` 进到带 `id` + `count` 的 compound 时设上、出栈时还原（按嵌套恢复）；
        #: `emit()` 把它写进 `hints.context`，模型据此知道「这个名字是什么物品的」。
        #: 空串 = 不在物品栈里（绝大多数条目），与既有字节一致。
        self.current_item: str = ""
        #: P1-D：本文件里被选择器按名引用的实体名（`@e[name=…]` / `nbt={CustomName:…}`）。
        #: `scan` 把全图各文件的结果并成一份，交给 `classify` 判 `kept / coupled`。
        self.coupled_names: set = set()
        #: B6 / I-03b：全图命令里被 `scoreboard objectives setdisplay` 引用的 objective
        #: 内部名。只有被引用的 objective，其 `DisplayName` 才会显示给玩家；没被引用的
        #: 那批翻了也没人看见（真图 15 条里 14 条属此类），scan 据此判 `skipped`。
        self.objective_refs: set = set()
        #: B6 / I-03b：全图出现过 `scoreboard objectives list` ⇒ 所有显示名都会被打印。
        self.objectives_listed: bool = False
        #: B6 / I-03b：`Objectives[i].DisplayName` 条目与它的 objective 内部名的对应关系，
        #: 每条形如 `{objective, text, field_path, uid}`。交给 `scan` 汇总成
        #: `manifest.scoreboard`，审计侧按同一份名单跳过（否则会被报成漏扫）。
        self.objective_displays: List[dict] = []
        #: P1-E：每个物品指纹组已占用的 `slot`（E3 要求组内 slot 唯一）。
        self.item_slots: Dict[str, set] = {}
        #: D40：本书里**靠 `translate` 键显示**的页（书页不动，中文落在语言文件）。
        #: 每条形如 `{source_file, container, page, field_path, keys: [...]}`。
        #: 交给 `scan` 汇总成 `manifest.book_translate`，供报告审计「有多少 translate 页
        #: 的键在语言文件里查不到」。**不产出条目** —— 它没有可见字面，没东西可写回书页。
        self.book_translate: List[dict] = []

    # -- 计数器（6.1 #3） ---------------------------------------------------
    def bump(self, pattern_key: str) -> int:
        """按 `pattern_key` 分桶计数，返回从 1 起的 `hit_no`。"""
        count = self.hits.get(pattern_key, 0) + 1
        self.hits[pattern_key] = count
        return count

    def count_command(self, text: str) -> str:
        """census：命令首词计数，返回首词。"""
        first = _first_word(text)
        if first:
            self.census[first] = self.census.get(first, 0) + 1
        return first

    def _collect_coupled(self, line: str) -> None:
        """P1-D：登记这一行**选择器里**被按名引用的实体名。

        命令串有两个来源，**两个都必须走这里**：

        * `.mcfunction` 文本行 —— `scan_lines()`；
        * NBT 里的 `Command` / `command` 字段 —— `_build_command()`。

        首版只接了前者，于是「选择器耦合保护」在 `.mca` 的 `block_entities[x].Command`
        上完全失效（真图 21 条 `cmd_*` 条目**全部**来自 `.mca`，`.mcfunction` 里一条
        `CustomName` 选择器都没有）—— 与 P1-C 同型的「一半路径没接上」缺陷：
        门禁全绿但功能只覆盖了少数场景。

        采集必须与「这行有没有产出字面」无关：`_build_command()` 的
        `not literals` 早退分支后面也可能挂着带选择器的命令
        （例如 `execute as @e[nbt={CustomName:…}] run function x:y`）。
        """
        for coupled in cmdkit.selector_coupled_names(line):
            self.coupled_names.add(coupled)

    def _collect_objective_refs(self, line: str) -> None:
        """B6 / I-03b：登记「这条命令让哪个 objective 的显示名变成玩家可见」。

        与 `_collect_coupled()` 同型，两个命令来源都必须走这里（`.mcfunction` 文本行与
        NBT 的 `Command`）；采集也与「这行有没有产出字面」无关 —— 必须在早退之前。
        只看 `setdisplay` 的两个位置参数：`<slot>` 后面**没有** objective 名表示清除
        该槽的显示，不是引用。`objectives list` 单独一档：它会把全部显示名打印出来。
        """
        if _OBJ_LISTED.search(line):
            self.objectives_listed = True
        for match in _OBJ_SETDISPLAY.finditer(line):
            name = (match.group(2) or "").strip().strip("\"'")
            if name:
                self.objective_refs.add(name)

    # -- 条目 ---------------------------------------------------------------
    def _unique_item_slot(self, fingerprint: str, slot: int) -> int:
        """P1-E：在**同一指纹组**内取一个未被占用的 `slot`。

        E3（`entries.validate_schema`）要求同 `group_id` 内 `slot` 不重复。同款物品共组
        之后，多个箱子里的同款物品常常共享同一个下标（都叫 `Items[0]`），必须挪开。
        只挪冲突的那些：先试原 slot，被占则取「该组已用最大值 + 1」。
        """
        used = self.item_slots.setdefault(fingerprint, set())
        chosen = slot
        while chosen in used:
            chosen += 1
        used.add(chosen)
        return chosen

    @staticmethod
    def _hints_of(
        width: str,
        width_px: int | None,
        fingerprint: str | None = None,
        context: str = "",
    ) -> dict:
        """`hints` 四件套（+ P1-C 的 `width_px` / P1-E 的 `item_fingerprint`）。

        两个可选字段都只在**真有值**时才写进去 —— 不写 `null`，这样既有条目的 `hints`
        字节不变，`cache_key` / `stable_key` 不被扰动。

        `context`（I-13）：本条文本所在容器的语境。物品 `id` 由 `walk()` 沿子树下传
        （`item=minecraft:stone_pickaxe`），最终写进 `hints.context`。它进 `cache_key`
        （4.2 既定口径）⇒ 只让这批物品的组缓存失效；`stable_key` 不含 `hints`，`uid` 不漂。
        """
        hints: dict = {"segments": 1, "width": width, "terms": [], "context": context}
        if isinstance(width_px, int) and not isinstance(width_px, bool) and width_px > 0:
            hints["width_px"] = int(width_px)
        if isinstance(fingerprint, str) and fingerprint:
            hints["item_fingerprint"] = fingerprint
        return hints

    def emit(
        self,
        *,
        original: str,
        loc: dict | None,
        width: str,
        field_path: str | None,
        slot: int,
        chunk: Sequence[int] | None = None,
        block_pos: Sequence[int] | None = None,
        group_id: str | None = None,
        group_type: str | None = None,
        group_kwargs: Mapping[str, object] | None = None,
        status: str = "todo",
        why: str | None = None,
        pattern_key: str | None = None,
        hit_no: int | None = None,
        original_component: str | None = None,
        conf: str = "high",
        width_px: int | None = None,
        fingerprint: str | None = None,
    ) -> dict:
        """建一条 4.2 `Entry`：先算稳定键（D17）→ `uid` → `group_id` → 校验 → 登记。

        `conf`（B1-2 / I-05）：缺省 `"high"`；只有「内容启发式兜底」那条分支传 `"low"`。
        `width_px`（P1-C）：**逐实例**的像素行宽（`text_display` 的 `line_width`）。
        `hints.width` 只能取 A.5 档位名，装不下 105 / 140 / 200 这类实例值，所以单列一个
        可选字段；`layout.limit_of()` / `translate._hints_of()` / `validate._v3()` 都读它。
        """
        # P1-E：同指纹共组后，组内 `slot` 可能撞车（E3 要求组内 slot 唯一）。
        # 只**在有冲突时**才往后挪，没冲突的条目保持原 slot ⇒ uid 变动面最小，
        # 且给定遍历顺序（同层键名字典序 + 区块升序）结果确定。
        #
        # **只在「本组确实是按指纹共组的 single 组」时才挪**：
        # `book` / `face` / 显式 `group_id`（书页、命令行）有自己的凑组规则，它们的
        # `slot` 是 D20 / 4.5 口径的成员序号，绝不能被指纹改动 —— 否则同一箱子里两本
        # 内容不同的书会因「同 id + 同 count」共用一个指纹，页 slot 被从 0/0 挪成 0/1，
        # `uid` 全部漂移（真图 46 本书会集体换 uid，`translation` 缓存全部落空）。
        shares_by_fingerprint = (
            isinstance(fingerprint, str)
            and bool(fingerprint)
            and group_id is None
            and (group_type or "single") == "single"
        )
        if shares_by_fingerprint:
            slot = self._unique_item_slot(fingerprint, int(slot))  # type: ignore[arg-type]
        provisional = {
            "uid": _PLACEHOLDER_UID,
            "group_id": _PLACEHOLDER_UID,
            "slot": int(slot),
            "source_file": self.source_file,
            "chunk": list(chunk) if chunk is not None else None,
            "block_pos": list(block_pos) if block_pos is not None else None,
            "field_path": field_path,
            "loc": dict(loc) if loc is not None else None,
            "ref": original,
            "original": original,
            "original_component": original_component,
            "parts": [original],
            "hints": self._hints_of(width, width_px, fingerprint, self.current_item),
            "conf": conf,
            "status": status,
            "why": why,
        }
        key_list = entries.stable_key(provisional, pattern_key=pattern_key, hit_no=hit_no)
        uid = entries.make_uid(self.source_file, key_list, int(slot))

        resolved_group = group_id
        if resolved_group is None:
            kind = group_type or "single"
            if kind == "single":
                resolved_group = entries.make_group_id(
                    "single",
                    source_file=self.source_file,
                    stable_key=key_list,
                    slot=int(slot),
                    fingerprint=fingerprint,
                )
            elif kind == "book":
                resolved_group = entries.make_group_id(
                    "book", source_file=self.source_file, **dict(group_kwargs or {})
                )
            else:
                raise DetectError(f"emit 只自建 single / book 组，{kind!r} 须由调用方给 group_id")

        entry = entries.new_entry(
            **{**provisional, "uid": uid, "group_id": resolved_group}
        )
        entries.append(self.payload, entry, pattern_key=pattern_key, hit_no=hit_no)
        return entry

    def result(self) -> dict:
        """统一返回形状（`detect_file` / `detect_nbt` 共用）。"""
        return {
            "entries": self.payload["entries"],
            "stable_keys": self.payload["stable_keys"],
            "faces": self.faces,
            "census": dict(sorted(self.census.items())),
            "scan_failures": self.scan_failures,
            "skipped_compression": self.skipped_compression,
            "coupled_names": sorted(self.coupled_names),
            # B6 / I-03b：objective 可见性三件套（跨文件并集后才判得出「谁没被引用」）。
            "objective_refs": sorted(self.objective_refs),
            "objectives_listed": bool(self.objectives_listed),
            "objective_displays": list(self.objective_displays),
            "book_translate": list(self.book_translate),
            "skipped_empty_faces": self.skipped_empty_faces,
        }

    # -- 遍历 ---------------------------------------------------------------
    def walk(
        self,
        tag: nbt.Tag,
        path: str,
        chunk: Sequence[int] | None,
        block_pos: Sequence[int] | None,
        scope: bool = False,
        entity_kind: str | None = None,
        item_fingerprint_of_parent: str | None = None,
        line_width_of_entity: int | None = None,
    ) -> None:
        """深度优先遍历；同层键名字典序（6.1 #2）。

        `entity_kind`（I-03）是**祖先实体类型**：`Entities[i]` 元素的 `id` 会带进整棵
        子树（`Passengers` 的递归未接这条链 —— 那是另一件事，本轮不动），这样
        `text_display` 的 `text` 能按载体发条目、并能读到同层 `obfuscated`。

        `line_width_of_entity`（P1-C）：`text_display` 的 `line_width` 是**实体层**的
        字段，而真正要发条目的字面在它的子 compound 里（`text.text` /
        `text.extra[i].text`）—— 走到那一层时 `line_width` 早已不是同层兄弟键。
        故必须像 `entity_kind` 一样**沿子树下传**，否则每个实例都只能回落默认 200，
        105 / 140 这类实例预算永远取不到（P1-C 首版就是栽在这里）。
        """
        if tag is None or tag.type_id != nbt.TAG_COMPOUND:
            return
        own_pos = list(block_pos) if block_pos is not None else _block_pos_of(tag)
        entity_id = _entity_id_of(tag)
        if entity_id and own_pos is not None:
            self.entities.append((tuple(own_pos), entity_id))  # type: ignore[arg-type]
        kind = entity_id or entity_kind
        # I-07 / I-03：把本 compound 的同层兄弟键一并交给 `_handle()` ——
        # `DisplayName` 要与内部 `Name` 逐字比对、`text` 要看同层 `obfuscated`。
        # 只传引用，不复制 Tag；仅当本层真有这两类键才建字典（`any()` 短路，绝大多数
        # compound 零分配 —— 全图每个 compound 都建一份 dict 会拖慢 `scan`）。
        siblings = (
            dict(tag.value)  # type: ignore[arg-type]
            if any(
                child_name in ("DisplayName", "obfuscated", TEXT_DISPLAY_LINE_WIDTH)
                for child_name, _ in tag.value  # type: ignore[union-attr]
            )
            else None
        )
        # P1-C：实体层的 `line_width` 取一次，带进整棵子树。
        own_line_width = (
            _text_display_line_width(siblings)
            if kind == TEXT_DISPLAY_KIND and siblings is not None
            else None
        )
        line_width = own_line_width if own_line_width is not None else line_width_of_entity
        # P1-E：把本 compound 的指纹算一次（物品才有），随 `_handle()` 传给子条目。
        # 只在真的有 `id` 时才算 —— 绝大多数 compound 在这里零成本返回 `None`。
        fingerprint = item_fingerprint(dict(tag.value)) or item_fingerprint_of_parent
        # I-13：物品 `id` 进 `hints.context`。进出栈成对（`finally` 还原），嵌套物品
        # （潜影盒 / 收纳袋里还有物品）各自用自己那一层的 `id`。
        previous_item = self.current_item
        own_item = _item_id_of(dict(tag.value))
        if own_item:
            self.current_item = f"item={own_item}"
        try:
            for name, child in sorted(tag.value, key=lambda item: item[0]):  # type: ignore[union-attr]
                child_path = f"{path}.{name}" if path else name
                self._handle(
                    name,
                    child,
                    child_path,
                    chunk,
                    own_pos,
                    scope,
                    siblings,
                    kind,
                    fingerprint,
                    line_width,
                )
        finally:
            self.current_item = previous_item

    def _handle(
        self,
        name: str,
        child: nbt.Tag,
        path: str,
        chunk: Sequence[int] | None,
        block_pos: Sequence[int] | None,
        scope: bool,
        siblings: Mapping[str, nbt.Tag] | None = None,
        entity_kind: str | None = None,
        fingerprint: str | None = None,
        line_width_of_entity: int | None = None,
    ) -> None:
        if scope:
            self._handle_scope(name, child, path, chunk, block_pos)
            return

        if name in SIGN_KEYS and child.type_id == nbt.TAG_COMPOUND:
            # A.1：`messages` 由 sign extractor 展开为 4 槽，不再按键名递归
            self._build_face(name, child, path, chunk, block_pos)
            return

        if child.type_id == nbt.TAG_STRING:
            value = str(child.value)
            obfuscated = _is_obfuscated(siblings)
            if value and _aux_bossbar_key(self.source_rel, path, name):
                # P2-B：bossbar 持久化文本（26.3 在 `custom_boss_events.dat`）。
                # 载体取 `name`（这是「一条显示名」的语义位，与实体 `CustomName` 同档）；
                # 宽度取 `none` —— boss 栏的宽度由客户端按屏幕伸缩，不套 `title` 那档
                # 固定像素预算，套了会给出错误的 V3 判据。
                self._emit_simple(
                    value, path, chunk, block_pos, carrier="name", width="none"
                )
            elif value and _aux_scoreboard_key(path, name):
                # I-01：`scoreboard.dat` 的辅助文本键（`Teams[]` / `Objectives[]` 的
                # `DisplayName` 等）。必须排在既有链**之前** —— `DisplayName` 不在
                # `NAME_KEYS` / `TEXT_KEYS` 里，走不到下面任何一条分支（现状 0 条）。
                status, why = _aux_id_status(siblings, name, value)
                entry = self._emit_simple(
                    value,
                    path,
                    chunk,
                    block_pos,
                    carrier="text",
                    width="none",
                    status=status,
                    why=why,
                )
                if name == "DisplayName" and _OBJECTIVE_PARENT.search(
                    path.rsplit(".", 1)[0] if "." in path else ""
                ):
                    # B6：objective 显示名要能被「有没有被 setdisplay 引用」这条判据认出来，
                    # 所以把它的内部名一起带上去 —— 引用写在命令里，命中的是内部名。
                    internal = _sibling_string(siblings, "Name")
                    if internal:
                        self.objective_displays.append(
                            {
                                "objective": internal,
                                "text": value,
                                "field_path": path,
                                "uid": str(entry.get("uid") or ""),
                                "status": status,
                            }
                        )
            elif entity_kind == TEXT_DISPLAY_KIND and name in TEXT_KEYS and value:
                # I-03：文本展示实体单独一档载体；`obfuscated` 是乱码装饰 ⇒ 不翻。
                # P1-C：渲染预算按**实例**的 `line_width`（26.3 真图实测 200/200/140/
                # 200/105/200），读不到字段时回落 `layout.LIMITS["text_display"]` 的 200。
                # 原来发 `width="none"` ⇒ V3 完全不查，客户端按 200px 折行的溢出无人知晓。
                self._emit_simple(
                    value,
                    path,
                    chunk,
                    block_pos,
                    carrier="text_display",
                    width=TEXT_DISPLAY_KIND,
                    width_px=line_width_of_entity,
                    status="skipped" if obfuscated else "todo",
                    why=OBFUSCATED_WHY if obfuscated else None,
                )
            elif name in NAME_KEYS and value:
                # P1-E：物品名带结构指纹 ⇒ 同款物品共用一组（译名一致）。
                self._emit_simple(
                    value,
                    path,
                    chunk,
                    block_pos,
                    carrier="name",
                    width="name",
                    fingerprint=fingerprint,
                )
            elif name == BOOK_AUTHOR_KEY and value and book.is_book_content_path(path):
                # D40 / 需求 §2.4：成书 `author` 是纯字符串（两个版本都是），此前走不到
                # 任何分支 —— 真图 0 条。载体取 `name`（「一个人名」的语义位，与实体 /
                # 物品名同档）；宽度取 `none` —— 作者名不进任何渲染箱体，套 `name` 的
                # 120px 只会给出假超宽。写回走普通 `nbt.set_str`（不需要重建 pages）。
                self._emit_simple(
                    value, path, chunk, block_pos, carrier="name", width="none"
                )
            elif name in BOOK_STRING_KEYS and value:
                self._emit_book(
                    [value],
                    path,
                    chunk,
                    block_pos,
                    single=True,
                    fingerprint=fingerprint,
                )
            elif name in TEXT_KEYS and value:
                # P1-E：物品的显示文本有两种落地形态 ——
                #   ① 直给字符串：`components:{"minecraft:custom_name":"Blade"}`；
                #   ② **组件 compound**：`components:{"minecraft:custom_name":{text:"Blade"}}`
                #      （26.3 真图形态，字面在 `…custom_name.text`，走的就是本分支）。
                # 首版只给 ① 传了 `fingerprint`，② 丢指纹 ⇒ 同款物品的组件形态名字面
                # 各自成组，P1-E 的聚类在最常见的那条路径上静默失效（与 P1-C 同型：
                # 指纹在祖先层、字面在后代层，取值点没接上）。故本分支必须同样带上。
                self._emit_simple(
                    value,
                    path,
                    chunk,
                    block_pos,
                    carrier="text",
                    width="none",
                    status="skipped" if obfuscated else "todo",
                    why=OBFUSCATED_WHY if obfuscated else None,
                    fingerprint=fingerprint,
                )
            elif name in COMMAND_KEYS:
                self._build_command(value, path, chunk, block_pos)
            elif value and is_component_json(value):
                # I-05：内容启发式兜底 —— 白名单外的键上挂着一个文本组件 JSON。
                # **必须排在本段最末**，绝不能抢走 `NAME_KEYS` / `TEXT_KEYS` /
                # `BOOK_STRING_KEYS` 已有条目（抢走会把已有 high 条目整批降成 low）。
                # 而「前面分支已命中」这个事实本身就保证了幂等：同路径不会再产 low。
                self._emit_simple(
                    value,
                    path,
                    chunk,
                    block_pos,
                    carrier="nbt_text",
                    width="none",
                    conf="low",
                )
            return

        if child.type_id == nbt.TAG_LIST:
            if name in BOOK_LIST_KEYS:
                # 26.3 的页元素是文本组件（`TAG_Compound`），必须按组件取可见文本；
                # `_string_items()` 会把它们折成空串（那是 `list` 载体的口径，不改）。
                # 传指纹只是让页内文本的 `hints` 带上「这是哪一款书」（供上下文/术语
                # 一致性用）；**书页本身不按指纹合组** —— `emit()` 里 slot 唯一化只在
                # 「无显式 group_id 的 single 组」生效，`book` 组有自己的凑组规则，
                # 两本书的页序号仍各自从 0 起（D20），不会被挪动。
                #
                # D40：`translate` 页**不建条目**（它没有可见字面），但必须记账 ——
                # 那类页的中文落在资源包 `zh_cn.*`，若语言文件里没有同名键，玩家切到
                # 简体中文仍是英文。`book_translate` 就是给 `manifest` / 报告对账用的。
                self._collect_book_translate(path, child)
                self._emit_book(
                    _page_texts(child), path, chunk, block_pos, single=False, fingerprint=fingerprint
                )
                return
            if name in LIST_KEYS:
                # P1-E：`lore` 的字面在 `Items[i].components.minecraft:lore[k]`，
                # 指纹在 `Items[i]`。本分支同样由 `_handle()` 直调、不经 `walk` 递归，
                # 指纹只能经参数带进来 —— 不传就丢（与组件形态名字面同一个问题）。
                self._emit_list(name, child, path, chunk, block_pos, fingerprint)
                return
            for index, item in enumerate(child.value.items):  # type: ignore[union-attr]
                self.walk(
                    item,
                    f"{path}[{index}]",
                    chunk,
                    block_pos,
                    scope,
                    entity_kind,
                    fingerprint,
                    line_width_of_entity,
                )
            return

        if child.type_id == nbt.TAG_COMPOUND:
            self.walk(
                child,
                path,
                chunk,
                block_pos,
                scope,
                entity_kind,
                fingerprint,
                line_width_of_entity,
            )

    def _handle_scope(
        self,
        name: str,
        child: nbt.Tag,
        path: str,
        chunk: Sequence[int] | None,
        block_pos: Sequence[int] | None,
    ) -> None:
        """`level.dat` 边界（2.3 #8 / 6.1）：`LevelName` 之外一律 skipped 但仍建条目。"""
        if child.type_id == nbt.TAG_STRING:
            value = str(child.value)
            if name == LEVEL_NAME:
                self._emit_simple(value, path, chunk, block_pos, carrier="text", width="none")
            elif value:
                self._emit_simple(
                    value,
                    path,
                    chunk,
                    block_pos,
                    carrier="text",
                    width="none",
                    status="skipped",
                    why=registry.SCOPE_EXEMPT_KEYS["level.dat"]["why"],
                )
            return
        if child.type_id == nbt.TAG_LIST:
            for index, item in enumerate(child.value.items):  # type: ignore[union-attr]
                self.walk(item, f"{path}[{index}]", chunk, block_pos, True)
            return
        if child.type_id == nbt.TAG_COMPOUND:
            self.walk(child, path, chunk, block_pos, True)

    # -- 各载体 -------------------------------------------------------------
    def _emit_simple(
        self,
        text: str,
        path: str,
        chunk: Sequence[int] | None,
        block_pos: Sequence[int] | None,
        *,
        carrier: str,
        width: str,
        status: str = "todo",
        why: str | None = None,
        conf: str = "high",
        width_px: int | None = None,
        fingerprint: str | None = None,
    ) -> dict:
        """`name` / `text` 等「一个字符串一条」的载体，均属 `single` 组。"""
        return self.emit(
            original=text,
            loc={"type": "nbt_path", "carrier": carrier},
            width=width,
            field_path=path,
            slot=_nearest_slot(path),
            chunk=chunk,
            block_pos=block_pos,
            group_type="single",
            status=status,
            why=why,
            conf=conf,
            width_px=width_px,
            fingerprint=fingerprint,
        )

    def _emit_list(
        self,
        name: str,
        tag: nbt.Tag,
        path: str,
        chunk: Sequence[int] | None,
        block_pos: Sequence[int] | None,
        fingerprint: str | None = None,
    ) -> None:
        """A.1 `list` 载体（`lore` / `separator`）：每个字符串元素一条，各自成组。

        `fingerprint`（P1-E）：`lore` 的典型位置是
        `Items[i].components["minecraft:lore"]`，指纹在 `Items[i]`。本函数由
        `_handle()` 直接调用、**不经过 `walk` 递归**，因此指纹只能经参数带进来；
        不传的话同款物品的多行 `lore` 各自成组，模型看不到彼此上下文。
        """
        for index, text in enumerate(_string_items(tag)):
            if not text:
                continue
            self.emit(
                original=text,
                loc={"type": "nbt_path", "carrier": "list"},
                width="none",
                field_path=f"{path}[{index}]",
                slot=index,
                chunk=chunk,
                block_pos=block_pos,
                group_type="single",
                fingerprint=fingerprint,
            )

    def _collect_book_translate(self, container: str, tag: nbt.Tag) -> None:
        """D40 / 需求 §一.1：登记本书里**靠 `translate` 键显示**的页。

        这些页书里只有键名、没有可见字面 ⇒ `_emit_book()` 不会给它们建条目
        （`original` 空 ⇒ 被空页过滤掉），中文必须写进资源包 `zh_cn.*` 的同名键。
        记录只用于 `manifest.book_translate` 与报告的「translate 页审计」：
        语言文件里查不到同名键时，玩家切到简体中文看到的仍是英文 —— 那是交付缺口，
        必须能被看见，不能因为「书页没条目」就静默消失。

        `keys` 是**页内**全部 `translate` 键（页首组件 + `extra` 组件，去重保序），
        带 `with` 参数的模板只记键名（插值参数由客户端按语言文件模板还原）。
        """
        if tag is None or tag.type_id != nbt.TAG_LIST:
            return
        for index, item in enumerate(tag.value.items):  # type: ignore[union-attr]
            if book.page_kind(item) != "translate":
                continue
            keys = book.translate_keys(item)
            if not keys:
                continue
            self.book_translate.append(
                {
                    "source_file": self.source_file,
                    "container": container,
                    "page": index,
                    "field_path": f"{container}[{index}]",
                    "keys": keys,
                }
            )

    def _emit_book(
        self,
        texts: Sequence[str],
        path: str,
        chunk: Sequence[int] | None,
        block_pos: Sequence[int] | None,
        *,
        single: bool,
        fingerprint: str | None = None,
        width: str = "book",
    ) -> None:
        """`book` 载体（`raw` / `pages`）：整本同组、`group_id` 不含 slot（D20）。

        `fingerprint`（P1-E）必须从物品栈下传：书页字面在
        `Items[i].components["minecraft:written_book_content"].pages[j]`，指纹在
        `Items[i]`。`pages` 命中 `BOOK_LIST_KEYS` 后**直接走本函数、不经过 `walk`
        递归**，所以指纹只能经参数带进来 —— 不传的话书页永远拿不到指纹，
        「同一本书出现在 100 个箱子里」就退化成 100 个组各自翻译一遍。

        `width`（D40）：页文本默认 `"book"`（每页 14 行、由 `apply` 拆溢出页）。
        参数化的理由是 `raw` 这一支同时承载**书名**（`title: {raw: "书名"}`）——
        书名有自己的 32 字符上限与 `title` 宽度档，将来要单独给它判宽度时不必再
        复制一份本函数。**当前一律传默认 `"book"`**：改 `hints.width` 会改
        `stable_key` ⇒ 既有书名条目全部换 `uid`、译文缓存全落空，不值得。
        """
        if single:
            if not texts or not texts[0]:
                return
            group_kwargs = self._book_group_kwargs(path, block_pos)
            group_id = entries.make_group_id(
                "book", source_file=self.source_file, **group_kwargs
            )
            self.emit(
                original=texts[0],
                loc={"type": "nbt_path", "carrier": "book"},
                width=width,
                field_path=path,
                slot=_nearest_slot(path),
                chunk=chunk,
                block_pos=block_pos,
                group_id=group_id,
                fingerprint=fingerprint,
            )
            return

        kept = [(index, text) for index, text in enumerate(texts) if text]
        if not kept:
            return
        group_kwargs = self._book_group_kwargs(path, block_pos)
        group_id = entries.make_group_id("book", source_file=self.source_file, **group_kwargs)
        for slot, (index, text) in enumerate(kept):
            self.emit(
                original=text,
                loc={"type": "nbt_path", "carrier": "book"},
                width=width,
                field_path=f"{path}[{index}]",
                slot=slot,
                chunk=chunk,
                block_pos=block_pos,
                group_id=group_id,
                fingerprint=fingerprint,
            )

    def _book_group_kwargs(
        self, path: str, block_pos: Sequence[int] | None
    ) -> dict:
        """4.3 `book` 稳定前缀：`block_pos` 优先，否则退到去掉下标的前缀路径。

        D39：`block_pos` 分支必须**同时**带回 `field_path` —— 同一个箱子 / 村民里可以
        放多本书（`Items[0]` / `Items[1]` / `Recipes[0]`），只有 `block_pos` 时两本书
        会共用一个 `group_id`，随后被撞组处置静默标成 `unsupported`。容器下标由
        `entries._book_prefix()` 里的 `_book_container_path()` 取（单一来源），这里只
        负责把路径传下去。
        """
        if block_pos is not None:
            return {"block_pos": list(block_pos), "field_path": path}
        return {"field_path": path}

    def _build_face(
        self,
        side: str,
        tag: nbt.Tag,
        path: str,
        chunk: Sequence[int] | None,
        block_pos: Sequence[int] | None,
    ) -> None:
        """4.3 D11 #1：每面**固定 4 条**，空槽也建条目（`why = face:empty-slot`）。

        唯一例外：四槽全空的面不建条目（见下方 I-13 瘦身，`skipped_empty_faces`）。
        K2 / D32：26.3 一行是 `Component`（`TAG_Compound` 文本组件），不再假定为
        `TAG_String`。可见文本由 `nbt.component_text_tag()` 解析（`text` / 空键
        `""` 子字段）；`translate` 等无可见字面量的组件按**空槽**处理，A.6 / 8.5
        的翻译键不得 patch。`field_path` 仍指向 `…messages[N]`，身份三段
        （`uid` / `group_id` / `stable_key`）、D31 分档、D20 四槽分组一律不变。
        """
        messages = _compound_child(tag, "messages")
        raw_texts: List[str] = []
        if messages is not None and messages.type_id == nbt.TAG_LIST:
            for item in messages.value.items:  # type: ignore[union-attr]
                target = nbt.component_text_tag(item)
                raw_texts.append(str(target.value) if target is not None else "")
        texts = (raw_texts + [""] * FACE_SLOTS)[:FACE_SLOTS]
        if self.mc_band == "pre-1.21.5":
            texts = [_json_component_text(text) for text in texts]

        if block_pos is not None:
            group_id = entries.make_group_id(
                "face",
                source_file=self.source_file,
                chunk=list(chunk) if chunk is not None else None,
                block_pos=list(block_pos),
                side=side,
            )
        else:
            group_id = entries.make_group_id(
                "face", source_file=self.source_file, field_path=f"{path}.messages[0]"
            )

        face = {
            "source_file": self.source_file,
            "block_pos": list(block_pos) if block_pos is not None else None,
            "side": side,
            "txt": list(texts),
            "near": [],
        }
        self.faces.append(face)

        # 四槽全空的面不建条目（真图 85% 的条目是这种空槽）。**面必须照旧 append**：
        # `_assign_contexts` 用全部面建空间索引，删掉会让邻近有字牌子的 context 变化，
        # 而 context 进 `group_cache_key` ⇒ 已付费的组缓存整体失效。
        # 只删整组、绝不逐槽删：混合组里空槽是 D11 长译文分布与 messages[n] 位置身份。
        if not any(text.strip() for text in texts):
            self.skipped_empty_faces += 1
            self.face_links.append((face, []))
            return

        links: List[dict] = []
        for slot in range(FACE_SLOTS):
            original = texts[slot]
            links.append(
                self.emit(
                    original=original,
                    loc={"type": "nbt_path", "carrier": "sign"},
                    width="sign",
                    field_path=f"{path}.messages[{slot}]",
                    slot=slot,
                    chunk=chunk,
                    block_pos=block_pos,
                    group_id=group_id,
                    status="todo",
                    why=None if original else "face:empty-slot",
                )
            )
        self.face_links.append((face, links))

    def _build_command(
        self,
        value: str,
        path: str,
        chunk: Sequence[int] | None,
        block_pos: Sequence[int] | None,
    ) -> None:
        """`Command` / `command` 的值是另一条命令，必须下钻（6.1 / 8.4）。"""
        if not value.strip():
            return
        # P1-D：选择器耦合名与「这行有没有字面」无关，必须在任何早退之前采集。
        self._collect_coupled(value)
        # B6：objective 引用同理 —— 引用行往往没有可翻字面（`setdisplay sidebar foo`），
        # 等 `literals` 判完再采就永远采不到。
        self._collect_objective_refs(value)
        first = self.count_command(value)
        scan = cmdkit.scan_line(value)

        if not scan["recognized"]:
            pattern_key = f"cmd:{first}" if first else "cmd:"
            hit_no = self.bump(pattern_key)
            self.emit(
                original=value,
                loc=None,
                width="none",
                field_path=None,
                slot=0,
                chunk=chunk,
                block_pos=block_pos,
                group_type="single",
                status="unsupported",
                pattern_key=pattern_key,
                hit_no=hit_no,
                original_component=value,
            )
            return

        literals = scan["literals"]
        if not literals:
            return

        pattern_key = cmdkit.skeleton_hash(scan["skeleton"])
        hit_no = self.bump(pattern_key)
        group_id = entries.make_group_id(
            "line", source_file=self.source_file, skeleton=pattern_key, hit_no=hit_no
        )
        loc_type = _loc_type_for(str(scan["family"]))
        # I-13 第三个来源：`item replace … with <id>` —— 命令里给的物品名同样要进
        # `hints.context`（这条命令的 `custom_name` / `lore` 属于哪件物品，只有这里知道）。
        previous_item = self.current_item
        command_item = _command_item_id(value)
        if command_item:
            self.current_item = f"item={command_item}"
        try:
            for literal in literals:
                self.emit(
                    original=str(literal["text"]),
                    loc={"type": loc_type, "carrier": "command"},
                    width=str(literal["width"]),
                    field_path=path,
                    slot=int(literal["slot"]),
                    chunk=chunk,
                    block_pos=block_pos,
                    group_id=group_id,
                    pattern_key=pattern_key,
                    hit_no=hit_no,
                    original_component=value,
                )
        finally:
            self.current_item = previous_item

    # -- 命令文本行（`.mcfunction`） ---------------------------------------
    def scan_lines(self, text: str, width_map: Mapping[str, str] | None = None) -> None:
        """逐行 `cmdkit.scan_line`；空行 / 注释行不建条目（6.1）。"""
        overrides = dict(width_map or {})
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            first = self.count_command(line)
            scan = cmdkit.scan_line(line)
            # P1-D：把这一行选择器里被按名引用的实体名登记下来（`scan` 再交给 `classify`）。
            self._collect_coupled(line)
            # B6：objective 引用（`setdisplay` / `objectives list`）同样逐行采集。
            self._collect_objective_refs(line)

            if not scan["recognized"]:
                pattern_key = f"cmd:{first}" if first else "cmd:"
                hit_no = self.bump(pattern_key)
                self.emit(
                    original=stripped,
                    loc=None,
                    width="none",
                    field_path=None,
                    slot=0,
                    group_type="single",
                    status="unsupported",
                    pattern_key=pattern_key,
                    hit_no=hit_no,
                    original_component=stripped,
                )
                continue

            literals = scan["literals"]
            if not literals:
                continue

            pattern_key = cmdkit.skeleton_hash(scan["skeleton"])
            hit_no = self.bump(pattern_key)
            group_id = entries.make_group_id(
                "line", source_file=self.source_file, skeleton=pattern_key, hit_no=hit_no
            )
            for literal in literals:
                key = str(literal["key"] or "")
                width = overrides.get(key, str(literal["width"]))
                # 8.4：`.mcfunction` 一律 line_key（按行身份重建整行）
                self.emit(
                    original=str(literal["text"]),
                    loc={"type": "line_key", "carrier": "command"},
                    width=width,
                    field_path=f"line[{lineno}]",
                    slot=int(literal["slot"]),
                    group_id=group_id,
                    pattern_key=pattern_key,
                    hit_no=hit_no,
                    original_component=stripped,
                )

    # -- A.9 语境 -----------------------------------------------------------
    def finalize(self) -> None:
        """收完所有面后统一算 `hints.context`，最后过 `entries` 的 schema 自检。"""
        self._assign_contexts()
        entries.validate_schema(self.payload)

    def _assign_contexts(self) -> None:
        usable = [face for face in self.faces if face["block_pos"] is not None]
        # **D41-P1 性能**：三档判据原本每个面都要扫全部面 / 全部实体（O(面数²)）。
        # 一个区块文件里出现几千个带字面时（真图 Timeless 的 r.0.-1.mca 有 3950 面、
        # 3698 个方块实体）单文件就要 100 秒以上，整图 scan 跑不完。
        # 这里先把面 / 实体装进空间索引，逐面查询时只看同一排 / 3×3 桶 / 27 个实体格，
        # 判据本身（半径、跨度、去重、排序、并列时取先出现者）一个字都没改。
        index = _ContextIndex(usable, self.entities)
        for face in usable:
            face["near"] = _near_types(face, self.entities, index)
        for face, links in self.face_links:
            if face["block_pos"] is None:
                text = ""
            else:
                text = (
                    _chain_context(face, usable, index)
                    or _bucket_context(face, usable, index)
                    or _entity_context(face, self.entities, index, face.get("near", ()))
                    or ""
                )
            for entry in links:
                entry["hints"]["context"] = text


# --------------------------------------------------------------------------
# A.9 三档判据
# --------------------------------------------------------------------------


def _same_block(item: Mapping[str, object], face: Mapping[str, object]) -> bool:
    """同一块方块的另一面不算「隔壁」（A.9「旁边写了什么」的最小解释）。

    TODO(spec-gap)：A.9 未显式排除同 `block_pos` 的对面，但不排除会产出
    `↳邻「」`（同一块牌背面全空）这种退化语境，故按「邻 = 另一块方块」处置。
    """
    if item["block_pos"] is None or face["block_pos"] is None:
        return item is face
    return list(item["block_pos"]) == list(face["block_pos"])  # type: ignore[arg-type]


#: 实体格边长：取 `ENTITY_RADIUS + 1`，保证「欧氏距离 ≤ 半径」的实体一定落在
#: 相邻的 27 个格子里（`|dx| ≤ r` ⇒ `⌊x/格⌋` 相差不超过 1）。格子只是**超集**，
#: 真正的判据仍是 `dx² + dy² + dz² ≤ r²`，所以取大一点不会漏、也不会多算。
_ENTITY_CELL = ENTITY_RADIUS + 1


class _ContextIndex:
    """A.9 三档判据的空间索引：把逐面全表扫描换成按需查表。

    只做**定位**：① 同排接续按 `(side, y, 另一轴坐标)` 归类并按轴排好；
    ② 一般邻域按 `(x//5, z//5)` 分桶；③ 邻域实体按 `(x//9, y//9, z//9)` 分格。
    命中/去重/门槛/并列取舍全部由原判据函数自己算，索引不参与判断。
    """

    __slots__ = ("faces", "order", "lines", "line_offsets", "buckets", "entity_cells")

    def __init__(
        self,
        faces: Sequence[Mapping[str, object]],
        entities: Sequence[Tuple[Tuple[int, int, int], str]],
    ) -> None:
        self.faces = faces
        #: `id(face) → 它在 `faces` 里的下标`：并列时「先出现者优先」要靠它还原。
        self.order: Dict[int, int] = {id(face): order for order, face in enumerate(faces)}
        #: `(side, y, 另一轴坐标, axis) → 该排上的面（沿 axis 升序）`
        self.lines: Dict[Tuple[object, int, int, int], List[Mapping[str, object]]] = {}
        #: 同一把键下 `id(face) → 它在排内第几个`
        self.line_offsets: Dict[Tuple[object, int, int, int], Dict[int, int]] = {}
        #: `(x//BUCKET_SIZE, z//BUCKET_SIZE) → 落在这个桶里的面（保持 faces 原序）`
        self.buckets: Dict[Tuple[int, int], List[Mapping[str, object]]] = {}
        #: `(x//_ENTITY_CELL, y//_ENTITY_CELL, z//_ENTITY_CELL) → [(pos, type), ...]`
        self.entity_cells: Dict[Tuple[int, int, int], List[Tuple[Tuple[int, int, int], str]]] = {}

        for face in faces:
            position = face["block_pos"]
            assert position is not None  # 调用方只传 usable（block_pos 非空）
            for axis in (0, 2):
                other = 2 if axis == 0 else 0
                key = (face["side"], int(position[1]), int(position[other]), axis)
                self.lines.setdefault(key, []).append(face)
            self.buckets.setdefault(
                (int(position[0]) // BUCKET_SIZE, int(position[2]) // BUCKET_SIZE), []
            ).append(face)

        for key, items in self.lines.items():
            axis = key[3]
            # 稳定排序：同排不同块的轴坐标必不相同（同一坐标就是同一块），
            # 故并列只可能来自同一块的两个面，而它们 `side` 不同、根本不在这把键下。
            items.sort(key=lambda item: int(item["block_pos"][axis]))  # type: ignore[index]
            self.line_offsets[key] = {id(item): order for order, item in enumerate(items)}

        for entity_pos, entity_type in entities:
            cell = (
                int(entity_pos[0]) // _ENTITY_CELL,
                int(entity_pos[1]) // _ENTITY_CELL,
                int(entity_pos[2]) // _ENTITY_CELL,
            )
            self.entity_cells.setdefault(cell, []).append((entity_pos, entity_type))

    # -- ① 同排接续 ---------------------------------------------------------
    def line(self, face: Mapping[str, object], axis: int) -> Tuple[List[Mapping[str, object]], int]:
        """返回（该面所在的那一排，面在排内的下标）。"""
        position = face["block_pos"]
        if position is None:  # pragma: no cover - usable 之外的面不会走到这里
            return [face], 0
        other = 2 if axis == 0 else 0
        key = (face["side"], int(position[1]), int(position[other]), axis)
        items = self.lines.get(key)
        if items is None:  # pragma: no cover - 建表时本面必然入过表
            return [face], 0
        return items, self.line_offsets[key][id(face)]

    # -- ② 一般邻域 ---------------------------------------------------------
    def neighbor_buckets(self, face: Mapping[str, object]) -> List[Mapping[str, object]]:
        """3×3 桶里的全部面（顺序不保证，判据函数自带并列取舍）。"""
        position = face["block_pos"]
        if position is None:  # pragma: no cover
            return []
        bx = int(position[0]) // BUCKET_SIZE
        bz = int(position[2]) // BUCKET_SIZE
        found: List[Mapping[str, object]] = []
        for ox in (-1, 0, 1):
            for oz in (-1, 0, 1):
                found.extend(self.buckets.get((bx + ox, bz + oz), ()))
        return found

    # -- ③ 邻域实体 ---------------------------------------------------------
    def entities_around(self, position: Sequence[int]) -> List[Tuple[Tuple[int, int, int], str]]:
        """半径上限内的候选实体（27 个格子，仍是超集）。"""
        cx = int(position[0]) // _ENTITY_CELL
        cy = int(position[1]) // _ENTITY_CELL
        cz = int(position[2]) // _ENTITY_CELL
        found: List[Tuple[Tuple[int, int, int], str]] = []
        for ox in (-1, 0, 1):
            for oy in (-1, 0, 1):
                for oz in (-1, 0, 1):
                    found.extend(self.entity_cells.get((cx + ox, cy + oy, cz + oz), ()))
        return found


def _chain_on_axis(
    face: Mapping[str, object],
    faces: Sequence[Mapping[str, object]],
    axis: int,
    index: "_ContextIndex | None" = None,
) -> str | None:
    """① 同排接续（单一轴、固定另一轴、相邻差 ≤ `span`、链长 ≥ 2）。

    `index` 为空间索引（`_assign_contexts` 建好传进来）；不传就退回逐面全表扫描，
    两条路径的判据与并列取舍完全一致，仅为速度差别。
    """
    position = face["block_pos"]
    other = 2 if axis == 0 else 0
    if index is not None:
        peers, index_of_face = index.line(face, axis)
        if len(peers) < 2:
            return None
    else:
        peers = [
            item
            for item in faces
            if item is not face
            and not _same_block(item, face)
            and item["side"] == face["side"]
            and item["block_pos"][1] == position[1]  # type: ignore[index]
            and item["block_pos"][other] == position[other]  # type: ignore[index]
        ]
        if not peers:
            return None
        peers = peers + [face]
        peers.sort(key=lambda item: (item["block_pos"][axis], item["block_pos"][other]))  # type: ignore[index]
        index_of_face = next(order for order, item in enumerate(peers) if item is face)

    low = index_of_face
    while low > 0 and (
        peers[low]["block_pos"][axis] - peers[low - 1]["block_pos"][axis]  # type: ignore[index]
        <= CHAIN_SPAN
    ):
        low -= 1
    high = index_of_face
    while high < len(peers) - 1 and (
        peers[high + 1]["block_pos"][axis] - peers[high]["block_pos"][axis]  # type: ignore[index]
        <= CHAIN_SPAN
    ):
        high += 1

    chain = peers[low : high + 1]
    if len(chain) < 2:
        return None
    # 链中第二块起必须存在「明显接续」，否则只是碰巧并排
    if not any(_starts_continuation(face_text(item)) for item in chain[1:]):
        return None

    # **下标重基**：`index_of_face` 是 `peers` 里的下标，而 `chain = peers[low:high+1]`
    # 是从 `low` 起切的子列表 ⇒ 拿去索引 `chain` 必须先减 `low`。此前直接用
    # `chain[index ± 1]`：`low > 0` 时读到的是错位的一块（「前一块」变成别人的块），
    # `low == 0` 且 `index == high` 时 `chain[index + 1]` 直接越界。
    # 真图 Timeless（26.1.2）`dimensions/minecraft/overworld/entities/r.1.-2.mca` 就是
    # 「取 context 的牌在链中间、且 `low > 0`」⇒ `IndexError: list index out of range`，
    # 整个 `scan` 中止。上一张图的告示牌链恰好 `low == 0` 才没炸。
    offset = index_of_face - low
    parts: List[str] = []
    if offset > 0 and face_text(chain[offset - 1]):
        parts.append(f"{CONNECT_PREV}「{face_text(chain[offset - 1])}」")
    if offset < len(chain) - 1 and face_text(chain[offset + 1]):
        parts.append(f"{CONNECT_NEXT}「{face_text(chain[offset + 1])}」")
    return " ".join(parts) if parts else None


def _chain_context(
    face: Mapping[str, object],
    faces: Sequence[Mapping[str, object]],
    index: "_ContextIndex | None" = None,
) -> str | None:
    """① 档入口：两轴同时满足时按 `x` 优先、只取一条链（A.9 MUST）。"""
    for axis in (0, 2):
        found = _chain_on_axis(face, faces, axis, index)
        if found:
            return found
    return None


def _bucket_context(
    face: Mapping[str, object],
    faces: Sequence[Mapping[str, object]],
    index: "_ContextIndex | None" = None,
) -> str | None:
    """② 一般邻域：`(x//5, z//5)` 3×3 桶 + 距离上限，取最近一条。"""
    position = face["block_pos"]
    # 有索引就只扫 3×3 桶（判据里的桶距离检查照旧，作为「桶内也可能超距」的兜底）。
    candidates = index.neighbor_buckets(face) if index is not None else faces
    best: Mapping[str, object] | None = None
    best_rank: Tuple[int, int, int, int, int] | None = None
    for item in candidates:
        if item is face or _same_block(item, face):
            continue
        if not face_text(item):
            # 空白面（全空告示牌的反面）不构成「旁边写了什么」，跳过以免产出 `↳邻「」`
            continue
        other = item["block_pos"]
        dx = other[0] - position[0]  # type: ignore[index]
        dy = other[1] - position[1]  # type: ignore[index]
        dz = other[2] - position[2]  # type: ignore[index]
        if abs(dy) > NEIGHBOR_DY or max(abs(dx), abs(dz)) > NEIGHBOR_DIST:
            continue
        if abs(other[0] // BUCKET_SIZE - position[0] // BUCKET_SIZE) > 1 or (  # type: ignore[index]
            abs(other[2] // BUCKET_SIZE - position[2] // BUCKET_SIZE) > 1  # type: ignore[index]
        ):
            continue
        # 最后一档是「先出现者优先」：老实现靠 `list.sort` 的稳定性，
        # 这里显式带上全局面序，保证索引打乱遍历顺序后取舍结果不变。
        rank = (
            abs(dy),
            abs(dx) + abs(dz),
            int(other[0]),  # type: ignore[index]
            int(other[2]),  # type: ignore[index]
            index.order[id(item)] if index is not None else 0,
        )
        if best_rank is None or rank < best_rank:
            best, best_rank = item, rank
    if best is None:
        return None
    return f"{NEAR_PREV}「{face_text(best)}」"


def _near_types(
    face: Mapping[str, object],
    entities: Iterable[Tuple[Tuple[int, int, int], str]],
    index: "_ContextIndex | None" = None,
) -> List[str]:
    """③ 档素材：半径 `r=8`（欧氏）内的方块实体类型，去重、字典序、最多 4 个。"""
    position = face["block_pos"]
    if position is None:
        return []
    candidates = index.entities_around(position) if index is not None else entities
    found = set()
    for entity_pos, entity_type in candidates:
        if list(entity_pos) == list(position):
            continue
        dx = entity_pos[0] - position[0]  # type: ignore[index]
        dy = entity_pos[1] - position[1]  # type: ignore[index]
        dz = entity_pos[2] - position[2]  # type: ignore[index]
        if dx * dx + dy * dy + dz * dz <= ENTITY_RADIUS * ENTITY_RADIUS:
            found.add(entity_type)
    return sorted(found)[:4]


def _entity_context(
    face: Mapping[str, object],
    entities: Iterable[Tuple[Tuple[int, int, int], str]],
    index: "_ContextIndex | None" = None,
    types: Iterable[str] | None = None,
) -> str | None:
    """③ 邻域实体类型档。"""
    # `types` 是 `_assign_contexts` 已经算好的 `face["near"]`：同一批实体、
    # 同一套判据，没必要再扫一遍（真图上这就是每面 3698 次重复遍历）。
    resolved = list(types) if types is not None else _near_types(face, entities, index)
    if not resolved:
        return None
    return f"{BESIDE_PREV} {', '.join(resolved)}"


# --------------------------------------------------------------------------
# 文件级入口
# --------------------------------------------------------------------------


def _string_items(tag: nbt.Tag) -> List[str]:
    """`TAG_List` 里的字符串元素（非字符串元素按空串占位，保下标）。"""
    if tag is None or tag.type_id != nbt.TAG_LIST:
        return []
    return [str(item.value) if item.type_id == nbt.TAG_STRING else "" for item in tag.value.items]  # type: ignore[union-attr]


def _page_texts(tag: nbt.Tag) -> List[str]:
    """成书 `pages` 的**逐页可见文本**：下标对齐，无可见文本的页用空串占位。

    26.3 的 `WrittenBookContent.pages` 元素是 `Filterable<Component>`（`javap -p` 实证），
    存档里落成 **`TAG_Compound` 文本组件**；旧版才是 `TAG_String`。此前这里走
    `_string_items()`，复合元素全被折成 `""`、再被 `_emit_book()` 的空页过滤吃掉 ⇒
    `pages` 路径 0 条 entry，页里的英文全漏。

    职责按层分开：`book` 负责「一页算什么文本、是不是 translate 页」，`detect` 只负责
    「把每页的可见文本变成一条 entry 或空」。

    * `page_kind(item) == "translate"` ⇒ **空串**，不建条目（D40 修正 1）。真图规则书的
      分隔页是 `{text:"----\\n", extra:[{translate:"book.…madeby"}]}`：页首有可见字面
      （分隔线），但整页靠键显示。若在这里返回分隔线，就会建出一条「分隔线」条目，
      模型返回非空译文时**会写书页** —— 违反需求 §一.1「translate 页书页零字节改动」。
    * 其它页取 `book.visible_text()`：页首槽 **+ `extra` 按渲染顺序拼接**（D40 修正 2）。
      真图 5/8 的 `text` 页带 `extra`（新闻书第 0 页：标题在页首、整段英文在
      `extra[0].text`），只抽页首的话那段英文永远抽不到、翻不了（需求 §2.3）。

    一页仍然只是「一条 entry 或空」，`extra[]` 里的小字**不**拆成独立条目：它和页首
    文本在同一个渲染块里，拆开会各翻一半、拼回去还重复。写回侧由
    `book.rewrite_page()` 把页首写成译文、其余槽清空，所以不会重复渲染。
    """
    if tag is None or tag.type_id != nbt.TAG_LIST:
        return []
    return [
        "" if book.page_kind(item) == "translate" else book.visible_text(item)
        for item in tag.value.items  # type: ignore[union-attr]
    ]


def _maybe_gunzip(raw: bytes) -> bytes:
    """8.2：`.dat` / `level.dat` / `.nbt` 可能是 gzip；不是就按裸 NBT 处理。"""
    if raw[:2] == b"\x1f\x8b":
        return gzip.decompress(raw)
    return raw


def _scan_mca(src: sources.Source, ctx: _Context) -> None:
    """6.1 四步流程：header → 解压 → 预筛 → 解析递归。"""
    try:
        plane = region.read(src.abs_path)
    except (OSError, region.RegionError) as exc:
        ctx.scan_failures.append(
            {
                "source_file": ctx.source_file,
                "chunk_index": None,
                "reason": f"{SCAN_PARSE}: {exc}",
            }
        )
        return

    for index in sorted(plane.chunks):
        chunk = plane.chunks[index]
        if chunk.compression in UNSUPPORTED_COMPRESSION:
            # 8.2：类型 4 / 127 不解析、不用 zlib 误解压，只登记
            ctx.skipped_compression.append(
                {"source_file": ctx.source_file, "chunk_index": index}
            )
            continue
        if chunk.nbt_bytes is None:
            ctx.scan_failures.append(
                {
                    "source_file": ctx.source_file,
                    "chunk_index": index,
                    "reason": f"{SCAN_PARSE}: chunk 解压失败（compression={chunk.compression}）",
                }
            )
            continue
        if not prefilter.match(chunk.nbt_bytes):
            continue
        try:
            node = nbt.parse(chunk.nbt_bytes)
        except nbt.NbtError as exc:
            ctx.scan_failures.append(
                {
                    "source_file": ctx.source_file,
                    "chunk_index": index,
                    "reason": f"{SCAN_PARSE}: {exc}",
                }
            )
            continue
        ctx.walk(node.tag, "", [chunk.x, chunk.z], None)


def _scan_nbt_bytes(src: sources.Source, ctx: _Context) -> None:
    raw = src.read_bytes()
    try:
        data = _maybe_gunzip(raw)
    except OSError as exc:
        ctx.scan_failures.append(
            {"source_file": ctx.source_file, "chunk_index": None, "reason": f"{SCAN_PARSE}: {exc}"}
        )
        return
    try:
        node = nbt.parse(data)
    except nbt.NbtError as exc:
        ctx.scan_failures.append(
            {"source_file": ctx.source_file, "chunk_index": None, "reason": f"{SCAN_PARSE}: {exc}"}
        )
        return

    if ctx.level_dat:
        data_tag = nbt.compound_get(node.tag, "Data")
        if data_tag is not None:
            ctx.walk(data_tag, "Data", None, None, scope=True)
        return
    ctx.walk(node.tag, "", None, None)


def lang_name_of(src: sources.Source) -> str:
    """语言文件在**包内**的路径：zip 内条目取条目名，目录文件取 `rel`。"""
    return str(src.entry or src.rel)


def is_lang_source(src: sources.Source) -> bool:
    """该输入是否为语言文件（8.5 G1，含 zip 顶层前缀归一化）。"""
    return packs.is_lang_path(lang_name_of(src))


def is_data_json_source(src: sources.Source) -> bool:
    """该输入是否为**数据包 JSON**（8.1 `json_string` 载体的唯一入口）。

    只认 `data/` 下的 `.json`：8.1 的载体表把 `json_string` 归在**数据包**这一行，
    资源包 / 光影包那一行只有 `lang_key`。`assets/**/*.json`（如 `sounds.json`）里
    的 `subtitle` 是**翻译键**而不是字面量（8.5「`translate:"X"` 是翻译键而非字面量，
    不得 patch」同理），按 `json_string` 收会把它当可译文本毁掉 —— 所以不纳入。
    `pack.mcmeta` 的 `file_kind` 是 `mcmeta`，天然落空。
    """
    if src.file_kind != "json":
        return False
    return packs.strip_pack_prefix(lang_name_of(src)).startswith("data/")


def _json_path(parent: str, name: str) -> str:
    """JSON 路径拼接：`display.title.text`；根级键就是键本身。"""
    return f"{parent}.{name}" if parent else name


def _scan_json(src: sources.Source, ctx: "_Context") -> None:
    """数据包 JSON：按 A.4 的内联键 / 数组键逐值产出 `json_string` 条目（8.1）。

    * `INLINE_TEXT_KEYS` 上的字符串值 ⇒ 一条 `Entry`，`field_path` 是该值的 JSON 路径；
    * `ARRAY_TEXT_KEYS` 上的字符串列表 ⇒ 每个非空元素一条，`slot` 是数组下标；
    * 其余容器递归下钻（`extra` 里嵌组件对象的情形靠这一步收，9.2 #6 同理）。
    * `name` **不处理**（A.4：JSON 的 `name` 常为模型部件名）；`translate` 的键值
      也不收（8.5：它是翻译键而非字面量）。

    键名含 `.` / `[` / `]` 时无法用 JSON 路径无歧义表达，整条跳过 —— 数据包的
    可译键（A.4 全集）不含这些字符，跳过不会造成静默漏译。
    """
    name = lang_name_of(src)
    try:
        document = json.loads(src.read_bytes().decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise DetectError(f"{name} 不是合法 JSON: {exc}") from exc
    _walk_json(document, "", ctx)


def _walk_json(node: object, path: str, ctx: "_Context", slot: int = 0) -> None:
    """递归遍历解析后的 JSON（同层键名字典序，与 6.1 #2 的 NBT 口径一致）。

    `slot` 是**最近的数组下标**：`stable_key` 会剥掉 `[n]`（4.7 要求不含可变下标），
    于是 `lore[0].text` 与 `lore[1].text` 剥完都成了 `lore.text` —— 必须靠 `slot`
    把它们分开，否则两条的 `uid` 会撞（schema 会直接判错）。NBT 链路（P0 修复）
    现在走 `_nearest_slot()` 同口径取 slot；跨 chunk 的同结构条目再由 D31 的
    `stable_key` 中的 `chunk` 坐标分开（非 `.mca` 载体 `chunk = null`）。
    """
    if isinstance(node, Mapping):
        for key in sorted(node):
            name = str(key)
            if any(mark in name for mark in _JSON_PATH_RESERVED):
                continue
            _emit_json_value(name, node[key], _json_path(path, name), ctx, slot)
        return
    if isinstance(node, list):
        for index, item in enumerate(node):
            _walk_json(item, f"{path}[{index}]", ctx, index)


def _emit_json_value(
    name: str, value: object, path: str, ctx: "_Context", slot: int = 0
) -> None:
    """按 A.4 的两张键表决定「这里要不要建条目」。"""
    if isinstance(value, str):
        if name in registry.INLINE_TEXT_KEYS and value.strip():
            ctx.emit(
                original=value,
                loc={"type": "json_string", "carrier": JSON_CARRIER},
                width=JSON_WIDTHS.get(name, "none"),
                field_path=path,
                slot=slot,
            )
        elif value.strip() and is_component_json(value):
            # I-05：白名单外的键上挂着一个文本组件 JSON ⇒ 低置信兜底（不派发、不写回）。
            # 排在 `INLINE_TEXT_KEYS` 之后，保证已有 high 条目不被降级。
            ctx.emit(
                original=value,
                loc={"type": "json_string", "carrier": JSON_CARRIER},
                width="none",
                field_path=path,
                slot=slot,
                conf="low",
            )
        return
    if isinstance(value, list) and name in registry.ARRAY_TEXT_KEYS:
        for index, item in enumerate(value):
            item_path = f"{path}[{index}]"
            if isinstance(item, str):
                if item.strip():
                    ctx.emit(
                        original=item,
                        loc={"type": "json_string", "carrier": JSON_CARRIER},
                        width=JSON_WIDTHS.get(name, "none"),
                        field_path=item_path,
                        slot=index,
                    )
                continue
            _walk_json(item, item_path, ctx, index)
        return
    _walk_json(value, path, ctx, slot)


#: I-02：语言文件里「同一块牌子 / 同一页」的逐行拆分键（`sign.house.x.line_1` …）。
_LANG_LINE_KEY = re.compile(r"^(?P<stem>.+?[._]line_)(?P<no>\d+)$")


def _line_family(mapping: Mapping[str, object]) -> Dict[str, str]:
    """把 `…line_N` 键族的同组原文拼成一句 `hints.context`（按行号升序，` / ` 分隔）。

    I-02 的 lang 侧：`sign.house.revelation_10.line_1..4` 按「一键一条」下发时，模型
    只看到半句 ⇒ 真图 7 条返回空串。整族原文拼进 `context` 后模型能先理解整面再断行。
    只收**同族至少两行**的键 —— 单行键族拼出来就是把原文再抄一遍，纯浪费 token。

    返回 `{键: context}`，只含参与键族的键；其它键不进字典，`hints.context` 保持空串。
    `context` 进 `cache_key`（4.2 既定口径）⇒ 只让这批键的旧缓存失效。
    """
    families: Dict[str, Dict[int, str]] = {}
    for key, text in mapping.items():
        matched = _LANG_LINE_KEY.match(str(key))
        if matched is None:
            continue
        number = int(matched.group("no"))
        if number < 1:
            continue
        families.setdefault(str(matched.group("stem")), {})[number] = str(text)
    contexts: Dict[str, str] = {}
    for stem, lines in families.items():
        if len(lines) < 2:
            continue
        joined = " / ".join(lines[number] for number in sorted(lines))
        text = "同一块牌子/同一页的整面原文（按行序）：" + joined
        for number in lines:
            contexts[f"{stem}{number}"] = text
    return contexts


def _scan_lang(src: sources.Source, ctx: "_Context") -> None:
    """语言文件：逐键产出 `lang_key` 条目（8.5 / 9.3）。

    一条 `Entry` 对应一个**键**，`loc.key` 是键名，`original` 是该键的值。
    `field_path = lang:<key>` 同时是 `entries.stable_key()` 里 `lang_key` 档的身份
    （与 `source_file` 一起定位，不依赖行号）。
    """
    name = lang_name_of(src)
    if not packs.is_source_lang(name):
        # 8.5：条目**只从源语言**（`en_us` 及别名）生产。`zh_cn.*` 是写回目标 ——
        # 给它建条目等于把中文再送进翻译一遍，`verify` 还会把它算成「该翻未翻」。
        return
    raw = src.read_bytes()
    info = packs.lang_path_info(name)
    if info is None:
        return
    language, extension = info
    # 8.5 G4：条目的 `loc.lang` 存**归一化后**的语言码（`en_US` / `en_us_legacy` → `en_us`），
    # 免得下游为了比一个代码再实现一份别名表（I8）。
    language = packs.normalize_code(language)
    try:
        mapping = packs.parse(name, raw)
    except packs.LangError as exc:
        raise DetectError(str(exc)) from exc
    slot = 0
    # I-02：`…line_1..4` 键族把整组原文拼进 `hints.context`（见 `_line_family`）。
    families = _line_family(mapping)
    for key, text in mapping.items():
        if key in packs.FORCED:
            # 8.5 G2：`FORCED` 三键由 `packs.plan_lang` **无条件写死**（简体中文 / 中国 /
            # zh_cn），不参与翻译。给它们建条目只会让 `verify` 把「译文 ≠ 写死值」
            # 判成该翻未翻，也会白花 API 调用 —— 所以不建条目，不是静默漏译。
            continue
        if not str(text).strip():
            continue  # 空值不产出条目（没有可翻的字）
        entry = ctx.emit(
            original=str(text),
            loc={
                "type": "lang_key",
                "carrier": LANG_CARRIER,
                "key": str(key),
                "lang": language,
                "extension": extension,
            },
            width="none",
            field_path=f"lang:{key}",
            slot=slot,
        )
        # `context` 只能在 emit 之后补：`_hints_of` 是统一入口（不接语料参数），
        # 而 `finalize()` 的 schema 自检在本函数返回后才跑，此刻改仍在自检之前。
        if str(key) in families:
            entry["hints"]["context"] = families[str(key)]
        slot += 1


def detect_file(src: sources.Source, mc_band: str) -> dict:
    """探测一个输入文件，返回条目 / 稳定键 / 面对象 / census / 失败清单。"""
    level_dat = src.file_kind == "level_dat"
    ctx = _Context(src.rel, mc_band, level_dat=level_dat, source_rel=src.rel)
    try:
        if src.file_kind == "mca":
            _scan_mca(src, ctx)
        elif src.file_kind in ("level_dat", "nbt", "dat"):
            _scan_nbt_bytes(src, ctx)
        elif src.file_kind == "mcfunction":
            text = src.read_bytes().decode("utf-8", errors="replace")
            ctx.scan_lines(text)
        elif is_lang_source(src):
            _scan_lang(src, ctx)
        elif is_data_json_source(src):
            _scan_json(src, ctx)
        # mcmeta / 非语言非数据包 json / other：不产出条目（pack.mcmeta 由 scan 单独读）
    except sources.SourcesError as exc:
        ctx.scan_failures.append(
            {"source_file": ctx.source_file, "chunk_index": None, "reason": f"{SCAN_PARSE}: {exc}"}
        )
    ctx.finalize()
    return ctx.result()


def detect_lines(
    source_file: str,
    text: str,
    width_map: Mapping[str, str] | None = None,
    mc_band: str = "any",
) -> Tuple[List[dict], Dict[str, str], Dict[str, int]]:
    """`.mcfunction` 文本入口：返回 `(entries, stable_keys, census)`。"""
    ctx = _Context(source_file, mc_band)
    ctx.scan_lines(text, width_map)
    ctx.finalize()
    result = ctx.result()
    return result["entries"], result["stable_keys"], result["census"]


def detect_nbt(
    source_file: str,
    node: nbt.Node,
    mc_band: str = "any",
    kind: str = "nbt",
    chunk: Sequence[int] | None = None,
) -> dict:
    """`.nbt` / `.dat` / `level.dat` 复用入口（已经过 `nbt.parse` 的树）。"""
    ctx = _Context(source_file, mc_band, level_dat=(kind == "level_dat"))
    if ctx.level_dat:
        data_tag = nbt.compound_get(node.tag, "Data")
        if data_tag is not None:
            ctx.walk(data_tag, "Data", chunk, None, scope=True)
    else:
        ctx.walk(node.tag, "", chunk, None)
    ctx.finalize()
    return ctx.result()


# --------------------------------------------------------------------------
# 自测（`python scripts/detect.py` → `PASS detect`）
# --------------------------------------------------------------------------

_CASES: List = []
_FIXTURES: object | None = None


def _fixtures():
    """惰性导入 `fixtures.py`（自测专用，**生产路径永不调用**）。

    测试不在 skill 里（项目约定：skill 只放本体、测试放工作区），所以路径不能靠
    `<skill>/tests` 推断 —— skill 也不该去猜开发者的测试放在哪。只认一个环境变量：

        MC_L10N_TESTS=<工作区>/mc-l10n-tests

    没设就抛一句明确的话。这条分支只在跑自测时才走得到，不影响任何生产行为。
    """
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


def _source_of(root: pathlib.Path, rel: str) -> sources.Source:
    """在夹具根下按 `rel` 取 `Source`（顺序无关）。"""
    for source in sources.iter_sources(root):
        if source.rel == rel:
            return source
    raise AssertionError(f"夹具里找不到 {rel}")


def _detect_rel(root: pathlib.Path, rel: str, mc_band: str = "any") -> dict:
    return detect_file(_source_of(root, rel), mc_band)


def _payload_of(result: Mapping[str, object]) -> dict:
    """把 `detect_file` 的返回包成 4.1 顶层形状，供 `entries.validate_schema` 自检。"""
    return {
        "schema": entries.SCHEMA_VERSION,
        "entries": result["entries"],
        "stable_keys": result["stable_keys"],
    }


def _front_faces(result: Mapping[str, object]) -> List[dict]:
    """某次探测里所有 `front_text` 面的 4 条条目（按 `block_pos` 升序）。"""
    picked = [
        entry
        for entry in result["entries"]  # type: ignore[index]
        if entries.is_face_entry(entry) and "front_text" in str(entry["field_path"])
    ]
    picked.sort(key=lambda entry: (list(entry["block_pos"] or []), entry["slot"]))
    return picked


@_case
def case_sign_face_four_slots() -> None:
    """① 告示牌面固定 4 槽：同组、slot 0–3、空槽 why、稳定键齐全。"""
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        root = fx.make_world(pathlib.Path(tmpdir))
        result = _detect_rel(root, "region/r.0.0.mca")
        face = _front_faces(result)
        assert len(face) == 4, f"front_text 必须 4 条，实际 {len(face)}"
        assert [entry["slot"] for entry in face] == [0, 1, 2, 3], "slot 必须是 0..3"
        assert [entry["original"] for entry in face] == ["Welcome to", "the gate", "", ""], (
            f"槽内容不符: {[entry['original'] for entry in face]}"
        )
        assert len({entry["group_id"] for entry in face}) == 1, "同面必须共用一个 group_id"
        assert all(entry["uid"] in result["stable_keys"] for entry in face), "稳定键必须齐全"
        for entry in face[2:]:
            assert entry["why"] == "face:empty-slot", (
                f"空槽 {entry['slot']} 的 why 必须是 face:empty-slot，实际 {entry['why']!r}"
            )
        face_obj = next(item for item in result["faces"] if item["side"] == "front_text")
        assert face_obj["block_pos"] == [0, 64, 0], f"面坐标不符: {face_obj['block_pos']}"
        assert face_obj["txt"] == ["Welcome to", "the gate", "", ""], "面对象 txt 必须是 4 槽"


@_case
def case_i13_empty_face_group_skipped() -> None:
    """I-13：四槽全空的面不建条目；面对象必须留在 `faces` 里（保 context 几何）。

    混合面（只填一槽）一条都不能少 —— 逐槽删会破坏 D11 长译文分布与 `messages[n]` 身份。
    """
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        root = fx.make_world(pathlib.Path(tmpdir))
        result = _detect_rel(root, "region/r.0.0.mca")
        back = [
            entry
            for entry in result["entries"]
            if str(entry["field_path"]).startswith("block_entities[0].back_text")
        ]
        assert back == [], f"四槽全空的面不得建条目: {[e['original'] for e in back]}"
        assert result["skipped_empty_faces"] == 1, (
            f"空面计数应为 1，实际 {result['skipped_empty_faces']}"
        )
        assert len(_front_faces(result)) == 4, "有字面的四槽一条都不能少"
        # 几何必须保：`_assign_contexts` 用全部面建空间索引，少一面会让邻近有字牌子的
        # context 变化 ⇒ `group_cache_key` 变 ⇒ 已付费的组缓存整体失效。
        assert {face["side"] for face in result["faces"]} == {"front_text", "back_text"}, (
            f"空面对象必须照旧进 faces: {[f['side'] for f in result['faces']]}"
        )

        # 混合面：背面只填第 3 槽 ⇒ 仍是 4 条
        node = fx.chunk_nbt(0, 0)
        sign = nbt.get_path(node, "block_entities[0]")
        assert sign is not None
        back_text = nbt.compound_get(sign, "back_text")
        assert back_text is not None
        messages = nbt.compound_get(back_text, "messages")
        assert messages is not None
        messages.value.items[2] = nbt.make_string("Only one")
        (root / "region" / "r.1.0.mca").write_bytes(fx.build_mca({1: nbt.dump(node)}))
        mixed = _detect_rel(root, "region/r.1.0.mca")
        mixed_back = [
            entry
            for entry in mixed["entries"]
            if str(entry["field_path"]).startswith("block_entities[0].back_text")
        ]
        assert [entry["slot"] for entry in mixed_back] == [0, 1, 2, 3], (
            f"混合面必须仍是 4 槽: {[e['slot'] for e in mixed_back]}"
        )
        assert mixed["skipped_empty_faces"] == 0, "混合面不是空面，不得计入"


@_case
def case_sign_face_identity_sound() -> None:
    """② 四个 uid 互不相同；schema 自检通过；D20 撞组清单为空。"""
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        root = fx.make_world(pathlib.Path(tmpdir))
        result = _detect_rel(root, "region/r.0.0.mca")
        face = _front_faces(result)
        uids = [entry["uid"] for entry in face]
        assert len(set(uids)) == 4, f"4 个槽的 uid 必须互不相同: {uids}"
        entries.validate_schema(_payload_of(result))
        collisions = entries.check_group_collision(result["entries"])
        assert collisions == [], f"不应有撞组: {collisions}"
        assert all(entry["uid"] not in (None, "", _PLACEHOLDER_UID) for entry in face)


@_case
def case_command_block_down_drill() -> None:
    """③ 命令方块 `Command` 下钻：1 条 `cmd_component`，原文取组件内文本。"""
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        root = fx.make_world(pathlib.Path(tmpdir))
        result = _detect_rel(root, "region/r.0.0.mca")
        commands = [
            entry
            for entry in result["entries"]
            if isinstance(entry["loc"], Mapping) and entry["loc"].get("type") == "cmd_component"
        ]
        assert len(commands) == 1, f"Command 应下钻出 1 条，实际 {len(commands)}"
        command = commands[0]
        assert command["original"] == "Hello brave adventurer", (
            f"原文必须是组件内文本，实际 {command['original']!r}"
        )
        assert command["original_component"] == 'tellraw @a {"text":"Hello brave adventurer"}', (
            "original_component 必须保存整条命令"
        )
        assert command["field_path"] == "block_entities[1].Command", (
            f"field_path 不符: {command['field_path']}"
        )
        face_groups = {entry["group_id"] for entry in _front_faces(result)}
        assert command["group_id"] not in face_groups, "命令条目的组不得与告示牌面同组"
        assert result["census"] == {"tellraw": 1}, f"census 不符: {result['census']}"


@_case
def case_mcfunction_line_identity() -> None:
    """④ `.mcfunction` 三行 ⇒ 1 / 1 / 2 条，全 `line_key`，同行共组。"""
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        root = fx.make_world(pathlib.Path(tmpdir))
        result = _detect_rel(root, "datapacks/demo/data/demo/function/main.mcfunction")
        by_line: Dict[str, List[dict]] = {}
        for entry in result["entries"]:
            by_line.setdefault(str(entry["field_path"]), []).append(entry)
        assert sorted(by_line) == ["line[1]", "line[2]", "line[3]"], f"行号不符: {sorted(by_line)}"
        counts = {name: len(by_line[name]) for name in sorted(by_line)}
        assert counts == {"line[1]": 1, "line[2]": 1, "line[3]": 2}, f"每行条目数不符: {counts}"
        assert all(entry["loc"]["type"] == "line_key" for entry in result["entries"]), (
            "8.4：.mcfunction 一律 line_key"
        )
        third = by_line["line[3]"]
        assert [entry["slot"] for entry in third] == [0, 1], "第 3 行两个字面量 slot 必须 0 / 1"
        assert [entry["original"] for entry in third] == ["Line one", "Line two"], "lore 两条原文不符"
        assert len({entry["group_id"] for entry in third}) == 1, "同一行必须共组"
        assert third[0]["group_id"] != by_line["line[1]"][0]["group_id"], "不同行不得同组"


@_case
def case_same_skeleton_distinct_group() -> None:
    """⑤ 同骨架两行 ⇒ `hit_no` 生效，`group_id` / `uid` 均不同（9.1 id 稳定性）。"""
    text = 'tellraw @a {"text":"One"}\ntellraw @a {"text":"Two"}\n'
    made, keys, census = detect_lines("data/x/function/dup.mcfunction", text)
    assert len(made) == 2, f"两行应各 1 条，实际 {len(made)}"
    assert made[0]["uid"] != made[1]["uid"], "同骨架不同命中的 uid 不得相同"
    assert made[0]["group_id"] != made[1]["group_id"], "同骨架不同命中的 group_id 不得相同"
    assert [entry["slot"] for entry in made] == [0, 0], "各自是独立行，slot 都从 0 起"
    assert census == {"tellraw": 2}, f"census 不符: {census}"
    assert all(entry["uid"] in keys for entry in made), "稳定键必须齐全"
    assert all(entry["hints"]["context"] == "" for entry in made), ".mcfunction 无面语境"
    assert made[0]["original"] == "One" and made[1]["original"] == "Two"


@_case
def case_level_dat_boundary() -> None:
    """⑥ `level.dat` 边界：只 `LevelName` 为 todo，其余字符串 skipped + `scope:level-dat`。"""
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        root = fx.make_world(pathlib.Path(tmpdir))
        result = _detect_rel(root, "level.dat")
        paths = [entry["field_path"] for entry in result["entries"]]
        todo = [entry for entry in result["entries"] if entry["status"] == "todo"]
        assert [entry["field_path"] for entry in todo] == ["Data.LevelName"], (
            f"只有 Data.LevelName 是 todo，实际 {[entry['field_path'] for entry in todo]}"
        )
        assert todo[0]["original"] == "Test World", "世界名原文不符"
        skipped = [entry for entry in result["entries"] if entry["status"] == "skipped"]
        assert {entry["why"] for entry in skipped} == {"scope:level-dat"}, (
            f"skipped 的 why 必须是 scope:level-dat: {[entry['why'] for entry in skipped]}"
        )
        assert sorted(entry["field_path"] for entry in skipped) == [
            "Data.GameRules.doDaylightCycle",
            "Data.Version.Name",
        ], f"skipped 字段不符: {sorted(entry['field_path'] for entry in skipped)}"
        assert "Data.Player.playerGameType" not in paths, "非字符串字段不得建条目"
        assert not any(entry["status"] == "unsupported" for entry in result["entries"]), (
            "level.dat 的越界字段不得进 unsupported 清单"
        )


@_case
def case_context_chain_three_signs() -> None:
    """⑦ 三块同排牌：中间块同时拿到 `↳上` / `↳下`，两端各一条，孤牌为空串。"""
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        root = fx.make_context_world(pathlib.Path(tmpdir))
        result = _detect_rel(root, "region/r.0.0.mca")
        by_x: Dict[int, dict] = {}
        for entry in _front_faces(result):
            if entry["slot"] == 0:
                by_x[int(list(entry["block_pos"])[0])] = entry
        assert sorted(by_x) == [0, 1, 2, 10], f"四块牌的 x 不符: {sorted(by_x)}"
        middle = by_x[1]["hints"]["context"]
        head = by_x[0]["hints"]["context"]
        tail = by_x[2]["hints"]["context"]
        lonely = by_x[10]["hints"]["context"]
        print(f"  语境: x=0 {head!r} | x=1 {middle!r} | x=2 {tail!r} | x=10 {lonely!r}")
        assert f"{CONNECT_PREV}" in middle and f"{CONNECT_NEXT}" in middle, (
            f"中间块必须同时有 ↳上 与 ↳下，实际 {middle!r}"
        )
        assert CONNECT_PREV not in head and CONNECT_NEXT in head, f"首块只有 ↳下，实际 {head!r}"
        assert CONNECT_PREV in tail and CONNECT_NEXT not in tail, f"末块只有 ↳上，实际 {tail!r}"
        assert lonely == "", f"孤立块三档都不该命中，实际 {lonely!r}"
        assert by_x[1]["original"] == by_x[1]["ref"] == by_x[1]["parts"][0] == "place the key on", (
            "语境不得改写 original / ref / parts"
        )
        assert set(middle) & {"↳邻", "↳旁"} == set(), f"命中 ① 后不得跨档拼接，实际 {middle!r}"
        assert len(result["faces"]) == 8, f"4 块牌 × 2 面 = 8 个面对象，实际 {len(result['faces'])}"


@_case
def case_detect_is_deterministic() -> None:
    """⑧ 同文件扫两次：uid / group_id / context 三项完全一致（4.2 稳定性边界）。"""
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        root = fx.make_context_world(pathlib.Path(tmpdir))
        first = _detect_rel(root, "region/r.0.0.mca")
        second = _detect_rel(root, "region/r.0.0.mca")
        left = [
            (entry["uid"], entry["group_id"], entry["hints"]["context"], entry["slot"])
            for entry in first["entries"]
        ]
        right = [
            (entry["uid"], entry["group_id"], entry["hints"]["context"], entry["slot"])
            for entry in second["entries"]
        ]
        assert left == right, "两次探测的 (uid, group_id, context, slot) 必须完全相同"
        assert first["stable_keys"] == second["stable_keys"], "两次探测的稳定键映射必须一致"
        assert first["census"] == second["census"], "两次探测的 census 必须一致"


@_case
def case_unrecognized_command_entry() -> None:
    """⑨ 未识别命令 ⇒ 1 条 `unsupported`，`loc` / `field_path` 均为 null，census 计入首词。

    K1 / D33：`execute` 已登记为 `component` 族（真图 1090 条），本例改用一个
    确实**未登记**的伪造首词，专门守住「未登记族仍须建正式 unsupported 条目」
    这条 I9 边界 —— 闸门第 1 道的判据本身不放宽。
    """
    text = "bogusverb as @a run say hi\n"
    made, keys, census = detect_lines("data/x/function/odd.mcfunction", text)
    assert len(made) == 1, f"未识别命令必须且只能建 1 条，实际 {len(made)}"
    entry = made[0]
    assert entry["status"] == "unsupported", f"状态必须是 unsupported，实际 {entry['status']!r}"
    assert entry["loc"] is None, f"loc 必须为 null，实际 {entry['loc']!r}"
    assert entry["field_path"] is None, f"field_path 必须为 null，实际 {entry['field_path']!r}"
    assert entry["uid"] and entry["uid"] in keys, "unsupported 条目也必须有稳定键（I9）"
    assert census == {"bogusverb": 1}, f"census 必须按首词计数，实际 {census}"
    assert entry["original"] == "bogusverb as @a run say hi", "原文必须是整行"
    entries.validate_schema(
        {"schema": entries.SCHEMA_VERSION, "entries": made, "stable_keys": keys}
    )
    # 9.1 id 稳定性：两行未识别命令的 uid 不得相同（验 `cmd:<首词>` 计数分桶生效）
    twice, twice_keys, twice_census = detect_lines(
        "data/x/function/odd.mcfunction", text * 2
    )
    assert len(twice) == 2, f"两行未识别命令应各 1 条，实际 {len(twice)}"
    assert twice[0]["uid"] != twice[1]["uid"], "同首词的两条 unsupported 不得撞 uid"
    assert twice_census == {"bogusverb": 2}, f"census 应为 2，实际 {twice_census}"
    entries.validate_schema(
        {"schema": entries.SCHEMA_VERSION, "entries": twice, "stable_keys": twice_keys}
    )


@_case
def case_census_of_world() -> None:
    """⑩ `make_world` 三处载体的 census 逐文件与实际首词计数一致。"""
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        root = fx.make_world(pathlib.Path(tmpdir))
        expected = {
            "region/r.0.0.mca": {"tellraw": 1},
            "level.dat": {},
            "datapacks/demo/data/demo/function/main.mcfunction": {
                "give": 1,
                "say": 1,
                "tellraw": 1,
            },
        }
        total: Dict[str, int] = {}
        for rel, want in expected.items():
            got = _detect_rel(root, rel)["census"]
            print(f"  census {rel} = {got}")
            assert got == want, f"{rel} 的 census 不符：{got} != {want}"
            for word, count in got.items():
                total[word] = total.get(word, 0) + count
        print(f"  census 全图合计 = {dict(sorted(total.items()))}")
        assert dict(sorted(total.items())) == {"give": 1, "say": 1, "tellraw": 2}, (
            f"全图合计不符: {total}"
        )


#: 自测装配 `.mca` 时的时间戳表（全零 ⇒ 夹具确定性，8.1）。
_MCA_TIMESTAMPS = b"\x00" * region.SECTOR_BYTES


def _mca_bytes(chunks: Sequence[Tuple[int, bytes, int]]) -> bytes:
    """自测用：复用 `region` 自己的测试装配器（`_assemble_region`），不另写一份。"""
    return region._assemble_region(list(chunks), _MCA_TIMESTAMPS)  # noqa: SLF001


def _mca_source(path: pathlib.Path, rel: str = "region/r.0.0.mca") -> sources.Source:
    return sources.Source(
        rel=rel, abs_path=path, container=None, entry=None, file_kind="mca"
    )


def _chunk_with_text(value: str) -> bytes:
    """自测用最小区块：一个命令方块，`Command` 里带 `value`（可通过预筛且可解析）。"""
    return nbt.dump(
        nbt.Node(
            "",
            nbt.make_compound(
                [
                    ("DataVersion", nbt.Tag(nbt.TAG_INT, 5023)),
                    ("xPos", nbt.make_int(0)),
                    ("zPos", nbt.make_int(0)),
                    ("Status", nbt.make_string("minecraft:full")),
                    (
                        "block_entities",
                        nbt.make_list(
                            nbt.TAG_COMPOUND,
                            [
                                nbt.make_compound(
                                    [
                                        ("id", nbt.make_string("minecraft:command_block")),
                                        ("x", nbt.make_int(0)),
                                        ("y", nbt.make_int(0)),
                                        ("z", nbt.make_int(0)),
                                        (
                                            "Command",
                                            nbt.make_string(
                                                f'tellraw @a {{"text":"{value}"}}'
                                            ),
                                        ),
                                    ]
                                )
                            ],
                        ),
                    ),
                ]
            ),
        )
    )


@_case
def case_unsupported_compression_skipped() -> None:
    """⑪ 压缩类型 4 / 127 ⇒ 无条目、只登记 `skipped_compression`，同文件其它 chunk 照常。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        path = pathlib.Path(tmpdir) / "r.0.0.mca"
        path.write_bytes(
            _mca_bytes(
                [
                    (0, b"lz4-placeholder-bytes", region.COMPRESSION_LZ4),
                    (1, b"custom-placeholder", region.COMPRESSION_CUSTOM),
                    (2, _chunk_with_text("Alive"), region.COMPRESSION_NONE),
                ]
            )
        )
        result = detect_file(_mca_source(path), "any")
        skipped = [item["chunk_index"] for item in result["skipped_compression"]]
        assert skipped == [0, 1], f"类型 4 / 127 必须原样保留并登记，实际 {skipped}"
        assert result["scan_failures"] == [], f"不该记失败: {result['scan_failures']}"
        assert len(result["entries"]) == 1, (
            f"只有类型 3 的 chunk 该出条目，实际 {len(result['entries'])} 条"
        )
        assert result["entries"][0]["original"] == "Alive", "可解压 chunk 的条目必须照常收"


@_case
def case_parse_failure_records_only() -> None:
    """⑫ 坏 NBT ⇒ 只进 `scan_failures`（带 chunk_index / reason），不建假条目。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        path = pathlib.Path(tmpdir) / "r.0.0.mca"
        path.write_bytes(
            _mca_bytes(
                [
                    (5, b'{"text":"broken"', region.COMPRESSION_ZLIB),
                    (6, _chunk_with_text("Fine"), region.COMPRESSION_ZLIB),
                ]
            )
        )
        result = detect_file(_mca_source(path), "any")
        assert len(result["scan_failures"]) == 1, (
            f"坏 chunk 应记 1 条失败，实际 {result['scan_failures']}"
        )
        failure = result["scan_failures"][0]
        assert failure["chunk_index"] == 5, f"chunk_index 不符: {failure['chunk_index']}"
        assert str(failure["reason"]).startswith(f"{SCAN_PARSE}:"), (
            f"reason 必须以 {SCAN_PARSE} 开头: {failure['reason']!r}"
        )
        assert failure["source_file"] == "region/r.0.0.mca", "失败必须带 source_file"
        assert len(result["entries"]) == 1, (
            f"同文件其余正常 chunk 照常收条目，实际 {len(result['entries'])}"
        )
        assert result["entries"][0]["original"] == "Fine", "正常 chunk 的条目不得被牵连"


@_case
def case_json_string_entries() -> None:
    """⑬ 数据包 `advancement/*.json`：`title.text` / `description.text` 各一条 `json_string`。"""
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        root = fx.make_datapack(pathlib.Path(tmpdir))
        result = _detect_rel(root, "data/x/advancement/a.json")
        picked = [
            entry
            for entry in result["entries"]
            if isinstance(entry["loc"], Mapping) and entry["loc"].get("type") == "json_string"
        ]
        assert len(picked) == 2, f"title / description 应各 1 条，实际 {len(picked)}"
        paths = sorted(entry["field_path"] for entry in picked)
        assert paths == ["display.description.text", "display.title.text"], (
            f"field_path 必须是 JSON 路径，实际 {paths}"
        )
        assert all(entry["loc"].get("carrier") == JSON_CARRIER for entry in picked), (
            "carrier 必须是 json（8.4 靠它认整行载体）"
        )
        title = next(entry for entry in picked if entry["field_path"] == "display.title.text")
        assert title["original"] == "Advancement Title", f"原文不符: {title['original']!r}"
        assert title["hints"]["width"] == "none", (
            "组件嵌套（`display.title.text` 的字面量键是 `text`）不按 `JSON_WIDTHS` 归一档，"
            f"沿用 none；实际 {title['hints']['width']!r}"
        )
        # `assets/**/*.json` 不是 `json_string` 入口：那里的 `subtitle` 是翻译键（8.5）
        lang_source = _source_of(root, "pack.mcmeta")
        assert is_data_json_source(lang_source) is False, "pack.mcmeta 不是数据包 JSON"
        entries.validate_schema(_payload_of(result))


@_case
def case_json_array_slot_disambiguation() -> None:
    """⑭ `lore[0].text` / `lore[1].text`：剥掉下标后同名，必须靠 `slot` 分开 uid（4.7）。"""
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        root = fx.make_datapack(pathlib.Path(tmpdir))
        result = _detect_rel(root, "data/x/item_modifier/lore.json")
        picked = [
            entry
            for entry in result["entries"]
            if isinstance(entry["loc"], Mapping) and entry["loc"].get("type") == "json_string"
        ]
        assert len(picked) == 2, f"lore 两个元素应各 1 条，实际 {len(picked)}"
        picked.sort(key=lambda entry: entry["slot"])
        assert [entry["slot"] for entry in picked] == [0, 1], (
            f"slot 必须是数组下标，实际 {[entry['slot'] for entry in picked]}"
        )
        assert [entry["original"] for entry in picked] == ["Line one", "Line two"], (
            f"原文不符: {[entry['original'] for entry in picked]}"
        )
        assert picked[0]["field_path"] == "lore[0].text", (
            f"field_path 保留下标（写回要靠它定位），实际 {picked[0]['field_path']!r}"
        )
        keys = [entries.stable_key(entry) for entry in picked]
        assert len({tuple(key) for key in keys}) == 2, f"两条稳定键不得相同: {keys}"
        assert len({entry["uid"] for entry in picked}) == 2, "两条 uid 不得相同"
        entries.validate_schema(_payload_of(result))


@_case
def case_lang_key_entries() -> None:
    """⑮ 语言文件（`.json` / `.lang` / `.properties`）⇒ 一律 `lang_key`，FORCED 三键不建条目。"""
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        pack = fx.make_resourcepack(pathlib.Path(tmpdir))
        per_file: Dict[str, dict] = {}
        for source in sources.iter_sources(pack):
            if not is_lang_source(source):
                continue
            per_file[str(source.entry)] = detect_file(source, "any")
        assert len(per_file) == 3, f"三份语言文件都要被认出来，实际 {sorted(per_file)}"

        picked: List[dict] = []
        for entry_name, payload in per_file.items():
            result = payload
            assert result["scan_failures"] == [], f"{entry_name} 不该有失败: {result['scan_failures']}"
            entries.validate_schema(_payload_of(result))
            picked.extend(result["entries"])
        # 夹具：`.json` 6 键、`.lang` / `.properties` 各 5 键；每份都含 FORCED 三键
        assert len(picked) == 7, f"json 3 条 + lang 2 条 + properties 2 条 = 7，实际 {len(picked)}"
        for entry in picked:
            loc = entry["loc"]
            assert str(loc.get("carrier")) == LANG_CARRIER, f"carrier 不符: {loc!r}"
            assert loc.get("lang") == "en_us", f"语言码必须归一化成 en_us，实际 {loc.get('lang')!r}"
            assert loc.get("extension") in packs.LANG_EXTENSIONS, (
                f"extension 不符: {loc.get('extension')!r}"
            )
            assert entry["field_path"] == f"lang:{loc.get('key')}", (
                f"field_path 必须是 lang:<key>，实际 {entry['field_path']!r}"
            )
            assert str(entry["original"]).strip(), "空值不建条目"
        keys = {entry["loc"]["key"] for entry in picked}
        assert not (keys & set(packs.FORCED)), (
            f"FORCED 三键不得建条目: {sorted(keys & set(packs.FORCED))}"
        )
        extensions = sorted({entry["loc"]["extension"] for entry in picked})
        assert extensions == ["json", "lang", "properties"], f"三种扩展名都要覆盖，实际 {extensions}"


@_case
def case_i02_lang_line_family_context() -> None:
    """I-02：`…line_1..4` 键族把整组原文拼进 `hints.context`（单行键族不拼）。

    真图 `sign.house.revelation_10.line_1..4` 按「一键一条」下发时模型只看到半句，
    7 条返回空串。整族拼进 `context` 后先理解整面再断行。`context` 进 `cache_key`
    ⇒ 只让这批键失效，其它语言键的缓存不受影响。
    """
    mapping = {
        "sign.house.x.line_1": "Alpha",
        "sign.house.x.line_2": "Beta",
        "sign.house.x.line_3": "Gamma",
        "sign.house.x.line_4": "Delta",
        "sign.solo.y.line_1": "Only",
        "plain.key": "Text",
    }
    expected = "同一块牌子/同一页的整面原文（按行序）：Alpha / Beta / Gamma / Delta"
    contexts = _line_family(mapping)
    assert contexts["sign.house.x.line_1"] == expected, f"行序拼接不符: {contexts!r}"
    assert contexts["sign.house.x.line_4"] == expected, "同族每一行的 context 必须一致"
    assert "sign.solo.y.line_1" not in contexts, "单行键族不拼（等于把原文再抄一遍）"
    assert "plain.key" not in contexts, "非 line_N 键不进 context"

    # 端到端：真语言文件走 `detect_file`，context 必须落到条目上、其它键保持空串
    with tempfile.TemporaryDirectory() as tmpdir:
        root = pathlib.Path(tmpdir) / "Pack"
        lang = root / "assets" / "minecraft" / "lang"
        lang.mkdir(parents=True)
        (root / "pack.mcmeta").write_text(
            json.dumps({"pack": {"min_format": 97, "max_format": 97, "description": "t"}}),
            encoding="utf-8",
        )
        (lang / "en_us.json").write_text(
            json.dumps({**mapping, "plain.other": "More"}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        found: Dict[str, str] = {}
        for source in sources.iter_sources(root):
            if not is_lang_source(source):
                continue
            for entry in detect_file(source, "any")["entries"]:
                found[str(entry["loc"]["key"])] = str(entry["hints"]["context"])
        assert found["sign.house.x.line_2"] == expected, f"条目 context 不符: {found!r}"
        assert found["plain.other"] == "", "非键族的条目 context 必须保持空串"


@_case
def case_target_lang_produces_no_entries() -> None:
    """⑯ 已带 `zh_cn.json` 的包：**只有 `en_us` 建条目**，中文文件一条都不建。

    给 `zh_cn.*` 建条目等于把中文再送进翻译一遍（白花调用），`verify` 还会把它算成
    「该翻未翻」；`custom.only_in_zh` 这类只在中文文件里的键尤其必须不出现。
    """
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        pack = fx.make_localized_resourcepack(pathlib.Path(tmpdir))
        per_file: Dict[str, dict] = {}
        for source in sources.iter_sources(pack):
            if not is_lang_source(source):
                continue
            per_file[pathlib.Path(str(source.rel)).name] = detect_file(source, "any")
        assert set(per_file) == {"en_us.json", "zh_cn.json"}, f"两份语言文件都要认出：{sorted(per_file)}"
        assert len(per_file["zh_cn.json"]["entries"]) == 0, (
            f"`zh_cn.json` 不得建条目，实际 {len(per_file['zh_cn.json']['entries'])}"
        )
        keys = {entry["loc"]["key"] for entry in per_file["en_us.json"]["entries"]}
        assert keys == {"item.minecraft.stick", "block.minecraft.stone", "item.minecraft.diamond"}, (
            f"只该收 `en_us` 的三个非 FORCED 键，实际 {sorted(keys)}"
        )
        assert "custom.only_in_zh" not in keys, "只在中文文件里的键不得造条目"


def _entity_chunk_bytes(x: int, z: int, names: Sequence[str]) -> bytes:
    """P0 回归夹具：复现真图 `entities/*.mca` / `region/*.mca` 的形态。

    每个 chunk 里 `Entities[n].CustomName` 与 `Items[n].custom_name` 都是
    「剥掉 `[n]` 后结构相同」的兄弟条目 —— 修法 A 之前它们全都 `slot = 0`，
    `make_uid()` 在同一文件里直接撞车（真图 6 个 `.mca` 的崩溃形态）。
    两个列表都是 **chunk 根下的顶层列表**，与真图探针里
    `Entities[0].CustomName` / `Items[0]` / `Items[1]` 的路径形态一致。
    """
    items = nbt.make_list(
        nbt.TAG_COMPOUND,
        [
            nbt.make_compound([("custom_name", nbt.make_string(f"{name}-item"))])
            for name in names
        ],
    )
    entities = nbt.make_list(
        nbt.TAG_COMPOUND,
        [
            nbt.make_compound([("CustomName", nbt.make_string(name))])
            for name in names
        ],
    )
    return nbt.dump(
        nbt.Node(
            "",
            nbt.make_compound(
                [
                    ("DataVersion", nbt.make_int(5023)),
                    ("xPos", nbt.make_int(x)),
                    ("zPos", nbt.make_int(z)),
                    ("Status", nbt.make_string("minecraft:full")),
                    ("Entities", entities),
                    ("Items", items),
                ]
            ),
        )
    )


@_case
def case_nbt_sibling_array_and_cross_chunk_uid() -> None:
    """⑰ P0 / D31：同文件内兄弟数组 + 跨 chunk 同结构条目都不许撞 uid。

    真图形态：一个 `.mca` 含多个 chunk，每个 chunk 有 `Entities[0].CustomName` /
    `Entities[1].CustomName` 与 `Items[0]` / `Items[1]`。修法 A 用最近的 `[n]`
    分开 chunk 内的兄弟，D31 用 `chunk` 坐标分开不同 chunk 的同结构条目。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        path = pathlib.Path(tmpdir) / "r.0.0.mca"
        path.write_bytes(
            _mca_bytes(
                [
                    (0, _entity_chunk_bytes(0, 0, ("Alpha", "Beta")), region.COMPRESSION_ZLIB),
                    (1, _entity_chunk_bytes(1, 0, ("Gamma", "Delta")), region.COMPRESSION_ZLIB),
                ]
            )
        )
        result = detect_file(_mca_source(path), "any")
        rows = result["entries"]
        assert len(rows) == 8, f"两 chunk × (2 CustomName + 2 Items) 应 8 条: {len(rows)}"
        entries.validate_schema(_payload_of(result))
        uids = [str(entry["uid"]) for entry in rows]
        assert len(set(uids)) == len(uids), f"uid 必须全图唯一，重复: {uids}"

        chunk0 = [entry for entry in rows if entry["chunk"] == [0, 0]]
        chunk1 = [entry for entry in rows if entry["chunk"] == [1, 0]]
        assert len(chunk0) == 4 and len(chunk1) == 4, "两个 chunk 各 4 条"
        # ① 同一 NBT 文件内同结构兄弟 `Items[0]` / `Items[1]` 不同 uid
        items0 = sorted(
            (
                entry
                for entry in chunk0
                if str(entry["field_path"]).startswith("Items[")
            ),
            key=lambda entry: int(entry["slot"]),
        )
        assert len(items0) == 2, f"应有 Items[0] / Items[1] 两条: {items0}"
        assert [entry["slot"] for entry in items0] == [0, 1], (
            f"slot 必须取最近的数组下标: {[entry['slot'] for entry in items0]}"
        )
        assert items0[0]["uid"] != items0[1]["uid"], "兄弟数组 uid 必须不同"
        names0 = sorted(
            (
                entry
                for entry in chunk0
                if str(entry["field_path"]).startswith("Entities[")
                and str(entry["field_path"]).endswith(".CustomName")
            ),
            key=lambda entry: int(entry["slot"]),
        )
        assert [entry["slot"] for entry in names0] == [0, 1], (
            f"Entities[0]/[1] 的 slot 必须是 0/1: {[entry['slot'] for entry in names0]}"
        )
        assert names0[0]["uid"] != names0[1]["uid"], "不同实体的 CustomName uid 必须不同"

        # ② D31：同路径、同 slot、不同 chunk ⇒ stable_key 里的 chunk 把它们分开
        first0 = next(entry for entry in names0 if int(entry["slot"]) == 0)
        first1 = next(
            entry
            for entry in chunk1
            if str(entry["field_path"]) == "Entities[0].CustomName"
        )
        assert first0["original"] != first1["original"], "原文不同（真图形态）"
        assert first0["uid"] != first1["uid"], "跨 chunk 同结构条目 uid 必须不同"
        assert int(first0["slot"]) == int(first1["slot"]) == 0, "判据：同 slot"
        assert result["stable_keys"][first0["uid"]] != result["stable_keys"][first1["uid"]], (
            "D31：两条 stable_key 必须因 chunk 不同而不同"
        )


@_case
def case_face_slots_unchanged_by_nbt_slot_fix() -> None:
    """⑱ 边界：NBT 路径带 `[n]` 时 `face` 四槽仍是 0,1,2,3 且同组（4.3 / D20）。

    `_nearest_slot()` 会把 `block_entities[0].front_text.messages[3]` 判成 3，
    但 `_build_face()` 直接 emit、不经过它 —— 面槽语义是**行号**，不是数组下标。
    """
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        root = fx.make_world(pathlib.Path(tmpdir))
        result = _detect_rel(root, "region/r.0.0.mca")
        face = _front_faces(result)
        assert len(face) == 4, f"front_text 必须 4 条: {len(face)}"
        assert [entry["slot"] for entry in face] == [0, 1, 2, 3], (
            f"face 四槽必须仍是 0,1,2,3: {[entry['slot'] for entry in face]}"
        )
        assert len({entry["group_id"] for entry in face}) == 1, "四面槽必须同组（D20 不含 slot）"
        assert len({entry["uid"] for entry in face}) == 4, "四槽 uid 必须互不相同"
        paths = [str(entry["field_path"]) for entry in face]
        assert all("[0]" in item for item in paths), f"夹具面路径须带数组下标: {paths}"
        # 修复只对 `_emit_simple` / `_emit_book(single)` 生效；face 的 slot 不被覆盖
        assert _nearest_slot(paths[3]) == 3, "辅助函数的口径自检（面路径最后一个 [n] = 3）"
        assert face[3]["slot"] == 3, "面槽 3 仍取行号，未被最近下标另算"
        entries.validate_schema(_payload_of(result))


def _component_sign_chunk_bytes() -> bytes:
    """K2 / D32 回归夹具：复现真图 `Against Iskerside [26.3]` 的告示牌一行形态。

    `front_text.messages` 的 4 个元素逐一对齐真图 NBT dump 的四种形态：
    空键 `""` / `text`+`obfuscated` / `translate` / `click_event`+`translate`；
    `back_text.messages` 保留旧版纯 `TAG_String` 形态，验行为不回退。
    兄弟字段 `color` / `has_glowing_text` / `obfuscated` / `click_event` 全在。
    """
    messages = nbt.make_list(
        nbt.TAG_COMPOUND,
        [
            nbt.make_compound([("", nbt.make_string("1:1"))]),
            nbt.make_compound(
                [
                    ("text", nbt.make_string("1234567890")),
                    ("obfuscated", nbt.Tag(nbt.TAG_BYTE, 1)),
                    ("color", nbt.make_string("black")),
                ]
            ),
            nbt.make_compound([("translate", nbt.make_string("sign.iskerside.parking"))]),
            nbt.make_compound(
                [
                    (
                        "click_event",
                        nbt.make_compound([("action", nbt.make_string("run_command"))]),
                    ),
                    ("translate", nbt.make_string("sign.iskerside.click_here")),
                ]
            ),
        ],
    )
    sign = nbt.make_compound(
        [
            ("id", nbt.make_string("minecraft:sign")),
            ("x", nbt.make_int(5)),
            ("y", nbt.make_int(64)),
            ("z", nbt.make_int(9)),
            (
                "front_text",
                nbt.make_compound(
                    [
                        ("messages", messages),
                        ("has_glowing_text", nbt.Tag(nbt.TAG_BYTE, 0)),
                    ]
                ),
            ),
            (
                "back_text",
                nbt.make_compound(
                    [
                        (
                            "messages",
                            nbt.make_list(
                                nbt.TAG_STRING,
                                [
                                    nbt.make_string("Back line"),
                                    nbt.make_string(""),
                                    nbt.make_string(""),
                                    nbt.make_string(""),
                                ],
                            ),
                        ),
                        ("color", nbt.make_string("black")),
                    ]
                ),
            ),
        ]
    )
    return nbt.dump(
        nbt.Node(
            "",
            nbt.make_compound(
                [
                    ("DataVersion", nbt.make_int(5023)),
                    ("xPos", nbt.make_int(0)),
                    ("zPos", nbt.make_int(0)),
                    ("Status", nbt.make_string("minecraft:full")),
                    ("block_entities", nbt.make_list(nbt.TAG_COMPOUND, [sign])),
                ]
            ),
        )
    )


@_case
def case_26_3_text_component_sign_face() -> None:
    """⑲ K2 / D32：复合标签告示牌读侧抽出可见文本，四槽 / 身份 / 宽度不变。

    真图 `check` 第 4 道 188 组失败的根因就是读侧把 `TAG_Compound` 静默折成
    空串、写侧按 `TAG_String` 导航。本例验读侧：`original` 必须是组件里的可见
    文本，`translate` 组件按空槽处理，`field_path` 仍指向 `…messages[N]`，
    `uid` / `group_id` / `stable_key` / `hints.width` / D20 四槽一律不回退。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        path = pathlib.Path(tmpdir) / "r.0.0.mca"
        path.write_bytes(
            _mca_bytes([(0, _component_sign_chunk_bytes(), region.COMPRESSION_ZLIB)])
        )
        result = detect_file(_mca_source(path), "post-1.21.5")
        front = sorted(
            (
                entry
                for entry in result["entries"]
                if entries.is_face_entry(entry) and "front_text" in str(entry["field_path"])
            ),
            key=lambda entry: int(entry["slot"]),
        )
        back = sorted(
            (
                entry
                for entry in result["entries"]
                if entries.is_face_entry(entry) and "back_text" in str(entry["field_path"])
            ),
            key=lambda entry: int(entry["slot"]),
        )
        assert len(front) == 4 and len(back) == 4, (
            f"每面固定 4 槽（D11）: front={len(front)} back={len(back)}"
        )
        assert [entry["slot"] for entry in front] == [0, 1, 2, 3], "slot 恒 0–3"
        assert [str(entry["original"]) for entry in front] == [
            "1:1", "1234567890", "", "",
        ], f"复合标签的可见文本必须抽出: {[entry['original'] for entry in front]}"
        assert [entry["why"] for entry in front] == [
            None, None, "face:empty-slot", "face:empty-slot",
        ], "translate-only / click_event 组件无可见字面量 ⇒ 空槽（8.5 不 patch）"
        assert [str(entry["original"]) for entry in back] == ["Back line", "", "", ""], (
            "旧版纯 TAG_String 面行为不得回退"
        )
        # D32 的取舍：`field_path` 语义不变 ⇒ 身份三段不变
        for i, entry in enumerate(front):
            assert str(entry["field_path"]).endswith(f"messages[{i}]"), (
                f"field_path 仍应指向 messages[N]: {entry['field_path']}"
            )
            assert entry["hints"]["width"] == "sign", "hints.width 仍为 sign（88px 约束）"
            assert entry["loc"] == {"type": "nbt_path", "carrier": "sign"}, (
                "loc 不变 ⇒ is_face_entry() / D20 分组不变"
            )
            assert entry["uid"] in result["stable_keys"], "D17 稳定键必须齐全"
        assert len({entry["group_id"] for entry in front}) == 1, "同面共用一个 group_id（D20）"
        assert len({entry["uid"] for entry in front + back}) == 8, "8 槽 uid 互不相同"
        assert len(result["stable_keys"]) == 8, "uid ↔ stable_keys 一一对应"
        # D31 分档输入不变：stable_key 仍是 [chunk, block_pos, side, slot]，
        # 且不得把组件子字段名（text / 空键 / translate 等）当独立元素掺进去。
        # 不能检查任意子串，因为 side 本身允许是 front_text / back_text。
        component_child_keys = {
            "text", "", "translate", "click_event", "obfuscated", "color", "extra",
        }
        for entry in front + back:
            key = json.loads(result["stable_keys"][entry["uid"]])
            assert isinstance(key, list) and len(key) == 4, (
                f"face stable_key 必须仍是四元分档: {key}"
            )
            assert key[0] == [0, 0] and key[1] == [5, 64, 9], (
                f"chunk / block_pos 分档不得变: {key}"
            )
            assert key[2] in ("front_text", "back_text"), (
                f"side 必须仍是 front_text / back_text: {key}"
            )
            assert key[3] == int(entry["slot"]), f"slot 分档不得变: {key}"
            assert not (component_child_keys & {str(part) for part in key}), (
                f"stable_key 不得掺入组件子字段: {key}"
            )
        entries.validate_schema(_payload_of(result))


def _book_pages_chunk_bytes(pages: nbt.Tag) -> bytes:
    """成书页夹具：`Item.components["minecraft:written_book_content"].pages`。

    26.3 的 `pages` 元素是 `Filterable<Component>`，存档里落成 `TAG_Compound`
    （真图 48 本书 / 50 页即此形态）；旧版是 `TAG_String`，两种都要由同一个夹具族覆盖。
    方块实体用 `item_frame`（带 `x/y/z` ⇒ `block_pos` 生效，`book` 分组走 D20 的
    `block_pos` 前缀）。
    """
    holder = nbt.make_compound(
        [
            ("id", nbt.make_string("minecraft:item_frame")),
            ("x", nbt.make_int(3)),
            ("y", nbt.make_int(64)),
            ("z", nbt.make_int(7)),
            (
                "Item",
                nbt.make_compound(
                    [
                        (
                            "components",
                            nbt.make_compound(
                                [
                                    (
                                        "minecraft:written_book_content",
                                        nbt.make_compound([("pages", pages)]),
                                    )
                                ]
                            ),
                        )
                    ]
                ),
            ),
        ]
    )
    return nbt.dump(
        nbt.Node(
            "",
            nbt.make_compound(
                [
                    ("DataVersion", nbt.make_int(5023)),
                    ("xPos", nbt.make_int(0)),
                    ("zPos", nbt.make_int(0)),
                    ("Status", nbt.make_string("minecraft:full")),
                    ("block_entities", nbt.make_list(nbt.TAG_COMPOUND, [holder])),
                ]
            ),
        )
    )


def _book_entries(pages: nbt.Tag) -> List[dict]:
    """跑一遍最小 `.mca`，返回 `pages` 路径上的条目（按 `field_path` 排序）。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        path = pathlib.Path(tmpdir) / "r.0.0.mca"
        path.write_bytes(
            _mca_bytes([(0, _book_pages_chunk_bytes(pages), region.COMPRESSION_ZLIB)])
        )
        result = detect_file(_mca_source(path), "post-1.21.5")
    return sorted(
        (entry for entry in result["entries"] if ".pages[" in str(entry["field_path"])),
        key=lambda entry: str(entry["field_path"]),
    )


@_case
def case_26_3_book_pages_are_text_components() -> None:
    """㉒ 成书 `pages` 的元素是**文本组件**（`TAG_Compound`）⇒ 必须抽出可见文本建条目。

    此前 `pages` 走 `_string_items()`（复合元素折成 `""`）再被 `_emit_book()` 的空页
    过滤吃掉 ⇒ 真图 50 页里的英文一条都扫不到。断言：只收有可见文本的页、
    `field_path` 保留**原始下标**、整本同 `group_id`、`width=book`。
    """
    pages = nbt.make_list(
        nbt.TAG_COMPOUND,
        [
            nbt.make_compound([("text", nbt.make_string("Hello"))]),
            nbt.make_compound([("translate", nbt.make_string("book.iskerside.rules"))]),
            nbt.make_compound(
                [
                    ("text", nbt.make_string("World")),
                    ("color", nbt.make_string("black")),
                ]
            ),
        ],
    )
    found = _book_entries(pages)
    assert len(found) == 2, f"只有 2 页有可见文本，实际 {len(found)} 条: {found}"
    assert [str(entry["original"]) for entry in found] == ["Hello", "World"], (
        f"复合元素的可见文本必须抽出: {[entry['original'] for entry in found]}"
    )
    paths = [str(entry["field_path"]) for entry in found]
    assert paths[0].endswith("pages[0]") and paths[1].endswith("pages[2]"), (
        f"field_path 必须保原始下标（translate 页占位但不建条目）: {paths}"
    )
    assert len({str(entry["group_id"]) for entry in found}) == 1, "整本同组（D20）"
    assert {entry["hints"]["width"] for entry in found} == {"book"}, "宽度档必须是 book"
    assert {entry["loc"]["carrier"] for entry in found} == {"book"}, "loc 载体必须是 book"


@_case
def case_26_3_book_page_filterable_raw() -> None:
    """㉕ 真图形态：`pages` 元素是 `Filterable` 包装 `{raw:{text}}` ⇒ 仍要抽出可见文本。

    真图 `entities/r.-1.0.mca` 的 `written_book_content.pages[0]` 就是
    `{raw: {text: …}}`。解包装在 `nbt.component_text_tag()`（D38，读/写/检同源），
    `_page_texts()` 一行不动 —— 本例同时守住「真图不是裸组件」这条回归。
    """
    pages = nbt.make_list(
        nbt.TAG_COMPOUND,
        [
            nbt.make_compound(
                [
                    (
                        "raw",
                        nbt.make_compound(
                            [
                                ("color", nbt.make_string("black")),
                                ("text", nbt.make_string("Hello")),
                            ]
                        ),
                    )
                ]
            ),
            nbt.make_compound(
                [("raw", nbt.make_compound([("translate", nbt.make_string("book.k"))]))]
            ),
        ],
    )
    found = _book_entries(pages)
    assert len(found) == 1, f"只有第 0 页有可见文本，实际 {len(found)} 条: {found}"
    assert str(found[0]["original"]) == "Hello", (
        f"Filterable 包装里 raw.text 必须抽出: {found[0]['original']}"
    )
    assert str(found[0]["field_path"]).endswith("pages[0]"), (
        f"field_path 必须指向 pages[0]: {found[0]['field_path']}"
    )
    assert found[0]["hints"]["width"] == "book", "宽度档必须是 book"


@_case
def case_26_3_book_page_extra_merged_not_split() -> None:
    """㉓ 页里只有 `color` + `extra[]` ⇒ **1 条**，且 `extra` 里的小字**不拆成独立条目**。

    D40 修正 2 把口径翻了一半，两条都要钉住：

    * **`extra` 的字必须进 `original`** —— 真图新闻书第 0 页的整段英文就在
      `extra[0].text` 里，不进 `original` 就等于「永远抽不到、永远翻不了」；
    * **一页永远只是「一条 entry」** —— `field_path` 必须是 `pages[0]`（页），不是
      `pages[0].extra[0]`（extra 元素）；拆成两条会各翻一半、拼回去还重复。
    """
    pages = nbt.make_list(
        nbt.TAG_COMPOUND,
        [
            nbt.make_compound(
                [
                    ("color", nbt.make_string("black")),
                    (
                        "extra",
                        nbt.make_list(
                            nbt.TAG_COMPOUND,
                            [nbt.make_compound([("text", nbt.make_string("x"))])],
                        ),
                    ),
                ]
            )
        ],
    )
    found = _book_entries(pages)
    assert len(found) == 1, f"一页只能一条 entry（extra 不拆条）: {found}"
    assert str(found[0]["original"]) == "x", (
        f"`extra` 里的字必须并入 original（否则整段英文抽不到）: {found[0]['original']!r}"
    )
    assert str(found[0]["field_path"]).endswith("pages[0]"), (
        f"field_path 必须指向**页**而不是 extra 元素: {found[0]['field_path']}"
    )
    assert ".extra[" not in str(found[0]["field_path"]), "不得给 extra 元素单独建条目"


@_case
def case_book_page_plain_string_unchanged() -> None:
    """㉔ 旧版纯字符串页 `["Plain page"]` ⇒ 仍产出 1 条（老行为不回归）。"""
    pages = nbt.make_list(nbt.TAG_STRING, [nbt.make_string("Plain page")])
    found = _book_entries(pages)
    assert len(found) == 1, f"字符串页必须照旧收 1 条: {found}"
    assert str(found[0]["original"]) == "Plain page", "字符串页原文不得变"
    assert str(found[0]["field_path"]).endswith("pages[0]"), (
        f"field_path 应是 pages[0]: {found[0]['field_path']}"
    )
    assert found[0]["hints"]["width"] == "book", "字符串页宽度档仍是 book"


@_case
def case_k1_structural_lines_produce_no_unsupported() -> None:
    """⑳ K1 / D33：真图 35 个缺失命令族的 `.mcfunction` 行不再产出 `unsupported`。"""
    lines = [
        "fill -51 307 20 -51 307 22 air",
        "playsound block.note_block.bass master @a -49 306 24",
        "schedule function iskerside:chapter1/arrow_blocks_start2 60t",
        "execute if block -49 305 22 stone_button[powered=true] run setblock -51 307 22 redstone_block",
        "data merge block -27 310 -12 {is_waxed:0b}",
        "scoreboard players reset Fasading ActiveChapter",
        "tp @p[tag=Person] -27 308 -13",
        "/setblock -428 40 734 minecraft:redstone_block",
        "tellraw @a {\"text\":\"The gate is sealed\"}",
        'summon wither -553 145 442 {CustomName:{text:"Iskersoid"}}',
    ]
    text = "\n".join(lines) + "\n"
    made, keys, census = detect_lines("data/x/function/realmap.mcfunction", text)
    assert not [e for e in made if e["status"] == "unsupported"], (
        f"已登记族不得再产出 unsupported: {[e['original'] for e in made]}"
    )
    assert len(keys) == len(made), "uid ↔ stable_keys 一一对应"
    expected_census = {
        "fill", "playsound", "schedule", "execute", "data",
        "scoreboard", "tp", "setblock", "tellraw", "summon",
    }
    assert set(census) == expected_census, f"census 首词桶不符: {census}"
    assert all(count == 1 for count in census.values()), "每行各计一次首词"
    entries.validate_schema(
        {"schema": entries.SCHEMA_VERSION, "entries": made, "stable_keys": keys}
    )


def _scoreboard_node(
    teams: Sequence[Tuple[str, str | None]] = (),
    objectives: Sequence[Tuple[str, str | None]] = (),
    extra_team_keys: Sequence[Tuple[str, str]] = (),
) -> nbt.Node:
    """B2 夹具：`data/minecraft/scoreboard.dat` 的树形（`data.Teams[n]` / `Data.Objectives[n]`）。

    `display=None` ⇒ 该记录不带 `DisplayName`；`extra_team_keys` 用来补
    `MemberNamePrefix` / `MemberNameSuffix` 这类同族键。
    """

    def record(name: str, display: str | None, extras: Sequence[Tuple[str, str]] = ()) -> nbt.Tag:
        pairs = [("Name", nbt.make_string(name))]
        if display is not None:
            pairs.append(("DisplayName", nbt.make_string(display)))
        for key, value in extras:
            pairs.append((key, nbt.make_string(value)))
        return nbt.make_compound(pairs)

    data = nbt.make_compound(
        [
            (
                "Teams",
                nbt.make_list(
                    nbt.TAG_COMPOUND,
                    [record(name, display, extra_team_keys) for name, display in teams],
                ),
            ),
            (
                "Objectives",
                nbt.make_list(
                    nbt.TAG_COMPOUND,
                    [record(name, display) for name, display in objectives],
                ),
            ),
        ]
    )
    return nbt.Node("", nbt.make_compound([("data", data)]))


def _paths(result: Mapping[str, object]) -> List[str]:
    return [str(entry.get("field_path")) for entry in result["entries"]]  # type: ignore[index]


@_case
def case_i03b_objective_refs_collected() -> None:
    """B6 / I-03b：`setdisplay` 与 `objectives list` 必须逐行采集到。

    两个命令来源都要走 `_collect_objective_refs()`（`.mcfunction` 文本行与 NBT 的
    `Command`），且**不能等 `literals` 为空就早退** —— 引用行本身通常没有可翻字面
    （`setdisplay sidebar foo` 全是结构参数），早退后再采就永远采不到。
    """
    ctx = _Context("datapacks/demo/data/demo/function/main.mcfunction", "post-1.21.5")
    ctx.scan_lines(
        "scoreboard objectives setdisplay sidebar Arena\n"
        "scoreboard objectives setdisplay list\n"
        'execute as @a run scoreboard objectives setdisplay sidebar.team.red "Boss"\n'
    )
    assert ctx.objective_refs == {"Arena", "Boss"}, f"引用名单不符: {ctx.objective_refs}"
    assert ctx.objectives_listed is False, "没出现 objectives list 就不该置位"

    # `objectives list` 会把全部显示名打进聊天栏 ⇒ 只要出现一次就全放行
    listed = _Context("x.mcfunction", "post-1.21.5")
    listed.scan_lines("execute as @a run scoreboard objectives list\n")
    assert listed.objectives_listed is True, "`objectives list` 必须置位（含 execute run 内嵌）"

    # 清除显示（`setdisplay <slot>` 不带 objective）不是引用
    cleared = _Context("x.mcfunction", "post-1.21.5")
    cleared.scan_lines("scoreboard objectives setdisplay sidebar\n")
    assert cleared.objective_refs == set(), f"清除显示不该算引用: {cleared.objective_refs}"


@_case
def case_i03b_objective_displays_collected() -> None:
    """B6 / I-03b：`Objectives[i].DisplayName` 要带出 objective 内部名，且不混入 Teams。"""
    node = _scoreboard_node(
        teams=[("teamIskerside", "Team Display")],
        objectives=[("killmonster", "Arena 2 Attempts"), ("barrier", "Barrier State")],
    )
    result = detect_nbt("data/minecraft/scoreboard.dat", node, kind="dat")
    rows = result["objective_displays"]
    assert [row["objective"] for row in rows] == ["killmonster", "barrier"], (
        f"只收 Objectives 的显示名、且按数组序: {rows}"
    )
    assert [row["text"] for row in rows] == ["Arena 2 Attempts", "Barrier State"], rows
    assert [row["field_path"] for row in rows] == [
        "data.Objectives[0].DisplayName",
        "data.Objectives[1].DisplayName",
    ], rows
    assert all(row["status"] == "todo" for row in rows), "与 Name 不同的显示名照常待翻"
    uids = {str(entry["uid"]) for entry in result["entries"]}
    assert {row["uid"] for row in rows} <= uids, "记录的 uid 必须是真条目 uid"


@_case
def case_b2_scoreboard_aux_keys_emitted() -> None:
    """I-01：`data.Teams[n].DisplayName` / `Objectives[n].DisplayName` 必须产出条目。

    真图 `data/minecraft/scoreboard.dat` 早已在源内（`file_kind=dat`），却产出 0 条 ——
    `_handle()` 从不消费 `registry.AUX_TEXT_KEYS`，而 `DisplayName` 既不在 `NAME_KEYS`
    也不在 `TEXT_KEYS`，走不到任何分支。
    """
    node = _scoreboard_node(
        teams=[("teamIskerside", "teamIskerside")],
        objectives=[("killmonster", "killmonster"), ("milk_bucket", "挤奶")],
        extra_team_keys=[("MemberNamePrefix", "[")],
    )
    result = detect_nbt("data/minecraft/scoreboard.dat", node, kind="dat")
    entries_made = result["entries"]
    paths = _paths(result)
    assert "data.Teams[0].DisplayName" in paths, f"Teams[].DisplayName 未产出: {paths}"
    assert "data.Objectives[0].DisplayName" in paths, f"Objectives[].DisplayName 未产出: {paths}"
    assert "data.Teams[0].MemberNamePrefix" in paths, "MemberNamePrefix 也在 AUX_TEXT_KEYS 内"
    # 内部 ID 一律不扫
    for forbidden in (
        "data.Teams[0].Name",
        "data.Objectives[0].Name",
        "data.Objectives[0].CriteriaName",
    ):
        assert forbidden not in paths, f"{forbidden} 是内部 ID，不得建条目: {paths}"

    display = next(
        entry for entry in entries_made if entry["field_path"] == "data.Teams[0].DisplayName"
    )
    assert display["loc"]["carrier"] == "text", f"载体必须是 text: {display['loc']}"
    assert display["hints"]["width"] == "none", f"宽度必须是 none: {display['hints']}"
    # 值 == 同项 `Name` ⇒ I-07 判内部 ID
    assert display["status"] == "kept" and display["why"] == "shape:id", (
        f"DisplayName == Name 必须 kept/shape:id: {display['status']}/{display['why']}"
    )
    entries.validate_schema(_payload_of(result))


@_case
def case_b2_aux_id_guard_only_on_identity() -> None:
    """I-07：护栏只看**身份**（`DisplayName == Name`），不看形态 —— 不许误伤真标题。

    计划里的「全大写 + 下划线 ⇒ 判 ID」是**错的**：`ISKERSIDE_EXPELLED` 是玩家可见
    标题，正是目前漏翻的真英文之一，全局正则会把它永久保护成英文。
    """
    node = _scoreboard_node(
        teams=[
            ("teamSame", "teamSame"),  # 与 Name 相同 ⇒ kept
            ("teamCustom", "Iskerside Guard"),  # 作者给了人话标题 ⇒ todo
        ],
        objectives=[
            ("killmonster", "killmonster"),  # snake_case 且相同 ⇒ kept
            ("customname", "击杀怪物"),  # 不同（且是中文）⇒ todo
        ],
    )
    result = detect_nbt("data/minecraft/scoreboard.dat", node, kind="dat")
    by_path = {str(entry["field_path"]): entry for entry in result["entries"]}
    same = by_path["data.Teams[0].DisplayName"]
    custom = by_path["data.Teams[1].DisplayName"]
    assert (same["status"], same["why"]) == ("kept", "shape:id"), "值相同必须 kept / shape:id"
    assert (custom["status"], custom["why"]) == ("todo", None), (
        f"作者给了标题就必须照常翻: {custom['status']}/{custom['why']}"
    )
    # 全大写 + 下划线：作为 **DisplayName**（与 Name 不同）仍须 todo —— 护栏不得按形态关门
    upper = _scoreboard_node(objectives=[("k1", "ISKERSIDE_EXPELLED")])
    upper_entry = next(
        entry
        for entry in detect_nbt("data/minecraft/scoreboard.dat", upper, kind="dat")["entries"]
        if entry["field_path"] == "data.Objectives[0].DisplayName"
    )
    assert upper_entry["status"] == "todo", (
        f"全大写下划线标题必须照常翻（否则永久保护成英文）: {upper_entry['status']}"
    )
    # `MemberNamePrefix` 不做身份比对 ⇒ 一律 todo
    prefix = next(
        entry
        for entry in detect_nbt(
            "data/minecraft/scoreboard.dat",
            _scoreboard_node(teams=[("t", "t")], extra_team_keys=[("MemberNamePrefix", "t")]),
            kind="dat",
        )["entries"]
        if entry["field_path"] == "data.Teams[0].MemberNamePrefix"
    )
    assert prefix["status"] == "todo", "MemberNamePrefix 不做身份比对，必须 todo"


@_case
def case_b2_aux_without_siblings_does_not_crash() -> None:
    """I-07 退化：拿不到同层 `Name`（`siblings is None`）时不崩，改按形态判。

    `walk()` 只在**本层真有 `DisplayName`** 时才建 siblings 字典（否则全图每个
    compound 都分配一份，`scan` 会被拖慢）。直接调 `_handle()` 的路径要能吃 `None`。
    """
    assert _aux_id_status(None, "DisplayName", "killmonster") == ("kept", "shape:id"), (
        "无 siblings 时 snake_case 小写标识符按形态判 ID"
    )
    assert _aux_id_status(None, "DisplayName", "Kill The Monster") == ("todo", None), (
        "无 siblings 时人话标题必须 todo"
    )
    assert _aux_id_status({"Name": nbt.make_string("a")}, "DisplayName", "A") == ("todo", None)
    assert _aux_id_status({}, "MemberNamePrefix", "killmonster") == ("todo", None), (
        "非 DisplayName 一律 todo"
    )
    # 有 `Name` 但与 `DisplayName` 不同 ⇒ todo（形态判据只在拿不到 `Name` 时才生效）
    result = detect_nbt(
        "data/minecraft/scoreboard.dat",
        _scoreboard_node(teams=[("t", "killmonster")]),
        kind="dat",
    )
    made = next(
        entry for entry in result["entries"] if entry["field_path"] == "data.Teams[0].DisplayName"
    )
    assert made["status"] == "todo", (
        f"能拿到 Name 且两者不同 ⇒ 形态判据不生效、必须 todo: {made['status']}"
    )


@_case
def case_p1b_component_json_array_form() -> None:
    """P1-B：`is_component_json` 扩到数组形态，但仍不认裸 SNBT 与非组件 JSON。"""
    # ① 对象形态（既有行为，不得回归）
    assert is_component_json('{"text":"Hello"}') is True
    assert is_component_json('{"extra":[{"text":"a"}]}') is True
    assert is_component_json('{"with":["%s"]}') is True
    # ② 数组形态（P1-B 新增）
    assert is_component_json('[{"text":"a"},{"text":"b"}]') is True
    assert is_component_json('["plain",{"text":"b"}]') is True
    assert is_component_json('[{"extra":["x"]}]') is True
    # ③ 反例：没有可显示键 / 空 / 非 JSON / 裸 SNBT / 纯标量
    assert is_component_json('[{"translate":"a.b"}]') is False, "只有 translate 不算组件文本"
    assert is_component_json('{"a":1}') is False
    assert is_component_json("{}") is False
    assert is_component_json("[]") is False
    assert is_component_json("[1,2]") is False
    assert is_component_json("not json") is False
    assert is_component_json('{text:"Hi"}') is False, "裸 SNBT 不得猜（走 cmdkit 正规路径）"
    assert is_component_json("") is False


@_case
def case_p1c_text_display_line_width_budget() -> None:
    """P1-C：`text_display` 按**实例** `line_width` 出预算，读不到时回落 200。

    26.3 字节码 `Display$TextDisplay` 两处 `sipush 200`；真图 6 个实例实测
    200/200/140/200/105/200。原先发 `width="none"` ⇒ V3 完全不查。
    """
    from_layout = __import__("layout")
    assert from_layout.LIMITS["text_display"] == (200, 0, "soft"), "默认档必须是 200/不限行"

    node = _text_display_node(
        nbt.make_compound(
            [
                ("line_width", nbt.Tag(nbt.TAG_INT, 105)),
                ("text", nbt.make_string("Short label")),
            ]
        )
    )
    entry = detect_nbt("region/r.0.0.mca", node, kind="nbt")["entries"][0]
    assert entry["hints"]["width"] == "text_display", f"档位不符: {entry['hints']}"
    assert entry["hints"]["width_px"] == 105, (
        f"必须带实例 line_width: {entry['hints']}"
    )

    # 读不到 / 非 INT / ≤0 ⇒ 不写 width_px（回落 LIMITS 的 200）
    for bad in (
        None,
        nbt.make_string("200"),
        nbt.Tag(nbt.TAG_INT, 0),
        nbt.Tag(nbt.TAG_INT, -5),
    ):
        children = [("text", nbt.make_string("Short label"))]
        if bad is not None:
            children.insert(0, ("line_width", bad))
        made = detect_nbt(
            "region/r.0.0.mca", _text_display_node(nbt.make_compound(children)), kind="nbt"
        )["entries"][0]
        assert "width_px" not in made["hints"], (
            f"非法 line_width 不得写 width_px: {made['hints']}"
        )
        assert made["hints"]["width"] == "text_display", "档位仍必须是 text_display"

    # V3 口径：200 档下 25 个宽字符（25*9=225px）必须判超宽；实例 300 档则通过
    limit_200, _lines, enforce = from_layout.limit_of("text_display")
    assert limit_200 == 200 and enforce == "soft", "默认预算必须是 200 / soft"
    ok_default, measured, limit_used, _l, _e = from_layout.check(
        "宽" * 25, "text_display", 200
    )
    assert measured == 225 and limit_used == 200 and ok_default is False, (
        f"200px 预算必须拦下 225px: measured={measured} limit={limit_used}"
    )
    ok_override, _m, limit_override, _l2, _e2 = from_layout.check(
        "宽" * 25, "text_display", 300
    )
    assert limit_override == 300 and ok_override is True, (
        f"实例 300px 预算下 225px 应通过: limit={limit_override}"
    )
    # `lines = 0` ⇒ 不禁行数（客户端按 line_width 折行，不截断）
    many_lines = "a" + chr(10) + "a" * 2
    ok_many, _m2, _lim, lines_budget, _e3 = from_layout.check(
        (many_lines + chr(10)) * 15, "text_display", 200
    )
    assert lines_budget == 0 and ok_many is True, (
        f"lines=0 表示不限行数，30 行也必须通过: lines={lines_budget}"
    )

    # 真图形态回归：`text` 不是字符串，而是**组件 compound**，字面藏在它的子层
    # （`text.text` / `text.extra[i].text`）。`line_width` 在**实体层**，走到子层时
    # 早已不是同层兄弟键 —— 首版 P1-C 就栽在这里：真图 3 条全回落 200，
    # 105/140 实例的预算永远取不到。用例必须钉住「子层字面仍带上实体层预算」。
    nested = nbt.make_compound(
        [
            ("line_width", nbt.Tag(nbt.TAG_INT, 105)),
            (
                "text",
                nbt.make_compound(
                    [
                        ("text", nbt.make_string("Nested label")),
                        (
                            "extra",
                            nbt.make_list(
                                nbt.TAG_COMPOUND,
                                [nbt.make_compound([("text", nbt.make_string("Tail"))])],
                            ),
                        ),
                    ]
                ),
            ),
        ]
    )
    nested_entries = detect_nbt(
        "region/r.0.0.mca", _text_display_node(nested), kind="nbt"
    )["entries"]
    by_orig = {e["original"]: e for e in nested_entries}
    for want in ("Nested label", "Tail"):
        assert want in by_orig, f"组件子层的字面必须建条目: {want} / {list(by_orig)}"
        got = by_orig[want]["hints"]
        assert got.get("width_px") == 105, (
            f"子层字面必须继承实体层 line_width=105，实际 {got}（这条挂了说明"
            "`line_width` 没沿 walk 子树下传）"
        )
        assert got["width"] == "text_display", f"档位不符: {got}"


@_case
def case_p1e_item_fingerprint_clustering() -> None:
    """P1-E：同款物品（同 id + 同附魔 + 同 custom_data）共用一组，款式不同则分组。"""
    ench = nbt.make_list(
        nbt.TAG_COMPOUND, [nbt.make_compound([("id", nbt.make_string("sharpness"))])]
    )
    empty_ench = nbt.make_list(nbt.TAG_COMPOUND, [])

    def item_node(name: str, enchantments: nbt.Tag) -> nbt.Node:
        item = nbt.make_compound(
            [
                ("id", nbt.make_string("minecraft:diamond_sword")),
                ("count", nbt.Tag(nbt.TAG_INT, 1)),
                ("Enchantments", enchantments),
                ("CustomName", nbt.make_string(name)),
            ]
        )
        return nbt.Node(
            "", nbt.make_compound([("Items", nbt.make_list(nbt.TAG_COMPOUND, [item]))])
        )

    rel = "data/minecraft/demo.dat"
    same_a = detect_nbt(rel, item_node("Blade A", ench), kind="dat")
    same_b = detect_nbt(rel, item_node("Blade B", ench), kind="dat")
    other = detect_nbt(rel, item_node("Blade C", empty_ench), kind="dat")

    a = same_a["entries"][0]
    b = same_b["entries"][0]
    c = other["entries"][0]
    assert a["hints"].get("item_fingerprint"), f"物品名必须带指纹: {a['hints']}"
    assert a["hints"]["item_fingerprint"] == b["hints"]["item_fingerprint"], (
        "同款物品（同 id + 同附魔）指纹必须相同"
    )
    assert a["hints"]["item_fingerprint"] != c["hints"]["item_fingerprint"], (
        "附魔不同 ⇒ 指纹必须不同"
    )
    assert a["group_id"] == b["group_id"], (
        f"同款物品必须共用 group_id: {a['group_id']} vs {b['group_id']}"
    )
    assert a["group_id"] != c["group_id"], "款式不同必须分组"
    # 同组合法（同指纹多条目、slot 可能相同）不得被撞组判据误杀
    both = detect_nbt(
        "data/minecraft/demo.dat",
        nbt.Node(
            "",
            nbt.make_compound(
                [
                    (
                        "Items",
                        nbt.make_list(
                            nbt.TAG_COMPOUND,
                            [
                                nbt.make_compound(
                                    [
                                        ("id", nbt.make_string("minecraft:diamond_sword")),
                                        ("count", nbt.Tag(nbt.TAG_INT, 1)),
                                        ("Enchantments", ench),
                                        ("CustomName", nbt.make_string("Blade A")),
                                    ]
                                ),
                                nbt.make_compound(
                                    [
                                        ("id", nbt.make_string("minecraft:diamond_sword")),
                                        ("count", nbt.Tag(nbt.TAG_INT, 1)),
                                        ("Enchantments", ench),
                                        ("CustomName", nbt.make_string("Blade A")),
                                    ]
                                ),
                            ],
                        ),
                    )
                ]
            ),
        ),
        kind="dat",
    )["entries"]
    assert len({e["group_id"] for e in both}) == 1, "同款物品必须同组"
    assert entries.check_group_collision(both) == [], (
        f"同组的同指纹条目不构成撞车: {entries.check_group_collision(both)}"
    )

    # 非物品（没有 id）不得写指纹
    plain = detect_nbt(
        "data/minecraft/demo.dat",
        nbt.Node(
            "",
            nbt.make_compound(
                [("note", nbt.make_compound([
                    ("id", nbt.make_string("not_an_item")),
                    ("CustomName", nbt.make_string("Plain")),
                ]))]
            ),
        ),
        kind="dat",
    )
    plain_entry = plain["entries"][0]
    assert "item_fingerprint" not in plain_entry["hints"], (
        f"没有 id 的 compound 不得写指纹: {plain_entry['hints']}"
    )
    assert item_fingerprint(None) is None, "空 compound 必须返回 None"
    entries.validate_schema(_payload_of(same_a))

    # ---- 深层可达性（P1-C 同类层级错位的专项检查）----
    # 真图形状：指纹在第 1 层（物品栈），字面在第 4 层
    # `Items[i].components["minecraft:written_book_content"].pages[j].text`。
    # `walk()` 用 `item_fingerprint(dict(tag.value)) or item_fingerprint_of_parent`
    # 沿子树下传，所以深层字面**必须**拿到祖先层的指纹。这条挂了就说明下传断了。
    def _book_item(page_text: str, count: int) -> nbt.Tag:
        return nbt.make_compound(
            [
                ("id", nbt.make_string("minecraft:written_book")),
                ("count", nbt.Tag(nbt.TAG_INT, count)),
                (
                    "components",
                    nbt.make_compound(
                        [
                            (
                                "minecraft:written_book_content",
                                nbt.make_compound(
                                    [
                                        ("title", nbt.make_string("T")),
                                        (
                                            "pages",
                                            nbt.make_list(
                                                nbt.TAG_COMPOUND,
                                                [
                                                    nbt.make_compound(
                                                        [
                                                            (
                                                                "text",
                                                                nbt.make_string(page_text),
                                                            )
                                                        ]
                                                    )
                                                ],
                                            ),
                                        ),
                                    ]
                                ),
                            )
                        ]
                    ),
                ),
            ]
        )

    deep_node = nbt.Node(
        "",
        nbt.make_compound(
            [
                (
                    "Items",
                    nbt.make_list(
                        nbt.TAG_COMPOUND,
                        [_book_item("Page from volume one", 1), _book_item("Page from volume two", 1)],
                    ),
                )
            ]
        ),
    )
    deep = detect_nbt("data/minecraft/chest.dat", deep_node, kind="dat")["entries"]
    deep_by_orig = {e["original"]: e for e in deep}
    for want in ("Page from volume one", "Page from volume two"):
        assert want in deep_by_orig, f"深层字面必须建条目: {want} / {list(deep_by_orig)}"
        hint = deep_by_orig[want]["hints"]
        assert hint.get("item_fingerprint"), (
            f"第 4 层字面必须继承第 1 层的物品指纹，实际 hints={hint}"
            "（这条挂了说明 `item_fingerprint_of_parent` 没沿 walk 下传）"
        )
    fp_a = deep_by_orig["Page from volume one"]["hints"]["item_fingerprint"]
    fp_b = deep_by_orig["Page from volume two"]["hints"]["item_fingerprint"]
    assert fp_a == fp_b, f"同款两本书（页内容不同）指纹必须相同: {fp_a} vs {fp_b}"
    # **书页不按指纹合组**（D20）：`book` 组的 slot 是页序号，两本书的页序号都从 0 起，
    # 合组会撞 E3「group_id 内 slot 重复」；唯一化 slot 又会让已译缓存的 uid 集体漂移。
    # P1-E 对书的收益是「页内文本拿到指纹」，不是合组 —— 所以这里断言**分组**是对的。
    assert (
        deep_by_orig["Page from volume one"]["group_id"]
        != deep_by_orig["Page from volume two"]["group_id"]
    ), "两本不同的书必须各自成组（book 组按容器路径，不按指纹）"

    # 反例：同 id、同内容但 `count` 不同 ⇒ **指纹必须相同**。
    # `count` 是**堆叠数量**，不是「哪一款物品」—— 1 本和 3 本是同款书，译名该一致。
    #（早先我曾以为 count 该进指纹，那是错的：真图 `_ITEM_FINGERPRINT_KEYS` 刻意不含
    # `count`/`Count`，只把 count 当「是不是物品堆栈」的必要条件。）
    count_diff = detect_nbt(
        "data/minecraft/chest.dat",
        nbt.Node(
            "",
            nbt.make_compound(
                [
                    (
                        "Items",
                        nbt.make_list(
                            nbt.TAG_COMPOUND,
                            [_book_item("Same text", 1), _book_item("Same text", 3)],
                        ),
                    )
                ]
            ),
        ),
        kind="dat",
    )["entries"]
    fps = {e["hints"].get("item_fingerprint") for e in count_diff}
    fps.discard(None)
    assert len(fps) == 1, (
        f"count 只影响堆叠数量，不参与款式指纹，两本必须同指纹: {fps}"
    )


@_case
def case_p1d_coupled_names_from_nbt_command() -> None:
    """P1-D：NBT 的 `Command` 字段里的选择器引用也必须登记（跨来源一致性）。

    **这是 P1-C 同型缺陷的现场证据**：耦合名首版只在 `.mcfunction` 文本入口
    （`scan_lines()`）采集，`_build_command()`（NBT 的 `Command` / `command` 字段）
    那条路径从来没接过采集。真图实测：

    * `.mcfunction` 里带 `CustomName` 的选择器 **0 处**；
    * `.mca` 的 `block_entities[x].Command` 有 **21** 条命令条目（含
      `/summon villager … {CustomName:"Искерсоид"}` 这类）。

    也就是说首版在这张图上保护覆盖率是 **0**，而门禁全绿 —— 因为用例只测了
    `cmdkit.selector_coupled_names()` 这个纯函数，没测它有没有被接线到 NBT 路径。
    本用例走 `detect_nbt()` 整条链路，钉住「接线存在」。
    """
    select_line = (
        '''execute as @e[type=armor_stand,nbt={CustomName:'"Guard Benzilla"'}]'''
        " run say hi"
    )
    node = nbt.Node(
        "",
        nbt.make_compound(
            [
                (
                    "block_entities",
                    nbt.make_list(
                        nbt.TAG_COMPOUND,
                        [nbt.make_compound([("Command", nbt.make_string(select_line))])],
                    ),
                )
            ]
        ),
    )
    result = detect_nbt("region/r.0.0.mca", node, kind="nbt")
    assert result["coupled_names"] == ["Guard Benzilla"], (
        f"NBT `Command` 里的选择器引用必须进 coupled_names，实际 {result['coupled_names']}"
        "（这条挂了说明 `_build_command()` 没接 `_collect_coupled()`，"
        "与 P1-C 的 `line_width` 同型：一半入口漏接）"
    )
    # 命令本身仍要照常产字面（采集不得吞掉条目）。
    # `execute` 族的字面来自**前置选择器里的参数值**（这是 `cmdkit` 既有口径，
    # `say hi` 的 `hi` 不在 `execute` 族的字面表里），所以这里断言的是
    # `Guard Benzilla` 这条 —— 它同时说明「同一条命令既产字面、又登记了耦合名」。
    literals = [e["original"] for e in result["entries"]]
    assert "Guard Benzilla" in literals, (
        f"命令字面仍须照常建条目（采集不得吞条目）: {literals}"
    )

    # 早退分支也要采集：`execute … run function x:y` 没有可翻字面（`_build_command()`
    # 在 `not literals` 处早退），但选择器引用必须已经登记 —— 否则「按名匹配的那个
    # 实体」在别处的 `CustomName` 条目会被翻掉，红石逻辑断掉。
    no_literal = nbt.Node(
        "",
        nbt.make_compound(
            [
                (
                    "block_entities",
                    nbt.make_list(
                        nbt.TAG_COMPOUND,
                        [
                            nbt.make_compound(
                                [
                                    (
                                        "Command",
                                        nbt.make_string(
                                            '''execute as @e[nbt={CustomName:'"Silent Guard"'}]'''
                                            " run function iskerside:chapter1/guard_idle"
                                        ),
                                    )
                                ]
                            )
                        ],
                    ),
                )
            ]
        ),
    )
    early = detect_nbt("region/r.0.0.mca", no_literal, kind="nbt")
    assert early["coupled_names"] == ["Silent Guard"], (
        f"即使该行没有可翻字面，耦合名也必须采集（早退前采集）: {early['coupled_names']}"
    )

    # `.mcfunction` 入口的行为不变（两个入口都走同一份采集实现）
    lines = detect_lines("datapacks/p/data/demo/function/a.mcfunction", select_line)
    assert lines[0], "mcfunction 行必须建条目"
    ctx = _Context("datapacks/p/data/demo/function/a.mcfunction", "any")
    ctx.scan_lines(select_line)
    assert ctx.result()["coupled_names"] == ["Guard Benzilla"], (
        f"mcfunction 入口必须照旧采集: {ctx.result()['coupled_names']}"
    )

    # 反例：不带 CustomName 的选择器一律不产耦合名
    plain = nbt.Node(
        "",
        nbt.make_compound(
            [
                (
                    "block_entities",
                    nbt.make_list(
                        nbt.TAG_COMPOUND,
                        [
                            nbt.make_compound(
                                [
                                    (
                                        "Command",
                                        nbt.make_string(
                                            'kill @e[type=item,nbt={Item:{id:"minecraft:bow"}}]'
                                        ),
                                    )
                                ]
                            )
                        ],
                    ),
                )
            ]
        ),
    )
    assert detect_nbt("region/r.0.0.mca", plain, kind="nbt")["coupled_names"] == [], (
        "不含 CustomName 的选择器不得产生耦合名"
    )


@_case
def case_p1e_fingerprint_reaches_nested_literal() -> None:
    """P1-E：指纹在物品层、字面在**更深一层**时也必须带上（P1-C 同型检查）。

    真图 26.3 的物品名/描述不是直给字符串，而是**组件 compound**：

    * `Items[i].components["minecraft:custom_name"].text` —— 名字在第 2 层；
    * `Items[i].components["minecraft:lore"][k].text` —— 描述在第 3 层；
    * `Items[i].components["minecraft:written_book_content"].pages[j]` —— 书页在第 4 层。

    指纹在第 1 层（物品栈）。`walk()` 的 `or item_fingerprint_of_parent` 能把它沿子树
    传下去，但**经过 `_handle()` 直调、不经 `walk` 的分支不会自动继承**：
    `TEXT_KEYS` / `LIST_KEYS` / `BOOK_LIST_KEYS` 三处都是直调发射函数。首版漏了前两处，
    于是组件形态的名字与 `lore` 全部丢指纹 —— 而真图恰好全是这个形态（`carrier=name`
    直给字符串的老形态一条都没有），本项在真图上收益归零，门禁却全绿。
    """
    rel = "data/minecraft/chest.dat"

    def item(children: List[Tuple[str, nbt.Tag]], count: int = 1) -> nbt.Tag:
        return nbt.make_compound(
            [
                ("id", nbt.make_string("minecraft:diamond_sword")),
                ("count", nbt.Tag(nbt.TAG_INT, count)),
                ("components", nbt.make_compound(children)),
            ]
        )

    def wrap(*tags: nbt.Tag) -> nbt.Node:
        return nbt.Node(
            "", nbt.make_compound([("Items", nbt.make_list(nbt.TAG_COMPOUND, list(tags)))])
        )

    name_key = "minecraft:custom_name"
    lore_key = "minecraft:lore"

    def item_with(name: str, lore: str) -> nbt.Tag:
        return item(
            [
                (name_key, nbt.make_compound([("text", nbt.make_string(name))])),
                (
                    lore_key,
                    nbt.make_list(
                        nbt.TAG_COMPOUND,
                        [nbt.make_compound([("text", nbt.make_string(lore))])],
                    ),
                ),
            ]
        )

    deep = detect_nbt(rel, wrap(item_with("Same Blade", "Same lore")), kind="dat")["entries"]
    by_orig = {e["original"]: e for e in deep}
    for want in ("Same Blade", "Same lore"):
        assert want in by_orig, f"组件字面必须建条目: {want} / {list(by_orig)}"
        assert by_orig[want]["hints"].get("item_fingerprint"), (
            f"组件形态的字面必须继承物品指纹，实际 hints={by_orig[want]['hints']}"
            "（这条挂了说明 `TEXT_KEYS` / `LIST_KEYS` 分支没把 fingerprint 传给发射函数）"
        )
    assert (
        by_orig["Same Blade"]["hints"]["item_fingerprint"]
        == by_orig["Same lore"]["hints"]["item_fingerprint"]
    ), "同一件物品的名字与描述必须同指纹"

    # 同款两件、名字/描述都不同 ⇒ 同指纹、同组、slot 互不相同（E3 要求组内唯一）
    same = detect_nbt(
        rel,
        wrap(item_with("Blade One", "Lore one"), item_with("Blade Two", "Lore two")),
        kind="dat",
    )
    entries_of_payload = same["entries"]
    names = [e for e in entries_of_payload if e["loc"]["carrier"] in ("text", "name")]
    assert len(names) == 4, f"两件物品各名字+描述共 4 条: {[e['original'] for e in names]}"
    assert len({e["hints"]["item_fingerprint"] for e in names}) == 1, (
        "同 id + 同 count + 同组件结构 ⇒ 同指纹（名字/描述是要翻的内容，不入指纹）"
    )
    assert len({e["group_id"] for e in names}) == 1, (
        f"同款物品必须共用 group_id: {[(e['original'], e['group_id']) for e in names]}"
    )
    slots = sorted(int(e["slot"]) for e in names)
    assert len(set(slots)) == len(slots), f"组内 slot 必须唯一（否则 E3 抛错）: {slots}"
    entries.validate_schema(_payload_of(same))

    # 反例：`count` 不同不改变「款式」⇒ 指纹相同（count 只是堆叠数量）。
    # 注意这条与上一段的 `count_diff` 是**同一判据的两种形状**：上一段是书（`pages`），
    # 本段是组件形态的名字（`custom_name`）。两处都钉，是因为指纹剔除名单是分开维护的。
    one = detect_nbt(rel, wrap(item_with("Same", "Same")), kind="dat")["entries"]
    many = detect_nbt(
        rel,
        wrap(
            item(
                [
                    (name_key, nbt.make_compound([("text", nbt.make_string("Same"))])),
                ],
                count=3,
            )
        ),
        kind="dat",
    )["entries"]
    fp_one = next(e for e in one if e["original"] == "Same")["hints"]["item_fingerprint"]
    fp_many = next(e for e in many if e["original"] == "Same")["hints"]["item_fingerprint"]
    assert fp_one == fp_many, f"count 只是堆叠数量，不得改变指纹: {fp_one} vs {fp_many}"


@_case
def case_p2b_bossbar_persistent_name() -> None:
    """P2-B：bossbar 持久化文本按 source rel 收；`Name.translate` 不翻、别处同名不收。

    26.3 的 bossbar 存在 `data/minecraft/custom_boss_events.dat`（**不是** plan 原文的
    `bossbars.dat`，字节码证据见 `BOSSBAR_SOURCE` 的注释）。Codec 字段名里 `Name` 是
    **顶层字段**，但类型是 `Component`，落 NBT 会展开成组件形态：

    * `Name` 直接是字符串 ⇒ 收；
    * `Name:{text:"…"}` ⇒ 收 `Name.text`；
    * `Name:{translate:"…"}` ⇒ **不收**（翻译键，翻它等于改坏指向；真图就是这个形态）。
    """
    def boss_node(**fields: object) -> nbt.Node:
        return nbt.Node(
            "",
            nbt.make_compound(
                [
                    ("DataVersion", nbt.Tag(nbt.TAG_INT, 5023)),
                    (
                        "data",
                        nbt.make_compound(
                            [
                                (
                                    "minecraft:iskerside",
                                    nbt.make_compound(list(fields.items())),  # type: ignore[arg-type]
                                )
                            ]
                        ),
                    ),
                ]
            ),
        )

    rel = "data/minecraft/custom_boss_events.dat"

    # ① `Name` 直接是字符串
    plain = boss_node(Name=nbt.make_string("The Robot Boss"))
    made = detect_nbt(rel, plain, kind="dat")["entries"]
    assert [e["field_path"] for e in made] == ["data.minecraft:iskerside.Name"], (
        f"bossbar Name 必须收出: {[(e['field_path'], e['original']) for e in made]}"
    )
    entry = made[0]
    assert entry["original"] == "The Robot Boss"
    assert entry["loc"]["carrier"] == "name", f"载体应为 name: {entry['loc']}"
    assert entry["hints"]["width"] == "none", f"宽度应为 none: {entry['hints']}"
    assert entry["status"] == "todo", f"人话名字必须照常翻: {entry['status']}"

    # ② `Name` 是组件容器、作者写了 `text` ⇒ 收 `Name.text`（本项真正新增的覆盖）
    component = boss_node(
        Name=nbt.make_compound([("text", nbt.make_string("Iskerside's Robot"))]),
        Max=nbt.Tag(nbt.TAG_INT, 8),
    )
    made = detect_nbt(rel, component, kind="dat")["entries"]
    assert [e["field_path"] for e in made] == ["data.minecraft:iskerside.Name.text"], (
        f"Name.text 必须收出: {[(e['field_path'], e['original']) for e in made]}"
    )
    assert made[0]["original"] == "Iskerside's Robot"
    assert made[0]["loc"]["carrier"] == "name", f"载体应为 name: {made[0]['loc']}"

    # ③ `Name:{translate:…}`（真图形态）⇒ 一条都不建（translate 是翻译键，不得 patch）
    real = boss_node(
        Name=nbt.make_compound([("translate", nbt.make_string("text.iskerside.robot_bossbar"))]),
        Overlay=nbt.make_string("notched_10"),
    )
    assert detect_nbt(rel, real, kind="dat")["entries"] == [], (
        "Name.translate 是翻译键，不得建条目（真图预期 +0）"
    )

    # ④ 其它字段（`Overlay` / `Max` / `Visible`）不得被收
    others = boss_node(
        Name=nbt.make_string("Boss"),
        Overlay=nbt.make_string("notched_10"),
        Max=nbt.Tag(nbt.TAG_INT, 8),
        Visible=nbt.Tag(nbt.TAG_BYTE, 1),
        Players=nbt.make_list(nbt.TAG_STRING, [nbt.make_string("Alice")]),
    )
    assert [e["field_path"] for e in detect_nbt(rel, others, kind="dat")["entries"]] == [
        "data.minecraft:iskerside.Name"
    ], "除 Name 外的字段一律不得收"

    # ⑤ 别的文件里的同名 `Name` 一律不收（这是本项必须靠 source rel 的理由）。
    #    注意 `Name.text` 里的 `text` 是 A.4 的通用文本键，**任何文件**都会由
    #    `TEXT_KEYS` 分支收成 `carrier="text"` —— 那是既有行为，与本项无关。
    #    这里要钉的是「不得被 **bossbar 判据** 收走」，所以看 carrier 而不是看有没有条目。
    for other_rel in (
        "data/minecraft/scoreboard.dat",
        "data/minecraft/game_rules.dat",
        "region/r.0.0.mca",
    ):
        assert detect_nbt(other_rel, plain, kind="dat")["entries"] == [], (
            f"{other_rel} 里的 Name 不得被 bossbar 判据收走"
        )
        for entry in detect_nbt(other_rel, component, kind="dat")["entries"]:
            assert entry["loc"]["carrier"] != "name", (
                f"{other_rel} 的 Name.text 只能走通用 TEXT_KEYS（carrier=text），"
                f"不得被 bossbar 判据收成 carrier=name: {entry['loc']}"
            )
    # 旧文件名不再是有效路径（26.3 已无 bossbars.dat，专为 plan 旧假设留的反向断言）
    assert detect_nbt("data/minecraft/bossbars.dat", plain, kind="dat")["entries"] == [], (
        "26.3 没有 bossbars.dat，不得按旧路径收（否则等于在错误假设上接了一条死路）"
    )
    assert not _is_bossbar_source("data/minecraft/bossbars.dat"), (
        "bossbars.dat 是 plan 的旧路径假设，26.3 不存在，不得认成 bossbar 文件"
    )
    for other_rel in (
        "data/minecraft/scoreboard.dat",
        "data/minecraft/game_rules.dat",
        "region/r.0.0.mca",
    ):
        assert not _is_bossbar_source(other_rel), f"{other_rel} 不该被判成 bossbar 文件"
    entries.validate_schema(_payload_of(detect_nbt(rel, others, kind="dat")))


def _text_display_node(*texts: nbt.Tag) -> nbt.Node:
    """造一个只含 `text_display` 实体的 NBT 树（`Entities[i].text` = 给定的组件 Tag）。"""
    entities = [
        nbt.make_compound(
            [("id", nbt.make_string("minecraft:text_display")), ("text", text_tag)]
        )
        for text_tag in texts
    ]
    return nbt.Node(
        "", nbt.make_compound([("Entities", nbt.make_list(nbt.TAG_COMPOUND, entities))])
    )


@_case
def case_text_display_carrier_and_obfuscated_skip() -> None:
    """I-03：`text_display` 的 `text` 单列一档载体；`obfuscated=1` 判 `skip:obfuscated`。

    真图 `Entities[7].text` = `{"text":"AA","obfuscated":1,"extra":[{"text":"II",
    "obfuscated":1}]}` 现在会被建 2 条 `todo` —— 那是**乱码装饰**，翻了会毁效果
    （`AA` / `II` 是客户端随机渲染的占位字符）。判据位必须在 `detect` 侧拿到父
    compound：`nbt.component_text_tag()` 只返回可见文本、拿不到兄弟字节，而它被
    `apply` 写侧共用，**不能给它加参数**。
    """
    # ① 纯 `{translate:"a.b"}`：翻译键不是可见文本 ⇒ 不建条目（本用例把这条钉住）
    translate_only = _text_display_node(
        nbt.make_compound([("translate", nbt.make_string("a.b"))])
    )
    result = detect_nbt("region/r.0.0.mca", translate_only, kind="nbt")
    assert result["entries"] == [], (
        f"text_display 的纯 translate 组件不得建条目: {_paths(result)}"
    )

    # ② `obfuscated`（TAG_BYTE 且 == 1）⇒ skipped / skip:obfuscated，且不得出 todo
    obfuscated = _text_display_node(
        nbt.make_compound(
            [
                ("text", nbt.make_string("AA")),
                ("obfuscated", nbt.Tag(nbt.TAG_BYTE, 1)),
                ("extra", nbt.make_list(
                    nbt.TAG_COMPOUND,
                    [nbt.make_compound([
                        ("text", nbt.make_string("II")),
                        ("obfuscated", nbt.Tag(nbt.TAG_BYTE, 1)),
                    ])],
                )),
            ]
        )
    )
    result = detect_nbt("region/r.0.0.mca", obfuscated, kind="nbt")
    made = result["entries"]
    assert len(made) == 2, f"外层 text + extra[0].text 各一条: {_paths(result)}"
    for entry in made:
        assert entry["loc"]["carrier"] == "text_display", (
            f"text_display 的载体必须是 text_display: {entry['loc']}"
        )
        # P1-C：不再发 `width="none"`（那样 V3 完全不查），改发 `text_display` 档；
        # 本夹具没写 `line_width` ⇒ 不带 `width_px`，由 `layout.LIMITS` 回落 200。
        assert entry["hints"]["width"] == "text_display", (
            f"宽度档必须是 text_display: {entry['hints']}"
        )
        assert "width_px" not in entry["hints"], (
            f"无 line_width 字段时不得凭空写 width_px: {entry['hints']}"
        )
        assert entry["status"] == "skipped", (
            f"obfuscated=1 必须 skipped 不得 todo: {entry['status']}"
        )
        assert entry["why"] == OBFUSCATED_WHY, f"why 必须是 {OBFUSCATED_WHY}: {entry['why']}"
    assert not [entry for entry in made if entry["status"] == "todo"], "不得残留 todo"

    # ③ 无 `obfuscated` 的普通文本展示 ⇒ todo，载体仍是 text_display
    plain = _text_display_node(nbt.make_compound([("text", nbt.make_string("Hello"))]))
    plain_entry = detect_nbt("region/r.0.0.mca", plain, kind="nbt")["entries"][0]
    assert plain_entry["status"] == "todo" and plain_entry["why"] is None, (
        f"普通文本展示必须 todo: {plain_entry['status']}/{plain_entry['why']}"
    )
    assert plain_entry["loc"]["carrier"] == "text_display", (
        f"载体必须是 text_display: {plain_entry['loc']}"
    )

    # ④ `obfuscated` 不是字节（比如 TAG_STRING "1"）⇒ 不算乱码，必须照常 todo
    string_flag = _text_display_node(
        nbt.make_compound(
            [("text", nbt.make_string("AA")), ("obfuscated", nbt.make_string("1"))]
        )
    )
    string_entry = detect_nbt("region/r.0.0.mca", string_flag, kind="nbt")["entries"][0]
    assert string_entry["status"] == "todo", (
        f"obfuscated 必须是 TAG_BYTE 且 ==1 才算乱码: {string_entry['status']}"
    )
    entries.validate_schema(_payload_of(result))


@_case
def case_low_conf_json_component_fallback() -> None:
    """I-05：白名单外的键上挂着文本组件 JSON ⇒ 建 `conf="low"` 条目（不发不写）。

    兜底分支**必须排在 TAG_STRING 段最末**：前面任何一条（`NAME_KEYS` / `TEXT_KEYS` /
    `BOOK_STRING_KEYS` / `COMMAND_KEYS`）命中都不许被它抢走 —— 抢走等于把已有 high
    条目整批降级成「不派发」。
    """
    node = nbt.Node(
        "",
        nbt.make_compound(
            [
                # 白名单外 ⇒ 兜底 low
                ("LastOutput", nbt.make_string('{"text":"Hello there"}')),
                # 白名单内（NAME_KEYS）⇒ 仍是 high，不得降级
                ("CustomName", nbt.make_string('{"text":"Hello there"}')),
                # 没有 text/extra/with ⇒ 不像组件 JSON，不产条目
                ("NotComponent", nbt.make_string('{"a":1}')),
                # 根本不是 JSON ⇒ 不产条目
                ("NotJson", nbt.make_string("not json")),
            ]
        ),
    )
    result = detect_nbt("data/minecraft/foo.dat", node, kind="dat")
    by_path = {str(entry["field_path"]): entry for entry in result["entries"]}
    assert set(by_path) == {"LastOutput", "CustomName"}, (
        f"只该有兜底条目 + CustomName 条目: {sorted(by_path)}"
    )

    fallback = by_path["LastOutput"]
    assert entries.conf_of(fallback) == "low", (
        f"白名单外的组件 JSON 必须 low: {fallback['conf']}"
    )
    assert fallback["status"] == "todo", f"low 条目初始仍是 todo: {fallback['status']}"
    assert fallback["loc"]["carrier"] == "nbt_text", (
        f"低置信兜底的载体必须是 nbt_text: {fallback['loc']}"
    )
    assert fallback["hints"]["width"] == "none", f"宽度必须是 none: {fallback['hints']}"

    custom = by_path["CustomName"]
    assert entries.conf_of(custom) == "high", (
        f"CustomName 是白名单键，绝不能被兜底降级: {custom['conf']}"
    )
    assert custom["loc"]["carrier"] == "name", f"载体必须仍是 name: {custom['loc']}"

    entries.validate_schema(_payload_of(result))


@_case
def case_i13_item_context() -> None:
    """I-13：物品 `id` 写进 `hints.context`（模型要据此判断名字属于哪件物品）。

    三个来源各验一条：`Items[*]` 子树、嵌套物品（潜影盒里还有物品）、
    `item replace … with <id>` 命令。语境**只影响 `hints`**：`stable_key` 不含 hints，
    `uid` 不得漂（否则已付费的译文全部失联）。
    """
    def stack(item_id: str, name: str) -> nbt.Tag:
        return nbt.make_compound(
            [
                ("id", nbt.make_string(item_id)),
                ("count", nbt.Tag(nbt.TAG_INT, 1)),
                ("components", nbt.make_compound([("minecraft:custom_name", nbt.make_string(name))])),
            ]
        )

    rel = "data/minecraft/demo.dat"
    plain = nbt.Node(
        "", nbt.make_compound([("Items", nbt.make_list(nbt.TAG_COMPOUND, [stack("minecraft:stone_pickaxe", "Pick")]))])
    )
    entries_of_plain = detect_nbt(rel, plain, kind="dat")["entries"]
    pick = [e for e in entries_of_plain if e["original"] == "Pick"]
    assert pick, f"物品名必须建条目: {[e['original'] for e in entries_of_plain]}"
    assert pick[0]["hints"]["context"] == "item=minecraft:stone_pickaxe", (
        f"`Items[*].id` 必须进 context: {pick[0]['hints']}"
    )

    # 嵌套：潜影盒里的物品用自己的 id，出栈后外层恢复（不得串味）
    nested_item = nbt.make_compound(
        [
            ("id", nbt.make_string("minecraft:shulker_box")),
            ("count", nbt.Tag(nbt.TAG_INT, 1)),
            (
                "components",
                nbt.make_compound(
                    [
                        ("minecraft:custom_name", nbt.make_string("Box")),
                        (
                            "minecraft:container",
                            nbt.make_list(nbt.TAG_COMPOUND, [
                                nbt.make_compound(
                                    [
                                        ("slot", nbt.Tag(nbt.TAG_INT, 0)),
                                        ("item", stack("minecraft:stone_pickaxe", "Inner")),
                                    ]
                                )
                            ]),
                        ),
                    ]
                ),
            ),
        ]
    )
    nested = nbt.Node("", nbt.make_compound([("Items", nbt.make_list(nbt.TAG_COMPOUND, [nested_item]))]))
    by_orig = {e["original"]: e["hints"]["context"] for e in detect_nbt(rel, nested, kind="dat")["entries"]}
    assert by_orig.get("Box") == "item=minecraft:shulker_box", by_orig
    assert by_orig.get("Inner") == "item=minecraft:stone_pickaxe", (
        f"嵌套物品必须用自己那层的 id: {by_orig}"
    )

    # 不在物品栈里的条目：context 必须还是空串（既有字节不变）
    plain_text = detect_nbt(
        rel,
        nbt.Node("", nbt.make_compound([("CustomName", nbt.make_string("Solo"))])),
        kind="dat",
    )["entries"]
    assert plain_text[0]["hints"]["context"] == "", "非物品条目的 context 必须保持空串"

    # 命令来源：`item replace … with <id>[组件]`
    assert _command_item_id("item replace block ~ ~ ~ container.0 with minecraft:diamond_sword") == (
        "minecraft:diamond_sword"
    )
    assert _command_item_id(
        "item replace entity @p armor.head with minecraft:iron_helmet[minecraft:custom_name='{\"text\":\"Hat\"}']"
    ) == "minecraft:iron_helmet", "带组件时取 `[` 之前的部分"
    assert _command_item_id("item replace block ~ ~ ~ container.0 with #minecraft:swords") is None, (
        "物品标签（`#`）不是具体物品，不得给假语境"
    )
    assert _command_item_id("give @p minecraft:stone") is None, "非 item replace 命令不给语境"

    # uid 不得因语境漂移（`stable_key` 不含 hints）
    assert pick[0]["uid"] == detect_nbt(rel, plain, kind="dat")["entries"][0]["uid"], "重跑必须同 uid"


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
    print(f"PASS detect ({len(_CASES)} cases)")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
