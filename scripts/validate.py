"""`validate` 阶段：V1–V5 逐条判定 + 阶段入口的整组 / 跨条目扫描。

职责边界（头段 MUST）：

* `check()` 是**纯函数**：不读文件、不调 `cmdkit`、不调模型、不改 `entry` / `frozen`；
  只返回问题列表，空列表 = 通过。
* `run()` 负责阶段入口的三件事：`glossary_hash` 与冻结表一致性、整组（`face` 换行
  合计守恒）、跨条目（同一专名两种以上定译），然后落状态与 `rejects.json`。
* `validate` **不改译文**（不折行、不改段数、不重译），三处例外都是「同原文/同一条链
  上的一致性收敛」，且都自带兜底：`_repair_echoes()`（空转条目借用同原文的既有译文）、
  `_consistency_normalize()`（同原文多种译法归一）、`_align_typewriter_frames()`
  （逐字帧对齐到整句前缀）。三者在写入前都跑一遍 `check()`，过不了就退回原文。
* 组级 / 跨条目失败**只拒该条**：同组其余条目照常写回（`E4` 是对单条译文下的结论）。
* 例外是容量类：译文超过 NBT 字符串长度上限（`NBT_LEN`）时，该条所在组**整组不写**
  （`apply._drop_blocked_groups()`）—— 那是「写不下」，不是「判据不过」。

`rule` 优先级（同一 `uid` 多条规则合并成一条时取最高）：`V1 > V2 > V3 > V4 > V5`。
"""

from __future__ import annotations

import math
import pathlib
import re
import time
import unicodedata
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import agentplan
import book
import check as check_gate  # 本模块有同名函数 `check()`，必须起别名
import classify
import cmdkit
import config
import entries
import glossary
import layout
import report
import scan
import stats as stats_mod

#: `manifest.stage` 的校验完成值。
STAGE_VALIDATED = "validated"
#: `rejects.json` 行里的阶段名（各阶段只替换自己阶段的旧行）。
STAGE_NAME = "validate"

#: 四条规则的优先级（数字小 = 优先）。追加 V5（空转），**低于** V4 ——
#: 术语/数字都对了但根本没有翻（译文==原文）才是最后一档问题。
RULE_PRIORITY: Dict[str, int] = {"V1": 0, "V2": 1, "V3": 2, "V4": 3, "V5": 4}

#: `__MC_KEEP_n__` 残留。
_PLACEHOLDER_LEFT = layout._PLACEHOLDER  # noqa: SLF001 -  V2 与排版共用同一条正则


class ValidateError(Exception):
    """阶段前置条件不满足（术语表未冻结 / 已改动 / 产物缺失）⇒ CLI 退出码 2。"""


# --------------------------------------------------------------------------
#  V1–V5（纯函数）
# --------------------------------------------------------------------------


def _head(entry: Mapping[str, object]) -> Optional[str]:
    """`translation[0]`；不是长度 1 的数组时返回 `None`（形状问题另判 V1）。"""
    translation = entry.get("translation")
    if isinstance(translation, list) and len(translation) == 1:
        head = translation[0]
        if head is None:
            return None
        if isinstance(head, str):
            return head
    return None


#: 结构判据用的常量与正则（续句并入）。
#: 句末标点：前槽原文以它结尾就说明「这一句已经说完」，不再允许把后槽并进去。
#: **名字必须与下面 `_is_proper_noun()` 那套的 `_SENTENCE_END` 区分开**：本文件后段
#: （专名候选判据）有一份同名但更宽的集合（含 `，、：,`）。Python 模块级是「后定义覆盖
#: 前定义」，同名会让本判据在运行时悄悄换成宽集合 —— 通道 A 把 `…,` 当成收句（该放行的
#: 被拒）、通道 B 把中文逗号当完整句（不该放行的被放）。改名而不是改对方，是因为专名那侧的
#: 宽度有它自己的理由（`Death Counter:` 这类标签）。
_TAIL_STOPS = "。！？.!?…；;"
_FRAGMENT_MAX_CHARS = 40
_FRAGMENT_MAX_WORDS = 5
_CJK_TEXT = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_ASCII_WORD = re.compile(r"[A-Za-z][A-Za-z'’-]*")
_LOWER_HEAD = re.compile(r"^[a-z]")
#: 续句槽的合法首字符（除小写字母外）：残留尾词常常以标点开头（`, and more`）。
_TAIL_HEAD_CHARS = ",.;:!?)]"
_TEXT_SUFFIX = re.compile(r"\.text$")
_TAIL_INDEX = re.compile(r"\[\d+\]$")


def _slot_container(entry: Mapping[str, object]) -> Optional[Tuple[str, tuple, tuple, str]]:
    """条目的「槽容器」身份：同一容器里的不同 `[n]` 才是互为兄弟的槽。

    四元组 = `source_file` + `block_pos` + `chunk` + 容器路径。容器路径去掉末尾 `.text`
    与末尾 `[N]`：物品的 `Items[2]…lore[3].text` 与 `…lore[2].text` 落在同一个 `…lore`。

    返回 `None` = 没有 `field_path`／`source_file`（无法判兄弟，一律不放行）。
    """
    field_path = entry.get("field_path")
    source_file = entry.get("source_file")
    if not isinstance(field_path, str) or not field_path:
        return None
    if not isinstance(source_file, str) or not source_file:
        return None
    path = _TEXT_SUFFIX.sub("", field_path)
    path = _TAIL_INDEX.sub("", path)
    block_pos = entry.get("block_pos")
    chunk = entry.get("chunk")
    return (
        source_file,
        tuple(block_pos) if isinstance(block_pos, (list, tuple)) else (),
        tuple(chunk) if isinstance(chunk, (list, tuple)) else (),
        path,
    )


def _is_short_tail(text: str) -> bool:
    """`True` = 这段原文只可能是「上一句没说完的尾巴」。

    非空、≤40 字符、不含 CJK、ASCII 词 ≤5。含中文的原文不是待翻的英文残句，
    长句（>5 词）也不会是断行尾巴 —— 两类都不许当成续句置空。
    """
    stripped = text.strip()
    if not stripped or len(stripped) > _FRAGMENT_MAX_CHARS:
        return False
    if _CJK_TEXT.search(stripped):
        return False
    return len(_ASCII_WORD.findall(stripped)) <= _FRAGMENT_MAX_WORDS


def _null_slot_covered(
    entry: Mapping[str, object], siblings: Sequence[Mapping[str, object]]
) -> bool:
    """唯一出口：本条 `translation=[null]` 是否算「已被相邻槽覆盖」。

    放行需**同时**满足：容器内 `slot-1` 的兄弟存在（同一容器）、本条原文是短尾、
    兄弟的有效文本非空，且满足两条通道之一：

    * **A 前槽未收句** —— 兄弟原文不以句末标点结尾，且兄弟有译文。对应「模型把两句
      并成一句中文」，本条已无独立文字可写。
    * **B 残留尾词** —— 兄弟有效文本是中文、并以句末标点结尾，本条原文以小写字母或
      标点开头。对应「上一轮已并入、源里只剩英文尾词」（实测那两条走这条）。

    成书页一律不放行：页边界是硬换行，把一页并进前一页等于丢一整页（`book` 不自动
    拆页、也不合并页）。页内槽同理 —— 交互页现在一槽一条，槽之间是并列的渲染单元，
    把后一槽当「上一句的尾巴」清空，等于把那一段字从页面上删掉。
    """
    original = str(entry.get("original") or "")
    if not original.strip():
        return False
    if book.is_book_text_entry(entry):
        return False
    if not _is_short_tail(original):
        return False
    slot = _slot_of(entry)
    if slot < 1:
        return False
    container = _slot_container(entry)
    if container is None:
        return False
    uid = entry.get("uid")
    previous: Optional[Mapping[str, object]] = None
    for other in siblings:
        if other is entry or (uid is not None and other.get("uid") == uid):
            continue
        if _slot_of(other) != slot - 1:
            continue
        if _slot_container(other) != container:
            continue
        previous = other
        break
    if previous is None:
        return False

    translation = _head(previous)
    # 只有空白的译文不算「有译文」：它承载不了前槽语义。
    if translation is not None and not translation.strip():
        translation = None
    previous_original = str(previous.get("original") or "")
    effective = translation if translation else previous_original
    if not effective.strip():
        return False

    # 通道 A：前槽原文未收句 + 前槽已有译文
    previous_tail = previous_original.strip()
    if translation and previous_tail and previous_tail[-1] not in _TAIL_STOPS:
        return True

    # 通道 B：前槽有效文本是中文完整句 + 本条是英文尾词
    effective_tail = effective.rstrip()
    head_char = original.strip()[:1]
    if (
        effective_tail
        and effective_tail[-1] in _TAIL_STOPS
        and _CJK_TEXT.search(effective_tail)
        and (_LOWER_HEAD.match(head_char) or head_char in _TAIL_HEAD_CHARS)
    ):
        return True

    return False


def _v1(entry: Mapping[str, object], face: bool, covered: bool = False) -> List[dict]:
    """V1 分段完整性 + 空串 + 单条换行守恒（三条 `face` 例外 + 成书页例外）。

    成书页不走换行守恒：换行在书页里是排版（`book.split_pages()` 只在硬换行处断页、
    不丢字；页数由 `book.pages_needed()` 按折行算）——。

    `covered=True` 由 `check()` 透传：本条已被同容器相邻槽覆盖（`_null_slot_covered()` 判过），非 face 组也允许 `translation[0] is None`。
    """
    original = str(entry.get("original") or "")
    translation = entry.get("translation")
    problems: List[dict] = []

    #: schema 3 起 `parts` 不再落盘（恒等于 `[original]`，逐行建模下长度恒为 1）。
    #: 原判据「`parts` 必须是长度 1 的数组」等价于「`original` 必须是字符串」，
    #: 换成后者，判定结果逐条不变。
    if not isinstance(entry.get("original"), str):
        problems.append({"rule": "V1", "reason": "original 必须是字符串（逐行建模）"})
        return problems
    if not isinstance(translation, list) or len(translation) != 1:
        problems.append(
            {"rule": "V1", "reason": "translation 必须是长度 1 的数组（逐行建模）"}
        )
        return problems

    head = translation[0]
    if head is not None and not isinstance(head, str):
        problems.append(
            {"rule": "V1", "reason": f"translation[0] 必须是 str 或 null，实际 {type(head).__name__}"}
        )
        return problems

    if original:
        # 原文非空段
        if head is None:
            if not face and not covered:
                problems.append(
                    {
                        "rule": "V1",
                        "reason": "原文非空段的 translation[0] 为 null，仅 face 组或同容器续句并入可刻意清空",
                    }
                )
        elif head == "":
            problems.append({"rule": "V1", "reason": "原文非空段对应译文不得为空串"})
    else:
        # 原文空段： ① 允许 face 组给非空译文（把文本分布到空槽）
        if head is not None and head != "" and not face:
            problems.append(
                {"rule": "V1", "reason": "原文为空段却给出非空译文，仅 face 组可写空槽"}
            )

    # 成书页的换行是**排版**，不是分段：`book.pages_needed()` 按折行算页数、
    # `split_pages()` 只在硬换行处断页且不丢字，所以「多一个换行」既不会漏字也不会
    # 撑破页数（实测规则书首页 20 行本就是源页自己折出来的）。守恒判据对书页纯误拒。
    if (
        head is not None
        and not book.is_book_text_entry(entry)
        and head.count("\n") != original.count("\n")
    ):
        problems.append(
            {
                "rule": "V1",
                "reason": (
                    f"换行不守恒：原文 {original.count(chr(10))} 个，"
                    f"译文 {head.count(chr(10))} 个（单行载体：分段用空格，别插 \\n）"
                ),
            }
        )
    return problems


def _v2(entry: Mapping[str, object]) -> List[dict]:
    """V2 占位符残留：译文里不得还有 `__MC_KEEP_n__`。"""
    head = _head(entry)
    if head is None:
        return []
    if _PLACEHOLDER_LEFT.search(head):
        return [{"rule": "V2", "reason": "译文残留 __MC_KEEP_n__ 占位符（译前片段未还原）"}]
    return []


def _measured_head(head: str) -> str:
    """宽度判据的入参：整条组件字面量只量内层文本（与 `translate._measured_text` 同口径）。

    量 JSON 源码（`{"text":"…","italic":false}`）会把引号、键名、`false` 都算成像素，
    `name` / `title` 档因此得到假超宽。定位不到内层（多 text 节点 / SNBT 裸串）就按原串量，
    与旧行为一致。
    """
    inner = cmdkit.component_inner_text(head)
    return inner if inner is not None else head


def _v3(entry: Mapping[str, object]) -> List[dict]:
    """V3 排版：按 `hints.width` 查；`hard` 拒收、`soft` 只告警；`book` 判折行行数。"""
    head = _head(entry)
    if head is None:
        return []
    hints = entry.get("hints")
    kind = str((hints or {}).get("width") or "none") if isinstance(hints, Mapping) else "none"
    if kind == "none":
        return []  # 聊天栏无宽度约束
    if kind not in layout.LIMITS:
        return []  # 未知档位不臆判

    # `text_display` 的像素行宽是**逐实例**的（`hints.width_px` = `line_width`），
    # 没有该字段时用档位默认值。取数字只经 `layout.limit_of()`。
    width_px = hints.get("width_px") if isinstance(hints, Mapping) else None
    limit, lines, enforce = layout.limit_of(
        kind, width_px if isinstance(width_px, int) else None
    )
    if layout.checks_wrapped_lines(kind):
        # （原第二步已改口径）：`book` **不再**因「折行超过 14 行」拒收 ——
        # 超一页的译文由 `apply` 拆成「原页 + 紧接其后的溢出页」，所以 14 行不是上限
        # 而是**分页单位**。唯一还该拒收的是「拆出来超过成书 100 页上限」（客户端
        # `WrittenBookContent` 的 `pages` codec 上限），那种书写出来整本读不出。
        #
        # 这条判据与 `translate._width_issue()` 同一个来源（`book.exceeds_capacity`），
        # 避免「自检说超宽、终判说过得去」这种两边不一致。
        if cmdkit.is_component_literal(head):
            # 补漏：`pages` 的元素是 `Filterable<Component>`，组件字面量页的真实宽度
            # 要解析组件后才算得出，按 JSON 源码折行只会得到假溢出（实测 5025fb5f… 即此
            # 类）⇒ 跳过行数判据。守卫只此一份（`cmdkit.is_component_literal`）。
            return []
        needed = book.pages_needed(head)
        if needed > book.MAX_PAGES:
            return [
                {
                    "rule": "V3",
                    "reason": (
                        f"{kind} 拆页后 {needed} 页，超过成书 {book.MAX_PAGES} 页上限"
                        f"（{enforce}：拒收）"
                    ),
                }
            ]
        return []

    ok, measured, limit_px, line_budget, enforce = layout.check(
        _measured_head(head), kind, width_px if isinstance(width_px, int) else None
    )
    if ok:
        return []
    detail = (
        f"{kind} 宽度 {measured}px 超过 {limit_px}px"
        if measured > limit_px
        else f"{kind} 渲染 {_measured_head(head).count(chr(10)) + 1} 行超过 {line_budget} 行"
    )
    if enforce == "soft":
        return [{"rule": "V3", "warning": True, "reason": detail + "（soft：仅告警，不改状态）"}]
    return [{"rule": "V3", "reason": detail + "（hard：拒收）"}]


