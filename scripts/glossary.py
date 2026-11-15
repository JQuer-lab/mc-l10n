"""术语表：候选提取、冻结读取与 V4 纯判定（规格 4.7「术语表来源与冻结」/ 6.4 V4）。

职责边界（I8 / I10）：

* 本模块**只提供纯函数**：`candidates()` / `write_candidates()` 是 `scan` 的
  确定性正则 + 计数（**不得调用模型**）；`load_frozen()` / `frozen_hash()` 只读文件；
  `term_violations()` / `digits_preserved()` 是 `validate` 会调用的纯判定。
* 本模块**不写条目状态、不改 `Entry`、不读 `entries.json`**；门控只在 `validate.py`。
* 两个文件两种性质，不得合并：`glossary.candidates.tsv`（`scan` 产出的旁路候选表，
  三列）与 `glossary.tsv`（人工定稿并冻结的正式表，两列）。
* 术语表**允许显式空文件**：空表即通过闸门，V4 的术语子项自动跳过，数字守恒照常。

停用词表与缩写表是 `glossary.py` 的内置常量（4.7 第 1 条：`SOURCE` 旧实现的
`STOPWORDS` / `ACRONYMS` 判据，按 2.6 只继承知识、不复制代码）。

自测：`python scripts/glossary.py`，全过打印 `PASS glossary` 并以 0 退出。
"""

from __future__ import annotations

import hashlib
import pathlib
import re
import sys
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

#: 4.7 原文给定的候选正则，**不得改**（自测逐字比对）。
CANDIDATE_RE = r"\b([A-Z][a-z]{2,}(?:\s+[A-Z][a-z]{2,}){0,2}|[A-Z]{3,})\b"

_CANDIDATE = re.compile(CANDIDATE_RE)

#: 句首高频虚词 / 界面动词：形如专名但不是专名（4.7「排除停用词」）。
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

#: 全大写但只是通用缩写 / 标识符，不当专名（4.7「排除缩写表」）。
ACRONYMS: frozenset = frozenset(
    """
    OK ID HP MP SP XP HPMAX FPS TPS API URL URI HTTP HTTPS JSON SNBT NBT
    CPU GPU RAM ROM SSD USB PNG JPG JPEG GIF OGG WAV MP3 MP4 UI UX GUI HUD
    NPC PVP PVE AOE DOT BUFF DEBUFF CD GCD DPS TPS
    UTF ASCII ANSI RGB RGBA HSL HSV
    """.split()
)

#: A.8 / 6.4：术语长度阈值，`≤` 该长度不查（默认 3，M4 试译校准值）。
TERM_MIN_LEN = 3

#: 6.4 V2 的占位符形状（保护片段的数字不必在译文中重现）。
_KEEP_TOKEN = re.compile(r"__MC_KEEP_\d+__")

#: 阿拉伯数字序列（数字守恒的最小口径，不认汉字数字与序数词）。
_DIGITS = re.compile(r"\d+")

#: I-04：汉字数字读法（`Base 10 → 十进制`、`9 → 九` 这类**正确**译法不该被判不守恒）。
_CN_DIGIT_CHARS = "零一二三四五六七八九"


def _cn_number(token: str) -> Optional[str]:
    """把一个阿拉伯数字串写成中文读法；超出「千」位 ⇒ `None`（退回原判据）。

    * 带前导零的编号（`007`）按**逐位**读（`零零七`）—— 那是编号不是数量；
    * `0`–`9999` 按中文数词组合（`10 → 十`、`20 → 二十`、`105 → 一百零五`）；
    * 更大的数（版本号 `1.21.11` 的某一段、时间戳）不做映射，免得猜错。
    """
    if not token.isdigit():
        return None
    if len(token) > 1 and token.startswith("0"):
        return "".join(_CN_DIGIT_CHARS[int(ch)] for ch in token)
    value = int(token)
    if value > 9999:
        return None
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
            if rest < 10 and base == 1000:
                return text + "零" + _CN_DIGIT_CHARS[rest]
            if rest < 10:
                return text + "零" + _CN_DIGIT_CHARS[rest]
            return text + (_cn_number(str(rest)) or "")
    return None


def _chinese_numbers_in_order(source_numbers: Sequence[str], translation: str) -> bool:
    """译文里**按序**能找到每个源数字的汉字读法（只在译文完全无阿拉伯数字时才用）。

    混写（`十 9`）不走这条路 —— 调用方已先判「译文含阿拉伯数字 ⇒ 按原判据拒」。
    """
    cursor = 0
    for token in source_numbers:
        written = _cn_number(token)
        if not written:
            return False
        position = translation.find(written, cursor)
        if position < 0:
            return False
        cursor = position + len(written)
    return True

#: **字面** `\uXXXX`（反斜杠 + u + 四位十六进制，六个字符）。
#: 前面的 `(?<!\\)` 负向断言不能省：作者写 `\\u0020`（转义过的反斜杠，玩家真要看到
#: `\u0020` 这串文本）时不得归一，否则「数字守恒」会漏掉它。
_ESCAPE = re.compile(r"(?<!\\)\\u([0-9a-fA-F]{4})")

#: 「缩写 + 点」形状（`B. B. Blacklite` 这类作者名 / 签名），命中其后的词不算专名。
_ABBR_BEFORE = re.compile(r"(?:[A-Z]\.\s*)+$")

