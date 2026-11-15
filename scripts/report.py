"""`verify` 阶段：验收判据 + `report.md`（规格 6.6 的完整版属 M6）。

本模块只做一件事：**重读源文件，确认每条有译文的条目在当前源里真的变成了译文**。
核心判据是「该翻未翻 = 0」（3.1 / 9.6），其余分段只是把条目按去向摊开给人看。

职责边界：

* 只**读**，不改任何源文件、不改条目状态（`verify` 是验收，不是写回）。
* 覆盖 8.1 的全部载体：`nbt_path` / `json_string` 读同一份文件；`line_key` / `cmd_*`
  反解整行后取该槽；`lang_key` 读**同目录的 `zh_cn.*`**（译文不写回 `en_us`，见 8.5）。
  载体判定直接引用 `apply.SUPPORTED_LOCS`（I8，不另抄一份清单）。
* `manifest` 只改 `stage`（4.6：`gate` / 三个 hash / `counts` / `census` 一律不碰）。

自测：`python scripts/report.py`，全过打印 `PASS report` 并以 0 退出。
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import sys
import tempfile
import zipfile
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import apply
import audit
import book
import classify
import cmdkit
import detect
import entries
import glossary
import nbt
import scan
import sources
import stats

#: 4.6 `manifest.stage` 的验收完成值。
STAGE_VERIFIED = "verified"

#: T06：报告抬头用的**互斥 verdict 枚举** —— 任意时刻只有一个值（不并列、不叠加）。
#: 引入它的原因：抬头的「阶段」在 G3 之前恒等于一句 `verified`（写死的），
#: 而闸门 blocked 的产物照样印 `verified`，等于报告第一行就在说假话。
VERDICT_PASS = "pass"
VERDICT_BLOCKED = "blocked"
VERDICT_INCOMPLETE = "incomplete"
VERDICTS: Tuple[str, ...] = (VERDICT_PASS, VERDICT_BLOCKED, VERDICT_INCOMPLETE)


#: T06 补丁（QA 复核未 1）：`verify` 每轮把**本轮结论**写进 manifest 的这个键。
#:
#: 为什么需要它：`completed_stages` 是**单调链**（跑过的阶段只追加、不删除，这是对的设计），
#: 所以「链尾 == `verified`」只能说明「曾经验收过一次」，说明不了**本轮**达没达标。
#: QA 实测的真场景：先跑一次达标 verify（链尾 verified），之后冒出 1 条拒收再跑 verify ——
#: 正文写「全量达标状态（不通过）」，抬头却印「判定：pass」，报告第一行又说了一次假话。
#:
#: 只写 `True` 不写 `False` 等于没写（旧的 `True` 会残留），所以**每轮 true / false 都落**。
VERIFY_OK_KEY = "verify_ok"


def header_stage(manifest: Mapping[str, object]) -> str:
    """抬头「阶段」= `manifest.stage`（= `completed_stages[-1]`，T06 派生量）。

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


def _verdict_note(manifest: Mapping[str, object], verdict: str) -> str:
    """判定后面那句依据（**不含 `verified` 字样**：抬头里这个单词只属于阶段名）。"""
    gate = str(manifest.get("gate") or "unset")
    stage = header_stage(manifest)
    if verdict == VERDICT_BLOCKED:
        return (
            f"`manifest.gate = blocked`：闸门未过，阶段链停在 `{stage}`，"
            "本报告不含写回与验收结论（修掉缺口后重跑 check）"
        )
    if verdict == VERDICT_PASS:
        return f"闸门 {gate} + 阶段链已到 `{stage}`"
    if VERIFY_OK_KEY in manifest and not bool(manifest.get(VERIFY_OK_KEY)):
        # 两种 incomplete 的成因必须分开说：这里不是「还没跑完」，而是**跑完了、没达标**。
        return "本轮验收未达标（R35），依据见「全量达标状态」段"
    return f"闸门 {gate}、阶段链停在 `{stage}`：写回或验收尚未跑完"

#: 4.4 的失败态（verify 只统计，不改状态）。
FAILED_STATUSES = ("ref_mismatch", "capacity_rejected", "syntax_bad", "rejected", "translate_failed")

#: B1-1 残留英文审计的判据常量（`_verify_entries` 的第六组）。
#: 语义：**有译文、但译文本身看着还是英文** —— 与「仍英文」(`status == todo`) 是两回事：
#: 前者是「翻了个英文回来」，后者是「压根没翻」。混在一起时「仍英文 0」不可信（真图实测
#: 就是 0，而玩家看到的仍是英文）。
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
#: 说话人前缀 `[Caretakerio] Hello` —— 方括号内的名字本就该保留，剥掉再判。
_SPEAKER_PREFIX = re.compile(r"^\s*\[[^\]\n]{1,40}\]\s*")
_URL_IN_TEXT = re.compile(r"https?://|www\.", re.IGNORECASE)
_ASCII_WORD = re.compile(r"[A-Za-z][A-Za-z'\-]+")

#: D40 修正 3 的空白归一：拆页会重新折行，存档里的 `\n` 位置与 `split_pages()` 的结果
#: 不一定逐字相同（同一段译文可能在第 13 行还是第 14 行断开），所以「逐字不丢」比的是
#: **非空白字符序列**。这也正是玩家实际能看到的字。
_WHITESPACE = re.compile(r"\s+")

#: 残留英文的门限：≥1 个 ASCII 单词即算「像没翻」。
#:
#: T02 E（issue 13）：**3 → 1**。3 词门限把 `Iskerside` / `Welcome to` / `[CLICK HERE]`
#: 这类 1–2 词的残留全放过去了 —— 而真图 2,717 条空转里绝大多数正是 1–2 词（人名、牌面词、
#: 方括号 UI）。「1–2 词多为专名」这个假设在**译文==原文**的前提下不成立：原样返回的英文
#: 无论几个词都是没翻。分档看词数由 `_no_cjk_word_count()` 的统计表负责，不需要靠门限。
RESIDUAL_MIN_WORDS = 1

#: B1-1 / T02 E 门禁开关：**True**（R41 明令「不得仅告警」）。
#: 置 False 会退回「只列不拦」，等于默认接受「翻了但仍是英文」。
RESIDUAL_BLOCKS = True


def _collect_component_text(node: object, out: List[str]) -> None:
    """B2：递归收集一个 JSON 文本组件的**文本载荷**（只收会显示给人看的字段）。

    收 `text` / `fallback` 的字符串值，并递归 `extra`（list）；`extra` 元素是 str 直接收、
    是 dict 继续递归。**不收键名** —— 这正是 `{"obfuscated":true,"text":"1234567890"}`
    被误判的根因：键名 `obfuscated` / `true` / `text` 自己就凑满 3 个 ASCII 词。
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
    """B2：判据用的文本 —— 能解析成 JSON 对象就只取它的**文本载荷**，否则原样返回。

    解析失败 / 不是 dict ⇒ 原样（保持 B1 的口径）。这是**结构化**修正，不是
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


#: 「本来就该留英文」的 `why` 前缀（B8 / I-08）。命中任一即不进残留段。
#:
#: * `shape` / `shape:id`：键位是内部 ID（`CustomName` 与 `Name` 逐字相同等）；
#: * `coupled`：被选择器按名引用，翻了红石 / 交易 / `clear` 会全落空；
#: * `override:KEEP`：人工判了「保持英文」（人工决定不得被报告当成缺陷）；
#: * `protect:`：边框 / 标识符等保护集；
#: * `scoreboard:`：玩家看不见的 objective 显示名。
_BY_DESIGN_WHY_PREFIX = ("shape", "coupled", "override:KEEP", "protect:", "scoreboard:")

#: 保护终态：这两类状态本身就表示「已判定、正确地留英文」。
_BY_DESIGN_STATUS = ("kept", "skipped")


def _is_by_design(entry: Mapping[str, object]) -> bool:
    """B8 / I-08：该条是否属于「本来就该留英文」（残留段不该报它）。

    以前只看译文「像不像英文」，于是 `protect:border` 的边框串、`coupled` 的实体名、
    人工 `override:KEEP` 全被算进「残留英文（需人工确认）」—— 真图上千条正确结果被
    报成待确认，人工只能一条条对着 `why` 反查。状态与 `why` 本来就是判定结论，
    这里直接复用，不新增第三套口径。
    """
    if str(entry.get("status") or "") in _BY_DESIGN_STATUS:
        return True
    why = str(entry.get("why") or "")
    return why.startswith(_BY_DESIGN_WHY_PREFIX)


def _looks_english(text: str) -> bool:
    """单串判据：不含 URL / `"translate"` 字面量 / CJK，且 ASCII 词数 ≥ 门限。"""
    if not text.strip():
        return False
    if _URL_IN_TEXT.search(text):
        return False
    if '"translate"' in text:
        return False
    if _CJK.search(text):
        return False
    return len(_ASCII_WORD.findall(_payload_text(text))) >= RESIDUAL_MIN_WORDS


def _residual_text(entry: Mapping[str, object]) -> str | None:
    """B1-1：若该条的译文「看着还是英文」则返回判据用的文本，否则 `None`。

    判据（全部满足）：`translation` 是非空 list 且 `translation[0]` 是 `str`；
    不含 URL、不含 `"translate"` 组件字面量、不含 CJK，且**文本载荷**的 ASCII 单词数
    ≥ `RESIDUAL_MIN_WORDS`。

    B2：词数按 `_payload_text()` 取到的文本载荷统计（JSON 组件的键名不计词）。

    T02 E（issue 13）：**不再只判剥前缀后的串**。原来先剥 `[说话人]` 再判，
    于是 `[Caretakerio] Hello` 剥完只剩 1 个词、被 3 词门限放走 —— 说话人名字本身
    恰恰是**最该译却没译**的那部分（issue 14）。现在改成「剥前剥后各判一次，
    任一判成英文就入列」：前缀里若还留着 `Caretakerio`，剥前的判据会把它抓住。
    """
    #: B8 / I-08：`kept` / `skipped` 是 A.6 的保护终态，`why` 又落在几类「本来就该留英文」
    #: 的成因上 —— 它们进残留段等于把正确结果当成缺陷报（真图 6,000+ 条 `protect:border`）。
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


