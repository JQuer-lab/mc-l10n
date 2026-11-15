"""能力登记表与 `selftest()` 双向断言（规格 5.1 / 5.2 / 5.3，附录 A.1–A.4 / A.6）。

本模块是**键名唯一来源**（I8）：A.1 路由、A.2 预筛词、A.3 命令正则、A.4 键集合、
A.6 `exempt` / `scope_exempt` 都只在这里登记一份，其它模块（`prefilter` /
`detect` / `classify`）一律从这里派生，不得另抄一份清单。

* 记录 schema 严格按 5.1 九个字段：`key` / `applies_to` / `shape` / `mc_band` /
  `extractor` / `rebuilder` / `truth_case` / `prefilter` / `source`。
* A.1 的 **14 条路由逐条落地**（不按载体行或键名去重）；`front_text` /
  `back_text` **只登记类型号 10**，类型号 9 的旧路由不得出现。
* `extractor` / `rebuilder` 只是**函数名登记**：落地在后续批次的 `cmdkit.py` /
  `apply.py`；名字缺失（`None`）的条目按 5.1 落 `unsupported`。
  `truth_case` 同理只登记数据（5.1 第 7 字段要求的「一条」用例），
  其**执行**属 `cmdkit` 落地后的真值用例，本批不执行。
* `registry_hash()` 取 `sha256(canon(serialize()))`（64 位全哈希，4.6）；
  `serialize()` 按 `key` 排序，保证跨进程稳定。

自测：`python scripts/registry.py`，全过打印 `PASS registry` 并以 0 退出。
"""

from __future__ import annotations

import re
import sys
from typing import Dict, List, Mapping, Sequence

import entries

#: 5.1 的记录字段（顺序即 `serialize()` 的输出顺序）。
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

#: 5.1 `applies_to` 允许的文件种类。
APPLIES_TO = ("world_chunk", "aux_dat", "structure", "mcfunction", "json", "lang")

#: 5.1 `shape` 允许的值形态。
SHAPES = ("str", "list[str]", "compound", "component", "positional")

#: 5.1 `mc_band` 允许取值。
MC_BANDS = ("pre-1.21.5", "post-1.21.5", "any")

