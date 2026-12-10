"""`translate` 阶段：调模型批量回填 `translation`。

本模块有两层职责，校验层原样保留：

1. **校验层**（不变）：
   * `check_group_response()`：组数 / 每组条数 / 每组 `uid` 集合三重校验；
   * `mark_group_failure()`：整组失败时把**非空槽**置 `translate_failed` +
     `why = translate:shape`，`translation` 一个字都不写，产出按组汇总的
     `rejects.json` 行（`uid` 只含非空槽）。空槽没有待翻文本，失败落点一律跳过
     （`_blank_slot()`），保持原状态 `todo` / `face:empty-slot`。
2. **编排层**：前置检查 → 待翻集合 → 切批 → 组级缓存 → 请求 / 重试 →
   响应解析（两分支）→ 占位符还原校验 → 宽度自检与重出 → 回填 → 落盘。

不可越界的红线：

* **只走标准库**：`urllib.request` 拼 JSON，不用 OpenAI SDK，不装依赖；
* **密钥只在 `Authorization` 头里**：请求体、`stats` / `entries` / 日志一律不出现；
* `_sleep()` 是模块级函数，用例替换成空实现后**一次都不会真睡**；
* 只有 `translate` 写 `Entry.status = translated` / `translate_failed` 与
  `manifest.stage = translated`；`gate` / 三个 hash / `empty_input` 一律不碰；
* `translate:api` / `translate:circuit` / `translate:placeholder` **不写
  `rejects.json`**，只落 `status` + `why` + `stats` + `report.md` 的「未完成组」。
"""

from __future__ import annotations

import collections
import concurrent.futures
import functools
import datetime
import hashlib
import http.client
import json
import pathlib
import re
import sqlite3
import string
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import agentplan
import book
import check
import cmdkit
import config
import entries
import glossary
import layout
import registry
import report
import scan
import sources
import stats as stats_mod

# --------------------------------------------------------------------------
# 常量（的封闭枚举）
# --------------------------------------------------------------------------

#: 整组失败的 `rule` 码（`rejects.json` 的封闭枚举内）。
RULE_RESP_SHAPE = "RESP_SHAPE"
#: 响应触顶 `max_tokens` 的 `rule` 码。
RULE_RESP_TRUNCATED = "RESP_TRUNCATED"

#: `rejects.json` 行里的阶段名（各阶段只替换自己阶段的旧行）。
_REJECT_STAGE = "translate"

#: `why` 码（`WHY_CODES` 内；均不写 `rejects.json` 行）。
WHY_SHAPE = "translate:shape"
WHY_TRUNCATED = "translate:truncated"
WHY_API = "translate:api"
#: 熔断时「某批零成功、且批内组连一条具体原因都没有」的兜底码是 `translate:circuit`
#: （`classify.WHY_CODES` 已登记）；本实现只置标记 + 记批次 + `break`，从不主动落这个码，
#: 因此不单独定义常量 —— 真需要时直接写该字符串字面量，并同步登记到 `WHY_CODES`。
WHY_PLACEHOLDER = "translate:placeholder"

#: 状态。
STATUS_TODO = "todo"
STATUS_TRANSLATED = "translated"
STATUS_FAILED = "translate_failed"

#: `manifest.stage` 的翻译完成值。
STAGE_TRANSLATED = "translated"

#: 占位符模板（`__MC_KEEP_n__`，n 从 0 起按出现顺序）。
KEEP_TOKEN = "__MC_KEEP_{}__"
KEEP_PATTERN = re.compile(r"__MC_KEEP_(\d+)__")

#: 组级缓存的 sqlite 文件名（旁路文件）。
CACHE_FILE = "cache.sqlite"

#: 熔断阈值：连续两批「成功组数为 0」即停。
CIRCUIT_LIMIT = 2

#: 网络型零成功**不熔断**，最多降并发这么多次（第 3 次仍零才熔断）。
#:
#: 依据（实测现场）：一次出口抖动 / 代理重置会让连续两三批全零，而端点本身是好的 ——
#: 12 路并发砸同一个出口只会让抖动更久。降并发能真正换来恢复，熔断则把整轮停掉、
#: 后面几百批白等人工重跑。`2` 是「降两次（12→6→3）仍不通 ⇒ 判断为端点/凭据问题」。
MAX_CONCURRENCY_DEGRADATIONS = 2

#: `entries.json` 落盘节流阈值 —— 满这么多**脏批**，或距上次落盘超过这么多秒。
#:
#: 为什么可以节流：`cache.sqlite` 是**每批提交**的（`_cache_store` 里 commit），
#: 所以哪怕进程被 kill 掉、`entries.json` 落后最多 `SAVE_INTERVAL` 秒（现 60），重跑时这些组会全部命中缓存、
#: **零 API 成本**，只是白跑一遍本地解析。丢的只是 `status`，不是钱。
SAVE_EVERY_BATCHES = 10
SAVE_INTERVAL = 60.0

#: 提示词版本；只用于组成缓存键（`entries.cache_key` 会把它算进去）。
#: **不与 `config.prompt_version` 强校验**：改配置后旧缓存自然不命中即自动失效。
#:
#: 缓存键含这个常量、**不含提示词正文本身** ⇒ 正文或请求体形态变了就必须升版，否则上一轮
#: 的译文会被当成对新提示词有效而复用。请求体形态变了尤其危险：键一模一样、译文却是按
#: 旧形态要的（整条组件只下发内层文本、多带 `line_budget` / `hints.*` / 批级 `note`）。
#:
#: 风格类说明追加到规则末尾会让模型收缩输出，该教训与替代做法见 `_NOTE_CONTEXT` 上方。
#: 这几条是「改一处连带改另一处」的耦合：升版前先读 `_NOTE_CONTEXT` 与 `build_body()`。
PROMPT_VERSION = "v14"

SYSTEM_PROMPT = """你是 Minecraft 地图本地化译者。把输入的原文逐条译成简体中文，只输出一个 JSON 对象。原文可能是英文，也可能是其他语言（德语、匈牙利语等），一律按语义译成中文；语言本身不构成保留原文的理由。

译文风格：
* 标题、按钮、短 UI 标签：大胆意译，追求中文名字的味道（Puzzling Buttons → 百思按钮），不逐字直译。
* 谜题、剧情、谚语、对话：先保证玩家能靠译文解出谜题、看懂情节，再谈字面忠实。
* 去掉直译腔；不硬套中文成语或谚语；玩笑与双关用中文读者接得住的方式表达。

输出格式必须严格为：
{"groups":[{"group_id":"<原样回传>","items":[{"uid":"<原样回传>","parts":["<译文>"]}]}]}

规则：
1. 输入的每个 group、每个 item 都必须在输出里出现一次（顶层 `expected` 给出本批的组数与条数，逐组逐条对上）：uid 原样回传，不得缺少、不得多出、不得重复；顺序不限。条目再短、只有一个词、是按钮文案、或带 hints.context，都照常给译文。
2. 每个 item 的 parts 必须是只含 1 个字符串的数组。逐行翻译：不合并、不拆分、不返回多段。
3. 只译 parts[0] 的文字。形如 __MC_KEEP_0__ 的占位符是受保护片段，必须原样保留在译文里，出现次数与相对顺序不得改变；不得翻译、不得增删空格、不得改大小写、不得移动。即使中文语序与占位符的自然位置冲突，也只能改写句式去适配占位符顺序，绝不能移动占位符；不得为了让句子通顺而调换 __MC_KEEP_0__ 与 __MC_KEEP_1__ 的先后。
4. 不输出任何解释、注释、标题、代码围栏或前后缀，只输出那一个 JSON 对象。
5. 用简体中文；保留原文语气与标点风格。只有命令动词/子命令/选择器/坐标/内部 ID/NBT 键与组件字段名/URL/颜色码（§ 开头）/__MC_KEEP_n__ 占位符保留原样；玩家名、称谓、方括号 UI 文案必须译，不得原样返回。计分板的 objective **内部名**（Name 字段、`/scoreboard objectives add` 的第二个参数）保留原样，但玩家可见的 **DisplayName**（`setdisplay` 的显示名、`objectives list` 打出的标题）是标题，必须译成中文。
6. 专名按术语表译（术语表里左列与右列相同的行，如 Austin → Austin，表示保留原文写法，不得音译或意译；标题、书名页、告示牌首行同样适用，不得因为它是标题就留英文）；术语表未列的：称谓按意义意译（Scientist→科学家、Police Chief→警长、Shopkeeper→店主、Factory Employee→工厂员工），人名等纯专名按读音音译（Magnus→马格努斯、Jeb→杰布、Bob→鲍勃）；虚构地名/术语（如 Iskerside、Fasading）与缩写、品牌名保留原文写法。
7. 译文要适配载体显示宽度：hints 里 limit 是像素上限、lines 是可用行数。中文每字约 9px、ASCII 每字约 6px。宽度不够时用更短的表达，不要靠换行凑（lines 为 1 时换行会被拒收）。
8. hints.width 为 "none" 的条目没有显示宽度限制，不要自行截断、不要加换行。
9. 告示牌面（group 带 slots）：slots 是这一面可写的槽数，原文为空的槽也算可写槽。一句长译文可以分布到多个槽，但 items 条数不得变化、每条仍只给一段；填写必须从原文第一个有字的槽开始，不得整体上移或下移。
10. 原文为空串的槽：可以返回承接上文的译文，也可以返回空串表示不写。
11. 成书：整本一次性交付，每页一个 item，条数不变；跨页断句由你决定。每页译文按 hints.limit 折行后不得超过 hints.lines 行；原文页没写满时不要刻意铺满。
12. 同一 slots 组的多个槽属于同一块牌子/同一面，必须作为版面整体理解后**重新断行**：复合词、房间名、门牌、道具名跨槽时按整体语义拆（SHOOTING+RANGE(S) 应是「射击」「场」，不是「射击」「范围」）。三条硬约束：① 译文占用的槽数必须等于原文非空槽数，uid 不得互换、items 条数不得增减；② 从原文第一个有字的槽起连续填，不跳槽、不整体上移或下移（原文为空的槽可以承接续行）；③ 每个槽只放一行、每行不超过 line_budget.limit_px 像素（中文约 9px 一字），原文一个字都不能丢：放不下就把整句的断点往后挪，挪空的原非空槽返回 null，不要返回 ""（空串会被拒收）。
13. [XXX] 说话人前缀：先解析方括号里的人名，人名按规则 5、6 处理后再译；方括号本身与其在行首的位置原样保留，整串（含前缀）不得原样返回。
14. 同一个 group 内同一个词只能有一种译法；跨 group 的一致性以术语表为准。
15. face_text 是该面各槽的完整原文（按槽序排列，空槽为空串），只用于理解整面语义，不是额外条目；line_budget 是断行预算：limit_px 是每个槽单行的像素上限、lines 是每个槽可用行数（告示牌槽为 1）。原文一个字都不能丢。"""


class TranslateError(Exception):
    """前置条件不满足（缺产物 / 闸门未过 / 术语表哈希变了 / 配置非法）。"""


class HttpStatusError(Exception):
    """HTTP 层失败：`status` 为响应码；只有 429 / 5xx 可重试。"""

    def __init__(self, status: int, detail: str = "") -> None:
        self.status = int(status)
        message = f"HTTP {self.status}" + (f"：{detail}" if detail else "")
        super().__init__(message)


class ResponseShapeError(Exception):
    """模型响应与请求组不匹配（三重校验任一不过）。`rule = RESP_SHAPE`。"""

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(detail)


# --------------------------------------------------------------------------
#  占位符协议
# --------------------------------------------------------------------------

#: 保护范围 1：格式符（含 `%.2f` / `%,d` / `%1$s` 等扩展形式）。
_FORMAT = re.compile(r"%(?:\d+\$)?[-+ 0#,]*\d*(?:\.\d+)?[sdif]")
#: 保护范围 2：`§` 颜色码。
_COLOR = re.compile(r"§[0-9a-fk-orx]")
#: 保护范围 3：反斜杠转义（`\n` / `\r` / `\t`）。
_ESCAPE = re.compile(r"\\[nrt]")
#: 保护范围 4：命令选择器（含可选参数表）。
_SELECTOR = re.compile(r"@[aeprs](?:\[[^\]]*\])?")

_OPENERS = {"{": "}", "[": "]"}

#: 方括号块里出现这些字符就说明它**可能**是结构化片段（NBT / JSON / 列表），
#: 不做「像文本」的例外 —— `[1,2,3]` / `["a","b"]` 必须继续整块保护。
_STRUCTURAL_CHARS = frozenset('{}[]":,')

#: 方括号散文的判据只用**真正**的结构字符：`[` / `]` / `{` / `}` / `"`。
#: `,` 与 `:` 在散文里是正常标点（`[Click to change: Title]`、`[ Yes, reset ]`），
#: 把它们算进「结构字符」等于把带冒号的界面文案整块护住 —— 那正是本轮要修的病灶。
_PROSE_STRUCTURAL_CHARS = frozenset('{}[]"')

#: 散文证据：两个各含 ≥2 个字母的词被空白分隔（`[^\W\d_]` = 字母，允许重音字母）。
_PROSE_WORD_PAIR = re.compile(r"[^\W\d_]{2,}\s+[^\W\d_]{2,}")

#: 资源 ID 形态（`minecraft:stone`、`mod:path/thing`）—— 出现它就不是散文。
_RESOURCE_ID = re.compile(r"\b[a-z0-9_.-]+:[a-z0-9_./-]+\b")


def _is_ui_label_block(fragment: str) -> bool:
    """这个 `[...]` 块是不是**方括号 UI 标签**（`[Next]` / `[ Rounds ]`）。

     的真正根因：`[Next]` 是「成对括号、内部无换行」的 `[...]` 块，被
    `_json_spans()` 当成 JSON 碎片整块保护 ⇒ 请求里下发的是 `__MC_KEEP_0__`，
    模型根本看不到原文，只能把 token 原样吐回来（恢复后 = 原文 = V5 空转）。
    提示词写多少条「方括号 UI 必须译」都没用 —— 模型手里没有那几个字。

    判据只有三条，都是「结构上不可能是 JSON」的硬判：
    ① 必须 `[` 开头 `]` 结尾；
    ② `json.loads` 失败（`[1]` / `[true]` / `[1,2,3]` 能解析 ⇒ 仍保护）；
    ③ 内部不含 `{}[]":,`，且至少有两个英文字母（`[ PVP ]` 这种缩写也算）。
    """
    if len(fragment) < 3 or not fragment.startswith("[") or not fragment.endswith("]"):
        return False
    try:
        json.loads(fragment)
        return False
    except (ValueError, TypeError):
        pass
    inner = fragment[1:-1]
    if any(char in _STRUCTURAL_CHARS for char in inner):
        return False
    return len(re.findall(r"[A-Za-z]", inner)) >= 2


def _is_prose_block(fragment: str) -> bool:
    """这个 `[...]` 块是不是**方括号包着的散文/界面文案**（带标点也算）。

    `_is_ui_label_block()` 只认「内部无 `{}[]":,`」的短标签，于是一批真文本被
    整块保护：实测 11 条（`[Click to change: Fadeout Title]`、`[ Yes, reset everything ]`、
    `[ No, keep playing ]`、7 条多语「频率分析」行、1 条俄语项目横幅）在请求里只剩
    `__MC_KEEP_0__`，模型看不到原文，任何译文都因 token 数不符被拒 —— 本图只能人工 `KEEP`。

    四条同时成立才算散文，每条都指向「结构上不可能是 JSON / SNBT」：

    ① `[` 开头 `]` 结尾，且 `json.loads()` 失败（`[1,2,3]` / `[true]` / `["a","b"]`
       能解析 ⇒ 仍整块保护）；
    ② 内部不含真正的结构字符 `{}[]"`（**不含** `,` `:` —— 它们在散文里是标点）；
    ③ 内部至少一处「两个各含 ≥2 个字母的词被空白分隔」（`[a, b]` 这种单字母列表
       不满足；`[facing=north]` 也不满足）；
    ④ 内部没有资源 ID 形态的 token（`[minecraft:stone, minecraft:dirt]` 仍保护）。
    """
    if len(fragment) < 3 or not fragment.startswith("[") or not fragment.endswith("]"):
        return False
    try:
        json.loads(fragment)
        return False
    except (ValueError, TypeError):
        pass
    inner = fragment[1:-1]
    if any(char in _PROSE_STRUCTURAL_CHARS for char in inner):
        return False
    if _PROSE_WORD_PAIR.search(inner) is None:
        return False
    return _RESOURCE_ID.search(inner) is None


def _json_spans(text: str) -> List[Tuple[int, int]]:
    """括号配对取出「成对且内部无换行」的 `{...}` / `[...]` 整块（第 5 项）。

    **不用正则硬吃**：JSON 碎片里带引号、逗号、裸 `@a`，正则会把它们切碎。
    配对扫描同时跳过字符串内部，避免 `"{"` 这种字面花括号打乱栈。
    只保留**最外层**片段（内层已被外层整体覆盖）。
    """
    spans: List[Tuple[int, int]] = []
    stack: List[Tuple[int, str]] = []
    quote: Optional[str] = None
    escaped = False
    for index, ch in enumerate(text):
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
            continue
        if ch in _OPENERS:
            stack.append((index, ch))
            continue
        if ch in "}]":
            if not stack:
                continue
            start, opener = stack.pop()
            if _OPENERS[opener] != ch:
                continue
            fragment = text[start : index + 1]
            if "\n" in fragment:
                continue
            #: 方括号 UI 标签 / 方括号散文都不是 JSON 碎片 —— 整块保护会让模型看不到原文。
            if _is_ui_label_block(fragment) or _is_prose_block(fragment):
                continue
            spans.append((start, index + 1))
    spans.sort()
    outermost: List[Tuple[int, int]] = []
    for start, end in spans:
        if outermost and start < outermost[-1][1] and end <= outermost[-1][1]:
            continue  # 被更外层的片段整块覆盖
        outermost.append((start, end))
    return outermost


def excavate(text: str) -> Tuple[str, List[str]]:
    """把不可译片段挖成 `__MC_KEEP_n__`，返回 `(挖空串, 按序片段清单)`。

    扫描顺序按：格式符 → 颜色码 → 反斜杠转义 → 选择器 → JSON 碎片。
    JSON 碎片先配对成整块，**块内的 1–4 类匹配不再单独保护**（整块保护已覆盖它们）；
    这是「长优先」，避免把 `{"text":"%s"}` 切成三段。
    """
    source = str(text or "")
    json_spans = _json_spans(source)
    spans: List[Tuple[int, int]] = []
    for pattern in (_FORMAT, _COLOR, _ESCAPE, _SELECTOR):
        for match in pattern.finditer(source):
            span = (match.start(), match.end())
            if any(start <= span[0] and span[1] <= end for start, end in json_spans):
                continue
            spans.append(span)
    spans.extend(json_spans)
    spans.sort()

    kept: List[Tuple[int, int]] = []
    for start, end in spans:
        if kept and start < kept[-1][1]:
            continue  # 与前一个片段重叠：保留靠左者，避免互相切开
        kept.append((start, end))

    pieces: List[str] = []
    fragments: List[str] = []
    cursor = 0
    for order, (start, end) in enumerate(kept):
        pieces.append(source[cursor:start])
        pieces.append(KEEP_TOKEN.format(order))
        fragments.append(source[start:end])
        cursor = end
    pieces.append(source[cursor:])
    return "".join(pieces), fragments


def restore(masked: str, fragments: Sequence[str]) -> str:
    """把 `masked` 里的 `__MC_KEEP_n__` 按序换回片段。

    入参既可以是 `excavate()` 的挖空串（还原出原文），也可以是**模型输出**
    （还原出译文）——两者用的是同一份片段清单，所以只此一份实现。
    越界 token 原样保留，交给 `restore_ok()` 判失败。
    """

    def swap(match: "re.Match[str]") -> str:
        index = int(match.group(1))
        if 0 <= index < len(fragments):
            return fragments[index]
        return match.group(0)

    return KEEP_PATTERN.sub(swap, str(masked))


def restore_ok(masked: str, fragments: Sequence[str], out: str) -> bool:
    """三条同时成立才算过：

    (a) 结果不含 `__MC_KEEP_` 残留；
    (b) 各片段在结果里按序出现、位置严格单调递增（同一片段重复出现时按出现次序定位，
        因此 `§a…§a` 这类重复片段不会被误判）；
    (c) 待还原的 token 数等于片段清单长度（模型漏吃 / 多吐 token 都算失败）。
    """
    text = str(masked or "")
    result = str(out or "")
    if "__MC_KEEP_" in result:
        return False
    if len(KEEP_PATTERN.findall(text)) != len(fragments):
        return False
    cursor = -1
    for fragment in fragments:
        if not fragment:
            return False
        position = result.find(fragment, cursor + 1)
        if position < 0:
            return False
        cursor = position
    return True


def _restore_ok_literal(text: str, fragments: Sequence[str]) -> bool:
    """整条组件形态的提交值专用：片段按**字面量**给出，只校验按序出现。

    补译通道交回的是整条组件 JSON，内层文本里的 `§a` / `%s` 是已经写好的字面量，
    不是 `__MC_KEEP_n__` 占位符 —— 用 `restore_ok()` 会误报「片段 1 个 / 返回 0 个
    token」（实测：原文 `{"text":"§aFishing Net"}`、提交 `{"text":"§a渔网"}`）。
    粒度与 `restore_ok()` 的 (a)(b) 一致：残留 token 判否、片段必须按序出现；
    只免掉 (c) 那条「token 数与片段数相等」——它只对投影路径有意义。
    """
    result = str(text or "")
    if "__MC_KEEP_" in result:
        return False
    cursor = -1
    for fragment in fragments:
        if not fragment:
            return False
        position = result.find(fragment, cursor + 1)
        if position < 0:
            return False
        cursor = position
    return True


# --------------------------------------------------------------------------
#  请求体
# --------------------------------------------------------------------------


def glossary_block(rows: Sequence[Tuple[str, str]]) -> str:
    """术语表段：空表 ⇒ `""`（**不加空段、不加换行**）；否则逐行 `en → zh`。

    同一 `glossary_hash` 必须产出逐字节一致的 system content，因此调用方按
    `sorted(rows)` 传入（见 `run()`）；本函数不再排序，保持「一份实现」。
    """
    if not rows:
        return ""
    body = "".join(f"{source} → {target}\n" for source, target in rows)
    return "\n\n术语表（必须遵守，左列英文 → 右列中文）：\n" + body


def _is_face_group(group: Mapping[str, object]) -> bool:
    """组类型判据复用 `entries.is_face_entry`（单一实现，不另写一份）。"""
    return any(entries.is_face_entry(entry) for entry in group["entries"])  # type: ignore[index]


def _hints_of(entry: Mapping[str, object]) -> dict:
    """`hints` = `width` + `context`（+ 本条的 `terms`），再按 `layout.LIMITS` 补
    `limit` / `lines` / `enforce`。

    数字只从 `layout.LIMITS` 取：`width == "none"` 时只发 `width` + `context`。

    （尾巴）：`hints.terms` 以前**从不进请求体** —— `entries.hints` 里
    存着它、`entries.validate_schema` 也校验它，但请求体里没有，于是「术语表之外的
    本图专名」对模型完全不可见（人名一字未译的根因之一）。
    这里只做**搬运**：`terms` 为空时一个键都不加（保持既有请求体逐字节不变，
    `width=none` 的用例还断言着 `{"width","context"}` 恰好两个键）；非空时原序发出。
    不改 `entries.hints` 的 schema、不动 `cache_key` 字段集。
    """
    hints = entry.get("hints") or {}
    width_key = str(hints.get("width") or "none")
    payload = {"width": width_key, "context": str(hints.get("context") or "")}
    terms = hints.get("terms")
    if isinstance(terms, (list, tuple)):
        picked = [str(term) for term in terms if str(term).strip()]
        if picked:
            payload["terms"] = picked
    if width_key in layout.LIMITS:
        # `hints.width_px` 是**逐实例**的像素行宽（`text_display` 的 `line_width`），
        # 有它就以它为准；没有就用档位默认值。数字来源仍只有 `layout` 一份。
        width_px = hints.get("width_px")
        limit, lines, enforce = layout.limit_of(
            width_key, width_px if isinstance(width_px, int) else None
        )
        payload["limit"] = int(limit)
        payload["lines"] = int(lines)
        payload["enforce"] = str(enforce)
    return payload


#: 纯方括号 UI 标签的**上限字符数**（`[ Stage 1 ]` / `[CLICK HERE]` 这类）。
_UI_LABEL_MAX = 42

#: 批级说明：**只在真的需要时**拼进 user 消息顶层 `note`（与 `groups` 同级）。
#:
#: 为什么不写进 `SYSTEM_PROMPT`：曾把这两条作为新规则补在规则末尾，
#: 实测让模型大幅收缩输出（同 5 组请求连续 4 次只回 1 组，`finish_reason=stop` 非截断）。
#: 同一语义放在 system 末尾的「否定式禁令」处，模型读成「这批判定有歧义」⇒ 保守少给；
#: 换成 user 侧、肯定式、逐批按需拼，则 4 次里 3 次回满。改这段文字**必须** bump
#: `PROMPT_VERSION`（不进 `cache_key`，漏 bump 会静默复用旧译文）。
_NOTE_CONTEXT = (
    "hints.context 只用于理解、不进译文：「打字机逐字帧（第 i/n 帧；整句：X）」按整句 X "
    "译成一句中文，第 i 帧取它的前缀、第 n 帧与整句完全一致；「同一名称/同一行的连续片段"
    "（按顺序拼接）：X」拼起来才是完整名字/整行，按原槽位分布落字。"
)

_NOTE_UI_LABEL = (
    "hints.ui_label=true 的条目是界面按钮/标签文案（方括号 UI）：译成中文并保留方括号，"
    "单个英文词也照常译。"
)

_NOTE_MULTI_SEGMENT = (
    "多段组件：占位符之间是同一行里的连续片段，逐段译、不得跨占位符搬字；"
    "占位符本身原样带回。"
)


def _is_ui_label(text: str) -> bool:
    """这段原文是不是**纯方括号 UI 标签**（`[Next]` / `[ Rounds ]` / `[ Stage `）。

    这类文案在系统提示里已写了「必须译」，模型仍然整批原样回显（实测 19 条全靠
    V5 才拦下）。逐条打 `hints.ui_label` + 批级 `note` 是把它从「15 条规则里的第 5 条」
    抬到模型眼前；判据只有「方括号包裹 + 里面是文字」，不做任何词表。

    也认**没闭合**的形态（`[ Stage `）——数组把一行标签拆成多个片段时，前半截就是这种，
    它同样是界面文案。含 `{` / `"` / `:` 的一律不算（那是 JSON / SNBT 片段，不是标签）。
    """
    s = str(text or "").strip()
    if not (2 <= len(s) <= _UI_LABEL_MAX) or not s.startswith("["):
        return False
    inner = s[1:-1] if s.endswith("]") else s[1:]
    if any(char in inner for char in "[]{}\":"):
        return False
    return re.search(r"[A-Za-z]", inner) is not None


def _masked_of(entry: Mapping[str, object]) -> Tuple[str, List[str]]:
    """该条的 `(挖空串, 片段清单)`；请求与还原共用同一份推导。"""
    return excavate(str(entry.get("original") or ""))

def _component_projection(original: str) -> Optional[Tuple[str, List[str]]]:
    """多节点组件 → `(挖空串, 骨架片段)`，形态是 `K0 + t0 + K1 + t1 + … + Kn`（`K` 是占位符、`t` 是段内文本）。

    骨架片段**含各段 `text` 值两侧的引号**，`restore()` 原样拼回即得完整组件 ——
    与单节点路径的 `splice_component_text()` 同一个语义（译文落在引号内、骨架逐字节
    不变），但不需要在回包后再定位一次。

    任一骨架片段为空 ⇒ `None`：`restore_ok()` 不接受空片段，而且空片段意味着两段文本
    紧贴，那种形态不该猜。段内文本仍过 `excavate()`：单节点路径一直保护 `%s` / `§a`，
    多段不该降级。
    """
    spans = cmdkit.component_text_spans(original)
    if not spans:
        return None
    fragments: List[str] = []
    pieces: List[str] = []
    cursor = 0

    def _emit_skeleton(fragment: str) -> None:
        fragments.append(fragment)
        pieces.append(KEEP_TOKEN.format(len(fragments) - 1))

    for inner, (start, end) in spans:
        if not inner.strip():
            return None
        # 区间**含两侧引号**（`component_text_spans()` 的口径）：开引号收进这一段骨架，
        # 闭引号留给下一段 —— 译文字面量因此落在原来的引号之间，不需要重新转义。
        skeleton = original[cursor : start + 1]
        if not skeleton:
            return None
        _emit_skeleton(skeleton)
        masked_inner, inner_fragments = excavate(inner)
        # 段内片段的编号顺延到已发出的骨架之后：`excavate()` 的编号是段内从 0 起的。
        offset = len(fragments)
        pieces.append(
            KEEP_PATTERN.sub(
                lambda match: KEEP_TOKEN.format(int(match.group(1)) + offset), masked_inner
            )
        )
        fragments.extend(inner_fragments)
        cursor = end - 1
    tail = original[cursor:]
    if not tail:
        return None
    _emit_skeleton(tail)
    return "".join(pieces), fragments


def _request_text_of(entry: Mapping[str, object]) -> Tuple[str, List[str], bool]:
    """**请求侧**的 `(挖空串, 片段清单, 是否多段投影)`。

    三档，按「模型能看见多少可译文本」排：

    1. 整条组件且**只有一个** `text` 节点（实测 10 条
       `["",{"text":"Fishing Net","italic":false}]`）⇒ 只下发内层文本。否则模型看到的是
       JSON 源码，`excavate()` 会把整条当 JSON 碎片保护起来、一个可译片段都不剩。
    2. 整条组件且有**多个** `text` 节点 ⇒ 骨架挖成占位符、各段内层文本留在明处
       （`_component_projection()`）。整串下发的旧路对这类条目**永远翻不动**（V5 空转）。
    3. 其余 ⇒ 整串 `excavate()`。

    回包侧由 `_restore_group()` 配对：第 1 档按**原字节位置**回填
    （`cmdkit.splice_component_text`），第 2 档靠 `restore()` 把骨架拼回去。
    请求换了入参而还原没跟着换，就会把 JSON 骨架当译文写回去。
    """
    original = str(entry.get("original") or "")
    span = cmdkit.component_text_span(original)
    if span is not None:
        return excavate(span[0]) + (False,)
    projection = _component_projection(original)
    if projection is not None:
        return projection + (True,)
    return _masked_of(entry) + (False,)


def _measured_text(text: str) -> str:
    """宽度自检的入参：整条组件字面量只量**内层文本**（与 `validate` 的 V3 同口径）。

    量 JSON 源码只会得到假溢出（`{"text":"…","italic":false}` 的引号与键名都算像素）。
    """
    inner = cmdkit.component_inner_text(text)
    return inner if inner is not None else text


def build_body(
    batch: Mapping[str, object],
    cfg: Mapping[str, object],
    glossary_rows: Sequence[Tuple[str, str]],
) -> dict:
    """请求体：`model` / `messages` / `enable_thinking` / `temperature` / `max_tokens` / `response_format`。

    * `enable_thinking` 是**顶层字段、与 `model` 同级**，不塞 `messages`、不发两遍；
    * `max_tokens`：常规批取 `max_tokens_batch`；`oversize` 批取 `max_tokens_oversize`，
      该值为 `None` 时**整个字段不发**（由端点默认上限决定）；
    * `response_format`：配置里非空才带（分支 ①），为空即不发（分支 ②）；
    * 术语表为空 ⇒ system content 就是 `SYSTEM_PROMPT` 本身；
    * 标题槽（`entries.is_title_slot()`：物品名 / 书名页 / 告示牌首行 / `title` 档）
      在**请求体副本**里补 `hints.terms`：只放原文命中的那几条术语（`"en → zh"`）。
      已有 `terms` 的条目、非标题槽、空术语表三种情况都不动 ⇒ 请求体与改前逐字节一致。
      这部分**不进 `cache_key`**，所以改这段必须 bump `PROMPT_VERSION`。
    """
    groups: List[dict] = []
    has_ui_label = False
    has_context = False
    has_multi_segment = False
    item_count = 0

    def title_terms(text: str) -> List[str]:
        """标题类槽位命中的术语（`"左列 → 右列"`，恒等行原样成对）。

        书名页 / 告示牌首行 / 物品名这类「标题」槽，模型倾向当作品牌名整串留
        英文（Zeropolis、AUDON、Austin 都这么漏过）。系统提示词里整表都在，但一条
        条目要的只是它自己那几个词 —— 命中就单独发一次，明确到「这一行按这个译」。
        """
        found: List[str] = []
        for source, target in glossary_rows:
            if glossary.mentions(text, str(source)):
                found.append(f"{source} → {target}")
        return found

    for group in batch["groups"]:  # type: ignore[index]
        items: List[dict] = []
        for entry in group["entries"]:
            masked, _fragments, multi_segment = _request_text_of(entry)
            has_multi_segment = has_multi_segment or multi_segment
            hints = _hints_of(entry)
            if hints.get("context"):
                has_context = True
            #: 标题槽在**请求体副本**里补 `terms`（`hints` 是 `_hints_of()` 新建的
            # 字典，改它不动 `entries.json`）。已有 `terms` 的条目不动，非标题槽不动，
            # 空术语表不动 —— 三种情况请求体逐字节不变。`terms` 不进 `cache_key`
            # （`cache_key` 只取 `entries` 的字段），所以**改这段必须 bump
            # `PROMPT_VERSION`**，否则旧译文会被当成对新提示词有效。
            if glossary_rows and not hints.get("terms") and entries.is_title_slot(entry):
                picked_terms = title_terms(masked)
                if picked_terms:
                    hints["terms"] = picked_terms
            #: 纯方括号 UI 标签逐条打标（`hints.ui_label`），另在批级拼一句 `note`。
            # 两者**都不进** `entries.hints`、不进 `cache_key`（与 `face_text` /
            # `line_budget` 同一纪律：请求体专属，既有条目的 `hints` 字节不变）。
            if _is_ui_label(masked):
                hints["ui_label"] = True
                has_ui_label = True
            items.append({"uid": str(entry.get("uid")), "parts": [masked], "hints": hints})
        item_count += len(items)
        payload: dict = {"group_id": str(group["group_id"]), "items": items}
        if _is_face_group(group):
            payload["slots"] = len(items)
            # （同面联合理解）：把整面原文按槽序发给模型，让它先
            # 理解「SHOOTING+RANGE(S) = 射击场」这类跨槽复合词再逐槽落字。
            # **只进请求体**：不进 `entries.hints` schema、不进 `cache_key` 字段集、
            # 不触发重扫；与标题槽的 `hints.terms` 同一纪律 —— 空面（非 face 组）不发，
            # 既有请求体对非 face 组逐字节不变。
            payload["face_text"] = [
                str(entry.get("original") or "") for entry in group["entries"]
            ]
            # 断行预算。规则 12 现在允许**整面重新断行**（只移动断点、非空槽数不变），
            # 模型必须知道每槽一行的像素上限才能决定断在哪 —— 只给 `hints.limit` 不够，
            # 那条是「整条译文」的预算，槽位断行是版面级约束。
            # 数值唯一来源是 `layout.LIMITS["sign_line"]`（按档取值），提示词里不另写 88。
            # **只进请求体**：与 `face_text` 同一纪律，不进 `hints` / 不改 `cache_key`。
            line_px, line_count, _enforce = layout.LIMITS["sign_line"]
            payload["line_budget"] = {"limit_px": int(line_px), "lines": int(line_count)}
        groups.append(payload)

    # `expected` 是完整性锚点：模型对「本批几组几条」有确切数字时更少漏回。
    # 与 `note` 一样只进请求体，不进 `entries.hints`、不进 `cache_key`。
    content: dict = {"expected": {"groups": len(groups), "items": item_count}, "groups": groups}
    notes = []
    if has_context:
        notes.append(_NOTE_CONTEXT)
    if has_ui_label:
        notes.append(_NOTE_UI_LABEL)
    if has_multi_segment:
        notes.append(_NOTE_MULTI_SEGMENT)
    if notes:
        content["note"] = "".join(notes)
    body: dict = {
        "model": str(cfg["model"]),
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT + glossary_block(glossary_rows)},
            {
                "role": "user",
                "content": json.dumps(content, ensure_ascii=False, separators=(",", ":")),
            },
        ],
        "enable_thinking": bool(cfg["enable_thinking"]),
        "temperature": cfg["temperature"],
    }
    max_tokens = cfg["max_tokens_oversize"] if batch.get("oversize") else cfg["max_tokens_batch"]
    if max_tokens is not None:
        body["max_tokens"] = int(max_tokens)  # type: ignore[arg-type]
    response_format = cfg.get("response_format")
    if response_format:
        body["response_format"] = response_format
    return body


# --------------------------------------------------------------------------
#  切批（确定性，整组不拆）
# --------------------------------------------------------------------------


#: **可以按字符切片**的载体（`loc.type == "nbt_path"` 且 `carrier` 属于这四类）。
#:
#: 判据不是「组很大就切」，而是「切了不会破坏任何跨条目的不变量」：
#:
#: * `text` / `book` / `name` / `text_display`：一条就是一个独立字符串，切到哪一刀
#: 都不影响别条 —— 实测的 24,876 字结局成书（90 条）与 20,446 字 /1,642 条的同名物品
#: 组都属于这一类，不切就会一次吐 25k 字、超过 `max_tokens_oversize` 直接截断。
#: * **`face` 绝对不切**：告示牌一面 4 行必须同批 —— 宽度档（`sign_line`）与「4 槽等长
#: 数组」的整组校验都依赖四条同时在场，切了就是永远过不了三重校验。
#: * **`line_key` / `cmd_component` / `cmd_snbt` 绝对不切**：一行命令的全部字面量必须
#: 在同一批，`apply.rebuild_line()` 拿到残缺的字面量集合会把命令写坏（实测 `line[29]`
#: 一组 129 个字面量 / 3,511 字，正是这种）。
SPLIT_CARRIERS: frozenset = frozenset({"text", "book", "name", "text_display"})


def _splittable(group: Mapping[str, object]) -> bool:
    """该组能不能按字符切片（只有 `nbt_path` + 安全载体，且每一条都得满足）。"""
    rows = list(group["entries"])  # type: ignore[index]
    if not rows:
        return False
    for row in rows:
        loc = row.get("loc")
        if not isinstance(loc, Mapping):
            return False
        if str(loc.get("type") or "") != "nbt_path":
            return False
        if str(loc.get("carrier") or "") not in SPLIT_CARRIERS:
            return False
    return True