def _v4(entry: Mapping[str, object], frozen: Mapping[str, str]) -> List[dict]:
    """V4 术语 + 数字守恒（判定本体在 `glossary`，此处只搬运）。

    数字走 `glossary.check_digits()` 的**两层口径**：`block` 才进 `problems`
    （拒收），`warn` 带 `warning=True` 由 `run()` 送进 `soft`（放行、进报告）。
    分层的理由：坐标 / 编号 / 口令 / 三位以上数字改一位玩家就照做错；而颜色码、
    leet（`Cool2Yeah`）、驼峰、1–2 位孤立数字的差异多为**译文形态**不同，一律拒收
    等于把正确译法打回重译（实测 95 条里约 2/3 是这类）。
    """
    head = _head(entry)
    if head is None:
        return []
    original = str(entry.get("original") or "")
    problems = [
        {"rule": "V4", "reason": reason}
        for reason in glossary.term_violations(original, head, frozen)
    ]
    issues = glossary.check_digits(original, head)
    blocks = [item for item in issues if item.get("severity") == "block"]
    if blocks:
        # 非英文源（西里尔 / 希腊 / 假名 / 谚文）的数字多会被**形态改写**
        # （`Успей до 1400!` → 「在 14:00 之前赶到！」），逐位相等的判据必然误拒。
        # 只对这类条目退到「个数不得减少」，原文是英文的一律仍按原判据。
        rescued = classify.is_non_english_source(
            original
        ) and glossary.digits_not_reduced(original, head)
        if not rescued:
            first = blocks[0]
            problems.append(
                {
                    "rule": "V4",
                    # `detail` 自带 kind 中文名（`三位以上数字：'100' 未在译文中…`），
                    # 这里不再前置一次标签，否则报告里会出现「（三位以上数字）：三位以上数字：」。
                    "reason": f"数字不守恒：{first.get('detail')}",
                    # face 组的数字守恒改**组级**判定（断点可以在槽间移动），组内逐条
                    # 判出的数字子项会被 `_group_digits_pass()` 撤掉 —— 用 `kind` 精确区分
                    # 「数字子项」与「术语子项」（只有前者可撤，术语必须逐条守）。
                    "kind": "digits",
                }
            )
    warns = [item for item in issues if item.get("severity") != "block"]
    if warns:
        # 一条条目只报**一条** warn（多个数字差异合并在 reason 里）：报告按条目列，
        # 同一 uid 连排两行相同的原文/译文只会让读者以为重复计数。
        details: List[str] = []
        for item in warns:
            text = str(item.get("detail") or "")
            if text and text not in details:
                details.append(text)
        kinds = sorted({str(item.get("kind") or "") for item in warns if item.get("kind")})
        problems.append(
            {
                "rule": "V4",
                "warning": True,
                "severity": "warn",
                "kind": kinds[0] if kinds else "",
                "kinds": kinds,
                "reason": f"数字差异：{'；'.join(details)}（warn：放行并记报告）",
                # `original` / `translation` 一并带上，`run()` 只额外补 uid / source_file。
                "original": original,
                "translation": head,
            }
        )
    return problems


#: 空转比较前的归一：剥 `§` 格式码 → NFKC（全角转半角）→ 去首尾空白 → 去尾部标点。
#: 只用于**判「有没有实质改写」**，不改任何写回值。
_IDLE_TAIL = "：:，,。.！!？?、"


def _idle_key(text: str) -> str:
    """空转判定用的归一键（`GG！` 与 `GG !`、`ID #%s` 与 `Id #%s` 同键）。"""
    value = str(text or "")
    value = re.sub(r"§[0-9A-FK-ORa-fk-or]", "", value)
    value = unicodedata.normalize("NFKC", value)
    # 先剥尾部标点、再剥一次空白：`GG !` 与 `GG！` 归一后都是 `GG`
    # （NFKC 把全角 `！` 变成半角，`GG !` 的标点前还留着一个空格）。
    return value.strip().rstrip(_IDLE_TAIL).strip().casefold()


def _v5(entry: Mapping[str, object]) -> List[dict]:
    """空转 —— 译文与原文**实质相同**（逐字相同，或只差大小写 / 全半角 / 尾部标点）。

    为什么需要这一条：`V1`–`V4` 全都只看「译文自身合不合法」，一条原样抄回来的英文
    在 V1–V4 四条下**全部通过**（长度不变、占位符干净、宽度够、术语和数字都「守恒」）。
    实测 2,717 条空转就是这么被计成「已翻」的。

    **为什么不能只比逐字相等**：`GG ! → GG！`（标点全角化）、`Id #%s → ID #%s`（改大小写）
    这两类「译文」在旧判据下一路放行 —— 玩家看到的还是英文，只在 `verify` 的残留栏目
    露馅，然后被逐条裁决成「保留英文」或反复改译。归一后相等即视为没翻。

    **为什么只判 (b)(c)**：`idle_shape` 的 (a) 档是**合法保留**（内部 ID / `LastOutput` /
    符号 / 品牌缩写）—— 那些条目在 `classify` 阶段就已经是 `kept`，根本到不了本阶段；
    万一到了（老产物、人工改状态），此处也**不得**报 V5，否则会误杀 800 条引号 ID 与
    129 条驼峰。判据只有 `classify.idle_shape()` 一份 —— 归一化不得绕过它，
    所以 `DVR PMC → DVR PMC！` 这类（(a) 代号档）仍放行。

    返回的 problem 上带 `tier`：`reject`（(b) 该翻未翻 ⇒ `rejected`）/ `idle_pending`
    （(c) 拿不准 ⇒ 待人工裁决）。`tier` 只在本模块内部流转，不写进 `rejects.json`（schema）。
    """
    original = str(entry.get("original") or "")
    head = _head(entry)
    if not original or head is None or _idle_key(head) != _idle_key(original):
        return []
    exact = head == original
    loc = entry.get("loc")
    loc_type = str(loc.get("type") or "") if isinstance(loc, Mapping) else ""
    verdict, _why = classify.idle_shape(original, str(entry.get("field_path") or ""), loc_type)
    if verdict == classify.IDLE_KEPT:
        return []
    return [
        {
            "rule": "V5",
            "reason": (
                "译文与原文逐字相同（空转）"
                if exact
                else "译文与原文仅大小写 / 标点不同（空转）"
            ),
            "tier": verdict,
        }
    ]


def _covered_null_slots(
    candidates: Sequence[Mapping[str, object]], pool: Sequence[Mapping[str, object]]
) -> set:
    """一次算出「候选里哪些 uid 的 `[null]` 算已被相邻槽覆盖」。

    桶按 `_slot_container()` 建在**全量条目**上（`pool`）：前槽常常不是本轮候选 ——
    上一轮并入后重扫会把前槽收成中文 `skipped`，它不在 `candidates` 里，只拿候选建桶
    就永远找不到兄弟、实测那两条永远过不了。

    只对 `_head()` 为 `None` 的候选判，其余（正常有译文的）不必论证。
    """
    buckets: Dict[tuple, List[Mapping[str, object]]] = {}
    for entry in pool:
        container = _slot_container(entry)
        if container is None:
            continue
        buckets.setdefault(container, []).append(entry)

    covered = set()
    for entry in candidates:
        if _head(entry) is not None:
            continue
        container = _slot_container(entry)
        if container is None:
            continue
        if _null_slot_covered(entry, buckets[container]):
            covered.add(str(entry.get("uid")))
    return covered


def check(
    entry: Mapping[str, object], frozen: Mapping[str, str], covered: bool = False
) -> List[dict]:
    """单条判定：返回 `[{"rule", "reason"}]`。

    带 `"warning": True` 的项**不改状态**（`run()` 收进 `soft`）：V3 的 `soft` 档与
    V4 的 `warn` 层（1–2 位数字 / leet / 驼峰 / 乱码串，见 `glossary.check_digits`）。
    空列表 = 通过。**不读文件、不调 `cmdkit`、不调模型、不改入参**（头段）。

    `covered=True`：本条已被同容器相邻槽覆盖，非 face 组也允许 null。
    只有 `run()` 在整组上下文里判过 `_null_slot_covered()` 才传 `True`；三处
    「改写后回跑 `check()`」的内部调用一律用默认 `False`（它们只改写文本，
    不负责重新论证「该不该为空」）。
    """
    face = entries.is_face_entry(entry)
    problems: List[dict] = []
    problems.extend(_v1(entry, face, covered))
    problems.extend(_v2(entry))
    problems.extend(_v3(entry))
    problems.extend(_v4(entry, frozen))
    problems.extend(_v5(entry))
    return problems


# --------------------------------------------------------------------------
# 阶段入口
# --------------------------------------------------------------------------


def _best_rule(rules: Sequence[str]) -> str:
    return sorted(rules, key=lambda rule: RULE_PRIORITY.get(rule, 99))[0]


def _face_groups(
    candidates: Sequence[Mapping[str, object]]
) -> Dict[str, List[Mapping[str, object]]]:
    groups: Dict[str, List[Mapping[str, object]]] = {}
    for entry in candidates:
        if entries.is_face_entry(entry):
            groups.setdefault(str(entry.get("group_id")), []).append(entry)
    return groups


def _slot_of(entry: Mapping[str, object]) -> int:
    """条目的槽序（`slot` 缺失 / 非数字 ⇒ 0）；面组的槽序拼接一律走它，保证确定性。"""
    value = entry.get("slot")
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else 0


def _is_digits_problem(problem: Mapping[str, object]) -> bool:
    """V4 的**数字**子项（`kind == "digits"`）。术语子项没有这个标记，永远不撤。"""
    return problem.get("kind") == "digits"


def _group_digits_pass(members: Sequence[Mapping[str, object]]) -> bool:
    """face 组整面数字守恒 —— 按槽序拼接后比数字序列，**只拦 block 层**。

    88px 断行下，同一个数字被断点拆到相邻两槽是**合法**断行（`This is boss` /
    `number 4`、`on getting all` / `15 plushies!`），逐条比必然误拒。拼接用 `\\n` 作
    分隔符 —— 它不是数字，相邻槽的 `1` + `5` 不会被拼成 `15` 而与原文对不上。

    口径与 `_v4` 同源（`glossary.check_digits` 的 block 层）：组里只剩 warn 级差异
    （短数字 / leet / 驼峰）就不算失败，反正逐条那边也只是告警。
    """
    ordered = sorted(members, key=_slot_of)
    source = "\n".join(str(entry.get("original") or "") for entry in ordered)
    target = "\n".join(_head(entry) or "" for entry in ordered)
    return not any(
        item.get("severity") == "block"
        for item in glossary.check_digits(source, target)
    )


def _suppress_group_digits(
    by_group: Mapping[str, Sequence[Mapping[str, object]]],
    entry_rules: Dict[str, List[dict]],
) -> None:
    """组级数字守恒通过 ⇒ 撤掉组内逐条的**数字**子项（术语子项一个都不动）。

    在 `run()` 的步骤 4b 调用；单独抽出来是为了能直接测「撤什么、不撤什么」，
    不必跑整个阶段。
    """
    for members in by_group.values():
        if not _group_digits_pass(members):
            continue
        for entry in members:
            uid = str(entry.get("uid"))
            kept = [item for item in entry_rules.get(uid, []) if not _is_digits_problem(item)]
            if kept:
                entry_rules[uid] = kept
            else:
                entry_rules.pop(uid, None)


def _face_slot_cell(text: object) -> str:
    """外置清单 / 聚合行里的单槽显示：空原文与未写译文都标出来，不留空白让人猜。"""
    value = str(text or "")
    return value if value.strip() else "（空）"


def _face_reject_rows(
    by_group: Mapping[str, Sequence[Mapping[str, object]]],
    entry_rules: Mapping[str, Sequence[Mapping[str, object]]],
    group_failures: Sequence[Mapping[str, object]],
) -> Tuple[List[dict], List[str]]:
    """face 组的拒收按 `group_id` 聚合成**一条**，附同面各槽原文与译文。

    逐条 reject 行照旧保留（「同一 uid 一条」），这里补的是**组级**那一条：人工不必
    再从 `block_pos` / `slot` 反推几何，直接看到整面的原文 / 译文对照。规则与理由取组内
    优先级最高的那条（有组级失败记录时以它为准 —— 那是整组被判死的直接原因）。

    返回 `(rejects.json 行, 外置清单文本行)`；没有面组拒收时返回两个空列表。
    """
    failed: Dict[str, Tuple[List[Mapping[str, object]], List[Mapping[str, object]]]] = {}
    for group_id, members in by_group.items():
        bad = [entry for entry in members if entry_rules.get(str(entry.get("uid")))]
        if bad:
            failed[str(group_id)] = (list(members), bad)
    if not failed:
        return [], []

    failure_of = {str(item.get("group_id")): item for item in group_failures}
    rows: List[dict] = []
    detail: List[str] = [
        "# 告示牌面拒收集（同面各槽原文 / 译文，槽序 = messages[0..N]）",
        "# 逐槽明细看这里；rejects.json 里同组另有一条聚合行（uid 为 list）。",
        "",
    ]
    for group_id, (members, bad) in failed.items():
        ordered = sorted(members, key=_slot_of)
        rules = [
            str(item["rule"])
            for entry in bad
            for item in entry_rules.get(str(entry.get("uid")), [])
        ]
        failure = failure_of.get(group_id)
        rule = str(failure["rule"]) if failure else _best_rule(rules)
        base = (
            str(failure["reason"])
            if failure
            else next(
                str(item["reason"])
                for entry in bad
                for item in entry_rules.get(str(entry.get("uid")), [])
                if str(item["rule"]) == rule
            )
        )
        slots_original = " / ".join(
            f"{_slot_of(entry)}:{_face_slot_cell(entry.get('original'))}" for entry in ordered
        )
        slots_translation = " / ".join(
            f"{_slot_of(entry)}:{_face_slot_cell(_head(entry))}" for entry in ordered
        )
        rows.append(
            {
                "uid": [str(entry.get("uid")) for entry in ordered],
                "group_id": group_id,
                "original": slots_original,
                "translation": slots_translation,
                "rule": rule,
                "reason": (
                    f"同面 {len(ordered)} 槽聚合拒收：{base}"
                    f"（逐槽明细见 lists/rejects-faces.txt）"
                ),
                "stage": STAGE_NAME,
                "scope": entries.REJECT_SCOPE_GROUP,
            }
        )
        head = ordered[0]
        pos = head.get("block_pos")
        where = f"{head.get('source_file')}"
        if isinstance(pos, (list, tuple)) and len(pos) == 3:
            where += f" @ {tuple(pos)}"
        detail.append(f"[{group_id}] {where}  规则 {rule}")
        for entry in ordered:
            detail.append(
                f"  槽{_slot_of(entry)}  原: {_face_slot_cell(entry.get('original'))}"
                f"    译: {_face_slot_cell(_head(entry))}"
            )
        detail.append(f"  原因: {base}")
        detail.append("")
    return rows, detail


def _write_face_reject_list(out_dir: pathlib.Path, lines: Sequence[str]) -> pathlib.Path:
    """写 `lists/rejects-faces.txt`（与 `lists/audit_allow.txt` 同目录）。

    没有面组拒收时也写一份只有表头的文件 —— 否则上一轮的旧内容会留在这里，读的人
    以为这一轮还有拒收。
    """
    path = pathlib.Path(out_dir) / "lists" / "rejects-faces.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    body = list(lines) or ["# 本轮没有告示牌面拒收", ""]
    path.write_text("\n".join(body) + "\n", encoding="utf-8")
    return path


