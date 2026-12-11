"""NBT / 命令串的文本探测。

职责边界：

* `detect` 是**宽**的：凡疑似玩家可见文本一律建 `Entry`；`locate` 是**窄**的：
  查 `registry`，无重建器 ⇒ `loc = null` + `status = unsupported`（必须是正式条目）。
  例外：`Command` / `command` 的值**不具备命令形态**（作者把 SNBT / JSON 片段粘了进去）
  ⇒ `skipped / skip:nontext`（有 loc、不进 census）—— 那是「不是命令」，不是「未知命令」。
* 本模块只产出「条目 + 稳定键 + 面对象 + census + 失败清单」，**不写文件、不碰
  `classify` 的人工/保护判定**（`scan` 下一批调用 `classify.classify()` 定 `todo/kept/skipped`）。
  例外：`face` 空槽的 `why = face:empty-slot`与 `level.dat` 的
  `scope:level-dat`由本模块直接给出，因为它们是**结构性**归属而非内容判定。
* 身份三段 `uid` / `group_id` / `stable_keys`在本模块**建条目时立即写全**，
  不得延后（扫描期落盘）。

扫描顺序（id 稳定性的唯一来源）：

1. 同一文件内 NBT 树**深度优先**，同层键名**字典序**，数组按**下标升序**；
   `.mcfunction` 按文件内行序、行内按字面量出现顺序。
2. 局部计数器 `(source_file, pattern_key) -> hit_count`，`hit_no` 从 1 起；
   `line_key` 取 `cmdkit.skeleton_hash(行骨架)`，未识别命令取 `cmd:<首词小写>`，
   其余载体**不用计数器**。计数器是局部上下文，算完 id 即丢弃（稳定性边界）。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple

import book
import classify
import cmdkit
import entries
import packs
import nbt
import prefilter
import region
import registry
import sources

# --------------------------------------------------------------------------
# 载体键（14 条路由的键名集合；`Command` / `command` 两种形态都在册）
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
#: 1.13 之前的告示牌行键（`Text1`–`Text4`），语义等于 `front_text.messages[]` 的四槽。
#: **不能**并进 `TEXT_KEYS`：那个常量同时被 `text_display` 分支消费，混进去会
#: 把「文本展示实体只认 `text`」这条语义边界糊掉，也会让 `_handle` 的两条分支争同一键。
LEGACY_SIGN_TEXT_KEYS: Tuple[str, ...] = ("Text1", "Text2", "Text3", "Text4")
#: 语境化名字键：`Name` 只在下列父路径下才是「玩家可见的名字」。
#: 全局放开会命中 `Teams[].Name` / 实体 ID / 版本号，把机器标识送进翻译队列。
_CONTEXT_NAME_PARENTS = (
    re.compile(r"(?:^|\.)display$"),  # `…tag.display.Name`
    re.compile(r"(?:^|\.)data\.banners\[\d+\]$"),  # `data/minecraft/maps/*.dat` 的旗帜名
)
#: 旧格式键的放行下限：空槽、单字符、纯数字不建条目。
#: 旧 NBT 里 `Text1:""` 与 `Name:"3"` 极常见，不设下限会让它们占满队列。
_LEGACY_MIN_CHARS = 2
_NUMERIC_ONLY = re.compile(r"[-+]?\d+(?:\.\d+)?")
#: 整值被一层引号包住时，只认这两种引号。
_WRAP_CHARS: Tuple[str, ...] = ('"', "'")
COMMAND_KEYS: Tuple[str, ...] = ("Command", "command")
BOOK_LIST_KEYS: Tuple[str, ...] = ("pages",)
LIST_KEYS: Tuple[str, ...] = ("lore", "separator")


def _bare_key(name: str) -> str:
    """剥掉 `minecraft:` 命名空间。

    物品组件的键**在 NBT 里一律带命名空间**（`components:{"minecraft:lore":[…]}`），
    `LIST_KEYS` 里写的是裸键，于是 `minecraft:lore` 从来没命中过 —— 本图
    `data/command_storage_met.dat` 里那条 `A custom MET utility tool` 就是这么漏的
    （`NAME_KEYS` 早就同时列了两种写法，`LIST_KEYS` 漏了这一档）。
    """
    return name[len("minecraft:") :] if name.startswith("minecraft:") else name


#: 成书的作者字段。**必须**限定在成书内容复合之下才建条目 ——
#: `author` 是极常见的键名（书、模组数据、记分板存档都可能用），无条件建条目会
#: 把无关字符串送进翻译。实测基线里 `author` 0 条（此前没有任何分支认它）。
BOOK_AUTHOR_KEY = "author"

#: 每面**固定** 4 个槽。
FACE_SLOTS = 4

#: `level.dat` 唯一放行的字段（`scope_exempt` 的 `allow`）。
LEVEL_NAME = "LevelName"

#: `level.dat` 里**第二个**放行字段：Boss 栏名称（玩家可见，属必翻字段）。
#:
#: 判据按**路径段**（`nbt.parse_path`）而不是正则：id 本身可能带点
#: （`minecraft:ccf.project`），而含点的键名在 `field_path` 里是**带引号**的一段
#: （`Data.CustomBossEvents."minecraft:ccf.project".Name`）—— 正则按 `.` 切会在引号
#: 段上切错。`Name.text` / `Name.extra[i].text` 由 `_handle_scope` 下沉后的常规链路
#: 处理，不在这里重复列。
def _leveldat_bossbar_tail(path: str) -> List[str] | None:
    """`Data.CustomBossEvents` 之后的路段；不在该子树下返回 `None`。

    便宜的字符串前置判断先挡住绝大多数调用（`level.dat` 其余字段都走这里）。
    """
    if "CustomBossEvents" not in (path or ""):
        return None
    try:
        tokens = nbt.parse_path(path)
    except nbt.NbtError:
        return None
    head = tokens[:2]
    if head != ["Data", "CustomBossEvents"]:
        return None
    return [str(token) for token in tokens[2:]]


def _is_leveldat_bossbar_name(path: str) -> bool:
    """`Data.CustomBossEvents.<id>.Name` —— 恰好多一层 `Name`。"""
    tail = _leveldat_bossbar_tail(path)
    return tail is not None and len(tail) == 2 and tail[1] == "Name"


def _is_leveldat_bossbar_tree(path: str) -> bool:
    """`Data.CustomBossEvents` 本身或其下某个 id 的 compound。"""
    tail = _leveldat_bossbar_tail(path)
    return tail is not None and len(tail) <= 1


#: 语境判据常量。
CHAIN_SPAN = 3
BUCKET_SIZE = 5
NEIGHBOR_DY = 2
NEIGHBOR_DIST = 5
ENTITY_RADIUS = 8
FACE_TEXT_MAX = 36
CONNECT_WORDS: frozenset = frozenset(
    "and but or so to of the with which that then if when for in on at by from as".split()
)

#: 语境分隔前缀（三档）。
CONNECT_PREV = "↳上"
CONNECT_NEXT = "↳下"
NEAR_PREV = "↳邻"
BESIDE_PREV = "↳旁"

#: 不可解压、只原样保留的压缩类型。
UNSUPPORTED_COMPRESSION = (region.COMPRESSION_LZ4, region.COMPRESSION_CUSTOM)

#: `manifest.scan_failures[].reason` 的原因码前缀（解析失败 / 压缩契约）。
SCAN_PARSE = "SCAN_PARSE"

_WORD_SPLIT = re.compile(r"[\s,.;:!?…—]+")
_PUNCT_STRIP = "，。、；：？！…—·,.;:?!\"'()[]{}《》「」『』【】"
_PLACEHOLDER_UID = "0000000000000000"

#: `field_path` 中的数组下标。`walk()` 的 path 是**累积**的：进 TAG_LIST 子元素时拼
#: `path[index]`，进 TAG_COMPOUND 时 path 不变 —— 所以最后一个 `[n]` 就是「最近一次
#: 进入数组的下标」，与 `_walk_json()` 的 `slot` 语义一致。
_ARRAY_INDEX = re.compile(r"\[(\d+)\]")

#: `scoreboard.dat` 里「一条记录 compound」的父路径。
#: 只看路径，不依赖 source rel —— `data/minecraft/scoreboard.dat` 走的是 `dat` 形态，
#: `walk()` 的 path 从 `data.Teams[i]` 起算，两条族都落在这里。
#:
#: 注意：`DisplaySlots` 只表示「哪个 objective 正显示在哪个槽」，它**不决定**显示名会被
#: 谁打印 —— `objectives list` / `players get` 照样会打出没进槽位的显示名。可见性有三条
#: **互相独立**的证据：`DisplaySlots` 字段、`setdisplay` 命令、`objectives list` 命令，
#: 缺任何一条都会漏一批（见 `_OBJ_SETDISPLAY` / `_OBJ_LISTED` / `_DISPLAY_SLOTS_PATH`）。
_AUX_PARENT = re.compile(r"(?:^|\.)data\.(?:Teams|Objectives)\[\d+\]$")

#: 纯形态判据 —— snake_case 小写标识符（`killmonster` / `milk_bucket`）。
#: **只在 scoreboard 辅助键位置**生效，绝不进 `classify()` 的全局链。
_AUX_IDENT = re.compile(r"^[a-z][a-z0-9_]*$")

#: `Objectives[i]` 的父路径（**不含** Teams —— 队伍显示名的可见性另有
#: 口径，本条只处理 objective 显示名）。
_OBJECTIVE_PARENT = re.compile(r"(?:^|\.)data\.Objectives\[\d+\]$")

#: `scoreboard.dat` 的权威可见性字段 `data.DisplaySlots`：`<槽位名> → objective 内部名`。
#: 官方语义就是「当前正显示在界面上的记分板」，比「命令里有没有 `setdisplay`」可靠 ——
#: 后者只记录**改**的那一刻，存档里持久化的是这个字段。
_DISPLAY_SLOTS_PATH = re.compile(r"(?:^|\.)data\.DisplaySlots$")

#: `scoreboard objectives setdisplay <slot> [<objective>]` —— 被引用的
#: objective，其显示名玩家真的看得到（侧边栏 / 玩家列表 / 名牌下方）。命令可能嵌在
#: `execute … run` 后面，故只按词边界定位，不锚定行首。
_OBJ_SETDISPLAY = re.compile(
    r"(?:^|\s)scoreboard\s+objectives\s+setdisplay\s+(\S+)(?:\s+(\S+))?"
)

#: `scoreboard objectives list` 会把**全部** objective 的显示名打进聊天栏。
#: 只要全图出现过一次就把所有显示名当「可见」处理（保守方向：宁可多翻）。
_OBJ_LISTED = re.compile(r"(?:^|\s)scoreboard\s+objectives\s+list(?:\s|$)")

#: `scoreboard players list [<target>]` —— **带参数**时才逐条列出该 score holder 在每个
#: objective 上的分数，每行都要打 objective 的**显示名**；不带参数只列「有哪些 score
#: holder」，一个显示名都不打。两者只差一个参数，故必须分开判：按整体放行会把
#: 「不带参数」的常见写法也算成全图可见。
_PLAYERS_LISTED = re.compile(r"(?:^|\s)scoreboard\s+players\s+list\s+(\S+)")

#: `scoreboard players get <target> <objective>` —— 成功时回显「<显示名>: <分数>」。
#: 第二个位置参数才是 objective，第一个是 score holder（可能是选择器 / 名字 / `*`）。
#:
#: 只采**第二个**参数：采第一个会把玩家名当成 objective 名塞进引用名单。
#: 绝大多数调用被 `execute store result … run` 包住而不回显，但判据只能按「命令存在」
#: 判 —— 区分包不包 `store` 需要数据流分析，成本高且不可靠。
#:
#: 参数按 `\S+` 取，与 `_OBJ_SETDISPLAY` 同口径：objective 内部名含空格（需引号包裹）
#: 时会截到第一段，那个名字匹配不上任何 objective ⇒ 只是少判一条引用，方向保守（多翻）。
_PLAYERS_GET = re.compile(
    r"(?:^|\s)scoreboard\s+players\s+get\s+\S+\s+(\S+)"
)


def _is_scoreboard_source(rel: str) -> bool:
    """该 source rel 是否是记分板持久化文件（`data/minecraft/scoreboard.dat`）。"""
    return (rel or "").replace("\\", "/").endswith("scoreboard.dat")


def _strip_command_prefix(line: str) -> str:
    """剥掉命令前缀：前导空白 → 一个 `/` → 一个 `$`（宏行）。

    `.mcfunction` 里 `/scoreboard …` 与 `$scoreboard …` 都合法，而 `_OBJ_SETDISPLAY`
    的前缀是 `(?:^|\\s)scoreboard` —— `/` 与 `$` 占住了那个位置，不剥就整批漏采。
    只剥一层 `$`：`$$(cmd)` 这种整条由运行期决定的命令，内层仍是宏，采到也没有意义。
    """
    text = (line or "").lstrip()
    if text.startswith("/"):
        text = text[1:].lstrip()
    if text.startswith("$"):
        text = text[1:].lstrip()
    return text


#: 语言文件的 `loc.carrier`：这六个载体都不含语言文件，`packs.py` 自己就是重建器，
#: 所以这里用 `"lang"`（`registry.APPLIES_TO` 里也有这一档），不得往 `CARRIERS` 里塞
#: 第七个载体 —— 那会让 `DERIVED_KEYS` 从 14 变多（定死）。
LANG_CARRIER = "lang"

#: 数据包 JSON 的 `loc.carrier`：理由同上。把 `json_string` 的写回器登记为
#: 「命令结构重建，与存档共用 `cmdkit` 语法层」，而 JSON 里没有命令串 —— 它写的是
#: **纯字符串值**（`apply.BLOCK_LOCS`），所以重建器是 `apply.plan_json`。
JSON_CARRIER = "json"

#: JSON 文本键 →  显示宽度档（未列出的按 `"none"`：JSON 里没有渲染槽宽）。
JSON_WIDTHS: Dict[str, str] = {"title": "title", "subtitle": "subtitle"}

#: JSON 路径的键名分隔符与下标分隔符；含这些字符的键名无法用 `a.b[0].c` 表达，
#: 一律跳过（数据包的可译键从不含它们，见 `registry` 的键集合）。
_JSON_PATH_RESERVED = (".", "[", "]")


class DetectError(Exception):
    """探测参数或结构错误（不改入参、不写文件）。"""


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------


def _first_word(text: str) -> str:
    """命令首词（小写、去前导斜杠）；无词返回空串。census 的桶键。

    与 `cmdkit._detect()` / `check.known_prefixes()` 共用
    `registry.command_word()` 一份实现，避免首词归一化漂移。
    """
    return registry.command_word(text)


def _nearest_slot(field_path: str | None, fallback: int = 0) -> int:
    """NBT 载体 `slot` = path 里**最近的数组下标**（与 `_walk_json` 同口径）。

     的 `stable_key()` 把 `nbt_path` / `json_string` 路径里的 `[n]` 全剥掉，
    因此剥完之后的兄弟条目只能靠 `slot` 区分。JSON 链路（`_walk_json`）早就把
    `index` 往下传了；NBT 链路各发射点却把 `slot` 恒置 0 —— 同一 `.mca` 里的
    `Items[0].xxx` / `Items[1].xxx`、`Entities[0].CustomName` / `Entities[2]...`
    会算出一模一样的 `(source_file, stripped, 0)`，`make_uid()` 撞车，
    `validate_schema()` 抛 `SchemaError: uid 重复`，整轮 `scan` 零产物。
    同一 `.mca` 内**不同 chunk** 的同结构条目（`slot` 仍相同）由
    `stable_key` 中的 `chunk` 坐标分开，本函数只负责 chunk 内部的兄弟消歧。

    只解析**最后一个** `[n]`：复合标签递归时 path 不变，最后一个下标正是最近一次
    进入数组的下标；没有下标（如 `level.dat` 的标量字段）退回 `fallback`（0）。
    `face` 的 slot 是行号 0–3，走 `_build_face()` 直接 emit，
    **不经过本函数**；`line_key` / `cmd_*` / `loc = null` 三档同理。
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
    """`give` / `setblock` 走 SNBT 重建，其余命令族走组件重建。"""
    return "cmd_snbt" if family in ("give", "setblock") else "cmd_component"


