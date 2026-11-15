"""`translate` 阶段：调模型批量回填 `translation`（规格 6.3 / 7.3 / 7.4 / 7.5）。

本模块有两层职责，M3 的校验层原样保留：

1. **校验层**（M3，不变）：
   * `check_group_response()`：组数 / 每组条数 / 每组 `uid` 集合三重校验；
   * `mark_group_failure()`：整组 `translate_failed` + `why = translate:shape`，
     `translation` 一个字都不写，产出按组汇总的 `rejects.json` 行。
2. **编排层**（M4）：前置检查 → 待翻集合 → 切批 → 组级缓存 → 请求 / 重试 →
   响应解析（Q4 两分支）→ 占位符还原校验 → 宽度自检与重出 → 回填 → 落盘。

不可越界的红线：

* **只走标准库**：`urllib.request` 拼 JSON，不用 OpenAI SDK，不装依赖；
* **密钥只在 `Authorization` 头里**：请求体、`stats` / `entries` / 日志一律不出现；
* `_sleep()` 是模块级函数，用例替换成空实现后**一次都不会真睡**；
* 只有 `translate` 写 `Entry.status = translated` / `translate_failed` 与
  `manifest.stage = translated`；`gate` / 三个 hash / `empty_input` 一律不碰；
* `translate:api` / `translate:circuit` / `translate:placeholder` **不写
  `rejects.json`**（D22），只落 `status` + `why` + `stats` + `report.md` 的「未完成组」。

自测：`python scripts/translate.py`，全过打印 `PASS translate (n cases)` 并以 0 退出。
"""

from __future__ import annotations

import collections
import concurrent.futures
import datetime
import hashlib
import http.client
import json
import pathlib
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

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
import stats as stats_mod

# --------------------------------------------------------------------------
# 常量（4.4 / 4.7 / 7.4 的封闭枚举）
# --------------------------------------------------------------------------

#: 7.3 整组失败的 `rule` 码（4.7 `rejects.json` 的封闭枚举内）。
RULE_RESP_SHAPE = "RESP_SHAPE"
#: 7.4 响应触顶 `max_tokens` 的 `rule` 码。
RULE_RESP_TRUNCATED = "RESP_TRUNCATED"

#: `rejects.json` 行里的阶段名（D29：各阶段只替换自己阶段的旧行）。
_REJECT_STAGE = "translate"

#: `why` 码（4.4 `WHY_CODES` 内；均不写 `rejects.json` 行，D22）。
WHY_SHAPE = "translate:shape"
WHY_TRUNCATED = "translate:truncated"
WHY_API = "translate:api"
#: **兜底码，本实现不主动使用**（P1#2）：熔断只置标记 + 记批次 + `break`，不改判任何组，
#: 所以零成功批里的组各自保留 shape / truncated / api / placeholder 那条具体原因。
#: 保留常量是为了「某批零成功、而批内的组连一条具体原因都没有」这种兜底场景：
#: 真的发生时应当用它落 `why`，不要当死代码删掉。
WHY_CIRCUIT = "translate:circuit"
WHY_PLACEHOLDER = "translate:placeholder"

#: 状态（4.4）。
STATUS_TODO = "todo"
STATUS_TRANSLATED = "translated"
STATUS_FAILED = "translate_failed"

#: 4.6 `manifest.stage` 的翻译完成值。
STAGE_TRANSLATED = "translated"

#: 7.5 占位符模板（`__MC_KEEP_n__`，n 从 0 起按出现顺序）。
KEEP_TOKEN = "__MC_KEEP_{}__"
KEEP_PATTERN = re.compile(r"__MC_KEEP_(\d+)__")

#: 组级缓存的 sqlite 文件名（4.7，旁路文件）。
CACHE_FILE = "cache.sqlite"

#: 7.4 熔断阈值：连续两批「成功组数为 0」即停。
CIRCUIT_LIMIT = 2

#: P1-5：网络型零成功**不熔断**，最多降并发这么多次（第 3 次仍零才熔断）。
#:
#: 依据（真图现场）：一次出口抖动 / 代理重置会让连续两三批全零，而端点本身是好的 ——
#: 12 路并发砸同一个出口只会让抖动更久。降并发能真正换来恢复，熔断则把整轮停掉、
#: 后面几百批白等人工重跑。`2` 是「降两次（12→6→3）仍不通 ⇒ 判断为端点/凭据问题」。
MAX_CONCURRENCY_DEGRADATIONS = 2

#: P1-6：`entries.json` 落盘节流阈值 —— 满这么多**脏批**，或距上次落盘超过这么多秒。
#:
#: 为什么可以节流：`cache.sqlite` 是**每批提交**的（`_cache_store` 里 commit），
#: 所以哪怕进程被 kill 掉、`entries.json` 落后最多 30 秒，重跑时这些组会全部命中缓存、
#: **零 API 成本**，只是白跑一遍本地解析。丢的只是 `status`，不是钱。
SAVE_EVERY_BATCHES = 10
SAVE_INTERVAL = 30.0

#: 提示词版本；只用于组成缓存键（`entries.cache_key` 会把它算进去）。
#: **不与 `config.prompt_version` 强校验**（D-5）：改配置后旧缓存自然不命中即自动失效。
#: `v2` = 占位符顺序硬规则 + `face` 非空槽之间不得互换译文（D26，真机 v1 暴露的两处缺陷）。
#: `v3` = T03c/T04（施工单 §G2）：规则 5/6 按 B1 定案改写（称谓意译、纯专名音译，
#: 方括号 UI 必须译；**明确不采纳 B2「专名一律保留」**——那会把「人名不译」永久合法化），
#: 新增规则 13（`[XXX]` 说话人前缀先解析再译）/ 14（组内一词一译），规则 12 改为
#: 同面联合理解并新增规则 15（`face_text` 只用于理解、不得塞槽）。
#: 提示词正文**不进** `cache_key` 哈希，漏 bump 会静默复用旧译文；升版后 v2 的组缓存
#: 在缓存键上自动全 miss（真图 3,318 组失效；本轮不跑 translate ⇒ 零成本，无需迁移）。
#: `v4` = I-03：请求体形态变了（整条组件字面量只下发内层文本，见 `_request_text_of`）。
#: 缓存键只含 `parts`（`entries.json` 里仍是整条 JSON，没变）⇒ **不 bump 就会命中旧译文**
#: 并把上一次原样抄回的英文原封不动复用一遍。这是「改请求形态必须升版本」的硬约束。
#: `v5` = I-02：规则 12 从「每个非空槽只译自己那段」改成「整面重新断行」——旧译文正是
#: 那条规则逼出来的半句直译（`are in a year?` / `Back to the`+`Portal`），不 bump 就会
#: 原样复用。请求体另加 `line_budget`（断行预算，不进缓存键）。
PROMPT_VERSION = "v5"

SYSTEM_PROMPT = """你是 Minecraft 地图本地化译者。把英文原文逐条译成简体中文，只输出一个 JSON 对象。

输出格式必须严格为：
{"groups":[{"group_id":"<原样回传>","items":[{"uid":"<原样回传>","parts":["<译文>"]}]}]}

规则：
1. 输入的每个 group、每个 item 都必须在输出里出现一次：uid 原样回传，不得缺少、不得多出、不得重复；顺序不限。
2. 每个 item 的 parts 必须是只含 1 个字符串的数组。逐行翻译：不合并、不拆分、不返回多段。
3. 只译 parts[0] 的文字。形如 __MC_KEEP_0__ 的占位符是受保护片段，必须原样保留在译文里，出现次数与相对顺序不得改变；不得翻译、不得增删空格、不得改大小写、不得移动。即使中文语序与占位符的自然位置冲突，也只能改写句式去适配占位符顺序，绝不能移动占位符；不得为了让句子通顺而调换 __MC_KEEP_0__ 与 __MC_KEEP_1__ 的先后。
4. 不输出任何解释、注释、标题、代码围栏或前后缀，只输出那一个 JSON 对象。
5. 用简体中文；保留原文语气与标点风格。只有命令动词/子命令/选择器/坐标/内部 ID/NBT 键与组件字段名/URL/颜色码（§ 开头）/__MC_KEEP_n__ 占位符保留原样；玩家名、称谓、方括号 UI 文案必须译，不得原样返回（R42）。
6. 专名按术语表译；术语表未列的：称谓按意义意译（Scientist→科学家、Police Chief→警长、Shopkeeper→店主、Factory Employee→工厂员工），人名等纯专名按读音音译（Magnus→马格努斯、Jeb→杰布、Bob→鲍勃）；虚构地名/术语（如 Iskerside、Fasading）与缩写、品牌名保留英文原文（R43，B1 定案；不采纳 B2「专名一律保留」——那会把「人名不译」永久合法化）。
7. 译文要适配载体显示宽度：hints 里 limit 是像素上限、lines 是可用行数。中文每字约 9px、ASCII 每字约 6px。宽度不够时用更短的表达，不要靠换行凑（lines 为 1 时换行会被拒收）。
8. hints.width 为 "none" 的条目没有显示宽度限制，不要自行截断、不要加换行。
9. 告示牌面（group 带 slots）：slots 是这一面可写的槽数，原文为空的槽也算可写槽。一句长译文可以分布到多个槽，但 items 条数不得变化、每条仍只给一段；填写必须从原文第一个有字的槽开始，不得整体上移或下移。
10. 原文为空串的槽：可以返回承接上文的译文，也可以返回空串表示不写。
11. 成书：整本一次性交付，每页一个 item，条数不变；跨页断句由你决定。每页译文按 hints.limit 折行后不得超过 hints.lines 行；原文页没写满时不要刻意铺满。
12. 同一 slots 组的多个槽属于同一块牌子/同一面，必须作为版面整体理解后**重新断行**：复合词、房间名、门牌、道具名跨槽时按整体语义拆（SHOOTING+RANGE(S) 应是「射击」「场」，不是「射击」「范围」）。三条硬约束：① 译文占用的槽数必须等于原文非空槽数，uid 不得互换、items 条数不得增减；② 从原文第一个有字的槽起连续填，不跳槽、不整体上移或下移（原文为空的槽可以承接续行）；③ 每个槽只放一行、每行不超过 line_budget.limit_px 像素（中文约 9px 一字），原文一个字都不能丢（R11）：放不下就把整句的断点往后挪，挪空的原非空槽返回 null，不要返回 ""（空串会被拒收）。
13. [XXX] 说话人前缀：先解析方括号里的人名，人名按规则 5、6 处理后再译；方括号本身与其在行首的位置原样保留，整串（含前缀）不得原样返回。
14. 同一个 group 内同一英文词只能有一种译法；跨 group 的一致性以术语表为准。
15. face_text 是该面各槽的完整原文（按槽序排列，空槽为空串），只用于理解整面语义，不是额外条目；line_budget 是断行预算：limit_px 是每个槽单行的像素上限、lines 是每个槽可用行数（告示牌槽为 1）。原文一个字都不能丢（R11）。"""


class TranslateError(Exception):
    """前置条件不满足（缺产物 / 闸门未过 / 术语表哈希变了 / 配置非法）。"""


class HttpStatusError(Exception):
    """HTTP 层失败：`status` 为响应码；只有 429 / 5xx 可重试（7.4）。"""

    def __init__(self, status: int, detail: str = "") -> None:
        self.status = int(status)
        message = f"HTTP {self.status}" + (f"：{detail}" if detail else "")
        super().__init__(message)


class ResponseShapeError(Exception):
    """模型响应与请求组不匹配（7.3 三重校验任一不过）。`rule = RESP_SHAPE`。"""

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(detail)


# --------------------------------------------------------------------------
# 7.5 占位符协议
# --------------------------------------------------------------------------

#: 保护范围 1：格式符（含 `%.2f` / `%,d` / `%1$s` 等扩展形式，7.5）。
_FORMAT = re.compile(r"%(?:\d+\$)?[-+ 0#,]*\d*(?:\.\d+)?[sdif]")
#: 保护范围 2：`§` 颜色码。
_COLOR = re.compile(r"§[0-9a-fk-orx]")
#: 保护范围 3：反斜杠转义（`\n` / `\r` / `\t`）。
_ESCAPE = re.compile(r"\\[nrt]")
#: 保护范围 4：命令选择器（含可选参数表）。
_SELECTOR = re.compile(r"@[aeprs](?:\[[^\]]*\])?")

_OPENERS = {"{": "}", "[": "]"}


def _json_spans(text: str) -> List[Tuple[int, int]]:
    """括号配对取出「成对且内部无换行」的 `{...}` / `[...]` 整块（7.5 第 5 项）。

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
            spans.append((start, index + 1))
    spans.sort()
    outermost: List[Tuple[int, int]] = []
    for start, end in spans:
        if outermost and start < outermost[-1][1] and end <= outermost[-1][1]:
            continue  # 被更外层的片段整块覆盖
        outermost.append((start, end))
    return outermost


def excavate(text: str) -> Tuple[str, List[str]]:
    """把不可译片段挖成 `__MC_KEEP_n__`，返回 `(挖空串, 按序片段清单)`（7.5）。

    扫描顺序按 7.5：格式符 → 颜色码 → 反斜杠转义 → 选择器 → JSON 碎片。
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
    """把 `masked` 里的 `__MC_KEEP_n__` 按序换回片段（7.5）。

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
    """7.5 三条同时成立才算过：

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


# --------------------------------------------------------------------------
# 7.3 请求体
# --------------------------------------------------------------------------


def glossary_block(rows: Sequence[Tuple[str, str]]) -> str:
    """术语表段：空表 ⇒ `""`（**不加空段、不加换行**，7.3）；否则逐行 `en → zh`。

    同一 `glossary_hash` 必须产出逐字节一致的 system content，因此调用方按
    `sorted(rows)` 传入（见 `run()`）；本函数不再排序，保持「一份实现」。
    """
    if not rows:
        return ""
    body = "".join(f"{source} → {target}\n" for source, target in rows)
    return "\n\n术语表（必须遵守，左列英文 → 右列中文）：\n" + body


def _is_face_group(group: Mapping[str, object]) -> bool:
    """组类型判据复用 `entries.is_face_entry`（4.3 单一实现，不另写一份）。"""
    return any(entries.is_face_entry(entry) for entry in group["entries"])  # type: ignore[index]


def _hints_of(entry: Mapping[str, object]) -> dict:
    """`hints` = `width` + `context`（+ 本条的 `terms`），再按 `layout.LIMITS` 补
    `limit` / `lines` / `enforce`。

    数字只从 `layout.LIMITS` 取（I8）：`width == "none"` 时只发 `width` + `context`。

    T03b（issue 4 的尾巴）：`hints.terms` 以前**从不进请求体** —— `entries.hints` 里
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
        # P1-C：`hints.width_px` 是**逐实例**的像素行宽（`text_display` 的 `line_width`），
        # 有它就以它为准；没有就用档位默认值。数字来源仍只有 `layout` 一份（I8）。
        width_px = hints.get("width_px")
        limit, lines, enforce = layout.limit_of(
            width_key, width_px if isinstance(width_px, int) else None
        )
        payload["limit"] = int(limit)
        payload["lines"] = int(lines)
        payload["enforce"] = str(enforce)
    return payload


def _masked_of(entry: Mapping[str, object]) -> Tuple[str, List[str]]:
    """该条的 `(挖空串, 片段清单)`；请求与还原共用同一份推导。"""
    return excavate(str(entry.get("original") or ""))


def _request_text_of(entry: Mapping[str, object]) -> Tuple[str, List[str]]:
    """**请求侧**的 `(挖空串, 片段清单)`（I-03）。

    原文是「整条组件字面量且只有一个 `text` 节点」时（真图 10 条
    `["",{"text":"Fishing Net","italic":false}]`），只把内层文本下发 —— 否则模型看到的是
    JSON 源码，`excavate()` 会把整条当 JSON 碎片保护起来、一个可译片段都不剩，
    模型只能原样抄回（V4/V5 拒收）。

    回包侧由 `_restore_group()` 按**原字节位置**回填（`cmdkit.splice_component_text`），
    两处必须成对：请求换了入参而还原没跟着换，就会把 JSON 骨架当译文写回去。
    """
    original = str(entry.get("original") or "")
    span = cmdkit.component_text_span(original)
    if span is None:
        return _masked_of(entry)
    return excavate(span[0])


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
    """7.3 请求体：`model` / `messages` / `enable_thinking` / `temperature` / `max_tokens` / `response_format`。

    * `enable_thinking` 是**顶层字段、与 `model` 同级**，不塞 `messages`、不发两遍；
    * `max_tokens`：常规批取 `max_tokens_batch`；`oversize` 批取 `max_tokens_oversize`，
      该值为 `None` 时**整个字段不发**（由端点默认上限决定，7.4）；
    * `response_format`：配置里非空才带（Q4 分支 ①），为空即不发（分支 ②）；
    * 术语表为空 ⇒ system content 就是 `SYSTEM_PROMPT` 本身。
    """
    groups: List[dict] = []
    for group in batch["groups"]:  # type: ignore[index]
        items: List[dict] = []
        for entry in group["entries"]:
            masked, _fragments = _request_text_of(entry)
            items.append(
                {"uid": str(entry.get("uid")), "parts": [masked], "hints": _hints_of(entry)}
            )
        payload: dict = {"group_id": str(group["group_id"]), "items": items}
        if _is_face_group(group):
            payload["slots"] = len(items)
            # T04（issue 15 / R49 同面联合理解）：把整面原文按槽序发给模型，让它先
            # 理解「SHOOTING+RANGE(S) = 射击场」这类跨槽复合词再逐槽落字。
            # **只进请求体**：不进 `entries.hints` schema、不进 `cache_key` 字段集、
            # 不触发重扫；与 T03b 的 `hints.terms` 同一纪律 —— 空面（非 face 组）不发，
            # 既有请求体对非 face 组逐字节不变。
            payload["face_text"] = [
                str(entry.get("original") or "") for entry in group["entries"]
            ]
            # I-02：断行预算。规则 12 现在允许**整面重新断行**（只移动断点、非空槽数不变），
            # 模型必须知道每槽一行的像素上限才能决定断在哪 —— 只给 `hints.limit` 不够，
            # 那条是「整条译文」的预算，槽位断行是版面级约束。
            # 数值唯一来源是 `layout.LIMITS["sign_line"]`（A.5 那七行），提示词里不另写 88。
            # **只进请求体**：与 `face_text` 同一纪律，不进 `hints` / 不改 `cache_key`。
            line_px, line_count, _enforce = layout.LIMITS["sign_line"]
            payload["line_budget"] = {"limit_px": int(line_px), "lines": int(line_count)}
        groups.append(payload)

    body: dict = {
        "model": str(cfg["model"]),
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT + glossary_block(glossary_rows)},
            {
                "role": "user",
                "content": json.dumps(
                    {"groups": groups}, ensure_ascii=False, separators=(",", ":")
                ),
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
# 7.4 切批（确定性，整组不拆）
# --------------------------------------------------------------------------


#: D47：**可以按字符切片**的载体（`loc.type == "nbt_path"` 且 `carrier` 属于这四类）。
#:
#: 判据不是「组很大就切」，而是「切了不会破坏任何跨条目的不变量」：
#:
#: * `text` / `book` / `name` / `text_display`：一条就是一个独立字符串，切到哪一刀
#:   都不影响别条 —— 真图的 24,876 字结局成书（90 条）与 20,446 字 /1,642 条的同名物品
#:   组都属于这一类，不切就会一次吐 25k 字、超过 `max_tokens_oversize` 直接截断。
#: * **`face` 绝对不切**：告示牌一面 4 行必须同批 —— 宽度档（`sign_line`）与「4 槽等长
#:   数组」的整组校验都依赖四条同时在场，切了就是永远过不了三重校验。
#: * **`line_key` / `cmd_component` / `cmd_snbt` 绝对不切**：一行命令的全部字面量必须
#:   在同一批，`apply.rebuild_line()` 拿到残缺的字面量集合会把命令写坏（真图 `line[29]`
#:   一组 129 个字面量 / 3,511 字，正是这种）。
SPLIT_CARRIERS: frozenset = frozenset({"text", "book", "name", "text_display"})


def _splittable(group: Mapping[str, object]) -> bool:
    """该组能不能按字符切片（D47：只有 `nbt_path` + 安全载体，且每一条都得满足）。"""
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
    """把一个超限组按**原有 slot 顺序**连续切成若干片（D47）。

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


