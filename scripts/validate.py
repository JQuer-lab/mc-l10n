"""`validate` 阶段：6.4 的 V1–V4 逐条判定 + 阶段入口的整组 / 跨条目扫描。

职责边界（6.4 头段 MUST）：

* `check()` 是**纯函数**：不读文件、不调 `cmdkit`、不调模型、不改 `entry` / `frozen`；
  只返回问题列表，空列表 = 通过。
* `run()` 负责阶段入口的三件事：`glossary_hash` 与冻结表一致性、整组（`face` 换行
  合计守恒）、跨条目（同一专名两种以上定译），然后落状态与 `rejects.json`。
* `validate` **只判不改**：不折行、不改段数、不修正译文（自动折行属 6.5 写回侧）。
* 组级 / 跨条目失败按 E4 整组拒收：同组条目在 `write` 侧一律不写。

`rule` 优先级（同一 `uid` 多条规则合并成一条时取最高）：`V1 > V2 > V3 > V4`。

自测：`python scripts/validate.py`，全过打印 `PASS validate (n cases)` 并以 0 退出。
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import apply
import book
import classify
import cmdkit
import classify
import entries
import glossary
import layout
import report
import scan
import stats as stats_mod

#: 4.6 `manifest.stage` 的校验完成值。
STAGE_VALIDATED = "validated"
#: `rejects.json` 行里的阶段名（D29：各阶段只替换自己阶段的旧行）。
STAGE_NAME = "validate"

#: 6.4 四条规则的优先级（数字小 = 优先）。T02 追加 V5（空转），**低于** V4 ——
#: 术语/数字都对了但根本没有翻（译文==原文）才是最后一档问题。
RULE_PRIORITY: Dict[str, int] = {"V1": 0, "V2": 1, "V3": 2, "V4": 3, "V5": 4}

#: `__MC_KEEP_n__` 残留（V2）。
_PLACEHOLDER_LEFT = layout._PLACEHOLDER  # noqa: SLF001 - 6.4 V2 与排版共用同一条正则


class ValidateError(Exception):
    """阶段前置条件不满足（术语表未冻结 / 已改动 / 产物缺失）⇒ CLI 退出码 2。"""


# --------------------------------------------------------------------------
# 6.4 V1–V4（纯函数）
# --------------------------------------------------------------------------


def _loc_type(entry: Mapping[str, object]) -> str:
    loc = entry.get("loc")
    if isinstance(loc, Mapping) and loc.get("type"):
        return str(loc["type"])
    return "null"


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


def _v1(entry: Mapping[str, object], face: bool) -> List[dict]:
    """V1 分段完整性 + 空串 + 单条换行守恒（含 D11 三条 `face` 例外）。"""
    original = str(entry.get("original") or "")
    parts = entry.get("parts")
    translation = entry.get("translation")
    problems: List[dict] = []

    if not isinstance(parts, list) or len(parts) != 1:
        problems.append({"rule": "V1", "reason": "parts 长度必须恒为 1（D4 逐行建模）"})
        return problems
    if not isinstance(translation, list) or len(translation) != 1:
        problems.append(
            {"rule": "V1", "reason": "translation 必须是长度 1 的数组（len == len(parts)）"}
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
            if not face:
                problems.append(
                    {"rule": "V1", "reason": "原文非空段的 translation[0] 为 null，仅 face 组可刻意清空"}
                )
        elif head == "":
            problems.append({"rule": "V1", "reason": "原文非空段对应译文不得为空串"})
    else:
        # 原文空段：D11 ① 允许 face 组给非空译文（把文本分布到空槽）
        if head is not None and head != "" and not face:
            problems.append(
                {"rule": "V1", "reason": "原文为空段却给出非空译文，仅 face 组可写空槽"}
            )

    if head is not None and head.count("\n") != original.count("\n"):
        problems.append(
            {
                "rule": "V1",
                "reason": f"换行不守恒：原文 {original.count(chr(10))} 个，译文 {head.count(chr(10))} 个",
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
    """宽度判据的入参：整条组件字面量只量内层文本（I-03，与 `translate._measured_text` 同口径）。

    量 JSON 源码（`{"text":"…","italic":false}`）会把引号、键名、`false` 都算成像素，
    `name` / `title` 档因此得到假超宽。定位不到内层（多 text 节点 / SNBT 裸串）就按原串量，
    与旧行为一致。
    """
    inner = cmdkit.component_inner_text(head)
    return inner if inner is not None else head


def _v3(entry: Mapping[str, object]) -> List[dict]:
    """V3 排版：按 `hints.width` 查 A.5；`hard` 拒收、`soft` 只告警；`book` 判折行行数。"""
    head = _head(entry)
    if head is None:
        return []
    hints = entry.get("hints")
    kind = str((hints or {}).get("width") or "none") if isinstance(hints, Mapping) else "none"
    if kind == "none":
        return []  # 聊天栏无宽度约束
    if kind not in layout.LIMITS:
        return []  # 未知档位不臆判

    # P1-C：`text_display` 的像素行宽是**逐实例**的（`hints.width_px` = `line_width`），
    # 没有该字段时用档位默认值。取数字只经 `layout.limit_of()`（I8）。
    width_px = hints.get("width_px") if isinstance(hints, Mapping) else None
    limit, lines, enforce = layout.limit_of(
        kind, width_px if isinstance(width_px, int) else None
    )
    if layout.checks_wrapped_lines(kind):
        # D40（原 D35 第二步已改口径）：`book` **不再**因「折行超过 14 行」拒收 ——
        # 超一页的译文由 `apply` 拆成「原页 + 紧接其后的溢出页」，所以 14 行不是上限
        # 而是**分页单位**。唯一还该拒收的是「拆出来超过成书 100 页上限」（客户端
        # `WrittenBookContent` 的 `pages` codec 上限），那种书写出来整本读不出。
        #
        # 这条判据与 `translate._width_issue()` 同一个来源（`book.exceeds_capacity`），
        # 避免「自检说超宽、终判说过得去」这种两边不一致。
        if cmdkit.is_component_literal(head):
            # D35 补漏：`pages` 的元素是 `Filterable<Component>`，组件字面量页的真实宽度
            # 要解析组件后才算得出，按 JSON 源码折行只会得到假溢出（真图 5025fb5f… 即此
            # 类）⇒ 跳过行数判据。守卫只此一份（`cmdkit.is_component_literal`，I8）。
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
    """V4 术语 + 数字守恒（判定本体在 `glossary`，此处只搬运，I8）。"""
    head = _head(entry)
    if head is None:
        return []
    original = str(entry.get("original") or "")
    problems = [
        {"rule": "V4", "reason": reason}
        for reason in glossary.term_violations(original, head, frozen)
    ]
    if not glossary.digits_preserved(original, head):
        # I-03e：非英文源（西里尔 / 希腊 / 假名 / 谚文）的数字多会被**形态改写**
        # （`Успей до 1400!` → 「在 14:00 之前赶到！」），逐位相等的判据必然误拒。
        # 只对这类条目退到「个数不得减少」，原文是英文的一律仍按原判据。
        if not (
            classify.is_non_english_source(original)
            and glossary.digits_not_reduced(original, head)
        ):
            problems.append(
                {
                    "rule": "V4",
                    "reason": "数字不守恒：原文的阿拉伯数字未按序等量出现在译文",
                    # I-02：face 组的数字守恒改**组级**判定（断点可以在槽间移动），组内逐条
                    # 判出的数字子项会被 `_group_digits_pass()` 撤掉 —— 用 `kind` 精确区分
                    # 「数字子项」与「术语子项」（只有前者可撤，术语必须逐条守）。
                    "kind": "digits",
                }
            )
    return problems


def _v5(entry: Mapping[str, object]) -> List[dict]:
    """T02（issue 13）：空转 —— `translation[0] == original` 且 `idle_shape` 判 (b)/(c)。

    为什么需要这一条：`V1`–`V4` 全都只看「译文自身合不合法」，一条原样抄回来的英文
    在 V1–V4 下**全部通过**（长度不变、占位符干净、宽度够、术语和数字都「守恒」）。
    真图 2,717 条空转就是这么被计成「已翻」的。

    为什么只判 (b)/(c)：`idle_shape` 的 (a) 档是**合法保留**（内部 ID / `LastOutput` /
    符号 / 品牌缩写）—— 那些条目在 `classify` 阶段就已经是 `kept`，根本到不了本阶段；
    万一到了（老产物、人工改状态），此处也**不得**报 V5，否则会误杀 800 条引号 ID 与
    129 条驼峰（R7/R8）。判据只有 `classify.idle_shape()` 一份（I8）。

    返回的 problem 上带 `tier`：`reject`（(b) 该翻未翻 ⇒ `rejected`）/ `idle_pending`
    （(c) 拿不准 ⇒ 待人工裁决）。`tier` 只在本模块内部流转，不写进 `rejects.json`（4.7 schema）。
    """
    original = str(entry.get("original") or "")
    head = _head(entry)
    if not original or head is None or head != original:
        return []
    loc = entry.get("loc")
    loc_type = str(loc.get("type") or "") if isinstance(loc, Mapping) else ""
    verdict, _why = classify.idle_shape(original, str(entry.get("field_path") or ""), loc_type)
    if verdict == classify.IDLE_KEPT:
        return []
    return [
        {
            "rule": "V5",
            "reason": "译文与原文逐字相同（空转）",
            "tier": verdict,
        }
    ]


def check(entry: Mapping[str, object], frozen: Mapping[str, str]) -> List[dict]:
    """单条判定：返回 `[{"rule", "reason"}]`（V3 soft 额外带 `"warning": True`）。

    空列表 = 通过。**不读文件、不调 `cmdkit`、不调模型、不改入参**（6.4 头段）。
    """
    face = entries.is_face_entry(entry)
    problems: List[dict] = []
    problems.extend(_v1(entry, face))
    problems.extend(_v2(entry))
    problems.extend(_v3(entry))
    problems.extend(_v4(entry, frozen))
    problems.extend(_v5(entry))
    return problems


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
    """I-02：face 组整面数字守恒 —— 按槽序拼接后比数字序列。

    88px 断行下，同一个数字被断点拆到相邻两槽是**合法**断行（`This is boss` /
    `number 4`、`on getting all` / `15 plushies!`），逐条比必然误拒。拼接用 `\\n` 作
    分隔符 —— 它不是数字，相邻槽的 `1` + `5` 不会被拼成 `15` 而与原文对不上。
    """
    ordered = sorted(members, key=_slot_of)
    source = "\n".join(str(entry.get("original") or "") for entry in ordered)
    target = "\n".join(_head(entry) or "" for entry in ordered)
    return glossary.digits_preserved(source, target)


def _suppress_group_digits(
    by_group: Mapping[str, Sequence[Mapping[str, object]]],
    entry_rules: Dict[str, List[dict]],
) -> None:
    """I-02：组级数字守恒通过 ⇒ 撤掉组内逐条的**数字**子项（术语子项一个都不动）。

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
    """I-02 / P-1：face 组的拒收按 `group_id` 聚合成**一条**，附同面各槽原文与译文。

    逐条 reject 行照旧保留（4.7「同一 uid 一条」），这里补的是**组级**那一条：人工不必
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


def _cross_term_failures(
    candidates: Sequence[Mapping[str, object]], frozen: Mapping[str, str]
) -> List[Tuple[str, List[Mapping[str, object]], str]]:
    """6.4 步骤 5：同一英文专名出现两种以上中文定译 ⇒ 涉及的条目全部拒收。

    「两种以上」的判据：`frozen` 里登记了 `英文 → 定译`，全图里含该专名的条目中，
    一部分译文含定译、另一部分不含 ⇒ 说明同图出现了第二个译名（不含定译的那些
    已由 V4 术语子项单独判；此处按跨条目一致性把**整批**一起拒收，`Gate` 分别译成
    「大门」「城门」两条都进拒收清单）。只对 `frozen` 登记过的专名判。

    **I-15 / I-05：原样抄回英文的条目不算「第二种定译」。** 真图 `渔网`（译对）与
    同名的 `["",{"text":"Fishing Net","italic":false}]`（模型原样返回、一个字没翻）
    撞在一起，两边一起被拒 —— 而后者根本不是一次翻译选择，它只是没翻。所以先把
    `译文 == 原文` 的成员剔掉再判「两种以上」：它们要么由 V5 另行处理，要么本来就是
    `kept`。剔完不足 2 条 ⇒ 没有「两种译法」可比，直接放行。

    返回 `(专名, 参与判定的成员, 明细串)`；明细串列出每个成员的 `uid` 与各自译文片段，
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
        ]
        # I-15：只把**真的动过手**的条目算作一种译法（原样抄回 == 没翻）
        attempted = [
            entry
            for entry in members
            if (_head(entry) or "") != str(entry.get("original") or "")
        ]
        if len(attempted) < 2:
            continue
        hits = [entry for entry in attempted if str(chinese) in (_head(entry) or "")]
        if 0 < len(hits) < len(attempted):
            detail = " / ".join(
                f"uid={entry.get('uid')} 译作 {_head(entry)[:20]!r}"  # type: ignore[index]
                for entry in attempted[:6]
            )
            if len(attempted) > 6:
                detail += f" …（共 {len(attempted)} 条）"
            failures.append((term, attempted, detail))
    return failures