#: I-09 句界：句末标点 + 换行（告示牌 / 书页的每一行都是一句）。
_SENTENCE_DELIMS = frozenset(".!?;:\n\r")

#: I-09 候选门槛之二：必须在**至少 3 个不同句子**里大写出现。
_MIN_CANDIDATE_SENTENCES = 3

#: I-12：英文数词表（原文只有数词、译文写阿拉伯数字**不算**不守恒）。
#: 收「明确是数量」的词 + `quarter`（`Quarter → 25 美分` 是真图被误拒的一条）。
_NUMBER_WORD = re.compile(
    r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|"
    r"fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|"
    r"sixty|seventy|eighty|ninety|hundred|thousand|dozen|quarter)\b",
    re.IGNORECASE,
)

#: 纯 ASCII 字母判定（单字母 / 纯数字 / 占位符片段一律不查，6.4 细则）。
_HAS_LETTER = re.compile(r"[A-Za-z]")


class GlossaryError(Exception):
    """冻结术语文档缺失、格式坏或重复登记。"""


# --------------------------------------------------------------------------
# 候选提取（scan 侧，纯确定性）
# --------------------------------------------------------------------------


def _is_checkable_term(term: str) -> bool:
    """V4 是否该对这条登记做判定（6.4 细则：短词 / 单字母 / 纯数字 / 占位符不查）。"""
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
    """按 4.7 正则抽专名候选，去停用词 / 缩写 / 缩写签名（纯函数、保序、含重复）。"""
    return [term for term, _start in _term_spans(text or "")]


def _term_spans(text: str) -> List[Tuple[str, int]]:
    """`[(候选词, 起始下标)]` —— `extract_terms` 的唯一实现（带位置，供句首判据）。

    I-09：候选筛选要看「这个词出现在句首还是句中」，所以需要位置；`extract_terms`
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


def candidates(entries_of_payload: Iterable[Mapping[str, object]]) -> List[dict]:
    """只对 `status == "todo"` 的条目提候选（4.7 第 1 条）。

    返回 `[{"term", "count", "example"}]`，按频次降序、同频按字母序（确定性）。

    **I-09：噪声过滤（只降噪声，不放松任何闸门）** —— 一个 token 要进候选表，必须同时满足

    1. **至少有一次不在句首**：句首大写的词绝大多数只是句子开头（`Ready` / `Welcome`），
       不是专名；真正专名总会在句中再出现一次；
    2. **在 ≥3 个不同句子里出现**：只出现一两次的大写词是自造词 / 一次性道具名，
       冻进术语表反而会把同形普通词按专名硬译（真图候选表 200+ 行，人工根本读不完）。

    口径注意：候选表**只影响「建议冻结哪些词」**，不影响 `V4` 术语校验 —— 冻结表由人工
    定稿，`check` 第 5 道仍按「非空候选 ⇒ 必须给冻结表」判，行数变少不会让闸门变松。
    """
    counts: Dict[str, int] = {}
    examples: Dict[str, str] = {}
    sentences_of: Dict[str, set] = {}
    non_initial: set = set()
    for order, entry in enumerate(entries_of_payload):
        if entry.get("status") != "todo":
            continue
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
        {"term": term, "count": counts[term], "example": examples[term]}
        for term in counts
        if term in non_initial and len(sentences_of.get(term, ())) >= _MIN_CANDIDATE_SENTENCES
    ]
    rows.sort(key=lambda row: (-int(row["count"]), str(row["term"])))
    return rows


def write_candidates(path: str | pathlib.Path, rows: Sequence[Mapping[str, object]]) -> None:
    """写 `glossary.candidates.tsv`：三列 `英文<TAB>次数<TAB>示例`，UTF-8（写时不带 BOM）。

    读入端（`load_candidates`）对带不带 BOM 都能吃：BOM 会被剥掉，不算错。

    空候选 ⇒ 写零字节文件（不是报错）：空输入也须产出完整产物（5.5）。
    """
    lines: List[str] = []
    for row in rows:
        term = str(row["term"]).replace("\t", " ")
        example = _example_of(str(row.get("example") or ""))
        lines.append(f"{term}\t{int(row['count'])}\t{example}")
    text = "\n".join(lines) + ("\n" if lines else "")
    pathlib.Path(path).write_text(text, encoding="utf-8")


# --------------------------------------------------------------------------
# 冻结术语表（check 之后只读）
# --------------------------------------------------------------------------


def load_frozen(path: str | pathlib.Path) -> Dict[str, str]:
    """读 `glossary.tsv`（两列 `原文<TAB>译文`）。

    **文件不存在 ⇒ 抛 `GlossaryError`**（`check` 据此 blocked 并给创建指引）；
    **显式空文件 ⇒ 返回 `{}`**（合法，第一版可不使用术语表）；
    列数不对 / 空列 / 重复登记 ⇒ `GlossaryError` 且带行号。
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
        columns = line.split("\t")
        if len(columns) != 2:
            raise GlossaryError(
                f"glossary.tsv 第 {lineno} 行必须是 2 列（原文<TAB>译文），"
                f"实际 {len(columns)} 列"
            )
        source, translated = columns[0].strip(), columns[1].strip()
        if not source or not translated:
            raise GlossaryError(f"glossary.tsv 第 {lineno} 行有空列（两列均不得为空）")
        if source in frozen:
            raise GlossaryError(f"glossary.tsv 第 {lineno} 行重复登记专名 {source!r}")
        frozen[source] = translated
    return frozen