def plan_batches(
    groups: Sequence[Mapping[str, object]],
    batch_size: int,
    max_chars: int,
    max_groups: Optional[int] = None,
) -> List[dict]:
    """按 7.4 的双约束切批，返回 `[{"groups": [...], "oversize": bool}, ...]`。

    逐组预判（`chars` 按**占位符保护前**的 `original` 计）：

    * 组自身条数 `> batch_size` 或字符数 `> max_chars` ⇒ 超限组（**严格大于**：
      恰好装满一批的组放得下，且切片产物「每片正好一批的量」不会被重新判超限）：
      - **可切片的载体**（`_splittable()`：`nbt_path` + `text`/`book`/`name`/`text_display`）
        先按 `_split_group()` 切成若干片，**每片仍算一个组**（`group_id` 原样保留），
        照常参与后面的装箱，不各占一个 oversize 批（D47）；
      - 切不动 / 不属于安全载体的（`face`、`line_key`、`cmd_component`、`cmd_snbt` …）
        ⇒ **单独成批、`oversize=True`**，先 flush 当前批再放入，绝不与任何组同批。
    * 否则当前批非空且（条数或字符数将超限）⇒ flush，以本组开新批；
    * **除上述安全载体外整组永不拆分**（4.3 等长数组与整组拒收都依赖它）。

    装箱时另有一条硬约束（D47）：**同一个 `group_id` 的两片绝不同批** —— 响应是按
    `group_id` 归档的（`by_id.setdefault`），同批出现两个同 id 的组会让第二片永远
    对不上而被判 `translate:shape`。

    P1-4 `max_groups`：**一批最多几个组**。`batch_size` 限的是「条目数」，模型按
    **组**回包 —— 一条告示牌组只有 4 条、但仍是 1 组，于是 `batch_size=300` 能装出
    70+ 组的批，模型回包退化成「只回前几组」，`_repair_missing` 再补发，一次请求变成
    好几次。`None` 或 `<= 0` 表示不限（老调用方 / 老配置零影响）。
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
        # 切出的「每片正好 batch_size 条」立刻被重新判成超限批 —— D47 的切片等于白做。
        if (count > batch_size or chars > max_chars) and _splittable(group):
            pieces = _split_group(group, batch_size, max_chars)
            if len(pieces) > 1:
                expanded.extend(pieces)
                continue
        expanded.append(group)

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
# 7.3 响应解析（Q4 两分支）
# --------------------------------------------------------------------------

_FENCE = "```"


def _strip_fences(text: str) -> str:
    """剥掉整行围栏（` ``` ` 或 ` ```json `），返回剩余正文（7.3 分支 ②）。"""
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
    """7.3 Q4 两分支：① 直接 `json.loads`；② 剥围栏后取首个完整 `{…}`。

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
# 7.4 HTTP、超时、代理与重试
# --------------------------------------------------------------------------


def _sleep(seconds: float) -> None:
    """退避等待。**用例把它替换成空实现**，测试绝不真睡（7.4）。"""
    import time  # noqa: PLC0415 - 只有真实发送才需要

    time.sleep(max(0.0, float(seconds)))


def _backoff(attempt: int) -> float:
    """`min(0.5 * 2**attempt, 8.0)`（7.4 退避公式）。"""
    return min(0.5 * (2**attempt), 8.0)


#: 读超时兜底（配置缺失或形态不合规时用；`config.SCHEMA` 已保证正常配置不会走到）。
TIMEOUT_DEFAULT = 240.0
#: 超限批读超时兜底（D47：与 `config.default.json` 的 600 一致）。
#:
#: 依据：`max_tokens_oversize = 32768`，按实测 ~58 tok/s 要 ≈ 565 s，600 s 只留 1.06
#: 倍余量 —— 这是**有意贴着实测值放**的：`32768` 已经把单次输出钉死，超时再放大只是
#: 让失败的批多等，不会让本装不下的内容变得装得下（规格 7.1 的「配对」原则）。
OVERSIZE_TIMEOUT_DEFAULT = 600.0


def _read_timeout(cfg: Mapping[str, object], oversize: bool = False) -> float:
    """`timeout` 是 `[连接, 读]` 两元素数组；`urllib` 只有单一超时 ⇒ 取**读超时**。

    取舍：连接超时更短（6s）本是防「握手挂死」，但 `urlopen` 的 timeout 同时约束
    连接与读，取小值会让慢批必然超时、取大值只是更耐心。批请求的瓶颈是生成而非
    握手，故取 `timeout[1]`（D48 起 240s）；连接层失败由操作系统与 DNS 超时兜底。

    **D26**：端点**不流式返回**，首字节在整段生成完成后才到，`opener.open(timeout=)`
    因此实际等价于「整批生成时长上限」。常规批用 `timeout[1]`（D48 起 240 s），单组
    超限批用 `timeout_oversize`（D47 起 600 s）。两者都只约束**单次请求**，不随批内
    条数线性放大。

    **D47**：超时值与 `max_tokens` **配对**才有意义 —— `max_chars_per_batch=12000`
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
    """D47：并发路数 = `config["concurrency"]`，下限 1。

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
    """P1-4：一批最多几个组 = `config["max_groups_per_batch"]`；`0` / 取不到 ⇒ 用兜底常量。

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
    """P2-1：往 **stderr** 打一行批进度（`flush=True`，不等缓冲区攒满）。

    形态：`[12/91] 3.2s 32组 成功30/失败2 attempts=2 workers=12 累计38.4s`，
    失败批在行尾补首条 `why`（截 60 字符）—— 一眼能看出是「模型只回了一半」还是「端点 429」。

    T08：补 `attempts=`（本批**真实请求数**，含缺组补发与硬超宽重出）与
    `workers=`（当前并发路数，降并发后会变）。这两个数是「一批为什么慢」的唯一线索：
    以前只看得到耗时，看不出「是模型退化还是自己在补发/重出」。

    为什么是 stderr 而不是 stdout：进度是**给人看的临时信息**，而 stdout 上那一行
    「translate：组 … / 译文 …」是给脚本和验收对照的固定摘要，两者混在一起会让
    「把输出 grep 一下」变得不可靠。`2>/dev/null` 关掉进度也是最自然的需求。
    `flush=True`：重定向到文件时若走缓冲，进度就失去意义（真图一轮十几分钟）。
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
# T08：观测落盘（`lists/net.jsonl` / `lists/batches.jsonl`）
# --------------------------------------------------------------------------

#: 一请求一行（**追加**）。字段集固定，见 `_Observability.__call__`。
NET_LOG = "lists/net.jsonl"

#: 每批 start / land 两行（**追加**），`batch` 字段配对。
BATCH_LOG = "lists/batches.jsonl"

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
    """代理**模式枚举**（`direct` / `proxy`）—— **绝不写地址**（R18 的同一条路子）。

    真图里代理地址常常带内网域名 / 端口 / 凭据片段，落进产物就等于泄露环境；
    要判断「这一轮是不是走了代理」，一个枚举加一个布尔就够了。
    """
    return "proxy" if cfg.get(config.PROXY_FIELD) is not None else "direct"


class _Observability:
    """请求级观测落盘器：`_send` 外层的 transport 包装回调（T08）。

    硬约束（一条都不能破）：

    * **不写 api_key**（R17）：密钥只在 `Authorization` 头里，本文件一行都不出现；
    * **不写代理地址**：只写 `proxy_mode` 枚举 + `proxied` 布尔；
    * **不写绝对路径**（R18）：只写 `net.jsonl` 这个产物相对名，行内不含任何路径；
    * **不进 `stats.json`**：`stats.COUNT_KEYS` 是 17 键封闭白名单，硬塞会当场炸
      （所以观测只走旁路 jsonl）。

    `usage` **原样落**（模型返回什么就写什么，不自己算 token）：
    汇总是消费方的事，工具一算就等于造数。

    线程模型：`observe()` 只**入内存缓冲**（worker 线程里不碰磁盘），
    `flush()` 在**主线程**按批序落盘。两条理由：

    1. worker 里一次磁盘写会明显拉长「主请求 → 缺组补发」之间的间隔，
       足以把请求顺序搅乱（T08 实测：加了同步写之后，补发请求会排到下一批主请求之后）；
    2. 一行完整由「同一线程按顺序写」直接保证，不依赖锁的行为细节（锁仍保留，
       因为它同时保护进度行的 stderr 输出）。
    """

    def __init__(self, out_dir: pathlib.Path, cfg: Mapping[str, object]) -> None:
        self.path = pathlib.Path(out_dir) / NET_LOG
        self.workers = _workers_of(cfg)
        self.mode = _proxy_mode_of(cfg)
        self.proxied = self.mode == "proxy"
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
        }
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
                    # 只记**异常类型名**：异常正文可能带代理地址 / 主机名（R18）。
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
    """`proxy is None` ⇒ `ProxyHandler({})` 显式空构造 = **直连**（7.1 / 7.2 #5）。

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


#: P1-5：**快速型**网络错误 —— 立刻失败、但重试就有明显胜算的那几种。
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
    """P1-5：是否属于「快速型网络错误」（重置 / 中止 / 断管 / 半截响应）。"""
    if isinstance(exc, _NET_ERRORS):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, _NET_ERRORS):
        return True
    # `http.client.IncompleteRead` 是「声明了这么长、实际只收到一半」—— 服务端 / 中间设备
    # 掐断连接的典型表现，与 BrokenPipe 同类。
    return isinstance(exc, http.client.IncompleteRead)


def _retryable(exc: Exception) -> bool:
    """可重试的异常：HTTP 429 / 5xx，以及 P1-5 的快速型网络错误。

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
    """发一次请求，按 7.4 对 429 / 5xx 退避重试，最多 `retries` 次额外尝试。

    P1-5：**网络类另给 `retries + 2` 的额度**。原因是这两类失败的「胜率」和代价都不同：

    * 429 / 5xx 是端点明确说「等会儿再来」，按配置的 `retries` 走；
    * 连接被掐断是**本地出口 / 中间设备**的问题，端点无辜，且失败是瞬时的 ——
      真图现场里 `retries=2` 撞上连续三次重置就整批失败，加两次几乎不花时间。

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
# 4.7 组级缓存（sqlite，只存整组译文）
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

#: I-06：**原文级**译文表（与组级 `grp` 并存，互不替代）。
#:
#: 动机：`grp` 按「整组内容」算键 —— 一组告示牌里换掉一行，整组键就变，剩下三行同原文
#: 也要重发重付。这张表按 `(原文, 显示位宽档)` 记单条译文，凑满**整组**时直接回填、
#: 一个请求都不发。
#:
#: `prompt_version` / `glossary_hash` **必须**参与命中过滤：这两者变了，旧译文可能违反
#: 新术语表（V4 会拒收 ⇒ 白跑一整轮），宁可不用。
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


def _cache_key_of(
    group_entries: Sequence[Mapping[str, object]],
    prompt_version: str,
    model: str,
    glossary_hash: str,
) -> str:
    """组级缓存键：**只调** `entries.group_cache_key`，本模块不另写一份（D10 / I8）。"""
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
    """整组命中 ⇒ 返回 `uid → 译文`；uid 集合不符视为未命中（7.4）。

    单键版本（自测与零散调用用）。批量路径走 `_cache_prefetch()` —— 一轮几千组时
    逐组 `SELECT` 本身就是「每轮固定开销」里可观的一块（T10）。
    """
    row = connection.execute("SELECT payload FROM grp WHERE key = ?", (key,)).fetchone()
    if not row:
        return None
    return _decode_cached(row[0], group_entries)


#: T10：一次 `SELECT ... IN (?)` 最多塞多少个键（SQLite 默认变量上限是 999）。
_CACHE_SELECT_CHUNK = 500


def _cache_prefetch(
    connection: "sqlite3.Connection",
    keyed: Mapping[str, Sequence[Mapping[str, object]]],
) -> Dict[str, Optional[Dict[str, Optional[str]]]]:
    """T10：**一次**把本轮全部组键取回，再在内存里逐键判命中。

    以前是「每组一次 `SELECT`」：真图 5,675 组 ⇒ 5,675 次跨 SQLite 调用 + 5,675 次
    `json.loads`（解析量无法省，跨调用可以）。这里按 `_CACHE_SELECT_CHUNK` 分块查询
    （SQLite 的变量数有上限），结果语义与 `_cache_lookup()` 逐键完全相同 ——
    同一条 `_decode_cached()`，不另写一份判据（I8）。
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


