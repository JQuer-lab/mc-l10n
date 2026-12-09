"""术语表：候选提取、冻结读取与 V4 纯判定（「术语表来源与冻结」/ V4）。

职责边界：

* 本模块**只提供纯函数**：`candidates()` / `write_candidates()` 是 `scan` 的
  确定性正则 + 计数（**不得调用模型**）；`load_frozen()` / `frozen_hash()` 只读文件；
  `term_violations()` / `digits_preserved()` 是 `validate` 会调用的纯判定。
* 本模块**不写条目状态、不改 `Entry`、不读 `entries.json`**；门控只在 `validate.py`。
* 两个文件两种性质，不得合并：`glossary.candidates.tsv`（`scan` 产出的旁路候选表，
  三列）与 `glossary.tsv`（人工定稿并冻结的正式表，两列）。
* 术语表**允许显式空文件**：空表即通过闸门，V4 的术语子项自动跳过，数字守恒照常。

停用词表与缩写表是 `glossary.py` 的内置常量：口径继承自旧实现的 `STOPWORDS` /
`ACRONYMS`，只继承判据、不复制代码。
"""

from __future__ import annotations

import hashlib
import pathlib
import re
from collections import Counter
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import entries

#: 候选正则。原文给的是 `{0,2}`（最多 3 个词），放宽到 `{0,4}`（最多 5 个词）。
#:
#: 为什么要放宽：`You obtained the Ancient Silver Long Sword.` 里的剑名是 4 个词，
#: `{0,2}` 会在第 4 个词处切断，产出 `Ancient Silver Long` + `Sword` 两个残片。
#: **危害不是噪声**——人工若照着残片冻结 `Ancient Silver → 远古银`，
#: V4 会全图强推这个半截译名。候选表只是建议、不进闸门，但「建议错了」代价是真的。
#:
#: 词间分隔必须写成 `[ \t]+` 而**不是** `\s+`：`\s` 吃换行，打字机逐字帧 / 多行书页的
#: 每行首词会连成一个跨行的假专名（实测：`Tha\nThan\nThank\nThanks\nThanks`、
#: `Stage \nPackage Distribution Center`）。放宽到 5 个词后这种拼接会更长，所以在这里
#: 一并收掉——候选名必须是**一行之内**的连续词。
#:
#: 再长的名字（6 个词以上）仍可能被切，属已知边界：`\b` 边界 + `STOPWORDS`（停用词
#: 不进候选）仍是最终筛子，继续放宽只会把整句当成一个「专名」。
#: 自测逐字比对在 `cases_glossary.case_candidate_regex_is_verbatim`，改这里必须同步改那里。
CANDIDATE_RE = r"\b([A-Z][a-z]{2,}(?:[ \t]+[A-Z][a-z]{2,}){0,4}|[A-Z]{3,})\b"

_CANDIDATE = re.compile(CANDIDATE_RE)

#: 句首高频虚词 / 界面动词：形如专名但不是专名（「排除停用词」）。
STOPWORDS: frozenset = frozenset(
    """
    the this that these those there their them then than they
    a an and but or nor not now
    what when where which while who whom whose why how
    you your yours we our ours he she it its his her
    all any both each every few many more most much some such
    are can could did does doing done get got had has have having
    here into just like made make may might must need only other
    over same should since still take than thats upon use used using
    very was were will with would yet
    yes no none null
    press click hold shift enter escape space select choose open close
    left right front back up down north south east west
    note warning tip caution danger info about above below
    level chapter part page line word item block quest task goal
    once twice always never again also however therefore because
    welcome hello goodbye thanks please sorry
    """.split()
)

#: 全大写但只是通用缩写 / 标识符，不当专名（「排除缩写表」）。
ACRONYMS: frozenset = frozenset(
    """
    OK ID HP MP SP XP HPMAX FPS TPS API URL URI HTTP HTTPS JSON SNBT NBT
    CPU GPU RAM ROM SSD USB PNG JPG JPEG GIF OGG WAV MP3 MP4 UI UX GUI HUD
    NPC PVP PVE AOE DOT BUFF DEBUFF CD GCD DPS TPS
    UTF ASCII ANSI RGB RGBA HSL HSV
    """.split()
)

#: 术语长度阈值，`≤` 该长度不查（默认 3，试译校准值）。
TERM_MIN_LEN = 3

#: V2 的占位符形状（保护片段的数字不必在译文中重现）。
_KEEP_TOKEN = re.compile(r"__MC_KEEP_\d+__")

#: 阿拉伯数字序列（数字守恒的最小口径，不认汉字数字与序数词）。
#: `digits_not_reduced()`（非英文源的宽松口径）仍用它 —— 那条判据只比个数。
_DIGITS = re.compile(r"\d+")

#: 参与守恒的数字序列，**认千分位**：`500,000` 是一个数，不是 `500` + `000`。
#: 旧 `_DIGITS` 把千分位切开后，译文写 `50 万` / `500000` 必然长度不等 ⇒ 误拒。
_NUMBER_TOKEN = re.compile(r"\d{1,3}(?:,\d{3})+|\d+")

#: 汉字数字读法（`Base 10 → 十进制`、`9 → 九` 这类**正确**译法不该被判不守恒）。
_CN_DIGIT_CHARS = "零一二三四五六七八九"

#: 判断「这个汉字位置是不是数字的一部分」用的字符集（含 `两`，见 `_cn_readings()`）。
_CN_ALL = set("零一二三四五六七八九两十百千万亿")

#: 阿拉伯数字后面的量级单位（`50 万` = 500000）。
_SCALE = {"万": 10_000, "亿": 100_000_000}


def _cn_below_10000(value: int) -> Optional[str]:
    """`0`–`9999` 的中文读法（`10 → 十`、`20 → 二十`、`105 → 一百零五`）。"""
    if value < 10:
        return _CN_DIGIT_CHARS[value]
    if value < 20:
        return "十" + (_CN_DIGIT_CHARS[value % 10] if value % 10 else "")
    if value < 100:
        tens, ones = divmod(value, 10)
        return _CN_DIGIT_CHARS[tens] + "十" + (_CN_DIGIT_CHARS[ones] if ones else "")
    for unit, base in (("千", 1000), ("百", 100)):
        if value >= base:
            head, rest = divmod(value, base)
            text = _CN_DIGIT_CHARS[head] + unit
            if rest == 0:
                return text
            if rest < 10:
                return text + "零" + _CN_DIGIT_CHARS[rest]
            return text + (_cn_below_10000(rest) or "")
    return None


def _cn_number(token: str) -> Optional[str]:
    """把一个阿拉伯数字串写成中文读法；`>= 10^8` ⇒ `None`（退回原判据）。

    * 带前导零的编号（`007`）按**逐位**读（`零零七`）—— 那是编号不是数量；
    * `< 10^8` 都做映射：`10000 → 一万`、`500000 → 五十万`、`1500 → 一千五百`；
      2026-11-18 扩档（旧实现到千位为止，`500,000 → 五十万` 无解 ⇒ 误拒正确译法）；
    * `>= 10^8`（亿以上）不做映射 —— 那是版本号 / 时间戳量级，猜错代价更大。
    """
    if not token.isdigit():
        return None
    if len(token) > 1 and token.startswith("0"):
        return "".join(_CN_DIGIT_CHARS[int(ch)] for ch in token)
    value = int(token)
    if value >= 100_000_000:
        return None
    if value < 10_000:
        return _cn_below_10000(value)
    head, rest = divmod(value, 10_000)
    text = (_cn_below_10000(head) or "") + "万"
    if rest == 0:
        return text
    return text + ("零" + (_cn_below_10000(rest) or "") if rest < 1000 else (_cn_below_10000(rest) or ""))


#: 中文口语会省略「一」的量级读法：`100 米 → 百米`、`1000 克 → 千克`、`10000 人 → 万人`。
#:
#: 只对**恰好等于量级**的数生效（`100` / `1000` / `10000`），不做「1500 → 千五」这类
#: 猜测量 —— 那不是「省略一」，是另一套口语缩略，猜错代价更大（和 `>= 10^8` 不映射同理）。
_SCALE_OMIT = {"10": "十", "100": "百", "1000": "千", "10000": "万"}