#: A.1 六类载体：键名、NBT 类型号、值形态、适用文件、规范依据。
#: **14 个键名由此唯一派生**，预筛词的 14 个派生词也从这里来（A.2）。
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
        "source": "Minecraft Wiki: 物品数据组件 custom_name / item_name 与实体 CustomName 为字符串（A.1）",
    },
    "book": {
        "keys": ("raw",),
        "nbt_type": 8,
        "shape": "str",
        "applies_to": ("world_chunk",),
        "extractor": "extract_carrier_str",
        "rebuilder": "rebuild_carrier_str",
        "source": "Minecraft Wiki: 成书页文本 raw 为字符串（A.1 / 4.3 book 组）",
    },
    "text": {
        "keys": ("text",),
        "nbt_type": 8,
        "shape": "str",
        "applies_to": ("world_chunk",),
        "extractor": "extract_carrier_str",
        "rebuilder": "rebuild_carrier_str",
        "source": "Minecraft Wiki: 文本组件 text 字段为字符串（A.1）",
    },
    "command": {
        "keys": ("Command", "command"),
        "nbt_type": 8,
        "shape": "str",
        "applies_to": ("world_chunk", "mcfunction"),
        "extractor": "extract_carrier_command",
        "rebuilder": "rebuild_carrier_command",
        "source": "Minecraft Wiki: 命令方块 NBT 键 Command 及其小写别名 command 为字符串（A.1 / A.2 MUST）",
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

#: A.1 的 14 个键名（唯一派生结果，不得手工抄写）。
DERIVED_KEYS: tuple = tuple(
    key for carrier in CARRIERS.values() for key in carrier["keys"]
)

#: A.2 的 10 个补录词（`pages` / `lore` 与派生重复，去重后合计 22）。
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

#: P1-A：随扩展来源同步补进预筛表的 6 个词。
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

#: A.2 的预筛词：14 个派生 + 补录去重 + P1-A 扩展（顺序固定：派生在前、补录按 A.2 原文、
#: 扩展词按 `EXTRA_SOURCE_WORDS` 顺序）。
PREFILTER_WORDS: tuple = tuple(
    dict.fromkeys(
        list(DERIVED_KEYS) + list(SUPPLEMENT_WORDS) + list(EXTRA_SOURCE_WORDS)
    )
)

#: P1-A：预筛词表规模（`python` 断言与 `prefilter` 自测共用的单一常量，I8）。
PREFILTER_WORDS_BASE = 22
PREFILTER_WORDS_TOTAL = PREFILTER_WORDS_BASE + len(EXTRA_SOURCE_WORDS)

#: A.2 `recall_only` 初始清单：作为顶层独立键命中预筛但无独立可收路径，仅用于召回。
RECALL_ONLY: Dict[str, str] = {
    "with": "A.4：with 是 translate 组件的插值参数列表，顶层独立出现时无独立可收路径，"
    "只在命令串 / SNBT 内联语境下有效；保留纯为召回，删除前须用 prefilter=False 全量对照。",
    "extra": "A.4：组件 extra 链内的字面量由 text 载体收走（9.2 #6），"
    "顶层 extra 键本身无独立可收路径，仅召回。",
    "fallback": "A.4：fallback 只在 translate 组件降级时渲染，NBT 树内无独立可收路径，仅召回。",
    "title": "A.3：title / subtitle / actionbar 作为命令参数出现时由位置型正则收；"
    "作为顶层独立 NBT 键无独立可收路径，仅召回。",
    "subtitle": "A.3：同 title，参数位由位置型正则收，顶层裸键仅召回。",
    "actionbar": "A.3：同 title，actionbar 参数位由 title 正则收，顶层裸键仅召回。",
    "description": "A.4：advancement 的 description 由 json_string 载体按 JSON 路径收；"
    "顶层裸键出现时仅召回。",
    "messages": "A.2 MUST：messages 作为顶层独立键无独立可收路径；但 front_text / "
    "back_text（类型号 10）下的 messages（类型号 9）由 sign 载体展开为 4 槽并建成 face 组条目，"
    "**有确定可收路径，不得据 recall_only 跳过**（4.3 / A.1）。",
    # -- P1-A：扩展来源词（纯召回，不为它们登记 A.1 路由） ---------------------
    # 这 6 个词描述的是**载体 / 来源名**（`bossbar` 是命令族与 `custom_boss_events.dat`、
    # `team`/`scoreboard` 是命令族与 `scoreboard.dat`、`text_display` 是实体类型、
    # `dialogue` 是 1.21.5+ 的 JSON 结构），不是 NBT 键名，因此没有「按该键名取值」的
    # 独立可收路径 —— 收路径分别由 `detect` 的 I-01 辅助键 / I-03 实体类型 /
    # `_scan_json` 承担。它们在预筛表里的唯一作用是**召回**：让含这些子串的区块
    # 不被 `prefilter` 整块跳过，从而把机会交给内容启发式（I-05）与路径模式。
    #
    # 注意 prefilter **只作用于 `.mca`**（`detect._scan_mca` 是唯一调用点）：
    # 本图的 bossbar/scoreboard 都来自 `data/*.dat`，本来就不走这层 —— 加词是为
    # 以后换成把这些串写进区块 NBT 的图兜底，本图预期 +0。
    "bossbar": "P1-A：来源词（命令族 / custom_boss_events.dat 的 Name），纯召回；"
    "实际收路径在 detect 的 `_aux_simple_key`，不靠键名匹配。",
    "team": "P1-A：来源词（命令族 / scoreboard.dat 的 Teams），纯召回；"
    "实际收路径是 detect 的 I-01 辅助键（`_aux_scoreboard_key`）。",
    "scoreboard": "P1-A：来源词（命令族 / scoreboard.dat），纯召回；"
    "实际收路径是 A.3 位置型正则 + I-01 辅助键。",
    "storage": "P1-A：来源词（`data … storage` 命令），纯召回；"
    "实际收路径是 P0-C 在 `data` 族解析后补的裸字符串判定。",
    "text_display": "P1-A：来源词（实体类型 `minecraft:text_display`），纯召回；"
    "实际收路径是 detect 的 I-03（`TEXT_DISPLAY_KIND` 沿子树传递）。",
    "dialogue": "P1-A：来源词（1.21.5+ dialogue 的 JSON 结构键），纯召回；"
    "实际收路径是 `_scan_json` 的路径模式 + I-05 内容启发式兜底。",
}

#: A.3 的 7 条位置型命令正则（紧凑写法、无字面空格、大小写不敏感）。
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
# K1 / D33：命令族单一登记表（I8）
# --------------------------------------------------------------------------

#: 命令族登记表 —— `check.known_prefixes()`（census 第 2 道）与 `cmdkit._detect()`
#: （unsupported 第 1 道）的**唯一来源**，两道闸门不得各维护一份清单（5.5 #2 / I8）。
#: 键 = 命令首词（小写、去前导 '/'），值 = 该族的处理类别：
#:
#: * ``"pattern"`` —— A.3 七条位置型正则 + A.4 三条自有前缀（8 族）。已有专门的
#:   字面量提取与 `cmdkit.rebuild_line()` 整行重建；A.3 前缀未命中的合法子命令形态
#:   （`scoreboard players reset …`、`bossbar set … value 7` 等）由 `_detect` 兜底为
#:   「已认出、无字面量」，不掉回 `other`、不产生 `unsupported`。
#: * ``"component"`` —— 命令体确实可携带键名文本组件（`custom_name` / `text` /
#:   `messages` / `pages` …）。复用 `cmdkit` 既有通用扫描器 `_scan_literals()` 与
#:   `rebuild_line()`，**不新造逐族重建器**（K1「不要为它们硬造写回器」）。
#: * ``"structural"`` —— 纯结构命令、无玩家可见文本。`scan_line()` 判
#:   「已认出、无字面量」，不建条目、不产生 `unsupported`，也**不登记 exempt**
#:   （5.5 #1 的判据本身不放宽，更不许把 35 族一把梭 exempt 掉）。
#:
#: 分类依据（只读实测，见交付报告 ④）：真图 `Against Iskerside [26.3]` 的
#: 37 个 census 首词桶与 3836 条 `unsupported` 逐族扫描。30 个表外前缀里
#: 只有 `execute` / `data` / `summon` 三族出现非空可收字面量（分别 14 / 3 / 10 行），
#: 其余 27 族非空可收字面量均为 0。`say` 不在真图 census 内，但属 A.4 自有前缀，
#: 一并登记以保持表内前缀与 `EXTRA_PATTERNS` 同源。
COMMAND_FAMILY_CLASSES: tuple = ("pattern", "component", "structural")

COMMAND_FAMILIES: Dict[str, str] = {
    # -- A.3 七条正则 + A.4 三条自有前缀（8 族） ------------------------------
    "tellraw": "pattern",
    "title": "pattern",
    "scoreboard": "pattern",
    "bossbar": "pattern",
    "team": "pattern",
    "say": "pattern",
    "give": "pattern",
    "setblock": "pattern",
    # -- 真图实测可携带文本组件（5 族） ---------------------------------------
    "execute": "component",
    "data": "component",
    "summon": "component",
    # I-01（P0）：`clear <targets> <item_predicate>` 的谓词里可带 `lore` / `item_name` /
    # `custom_name` 组件。归 structural 时一条都收不到，而物品端（`Items[*].components`
    # / `summon` 的 `equipment`）照样翻 ⇒ `clear … glass_bottle[lore=[英文]]` 匹配不上
    # 中文 lore 的瓶子，条件链断、关卡卡死。判据同 `item`：走通用扫描器按键名抽取。
    "clear": "component",
    # P0-A：`item … stick[item_name="…"]` / `diamond{custom_name:"…"}` 的内联组件是
    # 真漏点（归 structural 时 `_collect` 直接 return []，一条都收不到）。改归 component
    # 后走既有通用扫描器递归抽取，写回仍由同一条 `rebuild_line()` 整行重建。
    # `loot` 不登记 ⇒ 落 `other`（标准写法不携带玩家可见文本，不构成漏扫）。
    "item": "component",
    # -- 纯结构命令、无玩家可见文本（84 族，I-01 一次补齐） ---------------------
    #
    # 这张表此前是「真图撞上一个补一个」，于是每遇到没见过的原版命令（`setworldspawn`
    # 就是最新一例）都会整行进 `unsupported`、把第 1 道闸门卡死。I-01 改成**一次性
    # 全量**登记，依据两档证据（R55，不许凭记忆补）：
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
    #   * `pattern` 8 族：显示名/正文是**位置参数**（A.3 七条正则 + `say` 自有前缀）；
    #   * `component` 5 族：参数里嵌**文本组件 JSON / SNBT**（`execute` / `data` /
    #     `summon` / `item`，见上方 P0-A 注释；`clear` 见 I-01 注释）；
    #   * `structural` 84 族：纯 ID / 坐标 / 数值 / 枚举，无自由文本。
    #     `return run <子命令>` 的已知限制照旧（`return` 归 structural 即 0 字面量）。
    #
    # **故意不入表**：`msg` / `w` / `me` / `tm` / `teammsg` —— 它们的正文是玩家可见聊天
    # 文本，但形态是「纯文本参数」而非组件 JSON，按 structural 入表等于把「表外卡死」
    # 换成「已认领但静默不翻」，更糟。它们要等一个 `message` 类才能正确抽取/写回，
    # 属单独立项（规划 §9）；`tell` 是同一笔历史欠账，暂时仍按 structural 登记。
    # 另：`setworldspawn` 这类**将来**才用到的命令，可先用配置
    # `extra_structural_commands` 放行（`family_class()`，I-02），不必改源码。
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
    "tell": "structural",          "test": "structural",
    "tick": "structural",          "time": "structural",
    "tp": "structural",            "transfer": "structural",
    "trigger": "structural",       "unpublish": "structural",
    "version": "structural",       "warden_spawn_tracker": "structural",
    "waypoint": "structural",      "weather": "structural",
    "whitelist": "structural",     "worldborder": "structural",
    "xp": "structural",
}

#: 追加命令的词形（与 `config._check_command_list()` 同一口径；小写、无空格）。
_EXTRA_COMMAND_WORD = re.compile(r"^[a-z0-9_-]{1,32}$")

#: 配置追加的 `structural` 命令（I-02 表外命令的人工放行口）。
#:
#: **只允许追加成 structural**：开「配置能让工具翻任意命令」的口子会把漏翻洗成正常。
#: 进程级注入（`set_extra_structural()`），由 `apply_config()` 从
#: `cfg["extra_structural_commands"]` 灌入；`selftest` 前用空集复位。
#: 已登记在 `COMMAND_FAMILIES` 里的词以登记表为准（追加不会改类别）。
_EXTRA_STRUCTURAL: frozenset = frozenset()


def set_extra_structural(words: Sequence[str] | None = None) -> frozenset:
    """设置进程级追加的 `structural` 命令（I-02）；传 `None` / 空即清空。

    词形由 `config._check_command_list()` 把关；这里再兜一次（同进程内直接调用时
    可能绕过配置校验），非法词**静默丢弃**而不是抛错 —— 它是「放行口」，不是数据源。
    """
    global _EXTRA_STRUCTURAL
    cleaned = set()
    for word in words or ():
        text = str(word).strip().lower()
        if _EXTRA_COMMAND_WORD.match(text):
            cleaned.add(text)
    _EXTRA_STRUCTURAL = frozenset(cleaned)
    return _EXTRA_STRUCTURAL


def extra_structural() -> frozenset:
    """当前进程追加的 `structural` 命令集（`check.known_prefixes()` 要取并集）。"""
    return _EXTRA_STRUCTURAL


def family_class(word: str) -> str | None:
    """命令首词 → 类别（`pattern` / `component` / `structural`），未知返回 `None`。

    I8：`cmdkit._detect()` / `_collect()` / `check.known_prefixes()` 都走这一份，
    不许各自维护「登记表 + 配置」两套清单。登记表优先于配置追加。
    """
    known = COMMAND_FAMILIES.get(word)
    if known is not None:
        return known
    return "structural" if word in _EXTRA_STRUCTURAL else None


def apply_config(cfg: Mapping[str, object] | None) -> frozenset:
    """把配置里的 `extra_structural_commands` 灌进本进程（I-02）。

    不读文件、不校验（那是 `config.py` 的事）—— 只取一个键，让 `scan` / `check` /
    `apply` / `translate` 在各自的 `config.load()` 之后调用一行即可。
    """
    value = (cfg or {}).get("extra_structural_commands")
    return set_extra_structural(value if isinstance(value, (list, tuple)) else None)

#: 从登记表派生的只读集合（**只含表内族**；判定一律走 `family_class()`，它会并上
#: 配置追加的 `structural` 词 —— I-02。直接拿这两个集合做 `in` 判断会漏掉追加项）。
COMPONENT_FAMILIES: frozenset = frozenset(
    name for name, cls in COMMAND_FAMILIES.items() if cls == "component"
)
STRUCTURAL_FAMILIES: frozenset = frozenset(
    name for name, cls in COMMAND_FAMILIES.items() if cls == "structural"
)

#: `.mcfunction` 宏行（行首 `$`）。宏参数 `$(var)` 可以在任意位置出现（引号内、NBT 里、
#: 甚至整个首词就是 `$(thecommand)`），静态解析不可靠；真图实测 140 条宏行里 25 条带
#: 引号字面量，逐条看完全是物品 ID / `tag=` / NBT 键值，没有一句自然语言
#: （`[A-Za-z]{2,}\s+[A-Za-z]{2,}` 零命中）⇒ 整体归 structural、不抽任何文本，零损失。
#:
#: 单独成族而**不塞进 `COMMAND_FAMILIES`**：它没有「首词 + 参数」的固定形态，
#: 塞进去会破坏 `selftest()` 的合成行校验（那里会拿族名造一行命令去跑）。
MACRO_FAMILY = "macro"


def command_word(text: str) -> str:
    """命令首词（小写、去前导空白与单个 '/'）；census 桶键与 `_detect` 共用。

    I8：`detect._first_word()` 与 `cmdkit` 的首词判定都走这一份，避免两套实现
    在「前导斜杠 / 大小写」上漂移（`check.known_prefixes()` 也用本表同一口径）。

    D46：`$` 开头的宏行一律归 `MACRO_FAMILY` 一个桶 —— 否则 `$execute` /
    `$$(command1)` / `$(thecommand)` 会各成一句「表外前缀」，把第 2 道闸门卡死。
    """
    stripped = (text or "").strip().lstrip("/")
    if stripped.startswith("$"):
        return MACRO_FAMILY
    return stripped.split()[0].lower() if stripped else ""


#: A.4 内联文本键。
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
)