def load_candidates(path: str | pathlib.Path) -> List[dict]:
    """读 `glossary.candidates.tsv`（三列 `英文<TAB>次数<TAB>示例`），返回候选行清单。

    这是 `scan` 产出的**旁路**候选表（不是冻结表）：这里只回答「有多少条、都是什么」，
    不做任何定稿判定 —— 它唯一的用途是让 `check` / `translate` 判断「本图到底有没有
    专名要冻结」。

    **三种失败严格区分**（T03a 的调用方据此决定「放行」还是「拦住」）：

    * 文件不存在（或读的瞬间消失）⇒ 返回 `[]`：没有候选本身就是合法状态，不是错；
    * 编码不是 UTF-8（用户手改 / GBK 存盘）⇒ 抛 `GlossaryError`；
    * 其它 `OSError`（权限等）⇒ 抛 `GlossaryError`。

    带 BOM 的 UTF-8（`utf-8-sig` 存盘）**不算失败**：BOM 剥掉后正常读入，首个 term 不会
    带上 `\ufeff` —— 只有真正解不出来的字节（GBK / Latin-1 等）才走上面第二档。

    后两种**绝不能静默当成空清单**：那会把「表坏了」伪装成「没有候选」，正好放行一张
    本该被拦下的 0 行冻结表（R45 的反面）。而且调用方（`check` 第 5 道）必须能把它变成
    blocked 缺口，不能让它冒成 traceback。

    为什么需要它（T03a / R45）：0 字节的冻结表只有在「本图没有候选」时才算「没跑」；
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
    """冻结表的 `sha256`；文件不存在按空字节串哈希（`sha256(b"")`，4.6）。"""
    target = pathlib.Path(path)
    data = target.read_bytes() if target.is_file() else b""
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------
# 纯判定（validate 调用，不写状态、不读文件）
# --------------------------------------------------------------------------


def term_pattern(term: str) -> "re.Pattern":
    """6.4 V4 的专名整体匹配正则（**唯一来源**，`mentions` / `term_violations` 共用）。"""
    return re.compile(r"(?<![A-Za-z0-9_])" + re.escape(str(term).strip()) + r"(?![A-Za-z0-9_])")


def mentions(text: str, term: str) -> bool:
    """原文 / 译文里是否**整体**出现该专名（`Controller` 不被 `Control` 命中）。

    与 `term_violations` 同一条正则（I8）；`_is_checkable_term` 的过滤也一致，
    因此「哪些专名参与判定」只有一份口径。
    """
    candidate = str(term).strip()
    if not candidate or not _is_checkable_term(candidate):
        return False
    return term_pattern(candidate).search(text or "") is not None


def term_violations(
    original: str, translation: str, frozen: Mapping[str, str]
) -> List[str]:
    """6.4 V4 术语子项：原文含已登记英文专名 ⇒ 译文须含该专名的中文定译。

    英文专名用 `(?<![A-Za-z0-9_])<专名>(?![A-Za-z0-9_])` **整体匹配**，不得子串
    （`Controller` 不得被 `Control` 命中）；中文定译用**子串精确包含**（`\\b` 对
    中文不成立）。`default ≤3 字符不查`，单字母 / 纯数字 / 占位符片段不查；
    未登记词不受约束，不得据译名猜测拒收。
    """
    if not frozen:
        return []
    source = original or ""
    target = translation or ""
    problems: List[str] = []
    for english, chinese in frozen.items():
        term = str(english).strip()
        if not chinese:
            continue
        if not mentions(source, term):
            continue
        if str(chinese) in target:
            continue
        problems.append(
            f"V4 术语：原文含专名 {term!r}，译文须含定译 {str(chinese)!r}"
        )
    return problems


def _unescape_literal(text: str) -> str:
    """把**字面** `\\uXXXX` 还原成对应字符（只做这一层，不做其它反转义）。

    只用于 V4 数字守恒的入参归一：`\\u0020` 里的 `0020` 是转义码位，不是玩家可见的
    数字；模型把它还原成空格是**正确**行为，不该因此被判「数字不守恒」。

    归一是**单向、只此一处**的：不改任何入口数据、不回写 `entries.json`，
    也不影响返回值语义（`digits_preserved` 仍只回 bool）。
    """
    return _ESCAPE.sub(lambda match: chr(int(match.group(1), 16)), text or "")


def _digit_tokens(text: str) -> List[str]:
    """I-12：参与数字守恒的阿拉伯数字序列（两侧**同口径**剔除两类噪声）。

    * **紧邻大写字母的单个数字**（`CAS3` / `3D`）：它是标识符的一部分，译文通常原样
      保留整个标识符，逐位比对必然误判；
    * 单个数字以外（`1400` / `007`）一律保留 —— 那是真数字，必须守住。

    I-12 的「英文数词不产生约束」在 `digits_preserved()` 里单独处理（那是「原文没有
    数字、译文写了数字」的场景，不是序列剔除）。
    """
    body = _KEEP_TOKEN.sub(" ", _unescape_literal(text))
    tokens: List[str] = []
    for matched in _DIGITS.finditer(body):
        token = matched.group(0)
        if len(token) == 1:
            before = body[matched.start() - 1] if matched.start() else ""
            after = body[matched.end()] if matched.end() < len(body) else ""
            if (before.isascii() and before.isupper()) or (
                after.isascii() and after.isupper()
            ):
                continue
        tokens.append(token)
    return tokens


def _has_number_word(text: str) -> bool:
    """I-12：原文是否含英文数词（`Ten lives` —— 译文写 `10 条命` 不算不守恒）。"""
    words = _NUMBER_WORD.search(_unescape_literal(text))
    return words is not None


def digits_preserved(original: str, translation: str) -> bool:
    """6.4 V4 数字守恒：原文中**未被占位符保护**的阿拉伯数字序列，按序等量出现在译文。

    「按序 + 等量」即两条序列逐位相等；`__MC_KEEP_n__` 内的数字由译前片段清单负责
    原样还原，不参与守恒（译文中也不该残留占位符，V2 另行拒收）。

    **I-04 兜底**：译文里一个阿拉伯数字都没有时，允许按序用汉字读法匹配（`10 → 十`、
    `9 → 九`）—— 那是**正确**译法，不该被判不守恒。混写（`十 9`）不兜：那种译文自己
    就不自洽。判据本体在 `_chinese_numbers_in_order()`，只在原判据不通过之后才跑。

    **两侧都先做一次「字面 `\\uXXXX` → 字符」归一**（P0-5）：原文里的字面转义
    （反斜杠 + `u` + 四位十六进制，六个字符）本身带数字（`0020`），模型把它还原成
    真空格后数字序列就"少了一段" ⇒ 误判不守恒。只归一原文会制造**反向**误判
    （原文 `\\u0031` 玩家看到 `1`，译文写 `1` 是正确译法），所以必须两侧同归一。

    **I-12 两类豁免**（两侧同口径，见 `_digit_tokens()`）：① 紧邻大写字母的单个数字
    （`CAS3` 的 `3`）不算数字；② 原文只有英文数词（`Ten lives`）而译文写了阿拉伯数字
    —— 数词本来就不产生数字约束，不算不守恒。
    """
    source_numbers = _digit_tokens(original)
    target_numbers = _digit_tokens(translation)
    if len(source_numbers) == len(target_numbers) and all(
        left == right for left, right in zip(source_numbers, target_numbers)
    ):
        return True
    # I-12 ②：原文没有任何阿拉伯数字、但有英文数词 —— 译文写数字是**正确**译法。
    if not source_numbers and target_numbers and _has_number_word(original):
        return True
    # I-04：阿拉伯数字逐位相等的判据只认拉丁数字，`Base 10 → 十进制` / `9 → 九` 这种
    # **正确**译法会被判「不守恒」（真图 V4 拒收）。译文里一个阿拉伯数字都没有时，
    # 允许按序用汉字读法匹配每个源数字；**混写**（`十 9`）仍按原判据拒 —— 那种译文
    # 自己就不自洽，不该被兜住。
    if not source_numbers or target_numbers:
        return False
    return _chinese_numbers_in_order(source_numbers, translation)


def digits_not_reduced(original: str, translation: str) -> bool:
    """I-03e：**非英文源**的宽松数字判据 —— 译文里的阿拉伯数字个数不得少于原文。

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


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------