def _cn_readings(token: str) -> List[str]:
    """一个数的**可接受读法**：标准读法 + 首个「二」换「两」+ 量级省略读法。

    中文口语里 `2 months` 是「两个月」而不是「二个月」，旧实现只认 `二` ⇒ 正确译法
    被判 V4 不守恒（实测 `... in a coma for 2 months`）。

    量级省略是 2026-11-28 补的：`100-meter sprint` 译成「百米短跑」是**正确**译法，
    而旧实现 `_cn_readings("100")` 只有「一百」⇒ 判 `digits_3plus` 硬拒。
    只对恰好等于量级的数生效，见 `_SCALE_OMIT`。
    """
    base = _cn_number(token)
    if not base:
        return []
    readings = [base]
    if "二" in base:
        readings.append(base.replace("二", "两", 1))
    scale = _SCALE_OMIT.get(token)
    if scale and scale not in readings:
        readings.append(scale)
    return readings


def _cn_bounded(text: str, position: int, reading: str) -> bool:
    """`reading` 出现在 `position` 时，前后不得紧贴其它汉字数字。

    防「`五百` 命中 `五百万`」「`十` 命中 `一千五百`」这类半截命中：源数字 `500`
    写成 `五百万` 是**数量级说错**，必须拒。
    """
    if position > 0 and text[position - 1] in _CN_ALL:
        return False
    end = position + len(reading)
    if end < len(text) and text[end] in "十百千万亿":
        return False
    return True



def _chinese_numbers_in_order(source_numbers: Sequence[str], translation: str) -> bool:
    """译文里**按序**能找到每个源数字的汉字读法（只在译文完全无阿拉伯数字时才用）。

    混写（`十 9`）不走这条路 —— 调用方已先判「译文含阿拉伯数字 ⇒ 按原判据拒」。

    每个数取 `_cn_readings()` 里的**任一**读法（`2 → 二 / 两`），位置必须过
    `_cn_bounded()`（`五百` 不许命中 `五百万`），并按出现位置推进游标（保持原序）。
    """
    cursor = 0
    for token in source_numbers:
        readings = _cn_readings(token)
        if not readings:
            return False
        best = -1
        best_len = 0
        for reading in readings:
            position = translation.find(reading, cursor)
            while position >= 0 and not _cn_bounded(translation, position, reading):
                position = translation.find(reading, position + 1)
            if position >= 0 and (best < 0 or position < best):
                best, best_len = position, len(reading)
        if best < 0:
            return False
        cursor = best + best_len
    return True


def _scaled_values(text: str) -> List[int]:
    """汉字量级词折算后的数值序列：`50 万` → `500000`，`3 千` → `3000`。

    只服务「译文里既有阿拉伯数字又有量级词」这一支（`500,000 euros → 50 万欧元`）：
    纯阿拉伯数字的译文在 `_digit_tokens()` 那一档就比完了。
    """
    body = _KEEP_TOKEN.sub(" ", _unescape_literal(text))
    values: List[int] = []
    for matched in _NUMBER_TOKEN.finditer(body):
        value = int(matched.group(0).replace(",", ""))
        unit = re.match(r"\s*([万亿])", body[matched.end():])
        values.append(value * _SCALE[unit.group(1)] if unit else value)
    return values

#: **字面** `\uXXXX`（反斜杠 + u + 四位十六进制，六个字符）。
#: 前面的 `(?<!\\)` 负向断言不能省：作者写 `\\u0020`（转义过的反斜杠，玩家真要看到
#: `\u0020` 这串文本）时不得归一，否则「数字守恒」会漏掉它。
_ESCAPE = re.compile(r"(?<!\\)\\u([0-9a-fA-F]{4})")

#: 「缩写 + 点」形状（`B. B. Blacklite` 这类作者名 / 签名），命中其后的词不算专名。
_ABBR_BEFORE = re.compile(r"(?:[A-Z]\.\s*)+$")

#: 句界：句末标点 + 换行（告示牌 / 书页的每一行都是一句）。
_SENTENCE_DELIMS = frozenset(".!?;:\n\r")

#: 候选门槛之二：必须在**至少 3 个不同句子**里大写出现。
_MIN_CANDIDATE_SENTENCES = 3

#: 英文数词表（原文只有数词、译文写阿拉伯数字**不算**不守恒）。
#: 收「明确是数量」的词 + `quarter`（`Quarter → 25 美分` 是实测被误拒的一条）。
_NUMBER_WORD = re.compile(
    r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|"
    r"fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|"
    r"sixty|seventy|eighty|ninety|hundred|thousand|dozen|quarter)\b",
    re.IGNORECASE,
)

#: 纯 ASCII 字母判定（单字母 / 纯数字 / 占位符片段一律不查）。
_HAS_LETTER = re.compile(r"[A-Za-z]")


class GlossaryError(Exception):
    """冻结术语文档缺失、格式坏或重复登记。"""


# --------------------------------------------------------------------------
# 候选提取（scan 侧，纯确定性）
# --------------------------------------------------------------------------


def _is_checkable_term(term: str) -> bool:
    """V4 是否该对这条登记做判定（细则：短词 / 单字母 / 纯数字 / 占位符不查）。"""
    stripped = term.strip()
    if len(stripped) <= TERM_MIN_LEN:
        return False
    if not _HAS_LETTER.search(stripped):
        return False
    if _KEEP_TOKEN.search(stripped):
        return False
    return True


def _normalize_term(raw: str) -> str | None:
    """去掉首尾停用词并复核；仍是停用词 / 缩写 ⇒ `None`（不入候选表）。"""
    tokens = [token for token in raw.split() if token]
    while tokens and tokens[0].lower() in STOPWORDS:
        tokens.pop(0)
    while tokens and tokens[-1].lower() in STOPWORDS:
        tokens.pop()
    if not tokens:
        return None
    term = " ".join(tokens)
    if term.upper() in ACRONYMS:
        return None
    if len(tokens) == 1 and tokens[0].lower() in ACRONYMS:
        return None
    return term


def extract_terms(text: str) -> List[str]:
    """按专名正则抽专名候选，去停用词 / 缩写 / 缩写签名（纯函数、保序、含重复）。"""
    return [term for term, _start in _term_spans(text or "")]


def _term_spans(text: str) -> List[Tuple[str, int]]:
    """`[(候选词, 起始下标)]` —— `extract_terms` 的唯一实现（带位置，供句首判据）。

    候选筛选要看「这个词出现在句首还是句中」，所以需要位置；`extract_terms`
    保留原签名只返回词表，本函数是它的内核（不另写第二份正则）。
    """
    found: List[Tuple[str, int]] = []
    for matched in _CANDIDATE.finditer(text):
        raw = matched.group(1)
        # `B. B. Blacklite` 形态：命中词紧跟在「缩写 + 点」之后 ⇒ 是作者名，不是专名
        if _ABBR_BEFORE.search(text[: matched.start()]):
            continue
        term = _normalize_term(raw)
        if term is not None:
            # 位置取**词本身**的起点：整段匹配合法地含前置停用词（`The Gate`），
            # `_normalize_term` 会把 `The` 剥掉，位置必须跟着往右挪，否则句首判据会
            # 把「句中出现的 Gate」误当成句首词。
            base = matched.start(1)
            offset = raw.find(term)
            found.append((term, base + (offset if offset >= 0 else 0)))
    return found


def _sentence_spans(text: str) -> List[Tuple[int, int]]:
    """句区间 `[(start, end)]`：按句末标点 / 换行切，空句不产生区间。"""
    spans: List[Tuple[int, int]] = []
    cursor = 0
    for index, char in enumerate(text):
        if char in _SENTENCE_DELIMS:
            if text[cursor:index].strip():
                spans.append((cursor, index))
            cursor = index + 1
    if text[cursor:].strip():
        spans.append((cursor, len(text)))
    return spans


def _example_of(text: str) -> str:
    """候选表第三列：首次出现该条的 `original` 前 60 字符（压平制表符与换行）。"""
    flat = str(text).replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()
    return flat[:60]


def _candidate_pool(
    entries_of_payload: Iterable[Mapping[str, object]]
) -> List[Mapping[str, object]]:
    """候选提取吃哪一批条目：优先 `todo`，全空时回退全量。

    重扫会把 `written` / `accepted` 的译文搬回来（`todo` 归零，属正常现象），这时
    只吃 `todo` 会让候选表变成 0 字节 —— 等于把「这张图有哪些专名」这份人工输入
    一并抹掉（实测三张全空，操作者被迫另写盘点脚本）。`original` 永远是英文原文，
    与是否已写回无关，所以回退全量是安全的；首扫（有 `todo`）行为逐字节不变。
    """
    entries = list(entries_of_payload)
    pool = [entry for entry in entries if entry.get("status") == "todo"]
    if not any(str(entry.get("original") or "").strip() for entry in pool):
        return entries
    return pool


