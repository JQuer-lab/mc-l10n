"""`check` 阶段：5.5 的七道闸门（翻译前覆盖闸门）+ P0-1 的第 0 道。

**第 0 道（P0-1）先跑、先报**：存档在 `scan` 之后有没有被改过。真事故里 `scan` 23:55
跑完，用户凌晨开游戏跑了一局，`level.dat` / `region/*.mca` / `entities/*.mca` /
`scoreboard.dat` 全被重写，次日 `check` 报 **1,159 条 `ref 不符`** —— 检测没错，但一屏
条目级差异里没人看得出根因是「你开过游戏」。第 0 道用**一句话**把这个根因摆在最前面，
后面那 1,159 条自然就读成「后果」而不是「谜题」。

三态（口径见 `fingerprint.drift()`，与 `write` 侧共用同一份判定，不各写一套）：

* 指纹缺失（老产物）⇒ 只 `_note` 一句「跳过检测、建议重跑 scan」，**不拦**；
* 一致 ⇒ **静默**（没有消息就是好消息）；
* 有差异 ⇒ `_fail` 一段竖排清单（最多 5 个文件，超出「另有 N 个」），**不列条目 uid**。

七道闸门**全部跑完再汇总**（不第一道失败就 return），缺口清单一一次给全：

1. `unsupported` 清单为空；
2. `census` 无表外前缀；
3. `registry.selftest()` 双向断言通过；
4. **重建器往返自检**：按 `group_id` 聚合已认领条目（`loc != null`），每组构造
   「组内全部槽取 `original`（**已写回的条目取真实译文**，见 `_rebuild_copy`）」的
   临时副本，调用 `apply.plan_file()` **一次**，
   比对**载荷层**是否与源逐字节相同；`.mca` 只校验**本次有条目参与的 chunk**；
5. `glossary.tsv` 存在且格式合法（允许显式空文件），写 `manifest.glossary_hash`；
6. `overrides.tsv` 格式合法 + 能反查到 `uid` + `ref` 一致，写 `manifest.overrides_hash`；
7. `manifest.scan_failures` 为空。

**第 4 道的前提：源还没被改写。** 它靠 `ref` 与**当前源**比对来证明「定位 + 重建」忠实，
所以必须在 `write` **之前**跑。`write` 之后源里已经是中文，`ref` 必然不符，本道会以
`源已被改写（ref 不符）…请重跑 scan 后再 check` 报出 —— 那是**顺序错了**，不是重建器坏了：
先 `scan`（重取 `ref`）再 `check`。

职责边界：

* `gate()` **纯只读**：不落盘、不改 `entries.json`，测试可直接调；
* `run()` = `gate()` + 落盘（`gate` / 三个 hash / `empty_input` / `stage`、
  `stats.check`、`report.md` 缺口清单段）；
* **只有 `check` 能写** `gate` / `glossary_hash` / `overrides_hash` / `registry_hash` /
  `empty_input`；其余 `manifest` 键一律不碰。

**容器字节不参与第 4 道比对**（8.2 / 8.3 / 5.5 #4）：`.mca` 首部会被 `region.rebuild`
重排、chunk 按统一 zlib 6 重压，`.dat` 的 gzip 级别与 `mtime` 由我们固定，源文件不可能
满足这些参数 —— 比容器字节只会得到「必然不等」的假阴性。因此比的是 **NBT 载荷**
（`nbt.dump(nbt.parse(payload))` 与源载荷逐字节相同）与 **文本载体的整行**。

自测：`python scripts/check.py`，全过打印 `PASS check (n cases)` 并以 0 退出。
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys
import tempfile
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple

import apply
import classify
import cmdkit
import entries
import fingerprint
import glossary
import nbt
import packs
import region
import registry
import report
import scan
import sources
import stats as stats_mod

#: 4.6 `manifest.gate` 的两个取值。
GATE_UNSET = "unset"
GATE_PASS = "pass"
GATE_BLOCKED = "blocked"

#: 4.6 `manifest.stage` 的闸门完成值。
STAGE_CHECKED = "checked"


class CheckError(Exception):
    """阶段前置条件不满足（缺 `entries.json` / 源文件缺失）⇒ CLI 退出码 2。"""


# --------------------------------------------------------------------------
# 七道闸门的公共结构
# --------------------------------------------------------------------------


def _check(no: int, name: str, title: str) -> dict:
    return {"no": no, "name": name, "title": title, "ok": True, "items": [], "notes": []}


def _fail(bucket: dict, item: str) -> None:
    bucket["ok"] = False
    bucket["items"].append(item)


def _note(bucket: dict, text: str) -> None:
    bucket["notes"].append(text)


# --------------------------------------------------------------------------
# 已知命令前缀（第 2 道）
# --------------------------------------------------------------------------


def known_prefixes() -> frozenset:
    """`census` 的合法桶键：`registry.COMMAND_FAMILIES` 的全部命令首词（K1 / D33）。

    I8：本函数与 `cmdkit._detect()`（第 1 道 `unsupported` 的识别口径）**共用同一份
    登记表** `registry.COMMAND_FAMILIES` —— 表里 `"pattern"` 八族即 A.3 七条正则 +
    A.4 三条自有前缀的族名，另两类是真图实测登记的 `component` / `structural` 族。
    不在表中即**表外前缀**（5.5 #2）。首词归一化走 `registry.command_word()`，
    与 `detect.count_command()` 同源，不做正则反解。

    D46：`registry.MACRO_FAMILY`（`.mcfunction` 宏行 `$…`）也是合法桶键 —— 它不在
    `COMMAND_FAMILIES` 里（没有「首词 + 参数」形态），但 census 会把宏行统一记成这一个桶。
    """
    return frozenset(registry.COMMAND_FAMILIES) | {registry.MACRO_FAMILY}


# --------------------------------------------------------------------------
# 第 4 道：重建器往返自检
# --------------------------------------------------------------------------


def _groups_of(payload: Mapping[str, object]) -> Dict[str, List[dict]]:
    """按 `group_id` 聚合**已认领**条目（`loc != null`）；`single` 组天然是单条。"""
    groups: Dict[str, List[dict]] = {}
    for entry in payload["entries"]:  # type: ignore[index]
        if entry.get("loc") is None:
            continue
        groups.setdefault(str(entry.get("group_id")), []).append(entry)
    return groups


def _gzip_payload(raw: bytes) -> bytes:
    """`.dat` / `level.dat` / `.nbt` 的 NBT 载荷（透明处理 gzip）。"""
    import gzip  # noqa: PLC0415 - 只有本条判据需要

    return gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw


def _payload_identity(
    source: sources.Source,
    reader: apply.Reader,
    chunk_indices: Iterable[int] | None = None,
) -> Tuple[bool, str]:
    """载荷层往返恒等式：`dump(parse(载荷))` 必须与源载荷逐字节相同。

    **不比容器字节**：压缩参数由 8.2 / 8.3 统一固定，源文件不可能满足（见模块头）。

    `.mca` **只校验「本次有条目参与的 chunk」**（`chunk_indices`）：本道闸门验的是
    「定位 + 重建」这条链是否忠实，而**只有写回会碰到的 chunk** 的载荷才可能被我们改坏；
    没建条目的 chunk 由 `region.rebuild` 原样搬字节，逐块重解只会把 6.1 预筛（只在
    有文本的 chunk 上建条目）白省下来的开销又还回去 —— 67194 个 chunk 只 276 个有文本，
    全量重解等于每次 check 多解 66918 棵无关的树。
    `.dat` / `level.dat` / `.nbt` / `.mcfunction` / `.json` 是整文件载体，仍整份校验。
    """
    if source.file_kind == "mca":
        plane = reader.plane_of(source)
        for index in sorted(set(chunk_indices or ())):
            chunk = plane.chunks.get(index)
            if chunk is None or not chunk.nbt_bytes:
                continue  # 解析不了的 chunk 不建条目（4.6 scan_failures 另管）
            try:
                # 走 reader 缓存：本轮 plan_file 已经把参与 chunk 解过了，这里不再重解
                node = reader.chunk_node(source, index)
                if node is None:
                    continue
                redumped = nbt.dump(node)
            except nbt.NbtError as exc:
                return False, f"chunk {index} NBT 不可解析：{exc}"
            if redumped != chunk.nbt_bytes:
                return False, f"chunk {index} 载荷往返不一致（{len(chunk.nbt_bytes)} 字节）"
        return True, ""

    if source.file_kind in ("level_dat", "nbt", "dat"):
        try:
            data = _gzip_payload(source.read_bytes())
            if nbt.dump(nbt.parse(data)) != data:
                return False, f"{source.rel} NBT 载荷往返不一致"
        except nbt.NbtError as exc:
            return False, f"{source.rel} NBT 不可解析：{exc}"
        return True, ""

    if source.file_kind == "mcfunction":
        for line_no, line in enumerate(reader.lines_of(source)):
            try:
                texts = [literal["text"] for literal in cmdkit.scan_line(line)["literals"]]
                if cmdkit.rebuild_line(line, texts) != line:
                    return False, f"{source.rel} 第 {line_no + 1} 行整行重建不一致"
            except cmdkit.CmdkitError as exc:
                return False, f"{source.rel} 第 {line_no + 1} 行不可重建：{exc}"
        return True, ""

    if source.file_kind == "lang":
        # `.lang` / `.properties` 不是 JSON（8.5）：按扩展名分派编码解析一遍，
        # 确认「读得回来」即可；真正的写回由 `packs.plan_lang` 负责。
        name = apply._lang_source_name(source)  # noqa: SLF001 - 单一来源
        try:
            packs.parse(name, source.read_bytes())
        except packs.LangError as exc:
            return False, str(exc)
        return True, ""

    # 其余文本载体（`.json`）：确认结构仍可解析
    try:
        reader.json_of(source)
    except apply.ApplyError as exc:
        return False, str(exc)
    return True, ""


def _touched_chunks(payload: Mapping[str, object]) -> Dict[str, set]:
    """`source_file → 该文件参与自检的 chunk 下标集合`（去重；非 `.mca` 天然为空）。"""
    touched: Dict[str, set] = {}
    for entry in payload["entries"]:  # type: ignore[index]
        if entry.get("loc") is None:
            continue
        index = apply._chunk_index(entry.get("chunk"))  # noqa: SLF001 - 单一来源
        if index is None:
            continue
        touched.setdefault(str(entry.get("source_file") or ""), set()).add(index)
    return touched


def _rebuild_copy(member: Mapping[str, object]) -> dict:
    """第 4 道用的临时副本：让「按组重建」变成一次**恒等往返**。

    三种情形各不相同，混成一条必然出错（P0-3 就是这么来的）：

    1. `lang_key`：写回目标是同目录的 `zh_cn.*`，源 `en_us.*` 一个字节都不该动 ⇒
       副本永远取 `original`。这与 status 无关，是本道「源逐字节不变」的判据本体。
    2. 已 `written` 的其它载体：`apply.run()` 是 `written` 的**唯一**设置点，它等于
       「这些字已经进了源」。而 `apply.ref_current()` 是 8.6 三接受、**不按 status
       分支**（I4）—— 副本硬塞 `original` 就成了「源里中文、期望值英文」⇒ 必然
       `mismatch`（真产物 4249 项），补翻一次就再也过不去。这类条目保留真实译文。
    3. 其余（`accepted` / `translated` / `todo` / `skipped`）：源里仍是英文 ⇒ 必须用
       `original`；用译文反而把「已翻未写」判成不一致（反方向的误判）。

    `status` 刻意不改写：`plan_file()` 一路只看 `translation` 与 `ref`，不读 `status`
    （`apply.run()` 里那三处 `status == "accepted"` 是挑写回条目的，与重建无关）。
    """
    if str(member.get("status") or "") == "written" and apply._loc_type(member) != "lang_key":  # noqa: SLF001
        return dict(member)
    return dict(member, translation=[str(member.get("original") or "")], status="accepted")


def _gate_rebuild(
    payload: Mapping[str, object],
    source_map: Mapping[str, sources.Source],
    bucket: dict,
    recorder: List[str],
) -> dict:
    """第 4 道：按组重建往返（每组只调一次 `apply.plan_file`）。"""
    reader = apply.Reader(source_map)
    identity: Dict[str, Tuple[bool, str]] = {}
    touched = _touched_chunks(payload)
    groups = _groups_of(payload)
    bucket["groups"] = len(groups)

    for group_id in sorted(groups):
        members = groups[group_id]
        rel = str(members[0].get("source_file") or "")
        source = source_map.get(rel)
        if source is None:
            _fail(bucket, f"{group_id}：源文件不在输入中（{rel}）")
            continue

        # 临时副本（不写回 entries.json）：已写回的保留真实译文、其余回到 original，
        # 逐条理由见 `_rebuild_copy` 的 docstring（P0-3）。
        copies = [_rebuild_copy(member) for member in members]
        calls = len(copies)
        try:
            plan = apply.plan_file(source, copies, reader=reader)
        except (apply.ApplyError, nbt.NbtError, region.RegionError, sources.SourcesError) as exc:
            _fail(
                bucket,
                f"{group_id}（{rel} · {apply._loc_type(members[0])}）重建失败：{exc}",  # noqa: SLF001
            )
            recorder.append(group_id)
            continue

        kinds = [str(item["kind"]) for item in plan["verdicts"]]
        if any(kind != "equal" for kind in kinds):
            bad = sorted({kind for kind in kinds if kind != "equal"})
            where = (
                f"{group_id}（{rel} · {apply._loc_type(members[0])}）"  # noqa: SLF001
            )
            if "mismatch" in bad:
                # 根因几乎总是「源已被改写」：本道闸门拿 `ref` 与**当前源**比对，
                # 写回后源里已是译文，ref 一定不符 ⇒ 只能点明前提，别让人去查重建器。
                # `current is None` 是「源里定位不到字段」（`_verdicts_of` 的取不到分支），
                # 与 ref 漂移不同因，报错也必须不同，否则照样看不出根因。
                drifted = all(
                    item.get("current") is not None
                    for item in plan["verdicts"]
                    if str(item["kind"]) == "mismatch"
                )
                if drifted:
                    _fail(
                        bucket,
                        f"{where}源已被改写（ref 不符）："
                        f"闸门 4 只在写回前有意义，请重跑 scan 后再 check",
                    )
                else:
                    _fail(
                        bucket,
                        f"{where}源里取不到该字段（定位失败）："
                        f"源可能已被改写，或 field_path / slot 与源不符；请重跑 scan 后再 check",
                    )
                recorder.append(group_id)
                continue
            _fail(bucket, f"{where}重建往返产生变更（应恒等）：{bad}")
            recorder.append(group_id)
            continue
        if len(kinds) != calls:
            _fail(bucket, f"{group_id}：逐条判定数 {len(kinds)} 与组内条数 {calls} 不符")
            recorder.append(group_id)
            continue
        if plan["new_bytes"] != plan["old_bytes"] and not plan.get("langs"):
            # 语言文件（8.5）例外：译文写进**同目录的 `zh_cn.*`**，源 `en_us.*` 一个字节
            # 都不该动。它的「往返恒等」体现在 `verdicts` 全是 `equal`（下面已独立断言）
            # 与 `writes` 不指向源文件，而不是「新字节 == 源字节」——拿后者判必然误报。
            _fail(bucket, f"{group_id}（{rel}）重建往返仍改动了文件字节")
            recorder.append(group_id)
            continue

        if rel not in identity:
            identity[rel] = _payload_identity(source, reader, touched.get(rel, set()))
        ok, why = identity[rel]
        if not ok:
            _fail(bucket, f"{group_id}（{rel}）：{why}")
            recorder.append(group_id)

    return bucket


# --------------------------------------------------------------------------
# 第 5 / 6 道
# --------------------------------------------------------------------------


def _gate_glossary(out_dir: pathlib.Path, bucket: dict, empty_input: bool) -> str:
    """第 5 道：冻结术语表（5.5 #5 + T03a 三档 / R45）。

    | 情形 | 判定 |
    | --- | --- |
    | 文件不存在 | fail（空输入时只记 note，5.5 空输入段） |
    | 存在但格式坏 | fail（带行号） |
    | 存在、0 行、候选表**非空** | **fail** —— 0 字节表等于「没建表」，等于把未定稿伪装成已冻结 |
    | 存在、0 行、候选表不可读 / 非 UTF-8 | **fail** —— 表坏了不等于没有候选（R45 的反面） |
    | 存在、0 行、候选表也空 | pass —— 本图没有专名要冻结，空表是**唯一可能**的表（唯一例外） |

    为什么 0 行也要拦（issue 4 / R45）：`translate` 只比 `glossary_hash`，空表的哈希
    也「一致」⇒ 一路放行；于是 `term_violations()` 空表直接 `return []`，V4 与跨条目
    一致性全部静默失效，人名 243 处一字未译（issue 14）就是这么来的。
    """
    path = out_dir / "glossary.tsv"
    candidates_path = out_dir / "glossary.candidates.tsv"
    digest = glossary.frozen_hash(path)
    if not path.is_file():
        if empty_input:
            # 5.5 空输入段：`gate = pass（不是 blocked）`；0 条 todo 不发提示词、
            # V4 术语子项天然跳过，术语表无从作用，故不阻断
            _note(bucket, f"空输入：未建术语表，跳过（{path.name} 可后续再建）")
            return digest
        _fail(
            bucket,
            f"缺少冻结术语表 {path}：候选表见 {candidates_path}；"
            f"把候选表里的专名定稿后写进 {path.name}（至少 1 条），再重跑 check",
        )
        return digest
    try:
        frozen = glossary.load_frozen(path)
    except glossary.GlossaryError as exc:
        _fail(bucket, str(exc))
        return digest
    if not frozen:
        try:
            candidates = glossary.load_candidates(candidates_path)
        except glossary.GlossaryError as exc:
            # 候选表不可读 / 非 UTF-8 ⇒ 按**闸门缺口**报，不许抛出去变 traceback。
            # 也不能当成「没有候选」放行 —— 那正好会放过一张本该拦下的 0 行冻结表。
            _fail(bucket, str(exc))
            return digest
        if candidates:
            preview = "、".join(
                f"{row['term']}×{row['count']}" for row in candidates[:20]
            )
            more = f" 等 {len(candidates)} 条" if len(candidates) > 20 else ""
            _fail(
                bucket,
                f"冻结术语表 {path} 是 0 行，但候选表里有 {len(candidates)} 条专名待定稿："
                f"{preview}{more}；候选文件 {candidates_path}。"
                "0 字节表等于「没建表」——空表照跑会让 V4 术语校验与跨条目一致性"
                "全部静默失效（R45）。请给候选表定稿后写进 glossary.tsv 再重跑 check",
            )
            return digest
        _note(
            bucket,
            f"0 行冻结术语表放行：本图没有专名候选（{candidates_path.name} 为空），"
            "空表是唯一可能的表",
        )
    _note(bucket, f"glossary_hash = {digest[:12]}…")
    return digest


def _reverse_stable_keys(payload: Mapping[str, object]) -> Dict[str, str]:
    """`stable_keys` 是 `uid → 序列化串`，第 6 道要的是反向表。"""
    mapping = payload.get("stable_keys")
    if not isinstance(mapping, Mapping):
        return {}
    return {str(value): str(uid) for uid, value in mapping.items()}


def overrides_hash(out_dir: str | pathlib.Path) -> str:
    """`overrides.tsv` 的内容哈希（4.6 的唯一实现；文件不存在按空字节串哈希）。

    `--only` 重放 `run` 要复验 `overrides_hash` 未变（3.6），而它**不得**重跑第 6 道
    闸门（那会重新校验反查关系）—— 所以哈希取法必须是可独立调用的公开函数，
    不能只埋在闸门里（I8：同一口径只写一份）。
    """
    path = pathlib.Path(out_dir) / "overrides.tsv"
    try:
        raw = path.read_bytes() if path.is_file() else b""
    except OSError:
        raw = b""
    return hashlib.sha256(raw).hexdigest()


def _gate_overrides(
    out_dir: pathlib.Path,
    payload: Mapping[str, object],
    bucket: dict,
) -> Tuple[str, int]:
    path = out_dir / "overrides.tsv"
    try:
        if path.is_file():
            path.read_bytes()  # 只为把「不可读」报出来，哈希取法走 overrides_hash()
    except OSError as exc:
        _fail(bucket, f"overrides.tsv 不可读：{exc}")
        return "", 0

    digest = overrides_hash(out_dir)
    try:
        overrides = classify.load_overrides(path)
    except classify.ClassifyError as exc:
        _fail(bucket, str(exc))
        return digest, 0
    if not overrides:
        _note(bucket, "overrides.tsv 不存在或为空，视为无人工决定（5.5 #6）")
        return digest, 0

    reverse = _reverse_stable_keys(payload)
    by_uid = {str(entry.get("uid")): entry for entry in payload["entries"]}  # type: ignore[index]
    for key, record in overrides.items():
        lineno = record.get("line")
        uid = reverse.get(key)
        if uid is None:
            _fail(
                bucket,
                f"第 {lineno} 行的 stable_key 在 entries.json 的 stable_keys 里反查不到 uid；"
                f"建议用本轮 entries.json 顶层 stable_keys 的值重写该行（4.7 / D17）",
            )
            continue
        entry = by_uid.get(uid)
        if entry is None:
            _fail(bucket, f"第 {lineno} 行反查到 uid {uid} 但 entries.json 里没有该条目")
            continue
        if record.get("ref") != entry.get("ref"):
            _fail(
                bucket,
                f"第 {lineno} 行的 ref 与条目 {uid} 不一致（文件 {record.get('ref')!r} / "
                f"条目 {entry.get('ref')!r}）；建议先重跑 scan 再按新 ref 重写该行",
            )
    digest_note = f"overrides_hash = {digest[:12]}…（{len(overrides)} 行）"
    _note(bucket, digest_note)
    return digest, len(overrides)


# --------------------------------------------------------------------------
# 闸门总控
# --------------------------------------------------------------------------


def _gate_fingerprint(root: str, out_dir: pathlib.Path) -> dict:
    """第 0 道（P0-1）：存档在 `scan` 之后有没有被改过。

    **纯只读**：只 `os.stat` 登记过的那批源文件，不读内容、不碰 `entries.json`。
    三态里只有 `drift` 会 `_fail`；`missing`（老产物）与 `ok` 都只留一条**信息项**，
    而信息项一律会由 `run()` 提升成 message、并写进 `report.md` 的「闸门提示」段 ——
    「这行提示被吞掉」就等于这道闸门静默失效（旧产物永远存在，所以这不是一次性问题）。

    为什么必须在第 4 道**之前**：第 4 道是「`ref` 与当前源比对」，存档被改写时它会报
    上千条 `ref 不符` —— 那是**后果**。第 0 道报的是**根因**，且只有一行结论，用户不用
    自己去比 mtime。
    """
    bucket = _check(0, "fingerprint", "存档在扫描后未被修改")
    state = fingerprint.drift(root, out_dir)
    if state["status"] == fingerprint.STATUS_MISSING:
        _note(bucket, fingerprint.missing_note())
    elif state["status"] == fingerprint.STATUS_DRIFT:
        _fail(bucket, fingerprint.block_text(state["report"]))
    else:
        # 一致时也留一条信息项：报告里「有这一行」本身就是「检测真的跑了」的证据。
        # 否则「跑了且干净」与「压根没跑」在 `report.md` 上长得一模一样 —— 正是这次
        # 被独立验收抓到的那个缺口。
        _note(bucket, fingerprint.summary(state["report"] or {}))
    return bucket


def gate(root: str, work: str = scan.DEFAULT_WORK) -> dict:
    """跑完第 0 道 + 七道闸门并汇总（**纯只读**，不落盘）；返回 `checks` / `gaps` / `gate`。

    **前置：源仍为原文。** 第 4 道以「组内全槽取 `original` 再写回 ⇒ 源逐字节不变」为
    判据，靠 `ref` 与当前源比对完成；`write` 之后源已是译文，本道必然报
    `源已被改写（ref 不符）`，正确做法是**重跑 `scan`** 取得新 `ref` 后再 `check`。
    """
    out_dir = scan.out_dir_for(root, work)
    entries_path = out_dir / "entries.json"
    if not entries_path.is_file():
        raise CheckError(f"缺少 {entries_path.name}，请先跑 scan")
    try:
        payload = entries.load(entries_path)
    except entries.EntriesError as exc:
        raise CheckError(f"entries.json 不可用: {exc}") from exc
    try:
        source_map = {item.rel: item for item in sources.iter_sources(root)}
    except sources.SourcesError as exc:
        raise CheckError(str(exc)) from exc

    manifest = _read_manifest(out_dir)
    row_list = list(payload["entries"])  # type: ignore[index]
    todo = sum(1 for entry in row_list if entry.get("status") == "todo")
    # P1-1：`todo` 混着「有原文」与「空槽」两类，口径与 `scan` 共用一份实现。
    todo_with_text, todo_empty = scan.todo_split(row_list)
    empty_input = not row_list or todo == 0

    checks: List[dict] = []

    # 0. 存档在 scan 之后未被修改（P0-1）
    checks.append(_gate_fingerprint(root, out_dir))

    # 1. unsupported 清单为空
    bucket = _check(1, "unsupported", "unsupported 清单为空")
    for entry in row_list:
        if entry.get("status") == "unsupported":
            _fail(
                bucket,
                f"`{entry.get('uid')}` {entry.get('source_file')}：{entry.get('original')!r}"
                f"（why={entry.get('why')}）—— 须补 registry 或显式登记 exempt（5.5 #1）",
            )
    # D30 原版闸门：**信息项**，不参与本道判定。它们不是 `unsupported`（有正式条目、
    # 有 why），所以只如实报条数，让人知道「为什么这些语言键没翻」。
    vanilla_rows = [
        entry for entry in row_list if str(entry.get("why") or "") == "scope:vanilla"
    ]
    tier = manifest.get("snapshot_tier")
    if tier is None:
        _note(bucket, "原版闸门（D30）未生效：词库档位未定（A.8 不得按包格式号猜档）")
    else:
        _note(
            bucket,
            f"原版闸门（D30，档位 {tier}）：{len(vanilla_rows)} 条语言键与官方词库同键同值"
            " ⇒ skipped / scope:vanilla（不删键、不写译文、回落官方中文；不计 unsupported）",
        )
    checks.append(bucket)

    # 2. census 无表外前缀
    bucket = _check(2, "census", "census 无表外前缀")
    known = known_prefixes()
    census = manifest.get("census") if isinstance(manifest.get("census"), Mapping) else {}
    for word, count in sorted(dict(census).items()):
        if not str(word).strip() or str(word) == "<unknown>":
            continue
        if str(word).lower() in known:
            continue
        _fail(
            bucket,
            f"表外前缀 {word!r} × {count}：补 registry.COMMAND_PATTERNS 或显式登记 exempt（5.5 #2）",
        )
    _note(bucket, f"表内前缀 {len(known)} 个；census {len(census)} 个桶")
    checks.append(bucket)

    # 3. registry 自检
    bucket = _check(3, "registry", "registry.selftest() 通过")
    try:
        registry.selftest()
    except AssertionError as exc:
        _fail(bucket, f"registry.selftest() 失败：{exc}")
    checks.append(bucket)

    # 4. 按组重建器往返
    bucket = _check(4, "rebuild", "按组重建器往返自检")
    broken: List[str] = []
    _gate_rebuild(payload, source_map, bucket, broken)
    _note(bucket, f"按组自检 {bucket.get('groups', 0)} 组，每组调用 plan_file 一次")
    _note(bucket, "载荷自检只覆盖参与 chunk（未建条目的 chunk 不解析）")
    checks.append(bucket)

    # 5. 术语表
    bucket = _check(5, "glossary", "术语表已冻结且格式合法")
    glossary_hash = _gate_glossary(out_dir, bucket, empty_input)
    checks.append(bucket)

    # 6. overrides
    bucket = _check(6, "overrides", "overrides.tsv 合法且能反查")
    overrides_hash, _count = _gate_overrides(out_dir, payload, bucket)
    checks.append(bucket)

    # 7. scan_failures
    bucket = _check(7, "scan_failures", "manifest.scan_failures 为空")
    failures = manifest.get("scan_failures")
    if isinstance(failures, list):
        for item in failures:
            _fail(
                bucket,
                f"{item.get('source_file')} chunk {item.get('chunk_index')}"
                f"（{item.get('reason', 'SCAN_PARSE')}）—— 不得静默跳过（5.5 #7）",
            )
    checks.append(bucket)

    gaps = [bucket for bucket in checks if not bucket["ok"]]
    return {
        "gate": GATE_BLOCKED if gaps else GATE_PASS,
        "checks": checks,
        "gaps": gaps,
        "empty_input": empty_input,
        "out_dir": str(out_dir),
        "counts": {
            "entries": len(row_list),
            "todo": todo,
            "todo_with_text": todo_with_text,
            "todo_empty": todo_empty,
            "groups": len(_groups_of(payload)),
        },
        "hashes": {
            "glossary_hash": glossary_hash,
            "overrides_hash": overrides_hash,
            "registry_hash": registry.registry_hash(),
        },
        "broken_groups": broken,
    }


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


def _notes_body(result: Mapping[str, object]) -> List[str]:
    """`report.md` 的「闸门提示」段：各道闸门的**信息项**（该道通过时也照列）。

    以前这些 `notes` 只活在 `gate()` 的返回值里：`run()` 不吐 message、`report.md` 不写。
    真图验收时「存档指纹缺失，跳过检测」就这样被吞掉 —— `grep -c 指纹 report.md` = 0，
    用户看到「8 道闸门、1 道不通过」只会以为一切正常。信息项不该因为该道通过而消失。
    """
    body: List[str] = ["各道闸门的信息项，不参与判定；该道通过时也照列。"]
    for bucket in result["checks"]:  # type: ignore[union-attr]
        notes = list(bucket.get("notes") or [])
        if not notes:
            continue
        body.append("")
        body.append(f"**第 {bucket['no']} 道 · {bucket['title']}**")
        body.append("")
        for note in notes:
            body.append(f"- {note}")
    return body


def _note_messages(result: Mapping[str, object]) -> List[str]:
    """把每道闸门的信息项提升成一行 message（CLI 打印时统一带「提示:」前缀）。"""
    lines: List[str] = []
    for bucket in result["checks"]:  # type: ignore[union-attr]
        for note in bucket.get("notes") or []:
            lines.append(f"第 {bucket['no']} 道 · {bucket['title']}：{note}")
    return lines


def _gap_body(result: Mapping[str, object]) -> List[str]:
    """`report.md` 缺口清单段正文。"""
    body: List[str] = []
    if result["gate"] == GATE_PASS:
        body.append("闸门通过（`manifest.gate = pass`）。")
        if result["empty_input"]:
            body.append("")
            body.append(
                "无可译文本（空输入）：第 0 道 + 七道闸门照常执行，`empty_input = true`。"
            )
        return body
    body.append(f"闸门 **blocked**：{len(result['gaps'])} / {len(result['checks'])} 道不通过。")
    for bucket in result["gaps"]:
        body.append("")
        body.append(f"**第 {bucket['no']} 道 · {bucket['title']}**（{len(bucket['items'])} 项）")
        body.append("")
        for item in bucket["items"]:
            body.append(f"- {item}")
    return body


def run(root: str, work: str = scan.DEFAULT_WORK) -> dict:
    """执行 `check`（`gate` + 落盘）；返回 `{"ok", "out_dir", "counts", "messages", "gaps"}`。"""
    result = gate(root, work)
    out_dir = pathlib.Path(result["out_dir"])
    messages: List[str] = []

    manifest = _read_manifest(out_dir)
    manifest["gate"] = result["gate"]
    manifest["stage"] = STAGE_CHECKED
    manifest["empty_input"] = bool(result["empty_input"])
    manifest["glossary_hash"] = result["hashes"]["glossary_hash"]
    manifest["registry_hash"] = result["hashes"]["registry_hash"]
    manifest["overrides_hash"] = result["hashes"]["overrides_hash"]
    _write_json(out_dir / "manifest.json", manifest)

    counts = {
        "entries": result["counts"]["entries"],
        "todo": result["counts"]["todo"],
        "todo_with_text": result["counts"]["todo_with_text"],
        "todo_empty": result["counts"]["todo_empty"],
    }
    counter = stats_mod.Stats()
    counter.set("check", "entries", counts["entries"])
    counter.set("check", "todo", counts["todo"])
    # P1-1：与 `scan` 同一份拆口径（`stats.COUNT_KEYS` 里的两个新键）
    counter.set("check", "todo_with_text", counts["todo_with_text"])
    counter.set("check", "todo_empty", counts["todo_empty"])
    counter.set("check", "unsupported", 0)
    counter.set("check", "scan_failed", 0)
    stats_payload = counter.to_dict()
    stats_path = out_dir / "stats.json"
    previous: object = {}
    if stats_path.is_file():
        try:
            previous = json.loads(stats_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            previous = {}
    if isinstance(previous, dict):
        previous["check"] = stats_payload["check"]
        stats_payload = previous
    _write_json(stats_path, stats_payload)

    report_path = out_dir / "report.md"
    if not report_path.is_file():
        report_path.write_text("# mc-l10n 验收报告\n", encoding="utf-8")
    report.merge_section(report_path, "闸门缺口清单", _gap_body(result))
    # 信息项单独成段：缺口清单只说「哪几道不通过」，而「第 0 道跑了没有」属于另一类事实
    # —— 它必须在 gate=pass 时也留下痕迹（否则=静默失效）。
    report.merge_section(report_path, "闸门提示", _notes_body(result))

    if result["empty_input"]:
        report.merge_section(report_path, "无可译文本", ["`entries == []` 或 `todo == 0`：本图没有待译文本。"])
        messages.append("无可译文本（空输入）：闸门照跑、产物照写（5.5）")
    for bucket in result["gaps"]:
        messages.append(f"第 {bucket['no']} 道不通过：{bucket['title']}（{len(bucket['items'])} 项）")
    # 缺口在前、信息项在后：先给「必须处理的事」，再给「你应该知道的事」。
    messages.extend(_note_messages(result))
    messages.append(
        f"check：gate={result['gate']}，{len(result['checks'])} 道闸门，"
        f"{len(result['gaps'])} 道不通过"
    )
    return {
        "ok": result["gate"] == GATE_PASS,
        "out_dir": result["out_dir"],
        "counts": counts,
        "messages": messages,
        "gaps": result["gaps"],
    }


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


def _empty_glossary(out_dir: pathlib.Path) -> None:
    """写「本图没有专名要冻结」的合法初态：0 行冻结表 + 空候选表（第 5 道第三档）。

    自测里绝大多数用例只关心别的闸门，不该被第 5 道挡住；但「0 行表 + 非空候选」
    按 R45 就是**必须 blocked** 的（T03a）。所以夹具要么给一份真表，要么诚实地表示
    「没有候选可选」—— 这里是后者。
    """
    (out_dir / "glossary.tsv").write_text("", encoding="utf-8")
    glossary.write_candidates(out_dir / "glossary.candidates.tsv", [])


def _prepare(tmpdir: str, glossary_lines: Sequence[str] | None = None) -> Tuple[pathlib.Path, str, pathlib.Path]:
    """造 world → scan →（可选）建 `glossary.tsv`，返回 `(world, work, out_dir)`。

    **T03a 后的夹具口径**：`glossary_lines=[]`（空表）只有在「候选表也为空」时才合法
    （第 5 道三档的第三档）。所以这里**写空表时顺手把候选表也置空**，表示「本图没有
    专名要冻结」；要覆盖「有候选 + 空表 ⇒ blocked」的用例自己写候选表
    （见 `case_gate_glossary_missing_and_empty`）。
    `glossary_lines=None` 表示压根不建表（缺失档），此时候选表保持 `scan` 的产物。
    """
    fx = _fixtures()
    world = fx.make_world(pathlib.Path(tmpdir) / "in")
    work = str(pathlib.Path(tmpdir) / "work")
    scan.run(str(world), work=work)
    out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
    if glossary_lines is not None:
        body = "\n".join(glossary_lines)
        (out_dir / "glossary.tsv").write_text(body + ("\n" if body else ""), encoding="utf-8")
        if not glossary_lines:
            glossary.write_candidates(out_dir / "glossary.candidates.tsv", [])
    return world, work, out_dir


def _patch_payload(out_dir: pathlib.Path, mutate) -> dict:
    payload = entries.load(out_dir / "entries.json")
    mutate(payload)
    entries.save(out_dir / "entries.json", payload)
    return payload


def _first_nbt_group(out_dir: pathlib.Path) -> List[dict]:
    """取第一个 `nbt_path` 的 todo 组（整组，不做半截组）。"""
    payload = entries.load(out_dir / "entries.json")
    order: List[str] = []
    groups: Dict[str, List[dict]] = {}
    for entry in payload["entries"]:  # type: ignore[index]
        if entry.get("status") != "todo" or not isinstance(entry.get("loc"), Mapping):
            continue
        if entry["loc"].get("type") != "nbt_path":  # type: ignore[union-attr]
            continue
        gid = str(entry["group_id"])
        if gid not in groups:
            order.append(gid)
        groups.setdefault(gid, []).append(entry)
    assert order, "夹具里必须有 nbt_path 的 todo 组"
    return groups[order[0]]


def _manifest_of(out_dir: pathlib.Path) -> dict:
    return json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))


def _patch_manifest(out_dir: pathlib.Path, **values: object) -> None:
    manifest = _manifest_of(out_dir)
    manifest.update(values)
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


@_case
def case_gate_blocks_on_unsupported() -> None:
    """① 有 `unsupported` 条目 ⇒ 第 1 道 blocked，列出 uid / source_file / why。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir = _prepare(tmpdir, [])
        def inject(payload: dict) -> None:
            uid = "u" * 16
            payload["entries"].append(
                {
                    "uid": uid,
                    "group_id": "g" * 16,
                    "slot": 0,
                    "source_file": "data/x/function/a.mcfunction",
                    "chunk": None,
                    "block_pos": None,
                    "field_path": None,
                    "loc": None,
                    "ref": "",
                    "original": "execute run tellraw @a {\"text\":\"t\"}",
                    "original_component": None,
                    "parts": ["execute run tellraw @a {\"text\":\"t\"}"],
                    "translation": None,
                    "hints": {"segments": 1, "width": "none", "terms": [], "context": ""},
                    "status": "unsupported",
                    "why": "no-rebuilder",
                }
            )
            # D17：顶层 stable_keys 必须与 entries 的 uid 集合一一对应
            payload["stable_keys"][uid] = '["data/x/function/a.mcfunction","deadbeef.0#0"]'

        _patch_payload(out_dir, inject)
        result = gate(str(world), work=work)
        assert result["gate"] == GATE_BLOCKED, "有 unsupported 必须 blocked"
        first = result["checks"][1]
        assert first["ok"] is False, "第 1 道必须 ok=False"
        assert any("u" * 16 in item for item in first["items"]), "缺口必须列出 uid"
        assert any("no-rebuilder" in item for item in first["items"]), "缺口必须列出 why"
        assert any("a.mcfunction" in item for item in first["items"]), "缺口必须列出 source_file"