# --------------------------------------------------------------------------
# I-06 归一化重写（不拒收）
# --------------------------------------------------------------------------
#
# 背景：同一串英文专名在全图出现多次时，模型会给出「第 6 关」与「第6关」这类**只差
# 排版**的两种写法，或「死亡数」与「死亡次数」这类真的两种译法。前者不该算不一致
# （拒收等于白花钱重翻），后者必须收敛成一个。
#
# 处置（用户 2026-11-14 裁决）：**重写而不拒收** —— 同 `original` 的多个译文按归一化
# 后分组，组数 ≥2 时以 **uid 最小的那条**为基准，其余条目逐字改成基准译文，状态仍
# `accepted`，`why = consistency:normalized` 留痕（R38：不虚报覆盖）。
#
# 作用域刻意收窄到「专名候选」：单行、首字母大写、≤4 词、无句末标点、不在冻结表里。
# `Set` / `Ready` 这类多义词在不同句子里译法不同是**正确**的，硬统一会译错。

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
#: 两种写法」，覆盖率一点不减（R1 / R34）。
_AMBIGUOUS_WORDS = frozenset(
    {
        "set", "ready", "start", "stop", "go", "run", "play", "open", "close",
        "next", "back", "end", "begin", "left", "right", "up", "down", "on", "off",
        "yes", "no", "ok", "done", "win", "lose", "check", "point", "score", "level",
    }
)


def _norm(text: str) -> str:
    """归一化比较口径：全角数字转半角、**去掉全部空白**。

    「去掉全部空白」是刻意的（比「合并连续空格」更狠）：真图上不一致的两种写法常常只差
    一个空格（`第 6 关` / `第6关`），而中文排版里空格本就不是语义。副作用只会把「差一个
    空格」的两种写法判成同一种 —— 那一侧正是我们想要的（不重写、不拒收）。
    """
    return "".join(text.translate(_HALF_WIDTH_DIGITS).split())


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


def _consistency_normalize(
    accepted: Sequence[dict], frozen: Mapping[str, str]
) -> Tuple[int, List[str]]:
    """I-06：同原文的多种译法收敛到基准译文（就地改写，状态不变）。

    返回 `(重写条数, 明细行)`；明细供 `messages` 与 `report` 计数。

    宽度兜底：基准译文可能比被替换的长，改写后**重跑 V3**，出现硬问题就放弃这一条
    （宁可留两种写法，也不能写进去撑破告示牌 —— R11 / R19 是硬要求）。
    """
    buckets: Dict[str, List[dict]] = {}
    for entry in accepted:
        original = str(entry.get("original") or "")
        if not original or original in frozen:
            continue  # 冻结表里的专名由 V4 术语子项管，不在这里动
        if not _is_proper_noun(original):
            continue
        head = _head(entry)
        if head is None or not head.strip() or "\n" in head:
            continue
        buckets.setdefault(original, []).append(entry)

    rewritten = 0
    details: List[str] = []
    for original, members in buckets.items():
        if len(members) < 2:
            continue
        ordered = sorted(members, key=lambda item: str(item.get("uid")))
        base = _head(ordered[0]) or ""
        base_key = _norm(base)
        others = [
            entry for entry in ordered[1:] if _norm(_head(entry) or "") != base_key
        ]
        if not others:
            continue
        for entry in others:
            before = _head(entry)
            if not isinstance(entry.get("translation"), list):
                continue
            entry["translation"] = [base]
            if any(not item.get("warning") for item in _v3(entry)):
                if isinstance(before, str):
                    entry["translation"] = [before]  # 撑破显示位 ⇒ 不改（R11 / R19）
                continue
            entry["why"] = "consistency:normalized"
            rewritten += 1
            details.append(f"{original!r}：{before!r} → {base!r}（uid={entry.get('uid')}）")
    return rewritten, details


def _is_clear_predicate(entry: Mapping[str, object]) -> bool:
    """I-01：该条目是不是 `clear` 命令物品谓词里的文本（`original_component` 是整条命令）。"""
    command = str(entry.get("original_component") or "").strip().lstrip("/").strip()
    return command.split(None, 1)[0:1] == ["clear"]


def _clear_predicate_failures(
    candidates: Sequence[Mapping[str, object]],
) -> List[Tuple[List[Mapping[str, object]], str]]:
    """I-01（P0）：`clear` 谓词的文本必须与物品端同原文同译法，否则只拒 `clear` 侧。

    为什么必须同侧：`clear … glass_bottle[lore=[{"text":"A dusty bottle"}]]` 是**按文本
    匹配**的谓词。物品端（`Items[*].components` / `summon` 的 `equipment`）翻了，谓词
    没翻（或翻成另一个词）⇒ 匹配不上，瓶子不消失、条件链断、关卡卡死。改 `clear` 归
    component 只保证「它有机会被翻」，能不能**翻成同一句**要靠本条判据。

    基准取**非 clear 侧**的多数译文（物品端才是物品真实属性的来源，平票取先出现者）；
    `clear` 侧与基准不一致即拒收 —— 只拒 `clear` 条目，不连坐物品端。

    **已知限制**（R54，不展开）：只能挡「同图出现两种译法」。若物品完全由流水线之外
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


#: P2-2 `--retry-rejected` 要重置的状态集合。
#:
#: `capacity_rejected` 一并重置：它是 `write` 阶段的「译文比原文字节更长、写不下」，
#: 上一轮之所以在 `write` 就被挡住，往往是因为译文被 V3 放宽过一次；重翻（translate）
#: 会有新的译文，两条状态一起退回 `todo` 才是「重来一遍」。这也是 3.6 的重放分态表
#: 里两条同归「起始 `translate`」的原因。
#:
#: I-09 补 `idle_pending`：V5 的 (c) 档「待人工裁决」原先**没有任何命令能清掉**
#: （不在重放集合、也不在本集合）⇒ 真图 12 条永久卡住、R35 永远不达标。
#: 它的处置本来就是「要么判它该翻、要么重翻一遍」，重翻是唯一能自动收敛的选项。
RETRY_REJECTED_STATUSES: tuple = ("rejected", "capacity_rejected", "idle_pending")


def _retry_rejected(payload: dict, out_dir: pathlib.Path, entries_path: pathlib.Path,
                    messages: List[str]) -> dict:
    """P2-2：把 `rejected` / `capacity_rejected` / `idle_pending` 整组退回 `todo`，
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