#: I-06：`orig` 表一次 `SELECT` 塞多少对 `(orig, width)`（每对占 2 个变量 ⇒ 500 < 999）。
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
    """整组校验通过、落 `translated` 时把**单条**译文写进 `orig` 表（I-06）。

    只收 `parts` 长度 1 的条目（D4：`parts` 恒为 1，这里是显式守卫），`None` 的
    空槽不写 —— 空槽不是「译文」，写进去会让下一轮把空槽误填成有字。
    """
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    rows: List[Tuple[object, ...]] = []
    for member in group_entries:
        if len(member.get("parts") or []) != 1:
            continue
        original = str(member.get("original") or "")
        text = landed.get(str(member.get("uid")))
        if not original or not isinstance(text, str) or not text:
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
    """I-06：**整组**命中 `orig` 表 ⇒ 就地填 `translated`，该组不进待发集合。

    粒度刻意选「整组」而不是「逐条」（这是 I-02 之后唯一安全的粒度）：

    * `_candidate_groups()` 是按 `status == todo` 重新聚组的，逐条填充会让一组告示牌
      只剩半个面的条目进请求 —— 模型看不到被填掉的那几槽，「非空槽数不变、只改断点」
      的规则（v5 规则 12）当场失效；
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
        and len(row.get("parts") or []) == 1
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
        # 整面换行守恒（V1）：把「已翻的用现有译文、待填的用命中译文」一起算合计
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
        # 写 `[null]`（face 组的刻意清空，4.3 #2）。不写的话这些槽仍停在 `todo`，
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
    """`translation is None` 或**全 null**（`[null]` 视为未翻，4.2 / 4.3）。"""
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


#: D34：`--only` 命中的组整组无可译文本时的明确回报前缀（不静默空跑）。
NO_TRANSLATABLE_TEXT = "无可译文本"


def _group_has_translatable_text(group: Mapping[str, object]) -> bool:
    """D34 整组判据：组内**至少一条** `original` 非空 ⇒ 该组有可译文本。

    过滤粒度恒为**整组**（4.3 D11 #1 / A.7）：混合 `face` 组里「有原文槽 +
    空槽」的空槽随整组一起保留，绝不在此判据里逐条剔除，长译文才能按 D11
    分布到空槽。整组判据只有这一份实现（I8），`_select_groups` 与 `--only`
    回报共用，避免两处口径漂移。
    """
    rows: Iterable[Mapping[str, object]] = group["entries"]  # type: ignore[assignment,index]
    return any(bool(str(row.get("original") or "")) for row in rows)


def _candidate_groups(
    payload: Mapping[str, object], only: Optional[Sequence[str]]
) -> List[dict]:
    """D34 前置：聚出「`status == todo` + `translation` 全 null」的候选组（过滤前）。

    B1-2：`conf == "low"` 的条目**不进候选集合**（不派发、不花钱、不写回），
    口径由 `entries.conf_of()` 统一给出。`_select_groups` 与 `_no_text_hint` 都经本
    函数取候选，故两处自动一致，不另写第二份判定。

    `only` 非空 ⇒ 先按 `uid` 找命中条目、**扩展到同 `group_id` 的全部条目**
    （3.6 / 4.3 重放组扩展），再在扩展后的组里筛 `todo` + 全 null。本函数只
    产出候选集合，整组过滤由 `_select_groups` 完成；`--only` 的「无可译文本」
    回报也复用它，以区分「命中但全空」与「根本没命中」。
    """
    rows = list(payload["entries"])  # type: ignore[index]
    allowed: Optional[set] = None
    if only:
        wanted = {str(uid) for uid in only}
        allowed = {str(row.get("group_id")) for row in rows if str(row.get("uid")) in wanted}
    selected = [
        row
        for row in rows
        if row.get("status") == STATUS_TODO
        and entries.conf_of(row) != "low"
        and _is_all_null(row.get("translation"))
        and (allowed is None or str(row.get("group_id")) in allowed)
    ]
    return _group_rows(selected)


def _select_groups(payload: Mapping[str, object], only: Optional[Sequence[str]]) -> List[dict]:
    """4 节待翻集合（D34）：候选组里**过滤掉「组内无任何一条 `original` 非空」的整组**。

    4 槽全空的 `face` 组（`why = face:empty-slot`）整组不进结果、不切批、不发请求；
    空槽状态保持 `todo` / `why = face:empty-slot` / `translation = null`，由全新
    `scan` 天然归一，**不改状态机**。`report.still_english` 只计 `status == todo`
    且 `original` 非空（6.6），故保持 `todo` 的空槽不计入「该翻未翻」，全量达标
    口径本就干净。混合 `face` 组整组保留，空槽随组参与整组请求与回填
    （4.3 D11 #1 / A.7 / D11 长译文分布）。`only` 的组扩展语义不变（3.6 / 4.3）。
    """
    candidates = _candidate_groups(payload, only)
    return [group for group in candidates if _group_has_translatable_text(group)]


def _no_text_hint(
    payload: Mapping[str, object], only: Optional[Sequence[str]]
) -> Optional[str]:
    """D34：`--only` 命中候选组、但这些组整组全空 ⇒ 返回明确回报文案。

    `only` 为空、或命中的候选组里至少一组有原文 ⇒ 返回 `None`（正常派发，
    或由 `run` 走「`--only` 未命中任何 todo 条目」分支），不误报「无可译文本」。
    """
    if not only:
        return None
    candidates = _candidate_groups(payload, only)
    if candidates and not any(_group_has_translatable_text(group) for group in candidates):
        return (
            f"{NO_TRANSLATABLE_TEXT}：--only 命中的组原文全为空槽"
            "（D34 整组过滤），不发请求"
        )
    return None


# --------------------------------------------------------------------------
# 7.3 响应三重校验 + 整组失败落点（M3 层，语义冻结）
# --------------------------------------------------------------------------
#
# 这三个符号自 M3 起就是对外契约（4.7 的 `RESP_SHAPE` 行、4.4 的状态迁移都挂在
# 它们身上），M4 只在其上叠编排，**不得改语义**：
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
    """7.3 三重校验：条数 / `uid` 集合 / 数组形状。不符 ⇒ `ResponseShapeError`。

    * **条数**：`len(items)` 必须等于组内 `Entry` 条数（不多不少）；
    * **`uid` 集合**：请求里的 `uid` 与响应里的 `uid` 必须**完全相同**，
      缺 `uid` / 多 `uid` / 重复 `uid` 三种都算不过；
    * **数组形状**：每条 `translation` 必须是 `list` 且长度 1（D4 逐行建模），
      元素只能是 `str` 或 `None`（`None` 仅 `face` 组由 4.3 #2 允许，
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
            f"条数：组内 {len(expected)} 条，响应 {len(items)} 条（7.3 要求逐条对齐）"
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
                f"数组形状：items[{index}].translation 长度必须为 1（D4），"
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
    """I-14：三重校验不过时，从响应里**逐条**救回可用的那些。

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
) -> dict:
    """整组失败落点：全部 `translate_failed` / `why=translate:shape`，返回 reject 行。

    `translation` **保持原样不碰**（7.3「不得采用少一段补空串的实现」）：本函数只改
    `status` 与 `why`，绝不写半截译文；正常情形下这些条目的 `translation` 仍是 `None`。
    `rejects.json` 按组写**一条**汇总，`uid` 为 `list[str]`（4.7）。
    """
    group_id = ""
    for entry in entries_of_group:
        group_id = str(entry.get("group_id") or group_id)
        mutable = entry if isinstance(entry, dict) else None
        if mutable is not None:
            mutable["status"] = STATUS_FAILED
            mutable["why"] = WHY_SHAPE
    return {
        "uid": _uids_of(entries_of_group),
        "group_id": group_id,
        "original": "",
        "translation": None,
        "rule": rule,
        "reason": f"组内 {len(entries_of_group)} 条的响应未通过 7.3 三重校验，整组不写",
        "stage": "translate",
    }


# --------------------------------------------------------------------------
# 落点辅助
# --------------------------------------------------------------------------


def _reject_row(group_entries: Sequence[Mapping[str, object]], rule: str, reason: str) -> dict:
    """按组写一条汇总记录（`uid` 为 `list[str]`，4.7）。"""
    group_id = str(group_entries[0].get("group_id")) if group_entries else ""
    return {
        "uid": [str(entry.get("uid")) for entry in group_entries],
        "group_id": group_id,
        "original": "",
        "translation": None,
        "rule": rule,
        "reason": reason,
        "stage": "translate",
    }


def _fail_entries(entries_of_group: Sequence[Mapping[str, object]], why: str) -> None:
    """失败落点：只改 `status` / `why`，**绝不碰 `translation`**（7.4 末句）。"""
    for entry in entries_of_group:
        if isinstance(entry, dict):
            entry["status"] = STATUS_FAILED
            entry["why"] = why


def _land_entry(entry: dict, text: Optional[str]) -> None:
    """回填一条：`translation = [text]`、`status = translated`、`why = null`（4.4 迁移表）。

    `text is None` 是 `face` 组的**刻意清空**（4.3 #2），必须原样保留成 `[null]`，
    绝不折成 `""`。
    """
    entry["translation"] = [text]
    entry["status"] = STATUS_TRANSLATED
    entry["why"] = None


def _width_px_of(entry: Mapping[str, object]) -> int | None:
    """P1-C：取该条的逐实例像素行宽（`hints.width_px`）；没有 / 非法返回 `None`。"""
    hints = entry.get("hints")
    value = hints.get("width_px") if isinstance(hints, Mapping) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _width_issue(
    text: str,
    width_key: str,
    skips: Optional[Dict[str, int]] = None,
    limit_px: int | None = None,
) -> Optional[dict]:
    """按 `hints.width` 做显示自检（**占位符还原后**的字符串，7.4）。

    `limit_px`（P1-C）：逐实例的像素行宽（`hints.width_px`）。只有单行像素路径用它，
    折行路径（`book`）仍按档位固定的折行宽度算 —— 书页的折行宽度是客户端常量。

    D35 第二步三分为：
    - `layout.checks_single_line(kind)` ⇒ 单行像素路径（`layout.check`，`unit="px"`）；
    - `layout.checks_wrapped_lines(kind)` ⇒ **成书页**：判「拆页后是否超过成书 100 页
      上限」（`unit="页"`）。D40 改了这一步的口径：超 14 行不再算超宽 —— 那种译文由
      `apply` 拆成「原页 + 溢出页」，14 行只是**分页单位**，不是上限；
    - 其余 ⇒ `return None`（`none` / 表外档位不查）。
    判据只此一份、全部委托 `layout` / `book`（I8），`translate` 不自写 book 分支。

    D35 补漏：折行分支前先过 `cmdkit.is_component_literal()`（组件字面量页的宽度要解析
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

    **不改那个函数**（M3 语义原样保留）：只做格式适配。
    """
    mapped: List[dict] = []
    for item in items if isinstance(items, list) else []:  # type: ignore[union-attr]
        if not isinstance(item, Mapping):
            mapped.append({"uid": None, "translation": None})
            continue
        mapped.append({"uid": item.get("uid"), "translation": item.get("parts")})
    return mapped


#: D36 / B7：**单批**总共最多发几个请求（T11：补发与重出共用这一份预算）。
#:
#: G3 之前是两份各 8 的额度：`_repair_missing(cap=REPAIR_CAP)` 一次，
#: `_reemit()` 里再 `_repair_missing()` 开一份 —— 单批最坏 1 + 8 + 8 = 17~18 个请求
#: （真图实测「缺组 + 硬超宽」同批出现时会走到这个量级）。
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

#: B7：合并补发之后仍然缺的组，最多再走几轮（每轮重新 `plan_batches` 切批再发）。
#: 预算（`_RequestBudget`）是**跨轮累计**的 ⇒ 轮数只在预算没花完时才有意义；
#: 缺口批数超过预算的组直接判「按原判失败」，并**不再进入后续轮**
#: （否则轮数会把上限放大成假象）。
REPAIR_ROUNDS = 3


class _RequestBudget:
    """一批的**请求预算**（T11）：同时覆盖「缺组补发」与「硬超宽重出」。

    `used` 同时是 T08 进度行里 `attempts=` 的口径：**真实请求数**（`_send` 调用次数，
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

    P1-4：第三个值是**每批最多几个组**。补发必须与主链用同一个上限 —— 补发正是为了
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
    """D36 / B7：批内缺组**合并补发**（**在三重校验之前**，不放宽任何判据、不补空串）。

    现场证据（真图重放，`MEASURED`）：2 组 1083 字符的请求 `finish_reason=stop`、只回 1
    组；单组 695 字符必成。⇒ 缺组是**模型合规问题**，工具必须兜，不能整批判死。

    B7 现场数据：上一轮整图 19 分 31 秒里，**22 批退化**（模型只回 1 组），老实现
    「一组一请求」把 22 批放大成约 160 次串行 HTTP（4.3 s/次）。合并后同样的缺口只需
    1~3 次请求。

    规则：
    * 整条响应**一个 uid 都没有** ⇒ 一次补发都不发（全程空响应属端点/提示词问题，见 D-6）；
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
    """该组集合的字符数（**占位符保护前**的 `original` 长度和，7.4）。"""
    return sum(
        len(str(row.get("original") or "")) for group in groups for row in group["entries"]
    )


# --------------------------------------------------------------------------
# 阶段入口
# --------------------------------------------------------------------------


def _read_manifest(out_dir: pathlib.Path) -> dict:
    path = out_dir / "manifest.json"
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _write_json(path: pathlib.Path, payload: object) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _load_json(path: pathlib.Path) -> object:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _write_stage_rejects(path: pathlib.Path, rows: Sequence[dict]) -> None:
    """按阶段替换写 `rejects.json`（D29）：丢 `stage=="translate"` 的旧行，再追加本次行。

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
# T11：冒烟凭据（`smoke.json`）
# --------------------------------------------------------------------------

#: 冒烟凭据文件名（落在产物目录根下，与 `manifest.json` 平级）。
SMOKE_FILE = "smoke.json"

#: 凭据的 schema 号：格式一变必须整体失效，不许「旧格式当新格式读」。
SMOKE_SCHEMA = 1


def _smoke_key(cfg: Mapping[str, object], glossary_hash: str) -> dict:
    """冒烟凭据的判据集合：**同一模型 + 同一提示词 + 同一术语表 + 同一注册表 + 同一端点**。

    施工单把它叫「四元组」，实际列的是 5 项（`prompt_version` / `model` /
    `glossary_hash` / `registry_hash` / `base_url_sha[:12]`），按 5 项实现 —— 少一项
    都会让「换了模型却复用上次的冒烟结论」这类事故从缝里溜过去。

    端点只落 `sha256` 的前 12 位：**不落原始 `base_url`**（R17 / R18 的同一条路子，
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
        # D40：成书条目的超限口径从「行」变成「页」（拆页后超过 100 页），标签跟着换，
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

    `why` 为空串表示通过；否则是 7.5 的 `translate:placeholder`（§5：整批不写）
    或 `translate:shape`（`len(translation) == len(parts) == 1` 不成立，只废该组）。
    `texts` 里的 `None` 是 `face` 组刻意清空，**原样保留**，绝不折成 `""`（4.3 #2）。
    """
    texts = {str(item["uid"]): item["translation"][0] for item in items}
    restored: Dict[str, Optional[str]] = {}
    for entry in group["entries"]:  # type: ignore[index]
        uid = str(entry["uid"])
        raw = texts.get(uid)
        if len(entry.get("parts") or []) != 1:  # type: ignore[union-attr]
            return None, WHY_SHAPE, f"uid={uid} 的 parts 不是 1 段（E2）"
        if raw is None:
            restored[uid] = None  # 刻意清空，原样保留（4.3 #2）
            continue
        # I-03：请求侧只发了组件内层文本 ⇒ 还原也必须按内层文本判、再回填骨架
        _masked, fragments = _request_text_of(entry)
        out = restore(raw, fragments)
        if not restore_ok(raw, fragments, out):
            return None, WHY_PLACEHOLDER, (
                f"uid={uid} 占位符还原失败（片段 {len(fragments)} 个 / "
                f"模型返回 {len(KEEP_PATTERN.findall(raw))} 个 token）"
            )
        original = str(entry.get("original") or "")
        if cmdkit.component_text_span(original) is not None:
            spliced = cmdkit.splice_component_text(original, out)
            if spliced is None:
                # 请求时能定位、还原时定位不到 ⇒ 只可能是原文被改过；不猜位置，按 shape 废该组
                return None, WHY_SHAPE, f"uid={uid} 组件字面量回填失败（text 节点不可定位）"
            out = spliced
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
    规则是「最多一次」，不是「重出失败就整组失败」（7.4）。

    D36：重出回包同样可能缺组，`parse_content` 之后先过一次 `_repair_missing()`
    （`cfg` / `rows` 缺省为 `None` / 空 ⇒ 只做「不补发」的退路，不改变既有语义）。

    **D47 `scope`**：本次重出**只关心**哪些组（`group_id` 列表），缺省 `None` = 全部
    `placed`。必须传而不能靠「整批都算」：D47 把一批从 10 组放大到 300 组之后，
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

    # T11：重出与「缺组补发」共用同一份预算（`BATCH_REQUEST_BUDGET`）。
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
    # D47：只在 `targets`（本次重出真正问过的组）里替换 —— 理由见 docstring 的 `scope`。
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


def _write_stats(out_dir: pathlib.Path, counts: Mapping[str, int]) -> None:
    """`stats.json` 的 `translate` 段：只记本次增量（4.7 / 3.6）。

    `stats` 的计数键取自 4.7 的封闭集合，其中与 `translate` 相关的只有
    `translate_failed`；`translated` / `cache_hit_groups` 等属**批次统计**
    （`counts` 返回值），不写进 `stats.json`（`Stats` 会拒收表外键）。
    """
    stats_payload = _load_json(out_dir / "stats.json")
    previous = stats_payload if isinstance(stats_payload, dict) else {}
    if not previous:
        previous = stats_mod.Stats().to_dict()  # 六阶段分组顺序保持稳定
    counter = stats_mod.Stats()
    counter.set("translate", "translate_failed", int(counts["translate_failed"]))
    previous["translate"] = counter.to_dict()["translate"]
    _write_json(out_dir / "stats.json", previous)
    # B8 / I-08：阶段收尾追加一行快照（`stats.translate.jsonl`）
    stats_mod.snapshot(out_dir, "translate", previous)


#: 组的全部条目都在这几个状态里 ⇒ 该组进「已完成组（重发可跳过）」（D28）。
#:
#: T02：补 `written_noop` —— 零字节空转也是**做完**了（写回层已处理、没有再写的必要）；
#: 漏掉它会让这类组既不进「已完成」也不进「未完成」，在报告里凭空消失。
#: `idle_pending` **故意不收**：它是「待人工裁决」，进「已完成」等于默认接受没翻。
REPORT_COMPLETE_STATUSES: Tuple[str, ...] = ("translated", "accepted", "written", "written_noop")
#: 组的条目里只要有一个在这两个状态里 ⇒ 该组进「未完成组（供 --only）」（D28）。
REPORT_INCOMPLETE_STATUSES: Tuple[str, ...] = (STATUS_TODO, STATUS_FAILED)

#: P2-4：`report.md` 里「未完成组（供 --only）」最多内联多少行。
#:
#: 这段是**操作清单**，人只会抄头几条去跑 `--only`；真图残留上千组时，
#: 把 1,000 行糊在 `report.md` 里既打不开也用不上。其余进 `replay.txt`（一行一个 uid，
#: 可直接 `cut`/抄给 `--only`）。
INLINE_FAILED_GROUPS = 20
#: P2-4：`report.md` 里「已完成组」最多内联多少行（其余进 `lists/done-groups.txt`）。
INLINE_DONE_GROUPS = 20

#: P2-4：外置清单元数据文件名（都落在产物目录里，属旁路文件，删掉不影响重放）。
REPLAY_FILE = "replay.txt"


def _report_sections(
    payload: Mapping[str, object], out_dir: pathlib.Path | None = None
) -> Tuple[List[str], List[str]]:
    """从 `entries.json` 的**全量状态**推导 `report.md` 两段清单（D28 / 7.4 / 4.7 / P2-4）。

    这两段的用途是「**供后续 `--only` 使用的操作清单**」，因此必须反映**整体状态**，
    而不是「本次调用处理了谁」。用 `done` / `failed` 累加器会把上一轮已完成的组写成
    「（无）」—— 用户下次想抄 `--only` 就抄不到东西了（D28 修的就是这个）。

    推导规则：
      * **已完成组** = 组内全部条目 `status ∈ {translated, accepted, written}`
      * **未完成组** = 组内存在 `status ∈ {todo, translate_failed}`；`uid` 列该组的
        未完成条目，`原因` 取该组**第一条**非完成条目的 `why`（`todo` 且无 `why` 时
        写 `todo`，与 `why` 字段自身口径一致）
      * 全组 `skipped` / `kept` 这类人工决定 ⇒ 两段都不入

    因为结果是状态的纯函数，`merge_section` 的「整段替换」语义反而安全了：重跑几次
    段内容都一样，不会重复也不会丢。

    P2-4：给定 `out_dir` 时**另落两份外置清单**（真图里这两段各上千行）：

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
    """P2-4：落 `replay.txt` 与 `lists/done-groups.txt`（纯派生文件，写失败不影响主流程）。

    这两份是**旁路文件**：删掉不影响任何重放（`entries.json` 才是事实源），
    所以写失败只跳过 —— 报告瘦身不该把一个已经跑完的 translate 弄成异常退出。
    """
    header = [
        "# 未完成组清单（供 `--only` 重放）：一行一个未完成条目",
        "# 列：uid<TAB>group_id<TAB>原因（todo 且无 why 时写 todo）",
        "# 用法：mc-l10n run <路径> --only <uid>（可重复；同组条目会自动一起重置，4.3）",
    ]
    body = "\n".join(list(header) + list(replay_lines))
    try:
        (out_dir / REPLAY_FILE).write_text((body + "\n") if replay_lines else "\n".join(header) + "\n",
                                          encoding="utf-8")
        lists_dir = out_dir / "lists"
        lists_dir.mkdir(parents=True, exist_ok=True)
        done_body = "\n".join(["# 已完成组（重发可跳过）：列 = group_id<TAB>条目数"] + list(done_lines))
        (lists_dir / "done-groups.txt").write_text(done_body + "\n", encoding="utf-8")
    except OSError:  # pragma: no cover - 磁盘只读等环境问题，不该打断已完成的 translate
        return


def _write_report(
    out_dir: pathlib.Path,
    payload: Mapping[str, object],
    circuit_line: Optional[str] = None,
) -> None:
    """`report.md` 两段清单（`--only` 的输入）；不重写别人的段（`merge_section`）。

    两段内容由 `_report_sections()` 从 `entries.json` **全量状态**推导（D28），
    不使用本次调用的 `done` / `failed` 累加器。

    `circuit_line` 非空时追加到「未完成组」段末：熔断是整轮事件，`messages` 里那句
    只有终端看得到，报告文件里也必须留结构化落点（P1#3）。

    P2-4：两段正文只留前 `INLINE_DONE_GROUPS` / `INLINE_FAILED_GROUPS` 行，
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
    """一批的「待落盘判定」空壳 —— `_fetch_batch()` 的唯一返回类型（D47）。

    字段含义：
    * `messages`：本批要追加进 `run()` 的提示（线程内先攒着，落盘时按批序合并）；
    * `failures`：`[{"entries", "why", "row"}]`，按产生顺序落盘（整组失败）；
    * `placements`：`[{"group", "texts"}]`，成功组与它的 `uid → 译文`；
    * `re_emit`：本批是否触发过「硬超宽重出」（0/1，落盘时加到 `counts["re_emit"]`）；
    * `skips`：`component_pages` 之类的跳过计数（**每批一份**，避免多线程抢写同一 dict）；
    * `hard_uids`：重出后仍超宽的 uid 集合（落盘时用来决定要不要报那一行）；
    * `requests`（T08/T11）：本批**真实请求数**（主请求 + 缺组补发 + 硬超宽重出，
      取自 `_RequestBudget.used`；一次请求内部的 429 重试链只算一次请求）；
    * `requested` / `returned`（P1-4）：本批**请求了几组**、**首轮回了几组**。
      `returned` 初值 `None` 表示「没走到解析这一步」（请求就挂了），不计入退化统计 ——
      那种批属于失败，不属于「模型退化」；
    * `net_only`（P1-5）：本批是不是**纯网络失败**（请求抛的是快速型网络错误）。
      纯网络零成功不熔断、只降并发，见 `run()` 的主循环。
    """
    return {
        "index": index,
        "messages": [],
        "failures": [],
        "placements": [],
        "re_emit": 0,
        "skips": {},
        "hard_uids": set(),
        "requested": 0,
        "requests": 0,
        "returned": None,
        "net_only": False,
    }