#: bossbar 持久化文件的**唯一权威路径**。
#:
#: 26.3 里 bossbar 的持久化文件是 `data/minecraft/custom_boss_events.dat`，**不是**
#: plan 原文写的旧路径 `bossbars.dat`。字节码证据（`26.3-Fabric 0.19.5.jar`）：
#:
#: * `net/minecraft/server/bossevents/CustomBossEvents.class` 里的文件名常量是
#: `custom_boss_events`；全 jar 搜不到 `bossbars.dat`；
#: * `net/minecraft/server/bossevents/CustomBossEvent$Packed.class` 的 Codec 字段名
#: （静态初始化，顺序即原文）为
#: `Name / Visible / Value / Max / Color / Overlay / DarkenScreen / PlayBossMusic /
#: CreateWorldFog / Players`。**`Name` 是顶层字段名**（不是 `Name.translate`），
#: 但它是 `Component`，落 NBT 时会展开成组件形态。
#:
#: 实测（`data/minecraft/custom_boss_events.dat`）只有两个字符串字段：
#: `.data.minecraft:example.Overlay = 'notched_10'` 与
#: `.data.minecraft:example.Name.translate = 'text.example.robot_bossbar'`。
#: 即实测某图的 `Name` 已经是 `{translate: …}` 组件，`translate` 由 `cmdkit` 的
#: `NEVER_COLLECT_KEYS` 拦住（翻译键不得 patch）⇒ +0 条，这是**正确结果**。
#:
#: 真正需要覆盖的是作者直接写 `Name:{text:"…"}` 的形态 —— 见 `_BOSSBAR_TEXT_PATH`。
BOSSBAR_SOURCE = "data/minecraft/custom_boss_events.dat"

#: bossbar 记录里 `Name` 字段本身的路径终点：`data.<命名空间:id>.Name`。
#: 判据按**路径段**（`nbt.parse_path`），不按正则 —— id 可以带点
#: （`minecraft:ccf.render`），正则在引号段上切不开。
_BOSSBAR_NAME_TAIL = ("Name",)
#: `Name` 是组件容器时，其下的字面文本 `data.<命名空间:id>.Name.text`。
_BOSSBAR_TEXT_TAIL = ("Name", "text")


def _is_bossbar_source(rel: str) -> bool:
    """该 source rel 是否是 bossbar 的持久化文件（26.3 只有一条路径）。"""
    normalized = (rel or "").replace("\\", "/")
    return normalized.endswith(BOSSBAR_SOURCE)


def _aux_bossbar_key(rel: str, path: str, name: str) -> bool:
    """该 `TAG_STRING` 是否是 bossbar 持久化记录里的**玩家可见文本**。

    两道都要过：

    * **source rel** 必须是 `data/minecraft/custom_boss_events.dat` —— `Name` 这个名字
      在全图到处都有（`Teams[].Name` / `Objectives[].Name` / 实体 `CustomName` 的父键），
      只看键名会大面积误收，所以这一项必须靠 rel 收口；
    * **路径终点**命中两处之一：
      - `data.<命名空间:id>.Name` —— `Name` 直接存成字符串（非组件形态）；
      - `data.<命名空间:id>.Name.text` —— `Name` 是组件容器，其下的 `text` 才是字面。

    `Name.translate` **不算**：`translate` 是翻译键，翻它等于改坏指向（`cmdkit` 的
    `NEVER_COLLECT_KEYS` 也拦着），实测某图正是这一形态 ⇒ 预期 +0。
    """
    if not _is_bossbar_source(rel):
        return False
    if not (path or "").startswith("data."):
        return False
    try:
        tokens = nbt.parse_path(path)
    except nbt.NbtError:
        return False
    if not tokens or tokens[0] != "data":
        return False
    tail = tuple(str(token) for token in tokens[2:])
    if tail == _BOSSBAR_NAME_TAIL and name in registry.AUX_TEXT_KEYS["bossbar"]:
        return True
    return tail == _BOSSBAR_TEXT_TAIL