def _split_group(
    group: Mapping[str, object], batch_size: int, max_chars: int
) -> List[dict]:
    """把一个超限组按**原有 slot 顺序**连续切成若干片。

    每片 ≤ `batch_size` 条、≤ `max_chars` 字符，**保留原 `group_id`**。单条本身就超字符
    上限时无法再切（一条是原子的），那一片就让它超，交给 oversize 批去处理。
    """
    rows = list(group["entries"])  # type: ignore[index]
    chunks: List[List[Mapping[str, object]]] = []
    current: List[Mapping[str, object]] = []
    chars = 0
    for row in rows:
        size = len(str(row.get("original") or ""))
        if current and (len(current) >= batch_size or chars + size > max_chars):
            chunks.append(current)
            current, chars = [], 0
        current.append(row)
        chars += size
    if current:
        chunks.append(current)
    return [
        {"group_id": group["group_id"], "entries": chunk, "split": True}
        for chunk in chunks
    ]


def _pack_tight(
    expanded: Sequence[Mapping[str, object]],
    batch_size: int,
    max_chars: int,
    max_groups: Optional[int],
) -> List[dict]:
    """`plan_batches(tight=True)` 的装箱：字符多的先放、first-fit 塞进已开的批。

    与默认的「顺序贪心」只差装箱策略，三条上限（条数 / 字符 / 组数）与
    「同 `group_id` 不同批」的硬约束一个字没改：

    * 超限组（切片后仍超）**不进 first-fit**，各自单独成批并标 `oversize`；
    * 普通组按 `(-chars, -count, 原始序)` 稳定排序 —— 大块先放，小块后面才填得进缝；
    * 依次尝试已开的批（**先开先试**），三条上限都不破才放；都放不下才开新批。

    顺序贪心在「大块卡在中间」时会白开一批：`60/30/40/40/30`（上限 100）顺序装出来
    3 批（60+30 / 40+40 / 30），先大后小 first-fit 只要 2 批（60+40 / 40+30+30）。
    """
    cap = int(max_groups) if max_groups is not None else 0
    plain: List[Tuple[int, Mapping[str, object], int, int]] = []
    oversize: List[Mapping[str, object]] = []
    for index, group in enumerate(expanded):
        rows = list(group["entries"])  # type: ignore[index]
        count = len(rows)
        chars = sum(len(str(row.get("original") or "")) for row in rows)
        if count > batch_size or chars > max_chars:
            oversize.append(group)
        else:
            plain.append((index, group, count, chars))
    plain.sort(key=lambda item: (-item[3], -item[2], item[0]))

    bins: List[dict] = []
    for index, group, count, chars in plain:
        group_id = str(group.get("group_id") or "")
        for bin_ in bins:
            if cap > 0 and len(bin_["groups"]) >= cap:
                continue
            if bin_["count"] + count > batch_size or bin_["chars"] + chars > max_chars:
                continue
            if group_id in bin_["ids"]:
                continue
            bin_["groups"].append((index, group))
            bin_["count"] += count
            bin_["chars"] += chars
            bin_["ids"].add(group_id)
            break
        else:
            bins.append(
                {
                    "groups": [(index, group)],
                    "count": count,
                    "chars": chars,
                    "ids": {group_id},
                }
            )

    # 批内**还原成原始顺序**：排序只决定「哪些组同批」，不决定「谁先发」。
    # 外面有依赖位置的地方 —— 冒烟取样（批内前 2 条）、进度行、`batches.jsonl` ——
    # 都按「按图区从上往下的自然顺序」读；装箱顺带打乱会让取样组与日志一起漂。
    planned: List[dict] = []
    for bin_ in bins:
        ordered = [group for _, group in sorted(bin_["groups"], key=lambda pair: pair[0])]
        planned.append({"groups": ordered, "oversize": False})
    planned.extend({"groups": [group], "oversize": True} for group in oversize)
    return planned


def plan_batches(
    groups: Sequence[Mapping[str, object]],
    batch_size: int,
    max_chars: int,
    max_groups: Optional[int] = None,
    *,
    tight: bool = False,
) -> List[dict]:
    """按批预算的双约束切批，返回 `[{"groups": [...], "oversize": bool}, ...]`。

    逐组预判（`chars` 按**占位符保护前**的 `original` 计）：

    * 组自身条数 `> batch_size` 或字符数 `> max_chars` ⇒ 超限组（**严格大于**：
      恰好装满一批的组放得下，且切片产物「每片正好一批的量」不会被重新判超限）：
      - **可切片的载体**（`_splittable()`：`nbt_path` + `text`/`book`/`name`/`text_display`）
        先按 `_split_group()` 切成若干片，**每片仍算一个组**（`group_id` 原样保留），
        照常参与后面的装箱，不各占一个 oversize 批；
      - 切不动 / 不属于安全载体的（`face`、`line_key`、`cmd_component`、`cmd_snbt` …）
        ⇒ **单独成批、`oversize=True`**，先 flush 当前批再放入，绝不与任何组同批。
    * 否则当前批非空且（条数或字符数将超限）⇒ flush，以本组开新批；
    * **除上述安全载体外整组永不拆分**（等长数组与整组拒收都依赖它）。

    装箱时另有一条硬约束：**同一个 `group_id` 的两片绝不同批** —— 响应是按
    `group_id` 归档的（`by_id.setdefault`），同批出现两个同 id 的组会让第二片永远
    对不上而被判 `translate:shape`。

    `max_groups`：**一批最多几个组**。`batch_size` 限的是「条目数」，模型按
    **组**回包 —— 一条告示牌组只有 4 条、但仍是 1 组，于是 `batch_size=300` 能装出
    70+ 组的批，模型回包退化成「只回前几组」，`_repair_missing` 再补发，一次请求变成
    好几次。    `None` 或 `<= 0` 表示不限（老调用方 / 老配置零影响）。

    `tight`：装箱策略。默认（`False`）是按传入顺序贪心 —— 一个组放不下就 flush，绝不
    回头填前面的缝；`True` 走 `_pack_tight()`（大块先放 + first-fit），批数**只减不增**：
    三条上限不变、组一个不少、同 `group_id` 仍不同批，只是不再白开批。api 路线用它
    （少一批 = 少一次 HTTP），agent 路线保持默认（派工批数由 `agentplan` 定，且那边的
    顺序是给人看的派工单）。
    """
    # 第一步：把「可切且切得动」的超限组摊成若干片，和普通组一起进同一轮装箱 ——
    # 这样 25k 字成书切出来的 5 片能跟别的小组拼批，而不是各占一个批。
    expanded: List[Mapping[str, object]] = []
    for group in groups:
        rows = list(group["entries"])  # type: ignore[index]
        count = len(rows)
        chars = sum(len(str(row.get("original") or "")) for row in rows)
        # 判据用 **严格大于**（「超过一批的容量」才叫超限）：装箱侧的 flush 条件也是
        # `> batch_size`，恰好装满一批的组本来就放得下。用 `>=` 会让 `_split_group()`
        # 切出的「每片正好 batch_size 条」立刻被重新判成超限批 ——  的切片等于白做。
        if (count > batch_size or chars > max_chars) and _splittable(group):
            pieces = _split_group(group, batch_size, max_chars)
            if len(pieces) > 1:
                expanded.extend(pieces)
                continue
        expanded.append(group)

    if tight:
        return _pack_tight(expanded, batch_size, max_chars, max_groups)

    planned: List[dict] = []
    current: List[Mapping[str, object]] = []
    current_count = 0
    current_chars = 0
    current_ids: set = set()
    # `None` / `<= 0` ⇒ 不限；否则一批最多这么多个组（装箱侧用 `>=` 提前 flush，
    # 保证「装出来的批**不超过**上限」而不是「超了才切」）。
    group_cap = int(max_groups) if max_groups is not None else 0

    def flush() -> None:
        nonlocal current, current_count, current_chars, current_ids
        if current:
            planned.append({"groups": current, "oversize": False})
        current, current_count, current_chars = [], 0, 0
        current_ids = set()

    for group in expanded:
        rows = list(group["entries"])  # type: ignore[index]
        count = len(rows)
        chars = sum(len(str(row.get("original") or "")) for row in rows)
        if count > batch_size or chars > max_chars:
            # 切片后仍超限（组里有一条本身就超过字符上限，或该载体不可切）⇒ 只能单独走 oversize。
            flush()
            planned.append({"groups": [group], "oversize": True})
            continue
        group_id = str(group.get("group_id") or "")
        if current and (
            (group_cap > 0 and len(current) >= group_cap)
            or current_count + count > batch_size
            or current_chars + chars > max_chars
            or group_id in current_ids
        ):
            flush()
        current.append(group)
        current_count += count
        current_chars += chars
        current_ids.add(group_id)
    flush()
    return planned


# --------------------------------------------------------------------------
#  响应解析（两分支）
# --------------------------------------------------------------------------

_FENCE = "```"


def _strip_fences(text: str) -> str:
    """剥掉整行围栏（` ``` ` 或 ` ```json `），返回剩余正文（分支 ②）。"""
    lines = text.splitlines()
    if lines and lines[0].strip().startswith(_FENCE):
        lines = lines[1:]
    if lines and lines[-1].strip() == _FENCE:
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _first_object(text: str) -> str:
    """从第一个 `{` 起做括号配对，取第一个完整对象（跳过字符串与转义）。

    这里**只把 `"` 当字符串定界符**：模型回复是 JSON，单引号出现在前缀散文里
    （`Here's the JSON: {…}`）时若当成开引号，会把后面的 `{` 全吞掉，括号永远配不平。
    """
    start = text.find("{")
    if start < 0:
        raise ResponseShapeError("解析：响应里没有 JSON 对象")
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        ch = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    raise ResponseShapeError("解析：括号不配对的 JSON 片段")


def parse_content(content: str, use_response_format: bool) -> dict:
    """两分支：① 直接 `json.loads`；② 剥围栏后取首个完整 `{…}`。

    两分支结果都必须是 `{"groups": [...]}` 形状；失败即 `ResponseShapeError`
    （调用方落 `translate:shape` + `RESP_SHAPE`）。
    """
    text = "" if content is None else str(content)
    if use_response_format:
        candidate = text.strip()
    else:
        candidate = _first_object(_strip_fences(text))
    if not candidate:
        raise ResponseShapeError("解析：响应 content 为空")
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise ResponseShapeError(f"解析：content 不是合法 JSON（{exc}）") from exc
    if not isinstance(parsed, Mapping):
        raise ResponseShapeError("解析：content 顶层必须是 JSON 对象")
    if not isinstance(parsed.get("groups"), list):
        raise ResponseShapeError("解析：顶层缺失 groups 数组")
    return dict(parsed)


# --------------------------------------------------------------------------
#  HTTP、超时、代理与重试
# --------------------------------------------------------------------------


def _sleep(seconds: float) -> None:
    """退避等待。**用例把它替换成空实现**，测试绝不真睡。"""
    import time  # noqa: PLC0415 - 只有真实发送才需要

    time.sleep(max(0.0, float(seconds)))


def _backoff(attempt: int) -> float:
    """`min(0.5 * 2**attempt, 8.0)`（退避公式）。"""
    return min(0.5 * (2**attempt), 8.0)


#: 读超时兜底（配置缺失或形态不合规时用；`config.SCHEMA` 已保证正常配置不会走到）。
TIMEOUT_DEFAULT = 240.0
#: 超限批读超时兜底（与 `config.default.json` 的 600 一致）。
#:
#: 依据：`max_tokens_oversize = 32768`，按实测 ~58 tok/s 要 ≈ 565 s，600 s 只留 1.06
#: 倍余量 —— 这是**有意贴着实测值放**的：`32768` 已经把单次输出钉死，超时再放大只是
#: 让失败的批多等，不会让本装不下的内容变得装得下（「配对」原则）。
OVERSIZE_TIMEOUT_DEFAULT = 600.0


def _read_timeout(cfg: Mapping[str, object], oversize: bool = False) -> float:
    """`timeout` 是 `[连接, 读]` 两元素数组；`urllib` 只有单一超时 ⇒ 取**读超时**。

    取舍：连接超时更短（6s）本是防「握手挂死」，但 `urlopen` 的 timeout 同时约束
    连接与读，取小值会让慢批必然超时、取大值只是更耐心。批请求的瓶颈是生成而非
    握手，故取 `timeout[1]`（起 240s）；连接层失败由操作系统与 DNS 超时兜底。

    端点**不流式返回**，首字节在整段生成完成后才到，`opener.open(timeout=)`
    因此实际等价于「整批生成时长上限」。常规批用 `timeout[1]`（起 240 s），单组
    超限批用 `timeout_oversize`（起 600 s）。两者都只约束**单次请求**，不随批内
    条数线性放大。

    超时值与 `max_tokens` **配对**才有意义 —— `max_chars_per_batch=12000`
    的源文约 6,000 输出 token，按实测 58 tok/s 要 ≈103 s；`max_tokens_batch=16384`
    打满要 282 s，故 240 s（覆盖到约 13.9k token，现实批 ~7,700 token 有 3 倍余量）；
    `max_tokens_oversize=32768` 按同速率要 ≈565 s，故 oversize 档给 600 s。
    """
    if oversize:
        value = cfg.get("timeout_oversize")
        if _is_number(value) and float(value) > 0:  # type: ignore[arg-type]
            return float(value)  # type: ignore[arg-type]
        return OVERSIZE_TIMEOUT_DEFAULT
    value = cfg.get("timeout")
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return float(value[1])  # type: ignore[arg-type]
    return TIMEOUT_DEFAULT


def _workers_of(cfg: Mapping[str, object]) -> int:
    """并发路数 = `config["concurrency"]`，下限 1。

    `config.load()` 已把该键补齐并把 `<= 0` 夹成 1；这里再兜一次是为了让直接构造
    `cfg` 的调用方（自测 / 冒烟脚本）也安全 —— 一条 `max(1, ...)` 比一次
    `ThreadPoolExecutor(max_workers=0)` 的 `ValueError` 便宜得多。
    """
    value = cfg.get("concurrency", config.DEFAULT_CONCURRENCY)
    try:
        workers = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        workers = config.DEFAULT_CONCURRENCY
    return max(1, workers)


def _max_groups_of(cfg: Mapping[str, object]) -> int:
    """一批最多几个组 = `config["max_groups_per_batch"]`；`0` / 取不到 ⇒ 用兜底常量。

    `config.load()` 已补齐该键并保证是正整数；这里再兜一次是为了让直接构造 `cfg`
    的调用方（自测 / 冒烟脚本）也安全。**不做 `or` 链**：`0` 在这里的语义是
    「没配」，而不是合法上限（合法下限是 1）。
    """
    value = cfg.get("max_groups_per_batch", config.DEFAULT_MAX_GROUPS)
    try:
        limit = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        limit = config.DEFAULT_MAX_GROUPS
    return limit if limit > 0 else config.DEFAULT_MAX_GROUPS


def _progress_line(
    index: int,
    total: int,
    *,
    groups: int,
    success: int,
    outcome: Mapping[str, object],
    batch_seconds: float,
    elapsed: float,
    workers: int = 1,
) -> None:
    """往 **stderr** 打一行批进度（`flush=True`，不等缓冲区攒满）。

    形态：`[12/91] 3.2s 32组 成功30/失败2 attempts=2 workers=12 累计38.4s`，
    失败批在行尾补首条 `why`（截 60 字符）—— 一眼能看出是「模型只回了一半」还是「端点 429」。

    补 `attempts=`（本批**真实请求数**，含缺组补发与硬超宽重出）与
    `workers=`（当前并发路数，降并发后会变）。这两个数是「一批为什么慢」的唯一线索：
    以前只看得到耗时，看不出「是模型退化还是自己在补发/重出」。

    为什么是 stderr 而不是 stdout：进度是**给人看的临时信息**，而 stdout 上那一行
    「translate：组 … / 译文 …」是给脚本和验收对照的固定摘要，两者混在一起会让
    「把输出 grep 一下」变得不可靠。`2>/dev/null` 关掉进度也是最自然的需求。
    `flush=True`：重定向到文件时若走缓冲，进度就失去意义（实测一轮十几分钟）。
    """
    failures = outcome.get("failures") or []
    line = (
        f"[{index}/{total}] {batch_seconds:.1f}s {groups}组 "
        f"成功{success}/失败{len(failures)} "
        f"attempts={int(outcome.get('requests') or 0)} workers={int(workers)} "
        f"累计{elapsed:.1f}s"
    )
    if failures:
        why = str(failures[0].get("why") or "")  # type: ignore[union-attr]
        line += f" · {why[:60]}"
    with _LOG_LOCK:
        print(line, file=sys.stderr, flush=True)


def _is_number(value: object) -> bool:
    """`int` / `float` 且不是 `bool`（与 `config._is_number` 同口径，此处独立一份不入循环依赖）。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# --------------------------------------------------------------------------
# 观测落盘（`lists/net.jsonl` / `lists/batches.jsonl`）
# --------------------------------------------------------------------------

#: 一请求一行（**追加**）。字段集固定，见 `_Observability.observe()`。
NET_LOG = "lists/net.jsonl"

#: 每批 start / land 两行（**追加**），`batch` 字段配对。
BATCH_LOG = "lists/batches.jsonl"

#: `round` 行允许调用方补充的字段（白名单）。刻意只收标量与计数 ——
#: 观测文件是产物、会被贴进报告，不能混进路径、堆栈、请求体。
_ROUND_EXTRA_KEYS = ("groups", "batches", "degraded_batches", "stage")

#: `translate --backend agent` 的派工清单（首行 meta + 一行一组，超长组按 `part` 拆行）。
#: **整文件重写**，不是追加 —— 每一次都必须完全取代上一轮，否则旧组会变成幽灵。
AGENT_BATCHES_FILE = "lists/agent-batches.jsonl"

#: `translate --backend agent` 的译文清单（一行一条：`uid` / `translation`）。
#: 主 Agent 只追加写这个文件；同 uid 后写覆盖（补翻就是追加一行，不改旧行）。
#: 逐批的 `batch-<n>.translated.jsonl` 在 `AGENT_DISPATCH_DIR` 下，读取时合并
#: （总清单最后读、覆盖同 uid 的派工行）。
AGENT_TRANSLATIONS_FILE = "lists/agent-translations.jsonl"

#: 逐批「指派文件」目录：每批一份 `batch-<n>.md`（模板 + 本批条目，可整份交给子代理）
#: 与一份 `batch-<n>.translated.jsonl`（子代理的回填口）。
#: `.md` **不再整目录清空**：没有对应回填文件的批视为**在途**，
#: 既不删也不重写；有回填文件的批移入 `archive/<本轮时间戳>/`（保留可查）。
#: 批号**单调分配**，从 `max(上次 last_batch, 目录里最大批号) + 1` 起编，永不复用于不同内容。
#: `*.translated.jsonl` **不清**（那是输入）。
AGENT_DISPATCH_DIR = "lists/agent-dispatch"

#: 旧批指派单归档目录（`ARCHIVE/<时间戳>/batch-<n>.md`）。
#:
#: 为什么归档而不是删：派工单里印着本轮的系统提示与术语快照，事后要回答「这批是哪个
#: 模板派出去的、术语表哪一版」只能靠它。归档不占批号（批号由 `last_batch` 单调推）。
AGENT_ARCHIVE_DIR = "lists/agent-dispatch/archive"

#: `batch-<n>.md` 的批号解析（只认这一种命名，别的 `*.md` 一律不碰）。
_BATCH_MD_RE = re.compile(r"^batch-(\d+)\.md$")

#: `batch-<n>.translated.jsonl` 的批号解析 —— 回填时据此取该批的派工序列做 `n` 校验。
_BATCH_JSONL_RE = re.compile(r"^batch-(\d+)\.translated\.jsonl$")

#: 回填里「没有被消费」的行（抄错 uid / n 与 uid 不对应 / 缺 n / 重复行）。
#: 每轮重写；没有这种行就删掉 —— 它在，就说明有人抄错了，先看它再重发。
AGENT_IGNORED_FILE = "lists/agent-ignored.tsv"

#: 批号水位（一行整数）。**不能只靠 `agent-plan.json`**：无待译组时计划文件会被删掉，
#: 水位随之丢失 ⇒ 批号回到 1，与目录里遗留的 `batch-1.translated.jsonl` 撞号，
#: 新单会被当成「已回填」立刻归档、什么也没派出去。所以水位单独落一份小文件。
AGENT_COUNTER_FILE = "lists/agent-dispatch/.last_batch"

#: 派工计划（**派生件**，每次导出整文件重写；无待译组时与清单一起删）。
#:
#: 为什么要单独一份：主 Agent 要据此决定「直接派 / 先问用户」并复述批数与耗时，
#: 而 `entries.json` 是大文件（实测 160 MB+），读它只为看几个数不划算。
#: 字段表见 `references/agent-backend.md`。
AGENT_PLAN_FILE = "lists/agent-plan.json"

#: 待译组清单（派生件，每轮整文件重写）：`group_id` / 缺失 uid / 原文首 40 字。
#:
#: 主 Agent 想回答「还剩几组、缺的是哪个 uid」时，以前只能去读 `entries.json`
#: （实测 160 MB+）—— 而那是明令禁止的。这份文件把它变成一行一组的小表。
AGENT_WAITING_FILE = "lists/agent-waiting.tsv"

#: 派工清单的**单行字符上限**。读取侧（Agent 的 Read 工具）按行截断在 2000 字符，
#: 这里留 200 字符余量 —— 超限必须拆行，否则子代理拿到的是半条 JSON：组行丢原文
#: （漏翻），超长组件行更可能是整段 `items` 没了。
AGENT_LINE_MAX = 1800

#: 派工单里**单条 item** 的紧凑形态上限。超过就退回 `indent=2` 多行 —— 读取侧仍是
#: 2000 字符/行，一条压成一行看着省事，真截断就是静默丢原文（漏翻还查不出来）。
DISPATCH_ITEM_LINE_MAX = 1500

#: 系统提示单独落这个文件，**不进 meta 行**：提示词本身 2000+ 字符，JSON 转义后
#: 塞进一行会被读取侧截断，砍掉的正是译风规则本身。顺带让子代理看到未转义的原样提示。
AGENT_SYSTEM_FILE = "lists/agent-system.txt"

#: 并发下 jsonl 追加的互斥锁。
#:
#: `_fetch_batch()` 跑在 `ThreadPoolExecutor` 的 worker 线程里，观测行也从那里写；
#: 没有锁时两个线程的 `write()` 可能交错成一个**半行**，而审计脚本是按行解析的
#: —— 半行的后果是「这一行的 JSON 读不出来」，比丢一行更糟。
#: 同一把锁也保护 `_progress_line`（虽然它目前只在主线程调用，但口径统一更省心）。
_LOG_LOCK = threading.Lock()


def _append_jsonl(path: pathlib.Path, record: Mapping[str, object]) -> None:
    """追加一行 JSON（整行写完再放锁；写失败只跳过 —— 观测不许打断翻译）。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(dict(record), ensure_ascii=False) + "\n"
        with _LOG_LOCK:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line)
    except OSError:
        return


def _proxy_mode_of(cfg: Mapping[str, object]) -> str:
    """代理**模式枚举**（`direct` / `proxy`）—— **绝不写地址**（同一条路子）。

    实测里代理地址常常带内网域名 / 端口 / 凭据片段，落进产物就等于泄露环境；
    要判断「这一轮是不是走了代理」，一个枚举加一个布尔就够了。
    """
    return "proxy" if cfg.get(config.PROXY_FIELD) is not None else "direct"


class _Observability:
    """请求级观测落盘器：`_send` 外层的 transport 包装回调。

    硬约束（一条都不能破）：

    * **不写 api_key**：密钥只在 `Authorization` 头里，本文件一行都不出现；
    * **不写代理地址**：只写 `proxy_mode` 枚举 + `proxied` 布尔；
    * **不写绝对路径**：只写 `net.jsonl` 这个产物相对名，行内不含任何路径；
    * **不进 `stats.json`**：`stats.COUNT_KEYS` 是 17 键封闭白名单，硬塞会当场炸
      （所以观测只走旁路 jsonl）。

    `usage` **原样落**（模型返回什么就写什么，不自己算 token）：
    汇总是消费方的事，工具一算就等于造数。`finish_reason` 同理原样落 ——
    「模型自己只回了几组」和「被 max_tokens 截断」事后全靠这一列分辨。

    线程模型：`observe()` 只**入内存缓冲**（worker 线程里不碰磁盘），
    `flush()` 在**主线程**按批序落盘。两条理由：

    1. worker 里一次磁盘写会明显拉长「主请求 → 缺组补发」之间的间隔，
       足以把请求顺序搅乱（实测：加了同步写之后，补发请求会排到下一批主请求之后）；
    2. 一行完整由「同一线程按顺序写」直接保证，不依赖锁的行为细节（锁仍保留，
       因为它同时保护进度行的 stderr 输出）。

    行类型两种：`event: "net"`（一请求一行，带 `at` / `run`）与 `event: "round"`
    （**每轮恰好一行**，由 `close()` 写，带本轮请求数与本轮 usage 合计）。
    只有前者时，文件只是「一串请求」—— 没有轮边界，事后算不出「哪一轮花了多少」。
    """

    def __init__(self, out_dir: pathlib.Path, cfg: Mapping[str, object]) -> None:
        self.path = pathlib.Path(out_dir) / NET_LOG
        self.workers = _workers_of(cfg)
        self.mode = _proxy_mode_of(cfg)
        self.proxied = self.mode == "proxy"
        #: 本轮标识与开局时刻（UTC，秒级）。**只进日志、不进任何缓存键**：
        #: 它唯一的用途是把同一轮的多行请求记录串起来 —— 没有它，`net.jsonl` 就是
        #: 一串无法归轮的行，事后算不出「哪一轮花了多少 token」。
        self.started = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        #: 从 `started` 推出（只取一次时间）⇒ 同一轮里 `started` 与 `run` 永远自洽。
        self.run_id = self.started[:19].replace("-", "").replace(":", "") + "Z"
        #: 三条 usage 计数累加（缺字段按 0，不猜）；`round` 行里落这一份。
        self.totals: Dict[str, int] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
        #: `close()` 只落一行 —— 正常收尾与异常兜底可能都想调它，这里挡住重复。
        self._closed = False
        #: 每线程「上一次请求体摘要 + 该链条上已经发了几次」—— 用来数**重试链**：
        #: `_send()` 的重试是**同一线程内连续**重发同一份 body，所以「连续相同摘要」
        #: 就是「上一次是同一次请求」。用全局字典会把「冒烟样本 == 首批内容」
        #: 这种合法重复误算成第 2 次尝试。
        self._local = threading.local()
        self._pending: List[dict] = []
        self.count = 0

    def _attempt_of(self, digest: str) -> int:
        last = getattr(self._local, "digest", "")
        count = int(getattr(self._local, "count", 0))
        count = count + 1 if digest and digest == last else 1
        self._local.digest = digest
        self._local.count = count
        return count

    def observe(self, record: Mapping[str, object]) -> None:
        attempt = self._attempt_of(str(record.get("digest") or ""))
        line = {
            "event": "net",
            #: 发生时刻与本轮 id：**没有这两列就无法归轮**。现场 `net.jsonl` 曾经
            #: 76 行、无时间戳、mtime 恒等于某一刻，于是「21:20 / 21:31 两轮到底发了
            #: 多少请求」谁也答不上来。
            "at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "run": self.run_id,
            "attempt": attempt,
            "status": str(record.get("status") or ""),
            "error": str(record.get("error") or ""),
            "dur": round(float(record.get("dur") or 0.0), 3),
            "timeout": float(record.get("timeout") or 0.0),
            "workers": self.workers,
            "proxy_mode": self.mode,
            "proxied": self.proxied,
            # 请求体 UTF-8 字节数（可复现、与端点无关）；响应大小不进日志，见类文档。
            "bytes": int(record.get("bytes") or 0),
            # 原样落；缺就是 `null`，不补零、不估算。
            "usage": record.get("usage"),
            #: `finish_reason` 原样落（`stop` / `length` / 空）。
            # 「模型自己只肯回几组」与「被 max_tokens 截断」是两种完全不同的病，
            # 事后只有这一列能分辨；失败请求（无响应）留空串，不臆造。
            "finish_reason": str(record.get("finish_reason") or ""),
        }
        usage = record.get("usage")
        if isinstance(usage, Mapping):
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                value = usage.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    self.totals[key] += value
        with _LOG_LOCK:
            self._pending.append(line)
            # QA 观察 2：计数挪进锁内 —— `+=` 是「读-改-写」，16 并发下理论上可丢计数，
            # 而 `counts.requests` 现在是要写进 CLI 与 `land.requests` 的真口径。
            self.count += 1

    def flush(self) -> None:
        """把缓冲区按顺序落盘（幂等；写失败只跳过）。"""
        with _LOG_LOCK:
            pending, self._pending = self._pending, []
        if not pending:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with _LOG_LOCK:
                with self.path.open("a", encoding="utf-8") as handle:
                    for line in pending:
                        handle.write(json.dumps(line, ensure_ascii=False) + "\n")
        except OSError:
            return

    def close(self, summary: Mapping[str, object]) -> None:
        """落盘缓冲，再追加**恰好一行**轮次汇总（`event: "round"`）。

        为什么必须有这一行：请求行只回答「这一次请求怎么样」，回答不了「这一轮总共
        花了多少、发了几次、成没成」。缺了轮边界，事后只能靠 mtime 猜，而 mtime 只
        记最后一次写 —— 现场就是这样丢掉两轮的。

        `requests` 取 `self.count`（真实请求数，与 `counts.requests` 同源），
        `usage` 取 `observe()` 累加的三条计数。**agent 后端也要调**：那一轮一条线上
        请求都没发，`requests=0` 本身就是结论（「这轮没花钱」），不留痕反而像漏记。

        只收白名单里的补充字段，避免把带路径 / 带堆栈的东西写进产物。重复调用只写一行。
        """
        if self._closed:
            return
        self._closed = True
        self.flush()
        line: Dict[str, object] = {
            "event": "round",
            "at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "run": self.run_id,
            "started": self.started,
            "backend": str(summary.get("backend") or ""),
            "ok": bool(summary.get("ok", True)),
            "requests": int(self.count),
            "usage": dict(self.totals),
        }
        for key in _ROUND_EXTRA_KEYS:
            if key in summary:
                line[key] = summary[key]
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with _LOG_LOCK:
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(line, ensure_ascii=False) + "\n")
        except OSError:
            return


def _observed_sender(
    sender: Callable[[dict, float], dict], observe: Optional[_Observability]
) -> Callable[[dict, float], dict]:
    """把 transport 包一层：每个**线上请求**记一行 `net.jsonl`，其余语义原样透传。

    包在 transport 外层而不是 `_send` 里：`_send` 只管 429/5xx 的重试语义，
    而观测要的是「这次真的发了 / 失败在哪个异常类型 / 耗时 / 响应 usage」——
    那些只有 transport 这一层看得到。重试链每失败一次也会各记一行，
    `attempt` 按请求体摘要累计（同一请求体的第二次尝试 ⇒ `attempt=2`）。
    """
    if observe is None:
        return sender

    def send(body: Mapping[str, object], timeout: float) -> dict:
        raw = json.dumps(dict(body), ensure_ascii=False).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()[:16]
        started = time.monotonic()
        try:
            response = sender(dict(body), timeout)  # type: ignore[arg-type]
        except Exception as exc:  # noqa: BLE001 - 只记录，重试/分类交给 `_send`
            observe.observe(
                {
                    "digest": digest,
                    "status": "error",
                    # 只记**异常类型名**：异常正文可能带代理地址 / 主机名。
                    "error": type(exc).__name__,
                    "dur": time.monotonic() - started,
                    "timeout": timeout,
                    "bytes": len(raw),
                }
            )
            raise
        usage = response.get("usage") if isinstance(response, Mapping) else None
        observe.observe(
            {
                "digest": digest,
                "status": "ok",
                "dur": time.monotonic() - started,
                "timeout": timeout,
                "bytes": len(raw),
                "usage": usage,
                #: 这一批到底是模型自己收了（`stop`）还是被截断（`length`）。
                # 取 `choices[0].finish_reason`，与 `_content_of()` 同一口径。
                "finish_reason": _content_of(response)[1],
            }
        )
        return response  # type: ignore[return-value]

    return send


class _BatchLog:
    """批级观测（`lists/batches.jsonl`）：每批 **start / land 两行**，按 `batch` 配对。"""

    def __init__(self, out_dir: pathlib.Path) -> None:
        self.path = pathlib.Path(out_dir) / BATCH_LOG

    def start(self, index: int, *, groups: int, pending: int, oversize: bool) -> None:
        _append_jsonl(
            self.path,
            {
                "event": "start",
                "batch": int(index),
                "groups": int(groups),
                "pending": int(pending),
                "cached": int(groups) - int(pending),
                "oversize": bool(oversize),
            },
        )

    def land(
        self,
        index: int,
        *,
        success: int,
        dur: float,
        failures: int,
        requested: int,
        returned: Optional[int],
        requests: int,
    ) -> None:
        _append_jsonl(
            self.path,
            {
                "event": "land",
                "batch": int(index),
                "success": int(success),
                "failures": int(failures),
                "dur": round(float(dur), 3),
                "requested": int(requested),
                # `None` = 没走到解析（请求就挂了），如实写 null，不当 0。
                "returned": None if returned is None else int(returned),
                "requests": int(requests),
            },
        )


def _build_opener(proxy: object) -> "urllib.request.OpenerDirector":
    """`proxy is None` ⇒ `ProxyHandler({})` 显式空构造 = **直连**。

    关键点：`urllib` 默认会读 `HTTP_PROXY` / `HTTPS_PROXY` 等环境变量。只有显式传
    一个**空映射**的 `ProxyHandler` 才会把这条继承链掐断；不传 handler 或传
    `ProxyHandler()` 仍然会继承环境代理，那不是「直连」。
    """
    if proxy is None:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    address = str(proxy)
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": address, "https": address})
    )


def http_transport(cfg: Mapping[str, object]) -> Callable[[dict, float], dict]:
    """构造真实 transport：`(body, timeout) -> 响应 JSON`（用例注入假 transport）。"""
    api_key = str(cfg.get(config.API_KEY_FIELD) or "")
    if not api_key:
        raise TranslateError(f"缺少 {config.ENV_API_KEY}")  # 双保险，不回显值
    url = f"{str(cfg['base_url']).rstrip('/')}/chat/completions"
    opener = _build_opener(cfg.get(config.PROXY_FIELD))

    def send(body: dict, timeout: float) -> dict:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with opener.open(request, timeout=float(timeout)) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise HttpStatusError(int(exc.code), str(exc.reason or "")) from exc
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ResponseShapeError(f"解析：响应不是合法 JSON（{exc}）") from exc

    return send


#: **快速型**网络错误 —— 立刻失败、但重试就有明显胜算的那几种。
#:
#: 出口抖动 / 代理掐连接 / 服务端提前关连接都属于这一类：换一条连接往往就好了，
#: 而它们的失败是**瞬间**的（不像超时要等到读超时上限），所以多给两次尝试很便宜。
#: **超时不在其中**（`TimeoutError` / `socket.timeout` 都是 `OSError` 但不在本表里，
#: `URLError(reason=超时)` 也不匹配）：超时已经等过一次完整读超时上限，
#: 再重试只是把「一批 240 秒」变成「三批 720 秒」，最后还是要失败 —— 直接失败更快。
_NET_ERRORS: Tuple[type, ...] = (
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
)


def _is_network_error(exc: BaseException) -> bool:
    """是否属于「快速型网络错误」（重置 / 中止 / 断管 / 半截响应）。"""
    if isinstance(exc, _NET_ERRORS):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, _NET_ERRORS):
        return True
    # `http.client.IncompleteRead` 是「声明了这么长、实际只收到一半」—— 服务端 / 中间设备
    # 掐断连接的典型表现，与 BrokenPipe 同类。
    return isinstance(exc, http.client.IncompleteRead)


def _retryable(exc: Exception) -> bool:
    """可重试的异常：HTTP 429 / 5xx，以及传输层的快速型网络错误。

    其它 4xx（鉴权 / 参数错）立即失败 —— 重试只会重复收费。
    """
    if isinstance(exc, HttpStatusError):
        return exc.status == 429 or 500 <= exc.status < 600
    return _is_network_error(exc)


def _send(
    transport: Callable[[dict, float], dict],
    body: Mapping[str, object],
    timeout: float,
    retries: int,
) -> dict:
    """发一次请求，按退避策略对 429 / 5xx 重试，最多 `retries` 次额外尝试。

    **网络类另给 `retries + 2` 的额度**。原因是这两类失败的「胜率」和代价都不同：

    * 429 / 5xx 是端点明确说「等会儿再来」，按配置的 `retries` 走；
    * 连接被掐断是**本地出口 / 中间设备**的问题，端点无辜，且失败是瞬时的 ——
      实测现场里 `retries=2` 撞上连续三次重置就整批失败，加两次几乎不花时间。

    两份额度**分开计数**：一次网络抖动不该吃掉 429 的重试预算，反之亦然。
    """
    http_attempt = 0
    net_attempt = 0
    http_limit = max(0, int(retries))
    net_limit = http_limit + 2
    while True:
        try:
            return transport(dict(body), timeout)
        except Exception as exc:  # noqa: BLE001 - 分类后决定重试或抛出
            if _is_network_error(exc):
                if net_attempt >= net_limit:
                    raise
                _sleep(_backoff(net_attempt))
                net_attempt += 1
                continue
            if not _retryable(exc) or http_attempt >= http_limit:
                raise
            _sleep(_backoff(http_attempt))
            http_attempt += 1


# --------------------------------------------------------------------------
#  组级缓存（sqlite，只存整组译文）
# --------------------------------------------------------------------------

_CACHE_DDL = """CREATE TABLE IF NOT EXISTS grp (
  key TEXT PRIMARY KEY,
  group_id TEXT NOT NULL,
  payload TEXT NOT NULL,
  model TEXT,
  prompt_version TEXT,
  glossary_hash TEXT,
  created_at TEXT
)"""

#: **原文级**译文表（与组级 `grp` 并存，互不替代）。
#:
#: 动机：`grp` 按「整组内容」算键 —— 一组告示牌里换掉一行，整组键就变，剩下三行同原文
#: 也要重发重付。这张表按 `(原文, 显示位宽档)` 记单条译文，凑满**整组**时直接回填、
#: 一个请求都不发。
#:
#: `prompt_version` / `glossary_hash` **必须**参与命中过滤：这两者变了，旧译文可能违反
#: 新术语表（会拒收 ⇒ 白跑一整轮），宁可不用。
_ORIG_DDL = """CREATE TABLE IF NOT EXISTS orig (
  orig TEXT NOT NULL,
  width TEXT NOT NULL,
  prompt_version TEXT,
  model TEXT,
  glossary_hash TEXT,
  translation TEXT NOT NULL,
  updated_at TEXT,
  PRIMARY KEY (orig, width)
)"""