def _may_need_reemit(groups: Sequence[Mapping[str, object]]) -> bool:
    """T11：本批**是否可能**触发硬超宽重出（静态判据，只看 `hints.width` 档位）。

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
) -> dict:
    """处理一批的**网络与解析**部分：请求 → 解析 → 逐组校验 → 还原 → 宽度重出。

    D47：本函数**只发请求、只算判定**，返回 `_new_outcome()` 结构 —— **不碰**
    `payload`（`entries`）/`counts`/`connection`/共享 `messages`，因此可以被
    `ThreadPoolExecutor` 并发调用；所有副作用由主线程 `_land_batch()` 按提交顺序落地。
    SQLite 连接始终只有一个线程在用。

    失败只落判定，不抛出（worker 抛出的异常由 `run()` 侧兜成该批失败）。

    **D26**：本批的**所有**发请求动作（主请求、以及宽度硬超宽的 `_reemit` 重出）
    一律用 `effective` —— 端点不流式返回，超时即「整批生成时长上限」，超限批
    45 s 装不下就必须整体换成 `timeout_oversize`，只换主请求而漏掉重出那一路
    会让重出必超时。
    """
    effective = timeout_oversize if oversize else timeout
    outcome = _new_outcome(index)
    # T11：**一批一份请求预算** —— 主请求 + 缺组补发 + 硬超宽重出共用（见
    # `BATCH_REQUEST_BUDGET`）。T08 的进度行 / 批日志里的 `requests` 就取它的 `used`。
    budget = _RequestBudget(BATCH_REQUEST_BUDGET)
    budget.take()  # 主请求占第一个名额
    outcome["requests"] = budget.used
    # P1-4：本批请求了几组 —— 与「首轮回了几组」配对，用来统计模型退化。
    outcome["requested"] = len(pending)
    messages: List[str] = outcome["messages"]
    #: 本批的跳过计数（**每批一份**：共享一个 dict 会让 8 个线程互相踩）。
    skips: Dict[str, int] = outcome["skips"]

    def fail(
        group_entries: Sequence[Mapping[str, object]], why: str, row: Optional[dict] = None
    ) -> None:
        """整组失败：**只记判定**，`entries` 的 `status` / `why` 由 `_land_batch()` 改。

        D28：不再向 `report.md` 的累加器投递（那两段改成从 `entries.json` 全量状态
        推导了），这里只攒「要写进 `rejects.json` 的行」与「失败 uid」。
        """
        outcome["failures"].append(
            {"entries": list(group_entries), "why": str(why), "row": row}
        )


    try:
        response = _send(sender, body, effective, retries)
    except Exception as exc:  # noqa: BLE001 - API 失败只落状态，不中止整个 run
        # P1-5：标记「纯网络失败」—— 主循环据此决定「降并发」还是「熔断」。
        outcome["net_only"] = _is_network_error(exc)
        messages.append(f"第 {index} 批请求失败：{exc}")
        for group in pending:
            if oversize:
                # D27（7.4 原文）：超限批按定义只含一个组，「组请求失败」本身就是
                # 「单组确实超出模型单次可承载范围」的那种失败 —— 归 `translate:truncated`
                # + `RESP_TRUNCATED`（可行动）而不是笼统的 `translate:api`。
                # `fail_group` 只改 `status` / `why`，**不碰 `translation`** ⇒ 满足
                # 7.6 判据 (b) 的「`Source` 一字不动」。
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
        # §11：`content` 缺失**或为空**都按 `translate:api` 处理（不是 shape）。
        # D-6：消息里必须明写「响应 content 为空」并指向后端 —— 空白 content 最常见的
        # 成因是 Q3 没生效（思考模式把输出整段放进 reasoning 字段），比指向 JSON 格式更可行动。
        messages.append(
            f"第 {index} 批响应 content 为空（finish_reason={finish or '缺失'}），"
            f"按 translate:api 处理：请查端点是否真的关掉了思考模式 / 是否支持 "
            f"response_format（Q3 未生效时输出会整段落在 reasoning 字段里）"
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

    # D36：缺组补发（三重校验之前）。`effective` 与主请求同一读超时（D26）。
    #
    # P1-4：`returned` 取**首轮**回了几组（补发前）—— 它衡量的是「模型这一批退化了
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
        # 两者同批出现时不能再各花各的额度（G3 前单批最坏 18 个请求）。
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

    # 逐组匹配：一组坏掉不牵连整批（7.4）
    passing: List[Tuple[Mapping[str, object], List[dict]]] = []
    for group in pending:
        group_id = str(group["group_id"])
        if group_id not in by_id:
            messages.append(f"组 {group_id} 未出现在响应里：整组 RESP_SHAPE")
            row = mark_group_failure(group["entries"])  # type: ignore[arg-type]
            fail(group["entries"], WHY_SHAPE, row)
            continue
        items = _items_of_group(by_id[group_id])
        try:
            check_group_response(group["entries"], items)  # type: ignore[arg-type]
        except ResponseShapeError as exc:
            # I-14：整组判死之前先逐条救 —— 只缺 1 条就整组重译太贵，而且重译还会再缺。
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
            messages.append(
                f"组 {group_id} 三重校验不过（{exc}）：救回 {len(subset_entries)} 条，"
                f"其余 {len(lost)} 条落 translate:shape（uid={dropped}）"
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

    # 还原 + 形状自检（7.5 / E2）
    placed: List[dict] = []
    for group, items in passing:
        restored, why, problem = _restore_group(group, items)
        if why == WHY_PLACEHOLDER:
            # §7.5「任一占位符还原不过 ⇒ 整批不写」是**安全**判据（缺 token 的译文比不翻
            # 更糟），但「整批」不该是 300 组：一组的 token 对不上就把同批其余组一起废掉，
            # 等于每批只有「全对」与「全丢」两种结局（P0-4）。改成组级隔离 —— 与下面
            # `WHY_SHAPE` 分支同构：只废该组、`continue` 处理其余组，本轮修好一处、
            # 其余照常推进。
            #
            # 不传 rejects 行：D22 明文规定 `translate:placeholder` 不写 `rejects.json`；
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
            issue = _width_issue(
                _measured_text(text),
                str((entry.get("hints") or {}).get("width") or "none"),
                skips,
                _width_px_of(entry),
            )
            if issue is None:
                continue
            if issue["enforce"] == "hard":
                need_re_emit.append(
                    {"group": record["group"], "entry": entry, "text": text, **issue}
                )
            else:
                messages.append(
                    f"超宽告警（soft，不重出）：uid={entry['uid']} "
                    f"{issue['measured']}{issue['unit']} > {issue['limit']}{issue['unit']}"
                )

    hard_uids = {str(problem["entry"]["uid"]) for problem in need_re_emit}

    if need_re_emit:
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
            # D47：重出体里只有这几组，补发与替换都必须限制在它们之内（否则整批
            # 几十个没被问过的组会被误判成「缺组」再发一轮，译文也被第二轮覆盖）。
            scope=sorted(seen),
            budget=budget,
        )
        outcome["requests"] = budget.used
        if replaced:
            messages.append(f"重出 {len(replaced)} 组并采用重出译文（每组最多重出一次）")

    # 回填与写缓存的副作用一律留给 `_land_batch()`（D47：worker 不许改 payload /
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
    """把 `_fetch_batch()` 的判定落到 `payload` / `counts` / 缓存 / `rejects` 上（D47）。

    **只在主线程按提交顺序调用**：`entries.json` 的字节与串行执行逐字节相同，
    SQLite 连接也永远只有一个线程在写。返回本批成功回填的组数（熔断判据用）。

    `land_aliases`（D48）：一组新译文落盘后，把同一缓存键的别名组就地抄一遍。回调由
    `run()` 提供（它握着 `aliases` 表与 `counts`）；本函数只负责「在正确时机叫一次」，
    保持自己与别名表解耦。
    """
    messages.extend(outcome["messages"])  # type: ignore[arg-type]
    counts["re_emit"] += int(outcome["re_emit"])  # type: ignore[arg-type]

    # ① 整组失败：改状态 + 记失败 uid + 汇总 rejects 行（顺序与串行时一致）
    for item in outcome["failures"]:  # type: ignore[union-attr]
        group_entries = list(item["entries"])
        _fail_entries(group_entries, str(item["why"]))
        failed_uids.update(str(member.get("uid")) for member in group_entries)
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
                messages.append(
                    f"重出后仍超宽，照常回填、交由 validate 终判：uid={entry['uid']} "
                    f"{issue['measured']}{issue['unit']} > {issue['limit']}{issue['unit']}"
                )
        key = str(group.get("cache_key") or "")
        if key:
            _cache_store(connection, key, str(group["group_id"]), texts, cfg, glossary_hash)
        # I-06：整组校验通过 ⇒ 把单条译文记进原文表，供下次「同原文不同分组」复用。
        _orig_store(connection, group["entries"], texts, cfg, glossary_hash)
        # D48：同键别名组就地回填（不占请求、不占批次）。切片出的片没有别名表条目，
        # 回调自己会早退；整组 primary 才有。
        if land_aliases is not None and not group.get("split"):
            land_aliases(group, texts)  # type: ignore[arg-type]
    return len(placements)


def run(
    root: str,
    work: str = scan.DEFAULT_WORK,
    only: Optional[Sequence[str]] = None,
    *,
    transport: Optional[Callable[[dict, float], dict]] = None,
    gate_checked: bool = False,
    progress: bool = False,
    retry_failed: bool = False,
) -> dict:
    """执行 `translate`；返回 `{"ok", "out_dir", "counts", "messages"}`。

    前置检查顺序固定（任一不过直接抛，不捕获）：产物目录 → `--retry-failed` 重置 →
    `check.gate` → `glossary_hash` 比对 → `config.load(require_key=True)`。

    `gate_checked`（3.6 `--only` 重放分支）：调用方（`run` 编排）已按 3.6 复验过
    `gate == pass` 与三哈希未变，**跳过第 2 步重跑闸门**。必须跳过而不能「重跑后容忍」：
    第 4 道闸门拿 `ref` 与**当前源**比对，写回后源里已是译文，重跑必然报「源已被改写」——
    重放路径上这个报错是假阳性（`check.gate` 的 docstring 已写明该前提）。
    第 3 步（`glossary_hash` 比对）仍照跑，它是防「术语表在重放中途被改」的独立护栏。

    `progress`（P2-1）：每批往 **stderr** 打一行 `[12/91] 3.2s 32组 成功30/失败2 累计38.4s`。
    CLI 打开；`run` 编排关闭（它已经有阶段级摘要，逐批行会淹掉）。走 stderr 是刻意的：
    进度是给人看的、可被 `2>/dev/null` 关掉，不污染 `stdout` 的摘要与退出码判据。

    `retry_failed`（P2-2）：**把上一轮 `translate_failed` 的条目整组退回 `todo`** 再重翻。
    与 `--only` 互斥（一个是「按状态整批重置」，一个是「按 uid 重放」，混在一起语义不清）。
    重置走 `entries.reset_statuses()` → `prepare_replay()`，与 `--only` 是同一份逻辑。

    落盘节奏（7.4 / P1-6）：**节流保存** `entries.json` —— 满 `SAVE_EVERY_BATCHES` 个脏批
    或距上次落盘 `SAVE_INTERVAL` 秒才写一次，末尾 / 熔断 / 异常路径一律强写。
    崩溃窗口 ≤ `SAVE_INTERVAL` 秒，丢的是 `status`（`cache.sqlite` 每批已提交，
    重跑零 API 成本），换掉的是「每批一次全量 `entries.json` 序列化 + 落盘」。
    """
    messages: List[str] = []

    # ---- 1. 产物目录（与 apply.run / check.run 同口径：out_dir_for + entries.json）
    out_dir = scan.out_dir_for(root, work)
    entries_path = out_dir / "entries.json"
    if not entries_path.is_file():
        raise TranslateError(f"缺少 {entries_path.name}，请先跑 scan")
    # T06/R4：旧产物（schema 1）拒跑 —— 阶段链与 `attempts` 在旧结构里不存在。
    manifest = scan.read_manifest(out_dir)
    schema_problem = scan.schema_error(manifest)
    if schema_problem:
        raise TranslateError(schema_problem)
    try:
        payload = entries.load(entries_path)
    except entries.EntriesError as exc:
        raise TranslateError(f"entries.json 不可用: {exc}") from exc

    # ---- 1.5 P2-2 `--retry-failed`：把上一轮失败的条目整组退回 todo
    #
    # 为什么放在闸门之前：闸门第 4 道是「按组重建往返」自检，它按**当前** entries 跑；
    # 重置会改 status 与 translation，所以必须先把重置落盘，闸门才检查的是将要发送的
    # 那份内容。放在 `glossary_hash` 之前也无害（那个检查只读 glossary.tsv）。
    #
    # 复用 `entries.reset_statuses()` ⇒ 与 `--only` 完全同一套重置规则（整组扩展、
    # 起始阶段判定、`validate_schema` 自检），不另写一份。
    if retry_failed:
        if only:
            raise TranslateError(
                "--retry-failed 与 --only 互斥：前者按状态整批重置失败条目，"
                "后者按 uid 重放指定条目（3.6）；要重放指定条目就别带 --retry-failed"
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

    # ---- 2. 闸门（纯只读，不改任何文件）；重放路径已由调用方复验
    #
    # T10：**闸门结论复用**。第 4 道（按组重建往返）真图要跑 5,675 组 `plan_file`，
    # 而它在「输入 / 产物 / 三哈希都没变」时必然给同一结论 —— 凭据落在
    # `manifest.gate_stamp`，由 `check` 写、这里只读。
    #
    # **第 0 道永远跑**（R10）：存档指纹是 stat 级比对，挡住的是「半新半旧的存档」，
    # 省掉它省不了几毫秒却能把整轮工作作废。所以快路径省的是 1–7 道，不是第 0 道。
    if not gate_checked:
        reusable, why = check.gate_stamp_reusable(root, out_dir, manifest)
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
                "存档指纹均未变，本轮跳过第 1–7 道，第 0 道存档指纹照跑（R10）",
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
    else:
        messages.append("重放：闸门与三哈希已由 run 复验，本阶段不重跑 check（3.6）")

    # ---- 3. 术语表哈希（冻结后改动即终止，7.2 #4）
    glossary_path = out_dir / "glossary.tsv"
    if not glossary_path.is_file():
        raise TranslateError(f"缺少 {glossary_path.name}，请重跑 check")
    digest = glossary.frozen_hash(glossary_path)
    if str(manifest.get("glossary_hash") or "") != digest:
        raise TranslateError("glossary.tsv 已变更，请重跑 check")

    # ---- 4. 配置（缺密钥由 config 自己抛，不包装、不回显、不回退其它后端）
    #
    # 这里**不校验** `cfg["prompt_version"] == PROMPT_VERSION`（D-5 裁决）：
    # `entries.cache_key()` 已经把 `prompt_version` 算进缓存键，配置改成别的版本后
    # 旧缓存自然不命中 —— 这正是 7.2 #4 要的「自动失效」。硬报错反而挡住了一次
    # 合法配置变更，且保护不了任何东西（不同 `prompt_version` 各占一段缓存，不互相污染）。
    cfg = config.load(require_key=True)
    # I-02：写回译文时同样要认配置追加的 structural 词，与 `scan` 保持同一份识别口径。
    registry.apply_config(cfg)

    # ---- I-06：原文表预填（必须在 `_select_groups()` **之前**）
    #
    # 填完的条目已不是 `todo`，`_candidate_groups()` 天然把它们排除；整组都填满的组
    # 因此完全不出现在待发集合里 —— 这就是「整组命中不发请求」。
    connection = _open_cache(out_dir / CACHE_FILE)
    orig_filled, orig_groups = _fill_from_orig(payload, connection, cfg, digest)
    if orig_filled:
        # 立刻落盘：下面「无待翻条目」那条早退路径不写 `entries.json`，不写就等于白填。
        entries.save(entries_path, payload)
        messages.append(
            f"原文表命中：{orig_groups} 组 / {orig_filled} 条按原文+位宽直接复用，"
            "整组不再发请求（I-06）"
        )

    # ---- 待翻集合
    groups = _select_groups(payload, only)
    counts: Dict[str, int] = {
        "groups": len(groups),
        "requested_groups": 0,
        "cache_hit_groups": 0,
        #: D48：同轮去重掉的组数（与 `cache_hit_groups` 分开计 —— 那不是 DB 命中，
        #: 是「本轮 primary 已经翻过一遍、别名直接抄」）。
        "deduped_groups": 0,
        #: I-06：原文表（`orig`）整组命中、直接复用而不发请求的组数 / 条目数。
        "orig_hits": orig_filled,
        "orig_groups": orig_groups,
        #: 本轮回填的条目数（原文表复用 + 缓存命中 + 真实翻译三条来源都算）。
        "translated": orig_filled,
        "translate_failed": 0,
        "batches": 0,
        "re_emit": 0,
        "chars_sent": 0,
        #: T11：**真实请求数**（含缺组补发 / 硬超宽重出 / 冒烟 / 429 重试链）。
        #: `requested_groups` 是「待发组数」，两者不是一回事 —— CLI 以前把前者
        #: 印成「请求 N」，让人以为发了 N 个请求。
        "requests": 0,
    }
    if not groups:
        messages.append("无待翻条目")
        if only:
            # D34 MUST 3：`--only` 命中的组整组全空时明确回报「无可译文本」，
            # 与「根本没命中任何 todo 条目」区分开，不静默空跑。
            hint = _no_text_hint(payload, only)
            if hint:
                messages.append(hint)
            else:
                messages.append(f"--only 未命中任何 todo 条目（传入 {len(list(only))} 个 uid）")
        # T10：**空转轮次也要重签凭据**。本轮闸门刚刚验过（复用或重跑都算通过），
        # 但 `entries.json` 的 stat 可能早在上一轮之后就被动过（例如手工 `touch`）——
        # 不重签的话下一轮会拿一个本就过期的 stat 去比对，白跑一次全量闸门。
        if manifest:
            manifest["gate_stamp"] = check.refresh_gate_stamp(out_dir, manifest)
            scan.write_manifest(out_dir / "manifest.json", manifest)
        connection.close()  # I-06：连接开得比原来早了，早退路径必须关（Windows 删目录会失败）
        return {"ok": True, "out_dir": str(out_dir), "counts": counts, "messages": messages}

    # ---- 切批阈值（去重与切批都要用，先取出来）
    batch_size = int(cfg["batch_size"])
    max_chars = int(cfg["max_chars_per_batch"])
    # P1-4：第三道约束 —— 一批最多几个组（`batch_size` 限条目数，模型按组回包）。
    max_groups = _max_groups_of(cfg)

    frozen = glossary.load_frozen(glossary_path)
    # ---- 3.5 T03a 二次拦截（R45）：空术语表不许照跑 ----
    #
    # `check` 第 5 道已经改成「0 行 + 有候选 ⇒ blocked」，但 `run --only` 走
    # `gate_checked=True` 会**跳过第 5 道**（3.6：闸门与三哈希已由 run 复验）——
    # 那是当前唯一的绕过口，只在 check 拦不够。
    #
    # 口径与 check 同源（`glossary.load_candidates`）：候选表为空 ⇒ 本图确实没有专名
    # 要冻结，空表是**唯一可能**的表（= 「没跑」），放行；有候选却交空表 ⇒ 等于把
    # 「未定稿」伪装成「已冻结」，V4 术语校验与跨条目一致性会全部静默失效（issue 14）。
    if not frozen:
        try:
            candidates = glossary.load_candidates(out_dir / "glossary.candidates.tsv")
        except glossary.GlossaryError as exc:
            # 候选表不可读 / 非 UTF-8：这是**输入坏了**，不是「本图没有专名」——
            # 既不能放行（空表照跑 = R45 违规），也不许把 GlossaryError 原样冒出去
            # （CLI 只会给 traceback）。统一转成 TranslateError，让人看得懂怎么修。
            connection.close()  # 早退必须关连接（先开 cache 是为了 I-06 的原文预填）
            raise TranslateError(str(exc)) from exc
        if candidates:
            connection.close()
            raise TranslateError(
                f"冻结术语表 {glossary_path.name} 是 0 行，但候选表里有 {len(candidates)} 条"
                f"专名待定稿（{out_dir / 'glossary.candidates.tsv'}）：空表照跑会让术语约束"
                "静默失效（R45）。请给候选表定稿后重跑 check，再翻"
            )
    rows = sorted(frozen.items())  # 固定顺序 ⇒ 同 glossary_hash 的 system content 逐字节一致
    model = str(cfg["model"])
    prompt_version = str(cfg["prompt_version"])
    timeout = _read_timeout(cfg)
    # D26：超限批的读超时与常规批不同，整轮只需算一次（与批内容无关）。
    oversize_timeout = _read_timeout(cfg, oversize=True)
    retries = int(cfg["retries"])
    use_response_format = bool(cfg.get("response_format"))
    # T08：观测包在 transport 外层（一行一个**线上请求**）。`observe` 同时是本轮真实
    # 请求数的唯一计数器（`counts["requests"]`，T11 用它替换掉「待发组数」那个假口径）。
    observe = _Observability(out_dir, cfg)
    batch_log = _BatchLog(out_dir)
    sender = _observed_sender(
        transport if transport is not None else http_transport(cfg), observe
    )

    rejects: List[dict] = []
    # D28：`report.md` 两段不再用 `done` / `failed` 累加器，改从 `entries.json` 全量
    # 状态推导（`_report_sections`）；这里只留 `rejects.json` 与计数要用的两个集合。
    failed_uids: set = set()

    #: D35 补漏：组件字面量页跳过行数判据的计数（**不进 `counts`**，`stats.json` 的键冻结）。
    #: `run()` 末尾汇总成一行提示，避免「跳过了但没人知道」。
    skips: Dict[str, int] = {"component_pages": 0}

    # ---- D48 同轮去重：同一个组级缓存键只发一次
    #
    # 背景：`cache.sqlite` 只在**开局**查一次，本轮刚翻出来的组要到下一轮才进缓存 ⇒
    # 同一段文字在**同一次运行里**被反复送（真图实测 5,675 组只对应 2,888 个键，
    # 重复最狠的键出现 698 次 —— 77% 的字符是重复劳动）。
    #
    # 安全性论证：`entries.group_cache_key()` 已把 `parts` / `width` / `width_px` /
    # `context` / `loc_type`（经每条 `cache_key`）+ `prompt_version` / `model` /
    # `glossary_hash` 全部入键。**同键 ⇒ 送给模型的提示词逐字节相同 ⇒ 译文必然相同**，
    # 这正是「下一次运行命中缓存」会给出的结果，我们只是把它提前到同轮生效。
    # 所以这里不是「猜」，是把已有的缓存语义前移一步。
    #
    # 两个例外，都**不**参与去重（各自照常发请求，行为与 D47 一致）：
    #   * 超限组（条数/字符越界）：它们要么被切片、要么单独成 oversize 批，键是**片级**
    #     的（`_split_group` 之后每片 entries 不同），拿父组键当别名会把不同片的译文串起来；
    #   * 切片后的片本身就不是「组」，没有别名可言。
    # 真图上超大组只有 3 个（且互不相同），付出「可能多花 1~2 个 oversize 请求」换掉
    # 整条「片级别名」逻辑，是划算的。
    def _oversized_rows(group: Mapping[str, object]) -> bool:
        rows = list(group["entries"])  # type: ignore[index]
        chars = sum(len(str(row.get("original") or "")) for row in rows)
        return len(rows) > batch_size or chars > max_chars

    primaries: List[Mapping[str, object]] = []
    aliases: Dict[str, List[Mapping[str, object]]] = {}
    owners: Dict[str, Mapping[str, object]] = {}
    for group in groups:
        if _oversized_rows(group):
            primaries.append(group)  # 键在下面的逐组打标里算（不参与去重）
            continue
        key = _cache_key_of(group["entries"], prompt_version, model, digest)  # type: ignore[arg-type]
        group["cache_key"] = key
        owner = owners.get(key)
        if owner is None:
            owners[key] = group
            # 命中查询**推迟**到 `_cache_prefetch()`（T10）：这里只定键与去重归属。
            primaries.append(group)
            continue
        # 别名：不查库、不进批、不发请求，等 primary 落盘后按槽位顺序抄过来。
        group["cached_texts"] = None
        aliases.setdefault(key, []).append(group)

    counts["deduped_groups"] = sum(len(items) for items in aliases.values())
    if counts["deduped_groups"]:
        saved = sum(
            len(str(row.get("original") or ""))
            for items in aliases.values()
            for group in items
            for row in group["entries"]
        )
        messages.append(
            f"同轮去重：{counts['deduped_groups']} 组 / {saved} 字符与 "
            f"{len(aliases)} 个缓存键重复，复用首批译文、不发请求"
        )

    # ---- 切批：**只拿 primary 组**（别名组一个都不进批，也就不占请求）
    batches = plan_batches(primaries, batch_size, max_chars, max_groups)
    counts["batches"] = len(batches)

    # D47：缓存打标**在切批之后**补做 —— 被切开的片各有自己的 `entries`，缓存键必须按片
    # 算（拿父组的键会让几片互相覆盖）。已经打过标的组（primary）不重算：它们的键必须是
    # **整组**键，别名表就是按整组键挂的。
    for batch in batches:
        for group in batch["groups"]:
            if "cache_key" in group:
                continue
            key = _cache_key_of(group["entries"], prompt_version, model, digest)  # type: ignore[arg-type]
            group["cache_key"] = key

    # ---- T10：命中查询**一次取回**（原来每组一次 `SELECT`）
    #
    # 键与组一一对应到「这一组要判命中」的粒度：整组键（primary）与片键（切批后补打标
    # 的片）都进同一张表，只查一次。同键多条时取**首见**的那条的 `entries` 去解 ——
    # 键是 entries 内容算出来的，同键 ⇒ uid 集合相同，取谁解出来的 `uid → 译文` 都一样。
    lookup: Dict[str, Sequence[Mapping[str, object]]] = {}
    for batch in batches:
        for group in batch["groups"]:
            if "cached_texts" in group:  # 别名组：恒 None，不查库
                continue
            lookup.setdefault(str(group["cache_key"]), group["entries"])  # type: ignore[arg-type]
    cached_by_key = _cache_prefetch(connection, lookup)
    for batch in batches:
        for group in batch["groups"]:
            if "cached_texts" in group:
                continue
            group["cached_texts"] = cached_by_key.get(str(group["cache_key"]))

    # ---- P1-6 落盘节流
    #
    # 老实现是「每批结束保存一次 `entries.json`」。真图 91 批 × 约 7,900 条 ⇒ 91 次
    # 全量序列化 + 落盘（每次几十毫秒到上百毫秒），纯属自己拖自己；本轮还把批数从
    # 53 抬到 91（P1-4 的组数上限），再按批落盘等于把提速又吃掉。
    #
    # 节流后崩溃窗口 ≤ `SAVE_INTERVAL` 秒，丢的只是 `status`：
    #   * `cache.sqlite` 是**每批 commit** 的（`_cache_store`）⇒ 译文不丢；
    #   * 重跑时这些组全部命中缓存 ⇒ **零 API 成本**，只白跑一遍本地解析。
    # 所以「脏批 ≥ SAVE_EVERY_BATCHES 或距上次 ≥ SAVE_INTERVAL」才写，其余情况只在
    # 内存里改；末尾 / 熔断 / 异常路径一律 `force=True` 强写（见 `finally`）。
    saved_at = [time.monotonic()]
    dirty_batches = [0]

    def _save(force: bool = False) -> None:
        if not force:
            dirty_batches[0] += 1
            due = dirty_batches[0] >= SAVE_EVERY_BATCHES or (
                time.monotonic() - saved_at[0]
            ) >= SAVE_INTERVAL
            if not due:
                return
        entries.save(entries_path, payload)
        saved_at[0] = time.monotonic()
        dirty_batches[0] = 0

    def _is_cached(group: Mapping[str, object]) -> bool:
        return group.get("cached_texts") is not None

    def _land_cached(group: Mapping[str, object]) -> None:
        """组级缓存命中：整组按 `uid` 回填，仍要过宽度自检（4.7）。"""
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

    def _land_aliases(primary: Mapping[str, object], texts: Mapping[str, Optional[str]]) -> int:
        """D48 / D49：把 primary 的逐**位置**译文抄给同键别名组，返回回填的条目数。

        **必须按位置 zip，不能按 `slot` 值查表**（D49 真图崩溃的根因）：

        * `entries.cache_key()` **不含 slot 值**（只含 `parts` / `width` / `width_px` /
          `context` / `loc_type` / 版本），`group_cache_key()` 只是「按 slot 升序把每条
          `cache_key` 串起来哈希」；
        * 所以「同键」只保证**内容序列相同**，**不保证 slot 数值相同**。真图里
          `emit()` 指纹合并出的 `text` 组 slot 是不连续的（0、2、3、4…1966），两个不同
          容器里的同内容组各有一套编号 —— 拿 slot 值当字典键查表必然落空，落空就传
          `None`，`_land_entry` 写 `[null]`，而 `[null]` **只有 face 组合法**（4.3 #2），
          非 face 组会让 `entries.save()` 的 schema 自检抛错、整轮 translate 崩掉。

        正确做法：两边都按 slot 升序排序（与 `group_cache_key` 的排序同口径）后
        **按位置 zip**，槽位数值根本不参与。

        条数不同（键不该相同，只可能是键被谁改坏了）⇒ **整组跳过、保持 todo**，一个字
        都不写：写半截或写 `[null]` 都会把 `entries.json` 弄成非法状态，那比「这轮没翻
        完」严重得多。跳过只记一行 message，下一轮这些组自然成为 primary 各自重试。

        宽度自检**不重复做**：`width` / `width_px` 都在缓存键里，别名与 primary 的判定
        逐字节相同，再报一遍只会让「698 个别名」刷出 698 条一样的告警。
        """
        key = str(primary.get("cache_key") or "")
        if not key:
            return 0
        group_list = aliases.get(key)
        if not group_list:
            return 0
        primary_sorted = sorted(
            primary["entries"], key=lambda member: int(member.get("slot") or 0)  # type: ignore[index,union-attr]
        )
        landed = 0
        for alias in group_list:
            alias_sorted = sorted(
                alias["entries"], key=lambda member: int(member.get("slot") or 0)  # type: ignore[index,union-attr]
            )
            if len(alias_sorted) != len(primary_sorted):
                first_uid = ""
                if alias_sorted:
                    first_uid = str(alias_sorted[0].get("uid"))
                messages.append(
                    f"同键别名组条目数不一致（{len(alias_sorted)} vs {len(primary_sorted)}），"
                    f"整组跳过、保持 todo：uid={first_uid}"
                )
                continue
            for member, donor in zip(alias_sorted, primary_sorted):
                _land_entry(member, texts.get(str(donor.get("uid"))))  # type: ignore[arg-type]
                counts["translated"] += 1
                landed += 1
        return landed

    # ---- 7.4 冒烟试译：常规批前置、独立请求、不回填 / 不改状态 / 不计入 translated
    #
    # T11：**凭据复用**。冒烟是「端点 + 模型 + 提示词现在还能正常回包」的探针，判据只有
    # 5 项（见 `_smoke_key`）。这 5 项都没变时再冒一次烟，结论必然相同 —— 白白多花一个
    # 请求，还让「重跑」多一个可能失败的点（真图重跑就常被这一下绊住）。
    # 凭据只认上次**真的通过**的那一套判据：失败时 `_drop_smoke()` 会把文件删掉。
    pending_any = any(not _is_cached(group) for batch in batches for group in batch["groups"])
    if pending_any:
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
                # D36：冒烟样本缺组同样先补发，补上则该批照常发（真图重放就卡在这一步）。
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
                # T11：坏端点 / 坏凭据不许留下「已通过」的凭据 —— 下一轮必须重新冒烟。
                _drop_smoke(out_dir)
                counts["translate_failed"] = sum(
                    len(group["entries"]) for batch in batches for group in batch["groups"]
                )
                connection.close()
                observe.flush()  # T08：冒烟那一次请求也要落 net.jsonl
                # QA 复核未 2：冒烟失败这条路也得把**真实请求数**填上 —— 否则坏端点下
                # `net.jsonl` 有 1 行、transport 被调 1 次，而 `counts.requests` 是 0，
                # CLI 会印「请求 0」，直接顶翻 T11 的「真计数」。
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
            # T11：记下「这套判据下冒烟已通过」，下一轮同样判据直接跳过这个请求。
            if smoke_key is not None:
                _save_smoke(out_dir, smoke_key)

    circuit = False
    circuit_at = 0
    zero_streak = 0
    # P1-5：网络型零成功累计降并发的次数（上限 `MAX_CONCURRENCY_DEGRADATIONS`）。
    degradations = 0
    # P1-4：退化批计数 —— 首轮回包组数不到请求一半的批。它不参与成败判定，
    # 只作为末尾一行提示：连续出现说明 `max_groups_per_batch` 还可以再小。
    degraded_batches = 0
    # D47：并发度从 `config["concurrency"]` 来（`<= 0` 已由 config 夹成 1）。
    workers = _workers_of(cfg)
    # P1-5：线程池按初始 `workers` 建（缩池不安全），实际在飞数量由 `current_workers`
    # 控制 —— 降并发只是「不再续杯」，已发出的批照常收尾，结果一条都不少。
    current_workers = workers
    messages.append(f"并发发送：{workers} 路，{len(batches)} 批")

    # P2-1 进度基准：`batch_started` 是本批开始时刻（进度行里的 `3.2s`），
    # `loop_started` 是整轮起点（进度行里的 `累计38.4s`）。
    loop_started = time.monotonic()
    batch_started = loop_started

    #: `index → 该批待发的组`，供 worker 异常兜底时把「这一批没落盘」变成明确的失败。
    plan_batches_index: Dict[int, List[Mapping[str, object]]] = {}

    def _prepare(index: int, batch: Mapping[str, object]) -> Tuple[int, dict, list]:
        """提交前的**纯读**步骤：分出缓存命中 / 待发。"""
        pending: List[Mapping[str, object]] = [
            group for group in batch["groups"] if not _is_cached(group)  # type: ignore[union-attr]
        ]
        return index, dict(batch), pending

    def _submit(pool: "concurrent.futures.ThreadPoolExecutor", index: int, batch: Mapping[str, object]):
        """把一批挂到线程池；缓存命中的组不产生请求（落盘时才回填）。"""
        index, frozen_batch, pending = _prepare(index, batch)
        plan_batches_index[index] = pending
        # T08：批级观测的 start 行（主线程写，与 land 行按 `batch` 配对）。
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
        )
        return index, frozen_batch, pending, future

    def _outcome_of(future, index: int) -> dict:
        """取一个 worker 的结果；**任何异常都兜成该批失败**，不许掀翻整轮、不许静默丢批。"""
        try:
            return future.result()
        except BaseException as exc:  # noqa: BLE001 - worker 异常必须只影响本批
            outcome = _new_outcome(index)
            outcome["messages"].append(f"第 {index} 批 worker 异常：{exc!r}")
            for group in plan_batches_index.get(index, []):
                outcome["failures"].append(
                    {"entries": list(group["entries"]), "why": WHY_API, "row": None}
                )
            return outcome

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
                prepared = _submit(pool, index, batch)
                plan_batches_index[index] = prepared[2]
                inflight.append(prepared)
                return True

            while len(inflight) < current_workers and pump():
                pass
            while inflight:
                batch_started = time.monotonic()
                index, batch, pending, future = inflight.popleft()
                outcome = _outcome_of(future, index)
                success = 0

                # ① 缓存命中先整组回填（仍在主线程、按批序）
                for group in batch["groups"]:
                    if _is_cached(group):
                        _land_cached(group)
                        counts["cache_hit_groups"] += 1
                        # D48：DB 命中的 primary 也要把译文抄给同键别名组
                        _land_aliases(group, group["cached_texts"])  # type: ignore[arg-type]
                        success += 1

                # ② 网络判定落盘（**按提交顺序**，与串行执行逐字节相同）
                if pending:
                    success += _land_batch(
                        outcome,
                        connection=connection,
                        counts=counts,
                        messages=messages,
                        reject_rows=rejects,
                        failed_uids=failed_uids,
                        skips=skips,
                        cfg=cfg,
                        glossary_hash=digest,
                        land_aliases=_land_aliases,
                    )

                _save()  # P1-6：节流；真正落盘由脏批数 / 时间间隔决定

                # P1-4 退化批：首轮回包组数不到请求一半（`returned` 为 None 表示没走到
                # 解析，那属于失败而不是退化，不计）。
                requested = int(outcome.get("requested") or 0)
                returned = outcome.get("returned")
                if requested >= 2 and isinstance(returned, int) and returned * 2 < requested:
                    degraded_batches += 1

                # T08：批级观测的 land 行（与上面的 start 行配对）+ 请求级观测落盘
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

                # P2-1 逐批进度（stderr，可被 `2>/dev/null` 关掉）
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
                        # P1-5：**纯网络**零成功先降并发，不熔断。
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
                            # P1：熔断只做三件事 —— 置标记、记批次、跳出。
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
        # P1-6：**任何**退出路径都不许把内存里的最后状态丢掉。
        #
        # T10：删掉重复的那一次 —— 正常走完 / 熔断 break 这两条路径都会落到函数尾部那次
        # `_save(force=True)`（相隔几十行，见结尾），在这里再整份序列化一遍纯属白烧
        # （真图 20,561 条，一次全量 dump + 原子替换）。真正只有**异常逃逸**这一条路径
        # 到不了末尾，所以这里只给它兜底。
        if sys.exc_info()[0] is not None:
            _save(force=True)
        # T08：请求级观测同样按「任何退出路径都不丢」处理（缓冲区余量在这里落盘）。
        observe.flush()
        # 连接也必须在这里关：主循环抛异常时若漏掉，Windows 上 `cache.sqlite` 会一直被占，
        # 后续删产物目录 / 临时目录直接报「另一个程序正在使用此文件」—— 把真正的异常盖掉。
        connection.close()

    circuit_line: Optional[str] = None
    if circuit:
        # I-05：低置信条目本就不派发（不在候选集合内），不计入「未处理组」——
        # 否则熔断了也会把它们算成「被熔断耽误的组」，误导人工判断。
        untouched = {
            str(member.get("group_id"))
            for member in payload["entries"]  # type: ignore[index]
            if member.get("status") == STATUS_TODO
            and entries.conf_of(member) != "low"
        }
        circuit_line = (
            f"熔断于第 {circuit_at} 批（连续 {CIRCUIT_LIMIT} 批零译文），"
            f"未处理组数 {len(untouched)}"
        )
        messages.append(circuit_line)

    # 连接已在上面 `finally` 里关闭（异常路径也要关，见那里的注释）。
    counts["translate_failed"] = len(failed_uids)
    # T11：真实请求数（含补发 / 重出 / 冒烟 / 重试），与「待发组数」分开报。
    counts["requests"] = observe.count

    _save(force=True)  # 末尾强写：`_save()` 的节流不能把最终状态留在内存里
    _write_stats(out_dir, counts)
    # D29：**无条件**调用 —— 本次没失败就传空 rows，等于清掉上一轮遗留的 translate 行
    #（「失败后重试成功也不清旧行」正是 D29 要修的缺陷之一）。
    _write_stage_rejects(out_dir / "rejects.json", rejects)
    # T10：直接用内存里的 `payload`（就是上面 `_save()` 刚写出去的那一份），不再
    # `entries.load()` 一遍 —— 真图 163 MB / 20,561 条，末尾多解析一次纯属白烧。
    # 两段清单是 payload 的纯函数（见 `_report_sections` 文档），读写同一份数据即可。
    _write_report(out_dir, payload, circuit_line)
    manifest = _read_manifest(out_dir)
    if manifest:
        # T10：本轮改过 `entries.json`（status / translation），凭据里的失效条件必须按
        # **当前**产物重签，否则下一轮必因「stat 已变」判失效、复用永远不命中。
        # 只重签失效条件，闸门结论与三哈希沿用 manifest 里已有的值（不重判）。
        manifest["gate_stamp"] = check.refresh_gate_stamp(out_dir, manifest)
        # T06：`stage` 由阶段链派生。真产出 = 本轮确实译出了条目；一条都没译出来
        #（全缓存命中 / 全失败）不推进阶段链，但仍照常记 `attempts`。
        scan.record_stage(
            manifest, STAGE_TRANSLATED, produced=counts["translated"] > 0
        )
        scan.write_manifest(out_dir / "manifest.json", manifest)

    # D35 补漏：跳过必须可见（不许静默）。
    if skips.get("component_pages"):
        messages.append(
            f"成书组件页跳过行数判据 {skips['component_pages']} 条"
            "（渲染文本需解析组件，见 P1③）"
        )

    # P1-4：退化批只在**真发生过**时说出来。它是「模型这一批没吃完」的观测值，
    # 不是错误：`_repair_missing` 已经把缺的组补回来了，交付质量不受影响。连续出现
    # 才说明 `max_groups_per_batch` 可以再调小（当前上限一并报出来，方便直接改配置）。
    if degraded_batches:
        limit_text = str(max_groups) if max_groups > 0 else "不限"
        messages.append(
            f"退化批 {degraded_batches}（返回组数 < 请求一半），当前上限 {limit_text}"
        )

    messages.append(
        f"translate：组 {counts['groups']} / 请求 {counts['requests']}"
        f"（待发组 {counts['requested_groups']}） / "
        f"缓存命中 {counts['cache_hit_groups']} / 译文 {counts['translated']} / "
        f"失败 {counts['translate_failed']}"
    )
    return {
        "ok": counts["translate_failed"] == 0 and not circuit,
        "out_dir": str(out_dir),
        "counts": counts,
        "messages": messages,
    }


# --------------------------------------------------------------------------
# 自测（纯函数层；端到端见 tests/test_translate.py）
# --------------------------------------------------------------------------

_CASES: List = []


def _case(fn):
    _CASES.append(fn)
    return fn


def _face_group(size: int = 4) -> List[dict]:
    """`face` 组夹具：同一 `group_id`、4 个槽、`translation` 均为 `None`。"""
    group: List[dict] = []
    for slot in range(size):
        group.append(
            {
                "uid": f"uid{slot:013d}",
                "group_id": "g" * 16,
                "slot": slot,
                "source_file": "region/r.0.0.mca",
                "field_path": f"front_text.messages[{slot}]",
                "loc": {"type": "nbt_path", "carrier": "sign"},
                "original": f"line{slot}",
                "parts": [f"line{slot}"],
                "translation": None,
                "status": "translated",
                "why": None,
            }
        )
    return group


def _items(group: Sequence[Mapping[str, object]], texts: Sequence[Optional[str]]) -> List[dict]:
    return [{"uid": entry["uid"], "translation": [text]} for entry, text in zip(group, texts)]


def _row(uid: str, group_id: str, slot: int, text: str, width: str = "none") -> dict:
    return {
        "uid": uid,
        "group_id": group_id,
        "slot": slot,
        "source_file": "data/x/function/a.mcfunction",
        "field_path": f"line[{slot}]",
        "loc": {"type": "line_key", "carrier": "mcfunction"},
        "original": text,
        "parts": [text],
        "translation": None,
        "hints": {"segments": 1, "width": width, "terms": [], "context": ""},
        "status": "todo",
        "why": None,
    }


def _cfg(**overrides: object) -> dict:
    base = {
        "model": "qwen3.8-flash",
        "enable_thinking": False,
        "temperature": 0.2,
        "max_tokens_batch": 8192,
        "max_tokens_oversize": None,
        "batch_size": 10,
        "max_chars_per_batch": 3500,
        "timeout": [6, 45],
        "retries": 2,
        "response_format": {"type": "json_object"},
        "prompt_version": PROMPT_VERSION,
    }
    base.update(overrides)
    return base


@_case
def case_response_shape_three_items_for_four() -> None:
    """㉑ `face` 组 4 条、响应只回 3 ⇒ `ResponseShapeError`；整组失败落点四件套。"""
    group = _face_group(4)
    bad = _items(group, ["甲", "乙", "丙"])
    try:
        check_group_response(group, bad)
    except ResponseShapeError as exc:
        assert "条数" in str(exc), f"报错须点明「条数」: {exc}"
    else:
        raise AssertionError("4 条组只回 3 条必须抛 ResponseShapeError")

    row = mark_group_failure(group)
    for entry in group:
        assert entry["status"] == STATUS_FAILED, f"必须置 translate_failed: {entry['status']}"
        assert entry["why"] == WHY_SHAPE, f"why 必须是 translate:shape: {entry['why']}"
        assert entry["translation"] is None, "整组失败不得写半截译文"
    assert row["rule"] == RULE_RESP_SHAPE, f"rule 不符: {row['rule']}"
    assert row["stage"] == "translate", f"stage 不符: {row['stage']}"
    assert isinstance(row["uid"], list) and len(row["uid"]) == 4, (
        f"按组汇总的 uid 必须是长度 4 的 list: {row['uid']}"
    )
    assert row["translation"] is None, "汇总行不得携带译文"
    assert row["group_id"] == group[0]["group_id"], "group_id 必须原样带出"
    assert set(row["uid"]) == {entry["uid"] for entry in group}, "汇总 uid 集合不符"

    good = _items(group, ["甲", "乙", "丙", None])
    check_group_response(group, good)


@_case
def case_response_shape_uid_mismatch() -> None:
    """㉒ `uid` 集合不一致：多一个 / 少一个 / 重复，各一例；另判数组形状。"""
    group = _face_group(4)
    correct = _items(group, ["甲", "乙", "丙", "丁"])

    swapped = [dict(item) for item in correct]
    swapped[0]["uid"] = correct[1]["uid"]
    swapped[1]["uid"] = correct[0]["uid"]
    swapped[3]["uid"] = "f" * 16
    try:
        check_group_response(group, swapped)
    except ResponseShapeError as exc:
        assert "uid 集合" in str(exc), f"报错须点明「uid 集合」: {exc}"
        assert "多 uid" in str(exc) or "缺 uid" in str(exc), f"须说明多/缺哪一侧: {exc}"
    else:
        raise AssertionError("uid 集合不一致必须抛 ResponseShapeError")

    duplicated = [dict(item) for item in correct]
    duplicated[1]["uid"] = duplicated[0]["uid"]
    try:
        check_group_response(group, duplicated)
    except ResponseShapeError as exc:
        assert "重复" in str(exc), f"重复 uid 必须被点名: {exc}"
    else:
        raise AssertionError("重复 uid 必须抛 ResponseShapeError")

    short = [dict(item) for item in correct]
    short[2]["uid"] = "e" * 16
    try:
        check_group_response(group, short)
    except ResponseShapeError as exc:
        assert "缺 uid" in str(exc) and "多 uid" in str(exc), f"应同时报缺与多: {exc}"
    else:
        raise AssertionError("uid 既缺又多必须抛 ResponseShapeError")

    shapes = [
        [],
        [{"uid": item["uid"], "translation": ["甲", "乙"]} for item in correct],
        [{"uid": item["uid"], "translation": [1]} for item in correct],
        [{"uid": item["uid"], "translation": None} for item in correct],
        "not-a-list",
    ]
    for broken in shapes:
        try:
            check_group_response(group, broken)
        except ResponseShapeError:
            continue
        raise AssertionError(f"坏响应必须被拒: {str(broken)[:40]}")


@_case
def case_placeholder_roundtrip() -> None:
    """`%s` / `%.2f` / `§a` / `\\n` / `@e[name=x]` 混合串：挖 → 还原逐字相等。"""
    original = "§aYou took %s damage (%.2f%%) from @e[name=x]\\n"
    masked, fragments = excavate(original)
    assert masked.count("__MC_KEEP_") == len(fragments), f"token 数不符: {masked}"
    assert fragments == ["§a", "%s", "%.2f", "@e[name=x]", "\\n"], f"片段清单不符: {fragments}"
    restored = restore(masked, fragments)
    assert restored == original, f"还原后必须逐字相等: {restored!r} != {original!r}"
    assert restore_ok(masked, fragments, restored) is True, "原文往返必须判过"

    eaten = "你受到了伤害"
    assert restore_ok(eaten, fragments, restore(eaten, fragments)) is False, (
        "模型漏掉占位符必须判失败"
    )
    extra = masked + "__MC_KEEP_0__"
    assert restore_ok(extra, fragments, restore(extra, fragments)) is False, (
        "token 数与片段数不等必须判失败"
    )

    duplicated = "§aA§a"
    dup_masked, dup_fragments = excavate(duplicated)
    assert dup_fragments == ["§a", "§a"], f"重复颜色码应各自成片段: {dup_fragments}"
    assert restore_ok(dup_masked, dup_fragments, duplicated) is True, "重复片段不得误判"

    keep = "use <thing> now"
    assert excavate(keep) == (keep, []), "`<...>` 不属保护范围（禁止通用标签正则）"


@_case
def case_placeholder_json_fragment_pairing() -> None:
    """JSON 碎片按**括号配对**整块保护，块内的 `%s` / `@a` 不再单独切。"""
    original = 'Saw {"text":"Hi %s","color":"red"} then @a'
    masked, fragments = excavate(original)
    assert fragments[0] == '{"text":"Hi %s","color":"red"}', f"碎片必须整块: {fragments}"
    assert "%s" not in fragments, "块内格式符不该单独成片段（长优先）"
    assert "@a" in fragments, "块外选择器仍须保护"
    assert restore(masked, fragments) == original, "整块保护的往返必须逐字相等"

    nested = '[{"a":{"b":1}}, {"c":2}]'
    assert excavate(nested)[1] == [nested], f"嵌套结构应整体成一块: {excavate(nested)[1]}"

    newline = '{"text":"a\nb"}'
    assert excavate(newline)[1] == [], "含换行的花括号不算 JSON 碎片（不跨行吃）"


@_case
def case_batching_group_boundary() -> None:
    """`batch_size=3` 时 4 条告示牌整组单独成 `oversize` 批，绝不拆；边界另验。"""
    face = {
        "group_id": "face",
        "entries": [_row(f"f{i}", "face", i, f"line{i}") for i in range(4)],
    }
    singles = [
        {"group_id": f"s{i}", "entries": [_row(f"s{i}", f"s{i}", 0, "hello world")]}
        for i in range(3)
    ]
    batches = plan_batches([face, *singles], 3, 3500)
    holders = [batch for batch in batches if any(g["group_id"] == "face" for g in batch["groups"])]
    assert len(holders) == 1, f"告示牌 4 条只能出现在一个批次里（共 {len(batches)} 批）"
    assert len(holders[0]["groups"]) == 1, "4 条 >= batch_size 3 ⇒ 单独成批"
    assert holders[0]["oversize"] is True, "超限组必须标记 oversize"
    assert [len(g["entries"]) for g in holders[0]["groups"]] == [4], "整组不拆，仍是 4 条"

    one = {"group_id": "s0", "entries": [_row("s0", "s0", 0, "x")]}
    face5 = {"group_id": "face", "entries": [_row(f"f{i}", "face", i, "x") for i in range(4)]}
    tail = {"group_id": "s1", "entries": [_row("s1", "s1", 0, "x")]}
    planned = plan_batches([one, face5, tail], 5, 3500)
    assert [len(batch["groups"]) for batch in planned] == [2, 1], (
        f"1+4=5 恰好不超应同批: {[len(b['groups']) for b in planned]}"
    )

    long_row = {"group_id": "L", "entries": [_row("l0", "L", 0, "x" * 40)]}
    planned_chars = plan_batches([one, long_row], 10, 35)
    assert [len(batch["groups"]) for batch in planned_chars] == [1, 1], (
        "40 字符 >= max_chars 35 ⇒ 单独成批"
    )
    assert planned_chars[1]["oversize"] is True


@_case
def case_oversize_max_tokens_field() -> None:
    """`oversize` 批取 `max_tokens_oversize`；该值为 `None` 时整字段不发。"""
    rows = [_row(f"b{i}", "book", i, "page", width="book") for i in range(12)]
    group = {"group_id": "book", "entries": rows}
    batches = plan_batches([group], 10, 3500)
    assert len(batches) == 1 and batches[0]["oversize"] is True, "12 条 >= 10 ⇒ 单独 oversize 批"

    body_none = build_body(batches[0], _cfg(max_tokens_oversize=None), [])
    assert "max_tokens" not in body_none, f"max_tokens_oversize=None ⇒ 不发该字段: {sorted(body_none)}"

    body_sized = build_body(batches[0], _cfg(max_tokens_oversize=16384), [])
    assert body_sized["max_tokens"] == 16384, f"oversize 批必须用 max_tokens_oversize: {body_sized}"

    regular = {"groups": [{"group_id": "g", "entries": [_row("u0", "g", 0, "hi")]}], "oversize": False}
    assert build_body(regular, _cfg(), [])["max_tokens"] == 8192, "常规批必须用 max_tokens_batch"


@_case
def case_build_body_shape() -> None:
    """请求体：顶层 `enable_thinking`、`slots`、`hints` 数字取自 `layout.LIMITS`、无密钥。"""
    sign_rows = [_row(f"g{i}", "sign", i, f"line{i}", width="sign_line") for i in range(4)]
    for row in sign_rows:
        row["loc"] = {"type": "nbt_path", "carrier": "sign"}
        row["field_path"] = f"front_text.messages[{row['slot']}]"
    body = build_body(
        {"groups": [{"group_id": "sign", "entries": sign_rows}], "oversize": False},
        _cfg(),
        [("Gate", "大门")],
    )

    assert body["enable_thinking"] is False, "enable_thinking 必须是布尔 false"
    assert body["model"] == "qwen3.8-flash", "model 必须是配置值"
    assert "enable_thinking" not in json.dumps(body["messages"]), "不得塞进 messages"
    assert body["response_format"] == {"type": "json_object"}, "Q4 分支 ① 才带 response_format"
    assert body["temperature"] == 0.2

    user = json.loads(body["messages"][1]["content"])
    items = user["groups"][0]["items"]
    assert len(items) == 4, "face 组 4 条必须全发（含空槽）"
    assert user["groups"][0]["slots"] == 4, "face 组必须带 slots"
    hint = items[0]["hints"]
    limit, lines, enforce = layout.LIMITS["sign_line"]
    assert hint == {
        "width": "sign_line",
        "context": "",
        "limit": limit,
        "lines": lines,
        "enforce": enforce,
    }, f"hints 必须取自 layout.LIMITS: {hint}"

    none_rows = [_row("n0", "n", 0, "chat text", width="none")]
    none_body = build_body(
        {"groups": [{"group_id": "n", "entries": none_rows}], "oversize": False},
        _cfg(response_format=None),
        [],
    )
    none_group = json.loads(none_body["messages"][1]["content"])["groups"][0]
    assert none_group["items"][0]["hints"] == {"width": "none", "context": ""}, (
        f'width=none 只发 width + context: {none_group["items"][0]["hints"]}'
    )
    assert "slots" not in none_group, "非 face 组不得带 slots"
    assert "response_format" not in none_body, "Q4 分支 ② 不得发 response_format"

    text = json.dumps(body, ensure_ascii=False)
    assert "sk-" not in text, "请求体不得出现任何密钥"
    assert "Bearer" not in text, "请求体不得出现 Authorization"


@_case
def case_t03b_hints_terms_reach_body() -> None:
    """T03b（issue 4 的尾巴）：`hints.terms` 必须真的进请求体。

    `entry.hints.terms` 一直存在（schema 里就有、`entries.validate_schema` 也在校验），
    但 `_hints_of()` 只发 `width/context/limit/lines/enforce` ⇒ 「本图专名」对模型不可见，
    这是人名一字未译（issue 14）的直接原因之一。

    三条断言：① 有 terms ⇒ payload 里出现该词条；② 无 terms ⇒ payload 逐字节不变
    （不得凭空多一个空数组，否则既有多组缓存键/请求体对不上）；③ 走的是 `build_body`
    的公开路径，不是内部函数 —— 这段代码是模型唯一能看见的地方。
    """
    rows = [
        _row("u0", "g", 0, "Guard Distractor is here", width="none"),
        _row("u1", "g", 1, "Talk to the Shopkeeper", width="none"),
    ]
    rows[0]["hints"] = {"segments": 1, "width": "none", "terms": ["Guard Distractor"], "context": ""}
    rows[1]["hints"] = {"segments": 1, "width": "none", "terms": [], "context": ""}
    body = build_body(
        {"groups": [{"group_id": "g", "entries": rows}], "oversize": False},
        _cfg(),
        [],
    )
    items = json.loads(body["messages"][1]["content"])["groups"][0]["items"]
    first = next(item for item in items if item["uid"] == "u0")
    second = next(item for item in items if item["uid"] == "u1")
    assert first["hints"].get("terms") == ["Guard Distractor"], (
        f"hints.terms 必须进请求体: {first['hints']}"
    )
    assert "terms" not in second["hints"], (
        f"terms 为空时不得凭空发一个空数组（既有请求体必须逐字节不变）: {second['hints']}"
    )
    # 请求体里真的能搜到该词条（不是只改了中间对象）
    raw = json.dumps(body, ensure_ascii=False)
    assert "Guard Distractor" in raw, "术语必须出现在序列化后的请求体里"
    # `hints` 的既有四个键一个不少（schema 不动）
    assert set(first["hints"]) == {"width", "context", "terms"}, first["hints"]
    # `cache_key` 字段集不动：同一组两次算键必须一致（terms 不参与缓存键）
    key_args = ("v1", "m", "h")
    assert entries.group_cache_key(rows, *key_args) == entries.group_cache_key(
        [dict(row, hints=dict(row["hints"])) for row in rows], *key_args
    ), "hints.terms 不得影响 cache_key"
    without_terms = [
        dict(row, hints=dict(row["hints"], terms=[])) for row in rows
    ]
    assert entries.group_cache_key(without_terms, *key_args) == entries.group_cache_key(
        rows, *key_args
    ), "cache_key 不得把 hints.terms 算进去（否则一改术语就 100% 缓存失效）"


@_case
def case_prompt_v3_rules() -> None:
    """T03c（施工单 §G2）：`PROMPT_VERSION` 升 v3，规则 5/6 按 B1 改写、新增 13/14。

    **函数名保留 v3 历史名**（测试登记表按名引用）；断言已随 I-03 升到 v4、随 I-02 升到 v5。
    v4：I-03 没有改提示词正文，改的是请求体形态（组件字面量只下发内层文本），而缓存键
    只含 `parts`（未变）⇒ 必须靠版本号让旧译文整体失效。
    v5：I-02 把规则 12 从「每个非空槽只译自己那段」改成「整面重新断行」——旧译文正是那条
    规则逼出来的半句直译，不 bump 就会原样复用。

    验收三关键句：「音译」（规则 6 纯专名按读音翻译）、「方括号」（规则 13 说话人
    前缀 / 规则 5 方括号 UI 必须译）、「必须译」（规则 5，R42）。
    提示词正文不进 `cache_key` 哈希，版本号漏 bump 会静默复用旧译文 —— 所以版本
    断言与关键句断言必须在同一处守住。
    """
    assert PROMPT_VERSION == "v5", f"prompt_version 必须是 v5，实际 {PROMPT_VERSION!r}"

    prompt = SYSTEM_PROMPT
    # 三处关键句（施工单 T03c 验收原文）
    assert "音译" in prompt, "规则 6 必须写明纯专名按读音音译"
    assert "方括号" in prompt, "规则 5/13 必须覆盖方括号 UI / 说话人前缀"
    assert "必须译" in prompt, "规则 5 必须写明玩家名/称谓/方括号 UI 必须译（R42）"
    # B1 定案的代表性例子在 prompt 里（称谓意译 + 纯专名音译 + 保留英文各一）
    assert "Scientist→科学家" in prompt, "称谓意译的例子必须在场"
    assert "Magnus→马格努斯" in prompt, "纯专名音译的例子必须在场"
    assert "Iskerside" in prompt, "缩写/虚构专名保留英文的例子必须在场"
    # 新增规则 13 / 14 接在 12 之后；15（T04）必须是最后一条
    assert "13. [XXX] 说话人前缀" in prompt, "规则 13（说话人前缀先解析再译）必须在场"
    assert "14. 同一个 group 内同一英文词只能有一种译法" in prompt, "规则 14（组内一词一译）必须在场"
    assert prompt.index("12. 同一 slots 组") < prompt.index("13. [XXX]") < prompt.index(
        "14. 同一个 group"
    ), "规则 12/13/14 必须按序排列"
    tail = prompt.split("15. face_text", 1)[1]
    assert "丢（R11）" in tail and tail.rstrip().endswith("（R11）。"), (
        f"规则 15 必须是 SYSTEM_PROMPT 的最后一条: {tail[-40:]!r}"
    )
    # I-02（v5）：规则 12 的三条硬约束必须在场 —— 限制「非空槽数不变 / 连续填 / 断点可移」，
    # 而不是旧版那句「不得把一个非空槽的译文整体搬到另一个非空槽」（正是它逼出半句直译）。
    assert "译文占用的槽数必须等于原文非空槽数" in prompt, "规则 12 必须钉住非空槽数不变"
    assert "从原文第一个有字的槽起连续填" in prompt, "规则 12 必须钉住连续填"
    assert "挪空的原非空槽返回 null" in prompt, "规则 12 必须写明挪空的槽返回 null（V1 不认空串）"
    assert "line_budget.limit_px" in prompt, "规则 12 必须引用请求体里的断行预算"
    assert "不得把一个非空槽的译文整体搬到另一个非空槽" not in prompt, (
        "v5 已废除旧规则 12 的那句（它把整面重排全禁掉，I-02 的根因）"
    )


@_case
def case_t04_face_text_in_request_body() -> None:
    """T04（issue 15 / R49）：face 组请求体带 `face_text`；非 face 组不发、单槽面不变形。

    形状取真图 `group 779765c0815c1a5e`（4 槽 `["","SHOOTING","RANGE(S)",""]`）：
    `face_text` 与 `items` 一一对应、`slots` 仍 4、条数不增不减。规则 12/15 负责
    引导模型把两槽组合成「射击场」，本用例钉的是**请求体形状**（组合语义验证不跑
    真 translate，见施工单铁律 ①）。`face_text` 只进请求体：不进 entries / hints
    schema（hints 断言不变）、不进 `cache_key`（本函数根本不读 entries 字段）。
    """
    face_texts = ["", "SHOOTING", "RANGE(S)", ""]

    def face_row(index: int) -> dict:
        row = _row(f"f{index}", "face-g", index, face_texts[index], width="sign")
        row["loc"] = {"type": "nbt_path", "carrier": "sign"}
        row["field_path"] = f"block_entities[0].front_text.messages[{index}]"
        return row

    face_group = {"group_id": "face-g", "entries": [face_row(i) for i in range(4)]}
    body = build_body(
        {"groups": [face_group], "oversize": False}, _cfg(), []
    )
    user = json.loads(body["messages"][1]["content"])
    group = user["groups"][0]
    assert group["slots"] == 4, f"该面 slots 仍为 4: {group.get('slots')}"
    assert len(group["items"]) == 4, f"该面 items 仍为 4 条: {len(group['items'])}"
    assert group["face_text"] == face_texts, (
        f"face_text 必须按槽序原样进请求体: {group.get('face_text')!r}"
    )
    assert "SHOOTING" in body["messages"][1]["content"], "整面原文必须真的发出去"
    # I-02（v5）：face 组带断行预算 —— 数值必须与 `layout.LIMITS["sign_line"]` 逐字一致
    # （提示词里不另写 88；槽位断行是版面级约束，`hints.limit` 管不到）。
    assert group["line_budget"] == {"limit_px": 88, "lines": 1}, (
        f"face 组必须带 line_budget（88px / 1 行）: {group.get('line_budget')!r}"
    )
    # hints 形状不被波及（`{"width","context",...}` 既有键集不变）
    assert set(group["items"][1]["hints"]) >= {"width", "context"}, "hints 键集不得被 face_text 波及"

    # 反例 ①：非 face 组（空面）不发 face_text —— 既有请求体逐字节不变
    line_group = {
        "group_id": "line-g",
        "entries": [_row(f"l{i}", "line-g", i, f"text{i}") for i in range(2)],
    }
    body = build_body({"groups": [line_group], "oversize": False}, _cfg(), [])
    user = json.loads(body["messages"][1]["content"])
    assert "face_text" not in user["groups"][0], "非 face 组不得带 face_text"
    assert "line_budget" not in user["groups"][0], "非 face 组也不得带 line_budget"
    assert "slots" not in user["groups"][0], "非 face 组也不得带 slots（既有行为）"

    # 反例 ②：单槽 face 组行为不变 —— slots=1、face_text 长度 1
    single = {"group_id": "single-g", "entries": [face_row(0)]}
    single["entries"][0]["field_path"] = "block_entities[0].front_text.messages[0]"
    body = build_body({"groups": [single], "oversize": False}, _cfg(), [])
    user = json.loads(body["messages"][1]["content"])
    group = user["groups"][0]
    assert group["slots"] == 1 and group["face_text"] == [""], (
        f"单槽 face 组必须 slots=1 / face_text 单元素: {group}"
    )


@_case
def case_system_prompt_byte_stable() -> None:
    """同一 `glossary_hash` 两次 `build_body` 的 system content 逐字节相等；空表等于本身。"""
    batch = {"groups": [{"group_id": "g", "entries": [_row("u0", "g", 0, "hello")]}], "oversize": False}
    rows = [("Gate", "大门"), ("Altar", "祭坛")]

    first = build_body(batch, _cfg(), rows)["messages"][0]["content"]
    second = build_body(batch, _cfg(), list(rows))["messages"][0]["content"]
    assert first == second, "同参数两次构造必须逐字节相等"
    assert first.startswith(SYSTEM_PROMPT), "system content 必须以 SYSTEM_PROMPT 开头"
    assert first[len(SYSTEM_PROMPT) :].startswith("\n\n术语表"), "术语段必须追加在末尾"
    assert "Gate → 大门\n" in first and "Altar → 祭坛\n" in first

    empty = build_body(batch, _cfg(), [])["messages"][0]["content"]
    assert empty == SYSTEM_PROMPT, "术语表为空 ⇒ 就是 SYSTEM_PROMPT 本身（不加空段）"
    assert glossary_block([]) == "", "空表不得产出任何字符"


@_case
def case_response_fence_branch() -> None:
    """Q4 分支 ② 的围栏剥离与「首个完整 `{…}`」；坏输入 ⇒ `ResponseShapeError`。"""
    payload = '{"groups":[{"group_id":"g","items":[{"uid":"u","parts":["你好"]}]}]}'
    assert parse_content(payload, True)["groups"][0]["group_id"] == "g"

    assert parse_content("```json\n" + payload + "\n```", False)["groups"], "必须剥掉整行围栏"
    assert parse_content("```\n" + payload + "\n```", False)["groups"], "无语言标注的围栏也要剥"

    chatty = "好的，结果如下：\n" + payload + "\n请查收。"
    assert parse_content(chatty, False)["groups"], "必须取首个完整 {…}，忽略前后文"

    nested = 'prefix {"groups":[{"group_id":"g","items":[{"uid":"u","parts":["{x}"]}]}]} suffix'
    assert parse_content(nested, False)["groups"][0]["group_id"] == "g", (
        "字符串内花括号不得打断配对"
    )

    for broken in ("", "no json", '{"groups": 1}', '{"groups": []', "[]"):
        try:
            parse_content(broken, False)
        except ResponseShapeError:
            continue
        raise AssertionError(f"坏输入必须抛 ResponseShapeError: {broken!r}")


@_case
def case_retry_only_429_5xx() -> None:
    """假 transport 抛 429 → 500 → 成功 ⇒ 3 次调用；400 / 网络异常 ⇒ 1 次不重试。"""
    original = globals()["_sleep"]
    globals()["_sleep"] = lambda seconds: None  # noqa: E731 - 用例替换，绝不真睡
    try:
        calls: List[int] = []
        script = [HttpStatusError(429), HttpStatusError(500)]

        def flaky(body: dict, timeout: float) -> dict:
            calls.append(1)
            if script:
                raise script.pop(0)
            return {"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]}

        response = _send(flaky, {"a": 1}, 45.0, 2)
        assert len(calls) == 3, f"429→500→成功应共 3 次调用，实际 {len(calls)}"
        assert response["choices"][0]["finish_reason"] == "stop"

        fatal_calls: List[int] = []

        def fatal(body: dict, timeout: float) -> dict:
            fatal_calls.append(1)
            raise HttpStatusError(400)

        try:
            _send(fatal, {"a": 1}, 45.0, 2)
        except HttpStatusError as exc:
            assert exc.status == 400
        else:
            raise AssertionError("400 必须直接失败")
        assert len(fatal_calls) == 1, f"4xx 不重试，实际调用 {len(fatal_calls)} 次"

        network_calls: List[int] = []

        def broken(body: dict, timeout: float) -> dict:
            network_calls.append(1)
            raise OSError("connection reset")

        try:
            _send(broken, {"a": 1}, 45.0, 2)
        except OSError:
            pass
        else:
            raise AssertionError("网络异常必须直接失败")
        assert len(network_calls) == 1, "网络异常不重试"
    finally:
        globals()["_sleep"] = original


@_case
def case_cache_key_uses_entries_module() -> None:
    """缓存键**只调** `entries.group_cache_key`；`hints.width` 不同即不同键（D10）。"""
    import tempfile  # noqa: PLC0415 - 只有本用例需要

    rows = [_row(f"u{i}", "g", i, f"text{i}", width="sign_line") for i in range(3)]
    direct = entries.group_cache_key(rows, PROMPT_VERSION, "m", "h")
    assert _cache_key_of(rows, PROMPT_VERSION, "m", "h") == direct, "必须与 entries 的实现一致"

    other_width = [dict(row, hints=dict(row["hints"], width="book")) for row in rows]
    assert _cache_key_of(other_width, PROMPT_VERSION, "m", "h") != direct, (
        "width 不同不得共命中（4.7）"
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        connection = _open_cache(pathlib.Path(tmpdir) / CACHE_FILE)
        try:
            landed = {str(row["uid"]): f"译文{i}" for i, row in enumerate(rows)}
            _cache_store(connection, direct, "g", landed, _cfg(), "h")
            assert _cache_lookup(connection, direct, rows) == landed, "整组命中必须按 uid 还原"
            assert _cache_lookup(connection, direct, rows[:2]) is None, "uid 集合不符视为未命中"
            assert _cache_lookup(connection, "nope", rows) is None, "未知键必须未命中"
        finally:
            connection.close()


def _d34_face(texts: Sequence[str], group_id: str) -> List[dict]:
    """D34 夹具：一个 4 槽 `face` 组，`status=todo` / `translation=None` / 空槽标 `face:empty-slot`。"""
    group: List[dict] = []
    for slot, text in enumerate(texts):
        group.append(
            {
                "uid": f"{group_id}{slot:02d}",
                "group_id": group_id,
                "slot": slot,
                "source_file": "region/r.0.0.mca",
                "field_path": f"back_text.messages[{slot}]",
                "loc": {"type": "nbt_path", "carrier": "sign"},
                "original": text,
                "parts": [text],
                "translation": None,
                "status": "todo",
                "why": "face:empty-slot" if not text else None,
            }
        )
    return group


@_case
def case_d34_all_empty_face_group_excluded() -> None:
    """D34 #1：整组 4 槽全空的 `face` 组不进 `_select_groups()`，过滤粒度是整组。"""
    empty = _d34_face(["", "", "", ""], "e" * 16)
    with_text = _d34_face(["Welcome to", "the gate", "", ""], "f" * 16)
    payload = {"entries": empty + with_text}
    groups = _select_groups(payload, None)
    ids = {str(group["group_id"]) for group in groups}
    assert "e" * 16 not in ids, f"整组全空的 face 组必须被整组剔除: {ids}"
    assert "f" * 16 in ids, "组内至少一条有原文 ⇒ 该组必须保留"
    assert len(groups) == 1, f"只应剩 1 个有效组: {len(groups)}"