def run(
    root: str, work: str = scan.DEFAULT_WORK, retry_rejected: bool = False
) -> dict:
    """执行 `validate`；返回 `{"ok", "out_dir", "counts", "messages"}`。

    `retry_rejected`（P2-2）：只做「把 `rejected` / `capacity_rejected` 退回 `todo`」
    这一件事，然后返回（不进入校验，理由见 `_retry_rejected`）。
    """
    messages: List[str] = []
    out_dir = scan.out_dir_for(root, work)
    entries_path = out_dir / "entries.json"
    if not entries_path.is_file():
        raise ValidateError(f"缺少 {entries_path.name}，请先跑 scan")
    # T06/R4：旧产物（schema 1）拒跑 —— 阶段链与 `attempts` 在旧结构里不存在。
    schema_problem = scan.schema_error(scan.read_manifest(out_dir))
    if schema_problem:
        raise ValidateError(schema_problem)
    try:
        payload = entries.load(entries_path)
    except entries.EntriesError as exc:
        raise ValidateError(f"entries.json 不可用: {exc}") from exc

    if retry_rejected:
        return _retry_rejected(payload, out_dir, entries_path, messages)

    glossary_path = out_dir / "glossary.tsv"
    manifest = _read_manifest(out_dir)
    recorded = manifest.get("glossary_hash")
    current = glossary.frozen_hash(glossary_path)
    if recorded is None:
        raise ValidateError(
            "manifest.glossary_hash 缺失：术语表尚未冻结，请先跑 check（4.7 第 3 条）"
        )
    if recorded != current:
        raise ValidateError(
            "术语表在 check 之后被改动（4.7 第 3 条）："
            f"记录 {str(recorded)[:12]}…，当前 {current[:12]}…；请重跑 check"
        )
    try:
        frozen = glossary.load_frozen(glossary_path)
    except glossary.GlossaryError as exc:
        raise ValidateError(f"术语表不可用: {exc}") from exc

    candidates = [entry for entry in payload["entries"] if entry.get("status") == "translated"]
    entry_rules: Dict[str, List[dict]] = {}
    soft: List[dict] = []
    for entry in candidates:
        uid = str(entry.get("uid"))
        for item in check(entry, frozen):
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

    # 步骤 4b（I-02）：face 组数字守恒改**组级** —— 断点可在槽间移动，同一数字被拆到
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

    # 步骤 6（I-01 / P0）：`clear` 谓词必须与物品端同原文同译法，否则只拒 clear 侧
    for members, detail in _clear_predicate_failures(candidates):
        reason = f"`clear` 谓词与物品端同原文两译法，谓词会匹配不上（rule=V4）：{detail}"
        for entry in members:
            entry_rules.setdefault(str(entry.get("uid")), []).append({"rule": "V4", "reason": reason})

    accepted: List[dict] = []
    rejected: List[dict] = []
    #: T02：V5 的 (c) 档「待人工裁决」。**不是失败态**（不进 `FIVE_FAILURES`），
    #: 所以不并入 `rejected`、不影响本阶段 `ok`；但照常进 `rejects.json` 留料给人看。
    idle_pending: List[dict] = []
    rejects: List[dict] = []
    for entry in candidates:
        uid = str(entry.get("uid"))
        problems = entry_rules.get(uid, [])
        if not problems:
            if isinstance(entry, dict):
                entry["status"] = "accepted"
                entry["why"] = None
            accepted.append(entry)
            continue
        rule = _best_rule([item["rule"] for item in problems])
        reason = next(item["reason"] for item in problems if item["rule"] == rule)
        # T02：V5 分两档落状态 —— (b) 该翻未翻 ⇒ `rejected`；(c) 拿不准 ⇒ `idle_pending`。
        tier = next(
            (item.get("tier") for item in problems if item["rule"] == rule), None
        )
        status = "idle_pending" if tier == classify.IDLE_PENDING else "rejected"
        if isinstance(entry, dict):
            entry["status"] = status
            entry["why"] = rule
        (idle_pending if status == "idle_pending" else rejected).append(entry)
        rejects.append(
            {
                "uid": uid,
                "group_id": str(entry.get("group_id")),
                "original": entry.get("original"),
                "translation": entry.get("translation"),
                "rule": rule,
                "reason": reason,
                "stage": STAGE_NAME,
            }
        )

    # I-02 / P-1：face 组的拒收按组聚合成一条，附同面各槽原文与译文（`uid` 为 list[str]，
    # 4.7 既有形态）。明细另落 `lists/rejects-faces.txt` —— 人工不必再从 `block_pos` /
    # `slot` 反推几何。**同一组只一条**：组级 V1 失败与逐条 V1/V4 都汇总到这一条里。
    face_rows, face_lines = _face_reject_rows(by_group, entry_rules, group_failures)
    rejects.extend(face_rows)
    _write_face_reject_list(out_dir, face_lines)

    # I-06：放行条目里「同原文多种译法」收敛到基准译文（改译文、不改状态）。
    # 必须在 `entries.save()` 之前、`accepted` 定稿之后 —— 只碰已放行的条目，绝不改写
    # 被拒收的译文（那属于「补翻」的活，归 translate）。
    normalized, normalize_details = _consistency_normalize(accepted, frozen)

    entries.save(entries_path, payload)

    # D29：统一写入口径 —— 丢 `stage=="validate"` 的旧行再追加本次行，其它阶段的行
    #（`translate` 的 RESP_TRUNCATED / `write` 的容量拒收）原样保留。
    entries.write_stage_rejects(out_dir / "rejects.json", rejects, STAGE_NAME)

    counter = stats_mod.Stats()
    counter.set("validate", "entries", len(candidates))
    counter.set("validate", "accepted", len(accepted))
    counter.set("validate", "rejected", len(rejected))
    # T02：`idle_pending` 走 `stats` 的 `todo` 位不合适（它不是「没翻」而是「待裁决」），
    # 4.7 的计数键是封闭集合 ⇒ 只落 `rejects.json` 与本阶段 messages，不新增计数键。
    stats_payload = counter.to_dict()
    stats_path = out_dir / "stats.json"
    if stats_path.is_file():
        try:
            previous_stats = json.loads(stats_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            previous_stats = {}
    else:
        previous_stats = {}
    if isinstance(previous_stats, dict):
        previous_stats["validate"] = stats_payload["validate"]
        stats_payload = previous_stats
    _write_json(stats_path, stats_payload)
    # B8 / I-08：阶段收尾追加一行快照（`stats.validate.jsonl`）
    stats_mod.snapshot(out_dir, "validate", stats_payload)

    _write_report_sections(out_dir, rejects, soft)

    # T06：`stage` 由阶段链派生。`validate` 的 `ok=False` 只表示「有拒收」——拒收正是
    # 本阶段的正常产出（写进 `rejects.json` 供人工补表），不代表阶段没跑完，所以照常 push。
    scan.record_stage(manifest, STAGE_VALIDATED, produced=True)
    scan.write_manifest(out_dir / "manifest.json", manifest)

    if rejected:
        messages.append(f"拒收 {len(rejected)} 条：规则分布 {_rule_histogram(rejects)}")
    if idle_pending:
        messages.append(
            f"空转待人工裁决 {len(idle_pending)} 条（V5 的 (c) 档，`status = idle_pending`；"
            "不是失败态、不计入本阶段 ok，见 reject 清单的 V5 行）"
        )
    if soft:
        messages.append(f"V3 soft 告警 {len(soft)} 条（不改状态，见 report.md）")
    if normalized:
        messages.append(
            f"归一化重写 {normalized} 条：同一原文的多种译法已统一到 uid 最小的那条"
            f"（`why = consistency:normalized`，不拒收）；例：{normalize_details[0]}"
        )
    messages.append(
        f"validate：{len(candidates)} 条 → accepted {len(accepted)} / rejected {len(rejected)}"
        + (f" / idle_pending {len(idle_pending)}" if idle_pending else "")
    )
    return {
        "ok": not rejected,
        "out_dir": str(out_dir),
        "counts": {
            "entries": len(candidates),
            "accepted": len(accepted),
            "rejected": len(rejected),
            "idle_pending": len(idle_pending),
            "warnings": len(soft),
            "normalized": normalized,
        },
        "messages": messages,
    }


def _rule_histogram(rows: Sequence[Mapping[str, object]]) -> Dict[str, int]:
    histogram: Dict[str, int] = {}
    for row in rows:
        rule = str(row.get("rule"))
        histogram[rule] = histogram.get(rule, 0) + 1
    return dict(sorted(histogram.items()))


def _write_report_sections(
    out_dir: pathlib.Path, rejects: Sequence[Mapping[str, object]], soft: Sequence[Mapping[str, object]]
) -> None:
    """`report.md` 只追加 / 替换「拒收清单」与「V3 宽度告警」两段（不重写其它段）。"""
    report_path = out_dir / "report.md"
    body: List[str] = []
    if not rejects:
        body.append("无")
    else:
        histogram = _rule_histogram(rejects)
        for rule in sorted(histogram):
            body.append("")
            body.append(f"**{rule}**（{histogram[rule]}）")
            body.append("")
            for row in rejects:
                if str(row.get("rule")) != rule:
                    continue
                uid = row.get("uid")
                label = uid if isinstance(uid, str) else f"{len(uid)} 条"
                original = str(row.get("original") or "").replace("\n", " ")[:24]
                body.append(f"- `{label}` {original!r} — {row.get('reason')}")
    report.merge_section(report_path, "拒收清单", body)

    warn: List[str] = []
    if not soft:
        warn.append("无")
    else:
        for item in soft:
            warn.append(
                f"- `{item.get('uid')}` {item.get('reason')}（{item.get('source_file')}）"
            )
    report.merge_section(report_path, "V3 宽度告警", warn)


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


def _entry(
    original: str,
    translation: object = ("译文",),
    *,
    width: str = "none",
    face: bool = False,
    uid: str = "0" * 16,
    group_id: str = "g" * 16,
    slot: int = 0,
    source_file: str = "region/r.0.0.mca",
    status: str = "translated",
) -> dict:
    """构造一条最小合法 `Entry`（默认非 face、`translation=["译文"]`）。"""
    loc = {"type": "nbt_path", "carrier": "sign" if face else "text"}
    field_path = f"front_text.messages[{slot}]" if face else "components.custom_name"
    return {
        "uid": uid,
        "group_id": group_id,
        "slot": slot,
        "source_file": source_file,
        "chunk": [0, 0] if face else None,
        "block_pos": [0, 64, 0] if face else None,
        "field_path": field_path,
        "loc": loc,
        "ref": original,
        "original": original,
        "original_component": None,
        "parts": [original],
        "translation": list(translation) if isinstance(translation, (list, tuple)) else translation,
        "hints": {"segments": 1, "width": width, "terms": [], "context": ""},
        "status": status,
        "why": None,
    }


def _rules(problems: Sequence[Mapping[str, object]]) -> List[str]:
    return [str(item["rule"]) for item in problems if not item.get("warning")]


@_case
def case_v1_face_empty_and_null_exceptions() -> None:
    """⑪ D11 三条 `face` 例外都**不算** V1。"""
    # ① 原文空段给非空译文（把文本分布到空槽）
    entry = _entry("", ("填进来的文本",), face=True)
    assert _rules(check(entry, {})) == [], f"face 空槽写文本不算 V1: {check(entry, {})}"
    # ② 原文非空段译文为 null（刻意清空）
    entry = _entry("Welcome to", (None,), face=True)
    assert _rules(check(entry, {})) == [], f"face 刻意清空不算 V1: {check(entry, {})}"
    # ③ 原文空段译文为 null（保持为空）
    entry = _entry("", (None,), face=True)
    assert _rules(check(entry, {})) == [], f"face 空槽保持为空不算 V1: {check(entry, {})}"

    # 同三条搬到非 face 组 ⇒ V1
    assert "V1" in _rules(check(_entry("", ("文本",)), {})), "非 face 空段写文本必须 V1"
    assert "V1" in _rules(check(_entry("Hello", (None,)), {})), "非 face null 必须 V1"


@_case
def case_v1_non_face_null_or_empty_rejected() -> None:
    """⑫ 非 face 组的 `null` / `""` / 换行不守恒 / 形状错误 ⇒ V1。"""
    assert _rules(check(_entry("Hello", (None,)), {})) == ["V1"], "非 face null ⇒ V1"
    assert "V1" in _rules(check(_entry("Hello", ("",)), {})), "非空段译文为空串 ⇒ V1"
    assert "V1" in _rules(check(_entry("a\nb", ("甲乙",)), {})), "换行不守恒 ⇒ V1"
    assert _rules(check(_entry("a\nb", ("甲\n乙",)), {})) == [], "换行守恒 ⇒ 通过"

    broken = _entry("Hello", ("你好",))
    broken["translation"] = ["你", "好"]
    assert _rules(check(broken, {})) == ["V1"], "translation 长度 2 ⇒ V1"

    broken = _entry("Hello", ("你好",))
    broken["parts"] = ["He", "llo"]
    assert _rules(check(broken, {})) == ["V1"], "parts 长度 2 ⇒ V1"

    broken = _entry("Hello", ("你好",))
    broken["translation"] = None
    assert _rules(check(broken, {})) == ["V1"], "translation 为 null ⇒ V1"

    broken = _entry("Hello", ("你好",))
    broken["translation"] = [123]
    assert _rules(check(broken, {})) == ["V1"], "元素非 str/null ⇒ V1"


@_case
def case_v1_group_newline_total_conserved() -> None:
    """⑬ `face` 组整面换行合计不等 ⇒ 整组 rejected（组级 V1 汇总一条）。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir, glossary_lines=[])
        out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
        payload = entries.load(out_dir / "entries.json")
        face = [entry for entry in payload["entries"] if entries.is_face_entry(entry)]
        group_id = face[0]["group_id"]
        members = [entry for entry in face if entry["group_id"] == group_id]
        assert len(members) == 4, f"face 组应有 4 条: {len(members)}"
        members[0]["original"] = "One\ntwo"
        members[0]["parts"] = ["One\ntwo"]
        for member in members:
            member["translation"] = ["译文"]
            member["status"] = "translated"
        entries.save(out_dir / "entries.json", payload)

        result = run(str(world), work=work)
        after = entries.load(out_dir / "entries.json")
        for member in members:
            row = next(item for item in after["entries"] if item["uid"] == member["uid"])
            assert row["status"] == "rejected", f"整组必须 rejected: {row['status']}"
            assert row["why"] == "V1", f"why 应为 V1: {row['why']}"
        rejects = json.loads((out_dir / "rejects.json").read_text(encoding="utf-8"))
        group_rows = [row for row in rejects if isinstance(row["uid"], list)]
        assert len(group_rows) == 1, f"组级失败按组写一条: {len(group_rows)}"
        assert group_rows[0]["group_id"] == group_id, "汇总行的 group_id 不符"
        assert len(group_rows[0]["uid"]) == len(members), "汇总行必须列出组内全部 uid"
        assert group_rows[0]["rule"] == "V1", "组级 rule 应为 V1"
        assert result["counts"]["rejected"] >= len(members), f"拒收数不符: {result['counts']}"


@_case
def case_v2_placeholder_residue() -> None:
    """⑭ 译文残留 `__MC_KEEP_n__` ⇒ V2；原文里有占位符但译文已还原 ⇒ 通过。"""
    assert "V2" in _rules(check(_entry("Hello 42", ("你好 __MC_KEEP_0__",)), {})), (
        "残留占位符必须 V2"
    )
    assert _rules(check(_entry("Hello 42", ("你好 42",)), {})) == [], "已还原 ⇒ 通过"
    # 原文含占位符（译前片段）不算问题，只有译文残留才算；
    # 占位符内的数字不参与守恒（`__MC_KEEP_0__` 由片段清单原样还原）
    assert _rules(check(_entry("Hello __MC_KEEP_0__", ("你好 英雄",)), {})) == [], (
        "原文占位符不算 V2"
    )
    assert _rules(check(_entry("Hello __MC_KEEP_7__", ("你好 __MC_KEEP_7__",)), {})) == ["V2"], (
        "译文照抄占位符必须 V2"
    )


@_case
def case_v3_hard_rejects_soft_warns() -> None:
    """⑮ 同一条超宽译文：`hard` 拒收 V3；`soft` 通过且进告警清单（不改状态）。"""
    wide = "宽" * 20  # 20 × 9px = 180px > sign_line 的 88px
    hard = _entry("Hi", (wide,), width="sign_line")
    problems = check(hard, {})
    assert _rules(problems) == ["V3"], f"hard 超宽必须 V3: {problems}"
    assert not any(item.get("warning") for item in problems), "hard 不当成告警"

    soft = _entry("Hi", (wide,), width="name")  # name 档 enforce=soft，limit=120，180px 超限
    problems = check(soft, {})
    assert _rules(problems) == [], f"soft 超宽不得拒收: {problems}"
    assert [item for item in problems if item.get("warning")], f"soft 超宽必须告警: {problems}"

    # 聊天栏（width=none）不查宽度
    assert check(_entry("Hi", (wide,), width="none"), {}) == [], "宽度档 none 不查宽度"

    # run() 里 soft 只进 report.md 的告警段
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir, glossary_lines=[])
        out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
        payload = entries.load(out_dir / "entries.json")
        picked = [
            entry
            for entry in payload["entries"]
            if entry.get("loc", {}).get("type") == "nbt_path" and entry["original"] == "Test World"
        ]
        assert picked, "夹具里应有 Data.LevelName"
        picked[0]["translation"] = [wide]
        picked[0]["status"] = "translated"
        picked[0]["hints"]["width"] = "name"
        entries.save(out_dir / "entries.json", payload)
        run(str(world), work=work)
        after = entries.load(out_dir / "entries.json")
        row = next(item for item in after["entries"] if item["uid"] == picked[0]["uid"])
        assert row["status"] == "accepted", f"soft 告警不得改状态: {row['status']}"
        text = (out_dir / "report.md").read_text(encoding="utf-8")
        assert "## V3 宽度告警" in text, "report.md 必须有 V3 告警段"
        assert wide[:8] in text or "宽度" in text, "告警段必须写清问题"


@_case
def case_v3_sign_line_single_line() -> None:
    """⑯ `sign_line` 的 `lines` 必须为 1：带换行的译文即使不超宽也拒收。"""
    entry = _entry("Hi", ("甲\n乙",), width="sign_line")
    # 换行守恒会先判 V1（原文无换行），这里单独看 V3 也在列
    entry["original"] = "a\nb"
    entry["parts"] = ["a\nb"]
    problems = check(entry, {})
    assert "V3" in _rules(problems), f"sign_line 两行必须 V3: {problems}"
    assert "V1" not in _rules(problems), "换行守恒（1==1）不该误报 V1"

    one = _entry("Hi", ("你好",), width="sign_line")
    assert check(one, {}) == [], "单行 signage 应通过"

    # 恰好等于 88px 的边界：不超限
    boundary = "宽" * 8 + "i" * 8  # 8 × 9 + 8 × 2 = 88
    assert layout.width(boundary) == 88, "边界夹具宽度应为 88px"
    assert check(_entry("Hi", (boundary,), width="sign_line"), {}) == [], "等于上限不算超限"


@_case
def case_v3_book_checks_pages_only() -> None:
    """⑯b `book` 只校验**页数**（D40），不按 `limit` 像素宽拒收、也不按 14 行拒收。

    D40 换了口径：14 行是**分页单位**不是上限 —— 超一页的译文由 `apply` 拆成「原页 +
    紧接其后的溢出页」，所以「15 行」「20 行」都不该拒收（拒收等于让本来能完整显示的
    长译文被判失败，还要模型反复重出压字数）。唯一还拒收的是「拆页后超过成书 100 页」，
    那条由 `case_v3_book_over_capacity_rejected` 守。
    """
    wide = "宽" * 40  # 360px，远超 book 的 112px
    entry = _entry("Hi", (wide,), width="book")
    assert check(entry, {}) == [], f"book 超宽不该按 limit 拒收: {check(entry, {})}"

    many = _entry("Hi", ("页\n" * 14 + "页",), width="book")
    many["original"] = "a\n" * 14 + "a"
    many["parts"] = [many["original"]]
    assert check(many, {}) == [], f"15 行只拆成 2 页，不该拒收: {check(many, {})}"
    assert book.pages_needed(str(many["translation"][0])) == 2, "15 行应拆成 2 页"


@_case
def case_v3_book_over_capacity_rejected() -> None:
    """D40：拆页后**超过 100 页** ⇒ V3 拒收（客户端 `pages` codec 上限，写出来整本读不出）。"""
    per_page = 12 * layout.LIMITS["book"][1]  # 每页 14 行 × 12 个汉字 = 168 字
    exact = "宽" * (per_page * book.MAX_PAGES)
    assert book.pages_needed(exact) == book.MAX_PAGES, "16800 字应恰好 100 页"
    assert check(_entry("Hi", (exact,), width="book"), {}) == [], "恰好 100 页必须放行"

    over = exact + "宽"  # 多一个字 ⇒ 101 页
    problems = check(_entry("Hi", (over,), width="book"), {})
    assert "V3" in _rules(problems), f"101 页必须拒收: {problems}"
    assert any(str(book.MAX_PAGES) in item["reason"] for item in problems), (
        f"reason 必须点明成书页上限: {problems}"
    )
    # 其它档位不受影响：`sign` 仍是 88px 硬约束
    assert "V3" in _rules(check(_entry("Hi", ("x" * 30,), width="sign"), {})), (
        "sign 的硬约束不得回退"
    )


@_case
def case_v3_book_wrapped_15_lines_split_not_rejected() -> None:
    """⑤ D40：book 页**无 `\\n`** 但按 112px 折行 15 行 ⇒ 拆成 2 页，不拒收。

    D35 时代这条是「硬超宽必须拒收」，靠重出把译文压回 14 行；D40 改成拆页之后，
    14 行只是分页单位 —— 所以此处断言从「必须 rejected」翻成「必须 accepted，且正好
    2 页」。真正的护栏搬到页数上限那条用例，不是把断言删掉了事。
    """
    head = "宽" * 175  # 1575px；按 112px 折行 = 15 行（无任何显式换行）
    assert layout.wrap_lines(head, "book") == 15, "夹具必须折行 15 行"
    assert "\n" not in head, "夹具不得含显式换行"
    assert book.pages_needed(head) == 2, "15 行必须正好拆成 2 页"
    assert check(_entry("Hi", (head,), width="book"), {}) == [], (
        "15 行拆 2 页不该拒收（D40：超一页走溢出页）"
    )


@_case
def case_v3_book_wrapped_10_lines_accepted() -> None:
    """⑥ book 页折行 10 行（≤ 14）⇒ accepted。"""
    head = "宽" * 120  # 1080px；按 112px 折行 = 10 行
    assert layout.wrap_lines(head, "book") == 10, "夹具必须折行 10 行"
    entry = _entry("Hi", (head,), width="book")
    assert check(entry, {}) == [], f"折行 10 行不得拒收: {check(entry, {})}"


@_case
def case_v3_book_component_literal_skipped() -> None:
    """⑨ D35 补漏：真图 `5025fb5f109f6624` 那一页是**组件字面量** ⇒ 跳过行数判据。

    `pages` 元素是 `Filterable<Component>`，客户端渲染的是解析后的文本；按源码折行
    17 行只是假溢出，不得因此拒收（代码级误杀）。

    夹具用**渲染形态**（`\n` 已是裸换行，235 字符 / 1216px / 折行 17 行）—— 写回存档后
    重扫拿到的就是这一种，也正是会被误判成「每页折行 17 行 > 14」的那一种；源码形态
    （`\n` 两字符转义，241 字符 / 折行 12 行）一并断言。
    """
    rendered = (
        '["-------------------\n",{"translate":"book.iskerside.rules.madeby"},'
        '"\n-------------------\n",{"translate":"book.iskerside.rules.singleplayer"},'
        '"\n-------------------\n",{"translate":"book.iskerside.rules.nextpage"},'
        '"\n-------------------"]'
    )
    escaped = rendered.replace("\n", chr(92) + "n")
    assert len(rendered) == 235 and len(escaped) == 241, "夹具形状必须是真图那一页"
    assert cmdkit.is_component_literal(rendered) is True, "渲染形态必须被认成组件字面量"
    assert cmdkit.is_component_literal(escaped) is True, "源码形态必须被认成组件字面量"
    assert layout.wrap_lines(rendered, "book") > 14, "夹具按源码折行必须超 14 行（假溢出）"
    entry = _entry("Hi", (rendered,), width="book")
    # 原文与译文同形（真图这条 `original` 与 `translation[0]` 就是同一串），否则 V1 的
    # 「换行守恒」会因夹具自身的不对称先报错，掩盖 V3 的断言点。
    entry["original"] = rendered
    entry["parts"] = [rendered]
    # T02：夹具的「原文==译文」本身现在是一条**真**空转（`V5`，(c) 档待人工）。
    # 本用例守的是 V3 不得误判，所以断言点从「problems 为空」收窄成「V3 不在其中」，
    # 并顺带钉住 V5 必须报出来（加严，不是放松）。
    problems = check(entry, {})
    assert "V3" not in _rules(problems), f"组件字面量页不得判 V3: {problems}"
    assert _rules(problems) == ["V5"], f"原样返回的组件页必须报 V5（空转）: {problems}"
    escaped_entry = _entry("Hi", (escaped,), width="book")
    escaped_entry["original"] = escaped
    escaped_entry["parts"] = [escaped]
    problems = check(escaped_entry, {})
    assert "V3" not in _rules(problems), f"源码形态组件页同样不得判 V3: {problems}"


@_case
def case_v3_book_bracket_text_still_rejected() -> None:
    """⑪ 守卫不得把普通文本一起放过：以 `[` 开头但 JSON/SNBT 都不通 ⇒ 仍走页数判据。

    本用例原先守的是「组件字面量守卫不得把普通文本一起放过 ⇒ 折行 15 行仍拒收」。
    D40 之后 15 行不再是拒收理由（拆 2 页），所以判据改成**超容**：普通文本读不出
    组件 ⇒ 必须走 `book.pages_needed()`，超 100 页照样拒收 —— 守卫只跳过「读不出真实
    宽度的那一类」，不能让普通文本变成永远通过。
    """
    head = "[" + "宽" * 175  # 以 `[` 开头，括号不配对 ⇒ 两种解析都失败
    assert head.startswith("["), "夹具必须以 `[` 开头"
    assert cmdkit.is_component_literal(head) is False, "夹具不得被认成组件字面量"
    assert check(_entry("Hi", (head,), width="book"), {}) == [], (
        "普通文本 15 行也是 2 页，不该拒收"
    )
    over = "[" + "宽" * (12 * layout.LIMITS["book"][1] * book.MAX_PAGES) + "\n宽"
    assert cmdkit.is_component_literal(over) is False, "超容夹具同样不得被认成组件字面量"
    assert book.pages_needed(over) > book.MAX_PAGES, "夹具必须超过成书页上限"
    problems = check(_entry("Hi", (over,), width="book"), {})
    assert "V3" in _rules(problems), f"普通文本超容仍必须 rejected: {problems}"


@_case
def case_v4_term_and_digits() -> None:
    """⑰ V4 复用 `glossary` 的真值：术语与数字守恒。"""
    frozen = {"Gate": "大门", "Ancient Relic": "远古遗物"}
    assert _rules(check(_entry("The Gate is open", ("大门已开",), ), frozen)) == [], "术语命中 ⇒ 通过"
    problems = check(_entry("The Gate is open", ("城门已开",)), frozen)
    assert "V4" in _rules(problems), f"术语缺失必须 V4: {problems}"
    assert any("Gate" in item["reason"] for item in problems), "reason 必须点明专名"

    # 整体匹配：Controller 不得被 Control 命中
    assert _rules(check(_entry("Controller ready", ("控制器就绪",)), {"Control": "控制"})) == [], (
        "Controller 不该被 Control 命中"
    )

    # 数字守恒
    assert "V4" in _rules(check(_entry("Level 3 of 10", ("第三关",)), {})), "数字丢失必须 V4"
    assert _rules(check(_entry("Level 3 of 10", ("第 3 关，共 10 关",)), {})) == [], "数字守恒 ⇒ 通过"
    # 空术语表 ⇒ 术语子项跳过，数字守恒照常
    assert "V4" in _rules(check(_entry("Level 7", ("第三关",)), {})), "空术语表也要判数字"
    # 少于 3 字符的专名不查
    assert _rules(check(_entry("Go now", ("走吧",)), {"Go": "走"})) == [], "≤3 字符专名不查"


@_case
def case_i03e_non_english_source_digits() -> None:
    """I-03e：非英文源的时刻形态改写放行，英文源同形态仍拒。

    真图 H 的 `Успей до 1400!` 现译「在 1400 之前赶到！」本来就过 V4；换成
    「在 14:00 之前赶到！」（`1400` 拆成 `14` + `00`）会被逐位判据拒 —— 那条误拒是本用例守的。
    """
    assert _rules(check(_entry("Успей до 1400!", ("在 14:00 之前赶到！",)), {})) == [], (
        "非英文源的时刻形态改写必须放行"
    )
    assert "V4" in _rules(check(_entry("Hurry to 1400!", ("在 14:00 之前赶到！",)), {})), (
        "同一译文在**英文源**上仍须拒（豁免只作用于非英文源）"
    )
    assert "V4" in _rules(check(_entry("Успей до 1400!", ("十四点前赶到！",)), {})), (
        "数字个数减少仍拒（原文有数字、译文没有）"
    )


@_case
def case_v4_cross_entry_two_renderings_rejected() -> None:
    """⑱ `Gate` 分别译成「大门」「城门」⇒ 两条都 rejected（rule=V4）。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir, glossary_lines=["Gate\t大门"])
        out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
        payload = entries.load(out_dir / "entries.json")
        targets = [
            entry
            for entry in payload["entries"]
            if entry.get("loc", {}).get("type") == "nbt_path" and entry["status"] != "skipped"
        ][:2]
        assert len(targets) == 2, "需要两条可写条目"
        targets[0]["original"] = "The Gate opens"
        targets[0]["parts"] = ["The Gate opens"]
        targets[0]["translation"] = ["大门开启"]
        targets[0]["status"] = "translated"
        targets[1]["original"] = "Behind the Gate"
        targets[1]["parts"] = ["Behind the Gate"]
        targets[1]["translation"] = ["城门之后"]
        targets[1]["status"] = "translated"

        # 夹具里原有两条 face 文案与本次无关，先置回 skipped 以免干扰计数
        for entry in payload["entries"]:
            if entry["uid"] not in {item["uid"] for item in targets}:
                if entry["status"] == "translated":
                    entry["status"] = "todo"
                    entry["translation"] = None
        entries.save(out_dir / "entries.json", payload)

        run(str(world), work=work)
        after = entries.load(out_dir / "entries.json")
        for target in targets:
            row = next(item for item in after["entries"] if item["uid"] == target["uid"])
            assert row["status"] == "rejected", f"跨条目不一致必须拒收: {row['status']}"
            assert row["why"] == "V4", f"why 应为 V4: {row['why']}"

        rejects = json.loads((out_dir / "rejects.json").read_text(encoding="utf-8"))
        # I-02 起，face 组另有一条聚合行（`uid` 为 list）。这里只数**逐条**行。
        hits = [row for row in rejects if row["rule"] == "V4" and isinstance(row["uid"], str)]
        assert len(hits) == 2, f"两条都应有 V4 reject 行: {len(hits)}"
        assert any("两种以上定译" in row["reason"] for row in hits), "必须点明跨条目不一致"


