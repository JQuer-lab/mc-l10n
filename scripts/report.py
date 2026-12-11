"""`verify` 阶段：验收判据 + `report.md`。

本模块只做一件事：**重读源文件，确认每条有译文的条目在当前源里真的变成了译文**。
核心判据是「该翻未翻 = 0」，其余分段只是把条目按去向摊开给人看。

职责边界：

* 只**读**，不改任何源文件、不改条目状态（`verify` 是验收，不是写回）。
* 覆盖全部载体：`nbt_path` / `json_string` 读同一份文件；`line_key` / `cmd_*`
  反解整行后取该槽；`lang_key` 读**同目录的 `zh_cn.*`**（译文不写回 `en_us`）。
  载体判定直接引用 `apply.SUPPORTED_LOCS`（不另抄一份清单）。
* `manifest` 只改 `stage`（`gate` / 三个 hash / `counts` / `census` 一律不碰）。
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import time
import zipfile
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import apply
import agentplan
import audit
import book
import classify
import cmdkit
import config
import detect
import entries
import glossary
import nbt
import scan
import sources
import stats

#: `manifest.stage` 的验收完成值。
STAGE_VERIFIED = "verified"

#: 报告抬头用的**互斥 verdict 枚举** —— 任意时刻只有一个值（不并列、不叠加）。
#: 引入它的原因：抬头的「阶段」此前恒等于一句 `verified`（写死的），
#: 而闸门 blocked 的产物照样印 `verified`，等于报告第一行就在说假话。
VERDICT_PASS = "pass"
VERDICT_BLOCKED = "blocked"
VERDICT_INCOMPLETE = "incomplete"
VERDICTS: Tuple[str, ...] = (VERDICT_PASS, VERDICT_BLOCKED, VERDICT_INCOMPLETE)


#: `verify` 每轮把**本轮结论**写进 manifest 的这个键。
#:
#: 为什么需要它：`completed_stages` 是**单调链**（跑过的阶段只追加、不删除，这是对的设计），
#: 所以「链尾 == `verified`」只能说明「曾经验收过一次」，说明不了**本轮**达没达标。
#: 真场景：先跑一次达标 verify（链尾 verified），之后冒出 1 条拒收再跑 verify ——
#: 正文写「全量达标状态（不通过）」，抬头却印「判定：pass」，报告第一行又说了一次假话。
#:
#: 只写 `True` 不写 `False` 等于没写（旧的 `True` 会残留），所以**每轮 true / false 都落**。
VERIFY_OK_KEY = "verify_ok"


def header_stage(manifest: Mapping[str, object]) -> str:
    """抬头「阶段」= `manifest.stage`（= `completed_stages[-1]` 派生量）。

    只有连 `manifest.json` 都没有（早期产物 / 手工调用）时才退回 `verified` ——
    那时没有阶段链可读，而本函数只在 `verify` 里被调用。
    """
    return scan.stage_of(manifest) or STAGE_VERIFIED


def header_verdict(manifest: Mapping[str, object]) -> str:
    """抬头「判定」：闸门 blocked → 本轮验收结论 → 阶段链（向后兼容）。

    判序的三段各有理由：

      1. `gate == "blocked"` ⇒ `blocked`：闸门没过，后面的一切都无从谈起（最高优先，不变）；
      2. manifest 里**有** `verify_ok` ⇒ 直接听本轮的（`True`→pass / `False`→incomplete）
         —— 这是「抬头与正文同源」，不再靠阶段链猜；
      3. **没有**该键（旧产物 / 手工调用）⇒ 退回旧逻辑（阶段链到 `verified` ⇒ pass）。
    """
    if str(manifest.get("gate") or "") == "blocked":
        return VERDICT_BLOCKED
    if VERIFY_OK_KEY in manifest:
        return VERDICT_PASS if bool(manifest.get(VERIFY_OK_KEY)) else VERDICT_INCOMPLETE
    if header_stage(manifest) == STAGE_VERIFIED:
        return VERDICT_PASS
    return VERDICT_INCOMPLETE


def _gate_gap_note(manifest: Mapping[str, object]) -> str:
    """闸门未过时抬头里的「哪一道」—— 读 `manifest.gate_gaps`（`check.run()` 落的）。

    旧产物没有这个键（`check` 只在 `gate()` 的返回值里带缺口），那时只写「闸门未过」，
    不编造道号。三条上限（前 3 道 + 「等 N 道」）是体积控制：缺口可能有 8 道，
    抬头是一行字，不是清单。
    """
    gaps = manifest.get("gate_gaps")
    if not isinstance(gaps, list) or not gaps:
        return ""
    parts: List[str] = []
    for item in gaps[:3]:
        if not isinstance(item, Mapping):
            continue
        parts.append(
            f"第 {int(item.get('no') or 0)} 道 · {item.get('title')}"
            f"（{int(item.get('count') or 0)} 项）"
        )
    if not parts:
        return ""
    if len(gaps) > len(parts):
        parts.append(f"等 {len(gaps)} 道")
    return "、".join(parts)


#: 凭据作废后的固定补救命令。**只此一处字面量**：`check.gate_stamp_reusable()` 的
#: 拒绝原因与报告抬头引的都是它 —— 两处各写一份，改流程时必然只改到一半。
STAMP_REMEDY = "；请重跑 scan 后再 check，写回前的闸门结论不得沿用"


def stamp_blocker(out_dir: pathlib.Path) -> str | None:
    """凭据作废的**内容类**条件：上一轮写回已经自证有问题；返回原因或 `None`。

    两条都摆在 `stats.json` 里，不需要重跑任何闸门就能读到：

    * `verify.book_gaps > 0` —— 拆页写回后逐本拼回对不上（丢了字）；
    * `verify.written < write.written` —— 写回阶段说「这一轮改了 N 条」，验收阶段数出
      「累计只有 M 条已写」。两个数**方向只有一个能成立**：`verify.written` 是累计、
      `write.written` 是末次增量，所以 `verify ≥ write` 是常态（上一轮写过的还在），
      反过来则说明 `entries.json` 丢了写回结果，凭据依据的那份产物已被误读。

    `stats.json` 不是可信输入（可以手改），但它也只是**让工具多跑一遍闸门**，
    不会放过任何漏翻 —— 风险方向是安全的。

    放在 `report` 而不是 `check` 的原因：两个数都由本模块落盘（`_write_stats`），
    判据必须和它的产出在同一处；`check` 已经 `import report`，反过来会成环。
    """
    try:
        groups = stats.read_payload(out_dir)
    except (OSError, ValueError):
        return None  # 读不到就没有内容类证据，照常按 stat / 哈希判
    verify = groups.get("verify") or {}
    write = groups.get("write") or {}
    gaps = int(verify.get("book_gaps") or 0)
    if gaps > 0:
        return f"上一轮验收报书本缺口（book_gaps = {gaps}）"
    if "written" in write and "written" in verify:
        written_write = int(write.get("written") or 0)
        written_verify = int(verify.get("written") or 0)
        if written_write > written_verify:
            return (
                f"验收数出的已写条数少于写回阶段的增量"
                f"（write {written_write} > verify {written_verify}）"
            )
    return None


def _verdict_note(
    manifest: Mapping[str, object],
    verdict: str,
    blocker: str | None = None,
) -> str:
    """判定后面那句依据（**不含 `verified` 字样**：抬头里这个单词只属于阶段名）。"""
    gate = str(manifest.get("gate") or "unset")
    stage = header_stage(manifest)
    if verdict == VERDICT_BLOCKED:
        # 旧文案是「本报告不含写回与验收结论」，可正文里明明印着写回 / 验收的实测值
        # （`report.md` 是增量合并的，上一阶段的段还在）。抬头与正文各说一套，读者只能猜。
        # 现在点名「哪一道没过」并说明这些数字的性质：是实测值，但不是达标依据。
        where = _gate_gap_note(manifest)
        head = f"闸门未过（{where}）" if where else "`manifest.gate = blocked`：闸门未过"
        return (
            f"{head}，阶段链停在 `{stage}`；下方写回 / 验收数字是实测值，"
            "不得据此判达标（缺口明细见「闸门缺口」段）"
        )
    if verdict == VERDICT_PASS:
        if blocker:
            # 抬头说「写回前通过」的前提是那份凭据还立得住。上一轮验收自己报了书缺口 /
            # 计数不符时凭据已作废，继续印「通过」等于拿失效结论背书 —— 改成固定命令。
            return (
                f"闸门凭据已作废（{blocker}{STAMP_REMEDY}）+ 阶段链已到 `{stage}`"
            )
        stale = manifest.get("gate_stale")
        if isinstance(stale, list) and stale:
            # 「闸门 pass」在写回后有两种含义，抬头必须分开说：八道全跑过 vs 有若干道
            # 前提已变、沿用写回前的结论。合成一句话等于把「未复检」说成「通过」。
            nos = "、".join(
                f"第 {int(item.get('no') or 0)} 道"
                for item in stale
                if isinstance(item, Mapping)
            )
            return f"闸门写回前通过（{nos}写回后不复检）+ 阶段链已到 `{stage}`"
        return f"闸门 {gate} + 阶段链已到 `{stage}`"
    if VERIFY_OK_KEY in manifest and not bool(manifest.get(VERIFY_OK_KEY)):
        # 两种 incomplete 的成因必须分开说：这里不是「还没跑完」，而是**跑完了、没达标**。
        return "本轮验收未达标，依据见「全量达标状态」段"
    return f"闸门 {gate}、阶段链停在 `{stage}`：写回或验收尚未跑完"

#: **真失败态**：计入两段达标判定（`full_ok` / `replay_ok`）。
#:
#: `capacity_rejected` **不在此列** —— 它是「结构性无解」的容量类拒收，
#: 见 `CAPACITY_BLOCKED`。判定点只能用本常量，不得用 `FIVE_FAILURES`。
GATING_FAILURES = ("rejected", "translate_failed", "ref_mismatch", "syntax_bad")

#: **容量类拒收**：牌子超宽 / 成书拆页超 100 页，结构上无解。
#:
#: 容量类拒收「不可修复项另计」：单列「需人工裁剪」清单并如实上报，**不计入两段判定**，
#: 也不阻断其余条目的交付结论。所以它不进 `full_ok` / `replay_ok`，
#: 但报告必须显式写出条数（「不得隐藏」）。
CAPACITY_BLOCKED = ("capacity_rejected",)

#: 全部需要列出明细的终态 = 真失败态 + 容量类拒收（verify 只统计，不改状态）。
#:
#: **本常量只用于「列出」与计数**（摘要表 / `stats.json` / 逐类明细段）；
#: 任何 `ok = ok and value == 0` 的判定都必须用 `GATING_FAILURES`。
FIVE_FAILURES = GATING_FAILURES + CAPACITY_BLOCKED

#: 同一份值的旧名。只保留一条字面量：两份定义一旦分叉，
#: 「列出哪些」与「判定哪些」就会各说一套，而报告里两处数字长得一样。
FAILED_STATUSES = FIVE_FAILURES

#: 残留英文审计的判据常量（`_verify_entries` 的第六组）。
#: 语义：**有译文、但译文本身看着还是英文** —— 与「仍英文」(`status == todo`) 是两回事：
#: 前者是「翻了个英文回来」，后者是「压根没翻」。混在一起时「仍英文 0」不可信（实测
#: 就是 0，而玩家看到的仍是英文）。
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
#: 说话人前缀 `[Caretakerio] Hello` —— 方括号内的名字本就该保留，剥掉再判。
_SPEAKER_PREFIX = re.compile(r"^\s*\[[^\]\n]{1,40}\]\s*")
_URL_IN_TEXT = re.compile(r"https?://|www\.", re.IGNORECASE)
_ASCII_WORD = re.compile(r"[A-Za-z][A-Za-z'\-]+")

#: 空白归一：拆页会重新折行，存档里的 `\n` 位置与 `split_pages()` 的结果
#: 不一定逐字相同（同一段译文可能在第 13 行还是第 14 行断开），所以「逐字不丢」比的是
#: **非空白字符序列**。这也正是玩家实际能看到的字。
_WHITESPACE = re.compile(r"\s+")

#: 残留英文的门限：≥1 个 ASCII 单词即算「像没翻」。
#:
#: E：**3 → 1**。3 词门限把 `Exampleton` / `Welcome to` / `[CLICK HERE]`
#: 这类 1–2 词的残留全放过去了 —— 而实测 2,717 条空转里绝大多数正是 1–2 词（人名、牌面词、
#: 方括号 UI）。「1–2 词多为专名」这个假设在**译文==原文**的前提下不成立：原样返回的英文
#: 无论几个词都是没翻。分档看词数由 `_no_cjk_word_count()` 的统计表负责，不需要靠门限。
RESIDUAL_MIN_WORDS = 1

#: 残留英文是否计入不达标：**True**（不得仅告警）。
#: 置 False 会退回「只列不拦」，等于默认接受「翻了但仍是英文」。
RESIDUAL_BLOCKS = True

#: 残留审计的**分桶说明**：`桶 → (表头标签, 含义, 计入不达标)`。
#:
#: 只写「每个桶是什么」，桶有哪几个、排第几由 `audit.BUCKETS` 说了算 —— 两边各写一份
#: 就会漂（曾经模块头写四个桶、表里五行、E 桶完全没进说明）。缺一个桶 `_audit_body()`
#: 会当场 `KeyError`，不会少印一行还看不出来。
AUDIT_BUCKET_ROWS: Dict[str, Tuple[str, str, str]] = {
    "A": ("A 漏扫", "源里有可见英文，`entries.json` 里根本没有条目", "是"),
    "B": ("B 漏写", "有译文（`accepted` / `translated`）但源里没写进去", "是"),
    "C": ("C 白名单", "`lists/audit_allow.txt` 人工放行", "否"),
    "D": (
        "D 已裁决",
        "`kept` / `skipped` / `version_exempt` / `unsupported`，"
        "含 `override:KEEP` 的单英文词",
        "否",
    ),
    "E": (
        "E 未写成",
        "已建档但本轮没写成：`todo` / `idle_pending` / `rejected` 等失败态"
        "（已由「该翻未翻」与「有效拒收」各挡一次）",
        "否",
    ),
}


def _collect_component_text(node: object, out: List[str]) -> None:
    """递归收集一个 JSON 文本组件的**文本载荷**（只收会显示给人看的字段）。

    收 `text` / `fallback` 的字符串值，并递归 `extra`（list）；`extra` 元素是 str 直接收、
    是 dict 继续递归。**不收键名** —— 这正是 `{"obfuscated":true,"text":"1234567890"}`
    被误判的根因：键名 `obfuscated` / `true` / `text` 自己就凑满 3 个 ASCII 词。

    **不要与另外三处「组件文本」实现合并**：本处问「屏幕上还有英文吗」（取 `text` /
    `fallback` / `extra`，后者是真会渲染的字段）；`cmdkit` 问写回可定位性、`audit` 问
    独立复算、`detect` 问旧档取哪个 `text`。键集不同是设计，合并会把残留判据放宽或收紧。
    """
    if isinstance(node, str):
        out.append(node)
        return
    if isinstance(node, (list, tuple)):
        for item in node:
            _collect_component_text(item, out)
        return
    if not isinstance(node, Mapping):
        return
    for key in ("text", "fallback"):
        value = node.get(key)
        if isinstance(value, str):
            out.append(value)
    extra = node.get("extra")
    if isinstance(extra, (list, tuple)):
        for item in extra:
            _collect_component_text(item, out)


def _payload_text(raw: str) -> str:
    """判据用的文本 —— 能解析成 JSON 对象就只取它的**文本载荷**，否则原样返回。

    解析失败 / 不是 dict ⇒ 原样（保持原有口径）。这是**结构化**修正，不是
    「`translation == original` 就跳过」那种特判：同一条规则也管「翻了一半」的组件。
    """
    stripped = raw.strip()
    if not stripped.startswith("{"):
        return raw
    try:
        parsed = json.loads(stripped, strict=False)
    except (ValueError, TypeError):
        return raw
    if not isinstance(parsed, dict):
        return raw
    collected: List[str] = []
    _collect_component_text(parsed, collected)
    joined = " ".join(part for part in collected if part.strip())
    return joined if joined else ""


#: 「本来就该留英文」的 `why` 前缀。命中任一即不进残留段。
#:
#: * `shape` / `shape:id`：键位是内部 ID（`shape:id` 现在只剩 Team 显示名这类
#:   「没有权威可见性字段」的位置 —— objective 的显示名改由 `scoreboard:` 那档判）；
#: * `coupled`：被选择器按名引用，翻了红石 / 交易 / `clear` 会全落空；
#: * `override:KEEP` / `glossary:keep`：人工判了「保持英文」（人工决定不得被报告当成缺陷）；
#: * `protect:`：边框 / 标识符等保护集；
#: * `scoreboard:`：玩家看不见的 objective 显示名。
_BY_DESIGN_WHY_PREFIX = ("shape", "coupled", "override:KEEP", "glossary:keep", "protect:", "scoreboard:")

#: 保护终态：这两类状态本身就表示「已判定、正确地留英文」。
_BY_DESIGN_STATUS = ("kept", "skipped")


def _is_by_design(entry: Mapping[str, object]) -> bool:
    """该条是否属于「本来就该留英文」（残留段不该报它）。

    以前只看译文「像不像英文」，于是 `protect:border` 的边框串、`coupled` 的实体名、
    人工 `override:KEEP` 全被算进「残留英文（需人工确认）」—— 实测上千条正确结果被
    报成待确认，人工只能一条条对着 `why` 反查。状态与 `why` 本来就是判定结论，
    这里直接复用，不新增第三套口径。
    """
    if str(entry.get("status") or "") in _BY_DESIGN_STATUS:
        return True
    why = str(entry.get("why") or "")
    return why.startswith(_BY_DESIGN_WHY_PREFIX)


def _looks_english(text: str) -> bool:
    """单串判据：不含 URL / `"translate"` 字面量 / CJK，且 ASCII 词数 ≥ 门限。

    代号 / 玩家 ID 形状（`DW47:`、`OS37：`、`BT - 30`）先放走 —— 实测 93 条
    「残留英文」全是 `DW47:` → `DW47：` 这类只做了标点全角化的署名，它们不是
    「该翻没翻」的译文。判据见 `classify.is_codename_shape()`（纯形状，不放宽文案）。
    """
    if not text.strip():
        return False
    if classify.is_codename_shape(text):
        return False
    if _URL_IN_TEXT.search(text):
        return False
    if '"translate"' in text:
        return False
    if _CJK.search(text):
        return False
    return len(_ASCII_WORD.findall(_payload_text(text))) >= RESIDUAL_MIN_WORDS


def _residual_text(entry: Mapping[str, object]) -> str | None:
    """若该条的译文「看着还是英文」则返回判据用的文本，否则 `None`。

    判据（全部满足）：`translation` 是非空 list 且 `translation[0]` 是 `str`；
    不含 URL、不含 `"translate"` 组件字面量、不含 CJK，且**文本载荷**的 ASCII 单词数
    ≥ `RESIDUAL_MIN_WORDS`。

    词数按 `_payload_text()` 取到的文本载荷统计（JSON 组件的键名不计词）。

    E：**不再只判剥前缀后的串**。原来先剥 `[说话人]` 再判，
    于是 `[Caretakerio] Hello` 剥完只剩 1 个词、被 3 词门限放走 —— 说话人名字本身
    恰恰是**最该译却没译**的那部分。现在改成「剥前剥后各判一次，
    任一判成英文就入列」：前缀里若还留着 `Caretakerio`，剥前的判据会把它抓住。
    """
    #: `kept` / `skipped` 是保护终态，`why` 又落在几类「本来就该留英文」的成因上
    #: （实测 6,000+ 条 `protect:border`）—— 它们进残留段等于把正确结果当成缺陷报。
    #: 判据只看状态与本条自己的 `why`，不猜别的条目。
    if _is_by_design(entry):
        return None
    translation = entry.get("translation")
    if not isinstance(translation, list) or not translation:
        return None
    head = translation[0]
    if not isinstance(head, str):
        return None
    stripped = _SPEAKER_PREFIX.sub("", head)
    if not stripped.strip():
        return None
    for text in (head, stripped):
        if _looks_english(text):
            return text
    return None


#: `verify` 的指纹缓存文件名 / schema 号。
#:
#: 缓存的是「每个源文件下、每条条目的比对结论」，失效条件是**双侧**的：
#: * 源文件 `(size, mtime_ns)` 变了（用户改了存档 / 上一轮 write 改过它）；
#: * 语言文件条目的**目标** `zh_cn.*` 变了（译文写在它里面，源侧一个字节不动）；
#: * 条目的「期望值 / 状态 / `lang_kept`」变了（重翻、重写、人工改）。
#: 都未变时，比对结论必然相同 —— 这是把结论复用，不是把判据放宽：
#: 统计范围仍是**全量** `entries.json`，缓存只省掉「把文件读回来」这一步。
VERIFY_CACHE = "verify.cache.json"
#: 2 = 指纹除源文件外还含目标语言文件；1 的桶缺这一侧，一律整体作废。
VERIFY_CACHE_SCHEMA = 2

#: 派工自检的产物（`translate` 写、`report` 读）：请求投影里一个字母都没有的条目。
PROJECTION_DEFECT_FILE = "projection-defect.tsv"

#: 停派工清单（`translate` 写、`report` 读）。与 `translate.STALLED_FILE` 同值，
#: 但这里不 import `translate` —— 那会形成 `translate → report → translate` 的环。
STALLED_FILE = "stalled.tsv"


def _source_fp(source: sources.Source) -> Optional[List[int]]:
    """源文件的 `(size, mtime_ns)`；读不到 stat ⇒ `None`（该条不缓存，照常真读）。

    zip 内条目的 `abs_path` 指向**归档**：归档一改，整个包里的条目一起失效 ——
    保守但正确（宁可多读一遍，也不许拿旧结论冒充新结论）。
    """
    try:
        stat = source.abs_path.stat()
    except OSError:
        return None
    return [int(stat.st_size), int(stat.st_mtime_ns)]


def _target_fp(
    entry: Mapping[str, object], source: sources.Source
) -> Optional[List[int]]:
    """缓存键里的「目标侧」指纹：只有 `lang_key` 的结论来自另一个文件。

    其余条目记 `[]` —— 结论完全取自源文件，源指纹已经覆盖；`None` 表示目标读不到，
    该条一律不缓存（照常真读）。
    """
    if entries.loc_type(entry) != "lang_key":
        return []
    return apply.lang_target_fp(source)


def _verdict_key(entry: Mapping[str, object]) -> str:
    """逐条判定的种子：期望值 + 状态 + `lang_kept`。

    `_verify_entries()` 的结论只由「文件里的实际值」（→ 文件指纹）与这三样决定，
    所以两侧指纹一致 ⇒ 结论必然一致。
    """
    seed = json.dumps(
        {
            "expected": _expected(entry),
            "status": str(entry.get("status") or ""),
            "lang": entry.get("lang_kept"),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


class _VerifyCache:
    """`verify.cache.json` 的读写。**只复用结论，不改任何统计范围。**"""

    def __init__(self, out_dir: pathlib.Path) -> None:
        self.path = pathlib.Path(out_dir) / VERIFY_CACHE
        self.files: Dict[str, dict] = {}
        self.seen: set = set()
        self.hits = 0
        self.misses = 0
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(loaded, dict) or loaded.get("schema") != VERIFY_CACHE_SCHEMA:
            return  # 格式不符 ⇒ 当没有缓存（整体失效，不「旧格式当新格式读」）
        files = loaded.get("files")
        if isinstance(files, dict):
            self.files = {str(rel): dict(bucket) for rel, bucket in files.items() if isinstance(bucket, dict)}

    def verdict(
        self, entry: Mapping[str, object], source: sources.Source
    ) -> Optional[bool]:
        """命中 ⇒ 上一轮该条的结论；未命中 / 已失效 ⇒ `None`（调用方去真读）。"""
        rel = str(entry.get("source_file") or "")
        self.seen.add(rel)
        bucket = self.files.get(rel)
        if not isinstance(bucket, dict):
            return None
        if bucket.get("fp") != _source_fp(source):
            return None  # 源文件变了 ⇒ 该文件下的结论整体作废
        if bucket.get("tfp") != _target_fp(entry, source):
            return None  # 目标语言文件变了（或旧桶没有这一侧）⇒ 同样整体作废
        verdicts = bucket.get("verdicts")
        if not isinstance(verdicts, dict):
            return None
        saved = verdicts.get(str(entry.get("uid")))
        if not isinstance(saved, dict) or saved.get("key") != _verdict_key(entry):
            return None
        ok = saved.get("ok")
        if not isinstance(ok, bool):
            return None
        self.hits += 1
        return ok

    def store(
        self, entry: Mapping[str, object], source: sources.Source, ok: bool
    ) -> None:
        rel = str(entry.get("source_file") or "")
        self.seen.add(rel)
        fp = _source_fp(source)
        if fp is None:
            return  # stat 都读不到，不写缓存
        tfp = _target_fp(entry, source)
        if tfp is None:
            return  # 目标语言文件不在盘上，这一条的结论下一轮无法复核
        bucket = self.files.get(rel)
        if (
            not isinstance(bucket, dict)
            or bucket.get("fp") != fp
            or bucket.get("tfp") != tfp
        ):
            bucket = {"fp": fp, "tfp": tfp, "verdicts": {}}
            self.files[rel] = bucket
        bucket["verdicts"][str(entry.get("uid"))] = {
            "key": _verdict_key(entry),
            "ok": bool(ok),
        }
        self.misses += 1

    def save(self) -> None:
        """落盘；**只留本轮真正看过**的源文件（消失的文件不留残渣）。

        紧凑写（无缩进）：这是**纯机器缓存**，没有任何人逐行读它，而 `indent=2` 让
        实测 1.52 MB 里多出约 0.5 MB 纯空白。读侧是 `json.loads`，两种形态等价。
        """
        payload = {
            "schema": VERIFY_CACHE_SCHEMA,
            "files": {
                rel: dict(self.files[rel])
                for rel in sorted(self.seen)
                if isinstance(self.files.get(rel), dict)
            },
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        sources.atomic_write_text(
            self.path,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n",
        )


def _verify_entries(
    payload: Mapping[str, object],
    reader: apply.Reader,
    cache: Optional["_VerifyCache"] = None,
) -> Tuple[List[dict], List[dict], List[dict], List[dict], List[dict], List[dict]]:
    """返回 `(已翻, 该翻未翻, 仍英文, 失败态, 未校验, 残留英文)` 六组条目。

    `cache`只影响**怎么得到**「这一条在源里的值」：命中缓存就复用上一轮结论，
    没命中就真读一遍。分类口径、分组、统计范围一个都没动 —— 所以缓存失效最多让这一轮
    多读几个文件，绝不会让某一类条目数变多或变少。
    """
    done: List[dict] = []
    missing: List[dict] = []
    still_english: List[dict] = []
    failed: List[dict] = []
    unverified: List[dict] = []
    residual: List[dict] = []
    for entry in payload["entries"]:  # type: ignore[index]
        status = str(entry.get("status") or "")
        translation = entry.get("translation")
        if status in FAILED_STATUSES:
            failed.append(entry)
        if _residual_text(entry) is not None:
            residual.append(entry)
        if isinstance(translation, list) and translation:
            # `translation[0] == original` 的**零字节空转**不得进
            # 「已翻」—— 源里没动过、译文就是原文，「比对通过」是同义反复。它们的明细
            # 一律由「空转」段（`_idle_body`）承载，这里只做剔除，不另开明细。
            # 判据与 `_idle_tiers()` / `_write_axes()` **共用同一谓词** `_is_noop_entry`
            # （两处各写一份，口径迟早再漂）。
            if _is_noop_entry(entry):
                continue
            if entries.loc_type(entry) not in apply.SUPPORTED_LOCS:
                unverified.append(entry)
                continue
            # 先问缓存。命中就完全跳过「把源文件读回来」，结论与上一轮逐字相同。
            source = (
                reader.source_map.get(str(entry.get("source_file") or ""))
                if cache is not None
                else None
            )
            cached = cache.verdict(entry, source) if (cache and source) else None
            if cached is True:
                done.append(entry)
                continue
            if cached is False:
                missing.append(entry)
                continue
            try:
                current = reader.value_of(entry)
            except apply.ApplyError:
                missing.append(entry)
                continue
            ok = current == _expected(entry) or _lang_satisfied(entry, current)
            if cache is not None and source is not None:
                cache.store(entry, source, ok)
            if ok:
                done.append(entry)
            else:
                missing.append(entry)
            continue
        if (
            status == "todo"
            and str(entry.get("original") or "")
            and entries.conf_of(entry) != "low"
        ):
            still_english.append(entry)
    return done, missing, still_english, failed, unverified, residual


def _expected(entry: Mapping[str, object]) -> str:
    """该条在当前源里应有的值：`translation[0]`；`None`（刻意清空）⇒ 空串。

    **书页取首块**。`text` 页写回的是「整本重建 `pages` 列表」的结果 —— 译文超过
    一页时，原页只存第一块，其余块在紧跟其后的溢出页里。若这里仍拿整段译文比，
    每一条多页译文都会被永久列进「该翻未翻」，把真正的缺口埋掉。
    """
    translation = entry.get("translation")
    if isinstance(translation, list) and translation:
        head = translation[0]
        text = "" if head is None else str(head)
        if text and book.is_book_page_entry(entry):
            return book.stored_value(text)
        return text
    return ""


def _book_rows(payload: Mapping[str, object]) -> List[dict]:
    """按**书容器**分组，算出每本书的页条目 / 已翻页 / 拆出的溢出页。

    「溢出页」= `book.pages_needed(译文) - 1`：这些页是写回时插进 `pages` 列表的，
    它们没有自己的条目（内容全部来自同一段译文），所以只能在所属页上计数。
    """
    rows: dict = {}
    for entry in payload["entries"]:  # type: ignore[index]
        if not book.is_book_page_entry(entry):
            continue
        container = book.container_of(str(entry.get("field_path") or "")) or ""
        row = rows.setdefault(
            container, {"container": container, "pages": 0, "done": 0, "overflow": 0}
        )
        row["pages"] += 1
        translation = entry.get("translation")
        if (
            isinstance(translation, list)
            and translation
            and isinstance(translation[0], str)
            and translation[0]
        ):
            row["done"] += 1
            row["overflow"] += book.pages_needed(translation[0]) - 1
    return [rows[key] for key in sorted(rows)]


def _book_audit(
    payload: Mapping[str, object], manifest: Mapping[str, object], rows: Sequence[Mapping[str, object]]
) -> List[str]:
    """书本结论段 —— `text` 页拆页写回、`translate` 页只进语言文件。

    这一段的用途是**让两条写回路径都能被逐条核对**：
    `text` 页要能看出「翻了几页、拆出几页溢出页」；`translate` 页要能看出「书里引用了
    哪些键、其中哪些在语言文件里查不到」（查不到 ⇒ 切到简体中文仍是英文）。

    悬停提示（`carrier == "book_hover"`）**不计入本段**：它是页内一个 `hover_event`
    叶子，不拆页、不插页，写回与普通 `nbt_path` 同一条通道，页数口径与它无关
    （条数在总表里按载体统计）。这里的 `pages` / `done` / `overflow` 只算 `text` 页。

    交互页（逐槽写回，`book.is_book_slot_entry()`）单列一行：它们**不走拆页**，
    所以既不在 `pages` 里、也不会产生溢出页；超一页的只能整页拒收（`capacity_rejected`）
    等人工裁剪 —— 条数必须显式写出来，不能因为「不是 text 页」就从账上消失。
    """
    pages = sum(int(row["pages"]) for row in rows)
    done = sum(int(row["done"]) for row in rows)
    overflow = sum(int(row["overflow"]) for row in rows)
    slot_pages: Dict[tuple, bool] = {}
    for entry in payload["entries"]:  # type: ignore[index]
        if not book.is_book_slot_entry(entry):
            continue
        page_path = book.page_of_slot(str(entry.get("field_path") or ""))
        if page_path is None:
            continue
        key = (str(entry.get("source_file") or ""), page_path)
        full = str(entry.get("status") or "") == "capacity_rejected"
        slot_pages[key] = slot_pages.get(key, False) or full
    full_pages = sum(1 for full in slot_pages.values() if full)
    titles = [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if isinstance(entry.get("loc"), Mapping)
        and entry["loc"].get("carrier") == "book"
        # 书名是「不在 pages 里的 book 条目」；交互页的页内槽同样是 `carrier=book`，
        # 但它不是书名，别把槽也算进这个数（那会让「书名 12 条」凭空变大）。
        and not book.is_book_text_entry(entry)
    ]
    authors = [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if book.is_book_content_path(str(entry.get("field_path") or ""))
        and str(entry.get("field_path") or "").endswith(".author")
    ]
    summary = manifest.get("book_translate") or {}
    if not isinstance(summary, Mapping):
        summary = {}

    lines: List[str] = [
        "判据：`text` 页按「整本重建 `pages` 列表」写回 —— 超一页的译文拆成"
        "「原页(前 14 行) + 紧接其后的溢出页」，只加页、不删页、不重排；"
        "含交互槽的页改成「逐槽写回」（`set_str`，不动兄弟字段、不拆页）；"
        "`translate` 页**一个字节都不改**，中文只写进资源包 `zh_cn.*` 的同名键。",
        "",
        f"- `text` 页条目 {pages} 条，涉及 {len(rows)} 本书，已翻 {done} 页",
        f"- 拆出的溢出页 {overflow} 页（全部落在存档里，不丢字）",
        f"- 交互页 {len(slot_pages)} 页、超页拒收 {full_pages} 页"
        "（逐槽写回，不拆页；超页的需人工裁剪）",
        f"- 书名条目 {len(titles)} 条、作者条目 {len(authors)} 条",
        "",
        "### translate 页（书页不改，中文在语言文件）",
        "",
        f"- 页数 {int(summary.get('pages') or 0)}，涉及 {int(summary.get('books') or 0)} 本书，"
        f"去重键 {int(summary.get('keys') or 0)} 个",
    ]
    uncovered = [str(key) for key in (summary.get("uncovered") or [])]
    if uncovered:
        lines.append(
            f"- **语言文件里查不到 {len(uncovered)} 个键**：这些页切到简体中文仍是英文"
            "（书里只有键名，英文在材质包里，没有 `en_us` 源就无从翻译）"
        )
        lines.extend(f"  - `{key}`" for key in uncovered)
    else:
        lines.append("- 书里引用的 translate 键全部能在语言文件里定位（无缺口）")
    if rows:
        lines.extend(
            [
                "",
                "| 书（页列表容器路径） | 页条目 | 已翻 | 溢出页 |",
                "| --- | --- | --- | --- |",
            ]
        )
        for row in rows:
            lines.append(
                f"| `{_cell(row['container'], 72)}` | {int(row['pages'])} | "
                f"{int(row['done'])} | {int(row['overflow'])} |"
            )
    return lines


def _first_difference(expected: str, actual: str, width: int = 24) -> str:
    """缺口说明：指出**第一个不同的字**在哪、两侧各是什么（别只贴相同的开头）。

    只贴前 40 字毫无诊断价值 —— 拆页出错时前 200 字往往一模一样，差的是尾巴。
    """
    limit = min(len(expected), len(actual))
    at = next((index for index in range(limit) if expected[index] != actual[index]), limit)
    left = max(0, at - width // 2)
    return (
        f"第 {at} 个字起不同：期望 …{expected[left : at + width]!r}…，"
        f"实际 …{actual[left : at + width]!r}…"
        f"（期望 {len(expected)} 字 / 实际 {len(actual)} 字）"
    )


def _book_completeness(
    payload: Mapping[str, object], reader: apply.Reader
) -> List[str]:
    """**逐本**核对「拆页写回后一个字都没丢」（不可妥协项）。

    为什么要单独一道判据：`_verify_entries()` 只比「原页那一条的当前值 == 译文首块」——
    它证明的是**首块**写对了，完全看不到溢出页。溢出页被误删 / 被挤到别人书里 / 拆页
    算错块数时，「该翻未翻」仍是 0，而玩家看到的书缺字。这里把整条链条拼回去。

    做法（每本书独立走一遍，页下标按**原始页**升序、位置按**当前存档**顺序推）：

    * 只审 `status == "written"` 的书页条目 —— 没写回的页本来就不该动；
    * `cursor` = 当前存档 `pages` 里的位置游标。遇到「有译文」的原始页，按
      `book.split_pages(译文)` 算出它应该占 `k` 页，取 `pages[cursor:cursor+k]` 的
      **全部可见文本**（`book.visible_text`，含 `extra`）拼起来，与 `"".join(chunks)`
      比（两侧都把空白归一，因为折行位置可能与存档里的换行不同）；不相等就缺字；
      然后 `cursor += k`。「无译文」的原始页 ⇒ `cursor += 1`（它原样留在存档里）；
    * 全部走完 `cursor != len(pages)` ⇒ 页数对不上（多插了 / 少插了 / 别人家的页）。

    返回缺口清单（人类可读字符串）。空清单 = 逐本完整性成立。
    """
    groups: Dict[Tuple[str, str], List[dict]] = {}
    for entry in payload["entries"]:  # type: ignore[index]
        if not book.is_book_page_entry(entry):
            continue
        if str(entry.get("status") or "") != "written":
            continue
        container = book.container_of(str(entry.get("field_path") or "")) or ""
        groups.setdefault((str(entry.get("source_file") or ""), container), []).append(entry)

    gaps: List[str] = []
    for (rel, container), members in sorted(groups.items()):
        try:
            pages_tag = nbt.get_path(reader.node_of(members[0]), container)
        except (apply.ApplyError, nbt.NbtError) as exc:
            gaps.append(f"`{container}`（{rel}）：读不到页列表 —— {exc}")
            continue
        if pages_tag.type_id != nbt.TAG_LIST:
            gaps.append(f"`{container}`（{rel}）：`pages` 不是列表，无法核对完整性")
            continue
        pages = list(pages_tag.value.items)  # type: ignore[union-attr]

        by_index: Dict[int, dict] = {}
        for entry in members:
            index = book.page_index(str(entry.get("field_path") or ""))
            if index is not None:
                by_index.setdefault(index, entry)
        if not by_index:
            continue

        cursor = 0  # 当前存档 `pages` 里的位置
        original = 0  # 下一个还没被走到的**原始**页下标
        overflow_total = 0
        for index in sorted(by_index):
            cursor += index - original  # 中间的原始页没有译文 ⇒ 原样各占一格
            original = index + 1
            entry = by_index[index]
            translation = entry.get("translation")
            head = translation[0] if isinstance(translation, list) and translation else None
            if not isinstance(head, str) or not head:
                cursor += 1
                continue
            chunks = book.split_pages(head)
            overflow_total += len(chunks) - 1
            window = pages[cursor : cursor + len(chunks)]
            expected = _WHITESPACE.sub("", "".join(chunks))
            actual = _WHITESPACE.sub(
                "", "".join(book.visible_text(page) for page in window)
            )
            if expected != actual:
                gaps.append(
                    f"`{container}`（{rel}）原始第 {index} 页：拆成 {len(chunks)} 页后拼回"
                    f"对不上 —— {_first_difference(expected, actual)}"
                )
            cursor += len(chunks)

        # 页数核对。`cursor` 只走到「最后一条条目所在的原始页 + 它拆出的溢出页」为止；
        # 它**之后**的原始页（未建条目的 translate 页 / 空页）不该被算进 cursor，
        # 所以不能拿 `cursor != len(pages)` 直接判（实测规则书整本都是 translate 页，
        # 整本一条条目都没有，那样判必然误报）。能核的是两条恒等式：
        #   ① 存档页数 − 溢出页数 = 原始页数 ⇒ 最后一条条目的原始下标必须落在其中；
        #   ② 按条目推算消耗的格数不得比存档还多（多算 = 溢出页被吞了）。
        original_count = len(pages) - overflow_total
        if original_count <= max(by_index):
            gaps.append(
                f"`{container}`（{rel}）：页数对不上 —— 存档 {len(pages)} 页 − 溢出 "
                f"{overflow_total} 页 = {original_count} 页原页，"
                f"但有条目的原始页下标到 {max(by_index)}（溢出页把原页挤掉了）"
            )
        if cursor > len(pages):
            gaps.append(
                f"`{container}`（{rel}）：页数对不上 —— 按条目推算要占 {cursor} 格，"
                f"存档里只有 {len(pages)} 页（有页被吞了）"
            )
    return gaps


def _lang_satisfied(entry: Mapping[str, object], current: object) -> bool:
    """语言文件的「已翻」判据：**目标 `zh_cn.*` 里该键有非空值**即算数。

    「不覆盖已有 `zh_cn`」下，作者自译的值与我们的译文必然不同；若仍按
    逐字相等判，这些键会被永久列进「该翻未翻」，把真正的缺口埋掉。「已写译文」
    在本载体上就只能理解成「目标文件里这个键不空」。
    """
    if entries.loc_type(entry) != "lang_key":
        return False
    return isinstance(current, str) and bool(current.strip())


def _cell(text: object, limit: int = 48) -> str:
    flat = str(text).replace("|", "\\|").replace("\t", " ").replace("\n", " ")
    return flat[:limit]


def _low_conf_rows(payload: Mapping[str, object]) -> List[dict]:
    """低置信条目（`conf == "low"`）。

    它们**不派发、不写回**（`translate` 不进候选、`apply` 不进 `write_set`），所以既
    不会出现在「已翻」，也不该被算进「该翻未翻」——单独一段给人确认。与 residual 严格
    分账：residual 是「翻了但看着还是英文」，低置信是「根本没派发」，两条判据语义不同。
    """
    return [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if entries.conf_of(entry) == "low"
    ]


def digits_warn_body(rows: Sequence[Mapping[str, object]]) -> List[str]:
    """「数字差异（未拒收）」段正文：逐条列 uid / 原文 / 译文 / kind。

    这些条目走的是 V4 分层的 warn 层：`status` 仍是 `accepted`，会被写回，
    但译文里的数字与原文不完全一致。单独列出是为了让人能**抽查**——「放行」不等于
    「没问题」，1–2 位数字改动在数量类原文里仍可能是真错误。

    与 `_low_conf_rows()` 的分工：低置信是「没派发」，这里是「派了、放了、数字有差」。
    """
    body: List[str] = []
    if not rows:
        body.append("无")
        return body
    for item in rows:
        uid = str(item.get("uid") or "")
        original = str(item.get("original") or "").replace("\n", " ")[:24]
        translation = str(item.get("translation") or "").replace("\n", " ")[:24]
        raw_kinds = item.get("kinds")
        kinds = [str(kind) for kind in raw_kinds if kind] if isinstance(raw_kinds, list) else []
        if not kinds and item.get("kind"):
            kinds = [str(item["kind"])]
        labels = list(dict.fromkeys(glossary.digit_kind_label(kind) for kind in kinds))
        body.append(
            f"- `{uid}` {original!r} → {translation!r}（{'/'.join(labels) or '未分类'}）"
        )
    return body


def _no_cjk_word_count(entry: Mapping[str, object]) -> int | None:
    """统计用：译文无 CJK 且含 ≥1 个 ASCII 词 ⇒ 返回词数，否则 `None`。

    与 `_residual_text()` 的区别：这里**不**排 URL / `"translate"` 字面量、**不**设
    ≥3 词门限 —— 这张表是给用户看「全图整体干净度」的，口径越宽越好对账。
    词数与残留判据同源（`_payload_text()`，JSON 组件只数文本载荷）。
    """
    translation = entry.get("translation")
    if not isinstance(translation, list) or not translation:
        return None
    head = translation[0]
    if not isinstance(head, str):
        return None
    text = _SPEAKER_PREFIX.sub("", head)
    if not text.strip():
        return None
    if _CJK.search(text):
        return None
    words = len(_ASCII_WORD.findall(_payload_text(text)))
    return words if words >= 1 else None


def _residual_body(
    residual: Sequence[Mapping[str, object]],
    payload: Mapping[str, object],
    out_dir: pathlib.Path | None = None,
) -> List[str]:
    """`report.md` 的「残留英文（需人工确认）」段正文（三个子节）。

    两个子清单同样受 `INLINE_LIMIT` 约束，超出部分外置成
    `lists/residual-manual.txt` / `lists/residual-others.txt`。
    """
    manual = [
        entry for entry in residual if '"text"' in str(entry.get("original") or "")
    ]
    manual_uids = {str(entry.get("uid")) for entry in manual}
    others = [entry for entry in residual if str(entry.get("uid")) not in manual_uids]

    body: List[str] = [
        # 文案必须**跟着常量走** —— 原来写死「≥3 个」，而门限已改到 1，
        # 报告正文与代码判据对不上，读的人按 3 词去核会以为漏了几千条。
        f"判据：有译文 && 译文不含中文 && 译文含 ≥{RESIDUAL_MIN_WORDS} 个 ASCII 单词"
        "（先剥 `[说话人]` 前缀；排除 URL、`\"translate\"` 组件字面量；"
        "`kept` / `skipped` 与 `protect:` / `coupled` / `shape` / `override:KEEP` / "
        "`scoreboard:` 等「本来就该留英文」的成因不计入）。",
        "",
        "这不是「该翻未翻」：这些条目**有译文**，只是译文本身看着还是英文"
        "（多为 `translation == original` 的模型原样返回）。是否算交付缺陷由 "
        f"`RESIDUAL_BLOCKS` 控制，当前 = `{RESIDUAL_BLOCKS}`（默认只告警不拦）。",
        "",
        f"### 需人工确认（JSON 文本组件）（{len(manual)}）",
        "",
        "原文是 JSON 文本组件（含 `\"text\"` 键），译文本该是中文组件——这里仍英文，"
        "属**真缺陷**，需人工看。",
        "",
    ]
    body.extend(_section_body(manual, out_dir, "residual-manual"))
    body.extend(["", f"### 其余（可能是专名/自造词）（{len(others)}）", ""])
    body.extend(_section_body(others, out_dir, "residual-others"))

    buckets = {"1 词": 0, "2–3 词": 0, "≥4 词": 0}
    for entry in payload["entries"]:  # type: ignore[index]
        words = _no_cjk_word_count(entry)
        if words is None:
            continue
        if words == 1:
            buckets["1 词"] += 1
        elif words <= 3:
            buckets["2–3 词"] += 1
        else:
            buckets["≥4 词"] += 1
    total = sum(buckets.values())
    body.extend(
        [
            "",
            "### 全图无中文统计",
            "",
            f"全图「有译文 && 译文无任何中文 && 含 ≥{RESIDUAL_MIN_WORDS} 个 ASCII 词」的条目，"
            "不受统计分档限制（用来看整体干净度）。",
            "",
            "| 桶 | 条数 |",
            "| --- | --- |",
        ]
    )
    for name, value in buckets.items():
        body.append(f"| {name} | {value} |")
    body.append(f"| 合计（译文无任何中文） | {total} |")
    return body


def _audit_body(
    rows: Sequence[Mapping[str, object]],
    counts: Mapping[str, int],
    lang: Mapping[str, int],
    out_dir: pathlib.Path,
    allow_legacy: int = 0,
) -> List[str]:
    """`report.md` 的「残留审计」段正文（`audit.BUCKETS` 那五个桶 + 明细 + 白名单用法）。

    明细走同一条外置通路（`lists/residual-audit.txt`），内联行与外置行用
    `audit.row_line()` **同一份渲染**，逐字节相同。
    """
    body: List[str] = [
        "第二条读档路径：**不复用** `detect` 的条目流水线，只按「文本载体白名单 + 形状判据」"
        "重读一遍源，再拿回 `entries.json` 对账 —— 这样才兜得住「整段没建条目」这类漏扫。",
        "",
        # 阈值一律按常量插值：同一份报告里两段各写一个数（一段 ≥1、一段 ≥2）是
        # 自相矛盾，读的人只会信那个更宽松的（以为单词级残留不在检查范围）。
        f"判据：`looks_text` → `auto_skip` → `keep_shape` → `protect` → `is_decoration` "
        f"→ `is_fixed_slot` → ≥{RESIDUAL_MIN_WORDS} 个 ASCII 单词且不含 CJK。",
        "",
        f"注意 `≥{RESIDUAL_MIN_WORDS}` 是**故意压到 1** 的：单英文词同样列出（专名 / 缩写由"
        "人裁决，不由判据替你决定）；自动判据留下的形状（`shape` / `skip:*`）仍按跳过处理，"
        "不然整片英文单词会退回噪音。",
        "",
        "判据里的另一条例外：**单个英文词但人工明确裁决为 `override:KEEP`**（品牌 / 密码 / 人名）"
        "进 D 桶，不静默丢掉 —— 否则这一段会印「残留 0」，读的人以为画面里一个英文词都没有。",
        "",
        "| 桶 | 条数 | 含义 | 计入不达标 |",
        "| --- | --- | --- | --- |",
        *[
            f"| {label} | {counts.get(bucket, 0)} | {meaning} | {gating} |"
            for bucket, (label, meaning, gating) in (
                (bucket, AUDIT_BUCKET_ROWS[bucket]) for bucket in audit.BUCKETS
            )
        ],
        "",
        # 两个口径必须同时印：外置清单按行列出，只报「处」会让人以为清单被截断
        # （实测 2266 处落在 1761 行）。
        f"A + B 共 **{int(counts.get('A', 0)) + int(counts.get('B', 0))} 处**，"
        f"落在 **{int(counts.get('lines', 0))} 行**（同一行的多个组件碎片算多处）。",
        "",
        "白名单写法：`lists/audit_allow.txt` 每行 `source_file|field_path|原文`（三段，"
        "两个路径都要写；`#` 开头为注释）。只写一个路径的两段行**不生效** —— "
        "单写 `line[1]` 会跨文件放行同名列，所以路径必须精确到文件。"
        "原文本可写完整值，也可写 ≥32 字符的前缀（长载荷从报告里抄不全）。"
        "写了才不计数 —— 这是唯一降噪口，别改判据。",
        "",
        *(
            [
                f"**注意**：`lists/audit_allow.txt` 里有 {allow_legacy} 行是旧两段格式，"
                "本版**不生效**（只写一个路径无法确定是哪个文件哪一行）。"
                "请补上 `source_file` 与 `field_path` 两列，格式 `source_file|field_path|原文`。",
                "",
            ]
            if allow_legacy
            else []
        ),
        audit.coverage_line(),
        "",
        "解码口径：引号串的转义解码与提取/重建层**同一份**（`cmdkit.unescape()`），"
        "未知转义（`\\uE063`）原样保留 —— 两边各写一份会让同一条串在这里是 `uE063`、"
        "在 `entries` 里是 `\\uE063`：既对不上条目（判漏扫），又像待翻英文（判假翻）。",
        "",
        "本段**不报**三类不是文本的串：标识符引用（`#minecraft:is_fire`、计分板假玩家名"
        " `#cb_ok`）、整串为宏占位（`$(finish_command)`）、`#` 开头的整行注释。",
        "",
        # 明细口径：报告按行聚合，外置清单按片段逐条 —— 两个形态各有用途，
        # 只给一个会让人以为「清单被截断」或「同一行刷了三遍」。
        "明细按 `(文件, 行)` 聚合，行尾 `×N` = 同一行里 N 个文本片段；"
        "按片段逐条的全量清单（可直接照抄进白名单）见 `lists/residual-audit.txt`。",
        "",
    ]
    grouped = audit.group_rows(rows)
    body.extend(audit.row_line(item) for item in grouped[:INLINE_LIMIT])
    if len(grouped) > INLINE_LIMIT:
        body.append(
            f"- …（其余 {len(grouped) - INLINE_LIMIT} 行见 lists/residual-audit.txt；"
            f"该清单按片段逐条列出，共 {len(rows)} 条）"
        )
    # **总是**落一份全量清单（`_section_body` 只在超出内联上限时才写，且只写后半截）。
    # 审计的用途就是「照着这份名单逐条处理」，只给前 200 条等于没给。
    # `full=True`：外置清单不打码 —— 白名单要能被照抄，而 684 字符的载荷串
    # 按 120 字截断后永远抄不全（`audit._allowed()` 已同步支持「前缀 32 字」）。
    _write_list(
        out_dir, "residual-audit", list(rows), render=lambda row: audit.row_line(row, full=True)
    )
    # A 桶的**白名单候选行**：`source_file|field_path|原文` 三段，`cat` 进
    # `lists/audit_allow.txt` 即生效（`load_allow()` 跳过 `#` 注释行）。抄
    # `residual-audit.txt` 那行要剥反引号 / 引号 / 载体尾注，抄错一处就静默不生效。
    candidate_lines, candidates_skipped = audit.allow_candidate_lines(rows)
    # 这是派生件：A 桶为 0 时**删掉**，不留一份上一轮的旧行让人照着追加（那些片段
    # 可能已经修掉了）。写的时候也不登记 `entries.LIST_SCOPES`、不写 `# scope:` 头 ——
    # 它的用法是 `>>` 追加进人写的 `lists/audit_allow.txt`，而 `_drop_stale_lists()`
    # 的判据之一正是「首行以 `# scope:` 开头」：白名单文件原本不存在时 `cat` 一跑，
    # 首行就成了 scope 头，下一轮 `verify` 会把整份白名单当陈旧件删掉（静默回到全部漏扫）。
    # 首行放一句普通 `#` 注释：`load_allow()` 跳过它，`cat` 过去也不影响白名单解析。
    candidate_path = _list_path(out_dir, "audit-allow-candidates")
    if candidate_lines:
        _write_list(
            out_dir,
            "audit-allow-candidates",
            [
                "# 整份追加进 lists/audit_allow.txt 即生效"
                "（三列 source_file|field_path|原文；# 行为注释，可原样保留）",
                *candidate_lines,
            ],
            render=lambda line: str(line),
        )
    else:
        candidate_path.unlink(missing_ok=True)
    if candidate_lines:
        body.extend(
            [
                "",
                f"**白名单候选**：A 桶 {len(candidate_lines)} 条已按 "
                "`source_file|field_path|原文` 逐条列在 `lists/audit-allow-candidates.txt`，"
                "整份追加进 `lists/audit_allow.txt` 即生效"
                "（`cat lists/audit-allow-candidates.txt >> lists/audit_allow.txt`）。"
                "**先看内容再追加** —— 那是把 A 桶判成「不该翻」，写错了就是永久漏翻。",
            ]
        )
    if candidates_skipped:
        # 含换行的原文写不进 `source_file|field_path|原文` 这种一行三段 —— 静默丢最坏，
        # 至少把条数说出来，让人去 `residual-audit.txt` 手工处理。
        body.append(
            f"另有 {candidates_skipped} 条 A 桶原文含换行或缺少路径，"
            "`audit_allow.txt` 一行装不下，需手工处理（见 `lists/residual-audit.txt`）。"
        )
    body.extend(
        [
            "",
            "### 语言文件键覆盖（只报键数，不逐条列）",
            "",
            "只统计**已经有** `zh_cn` 兄弟文件的语言包；「缺键」可能回落官方词库，"
            "因此只作观测，**不计入** `audit_residual`。",
            "",
            f"- 已配对的 `en_us` / `zh_cn` 文件：{int(lang.get('files', 0))} 个",
            f"- `en` 键总数：{int(lang.get('keys', 0))}",
            f"- `zh` 缺键：{int(lang.get('missing', 0))}",
            f"- `zh` 值与英文相同：{int(lang.get('same', 0))}",
        ]
    )
    return body


#: ③「固定条目」：固定槽的原因码（翻译键 / 运行时查询 / 作者已写好的中文）。
FIXED_WHY = ("exempt:translate", "exempt:runtime_query", "skip:nontext")

#: ⑥ 失败态清单的六类终态：五类失败态 + `unsupported`。
#: `unsupported` **只**出现在这一段与第 1 道闸门里；它既不是「该翻未翻」（#: 交付口径不是 `unsupported = 0`），也不进两段达标判定（`FIVE_FAILURES`）。
FAILURE_STATUSES = ("unsupported",) + FIVE_FAILURES

#: `--export-unsupported` 的产物名（辅助开关 / 「必须可导出 unsupported 清单」）。
UNSUPPORTED_NAME = "unsupported.tsv"


#: `syntax_bad` 的三档 `why`（分列显示用）与「已放行」的 warning 码。
#: 直接引用 `apply` 的常量，**不另起一套字符串**（同一口径只写一份）。
SYNTAX_WHY_BAD_TRANSLATION = apply.H1_WHY_BAD_TRANSLATION
SYNTAX_WHY_UNLOCALIZED = apply.H1_WHY_UNLOCALIZED
SYNTAX_WHY_LEGACY = apply.RULE_H1_LINE
MISJUDGE_WHY = apply.H1_WHY_MISJUDGE


def _h1_misjudge_rows(out_dir: pathlib.Path) -> List[dict]:
    """`rejects.json` 里「体检器误判（已放行）」的行（`why = H1_CHECKER_MISJUDGE`）。

    这些条目**不在** `entries.json` 的失败态里（它们照常写回、`status = written`），
    所以这一段只能从 `rejects.json` 取数 —— 那也是「放行但仍留痕」的唯一凭据。
    """
    rows = entries.load_rejects(pathlib.Path(out_dir) / "rejects.json")
    return [row for row in rows if str(row.get("why") or "") == MISJUDGE_WHY]


def _syntax_bad_body(payload: Mapping[str, object], out_dir: pathlib.Path) -> List[str]:
    """「命令结构异常」正文：按三档 `why` 分列 + 单列「体检器误判（已放行）」。

    为什么必须分列：三档的处置完全不同 —— `H1_LINE_BAD_TRANSLATION` 是真坏译文
    （该槽退回英文），`H1_LINE_UNLOCALIZED` 是定位不到槽（整行退回），
    `H1_CHECKER_MISJUDGE` **已经写回去了**（只是留痕）。混在一个数字里会让人以为
    「32 条结构异常」都是要人工兜的坏译文，实际上它们全是体检器误判。
    """
    rows = [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("status") or "") == "syntax_bad"
    ]
    body: List[str] = [
        "三档按 `why` 分列（原行基线差分）：只有前两档是**真的没写回去**。",
        "",
    ]
    buckets = (
        (SYNTAX_WHY_BAD_TRANSLATION, "译文引入结构问题（已定位到真凶槽）"),
        (SYNTAX_WHY_UNLOCALIZED, "定位不到真凶槽（整行退回英文）"),
        (SYNTAX_WHY_LEGACY, "旧产物未细分（`why = H1_LINE`）"),
        ("", "`why` 缺失"),
    )
    for why, title in buckets:
        picked = [entry for entry in rows if str(entry.get("why") or "") == why]
        body.extend([f"### {title}（{len(picked)}）", ""])
        body.extend(_section_body(picked, out_dir, f"syntax-bad-{why or 'none'}"))
        body.append("")
    warned = _h1_misjudge_rows(out_dir)
    body.extend(
        [
            f"### 体检器误判（已放行）（{len(warned)}）",
            "",
            "判据：行级体检报出的问题在**原行里就已经存在**（基线差分后无新增）⇒ "
            "不是这一版译文弄坏的 ⇒ 照常写回（`status = written`），"
            f"只在 `rejects.json` 留 `why = {MISJUDGE_WHY}` 的痕。",
            "",
        ]
    )
    if not warned:
        body.append("无")
    else:
        for row in warned[:INLINE_LIMIT]:
            # `uid` 恒为 `list[str]`（组级 / 逐条只看 `scope`），不再判类型
            ids = "、".join(str(item) for item in row.get("uid") or [])
            body.append(f"- `{ids}` {_cell(row.get('original'))!r}（{row.get('reason')}）")
        if len(warned) > INLINE_LIMIT:
            body.append(f"- …（其余 {len(warned) - INLINE_LIMIT} 条见 rejects.json）")
    body.append("")
    return body


def _failure_counts(payload: Mapping[str, object]) -> Dict[str, int]:
    """五类失败态各自的条数（正常终态，`verify` 只统计不改状态）。"""
    tally = {name: 0 for name in FIVE_FAILURES}
    for entry in payload["entries"]:  # type: ignore[index]
        status = str(entry.get("status") or "")
        if status in tally:
            tally[status] += 1
    return tally


def _fixed_rows(payload: Mapping[str, object]) -> List[dict]:
    """③ 固定条目：固定槽（翻译键 / 运行时查询 / 作者原有中文）条目。"""
    return [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("why") or "") in FIXED_WHY
    ]


def _by_design_rows(payload: Mapping[str, object]) -> List[dict]:
    """② 「本来不该翻」：`kept` / `skipped` 且原文非空 —— 属**正确结果**。

    **不含** `scoreboard:` 那档：它只是「判据没找到引用」的**推断**，不是机制上
    确定不可翻，混在这里会让读者以为已核实（见 `_inferred_invisible_rows()`）。
    """
    return [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("status") or "") in ("kept", "skipped")
        and str(entry.get("original") or "")
        and not _is_inferred_invisible(entry)
    ]


def _is_inferred_invisible(entry: Mapping[str, object]) -> bool:
    """该条是否属「推断不可见」—— 只靠 `scoreboard:` 那档结论，没有机制保证。"""
    return str(entry.get("why") or "").startswith("scoreboard:")


def _inferred_invisible_rows(payload: Mapping[str, object]) -> List[dict]:
    """②b 「推断不可见」：`scoreboard:unreferenced` 那批 —— 与「本来不该翻」分列。

    为什么单列：`protect:ident` / `shape` / `coupled` 是**机制上确定**不可翻（标识符
    形态、选择器按名引用），而这批只是「全图没采到引用它的证据」。判据一旦漏采
    （宏行、未登记的命令族、存档字段位置变了），结论就是错的 —— 混在正确结果里，
    读者无法分辨哪些能放心、哪些要复核。
    """
    return [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("status") or "") in ("kept", "skipped")
        and str(entry.get("original") or "")
        and _is_inferred_invisible(entry)
    ]


def _mixed_residue_body(out_dir: pathlib.Path) -> List[str]:
    """⑧ 中英混排待裁决：**只计数，不阻断**。

    数据源是 `validate` 落盘的 `lists/mixed-residue.txt`（本段不自己重算 —— 与
    `_mixed_rows()` 的「译文里混排」是两件事：那是成品译文抽检，这是**源里本来就有
    中文**的待裁决串）。
    """
    path = pathlib.Path(out_dir) / "lists" / "mixed-residue.txt"
    if not path.is_file():
        return ["无（尚未跑 `validate`，本段数据来自 `lists/mixed-residue.txt`）"]
    total = _list_row_count(path)
    files = 0
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("#") or not line.strip():
                continue
            files += 1 if line.split(" · ")[0] else 0
    except OSError:
        files = 0
    distinct = len(
        {
            line.split(" · ")[0]
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        }
    ) if files else 0
    return [
        f"共 {total} 条（{distinct} 个文件）已列 `lists/{path.name}`。",
        "",
        "这类串含**既有中文**：工具不改写既有中文，所以它们整条 `skipped`。",
        "每行分开列「中文段 / 拉丁段」，人扫一眼即可判断「`AIaA` 是专名、不必动」。",
        "若确认某条的拉丁段该译：**人工改源文件后重跑 scan** —— 不要让工具去改它。",
        "",
        "**不阻断交付**：本文件不进 `pending_counts`，`write` 不会因此要求 `--allow-pending`。",
    ]


def _codename_candidates_body(out_dir: pathlib.Path) -> List[str]:
    """⑦ 代号判据收紧后的候选：**只计数 + 指路径**，不内联全量。

    数据源是 `validate` 落盘的 `lists/codename-keep-candidates.txt`（本段不自己重算 ——
    重算就是第二套判据，那正是「两条链各判一套」的毛病）。文件首行的 `# 翻回 N 条 · 其中 ≤3 token
    的 M 种原文进候选` 是 `validate` 写的真实数字，这里原样读出来。

    文件不存在（没跑过 `validate`）⇒ 整段写「无」，不编数字。
    """
    path = pathlib.Path(out_dir) / "lists" / "codename-keep-candidates.txt"
    if not path.is_file():
        return ["无（尚未跑 `validate`，本段数据来自 `lists/codename-keep-candidates.txt`）"]
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ["无（清单不可读）"]
    summary = ""
    for line in lines:
        if line.startswith("# 翻回"):
            summary = line.lstrip("# ").strip()
            break
    listed = _list_row_count(path)
    return [
        summary or f"候选 {listed} 种原文",
        "",
        "本次从 `kept/shape` 翻回「该翻」的那批里，≤3 token 的已列入",
        f"`lists/{path.name}`（现成的 `text:` KEEP 行，可直接追加进 `overrides.tsv`）。",
        "**清单是建议、不是裁决**：不贴就不生效（`overrides.tsv` 仍是唯一入口）。",
        "若确认某条该保留英文，把那行整行贴进 `overrides.tsv` 再重跑 `validate`。",
    ]


def _mixed_rows(payload: Mapping[str, object]) -> List[dict]:
    """④ 中英混排：译文里**同时**含中文与 2 个以上连续 ASCII 字母（供人工抽检）。

    没有形式化定义，这里取最保守的可判定口径：只列出来给人看，**不算失败**、
    不进闸门、不影响 `ok`。
    """
    picked: List[dict] = []
    for entry in payload["entries"]:  # type: ignore[index]
        text = _expected(entry)
        if not text:
            continue
        if re.search(r"[\u4e00-\u9fff]", text) and re.search(r"[A-Za-z]{2,}", text):
            picked.append(entry)
    return picked


def _mixed_section_body(ctx: Mapping[str, object]) -> List[str]:
    """④「中英混排」段正文：明细 + 一条可直接粘贴的改译命令。

    每行本来就带 `uid`（`_entry_line` 的固定形态）；段末再把前 5 个 uid 拼进
    `run --only`，读的人不必翻别处抄 uid。改译档支持 `written` 条目重放，
    不必先退回 `todo`。
    """
    rows = list(ctx.get("mixed") or [])  # type: ignore[arg-type]
    body = _section_body(rows, ctx.get("out_dir"), "mixed")  # type: ignore[arg-type]
    if not rows:
        return body
    uids = [str(item.get("uid")) for item in rows[:5] if isinstance(item, Mapping) and item.get("uid")]
    if not uids:
        return body
    base = config.self_command(
        "run", ctx.get("root"), "--work", ctx.get("work"), "--only", *uids
    )
    body += [
        "",
        f"想直接重翻这几条（只给前 5 个 uid）：`{base}`",
        "改译档支持 `written` 条目重放，不必先退回 `todo`。",
    ]
    return body


def _file_failed_rows(
    out_dir: pathlib.Path, manifest: Mapping[str, object]
) -> Dict[str, object]:
    """⑦ 失败文件清单 + 已替换文件清单（数据源＝`manifest.write_*`）。

    原说明：失败文件清单 + 已替换文件清单（数据源＝`manifest.write_*`）。

    `write` 与 `verify` 在 `run` 里是两次独立调用，文件级事实必须由 `write` 落到
    `manifest.write_failures` / `manifest.write_replaced`（与 `manifest.scan_failures`
    同形状），否则 `report.md` 只能写出条数、列不出文件名 —— 而两段清单都必须能列出来。
    原因码只取 `FS_WRITE` / `ZIP_CHECK` / `OOM` / `RECHECK`，文件缺失时不猜。
    """
    rows: List[str] = []
    for item in manifest.get("write_failures") or ():
        if not isinstance(item, Mapping):
            continue
        rows.append(
            f"- `{item.get('source_file')}`：{item.get('reason')}（{item.get('detail')}）"
        )
    replaced: List[str] = [f"- `{name}`" for name in (manifest.get("write_replaced") or ())]
    count = len(rows)
    stats_count = _stats_write_file_failed(out_dir)
    note = ""
    if count == 0 and stats_count:
        # 只可能出现在「`write` 用了旧版产物」或「manifest 被手改」两种情形
        note = (
            f"`stats.json` 记 file_failed={stats_count}，但 `manifest.write_failures` 为空："
            "该产物由旧版 `write` 生成，重跑 `write` 后本段可列出文件名"
        )
    return {
        "count": count or stats_count,
        "rows": rows,
        "replaced_rows": replaced or ["无"],
        "replaced_count": len(replaced),
        "note": note,
    }


def _stats_write_file_failed(out_dir: pathlib.Path) -> int:
    """`stats.json` 的 `write.file_failed`（兜底取数；读不到按 0）。"""
    path = out_dir / "stats.json"
    if not path.is_file():
        return 0
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    if not isinstance(payload, Mapping):
        return 0
    group = payload.get("write")
    if not isinstance(group, Mapping):
        return 0
    try:
        return int(group.get("file_failed") or 0)
    except (TypeError, ValueError):
        return 0


def _failure_body(
    payload: Mapping[str, object],
    failures: Mapping[str, int],
    out_dir: pathlib.Path | None = None,
) -> List[str]:
    """⑥ 失败态清单：六类终态逐条摊开（只有 `unsupported` 进第 1 道闸门）。

    每类明细改走 `_section_body()` 外置（`lists/failed-<status>.txt`）。
    实测里 `translate_failed` / `rejected` 各能上千条，全内联是这个段最容易撑爆报告的
    地方；段头 `### rejected（1234）` 里的数字仍是**全量**。
    """
    body: List[str] = [
        "四类失败态（`rejected` / `translate_failed` / `ref_mismatch` / `syntax_bad`）"
        "计入两段达标判定；`capacity_rejected` 属容量类拒收，**不计入**达标判定"
        "（另见「需人工裁剪」行），明细在此照列；`unsupported` 只在此列出。",
        "",
    ]
    rows = list(payload["entries"])  # type: ignore[index]
    for name in FAILURE_STATUSES:
        picked = [entry for entry in rows if str(entry.get("status") or "") == name]
        body.extend([f"### {name}（{len(picked)}）", ""])
        body.extend(
            _section_body(picked, out_dir, f"failed-{name}", render=_failure_line)
        )
        body.append("")
    # 停派工：同因失败到上限的条目仍在这几类失败态里（状态没被改），但光看「N 条失败」
    # 会让人继续重发 —— 而重发正是它们不动的唯一原因。这一行把出口指出来。
    if out_dir is not None:
        stalled = _stalled_rows(out_dir)
        if stalled:
            body.extend(
                [
                    f"其中 **{len(stalled)} 条已连续 2 轮同因失败**，`translate` 已停止派发"
                    f"（重发零收益）：见 `lists/{STALLED_FILE}`。处置只有两条 ——"
                    "换路线（改载体 / 手工写回）或人工裁决，别继续重跑。",
                    "",
                ]
            )
    return body


def _stalled_rows(out_dir: pathlib.Path) -> List[List[str]]:
    """读 `lists/stalled.tsv`（`translate` 每轮重写，无停派工条目即不存在）。"""
    path = pathlib.Path(out_dir) / "lists" / STALLED_FILE
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    return [
        line.split("\t")
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def _failure_line(entry: object) -> str:
    """失败态明细行（与旧版逐字节一致）。"""
    item = entry if isinstance(entry, Mapping) else {}
    return (
        f"- `{item.get('uid')}` {_cell(item.get('original'))!r}"
        f"（{item.get('source_file')} · {item.get('field_path')}"
        f" · why={item.get('why')}）"
    )


#: 除失败态外，还视作「运行时会被英文覆盖」风险的两态。
#: `todo` = 命令侧还没翻；`idle_pending` = 空转待人工 —— 两者都不是失败态
#: （`FAILED_STATUSES` 不收），但对「命令会整面盖英文」这件事同样致命。
RUNTIME_OVERRIDE_EXTRA_STATUSES: frozenset = frozenset({"todo", "idle_pending"})


def _runtime_override_rows(payload: Mapping[str, object]) -> List[dict]:
    """「运行时会被英文覆盖」的命中行（**只报不改**）。

    取 `scan.runtime_override_map()`（命令侧文本 → 静态牌位置的唯一实现），
    对命令侧再筛状态：`status ∈ FAILED_STATUSES ∪ {todo, idle_pending}`，
    且该文本确实也出现在静态 `front_text.messages` 里 —— 两个条件缺一不可。
    每行一个**去重后的文本值**（按「N 个去重值」口径）。
    """
    mapping = scan.runtime_override_map(payload)
    risky = set(FAILED_STATUSES) | RUNTIME_OVERRIDE_EXTRA_STATUSES
    rows: List[dict] = []
    for text in sorted(mapping):
        info = mapping[text]
        commands = [
            item for item in info["commands"] if str(item.get("status") or "") in risky
        ]
        if not commands or not info["static"]:
            continue
        rows.append({"text": text, "commands": commands, "static": info["static"]})
    return rows


def _runtime_override_body(rows: Sequence[Mapping[str, object]]) -> List[str]:
    """运行时覆盖段正文。每行：文本 ← 命令条目（状态、来源） ↔ 静态牌位置。"""
    if not rows:
        return ["无"]
    body: List[str] = [
        "判据：命令侧条目（`cmd_snbt` / `line_key`，命令文本含 front_text+messages /"
        " written_book_content+pages / click_event）状态属失败态 ∪ {todo, idle_pending}，"
        "且其文本也出现在静态 `front_text.messages` 里 —— 玩家触发该命令时，"
        "牌子 / 书会被英文整面盖回去。**只报不改**："
        "修复须改命令侧源行后重扫，本工具不动这些命令。",
        "",
    ]
    for row in rows:
        commands = "；".join(
            f"`{item['uid']}`（{item['status']}，{item['source_file']}）"
            for item in row["commands"]
        )
        static = "；".join(
            f"`{item['source_file']}` {item['field_path']}" for item in row["static"]
        )
        body.append(f"- 「{_clip(str(row['text']))}」 ← {commands} ↔ 静态牌 {static}")
    return body


def _export_unsupported(out_dir: pathlib.Path, payload: Mapping[str, object]) -> int:
    """「必须可导出 `unsupported` 清单」：写 `unsupported.tsv`（补表输入）。

    列口径面向「补 `registry` 条目」：`uid` / `source_file` / `field_path` /
    `pattern`（`loc = null` 时原文首词即未认领的结构入口）/ `stable_key` / `original`。
    `stable_key` 取 `entries.json` 顶层 `stable_keys[uid]`（唯一口径，不重算）。
    制表符与换行在值内一律折成空格，保证 TSV 每行恰好六列。
    """
    rows = [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("status") or "") == "unsupported"
    ]
    stable_keys = payload.get("stable_keys")
    if not isinstance(stable_keys, Mapping):
        stable_keys = {}
    lines = ["uid\tsource_file\tfield_path\tpattern\tstable_key\toriginal"]
    for entry in rows:
        original = str(entry.get("original") or "")
        pattern = original.strip().split(None, 1)[0] if original.strip() else ""
        key = stable_keys.get(str(entry.get("uid")))
        lines.append(
            "\t".join(
                _tsv_cell(value)
                for value in (
                    entry.get("uid"),
                    entry.get("source_file"),
                    entry.get("field_path"),
                    pattern,
                    json.dumps(key, ensure_ascii=False) if key is not None else "",
                    original,
                )
            )
        )
    path = pathlib.Path(out_dir) / UNSUPPORTED_NAME
    path.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")
    return len(rows)


def _tsv_cell(value: object) -> str:
    """TSV 单元格：制表符 / 换行折成空格（否则列数会被值破坏）。"""
    if value is None:
        return ""
    return str(value).replace("\t", " ").replace("\r", " ").replace("\n", " ")


def _write_verify_stats(
    out_dir: pathlib.Path,
    payload: Mapping[str, object],
    counts: Mapping[str, int],
    failures: Mapping[str, int],
    elapsed: float | None = None,
) -> None:
    """`stats.json` 的 `verify` 段：记**验收时的观测值**（`set`，幂等）。

    `verify` 是只读阶段，不改条目状态 —— 所以本段记的是「此刻 `entries.json` 里各终态
    有多少条」，同一份 `entries.json` 重跑得到完全相同的值。`file_failed` /
    `scan_failed` 不在此重记（文件级事实，产出方是 `write` / `scan`）；本段观测 14 个键，
    其余 8 个键由 `scan` / `write` 产出（对照 `stats.COUNT_PRODUCERS`）。其中
    `audit_residual` / `rejects_now` / `stale_rejects` 三个键在 0 时也留痕 —— 0 是
    「读档一致、没有成立的拒收行」这个结论本身，不能整键消失。

    `protected_skipped` 取 `status = skipped` 的条数，与 `scan` 的
    `scan.protected_skipped` **同口径**（`scope:level-dat` / `scope:vanilla` 都是
    `skipped`）；`kept` 是另一类保护终态（边框 / 形状 / `exempt`），不在本键内 ——
    两段数字可直接对照，不引入第三套口径。
    """
    counter = stats.Stats()
    counter.set("verify", "entries", int(counts.get("entries", 0)))
    counter.set("verify", "todo", int(counts.get("still_english", 0)))
    counter.set("verify", "unsupported", _count_status(payload, "unsupported"))
    counter.set("verify", "version_exempt", _count_status(payload, "version_exempt"))
    counter.set("verify", "protected_skipped", _count_status(payload, "skipped"))
    for name in FIVE_FAILURES:
        counter.set("verify", name, int(failures.get(name, 0)))
    counter.set("verify", "written", _count_status(payload, "written"))
    # 残留审计（A 漏扫 + B 漏写）是 `verify` 的只读观测值
    counter.set("verify", "audit_residual", int(counts.get("audit_residual", 0)))
    # 拒收两轴：`rejects_now` 是验收门（非 0 即不达标），`stale_rejects` 是诊断值。
    counter.set("verify", "rejects_now", int(counts.get("rejects_now", 0)))
    counter.set("verify", "stale_rejects", int(counts.get("stale_rejects", 0)))
    # 逐本完整性缺口：`check` 的闸门凭据读它（> 0 ⇒ 上一轮写回有问题，凭据作废），
    # 所以它必须落在 `stats.json` 里，不能只活在报告正文。
    counter.set("verify", "book_gaps", int(counts.get("book_gaps", 0)))
    # 只替换 `verify` 段，其余段原样保留（`stats.merge()` 是唯一写入口）
    payload_stats = stats.merge(
        out_dir, "verify", counter.to_dict()["verify"], elapsed=elapsed
    )
    # 阶段收尾追加一行快照（`stats.verify.jsonl`）
    stats.snapshot(out_dir, "verify", payload_stats)


#: 条目已到这些状态 ⇒ 针对它的历史拒收行「已经不成立」。
#:
#: `rejects.json` 只由 `write` / `validate` 按阶段**整体替换**，而 `validate` 在
#: 「本轮 0 条 translated」时整段跳过（0 条候选 ≠ 0 条拒收）—— 于是人工 KEEP / 术语表
#: identity 行把条目改判成 `kept` 之后，旧拒收行仍躺在表里，`rejects_now` 照样 >0，
#: 判定永远不达标。这组状态就是「这条已经有人给出结论了」。
_ACTIVE_REJECT_SETTLED = frozenset({"kept", "skipped", "written", "written_noop"})


def _active_rejects(
    rows: Sequence[Mapping[str, object]], payload: Mapping[str, object]
) -> List[dict]:
    """从 `rejects.json` 的行里剔掉**已过期**的那些。

    判据：行内**全部** uid 的当前状态都已在 `_ACTIVE_REJECT_SETTLED` 里 ⇒ 过期。
    组级汇总行（`uid` 是 `list[str]`）只要有一个成员还没结论就整行保留 —— 那条
    拒收仍然指向一个待处理的槽。

    `why == MISJUDGE_WHY` 的行**不出现在返回值里**：口径写明「`rejects.json` 中
    属五类失败态的行为空（**行级体检误判的留痕行不算**）」。这类行对应的条目已被
    `apply` 放行写回（`status = written`），把它算进 `rejects_now` 等于用一条
    「曾判错过」的记录去拦达标 —— 而 `apply.py` 自己的注释就写着它「不该被当成
    失败来读」。

    **留痕本身一个字都不丢**：`_h1_misjudge_rows()` 直接读 `load_rejects()`，
    不经过本函数，报告「检查器误判（已放行）」段照旧列出每一条。
    """
    by_uid = {str(entry.get("uid")): entry for entry in payload["entries"]}  # type: ignore[index]
    active: List[dict] = []
    for row in rows:
        if str(row.get("why") or "") == MISJUDGE_WHY:
            continue
        uids = [str(uid) for uid in (row.get("uid") or [])]
        settled = bool(uids) and all(
            str(by_uid.get(uid, {}).get("status") or "") in _ACTIVE_REJECT_SETTLED
            for uid in uids
        )
        if settled:
            continue
        active.append(dict(row))
    return active


def _list_row_count(path: pathlib.Path) -> int:
    """数外置清单的数据行（`#` 注释与空行不算）。文件不存在按 0。"""
    target = pathlib.Path(path)
    if not target.is_file():
        return 0
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    return sum(1 for line in lines if line.strip() and not line.lstrip().startswith("#"))


def _count_status(payload: Mapping[str, object], status: str) -> int:
    """`entries.json` 里某终态的条数。"""
    return sum(
        1 for entry in payload["entries"] if str(entry.get("status") or "") == status
    )


#: 译文真的落到源里的终态（`agent-translations.jsonl` 的「已回填」口径）。
LANDED_STATUSES = ("written", "written_noop")


def _agent_ready(out_dir: pathlib.Path, payload: Mapping[str, object]) -> dict:
    """`lists/agent-translations.jsonl` 里「已交出、还没落到源里」的译文条数。

    为什么单列这个数：译文修正层是**输入**（`SKILL.md` 写明「不能删」），可它此前
    在报告里完全不可见。本图事故的实际形状就是 —— 72 条译文已经写在清单里，
    但条目还停在 `translate_failed` / `todo`，报告照样只说「失败态 56、待翻 16」，
    没人看得出「译文其实已经有了，只差重跑 `translate` + `validate`」。
    `agent_ready` 就是这句话的机器可读版本：**0 才说明修正层没有未消化的输入**。

    只数「条目还在、且状态不是 `written*`」的 uid：清单是追加写的历史，
    早期已落地的行不该一直算作待办（实测 14234 条图里清单只有 72 行，
    但不是每张图都这么干净）。清单缺失 ⇒ 全 0（agent 路线根本没用过修正层）。
    """
    path = pathlib.Path(out_dir) / "lists" / "agent-translations.jsonl"
    result = {"count": 0, "rows": 0, "orphan": 0, "file": str(path.name)}
    if not path.is_file():
        return result
    by_uid = {
        str(entry.get("uid")): entry for entry in payload["entries"]  # type: ignore[index]
    }
    ready: Dict[str, str] = {}
    rows = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        rows += 1
        uid = str(row.get("uid") or "")
        translation = row.get("translation")
        if not uid or translation in (None, "", []):
            continue
        ready[uid] = uid
    result["rows"] = rows
    for uid in ready:
        entry = by_uid.get(uid)
        if entry is None:
            result["orphan"] += 1
            continue
        if str(entry.get("status") or "") not in LANDED_STATUSES:
            result["count"] += 1
    return result


# --------------------------------------------------------------------------
# D：写回三轴（定案口径，不得混）
# --------------------------------------------------------------------------


def _is_noop_entry(entry: Mapping[str, object]) -> bool:
    """该条是否「零字节空转」—— 译文与原文等价（两种等价形态都算）。

    ① `translation[0] == original`（逐字相同，`NOOP_SAME_BYTES`）；
    ② `original` 为空白**且** `translation[0]` 是 `None` / `""` —— 空槽清空：
       源里本就没有字符，译文写成 `[null]` 也是零字节变更（实测 521 条 `written_noop`
       全是这一形态，旧判据认不出，于是「空转累计」印 0、同一批又被算进「真实字节
       变更」（虚报 521）—— 两个口径同时错）。

    这是**报告侧**的兜底判据（旧产物没有 `write.accepted_noop` 时用它现算）；
    正常路径直接读 `status == "written_noop"`（写回侧已判过，不重复判）。
    四个消费点：`_verify_entries`（剔除「已翻」）、`_idle_tiers`（分档）、`_write_axes`
    （分账）、`_byte_mismatch_uids`（跳过字节比对 —— 空槽期望值本就是空串，等价）。
    """
    translation = entry.get("translation")
    if not isinstance(translation, list) or not translation:
        return False
    head = translation[0]
    if head == str(entry.get("original") or ""):
        return True
    if not str(entry.get("original") or "").strip() and head in (None, ""):
        return True
    return False


def _read_stats_group(out_dir: pathlib.Path, phase: str) -> Mapping[str, object]:
    """读 `stats.json` 的某阶段分组（读不到按空对象，不猜）。"""
    path = pathlib.Path(out_dir) / "stats.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, Mapping):
        return {}
    group = payload.get(phase)
    return group if isinstance(group, Mapping) else {}


def _int_of(value: object) -> int:
    """把 stats 里的值读成 int（非法按 0）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _write_axes(out_dir: pathlib.Path, payload: Mapping[str, object]) -> dict:
    """D 的三轴取数 —— **唯一实现**，报告抬头与摘要表都从这里读。

    | 轴 | 取数 | 语义 |
    | --- | --- | --- |
    | verify 轴 | `status == "written"` 的条数 | 验收观测值：含历史累计与空转，**不是**覆盖率 |
    | write 轴 | `status == "written"` 的条数 | 唯一干净的覆盖率轴（真实字节变更） |
    | 零字节变更 | `status == "written_noop"` 的条数 | 写回层实测「字节没变」，**不是**已翻 |
    | 其中形态类 | 上者里 `_is_noop_entry()` 为真 | 译文与原文等价（含空槽清空） |
    | 其中源值类 | 上者减形态类 | 源里本已是目标值（英文副本盖回、语言键同值等） |

    **按状态计数，不按「译文==原文」现算**：实测 521 条 `written_noop` 是
    「原文本就空 + `[None]`」，旧算法认不出来 ⇒ 空转印 0，同一批又被算进「真实字节
    变更 2,412」（虚报 521）。现在 write 轴只数 `written`，空转只数 `written_noop`，
    两条互斥且加总恒等于写回层统计的 2,412。

    **三轴恒从 `entries.json` 算，不从 `stats` 取**：`stats.write` 记的是
    **最后一次** `write` 调用的增量，`entries.json` 才是**累计**。以前「stats 有
    `accepted_noop` 键就整体读 stats」，只要最后一次同时有 written 和 noop，报告就会
    把「最后一次的 9 条」当成「累计 704 条」印出去（那一轮恰好最后一次 `accepted_noop`
    为 0 被零键过滤吃掉，才碰巧落到 entries 兜底）。

    `last_run` 仍读 `stats.write`（连带段内 `ran_at`），**只作旁注、不得顶替累计**。
    """
    rows = list(payload["entries"])  # type: ignore[index]
    verify_written = sum(1 for entry in rows if str(entry.get("status") or "") == "written")
    written_rows = [
        entry
        for entry in rows
        if str(entry.get("status") or "") in ("written", "written_noop")
    ]
    noop_rows = [entry for entry in written_rows if str(entry.get("status") or "") == "written_noop"]
    noop_shape = sum(1 for entry in noop_rows if _is_noop_entry(entry))

    group = _read_stats_group(out_dir, "write")
    last_run = None
    if group:
        last_run = {
            "written": _int_of(group.get("written")),
            "noop": _int_of(group.get("accepted_noop")),
            "ran_at": str(group.get(stats.RAN_AT_KEY) or ""),
        }
    return {
        "verify": verify_written,
        "write": verify_written,
        "noop": len(noop_rows),
        "noop_shape": noop_shape,
        "noop_source": len(noop_rows) - noop_shape,
        "source": "entries",
        "cumulative": len(written_rows),
        "last_run": last_run,
    }


