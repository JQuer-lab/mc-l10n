"""结构化计数。

* 计数口径键为固定 23 项，含 `scan` 拆出的两个待翻子口径（`todo_with_text` /
  `todo_empty`）、验收段的三个恒写观测值（`audit_residual` / `rejects_now` /
  `stale_rejects`）与逐本完整性缺口（`book_gaps`）；详见 `COUNT_KEYS` 的注释。
  键白名单外的 key 直接报错（防拼写错误）。
* `to_dict()` 按阶段名分组，结构稳定：六个阶段恒定存在，键按白名单顺序输出，
  只列非零项；同一状态连续调用两次结果完全相同。
* `--only` 重放只记本次增量、不重复累加全量：`bump()` 同时累加总量与
  待取的增量；`increments()` 取增量、`reset_increments()` 清增量，
  `reset()` 清空全部。增量语义由调用方控制，模块不自作判断。
* `merge()` 是 `stats.json` 的**唯一写入口**：只替换自己那一段、其余段原样保留，
  段内恒写 `ran_at`（区分「没跑」与「跑了、零计数」）。
"""

from __future__ import annotations

import datetime
import json
import pathlib
from typing import Dict, Mapping

import sources

#: 规定的计数口径键（顺序即输出顺序）。
#:
#: 增补 `todo_with_text` / `todo_empty`：紧随 `todo` 之后，
#: 语义是同一批 `todo` 条目的两个子集 —— 「有原文可翻」与「空槽（翻不出来）」。
#: 只用一个 `todo` 数会让「还剩多少要真花钱」虚高（实测里空槽可达上千条）。
#: 这两个键**不进** `manifest.counts`（三键形态不动），只进 `stats.json`。
#:
#: 增补 `accepted_noop`：紧随 `written` 之后。写回层的两个轴必须分账 ——
#: `written` = 真实字节变更条数（唯一干净的覆盖率轴），`accepted_noop` = 译文与原文
#: 逐字相同、源文件零字节变更的条数。以前两者共用 `written`，实测 6,673 条空转被算成
#: 「已翻」。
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
    # 验收门：`rejects.json` 里**此刻仍然成立**的拒收行数（非 0 即不达标）。
    "rejects_now",
    # 已过期（条目已改判 / 已落盘）的拒收行数 —— 只作诊断，不参与判定。
    "stale_rejects",
    # 拆页写回后逐本拼回的缺口数（「绝不丢字」的直接判据，`verify` 的只读观测值）。
    # `check` 的闸门凭据要读它：缺口 > 0 说明上一轮写回有问题，凭据必须作废。
    "book_gaps",
)

#: 六阶段名（实现状态一律登记为阶段名）。
PHASES = ("scan", "check", "translate", "validate", "write", "verify")

#: 计数键的**产出方**（对账表：每个键至少有一个阶段写它，不得有死键）。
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
    "capacity_rejected": ("write", "verify", "validate"),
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
    # 两条拒收轴同样只在验收段观测：`rejects_now` 是门，`stale_rejects` 是诊断
    "rejects_now": ("verify",),
    "stale_rejects": ("verify",),
    # 逐本完整性缺口同样只在验收段观测（报告的书本段）。
    "book_gaps": ("verify",),
}

