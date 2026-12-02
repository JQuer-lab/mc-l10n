"""按待译体量规划 agent 派工批次（**纯算术，无 IO**）。

为什么单独成模块：`translate` 与 `scan` 要用同一份估算，而 `translate` 已经 import `scan`
（产物目录 / manifest）—— 让 `scan` 反过来 import `translate` 就成环。这里只做算术，
不读文件、不写文件、不认配置文件的路径。

三条口径（都写在这里，调用方不许自己再算一遍）：

* **批数由体量算**：`max(ceil(字符/目标字符), ceil(条/目标条), ceil(组/目标组))`，
  夹在 `1 .. max_batches_cap` 之间；超过 `max_batches` 标 `extended`。
* **每批上限跟着批数走**：`caps = min(硬上限, ceil(总量/批数))` —— 批数定了才铺得开，
  不然「按目标值装箱」会装出比计划更多的批（贪心装箱 + 同 `group_id` 不同批）。
* **估算是全流程**：`est_translate` 只算子代理翻，`est_check` 按组数估闸门耗时，
  `est_total` = 翻译 + 非翻译阶段固定开销 + `check`。少了 `check` 那一项时，
  万级组的图会被估成「15 分钟内可完成」，而实测光 `check` ×4 就 18 分钟。
  固定开销那一项覆盖 scan / validate / write / verify 与拒收修补（不再含 `check`）。

所有数值都可在 `config.default.json` / `config.local.json` 的 `agent_plan` 里改
（见 `DEFAULTS` 的键名）；`settings()` 负责合并，改配置不用改代码。
"""

from __future__ import annotations

import math
from typing import Dict, List, Mapping, Optional, Sequence

#: 每批**目标**（首选值）：达到就切下一批。
TARGET_CHARS = 8000
TARGET_ITEMS = 220
TARGET_GROUPS = 96

#: 每批**硬上限**：只有「批数已经到顶、再摊就摊不动」时才会顶到这里。
HARD_CHARS = 12000
HARD_ITEMS = 300
HARD_GROUPS = 120

#: 批数：首选 4 批，必要时 6 批（再多就该走 api 了）。
MAX_BATCHES_PREFERRED = 4
MAX_BATCHES_EXTENDED = 6

#: 吞吐标定（缓存实测，取保守值）：
#:
#: * 实测一次 2 批 × 96 组 / 680 条 / 22.5k 字符 ≈ 11 分钟 ⇒ 约 2.2k 字符/分钟、61 条/分钟；
#: * 语言文件短句快得多，但不能代表剧情图，所以一律按长文本那一档估。
CHARS_PER_MIN = 2200.0
ITEMS_PER_MIN = 65.0

#: 每批固定开销（子代理起停 + 读派工单）。
BATCH_OVERHEAD_MIN = 0.5

#: 装箱余量：`caps = ceil(总量 / 批数 × 1.05)`。
#:
#: 为什么需要：组是**不可拆的最小单位**，按 `总量 / 批数` 上取整后，常常差一组就 flush
#: —— 200 个 99 字符的组本应 3 批，按 6600 卡却会切出 4 批（66/66/66/2）。5% 的余量刚好
#: 容下这种取整损失，同时仍远低于硬上限（硬上限才是模型上下文的真约束）。
PACK_SLACK = 1.05

#: 非翻译阶段的固定开销（scan / validate / write / verify + 拒收修补）。
#: 实测单图全流程 14 分钟、子代理只占 3 分钟，故取 4 分钟偏保守。
#: **不含 `check`** —— 它由 `check_minutes()` 按组数单独估（以前拍进这 4 分钟里，
#: 结果 10k 组的图每跑一次 `check` 就吃掉 5 分钟，预算却一直说「15 分钟内能做完」）。
STAGE_OVERHEAD_MIN = 4.0

#: `check` 阶段耗时模型：`固定 + 组数 × 系数`（分钟）。
#:
#: 标定依据（B1 把闸门 4 从「逐组重建」改成「按源文件批量重建」之后实测）：
#: 本图 10061 组 / 559 文件一次 `check` 全量 **10.8 秒**；同一张图在 B1 之前是 329 秒。
#: 系数按新口径取 5 倍余量（0.00006 分/组 ⇒ 10k 组约 0.6 分钟），
#: 固定项 0.4 分钟覆盖进程启动 + 指纹 + 读 `entries.json`。
#: 旧口径的 329 秒正是「预算说 15 分钟、实际 44 分钟」里最大的那一块。
CHECK_FIXED_MIN = 0.4
CHECK_MIN_PER_GROUP = 0.00006