def _aux_scoreboard_key(path: str, name: str) -> bool:
    """该 `TAG_STRING` 是否是 `scoreboard.dat` 里的辅助文本键（`DisplayName` 等）。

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
    siblings: Mapping[str, nbt.Tag] | None,
    name: str,
    value: str,
    visibility_judged: bool = False,
) -> Tuple[str, str | None]:
    """`DisplayName` 的初判；`visibility_judged=True` 时一律交 `scan` 定 status。

    **Teams 档**（`visibility_judged=False`）：`DisplayName` 与内部 `Name` 逐字相同
    ⇒ `kept / shape:id`。依据是**身份**而不是形态 —— 队伍显示名没有权威可见性字段，
    值相同只能说明作者没另起标题。不能用全局「全大写 + 下划线 ⇒ ID」的正则，那会把
    玩家可见的 `EXAMPLE_TITLE` 一起保护成英文，正是要翻的真英文之一。

    **Objectives 档**（`visibility_judged=True`）：**不看值是否等于内部名**。值相同
    只说明作者没起标题，不说明它不在屏幕上 —— `DisplaySlots` 指向它、`setdisplay`
    引用它、或全图出现过 `objectives list`，玩家就真能看到（实测 `Hertz` 的 `wait`、
    `Sonicraft` 的 `animationtimer`、`Parkour Travel` 的 `Death_Count` 都是这种）。
    可见性由 `scan` 用那三条权威证据判，本函数不预判，一律 `todo`。

    反过来「值**不等于**内部名」是作者起了人话标题 —— 这是**可见**的强证据：标题
    就是写给人看的，作者没有理由给一个永远不上屏的 objective 起标题。此时同样返回
    `todo`，但 `scan` 那一层不会再把它算进「推断不可见」名单（判据在 `objective_displays`
    的 `titled` 字段上，见 `_emit` 处的收集分支）。

    第二档纯形态判据（snake_case 小写标识符）只覆盖「拿不到 `Name`」的场合。
    """
    if name != "DisplayName":
        return "todo", None
    if visibility_judged:
        # objective：可见性归 `scan._scoreboard_summary()`，这里不给结论。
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

    **边界**：只认裸的 `{"text": …}`，`fallback` / `raw` 一概不取 —— 解析器分不清
    哪个键才是玩家看到的，取错键会把不该翻的文本翻出来；不取时元素按原文放行，
    「漏检」与「误翻」之间取前者。两档写法的逐档精确变换没有权威依据，所以这里不做
    分档猜测，只按能解析出 `text` 就取、否则原样。

    **触发**：拿到 1.21.5 前后、且 `fallback` / `raw` 承载可见英文的夹具时，先补用例
    钉住两档差异，再扩这里的取键逻辑（边界同样记在 `references/limits.md`）。

    **不要与另外三处「组件文本」实现合并**：本处是旧档的最小实现（不认 `fallback` /
    `raw`），合并会改变旧档的检测召回；另三处口径见各自 docstring。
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
    """面文本摘要：`' '.join(非空槽).strip()[:36]`。"""
    texts = [str(item) for item in face.get("txt") or [] if str(item).strip()]
    return " ".join(texts).strip()[:FACE_TEXT_MAX]


#: 文本展示实体的实体类型（`_entity_id_of()` 去掉 `minecraft:` 之后的值）。
TEXT_DISPLAY_KIND = "text_display"

#: `obfuscated` 为真时该段文本是**乱码装饰**，翻了会毁效果 ⇒ `skipped`。
OBFUSCATED_WHY = "skip:obfuscated"

#: 组件 compound「有可显示文本」的判定键（任意一个存在即算）。
_COMPONENT_FALLBACK_KEYS = ("text", "extra", "with")


#: 物品身份指纹取这几个字段（`id` 决定是什么物品，其余决定「哪一款」）。
#:
#: 实测实况：518 条 `carrier=name` 里，同一原文分散在多个组的有 11 个，其中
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


#: 物品堆栈的**必要条件**（`count` / `Count` 之一）。
#:
#: 这条判据不能省：实体（`Entities[i]`）与方块实体（`block_entities[i]`）**也有 `id`**
#: （实体类型 / 方块实体类型），只按 `id` 判会把全图 400 条实体 `CustomName` 一起并组。
#: 实测：真物品堆栈是 `{count, Slot, id[, components]}`，实体是 `{id, CustomName, …}`，
#: 用 `count` 有无区分既准又零成本。
_ITEM_STACK_COUNT_KEYS: tuple = ("count", "Count")

#: `item replace <容器> with <id>[组件]` 里的物品 id（第三个语境来源）。
_ITEM_WITH = re.compile(r"\bitem\s+(?:replace|modify)\b[^\n]*?\bwith\s+(\S+)")


#: 指纹里**必须剔除**的「内容字段」。
#:
#: 指纹的语义是「这是哪一款物品」，不是「这个物品里装了什么」。同一款书装不同的页
#: 仍是同一款书（翻译时译名、术语要一致），所以页内容不能参与指纹 —— 否则
#: 「同款两本书」的指纹必然不同，在最常见的书本场景上完全失效。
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
    """**物品堆栈**的结构指纹；不是物品堆栈返回 `None`。

    判据（两道都要过）：① 有 `id` 且是字符串；② 有 `count` / `Count`（真物品堆栈的
    必备字段，实体与方块实体没有）。

    指纹 = `sha1(canon(该 compound 里 `_ITEM_FINGERPRINT_KEYS` 的值))[:12]`，
    其中 `components` / `custom_data` 走 `_item_signature()` —— **剔除可翻译内容**
    （书页、lore、display 名字）。不计入内容字段是必须的：同款书装不同的页仍是同一款，
    计进去会让每本书各自成组，在书本场景上完全失效（实测两本同款书指纹不同）。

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
    """物品栈的 `id`（`minecraft:stone_pickaxe`），不是物品栈返回 `None`。

    判据与 `item_fingerprint()` 同源（有字符串 `id` + 有 `count` / `Count`），只是这里
    要的是**可读的名字**而不是哈希：它要进 `hints.context` 给模型看，模型才能判断
    「这个名字属于哪件物品」（实测几百条 `minecraft:*` 物品的 `custom_name` / `lore`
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
    """`item replace … with <id>` / `item modify` 里给出的物品 id。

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


#: `text_display` 的 `line_width` 字段名（26.3 `Display$TextDisplay` 的 synched data）。
TEXT_DISPLAY_LINE_WIDTH = "line_width"


