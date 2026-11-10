"""存档指纹（P0-1）：登记「扫描读过哪些源文件、各自多大 / 何时改」，用于在闸门 4
之前用一句话点明「存档在扫描后被改过」。

## 为什么需要这个模块

真事故：`scan` 23:55 跑完，用户凌晨 00:16–00:20 开游戏跑了一局，`level.dat` /
`region/*.mca` / `entities/*.mca` / `scoreboard.dat` 全被重写。次日 `translate` 前置的
`check` 报 **1,159 条 `ref 不符`** —— 检测本身没错（闸门 4 确实报了），但用户看到的
是一屏条目级差异，得自己比 mtime 才能发现根因是「你开过游戏」。一场 20 分钟的扫描 +
翻译就这么废了。

所以这里做的是**把根因提前、并用一句话说清楚**：`scan` 结束时落一份
`fingerprint.json`，`check` 在**第 0 道**、`write` 在**动第一个文件之前**各比对一次。

## 口径（有意选择的取舍）

* **只登记「扫描真正读过的源文件」**：`sources.iter_sources()` 产出的那批（world 的
  `level.dat` / `*.mca` / `data/*.dat` / datapack 与资源包成员）。`screenshots/`、
  `icon.png` 这类压根不是输入，玩家截个图不该被拦。
* **只 stat，不读内容**：每条记 `(size, mtime_ns)`。真图 300+ 个 `.mca`，读一遍要几十秒，
  而「被游戏重写」一定会同时动 mtime；用 size 做二级证据足够定位。
* **排除 `session.lock`**：游戏每次进出世界都会重写它（内容是一把锁），比对它必然假漂移。
* **单文件输入（`root` 自己就是 zip / `.mcpack`）**：登记的是**这个归档**一条，`rel` 取
  文件名、基准目录取父目录（`_base_of`）—— 归档被换掉时包内所有条目一起失效，这才是
  最小且可 stat 的粒度。
* **`digest` 只是给人看 / 做快速判等的摘要**：真正的差异清单来自逐条比对。

## 落盘形态（`<work>/<图名>_<hash>/fingerprint.json`）

```json
{"schema": 1, "taken_at": "2026-11-10T12:42:32+08:00", "stage": "scanned",
 "digest": "<sha256>", "count": 313, "files": {"level.dat": [1234, 1762...]}}
```

就这六项，**不加别的**；也**不往 `manifest.json` 塞键**（4.6 的 manifest 结构是冻结的）。
"""

from __future__ import annotations

import datetime
import hashlib
import json
import pathlib
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import sources

#: 指纹文件自己的 schema 版本（与 `manifest.schema` 无关，独立演进）。
SCHEMA = 1
#: 文件名（放在产物目录里，与 `entries.json` / `manifest.json` 同级）。
FILE_NAME = "fingerprint.json"

#: `stage` 的两个取值：扫描后 / 写回后。
STAGE_SCANNED = "scanned"
STAGE_WRITTEN = "written"

#: 游戏每次进出世界都会重写它，比对它必然假漂移 ⇒ 一律不登记。
IGNORED_NAMES = frozenset({"session.lock"})

#: 一句话里最多列几行具体文件，超出写「另有 N 个」。
MAX_LISTED = 5

#: 比对结论的三个状态。
STATUS_OK = "ok"
STATUS_MISSING = "missing"
STATUS_DRIFT = "drift"


class FingerprintError(Exception):
    """指纹算不出来（输入清点失败 / 落盘失败）。"""


# --------------------------------------------------------------------------
# 清点与摘要
# --------------------------------------------------------------------------


def _base_of(target: pathlib.Path) -> pathlib.Path:
    """`rel` 相对谁：目录输入就是它自己；**文件输入（`.mcpack` / zip）是它的父目录**。

    单文件输入时 `root` 本身就是那个归档，`root / rel` 会拼出一个不存在的路径
    （`Pack.zip/Pack.zip`）⇒ 比对侧必然报「缺失」。所以统一从这里取基准目录。
    """
    return target.parent if target.is_file() else target