#: T12：`verify` 的指纹缓存文件名 / schema 号。
#:
#: 缓存的是「每个源文件下、每条条目的比对结论」，失效条件是**双侧**的：
#:   * 源文件 `(size, mtime_ns)` 变了（用户改了存档 / 上一轮 write 改过它）；
#:   * 条目的「期望值 / 状态 / `lang_kept`」变了（重翻、重写、人工改）。
#: 两侧都没变时，比对结论必然相同 —— 这是把结论复用，不是把判据放宽：
#: 统计范围仍是**全量** `entries.json`，缓存只省掉「把文件读回来」这一步。
VERIFY_CACHE = "verify.cache.json"
VERIFY_CACHE_SCHEMA = 1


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
    """`verify.cache.json` 的读写（T12）。**只复用结论，不改任何统计范围。**"""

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
        bucket = self.files.get(rel)
        if not isinstance(bucket, dict) or bucket.get("fp") != fp:
            bucket = {"fp": fp, "verdicts": {}}
            self.files[rel] = bucket
        bucket["verdicts"][str(entry.get("uid"))] = {
            "key": _verdict_key(entry),
            "ok": bool(ok),
        }
        self.misses += 1

    def save(self) -> None:
        """落盘；**只留本轮真正看过**的源文件（消失的文件不留残渣）。"""
        payload = {
            "schema": VERIFY_CACHE_SCHEMA,
            "files": {
                rel: dict(self.files[rel])
                for rel in sorted(self.seen)
                if isinstance(self.files.get(rel), dict)
            },
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


def _verify_entries(
    payload: Mapping[str, object],
    reader: apply.Reader,
    cache: Optional["_VerifyCache"] = None,
) -> Tuple[List[dict], List[dict], List[dict], List[dict], List[dict], List[dict]]:
    """返回 `(已翻, 该翻未翻, 仍英文, 失败态, 未校验, 残留英文)` 六组条目。

    `cache`（T12）只影响**怎么得到**「这一条在源里的值」：命中缓存就复用上一轮结论，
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
            # R38（QA 复核修正）：`translation[0] == original` 的**零字节空转**不得进
            # 「已翻」—— 源里没动过、译文就是原文，「比对通过」是同义反复。它们的明细
            # 一律由「空转」段（`_idle_body`）承载，这里只做剔除，不另开明细。
            # 判据与 `_idle_tiers()` / `_write_axes()` **共用同一谓词** `_is_noop_entry`
            # （I8：两处各写一份，口径迟早再漂）。
            if _is_noop_entry(entry):
                continue
            if _loc_type(entry) not in apply.SUPPORTED_LOCS:
                unverified.append(entry)
                continue
            # T12：先问缓存。命中就完全跳过「把源文件读回来」，结论与上一轮逐字相同。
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

    D40：**书页取首块**。`text` 页写回的是「整本重建 `pages` 列表」的结果 —— 译文超过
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
    """D40：按**书容器**分组，算出每本书的页条目 / 已翻页 / 拆出的溢出页。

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
    """D40：书本结论段 —— `text` 页拆页写回、`translate` 页只进语言文件。

    这一段的用途是**让两条写回路径都能被逐条核对**：
    `text` 页要能看出「翻了几页、拆出几页溢出页」；`translate` 页要能看出「书里引用了
    哪些键、其中哪些在语言文件里查不到」（查不到 ⇒ 切到简体中文仍是英文）。
    """
    pages = sum(int(row["pages"]) for row in rows)
    done = sum(int(row["done"]) for row in rows)
    overflow = sum(int(row["overflow"]) for row in rows)
    titles = [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if isinstance(entry.get("loc"), Mapping)
        and entry["loc"].get("carrier") == "book"
        and not book.is_book_page_entry(entry)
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
        "`translate` 页**一个字节都不改**，中文只写进资源包 `zh_cn.*` 的同名键。",
        "",
        f"- `text` 页条目 {pages} 条，涉及 {len(rows)} 本书，已翻 {done} 页",
        f"- 拆出的溢出页 {overflow} 页（全部落在存档里，不丢字）",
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
    """D40 修正 3：**逐本**核对「拆页写回后一个字都没丢」（需求 §四 不可妥协项）。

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
        # 所以不能拿 `cursor != len(pages)` 直接判（真图规则书整本都是 translate 页，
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


def _loc_type(entry: Mapping[str, object]) -> str:
    loc = entry.get("loc")
    if isinstance(loc, Mapping) and loc.get("type"):
        return str(loc["type"])
    return "null"


def _lang_satisfied(entry: Mapping[str, object], current: object) -> bool:
    """语言文件（8.5）的「已翻」判据：**目标 `zh_cn.*` 里该键有非空值**即算数。

    8.5 MUST「不覆盖已有 `zh_cn`」下，作者自译的值与我们的译文必然不同；若仍按
    逐字相等判，这些键会被永久列进「该翻未翻」，把真正的缺口埋掉。8.6 的「已写译文」
    在本载体上就只能理解成「目标文件里这个键不空」。
    """
    if _loc_type(entry) != "lang_key":
        return False
    return isinstance(current, str) and bool(current.strip())


def _cell(text: object, limit: int = 48) -> str:
    flat = str(text).replace("|", "\\|").replace("\t", " ").replace("\n", " ")
    return flat[:limit]


def _low_conf_rows(payload: Mapping[str, object]) -> List[dict]:
    """B1-2：低置信条目（`conf == "low"`）。

    它们**不派发、不写回**（`translate` 不进候选、`apply` 不进 `write_set`），所以既
    不会出现在「已翻」，也不该被算进「该翻未翻」——单独一段给人确认。与 residual 严格
    分账：residual 是「翻了但看着还是英文」，低置信是「根本没派发」，两条判据语义不同。
    """
    return [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if entries.conf_of(entry) == "low"
    ]


def _no_cjk_word_count(entry: Mapping[str, object]) -> int | None:
    """B1-1 统计用：译文无 CJK 且含 ≥1 个 ASCII 词 ⇒ 返回词数，否则 `None`。

    与 `_residual_text()` 的区别：这里**不**排 URL / `"translate"` 字面量、**不**设
    ≥3 词门限 —— 这张表是给用户看「全图整体干净度」的，口径越宽越好对账。
    B2：词数与残留判据同源（`_payload_text()`，JSON 组件只数文本载荷）。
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
    """B1-1：`report.md` 的「残留英文（需人工确认）」段正文（三个子节）。

    P2-4：两个子清单同样受 `INLINE_LIMIT` 约束，超出部分外置成
    `lists/residual-manual.txt` / `lists/residual-others.txt`。
    """
    manual = [
        entry for entry in residual if '"text"' in str(entry.get("original") or "")
    ]
    manual_uids = {str(entry.get("uid")) for entry in manual}
    others = [entry for entry in residual if str(entry.get("uid")) not in manual_uids]

    body: List[str] = [
        # B8 / I-08：文案必须**跟着常量走** —— 原来写死「≥3 个」，而 T02 E 已把门限改成 1，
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
            "全图「有译文 && 译文无任何中文 && 含 ≥1 个 ASCII 词」的条目，"
            "不受 ≥3 词门限限制（用来看整体干净度）。",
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
) -> List[str]:
    """B6：`report.md` 的「残留审计」段正文（四桶 + 明细 + 白名单用法）。

    P2-4：明细走同一条外置通路（`lists/residual-audit.txt`），内联行与外置行用
    `audit.row_line()` **同一份渲染**，逐字节相同。
    """
    body: List[str] = [
        "第二条读档路径：**不复用** `detect` 的条目流水线，只按「文本载体白名单 + 形状判据」"
        "重读一遍源，再拿回 `entries.json` 对账 —— 这样才兜得住「整段没建条目」这类漏扫。",
        "",
        "判据：`looks_text` → `auto_skip` → `keep_shape` → `protect` → `is_decoration` "
        "→ `is_fixed_slot` → ≥2 个 ASCII 单词且不含 CJK（单英文词放过：专名 / 缩写交人工）。",
        "",
        "| 桶 | 条数 | 含义 | 计入不达标 |",
        "| --- | --- | --- | --- |",
        f"| A 漏扫 | {counts.get('A', 0)} | 源里有可见英文，`entries.json` 里根本没有条目 | 是（R41） |",
        f"| B 漏写 | {counts.get('B', 0)} | 有条目但状态不是 `written`（含 `written_noop`） | 是（R41） |",
        f"| C 白名单 | {counts.get('C', 0)} | `lists/audit_allow.txt` 人工放行 | 否 |",
        f"| D 已裁决 | {counts.get('D', 0)} | `kept` / `skipped` / `version_exempt` / `unsupported` | 否 |",
        "",
        "白名单写法：`lists/audit_allow.txt` 每行 `路径|原文`（`路径` 可写 `source_file` 或 "
        "`field_path`；`#` 开头为注释）。写了才不计数 —— 这是唯一降噪口，别改判据。",
        "",
        "已知边界：`.mcfunction` 只扫**引号串**（组件 JSON 取内层 `text`）。裸位置参数"
        "（`say Hello` / `title @p title Victory`）不在本审计范围内，那类漏扫由 `entries` "
        "侧的提取路径负责（见既有 issue「四族引号位置参数」）。",
        "",
    ]
    body.extend(_section_body(list(rows), out_dir, "residual-audit", render=audit.row_line))
    # **总是**落一份全量清单（`_section_body` 只在超出内联上限时才写，且只写后半截）。
    # 审计的用途就是「照着这份名单逐条处理」，只给前 200 条等于没给。
    _write_list(out_dir, "residual-audit", list(rows), render=audit.row_line)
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


#: 6.6 / 3.1：全量段要求同时为 0 的五类终态（`version_exempt` 不计，另列清单）。
FIVE_FAILURES = ("rejected", "translate_failed", "ref_mismatch", "syntax_bad", "capacity_rejected")

#: 6.6 ③「固定条目」：固定槽的原因码（翻译键 / 运行时查询 / 作者已写好的中文）。
FIXED_WHY = ("exempt:translate", "exempt:runtime_query", "skip:nontext")

#: 6.6 ⑥ 失败态清单的六类终态：五类失败态 + `unsupported`。
#: `unsupported` **只**出现在这一段与 5.5 #1 的闸门里；它既不是「该翻未翻」（3.1 明说
#: 交付口径不是 `unsupported = 0`），也不进 6.6 的两段达标判定（`FIVE_FAILURES`）。
FAILURE_STATUSES = ("unsupported",) + FIVE_FAILURES

#: `--export-unsupported` 的产物名（3.6 辅助开关 / 6.6「必须可导出 unsupported 清单」）。
UNSUPPORTED_NAME = "unsupported.tsv"


#: T01：`syntax_bad` 的三档 `why`（分列显示用）与「已放行」的 warning 码。
#: 直接引用 `apply` 的常量，**不另起一套字符串**（I8：同一口径只写一份）。
SYNTAX_WHY_BAD_TRANSLATION = apply.H1_WHY_BAD_TRANSLATION
SYNTAX_WHY_UNLOCALIZED = apply.H1_WHY_UNLOCALIZED
SYNTAX_WHY_LEGACY = apply.RULE_H1_LINE
MISJUDGE_WHY = apply.H1_WHY_MISJUDGE


def _h1_misjudge_rows(out_dir: pathlib.Path) -> List[dict]:
    """`rejects.json` 里「体检器误判（已放行）」的行（T01：`why = H1_CHECKER_MISJUDGE`）。

    这些条目**不在** `entries.json` 的失败态里（它们照常写回、`status = written`），
    所以这一段只能从 `rejects.json` 取数 —— 那也是「放行但仍留痕」的唯一凭据。
    """
    rows = entries.load_rejects(pathlib.Path(out_dir) / "rejects.json")
    return [row for row in rows if str(row.get("why") or "") == MISJUDGE_WHY]


def _syntax_bad_body(payload: Mapping[str, object], out_dir: pathlib.Path) -> List[str]:
    """6.6「命令结构异常」正文：按 T01 的三档 `why` 分列 + 单列「体检器误判（已放行）」。

    为什么必须分列：三档的处置完全不同 —— `H1_LINE_BAD_TRANSLATION` 是真坏译文
    （该槽退回英文），`H1_LINE_UNLOCALIZED` 是定位不到槽（整行退回），
    `H1_CHECKER_MISJUDGE` **已经写回去了**（只是留痕）。混在一个数字里会让人以为
    「32 条结构异常」都是要人工兜的坏译文，实际上它们全是体检器误判（issue 16/17）。
    """
    rows = [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("status") or "") == "syntax_bad"
    ]
    body: List[str] = [
        "三档按 `why` 分列（T01 原行基线差分）：只有前两档是**真的没写回去**。",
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
            uids = row.get("uid")
            ids = "、".join(str(item) for item in (uids if isinstance(uids, list) else [uids]))
            body.append(f"- `{ids}` {_cell(row.get('original'))!r}（{row.get('reason')}）")
        if len(warned) > INLINE_LIMIT:
            body.append(f"- …（其余 {len(warned) - INLINE_LIMIT} 条见 rejects.json）")
    body.append("")
    return body


def _failure_counts(payload: Mapping[str, object]) -> Dict[str, int]:
    """五类失败态各自的条数（4.4 的正常终态，`verify` 只统计不改状态）。"""
    tally = {name: 0 for name in FIVE_FAILURES}
    for entry in payload["entries"]:  # type: ignore[index]
        status = str(entry.get("status") or "")
        if status in tally:
            tally[status] += 1
    return tally


def _fixed_rows(payload: Mapping[str, object]) -> List[dict]:
    """6.6 ③ 固定条目：固定槽（翻译键 / 运行时查询 / 作者原有中文）条目。"""
    return [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("why") or "") in FIXED_WHY
    ]


def _by_design_rows(payload: Mapping[str, object]) -> List[dict]:
    """6.6 ② 「本来不该翻」：`kept` / `skipped` 且原文非空 —— 属**正确结果**。"""
    return [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("status") or "") in ("kept", "skipped")
        and str(entry.get("original") or "")
    ]