#: api 路线的**量级**估算参数（只给 `AskUserQuestion` 一个数，不做精确预测）：
#:
#: * 每批组数 / 并发度取 `config.default.json` 的出厂值（`max_groups_per_batch` / `concurrency`）；
#: * 单请求 1.5 分钟是实测中位数（32 组 / 12k 字符一请求）。
#:
#: 这是**上限侧**：同轮去重会把「同样的原文」合成一个请求，短句与重复多的图会明显更快
#: （实测 541k 字符 / 4016 组的图 46 个请求、6 分钟跑完，按本节口径估是 ~20 分钟）。
#: 所以文案只能说「估 ~X 分钟」，不许把它当承诺。
API_GROUPS_PER_BATCH = 32
API_CONCURRENCY = 12
API_REQUEST_MIN = 1.5

#: 全流程预算：超过「最宜」就建议 api，超过「硬上限」必须问。
BUDGET_MIN = 15.0
HARD_BUDGET_MIN = 20.0

#: **收尾闭环**的估算（纯算术，两档都是「估算」，不是承诺）。
#:
#: 为什么单列：`budget_min` / `hard_budget_min` 只覆盖「首翻派工」。真图的 146 分钟里
#: 104 分钟（71%）发生在 `validate` 拒收之后的收尾：逐条看拒收、补 `overrides.tsv`、
#: 重翻、再验收。那一段此前**零建模**，于是「预算 15 分钟」在拒收一多之后就再也不响，
#: 全程没有第二个请示点。
#:
#: 标定依据（本机实测，取保守值）：一次 559 条待裁决的收尾约 32 分钟 ⇒ 每条 ≈ 3.4 秒；
#: 固定开销取 3 分钟（清单整理 + 一轮回归验证）。
FINISH_FIXED_MIN = 3.0
FINISH_MIN_PER_ITEM = 0.06

#: 收尾告警阈值：`max(50, 判定条数 × 10%)`。**这是告警，不是验收判据** ——
#: 超过它只说明「该问人了」，不代表这一轮不合格，也不改变任何条目的状态。
FINISH_ALERT_FLOOR = 50
FINISH_ALERT_RATIO = 0.10

#: 配置键名（`agent_plan` 对象的子键）→ 缺省值。
DEFAULTS: Dict[str, float] = {
    "target_chars": TARGET_CHARS,
    "target_items": TARGET_ITEMS,
    "target_groups": TARGET_GROUPS,
    "hard_chars": HARD_CHARS,
    "hard_items": HARD_ITEMS,
    "hard_groups": HARD_GROUPS,
    "max_batches": MAX_BATCHES_PREFERRED,
    "max_batches_cap": MAX_BATCHES_EXTENDED,
    "chars_per_min": CHARS_PER_MIN,
    "items_per_min": ITEMS_PER_MIN,
    "batch_overhead_min": BATCH_OVERHEAD_MIN,
    "stage_overhead_min": STAGE_OVERHEAD_MIN,
    "check_fixed_min": CHECK_FIXED_MIN,
    "check_min_per_group": CHECK_MIN_PER_GROUP,
    "budget_min": BUDGET_MIN,
    "hard_budget_min": HARD_BUDGET_MIN,
}

#: 必须是**整数**的键（批数 / 组数 / 条数这些不能是小数）。
INT_KEYS = (
    "target_items",
    "target_groups",
    "hard_items",
    "hard_groups",
    "max_batches",
    "max_batches_cap",
)

SETTINGS_FIELD = "agent_plan"


def settings(cfg: Optional[Mapping[str, object]] = None) -> Dict[str, float]:
    """取本次生效的调优值：`DEFAULTS` 打底，`cfg["agent_plan"]` 覆盖。

    只认 `DEFAULTS` 里的键与数值（`bool` 不算数值）—— 配置层已校验过类型，
    这里再挡一次是因为 `scan` 也可能拿一份手搓的映射来调，不该因此抛异常。
    """
    merged: Dict[str, float] = dict(DEFAULTS)
    raw = (cfg or {}).get(SETTINGS_FIELD)
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            if key in merged and isinstance(value, (int, float)) and not isinstance(value, bool):
                merged[key] = value
    return merged


