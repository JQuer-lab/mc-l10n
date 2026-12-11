"""能力登记表与 `check_routes()` 双向断言。

本模块是**键名唯一来源**：路由、预筛词、命令正则、键集合、
`exempt` / `scope_exempt` 都只在这里登记一份，其它模块（`prefilter` /
`detect` / `classify`）一律从这里派生，不得另抄一份清单。

* 记录 schema 严格按九个字段：`key` / `applies_to` / `shape` / `mc_band` /
  `extractor` / `rebuilder` / `truth_case` / `prefilter` / `source`。
* **14 条路由逐条落地**（不按载体行或键名去重）；`front_text` /
  `back_text` **只登记类型号 10**，类型号 9 的旧路由不得出现。
* `extractor` / `rebuilder` 只是**函数名登记**：真实函数在 `cmdkit.py` /
  `apply.py` 里，这里只存名字；名字缺失（`None`）的条目落 `unsupported`。
  `truth_case` 同理只登记数据（schema 要求的「一条」用例），
  其**执行**在 `cmdkit` 的真值用例里。
* `registry_hash()` 取 `sha256(canon(serialize()))`（64 位全哈希）；
  `serialize()` 按 `key` 排序，保证跨进程稳定。
"""

from __future__ import annotations

import pathlib
import re
from typing import Dict, Iterable, List, Mapping, Sequence

import entries

#: 记录字段（顺序即 `serialize()` 的输出顺序）。
RECORD_FIELDS: tuple = (
    "key",
    "applies_to",
    "shape",
    "mc_band",
    "extractor",
    "rebuilder",
    "truth_case",
    "prefilter",
    "source",
)

#: `applies_to` 允许的文件种类。
APPLIES_TO = ("world_chunk", "aux_dat", "structure", "mcfunction", "json", "lang")

#: `shape` 允许的值形态。
SHAPES = ("str", "list[str]", "compound", "component", "positional")

#: `mc_band` 允许取值。
MC_BANDS = ("pre-1.21.5", "post-1.21.5", "any")

#: 六类载体：键名、NBT 类型号、值形态、适用文件、规范依据。
#: **14 个键名由此唯一派生**，预筛词的 14 个派生词也从这里来。
CARRIERS: Dict[str, dict] = {
    "name": {
        "keys": (
            "minecraft:custom_name",
            "CustomName",
            "minecraft:item_name",
            "custom_name",
            "item_name",
        ),
        "nbt_type": 8,
        "shape": "str",
        "applies_to": ("world_chunk",),
        "extractor": "extract_carrier_str",
        "rebuilder": "rebuild_carrier_str",
        "source": "Minecraft Wiki: 物品数据组件 custom_name / item_name 与实体 CustomName 为字符串",
    },
    "book": {
        "keys": ("raw",),
        "nbt_type": 8,
        "shape": "str",
        "applies_to": ("world_chunk",),
        "extractor": "extract_carrier_str",
        "rebuilder": "rebuild_carrier_str",
        "source": "Minecraft Wiki: 成书页文本 raw 为字符串（book 组）",
    },
    "text": {
        "keys": ("text",),
        "nbt_type": 8,
        "shape": "str",
        "applies_to": ("world_chunk",),
        "extractor": "extract_carrier_str",
        "rebuilder": "rebuild_carrier_str",
        "source": "Minecraft Wiki: 文本组件 text 字段为字符串",
    },
    "command": {
        "keys": ("Command", "command"),
        "nbt_type": 8,
        "shape": "str",
        "applies_to": ("world_chunk", "mcfunction"),
        "extractor": "extract_carrier_command",
        "rebuilder": "rebuild_carrier_command",
        "source": "Minecraft Wiki: 命令方块 NBT 键 Command 及其小写别名 command 为字符串（两种大小写形态都必须收录）",
    },
    "sign": {
        "keys": ("front_text", "back_text"),
        "nbt_type": 10,
        "shape": "compound",
        "applies_to": ("world_chunk",),
        "extractor": "extract_carrier_sign",
        "rebuilder": "rebuild_carrier_sign",
        "source": "Minecraft Wiki Sign/BE 方块实体数据：front_text / back_text 为 compound（类型号 10），其内 messages 为 list（类型号 9）",
    },
    "list": {
        "keys": ("lore", "pages", "separator"),
        "nbt_type": 9,
        "shape": "list[str]",
        "applies_to": ("world_chunk", "json"),
        "extractor": "extract_carrier_list",
        "rebuilder": "rebuild_carrier_list",
        "source": "Minecraft Wiki: 物品 lore / 成书 pages / 文本组件 separator 为字符串列表（类型号 9）",
    },
}

#: 14 个载体键名（唯一派生结果，不得手工抄写）。
DERIVED_KEYS: tuple = tuple(
    key for carrier in CARRIERS.values() for key in carrier["keys"]
)

#: 10 个补录词（`pages` / `lore` 与派生重复，去重后合计 22）。
SUPPLEMENT_WORDS: tuple = (
    "messages",
    "pages",
    "lore",
    "with",
    "extra",
    "fallback",
    "title",
    "subtitle",
    "actionbar",
    "description",
)