@_case
def case_i02_face_digits_group_level() -> None:
    """I-02：face 组数字守恒改**组级** —— 数字随断行挪到别的槽仍算守恒。

    真图样本：原文 `on getting all` / `15 plushies!`，模型把整句译进第一个槽并把 `15`
    也带过去、第二槽留空 ⇒ 逐条判「槽0 比原文多一个 15」直接拒。组级拼接后数字序列
    完全一致，就不该拒。反例（组级也少数字）必须仍然拒。
    """

    def member(slot: int, original: str, head: str | None) -> dict:
        return {
            "uid": f"u{slot}",
            "group_id": "g",
            "slot": slot,
            "original": original,
            "translation": [head],
            "loc": {"type": "nbt_path", "carrier": "sign"},
            "field_path": f"front_text.messages[{slot}]",
        }

    moved = [
        member(0, "on getting all", "拿全 15 个玩偶！"),
        member(1, "15 plushies!", None),
        member(2, "", None),
        member(3, "", None),
    ]
    assert _group_digits_pass(moved) is True, "数字跟着整句挪到槽0 ⇒ 组级守恒"
    assert _rules(_v4(moved[0], {})) == ["V4"], "逐条判必拒（这正是误拒的来源）"
    # 组级通过 ⇒ 撤数字子项，术语子项一个字都不许撤
    rules: Dict[str, List[dict]] = {
        "u0": [
            {"rule": "V4", "reason": "数字不守恒：…", "kind": "digits"},
            {"rule": "V4", "reason": "术语不守恒：…"},
        ]
    }
    _suppress_group_digits({"g": moved}, rules)
    assert [item["reason"] for item in rules["u0"]] == ["术语不守恒：…"], (
        f"只撤数字子项，术语必须保留: {rules['u0']}"
    )

    lost = [
        member(0, "on getting all", "拿到全部玩偶！"),
        member(1, "15 plushies!", None),
        member(2, "", None),
        member(3, "", None),
    ]
    assert _group_digits_pass(lost) is False, "组级也丢了 15 ⇒ 不守恒"
    rules = {"u0": [{"rule": "V4", "reason": "数字不守恒：…", "kind": "digits"}]}
    _suppress_group_digits({"g": lost}, rules)
    assert "u0" in rules, "组级不守恒时不得撤数字子项"

    # 端到端：同一形状走完 `run()` ⇒ 该条 accepted（撤子项的接线在步骤 4b）
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir, glossary_lines=[])
        out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
        payload = entries.load(out_dir / "entries.json")
        face = [entry for entry in payload["entries"] if entries.is_face_entry(entry)]
        group_id = face[0]["group_id"]
        members = sorted(
            [entry for entry in face if entry["group_id"] == group_id],
            key=lambda entry: entry["slot"],
        )
        assert len(members) == 4, f"face 组应有 4 条: {len(members)}"
        for entry, sample in zip(members, moved):
            entry["original"] = sample["original"]
            entry["parts"] = [sample["original"]]
            entry["translation"] = list(sample["translation"])
            entry["status"] = "translated"
        entries.save(out_dir / "entries.json", payload)

        run(str(world), work=work)
        after = entries.load(out_dir / "entries.json")
        row = next(item for item in after["entries"] if item["uid"] == members[0]["uid"])
        assert row["status"] == "accepted", (
            f"数字跨槽位移但组级守恒必须放行: {row['status']} / {row['why']}"
        )