#: A.4 `.mcfunction` 内联键 = INLINE_TEXT_KEYS ∪ {name}（JSON 的 name 常为模型部件名，不得处理）。
INLINE_KEYS_FUNC: tuple = tuple(dict.fromkeys(list(INLINE_TEXT_KEYS) + ["name"]))

#: A.4 数组文本键。
ARRAY_TEXT_KEYS: tuple = ("messages", "pages", "lore", "with", "extra", "fallback")

#: A.4 命令载体键（`LastOutput` 在册但不处理）。
CMD_CARRIER_KEYS: tuple = ("Command", "command", "LastOutput", "CommandBlockOutput")

#: A.4 辅助文件键。
#:
#: P0-B（**方向与 plan v1.1.1 原文相反，按字节码校正**）：plan 说「1.13+ 实际键是
#: `Prefix`/`Suffix`，`MemberNamePrefix`/`Suffix` 是旧键名」——**这是错的**。
#: 从 `26.3-Fabric 0.19.5.jar` 的 `net/minecraft/world/scores/PlayerTeam$Packed.class`
#: Codec 静态初始化直接读出字段名为：
#: `Name / DisplayName / TeamColor / AllowFriendlyFire / SeeFriendlyInvisibles /
#:  MemberNamePrefix / MemberNameSuffix / NameTagVisibility / DeathMessageVisibility /
#:  CollisionRule / Players` —— **没有 `Prefix` / `Suffix`**。
#: 所以 `MemberNamePrefix` / `MemberNameSuffix` 才是 26.3 的现役键名。
#:
#: 仍然把 `Prefix` / `Suffix` 一并登记：旧版本存档或第三方工具会写出这两个键，
#: 多认两个词没有副作用 —— `_aux_scoreboard_key()` 还要求父路径命中
#: `data.Teams[n]` / `data.Objectives[n]`，别处的 `Prefix` 进不来。
#:
#: `bossbar` 见 `detect._aux_simple_key()`（P2-B）；`map` / `clock` / `player` 是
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