#: 随扩展来源同步补进预筛表的 6 个词。
#:
#: **为什么必须加**：`prefilter.match()` 对 `.mca` 解压字节做**裸子串匹配**，任一命中即
#: 进入 `nbt.parse`；词表缺某个来源词 ⇒ 该来源藏在区块里会被整块跳过，宽匹配（内容启发式）
#: 根本没机会看到它（`prefilter` 只作用于 `.mca`，`data/*.dat` 不走这层）。
#:
#: **代价（实测，已接受）**：词表 22→28，`prefilter.match` 全图耗时 3.31 s → 4.29 s
#: （+29.7%），因为匹配是「逐词扫全 472 MB 解压字节、命中即 break」。**不得为此改算法**：
#: 单遍正则交替实测 5.45 s，比逐词 `bytes.__contains__` 的 memmem 短路更慢。
#:
#: **刻意不加的词**：`map` / `clock`（`scoreboard.dat` 无此结构，死配置）、
#: `Name`（命中 92.9% 区块）、`Prefix` / `Suffix`（命中率高且不值得）、
#: `line_width`。`map` 一词就会让命中区块从 303 顶到 42061（+138 倍），解析量爆炸。
EXTRA_SOURCE_WORDS: tuple = (
    "bossbar",
    "team",
    "scoreboard",
    "storage",
    "text_display",
    "dialogue",
)

#: 预筛词：14 个派生 + 补录去重 + 扩展（顺序固定：派生在前、补录按本表顺序、
#: 扩展词按 `EXTRA_SOURCE_WORDS` 顺序）。
PREFILTER_WORDS: tuple = tuple(
    dict.fromkeys(
        list(DERIVED_KEYS) + list(SUPPLEMENT_WORDS) + list(EXTRA_SOURCE_WORDS)
    )
)

#: 预筛词表规模（`python` 断言与 `prefilter` 自测共用的单一常量）。
PREFILTER_WORDS_BASE = 22
PREFILTER_WORDS_TOTAL = PREFILTER_WORDS_BASE + len(EXTRA_SOURCE_WORDS)

#: `recall_only` 初始清单：作为顶层独立键命中预筛但无独立可收路径，仅用于召回。
RECALL_ONLY: Dict[str, str] = {
    "with": "with 是 translate 组件的插值参数列表，顶层独立出现时无独立可收路径，"
    "只在命令串 / SNBT 内联语境下有效；保留纯为召回，删除前须用 prefilter=False 全量对照。",
    "extra": "组件 extra 链内的字面量由 text 载体收走，"
    "顶层 extra 键本身无独立可收路径，仅召回。",
    "fallback": "fallback 只在 translate 组件降级时渲染，NBT 树内无独立可收路径，仅召回。",
    "title": "title / subtitle / actionbar 作为命令参数出现时由位置型正则收；"
    "作为顶层独立 NBT 键无独立可收路径，仅召回。",
    "subtitle": "同 title，参数位由位置型正则收，顶层裸键仅召回。",
    "actionbar": "同 title，actionbar 参数位由 title 正则收，顶层裸键仅召回。",
    "description": "advancement 的 description 由 json_string 载体按 JSON 路径收；"
    "顶层裸键出现时仅召回。",
    "messages": "messages 作为顶层独立键无独立可收路径；但 front_text / "
    "back_text（类型号 10）下的 messages（类型号 9）由 sign 载体展开为 4 槽并建成 face 组条目，"
    "**有确定可收路径，不得据 recall_only 跳过**。",
    # -- 扩展来源词（纯召回，不为它们登记命令族路由） ---------------------
    # 这 6 个词描述的是**载体 / 来源名**（`bossbar` 是命令族与 `custom_boss_events.dat`、
    # `team`/`scoreboard` 是命令族与 `scoreboard.dat`、`text_display` 是实体类型、
    # `dialogue` 是 1.21.5+ 的 JSON 结构），不是 NBT 键名，因此没有「按该键名取值」的
    # 独立可收路径 —— 收路径分别由 `detect` 的辅助键 / 实体类型 /
    # `_scan_json` 承担。它们在预筛表里的唯一作用是**召回**：让含这些子串的区块
    # 不被 `prefilter` 整块跳过，从而把机会交给内容启发式与路径模式。
    #
    # 注意 prefilter **只作用于 `.mca`**（`detect._scan_mca` 是唯一调用点）：
    # 实测某图的 bossbar/scoreboard 都来自 `data/*.dat`，本来就不走这层 —— 加词是为
    # 以后换成把这些串写进区块 NBT 的图兜底，预期 +0。
    "bossbar": "来源词（命令族 / custom_boss_events.dat 的 Name），纯召回；"
    "实际收路径在 detect 的 `_aux_simple_key`，不靠键名匹配。",
    "team": "来源词（命令族 / scoreboard.dat 的 Teams），纯召回；"
    "实际收路径是 detect 的辅助键（`_aux_scoreboard_key`）。",
    "scoreboard": "来源词（命令族 / scoreboard.dat），纯召回；"
    "实际收路径是位置型正则 + 辅助键。",
    "storage": "来源词（`data … storage` 命令），纯召回；"
    "实际收路径是 `data` 族解析后补的裸字符串判定。",
    "text_display": "来源词（实体类型 `minecraft:text_display`），纯召回；"
    "实际收路径是沿子树传递的实体类型判定（`TEXT_DISPLAY_KIND`）。",
    "dialogue": "来源词（1.21.5+ dialogue 的 JSON 结构键），纯召回；"
    "实际收路径是 `_scan_json` 的路径模式 + 内容启发式兜底。",
}