@_case
def case_i02_face_reject_rows_aggregate() -> None:
    """I-02 / P-1：面组拒收按 `group_id` 聚合成一条，带同面 4 槽原文 + 外置清单。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir, glossary_lines=[])
        out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
        payload = entries.load(out_dir / "entries.json")
        face = [entry for entry in payload["entries"] if entries.is_face_entry(entry)]
        group_id = face[0]["group_id"]
        members = sorted(
            [entry for entry in face if entry["group_id"] == group_id],
            key=lambda entry: entry["slot"],
        )
        originals = ["A very long line that will never fit", "Second", "Third", "Fourth"]
        heads = ["这是一段很长的译文用来触发宽度拒收这是一段很长的译文用来触发宽度拒收", "二", "三", "四"]
        for entry, original, head in zip(members, originals, heads):
            entry["original"] = original
            entry["parts"] = [original]
            entry["translation"] = [head]
            entry["status"] = "translated"
        entries.save(out_dir / "entries.json", payload)

        run(str(world), work=work)
        rejects = json.loads((out_dir / "rejects.json").read_text(encoding="utf-8"))
        rows = [row for row in rejects if isinstance(row["uid"], list)]
        assert len(rows) == 1, f"同面只允许一条聚合行: {len(rows)}"
        row = rows[0]
        assert row["group_id"] == group_id, "聚合行的 group_id 不符"
        assert len(row["uid"]) == 4, "聚合行必须列出组内全部 uid（含未拒的槽）"
        assert row["rule"] == "V3", f"聚合行 rule 应取组内最高优先级: {row['rule']}"
        # 同面 4 槽原文都在（空槽标「（空）」，不留空白让人猜）
        for index, original in enumerate(originals):
            assert f"{index}:{original}" in row["original"], (
                f"槽{index} 原文必须出现在聚合行里: {row['original']!r}"
            )
        assert "lists/rejects-faces.txt" in row["reason"], "聚合行必须指向外置明细"

        listing = out_dir / "lists" / "rejects-faces.txt"
        assert listing.is_file(), "必须在 lists/rejects-faces.txt 落明细"
        text = listing.read_text(encoding="utf-8")
        assert group_id in text, "明细必须带 group_id"
        for index, original in enumerate(originals):
            assert f"槽{index}" in text and original in text, (
                f"明细缺槽{index} 的原文: {text[:200]!r}"
            )
        assert "原因:" in text, "每条聚合必须写出原因"

    # 没有面组拒收时也写一份只有表头的文件（不留上一轮的旧内容）
    with tempfile.TemporaryDirectory() as tmpdir:
        path = _write_face_reject_list(pathlib.Path(tmpdir), [])
        assert path.is_file() and "没有告示牌面拒收" in path.read_text(encoding="utf-8")


@_case
def case_i01_clear_predicate_must_match_item_side() -> None:
    """I-01（P0）：`clear` 谓词与物品端同原文两译法 ⇒ 只拒 clear 侧（rule=V4）。"""
    original = "A dusty bottle"
    command = 'clear @p glass_bottle[lore=[{"text":"A dusty bottle"}]] 1'
    item = _entry(original, ("一只积灰的瓶子",), uid="a" * 16)
    clear = _entry(original, ("一只蒙尘的瓶子",), uid="b" * 16)
    clear["original_component"] = command

    failures = _clear_predicate_failures([item, clear])
    assert len(failures) == 1, f"两译法必须判出一组: {failures}"
    members, detail = failures[0]
    assert [entry["uid"] for entry in members] == ["b" * 16], "只拒 clear 侧，不连坐物品端"
    assert "物品端译作" in detail, "明细必须给出物品端基准译法"

    # 同译法 ⇒ 放行
    same = _entry(original, ("一只积灰的瓶子",), uid="c" * 16)
    same["original_component"] = command
    assert _clear_predicate_failures([item, same]) == [], "译法一致不得拒收"
    # 只有 clear 侧、全图无物品端同原文 ⇒ 无从比较（已知限制，不拒收）
    assert _clear_predicate_failures([clear]) == [], "无物品端可比时不得拒收"
    # 非 clear 命令的条目不受本判据波及
    other = _entry(original, ("另一译法",), uid="d" * 16)
    other["original_component"] = 'give @p glass_bottle[lore=[{"text":"A dusty bottle"}]'
    assert _clear_predicate_failures([item, other]) == [], "非 clear 条目不得被判据波及"


@_case
def case_validate_glossary_hash_mismatch_aborts() -> None:
    """⑲ `glossary.tsv` 在 `check` 之后被改动 ⇒ `ValidateError` 中止。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir, glossary_lines=["Gate\t大门"])
        out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
        (out_dir / "glossary.tsv").write_text("Gate\t城门\n", encoding="utf-8")
        try:
            run(str(world), work=work)
        except ValidateError as exc:
            assert "改动" in str(exc), f"报错须说明被改动: {exc}"
        else:
            raise AssertionError("术语表被改动必须抛 ValidateError")

    # 没跑过 check（manifest 无 glossary_hash）⇒ 也要中止
    with tempfile.TemporaryDirectory() as tmpdir:
        fx = _fixtures()
        world = fx.make_world(pathlib.Path(tmpdir) / "in")
        work = str(pathlib.Path(tmpdir) / "work")
        scan.run(str(world), work=work)
        out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
        (out_dir / "glossary.tsv").write_text("", encoding="utf-8")
        glossary.write_candidates(out_dir / "glossary.candidates.tsv", [])
        try:
            run(str(world), work=work)
        except ValidateError as exc:
            assert "先跑 check" in str(exc), f"报错须指引先跑 check: {exc}"
        else:
            raise AssertionError("manifest 无 glossary_hash 必须抛 ValidateError")


