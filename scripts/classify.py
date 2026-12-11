"""唯一「该不该翻」判据（+ 原因码 `WHY_CODES`）。

职责边界：

* `classify()` 是**唯一**的「该不该翻」判据实现；`detect` / `packs` / `validate`
  都不得另写一套。
* `WHY_CODES` 是原因码的**封闭枚举**；写 `Entry.why` 前必须过 `validate_why()`，
  枚举外的原因码一律抛错（要新增原因码，必须先进这份枚举）。
* `load_overrides()` 只读 `overrides.tsv`，**永不改写**该文件；
  文件不存在或显式空文件均视为空，不阻断首次 `scan`。
* 判定优先级：人工 override → 保护集 → `scope_exempt` →
  `scope:vanilla`（原版闸门）→ `exempt` → 边框 → 选择器耦合 → **编码载荷**
  （`is_blob`）→ **纯 `translate` 组件**→ 固定槽 →
  `idle_shape()` 的 (a) 档（键位确认的内部 ID / `LastOutput` / 形状；2026-11-11
  用户裁决后缩写品牌档废除）→ `auto_skip` →
  `dispatchable`。
* `is_face_entry()` 的组类型判据在 `entries` 模块（唯一实现），本模块只使用它。

`overrides.tsv` 对齐方式：第一列为 `stable_key` 的**序列化文本**，
即 `entries.stable_key_str(entries.stable_key(entry))`
（`json.dumps(..., ensure_ascii=False, sort_keys=True, separators=(',',':'))` 单行串），
与 `entries.json` 顶层 `stable_keys` 映射里的值是同一个串；第三列 `ref` 必须与当前
条目一致才算命中。`scan` 侧应把已算好的串经 `ctx["stable_key"]` 传入，避免重算。
两处键与 `entries` 模块同源，不得另造一套格式。

第一列还可以写 `text:<原文>`（`OVERRIDE_TEXT_PREFIX`）：按原文命中**所有载体**，
省掉「先跑 scan 抄 stable_key」这一步。第三列对这类行是**原文的自校验位**，必须逐字
相等；原文含制表符或换行时不能用这种写法（TSV 会断行），仍走 `stable_key`。
"""

from __future__ import annotations

import base64
import binascii
import pathlib
import re
from typing import Dict, Iterable, List, Mapping, Tuple

import cmdkit
import entries
import registry

#: `looks_text` 的 CJK 判据区间（U+40–U+9FFF，逐字照）。
_CJK_A7 = re.compile(r"[\u4e00-\u9fff]")

#: 中英混排：含 CJK **且**含 ≥2 连续拉丁字母的串（`AIaA 门禁卡` / `第 3 关 · The Factory`）。
#: 这类串当前整条 `skip:nontext`（`looks_text` 的 CJK 拦截），既不翻也不进清单。
#: 判据只用于**归因与清单**，不改 `looks_text()` 的返回值 —— 让它进翻译队列会改写
#: 已有中文（工具不改写既有中文）。
_MIXED_LATIN = re.compile(r"(?=.*[\u4e00-\u9fff])(?=.*[A-Za-z]{2,})")

#: `overrides.tsv` 第一列的「按原文」前缀。`text:<原文>` 命中所有载体。
OVERRIDE_TEXT_PREFIX = "text:"

#: `keep_shape`：西文人名缩写与网址。
#: 末词必须**含小写字母**。真姓氏有大小写（`Blacklite` / `Scrivener` / `Tolkien`），
#: 而对话选项标签是全大写（`A. JOIN` / `B. DECLINE` / `A. CAN'T`）。不加此约束时
#: `[A-Z]\.\s*` 吃掉 `A. `、`[A-Za-z][\w'\-]*` 吃掉 `JOIN` ⇒ 107 条 option 里 80 条
#: 被误判 `kept / shape`、一条都没翻（实测：`_NAME_ABBR` 命中 80 条，0 条真人名）。
_NAME_ABBR = r"^(?=.*[a-z])(?:[A-Z]\.\s*)+[A-Za-z][\w\'\-]*$"
_URL = r"[a-z]+://"

#: **裸域名**（无协议）。要求末段是 2+ 字母 TLD，且整串无空格 / 无标点空白，
#: 避免把普通英文句子里的句号当成域名（`e.g.` 这种由 `_NAME_ABBR` 之外的分支处理）。
_BARE_DOMAIN = r"^[A-Za-z0-9][A-Za-z0-9\-]*(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}$"

#: `_ID_WORDS` 全集（逐项照抄，不得增删）。
_ID_WORDS = frozenset(
    """
    true false yes no on off none null nil
    front back left right up down top bottom
    north south east west single double both
    normal default fixed relative local global world
    survival creative adventure spectator
    peaceful easy hard auto manual hidden visible
    solid liquid empty full open closed locked unlocked
    summon kill give clear test debug
    """.split()
)

#: `looks_text` 的标识符形状（纯小写 / 数字 / 下划线 / 点 / 连字符 / 斜杠 / 冒号）。
_IDENT_LIKE = re.compile(r"[a-z0-9_.\-/:]+")
#: 末段：含 2 个以上连续 ASCII 字母才算文本。
_LETTERS2 = re.compile(r"[A-Za-z]{2,}")
#: 点分隔缩写（`R.I.P` / `U.S.A` / `R.I.P.`）。每个字母单独成段 ⇒ `_LETTERS2` 的
#: 「2 个连续字母」永远不命中，会掉进 `skip:nontext`。它不是任何形式的标识符
#: （标识符不会逐字母加点、再逐字母大写），故**任何键位**都判文本。
#: 计划给的正则 `^[A-Z]\.(?:[A-Z]\.)+$` 只覆盖带尾点的 `R.I.P.`，实测两例都无尾点，
#: 这里放宽成 `\.?` 结尾。
_DOTTED_ABBR = re.compile(r"[A-Z](?:\.[A-Z])+\.?")

#: 小写连字符复合词（`co-workers` / `sign-in` / `one-way` / `up-to-date`）。
#: 只含 `[a-z-]`、至少两段，**首段允许单字母**（`e-mail` / `x-ray` / `u-turn`
#: 是日常英文词，把首段也卡到 ≥2 字母会漏掉它们），后续段要求 ≥2 字母
#: （`a-b` 两端都是单字母 ⇒ 不命中，那是标识符式的占位而非词）。
#: 标识符不会长这样（`my_ident` 是下划线、`minecraft:stone` 带冒号、`v1-2` 含数字、
#: `T-shirt` 首字母大写 ⇒ 都不命中）。
#: 判据的作用是把这类英文词从 `_IDENT_LIKE` 的「含连字符 ⇒ 标识符」里捞出来：
#: 告示牌上写 `co-workers` 是玩家直接读到的英文（实测 `Dream_World_First_Contact`
#: 的告示牌第 3 行），漏了就是整片复合词系统性地不翻。
_HYPHEN_WORD = re.compile(r"[a-z]+(?:-[a-z]{2,})+")

#: 单 token 相对路径（`file/Gorify_FREE_1.21.11.zip`、`data/fkgm/...mcfunction`）。
#: 玩家**不读文件名**：实测 `click_event.command` 里 `/datapack disable "file/xxx.zip"` 的
#: 引号参数，scan 侧因 `click_event` 是保护字段没建条目，audit 侧却会递归进 `command`
#: 把参数当英文句子 ⇒ 三图各报一条 A 桶漏扫，每次都要写 `audit_allow.txt` 绕。
_PATH_TOKEN = re.compile(r"[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+")
#: 带**字母开头**扩展名的末段。`Chapter 1/Prologue.2`（数字扩展名）不算文件、
#: `and/or` / `km/h`（无扩展名）也不算 —— 它们照旧走原判据。
_FILE_TAIL = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,9}$")
#: 无扩展名路径的**首段白名单**。实测 `uninstall.mcfunction:line[20]` 的作者把命令写坏了
#: （`/datapack disable "file/Gorify` 漏掉 `_FREE_1.21.11.zip"`），审计只能看到
#: `file/Gorify` 这种「目录名 + 子名」的残片。无脑放宽成「含斜杠即非文本」会把
#: `Yes/No` / `On/Off` 这类玩家要读的 UI 文案一起判掉，故只认已知目录名。
_PATH_ROOTS = frozenset(
    {"file", "data", "assets", "datapacks", "resourcepacks", "config", "scripts"}
)


def _is_path_token(s: str) -> bool:
    """单 token 相对路径 ⇒ 文件名参数，不是玩家要读的英文。

    两档命中任一即可：① 末段带字母扩展名（`file/xxx.zip`、`data/x/f.mcfunction`）；
    ② 无扩展名但首段是已知目录名（`file/Gorify`）。`Yes/No` / `On/Off` 两档都不命中。
    """
    if not _PATH_TOKEN.fullmatch(s):
        return False
    if _FILE_TAIL.search(s):
        return True
    return s.split("/", 1)[0].lower() in _PATH_ROOTS


#: 扩充：非拉丁字母表（希腊 / 西里尔）。中文由 `_CJK_A7` 先行拦截，
#: 这里只收「有字母表、需要翻译」的文字；不要写成「任意非 ASCII」—— 那会把
#: 全角标点、制表符、私用区符号一起判成文本。依据是实测 31 条纯俄文串被漏翻。
_LETTERS_OTHER = re.compile(r"[\u0370-\u03FF\u0400-\u04FF]{2,}")

#: 纯 JSON `\uXXXX` 转义串（可连续多个）：`\uE010` / `\uE010\uE011`。
#: 文件里就是这 6 个字符，不是码位本身 —— `_LETTERS2` 会命中相邻的 `uE`，把
#: 字体图标 / 格式码误判成文本。实测 12 条 `{"text":"\uE0xx","font":"…:icons"}`
#: 就是这样进的翻译队列：模型原样抄回 ⇒ V5 空转 ⇒ `idle_pending` 卡验收门；
#: 真「翻」了则图标被中文替换、图标直接消失，且 V1–V5 没有一条会拒收。
#: 只有第一个十六进制位是字母（码位 ≥ `\uA000`）时才会拼出 `uE` 这种双字母，
#: 而 ≥A000 全是私用区 / 特殊区 / 非拉丁文 ⇒ 整串判非文本不会误伤英文句子。
_ESCAPE_ONLY = re.compile(r"(?:\\u[0-9A-Fa-f]{4})+")

#: 保护集：`name=` 形态（选择器 / 参数）与 `Name:""` 形态（机制标识符）。
_PROTECT_NAME_EQ = re.compile(r"(?<![A-Za-z0-9_])name\s*=")
_PROTECT_NAME_EMPTY = re.compile(r'Name\s*:\s*""')
#: 非 ASCII 标记名（如 `餀`）：1–2 个 CJK 字符且不含 ASCII，按形状保护。
_MARK_NAME = re.compile(r"^[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]{1,2}$")

#: 装饰边框：纯符号行（`----====----` / `====` / `| | |`）。
_DECORATION = re.compile(r"^[\s\-=_~+|/*\\<>:.#·•●◆■□▣※]+$")
_DECORATION_MARK = set("-=_~+|/*\\<>")

#: 固定槽：运行时查询 / 翻译键 / 作者已写好的中文。
_QUERY = re.compile(r'\{\s*"(?:score|selector|nbt|keybind)"\s*:')
_CJK_ANY = re.compile(r"[\u2e80-\u9fff\uf900-\ufaff]")

#: 书页里的命令（WorldEdit `//set` / 原版 `/give`）：翻成中文就把命令废了。
#: 只认「斜杠 + 字母」，`//////////` 这种分隔线不匹配。
_COMMAND_PAGE = re.compile(r"^//?[A-Za-z]")