@_case
def case_d34_mixed_face_group_kept_whole() -> None:
    """D34 #2：混合 face 组（1 有字 + 3 空）整组进结果、4 条全在、空槽不剔、组不拆批。"""
    mixed = _d34_face(["Only one line", "", "", ""], "a" * 16)
    payload = {"entries": list(mixed)}
    groups = _select_groups(payload, None)
    assert len(groups) == 1, f"混合组必须整组保留为 1 组: {len(groups)}"
    group = groups[0]
    assert len(group["entries"]) == 4, f"4 条必须全在（含 3 个空槽）: {len(group['entries'])}"
    assert [int(entry["slot"]) for entry in group["entries"]] == [0, 1, 2, 3], (
        "组内按 slot 升序、不拆、不剔除空槽"
    )
    blanks = [entry for entry in group["entries"] if not str(entry.get("original") or "")]
    assert len(blanks) == 3, f"3 个空槽必须随整组保留（长译文分布，4.3 D11）: {len(blanks)}"
    planned = plan_batches(groups, 10, 3500)
    assert len(planned) == 1 and len(planned[0]["groups"]) == 1, "整组不得拆批"


@_case
def case_d34_only_hits_empty_group_reports_no_text() -> None:
    """D34 #3：`--only` 命中整组全空的组时明确回报「无可译文本」，不静默空跑。"""
    empty = _d34_face(["", "", "", ""], "b" * 16)
    payload = {"entries": list(empty)}
    only = [str(empty[0]["uid"])]
    # 组扩展：命中 1 个 uid ⇒ 候选是整组 4 条；整组全空 ⇒ 过滤后为空、不发请求。
    assert _select_groups(payload, only) == [], "全空组过滤后必须为空（不发请求）"
    hint = _no_text_hint(payload, only)
    assert hint and NO_TRANSLATABLE_TEXT in hint, f"必须明确回报无可译文本: {hint}"
    # 对照：没命中任何 todo 条目 ⇒ 不报「无可译文本」（走 --only 未命中分支）。
    assert _no_text_hint(payload, ["nonexistent-uid"]) is None, "未命中时不该报无可译文本"
    # 对照：命中的组有原文 ⇒ 正常派发、不报「无可译文本」。
    with_text = _d34_face(["Welcome to", "", "", ""], "c" * 16)
    assert _no_text_hint({"entries": with_text}, [str(with_text[0]["uid"])]) is None