def _term_stats(pool: Iterable[Mapping[str, object]]) -> List[dict]:
    """一遍扫出全部大写候选及其统计量（`candidates` 与 `low_frequency_candidates` 共用）。

    每行：`{term, count, example, sentences, non_initial}`。按频次降序、同频按字母序
    （确定性）。**门槛不在这里**：主表与低频表各自按 `sentences` / `non_initial` 过滤，
    避免两份提词逻辑漂移。
    """
    counts: Dict[str, int] = {}
    examples: Dict[str, str] = {}
    sentences_of: Dict[str, set] = {}
    non_initial: set = set()
    for order, entry in enumerate(pool):
        text = str(entry.get("original") or "")
        if not text:
            continue
        spans = _sentence_spans(text)
        starts = [start for start, _end in spans]
        for term, position in _term_spans(text):
            counts[term] = counts.get(term, 0) + 1
            examples.setdefault(term, _example_of(text))
            index = 0
            for offset, (start, end) in enumerate(spans):
                if start <= position < end:
                    index = offset
                    break
            else:
                index = len(spans)  # 落在切分缝隙里（理论上不会）：单独算一句
            sentences_of.setdefault(term, set()).add((order, index))
            # 句首判据：词前到句界之间只有空白 / 引号 / 括号
            sentence_start = starts[index] if index < len(starts) else 0
            prefix = text[sentence_start:position].strip(" \t\"'“”‘’([{<")
            if prefix:
                non_initial.add(term)
    rows = [
        {
            "term": term,
            "count": counts[term],
            "example": examples[term],
            "sentences": len(sentences_of.get(term, ())),
            "non_initial": term in non_initial,
        }
        for term in counts
    ]
    rows.sort(key=lambda row: (-int(row["count"]), str(row["term"])))
    return rows


def candidates(entries_of_payload: Iterable[Mapping[str, object]]) -> List[dict]:
    """只对 `status == "todo"` 的条目提候选；`todo` 全空时回退全量。

    返回 `[{"term", "count", "example"}]`，按频次降序、同频按字母序（确定性）。

    **噪声过滤（只降噪声，不放松任何闸门）** —— 一个 token 要进候选表，必须同时满足

    1. **至少有一次不在句首**：句首大写的词绝大多数只是句子开头（`Ready` / `Welcome`），
       不是专名；真正专名总会在句中再出现一次；
    2. **在 ≥3 个不同句子里出现**：只出现一两次的大写词是自造词 / 一次性道具名，
       冻进术语表反而会把同形普通词按专名硬译（实测候选表 200+ 行，人工根本读不完）。

    口径注意：候选表**只影响「建议冻结哪些词」**，不影响 `V4` 术语校验 —— 冻结表由人工
    定稿，`check` 第 5 道仍按「非空候选 ⇒ 必须给冻结表」判，行数变少不会让闸门变松。

    **兜底**：重扫后 `todo` 归零时回退全量原文（见 `_candidate_pool()`），否则候选表
    会变成 0 字节。
    """
    return [
        {"term": row["term"], "count": row["count"], "example": row["example"]}
        for row in _term_stats(_candidate_pool(entries_of_payload))
        if row["non_initial"] and row["sentences"] >= _MIN_CANDIDATE_SENTENCES
    ]


def low_frequency_candidates(
    entries_of_payload: Iterable[Mapping[str, object]], exclude: Iterable[str]
) -> List[dict]:
    """非句首、但只出现在 1–2 个句子里的大写词：进 filtered 表，不进主表。

    主表门槛（≥3 句 + 非句首）不动 —— 降到 2 句会让实测候选从十来行涨到 40+，人工读不完。
    低频候选另走 `glossary.candidates.filtered.tsv`（该文件本就是「被剔掉的候选 + 原因」），
    `reason` 记 `rare:<n>`，让人能看见「这个人名只出现一次」而不是彻底消失。
    **只影响「建议看哪些词」，不参与任何闸门**（与 `filter_candidates()` 同性质）。
    """
    dropped = set() if exclude is None else {str(term) for term in exclude}
    return [
        {
            "term": row["term"],
            "count": row["count"],
            "example": row["example"],
            "reason": f"rare:{row['sentences']}",
        }
        for row in _term_stats(_candidate_pool(entries_of_payload))
        if row["non_initial"]
        and row["term"] not in dropped
        and 0 < row["sentences"] < _MIN_CANDIDATE_SENTENCES
    ]


def write_candidates(path: str | pathlib.Path, rows: Sequence[Mapping[str, object]]) -> None:
    """写 `glossary.candidates.tsv`：三列 `英文<TAB>次数<TAB>示例`，UTF-8（写时不带 BOM）。

    读入端（`load_candidates`）对带不带 BOM 都能吃：BOM 会被剥掉，不算错。

    首行是一句粘贴提示：这张表的行**不能整行**贴进 `glossary.tsv`（那是严格两列），
    而人最常做的就是整行复制 —— 提示写在表里比写在文档里管用。有候选才写这一行：
    零候选仍写零字节文件（空输入也须产出完整产物，且「空」本身是有意义的信号）。
    """
    lines: List[str] = []
    if rows:
        lines.append("# 贴进 glossary.tsv 只留两列：英文<TAB>中文（本表的次数、示例两列不要带）")
    for row in rows:
        term = str(row["term"]).replace("\t", " ")
        example = _example_of(str(row.get("example") or ""))
        lines.append(f"{term}\t{int(row['count'])}\t{example}")
    text = "\n".join(lines) + ("\n" if lines else "")
    pathlib.Path(path).write_text(text, encoding="utf-8")


#: 过滤阈值：`X's <Term>` 占比 **`>=` 0.80** 判为普通名词。
#:
#: 必须用 `>=`：实测 `Journal` 恰好 4/5 = 0.80，改成 `>` 就漏掉它。
_POSSESSIVE_RATIO = 0.8


def corpus_of(entries_of_payload: Iterable[Mapping[str, object]]) -> str:
    """候选过滤用的语料：与 `candidates()` 同池（`_candidate_pool()`：优先 `todo`，
    全空时回退全量）；`filter_candidates()` 拿整份语料判「小写形式出现过没有」
    「是不是总跟在 `X's` 后面」。两边必须同池，否则重扫后的候选表会用空语料过滤。
    """
    lines: List[str] = []
    for entry in _candidate_pool(entries_of_payload):
        text = str(entry.get("original") or "")
        if text.strip():
            lines.append(text)
    return "\n".join(lines)


def _lowercase_hits(corpus: str, term: str) -> int:
    """语料里**小写形式**出现的次数（大小写敏感匹配）。

    用 `term.lower()` 去搜：语料里只有大写形态（`Blood`）时不命中，命中说明这个词
    在同一张图里也以小写出现过（`blood loss`）—— 那就是普通名词，不是专名。
    """
    return len(re.findall(r"\b" + re.escape(term.lower()) + r"\b", corpus))


def _possessive_hits(corpus: str, term: str) -> int:
    """语料里「`X's <Term>`」的次数（**前置所有格**）。

    方向别写反：查的是词**前**有没有 `'s `，不是词自己带 `'s`。实测 `Boots` /
    `Pants` / `Suit` 自己从不带 `'s`，却 100% 出现在 `Doctor's Boots` 这种位置；
    写成 `Term's` 会 0 命中，一条都剔不掉。
    """
    return len(re.findall(r"[A-Za-z]'s\s+" + re.escape(term) + r"\b", corpus))


def filter_candidates(
    rows: Sequence[Mapping[str, object]], corpus: str
) -> Tuple[List[dict], List[dict]]:
    """剔除候选表里的普通名词 / 品牌，返回 `(保留, 剔除)`。

    两条**确定性**判据（任一命中即剔，不看语义、不调模型）：

    1. **小写形式在语料里出现过** ⇒ 普通名词（`Blood` ← `blood loss`、`Keycard`、
       `Minecraft` ← `minecraft:overworld`）；真专名在同一张图里不会同时以小写出现；
    2. **≥80% 的出现带前置所有格**（`X's <Term>`）⇒ 那是「谁的什么东西」里的普通
       名词（`Doctor's Boots` / `Frank's Journal`），不是图里自造的专名。

    剔除项带 `reason`（`lowercase` / `possessive`），由 `write_filtered()` 落盘 ——
    不静默丢弃：判错了要能一行行看回来。
    """
    kept: List[dict] = []
    dropped: List[dict] = []
    for row in rows:
        term = str(row["term"])
        count = int(row["count"])
        record = {
            "term": term,
            "count": count,
            "example": row.get("example"),
            "reason": "",
        }
        if _lowercase_hits(corpus, term):
            record["reason"] = "lowercase"
        elif count and _possessive_hits(corpus, term) / count >= _POSSESSIVE_RATIO:
            record["reason"] = "possessive"
        if record["reason"]:
            dropped.append(record)
        else:
            kept.append(dict(row))
    return kept, dropped