def resolve(root: str | pathlib.Path) -> Dict[str, pathlib.Path]:
    """`rel → 磁盘上的那个文件`，只含**扫描真正会读**的源文件（字典序由调用方排序）。

    zip 内条目归到它所在的那个归档（`container`）：归档被换了，包里所有条目一起失效，
    而我们要 stat 的只能是一个真实存在的文件。

    单文件输入（`root` 自己就是 zip）⇒ `rel` 就是文件名，基准目录是父目录（`_base_of`），
    这样同一份输入仍有稳定且能被 stat 到的键。
    """
    target = pathlib.Path(root)
    base = _base_of(target)
    table: Dict[str, pathlib.Path] = {}
    try:
        for source in sources.iter_sources(root):
            path = source.container if source.container is not None else source.abs_path
            try:
                rel = path.relative_to(base).as_posix()
            except ValueError:
                rel = path.name
            if rel.rsplit("/", 1)[-1] in IGNORED_NAMES:
                continue
            table[rel] = path
    except sources.SourcesError as exc:
        raise FingerprintError(str(exc)) from exc
    return table


def digest_of(files: Mapping[str, Sequence[int]]) -> str:
    """`sha256(按 rel 排序的 "rel\\0size\\0mtime_ns")`；口径固定，跨机器可复算。"""
    digest = hashlib.sha256()
    for rel in sorted(files):
        value = files[rel]
        digest.update(f"{rel}\0{int(value[0])}\0{int(value[1])}".encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _now() -> str:
    """本地时区、秒级 ISO8601（例：`2026-11-10T12:42:32+08:00`）。"""
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _stat_of(path: pathlib.Path) -> Optional[List[int]]:
    try:
        info = path.stat()
    except OSError:
        return None
    return [int(info.st_size), int(info.st_mtime_ns)]


def take(root: str | pathlib.Path, *, stage: str = STAGE_SCANNED) -> dict:
    """当场拍一份指纹（`os.stat` 一遍，不读内容）。"""
    table = resolve(root)
    files: Dict[str, List[int]] = {}
    for rel in sorted(table):
        value = _stat_of(table[rel])
        if value is None:
            # 源在清点与 stat 之间被删了：登记不了就跳过 —— 「缺失」由比对侧发现，
            # 这里硬报错反而会把 scan 打断在一个不该断的地方。
            continue
        files[rel] = value
    return {
        "schema": SCHEMA,
        "taken_at": _now(),
        "stage": str(stage),
        "digest": digest_of(files),
        "count": len(files),
        "files": files,
    }


def write(
    out_dir: str | pathlib.Path,
    root: str | pathlib.Path,
    *,
    stage: str = STAGE_SCANNED,
) -> dict:
    """拍一份指纹并落盘到 `out_dir/fingerprint.json`；返回写下的那份。"""
    payload = take(root, stage=stage)
    path = pathlib.Path(out_dir) / FILE_NAME
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except OSError as exc:
        raise FingerprintError(f"指纹无法落盘 {path}: {exc}") from exc
    return payload


def load(out_dir: str | pathlib.Path) -> Optional[dict]:
    """读已登记的指纹；不存在 / 损坏 / schema 不符 ⇒ `None`（调用方按「缺失」处理）。"""
    path = pathlib.Path(out_dir) / FILE_NAME
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, Mapping):
        return None
    if payload.get("schema") != SCHEMA:
        return None
    files = payload.get("files")
    if not isinstance(files, Mapping):
        return None
    return dict(payload)


# --------------------------------------------------------------------------
# 比对
# --------------------------------------------------------------------------