@_case
def case_gate_blocks_on_census_prefix() -> None:
    """② 手塞表外前缀到 census ⇒ 第 2 道 blocked（含前缀与次数 + 指引）。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir = _prepare(tmpdir, [])
        # K1 / D33：`playsound` 已登记为 structural 族，不再是表外前缀；改用
        # 一个确实没登记的伪造首词来验「表外前缀 ⇒ blocked」这条判据本身。
        _patch_manifest(out_dir, census={"tellraw": 2, "fakecommand": 5})
        result = gate(str(world), work=work)
        second = result["checks"][2]
        assert second["ok"] is False, "表外前缀必须 blocked"
        text = " ".join(second["items"])
        assert "fakecommand" in text and "5" in text, f"必须带上前缀与次数: {second['items']}"
        assert "COMMAND_PATTERNS" in text or "exempt" in text, "必须给补表 / 登记 exempt 的指引"
        assert not any("tellraw" in item for item in second["items"]), "表内前缀不该被报"
        assert GATE_BLOCKED == result["gate"]

        # 表内前缀全部在白名单里
        assert known_prefixes() >= {"tellraw", "title", "scoreboard", "bossbar", "team", "say"}, (
            f"白名单缺族: {sorted(known_prefixes())}"
        )
        assert "playsound" in known_prefixes(), "K1 登记的 structural 族必须进白名单"


@_case
def case_gate_registry_selftest_called() -> None:
    """③ 第 3 道真的调了 `registry.selftest()`（用计数桩证明），失败时原样带出断言。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, _out_dir = _prepare(tmpdir, [])
        calls: List[int] = []
        real = registry.selftest

        def counting() -> None:
            calls.append(1)
            real()

        registry.selftest = counting
        try:
            result = gate(str(world), work=work)
        finally:
            registry.selftest = real
        assert calls, "第 3 道必须调用 registry.selftest()"
        assert result["checks"][3]["ok"] is True, "正常的 registry 自检应通过"

        def failing() -> None:
            raise AssertionError("双向断言：detect 认了但 registry 没登记")

        registry.selftest = failing
        try:
            broken = gate(str(world), work=work)
        finally:
            registry.selftest = real
        assert broken["checks"][3]["ok"] is False, "自检失败必须 blocked"
        assert "双向断言" in " ".join(broken["checks"][3]["items"]), "断言文本必须原样带出"


