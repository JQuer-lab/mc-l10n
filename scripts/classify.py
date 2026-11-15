"""唯一「该不该翻」判据（规格 A.6 / A.7 + 4.4 的 `WHY_CODES`）。

职责边界（3.4）：

* `classify()` 是**唯一**的「该不该翻」判据实现；`detect` / `packs` / `validate`
  都不得另写一套。
* `WHY_CODES` 是 4.4 的**封闭枚举**；写 `Entry.why` 前必须过 `validate_why()`，
  枚举外的原因码一律抛错（0.6 变更控制）。
* `load_overrides()` 只读 `overrides.tsv`，**永不改写**该文件（4.7 / 8.6）；
  文件不存在或显式空文件均视为空，不阻断首次 `scan`。
* 判定优先级（4.4 / A.6 / A.7）：人工 override → 保护集 → `scope_exempt` →
  `scope:vanilla`（D30 原版闸门）→ `exempt` → 边框 → 选择器耦合 → **编码载荷**
  （I-03a `is_blob`）→ **纯 `translate` 组件**（I-03d）→ 固定槽 →
  `idle_shape()` 的 (a) 档（键位确认的内部 ID / `LastOutput` / 形状；2026-11-11
  用户裁决后缩写品牌档废除）→ `auto_skip` →
  `dispatchable`。
* `is_face_entry()` 的组类型判据在 `entries` 模块（唯一实现），本模块只使用它。

`overrides.tsv` 对齐方式（4.7 / 8.6 / D17）：第一列为 `stable_key` 的**序列化文本**，
即 `entries.stable_key_str(entries.stable_key(entry))`
（`json.dumps(..., ensure_ascii=False, sort_keys=True, separators=(',',':'))` 单行串），
与 `entries.json` 顶层 `stable_keys` 映射里的值是同一个串；第三列 `ref` 必须与当前
条目一致才算命中。`scan` 侧应把已算好的串经 `ctx["stable_key"]` 传入，避免重算。
两处键与 `entries` 模块同源，不得另造一套格式。

自测：`python scripts/classify.py`，全过打印 `PASS classify` 并以 0 退出。
"""

from __future__ import annotations

import base64
import binascii
import os
import pathlib
import re
import sys
from typing import Dict, List, Mapping, Tuple

import cmdkit
import entries
import registry

#: A.7 `looks_text` 的 CJK 判据区间（U+4E00–U+9FFF，逐字照 A.7）。
_CJK_A7 = re.compile(r"[\u4e00-\u9fff]")

#: A.6 `auto_skip` 的标识符形状。
_IDENT = r"^(?:[a-z][a-z0-9_]*|[A-Z]?[a-z][A-Za-z0-9_]*[A-Z][A-Za-z0-9_]*)$"

#: A.6 `keep_shape`：西文人名缩写与网址。
#: B0：末词必须**含小写字母**。真姓氏有大小写（`Blacklite` / `Scrivener` / `Tolkien`），
#: 而对话选项标签是全大写（`A. JOIN` / `B. DECLINE` / `A. CAN'T`）。不加此约束时
#: `[A-Z]\.\s*` 吃掉 `A. `、`[A-Za-z][\w'\-]*` 吃掉 `JOIN` ⇒ 107 条 option 里 80 条
#: 被误判 `kept / shape`、一条都没翻（真图实测：`_NAME_ABBR` 命中 80 条，0 条真人名）。
_NAME_ABBR = r"^(?=.*[a-z])(?:[A-Z]\.\s*)+[A-Za-z][\w\'\-]*$"
_URL = r"[a-z]+://"

#: B6：**裸域名**（无协议）。要求末段是 2+ 字母 TLD，且整串无空格 / 无标点空白，
#: 避免把普通英文句子里的句号当成域名（`e.g.` 这种由 `_NAME_ABBR` 之外的分支处理）。
_BARE_DOMAIN = r"^[A-Za-z0-9][A-Za-z0-9\-]*(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}$"

#: A.7 `_ID_WORDS` 全集（逐项照抄，不得增删）。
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

#: A.7 `looks_text` 的标识符形状（纯小写 / 数字 / 下划线 / 点 / 连字符 / 斜杠 / 冒号）。
_IDENT_LIKE = re.compile(r"[a-z0-9_.\-/:]+")
#: A.7 末段：含 2 个以上连续 ASCII 字母才算文本。
_LETTERS2 = re.compile(r"[A-Za-z]{2,}")
#: I-04②：点分隔缩写（`R.I.P` / `U.S.A` / `R.I.P.`）。每个字母单独成段 ⇒ `_LETTERS2`
#: 的「2 个连续字母」永远不命中，会掉进 `skip:nontext`。它不是任何形式的标识符
#:（标识符不会逐字母加点、再逐字母大写），故**任何键位**都判文本。
#: 计划给的正则 `^[A-Z]\.(?:[A-Z]\.)+$` 只覆盖带尾点的 `R.I.P.`，真图两例都无尾点，
#: 这里放宽成 `\.?` 结尾。
_DOTTED_ABBR = re.compile(r"[A-Z](?:\.[A-Z])+\.?")
#: A.7 扩充（B3 / D42）：非拉丁字母表（希腊 / 西里尔）。中文由 `_CJK_A7` 先行拦截，
#: 这里只收「有字母表、需要翻译」的文字；不要写成「任意非 ASCII」—— 那会把
#: 全角标点、制表符、私用区符号一起判成文本。依据是真图 31 条纯俄文串被漏翻。
_LETTERS_OTHER = re.compile(r"[\u0370-\u03FF\u0400-\u04FF]{2,}")

#: 保护集：`name=` 形态（选择器 / 参数）与 `Name:""` 形态（机制标识符）。
_PROTECT_NAME_EQ = re.compile(r"(?<![A-Za-z0-9_])name\s*=")
_PROTECT_NAME_EMPTY = re.compile(r'Name\s*:\s*""')
#: 非 ASCII 标记名（如 `餀`）：1–2 个 CJK 字符且不含 ASCII，按形状保护。
_MARK_NAME = re.compile(r"^[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]{1,2}$")

#: 装饰边框：纯符号行（`----====----` / `====` / `| | |`）。
_DECORATION = re.compile(r"^[\s\-=_~+|/*\\<>:.#·•●◆■□▣※]+$")
_DECORATION_MARK = set("-=_~+|/*\\<>")

#: 固定槽：运行时查询 / 翻译键 / 作者已写好的中文（4.3 #4）。
_QUERY = re.compile(r'\{\s*"(?:score|selector|nbt|keybind)"\s*:')
_CJK_ANY = re.compile(r"[\u2e80-\u9fff\uf900-\ufaff]")

#: 书页里的命令（WorldEdit `//set` / 原版 `/give`）：翻成中文就把命令废了。
#: 只认「斜杠 + 字母」，`//////////` 这种分隔线不匹配。
_COMMAND_PAGE = re.compile(r"^//?[A-Za-z]")