#: 7 条位置型命令正则（紧凑写法、无字面空格、大小写不敏感）。
COMMAND_PATTERNS: Sequence[tuple] = (
    (r"\btellraw\s+\S+\s+", "tellraw", "tellraw <目标> <组件>"),
    (r"\btitle\s+\S+\s+(?:title|subtitle|actionbar)\s+", "title", "title <目标> title|subtitle|actionbar <组件>"),
    (r"\bscoreboard\s+objectives\s+add\s+\S+\s+\S+\s+", "scoreboard", "scoreboard objectives add <名> <判据> <显示名>"),
    (r"\bscoreboard\s+objectives\s+modify\s+\S+\s+display[Nn]ame\s+", "scoreboard", "scoreboard objectives modify <名> displayName <组件>"),
    (r"\bbossbar\s+(?:add\s+\S+|set\s+\S+\s+name)\s+", "bossbar", "bossbar add|set <id> [name] <组件>"),
    (r"\bteam\s+add\s+\S+\s+", "team", "team add <队名> [显示名]"),
    (r"\bteam\s+modify\s+\S+\s+(?:prefix|suffix|display[Nn]ame)\s+", "team", "team modify <队名> prefix|suffix|displayName <组件>"),
)

# --------------------------------------------------------------------------
# 命令族单一登记表
# --------------------------------------------------------------------------

#: 命令族登记表 —— `check.known_prefixes()`（census 第 2 道）与 `cmdkit._detect()`
#: （unsupported 第 1 道）的**唯一来源**，两道闸门不得各维护一份清单。
#: 键 = 命令首词（小写、去前导 '/'），值 = 该族的处理类别：
#:
#: * ``"pattern"`` —— 七条位置型正则 + `message` / `give` / `setblock` 自有前缀。
#: 已有专门的
#: 字面量提取与 `cmdkit.rebuild_line()` 整行重建；上述前缀未命中的合法子命令形态
#: （`scoreboard players reset …`、`bossbar set … value 7` 等）由 `_detect` 兜底为
#: 「已认出、无字面量」，不掉回 `other`、不产生 `unsupported`。
#: * ``"component"`` —— 命令体确实可携带键名文本组件（`custom_name` / `text` /
#: `messages` / `pages` …）。复用 `cmdkit` 既有通用扫描器 `_scan_literals()` 与
#: `rebuild_line()`，**不新造逐族重建器**（不要为它们硬造写回器）。
#: * ``"structural"`` —— 纯结构命令、无玩家可见文本。`scan_line()` 判
#: 「已认出、无字面量」，不建条目、不产生 `unsupported`，也**不登记 exempt**
#: （判据本身不放宽，更不许把 35 族一把梭 exempt 掉）。
#:
#: 分类依据（只读实测）：实测一张 26.3 图的 37 个 census 首词桶与 3836 条
#: `unsupported` 逐族扫描。30 个表外前缀里
#: 只有 `execute` / `data` / `summon` 三族出现非空可收字面量（分别 14 / 3 / 10 行），
#: 其余 27 族非空可收字面量均为 0。`say` 不在实测 census 内，但属自有前缀，
#: 一并登记以保持表内前缀与 `EXTRA_PATTERNS` 同源。
COMMAND_FAMILY_CLASSES: tuple = ("pattern", "component", "structural")

#: message 族的命令词 —— **唯一清单**：`cmdkit.EXTRA_PATTERNS` 的前缀、登记表、
#: 审计复算都从这里取。少登记一个词等于那条命令的正文静默不翻（且第 1 道闸门卡死）。
#: 两组按「正文前面有没有目标参数」分（依据 Minecraft Wiki `Commands` 的语法，
#: 六个词都是 greedy phrase，正文吃掉行尾整段）：
#:   * 无目标：`say <message>`、`me <action>`、`teammsg <message>`（`tm` 是它的别名）；
#:   * 带目标：`tell` / `msg` / `w <targets> <message>`（三者互为别名，共一套语法）。
MESSAGE_WORDS_NO_TARGET: tuple = ("say", "me", "teammsg", "tm")
MESSAGE_WORDS_WITH_TARGET: tuple = ("tell", "msg", "w")

#: 两组之和（取用只看它，不要再手抄一份清单）。
MESSAGE_WORDS: frozenset = frozenset(MESSAGE_WORDS_NO_TARGET) | frozenset(
    MESSAGE_WORDS_WITH_TARGET
)