_CASES: List = []


def _case(fn):
    _CASES.append(fn)
    return fn


def _entry(original: str, status: str = "todo") -> dict:
    """自测用最小条目（`candidates` 只读 `original` / `status`）。"""
    return {"uid": "0000000000000000", "original": original, "status": status}


@_case
def case_candidate_regex_is_verbatim() -> None:
    """4.7 原文正则逐字一致，不得改。"""
    expected = r"\b([A-Z][a-z]{2,}(?:\s+[A-Z][a-z]{2,}){0,2}|[A-Z]{3,})\b"
    assert CANDIDATE_RE == expected, f"候选正则被改动: {CANDIDATE_RE!r}"


@_case
def case_controller_not_matched_by_control() -> None:
    """6.4 细则 MUST：`Controller` 不得被 `Control` 命中（整体匹配、非子串）。"""
    problems = term_violations("The Controller is ready", "控制器就绪", {"Control": "控制"})
    assert problems == [], f"Control 不得子串命中 Controller: {problems}"
    problems = term_violations(
        "The Controller is ready", "控制器就绪", {"Controller": "控制器"}
    )
    assert problems == [], f"译文含定译应通过: {problems}"
    problems = term_violations(
        "The Controller is ready", "设备就绪", {"Controller": "控制器"}
    )
    assert len(problems) == 1 and "Controller" in problems[0], f"应拒收: {problems}"
    whole = term_violations("Controllers are ready", "控制器就绪", {"Controller": "控制器"})
    assert whole == [], f"整体匹配不得命中 Controllers 中的 Controller: {whole}"


@_case
def case_abbreviation_name_not_candidate() -> None:
    """`B. B. Blacklite` 是作者名（缩写形状），不得进候选表。"""
    assert extract_terms("B. B. Blacklite") == [], (
        f"缩写签名的专名不得入候选: {extract_terms('B. B. Blacklite')}"
    )
    rows = candidates([_entry("B. B. Blacklite")])
    assert rows == [], f"作者名不得成为候选: {rows}"
    assert extract_terms("Blacklite") == ["Blacklite"], "无缩写前缀时仍应作为候选"


