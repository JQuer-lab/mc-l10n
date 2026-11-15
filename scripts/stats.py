"""结构化计数（规格 4.7 / 3.3 / 3.6）。

* 计数口径键为 4.7 的固定 14 项，**外加** P1-1 拆出的两个待翻子口径
  （`todo_with_text` / `todo_empty`）与 B6 各一项，共 20 项
  （详见 `COUNT_KEYS` 的注释）；键白名单外的 key 直接报错（防拼写错误）。
* `to_dict()` 按阶段名分组，结构稳定：六个阶段恒定存在，键按白名单顺序输出，
  只列非零项；同一状态连续调用两次结果完全相同。
* `--only` 重放只记本次增量、不重复累加全量（3.6）：`bump()` 同时累加总量与
  待取的增量；`increments()` 取增量、`reset_increments()` 清增量，
  `reset()` 清空全部。增量语义由调用方控制，模块不自作判断。
"""

from __future__ import annotations

import datetime
import json
import pathlib
from typing import Dict, List, Mapping

#: 4.7 规定的计数口径键（顺序即输出顺序）。
#:
#: 增补 `todo_with_text` / `todo_empty`：紧随 `todo` 之后，
#: 语义是同一批 `todo` 条目的两个子集 —— 「有原文可翻」与「空槽（翻不出来）」。
#: 只用一个 `todo` 数会让「还剩多少要真花钱」虚高（真图里空槽可达上千条）。
#: 这两个键**不进** `manifest.counts`（4.6 的三键形态不动），只进 `stats.json`。
#:
#: 增补 `accepted_noop`：紧随 `written` 之后。写回层的两个轴必须分账 ——
#: `written` = 真实字节变更条数（唯一干净的覆盖率轴），`accepted_noop` = 译文与原文
#: 逐字相同、源文件零字节变更的条数。以前两者共用 `written`，真图 6,673 条空转被算成
#: 「已翻」（issue 13）。
COUNT_KEYS = (
    "entries",
    # 四槽全空的告示牌面不建条目，删掉多少面记在这里（不是删条目，别和
    # `entries` 对不上时误判为漏扫）。
    "skipped_empty_faces",
    "todo",
    "todo_with_text",
    "todo_empty",
    "accepted",
    "rejected",
    "unsupported",
    "translate_failed",
    "ref_mismatch",
    "syntax_bad",
    "capacity_rejected",
    # 同组既有 `rejected` 又有 `accepted`（写回不再连坐）的组数。
    "mixed_groups",
    "version_exempt",
    "written",
    "accepted_noop",
    "protected_skipped",
    "file_failed",
    "scan_failed",
    # 残留可见文本审计（独立于 entries 的第二条读档路径）判为「应翻」的条数。
    "audit_residual",
)

#: 六阶段名（0.3：实现状态一律登记为阶段名）。
PHASES = ("scan", "check", "translate", "validate", "write", "verify")

#: 计数键的**产出方**（M6 对账表：每个键至少有一个阶段写它，不得有死键）。
#: 同一键可被多个阶段写（如 `entries` 四个阶段都记），互不覆盖 —— 它们是各自阶段分组
#: 里的独立数字。本表是「谁负责写」的登记，不作为运行时校验（运行时校验只会让一次
#: 无关的改动炸掉整条流水线）。
COUNT_PRODUCERS: Dict[str, tuple] = {
    "entries": ("scan", "check", "validate", "verify"),
    "skipped_empty_faces": ("scan",),
    "todo": ("scan", "check", "verify"),
    "todo_with_text": ("scan", "check"),
    "todo_empty": ("scan", "check"),
    "accepted": ("validate",),
    "rejected": ("validate",),
    "unsupported": ("scan", "check", "verify"),
    "translate_failed": ("translate", "verify"),
    "ref_mismatch": ("write", "verify"),
    "syntax_bad": ("write", "verify"),
    "capacity_rejected": ("write", "verify"),
    # 组内混排只有 `write` 一个产出方（汇总口径，`verify` 不重算）
    "mixed_groups": ("write",),
    "version_exempt": ("scan", "verify"),
    "written": ("write", "verify"),
    # 零字节空转只有 `write` 一个产出方（`verify` 是只读验收，不重算这个轴）。
    "accepted_noop": ("write",),
    "protected_skipped": ("scan", "write", "verify"),
    "file_failed": ("write",),
    "scan_failed": ("scan", "check"),
    # 残留审计是 `verify` 的只读观测值
    "audit_residual": ("verify",),
}


class StatsError(Exception):
    """未知阶段名或未知计数键。"""