def compare(root: str | pathlib.Path, recorded: Mapping[str, object]) -> dict:
    """拿登记过的 relpath 逐个 `os.stat` 与快照比对。

    **只比登记过的 rel**：新增文件不参与（扫描后新写出来的文件不会让旧 `ref` 失效），
    删掉算「缺失」。返回：

    ```
    {"checked": 313, "changed": [{"rel","old_time","new_time","old_size","new_size"}],
     "missing": [rel, ...], "taken_at": "...", "count": 313}
    ```
    """
    target = pathlib.Path(root)
    base = _base_of(target)
    files = recorded.get("files") if isinstance(recorded.get("files"), Mapping) else {}
    changed: List[dict] = []
    missing: List[str] = []
    for rel in sorted(dict(files)):
        value = files[rel]  # type: ignore[index]
        try:
            old_size, old_mtime = int(value[0]), int(value[1])  # type: ignore[index]
        except (TypeError, ValueError, IndexError):
            continue
        current = _stat_of(base / rel)
        if current is None:
            missing.append(rel)
            continue
        if current[0] == old_size and current[1] == old_mtime:
            continue
        changed.append(
            {
                "rel": rel,
                "old_time": old_mtime,
                "new_time": current[1],
                "old_size": old_size,
                "new_size": current[0],
            }
        )
    return {
        "checked": len(files),
        "changed": changed,
        "missing": missing,
        "taken_at": str(recorded.get("taken_at") or ""),
        "count": int(recorded.get("count") or len(files)),
    }


def drift(
    root: str | pathlib.Path, out_dir: str | pathlib.Path
) -> dict:
    """`{"status", "recorded", "report"}`；`status` 取 `ok` / `missing` / `drift`。

    三态语义（`check` 与 `write` 共用，保证两边口径一字不差）：

    * `missing`：没有 `fingerprint.json`（老产物）⇒ **不拦**，只提示建议重跑 scan；
    * `ok`：`digest` 一致 ⇒ 静默通过；
    * `drift`：有差异 ⇒ 调用方拦。
    """
    recorded = load(out_dir)
    if recorded is None:
        return {"status": STATUS_MISSING, "recorded": None, "report": None}
    report = compare(root, recorded)
    status = STATUS_DRIFT if (report["changed"] or report["missing"]) else STATUS_OK
    return {"status": status, "recorded": recorded, "report": report}


# --------------------------------------------------------------------------
# 文案
# --------------------------------------------------------------------------


def _clock(mtime_ns: int) -> str:
    moment = datetime.datetime.fromtimestamp(mtime_ns / 1e9)
    return moment.strftime("%m-%d %H:%M:%S")


def _stamp(taken_at: str) -> str:
    """`2026-11-10T12:42:32+08:00` → `2026-11-10 12:42:32`（人读）。"""
    text = str(taken_at or "")
    if "T" not in text:
        return text or "（未知时间）"
    head, _, tail = text.partition("T")
    return f"{head} {tail[:8]}"


def summary(report: Mapping[str, object]) -> str:
    """「一致」时的一行 —— `check` 拿它做信息项，报告里要能证明检测**真的跑了**。"""
    return (
        f"存档指纹一致：{int(report.get('checked') or 0)} 个源文件的 size/mtime 与 "
        f"{_stamp(str(report.get('taken_at') or ''))} 的快照相同，扫描后存档未被改动"
    )


def missing_note() -> str:
    """「指纹缺失」（老产物）时的统一说法。

    `check` 与 `write` **共用这一句**（I8）：一处说「跳过检测」、一处说「照常放行」，
    措辞若各写一份，早晚会一边说拦一边说放。两种处置都是**放行**，只是必须说出来 ——
    静默失效比误拦更难查（旧产物会一直存在）。
    """
    return (
        "存档指纹缺失（本产物由旧版 scan 生成），跳过「存档在扫描后被改写」检测；"
        "建议重跑 scan 以启用该检测"
    )