@_case
def case_gate_rebuild_roundtrip_per_group() -> None:
    """④ 按组自检 100% 通过，且每组 `plan_file` **只被调一次**（计数桩）。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir = _prepare(tmpdir, [])
        calls: List[int] = []
        real = apply.plan_file

        def counting(source, file_entries, reader=None):
            calls.append(len(file_entries))
            return real(source, file_entries, reader)

        apply.plan_file = counting
        try:
            result = gate(str(world), work=work)
        finally:
            apply.plan_file = real

        rebuild = result["checks"][4]
        assert rebuild["ok"] is True, f"world 的重建往返必须全过: {rebuild['items']}"
        groups = rebuild["groups"]
        assert groups >= 1, "夹具里应有分组"
        assert len(calls) == groups, f"plan_file 调用次数 {len(calls)} 应等于组数 {groups}"

        payload = entries.load(out_dir / "entries.json")
        expected = len(_groups_of(payload))
        assert groups == expected, f"组数应为 {expected}，实际 {groups}"

        # 每次调用的条目数之和 == 参与自检的条目总数（证明没有逐条重建）
        total = sum(1 for entry in payload["entries"] if entry.get("loc") is not None)
        assert sum(calls) == total, f"逐条重建了？调用条目总数 {sum(calls)} != {total}"


@_case
def case_gate_rebuild_detects_broken_field_path() -> None:
    """⑤ 某条 `field_path` 改成不存在的路径 ⇒ 第 4 道 blocked 并列出该组。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir = _prepare(tmpdir, [])
        before = entries.load(out_dir / "entries.json")
        target = next(
            entry for entry in before["entries"] if entry.get("field_path") == "Data.LevelName"
        )
        broken_uid = target["uid"]
        target_group = target["group_id"]

        def mutate(payload: dict) -> None:
            row = next(entry for entry in payload["entries"] if entry["uid"] == broken_uid)
            row["field_path"] = "Data.NoSuchField"

        _patch_payload(out_dir, mutate)
        result = gate(str(world), work=work)
        rebuild = result["checks"][4]
        assert rebuild["ok"] is False, "坏 field_path 必须 blocked"
        text = " ".join(rebuild["items"])
        assert target_group in text, f"必须列出 group_id {target_group}: {rebuild['items']}"
        assert result["gate"] == GATE_BLOCKED, "整体必须 blocked"
        # 其余组仍要通过：只有涉及的组进缺口
        assert len(rebuild["items"]) == 1, f"只应有一个组进缺口: {rebuild['items']}"

        # ② 修复后又把某条的 slot 改到越界 ⇒ 走「取不到该字段」分支，报错须点明定位失败
        def restore_field_path(payload: dict) -> None:
            row = next(entry for entry in payload["entries"] if entry["uid"] == broken_uid)
            row["field_path"] = "Data.LevelName"

        _patch_payload(out_dir, restore_field_path)

        def break_slot(payload: dict) -> None:
            row = next(
                entry
                for entry in payload["entries"]
                if str(entry["source_file"]).endswith("main.mcfunction") and entry["slot"] == 0
            )
            row["slot"] = 9

        _patch_payload(out_dir, break_slot)
        located = gate(str(world), work=work)
        fourth = located["checks"][4]
        assert fourth["ok"] is False, "越界 slot 必须 blocked"
        wording = " ".join(fourth["items"])
        assert "定位失败" in wording, f"必须点明是定位问题: {fourth['items']}"
        assert "重跑 scan" in wording, f"必须给「重跑 scan」的出路: {fourth['items']}"