def _mixed_rows(payload: Mapping[str, object]) -> List[dict]:
    """6.6 ④ 中英混排：译文里**同时**含中文与 2 个以上连续 ASCII 字母（供人工抽检）。

    规格未给形式化定义，这里取最保守的可判定口径：只列出来给人看，**不算失败**、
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


def _file_failed_rows(
    out_dir: pathlib.Path, manifest: Mapping[str, object]
) -> Dict[str, object]:
    """6.6 ⑦ / 8.6：失败文件清单 + 已替换文件清单（数据源＝`manifest.write_*`）。

    `write` 与 `verify` 在 `run` 里是两次独立调用，文件级事实必须由 `write` 落到
    `manifest.write_failures` / `manifest.write_replaced`（与 `manifest.scan_failures`
    同形状），否则 `report.md` 只能写出条数、列不出文件名 —— 而 4.7 要求两段清单。
    原因码只取 `FILE_FAILURE_CODES`（`FS_WRITE` / `ZIP_CHECK`），文件缺失时不猜。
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
    """6.6 ⑥ 失败态清单：六类终态逐条摊开（只有 `unsupported` 进 5.5 #1 的闸门）。

    T09：每类明细改走 `_section_body()` 外置（`lists/failed-<status>.txt`）。
    真图里 `translate_failed` / `rejected` 各能上千条，全内联是这个段最容易撑爆报告的
    地方；段头 `### rejected（1234）` 里的数字仍是**全量**。
    """
    body: List[str] = [
        "五类失败态（`rejected` / `translate_failed` / `ref_mismatch` / `syntax_bad` / "
        "`capacity_rejected`）计入 6.6 的两段达标判定；`unsupported` 只在此列出。",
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
    return body


def _failure_line(entry: object) -> str:
    """失败态明细行（与 T09 之前逐字节一致）。"""
    item = entry if isinstance(entry, Mapping) else {}
    return (
        f"- `{item.get('uid')}` {_cell(item.get('original'))!r}"
        f"（{item.get('source_file')} · {item.get('field_path')}"
        f" · why={item.get('why')}）"
    )


#: T05/R46：除失败态外，还视作「运行时会被英文覆盖」风险的两态。
#: `todo` = 命令侧还没翻；`idle_pending` = 空转待人工 —— 两者都不是失败态
#: （`FAILED_STATUSES` 不收），但对「命令会整面盖英文」这件事同样致命。
RUNTIME_OVERRIDE_EXTRA_STATUSES: frozenset = frozenset({"todo", "idle_pending"})


def _runtime_override_rows(payload: Mapping[str, object]) -> List[dict]:
    """T05/R46：「运行时会被英文覆盖」的命中行（**只报不改**，R16）。

    取 `scan.runtime_override_map()`（命令侧文本 → 静态牌 的唯一实现，I8），
    对命令侧再筛状态：`status ∈ FAILED_STATUSES ∪ {todo, idle_pending}`，
    且该文本确实也出现在静态 `front_text.messages` 里 —— 两个条件缺一不可。
    每行一个**去重后的文本值**（施工单验收口径「N 个去重值」）。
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
    """T05/R46 段正文。每行：文本 ← 命令条目（状态、来源） ↔ 静态牌位置。"""
    if not rows:
        return ["无"]
    body: List[str] = [
        "判据：命令侧条目（`cmd_snbt` / `line_key`，命令文本含 front_text+messages /"
        " written_book_content+pages / click_event）状态属失败态 ∪ {todo, idle_pending}，"
        "且其文本也出现在静态 `front_text.messages` 里 —— 玩家触发该命令时，"
        "牌子 / 书会被英文整面盖回去（R46）。**只报不改**（R16）："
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
    """6.6 / 3.6「必须可导出 `unsupported` 清单」：写 `unsupported.tsv`（补表输入）。

    列口径面向「补 `registry` 条目」：`uid` / `source_file` / `field_path` /
    `pattern`（`loc = null` 时原文首词即未认领的结构入口）/ `stable_key` / `original`。
    `stable_key` 取 `entries.json` 顶层 `stable_keys[uid]`（4.7 唯一口径，不重算）。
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
) -> None:
    """`stats.json` 的 `verify` 段（4.7）：记**验收时的观测值**（`set`，幂等）。

    `verify` 是只读阶段，不改条目状态 —— 所以本段记的是「此刻 `entries.json` 里各终态
    有多少条」，同一份 `entries.json` 重跑得到完全相同的值。`file_failed` /
    `scan_failed` 不在此重记（文件级事实，产出方是 `write` / `scan`）；其余 12 个键
    在本段都有观测值，4.7 的 14 键无死键（对照表见 `stats.COUNT_PRODUCERS`）。

    `protected_skipped` 取 `status = skipped` 的条数，与 `scan` 的
    `scan.protected_skipped` **同口径**（`scope:level-dat` / `scope:vanilla` 都是
    `skipped`）；`kept` 是 A.6 的另一类保护终态（边框 / 形状 / `exempt`），不在本键内 ——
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
    # B6：残留审计（A 漏扫 + B 漏写）是 `verify` 的只读观测值
    counter.set("verify", "audit_residual", int(counts.get("audit_residual", 0)))
    path = out_dir / "stats.json"
    payload_stats: object = {}
    if path.is_file():
        try:
            payload_stats = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload_stats = {}
    if not isinstance(payload_stats, dict):
        payload_stats = {}
    payload_stats["verify"] = counter.to_dict()["verify"]
    path.write_text(
        json.dumps(payload_stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    # B8 / I-08：阶段收尾追加一行快照（`stats.verify.jsonl`）
    stats.snapshot(out_dir, "verify", payload_stats)


def _count_status(payload: Mapping[str, object], status: str) -> int:
    """`entries.json` 里某终态的条数。"""
    return sum(
        1 for entry in payload["entries"] if str(entry.get("status") or "") == status
    )


# --------------------------------------------------------------------------
# T02 D：写回三轴（定案口径，不得混）
# --------------------------------------------------------------------------


def _is_noop_entry(entry: Mapping[str, object]) -> bool:
    """T02：该条是否「零字节空转」—— `translation[0]` 与 `original` 逐字相同。

    这是**报告侧**的兜底判据（旧产物没有 `write.accepted_noop` 时用它现算）；
    正常路径直接读 `status == "written_noop"`（写回侧已判过，I8 不重复判）。
    """
    translation = entry.get("translation")
    if not isinstance(translation, list) or not translation:
        return False
    return translation[0] == str(entry.get("original") or "")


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
    """T02 D 的三轴取数 —— **唯一实现**，报告抬头与摘要表都从这里读。

    | 轴 | 取数 | 语义 |
    | --- | --- | --- |
    | verify 轴 | `status == "written"` 的条数 | 验收观测值：含历史累计与空转，**不是**覆盖率 |
    | write 轴 | `stats.write.written` | 本轮真实字节变更条数 = 唯一干净的覆盖率轴 |
    | 空转 | `stats.write.accepted_noop` | 译文与原文逐字相同、源文件零字节变更 |

    旧产物（T02 之前的 `write`）没有 `accepted_noop` 这一键，且 `write.written` 只是
    **最后一轮增量**（真图那轮只写了 349 条，而累计 20,504）—— 直接拿来当覆盖率轴会
    读到 349，比不报还误导。所以缺键时按 `entries.json` 现算累计口径，并置
    `source = "entries"` 让报告**明写**来源，不假装那是 `stats` 的数。
    """
    rows = list(payload["entries"])  # type: ignore[index]
    verify_written = sum(1 for entry in rows if str(entry.get("status") or "") == "written")
    written_rows = [
        entry
        for entry in rows
        if str(entry.get("status") or "") in ("written", "written_noop")
    ]
    derived_noop = sum(1 for entry in written_rows if _is_noop_entry(entry))
    derived_written = len(written_rows) - derived_noop

    group = _read_stats_group(out_dir, "write")
    stats_noop = group.get("accepted_noop")
    if isinstance(stats_noop, int) and not isinstance(stats_noop, bool):
        return {
            "verify": verify_written,
            "write": _int_of(group.get("written")),
            "noop": stats_noop,
            "source": "stats",
            "cumulative": len(written_rows),
        }
    return {
        "verify": verify_written,
        "write": derived_written,
        "noop": derived_noop,
        "source": "entries",
        "cumulative": len(written_rows),
    }


def _idle_tiers(payload: Mapping[str, object]) -> dict:
    """T02：把「零字节空转」按 `classify.idle_shape()` 重新分层（各档条数 + 待人工明细）。

    只对**空转条目**跑（真图 6,673 条，秒级），不碰其余 16 万条。
    `reject` / `idle_pending` 两档是「该翻未翻」的输入（R35 独立验收门）。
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
    """T02 D：`report.md` 的「空转」独立段（明细走这一段，不再混进「已翻」）。"""
    body: List[str] = [
        "判据：`translation[0] == original`（译文与原文逐字相同）⇒ 源文件零字节变更，"
        "`status = written_noop`、`why = NOOP_SAME_BYTES`。**它们不是「已翻」**。",
        "",
        f"| 形状分档（`classify.idle_shape`） | 条数 | 处置 |",
        "| --- | --- | --- |",
        f"| (a) 合法保留（内部 ID / `LastOutput` / 符号 / 品牌缩写） | {tiers['kept']} | 不算缺陷（R7/R8/R43） |",
        f"| (b) 该翻未翻（方括号 UI / 全大写牌面词 / 人名） | {tiers['reject']} | 计入 R35 验收门 |",
        f"| (c) 待人工裁决（自由文本） | {tiers['idle_pending']} | 计入 R35 验收门，逐条列在下面 |",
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
    """6.6「全图命令体检（E11，只读）」：对**全部命令文件与 NBT 命令槽**跑一次 `cmd_issue`。

    与 8.4 的分工：8.4 只验本次重建的行，本项验**全量现状** —— 本次一个字节没碰的文件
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


#: B4：可视化文字素材清单的判据（**只看路径**，不做 OCR、不判是否含英文、不进翻译流水线）。
VISUAL_PNG_SUFFIX = ".png"
#: 字体相关的两个目录特征：`assets/<ns>/font/*.json`（provider 引用）与
#: `assets/<ns>/textures/font/*`（字形图 / 位图字体）。
VISUAL_FONT_HINTS = ("/font/", "/textures/font/")
#: 附录里每类最多列多少条路径（真图 PNG 可能上百张，全量列会把 report.md 撑爆）。
VISUAL_LIST_CAP = 60
#: 「按目录归组」表格最多列多少行。
VISUAL_TABLE_CAP = 30


def _visual_kind_of(rel: str) -> str | None:
    """把一条相对路径判成 `"png"` / `"font"` / `None`（B4）。"""
    lower = rel.lower()
    if lower.endswith(VISUAL_PNG_SUFFIX):
        return "png"
    if any(hint in lower for hint in VISUAL_FONT_HINTS):
        return "font"
    return None


def _visual_dir_of(rel: str) -> str:
    """路径的目录部分；zip 内的条目保留 `<zip 名>::` 前缀，便于人直接去翻包。"""
    head, _sep, _tail = rel.rpartition("/")
    return head or "."


def _visual_text_assets(root: str) -> dict:
    """B4：扫「可视化文字素材」并归组 —— `{"png": [...], "font": [...], "zips": n}`。

    来源两处（都只读）：

    * 存档 / 资源包目录里落地的 `assets/**`（`os.walk` 只在目录名恰为 `assets` 时下钻，
      不遍历整个存档，避免拖慢 `verify`）；
    * `resourcepacks/*.zip` 的 `namelist()`（zip 内的路径加 `包名::` 前缀）。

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
    """B4：`report.md` 附录正文（数量 + 按目录归组 + 路径清单）。"""
    png = [str(item) for item in assets.get("png") or []]  # type: ignore[union-attr]
    font = [str(item) for item in assets.get("font") or []]  # type: ignore[union-attr]
    zips = int(assets.get("zips") or 0)
    counts: Dict[str, Dict[str, int]] = {}
    for rel in png:
        counts.setdefault(_visual_dir_of(rel), {"png": 0, "font": 0})["png"] += 1
    for rel in font:
        counts.setdefault(_visual_dir_of(rel), {"png": 0, "font": 0})["font"] += 1

    body: List[str] = [
        "B4：**只看路径**的可视化文字素材清单 —— 不做 OCR、不判是否含英文，"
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
    """6.6 全量段：`该翻未翻 = 0` **且** 五类失败态全为 0 才算达标。

    D40 修正 3 追加 `book_gaps = 0`：拆页写回的书必须能逐字拼回译文（需求 §四
    「绝不丢字」是不可妥协项）。它和 `missing` **同级** —— 溢出页丢了一片字，
    「该翻未翻」照样是 0，只有这道判据能看见。
    """
    lines: List[str] = []
    ok = True
    if empty_input:
        lines.append("- 空输入（5.5）：无可译文本，本段按 0 条计")
    # B5 / I-06：两个名字必须分清 —— `missing` 是「有译文但与源里现值不符」的明细，
    # R35 门是 `should_translate`（在下面单列）。同一个词指两个集合是本条 issue 的根因。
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
    for name in FIVE_FAILURES:
        value = int(failures.get(name, 0))
        lines.append(f"- {name} = {value}")
        ok = ok and value == 0
    lines.append(f"- 判定：{'达标' if ok else '不达标'}（统计范围＝全量 `entries.json`）")
    return ok, lines


def _byte_mismatch_uids(
    inside: Sequence[Mapping[str, object]], reader: apply.Reader
) -> List[str]:
    """重放集合里「状态说写完了、但源里的字节不是译文」的 uid（T12）。

    为什么要单独一列：`written` 只是 `write` 阶段**自己**打的标。它之后源文件仍可能
    没真正带上译文（写回被回滚、用户手动改回、同组其它条目把它顶掉），这时重放段
    的五类失败态全是 0、`非 written` 也是 0 —— 老口径照样报「达标」。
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
        if _loc_type(entry) not in apply.SUPPORTED_LOCS:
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
    """6.6 重放段：**本次重放集合内**五类为 0，被扩展的同组条目全部 `written`，
    且**集合内字节不符为 0**（T12：`written` 的标不算数，源里的字节才算）。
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
    for name in FIVE_FAILURES:
        value = sum(1 for entry in inside if str(entry.get("status")) == name)
        lines.append(f"- 集合内 {name} = {value}")
        ok = ok and value == 0
    not_written = [
        str(entry["uid"])
        for entry in inside
        # T02：`written_noop` 也算「已写回」—— 重放一条译文==原文的条目，写回层零字节
        # 变更，但它确实走完了流程；把它算成「未完成」会让重放段永远不达标。
        if str(entry.get("status")) not in ("written", "written_noop")
    ]
    lines.append(f"- 集合内非 `written` 条目：{len(not_written)} 条")
    ok = ok and not not_written
    # T12：字节口径。`not_written` 看的是状态，这里看的是**源里的实际内容**。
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


#: P2-4：单段最多**内联**多少条明细；超出的写进 `lists/<slug>.txt`。
#:
#: 真图的 `## 已翻` 有 5,000+ 行、`## 该翻未翻` 上千行 —— `report.md` 涨到几 MB，
#: 编辑器打开就卡，而真正要看的只有「有多少条、头几条长什么样」。前 200 条足够
#: 判断性质，剩下的外置成 TSV 供 `grep` / Excel 打开。
INLINE_LIMIT = 200

#: 外置清单里单个字段最多保留多少字符（一行上万字符的原文会让 TSV 没法看）。
LIST_CELL_LIMIT = 200


def _clip(text: str, limit: int = LIST_CELL_LIMIT) -> str:
    """截断到 `limit` 字符，超出时以省略号收尾。"""
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _list_line(entry: Mapping[str, object]) -> str:
    """外置清单的一行：`uid<TAB>status<TAB>原文→译文<TAB>路径`（字段内制表符换成空格）。"""
    uid = str(entry.get("uid") or "")
    status = str(entry.get("status") or "")
    original = _clip(str(entry.get("original") or "")).replace("\t", " ")
    expected = _clip(str(_expected(entry) or "")).replace("\t", " ")
    where = _clip(
        f"{entry.get('source_file')} · {entry.get('field_path')}"
    ).replace("\t", " ")
    return f"{uid}\t{status}\t{original}→{expected}\t{where}"


def _write_list(
    out_dir: pathlib.Path,
    slug: str,
    rows: Sequence[object],
    render: Optional[Callable[[object], str]] = None,
) -> pathlib.Path:
    """把超出内联上限的行写进 `out_dir/lists/<slug>.txt`，返回该路径。

    `render`（T09）：与内联侧**同一份**渲染函数 —— 外置文件里的每一行与它本来会内联
    的那一行逐字节相同（口径统一，不另生一套格式）。
    """
    base = pathlib.Path(out_dir) / "lists"
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{slug}.txt"
    line_of: Callable[[object], str] = render if render is not None else _list_line
    body = "\n".join(line_of(entry) for entry in rows)
    path.write_text((body + "\n") if body else "", encoding="utf-8")
    return path


def _section_body(
    rows: Sequence[object],
    out_dir: pathlib.Path | None = None,
    slug: str = "",
    render: Optional[Callable[[object], str]] = None,
) -> List[str]:
    """某一段的正文（无行时写「无」）。

    P2-4：段内最多内联 `INLINE_LIMIT` 条，其余写进 `out_dir/lists/<slug>.txt`，
    并在段尾补一行 `- …（其余 N 条见 lists/<slug>.txt）`。

    **数字仍按全量算**：段头 `## 已翻（5321）` 里的 5321 是总数，不是内联条数 ——
    报告首先要回答「有多少」，明细只是佐证。没给 `out_dir` / `slug` 时（自测与
    内部调用）也**不静默丢**：退化成一行「其余 N 条未内联」，让人知道被截了。

    T09：`render` 让**别的段**（`check._gap_body` 的缺口明项、`report._failure_body`
    的失败态明细）复用同一条外置通路。以前它们各自循环 `for item in items: body.append(...)`
    —— 一份 5,000 条的缺口段就这样把报告撑爆，而库里已经有一个现成的「内联 + 外置」
    实现（I8：口径只该有一份）。
    """
    if not rows:
        return ["无"]
    line_of: Callable[[object], str] = render if render is not None else _entry_line
    body: List[str] = [line_of(entry) for entry in rows[:INLINE_LIMIT]]
    rest = list(rows[INLINE_LIMIT:])
    if not rest:
        return body
    if out_dir is not None and slug:
        # 条目段的外置文件仍是 TSV（`_list_line`：uid/status/原文→译文/路径，可直接
        # 用 Excel 打开）；给了 `render` 的其它段（缺口 / 失败态）沿用同一渲染，
        # 保证「外置的那一行」与「本来会内联的那一行」逐字节相同。
        path = _write_list(out_dir, slug, rest, render=render)
        body.append(f"- …（其余 {len(rest)} 条见 lists/{path.name}）")
    else:
        body.append(f"- …（其余 {len(rest)} 条未内联）")
    return body


def _entry_line(entry: object) -> str:
    """条目行（`_section_body` 的默认渲染，与 P2-4 时期逐字节一致）。"""
    item = entry if isinstance(entry, Mapping) else {}
    return (
        f"- `{item.get('uid')}` [{item.get('status')}] "
        f"{_cell(item.get('original'))!r} → {_cell(_expected(item))!r}"
        f"（{item.get('source_file')} · {item.get('field_path')}）"
    )


#: T09：`report.md` 的**体积预算**（超预算只告警，**不计入不达标**）。
#:
#: 「只告警」是**硬约束**，不是偷懒：报告是给人看的交付物，它的体积不改变「翻译做完了
#: 没有」这个事实。把人卡在「再删几条明细才能过关」上毫无意义 —— 真正的判据在
#: 「全量达标状态」段。用例 `case_report_size_budget` 就钉这一条（超预算时 `ok` 不变）。
REPORT_MAX_BYTES = 2 * 1024 * 1024

#: 块级明细上限 = `INLINE_LIMIT`。**按块判，不按段判**（QA 裁决 1）。
#:
#: 为什么不能按段：一道缺口 5,394 项是**合法**的（每道闸门各自外置），三道 5,000 项
#: 的段共 600 多行也照样合法 —— 段级行数把它们判成超预算（不该报却报），而单道
#: 真产物 206 行 < 旧的 210 又漏报（该报不报）。两头都不准。
#:
#: 现在判的是「**一次外置块**里到底内联了多少条明细」：`_section_body()` 的结构保证
#: 内联 ≤ `INLINE_LIMIT` 并把其余写进 `lists/<slug>.txt`、段尾留一行指引。所以
#: 「一个连续明细块既超过上限、又**没有**指引行」就是唯一的违规形态（= 有人绕过了
#: 外置通路，直接往段里灌明细），这条判据正好只抓它。
BLOCK_DETAIL_LIMIT = INLINE_LIMIT

#: 段尾那行指引的起始串（它也算 `- ` 开头，但**不是**明细，不能计入块内条数）。
_POINTER_PREFIX = "- …（其余"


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
) -> None:
    """把 `## <title>` 段替换为 `body`；文件或段不存在则追加（4.6 `report.md` 合并口径）。

    `check` / `validate` / `verify` 各自只负责自己那几段，**不得重写**别人的段。
    段头允许带计数后缀（`## 拒收清单（3）`），匹配以 `## <title>` 为前缀，
    替换时用 `heading` 渲染实际段头 —— 这样同段不会被追加两次。

    P2-4 `first=True`：新段插到**第一个 `## ` 之前**（抬头下面），用于「摘要」这类
    必须第一眼看到的段。旧段已存在时会被**搬**到最前（先删原位再插入），所以连跑两次
    报告的顺序是收敛的，不会一次前一次后。
    """
    target = pathlib.Path(path)
    existing = target.read_text(encoding="utf-8") if target.is_file() else ""
    lines = existing.splitlines()
    prefix = f"## {title}"
    rendered = heading or prefix

    start = None
    for index, line in enumerate(lines):
        if line == prefix or line.startswith(prefix + "（") or line.startswith(prefix + "("):
            start = index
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
    target.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")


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


def run(
    root: str,
    work: str = scan.DEFAULT_WORK,
    replay: Mapping[str, object] | None = None,
    export_unsupported: bool = False,
) -> dict:
    """执行 `verify`；返回 `{"ok", "out_dir", "counts", "messages"}`。

    `replay`（3.6 / 6.6）：带 `--only` 的重放 `run` 传 `entries.prepare_replay()` 的返回值，
    此时 `ok` 按**重放集合段**判，全量段仍照常写出、但不作为本次成败依据。
    `export_unsupported`：把 `unsupported` 清单导出成补表输入（`unsupported.tsv`）。

    输出分类照 6.6 七类 + `version_exempt` 清单 + D28 的两段组清单（由 `translate` 写）+
    E11 全图命令体检 + 6.6 的两段达标状态（全量 / 重放）。
    """
    messages: List[str] = []
    out_dir = scan.out_dir_for(root, work)
    entries_path = out_dir / "entries.json"
    if not entries_path.is_file():
        raise apply.ApplyError(f"缺少 {entries_path.name}，请先跑 scan")
    try:
        payload = entries.load(entries_path)
    except entries.EntriesError as exc:
        raise apply.ApplyError(f"entries.json 不可用: {exc}") from exc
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
    # T06/R4：旧产物（schema 1）拒跑 —— 抬头阶段与 verdict 都从阶段链派生。
    schema_problem = scan.schema_error(manifest)
    if schema_problem:
        raise apply.ApplyError(schema_problem)

    reader = apply.Reader(source_map)
    # T12：指纹缓存。**判据不变、范围不变**，只省「把没变的文件读回来」这一步。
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
    # D40 修正 3：逐本完整性（拆页写回后逐字拼回必须等于译文）。放在 `_verify_entries`
    # 之后 —— 后者判「每条首块写对了没」，这里判「整本一个字都没丢」，两道互补。
    book_gaps = _book_completeness(payload, reader)
    low_conf = _low_conf_rows(payload)
    version_exempt = manifest.get("version_exempt") or []
    cleared = [
        entry
        for entry in payload["entries"]
        if entries.is_face_entry(entry)
        and str(entry.get("original") or "")
        and isinstance(entry.get("translation"), list)
        and entry["translation"]
        and entry["translation"][0] is None
    ]

    # B6：残留审计 —— 第二条读档路径（不复用 detect 的条目流水线）。
    # 只读；源读不出来不算验收失败（降级成空结果 + 一句 message），否则一次 IO 抖动
    # 就会把「翻完了」判成「不达标」，而审计本身只是补洞用的旁路。
    try:
        audit_result = audit.audit(root, payload, out_dir)
    except audit.AuditError as exc:
        audit_result = {"rows": [], "counts": {"A": 0, "B": 0, "C": 0, "D": 0, "residual": 0},
                        "lang": {"files": 0, "keys": 0, "missing": 0, "same": 0}}
        messages.append(f"残留审计未跑（{exc}）；本项按 0 条计")
    audit_rows = list(audit_result["rows"])
    audit_counts = dict(audit_result["counts"])
    audit_lang = dict(audit_result["lang"])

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
        # B6：残留审计四桶（A+B 才是 `audit_residual`）
        "audit_missing": int(audit_counts.get("A", 0)),
        "audit_unwritten": int(audit_counts.get("B", 0)),
        "audit_allowed": int(audit_counts.get("C", 0)),
        "audit_decided": int(audit_counts.get("D", 0)),
        "audit_residual": int(audit_counts.get("residual", 0)),
    }
    # P1-1：待翻条目拆两个口径（与 scan / check 共用 `scan.todo_split` 一份实现）。
    # 「仍英文」那一栏**看不见空槽** —— 它要求 `original` 非空，而空槽正是原文为空
    # 的那批（告示牌空行、空书名）。不把这两行列出来，报告就会说「剩下的都翻完了」，
    # 而 `todo` 里其实还挂着几百条翻不出来的空槽。`verify` 一般在 `write` 之后跑，
    # 那时这两个数多半是 0 —— 0 也是一句实话：状态已全部离开 `todo`。
    counts["todo_with_text"], counts["todo_empty"] = scan.todo_split(payload["entries"])
    # T02 D：写回三轴 + 空转分层 + R35 独立验收门（只作门，不是栏目）
    axes = _write_axes(out_dir, payload)
    tiers = _idle_tiers(payload)
    counts["write_axis"] = axes["write"]
    counts["noop"] = axes["noop"]
    counts["idle_pending"] = _count_status(payload, "idle_pending")
    # 「该翻未翻」= 已派发却没译出来（`still_english`）+ 空转里非 (a) 档 + 待人工裁决。
    # `todo_with_text` 里 `conf == "low"` 的那部分不算 —— 它们按 B1-2 的设计就是
    # 「不派发、单列待人工」（见「低置信」段），把它计进 R35 门会让「低置信」这个既有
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
    fixed = _fixed_rows(payload)
    mixed = _mixed_rows(payload)
    # I-03e：非英文源（照翻）条数 —— 只是报告口径，不新增状态、不进任何闸门。
    non_english_source = sum(
        1
        for entry in payload["entries"]  # type: ignore[index]
        if classify.is_non_english_source(str(entry.get("original") or ""))
    )
    # I-03b：没被 setdisplay / objectives list 引用到的 objective 显示名（不翻）。
    # 只报数，不新增状态、不进闸门 —— 结论已落在 `why` 上，这里只是让它可见。
    scoreboard_unreferenced = sum(
        1
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("why") or "") == "scoreboard:unreferenced"
    )
    # I-06：被归一化重写过的条目（`why = consistency:normalized`，状态仍 accepted）。
    # 只报数：改写发生在 validate、write 成功后会清 `why`，所以这一行是「本轮改写过」。
    normalized_entries = sum(
        1
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("why") or "") == "consistency:normalized"
    )
    # B8 / I-08：四槽全空的告示牌面 —— 状态是 `todo` 但没有原文可翻（不是「该翻未翻」）。
    # 它们不进 R35 门，也不该让人在 `todo` 计数里找不着解释。
    empty_slots = sum(
        1
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("status") or "") == "todo"
        and str(entry.get("why") or "") == "face:empty-slot"
    )
    # I-12：两类结论单列（人工改判 / 机器耦合），理由见下面的段头
    keep_override = [
        entry
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("why") or "") == "override:KEEP"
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
    # T05/R46：命令侧文本命中静态牌 ⇒「运行时会被英文覆盖」（只报不改，R16；
    # 不计入全量达标判定 —— 达标判据只按既有六类失败 + R35 门，本段是纯告警）
    runtime_override_rows = _runtime_override_rows(payload)
    counts["runtime_override"] = len(runtime_override_rows)
    # T07：`rejects.json` 里的**当前有效**拒收（任何阶段、任何规则）。
    # 以前它有写没人读：`write_stage_rejects` 每轮都在维护这份清单，但没有任何判定
    # 消费它 —— 带着一串「该人工补表」的拒收照样能报「达标」（R35 的需求缺口）。
    rejects_now = len(entries.load_rejects(out_dir / "rejects.json"))
    counts["rejects_now"] = rejects_now

    full_ok, full_body = _full_status(counts, failures, not payload["entries"])
    # T02 D：R35 的独立验收门接进全量段（「该翻未翻」= 0 才算达标）。
    # `_full_status()` 的最后一行是「判定：…」，先把这行取出来，等下面的新判据
    # 都并完、`ok` 定了再放回去 —— 否则判定行会出现在依据之前（读起来是倒的）。
    judgement_line = full_body.pop() if full_body and full_body[-1].startswith("- 判定：") else ""
    full_body.append(
        f"- 该翻未翻（R35 门）= {counts['should_translate']}（空转非 (a) 档"
        f" {counts['noop_should_translate']} + idle_pending {counts['idle_pending']}"
        f" + 已派发未翻 {counts['still_english']}）"
    )
    full_ok = full_ok and counts["should_translate"] == 0
    # T07 / R35：当前有效拒收非 0 ⇒ 不达标。它进的是**判定**（不是新栏目）：
    # 拒收意味着有一条该翻的没落进源里、且需要人工补表，那正是「验收不通过」的定义。
    full_body.append(
        f"- 当前有效拒收（`rejects.json`）= {rejects_now}"
        "（R35：非 0 即不达标；明细见「拒收清单」段，历史见 `lists/rejects-history.jsonl`）"
    )
    full_ok = full_ok and rejects_now == 0
    # B1-1 / T02 E：残留英文**计入不达标**（`RESIDUAL_BLOCKS = True`，R41 不得仅告警）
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
    # B6 / R41：残留审计（A 漏扫 + B 漏写）**计入不达标** —— 它兜的正是「整段没建条目」
    # 与「有条目始终没写回」这两类，只告警就等于把 R41 又放宽回去。
    # 不并进 `should_translate`：B 里绝大多数条目已在「仍英文 / 明细」里统计过，相加会
    # 重复计数；门的效果相同（非 0 即不达标），数字却不虚高。
    full_body.append(
        f"- 残留审计（A 漏扫 {counts['audit_missing']} + B 漏写 {counts['audit_unwritten']}）"
        f" = {counts['audit_residual']}（C 白名单 {counts['audit_allowed']} /"
        f" D 已裁决 {counts['audit_decided']} 不计入；明细见「残留审计」段）"
    )
    full_ok = full_ok and counts["audit_residual"] == 0
    if judgement_line:
        full_body.append(
            f"- 判定：{'达标' if full_ok else '不达标'}（统计范围＝全量 `entries.json`）"
        )
    if low_conf:
        full_body.append(
            f"- 低置信 = {len(low_conf)}（不派发 / 不写回，单列待人工确认，不计入本段）"
        )
    if replay is None:
        replay_ok: bool | None = None
        replay_body = ["不适用：本次不是 `--only` 重放 `run`（本段只在重放时判定）"]
    else:
        replay_ok, replay_body = _replay_status(payload, replay, reader)

    # QA 复核未 1：**抬头与正文同源** —— 先把本轮结论算出来、写进 manifest，再取抬头。
    #
    # 之前抬头只看 `manifest.gate` 与「阶段链尾是否 `verified`」，而阶段链是单调的：
    # 达标过一次就永远停在 `verified`，于是「先达标、后出现拒收」的第二轮抬头照样印
    # `pass`，正文却写「不通过」—— 报告第一行又说了一次假话。
    round_ok = full_ok if replay is None else bool(replay_ok)
    # true / false **都写**：只写 true 的话上一轮的 true 会残留，等于没修。
    manifest[VERIFY_OK_KEY] = bool(round_ok)

    # T06：抬头两行都从 `manifest` 派生（阶段名 + 互斥 verdict），不再写死 `verified`。
    head_stage = header_stage(manifest)
    head_verdict = header_verdict(manifest)
    lines: List[str] = [
        "# mc-l10n 验收报告",
        "",
        f"- 输入：`{manifest.get('root', root)}`（kind={manifest.get('kind')}）",
        f"- 版本：{manifest.get('mc_version')} / {manifest.get('mc_band')}"
        f"（{manifest.get('version_source')}；词库档位 {manifest.get('snapshot_tier')}）",
        f"- 阶段：{head_stage}",
        f"- 判定：{head_verdict}（{_verdict_note(manifest, head_verdict)}）",
        # T02 D：三轴并列写进抬头 —— 以前抬头只有一个「已翻（20,504）」，那是 verify 轴的
        # 观测值（含空转），被当成覆盖率读就会虚高一大截。三行都在，且各自注明轴名。
        "- 写回口径（**三轴并列，不得互相顶替**）：",
        f"  - verify 轴 `stats.verify.written` = {axes['verify']:,}"
        "（`entries.json` 里 `status=written` 的条数：含历史累计与空转，**不是**覆盖率；"
        f"逐条在源里比对通过的另有 {len(done):,} 条，见「已翻」段）",
        f"  - write 轴 `write.written` = {axes['write']:,}"
        f"（真实字节变更条数 = **唯一干净的覆盖率轴**；取自 `stats.write.written`"
        + ("）" if axes["source"] == "stats"
           else "，本产物 `stats.json` 缺 `accepted_noop` 键 ⇒ 由 `entries.json` 现算）"),
        f"  - 空转 `write.accepted_noop` = {axes['noop']:,}"
        "（译文与原文逐字相同、源文件零字节变更 ⇒ `status=written_noop`）",
        f"- 该翻未翻（**R35 独立验收门，不是栏目**）= {counts['should_translate']:,}"
        f"（空转非 (a) 档 {counts['noop_should_translate']:,}"
        f" + `idle_pending` {counts['idle_pending']:,}"
        f" + 已派发未翻 {counts['still_english']:,}；"
        f"`todo_with_text` {counts['todo_with_text']:,} 里另有 `conf=low`"
        f" {counts['low_conf']:,} 条按 B1-2 单列待人工，不计入本门）",
    ]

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
    # T02 D：三轴的机器可读版本（抬头是给人看的，这几个是给对账脚本看的）
    table.append(f"| write_axis_written | {counts['write_axis']} |")
    table.append(f"| write_axis_noop | {counts['noop']} |")
    table.append(f"| verify_axis_written | {axes['verify']} |")
    table.append(f"| idle_pending | {counts['idle_pending']} |")
    table.append(f"| should_translate | {counts['should_translate']} |")
    table.append(f"| noop_idle_kept | {tiers['kept']} |")
    table.append(f"| noop_idle_reject | {tiers['reject']} |")
    table.append(f"| noop_idle_pending | {tiers['idle_pending']} |")
    for name in FIVE_FAILURES:
        table.append(f"| {name} | {failures[name]} |")
    # D30：单列一行，不新增 stats 计数键（进 protected_skipped，4.7 不动）
    table.append(f"| scope:vanilla | {len(vanilla_rows)} |")
    table.append(f"| scan_failed | {len(scan_failures)} |")
    table.append(f"| file_failed | {file_failed['count']} |")
    # T05/R46：去重后的命中文本个数（明细见「运行时会被英文覆盖」段）
    table.append(f"| runtime_override | {counts['runtime_override']} |")
    # B6：残留审计四桶（机器可读；`audit_residual = A + B`）
    table.append(f"| audit_missing | {counts['audit_missing']} |")
    table.append(f"| audit_unwritten | {counts['audit_unwritten']} |")
    table.append(f"| audit_allowed | {counts['audit_allowed']} |")
    table.append(f"| audit_decided | {counts['audit_decided']} |")
    table.append(f"| audit_residual | {counts['audit_residual']} |")

    # `report.md` 只合并自己这几段：`check` / `validate` 写的段原样保留（4.6）
    report_path = out_dir / "report.md"
    write_header(report_path, lines)
    # P2-4：摘要段**置顶**（`first=True`）。跑完一轮 `run` 之后 `report.md` 里先后有
    # `check` 的闸门段与 `verify` 的十几段明细，最先要看的是这张计数表与达标结论 ——
    # 让它沉在几千行明细之后等于没有。
    merge_section(report_path, "摘要", table, heading="## 摘要（计数）", first=True)
    for title, rows, slug in (
        ("已翻", done, "done"),
        # B5 / I-06：`missing` 与 R35 门（`should_translate`）**不是同一个集合**：
        # 前者是「有译文、但与源里现值不符」的明细（翻过却没落到源里），后者是
        # 「该翻未翻」的验收门。同名会让人以为是同一个数（CLI 一度打 23、报告门是 12）。
        ("已识别未翻（明细）", missing, "missing"),
        ("仍英文", still_english, "still-english"),
        ("失败态", failed, "failed"),
    ):
        # T02 D：`已翻` 的段头**必须点明它是什么**。以前就是一个孤立的「已翻（20,561）」，
        # 读者会当成「翻了多少条」；它其实是「译文在**当前源文件**里逐条比对通过」的条数
        # —— 与 `stats.verify.written`（状态计数）和 `stats.write.written`（字节变更）
        # 都不是同一个口径，所以三个数必须各自带名字（这就是 issue 10 的教训）。
        heading = (
            f"## 已翻（源内比对通过，{len(rows)}）"
            if title == "已翻"
            else f"## {title}（{len(rows)}）"
        )
        merge_section(
            report_path,
            title,
            _section_body(rows, out_dir, slug),
            heading=heading,
        )

    # T02 D / E：空转独立成段（明细走这里；它既不进「已翻」也不算「仍英文」）
    merge_section(
        report_path,
        # 段名**不含括号**（`merge_section` 的匹配规则见「书本」段的注释）
        "空转",
        _idle_body(payload, tiers, out_dir),
        heading=(
            f"## 空转（译文==原文）（{tiers['noop_total']}）"
            f"：合法保留 {tiers['kept']} / 该翻未翻 {tiers['reject']}"
            f" / 待人工 {tiers['idle_pending']}"
        ),
    )

    still_body: List[str] = [
        "### 本来不该翻（正确结果）",
        "",
        f"共 {len(by_design)} 条：`kept` / `skipped`，按 A.6 的保护规则本就该留英文。",
        "",
        f"非英文源（西里尔 / 希腊 / 假名 / 谚文）条目 {non_english_source} 条："
        "按 I-03e **照翻**，只把数字判据放宽成「个数不得减少」（时刻形态改写不算不守恒）。",
        "",
        f"未被引用的 objective 显示名 {scoreboard_unreferenced} 条：全图既没有 "
        "`scoreboard objectives setdisplay` 指向它、也没有 `objectives list` 会打印它 ⇒ "
        "玩家看不到，按 I-03b **不翻**。",
        "",
        f"归一化重写 {normalized_entries} 条：同一原文在全图出现了多种译法，"
        "按 I-06 已统一到 uid 最小的那条（`why = consistency:normalized`，状态仍 accepted，"
        "不拒收）。多义短词（`Set` / `Ready` 等）按语境保留各自译法。",
        "",
        f"空槽 todo（`face:empty-slot`）{empty_slots} 条：四槽全空的告示牌面，本来就没有"
        "原文可翻 —— 它们计入 `todo` 但**不属于**「该翻未翻」，R35 门不计它们。",
        "",
    ]
    still_body.extend(_section_body(by_design, out_dir, "by-design"))
    # I-12：两类「人工判过 / 机器判过」的结论单列出来 —— 以前它们混在几千条 by-design
    # 里，想复核「谁定的保持英文」「哪些名字因为被选择器引用而不翻」只能翻 `entries.json`。
    if keep_override:
        still_body.extend(
            ["", f"### 人工 override:KEEP（{len(keep_override)}）", "",
             "`overrides.tsv` 明确判了「保持英文」。这是**人工决定**，下面列出以便复核"
             "（改判就改 `overrides.tsv` 后重跑 scan）：", ""]
        )
        still_body.extend(_section_body(keep_override, out_dir, "override-keep"))
    if coupled_rows:
        still_body.extend(
            ["", f"### 选择器耦合 coupled（{len(coupled_rows)}）", "",
             "这些名字被命令选择器按名引用（`@e[name=…]` / `nbt={CustomName:…}`），"
             "翻了会让红石 / 交易 / `clear` / `kill` 全部落空 ⇒ **保原样**。", ""]
        )
        still_body.extend(_section_body(coupled_rows, out_dir, "coupled"))
    still_body.extend(["", "### 该翻未翻（交付缺陷）", "", f"共 {len(still_english)} 条。", ""])
    still_body.extend(_section_body(still_english, out_dir, "still-english"))
    merge_section(
        report_path, "仍英文分类", still_body, heading=f"## 仍英文分类（{len(by_design) + len(still_english)}）"
    )

    # B1-1：残留英文单列一段（不并入「仍英文」—— 后者是没翻，前者是翻了但仍是英文）
    merge_section(
        report_path,
        "残留英文（需人工确认）",
        _residual_body(residual, payload, out_dir),
        heading=f"## 残留英文（需人工确认）（{len(residual)}）",
    )
    # B6：残留审计单列一段 —— 独立于 `entries` 的第二条读档路径（A 漏扫 / B 漏写 /
    # C 白名单 / D 已裁决）。外置明细与内联行由 `audit.row_line()` 同一份渲染保证一致。
    merge_section(
        report_path,
        "残留审计",
        _audit_body(audit_rows, audit_counts, audit_lang, out_dir),
        heading=(
            f"## 残留审计（A 漏扫 {counts['audit_missing']} / B 漏写 {counts['audit_unwritten']}"
            f" / C 白名单 {counts['audit_allowed']} / D 已裁决 {counts['audit_decided']}）"
        ),
    )
    # B1-2：低置信单列一段（不派发 / 不写回，等人工确认；与 residual 分账）
    merge_section(
        report_path,
        "低置信（未派发，待人工确认）",
        [
            '判据：`conf == "low"`。这些条目**不进 `translate` 候选集合、不进 `write` '
            "写回集合**，因此既不花钱也不改存档；确认无误后人工把 `conf` 改回 `high` "
            "再 `run --only` 重放。",
            "",
        ]
        + _section_body(low_conf, out_dir, "low-conf"),
        heading=f"## 低置信（未派发，待人工确认）（{len(low_conf)}）",
    )

    merge_section(
        report_path,
        "固定条目",
        _section_body(fixed, out_dir, "fixed"),
        heading=f"## 固定条目（{len(fixed)}）",
    )
    merge_section(
        report_path,
        "中英混排",
        _section_body(mixed, out_dir, "mixed"),
        heading=f"## 中英混排（{len(mixed)}）",
    )
    merge_section(
        report_path,
        "命令结构异常",
        _syntax_bad_body(payload, out_dir)
        + [""]
        + ["（全图现状另见「全图命令体检」段）"],
        heading=f"## 命令结构异常（{failures['syntax_bad']}）",
    )
    merge_section(
        report_path,
        "失败态清单",
        _failure_body(payload, failures, out_dir),
        heading=f"## 失败态清单（{sum(failures.values())}）",
    )

    # T05/R46：命令侧文本会在运行时被英文整面覆盖的告警段（只报不改，R16）
    merge_section(
        report_path,
        "运行时会被英文覆盖",
        _runtime_override_body(runtime_override_rows),
        heading=f"## 运行时会被英文覆盖（{len(runtime_override_rows)} 个去重值）",
    )

    unchanged: List[str] = []
    if not version_exempt:
        unchanged.append("无")
    else:
        for item in version_exempt:
            unchanged.append(
                f"- `{item.get('source_file')}` chunk {item.get('chunk_index')}"
                f"（{item.get('reason')}）"
            )
    merge_section(
        report_path,
        "本次未改写",
        unchanged,
        heading=f"## 本次未改写（{len(version_exempt)}）",
    )

    merge_section(
        report_path,
        "解析失败清单",
        [
            f"- `{item.get('source_file')}` chunk {item.get('chunk_index')}"
            f"（{item.get('reason')}）"
            for item in scan_failures
        ]
        or ["无"],
        heading=f"## 解析失败清单（{len(scan_failures)}）",
    )
    merge_section(
        report_path,
        "失败文件清单",
        (file_failed["rows"] or ["无"]) + ([file_failed["note"]] if file_failed["note"] else []),
        heading=f"## 失败文件清单（{file_failed['count']}）",
    )
    merge_section(
        report_path,
        "已替换文件清单",
        file_failed["replaced_rows"],
        heading=f"## 已替换文件清单（{file_failed['replaced_count']}）",
    )
    # D30：单列一行说明 protected_skipped 里有多少条属原版闸门（不加计数键）
    merge_section(
        report_path,
        "原版闸门",
        [
            f"scope:vanilla {len(vanilla_rows)} 条（不删键、回落官方中文）。",
            "",
            "这些语言键的英文值与原版词库同名键逐字节相同、且原版有中文 ⇒ "
            "`status = skipped`、`why = scope:vanilla`：游戏按键合并回落官方 `zh_cn`，"
            "玩家看到的是官方中文而非英文，因此**不算「该翻未翻」**。"
            "原版值被作者改过的键照常翻（D30 边界 ①）；原版无中文的键照常翻（边界 ②）；"
            "`.properties` 不套本闸门（边界 ③）。",
        ],
        heading=f"## 原版闸门（scope:vanilla，{len(vanilla_rows)} 条）",
    )

    # D40：书本结论段。两条写回路径分开写清楚 —— `text` 页看「翻了几页 / 拆出几页」，
    # `translate` 页看「引用了哪些键、哪些在语言文件里查不到」。
    book_body = _book_audit(payload, manifest, book_rows)
    book_body.extend(["", "### 逐本完整性（拆页后逐字拼回）", ""])
    if book_gaps:
        book_body.append(
            f"**{len(book_gaps)} 处对不上**（需求 §四「绝不丢字」不成立，全量段因此不达标）："
        )
        book_body.extend(f"- {gap}" for gap in book_gaps)
    else:
        book_body.append(
            "无：每个已写回的书页按 `book.split_pages()` 拆成 k 页后，"
            "存档里对应位置 k 页的可见文本拼回去与译文逐字相同。"
        )
    merge_section(
        report_path,
        # 段名必须**不含括号**：`merge_section()` 的匹配规则是
        # `line == "## <title>"` 或 `line.startswith("## <title>（")`，
        # 段名里自带 `（D40）` 会让匹配串变成 `## 书本（D40）（`，永远匹配不上自己写出的
        # `## 书本（2 本 / 4 页条目）` ⇒ 每跑一次 `report` 就**多一段**旧的书本结论。
        "书本",
        book_body,
        heading=(
            f"## 书本（{len(book_rows)} 本 / {counts['book_pages']} 页条目"
            + (f" / {len(book_gaps)} 处缺口" if book_gaps else "")
            + "）"
        ),
    )

    merge_section(
        report_path,
        "全量达标状态",
        full_body,
        heading=f"## 全量达标状态（{'通过' if full_ok else '不通过'}）",
    )
    merge_section(
        report_path,
        "本次重放集合状态",
        replay_body,
        heading="## 本次重放集合状态（"
        + ("不适用" if replay_ok is None else ("通过" if replay_ok else "不通过"))
        + "）",
    )

    merge_section(
        report_path,
        "全图命令体检",
        _e11_body(_command_health(root)),
        heading="## 全图命令体检（E11 只读）",
    )

    # B4：可视化文字素材清单（附录）—— 只列路径 + 数量，不建条目、不进流水线。
    visual_assets = _visual_text_assets(str(manifest.get("root") or root))
    merge_section(
        report_path,
        "可视化文字素材清单",
        _visual_body(visual_assets),
        heading=(
            "## 可视化文字素材清单（附录，只看路径；"
            f"PNG {len(visual_assets['png'])} / 字体 {len(visual_assets['font'])}）"
        ),
    )

    cleared_body: List[str] = []
    if not cleared:
        cleared_body.append("无")
    else:
        for entry in cleared:
            cleared_body.append(
                f"- group `{entry.get('group_id')}` 原文 {_cell(entry.get('original'), 24)!r}"
                f"（{entry.get('source_file')}）"
            )
    merge_section(
        report_path,
        "原文被清空告警",
        cleared_body,
        heading=f"## 原文被清空告警（{len(cleared)}）",
    )

    if export_unsupported:
        exported = _export_unsupported(out_dir, payload)
        messages.append(f"已导出 unsupported 清单 {exported} 条 → {UNSUPPORTED_NAME}")
    if unverified:
        messages.append(
            f"未校验 {len(unverified)} 条（loc.type 不在 8.1 清单内，没有对应写回器）"
        )
    _write_verify_stats(out_dir, payload, counts, failures)
    # T09：体积预算**只告警**（`ok` 与 `full_ok` 都不受它影响 —— 见 `budget_warnings`）。
    messages.extend(budget_warnings(out_dir))
    # QA 复核未 1：`ok` 与 `manifest.verify_ok` 在抬头之前就定好了（见 `round_ok`）——
    # 这里只负责**落盘**，保证「报告抬头」与「manifest 记的」是同一个值。
    ok = round_ok
    if manifest_path.is_file():
        # T06：`stage` 由阶段链派生 —— 全量段达标才算「验收跑完」。
        scan.record_stage(manifest, STAGE_VERIFIED, produced=bool(full_ok))
        scan.write_manifest(manifest_path, manifest)

    # B5 / I-06：两个「该翻未翻」必须各带名字、同时出现 —— 只打一个数就会让人以为
    # R35 门过了（或没过），而另一个数其实是「已识别但没落到源里」的明细。
    messages.append(
        f"verify：已翻 {counts['translated']} / 该翻未翻(R35 门) {counts['should_translate']}"
        f" / 已识别未翻(明细) {counts['missing']}"
        f" / 仍英文 {counts['still_english']} / 失败态 {counts['failed']}"
        f" / 残留 {counts['residual']} / 书本缺口 {counts['book_gaps']}"
        f" / 有效拒收 {rejects_now}"
        f" / 全量段 {'达标' if full_ok else '不达标'}"
        + ("" if replay_ok is None else f" / 重放段 {'达标' if replay_ok else '不达标'}")
    )
    # B6：审计结论单独一行（四桶并列，"0" 也是一句实话：这条路径真的跑了）
    messages.append(
        f"残留审计：A 漏扫 {counts['audit_missing']} / B 漏写 {counts['audit_unwritten']}"
        f" / C 白名单 {counts['audit_allowed']} / D 已裁决 {counts['audit_decided']}"
        f"（A+B = {counts['audit_residual']}，非 0 即不达标）"
    )
    return {"ok": ok, "out_dir": str(out_dir), "counts": counts, "messages": messages}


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