def _write_idle_pending_list(
    out_dir: pathlib.Path, rows: Sequence[Mapping[str, object]]
) -> pathlib.Path:
    """写 `lists/idle-pending.tsv`：待人工裁决（(c) 档）按**原文**分组。

    逐条列没有可读性（实测 41 条只对应 10 个原文，22 条是同一个 `PooPooPunisher`），
    按原文分组后人工只需做 10 个决定：每个原文要么写 `override:KEEP`（保留），要么
    改译文重放。列：`原文 / 条数 / 载体 / 示例路径`。

    没有待裁决时也写一份只有表头的文件 —— 否则上一轮的旧内容会留着，读的人以为
    这一轮还有待裁决。首行 `# scope:` 标明它与 `lists/decisions.tsv` 的分工。
    """
    buckets: Dict[str, Dict[str, object]] = {}
    for entry in rows:
        original = str(entry.get("original") or "")
        loc = entry.get("loc")
        carrier = str(loc.get("carrier") or "") if isinstance(loc, Mapping) else ""
        bucket = buckets.setdefault(original, {"count": 0, "carriers": set(), "example": ""})
        bucket["count"] = int(bucket["count"]) + 1
        if carrier:
            bucket["carriers"].add(carrier)  # type: ignore[union-attr]
        if not bucket["example"]:
            bucket["example"] = f"{entry.get('source_file')} · {entry.get('field_path')}"
    lines = [
        *entries.scope_header("idle-pending"),
        "# 待人工裁决（(c) 档，`status = idle_pending`）：按原文分组",
        "# 处置：该保留整串（品牌 / 密码 / 人名）⇒ 在 overrides.tsv 写 `text:<原文>\\tKEEP\\t<原文>`"
        "，重跑 scan；否则改译文重放",
        "# 原文\t条数\t载体\t示例路径",
    ]
    for original in sorted(buckets, key=lambda key: (-int(buckets[key]["count"]), key)):
        bucket = buckets[original]
        carriers = ",".join(sorted(bucket["carriers"])) or "-"  # type: ignore[arg-type]
        lines.append(
            f"{original.replace(chr(9), ' ')}\t{bucket['count']}\t{carriers}\t{bucket['example']}"
        )
    path = pathlib.Path(out_dir) / "lists" / "idle-pending.tsv"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


#: 数字差异 warn 层的持久账（`lists/digits-warn.tsv`）。
#:
#: 为什么必须是文件：`soft` 只活在**本轮内存**里，而报告段每轮被替换 —— 只重新判了
#: 2 条的复验轮会把上一轮全量告警冲成「无」，读的人以为这些差异都修好了。
DIGITS_WARN_FILE = "lists/digits-warn.tsv"

#: 上一轮判定留下、本轮**不会重判**的状态。存在任何一个 ⇒ 本轮是子集轮：
#: 这些条目的结论（含告警）要沿用，账只能按 `uid` 增删，不能整份重写。
CARRIED_STATUSES: tuple = (
    "accepted",
    "rejected",
    "capacity_rejected",
    "syntax_bad",
    "idle_pending",
)


def _digits_warn_row(item: Mapping[str, object]) -> dict:
    """一条 warn 行 → 账本行（原文 / 译文压成单行并截到 80 字，够抽查不必全量）。"""
    raw_kinds = item.get("kinds")
    kinds = [str(kind) for kind in raw_kinds if kind] if isinstance(raw_kinds, list) else []
    if not kinds and item.get("kind"):
        kinds = [str(item["kind"])]
    return {
        "uid": str(item.get("uid") or ""),
        "source_file": str(item.get("source_file") or ""),
        "original": str(item.get("original") or "").replace("\n", " ").replace("\t", " ")[:80],
        "translation": str(item.get("translation") or "")
        .replace("\n", " ")
        .replace("\t", " ")[:80],
        "kinds": kinds,
    }


def _read_digits_warn(out_dir: pathlib.Path) -> List[dict]:
    """读回账本（`#` 行与列数不足的行跳过 —— 它同时是给人看的清单）。"""
    path = pathlib.Path(out_dir) / DIGITS_WARN_FILE
    if not path.is_file():
        return []
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    rows: List[dict] = []
    for line in raw.splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 5:
            continue
        rows.append(
            {
                "uid": parts[0],
                "source_file": parts[1],
                "original": parts[2],
                "translation": parts[3],
                "kinds": [kind for kind in parts[4].split(",") if kind],
            }
        )
    return rows


def _write_digits_warn(
    out_dir: pathlib.Path,
    fresh: Sequence[Mapping[str, object]],
    alive: set,
    judged: set,
    full: bool,
) -> int:
    """把本轮 warn 结果并进账本，返回账本行数。

    全量轮（没有任何条目拖着上一轮结论）整份重写；子集轮按 `uid` 增删 —— 这样
    「只复验 2 条」既不会抹掉其余 93 条，也能让改对的那 2 条真的消失。`judged` 是
    本轮真正判过的集合：它在、又不在 `fresh` 里 ⇒ 这条已经没差异，必须撤账。
    条目表里已经没有的 `uid` 一律剔除（重扫换了 `uid`，留着就是查不到的幽灵行）。
    """
    fresh_rows: Dict[str, dict] = {}
    for item in fresh:
        row = _digits_warn_row(item)
        if row["uid"]:
            fresh_rows[row["uid"]] = row
    by_uid: Dict[str, dict] = {}
    if not full:
        for row in _read_digits_warn(out_dir):
            by_uid[row["uid"]] = row
    for uid, row in fresh_rows.items():
        by_uid[uid] = row
    kept = {
        uid: row
        for uid, row in by_uid.items()
        if (not alive or uid in alive) and not (uid in judged and uid not in fresh_rows)
    }
    lines = [
        *entries.scope_header("digits-warn"),
        "# uid\tsource_file\t原文首 80\t译文首 80\tkinds",
        "# 这些条目已按 warn 层放行（会被写回），数字与原文不完全一致，抽查用",
    ]
    for uid in sorted(kept):
        row = kept[uid]
        lines.append(
            "\t".join(
                [
                    uid,
                    row["source_file"],
                    row["original"],
                    row["translation"],
                    ",".join(row["kinds"]),
                ]
            )
        )
    path = pathlib.Path(out_dir) / DIGITS_WARN_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError as exc:
        raise ValidateError(
            f"写数字告警账失败：{DIGITS_WARN_FILE}（{exc.__class__.__name__}）"
        ) from exc
    return len(kept)


def _write_v5_keep_candidates(
    out_dir: pathlib.Path, rows: Sequence[Mapping[str, object]]
) -> Tuple[pathlib.Path, int]:
    """写 `lists/v5-keep-candidates.txt`：V5 判「该翻未翻」但可能是署名 / 代号的原文。

    实测现场：17 条 `text:…KEEP` 逐条手写（`Untide`/`MUI`/`DW47`/`BT - 30`…），其实
    就是「V5 说得翻、作者其实是当名字用」这一档。这里把这一档按原文分组列出来，
    人工确认后**几行粘进 `glossary.tsv`** 即可 —— identity 行优先于 `text:` 行，
    一条覆盖全部同名槽，不必再写 17 行。

    行格式与 `glossary.tsv` 的 identity 行**逐字节同形**（`英文<TAB>英文`，严格两列）：
    `#` 开头的是注释，粘贴时不要带上。命中条数写在上方注释行里，**不能写行尾** ——
    `glossary` 只认两列，第三个 `#` 列会让整张表报「列数不对」。

    **组件字面量不入表**（实测 80 行数据行里 71 行是这种）：整条 `{"text":…}` 的 V5 空转
    是**结构问题**（模型看到的是 JSON 源码，没有可翻的字），不是「该保留的署名」。
    把它们混进这张「建议保留」的表，等于让 89% 的行指向一个错误的处置动作。这里只
    计数、写在表头，让人知道「这一类另有 N 条，别在这张表里找」。

    每轮重写（含空表）：留着上一轮的内容会让人以为这一轮还有候选。
    """
    counts: Dict[str, int] = {}
    component_rows = 0
    for entry in rows:
        if str(entry.get("why") or "") != "V5":
            continue
        original = str(entry.get("original") or "")
        if not original or "\t" in original or "\n" in original:
            # TSV 断列 / 断行：这类原文贴不进术语表 —— 它们去
            # `lists/override-candidates.tsv`（`text:` + 转义，一行写完）。
            continue
        if cmdkit.is_component_literal(original):
            component_rows += 1
            continue
        counts[original] = counts.get(original, 0) + 1
    lines = [
        *entries.scope_header("v5-keep-candidates"),
        "# V5 疑似署名 / 代号（按原文分组）：确认保留就把下面的「数据行」贴进 glossary.tsv",
        "# 数据行是严格两列 `英文<TAB>英文`（identity 行）；以 # 开头的是注释，不要贴",
        "# 含换行 / Tab 的原文在这里装不下，见 lists/override-candidates.tsv",
        "# 每行上方注释写它命中多少个槽 / 载体",
    ]
    if component_rows:
        lines.append(
            f"# 另有 {component_rows} 条是整条组件字面量（`{{` / `[` 开头），**没有**列在这里："
            "它们翻不动是结构问题，不是该保留的署名，贴进术语表只会把漏翻洗成正常"
        )
    for original in sorted(counts, key=lambda key: (-counts[key], key)):
        lines.append(f"# {counts[original]} 条")
        lines.append(f"{original}\t{original}")
    path = pathlib.Path(out_dir) / "lists" / "v5-keep-candidates.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path, len(counts)


#: 需要人工给一个决定的条目状态（**不含** `todo` / `translate_failed`：那两类是「待补翻」，
#: 处置路径唯一，逐条列出来只会把清单淹掉，计数写进表头即可）。
DECISION_STATUSES = ("unsupported", "idle_pending", "rejected")


def _decision_advice(entry: Mapping[str, object]) -> str:
    """`lists/decisions.tsv` 的「建议」列：这条该往哪走（不替人做决定）。"""
    status = str(entry.get("status") or "")
    why = str(entry.get("why") or "")
    original = str(entry.get("original") or "")
    if status == "unsupported":
        # `unsupported` 是终态：`validate._apply_overrides()` 明确不改判它，所以这里
        # **不能**给「写 KEEP」的建议（实测写进 overrides.tsv 只会得到一句「命中已终态」，
        # 闸门 1 照旧卡住）。出口只有补载体 / 解析器后重扫。
        if why.startswith("carrier:"):
            advice = "载体没解析出来：补 registry / 解析器后**重扫**（KEEP 对它不生效）"
        else:
            advice = "命令族未登记：补 registry.COMMAND_FAMILIES 后**重扫**（KEEP 对它不生效）"
    elif status == "idle_pending":
        advice = "V5 疑似署名：改译文重放（translate --only）或整串 KEEP（overrides.tsv）"
    elif status == "rejected":
        advice = "按 rejects.json 的规则改译文；确认是专名就整串 KEEP（overrides.tsv）"
    else:  # pragma: no cover - DECISION_STATUSES 之外不会进这张表
        advice = "按状态处置"
    if status != "unsupported" and any(char in original for char in "\n\r\t"):
        advice += "（原文含换行 / Tab：用 lists/override-candidates.tsv 的 text: 行）"
    return advice


def _write_decisions(
    out_dir: pathlib.Path, payload: Mapping[str, object]
) -> Tuple[pathlib.Path, int]:
    """写 `lists/decisions.tsv`：**所有需要人工给一个决定的条目**，一行一条。

    现场：为了判断 604 条该翻还是该保留，先后读了 `rejects.json` /
    `idle-pending.tsv` / `v5-keep-candidates.txt` / `rejects-v5.txt` / `override-keep.txt`，
    再用六个临时脚本交叉比对 —— 五份清单各记一部分，没有任何一份能直接回答
    「这 604 条分别是什么、该不该翻」。

    本文件就是那个答案：`unsupported` / `idle_pending` / `rejected` 三类逐条列出
    （`todo` / `translate_failed` 属「待补翻」，只写计数），每行带 `建议` 列。
    它**不替代**其余清单：`idle-pending.tsv` 仍按原文分组（一次决定覆盖多条），
    `v5-keep-candidates.txt` 仍给可直接粘贴的两列 identity 行。各份文件首行的
    `# scope:` 说明分工，不再靠文件名猜。

    `original` / `translation` 里的换行、Tab、反斜杠按 `classify.escape_override()`
    写成两字符（与 `overrides.tsv` 同规则），一行一条不断行；多槽条目的译文以
    半角 ` | ` 连接。每轮重写（含空表），不留上一轮内容。
    """
    status_counts: Dict[str, int] = {}
    rows: List[Mapping[str, object]] = []
    for entry in payload.get("entries", []):  # type: ignore[union-attr]
        if not isinstance(entry, Mapping):
            continue
        status = str(entry.get("status") or "")
        status_counts[status] = status_counts.get(status, 0) + 1
        if status in DECISION_STATUSES:
            rows.append(entry)
    rows.sort(
        key=lambda item: (
            DECISION_STATUSES.index(str(item.get("status"))),
            str(item.get("source_file") or ""),
            str(item.get("field_path") or ""),
            str(item.get("uid") or ""),
        )
    )

    why_counts: Dict[str, int] = {}
    for entry in rows:
        key = str(entry.get("why") or "-")
        why_counts[key] = why_counts.get(key, 0) + 1
    pending = {
        status: count
        for status, count in sorted(status_counts.items())
        if status not in ("accepted", "written", "written_noop", "kept", "skipped")
    }

    lines = [
        *entries.scope_header("decisions"),
        "# 列：uid / status / why / source_file / field_path / slot / original / translation / 建议",
        "# 转义：original 与 translation 里的 \\n \\r \\t \\\\ 写成两字符（与 overrides.tsv 同规则）",
        "# 多槽条目的译文以 ` | ` 连接；没有译文写 `-`",
        "# 未到终态合计："
        + (" / ".join(f"{status} {count}" for status, count in pending.items()) or "无"),
        "# 其中 todo / translate_failed 属「待补翻」，不逐条列出（清单见 replay.txt）",
        f"# 本文件列出 {len(rows)} 条；按 why："
        + (" / ".join(f"{why} {count}" for why, count in sorted(why_counts.items())) or "无"),
        "# 处置：待裁决（idle_pending / rejected）确认保留英文 ⇒ 写 overrides.tsv"
        "（含换行 / Tab 的原文用 lists/override-candidates.tsv）；改译文重放 ⇒ translate --only <uid>",
        "# unsupported 两样都不适用（它是终态，KEEP 与重放都不改判）：补载体 / 解析器后重扫",
        "uid\tstatus\twhy\tsource_file\tfield_path\tslot\toriginal\ttranslation\t建议",
    ]
    for entry in rows:
        translation = [
            classify.escape_override(part)
            for part in (entry.get("translation") or [])
            if isinstance(part, str)
        ]
        lines.append(
            "\t".join(
                (
                    str(entry.get("uid") or ""),
                    str(entry.get("status") or ""),
                    str(entry.get("why") or "-"),
                    str(entry.get("source_file") or ""),
                    str(entry.get("field_path") or "-"),
                    str(entry.get("slot") if entry.get("slot") is not None else "-"),
                    classify.escape_override(str(entry.get("original") or "")),
                    " | ".join(translation) or "-",
                    _decision_advice(entry),
                )
            )
        )
    path = pathlib.Path(out_dir) / "lists" / "decisions.tsv"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path, len(rows)


def _write_override_candidates(
    out_dir: pathlib.Path, rows: Sequence[Mapping[str, object]]
) -> Tuple[pathlib.Path, int]:
    """写 `lists/override-candidates.tsv`：术语表装不下的 V5 原文，直接可贴进 overrides.tsv。

    现场：`v5-keep-candidates.txt` 的数据行是 glossary 的严格两列 identity 行，
    含换行 / Tab 的原文根本写不进去（`_write_v5_keep_candidates()` 直接跳过）——
    实测 604 条里 210 条因此只能另写 35 行 `text:` override 才生效，而候选表看起来
    像「已经处理过」。

    这里补上那条出口：`text:<转义原文>\\tKEEP\\t<转义原文>`，与 `overrides.tsv`
    **逐字节同形**，转义走 `classify.escape_override()`（`load_overrides()` 的逆），
    整段追加即生效。仍然只收 `why = V5` 的行（署名 / 代号那一档）：普通拒收该改译文，
    不该被这张表引导成 KEEP。每轮重写（含空表）。
    """
    counts: Dict[str, int] = {}
    for entry in rows:
        if str(entry.get("why") or "") != "V5":
            continue
        original = str(entry.get("original") or "")
        if not original or not any(char in original for char in "\n\r\t"):
            continue
        counts[original] = counts.get(original, 0) + 1
    lines = [
        *entries.scope_header("override-candidates"),
        "# 这些原文含换行 / Tab，写不进 glossary.tsv（严格两列单行）。确认整串保留就把",
        "# 数据行原样追加进 overrides.tsv（`cat lists/override-candidates.tsv >> overrides.tsv`",
        "# 会连注释一起带上 —— 注释行是合法的，`load_overrides()` 会跳过），再重跑 validate。",
        "# 数据行是 `text:<转义原文><TAB>KEEP<TAB><转义原文>`；\\n \\r \\t \\\\ 按两字符写。",
        "# 合法取值只有 `KEEP`（整条不译）与 `SKIP`（这条不译、译文清空）；别写「保留」这类中文。",
        f"# 命中 {sum(counts.values())} 条 · {len(counts)} 种原文",
    ]
    for original in sorted(counts, key=lambda key: (-counts[key], key)):
        escaped = classify.escape_override(original)
        lines.append(
            f"{classify.OVERRIDE_TEXT_PREFIX}{escaped}\tKEEP\t{escaped}"
        )
    path = pathlib.Path(out_dir) / "lists" / "override-candidates.tsv"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path, len(counts)