def _write_axis_line(axes: Mapping[str, object]) -> str:
    """抬头里的「write 轴」那一行：**累计为主，最后一次只作旁注**。

    单列成函数是为了让用例能直接断言文案（数值对了但话说不清，读的人照样会把
    「最后一次 9 条」当成「累计 704 条」）。
    """
    last = axes.get("last_run")
    detail = (
        f"；最后一次 `write` 调用另记 {last['written']:,} 条"  # type: ignore[index]
        f" / 零字节变更 {last['noop']:,} 条"  # type: ignore[index]
        f"（{last['ran_at'] or '无时间戳'}）—— **不得顶替累计**）"  # type: ignore[index]
        if last
        else "；`stats.json` 无 `write` 段 ⇒ 本轮没跑写回）"
    )
    return (
        f"  - write 轴（**累计**，取自 `entries.json`）= {axes['write']:,}"
        "（真实字节变更条数 = **唯一干净的覆盖率轴**；"
        f"`written`+`written_noop` 合计 {axes['cumulative']:,}" + detail
    )


def _idle_tiers(payload: Mapping[str, object]) -> dict:
    """把「零字节空转」按 `classify.idle_shape()` 重新分层（各档条数 + 待人工明细）。

    只对**空转条目**跑（实测 6,673 条，秒级），不碰其余 16 万条。
    `reject` / `idle_pending` 两档是「该翻未翻」的输入（独立验收门）。
    """
    tally = {classify.IDLE_KEPT: 0, classify.IDLE_REJECT: 0, classify.IDLE_PENDING: 0}
    pending_rows: List[dict] = []
    for entry in payload["entries"]:  # type: ignore[index]
        status = str(entry.get("status") or "")
        if status not in ("written", "written_noop"):
            continue
        if not _is_noop_entry(entry):
            continue
        loc = entry.get("loc")
        loc_type = str(loc.get("type") or "") if isinstance(loc, Mapping) else ""
        verdict, _why = classify.idle_shape(
            str(entry.get("original") or ""), str(entry.get("field_path") or ""), loc_type
        )
        tally[verdict] = tally.get(verdict, 0) + 1
        if verdict == classify.IDLE_PENDING:
            pending_rows.append(entry)
    return {
        "kept": tally[classify.IDLE_KEPT],
        "reject": tally[classify.IDLE_REJECT],
        "idle_pending": tally[classify.IDLE_PENDING],
        "noop_total": sum(tally.values()),
        "pending_rows": pending_rows,
    }