@_case
def case_frequent_term_counted() -> None:
    """频次降序：`Gate` 出现三次应计数 3，且排在只出现一次的候选前。

    I-09 之后「只出现一两次」的词不再进候选表（见 `case_i09_candidate_noise_filtered`），
    所以这里只留 `Gate` 一条 —— 计数与排序口径不变。
    """
    rows = candidates(
        [
            _entry("The Gate is sealed"),
            _entry("Gate of Doom"),
            _entry("Open Gate"),
            _entry("Ancient Relic"),
        ]
    )
    counts = {row["term"]: row["count"] for row in rows}
    assert counts.get("Gate") == 3, f"Gate 应计数 3，实际 {counts}"
    assert "Ancient Relic" not in counts, f"I-09：只出现一次的词不进候选: {counts}"
    assert "Doom" not in counts, f"I-09：只出现一次的词不进候选: {counts}"
    assert [row["term"] for row in rows][0] == "Gate", f"频次最高者应排首位: {rows}"
    first = rows[0]
    assert first["example"] == "The Gate is sealed", f"示例应取首次出现的原文: {first}"
    assert len(rows[0]) == 3 and set(rows[0]) == {"term", "count", "example"}, (
        f"候选行只允许三键: {first}"
    )
    # 多词专名的**抽取**口径（`extract_terms`）不受候选过滤影响
    assert extract_terms("Ancient Relic") == ["Ancient Relic"], "多词专名须整体成条"


@_case
def case_i09_candidate_noise_filtered() -> None:
    """I-09：候选表只留「句中至少出现过一次」且「≥3 个不同句子」的词。

    真图候选表 200+ 行、人工读不完；其中绝大多数是句子开头的普通词（`Welcome` /
    `Ready`）和只出现一次的自造词。这两类冻进术语表反而会让同形普通词被按专名硬译。
    """
    # ① 句首一次 + 句中一次 + 另一句句首 ⇒ 句中见过、3 句 ⇒ 保留
    rows = candidates(
        [
            _entry("Castle door is open"),
            _entry("Enter the Castle now"),
            _entry("Castle"),
        ]
    )
    assert [row["term"] for row in rows] == ["Castle"], f"3 句且句中出现过 ⇒ 保留: {rows}"
    assert rows[0]["count"] == 3, rows

    # ② 只在句首出现（`Welcome`）⇒ 不保留（典型句子开头，不是专名）
    rows = candidates([_entry("Welcome home"), _entry("Welcome back"), _entry("Welcome")])
    assert rows == [], f"只在句首出现的词不得进候选: {rows}"

    # ③ 句中见过但只有 2 个句子 ⇒ 不保留（一次性道具名的典型形态）
    rows = candidates([_entry("The Castle is dark"), _entry("Castle gate")])
    assert rows == [], f"只出现在 2 句里 ⇒ 不保留: {rows}"

    # ④ 同一句里重复只算一句，但次数按出现次数计
    rows = candidates([_entry("Castle and Castle"), _entry("Enter Castle"), _entry("Castle")])
    assert [row["term"] for row in rows] == ["Castle"], f"3 句 ⇒ 保留: {rows}"
    assert rows[0]["count"] == 4, f"次数按出现次数计（2+1+1）: {rows}"

    # ⑤ 换行 = 句界（告示牌 / 书页每行一句）
    rows = candidates(
        [
            _entry("Go north\nthe Castle ahead"),
            _entry("the Castle up\nClimb now"),
            _entry("See the Castle"),
        ]
    )
    assert [row["term"] for row in rows] == ["Castle"], f"换行也算句界: {rows}"


@_case
def case_i10_check_gate_suggests_first_n() -> None:
    """I-10：第 5 道「0 行表 + 有候选」的文案必须给出「先冻多少条」的起步建议。"""
    import check  # noqa: PLC0415 - 只在本用例里需要（避免模块级循环导入）

    assert check.SUGGEST_FROZEN >= 1, "起步建议必须是正数"
    source = pathlib.Path(check.__file__).read_text(encoding="utf-8")
    assert "建议先冻结前 {suggest} 条" in source, "第 5 道文案必须带上起步建议"
    assert "SUGGEST_FROZEN" in source, "建议值必须取自常量（不得写死数字）"


@_case
def case_stopwords_and_acronyms_excluded() -> None:
    """停用词与缩写表内的词不进候选；多词专名去掉前置停用词。"""
    assert extract_terms("The Gate is sealed") == ["Gate"], "前置 The 应被剥掉"
    assert extract_terms("Press Enter") == [], f"界面动词不得入候选: {extract_terms('Press Enter')}"
    assert extract_terms("NPC and RGB") == [], f"缩写表内的词不得入候选: {extract_terms('NPC and RGB')}"
    assert "the" in STOPWORDS and "press" in STOPWORDS, "停用词表必须是小写、内容非空"
    assert "NPC" in ACRONYMS and "JSON" in ACRONYMS, "缩写表必须是大写、内容非空"


@_case
def case_non_todo_entries_ignored() -> None:
    """只对 `status == "todo"` 提候选（4.7 第 1 条）。

    夹具给足 3 条 todo（I-09 的句数门槛），另外各给 3 条 `kept` / `skipped` ——
    计数必须是 3 而不是 9，否则「非 todo 不计入」就只是句空话。
    """
    todo = [_entry("The Gate is sealed"), _entry("Open Gate now"), _entry("Go to the Gate")]
    others = [
        _entry("The Gate is sealed", status="kept"),
        _entry("Gate of Doom", status="kept"),
        _entry("Gate of Doom", status="skipped"),
    ]
    rows = candidates(todo + others)
    counts = {row["term"]: row["count"] for row in rows}
    assert counts == {"Gate": 3}, f"kept / skipped 的条目不得计入候选: {counts}"