COMMAND_FAMILIES: Dict[str, str] = {
    # -- 七条正则 + `message` / `give` / `setblock` 自有前缀 -----------------
    "tellraw": "pattern",
    "title": "pattern",
    "scoreboard": "pattern",
    "bossbar": "pattern",
    "team": "pattern",
    "say": "pattern",
    # message 族：正文是玩家可见聊天文本，且是**纯文本位置参数**（不是组件 JSON），
    # 抽取与写回走 `cmdkit` 的同一棵裸文本分支。词表在 `MESSAGE_WORDS_*` ——
    # 本表必须与它逐词对齐（`cases_registry` 有双向断言）。
    # 按 structural 登记会把「表外卡死」换成「已认领但静默不翻」，更糟。
    "tell": "pattern",
    "msg": "pattern",
    "w": "pattern",
    "me": "pattern",
    "teammsg": "pattern",
    "tm": "pattern",
    "give": "pattern",
    "setblock": "pattern",
    # -- 实测可携带文本组件（5 族） ---------------------------------------
    "execute": "component",
    "data": "component",
    "summon": "component",
    # 谓词：`clear <targets> <item_predicate>` 的谓词里可带 `lore` / `item_name` /
    # `custom_name` 组件。归 structural 时一条都收不到，而物品端（`Items[*].components`
    # / `summon` 的 `equipment`）照样翻 ⇒ `clear … glass_bottle[lore=[英文]]` 匹配不上
    # 中文 lore 的瓶子，条件链断、关卡卡死。判据同 `item`：走通用扫描器按键名抽取。
    "clear": "component",
    # `item … stick[item_name="…"]` / `diamond{custom_name:"…"}` 的内联组件是
    # 真漏点（归 structural 时 `_collect` 直接 return []，一条都收不到）。改归 component
    # 后走既有通用扫描器递归抽取，写回仍由同一条 `rebuild_line()` 整行重建。
    # `loot` 不登记 ⇒ 落 `other`（标准写法不携带玩家可见文本，不构成漏扫）。
    "item": "component",
    # -- 纯结构命令、无玩家可见文本（84 族统一一次补齐） ---------------------
    #
    # 这张表此前是「实测撞上一个补一个」，于是每遇到没见过的原版命令（`setworldspawn`
    # 就是最新一例）都会整行进 `unsupported`、把第 1 道闸门卡死。改成**一次性
    # 全量**登记，依据两档证据（不许凭记忆补）：
    #
    #   1. Minecraft Wiki `Commands` 页的 Java 版命令总表（94 条，含别名
    #      `tp` / `xp` / `tell` / `w` / `tm`，不含调试命令）；
    #   2. 客户端 jar `1.21.11-Fabric.jar` 常量池实证 —— 每条命令都是某类的
    #      `ldc String <命令>` 紧跟 `invokestatic Commands.literal(String)`
    #      （obf 名 `ee.b`，返回 `LiteralArgumentBuilder`），该类还调
    #      `CommandDispatcher.register`。据此另外捞到 wiki 主表不收的 8 条调试命令
    #      （`chase` / `raid` / `serverpack` / `spawn_armor_trims` /
    #      `warden_spawn_tracker` / `debugconfig` / `debugmobspawning` / `debugpath`）。
    #
    # 归类口径（只按「这条命令自己带不带玩家可见文本」判，不按印象）：
    #   * `pattern` 族：显示名/正文是**位置参数**（七条正则 + `message` / `give` /
    #     `setblock` 自有前缀）；
    #   * `component` 5 族：参数里嵌**文本组件 JSON / SNBT**（`execute` / `data` /
    #     `summon` / `item`，见上方 `item` 注释；`clear` 同）；
    #   * `structural` 84 族：纯 ID / 坐标 / 数值 / 枚举，无自由文本。
    #     `return run <子命令>` 的已知限制照旧（`return` 归 structural 即 0 字面量）。
    #
    # message 族的七个词全在表内，词表以 `MESSAGE_WORDS_*` 为唯一来源（本表逐词对齐）。
    "advancement": "structural",   "attribute": "structural",
    "ban": "structural",           "ban-ip": "structural",
    "banlist": "structural",       "chase": "structural",   "clone": "structural",
    "compute": "structural",       "damage": "structural",
    "datapack": "structural",      "debug": "structural",
    "debugconfig": "structural",   "debugmobspawning": "structural",
    "debugpath": "structural",     "defaultgamemode": "structural",
    "deop": "structural",          "dialog": "structural",
    "difficulty": "structural",    "effect": "structural",
    "enchant": "structural",       "experience": "structural",
    "fetchprofile": "structural",  "fill": "structural",
    "fillbiome": "structural",     "forceload": "structural",
    "function": "structural",      "gamemode": "structural",
    "gamerule": "structural",      "help": "structural",
    "jfr": "structural",           "kick": "structural",
    "kill": "structural",          "list": "structural",
    "locate": "structural",        "loot": "structural",
    "op": "structural",            "pardon": "structural",
    "pardon-ip": "structural",     "particle": "structural",
    "perf": "structural",          "place": "structural",
    "playsound": "structural",     "posteffect": "structural",
    "publish": "structural",       "raid": "structural",
    "random": "structural",        "recipe": "structural",
    "reload": "structural",        "return": "structural",
    "ride": "structural",          "rotate": "structural",
    "save-all": "structural",      "save-off": "structural",
    "save-on": "structural",       "schedule": "structural",
    "seed": "structural",          "serverpack": "structural",
    "setidletimeout": "structural", "setworldspawn": "structural",
    "spawn_armor_trims": "structural", "spawnpoint": "structural",
    "spectate": "structural",      "spreadplayers": "structural",
    "stop": "structural",          "stopsound": "structural",
    "stopwatch": "structural",     "swing": "structural",
    "tag": "structural",           "teleport": "structural",
    "test": "structural",
    "tick": "structural",          "time": "structural",
    "tp": "structural",            "transfer": "structural",
    "trigger": "structural",       "unpublish": "structural",
    "version": "structural",       "warden_spawn_tracker": "structural",
    "waypoint": "structural",      "weather": "structural",
    "whitelist": "structural",     "worldborder": "structural",
    "xp": "structural",
    # -- 实测见过的模组注入族（不属于原版命令表，按「无玩家可见文本」登记）---------
    #
    # `metfunction`：Animated Java 编译产物注入的函数调用族（`metfunction <id> …`），
    # 实测该图 `SuccessCount=0`、行内无自由文本，属纯结构。**不带编号** —— 命令族是
    # 词不是槽位，登记在这里只影响「认不认识」，不产生条目。
    #
    # 未来再撞上别的模组族：优先在该图写 `structural.tsv`（`load_map_structural()`），
    # 别为一张图往这张表里加词 —— 这张表是全局口径，加错会让所有图一起静默漏扫。
    "metfunction": "structural",
}