def _idle_body(payload: Mapping[str, object], tiers: Mapping[str, object],
               out_dir: pathlib.Path) -> List[str]:
    """D：`report.md` 的「零字节变更」独立段（明细走这一段，不再混进「已翻」）。"""
    body: List[str] = [
        "判据：译文与原文**逐字节等价**（`translation[0] == original`，或原文为空白而译文为"
        "`null`/空串 —— 空槽清空）⇒ 源文件零字节变更，`status = written_noop`。"
        "**它们不是「已翻」**：一条也没产生新字符。",
        "",
        "**边界**：只差大小写 / 全半角 / 尾部标点的改写**不算**零字节变更（字节确实变了），"
        "但它也没翻 —— `validate` 按 V5 空转拒收（`rejects.json`）。两处口径因此不会打架："
        "本段只列真正零字节的条目，那批改写在拒收一侧。",
        "",
        "| 形状分档（`classify.idle_shape`） | 条数 | 处置 |",
        "| --- | --- | --- |",
        f"| (a) 合法保留（内部 ID / `LastOutput` / 符号 / 品牌缩写 / 空槽） | {tiers['kept']} | 不算缺陷 |",
        f"| (b) 该翻未翻（方括号 UI / 全大写牌面词 / 人名） | {tiers['reject']} | 计入验收门 |",
        f"| (c) 待人工裁决（自由文本） | {tiers['idle_pending']} | 计入验收门，逐条列在下面 |",
        f"| 合计 | {tiers['noop_total']} | |",
        "",
        "「(a) 合法保留」这一档在 `classify` 阶段就已经是 `kept`，**永远到不了** V5 —— "
        "这是 800 条引号 ID 与 129 条驼峰不被误杀的结构性保证。",
        "",
        f"### (c) 待人工裁决（{tiers['idle_pending']}）",
        "",
    ]
    body.extend(_section_body(list(tiers["pending_rows"]), out_dir, "idle-pending"))
    return body