def _open_cache(path: pathlib.Path) -> "sqlite3.Connection":
    """打开 / 建表；`cache.sqlite` 是旁路文件（删掉不影响重放）。"""
    connection = sqlite3.connect(str(path))
    connection.execute(_CACHE_DDL)
    connection.execute(_ORIG_DDL)
    connection.commit()
    return connection


#: 跨版本缓存保留几代（含当前版本）。`cache.sqlite` 是排查与复盘的现场，**不无差别清空**；
#: 但 `grp` 的键含 `prompt_version`，每升一版同组就多一行永远命中不了的旧行，长此以往
#: 才是无谓堆积。所以只保留最近几代（当前 + 上一版，够做「这版为什么变差」的对照），
#: 更早的才删。`orig` 主键是 `(orig, width)`、**不含版本**，写时覆盖不增行，不参与清理
#: —— 早期按版本删它反而会在升版首跑时把上一版原文表清空，纯损失。
#: 想更保守就调大这个数（当前版本永远保留，调大只是多留几代对照）。
CACHE_KEEP_VERSIONS = 2


def _cache_prune(connection: "sqlite3.Connection", cfg: Mapping[str, object]) -> int:
    """清掉 `grp` 里**最旧几代**的缓存行，返回删除条数。

    保留集合 = 当前 `prompt_version` + 按最后写入顺序（`MAX(rowid)`）补足到
    `CACHE_KEEP_VERSIONS` 代。只按版本清、**不按 `model`**：换模型是可逆的日常操作，
    切回去还要用回旧行。`PRAGMA optimize` 顺手让查询计划落盘；不做 `VACUUM` ——
    那会把整个文件重写一遍，收益不值。
    """
    version = str(cfg.get("prompt_version") or PROMPT_VERSION)
    rows = connection.execute(
        "SELECT prompt_version, MAX(rowid) FROM grp"
        " WHERE prompt_version IS NOT NULL GROUP BY prompt_version"
        " ORDER BY MAX(rowid) DESC"
    ).fetchall()
    keep = {version}
    for old, _ in rows:
        if len(keep) >= CACHE_KEEP_VERSIONS:
            break
        keep.add(str(old))
    drop = [str(old) for old, _ in rows if str(old) not in keep]
    if not drop:
        return 0
    placeholders = ",".join("?" * len(drop))
    cursor = connection.execute(
        f"DELETE FROM grp WHERE prompt_version IN ({placeholders})", drop
    )
    removed = cursor.rowcount or 0
    if removed:
        connection.execute("PRAGMA optimize")
        connection.commit()
    return removed


def _cache_key_of(
    group_entries: Sequence[Mapping[str, object]],
    prompt_version: str,
    model: str,
    glossary_hash: str,
) -> str:
    """组级缓存键：**只调** `entries.group_cache_key`，本模块不另写一份。"""
    return entries.group_cache_key(group_entries, prompt_version, model, glossary_hash)


def _decode_cached(
    raw: object, group_entries: Sequence[Mapping[str, object]]
) -> Optional[Dict[str, Optional[str]]]:
    """把缓存里的 `payload` 解成 `uid → 译文`；结构不符 / uid 集合不符 ⇒ `None`。"""
    try:
        decoded = json.loads(raw)  # type: ignore[arg-type]
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(decoded, list):
        return None
    restored: Dict[str, Optional[str]] = {}
    for item in decoded:
        if not isinstance(item, list) or len(item) != 2:
            return None
        uid, value = item
        if not isinstance(uid, str):
            return None
        if isinstance(value, list):
            if len(value) != 1:
                return None
            value = value[0]
        if value is not None and not isinstance(value, str):
            return None
        restored[uid] = value
    if set(restored) != {str(entry.get("uid")) for entry in group_entries}:
        return None  # 与本组 uid 集合不一致 ⇒ 视为未命中并重请求
    return restored


def _cache_lookup(
    connection: "sqlite3.Connection",
    key: str,
    group_entries: Sequence[Mapping[str, object]],
) -> Optional[Dict[str, Optional[str]]]:
    """整组命中 ⇒ 返回 `uid → 译文`；uid 集合不符视为未命中。

    单键版本（自测与零散调用用）。批量路径走 `_cache_prefetch()` —— 一轮几千组时
    逐组 `SELECT` 本身就是「每轮固定开销」里可观的一块。
    """
    row = connection.execute("SELECT payload FROM grp WHERE key = ?", (key,)).fetchone()
    if not row:
        return None
    return _decode_cached(row[0], group_entries)


#: 一次 `SELECT ... IN (?)` 最多塞多少个键（SQLite 默认变量上限是 999）。
_CACHE_SELECT_CHUNK = 500


def _cache_prefetch(
    connection: "sqlite3.Connection",
    keyed: Mapping[str, Sequence[Mapping[str, object]]],
) -> Dict[str, Optional[Dict[str, Optional[str]]]]:
    """**一次**把本轮全部组键取回，再在内存里逐键判命中。

    以前是「每组一次 `SELECT`」：实测 5,675 组 ⇒ 5,675 次跨 SQLite 调用 + 5,675 次
    `json.loads`（解析量无法省，跨调用可以）。这里按 `_CACHE_SELECT_CHUNK` 分块查询
    （SQLite 的变量数有上限），结果语义与 `_cache_lookup()` 逐键完全相同 ——
    同一条 `_decode_cached()`，不另写一份判据。
    """
    keys = [str(key) for key in keyed]
    if not keys:
        return {}
    found: Dict[str, object] = {}
    for start in range(0, len(keys), _CACHE_SELECT_CHUNK):
        chunk = keys[start : start + _CACHE_SELECT_CHUNK]
        placeholders = ",".join("?" for _ in chunk)
        rows = connection.execute(
            f"SELECT key, payload FROM grp WHERE key IN ({placeholders})", chunk
        ).fetchall()
        for key, payload in rows:
            found[str(key)] = payload
    return {key: _decode_cached(found.get(key), keyed[key]) for key in keys}


def _cache_store(
    connection: "sqlite3.Connection",
    key: str,
    group_id: str,
    landed: Mapping[str, Optional[str]],
    cfg: Mapping[str, object],
    glossary_hash: str,
) -> None:
    """整组回填成功后写缓存：`[[uid, [text|null]], ...]`（只存整组，不存单条）。"""
    payload = [[uid, [text]] for uid, text in landed.items()]
    connection.execute(
        "INSERT OR REPLACE INTO grp "
        "(key, group_id, payload, model, prompt_version, glossary_hash, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            key,
            group_id,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            str(cfg["model"]),
            str(cfg["prompt_version"]),
            glossary_hash,
            datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        ),
    )
    connection.commit()


#: `orig` 表一次 `SELECT` 塞多少对 `(orig, width)`（每对占 2 个变量 ⇒ 500 < 999）。
_ORIG_SELECT_CHUNK = 200


def _orig_width_key(entry: Mapping[str, object]) -> str:
    """原文表的「显示位宽档」：`hints.width`（+ 逐实例 `hints.width_px`）。

    `width` 已是档位名（`sign` / `book` / `text_display` …），`width_px` 是逐实例像素
    覆盖，两者一起才能保证「同一串原文放在不同显示位不会串译文」。取不到一律 `none`，
    与 `_width_issue()` 的口径同源。
    """
    hints = entry.get("hints")
    if not isinstance(hints, Mapping):
        return "none"
    width = str(hints.get("width") or "none")
    px = hints.get("width_px")
    if isinstance(px, int) and not isinstance(px, bool) and px > 0:
        return f"{width}|{px}"
    return width


def _orig_prefetch(
    connection: "sqlite3.Connection",
    wanted: Sequence[Tuple[str, str]],
    prompt_version: str,
    model: str,
    glossary_hash: str,
) -> Dict[Tuple[str, str], str]:
    """一次取回本轮全部原文键的译文（键 = `(原文, 位宽档)`）。

    与 `_cache_prefetch()` 同一纪律：分块一次取回，不在循环里逐条 `SELECT`。
    只认**当前提示词版本 + 当前模型 + 当前术语表哈希**的行（见 `_ORIG_DDL` 的注释）：
    换模型是「故意换一种译法」，这时复用旧模型的产出等于让配置变更静默失效。
    """
    pairs = list(dict.fromkeys(wanted))
    if not pairs:
        return {}
    found: Dict[Tuple[str, str], str] = {}
    for start in range(0, len(pairs), _ORIG_SELECT_CHUNK):
        chunk = pairs[start : start + _ORIG_SELECT_CHUNK]
        clauses = " OR ".join("(orig = ? AND width = ?)" for _ in chunk)
        params: List[object] = []
        for orig, width in chunk:
            params.extend([orig, width])
        params.extend([prompt_version, model, glossary_hash])
        rows = connection.execute(
            f"SELECT orig, width, translation FROM orig WHERE ({clauses}) "
            "AND prompt_version = ? AND model = ? AND glossary_hash = ?",
            params,
        ).fetchall()
        for orig, width, translation in rows:
            found[(str(orig), str(width))] = str(translation)
    return found


def _orig_store(
    connection: "sqlite3.Connection",
    group_entries: Sequence[Mapping[str, object]],
    landed: Mapping[str, Optional[str]],
    cfg: Mapping[str, object],
    glossary_hash: str,
) -> None:
    """整组校验通过、落 `translated` 时把**单条**译文写进 `orig` 表。

    只收「有原文」的条目（`parts` 在 schema 3 已不再落盘，它恒等于 `[original]`，
    守卫改成直接看 `original`），`None` 的空槽不写 —— 空槽不是「译文」，
    写进去会让下一轮把空槽误填成有字。
    """
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    rows: List[Tuple[object, ...]] = []
    for member in group_entries:
        original = str(member.get("original") or "")
        if not original:
            continue
        text = landed.get(str(member.get("uid")))
        if not isinstance(text, str) or not text:
            continue
        rows.append(
            (
                original,
                _orig_width_key(member),
                str(cfg["prompt_version"]),
                str(cfg["model"]),
                glossary_hash,
                text,
                now,
            )
        )
    if not rows:
        return
    connection.executemany(
        "INSERT OR REPLACE INTO orig "
        "(orig, width, prompt_version, model, glossary_hash, translation, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    connection.commit()


def _fill_from_orig(
    payload: Mapping[str, object],
    connection: "sqlite3.Connection",
    cfg: Mapping[str, object],
    glossary_hash: str,
) -> Tuple[int, int]:
    """**整组**命中 `orig` 表 ⇒ 就地填 `translated`，该组不进待发集合。

    粒度刻意选「整组」而不是「逐条」（这是原文级缓存启用后唯一安全的粒度）：

    * `_candidate_groups()` 是按 `status == todo` 重新聚组的，逐条填充会让一组告示牌
      只剩半个面的条目进请求 —— 模型看不到被填掉的那几槽，「非空槽数不变、只改断点」
      的规则当场失效；
    * 半组进请求还会按**子集**算缓存键，把 `grp` 表写成组键与子集键混住。

    两条整面判据（不过就整组不发、交给模型）：

    1. 组内**每条有原文**的待翻条目都必须命中；
    2. 组内译文换行合计必须等于原文换行合计（face 组的 V1 守恒，提前守住，否则
       填完了也会在 validate 被整组拒收）。

    返回 `(填充条数, 填充组数)`。
    """
    prompt_version = str(cfg["prompt_version"])
    pending_uids = {
        str(row.get("uid"))
        for row in payload["entries"]  # type: ignore[index]
        if row.get("status") == STATUS_TODO
        and _is_all_null(row.get("translation"))
        and str(row.get("original") or "")
    }
    if not pending_uids:
        return 0, 0
    by_group: Dict[str, List[Mapping[str, object]]] = {}
    for row in payload["entries"]:  # type: ignore[index]
        by_group.setdefault(str(row.get("group_id")), []).append(row)  # type: ignore[union-attr]
    wanted = [
        (str(row["original"]), _orig_width_key(row))
        for rows in by_group.values()
        for row in rows
        if str(row.get("uid")) in pending_uids
    ]
    hits = _orig_prefetch(
        connection, wanted, prompt_version, str(cfg.get("model") or ""), glossary_hash
    )
    if not hits:
        return 0, 0

    filled = 0
    done_groups = 0
    for members in by_group.values():
        with_text = [row for row in members if str(row.get("original") or "")]
        pending = [row for row in with_text if str(row.get("uid")) in pending_uids]
        if not pending:
            continue
        keys = [(str(row["original"]), _orig_width_key(row)) for row in pending]
        if any(key not in hits for key in keys):
            continue
        # 整面换行守恒：把「已翻的用现有译文、待填的用命中译文」一起算合计
        source_total = 0
        target_total = 0
        complete = True
        for row in with_text:
            source_total += str(row.get("original") or "").count("\n")
            key = (str(row["original"]), _orig_width_key(row))
            text = hits.get(key)
            if text is None:
                raw = row.get("translation")
                text = raw[0] if isinstance(raw, list) and raw else None
            if not isinstance(text, str):
                complete = False
                break
            target_total += text.count("\n")
        if not complete or source_total != target_total:
            continue
        for row in pending:
            if isinstance(row, dict):
                _land_entry(row, hits[(str(row["original"]), _orig_width_key(row))])
                filled += 1
        # 同组的空槽跟着整面一起「做完」：与组级缓存命中（`_land_cached`）逐字节同形态，
        # 写 `[null]`（face 组的刻意清空）。不写的话这些槽仍停在 `todo`，
        # 报告里「本轮回填条数」会比同组条目数少，看着像漏了几条。
        for row in members:
            if str(row.get("original") or ""):
                continue
            if row.get("status") != STATUS_TODO or not _is_all_null(row.get("translation")):
                continue
            if isinstance(row, dict):
                _land_entry(row, None)
                filled += 1
        done_groups += 1
    return filled, done_groups


# --------------------------------------------------------------------------
# 待翻集合与组聚合
# --------------------------------------------------------------------------


def _is_all_null(translation: object) -> bool:
    """`translation is None` 或**全 null**（`[null]` 视为未翻）。"""
    if translation is None:
        return True
    if isinstance(translation, list) and translation:
        return all(item is None for item in translation)
    return False


def _group_rows(rows: Iterable[Mapping[str, object]]) -> List[dict]:
    """按 `group_id` 聚合（组顺序 = 首条在 `entries.json` 的出现顺序；组内按 `slot` 升序）。"""
    grouped: Dict[str, List[Mapping[str, object]]] = {}
    for row in rows:
        grouped.setdefault(str(row.get("group_id")), []).append(row)
    groups: List[dict] = []
    for group_id, members in grouped.items():
        ordered = sorted(members, key=lambda item: int(item.get("slot") or 0))
        groups.append({"group_id": group_id, "entries": list(ordered)})
    return groups


#: `--only` 命中的组整组无可译文本时的明确回报前缀（不静默空跑）。
NO_TRANSLATABLE_TEXT = "无可译文本"


def _group_has_translatable_text(group: Mapping[str, object]) -> bool:
    """整组判据：组内**至少一条** `original` 非空 ⇒ 该组有可译文本。

    过滤粒度恒为**整组**：混合 `face` 组里「有原文槽 +
    空槽」的空槽随整组一起保留，绝不在此判据里逐条剔除，长译文才能分布到空槽。
    整组判据只有这一份实现，`_select_groups` 与 `--only`
    回报共用，避免两处口径漂移。
    """
    rows: Iterable[Mapping[str, object]] = group["entries"]  # type: ignore[assignment,index]
    return any(bool(str(row.get("original") or "")) for row in rows)


def _candidate_groups(
    payload: Mapping[str, object], only: Optional[Sequence[str]], agent: bool = False
) -> List[dict]:
    """前置：聚出「`status == todo` + `translation` 全 null」的候选组（过滤前）。

    `conf == "low"` 的条目**不进候选集合**（不派发、不花钱、不写回），
    口径由 `entries.conf_of()` 统一给出。`_select_groups` 与 `_no_text_hint` 都经本
    函数取候选，故两处自动一致，不另写第二份判定。

    `agent`：候选放宽到 `entries.REPLAY_FROM_TRANSLATE` 五种未完成状态，且**不再要求**
    `translation` 全 null —— `rejected` / `translate_failed` 的条目本来就带着上一轮译文。
    没有这两点，API 轮漏下来的条目在 agent 轮根本没有候选可挑（补翻链路会空转）。

    `only` 非空 ⇒ 先按 `uid` 找命中条目、**扩展到同 `group_id` 的全部条目**
    （重放组扩展），再在扩展后的组里筛条件。本函数只
    产出候选集合，整组过滤由 `_select_groups` 完成；`--only` 的「无可译文本」
    回报也复用它，以区分「命中但全空」与「根本没命中」。
    """
    rows = list(payload["entries"])  # type: ignore[index]
    allowed: Optional[set] = None
    if only:
        wanted = {str(uid) for uid in only}
        matched = [row for row in rows if str(row.get("uid")) in wanted]
        allowed = {str(row.get("group_id")) for row in matched}
        # 命中落在**别名组**上 ⇒ 把它的 primary 组一并纳入：别名组本身不发请求
        # （译文由 `_land_aliases()` 按位置抄），只挑别名等于「命中却无事可做」。
        allowed |= {
            str(row.get("dedup_of"))
            for row in matched
            if _dedup_role(row) == "alias" and row.get("dedup_of")
        }

    def _wanted(row: Mapping[str, object]) -> bool:
        if entries.conf_of(row) == "low":
            return False
        if agent:
            return row.get("status") in entries.REPLAY_FROM_TRANSLATE
        return row.get("status") == STATUS_TODO and _is_all_null(row.get("translation"))

    selected = [
        row
        for row in rows
        if _wanted(row) and (allowed is None or str(row.get("group_id")) in allowed)
    ]
    return _group_rows(selected)


def _select_groups(
    payload: Mapping[str, object], only: Optional[Sequence[str]], agent: bool = False
) -> List[dict]:
    """4 节待翻集合：候选组里**过滤掉「组内无任何一条 `original` 非空」的整组**。

    4 槽全空的 `face` 组（`why = face:empty-slot`）整组不进结果、不切批、不发请求；
    空槽状态保持 `todo` / `why = face:empty-slot` / `translation = null`，由全新
    `scan` 天然归一，**不改状态机**。`report.still_english` 只计 `status == todo`
    且 `original` 非空，故保持 `todo` 的空槽不计入「该翻未翻」，全量达标
    口径本就干净。混合 `face` 组整组保留，空槽随组参与整组请求与回填
    （长译文分布）。`only` 的组扩展语义不变。

    `agent`：只透传给 `_candidate_groups()`（见那里的状态 / 全 null 差异）。

    **不含去重过滤**：`dedup_role == "alias"` 的组仍在这里（它确实是「待翻」的），
    过滤在 `run()` 里由 `_split_dedup()` 完成 —— 那样 `--only` 的「无可译文本」回报
    与单测口径都还看得到完整候选集合。
    """
    candidates = _candidate_groups(payload, only, agent=agent)
    return [group for group in candidates if _group_has_translatable_text(group)]


def _dedup_role(row: Mapping[str, object]) -> str:
    """条目去重角色；字段缺失 / 非法值一律按 `primary`（兼容旧产物）。"""
    role = str(row.get("dedup_role") or "").strip()
    return role if role == "alias" else "primary"


def _split_dedup(
    groups: Sequence[dict],
) -> Tuple[List[dict], Dict[str, List[dict]]]:
    """按 `scan` 打的去重标记把候选组劈成 `(primary 组, {owner_gid: [别名组]})`。

    标记由 `dedup.mark()` 在 `scan` 末尾写入，**整组一致**：组内每条都是同一个 role，
    空槽也一起标（`_land_aliases()` 按位置 zip，槽少了会整组跳过）。所以这里可以只看
    首条判断整组角色，不必逐条分类。

    **owner 不在本轮候选里 ⇒ 别名组保留为 primary 自己翻**。这不是保守，是防死锁：
    owner 可能早已 `accepted` / `written`（不在 `translate` 的候选集合里），此时别名组
    一旦被丢掉就再没有任何人回填它 —— 它会永远停在 `todo`，`validate` 报「该翻未翻」、
    `verify` 报残留，而每轮 `translate` 都把它过滤掉，成永久漏翻。

    `_select_groups()` 本身不改语义（仍返回全部候选组），过滤只发生在 `run()` 里，
    避免 `--only` 的「无可译文本」回报与单测口径被打乱。
    """
    kept_gids: set = set()
    for group in groups:
        members = list(group["entries"])  # type: ignore[index]
        if not members or any(_dedup_role(member) != "alias" for member in members):
            kept_gids.add(str(group.get("group_id")))
    primaries: List[dict] = []
    aliases: Dict[str, List[dict]] = {}
    for group in groups:
        members = list(group["entries"])  # type: ignore[index]
        owner = ""
        if members and all(_dedup_role(member) == "alias" for member in members):
            owner = str(members[0].get("dedup_of") or "")
        if owner and owner in kept_gids:
            aliases.setdefault(owner, []).append(group)
            continue
        primaries.append(group)
    return primaries, aliases


def _alias_counts(aliases: Mapping[str, Sequence[dict]]) -> Dict[str, int]:
    """`{owner_gid: 别名组数}` —— 派工单里那行「另有 N 组同键别名」用它。"""
    return {owner: len(items) for owner, items in aliases.items() if items}


def _write_alias_unlanded(
    out_dir: pathlib.Path, rows: Sequence[Mapping[str, object]]
) -> pathlib.Path:
    """写 `lists/alias-unlanded.txt`：同键别名里本轮**没抄到**译文的槽。

    每行 `uid <TAB> group_id <TAB> 原文前 80 字`。这些条目保持 `todo`，不是失败 ——
    但「没抄到」必须可查：以前条数不一致就整组跳过、只打一行 message，于是
    `Green Life Drink` 那类组的别名永远停在 `todo`，靠下一轮人力补漏才发现。

    每轮重写（含空表）：留着上一轮的内容会让人以为这一轮还有漏抄。
    """
    lines = ["# 同键别名本轮没抄到译文（保持 todo）：uid\tgroup_id\t原文前 80 字"]
    for row in rows:
        original = str(row.get("original") or "").replace("\t", " ")
        lines.append(f"{row.get('uid')}\t{row.get('group_id')}\t{original}")
    path = pathlib.Path(out_dir) / "lists" / "alias-unlanded.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_agent_ignored(
    out_dir: pathlib.Path, rows: Sequence[Tuple[int, int, str, str, str]]
) -> pathlib.Path:
    """写 `lists/agent-ignored.tsv`：回填里**没有被任何条目消费**的行。

    每行 `批 <TAB> n <TAB> 给出的 uid <TAB> 期望 uid <TAB> 原因`，第 1 行是表头。
    这一列的用途很具体：子代理按行抄写时错位或抄错 uid，工具按 uid 归位，
    于是 `in the Nether` 拿到了「做关卡」的译文。行被静默吞掉时，执行者看到「清单还在」
    会以为「补一行就能终结」，实际上一条也没落 —— 所以必须留证据。

    **没有这种行就删文件**（不建空表）：它在，就说明有人抄错了。
    """
    path = pathlib.Path(out_dir) / AGENT_IGNORED_FILE
    if not rows:
        path.unlink(missing_ok=True)
        return path
    lines = ["# 回填里未被消费的行：批\tn\t给出的 uid\t期望 uid\t原因"]
    for batch, n, given, want, reason in rows:
        lines.append(f"{batch}\t{n if n else '-'}\t{given}\t{want or '-'}\t{reason}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_agent_waiting(
    out_dir: pathlib.Path,
    groups: Sequence[Mapping[str, object]],
    translations: Mapping[str, Optional[str]],
) -> pathlib.Path:
    """写 `lists/agent-waiting.tsv`：本轮过后**还没有译文**的组。

    每行 `group_id <TAB> 缺失 uid（逗号分隔） <TAB> 原文首 40 字`，第 1 行是表头。
    「缺失」的判据与 `_agent_ready()` 完全同源（`uid not in translations`）——
    两处各写一份判据，迟早会出现「派工单说缺、这份说齐」的对账事故。

    整文件重写（含空表，只留表头）：留着上一轮的内容会让人以为这一轮还缺着。
    组内**每个** uid 都有译文时（例如 V1 打回、但译文清单里还在），缺失列退化成
    全组 uid —— 该组仍是待译组，列一个空串等于把「为什么还留着」藏起来。
    """
    lines = ["# 本轮过后仍无译文的组：group_id\t缺失 uid（逗号分隔）\t原文首 40 字"]
    for group in groups:
        rows = list(group["entries"])  # type: ignore[index]
        uids = [str(row.get("uid")) for row in rows]
        missing = [uid for uid in uids if uid not in translations] or uids
        original = next(
            (str(row.get("original") or "") for row in rows if str(row.get("original") or "")),
            "",
        )
        original = original.replace("\t", " ").replace("\r", " ").replace("\n", " ")[:40]
        lines.append(f"{group.get('group_id')}\t{','.join(missing)}\t{original}")
    path = pathlib.Path(out_dir) / AGENT_WAITING_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _waiting_uids(
    groups: Sequence[Mapping[str, object]], translations: Mapping[str, Optional[str]]
) -> int:
    """待译组里**缺译文的条数**（摘要那一行的「缺 N 条 uid」）。"""
    total = 0
    for group in groups:
        for row in group["entries"]:  # type: ignore[index]
            if str(row.get("uid")) not in translations:
                total += 1
    return total


def _no_text_hint(
    payload: Mapping[str, object], only: Optional[Sequence[str]]
) -> Optional[str]:
    """`--only` 命中候选组、但这些组整组全空 ⇒ 返回明确回报文案。

    `only` 为空、或命中的候选组里至少一组有原文 ⇒ 返回 `None`（正常派发，
    或由 `run` 走「`--only` 未命中任何 todo 条目」分支），不误报「无可译文本」。
    """
    if not only:
        return None
    candidates = _candidate_groups(payload, only)
    if candidates and not any(_group_has_translatable_text(group) for group in candidates):
        return (
            f"{NO_TRANSLATABLE_TEXT}：--only 命中的组原文全为空槽"
            "（整组过滤），不发请求"
        )
    return None


# --------------------------------------------------------------------------
# agent 后端：读写两个本地清单，不调 API（`translate --backend agent`）
# --------------------------------------------------------------------------
#
# 与 api 路径只差**译文从哪来**：三重校验、占位符还原、宽度自检、按 uid 回填
# 全部复用既有链路。所以这里的假 sender 只做查表，一行校验都不写 —— 写在这里的
# 校验会与 `check_group_response()` 形成第二套判据，迟早两边结论相反。