def write_filtered(path: str | pathlib.Path, rows: Sequence[Mapping[str, object]]) -> None:
    """写 `glossary.candidates.filtered.tsv`：四列 `词<TAB>次数<TAB>原因<TAB>示例`。

    与候选表严格分开：候选表是「请人工定稿这些词」，本表是「这些被自动剔掉了，原因在此」。
    空表写零字节文件（不是报错）。
    """
    lines: List[str] = []
    for row in rows:
        term = str(row["term"]).replace("\t", " ")
        reason = str(row.get("reason") or "").replace("\t", " ")
        example = _example_of(str(row.get("example") or ""))
        lines.append(f"{term}\t{int(row['count'])}\t{reason}\t{example}")
    text = "\n".join(lines) + ("\n" if lines else "")
    pathlib.Path(path).write_text(text, encoding="utf-8")


# --------------------------------------------------------------------------
# 保留项裁决表（lists/keep-candidates.tsv）
# --------------------------------------------------------------------------

#: `裁决` 列的两个合法取值；空 = 未裁决（`check` 会因此拦截）。
#: 分工说清：`glossary.tsv` 管「这一串该怎么译」，本表管「这整串要不要译」。
KEEP_DECISIONS: Tuple[str, ...] = ("保留", "照翻")

#: 本表的列序（首行 `# scope:` 之后直接是数据，不另写表头 —— 与其余清单一致）。
KEEP_COLUMNS: Tuple[str, ...] = ("原文", "次数", "原因", "示例", "裁决")


def _clean_cell(value: object) -> str:
    """单元格不能含制表符 / 换行（TSV 会断行断列）。"""
    return str(value or "").replace("\t", " ").replace("\n", " ").replace("\r", " ")


def load_keep_candidates(path: str | pathlib.Path) -> List[dict]:
    """读 `lists/keep-candidates.tsv`：不存在 ⇒ 空清单（不报错）。

    容错与其余清单同口径：`#` 起头是注释（含首行作用域），列数不足按空补齐，列数超出
    的整行跳过（多半是手改坏了）；**读时不修文件**。
    """
    target = pathlib.Path(path)
    if not target.is_file():
        return []
    text = target.read_text(encoding="utf-8")
    if text.startswith("\ufeff"):
        text = text[1:]
    rows: List[dict] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        columns = line.split("\t")
        if len(columns) < 4:
            continue
        columns += [""] * (len(KEEP_COLUMNS) - len(columns))
        rows.append(
            {
                "原文": columns[0],
                "次数": columns[1],
                "原因": columns[2],
                "示例": columns[3],
                "裁决": columns[4] if len(columns) > 4 else "",
                # 物理行号（注释行照计）：报错要能直接定位到「第几行没填」
                "行": lineno,
            }
        )
    return rows


def keep_decisions(path: str | pathlib.Path) -> Dict[str, str]:
    """读出已填的裁决：`{原文: 裁决}`，只收 `保留` / `照翻`。

    未填（空）与写错（越界）都不进结果 —— 前者由闸门拦，后者由 `check` 报错，
    这里静默跳过是为了让「读裁决」这一步永远不抛异常。
    """
    return {
        str(row["原文"]): str(row["裁决"])
        for row in load_keep_candidates(path)
        if str(row["裁决"]) in KEEP_DECISIONS
    }


def merge_keep_candidates(
    path: str | pathlib.Path, rows: Sequence[Mapping[str, object]]
) -> Tuple[int, int, int]:
    """把本轮候选并进 `lists/keep-candidates.tsv`，返回 `(新增, 总数, 未裁决)`。

    **合并语义**（这份文件承载人工裁决，不能被重扫抹掉）：

    * 文件不存在 ⇒ 新建，全部本轮候选按 `裁决` 空写入；
    * 已存在 ⇒ 旧行（含已填裁决、原次数、原示例）**逐字保留**，只把本轮新出现的原文
      追加在后面、`裁决` 留空；
    * 旧行即使本轮不再出现也**不删** —— 「上一轮判过保留」是人的结论，不该因为一次
      重扫就消失。

    因此本流程**只增不删**：要撤销某条裁决，把 `裁决` 改回空或改成另一取值即可。
    """
    target = pathlib.Path(path)
    existing = load_keep_candidates(target)
    seen = {str(row["原文"]) for row in existing}
    merged: List[dict] = list(existing)
    added = 0
    for row in rows:
        text = _clean_cell(row.get("original"))
        if not text or text in seen:
            continue
        seen.add(text)
        merged.append(
            {
                "原文": text,
                "次数": str(int(row.get("count") or 0)),
                "原因": _clean_cell(row.get("reason")),
                "示例": _clean_cell(row.get("example")),
                "裁决": "",
            }
        )
        added += 1
    undecided = sum(1 for row in merged if str(row["裁决"]) not in KEEP_DECISIONS)
    if not added:
        # 没有新候选 ⇒ 一个字节都不动：既不改既有裁决，也不为「本轮零候选」造空文件
        # （空文件会让 `check` 多一道无意义的闸门，也让「有没有候选」失去信号）。
        return 0, len(existing), undecided
    target.parent.mkdir(parents=True, exist_ok=True)
    lines: List[str] = list(entries.scope_header("keep-candidates"))
    # 列名与合法取值写在表里：这张表要人工逐行填，写错一个取值要等 `check` 第 8 道
    # 才报（还带一次全量闸门的耗时），表头是唯一能在填的时候看见的说明书。
    lines.append(
        "# 列：原文<TAB>次数<TAB>原因<TAB>示例<TAB>裁决"
        f"（只允许 {' / '.join(KEEP_DECISIONS)}；空 = 未裁决，闸门会拦）"
    )
    for row in merged:
        lines.append("\t".join([_clean_cell(row.get(key)) for key in KEEP_COLUMNS]))
    target.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return added, len(merged), undecided


# --------------------------------------------------------------------------
# 冻结术语表（check 之后只读）
# --------------------------------------------------------------------------

def load_frozen(path: str | pathlib.Path) -> Dict[str, str]:
    """读 `glossary.tsv`（两列 `原文<TAB>译文`）。

    **文件不存在 ⇒ 抛 `GlossaryError`**（`check` 据此 blocked 并给创建指引）；
    **显式空文件 ⇒ 返回 `{}`**（合法，第一版可不使用术语表）；
    **`#` 起头的行是注释**（与 `overrides.tsv` 同语法）—— 只有注释没有数据也算显式空表；
    列数不对 / 空列 / 重复登记 ⇒ `GlossaryError` 且带行号（物理行号，注释行照计）。
    """
    target = pathlib.Path(path)
    if not target.is_file():
        raise GlossaryError(
            f"缺少冻结术语表: {target.name}（先在产物目录建 glossary.tsv，"
            "可为空文件；空表即通过闸门）"
        )
    text = target.read_text(encoding="utf-8")
    if text.startswith("\ufeff"):
        text = text[1:]
    if not text.strip():
        return {}
    frozen: Dict[str, str] = {}
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        #: `#` 起头是注释行（与 `overrides.tsv` 同语法）：只认**行首**，
        #: 所以 `Foo<TAB>#bar` 里的 `#` 仍是第二列的正文。行号按物理行计，
        #: 报错定位不受注释影响。
        if line.lstrip().startswith("#"):
            continue
        columns = line.split("\t")
        if len(columns) != 2:
            # 3 列几乎总是「从候选表整行复制」：候选表是 `英文<TAB>次数<TAB>示例`，
            # 长得和术语表很像，整行贴过来只差一句话的提示 —— 这里直接把那句话说了。
            hint = (
                "；3 列是候选表形态（`glossary.candidates.tsv` 是 英文/次数/示例），"
                "贴进本表要删掉后两列、补上中文"
                if len(columns) == 3
                else ""
            )
            raise GlossaryError(
                f"glossary.tsv 第 {lineno} 行必须是 2 列（原文<TAB>译文），"
                f"实际 {len(columns)} 列{hint}"
            )
        source, translated = columns[0].strip(), columns[1].strip()
        if not source or not translated:
            raise GlossaryError(f"glossary.tsv 第 {lineno} 行有空列（两列均不得为空）")
        if source in frozen:
            raise GlossaryError(f"glossary.tsv 第 {lineno} 行重复登记专名 {source!r}")
        frozen[source] = translated
    return frozen