def _command_health(root: str) -> List[dict]:
    """「全图命令体检（1，只读）」：对**全部命令文件与 NBT 命令槽**跑一次 `cmd_issue`。

    与写回自检的分工：那边只验本次重建的行，本项验**全量现状** —— 本次一个字节没碰的文件
    也要查，那些文件根本没有条目（无可译文本）。只读：不改 `entries.json`、不写回。
    """
    problems: List[dict] = []
    try:
        source_list = list(sources.iter_sources(root))
    except sources.SourcesError:
        return problems
    for source in source_list:
        if source.file_kind == "mcfunction":
            try:
                lines = source.read_bytes().decode("utf-8", "replace").splitlines()
            except OSError:
                continue
            for line_no, line in enumerate(lines, start=1):
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                issues = cmdkit.cmd_issue(line)
                if issues:
                    problems.append(
                        {"source_file": source.rel, "line": line_no, "issues": issues}
                    )
            continue
        if source.file_kind not in ("mca", "level_dat", "nbt", "dat"):
            continue
        try:
            result = detect.detect_file(source, "any")
        except Exception:  # noqa: BLE001 - 只读体检，任何解析失败都不影响验收
            continue
        seen = set()
        for entry in result["entries"]:
            component = entry.get("original_component")
            if not component or component in seen:
                continue
            seen.add(component)
            issues = cmdkit.cmd_issue(str(component))
            if issues:
                problems.append(
                    {"source_file": source.rel, "line": None, "issues": issues}
                )
    return problems


def _e11_body(problems: Sequence[Mapping[str, object]]) -> List[str]:
    if not problems:
        return ["无（全量 `cmd_issue` 五类均为空）"]
    body: List[str] = []
    for item in problems:
        where = item.get("source_file")
        if item.get("line") is not None:
            where = f"{where} 第 {item['line']} 行"
        body.append(f"- {where}：{'；'.join(str(issue) for issue in item['issues'])}")
    return body


#: 可视化文字素材清单的判据（**只看路径**，不做 OCR、不判是否含英文、不进翻译流水线）。
VISUAL_PNG_SUFFIX = ".png"
#: 字体相关的两个目录特征：`assets/<ns>/font/*.json`（provider 引用）与
#: `assets/<ns>/textures/font/*`（字形图 / 位图字体）。
VISUAL_FONT_HINTS = ("/font/", "/textures/font/")
#: 附录里每类最多列多少条路径（实测 PNG 可能上百张，全量列会把 report.md 撑爆）。
VISUAL_LIST_CAP = 60
#: 「按目录归组」表格最多列多少行。
VISUAL_TABLE_CAP = 30


def _visual_kind_of(rel: str) -> str | None:
    """把一条相对路径判成 `"png"` / `"font"` / `None`。"""
    lower = rel.lower()
    if lower.endswith(VISUAL_PNG_SUFFIX):
        return "png"
    if any(hint in lower for hint in VISUAL_FONT_HINTS):
        return "font"
    return None


def _visual_dir_of(rel: str) -> str:
    """路径的目录部分；zip 内的条目保留 `<zip 名>：` 前缀，便于人直接去翻包。"""
    head, _sep, _tail = rel.rpartition("/")
    return head or "."


def _visual_text_assets(root: str) -> dict:
    """扫「可视化文字素材」并归组 —— `{"png": [...], "font": [...], "zips": n}`。

    来源两处（都只读）：

    * 存档 / 资源包目录里落地的 `assets/**`（`os.walk` 只在目录名恰为 `assets` 时下钻，
      不遍历整个存档，避免拖慢 `verify`）；
    * `resourcepacks/*.zip` 的 `namelist()`（zip 内的路径加 `包名：` 前缀）。

    刻意**不**做的事：OCR、判断贴图里有没有英文、把 PNG 建条目。贴图上的字（标题图 /
    期刊插图 / 说明板）机器判不了，这份清单的唯一用途是「翻完不再被问『图里那块英文呢』」。
    """
    png: List[str] = []
    font: List[str] = []
    zips = 0
    base = pathlib.Path(root)
    if not base.is_dir():
        return {"png": png, "font": font, "zips": zips}

    for dirpath, dirnames, filenames in os.walk(str(base)):
        if pathlib.Path(dirpath).name != "assets":
            continue
        dirnames.sort()
        for name in sorted(filenames):
            try:
                rel = (pathlib.Path(dirpath) / name).relative_to(base).as_posix()
            except ValueError:  # 理论上不会发生；符号链接指到外面时兜一下
                continue
            kind = _visual_kind_of(rel)
            if kind == "png":
                png.append(rel)
            elif kind == "font":
                font.append(rel)

    for zip_path in sorted((base / "resourcepacks").glob("*.zip")):
        zips += 1
        try:
            with zipfile.ZipFile(zip_path) as archive:
                names = sorted(archive.namelist())
        except (OSError, zipfile.BadZipFile):
            continue
        prefix = zip_path.relative_to(base).as_posix()
        for name in names:
            if name.endswith("/"):
                continue
            kind = _visual_kind_of(name)
            if kind == "png":
                png.append(f"{prefix}::{name}")
            elif kind == "font":
                font.append(f"{prefix}::{name}")

    return {"png": png, "font": font, "zips": zips}


def _visual_body(assets: Mapping[str, object]) -> List[str]:
    """`report.md` 附录正文（数量 + 按目录归组 + 路径清单）。"""
    png = [str(item) for item in assets.get("png") or []]  # type: ignore[union-attr]
    font = [str(item) for item in assets.get("font") or []]  # type: ignore[union-attr]
    zips = int(assets.get("zips") or 0)
    counts: Dict[str, Dict[str, int]] = {}
    for rel in png:
        counts.setdefault(_visual_dir_of(rel), {"png": 0, "font": 0})["png"] += 1
    for rel in font:
        counts.setdefault(_visual_dir_of(rel), {"png": 0, "font": 0})["font"] += 1

    body: List[str] = [
        "**只看路径**的可视化文字素材清单 —— 不做 OCR、不判是否含英文，"
        "也**不进**翻译流水线（贴图上的字只能人工核对）。",
        "",
        f"- PNG：{len(png)} 张，分布在 {len(counts)} 个目录；其余 `resourcepacks/*.zip` {zips} 个",
        f"- 字体 provider / 字形图：{len(font)} 个",
    ]
    if not png and not font:
        body.append("- 本图未发现 `assets/**` 下的 PNG / 字体素材（或资源包不是 zip 形态）")
        return body

    body.extend(["", "### 按目录归组", "", "| 目录 | PNG | 字体 |", "| --- | --- | --- |"])
    rows = sorted(counts.items(), key=lambda item: (-(item[1]["png"] + item[1]["font"]), item[0]))
    for name, number in rows[:VISUAL_TABLE_CAP]:
        body.append(f"| `{name}` | {number['png']} | {number['font']} |")
    if len(rows) > VISUAL_TABLE_CAP:
        body.append(f"| …其余 {len(rows) - VISUAL_TABLE_CAP} 个目录省略 | | |")

    for title, items in (("PNG 路径", png), ("字体 / 字形路径", font)):
        body.extend(["", f"### {title}（{len(items)}）", ""])
        if not items:
            body.append("无")
            continue
        for rel in items[:VISUAL_LIST_CAP]:
            body.append(f"- `{rel}`")
        if len(items) > VISUAL_LIST_CAP:
            body.append(f"- …其余 {len(items) - VISUAL_LIST_CAP} 条省略")
    return body


def _full_status(
    counts: Mapping[str, int],
    failures: Mapping[str, int],
    empty_input: bool,
) -> Tuple[bool, List[str]]:
    """全量段：`该翻未翻 = 0` **且** `GATING_FAILURES` 那四类失败态全为 0 才算达标。

    为什么不是「五类」：`capacity_rejected`（牌子超宽 / 成书拆页超 100 页）是**结构性
    无解**的容量类拒收，单列一行、照实上报，但**不进**达标判定（见 `GATING_FAILURES`
    与 `CAPACITY_BLOCKED` 的注释）。把它算进来，任何一张有超宽牌的图都永远不会达标。

    另外 `book_gaps = 0`：拆页写回的书必须能逐字拼回译文
    （「绝不丢字」是不可妥协项）。它和 `missing` **同级** —— 溢出页丢了一片字，
    「该翻未翻」照样是 0，只有这道判据能看见。
    """
    lines: List[str] = []
    ok = True
    if empty_input:
        lines.append("- 空输入：无可译文本，本段按 0 条计")
    # 两个名字必须分清 —— `missing` 是「有译文但与源里现值不符」的明细，
    # 验收门是 `should_translate`（在下面单列）。同一个词指两个集合是历史上的根因。
    for name, label in (
        ("missing", "missing（已识别未翻明细）"),
        ("still_english", "still_english（已派发未翻）"),
    ):
        value = int(counts.get(name, 0))
        lines.append(f"- {label} = {value}")
        ok = ok and value == 0
    book_gaps = int(counts.get("book_gaps", 0))
    lines.append(f"- book_gaps = {book_gaps}（逐本完整性：拆页后逐字拼回必须等于译文）")
    ok = ok and book_gaps == 0
    # 判定只用 `GATING_FAILURES`：`capacity_rejected` 属「不可修复项另计」，
    # 不进达标判定（它另有专行，条数照实上报）。
    for name in GATING_FAILURES:
        value = int(failures.get(name, 0))
        lines.append(f"- {name} = {value}")
        ok = ok and value == 0
    lines.append(f"- 判定：{'达标' if ok else '不达标'}（统计范围＝全量 `entries.json`）")
    return ok, lines