def describe(report: Mapping[str, object]) -> List[str]:
    """把比对结果写成一段人话（`check` 与 `write` 用同一份，避免两处文案漂移）。

    形如：

    ```
    第0道：存档在扫描后被修改 —— 可能是扫描后运行过游戏。
    变更 3 / 缺失 0（对照 2026-11-10 12:42:32 的快照）：
      level.dat                    11-10 00:16:22 → 11-10 00:19:58（大小 1184 → 1207）
      dimensions/minecraft/overworld/region/r.1.-2.mca   11-09 23:50:11 → 11-10 00:20:03
    另有 2 个（共 5 个）
    已译内容仍在 cache.sqlite，重扫后会自动复用；请先关闭游戏再重跑 scan。
    ```
    """
    changed = list(report.get("changed") or [])  # type: ignore[arg-type]
    missing = list(report.get("missing") or [])  # type: ignore[arg-type]
    total = len(changed) + len(missing)
    lines = [
        "第0道：存档在扫描后被修改 —— 可能是扫描后运行过游戏。",
        f"变更 {len(changed)} / 缺失 {len(missing)}"
        f"（对照 {_stamp(str(report.get('taken_at') or ''))} 的快照）：",
    ]
    shown = 0
    for item in changed[:MAX_LISTED]:
        rel = str(item.get("rel") or "")
        size_from = int(item.get("old_size") or 0)
        size_to = int(item.get("new_size") or 0)
        detail = (
            f"{_clock(int(item.get('old_time') or 0))} → {_clock(int(item.get('new_time') or 0))}"
        )
        if size_from != size_to:
            detail += f"（大小 {size_from} → {size_to}）"
        lines.append(f"  {rel:<52}{detail}")
        shown += 1
    for rel in missing[: max(0, MAX_LISTED - shown)]:
        lines.append(f"  {rel:<52}已在磁盘上找不到（登记时还在）")
        shown += 1
    if total > shown:
        lines.append(f"  另有 {total - shown} 个（共 {total} 个）")
    lines.append("已译内容仍在 cache.sqlite，重扫后会自动复用；请先关闭游戏再重跑 scan。")
    return lines


def block_text(report: Mapping[str, object]) -> str:
    """`describe()` 的多行块（放进一个 gap item / 一条 message 里，保持竖排原样）。"""
    return "\n".join(describe(report))


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------

_CASES: List = []


def _case(fn):
    _CASES.append(fn)
    return fn


def _make_tree(base: pathlib.Path) -> pathlib.Path:
    """最小 world：level.dat + 一个 region + 一个 datapack 函数 + 一个 session.lock。"""
    root = base / "world"
    (root / "region").mkdir(parents=True, exist_ok=True)
    (root / "level.dat").write_bytes(b"level")
    (root / "region" / "r.0.0.mca").write_bytes(b"a")
    (root / "session.lock").write_bytes(b"lock")
    function = root / "datapacks" / "demo" / "data" / "demo" / "function"
    function.mkdir(parents=True, exist_ok=True)
    (function / "main.mcfunction").write_text("say hi\n", encoding="utf-8")
    (root / "datapacks" / "demo" / "pack.mcmeta").write_text('{"pack":{}}', encoding="utf-8")
    return root


@_case
def case_fingerprint_shape() -> None:
    """六项、`count == len(files)`、`digest` 是 64 位 hex、`session.lock` 不登记。"""
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        root = _make_tree(pathlib.Path(tmpdir))
        payload = take(root)
        assert set(payload) == {"schema", "taken_at", "stage", "digest", "count", "files"}, (
            f"指纹只该有六项: {sorted(payload)}"
        )
        assert payload["schema"] == SCHEMA
        assert payload["stage"] == STAGE_SCANNED
        assert payload["count"] == len(payload["files"])
        assert len(payload["digest"]) == 64 and all(
            ch in "0123456789abcdef" for ch in payload["digest"]
        ), "digest 必须是 sha256 hex"
        assert "session.lock" not in payload["files"], "session.lock 不得登记（假漂移）"
        assert "level.dat" in payload["files"], "扫描读过的文件必须登记"