@_case
def case_d34_prebatch_is_13_after_filter() -> None:
    """D34：修复后真图预切批 = 13 批（`MEASURED`，合成夹具复现，不必读真图产物）。

    与 `translate.plan_batches` 实算同形：67 个单条有原文组 + 20 个混合组
    （1 有字 + 1 空槽，空槽随组保留）+ 8 个两非空组 = 95 有效组 / 123 条
    （103 有原文 + 20 混合空槽），另 518 个整组全空 face 组。过滤后按
    `batch_size=10` / `max_chars=3500` 切出 13 批、0 oversize。
    """
    rows: List[dict] = []
    for i in range(67):
        rows.append(_row(f"s{i:03d}", f"S{i:013d}", 0, f"line {i}"))
    for i in range(20):
        gid = f"M{i:015d}"
        rows.append(_row(f"m{i:03d}a", gid, 0, f"pair {i}"))
        rows.append(_row(f"m{i:03d}b", gid, 1, ""))
    for i in range(8):
        gid = f"P{i:015d}"
        rows.append(_row(f"p{i:03d}a", gid, 0, f"left {i}"))
        rows.append(_row(f"p{i:03d}b", gid, 1, f"right {i}"))
    for i in range(518):
        rows.extend(_d34_face(["", "", "", ""], f"E{i:015d}"))

    groups = _select_groups({"entries": rows}, None)
    assert len(groups) == 95, f"过滤后应剩 95 组: {len(groups)}"
    total = sum(len(group["entries"]) for group in groups)
    assert total == 123, f"过滤后应有 123 条: {total}"
    nonempty = sum(
        1 for group in groups for entry in group["entries"] if str(entry.get("original") or "")
    )
    assert nonempty == 103, f"有原文条目应为 103: {nonempty}"
    assert total - nonempty == 20, f"混合组空槽应为 20: {total - nonempty}"
    planned = plan_batches(groups, 10, 3500)
    assert len(planned) == 13, f"预切批应为 13 批: {len(planned)}"
    assert not any(batch["oversize"] for batch in planned), "不应有 oversize 批"