def _write_codename_candidates(
    out_dir: pathlib.Path, payload: Mapping[str, object]
) -> Tuple[pathlib.Path, int, int]:
    """写 `lists/codename-keep-candidates.txt`：**现成的 `text:` KEEP 行**。

    `is_codename_shape()` 的「含数字 ⇒ 代号」收紧之后，实测 203 条从
    `kept/shape` 翻回「该翻」。其中确有作者有意打码的（`XX COOL GUY XX` 这类整串保留），
    但它们收紧之后仍命中代号判据 ⇒ 不会翻回。真正需要人扫一眼的是「收紧后判该翻、但可能
    真该保留」的那批 —— 本文件就是那份候选。

    选材（三条全部成立）：
    * `status == "kept"` 且 `why == "shape"`（收紧之前的代号档）；
    * `classify.is_codename_shape()` **现在为假**（即收紧后把它翻回了「该翻」）；
    * 原文**不含空格** 或 **≤3 个 token**（长句子不可能是打码串，不必进候选）。

    每行渲染成 `text:<escape_override(原文)>\\tKEEP\\t<escape_override(原文)>` ——
    转义只走 `classify.escape_override()`（唯一实现，`load_overrides()` 的逆），
    可整行贴进 `overrides.tsv`。

    **清单是建议，不是裁决**：不贴就不生效（`overrides.tsv` 仍是唯一入口）。
    返回 `(路径, 翻回总数, 进候选数)` —— 报告要两个数（⑦ 段）。
    """
    flipped: List[Mapping[str, object]] = []
    for entry in payload.get("entries", []):  # type: ignore[union-attr]
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("status") or "") != "kept":
            continue
        if str(entry.get("why") or "") != "shape":
            continue
        if classify.is_codename_shape(str(entry.get("original") or "")):
            continue  # 收紧后仍是代号 ⇒ 没翻回，不必进候选
        flipped.append(entry)

    counts: Dict[str, int] = {}
    for entry in flipped:
        original = str(entry.get("original") or "")
        if not original:
            continue
        if " " in original.strip() and len(original.split()) > 3:
            continue  # 长句子不是打码串
        counts[original] = counts.get(original, 0) + 1

    lines = [
        *entries.scope_header("codename-keep-candidates"),
        "# 代号判据收紧后，下列原文从 `kept/shape` 翻回「该翻」。",
        "# 若确认某条**作者有意打码、该保留英文**，把那行整行追加进 overrides.tsv 再重跑",
        "# validate（`cat lists/codename-keep-candidates.txt >> overrides.tsv` 会连注释",
        "# 一起带上 —— 注释行合法，`load_overrides()` 会跳过）。",
        "# 反向同理：全大写且不含元音的词（`NYC`、`DVR PMC`）会被判代号、整串保留英文；",
        "# 若它们其实是作者起的标题，也照上面的格式改判（判据刻意不认这类，边界见 references/limits.md）。",
        "# 数据行是 `text:<转义原文><TAB>KEEP<TAB><转义原文>`；\\n \\r \\t \\\\ 按两字符写。",
        "# 合法取值只有 `KEEP`（整条不译）与 `SKIP`（这条不译、译文清空）；别写「保留」这类中文。",
        f"# 翻回 {len(flipped)} 条 · 其中 ≤3 token 的 {len(counts)} 种原文进候选"
        f"（共 {sum(counts.values())} 条）",
    ]
    for original in sorted(counts, key=lambda key: (-counts[key], key)):
        escaped = classify.escape_override(original)
        lines.append(f"{classify.OVERRIDE_TEXT_PREFIX}{escaped}\tKEEP\t{escaped}")
    path = pathlib.Path(out_dir) / "lists" / "codename-keep-candidates.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path, len(flipped), len(counts)


def _write_mixed_residue(
    out_dir: pathlib.Path, payload: Mapping[str, object]
) -> Tuple[pathlib.Path, int]:
    """写 `lists/mixed-residue.txt`：**中英混排待裁决**（不阻断交付）。

    现场：`looks_text()` 的 CJK 拦截让「含一个汉字」的串一律判 `skip:nontext`
    ⇒ 「上一轮翻了一半、这轮剩下的英文」（`AIaA 门禁卡`、`第 3 关 · The Factory`）
    既不翻、也不进任何清单。真图 316 条条目 / 22 文件。

    **不改 `looks_text()`**：改了会让它们进 translate 队列，模型可能改写已有中文
    （触碰「不改写既有中文」）。按 2026-12-02 裁决走非阻断清单 —— 状态仍是 `skipped`，写回行为不变。

    每行分开列中文段与拉丁段：人扫一眼就能看出「`AIaA` 是专名、不必动」。
    这份文件**不是待办**：不进 `pending_counts`、不拦 `write`。
    """
    rows = [
        entry
        for entry in payload.get("entries", [])  # type: ignore[union-attr]
        if isinstance(entry, Mapping)
        and str(entry.get("why") or "") == "mixed:latin"
    ]
    rows.sort(
        key=lambda item: (
            str(item.get("source_file") or ""),
            str(item.get("field_path") or ""),
        )
    )
    lines = [
        *entries.scope_header("mixed-residue"),
        "# 这类串含已有中文 + 剩余拉丁字母。工具**不改写**已有中文，所以不翻；",
        "# 列出来只为人看一眼：「AIaA」这类是专名、应当保留；真该译的拉丁段得上游改。",
        "# 若确认某条的拉丁段该译：人工改源文件后重跑 scan（不要让工具去改它）。",
        "# 不阻断交付：本文件不进 pending_counts、不拦 write。",
        "# 列：source_file · field_path · 原文 · 中文段 · 拉丁段",
        f"# 共 {len(rows)} 条",
    ]
    for entry in rows:
        original = str(entry.get("original") or "")
        chinese = "".join(re.findall(r"[\u4e00-\u9fff]+", original))
        latin = ",".join(re.findall(r"[A-Za-z]{2,}", original))
        lines.append(
            f"{entry.get('source_file') or '-'} · {entry.get('field_path') or '-'}"
            f" · 原文={original} · 中文段={chinese} · 拉丁段={latin}"
        )
    path = pathlib.Path(out_dir) / "lists" / "mixed-residue.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path, len(rows)


def _cross_term_failures(
    candidates: Sequence[Mapping[str, object]], frozen: Mapping[str, str]
) -> List[Tuple[str, List[Mapping[str, object]], str]]:
    """步骤 5：同一英文专名出现两种以上中文定译 ⇒ 缺定译的条目拒收。

    「两种以上」的判据：`frozen` 里登记了 `英文 → 定译`，全图里含该专名的条目中，
    一部分译文含定译、另一部分不含 ⇒ 说明同图出现了第二个译名（`Gate` 分别译成
    「大门」「城门」）。只对 `frozen` 登记过的专名判。

    **只拒缺定译的那几条**：`frozen` 已把正确写法钉死，含定译的条目本身就是正确结果，
    连坐只会让它们被重译一遍（实测 36 条连锁拒收，最终译文与被拒时逐字相同 ⇒ 纯损耗）。

    收窄后它与 `term_violations()` 落在同一侧：真正缺定译的条目本来就由 V4 术语子项逐条
    拒收，这一条不再拒掉任何 `term_violations()` 没拒的条目。保留它是第二道防线 ——
    两者口径万一分叉（比如以后放宽术语子项的形状匹配）时仍能出声，且明细里带得出
    「放行了几条」。

    **成员筛选必须带长词优先**：`members` 除 `glossary.mentions()` 还要过
    `glossary.term_required()`。只看「原文含该词」会把「只出现在更长登记词内部」的
    条目也算成一种译法（`Smith & Sons` 译作「史密斯父子」被判缺「史密斯」），
    与 `term_violations()` 的长词优先口径对冲 —— 那正是这种自相矛盾的来源。

    **原样抄回英文的条目不算「第二种定译」。** 实测 `渔网`（译对）与
    同名的 `["",{"text":"Fishing Net","italic":false}]`（模型原样返回、一个字没翻）
    撞在一起，两边一起被拒 —— 而后者根本不是一次翻译选择，它只是没翻。所以先把
    `译文 == 原文` 的成员剔掉再判「两种以上」：它们要么由 V5 另行处理，要么本来就是
    `kept`。剔完不足 2 条 ⇒ 没有「两种译法」可比，直接放行。

    返回 `(专名, 缺定译的成员, 明细串)`；明细串列出每个成员的 `uid` 与各自译文片段，
    写进拒收理由，省得人再去翻 `entries.json` 对照。
    """
    failures: List[Tuple[str, List[Mapping[str, object]], str]] = []
    for english, chinese in frozen.items():
        term = str(english).strip()
        if not chinese or not glossary.mentions(term, term):
            continue  # 不可查的短词由 glossary 的口径统一跳过
        members = [
            entry
            for entry in candidates
            if glossary.mentions(str(entry.get("original") or ""), term)
            # 长词优先：原文里该短词只出现在更长登记词内部时，这一条不该按
            # 短词定译判「第二种译法」—— 否则 `Smith & Sons → 史密斯父子` 会在这里
            # 被判缺「史密斯」，把 `term_violations()` 刚消掉的矛盾重新造出来。
            and glossary.term_required(str(entry.get("original") or ""), term, frozen)
        ]
        # 只把**真的动过手**的条目算作一种译法（原样抄回 == 没翻）。
        # `_head()` 返回 `None`（译文缺失 / 形状不对）同样不是一次翻译选择 ——
        # 那种条目由 V1 / V5 逐条判，混进来只会让明细格式化炸掉。
        attempted = [
            entry
            for entry in members
            if (_head(entry) or "")
            and (_head(entry) or "") != str(entry.get("original") or "")
        ]
        if len(attempted) < 2:
            continue
        hits = [entry for entry in attempted if str(chinese) in (_head(entry) or "")]
        if not hits or len(hits) == len(attempted):
            continue
        offenders = [
            entry for entry in attempted if str(chinese) not in (_head(entry) or "")
        ]
        detail = " / ".join(
            f"uid={entry.get('uid')} 译作 {(_head(entry) or '')[:20]!r}"
            for entry in offenders[:6]
        )
        if len(offenders) > 6:
            detail += f" …（共 {len(offenders)} 条）"
        detail += f"；另有 {len(hits)} 条已含定译，不连坐"
        failures.append((term, offenders, detail))
    return failures


# --------------------------------------------------------------------------
# 归一化重写（不拒收）
# --------------------------------------------------------------------------
#
# 背景：同一串英文专名在全图出现多次时，模型会给出「第 6 关」与「第6关」这类**只差
# 排版**的两种写法，或「死亡数」与「死亡次数」这类真的两种译法。前者不该算不一致
# （拒收等于白花钱重翻），后者必须收敛成一个。
#
# 处置（用户 2026-11-14 裁决）：**重写而不拒收** —— 同 `original` 的多个译文按归一化
# 后分组，组数 ≥2 时以 **uid 最小的那条**为基准，其余条目逐字改成基准译文，状态仍
# `accepted`，`why = consistency:normalized` 留痕（不虚报覆盖）。
#
# 作用域刻意收窄到「专名候选」：单行、首字母大写、≤4 词、无句末标点、不在冻结表里。
# `Set` / `Ready` 这类多义词在不同句子里译法不同是**正确**的，硬统一会译错。

#: 同原文共识回填留下的 `why`（状态仍是 `accepted`，与 `consistency:normalized` 同族）。
#: 语义：这条译文不是模型为它单独给的，而是从同原文的另一条搬来的 ——
#: 留痕以免把「零 API 补齐」读成「模型翻过」。
WHY_ECHO_REPAIRED = "consistency:echo-repaired"

#: 归一化时统一成全角→半角（只影响比较，不改写进存档的字节）。
_HALF_WIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")

#: 专名候选的句末标点集（出现即不是「名字」，不进重写范围）。
_SENTENCE_END = "。！？；：，、.!?;:,…"

#: 专名候选的词数上限（`Death Counter` = 2 词；更长的当句子处理）。
_PROPER_NOUN_MAX_WORDS = 4

#: 高频多义短词：同一个原文在不同语境下译法不同是**正确**的（`Set` = 设置 / 一套，
#: `Ready` = 就绪 / 准备好了）。逐条按语境译才对，硬统一会把它译错，所以整类跳过。
#:
#: 这张表只影响「要不要归一化重写」，**不影响该不该翻**：命中它只意味着「保留模型给的
#: 两种写法」，覆盖率一点不减。
_AMBIGUOUS_WORDS = frozenset(
    {
        "set", "ready", "start", "stop", "go", "run", "play", "open", "close",
        "next", "back", "end", "begin", "left", "right", "up", "down", "on", "off",
        "yes", "no", "ok", "done", "win", "lose", "check", "point", "score", "level",
    }
)


def _norm(text: str) -> str:
    """归一化比较口径：全角数字转半角、**去掉全部空白**。

    「去掉全部空白」是刻意的（比「合并连续空格」更狠）：实测上不一致的两种写法常常只差
    一个空格（`第 6 关` / `第6关`），而中文排版里空格本就不是语义。副作用只会把「差一个
    空格」的两种写法判成同一种 —— 那一侧正是我们想要的（不重写、不拒收）。
    """
    return "".join(text.translate(_HALF_WIDTH_DIGITS).split())


#: 短标签的作用域上限（3b）：字符数与词数。
_LABEL_MAX_CHARS = 24
_LABEL_MAX_WORDS = 3

#: 句末终止符（比 `_SENTENCE_END` 窄：**不含** `:，,、`）—— ` | HP : ` / `[ Result :`
#: 这类 HUD 标签以冒号结尾，那是标签的一部分，不是句子。
_SENTENCE_TERMINAL = "。！？.!?…"


def _is_short_label(original: str) -> bool:
    """「短标签」判据（3b 的作用域）：≤24 字符、≤3 词、不以句末标点结尾。

    为什么不能对**所有**同原文都硬统一：一句话（`the gate is open` / `Ready to go.`）
    在同一个文件里可能同时对白、同时是告示牌，两种译法都成立（既有裁决）。
    而 ` | HP : ` / `[ Stage ` 这种短标签没有语境差异 —— 同一文件里出现两种写法
    只可能是模型在不同批次漂了，玩家看到的就是同一个 HUD 换着叫法。
    """
    text = original.strip()
    if not text or len(text) > _LABEL_MAX_CHARS:
        return False
    if text[-1] in _SENTENCE_TERMINAL:
        return False
    return len(text.split()) <= _LABEL_MAX_WORDS


def _is_proper_noun(original: str) -> bool:
    """专名候选判据（作用于**原文**）：单行、首字母大写、≤4 词、无句末标点、非多义短词。"""
    text = original.strip()
    if not text or "\n" in text or text[0] in _SENTENCE_END:
        return False
    if not text[0].isupper():
        return False
    if text[-1] in _SENTENCE_END:
        return False
    if text.lower() in _AMBIGUOUS_WORDS:
        return False
    return len(text.split()) <= _PROPER_NOUN_MAX_WORDS