#: `stats.json` 里**恒写**的键（0 也是有意义的结论，不能因为「没值」就整键消失）：
#: 阶段 → 键。读的人要能分清「这轮没跑」与「跑了、结论是 0」。
ALWAYS_WRITTEN: Dict[str, tuple] = {
    "verify": ("audit_residual", "rejects_now", "stale_rejects"),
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
    def _dump(source: Dict[str, Dict[str, int]], *, always: bool = False) -> Dict[str, Dict[str, int]]:
        """按白名单顺序输出，只列非零项 —— `ALWAYS_WRITTEN` 里的键例外，恒写。

        这三个键都是「第二条读档路径」的独立观测值，0 也是有意义的结论
        （= 读档结果与 `entries.json` 完全一致、没有成立的拒收行）。以前 0 被
        `if ... .get(key)` 吃掉，`stats.json` 里整键消失，读的人分不清「这轮没跑」
        和「跑了、结论是 0」。`increments()` 不走恒写分支 —— 增量视图塞零值只会让
        调用方以为「这次跑出来了 0」。
        """
        dumped: Dict[str, Dict[str, int]] = {}
        for phase in PHASES:
            group = {key: source[phase][key] for key in COUNT_KEYS if source[phase].get(key)}
            if always:
                for key in ALWAYS_WRITTEN.get(phase, ()):
                    group.setdefault(key, 0)
            dumped[phase] = group
        return dumped

    def to_dict(self) -> Dict[str, Dict[str, int]]:
        """按阶段名分组的全量计数（结构稳定，只列非零项，恒写键除外）。"""
        return self._dump(self._total, always=True)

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


#: 阶段快照文件名（`stats.<phase>.jsonl`，一行一次阶段收尾）。
#: 与 `stats.json` 并列放在产物目录里；**只追加、不覆盖**，用来比对「这一轮 vs 上一轮」
#: 各阶段计数的变化（`stats.json` 会被下一轮覆盖，历史留不下来）。
SNAPSHOT_TEMPLATE = "stats.{phase}.jsonl"

#: `stats.json` 的文件名（六阶段合并视图，唯一写入口是 `merge()`）。
STATS_FILE = "stats.json"

#: 段内时间戳键：**不是**计数键（绝不进 `COUNT_KEYS`），只为区分「没跑」与「跑了、零计」
#: 而存在。`stats.json` 的每个段都恒有它。
RAN_AT_KEY = "ran_at"

#: 段内耗时键（秒，保留 1 位小数）：与 `ran_at` 同级，同样**不是**计数键。
#: 为什么单列：以前只有 `ran_at`，阶段耗时只能靠相邻两段相减 —— 中间插了别的阶段
#: 就减错，跨轮对比更是无从下手（实测 44 分钟的图里 `check` 占 42%，却是翻 `at`
#: 才发现）。它是诊断量，不进任何判定。
ELAPSED_KEY = "elapsed"


def read_payload(out_dir: pathlib.Path | str) -> Dict[str, Dict[str, object]]:
    """读 `stats.json` 的六阶段结构；缺 / 坏 / 结构不对一律按空结构（不猜、不抛）。

    只认六个阶段名：文件里若混进别的顶层键（老版本残留、手工编辑），读时丢掉 ——
    `stats.json` 的结构是封闭的，留着会让 `snapshot()` 与报告读到的形状不稳定。

    **`stats.json` 是派生文件**（唯一真相源是 `stats.<阶段>.jsonl` 的末行）：
    文件缺失或被删时，回落读最近一次快照的 `counts` 段重建 —— 否则「删了 stats.json」
    会让报告丢掉全部计数。
    """
    path = pathlib.Path(out_dir) / STATS_FILE
    raw: object = None
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = None
    if not isinstance(raw, dict):
        raw = _payload_from_latest_snapshot(out_dir)
    source = raw if isinstance(raw, dict) else {}
    groups: Dict[str, Dict[str, object]] = {}
    for phase in PHASES:
        group = source.get(phase)
        groups[phase] = dict(group) if isinstance(group, dict) else {}
    return groups


def _snapshot_files(out_dir: pathlib.Path) -> list:
    """`stats.<阶段>.jsonl` 的路径表（按 `PHASES` 顺序）。"""
    return [pathlib.Path(out_dir) / SNAPSHOT_TEMPLATE.format(phase=phase) for phase in PHASES]


def _payload_from_latest_snapshot(out_dir: pathlib.Path | str) -> Dict[str, object]:
    """从**最新一条**快照记录的 `counts` 重建六阶段结构（`stats.json` 缺失时的回落路径）。

    每行形如 `{"at":…, "phase":"scan", "counts": {六个阶段名 → 计数段}}` ——
    一行的 `counts` 就是写它那一刻的整份 `stats.json`。所以重建的正确口径是
    **在所有阶段文件的所有行里挑 `at` 最新的那一行**，整份取走它的 `counts`。

    **不能按 `PHASES` 顺序逐个文件「先到先得」**：`scan` 的末行虽然最旧，但它的
    `counts` 里也带着（当时为空的）`check`/`translate` 等段，先填进去就把后面
    `check.jsonl` 末行里的真实数字永久挡住了 —— 实测 `scan` 先跑时 `check` 段
    会被读成 `{}`，报告里整段计数消失。

    **也不能只取 `counts[phase]`** —— `stats.json` 的语义是「六阶段合并视图」，
    只拿本阶段会让其他阶段的计数全部丢失。
    """
    newest: Dict[str, object] | None = None
    newest_rank = -1
    order = {name: idx for idx, name in enumerate(PHASES)}
    for path in _snapshot_files(pathlib.Path(out_dir)):
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            counts = record.get("counts")
            if not isinstance(counts, dict):
                continue
            # `at` 是秒级 ISO 定宽串（字典序即时间序）。秒内并列无法靠它分先后，
            # 用阶段序号兜底 —— 同一次运行里 scan < check < … < verify 是固定顺序，
            # 序号大的必然是后跑的。取「更大的那行」才能拿到最新视图。
            at = str(record.get("at") or "")
            rank = (at, order.get(str(record.get("phase") or ""), -1))
            if newest is None or rank > newest_rank:
                newest, newest_rank = counts, rank
            break
    if newest is None:
        return {}
    return {str(k): dict(v) for k, v in newest.items() if isinstance(v, dict)}


def merge(
    out_dir: pathlib.Path | str,
    phase: str,
    counts: Mapping[str, object],
    extra: Mapping[str, object] | None = None,
    elapsed: float | None = None,
) -> Dict[str, Dict[str, object]]:
    """把 `phase` 段并进 `stats.json`：**只替换自己那一段**，其余段原样保留。

    以前各阶段各自「读旧文件 → 覆盖自己那段 → 写回」，其中 `scan` 是直接
    `to_dict()` **整体覆盖** —— 一轮重扫就把上一轮的 `validate` / `write` / `verify`
    抹掉了，报告读到的 `stats.json` 只剩 scan 一段。改成单一写入口后不会再漏。

    * `counts`：本阶段计数（通常就是 `Stats().to_dict()[phase]`），只列非零键；
    * `extra`：阶段内附加计数（`carried_override` 这类不在 `COUNT_KEYS` 里的键）——
      与 `counts` 分开是为了明示「它们不经 `Stats` 的白名单校验」；
    * `elapsed`：本阶段墙钟秒数，写成段内的 `elapsed`（与 `ran_at` 同级，**不是计数键**）。
      不走 `extra` 是因为 `extra` 一律 `int()` 取整 —— 3.6 秒会被压成 3，跨阶段相加就漂了；
    * 段内**恒写** `ran_at`（UTC ISO 秒级）：零计数的段也是 `{"ran_at": ...}` 而不是
      `{}`，读的人才能分清「这轮没跑」与「跑了、零失败」；
    * `verify.audit_residual` 等 `ALWAYS_WRITTEN` 里的键与 `Stats._dump()` 同口径恒写
      （0 是有意义的结论）。

    返回整份六阶段 payload，调用方直接交给 `snapshot()`。

    **本函数不落盘**：`stats.json` 的**唯一写入口是 `snapshot()`**。以前这里写一次、
    `snapshot()` 再把同一份 payload 追加进 jsonl —— 两份内容相同，却有两个真相源，
    且 `stats.json` 是整份覆盖、非原子（写一半被中断就留下坏 JSON）。现在它只算不写，
    `snapshot()` 追加 jsonl 后从末行物化 `stats.json`（派生视图，删了能重建）。
    """
    if phase not in PHASES:
        raise StatsError(f"未知阶段名 {phase!r}，合法阶段为 {list(PHASES)}")
    groups = read_payload(out_dir)
    group: Dict[str, object] = {
        key: int(value) for key, value in counts.items() if value
    }
    for key, value in (extra or {}).items():
        if value:
            group[str(key)] = int(value)
    for key in ALWAYS_WRITTEN.get(phase, ()):
        group.setdefault(key, 0)
    if elapsed is not None:
        group[ELAPSED_KEY] = round(float(elapsed), 1)
    group[RAN_AT_KEY] = datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="seconds"
    )
    groups[phase] = group
    return groups