def _byte_mismatch_uids(
    inside: Sequence[Mapping[str, object]], reader: apply.Reader
) -> List[str]:
    """重放集合里「状态说写完了、但源里的字节不是译文」的 uid。

    为什么要单独一列：`written` 只是 `write` 阶段**自己**打的标。它之后源文件仍可能
    没真正带上译文（写回被回滚、用户手动改回、同组其它条目把它顶掉），这时重放段
    计入判定的那几类失败态全是 0、`非 written` 也是 0 —— 老口径照样报「达标」。
    这一列把「文件里到底是不是译文」接进判定：**集合内为 0 才算达标**。

    读不到（`ApplyError`）也算不符：那说明该条的内容确实不在源里，正是要报的东西。
    """
    bad: List[str] = []
    for entry in inside:
        translation = entry.get("translation")
        if not isinstance(translation, list) or not translation:
            continue  # 没译文（todo / 拒收）⇒ 不在「字节不符」的口径里
        if _is_noop_entry(entry):
            continue  # 译文 == 原文：源里本就该是原文，比对是同义反复
        if entries.loc_type(entry) not in apply.SUPPORTED_LOCS:
            continue
        try:
            current = reader.value_of(entry)
        except apply.ApplyError:
            bad.append(str(entry.get("uid")))
            continue
        if current == _expected(entry) or _lang_satisfied(entry, current):
            continue
        bad.append(str(entry.get("uid")))
    return bad


def _replay_status(
    payload: Mapping[str, object],
    replay: Mapping[str, object],
    reader: Optional[apply.Reader] = None,
) -> Tuple[bool, List[str]]:
    """重放段：**本次重放集合内**五类为 0，被扩展的同组条目全部 `written`，
    且**集合内字节不符为 0**（`written` 的标不算数，源里的字节才算）。
    """
    expanded = {str(uid) for uid in replay.get("expanded") or []}
    inside = [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry["uid"]) in expanded
    ]
    lines: List[str] = [
        f"- 重放 uid：{', '.join(str(uid) for uid in replay.get('uids') or [])}",
        f"- 被扩展的同组 uid（{len(expanded)} 条）：{', '.join(sorted(expanded)) or '（无）'}",
        f"- 起始阶段：{replay.get('start')}",
    ]
    ok = True
    # 同全量段：容量类拒收不进重放段判定。
    for name in GATING_FAILURES:
        value = sum(1 for entry in inside if str(entry.get("status")) == name)
        lines.append(f"- 集合内 {name} = {value}")
        ok = ok and value == 0
    not_written = [
        str(entry["uid"])
        for entry in inside
        # `written_noop` 也算「已写回」—— 重放一条译文==原文的条目，写回层零字节
        # 变更，但它确实走完了流程；把它算成「未完成」会让重放段永远不达标。
        if str(entry.get("status")) not in ("written", "written_noop")
    ]
    lines.append(f"- 集合内非 `written` 条目：{len(not_written)} 条")
    ok = ok and not not_written
    # 字节口径。`not_written` 看的是状态，这里看的是**源里的实际内容**。
    byte_bad = _byte_mismatch_uids(inside, reader) if reader is not None else []
    lines.append(
        f"- 集合内字节不符：{len(byte_bad)} 条"
        + (f"（{', '.join(byte_bad[:10])}）" if byte_bad else "")
        + "（源里的实际内容 ≠ 译文 ⇒ 写回没落到源上）"
    )
    ok = ok and not byte_bad
    others = sorted(
        {
            str(entry.get("group_id"))
            for entry in payload["entries"]  # type: ignore[index]
            if str(entry["uid"]) not in expanded
            and str(entry.get("status")) in FIVE_FAILURES
        }
    )
    lines.append(
        "- 其它 group 仍待处理："
        + (f"{len(others)} 组（{' / '.join(others[:5])}）" if others else "无")
    )
    lines.append(f"- 判定：{'达标' if ok else '不达标'}（统计范围＝本次重放集合）")
    return ok, lines


#: 单段最多**内联**多少条明细；超出的写进 `lists/<slug>.txt`。
#:
#: 实测的 `## 已翻` 有 5,000+ 行、`## 该翻未翻` 上千行 —— `report.md` 涨到 325 KB /
#: 2,544 行 / 36 段，被直接推到面板上根本读不动。而正文真正要回答的只有「有多少条、
#: 头几条长什么样」；**性质判完就该停**，剩下的全在清单里（`grep` / Excel 都行）。
#: 5 条足够看出「是正文还是署名」，200 条只是把清单复制了一遍。
INLINE_LIMIT = 5

#: 外置清单里单个字段最多保留多少字符（一行上万字符的原文会让 TSV 没法看）。
LIST_CELL_LIMIT = 200


def _clip(text: str, limit: int = LIST_CELL_LIMIT) -> str:
    """截断到 `limit` 字符，超出时以省略号收尾。"""
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _list_line(entry: Mapping[str, object]) -> str:
    """外置清单的一行：`uid<TAB>status<TAB>原文→译文<TAB>路径`。

    **原文 / 译文 / 路径一律走 `classify.escape_override()`**（与 `overrides.tsv` /
    `decisions.tsv` 同一条规则：`\\` `\\n` `\\r` `\\t` 写成两字符）。

    以前这里只把 `\\t` 换成空格、`\\n` 与 `\\r` 原样写进文件 —— 一条含换行的原文会把
    一行记录撑成多行（实测 Sonicraft 的 `lists/done.txt` 19,798 行里 7,564 行是折断的
    残行，同一个 uid 最多被写成 62 行）。同一仓库里两套 TSV 写出路径、两种转义口径，
    正是这个缺陷的根因；现在统一到既有唯一实现，不另写一份。
    """
    uid = str(entry.get("uid") or "")
    status = str(entry.get("status") or "")
    original = classify.escape_override(_clip(str(entry.get("original") or "")))
    expected = classify.escape_override(_clip(str(_expected(entry) or "")))
    where = classify.escape_override(
        _clip(f"{entry.get('source_file')} · {entry.get('field_path')}")
    )
    return f"{uid}\t{status}\t{original}→{expected}\t{where}"


#: 台账的 `kind` 取值与分区顺序（顺序 = 报告里那几段的先后）。
#:
#: 五段明细以前各写一份 `.txt`（`done` / `done-groups` / `by-design` /
#: `override-keep` / `keep-decided`），一份 `lists/` 里躺着五个「都是结论、都要复核」的
#: 文件，读者得先读五份 scope 头才知道谁是谁。并成一份后按 `kind` 分区，一份文件、
#: 一列来源，`awk -F'\t' '$1=="by-design"'` 就能取原来那一份。
LEDGER_KINDS: tuple = ("done", "done-group", "by-design", "override-keep", "keep-decided")

#: 台账的文件名（落 `lists/ledger.tsv`）。
LEDGER_SLUG = "ledger"

#: 台账的列说明（首部注释，与 `entries.LIST_SCOPES` 的 scope 头并列）。
LEDGER_COLUMNS = (
    "# 列：kind\tuid\tstatus\twhy\t摘要"
    "（条目级 = 原文首 200 字；组级 kind=done-group 时写组内条目数）"
)


def _ledger_line(kind: str, row: object) -> str:
    """台账一行：`kind<TAB>uid<TAB>status<TAB>why<TAB>摘要`。

    两种输入：
      * **条目**（映射）：`uid` / `status` / `why` / `original` 各取一列；
      * **组级行**（`translate` 交上来的 `<group_id>\t<条目数>` 字符串）：
        `uid` 列放 `group_id`，摘要列写「N 条」。

    转义与 `_list_line()` 同规则（`classify.escape_override()`）—— 一条含换行的原文
    会把一行记录撑成多行，这个坑在旧 `done.txt` 上已经踩过一次。
    """
    if isinstance(row, str):
        group_id, _, count = row.partition("\t")
        cells = [group_id, "done", "", f"{count} 条" if count else ""]
    else:
        item = row if isinstance(row, Mapping) else {}
        cells = [
            str(item.get("uid") or ""),
            str(item.get("status") or ""),
            str(item.get("why") or ""),
            str(item.get("original") or ""),
        ]
    return "\t".join([kind, *(classify.escape_override(_clip(cell)) for cell in cells)])


def publish_ledger(
    out_dir: pathlib.Path, groups: Mapping[str, Sequence[object]]
) -> pathlib.Path:
    """把若干 `kind` 的全部行写进 `lists/ledger.tsv`，返回该路径。

    同一份文件由**两个阶段**写：`translate` 落组级进度（`kind=done-group`，整份
    重算），`verify` 落四条条目级台账。因此写入口按 kind **整区替换**：

      * 本次给了的 kind ⇒ 整区换成新行（给空列表即清空该区 —— 上一轮的陈旧行
        留着就会跟报告段头的数字打架）；
      * 本次没给的 kind ⇒ 原样保留（别的阶段那一区不动）。

    **原子写**走 `sources.atomic_write_text()`：`entries.json` / 指纹早就在用同一份
    实现，台账没道理另开一条「半成品可见」的路径。
    """
    base = pathlib.Path(out_dir) / "lists"
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{LEDGER_SLUG}.tsv"
    order = {kind: index for index, kind in enumerate(LEDGER_KINDS)}
    kept: List[str] = []
    if path.is_file():
        for raw in path.read_text(encoding="utf-8").splitlines():
            if not raw or raw.startswith("#"):
                continue
            if raw.split("\t", 1)[0] in groups:
                continue
            kept.append(raw)
    fresh = [
        _ledger_line(kind, row)
        for kind in LEDGER_KINDS
        if kind in groups
        for row in groups[kind]
    ]
    if not kept and not fresh:
        # 一条都没有 ⇒ 上一轮那份整份都是陈旧件（段头会写「无」）。不清掉的话，
        # 「报告说没有」与「lists/ 里躺着几千行」会同时成立。
        path.unlink(missing_ok=True)
        return path
    # 稳定排序：同 kind 内保持调用方给的顺序（那是报告里的呈现顺序）。
    lines = sorted(kept + fresh, key=lambda line: order.get(line.split("\t", 1)[0], 99))
    header = [
        *entries.scope_header(LEDGER_SLUG),
        LEDGER_COLUMNS,
        "# 转义：各列里的 \\n \\r \\t \\\\ 写成两字符（与 overrides.tsv 同规则）",
        f"# kind 取值：{' / '.join(LEDGER_KINDS)}",
    ]
    sources.atomic_write_text(path, "\n".join([*header, *lines]) + "\n")
    return path


def _write_list(
    out_dir: pathlib.Path,
    slug: str,
    rows: Sequence[object],
    render: Optional[Callable[[object], str]] = None,
) -> pathlib.Path:
    """把超出内联上限的行写进 `out_dir/lists/<slug>.txt`，返回该路径。

    `render`：与内联侧**同一份**渲染函数 —— 外置文件里的每一行与它本来会内联
    的那一行逐字节相同（口径统一，不另生一套格式）。

    首行作用域注释由 `entries.scope_header()` 统一给（`residual-audit` /
    `mixed` 这类文件名看不出「条目级还是组级、判决还是待办」）。
    它只是 `#` 注释：`_list_row_count()` 与任何读清单的人都会跳过，
    数据行仍与内联行逐字节相同。

    已完成 / 保留这几段**不走这里**：它们并进 `lists/ledger.tsv`，见 `publish_ledger()`。
    """
    base = pathlib.Path(out_dir) / "lists"
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{slug}.txt"
    line_of: Callable[[object], str] = render if render is not None else _list_line
    body = "\n".join(line_of(entry) for entry in rows)
    header = list(entries.scope_header(slug))
    if render is None:
        # 只有 `_list_line`（条目级 TSV）才带转义规则。带自定义 `render` 的外置清单
        # （`gate-*` 的缺口明项等）不是 TSV、不做转义，写这句反而是错的承诺。
        header.append(
            "# 转义：原文与译文里的 \\n \\r \\t \\\\ 写成两字符"
            "（与 overrides.tsv / decisions.tsv 同规则）"
        )
    text = "\n".join([*header, body]) if body else "\n".join(header)
    path.write_text((text + "\n") if text else "", encoding="utf-8")
    return path


def _section_body(
    rows: Sequence[object],
    out_dir: pathlib.Path | None = None,
    slug: str = "",
    render: Optional[Callable[[object], str]] = None,
    ledger: str = "",
) -> List[str]:
    """某一段的正文（无行时写「无」）。

    段内最多内联 `INLINE_LIMIT` 条，其余写进 `out_dir/lists/<slug>.txt`，
    并在段尾补一行 `- …（其余 N 条见 lists/<slug>.txt）`。

    **数字仍按全量算**：段头 `## 已翻（5321）` 里的 5321 是总数，不是内联条数 ——
    报告首先要回答「有多少」，明细只是佐证。没给 `out_dir` / `slug` 时（自测与
    内部调用）也**不静默丢**：退化成一行「其余 N 条未内联」，让人知道被截了。

    `render` 让**别的段**（`check._gap_body` 的缺口明项、`report._failure_body`
    的失败态明细）复用同一条外置通路。以前它们各自循环 `for item in items: body.append(...)`
    —— 一份 5,000 条的缺口段就这样把报告撑爆，而库里已经有一个现成的「内联 + 外置」
    实现（口径只该有一份）。

    `ledger` 非空时本段**只读不写**：整份明细已经由 `publish_ledger()` 落进
    `lists/ledger.tsv`（按 `kind` 分区），这里不再各段各写一份 `.txt`，段尾也改成
    指向台账里对应的 `kind`。这样「报告里有几条」与「台账里有几行」永远同源。
    """
    if not rows:
        # 本段本轮**一条都没有** ⇒ 上一轮的同名外置文件是陈旧件。不清掉的话，
        # 「报告说这一段是空的」与「lists/ 里躺着几千行」会同时成立，
        # 读的人无法判断哪份才是当前。
        # 台账段没有自己的 `.txt`（旧的那几份由 `_drop_stale_lists()` 按 slug 表清），
        # 该区的行已由 `publish_ledger()` 整区替换过。
        if out_dir is not None and slug and not ledger:
            _list_path(pathlib.Path(out_dir), slug).unlink(missing_ok=True)
        return ["无"]
    line_of: Callable[[object], str] = render if render is not None else _entry_line
    body: List[str] = [line_of(entry) for entry in rows[:INLINE_LIMIT]]
    rest = list(rows[INLINE_LIMIT:])
    if not rest:
        # 本轮该段**全部内联** ⇒ 上一轮的同名外置文件已经是陈旧件，必须删掉。
        # 只在这一处删是不够的（`_write_list` 根本不会被调用），而 `rows` 全空时
        # 走的是更上面的 `return ["无"]` —— 两处都要清，否则「这段现在没有明细」
        # 这件事永远传不到磁盘上。
        if ledger:
            body.append(f"- 全部 {len(rows)} 条见 lists/{LEDGER_SLUG}.tsv（kind={ledger}）")
        elif out_dir is not None and slug:
            _list_path(pathlib.Path(out_dir), slug).unlink(missing_ok=True)
        return body
    if ledger:
        body.append(
            f"- …（其余 {len(rest)} 条见 lists/{LEDGER_SLUG}.tsv（kind={ledger}））"
        )
    elif out_dir is not None and slug:
        # 条目段的外置文件仍是 TSV（`_list_line`：uid/status/原文→译文/路径，可直接
        # 用 Excel 打开）；给了 `render` 的其它段（缺口 / 失败态）沿用同一渲染，
        # 保证「外置的那一行」与「本来会内联的那一行」逐字节相同。
        path = _write_list(out_dir, slug, rest, render=render)
        body.append(f"- …（其余 {len(rest)} 条见 lists/{path.name}）")
    else:
        body.append(f"- …（其余 {len(rest)} 条未内联）")
    return body


def _entry_line(entry: object) -> str:
    """条目行（`_section_body` 的默认渲染，与旧版逐字节一致）。"""
    item = entry if isinstance(entry, Mapping) else {}
    return (
        f"- `{item.get('uid')}` [{item.get('status')}] "
        f"{_cell(item.get('original'))!r} → {_cell(_expected(item))!r}"
        f"（{item.get('source_file')} · {item.get('field_path')}）"
    )


#: `report.md` 的**体积预算**（超预算只告警，**不计入不达标**）。
#:
#: 「只告警」是**硬约束**，不是偷懒：报告是给人看的交付物，它的体积不改变「翻译做完了
#: 没有」这个事实。把人卡在「再删几条明细才能过关」上毫无意义 —— 真正的判据在
#: 「全量达标状态」段。用例 `case_report_size_budget` 就钉这一条（超预算时 `ok` 不变）。
REPORT_MAX_BYTES = 2 * 1024 * 1024

#: 块级明细上限：一个**连续明细块**内联超过这么多条、又没有外置指引行 ⇒ 违规。
#:
#: 为什么不能按段：一道缺口 5,394 项是**合法**的（每道闸门各自外置），三道 5,000 项的
#: 段共 600 多行也照样合法 —— 段级行数把它们判成超预算（不该报却报），而单道
#: 真产物 206 行 < 旧的 210 又漏报（该报不报）。两头都不准。
#:
#: 现在判的是「**一次外置块**里到底内联了多少条明细」：`_section_body()` 的结构保证
#: 内联 ≤ `INLINE_LIMIT` 并把其余写进 `lists/<slug>.txt`、段尾留一行指引。所以
#: 「一个连续明细块既超过上限、又**没有**指引行」就是唯一的违规形态（= 有人绕过了
#: 外置通路，直接往段里灌明细），这条判据正好只抓它。
#:
#: **故意不等于 `INLINE_LIMIT`**：`INLINE_LIMIT` 是「正文留几条样例」，可以随时调小；
#: 这条是「多到这个量级就是绕过外置」的体量红线。把两者绑在一起，调小样例数会让
#: 手写的十几条要点段（本来合规）全被判违规。
BLOCK_DETAIL_LIMIT = 200

#: 段尾那行指引的起始串（它也算 `- ` 开头，但**不是**明细，不能计入块内条数）。
_POINTER_PREFIX = "- …（其余"


#: 本版会写的外置清单 slug（`_section_body` 的 slug + 审计两段 + `entries.LIST_SCOPES`）。
#:
#: 用于 `lists/` 的**陈旧件清理**：上一轮跑出来的清单如果这一轮不再产出，它会安静地
#: 留在目录里，与这一轮的同名/异名文件混在一起。实测 Sonicraft 的 `lists/missing.txt`
#: （15:46）与 `lists/done.txt`（16:15）并存、16,367 个 uid 重叠，而报告说「已识别未翻 0」
#: —— 报告指向的清单与报告自己的数字不符。
#:
#: **为什么还要并入 `entries.LIST_SCOPES`**：清理的另一条判据是「首行以 `# scope:` 开头」，
#: 而 scope 头正是 `entries.scope_header()` 按 `LIST_SCOPES` 给的。曾经只列 `_section_body`
#: 的 slug，于是 `validate` / `translate` 写的那几份同样带 scope 头的清单
#: （`idle-pending` / `inferred-invisible` / `codename-keep-candidates` /
#: `mixed-residue` / `v5-keep-candidates`）被判成陈旧件删掉 ——
#: 一次 `verify` 就把 `validate` 刚写出的结论清单抹了，报告正文还指着它们说「见 …」。
#: `LIST_SCOPES` 的键是「本版仍会产出」的单一来源，并进来才不会两处各列一份而漂移。
CURRENT_LIST_SLUGS: frozenset = frozenset(
    {
        "missing",
        "still-english",
        "failed",
        "coupled",
        "fixed",
        "mixed",
        "residual-audit",
        "residual-manual",
        "residual-others",
    }
    # `LIST_SCOPES` 里有 `.tsv` 形态的键（`decisions` / `override-candidates` /
    # `keep-candidates` / `status`）：并进来零风险 —— 清理只碰 `.txt`，它们命中不到；
    # 而 `idle-pending` 这类同名的 `.tsv` + `.txt` 双形态正好被一并护住。
    | set(entries.LIST_SCOPES)
)

#: `lists/` 的**首行作用域标记**（`entries.scope_header()` 的第一行）。
#:
#: 清理只认「首行以它开头」的 `.txt` —— 这样人写的输入（`lists/keep-candidates.tsv`、
#: `lists/audit_allow.txt`、`lists/agent-dispatch/*`）即使也在 `lists/` 下也不会被误删。
SCOPE_MARKER = "# scope:"


def _list_path(out_dir: pathlib.Path, slug: str) -> pathlib.Path:
    """`lists/<slug>.txt` 的规范路径。"""
    return pathlib.Path(out_dir) / "lists" / f"{slug}.txt"


def _drop_stale_lists(out_dir: pathlib.Path, messages: List[str] | None = None) -> List[str]:
    """删掉 `lists/` 下**本版不再产出**的陈旧清单，返回被删文件名。

    判据三条同时满足才删（保守到只可能漏删、不会误删）：

    1. 在 `lists/` 目录下（不递归进 `agent-dispatch/`）；
    2. 后缀是 `.txt`（`.tsv` / `.jsonl` 一律不碰）；
    3. 首行以 `# scope:` 开头 —— 那是
       `_write_list()` 写出的清单的固定头，人写的输入不带这行。

    只在 `report.run()` 开头调用一次：清理是「本轮要重新产出这批文件」的前置，
    放在段正文之前，才不会把刚写出来的文件当陈旧件删掉。
    """
    directory = pathlib.Path(out_dir) / "lists"
    if not directory.is_dir():
        return []
    dropped: List[str] = []
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.suffix != ".txt":
            continue
        if path.stem in CURRENT_LIST_SLUGS:
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                first = handle.readline().strip()
        except OSError:
            continue
        if not first.startswith(SCOPE_MARKER):
            continue
        try:
            path.unlink()
        except OSError:
            continue
        dropped.append(path.name)
    if dropped and messages is not None:
        messages.append(
            f"清理陈旧外置清单 {len(dropped)} 份（本版不再产出）：{'、'.join(dropped[:6])}"
            + ("…" if len(dropped) > 6 else "")
        )
    return dropped


def report_budget(out_dir: str | pathlib.Path) -> dict:
    """量一份 `report.md`：总字节数 + 每段行数 + **超上限的内联明细块**。

    返回 `{"bytes", "sections": [(title, lines)], "over": [(title, details)], "ok"}`。
    `over` 里每一项是「某个**没有外置**的明细块内联了太多条」—— 见 `BLOCK_DETAIL_LIMIT`。
    文件不存在 ⇒ 全 0 / `ok=True`（没报告就没有超预算这回事）。
    """
    path = pathlib.Path(out_dir) / "report.md"
    if not path.is_file():
        return {"bytes": 0, "sections": [], "over": [], "ok": True}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {"bytes": 0, "sections": [], "over": [], "ok": True}
    sections: List[Tuple[str, int]] = []
    over: List[Tuple[str, int]] = []
    title: Optional[str] = None
    lines = 0
    #: 当前连续明细块的状态：(明细条数, 块内是否出现过指引行)。
    run_details = 0
    run_has_pointer = False
    run_title: Optional[str] = None

    def _close_run() -> None:
        nonlocal run_details, run_has_pointer, run_title
        if (
            run_title is not None
            and run_details > BLOCK_DETAIL_LIMIT
            and not run_has_pointer
        ):
            over.append((run_title, run_details))
        run_details = 0
        run_has_pointer = False
        run_title = None

    for line in text.splitlines():
        if line.startswith("## "):
            _close_run()
            if title is not None:
                sections.append((title, lines))
            title = line[3:].strip()
            lines = 1
            continue
        if title is not None:
            lines += 1
        if line.startswith("- "):
            if run_title is None:
                run_title = title or ""
            if line.startswith(_POINTER_PREFIX):
                run_has_pointer = True
            else:
                run_details += 1
        else:
            _close_run()
    _close_run()
    if title is not None:
        sections.append((title, lines))
    size = len(text.encode("utf-8"))
    return {
        "bytes": size,
        "sections": sections,
        "over": over,
        "ok": size <= REPORT_MAX_BYTES and not over,
    }