# --------------------------------------------------------------------------
# 同原文共识回填（零 API）
# --------------------------------------------------------------------------
#
# 背景（实测）：同一串英文在**不同载体**上落进不同批次 —— 命令里的
# `tellraw … "Horror Noor"` 与实体 `custom_name.text` 上的同一句，模型一批译对、
# 另一批原样抄回。V5 把抄回的那批判成空转，钱白花、还得再跑一轮。
#
# 处置：**同原文的已译条目就是 donor**。把它的译文试写到 echo 条目上，过一遍
# `check()` 没有问题就落 —— 同一原文在 V3 宽度 / V4 术语 / V1 分段上都是同一条判据，
# 能过 donor 的译文（宽度更宽的那侧除外）本来就能过 echo 条目。
#
# 为什么不改提示词：模型「只回一组」是已知行为（`_repair_missing()` 已兜），与本条
# 无关；改提示词要重跑全图冒烟，收益不明。
# 为什么不做「无空格 + 内部大写 ⇒ 保留」的形状规则：专名判据是硬线，`LaToya` / `McChunky`
# 这类人名会被误判成 ID 保成英文。


def _echo_width(entry: Mapping[str, object]) -> str:
    """条目的宽度档（`hints.width`）；缺失按空串 —— 只用于 donor 排序，不参与判定。"""
    hints = entry.get("hints")
    return str((hints or {}).get("width") or "") if isinstance(hints, Mapping) else ""


def _echo_carrier(entry: Mapping[str, object]) -> str:
    """条目的载体名（`loc.carrier`）；只用于 donor 排序。"""
    loc = entry.get("loc")
    return str(loc.get("carrier") or "") if isinstance(loc, Mapping) else ""


# --------------------------------------------------------------------------
#  第 3 层：打字机逐字帧的确定性对齐
# --------------------------------------------------------------------------
#
# 背景：打字机动画把一句英文按「逐字加长」写进 15~20 条
# `line[N]` 条目，每条各成一个 group ⇒ 请求里彼此不可见，模型只能把碎片当完整句译。
# `detect` 的 `hints.context`（第 1 层）与请求体的批级 `note`（第 2 层）是「希望它守规矩」，
# 这里是「不守也一定连贯」：从前缀派生不会引入新语义，只会消除不一致。

#: `.mcfunction` 行身份（`line[59]`）—— 只在这一档上做链识别。
_LINE_PATH_RE = re.compile(r"^line\[(\d+)\]$")


def _line_no_of(entry: Mapping[str, object]) -> int:
    match = _LINE_PATH_RE.match(str(entry.get("field_path") or ""))
    return int(match.group(1)) if match else 1 << 30


def _prefix_chains(rows: Sequence[Mapping[str, object]]) -> List[List[Mapping[str, object]]]:
    """同文件内找「逐字加长」链：后一条原文是前一条的前缀、长度差 ≤3、成员 ≥3。

    按长度升序贪心匹配，成员用过即出队 —— 一条 `Th→Thanks for Playing` 的链只应
    产出**一条**链，而不是它的每个后缀各算一条（实测 15 帧会变 13 条重叠链）。
    """
    unique: Dict[str, Mapping[str, object]] = {}
    for entry in sorted(rows, key=lambda item: (_line_no_of(item), str(item.get("uid")))):
        unique.setdefault(str(entry.get("original")), entry)
    ordered = sorted(
        unique.values(), key=lambda item: (len(str(item.get("original"))), _line_no_of(item))
    )
    chains: List[List[Mapping[str, object]]] = []
    used: set = set()
    for index, seed in enumerate(ordered):
        if index in used:
            continue
        chain = [seed]
        for cursor in range(index + 1, len(ordered)):
            if cursor in used:
                continue
            previous = str(chain[-1].get("original"))
            current = str(ordered[cursor].get("original"))
            if current.startswith(previous) and len(current) - len(previous) <= 3:
                chain.append(ordered[cursor])
                used.add(cursor)
        if len(chain) >= 3:
            chains.append(chain)
    return chains


def _frame_prefix(base: str, index: int, total: int) -> str:
    """按**帧序**取 `base` 的前缀：第 `index` 帧（从 1 数）显示前 `ceil(len(base)*index/total)` 字。

    为什么不是「按原文长度比例」：原文是**一帧一个字母**推进的（18 字符 / 16 帧，1:1），
    所以「帧序」与「原文字符数」在英文里等价。中文没有字母这一级、最小单位是汉字，
    这个等价关系一旦断裂就会失真 —— 汉化后只剩 4 个字时，按原文比例算，
    `Thanks for Pla`（14/18 = 78%）已经 `ceil` 顶到 4 字上限，四帧全给整句，打字机消失。
    按帧序均分与原文字符数无关，只由「第几帧 / 共几帧」决定，任何帧数都成立：

    ===== ============================ ====================================
    帧/字 各帧显示的字数 说明
    ===== ============================ ====================================
    16/4  每字 4 帧 实测形态，均匀推进
    17/3  5 / 6 / 6                    不整除必然不均，差 ≤1 帧，末帧取满
    4/4   1 / 2 / 3 / 4                一帧一字
    4/2   1 / 1 / 2 / 2                每字 2 帧
    3/7   3 / 5 / 7                    帧少于字数，一帧跳多字（信息量所限）
    ===== ============================ ====================================

    末帧（`index >= total`）恒取整句，保证「末帧与整句完全一致」。
    """
    if total <= 0 or index <= 0:
        return base
    if index >= total:
        return base
    return base[: max(1, math.ceil(len(base) * index / total))]


def _align_typewriter_frames(
    candidates: Sequence[dict], frozen: Mapping[str, str]
) -> Tuple[int, List[str]]:
    """把逐字帧的译文对齐到整句译文（**就地改写**，最多只做「取前缀」这一种改写）。

    返回 `(改写条数, 明细行)`。三条硬约束：

    1. 只在「同一文件 + 严格前缀 + ≥3 个不同原文」这一签名下动作，面组一律不碰；
    2. 改写后**必过 `check()`**：任何非 `warning` 问题就退回模型原值 —— 宁可留着不连贯，
       也不能写进一条撑破显示位的译文；
    3. 长度**单调不减**：模型给的若已经比按帧序算出的前缀更短、且确实是 `base` 的前缀，
       就保留（更保守），但绝不接受比前帧更长的倒退；**空串不算「更短」**（它是任何
       字符串的前缀，放行就等于让这一帧永久空着）。
    """
    by_file: Dict[str, List[dict]] = {}
    for entry in candidates:
        if entries.is_face_entry(entry):
            continue
        original = str(entry.get("original") or "")
        if not original or "\n" in original or not _LINE_PATH_RE.match(
            str(entry.get("field_path") or "")
        ):
            continue
        by_file.setdefault(str(entry.get("source_file") or ""), []).append(entry)

    aligned = 0
    details: List[str] = []
    for chain in (c for rows in by_file.values() for c in _prefix_chains(rows)):
        sentence = str(chain[-1].get("original") or "")
        base = _head(chain[-1])
        if not base or not base.strip() or len(sentence) <= 0:
            continue
        # 整句那条（含同原文重复帧）基准就是 `base`；其余按**帧序**取前缀。
        # `chain` 已按长度升序去重，下标就是帧序、`len(chain)` 就是总帧数 —— 不需要
        # 识别「这是哪张图的哪个动画」，帧数是链自身的属性（见 `_frame_prefix`）。
        targets: Dict[str, str] = {sentence: base}
        total = len(chain)
        for index, entry in enumerate(chain[:-1], start=1):
            targets[str(entry.get("original") or "")] = _frame_prefix(base, index, total)
        # 同一原文的所有条目（重复帧）一起改；按行号升序保证单调性的比较顺序。
        members = sorted(
            (item for item in by_file[str(chain[0].get("source_file") or "")]
             if str(item.get("original")) in targets),
            key=lambda item: (_line_no_of(item), str(item.get("uid"))),
        )
        running = 0
        for entry in members:
            original = str(entry.get("original") or "")
            target = targets[original]
            current = _head(entry)
            if current is None:
                # 没有 `translation[0]`（空槽 / 形状问题）：本条不参与对齐，
                # 交给 V1 照旧报出来 —— 这里只做「已有译文之间」的一致性。
                continue
            if _norm(current) == _norm(target):
                running = max(running, len(current))
                continue
            # 模型已给 `base` 的前缀且不比按帧序算出的更长 ⇒ 保留（更保守），但不得倒退。
            # `current` 非空是硬前提：空串满足 `startswith`，放行就等于把这一帧清空。
            chosen = target
            if current and base.startswith(current) and len(current) <= len(target) and len(current) >= running:
                chosen = current
            elif len(target) < running:
                chosen = base[:running]
            if chosen == current:
                running = max(running, len(chosen))
                continue
            if not isinstance(entry.get("translation"), list):
                continue
            entry["translation"] = [chosen]
            if any(not item.get("warning") for item in check(entry, frozen)):
                entry["translation"] = [current]
                continue
            running = max(running, len(chosen))
            aligned += 1
            details.append(f"{original!r} → {chosen!r}（整句 {sentence!r}）")
    return aligned, details


def _align_edge_space(text: str, template: str) -> str:
    """把 `text` 的首尾空白换成 `template` 的。

    首尾空白不属于「译文内容」，而属于这条串在原文里的位置：`[ PVP ` 尾部那个空格是
    与下一片拼接用的，` [店铺名]` 前导空格是缩进。模型（或同原文的 donor）
    给的译文若自带别的空白，写回后**原文形态就变了** —— 第二遍 `write` 按
    `entries.original` 去源文件里定位会找不到，报 `ref_mismatch`。实测 `[ PVP ` 被写成
    ` [ PVP ` 正是这条路。所以一律以原文的首尾空白为准，只搬中间的文字。
    """
    body = text.strip()
    if not body:
        return template  # 纯空白译文没有可搬的内容（调用方已过滤，兜底）
    lead = template[: len(template) - len(template.lstrip())]
    tail = template[len(template.rstrip()) :]
    return f"{lead}{body}{tail}"


def _repair_echoes(
    candidates: Sequence[Mapping[str, object]], frozen: Mapping[str, str]
) -> Tuple[Dict[str, str], List[str]]:
    """把「原样抄回英文」的条目用同原文的既有译文补齐（**就地改写译文**）。

    返回 `(uid → 新译文, 明细行)`；明细供 `messages` 与打标使用。

    处理范围刻意收窄，三条都满足才动手：

    1. 原文非空，且 `translation[0] == original`（echo）；
    2. `classify.idle_shape()` 不判 `IDLE_KEPT` —— (a) 档「本来就该保留」不算失败；
    3. 同原文存在 donor：`head` 非空、`!= original`、且两边都**不是组件字面量**
       （把 `{"text":…}` 整段搬进 `…custom_name.text` 这类纯字符串槽会写坏 NBT）。

    写入前跑一遍 `check(entry, frozen)`：任何非 `warning` 问题就回退成原文 —— 宁可
    留着让 V5 照旧报出来，也不能写进一条撑破显示位的译文。
    """
    donors: Dict[str, List[Mapping[str, object]]] = {}
    for entry in candidates:
        original = str(entry.get("original") or "")
        if not original or cmdkit.is_component_literal(original):
            continue
        head = _head(entry)
        if head is None or not head.strip() or head == original:
            continue
        if cmdkit.is_component_literal(head):
            continue
        donors.setdefault(original, []).append(entry)

    repaired: Dict[str, str] = {}
    details: List[str] = []
    for entry in candidates:
        original = str(entry.get("original") or "")
        if not original or cmdkit.is_component_literal(original):
            continue
        if _head(entry) != original:
            continue
        pool = donors.get(original)
        if not pool:
            continue
        loc = entry.get("loc")
        loc_type = str(loc.get("type") or "") if isinstance(loc, Mapping) else ""
        verdict, _why = classify.idle_shape(
            original, str(entry.get("field_path") or ""), loc_type
        )
        if verdict == classify.IDLE_KEPT:
            continue
        # 优先级：同宽度档 > 同载体 > 更短 > uid 字典序（末位保证结果与输入顺序无关）。
        width = _echo_width(entry)
        carrier = _echo_carrier(entry)
        donor = min(
            pool,
            key=lambda item: (
                _echo_width(item) != width,
                _echo_carrier(item) != carrier,
                len(_head(item) or ""),
                str(item.get("uid")),
            ),
        )
        head = _head(donor)
        if head is None or not isinstance(entry.get("translation"), list):
            continue
        #: donor 的译文可能自带与目标原文不一致的首尾空白 ⇒ 按原文的空白归一，
        # 否则写回后原文形态变了，下一轮 `write` 会 ref_mismatch。
        head = _align_edge_space(head, original)
        entry["translation"] = [head]  # type: ignore[index]
        problems = [item for item in check(entry, frozen) if not item.get("warning")]
        if problems:
            entry["translation"] = [original]  # type: ignore[index]
            continue
        repaired[str(entry.get("uid"))] = head
        details.append(f"{original!r} → {head!r}（uid={entry.get('uid')}）")
    return repaired, details


def _consistency_normalize(
    accepted: Sequence[dict], frozen: Mapping[str, str]
) -> Tuple[int, List[str]]:
    """同原文的多种译法收敛到基准译文（就地改写，状态不变）。

    返回 `(重写条数, 明细行)`；明细供 `messages` 与 `report` 计数。

    两轮，作用域不同：

    * **① 专名档（原口径）**：同一原文全图归并，基准取 `uid` 最小 —— 专名与载体无关。
    * **② 同文件档**：`(source_file, 原文, 宽度档)` 相同的条目归并。
      实测 `tick.mcfunction` 里 ` | HP : ` 被译成「生命」×5 /「生命值」×5、` | Score : `
      被译成「分数」×5 /「得分」×5 —— 同一个 HUD 在不同分支上叫法不同，玩家看得见。
      这一轮**不要求专名**（`_is_proper_noun` 只用于①），但要同文件 + 同宽度档：
      跨文件或跨宽度档的同一串可能本来就该译得不一样（`ON` 在按钮上是「开启」、
      在告示牌上受 88px 限制该写「开」）。

    宽度兜底：基准译文可能比被替换的长，改写后**重跑 V3**，出现硬问题就放弃这一条
    （宁可留两种写法，也不能写进去撑破告示牌 —— 宽度是硬要求）。
    """
    proper: Dict[str, List[dict]] = {}
    same_file: Dict[Tuple[str, str, str], List[dict]] = {}
    for entry in accepted:
        original = str(entry.get("original") or "")
        if not original or "\n" in original or original in frozen:
            continue  # 冻结表里的专名由 V4 术语子项管，不在这里动
        head = _head(entry)
        if head is None or not head.strip() or "\n" in head:
            continue
        if _is_proper_noun(original):
            proper.setdefault(original, []).append(entry)
            continue
        if original.strip().lower() in _AMBIGUOUS_WORDS:
            # 多义短词（`Set` / `Open` / `ON`）在同一个文件里合法地有两种译法：
            # 一个是动词、一个是状态。既有裁决就是「不得硬统一」，这里沿用。
            continue
        if not _is_short_label(original):
            # 句子（`the gate is open` / `Ready to go.`）不进同文件档：语境不同，
            # 两种译法都可能对 —— 与既定边界一致。
            continue
        hints = entry.get("hints")
        width = str((hints or {}).get("width") or "") if isinstance(hints, Mapping) else ""
        width_px = str((hints or {}).get("width_px") or "") if isinstance(hints, Mapping) else ""
        same_file.setdefault(
            (str(entry.get("source_file") or ""), original, f"{width}|{width_px}"), []
        ).append(entry)

    rewritten, details = _merge_translations(
        [(original, members) for original, members in proper.items()],
        frozen,
        base_of=_base_by_uid,
    )
    more, more_details = _merge_translations(
        [(key[1], members) for key, members in same_file.items()],
        frozen,
        base_of=_base_by_frequency,
    )
    return rewritten + more, details + more_details


def _base_by_uid(members: Sequence[Mapping[str, object]]) -> str:
    """专名档基准：`uid` 最小的那条（与既有行为逐字节一致，结果与输入顺序无关）。"""
    ordered = sorted(members, key=lambda item: str(item.get("uid")))
    return _head(ordered[0]) or ""