def load_frozen_lines(path: str | pathlib.Path) -> Dict[str, int]:
    """`{原文: 物理行号}` —— 只给报错定位用（「与第 7 行的术语表条目冲突」）。

    单独一份而不是让 `load_frozen()` 返回复合结构：术语表的**读法**（两列、去注释、
    重复登记报错）只该有一份实现，这里只复用它的解析结果与行号，不改任何判据。
    文件不存在 / 空表 ⇒ 空字典（冲突检测在缺表时没有可报的对象）。
    """
    target = pathlib.Path(path)
    if not target.is_file():
        return {}
    text = target.read_text(encoding="utf-8")
    if text.startswith("\ufeff"):
        text = text[1:]
    lines: Dict[str, int] = {}
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        columns = line.split("\t")
        if len(columns) != 2:
            continue
        source = columns[0].strip()
        if source and source not in lines:
            lines[source] = lineno
    return lines


def load_candidates(path: str | pathlib.Path) -> List[dict]:
    """读 `glossary.candidates.tsv`（三列 `英文<TAB>次数<TAB>示例`），返回候选行清单。

    这是 `scan` 产出的**旁路**候选表（不是冻结表）：这里只回答「有多少条、都是什么」，
    不做任何定稿判定 —— 它唯一的用途是让 `check` / `translate` 判断「本图到底有没有
    专名要冻结」。

    **三种失败严格区分**（a 的调用方据此决定「放行」还是「拦住」）：

    * 文件不存在（或读的瞬间消失）⇒ 返回 `[]`：没有候选本身就是合法状态，不是错；
    * 编码不是 UTF-8（用户手改 / GBK 存盘）⇒ 抛 `GlossaryError`；
    * 其它 `OSError`（权限等）⇒ 抛 `GlossaryError`。

    带 BOM 的 UTF-8（`utf-8-sig` 存盘）**不算失败**：BOM 剥掉后正常读入，首个 term 不会
    带上 `\ufeff` —— 只有真正解不出来的字节（GBK / Latin-1 等）才走上面第二档。

    后两种**绝不能静默当成空清单**：那会把「表坏了」伪装成「没有候选」，正好放行一张
    本该被拦下的 0 行冻结表（反面）。而且调用方（`check` 第 5 道）必须能把它变成
    blocked 缺口，不能让它冒成 traceback。

    为什么需要它（a）：0 字节的冻结表只有在「本图没有候选」时才算「没跑」；
    有候选却交一张空表，等于把「未定稿」伪装成「已冻结」，翻译阶段就再也没人管专名了。
    """
    target = pathlib.Path(path)
    if not target.is_file():
        return []
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        # `is_file()` 与 `read_bytes()` 之间被删/改名：与「不存在」同语义
        return []
    except OSError as exc:
        raise GlossaryError(
            f"候选表 {target} 无法读取：{exc}。请检查文件权限后重跑；"
            "它由 scan 产出，删掉重跑 scan 即可重建"
        ) from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GlossaryError(
            f"候选表 {target} 不是合法的 UTF-8 文本，无法解码"
            f"（{exc.reason}，字节偏移 {exc.start}）。候选表必须是 UTF-8："
            "请用 UTF-8 重新保存该文件（或删掉它重跑 scan 让它重新生成）后再重跑"
        ) from exc
    # 带 BOM 的 UTF-8（`utf-8-sig` 存盘 / 某些编辑器默认）也接受：剥掉 BOM 再按行切，
    # 否则首个 term 会变成 `\ufeffJeb`（term 对不上，专名约束静默失效）。
    if text.startswith("\ufeff"):
        text = text[1:]
    rows: List[dict] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        # `#` 起头是注释（首行粘贴提示就是一条）：不跳会把提示当成候选词，
        # 于是「本图有候选」被这条提示凭空造出来，0 行冻结表被误拦。
        if line.lstrip().startswith("#"):
            continue
        columns = line.split("\t")
        term = columns[0].strip()
        if not term:
            continue
        count = 0
        if len(columns) > 1:
            try:
                count = int(columns[1].strip())
            except ValueError:
                count = 0
        rows.append(
            {
                "term": term,
                "count": count,
                "example": columns[2].strip() if len(columns) > 2 else "",
            }
        )
    return rows


def frozen_hash(path: str | pathlib.Path) -> str:
    """冻结表的 `sha256`；文件不存在按空字节串哈希（`sha256(b"")`）。

    **按文件原始字节算，剥注释再哈希是不行的**：改一行注释确实会让哈希变、从而要求
    重跑 `check`，但那正是「你动过术语表」应有的反应 —— 一旦把注释剥掉再哈希，
    「只改注释」就会静默复用旧缓存键，事后审计时没人解释得清「表变了、键没变」。
    """
    target = pathlib.Path(path)
    data = target.read_bytes() if target.is_file() else b""
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------
# 纯判定（validate 调用，不写状态、不读文件）
# --------------------------------------------------------------------------


def term_pattern(term: str) -> "re.Pattern":
    """V4 的专名整体匹配正则（**唯一来源**，`mentions` / `term_violations` 共用）。"""
    return re.compile(r"(?<![A-Za-z0-9_])" + re.escape(str(term).strip()) + r"(?![A-Za-z0-9_])")


#: 账号 / URL 等「引用语境」标记：这些位置上的英文是标识符，不是正文专名。
#: 只认**紧邻**专名的前缀（窗口内且以标记收尾），避免把正文里的 `@` 装饰或
#: 普通冒号误判成引用。
_REFERENCE_BEFORE = re.compile(
    r"(?:user\s*name|username|handle|profile|用户名|账号|帐号)\s*[:：]\s*$"
    r"|@\s*$"
    r"|https?://\S*$"
    r"|www\.\S*$",
    re.IGNORECASE,
)


def _is_reference_site(text: str, start: int, window: int = 48) -> bool:
    """该次出现是否落在账号 / URL 引用语境里（只看**紧邻**前缀）。"""
    return bool(_REFERENCE_BEFORE.search((text or "")[max(0, start - window) : start]))


def mention_spans(text: str, term: str) -> List[Tuple[int, int]]:
    """专名在文本里**作为正文**整体出现的位置（账号 / URL 引用不计）。

    与 `term_pattern()` 同一条正则；只过滤「引用语境」这一种，正文里的专名
    照常返回 —— 全图一致性与定译要求不受影响。
    """
    source = text or ""
    return [
        match.span()
        for match in term_pattern(term).finditer(source)
        if not _is_reference_site(source, match.start())
    ]


def mentions(text: str, term: str) -> bool:
    """原文 / 译文里是否**整体**出现该专名（`Controller` 不被 `Control` 命中）。

    账号 / URL 引用语境里的出现不算（`username: Dream World Team` 是账号串，
    不是正文专名）；其余口径与 `term_violations` 完全一致。
    """
    candidate = str(term).strip()
    if not candidate or not _is_checkable_term(candidate):
        return False
    return bool(mention_spans(text, candidate))


def _span_inside(span: Tuple[int, int], covers: Sequence[Tuple[int, int]]) -> bool:
    """`span` 是否被某个**更长**的区间完整包住（等长不算覆盖）。"""
    start, end = span
    return any(
        c_start <= start and end <= c_end and (c_end - c_start) > (end - start)
        for c_start, c_end in covers
    )


def _covered_by_longer(
    term: str,
    spans: Sequence[Tuple[int, int]],
    hits: Sequence[Tuple[str, str, List[Tuple[int, int]]]],
) -> bool:
    """该词的**每一次**出现是否都落在更长的登记词区间里（长词优先的唯一判据）。

    `hits` 见 `_required_hits()`。`spans` 为空 ⇒ 返回 `False`（没有出现就等于没命中，
    由调用方按「未命中」处理，不走这条覆盖逻辑）。
    """
    if not spans:
        return False
    longer = [
        span
        for other, _chinese, other_spans in hits
        if other != term and len(other) > len(term)
        for span in other_spans
    ]
    return bool(longer) and all(_span_inside(span, longer) for span in spans)


def _required_hits(
    source: str, frozen: Mapping[str, str]
) -> List[Tuple[str, str, List[Tuple[int, int]]]]:
    """原文里**可能需要定译**的登记词：`[(英文词, 中文定译, 出现区间), ...]`。

    只收「登记了中文定译 + 通过 `_is_checkable_term()` + 原文里真出现」的条目，
    顺序与 `frozen` 一致（`term_violations()` 的报错顺序靠它保持稳定）。
    是否**真要求**还要再过 `_covered_by_longer()`（长词优先）。
    """
    hits: List[Tuple[str, str, List[Tuple[int, int]]]] = []
    for english, chinese in frozen.items():
        term = str(english).strip()
        if not chinese or not _is_checkable_term(term):
            continue
        spans = mention_spans(source, term)
        if spans:
            hits.append((term, str(chinese), spans))
    return hits