def _text_display_line_width(siblings: Mapping[str, nbt.Tag] | None) -> int | None:
    """取该展示实体实例的 `line_width`（像素），取不到返回 `None`。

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
    """同层 `obfuscated` 是 `TAG_BYTE` 且值为 1 ⇒ 该段是乱码装饰。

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
    """该字符串像不像一个**文本组件 JSON**（用于低置信兜底）。

    命中即建 `conf="low"` 条目 —— **不派发、不写回**，单列给人看（护栏在
    `translate` / `apply` / `report` 三处；口径是「未知键兜底 → 进 todo 但标低置信、
    默认不写回」，所以这里**不开放**派发）。

    判据（扩口径）：

    ① **对象形态**：首字符 `{`，`json.loads(..., strict=False)` 成功，非空 `dict`，
       且含 `text` / `extra` / `with` 任一键；
    ② **数组形态**（新增）：首字符 `[`，解析成功，非空 `list`，且**任一元素**是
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



def _is_name_key(name: str, path: str) -> bool:
    """该键是不是「玩家可见的名字」—— 全局名字键，或语境化 `Name`。

    语境化只认两处父路径（`_CONTEXT_NAME_PARENTS`）：`…display.Name`（旧容器物品名）
    与 `data.banners[n].Name`（旗帜名）。其它位置的 `Name`（队伍内部名、实体 ID、
    版本号）一律不认 —— 那些翻了会让命令或数据对不上号。
    """
    if name in NAME_KEYS:
        return True
    if name != "Name":
        return False
    parent = path.rsplit(".", 1)[0] if "." in path else ""
    return any(pattern.search(parent) for pattern in _CONTEXT_NAME_PARENTS)


def _legacy_text_ok(value: str) -> bool:
    """旧格式名字 / 告示牌行的放行下限：能解析成组件 JSON，或非空且非纯数字。

    旧 NBT 里 `Text1:""`（空槽）与 `Name:"3"`（编号）极常见；不设下限会让它们以
    `todo` 身份占满队列，挤掉真正的正文。
    """
    text = (value or "").strip()
    if len(text) < _LEGACY_MIN_CHARS:
        return False
    if is_component_json(text):
        return True
    return _NUMERIC_ONLY.fullmatch(text) is None


def _strip_wrapping_quote(value: str) -> Tuple[str, str] | None:
    """整值被**一层**引号包住 ⇒ 返回 `(内层, 引号字符)`；否则 `None`。

    `display.Name` 在旧图里存成 `'"a good potion"'`（字符串内容自带首尾双引号）：
    整串既不是组件 JSON、也不是干净的纯文本，不剥的话引号会被一起送去翻译，
    写回后变成 `"一瓶好药水"` 之外的奇怪形态。只剥一层。

    四个条件缺一不可：首尾同为 `"` / `'`；剥后非空；内层没有同种**未转义**引号；
    原串至少 3 字符（`'"'` 单字符本身是合法内容，不许剥）。
    """
    text = value or ""
    if len(text) < 3:
        return None
    head, tail = text[0], text[-1]
    if head != tail or head not in _WRAP_CHARS:
        return None
    inner = text[1:-1]
    if not inner.strip():
        return None
    escaped = False
    for char in inner:
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == head:
            return None
    return inner, head


def _unwrap_name_value(value: str) -> Tuple[str, str | None]:
    """名字键的「有效文本 + 外层引号字符」；没被整值包裹时原样返回。"""
    pair = _strip_wrapping_quote(value)
    return pair if pair is not None else (value, None)


def _name_value_allowed(name: str, value: str) -> bool:
    """名字键的放行条件：全局名字键不设下限，语境化 `Name` 过旧格式下限。

    下限对**剥引号后的内层**判 —— `'"3"'` 剥完是编号，不该以 `todo` 身份占队列。
    """
    if name in NAME_KEYS:
        return True
    return _legacy_text_ok(_unwrap_name_value(value)[0])


def _starts_continuation(text: str) -> bool:
    """①：「明显接续」= 首字符小写，或首词去标点后 ∈ `_CONNECT`。"""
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
        #: source 的**相对路径**（`data/minecraft/custom_boss_events.dat` 这类）。
        #:
        #: 与 `source_file` 语义相同（构造时两者都是 rel），但独立成一个**带默认值**的
        #: 形参：`_Context` 在 `detect` 里有三处构造点、测试夹具里还有若干处，加默认值
        #: 兜住旧调用，不让它们炸。判据只读 `source_rel`，不再依赖 `source_file` 的
        #: 具体含义 —— 将来若有调用方把 `source_file` 换成绝对路径也不会悄悄失效。
        self.source_rel = source_rel if source_rel is not None else source_file
        self.mc_band = mc_band
        self.level_dat = level_dat
        self.payload: dict = entries.new_payload()
        #: `group_id` → 整行命令（= 旧 `Entry.original_component`）。
        #: **不再逐条存进 `Entry`**：同一行命令被组内每个字面量各存一份，实测占单图
        #: 58% 体积；按组去重后仅 0.72 MB。落盘时由 `entries.save()` 写成
        #: `containers.json`，读回时 `entries.load()` 挂回每个 `Entry`
        #: 的 `original_component` —— 上层读点（`apply._lex_map` /
        #: `scan._is_runtime_override_command` / `validate._is_clear_predicate`）
        #: 看到的内存形态与旧版逐字节一致。
        self.containers: Dict[str, str] = {}
        self.faces: List[dict] = []
        self.face_links: List[Tuple[dict, List[dict]]] = []
        #: 四槽全空、未建条目的面数（`scan` 记进 `stats.scan.skipped_empty_faces`）。
        self.skipped_empty_faces = 0
        self.census: Dict[str, int] = {}
        self.scan_failures: List[dict] = []
        self.skipped_compression: List[dict] = []
        self.entities: List[Tuple[Tuple[int, int, int], str]] = []
        self.hits: Dict[str, int] = {}
        #: 当前所在的**物品栈**语境（`item=minecraft:stone_pickaxe`）。
        #: `walk()` 进到带 `id` + `count` 的 compound 时设上、出栈时还原（按嵌套恢复）；
        #: `emit()` 把它写进 `hints.context`，模型据此知道「这个名字是什么物品的」。
        #: 空串 = 不在物品栈里（绝大多数条目），与既有字节一致。
        self.current_item: str = ""
        #: 本文件里被选择器按名引用的实体名（`@e[name=…]` / `nbt={CustomName:…}`）。
        #: `scan` 把全图各文件的结果并成一份，交给 `classify` 判 `kept / coupled`。
        self.coupled_names: set = set()
        #: 全图可静态判定的「让 objective 显示名变成玩家可见」的证据：`setdisplay` 命令、
        #: 宏行内层、以及 `scoreboard.dat` 的 `DisplaySlots` 字段（最权威 —— 它记的是
        #: 存档里**当前正在显示**的槽位）。只有被引用的 objective，其 `DisplayName`
        #: 才会显示给玩家。注意它不覆盖 `objectives list` / `players get` 打印的那一批，
        #: 那一批由 `objectives_listed` / 「推断不可见」口径处理。
        self.objective_refs: set = set()
        #: 全图出现过 `scoreboard objectives list` ⇒ 所有显示名都会被打印。
        self.objectives_listed: bool = False
        #: `Objectives[i].DisplayName` 条目与它的 objective 内部名的对应关系，
        #: 每条形如 `{objective, text, field_path, uid}`。交给 `scan` 汇总成
        #: `manifest.scoreboard`，审计侧按同一份名单跳过（否则会被报成漏扫）。
        self.objective_displays: List[dict] = []
        #: 每个物品指纹组已占用的 `slot`（要求组内 slot 唯一）。
        self.item_slots: Dict[str, set] = {}
        #: 本书里**靠 `translate` 键显示**的页（书页不动，中文落在语言文件）。
        #: 每条形如 `{source_file, container, page, field_path, keys: [...]}`。
        #: 交给 `scan` 汇总成 `manifest.book_translate`，供报告审计「有多少 translate 页的
        #: 键在语言文件里查不到」。**不产出条目** —— 它没有可见字面，没东西可写回书页。
        self.book_translate: List[dict] = []
        #: `(条目, 该条目对应的 cmdkit 字面量)`。只收带 `array_start` 的
        #: （即命令里的组件数组元素），`finalize()` 靠它把「同一数组的连续片段」归组、
        #: 把整串写进 `hints.context`。
        self.array_pairs: List[Tuple[dict, Mapping[str, object]]] = []

    # -- 计数器 ---------------------------------------------------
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
        """登记这一行**选择器里**被按名引用的实体名。

        命令串有两个来源，**两个都必须走这里**：

        * `.mcfunction` 文本行 —— `scan_lines()`；
        * NBT 里的 `Command` / `command` 字段 —— `_build_command()`。

        首版只接了前者，于是「选择器耦合保护」在 `.mca` 的 `block_entities[x].Command`
        上完全失效（实测 21 条 `cmd_*` 条目**全部**来自 `.mca`，`.mcfunction` 里一条
        `CustomName` 选择器都没有）—— 与其它载体「一半路径没接上」的缺陷同型：
        门禁全绿但功能只覆盖了少数场景。

        采集必须与「这行有没有产出字面」无关：`_build_command()` 的
        `not literals` 早退分支后面也可能挂着带选择器的命令
        （例如 `execute as @e[nbt={CustomName:…}] run function x:y`）。
        """
        for coupled in cmdkit.selector_coupled_names(line):
            self.coupled_names.add(coupled)

    def _collect_objective_refs(self, line: str) -> None:
        """登记「这条命令让哪个 objective 的显示名变成玩家可见」。

        与 `_collect_coupled()` 同型，两个命令来源都必须走这里（`.mcfunction` 文本行与
        NBT 的 `Command`）；采集也与「这行有没有产出字面」无关 —— 必须在早退之前。

        四条命令各判各的：

        * `objectives setdisplay <槽> [<目标>]` —— `<槽>` 后面**没有**目标名表示清除该槽，
          不是引用；
        * `objectives list`（无参数，就这一种写法）—— 把**全部**显示名打印出来，故置
          全图放行标志；
        * `players list <目标>` —— 逐条列出该 score holder 在各 objective 上的分数，
          每行打显示名；
        * `players get <目标> <objective>` —— 成功时回显「<显示名>: <分数>」。

        `players list` **不带参数**时只列「有哪些 score holder」，一个显示名都不打，因此
        不能与 `objectives list` 同档处理 —— 那会把最常见的写法也算成全图放行。

        匹配前先剥命令前缀（前导空白 / 一个 `/` / 一个 `$`）：只改正则不够 ——
        `/scoreboard …` 与宏行 `$scoreboard …` 在 `.mcfunction` 里都合法，而正则的
        前缀是 `(?:^|\\s)scoreboard`，`/` 与 `$` 恰好占住了那个位置。
        宏变量 `$(obj)` 是运行期值，指向谁静态不可知 ⇒ 不采（按「未引用」处理，
        方向保守：多翻）。
        """
        probe = _strip_command_prefix(line)
        if _OBJ_LISTED.search(probe) or _PLAYERS_LISTED.search(probe):
            self.objectives_listed = True
        patterns = (
            # (正则, 目标名在第几个捕获组)
            (_OBJ_SETDISPLAY, 2),
            (_PLAYERS_GET, 1),
        )
        for pattern, group in patterns:
            for match in pattern.finditer(probe):
                name = (match.group(group) or "").strip().strip("\"'")
                if name and "$(" not in name:
                    self.objective_refs.add(name)

    # -- 条目 ---------------------------------------------------------------
    def _unique_item_slot(self, fingerprint: str, slot: int) -> int:
        """在**同一指纹组**内取一个未被占用的 `slot`。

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
        extra: Mapping[str, object] | None = None,
    ) -> dict:
        """`hints` 四件套（含按载体附加的 `width_px` / `item_fingerprint` / `wrap`）。

        可选字段都只在**真有值**时才写进去 —— 不写 `null`，这样既有条目的 `hints`
        字节不变，`cache_key` / `stable_key` 不被扰动。

        `context`：本条文本所在容器的语境。物品 `id` 由 `walk()` 沿子树下传
        （`item=minecraft:stone_pickaxe`），最终写进 `hints.context`。它进 `cache_key`
        （既定口径）⇒ 只让这批物品的组缓存失效；`stable_key` 不含 `hints`，`uid` 不漂。
        `extra`：调用方自带的附加标记（目前只有告示牌写回的 `wrap` / `wrap_char`）。
        它们既不在 `cache_key` 也不在 `stable_key` 里 —— 只影响写回形态。
        """
        hints: dict = {"segments": 1, "width": width, "terms": [], "context": context}
        if isinstance(width_px, int) and not isinstance(width_px, bool) and width_px > 0:
            hints["width_px"] = int(width_px)
        if isinstance(fingerprint, str) and fingerprint:
            hints["item_fingerprint"] = fingerprint
        if extra:
            hints.update(extra)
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
        hints_extra: Mapping[str, object] | None = None,
    ) -> dict:
        """建一条 `Entry`：先算稳定键→ `uid` → `group_id` → 校验 → 登记。

        `conf`（-2）：缺省 `"high"`；只有「内容启发式兜底」那条分支传 `"low"`。
        `width_px`：**逐实例**的像素行宽（`text_display` 的 `line_width`）。
        `hints.width` 只能取宽度档位名，装不下 105 / 140 / 200 这类实例值，所以单列一个
        可选字段；`layout.limit_of()` / `translate._hints_of()` / `validate._v3()` 都读它。
        """
        # 同指纹共组后，组内 `slot` 可能撞车（要求组内 slot 唯一）。
        # 只**在有冲突时**才往后挪，没冲突的条目保持原 slot ⇒ uid 变动面最小，
        # 且给定遍历顺序（同层键名字典序 + 区块升序）结果确定。
        #
        # **只在「本组确实是按指纹共组的 single 组」时才挪**：
        # `book` / `face` / 显式 `group_id`（书页、命令行）有自己的凑组规则，它们的
        # `slot` 是组内成员序号，绝不能被指纹改动 —— 否则同一箱子里两本
        # 内容不同的书会因「同 id + 同 count」共用一个指纹，页 slot 被从 0/0 挪成 0/1，
        # `uid` 全部漂移（实测 46 本书会集体换 uid，`translation` 缓存全部落空）。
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
            #: 整行命令**在内存里仍挂在条目上**（与 `containers` 同一个对象引用，
            #: 不额外占内存）—— 这样 `apply` / `validate` / `scan` / `report` 的读点
            #: 一行不改。落盘时 `entries.save()` 只写 `containers.json` 那一份，
            #: 条目本身不再序列化它。
            "original_component": original_component,
            "original": original,
            "hints": self._hints_of(
                width, width_px, fingerprint, self.current_item, extra=hints_extra
            ),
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
        # 整行命令按**组**记一次（不再挂进 `Entry`）。同一组内多次 `emit` 时
        # 以第一次写入的为准 —— 实测 `group_id` 与整行命令严格 1:1（1,718 组零冲突），
        # 后写不会覆盖出不同内容，`setdefault` 只是把这个不变量写死在代码里。
        if original_component:
            self.containers.setdefault(str(resolved_group), str(original_component))
        entries.append(self.payload, entry, pattern_key=pattern_key, hit_no=hit_no)
        return entry

    def result(self) -> dict:
        """统一返回形状（`detect_file` / `detect_nbt` 共用）。"""
        return {
            "entries": self.payload["entries"],
            "stable_keys": self.payload["stable_keys"],
            # 整行命令按组去重后的映射，由 `scan` 汇集进 `payload["containers"]`
            # 并随 `entries.save()` 落成 `containers.json`。
            "containers": dict(self.containers),
            "faces": self.faces,
            "census": dict(sorted(self.census.items())),
            "scan_failures": self.scan_failures,
            "skipped_compression": self.skipped_compression,
            "coupled_names": sorted(self.coupled_names),
            # objective 可见性三件套（跨文件并集后才判得出「谁没被引用」）。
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
        """深度优先遍历；同层键名字典序。

        `entity_kind`是**祖先实体类型**：`Entities[i]` 元素的 `id` 会带进整棵
        子树（`Passengers` 的递归未接这条链 —— 那是另一件事，本轮不动），这样
        `text_display` 的 `text` 能按载体发条目、并能读到同层 `obfuscated`。

        `line_width_of_entity`：`text_display` 的 `line_width` 是**实体层**的
        字段，而真正要发条目的字面在它的子 compound 里（`text.text` /
        `text.extra[i].text`）—— 走到那一层时 `line_width` 早已不是同层兄弟键。
        故必须像 `entity_kind` 一样**沿子树下传**，否则每个实例都只能回落默认 200，
        105 / 140 这类实例预算永远取不到（首版就是栽在这里）。
        """
        if tag is None or tag.type_id != nbt.TAG_COMPOUND:
            return
        own_pos = list(block_pos) if block_pos is not None else _block_pos_of(tag)
        entity_id = _entity_id_of(tag)
        if entity_id and own_pos is not None:
            self.entities.append((tuple(own_pos), entity_id))  # type: ignore[arg-type]
        kind = entity_id or entity_kind
        # 把本 compound 的同层兄弟键一并交给 `_handle()` ——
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
        # 实体层的 `line_width` 取一次，带进整棵子树。
        own_line_width = (
            _text_display_line_width(siblings)
            if kind == TEXT_DISPLAY_KIND and siblings is not None
            else None
        )
        line_width = own_line_width if own_line_width is not None else line_width_of_entity
        # 把本 compound 的指纹算一次（物品才有），随 `_handle()` 传给子条目。
        # 只在真的有 `id` 时才算 —— 绝大多数 compound 在这里零成本返回 `None`。
        fingerprint = item_fingerprint(dict(tag.value)) or item_fingerprint_of_parent
        # 物品 `id` 进 `hints.context`。进出栈成对（`finally` 还原），嵌套物品
        # （潜影盒 / 收纳袋里还有物品）各自用自己那一层的 `id`。
        previous_item = self.current_item
        own_item = _item_id_of(dict(tag.value))
        if own_item:
            self.current_item = f"item={own_item}"
        try:
            for name, child in sorted(tag.value, key=lambda item: item[0]):  # type: ignore[union-attr]
                child_path = nbt.join_path(path, name)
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

        if (
            name == "DisplaySlots"
            and child.type_id == nbt.TAG_COMPOUND
            and _is_scoreboard_source(self.source_rel)
            and _DISPLAY_SLOTS_PATH.search(path)
        ):
            # `DisplaySlots`：槽位 → objective **内部名**，官方语义是「正显示在界面上」。
            # 这是可见性的权威证据，必须进 `objective_refs`；槽位名与内部名都不翻、
            # 不建条目（后者是 ID）。必须排在下面所有分支之前：`DisplaySlots` 的子串
            # 一旦被通用字符串分支吃掉，这条证据就永远采不到。
            for _slot, target in child.value:
                if target.type_id == nbt.TAG_STRING and str(target.value):
                    self.objective_refs.add(str(target.value))
            return

        if name in SIGN_KEYS and child.type_id == nbt.TAG_COMPOUND:
            # `messages` 由 sign extractor 展开为 4 槽，不再按键名递归
            self._build_face(name, child, path, chunk, block_pos)
            return

        if child.type_id == nbt.TAG_STRING:
            value = str(child.value)
            obfuscated = _is_obfuscated(siblings)
            if value and _aux_bossbar_key(self.source_rel, path, name):
                # bossbar 持久化文本（26.3 在 `custom_boss_events.dat`）。
                # 载体取 `name`（这是「一条显示名」的语义位，与实体 `CustomName` 同档）；
                # 宽度取 `none` —— boss 栏的宽度由客户端按屏幕伸缩，不套 `title` 那档
                # 固定像素预算，套了会给出错误的 V3 判据。
                self._emit_simple(
                    value, path, chunk, block_pos, carrier="name", width="none"
                )
            elif value and _aux_scoreboard_key(path, name):
                # `scoreboard.dat` 的辅助文本键（`Teams[]` / `Objectives[]` 的
                # `DisplayName` 等）。必须排在既有链**之前** —— `DisplayName` 不在
                # `NAME_KEYS` / `TEXT_KEYS` 里，走不到下面任何一条分支（现状 0 条）。
                # objective 的显示名算一次，两个地方都用 —— 不许算第二遍，两处结论
                # 一旦分叉，`objective_displays` 里记的 status 就和条目本身的 status 打架。
                is_objective = name == "DisplayName" and bool(
                    _OBJECTIVE_PARENT.search(path.rsplit(".", 1)[0] if "." in path else "")
                )
                status, why = _aux_id_status(
                    siblings, name, value, visibility_judged=is_objective
                )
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
                if is_objective:
                    # objective 显示名要能被「有没有被 setdisplay / DisplaySlots
                    # 引用」这条判据认出来，所以把它的内部名一起带上去 ——
                    # 引用写在命令里，命中的是内部名。
                    internal = _sibling_string(siblings, "Name")
                    if internal:
                        self.objective_displays.append(
                            {
                                "objective": internal,
                                "text": value,
                                "field_path": path,
                                "uid": str(entry.get("uid") or ""),
                                "status": status,
                                # 作者起了人话标题（值与内部名不同）⇒ 这张 objective
                                # 是**给人看的**，Scan 侧不许再按「没人引用」判它不可见。
                                # 判据放在这里而不是 `_aux_id_status()`：那里只决定
                                # status，而「可见」与「该翻」在本工具里是两件事。
                                "titled": internal != value,
                            }
                        )
            elif entity_kind == TEXT_DISPLAY_KIND and name in TEXT_KEYS and value:
                # 文本展示实体单独一档载体；`obfuscated` 是乱码装饰 ⇒ 不翻。
                # 渲染预算按**实例**的 `line_width`（26.3 实测 200/200/140/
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
            elif _is_name_key(name, path) and value and _name_value_allowed(name, value):
                # 物品名带结构指纹 ⇒ 同款物品共用一组（译名一致）。
                # 全局名字键（`CustomName` / `custom_name` …）行为不变；语境化 `Name`
                # （旧容器 / 旗帜）额外过一道下限，空槽与纯数字不建条目。
                #: 整值被一层引号包住时只发内层，`hints.wrap` 记原形态供写回补。
                name_text, wrap_char = _unwrap_name_value(value)
                self._emit_simple(
                    name_text,
                    path,
                    chunk,
                    block_pos,
                    carrier="name",
                    width="name",
                    fingerprint=fingerprint,
                    hints_extra=(
                        {"wrap": "quote", "wrap_char": wrap_char}
                        if wrap_char is not None
                        else None
                    ),
                )
            elif name == BOOK_AUTHOR_KEY and value and book.is_book_content_path(path):
                # 成书 `author` 是纯字符串（两个版本都是），此前走不到
                # 任何分支 —— 实测 0 条。载体取 `name`（「一个人名」的语义位，与实体 /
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
                # 物品的显示文本有两种落地形态 ——
                #   ① 直给字符串：`components:{"minecraft:custom_name":"Blade"}`；
                #   ② **组件 compound**：`components:{"minecraft:custom_name":{text:"Blade"}}`
                #      （26.3 实测形态，字面在 `…custom_name.text`，走的就是本分支）。
                # 首版只给 ① 传了 `fingerprint`，② 丢指纹 ⇒ 同款物品的组件形态名字面
                # 各自成组，指纹聚类在最常见的那条路径上静默失效（与上一条同型：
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
            elif name in LEGACY_SIGN_TEXT_KEYS and _legacy_text_ok(value):
                # 1.13 之前的告示牌四行（`Text1`–`Text4`）：纯字符串，语义等同
                # `front_text.messages[]`。显式单列分支、不并进 `TEXT_KEYS`
                # —— 那里同时被 `text_display` 消费。载体取 `text`（与告示牌正文同档）。
                self._emit_simple(
                    value, path, chunk, block_pos, carrier="text", width="none"
                )
            elif name in COMMAND_KEYS:
                self._build_command(value, path, chunk, block_pos)
            elif value and is_component_json(value):
                # 内容启发式兜底 —— 白名单外的键上挂着一个文本组件 JSON。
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
                # 两本书的页序号仍各自从 0 起，不会被挪动。
                #
                # `translate` 页**不建条目**（它没有可见字面），但必须记账 ——
                # 那类页的中文落在资源包 `zh_cn.*`，若语言文件里没有同名键，玩家切到
                # 简体中文仍是英文。`book_translate` 就是给 `manifest` / 报告对账用的。
                self._collect_book_translate(path, child)
                self._emit_book(
                    _page_texts(child),
                    path,
                    chunk,
                    block_pos,
                    single=False,
                    fingerprint=fingerprint,
                    # 交互页要逐槽建条目：判定（页里有没有事件、槽拆不拆得开）在
                    # `book` 侧，这里只把页 Tag 递进去。
                    pages=child.value.items,  # type: ignore[union-attr]
                )
                self._emit_book_hovers(child, path, chunk, block_pos)
                return
            if _bare_key(name) in LIST_KEYS and any(_string_items(child)):
                # 只有**字符串元素**的 list 走 `_emit_list`（一个元素一条）。
                # 元素是组件 compound 时（`minecraft:lore:[{text:"…"}]`，26.3 的物品
                # 描述）必须落回下面的通用递归：那条路径会走到 `text` 叶子上，仍带着
                # 物品指纹；用 `_emit_list` 会把复合元素折成空串、整条 lore 静默消失
                # （`case_p1e_fingerprint_reaches_nested_literal` 咬的正是这一处）。
                #
                # `lore` 的字面在 `Items[i].components.minecraft:lore[k]`，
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
        """`level.dat` 边界：**只放行两个玩家可见名称字段**，其余一概不建。

        放行清单：`LevelName`（世界名）与 `Data.CustomBossEvents.<id>.Name`（Boss 栏名）。

        早先的实现是「`LevelName` 之外一律 skipped 但仍建条目」，本意是留痕。实测回归
        证明这笔留痕只有坏处：`Data.WorldGenSettings` / `Data.Player.attributes[*]`
        / `*.dimension` 这些纯游戏语义字段在 `entries.json` 里刷出 32 条 skipped，
        `scan` 计数看着变多、报告里看不出任何有用信息；更要紧的是它们**进了条目表**，
        哪天 `classify` 的链变了（新增一条「不像 ID ⇒ 待翻」的判据）就会送翻、写回，
        直接违反 「除此之外 `level.dat` 的语义数据不得改」。

        不建条目不等于漏扫：`audit` 是独立再读源文件对账的，它不查条目表，真有可见英文
        照样进 A 桶。所以这里只需管住「该翻的那一个字段」。

        **放行第二个字段：Boss 栏名称**（`Data.CustomBossEvents.<id>.Name`）。
        「记分板 / Boss 栏 / 地图名」属必翻，而 `level.dat` 只许改「世界名这类
        **玩家可见名称**」—— Boss 栏名正是玩家可见名称，不属于被保护的
        游戏语义。它和 26.x 的 `custom_boss_events.dat` 同语义，那条路径早已覆盖
        （`_aux_bossbar_key()`），`level.dat` 里这一份却从来没认过：本图 2 条
        `Path Name: ` / `Rendering frame: ` 因此从未建条目（审计 A 桶）。
        """
        if child.type_id == nbt.TAG_STRING and name == LEVEL_NAME:
            self._emit_simple(
                str(child.value), path, chunk, block_pos, carrier="text", width="none"
            )
            return
        if not _is_leveldat_bossbar_name(path):
            # 还没到 `Name`：只在 `CustomBossEvents` 子树里继续下钻（`scope=True`
            # 照旧，其它字段仍走本函数的「一概不建」）。
            if child.type_id == nbt.TAG_COMPOUND and _is_leveldat_bossbar_tree(path):
                self.walk(child, path, chunk, block_pos, scope=True)
            return
        # `Name` 有两种形态：组件 compound（`Name.text` + `Name.extra[i].text`，
        # 26.3 实测）与纯字符串。组件形态**下沉到常规链路**（`scope=False`）——
        # `Name.text` 会命中 `TEXT_KEYS` 分支，`Name.color` 之类落不到任何文本分支，
        # 不新造第二套组件遍历。
        if child.type_id == nbt.TAG_COMPOUND:
            self.walk(child, path, chunk, block_pos, scope=False)
            return
        if child.type_id == nbt.TAG_STRING and str(child.value).strip():
            self.emit(
                original=str(child.value),
                loc={"type": "nbt_path", "carrier": "name"},
                width="none",
                field_path=path,
                slot=0,
                chunk=chunk,
                block_pos=block_pos,
                group_type="single",
            )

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
        hints_extra: Mapping[str, object] | None = None,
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
            hints_extra=hints_extra,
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
        """`list` 载体（`lore` / `separator`）：每个字符串元素一条，各自成组。

        `fingerprint`：`lore` 的典型位置是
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
        """登记本书里**靠 `translate` 键显示**的页。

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
        pages: Sequence[nbt.Tag] | None = None,
    ) -> None:
        """`book` 载体（`raw` / `pages`）：整本同组、`group_id` 不含 slot。

        `fingerprint`必须从物品栈下传：书页字面在
        `Items[i].components["minecraft:written_book_content"].pages[j]`，指纹在
        `Items[i]`。`pages` 命中 `BOOK_LIST_KEYS` 后**直接走本函数、不经过 `walk`
        递归**，所以指纹只能经参数带进来 —— 不传的话书页永远拿不到指纹，
        「同一本书出现在 100 个箱子里」就退化成 100 个组各自翻译一遍。

        `width`：页文本默认 `"book"`（每页 14 行、由 `apply` 拆溢出页）。
        参数化的理由是 `raw` 这一支同时承载**书名**（`title: {raw: "书名"}`）——
        书名有自己的 32 字符上限与 `title` 宽度档，将来要单独给它判宽度时不必再
        复制一份本函数。**当前一律传默认 `"book"`**：改 `hints.width` 会改
        `stable_key` ⇒ 既有书名条目全部换 `uid`、译文缓存全落空，不值得。

        `pages`：页 Tag 列表（与 `texts` 下标对齐）。**只有**「`extra` 里某一槽既带字、
        又挂点击 / 悬停」的页才用它（判据是 `book.page_needs_per_slot()`）—— 那类页
        整页压平会把按钮的字清空、按钮变隐形，所以改成「一槽一条」
        （`field_path = <页路径>.<槽标签>`，`loc.page_ref` 记页级可见文本供事后定位）。
        其余页仍是一条，`pages` 可以不传。

        `slot` 在整本书里**连续编号**（按实际发出的条目顺序），不是「页号」也不是
        「页内槽号」：`entries.check_group_collision()` 要求组内 `slot` 唯一，用页内
        槽号会让不同页的 0 号撞车、整组被判 `unsupported`。没有交互页的书，编号与
        原先的 `enumerate(kept)` 完全一致（uid 不漂）。
        """
        if single:
            if not texts or not texts[0]:
                return
            group_kwargs = self._book_group_kwargs(path, block_pos, chunk)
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

        #: `(field_path, 原文, 页级可见文本 or None)`；页级条目第三项为 `None`。
        planned: List[Tuple[str, str, str | None]] = []
        for index, text in enumerate(texts):
            if not text:
                continue
            page = pages[index] if pages is not None and index < len(pages) else None
            slots: List[Tuple[str, str]] = []
            if page is not None and book.page_needs_per_slot(page):
                slots = book.slot_texts(page)
            if not slots or len(slots) < 2:
                # 拆不开（裸字符串页 / 含空键）或本来只有一槽 ⇒ 仍走整页：
                # 压平只清「首槽之后的槽」，单槽页没有可清的东西，而整页路径还带着
                # 「超长译文拆溢出页」这项能力。
                planned.append((f"{path}[{index}]", text, None))
                continue
            for label, slot_text in slots:
                if not slot_text:
                    continue
                planned.append((f"{path}[{index}].{label}", slot_text, text))

        if not planned:
            return
        group_kwargs = self._book_group_kwargs(path, block_pos, chunk)
        group_id = entries.make_group_id("book", source_file=self.source_file, **group_kwargs)
        for slot, (field_path, text, page_ref) in enumerate(planned):
            loc: dict = {"type": "nbt_path", "carrier": "book"}
            if page_ref is not None:
                loc["page_ref"] = page_ref
            self.emit(
                original=text,
                loc=loc,
                width=width,
                field_path=field_path,
                slot=slot,
                chunk=chunk,
                block_pos=block_pos,
                group_id=group_id,
                fingerprint=fingerprint,
            )

    def _emit_book_hovers(
        self,
        tag: nbt.Tag,
        path: str,
        chunk: Sequence[int] | None,
        block_pos: Sequence[int] | None,
    ) -> None:
        """书页里的**悬停提示**逐条建条目（`carrier = "book_hover"`）。

        `hover_event` 的字不在页面上，必须悬停才看到（笑点 / 注释），`_page_texts()`
        永远抽不到它 —— 实测同图 105 处、其中 40 处是纯英文。不建条目就只能靠
        `audit` 报 A 漏扫，没有正规补条目口。

        **`translate` 页整页跳过**：那类页书页必须零字节改动，`hover_event` 也一样
        （改它同样改写书页）。

        每条**独立成组**（`group_type="single"`）：这些提示互不相邻、各自是一句短话，
        没有「同页一起翻」的必要；`group_id` 由稳定键自建。`loc.page_ref`（该页扫描时的
        可见文本）**只作定位线索**，便于事后判断「这条提示当时挂在哪一页」，
        不进 `stable_key`、不进请求体、也不作为写回定位依据（页下标漂移由 `apply` 按值比对解决）。

        `slot` 取该页内 hover 的序号（同一页两处 hover 也不会重号）；不传指纹 ——
        指纹只用来给 `single` 组做槽位去重，而这里的路径本身已唯一，传了反而让
        `slot` 随扫描顺序漂移、连带 `uid` 漂移。
        """
        if tag is None or tag.type_id != nbt.TAG_LIST:
            return
        for index, item in enumerate(tag.value.items):  # type: ignore[union-attr]
            if book.page_kind(item) == "translate":
                continue
            page_text = book.visible_text(item)
            for slot, (relative, text) in enumerate(book.hover_slots(item)):
                self.emit(
                    original=text,
                    loc={
                        "type": "nbt_path",
                        "carrier": "book_hover",
                        "page_ref": page_text,
                    },
                    width="none",
                    field_path=f"{path}[{index}].{relative}",
                    slot=slot,
                    chunk=chunk,
                    block_pos=block_pos,
                    group_type="single",
                )

    def _book_group_kwargs(
        self, path: str, block_pos: Sequence[int] | None, chunk: Sequence[int] | None
    ) -> dict:
        """`book` 稳定前缀：`block_pos` 优先，否则退到去掉下标的前缀路径。

        `block_pos` 分支必须**同时**带回 `field_path` —— 同一个箱子 / 村民里可以
        放多本书（`Items[0]` / `Items[1]` / `Recipes[0]`），只有 `block_pos` 时两本书
        会共用一个 `group_id`，随后被撞组处置静默标成 `unsupported`。容器下标由
        `entries._book_prefix()` 里的 `_book_container_path()` 取（单一来源），这里只
        负责把路径传下去。

        退化分支要把 `chunk` 一起带上：实体成书在 `Entities[0]`，同一个 `.mca` 里
        **不同 chunk 的同名路径是两本不同的书**，不带上就是页 0 撞组（实测 5 本成书
        落在 5 个 chunk 上，撞组后整盘中止）。`chunk is None` 时传 `None`，
        `entries._book_prefix()` 会保持旧组键。
        """
        if block_pos is not None:
            return {"block_pos": list(block_pos), "field_path": path}
        return {"field_path": path, "chunk": list(chunk) if chunk is not None else None}

    def _build_face(
        self,
        side: str,
        tag: nbt.Tag,
        path: str,
        chunk: Sequence[int] | None,
        block_pos: Sequence[int] | None,
    ) -> None:
        """每面**固定 4 条**，空槽也建条目（`why = face:empty-slot`）。

        唯一例外：四槽全空的面不建条目（见下方空面瘦身，`skipped_empty_faces`）。
        26.3 一行是 `Component`（`TAG_Compound` 文本组件），不再假定为
        `TAG_String`。可见文本由 `nbt.component_text_tag()` 解析（`text` / 空键
        `""` 子字段）；`translate` 等无可见字面量的组件按**空槽**处理，翻译键
        不得 patch；`field_path` 仍指向 `…messages[N]`，身份三段
        （`uid` / `group_id` / `stable_key`）、稳定键分档、四槽分组一律不变。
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

        # 四槽全空的面不建条目（实测 85% 的条目是这种空槽）。**面必须照旧 append**：
        # `_assign_contexts` 用全部面建空间索引，删掉会让邻近有字牌子的 context 变化，
        # 而 context 进 `group_cache_key` ⇒ 已付费的组缓存整体失效。
        # 只删整组、绝不逐槽删：混合组里空槽承载长译文分布与 `messages[n]` 的位置身份。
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
        """`Command` / `command` 的值是另一条命令，必须下钻。"""
        if not value.strip():
            return
        if not cmdkit.is_command_shaped(value):
            # 「不是命令」的 `Command`：作者把 SNBT / JSON 片段粘进了这个键（实测
            # chunk [23,29]：`{Items:[{Slot:13b,…}`）。它不可能被执行，也不可能是
            # 玩家可见文本。：仍是正式条目（有 loc、有 field_path），只是**不该翻**
            # ⇒ `skipped / skip:nontext`，不判 `unsupported`（那个桶是「未知命令」，
            # 专门留给补登记表）。**不进 census**：census 数的是命令首词。
            # `loc.type` 取 `nbt_path` 而非 `cmd_component`：后者按「行身份」取稳定键，
            # 必须带 `pattern_key` / `hit_no`（= 进 census），正是这里要避开的。
            self.emit(
                original=value,
                loc={"type": "nbt_path", "carrier": "command"},
                width="none",
                field_path=path,
                slot=_nearest_slot(path),
                chunk=chunk,
                block_pos=block_pos,
                group_type="single",
                status="skipped",
                why="skip:nontext",
            )
            return
        # 选择器耦合名与「这行有没有字面」无关，必须在任何早退之前采集。
        self._collect_coupled(value)
        # objective 引用同理 —— 引用行往往没有可翻字面（`setdisplay sidebar foo`），
        # 等 `literals` 判完再采就永远采不到。
        self._collect_objective_refs(value)
        scan = cmdkit.scan_line(value)

        # 叙事句：作者把整句台词写进 `Command`（实测 `I WILl Be LEAVINg NOw!` 等
        # 10 条）。首词 `I` / `HELLo` 落在命令 token 字符集内 ⇒ 会被当命令下钻、判
        # `unsupported`，而它既不会被执行也不是可见文本。只在**已登记族之外**
        # （`scan` 不认识）才判散文 —— 否则 `say hello THERE` 这类正常命令会被误杀；
        # 也必须在 `count_command()` 之前，否则 census 会多出 `i` / `hello` 等假前缀。
        if not scan["recognized"] and cmdkit.looks_like_prose(value):
            self.emit(
                original=value,
                loc={"type": "nbt_path", "carrier": "command"},
                width="none",
                field_path=path,
                slot=_nearest_slot(path),
                chunk=chunk,
                block_pos=block_pos,
                group_type="single",
                status="skipped",
                why="skip:nontext",
            )
            return

        first = self.count_command(value)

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
        # 第三个来源：`item replace … with <id>` —— 命令里给的物品名同样要进
        # `hints.context`（这条命令的 `custom_name` / `lore` 属于哪件物品，只有这里知道）。
        previous_item = self.current_item
        command_item = _command_item_id(value)
        if command_item:
            self.current_item = f"item={command_item}"
        try:
            for literal in literals:
                entry = self.emit(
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
                #: 组件数组元素（`custom_name=[…]` / `CustomName:[…]`）记下来，
                # `finalize()` 按数组归组后把整串写进 `hints.context`。
                if isinstance(literal.get("array_start"), int):
                    self.array_pairs.append((entry, literal))
        finally:
            self.current_item = previous_item

    # -- 命令文本行（`.mcfunction`） ---------------------------------------
    def scan_lines(self, text: str, width_map: Mapping[str, str] | None = None) -> None:
        """逐行 `cmdkit.scan_line`；空行 / 注释行不建条目。"""
        overrides = dict(width_map or {})
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            # 把这一行选择器里被按名引用的实体名登记下来（`scan` 再交给 `classify`）。
            self._collect_coupled(line)
            # objective 引用（`setdisplay` / `objectives list`）同样逐行采集。
            self._collect_objective_refs(line)
            scan = cmdkit.scan_line(line)

            # 叙事句行：与 NBT 的 `Command` 同口径落 `skipped / skip:nontext`（不是
            # `unsupported`）。`pattern_key` 用 `prose:` 另开命名空间，别混进 `cmd:`
            # 的行骨架统计；也不调 `count_command()`，census 不数散文。
            if not scan["recognized"] and cmdkit.looks_like_prose(line):
                pattern_key = f"prose:{_first_word(line) or ''}"
                hit_no = self.bump(pattern_key)
                group_id = entries.make_group_id(
                    "line", source_file=self.source_file, skeleton=pattern_key, hit_no=hit_no
                )
                self.emit(
                    original=stripped,
                    loc={"type": "line_key", "carrier": "command"},
                    width="none",
                    field_path=f"line[{lineno}]",
                    slot=0,
                    group_id=group_id,
                    pattern_key=pattern_key,
                    hit_no=hit_no,
                    status="skipped",
                    why="skip:nontext",
                    original_component=stripped,
                )
                continue

            first = self.count_command(line)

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
                # 「族认得、字面量为 0」有两种：族本身没有文本载体（`data modify
                # storage … set value …`），与**载体键没登记**（对话的 `line1` /
                # `line2`、`$` 宏行里的 tellraw）。后者原先被这一行静默吞掉 ——
                # 本图 2009 处对话文本就是这么漏的，审计侧却一直报 A 桶漏扫。
                # 现在只要有「审计侧判得出该翻」的可见文本，就建 `unsupported`
                # 条目让第 1 道闸门卡住：宁可卡住要人补 registry，也不静默跳过。
                self._note_unregistered(stripped, lineno, first)
                continue

            pattern_key = cmdkit.skeleton_hash(scan["skeleton"])
            hit_no = self.bump(pattern_key)
            group_id = entries.make_group_id(
                "line", source_file=self.source_file, skeleton=pattern_key, hit_no=hit_no
            )
            for literal in literals:
                key = str(literal["key"] or "")
                width = overrides.get(key, str(literal["width"]))
                #: `.mcfunction` 一律 line_key（按行身份重建整行）
                entry = self.emit(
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
                if isinstance(literal.get("array_start"), int):
                    self.array_pairs.append((entry, literal))

    # --  语境 -----------------------------------------------------------
    def _note_unregistered(self, line: str, lineno: int, first: str) -> None:
        """`recognized` 且 0 条已收字面量：把「有可见文本却没载体」的行记成 `unsupported`。

        **绊线不能复用审计侧抽取**：`audit.command_texts()` 现在是
        `cmdkit.scan_line()` 的薄封装，拿它当「独立第二意见」等于让同一份实现自己证明
        自己 —— 提取层没收的，绊线也必然看不见。

        改用 `cmdkit.loose_texts()`：对**同一行原文**按「引号串 + 文本键名」做一次
        **不认识的写法也能收**的宽松扫描，再过 `judge()` 确认「确实像玩家可见英文」。
        它与 `scan_line()` 的分歧点只有一处、且有方向性：`scan_line()` 按已登记的族与
        键表**严格**收（宁缺），`loose_texts()` 不看族与键表（宁滥）。前者漏的正是后者
        多出来的 —— 这就是「绊线」的全部作用，不需要也不该是第二套完整实现。

        `judge()` 在这里不构成自证：它判的是**文本形状**（该不该翻），与「提取层收没
        收到」是两件不同的事，恰恰要用前者去否证后者的遗漏。

        `why` 分两档，处置路径不同：
        * `carrier:unregistered` —— 载体键没登记，去补 `registry`（本图对话的 `line1/line2`）；
        * `carrier:macro-line` —— `$` 宏行**仍然**没解析出字面量：内层首词由运行期决定
          （`$$(cmd)` / `$(thecommand)`）、内层命令未登记，或可见文本整条挂在宏变量上
          （`{text:"$(x)"}` 由 `_collect()` 剔掉）。`$tellraw` 这类内层能解析的宏行已经
          走正常条目，落不到这里。
        """
        import audit  # 局部导入：audit 的依赖面很宽，放模块级会把加载顺序耦死

        path = f"line[{lineno}]"
        hits = [
            text
            for text in cmdkit.loose_texts(line, skip_holders=audit.TECH_KEYS)
            # 绊线只认**句子**（≥2 个 ASCII 词）。为什么不直接用 `judge()` 一档到底：
            # `judge()` 的词数门是 1（审计清单不得漏单单词 UI 文案），拿它当
            # 绊线会把机器标识的单单词值全判成漏扫 —— 实测本图 447 行全是假缺陷。
            # 绊线要发现的是「整句可见英文没建条目」，那一档必然 ≥2 词；
            # 单单词该不该翻交审计清单与人工，不在这里卡闸门。
            if classify.visible_english(text, 2) and audit.judge(text, path) is None
        ]
        if not hits:
            return
        why = (
            "carrier:macro-line"
            if cmdkit.is_macro_line(line)
            else "carrier:unregistered"
        )
        pattern_key = f"cmd:{first}" if first else "cmd:"
        hit_no = self.bump(pattern_key)
        self.emit(
            original=line,
            loc=None,
            width="none",
            field_path=None,
            slot=0,
            group_type="single",
            status="unsupported",
            why=why,
            pattern_key=pattern_key,
            hit_no=hit_no,
            original_component=line,
        )

    def finalize(self) -> None:
        """收完所有面后统一算 `hints.context`，最后过 `entries` 的 schema 自检。"""
        self._assign_contexts()
        self._assign_line_contexts()
        entries.validate_schema(self.payload)

    # --  命令行语境 ---------------------------------------------
    def _assign_line_contexts(self) -> None:
        """给命令族条目补两类语境：同一数组的连续片段、打字机逐字帧。

        两者都只写 `hints.context`：它进 `cache_key`（换语境自动失效旧译文）、
        不进 `stable_key`（`uid` 不漂），也不改任何闸门判据。
        """
        self._assign_array_contexts()
        self._assign_typewriter_contexts()

    def _assign_array_contexts(self) -> None:
        """同一数组里的多条片段，把「按顺序拼接」的整串告诉每一条。

        形态：`custom_name=[{"text":"Ancient"},{"text":" Silver"},{"text":" Long"},
        {"text":" Sword"}]` —— 四条各自成条目、请求里互不可见，模型就会把整个名字压进
        前几条、末条留空（实测 `item/open_box.mcfunction:4`）。拼好的整串一给，模型才
        知道该按槽位分布落字。串超过 200 字不写（成书页 / 长 lore 拼起来没意义且撑请求）。
        """
        groups: Dict[Tuple[object, object], List[Tuple[dict, Mapping[str, object]]]] = {}
        for entry, literal in self.array_pairs:
            groups.setdefault((entry.get("field_path"), literal.get("array_start")), []).append(
                (entry, literal)
            )
        for members in groups.values():
            if len(members) < 2:
                continue
            members.sort(
                key=lambda pair: int(pair[1].get("slot") or 0)  # type: ignore[arg-type]
            )
            joined = "".join(str(pair[1].get("text") or "") for pair in members)
            if not joined.strip() or len(joined) > 200:
                continue
            note = f"同一名称/同一行的连续片段（按顺序拼接）：{joined}"
            for entry, _literal in members:
                _append_context(entry, note)

    def _assign_typewriter_contexts(self) -> None:
        """认出「打字机逐字帧」链，告诉每一帧它只是整句的一个前缀。

        签名：同一文件、`line[N]` 条目、后一条原文是前一条的严格前缀、长度差 ≤3、
        至少 3 个不同原文。命中后整链成员（含同原文的重复帧）都写同一句语境。
        实测 `map/tick.mcfunction` 的 `Th` → `Thanks for Playing` 共 15 帧就是这类：
        以前每帧各成一个 group、彼此不可见，模型只能把碎片当完整句译。
        """
        rows: List[dict] = []
        for entry in self.payload["entries"]:
            path = entry.get("field_path")
            original = entry.get("original")
            if (
                isinstance(path, str)
                and _LINE_PATH.match(path)
                and isinstance(original, str)
                and original.strip()
            ):
                rows.append(entry)
        if not rows:
            return
        unique: Dict[str, dict] = {}
        for entry in sorted(rows, key=lambda item: (_line_no(item), str(item.get("uid")))):
            unique.setdefault(str(entry["original"]), entry)
        ordered = sorted(
            unique.values(), key=lambda item: (len(str(item["original"])), _line_no(item))
        )
        used: set = set()
        for index, seed in enumerate(ordered):
            if index in used:
                continue
            chain = [seed]
            for cursor in range(index + 1, len(ordered)):
                if cursor in used:
                    continue
                previous = str(chain[-1]["original"])
                current = str(ordered[cursor]["original"])
                if current.startswith(previous) and len(current) - len(previous) <= 3:
                    chain.append(ordered[cursor])
                    used.add(cursor)
            if len(chain) < 3:
                continue
            sentence = str(chain[-1]["original"])
            total = len(chain)
            frame_of = {str(item["original"]): order for order, item in enumerate(chain, start=1)}
            for entry in rows:
                original = str(entry["original"])
                frame = frame_of.get(original)
                if frame is None:
                    continue
                _append_context(
                    entry,
                    f"打字机逐字帧（第 {frame}/{total} 帧；整句：{sentence}）："
                    "译文必须是整句中文的前缀，末帧与整句一致",
                )

    def _assign_contexts(self) -> None:
        usable = [face for face in self.faces if face["block_pos"] is not None]
        # **性能**：三档判据原本每个面都要扫全部面 / 全部实体（O(面数²)）。
        # 一个区块文件里出现几千个带字面时（实测某图 r.0.-1.mca 有 3950 面、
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


#: `line[N]` 形态的 `field_path`（`.mcfunction` 行身份）。
#:
#: 打字机帧识别只在这一档上动作：`cmd_*` / NBT 路径上没有「行序」可言，
#: 硬套前缀链只会把同前缀的无关短串串到一起。
_LINE_PATH = re.compile(r"^line\[(\d+)\]$")


def _line_no(entry: Mapping[str, object]) -> int:
    """`line[N]` 的 `N`；不是行身份返回一个足够大的数（排在最后）。"""
    match = _LINE_PATH.match(str(entry.get("field_path") or ""))
    return int(match.group(1)) if match else 1 << 30


def _append_context(entry: dict, note: str) -> None:
    """把一段语境**追加**到 `hints.context`（已有内容用 `；` 隔开，不覆盖物品 id）。"""
    hints = entry.get("hints")
    if not isinstance(hints, dict):
        return
    current = str(hints.get("context") or "").strip()
    hints["context"] = f"{current}；{note}" if current else note


# --------------------------------------------------------------------------
# 三档判据
# --------------------------------------------------------------------------


def _same_block(item: Mapping[str, object], face: Mapping[str, object]) -> bool:
    """同一块方块的另一面不算「隔壁」（「旁边写了什么」的最小解释）。

    **边界**：判据只比 `block_pos` 三元组，块内没有面朝向概念 —— 一块告示牌的正面 /
    背面 / 四侧同坐标，一律按「同一块」处置，同排接续与一般邻域都不把它算作邻。少了这条
    会产出 `↳邻「」`（同一块牌背面全空）这种退化语境。
    触发：报告里出现 `↳邻「」` 时按这条补用例复现，再动本函数（见 `references/limits.md`）。
    """
    if item["block_pos"] is None or face["block_pos"] is None:
        return item is face
    return list(item["block_pos"]) == list(face["block_pos"])  # type: ignore[arg-type]


#: 实体格边长：取 `ENTITY_RADIUS + 1`，保证「欧氏距离 ≤ 半径」的实体一定落在
#: 相邻的 27 个格子里（`|dx| ≤ r` ⇒ `⌊x/格⌋` 相差不超过 1）。格子只是**超集**，
#: 真正的判据仍是 `dx² + dy² + dz² ≤ r²`，所以取大一点不会漏、也不会多算。
_ENTITY_CELL = ENTITY_RADIUS + 1


class _ContextIndex:
    """三档判据的空间索引：把逐面全表扫描换成按需查表。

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
    # 实测一张 26.1.2 图的 `dimensions/minecraft/overworld/entities/r.1.-2.mca` 就是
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
    """① 档入口：两轴同时满足时按 `x` 优先、只取一条链（MUST）。"""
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
    # 同一套判据，没必要再扫一遍（实测上这就是每面 3698 次重复遍历）。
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

    * `page_kind(item) == "translate"` ⇒ **空串**，不建条目。实测规则书的
      分隔页是 `{text:"----\\n", extra:[{translate:"book.…madeby"}]}`：页首有可见字面
      （分隔线），但整页靠键显示。若在这里返回分隔线，就会建出一条「分隔线」条目，
      模型返回非空译文时**会写书页** —— 违反「translate 页书页零字节改动」。
    * 其它页取 `book.visible_text()`：页首槽 **+ `extra` 按渲染顺序拼接**。
      实测 5/8 的 `text` 页带 `extra`（新闻书第 0 页：标题在页首、整段英文在
      `extra[0].text`），只抽页首的话那段英文永远抽不到、翻不了。

    粒度分两种：**没有点击 / 悬停事件的页**仍然「一条 entry 或空」；`extra[]` 里的小字
    不拆成独立条目 —— 它和页首文本在同一个渲染块里，拆开会各翻一半、拼回去还重复，
    写回侧由 `book.rewrite_page()` 把页首写成译文、其余槽清空，所以不会重复渲染。
    **带事件的页**由 `_emit_book()` 逐槽建条目（一页 N 条）：整页压平会把挂在被清空槽
    上的按钮与提示一起抹掉，而条目仍记成「已写回」—— 那是最坏的一类假记录。
    本函数只负责「这一页当一页算的可见文本是什么」，粒度选择在 `_emit_book()`。
    """
    if tag is None or tag.type_id != nbt.TAG_LIST:
        return []
    return [
        "" if book.page_kind(item) == "translate" else book.visible_text(item)
        for item in tag.value.items  # type: ignore[union-attr]
    ]


def _maybe_gunzip(raw: bytes) -> bytes:
    """`.dat` / `level.dat` / `.nbt` 可能是 gzip；不是就按裸 NBT 处理。"""
    return sources.maybe_gunzip(raw)


def _scan_mca(src: sources.Source, ctx: _Context) -> None:
    """四步流程：header → 解压 → 预筛 → 解析递归。"""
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
            #: 类型 4 / 127 不解析、不用 zlib 误解压，只登记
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
    """该输入是否为语言文件（含 zip 顶层前缀归一化）。"""
    return packs.is_lang_path(lang_name_of(src))


def is_data_json_source(src: sources.Source) -> bool:
    """该输入是否为**数据包 JSON**（`json_string` 载体的唯一入口）。

    只认 `data/` 下的 `.json`：的载体表把 `json_string` 归在**数据包**这一行，
    资源包 / 光影包那一行只有 `lang_key`。`assets/**/*.json`（如 `sounds.json`）里
    的 `subtitle` 是**翻译键**而不是字面量（「`translate:"X"` 是翻译键而非字面量，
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
    """数据包 JSON：按 `registry` 的内联键 / 数组键逐值产出 `json_string` 条目。

    * `INLINE_TEXT_KEYS` 上的字符串值 ⇒ 一条 `Entry`，`field_path` 是该值的 JSON 路径；
    * `ARRAY_TEXT_KEYS` 上的字符串列表 ⇒ 每个非空元素一条，`slot` 是数组下标；
    * 其余容器递归下钻（`extra` 里嵌组件对象的情形靠这一步收）。
    * `name` **不处理**（JSON 的 `name` 常为模型部件名）；`translate` 的键值
      也不收（它是翻译键而非字面量）。

    键名含 `.` / `[` / `]` 时无法用 JSON 路径无歧义表达，整条跳过 —— 数据包的
    可译键（全集）不含这些字符，跳过不会造成静默漏译。
    """
    name = lang_name_of(src)
    try:
        document = json.loads(src.read_bytes().decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise DetectError(f"{name} 不是合法 JSON: {exc}") from exc
    _walk_json(document, "", ctx)


def _walk_json(node: object, path: str, ctx: "_Context", slot: int = 0) -> None:
    """递归遍历解析后的 JSON（同层键名字典序，与 NBT 口径一致）。

    `slot` 是**最近的数组下标**：`stable_key` 会剥掉 `[n]`（要求不含可变下标），
    于是 `lore[0].text` 与 `lore[1].text` 剥完都成了 `lore.text` —— 必须靠 `slot`
    把它们分开，否则两条的 `uid` 会撞（schema 会直接判错）。NBT 链路（修复）
    现在走 `_nearest_slot()` 同口径取 slot；跨 chunk 的同结构条目再由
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
    """按 `registry` 的两张键表决定「这里要不要建条目」。"""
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
            # 白名单外的键上挂着一个文本组件 JSON ⇒ 低置信兜底（不派发、不写回）。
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


#: 语言文件里「同一块牌子 / 同一页」的逐行拆分键（`sign.house.x.line_1` …）。
_LANG_LINE_KEY = re.compile(r"^(?P<stem>.+?[._]line_)(?P<no>\d+)$")


def _line_family(mapping: Mapping[str, object]) -> Dict[str, str]:
    """把 `…line_N` 键族的同组原文拼成一句 `hints.context`（按行号升序，` / ` 分隔）。

     的 lang 侧：`sign.house.revelation_10.line_1..4` 按「一键一条」下发时，模型
    只看到半句 ⇒ 实测 7 条返回空串。整族原文拼进 `context` 后模型能先理解整面再断行。
    只收**同族至少两行**的键 —— 单行键族拼出来就是把原文再抄一遍，纯浪费 token。

    返回 `{键: context}`，只含参与键族的键；其它键不进字典，`hints.context` 保持空串。
    `context` 进 `cache_key`（既定口径）⇒ 只让这批键的旧缓存失效。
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
    """语言文件：逐键产出 `lang_key` 条目。

    一条 `Entry` 对应一个**键**，`loc.key` 是键名，`original` 是该键的值。
    `field_path = lang:<key>` 同时是 `entries.stable_key()` 里 `lang_key` 档的身份
    （与 `source_file` 一起定位，不依赖行号）。
    """
    name = lang_name_of(src)
    if not packs.is_source_lang(name):
        #: 条目**只从源语言**（`en_us` 及别名）生产。`zh_cn.*` 是写回目标 ——
        # 给它建条目等于把中文再送进翻译一遍，`verify` 还会把它算成「该翻未翻」。
        return
    raw = src.read_bytes()
    info = packs.lang_path_info(name)
    if info is None:
        return
    language, extension = info
    #  条目的 `loc.lang` 存**归一化后**的语言码（`en_US` / `en_us_legacy` → `en_us`），
    # 免得下游为了比一个代码再实现一份别名表。
    language = packs.normalize_code(language)
    try:
        mapping = packs.parse(name, raw)
    except packs.LangError as exc:
        raise DetectError(str(exc)) from exc
    slot = 0
    # `…line_1..4` 键族把整组原文拼进 `hints.context`（见 `_line_family`）。
    families = _line_family(mapping)
    for key, text in mapping.items():
        if key in packs.FORCED:
            #  `FORCED` 三键由 `packs.plan_lang` **无条件写死**（简体中文 / 中国 /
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