@_case
def case_b1_low_conf_not_dispatched() -> None:
    """B1-2：`conf == "low"` 不得进候选组（不派发、不花钱、不写回）。

    `_candidate_groups()` 是 `_select_groups()` 与 `_no_text_hint()` 的唯一候选来源，
    在此处排掉即三处口径同源（I8）。缺 `conf` 的条目一律当 `high` 照常派发。
    """
    low = _row("l" * 16, "g" * 16, 0, "Some English line")
    low["conf"] = "low"
    high = _row("h" * 16, "k" * 16, 0, "Another English line")
    groups = _select_groups({"entries": [low, high]}, None)
    ids = {str(group["group_id"]) for group in groups}
    assert "g" * 16 not in ids, f"低置信条目不得进候选组: {ids}"
    assert "k" * 16 in ids, "未标 conf 的条目必须照常派发（缺省 high）"

    # 同组混合：组粒度派发，但低置信那条不进请求体（保持 todo，留给人工）
    mixed_high = _row("a" * 16, "m" * 16, 0, "left line")
    mixed_low = _row("b" * 16, "m" * 16, 1, "right line")
    mixed_low["conf"] = "low"
    mixed = _select_groups({"entries": [mixed_high, mixed_low]}, None)
    assert len(mixed) == 1, f"同组仍有高置信条目 ⇒ 该组必须派发: {mixed}"
    uids = {str(entry["uid"]) for entry in mixed[0]["entries"]}
    assert uids == {"a" * 16}, f"低置信那条不得进请求体: {uids}"

    # `--only` 命中一条低置信条目 ⇒ 既不派发也不报「无可译文本」（它不属于候选）
    only = [str(low["uid"])]
    assert _select_groups({"entries": [low, high]}, only) == [], "低置信条目 --only 也不得派发"

    # 显式 high 与缺省等价
    explicit = _row("c" * 16, "n" * 16, 0, "explicit high line")
    explicit["conf"] = "high"
    assert len(_select_groups({"entries": [explicit]}, None)) == 1, "显式 high 必须派发"