#: A.1 组件键。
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
)

#: A.1 显示样式键。
DISPLAY_KEYS: tuple = ("see_through", "line_width", "background", "text_opacity")

#: A.4 注记（不得据「不处理」为由整块跳过）。
NOTES: Dict[str, str] = {
    "LastOutput": "A.4：LastOutput 不处理（命令方块输出快照不是稳定的玩家可见文本来源）",
    "selector": "A.4：@e[name=…] 是选择器，不得作为显示名处理",
    "Command": "A.2 MUST：Command 与 command 两种大小写形态必须同时收录（预筛为裸子串匹配）",
}

#: A.6 `exempt` 键：结构已识别、但本质不该翻；`classify` 见该键直接置 kept / skipped。
_EXEMPT_REASONS: Dict[str, str] = {
    "playsound": "A.6：playsound 的参数位是音效标识符，翻译后无对应资源，属本来不该翻",
    "translate": "A.6 / 8.5：translate:\"X\" 的键值是翻译键，patch 会让客户端取不到译文",
    "hidden_nbt_name": "A.6：隐藏 NBT 名（不渲染的字段名）不属玩家可见文本",
    "runtime_query": "A.6 / 4.3 #4：运行时查询（{\"score\":…} / {\"selector\":…} 等）由客户端"
    "求值后渲染，槽里存的是查询表达式而非可读文本，patching 会破坏查询",
}