@_case
def case_verify_rejects_now_blocks() -> None:
    """T07 / R35：`rejects.json` 里有当前有效拒收 ⇒ 全量段**不达标**。

    G3 之前这份清单只写不读 —— 带着「待人工补表」的拒收照样能打「达标」。
    这里刻意让条目状态**全部干净**（基线与之前一样 ok），只多一条拒收行，
    证明结论确实由它翻转，与其它计数无关。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, _payload = _prepare(tmpdir)
        clean = run(str(world), work=work)
        assert clean["ok"] is True, f"基线应通过: {clean['counts']}"
        assert clean["counts"]["rejects_now"] == 0, "干净产物不该有拒收"

        entries.write_stage_rejects(
            out_dir / "rejects.json",
            [
                {
                    "uid": ["u1"],
                    "group_id": "g1",
                    "original": "Hello",
                    "translation": None,
                    "rule": "V1",
                    "reason": "占位符不匹配（夹具造的行）",
                }
            ],
            "validate",
        )
        dirty = run(str(world), work=work)
        assert dirty["counts"]["rejects_now"] == 1, f"应读到 1 条: {dirty['counts']}"
        assert dirty["ok"] is False, "有效拒收非 0 时 ok 必须为 False"
        text = (out_dir / "report.md").read_text(encoding="utf-8")
        assert "## 全量达标状态（不通过）" in text, "全量段必须判不通过"
        assert "当前有效拒收" in text, "依据必须写进全量段（不能只在 messages 里）"


@_case
def case_report_size_budget() -> None:
    """T09：报告体积预算「超预算**只告警**、不计入不达标」。

    造一份**真的超预算**的报告（塞一段 2.1 MB 的「外来的段」，明细只有 3 行 ——
    刻意让它**只**踩总大小、不踩块级明细上限，这样断的就是纯大小路径），再跑一次
    `verify`：`ok` 必须仍是 True、`manifest.stage` 仍是 `verified`，同时 messages 里
    必须出现那条告警。这条用例存在的唯一目的，就是拦住将来有人「顺手把告警改成硬失败」
    —— 报告体积不改变「翻译做完了没有」这个事实。

    QA 裁决 1 之后，**块级**明细的判据不在本用例里（见 `check.case_gap_body_capped`）。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, _payload = _prepare(tmpdir)
        clean = run(str(world), work=work)
        assert clean["ok"] is True, f"基线应通过: {clean['counts']}"

        report_path = out_dir / "report.md"
        padding = "x" * (2 * 1024 * 1024 + 1024)  # 2 MB + 1 KB：只靠体积就超预算
        big = ["## 人工塞进来的大段", "", padding] + [f"- 行 {index}" for index in range(3)]
        with report_path.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(big) + "\n")

        info = report_budget(out_dir)
        assert info["bytes"] > REPORT_MAX_BYTES, f"体积应已超预算: {info['bytes']}"
        assert info["over"] == [], (
            f"3 行明细不该触发块级告警（本用例只考总大小）: {info['over']}"
        )
        warnings = budget_warnings(out_dir)
        assert warnings, "超预算必须有告警"
        assert len(warnings) == 1 and "体积" in warnings[0], (
            f"只该有「体积」一条告警: {warnings}"
        )
        assert all("只告警" in line for line in warnings), f"告警必须写明只告警: {warnings}"

        dirty = run(str(world), work=work)
        assert dirty["ok"] is True, f"超预算不得影响达标判定: {dirty['counts']}"
        assert any("只告警" in message for message in dirty["messages"]), (
            f"verify 的 messages 里必须带上告警: {dirty['messages']}"
        )
        manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["stage"] == STAGE_VERIFIED, (
            f"超预算不得影响阶段推进: {manifest['stage']}"
        )