def term_required(source: str, term: str, frozen: Mapping[str, str]) -> bool:
    """该专名在这段原文里是否**需要定译**（已套用长词优先）。

    与 `term_violations()` 同一份判据，供跨条目一致性（`validate._cross_term_failures`）
    对齐：那边若按「命中即算一种译法」，会把只出现在长词内部的短词也算进来，
    重新制造刚刚消掉的矛盾（`Smith & Sons` 译作「史密斯父子」被判缺「史密斯」）。
    """
    candidate = str(term).strip()
    if not candidate or not frozen:
        return False
    hits = _required_hits(source or "", frozen)
    for name, _chinese, spans in hits:
        if name != candidate:
            continue
        return not _covered_by_longer(name, spans, hits)
    return False


def term_violations(
    original: str, translation: str, frozen: Mapping[str, str]
) -> List[str]:
    """V4 术语子项：原文含已登记英文专名 ⇒ 译文须含该专名的中文定译。

    英文专名用 `(?<![A-Za-z0-9_])<专名>(?![A-Za-z0-9_])` **整体匹配**，不得子串
    （`Controller` 不得被 `Control` 命中）；中文定译用**子串精确包含**（`\\b` 对
    中文不成立）。`default ≤3 字符不查`，单字母 / 纯数字 / 占位符片段不查；
    未登记词不受约束，不得据译名猜测拒收。

    **长词优先**：登记表里同时有 `Smith` 与 `Smith & Sons` 时，原文的
    `Smith & Sons` 会同时命中两条 —— 若两条都要求定译，译文永远只能满足一个，
    必然自相矛盾。判据是「短词的**每一次**出现都被某个更长登记词的区间包住 ⇒ 本轮
    不单独要求它」；短词只要在别处独立出现一次，照旧要求（不整词放过）。
    """
    if not frozen:
        return []
    target = translation or ""
    hits = _required_hits(original or "", frozen)
    problems: List[str] = []
    for term, chinese, spans in hits:
        if chinese in target:
            continue
        if _covered_by_longer(term, spans, hits):
            # 全部出现都在更长登记词内部：该长词的定译已经覆盖了这段原文
            continue
        problems.append(
            f"V4 术语：原文含专名 {term!r}，译文须含定译 {chinese!r}"
        )
    return problems


def overlapping_terms(frozen: Mapping[str, str]) -> List[Tuple[str, str]]:
    """登记表里「短词是长词的一部分」的组合：`[(短词, 长词), ...]`，长词在前排序。

    纯**登记形态**判据（不看任何文本）：短词以整体词形态出现在长词里，且长词
    自己登记了定译（identity 行 / 空定译不算 —— 那种长词不构成「长词优先」的替代）。
    只用于 `check` 第 5 道的信息项与人工排查，不参与任何拒收判定。
    """
    terms = [
        (str(english).strip(), str(chinese or ""))
        for english, chinese in frozen.items()
        if str(english).strip()
    ]
    pairs: List[Tuple[str, str]] = []
    for short, _short_chinese in terms:
        for long, long_chinese in terms:
            if len(long) <= len(short) or not long_chinese:
                continue
            if term_pattern(short).search(long):
                pairs.append((short, long))
    return sorted(set(pairs), key=lambda pair: (pair[1], pair[0]))


def _unescape_literal(text: str) -> str:
    """把**字面** `\\uXXXX` 还原成对应字符（只做这一层，不做其它反转义）。

    只用于 V4 数字守恒的入参归一：`\\u0020` 里的 `0020` 是转义码位，不是玩家可见的
    数字；模型把它还原成空格是**正确**行为，不该因此被判「数字不守恒」。

    归一是**单向、只此一处**的：不改任何入口数据、不回写 `entries.json`，
    也不影响返回值语义（`digits_preserved` 仍只回 bool）。
    """
    return _ESCAPE.sub(lambda match: chr(int(match.group(1), 16)), text or "")


#: V4 的 `§` 格式码（`§8Not…` / `§aHello`）：装饰不属于玩家可见文本，
#: 它的 `8` / `a` 绝不能参与数字守恒（实测 30 条误拒由此而来）。
_FORMAT_CODE = re.compile(r"§[0-9a-fk-or]", re.I)

#: 坐标三元组（`12106 66 11735`）：改一位就是「传到别的地方」，属硬拦。
_COORD_TRIPLE = re.compile(r"(?<![\w.])-?\d+(?:[ \t]+-?\d+){2}(?![\w.])")

#: 乱码串的形状：**≥8 字符、内部无空格、含 `;` 或 `=`**（`#541=62=98;=4` 这类
#: 随机口令）。卡片写的是 `;=/,` 四个分隔符都算，这里刻意只认 `;` `=`：
#: `,` `/` 在正常文本里太常见（`1,000,000`、`and/or`），按字面收会把**真数字**
#: 整段剔掉 —— 那是「漏拦」，比多报一条警告代价大得多。
_GARBAGE_RUN = re.compile(r"\S{8,}")

#: `N of M`（`1 of 23` / `6 of 9`）**不再需要单独分支**：`check_digits()` 按多重集合
#: 比 token，中文倒装「23 个中的第 1 个」天然通过（两个数都在）。严格判据
#: `digits_preserved()` 仍按序（方案 Z），分叉是有意的。

#: 口令 / 密码语境：这类原文里的数字**改一位就用不了**，一律硬拦。
_SECRET_CONTEXT = re.compile(r"(?i)\b(?:code|passcode|password|passphrase|key|pin|seed)\b")

#: 分层结果的中文标签（`detail` 与报告共用一份，别再各写一份）。
_DIGIT_KIND_LABELS = {
    "digits_coord": "坐标",
    "digits_numbered": "编号（#N）",
    "digits_secret": "口令 / 密码",
    "digits_3plus": "三位以上数字",
    "digits_short": "一两位数字",
    "digits_leet": "字母数字混写（leet）",
    "digits_camel": "驼峰词内数字",
    "digits_garbage": "乱码串",
    # 形态类 block 被「宽松等价」降级后的留痕（放行 + 记报告，不进拒收）。
    "digits_loose": "数字按宽松读法视为守恒",
}

def digit_kind_label(kind: object) -> str:
    """`check_digits()` 的 `kind` ⇒ 中文标签（`validate` 写 reason / 报告用）。

    标签只有 `_DIGIT_KIND_LABELS` 一份；未知 kind 原样返回，不抛错 —— 报告是旁路，
    一个没登记的 kind 不该让整段写不出来。
    """
    key = str(kind)
    return _DIGIT_KIND_LABELS.get(key, key)


#: block 层（维持拒收）：坐标 / 编号 / 口令 / 三位以上数字。
_DIGIT_BLOCK_KINDS = frozenset(
    {"digits_coord", "digits_numbered", "digits_secret", "digits_3plus"}
)

#: **永不降级**的硬判据：玩家照着做会出错的坐标、`#编号`、口令语境。
#: 其余 block（`digits_3plus`）在「宽松等价」成立时降为 warn —— 那是误拒的主要来源
#: （`100-meter sprint` → 「百米短跑」）。
_DIGIT_HARD_KINDS = frozenset({"digits_coord", "digits_numbered", "digits_secret"})

#: warn 层（放行并记报告）：短数字 / leet / 驼峰 / 乱码串 / 宽松等价降级。
_DIGIT_WARN_KINDS = frozenset(
    {"digits_short", "digits_leet", "digits_camel", "digits_garbage", "digits_loose"}
)


def _strip_format_codes(text: str) -> str:
    """把 `§` 格式码替换成空格（两侧**同口径**，见 `_digit_tokens()`）。"""
    return _FORMAT_CODE.sub(" ", text or "")


def _ascii_run(text: str, start: int, end: int) -> Tuple[int, int]:
    """数字所在的 ASCII alnum 连续段 `[left, right)`（`CAS3` / `Cool2Yeah` / `3D`）。"""
    left = start
    while left > 0 and text[left - 1].isascii() and text[left - 1].isalnum():
        left -= 1
    right = end
    while right < len(text) and text[right].isascii() and text[right].isalnum():
        right += 1
    return left, right


def _is_identifier_token(text: str, start: int, end: int) -> bool:
    """该数字是不是「标识符的一部分」：所在 ASCII 段**含大写字母且全大写/数字**。

    `CAS3` / `3D` / `SHA256` 属标识符，译文通常整串保留或整体改写，逐位比必然误判；
    `Cool2Yeah` 含小写字母 ⇒ **不算**标识符（旧实现只看紧邻单个大写字母，把它豁免了，
    实测 23 条误拒）。纯数字段（`1400`）也不算 —— 那是真数字，必须守住。
    """
    left, right = _ascii_run(text, start, end)
    run = text[left:right]
    if len(run) == end - start:  # 纯数字，两侧没有字母
        return False
    letters = [char for char in run if char.isalpha()]
    return bool(letters) and all(char.isupper() for char in letters)