#: `WHY_CODES` 的 `why` 封闭枚举；`exempt:<键名>` 由 `registry.EXEMPT_KEYS` 派生。
#: 只增补 `skip:empty` / `skip:nontext` / `protect:border` 三个码，
#: **不设** `protect:fixed`（固定槽复用 `exempt:<键名>` / `protect:ident`，会重复）。
WHY_CODES: frozenset = frozenset(
    {
        "face:empty-slot",
        "scope:level-dat",
        "scope:vanilla",
        "skip:empty",
        "skip:nontext",
        # `obfuscated:1` 的乱码装饰段（翻掉会毁效果）—— 只在组件 compound
        # 的读侧判（`detect._is_obfuscated()`），不进 `classify()` 的全局链。
        "skip:obfuscated",
        # 成书页里存的是命令（WorldEdit `//set …` / 原版 `/give …`）。翻成中文
        # 命令就废了 —— 这类页是地图作者的**搭建说明**，必须原样留在英文/命令形态。
        "skip:command",
        # 目标语言（`zh_cn`）里**已经有非空译文**，且与源英文不同 ⇒ 这条不该重翻。
        # 与 `packs.plan_lang` 的 `skipped_existing` 同义，但判据在 scan 阶段就要生效
        #（等到 write 才跳，check 与报告仍把它算成待翻，`--only` 也会白跑一遍）。
        "target:exists",
        # `Objectives[i].DisplayName` 既没被 `scoreboard objectives setdisplay`
        # 引用、全图也没有 `objectives list` ⇒ 玩家在游戏里根本看不到这个名字，翻了也没人
        # 看得见（实测 15 条里 14 条属此类）。判据在 `scan` 里做（要看全图并集），
        # `classify()` 的全局链不含它 —— 单条文本判不出可见性。
        "scoreboard:unreferenced",
        # `validate` 把「同原文多种译法」收敛到基准译文后留下的痕迹。
        # 状态仍是 `accepted`（不是失败态），只为可追溯（不虚报覆盖）。
        "consistency:normalized",
        # `validate` 用同原文的既译条目补回的「原样抄回」条目留下的痕迹
        # （零 API 回填）。状态仍是 `accepted`，同样只为可追溯。
        "consistency:echo-repaired",
        "protect:border",
        # 中英混排（含汉字 + ≥2 连续拉丁字母）。**不是失败态**：状态仍是 `kept`
        # 或 `skipped`，只用于把「翻了一半的残留英文」与「本该保留的专名」分开列进
        # `lists/mixed-residue.txt`。不进 `pending_counts`、不拦 `write`。
        "mixed:latin",
        # 「这一行认得出族、却没有任何字面量落在**已登记载体**上，而审计侧判得出
        # 它该翻」—— 载体键没登记（对话的 `line1` / `line2`）时原先被 scan 静默跳过，
        # 本图 2009 处对话文本就是这么漏的。状态 `unsupported`（第 1 道闸门会卡住），
        # `why` 只用来区分「该补 registry」还是「`$` 宏行」两条处置路径。
        "carrier:unregistered",
        "carrier:macro-line",
        "override:KEEP",
        "override:SKIP",
        # `lists/keep-candidates.tsv` 里人工填了「保留」的原文（整串等值）。
        # 它与 `override:KEEP` 同属**人工决定的保留**，但入口不同：overrides 按
        # 定位键 / 原文逐轮手工登记，本码来自派工前的候选表裁决 ——
        # 分开记才能回答「这张图有多少条是候选表里保下来的」。
        "keep:candidate",
        # 术语表登记了 `Term⇥Term`（人工决定保留原文）且条目整串就是该术语。
        # 状态 `kept`，不计已翻，不是失败态。
        "glossary:keep",
        "shape",
        # `DisplayName` 与内部 `Name` 逐字相同（作者没给自造标题）⇒ 内部 ID。
        # 只在 `scoreboard.dat` 的辅助键位置生效，**不进** `classify()` 的全局链
        #（全局「全大写 + 下划线 ⇒ ID」会把玩家可见的 `EXAMPLE_TITLE` 保护成英文）。
        "shape:id",
        # 该名字被命令选择器按名引用（`@e[name=Guide]` / `@e[nbt={CustomName:…}]`）。
        # 翻了会让红石 / 交易 / `clear` / `kill` 全部落空 ⇒ 保原样。
        "coupled",
        "protect:ident",
        "debug:head-id",
        "debug:camera-entity",
        # `LastOutput` 键位（明列不得翻）。与 `scope:level-dat` / `scope:vanilla`
        # 同属「键位豁免」，故沿用 `scope:` 前缀，状态为 `skipped`。
        "scope:lastoutput",
        # 空转写回的 `why`（译文与原文逐字相同、源文件零字节变更）。
        # 语义是「这条写回没有改变任何字节」，不是失败原因，故不进五类失败态。
        "NOOP_SAME_BYTES",
        "V1",
        "V2",
        "V3",
        "V4",
        # 译文与原文逐字相同（空转）。`idle_shape` 判 (b) 拒收(c) 待人工。
        "V5",
        # H1_LINE 是**旧产物兼容码**（之前 `syntax_bad` 只有这一个原因码）。
        # 按「原行基线差分」分三档（见 `apply._rebuild_lines`）：
        #   * `H1_LINE_BAD_TRANSLATION` —— 单点修补定位到真凶槽：译文自己把结构弄坏了
        #   * `H1_LINE_UNLOCALIZED`     —— 定位不到真凶槽（多槽相互作用）⇒ 整行退回英文
        #   * `H1_CHECKER_MISJUDGE`     —— 原行本来就有同样的结构问题（不是本次译文引入）
        #                                  ⇒ **放行写回**，只记 warning，不改 status
        "H1_LINE",
        "H1_LINE_BAD_TRANSLATION",
        "H1_LINE_UNLOCALIZED",
        "H1_CHECKER_MISJUDGE",
        "SCHEMA",
        "NBT_LEN",
        "CHUNK_SECTORS",
        # 逐槽写回的书页「一页装不下」：每条译文都合法，是一页的总容量不够，
        # 且这类页不拆页（拆了按钮会错位到别的页）⇒ 只能整页拒收等人工裁剪。
        "BOOK_PAGE_FULL",
        "translate:api",
        "translate:circuit",
        "translate:placeholder",
        "translate:shape",
        "translate:truncated",
        "version:mc-band",
        "region:compression",
        "ref:changed",
    }
) | {record["why"] for record in registry.EXEMPT_KEYS.values()}

#: 人工「保持英文」的两种归因：显式 `overrides.tsv` 行、术语表 identity 行。
#: 再加上派工前的候选表裁决（`keep:candidate`）—— 三者都是**人的结论**，
#: 报告侧要能把它们与「机器判的形状保留」分开列。
KEEP_WHY_CODES: frozenset = frozenset(
    {"override:KEEP", "glossary:keep", "keep:candidate"}
)

#: 失败态 / 跳过态 / 保护态**不得**留空 `why`（`unsupported` 不在此列：
#: `WHY_CODES` 未给该状态发码，其理由由 `unsupported` 清单本身承载）。
WHY_REQUIRED_STATUSES: frozenset = frozenset(
    {
        "kept",
        "skipped",
        "rejected",
        "translate_failed",
        "ref_mismatch",
        "syntax_bad",
        "capacity_rejected",
        "version_exempt",
    }
)

#: 已落盘、但人工 `KEEP` 仍**可以**改判的两态（`check` 闸门第 6 道与 `validate`
#: 改判共用这一份，不再各留一份镜像 —— 两份镜像靠注释维持一致，迟早一边放宽一边
#: 收紧，同一条行就会在「闸门说已定局」与「validate 说能改判」之间反复拉扯）。
#:
#: 前提是「现行译文不含中文」：那时磁盘上本来也是英文，改判 `kept` 与磁盘一致；
#: 译文含中文时一律不改判 —— 报告说「按设计保留」而文件里是中文，正是要防的事故。
REOPENABLE_STATUSES: frozenset = frozenset({"written", "written_noop"})


class ClassifyError(Exception):
    """判据参数错误、原因码越界或 `overrides.tsv` 格式错误。"""


# --------------------------------------------------------------------------
# 原因码门控
# --------------------------------------------------------------------------


def validate_why(code: str | None) -> str | None:
    """写 `Entry.why` 前的唯一校验点；枚举外抛 `ClassifyError`。"""
    if code is None:
        return None
    if code not in WHY_CODES:
        raise ClassifyError(f"原因码 {code!r} 不在 WHY_CODES 封闭枚举内")
    return code


def set_status(entry: dict, status: str, why: str | None) -> None:
    """把判定结果写回 `Entry`；先校验状态与原因码。"""
    if status not in entries.STATUSES:
        raise ClassifyError(f"状态 {status!r} 不在状态枚举内")
    validate_why(why)
    if why is None and status in WHY_REQUIRED_STATUSES:
        #: 把 `WHY_REQUIRED_STATUSES` 声明的不变量变成可触发的校验点 —— 此前只声明
        #: 不校验，`validate_why(None)` 直接放过，等于这条 MUST 从未生效。
        raise ClassifyError(f"状态 {status!r} 必须给出 why（见 WHY_REQUIRED_STATUSES）")
    entry["status"] = status
    entry["why"] = why


# --------------------------------------------------------------------------
# 判据
# --------------------------------------------------------------------------


def translation_text(entry: Mapping[str, object]) -> str:
    """条目现行译文的可判文本：多槽拼接，`None` / 非字符串单元按空处理。

    只看文本内容、不看槽位结构 —— 判据是「磁盘上有没有中文」，与槽位无关。
    """
    slots = entry.get("translation")
    if isinstance(slots, str):
        return slots
    if isinstance(slots, (list, tuple)):
        return "".join(str(slot) for slot in slots if isinstance(slot, str))
    return ""


def keep_reopenable(entry: Mapping[str, object], record: Mapping[str, object]) -> bool:
    """这条人工决定能否改判**已落盘**的条目（唯一实现，不再两侧各一份）。

    三条同时成立：标记是 `KEEP`、状态属于 `REOPENABLE_STATUSES`、现行译文不含中文。
    `SKIP` 一律不算 —— 「不翻」对已落盘的条目没有意义（译文早就在那儿了，改判成
    `skipped` 只会让报告与磁盘对不上）。
    """
    if str(record.get("flag") or "") != "KEEP":
        return False
    if str(entry.get("status") or "") not in REOPENABLE_STATUSES:
        return False
    return not cmdkit.has_cjk(translation_text(entry))


def _spaced_letters(text: str) -> bool:
    """`spaced_letters`：≥2 个 token，每个 token 长度 1 且为字母。"""
    tokens = text.split()
    if len(tokens) < 2:
        return False
    return all(len(token) == 1 and token.isalpha() for token in tokens)