@_case
def case_write_candidates_format() -> None:
    """三列 `英文<TAB>次数<TAB>示例`，UTF-8（写时不带 BOM）；示例内的制表符被压平。"""
    import tempfile

    rows = [
        {"term": "Gate", "count": 2, "example": "a\tb"},
        {"term": "Relic", "count": 1, "example": "Ancient Relic"},
    ]
    with tempfile.TemporaryDirectory() as tmpdir:
        path = pathlib.Path(tmpdir) / "glossary.candidates.tsv"
        write_candidates(path, rows)
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), "写出的候选表不得带 BOM（读入端兼容带 BOM 是另一回事）"
        lines = raw.decode("utf-8").splitlines()
    assert lines == ["Gate\t2\ta b", "Relic\t1\tAncient Relic"], f"三列格式不符: {lines}"
    assert all(len(line.split("\t")) == 3 for line in lines), "每行必须恰好三列"


@_case
def case_empty_and_missing_glossary() -> None:
    """显式空文件合法（`{}` + 空串哈希）；文件不存在 ⇒ 抛错。"""
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        path = pathlib.Path(tmpdir) / "glossary.tsv"
        path.write_text("", encoding="utf-8")
        assert load_frozen(path) == {}, "显式空文件必须返回空 dict"
        assert frozen_hash(path) == hashlib.sha256(b"").hexdigest(), "空文件哈希必须是空串哈希"
        missing = pathlib.Path(tmpdir) / "nope.tsv"
        assert frozen_hash(missing) == hashlib.sha256(b"").hexdigest(), "缺失文件取空串哈希"
        try:
            load_frozen(missing)
        except GlossaryError as exc:
            assert "缺少冻结术语表" in str(exc), f"报错文案不符: {exc}"
        else:
            raise AssertionError("文件不存在必须抛 GlossaryError")


@_case
def case_load_candidates_reads_three_columns() -> None:
    """T03a：候选表读成「有多少条、都是什么」；缺失 / 空文件 ⇒ 空清单（不是错误）。"""
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        path = pathlib.Path(tmpdir) / "glossary.candidates.tsv"
        assert load_candidates(path) == [], "文件不存在必须当空清单"

        path.write_text("", encoding="utf-8")
        assert load_candidates(path) == [], "零字节候选表必须当空清单"

        write_candidates(
            path,
            [
                {"term": "Modified Stick", "count": 3, "example": "a Modified Stick here"},
                {"term": "Relic", "count": 1, "example": "Ancient Relic"},
            ],
        )
        rows = load_candidates(path)
        assert [row["term"] for row in rows] == ["Modified Stick", "Relic"], rows
        assert [row["count"] for row in rows] == [3, 1], rows
        assert rows[0]["example"] == "a Modified Stick here", rows[0]

        # 次数列坏掉不算致命（候选表是旁路产物，不该因为一列脏就挡住闸门）
        path.write_text("Gate\tnot-a-number\tx\n", encoding="utf-8")
        assert load_candidates(path) == [{"term": "Gate", "count": 0, "example": "x"}]


@_case
def case_load_candidates_rejects_non_utf8() -> None:
    """非 UTF-8 候选表（GBK 存盘 / 用户手改）⇒ `GlossaryError`，**不许静默当空清单**。

    静默返回 `[]` 是最坏的选项：它会同时 ① 让第 5 道放行一张本该拦下的 0 行冻结表
    （R45 的反面），② 把「文件坏了」伪装成「本图没有专名」。所以这里必须是抛错，
    由调用方转成「第 5 道 blocked」/`TranslateError`，而不是冒成 traceback。

    第三段另钉一条正例：带 BOM 的 UTF-8 **合法**（BOM 剥掉即读），与本用例「编码合法性」
    同一族 —— 所以不另开用例，免得用例数虚涨、主题分散。
    """
    import codecs
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        path = pathlib.Path(tmpdir) / "glossary.candidates.tsv"
        path.write_bytes("修改的棍子\t1\t示例\n".encode("gbk"))
        try:
            load_candidates(path)
        except GlossaryError as exc:
            message = str(exc)
            assert path.name in message, f"报错必须点名文件: {message}"
            assert "UTF-8" in message, f"报错必须点明编码要求: {message}"
            assert "重新保存" in message or "重跑 scan" in message, (
                f"报错必须给可执行出路: {message}"
            )
        else:
            raise AssertionError("非 UTF-8 候选表必须抛 GlossaryError（不得静默当空清单）")

        # 对照：同一份内容用 UTF-8 存盘 ⇒ 正常读入（证明上面拦的是编码，不是内容）
        path.write_text("修改的棍子\t1\t示例\n", encoding="utf-8")
        assert load_candidates(path) == [{"term": "修改的棍子", "count": 1, "example": "示例"}]

        # 第三段：带 BOM 的 UTF-8（`utf-8-sig` 存盘 / 某些编辑器默认）⇒ **正常读入**。
        # BOM 必须剥掉：`str.strip()` 不会去 `\ufeff`（它不是空白字符），留着会让首个 term
        # 变成 `"\ufeffJeb"` —— 专名对不上原文，V4 术语校验既不报错也不生效，静默失效。
        # 这条断言就是钉住 `load_candidates` 里那两行 `startswith("\ufeff")`：
        # 谁删了它、或把 decode 换掉，这里必须红。行为对但无断言，正是本轮踩过的坑。
        path.write_bytes(codecs.BOM_UTF8 + b"Jeb\t6174\texample\n")
        rows = load_candidates(path)
        assert rows[0]["term"] == "Jeb", (
            f"带 BOM 的 UTF-8 必须剥掉 BOM 再读入（term 不得带 \\ufeff）: {rows!r}"
        )
        assert rows[0]["count"] == 6174, f"带 BOM 时候选行计数解析不符: {rows!r}"
        assert rows[0]["example"] == "example", f"带 BOM 时候选行示例列解析不符: {rows!r}"