def volume(groups: Sequence[Mapping[str, object]]) -> dict:
    """一组「已切好的组」→ `{groups, items, chars, max_item}`。

    条数与字符数**含空槽**（空原文计 0 字符但仍算一条）：那是模型要逐条回包的形状，
    少算就会切出装不下的批。`max_item` 是单条最长原文，用来判「单条就超硬上限」。
    """
    group_count = items = chars = max_item = 0
    for group in groups:
        rows = list(group.get("entries") or [])  # type: ignore[index]
        if not rows:
            continue
        group_count += 1
        for row in rows:
            text = str(row.get("original") or "")
            items += 1
            chars += len(text)
            if len(text) > max_item:
                max_item = len(text)
    return {"groups": group_count, "items": items, "chars": chars, "max_item": max_item}


def volume_of_entries(
    entries: Sequence[Mapping[str, object]], include_alias: bool = False
) -> dict:
    """条目表 → 同一个形状的体量（`scan` 侧用，**不建组也能估**）。

    只数**原文非空**的条目：空槽不产生译文，`scan` 时也还没有组的聚合形状。
    因此这是**上限估算**，比 `volume()` 略低一点点，够用来给「大概几批」一个量级。

    `include_alias=False`（默认）**只数 primary**：去重前移之后 `translate` 只给 primary
    派工，别名组按位置抄 primary 的译文、一个请求都不发。旧口径把 5675 组全数进来，
    派工单体积与耗时估算因此虚高 2–4 倍（这正是去重前移要修的现象）。字段缺失
    （旧产物、未跑去重）按 primary 处理，口径与 `translate` 的过滤一致。
    """
    group_ids = set()
    items = chars = max_item = 0
    for entry in entries:
        text = str(entry.get("original") or "")
        if not text:
            continue
        if not include_alias and entry.get("dedup_role") == "alias":
            continue
        group_ids.add(str(entry.get("group_id") or ""))
        items += 1
        chars += len(text)
        if len(text) > max_item:
            max_item = len(text)
    return {"groups": len(group_ids), "items": items, "chars": chars, "max_item": max_item}


def batch_minutes(vol: Mapping[str, object], tune: Mapping[str, float]) -> float:
    """一批的翻译耗时估算（分钟，一位小数）。"""
    chars = float(vol.get("chars") or 0)
    items = float(vol.get("items") or 0)
    span = max(
        chars / max(float(tune["chars_per_min"]), 1e-9),
        items / max(float(tune["items_per_min"]), 1e-9),
    )
    return round(float(tune["batch_overhead_min"]) + span, 1)


def api_minutes(groups: int, tune: Mapping[str, float]) -> float:
    """api 路线的**量级**耗时（分钟）：`波数 × 单请求时长 + 非翻译阶段`。

    波数 = `ceil(ceil(groups / 每批组数) / 并发度)`。同轮去重会让实际请求数明显少于这个
    上界（重复原文只发一次），所以这只是「大概多少分钟」的口径 —— 文案里写「估 ~X 分钟」，
    不要当成承诺。
    """
    if groups <= 0:
        return 0.0
    requests = math.ceil(groups / float(API_GROUPS_PER_BATCH))
    waves = math.ceil(requests / float(API_CONCURRENCY))
    return round(waves * float(API_REQUEST_MIN) + float(tune["stage_overhead_min"]), 1)


def check_minutes(groups: int, tune: Mapping[str, float]) -> float:
    """`check` 阶段耗时估算（分钟，一位小数）：固定 + 组数 × 系数。

    单列的理由：闸门 4 的耗时与**组数**同阶，而其余非翻译阶段与体量关系不大。
    混在 `stage_overhead_min` 里时，一张 10k 组的图会被估成「全流程 15 分钟」，
    实际光 `check` 就吃掉 5 分钟 ×4 轮。系数标定见 `CHECK_FIXED_MIN` 的注释。
    """
    count = max(int(groups), 0)
    return round(
        float(tune["check_fixed_min"]) + count * float(tune["check_min_per_group"]), 1
    )


def _reasons(obj: Mapping[str, object], tune: Mapping[str, float]) -> List[str]:
    """按优先级收集「该走 api」的原因；顺序固定 ⇒ 同样的输入产出同样的串。"""
    reasons: List[str] = []
    if obj.get("over_cap"):
        reasons.append("over_cap")
    total = float(obj.get("est_total") or 0)
    if total > float(tune["hard_budget_min"]):
        reasons.append("over_hard_budget")
    elif total > float(tune["budget_min"]):
        reasons.append("over_budget")
    if obj.get("infeasible"):
        reasons.append("infeasible_caps")
    return reasons


def _decide(obj: dict, tune: Mapping[str, float]) -> dict:
    """把 `recommend` / `reason` 由当前字段算出来（唯一出口，调用方不许自己拼）。"""
    reasons = _reasons(obj, tune)
    obj["reason"] = ";".join(reasons)
    obj["recommend"] = "api" if reasons else "agent"
    return obj