def snapshot(
    out_dir: pathlib.Path | str, phase: str, payload: Mapping[str, Mapping[str, object]]
) -> pathlib.Path:
    """阶段收尾追加一行：`{"at": ISO 时间, "phase": 阶段名, "counts": 全量计数}`，
    然后从这一行**物化** `stats.json`（它是派生视图，不是第二个真相源）。

    参数 `payload` 就是该阶段刚算出的合并结果（六阶段分组），所以一行里既有本阶段的
    结论，也能看到之前各阶段的数字 —— 比对两轮差异时不必再翻别的文件。

    写失败（只读产物目录 / 磁盘满）**不抛异常**：快照是诊断用的旁路产物，不该因为它
    写不进去就把一个已经跑完的阶段判失败。`stats.json` 的物化同理 —— 它随时能从
    jsonl 末行重建（见 `read_payload()`）。

    ## 为什么改成「jsonl 唯一真相源」

    以前 `merge()` 写 `stats.json`、`snapshot()` 再追加 jsonl，同一份 payload 存两次；
    而 `stats.json` 是整份覆盖的裸写，中断就留下坏 JSON。现在只有 jsonl 是真相，
    `stats.json` 由它物化，删了也能从末行还原。
    """
    target = pathlib.Path(out_dir) / SNAPSHOT_TEMPLATE.format(phase=phase)
    line = json.dumps(
        {
            # 微秒精度：`read_payload()` 靠这一列挑「最新一条记录」重建 `stats.json`，
            # 秒级精度下同一秒内的两次阶段收尾无法分先后（实测 `scan` 与 `check`
            # 常落在同一秒），只能退化成按阶段序号猜 —— 乱序跑就会猜错。
            "at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds"),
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
    else:
        _materialize(out_dir, payload)
    return target


def elapsed_history(out_dir: pathlib.Path | str, phase: str) -> dict:
    """某阶段**历次运行**的耗时汇总：`{"total", "runs", "last"}`。

    为什么不读 `stats.json`：它按阶段只留**最后一次**（`merge()` 只替换自己那段），
    把它当合计就是拿末次冒充累计 —— 实测 `check` 的真实累计 438.9 s 被印成 82.8 s，
    低报 5.3 倍，而「慢在哪」这个问题恰恰要累计。真相在 `stats.<阶段>.jsonl`：
    每一行的 `counts[phase].elapsed` 就是那一次运行的墙钟秒数。

    缺 `elapsed` 的行（旧产物）不计入累计，但**仍算一次运行** —— 次数回答「跑了几轮」，
    与「有几轮记了耗时」是两件事。
    """
    path = pathlib.Path(out_dir) / SNAPSHOT_TEMPLATE.format(phase=phase)
    total = 0.0
    runs = 0
    last = ""
    if not path.is_file():
        return {"total": total, "runs": runs, "last": last}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {"total": total, "runs": runs, "last": last}
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        group = (record.get("counts") or {}).get(phase)
        if not isinstance(group, dict):
            continue
        runs += 1
        value = group.get(ELAPSED_KEY)
        if isinstance(value, (int, float)):
            total += float(value)
        last = str(group.get(RAN_AT_KEY) or last or "")
    return {"total": total, "runs": runs, "last": last}


def _materialize(
    out_dir: pathlib.Path | str, payload: Mapping[str, Mapping[str, object]]
) -> None:
    """把 payload 物化成 `stats.json`（派生文件；写失败静默）。

    走 `sources.atomic_write_text()`：这份文件被 `report` / `cli` 当输入读，写一半等于
    把「各阶段计数」换成假值。紧凑写（无缩进）—— 它也是机器读的中间产物。
    """
    path = pathlib.Path(out_dir) / STATS_FILE
    text = json.dumps(
        {name: dict(group) for name, group in payload.items()},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        sources.atomic_write_text(path, text + "\n")
    except OSError:
        pass