def _base_by_frequency(members: Sequence[Mapping[str, object]]) -> str:
    """同文件档基准：出现次数最多 → `uid` 最小（两条都是确定性的）。

    次数优先：多数批次的译法通常就是对的；平票时退回与①一致的「`uid` 最小」，
    这样结果与输入顺序无关，也不会因为「谁更短」而选出一条撑破显示位的基准。
    """
    counts: Dict[str, int] = {}
    heads: Dict[str, str] = {}
    first_uid: Dict[str, str] = {}
    for entry in members:
        head = _head(entry)
        if head is None:
            continue
        key = _norm(head)
        counts[key] = counts.get(key, 0) + 1
        heads.setdefault(key, head)
        uid = str(entry.get("uid"))
        first_uid[key] = min(first_uid.get(key, uid), uid)
    if not counts:
        return ""
    best = min(counts, key=lambda key: (-counts[key], first_uid[key]))
    return heads[best]


def _merge_translations(
    buckets: Sequence[Tuple[str, Sequence[dict]]],
    frozen: Mapping[str, str],
    base_of,
) -> Tuple[int, List[str]]:
    """把每个桶里与基准不一致的条目改成基准译文（兜底，过不了就退回）。"""
    rewritten = 0
    details: List[str] = []
    for original, members in buckets:
        if len(members) < 2:
            continue
        base = base_of(members)
        if not base.strip():
            continue
        base_key = _norm(base)
        others = [
            entry
            for entry in sorted(members, key=lambda item: str(item.get("uid")))
            if _norm(_head(entry) or "") != base_key
        ]
        if not others:
            continue
        for entry in others:
            before = _head(entry)
            if not isinstance(entry.get("translation"), list):
                continue
            #: 基准译文的文字来自别的条目，首尾空白仍须对回**本条**的原文形态。
            own = str(entry.get("original") or original)
            entry["translation"] = [_align_edge_space(base, own)]
            if any(not item.get("warning") for item in _v3(entry)):
                if isinstance(before, str):
                    entry["translation"] = [before]  # 撑破显示位 ⇒ 不改
                continue
            entry["why"] = "consistency:normalized"
            rewritten += 1
            details.append(f"{original!r}：{before!r} → {base!r}（uid={entry.get('uid')}）")
    return rewritten, details


def _is_clear_predicate(entry: Mapping[str, object]) -> bool:
    """该条目是不是 `clear` 命令物品谓词里的文本（`original_component` 是整条命令）。"""
    command = str(entry.get("original_component") or "").strip().lstrip("/").strip()
    return command.split(None, 1)[0:1] == ["clear"]


def _clear_predicate_failures(
    candidates: Sequence[Mapping[str, object]],
) -> List[Tuple[List[Mapping[str, object]], str]]:
    """`clear` 谓词的文本必须与物品端同原文同译法，否则只拒 `clear` 侧。

    为什么必须同侧：`clear … glass_bottle[lore=[{"text":"A dusty bottle"}]]` 是**按文本
    匹配**的谓词。物品端（`Items[*].components` / `summon` 的 `equipment`）翻了，谓词
    没翻（或翻成另一个词）⇒ 匹配不上，瓶子不消失、条件链断、关卡卡死。改 `clear` 归
    component 只保证「它有机会被翻」，能不能**翻成同一句**要靠本条判据。

    基准取**非 clear 侧**的多数译文（物品端才是物品真实属性的来源，平票取先出现者）；
    `clear` 侧与基准不一致即拒收 —— 只拒 `clear` 条目，不连坐物品端。

    **已知限制**（不展开）：只能挡「同图出现两种译法」。若物品完全由流水线之外
    生成（战利品表 / 数据包给物），全图没有同原文的物品端条目可比，本判据不触发。
    """
    failures: List[Tuple[List[Mapping[str, object]], str]] = []
    by_original: Dict[str, List[Mapping[str, object]]] = {}
    for entry in candidates:
        original = str(entry.get("original") or "").strip()
        if original:
            by_original.setdefault(original, []).append(entry)
    for original, members in by_original.items():
        if len(members) < 2:
            continue
        clear_side = [entry for entry in members if _is_clear_predicate(entry)]
        item_side = [entry for entry in members if not _is_clear_predicate(entry)]
        if not clear_side or not item_side:
            continue
        counts: Dict[str, int] = {}
        for entry in item_side:
            head = _head(entry)
            if head:
                counts[head] = counts.get(head, 0) + 1
        if not counts:
            continue
        reference = max(counts, key=lambda head: counts[head])  # 平票取先出现者
        wrong = [entry for entry in clear_side if (_head(entry) or "") != reference]
        if not wrong:
            continue
        detail = "；".join(
            f"uid={entry.get('uid')} clear 侧译作 {_head(entry)!r}" for entry in wrong[:4]
        )
        detail += f"；物品端译作 {reference!r}（原文 {original[:30]!r}）"
        failures.append((wrong, detail))
    return failures


#: `--retry-rejected` 要重置的状态集合。
#:
#: `capacity_rejected` 一并重置：它是 `write` 阶段的「译文比原文字节更长、写不下」，
#: 上一轮之所以在 `write` 就被挡住，往往是因为译文被 V3 放宽过一次；重翻（translate）
#: 会有新的译文，两条状态一起退回 `todo` 才是「重来一遍」。这也是重放分态表
#: 里两条同归「起始 `translate`」的原因。
#:
#: 补 `idle_pending`：V5 的 (c) 档「待人工裁决」原先**没有任何命令能清掉**
#: （不在重放集合、也不在本集合）⇒ 实测 12 条永久卡住、永远不达标。
#: 它的处置本来就是「要么判它该翻、要么重翻一遍」，重翻是唯一能自动收敛的选项。
RETRY_REJECTED_STATUSES: tuple = ("rejected", "capacity_rejected", "idle_pending")


def _retry_rejected(payload: dict, out_dir: pathlib.Path, entries_path: pathlib.Path,
                    messages: List[str]) -> dict:
    """把 `rejected` / `capacity_rejected` / `idle_pending` 整组退回 `todo`，
    返回该阶段的 result。

    **重置完就返回，不进入校验**（这是 `--retry-rejected` 的全部工作）：

    * 这些条目重置后是 `todo`（`translation` 已清空），而 `validate` 的候选集合是
      `status == "translated"` —— 现在跑校验只会得到「0 条候选、0 条拒收」，
      一个看似成功、实际什么也没检查的结果，比明确说「请在 translate 之后再跑」
      更容易误导；
    * 重置的真正目的是**重新翻一遍**，所以返回的 `ok=True` 只表示「重置成功」，
      消息里明确写出下一步该跑什么。

    复用 `entries.reset_statuses()`（→ `prepare_replay`）⇒ 与 `--only` 同一套重置逻辑。
    """
    counts = {"entries": 0, "accepted": 0, "rejected": 0, "warnings": 0, "reset": 0}
    try:
        reset = entries.reset_statuses(payload, RETRY_REJECTED_STATUSES)
    except entries.EntriesError as exc:
        raise ValidateError(f"重置拒收条目失败: {exc}") from exc
    counts["reset"] = len(reset["uids"])
    if not reset["uids"]:
        messages.append(
            "没有 " + " / ".join(RETRY_REJECTED_STATUSES) + " 条目可重置（--retry-rejected 为空操作）"
        )
        return {
            "ok": True,
            "out_dir": str(out_dir),
            "counts": counts,
            "messages": messages,
        }
    entries.save(entries_path, payload)
    # 本路径不经过 `run()` 的收尾（那里才写 manifest），所以自己读一次、签完写回：
    # 不改函数签名，也不依赖调用顺序。没有凭据时不写盘（免得把空结论记成新凭据）。
    retry_manifest = entries.read_json_map(out_dir / "manifest.json")
    if _resign_gate_stamp(out_dir, retry_manifest):
        scan.write_manifest(out_dir / "manifest.json", retry_manifest)
        messages.append("已按重置后的 entries.json 重签闸门凭据")
    dropped = entries.drop_rejects(out_dir / "rejects.json", reset["expanded"])
    messages.append(
        f"已重置 {len(reset['uids'])} 条 " + " / ".join(RETRY_REJECTED_STATUSES) + " → todo"
        f"（{reset['groups']} 组，下一步请重跑 translate）"
    )
    if dropped:
        messages.append(f"同时清掉 rejects.json 里属于这些组的旧记录 {dropped} 行")
    return {
        "ok": True,
        "out_dir": str(out_dir),
        "counts": counts,
        "messages": messages,
    }


#: 已经是「定局」的状态：`overrides.tsv` 一般不许给它们翻案。
#:
#: `written` / `written_noop` 已经落盘，改判成 `kept` 通常会让报告说「保留」而磁盘上已是
#: 中文；`kept` / `skipped` / `unsupported` 是本轮或上一轮已定的结论，重复应用没有意义
#: （但也不会出错 —— 这条常量只是省下无谓的改写与提示噪声）。
#:
#: **`accepted` 不在其中**：`accepted` 是「译文已回填、尚未落盘」，人工 KEEP
#: 必须还能拦住它；把它当终态会让 `text:` 行在「已 accepted」的载体上永远不起作用，
#: 而 `check` 第 6 道又要求该行生效 ⇒ 闸门永远不可满足。只有**已落盘**（written）才不许翻案。
#:
#: **落盘不等于必然是中文**：自造词 / 双关条目（`SHMUG` → `SHMUG!`、`The {Viewing}` →
#: `{Viewing}`）落盘后仍是英文，人工裁决「这个就该留英文」时没有出口 —— 见
#: `classify.keep_reopenable()` 这条窄例外（唯一实现，`check` 第 6 道共用同一份）。
#:
#: `check._SETTLED_STATUSES` 是这条判据的只读镜像（check 不 import validate），改一处必须
#: 同步另一处。
_OVERRIDE_TERMINAL = frozenset(
    {"written", "written_noop", "kept", "skipped", "unsupported"}
)


def _apply_overrides(
    payload: dict, out_dir: pathlib.Path, manifest: Mapping[str, object], messages: List[str]
) -> List[str]:
    """把 `overrides.tsv` 的人工决定在 `validate` 入口就地应用（不必重扫整图）。

    返回**本轮被改判的 uid 列表**（调用方据此清掉这些条目在 `rejects.json` 里的旧行 ——
    改了状态却留着「已拒收」的历史，报告会与 `entries.json` 自相矛盾）。

    原先 `overrides.tsv` **只在 `scan._classify_all()` 里读**，代价是「改一行人工决定 =
    重解全部 mca + 重置条目状态 + 重算搬运 + 再跑一轮 `translate`」。实测两次都因此付出
    整轮重扫：一次为 37 行 `text:…KEEP`，一次为补翻被重扫盖掉。

    判据与 scan 侧同源（`classify.override_of()` 是唯一实现）：
    `KEEP ⇒ status=kept`、`SKIP ⇒ status=skipped`，`why = override:<标记>`，
    `translation` 一律清空 —— 与 `scan` 侧 `KEEP` 条的形态保持一致。

    **不动的**：`_OVERRIDE_TERMINAL` 里的状态（见常量注释）。`SKIP` 只是「不翻」，
    不是「删译文」—— 与 scan 侧同义。命中查询排在终态判断**之前**：先认人、
    再决定动不动手，否则「已写过盘的条目」这轮压根不记命中，末尾会把整张表报成
    「N 行没匹配到任何条目」的假告警。

    **唯一的窄例外**：已落盘条目的 `KEEP` —— 条件是现行译文不含中文
    （`classify.keep_reopenable()`）。这类条目落盘后仍是英文（自造词 / 双关），
    「保留英文」与磁盘一致，改判不产生矛盾；译文含中文的照旧不动。
    """
    overrides = classify.load_overrides(out_dir / "overrides.tsv")
    if not overrides:
        return []
    keys = payload.get("stable_keys") or {}
    applied, hit, terminal_hit = 0, set(), set()
    rejudged: List[str] = []
    reopened = 0
    refused_cjk: List[str] = []
    for entry in payload["entries"]:
        uid = str(entry.get("uid"))
        key_str = str(keys.get(uid) or "") or None
        record = classify.override_of(entry, overrides, key_str)
        if record is None:
            continue
        hit.add(id(record))
        status = str(entry.get("status") or "")
        if status in _OVERRIDE_TERMINAL:
            if not classify.keep_reopenable(entry, record):
                # 已定局：这行人工决定此前就生效过（`written` 的更是早已落盘），本轮不改判。
                terminal_hit.add(id(record))
                if record.get("flag") == "KEEP" and status in classify.REOPENABLE_STATUSES:
                    # 走到这里只可能是译文含中文 —— 保留它会与磁盘矛盾，必须点名。
                    refused_cjk.append(uid)
                continue
            reopened += 1
        entry["status"] = "kept" if record["flag"] == "KEEP" else "skipped"
        entry["why"] = f"override:{record['flag']}"
        entry["translation"] = None
        #: 译文清空了，续句并入的凭据也必须撤 —— 留着会让下一次写回把它当「可置空」。
        entry.pop("null_slot", None)
        #: 盘上锚点同理必须撤：`written_value` 是「源里现在是上一版译文」的凭据，而
        #: 改判成 `kept` / `skipped` 意味着这条**不写回**，锚点再留着就只剩害处 ——
        #: 第 4 道按 `original` 造副本时与它语义冲突，报成 `E2` / 「定位失败」，两个
        #: 文案都指不到真因（归档为此连续多轮误判成缓存 / uid 错配）。
        entry.pop("written_value", None)
        applied += 1
        rejudged.append(uid)
    if applied:
        messages.append(
            f"overrides.tsv 本轮生效 {applied} 条（未重扫）：已按人工决定改判"
        )
    if reopened:
        messages.append(
            f"其中 {reopened} 条原为已写回条目：译文不含中文，按人工决定改判保留"
            "（磁盘上仍是英文，报告与文件一致）"
        )
    if refused_cjk:
        messages.append(
            f"overrides.tsv 有 {len(refused_cjk)} 条 KEEP 命中已写回条目，但现行译文含中文："
            "保持原状态（改判会让报告说「保留」而磁盘上是中文）"
        )
    if terminal_hit:
        messages.append(
            f"overrides.tsv 另 {len(terminal_hit)} 行命中已终态条目"
            "（此前已生效，本轮未改判）"
        )
    if len(hit) < len(overrides):
        messages.append(
            f"overrides.tsv 有 {len(overrides) - len(hit)} 行没匹配到任何条目："
            "抄错字 / 原文已变都会这样，明细见 check 第 6 道闸门"
        )
    if check_gate.overrides_hash(out_dir) != str(manifest.get("overrides_hash") or ""):
        messages.append("overrides.tsv 在 check 之后有改动：建议重跑 check 更新闸门戳")
    return rejudged


def _apply_glossary_keep(
    payload: dict, frozen: Mapping[str, str], messages: List[str]
) -> List[str]:
    """术语表 identity 行（`Term⇥Term`）= 人工保留决定，在 `validate` 入口就地改判。

    判据只有 `classify.identity_keep()` 一份：**整串**等于该术语才生效（剥 `§` 码后）。
    改判后 `translation` 清空、`why = glossary:keep`；`status=kept` ⇒ 不计已翻、不进 `write`。
    返回本轮被改判的 uid 列表（与 `_apply_overrides` 同口径，供清理历史拒收）。

    **排在 `_apply_overrides` 之后**：显式写了 `text:` 行的仍按 override 归因，
    否则那些行会在下一句里变成「没匹配到任何条目」的假告警。
    `_OVERRIDE_TERMINAL` 里的状态照旧不动 —— 已 `written` 的条目不许翻案。
    **`_apply_overrides()` 的窄例外（已落盘 + 译文不含中文）不适用于这里**：术语表
    identity 行是批量判据，命中多少条由词表决定；让它替人改判已落盘的条目，等于把
    「这个词保留英文」自动扩散到所有旧载体，而人工并没有逐条看过。
    """
    rejudged: List[str] = []
    for entry in payload["entries"]:
        if str(entry.get("status") or "") in _OVERRIDE_TERMINAL:
            continue
        if classify.identity_keep(str(entry.get("original") or ""), frozen) is None:
            continue
        entry["status"] = "kept"
        entry["why"] = "glossary:keep"
        entry["translation"] = None
        entry.pop("null_slot", None)  # 同上，不留下置空凭据
        rejudged.append(str(entry.get("uid")))
    if rejudged:
        messages.append(
            f"术语表 identity 行命中 {len(rejudged)} 条：已按人工保留改判 kept（why=glossary:keep）"
        )
    return rejudged