@_case
def case_bad_glossary_line_reports_number() -> None:
    """坏行抛 `GlossaryError` 且带行号；重复登记同样报错。"""
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        path = pathlib.Path(tmpdir) / "glossary.tsv"
        path.write_text("Gate\t大门\nbroken\n", encoding="utf-8")
        try:
            load_frozen(path)
        except GlossaryError as exc:
            assert "第 2 行" in str(exc), f"坏行必须带行号: {exc}"
        else:
            raise AssertionError("列数不对必须抛 GlossaryError")
        path.write_text("Gate\t大门\nGate\t城门\n", encoding="utf-8")
        try:
            load_frozen(path)
        except GlossaryError as exc:
            assert "第 2 行" in str(exc) and "重复" in str(exc), f"重复登记报错不符: {exc}"
        else:
            raise AssertionError("重复登记必须抛 GlossaryError")
        path.write_text("Gate\t大门\nRelic\t遗物\n", encoding="utf-8")
        assert load_frozen(path) == {"Gate": "大门", "Relic": "遗物"}, "正常两列应读入"


@_case
def case_digits_preserved_rules() -> None:
    """数字守恒：按序、等量；占位符保护的数字不参与。"""
    assert digits_preserved("3 keys", "3 把钥匙") is True, "数字保留应通过"
    # I-04 改口：`3 → 三` 是**正确**译法（真图 `Base 10 → 十进制` / `9 → 九` 被误杀）
    assert digits_preserved("3 keys", "三把钥匙") is True, "汉字读法也应算守恒（I-04）"
    assert digits_preserved("Base 10", "十进制") is True, "`10 → 十` 必须通过（I-04）"
    assert digits_preserved("20 coins", "二十枚硬币") is True, "`20 → 二十` 必须通过（I-04）"
    assert digits_preserved("10 apples", "十 9 个") is False, "混写（汉字 + 阿拉伯）仍按原判据拒"
    assert digits_preserved("Level 3 of 5", "等级 3 / 5") is True, "按序等量应通过"
    assert digits_preserved("Level 3 of 5", "等级 5 / 3") is False, "顺序变化必须拒收"
    assert digits_preserved("Level 3 of 5", "第三关") is False, "汉字兜底也要按序逐个对上"
    assert digits_preserved("__MC_KEEP_0__ keys", "把钥匙") is True, "保护片段内的数字不参与"
    assert digits_preserved("No numbers", "没有数字") is True, "无数字时恒通过"
    assert digits_preserved("3 keys", "3 把钥匙 3 个") is False, "多出数字必须拒收"
    assert digits_preserved("10000 gold", "一万金币") is False, "超千位不做映射，退回原判据"


@_case
def case_v4_literal_escape_not_counted_as_digits() -> None:
    """P0-5：原文里的**字面** `\\u0020`（六个字符）不贡献数字 —— 还原成空格是正确译法。"""
    assert digits_preserved("a\\u0020b", "a b") is True, (
        "字面转义里的 0020 是码位、不是玩家可见数字"
    )
    assert digits_preserved("a\\u0020b", "a\\u0020b") is True, "两侧都不还原也应一致（同归一）"
    assert digits_preserved("Tip\\u003a 3 keys", "提示：3 把钥匙") is True, "非数字码位同理"
    # 归一不得放过真数字：归一后仍然对不上就要拒收
    assert digits_preserved("a\\u0020b 3", "a b") is False, "真数字 3 丢了必须拒收"


@_case
def case_v4_literal_escape_on_both_sides() -> None:
    """**两侧**都要归一：只归一原文会制造反向误判（`\\u0031` = 玩家看到的 `1`）。"""
    assert digits_preserved("x\\u0031", "x1") is True, "译文写 `1` 是正确译法"
    assert digits_preserved("x\\u0031", "x") is False, "归一后确实丢了数字 1，必须仍能拦住"
    assert digits_preserved("x1", "x\\u0031") is True, "反向同理：译文写成转义也算保留"


@_case
def case_v4_double_backslash_not_unescaped() -> None:
    """`\\\\u0020`（双反斜杠，玩家真要看到这串文本）里的 `0020` **仍参与**守恒。"""
    assert digits_preserved("a\\\\u0020b", "a b") is False, (
        "双反斜杠不得归一 ⇒ 0020 仍是原文数字，译文缺它必须拒收"
    )
    assert digits_preserved("a\\\\u0020b", "a \\u0020 b") is False, (
        "译文的单反斜杠转义归一后是空格 ⇒ 数字 0020 仍然缺"
    )
    assert digits_preserved("a\\\\u0020b", "a 0020 b") is True, "把 0020 原样译出应通过"