#: 4.4 的 `why` 封闭枚举；`exempt:<键名>` 由 `registry.EXEMPT_KEYS` 派生。
#: D18 只增补 `skip:empty` / `skip:nontext` / `protect:border` 三个码，
#: **不设** `protect:fixed`（固定槽复用 `exempt:<键名>` / `protect:ident`，会重复）。
WHY_CODES: frozenset = frozenset(
    {
        "face:empty-slot",
        "scope:level-dat",
        "scope:vanilla",
        "skip:empty",
        "skip:nontext",
        # B3 / I-03：`obfuscated:1` 的乱码装饰段（翻掉会毁效果）—— 只在组件 compound
        # 的读侧判（`detect._is_obfuscated()`），不进 `classify()` 的全局链。
        "skip:obfuscated",
        # D45：成书页里存的是命令（WorldEdit `//set …` / 原版 `/give …`）。翻成中文
        # 命令就废了 —— 这类页是地图作者的**搭建说明**，必须原样留在英文/命令形态。
        "skip:command",
        # I-05：目标语言（`zh_cn`）里**已经有非空译文**，且与源英文不同 ⇒ 这条不该重翻。
        # 与 `packs.plan_lang` 的 `skipped_existing` 同义，但判据在 scan 阶段就要生效
        #（等到 write 才跳，check 与报告仍把它算成待翻，`--only` 也会白跑一遍）。
        "target:exists",
        # B6 / I-03b：`Objectives[i].DisplayName` 既没被 `scoreboard objectives setdisplay`
        # 引用、全图也没有 `objectives list` ⇒ 玩家在游戏里根本看不到这个名字，翻了也没人
        # 看得见（真图 15 条里 14 条属此类）。判据在 `scan` 里做（要看全图并集），
        # `classify()` 的全局链不含它 —— 单条文本判不出可见性。
        "scoreboard:unreferenced",
        # B7 / I-06：`validate` 把「同原文多种译法」收敛到基准译文后留下的痕迹。
        # 状态仍是 `accepted`（不是失败态），只为可追溯（R38：不虚报覆盖）。
        "consistency:normalized",
        "protect:border",
        "override:KEEP",
        "override:SKIP",
        "shape",
        # B2 / I-07：`DisplayName` 与内部 `Name` 逐字相同（作者没给自造标题）⇒ 内部 ID。
        # 只在 `scoreboard.dat` 的辅助键位置生效，**不进** `classify()` 的全局链
        #（全局「全大写 + 下划线 ⇒ ID」会把玩家可见的 `ISKERSIDE_EXPELLED` 保护成英文）。
        "shape:id",
        # P1-D：该名字被命令选择器按名引用（`@e[name=Guide]` / `@e[nbt={CustomName:…}]`）。
        # 翻了会让红石 / 交易 / `clear` / `kill` 全部落空 ⇒ 保原样。
        "coupled",
        "protect:ident",
        "debug:head-id",
        "debug:camera-entity",
        "debug:objective-ident",
        # T02：`LastOutput` 键位（R8 明列不得翻）。与 `scope:level-dat` / `scope:vanilla`
        # 同属「键位豁免」，故沿用 `scope:` 前缀，状态为 `skipped`。
        "scope:lastoutput",
        # T02：空转写回的 `why`（译文与原文逐字相同、源文件零字节变更）。
        # 语义是「这条写回没有改变任何字节」，不是失败原因，故不进五类失败态。
        "NOOP_SAME_BYTES",
        "V1",
        "V2",
        "V3",
        "V4",
        # T02：译文与原文逐字相同（空转）。`idle_shape` 判 (b) 拒收 / (c) 待人工。
        "V5",
        # H1_LINE 是**旧产物兼容码**（T01 之前 `syntax_bad` 只有这一个原因码）。
        # T01 起按「原行基线差分」分三档（见 `apply._rebuild_lines`）：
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

#: 4.4：失败态 / 跳过态 / 保护态**不得**留空 `why`（`unsupported` 不在此列：
#: 4.4 的原因码表未给该状态发码，其理由由 `unsupported` 清单本身承载）。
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
        raise ClassifyError(f"原因码 {code!r} 不在 WHY_CODES 封闭枚举内（4.4）")
    return code


def set_status(entry: dict, status: str, why: str | None) -> None:
    """把判定结果写回 `Entry`；先校验状态与原因码。"""
    if status not in entries.STATUSES:
        raise ClassifyError(f"状态 {status!r} 不在 4.4 枚举内")
    validate_why(why)
    entry["status"] = status
    entry["why"] = why


# --------------------------------------------------------------------------
# 判据
# --------------------------------------------------------------------------


def _spaced_letters(text: str) -> bool:
    """A.7 `spaced_letters`：≥2 个 token，每个 token 长度 1 且为字母。"""
    tokens = text.split()
    if len(tokens) < 2:
        return False
    return all(len(token) == 1 and token.isalpha() for token in tokens)


def looks_text(text: str, display: bool = False) -> bool:
    """A.7 `looks_text` 精确规则（逐字照伪代码，不得自行放宽）。

    D42 显式放宽了「拉丁」这一条：A.7 原文写「逐字照伪代码」，但真图有 31 条纯俄文串
    （`Учёный Медведь` / `Научный Труд` / `Ультра супер крутой меч 220`）被判
    `skip:nontext` 永远进不了翻译队列。故末段从「只认 `[A-Za-z]{2,}`」扩成
    「ASCII 字母**或**希腊 / 西里尔字母」，其余判据（CJK 拦截、`spaced_letters`、
    标识符形状、`_ID_WORDS`）一个字未动。

    I-04 另加 `display` 与两处形态修正（只动「该不该翻」的召回，不放宽保护集）：

    * `display=True`（告示牌 / 成书 / 物品名 / 文本展示实体 / 语言键位）：跳过
      `len<3` 这一条 —— 这些位置是玩家**逐字阅读**的短文本，`to` / `of` / `in`
      是真英文而非标识符。`_ID_WORDS`、CJK 拦截与标识符的**其它**特征（数字 / 点 /
      下划线 / 连字符 / 冒号）一律不动，`my_ident` 在显示位仍不是文本。
    * `_DOTTED_ABBR` 与「先剥尾部标点再判标识符」对**所有**键位生效（`anymore...`
      剥成 `anymore` 后不再命中「含点 ⇒ 标识符」）。

    反过来收紧的地方一条没有：`minecraft:villager` / `12345` / `true` 在原键位仍不是文本。
    """
    s = (text or "").strip()
    if len(s) < 2:
        return False
    if _CJK_A7.search(s):
        return False
    if _spaced_letters(s):
        return True
    if _DOTTED_ABBR.fullmatch(s):
        return True
    # I-04③：尾部标点（`anymore...` / `wait...`）不该把整串变成标识符形状；只剥尾部，
    # 中间的 `-` / `:` / `.` 照旧算标识符特征。
    probe = s.rstrip(".-_:")
    if _IDENT_LIKE.fullmatch(probe):
        # I-04① 只放宽「短词」这一条：显示位上的 `to` / `of` / `in` 是正文。标识符的
        # 其它特征（数字 / 点 / 下划线 / 连字符 / 斜杠 / 冒号）**照旧**拦 —— 放宽它们
        # 会让告示牌上的 `my_ident` / `minecraft:villager` 一起进翻译队列，白花 token。
        if probe in _ID_WORDS or (len(probe) < 3 and not display) or re.search(r"[0-9_.\-/:]", probe):
            return False
    return _LETTERS2.search(s) is not None or _LETTERS_OTHER.search(s) is not None


#: I-04①：玩家**逐字阅读**的显示位载体。`command` / `nbt_text` / `json` / `text` 不算 ——
#: 命令与通用 NBT 文本里 `name=` / 参数值与正文混排，放宽 `len<3` 会把标识符一起放进来。
DISPLAY_CARRIERS: frozenset = frozenset({"sign", "book", "name", "text_display"})


#: I-03a：base64 载荷的形状（单 token，≥32 字符）。真图命中的是盔甲架
#: `properties[{name:"textures", value:"eyJ0ZXh0dXJlcyI6…"}]` 里的皮肤值。
#: `looks_text` 对它必然为真（一串连续字母），不拦就会以「英文句子」身份进翻译队列，
#: 模型原样抄回、V5 判空转，白花 token 又污染报告。
_B64_TOKEN = re.compile(r"[A-Za-z0-9+/=_-]{32,}")


def is_blob(text: str) -> bool:
    """I-03a：这段文本是不是**编码载荷**（base64 串），而不是给人看的文本。

    判据刻意做窄，三条同时成立才算：

    1. 单 token（无空白）且 ≥32 字符 —— 短 base64（`dGVzdA==`）可能真是文本；
    2. 能按标准 / URL-safe 字母表解出**可打印**字节（不含控制字符）；
    3. 解出的内容像结构化数据 —— 以 `{` / `[` 开头，或含 `://`。

    第 3 条是关键：只判「能解 base64」会把大量普通长单词误杀（英文单词本身常是合法
    base64，解出来全是乱码字节；乱码过不了「可打印」这一关，但 `Data` 这类短串能过）。
    真图的皮肤值解出 `{"textures":{"SKIN":{"url":"http://textures.minecraft.net/…"}}}`，
    三条全中。

    `audit.judge()` 与本模块 `dispatchable()` 共用本函数（I8：判据只有一份），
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
    if any(byte < 0x20 and byte not in (0x09, 0x0A, 0x0D) or byte >= 0x7F for byte in raw):
        return False
    return raw.lstrip()[:1] in (b"{", b"[") or b"://" in raw


#: I-03e：非拉丁字母表（希腊 / 西里尔 / 假名 / 谚文）。与 `_LETTERS_OTHER` 的区别只在
#: 覆盖面 —— 后者的适用面是 `looks_text`（判「像不像文本」），这里还要回答「源语言
#: 是不是非英文」，日文 / 韩文地图同样会出现。
_LETTERS_NONLATIN = re.compile(
    r"[\u0370-\u03ff\u0400-\u04ff\u3040-\u30ff\uac00-\ud7af\u1100-\u11ff]{2,}"
)


def is_non_english_source(text: str) -> bool:
    """I-03e：这段原文是不是**非英文源语言**（西里尔 / 希腊 / 假名 / 谚文）。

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
    """I-04：该条是否落在「玩家直接看到的一小块显示位」（`looks_text` 放宽的适用域）。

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
    """A.6 `auto_skip`：四条 100% 确定的形状，返回原因码。"""
    s = (text or "").strip()
    p = path or ""
    if s.startswith("Custom Head ID:"):
        return "debug:head-id"
    if s in ("Camera", "Globe") and ("custom_name" in p or "Command" in p):
        return "debug:camera-entity"
    if p.endswith("DisplayName") and "Objectives" in p and re.fullmatch(_IDENT, s):
        return "debug:objective-ident"
    # D45 ④ 成书页里的命令。两条判据必须**同时**成立，缺一条都会误杀：
    # 1. 只看文本形状不够 —— 告示牌上写 `/spawn` 是给玩家看的提示，那条必须翻，
    #    所以还要钉住「路径是成书页」；
    # 2. 只判 `startswith("/")` 也不够 —— 书页里的 `//////////` 是分隔线不是命令，
    #    所以要求斜杠后面紧跟字母。
    if _COMMAND_PAGE.match(s) and ".pages[" in p and (
        "written_book_content" in p or "writable_book_content" in p
    ):
        return "skip:command"
    return None


#: P1-D：`coupled_names` 只对这个键名生效 —— 玩家名字体名与物品名**不受**选择器耦合约束。
#: 选择器 `nbt={CustomName:…}` 匹配的是实体的 `CustomName`；`item_name` / `custom_name`
#: 是物品组件，命令按名匹配实体时读不到它们。
_COUPLED_KEYS: tuple = ("CustomName", "minecraft:custom_name")

#: P1-D：把 `a.b[0].c` 拆成路径段（`["a", "b", "0", "c"]`）。
#:
#: 为什么要按段匹配、而不是 `"CustomName" in path` 的子串匹配：26.3 的 `CustomName`
#: 与物品组件名几乎总是**组件 compound 形态**，字面在子层 ——
#: `Entities[3].CustomName.text` / `Entities[1].Item.components.minecraft:custom_name.text`。
#: 后者的小写 + 命名空间前缀形态里**根本没有** `CustomName` 这个子串，子串判据一律漏判
#: （与 P1-C 的 `line_width` 同型：判据写在祖先层，取值点在后代层）。
#: 按段匹配后，`CustomName` / `minecraft:custom_name` 作为**任一路径段**出现即认，
#: 而 `Items[0].item_name` 这类不在名单里的键仍然不会被保护。
_PATH_SEGMENT = re.compile(r"[.\[\]]+")


def _is_coupled(entry: Mapping[str, object], context: Mapping[str, object]) -> bool:
    """P1-D：该条是否是「被选择器按名引用的实体名」。

    判据是**集合成员**而不是形态：`detect` 扫全图时把每行选择器里被引用的名字交上来
    （`cmdkit.selector_coupled_names()`），这里只做 `original ∈ 集合` 的判定。
    路径里须有 `_COUPLED_KEYS` 中的**任一段** —— 否则全图任何一条文本只要与某个实体名
    同字就会被一起冻结，那是过度保护（真图 `A. JOIN` 这类对话标签就会撞名）。

    段的判定而不是子串判定：组件形态的字面在 `CustomName.text` /
    `minecraft:custom_name.text`，叶名是 `text`；只判叶名会漏掉真图最常见的那批。
    """
    names = context.get("coupled_names")
    if not names:
        return False
    path = str(context.get("path") or entry.get("field_path") or "")
    if not any(segment in _COUPLED_KEYS for segment in _PATH_SEGMENT.split(path)):
        return False
    return str(entry.get("original") or "") in names  # type: ignore[operator]


#: P2-A：**内部 ID 键位**的路径后缀。只有落在这几处的字符串才可能被判「内部标识符」。
#:
#: 为什么必须先钉键位、再判形态：真图里 `ISKERSIDE_EXPELLED`（uid `02ccfcdb671eef9e`，
#: `block_entities[16].Command`）是**玩家可见的标题**，形态上完全符合「全大写下划线」。
#: 只按形态判会把这类真标题永久保护成英文 —— 那是比漏翻更糟的「静默漏翻」。
#: 钉在内部 ID 键位上以后，`Command` / `talk.*` / `text.*` / `custom_name` 这些位置
#: 一律走不到本判据，标题照常翻。
_INTERNAL_ID_SUFFIXES: tuple = (
    "CriteriaName",  # `Objectives[i].CriteriaName`（计分判据，内部 ID）
    "Recipes",  # 村民交易配方键
)
#: T02 A①：锁的**组件名**键位（`block_entities[i].lock.components.minecraft:custom_name`）。
#: 真图 800 条引号 ID 全在这里（issue 13 的实测），它是数据标识符而非玩家可见文案。
_LOCK_COMPONENT_SLOT = "lock.components.minecraft:custom_name"
#: `Name` 单独处理：只有这三个父结构里的 `Name` 是内部 ID（队伍 / 目标 / 分数持有者）。
_INTERNAL_NAME_PARENTS: tuple = ("Teams[", "Objectives[", "PlayerScores[")
#: 全大写 + 下划线形态：至少一个下划线、长度 ≥ 6、不含空格（P2-A 二次确认）。
_UPPER_ID = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")
#: snake_case 形态：至少一个下划线、长度 ≥ 6、全小写。
_LOWER_ID = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$")
#: T02：lowerCamel（`genericTimer`）/ UpperCamel（`LockedCantOpenJustForDecoYesYes`）。
#: 两者都要求**至少一次大小写切换**，因此 `gate` / `Magnus` 这种单词不会被误判成 ID；
#: UpperCamel 还要求第一个词根含小写字母 —— 否则 `KILLALLMONSTERS` 这种「有意的全大写
#: 标题」会被当成驼峰（P2-A 用例明令它必须不算内部 ID）。
_LOWER_CAMEL = re.compile(r"^[a-z][a-z0-9]*(?:[A-Z][a-z0-9]*)+$")
_UPPER_CAMEL = re.compile(r"^[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]*)+$")
#: T02：**带引号**的内部 ID（`"okimnotgonnamakethesamejoke..."`）。引号是数据标识符的
#: 强证据 —— 玩家可见文案的原文不会自带一对引号；真图 800 条全部落在
#: `lock.components.minecraft:custom_name` 上（见 T02 A①）。
_QUOTED_ID = re.compile(r'^"[A-Za-z0-9_]{8,}"$')
#: T02：锁组件键位上的**宽松引号串**。真图除 800 条严格形态外还有 8 条引号串内含
#: 撇号（`…"you're dumb…"…`），`_QUOTED_ID` 吃不下 —— 但它们仍在
#: `lock.components.minecraft:custom_name` 上，那是**锁的组件名**，整串引起来本身就是
#: 数据形态，故在「键位命中」的前提下放宽内部字符集。只在此键位生效，别处不认。
_QUOTED_LOOSE = re.compile(r'^"[^"\n]{8,}"$')
#: 判这些形态时要求的最短长度（短串如 `a_b` 更可能是人话缩写）。
_INTERNAL_ID_MIN_LEN = 6


def _is_internal_id_slot(path: str) -> bool:
    """P2-A / T02：该路径是否落在「内部 ID 键位」上（判据只此一份）。

    T02 A① 把 `lock.components.minecraft:custom_name` 加进键位表：真图 800 条引号 ID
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
    """P2-A / T02：该串是否是**键位 + 形态双重确认**的内部标识符。

    两道都要过：

    * **键位**：路径落在 `_is_internal_id_slot()`（计分判据 / 队伍与目标名 / 分数持有者 /
      T02 新增的 `lock.components.minecraft:custom_name`）；
    * **形态**：全大写下划线（`KILL_ALL_MONSTERS`）、snake_case（`kill_all_monsters`），
      或 T02 新增的 lowerCamel（`genericTimer`）/ UpperCamel（`LockedCantOpen…`）/
      带引号 ID（`"…"`）；前两种至少一个下划线、长度 ≥ 6、不含空格。

    不满足键位的一律 `False` —— 这是「不保护 `ISKERSIDE_EXPELLED`」的唯一保障。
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


#: I-03c：成书模板的**占位词**。`written_book_content` 的 `pages` 里写着 `Book Title`
#: / `Book Author` 时，玩家看到的是这本书自己的书名与作者（由 `title` / `author` 字段
#: 渲染），占位词本身不显示 —— 翻了只会把「空位」变成正文。小写精确匹配，不做形态推断。
_BOOK_PLACEHOLDER = frozenset({"book title", "book author"})


def keep_shape(text: str) -> bool:
    """A.6 `keep_shape`（G3）：西文人名缩写与网址本来就该是英文。

    B6 补一条**裸域名**（`YouTube.com` / `example.net`）：A.6 原文只写「网址」，
    既有正则是 `[a-z]+://`（只看带协议的），于是告示牌上写个裸域名会被当成要翻的
    英文句子。判据刻意做窄 —— 无空格 + 末段是 2+ 字母的 TLD —— 不碰 `26.3` 这类
    数字、也不碰 `J. R. R. Tolkien`（那档由 `_NAME_ABBR` 负责）。

    I-03c 补**成书占位词**（`Book Title` / `Book Author`）：见 `_BOOK_PLACEHOLDER`。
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


def visible_english(text: str, min_words: int = 2) -> bool:
    """B6 / I-18：这段文字是不是「玩家能看见、且显然还没翻」的英文。

    判据只有两条，刻意做得又窄又硬（宽了会淹掉真缺陷，而白名单是人工兜底的口）：

    * **不含 CJK** —— 含汉字就不再是「残留英文」；
    * **≥ `min_words` 个 ASCII 单词**（`[A-Za-z]{2,}`）—— 单个词一律放过：专名
      （`Iskerside`）、缩写（`CXXIV`）、单个英文词是既有判据里最难自动裁决的一档，
      交给人工；这类噪音在真图里占绝大多数。

    残留审计（`audit.py`）与 `overrides.tsv` 的 SKIP 风险提示共用本函数（I8：同一口径
    只写一份，否则两处迟早对不上）。
    """
    s = (text or "").strip()
    if not s:
        return False
    if _CJK_ANY.search(s):
        return False
    return len(re.findall(r"[A-Za-z]{2,}", s)) >= int(min_words)


def protect(text: str, path: str = "") -> bool:
    """保护集（A.6）：`name=` / `Name:""` 形态的机制标识符与非 ASCII 标记名。"""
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
    """装饰边框槽（4.3 #4）：形如 `----====----` / `====` / `| | |` 的纯符号行。"""
    s = text or ""
    if not s.strip():
        return False
    if not _DECORATION.fullmatch(s):
        return False
    return any(char in _DECORATION_MARK for char in s)


def is_fixed_slot(text: str) -> bool:
    """固定槽（4.3 #4）：翻译键、运行时查询、作者已写好的中文。"""
    s = (text or "").strip()
    if not s:
        return False
    if s.startswith("translate:"):
        return True
    if _QUERY.search(s):
        return True
    return _CJK_ANY.search(s) is not None


def fixed_slot_why(text: str) -> str:
    """固定槽的原因码（A.6 / D18）：不新造 `protect:fixed`，按类别复用例举值。

    * 翻译键 ⇒ `exempt:translate`（A.6 `exempt` 键）
    * 运行时查询（`{"score":…}` 等）⇒ `exempt:runtime_query`（A.6 `exempt` 键）
    * 作者已写好的中文 ⇒ `skip:nontext`（A.7：含 CJK 时 `looks_text` 为假）
    """
    s = (text or "").strip()
    if s.startswith("translate:"):
        return registry.EXEMPT_KEYS["translate"]["why"]
    if _QUERY.search(s):
        return registry.EXEMPT_KEYS["runtime_query"]["why"]
    return "skip:nontext"


# --------------------------------------------------------------------------
# T02：空转分层（issue 13）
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

#: `LastOutput` 键位（R8 明列不得翻）：真图 129 条驼峰全在
#: `LastOutput.extra[].with[].with[].text`。判据是**键位**而不是形态 —— R8 说的是
#: 「这个键不该翻」，与文本长什么样无关。
_LASTOUTPUT_KEY = "LastOutput"

#: T02：(a)④ R43「2–5 字母全大写缩写/品牌保留」**已于 2026-11-11 经用户裁决废除** ——
#: 用户选择「全部该翻」：`EMU`×9 / `TNT`×1 / `EPA`×2 一并落 (b)（全大写规则）或 (c)。
#: 判据本体（原 `_BRAND_ABBR = ^[A-Z]{2,5}$`）随之删除；若后续出现误翻，
#: 走 `overrides.tsv` 人工固定（既有机制，不需判据兜底）。
#: (b)① 方括号 UI 文案（`[CLICK HERE]` / `[RESET TO START]`）：真图 383 条。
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
    """T02：把「译文==原文」的空转条目按形状分三档 —— **唯一入口**。

    返回 `(verdict, why)`，`verdict ∈ {IDLE_KEPT, IDLE_REJECT, IDLE_PENDING}`：

    * **(a) `kept`** —— 合法保留（本来就该是英文）。三类：
      ① 内部 ID（**键位 + 形态双重确认**，形态集含 `_LOWER_CAMEL` / `_UPPER_CAMEL` /
      `_QUOTED_ID` / `_QUOTED_LOOSE`，键位表见 `_is_internal_id_slot()`）；
      ② `LastOutput` 键位（`loc.type == "nbt_path"`，R8）；③ 纯符号 / 无词 /
      `keep_shape`（人名缩写签名、URL）/ 固定槽（`translate:` / 运行时查询 / 已有中文）。
    * **(b) `reject`** —— 该翻未翻：方括号 UI、全大写短语（含 2–5 字母缩写，
      2026-11-11 用户裁决「全部该翻」）、单 / 双词人名。
    * **(c) `idle_pending`** —— 其余（有 ASCII 词、无 CJK、不命中 (a)(b)）⇒ 待人工裁决。
      **含无键位的驼峰 / 引号串**（2026-11-11 用户裁决：形态豁免限键位 ——
      驼峰 / 引号只有落在机制键位上才保留，无键位同形状串落 (c)）。

    **顺序铁律：先 (a) 再 (b)**。R41（不得仅告警）与 R43（保留类）会打架 ——
    键位命中的串（如 800 条引号 ID）既是「全大写/形态相近」又是保留类，必须先判 (a)；
    反过来先判 (b) 就会把内部 ID 判成「该翻未翻」，进而让 V5 把一批**合法保留**的条目拒收。
    （(a)④ 缩写品牌档废除后，`EMU` 这类 2–5 字母串按裁决落 (b)——它是文案不是 ID。）

    `loc_type`：R8 键位豁免**必须** `loc.type == "nbt_path"`（施工单与验收口径都是
    「键位 + 载体」双确认）。三个生产调用点（`classify()` / `validate._v5()` /
    `report._idle_tiers()`）都传真实 `entry.loc.type`；只有独立探针的纯形状模式才
    允许不传 —— 不传时该条规则**不命中**（宁漏勿滥：把非 NBT 载体整键跳过才是事故）。
    这是施工单签名 `idle_shape(text, path)` 的向后兼容扩展。
    """
    value = (text or "").strip()
    raw = text or ""
    if not value:
        # 空原文（空槽）没有「翻没翻」可言：沿用 A.7 的既有归因 —— 空串 `skip:empty`，
        # 纯空白 `skip:nontext`（与 `_failure_why()` 同一口径）。
        return IDLE_KEPT, ("skip:empty" if raw == "" else "skip:nontext")

    # ---- (a) 合法保留 ----------------------------------------------------
    # ② 键位规则排在形态判据之前：`LastOutput` 下的驼峰（真图 129 条）既符合「内部 ID 形态」
    # 又符合「R8 键位豁免」，两条都落 (a)，但归因必须精确到键位 —— 报告与计数按 `why` 分列，
    # 记成 `shape:id` 就看不出「这批是 R8 说不得翻的」。
    if _LASTOUTPUT_KEY in (path or "") and loc_type == "nbt_path":
        return IDLE_KEPT, "scope:lastoutput"
    if internal_id_shape(value, path):
        return IDLE_KEPT, "shape:id"
    # 2026-11-11 用户裁决（形态豁免限键位）：**不再**给 quoted / lowerCamel / upperCamel
    # 提供无键位的「形态独立豁免」。原来这里有一个裸形态块，把无键位同形状串也保下来 ——
    # 现在收紧为「键位 + 形态双重确认」（即 `internal_id_shape()` 一道）：真图 800 条引号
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
        # I-04②：点分隔缩写逐字母成段，`_ASCII_WORD`（2 连续字母）永远不命中。不补这条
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


#: D30：只有拿到原版对照的两种扩展名才进闸门。`.properties` 是 1.13 前的旧格式，
#: 与现行 `en_us.json` / `en_us.lang` 不同源，**不套闸门**（规格 8.5 / A.6 边界 ③）。
VANILLA_GATE_EXTENSIONS = frozenset({"json", "lang"})


def vanilla_skip(entry: Mapping[str, object], vanilla: object | None = None) -> bool:
    """D30 原版闸门：该语言键的英文值与原版快照逐字节相同、且原版 `zh` 可用 ⇒ 跳过。

    比较本体**只在 `snapshot.Snapshot.is_vanilla_key`**（I8：同键同值唯有一份实现），
    本函数只负责两件事：判「这条是不是该进闸门的语言键」（D30 边界 ③），以及在没有
    词库时一律**不跳过** —— 包类没有游戏版本串时档位判不出，A.8 明令不得猜档。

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
    """A.7 `dispatchable`：一条文本成为 `todo` 当且仅当五条全部成立。

    第 3 条（不是编码载荷）是 I-03a 补的：`looks_text` 对 base64 串必然为真，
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
    # 3 不是编码载荷（I-03a）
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
    （4.5 行身份只由 `detect` 现算）；`scan` 侧更推荐直接把算好的串经
    `ctx["stable_key"]` 传进来，避免重复计算。
    """
    return entries.stable_key_str(
        entries.stable_key(entry, pattern_key=pattern_key, hit_no=hit_no)
    )


def load_overrides(path: str | pathlib.Path | None) -> Dict[str, dict]:
    """读 `overrides.tsv`（三列 `stable_key<TAB>标记<TAB>ref`）。

    **文件不存在或显式空文件均返回空 dict，不报错**（4.7 / 5.5 #6）。
    标记非 `KEEP` / `SKIP`、列数不是 3 ⇒ `ClassifyError` 并带行号。
    本函数只读，永不改写该文件。
    """
    if path is None:
        return {}
    target = pathlib.Path(path)
    if not target.exists():
        return {}
    text = target.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    result: Dict[str, dict] = {}
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        columns = line.split("\t")
        if len(columns) != 3:
            raise ClassifyError(
                f"overrides.tsv 第 {lineno} 行必须是 3 列（stable_key<TAB>标记<TAB>ref），"
                f"实际 {len(columns)} 列"
            )
        key, flag, ref = columns
        if flag not in ("KEEP", "SKIP"):
            raise ClassifyError(
                f"overrides.tsv 第 {lineno} 行的标记 {flag!r} 非法，只能是 KEEP / SKIP"
            )
        result[key] = {"flag": flag, "ref": ref, "line": lineno}
    return result


def _lookup_override(
    entry: Mapping[str, object],
    overrides: Mapping[str, dict],
    key_str: str | None = None,
    pattern_key: str | None = None,
    hit_no: int | None = None,
) -> dict | None:
    """按 `stable_key` 文本查人工决定；`ref` 不匹配置为未命中（5.5 #6 由 check 报坏行）。

    `key_str` 优先（`scan` 已算好）；否则按 `pattern_key` / `hit_no` 现算。
    表为空时直接返回 `None`，不触发 `stable_key()` 的行身份缺参异常。
    """
    if not overrides:
        return None
    resolved = key_str if key_str is not None else overrides_key(entry, pattern_key, hit_no)
    record = overrides.get(resolved)
    if record is None:
        return None
    if record.get("ref") != entry.get("ref"):
        return None
    return record


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------


def classify(
    entry: Mapping[str, object], ctx: Mapping[str, object] | None = None
) -> Tuple[str, str | None]:
    """判定单条 `Entry`，返回 `(status, why)`。

    正常路径 `status ∈ {todo, kept, skipped}`；两条短路分支例外：
    已有 `translation` ⇒ `("translated", None)`（D19 的搬运前形态），
    已是终态（`kept` / `skipped` / `unsupported`）⇒ 原样返回，不重复归因。

    **失败分支一律写 `why`，不得返回 `None`**（D18 / A.7）：空串 ⇒ `skip:empty`；
    纯空白或 `looks_text` 为假 ⇒ `skip:nontext`；装饰边框 ⇒ `protect:border`；
    固定槽 ⇒ `exempt:<键名>` / `skip:nontext`。

    `ctx` 由调用方（`detect`）注入，可选键：

    * `overrides`：`load_overrides()` 的结果
    * `stable_key`：该条已算好的稳定键序列化串（`overrides.tsv` 查表用，**优先**）
    * `pattern_key` / `hit_no`：`line_key` / `cmd_*` 入口stable_key 的行身份上下文
    * `exempt`：命中的 `exempt` 键名（如 `"playsound"` / `"translate"`）
    * `scope_exempt`：该条是否属 `scope_exempt`（`level.dat` 范围外字段）
    * `vanilla`：官方词库（`snapshot.Snapshot`）；给定时对资源包语言键执行 D30 原版闸门
    * `path`：`auto_skip` 用的路径串（缺省取 `entry.field_path`）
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
    elif protect(text, str(path)):
        status, why = "kept", "protect:ident"
    elif context.get("scope_exempt"):
        status, why = "skipped", registry.SCOPE_EXEMPT_KEYS["level.dat"]["why"]
    elif vanilla_skip(entry, context.get("vanilla")):
        # D30：原版闸门优先于 `dispatchable`，但**低于**上面的人工决定与保护集。
        # 这类条目仍建正式 Entry（I9 可查），不写译文、不发请求，游戏回落官方中文。
        status, why = "skipped", "scope:vanilla"
    elif context.get("exempt"):
        exempt_key = str(context["exempt"])
        if exempt_key not in registry.EXEMPT_KEYS:
            raise ClassifyError(f"{exempt_key!r} 未在 registry.EXEMPT_KEYS 登记（A.6）")
        status, why = "skipped", registry.EXEMPT_KEYS[exempt_key]["why"]
    elif is_decoration(text):
        # D18：装饰边框槽在 keep_shape / auto_skip 之前判定
        status, why = "kept", "protect:border"
    elif _is_coupled(entry, context):
        # P1-D：被选择器按名引用的实体名。位置排在人工决定 / 保护集 / 原版闸门之后、
        # 形态判定之前 —— 它是**硬约束**（翻了功能就断），必须压过 keep_shape / auto_skip
        # 那些「大概率的启发式」，但不得压过作者的人工 override。
        status, why = "kept", "coupled"
    elif is_blob(text):
        # I-03a：base64 载荷（皮肤 `properties.value`）。走 `skip:nontext` —— 它确实
        # 不是待翻文本，不新造原因码（4.4 封闭枚举）。
        status, why = "skipped", "skip:nontext"
    elif cmdkit.is_translate_only_component(text):
        # I-03d：**纯** `translate` 组件（`{"italic":false,"translate":"tool.x"}`）。
        # 可见文本由语言文件决定，改它没有意义；不挡就会送翻、被原样抄回、判 V5 空转。
        status, why = "skipped", registry.EXEMPT_KEYS["translate"]["why"]
    elif is_fixed_slot(text):
        status, why = "skipped", fixed_slot_why(text)
    elif (idle := idle_shape(text, str(path), _loc_type_of(entry)))[0] == IDLE_KEPT:
        # P2-A / T02：合法保留。`idle_shape()` 是空转三档的**唯一入口**，这里只消费它的
        # (a) 档 —— (b)/(c) 档照常往下走 `auto_skip` / `dispatchable`（它们本来就该翻）。
        #
        # **结构保证（R7/R8）**：(a) 档在 classify 阶段就变 `kept`，永远到不了 V5 ⇒
        # 800 条引号 ID + 129 条驼峰不可能被「空转判据」误杀。
        # `scope:lastoutput` 例外：它是键位豁免，按既有 `scope:*` 口径落 `skipped`。
        # `skip:*` / `exempt:*` / `scope:*` 三个前缀同理 —— 沿用 4.4 对「跳过」的分档，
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
    """A.7 失败归因（D18 MUST）：空串 ⇒ `skip:empty`；其余 ⇒ `skip:nontext`。"""
    if text == "":
        return "skip:empty"
    return "skip:nontext"


def classify_face_empty_slot(
    entry: Mapping[str, object], ctx: Mapping[str, object] | None = None
) -> Tuple[str, str | None]:
    """`face` 组空槽条目（4.3 D11 #1 / A.7 特例）。

    空槽**直接建 `todo`、不调用 `dispatchable`**，但建条目前仍须独立执行
    保护集 / 边框 / 固定槽 / `auto_skip` / `overrides` 五项判定，命中即改置
    `kept` / `skipped` 并写 `why`（D18：`protect:border` / `exempt:<键名>` /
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
    elif protect(text, str(path)):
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


# --------------------------------------------------------------------------
# 自测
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


_SIGN_LOC = {"type": "nbt_path", "carrier": "sign"}
_NAME_LOC = {"type": "nbt_path", "carrier": "name"}


def _sign_entry(slot: int, text: str, **extra: object) -> dict:
    field_path = f"block_entities[0].front_text.messages[{slot}]"
    payload = {
        "uid": entries.make_uid(
            "w/r.0.0.mca", [0, 0, [10, 64, 10], "front_text", slot], slot
        ),
        "group_id": entries.make_group_id(
            "face",
            source_file="w/r.0.0.mca",
            chunk=[0, 0],
            block_pos=[10, 64, 10],
            side="front_text",
        ),
        "slot": slot,
        "source_file": "w/r.0.0.mca",
        "chunk": [0, 0],
        "block_pos": [10, 64, 10],
        "field_path": field_path,
        "loc": _SIGN_LOC,
        "original": text,
        "parts": [text],
        "hints": {"segments": 1, "width": "sign_line", "terms": [], "context": ""},
        "status": "todo",
    }
    payload.update(extra)
    return entries.new_entry(**payload)


def _lang_entry(key: str, text: str, **extra: object) -> dict:
    payload = {
        "uid": entries.make_uid("assets/en_us.json", ["assets/en_us.json", key, 0], 0),
        "group_id": entries.make_group_id(
            "single", source_file="assets/en_us.json", stable_key=["assets/en_us.json", key, 0], slot=0
        ),
        "slot": 0,
        "source_file": "assets/en_us.json",
        "field_path": key,
        "loc": {"type": "lang_key", "carrier": "name"},
        "original": text,
        "parts": [text],
        "hints": {"segments": 1, "width": "none", "terms": [], "context": ""},
        "status": "todo",
    }
    payload.update(extra)
    return entries.new_entry(**payload)


@_case
def case_looks_text_rules() -> None:
    assert looks_text("Hello brave adventurer") is True, "正常英文句子应为文本"
    assert looks_text("A F T E R M A T H") is True, "spaced_letters 应为文本"
    assert looks_text("你好世界") is False, "含 CJK 不得为文本"
    assert looks_text("a") is False, "单字符不得为文本"
    assert looks_text("true") is False, "_ID_WORDS 内的词不得为文本"
    assert looks_text("north") is False, "_ID_WORDS 内的方向词不得为文本"
    # A.7 伪代码原文是 `len(s) < 3`（不是 `<= 3`），故 3 字符纯小写串落回末段判定为文本。
    # TODO(spec-gap)：任务书把 `abc` 列为 False，与 A.7 的 `len < 3` 冲突；
    # 此处**逐字照 A.7**（施工依据唯一），差异已上报，等裁是否改为 `<= 3`。
    assert looks_text("abc") is True, "A.7 原文 len<3 不含 3 字符，abc 应落回末段判为文本"
    assert looks_text("ab") is False, "2 字符纯小写串应因 len<3 被判 False"
    assert looks_text("my_ident") is False, "含下划线的小写串不得为文本"
    assert looks_text("item.minecraft.stick") is False, "含点号的键不得为文本"
    assert looks_text("Magic Wand") is True, "多词专名应为文本"
    assert looks_text("MyItem") is True, "驼峰名应为文本（大写字母开头）"


@_case
def case_i04_display_slot_short_text() -> None:
    """I-04：显示位上的短词 / 点缩写 / 尾部省略号都必须可翻，原键位一个字不放宽。"""
    # ① 2 字母虚词：告示牌是玩家逐字读的正文，命令键位仍是标识符
    assert looks_text("to") is False, "原键位：2 字母纯小写仍按标识符拦（A.7 不变）"
    assert looks_text("to", display=True) is True, "显示位：to 是正文"
    board = _sign_entry(1, "to")
    assert classify(board) == ("todo", None), f"告示牌上的 to 必须可翻: {classify(board)}"
    command = _sign_entry(
        1,
        "to",
        field_path="block_entities[0].Command",
        loc={"type": "cmd_component", "carrier": "command"},
    )
    assert classify(command) == ("skipped", "skip:nontext"), (
        f"命令键位上的同一串仍是标识符: {classify(command)}"
    )

    # ② 点分隔缩写：两个以上「大写字母 + 点」段，逐字母不成词，只可能是显示文本
    for abbr in ("R.I.P", "U.S.A", "R.I.P.", "U.S.A."):
        assert looks_text(abbr) is True, f"点分隔缩写 {abbr!r} 必须判文本"
    assert looks_text("R.I.P") and not keep_shape("R.I.P"), "缩写不该被 keep_shape 抢走"
    assert classify(_sign_entry(2, "R.I.P")) == ("todo", None), "R.I.P 告示牌必须可翻"

    # ③ 尾部省略号：剥掉尾部标点后不再命中「含点 ⇒ 标识符」
    for prose_tail in ("anymore...", "wait...", "Hold on..."):
        assert looks_text(prose_tail) is True, f"{prose_tail!r} 必须判文本"
    assert classify(_sign_entry(3, "anymore...")) == ("todo", None), "尾部省略号必须可翻"

    # ④ 收紧面一条没动：标识符 / 纯数字 / 下划线 / 中间点号仍然不是文本
    for ident in ("minecraft:villager", "item.minecraft.stick", "a_b_c", "12345", "500"):
        assert looks_text(ident) is False, f"{ident!r} 仍须按标识符拦"
        assert looks_text(ident, display=True) is False, (
            f"{ident!r} 在显示位也不是正文（display 只跳过 len<3，标识符的其它特征照旧）"
        )

    # ⑤ is_display_slot 的适用域：显示位载体 + lang_key 算，命令载体不算
    assert is_display_slot(board) is True, "告示牌 face 是显示位"
    assert is_display_slot(command) is False, "command 载体不是显示位"
    lang = _lang_entry("menu.to", "to")
    assert is_display_slot(lang) is True, "语言键位一律算显示位"
    assert classify(lang) == ("todo", None), f"语言键位上的 to 必须可翻: {classify(lang)}"


@_case
def case_a7_nonlatin_scripts_are_text() -> None:
    """A.7 扩充（B3 / D42）：希腊 / 西里尔字母必须判文本，中文与标识符仍拦。

    真图 31 条纯俄文串（村民 `CustomName` / 物品名）被判 `skip:nontext`，
    永远进不了翻译队列 —— 载体分布 `entities/r.-1.-1.mca` 19 条、
    `entities/r.0.-1.mca` 19 条、`entities/r.-1.0.mca` 2 条（去重 31 条）。
    """
    assert looks_text("Учёный Медведь") is True, "西里尔多词（含空格）必须为文本"
    assert looks_text("Учёный Жёлтыш") is True, "西里尔多词必须为文本"
    assert looks_text("Научный труд") is True, "西里尔多词必须为文本"
    assert looks_text("Ультра супер крутой меч 220") is True, "西里尔 + 数字混排必须为文本"
    assert looks_text("ΥΛΗ") is True, "希腊大写（3 字母）必须为文本"
    assert looks_text("科学家") is False, "CJK 仍由 `_CJK_A7` 先行拦截"
    assert looks_text("minecraft:villager") is False, "标识符仍拦"
    assert looks_text("12345") is False, "纯数字仍拦"
    assert looks_text("AA") is True, (
        "**故意留 True**：两个 ASCII 字母仍属文本，`AA`/`II` 这类乱码由 I-03 的 "
        "`obfuscated` 判据拦（`skip:obfuscated`），不在这里按长度猜"
    )
    # `_spaced_letters()` 对西里尔的行为：空格分词的每个 token 都 >1 字符 ⇒ False，
    # 真正命中的是末段的 `_LETTERS_OTHER`。这条钉住「不是靠 spaced_letters 蒙过的」。
    assert _spaced_letters("Учёный Медведь") is False, "西里尔不是逐字符间隔写法"
    assert _spaced_letters("А Б В") is True, "逐字符间隔写法对任何字母表都成立"
    # 端到端：村民 `CustomName` 走 classify 必须是 todo，不得再落 skip:nontext
    name = _sign_entry(
        0,
        "Учёный Медведь",
        field_path="block_entities[0].CustomName",
        loc={"type": "nbt_path", "carrier": "name"},
        hints={"segments": 1, "width": "name", "terms": [], "context": ""},
    )
    assert classify(name) == ("todo", None), f"西里尔村民名必须可翻: {classify(name)}"


@_case
def case_i03a_base64_blob_is_not_text() -> None:
    """I-03a：base64 载荷（盔甲架 `properties.value`）不得进翻译队列。

    真图形态：`{properties:[{name:"textures",value:"eyJ0ZXh0dXJlcyI6…"}]}`，解出
    `{"textures":{"SKIN":{"url":"http://textures.minecraft.net/texture/…"}}}`。
    """
    skin = (
        "eyJ0ZXh0dXJlcyI6eyJTS0lOIjp7InVybCI6Imh0dHA6Ly90ZXh0dXJlcy5taW5lY3JhZnQubmV0"
        "L3RleHR1cmUvYWJjZGVmIn19fQ=="
    )
    assert is_blob(skin) is True, "真图皮肤值必须判载荷"
    # 三条判据缺一不可：普通长单词 / 句子 / 短 base64 都不算
    assert is_blob("Supercalifragilisticexpialidocious") is False, "长单词不是载荷"
    assert is_blob("This is a normal English sentence") is False, "带空白不是单 token"
    assert is_blob("dGVzdA==") is False, "短串不是载荷（<32）"
    assert is_blob("eyJhIjoxfQ==") is False, "短 JSON 载荷也 <32，按文本走"
    # 端到端：scan 侧跳过、`why` 复用 `skip:nontext`（不新增原因码）
    blob_entry = {
        "original": skin,
        "field_path": "block_entities[0].nbt.Properties.value",
        "status": "todo",
    }
    assert dispatchable(blob_entry) is False, "载荷不可派发"
    assert classify(blob_entry) == ("skipped", "skip:nontext"), (
        f"载荷必须 skipped / skip:nontext: {classify(blob_entry)}"
    )


@_case
def case_i03c_book_placeholder_kept() -> None:
    """I-03c：成书模板占位词 `Book Title` / `Book Author` 判 kept / shape。

    玩家看到的是这本书自己的书名与作者（`title` / `author` 字段），占位词本身不显示。
    判据是**小写精确匹配**，不做形态推断 —— 别的书名不能被它带走。
    """
    assert keep_shape("Book Title") is True, "占位词书名应判 kept"
    assert keep_shape("book title") is True, "大小写不敏感"
    assert keep_shape("Book Author") is True, "占位词作者应判 kept"
    assert keep_shape("Book Shelf") is False, "普通书名不得被占位词规则带走"
    assert keep_shape("Title") is False, "单词不带 Book 前缀不算占位词"


@_case
def case_i03d_translate_only_component_skipped() -> None:
    """I-03d：**纯** `translate` 组件跳过（可见文本由语言文件决定）。

    混写形态（`translate` + `with:[{"text":…}]`）不在此拦：那种参数里确实有要翻的串。
    """
    assert cmdkit.is_translate_only_component('{"italic":false,"translate":"tool.x"}') is True
    assert cmdkit.is_translate_only_component('{"translate":"book.page"}') is True
    assert (
        cmdkit.is_translate_only_component('{"translate":"tool.x","with":[{"text":"A"}]}') is False
    ), "带 text 参数的不算纯 translate"
    assert cmdkit.is_translate_only_component('{"text":"Fishing Net"}') is False
    assert cmdkit.is_translate_only_component("plain text") is False
    entry = {
        "original": '{"italic":false,"translate":"tool.x"}',
        "field_path": "block_entities[0].Command",
        "status": "todo",
    }
    assert classify(entry) == ("skipped", "exempt:translate"), (
        f"纯 translate 组件必须 skipped / exempt:translate: {classify(entry)}"
    )


@_case
def case_i03e_non_english_source() -> None:
    """I-03e：非英文源语言判定（数字判据放宽的适用域，见 `validate._v4`）。"""
    assert is_non_english_source("Успей до 1400!") is True, "西里尔源"
    assert is_non_english_source("ΥΛΗ") is True, "希腊源"
    assert is_non_english_source("まにあえ") is True, "假名源"
    assert is_non_english_source("서두르세요") is True, "谚文源"
    assert is_non_english_source("Hurry to 1400!") is False, "英文源"
    assert is_non_english_source("Успей hurry до 1400!") is False, "中英混排不给豁免"
    assert is_non_english_source("赶在 1400 前") is False, "汉字源（已是中文）"
    assert is_non_english_source("Успей 1400 до") is True, "数字与西里尔混排仍是非英文源"


@_case
def case_keep_shape_rules() -> None:
    assert keep_shape("B. B. Blacklite") is True, "西文人名缩写应判 kept"
    assert keep_shape("A. Scrivener") is True, "单个缩写名应判 kept"
    assert keep_shape("https://example.com") is True, "网址应判 kept"
    assert keep_shape("HTTP://EXAMPLE.COM") is True, "网址判定忽略大小写"
    # B6：裸域名（无协议）同样是「网址」，不该被当成要翻的英文句子
    assert keep_shape("YouTube.com") is True, "裸域名应判 kept"
    assert keep_shape("26.3") is False, "版本号不是域名"
    assert keep_shape("Welcome to example.com") is False, "带空格的句子不按域名放行"
    assert keep_shape("Deaths") is False, "标题式单词不受形状保护（A.6）"
    assert keep_shape("Welcome to") is False, "普通英文不受形状保护"
    # B0：对话选项标签是全大写，末词无小写字母 ⇒ 必须可翻（否则 80 条 option 全被误判 kept）
    assert keep_shape("A. JOIN") is False, "全大写选项标签 A. JOIN 必须可翻（B0）"
    assert keep_shape("A. CAN'T") is False, "全大写选项标签 A. CAN'T 必须可翻（B0）"
    assert keep_shape("A. BASALTIUS") is False, "全大写专名标签 A. BASALTIUS 必须可翻（B0）"
    assert keep_shape("E. FREEDOM") is False, "全大写选项标签 E. FREEDOM 必须可翻（B0）"
    # B0 的另一半：真姓氏有大小写，一个都不能误杀
    assert keep_shape("J. R. R. Tolkien") is True, "多重缩写 + 真姓氏仍须 kept（B0 不得误杀）"
    assert keep_shape("B. O'Neil") is True, "带撇号的姓氏仍须 kept（B0 不得误杀）"
    face = _sign_entry(0, "B. B. Blacklite")
    assert classify(face) == ("kept", "shape"), "keep_shape 命中应置 kept / shape"


@_case
def case_classify_todo_paths() -> None:
    assert classify(_sign_entry(0, "Deaths")) == ("todo", None), "Deaths 属标题式，应可翻"
    assert classify(_sign_entry(0, "Welcome to")) == ("todo", None), "Welcome to 应可翻"
    assert classify(_sign_entry(0, "The gate is sealed")) == ("todo", None), "普通句子应可翻"


@_case
def case_auto_skip_rules() -> None:
    assert auto_skip("Custom Head ID: 3", "x") == "debug:head-id", "Custom Head ID 应自动跳过"
    assert auto_skip("Camera", "block_entities[0].custom_name") == "debug:camera-entity", (
        "Camera + custom_name 应自动跳过"
    )
    assert auto_skip("Globe", "block_entities[0].Command") == "debug:camera-entity", (
        "Globe + Command 应自动跳过"
    )
    assert auto_skip("Camera", "block_entities[0].text") is None, "无路径依据时不得自动跳过"
    assert auto_skip("some_ident_withCaps", "scoreboard.Objectives.DisplayName") == (
        "debug:objective-ident"
    ), "标识符形状的 DisplayName 应自动跳过"
    assert auto_skip("Deaths", "scoreboard.Objectives.DisplayName") is None, (
        "标题式 Deaths 不属自动跳过（A.6）"
    )
    entry = _sign_entry(0, "Custom Head ID: 3")
    assert classify(entry) == ("skipped", "debug:head-id"), "classify 应写入 auto_skip 原因码"


@_case
def case_command_book_page_skipped() -> None:
    """D45：成书页里的命令必须跳过，但不能误杀告示牌上的斜杠提示与分隔线。"""
    writable = "block_entities[0].Items[0].components.minecraft:writable_book_content.pages[0]"
    written = "block_entities[3].Items[0].components.minecraft:written_book_content.pages[3]"

    assert auto_skip("//set stone", writable) == "skip:command", (
        "WorldEdit 风格的 //set 落在书写书页上应跳过"
    )
    assert auto_skip("/give @p stone", written) == "skip:command", (
        "原版 /give 落在成书页上应跳过"
    )

    # 同样的文本放在告示牌上 ⇒ 是给玩家看的提示，必须照翻
    sign_path = "block_entities[0].front_text.messages[0]"
    assert auto_skip("//set stone", sign_path) is None, (
        "告示牌上的斜杠提示不得被当成命令跳过"
    )
    sign_entry = _sign_entry(0, "//set stone")
    assert dispatchable(sign_entry) is True, "告示牌提示仍须可派发"

    # 书页里的分隔线不是命令
    assert auto_skip("//////////", writable) is None, "书页分隔线不得被当成命令跳过"


@_case
def case_ident_shape() -> None:
    assert re.fullmatch(_IDENT, "some_ident_withCaps") is not None, "标识符形状应命中 _IDENT"
    assert re.fullmatch(_IDENT, "plain_lower") is not None, "全小写标识符应命中"
    assert re.fullmatch(_IDENT, "Deaths") is None, "标题式不是标识符形状"
    assert re.fullmatch(_IDENT, "Hello World") is None, "含空格不是标识符形状"


@_case
def case_protect_set() -> None:
    assert protect("execute if entity @e[name=Bob]") is True, "name= 形态应受保护"
    assert protect('{Name:""}') is True, 'Name:"" 形态应受保护'
    assert protect("餀") is True, "非 ASCII 标记名按形状保护"
    assert protect("Hello there") is False, "普通英文不受保护"
    kept = _sign_entry(0, "execute if entity @e[name=Bob]")
    assert classify(kept) == ("kept", "protect:ident"), "保护集应置 kept / protect:ident"


@_case
def case_overrides_priority() -> None:
    entry = _lang_entry("item.example.name", "Magic Wand")
    overrides = {overrides_key(entry): {"flag": "KEEP", "ref": "Magic Wand", "line": 1}}
    assert classify(entry, {"overrides": overrides}) == ("kept", "override:KEEP"), (
        "人工 KEEP 必须优先于自动判定"
    )
    skipped = {overrides_key(entry): {"flag": "SKIP", "ref": "Magic Wand", "line": 2}}
    assert classify(entry, {"overrides": skipped}) == ("skipped", "override:SKIP"), (
        "人工 SKIP 必须优先于自动判定"
    )
    stale = {overrides_key(entry): {"flag": "SKIP", "ref": "其它原文", "line": 3}}
    assert classify(entry, {"overrides": stale}) == ("todo", None), (
        "ref 不匹配时不得命中（由 check 报坏行）"
    )


@_case
def case_scope_and_exempt() -> None:
    entry = _lang_entry("Data.GameRules.doDaylightCycle", "true")
    assert classify(entry, {"scope_exempt": True}) == ("skipped", "scope:level-dat"), (
        "scope_exempt 必须优先于 dispatchable"
    )
    sound = _lang_entry("block.example.break", "Block breaks")
    assert classify(sound, {"exempt": "playsound"}) == ("skipped", "exempt:playsound"), (
        "exempt 键应置 skipped 并写 exempt:<键名>"
    )
    try:
        classify(sound, {"exempt": "not_registered"})
    except ClassifyError:
        pass
    else:
        raise AssertionError("未登记的 exempt 键必须抛 ClassifyError")


@_case
def case_dispatchable_need() -> None:
    plain = _sign_entry(0, "Open the gate")
    assert dispatchable(plain) is True, "普通条目应可派发"
    translated = _sign_entry(0, "Open the gate", translation=["开门"], status="translated")
    assert dispatchable(translated) is False, "已有译文不得再派发"
    manually = _sign_entry(0, "Open the gate", status="kept", why="shape")
    assert dispatchable(manually) is False, "人工 skip / keep 不得再派发"
    empty = _sign_entry(0, "")
    assert dispatchable(empty) is False, "空文本不得派发"
    ident = _sign_entry(0, "my_ident")
    assert dispatchable(ident) is False, "不像文本不得派发"
    head = _sign_entry(0, "Custom Head ID: 7")
    assert dispatchable(head) is False, "auto_skip 命中不得派发"


@_case
def case_face_empty_slot() -> None:
    empty = _sign_entry(1, "")
    assert classify_face_empty_slot(empty) == ("todo", "face:empty-slot"), (
        "空槽必须直接建 todo 并写 face:empty-slot"
    )
    decoration = _sign_entry(0, "----====----")
    assert classify_face_empty_slot(decoration) == ("kept", "protect:border"), (
        "装饰边框必须 kept + protect:border（D18）"
    )
    chinese = _sign_entry(2, "作者已写好的中文")
    assert classify_face_empty_slot(chinese) == ("skipped", "skip:nontext"), (
        "作者已写好的中文属固定槽，按 A.7 归因为 skip:nontext"
    )
    query = _sign_entry(2, '{"score":{"name":"@s"}}')
    assert classify_face_empty_slot(query) == ("skipped", "exempt:runtime_query"), (
        "运行时查询属固定槽，归因为 exempt:runtime_query"
    )
    override = {overrides_key(empty): {"flag": "SKIP", "ref": "", "line": 1}}
    assert classify_face_empty_slot(empty, {"overrides": override}) == ("skipped", "override:SKIP"), (
        "空槽的人工决定优先于 face:empty-slot"
    )
    head = _sign_entry(3, "Custom Head ID: 9")
    assert classify_face_empty_slot(head) == ("skipped", "debug:head-id"), (
        "空槽也要独立执行 auto_skip"
    )


@_case
def case_failure_attribution() -> None:
    """D18 / A.7：`dispatchable` 为假时必须写 why，不得留空。"""
    assert classify(_sign_entry(0, "")) == ("skipped", "skip:empty"), "空串 ⇒ skip:empty"
    assert classify(_sign_entry(0, "   ")) == ("skipped", "skip:nontext"), (
        "纯空白 ⇒ skip:nontext（空串才算 skip:empty）"
    )
    assert classify(_sign_entry(0, "true")) == ("skipped", "skip:nontext"), (
        "_ID_WORDS 命中 ⇒ skip:nontext"
    )
    assert classify(_sign_entry(0, "§a")) == ("skipped", "skip:nontext"), (
        "非文本形状 ⇒ skip:nontext"
    )
    assert classify(_sign_entry(0, "作者原有中文")) == ("skipped", "skip:nontext"), (
        "原文含 CJK ⇒ skip:nontext"
    )
    assert classify(_sign_entry(0, "----====----")) == ("kept", "protect:border"), (
        "装饰边框 ⇒ kept + protect:border（判在 keep_shape / auto_skip 之前）"
    )
    assert classify(_sign_entry(0, "translate:item.example.name")) == (
        "skipped",
        "exempt:translate",
    ), "翻译键属固定槽 ⇒ exempt:translate"
    assert classify(_sign_entry(0, '{"score":{"name":"@s"}}')) == (
        "skipped",
        "exempt:runtime_query",
    ), "运行时查询属固定槽 ⇒ exempt:runtime_query"
    assert classify(_sign_entry(0, "Welcome to")) == ("todo", None), (
        "正常英文仍是 todo 且 why = None"
    )
    for text in ("", "   ", "true", "§a", "----====----"):
        status, why = classify(_sign_entry(0, text))
        assert why is not None or status == "todo", (
            f"{text!r} 的失败 / 保护态不得留空 why，实际 {status!r} / {why!r}"
        )


@_case
def case_decoration_before_keep_shape() -> None:
    """D18：边框判定必须在 `keep_shape` 与 `auto_skip` 之前。"""
    border = "===================="
    assert is_decoration(border) is True, "纯等号行必须是边框"
    assert keep_shape(border) is False, "边框本身不命中 keep_shape（对照）"
    assert classify(_sign_entry(0, border)) == ("kept", "protect:border"), (
        "长边框行必须归因为 protect:border"
    )
    pipe = "| | |"
    assert is_decoration(pipe) is True, "竖线空格行必须是边框"
    assert classify(_sign_entry(1, pipe)) == ("kept", "protect:border"), (
        "竖线边框行必须归因为 protect:border"
    )
    assert protect("餀") is True, "对照：非 ASCII 标记名走保护集而非边框"
    assert classify_face_empty_slot(_sign_entry(2, "餀")) == (
        "kept",
        "protect:ident",
    ), "保护集优先于固定槽 / 边框"


@_case
def case_no_none_why_anymore() -> None:
    """D18：`classify` / `classify_face_empty_slot` 在跳过态 / 保护态不得返回 None。"""
    samples = ["", "   ", "my_ident", "true", "§a", "作者原有中文", "----====----", "餀"]
    for text in samples:
        entry = _sign_entry(0, text)
        status, why = classify(entry)
        if status in ("kept", "skipped"):
            assert why is not None, f"classify({text!r}) 返回 {status} 却 why=None"
        status, why = classify_face_empty_slot(entry)
        if status in ("kept", "skipped"):
            assert why is not None, f"classify_face_empty_slot({text!r}) 返回 {status} 却 why=None"
    translated = _sign_entry(0, "Open the gate", translation=["开门"], status="translated")
    assert classify(translated) == ("translated", None), (
        "已有译文短路为 translated（4.4 允许 why = null）"
    )


@_case
def case_decoration_and_fixed_slot() -> None:
    assert is_decoration("----====----") is True, "混合符号行应为边框"
    assert is_decoration("====") is True, "等号行应为边框"
    assert is_decoration("| | |") is True, "竖线空格行应为边框"
    assert is_decoration("Hello") is False, "普通文本不是边框"
    assert is_decoration("") is False, "空串不是边框"
    assert is_fixed_slot("translate:item.example") is True, "翻译键属固定槽"
    assert is_fixed_slot('{"score":{"name":"@s"}}') is True, "运行时查询属固定槽"
    assert is_fixed_slot("作者原有中文") is True, "原有中文属固定槽"
    assert is_fixed_slot("Plain English") is False, "普通英文不是固定槽"


@_case
def case_load_overrides() -> None:
    import tempfile

    assert load_overrides(None) == {}, "None 路径应返回空"
    with tempfile.TemporaryDirectory() as tmpdir:
        base = pathlib.Path(tmpdir)
        missing = base / "overrides.tsv"
        assert load_overrides(missing) == {}, "文件不存在必须返回空 dict，不报错"
        empty = base / "empty.tsv"
        empty.write_text("", encoding="utf-8")
        assert load_overrides(empty) == {}, "显式空文件必须返回空 dict"
        entry = _lang_entry("item.example.name", "B. B. Blacklite")
        key = overrides_key(entry)
        good = base / "good.tsv"
        good.write_text(f"{key}\tKEEP\tB. B. Blacklite\n", encoding="utf-8")
        parsed = load_overrides(good)
        assert parsed[key] == {"flag": "KEEP", "ref": "B. B. Blacklite", "line": 1}, (
            f"三列解析错误: {parsed}"
        )
        bad_flag = base / "bad_flag.tsv"
        bad_flag.write_text(f"{key}\tKEEEP\tB. B. Blacklite\n", encoding="utf-8")
        try:
            load_overrides(bad_flag)
        except ClassifyError as exc:
            assert "第 1 行" in str(exc), f"坏标记报错必须带行号: {exc}"
        else:
            raise AssertionError("坏标记必须抛 ClassifyError")
        bad_cols = base / "bad_cols.tsv"
        bad_cols.write_text(f"{key}\tKEEP\n", encoding="utf-8")
        try:
            load_overrides(bad_cols)
        except ClassifyError as exc:
            assert "第 1 行" in str(exc), f"列数错误报错必须带行号: {exc}"
        else:
            raise AssertionError("列数不是 3 必须抛 ClassifyError")


@_case
def case_why_codes_closed() -> None:
    required = {
        "face:empty-slot",
        "scope:level-dat",
        # D18 只增补这三个
        "skip:empty",
        "skip:nontext",
        "protect:border",
        # B3 / I-03：`obfuscated:1` 乱码装饰段
        "skip:obfuscated",
        "override:KEEP",
        "override:SKIP",
        "shape",
        "shape:id",
        # P1-D：被选择器按名引用（`@e[name=…]` / `@e[nbt={CustomName:…}]`）
        "coupled",
        "protect:ident",
        "debug:head-id",
        "debug:camera-entity",
        "debug:objective-ident",
        # T02：`LastOutput` 键位 + 空转三档的两个原因码
        "scope:lastoutput",
        "NOOP_SAME_BYTES",
        "V5",
        "V1",
        "V2",
        "V3",
        "V4",
        "H1_LINE",
        # T01 的三档细分（`apply._rebuild_lines` 的原行基线差分）
        "H1_LINE_BAD_TRANSLATION",
        "H1_LINE_UNLOCALIZED",
        "H1_CHECKER_MISJUDGE",
        "SCHEMA",
        "NBT_LEN",
        "CHUNK_SECTORS",
        "translate:api",
        "translate:circuit",
        "translate:placeholder",
        "translate:shape",
        "translate:truncated",
        "version:mc-band",
        "region:compression",
        "ref:changed",
    }
    assert required <= WHY_CODES, f"WHY_CODES 缺少: {sorted(required - WHY_CODES)}"
    for key, record in registry.EXEMPT_KEYS.items():
        assert f"exempt:{key}" in WHY_CODES, f"exempt:{key} 必须在 WHY_CODES 内"
        assert record["why"] in WHY_CODES, "exempt 记录与 WHY_CODES 必须一致"
    assert "protect:fixed" not in WHY_CODES, "D18：不设 protect:fixed（与既有归因重复）"
    assert "RESP_SHAPE" not in WHY_CODES, "文件 / 规则级原因码不得混入 WHY_CODES（4.4）"
    validate_why(None)
    assert validate_why("skip:empty") == "skip:empty", "D18 新增码必须可写入 Entry.why"
    try:
        validate_why("made:up")
    except ClassifyError:
        pass
    else:
        raise AssertionError("枚举外原因码必须抛 ClassifyError")


@_case
def case_set_status_gate() -> None:
    entry = _lang_entry("item.example.name", "Magic Wand")
    set_status(entry, "kept", "shape")
    assert (entry["status"], entry["why"]) == ("kept", "shape"), "set_status 应写回状态与原因码"
    try:
        set_status(entry, "not_a_status", None)
    except ClassifyError:
        pass
    else:
        raise AssertionError("非法状态必须抛 ClassifyError")
    try:
        set_status(entry, "kept", "made:up")
    except ClassifyError:
        pass
    else:
        raise AssertionError("非法原因码必须抛 ClassifyError")


def _vanilla_lang_entry(key: str, text: str, extension: str = "json", **extra: object) -> dict:
    """语言键条目（`lang_key` + `D30` 需要的 `key` / `extension`）。"""
    return _lang_entry(
        key,
        text,
        loc={"type": "lang_key", "carrier": "name", "key": key, "extension": extension},
        **extra,
    )


def _fake_snapshot(table: Mapping[str, tuple]) -> object:
    """D30 判据替身：只实现 `is_vanilla_key`（`classify` 只依赖这一个方法）。"""

    class _Snap:
        def is_vanilla_key(self, key: str, en: str) -> bool:
            record = table.get(key)
            if record is None:
                return False
            vanilla_en, vanilla_zh = record
            return en == vanilla_en and bool(vanilla_zh.strip()) and vanilla_zh != vanilla_en

    return _Snap()


@_case
def case_author_modified_vanilla_key_translated() -> None:
    """D30 边界 ①：作者改过值的原版键**照常翻**（`todo`），不得被闸门吞掉。"""
    vanilla = _fake_snapshot({"item.minecraft.stick": ("Stick", "木棍")})
    modified = _vanilla_lang_entry("item.minecraft.stick", "Modified Stick")
    assert vanilla_skip(modified, vanilla) is False, "值与原版不同 ⇒ 不进闸门"
    assert classify(modified, {"vanilla": vanilla}) == ("todo", None), (
        "作者改过的原版键必须仍是 todo"
    )
    same = _vanilla_lang_entry("item.minecraft.stick", "Stick")
    assert vanilla_skip(same, vanilla) is True, "同键同值 ⇒ 进闸门"
    assert classify(same, {"vanilla": vanilla}) == ("skipped", "scope:vanilla"), (
        "同键同值 ⇒ skipped / scope:vanilla"
    )


@_case
def case_vanilla_zh_empty_not_skipped() -> None:
    """D30 边界 ②：原版 `zh` 为空 / 纯空白 / 等于英文 ⇒ **不跳过**（否则看到英文）。"""
    key = "block.example.empty"
    for chinese in ("", "   ", "Empty Block"):
        vanilla = _fake_snapshot({key: ("Empty Block", chinese)})
        entry = _vanilla_lang_entry(key, "Empty Block")
        assert vanilla_skip(entry, vanilla) is False, f"原版 zh={chinese!r} ⇒ 不得跳过"
        assert classify(entry, {"vanilla": vanilla})[0] != "skipped", (
            f"原版 zh={chinese!r} 时不得置 skipped"
        )
    usable = _fake_snapshot({key: ("Empty Block", "空方块")})
    entry = _vanilla_lang_entry(key, "Empty Block")
    assert classify(entry, {"vanilla": usable}) == ("skipped", "scope:vanilla"), (
        "对照组：原版 zh 可用时必须跳过"
    )


@_case
def case_lang_properties_no_vanilla_gate() -> None:
    """D30 边界 ③：`.properties` 是 1.13 前旧格式，**不套闸门**；`.lang` 套。"""
    key = "item.example.name"
    vanilla = _fake_snapshot({key: ("Magic Wand", "魔法棒")})
    props = _vanilla_lang_entry(key, "Magic Wand", extension="properties")
    assert vanilla_skip(props, vanilla) is False, "`.properties` 不得进闸门"
    assert classify(props, {"vanilla": vanilla}) == ("todo", None), (
        "`.properties` 的同键同值仍要翻（无原版对照）"
    )
    dot_lang = _vanilla_lang_entry(key, "Magic Wand", extension="lang")
    assert classify(dot_lang, {"vanilla": vanilla}) == ("skipped", "scope:vanilla"), (
        "`.lang` 与 `.json` 同源，要套闸门"
    )
    # 没给词库（包类无版本串 / 档位判不出）⇒ 一律不跳过，不猜档（A.8）
    assert vanilla_skip(dot_lang, None) is False, "无词库时不得凭空跳过"
    assert classify(dot_lang, {"vanilla": None}) == ("todo", None), "无词库时仍是 todo"


@_case
def case_vanilla_gate_priority() -> None:
    """D30 优先级：人工 override / 保护集 > `scope:vanilla` > `dispatchable`。"""
    key = "item.example.name"
    vanilla = _fake_snapshot({key: ("Magic Wand", "魔法棒")})
    entry = _vanilla_lang_entry(key, "Magic Wand")
    overrides = {overrides_key(entry): {"flag": "KEEP", "ref": "Magic Wand", "line": 1}}
    assert classify(entry, {"overrides": overrides, "vanilla": vanilla}) == (
        "kept",
        "override:KEEP",
    ), "人工 KEEP 必须压过原版闸门"
    skipped = {overrides_key(entry): {"flag": "SKIP", "ref": "Magic Wand", "line": 2}}
    assert classify(entry, {"overrides": skipped, "vanilla": vanilla}) == (
        "skipped",
        "override:SKIP",
    ), "人工 SKIP 必须压过原版闸门"
    # 非语言条目（存档里的一句英文）不受闸门影响，即便词库同键同值
    sign = _sign_entry(0, "Magic Wand")
    assert vanilla_skip(sign, vanilla) is False, "非 lang_key 条目一律不进闸门"


@_case
def case_vanilla_key_skipped() -> None:
    """D30 端到端：`block.minecraft.stone` 同键同值 ⇒ `skipped` + `scope:vanilla`、
    **零请求**，且生成的 `zh_cn.json` 里**不含**该键（回落官方中文）；作者改过的 `stick` 照常翻。
    """
    import io  # noqa: PLC0415 - 仅本用例需要
    import json as json_mod  # noqa: PLC0415
    import tempfile  # noqa: PLC0415
    import zipfile  # noqa: PLC0415

    import apply as apply_mod  # noqa: PLC0415 - 延迟导入，避免模块级循环依赖
    import entries as entries_mod  # noqa: PLC0415
    import glossary as glossary_mod  # noqa: PLC0415
    import scan as scan_mod  # noqa: PLC0415
    import translate as translate_mod  # noqa: PLC0415

    fx = _fixtures()
    requests: List[dict] = []

    def _transport(body: dict, timeout: float) -> dict:
        """记录请求体；逐条回「中 + 原文」（占位符原样，还原必过）。"""
        requests.append(body)
        groups = []
        for group in json_mod.loads(body["messages"][1]["content"])["groups"]:
            groups.append(
                {
                    "group_id": group["group_id"],
                    "items": [
                        {"uid": item["uid"], "parts": ["中" + item["parts"][0]]}
                        for item in group["items"]
                    ],
                }
            )
        content = json_mod.dumps({"groups": groups}, ensure_ascii=False)
        return {
            "choices": [
                {
                    "message": {"content": content},
                    "finish_reason": "stop",
                }
            ]
        }

    with tempfile.TemporaryDirectory() as tmpdir:
        pack = fx.make_resourcepack(pathlib.Path(tmpdir))
        work = str(pathlib.Path(tmpdir) / "work")
        scan_mod.run(str(pack), work=work, mcver="1.21.11")  # 词库档位只由 --mcver 定（A.8）
        out_dir = pathlib.Path(scan_mod.out_dir_for(str(pack), work))
        # T03a：0 行冻结表只在「没有候选」时合法 —— 本用例只关心 classify 的 vanilla
        # 闸门，所以把候选表一并置空，表示「本图没有专名要冻结」
        (out_dir / "glossary.tsv").write_text("", encoding="utf-8")
        glossary_mod.write_candidates(out_dir / "glossary.candidates.tsv", [])
        payload = entries_mod.load(out_dir / "entries.json")

        def _pick(key: str, extension: str) -> dict:
            for entry in payload["entries"]:
                loc = entry["loc"]
                if loc.get("type") == "lang_key" and loc.get("key") == key:
                    if loc.get("extension") == extension:
                        return entry
            raise AssertionError(f"夹具里应有 {key}（{extension}）")

        stone = _pick("block.minecraft.stone", "json")
        stick = _pick("item.minecraft.stick", "json")
        assert (stone["status"], stone["why"]) == ("skipped", "scope:vanilla"), (
            f"同键同值 ⇒ skipped / scope:vanilla，实际 {stone['status']} / {stone['why']!r}"
        )
        assert (stick["status"], stick["why"]) == ("todo", None), (
            f"作者改过值 ⇒ 必须 todo，实际 {stick['status']} / {stick['why']!r}"
        )

        import check as check_mod  # noqa: PLC0415 - 闸门要先放行

        check_mod.run(str(pack), work=work)
        translate_mod.run(str(pack), work=work, transport=_transport)
        import validate as validate_mod  # noqa: PLC0415

        validate_mod.run(str(pack), work=work)
        apply_mod.run(str(pack), work=work)

        sent = json_mod.dumps(requests, ensure_ascii=False)
        assert stone["uid"] not in sent, "被判原版的键**不得**出现在任何请求里（零请求）"
        # **D48 同轮去重**：同一段文字只会有一个 primary 进请求。本夹具里
        # `item.minecraft.stick` 在两个资源包各出现一次、原文完全相同 ⇒ 只有其中一个 uid
        # 会真的被发出去。所以这里钉「这段文字被送出去了」，不再钉「这个具体 uid 出现过」；
        # 「确实翻到并写回 zh_cn」由下面那条 `document.get(...) == "中Modified Stick"` 兜底
        # —— 那条才是本用例真正要证明的东西（它没被 `scope:vanilla` 误杀）。
        assert "Modified Stick" in sent, "作者改过的键必须进请求（对照）"

        with zipfile.ZipFile(pack) as archive:
            document = json_mod.loads(archive.read("mypack/assets/minecraft/lang/zh_cn.json"))
        assert "block.minecraft.stone" not in document, "不写译文 ⇒ 生成的 zh_cn 不得含该键"
        assert document.get("item.minecraft.stick") == "中Modified Stick", (
            f"作者改过的键必须写回译文，实际 {document.get('item.minecraft.stick')!r}"
        )

        import report as report_mod  # noqa: PLC0415

        verified = report_mod.run(str(pack), work=work)
        assert verified["counts"]["missing"] == 0, (
            f"原版跳过的键不算「该翻未翻」：{verified['counts']}"
        )


@_case
def case_p1d_coupled_names_kept() -> None:
    """P1-D：被选择器按名引用的 `CustomName` ⇒ `kept / coupled`；别的键位不受影响。"""

    def entry(text: str, path: str) -> dict:
        return {
            "uid": "0000000000000000",
            "group_id": "0000000000000000",
            "slot": 0,
            "source_file": "region/r.0.0.mca",
            "chunk": None,
            "block_pos": None,
            "field_path": path,
            "loc": {"type": "nbt_path", "carrier": "name"},
            "ref": text,
            "original": text,
            "original_component": None,
            "parts": [text],
            "translation": None,
            "hints": {"segments": 1, "width": "name", "terms": [], "context": ""},
            "conf": "high",
            "status": "todo",
            "why": None,
        }

    ctx = {"coupled_names": {"Guide"}}
    hit = entry("Guide", "Entities[0].CustomName")
    assert classify(hit, ctx) == ("kept", "coupled"), (
        f"被引用的 CustomName 必须 kept/coupled: {classify(hit, ctx)}"
    )
    # 不在集合里 ⇒ 照常翻（耦合是集合成员判定，不是形态判定）
    assert classify(entry("Stranger", "Entities[1].CustomName"), ctx) == ("todo", None)
    # 未给 coupled_names ⇒ 行为完全不变（老调用点不受影响）
    assert classify(hit, {}) == ("todo", None), "不给 coupled_names 时不得判 coupled"
    # 非 CustomName 键位：即使原文与引用名同字，也不得被冻结（避免过度保护）
    assert classify(entry("Guide", "Items[0].item_name"), ctx) == ("todo", None), (
        "item_name 不在 _COUPLED_KEYS 内，不得被耦合保护"
    )
    assert classify(entry("Guide", "lang:talk.iskerside.guide"), ctx) == ("todo", None), (
        "lang 键不得被耦合保护"
    )
    # 人工 override 优先于耦合（作者明确要求 SKIP 时不能被改成 kept）
    overridden = dict(hit)
    overridden["hints"] = dict(hit["hints"])
    assert classify(overridden, {"coupled_names": {"Guide"}, "overrides": {}}) == (
        "kept",
        "coupled",
    )

    # ---- 子层形态（P1-C 同型检查）----
    # 真图 26.3 的 `CustomName` 常常是**组件 compound**：
    # `Entities[i].CustomName.text`（字面在子层，路径叶名变成 `text`）。
    # `_is_coupled()` 若只认「叶名 ∈ _COUPLED_KEYS」，这类条目一律漏判 ——
    # 而真图组件形态恰恰是最常见的一种（实测 7 条组件形态名字面）。
    # 判据必须同时看**路径里有没有 CustomName**（`or "CustomName" in path`），
    # 这条兜底不能删；本段把它钉死。
    comp_hit = entry("Guard Benzilla", "Entities[3].CustomName.text")
    assert classify(comp_hit, {"coupled_names": {"Guard Benzilla"}}) == ("kept", "coupled"), (
        "组件形态 CustomName.text 的字面也必须被判 coupled（叶名是 text，不能只看叶名）"
    )
    # 物品组件的 `minecraft:custom_name.text` 同样要兜住（真图
    # `Entities[1].Item.components.minecraft:custom_name.text` 就是这个形态）。
    item_comp = entry("Guard Benzilla", "Entities[1].Item.components.minecraft:custom_name.text")
    assert classify(item_comp, {"coupled_names": {"Guard Benzilla"}}) == ("kept", "coupled"), (
        "物品组件形态 custom_name.text 也要判 coupled"
    )
    # 反向：组件形态但**不是**耦合名 ⇒ 照常翻（不能因为路径里有 CustomName 就全冻结）
    assert classify(
        entry("Townsperson", "Entities[3].CustomName.text"), {"coupled_names": {"Guard Benzilla"}}
    ) == ("todo", None), "路径命中 CustomName 但原文不是被引用名 ⇒ 照常翻"
    # 反向：`extra` 里的子层字面路径不含 `CustomName`（组件外层才是），
    # 这种位置不该被耦合判据收走 —— 它的保护应当由「原文 ∈ 集合」+ `CustomName`
    # 在路径里共同决定；这里钉的是「没有 CustomName 的路径不保护」。
    assert classify(
        entry("Guard Benzilla", "lang:character.iskerside.guard"),
        {"coupled_names": {"Guard Benzilla"}},
    ) == ("todo", None), "lang 键即使原文等于被引用名也不得冻结（否则同名对话全丢）"


@_case
def case_p2a_internal_id_guard_needs_slot() -> None:
    """P2-A：内部 ID 判据必须**键位 + 形态**双确认，绝不误伤玩家可见标题。"""
    # 键位 + 形态都对 ⇒ 认作内部 ID
    assert internal_id_shape("KILL_ALL_MONSTERS", "data.Objectives[0].CriteriaName") is True
    assert internal_id_shape("kill_all_monsters", "data.Objectives[0].CriteriaName") is True
    assert internal_id_shape("PLAYER_KILLS", "data.Teams[0].Name") is True
    # 形态对但键位不对 ⇒ 一律不认（这是 `ISKERSIDE_EXPELLED` 不被保护成英文的唯一保障）
    assert internal_id_shape("ISKERSIDE_EXPELLED", "block_entities[16].Command") is False, (
        "玩家可见标题绝不能被判内部 ID（否则永久漏翻）"
    )
    assert internal_id_shape("ISKERSIDE_EXPELLED", "lang:talk.iskerside.kill") is False
    assert internal_id_shape("ISKERSIDE_EXPELLED", "Entities[0].CustomName") is False
    assert internal_id_shape("ISKERSIDE_EXPELLED", "Items[0].item_name") is False
    # 键位对但形态不对 ⇒ 不认（人话标题照常翻）
    assert internal_id_shape("Kill All Monsters", "data.Objectives[0].CriteriaName") is False, (
        "含空格的人话不得判内部 ID"
    )
    assert internal_id_shape("KILLALLMONSTERS", "data.Objectives[0].CriteriaName") is False, (
        "没有下划线的全大写串不算内部 ID（可能是有意的全大写标题）"
    )
    assert internal_id_shape("A_B", "data.Objectives[0].CriteriaName") is False, (
        "长度 < 6 的短串不算内部 ID"
    )
    # 端到端：`ISKERSIDE EXPELLED!` 那条真图条目必须仍是 todo
    real = {
        "uid": "02ccfcdb671eef9e",
        "group_id": "0000000000000000",
        "slot": 0,
        "source_file": "dimensions/minecraft/overworld/region/r.0.2.mca",
        "chunk": None,
        "block_pos": [0, 0, 0],
        "field_path": "block_entities[16].Command",
        "loc": {"type": "cmd_component", "carrier": "command"},
        "ref": '{"color":"black","text":"ISKERSIDE EXPELLED!","underlined":true}',
        "original": '{"color":"black","text":"ISKERSIDE EXPELLED!","underlined":true}',
        "original_component": None,
        "parts": ['{"color":"black","text":"ISKERSIDE EXPELLED!","underlined":true}'],
        "translation": None,
        "hints": {"segments": 1, "width": "none", "terms": [], "context": ""},
        "conf": "high",
        "status": "todo",
        "why": None,
    }
    assert classify(real, {}) == ("todo", None), (
        f"真图 ISKERSIDE EXPELLED! 必须仍是 todo: {classify(real, {})}"
    )


@_case
def case_t02_idle_shape_three_tiers() -> None:
    """T02 A：`idle_shape()` 三档 + 验收五条夹具必须**各自落档**。

    五条夹具按 2026-11-11 用户裁决后的口径（`kept` / `kept` / `reject` / `reject` /
    `reject`）：`LockedCantOpenJustForDecoYesYes`（UpperCamel 内部 ID，锁组件键位）、
    `genericTimer`（`LastOutput` 键位的 lowerCamel）、`[CLICK HERE]`（方括号 UI）、
    `METALLIC CROWBAR`（全大写牌面词）、`EMU`（2–5 全大写缩写 —— 用户裁决
    「全部该翻」，原 (a)④ 缩写品牌豁免废除）。
    """
    lock_path = "block_entities[0].lock.components.minecraft:custom_name"
    last_output = "block_entities[1].LastOutput.extra[].with[].with[].text"
    sign_path = "block_entities[0].front_text.messages[0]"

    # ---- (a) 合法保留 ----
    assert idle_shape("LockedCantOpenJustForDecoYesYes", lock_path) == (IDLE_KEPT, "shape:id")
    assert idle_shape("LockedCantOpenJustForDecoYesYes", "") == (IDLE_PENDING, "V5"), (
        "2026-11-11 用户裁决：形态豁免限键位 —— 无键位的驼峰落 (c) 待人工，"
        "把「不限定键位就不保护」钉死，防止将来被无声放松"
    )
    # 夹具条目配 LastOutput 类键位（loc.type=nbt_path + LastOutput 形路径）⇒ kept
    assert idle_shape("genericTimer", last_output, "nbt_path") == (IDLE_KEPT, "scope:lastoutput")
    assert idle_shape("genericTimer", last_output) == (IDLE_PENDING, "V5"), (
        "不传 loc_type 时 R8 键位豁免不命中（QA 复核修正：必须 loc.type==nbt_path）——"
        "键位 + 形态双确认缺了形态键位这道 ⇒ 落 (c)，归因与档位都要变"
    )
    assert idle_shape("genericTimer", last_output, "lang_key") == (IDLE_PENDING, "V5"), (
        "loc.type 不是 nbt_path ⇒ 不套 R8 键位豁免（2026-11-11 裁决后无键位驼峰落 (c)）"
    )
    assert idle_shape("genericTimer", "block_entities[0].front_text.messages[0]") == (
        IDLE_PENDING,
        "V5",
    ), "同一个驼峰词离开 LastOutput 位后**不再**按形态保留 —— 无键位就不保护"
    assert idle_shape("Welcome to the gate", last_output, "nbt_path") == (
        IDLE_KEPT,
        "scope:lastoutput",
    ), "非驼峰文本落在 LastOutput 位上同样按 R8 键位豁免（这是键位规则独立存在的意义）"
    assert idle_shape("Welcome to the gate", last_output, "lang_key")[0] == IDLE_PENDING, (
        "loc.type 不是 nbt_path ⇒ 不套 R8 键位豁免（QA 复核修正后的双确认口径）"
    )
    # 2026-11-11 用户裁决：2–5 全大写全部该翻，原 (a)④ 缩写品牌豁免废除 ⇒ EMU 落 (b)
    assert idle_shape("EMU", sign_path) == (IDLE_REJECT, "V5"), (
        "EMU 落 (b)：全大写规则该翻（用户裁决「全部该翻」）"
    )
    assert idle_shape("EMU", sign_path)[0] == IDLE_REJECT, (
        "2026-11-11 用户裁决：EMU / TNT / EPA 等 2–5 字母全大写一并该翻，"
        "若后续误翻走 overrides.tsv 人工固定（既有机制）"
    )
    assert idle_shape('"okimnotgonnamakethesamejokeforthetrillionthok"', lock_path) == (
        IDLE_KEPT,
        "shape:id",
    ), "真图 800 条引号 ID"
    assert idle_shape('"okimnotgonnamakethesamejokeforthetrillionthok"', "")[0] == (
        IDLE_PENDING
    ), "2026-11-11 用户裁决：无键位的引号串同样落 (c)（形态豁免限键位）"
    # 真图另有 8 条引号串内含撇号（`…"you're dumb…"…`），`_QUOTED_ID` 吃不下 ——
    # 但键位在锁组件上 ⇒ 宽松引号形态仍按合法保留（锁组件名不是玩家可见文案）
    assert idle_shape('"likealockyesthisisthefirstthingimlikedoingtodayyou\'redumbsoyeah"', lock_path) == (
        IDLE_KEPT,
        "shape:id",
    )
    assert idle_shape('"likealockyesthisisthefirstthingimlikedoingtodayyou\'redumbsoyeah"', "")[0] == (
        IDLE_PENDING
    ), "宽松引号形态**只在锁组件键位**生效，别处仍待人工（不给误杀留口子，也不乱保）"
    assert idle_shape("----====----", sign_path) == (IDLE_KEPT, "protect:border")
    assert idle_shape("see https://example.com/x", sign_path) == (IDLE_KEPT, "shape")
    assert idle_shape("translate:item.example.name", sign_path) == (
        IDLE_KEPT,
        "exempt:translate",
    )
    assert idle_shape("X                X", sign_path) == (IDLE_KEPT, "skip:nontext"), (
        "没有 ASCII 词（单字母 / 符号 / 数字）⇒ 无词可翻"
    )
    assert idle_shape("", sign_path) == (IDLE_KEPT, "skip:empty")
    assert idle_shape("   ", sign_path) == (IDLE_KEPT, "skip:nontext")
    assert idle_shape("门已封上", sign_path) == (IDLE_KEPT, "skip:nontext"), (
        "已有中文不是空转"
    )

    # ---- (b) 该翻未翻 ----
    assert idle_shape("[CLICK HERE]", sign_path) == (IDLE_REJECT, "V5")
    assert idle_shape(" [RESET TO START] ", sign_path) == (IDLE_REJECT, "V5")
    assert idle_shape("[YOU CANNOT ATTACK WITH THIS]", sign_path) == (IDLE_REJECT, "V5")
    assert idle_shape("METALLIC CROWBAR", sign_path) == (IDLE_REJECT, "V5")
    assert idle_shape("MANIPULATOR", sign_path) == (IDLE_REJECT, "V5"), (
        "长全大写词一直是 (b)（原品牌区间挡不住它，现在 (a)④ 也没了）⇒ 该翻"
    )
    assert idle_shape("Guard Distractor", sign_path) == (IDLE_REJECT, "V5")
    assert idle_shape(" Bill", sign_path) == (IDLE_REJECT, "V5")
    assert idle_shape("Magnus", sign_path) == (IDLE_REJECT, "V5")

    # ---- (c) 待人工裁决 ----
    assert idle_shape("Mary The Receptionist", sign_path) == (IDLE_PENDING, "V5")
    assert idle_shape("Welcome to the gate", sign_path) == (IDLE_PENDING, "V5")

    # ---- 与 classify 的接线：只有 (a) 档变 kept，(b)/(c) 照常派发 ----
    assert classify(_sign_entry(0, "[CLICK HERE]")) == ("todo", None), (
        "(b) 档该翻 ⇒ 仍进翻译队列"
    )
    assert classify(_sign_entry(0, "Mary The Receptionist")) == ("todo", None)
    # 2026-11-11 用户裁决：EMU 落 (b) ⇒ 该翻，进翻译队列
    assert classify(_sign_entry(0, "EMU")) == ("todo", None)
    assert classify(_sign_entry(0, "LockedCantOpenJustForDecoYesYes")) == (
        "todo",
        None,
    ), "无键位的驼峰落 (c) ⇒ 不再在 classify 阶段 kept，照常进翻译队列（真图驼峰都在 R8 键位上，不受影响）"


@_case
def case_t02_lastoutput_slot_needs_nbt_path() -> None:
    """T02 A②：`LastOutput` 键位规则要 `loc.type == "nbt_path"`，且只认 `skipped` 状态。

    真图 129 条驼峰全在 `block_entities[i].LastOutput.extra[].with[].with[].text`
    （R8 明列不得翻）。这里把「键位 + loc.type」两道都钉住：缺一道就不豁免
    —— 文本无其他 (a) 依据时落 (c)（2026-11-11 裁决：形态豁免限键位）。
    """
    path = "block_entities[1].LastOutput.extra[0].with[0].with[0].text"
    assert idle_shape("Welcome to the gate", path, "nbt_path") == (IDLE_KEPT, "scope:lastoutput")
    assert idle_shape("Welcome to the gate", path, "lang_key")[0] == IDLE_PENDING, (
        "loc.type 不是 nbt_path ⇒ 不套 R8 的键位豁免"
    )
    entry = _sign_entry(0, "Welcome to the gate", field_path=path)
    entry["loc"] = {"type": "nbt_path", "carrier": "text"}
    assert classify(entry) == ("skipped", "scope:lastoutput"), (
        f"`scope:*` 属键位豁免 ⇒ skipped（不是 kept）: {classify(entry)}"
    )
    assert "scope:lastoutput" in WHY_CODES, "原因码必须在封闭枚举内"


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
    print("PASS classify")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