def looks_text(text: str, display: bool = False) -> bool:
    """`looks_text` 精确规则（逐字照伪代码，不得自行放宽）。

    显式放宽了「拉丁」这一条：判据原本要求逐字照伪代码，但实测有 31 条纯俄文串
    （`Учёный Медведь` / `Научный Труд` / `Ультра супер крутой меч 220`）被判
    `skip:nontext` 永远进不了翻译队列。故末段从「只认 `[A-Za-z]{2,}`」扩成
    「ASCII 字母**或**希腊 / 西里尔字母」，其余判据（CJK 拦截、`spaced_letters`、
    标识符形状、`_ID_WORDS`）一个字未动。

    另加 `display` 与两处形态修正（只动「该不该翻」的召回，不放宽保护集）：

    * `display=True`（告示牌 / 成书 / 物品名 / 文本展示实体 / 语言键位）：跳过
      `len<3` 这一条 —— 这些位置是玩家**逐字阅读**的短文本，`to` / `of` / `in`
      是真英文而非标识符。`_ID_WORDS`、CJK 拦截与标识符的**其它**特征（数字 / 点 /
      下划线 / 连字符 / 冒号）一律不动，`my_ident` 在显示位仍不是文本。
    * `_DOTTED_ABBR` 与「先剥尾部标点再判标识符」对**所有**键位生效（`anymore...`
      剥成 `anymore` 后不再命中「含点 ⇒ 标识符」）。
    * 单 token 相对路径判**非文本**（`_is_path_token()`）：`_IDENT_LIKE` 只认小写，
      带大写的文件名会漏进翻译队列与审计 A 桶。两档命中：① 末段带字母扩展名
      （`file/Gorify_FREE_1.21.11.zip`）；② 无扩展名但首段是已知目录名
      （`file/Gorify`，实测作者写坏的残片）。`Yes/No` / `On/Off` 不是文本的反例 ——
      它们是 UI 文案，两档都不命中；数字扩展名（`Chapter 1/Prologue.2`）同理。

    反过来收紧的地方一条没有：`minecraft:villager` / `12345` / `true` 在原键位仍不是文本。
    """
    s = (text or "").strip()
    if len(s) < 2:
        return False
    if _ESCAPE_ONLY.fullmatch(s):
        # 纯 `\uXXXX` 转义串是字体图标 / 格式码（见 `_ESCAPE_ONLY` 注释），不是文本。
        return False
    if _CJK_A7.search(s):
        return False
    if _spaced_letters(s):
        return True
    if _DOTTED_ABBR.fullmatch(s):
        return True
    # 单 token 相对路径 ⇒ 文件名参数，不是玩家要读的英文
    #（`_IDENT_LIKE` 只认小写，带大写的文件名会漏到「英文句子」那一档）。
    if _is_path_token(s):
        return False
    # 尾部标点（`anymore...` / `wait...`）不该把整串变成标识符形状；只剥尾部，
    # 中间的 `-` / `:` / `.` 照旧算标识符特征。
    probe = s.rstrip(".-_:")
    if _IDENT_LIKE.fullmatch(probe):
        # 小写连字符复合词先放行：`co-workers` / `sign-in` 是英文词，不是标识符。
        # 放在标识符特征的拦截**之前** —— 否则「含连字符 ⇒ 标识符」会整片吃掉它们。
        # 只有「全小写 + 每段 ≥2 字母 + 无数字/下划线/冒号/斜杠」的形态才走到这里，
        # `my_ident` / `minecraft:stone` / `a-b` / `T-shirt` 一概不受影响。
        if _HYPHEN_WORD.fullmatch(probe):
            return True
        # 只放宽「短词」这一条：显示位上的 `to` / `of` / `in` 是正文。标识符的
        # 其它特征（数字 / 点 / 下划线 / 连字符 / 斜杠 / 冒号）**照旧**拦 —— 放宽它们
        # 会让告示牌上的 `my_ident` / `minecraft:villager` 一起进翻译队列，白花 token。
        if probe in _ID_WORDS or (len(probe) < 3 and not display) or re.search(r"[0-9_.\-/:]", probe):
            return False
    return _LETTERS2.search(s) is not None or _LETTERS_OTHER.search(s) is not None


#: 玩家**逐字阅读**的显示位载体。`command` / `nbt_text` / `json` / `text` 不算 ——
#: 命令与通用 NBT 文本里 `name=` / 参数值与正文混排，放宽 `len<3` 会把标识符一起放进来。
#: `book_hover` = 书页悬停提示：玩家必须悬停才看到的那一句，同样是逐字阅读的显示位
#: （`audit.is_display_path()` 按路径末键 `text` 早已把它算成显示位，两侧必须同口径）。
DISPLAY_CARRIERS: frozenset = frozenset({"sign", "book", "book_hover", "name", "text_display"})


#: base64 载荷的形状（单 token，≥32 字符）。实测命中的是盔甲架
#: `properties[{name:"textures", value:"eyJ0ZXh0dXJlcyI6…"}]` 里的皮肤值。
#: `looks_text` 对它必然为真（一串连续字母），不拦就会以「英文句子」身份进翻译队列，
#: 模型原样抄回、V5 判空转，白花 token 又污染报告。
_B64_TOKEN = re.compile(r"[A-Za-z0-9+/=_-]{32,}")


def is_mixed_latin(text: str) -> bool:
    """含中文又含 ≥2 连续拉丁字母 —— 交付后仍需人工看一眼的混排串。

    这类串是「上一轮翻了一半、这轮剩下的英文」（`AIaA 门禁卡`、
    `第 3 关 · The Factory`，真图 316 条条目 / 22 文件）。它们当前整条 `skip:nontext`
    （`looks_text` 的 CJK 拦截），既不翻也不进任何清单 ⇒ 永远没人知道还剩英文。

    **不据此改 `looks_text()`**：让它们进 translate 队列就意味着模型可能改写已有中文
    （工具不改写已有中文）。所以只做归因 + 清单，状态仍是 `skipped`，写回行为不变。

    判据刻意宽：只要「有汉字」且「有 ≥2 连续拉丁字母」。单字母（`A 键`）不算 ——
    那是键位提示，不是残留英文。
    """
    return _MIXED_LATIN.match(str(text or "")) is not None


