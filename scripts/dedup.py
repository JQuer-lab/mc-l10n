"""D-01 去重前移：`scan` 末尾给条目打 `primary` / `alias` 标记（**不删条目**）。

为什么打标而不是删行：`entries.json` 是唯一真源 —— `uid` / `ref` / 组形状 / 写回路径
全挂在上面。删掉 alias 就没有全量文本可回溯，`write` 也无法按原路径写回；而「同一个
组级缓存键只发一次」本来只是**派工侧**的事，用三个标记字段表达就够了，算错时
`clear()` 全置回 primary 重跑即可。

三条硬约束（D-01 原文）：

* **不改 `cache_key()` 的组成** —— `dedup_*` 不进任何缓存键。它们只说明「这条的译文
  可以从别处抄」，不说明「送模型的提示词是什么」；混进键里会让同一段文字在打标前后
  算出两个键，把已有 `orig` / `cache.sqlite` 命中全部打掉。
* **不删条目、不改状态** —— 本模块只写三个字段，`status` / `translation` 一个字不碰。
* **纯函数、无 IO** —— 读写文件由调用方（`scan` / `cli dedup`）负责，便于单测。

分组口径与 `translate` 的 D48 现场去重逐字节同源：都走
`entries.group_cache_key(..., glossary_hash="")`。`glossary_hash` 取空串是刻意的 ——
它在一次运行里对**所有**条目是同一个常量，不影响「哪些条目同键」这个等价关系；
而扫图时术语表还没定（`check` 才产出 `glossary.tsv`），只能取空。

只给「还会被翻译」的组打标：整组 `written` / `skipped` / `unsupported` 的条目原样
保留（缺字段在消费侧等价于 primary）。否则 `todo` 条目会被标成某组 `written` 条目的
别名，`translate` 过滤掉之后再也没人去翻它 —— 那是静默漏翻。
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Mapping

import entries as entries_mod

#: 参与去重的状态：`translate` 真正会处理的集合（api 看 `todo`，agent 看
#: `REPLAY_FROM_TRANSLATE`）+ `accepted`（已过校验、等写回，标记不影响它）。
DEDUP_QUEUE_STATUSES: tuple = entries_mod.REPLAY_FROM_TRANSLATE + ("accepted",)

#: 打标写入的三个字段（`clear()` 摘掉的也是这三个）。
DEDUP_FIELDS: tuple = ("dedup_role", "dedup_of", "dedup_key")


def _wanted(entry: Mapping[str, object]) -> bool:
    """这条是否参与去重：状态在队列内、置信不是 `low`、且有原文。

    `low` 与空原文都由 `translate` 的候选集合排除（`entries.conf_of()` /
    `_group_has_translatable_text()`），这里先剔掉，`summarize()` 报的
    `primary_groups` 才与「真实会被发出去的组数」同口径。
    """
    if str(entry.get("status")) not in DEDUP_QUEUE_STATUSES:
        return False
    if entries_mod.conf_of(entry) == "low":
        return False
    return bool(str(entry.get("original") or "").strip())


def _grouped(rows: Iterable[Mapping[str, object]]) -> Dict[str, List[Mapping[str, object]]]:
    """按 `group_id` 聚组，保持**文件内首次出现顺序**（primary 的选取因此可复现）。"""
    groups: Dict[str, List[Mapping[str, object]]] = {}
    for entry in rows:
        groups.setdefault(str(entry.get("group_id")), []).append(entry)
    return groups


def clear(rows: Iterable[Mapping[str, object]]) -> None:
    """摘掉全部 `dedup_*` 字段（就地改入参）。

    缺字段在消费侧本就等价于 `primary`（兼容旧产物），所以「全部还原 primary」直接
    用摘字段表达：`clear()` 之后再 `mark()` 与原文件逐字节一致，便于「算错了重跑」。
    """
    for entry in rows:
        for name in DEDUP_FIELDS:
            entry.pop(name, None)  # type: ignore[union-attr]


def mark(
    rows: Iterable[Mapping[str, object]],
    prompt_version: str,
    model: str,
    glossary_hash: str = "",
) -> dict:
    """就地打标并返回 `summarize()` 结果（先 `clear()`，可反复调用）。

    * 同键组里**文件内首见**的那组作 `primary`，其余组整组标 `alias`；
    * `primary` 写 `dedup_key` + `dedup_role="primary"` + `dedup_of=None`；
    * `alias` 写 `dedup_key` + `dedup_role="alias"` + `dedup_of=<primary 的 group_id>`；
    * 不参与去重的组（全 `written` / 全空槽 / 全 `low`）**一个字段都不写**。

    **标记是整组一致的**：组内只要有一条够格（`_wanted`），四槽就一起打同一个 role ——
    包括空槽。消费侧因此可以「按条目过滤」而不必先聚合，空槽也不会在回填时缺位
    （别名按位置 zip，槽少了会整组跳过）。

    `dedup_of` 存的是 **`group_id`**，不是 uid：别名回填按组整体按位置 zip（`slot`
    数值在组间不可比），组级 id 才是「抄谁」的唯一稳定指代。
    """
    materialized = list(rows)
    clear(materialized)
    owners: Dict[str, str] = {}
    for group_id, members in _grouped(materialized).items():
        if not any(_wanted(member) for member in members):
            continue
        key = entries_mod.group_cache_key(members, prompt_version, model, glossary_hash)
        owner = owners.get(key)
        if owner is None:
            owners[key] = group_id
            for member in members:
                member["dedup_role"] = "primary"  # type: ignore[index]
                member["dedup_of"] = None  # type: ignore[index]
                member["dedup_key"] = key  # type: ignore[index]
            continue
        for member in members:
            member["dedup_role"] = "alias"  # type: ignore[index]
            member["dedup_of"] = owner  # type: ignore[index]
            member["dedup_key"] = key  # type: ignore[index]
    return summarize(materialized)


def summarize(rows: Iterable[Mapping[str, object]]) -> dict:
    """`{primary_groups, alias_groups, saved_chars, saved_items}`（按**组**与**条目**两档报）。

    * `saved_chars` / `saved_items` 只数 `alias` 里**真会被派发**的条目（`_wanted`：状态
      在队列内、非 `low`、有原文）。标记本身是整组一致的（空槽、已完成槽一起标，
      否则回填按位置 zip 会缺槽），但那些条目本来就不产生请求 —— 把它们算进「节省」
      只会把数字吹到 1.5 倍（真图实测：整组口径 1968 条，实际只省 1250 条）。
    """
    primary_groups: set = set()
    alias_groups: set = set()
    saved_chars = 0
    saved_items = 0
    for entry in rows:
        role = entry.get("dedup_role")
        group_id = str(entry.get("group_id"))
        if role == "primary":
            primary_groups.add(group_id)
            continue
        if role != "alias":
            continue
        alias_groups.add(group_id)
        if _wanted(entry):
            saved_items += 1
            saved_chars += len(str(entry.get("original") or ""))
    return {
        "primary_groups": len(primary_groups),
        "alias_groups": len(alias_groups),
        "saved_chars": saved_chars,
        "saved_items": saved_items,
    }