def _header_of(path: pathlib.Path) -> str:
    """`report.md` 的**抬头**（第一行 `## ` 之前的全部行）。"""
    lines: List[str] = []
    for line in pathlib.Path(path).read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            break
        lines.append(line)
    return "\n".join(lines)


def _prepare(tmpdir: str) -> Tuple[pathlib.Path, str, pathlib.Path, dict]:
    """造 world → scan → 给**全部**待译条目填译文 → apply，返回 `(world, work, out_dir, payload)`。

    **必须把 `todo` 全部填掉**（不是只填两条告示牌）：6.6 的全量段把「`todo` 且原文
    非空」也算「仍英文（该翻未翻）」，只填两条的夹具本身就不达标 —— 那样 `ok is True`
    根本无从判定，也就测不出 9.6 的「该翻未翻 = 0」。`face` 组另外那 6 个空槽保持
    `translation = [null]`（6.5 的刻意清空协议），`apply` 会照旧写回空串。
    """
    fx = _fixtures()
    world = fx.make_world(pathlib.Path(tmpdir) / "in")
    work = str(pathlib.Path(tmpdir) / "work")
    scan.run(str(world), work=work)
    out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
    payload = entries.load(out_dir / "entries.json")
    picked = [
        entry
        for entry in payload["entries"]
        if entries.is_face_entry(entry) and entry["original"] in ("Welcome to", "the gate")
    ]
    assert len(picked) == 2, f"夹具应有两条告示牌文案: {len(picked)}"
    for entry in payload["entries"]:
        if str(entry.get("status")) != "todo" or not str(entry.get("original") or ""):
            continue
        if entries.conf_of(entry) == "low":
            # B3 / I-05：低置信条目不派发、不写回，保持 todo（`verify` 单列一段）。
            # 夹具若照样置 accepted，`write` 拒绝写回后它会永远停在 accepted，
            # 造出「假缺陷」。
            continue
        entry["translation"] = [f"中{entry['original']}"]
        entry["status"] = "accepted"
    entries.save(out_dir / "entries.json", payload)
    written = apply.run(str(world), work=work)
    assert written["ok"], f"夹具写回必须成功: {written['messages']}"
    return world, work, out_dir, entries.load(out_dir / "entries.json")


@_case
def case_verify_detects_missing_translation() -> None:
    """⑩ 把源里的值改回英文 ⇒ `该翻未翻 = 1`、`ok is False`。"""
    import apply as apply_mod  # noqa: PLC0415 - 自测内复用写回协议
    import gzip  # noqa: PLC0415 - 仅本用例需要
    import nbt  # noqa: PLC0415
    import region  # noqa: PLC0415

    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, payload = _prepare(tmpdir)
        clean = run(str(world), work=work)
        assert clean["ok"] is True, f"写完后应通过: {clean['counts']}"
        assert clean["counts"]["missing"] == 0, f"该翻未翻应为 0: {clean['counts']}"
        assert clean["counts"]["still_english"] == 0, f"不得留 todo: {clean['counts']}"

        target = next(
            entry for entry in payload["entries"] if entry["original"] == "Welcome to"
        )
        region_path = world / "region" / "r.0.0.mca"
        plane = region.read(region_path)
        node = nbt.parse(plane.chunks[0].nbt_bytes)
        nbt.set_str(node, str(target["field_path"]), "Welcome to")
        region_path.write_bytes(region.rebuild(plane, {0: nbt.dump(node)}))
        assert region_path.read_bytes()  # 源已被改回英文

        dirty = run(str(world), work=work)
        assert dirty["counts"]["missing"] == 1, f"该翻未翻应为 1: {dirty['counts']}"
        assert dirty["ok"] is False, "该翻未翻 > 0 时 ok 必须为 False"
        assert "nbt_path" in apply_mod.SUPPORTED_LOCS, "8.1：nbt_path 必须在支持清单内"