def plan(
    vol: Mapping[str, object],
    tune: Optional[Mapping[str, float]] = None,
    api_ready: bool = True,
) -> dict:
    """体量 → 批次计划。

    返回字段见模块文档；`per_batch` 此时为空，等切批完了由 `attach_packing()` 填
    —— 计划器不知道装箱后的真实形状，硬填一份「理论值」只会和实际对不上。
    """
    s = dict(DEFAULTS) if tune is None else {**DEFAULTS, **dict(tune)}
    groups = int(vol.get("groups") or 0)
    items = int(vol.get("items") or 0)
    chars = int(vol.get("chars") or 0)
    max_item = int(vol.get("max_item") or 0)

    preferred = max(1, int(s["max_batches"]))
    ceiling = max(preferred, int(s["max_batches_cap"]))
    hard_chars = max(1, int(s["hard_chars"]))
    hard_items = max(1, int(s["hard_items"]))
    hard_groups = max(1, int(s["hard_groups"]))

    if not (groups or items or chars):
        obj: dict = {
            "pending": {"groups": 0, "items": 0, "chars": 0, "max_item": 0},
            "planned_batches": 0,
            "batches": 0,
            "extended": False,
            "over_cap": False,
            "infeasible": False,
            "caps": {
                "chars": int(s["target_chars"]),
                "items": int(s["target_items"]),
                "groups": int(s["target_groups"]),
            },
            "per_batch": [],
            "est_translate": 0.0,
            "est_check": 0.0,
            "est_total": 0.0,
            "est_api": 0.0,
            "budget_min": float(s["budget_min"]),
            "hard_budget_min": float(s["hard_budget_min"]),
            "api_ready": bool(api_ready),
            "tuning": dict(s),
        }
        return _decide(obj, s)

    needed = max(
        math.ceil(chars / max(float(s["target_chars"]), 1e-9)),
        math.ceil(items / max(float(s["target_items"]), 1e-9)),
        math.ceil(groups / max(float(s["target_groups"]), 1e-9)),
    )
    needed = max(1, needed)
    over_cap = needed > ceiling
    batches = min(needed, ceiling)

    # 每批上限跟着批数铺开：先按「总量 / 批数」上取整（留 `PACK_SLACK` 的组粒度余量），
    # 再夹硬上限。
    caps = {
        "chars": min(hard_chars, max(1, math.ceil(chars / batches * PACK_SLACK))),
        "items": min(hard_items, max(1, math.ceil(items / batches * PACK_SLACK))),
        "groups": min(hard_groups, max(1, math.ceil(groups / batches * PACK_SLACK))),
    }
    est_translate = round(
        batches * float(s["batch_overhead_min"])
        + max(
            chars / max(float(s["chars_per_min"]), 1e-9),
            items / max(float(s["items_per_min"]), 1e-9),
        ),
        1,
    )
    obj = {
        "pending": {
            "groups": groups,
            "items": items,
            "chars": chars,
            "max_item": max_item,
        },
        "planned_batches": needed,
        "batches": batches,
        "extended": batches > preferred,
        "over_cap": over_cap,
        # 单条原文就超硬上限：装箱时必出一个超限批，改批数也救不了。
        "infeasible": max_item > hard_chars,
        "caps": caps,
        "per_batch": [],
        "est_translate": est_translate,
        "est_check": check_minutes(groups, s),
        "est_total": round(
            est_translate + float(s["stage_overhead_min"]) + check_minutes(groups, s), 1
        ),
        "est_api": api_minutes(groups, s),
        "budget_min": float(s["budget_min"]),
        "hard_budget_min": float(s["hard_budget_min"]),
        "api_ready": bool(api_ready),
        "tuning": dict(s),
    }
    return _decide(obj, s)