@_case
def case_d47_max_tokens_follows_config() -> None:
    """`build_body()` 发出的 `max_tokens` 必须**等于配置值**（两档各一条）。

    存在的理由：`max_tokens` 是唯一「改了配置却不生效也看不出来」的字段 —— 它不发出去
    时模型按端点默认上限生成，跑得通、结果也像样，只是会在长批上悄悄 `length` 截断。
    `batch_size` / `timeout` 写错会立刻报错或超时，这个不会。所以钉死：
    常规批取 `max_tokens_batch`、oversize 批取 `max_tokens_oversize`，且**与
    `config.default.json` 的出厂值一致**（防止「只改配置文件、没接进请求体」）。
    """
    default = config._default_config_data()  # noqa: SLF001 - 自测需要出厂值本体
    base = {
        "model": "m",
        "enable_thinking": False,
        "temperature": 0.2,
        "max_tokens_batch": default["max_tokens_batch"],
        "max_tokens_oversize": default["max_tokens_oversize"],
        "response_format": None,
    }
    group = _select_groups({"entries": [_row("a" * 16, "g" * 16, 0, "One line")]}, None)[0]
    normal = build_body({"groups": [group], "oversize": False}, base, [])
    over = build_body({"groups": [group], "oversize": True}, base, [])
    assert normal["max_tokens"] == default["max_tokens_batch"], (
        f"常规批 max_tokens 必须等于 max_tokens_batch="
        f"{default['max_tokens_batch']}，实际 {normal.get('max_tokens')!r}"
    )
    assert over["max_tokens"] == default["max_tokens_oversize"], (
        f"超限批 max_tokens 必须等于 max_tokens_oversize="
        f"{default['max_tokens_oversize']}，实际 {over.get('max_tokens')!r}"
    )
    # 配置改了必须跟着改（不是把常量写死进 body）
    bumped = dict(base, max_tokens_batch=111, max_tokens_oversize=222)
    assert build_body({"groups": [group], "oversize": False}, bumped, [])["max_tokens"] == 111
    assert build_body({"groups": [group], "oversize": True}, bumped, [])["max_tokens"] == 222


@_case
def case_i03_component_literal_projection() -> None:
    """I-03：整条组件字面量只下发内层文本，回包按原字节位置回填（骨架逐字节不变）。

    真图 10 条 `["",{"text":"Fishing Net","italic":false}]` 就是被这条坑的：
    `excavate()` 把整条当 JSON 碎片保护起来 ⇒ `parts` 里一个可译片段都不剩 ⇒
    模型只能原样抄回 ⇒ V4/V5 拒收。
    """
    original = '["",{"text":"Fishing Net","italic":false}]'
    entry = _row("a" * 16, "g" * 16, 0, original, width="name")
    assert _masked_of(entry)[0] == "__MC_KEEP_0__", (
        "旧路径：整条被当成一个 JSON 碎片保护起来（这就是被坑的原因）"
    )

    projected, fragments = _request_text_of(entry)
    assert projected == "Fishing Net", f"请求侧必须只发内层文本: {projected!r}"
    assert fragments == [], f"内层纯文本不该有保护片段: {fragments}"

    group = {"group_id": "g" * 16, "entries": [entry]}
    restored, why, problem = _restore_group(group, [{"uid": "a" * 16, "translation": ["渔网"]}])
    assert why == "" and problem == "", f"回填必须通过: {why} {problem}"
    assert restored["a" * 16] == '["",{"text":"渔网","italic":false}]', (
        f"骨架必须逐字节不变，只换内层: {restored['a' * 16]!r}"
    )
    assert cmdkit.is_component_literal(restored["a" * 16]), "回填结果必须仍是可解析组件"
    # 宽度自检量内层（量 JSON 源码是假溢出）
    assert _measured_text(restored["a" * 16]) == "渔网", "宽度必须量内层文本"


@_case
def case_i03_projection_falls_back() -> None:
    """I-03 的四种退回：多 text 节点 / 含 `translate` / 非双引号串 / 普通文本。

    退回时 `parts` 必须与旧路径**逐字节相同**（不改变既有请求体）。
    """
    cases = [
        '{"text":"A","extra":[{"text":"B"}]}',
        '{"translate":"book.iskerside.rules.madeby"}',
        '{text:Plain SNBT}',
        '[WARNING] plain text',
        'Fishing Net',
    ]
    for original in cases:
        entry = _row("b" * 16, "g" * 16, 0, original)
        assert _request_text_of(entry) == _masked_of(entry), (
            f"不可投影时必须退回旧路径: {original!r}"
        )
    # 原文是普通纯文本 ⇒ `_restore_group` 不做 splice（译文原样落地）
    plain = _row("c" * 16, "g" * 16, 0, "Fishing Net")
    restored, why, _problem = _restore_group(
        {"group_id": "g" * 16, "entries": [plain]}, [{"uid": "c" * 16, "translation": ["渔网"]}]
    )
    assert why == "" and restored["c" * 16] == "渔网", f"纯文本必须原样落地: {restored}"


@_case
def case_i14_salvage_partial_group() -> None:
    """I-14：组内缺一条 ⇒ 缺的那条落 `translate:shape`，其余按**请求顺序**救回。

    现场：`Farmer Jones:` 那组 6 条只回 5 条，整组被判死 ⇒ 5 条好译文永久英文。
    """
    group = _face_group(4)
    items = _items(group[:3], ["甲", "乙", "丙"])  # 少第 4 条
    try:
        check_group_response(group, items)
    except ResponseShapeError as exc:
        assert "条数" in str(exc), f"报错须点明「条数」: {exc}"
    else:
        raise AssertionError("缺一条必须抛 ResponseShapeError")

    subset_entries, subset_items, dropped = salvage_group_response(group, items)
    assert [entry["uid"] for entry in subset_entries] == [e["uid"] for e in group[:3]], (
        "救回的条目必须按请求顺序"
    )
    assert [item["uid"] for item in subset_items] == [e["uid"] for e in group[:3]], (
        "items 必须与 entries 逐位同构（否则 `_restore_group` 会把缺槽当刻意清空）"
    )
    assert dropped == [group[3]["uid"]], f"缺的那条必须点名: {dropped}"
    # 同构校验：子集能直接喂给 `_restore_group`
    restored, why, problem = _restore_group(
        {"group_id": "g" * 16, "entries": subset_entries}, subset_items
    )
    assert why == "" and problem == "", f"子集必须可直接还原: {why} {problem}"
    assert restored[group[0]["uid"]] == "甲", f"译错位了: {restored}"


@_case
def case_i14_salvage_duplicate_and_all_bad() -> None:
    """I-14 两个边界：重复 uid 一律不收（不猜）；全坏 ⇒ 空子集走原路整组失败。"""
    group = _face_group(3)
    duplicated = _items(group, ["甲", "乙", "丙"])
    duplicated[1]["uid"] = duplicated[0]["uid"]  # 第一条 uid 出现两次
    subset_entries, subset_items, dropped = salvage_group_response(group, duplicated)
    assert [entry["uid"] for entry in subset_entries] == [group[2]["uid"]], (
        f"重复 uid 的两条都不能收: {[e['uid'] for e in subset_entries]}"
    )
    assert dropped == [group[0]["uid"], group[1]["uid"]], f"丢的必须按请求顺序: {dropped}"

    garbage = [{"uid": "zzz"}, "not-a-mapping", {"uid": group[0]["uid"], "translation": "x"}]
    subset_entries, subset_items, dropped = salvage_group_response(group, garbage)
    assert subset_entries == [] and subset_items == [], "全坏必须救不回任何一条"
    assert dropped == [entry["uid"] for entry in group], f"全坏时三条都算缺: {dropped}"


@_case
def case_i06_orig_cache_skips_request() -> None:
    """I-06：同原文两条在不同组 ⇒ 第二组不再发请求（原文表整组命中）。

    判据落在「`_select_groups()` 是否还看得见它」—— 那正是「要不要发请求」的唯一开关，
    比数 transport 调用更靠上游，也不依赖夹具起世界。
    """
    import tempfile  # noqa: PLC0415 - 只有本用例需要

    connection = _open_cache(pathlib.Path(tempfile.mkdtemp()) / CACHE_FILE)
    cfg = _cfg()
    # 第一组：正常落盘 + 记原文表（模拟上一轮已经翻过）
    first = [_row("u1", "g" * 16, 0, "Welcome to the gate", "sign")]
    first[0]["status"] = STATUS_TRANSLATED
    first[0]["translation"] = ["欢迎来到大门"]
    _orig_store(connection, first, {"u1": "欢迎来到大门"}, cfg, "h" * 12)

    # 第二组：**同原文同宽度档**但组 id 不同 ⇒ 组级缓存键不同，只有原文表能救它
    second = [_row("u2", "h" * 16, 0, "Welcome to the gate", "sign")]
    payload = {"entries": list(first) + second}
    assert _select_groups(payload, None) != [], "夹具前提：未预填时这组必须待发"
    filled, groups = _fill_from_orig(payload, connection, cfg, "h" * 12)
    assert (filled, groups) == (1, 1), f"应填 1 条 1 组，实际 {filled}/{groups}"
    assert second[0]["status"] == STATUS_TRANSLATED, second[0]["status"]
    assert second[0]["translation"] == ["欢迎来到大门"], second[0]["translation"]
    assert _select_groups(payload, None) == [], "整组已填满 ⇒ 不得再进待发集合（不发请求）"

    # 术语表变了 ⇒ 旧译文不认（否则 V4 会拒收，白跑一轮）
    stale = [_row("u3", "i" * 16, 0, "Welcome to the gate", "sign")]
    filled, groups = _fill_from_orig({"entries": stale}, connection, cfg, "h" * 12 + "x")
    assert (filled, groups) == (0, 0), "glossary_hash 不符必须不命中"
    assert stale[0]["status"] == STATUS_TODO

    # 宽度档变了 ⇒ 不认（同一串放在书页与告示牌，行宽预算不同）
    narrow = [_row("u4", "j" * 16, 0, "Welcome to the gate", "book")]
    filled, _groups = _fill_from_orig({"entries": narrow}, connection, cfg, "h" * 12)
    assert filled == 0, "位宽档不同的同原文不得复用"

    # 半组命中（告示牌 2 行只命中 1 行）⇒ 整组不填，交给模型（否则半组进请求会破 I-02）
    half = _d34_face(["Welcome to the gate", "Second line", "", ""], "k" * 16)
    filled, groups = _fill_from_orig({"entries": half}, connection, cfg, "h" * 12)
    assert (filled, groups) == (0, 0), "半组命中必须整组不填"
    assert all(row["status"] == STATUS_TODO for row in half)


@_case
def case_i06_orig_store_skips_empty_slots() -> None:
    """I-06：`orig` 表只收非空译文 —— 空槽写进去下一轮会被误填成有字。"""
    import tempfile  # noqa: PLC0415 - 只有本用例需要

    connection = _open_cache(pathlib.Path(tempfile.mkdtemp()) / CACHE_FILE)
    group = _d34_face(["Hello", "", "", "Bye"], "m" * 16)
    _orig_store(connection, group, {"m" * 16 + "00": "你好", "m" * 16 + "03": None}, _cfg(), "h" * 12)
    rows = connection.execute("SELECT orig FROM orig ORDER BY orig").fetchall()
    assert [row[0] for row in rows] == ["Hello"], f"只应记 Hello 一条: {rows}"
    assert _orig_width_key(group[0]) == "none", _orig_width_key(group[0])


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
    print(f"PASS translate ({len(_CASES)} cases)")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