def _garbage_spans(text: str) -> List[Tuple[int, int]]:
    """乱码串的字符区间：`\\S{8,}` 且含 `;` / `=`（见 `_GARBAGE_RUN` 的取舍说明）。"""
    spans: List[Tuple[int, int]] = []
    for matched in _GARBAGE_RUN.finditer(text or ""):
        chunk = matched.group(0)
        if ";" in chunk or "=" in chunk:
            spans.append((matched.start(), matched.end()))
    return spans


def _drop_garbage_spans(text: str) -> str:
    """把乱码串整段替换成空格（长度信息不再需要，位置对齐靠重新 finditer）。"""
    spans = _garbage_spans(text)
    if not spans:
        return text
    pieces: List[str] = []
    cursor = 0
    for start, end in spans:
        pieces.append(text[cursor:start])
        pieces.append(" ")
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _span_kind(
    text: str,
    start: int,
    end: int,
    garbage: Sequence[Tuple[int, int]],
    coords: Sequence[Tuple[int, int]],
) -> str:
    """单个数字的出现形态：`garbage` / `coordinate` / `numbered` / `camel` / `leet` / `plain`。"""
    if any(low <= start and end <= high for low, high in garbage):
        return "garbage"
    if any(low <= start and end <= high for low, high in coords):
        return "coordinate"
    if start > 0 and text[start - 1] == "#":
        return "numbered"
    left, right = _ascii_run(text, start, end)
    if any(char.isalpha() for char in text[left:right]):
        # 两侧都有字母 ⇒ 驼峰词内（`Cool2Yeah`）；只有一侧 ⇒ 词首 / 词尾的 leet（`Gam3`）。
        return "camel" if (start > left and end < right) else "leet"
    return "plain"


def _digit_spans(text: str) -> List[Tuple[str, int, int, str]]:
    """参与守恒的数字出现，带形态：`[(token, start, end, kind)]`。

    与 `_digit_tokens()` 同口径：同样的 `\\uXXXX` 归一、占位符剔除、格式码剥离、
    标识符豁免；**唯一区别**是不丢乱码串 —— 这里把它们的 `kind` 标成 `garbage`，
    供 `check_digits()` 降级成警告时报出（`_digit_tokens()` 则整段剔除）。

    `start` / `end` 是**归一后文本**（`text` 本身）上的下标，不是调用方原始串的下标。
    """
    body = _strip_format_codes(_KEEP_TOKEN.sub(" ", _unescape_literal(text or "")))
    garbage = _garbage_spans(body)
    coords = [(matched.start(), matched.end()) for matched in _COORD_TRIPLE.finditer(body)]
    spans: List[Tuple[str, int, int, str]] = []
    for matched in _NUMBER_TOKEN.finditer(body):
        start, end = matched.start(), matched.end()
        if _is_identifier_token(body, start, end):
            continue
        token = matched.group(0).replace(",", "")
        spans.append((token, start, end, _span_kind(body, start, end, garbage, coords)))
    return spans


def _digit_verdict(kind: str, token: str, original: str) -> Tuple[str, str]:
    """单个数字差异的层级：`(severity, kind)`。

    顺序即优先级：坐标 / 编号 / 口令语境是「玩家照着做会出错」的硬信息，
    哪怕只有一位也拦；三位以上数字同理（版本号、数量、坐标的后半段都在这里）。
    """
    if kind == "coordinate":
        return "block", "digits_coord"
    if kind == "numbered":
        return "block", "digits_numbered"
    if _SECRET_CONTEXT.search(_strip_format_codes(original or "")):
        return "block", "digits_secret"
    if len(token) >= 3:
        return "block", "digits_3plus"
    if kind == "garbage":
        return "warn", "digits_garbage"
    if kind == "camel":
        return "warn", "digits_camel"
    if kind == "leet":
        return "warn", "digits_leet"
    return "warn", "digits_short"


def check_digits(original: str, translation: str) -> List[dict]:
    """V4 数字守恒的**分层判据**：返回问题清单（空表 ⇒ 通过）。

    每项 `{"severity": "block"|"warn", "kind": ..., "detail": ...}`。
    `block` 才维持拒收；`warn` 由 `validate` 放行并记进报告。

    **先跑严格判据**（`digits_preserved`）：它已经涵盖汉字读法、量级词折算、英文数词、
    `\\uXXXX` 归一等全部「正确译法」的出口，通过就直接返回空表 —— 分层只负责
    **解释失败原因**，绝不另立一套更松的口径。

    **按多重集合比，不按下标配对**：实测上「原文 `Tacos's 1st Button` → 译文
    `Tacos的第一按钮`」这类丢一个短数字的情况，会让后续所有数字**下标整体错一位**，
    于是原封不动的 `-5100 221 -10997` 被逐位判成「坐标丢了」（实测 4 条假 block，
    正是既定口径明令「坐标不许放宽」的那一类）。改成「每个源 token 是否在译文里出现
    （按次数）」后顺序不再影响结论：`N of M` 的中文倒装（`1 of 23` → 「23 个中的第 1 个」）
    也一并解决，不需要单独的 N-of-M 分支。

    顺序仍由 `digits_preserved()` 守着（它先跑，通过就返回空表）——分层只解释失败，
    不承担「按序」这项判据。

    **两处补充**（不在卡片四种 `kind` 里，但必须有）：
    * `digits_extra` 不单列 —— 译文多出的数字沿用同一条长度规则（≥3 位仍 block），
      这样「凭空写个 507」不会被降级放行；
    * 乱码串（`garbage`）只可能落在 warn 层，因为 `digits_preserved` 已把它整段剔除。

    **宽松降级**：`problems` 算完之后，若 `digits_loosely_preserved()` 成立
    （数字一个没丢，只是换了汉字读法 / 换了顺序），则把**形态类** block 降为一条
    `digits_loose` warn；坐标 / `#编号` / 口令语境三类硬判据原样返回，永不降级。
    宽松 ≠ 放宽：真丢了数字时宽松也匹配不到，仍按原层级拒收。
    """
    if digits_preserved(original, translation):
        return []
    source_spans = _digit_spans(original)
    target_spans = _digit_spans(translation)
    if not source_spans and not target_spans:
        return []
    #: token ⇒ 出现形态（源优先；只在译文里出现的 token 用它自己的形态）。
    kind_of: Dict[str, str] = {}
    for token, _start, _end, kind in source_spans:
        kind_of.setdefault(token, kind)
    for token, _start, _end, kind in target_spans:
        kind_of.setdefault(token, kind)
    source_counts = Counter(span[0] for span in source_spans)
    target_counts = Counter(span[0] for span in target_spans)

    problems: List[dict] = []
    for token, count in source_counts.items():
        if target_counts.get(token, 0) >= count:
            continue
        severity, code = _digit_verdict(kind_of[token], token, original)
        problems.append(
            {
                "severity": severity,
                "kind": code,
                "detail": f"{_DIGIT_KIND_LABELS[code]}：{token!r} 未在译文中出现",
            }
        )
    for token, count in target_counts.items():
        if count - source_counts.get(token, 0) <= 0:
            continue
        severity, code = _digit_verdict(kind_of[token], token, original)
        problems.append(
            {
                "severity": severity,
                "kind": code,
                "detail": f"{_DIGIT_KIND_LABELS[code]}：译文多出 {token!r}",
            }
        )
    # 坐标三元组**顺序敏感**（反例）：`12106 66 11735` 重排成 `11735 66 12106`
    # 时多重集完全相等（上面两轮一条问题都不报），但传送点已经指到别处。
    # 逐条原文三元组必须在译文里原样出现 —— 这条不受下面的宽松降级影响。
    source_body = _strip_format_codes(_KEEP_TOKEN.sub(" ", _unescape_literal(original or "")))
    target_body = _strip_format_codes(_KEEP_TOKEN.sub(" ", _unescape_literal(translation or "")))
    for coords in _COORD_TRIPLE.finditer(source_body):
        triple = coords.group(0)
        if triple not in target_body:
            problems.append(
                {
                    "severity": "block",
                    "kind": "digits_coord",
                    "detail": f"{_DIGIT_KIND_LABELS['digits_coord']}：{triple!r} 未按原顺序出现",
                }
            )
    if problems and digits_loosely_preserved(original, translation):
        #: **只有形态类 block 允许降级**。坐标 / `#编号` / 口令语境三类硬判据
        # 永不降级 —— 「坐标顺序被调换」这种真事故会被宽松判据放过去，那比误拒严重得多。
        hard = [item for item in problems if item["kind"] in _DIGIT_HARD_KINDS]
        if hard:
            return hard
        tokens = "、".join(repr(item_token) for item_token in sorted(source_counts))
        return [
            {
                "severity": "warn",
                "kind": "digits_loose",
                "detail": f"{_DIGIT_KIND_LABELS['digits_loose']}：{tokens}",
            }
        ]
    return problems