def attach_packing(plan_obj: Mapping[str, object], batches: Sequence[Mapping[str, object]]) -> dict:
    """把**实际装箱结果**贴回计划：批数、每批体量、每批耗时，并重判建议。

    必须贴真实结果而不是理论值：`plan_batches()` 是贪心装箱、且同一 `group_id` 的两片
    不能同批，实际批数可能大于计划值 —— 那正是「先说 4 批、实际切出 6 批」的来源。
    """
    obj = dict(plan_obj)
    s = dict(obj.get("tuning") or DEFAULTS)
    per_batch: List[dict] = []
    total_groups = total_items = total_chars = 0
    for index, batch in enumerate(batches, 1):
        vol = volume(list(batch.get("groups") or []))  # type: ignore[arg-type]
        total_groups += vol["groups"]
        total_items += vol["items"]
        total_chars += vol["chars"]
        per_batch.append(
            {
                "batch": index,
                "groups": vol["groups"],
                "items": vol["items"],
                "chars": vol["chars"],
                "minutes": batch_minutes(vol, s),
                "oversize": bool(batch.get("oversize")),
            }
        )
    actual = len(per_batch)
    obj["per_batch"] = per_batch
    obj["batches"] = actual
    obj["extended"] = actual > max(1, int(s["max_batches"]))
    obj["over_cap"] = actual > max(1, int(s["max_batches_cap"]))
    obj["infeasible"] = any(
        item["chars"] > int(s["hard_chars"]) or item["items"] > int(s["hard_items"])
        for item in per_batch
    )
    est_translate = round(
        actual * float(s["batch_overhead_min"])
        + max(
            total_chars / max(float(s["chars_per_min"]), 1e-9),
            total_items / max(float(s["items_per_min"]), 1e-9),
        ),
        1,
    )
    obj["est_translate"] = est_translate
    # `check` 按**实际装箱的组数**重估：`--only` 收窄后 pending 与 packed 可能不同，
    # 沿用计划值会把「只重放 3 组」的图估成整图的闸门耗时。
    obj["est_check"] = check_minutes(total_groups, s)
    obj["est_total"] = round(
        est_translate + float(s["stage_overhead_min"]) + obj["est_check"], 1
    )
    obj["est_api"] = api_minutes(total_groups, s)
    # 装入的组可能比 pending 少（`--only` 收窄 / 部分组已有译文）：以实际装箱为准。
    obj["packed"] = {"groups": total_groups, "items": total_items, "chars": total_chars}
    return _decide(obj, s)


def fmt_number(value: object) -> str:
    """数字转文案：整数就不带 `.0`（`预算 15` 比 `预算 15.0` 好读）。"""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return str(value)
    return str(int(number)) if number.is_integer() else str(number)


def finishing_min(items: int) -> float:
    """收尾闭环耗时估算（分钟）：`固定开销 + 每条 × 条数`，**估算**不是承诺。

    `0` 条 ⇒ `0`（没有收尾这回事，别凭空报 3 分钟）；其余至少取固定开销。
    """
    count = max(int(items), 0)
    if count == 0:
        return 0.0
    return round(FINISH_FIXED_MIN + FINISH_MIN_PER_ITEM * count, 2)


def finishing_hint(pending: int, judged: int) -> str:
    """超阈值时的收尾提示；**阈值内返回空串**（不要天天喊狼来了）。

    阈值 = `max(50, 本轮判定条数 × 10%)`，严格大于才报。`pending` 是
    `rejected + idle_pending` 的条数，`judged` 是本轮进了判定的条目总数。

    这一段是**告警**：它不拦任何东西、不改任何状态，只做一件事 —— 把「接下来要花多久」
    摆到人眼前，并点名这是第二个请示点（第一个是首翻派工前的预算确认）。
    """
    count = max(int(pending), 0)
    total = max(int(judged), 0)
    threshold = max(FINISH_ALERT_FLOOR, int(total * FINISH_ALERT_RATIO))
    if count <= threshold:
        return ""
    return (
        f"收尾闭环：{count} 条待人工裁决 ⇒ 按 {fmt_number(FINISH_FIXED_MIN)} + "
        f"{fmt_number(FINISH_MIN_PER_ITEM)}×N 估算 ≈ {fmt_number(finishing_min(count))} 分钟"
        f"（估算）。超过 {fmt_number(HARD_BUDGET_MIN)} 分钟必须先问用户："
        "人工裁决 / 重翻 / 继续"
    )


def summary_line(obj: Mapping[str, object]) -> str:
    """一行摘要（`translate` / `scan` 都印这一句，文案只有一份）。"""
    pending = dict(obj.get("pending") or {})
    if not int(pending.get("groups") or 0):
        return "派工计划：无待译文本"
    return (
        f"派工计划：待译 {pending.get('groups')} 组 / {pending.get('items')} 条 / "
        f"{pending.get('chars')} 字符 → {obj.get('batches')} 批"
        f"（翻译估 ~{fmt_number(obj.get('est_translate'))} 分钟 / 全流程 "
        f"~{fmt_number(obj.get('est_total'))} 分钟，预算 {fmt_number(obj.get('budget_min'))}）"
        f"｜建议 {obj.get('recommend')}"
        + (f"（{obj.get('reason')}）" if obj.get("reason") else "")
    )