#: 进程级的「本图声明」视图（`structural.tsv` 在**识别层**的影子）。
#:
#: 登记表是全局口径（改源码），这份是逐图口径（人写 `structural.tsv`）：
#: `apply_config()` 每次调用**整体重建**（不是累加），所以同一进程连着跑两张图，
#: 前一张的声明不会漏到后一张。判据仍是「只当 structural」—— 声明不可能把某个词
#: 变成可翻族，开口子会把漏翻洗成正常。
_DECLARED_STRUCTURAL: frozenset = frozenset()


def _install_declared(words: Iterable[str]) -> frozenset:
    """装进进程视图（调用方保证已归一、已校验词形）。"""
    global _DECLARED_STRUCTURAL
    _DECLARED_STRUCTURAL = frozenset(
        str(word).strip().lower() for word in words if str(word).strip()
    )
    return _DECLARED_STRUCTURAL


def declared_structural() -> frozenset:
    """当前进程生效的本图声明（`check.known_prefixes()` 取并集，见 `family_class()`）。"""
    return _DECLARED_STRUCTURAL


def family_class(word: str) -> str | None:
    """命令首词 → 类别（`pattern` / `component` / `structural`），未知返回 `None`。

    `cmdkit._detect()` / `_collect()` / `check.known_prefixes()` 都走这一份，
    不许各自维护第二张清单。**先看登记表，再看本图声明**：登记表优先，所以声明一个
    已登记为 `pattern` 的词不会改变它的判定（`load_map_structural()` 对那种行直接报错）。
    """
    known = COMMAND_FAMILIES.get(word)
    if known is not None:
        return known
    return "structural" if word in _DECLARED_STRUCTURAL else None


# --------------------------------------------------------------------------
# 本图专用命令族声明（`<out_dir>/structural.tsv`）
# --------------------------------------------------------------------------


class RegistryError(ValueError):
    """命令族声明不合法。带行号抛出，**不静默丢弃**。"""


#: 声明文件的名字（产物目录下，人写）。首次 `scan` **之前**建好才生效。
MAP_STRUCTURAL_FILE = "structural.tsv"

#: 声明允许的词形：模组命令常带命名空间（`animated_java:metfunction` 这类），
#: 把 `:` 与 `.` 放进来才收得住。
_MAP_COMMAND_WORD = re.compile(r"^[a-z0-9_.:-]{1,64}$")