EXEMPT_KEYS: Dict[str, dict] = {
    key: {"reason": reason, "why": f"exempt:{key}"}
    for key, reason in _EXEMPT_REASONS.items()
}

#: A.6 `scope_exempt` 键：结构有效但按 2.3 #8 属范围外；优先于 dispatchable。
SCOPE_EXEMPT_KEYS: Dict[str, dict] = {
    "level.dat": {
        "reason": "A.6 / 2.3 #8：level.dat 除 Data.LevelName 外的全部字段（玩家名 / 世界设置 / "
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
                    # 5.1：「默认从 key 派生」——键名即预筛词
                    "prefilter": key in PREFILTER_WORDS,
                    "source": carrier["source"],
                }
            )
    return routes


def _truth_case(carrier_name: str, key: str) -> dict:
    """5.1 第 7 字段：一条「原命令 → 译文 → 重建整行」用例（仅登记，执行属 cmdkit 批次）。"""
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


#: A.1 的 14 条路由（键名 → 记录）。
ROUTES: List[dict] = _build_routes()

#: 键名 → NBT 类型号（A.1 的类型号是查表值，不属 5.1 的记录字段）。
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
                "source": f"A.3 位置型命令正则（覆盖 {family} 命令族）",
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
    """4.6 `registry_hash = sha256(canon(registry 序列化后的记录集))`（64 位全哈希）。"""
    import hashlib

    return hashlib.sha256(entries.canon(serialize())).hexdigest()


def prefilter_words() -> tuple:
    """A.2 的 22 个预筛词（`prefilter.py` 的唯一词表来源）。"""
    return PREFILTER_WORDS


# --------------------------------------------------------------------------
# 5.3 双向断言
# --------------------------------------------------------------------------


def check_routes() -> None:
    """5.3 双向断言的具体实现；任一不满足即抛 `AssertionError`。"""
    route_keys = {route["key"] for route in ROUTES}

    # 5.3 #1：每条 prefilter=True 的路由键都在预筛词表里（防整块静默跳过）
    for route in ROUTES:
        if route["prefilter"]:
            if route["key"] not in PREFILTER_WORDS:
                raise AssertionError(
                    f"路由 {route['key']!r} 标记 prefilter=True 但不在 A.2 预筛词表内"
                    "（prefilter=False 的键不参与本断言，5.3 #1）"
                )

    # 5.3 #2：每个预筛词都有归属：已登记路由键 / 载体键 / recall_only
    owners = route_keys | set(DERIVED_KEYS)
    for word in PREFILTER_WORDS:
        if word in owners:
            continue
        if word in RECALL_ONLY:
            if not RECALL_ONLY[word].strip():
                raise AssertionError(f"recall_only 词 {word!r} 缺少安全理由（5.3 #2）")
            continue
        raise AssertionError(
            f"预筛词 {word!r} 既无已登记路由键、也不在 recall_only 清单内（5.3 #2）"
        )

    # 大小写一致性：A.1 / A.2 / A.4 三处必须同时收录 Command 与 command
    for place, container in (
        ("A.1 路由", route_keys),
        ("A.2 预筛词", set(PREFILTER_WORDS)),
        ("A.4 CMD_CARRIER_KEYS", set(CMD_CARRIER_KEYS)),
    ):
        for form in ("Command", "command"):
            if form not in container:
                raise AssertionError(f"{place} 缺少 {form!r}（A.2 大小写一致性 MUST）")

    if len(ROUTES) != 14:
        raise AssertionError(f"A.1 必须逐条落地 14 条路由，实际 {len(ROUTES)}")
    # P1-A：22 个 A.2 原词 + `EXTRA_SOURCE_WORDS` 扩展词；规模由常量派生，不写死数字。
    if len(PREFILTER_WORDS) != PREFILTER_WORDS_TOTAL:
        raise AssertionError(
            f"预筛词应为 {PREFILTER_WORDS_BASE} + {len(EXTRA_SOURCE_WORDS)} 个扩展 = "
            f"{PREFILTER_WORDS_TOTAL}，实际 {len(PREFILTER_WORDS)}"
        )
    if len(COMMAND_PATTERNS) != 7:
        raise AssertionError(f"A.3 必须登记 7 条正则，实际 {len(COMMAND_PATTERNS)}")


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------

_CASES: List = []


def _case(fn):
    _CASES.append(fn)
    return fn