def _dispatch_expectations(
    batches_path: pathlib.Path,
) -> Dict[int, List[str]]:
    """从派工清单复原 `{批号: [uid, ...]}`（顺序 = 派工单里条目的出现顺序）。

    为什么能复原：`batch-<n>.md` 与本文件**同源同序**（同一份 `user["groups"]`，
    同一个批号），所以第 k 条在两边是同一条。子代理回填行带 `n` 时，就靠这份序列
    校验「n 指的那条原文」与「它抄来的 uid」是不是同一条 —— 那类错位
    （`in the Nether` 拿到了「做关卡」的译文）正是抄错了行还按 uid 归位。

    读不出（文件不在 / 行坏）⇒ 返回空表，调用方退化成「只按 uid、不校验 n」，
    与旧产物一致，不报错。
    """
    table: Dict[int, List[str]] = {}
    try:
        lines = batches_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return table
    for no, line in enumerate(lines, 1):
        text = line.strip()
        if not text:
            continue
        try:
            record = json.loads(text)
        except json.JSONDecodeError:
            continue  # 派生件：坏了就当没有，不阻断回填
        if not isinstance(record, Mapping) or no == 1:  # 第 1 行是 meta
            continue
        try:
            batch = int(record.get("batch"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        bucket = table.setdefault(batch, [])
        for item in record.get("items") or []:
            if isinstance(item, Mapping):
                uid = item.get("uid")
                if isinstance(uid, str):
                    bucket.append(uid)
    return table


def load_agent_translations(
    path: pathlib.Path,
    skip_dispatch: bool = False,
) -> Tuple[Dict[str, Optional[str]], int, List[Tuple[int, int, str, str, str]]]:
    """读译文清单，返回 `(uid -> translation, 被覆盖的条数, 忽略行)`。

    读取顺序 = **`lists/agent-dispatch/*.translated.jsonl`（按文件名排序）→ 总清单**，
    同一 uid **总清单优先**：逐批指派时子代理只写自己那份，总清单是主 Agent 的修正层
    （补翻、改译文都追加到总清单，不必回头找 uid 落在哪一批）。

    * 文件不存在 ⇒ 跳过：首次跑的常态，不是错误；
    * 同一 uid 出现多次 ⇒ **后写覆盖**（补翻就是追加一行，不改旧行），第二个返回值
      就是被覆盖的条数（汇总行用它报「覆盖」）；同批内的重复行同时记一条「后行覆盖」；
    * 多余 uid（清单里有、候选里没有）不算错，忽略 —— 那是上一轮补翻的残留；
    * 坏行**带文件名 + 行号报错**，不静默跳过：跳过等于假装已翻，`validate` 会把锅算到别处。

    **`n` 校验**：逐批派工文件里的行若带 `n`，按 `n` 定位该条，再核对
    `uid` 是否与派工单第 `n` 条一致；不一致 / `n` 越界 / `n` 不是整数 ⇒ **不进任何槽**，
    记进第三个返回值（`批, n, 给出的 uid, 期望 uid, 原因`）。同一文件里只要有一行带
    `n`，整批按严格模式处理：缺 `n` 的行也记忽略（混用说明抄写口径已经乱了）。
    没有 `n` 的旧格式行仍按 uid 接受；**拿不到该批派工序列时不校验**（旧产物 / 单文件场景）。

    第三个返回值由调用方写成 `lists/agent-ignored.tsv` —— 行被静默吞掉比翻错更难查：
    执行者以为「补一行就能终结」，实际上一条也没落。

    `skip_dispatch`：术语快照不一致时由调用方置真 —— 逐批回填整批**不读**（按旧术语翻的），
    总清单照读（那是人在改的修正层，不属于某一轮派工）。
    """
    # `AGENT_TRANSLATIONS_FILE` 与 `AGENT_DISPATCH_DIR` 同父（都在 `lists/` 下），
    # 所以从单文件路径就能推回派工目录，不必多传一个参数。
    dispatch_dir = path.parent / pathlib.Path(AGENT_DISPATCH_DIR).name
    expectations = _dispatch_expectations(
        path.parent / pathlib.Path(AGENT_BATCHES_FILE).name
    )
    # 派工文件先读、总清单最后读 ⇒ 同 uid 总清单胜：它是主 Agent 的修正层
    # （`AGENT_TRANSLATIONS_FILE` 的注释与 `SKILL.md` 的补翻口径都是这么写的）。
    sources: List[pathlib.Path] = (
        [] if skip_dispatch else sorted(dispatch_dir.glob("*.translated.jsonl"))
    )
    if path.exists():
        sources.append(path)
    translated: Dict[str, Optional[str]] = {}
    ignored: List[Tuple[int, int, str, str, str]] = []
    overridden = 0
    for source in sources:
        try:
            label = source.relative_to(path.parent).as_posix()
        except ValueError:  # 不在同一棵树里（理论上不会），退回文件名
            label = source.name
        batch_match = _BATCH_JSONL_RE.match(source.name)
        batch = int(batch_match.group(1)) if batch_match else 0
        expected = expectations.get(batch) or []
        # 先整文件读进来再判：要不要走严格模式取决于「本文件有没有人写 n」，
        # 而那只有读完全部行才知道。文件本身很小（一批几百行）。
        records: List[Tuple[int, Mapping]] = []
        # `utf-8-sig`：主 Agent 可能用带 BOM 的编辑器写盘，BOM 会让 `json.loads` 整片失败
        with source.open("r", encoding="utf-8-sig") as handle:
            for lineno, line in enumerate(handle, 1):
                text = line.strip()
                if not text:
                    continue
                try:
                    record = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise TranslateError(
                        f"译文清单 {label} 第 {lineno} 行不是合法 JSON：{exc.msg}"
                    ) from exc
                if not isinstance(record, Mapping):
                    raise TranslateError(f"译文清单 {label} 第 {lineno} 行必须是对象")
                uid = record.get("uid")
                if not isinstance(uid, str) or not uid:
                    raise TranslateError(f"译文清单 {label} 第 {lineno} 行缺 uid")
                records.append((lineno, record))
        strict = bool(expected) and any("n" in record for _no, record in records)
        seen: Dict[str, int] = {}
        for lineno, record in records:
            uid = str(record.get("uid"))
            value = record.get("translation")
            if value is not None and not isinstance(value, str):
                raise TranslateError(
                    f"译文清单 {label} 第 {lineno} 行的 translation 必须是字符串或 null"
                )
            if strict:
                raw_n = record.get("n")
                if raw_n is None:
                    ignored.append((batch, lineno, uid, "", "同批已用 n，本行缺 n"))
                    continue
                if not isinstance(raw_n, int) or isinstance(raw_n, bool):
                    ignored.append((batch, lineno, uid, "", "n 必须是整数"))
                    continue
                if not 1 <= raw_n <= len(expected):
                    ignored.append(
                        (batch, raw_n, uid, "", f"n 越界（本批 {len(expected)} 条）")
                    )
                    continue
                if expected[raw_n - 1] != uid:
                    ignored.append(
                        (batch, raw_n, uid, expected[raw_n - 1], "n 与 uid 不属于同一条原文")
                    )
                    continue
            elif expected and uid not in expected:
                ignored.append((batch, 0, uid, "", "该 uid 不在本批派工单里"))
                continue
            if uid in seen:
                overridden += 1
                ignored.append((batch, int(record.get("n") or 0), uid, uid, "重复 uid（后行覆盖）"))
            elif uid in translated:
                overridden += 1
            seen[uid] = lineno
            translated[uid] = value
    return translated, overridden, ignored


def _agent_ready(
    groups: Sequence[dict], translations: Mapping[str, Optional[str]]
) -> Tuple[List[dict], List[dict]]:
    """按「组内**每个** uid 都已有译文」把候选组分成 `(ready, waiting)`。

    只读译文清单、**不改任何状态**（状态仍由候选判据管）。切在这里而不是让缺条目的组
    进批，是为了不让「还没翻」被判成 `translate:shape` —— 那会把待翻条目污染成翻坏的。
    """
    ready: List[dict] = []
    waiting: List[dict] = []
    for group in groups:
        uids = [str(row.get("uid")) for row in group["entries"]]
        (ready if all(uid in translations for uid in uids) else waiting).append(group)
    return ready, waiting


def _agent_pack(
    groups: Sequence[dict], cfg: Mapping[str, object]
) -> Tuple[List[dict], dict]:
    """切批 + 计划：**同一份 caps 既算批数、也用于装箱**（两处各算一遍必然对不上）。

    旧口径是两个魔数（120 组/批 × 最多 4 批）且条目数 / 字符数完全不设限 —— 205 组
    14k 字符能塞进一批，整本长书也能塞进一批，「单批过长」是结构性的，不是参数调小了。
    现在体量与批数由 `agentplan` 按待译量算，每批 cap 跟着批数铺开、并夹在硬上限内。

    返回 `(batches, plan)`；`plan` 已贴上**真实装箱结果**（批数可能大于计划值：
    贪心装箱 + 同一 `group_id` 的两片不能同批）。
    """
    plan_obj = agentplan.plan(
        agentplan.volume(groups),
        agentplan.settings(cfg),
        api_ready=bool(cfg.get("api_key")),
    )
    caps = plan_obj["caps"]
    batches = plan_batches(groups, caps["items"], caps["chars"], caps["groups"])
    return batches, agentplan.attach_packing(plan_obj, batches)


def _clean_agent_artifacts(out_dir: pathlib.Path) -> None:
    """api 路线（闸门过后）清掉 agent 派工件（**只清派生件**）。

    不清的后果很具体：`agent-batches.jsonl` 还在，就等于宣布「还没翻完」，人对着它
    反复派工；`agent-plan.json` / `batch-*.md` 同理。`lists/agent-translations.jsonl` 与
    `lists/agent-dispatch/*.translated.jsonl` **不动** —— 那是输入（译文），删了就真丢。

    派工单走 `_dispatch_housekeeping()` 归档而不是删（同一条规矩：
    单子留底可查，且**在途的**一字节不动 —— api 路线跑起来时可能仍有成员在写自己那份）。
    """
    (out_dir / AGENT_BATCHES_FILE).unlink(missing_ok=True)
    (out_dir / AGENT_PLAN_FILE).unlink(missing_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    _dispatch_housekeeping(out_dir / AGENT_DISPATCH_DIR, stamp)


def _read_last_batch(out_dir: pathlib.Path) -> int:
    """批号水位：`max(AGENT_COUNTER_FILE 里的数, agent-plan.json 的 last_batch)`。

    为什么不直接取「目录里最大批号」：归档目录**可能被人工清理**（`AGENT_ARCHIVE_DIR`
    没有自动清理逻辑，但人可以随时删），清完之后目录里可能一张旧单都不剩，批号就从 1
    重新开始 —— 而旧的
    `batch-1.translated.jsonl` 还在（那是输入，永不清），新一轮的 `batch-1.md`
    会立刻被 `_dispatch_housekeeping()` 当成「已回填」归档掉。这与「同一批号
    永不复用于不同内容」直接冲突，所以水位必须落盘、且不跟着计划文件一起删。
    """
    best = 0
    counter = out_dir / AGENT_COUNTER_FILE
    try:
        best = int(counter.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        best = 0
    path = out_dir / AGENT_PLAN_FILE
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return best
    if isinstance(record, Mapping):
        try:
            best = max(best, int(record.get("last_batch") or 0))
        except (TypeError, ValueError):
            pass
    return best


def _agent_snapshot(out_dir: pathlib.Path) -> str:
    """`agent-plan.json` 记的术语快照（没有该文件 / 旧产物 ⇒ 空串）。"""
    try:
        record = json.loads((out_dir / AGENT_PLAN_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(record, Mapping):
        return ""
    return str(record.get("glossary_hash") or "")


def _check_agent_snapshot(out_dir: pathlib.Path, current: str) -> Tuple[str, int]:
    """回填前比术语快照，返回 `(派工时的快照, 在途回填文件数)`。

    为什么不是「不一致就抛」：恢复动作本身是「重跑 `check` → 再跑 `translate` 重新导出」，
    而在 `translate` 里抛异常就把这条恢复路堵死了（重跑必然再抛，死循环）。所以这里只报
    事实，由调用方**不用旧回填**、按新术语表重新导出，并把两边的哈希写进摘要。
    按旧术语翻的译文混进来以后没有任何判据能挑出去（术语表是权威，工具不判断哪版对），
    弃用旧回填的代价是多派一轮，换掉的是「同一个词两种译名却查不出来」。
    """
    dispatch_dir = out_dir / AGENT_DISPATCH_DIR
    stale = 0
    if dispatch_dir.is_dir():
        stale = len(list(dispatch_dir.glob("*.translated.jsonl")))
    snapshot = _agent_snapshot(out_dir)
    if current and snapshot and snapshot != current:
        return snapshot, stale
    return "", stale


def _quarantine_stale_backfill(
    out_dir: pathlib.Path, snapshot: str, stamp: str
) -> List[Tuple[int, int, str, str, str]]:
    """把按旧术语翻的回填文件挪出读取范围，返回对应的忽略行。

    只改后缀（`*.translated.jsonl.stale`）不删：内容留着可查（谁按旧术语翻了什么）。
    不改名的话下一轮快照已经对上，这批旧译文会被当成正常回填收进来 —— 术语混用的
    根源就在这里。同号的派工单一起移进 `archive/<stamp>/`：它的回填口已经被弃用，
    留在目录里只会被算成「在途」，让主 Agent 一直等一个不会回来的批。

    **残余风险（记录在案）**：正在工作的成员若在本轮之后才写回原文件名，那份仍是旧
    术语的译文，下一轮会被正常读取（此时不可能再凭哈希区分）。发现同一术语两种译名时，
    按 `lists/agent-ignored.tsv` 与这里的 `.stale` 文件追查。
    """
    dispatch_dir = out_dir / AGENT_DISPATCH_DIR
    if not dispatch_dir.is_dir():
        return []
    rows: List[Tuple[int, int, str, str, str]] = []
    archive_dir = dispatch_dir / "archive" / stamp
    for source in sorted(dispatch_dir.glob("*.translated.jsonl")):
        match = _BATCH_JSONL_RE.match(source.name)
        batch = int(match.group(1)) if match else 0
        target = source.with_name(source.name + ".stale")
        try:
            source.replace(target)
            if batch:
                md_path = dispatch_dir / f"batch-{batch}.md"
                if md_path.exists():
                    archive_dir.mkdir(parents=True, exist_ok=True)
                    md_path.replace(archive_dir / md_path.name)
        except OSError as exc:
            raise TranslateError(
                f"弃用旧回填失败：{source.name}（{exc.__class__.__name__}）"
            ) from exc
        rows.append((batch, 0, "", "", f"术语快照已变（派工 {snapshot[:12]}），整份弃用"))
    return rows


def _write_last_batch(out_dir: pathlib.Path, last_batch: int) -> None:
    """记下批号水位（小文件，一行整数）。失败只报错，不静默 —— 水位丢了会撞号。"""
    path = out_dir / AGENT_COUNTER_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{int(last_batch)}\n", encoding="utf-8")
    except OSError as exc:
        raise TranslateError(
            f"写批号水位失败：{AGENT_COUNTER_FILE}（{exc.__class__.__name__}）"
        ) from exc


def _dispatch_housekeeping(
    dispatch_dir: pathlib.Path, stamp: str
) -> Tuple[int, List[dict]]:
    """派新单之前收拾旧单：已回填的**归档**，未回填的算**在途**（原样不动）。

    唯一判据是「同号回填文件在不在」：

    * 在 ⇒ 这一批已经回来了，派工单移进 `archive/<stamp>/`（保留可查，不删内容）；
    * 不在 ⇒ 可能还有个子代理正按它工作——**一个字节都不动**。
      重导时删掉或改写它，在途成员按旧指令去读，读到的是别的组，或者干脆读不到。

    返回 `(最大批号, 在途单列表)`；在途单进 `agent-plan.json` 的 `inflight[]`，
    主 Agent 由此知道「还有谁没回来」，不会把同一批再派一次。
    """
    top = 0
    inflight: List[dict] = []
    if not dispatch_dir.is_dir():
        return top, inflight
    for md_path in sorted(dispatch_dir.glob("*.md")):
        match = _BATCH_MD_RE.match(md_path.name)
        if match is None:  # 只认 batch-<n>.md，别的文件名不属于派工单
            continue
        index = int(match.group(1))
        top = max(top, index)
        target = dispatch_dir / f"batch-{index}.translated.jsonl"
        if target.exists():
            archive_dir = dispatch_dir / "archive" / stamp
            try:
                archive_dir.mkdir(parents=True, exist_ok=True)
                md_path.replace(archive_dir / md_path.name)
            except OSError as exc:
                raise TranslateError(
                    f"归档派工单失败：{md_path.name}（{exc.__class__.__name__}）"
                ) from exc
            continue
        inflight.append(
            {
                "batch": index,
                "md": str(md_path.resolve()),
                "target": str(target.resolve()),
            }
        )
    return top, inflight


def _write_agent_plan(
    out_dir: pathlib.Path,
    plan: Mapping[str, object],
    dispatch: Sequence[Mapping[str, object]],
    inflight: Sequence[Mapping[str, object]] = (),
    stamp: str = "",
    last_batch: int = 0,
    glossary_hash: str = "",
    produced_by: str = "agent-export",
) -> None:
    """落 `lists/agent-plan.json`（派生件，整文件重写）。

    结构固定为
    `{pending, plan, dispatch, plan_epoch, produced_by, last_batch, inflight}`：

    * `pending` —— 待译体量（组 / 条 / 字符 / 单条最长）；
    * `plan` —— 批数、每批体量、翻译与全流程耗时估算、`recommend` 与 `reason`、`api_ready`；
    * `dispatch` —— **本轮新分配**的批：指派文件、**绝对**回填路径与体量（主 Agent 直接照抄，不再拼路径）；
    * `plan_epoch` —— 本轮导出时间（只供人工比对「这份计划是哪一轮的」）；
    * `produced_by` —— 谁写的这份计划：`agent-export`（`translate` 导出派工单）
      或 `api-preflight`（`--backend api` 的预算前置）。闸门靠它区分「人已经看过数字」
      与「刚导出过派工单」，单看文件新旧分不出来；
    * `glossary_hash` —— 本轮导出时的术语快照；回填时与 `manifest.glossary_hash` 比对，
      不一致即拒收（术语表在派工后被改过，按旧术语翻的译文不许混进来）；
    * `last_batch` —— 已用到的最大批号（下一轮从这里 +1，见 `_read_last_batch()`）；
    * `inflight` —— **上一轮派出去、还没回填**的批（批号 + 绝对路径）。只派 `dispatch[]`，
      这些等它回来，不要重发。

    这些数**只由工具算**：主 Agent 自估耗时去问用户，和真实排队情况对不上，
    `recommend` 也就失去意义了。
    """
    payload = {
        "pending": dict(plan.get("pending") or {}),
        "plan": {
            "planned_batches": int(plan.get("planned_batches") or 0),
            "batches": int(plan.get("batches") or 0),
            "extended": bool(plan.get("extended")),
            "over_cap": bool(plan.get("over_cap")),
            "caps": dict(plan.get("caps") or {}),
            "per_batch": list(plan.get("per_batch") or []),
            "est_translate": plan.get("est_translate"),
            # 另两条估算必须一起落：`est_check`（闸门按组数估）与 `est_api`（联网翻的
            # 分钟数）是 `agentplan.plan()` 已经算好的数，只把 `est_translate` /
            # `est_total` 抄进计划文件，「要不要走 api」这条唯一有据的判断在产物里
            # 就没了依据 —— 人只能拿总量倒推，或去翻 stdout。
            "est_api": plan.get("est_api"),
            "est_check": plan.get("est_check"),
            "est_total": plan.get("est_total"),
            "budget_min": plan.get("budget_min"),
            "hard_budget_min": plan.get("hard_budget_min"),
            "recommend": str(plan.get("recommend") or "agent"),
            "reason": str(plan.get("reason") or ""),
            "api_ready": bool(plan.get("api_ready")),
            "tuning": dict(plan.get("tuning") or {}),
        },
        "plan_epoch": stamp,
        "produced_by": produced_by,
        "last_batch": int(last_batch),
        "first_batch": int(dispatch[0]["batch"]) if dispatch else 0,
        "glossary_hash": glossary_hash,
        "inflight": [dict(item) for item in inflight],
        "dispatch": [dict(item) for item in dispatch],
    }
    path = out_dir / AGENT_PLAN_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except OSError as exc:
        raise TranslateError(
            f"写派工计划失败：{AGENT_PLAN_FILE}（{exc.__class__.__name__}）"
        ) from exc


def _backend_record(backend: str) -> dict:
    """`manifest.backend` 的值：本次实际走的后端 + 落账时刻。

    只记**选择结果**，不记原因 —— 原因在 `messages` 与派工计划里，且每轮都会变；
    这一格要能长期回答的只有「这张图的译文是联网翻的还是本地派工翻的」。
    """
    return {
        "chosen": backend,
        "ran_at": datetime.datetime.now(datetime.timezone.utc).isoformat(
            timespec="seconds"
        ),
    }


def _backend_landed(counts: Mapping[str, object]) -> bool:
    """这一轮是否真的发生了「翻」：发过请求，或译出过条目。

    空转轮（agent 首跑只导出派工单、或一条都没被采用）什么都没产生，把 `chosen`
    改写成本轮后端，会让「这张图的译文是哪来的」变成上一轮行为的假象。
    """
    return bool(counts.get("requests") or counts.get("translated"))


def _plan_is_current(out_dir: pathlib.Path) -> bool:
    """盘上的计划是不是「这一轮已经让人看过数字」的那一份。

    两个条件缺一不可：`produced_by == "api-preflight"`（预算前置写的），且比
    `entries.json` / 术语表都新（体量没变过，估算就还是这一轮的数）。

    只看新旧是不够的：`translate` 导出派工单同样会写这份文件，而导出的输出是给主 Agent
    派工用的，从没进入人的视野 —— 拿它当「已看过成本」会让 api 首跑直接开火。
    """
    plan_path = out_dir / AGENT_PLAN_FILE
    if not plan_path.is_file():
        return False
    try:
        loaded = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(loaded, Mapping):
        return False
    if loaded.get("produced_by") != "api-preflight":
        return False
    sources = [out_dir / "entries.json", out_dir / "glossary.tsv"]
    try:
        plan_mtime = plan_path.stat().st_mtime
        newest = max(
            path.stat().st_mtime for path in sources if path.is_file()
        )
    except (OSError, ValueError):
        return False
    return plan_mtime >= newest


def preflight_plan(root: str, work: str) -> dict:
    """`--backend api` 的预算前置：确保存在**本轮**的 `lists/agent-plan.json`。

    返回 `{"fresh", "pending", "plan", "path", "groups", "items"}`：

    * `fresh=True` —— 这份估算是**刚算出来的**，调用方应打印两个数 + 两条命令后返回，
      让用户先选路线；本轮**一个请求都不发**。
    * `fresh=False` —— 盘上已有**本入口产出**的本轮计划（或本轮无事可做），可以按所选路线直接跑。

    为什么值得拦一下：`api` 是**花钱 / 计量**的选项，而它以前可以直接跑 —— 没有任何
    一步逼着人先看「这个体量值不值」。估算本来由 agent 路线导出，这里把**同一份计算**
    搬到 api 入口，不新写判据、不派工、不碰状态机。`run` 编排不走这道（它恒 api 且
    是单次跑完的操作，见 `_stage_translate`）。

    已有计划文件时**只刷新估算**：`dispatch[]` / `inflight[]` / `last_batch` 原样保留 ——
    那是主 Agent 正在等的东西，覆盖掉等于把它手上的派工单抹了。
    """
    out_dir = scan.out_dir_for(root, work)
    scan.require_entries(out_dir, TranslateError)
    plan_path = out_dir / AGENT_PLAN_FILE
    if _plan_is_current(out_dir):
        return {
            "fresh": False,
            "pending": {},
            "plan": {},
            "path": str(plan_path),
            "groups": 0,
            "items": 0,
        }
    payload = scan.load_entries(out_dir, TranslateError)
    cfg = config.load(require_key=False)
    groups = _select_groups(payload, None, agent=True)
    primary, aliases = _split_dedup(groups)
    if not primary:
        # 没有待翻的组：估算没有意义，也不该拿「0 组」去拦一次要跑的命令。
        return {
            "fresh": False,
            "pending": {},
            "plan": {},
            "path": str(plan_path),
            "groups": 0,
            "items": 0,
        }
    batches, plan_obj = _agent_pack(primary, cfg)
    old: Mapping[str, object] = {}
    if plan_path.is_file():
        try:
            loaded = json.loads(plan_path.read_text(encoding="utf-8"))
            if isinstance(loaded, Mapping):
                old = loaded
        except (OSError, json.JSONDecodeError):
            old = {}
    dispatch = old.get("dispatch") if isinstance(old.get("dispatch"), list) else []
    inflight = old.get("inflight") if isinstance(old.get("inflight"), list) else []
    last_batch = int(old.get("last_batch") or 0) or _read_last_batch(out_dir)
    try:
        # 预算前置可能跑在 `check` 之前（术语表还没冻结）—— 那时记「未冻结」，
        # 而不是 `sha256(b"")`（`frozen_hash` 对缺失文件就返回那个，看起来像有快照）。
        glossary_path = out_dir / "glossary.tsv"
        digest = (
            glossary.frozen_hash(glossary_path)[:12]
            if glossary_path.is_file()
            else "未冻结"
        )
    except OSError:
        digest = "未冻结"
    _write_agent_plan(
        out_dir,
        plan_obj,
        dispatch,
        inflight,
        time.strftime("%Y-%m-%dT%H:%M:%S"),
        last_batch,
        digest,
        produced_by="api-preflight",
    )
    pending = dict(plan_obj.get("pending") or {})
    return {
        "fresh": True,
        "pending": pending,
        "plan": dict(plan_obj),
        "path": str(plan_path),
        "groups": int(pending.get("groups") or 0),
        "items": int(pending.get("items") or 0),
        "batches": len(batches),
        "aliases": sum(len(items) for items in aliases.values()),
    }


def _agent_lines_of(index: int, group: Mapping[str, object]) -> List[str]:
    """一组 → 1..n 行。整组放得下就是 1 行，放不下按 `items` 边界拆。

    `slots` / `face_text` / `line_budget` 等组级字段每一片都带（自描述：读一行就知道
    整面长什么样，不必回头找 `part: 1`）。**`slots` 与 `part` 是两个维度，别混**：
    前者是「牌面第几行」，后者是「这一组被切成了几片」。

    拆不开（单条自身就超限）时原样返回一行 —— 由调用方按物理行号记进 `long_lines`。
    """

    def render(payload: dict) -> str:
        return json.dumps(payload, ensure_ascii=False)

    whole = render({"batch": index, **group})
    if len(whole) <= AGENT_LINE_MAX:
        return [whole]
    head = {key: value for key, value in group.items() if key != "items"}
    chunks: List[list] = []
    current: list = []
    for item in group["items"]:  # type: ignore[index]
        trial = current + [item]
        # 试算必须**预扣** `part`/`parts` 的位置：真实落盘行比这里多这两个键
        # （实测差 22 字符），不预扣就会切出刚好超上限的片。用两位占位是最坏情况。
        probe = render({"batch": index, **head, "items": trial, "part": 99, "parts": 99})
        if current and len(probe) > AGENT_LINE_MAX:
            chunks.append(current)
            current = [item]
        else:
            current = trial
    if current:
        chunks.append(current)
    if len(chunks) == 1:  # 单条自身就超：拆不开，原样单行
        return [whole]
    return [
        render({"batch": index, **head, "items": chunk, "part": no, "parts": len(chunks)})
        for no, chunk in enumerate(chunks, 1)
    ]


#: 每批「指派文件」的模板头（`string.Template` 语法，`$name` 占位）。
#:
#: **模板只住在这里**：`SKILL.md` 只写「把这份文件原样交给子代理」的用法，不抄模板 ——
#: 抄一份就多一处口径漂移。文件里印 `PROMPT_VERSION`：模板改了版本号不跟，事后分不清
#: 这批是哪个模板派出去的。
#:
#: 为什么要有这份文件：子代理**必须**往同一个总清单追加写，而 Write 只能整文件覆盖 ——
#: 于是主 Agent 只好给它 bash+Python（实测出现过 `_flat_tasks.jsonl` 这种自造任务板）。
#: 一批一文件、只写自己那份，才让「只用写文件工具」在工程上成立。
_DISPATCH_TEMPLATE = string.Template(
    """# mc-l10n 派工 · 第 $index 批（本轮 $ordinal / $total）

本批 $groups 组 / $items 条 / $chars 字符 ｜ 估 ~$minutes 分钟 ｜ 术语快照 $snapshot ｜ 提示词版本 `$version`

## 你的任务

把「条目」一节里每一组的原文（可能是英文，也可能是其他语言）译成简体中文，写成**一个文件**：

    $target

**先整组读完，再动笔。** 一组是**版面单元**，不是 N 条互不相干的字符串 —— 同一组可能是同一块
牌子的同一面（槽序就是牌面上的行序）、一本书的若干页、或一条命令的整串文本。必须按**整面语义**
决定每一槽写什么：

- 复合词 / 房间名 / 道具名跨槽时按整体拆，不要逐槽直译（`SHOOTING` + `RANGE(S)` ⇒「射击」「场」，
  不是「射击」「范围」；`THE VAULT` + `OF ECHOES` ⇒「回声」「金库」）。
- 长句**可以重新断行**：断点按各槽 `line_budget.limit_px` 挪到意思完整的地方，不要求与原文
  逐槽对应。三条硬约束：① 占用的非空槽数等于原来非空槽数（uid 不互换、条数不增减）；
  ② 从原文第一个有字的槽起**连续**填，不跳槽、不整体上移下移（原文为空的槽可以承接续行）；
  ③ 每槽一行、每行不超过 `limit_px`（中文约 9 px 一字），放不下就把断点往后挪，挪空的原非空槽
  必须写 `null`（写 `""` 会被拒收）。原文一个字都不能丢。
- 一条即一组的（语言文件键、单条命令行、单个物品名）按**整句**理解，不要按词切碎。

一行一条，格式固定：`{"n": <序号>, "uid": "<原样照抄>", "translation": "<译文>"}`

- 组内**每个 uid 都要有一行**；少一个 uid，整组下一轮会被重新派工。
- **`n` 必须照抄该条自己的序号**（`n` 与 `uid` 同属一条原文）。抄错 `n` 或串了 uid，
  这一行会被工具忽略并记进 `lists/agent-ignored.tsv` —— 它不会写到别的槽上去。
- 同一 uid 不要写两行；`translation` 允许 `null`，表示该槽刻意留空。
- 只写这一个文件（上面那个绝对路径），写完即结束，不必汇报翻译过程。
- **同一时刻只有你一个子代理**：不要并行、不要把自己这一批再拆开分派给别人。
$alias_note

## 「条目」一节的读法

每组一个**围栏标记为 json** 的代码块，形态是**组头一行 + 一条一行**：

- **先读组头，再读条目**：组头里的 `face_text` 是这一面 / 这一页按槽序的完整原文（空槽为空串），
  `line_budget` 是断行预算（`limit_px` 单行像素上限、`lines` 每槽可用行数，告示牌槽为 1），
  `slots` 是这组占几个槽。这三项只用于**理解整面**，不是额外条目、也不要回填。
- 组头随后是 `"items":[` 与逐条记录，最后以 `]}` 收尾 —— 整块仍是合法 JSON，可整块解析，也可按行读。
- **组头的 `hints` 表示「本组每一条都用这一份」**（宽度类型、像素上限、行数预算都在里面）；
  条目里若自己带了 `hints`，以该条自己的为准。
- 条目字段：`n` 是本批内的**连续序号**（1 起，跨组不停），`uid` 是要原样照抄的回填键，
  `parts` 是该条原文（`""` 表示该槽本来就没有字，`translation` 写 `null`，不要自己补字）；
  `__MC_KEEP_n__` 占位符原样保留。回填时 `n` 与 `uid` 要一起抄，二者必须属于同一条。

## 禁令

- **只用写文件的工具写出上面那一个文件**。不得使用 bash / Python / 任何脚本，不得执行命令。
- 不得读写 `entries.json`，不得改「条目」一节的输入，不得另建文件（进度表、任务板、笔记都不行）。
- 不得合并、拆分、增删条目；`group_id` 与 `uid` 原样照抄。
- `__MC_KEEP_n__` 占位符原样保留：不改、不删、不换序。

## 翻译规则

下面是模型本该收到的系统提示（含术语表），**原样**。其中「只输出一个 JSON 对象」是 API
回包格式，本次**不适用** —— 你只写上面那个 JSONL 文件；其余规则（译风、占位符、宽度、
槽位与断行）全部照办。

```text
$system
```
"""
)


def _dispatch_markdown(
    index: int,
    total: int,
    groups: Sequence[Mapping[str, object]],
    item_count: int,
    system: str,
    note: str,
    target: str,
    chars: int,
    minutes: float,
    alias_groups: int = 0,
    ordinal: int = 0,
    snapshot: str = "",
) -> str:
    """一批 → 一份可直接交给子代理的指派文件（`lists/agent-dispatch/batch-<n>.md`）。

    `index` 是**全局单调批号**（重导会 +3 而不是重排），`ordinal`/`total` 是本轮内的
    次序 —— 两者都印在页首，主 Agent 派工时就不会把「第 4 批」误当成「第 1 批」。

    `snapshot` 是本轮导出的**术语快照**（`glossary_hash` 前 12 位）：术语表在派工之后
    被改动时，回填会被拒绝（`run` 里比 `agent-plan.json` 记的那一份），页首这一行是
    事后对账的唯一线索 —— 没有它就只能猜「这批是按哪版术语翻的」。

    **回填路径写绝对路径**（`out_dir` 解析后拼）：主 Agent 派工时只把本文件全文交出去，
    子代理的工作目录不一定是产物目录 —— 写相对路径时它得自己猜基准，猜错就是「文件写在
    别处、下一轮全判没翻」。绝对路径把这个坑直接填掉。

    **条目按「组头一行 + 一条一行」展开**（`_dispatch_group_block()`）：整组 `indent=2`
    展开会把每个 item 的键名、缩进与同一个 `hints` 重复一遍，实测比原文大 8 倍
    （实测 68 批时体积明显超预算），子代理光读派工单就要吃掉大量时间。改成一条一行紧凑 JSON、
    并把组内同构 `hints` 上提到组头后，同一张图降到约一半（最大单份 113 KB → 57 KB）——
    剩下的差值主要是每条 16 字符 `uid` 与 `parts` 键名的固有开销，短文本图压不下去；
    只有**单条紧凑形态仍超 `DISPATCH_ITEM_LINE_MAX`** 的条目退回 `indent=2` 多行，
    保证任何一行都短于读取侧 2000 字符的截断线（截断 = 静默丢原文）。
    """
    head = _DISPATCH_TEMPLATE.substitute(
        index=index,
        ordinal=ordinal or 1,
        total=total,
        snapshot=snapshot or "未冻结",
        groups=len(groups),
        items=item_count,
        chars=chars,
        minutes=minutes,
        version=PROMPT_VERSION,
        target=target,
        system=system.rstrip("\n"),
        # 别名组不进派工单（同键同文，抄一遍就行）。说清楚这一点，子代理才不会
        # 回头找「为什么这批只有 12 组而前面写 20 组」；没有别名时整行消失。
        alias_note=(
            f"- 本批另有 {alias_groups} 组「同键别名」（与上面某组原文逐字相同）：它们不在"
            "本文件里，回填时工具自动按位置抄过去，你不必处理。\n"
            if alias_groups
            else ""
        ),
    )
    parts: List[str] = [head]
    if note:
        parts.append(f"\n## 本批附注\n\n{note}\n")
    parts.append(f"\n## 条目（本批 {len(groups)} 组 / {item_count} 条）\n")
    # 条目序号 `n` **跨组连续**（本批 1 起）：回填行带 n 时按它定位、再核 uid，
    # 抄错一行不会挪到别的槽。计数与 `_dispatch_expectations()` 同序。
    next_no = 1
    for no, group in enumerate(groups, 1):
        parts.append(f"\n### 第 {no} 组 · `{group['group_id']}`\n\n")
        block = _dispatch_group_block(group, start_n=next_no)
        parts.append(block)
        next_no += len(list(group.get("items") or []))  # type: ignore[arg-type]
    return "".join(parts)


def _dispatch_group_block(group: Mapping[str, object], start_n: int = 1) -> str:
    """一组 → 一个 ```json 代码块（**组头一行 + 一条一行**）。

    形态（组头键序即 `build_body()` 的输出键序，内容逐字节不变）：

        {"group_id":"…","slots":4,"face_text":[…],"line_budget":{…},"hints":{…},"items":[
        {"n":1,"uid":"…","parts":["…"]},
        {"n":2,"uid":"…","parts":[""]}
        ]}

    整个块仍是**合法 JSON**（`[` 与 `]}` 各占一行），可以整块解析、也可按行读。

    `n` 是**本批内连续序号**（从 `start_n` 起）：抄写时错行是常事，回填按 `n` 定位
    该条、再核对 `uid`，对不上就整行进忽略清单，绝不落到别的槽。

    两个压缩口径（都不动请求体，`build_body()` 一字未改）：

    * **组内 `hints` 全同则上提到组头**：`hints` 逐条重复是派工单体积的第一大来源
      （实测 291 条 × 约 110 字节，全是同一个 `{"width":"book",…}`）。上提后组头留一份，
      条目里不再重复；**只要有一条不同就不上提**，各条自带自己的 `hints`（不丢信息）。
    * 紧凑分隔符（`(",", ":")`）：JSON 默认的 `", "` / `": "` 纯属占位。

    单条紧凑形态超过 `DISPATCH_ITEM_LINE_MAX` 时，那一条退回 `indent=2` 多行 ——
    读取侧按 2000 字符/行截断，截掉的正是原文，这比多几行占位重要得多。
    """
    items = list(group.get("items") or [])  # type: ignore[arg-type]
    shared: Optional[dict] = None
    if items:
        fingerprints = {json.dumps(item.get("hints") or {}, sort_keys=True) for item in items}
        if len(fingerprints) == 1:
            shared = dict(items[0].get("hints") or {})
    head = {key: value for key, value in group.items() if key != "items"}
    if shared:
        head["hints"] = shared
    rendered: List[str] = []
    for offset, item in enumerate(items):
        body_item = (
            {key: value for key, value in item.items() if key != "hints"} if shared else item
        )
        # `n` 放最前：抄写时第一眼看到的就是序号，回填行照抄它。
        payload = {"n": start_n + offset, **body_item}
        compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(compact) <= DISPATCH_ITEM_LINE_MAX:
            rendered.append(compact)
        else:
            rendered.append(json.dumps(payload, ensure_ascii=False, indent=2))
    opening = json.dumps(head, ensure_ascii=False, separators=(",", ":"))[:-1] if head else "{"
    body = ",\n".join(rendered)
    return f"```json\n{opening},\"items\":[\n{body}\n]}}\n```\n"


def export_agent_batches(
    batches: Sequence[Mapping[str, object]],
    out_dir: pathlib.Path,
    cfg: Mapping[str, object],
    rows: Sequence[Tuple[str, str]],
    plan: Optional[Mapping[str, object]] = None,
    alias_counts: Optional[Mapping[str, int]] = None,
) -> dict:
    """把切好的批写成派工清单（**整文件重写**），返回 `{"batches": n, "items": m}`。

    **落盘形态 = 首行 meta + 一行一组（超长组拆行）**：

    * 第 1 行是 meta：`{meta: 1, system_file, dispatch_files, plan_file, expected:
      {groups, items, lines}, line_max, note?, long_lines?}`。`system` **不在这一行**，它整段落在
      `lists/agent-system.txt`（见 `AGENT_SYSTEM_FILE`），meta 只用 `system_file`
      指过去 —— 提示词自身 2000+ 字符，JSON 转义后塞进一行会被读取侧截断，砍掉的
      正是译风规则。`expected` 的语义是**本文件合计**（逻辑组数 / 条目数 / 物理行数），
      不是每批。
    * 同时为每批写一份**可直接交给子代理**的指派文件 `lists/agent-dispatch/batch-<n>.md`
      （模板 + 本批条目，见 `_DISPATCH_TEMPLATE`），路径列进 meta 的 `dispatch_files`；
      **批号单调分配、旧单不清空**：已有回填文件的旧批移入
      `lists/agent-dispatch/archive/<时间戳>/`，没有回填文件的旧批视为**在途**、
      原样保留并记进 `agent-plan.json` 的 `inflight[]`；新批号从
      `max(水位, 目录里最大批号) + 1` 起编，`*.translated.jsonl` 不动。
    * 另写一份 `lists/agent-plan.json`（`plan_file` 指过去）：批数、每批体量、翻译与全流程
      耗时估算、`recommend` / `reason`、每批的**绝对**回填路径。主 Agent 据此决定
      「直接派 / 先问用户」，不必去读 160 MB 的 `entries.json`。
    * 之后每行一组：`{batch, group_id, items[, slots, face_text, line_budget]}`
      （整组超 `AGENT_LINE_MAX` 时按 `items` 边界拆成多行，每片带 `part`/`parts`），
      直接展开 `build_body()` 里 user 消息的 `groups[i]`，所以 `face_text` / `slots` /
      `line_budget` 天然齐全，也天然**不含** `source_file` / `field_path` / `ref` /
      `status`（主 Agent 只看这一份，不看 `entries.json`）。
    * **任何一行都不超过 `AGENT_LINE_MAX`**，唯一例外记在 meta 的 `long_lines`
      （1-based 物理行号，含 meta 行）：那是「单条文本自身就超限」，读的时候必须
      整段读、不能按行截断读。

    **硬约束（别在下轮被「顺手优化」掉）**：

    * `build_body()` 一个字不改 ⇒ API 请求体逐字节不变、`PROMPT_VERSION` 不必 bump
      —— 这里改的是**清单落盘形态**，不是提示词或请求体；
    * 切批算法、三重校验、回填、写回链路全部不动；拆行只影响「怎么读」。
    * `note` 原本是**批级**的（本批有没有 `hints.context` / `ui_label`），一行一组后
      无处安放。两条 note 都是全局性措辞（「`hints.context` 只用于理解」「`ui_label`
      要译」），取并集放 meta 行不影响任何一组的判读。

    `plan` 是 `_agent_pack()` 的产物；不传就按**本次导出的批**现算一份（单元测试直接
    调本函数时走这条），保证 `agent-plan.json` 任何情况下都存在且自洽。

    `alias_counts` 是 `{primary_gid: 别名组数}`（`_alias_counts()`）：只用来在指派文件
    里印一行「本批另有 N 组同键别名，回填时自动抄」。别名组**不占派工条目**，
    所以 `expected.groups/items` 与体量估算都不含它们。

    **不能用 `_append_jsonl()`**：它吞 OSError，写失败时子代理会拿到空清单却毫无提示。
    本轮没有待导组 ⇒ 删合并清单与系统提示（连同 `agent-plan.json`），但**旧派工单仍按
    housekeeping 处理**（回了的归档、没回的留着）—— 删单不能连在途成员手里的那张一起删。
    """
    path = out_dir / AGENT_BATCHES_FILE
    system_path = out_dir / AGENT_SYSTEM_FILE
    dispatch_dir = out_dir / AGENT_DISPATCH_DIR
    now = datetime.datetime.now()
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    archive_stamp = now.strftime("%Y%m%d-%H%M%S")
    # 先收拾旧单：已回填的归档、未回填的原地不动（在途）。**放在最前面**，因为
    # 「哪些批号已被占用」取决于收拾之后还剩什么，而新批号必须从不与之冲突处起编。
    top, inflight = _dispatch_housekeeping(dispatch_dir, archive_stamp)
    if not batches:
        path.unlink(missing_ok=True)
        system_path.unlink(missing_ok=True)
        (out_dir / AGENT_PLAN_FILE).unlink(missing_ok=True)
        # 指派文件已在上面的 housekeeping 里处理完：回了的进 archive，没回的算在途
        # （无待译组时理论上是空的 —— 在途意味着它的组还没回填，那些组仍在待译集里）。
        # `*.translated.jsonl` **不删** —— 那是输入，不是本轮产物。
        return {
            "batches": 0,
            "items": 0,
            "inflight": len(inflight),
            "inflight_batches": [int(item["batch"]) for item in inflight],
            "first_batch": 0,
            "last_batch": top,
        }
    tune = agentplan.settings(cfg)
    lines: List[str] = []
    items = 0
    groups_total = 0
    system: Optional[str] = None
    notes: List[str] = []
    #: 本轮**术语快照**：页首印前 12 位，同时记进 `agent-plan.json`。回填时与
    #: `manifest.glossary_hash` 比，不一致就拒收（术语表在派工后被改过）。
    glossary_path = out_dir / "glossary.tsv"
    snapshot_hash = (
        glossary.frozen_hash(glossary_path) if glossary_path.is_file() else ""
    )
    snapshot = snapshot_hash[:12] or "未冻结"
    #: 批号**单调分配**：从`max(水位, 目录里最大批号) + 1` 起编。重导不会重排已有批号 ——
    #: 在途成员手里那张单的批号若被新内容复用，它写回的就是别的组的译文。
    start = max(top, _read_last_batch(out_dir)) + 1
    #: `(批号, 轮内次序, 本批 groups, 本批条目数, 本批 note, 本批字符数, 本批估算分钟)` —— 写指派文件用。
    per_batch: List[Tuple[int, int, List[dict], int, str, int, float]] = []
    for ordinal, batch in enumerate(batches, 1):
        index = start + ordinal - 1
        body = build_body(batch, cfg, rows)
        if system is None:
            system = str(body["messages"][0]["content"])
        user = json.loads(str(body["messages"][1]["content"]))
        note = str(user.get("note") or "")
        if note and note not in notes:
            notes.append(note)
        batch_groups = list(user["groups"])
        batch_items = 0
        for group in batch_groups:
            groups_total += 1
            batch_items += len(group["items"])
            lines.extend(_agent_lines_of(index, group))
        items += batch_items
        # 体量按**源原文**算（`user` 里的 items 只有 uid/parts/hints），与计划器同口径。
        vol = agentplan.volume(list(batch.get("groups") or []))  # type: ignore[arg-type]
        per_batch.append(
            (
                index,
                ordinal,
                batch_groups,
                batch_items,
                note,
                vol["chars"],
                agentplan.batch_minutes(vol, tune),
            )
        )
    # 指派文件先在内存里拼好，再与合并清单一起落盘（写一半失败不留半套）。
    staged: List[Tuple[pathlib.Path, str]] = []
    dispatch: List[dict] = []
    for index, ordinal, batch_groups, batch_items, note, chars, minutes in per_batch:
        md_path = dispatch_dir / f"batch-{index}.md"
        # 回填口写**绝对**路径：子代理的工作目录不一定是产物目录，相对路径靠猜。
        target = (dispatch_dir / f"batch-{index}.translated.jsonl").resolve()
        alias_n = sum(
            int((alias_counts or {}).get(str(group.get("group_id")), 0))
            for group in batch_groups
        )
        staged.append(
            (
                md_path,
                _dispatch_markdown(
                    index,
                    len(batches),
                    batch_groups,
                    batch_items,
                    system or "",
                    note,
                    str(target),
                    chars,
                    minutes,
                    alias_groups=alias_n,
                    ordinal=ordinal,
                    snapshot=snapshot,
                ),
            )
        )
        entry = {
            "batch": index,
            "md": f"{AGENT_DISPATCH_DIR}/{md_path.name}",
            "target": str(target),
            "groups": len(batch_groups),
            "items": batch_items,
            "chars": chars,
            "minutes": minutes,
        }
        if alias_n:
            entry["alias_groups"] = alias_n
        dispatch.append(entry)
    # 物理行号：meta 是第 1 行，组行从 2 起 ⇒ 下标 + 2
    long_lines = [no for no, line in enumerate(lines, 2) if len(line) > AGENT_LINE_MAX]
    meta: dict = {
        "meta": 1,
        "system_file": AGENT_SYSTEM_FILE,
        "plan_file": AGENT_PLAN_FILE,
        "expected": {"groups": groups_total, "items": items, "lines": len(lines)},
        "line_max": AGENT_LINE_MAX,
        "dispatch_files": [f"{AGENT_DISPATCH_DIR}/{target.name}" for target, _ in staged],
    }
    if notes:
        meta["note"] = "".join(notes)
    if long_lines:
        meta["long_lines"] = long_lines
    payload_lines = [json.dumps(meta, ensure_ascii=False)] + lines
    # 计划：优先用调用方那一份（它与「实际切批」同源），没给就按本次导出结果现算。
    plan_obj = dict(plan) if plan is not None else agentplan.attach_packing(
        agentplan.plan(
            agentplan.volume(
                [group for batch in batches for group in (batch.get("groups") or [])]  # type: ignore[misc]
            ),
            tune,
        ),
        batches,
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(payload_lines) + "\n", encoding="utf-8")
        system_path.parent.mkdir(parents=True, exist_ok=True)
        # 页首一行术语快照：这份系统提示是按哪版术语冻结的，事后只有这一行能对上账。
        system_path.write_text(
            f"# 术语快照 {snapshot} · 提示词 {PROMPT_VERSION}\n\n" + (system or "") + "\n",
            encoding="utf-8",
        )
        # 这里**不再清空目录**：旧单已在 `_dispatch_housekeeping()` 里归好档（回了的进
        # archive、没回的原地不动）。新批号与所有现有批号不重叠，所以「同号覆盖」不需要。
        dispatch_dir.mkdir(parents=True, exist_ok=True)
        for target, content in staged:
            # 同名文件理论上不存在（批号单调），存在就说明水位算错了 —— 覆盖前先报出来，
            # 否则会静默改掉一张可能还在途的派工单。
            if target.exists():
                raise TranslateError(
                    f"派工单批号冲突：{target.name} 已存在，拒绝覆盖（批号水位异常）"
                )
            target.write_text(content, encoding="utf-8")
        last = start + len(batches) - 1
        _write_agent_plan(
            out_dir, plan_obj, dispatch, inflight, stamp, last, snapshot_hash
        )
        _write_last_batch(out_dir, last)
    except OSError as exc:
        raise TranslateError(f"写派工清单失败：{AGENT_BATCHES_FILE}（{exc.__class__.__name__}）") from exc
    return {
        "batches": len(batches),
        "items": items,
        "inflight": len(inflight),
        "inflight_batches": [int(item["batch"]) for item in inflight],
        "first_batch": start,
        "last_batch": start + len(batches) - 1,
    }


def agent_transport(
    translations: Mapping[str, Optional[str]],
) -> Callable[[dict, float], dict]:
    """假 sender：按 uid 从译文清单查表，拼成与真回包同形的响应（`_send` 的 transport）。

    * 线格式必须是 `{uid, parts: [text]}`，**不是** `translation` —— `_items_of_group()`
      把 `parts` 映射成 `translation`，写成 `translation` 会让整批判「数组形状」失败；
    * `text` 可为 `None`：`face` 组「刻意挪空的非空槽」就靠它（对应 `[null]`）；
    * 查不到 uid ⇒ **抛错**，不静默跳过。跳过会走成整组 `translate:shape`，或者让
      `_repair_missing()` 对永远补不出来的假 sender 空烧几轮预算。
    """

    def sender(body: dict, _timeout: float) -> dict:
        request = json.loads(str(body["messages"][1]["content"]))
        groups: List[dict] = []
        for group in request.get("groups") or []:
            items: List[dict] = []
            for item in group.get("items") or []:
                uid = str(item.get("uid"))
                if uid not in translations:
                    raise TranslateError(f"译文清单缺 uid：{uid}")
                items.append({"uid": uid, "parts": [translations[uid]]})
            groups.append({"group_id": group.get("group_id"), "items": items})
        content = json.dumps({"groups": groups}, ensure_ascii=False)
        return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}

    return sender


# --------------------------------------------------------------------------
#  响应三重校验 + 整组失败落点（层，语义冻结）
# --------------------------------------------------------------------------
#
# 这三个符号一直是对外契约（`RESP_SHAPE` 行、状态迁移都挂在
# 它们身上），后续只在其上叠编排，**不得改语义**：
#
# * `check_group_response()`：条数 / `uid` 集合 / 数组形状三重校验；
# * `mark_group_failure()`：整组 `translate_failed` + `why = translate:shape`，
#   `translation` **一个字都不写**（不得留半截译文），并交出按组汇总的 reject 行；
# * `_uids_of()`：组内 `uid` 顺序（响应比对与汇总行都用它）。
#
# 落盘由调用方负责，本层纯判定 + 就地改状态。


def _uids_of(entries_of_group: Sequence[Mapping[str, object]]) -> List[str]:
    return [str(entry.get("uid")) for entry in entries_of_group]


def check_group_response(
    entries_of_group: Sequence[Mapping[str, object]], items: object
) -> None:
    """三重校验：条数 / `uid` 集合 / 数组形状。不符 ⇒ `ResponseShapeError`。

    * **条数**：`len(items)` 必须等于组内 `Entry` 条数（不多不少）；
    * **`uid` 集合**：请求里的 `uid` 与响应里的 `uid` 必须**完全相同**，
      缺 `uid` / 多 `uid` / 重复 `uid` 三种都算不过；
    * **数组形状**：每条 `translation` 必须是 `list` 且长度 1（逐行建模），
      元素只能是 `str` 或 `None`（`None` 仅 `face` 组允许，
      该判定留给 `validate` 的 V1，本函数只判形状）。

    `items` 形如 `[{"uid": "...", "translation": [...]}, ...]`。
    """
    expected = _uids_of(entries_of_group)
    if not isinstance(items, list):
        raise ResponseShapeError(
            f"数组形状：组的 items 必须是数组，收到 {type(items).__name__}"
        )
    if len(items) != len(expected):
        raise ResponseShapeError(
            f"条数：组内 {len(expected)} 条，响应 {len(items)} 条（要求逐条对齐）"
        )
    got: List[str] = []
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise ResponseShapeError(f"数组形状：items[{index}] 必须是对象")
        uid = item.get("uid")
        if not isinstance(uid, str) or not uid:
            raise ResponseShapeError(f"数组形状：items[{index}].uid 必须是非空字符串")
        got.append(uid)
        translation = item.get("translation")
        if not isinstance(translation, list):
            raise ResponseShapeError(
                f"数组形状：items[{index}].translation 必须是数组，"
                f"收到 {type(translation).__name__}"
            )
        if len(translation) != 1:
            raise ResponseShapeError(
                f"数组形状：items[{index}].translation 长度必须为 1，"
                f"实际 {len(translation)}"
            )
        element = translation[0]
        if element is not None and not isinstance(element, str):
            raise ResponseShapeError(
                f"数组形状：items[{index}].translation[0] 必须是 str 或 null，"
                f"收到 {type(element).__name__}"
            )

    missing = [uid for uid in expected if uid not in got]
    extra = [uid for uid in got if uid not in expected]
    duplicated = sorted({uid for uid in got if got.count(uid) > 1})
    if missing or extra or duplicated:
        parts: List[str] = []
        if missing:
            parts.append(f"缺 uid {missing}")
        if extra:
            parts.append(f"多 uid {extra}")
        if duplicated:
            parts.append(f"重复 uid {duplicated}")
        raise ResponseShapeError("uid 集合：" + "；".join(parts))


def salvage_group_response(
    entries_of_group: Sequence[Mapping[str, object]], items: object
) -> Tuple[List[Mapping[str, object]], List[dict], List[str]]:
    """三重校验不过时，从响应里**逐条**救回可用的那些。

    现场：`Farmer Jones:` 那组因为「组内 6 条只回了 5 条」整组 `translate_failed`，
    而那 5 条译文本身是好的 —— 一条不齐就把整组永久留在英文，代价太大。

    判据（与 `check_group_response` 的三项一一对应，只是**按条**而非按组）：

    * `item` 是 Mapping；
    * `uid` ∈ 本组期望集合，且**不重复**（同 uid 出现两次即无法判断取哪条 ⇒ 两条都不收）；
    * `translation` 是长度 1 的数组、元素为 `str` 或 `None`。

    返回 `(subset_entries, subset_items, dropped_uids)`：

    * `subset_entries` 按**请求顺序**取（不是响应顺序）——`_restore_group` 与缓存回填都
      按位置对齐，顺序错了会把 A 的译文写到 B 上；
    * `subset_items` 与 `subset_entries` 逐位同构：**不能**把整组 entries 配子集 items
      传下去，`_restore_group` 取不到 uid 时当 `None` 处理（那是 `face` 的「刻意清空」），
      缺的槽会被写成空字符串；
    * `dropped_uids` 按请求顺序列出没救回来的，供调用方逐条落 `translate_failed`。
    """
    expected = _uids_of(entries_of_group)
    wanted = set(expected)
    seen: Dict[str, int] = {}
    candidates: Dict[str, dict] = {}
    for item in items if isinstance(items, list) else []:  # type: ignore[union-attr]
        if not isinstance(item, Mapping):
            continue
        uid = item.get("uid")
        if not isinstance(uid, str) or uid not in wanted:
            continue
        seen[uid] = seen.get(uid, 0) + 1
        translation = item.get("translation")
        if not isinstance(translation, list) or len(translation) != 1:
            continue
        element = translation[0]
        if element is not None and not isinstance(element, str):
            continue
        candidates[uid] = {"uid": uid, "translation": [element]}

    # 重复 uid：两条都可能对，但无法判断该信哪条 ⇒ 都不收（宁可重译，不猜）
    duplicated = {uid for uid, times in seen.items() if times > 1}
    for uid in duplicated:
        candidates.pop(uid, None)

    subset_entries = [
        entry for entry in entries_of_group if str(entry.get("uid")) in candidates
    ]
    subset_items = [candidates[str(entry.get("uid"))] for entry in subset_entries]
    dropped = [
        uid for uid in expected if uid not in candidates
    ]
    return subset_entries, subset_items, dropped


def mark_group_failure(
    entries_of_group: Sequence[Mapping[str, object]], rule: str = RULE_RESP_SHAPE
) -> Optional[dict]:
    """整组失败落点：非空槽 `translate_failed` / `why=translate:shape`，返回 reject 行。

    `translation` **保持原样不碰**（「不得采用少一段补空串的实现」）：本函数只改
    `status` 与 `why`，绝不写半截译文；正常情形下这些条目的 `translation` 仍是 `None`。

    **空槽不判失败**（`_blank_slot()`）：它们没有待翻文本，整组失败与它们无关；
    改判成 `translate_failed` 会让失败计数虚高、且下一轮进不了候选而永久卡住。
    空槽保持原状态（正常是 `todo` / `face:empty-slot`）。

    `rejects.json` 按组写**一条**汇总，`uid` 为 `list[str]` 且只含非空槽条目；
    全组皆空（正常不会出现）⇒ 不写行，返回 `None`。
    """
    fillable = _fillable_entries(entries_of_group)
    if not fillable:
        return None
    group_id = ""
    for entry in fillable:
        group_id = str(entry.get("group_id") or group_id)
        mutable = entry if isinstance(entry, dict) else None
        if mutable is not None:
            mutable["status"] = STATUS_FAILED
            mutable["why"] = WHY_SHAPE
    return {
        "uid": _uids_of(fillable),
        "group_id": group_id,
        "original": "",
        "translation": None,
        "rule": rule,
        "reason": f"组内 {len(fillable)} 条的响应未通过三重校验，整组不写",
        "stage": "translate",
        "scope": entries.REJECT_SCOPE_GROUP,
    }


# --------------------------------------------------------------------------
# 落点辅助
# --------------------------------------------------------------------------


def _blank_slot(entry: Mapping[str, object]) -> bool:
    """空槽条目判据：`original` 为空（含仅空白）。

    空槽**不可能「翻译失败」** —— 它本来就没有待翻文本。它们之所以留在组里，
    是为了让 `payload["slots"]` 保持固定槽位数（长译文要按槽位分布 —— 告示牌就
    固定四个行位）。整组失败时若一并置 `translate_failed`：

    * `counts["translate_failed"]` 虚高（实测某图：31 条空槽被 API 补翻
      落成 `translate_failed`，同类空槽另有 331 条卡在 `todo`）；
    * 下一轮它们又进不了候选（`_select_groups` 只挑有原文的），永久卡在失败态；
    * `--retry-failed` 只会把它们拖回 `todo` 再失败一次，纯空转。

    判据只看**结构**（原文是否为空），不看 `status` / `why`：已 `written` /
    `kept` / `skipped` 的空槽在整组失败时同样不该被改判，一律原样不动。
    """
    return not str(entry.get("original") or "").strip()


def _fillable_entries(
    group_entries: Sequence[Mapping[str, object]],
) -> List[Mapping[str, object]]:
    """组内**可能失败**的条目：剔除空槽（`_blank_slot()`）。

    失败落点（`status` / `why` / `failed_uids` / `rejects.json` 的 `uid`）一律
    只针对这批条目；空槽保持原状态。
    """
    return [entry for entry in group_entries if not _blank_slot(entry)]


def _reject_row(
    group_entries: Sequence[Mapping[str, object]], rule: str, reason: str
) -> Optional[dict]:
    """按组写一条汇总记录（`uid` 为 `list[str]` + `scope = group`）。

    `uid` 只列**非空槽**条目：空槽没有失败可言，列进去会让 rejects 的 uid 集合
    与 `failed_uids` 对不上。全组皆空（正常不会出现）⇒ 不写行，返回 `None`。
    """
    fillable = _fillable_entries(group_entries)
    if not fillable:
        return None
    group_id = str(group_entries[0].get("group_id")) if group_entries else ""
    return {
        "uid": [str(entry.get("uid")) for entry in fillable],
        "group_id": group_id,
        "original": "",
        "translation": None,
        "rule": rule,
        "reason": reason,
        "stage": "translate",
        "scope": entries.REJECT_SCOPE_GROUP,
    }


def _fail_entries(entries_of_group: Sequence[Mapping[str, object]], why: str) -> None:
    """失败落点：只改 `status` / `why`，**绝不碰 `translation`**（末句）。

    空槽（`_blank_slot()`）跳过：它们没有待翻文本，置 `translate_failed` 只会制造
    「失败数虚高 + 永久卡住」。空槽保持原状态（正常是 `todo` / `face:empty-slot`）。
    """
    for entry in _fillable_entries(entries_of_group):
        if isinstance(entry, dict):
            entry["status"] = STATUS_FAILED
            entry["why"] = why


def _land_entry(entry: dict, text: Optional[str]) -> None:
    """回填一条：`translation = [text]`、`status = translated`、`why = null`（迁移表）。

    `text is None` 是**刻意清空**，必须原样保留成 `[null]`，绝不折成 `""`。两类来源：

    * `face` 组—— 版面重断行后挪空的非空槽，靠组形状自证；
    * 非 `face` 组—— 模型声明「本槽文本已并入同容器相邻槽」。`[null]` 在非
      `face` 组只有带凭据才合法，所以要就地打 `null_slot="sibling"`；`validate` 再用
      结构判据复核（`_null_slot_covered()`），不成立照样按 V1 拒收。
      不打标记会让 `entries.save()` 的 schema 自检抛错、整轮 translate 崩在最后一步。
    """
    entry["translation"] = [text]
    if text is None and not entries.is_face_entry(entry):
        entry["null_slot"] = "sibling"
    else:
        entry.pop("null_slot", None)
    entry["status"] = STATUS_TRANSLATED
    entry["why"] = None


def _width_px_of(entry: Mapping[str, object]) -> int | None:
    """取该条的逐实例像素行宽（`hints.width_px`）；没有 / 非法返回 `None`。"""
    hints = entry.get("hints")
    value = hints.get("width_px") if isinstance(hints, Mapping) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _width_issue(
    text: str,
    width_key: str,
    skips: Optional[Dict[str, int]] = None,
    limit_px: int | None = None,
) -> Optional[dict]:
    """按 `hints.width` 做显示自检（**占位符还原后**的字符串）。

    `limit_px`：逐实例的像素行宽（`hints.width_px`）。只有单行像素路径用它，
    折行路径（`book`）仍按档位固定的折行宽度算 —— 书页的折行宽度是客户端常量。

    第二步三分为：
    - `layout.checks_single_line(kind)` ⇒ 单行像素路径（`layout.check`，`unit="px"`）；
    - `layout.checks_wrapped_lines(kind)` ⇒ **成书页**：判「拆页后是否超过成书 100 页
      上限」（`unit="页"`）。改了这一步的口径：超 14 行不再算超宽 —— 那种译文由
      `apply` 拆成「原页 + 溢出页」，14 行只是**分页单位**，不是上限；
    - 其余 ⇒ `return None`（`none` / 表外档位不查）。
    判据只此一份、全部委托 `layout` / `book`，`translate` 不自写 book 分支。

    补漏：折行分支前先过 `cmdkit.is_component_literal()`（组件字面量页的宽度要解析
    组件才算得出，按 JSON 源码折行是假溢出）⇒ 命中则 `return None` 且**不静默**：
    `skips["component_pages"] += 1`，由 `run()` 汇总成一行提示。
    """
    if layout.checks_single_line(width_key):
        ok, measured, limit, lines, enforce = layout.check(text, width_key, limit_px)
        if ok:
            return None
        return {
            "width": width_key,
            "measured": measured,
            "limit": limit,
            "lines": lines,
            "enforce": enforce,
            "unit": "px",
        }
    if layout.checks_wrapped_lines(width_key):
        if cmdkit.is_component_literal(text):
            if skips is not None:
                skips["component_pages"] = skips.get("component_pages", 0) + 1
            return None
        needed = book.pages_needed(text)
        if needed <= book.MAX_PAGES:
            return None
        return {
            "width": width_key,
            "measured": needed,
            "limit": book.MAX_PAGES,
            "lines": book.MAX_PAGES,
            "enforce": "hard",
            "unit": "页",
        }
    return None


def _content_of(response: object) -> Tuple[Optional[str], str]:
    """取 `choices[0]` 的 `(content, finish_reason)`。"""
    if not isinstance(response, Mapping):
        return None, ""
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        return None, ""
    first = choices[0] if isinstance(choices[0], Mapping) else {}
    message = first.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    return (content if isinstance(content, str) else None), str(first.get("finish_reason") or "")


def _items_of_group(items: object) -> List[dict]:
    """把线格式 `{uid, parts}` 映射成 `check_group_response` 认的 `{uid, translation}`。

    **不改那个函数**（语义原样保留）：只做格式适配。
    """
    mapped: List[dict] = []
    for item in items if isinstance(items, list) else []:  # type: ignore[union-attr]
        if not isinstance(item, Mapping):
            mapped.append({"uid": None, "translation": None})
            continue
        mapped.append({"uid": item.get("uid"), "translation": item.get("parts")})
    return mapped


#: **单批**总共最多发几个请求（补发与重出共用这一份预算）。
#:
#: 合并口径 = **主请求 1 + 缺组补发至多 2 + 硬超宽重出 1 = 4**。三条都是「这一批能救
#: 回来的最后一招」：补发救缺组（模型只回前几组），重出救宽度（译文超显示限制）。
#:
#: 验收场景（缺组与硬超宽**同时**出现、补发一次即成）实际只发 **3** 次：
#: 主 1 + 补发 1 + 重出 1。多出来的那 1 个补发名额只在「补发也没补全」时才会用到，
#: 而那时的批已经注定要留失败行了 —— 让它多试一次比直接判死便宜。
#:
#: 另有 `reserve`（见 `_may_need_reemit()`）：本批没有任何宽度档位时把重出的名额让给
#: 补发，纯文本批因此能补 3 轮；有宽度档位时留住那 1 个名额，保证宽度违规的译文
#: 一定有机会重出。
BATCH_REQUEST_BUDGET = 4

#: 合并补发之后仍然缺的组，最多再走几轮（每轮重新 `plan_batches` 切批再发）。
#: 预算（`_RequestBudget`）是**跨轮累计**的 ⇒ 轮数只在预算没花完时才有意义；
#: 缺口批数超过预算的组直接判「按原判失败」，并**不再进入后续轮**
#: （否则轮数会把上限放大成假象）。
REPAIR_ROUNDS = 3


class _RequestBudget:
    """一批的**请求预算**：同时覆盖「缺组补发」与「硬超宽重出」。

    `used` 同时是批进度行里 `attempts=` 的口径：**真实请求数**（`_send` 调用次数，
    含补发与重出；一次请求内的 429/5xx 重试链算一次请求、多次尝试）。
    """

    def __init__(self, total: int = BATCH_REQUEST_BUDGET) -> None:
        self.total = max(0, int(total))
        self.used = 0

    def remaining(self) -> int:
        return max(0, self.total - self.used)

    def take(self, reserve: int = 0) -> bool:
        """占一个名额；`reserve` 是**必须给后续环节留着**的名额数。"""
        if self.remaining() - max(0, int(reserve)) <= 0:
            return False
        self.used += 1
        return True


def _present_uids(parsed: Mapping[str, object]) -> set:
    """响应里已经出现过的 uid 集合（含所有组，不分 gid）。"""
    found: set = set()
    for item in parsed.get("groups") or []:  # type: ignore[union-attr]
        if not isinstance(item, Mapping):
            continue
        for member in item.get("items") or []:  # type: ignore[union-attr]
            if isinstance(member, Mapping) and member.get("uid") is not None:
                found.add(str(member["uid"]))
    return found


def _merge_group_items(parsed: dict, group_id: str, items: Sequence[object]) -> None:
    """把补发回来的 `items` 并入 `parsed`：同 gid 只补条目，**不追加重复组**。

    下游（`_run_batch` / `_check_smoke` / `_reemit`）都用 `by_id.setdefault()` 取**首个**
    同 gid 的容器，所以「再加一个同 gid 的 group」会被忽略；这里改成按 uid 去重后并入
    既有容器，既有条目顺序与内容不动（三重校验照旧看合并后的全量条目）。
    """
    container: Optional[Mapping[str, object]] = None
    for entry in parsed.get("groups") or []:  # type: ignore[union-attr]
        if isinstance(entry, Mapping) and str(entry.get("group_id")) == group_id:
            container = entry
            break
    if container is None:
        parsed.setdefault("groups", []).append({"group_id": group_id, "items": list(items)})
        return
    existing = container.get("items")
    if not isinstance(existing, list):
        return
    seen = {str(member.get("uid")) for member in existing if isinstance(member, Mapping)}
    for item in items:
        uid = str(item.get("uid")) if isinstance(item, Mapping) else None
        if uid is not None and uid in seen:
            continue  # 同 gid 已有条目不要重复追加
        existing.append(item)
        if uid is not None:
            seen.add(uid)


def _missing_groups(
    groups: Sequence[Mapping[str, object]], parsed: Mapping[str, object]
) -> List[Mapping[str, object]]:
    """`groups` 里「有任一 uid 尚未出现在 `parsed`」的组（顺序按入参原序）。"""
    present = _present_uids(parsed)
    missing: List[Mapping[str, object]] = []
    for group in groups:
        entries_of_group = group.get("entries") or []
        uids = [
            str(entry.get("uid"))
            for entry in entries_of_group  # type: ignore[union-attr]
            if isinstance(entry, Mapping)
        ]
        if any(uid not in present for uid in uids):
            missing.append(group)
    return missing


def _repair_batch_limits(cfg: Mapping[str, object]) -> Tuple[int, int, int]:
    """补发切批用的 `(batch_size, max_chars, max_groups)`，与主链取同一份配置、同一套兜底。

    `cfg` 是 `config.load()` 的映射，键名是 `batch_size` / `max_chars_per_batch` /
    `max_groups_per_batch`（不是 `max_chars`）。任何一项取不到或非法 ⇒ 退化成
    「一组一批、无字符上限 / 无组数上限」，只会多发请求，不会把组拆坏
    （`plan_batches` 本来就整组不拆）。

    第三个值是**每批最多几个组**。补发必须与主链用同一个上限 —— 补发正是为了
    治「模型只回前几组」，若补发批次还是塞进几十个组，同一件事会再发生一遍。
    """
    try:
        batch_size = int(cfg.get("batch_size") or 0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        batch_size = 0
    try:
        max_chars = int(cfg.get("max_chars_per_batch") or 0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        max_chars = 0
    try:
        max_groups = int(
            cfg.get("max_groups_per_batch") or config.DEFAULT_MAX_GROUPS  # type: ignore[arg-type]
        )
    except (TypeError, ValueError):
        max_groups = config.DEFAULT_MAX_GROUPS
    return (
        batch_size if batch_size > 0 else 1,
        max_chars if max_chars > 0 else 10**9,
        max_groups if max_groups > 0 else 0,
    )


def _repair_missing(
    sender: Callable[[dict, float], dict],
    groups: Sequence[Mapping[str, object]],
    parsed: dict,
    cfg: Mapping[str, object],
    rows: Sequence[Tuple[str, str]],
    timeout: float,
    retries: int,
    use_response_format: bool,
    messages: List[str],
    cap: Optional[int] = None,
    budget: Optional[_RequestBudget] = None,
    reserve: int = 0,
) -> Mapping[str, object]:
    """批内缺组**合并补发**（**在三重校验之前**，不放宽任何判据、不补空串）。

    现场证据（实测重放，`MEASURED`）：2 组 1083 字符的请求 `finish_reason=stop`、只回 1
    组；单组 695 字符必成。⇒ 缺组是**模型合规问题**，工具必须兜，不能整批判死。

    实测一轮 19 分 31 秒里，**22 批退化**（模型只回 1 组），老实现
    「一组一请求」把 22 批放大成约 160 次串行 HTTP（s/次）。合并后同样的缺口只需
    1~3 次请求。

    规则：
    * 整条响应**一个 uid 都没有** ⇒ 一次补发都不发（全程空响应属端点 / 提示词问题）；
    * 只补「有任一 uid 缺失」的组，但**合并成批**：直接复用 `plan_batches(missing, ...)`
      切批，每批一次 `_send`（`build_body` 全新构造 ⇒ 不带重出追加段），
      回包按 `group_id` 逐组 `_merge_group_items()` 合并（合并规则一个字没改）；
    * 合并轮之后**仍然缺**的组最多再走 `REPAIR_ROUNDS - 1` 轮（每轮重新切批）；
    * 整个调用只花**一份预算**（`budget`，跨轮累计；`cap` 是「自己开一份」的简写）：
      超出的组按原判失败并留痕，**不再进入后续轮**；
      `reserve` 是留给调用方后续环节（硬超宽重出）的名额 —— 见 `BATCH_REQUEST_BUDGET`；
    * 补发失败只记一句、**不抛出**；
    * 发生过补发就追加一行汇总：
      `补发缺组 K 个（首轮响应只回 M 组），合并 R 个请求，补发成功 J 个`。
    """
    returned = len(parsed.get("groups") or [])  # type: ignore[arg-type]
    if not _present_uids(parsed):
        return parsed  # 空响应：补发只会白花钱

    missing_total = _missing_groups(groups, parsed)
    if not missing_total:
        return parsed

    if budget is None:
        cut = BATCH_REQUEST_BUDGET if cap is None else max(0, int(cap))
        budget = _RequestBudget(cut)
    limit = budget.total
    rounds = max(1, int(REPAIR_ROUNDS))
    batch_size, max_chars, max_groups = _repair_batch_limits(cfg)
    dropped: set = set()
    requests = 0
    repaired = 0
    cap_reported = False
    still: List[Mapping[str, object]] = list(missing_total)

    for _round in range(rounds):
        still = [
            group
            for group in _missing_groups(still, parsed)
            if str(group["group_id"]) not in dropped
        ]
        # 本批**还能**发几个：总预算减去已用，再扣掉给重出留的名额。
        available = budget.remaining() - max(0, int(reserve))
        if not still or available <= 0:
            break
        planned = plan_batches(still, batch_size, max_chars, max_groups)
        if len(planned) > available:
            for batch in planned[available:]:
                dropped.update(str(group["group_id"]) for group in batch["groups"])
            planned = planned[:available]
            if not cap_reported:
                messages.append(
                    f"缺组 {len(still)} 个超过补发预算 {limit} 个请求"
                    f"（本批剩 {available} 个），剩余 {len(dropped)} 个按原判失败"
                )
                cap_reported = True
        for batch in planned:
            batch_groups = list(batch["groups"])
            if not budget.take():
                break
            requests += 1
            try:
                payload = build_body(
                    {"groups": batch_groups, "oversize": bool(batch.get("oversize"))},
                    cfg,
                    rows,
                )
                content, _finish = _content_of(_send(sender, payload, timeout, retries))
                if content is None or not str(content).strip():
                    messages.append(
                        f"补发请求 {requests}（{len(batch_groups)} 组）失败（响应 content 为空）"
                    )
                    continue
                reply = parse_content(content, use_response_format)
            except Exception as exc:  # noqa: BLE001 - 单次补发失败不牵连其它批
                messages.append(f"补发请求 {requests}（{len(batch_groups)} 组）失败（{exc}）")
                continue
            for group in batch_groups:
                group_id = str(group["group_id"])
                items: object = None
                for item in reply.get("groups") or []:  # type: ignore[union-attr]
                    if isinstance(item, Mapping) and str(item.get("group_id")) == group_id:
                        items = item.get("items")
                        break
                if not isinstance(items, list):
                    continue  # 该组仍缺：留给下一轮（轮数用完就按原判失败）
                _merge_group_items(parsed, group_id, items)
                repaired += 1

    messages.append(
        f"补发缺组 {len(missing_total)} 个（首轮响应只回 {returned} 组），"
        f"合并 {requests} 个请求，补发成功 {repaired} 个"
    )
    return parsed


def _chars_of(groups: Sequence[Mapping[str, object]]) -> int:
    """该组集合的字符数（**占位符保护前**的 `original` 长度和）。"""
    return sum(
        len(str(row.get("original") or "")) for group in groups for row in group["entries"]
    )


# --------------------------------------------------------------------------
# 阶段入口
# --------------------------------------------------------------------------


def _write_stage_rejects(path: pathlib.Path, rows: Sequence[dict]) -> None:
    """按阶段替换写 `rejects.json`：丢 `stage=="translate"` 的旧行，再追加本次行。

    以前这里是「纯追加」，有两个毛病：同一个组每重试失败一次就多一行；失败后重试
    **成功**也不清旧行（旧行会一直留在补表清单里）。现在的口径与 `validate` / `write`
    统一 —— 都走 `entries.write_stage_rejects()`，各自只动自己阶段的行。
    """
    entries.write_stage_rejects(path, rows, _REJECT_STAGE)


def _gate_error(result: Mapping[str, object]) -> str:
    """闸门未过的报错正文：`gate=blocked` + 缺口道数 + 前 5 条缺口 + 修复命令。"""
    gaps = list(result.get("gaps") or [])  # type: ignore[arg-type]
    preview: List[str] = []
    for bucket in gaps:
        for item in bucket["items"]:  # type: ignore[index]
            if len(preview) >= 5:
                break
            preview.append(f"第{bucket['no']}道·{item}")  # type: ignore[index]
        if len(preview) >= 5:
            break
    detail = "；".join(preview) if preview else "（缺口清单见 report.md）"
    return (
        f"gate=blocked：{len(gaps)} 道闸门不通过；前 {len(preview)} 条缺口：{detail}。"
        f"请修掉缺口后重跑 check（闸门只验识别覆盖与重建链路，不验译文）"
    )


def _smoke_sample(batch: Mapping[str, object]) -> Optional[dict]:
    """冒烟样本：取该批前 2 条（同组则一个 group 2 条，跨组则两个 group 各 1 条）。"""
    picked: List[dict] = []
    taken = 0
    for group in batch["groups"]:  # type: ignore[index]
        if taken >= 2:
            break
        rows = list(group["entries"])[: 2 - taken]
        if not rows:
            continue
        picked.append({"group_id": group["group_id"], "entries": rows})
        taken += len(rows)
    if not picked:
        return None
    return {"groups": picked, "oversize": bool(batch.get("oversize"))}


# --------------------------------------------------------------------------
# 冒烟凭据（`smoke.json`）
# --------------------------------------------------------------------------

#: 冒烟凭据文件名（落在产物目录根下，与 `manifest.json` 平级）。
SMOKE_FILE = "smoke.json"

#: 凭据的 schema 号：格式一变必须整体失效，不许「旧格式当新格式读」。
SMOKE_SCHEMA = 1


def _smoke_key(cfg: Mapping[str, object], glossary_hash: str) -> dict:
    """冒烟凭据的判据集合：**同一模型 + 同一提示词 + 同一术语表 + 同一注册表 + 同一端点**。

    把它叫「四元组」，实际列的是 5 项（`prompt_version` / `model` /
    `glossary_hash` / `registry_hash` / `base_url_sha[:12]`），按 5 项实现 —— 少一项
    都会让「换了模型却复用上次的冒烟结论」这类事故从缝里溜过去。

    端点只落 `sha256` 的前 12 位：**不落原始 `base_url`**（同一条路子，
    代理地址、内网域名都在里面）。12 位十六进制 = 48 bit，碰撞概率对本用途足够。
    """
    base_url = str(cfg.get("base_url") or "")
    return {
        "schema": SMOKE_SCHEMA,
        "prompt_version": str(cfg.get("prompt_version") or PROMPT_VERSION),
        "model": str(cfg.get("model") or ""),
        "glossary_hash": str(glossary_hash),
        "registry_hash": registry.registry_hash(),
        "base_url_sha": hashlib.sha256(base_url.encode("utf-8")).hexdigest()[:12],
    }


def _load_smoke(out_dir: pathlib.Path) -> dict:
    """读冒烟凭据；不存在 / 损坏 / schema 不符 ⇒ 空字典（= 没凭据）。"""
    path = pathlib.Path(out_dir) / SMOKE_FILE
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    if loaded.get("schema") != SMOKE_SCHEMA:
        return {}
    return loaded


def _save_smoke(out_dir: pathlib.Path, key: Mapping[str, object]) -> None:
    """写下「这套判据下冒烟已通过」；**只在冒烟真通过之后调**。"""
    path = pathlib.Path(out_dir) / SMOKE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(dict(key), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _drop_smoke(out_dir: pathlib.Path) -> None:
    """冒烟失败时把凭据删掉：坏端点下一轮必须**重新**冒烟，不许靠旧结论混过去。"""
    try:
        (pathlib.Path(out_dir) / SMOKE_FILE).unlink()
    except OSError:
        pass


def _check_smoke(parsed: Mapping[str, object], sample: Mapping[str, object]) -> None:
    """冒烟校验：每个请求到的 uid 都回来了、每条 `parts` 是长度 1 的数组。"""
    by_id: Dict[str, object] = {}
    for item in parsed.get("groups") or []:  # type: ignore[union-attr]
        if isinstance(item, Mapping) and item.get("group_id") is not None:
            by_id.setdefault(str(item["group_id"]), item.get("items"))
    for group in sample["groups"]:  # type: ignore[index]
        group_id = str(group["group_id"])
        if group_id not in by_id:
            raise ResponseShapeError(f"冒烟试译：组 {group_id} 未出现在响应里")
        items = by_id[group_id]
        if not isinstance(items, list):
            raise ResponseShapeError(f"冒烟试译：组 {group_id} 的 items 不是数组")
        seen = {str(item.get("uid")) for item in items if isinstance(item, Mapping)}
        for entry in group["entries"]:
            if str(entry["uid"]) not in seen:
                raise ResponseShapeError(f"冒烟试译：uid {entry['uid']} 没有回来")
        for item in items:
            if not isinstance(item, Mapping):
                raise ResponseShapeError("冒烟试译：items 元素必须是对象")
            parts = item.get("parts")
            if not isinstance(parts, list) or len(parts) != 1:
                raise ResponseShapeError(
                    f"冒烟试译：uid {item.get('uid')} 的 parts 不是长度 1 的数组"
                )


def _reemit_block(problems: Sequence[Mapping[str, object]]) -> str:
    """重出用的追加段（**追加在 system content 末尾**，不破坏已稳定的缓存前缀）。"""
    lines = ["\n\n上一次输出中以下条目超出显示限制，请用更短的译法重出（条数、uid、段数不变）：\n"]
    for problem in problems:
        entry = problem["entry"]  # type: ignore[index]
        unit = problem.get("unit") or "px"
        # 成书条目的超限口径从「行」变成「页」（拆页后超过 100 页），标签跟着换，
        # 否则提示里会写成「上限=100页 行数=100」，模型看了只会更困惑。
        measure = f"页数={problem['lines']}" if unit == "页" else f"行数={problem['lines']}"
        lines.append(
            f"- uid={entry['uid']} 载体={problem['width']} 上限={problem['limit']}{unit} "
            f"{measure} 当前译文={problem['text']}\n"
        )
    return "".join(lines)


def _restore_group(
    group: Mapping[str, object], items: Sequence[Mapping[str, object]]
) -> Tuple[Optional[Dict[str, Optional[str]]], str, str]:
    """按 `uid` 取译文 → 还原占位符 → 形状自检；返回 `(texts, why, 问题描述)`。

    `why` 为空串表示通过；否则是形状自检的 `translate:placeholder`（整批不写）
    或 `translate:shape`（`len(translation) == len(parts) == 1` 不成立、或原文是整条
    组件而提交值取不到唯一 `text`；只废该组）。
    `texts` 里的 `None` 是 `face` 组刻意清空，**原样保留**，绝不折成 `""`。
    """
    texts = {str(item["uid"]): item["translation"][0] for item in items}
    restored: Dict[str, Optional[str]] = {}
    for entry in group["entries"]:  # type: ignore[index]
        uid = str(entry["uid"])
        raw = texts.get(uid)
        if not isinstance(entry.get("original"), str):
            # schema 3 不再落 `parts`（它恒等于 `[original]`）：形状守卫改看 `original`
            # 是否为单段字符串 —— 与原判据等价（逐行建模，`parts` 恒长 1）。
            return None, WHY_SHAPE, f"uid={uid} 的 original 不是单段字符串"
        if raw is None:
            restored[uid] = None  # 刻意清空，原样保留
            continue
        # 请求侧只发了组件内层文本 / 多段投影 ⇒ 还原也必须按同一档判、再回填骨架
        _masked, fragments, _multi = _request_text_of(entry)
        span = cmdkit.component_text_span(str(entry.get("original") or ""))
        whole = False
        if span is not None:
            # 补译通道（`lists/agent-translations.jsonl`）有把**整条组件**当译文交回来的
            # 写法。直接当内层文本用会静默产出 `{"text":"{\"text\": \"渔网\"…}"}` ——
            # 一个把 JSON 源码塞进 text 值的存档，`restore_ok()` 还判通过（实测复现）。
            # 所以先剥壳：能定位唯一 `text` ⇒ 只取内层；是组件但定位不到 ⇒ 废该组，不猜。
            inner = cmdkit.component_text_span(str(raw))
            if inner is not None:
                raw = inner[0]
                whole = True
            elif cmdkit.is_component_literal(str(raw)):
                return None, WHY_SHAPE, (
                    f"uid={uid} 提交的是整条组件，但取不到唯一 text 节点（不猜哪个字段是译文）"
                )
        out = restore(raw, fragments)
        # 整条组件形态下片段是字面量（模型看不到占位符），用字面量口径校验；
        # 提交值里若仍带 `__MC_KEEP_n__`（照抄了投影），两套判据都能过，取后者。
        if whole and "__MC_KEEP_" not in str(raw):
            passed = _restore_ok_literal(out, fragments)
        else:
            passed = restore_ok(raw, fragments, out)
        if not passed:
            return None, WHY_PLACEHOLDER, (
                f"uid={uid} 占位符还原失败（片段 {len(fragments)} 个 / "
                f"模型返回 {len(KEEP_PATTERN.findall(str(raw)))} 个 token）"
            )
        original = str(entry.get("original") or "")
        if span is not None:
            spliced = cmdkit.splice_component_text(original, out)
            if spliced is None:
                # 请求时能定位、还原时定位不到 ⇒ 只可能是原文被改过；不猜位置，按 shape 废该组
                return None, WHY_SHAPE, f"uid={uid} 组件字面量回填失败（text 节点不可定位）"
            out = spliced
        elif cmdkit.is_component_literal(original) and not cmdkit.is_component_literal(out):
            # 多段投影把译文拼回引号内：译文里若带未转义的 `"` / `\`，拼出来的就不是组件了。
            # 不猜、也不写坏字节 —— 按 shape 废该组，别等 `apply` 的行级体检兜底。
            return None, WHY_SHAPE, (
                f"uid={uid} 组件回填后不再是合法组件（译文含未转义的引号 / 反斜杠）"
            )
        restored[uid] = out
    return restored, "", ""


def _reemit(
    sender: Callable[[dict, float], dict],
    body: dict,
    timeout: float,
    retries: int,
    use_response_format: bool,
    placed: List[dict],
    messages: List[str],
    cfg: Optional[Mapping[str, object]] = None,
    rows: Sequence[Tuple[str, str]] = (),
    scope: Optional[Sequence[str]] = None,
    budget: Optional[_RequestBudget] = None,
) -> List[str]:
    """重出一次：成功则把 `placed` 里的译文换成重出结果，返回被替换的组 id。

    重出失败（请求 / 解析 / 三重校验 / 还原）⇒ **保留首次译文**并记告警：
    规则是「最多一次」，不是「重出失败就整组失败」。

    重出回包同样可能缺组，`parse_content` 之后先过一次 `_repair_missing()`
    （`cfg` / `rows` 缺省为 `None` / 空 ⇒ 只做「不补发」的退路，不改变既有语义）。

    **`scope`**：本次重出**只关心**哪些组（`group_id` 列表），缺省 `None` = 全部
    `placed`。必须传而不能靠「整批都算」：把一批从 10 组放大到 300 组之后，
    重出体里通常只有 1 个组（只有它硬超宽），而 `placed` 是**整批**的成功组 ——
    拿 `placed` 去补发会把「重出体里本来就没问的几十个组」全判成「缺组」，当场再发
    一个几十组的请求，既白花钱又会把这些组的译文用第二轮结果覆盖掉。
    """
    allowed = None if scope is None else {str(group_id) for group_id in scope}
    targets = [
        record
        for record in placed
        if allowed is None or str(record["group"]["group_id"]) in allowed
    ]

    # 重出与「缺组补发」共用同一份预算（`BATCH_REQUEST_BUDGET`）。
    # 预算耗尽时**保留首次译文**并说一句 —— 绝不能为了省请求把这一批的译文丢掉。
    if budget is not None and not budget.take():
        messages.append("重出预算已用尽，保留首次译文（宽度违规交由 validate 终判）")
        return []

    try:
        content, _finish = _content_of(_send(sender, body, timeout, retries))
        if content is None:
            messages.append("重出响应缺少 content，保留首次译文")
            return []
        parsed = parse_content(content, use_response_format)
    except Exception as exc:  # noqa: BLE001 - 重出失败只告警
        messages.append(f"重出失败（{exc}），保留首次译文")
        return []

    if cfg is not None:
        try:
            parsed = dict(
                _repair_missing(
                    sender,
                    [record["group"] for record in targets],
                    parsed,
                    cfg,
                    rows,
                    timeout,
                    retries,
                    use_response_format,
                    messages,
                    # 重出这一路也吃同一份预算：它已经花掉 1 个名额（上面的 `take`），
                    # 剩下多少就补多少，不再另开一份 8。
                    budget=budget,
                )
            )
        except Exception as exc:  # noqa: BLE001 - 补发失败不得让重出整段失败
            messages.append(f"重出缺组补发失败（{exc}），按原响应继续")

    by_id: Dict[str, object] = {}
    for item in parsed["groups"]:
        if isinstance(item, Mapping) and item.get("group_id") is not None:
            by_id.setdefault(str(item["group_id"]), item.get("items"))

    replaced: List[str] = []
    # 只在 `targets`（本次重出真正问过的组）里替换 —— 理由见 docstring 的 `scope`。
    for record in targets:
        group = record["group"]
        group_id = str(group["group_id"])
        if group_id not in by_id:
            continue
        items = _items_of_group(by_id[group_id])
        try:
            check_group_response(group["entries"], items)
        except ResponseShapeError as exc:
            messages.append(f"重出组 {group_id} 三重校验不过（{exc}），保留首次译文")
            continue
        candidate, why, problem = _restore_group(group, items)
        if candidate is None:
            messages.append(f"重出组 {group_id} 还原失败（{problem}），保留首次译文")
            continue
        record["texts"] = candidate
        replaced.append(group_id)
    return replaced


def _write_stats(
    out_dir: pathlib.Path, counts: Mapping[str, int], elapsed: float | None = None
) -> None:
    """`stats.json` 的 `translate` 段：只记本次增量。

    `stats` 的计数键取自 `stats.COUNT_KEYS` 的封闭集合，其中与 `translate` 相关的只有
    `translate_failed`；`translated` / `cache_hit_groups` 等属**批次统计**
    （`counts` 返回值），不写进 `stats.json`（`Stats` 会拒收表外键）。
    `elapsed` 是阶段墙钟秒数（诊断量，与 `ran_at` 同级，不进任何判定）。
    """
    counter = stats_mod.Stats()
    counter.set("translate", "translate_failed", int(counts["translate_failed"]))
    # 只替换 `translate` 段（零失败时该段只剩段内时间戳，不再变成 `{}` ——
    # 读的人能分出「没跑」与「跑了、零失败」）
    stats_payload = stats_mod.merge(
        out_dir, "translate", counter.to_dict()["translate"], elapsed=elapsed
    )
    # 阶段收尾追加一行快照（`stats.translate.jsonl`）
    stats_mod.snapshot(out_dir, "translate", stats_payload)


#: 组的全部条目都在这几个状态里 ⇒ 该组进「已完成组（重发可跳过）」。
#:
#: 补 `written_noop` —— 零字节空转也是**做完**了（写回层已处理、没有再写的必要）；
#: 漏掉它会让这类组既不进「已完成」也不进「未完成」，在报告里凭空消失。
#: `idle_pending` **故意不收**：它是「待人工裁决」，进「已完成」等于默认接受没翻。
REPORT_COMPLETE_STATUSES: Tuple[str, ...] = ("translated", "accepted", "written", "written_noop")
#: 组的条目里只要有一个在这两个状态里 ⇒ 该组进「未完成组（供 --only）」。
REPORT_INCOMPLETE_STATUSES: Tuple[str, ...] = (STATUS_TODO, STATUS_FAILED)

#: `report.md` 里「未完成组（供 --only）」最多内联多少行。
#:
#: 这段是**操作清单**，人只会抄头几条去跑 `--only`；实测残留上千组时，
#: 把 1,000 行糊在 `report.md` 里既打不开也用不上。其余进 `replay.txt`（一行一个 uid，
#: 可直接 `cut`/抄给 `--only`）。
INLINE_FAILED_GROUPS = 20
#: `report.md` 里「已完成组」最多内联多少行（其余进 `lists/done-groups.txt`）。
INLINE_DONE_GROUPS = 20

#: 外置清单元数据文件名（都落在产物目录里，属旁路文件，删掉不影响重放）。
REPLAY_FILE = "replay.txt"


def _report_sections(
    payload: Mapping[str, object], out_dir: pathlib.Path | None = None
) -> Tuple[List[str], List[str]]:
    """从 `entries.json` 的**全量状态**推导 `report.md` 两段清单。

    这两段的用途是「**供后续 `--only` 使用的操作清单**」，因此必须反映**整体状态**，
    而不是「本次调用处理了谁」。用 `done` / `failed` 累加器会把上一轮已完成的组写成
    「（无）」—— 用户下次想抄 `--only` 就抄不到东西了（修的就是这个）。

    推导规则：
      * **已完成组** = 组内全部条目 `status ∈ {translated, accepted, written}`
      * **未完成组** = 组内存在 `status ∈ {todo, translate_failed}`；`uid` 列该组的
        未完成条目，`原因` 取该组**第一条**非完成条目的 `why`（`todo` 且无 `why` 时
        写 `todo`，与 `why` 字段自身口径一致）
      * 全组 `skipped` / `kept` 这类人工决定 ⇒ 两段都不入

    因为结果是状态的纯函数，`merge_section` 的「整段替换」语义反而安全了：重跑几次
    段内容都一样，不会重复也不会丢。

    给定 `out_dir` 时**另落两份外置清单**（实测里这两段各上千行）：

      * `replay.txt` —— 一行一个未完成 uid（`uid<TAB>group_id<TAB>原因`），可直接抄
        给 `--only`；
      * `lists/done-groups.txt` —— 一行一个已完成组（`group_id<TAB>条目数`）。

    返回值仍是**全量**行（段头的计数与「其余 N 组」都按全量算），截断只发生在
    `_write_report()` 的渲染侧。
    """
    order: List[str] = []
    grouped: Dict[str, List[Mapping[str, object]]] = {}
    for entry in payload["entries"]:  # type: ignore[index]
        group_id = str(entry.get("group_id"))
        if group_id not in grouped:
            grouped[group_id] = []
            order.append(group_id)
        grouped[group_id].append(entry)  # type: ignore[arg-type]

    done_rows: List[str] = []
    failed_rows: List[str] = []
    replay_lines: List[str] = []
    done_lines: List[str] = []
    for group_id in order:
        members = grouped[group_id]
        statuses = [str(member.get("status")) for member in members]
        if all(status in REPORT_COMPLETE_STATUSES for status in statuses):
            done_rows.append(f"- `{group_id}` · {len(members)} 条")
            done_lines.append(f"{group_id}\t{len(members)}")
            continue
        pending = [
            member
            for member, status in zip(members, statuses)
            if status in REPORT_INCOMPLETE_STATUSES
        ]
        if not pending:
            continue  # 全组都是人工决定（skipped / kept）⇒ 两段都不入
        uids = [str(member.get("uid")) for member in pending]
        why = str(pending[0].get("why") or STATUS_TODO)
        failed_rows.append(f"- `{group_id}` · uid: {', '.join(uids)} · 原因: {why}")
        for uid in uids:
            replay_lines.append(f"{uid}\t{group_id}\t{why}")

    if out_dir is not None:
        _write_aux_lists(pathlib.Path(out_dir), replay_lines, done_lines)
    return done_rows, failed_rows


def _write_aux_lists(
    out_dir: pathlib.Path, replay_lines: Sequence[str], done_lines: Sequence[str]
) -> None:
    """落 `replay.txt` 与 `lists/done-groups.txt`（纯派生文件，写失败不影响主流程）。

    这两份是**旁路文件**：删掉不影响任何重放（`entries.json` 才是事实源），
    所以写失败只跳过 —— 报告瘦身不该把一个已经跑完的 translate 弄成异常退出。
    """
    header = [
        "# 未完成组清单（供 `--only` 重放）：一行一个未完成条目",
        "# 列：uid<TAB>group_id<TAB>原因（todo 且无 why 时写 todo）",
        f"# 用法：{config.self_command('run', '<路径>', '--only', '<uid>')}"
        "（可重复；同组条目会自动一起重置）",
    ]
    body = "\n".join(list(header) + list(replay_lines))
    try:
        (out_dir / REPLAY_FILE).write_text((body + "\n") if replay_lines else "\n".join(header) + "\n",
                                          encoding="utf-8")
        lists_dir = out_dir / "lists"
        lists_dir.mkdir(parents=True, exist_ok=True)
        done_body = "\n".join(
            [
                *entries.scope_header("done-groups"),
                "# 已完成组（重发可跳过）：列 = group_id<TAB>条目数",
            ]
            + list(done_lines)
        )
        (lists_dir / "done-groups.txt").write_text(done_body + "\n", encoding="utf-8")
    except OSError:  # pragma: no cover - 磁盘只读等环境问题，不该打断已完成的 translate
        return


def _write_report(
    out_dir: pathlib.Path,
    payload: Mapping[str, object],
    circuit_line: Optional[str] = None,
) -> None:
    """`report.md` 两段清单（`--only` 的输入）；不重写别人的段（`merge_section`）。

    两段内容由 `_report_sections()` 从 `entries.json` **全量状态**推导，
    不使用本次调用的 `done` / `failed` 累加器。

    `circuit_line` 非空时追加到「未完成组」段末：熔断是整轮事件，`messages` 里那句
    只有终端看得到，报告文件里也必须留结构化落点。

    两段正文只留前 `INLINE_DONE_GROUPS` / `INLINE_FAILED_GROUPS` 行，
    其余指向外置清单（`lists/done-groups.txt` / `replay.txt`）。**段头的数字与
    「其余 N 组」都按全量算** —— 报告首先要回答「还剩多少」，明细只是佐证。
    """
    report_path = out_dir / "report.md"
    if not report_path.is_file():
        report_path.write_text("# mc-l10n 验收报告\n", encoding="utf-8")
    done_rows, failed_rows = _report_sections(payload, out_dir)

    done_body = list(done_rows[:INLINE_DONE_GROUPS]) or ["（无）"]
    rest_done = len(done_rows) - INLINE_DONE_GROUPS
    if rest_done > 0:
        done_body.append(f"- 其余 {rest_done} 组见 lists/done-groups.txt")

    failed_body = list(failed_rows[:INLINE_FAILED_GROUPS]) or ["（无）"]
    rest_failed = len(failed_rows) - INLINE_FAILED_GROUPS
    if rest_failed > 0:
        failed_body.append(
            f"- 其余 {rest_failed} 组见 replay.txt（可直接抄 uid 跑 --only）"
        )
    if circuit_line:
        failed_body.append(f"- {circuit_line}")
    report.merge_section(report_path, "已完成组（重发可跳过）", done_body)
    report.merge_section(report_path, "未完成组（供 --only）", failed_body)


def _new_outcome(index: int) -> dict:
    """一批的「待落盘判定」空壳 —— `_fetch_batch()` 的唯一返回类型。

    字段含义：
    * `messages`：本批要追加进 `run()` 的提示（线程内先攒着，落盘时按批序合并）；
    * `failures`：`[{"entries", "why", "row"}]`，按产生顺序落盘（整组失败）；
    * `placements`：`[{"group", "texts"}]`，成功组与它的 `uid → 译文`；
    * `re_emit`：本批是否触发过「硬超宽重出」（0/1，落盘时加到 `counts["re_emit"]`）；
    * `missing`：本批**补发预算用尽后仍未回来**的组数（落盘时加到
      `counts["missing_groups"]`）。缺组 ≠ 翻坏：这些组保持原状态（一般是 `todo`），
      下一轮照常进候选重发，**不写 `rejects`、不进失败态**（2026-11-17 裁决）；
    * `skips`：`component_pages` 之类的跳过计数（**每批一份**，避免多线程抢写同一 dict）；
    * `hard_uids`：重出后仍超宽的 uid 集合（落盘时用来决定要不要报那一行）；
    * `requests`：本批**真实请求数**（主请求 + 缺组补发 + 硬超宽重出，
      取自 `_RequestBudget.used`；一次请求内部的 429 重试链只算一次请求）；
    * `requested` / `returned`：本批**请求了几组**、**首轮回了几组**。
      `returned` 初值 `None` 表示「没走到解析这一步」（请求就挂了），不计入退化统计 ——
      那种批属于失败，不属于「模型退化」；
    * `net_only`：本批是不是**纯网络失败**（请求抛的是快速型网络错误）。
      纯网络零成功不熔断、只降并发，见 `run()` 的主循环。
    """
    return {
        "index": index,
        "messages": [],
        "failures": [],
        "placements": [],
        "re_emit": 0,
        "missing": 0,
        "skips": {},
        "hard_uids": set(),
        "requested": 0,
        "requests": 0,
        "returned": None,
        "net_only": False,
    }


def _may_need_reemit(groups: Sequence[Mapping[str, object]]) -> bool:
    """本批**是否可能**触发硬超宽重出（静态判据，只看 `hints.width` 档位）。

    为什么不看译文：重出的名额必须在**主请求之前**就预留出来，那时还没有译文。
    保守估计是对的 —— `none` 档进不了 `_width_issue()` 的任何分支（`layout` 两张表都
    不认它），所以「有档位」是「可能硬超宽」的必要条件：宁可多留一个名额，
    也不能让宽度违规的译文因为「没预算重出」而卡住。
    """
    for group in groups:
        for entry in group["entries"]:  # type: ignore[index,union-attr]
            if str((entry.get("hints") or {}).get("width") or "none") != "none":
                return True
    return False


def _fetch_batch(
    *,
    sender: Callable[[dict, float], dict],
    body: Mapping[str, object],
    timeout: float,
    retries: int,
    use_response_format: bool,
    oversize: bool = False,
    timeout_oversize: float = OVERSIZE_TIMEOUT_DEFAULT,
    cfg: Mapping[str, object],
    rows: Sequence[Tuple[str, str]],
    pending: Sequence[Mapping[str, object]],
    index: int,
    allow_reemit: bool = True,
) -> dict:
    """处理一批的**网络与解析**部分：请求 → 解析 → 逐组校验 → 还原 → 宽度重出。

    本函数**只发请求、只算判定**，返回 `_new_outcome()` 结构 —— **不碰**
    `payload`（`entries`）/`counts`/`connection`/共享 `messages`，因此可以被
    `ThreadPoolExecutor` 并发调用；所有副作用由主线程 `_land_batch()` 按提交顺序落地。
    SQLite 连接始终只有一个线程在用。

    失败只落判定，不抛出（worker 抛出的异常由 `run()` 侧兜成该批失败）。

    本批的**所有**发请求动作（主请求、以及宽度硬超宽的 `_reemit` 重出）
    一律用 `effective` —— 端点不流式返回，超时即「整批生成时长上限」，超限批
    45 s 装不下就必须整体换成 `timeout_oversize`，只换主请求而漏掉重出那一路
    会让重出必超时。
    """
    effective = timeout_oversize if oversize else timeout
    outcome = _new_outcome(index)
    # **一批一份请求预算** —— 主请求 + 缺组补发 + 硬超宽重出共用（见
    # `BATCH_REQUEST_BUDGET`）。批进度行 / 批日志里的 `requests` 就取它的 `used`。
    budget = _RequestBudget(BATCH_REQUEST_BUDGET)
    budget.take()  # 主请求占第一个名额
    outcome["requests"] = budget.used
    # 本批请求了几组 —— 与「首轮回了几组」配对，用来统计模型退化。
    outcome["requested"] = len(pending)
    messages: List[str] = outcome["messages"]
    #: 本批的跳过计数（**每批一份**：共享一个 dict 会让 8 个线程互相踩）。
    skips: Dict[str, int] = outcome["skips"]

    def fail(
        group_entries: Sequence[Mapping[str, object]], why: str, row: Optional[dict] = None
    ) -> None:
        """整组失败：**只记判定**，`entries` 的 `status` / `why` 由 `_land_batch()` 改。

        不再向 `report.md` 的累加器投递（那两段改成从 `entries.json` 全量状态
        推导了），这里只攒「要写进 `rejects.json` 的行」与「失败 uid」。
        """
        outcome["failures"].append(
            {"entries": list(group_entries), "why": str(why), "row": row}
        )


    try:
        response = _send(sender, body, effective, retries)
    except Exception as exc:  # noqa: BLE001 - API 失败只落状态，不中止整个 run
        # 标记「纯网络失败」—— 主循环据此决定「降并发」还是「熔断」。
        outcome["net_only"] = _is_network_error(exc)
        messages.append(f"第 {index} 批请求失败：{exc}")
        for group in pending:
            if oversize:
                # （原文）：超限批按定义只含一个组，「组请求失败」本身就是
                # 「单组确实超出模型单次可承载范围」的那种失败 —— 归 `translate:truncated`
                # + `RESP_TRUNCATED`（可行动）而不是笼统的 `translate:api`。
                # `fail_group` 只改 `status` / `why`，**不碰 `translation`** ⇒ 满足
                #  判据 (b) 的「`Source` 一字不动」。
                row = _reject_row(
                    group["entries"],  # type: ignore[arg-type]
                    RULE_RESP_TRUNCATED,
                    f"超限批请求失败（{exc}），整组不写",
                )
                fail(group["entries"], WHY_TRUNCATED, row)
            else:
                fail(group["entries"], WHY_API)
        return outcome

    content, finish = _content_of(response)
    if finish == "length":
        messages.append(f"第 {index} 批响应触顶 max_tokens（finish_reason=length）")
        for group in pending:
            row = _reject_row(
                group["entries"],  # type: ignore[arg-type]
                RULE_RESP_TRUNCATED,
                "响应 finish_reason=length（触顶 max_tokens），整组不写",
            )
            fail(group["entries"], WHY_TRUNCATED, row)
        return outcome

    if content is None or not str(content).strip():
        #: `content` 缺失**或为空**都按 `translate:api` 处理（不是 shape）。
        # 消息里必须明写「响应 content 为空」并指向后端 —— 空白 content 最常见的
        # 成因是思考模式没关（输出整段进了 reasoning 字段），比指向 JSON 格式更可行动。
        messages.append(
            f"第 {index} 批响应 content 为空（finish_reason={finish or '缺失'}），"
            f"按 translate:api 处理：请查端点是否真的关掉了思考模式 / 是否支持 "
            f"response_format（未生效时输出会整段落在 reasoning 字段里）"
        )
        for group in pending:
            fail(group["entries"], WHY_API)
        return outcome

    try:
        parsed = parse_content(content, use_response_format)
    except ResponseShapeError as exc:
        messages.append(f"第 {index} 批响应不可解析（{exc}）：整批按 translate:shape 处理")
        for group in pending:
            row = mark_group_failure(group["entries"])  # type: ignore[arg-type]
            fail(group["entries"], WHY_SHAPE, row)
        return outcome

    # 缺组补发（三重校验之前）。`effective` 与主请求同一读超时。
    #
    # `returned` 取**首轮**回了几组（补发前）—— 它衡量的是「模型这一批退化了
    # 多少」，补发之后的组数已经被工具救回来了，拿它算退化会把问题掩盖掉。
    parsed_groups = parsed.get("groups") if isinstance(parsed, dict) else None  # type: ignore[union-attr]
    outcome["returned"] = len(parsed_groups) if isinstance(parsed_groups, list) else 0
    parsed = _repair_missing(
        sender,
        pending,
        parsed,
        cfg,
        rows,
        effective,
        retries,
        use_response_format,
        messages,
        budget=budget,
        # 留 1 个名额给下面的「硬超宽重出」：缺组是模型退化，宽度是硬约束，
        # 两者同批出现时不能再各花各的额度（前单批最坏 18 个请求）。
        # 本批压根没有宽度档位（`hints.width == none`）⇒ 不需要预留，补发可以多走一轮。
        reserve=1 if _may_need_reemit(pending) else 0,
    )
    outcome["requests"] = budget.used

    requested = {str(group["group_id"]) for group in pending}
    by_id: Dict[str, object] = {}
    for item in parsed["groups"]:
        if isinstance(item, Mapping) and item.get("group_id") is not None:
            group_id = str(item["group_id"])
            by_id.setdefault(group_id, item.get("items"))
            if group_id not in requested:
                messages.append(f"响应里多出未请求的组 {group_id}，已忽略")

    # 逐组匹配：一组坏掉不牵连整批
    passing: List[Tuple[Mapping[str, object], List[dict]]] = []
    for group in pending:
        group_id = str(group["group_id"])
        if group_id not in by_id:
            # 缺组 ≠ 翻坏（2026-11-17 裁决）：补发预算用尽仍没回来的组**保持原状态**
            # （一般是 todo），下一轮照常进候选重发；不写 rejects、不置 translate_failed。
            # 已拿到的组照常回填 —— 不能因为一组没回来就废掉同批其余组的译文。
            messages.append(
                f"组 {group_id} 补发后仍未出现在响应里：保持原状态（一般是 todo），"
                f"下轮重发（不判 translate:shape，不写 rejects）"
            )
            outcome["missing"] = int(outcome["missing"]) + 1
            continue
        items = _items_of_group(by_id[group_id])
        try:
            check_group_response(group["entries"], items)  # type: ignore[arg-type]
        except ResponseShapeError as exc:
            # 整组判死之前先逐条救 —— 只缺 1 条就整组重译太贵，而且重译还会再缺。
            subset_entries, subset_items, dropped = salvage_group_response(
                group["entries"], items  # type: ignore[arg-type]
            )
            if not subset_entries:
                messages.append(f"组 {group_id} 三重校验不过（{exc}）：整组不写")
                row = mark_group_failure(group["entries"])  # type: ignore[arg-type]
                fail(group["entries"], WHY_SHAPE, row)
                continue
            kept = {str(entry.get("uid")) for entry in subset_entries}
            lost = [
                entry for entry in group["entries"]  # type: ignore[union-attr]
                if str(entry.get("uid")) not in kept
            ]
            # 空槽不算「落 translate:shape」：它们没有待翻文本，失败落点会跳过（`_blank_slot()`）。
            messages.append(
                f"组 {group_id} 三重校验不过（{exc}）：救回 {len(subset_entries)} 条，"
                f"其余 {len(_fillable_entries(lost))} 条落 translate:shape（uid={dropped}）"
            )
            if lost:
                fail(
                    lost,
                    WHY_SHAPE,
                    _reject_row(
                        lost,
                        RULE_RESP_SHAPE,
                        f"组内响应缺/坏 {len(lost)} 条的 uid={dropped}，其余 {len(subset_entries)} 条已采用",
                    ),
                )
            # 只把救回来的子集往下传（entries 与 items 必须同构，见 salvage 的 docstring）。
            # `cache_key` 置空：整组缓存键对应的是**全组** uid ⊆，用子集去写会让
            # `_decode_cached()` 的「uid 集合必须相同」恒不成立（写了也永远命中不了，
            # 白占一行）。
            passing.append(
                ({**group, "entries": subset_entries, "cache_key": None}, subset_items)
            )
            continue
        passing.append((group, items))

    if not passing:
        return outcome

    # 还原 + 形状自检
    placed: List[dict] = []
    for group, items in passing:
        restored, why, problem = _restore_group(group, items)
        if why == WHY_PLACEHOLDER:
            # 「任一占位符还原不过 ⇒ 整批不写」是**安全**判据（缺 token 的译文比不翻
            # 更糟），但「整批」不该是 300 组：一组的 token 对不上就把同批其余组一起废掉，
            # 等于每批只有「全对」与「全丢」两种结局。改成组级隔离 —— 与下面
            # `WHY_SHAPE` 分支同构：只废该组、`continue` 处理其余组，本轮修好一处、
            # 其余照常推进。
            #
            # 不传 rejects 行：`translate:placeholder` 这类原因明文规定不写 `rejects.json`；
            # 且 `mark_group_failure()` 是 shape 专用（默认 `RULE_RESP_SHAPE`，还会把
            # `why` 写成 `WHY_SHAPE`），拿它落占位符行会把两种原因混成一种。证据不丢：
            # message 里带 `group_id` 与具体 `problem`，事后照样能判是漏 token 还是转义。
            messages.append(f"组 {group['group_id']} 占位符自检失败（{problem}）：整组不写")
            fail(group["entries"], WHY_PLACEHOLDER)
            continue
        if why == WHY_SHAPE:
            # `len(translation) == len(parts) == 1` 不成立：只废该组，不牵连整批
            messages.append(f"组 {group['group_id']} 形状自检失败（{problem}）：整组不写")
            row = mark_group_failure(group["entries"])  # type: ignore[arg-type]
            fail(group["entries"], WHY_SHAPE, row)
            continue
        placed.append({"group": group, "texts": restored})

    if not placed:
        return outcome

    # 宽度自检 + 硬超宽重出（同批次内最多一次）
    need_re_emit: List[dict] = []
    for record in placed:
        for entry in record["group"]["entries"]:
            text = record["texts"].get(str(entry["uid"]))
            if text is None:
                continue
            #: 模型原样抄回原文时，量到的是**英文原文**的宽度，报出来是纯噪音
            # （实测那条 151px）。按 `_measured_text` 比而不是 `text == original`：
            # 整条组件字面量的字节可能因回填顺序不同而不等，量的本来就是内层文本。
            echo = _measured_text(text) == _measured_text(str(entry.get("original") or ""))
            issue = _width_issue(
                _measured_text(text),
                str((entry.get("hints") or {}).get("width") or "none"),
                skips,
                _width_px_of(entry),
            )
            if issue is None:
                continue
            if issue["enforce"] == "hard":
                # echo 也照旧进重出：原文自己超限时，「再要一次更短的译文」仍是最后
                # 一次机会，压掉它等于放弃救这条（会另判「该翻未翻」）。
                need_re_emit.append(
                    {"group": record["group"], "entry": entry, "text": text, **issue}
                )
            elif echo:
                continue
            else:
                messages.append(
                    f"超宽告警（soft，不重出）：uid={entry['uid']} "
                    f"{issue['measured']}{issue['unit']} > {issue['limit']}{issue['unit']}"
                )

    hard_uids = {str(problem["entry"]["uid"]) for problem in need_re_emit}

    # `allow_reemit=False`（agent 后端）：超宽照常算、照常报，只是不重出 ——
    # 假 sender 的译文是查表得来的，重出还是同一份，白占预算；改短只能由主 Agent 做。
    if need_re_emit and allow_reemit:
        outcome["re_emit"] = 1
        reemit_groups: List[dict] = []
        seen: set = set()
        for problem in need_re_emit:
            group_id = str(problem["group"]["group_id"])
            if group_id in seen:
                continue
            seen.add(group_id)
            reemit_groups.append(
                {"group_id": group_id, "entries": list(problem["group"]["entries"])}
            )
        reemit_body = build_body({"groups": reemit_groups, "oversize": False}, cfg, rows)
        reemit_body["messages"][0]["content"] = (
            reemit_body["messages"][0]["content"] + _reemit_block(need_re_emit)
        )
        replaced = _reemit(
            sender,
            reemit_body,
            effective,
            retries,
            use_response_format,
            placed,
            messages,
            cfg=cfg,
            rows=rows,
            # 重出体里只有这几组，补发与替换都必须限制在它们之内（否则整批
            # 几十个没被问过的组会被误判成「缺组」再发一轮，译文也被第二轮覆盖）。
            scope=sorted(seen),
            budget=budget,
        )
        outcome["requests"] = budget.used
        if replaced:
            messages.append(f"重出 {len(replaced)} 组并采用重出译文（每组最多重出一次）")

    # 回填与写缓存的副作用一律留给 `_land_batch()`（worker 不许改 payload /
    # connection）。这里只把「成功组 + 译文」攒进判定，附上重出后仍需报的 uid 集合。
    outcome["placements"] = placed
    outcome["hard_uids"] = hard_uids
    return outcome


def _land_batch(
    outcome: Mapping[str, object],
    *,
    connection: "sqlite3.Connection",
    counts: Dict[str, int],
    messages: List[str],
    reject_rows: List[dict],
    failed_uids: set,
    skips: Dict[str, int],
    cfg: Mapping[str, object],
    glossary_hash: str,
    land_aliases: Optional[
        Callable[[Mapping[str, object], Mapping[str, Optional[str]]], int]
    ] = None,
) -> int:
    """把 `_fetch_batch()` 的判定落到 `payload` / `counts` / 缓存 / `rejects` 上。

    **只在主线程按提交顺序调用**：`entries.json` 的字节与串行执行逐字节相同，
    SQLite 连接也永远只有一个线程在写。返回本批成功回填的组数（熔断判据用）。

    `land_aliases`：一组新译文落盘后，把同一缓存键的别名组就地抄一遍。回调由
    `run()` 提供（它握着 `aliases` 表与 `counts`）；本函数只负责「在正确时机叫一次」，
    保持自己与别名表解耦。
    """
    messages.extend(outcome["messages"])  # type: ignore[arg-type]
    counts["re_emit"] += int(outcome["re_emit"])  # type: ignore[arg-type]
    # 补发后仍缺的组数：**只记数**，不碰条目状态（那些组保持 todo，下轮重发）。
    counts["missing_groups"] = counts.get("missing_groups", 0) + int(
        outcome["missing"]  # type: ignore[arg-type]
    )

    # ① 整组失败：改状态 + 记失败 uid + 汇总 rejects 行（顺序与串行时一致）
    for item in outcome["failures"]:  # type: ignore[union-attr]
        group_entries = list(item["entries"])
        _fail_entries(group_entries, str(item["why"]))
        # 空槽不进失败集合：`counts["translate_failed"]` 直接取这个集合的长度，
        # 把没有待翻文本的槽算进去会让「失败 N 条」与 rejects 的 uid 集合对不上。
        failed_uids.update(str(member.get("uid")) for member in _fillable_entries(group_entries))
        if item["row"] is not None:
            reject_rows.append(item["row"])

    # ② 每批一份的跳过计数并回全局
    for key, value in (outcome["skips"] or {}).items():  # type: ignore[union-attr]
        skips[key] = skips.get(key, 0) + int(value)

    hard_uids = outcome["hard_uids"] or set()  # type: ignore[assignment]
    placements = list(outcome["placements"] or [])  # type: ignore[arg-type]

    # ③ 回填 + 整组写缓存
    for record in placements:
        group = record["group"]
        texts = record["texts"]
        for entry in group["entries"]:
            text = texts.get(str(entry["uid"]))
            _land_entry(entry, text)
            counts["translated"] += 1
            if text is None:
                continue
            # 回填后复检**不**传 `skips`：同一批条目的跳过已在主自检里计过，重复计数会
            # 把「N 条」写成 2N（本条只为报「重出后仍超宽」）。
            issue = _width_issue(
                _measured_text(text),
                str((entry.get("hints") or {}).get("width") or "none"),
            )
            if issue is not None and str(entry["uid"]) in hard_uids:
                # agent 后端不重出（`allow_reemit=False`）⇒ 这里不能说「重出后仍超宽」，
                # 否则人是照着重出去查的，而那一轮根本没发生。
                where = "重出后仍超宽" if outcome.get("re_emit") else "超宽（未重出）"
                messages.append(
                    f"{where}，照常回填、交由 validate 终判：uid={entry['uid']} "
                    f"{issue['measured']}{issue['unit']} > {issue['limit']}{issue['unit']}"
                )
        key = str(group.get("cache_key") or "")
        if key:
            _cache_store(connection, key, str(group["group_id"]), texts, cfg, glossary_hash)
        # 整组校验通过 ⇒ 把单条译文记进原文表，供下次「同原文不同分组」复用。
        _orig_store(connection, group["entries"], texts, cfg, glossary_hash)
        # 同键别名组就地回填（不占请求、不占批次）。切片出的片没有别名表条目，
        # 回调自己会早退；整组 primary 才有。
        if land_aliases is not None and not group.get("split"):
            land_aliases(group, texts)  # type: ignore[arg-type]
    return len(placements)


def _stage_entries(
    root: str,
    work: str,
    only: Optional[Sequence[str]],
    retry_failed: bool,
    messages: List[str],
) -> Tuple[pathlib.Path, pathlib.Path, dict, dict]:
    """第 1 / 1.5 节：打开产物目录，并按需把上一轮的失败条目整组退回 `todo`。

    返回 `(out_dir, entries_path, payload, manifest)`。产物缺件、旧 schema 一律抛
    `TranslateError`（与 `apply.run` / `check.run` 同一句文案、同一个出口）。

    **`--retry-failed` 放在闸门之前**：闸门第 4 道是「按组重建往返」自检，它按**当前**
    entries 跑；重置会改 status 与 translation，所以必须先把重置落盘，闸门才检查的是
    将要发送的那份内容。放在 `glossary_hash` 之前也无害（那个检查只读 glossary.tsv）。
    复用 `entries.reset_statuses()` ⇒ 与 `--only` 完全同一套重置规则（整组扩展、
    起始阶段判定、`validate_schema` 自检），不另写一份。
    """
    # ---- 1. 产物目录（与 apply.run / check.run 同口径：out_dir_for + entries.json）
    out_dir = scan.out_dir_for(root, work)
    entries_path = scan.require_entries(out_dir, TranslateError)
    #: 旧产物（schema 1）拒跑 —— 阶段链与 `attempts` 在旧结构里不存在。
    manifest = scan.read_manifest(out_dir)
    schema_problem = scan.schema_error(manifest)
    if schema_problem:
        raise TranslateError(schema_problem)
    #: `structural.tsv` 声明晚于 scan ⇒ 拒跑并提示重扫：晚写的声明对已有条目没有
    #: 追溯力，照旧派工只会把「本来就该放行」的词当待译文本发出去。
    declaration_problem = scan.structural_error(manifest, out_dir)
    if declaration_problem:
        raise TranslateError(declaration_problem)
    payload = scan.load_entries(out_dir, TranslateError)

    if retry_failed:
        if only:
            raise TranslateError(
                "--retry-failed 与 --only 互斥：前者按状态整批重置失败条目，"
                "后者按 uid 重放指定条目；要重放指定条目就别带 --retry-failed"
            )
        try:
            reset = entries.reset_statuses(payload, (STATUS_FAILED,))
        except entries.EntriesError as exc:
            raise TranslateError(f"重置 translate_failed 失败: {exc}") from exc
        if reset["uids"]:
            entries.save(entries_path, payload)
            dropped = entries.drop_rejects(out_dir / "rejects.json", reset["expanded"])
            messages.append(f"已重置 {len(reset['uids'])} 条 translate_failed → todo")
            if dropped:
                messages.append(f"同时清掉 rejects.json 里属于这些组的旧记录 {dropped} 行")
        else:
            messages.append("没有 translate_failed 条目可重置（--retry-failed 为空操作）")
    return out_dir, entries_path, payload, manifest


def _stage_gate(
    root: str,
    work: str,
    out_dir: pathlib.Path,
    manifest: dict,
    gate_checked: bool,
    messages: List[str],
) -> None:
    """第 2 节：闸门（纯只读，不改任何文件）；重放路径已由调用方复验。

    **闸门结论复用**。第 4 道（按组重建往返）实测要跑 5,675 组 `plan_file`，
    而它在「输入 / 产物 / 三哈希都没变」时必然给同一结论 —— 凭据落在
    `manifest.gate_stamp`，由 `check` 写、这里只读。

    **第 0 道永远跑**：存档指纹是 stat 级比对，挡住的是「半新半旧的存档」，
    省掉它省不了几毫秒却能把整轮工作作废。所以快路径省的是 1–8 道，不是第 0 道。
    """
    if gate_checked:
        messages.append("重放：闸门与三哈希已由 run 复验，本阶段不重跑 check")
        return
    reusable, why = check.gate_stamp_reusable(out_dir, manifest)
    if reusable:
        save_state = check.save_state_gate(root, out_dir)
        if not save_state.get("ok"):
            reusable = False
            why = "第 0 道存档指纹不通过（scan 之后存档被改过）"
    if reusable:
        # `stderr` 而不是 stdout：这是「本轮省了多少工作」的运行时事实，
        # 与 `progress` 同一条流（可被 `2>/dev/null` 关掉），不污染 stdout 摘要。
        print(
            "闸门结论复用（manifest.gate_stamp）：上次 gate=pass、entries.json 与"
            "存档指纹均未变，本轮跳过第 1–8 道，第 0 道存档指纹照跑",
            file=sys.stderr,
            flush=True,
        )
        messages.append(f"闸门结论复用：{why}（第 0 道照跑）")
    else:
        messages.append(f"闸门未复用（{why}）：本轮重跑全量 check")
        try:
            gated = check.gate(root, work=work)
        except check.CheckError as exc:
            raise TranslateError(str(exc)) from exc
        if gated["gate"] != check.GATE_PASS:
            raise TranslateError(_gate_error(gated))


def _stage_environment(
    out_dir: pathlib.Path,
    manifest: Mapping[str, object],
    agent_mode: bool,
) -> Tuple[str, pathlib.Path, str, int, dict]:
    """第 3 / 3.5 / 4 节：术语表哈希 → 术语快照 → 配置。

    返回 `(digest, glossary_path, stale_snapshot, stale_files, cfg)`；`digest` 是术语表的
    冻结哈希，下面几节（原文表复用、组缓存键、派工单抬头）都要用它，`glossary_path`
    则被「空表拦截」与派工单复用 —— 路径只算一次，不散在四个地方各拼一遍。

    **配置在最后读**：它是唯一可能因「缺密钥」而终止的一步，排在只读检查之后，
    就不会出现「密钥没配，却先把术语表报成已变更」这种误导顺序。
    这里**不校验** `cfg["prompt_version"] == PROMPT_VERSION`：`entries.cache_key()`
    已经把 `prompt_version` 算进缓存键，配置改成别的版本后旧缓存自然不命中 —— 这正是
    我们要的「自动失效」。硬报错反而挡住了一次合法配置变更，且保护不了任何东西
    （不同 `prompt_version` 各占一段缓存，不互相污染）。
    """
    # ---- 3. 术语表哈希（冻结后改动即终止）
    glossary_path = out_dir / "glossary.tsv"
    if not glossary_path.is_file():
        raise TranslateError(f"缺少 {glossary_path.name}，请重跑 check")
    digest = glossary.frozen_hash(glossary_path)
    if str(manifest.get("glossary_hash") or "") != digest:
        raise TranslateError("glossary.tsv 已变更，请重跑 check")
    # ---- 3.5 agent 回填的术语快照（派工后改过术语表 ⇒ 本轮不采用旧回填）
    stale_snapshot, stale_files = ("", 0)
    if agent_mode:
        stale_snapshot, stale_files = _check_agent_snapshot(out_dir, digest)

    # ---- 4. 配置（缺密钥由 config 自己抛，不包装、不回显、不回退其它后端）
    cfg = config.load(require_key=not agent_mode)
    # 写回译文时同样要认配置追加与本图声明的 structural 词，与 `scan` 保持同一份识别口径。
    try:
        registry.apply_config(cfg, out_dir)
    except registry.RegistryError as exc:
        raise TranslateError(str(exc)) from exc
    return digest, glossary_path, stale_snapshot, stale_files, cfg


def _stage_observer(
    out_dir: pathlib.Path, cfg: Mapping[str, object], agent_mode: bool
) -> "_Observability":
    """第 4 节尾：建观测器，api 路线清掉上一轮的 agent 派工件。

    观测器**开班即建**（构造无磁盘动作）。理由是「空转轮次也要留痕」：「无待翻条目」
    那条早退路径在它下面几十行就 return 了，建晚了那一轮就一条记录都没有 —— 而
    「这一轮 0 请求」恰恰是需要被记录的结论，不是不需要记录的理由。

    api 路线**过了前三步**（产物 / 闸门 / 术语表哈希）才清 agent 派工件：清早了会在
    「闸门没过、这一轮根本没跑」的情况下把上一轮可用的派工单删掉。清的理由：清单还在
    就等于宣布「还没翻完」，人会对着一份已被 api 取代的清单反复派工；译文清单
    （`agent-translations.jsonl` / `*.translated.jsonl`）**不清**，那是输入。
    """
    observe = _Observability(out_dir, cfg)
    if not agent_mode:
        _clean_agent_artifacts(out_dir)
    return observe


def _prefill_from_orig(
    payload: dict,
    out_dir: pathlib.Path,
    entries_path: pathlib.Path,
    only: Optional[Sequence[str]],
    cfg: Mapping[str, object],
    digest: str,
    agent_mode: bool,
    messages: List[str],
) -> Tuple["sqlite3.Connection", int, int]:
    """原文表预填：打开缓存连接，按「原文 + 位宽」把整组命中直接填掉。

    返回 `(connection, orig_filled, orig_groups)`。连接由调用方持有并负责关闭
    （早退路径上也要关 —— Windows 上不关会删不掉产物目录）。

    **必须在 `_select_groups()` 之前跑**：填完的条目已不是 `todo`，`_candidate_groups()`
    天然把它们排除；整组都填满的组因此完全不出现在待发集合里 —— 这就是「整组命中不发请求」。
    """
    # ----：原文表预填（必须在 `_select_groups()` **之前**）
    connection = (
        # agent 后端用 `:memory:`：同一套 DDL 与查询，只是不落盘 —— agent 译文
        # 一旦进 `cache.sqlite`，日后跑 `--backend api` 会白拿子代理译文，
        # 两条路线的对比就失去意义。
        _open_cache(pathlib.Path(":memory:"))
        if agent_mode
        else _open_cache(out_dir / CACHE_FILE)
    )
    if agent_mode:
        # 空库必然 0 命中，跳过省一次全表扫描（原文表只服务于 API 侧复用）。
        orig_filled = orig_groups = 0
    else:
        pruned = _cache_prune(connection, cfg)
        if pruned:
            messages.append(
                f"缓存回收：清掉 {pruned} 行更早版本的组缓存"
                f"（保留最近 {CACHE_KEEP_VERSIONS} 代，当前"
                f" {str(cfg.get('prompt_version') or PROMPT_VERSION)}）"
            )
        # `--only` 同样不查**原文级**缓存：它按「原文 + 位宽」直接回填译文，
        # 改译时原文一字未变 ⇒ 必然把旧译文填回来，条目随即不再算候选（整轮 0 请求），
        # 人点名的「改」被静默吃掉。与下面组缓存那条是同一个理由，两处必须同时跳过
        # —— 少跳一处，「改了没生效」照样会发生。
        if only:
            orig_filled = orig_groups = 0
        else:
            orig_filled, orig_groups = _fill_from_orig(payload, connection, cfg, digest)
    if orig_filled:
        # 立刻落盘：下面「无待翻条目」那条早退路径不写 `entries.json`，不写就等于白填。
        entries.save(entries_path, payload)
        messages.append(
            f"原文表命中：{orig_groups} 组 / {orig_filled} 条按原文+位宽直接复用，"
            "整组不再发请求"
        )
    return connection, orig_filled, orig_groups


def _finalize(
    out_dir: pathlib.Path,
    payload: dict,
    counts: dict,
    messages: List[str],
    *,
    backend: str,
    agent_mode: bool,
    observe: "_Observability",
    started: float,
    only: Optional[Sequence[str]],
    cfg: Mapping[str, object],
    translations: Mapping[str, object],
    rows: Sequence[Tuple[str, str]],
    outcome: Mapping[str, object],
) -> dict:
    """收尾：agent 重导 → 统计 / 诊断 / 拒收 / 报告 / manifest → 本轮摘要 → `round` 行。

    返回 `{"ok", "out_dir", "counts", "messages"}`。

    `outcome` 是**本轮留痕集合**（六个只在收尾时才用到的值，一路传参会把签名撑到 20 个）：
    `rejects`（本轮新增拒收）、`circuit`（熔断标记）、`circuit_line`（熔断说明，
    未熔断为 `None`）、
    `alias_unlanded`（别名没抄到的槽）、`skips`（补漏跳过计数）、
    `degraded_batches`（退化批数）、`max_groups`（当前组数上限）。

    **顺序不可换**：先落 `stats`（下面读它算耗时），再重签 `gate_stamp`（按**当前**
    `entries.json` 重签，否则下一轮必因 stat 已变判失效），最后才印摘要 —— 摘要里的
    数字有一部分就是前面几步刚定下来的。
    """
    rejects = outcome["rejects"]
    circuit = bool(outcome["circuit"])
    circuit_line = outcome["circuit_line"]
    alias_unlanded = outcome["alias_unlanded"]
    skips = outcome["skips"]
    degraded_batches = int(outcome["degraded_batches"] or 0)
    max_groups = int(outcome["max_groups"] or 0)

    if agent_mode:
        # 收尾重导：判据与进场同源（同一支 `_select_groups(agent=True)`），不另立
        # 第三种「待翻」定义。早退分支与这里都必须导，否则上一轮的清单会变成幽灵。
        remaining = _select_groups(payload, only, agent=True)
        # 与进场同一条去重口径：别名组不派工（它们的译文在 primary 落盘时就抄过了；
        # 没抄成的仍留 `todo`，下一轮重新成为候选 —— 那时 owner 若已 written，
        # `_split_dedup()` 会把它保留成 primary 自己翻，不会永久漏翻）。
        remaining_aliases: Dict[str, List[dict]] = {}
        if remaining:
            remaining, remaining_aliases = _split_dedup(remaining)
        counts["agent_waiting_groups"] = len(remaining)
        waiting_uids = _waiting_uids(remaining, translations)
        if remaining or not only:  # only 收窄没命中时不删清单（同早退分支的理由）
            # 待译组清单与派工单同进同退（见 `_write_agent_waiting()`）。
            _write_agent_waiting(out_dir, remaining, translations)
            batches, plan_obj = _agent_pack(remaining, cfg)
            exported = export_agent_batches(
                batches,
                out_dir,
                cfg,
                rows,
                plan=plan_obj,
                alias_counts=_alias_counts(remaining_aliases),
            )
            counts["agent_batches"] = exported["batches"]
            counts["agent_items"] = exported["items"]
            counts["agent_inflight"] = exported["inflight"]
            messages.append(
                f"派工清单已重写：待译组 {len(remaining)} / 批 {counts['agent_batches']}"
                f" / 条目 {counts['agent_items']}"
                if counts["agent_batches"]
                else "派工清单已删除（无待译组）"
            )
            if exported["inflight"]:
                numbers = "、".join(str(no) for no in exported["inflight_batches"])
                messages.append(
                    f"另有 {exported['inflight']} 批在途（第 {numbers} 批）：原派工单原地保留，"
                    "等它回填，不要重发"
                )
            messages.append(agentplan.summary_line(plan_obj))
            if plan_obj.get("recommend") == "api" and remaining:
                messages.append(
                    "体量超出 agent 预算：按 SKILL.md 的「批次计划与后端选择」问用户"
                    "（API 提速 / 继续 agent），不要静默直接派"
                )
        else:
            messages.append("派工清单未动（--only 收窄没命中，全图可能仍有待翻）")

    _write_stats(out_dir, counts, elapsed=time.monotonic() - started)
    # 只读诊断面：主 Agent 要查「某条现在什么状况 / 某条原文在不在」时用它，
    # 不必去开 160 MB 的 `entries.json`。只收非终态 + 空转 + 人工裁决保留。
    try:
        status_rows = entries.write_status(out_dir, payload)
    except OSError as exc:
        messages.append(f"诊断清单写入失败（{exc.__class__.__name__}），不影响本轮结果")
    else:
        messages.append(f"诊断清单：{status_rows} 条 → {entries.STATUS_FILE}")
    # **无条件**调用 —— 本次没失败就传空 rows，等于清掉上一轮遗留的 translate 行
    #（「失败后重试成功也不清旧行」正是无条件写回要修的缺陷之一）。
    _write_stage_rejects(out_dir / "rejects.json", rejects)
    # 直接用内存里的 `payload`（就是上面刚 `_save_entries()` 出去的那一份），不再
    # `entries.load()` 一遍 —— 实测 163 MB / 20,561 条，末尾多解析一次纯属白烧。
    # 两段清单是 payload 的纯函数（见 `_report_sections` 文档），读写同一份数据即可。
    _write_report(out_dir, payload, circuit_line)
    manifest = entries.read_json_map(out_dir / "manifest.json")
    if manifest:
        # 本轮改过 `entries.json`（status / translation），凭据里的失效条件必须按
        # **当前**产物重签，否则下一轮必因「stat 已变」判失效、复用永远不命中。
        # 只重签失效条件，闸门结论与三哈希沿用 manifest 里已有的值（不重判）。
        manifest["gate_stamp"] = check.refresh_gate_stamp(out_dir, manifest)
        # `stage` 由阶段链派生。真产出 = 本轮确实译出了条目；一条都没译出来
        #（全缓存命中 / 全失败）不推进阶段链，但仍照常记 `attempts`。
        scan.record_stage(
            manifest, STAGE_TRANSLATED, produced=counts["translated"] > 0
        )
        # 与阶段链同一条口径：没真翻过就不算这一轮的账（见 `_backend_landed`）。
        if _backend_landed(counts):
            manifest["backend"] = _backend_record(backend)
        scan.write_manifest(out_dir / "manifest.json", manifest)

    #: 同键别名里「本轮没抄到译文」的槽必须可见。每轮重写（含空表），
    # 否则上一轮的清单会留着，让人以为这一轮还有漏抄。
    counts["alias_unlanded"] = len(alias_unlanded)
    _write_alias_unlanded(out_dir, alias_unlanded)
    if alias_unlanded:
        messages.append(
            f"同键别名 {len(alias_unlanded)} 条本轮无对应 primary（保持 todo，"
            "见 lists/alias-unlanded.txt）"
        )

    # 补漏：跳过必须可见（不许静默）。
    if skips.get("component_pages"):
        messages.append(
            f"成书组件页跳过行数判据 {skips['component_pages']} 条"
            "（渲染文本需解析组件，不作行数判定）"
        )

    # 退化批只在**真发生过**时说出来。它是「模型这一批没吃完」的观测值，
    # 不是错误：`_repair_missing` 已经把缺的组补回来了，交付质量不受影响。连续出现
    # 才说明 `max_groups_per_batch` 可以再调小（当前上限一并报出来，方便直接改配置）。
    if degraded_batches:
        limit_text = str(max_groups) if max_groups > 0 else "不限"
        messages.append(
            f"退化批 {degraded_batches}（返回组数 < 请求一半），当前上限 {limit_text}"
        )

    if agent_mode:
        # 不报请求数：agent 轮 `observe.count` 恒 0（sender 没包观测），报出来只会误导。
        messages.append(
            f"translate（agent）：候选组 {counts['groups']} / 已回填 {counts['translated']} 条"
            f" / 待译组 {counts['agent_waiting_groups']}"
            f" / 缺 {waiting_uids} 条 uid（见 {AGENT_WAITING_FILE}）"
            f" / 导出批 {counts['agent_batches']} / 覆盖 {counts['agent_duplicate_uids']}（总清单优先）"
        )
    else:
        messages.append(
            f"translate：组 {counts['groups']} / 请求 {counts['requests']}"
            f"（待发组 {counts['requested_groups']}） / "
            f"缓存命中 {counts['cache_hit_groups']} / 译文 {counts['translated']} / "
            f"失败 {counts['translate_failed']}"
        )
    # 正常收尾：先落 `round` 行（含本轮 usage 合计），再返回。
    observe.close(
        {
            "backend": backend,
            "ok": counts["translate_failed"] == 0
            and counts["missing_groups"] == 0
            and not circuit,
            "groups": counts["groups"],
            "batches": counts["batches"],
            "degraded_batches": degraded_batches,
        }
    )
    return {
        # 缺组仍让退出码非 0（这一轮确实没译完），只是不再污染失败态与 `rejects.json`。
        "ok": counts["translate_failed"] == 0 and counts["missing_groups"] == 0 and not circuit,
        "out_dir": str(out_dir),
        "counts": counts,
        "messages": messages,
    }


def _batch_thresholds(
    cfg: Mapping[str, object],
    groups: Sequence[Mapping[str, object]],
    agent_mode: bool,
    glossary_path: pathlib.Path,
    out_dir: pathlib.Path,
    connection: "sqlite3.Connection",
) -> Tuple[int, int, int, List[Tuple[str, str]]]:
    """切批的三条上限 + 冻结术语表 → `(batch_size, max_chars, max_groups, rows)`。

    `rows` 是 `sorted(frozen.items())`：固定顺序 ⇒ 同 `glossary_hash` 的 system content
    逐字节一致；它同时是派工单的术语栏来源。

    **空表二次拦截放在这里**（而不是只在 `check` 里）：`check` 第 5 道已经改成
    「0 行 + 有候选 ⇒ blocked」，但 `run --only` 走 `gate_checked=True` 会**跳过第 5 道**
    （闸门与三哈希已由 run 复验）—— 那是当前唯一的绕过口，只在 check 拦不够。
    口径与 check 同源（`glossary.load_candidates`）：候选表为空 ⇒ 本图确实没有专名要冻结，
    空表是**唯一可能**的表（= 「没跑」），放行；有候选却交空表 ⇒ 等于把「未定稿」伪装成
    「已冻结」，V4 术语校验与跨条目一致性会全部静默失效。

    拦下来时要**先关连接再抛**：连接开得比原来早（`_prefill_from_orig` 为原文预填而开），
    不关的话 Windows 上删不掉产物目录。
    """
    # ---- 切批阈值（去重与切批都要用，先取出来）
    batch_size = int(cfg["batch_size"])
    max_chars = int(cfg["max_chars_per_batch"])
    # 第三道约束 —— 一批最多几个组（`batch_size` 限条目数，模型按组回包）。
    max_groups = _max_groups_of(cfg)
    if agent_mode:
        # agent 路线没有 `max_tokens`：条目数与字符数上限取消，只控「一口能吃几组」。
        # 取消后 `_is_oversize()` 恒假，`plan_batches()` 也不会再切片 —— 切片会把
        # 一个组拆成几片，子代理那边就没有「一组一译」可言了。
        batch_size = max_chars = 10**9
        # 与导出用的是同一份 caps（`_agent_pack`）：这一轮是「已齐的组回填」，
        # 与派工批次同口径，才不会出现「回填按 96 组切、派工按 60 组切」的错位。
        max_groups = _agent_pack(groups, cfg)[1]["caps"]["groups"]

    frozen = glossary.load_frozen(glossary_path)
    if not frozen:
        try:
            candidates = glossary.load_candidates(out_dir / "glossary.candidates.tsv")
        except glossary.GlossaryError as exc:
            # 候选表不可读 / 非 UTF-8：这是**输入坏了**，不是「本图没有专名」——
            # 既不能放行（空表照跑 =  违规），也不许把 GlossaryError 原样冒出去
            # （CLI 只会给 traceback）。统一转成 TranslateError，让人看得懂怎么修。
            connection.close()  # 早退必须关连接（先开 cache 是为了 `orig` 表的原文预填）
            raise TranslateError(str(exc)) from exc
        if candidates:
            connection.close()
            raise TranslateError(
                f"冻结术语表 {glossary_path.name} 是 0 行，但候选表里有 {len(candidates)} 条"
                f"专名待定稿（{out_dir / 'glossary.candidates.tsv'}）：空表照跑会让术语约束"
                "静默失效。请给候选表定稿后重跑 check，再翻"
            )
    rows = sorted(frozen.items())  # 固定顺序 ⇒ 同 glossary_hash 的 system content 逐字节一致
    return batch_size, max_chars, max_groups, rows


#: 同一 `uid` + 同一 `rule` 失败到这个次数就不再派发。
#:
#: 判据是「同因重复」而不是「失败几次」：换了个原因失败说明上一轮确实动了（可能是新
#: 问题），继续重发有意义；同一条同一条原因反复失败，重发就是纯粹的浪费 —— 实测对
#: 同一批条目重翻三轮，`entries.json` 一个字节都没变。
STALL_LIMIT = 2

#: 停派工清单（`lists/` 下）。派生件，每轮重写，无停派工条目即删文件。
STALLED_FILE = "stalled.tsv"


def stalled_uids(
    out_dir: pathlib.Path, payload: Mapping[str, object]
) -> Dict[str, Dict[str, object]]:
    """`{uid: {"rule": 原因, "count": 次数}}` —— 同因失败已达 `STALL_LIMIT` 的条目。

    数据源是 `lists/rejects-history.jsonl`（只增不减的留痕），不是 `rejects.json`
    —— 后者每阶段替换，只剩当前一轮，「连续几轮」根本无从判断。

    只数 `event == "reject"`：`idle_pending` 是「待人工裁决」，不是失败；把它算进来会
    让「等人决定」的条目被误判成「翻不动」。同一 uid 有多条原因时取**次数最多的那条**
    —— 那才是它真正卡住的地方。

    **`todo` 不算停**：状态被退回 `todo` 只有一条路 —— 用户显式 `--retry-failed`（或
    改完东西重跑）。那时他明确要求再试一次，工具不该替他拒绝；而只要这次又失败，
    状态回到失败态，下一轮立刻重新计入。这条不是放宽判据，而是把「自动重发」与
    「人工要求重试」分开：前者正是「翻三轮零变化」那条路。
    """
    pending = {
        str(entry.get("uid"))
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("status") or "") == STATUS_TODO
    }
    tally: Dict[Tuple[str, str], int] = {}
    for row in entries.load_rejects_history(out_dir / "rejects.json"):
        if str(row.get("event") or "reject") != "reject":
            continue
        rule = str(row.get("rule") or "").strip()
        if not rule:
            continue
        uids = row.get("uid")
        for uid in uids if isinstance(uids, (list, tuple)) else [uids]:
            if not str(uid or "") or str(uid) in pending:
                continue
            key = (str(uid), rule)
            tally[key] = tally.get(key, 0) + 1
    worst: Dict[str, Dict[str, object]] = {}
    for (uid, rule), count in tally.items():
        if count < STALL_LIMIT:
            continue
        current = worst.get(uid)
        if current is None or count > int(current["count"]):  # type: ignore[arg-type]
            worst[uid] = {"rule": rule, "count": count}
    return worst


def _write_stalled(
    out_dir: pathlib.Path,
    payload: Mapping[str, object],
    stalled: Mapping[str, Mapping[str, object]],
) -> int:
    """把停派工条目落成 `lists/stalled.tsv`（无则删文件），返回条数。

    **不改状态、不改 `ok`**：它们停在 `todo` / `rejected`，所以写回前置照旧拒绝它们
    —— 不虚报完成。这张表只回答「哪些条目再发也没用、该换路线或交人工」。
    """
    path = pathlib.Path(out_dir) / "lists" / STALLED_FILE
    rows: List[Mapping[str, object]] = []
    if stalled:
        originals = {
            str(entry.get("uid")): entry
            for entry in payload["entries"]  # type: ignore[index]
            if str(entry.get("uid")) in stalled
        }
        for uid in sorted(stalled):
            info = stalled[uid]
            entry = originals.get(uid) or {}
            original = str(entry.get("original") or "").replace("\t", " ").replace("\n", " ")
            rows.append(
                {
                    "uid": uid,
                    "original": original[:80],
                    "rule": str(info["rule"]),
                    "count": int(info["count"]),  # type: ignore[arg-type]
                    "where": f"{entry.get('source_file') or '?'} · {entry.get('field_path') or '?'}",
                }
            )
    if not rows:
        try:
            path.unlink()
        except OSError:
            pass  # 本来就没有：删不掉不是错误
        return 0
    lines = [
        *entries.scope_header("stalled"),
        "# uid<TAB>原文（首 80 字）<TAB>原因<TAB>同因次数<TAB>位置",
        "# 这些条目同一原因已连续失败到上限，**重发零收益**：换路线（改载体 / 手工写回）"
        "或人工裁决；状态仍是 todo / rejected，写回前置照旧拒绝它们。",
    ]
    for row in rows:
        lines.append(
            "\t".join(
                [
                    str(row["uid"]),
                    str(row["original"]),
                    str(row["rule"]),
                    str(row["count"]),
                    str(row["where"]),
                ]
            )
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    sources.atomic_write_text(path, "\n".join(lines) + "\n")
    return len(rows)


def _drop_stalled(
    groups: List[dict],
    stalled: Mapping[str, Mapping[str, object]],
    out_dir: pathlib.Path,
    payload: Mapping[str, object],
    messages: List[str],
) -> List[dict]:
    """整组都停 ⇒ 本轮不派发；只停一部分 ⇒ **照发整组**。

    为什么不做「按条剔除」：一组是共享语境的单位（一块牌子的四个面、`extra` 里的
    两段），拆开送会让译文失去上下文，还会让回包侧把「没问的那几条」当成缺条目。
    而「只停一部分」本身就说明这一组里有从没失败过的新条目 —— 整组再试一次是对的。
    """
    count = _write_stalled(out_dir, payload, stalled)
    if not count:
        return groups

    def _all_stalled(group: Mapping[str, object]) -> bool:
        members = group.get("entries") or []
        return bool(members) and all(
            str(entry.get("uid")) in stalled for entry in members  # type: ignore[union-attr]
        )

    kept = [group for group in groups if not _all_stalled(group)]
    skipped = len(groups) - len(kept)
    if skipped:
        messages.append(
            f"停派工：{skipped} 组（{count} 条）同一原因已连续失败 {STALL_LIMIT} 次，"
            f"本轮不派发（重发零收益）；明细见 lists/{STALLED_FILE}，"
            "状态仍是 todo / rejected，写回前置照旧拒绝"
        )
    else:
        messages.append(
            f"停派工：{count} 条同因失败已达 {STALL_LIMIT} 次，但它们所在的组还有"
            f"从未失败的条目，整组照发（明细见 lists/{STALLED_FILE}）"
        )
    return kept


def _pick_groups(
    payload: Mapping[str, object],
    only: Optional[Sequence[str]],
    agent_mode: bool,
    out_dir: pathlib.Path,
    stale_snapshot: str,
    stale_files: int,
    digest: str,
    messages: List[str],
) -> Dict[str, object]:
    """待翻集合：选组 → 别名分流 → （agent）按译文清单分 ready / waiting。

    别名组**不进批、不发请求**：同键 ⇒ 提示词逐字节相同 ⇒ 译文必然相同，落盘后
    由 `_land_aliases()` 按位置抄。标记缺失（旧产物）时全部按 primary，与原来一致。

    agent 后端的 ready / waiting 分流不可省：缺条目的组若照发，假 sender 会拼成
    「组内少 uid」，整组被判 `translate:shape` —— 把「还没翻」污染成「翻坏了」。
    """
    groups_all = _select_groups(payload, only, agent=agent_mode)
    # 停派工判定放在选组**之后**：`--only` 显式点名时也照拦 —— 重发同一批同因失败的
    # 条目正是「零变化」那条路的起点，`--only` 不该成为绕过它的后门。
    groups_all = _drop_stalled(
        groups_all, stalled_uids(out_dir, payload), out_dir, payload, messages
    )
    marked_aliases: Dict[str, List[dict]] = {}
    if groups_all:
        groups_all, marked_aliases = _split_dedup(groups_all)
    alias_groups_total = sum(len(items) for items in marked_aliases.values())
    if alias_groups_total:
        alias_chars = sum(
            len(str(row.get("original") or ""))
            for items in marked_aliases.values()
            for group in items
            for row in group["entries"]  # type: ignore[index]
        )
        messages.append(
            f"去重标记：{alias_groups_total} 组 / {alias_chars} 字符是同键别名，"
            "不进批、不发请求（primary 落盘后按位置抄）"
        )

    translations: Dict[str, Optional[str]] = {}
    waiting: List[dict] = []
    ignored_rows: List[Tuple[int, int, str, str, str]] = []
    duplicate_uids = 0
    if agent_mode:
        if stale_snapshot:
            # 术语表在派工之后被改过：旧回填按旧术语翻的，一律不采用。
            # 说清「为什么」与「接下来会怎样」，否则执行者会以为工具把活儿弄丢了。
            messages.append(
                f"术语表在派工后改动过（派工快照 {stale_snapshot[:12]} ≠ 当前 {digest[:12]}）："
                f"本轮**不采用**旧回填 {stale_files} 份，按新术语表重新导出（批号继续往后）"
            )
            ignored_rows.extend(
                _quarantine_stale_backfill(
                    out_dir, stale_snapshot, time.strftime("%Y%m%d-%H%M%S")
                )
            )
        loaded, duplicate_uids, fresh_ignored = load_agent_translations(
            out_dir / AGENT_TRANSLATIONS_FILE,
            skip_dispatch=bool(stale_snapshot),
        )
        translations = loaded
        ignored_rows.extend(fresh_ignored)
        groups, waiting = _agent_ready(groups_all, translations)
    else:
        groups = groups_all
    return {
        "groups_all": groups_all,
        "groups": groups,
        "marked_aliases": marked_aliases,
        "alias_groups_total": alias_groups_total,
        "translations": translations,
        "waiting": waiting,
        "ignored_rows": ignored_rows,
        "duplicate_uids": duplicate_uids,
    }


def _export_waiting(
    out_dir: pathlib.Path,
    waiting: List[dict],
    translations: Mapping[str, Optional[str]],
    marked_aliases: Mapping[str, List[dict]],
    cfg: Mapping[str, object],
    glossary_path: pathlib.Path,
    only: Optional[Sequence[str]],
    counts: Dict[str, int],
    messages: List[str],
) -> Optional[dict]:
    """agent 后端首跑 / 译文未齐：只导出、不回填。

    `--only` 收窄没命中（waiting 空但有 only）**既不导出也不动清单** —— 那不代表
    全图没待翻，写成空表或删表都是误报（清单是派生件，下一轮全图跑才会重导回来）。
    """
    exported: Optional[dict] = None
    plan_obj: Optional[dict] = None
    if waiting or not only:
        export_rows = sorted(glossary.load_frozen(glossary_path).items()) if waiting else []
        batches, plan_obj = _agent_pack(waiting, cfg)
        exported = export_agent_batches(
            batches,
            out_dir,
            cfg,
            export_rows,
            plan=plan_obj,
            alias_counts=_alias_counts(marked_aliases),
        )
        counts["agent_batches"] = exported["batches"]
        counts["agent_items"] = exported["items"]
        counts["agent_inflight"] = exported["inflight"]
    counts["agent_waiting_groups"] = len(waiting)
    # 待译组清单与派工单同一次导出（每轮重写）：`--only` 收窄没命中时**不动**它，
    # 理由与不清派工单相同 —— 那不代表全图没待翻了，写成空表是误报。
    waiting_uids = _waiting_uids(waiting, translations)
    if waiting or not only:
        _write_agent_waiting(out_dir, waiting, translations)
    messages.append(
        f"translate（agent）：待译组 {len(waiting)} / 导出批 {counts['agent_batches']}"
        f" / 条目 {counts['agent_items']}"
        f" / 缺 {waiting_uids} 条 uid（见 {AGENT_WAITING_FILE}）"
    )
    if exported and exported.get("inflight"):
        # 在途批：上一轮派出去、回填文件还没出现。主 Agent 必须等它回来，
        # 不能把同一批再派一次。
        numbers = "、".join(str(no) for no in exported["inflight_batches"])
        messages.append(
            f"另有 {exported['inflight']} 批在途（第 {numbers} 批）：原派工单原地保留，"
            "等它回填，不要重发"
        )
    if waiting or not only:
        messages.append(agentplan.summary_line(plan_obj))
        if plan_obj is not None and plan_obj.get("recommend") == "api":
            messages.append(
                "体量超出 agent 预算：按 SKILL.md 的「批次计划与后端选择」问用户"
                "（API 提速 / 继续 agent），不要静默直接派"
            )
    return exported


def _is_oversize(group: Mapping[str, object], batch_size: int, max_chars: int) -> bool:
    rows = list(group["entries"])  # type: ignore[index]
    chars = sum(len(str(row.get("original") or "")) for row in rows)
    return len(rows) > batch_size or chars > max_chars


def _dedup_primaries(
    groups: List[dict],
    batch_size: int,
    max_chars: int,
    prompt_version: str,
    model: str,
    digest: str,
    messages: List[str],
) -> Dict[str, object]:
    """同轮去重：同一个组级缓存键只发一次。

    背景：`cache.sqlite` 只在**开局**查一次，本轮刚翻出来的组要到下一轮才进缓存 ⇒
    同一段文字在同一次运行里被反复送（实测 5,675 组只对应 2,888 个键，最狠的键出现
    698 次 —— 77% 的字符是重复劳动）。键已含 `parts` / `width` / `width_px` /
    `context` / `loc_type` + 版本 / 模型 / 术语哈希 ⇒ **同键即提示词逐字节相同**，
    所以这不是猜，是把「下一轮命中缓存」提前一步。

    超限组与切片后的片**不参与**：它们的键是片级的（`_split_group` 之后每片 entries
    不同），拿父组键当别名会把不同片的译文串起来。实测超大组只有 3 个（互不相同），
    用「可能多花 1~2 个 oversize 请求」换掉整条「片级别名」逻辑是划算的。
    """
    primaries: List[Mapping[str, object]] = []
    aliases: Dict[str, List[Mapping[str, object]]] = {}
    owners: Dict[str, Mapping[str, object]] = {}
    for group in groups:
        if _is_oversize(group, batch_size, max_chars):
            primaries.append(group)  # 键在后面的逐组打标里算（不参与去重）
            continue
        key = _cache_key_of(group["entries"], prompt_version, model, digest)  # type: ignore[arg-type]
        group["cache_key"] = key
        if key not in owners:
            owners[key] = group
            # 命中查询**推迟**到 `_cache_prefetch()`：这里只定键与去重归属。
            primaries.append(group)
            continue
        # 别名：不查库、不进批、不发请求，等 primary 落盘后按槽位顺序抄过来。
        group["cached_texts"] = None
        aliases.setdefault(key, []).append(group)

    if aliases:
        alias_groups = sum(len(items) for items in aliases.values())
        saved = sum(
            len(str(row.get("original") or ""))
            for items in aliases.values()
            for group in items
            for row in group["entries"]
        )
        messages.append(
            f"同轮去重：{alias_groups} 组 / {saved} 字符与 "
            f"{len(aliases)} 个缓存键重复，复用首批译文、不发请求"
        )
    return {"primaries": primaries, "aliases": aliases}


def _plan_batches_for(
    primaries: List[Mapping[str, object]],
    batch_size: int,
    max_chars: int,
    max_groups: int,
    agent_mode: bool,
    messages: List[str],
) -> List[dict]:
    """切批：只拿 primary 组（别名一个都不进批，也就不占请求）。

    api 再算一次紧凑装箱，**只有真的更少才采用** —— 「批数只减不增」因此是构造上
    成立的（first-fit 在极端分布上理论上也可能比顺序贪心多一批）；平手保留顺序贪心，
    分组与日志形态不变。agent 不算：派工单的顺序要给「按图区一段段翻」的直觉。
    """
    batches = plan_batches(primaries, batch_size, max_chars, max_groups)
    if not agent_mode:
        tight = plan_batches(primaries, batch_size, max_chars, max_groups, tight=True)
        if len(tight) < len(batches):
            messages.append(f"api 分批：{len(batches)} 批 → {len(tight)} 批（同预算内合并）")
            batches = tight
    return batches


def _write_projection_defects(
    out_dir: pathlib.Path, groups: Sequence[Mapping[str, object]]
) -> int:
    """派工前自检：请求投影里**一个字母都没有**的组件条目 —— 工具缺陷，不是待裁决。

    请求体只剩 `__MC_KEEP_n__` 时模型没有可翻的字，任何后端都只会照抄或回空，重翻
    多少轮都不变。这些条目**保持原状态**（不写 `idle_pending`、不改 `ok`），只落一张表
    让缺陷显式暴露 —— 记成「等人工裁决」等于让人去裁决一个工具 bug。

    只判**组件字面量**：纯格式符 / 纯颜色码的条目（`%s`、`§a`）是空槽那一档，不是投影
    缺陷，混进来会把这张表的信号冲掉。每轮重写；无缺陷时删文件（留着上一轮的行会让
    人以为这一轮还有）。
    """
    rows: List[Mapping[str, object]] = []
    for group in groups:
        for entry in group.get("entries") or []:  # type: ignore[union-attr]
            original = str(entry.get("original") or "")
            if not cmdkit.is_component_literal(original):
                continue
            masked, _fragments, _multi = _request_text_of(entry)
            if any(char.isalpha() for char in KEEP_PATTERN.sub("", masked)):
                continue
            rows.append(entry)
    path = pathlib.Path(out_dir) / "lists" / report.PROJECTION_DEFECT_FILE
    if not rows:
        try:
            path.unlink()
        except OSError:
            pass  # 本来就没有：删不掉不是错误
        return 0
    lines = [
        *entries.scope_header("projection-defect"),
        "# uid<TAB>source_file<TAB>field_path<TAB>原文（首 200 字）",
    ]
    for entry in rows:
        original = (
            str(entry.get("original") or "").replace("\t", " ").replace("\n", " ")[:200]
        )
        lines.append(
            "\t".join(
                [
                    str(entry.get("uid") or ""),
                    str(entry.get("source_file") or ""),
                    str(entry.get("field_path") or ""),
                    original,
                ]
            )
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(rows)


def _mark_cache_and_lookup(
    batches: List[dict],
    prompt_version: str,
    model: str,
    digest: str,
    only: Optional[Sequence[str]],
    connection,
) -> None:
    """按片补打缓存键 + 一次取回命中（原来每组一次 `SELECT`）。

    打标必须**在切批之后**：被切开的片各有自己的 `entries`，拿父组键会让几片互相
    覆盖；已打标的 primary 不重算 —— 它们的键必须是整组键，别名表就挂在整组键上。

    `--only` 是**人工点名重翻**（含写回后改译），这类请求不查缓存：缓存键由提示词 +
    原文算出，改译的输入与上次逐字节相同 ⇒ 必然命中 ⇒ 拿回同一份旧译文，人点名的
    「改」等于没改，而流程一路上报成功（写回判零字节空转），比报错更难发现。
    代价有界：`only` 已把候选收窄到被点名的组，至多多发这几个组的请求。
    """
    for batch in batches:
        for group in batch["groups"]:
            if "cache_key" in group:
                continue
            group["cache_key"] = _cache_key_of(group["entries"], prompt_version, model, digest)  # type: ignore[arg-type]

    # 同键多条时取**首见**那条的 `entries` 去解 —— 键是内容算出来的，同键即 uid 集合
    # 相同，取谁解出来的 `uid → 译文` 都一样。
    lookup: Dict[str, Sequence[Mapping[str, object]]] = {}
    for batch in batches:
        for group in batch["groups"]:
            if "cached_texts" in group:  # 别名组：恒 None，不查库
                continue
            lookup.setdefault(str(group["cache_key"]), group["entries"])  # type: ignore[arg-type]
    cached_by_key = _cache_prefetch(connection, lookup) if not only else {}
    for batch in batches:
        for group in batch["groups"]:
            if "cached_texts" in group:
                continue
            group["cached_texts"] = cached_by_key.get(str(group["cache_key"]))



def _save_entries(
    entries_path: pathlib.Path,
    payload: Mapping[str, object],
    state: Dict[str, float],
    force: bool = False,
) -> None:
    """节流口径与崩溃窗口见 `run()` 的「落盘节流」段。"""
    if not force:
        state["dirty"] = state.get("dirty", 0) + 1
        due = state["dirty"] >= SAVE_EVERY_BATCHES or (
            time.monotonic() - state["saved_at"]
        ) >= SAVE_INTERVAL
        if not due:
            return
    entries.save(entries_path, payload)  # type: ignore[arg-type]
    state["saved_at"] = time.monotonic()
    state["dirty"] = 0

def _is_cached(group: Mapping[str, object]) -> bool:
    return group.get("cached_texts") is not None

def _land_cached(
    group: Mapping[str, object],
    counts: Dict[str, int],
    messages: List[str],
    skips: Dict[str, int],
) -> None:
    """组级缓存命中：整组按 `uid` 回填，仍要过宽度自检。"""
    texts = group["cached_texts"]  # type: ignore[assignment]
    for member in group["entries"]:  # type: ignore[index]
        text = texts.get(str(member.get("uid")))  # type: ignore[union-attr]
        _land_entry(member, text)  # type: ignore[arg-type]
        counts["translated"] += 1
        if text is None:
            continue
        issue = _width_issue(
            _measured_text(text),
            str((member.get("hints") or {}).get("width") or "none"),
            skips,
        )
        if issue is not None:
            messages.append(
                f"缓存命中但超出显示限制（{issue['enforce']}）：uid={member.get('uid')} "
                f"{issue['measured']}{issue['unit']} > {issue['limit']}{issue['unit']}，交由 validate 终判"
            )

def _land_aliases(
    primary: Mapping[str, object],
    texts: Mapping[str, Optional[str]],
    marked_aliases: Mapping[str, List[dict]],
    aliases: Mapping[str, List[Mapping[str, object]]],
    counts: Dict[str, int],
    alias_unlanded: List[dict],
) -> int:
    """把 primary 的逐**位置**译文抄给同键别名组，返回回填的条目数。

    **必须按位置 zip，不能按 `slot` 值查表**（实测崩溃的根因）：

    * `entries.cache_key()` **不含 slot 值**（只含 `parts` / `width` / `width_px` /
      `context` / `loc_type` / 版本），`group_cache_key()` 只是「按 slot 升序把每条
      `cache_key` 串起来哈希」；
    * 所以「同键」只保证**内容序列相同**，**不保证 slot 数值相同**。实测里
      `emit()` 指纹合并出的 `text` 组 slot 是不连续的（0、2、3、4…1966），两个不同
      容器里的同内容组各有一套编号 —— 拿 slot 值当字典键查表必然落空，落空就传
      `None`，`_land_entry` 写 `[null]`，而 `[null]` **只有 face 组合法**，
      非 face 组会让 `entries.save()` 的 schema 自检抛错、整轮 translate 崩掉。

    正确做法：两边都按 slot 升序排序（与 `group_cache_key` 的排序同口径），再按
    **`parts` 序列**配对 —— slot 数值根本不参与。

    条数不同（键不该相同，只可能是键被谁改坏了）时**按 `parts` 逐槽对齐**：
    能对上的槽照抄，对不上的留 `todo` 并落 `lists/alias-unlanded.txt`。以前这里
    整组跳过、只打一行 message —— 实测 `Green Life Drink` 组（3 vs 2）的别名于是
    永远 `todo`，还得人工补一轮。

    宽度自检**不重复做**：`width` / `width_px` 都在缓存键里，别名与 primary 的判定
    逐字节相同，再报一遍只会让「698 个别名」刷出 698 条一样的告警。

    别名从哪来（去重前移后）：
    * **标记**（`scan` 打的 `dedup_role == "alias"` + `dedup_of == primary.gid`）——
      常态。别名组在 `_pick_groups()` 里已被 `_split_dedup()` 挑走，根本没进 `groups`，
      所以这里按 `group_id` 从 `marked_aliases` 取；
    * **现场算**（旧产物 / 同轮才出现的同键组）—— 标记缺失时退回原来的
      `aliases[cache_key]`。两条来源互斥（被标成别名就不会出现在 `groups` 里），
      不会重复回填同一条。
    """
    group_list = marked_aliases.get(str(primary.get("group_id")))
    if not group_list:
        key = str(primary.get("cache_key") or "")
        group_list = aliases.get(key) if key else None
    if not group_list:
        return 0
    primary_sorted = sorted(
        primary["entries"], key=lambda member: int(member.get("slot") or 0)  # type: ignore[index,union-attr]
    )
    # 按原文分桶：同键组之间 slot 数值不保证相同（见本函数开头），
    # 但**同一槽的原文序列**一定相同 —— 那就是对齐键。桶内保持 slot 升序。
    # schema 3 不再落 `parts`（恒等于 `[original]`），这里直接用 `original`；
    # 逐行建模下两者等价，桶键从「长度 1 的元组」变成裸串，一一对应不变。
    donors: Dict[str, List[Mapping[str, object]]] = {}
    for member in primary_sorted:
        donors.setdefault(str(member.get("original") or ""), []).append(member)
    landed = 0
    for alias in group_list:
        alias_sorted = sorted(
            alias["entries"], key=lambda member: int(member.get("slot") or 0)  # type: ignore[index,union-attr]
        )
        # 游标**每个别名组各一份**：同原文的多个槽（同一容器里重复的原文）
        # 按出现顺序依次取 donor；换一个别名组要从头开始 —— 每个别名组都对应
        # 完整的一组译文，游标跨组共享会让第二组起全部落空（实测 698 组别名）。
        cursor = {key: 0 for key in donors}
        for member in alias_sorted:
            bucket_key = str(member.get("original") or "")
            bucket = donors.get(bucket_key) or []
            index = cursor.get(bucket_key, 0)  # type: ignore[arg-type]
            if index >= len(bucket):
                # 本轮没人为这一槽翻过（primary 组比别名组短 / 该槽还没回填）⇒ 保持 todo。
                # 以前这里整组跳过：一条都抄不到，别名永远 `todo`，还得人工补一轮。
                alias_unlanded.append(
                    {
                        "uid": str(member.get("uid")),
                        "group_id": str(alias.get("group_id")),
                        "original": str(member.get("original") or "")[:80],
                    }
                )
                continue
            donor_uid = str(bucket[index].get("uid"))
            if donor_uid not in texts:
                # 该 primary 本轮没拿到译文（切片 / 未回填）：**绝不能落 None** ——
                # 非 face 组会写成 `[null]`，`entries.save()` 的 schema 自检会整盘拒写。
                alias_unlanded.append(
                    {
                        "uid": str(member.get("uid")),
                        "group_id": str(alias.get("group_id")),
                        "original": str(member.get("original") or "")[:80],
                    }
                )
                continue
            cursor[bucket_key] = index + 1
            _land_entry(member, texts[donor_uid])  # type: ignore[arg-type]
            counts["translated"] += 1
            landed += 1
    return landed


def _smoke_check(
    sender: Callable[..., object],
    batches: List[dict],
    cfg: Mapping[str, object],
    rows: object,
    timeout: float,
    retries: int,
    use_response_format: bool,
    digest: str,
    out_dir: pathlib.Path,
    counts: Dict[str, int],
    messages: List[str],
    connection,
    observe,
    backend: str,
    agent_mode: bool,
) -> Optional[dict]:
    """冒烟试译：常规批前置、独立请求、不回填 / 不改状态 / 不计入 `translated`。

    **凭据复用**：冒烟探的是「端点 + 模型 + 提示词现在还能正常回包」，判据只有 5 项
    （见 `_smoke_key`）。这 5 项都没变时再冒一次烟，结论必然相同 —— 白花一个请求，
    还让重跑多一个失败点（实测重跑就常被这一下绊住）。凭据只认上次**真通过**的那套：
    失败时 `_drop_smoke()` 会把文件删掉。

    agent 后端整块跳过：子代理不是端点，没有「端点 + 模型 + 提示词还能不能回包」这
    回事；冒烟只会白读一次 `smoke.json`。

    失败时返回早退结果（`ok=False`）：整批不发、`entries.json` 不动，但冒烟那一次
    请求是真的花掉了 —— `counts["requests"]` 必须填真实值，否则 CLI 会印「请求 0」。
    """
    pending_any = (not agent_mode) and any(
        not _is_cached(group) for batch in batches for group in batch["groups"]
    )
    if not pending_any:
        return None
    # 只拿**未命中缓存**的常规批做冒烟（命中缓存的组没有请求可冒烟）
    smoke_batch = next(
        (
            batch
            for batch in batches
            if not batch["oversize"]
            and any(not _is_cached(group) for group in batch["groups"])
        ),
        None,
    )
    sample = None
    if smoke_batch is not None:
        sample = _smoke_sample(
            {
                "groups": [
                    group for group in smoke_batch["groups"] if not _is_cached(group)
                ],
                "oversize": False,
            }
        )
    #: 本轮冒烟用的判据（只在真冒烟时赋值）：通过后立刻写成凭据。
    smoke_key: Optional[dict] = None
    if sample is not None:
        smoke_key = _smoke_key(cfg, digest)
        if _load_smoke(out_dir) == smoke_key:
            # 凭据命中：一个请求都不发（`_send` 调用 0 次），但要**说出来**，不许静默。
            messages.append(
                "冒烟复用（smoke.json 判据未变：prompt_version / model / glossary_hash / "
                "registry_hash / base_url_sha），本轮跳过前置试译、不发请求"
            )
            sample = None
            smoke_key = None
    if sample is not None:
        try:
            content, _finish = _content_of(
                _send(sender, build_body(sample, cfg, rows), timeout, retries)
            )
            if content is None:
                raise ResponseShapeError("冒烟试译：响应 content 为空")
            smoke_parsed = parse_content(content, use_response_format)
            # 冒烟样本缺组同样先补发，补上则该批照常发（实测重放就卡在这一步）。
            smoke_parsed = _repair_missing(
                sender,
                sample["groups"],
                smoke_parsed,
                cfg,
                rows,
                timeout,
                retries,
                use_response_format,
                messages,
            )
            _check_smoke(smoke_parsed, sample)
        except Exception as exc:  # noqa: BLE001 - 任何失败都不发整批
            messages.append(f"冒烟试译失败，整批不发、entries.json 未改动：{exc}")
            # 坏端点 / 坏凭据不许留下「已通过」的凭据 —— 下一轮必须重新冒烟。
            _drop_smoke(out_dir)
            counts["translate_failed"] = sum(
                len(group["entries"]) for batch in batches for group in batch["groups"]
            )
            connection.close()
            # 冒烟失败也要留一行 `round`（`ok=false`）：这条路整批不发，
            # 但冒烟那一次请求是真的花掉了，轮次记录必须能解释它。
            observe.close({"backend": backend, "ok": False})
            # 冒烟失败这条路也得把**真实请求数**填上 —— 否则坏端点下
            # `net.jsonl` 有 1 行、transport 被调 1 次，而 `counts.requests` 是 0，
            # CLI 会印「请求 0」，直接顶翻 `counts.requests` 的「真计数」。
            counts["requests"] = observe.count
            return {
                "ok": False,
                "out_dir": str(out_dir),
                "counts": counts,
                "messages": messages,
            }
        messages.append(
            f"冒烟试译通过（{len(sample['groups'])} 组 / 共 "
            f"{sum(len(group['entries']) for group in sample['groups'])} 条）"
        )
        # 记下「这套判据下冒烟已通过」，下一轮同样判据直接跳过这个请求。
        if smoke_key is not None:
            _save_smoke(out_dir, smoke_key)
    return None


def _prepare(index: int, batch: Mapping[str, object]) -> Tuple[int, dict, list]:
    """提交前的**纯读**步骤：分出缓存命中 / 待发。"""
    pending: List[Mapping[str, object]] = [
        group for group in batch["groups"] if not _is_cached(group)  # type: ignore[union-attr]
    ]
    return index, dict(batch), pending


def _submit(
    pool: "concurrent.futures.ThreadPoolExecutor",
    index: int,
    batch: Mapping[str, object],
    *,
    sender: Callable[..., object],
    cfg: Mapping[str, object],
    rows: object,
    timeout: float,
    retries: int,
    use_response_format: bool,
    oversize_timeout: float,
    batch_log,
    counts: Dict[str, int],
    agent_mode: bool,
) -> Tuple[int, dict, list, "concurrent.futures.Future"]:
    """把一批挂到线程池；缓存命中的组不产生请求（落盘时才回填）。"""
    index, frozen_batch, pending = _prepare(index, batch)
    # 批级观测的 start 行（主线程写，与 land 行按 `batch` 配对）。
    batch_log.start(
        index,
        groups=len(frozen_batch["groups"]),
        pending=len(pending),
        oversize=bool(frozen_batch["oversize"]),
    )
    if not pending:
        # 整批都命中缓存：不需要占线程，给一个已完成的 future 保持流水线同构。
        done: "concurrent.futures.Future" = concurrent.futures.Future()
        done.set_result(_new_outcome(index))
        return index, frozen_batch, pending, done
    counts["requested_groups"] += len(pending)
    counts["chars_sent"] += _chars_of(pending)
    body = build_body({"groups": pending, "oversize": bool(frozen_batch["oversize"])}, cfg, rows)
    future = pool.submit(
        _fetch_batch,
        sender=sender,
        body=body,
        timeout=timeout,
        retries=retries,
        use_response_format=use_response_format,
        oversize=bool(frozen_batch["oversize"]),
        timeout_oversize=oversize_timeout,
        cfg=cfg,
        rows=rows,
        pending=pending,
        index=index,
        allow_reemit=not agent_mode,
    )
    return index, frozen_batch, pending, future


def _outcome_of(future, index: int, pending: List[Mapping[str, object]]) -> dict:
    """取一个 worker 的结果；**任何异常都兜成该批失败**，不许掀翻整轮、不许静默丢批。"""
    try:
        return future.result()
    except BaseException as exc:  # noqa: BLE001 - worker 异常必须只影响本批
        outcome = _new_outcome(index)
        outcome["messages"].append(f"第 {index} 批 worker 异常：{exc!r}")
        for group in pending:
            outcome["failures"].append(
                {"entries": list(group["entries"]), "why": WHY_API, "row": None}
            )
        return outcome


def _settle_batch(
    outcome: Mapping[str, object],
    batch: Mapping[str, object],
    pending: List[Mapping[str, object]],
    *,
    connection,
    counts: Dict[str, int],
    messages: List[str],
    rejects: List[dict],
    failed_uids: set,
    skips: Dict[str, int],
    cfg: Mapping[str, object],
    digest: str,
    land_aliases: Callable[..., int],
) -> int:
    """一批的落盘：先整组回填缓存命中，再按提交顺序落网络结果，返回成功组数。

    两步都在主线程、按批序执行 —— 与串行实现逐字节相同，是并发版可复现的前提。
    """
    success = 0

    # ① 缓存命中先整组回填（仍在主线程、按批序）
    for group in batch["groups"]:  # type: ignore[union-attr]
        if _is_cached(group):
            _land_cached(group, counts, messages, skips)
            counts["cache_hit_groups"] += 1
            # DB 命中的 primary 也要把译文抄给同键别名组
            land_aliases(group, group["cached_texts"])  # type: ignore[arg-type]
            success += 1

    # ② 网络判定落盘（**按提交顺序**，与串行执行逐字节相同）
    if pending:
        success += _land_batch(
            outcome,  # type: ignore[arg-type]
            connection=connection,
            counts=counts,
            messages=messages,
            reject_rows=rejects,
            failed_uids=failed_uids,
            skips=skips,
            cfg=cfg,
            glossary_hash=digest,
            land_aliases=land_aliases,
        )
    return success


def _drive_batches(
    batches: List[dict],
    submit: Callable[..., tuple],
    settle: Callable[..., int],
    save: Callable[..., None],
    batch_log,
    observe,
    connection,
    messages: List[str],
    progress: bool,
    workers: int,
    backend: str,
) -> Dict[str, object]:
    """并发跑完所有批，返回 `circuit` / `circuit_at` / `degraded_batches`。

    线程池按**初始** `workers` 建（缩池不安全），实际在飞数量由 `current_workers`
    控制 —— 降并发只是「不再续杯」，已发出的批照常收尾，结果一条都不少。

    熔断只做三件事：置标记、记批次、跳出。**不改判任何组、不删任何已写的 rejects
    汇总行** —— 零成功批里的组各自保留它自己那条具体 `why`（shape / truncated / api /
    placeholder），比笼统的 `translate:circuit` 更可行动。

    「任何退出路径都不丢状态」的三件事在 `finally`：异常逃逸时强写 `entries.json`
    并补一行 `round`（`ok=false`），请求级观测与连接无条件收尾 —— 后者漏掉会让
    Windows 上 `cache.sqlite` 一直被占，后续删目录直接报「另一个程序正在使用」。
    """
    circuit = False
    circuit_at = 0
    zero_streak = 0
    # 网络型零成功累计降并发的次数（上限 `MAX_CONCURRENCY_DEGRADATIONS`）。
    degradations = 0
    # 退化批计数 —— 首轮回包组数不到请求一半的批。它不参与成败判定，
    # 只作为末尾一行提示：连续出现说明 `max_groups_per_batch` 还可以再小。
    degraded_batches = 0
    # 线程池按初始 `workers` 建（缩池不安全），实际在飞数量由 `current_workers`
    # 控制 —— 降并发只是「不再续杯」，已发出的批照常收尾，结果一条都不少。
    current_workers = workers
    messages.append(f"并发发送：{workers} 路，{len(batches)} 批")

    # 进度基准：`batch_started` 是本批开始时刻（进度行里的 `3.2s`），
    # `loop_started` 是整轮起点（进度行里的 `累计38.4s`）。
    loop_started = time.monotonic()
    batch_started = loop_started

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            inflight: "collections.deque" = collections.deque()
            upcoming = iter(enumerate(batches, start=1))

            def pump() -> bool:
                """塞下一个批；没有更多批时返回 False。"""
                item = next(upcoming, None)
                if item is None:
                    return False
                index, batch = item
                prepared = submit(pool, index, batch)
                inflight.append(prepared)
                return True

            while len(inflight) < current_workers and pump():
                pass
            while inflight:
                batch_started = time.monotonic()
                index, batch, pending, future = inflight.popleft()
                outcome = _outcome_of(future, index, pending)
                success = settle(outcome, batch, pending)

                save()  # 节流；真正落盘由脏批数 / 间隔决定

                # 退化批：首轮回包组数不到请求一半（`returned` 为 None 表示没走到
                # 解析，那属于失败而不是退化，不计）。
                requested = int(outcome.get("requested") or 0)
                returned = outcome.get("returned")
                if requested >= 2 and isinstance(returned, int) and returned * 2 < requested:
                    degraded_batches += 1

                # 批级观测的 land 行（与上面的 start 行配对）+ 请求级观测落盘
                batch_log.land(
                    index,
                    success=success,
                    dur=time.monotonic() - batch_started,
                    failures=len(outcome.get("failures") or []),
                    requested=requested,
                    returned=returned if isinstance(returned, int) else None,
                    requests=int(outcome.get("requests") or 0),
                )
                observe.flush()

                # 逐批进度（stderr，可被 `2>/dev/null` 关掉）
                if progress:
                    _progress_line(
                        index,
                        len(batches),
                        groups=len(batch["groups"]),
                        success=success,
                        outcome=outcome,
                        batch_seconds=time.monotonic() - batch_started,
                        elapsed=time.monotonic() - loop_started,
                        workers=current_workers,
                    )

                if success:
                    zero_streak = 0
                else:
                    zero_streak += 1
                    if zero_streak >= CIRCUIT_LIMIT:
                        # **纯网络**零成功先降并发，不熔断。
                        #
                        # 现场：出口抖动 / 代理掐连接会让连续 2~3 批全零，而端点本身是好的。
                        # 12 路并发同时砸同一个出口只会让抖动更久；降到 6 / 3 路往往立刻恢复。
                        # 熔断的代价是「整轮停掉 + 人工重跑」，对一次网络抖动来说过重。
                        #
                        # 降几次仍零 ⇒ 判定为端点 / 凭据问题，第 3 次照旧熔断（不无限重试）。
                        net_only = bool(outcome.get("net_only"))
                        if net_only and degradations < MAX_CONCURRENCY_DEGRADATIONS:
                            previous = current_workers
                            current_workers = max(1, current_workers // 2)
                            degradations += 1
                            zero_streak = 0
                            messages.append(
                                f"第 {index} 批网络重置，并发 {previous}→{current_workers}"
                            )
                        else:
                            #: 熔断只做三件事 —— 置标记、记批次、跳出。
                            # **不改判任何组、不删任何已写的 rejects 汇总行**：零成功批里的组
                            # 各自保留它自己那条具体 `why`（shape / truncated / api / placeholder），
                            # 比笼统的 `translate:circuit` 更可行动；已落盘的
                            # RESP_TRUNCATED / RESP_SHAPE 行一条不少。
                            circuit = True
                            circuit_at = index
                            break
                if len(inflight) < current_workers:
                    pump()
    finally:
        # **任何**退出路径都不许把内存里的最后状态丢掉。
        #
        # 删掉重复的那一次 —— 正常走完 / 熔断 break 这两条路径都会落到函数尾部那次
        # `_save_entries(force=True)`（相隔几十行，见结尾），在这里再整份序列化一遍纯属白烧
        # （实测 20,561 条，一次全量 dump + 原子替换）。真正只有**异常逃逸**这一条路径
        # 到不了末尾，所以这里只给它兜底。
        if sys.exc_info()[0] is not None:
            save(force=True)
            # 异常逃逸这条路走不到函数尾部，`round` 行在这里补（`ok=false`）。
            # 没有它，最需要解释的那一轮反而一个字都不留。
            observe.close({"backend": backend, "ok": False})
        # 请求级观测同样按「任何退出路径都不丢」处理（缓冲区余量在这里落盘）。
        observe.flush()
        # 连接也必须在这里关：主循环抛异常时若漏掉，Windows 上 `cache.sqlite` 会一直被占，
        # 后续删产物目录 / 临时目录直接报「另一个程序正在使用此文件」—— 把真正的异常盖掉。
        connection.close()

    return {
        "circuit": circuit,
        "circuit_at": circuit_at,
        "degraded_batches": degraded_batches,
    }



def _circuit_summary(payload: Mapping[str, object], circuit_at: int) -> str:
    """熔断提示行：「未处理组数」要排除两类不该算的组。

    低置信条目本就不派发（不在候选集合内），算进去等于把「没让发的」报成「被熔断
    耽误的」；已派发但有成员失败的组也要排除 —— 整组失败时空槽保持 `todo`，不排除
    会让熔断 / 截断过的组顺着剩余空槽冒回来，把未处理组数报大。
    """
    failed_groups = {
        str(member.get("group_id"))
        for member in payload["entries"]  # type: ignore[index]
        if member.get("status") == STATUS_FAILED
    }
    untouched = {
        str(member.get("group_id"))
        for member in payload["entries"]  # type: ignore[index]
        if member.get("status") == STATUS_TODO
        and entries.conf_of(member) != "low"
        and str(member.get("group_id")) not in failed_groups
    }
    return (
        f"熔断于第 {circuit_at} 批（连续 {CIRCUIT_LIMIT} 批零译文），"
        f"未处理组数 {len(untouched)}"
    )


def _new_counts(
    groups_total: int,
    waiting_total: int,
    duplicate_uids: int,
    orig_filled: int,
    orig_groups: int,
) -> Dict[str, int]:
    """本轮计数的初始值。`translated` 从原文表复用的条数起算（三条来源都累加到它）。"""
    return {
        "groups": groups_total,
        "requested_groups": 0,
        "cache_hit_groups": 0,
        #: 同轮去重掉的组数（与 `cache_hit_groups` 分开计 —— 那不是 DB 命中，
        #: 是「本轮 primary 已经翻过一遍、别名直接抄」）。
        "deduped_groups": 0,
        #: 原文表（`orig`）整组命中、直接复用而不发请求的组数 / 条目数。
        "orig_hits": orig_filled,
        "orig_groups": orig_groups,
        #: 本轮回填的条目数（原文表复用 + 缓存命中 + 真实翻译三条来源都算）。
        "translated": orig_filled,
        "translate_failed": 0,
        #: 补发后仍缺、保持 `todo` 的组数（**不进失败态**，也不进 `stats.json`：
        #: `stats.COUNT_KEYS` 是封闭白名单，且这些条目在 verify / 报告里本来就可见）。
        "missing_groups": 0,
        "batches": 0,
        "re_emit": 0,
        "chars_sent": 0,
        #: **真实请求数**（含缺组补发 / 硬超宽重出 / 冒烟 / 429 重试链）。
        #: `requested_groups` 是「待发组数」，两者不是一回事 —— CLI 以前把前者
        #: 印成「请求 N」，让人以为发了 N 个请求。
        "requests": 0,
        #: agent 后端专用（api 恒为 0）：本次导出的派工批数 / 条目数、待译组数、
        #: 译文清单里被后写覆盖的条数。
        "agent_batches": 0,
        "agent_items": 0,
        #: 在途批数（上一轮派出、回填文件还没出现）：主 Agent 据此「等，不重发」。
        "agent_inflight": 0,
        "agent_waiting_groups": waiting_total,
        "agent_duplicate_uids": duplicate_uids,
    }


def run(
    root: str,
    work: str = scan.DEFAULT_WORK,
    only: Optional[Sequence[str]] = None,
    *,
    transport: Optional[Callable[[dict, float], dict]] = None,
    gate_checked: bool = False,
    progress: bool = False,
    retry_failed: bool = False,
    backend: str = "agent",
) -> dict:
    """执行 `translate`；返回 `{"ok", "out_dir", "counts", "messages"}`。

    前置检查顺序固定（任一不过直接抛，不捕获）：产物目录 → `--retry-failed` 重置 →
    `check.gate` → `glossary_hash` 比对 → `config.load`（agent 后端不要求密钥）。

    `gate_checked`（`--only` 重放分支）：调用方（`run` 编排）已按闸门结果复验过
    `gate == pass` 与三哈希未变，**跳过第 2 步重跑闸门**。第 4 道拿 `ref` 与
    **当前源**比对，写回后源已是译文、前提已变（满足守卫时记 `stale`，不阻断）——
    重放路径再跑一遍只是多一次全集重建，忠实性已由首次 `check` 记进 `gate_stamp`。
    第 3 步（`glossary_hash` 比对）仍照跑，它是防「术语表在重放中途被改」的独立护栏。

    `progress`：每批往 **stderr** 打一行 `[12/91] 3.2s 32组 成功30/失败2 累计38.4s`。
    CLI 打开；`run` 编排关闭（它已经有阶段级摘要，逐批行会淹掉）。走 stderr 是刻意的：
    进度是给人看的、可被 `2>/dev/null` 关掉，不污染 `stdout` 的摘要与退出码判据。

    `retry_failed`：**把上一轮 `translate_failed` 的条目整组退回 `todo`** 再重翻。
    与 `--only` 互斥（一个是「按状态整批重置」，一个是「按 uid 重放」，混在一起语义不清）。
    重置走 `entries.reset_statuses()` → `prepare_replay()`，与 `--only` 是同一份逻辑。

    落盘节奏：**节流保存** `entries.json` —— 满 `SAVE_EVERY_BATCHES` 个脏批
    或距上次落盘 `SAVE_INTERVAL` 秒才写一次，末尾 / 熔断 / 异常路径一律强写。
    崩溃窗口 ≤ `SAVE_INTERVAL` 秒，丢的是 `status`（`cache.sqlite` 每批已提交，
    重跑零 API 成本），换掉的是「每批一次全量 `entries.json` 序列化 + 落盘」。

    `backend`：`agent`（默认，读写 `<out_dir>/lists/` 下两个本地清单，**不调 API、
    不要密钥、不冒烟、不自动重出**）或 `api`（走 HTTP，需要密钥）。两条路线只差
    「译文从哪来」：切批 → 三重校验 → 占位符还原 → 宽度自检 → 按 uid 回填全部复用
    同一段代码。默认取 `agent` 的理由：不吃密钥、不计量、长文本译风稳定；`api` 是
    **提速选项**，体量超出预算时由主 Agent 问过用户再显式指定。
    """
    started = time.monotonic()
    messages: List[str] = []
    if backend not in ("api", "agent"):
        raise TranslateError(f"未知的 backend：{backend!r}（只支持 api / agent）")
    agent_mode = backend == "agent"
    if agent_mode and transport is not None:
        # 译文只能有一个来源：注入 transport 又指定 agent，等于两条路线打架。
        raise TranslateError("backend=agent 与注入的 transport 互斥")

    out_dir, entries_path, payload, manifest = _stage_entries(
        root, work, only, retry_failed, messages
    )
    _stage_gate(root, work, out_dir, manifest, gate_checked, messages)
    digest, glossary_path, stale_snapshot, stale_files, cfg = _stage_environment(
        out_dir, manifest, agent_mode
    )
    observe = _stage_observer(out_dir, cfg, agent_mode)

    connection, orig_filled, orig_groups = _prefill_from_orig(
        payload, out_dir, entries_path, only, cfg, digest, agent_mode, messages
    )

    # ---- 待翻集合（选组 → 别名分流 → agent 就绪分流，细节见 `_pick_groups()`）
    picked = _pick_groups(
        payload, only, agent_mode, out_dir, stale_snapshot, stale_files, digest, messages
    )
    groups_all: List[dict] = picked["groups_all"]  # type: ignore[assignment]
    groups: List[dict] = picked["groups"]  # type: ignore[assignment]
    marked_aliases: Dict[str, List[dict]] = picked["marked_aliases"]  # type: ignore[assignment]
    alias_groups_total = int(picked["alias_groups_total"])  # type: ignore[arg-type]
    translations: Dict[str, Optional[str]] = picked["translations"]  # type: ignore[assignment]
    waiting: List[dict] = picked["waiting"]  # type: ignore[assignment]
    ignored_rows: List[Tuple[int, int, str, str, str]] = picked["ignored_rows"]  # type: ignore[assignment]
    duplicate_uids = int(picked["duplicate_uids"])  # type: ignore[arg-type]
    counts = _new_counts(
        len(groups_all), len(waiting), duplicate_uids, orig_filled, orig_groups
    )
    if agent_mode:
        # 忽略清单**每轮都重写**（无行即删）：它在，就说明这一轮回填有人抄错了。
        _write_agent_ignored(out_dir, ignored_rows)
        if ignored_rows:
            messages.append(
                f"忽略 {len(ignored_rows)} 行回填（见 {AGENT_IGNORED_FILE}）：这些行没有被采用，"
                "先看清单再重发那一批"
            )
    if not groups:
        if agent_mode:
            # 首次跑 / 一个组的译文都还没齐：**只导出、不回填**。早退时「切批阈值」
            # 那段的 caps 覆盖还没执行，`batch_size` / `max_groups` 仍是配置值 ——
            # 所以导出路径自己切批，不复用那几个变量（见 `_export_waiting()`）。
            _export_waiting(
                out_dir,
                waiting,
                translations,
                marked_aliases,
                cfg,
                glossary_path,
                only,
                counts,
                messages,
            )
        else:
            messages.append("无待翻条目")
            if only:
                # MUST 3：`--only` 命中的组整组全空时明确回报「无可译文本」，
                # 与「根本没命中任何 todo 条目」区分开，不静默空跑。
                hint = _no_text_hint(payload, only)
                if hint:
                    messages.append(hint)
                else:
                    messages.append(
                        f"--only 未命中任何 todo 条目（传入 {len(list(only))} 个 uid）"
                    )
        # **空转轮次也要重签凭据**。本轮闸门刚刚验过（复用或重跑都算通过），
        # 但 `entries.json` 的 stat 可能早在上一轮之后就被动过（例如手工 `touch`）——
        # 不重签的话下一轮会拿一个本就过期的 stat 去比对，白跑一次全量闸门。
        if manifest:
            manifest["gate_stamp"] = check.refresh_gate_stamp(out_dir, manifest)
            # 后端选择落账：只记**真正翻过**的轮次（见 `_backend_landed`）——
            # 空转轮把 `chosen` 改写掉，等于给上一轮的行为贴新标签。
            if _backend_landed(counts):
                manifest["backend"] = _backend_record(backend)
            scan.write_manifest(out_dir / "manifest.json", manifest)
        connection.close()  # 连接开得比原来早了，早退路径必须关（Windows 删目录会失败）
        # 空转轮次也要留一行 `round`（`requests=0`）：没有它，事后无法区分
        # 「这轮一条没发」与「这轮根本没跑」。
        observe.close({"backend": backend, "ok": True})
        return {"ok": True, "out_dir": str(out_dir), "counts": counts, "messages": messages}

    batch_size, max_chars, max_groups, rows = _batch_thresholds(
        cfg, groups, agent_mode, glossary_path, out_dir, connection
    )
    model = str(cfg["model"])
    prompt_version = str(cfg["prompt_version"])
    timeout = _read_timeout(cfg)
    # 超限批的读超时与常规批不同，整轮只需算一次（与批内容无关）。
    oversize_timeout = _read_timeout(cfg, oversize=True)
    retries = int(cfg["retries"])
    use_response_format = bool(cfg.get("response_format"))
    # 观测包在 transport 外层（一行一个**线上请求**）。`observe` 同时是本轮真实
    # 请求数的唯一计数器（`counts["requests"]` 用它替换掉「待发组数」那个假口径）；
    # 实例在 `cfg` 载入后就已经建好（早退路径也要落 `round` 行，见上）。
    batch_log = _BatchLog(out_dir)
    if agent_mode:
        # 不包 `_observed_sender`：`net.jsonl` 记的是**线上请求**，假 sender 既无 usage
        # 也无真实耗时，写进去只是把观测数据污染成假的。`batches.jsonl` 照常写（# `_BatchLog` 与 sender 无关）。
        sender = agent_transport(translations)
    else:
        sender = _observed_sender(
            transport if transport is not None else http_transport(cfg), observe
        )

    rejects: List[dict] = []
    # `report.md` 两段不再用 `done` / `failed` 累加器，改从 `entries.json` 全量
    # 状态推导（`_report_sections`）；这里只留 `rejects.json` 与计数要用的两个集合。
    failed_uids: set = set()

    #: 补漏：组件字面量页跳过行数判据的计数（**不进 `counts`**，`stats.json` 的键冻结）。
    #: `run()` 末尾汇总成一行提示，避免「跳过了但没人知道」。
    skips: Dict[str, int] = {"component_pages": 0}

    # ---- 同轮去重：同一个组级缓存键只发一次（判据与例外见 `_dedup_primaries()`）
    deduped = _dedup_primaries(
        groups, batch_size, max_chars, prompt_version, model, digest, messages
    )
    primaries: List[Mapping[str, object]] = deduped["primaries"]  # type: ignore[assignment]
    aliases: Dict[str, List[Mapping[str, object]]] = deduped["aliases"]  # type: ignore[assignment]
    #: 本轮「没能从 primary 抄到译文」的别名单槽：落 `lists/alias-unlanded.txt`。
    #: 不是失败态 —— 这些条目保持 `todo`，下一轮自然成为 primary 自己重试。
    alias_unlanded: List[dict] = []
    counts["deduped_groups"] = alias_groups_total + sum(
        len(items) for items in aliases.values()
    )

    # ---- 切批：只拿 primary 组（别名一个都不进批，也就不占请求）
    batches = _plan_batches_for(
        primaries, batch_size, max_chars, max_groups, agent_mode, messages
    )
    counts["batches"] = len(batches)

    # ---- 派工前自检：投影里没有可译文本 ⇒ 工具缺陷（保持原状态，只落表）
    defect_count = _write_projection_defects(out_dir, primaries)
    if defect_count:
        messages.append(
            f"工具缺陷 {defect_count} 条：请求投影里没有可译文本（只剩占位符），"
            f"重翻无效；明细见 lists/{report.PROJECTION_DEFECT_FILE}"
        )

    # ---- 按片补打缓存键 + 命中一次取回（口径见 `_mark_cache_and_lookup()`）
    _mark_cache_and_lookup(batches, prompt_version, model, digest, only, connection)

    # ----  落盘节流
    #
    # 老实现是「每批结束保存一次 `entries.json`」。实测 91 批 × 约 7,900 条 ⇒ 91 次
    # 全量序列化 + 落盘（每次几十毫秒到上百毫秒），纯属自己拖自己；本轮还把批数从
    # 53 抬到 91（组数上限），再按批落盘等于把提速又吃掉。
    #
    # 节流后崩溃窗口 ≤ `SAVE_INTERVAL` 秒，丢的只是 `status`：
    #   * `cache.sqlite` 是**每批 commit** 的（`_cache_store`）⇒ 译文不丢；
    #   * 重跑时这些组全部命中缓存 ⇒ **零 API 成本**，只白跑一遍本地解析。
    # 所以「脏批 ≥ SAVE_EVERY_BATCHES 或距上次 ≥ SAVE_INTERVAL」才写，其余情况只在
    # 内存里改；末尾 / 熔断 / 异常路径一律 `force=True` 强写（异常路径见 `_drive_batches()`）。
    save_state: Dict[str, float] = {"saved_at": time.monotonic(), "dirty": 0}
    land_aliases = functools.partial(
        _land_aliases,
        marked_aliases=marked_aliases,
        aliases=aliases,
        counts=counts,
        alias_unlanded=alias_unlanded,
    )

    # ---- 冒烟试译：常规批前置、独立请求、不回填 / 不改状态（判据见 `_smoke_check()`）
    failure = _smoke_check(
        sender,
        batches,
        cfg,
        rows,
        timeout,
        retries,
        use_response_format,
        digest,
        out_dir,
        counts,
        messages,
        connection,
        observe,
        backend,
        agent_mode,
    )
    if failure is not None:
        return failure

    submit = functools.partial(
        _submit,
        sender=sender,
        cfg=cfg,
        rows=rows,
        timeout=timeout,
        retries=retries,
        use_response_format=use_response_format,
        oversize_timeout=oversize_timeout,
        batch_log=batch_log,
        counts=counts,
        agent_mode=agent_mode,
    )
    settle = functools.partial(
        _settle_batch,
        connection=connection,
        counts=counts,
        messages=messages,
        rejects=rejects,
        failed_uids=failed_uids,
        skips=skips,
        cfg=cfg,
        digest=digest,
        land_aliases=land_aliases,
    )
    save = functools.partial(_save_entries, entries_path, payload, save_state)

    drive = _drive_batches(
        batches,
        submit,
        settle,
        save,
        batch_log,
        observe,
        connection,
        messages,
        progress,
        _workers_of(cfg),
        backend,
    )
    circuit = bool(drive["circuit"])
    circuit_at = int(drive["circuit_at"])
    degraded_batches = int(drive["degraded_batches"])

    circuit_line: Optional[str] = None
    if circuit:
        circuit_line = _circuit_summary(payload, circuit_at)
        messages.append(circuit_line)

    # 连接已在上面 `finally` 里关闭（异常路径也要关，见那里的注释）。
    counts["translate_failed"] = len(failed_uids)
    # 真实请求数（含补发 / 重出 / 冒烟 / 重试），与「待发组数」分开报。
    counts["requests"] = observe.count

    _save_entries(entries_path, payload, save_state, force=True)  # 末尾强写：节流不能把最终状态留在内存里

    return _finalize(
        out_dir,
        payload,
        counts,
        messages,
        backend=backend,
        agent_mode=agent_mode,
        observe=observe,
        started=started,
        only=only,
        cfg=cfg,
        translations=translations,
        rows=rows,
        outcome={
            "rejects": rejects,
            "circuit": circuit,
            "circuit_line": circuit_line,
            "alias_unlanded": alias_unlanded,
            "skips": skips,
            "degraded_batches": degraded_batches,
            "max_groups": max_groups,
        },
    )