@_case
def case_validate_writes_rejects_schema() -> None:
    """⑳ `rejects.json` 字段齐全、`rule` 取值合法、`stage="validate"`。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir, glossary_lines=[])
        out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
        payload = entries.load(out_dir / "entries.json")
        target = next(
            entry
            for entry in payload["entries"]
            if entry.get("loc", {}).get("type") == "nbt_path" and entry["status"] != "skipped"
        )
        target["translation"] = ["__MC_KEEP_0__ 残留"]  # V2
        target["status"] = "translated"
        entries.save(out_dir / "entries.json", payload)

        run(str(world), work=work)
        rejects = json.loads((out_dir / "rejects.json").read_text(encoding="utf-8"))
        assert rejects, "必须有 reject 行"
        fields = {"uid", "group_id", "original", "translation", "rule", "reason", "stage"}
        for row in rejects:
            assert set(row) == fields, f"字段集合不符: {sorted(row)}"
            assert row["rule"] in {"V1", "V2", "V3", "V4", "V5"}, f"rule 非法: {row['rule']}"
            assert row["stage"] == "validate", f"stage 不符: {row['stage']}"
            assert isinstance(row["reason"], str) and row["reason"], "reason 不得为空"
            uid = row["uid"]
            assert isinstance(uid, str) or (
                isinstance(uid, list) and all(isinstance(item, str) for item in uid)
            ), f"uid 必须是 str 或 list[str]: {uid!r}"

        # 同一 uid 多条规则只留一条，且 rule 取优先级最高
        counter: Dict[str, int] = {}
        for row in rejects:
            uid = row["uid"]
            if isinstance(uid, str):
                counter[uid] = counter.get(uid, 0) + 1
        assert all(value == 1 for value in counter.values()), f"同一 uid 不得重复: {counter}"

        stats_payload = json.loads((out_dir / "stats.json").read_text(encoding="utf-8"))
        assert stats_payload["validate"]["rejected"] >= 1, f"stats.validate 不符: {stats_payload}"
        assert "scan" in stats_payload, "不得清掉 scan 段"
        manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["stage"] == STAGE_VALIDATED, f"stage 不符: {manifest['stage']}"
        assert manifest["gate"] == "pass", "validate 不得改 gate"


@_case
def case_t02_v5_idle_noop() -> None:
    """T02 B：V5 空转判据的正反例。

    正例：`original` 非空 ∧ `translation[0] == original` ∧ `idle_shape ∈ (b)/(c)` ⇒ 报 V5。
    反例：同形但落 (a) 档（键位确认的引号 ID / 驼峰 / `LastOutput` / 纯符号）**不得**报
    —— 这是 R7/R8 的结构性保证：内部 ID 永远不会被「空转」误杀。
    2026-11-11 用户裁决后，`EMU` 这类 2–5 全大写缩写从反例移到正例（该翻）。
    """
    # 正例：(b) 方括号 UI / 全大写牌面词 / 人名 / 2–5 字母全大写缩写（裁决「全部该翻」）
    for text in ("[CLICK HERE]", "METALLIC CROWBAR", "Guard Distractor", "Magnus", "EMU"):
        problems = check(_entry(text, (text,)), {})
        assert _rules(problems) == ["V5"], f"{text!r} 必须报 V5: {problems}"
        assert problems[0]["tier"] == classify.IDLE_REJECT, f"{text!r} 应落 (b) 档"
        assert problems[0]["reason"] == "译文与原文逐字相同（空转）", problems[0]["reason"]
    # 正例：(c) 自由文本
    pending = check(_entry("Welcome to the gate", ("Welcome to the gate",)), {})
    assert _rules(pending) == ["V5"], f"(c) 档同样报 V5: {pending}"
    assert pending[0]["tier"] == classify.IDLE_PENDING, pending[0]

    # 反例：(a) 档一律不报（2026-11-11 裁决：形态豁免限键位 + (a)④ 品牌档废除，
    # 原 "brand" 条目移到上面正例）
    kept = {
        "quoted": ('"okimnotgonnamakethesamejokeforthetrillionthok"', "lock.components.minecraft:custom_name"),
        "camel": ("genericTimer", "block_entities[1].LastOutput.extra[].with[].with[].text"),
        "upper_camel": ("LockedCantOpenJustForDecoYesYes", "lock.components.minecraft:custom_name"),
        "symbol": ("----====----", "block_entities[0].front_text.messages[0]"),
        "empty": ("", "block_entities[0].front_text.messages[0]"),
    }
    for name, (text, path) in kept.items():
        entry = _entry(text, (text,))
        entry["field_path"] = path
        assert check(entry, {}) == [], f"{name} 是合法保留，(a) 档不得报 V5: {check(entry, {})}"

    # 译文与原文不同 ⇒ 不报（V5 只看「逐字相同」）
    assert _rules(check(_entry("The gate is sealed", ("大门已封",)), {})) == []
    # 原文为空 ⇒ 不报（空槽没有「翻没翻」可言）
    assert _rules(check(_entry("", ("",), face=True), {})) == []


@_case
def case_t02_idle_pending_status_lands() -> None:
    """T02 C：V5 两档落对状态 —— (b) `rejected`、(c) `idle_pending`（不是失败态）。

    同时钉住 `rejects.json` 的 schema 不能被新档位污染（`tier` 只在模块内流转），
    以及 `idle_pending` **不计入**本阶段 `ok` / 五类失败态。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir, glossary_lines=[])
        out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
        payload = entries.load(out_dir / "entries.json")
        picks = [
            entry
            for entry in payload["entries"]
            if entry.get("translation") is None
            and str(entry.get("original") or "")
            and entry.get("loc", {}).get("type") == "nbt_path"
        ][:2]
        assert len(picks) == 2, f"夹具里应有两条可造空转的 nbt_path 条目: {len(picks)}"
        reject_text = "METALLIC CROWBAR"
        pending_text = "Welcome to the gate"
        for entry, text in zip(picks, (reject_text, pending_text)):
            entry["original"] = text
            entry["parts"] = [text]
            entry["ref"] = text
            entry["translation"] = [text]
            entry["status"] = "translated"
        entries.save(out_dir / "entries.json", payload)

        result = run(str(world), work=work)
        after = entries.load(out_dir / "entries.json")
        by_uid = {str(entry["uid"]): entry for entry in after["entries"]}
        first, second = (by_uid[str(entry["uid"])] for entry in picks)
        assert first["status"] == "rejected", f"(b) 档必须 rejected: {first['status']}"
        assert first["why"] == "V5", f"why 必须是 V5: {first['why']}"
        assert second["status"] == "idle_pending", f"(c) 档必须 idle_pending: {second['status']}"
        assert second["why"] == "V5", second["why"]
        assert result["counts"]["rejected"] == 1, result["counts"]
        assert result["counts"]["idle_pending"] == 1, result["counts"]
        assert result["ok"] is False, "有 (b) 档拒收 ⇒ 本阶段 ok 必须 False"

        rejects = entries.load_rejects(out_dir / "rejects.json")
        rows = [row for row in rejects if row.get("rule") == "V5"]
        assert len(rows) == 2, f"两条空转都要进 rejects.json: {rows}"
        fields = {"uid", "group_id", "original", "translation", "rule", "reason", "stage"}
        for row in rows:
            assert set(row) == fields, f"`tier` 不得写进 rejects.json: {sorted(row)}"
            assert row["stage"] == STAGE_NAME, row["stage"]
        # `idle_pending` 不是失败态：五类失败计数里不得出现
        assert "idle_pending" not in report.FIVE_FAILURES, "idle_pending 不是失败态"
        assert "idle_pending" in entries.STATUSES, "状态必须在 4.4 枚举内"