@_case
def case_fourteen_routes() -> None:
    assert len(ROUTES) == 14, f"A.1 应为 14 条路由，实际 {len(ROUTES)}"
    assert len({route["key"] for route in ROUTES}) == 14, "14 条路由的键名必须互不相同"
    assert len(DERIVED_KEYS) == 14, f"A.1 应为 14 个不同键名，实际 {len(DERIVED_KEYS)}"
    for route in ROUTES:
        for name in RECORD_FIELDS:
            assert name in route, f"记录缺少 5.1 字段 {name}"
        assert set(route) == set(RECORD_FIELDS), f"记录字段必须严格按 5.1: {sorted(route)}"
        assert route["shape"] in SHAPES, f"shape 不在枚举内: {route['shape']}"
        assert route["mc_band"] in MC_BANDS, f"mc_band 不在枚举内: {route['mc_band']}"
        assert set(route["applies_to"]) <= set(APPLIES_TO), f"applies_to 越界: {route['applies_to']}"


@_case
def case_sign_routes_use_type_ten() -> None:
    for key in ("front_text", "back_text"):
        assert ROUTE_TYPES[key] == 10, f"{key} 必须是类型号 10（A.1 类型号依据）"
    pairs = {(route["key"], ROUTE_TYPES[route["key"]]) for route in ROUTES}
    assert ("front_text", 9) not in pairs, "类型号 9 的 front_text 旧路由不得出现"
    assert ("back_text", 9) not in pairs, "类型号 9 的 back_text 旧路由不得出现"
    for key in ("minecraft:custom_name", "CustomName", "raw", "text", "Command", "command"):
        assert ROUTE_TYPES[key] == 8, f"{key} 必须是 TAG_String（类型号 8）"
    for key in ("lore", "pages", "separator"):
        assert ROUTE_TYPES[key] == 9, f"{key} 必须是 TAG_List（类型号 9）"


@_case
def case_command_two_cases_present() -> None:
    keys = {route["key"] for route in ROUTES}
    assert "Command" in keys and "command" in keys, "A.1 必须同时登记 Command 与 command"
    assert "Command" in PREFILTER_WORDS and "command" in PREFILTER_WORDS, (
        "A.2 必须同时收录两种大小写"
    )
    assert "Command" in CMD_CARRIER_KEYS and "command" in CMD_CARRIER_KEYS, (
        "A.4 CMD_CARRIER_KEYS 必须同时收录两种大小写"
    )
    assert "LastOutput" in CMD_CARRIER_KEYS, "LastOutput 在册（但不处理）"
    assert "LastOutput" in NOTES, "LastOutput 的不处理口径须有注记"


@_case
def case_prefilter_words_twenty_two() -> None:
    """A.2 的 22 个原词 + P1-A 的扩展词，去重、派生在前、扩展在后。

    数量断言改为**按常量派生**（`PREFILTER_WORDS_TOTAL`），不再写死 22 —— 但 22 这个
    基线本身仍被钉住（`PREFILTER_WORDS_BASE`），防止有人顺手删原词。
    """
    assert PREFILTER_WORDS_BASE == 22, "A.2 基线必须仍是 22 个词"
    assert len(PREFILTER_WORDS) == PREFILTER_WORDS_TOTAL, (
        f"预筛词应为 {PREFILTER_WORDS_TOTAL} 个，实际 {len(PREFILTER_WORDS)}"
    )
    assert len(set(PREFILTER_WORDS)) == PREFILTER_WORDS_TOTAL, "预筛词必须去重"
    derived = set(DERIVED_KEYS)
    assert derived <= set(PREFILTER_WORDS), "14 个派生词必须全在预筛表内"
    assert PREFILTER_WORDS[:14] == DERIVED_KEYS, "派生词必须由 CARRIERS.keys 派生且排在前面"
    supplements = set(PREFILTER_WORDS[14:]) - set(EXTRA_SOURCE_WORDS)
    assert supplements == {"messages", "with", "extra", "fallback", "title", "subtitle",
                           "actionbar", "description"}, f"补录词不符: {sorted(supplements)}"
    # P1-A：扩展词必须真的进了词表（否则对应来源的区块会被 prefilter 整块跳过）
    for word in ("bossbar", "team", "scoreboard", "storage", "text_display", "dialogue"):
        assert word in PREFILTER_WORDS, f"扩展来源词 {word!r} 必须在预筛表内"
    # 明令不许加的高命中词，一个都不许进来
    for poison in ("map", "clock", "line_width"):
        assert poison not in PREFILTER_WORDS, (
            f"{poison!r} 命中率过高（map 97.4% 区块），会解析量爆炸，不得进预筛表"
        )


@_case
def case_recall_only_has_reasons() -> None:
    expected = {
        "with",
        "extra",
        "fallback",
        "title",
        "subtitle",
        "actionbar",
        "description",
        "messages",
    } | set(EXTRA_SOURCE_WORDS)
    assert set(RECALL_ONLY) == expected, f"recall_only 初始清单不符: {sorted(RECALL_ONLY)}"
    for word, reason in RECALL_ONLY.items():
        assert reason.strip(), f"recall_only 词 {word} 必须有安全理由"
        assert word in PREFILTER_WORDS, f"recall_only 词 {word} 必须在预筛表内"
    assert "不得据 recall_only 跳过" in RECALL_ONLY["messages"], (
        "messages 的收路径闭合口径必须写明（A.2 MUST）"
    )


@_case
def case_command_patterns() -> None:
    assert len(COMMAND_PATTERNS) == 7, f"A.3 应为 7 条正则，实际 {len(COMMAND_PATTERNS)}"
    families = {family for _pattern, family, _example in COMMAND_PATTERNS}
    assert families == {"tellraw", "title", "scoreboard", "bossbar", "team"}, (
        f"应覆盖 5 类命令族，实际 {sorted(families)}"
    )
    for pattern, _family, _example in COMMAND_PATTERNS:
        assert " " not in pattern, f"A.3 要求紧凑写法（无字面空格）: {pattern!r}"
        compiled = re.compile(pattern, re.IGNORECASE)
        assert compiled.search("TELLRAW @a {text:'x'}") or "tellraw" not in pattern, (
            "大小写不敏感编译失败"
        )
    assert COMPILED_PATTERNS[0][0].search("Tellraw @a {text:'x'}"), "编译后的正则应不区分大小写"