def budget_warnings(out_dir: str | pathlib.Path) -> List[str]:
    """超预算的**告警**行（调用方只往 `messages` 里加，绝不允许拿它改 `ok`）。"""
    info = report_budget(out_dir)
    lines: List[str] = []
    if int(info["bytes"]) > REPORT_MAX_BYTES:
        lines.append(
            f"report.md 体积 {int(info['bytes']) / 1024 / 1024:.2f} MB 超过预算 "
            f"{REPORT_MAX_BYTES // 1024 // 1024} MB（只告警，不计入不达标；"
            "明细已外置到 lists/，需要完整清单请直接读那里。"
            "若为历史产物，重跑 check / translate 会重写「未完成组」「闸门缺口清单」两段）"
        )
    for name, details in info["over"]:
        lines.append(
            f"报告段「{name}」有一块内联明细 {details} 条超过上限 {BLOCK_DETAIL_LIMIT} 条"
            "且未外置（只告警，不计入不达标；检查是不是绕过了 lists/ 外置通路）"
        )
    return lines


def merge_section(
    path: pathlib.Path,
    title: str,
    body: Sequence[str],
    heading: str | None = None,
    first: bool = False,
    legacy: Sequence[str] = (),
) -> None:
    """把 `## <title>` 段替换为 `body`；文件或段不存在则追加（`report.md` 合并口径）。

    `check` / `validate` / `verify` 各自只负责自己那几段，**不得重写**别人的段。
    段头允许带计数后缀（`## 拒收清单（3）`），匹配以 `## <title>` 为前缀，
    替换时用 `heading` 渲染实际段头 —— 这样同段不会被追加两次。

    `first=True`：新段插到**第一个 `## ` 之前**（抬头下面），用于「摘要」这类
    必须第一眼看到的段。旧段已存在时会被**搬**到最前（先删原位再插入），所以连跑两次
    报告的顺序是收敛的，不会一次前一次后。

    `legacy`：改段名时的旧名（如「空转」→「零字节变更」）。新名找不到而旧名还在时，
    就地替换那一块 —— 否则同一份 `report.md` 会同时留着旧名空段与新名段（改名前跑过的
    产物永远带着一段过期数据）。
    """
    target = pathlib.Path(path)
    existing = target.read_text(encoding="utf-8") if target.is_file() else ""
    lines = existing.splitlines()
    prefix = f"## {title}"
    rendered = heading or prefix

    def _matches(line: str, name: str) -> bool:
        head = f"## {name}"
        return line == head or line.startswith(head + "（") or line.startswith(head + "(")

    start = None
    for index, line in enumerate(lines):
        if _matches(line, title):
            start = index
            break
    if start is None:
        for alias in legacy:
            for index, line in enumerate(lines):
                if _matches(line, alias):
                    start = index
                    break
            if start is not None:
                break

    block = [rendered, ""]
    block.extend(body)

    if start is not None and first:
        # 已存在且要求置顶 ⇒ 先把旧块摘掉，按「不存在」重新插入（保证顺序收敛）。
        end = len(lines)
        for index in range(start + 1, len(lines)):
            if lines[index].startswith("## "):
                end = index
                break
        del lines[start:end]
        start = None

    if start is None:
        while lines and not lines[-1].strip():
            lines.pop()
        if first:
            index = next(
                (pos for pos, line in enumerate(lines) if line.startswith("## ")), len(lines)
            )
            head = lines[:index]
            tail = lines[index:]
            while head and not head[-1].strip():
                head.pop()
            merged = head + ([""] if head else []) + block
            if tail:
                merged = merged + [""] + tail
            lines = merged
        else:
            if lines:
                lines.append("")
            lines.extend(block)
    else:
        end = len(lines)
        for index in range(start + 1, len(lines)):
            if lines[index].startswith("## "):
                end = index
                break
        lines[start:end] = block + [""]
    try:
        target.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")
    except OSError as exc:
        # 段名进错误信息：报告有二十来段，只说「写文件失败」等于让人从头翻。
        raise apply.ApplyError(
            f"写报告段「{title}」失败：{target.name}（{exc.__class__.__name__}）"
        ) from exc


#: 段序：摘要 → 结论（全量达标 / 重放 / 工具缺陷）→ 阶段耗时 → 闸门缺口与提示 → 其余。
#:
#: 为什么要有这一张表：段是**各阶段各自 merge 进来的**，谁先跑谁在前 —— `check` 的
#: 闸门段因此排在全量达标状态之前，读者第一眼看到的是「哪道闸门过了」，而不是
#: 「翻译做完了没有」。实测一份 36 段的报告里，结论段排在第 28 位。
#: 表外的段按原相对顺序排在最后（新段不必登记也不会被丢掉）。
SECTION_ORDER = (
    "摘要",
    "全量达标状态",
    "本次重放集合状态",
    "工具缺陷",
    "阶段耗时",
    "闸门缺口清单",
    "闸门写回后不复检",
    "闸门提示",
)

#: 正文只有「无」时也**必须保留**的段：它们本身就是结论（「需人工裁剪 0 条」与
#: 「这一步没跑」是两件事，删掉段头就分不清了）。
#: 其余纯列举段在空轮次直接不渲染 —— 一份报告里挂七八个「无」只增加噪声，
#: 真实信息量为零。
KEEP_WHEN_EMPTY = frozenset(
    {
        "摘要",
        "全量达标状态",
        "本次重放集合状态",
        "工具缺陷",
        "阶段耗时",
        "闸门缺口清单",
        "闸门写回后不复检",
        "无可译文本",
    }
)

#: 空段折叠进摘要那一行的行首。**每次先删再写**：报告是增量合并的，不清掉就会
#: 一轮一轮地累积出十几行「本轮为 0」。
COLLAPSED_PREFIX = "- 本轮为 0、未单列："


def _split_sections(lines: Sequence[str]) -> Tuple[List[str], List[List[str]]]:
    """把 `report.md` 切成 `(抬头行, [[段头, 正文…], …])`，块尾空行一律剥掉。"""
    head: List[str] = []
    blocks: List[List[str]] = []
    for line in lines:
        if line.startswith("## "):
            blocks.append([line])
        elif blocks:
            blocks[-1].append(line)
        else:
            head.append(line)
    for block in blocks:
        while block and not block[-1].strip():
            block.pop()
    return head, blocks


def _section_title(block: Sequence[str]) -> str:
    """段头 `## 已翻（源内比对通过，5321）` ⇒ `已翻`（与 `merge_section` 同一匹配口径）。

    只剥**末尾**那一对括号：段名自身可以带括号（`## 已识别未翻（明细）（0）` 的名字是
    「已识别未翻（明细）」）。从第一个括号切会把名字削成「已识别未翻」，折叠进摘要
    之后就对不上任何段名了。
    """
    text = block[0][3:] if block and block[0].startswith("## ") else ""
    if text.endswith(("）", ")")):
        cut = max(text.rfind("（"), text.rfind("("))
        if cut > 0:
            text = text[:cut]
    return text.strip()


def _arrange_report(path: pathlib.Path) -> List[str]:
    """按 `SECTION_ORDER` 重排段序、折叠空段；返回被折叠的段名。

    **重排必须是幂等的**：报告每跑一轮 `verify` 就被读进来重写一次，排序若不收敛，
    同一份报告会一轮一个样。这里用「表内按表序、表外按原相对顺序」的稳定排序，
    同一个输入永远给出同一个输出。

    折叠只针对**纯列举段**（正文恰好一行「无」）：结论段在 `KEEP_WHEN_EMPTY` 里，
    一条都不删 —— 「本轮需人工裁剪 0 条」和「本轮没跑这一步」是两件事。
    """
    target = pathlib.Path(path)
    if not target.is_file():
        return []
    lines = target.read_text(encoding="utf-8").splitlines()
    head, blocks = _split_sections(lines)
    order = {name: index for index, name in enumerate(SECTION_ORDER)}

    kept: List[List[str]] = []
    dropped: List[str] = []
    for block in blocks:
        title = _section_title(block)
        body = [line for line in block[1:] if line.strip()]
        if title not in KEEP_WHEN_EMPTY and body == ["无"]:
            dropped.append(title)
            continue
        kept.append(block)

    present = {_section_title(block) for block in kept}
    # 折叠行要**收敛**：这一段本身是上一次跑出来的产物，读回来时若只按「这一轮新折叠
    # 了谁」重写，第二次跑就没有新折叠对象 ⇒ 行消失 ⇒ 同一份产物一轮一个样。
    # 所以名字取「上次记下的 ∪ 这次新折叠的」，再减掉已经重新出现的段。
    names: List[str] = []
    for block in kept:
        if _section_title(block) != "摘要":
            continue
        for line in block:
            if not line.startswith(COLLAPSED_PREFIX):
                continue
            for name in line[len(COLLAPSED_PREFIX) :].split("、"):
                name = name.strip()
                if name and name not in names:
                    names.append(name)
    for name in dropped:
        if name not in names:
            names.append(name)
    names = [name for name in names if name not in present]

    if names:
        note = f"{COLLAPSED_PREFIX}{'、'.join(names)}"
        for block in kept:
            if _section_title(block) != "摘要":
                continue
            # 先删旧行再追加，否则一轮加一行。删完还要剥掉它前面那行空行 ——
            # 留着的话下一轮会在同一位置再叠一行空行，文件就一轮长一行。
            block[:] = [line for line in block if not line.startswith(COLLAPSED_PREFIX)]
            while block and not block[-1].strip():
                block.pop()
            block.extend(["", note])
            break
    else:
        for block in kept:
            if _section_title(block) == "摘要":
                block[:] = [line for line in block if not line.startswith(COLLAPSED_PREFIX)]
                break

    ordered = sorted(
        enumerate(kept), key=lambda pair: (order.get(_section_title(pair[1]), len(order)), pair[0])
    )
    merged: List[str] = []
    if head:
        merged.extend(head)
        while merged and not merged[-1].strip():
            merged.pop()
    for _, block in ordered:
        if merged:
            merged.append("")
        merged.extend(block)
    target.write_text("\n".join(merged).rstrip("\n") + "\n", encoding="utf-8")
    return dropped


def write_header(path: pathlib.Path, header: Sequence[str]) -> None:
    """只替换 `## ` 之前的抬头（标题 + 输入 / 版本），已有各段原样保留。"""
    target = pathlib.Path(path)
    existing = target.read_text(encoding="utf-8") if target.is_file() else ""
    lines = existing.splitlines()
    start = next((index for index, line in enumerate(lines) if line.startswith("## ")), len(lines))
    tail = lines[start:]
    body = list(header)
    if tail:
        body.append("")
        body.extend(tail)
    target.write_text("\n".join(body).rstrip("\n") + "\n", encoding="utf-8")


def _counts_provenance(out_dir: pathlib.Path) -> str:
    """抬头「计数来源」：最近跑过的阶段段名 + 该段 `ran_at`。

    为什么要有这一行：正文里的每个数都来自 `stats.json` 的某个阶段段，而报告是
    **增量合并**的（上一轮的段还在）。不写来源时，「阶段 `validated` 却报全量达标」
    这种错配只能靠人猜是谁写的。数据时间同列，是因为 `stats` 段只在跑过时才更新 ——
    读到的可能是几小时前那一轮。
    """
    groups = stats.read_payload(out_dir)
    latest = ""
    ran_at = ""
    for phase in stats.PHASES:
        group = groups.get(phase) or {}
        value = str(group.get(stats.RAN_AT_KEY) or "")
        if value and value >= ran_at:  # ISO 时间串可直接比较
            ran_at = value
            latest = phase
    if not latest:
        return "- 计数来源：`stats.json` 尚无任何阶段段（本轮为手工调用或被裁剪的产物）"
    return f"- 计数来源：`stats.json` 的 `{latest}` 段 / 数据时间 `{ran_at}`"


def _write_chain_gap(counts: Mapping[str, object], out_dir: pathlib.Path) -> str:
    """「阶段链未到 `write`」时的抬头说明（空串 = 无缺口）。

    判据：已翻 `translated > 0`，但 `stats.json` 里**没有** `write` 段的收尾时刻
    （写回阶段没跑完整，或者只跑了 `--dry-run`）。这时报告里的「已翻」只是 validate
    轴的数字，用它下「达标」结论等于把两段范围混用。
    """
    groups = stats.read_payload(out_dir)
    write_group = groups.get("write") or {}
    if not isinstance(write_group, Mapping):
        write_group = {}
    if int(counts.get("translated") or 0) <= 0:
        return ""
    if write_group.get(stats.RAN_AT_KEY):
        return ""
    return (
        "- **阶段链未到 write**：`stats.json` 里没有完整的 `write` 段，本报告**不作达标结论**"
        "（已翻数字来自 validate 轴；先跑 `write` 与 `verify`，或看 `lists/status.tsv` 现状）"
    )

def _timing_body(out_dir: pathlib.Path) -> List[str]:
    """「阶段耗时」段正文（读 `stats.<阶段>.jsonl` 的全部行；一行 `elapsed` 都没有则省略）。

    为什么值得单列一段：`stats.json` 每段只留 `ran_at` 的时候，阶段耗时只能靠相邻两段
    相减，中间插了别的阶段就减错。实测 44 分钟的图里 `check` 占 18'32"（42%），
    却是翻 `at` 才发现 —— 问题不是没有数据，是数据不在一个能读的地方。

    **必须读 jsonl 而不是 `stats.json`**：后者按阶段只留最后一次运行，把它当合计就是
    拿末次冒充累计。实测 `check` 真实累计 438.9 s，旧实现印 82.8 s（低报 5.3 倍）——
    而「慢在哪」问的正是累计。三列口径各自写清：累计 / 运行次数 / 最后一次。

    `elapsed` 是**诊断量**：它不进任何闸门、不影响达标判定，只回答「慢在哪」。
    旧产物没有这个键 ⇒ 整段省略（不印一张空表）。
    """
    rows: List[str] = []
    total = 0.0
    for phase in stats.PHASES:
        history = stats.elapsed_history(out_dir, phase)
        if not history["runs"]:
            continue
        seconds = float(history["total"])
        total += seconds
        rows.append(
            f"| {phase} | {seconds:.1f} s | {history['runs']} | {history['last'] or '-'} |"
        )
    if not rows:
        return []
    body = [
        "墙钟耗时（`stats.<阶段>.jsonl` 逐行累计，**诊断量，不进任何判定**）：",
        "",
        "| 阶段 | 累计 | 运行次数 | 最后一次（UTC） |",
        "| --- | --- | --- | --- |",
    ]
    body.extend(rows)
    body.append(f"| **合计** | **{total:.1f} s** | — | — |")
    body.extend(
        [
            "",
            "口径：累计 = 该阶段**历次运行**之和（含中途失败前已耗的时间；同一阶段重跑不再"
            "覆盖）。只统计完整跑完并落了快照的阶段（`write --dry-run` 不落统计）。",
        ]
    )
    return body


def _summary_table(
    counts: Mapping[str, object],
    axes: Mapping[str, object],
    tiers: Mapping[str, object],
    failures: Mapping[str, object],
    vanilla_rows: Sequence[Mapping[str, object]],
    scan_failures: Sequence[Mapping[str, object]],
    file_failed: Mapping[str, object],
) -> List[str]:
    """摘要段的计数表（`## 摘要（计数）` 的正文）：只读参数、只产行。

    **口径**：这张表是「机器可读版本」—— 抬头那几段是给人读的，这里逐键一行，
    供对账脚本取数。因此**每个数都要带自己的名字**：`verify_axis_written`（状态计数）、
    `write_axis_written`（字节变更累计）、`write_last_run_written`（最后一次写回的增量）
    三个口径互不顶替，谁也不许省。
    """
    table: List[str] = [
        "| 项 | 数量 |",
        "| --- | --- |",
    ]
    for name in (
        "entries",
        "translated",
        "missing",
        "still_english",
        "todo_with_text",
        "todo_empty",
        "failed",
        "version_exempt",
        "cleared_slots",
        "unverified",
        "residual",
        "low_conf",
        "book_pages",
        "book_overflow",
        "book_translate_pages",
        "book_uncovered",
        "book_gaps",
    ):
        table.append(f"| {name} | {counts[name]} |")
    last_run = axes["last_run"]
    # D：三轴的机器可读版本（抬头是给人看的，这几个是给对账脚本看的）
    table.append(f"| write_axis_written | {counts['write_axis']} |")
    table.append(f"| write_axis_noop | {counts['noop']} |")
    table.append(f"| write_axis_noop_shape | {counts['noop_shape']} |")
    # 最后一次 `write` 调用的增量（只作旁注；上面的 write_axis_* 才是累计）
    table.append(
        f"| write_last_run_written | {last_run['written'] if last_run else '-'} |"
    )
    table.append(f"| write_last_run_noop | {last_run['noop'] if last_run else '-'} |")
    table.append(f"| verify_axis_written | {axes['verify']} |")
    table.append(f"| idle_pending | {counts['idle_pending']} |")
    table.append(f"| should_translate | {counts['should_translate']} |")
    # `rejects.json` 里「条目已改判 kept / 已落盘」的过期行（不计入有效拒收）
    table.append(f"| stale_rejects | {counts['stale_rejects']} |")
    # 同键别名本轮没抄到译文的槽（0 时不显示，免得空表占位）
    if counts.get("alias_unlanded"):
        table.append(f"| alias_unlanded | {counts['alias_unlanded']} |")
    # 修正层未消化的译文（0 时不显示；非 0 时它解释了「失败态 / 待翻」为何还能救）
    if counts.get("agent_ready"):
        table.append(f"| agent_ready | {counts['agent_ready']} |")
    table.append(f"| noop_idle_kept | {tiers['kept']} |")
    table.append(f"| noop_idle_reject | {tiers['reject']} |")
    table.append(f"| noop_idle_pending | {tiers['idle_pending']} |")
    for name in FIVE_FAILURES:
        table.append(f"| {name} | {failures[name]} |")
    # 单列一行，不新增 stats 计数键（进 protected_skipped，计数键不动）
    table.append(f"| scope:vanilla | {len(vanilla_rows)} |")
    table.append(f"| scan_failed | {len(scan_failures)} |")
    table.append(f"| file_failed | {file_failed['count']} |")
    # 去重后的命中文本个数（明细见「运行时会被英文覆盖」段）
    table.append(f"| runtime_override | {counts['runtime_override']} |")
    # 残留审计五桶（机器可读；`audit_residual = A + B`）
    table.append(f"| audit_missing | {counts['audit_missing']} |")
    table.append(f"| audit_unwritten | {counts['audit_unwritten']} |")
    table.append(f"| audit_allowed | {counts['audit_allowed']} |")
    table.append(f"| audit_decided | {counts['audit_decided']} |")
    table.append(f"| audit_unsettled | {counts['audit_unsettled']} |")
    table.append(f"| audit_residual | {counts['audit_residual']} |")
    return table


def _audit_block(
    root: str,
    payload: Mapping[str, object],
    out_dir: pathlib.Path,
    reader: "apply.Reader",
) -> Tuple[List[dict], Dict[str, int], Dict[str, int], int, str]:
    """残留审计（旁路）：跑一遍 `audit.audit()`，读不出来就降级成空结果 + 一句 message。

    返回 `(rows, counts, lang, allow_legacy, message)`；`message` 为空串表示审计跑成功。

    **为什么降级而不抛**：审计是第二条读档路径，只补洞、不是验收判据的唯一来源。
    源读不出来（IO 抖动、缺件）时若直接抛，一次读盘失败就会把「翻完了」判成
    「不达标」—— 那正是这条旁路最不该有的行为。降级后各项按 0 条计，另加一句
    message 让人知道「这次没跑」，而 `counts` 的形状与成功时一致（下游不用分支）。
    """
    try:
        # `reader` 已把全图的 region / chunk 树解析过一遍：审计复用这份内存，
        # 不再自己 `region.read()` + `nbt.parse()` 把整张图读第二遍。
        result = audit.audit(root, payload, out_dir, reader=reader)
    except audit.AuditError as exc:
        return (
            [],
            {"A": 0, "B": 0, "C": 0, "D": 0, "residual": 0, "lines": 0},
            {"files": 0, "keys": 0, "missing": 0, "same": 0},
            0,
            f"残留审计未跑（{exc}）；本项按 0 条计",
        )
    rows = list(result["rows"])
    counts = dict(result["counts"])
    lang = dict(result["lang"])
    # 旧两段格式的白名单行数：不生效但必须报出来（否则「写了没生效」无人知晓）。
    allow_legacy = int(result.get("allow_legacy") or 0)
    return rows, counts, lang, allow_legacy, ""


def _sections(ctx: Mapping[str, object]) -> None:
    """把本轮全部段合并进 `ctx["report_path"]`（`report.md.tmp`），**不**做原子替换。

    调用方（`run()`）负责 `os.replace()` —— 段构造中途抛错时旧 `report.md` 一个字节
    都不该动，这条事务语义留在唯一持有两个路径的那一层，读起来才不会割成两半。

    `ctx` 是「本轮已算好的一切」：`lines`（抬头）/ `table`（摘要表）/ `counts` /
    `payload` / `manifest` / 三轴与各类行集合。键名一律是原来 `run()` 里的局部变量名，
    所以任何一段要查「这个数从哪来」，按名字回去就能找到它的定义点。

    **段的顺序即交付物的顺序**：摘要置顶、阶段耗时紧随，其后按「已翻 → 零字节 →
    仍英文分类 → 残留 → 审计 → 低置信 → 固定条目 → 中英混排 → 代号/混排待裁决 →
    命令结构异常 → 失败态 → 运行时覆盖 → 未改写 → 解析失败 → 失败文件 → 已替换 →
    原版闸门 → 书本 → 全量达标 → 重放 → 命令体检 → 可视化素材 → 原文被清空告警」。
    增删段必须在这一条清单里同步，否则下一次读报告找不着段落。
    """
    _sections_summary(ctx)
    _sections_residual(ctx)
    _sections_diagnostic(ctx)
    _sections_tail(ctx)


def _sections_summary(ctx: Mapping[str, object]) -> None:
    """摘要与四条主清单：抬头、计数表、阶段耗时、已翻 / 明细 / 仍英文 / 失败态、零字节变更。

    「先看结论再看明细」的读法靠这一段的位置保证 —— 它必须最先写。
    """
    write_header(ctx["report_path"], ctx["lines"])
    # 摘要段**置顶**（`first=True`）。跑完一轮 `run` 之后 `report.md` 里先后有
    # `check` 的闸门段与 `verify` 的十几段明细，最先要看的是这张计数表与达标结论 ——
    # 让它沉在几千行明细之后等于没有。
    merge_section(ctx["report_path"], "摘要", ctx["table"], heading="## 摘要（计数）", first=True)
    # 阶段耗时紧贴摘要（慢在哪是这个报告最常被问的第二个问题）。
    # 旧产物没有 `elapsed` ⇒ 不写这一段（`_timing_body` 返回空表）。
    timing = _timing_body(ctx["out_dir"])
    if timing:
        merge_section(ctx["report_path"], "阶段耗时", timing, heading="## 阶段耗时")
    for title, rows, slug, ledger_kind in (
        # `已翻` 的明细并进台账（`kind=done`），其余三段各写各的 `.txt`。
        ("已翻", ctx["done"], "", "done"),
        # `missing` 与验收门（`should_translate`）**不是同一个集合**：
        # 前者是「有译文、但与源里现值不符」的明细（翻过却没落到源里），后者是
        # 「该翻未翻」的验收门。同名会让人以为是同一个数（CLI 一度打 23、报告门是 12）。
        ("已识别未翻（明细）", ctx["missing"], "missing", ""),
        ("仍英文", ctx["still_english"], "still-english", ""),
        ("失败态", ctx["failed"], "failed", ""),
    ):
        # D：`已翻` 的段头**必须点明它是什么**。以前就是一个孤立的「已翻（20,561）」，
        # 读者会当成「翻了多少条」；它其实是「译文在**当前源文件**里逐条比对通过」的条数
        # —— 与 `stats.verify.written`（状态计数）和 `stats.write.written`（字节变更）
        # 都不是同一个口径，所以三个数必须各自带名字（三个数必须各自带名字的原因）。
        heading = (
            f"## 已翻（源内比对通过，{len(rows)}）"
            if title == "已翻"
            else f"## {title}（{len(rows)}）"
        )
        merge_section(
            ctx["report_path"],
            title,
            _section_body(rows, ctx["out_dir"], slug, ledger=ledger_kind),
            heading=heading,
        )

    # D / E：零字节变更独立成段（明细走这里；它既不进「已翻」也不算「仍英文」）
    merge_section(
        ctx["report_path"],
        # 段名**不含括号**（`merge_section` 的匹配规则见「书本」段的注释）
        "零字节变更",
        _idle_body(ctx["payload"], ctx["tiers"], ctx["out_dir"]),
        heading=(
            f"## 零字节变更（译文==原文）（{ctx["tiers"]['noop_total']}）"
            f"：合法保留 {ctx["tiers"]['kept']} / 该翻未翻 {ctx["tiers"]['reject']}"
            f" / 待人工 {ctx["tiers"]['idle_pending']}"
        ),
        legacy=("空转",),
    )