class Stats:
    """按阶段分组的计数器。"""

    __slots__ = ("_total", "_pending")

    def __init__(self) -> None:
        self._total: Dict[str, Dict[str, int]] = {phase: {} for phase in PHASES}
        self._pending: Dict[str, Dict[str, int]] = {phase: {} for phase in PHASES}

    @staticmethod
    def _check(phase: str, key: str) -> None:
        if phase not in PHASES:
            raise StatsError(f"未知阶段名 {phase!r}，合法阶段为 {list(PHASES)}")
        if key not in COUNT_KEYS:
            raise StatsError(f"未知计数键 {key!r}，合法键为 {list(COUNT_KEYS)}")

    def bump(self, phase: str, key: str, n: int = 1) -> None:
        """累加计数；同时记入增量（供 `--only` 只记本次增量）。"""
        self._check(phase, key)
        amount = int(n)
        self._total[phase][key] = self._total[phase].get(key, 0) + amount
        self._pending[phase][key] = self._pending[phase].get(key, 0) + amount

    def set(self, phase: str, key: str, n: int) -> None:
        """直接赋值（用于「覆盖率」类终值）；增量记为目标值与旧值之差。"""
        self._check(phase, key)
        value = int(n)
        previous = self._total[phase].get(key, 0)
        self._total[phase][key] = value
        self._pending[phase][key] = self._pending[phase].get(key, 0) + (value - previous)

    def get(self, phase: str, key: str) -> int:
        """取总量；未记过的键返回 0。"""
        self._check(phase, key)
        return self._total[phase].get(key, 0)

    @staticmethod
    def _dump(source: Dict[str, Dict[str, int]]) -> Dict[str, Dict[str, int]]:
        """按白名单顺序输出，只列非零项 —— **`verify.audit_residual` 例外，恒写**。

        残留审计是「第二条读档路径」的独立观测值，0 也是有意义的结论
        （= 读档路径与 `entries.json` 完全一致）。以前 0 被 `if ... .get(key)` 吃掉，
        `stats.json` 里整键消失，读的人分不清「这轮没跑审计」和「审了、结论是 0」。
        """
        dumped: Dict[str, Dict[str, int]] = {}
        for phase in PHASES:
            group = {key: source[phase][key] for key in COUNT_KEYS if source[phase].get(key)}
            if phase == "verify":
                group.setdefault("audit_residual", 0)
            dumped[phase] = group
        return dumped

    def to_dict(self) -> Dict[str, Dict[str, int]]:
        """按阶段名分组的全量计数（结构稳定，只列非零项）。"""
        return self._dump(self._total)

    def increments(self) -> Dict[str, Dict[str, int]]:
        """自上次 `reset_increments()` 起的增量（`--only` 重放只记增量）。"""
        return self._dump(self._pending)

    def reset(self) -> None:
        """清空全部计数与增量。"""
        self._total = {phase: {} for phase in PHASES}
        self._pending = {phase: {} for phase in PHASES}

    def reset_increments(self) -> None:
        """只清增量，保留总量。"""
        self._pending = {phase: {} for phase in PHASES}

    def __repr__(self) -> str:
        return f"Stats({self.to_dict()!r})"


#: / I-08 阶段快照文件名（`stats.<phase>.jsonl`，一行一次阶段收尾）。
#: 与 `stats.json` 并列放在产物目录里；**只追加、不覆盖**，用来比对「这一轮 vs 上一轮」
#: 各阶段计数的变化（`stats.json` 会被下一轮覆盖，历史留不下来）。
SNAPSHOT_TEMPLATE = "stats.{phase}.jsonl"


def snapshot(
    out_dir: pathlib.Path | str, phase: str, payload: Mapping[str, Mapping[str, int]]
) -> pathlib.Path:
    """阶段收尾追加一行：`{"at": ISO 时间, "phase": 阶段名, "counts": 全量计数}`。

    参数 `payload` 就是该阶段刚写进 `stats.json` 的那份合并结果（六阶段分组），所以一行
    里既有本阶段的结论，也能看到之前各阶段的数字 —— 比对两轮差异时不必再翻别的文件。

    写失败（只读产物目录 / 磁盘满）**不抛异常**：快照是诊断用的旁路产物，不该因为它
    写不进去就把一个已经跑完的阶段判失败。
    """
    target = pathlib.Path(out_dir) / SNAPSHOT_TEMPLATE.format(phase=phase)
    line = json.dumps(
        {
            "at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "phase": phase,
            "counts": {name: dict(group) for name, group in payload.items()},
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass
    return target