@_case
def case_command_family_table() -> None:
    """K1 / D33：命令族登记表是 census 与命令识别的唯一来源，且不许一把梭 exempt。

    A.3 七条正则与 `serialize()` 14+7=21 条记录的硬约束**不变**：新族登记在
    `COMMAND_FAMILIES`，不往 `COMMAND_PATTERNS` 里塞位置型正则（那 7 条只描述
    「显示名是位置参数」的五族，语义不同）。
    """
    # I-01：8 pattern + 5 component + 84 structural = 97 族（wiki 命令总表 + jar 实证）
    # 历史：P0-A 把 item 从 structural 提为 component（32 族）；D46 补过 6 个；
    # I-01 一次补齐到 85（含 `setworldspawn`，它此前让第 1/2 道闸门同时卡死）；
    # I-01(P0) 再把 `clear` 提为 component（85 → 84，族总数不变）。
    assert len(COMMAND_FAMILIES) == 97, (
        f"8 pattern + 5 component + 84 structural = 97 族，实际 {len(COMMAND_FAMILIES)}"
    )
    assert set(COMMAND_FAMILIES.values()) == set(COMMAND_FAMILY_CLASSES), (
        "登记类别必须严格取三值之一"
    )
    pattern_families = {name for name, cls in COMMAND_FAMILIES.items() if cls == "pattern"}
    assert pattern_families == {
        "tellraw", "title", "scoreboard", "bossbar", "team", "say", "give", "setblock",
    }, f"pattern 八族必须恰是 A.3 + A.4 已有族: {sorted(pattern_families)}"
    assert COMPONENT_FAMILIES == frozenset({"execute", "data", "summon", "item", "clear"}), (
        "component 族须是真图/字节码实测确有非空可收字面量的族；"
        "P0-A 把 item 从 structural 提为 component（内联 item_name/custom_name 是漏点）；"
        "I-01 把 clear 提为 component（物品谓词的 lore/item_name 必须与物品端同侧）"
    )
    assert len(STRUCTURAL_FAMILIES) == 84, (
        f"structural 应为 84 族（I-01 按 wiki 命令总表 + jar 常量池一次补齐，"
        f"再把 clear 提为 component），实际 {len(STRUCTURAL_FAMILIES)}"
    )
    # I-01 的两个关键项：`setworldspawn` 缺席会让 check 第 1/2 道同时卡死（真事故）；
    # 聊天命令故意不入表（正文是纯文本参数，等 `message` 类）。
    assert "setworldspawn" in COMMAND_FAMILIES, "I-01：setworldspawn 必须在表内（曾卡死 check）"
    for chat_word in ("msg", "w", "me", "tm", "teammsg"):
        assert chat_word not in COMMAND_FAMILIES, (
            f"聊天命令 {chat_word!r} 不得按 structural 入表（会变成「已认领但静默不翻」）"
        )
    # I-02：配置追加只加 structural，不改登记表里已有的类别；未知词返回 None
    assert family_class("tellraw") == "pattern", "登记表优先于配置追加"
    assert family_class("nope-command") is None, "未登记且未追加的词必须返回 None"
    before = set(COMMAND_FAMILIES)
    # 自测会临时改追加集：必须**复原**而不是清空 —— `check` 第 3 道会在 gate 内部调
    # `selftest()`，清空会把配置追加的词一起擦掉（人工放行口在 check 里静默失效）。
    previous_extra = extra_structural()
    set_extra_structural(["setworldspawn", "Totally_New", "with space", ""])
    try:
        assert extra_structural() == frozenset({"setworldspawn", "totally_new"}), (
            f"追加集须小写、去非法词：{sorted(extra_structural())}"
        )
        assert family_class("totally_new") == "structural", "追加词按 structural 生效"
        assert set(COMMAND_FAMILIES) == before, "追加不得改动登记表本体"
        assert family_class("tellraw") == "pattern", "追加不得改已有类别"
    finally:
        set_extra_structural(sorted(previous_extra))
    if not previous_extra:
        assert family_class("totally_new") is None, "复位后追加词失效"
    # 不许一把梭 exempt：EXEMPT_KEYS 仍是 A.6 的四条，未因 K1 增加任何一项
    assert set(EXEMPT_KEYS) == {"playsound", "translate", "hidden_nbt_name", "runtime_query"}, (
        "K1 不得借 exempt 白名单混过闸门（A.6 四键原样保留）"
    )
    # 首词归一化与 census 桶键同源
    assert command_word("  /TELLRAW @a ") == "tellraw", "前导空白 / 斜杠 / 大小写须归一"
    assert command_word("") == "", "空串首词为空"
    assert command_word("/") == "", "只有斜杠时首词为空"
    # D46：宏行统一一个桶，且不进 COMMAND_FAMILIES（没有「首词 + 参数」形态）
    for macro in (
        "$execute if block ~ ~ ~ stone run say hi",
        "$scoreboard players set a b 1",
        "$$(command1)",
        "$(thecommand) run",
        "/$execute run say hi",
    ):
        assert command_word(macro) == MACRO_FAMILY, f"宏行须归 {MACRO_FAMILY}: {macro!r}"
    assert MACRO_FAMILY not in COMMAND_FAMILIES, (
        "macro 不得塞进 COMMAND_FAMILIES（selftest 会拿族名造合成行，且它无固定形态）"
    )
    # A.3 未受影响：仍须是 7 条、5 族、serialize 21 条记录
    assert len(COMMAND_PATTERNS) == 7, "K1 不得改动 A.3 七条正则"
    assert len(serialize()) == 21, "K1 不得改动 registry 记录集条数"