@_case
def case_i06_two_should_translate_numbers() -> None:
    """B5 / I-06：CLI 一行必须同时给出「该翻未翻(R35 门)」与「已识别未翻(明细)」。

    两个名字指的是**两个不同集合**：`should_translate` 是 R35 验收门，
    `missing` 是「有译文但与源里现值不符」的明细。旧文案两处都叫「该翻未翻」，
    于是 CLI 打 23、报告门是 12 —— 同一名字两个数字。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, payload = _prepare(tmpdir)
        written = [
            entry
            for entry in payload["entries"]
            if entry.get("status") == "written" and str(entry.get("original") or "")
        ]
        assert len(written) >= 4, f"夹具里应有 ≥4 条已写回条目: {len(written)}"
        # missing：有译文但与源里现值不符（明细）
        for entry in written[:3]:
            entry["translation"] = ["改后译文"]
        # should_translate：回到 todo 且无译文 ⇒ 已派发未翻（R35 门）
        written[3]["translation"] = None
        written[3]["status"] = "todo"
        entries.save(out_dir / "entries.json", payload)

        result = run(str(world), work=work)
        assert result["counts"]["missing"] == 3, f"明细应为 3: {result['counts']}"
        assert result["counts"]["should_translate"] == 1, f"R35 门应为 1: {result['counts']}"
        line = next(item for item in result["messages"] if item.startswith("verify："))
        assert "该翻未翻(R35 门) 1" in line, f"R35 门必须带名字给出: {line}"
        assert "已识别未翻(明细) 3" in line, f"明细必须另给一个数字: {line}"


@_case
def case_b6_audit_section_and_gate() -> None:
    """B6：审计段必须存在；A 桶非 0 ⇒ 全量段不达标（R41 不得只告警）。

    造「整段没建条目」的方式是往 `.mcfunction` 里加一条**扫描之后才出现**的命令 ——
    它的文本不在 `entries.json` 里，正是审计要兜的那类漏扫（I-13 形态）。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, _payload = _prepare(tmpdir)
        clean = run(str(world), work=work)
        assert clean["ok"] is True, f"应通过: {clean['counts']}"
        assert clean["counts"]["audit_residual"] == 0, f"干净夹具审计应为 0: {clean['counts']}"
        text = (out_dir / "report.md").read_text(encoding="utf-8")
        assert "## 残留审计" in text, "报告必须有残留审计段"

        script = next((world / "datapacks").rglob("*.mcfunction"))
        with script.open("a", encoding="utf-8") as handle:
            handle.write('tellraw @a {"text":"Ghost of the gate"}\n')

        dirty = run(str(world), work=work)
        assert dirty["counts"]["audit_missing"] >= 1, f"应报漏扫: {dirty['counts']}"
        assert dirty["counts"]["audit_residual"] >= 1, dirty["counts"]
        assert dirty["ok"] is False, "A 桶非 0 ⇒ 全量段不达标（R41）"
        body = (out_dir / "report.md").read_text(encoding="utf-8")
        assert "Ghost of the gate" in body, "明细必须点名那段文本"
        assert "[A]" in body, "明细行必须带桶标记"
        stats_payload = json.loads((out_dir / "stats.json").read_text(encoding="utf-8"))
        assert stats_payload["verify"]["audit_residual"] >= 1, (
            f"`stats.verify.audit_residual` 必须落盘: {stats_payload.get('verify')}"
        )
        assert any("残留审计" in item for item in dirty["messages"]), dirty["messages"]


@_case
def case_report_splits_h1_by_why() -> None:
    """T01：`syntax_bad` 必须按三档 `why` 分列，且「体检器误判（已放行）」单列成段。

    混在一个数字里会让人以为「32 条结构异常」全是待人工兜的坏译文 —— 真图实测它们
    全是体检器误判。这段把「谁真的没写回去」与「谁只是留痕」在报告里分开。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, payload = _prepare(tmpdir)
        # 造两条 syntax_bad（一档一条）+ 一条已放行的 warning 行
        victims = [entry for entry in payload["entries"] if entry.get("status") == "written"][:2]
        assert len(victims) == 2, "夹具里应有已写回条目"
        victims[0]["status"] = "syntax_bad"
        victims[0]["why"] = SYNTAX_WHY_BAD_TRANSLATION
        victims[1]["status"] = "syntax_bad"
        victims[1]["why"] = SYNTAX_WHY_UNLOCALIZED
        entries.save(out_dir / "entries.json", payload)
        rejects_path = out_dir / "rejects.json"
        rejects_path.write_text(
            json.dumps(
                [
                    {
                        "uid": [str(victims[0]["uid"])],
                        "group_id": str(victims[0]["group_id"]),
                        "original": str(victims[0]["original"]),
                        "translation": None,
                        "rule": "H1_LINE",
                        "why": MISJUDGE_WHY,
                        "reason": "行级体检问题在原文中已存在（非本次译文引入），已放行写回：M: x",
                        "baseline_issues": ["M: x"],
                        "stage": "write",
                    }
                ],
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        run(str(world), work=work)
        text = (out_dir / "report.md").read_text(encoding="utf-8")
        assert "## 命令结构异常（2）" in text, "段头计数应为 2（放行的那条不算失败）"
        assert "### 译文引入结构问题（已定位到真凶槽）（1）" in text, text[:400]
        assert "### 定位不到真凶槽（整行退回英文）（1）" in text, text[:400]
        assert "### 体检器误判（已放行）（1）" in text, text[:400]
        assert MISJUDGE_WHY in text, "报告必须点明放行判据的原因码"


@_case
def case_verify_reports_zero_when_clean() -> None:
    """⑪ 正常写完 ⇒ `ok is True`、`report.md` 六段齐全。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, _payload = _prepare(tmpdir)
        result = run(str(world), work=work)
        assert result["ok"] is True, f"应通过: {result['counts']}"
        # 9 条：4 行命令（`say` / `tellraw` / lore 两行）+ `level.dat` 的 `LevelName`
        # + 两面告示牌文案 + `tellraw` 的 `cmd_component` + 资源包 `en_us.json` 的 1 键
        assert result["counts"]["translated"] == 9, f"已翻应为 9: {result['counts']}"
        assert result["counts"]["still_english"] == 0, f"全量段要求无 todo: {result['counts']}"
        text = (out_dir / "report.md").read_text(encoding="utf-8")
        for title in (
            "已翻",
            "已识别未翻（明细）",
            "仍英文",
            "失败态",
            "本次未改写",
            "原文被清空告警",
        ):
            assert f"## {title}" in text, f"report.md 缺少「{title}」段"
        assert "| missing | 0 |" in text, "计数表应含 missing 0"
        manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["stage"] == STAGE_VERIFIED, f"stage 不符: {manifest['stage']}"
        assert manifest["gate"] == "unset", "verify 不得改 gate（4.6）"


@_case
def case_report_header_stage_from_manifest() -> None:
    """T06：抬头「阶段」取 `completed_stages[-1]`，verdict 互斥。

    锚点：`manifest{stage: checked, gate: blocked}` ⇒ 抬头必须含 `checked`，
    **不得含 `verified`**。G3 之前抬头写死 `- 阶段：verified`，一个闸门都没过的产物
    也会在报告第一行声称「已验收」—— 这正是本用例要钉死的那句假话。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, _payload = _prepare(tmpdir)
        manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        manifest["completed_stages"] = ["scanned", "checked"]
        manifest["stage"] = "checked"
        manifest["gate"] = "blocked"
        (out_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        run(str(world), work=work)
        header = _header_of(out_dir / "report.md")

    assert "阶段：checked" in header, f"抬头阶段应取 manifest 的阶段链: {header}"
    assert "verified" not in header, f"blocked 的产物抬头不得出现 verified: {header}"
    assert f"判定：{VERDICT_BLOCKED}" in header, f"verdict 应为 blocked: {header}"
    # verdict 互斥：三个值里恰好命中一个
    hits = [name for name in VERDICTS if f"判定：{name}" in header]
    assert hits == [VERDICT_BLOCKED], f"verdict 必须互斥（只出现一个）: {hits}"

    # ---- QA 复核未 1：**先达标、后失败** —— 抬头必须跟着本轮结论走，不能停在 pass。
    #
    # 这条正是「单调阶段链」的漏洞：达标过一次，链尾就永远是 `verified`，只看链尾的话
    # 第二轮（多了 1 条拒收）抬头照样印 `pass`，正文却写「不通过」。
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, _payload = _prepare(tmpdir)
        first = run(str(world), work=work)
        assert first["ok"] is True, f"第一轮应达标: {first['counts']}"
        head_first = _header_of(out_dir / "report.md")
        st_first = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        assert st_first[VERIFY_OK_KEY] is True, f"达标轮必须记 verify_ok=True: {st_first.get(VERIFY_OK_KEY)}"
        assert f"判定：{VERDICT_PASS}" in head_first, f"达标轮抬头应为 pass: {head_first}"

        # 造 1 条「当前有效拒收」⇒ 第二轮必然不达标（R35），而阶段链**仍然**停在 verified
        entries.write_stage_rejects(
            out_dir / "rejects.json",
            [
                {
                    "uid": ["deadbeefdeadbeef"],
                    "group_id": "0123456789abcdef",
                    "original": "",
                    "translation": None,
                    "rule": "RESP_SHAPE",
                    "reason": "QA 复核未 1：造一条当前有效拒收",
                }
            ],
            "validate",
        )
        second = run(str(world), work=work)
        head_second = _header_of(out_dir / "report.md")
        st_second = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        text_second = (out_dir / "report.md").read_text(encoding="utf-8")

    assert second["ok"] is False, f"有拒收必须不达标: {second['counts']}"
    assert second["counts"]["rejects_now"] == 1, f"rejects_now 应为 1: {second['counts']}"
    # 阶段链仍是单调的（verifed 不会被摘掉）—— 这正是必须靠 verify_ok 的地方
    assert st_second["completed_stages"][-1] == STAGE_VERIFIED, st_second["completed_stages"]
    assert st_second[VERIFY_OK_KEY] is False, (
        f"不达标轮必须把 verify_ok 改写成 False（只写 True 等于没修）: {st_second.get(VERIFY_OK_KEY)}"
    )
    assert f"判定：{VERDICT_PASS}" not in head_second, (
        f"未达标的一轮抬头**不得**出现 pass: {head_second}"
    )
    assert f"判定：{VERDICT_INCOMPLETE}" in head_second, (
        f"未达标的一轮抬头应为 incomplete: {head_second}"
    )
    assert "本轮验收未达标（R35）" in head_second, f"incomplete 的原因要写清是「未达标」: {head_second}"
    # 不变量：抬头不是 pass ⟺ 正文的全量段是「不通过」
    assert "## 全量达标状态（不通过）" in text_second
    assert (f"判定：{VERDICT_PASS}" in head_second) == (
        "## 全量达标状态（通过）" in text_second
    ), "抬头判定与正文全量段必须同源（不得一个说 pass 一个说不通过）"


@_case
def case_verify_lang_kept_existing_counts_as_done() -> None:
    """⑫ 已有 `zh_cn` 的作者自译值：**算已翻**，不得永久挂在「该翻未翻」。

    8.5 MUST「不覆盖已有 `zh_cn`」⇒ 该键的值与我们的译文必然不同；若按逐字相等判，
    它会一直占着「该翻未翻」，把真正的缺口埋掉。
    """
    import check as check_mod  # noqa: PLC0415 - `check` 反向依赖本模块，只能就地导入

    with tempfile.TemporaryDirectory() as tmpdir:
        _fixtures().make_localized_resourcepack(pathlib.Path(tmpdir))
        pack = pathlib.Path(tmpdir) / "LocalizedPack"
        work = str(pathlib.Path(tmpdir) / "work")
        scan.run(str(pack), work=work)
        out_dir = pathlib.Path(scan.out_dir_for(str(pack), work))
        (out_dir / "glossary.tsv").write_text("", encoding="utf-8")
        # T03a：0 行表只在「无候选」时合法；本用例只关心 lang_key 的已翻口径
        glossary.write_candidates(out_dir / "glossary.candidates.tsv", [])
        check_mod.run(str(pack), work=work)

        payload = entries.load(out_dir / "entries.json")
        assert len(payload["entries"]) == 3, f"只该有 en_us 的三条: {len(payload['entries'])}"
        for entry in payload["entries"]:
            entry["translation"] = [f"中{entry['original']}"]
            entry["status"] = "accepted"
        entries.save(out_dir / "entries.json", payload)

        written = apply.run(str(pack), work=work)
        assert written["counts"].get("lang_kept_existing") == 1, (
            f"应保留 1 个已有中文键：{written['counts']}"
        )
        result = run(str(pack), work=work)
        assert result["counts"]["missing"] == 0, (
            f"作者自译的键不得进「该翻未翻」：{result['counts']}"
        )
        assert result["counts"]["translated"] == 3, f"三条都算已翻: {result['counts']}"
        assert result["ok"] is True, f"保留已有中文属于正常收尾: {result['counts']}"


@_case
def case_report_six_sections_and_two_status() -> None:
    """⑬ 6.6 七类输出齐全 + 两段达标状态分开统计 + E11 单列 + `stats.verify` 有产出。

    这一段是 M6 的验收核心：`verify` 是唯一验收口径（6.6 首句），所以段名与两段判定
    都必须真的落在 `report.md` 里，不能只留返回值。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, _payload = _prepare(tmpdir)
        result = run(str(world), work=work)
        text = (out_dir / "report.md").read_text(encoding="utf-8")
        # 6.6 ①–⑦ + `version_exempt` 清单 + D30 单列 + E11
        for title in (
            "已翻",
            "仍英文分类",
            "固定条目",
            "中英混排",
            "命令结构异常",
            "失败态清单",
            "解析失败清单",
            "失败文件清单",
            "已替换文件清单",
            "本次未改写",
            "原版闸门",
            "全图命令体检",
        ):
            assert f"## {title}" in text, f"report.md 缺少「{title}」段\n{text}"
        assert "## 全量达标状态（通过）" in text, "全量段应判通过"
        assert "## 本次重放集合状态（不适用）" in text, "常规 run 的重放段应标不适用"
        assert "### 本来不该翻（正确结果）" in text, "「仍英文」须分两类"
        assert "### 该翻未翻（交付缺陷）" in text, "「仍英文」须分两类"
        assert "无（全量 `cmd_issue` 五类均为空）" in text, f"E11 体检结果不符\n{text}"
        # D30：夹具里 `block.minecraft.stone` / `item.minecraft.diamond` 同键同值 ⇒ 跳过；
        # `item.minecraft.stick`（`Modified Stick`）作者改过值 ⇒ 照常翻。
        assert "scope:vanilla 2 条" in text, f"D30 应单列 2 条原版键\n{text}"
        # `stats.json` 的 verify 段：4.7 的键在这里必须有观测值。
        # 注意 `Stats.to_dict()` **只列非零项**（4.7 结构稳定口径），所以零值键不出现 ——
        # 「14 键不得有死键」由 `stats.COUNT_PRODUCERS` 的静态对照表 + 自测保证。
        stats_payload = json.loads((out_dir / "stats.json").read_text(encoding="utf-8"))
        assert list(stats_payload) == list(stats.PHASES), f"六阶段分组必须齐全: {list(stats_payload)}"
        group = stats_payload["verify"]
        for key in ("entries", "written", "protected_skipped"):
            assert key in group, f"stats.verify 缺 {key}: {group}"
        assert group["written"] == 9, f"verify 观测到的 written 应为 9: {group}"
        # B3 / I-05：夹具里 `block_entities[1].LastOutput = '{"text":"Hi"}'` 是白名单外
        # 键上的文本组件 JSON ⇒ 新增 1 条 `conf=low` 条目（`status=todo`，不派发不写回）；
        # I-13：夹具告示牌 `back_text` 四槽全空 ⇒ 那 4 条不再建条目（-4）。
        # 故 entries 19 → 16；`written` 仍是 9（low 与空面都不写）。
        assert group["entries"] == 16, f"verify 观测到的 entries 应为 16: {group}"
        # 5 条 `skipped`：`level.dat` 的 2 条 `scope:level-dat` + 语言文件的 2 条
        # `scope:vanilla` + T02 新增的 1 条 `scope:lastoutput`
        # （夹具 `block_entities[1].LastOutput` 挂着文本组件 JSON，R8 明列不得翻）。
        assert group["protected_skipped"] == 5, f"verify 观测到的 skipped 应为 5: {group}"
        assert result["ok"] is True, f"应通过: {result['counts']}"