def is_blob(text: str) -> bool:
    """这段文本是不是**编码载荷**（base64 串），而不是给人看的文本。

    判据刻意做窄，四条（第 4 条是后来新增的长串档）：

    1. 单 token（无空白）且 ≥32 字符 —— 短 base64（`dGVzdA==`）可能真是文本；
    2. 能按标准 / URL-safe 字母表解出非空字节；
    3. **≥64 字符**且解码成功 ⇒ 直接判载荷（见下）；
    4. 32–63 字符这一档，还要求解出的内容**可打印**且像结构化数据 ——
       以 `{` / `[` 开头，或含 `://`。

    第 3 条：64 字符的 base64 解出 ≥48 字节，英文里没有这么长的单词；而实测那三条
    684 字符的纹理值解出的是**二进制**，过不了「可打印」这一关，只能靠长度这一档拦。
    代价是「≥64 字符的纯十六进制串」会被一并判成载荷 —— 那种串本来也不该翻译。

    第 2/4 条是关键：只判「能解 base64」会把大量普通长单词误杀（英文单词本身常是合法
    base64，解出来全是乱码字节；乱码过不了「可打印」这一关，但 `Data` 这类短串能过）。
    实测的皮肤值解出 `{"textures":{"SKIN":{"url":"http://textures.minecraft.net/…"}}}`，
    窄档三条全中。

    `audit.judge()` 与本模块 `dispatchable()` 共用本函数（判据只有一份），
    两处都必须拦，否则 scan 侧跳过、审计侧却报成 A 漏扫。
    """
    s = (text or "").strip()
    if len(s) < 32 or _B64_TOKEN.fullmatch(s) is None:
        return False
    padded = s + "=" * (-len(s) % 4)
    try:
        raw = base64.b64decode(padded, altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        return False
    if not raw:
        return False
    if len(s) >= 64:
        return True
    if any(byte < 0x20 and byte not in (0x09, 0x0A, 0x0D) or byte >= 0x7F for byte in raw):
        return False
    return raw.lstrip()[:1] in (b"{", b"[") or b"://" in raw


#: 非拉丁字母表（希腊 / 西里尔 / 假名 / 谚文）。与 `_LETTERS_OTHER` 的区别只在
#: 覆盖面 —— 后者的适用面是 `looks_text`（判「像不像文本」），这里还要回答「源语言
#: 是不是非英文」，日文 / 韩文地图同样会出现。
_LETTERS_NONLATIN = re.compile(
    r"[\u0370-\u03ff\u0400-\u04ff\u3040-\u30ff\uac00-\ud7af\u1100-\u11ff]{2,}"
)


def is_non_english_source(text: str) -> bool:
    """这段原文是不是**非英文源语言**（西里尔 / 希腊 / 假名 / 谚文）。

    用作 `validate._v4()` 数字判据的适用条件：这类原文里的数字多半是日期 / 时刻
    （`Успей до 1400!` → 「在 14:00 之前赶到！」），阿拉伯数字会被**形态改写**
    （`1400` 拆成 `14` + `00`），按位相等的守恒判据必然误拒。

    三条同时成立：不含汉字（汉字源已是中文，`is_fixed_slot` 会先跳过）；含 ≥2 个
    非拉丁字母；**一个 ASCII 字母都没有**（中英混排的原文仍走原判据，别给混写开口子）。
    """
    s = (text or "").strip()
    if not s or _CJK_A7.search(s):
        return False
    if _LETTERS_NONLATIN.search(s) is None:
        return False
    return re.search(r"[A-Za-z]", s) is None


def is_display_slot(entry: Mapping[str, object]) -> bool:
    """该条是否落在「玩家直接看到的一小块显示位」（`looks_text` 放宽的适用域）。

    语言键位（`loc.type == "lang_key"`）一律算：`en_us.json` 的值就是玩家看到的成句
    文本，短词是 `to` / `of` 这类虚词的正常用法。`cmd_*` 不算（那里 `name=` 与文本混排）。
    """
    loc = entry.get("loc")
    if not isinstance(loc, Mapping):
        return False
    if str(loc.get("type") or "") == "lang_key":
        return True
    return str(loc.get("carrier") or "") in DISPLAY_CARRIERS


def auto_skip(text: str, path: str) -> str | None:
    """`auto_skip`：四条 100% 确定的形状，返回原因码。

    **不含 objective 显示名的「像标识符 ⇒ 不翻」**：那条判据曾以「值长得像 ID」
    推「玩家看不见」，因果是错的 —— `DisplaySlots` 指向它、`setdisplay` 引用它、
    或全图出现过 `objectives list` 时，玩家屏幕上就是这串字（实测 `wait` /
    `Death_Count` / `animationtimer` 三条都是值等于内部名却在显示）。可见性归
    `scan._scoreboard_summary()` 用那三条权威证据判，`auto_skip()` 只认文本形状，
    没有图级上下文，不能替它下结论；形状确实是 ID 的会由 `dispatchable()` 的
    `looks_text` 与 `keep_shape` 正常处置，不需要这里再拦一道。
    """
    s = (text or "").strip()
    p = path or ""
    if s.startswith("Custom Head ID:"):
        return "debug:head-id"
    if s in ("Camera", "Globe") and ("custom_name" in p or "Command" in p):
        return "debug:camera-entity"
    # ④ 成书页里的命令。两条判据必须**同时**成立，缺一条都会误杀：
    # 1. 只看文本形状不够 —— 告示牌上写 `/spawn` 是给玩家看的提示，那条必须翻，
    #    所以还要钉住「路径是成书页」；
    # 2. 只判 `startswith("/")` 也不够 —— 书页里的 `//////////` 是分隔线不是命令，
    #    所以要求斜杠后面紧跟字母。
    if _COMMAND_PAGE.match(s) and ".pages[" in p and (
        "written_book_content" in p or "writable_book_content" in p
    ):
        return "skip:command"
    return None


#: `coupled_names` 只对这个键名生效 —— 玩家名字体名与物品名**不受**选择器耦合约束。
#: 选择器 `nbt={CustomName:…}` 匹配的是实体的 `CustomName`；`item_name` / `custom_name`
#: 是物品组件，命令按名匹配实体时读不到它们。
_COUPLED_KEYS: tuple = ("CustomName", "minecraft:custom_name")

#: 把 `a.b[0].c` 拆成路径段（`["a", "b", "0", "c"]`）。
#:
#: 为什么要按段匹配、而不是 `"CustomName" in path` 的子串匹配：26.3 的 `CustomName`
#: 与物品组件名几乎总是**组件 compound 形态**，字面在子层 ——
#: `Entities[3].CustomName.text` / `Entities[1].Item.components.minecraft:custom_name.text`。
#: 后者的小写 + 命名空间前缀形态里**根本没有** `CustomName` 这个子串，子串判据一律漏判
#: （与 `line_width` 的判据同型：判据写在祖先层，取值点在后代层）。
#: 按段匹配后，`CustomName` / `minecraft:custom_name` 作为**任一路径段**出现即认，
#: 而 `Items[0].item_name` 这类不在名单里的键仍然不会被保护。
_PATH_SEGMENT = re.compile(r"[.\[\]]+")


def _is_coupled(entry: Mapping[str, object], context: Mapping[str, object]) -> bool:
    """该条是否是「被选择器按名引用的实体名」。

    判据是**集合成员**而不是形态：`detect` 扫全图时把每行选择器里被引用的名字交上来
    （`cmdkit.selector_coupled_names()`），这里只做 `original ∈ 集合` 的判定。
    路径里须有 `_COUPLED_KEYS` 中的**任一段** —— 否则全图任何一条文本只要与某个实体名
    同字就会被一起冻结，那是过度保护（实测 `A. JOIN` 这类对话标签就会撞名）。

    段的判定而不是子串判定：组件形态的字面在 `CustomName.text` /
    `minecraft:custom_name.text`，叶名是 `text`；只判叶名会漏掉实测最常见的那批。
    """
    names = context.get("coupled_names")
    if not names:
        return False
    path = str(context.get("path") or entry.get("field_path") or "")
    if not any(segment in _COUPLED_KEYS for segment in _PATH_SEGMENT.split(path)):
        return False
    return str(entry.get("original") or "") in names  # type: ignore[operator]


#: **内部 ID 键位**的路径后缀。只有落在这几处的字符串才可能被判「内部标识符」。
#:
#: 为什么必须先钉键位、再判形态：实测里 `EXAMPLE_TITLE`（
#: `block_entities[16].Command`）是**玩家可见的标题**，形态上完全符合「全大写下划线」。
#: 只按形态判会把这类真标题永久保护成英文 —— 那是比漏翻更糟的「静默漏翻」。
#: 钉在内部 ID 键位上以后，`Command` / `talk.*` / `text.*` / `custom_name` 这些位置
#: 一律走不到本判据，标题照常翻。
_INTERNAL_ID_SUFFIXES: tuple = (
    "CriteriaName",  # `Objectives[i].CriteriaName`（计分判据，内部 ID）
    "Recipes",  # 村民交易配方键
)
#: A①：锁的**组件名**键位（`block_entities[i].lock.components.minecraft:custom_name`）。
#: 实测 800 条引号 ID 全在这里（实测），它是数据标识符而非玩家可见文案。
_LOCK_COMPONENT_SLOT = "lock.components.minecraft:custom_name"
#: `Name` 单独处理：只有这三个父结构里的 `Name` 是内部 ID（队伍 / 目标 / 分数持有者）。
_INTERNAL_NAME_PARENTS: tuple = ("Teams[", "Objectives[", "PlayerScores[")
#: 全大写 + 下划线形态：至少一个下划线、长度 ≥ 6、不含空格（二次确认）。
_UPPER_ID = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")
#: snake_case 形态：至少一个下划线、长度 ≥ 6、全小写。
_LOWER_ID = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$")
#: lowerCamel（`genericTimer`）/ UpperCamel（`LockedCantOpenJustForDecoYesYes`）。
#: 两者都要求**至少一次大小写切换**，因此 `gate` / `Magnus` 这种单词不会被误判成 ID；
#: UpperCamel 还要求第一个词根含小写字母 —— 否则 `KILLALLMONSTERS` 这种「有意的全大写
#: 标题」会被当成驼峰（用例明令它必须不算内部 ID）。
_LOWER_CAMEL = re.compile(r"^[a-z][a-z0-9]*(?:[A-Z][a-z0-9]*)+$")
_UPPER_CAMEL = re.compile(r"^[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]*)+$")
#: **带引号**的内部 ID（`"okimnotgonnamakethesamejoke..."`）。引号是数据标识符的
#: 强证据 —— 玩家可见文案的原文不会自带一对引号；实测 800 条全部落在
#: `lock.components.minecraft:custom_name` 上（见 A①）。
_QUOTED_ID = re.compile(r'^"[A-Za-z0-9_]{8,}"$')
#: 锁组件键位上的**宽松引号串**。实测除 800 条严格形态外还有 8 条引号串内含
#: 撇号（`…"you're dumb…"…`），`_QUOTED_ID` 吃不下 —— 但它们仍在
#: `lock.components.minecraft:custom_name` 上，那是**锁的组件名**，整串引起来本身就是
#: 数据形态，故在「键位命中」的前提下放宽内部字符集。只在此键位生效，别处不认。
_QUOTED_LOOSE = re.compile(r'^"[^"\n]{8,}"$')
#: 判这些形态时要求的最短长度（短串如 `a_b` 更可能是人话缩写）。
_INTERNAL_ID_MIN_LEN = 6


def _is_internal_id_slot(path: str) -> bool:
    """该路径是否落在「内部 ID 键位」上（判据只此一份）。

    A① 把 `lock.components.minecraft:custom_name` 加进键位表：实测 800 条引号 ID
    与 `LockedCantOpenJustForDecoYesYes` 都在这个键上（`block_entities[i].lock.components…`），
    它是**锁的组件名**，不是玩家可见文案。
    """
    if not path:
        return False
    if _LOCK_COMPONENT_SLOT in path:
        return True
    leaf = path.rsplit(".", 1)[-1] if "." in path else path
    leaf = re.sub(r"\[\d+\]$", "", leaf)
    if leaf in _INTERNAL_ID_SUFFIXES:
        return True
    if leaf == "Name":
        return any(parent in path for parent in _INTERNAL_NAME_PARENTS)
    return False


def internal_id_shape(text: str, path: str) -> bool:
    """该串是否是**键位 + 形态双重确认**的内部标识符。

    两道都要过：

    * **键位**：路径落在 `_is_internal_id_slot()`（计分判据 / 队伍与目标名 / 分数持有者 /
      新增的 `lock.components.minecraft:custom_name`）；
    * **形态**：全大写下划线（`KILL_ALL_MONSTERS`）、snake_case（`kill_all_monsters`），
      或后来新增的 lowerCamel（`genericTimer`）/ UpperCamel（`LockedCantOpen…`）/
      带引号 ID（`"…"`）；前两种至少一个下划线、长度 ≥ 6、不含空格。

    不满足键位的一律 `False` —— 这是「不保护 `EXAMPLE_TITLE`」的唯一保障。
    """
    value = (text or "").strip()
    if not value:
        return False
    if not _is_internal_id_slot(path):
        return False
    if _QUOTED_ID.fullmatch(value) is not None:
        return True
    if _LOCK_COMPONENT_SLOT in path and _QUOTED_LOOSE.fullmatch(value) is not None:
        return True
    if len(value) < _INTERNAL_ID_MIN_LEN or " " in value:
        return False
    return (
        _UPPER_ID.fullmatch(value) is not None
        or _LOWER_ID.fullmatch(value) is not None
        or _LOWER_CAMEL.fullmatch(value) is not None
        or _UPPER_CAMEL.fullmatch(value) is not None
    )


#: 成书模板的**占位词**。`written_book_content` 的 `pages` 里写着 `Book Title`
#: / `Book Author` 时，玩家看到的是这本书自己的书名与作者（由 `title` / `author` 字段
#: 渲染），占位词本身不显示 —— 翻了只会把「空位」变成正文。小写精确匹配，不做形态推断。
_BOOK_PLACEHOLDER = frozenset({"book title", "book author"})


def keep_shape(text: str) -> bool:
    """`keep_shape`：西文人名缩写与网址本来就该是英文。

    补一条**裸域名**（`YouTube.com` / `example.net`）：判据只写「网址」，
    既有正则是 `[a-z]+://`（只看带协议的），于是告示牌上写个裸域名会被当成要翻的
    英文句子。判据刻意做窄 —— 无空格 + 末段是 2+ 字母的 TLD —— 不碰 `26.3` 这类
    数字、也不碰 `J. R. R. Tolkien`（那档由 `_NAME_ABBR` 负责）。

    补**成书占位词**（`Book Title` / `Book Author`）：见 `_BOOK_PLACEHOLDER`。
    """
    s = (text or "").strip()
    if not s:
        return False
    if s.lower() in _BOOK_PLACEHOLDER:
        return True
    if re.fullmatch(_NAME_ABBR, s):
        return True
    if re.search(_URL, s, re.IGNORECASE) is not None:
        return True
    return re.fullmatch(_BARE_DOMAIN, s) is not None


# --------------------------------------------------------------------------
# 保留项候选（派工前的裁决入口）
# --------------------------------------------------------------------------

#: 四条归因的封闭取值（`keep_candidate_reason()` 的唯一出口）。
#: 只用来在清单里分档，**不是**判定结果 —— 清单里每一行都等人工填「保留 / 照翻」。
KEEP_CAND_FORMAT = "格式串"
KEEP_CAND_ROMAN = "罗马数字"
KEEP_CAND_CREDIT = "署名语境"
KEEP_CAND_DROPPED = "候选表剔出"
KEEP_CAND_COMMAND = "命令"

#: 占位符：`%s` / `%1$s` / `%d` / `%.2f`，以及派工单里用来护住占位符的
#: `__MC_KEEP_n__`（人工在术语表里照抄那个形态是取不到原文的，所以要能认出来）。
_PLACEHOLDER = re.compile(r"__MC_KEEP_\d+__|%\d*\$?[-+ #0]*\d*(?:\.\d+)?[sdfiuxX]")

#: 蛇形标识符（`build_time` / `data_value`）：`关键帧` 式的模板前缀，不是一个「词」。
#: 数可读词之前先摘掉它，否则 `build_time = %s` 会被算成 2 个词而漏判格式串。
_SNAKE_IDENT = re.compile(r"[A-Za-z0-9]*_[A-Za-z0-9_]*")

#: 规范罗马数字（`II`～`IX`、`XIV`…）与非规范的重复写法（`IIII`，钟面 / 关卡编号常见）。
#: 不用「字符集全落在 IVXLCDM 里」这种宽判据：`CIVIL` / `DVD` / `dim` 都会中。
_ROMAN_CANON = re.compile(
    r"M{0,4}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})"
)
_ROMAN_REPEAT = re.compile(r"([IVXLCDM])\1{1,5}")

#: 「署名语境」的**键位**判据：书作者、画作作者、曲目。只看键名分段，不看语义 ——
#: 认的是「这个字段装的就是署名」这条载体事实。分段边界是 `.` `:` `[` `]`，
#: 所以 `connect.authorizing` / `gui.friends.error.unauthorized` 不会被 `author` 误吞。
#: `music` 分段的键位就是曲目名本身（`lang:music.game.minecraft` 的值是
#: `C418 - Minecraft`），因此与 `music_disc` 并列。
_CREDIT_SEGMENT = re.compile(
    r"(?:^|[.:\[\]])(?:"
    r"author|authors|artist|artists|painter|painters|composer|composers|byauthor"
    r"|music|musics|music_disc[0-9_]*|record[0-9_]*"
    r")(?=$|[.:\[\]])",
    re.IGNORECASE,
)

#: 「署名语境」的**文本**判据：`Music by X` 与 `艺人 - 曲目` 两形态。
#: 这一档刻意做窄（两侧都以字母起头、不含数字），否则 `BT - 30` 这类型号串也会进来。
_CREDIT_TEXT = re.compile(r"^\s*(?:music|soundtrack|composed)\s+by\s+\S.*$", re.IGNORECASE)
_CREDIT_DASH = re.compile(
    r"^[A-Za-z][A-Za-z.'& ]{1,40}\s+-\s+[A-Za-z][A-Za-z0-9.'& ]{0,60}$"
)


def keep_candidate_reason(
    text: str,
    path: str = "",
    loc_type: str = "",
    dropped_terms: Iterable[str] = (),
) -> str | None:
    """这条原文是不是「疑似该保留」的候选 —— 进 `lists/keep-candidates.tsv` 等人工裁决。

    为什么要有这个入口：署名 / 品牌 / 罗马数字 / 纯格式串（`%s`）本来就该保留英文，
    但扫描链把它们判 `todo` 送进派工，模型照常「译」成原文抄回，最后在 `validate`
    集中变成 V5 空转 —— 一次派工 + 一轮裁决 + 两轮闸门往返，全是可省的。

    四条判据**全部确定性**（不看语义、不调模型），任一命中即返回归因：

    * `格式串`：含占位符，且剥掉占位符后剩余的可读词不足 2 个（`%s` / `Id #%s` /
      `build_time = %s`）。带成句文本的模板（`Press %s to jump`）不命中 —— 那是要译的。
    * `罗马数字`：整串是规范罗马数字或同位重复写法（`II` / `iv` / `IIII`）。
      用规范式而不是「字符集判据」：后者会把 `CIVIL` / `DVD` 一起收进来。
    * `署名语境`：`field_path` 落在书作者 / 画作作者 / 曲目键位上，或整串是
      `Music by X` / `Artist - Track` 形态。**只看键名与形状，不看语义**。
    * `候选表剔出`：整串等于 `glossary.candidates.filtered.tsv` 里因 `lowercase`
      被剔的项，且该串自身不是全小写（`C418` 因资源 ID 里出现 `c418` 被剔，
      但它显然不是普通名词）。

    返回值只用于分档；**是否真的保留是人写的裁决**（见批 2 的 `keep:candidate`）。
    本函数不改任何条目状态，也不参与任何闸门。
    """
    value = _FORMAT_CODES.sub("", str(text or "")).strip()
    if not value:
        return None
    if _PLACEHOLDER.search(value):
        rest = _SNAKE_IDENT.sub(" ", _PLACEHOLDER.sub(" ", value))
        if len(_ASCII_WORD.findall(rest)) < 2:
            return KEEP_CAND_FORMAT
    if _COMMAND_PAGE.match(value):
        # 命令文本（`/tick freeze` / `//set`）：翻成中文就把命令废了。
        # 书页里的命令由 `auto_skip()` 判 `skip:command`；告示牌 / 标签上的同名文本
        # 走不到那里（那条判据限书页），于是照常派工、照常译回原文 —— 本档把它提前收住。
        return KEEP_CAND_COMMAND
    upper = value.upper()
    if 2 <= len(upper) <= 6 and (
        _ROMAN_CANON.fullmatch(upper) or _ROMAN_REPEAT.fullmatch(upper)
    ):
        return KEEP_CAND_ROMAN
    if (
        _CREDIT_SEGMENT.search(str(path or ""))
        or _CREDIT_TEXT.match(value)
        or _CREDIT_DASH.fullmatch(value)
    ):
        return KEEP_CAND_CREDIT
    if dropped_terms and value in dropped_terms and value != value.lower():
        return KEEP_CAND_DROPPED
    return None


#: 格式码（`§a` / `§l` / `§r`）。只用于「整串是否等于术语」的比较，不改写任何入口数据。
_FORMAT_CODES = re.compile(r"§[0-9A-FK-ORa-fk-or]")

#: 代号 / 玩家 ID 尾部常带的标点（中文全角冒号也在内）——判形状前先剥掉。
_CODENAME_TAIL = "：:，,。.！!？?、"

#: 连串的感叹 / 问号（`!!!!11!!!1!` / `!!!!!!!!!!!`）：玩家打字式的强调，不是代号。
#: 单个标点不算（`DVR PMC!` 仍按代号处理）—— 只有连串才是「这是文案」的信号。
#: 实测三条真实告示牌都含连串：`DONT DO IT!!!!11!!!1!` / `TO YOU'RE SOLE!!!1!`
#: / `AROURNGG!!!!!!!!!!!1!`。`_CODENAME_TAIL` 只剥**尾部**，句中那截原样参与判断，
#: 于是 `_abbrev_word_count` 拿到 `!!!!11!!!1!` 这种含 `!` 的「词」⇒ 算 0 ⇒ 落到
#: 「单 token 且含数字」档被判代号。
_PUNCT_NOISE = re.compile(r"[!?！？]{2,}")

#: 纯数值 + 百分号（`100%` / `87.5％`）：数值不是待翻文本，也不是「含数字的机器串」。
#: 判它不算代号时为的是让它走 `looks_text` 的既有判据（数字 ⇒ 非文本），归因落到
#: 「本来就不该翻」，而不是「看起来像代号」—— 后者会让人误以为要人工裁决。
_PERCENT_VALUE = re.compile(r"\d+(?:\.\d+)?\s*[%％]")


def _is_ordinary_word(token: str) -> bool:
    """普通词（可读的自然语言词）：长度 ≥2 且含小写字母 —— **不限文字系统**。

    必须用 `str.islower()` 而不是 `[a-z]`：`8 цифр`（俄语「8 位」）里 `цифр` 是小写
    普通词，按 ASCII 判会漏掉它，于是整串被判成代号（`8 цифр` 就是这么漏的）。
    `AIaA-Zugangskarte` 的 `Zugangskarte` 同理。
    """
    return len(token) >= 2 and any(char.islower() for char in token)


#: 枚举序号前缀（`1.` / `2)` / `IV.` / `III)`）：成书目录、关卡列表、说明书步骤的写法。
#: 它把「序号 + 全大写标题」拼成一个「含数字、又没有普通词」的串，于是命中了下面
#: 「2–3 个 token 且含数字 ⇒ 没有普通词才算代号」那一档 —— 实测 `1. JUMP` / `2. COLLECT`
#: / `3. FIND` 三页关卡标题就这样被当成了机器代号，`kept` 之后验收门一声不响。
_ENUM_PREFIX = re.compile(r"^\s*(?:\d{1,3}[.)]|[IVX]{1,4}[.)])\s+")

#: 「全大写标题」：只有大写字母、空格、`'` `&` `-`，且**含元音**（≥3 字母才判）。
#: 含元音是它与打码串的分水岭 —— `DVR PMC` / `XX COOL GUY XX` 这类「不含元音的全大写词」
#: 仍按代号处理，`JUMP` / `COLLECT` / `THE END` 则是可读标题。
_UPPER_TITLE = re.compile(r"[A-Z][A-Z'&\- ]*")


def _is_numbered_title(value: str) -> bool:
    """`枚举序号 + 全大写标题` 的结构特征（`1. JUMP` / `IV. THE END` / `12) BOSS FIGHT`）。

    只在**后面跟着可读的全大写标题**时才认：`1. DVR` / `3. XX COOL GUY XX` 这类
    「序号 + 打码串」不算，它仍要按代号判 —— 剥掉前缀就放行会把真代号一起放过。

    「可读」的第二道门槛是 `_abbrev_word_count(rest) < 2`：全大写 + 含元音不足以把
    `XX COOL GUY XX` 与 `THE END` 分开（前者也有元音），而「≥2 个不含元音的全大写词」
    恰好就是打码串的形状信号 —— 与代号判据第 ④ 条同一把尺，不另立标准。
    """
    match = _ENUM_PREFIX.match(value)
    if match is None:
        return False
    rest = value[match.end():].strip()
    return (
        len(rest) >= 3
        and _UPPER_TITLE.fullmatch(rest) is not None
        and re.search(r"[AEIOU]", rest) is not None
        and _abbrev_word_count(rest) < 2
    )


def is_codename_shape(text: str) -> bool:
    """单串是否「机器代号 / 玩家 ID」形状 —— 与 `is_decoration` 同级，纯形状判据。

    **2026-12-02 收紧**：原第 ① 条「含任一阿拉伯数字 ⇒ 代号」把带数字的
    普通句子一并判成代号（实测 647 条 `kept/shape` 里 203 条是必译的非英文散文或
    `8 Digits` 这类 UI 文案）。数字只是**弱信号**，必须与「没有句子结构」同时成立。

    现在的四类强形状：

    ① **单 token 且含数字**（`DW47`、`BT - 30`、`OS37`、`8`、`1/8`、`56259348`）；
    ② **首或尾有下划线**（`_Trica_`、`LAMBO507__`）；
    ③ **单 token、既有小写又有连续大写 ≥2**（`LAPTELe` 的 `LAPT`）。
       多 token 的同形态（`VHS Retrieved`）**不再命中** —— 那是「缩写 + 正常词」的
       UI 文案（实测 8 例），交给 (b) 档的全大写规则或 (c) 档人工裁决。
       **连字符复合词例外**：`AIaA-Zugangskarte` / `AIaA-Aufnahmekabine` 的
       前缀是专名缩写、后半是普通词 ⇒ 命中 ③ 的形态但不是代号，判「该翻」；
       `TNT-01`（后缀是数字）与 `AIaA`（无连字符）不受影响。
    ④ **缩写串**：≥2 个全大写词，其中**至少 2 个词不含元音**（`DVR PMC`、`XX COOL GUY XX`）。

    **数字在多 token 串里只弱判**：≥4 个 token ⇒ 一律不是代号（那是一句话）；
    2–3 个 token 且含数字 ⇒ 仅当**没有任何普通词**时才算代号
    （`PS5` 命中；`8 Digits` / `MK II Armor` / `Level 5` / `Top 10` / `Day 1` 不命中）。

    「纯全大写文案」仍一字不放（2026-11-11 裁决），`_abbrev_word_count` 的规则不变。

    **边界实测**（2026-12-02，本机真跑）：18 个必留样本 + 38 个必翻样本，错判 1 例
    （`MK II` 判该翻 —— 与原实现一致，且它是装甲型号不是打码串，走 `overrides.tsv`）。

    两个消费点：`report._looks_english()` 用它把代号挡出「残留英文」（代号不是译文，
    全角化后仍是英文形态，不该要求人工确认）；`idle_shape()` 用它把代号先判 (a) 保留。
    """
    value = _FORMAT_CODES.sub("", str(text or "")).strip()
    if _PERCENT_VALUE.fullmatch(value):
        # `100%` / `87.5％`：纯数值。仍归「本来不该翻」，但归因要说清是数值不是机器串。
        return True
    value = value.rstrip(_CODENAME_TAIL)
    if not value:
        return False
    # 「枚举序号 + 全大写标题」是**标题**的结构特征，不是代号（`1. JUMP` / `IV. THE END`）。
    # 放在 token 形态判据之前：这类串的全部信号就是「含数字 + 没有普通词」，而那两条
    # 判据本身不能动 —— 「全大写词不算普通词」是既有裁决（放宽会放过 `DVR PMC` 这类打码串）。
    if _is_numbered_title(value):
        return False
    if _PUNCT_NOISE.search(value):
        # 连串感叹 / 问号 ⇒ 玩家手打的口号或强调（`DONT DO IT!!!!11!!!1!`）。
        # 这是**文案**形状，不是代号 —— 必须排在下面的 token 形态判据之前，
        # 否则句中那截 `!!!!11!!!1!` 会让 `_abbrev_word_count` 算 0、
        # 落进「单 token 且含数字 ⇒ 代号」档。
        return False
    tokens = value.split()
    # 前置否决：≥2 个普通词 ⇒ 是句子，不是代号（挡 `DW47: Some text` 这类）
    if sum(1 for token in tokens if _is_ordinary_word(token)) >= 2:
        return False
    if _abbrev_word_count(value) >= 2:
        return True
    # 序号前缀参与「含数字」信号，但**不参与 token 计数与缩写词计数** —— 否则
    # `3. XX COOL GUY XX` 会被 `3.` 顶成 5 个 token、落进下面的「≥4 token ⇒ 是句子」，
    # 而它剥掉序号后就是 `XX COOL GUY XX`（第 ④ 条打码串）。这里只把前缀当分隔符。
    _enum = _ENUM_PREFIX.match(value)
    if _enum is not None and _abbrev_word_count(value[_enum.end():].strip()) >= 2:
        return True
    if len(tokens) >= 4:
        return False
    if len(tokens) == 1:
        token = tokens[0]
        if any(char.isdigit() for char in value):
            return True
        if value.startswith("_") or value.endswith("_"):
            return True
        if re.search(r"[a-z]", value) and re.search(r"[A-Z]{2,}", value):
            # ③ 的连字符例外：前缀是大写缩写、后半是普通词（`AIaA-Zugangskarte`）
            head, sep, tail = token.partition("-")
            if sep and len(tail) >= 4 and not tail.isupper() and any(char.islower() for char in tail):
                return False
            return True
        return False
    if any(char.isdigit() for char in value):
        # `PS5` / `TNT-01` 命中；`Top 10` / `Day 1` / `Level 5` / `MK II Armor` 不命中
        return not any(_is_ordinary_word(token) for token in tokens)
    return False


def _abbrev_word_count(value: str) -> int:
    """数「不含元音的全大写词」有几个 —— 缩写串（玩家 ID / 化名）的形状信号。

    `DVR PMC`（2 个）与 `XX COOL GUY XX`（`XX` 两个）命中；`METALLIC CROWBAR`、
    `CLICK HERE`、`NO WAY` 每个词都有元音 ⇒ 0，仍按文案判。要求全部词都是纯大写
    字母/数字，任何一个小写词或带括号的串（`[CLICK HERE]`）直接算 0。**单字母词不计**
    （`MR T` 只有 `MR` 一个，仍是称谓、该意译），所以要求词长 ≥2。
    """
    tokens = value.split()
    if len(tokens) < 2:
        return 0
    if any(not re.fullmatch(r"[A-Z0-9]+", token) for token in tokens):
        return 0
    return sum(
        1
        for token in tokens
        if len(token) >= 2 and re.fullmatch(r"[A-Z]+", token) and not re.search(r"[AEIOU]", token)
    )


#: 候选表裁决的两个取值（与 `glossary.KEEP_DECISIONS` 同源，这里只用来比字符串）。
KEEP_DECIDED = "保留"


def normalize_keep_decisions(mapping: Mapping[str, str]) -> Dict[str, str]:
    """把 `lists/keep-candidates.tsv` 的裁决归一成 `{剥 § 码的原文: 裁决}`。

    归一口径与 `identity_keep()` 逐字一致（剥 `§` 格式码 + 去首尾空白），
    因为两者做的是同一件事：「这**整串**要不要保留」。键不归一的话，
    原文带 `§a` 前缀的条目永远命中不了 —— 而人工在清单里看到的就是带码的原文。
    """
    return {
        _FORMAT_CODES.sub("", str(text)).strip(): str(decision)
        for text, decision in (mapping or {}).items()
    }


def keep_decided(text: str, decisions: Mapping[str, str]) -> bool:
    """这条原文是否被候选表裁决成「保留」（整串等值，不做子串命中）。"""
    if not decisions:
        return False
    value = _FORMAT_CODES.sub("", str(text or "")).strip()
    return decisions.get(value) == KEEP_DECIDED


def identity_keep(text: str, frozen: Mapping[str, str]) -> str | None:
    """整串等于术语表里的 identity 行（`Term⇥Term`）⇒ 返回命中的术语，否则 `None`。

    `Term → Term` 是「人工决定保留原文」的写法：整串就是这个词时，它本来没有可翻的部分。
    原先这种决定只约束「译名怎么写」，V5 照旧把 `译文 == 原文` 判成空转，于是每条专名
    都得再写一行 `overrides.tsv` 才能过 —— 两套机制彼此不知道对方存在。

    判据刻意只认**整串等值**（剥掉 `§` 格式码与首尾空白后）：
    句子里含该专名不算 —— 那种条目译文必然与原文不同，本来就到不了 V5；
    把它们也算进来就成了「整句不翻」。

    术语表里写 identity 行的前提是「玩家必须看到英文原文」（品牌 / 缩写 / 作品名）；
    普通名词写成 identity 会让整串条目不翻，这是人写在表里的决定，工具不替它兜底。
    """
    value = _FORMAT_CODES.sub("", str(text or "")).strip()
    if not value or not frozen:
        return None
    translated = frozen.get(value)
    if translated is None:
        return None
    return value if _FORMAT_CODES.sub("", str(translated)).strip() == value else None


def visible_english(text: str, min_words: int = 2) -> bool:
    """这段文字是不是「玩家能看见、且显然还没翻」的外文。

    判据只有三条，刻意做得又窄又硬（宽了会淹掉真缺陷，而白名单是人工兜底的口）：

    * **不含 CJK** —— 含汉字就不再是「残留英文」（混排另由 `is_mixed_latin()` 归因）；
    * **有可读词**：`≥ min_words` 个 ASCII 单词（`[A-Za-z]{2,}`）**或** `≥ min_words`
      段非拉丁字母（希腊 / 西里尔，`_LETTERS_OTHER`）—— 单个词一律放过：专名
      （`Exampleton`）、缩写（`CXXIV`）、单个英文词是既有判据里最难自动裁决的一档，
      交给人工；这类噪音在实测里占绝大多数。

    **第三条的非拉丁分支是 2026-12-02 补的**（原只有 ASCII）：`Задаёт частоты по
    кодам из 8 цифр.`（俄语物品 lore）在 `dispatchable()` 侧判「该翻」（`looks_text`
    认得西里尔字母），而审计侧数出 0 个 ASCII 词 ⇒ `skip:one-word` 放过。同一串
    两条链结论相反，正是「两条链各判一套」要根除的那种分叉 —— 而这一条还额外违反「非英文源同样要翻」
    「非英文源同样要翻」：109 条必译的俄语散文全靠这条链被静默放过。

    `_LETTERS_OTHER` 与 `looks_text()` 用的是**同一个**正则（不是另抄一份）：两处对
    「什么算可读字母」必须只有一个答案。

    残留审计（`audit.py`）与 `overrides.tsv` 的 SKIP 风险提示共用本函数（同一口径
    只写一份，否则两处迟早对不上）。
    """
    s = (text or "").strip()
    if not s:
        return False
    if _ESCAPE_ONLY.fullmatch(s):
        # `\uE010\uE011` 会被数成 2 个「英文词」，在残留审计里误报 A 桶
        #（实测白名单 38 行大半是这么来的）。
        return False
    if _CJK_ANY.search(s):
        return False
    words = len(re.findall(r"[A-Za-z]{2,}", s))
    if words >= int(min_words):
        return True
    return len(_LETTERS_OTHER.findall(s)) >= int(min_words)


def protect(text: str) -> bool:
    """保护集：`name=` / `Name:""` 形态的机制标识符与非 ASCII 标记名。"""
    s = (text or "").strip()
    if not s:
        return False
    if _PROTECT_NAME_EQ.search(s):
        return True
    if _PROTECT_NAME_EMPTY.search(s):
        return True
    if _MARK_NAME.fullmatch(s) and not any(ord(char) < 128 for char in s):
        return True
    return False


def is_decoration(text: str) -> bool:
    """装饰边框槽：形如 `----====----` / `====` / `| | |` 的纯符号行。"""
    s = text or ""
    if not s.strip():
        return False
    if not _DECORATION.fullmatch(s):
        return False
    return any(char in _DECORATION_MARK for char in s)


def is_fixed_slot(text: str) -> bool:
    """固定槽：翻译键、运行时查询、作者已写好的中文。"""
    s = (text or "").strip()
    if not s:
        return False
    if s.startswith("translate:"):
        return True
    if _QUERY.search(s):
        return True
    return _CJK_ANY.search(s) is not None


def fixed_slot_why(text: str) -> str:
    """固定槽的原因码：不新造 `protect:fixed`，按类别复用例举值。

    * 翻译键 ⇒ `exempt:translate`（`exempt` 键）
    * 运行时查询（`{"score":…}` 等）⇒ `exempt:runtime_query`（`exempt` 键）
    * 作者已写好的中文 ⇒ `skip:nontext`（含 CJK 时 `looks_text` 为假）
    """
    s = (text or "").strip()
    if s.startswith("translate:"):
        return registry.EXEMPT_KEYS["translate"]["why"]
    if _QUERY.search(s):
        return registry.EXEMPT_KEYS["runtime_query"]["why"]
    return "skip:nontext"


# --------------------------------------------------------------------------
# 空转分层
# --------------------------------------------------------------------------

#: 三档裁决值（`idle_shape()` 的唯一出口）。
IDLE_KEPT = "kept"  # (a) 合法保留 —— 本来就是英文 / 数据标识符
IDLE_REJECT = "reject"  # (b) 该翻未翻 —— 译文==原文说明这句话没被翻
IDLE_PENDING = "idle_pending"  # (c) 拿不准 —— 待人工裁决


def _loc_type_of(entry: Mapping[str, object]) -> str:
    """`entry.loc.type`（缺 `loc` / 非对象时返回空串）。`idle_shape` 的 `LastOutput`
    键位规则要用它区分「NBT 路径下的落点」与别处同名子串。"""
    loc = entry.get("loc")
    if isinstance(loc, Mapping):
        return str(loc.get("type") or "")
    return ""

#: `LastOutput` 键位（明列不得翻）：实测 129 条驼峰全在
#: `LastOutput.extra[].with[].with[].text`。判据是**键位**而不是形态 ——  说的是
#: 「这个键不该翻」，与文本长什么样无关。
_LASTOUTPUT_KEY = "LastOutput"

#: (a)④ 「2–5 字母全大写缩写/品牌保留」**已于 2026-11-11 经用户裁决废除** ——
#: 用户选择「全部该翻」：`EMU`×9 / `TNT`×1 / `EPA`×2 一并落 (b)（全大写规则）或 (c)。
#: 判据本体（原 `_BRAND_ABBR = ^[A-Z]{2,5}$`）随之删除；若后续出现误翻，
#: 走 `overrides.tsv` 人工固定（既有机制，不需判据兜底）。
#: (b)① 方括号 UI 文案（`[CLICK HERE]` / `[RESET TO START]`）：实测 383 条。
_BRACKET_UI = re.compile(r"^\s*\[[^\]\n]{1,60}\]\s*$")
#: (b)② 全大写短语（`METALLIC CROWBAR` / `MANIPULATOR` / `NA NA NA`）。
_UPPER_PHRASE = re.compile(r"^[A-Z][A-Z0-9 _'&.\-]{2,}$")
#: (b)③ 单 / 双词人名（`Guard Distractor` / `Bill` / `Magnus`）。
_PERSON_ONE = re.compile(r"^[A-Z][a-z]+$")
_PERSON_TWO = re.compile(r"^[A-Z][a-z]+ [A-Z][a-z]+$")
#: 「有 ASCII 词」的判据（(c) 的门槛）：≥2 个连续字母才算词。
_ASCII_WORD = re.compile(r"[A-Za-z]{2,}")


def idle_shape(
    text: str, path: str = "", loc_type: str | None = None
) -> Tuple[str, str]:
    """把「译文==原文」的空转条目按形状分三档 —— **唯一入口**。

    返回 `(verdict, why)`，`verdict ∈ {IDLE_KEPT, IDLE_REJECT, IDLE_PENDING}`：

    * **(a) `kept`** —— 合法保留（本来就该是英文）。四类：
      ① 内部 ID（**键位 + 形态双重确认**，形态集含 `_LOWER_CAMEL` / `_UPPER_CAMEL` /
      `_QUOTED_ID` / `_QUOTED_LOOSE`，键位表见 `_is_internal_id_slot()`）；
      ② `LastOutput` 键位（`loc.type == "nbt_path"`）；③ 纯符号 / 无词 /
      `keep_shape`（人名缩写签名、URL）/ 固定槽（`translate:` / 运行时查询 / 已有中文）；
      ④ **机器代号 / 玩家 ID 形状**（`is_codename_shape()`：含数字 / 下划线边缘 /
      串内连续大写，如 `DW47`、`BT - 30`、`LAPTELe`、`_Trica_`；普通驼峰不算，见该函数）。
    * **(b) `reject`** —— 该翻未翻：方括号 UI、全大写短语（含 2–5 字母缩写，
      2026-11-11 用户裁决「全部该翻」）、单 / 双词人名。
    * **(c) `idle_pending`** —— 其余（有 ASCII 词、无 CJK、不命中 (a)(b)）⇒ 待人工裁决。
      **含无键位的驼峰 / 引号串**（2026-11-11 用户裁决：形态豁免限键位 ——
      驼峰 / 引号只有落在机制键位上才保留，无键位同形状串落 (c)）。

    **顺序铁律：先 (a) 再 (b)**。（不得仅告警）与 （保留类）会打架 ——
    键位命中的串（如 800 条引号 ID）既是「全大写/形态相近」又是保留类，必须先判 (a)；
    反过来先判 (b) 就会把内部 ID 判成「该翻未翻」，进而让 V5 把一批**合法保留**的条目拒收。
    （(a)④ 缩写品牌档废除后，`EMU` 这类 2–5 字母串按裁决落 (b)——它是文案不是 ID。
    同一条铁律也管 (a)④ 的机器代号：`BT - 30` 先命中 `is_codename_shape()` 才没被
    `_UPPER_PHRASE` 吃掉。）

    `loc_type`：键位豁免**必须** `loc.type == "nbt_path"`（与验收口径都是
    「键位 + 载体」双确认）。三个生产调用点（`classify()` / `validate._v5()` /
    `report._idle_tiers()`）都传真实 `entry.loc.type`；只有独立探针的纯形状模式才
    允许不传 —— 不传时该条规则**不命中**（宁漏勿滥：把非 NBT 载体整键跳过才是事故）。
    这是签名 `idle_shape(text, path)` 的向后兼容扩展。
    """
    value = (text or "").strip()
    raw = text or ""
    if not value:
        # 空原文（空槽）没有「翻没翻」可言：沿用既有归因 —— 空串 `skip:empty`，
        # 纯空白 `skip:nontext`（与 `_failure_why()` 同一口径）。
        return IDLE_KEPT, ("skip:empty" if raw == "" else "skip:nontext")

    # ---- (a) 合法保留 ----------------------------------------------------
    # ② 键位规则排在形态判据之前：`LastOutput` 下的驼峰（实测 129 条）既符合「内部 ID 形态」
    # 又符合「 键位豁免」，两条都落 (a)，但归因必须精确到键位 —— 报告与计数按 `why` 分列，
    # 记成 `shape:id` 就看不出「这批是按键位说不得翻的」。
    if _LASTOUTPUT_KEY in (path or "") and loc_type == "nbt_path":
        return IDLE_KEPT, "scope:lastoutput"
    if _ESCAPE_ONLY.fullmatch(value):
        # 字体图标 / 格式码的 `\uXXXX` 转义串：模型照抄回来是**正确**行为，不是空转。
        # 复用 `skip:nontext`（`WHY_CODES` 是封闭枚举，不为这一档新增码）—— 老产物里
        # 已经落 `idle_pending` 的条目重放时会自动归 (a)，不必手改 `entries.json`。
        return IDLE_KEPT, "skip:nontext"
    if internal_id_shape(value, path):
        return IDLE_KEPT, "shape:id"
    if is_codename_shape(raw):
        # ④ 机器代号 / 玩家 ID 形状（`DW47` / `BT - 30` / `LAPTELe` / `_Trica_`）。
        # **顺序铁律**：必须排在 (b) 的 `_UPPER_PHRASE` / `_PERSON_ONE` 之前，否则
        # `BT - 30`、`LAPTELe` 这类仍会被判「该翻未翻」而拒收。
        # 纯全大写文案（`MUI` / `METALLIC CROWBAR`）、首字母大写单词（`Crx` / `Untide`）
        # 与普通驼峰（`JustCtlin` / `LockedCantOpen…`）**不命中** —— 前者按 2026-11-11
        # 裁决仍判该翻，后者按同一条裁决「形态豁免限键位」仍落 (c)，都不在这里放宽。
        # `why` 沿用 `shape`：`WHY_CODES` 是封闭枚举，不为这一档新增码；它与
        # `keep_shape` 同属「形状判据 ⇒ 保留原文」，报告分档只看 verdict，不看这个 why。
        return IDLE_KEPT, "shape"
    # 2026-11-11 用户裁决（形态豁免限键位）：**不再**给 quoted / lowerCamel / upperCamel
    # 提供无键位的「形态独立豁免」。原来这里有一个裸形态块，把无键位同形状串也保下来 ——
    # 现在收紧为「键位 + 形态双重确认」（即 `internal_id_shape()` 一道）：实测 800 条引号
    # 全在 `lock.components.minecraft:custom_name`、177 条驼峰全在 `LastOutput`+`nbt_path`，
    # 收紧应零变档；无键位的同形状串落 (c) 待人工 —— 不限定键位就不保护。
    if is_decoration(raw):
        return IDLE_KEPT, "protect:border"
    if is_fixed_slot(raw):
        return IDLE_KEPT, fixed_slot_why(raw)
    if keep_shape(raw):
        return IDLE_KEPT, "shape"
    if (
        _ASCII_WORD.search(value) is None
        and _LETTERS_OTHER.search(value) is None
        # 点分隔缩写逐字母成段，`_ASCII_WORD`（2 连续字母）永远不命中。不补这条
        # 就会被判「没有词可翻」⇒ (a) 档 kept，`looks_text` 那边改得再对也到不了。
        and _DOTTED_ABBR.fullmatch(value) is None
    ):
        # 纯符号 / 数字 / 单字母（`X        X`）：没有词可翻。
        return IDLE_KEPT, "skip:nontext"

    # ---- (b) 该翻未翻 ----------------------------------------------------
    if _BRACKET_UI.fullmatch(value):
        return IDLE_REJECT, "V5"
    if _UPPER_PHRASE.fullmatch(value):
        # 全大写牌面词该翻（`METALLIC CROWBAR` / `MANIPULATOR` / `NA NA NA`）。
        # 2026-11-11 用户裁决「2–5 字母全大写全部该翻」后，`TIME` / `BLKKK` /
        # `EMU` / `TNT` / `EPA` 也落在这里（原来 (a)④ 先拦，现档已废除）。
        return IDLE_REJECT, "V5"
    if _PERSON_TWO.fullmatch(value) or _PERSON_ONE.fullmatch(value):
        return IDLE_REJECT, "V5"

    # ---- (c) 待人工裁决 --------------------------------------------------
    return IDLE_PENDING, "V5"


#: 只有拿到原版对照的两种扩展名才进闸门。`.properties` 是 1.13 前的旧格式，
#: 与现行 `en_us.json` / `en_us.lang` 不同源，**不套闸门**（边界 ③）。
VANILLA_GATE_EXTENSIONS = frozenset({"json", "lang"})


def vanilla_skip(entry: Mapping[str, object], vanilla: object | None = None) -> bool:
    """原版闸门：该语言键的英文值与原版快照逐字节相同、且原版 `zh` 可用 ⇒ 跳过。

    比较本体**只在 `snapshot.Snapshot.is_vanilla_key`**（同键同值唯有一份实现），
    本函数只负责两件事：判「这条是不是该进闸门的语言键」（边界 ③），以及在没有
    词库时一律**不跳过** —— 包类没有游戏版本串时档位判不出，明令不得猜档。

    `vanilla` 只要提供 `is_vanilla_key(key, en) -> bool` 即可（`scan` 传 `Snapshot`；
    自测可传替身），本模块不依赖 `snapshot` 模块本身。
    """
    judge = getattr(vanilla, "is_vanilla_key", None)
    if not callable(judge):
        return False
    loc = entry.get("loc")
    if not isinstance(loc, Mapping):
        return False
    if str(loc.get("type") or "") != "lang_key":
        return False
    if str(loc.get("extension") or "") not in VANILLA_GATE_EXTENSIONS:
        return False
    key = str(loc.get("key") or "")
    if not key:
        return False
    return bool(judge(key, str(entry.get("original") or "")))


def dispatchable(entry: Mapping[str, object]) -> bool:
    """`dispatchable`：一条文本成为 `todo` 当且仅当五条全部成立。

    第 3 条（不是编码载荷）：`looks_text` 对 base64 串必然为真，
    不加这一条它们会以「英文句子」身份进队列。
    """
    text = str(entry.get("original") or "")
    path = str(entry.get("field_path") or "")
    # 1 need：无已有译文、无人工 skip
    if entry.get("translation") is not None:
        return False
    if entry.get("status") in ("kept", "skipped"):
        return False
    # 2 非空
    if not text.strip():
        return False
    # 3 不是编码载荷
    if is_blob(text):
        return False
    # 4 像文本
    if not looks_text(text, is_display_slot(entry)):
        return False
    # 5 无自动跳过
    if auto_skip(text, path) is not None:
        return False
    return True


# --------------------------------------------------------------------------
# overrides.tsv（人工 KEEP / SKIP）
# --------------------------------------------------------------------------


def overrides_key(
    entry: Mapping[str, object],
    pattern_key: str | None = None,
    hit_no: int | None = None,
) -> str:
    """`overrides.tsv` 第一列的文本形式：`stable_key_str(stable_key(entry))`。

    `line_key` / `cmd_*` / `loc = null` 条目必须给出 `pattern_key` / `hit_no`
    （行身份只由 `detect` 现算）；`scan` 侧更推荐直接把算好的串经
    `ctx["stable_key"]` 传进来，避免重复计算。
    """
    return entries.stable_key_str(
        entries.stable_key(entry, pattern_key=pattern_key, hit_no=hit_no)
    )


#: `overrides.tsv` 的四个转义：多行 / 含 Tab 的原文只能在**一行**里写完。
#:
#: 只认这四个，别的反斜杠原样保留 —— 原文里的 `C:\Users` 这类路径不会被吃掉。
_OVERRIDE_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\"}


def escape_override(value: str) -> str:
    """`_unescape_override()` 的逆：多行 / 含 Tab 的原文写成**一行**。

    `\\` 先换成 `\\\\`，再把真换行 / 回车 / 制表符换成 `\\n` / `\\r` / `\\t` —— 顺序
    不能反，否则刚生成的 `\\n` 两字符会在下一步被当成真换行再编码一遍。结果恒能被
    `load_overrides()` 原样还原成同一个字符串（`decisions.tsv` 与
    `lists/override-candidates.tsv` 都用这一份写，读侧才有唯一口径）。
    """
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


def _unescape_override(value: str) -> str:
    """`\\n` / `\\r` / `\\t` / `\\\\` 还原成真字符，其余原样。

    必须**单遍扫描**，不能连着 `replace()`：`\\\\n`（原文就是「反斜杠 + n」两字符）
    会被先解成 `\\n` 再解成换行 —— 那是两个不同的原文。
    """
    if "\\" not in value:
        return value
    out: List[str] = []
    index, end = 0, len(value)
    while index < end:
        char = value[index]
        if char == "\\" and index + 1 < end:
            decoded = _OVERRIDE_ESCAPES.get(value[index + 1])
            if decoded is not None:
                out.append(decoded)
                index += 2
                continue
        out.append(char)
        index += 1
    return "".join(out)


def load_overrides(path: str | pathlib.Path | None) -> Dict[str, dict]:
    """读 `overrides.tsv`（三列 `第一列<TAB>标记<TAB>ref`）。

    第一列有两种形态（`kind` 记在 record 里）：

    * `stable_key` 的序列化串（原形态，`kind="key"`）—— 精确到**一条**条目；
    * `text:<原文>`（`kind="text"`）—— 按原文命中**所有载体**，不必先跑 scan 抄键。
      用于「品牌 / 密码 / 人名」这类同一串在多处出现、且本来就该整串保留的文本。

    **行的语法**：

    * 空行与**以 `#` 开头的行**（允许前置空白）是注释，跳过；报错时的行号仍按物理行算。
    * `text:` 后的原文与第三列 `ref` 里可以写 `\\n` / `\\r` / `\\t` / `\\\\` 四个转义，
      读侧还原成真字符再比 —— 多行原文（ASCII art / 规则书段落）因此能写成一行。
      原文本身含反斜杠时按同样规则写（`\\` 写成 `\\\\`）；别的组合原样保留。
    * 第一列若是 `stable_key` 串**不解码**：它是 `stable_key_str()` 的 JSON，换行本来就
      已转义成 `\\n` 两字符，再解一次会把整行键打断。

    **文件不存在或显式空文件均返回空 dict，不报错**。
    标记非 `KEEP` / `SKIP`、列数不是 3、`text:` 后为空 ⇒ `ClassifyError` 并带行号。
    本函数只读，永不改写该文件。
    """
    if path is None:
        return {}
    target = pathlib.Path(path)
    if not target.exists():
        return {}
    #: 表格是人工用记事本 / Excel 维护的，头一行带 BOM 很常见。按 `utf-8` 读会把
    # `\ufeff` 留在第一列，`text:` 前缀匹配失败 ⇒ 整行退化成 `kind="key"`（永远命中
    # 不到任何条目），闸门第 6 道再按 stable_key 反查不到 ⇒ 静默 blocked。
    text = target.read_text(encoding="utf-8-sig")
    if not text.strip():
        return {}
    result: Dict[str, dict] = {}
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        #: 注释行。文件头想写一行「这行是干嘛的 / 谁改过」不必再另建文件。
        if line.lstrip().startswith("#"):
            continue
        columns = line.split("\t")
        if len(columns) != 3:
            raise ClassifyError(
                f"overrides.tsv 第 {lineno} 行必须是 3 列（第一列<TAB>标记<TAB>ref），"
                f"实际 {len(columns)} 列"
            )
        key, flag, ref = columns
        if flag not in ("KEEP", "SKIP"):
            raise ClassifyError(
                f"overrides.tsv 第 {lineno} 行的标记 {flag!r} 非法，只能是 KEEP / SKIP"
            )
        if key.startswith(OVERRIDE_TEXT_PREFIX):
            original = _unescape_override(key[len(OVERRIDE_TEXT_PREFIX) :])
            if not original:
                raise ClassifyError(
                    f"overrides.tsv 第 {lineno} 行是 `{OVERRIDE_TEXT_PREFIX}` 空原文："
                    "前缀后必须紧跟要保留的原文"
                )
            # 字典键用**解码后**的原文：查表那一侧拿到的是条目里的真字符原文。
            result[OVERRIDE_TEXT_PREFIX + original] = {
                "flag": flag,
                "ref": _unescape_override(ref),
                "line": lineno,
                "kind": "text",
                "text": original,
            }
            continue
        result[key] = {
            "flag": flag,
            "ref": _unescape_override(ref),
            "line": lineno,
            "kind": "key",
        }
    return result


def _lookup_override(
    entry: Mapping[str, object],
    overrides: Mapping[str, dict],
    key_str: str | None = None,
    pattern_key: str | None = None,
    hit_no: int | None = None,
) -> dict | None:
    """按 `stable_key` 文本查人工决定，未命中再按 `text:<原文>` 查（+）。

    `ref` 与条目不一致 ⇒ 未命中（由 `check` 报坏行）。两种形态的 `ref` 口径：
    键行比条目的 `ref`，`text:` 行比**原文** —— 后者是人类手写的串，`ref` 列就是它的
    自校验位，写错字不能静默命中。

    `key_str` 优先（`scan` 已算好）；否则按 `pattern_key` / `hit_no` 现算。
    表为空时直接返回 `None`，不触发 `stable_key()` 的行身份缺参异常。
    """
    if not overrides:
        return None
    record = overrides.get(key_str) if key_str is not None else None
    if record is None and key_str is None:
        # 键行优先（同一条既有键行又有 text 行时，键行胜）
        record = overrides.get(overrides_key(entry, pattern_key, hit_no))
    if record is None:
        original = str(entry.get("original") or "")
        if original:
            record = overrides.get(OVERRIDE_TEXT_PREFIX + original)
    if record is None:
        return None
    if record.get("kind") == "text":
        if record.get("ref") != str(entry.get("original") or ""):
            return None
        return record
    # `ref` 在 schema 3 已不再落盘（实测 29,630/29,630 条恒等于 `original`），
    # 第三列自校验的比对对象改成 `original` —— 与旧值逐字节相同。
    if record.get("ref") != str(entry.get("original") or ""):
        return None
    return record


def override_of(
    entry: Mapping[str, object],
    overrides: Mapping[str, dict],
    key_str: str | None = None,
) -> dict | None:
    """`overrides.tsv` 命中查询的**公开唯一入口**（内部就是 `_lookup_override`）。

    存在的理由：`validate` 也要按 `overrides.tsv` 改判（人工写一行不必重扫整图），
    两条入口必须共用同一份判据 —— 复制一遍查询逻辑迟早分叉（键行优先、`text:` 行的
    `ref` 自校验、表为空时不触发 `stable_key()` 缺参，这些细节抄漏一条就是两个结论）。
    """
    return _lookup_override(entry, overrides, key_str)


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------


def classify(
    entry: Mapping[str, object], ctx: Mapping[str, object] | None = None
) -> Tuple[str, str | None]:
    """判定单条 `Entry`，返回 `(status, why)`。

    正常路径 `status ∈ {todo, kept, skipped}`；两条短路分支例外：
    已有 `translation` ⇒ `("translated", None)`（搬运前形态），
    已是终态（`kept` / `skipped` / `unsupported`）⇒ 原样返回，不重复归因。

    **失败分支一律写 `why`，不得返回 `None`**：空串 ⇒ `skip:empty`；
    纯空白或 `looks_text` 为假 ⇒ `skip:nontext`；装饰边框 ⇒ `protect:border`；
    固定槽 ⇒ `exempt:<键名>` / `skip:nontext`。

    `ctx` 由调用方（`detect`）注入，可选键：

    * `overrides`：`load_overrides()` 的结果
    * `stable_key`：该条已算好的稳定键序列化串（`overrides.tsv` 查表用，**优先**）
    * `pattern_key` / `hit_no`：`line_key` / `cmd_*` 入口stable_key 的行身份上下文
    * `exempt`：命中的 `exempt` 键名（如 `"playsound"` / `"translate"`）
    * `scope_exempt`：该条是否属 `scope_exempt`（`level.dat` 范围外字段）
    * `vanilla`：官方词库（`snapshot.Snapshot`）；给定时对资源包语言键执行原版闸门
    * `path`：`auto_skip` 用的路径串（缺省取 `entry.field_path`）
    * `keep_decisions`：`lists/keep-candidates.tsv` 里已填的裁决（`{原文: 保留/照翻}`，
      键须先过 `normalize_keep_decisions()`）；命中「保留」⇒ `kept / keep:candidate`
    """
    context = dict(ctx or {})
    path = context.get("path")
    if path is None:
        path = str(entry.get("field_path") or "")
    text = str(entry.get("original") or "")

    # 短路：已有译文 / 已是终态，不再参与「该不该翻」判定
    if entry.get("translation") is not None:
        return "translated", None
    if entry.get("status") in ("kept", "skipped", "unsupported"):
        return str(entry["status"]), entry.get("why")  # type: ignore[return-value]

    override = _lookup_override(
        entry,
        context.get("overrides") or {},
        key_str=context.get("stable_key"),  # type: ignore[arg-type]
        pattern_key=context.get("pattern_key"),  # type: ignore[arg-type]
        hit_no=context.get("hit_no"),  # type: ignore[arg-type]
    )
    if override is not None:
        status, why = (
            ("kept", "override:KEEP") if override["flag"] == "KEEP" else ("skipped", "override:SKIP")
        )
    elif keep_decided(text, context.get("keep_decisions") or {}):
        # 候选表裁决「保留」。排在 override 之后：`overrides.tsv` 是更晚、更精确的人工
        # 决定，两者冲突时以后手为准。排在一切形状判据之前：这条是人的结论，
        # 不该再被启发式覆盖。
        status, why = "kept", "keep:candidate"
    elif protect(text):
        status, why = "kept", "protect:ident"
    elif context.get("scope_exempt"):
        status, why = "skipped", registry.SCOPE_EXEMPT_KEYS["level.dat"]["why"]
    elif vanilla_skip(entry, context.get("vanilla")):
        # 原版闸门优先于 `dispatchable`，但**低于**上面的人工决定与保护集。
        # 这类条目仍建正式 Entry（可查），不写译文、不发请求，游戏回落官方中文。
        status, why = "skipped", "scope:vanilla"
    elif context.get("exempt"):
        exempt_key = str(context["exempt"])
        if exempt_key not in registry.EXEMPT_KEYS:
            raise ClassifyError(f"{exempt_key!r} 未在 registry.EXEMPT_KEYS 登记")
        status, why = "skipped", registry.EXEMPT_KEYS[exempt_key]["why"]
    elif is_decoration(text):
        # 装饰边框槽在 keep_shape / auto_skip 之前判定
        status, why = "kept", "protect:border"
    elif _is_coupled(entry, context):
        # 被选择器按名引用的实体名。位置排在人工决定 / 保护集 / 原版闸门之后、
        # 形态判定之前 —— 它是**硬约束**（翻了功能就断），必须压过 keep_shape / auto_skip
        # 那些「大概率的启发式」，但不得压过作者的人工 override。
        status, why = "kept", "coupled"
    elif is_mixed_latin(text):
        # 混排串：不翻（工具不改写已有中文），但要可见 —— 落 `skipped` + `mixed:latin`。
        # 排在 `is_blob` 之前：base64 里不会有汉字，这一条不会抢走它。
        status, why = "skipped", "mixed:latin"
    elif is_blob(text):
        # base64 载荷（皮肤 `properties.value`）。走 `skip:nontext` —— 它确实
        # 不是待翻文本，不新造原因码（封闭枚举）。
        status, why = "skipped", "skip:nontext"
    elif cmdkit.is_translate_only_component(text):
        # **纯** `translate` 组件（`{"italic":false,"translate":"tool.x"}`）。
        # 可见文本由语言文件决定，改它没有意义；不挡就会送翻、被原样抄回、判 V5 空转。
        status, why = "skipped", registry.EXEMPT_KEYS["translate"]["why"]
    elif is_fixed_slot(text):
        status, why = "skipped", fixed_slot_why(text)
    elif (idle := idle_shape(text, str(path), _loc_type_of(entry)))[0] == IDLE_KEPT:
        # 合法保留。`idle_shape()` 是空转三档的**唯一入口**，这里只消费它的
        # (a) 档 —— (b)(c) 档照常往下走 `auto_skip` / `dispatchable`（它们本来就该翻）。
        #
        # **结构保证**：(a) 档在 classify 阶段就变 `kept`，永远到不了 V5 ⇒
        # 800 条引号 ID + 129 条驼峰不可能被「空转判据」误杀。
        # `scope:lastoutput` 例外：它是键位豁免，按既有 `scope:*` 口径落 `skipped`。
        # `skip:*` / `exempt:*` / `scope:*` 三个前缀同理 —— 沿用既有的「跳过」分档，
        # 只有 `shape` / `shape:id` / `protect:border` 才是 `kept`（合法保留）。
        skipped_why = idle[1].startswith(("skip:", "exempt:", "scope:"))
        status, why = ("skipped" if skipped_why else "kept"), idle[1]
    else:
        code = auto_skip(text, str(path))
        if code is not None:
            status, why = "skipped", code
        elif dispatchable(entry):
            status, why = "todo", None
        else:
            status, why = "skipped", _failure_why(text)
    validate_why(why)
    return status, why


def _failure_why(text: str) -> str:
    """失败归因（MUST）：空串 ⇒ `skip:empty`；其余 ⇒ `skip:nontext`。"""
    if text == "":
        return "skip:empty"
    return "skip:nontext"


def classify_face_empty_slot(
    entry: Mapping[str, object], ctx: Mapping[str, object] | None = None
) -> Tuple[str, str | None]:
    """`face` 组空槽条目（特例）。

    空槽**直接建 `todo`、不调用 `dispatchable`**，但建条目前仍须独立执行
    保护集 / 边框 / 固定槽 / `auto_skip` / `overrides` 五项判定，命中即改置
    `kept` / `skipped` 并写 `why`（`protect:border` / `exempt:<键名>` /
    `protect:ident` / `debug:*`）；全部通过则 `why = face:empty-slot`。
    """
    context = dict(ctx or {})
    path = context.get("path")
    if path is None:
        path = str(entry.get("field_path") or "")
    text = str(entry.get("original") or "")

    if entry.get("translation") is not None:
        return "translated", None

    override = _lookup_override(
        entry,
        context.get("overrides") or {},
        key_str=context.get("stable_key"),  # type: ignore[arg-type]
        pattern_key=context.get("pattern_key"),  # type: ignore[arg-type]
        hit_no=context.get("hit_no"),  # type: ignore[arg-type]
    )
    if override is not None:
        status, why = (
            ("kept", "override:KEEP") if override["flag"] == "KEEP" else ("skipped", "override:SKIP")
        )
    elif protect(text):
        status, why = "kept", "protect:ident"
    elif is_decoration(text):
        status, why = "kept", "protect:border"
    elif is_fixed_slot(text):
        status, why = "skipped", fixed_slot_why(text)
    else:
        code = auto_skip(text, str(path))
        if code is not None:
            status, why = "skipped", code
        else:
            status, why = "todo", "face:empty-slot"
    validate_why(why)
    return status, why