@_case
def case_route_prefilter_bidirectional() -> None:
    check_routes()  # 5.3 双向断言：不满足即抛 AssertionError


@_case
def case_key_sets() -> None:
    assert ARRAY_TEXT_KEYS == ("messages", "pages", "lore", "with", "extra", "fallback"), (
        f"ARRAY_TEXT_KEYS 必须逐项等于 A.4，实际 {ARRAY_TEXT_KEYS}"
    )
    # TODO(spec-gap)：A.1 把 separator 登记为 list 载体（类型号 9），但 A.4 的
    # ARRAY_TEXT_KEYS 未收录 separator；此处按 A.4 原文落地，不擅自补词，差异已上报。
    assert "separator" in ROUTE_TYPES, "separator 仍须在 A.1 路由内（类型号 9）"
    assert "separator" not in ARRAY_TEXT_KEYS, "A.4 未收录 separator，不得自行补入"
    assert "name" in INLINE_KEYS_FUNC, "INLINE_KEYS_FUNC 必须是 INLINE_TEXT_KEYS ∪ {name}"
    assert "name" not in INLINE_TEXT_KEYS, "JSON 的 name 不得进 INLINE_TEXT_KEYS"
    assert set(INLINE_TEXT_KEYS) <= set(INLINE_KEYS_FUNC), "INLINE_KEYS_FUNC 必须包含全集"
    # P0-B：新旧键名都盖。`MemberNamePrefix`/`MemberNameSuffix` 是 26.3 现役键名
    #（`PlayerTeam$Packed` Codec 字节码里确认无 Prefix/Suffix）；`Prefix`/`Suffix`
    # 仅为兼容旧版存档 / 第三方工具写出，父路径判据保证不会误收别处同名键。
    assert AUX_TEXT_KEYS["scoreboard"] == (
        "DisplayName",
        "MemberNamePrefix",
        "MemberNameSuffix",
        "Prefix",
        "Suffix",
    ), "scoreboard 辅助键不符（P0-B：新旧键名都要盖）"
    assert AUX_TEXT_KEYS["storage"] == () and AUX_TEXT_KEYS["player"] == (), (
        "storage / player 列表为空"
    )
    assert "text" in COMPONENT_KEYS and "separator" in COMPONENT_KEYS, "组件键缺失"


@_case
def case_exempt_and_scope_exempt() -> None:
    assert set(EXEMPT_KEYS) == {
        "playsound",
        "translate",
        "hidden_nbt_name",
        "runtime_query",
    }, f"exempt 键不符: {sorted(EXEMPT_KEYS)}"
    for key, record in EXEMPT_KEYS.items():
        assert record["why"] == f"exempt:{key}", f"{key} 的 why 必须是 exempt:<键名>"
        assert record["reason"].strip(), f"{key} 必须有理由"
    level_dat = SCOPE_EXEMPT_KEYS["level.dat"]
    assert level_dat["why"] == "scope:level-dat", "scope_exempt 的 why 必须是 scope:level-dat"
    assert level_dat["allow"] == ("Data.LevelName",), "level.dat 只放行 Data.LevelName"


@_case
def case_exempt_covers_why_codes() -> None:
    """D18：`WHY_CODES` 里每个 `exempt:<键名>` 都必须有 `EXEMPT_KEYS` 登记。"""
    import classify  # 延迟导入：classify 顶层已 import registry，避免循环依赖

    for code in sorted(classify.WHY_CODES):
        if not code.startswith("exempt:"):
            continue
        key = code.split(":", 1)[1]
        assert key in EXEMPT_KEYS, f"{code} 没有对应的 EXEMPT_KEYS 登记（A.6 / D18）"
        assert EXEMPT_KEYS[key]["why"] == code, f"{key} 的登记与 {code} 不一致"
    assert "exempt:runtime_query" in classify.WHY_CODES, "runtime_query 必须进 WHY_CODES"
    assert "protect:fixed" not in classify.WHY_CODES, "D18：不设 protect:fixed"


@_case
def case_serialize_and_hash() -> None:
    records = serialize()
    assert len(records) == 21, f"记录集应为 14 路由 + 7 正则 = 21，实际 {len(records)}"
    keys = [str(record["key"]) for record in records]
    assert keys == sorted(keys), "serialize 必须按 key 排序"
    first = registry_hash()
    second = registry_hash()
    assert first == second, "registry_hash 两次调用必须相同"
    assert len(first) == 64, f"registry_hash 必须是 64 位全哈希，实际 {len(first)}"
    assert all(char in "0123456789abcdef" for char in first), "registry_hash 必须是十六进制"
    for record in records:
        entries.canon(record)  # 必须可直接 canon（无不可序列化对象）


def selftest() -> None:
    """5.3 双向断言 + 全部自测用例；失败抛 `AssertionError("用例名: 原因")`。"""
    check_routes()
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
    print("PASS registry")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