@_case
def case_b2_component_keys_not_counted() -> None:
    """B2：JSON 组件的**键名**不得计词，只数文本载荷（`text` / `fallback` / `extra`）。

    真图 3 条 `{"obfuscated":true,"text":"1234567890"}` 曾被误判残留：键名
    `obfuscated` / `true` / `text` 自己就凑满 3 个 ASCII 词，而实际载荷只有数字。
    """
    def entry_of(text: str) -> dict:
        return {"uid": "u" * 16, "status": "written", "original": "x", "translation": [text]}

    assert _residual_text(entry_of('{"obfuscated":true,"text":"1234567890"}')) is None, (
        "键名不得计词：载荷只有数字 ⇒ 不算残留"
    )
    assert _residual_text(entry_of('{"text":"1234567890","obfuscated":true}')) is None, (
        "键序无关（同一对象的另一种排布）"
    )
    assert (
        _residual_text(
            entry_of('{"color":"black","text":"Iskrosolius has been banished","underlined":true}')
        )
        is not None
    ), "真文本组件仍须判残留（4 词载荷）"
    assert _residual_text(entry_of('{"text": "a b lorem ipsum"')) is not None, (
        "解析失败 ⇒ 按原样统计（`text` + 4 词 ≥ 3）"
    )
    assert _residual_text(
        entry_of('{"text":"Hi","extra":[{"text":"the gate","color":"red"}]}')
    ) is not None, "`extra` 是 dict ⇒ 递归收它的 text（Hi + the + gate = 3 词）"
    assert _residual_text(entry_of('{"text":"Hello","extra":["raw extra words here"]}')) is not None, (
        "`extra` 元素是 str ⇒ 直接收"
    )
    assert _residual_text(entry_of('{"translate":"block.minecraft.stone"}')) is None, (
        "`translate` 字面量仍按原口径排除"
    )
    assert _residual_text(entry_of('{"text":"see https://example.com for details"}')) is None, (
        "URL 仍按原口径（作用在原始串上）排除"
    )
    assert _no_cjk_word_count(entry_of('{"obfuscated":true,"text":"1234567890"}')) is None, (
        "统计表同源：键名不计词 ⇒ 该条不进「无中文统计」"
    )


@_case
def case_b1_residual_text_rules() -> None:
    """B1-1 + T02 E：`_residual_text()` 的排除项与**≥1 词**门限逐条钉死。

    T02 E 把门限从 3 词降到 1 词、并去掉「只判剥前缀后」的自伤 —— 两条都是**加严**：
    原样返回的英文不论几个词都是没翻，说话人前缀里的人名同样该译。
    """
    def entry_of(text: str) -> dict:
        return {"uid": "u" * 16, "status": "accepted", "original": "x", "translation": [text]}

    assert _residual_text(entry_of("The gate is sealed")) == "The gate is sealed", (
        "4 词纯英文必须判残留"
    )
    assert _residual_text(entry_of("Iskerside is gone")) is not None, "3 词必须判残留"
    assert _residual_text(entry_of("Welcome to")) is not None, (
        "T02 E：2 词同样判残留（门限 3 → 1；原样返回的 2 词也是没翻）"
    )
    assert _residual_text(entry_of("Magnus")) is not None, "T02 E：1 词也算残留"
    assert _residual_text(entry_of("门已封上")) is None, "含中文不算残留"
    assert _residual_text(entry_of("the gate is 门")) is None, "中英混排不算残留（另一类判据）"
    assert _residual_text(entry_of("see https://example.com for the gate")) is None, (
        "含 URL 不算残留"
    )
    assert _residual_text(entry_of('{"translate":"block.minecraft.stone"}')) is None, (
        "含 translate 组件字面量不算残留"
    )
    # T02 E：剥前剥后**都**判，任一不过即入列 —— 说话人名字是最该译的部分（issue 14）
    assert _residual_text(entry_of("[Caretakerio] Hello")) is not None, (
        "T02 E：剥前判据抓住前缀里的英文人名 ⇒ 必须入列"
    )
    assert _residual_text(entry_of("[管理员] 你好")) is None, (
        "前缀与正文都已中文 ⇒ 不入列（剥前缀仍需保留：`[管理员] Hello` 仍会入列）"
    )
    assert _residual_text(entry_of("[Caretakerio] The gate is sealed")) is not None, (
        "剥前缀只影响判据文本，正文 4 词照样判残留"
    )
    assert _residual_text(entry_of("")) is None, "空译文不算残留"
    assert _residual_text({"uid": "u", "translation": None}) is None, "无译文不算残留"
    assert _residual_text({"uid": "u", "translation": [None]}) is None, "null 元素不算残留"
    assert RESIDUAL_BLOCKS is True, "T02 E：R41 明令不得仅告警 ⇒ 门禁默认开启"
    assert RESIDUAL_MIN_WORDS == 1, "T02 E：门限必须是 1"
    # 全图统计口径：不排 URL / 不设门限，只要求「有译文 && 无 CJK && ≥1 个 ASCII 词」
    assert _no_cjk_word_count(entry_of("Welcome to")) == 2, "2 词也必须进统计表"
    assert _no_cjk_word_count(entry_of("see https://example.com")) is not None, (
        "统计表不排 URL（只有 residual 排）"
    )
    assert _no_cjk_word_count(entry_of("门已封上")) is None, "有中文不进统计表"


@_case
def case_b8_by_design_not_residual() -> None:
    """I-08：`kept` / `skipped` 与几类保护成因不进残留段（正确结果不许报成缺陷）。

    `RESIDUAL_BLOCKS` 默认 `True`（残留即不达标），所以这几类一旦漏排，一张真图的
    `protect:border` 边框串就能让整轮「不达标」—— 它们本来就该留英文。
    """
    base = {
        "uid": "u" * 16,
        "original": "border",
        "translation": ["Keep out"],  # 纯 ASCII、无 CJK：按文本判据必然「像英文」
    }
    for status, why in (
        ("kept", "protect:border"),
        ("kept", "shape"),
        ("skipped", "scope:vanilla"),
        ("accepted", "coupled"),
        ("accepted", "override:KEEP"),
        ("accepted", "protect:ident"),
        ("skipped", "scoreboard:unreferenced"),
        ("skipped", "shape:id"),
    ):
        entry = dict(base, status=status, why=why)
        assert _is_by_design(entry), f"{status}/{why} 必须算「本来就该留英文」"
        assert _residual_text(entry) is None, f"{status}/{why} 不得进残留段"

    # 对照：真的「原样返回英文」仍然要报（这条判据没有放宽任何真缺陷）
    live = dict(base, status="accepted", why=None)
    assert _is_by_design(live) is False, "没有保护成因的 accepted 不算 by-design"
    assert _residual_text(live) is not None, "真残留必须照报"


@_case
def case_b1_residual_and_low_conf_sections() -> None:
    """B1-1 / B1-2：`verify` 单列「残留英文」与「低置信」两段，且不计入不达标。

    夹具自己走一遍「scan → 填译文（其中一条刻意填英文）→ apply → verify」，
    不用 `_prepare()`：它会把每条都填成中文，改不回「译文==英文」的现场。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world = _fixtures().make_world(pathlib.Path(tmpdir) / "in")
        work = str(pathlib.Path(tmpdir) / "work")
        scan.run(str(world), work=work)
        out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
        payload = entries.load(out_dir / "entries.json")
        residual_text = "The gate is sealed tight"
        for entry in payload["entries"]:
            if str(entry.get("status")) != "todo" or not str(entry.get("original") or ""):
                continue
            if entries.conf_of(entry) == "low":
                continue  # I-05：低置信不派发、不写回
            entry["translation"] = (
                [residual_text]
                if entry["original"] == "Welcome to"
                else [f"中{entry['original']}"]
            )
            entry["status"] = "accepted"
        entries.save(out_dir / "entries.json", payload)
        applied = apply.run(str(world), work=work)
        assert applied["ok"], f"夹具写回必须成功: {applied['messages']}"

        result = run(str(world), work=work)
        assert result["counts"]["residual"] == 1, f"残留应为 1: {result['counts']}"
        assert result["counts"]["missing"] == 0, f"残留不算「该翻未翻」: {result['counts']}"
        assert result["counts"]["still_english"] == 0, f"不得留 todo: {result['counts']}"
        # T02 E：`RESIDUAL_BLOCKS = True`（R41 不得仅告警）⇒ 残留 1 条就必须判不达标。
        # 旧断言是 `ok is True`（"只告警不拦"），随 E 段口径改成「拦」—— 这是**加严**。
        assert result["ok"] is False, "T02 E：RESIDUAL_BLOCKS=True 时残留必须计入不达标"
        text = (out_dir / "report.md").read_text(encoding="utf-8")
        assert "RESIDUAL_BLOCKS=True，计入不达标" in text, "达标段必须写明残留计入不达标"
        summary = " / ".join(result["messages"])
        assert "残留 1" in summary, f"汇总行必须带残留数: {summary}"
        text = (out_dir / "report.md").read_text(encoding="utf-8")
        assert "## 残留英文（需人工确认）（1）" in text, "report.md 缺残留英文段"
        assert "### 需人工确认（JSON 文本组件）（0）" in text, "缺「需人工确认」子节"
        assert "### 其余（可能是专名/自造词）（1）" in text, "缺「其余」子节"
        assert "### 全图无中文统计" in text, "缺全图无中文统计表"
        assert "| 合计（译文无任何中文） |" in text, "统计表缺合计数"
        assert "| residual | 1 |" in text, "计数表应含 residual 1"

        # 低置信：把一条 written 退回 todo + conf=low ⇒ 不进「仍英文」、单列一段
        fresh = entries.load(out_dir / "entries.json")
        victim = next(
            entry for entry in fresh["entries"] if str(entry.get("status")) == "written"
        )
        victim["status"] = "todo"
        victim["translation"] = None
        victim["conf"] = "low"
        entries.save(out_dir / "entries.json", fresh)

        again = run(str(world), work=work)
        assert again["counts"]["still_english"] == 0, (
            f"低置信不得计入「仍英文」: {again['counts']}"
        )
        # 2 条：夹具自带的 `LastOutput`（I-05 兜底产出，`conf=low` 在 detect 阶段就写死，
        # T02 之后它的**状态**改判成 `skipped / scope:lastoutput`，但 conf 不变）
        # + 本用例刻意改低的这一条。
        assert again["counts"]["low_conf"] == 2, f"低置信应为 2: {again['counts']}"
        text = (out_dir / "report.md").read_text(encoding="utf-8")
        assert "## 低置信（未派发，待人工确认）（2）" in text, "report.md 缺低置信段"
        assert f"`{victim['uid']}`" in text, "低置信段必须列出该条 uid"


@_case
def case_export_unsupported_tsv() -> None:
    """⑭ `--export-unsupported` ⇒ `unsupported.tsv` 六列、行数 = 清单条数。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, payload = _prepare(tmpdir)
        victim = next(
            entry for entry in payload["entries"] if str(entry.get("status")) == "written"
        )
        # 按 4.5 / E5 造一条未认领结构：`loc = null` + `field_path = null`
        victim["loc"] = None
        victim["field_path"] = None
        victim["translation"] = None
        victim["status"] = "unsupported"
        victim["why"] = None
        entries.save(out_dir / "entries.json", payload)

        result = run(str(world), work=work, export_unsupported=True)
        exported = out_dir / UNSUPPORTED_NAME
        assert exported.is_file(), "应生成 unsupported.tsv"
        lines = exported.read_text(encoding="utf-8").splitlines()
        assert lines[0] == "uid\tsource_file\tfield_path\tpattern\tstable_key\toriginal", (
            f"表头不符: {lines[0]}"
        )
        assert len(lines) == 2, f"应有 1 条数据行: {lines}"
        assert lines[1].split("\t")[0] == victim["uid"], f"行内容不符: {lines[1]}"
        assert len(lines[1].split("\t")) == 6, f"必须恰好六列: {lines[1]}"
        assert any("已导出 unsupported 清单 1 条" in item for item in result["messages"]), (
            result["messages"]
        )
        # 失败态清单里 `unsupported` 必须单列一节（6.6 ⑥）
        text = (out_dir / "report.md").read_text(encoding="utf-8")
        assert "### unsupported（1）" in text, f"失败态清单缺 unsupported 节\n{text}"


@_case
def case_t02_three_axes_and_noop_section() -> None:
    """T02 D：三栏取数口径 + 「空转」独立段 + R35 独立验收门。

    三栏的定义是**定案**，不得混：
    * 状态迁移：`apply.counts` / 重放的 `from_status`（只作说明，不算成绩）；
    * 新增写回：`stats.write.written`（唯一干净的覆盖率轴）；
    * 零字节空转：`stats.write.accepted_noop`（旧产物缺键时由 `entries.json` 现算）。

    本用例把「缺键时的兜底」也钉住：真图的 `stats.write.written` 只是最后一轮增量
    （349），直接当覆盖率读比不报还误导，所以缺 `accepted_noop` 时改由条目现算并标注来源。
    """
    payload = {
        "entries": [
            {"uid": "a", "status": "written", "original": "Hi", "translation": ["你好"]},
            {"uid": "b", "status": "written", "original": "Hi", "translation": ["Hi"]},
            {"uid": "c", "status": "written_noop", "original": "[CLICK HERE]",
             "translation": ["[CLICK HERE]"]},
            {"uid": "d", "status": "written_noop", "original": "genericTimer",
             "translation": ["genericTimer"],
             "field_path": "block_entities[1].LastOutput.extra[].text",
             "loc": {"type": "nbt_path", "carrier": "text"}},
            {"uid": "e", "status": "idle_pending", "original": "Welcome to",
             "translation": ["Welcome to"]},
            {"uid": "f", "status": "todo", "original": "Still english", "translation": None},
        ]
    }
    with tempfile.TemporaryDirectory() as tmpdir:
        out_dir = pathlib.Path(tmpdir)
        # ① 旧产物：`stats.write` 没有 `accepted_noop` 键 ⇒ 由 entries 现算并标注来源
        (out_dir / "stats.json").write_text(
            json.dumps({"write": {"written": 349}}, ensure_ascii=False), encoding="utf-8"
        )
        axes = _write_axes(out_dir, payload)
        assert axes["source"] == "entries", f"缺 accepted_noop 时必须现算: {axes}"
        assert axes["verify"] == 2, f"verify 轴只数 status=written: {axes}"
        assert axes["write"] == 1, f"write 轴 = 有字节变更的条目: {axes}"
        assert axes["noop"] == 3, f"空转 = translation==original: {axes}"
        assert axes["cumulative"] == 4, f"写回两轴合计必须等于 written+written_noop: {axes}"

        # ② 新产物：`stats.write` 两栏都在 ⇒ 直接读 stats，不再现算
        (out_dir / "stats.json").write_text(
            json.dumps(
                {"write": {"written": 7, "accepted_noop": 3}}, ensure_ascii=False
            ),
            encoding="utf-8",
        )
        axes = _write_axes(out_dir, payload)
        assert axes["source"] == "stats", f"有 accepted_noop 时必须读 stats: {axes}"
        assert (axes["write"], axes["noop"]) == (7, 3), axes

        # ③ 空转分层：驼峰（`LastOutput` 位）是 (a)；`Hi` / `[CLICK HERE]` 是 (b)
        tiers = _idle_tiers(payload)
        assert tiers["noop_total"] == 3, f"只对空转条目分层: {tiers}"
        assert tiers["kept"] == 1, f"`genericTimer` 在 LastOutput 位 ⇒ (a): {tiers}"
        assert tiers["reject"] == 2, f"`Hi` / `[CLICK HERE]` ⇒ (b): {tiers}"
        assert tiers["idle_pending"] == 0, tiers

    # ④ 该翻未翻（R35 门）= 空转非 (a) + idle_pending + 已派发未翻
    body = _idle_body(payload, _idle_tiers(payload), None)
    assert any("真实字节变更" not in line and "(b) 该翻未翻" in line for line in body), body