def _sections_residual(ctx: Mapping[str, object]) -> None:
    """仍英文分类（含推断不可见 / 人工保留 / 耦合）、残留英文、残留审计、低置信。

   这一组都回答「还有哪些英文留着、为什么」，与「翻了多少」分账。
    """

    still_body: List[str] = [
        "### 本来不该翻（正确结果）",
        "",
        f"共 {len(ctx["by_design"])} 条：`kept` / `skipped`，按保护规则本就该留英文。",
        "（未引用的 objective 显示名不在此列 —— 那批是**推断**，见下一小节。）",
        "",
        f"非英文源（西里尔 / 希腊 / 假名 / 谚文）条目 {ctx["non_english_source"]} 条："
        "**照翻**，只把数字判据放宽成「个数不得减少」（时刻形态改写不算不守恒）。",
        "",
        f"归一化重写 {ctx["normalized_entries"]} 条：同一原文在全图出现了多种译法，"
        "已统一到 uid 最小的那条（`why = consistency:normalized`，状态仍 accepted，"
        "不拒收）。多义短词（`Set` / `Ready` 等）按语境保留各自译法。",
        "",
        f"空槽 todo（`face:empty-slot`）{ctx["empty_slots"]} 条：四槽全空的告示牌面，本来就没有"
        "原文可翻 —— 它们计入 `todo` 但**不属于**「该翻未翻」，验收门不计它们，"
        "**也不阻断写回**（无字节可写；仍作为同一面的续行槽位保留，不改判 `kept`）。",
        "",
    ]
    still_body.extend(_section_body(ctx["by_design"], ctx["out_dir"], ledger="by-design"))
    # 「推断不可见」必须**紧跟**在「本来不该翻」之后：两段读起来是「确定的」与
    # 「推断的」对照，中间插别的段会让读者以为它们同属一类结论。
    if ctx["inferred_invisible"]:
        still_body.extend(
            [
                "",
                f"### 推断不可见（未核实）（{len(ctx["inferred_invisible"])}）",
                "",
                "这批**没有**玩家侧的确认，只是判据推断「没被任何显示槽 / 命令引用」：",
                "`scoreboard:unreferenced` —— 全图既没有 `DisplaySlots` 指向它、也没有 "
                "`setdisplay` / `objectives list` / `players get` / `players list <目标>` "
                "会打印它。",
                "",
                "与上一段的区别：上一段（`protect:ident` / `shape` / `coupled`）是"
                "**机制上确定**不可翻；这一段是**推断**，判据一旦漏采证据（宏行、"
                "未登记命令族、存档字段位置变了）就会把它们判错。",
                "",
                "复核方式：看 `manifest.json` 的 `scoreboard.referenced` / `scoreboard.listed` "
                "两键，或直接在游戏里执行 `scoreboard objectives list`。",
                "",
                "**作者起了人话标题的（`DisplayName != Name`）不在这一段** —— 起标题本身"
                "就是「这条要上屏给人看」的证据，已按可见处理。这一段剩下的都是值等于"
                "内部名、且全图没采到任何引用证据的纯标识符。",
                "",
            ]
        )
        still_body.extend(_section_body(ctx["inferred_invisible"], ctx["out_dir"], "inferred-invisible"))
    if ctx["scoreboard_listed_note"]:
        # `objectives list` 一出现就全图放行 —— 这是**判据整体失效**的保守选择，
        # 不是「核实过都可见」。不写清楚，读者会把「本档 0 条」误读成「本图没有不可见的显示名」。
        still_body.extend(
            [
                "",
                "**注意**：本图出现过会逐个打印全部显示名的命令（`scoreboard objectives list` "
                "或带参数的 `scoreboard players list`），按「宁可多翻」取全图放行 —— "
                "全部 objective 显示名都按可见处理（「推断不可见」一档因此为 0）。"
                "这是判据整体失效时的保守选择，**不是**核实结果。",
                "",
            ]
        )
    # 两类「人工判过 / 机器判过」的结论单列出来 —— 以前它们混在几千条 by-design
    # 里，想复核「谁定的保持英文」「哪些名字因为被选择器引用而不翻」只能翻 `entries.json`。
    if ctx["keep_override"]:
        still_body.extend(
            ["", f"### 人工保留（override:KEEP / glossary:keep）（{len(ctx["keep_override"])}）", "",
             "人工判了「保持英文」：`overrides.tsv` 显式行，或术语表里 `Term⇥Term` 的 identity 行。"
             "这是**人工决定**，下面列出以便复核（改判就改对应输入文件后重跑 validate）：", ""]
        )
        still_body.extend(_section_body(ctx["keep_override"], ctx["out_dir"], ledger="override-keep"))
    if ctx["keep_decided"]:
        still_body.extend(
            [
                "",
                f"### 人工裁决保留（keep:candidate）（{len(ctx["keep_decided"])}）",
                "",
                "派工前在 `lists/keep-candidates.tsv` 里填「保留」的整串文本（署名 / 品牌 / "
                "罗马数字 / 纯格式串 / 命令）。它们按**整串等值**保留原文，不走术语表。",
                "",
                "这一段是**唯一可审计面**：裁决填错（把本该译的 UI 文案判成保留）时，"
                "这里能看见；改判就在同一张表里改成「照翻」后重跑 scan。",
                "",
            ]
        )
        still_body.extend(_section_body(ctx["keep_decided"], ctx["out_dir"], ledger="keep-decided"))
    if ctx["coupled_rows"]:
        still_body.extend(
            ["", f"### 选择器耦合 coupled（{len(ctx["coupled_rows"])}）", "",
             "这些名字被命令选择器按名引用（`@e[name=…]` / `nbt={CustomName:…}`），"
             "翻了会让红石 / 交易 / `clear` / `kill` 全部落空 ⇒ **保原样**。", ""]
        )
        still_body.extend(_section_body(ctx["coupled_rows"], ctx["out_dir"], "coupled"))
    still_body.extend(["", "### 该翻未翻（交付缺陷）", "", f"共 {len(ctx["still_english"])} 条。", ""])
    still_body.extend(_section_body(ctx["still_english"], ctx["out_dir"], "still-english"))
    merge_section(
        ctx["report_path"], "仍英文分类", still_body, heading=f"## 仍英文分类（{len(ctx["by_design"]) + len(ctx["still_english"])}）"
    )

    # 残留英文单列一段（不并入「仍英文」—— 后者是没翻，前者是翻了但仍是英文）
    merge_section(
        ctx["report_path"],
        "残留英文（需人工确认）",
        _residual_body(ctx["residual"], ctx["payload"], ctx["out_dir"]),
        heading=f"## 残留英文（需人工确认）（{len(ctx["residual"])}）",
    )
    # 残留审计单列一段 —— 独立于 `entries` 的第二条读档路径（A 漏扫 / B 漏写 /
    # C 白名单 / D 已裁决 / E 未写成）。外置明细与内联行由 `audit.row_line()` 同一份渲染保证一致。
    merge_section(
        ctx["report_path"],
        "残留审计",
        _audit_body(ctx["audit_rows"], ctx["audit_counts"], ctx["audit_lang"], ctx["out_dir"], ctx["audit_allow_legacy"]),
        heading=(
            f"## 残留审计（A 漏扫 {ctx["counts"]['audit_missing']} / B 漏写 {ctx["counts"]['audit_unwritten']}"
            f" / C 白名单 {ctx["counts"]['audit_allowed']} / D 已裁决 {ctx["counts"]['audit_decided']}"
            f" / E 未写成 {ctx["counts"]['audit_unsettled']}）"
        ),
    )
    #: 低置信单列一段（不派发 / 不写回，等人工确认；与 residual 分账）
    merge_section(
        ctx["report_path"],
        "低置信（未派发，待人工确认）",
        [
            '判据：`conf == "low"`。这些条目**不进 `translate` 候选集合、不进 `write` '
            "写回集合**，因此既不花钱也不改存档；确认无误后人工把 `conf` 改回 `high` "
            "再 `run --only` 重放。",
            "",
        ]
        + _section_body(ctx["low_conf"], ctx["out_dir"], "low-conf"),
        heading=f"## 低置信（未派发，待人工确认）（{len(ctx["low_conf"])}）",
    )


def _sections_diagnostic(ctx: Mapping[str, object]) -> None:
    """诊断类清单：固定条目、中英混排、待裁决候选、命令结构异常、失败态、运行时覆盖、
    未改写 / 解析失败 / 失败文件 / 已替换、原版闸门。
    """

    merge_section(
        ctx["report_path"],
        "固定条目",
        _section_body(ctx["fixed"], ctx["out_dir"], "fixed"),
        heading=f"## 固定条目（{len(ctx["fixed"])}）",
    )
    merge_section(
        ctx["report_path"],
        "中英混排",
        _mixed_section_body(ctx),
        heading=f"## 中英混排（{len(ctx["mixed"])}）",
    )
    # ⑦ 代号判据收紧后的 KEEP 候选。只计数 + 指路径，明细在 lists/ 下。
    codename_path = pathlib.Path(ctx["out_dir"]) / "lists" / "codename-keep-candidates.txt"
    codename_listed = _list_row_count(codename_path)
    merge_section(
        ctx["report_path"],
        "代号判据收紧后的候选",
        _codename_candidates_body(ctx["out_dir"]),
        heading=f"## 代号判据收紧后的候选（{codename_listed}）",
    )
    # ⑧ 中英混排待裁决（非阻断）。只计数 + 指路径。
    mixed_residue_path = pathlib.Path(ctx["out_dir"]) / "lists" / "mixed-residue.txt"
    mixed_residue_count = _list_row_count(mixed_residue_path)
    merge_section(
        ctx["report_path"],
        "中英混排待裁决",
        _mixed_residue_body(ctx["out_dir"]),
        heading=(
            f"## 中英混排待裁决（{mixed_residue_count}，源里本来就有中文的条目；不阻断交付）"
        ),
    )
    merge_section(
        ctx["report_path"],
        "命令结构异常",
        _syntax_bad_body(ctx["payload"], ctx["out_dir"])
        + [""]
        + ["（全图现状另见「全图命令体检」段）"],
        heading=f"## 命令结构异常（{ctx["failures"]['syntax_bad']}）",
    )
    merge_section(
        ctx["report_path"],
        "失败态清单",
        _failure_body(ctx["payload"], ctx["failures"], ctx["out_dir"]),
        heading=f"## 失败态清单（{sum(ctx["failures"].values())}）",
    )

    # 命令侧文本会在运行时被英文整面覆盖的告警段（只报不改）
    merge_section(
        ctx["report_path"],
        "运行时会被英文覆盖",
        _runtime_override_body(ctx["runtime_override_rows"]),
        heading=f"## 运行时会被英文覆盖（{len(ctx["runtime_override_rows"])} 个去重值）",
    )

    unchanged: List[str] = []
    if not ctx["version_exempt"]:
        unchanged.append("无")
    else:
        for item in ctx["version_exempt"]:
            unchanged.append(
                f"- `{item.get('source_file')}` chunk {item.get('chunk_index')}"
                f"（{item.get('reason')}）"
            )
    merge_section(
        ctx["report_path"],
        "本次未改写",
        unchanged,
        heading=f"## 本次未改写（{len(ctx["version_exempt"])}）",
    )

    merge_section(
        ctx["report_path"],
        "解析失败清单",
        [
            f"- `{item.get('source_file')}` chunk {item.get('chunk_index')}"
            f"（{item.get('reason')}）"
            for item in ctx["scan_failures"]
        ]
        or ["无"],
        heading=f"## 解析失败清单（{len(ctx["scan_failures"])}）",
    )
    merge_section(
        ctx["report_path"],
        "失败文件清单",
        (ctx["file_failed"]["rows"] or ["无"]) + ([ctx["file_failed"]["note"]] if ctx["file_failed"]["note"] else []),
        heading=f"## 失败文件清单（{ctx["file_failed"]['count']}）",
    )
    merge_section(
        ctx["report_path"],
        "已替换文件清单",
        ctx["file_failed"]["replaced_rows"],
        heading=f"## 已替换文件清单（{ctx["file_failed"]['replaced_count']}）",
    )
    # 单列一行说明 protected_skipped 里有多少条属原版闸门（不加计数键）
    merge_section(
        ctx["report_path"],
        "原版闸门",
        [
            f"scope:vanilla {len(ctx["vanilla_rows"])} 条（不删键、回落官方中文）。",
            "",
            "这些语言键的英文值与原版词库同名键逐字节相同、且原版有中文 ⇒ "
            "`status = skipped`、`why = scope:vanilla`：游戏按键合并回落官方 `zh_cn`，"
            "玩家看到的是官方中文而非英文，因此**不算「该翻未翻」**。"
            "原版值被作者改过的键照常翻；原版无中文的键照常翻；"
            "`.properties` 不套本闸门（边界 ③）。",
        ],
        heading=f"## 原版闸门（scope:vanilla，{len(ctx["vanilla_rows"])} 条）",
    )


def _projection_defect_rows(out_dir: pathlib.Path) -> List[List[str]]:
    """读 `lists/projection-defect.tsv`：派工时**发不出可译文本**的条目（工具缺陷）。

    不是待裁决：这些条目在任何后端都不会变（请求里只剩 `__MC_KEEP_n__`），重翻无效。
    文件由 `translate` 每轮重写，无缺陷时不存在 ⇒ 这里返回空表。
    """
    path = pathlib.Path(out_dir) / "lists" / PROJECTION_DEFECT_FILE
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    rows: List[List[str]] = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        rows.append(line.split("\t"))
    return rows


def _sections_tail(ctx: Mapping[str, object]) -> None:
    """成书结论、全量达标、重放段状态、全图命令体检、可视化素材、原文被清空告警。
    """

    # 书本结论段。两条写回路径分开写清楚 —— `text` 页看「翻了几页 / 拆出几页」，
    # `translate` 页看「引用了哪些键、哪些在语言文件里查不到」。
    book_body = _book_audit(ctx["payload"], ctx["manifest"], ctx["book_rows"])
    book_body.extend(["", "### 逐本完整性（拆页后逐字拼回）", ""])
    if ctx["book_gaps"]:
        book_body.append(
            f"**{len(ctx["book_gaps"])} 处对不上**（「绝不丢字」不成立，全量段因此不达标）："
        )
        book_body.extend(f"- {gap}" for gap in ctx["book_gaps"])
    else:
        book_body.append(
            "无：每个已写回的书页按 `book.split_pages()` 拆成 k 页后，"
            "存档里对应位置 k 页的可见文本拼回去与译文逐字相同。"
        )
    merge_section(
        ctx["report_path"],
        # 段名必须**不含括号**：`merge_section()` 的匹配规则是
        # `line == "## <title>"` 或 `line.startswith("## <title>（")`，
        # 段名里自带 `` 会让匹配串变成 `## 书本（`，永远匹配不上自己写出的
        # `## 书本（2 本 / 4 页条目）` ⇒ 每跑一次 `report` 就**多一段**旧的书本结论。
        "书本",
        book_body,
        heading=(
            f"## 书本（{len(ctx["book_rows"])} 本 / {ctx["counts"]['book_pages']} 页条目"
            + (f" / {len(ctx["book_gaps"])} 处缺口" if ctx["book_gaps"] else "")
            + "）"
        ),
    )

    merge_section(
        ctx["report_path"],
        "全量达标状态",
        ctx["full_body"],
        heading=f"## 全量达标状态（{'通过' if ctx["full_ok"] else '不通过'}）",
    )
    # 工具缺陷单列一段：它不是「待裁决」也不是「待重翻」，把处置写清楚才不会有人
    # 拿着这批 uid 反复重发（重发零收益 —— 请求里本来就没有可译的字）。
    defect_body: List[str] = []
    if not ctx["defects"]:
        defect_body.append("无")
    else:
        defect_body.extend(
            f"- `{row[0]}` 原文 {_cell(row[3] if len(row) > 3 else '', 24)!r}"
            f"（{row[1] if len(row) > 1 else ''} / {row[2] if len(row) > 2 else ''}）"
            for row in ctx["defects"]
        )
        defect_body.append("")
        defect_body.append(
            "这些条目的请求投影里只剩占位符（没有可译文本），任何后端都翻不动 ⇒ "
            "**重翻无效**。处置只有两条：改载体解析（让文本能被抽出来）或人工写回。"
        )
    merge_section(
        ctx["report_path"],
        "工具缺陷",
        defect_body,
        heading=f"## 工具缺陷（无法下发文本，{len(ctx["defects"])} 条）",
    )
    merge_section(
        ctx["report_path"],
        "本次重放集合状态",
        ctx["replay_body"],
        heading="## 本次重放集合状态（"
        + ("不适用" if ctx["replay_ok"] is None else ("通过" if ctx["replay_ok"] else "不通过"))
        + "）",
    )

    merge_section(
        ctx["report_path"],
        "全图命令体检",
        _e11_body(_command_health(ctx["root"])),
        heading="## 全图命令体检（只读）",
    )

    # 可视化文字素材清单（附录）—— 只列路径 + 数量，不建条目、不进流水线。
    visual_assets = _visual_text_assets(str(ctx["manifest"].get("root") or ctx["root"]))
    merge_section(
        ctx["report_path"],
        "可视化文字素材清单",
        _visual_body(visual_assets),
        heading=(
            "## 可视化文字素材清单（附录，只看路径；"
            f"PNG {len(visual_assets['png'])} / 字体 {len(visual_assets['font'])}）"
        ),
    )

    cleared_body: List[str] = []
    if not ctx["cleared"]:
        cleared_body.append("无")
    else:
        for entry in ctx["cleared"]:
            cleared_body.append(
                f"- group `{entry.get('group_id')}` 原文 {_cell(entry.get('original'), 24)!r}"
                f"（{entry.get('source_file')}）"
            )
    merge_section(
        ctx["report_path"],
        "原文被清空告警",
        cleared_body,
        heading=f"## 原文被清空告警（{len(ctx["cleared"])}）",
    )


def _counts_block(
    out_dir: pathlib.Path,
    payload: Mapping[str, object],
    manifest: Mapping[str, object],
    verified: Mapping[str, object],
    audit_counts: Mapping[str, object],
) -> Dict[str, object]:
    """本轮全部计数与各类行集合 —— `run()` 只拿结论，不再自己数。

    `verified` 是 `_verify_entries()` 的六组结论 + `_book_completeness()` /
    `_low_conf_rows()` 的两项，原样透传；`audit_counts` 是残留审计五桶。

    返回的键名**就是原 `run()` 里的局部变量名**（`counts` / `axes` / `tiers` /
    `failures` / `by_design` / `keep_override` …），因为它同时充当
    `_sections()` 的 `ctx`：段要查「这个数从哪来」，按名字回这个函数就能找到
    定义点。加一个新计数键，两处都不必再动签名。

    这里的每个数都**只算是多少**，不判达标 —— 判定在 `_full_status()` 与
    `run()` 里那几道门（`should_translate` / `rejects_now` / `audit_residual`），
    分开的理由是「数」与「判」的权威来源不同：数错了是报告错，判错了是放行坏包。
    """
    done = verified["done"]
    missing = verified["missing"]
    still_english = verified["still_english"]
    failed = verified["failed"]
    unverified = verified["unverified"]
    residual = verified["residual"]
    book_gaps = verified["book_gaps"]
    low_conf = verified["low_conf"]

    version_exempt = manifest.get("version_exempt") or []
    cleared = [
        entry
        for entry in payload["entries"]
        #: 非 face 的续句槽也会被刻意写空，凭据是 `null_slot` 标记 ——
        # 与 `apply` 侧同一判据（`_expected()` 已把 null 折成空串比对）。
        if entries.null_slot_allowed(entry)
        and str(entry.get("original") or "")
        and isinstance(entry.get("translation"), list)
        and entry["translation"]
        and entry["translation"][0] is None
    ]

    counts = {
        "translated": len(done),
        "missing": len(missing),
        "still_english": len(still_english),
        "failed": len(failed),
        "version_exempt": len(version_exempt),
        "cleared_slots": len(cleared),
        "unverified": len(unverified),
        "entries": len(payload["entries"]),
        "residual": len(residual),
        "low_conf": len(low_conf),
        "book_pages": 0,
        "book_overflow": 0,
        "book_translate_pages": 0,
        "book_uncovered": 0,
        "book_gaps": len(book_gaps),
        # 残留审计五桶（A+B 才是 `audit_residual`；E 是「已建档没写成」，不计入）
        "audit_missing": int(audit_counts.get("A", 0)),
        "audit_unwritten": int(audit_counts.get("B", 0)),
        "audit_allowed": int(audit_counts.get("C", 0)),
        "audit_decided": int(audit_counts.get("D", 0)),
        "audit_unsettled": int(audit_counts.get("E", 0)),
        "audit_residual": int(audit_counts.get("residual", 0)),
        #: 同一批 A/B 按 `(文件, 行)` 去重后的行数（外置清单的「行」口径）。
        "audit_lines": int(audit_counts.get("lines", 0)),
    }
    # 待翻条目拆两个口径（与 scan / check 共用 `scan.todo_split` 一份实现）。
    # 「仍英文」那一栏**看不见空槽** —— 它要求 `original` 非空，而空槽正是原文为空
    # 的那批（告示牌空行、空书名）。不把这两行列出来，报告就会说「剩下的都翻完了」，
    # 而 `todo` 里其实还挂着几百条翻不出来的空槽。`verify` 一般在 `write` 之后跑，
    # 那时这两个数多半是 0 —— 0 也是一句实话：状态已全部离开 `todo`。
    counts["todo_with_text"], counts["todo_empty"] = scan.todo_split(payload["entries"])
    # 写回三轴 + 空转分层 + 独立验收门（只作门，不是栏目）
    axes = _write_axes(out_dir, payload)
    tiers = _idle_tiers(payload)
    counts["write_axis"] = axes["write"]
    counts["noop"] = axes["noop"]
    counts["noop_shape"] = axes["noop_shape"]
    counts["idle_pending"] = _count_status(payload, "idle_pending")
    # 「该翻未翻」= 已派发却没译出来（`still_english`）+ 空转里非 (a) 档 + 待人工裁决。
    # `todo_with_text` 里 `conf == "low"` 的那部分不算 —— 它们按设计就是
    # 「不派发、单列待人工」（见「低置信」段），把它计进验收门会让「低置信」这个既有
    # 分档失去意义。这个差额在下面单独显示，不藏。
    counts["noop_should_translate"] = int(tiers["reject"]) + int(tiers["idle_pending"])
    counts["should_translate"] = (
        counts["still_english"] + counts["noop_should_translate"] + counts["idle_pending"]
    )
    book_rows = _book_rows(payload)
    book_summary = manifest.get("book_translate") or {}
    if isinstance(book_summary, Mapping):
        counts["book_translate_pages"] = int(book_summary.get("pages") or 0)
        counts["book_uncovered"] = len(book_summary.get("uncovered") or [])
    counts["book_pages"] = sum(int(row["pages"]) for row in book_rows)
    counts["book_overflow"] = sum(int(row["overflow"]) for row in book_rows)
    failures = _failure_counts(payload)
    by_design = _by_design_rows(payload)
    # 「推断不可见」单列：从 by_design 里按 `scoreboard:` 抽出（两者互斥，见分段函数）。
    inferred_invisible = _inferred_invisible_rows(payload)
    # `objectives list` 出现过 ⇒ 全部显示名按可见处理。「推断不可见」为 0 不是核实结果，
    # 是判据整体失效时的保守选择 —— 报告必须说清，否则读者会误读。
    _board = manifest.get("scoreboard") if isinstance(manifest, Mapping) else None
    scoreboard_listed_note = bool(
        (_board or {}).get("listed") if isinstance(_board, Mapping) else False
    )
    fixed = _fixed_rows(payload)
    mixed = _mixed_rows(payload)
    # 非英文源（照翻）条数 —— 只是报告口径，不新增状态、不进任何闸门。
    non_english_source = sum(
        1
        for entry in payload["entries"]  # type: ignore[index]
        if classify.is_non_english_source(str(entry.get("original") or ""))
    )
    # 被归一化重写过的条目（`why = consistency:normalized`，状态仍 accepted）。
    # 只报数：改写发生在 validate、write 成功后会清 `why`，所以这一行是「本轮改写过」。
    normalized_entries = sum(
        1
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("why") or "") == "consistency:normalized"
    )
    # 四槽全空的告示牌面 —— 状态是 `todo` 但没有原文可翻（不是「该翻未翻」）。
    # 它们不进验收门，也不该让人在 `todo` 计数里找不着解释。
    empty_slots = sum(
        1
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("status") or "") == "todo"
        and str(entry.get("why") or "") == "face:empty-slot"
    )
    # 两类结论单列（人工改判 / 机器耦合），理由见下面的段头
    keep_override = [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("why") or "") in classify.KEEP_WHY_CODES
        and str(entry.get("why") or "") != "keep:candidate"
    ]
    # 派工前候选表裁决「保留」的那批，单独成段 —— 它是**唯一可审计面**：
    # 裁决填错（把该译的 UI 文案判成保留）时，人能在这里看见，而不是被静默计入
    # 「本来不该翻」的正确结果里。
    keep_decided = [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("why") or "") == "keep:candidate"
    ]
    coupled_rows = [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("why") or "") == "coupled"
    ]
    vanilla_rows = [
        entry
        for entry in payload["entries"]
        if str(entry.get("why") or "") == "scope:vanilla"
    ]
    scan_failures = [item for item in (manifest.get("scan_failures") or []) if isinstance(item, dict)]
    file_failed = _file_failed_rows(out_dir, manifest)
    # 命令侧文本命中静态牌 ⇒「运行时会被英文覆盖」（只报不改；
    # 不计入全量达标判定 —— 达标判据只按既有六类失败 + 验收门，本段是纯告警）
    runtime_override_rows = _runtime_override_rows(payload)
    counts["runtime_override"] = len(runtime_override_rows)
    # 同键别名里本轮没抄到译文的槽（`translate` 落的外置清单，不是 stats 键 ——
    # `stats.COUNT_KEYS` 是封闭白名单，不为它扩键）。
    counts["alias_unlanded"] = _list_row_count(out_dir / "lists" / "alias-unlanded.txt")
    # 译文修正层里「已交出、还没落到源里」的条数（详见 `_agent_ready()`）。
    # 不进验收门：它不改任何状态，只回答「是不是差一次重跑」。0 才说明修正层已消化完。
    agent_ready = _agent_ready(out_dir, payload)
    counts["agent_ready"] = int(agent_ready["count"])
    counts["agent_ready_rows"] = int(agent_ready["rows"])
    counts["agent_ready_orphan"] = int(agent_ready["orphan"])
    # `rejects.json` 里的**当前有效**拒收（任何阶段、任何规则）。
    # 以前它有写没人读：`write_stage_rejects` 每轮都在维护这份清单，但没有任何判定
    # 消费它 —— 带着一串「该人工补表」的拒收照样能报「达标」（这本该是一道门）。
    # 还要剔掉「条目已被改判 kept / 已落盘」的过期行，否则人工 KEEP 之后
    # 旧行永远留着，判定永远不达标（`rejects.json` 只在 write/validate 整段替换）。
    all_rejects = entries.load_rejects(out_dir / "rejects.json")
    # 误判留痕行**单独计**：它们既不是「有效拒收」（口径不计入），也不是
    # 「已过期」（过期指条目已改判 kept / 已落盘）。混进 `stale_rejects` 会让
    # 报告写「另有 N 行已过期 —— 对应条目已改判 kept / 已落盘」，而那 N 行其实
    # 是「曾判错过」的留痕，说法对不上。
    misjudge_now = sum(
        1 for row in all_rejects if str(row.get("why") or "") == MISJUDGE_WHY
    )
    active_rejects = _active_rejects(all_rejects, payload)
    rejects_now = len(active_rejects)
    counts["rejects_now"] = rejects_now
    counts["misjudge_rejects"] = misjudge_now
    counts["stale_rejects"] = len(all_rejects) - rejects_now - misjudge_now

    return {
        "counts": counts,
        "axes": axes,
        "tiers": tiers,
        "book_rows": book_rows,
        "failures": failures,
        "by_design": by_design,
        "inferred_invisible": inferred_invisible,
        "scoreboard_listed_note": scoreboard_listed_note,
        "fixed": fixed,
        "mixed": mixed,
        "non_english_source": non_english_source,
        "normalized_entries": normalized_entries,
        "empty_slots": empty_slots,
        "keep_override": keep_override,
        "keep_decided": keep_decided,
        "coupled_rows": coupled_rows,
        "vanilla_rows": vanilla_rows,
        "scan_failures": scan_failures,
        "file_failed": file_failed,
        "runtime_override_rows": runtime_override_rows,
        "cleared": cleared,
        "version_exempt": version_exempt,
        "rejects_now": rejects_now,
    }