@_case
def case_gate_glossary_missing_and_empty() -> None:
    """⑥ 第 5 道三档（T03a / R45）：缺失 ⇒ blocked；0 行 + 有候选 ⇒ blocked；0 行且无候选 ⇒ pass。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir = _prepare(tmpdir, None)
        result = gate(str(world), work=work)
        assert result["checks"][5]["ok"] is False, "缺术语表必须 blocked"
        text = " ".join(result["checks"][5]["items"])
        assert "glossary.candidates.tsv" in text, f"必须给候选表路径: {result['checks'][5]['items']}"
        assert "glossary.tsv" in text, "必须给建表指引"

        # ① 显式空文件 + 候选表非空 ⇒ **blocked**（T03a 的核心：空表不许照跑）
        candidates_path = out_dir / "glossary.candidates.tsv"
        candidates = glossary.load_candidates(candidates_path)
        assert candidates, "夹具前提：scan 必须产出非空候选表"
        (out_dir / "glossary.tsv").write_text("", encoding="utf-8")
        blocked = gate(str(world), work=work)
        assert blocked["checks"][5]["ok"] is False, "0 字节表 + 有候选必须 blocked"
        wording = " ".join(blocked["checks"][5]["items"])
        assert str(candidates_path) in wording, f"必须给候选文件路径: {wording}"
        assert str(len(candidates)) in wording, f"必须给候选条数 {len(candidates)}: {wording}"
        assert candidates[0]["term"] in wording, f"必须列出候选：{wording}"
        assert blocked["gate"] == GATE_BLOCKED, "整体必须 blocked"

        # ② 0 行 + 候选表也空 ⇒ pass（唯一例外：本图没有专名要冻结）
        glossary.write_candidates(candidates_path, [])
        passed = gate(str(world), work=work)
        assert passed["checks"][5]["ok"] is True, "无候选时 0 行表必须通过"
        assert passed["hashes"]["glossary_hash"] == glossary.frozen_hash(out_dir / "glossary.tsv")
        assert passed["hashes"]["glossary_hash"] == __import__("hashlib").sha256(b"").hexdigest()

        # ③ 格式坏 ⇒ 带行号
        (out_dir / "glossary.tsv").write_text("Gate\t大门\nonlyone\n", encoding="utf-8")
        broken = gate(str(world), work=work)
        assert broken["checks"][5]["ok"] is False, "坏行必须 blocked"
        assert "第 2 行" in " ".join(broken["checks"][5]["items"]), "必须带行号"

        # ④ 候选表非 UTF-8（用户 GBK 存盘 / 手改）⇒ **blocked**，不许抛 traceback，
        #    也不许当成「没有候选」放行 —— 那是 R45 的反面
        (out_dir / "glossary.tsv").write_text("", encoding="utf-8")
        candidates_path.write_bytes("修改的棍子\t1\t示例\n".encode("gbk"))
        encoded = gate(str(world), work=work)
        assert encoded["checks"][5]["ok"] is False, "非 UTF-8 候选表必须 blocked"
        encoded_text = " ".join(encoded["checks"][5]["items"])
        assert "UTF-8" in encoded_text, f"必须点明编码要求: {encoded_text}"
        assert candidates_path.name in encoded_text, f"必须点名候选表文件: {encoded_text}"
        assert encoded["gate"] == GATE_BLOCKED, "整体必须 blocked（不是异常）"


@_case
def case_gate_overrides_bad_line() -> None:
    """⑦ 坏 `stable_key` / 坏 `ref` / 标记非 KEEP-SKIP 各一例 ⇒ blocked 带行号。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir = _prepare(tmpdir, [])
        payload = entries.load(out_dir / "entries.json")
        uid, key = next(iter(payload["stable_keys"].items()))
        entry = next(item for item in payload["entries"] if item["uid"] == uid)

        # ① 坏 stable_key（反查不到 uid）
        (out_dir / "overrides.tsv").write_text(
            '["nope","nope",0]\tKEEP\tanything\n', encoding="utf-8"
        )
        result = gate(str(world), work=work)
        assert result["checks"][6]["ok"] is False, "坏 stable_key 必须 blocked"
        assert "第 1 行" in " ".join(result["checks"][6]["items"]), "必须带行号"

        # ② 坏 ref
        (out_dir / "overrides.tsv").write_text(
            f"{key}\tKEEP\t不存在的 ref\n", encoding="utf-8"
        )
        result = gate(str(world), work=work)
        assert result["checks"][6]["ok"] is False, "坏 ref 必须 blocked"
        assert "ref" in " ".join(result["checks"][6]["items"]), "必须点明 ref 不一致"

        # ③ 标记非 KEEP / SKIP
        (out_dir / "overrides.tsv").write_text(f"{key}\tMAYBE\t{entry['ref']}\n", encoding="utf-8")
        result = gate(str(world), work=work)
        assert result["checks"][6]["ok"] is False, "坏标记必须 blocked"
        assert "第 1 行" in " ".join(result["checks"][6]["items"]), "必须带行号"

        # ④ 合法行 ⇒ 通过
        (out_dir / "overrides.tsv").write_text(f"{key}\tKEEP\t{entry['ref']}\n", encoding="utf-8")
        result = gate(str(world), work=work)
        assert result["checks"][6]["ok"] is True, f"合法行必须通过: {result['checks'][6]['items']}"

        # ⑤ 不存在 / 空 ⇒ 视为空，不阻断
        (out_dir / "overrides.tsv").unlink()
        assert gate(str(world), work=work)["checks"][6]["ok"] is True, "缺文件必须视为空"
        (out_dir / "overrides.tsv").write_text("", encoding="utf-8")
        assert gate(str(world), work=work)["checks"][6]["ok"] is True, "空文件必须视为空"