def _resign_gate_stamp(out_dir: pathlib.Path, manifest: dict) -> bool:
    """本阶段改过 `entries.json` ⇒ 按**当前**产物重签闸门结论凭据；返回是否签了。

    凭据（`manifest.gate_stamp`）的第一道失效判据是 `entries.json` 的
    `(size, mtime_ns)`。`validate` 会改 `status` / `why`，还会重写归一后的译文 ⇒
    stat 必然变；不重签的话，紧随其后的 `translate` 会把自己人刚写的那一版当成
    「外部改动」，白跑一次全量闸门。实测真图 8 轮 merge 里有 5 轮紧跟 `validate`，
    每轮重建闸门 6.7–9.6 分钟，而闸门结论一条都没变。

    **只在凭据已存在时重签**：凭空调用会把 `gate` 记成空串（`manifest` 里没有
    闸门结论），那份凭据永远不可能被判可复用 —— 等于把「没有凭据」伪装成
    「有凭据但必失效」，比不签更糟。

    **前提**：第 1–7 道的结论只取决于存档内容与三张表（`glossary` / `overrides` /
    `registry`），与本阶段改的状态、译文无关。若将来某道闸门改成依赖译文内容，
    这里的重签就不再安全，必须改为重跑那道闸门。
    """
    if not isinstance(manifest.get("gate_stamp"), Mapping):
        return False
    manifest["gate_stamp"] = check_gate.refresh_gate_stamp(out_dir, manifest)
    return True


def _judge(
    candidates: List[dict],
    frozen: Mapping[str, str],
    covered_slots: set,
) -> tuple:
    """V1–V5 的判定本体：逐条规则 + 组级规则，返回 `(entry_rules, soft, by_group,
    group_failures)`。

    顺序有依赖，不能重排：逐条判据先于组级 V1（组级失败要把逐条子项也挂上），
    组级数字守恒必须在组级 V1 之后抑制（同一数字跨槽断行是合法断行）。
    """
    entry_rules: Dict[str, List[dict]] = {}
    soft: List[dict] = []
    for entry in candidates:
        uid = str(entry.get("uid"))
        for item in check(entry, frozen, covered=uid in covered_slots):
            if item.get("warning"):
                soft.append({**item, "uid": uid, "source_file": entry.get("source_file")})
                continue
            entry_rules.setdefault(uid, []).append(item)

    # 步骤 4：整组 V1（face 换行合计守恒）
    group_failures: List[dict] = []
    by_group = _face_groups(candidates)
    for group_id, members in by_group.items():
        source_total = sum(str(entry.get("original") or "").count("\n") for entry in members)
        target_total = sum((_head(entry) or "").count("\n") for entry in members)
        if source_total == target_total:
            continue
        reason = (
            f"整面换行合计不守恒：原文 {source_total} 个，译文 {target_total} 个"
            f"（{len(members)} 条合计）"
        )
        for entry in members:
            entry_rules.setdefault(str(entry.get("uid")), []).append({"rule": "V1", "reason": reason})
        group_failures.append(
            {
                "group_id": group_id,
                "rule": "V1",
                "reason": reason,
                "entries": list(members),
            }
        )

    # 步骤 4b：face 组数字守恒改**组级** —— 断点可在槽间移动，同一数字被拆到
    # 相邻两槽（`number 4` / `15 plushies!`）是合法断行，逐条判必然误拒。组级通过就撤掉
    # 组内逐条的数字子项；**术语子项照旧逐条守**（`kind` 区分，不误撤）。
    _suppress_group_digits(by_group, entry_rules)

    # 步骤 5：跨条目译名一致性
    for term, members, detail in _cross_term_failures(candidates, frozen):
        reason = (
            f"同一专名 {term!r} 在全图出现两种以上定译（跨条目一致性，rule=V4）：{detail}"
        )
        for entry in members:
            entry_rules.setdefault(str(entry.get("uid")), []).append({"rule": "V4", "reason": reason})

    # 步骤 6：`clear` 谓词必须与物品端同原文同译法，否则只拒 clear 侧
    for members, detail in _clear_predicate_failures(candidates):
        reason = f"`clear` 谓词与物品端同原文两译法，谓词会匹配不上（rule=V4）：{detail}"
        for entry in members:
            entry_rules.setdefault(str(entry.get("uid")), []).append({"rule": "V4", "reason": reason})

    # 步骤 7：逐槽写回的页**不拆页**，所以「一页装不下」只能整页拒收。
    # 判据与 `apply` 写回前的复核是同一个函数（`book.page_capacity()`），不另写一套。
    for members in _book_slot_page_groups(candidates).values():
        ordered = sorted(members, key=_slot_of)
        need, limit = book.page_capacity([_head(entry) or "" for entry in ordered])
        if need <= limit:
            continue
        reason = (
            f"页内交互槽合计折行 {need} 行，超过成书一页 {limit} 行"
            f"（{len(ordered)} 槽；含交互的页不拆页，整页拒收）"
        )
        for entry in members:
            entry_rules.setdefault(str(entry.get("uid")), []).append(
                {"rule": "V3", "reason": reason, "capacity": True}
            )

    return entry_rules, soft, by_group, group_failures


def _book_slot_page_groups(
    candidates: Sequence[Mapping[str, object]],
) -> Dict[tuple, List[dict]]:
    """按「同一本书的同一页」聚合逐槽条目：键是 `(source_file, 页路径)`。

    页路径由 `book.page_of_slot()` 从槽路径截出来（单一实现）；页级条目不算进来 ——
    它们走拆页路径，容量判据完全不同。
    """
    groups: Dict[tuple, List[dict]] = {}
    for entry in candidates:
        if not book.is_book_slot_entry(entry):
            continue
        page_path = book.page_of_slot(str(entry.get("field_path") or ""))
        if page_path is None:
            continue
        key = (str(entry.get("source_file") or ""), page_path)
        groups.setdefault(key, []).append(dict(entry))  # type: ignore[arg-type]
    return groups


def _classify(
    candidates: List[dict],
    entry_rules: Mapping[str, List[dict]],
    covered_slots: set,
) -> tuple:
    """把每条候选落成 `accepted` / `rejected` / `idle_pending` / `capacity_rejected`，
    并产 `rejects.json` 行。

    返回 `(accepted, rejected, idle_pending, capacity, rejects)`；`idle_pending` 是 V5 的
    (c) 档「待人工裁决」、`capacity` 是结构上装不下的容量类拒收 —— 两者都**不是**
    真失败态（不进 `GATING_FAILURES`），所以都不并入 `rejected`。
    """
    accepted: List[dict] = []
    rejected: List[dict] = []
    #: V5 的 (c) 档「待人工裁决」。**不是失败态**（不进 `FIVE_FAILURES`），
    #: 所以不并入 `rejected`、不影响本阶段 `ok`；但照常进 `rejects.json` 留料给人看。
    idle_pending: List[dict] = []
    #: 容量类拒收（`capacity_rejected`）：页内交互槽合计超一页。结构性无解，单列。
    capacity: List[dict] = []
    rejects: List[dict] = []
    for entry in candidates:
        uid = str(entry.get("uid"))
        problems = entry_rules.get(uid, [])
        if not problems:
            if isinstance(entry, dict):
                entry["status"] = "accepted"
                entry["why"] = None
                #: 放行的 `[null]` 必须带上凭据，否则 `write` 侧 schema 自检会把
                # 它判成「非 face 组的 null」整盘拒写。
                if uid in covered_slots and _head(entry) is None:
                    entry["null_slot"] = "sibling"
            accepted.append(entry)
            continue
        rule = _best_rule([item["rule"] for item in problems])
        reason = next(item["reason"] for item in problems if item["rule"] == rule)
        # V5 分两档落状态 —— (b) 该翻未翻 ⇒ `rejected`；(c) 拿不准 ⇒ `idle_pending`。
        tier = next(
            (item.get("tier") for item in problems if item["rule"] == rule), None
        )
        status = "idle_pending" if tier == classify.IDLE_PENDING else "rejected"
        if any(item.get("capacity") for item in problems):
            # 容量类拒收：结构上无解（页内交互槽装不下一页、书页不拆），
            # 所以单列终态 `capacity_rejected`，不计入达标判定。
            status = "capacity_rejected"
        if isinstance(entry, dict):
            entry["status"] = status
            entry["why"] = rule
        if status == "capacity_rejected":
            capacity.append(entry)
        elif status == "idle_pending":
            idle_pending.append(entry)
        else:
            rejected.append(entry)
        rejects.append(
            {
                "uid": [uid],
                "group_id": str(entry.get("group_id")),
                "original": entry.get("original"),
                "translation": entry.get("translation"),
                "rule": rule,
                "reason": reason,
                "stage": STAGE_NAME,
                "scope": entries.REJECT_SCOPE_ENTRY,
                #: 只进 `lists/rejects-history.jsonl`（`write_stage_rejects()` 写
                # `rejects.json` 时把这一键剔掉）。V5 的 (c) 档是「待人工裁决」而不是
                # 「拒收」，全记成 reject 会让读历史的人以为这批原文都被拒了。
                "event": "idle_pending" if status == "idle_pending" else "reject",
            }
        )

    return accepted, rejected, idle_pending, capacity, rejects