@_case
def case_replay_status_drives_ok() -> None:
    """⑮ 重放段：`ok` 按**重放集合**判，集合内有非 `written` ⇒ 不达标（6.6）。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, payload = _prepare(tmpdir)
        written_uids = [
            str(entry["uid"])
            for entry in payload["entries"]
            if str(entry.get("status")) == "written"
        ]
        assert written_uids, "夹具应有 written 条目"
        good = {
            "uids": written_uids[:1],
            "groups": 1,
            "start": "write",
            "expanded": written_uids,
            "translate_set": [],
        }
        passed = run(str(world), work=work, replay=good)
        assert passed["ok"] is True, f"集合内全 written 应达标: {passed['counts']}"
        text = (out_dir / "report.md").read_text(encoding="utf-8")
        assert "## 本次重放集合状态（通过）" in text, f"重放段应判通过\n{text}"
        assert f"被扩展的同组 uid（{len(written_uids)} 条）" in text, "须列出被扩展的 uid"

        skipped_uid = next(
            str(entry["uid"])
            for entry in payload["entries"]
            if str(entry.get("status")) == "skipped"
        )
        bad = dict(good, expanded=written_uids + [skipped_uid])
        failed = run(str(world), work=work, replay=bad)
        assert failed["ok"] is False, "集合内含非 written 条目必须不达标"
        text = (out_dir / "report.md").read_text(encoding="utf-8")
        assert "## 本次重放集合状态（不通过）" in text, f"重放段应判不通过\n{text}"
        # 全量段仍是全量口径：重放不达标不得把它也带成不达标（两段分开统计，6.6 MUST）
        assert "## 全量达标状态（通过）" in text, f"全量段不受重放段影响\n{text}"


@_case
def case_report_lists_visual_text_assets() -> None:
    """B4：可视化文字素材只进 `report.md` 附录，**一条 `entry` 都不产**。

    夹具：往 `resourcepacks/` 塞一个只含「2 张 PNG + 1 个 font json」的 zip（不动既有
    `resources.zip`，避免顺手改到 lang 文件影响别的判据），再跑一次 `verify`。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, _prepared = _prepare(tmpdir)
        before = len(entries.load(out_dir / "entries.json")["entries"])
        pack = world / "resourcepacks" / "visual.zip"
        pack.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(pack, "w") as archive:
            archive.writestr("assets/demo/textures/block/title.png", b"\x89PNG\r\n\x1a\n")
            archive.writestr("assets/demo/textures/gui/note.png", b"\x89PNG\r\n\x1a\n")
            archive.writestr('assets/demo/font/default.json', '{"providers": []}')
        result = run(str(world), work=work)
        assert result["ok"] is True, f"加图片素材不得影响验收: {result['counts']}"
        text = (out_dir / "report.md").read_text(encoding="utf-8")
        assert "## 可视化文字素材清单" in text, f"附录段缺失\n{text[-2000:]}"
        assert "PNG 2 / 字体 1" in text, f"数量不对（应 2 张 PNG / 1 个字体）\n{text[-2000:]}"
        for needle in (
            "assets/demo/textures/block/title.png",
            "assets/demo/textures/gui/note.png",
            "assets/demo/font/default.json",
        ):
            assert needle in text, f"附录必须列出 {needle}\n{text[-2000:]}"
        after = entries.load(out_dir / "entries.json")["entries"]
        assert len(after) == before, f"可视化素材不得产生条目: {before} → {len(after)}"
        assert not [
            entry
            for entry in after
            if ".png" in str(entry.get("source_file") or "").lower()
            or "visual.zip" in str(entry.get("source_file") or "")
        ], "PNG / visual.zip 不得成为任何条目的来源"


@_case
def case_p2_section_body_truncates_to_lists() -> None:
    """P2-4：段正文最多内联 `INLINE_LIMIT` 条，其余落 `lists/<slug>.txt`。

    真图的 `## 已翻` 有 5,000+ 行 —— `report.md` 涨到几 MB，编辑器打开就卡，
    而要看的信息只有「多少条 + 头几条」。外置文件按 TSV 存（`grep` / Excel 都能用），
    单值截 `LIST_CELL_LIMIT` 字符，防止一条上万字符的原文把文件撑爆。
    """
    import tempfile as tempfile_mod

    def _row(index: int, original: str = "Hello") -> dict:
        return {
            "uid": f"uid{index:016d}",
            "status": "translated",
            "original": original,
            "translation": ["你好"],
            "source_file": "data/demo/function/a.mcfunction",
            "field_path": f"line[{index}]",
        }

    total = INLINE_LIMIT + 37
    rows = [_row(index) for index in range(total)]
    long_row = _row(total, original="A" * (LIST_CELL_LIMIT + 50))
    rows.append(long_row)

    # ① 不给 out_dir ⇒ 不静默丢，明写「其余 N 条未内联」
    plain = _section_body(rows)
    assert len(plain) == INLINE_LIMIT + 1, f"内联条数不符: {len(plain)}"
    assert plain[-1] == f"- …（其余 {len(rows) - INLINE_LIMIT} 条未内联）", plain[-1]

    # ② 给 out_dir + slug ⇒ 外置文件，段尾指向它
    with tempfile_mod.TemporaryDirectory() as tmpdir:
        out_dir = pathlib.Path(tmpdir)
        body = _section_body(rows, out_dir, "demo")
        rest = rows[INLINE_LIMIT:]
        assert body[-1] == f"- …（其余 {len(rest)} 条见 lists/demo.txt）", body[-1]
        path = out_dir / "lists" / "demo.txt"
        assert path.is_file(), "外置清单必须落盘"
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == len(rest), f"外置行数不符: {len(lines)} vs {len(rest)}"
        cells = lines[0].split("\t")
        assert len(cells) == 4, f"列数必须是 4（uid/status/原文→译文/路径）: {cells}"
        assert cells[0] == rows[INLINE_LIMIT]["uid"] and cells[1] == "translated"
        assert cells[2] == "Hello→你好", f"第三列必须是原文→译文: {cells[2]!r}"
        assert "·" in cells[3], f"第四列必须带路径: {cells[3]!r}"
        last = lines[-1].split("\t")
        clipped, _, tail = last[2].partition("→")
        assert len(clipped) == LIST_CELL_LIMIT, (
            f"超长原文必须截到 {LIST_CELL_LIMIT} 字符，实际 {len(clipped)}"
        )
        assert clipped.endswith("…"), "截断必须以省略号收尾"
        assert tail == "你好", f"译文那一半不该被连带截掉: {tail!r}"

    # ③ 不足上限 ⇒ 不产生外置文件、不加尾巴
    assert len(_section_body(rows[:3])) == 3, "少量行不该被截断"
    assert _section_body([]) == ["无"], "空段仍写「无」"


@_case
def case_p2_summary_section_goes_first() -> None:
    """P2-4：`merge_section(..., first=True)` 把段放到第一个 `## ` 之前，且可重复执行。

    一轮 `run` 之后 `report.md` 里先有 `check` 的闸门段、再有 `verify` 的十几段明细；
    摘要必须**顶到最前**（先看「多少条 / 达没达标」）。旧段已存在时要被**搬**上去 ——
    否则第一次在前、第二次留在原位，报告顺序会随执行次数漂移。
    """
    import tempfile as tempfile_mod

    with tempfile_mod.TemporaryDirectory() as tmpdir:
        path = pathlib.Path(tmpdir) / "report.md"
        path.write_text("# mc-l10n 验收报告\n\n- 输入：`x`\n", encoding="utf-8")
        merge_section(path, "闸门缺口清单", ["- 无"], heading="## 闸门缺口清单（0）")
        merge_section(path, "已翻", ["- a"], heading="## 已翻（1）")
        merge_section(path, "摘要", ["| 项 | 数量 |"], heading="## 摘要（计数）", first=True)

        lines = path.read_text(encoding="utf-8").splitlines()
        heads = [line for line in lines if line.startswith("## ")]
        assert heads[0] == "## 摘要（计数）", f"摘要必须第一: {heads}"
        assert lines[0].startswith("# mc-l10n"), "抬头必须还在最前"
        assert heads == ["## 摘要（计数）", "## 闸门缺口清单（0）", "## 已翻（1）"], heads

        # 再跑一次（旧段已在最前）⇒ 不重复、顺序不变
        merge_section(path, "摘要", ["| 项 | 数量 |"], heading="## 摘要（计数）", first=True)
        lines = path.read_text(encoding="utf-8").splitlines()
        heads = [line for line in lines if line.startswith("## ")]
        assert heads == ["## 摘要（计数）", "## 闸门缺口清单（0）", "## 已翻（1）"], heads
        assert path.read_text(encoding="utf-8").count("## 摘要") == 1, "摘要段不得重复"

        # 段已存在但在中间 ⇒ `first=True` 要把它搬到最前（并删掉原位）
        merge_section(path, "已翻", ["- a"], heading="## 已翻（1）")  # 保持原位
        merge_section(path, "已翻", ["- a"], heading="## 已翻（1）", first=True)
        heads = [
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.startswith("## ")
        ]
        assert heads[0] == "## 已翻（1）", f"first=True 必须搬段: {heads}"
        assert heads.count("## 已翻（1）") == 1, f"搬完不得留副本: {heads}"


@_case
def case_t05_runtime_override_section() -> None:
    """T05/R46：「运行时会被英文覆盖」段命中逻辑（合成夹具，只报不改 R16）。

    在 `_prepare` 的产物里注入一条命令侧条目（`cmd_snbt`，`original` 与静态牌
    `Welcome to` 同文，`original_component` 含 `front_text`+`messages`+`click_event`，
    `status=todo`）⇒ report.md 出现该段并命中该文本。三个反例一起钉：
    状态 `written` 不列、文本不在静态牌不列、`cmd_component` 不收。
    """
    import tempfile as tempfile_mod

    with tempfile_mod.TemporaryDirectory() as tmpdir:
        world, work, out_dir, payload = _prepare(tmpdir)
        static = next(
            entry
            for entry in payload["entries"]
            if entries.is_face_entry(entry)
            and "front_text" in str(entry.get("field_path") or "")
            and str(entry.get("original") or "") == "Welcome to"
        )
        command_line = (
            "setblock 550 192 -888 minecraft:crimson_wall_sign[facing=south]{front_text:"
            '{color:"pink",messages:["",{text:"Welcome to",click_event:'
            '{action:"run_command",command:"/function demo:reset"}}]}}'
        )

        def inject(uid: str, original: str, component: str, status: str, loc: dict) -> None:
            entry = entries.new_entry(
                uid=uid,
                group_id=f"t05-{uid}",
                slot=0,
                source_file="data/demo/function/reset.mcfunction",
                field_path="line[7]",
                loc=loc,
                original=original,
                parts=[original],
                hints={"segments": 1, "width": "sign", "terms": [], "context": ""},
                status=status,
                original_component=component,
            )
            payload["entries"].append(entry)
            payload["stable_keys"][uid] = "t05||synthetic||0"

        inject("t05aaaaaaaaaaaa1", "Welcome to", command_line, "todo",
               {"type": "cmd_snbt", "carrier": "command"})
        # 反例 ①：同文但已写回（written）⇒ 不列
        inject("t05aaaaaaaaaaaa2", "Welcome to", command_line, "written",
               {"type": "cmd_snbt", "carrier": "command"})
        # 反例 ②：文本不在任何静态 front_text 面 ⇒ 不列
        inject("t05aaaaaaaaaaaa3", "orphan text", command_line, "todo",
               {"type": "cmd_snbt", "carrier": "command"})
        # 反例 ③：cmd_component 不是整行执行的命令 ⇒ 不列
        inject("t05aaaaaaaaaaaa4", "Welcome to", command_line, "todo",
               {"type": "cmd_component", "carrier": "command"})
        entries.save(out_dir / "entries.json", payload)

        result = run(str(world), work=work)
        assert result["counts"]["runtime_override"] == 1, (
            f"去重后应恰好命中 1 个文本值: {result['counts']}"
        )
        report_path = out_dir / "report.md"
        text = report_path.read_text(encoding="utf-8")
        assert "## 运行时会被英文覆盖（1 个去重值）" in text, (
            "段标题必须出现且计数为 1"
        )
        section = text.split("## 运行时会被英文覆盖", 1)[1].split("\n## ", 1)[0]
        assert "Welcome to" in section, f"命中文本必须列出: {section}"
        assert "t05aaaaaaaaaaaa1" in section, "命中的命令条目 uid 必须列出"
        assert "todo" in section, "命令条目状态必须列出"
        # 反例逐条确认不在段里
        for marker in ("t05aaaaaaaaaaaa2", "t05aaaaaaaaaaaa3", "t05aaaaaaaaaaaa4",
                       "orphan text"):
            assert marker not in section, f"反例 {marker} 不得出现在段里"
        # 摘要表带上机器可读计数
        assert "| runtime_override | 1 |" in text, "摘要表必须有 runtime_override 行"


@_case
def case_t12_verify_cache_invalidation() -> None:
    """T12：`verify.cache.json` 指纹缓存 —— 双侧失效（文件指纹 / 条目种子），范围不变。

    四条判据：

      1. **自带 schema 号**：格式不符整体作废，不许「旧格式当新格式读」；
      2. **同文件同结论 ⇒ 命中**（这是缓存存在的意义，`hits` 必须涨）；
      3. **条目侧变了 ⇒ 失效**：期望值 / 状态 / `lang_kept` 任一变，种子变、结论重算；
      4. **文件侧变了 ⇒ 失效**：`(size, mtime_ns)` 一变，该文件下的结论整体作废。

    最后在 `run()` 上钉一句最关键的：**缓存不改变任何统计数字**（范围仍是全量）。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, payload = _prepare(tmpdir)
        entry = next(
            item
            for item in payload["entries"]
            if str(item.get("status")) == "written"
            and str(item.get("source_file") or "").endswith(".mcfunction")
        )
        source_map = {item.rel: item for item in sources.iter_sources(str(world))}
        source = source_map[str(entry["source_file"])]

        # ① 空缓存 ⇒ 未命中；写下去必须带 schema 号
        cache = _VerifyCache(out_dir)
        assert cache.verdict(entry, source) is None, "空缓存不得命中"
        cache.store(entry, source, True)
        cache.save()
        saved = json.loads((out_dir / VERIFY_CACHE).read_text(encoding="utf-8"))
        assert saved["schema"] == VERIFY_CACHE_SCHEMA, f"缓存必须自带 schema 号: {saved}"
        assert str(entry["source_file"]) in saved["files"], f"应按源文件分桶: {saved}"

        # ② 命中
        again = _VerifyCache(out_dir)
        assert again.verdict(entry, source) is True, "同文件同结论必须命中"
        assert again.hits == 1, f"命中计数不对: {again.hits}"

        # ③ 条目侧变（期望值不同）⇒ 失效
        changed = dict(entry)
        changed["translation"] = ["中换了一段完全不同的译文"]
        assert again.verdict(changed, source) is None, "期望值变了必须失效"

        # ④ 文件侧变（mtime）⇒ 失效
        stat = source.abs_path.stat()
        os.utime(
            source.abs_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10**9)
        )
        assert again.verdict(entry, source) is None, "源文件变了必须失效"

        # ⑤ run 级：缓存只省读取，不改统计范围
        first = run(str(world), work=work)
        second = run(str(world), work=work)
        for name in ("missing", "still_english", "translated", "failed", "entries", "residual"):
            assert first["counts"][name] == second["counts"][name], (
                f"{name} 不该因为缓存而变化: {first['counts'][name]} vs {second['counts'][name]}"
            )
        assert any("verify 指纹缓存" in str(message) for message in second["messages"]), (
            f"缓存命中要留痕（不许静默）: {second['messages']}"
        )


@_case
def case_t12_replay_byte_mismatch_blocks() -> None:
    """T12：状态写着 `written`、源里却不是译文 ⇒ 重放段**不通过**。

    这是 `written` 这个标的漏洞：`write` 之后源文件仍可能没带上译文（回滚 / 手改回），
    此时五类失败态全 0、非 `written` 也全 0 —— 老口径照样报「达标」。
    新口径补一列「集合内字节不符」，`ok = replay_ok and 字节不符 == 0`。
    """
    import nbt  # noqa: PLC0415 - 仅本用例需要
    import region  # noqa: PLC0415

    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir, payload = _prepare(tmpdir)
        target = next(
            entry for entry in payload["entries"] if entry["original"] == "Welcome to"
        )
        uid = str(target["uid"])
        replay = {
            "uids": [uid],
            "groups": 1,
            "start": "write",
            "expanded": [uid],
            "translate_set": [],
        }

        clean = run(str(world), work=work, replay=replay)
        assert clean["ok"] is True, f"字节对得上时应达标: {clean['counts']}"
        text = (out_dir / "report.md").read_text(encoding="utf-8")
        assert "集合内字节不符：0 条" in text, f"干净时应为 0\n{text}"

        # 把源里的值改回英文：entries.json 里这条仍是 `written`，但源里已经不是译文
        region_path = world / "region" / "r.0.0.mca"
        plane = region.read(region_path)
        node = nbt.parse(plane.chunks[0].nbt_bytes)
        nbt.set_str(node, str(target["field_path"]), "Welcome to")
        region_path.write_bytes(region.rebuild(plane, {0: nbt.dump(node)}))

        dirty = run(str(world), work=work, replay=replay)
        assert dirty["ok"] is False, "集合内字节不符必须让重放段不达标"
        text = (out_dir / "report.md").read_text(encoding="utf-8")
        assert "## 本次重放集合状态（不通过）" in text, f"重放段应判不通过\n{text}"
        assert "集合内字节不符：1 条" in text, f"字节不符必须计到 1 条\n{text}"
        assert uid in text, "不达标时要把 uid 点出来（可行动）"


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
    print(f"PASS report ({len(_CASES)} cases)")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