@_case
def case_fingerprint_drift_and_missing() -> None:
    """改大小 ⇒ drift；删文件 ⇒ missing；新增文件 与 改 session.lock ⇒ 都不算 drift。"""
    import os
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        root = _make_tree(pathlib.Path(tmpdir))
        out_dir = pathlib.Path(tmpdir) / "out"
        out_dir.mkdir()
        recorded = write(out_dir, root)
        assert drift(root, out_dir)["status"] == STATUS_OK, "刚拍完就该一致"

        # 新增文件 / 改 session.lock：都不该漂移
        (root / "screenshots").mkdir()
        (root / "screenshots" / "a.png").write_bytes(b"png")
        os.utime(root / "session.lock", (1, 1))
        assert drift(root, out_dir)["status"] == STATUS_OK, "新增文件与 session.lock 不算漂移"

        # 改源文件大小 ⇒ 变更
        (root / "level.dat").write_bytes(b"level-changed")
        result = drift(root, out_dir)
        assert result["status"] == STATUS_DRIFT, "源被改必须报 drift"
        assert result["report"]["changed"], "必须列出变更"
        assert result["report"]["changed"][0]["rel"] == "level.dat"
        assert "level.dat" in block_text(result["report"]), "文案里必须出现文件名"

        # 删源文件 ⇒ 缺失
        (root / "region" / "r.0.0.mca").unlink()
        result = drift(root, out_dir)
        assert result["status"] == STATUS_DRIFT
        assert "region/r.0.0.mca" in result["report"]["missing"], "删掉的源要报缺失"

        # 指纹文件丢掉 ⇒ missing（不拦）
        (out_dir / FILE_NAME).unlink()
        assert drift(root, out_dir)["status"] == STATUS_MISSING


@_case
def case_fingerprint_written_stage_refresh() -> None:
    """`write(stage="written")` 后 digest 必须变（否则第二次 write 会被自己拦下）。"""
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        root = _make_tree(pathlib.Path(tmpdir))
        out_dir = pathlib.Path(tmpdir) / "out"
        out_dir.mkdir()
        first = write(out_dir, root)
        (root / "level.dat").write_bytes(b"level-written")
        second = write(out_dir, root, stage=STAGE_WRITTEN)
        assert second["stage"] == STAGE_WRITTEN
        assert second["digest"] != first["digest"], "内容变了 digest 必须变"
        assert drift(root, out_dir)["status"] == STATUS_OK, "刷新后不该再报漂移"


@_case
def case_fingerprint_file_root() -> None:
    """单文件输入（`root` 自己就是 zip）：登记归档一条，且比对能 stat 到它。"""
    import tempfile
    import zipfile

    with tempfile.TemporaryDirectory() as tmpdir:
        base = pathlib.Path(tmpdir)
        pack = base / "Demo.zip"
        with zipfile.ZipFile(pack, "w") as archive:
            archive.writestr("pack.mcmeta", '{"pack":{"min_format":121,"max_format":121}}')
            archive.writestr("data/demo/function/main.mcfunction", "say hi\n")
        out_dir = base / "out"
        out_dir.mkdir()
        recorded = write(out_dir, pack)
        assert list(recorded["files"]) == ["Demo.zip"], (
            f"单文件输入只该登记归档本身: {sorted(recorded['files'])}"
        )
        assert drift(pack, out_dir)["status"] == STATUS_OK, "文件输入的 rel 必须能被 stat 到"
        pack.write_bytes(pack.read_bytes() + b"\0")
        result = drift(pack, out_dir)
        assert result["status"] == STATUS_DRIFT, "归档被换掉必须报漂移"
        assert result["report"]["changed"][0]["rel"] == "Demo.zip"


def selftest() -> None:
    for case in _CASES:
        try:
            case()
        except AssertionError as exc:
            raise AssertionError(f"{case.__name__}: {exc}") from exc
        except Exception as exc:  # noqa: BLE001 - 自测需把任何异常转成失败原因
            raise AssertionError(f"{case.__name__}: {exc!r}") from exc


def _main() -> int:
    import sys

    if "--selftest" not in sys.argv:
        print(__doc__)
        return 0
    try:
        selftest()
    except AssertionError as exc:
        print(f"FAIL fingerprint: {exc}")
        return 1
    print(f"PASS fingerprint ({len(_CASES)} cases)")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