def run(
    root: str, work: str = scan.DEFAULT_WORK, retry_rejected: bool = False
) -> dict:
    """执行 `validate`；返回 `{"ok", "out_dir", "counts", "messages"}`。

    `retry_rejected`：只做「把 `rejected` / `capacity_rejected` 退回 `todo`」
    这一件事，然后返回（不进入校验，理由见 `_retry_rejected`）。
    """
    started = time.monotonic()
    messages: List[str] = []
    out_dir = scan.out_dir_for(root, work)
    entries_path = scan.require_entries(out_dir, ValidateError)
    #: 旧产物（schema 1）拒跑 —— 阶段链与 `attempts` 在旧结构里不存在。
    schema_problem = scan.schema_error(scan.read_manifest(out_dir))
    if schema_problem:
        raise ValidateError(schema_problem)
    payload = scan.load_entries(out_dir, ValidateError)

    if retry_rejected:
        return _retry_rejected(payload, out_dir, entries_path, messages)

    glossary_path = out_dir / "glossary.tsv"
    manifest = entries.read_json_map(out_dir / "manifest.json")
    recorded = manifest.get("glossary_hash")
    current = glossary.frozen_hash(glossary_path)
    if recorded is None:
        raise ValidateError(
            "manifest.glossary_hash 缺失：术语表尚未冻结，请先跑 check（第 3 条）"
        )
    if recorded != current:
        # 交接文案：报错必须能直接粘一条命令走下一步。只写「请重跑 check」，
        # 执行者还得自己回去拼 `--work` 与图名 —— 那就是第二次猜。
        raise ValidateError(
            "术语表在 check 之后被改动（第 3 条）："
            f"记录 {str(recorded)[:12]}…，当前 {current[:12]}…。下一步："
            f"{config.self_command('check', '--work', work)}（重新冻结术语表）→ 再跑 validate"
        )
    try:
        frozen = glossary.load_frozen(glossary_path)
    except glossary.GlossaryError as exc:
        raise ValidateError(f"术语表不可用: {exc}") from exc

    #: `overrides.tsv` 在**校验入口**生效 —— 改一行人工决定不必重扫整图。
    # 必须排在 `candidates` 之前：被改判成 kept / skipped 的条目不该再进 V1–V5。
    rejudged_uids = set(_apply_overrides(payload, out_dir, manifest, messages))
    rejudged_uids |= set(_apply_glossary_keep(payload, frozen, messages))

    candidates = [entry for entry in payload["entries"] if entry.get("status") == "translated"]
    #: 有没有条目拖着上一轮结论（本轮不重判）。有 ⇒ 本轮是子集轮，数字告警账只能按
    #: `uid` 增删；没有 ⇒ 全量轮，整份重写。**必须在判定之前取**：判完人人都是
    #: `accepted` / `rejected`，那时再看就永远是「子集轮」。
    carried = any(
        entry.get("status") in CARRIED_STATUSES for entry in payload["entries"]
    )
    # 打字机逐字帧对齐（第 3 层）：必须**先于** `_repair_echoes` 与 `check()` ——
    # 改写后的值要照常过 V1–V5；对不齐的帧留着让 V5 报出来，比写一条断档的动画好。
    aligned, align_details = _align_typewriter_frames(candidates, frozen)
    # 同原文共识回填：必须在 `entry_rules` 构建**之前** —— 否则 V5 仍按「译文==原文」判，
    # 回填等于没做。
    repaired, repair_details = _repair_echoes(candidates, frozen)
    #: 续句并入的结构判据要跟「同容器兄弟」比。必须在 `_repair_echoes()` **之后**
    # 算 —— 回填会改写前槽译文，判据要看最终值；也必须在 `check()` 之前算 —— 结论要
    # 透传进去。桶建在全量条目上，理由见 `_covered_null_slots()` 文档串。
    covered_slots = _covered_null_slots(candidates, payload["entries"])
    entry_rules, soft, by_group, group_failures = _judge(candidates, frozen, covered_slots)
    accepted, rejected, idle_pending, capacity, rejects = _classify(
        candidates, entry_rules, covered_slots
    )
    # face 组的拒收按组聚合成一条，附同面各槽原文与译文（`uid` 为 list[str]，
    #  既有形态）。明细另落 `lists/rejects-faces.txt` —— 人工不必再从 `block_pos` /
    # `slot` 反推几何。**同一组只一条**：组级 V1 失败与逐条 V1/V4 都汇总到这一条里。
    face_rows, face_lines = _face_reject_rows(by_group, entry_rules, group_failures)
    rejects.extend(face_rows)
    _write_face_reject_list(out_dir, face_lines)
    # 待裁决按原文分组外置：41 条常常只是 10 个原文，逐条列没法读。
    _write_idle_pending_list(out_dir, idle_pending)
    # V5 两档（(b) 拒收 + (c) 待裁决）合成一张「疑似署名」候选表：确认保留就是几行
    # identity，不必逐条写 text: 行。
    v5_candidates, v5_groups = _write_v5_keep_candidates(
        out_dir, [*idle_pending, *rejected]
    )
    if v5_groups:
        messages.append(
            f"V5 疑似署名 {v5_groups} 种原文，可直接用身份行裁决"
            f"（见 lists/{v5_candidates.name}）"
        )
    # 术语表装不下的那些（含换行 / Tab）另出一份 `text:` 行 —— 这是它们的专属出口。
    override_candidates, override_groups = _write_override_candidates(
        out_dir, [*idle_pending, *rejected]
    )
    if override_groups:
        messages.append(
            f"另有 {override_groups} 种原文含换行 / Tab（术语表装不下），"
            f"KEEP 行见 lists/{override_candidates.name}"
        )
    # 「该不该翻」的唯一入口：unsupported / idle_pending / rejected 逐条 + 建议列。
    decisions_path, decided = _write_decisions(out_dir, payload)
    if decided:
        messages.append(
            f"待裁决 {decided} 条已汇总（含建议列，见 lists/{decisions_path.name}）"
        )
    # 代号判据收紧后 ⇒ 从 `kept/shape` 翻回的那批里，可能有一批是该保留的。
    # 产现成 `text:` KEEP 行，人扫一眼即可裁决（不自动写进 overrides.tsv）。
    codename_path, codename_flipped, codename_listed = _write_codename_candidates(
        out_dir, payload
    )
    if codename_flipped:
        messages.append(
            f"代号判据收紧后从 kept/shape 翻回 {codename_flipped} 条；"
            f"其中 {codename_listed} 种原文已列 KEEP 候选（见 lists/{codename_path.name}）"
        )
    # 中英混排待裁决（非阻断）：含已有中文 + 剩余拉丁字母。不改写既有中文，只列出来。
    mixed_path, mixed_count = _write_mixed_residue(out_dir, payload)
    if mixed_count:
        messages.append(
            f"中英混排 {mixed_count} 条待裁决（不阻断交付，见 lists/{mixed_path.name}）"
        )

    # 放行条目里「同原文多种译法」收敛到基准译文（改译文、不改状态）。
    # 必须在 `entries.save()` 之前、`accepted` 定稿之后 —— 只碰已放行的条目，绝不改写
    # 被拒收的译文（那属于「补翻」的活，归 translate）。
    #
    # `why` 在这里补、不写进 `_repair_echoes()`：主循环对 `accepted` 有
    # `entry["why"] = None`，写早了会被清掉。只标真正放行的（被组级判据拒收的条目
    # 有自己的 `rule` 当 `why`）。
    if repaired:
        for entry in accepted:
            if str(entry.get("uid")) in repaired:
                entry["why"] = WHY_ECHO_REPAIRED
    normalized, normalize_details = _consistency_normalize(accepted, frozen)

    entries.save(entries_path, payload)
    # 上面这一行一落盘，凭据里的 `entries.json` stat 就过期了 —— 谁写谁负责重签。
    if _resign_gate_stamp(out_dir, manifest):
        messages.append(
            "已按本轮 entries.json 重签闸门凭据（下一轮 translate 可复用第 4 道结论）"
        )

    #: 改判后必须清掉这些条目在 `rejects.json` 里的旧行 —— 否则报告说「有效拒收 N」、
    # `entries.json` 说「kept」，两边自相矛盾。位置**必须在**「0 候选就跳过写 rejects」那段
    # 之外：0 候选轮次（全图已写回后只补了几行 override）恰恰是最常见的形态。
    if rejudged_uids:
        dropped = entries.drop_rejects(out_dir / "rejects.json", rejudged_uids)
        if dropped:
            messages.append(
                f"改判 {len(rejudged_uids)} 条，清掉其历史阶段拒收 {dropped} 行"
            )

    # 统一写入口径 —— 丢 `stage=="validate"` 的旧行再追加本次行，其它阶段的行
    #（`translate` 的 RESP_TRUNCATED / `write` 的容量拒收）原样保留。
    #
    # **本轮一条都没判（`candidates` 为空）时整段跳过**：`write_stage_rejects()` 的语义
    # 是「本次判定的结果替换上次判定」，而 0 条候选意味着「这次没判」而不是「一条都没
    # 拒收」。照旧传空列表会把上一轮 281 条有效拒收整片清空（`report.md` 的
    # 「拒收清单」段同时变成「无」），`rejects_now` 也跟着归零、达标判定凭空少一道门。
    # 实测实证：写回完成后重跑一次 `validate`（0 条 translated）就把 281 条拒收洗掉了。
    if candidates:
        entries.write_stage_rejects(out_dir / "rejects.json", rejects, STAGE_NAME)
        # 数字告警**同样落账**：它只活在 `soft` 里，而报告段每轮被替换 ⇒ 复验轮会把
        # 全量告警冲成「无」（同 0 候选 ≠ 0 拒收）。
        digits_warn_rows = _write_digits_warn(
            out_dir,
            [item for item in soft if item.get("severity") == "warn"],
            {str(entry.get("uid")) for entry in payload["entries"]},
            {str(entry.get("uid")) for entry in candidates},
            full=not carried,
        )
    else:
        messages.append(
            "本轮没有 `translated` 条目 ⇒ 不做重新判定，"
            "沿用上一轮的 `rejects.json` 与报告段（0 条候选 ≠ 0 条拒收）"
        )
        # 0 候选轮不改账本，但报数要按账本算（不是按本轮空集）
        digits_warn_rows = len(_read_digits_warn(out_dir))

    counter = stats_mod.Stats()
    counter.set("validate", "entries", len(candidates))
    counter.set("validate", "accepted", len(accepted))
    counter.set("validate", "rejected", len(rejected))
    # 容量类拒收单独记：`write` 段也写同一个键（那边是「字符串装不下」），
    # 两段互不覆盖 —— 各自的阶段分组里都是「本阶段拒了多少条」。
    if capacity:
        counter.set("validate", "capacity_rejected", len(capacity))
    # `idle_pending` 走 `stats` 的 `todo` 位不合适（它不是「没翻」而是「待裁决」），
    #  的计数键是封闭集合 ⇒ 只落 `rejects.json` 与本阶段 messages，不新增计数键。
    # `digits_warn` 同理：只进 `validate` 段的 `extra`，不进 `COUNT_KEYS`（给报告对账用）。
    # 而且这个数**取账本行数**，不取本轮内存：复验轮只判 2 条，报 2 会让全量告警隐形。
    width_warn = [item for item in soft if item.get("severity") != "warn"]
    # 只替换 `validate` 段，其余段原样保留（`stats.merge()` 是唯一写入口）
    stats_payload = stats_mod.merge(
        out_dir,
        "validate",
        counter.to_dict()["validate"],
        extra={"digits_warn": digits_warn_rows},
        elapsed=time.monotonic() - started,
    )
    # 阶段收尾追加一行快照（`stats.validate.jsonl`）
    stats_mod.snapshot(out_dir, "validate", stats_payload)

    # 同上：没判就不重写报告段（否则「拒收清单 / V3 宽度告警 / 数字差异」三块
    # 会被本轮的空结果覆盖成「无」）。改用 `rejects.json` 的当前内容重建那一段 ——
    # 报告段的口径本来就是「当前有效拒收」，不是「本轮新拒收」。数字差异段改从账本
    # 重建（`_write_report_sections` 内部读文件），复验轮也能保住全量告警。
    if candidates:
        _write_report_sections(out_dir, rejects, soft, len(rejected))
    else:
        current = entries.load_rejects(out_dir / "rejects.json")
        if current:
            still = sum(
                1 for entry in payload["entries"] if entry.get("status") == "rejected"
            )
            _write_report_sections(out_dir, current, [], still)

    # `stage` 由阶段链派生。`validate` 的 `ok=False` 只表示「有拒收」——拒收正是
    # 本阶段的正常产出（写进 `rejects.json` 供人工补表），不代表阶段没跑完，所以照常 push。
    scan.record_stage(manifest, STAGE_VALIDATED, produced=True)
    scan.write_manifest(out_dir / "manifest.json", manifest)

    # 只读诊断面：与 `translate` 同一份清单、同一个口径，每轮重写。
    try:
        status_rows = entries.write_status(out_dir, payload)
    except OSError as exc:
        messages.append(f"诊断清单写入失败（{exc.__class__.__name__}），不影响本轮结果")
    else:
        messages.append(f"诊断清单：{status_rows} 条 → {entries.STATUS_FILE}")

    if rejected:
        # 这一句数的是**条目**，直方图也必须按条目的 `why` 算
        messages.append(f"拒收 {len(rejected)} 条：规则分布 {_why_histogram(rejected)}")
    if rejects:
        # 第二句单独数**行**：`rejects.json` 的行 = 逐条拒收 + 待裁决 + 组级聚合。
        # 两个口径并排放，读的人不会把「11 条」和「62 行」当成矛盾。
        per_entry, pending, grouped = _reject_row_split(rejects)
        messages.append(
            f"rejects.json 共 {len(rejects)} 行"
            f"（逐条拒收 {per_entry} + 待裁决 {pending} + 组级聚合 {grouped}）"
        )
        if per_entry + pending + grouped != len(rejects):
            messages.append(
                f"⚠ rejects.json 口径对不上：逐条 {per_entry} + 待裁决 {pending} + "
                f"组级 {grouped} ≠ 共 {len(rejects)} 行，先查 `scope` 有没有漏标"
            )
    if idle_pending:
        distinct = len({str(entry.get("original") or "") for entry in idle_pending})
        messages.append(
            f"空转待人工裁决 {len(idle_pending)} 条（去重后 {distinct} 个原文，"
            "按原文分组见 lists/idle-pending.tsv；"
            "V5 的 (c) 档，`status = idle_pending`，"
            "不是失败态、不计入本阶段 ok，见 reject 清单的 V5 行）"
        )
    # 第二个请示点：拒收 + 待裁决一旦过阈值，就把「收尾还要多久」摆到人眼前。
    # 此前这一段零建模 —— 真图 146 分钟里 104 分钟花在这里，而预算句只在首翻前响过一次。
    finishing_hint = agentplan.finishing_hint(len(rejected) + len(idle_pending))
    if finishing_hint:
        messages.append(finishing_hint)
    if width_warn:
        messages.append(f"V3 soft 告警 {len(width_warn)} 条（不改状态，见 report.md）")
    if digits_warn_rows:
        messages.append(
            f"数字差异放行 {digits_warn_rows} 条（warn 层，不改状态；账在 "
            f"`{DIGITS_WARN_FILE}`，见 report.md「数字差异（未拒收）」）"
        )
    if repaired:
        messages.append(
            f"同原文共识回填 {len(repaired)} 条（零 API）：译文取自同原文的既译条目"
            f"（`why = {WHY_ECHO_REPAIRED}`，不拒收）；例：{repair_details[0]}"
        )
    if aligned:
        messages.append(
            f"打字机逐字帧对齐 {aligned} 条：按整句译文取前缀（只做取前缀，语义不变）；"
            f"例：{align_details[0]}"
        )
    if normalized:
        messages.append(
            f"归一化重写 {normalized} 条：同一原文的多种译法已统一到 uid 最小的那条"
            f"（`why = consistency:normalized`，不拒收）；例：{normalize_details[0]}"
        )
    if capacity:
        messages.append(
            f"容量拒收 {len(capacity)} 条：页内交互槽合计装不下一页，"
            "该页不拆页 ⇒ 需人工裁剪（`capacity_rejected`，不计入达标判定，"
            "明细见 report.md 书本段）"
        )
    messages.append(
        f"validate：{len(candidates)} 条 → accepted {len(accepted)} / rejected {len(rejected)}"
        + (f" / idle_pending {len(idle_pending)}" if idle_pending else "")
        + (f" / capacity_rejected {len(capacity)}" if capacity else "")
    )
    return {
        "ok": not rejected,
        "out_dir": str(out_dir),
        "counts": {
            "entries": len(candidates),
            "accepted": len(accepted),
            "rejected": len(rejected),
            "idle_pending": len(idle_pending),
            "capacity_rejected": len(capacity),
            "warnings": len(soft),
            "digits_warn": digits_warn_rows,
            "normalized": normalized,
            "repaired": len(repaired),
            "typewriter_aligned": aligned,
        },
        "messages": messages,
    }


def _rule_histogram(rows: Sequence[Mapping[str, object]]) -> Dict[str, int]:
    histogram: Dict[str, int] = {}
    for row in rows:
        rule = str(row.get("rule"))
        histogram[rule] = histogram.get(rule, 0) + 1
    return dict(sorted(histogram.items()))


def _why_histogram(entries: Sequence[Mapping[str, object]]) -> Dict[str, int]:
    """按**条目**的 `why` 计数（与 `_rule_histogram` 分行计数是两个口径）。

    「拒收 11 条」数的是条目，「rejects.json 62 行」数的是行（逐条 + 待裁决 + 面组
    聚合），拿行数去配条目的说法，同一句里就混了两个口径。
    """
    histogram: Dict[str, int] = {}
    for entry in entries:
        why = str(entry.get("why") or "")
        histogram[why] = histogram.get(why, 0) + 1
    return dict(sorted(histogram.items()))


def _reject_row_split(rows: Sequence[Mapping[str, object]]) -> Tuple[int, int, int]:
    """`rejects.json` 的行按来源分账：`(逐条拒收, 待裁决, 组级聚合)`。

    行数 ≠ 条目数（组级聚合一行代表整面所有槽、待裁决不是拒收），报告里两个口径
    必须并排出现才不会让读者以为数字互相矛盾。
    """
    grouped = sum(
        1 for row in rows if str(row.get("scope")) == entries.REJECT_SCOPE_GROUP
    )
    pending = sum(
        1 for row in rows if str(row.get("event") or "") == "idle_pending"
    )
    return len(rows) - grouped - pending, pending, grouped


def _reject_line(row: Mapping[str, object]) -> str:
    """`rejects.json` 一行 → 报告内联行（与 `lists/rejects-<rule>.txt` 的外置行逐字节相同）。

    `uid` 恒为 `list[str]`，单条 / 组级只看 `scope`（不再判类型）。
    """
    uids = [str(item) for item in row.get("uid") or []]
    label = (
        (uids[0] if uids else "")
        if str(row.get("scope")) == entries.REJECT_SCOPE_ENTRY
        else f"{len(uids)} 条"
    )
    original = str(row.get("original") or "").replace("\n", " ")[:24]
    return f"- `{label}` {original!r} — {row.get('reason')}"


def _write_report_sections(
    out_dir: pathlib.Path,
    rejects: Sequence[Mapping[str, object]],
    soft: Sequence[Mapping[str, object]],
    rejected_count: int = 0,
) -> None:
    """`report.md` 只追加 / 替换三段：拒收清单、V3 宽度告警、数字差异（未拒收）。

    数字差异单独一段：它们 `status = accepted`、会被写回，只是译文里的数字
    与原文不完全一致 —— 混在「V3 宽度告警」里会让人以为都是排版问题。
    这一段的正文取**账本**（`lists/digits-warn.tsv`）而不是本轮 `soft`：子集轮的
    `soft` 只含刚判的那几条，拿它重建会把全量告警冲成「无」。
    """
    report_path = out_dir / "report.md"
    digits_warn = _read_digits_warn(out_dir)
    width_warn = [item for item in soft if item.get("severity") != "warn"]

    body: List[str] = []
    if not rejects:
        body.append("无")
    else:
        #: 同页出现「当前 396」与「累积 1287」时必须说明口径，否则读的人第一反应
        # 是数字对不上。累积历史在 `lists/rejects-history.jsonl`（`rejects.json` 每次
        # 按阶段替换，只反映**当前**有效拒收）。
        body.append(
            f"当前 rejected {rejected_count} 条 ｜ 累积历史见 "
            f"`{entries.REJECTS_HISTORY}`（含已被后续轮次修好的条目）"
        )
        histogram = _rule_histogram(rejects)
        for rule in sorted(histogram):
            body.append("")
            body.append(f"**{rule}**（{histogram[rule]}）")
            body.append("")
            # 走 `report._section_body` 的统一外置通路：单条规则超过 `INLINE_LIMIT`
            # （200）就把余下的写 `lists/rejects-<rule>.txt` 并在段尾留指引行。
            # 原先这里直接 `for row in rejects: body.append(...)`，实测 281 条拒收
            # 让 V4 一块内联 215 条 —— `report.report_budget()` 会报「有明细块超过上限
            # 且未外置」，那是**绕过外置通路**的唯一违规形态，不是误报。
            body.extend(
                report._section_body(  # noqa: SLF001 - 外置通路只有一份，见 report 注释
                    [row for row in rejects if str(row.get("rule")) == rule],
                    out_dir,
                    f"rejects-{rule.lower()}",
                    render=_reject_line,
                )
            )
        per_entry, pending, grouped = _reject_row_split(rejects)
        body.append("")
        body.append(
            f"当前仍拒 {rejected_count} 条 / 本轮写入 {len(rejects)} 行"
            f"（逐条 {per_entry} + 待裁决 {pending} + 组级聚合 {grouped}）"
        )
    report.merge_section(report_path, "拒收清单", body)

    warn: List[str] = []
    if not width_warn:
        warn.append("无")
    else:
        for item in width_warn:
            warn.append(
                f"- `{item.get('uid')}` {item.get('reason')}（{item.get('source_file')}）"
            )
    report.merge_section(report_path, "V3 宽度告警", warn)

    report.merge_section(
        report_path, "数字差异（未拒收）", report.digits_warn_body(digits_warn)
    )