@_case
def case_gate_scan_failures_blocks() -> None:
    """⑧ `manifest.scan_failures` 非空 ⇒ 第 7 道 blocked，列出文件 / 区块 / 原因。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir = _prepare(tmpdir, [])
        _patch_manifest(
            out_dir,
            scan_failures=[{"source_file": "region/r.0.0.mca", "chunk_index": 7, "reason": "SCAN_PARSE"}],
        )
        result = gate(str(world), work=work)
        seventh = result["checks"][7]
        assert seventh["ok"] is False, "scan_failures 非空必须 blocked"
        text = " ".join(seventh["items"])
        assert "r.0.0.mca" in text and "7" in text and "SCAN_PARSE" in text, (
            f"必须列出文件 / 区块 / 原因: {seventh['items']}"
        )
        assert result["gate"] == GATE_BLOCKED


@_case
def case_gate_empty_input_passes() -> None:
    """⑨ 0 条也 pass、`empty_input=true`；`registry.selftest` 与 census 普查仍执行。

    夹具刻意造成**真的空包**（`pack.mcmeta` + 一张贴图）：M5 起光源包 / 资源包的
    `shaders/lang/*.lang` 也会产出 `lang_key` 条目，用它们造「空输入」已经造不出来。
    """
    import json as json_mod  # noqa: PLC0415 - 只本条用例需要
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        base = pathlib.Path(tmpdir) / "in" / "EmptyPack"
        (base / "assets" / "minecraft" / "textures").mkdir(parents=True)
        (base / "assets" / "minecraft" / "textures" / "x.png").write_bytes(b"\x89PNG")
        (base / "pack.mcmeta").write_text(
            json_mod.dumps(
                {"pack": {"min_format": 97, "max_format": 97, "description": "空包"}}
            ),
            encoding="utf-8",
        )
        work = str(pathlib.Path(tmpdir) / "work")
        scan.run(str(base), work=work)
        out_dir = pathlib.Path(scan.out_dir_for(str(base), work))
        payload = entries.load(out_dir / "entries.json")
        assert payload["entries"] == [], "空包夹具应为空输入"

        result = run(str(base), work=work)
        assert result["ok"] is True, f"空输入必须 pass: {result['messages']}"
        assert result["counts"]["entries"] == 0, "空输入 entries 必须是 0"

        manifest = _manifest_of(out_dir)
        assert manifest["gate"] == GATE_PASS, f"gate 必须是 pass: {manifest['gate']}"
        assert manifest["empty_input"] is True, "empty_input 必须置 true"
        assert manifest["stage"] == STAGE_CHECKED, f"stage 不符: {manifest['stage']}"
        text = (out_dir / "report.md").read_text(encoding="utf-8")
        assert "无可译文本" in text, "report.md 必须写「无可译文本」"

        # registry.selftest 与 census 普查不得省略
        checks = result["gaps"]
        assert checks == [], "空输入不该有缺口"
        tagged = gate(str(base), work=work)
        assert tagged["checks"][3]["ok"] is True, "空输入仍须跑 registry.selftest"
        assert any("表内前缀" in note for note in tagged["checks"][2]["notes"]), (
            "空输入仍须做 census 普查"
        )


@_case
def case_gate_writes_only_its_own_keys() -> None:
    """⑩ `check` 前后 `manifest` diff 只允许 `{stage, gate, *_hash, empty_input}`。"""
    allowed = {"stage", "gate", "glossary_hash", "registry_hash", "overrides_hash", "empty_input"}
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir = _prepare(tmpdir, [])
        before = _manifest_of(out_dir)
        run(str(world), work=work)
        after = _manifest_of(out_dir)

        changed = {
            key
            for key in set(before) | set(after)
            if before.get(key) != after.get(key)
        }
        assert changed <= allowed, f"check 越权改了 {sorted(changed - allowed)}"
        assert changed == allowed, f"check 应恰好改这 6 个键，实际 {sorted(changed)}"
        assert after["gate"] == GATE_PASS, "gate 应写 pass"
        assert after["stage"] == STAGE_CHECKED, "stage 应写 checked"
        assert after["empty_input"] is False, "非空输入 empty_input 应写 false"
        # scan 写下的键一个都不能动
        for key in ("root", "kind", "census", "scan_failures", "counts", "mc_version", "protect"):
            assert before.get(key) == after.get(key), f"{key} 被 check 改动了"
        assert len(after["registry_hash"]) == 64, "registry_hash 应是 64 位全哈希"


def _plain_chunk(x: int, z: int) -> nbt.Node:
    """没有任何可译文本的区块（验证「没参与的 chunk 不解析」用）。"""
    return nbt.Node(
        "",
        nbt.make_compound(
            [
                ("DataVersion", nbt.make_int(_fixtures().DATA_VERSION_26_3)),  # type: ignore[attr-defined]
                ("xPos", nbt.make_int(x)),
                ("zPos", nbt.make_int(z)),
                ("Status", nbt.make_string("minecraft:full")),
                ("block_entities", nbt.make_list(nbt.TAG_COMPOUND, [])),
            ]
        ),
    )


@_case
def case_gate_does_not_parse_untouched_chunks() -> None:
    """⑪ 6 个 chunk 只有 chunk 0 有文本 ⇒ 第 4 道不解析另外 5 个（`nbt.parse` 计数桩）。

    判据用**调用次数**，不用耗时：6.1 的预筛只在有文本的 chunk 上建条目，第 4 道若跟着
    全量重解，等于把预筛省下的开销原样还回去（真实图 67194 个 chunk、只有 276 个有文本）。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        fx = _fixtures()
        world = fx.make_world(pathlib.Path(tmpdir) / "in")
        chunks = {0: nbt.dump(fx.chunk_nbt(0, 0))}
        for index in range(1, 6):
            chunks[index] = nbt.dump(
                _plain_chunk(index % region.CHUNKS_PER_AXIS, index // region.CHUNKS_PER_AXIS)
            )
        (world / "region" / "r.0.0.mca").write_bytes(fx.build_mca(chunks))

        work = str(pathlib.Path(tmpdir) / "work")
        scan.run(str(world), work=work)
        out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
        _empty_glossary(out_dir)

        # 只有 chunk 0 建了条目
        touched = _touched_chunks(entries.load(out_dir / "entries.json"))
        assert touched.get("region/r.0.0.mca") == {0}, f"参与 chunk 应只有 0：{touched}"

        seen: List[int] = []
        real = nbt.parse

        def counting(data: bytes) -> nbt.Node:
            seen.append(len(data))
            return real(data)

        nbt.parse = counting
        try:
            result = gate(str(world), work=work)
        finally:
            nbt.parse = real

        rebuild = result["checks"][4]
        assert rebuild["ok"] is True, f"第 4 道仍须通过：{rebuild['items']}"
        # 上界 = 参与的 chunk（1）+ level.dat 的 plan_file（1）+ level.dat 载荷自检（1）+ 余量
        assert len(seen) <= 6, (
            f"解析了 {len(seen)} 次：没参与的 chunk 不该被解（6 个 chunk 里只有 0 有文本）"
        )


@_case
def case_p0_rebuild_accepts_written_translation() -> None:
    """P0-3：`write` 之后闸门 4 必须 **0 项** —— `written` 条目按**真实译文**重放。

    修前副本硬塞 `original`：源里已是中文、期望值却是英文 ⇒ 必然 `mismatch`
    （真产物 Timeless 上是 4249 项），用户补翻一次就再也过不去。先钉住机制本身：
    `ref_current(written 条目, original)` 是 False、`ref_current(…, 译文)` 是 True ——
    「修好了」不靠记忆，靠这条判据链。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir = _prepare(tmpdir, [])
        members = _first_nbt_group(out_dir)

        probe = dict(members[0])
        probe["translation"] = ["中文P三"]
        assert apply.ref_current(probe, "中文P三") is True, (
            "机制钉子①：三接受的第二条必须命中 —— 修后 `written` 条目靠它恒等"
        )
        stale = dict(members[0], translation=[str(members[0]["original"])])
        assert apply.ref_current(stale, "中文P三") is False, (
            "机制钉子②：老副本（硬塞 original）拿源里已写成的中文去比，两条都不命中"
            " ⇒ 必然 `mismatch` —— 修前就是它报的 4249 项"
        )

        payload = entries.load(out_dir / "entries.json")
        by_uid = {str(entry["uid"]): entry for entry in payload["entries"]}  # type: ignore[index]
        for member in members:
            target = by_uid[str(member["uid"])]
            target["translation"] = ["中文P三"]
            target["status"] = "accepted"
        entries.save(out_dir / "entries.json", payload)

        result = apply.run(str(world), work=work)
        assert result["ok"] is True and result["counts"]["written"] >= 1, result["counts"]
        payload = entries.load(out_dir / "entries.json")
        by_uid = {str(entry["uid"]): entry for entry in payload["entries"]}  # type: ignore[index]
        assert all(by_uid[str(m["uid"])]["status"] == "written" for m in members), "该组必须已 written"

        g = gate(str(world), work=work)
        rebuild = g["checks"][4]
        assert rebuild["ok"] is True, f"写回后闸门 4 必须 0 项: {rebuild['items'][:5]}"
        assert rebuild["items"] == [], "一条都不许有"
        assert g["gate"] == GATE_PASS, f"其余七道本来就绿: {[b['no'] for b in g['gaps']]}"


@_case
def case_p0_rebuild_accepted_still_uses_original() -> None:
    """P0-3 反方向钉子：`accepted`（已翻未写）**必须**仍走 `original`，不得走译文。

    源里还是英文时，副本若取译文会反过来误判「源被改写」；把源偷偷变成中文
    （写回后人工把 status 拨回 accepted 的漂移态）就必须红 —— 若副本对 accepted
    也取译文，这一步会假绿。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir = _prepare(tmpdir, [])
        members = _first_nbt_group(out_dir)

        # ① 已翻未写：源里仍是英文 ⇒ 副本用 original，闸门 4 必须 0 项
        payload = entries.load(out_dir / "entries.json")
        by_uid = {str(entry["uid"]): entry for entry in payload["entries"]}  # type: ignore[index]
        for member in members:
            target = by_uid[str(member["uid"])]
            target["translation"] = ["中文P四"]
            target["status"] = "accepted"
        entries.save(out_dir / "entries.json", payload)
        before = gate(str(world), work=work)
        assert before["checks"][4]["ok"] is True and before["checks"][4]["items"] == [], (
            f"accepted + 英文源必须全绿: {before['checks'][4]['items'][:5]}"
        )

        # ② 源变成中文、条目却不是 written（人工拨回 accepted）⇒ 必须红
        result = apply.run(str(world), work=work)
        assert result["ok"] is True, result["counts"]
        payload = entries.load(out_dir / "entries.json")
        by_uid = {str(entry["uid"]): entry for entry in payload["entries"]}  # type: ignore[index]
        for member in members:
            by_uid[str(member["uid"])]["status"] = "accepted"
        entries.save(out_dir / "entries.json", payload)
        broken = gate(str(world), work=work)
        rebuild = broken["checks"][4]
        assert rebuild["ok"] is False, "accepted 不得走译文分支：源已变中文必须报出"
        assert any("源已被改写" in item for item in rebuild["items"]), rebuild["items"][:3]


@_case
def case_gate_rebuild_after_write_says_rescan() -> None:
    """⑫ 写回后再 `check`：第 4 道 **0 项**（P0-3）；而**源被外人改写**时仍必须报
    「源已被改写…重跑 scan」—— 那条分支的触发器是「源 ≠ 条目记录」，不是「写没写过」。

    修前的报法（写回 ⇒ 4249 项 `ref 不符`）是闸门自己造错了副本；修后照提示重跑
    `scan` 的出路保留给真正的源漂移。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir = _prepare(tmpdir, [])
        payload = entries.load(out_dir / "entries.json")

        # 只接受 `level.dat` 的 `nbt_path` 条目：写一个文件就够，其它组保持原样
        picks = [
            entry
            for entry in payload["entries"]
            if entry.get("status") == "todo"
            and entry.get("source_file") == "level.dat"
            and isinstance(entry.get("loc"), Mapping)
            and entry["loc"].get("type") == "nbt_path"
        ]
        assert picks, "夹具里应有 level.dat 的 nbt_path 条目"
        for entry in picks:
            entry["translation"] = ["测试世界"]
            entry["status"] = "accepted"
        entries.save(out_dir / "entries.json", payload)

        written = apply.run(str(world), work=work)
        assert written["counts"]["files_replaced"] == 1, f"应替换 1 个文件：{written['counts']}"

        # ① 写回后第 4 道 0 项（P0-3）：written 条目按真实译文重放，往返恒等
        after = gate(str(world), work=work)
        rebuild = after["checks"][4]
        assert rebuild["ok"] is True, f"写回后第 4 道必须全绿: {rebuild['items'][:5]}"
        assert after["gate"] == GATE_PASS, f"其余七道本来就绿: {[b['no'] for b in after['gaps']]}"

        # ② 外人改写源（非 written 条目的行）：第 4 道仍必须点明「源已被改写 / 重跑 scan」
        # （`say` 行是 line_key：改一个同长度的词，ref 失配、current 取得到 ⇒ 走 drifted 分支）
        function = world / "datapacks" / "demo" / "data" / "demo" / "function" / "main.mcfunction"
        body = function.read_text(encoding="utf-8")
        assert "say Hello brave adventurer" in body
        function.write_text(body.replace("Hello", "Hillo"), encoding="utf-8")
        broken = gate(str(world), work=work)
        rebuild = broken["checks"][4]
        assert rebuild["ok"] is False, "源被外人改写必须 blocked"
        text = " ".join(rebuild["items"])
        assert "源已被改写" in text, f"必须点明根因是源被改写: {rebuild['items'][:5]}"
        assert "重跑 scan" in text, f"必须给「重跑 scan」的出路: {rebuild['items'][:5]}"

        # ③ 照提示重跑 scan（重取 ref）后恢复通过
        scan.run(str(world), work=work)
        again = gate(str(world), work=work)
        assert again["checks"][4]["ok"] is True, f"重跑 scan 后应恢复：{again['checks'][4]['items']}"


@_case
def case_gate_lang_files_roundtrip_pass() -> None:
    """⑬ 语言文件（`.json` / `.lang` / `.properties`）第 4 道不得按 JSON 解析 ⇒ 必须 pass。

    回归点：M5 前第 4 道的兜底分支把 `.lang` 也 `json.loads` 了一遍（当时没有 `lang_key`
    条目，兜底分支碰不到）；M5 起资源包里三种语言文件都会建条目，用 JSON 解析 `.lang`
    会 100% 失败 ⇒ 整包闸门 blocked。按扩展名分派编码解析（`packs.parse`）才成立。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        pack = _fixtures().make_resourcepack(pathlib.Path(tmpdir))
        work = str(pathlib.Path(tmpdir) / "work")
        scan.run(str(pack), work=work)
        out_dir = pathlib.Path(scan.out_dir_for(str(pack), work))
        payload = entries.load(out_dir / "entries.json")
        kinds = sorted(
            {
                str(entry["loc"].get("extension"))
                for entry in payload["entries"]
                if isinstance(entry.get("loc"), Mapping) and entry["loc"].get("type") == "lang_key"
            }
        )
        assert kinds == ["json", "lang", "properties"], f"三种语言文件都要建条目，实际 {kinds}"
        _empty_glossary(out_dir)  # 第 5 道：冻结术语表（0 行 + 无候选 ⇒ 合法）

        result = gate(str(pack), work=work)
        rebuild = result["checks"][4]
        assert rebuild["ok"] is True, (
            f"第 4 道不得因 `.lang` 不是 JSON 而 blocked：{rebuild['items']}"
        )
        assert result["gate"] == GATE_PASS, f"语言文件包必须 pass: {result['gate']}"


@_case
def case_census_and_recognition_share_one_table() -> None:
    """K1 / D33 / I8：第 1 道（识别）与第 2 道（census）共用同一份命令族登记表。

    任何登记在 `registry.COMMAND_FAMILIES` 里的族，`cmdkit.scan_line()` 都必须
    判为已识别；`known_prefixes()` 必须恰等于该表的键集（D46 起再并上 `macro` 桶：
    宏行不在登记表里，但 census 会统一记成这一个桶，不许当表外前缀）。这样「表外
    前缀」与「unsupported」不可能一边收敛、另一边漏掉（不许两套实现各自维护清单）。
    """
    assert known_prefixes() == frozenset(registry.COMMAND_FAMILIES) | {
        registry.MACRO_FAMILY
    }, "census 白名单必须是 registry.COMMAND_FAMILIES ∪ {macro}（I8 / D46）"
    for family in sorted(registry.COMMAND_FAMILIES):
        # `say @s 0 0 0` 的整段尾部本身就是玩家可见文本（A.4 的裸文本命令），
        # 这里取 `say` 的空行形态；其余族用无组件 / 无位置文本的纯结构形态。
        line = "say" if family == "say" else f"{family} @s 0 0 0"
        scan = cmdkit.scan_line(line)
        assert scan["recognized"] is True, (
            f"登记表里的族 {family!r} 必须判为已认出（否则会发 unsupported）"
        )
        assert scan["family"] == family, f"{family!r} 的 family 应为自身: {scan['family']}"
        assert scan["literals"] == [], f"{family!r} 的无文本形态不得凭空造出字面量"
        assert cmdkit.rebuild_line(line, []) == line, "0 字面量整行重建必须逐字节相同"
    # structural 与 component 两类都必须来自同一张表，不得另有清单
    assert registry.STRUCTURAL_FAMILIES | registry.COMPONENT_FAMILIES | {
        name for name, cls in registry.COMMAND_FAMILIES.items() if cls == "pattern"
    } == frozenset(registry.COMMAND_FAMILIES), "三类集合必须恰好划分登记表"


@_case
def case_p0_save_changed_blocks_before_gate4() -> None:
    """P0-1：`scan` 之后存档被改写 ⇒ 第 0 道先拦，且**排在缺口清单最前面**。

    真事故里这一条被 1,159 条 `ref 不符` 埋在中间，用户看不出根因是「你开过游戏」。
    本用例钉三件事：① 只动 mtime（游戏重写文件就是这个形态）⇒ 第 0 道红、其余七道
    仍绿（不误伤，也不依赖别的道）；② 内容也改了 ⇒ 仍然只有第 0 道先说；③ 缺口文案
    里是文件名 + 时间，**不是条目 uid**（报告里不许把因果倒过来）。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir = _prepare(tmpdir, [])
        baseline = gate(str(world), work=work)
        assert baseline["gate"] == GATE_PASS, "基线必须 pass"
        assert any("存档指纹一致" in note for note in baseline["checks"][0]["notes"]), (
            f"一致时要留一条信息项: {baseline['checks'][0]}"
        )

        # ① 只动 mtime：内容一个字节没改，但「被重写过」这件事已经发生
        region = world / "region" / "r.0.0.mca"
        info = region.stat()
        os.utime(region, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
        touched = gate(str(world), work=work)
        assert touched["gate"] == GATE_BLOCKED, "存档被重写必须 blocked"
        gaps = [bucket["no"] for bucket in touched["gaps"]]
        assert gaps == [0], f"只该第 0 道红（其余七道不受影响），实际 {gaps}"
        text = " ".join(touched["checks"][0]["items"])
        assert "第0道：存档在扫描后被修改" in text, f"结论必须原样带出: {text}"
        assert "region/r.0.0.mca" in text, f"必须点名文件: {text}"
        assert "重跑 scan" in text, f"必须给下一步: {text}"
        uids = {str(entry["uid"]) for entry in entries.load(out_dir / "entries.json")["entries"]}
        assert not any(uid in text for uid in uids), "第 0 道不得列条目 uid（那是后果，不是根因）"

        # ② 内容也改了：源已不可信，但结论仍是同一句、仍在第一位
        import gzip  # noqa: PLC0415 - 仅自测需要

        level = world / "level.dat"
        node = nbt.parse(gzip.decompress(level.read_bytes()))
        nbt.set_str(node, "Data.LevelName", "RenamedAfterScan")
        level.write_bytes(gzip.compress(nbt.dump(node), 9, mtime=0))
        broken = gate(str(world), work=work)
        assert broken["gaps"][0]["no"] == 0, "缺口清单第一条必须是第 0 道"
        assert broken["checks"][0]["ok"] is False
        assert "level.dat" in " ".join(broken["checks"][0]["items"]), "必须点名被改的文件"


@_case
def case_p0_missing_fingerprint_warns_only() -> None:
    """P0-1：老产物没有 `fingerprint.json` ⇒ 只提示、**不拦**，但提示必须真的出现在
    `run()` 的 messages 与 `report.md` 里（`gate()` 里的 `_note` 被吞掉过一次）。

    这条钉子来自独立验收：真图上 `check.run()` 只吐两行（第 4 道、汇总），
    `grep -c 指纹 report.md` = 0 —— 第 0 道静默失效。旧产物会一直存在，所以这条
    必须钉在**用户看得见的那两层**上，而不是 `gate()` 的返回值里。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir = _prepare(tmpdir, [])
        (out_dir / fingerprint.FILE_NAME).unlink()

        broken_state = gate(str(world), work=work)
        first = broken_state["checks"][0]
        assert first["no"] == 0 and first["name"] == "fingerprint"
        assert first["ok"] is True and first["items"] == [], "缺指纹不得产生缺口项"

        result = run(str(world), work=work)
        assert result["ok"] is True, f"缺指纹不得拦: {result['gaps']}"
        text = " ".join(result["messages"])
        assert "指纹缺失" in text, f"降级提示必须提升成 message: {result['messages']}"
        assert "跳过「存档在扫描后被改写」检测" in text, f"必须说明哪条检测没生效: {text}"

        report_text = (out_dir / "report.md").read_text(encoding="utf-8")
        assert "## 闸门提示" in report_text, "report.md 必须有「闸门提示」段"
        assert "指纹缺失" in report_text, "report.md 必须能看到降级提示"
        assert "建议重跑 scan" in report_text, "report.md 必须给出下一步"

        # 损坏的指纹按「缺失」处理（不猜、不拦、同样要说出来）
        (out_dir / fingerprint.FILE_NAME).write_text("{ 半截", encoding="utf-8")
        again = run(str(world), work=work)
        assert again["ok"] is True, "坏指纹同样只提示"
        assert "指纹缺失" in " ".join(again["messages"])


@_case
def case_p0_pass_leaves_note_in_report() -> None:
    """P0-1：指纹一致时也要在 `report.md` / messages 留一行 —— 证明检测真的跑过。

    否则「跑了且干净」与「压根没跑」在报告上长得一模一样，这正是上一轮被验收抓到的
    那个缺口的另一半。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir = _prepare(tmpdir, [])
        result = run(str(world), work=work)
        assert result["ok"] is True, f"基线必须 pass: {result['gaps']}"
        assert any("存档指纹一致" in item for item in result["messages"]), (
            f"一致时也要吐一行信息项: {result['messages']}"
        )
        report_text = (out_dir / "report.md").read_text(encoding="utf-8")
        assert "存档指纹一致" in report_text, "report.md 要能证明第 0 道跑过"
        assert "第 0 道 · 存档在扫描后未被修改" in report_text, "信息项要标明是哪一道"


@_case
def case_p0_session_lock_ignored() -> None:
    """P0-1：`session.lock` 不登记 —— 游戏每次进出世界都重写它，比它必然假漂移。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        fx = _fixtures()
        world = fx.make_world(pathlib.Path(tmpdir) / "in")
        lock = world / "session.lock"
        lock.write_bytes(b"lock-at-scan")
        work = str(pathlib.Path(tmpdir) / "work")
        scan.run(str(world), work=work)
        out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
        _empty_glossary(out_dir)
        assert gate(str(world), work=work)["gate"] == GATE_PASS, "基线必须 pass"

        recorded = fingerprint.load(out_dir)
        assert recorded is not None
        assert not [rel for rel in recorded["files"] if rel.endswith("session.lock")], (
            "session.lock 不得登记"
        )
        lock.write_bytes(b"lock-rewritten-and-longer")
        result = gate(str(world), work=work)
        assert result["gate"] == GATE_PASS, f"session.lock 被重写不算存档改动: {result['gaps']}"


@_case
def case_p0_untracked_file_ignored() -> None:
    """P0-1：扫描之后**新增**的文件不参与比对（取舍见 `fingerprint` 模块头）。

    代价说清楚：扫描后新落一个 `.mca` 不会被报出来。它属于「新增」而不是「被改写」，
    `entries.json` 里没有它的任何 `ref`，所以不会造成半截译文的存档 —— 而「被改写」
    才会让 ref 失效，那才是 P0-1 要拦的东西。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir = _prepare(tmpdir, [])
        recorded = fingerprint.load(out_dir)
        assert recorded is not None
        known = set(recorded["files"])
        (world / "region" / "r.9.9.mca").write_bytes(b"brand new region")
        (world / "screenshots").mkdir()
        (world / "screenshots" / "2026-11-10_00.19.58.png").write_bytes(b"\x89PNG")
        result = gate(str(world), work=work)
        assert result["gate"] == GATE_PASS, f"新增文件不得报 drift: {result['gaps']}"
        assert "region/r.9.9.mca" not in known, "扫描时并不存在，本就不该被登记"
        report = fingerprint.compare(str(world), recorded)
        assert report["missing"] == [] and report["changed"] == [], "逐条比对也必须干净"


@_case
def case_p1_todo_split_in_check_stats() -> None:
    """P1-1：`check` 也记待翻的两个口径，且**不改** `manifest.counts` 的三键形态。

    两个子集之和恒等于 `todo`（这条不变量比逐值断言更耐改夹具）。
    `stats.json` 按模块既有约定只列非零项，所以空槽为 0 时那个键不出现 —— 这是
    4.7 的输出形态，不是漏写。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work, out_dir = _prepare(tmpdir, [])
        result = run(str(world), work=work)
        stats_payload = json.loads((out_dir / "stats.json").read_text(encoding="utf-8"))
        manifest = _manifest_of(out_dir)

    counts = result["counts"]
    assert counts["todo_with_text"] + counts["todo_empty"] == counts["todo"], (
        f"run() 的 counts 拆口径之和必须等于 todo: {counts}"
    )
    group = stats_payload["check"]
    assert group.get("todo_with_text", 0) + group.get("todo_empty", 0) == group.get("todo", 0), (
        f"stats.check 的拆口径之和必须等于 todo: {group}"
    )
    assert set(manifest["counts"]) == {"entries", "todo", "unsupported"}, (
        f"P1-1 不得扩 manifest.counts（4.6 三键）: {sorted(manifest['counts'])}"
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
    print(f"PASS check ({len(_CASES)} cases)")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