def _digit_tokens(text: str) -> List[str]:
    """参与数字守恒的阿拉伯数字序列（两侧**同口径**剔除三类噪声）。

    * **标识符里的数字**（`CAS3` / `3D` / `SHA256`）：数字所在的 ASCII 段全为大写
      字母 / 数字时整段豁免 —— 译文通常原样保留或整体改写，逐位比必然误判。
      旧实现只看「紧邻单个大写字母」，把 `Cool2Yeah` 这类驼峰词也豁免了（实测 23 条）。
    * **`§` 格式码**（`§8` / `§a`）：装饰不属于可见文本，`8` / `a` 不参与守恒
      （实测 30 条）。两侧同剥。
    * **乱码串**（`#541=62=98;=4`）：随机口令，剔掉整段（见 `_GARBAGE_RUN` 的取舍）。

    单个数字以外（`1400` / `007`）一律保留 —— 那是真数字，必须守住。

    **千分位归一**：`500,000` 是一个数（记作 `500000`），旧实现切成 `500` + `000`
    后译文写 `50 万` / `500000` 必然长度不等 ⇒ 误拒正确译法。

     的「英文数词不产生约束」在 `digits_preserved()` 里单独处理（那是「原文没有
    数字、译文写了数字」的场景，不是序列剔除）。
    """
    body = _strip_format_codes(_KEEP_TOKEN.sub(" ", _unescape_literal(text)))
    body = _drop_garbage_spans(body)
    tokens: List[str] = []
    for matched in _NUMBER_TOKEN.finditer(body):
        if _is_identifier_token(body, matched.start(), matched.end()):
            continue
        tokens.append(matched.group(0).replace(",", ""))
    return tokens


def _has_number_word(text: str) -> bool:
    """原文是否含英文数词（`Ten lives` —— 译文写 `10 条命` 不算不守恒）。"""
    words = _NUMBER_WORD.search(_unescape_literal(text))
    return words is not None


def digits_preserved(original: str, translation: str) -> bool:
    """V4 数字守恒：原文中**未被占位符保护**的阿拉伯数字序列，按序等量出现在译文。

    「按序 + 等量」即两条序列逐位相等；`__MC_KEEP_n__` 内的数字由译前片段清单负责
    原样还原，不参与守恒（译文中也不该残留占位符，V2 另行拒收）。

    **兜底**：译文里一个阿拉伯数字都没有时，允许按序用汉字读法匹配（`10 → 十`、
    `9 → 九`、`2 → 两`、`500,000 → 五十万`）—— 那是**正确**译法，不该被判不守恒。
    混写（`十 9`）不兜：那种译文自己就不自洽。判据本体在
    `_chinese_numbers_in_order()`，只在原判据不通过之后才跑。

    **混写但带量级词**（`500,000 euros → 50 万欧元`）另走一支：把译文里的数字按
    `万` / `亿` 折算成数值（`_scaled_values()`），再与源数字逐位比 —— `50 万`
    折算回 `500000` 即守恒。`十 9` 这种折算前后都对不上的仍拒。

    **两侧都先做一次「字面 `\\uXXXX` → 字符」归一**：原文里的字面转义
    （反斜杠 + `u` + 四位十六进制，六个字符）本身带数字（`0020`），模型把它还原成
    真空格后数字序列就"少了一段" ⇒ 误判不守恒。只归一原文会制造**反向**误判
    （原文 `\\u0031` 玩家看到 `1`，译文写 `1` 是正确译法），所以必须两侧同归一。

    **两类豁免**（两侧同口径，见 `_digit_tokens()`）：① 紧邻大写字母的单个数字
    （`CAS3` 的 `3`）不算数字；② 原文只有英文数词（`Ten lives`）而译文写了阿拉伯数字
    —— 数词本来就不产生数字约束，不算不守恒。
    """
    source_numbers = _digit_tokens(original)
    target_numbers = _digit_tokens(translation)
    # ① 逐位相等（千分位已在 `_digit_tokens()` 里归一）
    if source_numbers == target_numbers:
        return True
    # ② 原文没有任何阿拉伯数字：只有英文数词时可写数字，否则不许凭空多出数字
    if not source_numbers:
        return _has_number_word(original) or not target_numbers
    # ③ 前导零是**编号**：只认逐位汉字读法（`007 → 零零七`），不许 `007 → 七`
    if any(len(token) > 1 and token.startswith("0") for token in source_numbers):
        return not target_numbers and _chinese_numbers_in_order(source_numbers, translation)
    # ④ 纯汉字读法（`2 months → 两个月`、`500,000 → 五十万`）
    if not target_numbers:
        return _chinese_numbers_in_order(source_numbers, translation)
    # ⑤ 混写但带量级词（`500,000 → 50 万`）：折算成数值再逐位比。纯混写（`十 9`）
    #    折算前后都对不上，仍按原判据拒。
    return _scaled_values(translation) == [int(token) for token in source_numbers]


def _chinese_numbers_unordered(source_numbers: Sequence[str], translation: str) -> bool:
    """每个源数字都能在译文里找到**互不复用**位置的汉字读法（允许乱序）。

    与 `_chinese_numbers_in_order()` 同一批读法（`_cn_readings()`，含量级省略），
    区别只在不要求保持原序 —— `1 of 23` 译成「23 个中的第 1 个」时，按序匹配
    会因为 `23` 跑到前面而失败，而这句话是完全正确的译法。
    """
    used: List[Tuple[int, int]] = []
    for token in source_numbers:
        readings = _cn_readings(token)
        if not readings:
            return False
        found: Optional[Tuple[int, int]] = None
        for reading in readings:
            cursor = 0
            while True:
                position = translation.find(reading, cursor)
                if position < 0:
                    break
                span = (position, position + len(reading))
                if _cn_bounded(translation, position, reading) and not any(
                    span[0] < end and span[1] > start for start, end in used
                ):
                    found = span
                    break
                cursor = position + 1
            if found:
                break
        if found is None:
            return False
        used.append(found)
    return True


def digits_loosely_preserved(original: str, translation: str) -> bool:
    """**宽松等价**判据：数字一个没丢、只是换写法 / 换了顺序。

    只用来把「形态类 block」降级成 warn（`check_digits()`），**不替代**严格判据：
    真丢了数字时这里同样匹配不到，仍按原层级拒收（不放宽）。

    三条：
    ① 两侧阿拉伯数字**多重集**相等（`1 of 23` → 「23 个中的第 1 个」，数字全在、顺序变了）；
    ② 译文无阿拉伯数字时按序匹配汉字读法（含量级省略：`100-meter` → 「百米」）；
    ③ 再补一次无序匹配（`_chinese_numbers_unordered()`），仍受 `_cn_bounded` 约束
       —— `五百` 不会命中 `五百万`，数量级说错照样拒。
    """
    source = _digit_tokens(original)
    if not source:
        return False
    target = _digit_tokens(translation)
    if target:
        return Counter(target) == Counter(source)
    if _chinese_numbers_in_order(source, translation):
        return True
    return _chinese_numbers_unordered(source, translation)


def digits_not_reduced(original: str, translation: str) -> bool:
    """**非英文源**的宽松数字判据 —— 译文里的阿拉伯数字个数不得少于原文。

    用于西里尔 / 希腊 / 假名 / 谚文原文（`classify.is_non_english_source()`）。这类原文
    的数字多是日期 / 时刻，正确译法会做**形态改写**：

    * `Успей до 1400!` → 「在 14:00 之前赶到！」：`1400` 被拆成 `14` + `00`，个数反增；
    * 反之 `1400` → 「十四点」个数归零 —— 那种**不该放行**（原文有数字，译文没有）。

    所以判据是「个数不减少」而不是「逐位相等」。**只在原判据（`digits_preserved`）
    不通过之后才用**，绝不替代它 —— 否则英文源的数字错误会被一起放过。

    两侧同做 `\\uXXXX` 归一与占位符剔除，口径与 `digits_preserved` 一致。
    """
    source_numbers = _DIGITS.findall(_KEEP_TOKEN.sub(" ", _unescape_literal(original)))
    target_numbers = _DIGITS.findall(_KEEP_TOKEN.sub(" ", _unescape_literal(translation)))
    return len(target_numbers) >= len(source_numbers) and bool(source_numbers)