def _judgement_body(
    counts: Mapping[str, object],
    failures: Mapping[str, object],
    rejects_now: int,
    residual: List[dict],
    low_conf: List[dict],
    entries_total: int,
    defects: Sequence[Sequence[str]] = (),
) -> tuple:
    """全量段的判定正文：逐条列依据，最后落脚到「判定：达标 / 不达标」。

    `_full_status()` 只给状态轴的基线结论；独立验收门（该翻未翻）、有效拒收、残留、
    残留审计由这里并进来 —— 判定口径只许在这一处改，散回 `run()` 就又会出现
    「抬头说达标、正文说拒收」的自相矛盾。返回 `(ok, body)`。
    """
    full_ok, full_body = _full_status(counts, failures, entries_total == 0)
    # 独立验收门接进全量段（「该翻未翻」= 0 才算达标）。
    # `_full_status()` 的最后一行是「判定：…」，先把这行取出来，等下面的新判据
    # 都并完、`ok` 定了再放回去 —— 否则判定行会出现在依据之前（读起来是倒的）。
    judgement_line = full_body.pop() if full_body and full_body[-1].startswith("- 判定：") else ""
    full_body.append(
        f"- 该翻未翻（验收门）= {counts['should_translate']}（空转非 (a) 档"
        f" {counts['noop_should_translate']} + idle_pending {counts['idle_pending']}"
        f" + 已派发未翻 {counts['still_english']}）"
    )
    full_ok = full_ok and counts["should_translate"] == 0
    # 当前有效拒收非 0 ⇒ 不达标。它进的是**判定**（不是新栏目）：
    # 拒收意味着有一条该翻的没落进源里、且需要人工补表，那正是「验收不通过」的定义。
    full_body.append(
        f"- 当前有效拒收（`rejects.json`）= {rejects_now}"
        f"（非 0 即不达标；另有 {counts['stale_rejects']} 行已过期 ——"
        "对应条目已改判 kept / 已落盘，不计入；"
        f"{counts['misjudge_rejects']} 行是体检器误判留痕 —— 不计入，"
        "明细见「检查器误判（已放行）」段；"
        "明细见「拒收清单」段，历史见 `lists/rejects-history.jsonl`）"
    )
    full_ok = full_ok and rejects_now == 0
    # 「不可修复项另计」：容量类拒收结构上无解 ⇒ **不进** `full_ok`，
    # 但「清单非空时报告必须显式写出 N 条需人工裁剪，不得隐藏」。
    # 隐藏的后果很具体：一张有 3 个超宽牌子的图，会和「全部翻完」在报告里长得一样。
    capacity_blocked = int(failures.get("capacity_rejected", 0))
    full_body.append(
        f"- 需人工裁剪 = {capacity_blocked}（容量类拒收：牌子超宽 / 成书拆页超 100 页；"
        "结构上无解，**不计入**达标判定，明细见「失败态清单 · capacity_rejected」段）"
    )
    # 收尾闭环估算（**告警，不进判定**）：与 `validate` 收尾摘要同一句话、同一份算术。
    # 只在报告里也印一份的理由很实在 —— 终端那一闪而过，人真正回头翻的是这一份。
    finishing_hint = agentplan.finishing_hint(counts["idle_pending"] + rejects_now)
    if finishing_hint:
        full_body.append(f"- {finishing_hint}")
    # 修正层未消化的译文：**不是门**（不改任何状态），但必须可见 ——
    # 它正是「失败态 56 / 待翻 16，其实译文已经在清单里」这句话的唯一出口。
    if counts["agent_ready"] or counts["agent_ready_rows"]:
        full_body.append(
            f"- 未回填译文（`lists/agent-translations.jsonl`）= {counts['agent_ready']}"
            f"（清单共 {counts['agent_ready_rows']} 行，其中 {counts['agent_ready_orphan']}"
            " 行 uid 已不在 `entries.json`；本项不进判定，只说明「差一次重跑」："
            "`translate` → `validate` → `write`）"
        )
    # 残留英文**计入不达标**（`RESIDUAL_BLOCKS = True`，不得仅告警）
    if residual:
        if RESIDUAL_BLOCKS:
            full_ok = False
            full_body.append(
                f"- residual = {len(residual)}（RESIDUAL_BLOCKS=True，计入不达标）"
            )
        else:
            full_body.append(
                f"- residual = {len(residual)}（仅告警：RESIDUAL_BLOCKS=False，不计入不达标）"
            )
    # 残留审计（A 漏扫 + B 漏写）**计入不达标** —— 它兜的正是「整段没建条目」
    # 与「有条目始终没写回」这两类，只告警就等于又放宽回去。
    # 不并进 `should_translate`：B 里绝大多数条目已在「仍英文 / 明细」里统计过，相加会
    # 重复计数；门的效果相同（非 0 即不达标），数字却不虚高。
    full_body.append(
        f"- 残留审计（A 漏扫 {counts['audit_missing']} + B 漏写 {counts['audit_unwritten']}）"
        f" = {counts['audit_residual']}（C 白名单 {counts['audit_allowed']} /"
        f" D 已裁决 {counts['audit_decided']} / E 未写成 {counts['audit_unsettled']}"
        " 不计入；明细见「残留审计」段）"
    )
    full_ok = full_ok and counts["audit_residual"] == 0
    # 工具缺陷**计入不达标**，但原因是「工具发不出可译文本」而不是「译者没翻」：
    # 这些条目重翻多少轮都不会变（模型拿到的就是几个占位符）。不单列的话，报告只会
    # 把它们算进「该翻未翻」，让人以为再派一轮就能解决。
    if defects:
        full_body.append(
            f"- 工具缺陷 = {len(defects)}（请求投影里一个字母都没有，只剩占位符 ⇒ "
            "重翻无效；明细见「工具缺陷」段与 "
            f"`lists/{PROJECTION_DEFECT_FILE}`）"
        )
    if judgement_line:
        full_body.append(
            f"- 判定：{'达标' if full_ok else '不达标'}（统计范围＝全量 `entries.json`）"
        )
    if low_conf:
        full_body.append(
            f"- 低置信 = {len(low_conf)}（不派发 / 不写回，单列待人工确认，不计入本段）"
        )
    return full_ok, full_body


def _header_lines(
    root: str,
    manifest: Mapping[str, object],
    axes: Mapping[str, object],
    counts: Mapping[str, object],
    done: List[dict],
    chain_gap_note: str,
    out_dir: pathlib.Path,
) -> List[str]:
    """报告抬头：输入 / 版本 / 扫描器 / 阶段 / 判定 + 三轴并列 + 该翻未翻。

    阶段与判定都从 `manifest` 派生，不写死 `verified` —— 阶段链是单调的，写死就会
    在「先达标、后出现拒收」的第二轮印出与正文相反的抬头。
    """
    # 抬头两行都从 `manifest` 派生（阶段名 + 互斥 verdict），不再写死 `verified`。
    head_stage = header_stage(manifest)
    head_verdict = header_verdict(manifest)
    # 作废原因与 `check` 复用凭据时读到的是同一个函数：两处各判一次，
    # 迟早出现「报告说还能用、闸门说不能用」。
    head_blocker = stamp_blocker(out_dir)
    lines: List[str] = [
        "# mc-l10n 验收报告",
        "",
        f"- 输入：`{manifest.get('root', root)}`（kind={manifest.get('kind')}）",
        f"- 版本：{manifest.get('mc_version')} / {manifest.get('mc_band')}"
        f"（{manifest.get('version_source')}；词库档位 {manifest.get('snapshot_tier')}）",
        # 扫描器签名：读者据此判断「这份产物是不是当前代码扫出来的」。缺失（旧产物）
        # 时明写「缺失」—— 那正是 `scan.schema_error()` 会拒跑的情形，不该让人从
        # 报告里看不出来。
        f"- 扫描器签名：{manifest.get('scanner') or '缺失'}"
        f"（revision {scan.SCANNER_REVISION}）",
        f"- 阶段：{head_stage}",
        f"- 判定：{head_verdict}（{_verdict_note(manifest, head_verdict, head_blocker)}）",
        _counts_provenance(out_dir),
    ]
    if chain_gap_note:
        lines.append(chain_gap_note)
    lines.extend([
        # D：三轴并列写进抬头 —— 以前抬头只有一个「已翻（20,504）」，那是 verify 轴的
        # 观测值（含空转），被当成覆盖率读就会虚高一大截。三行都在，且各自注明轴名。
        "- 写回口径（**三轴并列，不得互相顶替**）：",
        f"  - verify 轴 `stats.verify.written` = {axes['verify']:,}"
        "（`entries.json` 里 `status=written` 的条数：含历史累计，**不是**覆盖率；"
        f"逐条在源里比对通过的另有 {len(done):,} 条，见「已翻」段）",
        _write_axis_line(axes),
        f"  - 零字节变更（**累计**，取自 `entries.json`）= {axes['noop']:,}"
        "（`status=written_noop`：写回层实测字节没变，**不是已翻**；"
        f"其中译文与原文等价 {axes['noop_shape']:,}"
        f" / 源里本已是目标值（含空槽清空）{axes['noop_source']:,}）",
        f"- 条目内该翻未翻（**独立验收门，不是栏目**）= {counts['should_translate']:,}"
        f"（空转非 (a) 档 {counts['noop_should_translate']:,}"
        f" + `idle_pending` {counts['idle_pending']:,}"
        f" + 已派发未翻 {counts['still_english']:,}；"
        f"`todo_with_text` {counts['todo_with_text']:,} 里另有 `conf=low`"
        f" {counts['low_conf']:,} 条按低置信口径单列待人工，不计入本门）；"
        # 同一页还有「残留审计 A 漏扫」这个更大的数：它是「整段没建条目」，与上面
        # 「条目内」是不同口径。两个数并列时必须互相指路，否则读者不知道该信哪个。
        f"另有**残留审计 A 漏扫 {counts['audit_missing']:,} 处**（整段未建条目，"
        "口径不同），单列于「残留审计」段并计入不达标，**不并入本门**",
    ])
    return lines


def _publish_report(out_dir: pathlib.Path, ctx: Dict[str, object]) -> None:
    """报告事务化：所有段先在 `.tmp` 上合并，全部成功才原子替换。

    断在中间时旧 `report.md` 一个字节都不动 —— 边算边覆盖会留下「前半新、后半旧」
    却看上去完整的报告。
    """
    # `report.md` 只合并自己这几段：`check` / `validate` 写的段原样保留
    # **报告事务化**：所有段先在 `report.md.tmp` 上合并，全部成功才原子替换。
    # 段构造中途抛错时旧 `report.md` 一个字节都不动 —— 以前是边算边整文件覆盖，
    # 断在中间就留下一份「前半新、后半旧」的报告，而它看上去是完整的。
    report_final = out_dir / "report.md"
    report_path = out_dir / "report.md.tmp"
    try:
        if report_final.is_file():
            report_path.write_bytes(report_final.read_bytes())
        else:
            report_path.write_text("", encoding="utf-8")
    except OSError as exc:
        raise apply.ApplyError(
            f"准备报告临时文件失败：{report_path.name}（{exc.__class__.__name__}）"
        ) from exc
    ctx["report_path"] = report_path
    # 台账先落盘、段正文再渲染：这四段的明细来源就是这份文件（`translate` 落的那区
    # `done-group` 由 `publish_ledger()` 原样保留）。放在这里而不是各段里，是因为
    # 「整区替换」必须一次写全 —— 分段各写一次会让未给的那区被别人读成空白。
    publish_ledger(
        out_dir,
        {
            "done": ctx["done"],
            "by-design": ctx["by_design"],
            "override-keep": ctx["keep_override"],
            "keep-decided": ctx["keep_decided"],
        },
    )
    _sections(ctx)
    # 段序与空段折叠在**全部段合并之后**做：段是各阶段各自 merge 进来的，只有到这里
    # 才知道这一轮究竟有哪几段、各自几行。
    _arrange_report(report_path)

    # 全部段合并完 ⇒ 一次原子替换（`os.replace` 同分区是原子的）。到这里为止
    # 出任何异常，旧的 `report.md` 都没被动过，临时文件留给下次覆盖。
    try:
        os.replace(report_path, report_final)
    except OSError as exc:
        raise apply.ApplyError(
            f"替换 {report_final.name} 失败（{exc.__class__.__name__}）："
            "旧报告保持原样，临时文件见 report.md.tmp"
        ) from exc



def run(
    root: str,
    work: str = scan.DEFAULT_WORK,
    replay: Mapping[str, object] | None = None,
    export_unsupported: bool = False,
) -> dict:
    """执行 `verify`；返回 `{"ok", "out_dir", "counts", "messages"}`。

    `replay`：带 `--only` 的重放 `run` 传 `entries.prepare_replay()` 的返回值，
    此时 `ok` 按**重放集合段**判，全量段仍照常写出、但不作为本次成败依据。
    `export_unsupported`：把 `unsupported` 清单导出成补表输入（`unsupported.tsv`）。

    输出分类照七类 + `version_exempt` 清单 + 两段组清单（由 `translate` 写）+
    全图命令体检 + 两段达标状态（全量 / 重放）。
    """
    started = time.monotonic()
    messages: List[str] = []
    out_dir, payload = scan.open_stage(root, work, apply.ApplyError)
    # 陈旧外置清单清理：放在**任何段正文写出之前**，否则会把本轮刚写出来的文件
    # 当陈旧件删掉。判据见 `_drop_stale_lists()`（只删带 `# scope:` 头的 `.txt`）。
    _drop_stale_lists(out_dir, messages)
    try:
        source_map = {item.rel: item for item in sources.iter_sources(root)}
    except sources.SourcesError as exc:
        raise apply.ApplyError(str(exc)) from exc

    manifest_path = out_dir / "manifest.json"
    manifest: dict = {}
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            manifest = {}
    # 旧产物（schema 1）拒跑 —— 抬头阶段与 verdict 都从阶段链派生。
    schema_problem = scan.schema_error(manifest)
    if schema_problem:
        raise apply.ApplyError(schema_problem)

    reader = apply.Reader(source_map)
    # 指纹缓存。**判据不变、范围不变**，只省「把没变的文件读回来」这一步。
    cache = _VerifyCache(out_dir)
    done, missing, still_english, failed, unverified, residual = _verify_entries(
        payload, reader, cache
    )
    cache.save()
    if cache.hits or cache.misses:
        messages.append(
            f"verify 指纹缓存：命中 {cache.hits} 条 / 重算 {cache.misses} 条"
            f"（`{VERIFY_CACHE}`；统计范围仍是全量 entries.json，缓存只省读取）"
        )
    # 逐本完整性（拆页写回后逐字拼回必须等于译文）。放在 `_verify_entries`
    # 之后 —— 后者判「每条首块写对了没」，这里判「整本一个字都没丢」，两道互补。
    book_gaps = _book_completeness(payload, reader)
    low_conf = _low_conf_rows(payload)
    verified: Dict[str, object] = {
        "done": done,
        "missing": missing,
        "still_english": still_english,
        "failed": failed,
        "unverified": unverified,
        "residual": residual,
        "book_gaps": book_gaps,
        "low_conf": low_conf,
    }

    # 残留审计 —— 第二条读档路径（不复用 detect 的条目流水线）。
    audit_rows, audit_counts, audit_lang, audit_allow_legacy, audit_note = _audit_block(
        root, payload, out_dir, reader
    )
    if audit_note:
        messages.append(audit_note)

    counts_ctx = _counts_block(out_dir, payload, manifest, verified, audit_counts)
    counts = counts_ctx["counts"]
    rejects_now = counts_ctx["rejects_now"]
    # 抬头与摘要表要的三轴 / 空转分层 / 五类失败态，同样出自 `counts_ctx`。
    axes, tiers, failures = counts_ctx["axes"], counts_ctx["tiers"], counts_ctx["failures"]

    defects = _projection_defect_rows(out_dir)
    full_ok, full_body = _judgement_body(
        counts, failures, rejects_now, residual, low_conf, len(payload["entries"]), defects
    )
    if replay is None:
        replay_ok: bool | None = None
        replay_body = ["不适用：本次不是 `--only` 重放 `run`（本段只在重放时判定）"]
    else:
        replay_ok, replay_body = _replay_status(payload, replay, reader)

    # **抬头与正文同源** —— 先把本轮结论算出来、写进 manifest，再取抬头。
    #
    # 之前抬头只看 `manifest.gate` 与「阶段链尾是否 `verified`」，而阶段链是单调的：
    # 达标过一次就永远停在 `verified`，于是「先达标、后出现拒收」的第二轮抬头照样印
    # `pass`，正文却写「不通过」—— 报告第一行又说了一次假话。
    round_ok = full_ok if replay is None else bool(replay_ok)
    # 一致性前置：已翻 > 0 但阶段链没走到 `write` ⇒ **不得**判达标。
    # 这不是新栏目，是判定本身：数字来自 validate 轴，用它下结论就是混用范围。
    chain_gap_note = _write_chain_gap(counts, out_dir)
    if chain_gap_note:
        round_ok = False
        full_ok = False
        # 判据翻转必须有 CLI 侧的理由行：只把报告抬头改一个字，操作者看到
        # 「不通过」却不知道是哪一段缺了，会当成误判去翻报告。
        messages.append(
            "阶段链未到 write（`stats.json` 缺 `write` 段）：本轮不作达标结论；"
            "先跑 `write` 再跑 `verify`"
        )
    # true / false **都写**：只写 true 的话上一轮的 true 会残留，等于没修。
    manifest[VERIFY_OK_KEY] = bool(round_ok)

    # **先落「阶段」与「计数来源」，再取抬头**：抬头读的两样东西以前都在此处之后才
    # 写，首次 `verify` 的抬头只能印上一轮的数（归档实测：抬头「数据时间 12:27:38」，
    # 本轮 verify 是 12:28）。挪到抬头之前后，抬头 / 正文 / `stats.json` /
    # `manifest.json` 用同一轮数字；`elapsed` 不含抬头构造与报告渲染。
    _write_verify_stats(
        out_dir, payload, counts, failures, elapsed=time.monotonic() - started
    )
    # 只改内存里的 manifest（供抬头读）：磁盘仍由末尾的 `write_manifest()` 一次写 ——
    # 报告落盘失败时不会留下「manifest 说 verified、报告还是上一轮」的错配。
    if manifest_path.is_file():
        scan.record_stage(manifest, STAGE_VERIFIED, produced=bool(full_ok))

    lines = _header_lines(root, manifest, axes, counts, done, chain_gap_note, out_dir)

    table = _summary_table(
        counts,
        axes,
        tiers,
        failures,
        counts_ctx["vanilla_rows"],  # type: ignore[arg-type]
        counts_ctx["scan_failures"],  # type: ignore[arg-type]
        counts_ctx["file_failed"],  # type: ignore[arg-type]
    )

    # `stats.json` 的 `verify` 段已在上方（抬头之前）落盘：此后任何读 `stats` 的地方
    # ——包括报告里的「阶段耗时」表——拿到的都是本轮的数字。

    # 段上下文 = 本轮已算好的一切。`counts_ctx` 已是成品（键名就是段里用的名字），
    # 这里只补 `run()` 独有、不由计数派生的那几项。
    sections_ctx: Dict[str, object] = dict(counts_ctx)
    sections_ctx.update({
        "audit_allow_legacy": audit_allow_legacy,
        "audit_counts": audit_counts,
        "audit_lang": audit_lang,
        "audit_rows": audit_rows,
        "book_gaps": book_gaps,
        "done": done,
        "defects": defects,
        "failed": failed,
        "full_body": full_body,
        "full_ok": full_ok,
        "lines": lines,
        "low_conf": low_conf,
        "manifest": manifest,
        "missing": missing,
        "out_dir": out_dir,
        "payload": payload,
        "replay_body": replay_body,
        "replay_ok": replay_ok,
        "residual": residual,
        "root": root,
        "still_english": still_english,
        "table": table,
        "unverified": unverified,
        "work": work,
    })
    _publish_report(out_dir, sections_ctx)
    if export_unsupported:
        exported = _export_unsupported(out_dir, payload)
        messages.append(f"已导出 unsupported 清单 {exported} 条 → {UNSUPPORTED_NAME}")
    if unverified:
        messages.append(
            f"未校验 {len(unverified)} 条（loc.type 不在载体清单内，没有对应写回器）"
        )
    # 体积预算**只告警**（`ok` 与 `full_ok` 都不受它影响 —— 见 `budget_warnings`）。
    messages.extend(budget_warnings(out_dir))
    # `ok` 与 `manifest.verify_ok` 在抬头之前就定好了（见 `round_ok`）——
    # 这里只负责**落盘**，保证「报告抬头」与「manifest 记的」是同一个值。
    ok = round_ok
    if manifest_path.is_file():
        # 阶段已在抬头之前记好（见 `_write_verify_stats()` 上方那段注释）；这里只落盘，
        # 保证「报告抬头」与「manifest.json 记的」是同一个值。
        scan.write_manifest(manifest_path, manifest)

    # 两个「该翻未翻」必须各带名字、同时出现 —— 只打一个数就会让人以为
    # 验收门过了（或没过），而另一个数其实是「已识别但没落到源里」的明细。
    messages.append(
        f"verify：已翻 {counts['translated']} / 该翻未翻(验收门) {counts['should_translate']}"
        f" / 已识别未翻(明细) {counts['missing']}"
        f" / 仍英文 {counts['still_english']} / 失败态 {counts['failed']}"
        f" / 残留 {counts['residual']} / 书本缺口 {counts['book_gaps']}"
        f" / 有效拒收 {rejects_now}"
        f" / 未回填译文 {counts['agent_ready']}"
        f" / 全量段 {'达标' if full_ok else '不达标'}"
        + ("" if replay_ok is None else f" / 重放段 {'达标' if replay_ok else '不达标'}")
    )
    # 审计结论单独一行（五桶并列，"0" 也是一句实话：这条路径真的跑了）
    messages.append(
        f"残留审计：A 漏扫 {counts['audit_missing']} / B 漏写 {counts['audit_unwritten']}"
        f" / C 白名单 {counts['audit_allowed']} / D 已裁决 {counts['audit_decided']}"
        f" / E 未写成 {counts['audit_unsettled']}"
        f"（A+B = {counts['audit_residual']}，非 0 即不达标）"
    )
    return {"ok": ok, "out_dir": str(out_dir), "counts": counts, "messages": messages}