@_case
def case_short_terms_not_checked() -> None:
    """`≤3 字符`默认不查；单字母 / 纯数字 / 占位符片段不查。"""
    assert term_violations("Gem Stone", "宝石", {"Gem": "宝石"}) == [], "≤3 字符不查"
    assert term_violations("Gem Stone", "石头", {"Gem": "宝石"}) == [], "≤3 字符不查（缺定译也放过）"
    problems = term_violations("Gemstone", "石头", {"Gemstone": "宝石"})
    assert len(problems) == 1, f"4 字符应查: {problems}"
    for term in ("X", "123", "__MC_KEEP_0__"):
        assert term_violations(f"{term} thing", "东西", {term: "定译"}) == [], (
            f"{term!r} 不该被查"
        )


@_case
def case_i04_chinese_numeral_readings() -> None:
    """I-04：数字守恒认**汉字读法**（真图 `Base 10 → 十进制`、`9 → 九` 被误判丢译文）。

    五个正例照施工单：`10→十`、`9→九`、`10→10`、`20→二十`；两个反例守住边界 ——
    混写（`十 9`）与超千位（`10000→一万`）仍按原判据拒。
    """
    assert digits_preserved("Base 10", "十进制") is True, "`10 → 十` 必须通过"
    assert digits_preserved("9 lives", "九条命") is True, "`9 → 九` 必须通过"
    assert digits_preserved("Base 10", "十进制 10") is True, "`10 → 10` 原判据通过"
    assert digits_preserved("20 coins", "二十枚硬币") is True, "`20 → 二十` 必须通过"
    assert digits_preserved("10 apples", "十 9 个") is False, "混写仍按原判据拒"
    assert digits_preserved("10000 gold", "一万金币") is False, "超千位不做映射"
    assert digits_preserved("105 steps", "一百零五步") is True, "百位带零的读法"
    assert digits_preserved("7 of 9", "九中的七") is False, "汉字兜底也要**按序**对"
    assert _cn_number("007") == "零零七", "前导零按逐位读（编号不是数量）"
    assert _cn_number("10") == "十" and _cn_number("11") == "十一", "10/11 的读法"
    assert _cn_number("20") == "二十" and _cn_number("101") == "一百零一", "整十与百位带零"
    assert _cn_number("10000") is None, "超千位返回 None（退回原判据）"


@_case
def case_i03e_digits_not_reduced() -> None:
    """I-03e：非英文源的宽松判据 —— 个数不减少即可（只作 `digits_preserved` 的兜底）。

    真图 `Успей до 1400!` → 「在 14:00 之前赶到！」：`1400` 被拆成 `14` + `00`，
    逐位相等的判据必然失败，个数却是增加的。反之「十四点」把数字全丢了，必须仍拒。
    """
    assert digits_not_reduced("Успей до 1400!", "在 14:00 之前赶到！") is True
    assert digits_not_reduced("Успей до 1400!", "十四点前赶到！") is False, "数字丢光必须拒"
    assert digits_not_reduced("Успей до 1400!", "在 1400 之前赶到！") is True, "原样保留也通过"
    assert digits_not_reduced("Успей до 1400!", "在 14 之前赶到！") is True, (
        "宽松档只看个数：`1400→14` 也放行（形态改写的极端情形）"
    )
    assert digits_not_reduced("no digits here", "没有数字") is False, (
        "原文无数字时不适用（调用方应走原判据）"
    )


@_case
def case_i12_digit_exemptions() -> None:
    """I-12：两类数字豁免 —— `CAS3` 的 `3` 不算数字；英文数词不产生数字约束。

    真图误伤：`CAS3` 这类编号里的单个数字（紧邻大写字母）被算成「数字」，而译文常常
    整串原样保留、或把它译成 `CAS3 型`，逐位比对必然对不上；`Ten lives` 译成 `10 条命`
    更会被判「多了一个数字」。
    """
    # ① 紧邻大写字母的单个数字：两侧同口径剔除 ⇒ 原样保留与改写都通过
    assert digits_preserved("CAS3 activated", "CAS3 已启动") is True, "标识符里的数字不算数字"
    assert digits_preserved("CAS3 activated", "CAS3 型已启动") is True
    assert _digit_tokens("CAS3") == [] and _digit_tokens("3D") == [], "紧邻大写字母的单个数字剔除"
    # 真正的数字仍必须守（多位数、以及不与大写字母相邻的单个数字）
    assert _digit_tokens("Level 3") == ["3"], "空格后的单个数字是数量，不能剔"
    assert digits_preserved("Level 3", "第 5 关") is False, "真数字仍要逐位相等"
    assert digits_preserved("1400 gold", "1400 金币") is True
    assert digits_preserved("1400 gold", "一万金币") is False, "多位数不适用豁免"

    # ② 英文数词：原文没有阿拉伯数字、译文写数字 ⇒ 通过
    assert _has_number_word("Ten lives") and not _digit_tokens("Ten lives")
    assert digits_preserved("Ten lives", "10 条命") is True, "数词不产生数字约束"
    assert digits_preserved("A dozen eggs", "12 个蛋") is True, "`dozen` 同属数词"
    assert digits_preserved("Quarter", "25 美分") is True, (
        "`Quarter` 是数量词（真图被误拒的一条），译文写数字不算不守恒"
    )
    assert digits_preserved("No eggs here", "这里没有 12 个蛋") is False, (
        "原文没有数词时，译文凭空加数字仍要拒"
    )
    # 原文已经带阿拉伯数字时，数词豁免不得把真错误放过
    assert digits_preserved("Ten lives, 3 doors", "10 条命，5 扇门") is False, (
        "有阿拉伯数字时按原判据逐位比"
    )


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
    print(f"PASS glossary ({len(_CASES)} cases)")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