def _prepare(tmpdir: str, glossary_lines: Sequence[str]) -> Tuple[pathlib.Path, str]:
    """造 world → scan → 写 `glossary.tsv` → `check`，返回 `(world, work)`。

    **T03a 后的夹具口径**：`glossary_lines=[]` 只有在「候选表也为空」时才过得了第 5 道
    （0 行 + 有候选 ⇒ blocked）。写空表时顺手把候选表置空，表示「本图没有专名要冻结」。
    """
    import check as check_mod  # noqa: PLC0415 - 自测内复用闸门，避免模块级互导

    fx = _fixtures()
    world = fx.make_world(pathlib.Path(tmpdir) / "in")
    work = str(pathlib.Path(tmpdir) / "work")
    scan.run(str(world), work=work)
    out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
    body = "\n".join(glossary_lines)
    (out_dir / "glossary.tsv").write_text(body + ("\n" if body else ""), encoding="utf-8")
    if not glossary_lines:
        glossary.write_candidates(out_dir / "glossary.candidates.tsv", [])
    check_mod.run(str(world), work=work)
    return world, work


@_case
def case_p2_retry_rejected_resets_to_todo() -> None:
    """P2-2：`--retry-rejected` 把 `rejected` / `capacity_rejected` 整组退回 `todo`。

    只做重置、**不进入校验**（重置完的条目是 `todo`，而 `validate` 的候选集合是
    `translated` —— 现在跑校验只会得到「0 条候选、0 条拒收」这种假成功）。

    同时钉住 `rejects.json` 的清理：这些条目要重翻一遍，留着上一轮的行只会误导
    （3.6 的重放语义：被重置的条目对应的旧记录必须移除）。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir, glossary_lines=[])
        out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
        payload = entries.load(out_dir / "entries.json")
        rows = payload["entries"]
        assert len(rows) >= 3, f"夹具至少要三条: {len(rows)}"
        # 造出三条可重置态：validate 的 rejected、write 的 capacity_rejected、
        # 以及 I-09 之前**两条路都走不通**的 idle_pending（V5 (c) 档待人工裁决）
        rows[0]["status"] = "rejected"
        rows[0]["why"] = "V1"
        rows[0]["translation"] = ["随便一段中文"]
        rows[1]["status"] = "capacity_rejected"
        rows[1]["why"] = "CHUNK_SECTORS"
        rows[2]["status"] = "idle_pending"
        rows[2]["why"] = "V5"
        rows[2]["translation"] = [str(rows[2].get("original") or "")]
        entries.save(out_dir / "entries.json", payload)
        entries.write_stage_rejects(
            out_dir / "rejects.json",
            [
                {"uid": str(rows[0]["uid"]), "rule": "V1", "reason": "x", "stage": "validate"},
                {
                    "uid": str(rows[1]["uid"]),
                    "rule": "CHUNK_SECTORS",
                    "reason": "y",
                    "stage": "write",
                },
                {"uid": str(rows[2]["uid"]), "rule": "V5", "reason": "z", "stage": "validate"},
            ],
            "validate",
        )

        result = run(str(world), work=work, retry_rejected=True)
        wanted = " / ".join(RETRY_REJECTED_STATUSES)
        assert result["ok"] is True, f"重置本身必须算成功: {result['messages']}"
        assert result["counts"]["reset"] == 3, f"重置条数不符: {result['counts']}"
        assert any(f"已重置 3 条 {wanted} → todo" in m for m in result["messages"]), (
            f"必须报出重置条数并指出下一步: {result['messages']}"
        )
        assert any("translate" in m for m in result["messages"]), (
            f"必须告诉用户下一步要重跑 translate: {result['messages']}"
        )

        reloaded = entries.load(out_dir / "entries.json")
        for row in reloaded["entries"][:3]:
            assert row["status"] == "todo", f"重置后必须是 todo: {row['status']}"
            assert row["why"] is None and row["translation"] is None, (
                "重置必须清 why 与 translation（否则会把旧译文再写一遍）"
            )
        assert entries.load_rejects(out_dir / "rejects.json") == [], (
            "被重置条目的旧 rejects 行必须清掉（含 idle_pending 的 V5 行）"
        )
        # 没有进入校验：stats / manifest 的阶段不该被推进
        manifest = _read_manifest(out_dir)
        assert manifest.get("stage") != STAGE_VALIDATED, (
            f"--retry-rejected 不得把阶段推进成 validated: {manifest.get('stage')}"
        )

        # 再跑一次：已经没有可重置的条目 ⇒ 空操作，仍 ok=True 且说明白
        again = run(str(world), work=work, retry_rejected=True)
        assert again["ok"] is True
        assert again["counts"]["reset"] == 0
        assert any(f"没有 {wanted} 条目可重置" in m for m in again["messages"]), (
            f"空操作必须说明: {again['messages']}"
        )


@_case
def case_i15_untranslated_is_not_a_second_wording() -> None:
    """I-15 / I-05：原样抄回英文的条目不是「第二种定译」，不该连坐译对的那条。

    真图：`Fishing Net` 译成 `渔网`（对）与同名的整条组件字面量原样返回（没翻）
    撞在一起 ⇒ 两条一起被判 V4「两种定译」。8 个物品名 + 3 条 lore 就这么丢的。
    """
    frozen = {"Fishing Net": "渔网"}
    good = _entry("Fishing Net", ("渔网",), uid="1" * 16)
    untranslated = _entry("Fishing Net", ("Fishing Net",), uid="2" * 16)
    assert _cross_term_failures([good, untranslated], frozen) == [], (
        "一条译对 + 一条原样英文 ⇒ 不构成两种定译"
    )
    assert _cross_term_failures([good], frozen) == [], "只有一条 ⇒ 无从比较"

    other = _entry("Fishing Net", ("钓网",), uid="3" * 16)
    failures = _cross_term_failures([good, other], frozen)
    assert len(failures) == 1, f"两条真不同译名必须判失败: {failures}"
    term, members, detail = failures[0]
    assert term == "Fishing Net", f"专名不符: {term}"
    assert {str(entry["uid"]) for entry in members} == {"1" * 16, "3" * 16}, (
        "只该拒真正译过的两条，不该把没翻的那条也算进去"
    )
    assert "渔网" in detail and "钓网" in detail, f"明细必须带各自译文: {detail}"
    # 拒收理由也带上明细（人工不必再翻 entries.json 对照）
    problems = check(other, frozen)
    assert "V4" in _rules(problems), f"缺定译的条目仍要 V4: {problems}"


@_case
def case_i15_v3_measures_inner_text_of_component() -> None:
    """I-03 配套：组件字面量的宽度按**内层文本**量，不按 JSON 源码量。"""
    long_json = '{"text":"Short","color":"red"}'
    translated = '{"text":"短","color":"red"}'
    entry = _entry(long_json, (translated,), width="name")
    assert _rules(check(entry, {})) == [], "内层只有 1 个字符，不该报超宽"
    # 若按 JSON 源码量，这条 34 个字符必然超 120px —— 正好用来证明量的是内层
    assert _measured_head(translated) == "短", "宽度必须量内层文本"
    # 内层真的超长时才报（`name` 是 soft ⇒ 只告警）
    wide_inner = "x" * 40
    wide = _entry('{"text":"x"}', ('{"text":"' + wide_inner + '"}',), width="name")
    problems = check(wide, {})
    assert [item for item in problems if item["rule"] == "V3"], f"真超宽必须报: {problems}"
    assert all(item.get("warning") for item in problems if item["rule"] == "V3"), (
        "`name` 档是 soft（仅告警）"
    )


@_case
def case_i06_normalized_rewrite() -> None:
    """I-06：同原文多种译法按 uid 基准归一化重写，不拒收；多义词不动。"""
    # ① 只差空格 ⇒ 归一化后同一种，不重写
    same = [
        _entry("Level 6", ("第 6 关",), uid="a" * 16),
        _entry("Level 6", ("第6关",), uid="b" * 16),
    ]
    rewritten, _details = _consistency_normalize(same, {})
    assert rewritten == 0, f"只差空格不得重写: {[e['translation'] for e in same]}"
    assert all(entry["status"] == "translated" for entry in same), "状态不得变"

    # ② 真的两种译法 ⇒ 以 uid 最小的那条为基准，其余逐字改成基准
    differ = [
        _entry("Deaths", ("死亡次数",), uid="b" * 16),
        _entry("Deaths", ("死亡数",), uid="a" * 16),
    ]
    rewritten, details = _consistency_normalize(differ, {})
    assert rewritten == 1, f"应重写 1 条，实际 {rewritten}"
    by_uid = {entry["uid"]: entry for entry in differ}
    assert by_uid["a" * 16]["translation"] == ["死亡数"], "基准（uid 最小）不得被改"
    assert by_uid["b" * 16]["translation"] == ["死亡数"], "其余必须逐字等于基准"
    assert by_uid["b" * 16]["why"] == "consistency:normalized", by_uid["b" * 16]["why"]
    assert by_uid["a" * 16]["why"] is None, "基准那条不留 why"
    assert "Deaths" in details[0], details
    classify.validate_why(by_uid["b" * 16]["why"])  # 必须在封闭枚举内

    # ③ 多义词 / 句子 / 冻结表 ⇒ 不进重写范围
    ambiguous = [
        _entry("Set", ("设置",), uid="c" * 16),
        _entry("Set", ("一套",), uid="d" * 16),
    ]
    assert _consistency_normalize(ambiguous, {})[0] == 0, "`Set` 这类多义词不得硬统一"
    sentence = [
        _entry("Ready to go.", ("准备出发。",), uid="e" * 16),
        _entry("Ready to go.", ("准备好了。",), uid="f" * 16),
    ]
    assert _consistency_normalize(sentence, {})[0] == 0, "带句末标点的句子不得重写"
    lower = [
        _entry("the gate is open", ("大门开着",), uid="e" * 16),
        _entry("the gate is open", ("大门已开",), uid="f" * 16),
    ]
    assert _consistency_normalize(lower, {})[0] == 0, "小写开头的句子不得重写"
    frozen = [
        _entry("Gate", ("大门",), uid="g" * 16),
        _entry("Gate", ("城门",), uid="h" * 16),
    ]
    assert _consistency_normalize(frozen, {"Gate": "大门"})[0] == 0, "冻结表专名由 V4 管"

    # ④ 基准译文撑破显示位 ⇒ 放弃改写（R11 / R19 是硬要求，宁可留两种写法）
    long_base = "死亡" + "次" * 40
    tall = [
        _entry("Deaths", (long_base,), uid="i" * 16, width="sign"),
        _entry("Deaths", ("死亡数",), uid="j" * 16, width="sign"),
    ]
    assert _consistency_normalize(tall, {})[0] == 0, "基准超宽时不得改写到撑破"
    assert tall[1]["translation"] == ["死亡数"], "超宽侧必须保持原样"
    assert tall[1]["why"] is None, "没改就不许留 why（R38：不虚报覆盖）"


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
    print(f"PASS validate ({len(_CASES)} cases)")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