def load_map_structural(out_dir: str | pathlib.Path | None = None) -> frozenset:
    """读本图专用命令族声明；文件不存在 ⇒ 空集（**不报错**）。

    格式：一行一个命令首词，`#` 起头是注释行，空行忽略，重复去重。返回**归一**后的
    词集（小写、去重），`declared_hash()` 与它同一口径。

    非法行（带空白 / 词形不合法）⇒ `RegistryError` 并给出行号：这种文件是
    「人工声明放行」的凭据，写错了必须立刻知道，静默忽略等于让人以为声明生效了。

    **命中已登记的 `pattern` / `component` 族同样报错**：`family_class()` 让登记表
    优先于声明，所以这类行写下去**判定一点不变**（该族照样抽字面量 / 照样按参数
    翻），却完全无声 —— 这是本函数最像成功的失败：文件在那儿、`check` 第 2 道也过。
    已登记为 `structural` 的词不报错（声明与登记表同结论，效果等价，报错只会逼人
    删掉一行写对了的东西）。

    为什么需要它：`metfunction` 这类**模组注入**的命令族不在原版命令表里，也没有
    玩家可见文本。按老路只能改 `registry.py` 或 `config.default.json` —— 前者是
    工具源码（跑图期间不该动），后者是全局配置（一张图的特例不该进全局）。
    所以给一张图一份自己的声明，`scan` / `check` / `write` / `translate` 四个入口
    都读它（`apply_config()` 的那一路），口径与配置追加完全相同。
    """
    if out_dir is None:
        return frozenset()
    path = pathlib.Path(out_dir) / MAP_STRUCTURAL_FILE
    if not path.is_file():
        return frozenset()
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise RegistryError(f"{MAP_STRUCTURAL_FILE} 无法读取：{exc}") from exc
    words: set = set()
    for number, line in enumerate(raw.splitlines(), 1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        word = text.lower()
        if not _MAP_COMMAND_WORD.match(word):
            raise RegistryError(
                f"{MAP_STRUCTURAL_FILE} 第 {number} 行 {text!r} 不是合法命令字"
                "（只允许小写字母 / 数字 / `_` / `-` / `.` / `:`，1–64 位；"
                "一行一个首词，不要带空格或参数）"
            )
        known = COMMAND_FAMILIES.get(word)
        if known is not None and known != "structural":
            raise RegistryError(
                f"{MAP_STRUCTURAL_FILE} 第 {number} 行 {text!r} 已经登记在命令族表里"
                f"（类别 {known}）：登记表优先于本文件，这一行**不会改变任何判定**"
                "（该族照旧按 "
                + ("`component` 抽字面量" if known == "component" else "`pattern` 抽引号串")
                + "）。请删掉这一行 —— 真要改它的归类，改 `registry.py` 的登记表。"
            )
        words.add(word)
    return frozenset(words)


def declared_hash(words: Iterable[str]) -> str:
    """一份命令族声明的**内容**哈希（16 位十六进制）。

    取的是**语义**而不是文件字节：注释、行序、重复行都不改变判定，改一个字面词才变。
    声明只在 `scan` 建条目那一刻生效，所以 `scan` 要把这个哈希记进 `manifest`，
    `check` / `translate` 再拿它与盘上的声明比 —— 比字节会让「补了一行注释」也触发
    重扫提示，比文件 mtime 则会被「读文件不改内容」骗过。
    """
    import hashlib

    return hashlib.sha256("\n".join(sorted(set(words))).encode("utf-8")).hexdigest()[:16]


def apply_config(out_dir: str | pathlib.Path | None = None) -> frozenset:
    """把本图 `structural.tsv` 装进进程视图并返回它（纯本图口径，无全局配置）。

    从前这里还并一份「配置里的表外命令白名单」，那个放行口已删除：表外命令族
    只有两条路 —— 登记进 `COMMAND_FAMILIES`（全局，改源码），或在该图写
    `structural.tsv`（逐图，人写）。第三条「配置里偷偷放行」的路会让人以为某族已处理，
    实际它只是不再报 unsupported，条目却一条都没建。

    `out_dir` 为空 ⇒ 清空视图（不累加上一次的）。声明文件不合法时抛 `RegistryError`。
    """
    declared = load_map_structural(out_dir) if out_dir is not None else frozenset()
    return _install_declared(sorted(declared))


#: 从登记表派生的只读集合（**只含表内族**；判定一律走 `family_class()`）。
#: 直接拿这两个集合做 `in` 判断读起来更快，但它们的口径与 `family_class()` 相同。
COMPONENT_FAMILIES: frozenset = frozenset(
    name for name, cls in COMMAND_FAMILIES.items() if cls == "component"
)
STRUCTURAL_FAMILIES: frozenset = frozenset(
    name for name, cls in COMMAND_FAMILIES.items() if cls == "structural"
)

#: `.mcfunction` 宏行（行首 `$`）。宏参数 `$(var)` 可以在任意位置出现（引号内、NBT 里、
#: 甚至整个首词就是 `$(thecommand)`）。
#:
#: 它只表示「**内层解析不出来**的宏行」：`cmdkit._detect()` 对 `$` 剥一层后按内层命令
#: 解析（`$tellraw …` 就是 `tellraw`），只有三种情况退回本族 —— 内层仍以 `$` 开头
#: （`$$(cmd)` / `$(thecommand)`）、内层首词未登记、内层派不出族。退回时它们判「已认出、
#: 0 字面量」，写回与重建都恒等（宏变量在运行期才展开，静态边界不可信）。
#:
#: 单独成族而**不塞进 `COMMAND_FAMILIES`**：它没有「首词 + 参数」的固定形态，
#: 塞进去会破坏 `check_routes()` 的合成行校验（那里会拿族名造一行命令去跑）。
MACRO_FAMILY = "macro"


def command_word(text: str) -> str:
    """命令首词（小写、去前导空白与单个 '/'）；census 桶键与 `_detect` 共用。

    `detect._first_word()` 与 `cmdkit` 的首词判定都走这一份，避免两套实现
    在「前导斜杠 / 大小写」上漂移（`check.known_prefixes()` 也用本表同一口径）。

    `$` 开头的宏行一律归 `MACRO_FAMILY` 一个桶 —— 否则 `$execute` /
    `$$(command1)` / `$(thecommand)` 会各成一句「表外前缀」，把第 2 道闸门卡死。
    """
    stripped = (text or "").strip().lstrip("/")
    if stripped.startswith("$"):
        return MACRO_FAMILY
    return stripped.split()[0].lower() if stripped else ""


#: 内联文本键。
INLINE_TEXT_KEYS: tuple = (
    "text",
    "custom_name",
    "item_name",
    "title",
    "subtitle",
    "actionbar",
    "lore",
    "raw",
    "description",
    "fallback",
    "CustomName",
    # 对话函数的文本参数：`function assets:dialogue/queue_add {key:"a",
    # line1:"All tapes have been retrieved,", line2:"…", color1:"white"}`
    # —— 值是**玩家逐帧看到的对话文本**，键名却不是任何已登记载体，于是整批
    # 静默漏翻（本图 `data/assets/function/dialogue/msg/` 下 2009 处）。
    # 只登记这两个：`key` 是对白索引（作者可能已本地化过键名）、`color1` /
    # `color2` 是颜色枚举、`speed` / `hold` 是数字，翻掉任何一个都会让对话断链。
    "line1",
    "line2",
)

#: `.mcfunction` 内联键 = INLINE_TEXT_KEYS ∪ {name}（JSON 的 name 常为模型部件名，不得处理）。
INLINE_KEYS_FUNC: tuple = tuple(dict.fromkeys(list(INLINE_TEXT_KEYS) + ["name"]))

#: 数组文本键。
ARRAY_TEXT_KEYS: tuple = ("messages", "pages", "lore", "with", "extra", "fallback")

#: 命令载体键（`LastOutput` 在册但不处理）。
CMD_CARRIER_KEYS: tuple = ("Command", "command", "LastOutput", "CommandBlockOutput")

#: 辅助文件键。
#:
#: 辅助文件键的键名以字节码为准（**与早先的说法相反**）：早先说「1.13+ 实际键是
#: `Prefix`/`Suffix`，`MemberNamePrefix`/`Suffix` 是旧键名」——**这是错的**。
#: 从 `26.3-Fabric 0.19.5.jar` 的 `net/minecraft/world/scores/PlayerTeam$Packed.class`
#: Codec 静态初始化直接读出字段名为：
#: `Name / DisplayName / TeamColor / AllowFriendlyFire / SeeFriendlyInvisibles /
#: MemberNamePrefix / MemberNameSuffix / NameTagVisibility / DeathMessageVisibility /
#: CollisionRule / Players` —— **没有 `Prefix` / `Suffix`**。
#: 所以 `MemberNamePrefix` / `MemberNameSuffix` 才是 26.3 的现役键名。
#:
#: 仍然把 `Prefix` / `Suffix` 一并登记：旧版本存档或第三方工具会写出这两个键，
#: 多认两个词没有副作用 —— `_aux_scoreboard_key()` 还要求父路径命中
#: `data.Teams[n]` / `data.Objectives[n]`，别处的 `Prefix` 进不来。
#:
#: `bossbar` 见 `detect._aux_simple_key()`；`map` / `clock` / `player` 是
#: `scoreboard.dat` 里根本不存在的死配置，保留空元组表示「无结构可消费」。
AUX_TEXT_KEYS: Dict[str, tuple] = {
    "scoreboard": (
        "DisplayName",
        "MemberNamePrefix",
        "MemberNameSuffix",
        "Prefix",
        "Suffix",
    ),
    "bossbar": ("Name",),
    "map": ("Name",),
    "clock": ("Name",),
    "storage": (),
    "player": (),
}

#: 组件键。
COMPONENT_KEYS: tuple = (
    "text",
    "color",
    "italic",
    "bold",
    "underlined",
    "strikethrough",
    "obfuscated",
    "extra",
    "font",
    "insertion",
    "click_event",
    "clickEvent",
    "hover_event",
    "hoverEvent",
    "shadow_color",
    "translate",
    "with",
    "keybind",
    "score",
    "selector",
    "nbt",
    "separator",
    "fallback",
    # 显示样式键（`see_through` / `line_width` / `background` / `text_opacity`）**不在
    # 上表里**：它们改的是画法，不是文本载荷。单独记在这里而不是定义成 `DISPLAY_KEYS`：
    # 常量本身零引用（唯一定义处），留着只会让人以为有代码读它。真要按分类遍历时，
    # 从这段注释抄出四个键即可 —— 它们就是全部。
)

#: 注记（不得据「不处理」为由整块跳过）。
NOTES: Dict[str, str] = {
    "LastOutput": "LastOutput 不处理（命令方块输出快照不是稳定的玩家可见文本来源）",
    "selector": "@e[name=…] 是选择器，不得作为显示名处理",
    "Command": "Command 与 command 两种大小写形态必须同时收录（预筛为裸子串匹配）",
}

#: `exempt` 键：结构已识别、但本质不该翻；`classify` 见该键直接置 kept / skipped。
_EXEMPT_REASONS: Dict[str, str] = {
    "playsound": "playsound 的参数位是音效标识符，翻译后无对应资源，属本来不该翻",
    "translate": "translate:\"X\" 的键值是翻译键，patch 会让客户端取不到译文",
    "hidden_nbt_name": "隐藏 NBT 名（不渲染的字段名）不属玩家可见文本",
    "runtime_query": "运行时查询（{\"score\":…} / {\"selector\":…} 等）由客户端"
    "求值后渲染，槽里存的是查询表达式而非可读文本，patching 会破坏查询",
}

EXEMPT_KEYS: Dict[str, dict] = {
    key: {"reason": reason, "why": f"exempt:{key}"}
    for key, reason in _EXEMPT_REASONS.items()
}

#: `scope_exempt` 键：结构有效但属范围外；优先于 dispatchable。
SCOPE_EXEMPT_KEYS: Dict[str, dict] = {
    "level.dat": {
        "reason": "level.dat 除 Data.LevelName 外的全部字段（玩家名 / 世界设置 / "
        "Data.Version.* / Data.GameRules.* / Data.Player.* 等）属范围外；仍建正式 Entry，"
        "classify 置 status=skipped、计入 protected_skipped",
        "why": "scope:level-dat",
        "allow": ("Data.LevelName",),
    }
}


def _build_routes() -> List[dict]:
    routes: List[dict] = []
    for carrier_name, carrier in CARRIERS.items():
        for key in carrier["keys"]:
            routes.append(
                {
                    "key": key,
                    "applies_to": tuple(carrier["applies_to"]),
                    "shape": carrier["shape"],
                    "mc_band": "any",
                    "extractor": carrier["extractor"],
                    "rebuilder": carrier["rebuilder"],
                    "truth_case": _truth_case(carrier_name, key),
                    # 「默认从 key 派生」——键名即预筛词
                    "prefilter": key in PREFILTER_WORDS,
                    "source": carrier["source"],
                }
            )
    return routes


def _truth_case(carrier_name: str, key: str) -> dict:
    """一条「原命令 → 译文 → 重建整行」用例（仅登记，执行属 cmdkit 批次）。"""
    if carrier_name == "sign":
        side = key
        return {
            "original": f"setblock 10 64 10 minecraft:oak_sign{{{side}:{{messages:['Hello','','','']}}}}",
            "translated": "你好",
            "rebuilt": f"setblock 10 64 10 minecraft:oak_sign{{{side}:{{messages:['你好','','','']}}}}",
        }
    if carrier_name == "command":
        return {
            "original": f"data merge block 0 0 0 {{id:\"minecraft:command_block\",{key}:'tellraw @a {{text:\"Hi\"}}'}}",
            "translated": "大家好",
            "rebuilt": f"data merge block 0 0 0 {{id:\"minecraft:command_block\",{key}:'tellraw @a {{text:\"大家好\"}}'}}",
        }
    if carrier_name == "list":
        return {
            "original": f'give @s stick[{key}=["Line one"]]',
            "translated": "第一行",
            "rebuilt": f'give @s stick[{key}=["第一行"]]',
        }
    return {
        "original": f'give @s stick[{key}="Magic Wand"]',
        "translated": "魔法棒",
        "rebuilt": f'give @s stick[{key}="魔法棒"]',
    }


#: 14 条路由（键名 → 记录）。
ROUTES: List[dict] = _build_routes()

#: 键名 → NBT 类型号（类型号是查表值，不属记录字段）。
ROUTE_TYPES: Dict[str, int] = {
    key: carrier["nbt_type"] for carrier in CARRIERS.values() for key in carrier["keys"]
}


def _build_records() -> List[dict]:
    records: List[dict] = []
    for route in ROUTES:
        records.append({name: route[name] for name in RECORD_FIELDS})
    for pattern, family, example in COMMAND_PATTERNS:
        records.append(
            {
                "key": pattern,
                "applies_to": ("mcfunction",),
                "shape": "positional",
                "mc_band": "any",
                "extractor": f"extract_cmd_{family}",
                "rebuilder": f"rebuild_cmd_{family}",
                "truth_case": {"original": example, "translated": "", "rebuilt": ""},
                "prefilter": False,
                "source": f"位置型命令正则（覆盖 {family} 命令族）",
            }
        )
    return sorted(records, key=lambda record: str(record["key"]))


#: 供 `detect` 编译使用的正则（大小写不敏感）。
COMPILED_PATTERNS: Sequence[tuple] = tuple(
    (re.compile(pattern, re.IGNORECASE), family) for pattern, family, _example in COMMAND_PATTERNS
)


def serialize() -> List[dict]:
    """按 `key` 排序的记录集（可 `entries.canon()`，跨进程稳定）。"""
    return _build_records()


def registry_hash() -> str:
    """`registry_hash = sha256(canon(registry 序列化后的记录集))`（64 位全哈希）。"""
    import hashlib

    return hashlib.sha256(entries.canon(serialize())).hexdigest()


def prefilter_words() -> tuple:
    """预筛词表（`prefilter.py` 的唯一词表来源）。"""
    return PREFILTER_WORDS


# --------------------------------------------------------------------------
# 双向断言
# --------------------------------------------------------------------------


def check_routes() -> None:
    """双向断言的具体实现；任一不满足即抛 `AssertionError`。"""
    route_keys = {route["key"] for route in ROUTES}

    # 第 1 条：每条 prefilter=True 的路由键都在预筛词表里（防整块静默跳过）
    for route in ROUTES:
        if route["prefilter"]:
            if route["key"] not in PREFILTER_WORDS:
                raise AssertionError(
                    f"路由 {route['key']!r} 标记 prefilter=True 但不在预筛词表内"
                    "（prefilter=False 的键不参与本断言）"
                )

    # 第 2 条：每个预筛词都有归属：已登记路由键 / 载体键 / recall_only
    owners = route_keys | set(DERIVED_KEYS)
    for word in PREFILTER_WORDS:
        if word in owners:
            continue
        if word in RECALL_ONLY:
            if not RECALL_ONLY[word].strip():
                raise AssertionError(f"recall_only 词 {word!r} 缺少安全理由")
            continue
        raise AssertionError(
            f"预筛词 {word!r} 既无已登记路由键、也不在 recall_only 清单内"
        )

    # 大小写一致性：三处必须同时收录 Command 与 command
    for place, container in (
        ("路由", route_keys),
        ("预筛词", set(PREFILTER_WORDS)),
        ("CMD_CARRIER_KEYS", set(CMD_CARRIER_KEYS)),
    ):
        for form in ("Command", "command"):
            if form not in container:
                raise AssertionError(f"{place} 缺少 {form!r}（大小写一致性）")

    if len(ROUTES) != 14:
        raise AssertionError(f"必须逐条落地 14 条路由，实际 {len(ROUTES)}")
    # 22 个原词 + `EXTRA_SOURCE_WORDS` 扩展词；规模由常量派生，不写死数字。
    if len(PREFILTER_WORDS) != PREFILTER_WORDS_TOTAL:
        raise AssertionError(
            f"预筛词应为 {PREFILTER_WORDS_BASE} + {len(EXTRA_SOURCE_WORDS)} 个扩展 = "
            f"{PREFILTER_WORDS_TOTAL}，实际 {len(PREFILTER_WORDS)}"
        )
    if len(COMMAND_PATTERNS) != 7:
        raise AssertionError(f"必须登记 7 条正则，实际 {len(COMMAND_PATTERNS)}")
