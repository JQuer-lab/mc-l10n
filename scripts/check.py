"""`check` 阶段：八道闸门（翻译前覆盖闸门）+ 第 0 道（存档指纹漂移）。

**第 0 道先跑、先报**：存档在 `scan` 之后有没有被改过（事故经过见 `fingerprint.py`
模块头）。把根因用一句话摆在最前面，后面成片的条目级 `ref 不符` 才读得成「后果」
而不是「谜题」。

三态（口径见 `fingerprint.drift()`，与 `write` 侧共用同一份判定，不各写一套）：

* 指纹缺失（老产物）⇒ 只 `_note` 一句「跳过检测、建议重跑 scan」，**不拦**；
* 一致 ⇒ **静默**（没有消息就是好消息）；
* 有差异 ⇒ `_fail` 一段竖排清单（最多 5 个文件，超出「另有 N 个」），**不列条目 uid**。

八道闸门**全部跑完再汇总**（不第一道失败就 return），缺口清单一一次给全。
下面这份编号清单必须与 `GATE_TITLES`（本模块唯一的闸门登记表）逐条对应，
条数 = `GATE_COUNT - 1`（不含第 0 道）—— 用例 `case_gate_titles_match_module_header`
按这条核对，加一道忘写文档会当场红：

1. `unsupported` 清单为空；
2. `census` 无表外前缀；
3. `registry.check_routes()` 双向断言通过；
4. **重建器往返自检**：按 `group_id` 聚合已认领条目（`loc != null`），构造
   「组内全部槽取 `original`（**已写回的条目取真实译文**，见 `_rebuild_copy`）」的
   临时副本，**每个源文件调用一次** `apply.plan_file()`（同一文件的多组共享一次
   文件级重建，见 `_gate_rebuild`），
   比对**载荷层**是否与源逐字节相同；`.mca` 只校验**本次有条目参与的 chunk**；
   （`kept` / `skipped` 全员不写回的组不入本道，见 `_groups_of()`）
5. `glossary.tsv` 存在且格式合法（允许显式空文件），写 `manifest.glossary_hash`；
6. `overrides.tsv` 格式合法 + 能反查到 `uid` + `ref` 一致，写 `manifest.overrides_hash`；
7. `manifest.scan_failures` 为空；
8. `lists/keep-candidates.tsv` 的保留项候选**已裁决且已生效**（`scan` 是唯一生效点）。

**第 4 道只在 `write` 之前是充分判据。** 它靠 `ref` 与**当前源**比对来证明「定位 + 重建」
忠实，前提是源仍是原文。`write` 之后源已是译文，重建基准随之改变 —— 满足
`_rebuild_stale_reason()` 的三条守卫时记 `stale`（整体仍是 `pass`，差异一条不删，
报告单列「写回后不复检」）；缺任一守卫（旧产物、写回前闸门就没过、写回后又手改了源）
时照旧按缺口报。

职责边界：

* `gate()` **纯只读**：不落盘、不改 `entries.json`，测试可直接调；
* `run()` = `gate()` + 落盘（`gate` / 三个 hash / `empty_input` / `stage`、
  `stats.check`、`report.md` 缺口清单段）；
* **只有 `check` 能写** `gate` / `glossary_hash` / `overrides_hash` / `registry_hash` /
  `empty_input`；其余 `manifest` 键一律不碰。

**容器字节不参与第 4 道比对**：`.mca` 首部会被 `region.rebuild`
重排、chunk 按统一 zlib 6 重压，`.dat` 的 gzip 级别与 `mtime` 由我们固定，源文件不可能
满足这些参数 —— 比容器字节只会得到「必然不等」的假阴性。因此比的是 **NBT 载荷**
（`nbt.dump(nbt.parse(payload))` 与源载荷逐字节相同）与 **文本载体的整行**。
"""

from __future__ import annotations

import hashlib
import pathlib
import time
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import apply
import classify
import cmdkit
import config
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

#: `manifest.gate` 的三个取值。
GATE_UNSET = "unset"
GATE_PASS = "pass"
GATE_BLOCKED = "blocked"

#: `manifest.stage` 的闸门完成值。
STAGE_CHECKED = "checked"

#: 第 5 道闸门报「0 行表 + 有候选」时，建议先冻结多少条。
#: 只是文案里的**起步建议**（候选表按出现次数降序，前 N 行就是最值得先定的），
#: 不参与任何判据 —— 冻 1 条还是 200 条都能过闸门。
SUGGEST_FROZEN = 20


class CheckError(Exception):
    """阶段前置条件不满足（缺 `entries.json` / 源文件缺失）⇒ CLI 退出码 2。"""


# --------------------------------------------------------------------------
# 八道闸门的公共结构
# --------------------------------------------------------------------------


def _check(no: int, name: str, title: str) -> dict:
    return {
        "no": no,
        "name": name,
        "title": title,
        "ok": True,
        "items": [],
        "notes": [],
        # 本道是否「前提已变、沿用旧结论」。只有 `ok=True` 且 `stale=True` 才允许
        # 出现在 `gate()["stale"]` 里（`ok=False` 一律是真缺口）。它不是第三个
        # `gate` 取值：整体结论仍是 `pass`；写成 `gate=stale` 会把单道状态冒充
        # 整体结论，读者分不出「八道全跑过」与「几道沿用」。目前只有第 4 道用。
        "stale": False,
    }


#: 闸门的**唯一登记表**：`(编号, 键名, 标题)`，编号 0 是存档指纹、1–8 是八道闸门。
#:
#: 为什么要一张表：模块头那句「八道闸门」曾经与下面的编号清单各写一份 —— 清单停在
#: 1–7，第 8 道（保留项候选）实现并注册了却没人写进文档，读模块头的人按 1–7 排查，
#: `manifest.gate_gaps` 里的 `no=8` 对不上号。这里是「几道」的唯一来源：`GATE_COUNT`
#: 由它派生，`_gate(no)` 从它取标题，用例核对模块头编号清单与它的条数一致。
GATE_TITLES: Tuple[Tuple[int, str, str], ...] = (
    (0, "fingerprint", "存档在扫描后未被修改"),
    (1, "unsupported", "unsupported 清单为空"),
    (2, "census", "census 无表外前缀"),
    (3, "registry", "registry.check_routes() 通过"),
    (4, "rebuild", "按组重建器往返自检"),
    (5, "glossary", "术语表已冻结且格式合法"),
    (6, "overrides", "overrides.tsv 合法且能反查"),
    (7, "scan_failures", "manifest.scan_failures 为空"),
    (8, "keep_candidates", "保留项候选已裁决且已生效"),
)

#: 闸门总数**含第 0 道**（存档指纹）。模块头的编号清单只列 1–8，条数是 `GATE_COUNT - 1`。
GATE_COUNT = len(GATE_TITLES)


def _gate(no: int) -> dict:
    """按编号建一个闸门桶，键名与标题一律取自 `GATE_TITLES`（不在这里另抄一份）。"""
    for entry_no, entry_name, entry_title in GATE_TITLES:
        if entry_no == no:
            return _check(entry_no, entry_name, entry_title)
    raise KeyError(f"未登记的闸门编号: {no}（合法值见 GATE_TITLES）")


def _fail(bucket: dict, item: str) -> None:
    bucket["ok"] = False
    bucket["items"].append(item)


def _note(bucket: dict, text: str) -> None:
    bucket["notes"].append(text)


# --------------------------------------------------------------------------
# 已知命令前缀（第 2 道）
# --------------------------------------------------------------------------


def known_prefixes() -> frozenset:
    """`census` 的合法桶键：`registry.COMMAND_FAMILIES` 的全部命令首词。

    本函数与 `cmdkit._detect()`（第 1 道 `unsupported` 的识别口径）**共用同一份
    登记表** `registry.COMMAND_FAMILIES` —— 表里 `"pattern"` 八族即 `cmdkit` 的七条正则 +
    三条自有前缀的族名，另两类是实测登记的 `component` / `structural` 族。
    不在表中即**表外前缀**。首词归一化走 `registry.command_word()`，
    与 `detect.count_command()` 同源，不做正则反解。

    `registry.MACRO_FAMILY`（`.mcfunction` 宏行 `$…`）也是合法桶键 —— 它不在
    `COMMAND_FAMILIES` 里（没有「首词 + 参数」形态），但 census 会把宏行统一记成这一个桶。

    再并上配置 `extra_structural_commands` 追加的词（`registry.extra_structural()`）
    —— 否则「第 1 道认出、第 2 道仍判表外」会把闸门卡在同一个地方，人工放行口等于没开。
    """
    return (
        frozenset(registry.COMMAND_FAMILIES)
        | {registry.MACRO_FAMILY}
        | registry.extra_structural()
    )


def _family_hint(out_dir: pathlib.Path) -> str:
    """第 1 / 2 道的**唯一指路文案**（两处必须一模一样，否则人会以为说法不同）。

    三种去向，按「影响面从小到大」排：本图声明 → 全局配置 → 登记表源码。
    """

    return (
        f"若该命令族确实没有玩家可见文本，在 {out_dir / registry.MAP_STRUCTURAL_FILE} "
        "写一行 <首词> 后重跑 check（本图声明，不影响别的图）；"
        "不要改 config.default.json。若族内确有玩家可见文本，必须按现有渠道登记与抽取，"
        "写声明不算修复"
    )


# --------------------------------------------------------------------------
# 第 4 道：重建器往返自检
# --------------------------------------------------------------------------


#: 永不写回的状态：`apply.run()` 只挑 `accepted`，这两态一个字节都不会进源。
#: 第 4 道（重建往返）验的是「写回会不会改坏」，它们**没有写回**，留在本道只会让
#: 「源里已是旧译文 / 锚点残留 / translation 被清空」这类前提问题冒充重建缺陷
#: （归档实测：4 个 `kept` 组报 `E2`，真因是残留锚点，不是重建器）。
_NO_REBUILD_STATUSES = frozenset({"kept", "skipped"})


def _groups_of(payload: Mapping[str, object]) -> Dict[str, List[dict]]:
    """按 `group_id` 聚合**已认领**条目（`loc != null`）；`single` 组天然是单条。

    **全员 `kept` / `skipped` 的组不入表**（见 `_NO_REBUILD_STATUSES`）：
    这两种状态永不写回，本道对它们没有判据可言。注意是「全员」—— 组内只要有一条
    待写（`todo` / `accepted` / `translated`），整组照常重建，一槽不落。
    """
    groups: Dict[str, List[dict]] = {}
    for entry in payload["entries"]:  # type: ignore[index]
        if entry.get("loc") is None:
            continue
        groups.setdefault(str(entry.get("group_id")), []).append(entry)
    return {
        group_id: members
        for group_id, members in groups.items()
        if any(str(item.get("status") or "") not in _NO_REBUILD_STATUSES for item in members)
    }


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

    **不比容器字节**：压缩参数由写入侧统一固定，源文件不可能满足（见模块头）。

    `.mca` **只校验「本次有条目参与的 chunk」**（`chunk_indices`）：本道闸门验的是
    「定位 + 重建」这条链是否忠实，而**只有写回会碰到的 chunk** 的载荷才可能被我们改坏；
    没建条目的 chunk 由 `region.rebuild` 原样搬字节，逐块重解只会把预筛（只在
    有文本的 chunk 上建条目）白省下来的开销又还回去 —— 67194 个 chunk 只 276 个有文本，
    全量重解等于每次 check 多解 66918 棵无关的树。
    `.dat` / `level.dat` / `.nbt` / `.mcfunction` / `.json` 是整文件载体，仍整份校验。
    """
    if source.file_kind == "mca":
        plane = reader.plane_of(source)
        for index in sorted(set(chunk_indices or ())):
            chunk = plane.chunks.get(index)
            if chunk is None or not chunk.nbt_bytes:
                continue  # 解析不了的 chunk 不建条目（scan_failures 另管）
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
                # 物理序号重建（未给值 ⇒ 逐字节原样回写）：走的是写回侧同一条路，
                # 顺带把「纯空白余量不参与定位」这条也纳入恒等自检。
                if cmdkit.rebuild_line_tokens(line, {}) != line:
                    return False, f"{source.rel} 第 {line_no + 1} 行整行重建不一致"
            except cmdkit.CmdkitError as exc:
                return False, f"{source.rel} 第 {line_no + 1} 行不可重建：{exc}"
        return True, ""

    if source.file_kind == "lang":
        # `.lang` / `.properties` 不是 JSON：按扩展名分派编码解析一遍，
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

    三种情形各不相同，混成一条必然出错（就是这么来的）：

    1. `lang_key`：写回目标是同目录的 `zh_cn.*`，源 `en_us.*` 一个字节都不该动 ⇒
       副本永远取 `original`。这与 status 无关，是本道「源逐字节不变」的判据本体。
    2. 已 `written` 的其它载体：`apply.run()` 是 `written` 的**唯一**设置点，它等于
       「这些字已经进了源」。而 `apply.ref_current()` 是三种状态一律接受、**不按 status
       分支**—— 副本硬塞 `original` 就成了「源里中文、期望值英文」⇒ 必然
       `mismatch`（真产物 4249 项），补翻一次就再也过不去。这类条目保留真实译文。
    3. 其余（`accepted` / `translated` / `todo` / `skipped`）：源里仍是英文 ⇒ 必须用
       `original`；用译文反而把「已翻未写」判成不一致（反方向的误判）。
       **这三档还要摘掉 `written_value`**：副本模拟的是「源里还是英文」的写回前状态，
       而锚点记的是「源里现在是什么」。带着锚点进 `apply.ref_current()`，就等于让副本
       承认源里那份中文 —— 于是 `ref` 漂移（本该报「源已被改写」）被改写成一个恒等的
       英文回写，报错变成「重建往返产生变更」，根因反而看不出来了（实测 1 项）。

    `status` 刻意不改写：`plan_file()` 一路只看 `translation` 与 `ref`，不读 `status`
    （`apply.run()` 里那三处 `status == "accepted"` 是挑写回条目的，与重建无关）。
    """
    if str(member.get("status") or "") == "written" and entries.loc_type(member) != "lang_key":
        return dict(member)
    copy = dict(member, translation=[str(member.get("original") or "")], status="accepted")
    copy.pop("written_value", None)
    return copy


def _judge_rebuild_group(
    group_id: str,
    members: Sequence[Mapping[str, object]],
    rel: str,
    verdicts: Sequence[dict],
    bucket: dict,
    recorder: List[str],
    identity_of,
    byte_changed: bool | None = None,
) -> None:
    """按组给出第 4 道结论（批量路径与逐组慢路径共用，**文案逐字一致**）。

    `byte_changed`：慢路径传「本组计划是否改了文件字节」，批量路径传 `None` ——
    批量计划的新字节是整文件的，别组的改动不能算到本组账上。组内 verdict 全是
    `equal` 时 `apply_one()` 一律返回 `None`，本组一个写回目标都没有 ⇒ 字节恒等
    由构造保证；整文件「零 `apply` 却改了字节」的极端情形由调用方整体退回慢路径。
    """
    kinds = [str(item["kind"]) for item in verdicts]
    if any(kind != "equal" for kind in kinds):
        bad = sorted({kind for kind in kinds if kind != "equal"})
        where = f"{group_id}（{rel} · {entries.loc_type(members[0])}）"
        if "mismatch" in bad:
            # 根因几乎总是「源已被改写」：本道闸门拿 `ref` 与**当前源**比对，
            # 写回后源里已是译文，未写回的条目一定 `ref` 不符 ⇒ 只能点明前提，
            # 别让人去查重建器。
            # `current is None` 是「源里定位不到字段」（`_verdicts_of` 的取不到分支），
            # 与 ref 漂移不同因，报错也必须不同，否则照样看不出根因。
            drifted = all(
                item.get("current") is not None
                for item in verdicts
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
            return
        _fail(bucket, f"{where}重建往返产生变更（应恒等）：{bad}")
        recorder.append(group_id)
        return
    if len(kinds) != len(members):
        _fail(bucket, f"{group_id}：逐条判定数 {len(kinds)} 与组内条数 {len(members)} 不符")
        recorder.append(group_id)
        return
    if byte_changed:
        # 语言文件例外：译文写进**同目录的 `zh_cn.*`**，源 `en_us.*` 一个字节
        # 都不该动。它的「往返恒等」体现在 `verdicts` 全是 `equal`（上面已独立断言）
        # 与 `writes` 不指向源文件，而不是「新字节 == 源字节」——拿后者判必然误报。
        _fail(bucket, f"{group_id}（{rel}）重建往返仍改动了文件字节")
        recorder.append(group_id)
        return

    ok, why = identity_of(rel)
    if not ok:
        _fail(bucket, f"{group_id}（{rel}）：{why}")
        recorder.append(group_id)


def _rebuild_stale_reason(
    manifest: Mapping[str, object], out_dir: pathlib.Path, save_clean: bool
) -> str:
    """第 4 道能否按「写回后不复检」处理；返回理由（空串 = 不能，照旧按缺口报）。

    为什么需要这道：第 4 道的判据是「组内全槽取 `original` 重建 ⇒ 源逐字节不变」，
    它成立的前提是**源仍是原文**。`write` 之后源已是译文：已写回的条目按真实译文重建、
    其余仍按 `original`，混合组与特殊载体都可能报差异 —— 于是同一份产物「写回前
    gate=pass、写回后 gate=blocked」，而报告正文还写着写回与验收的实测值。
    归档实测：写回前 0 项，写回后 4 项。

    沿用旧结论要**同时**满足三条，缺一条就照旧报缺口（宁可多报，不猜）：

      1. 写回后源没再被动过（`save_clean`，即第 0 道 pass）—— 否则是「写回后又手改了源」，
         那时第 4 道报的可能是真缺陷；
      2. 指纹停在 `stage=written` —— 这是「当前源就是 `write` 写出的那一版」的**唯一**
         硬证据；`scan` 会把它退回 `scanned`，所以重扫之后本道走的是正常路径；
      3. `manifest.gate_stamp` 记着**写回前**那次 `check` 的 `pass`（schema 同代）——
         没这条记录（旧产物 / 写回前闸门就没过）时不得沿用，本道照旧拦。
    """
    if not save_clean:
        return ""
    recorded = fingerprint.load(out_dir) or {}
    if str(recorded.get("stage") or "") != fingerprint.STAGE_WRITTEN:
        return ""
    stamp = manifest.get("gate_stamp")
    if not isinstance(stamp, Mapping):
        return ""
    if stamp.get("schema") != GATE_STAMP_SCHEMA:
        return ""
    if str(stamp.get("gate") or "") != GATE_PASS:
        return ""
    return (
        "写回前那次 check 已通过（`manifest.gate_stamp` 记有 pass），"
        "且 `write` 已把源改成译文并刷新指纹（`stage=written`）—— "
        "本道的前提「源仍是原文」不再成立，沿用写回前结论、写回后不复检"
    )


def _gate_rebuild(
    payload: Mapping[str, object],
    source_map: Mapping[str, sources.Source],
    bucket: dict,
    recorder: List[str],
) -> dict:
    """第 4 道：重建器往返自检。

    **按源文件批量重建**：同一文件的所有组一次交给 `apply.plan_file()`。
    按组调用做的是同一件文件级工作，代价却随组数线性增长 —— 实测 10061 组里
    5796 组来自同一个语言文件（单组 51 ms，整文件一次 0.08 s）。

    批量计划只用来**给通过的组出结论**：任何一组出现非 `equal`、verdict 缺失，
    或整文件计划抛错，该组（或该文件全部组）退回逐组慢路径，用旧口径原样复现
    精确报错 —— 判定条件一条没放宽。
    """
    reader = apply.Reader(source_map)
    identity: Dict[str, Tuple[bool, str]] = {}
    touched = _touched_chunks(payload)
    groups = _groups_of(payload)
    bucket["groups"] = len(groups)

    #: `source_file → [group_id]`（组名保持字典序，报告顺序与逐组路径一致）
    by_file: Dict[str, List[str]] = {}
    for group_id in sorted(groups):
        rel = str(groups[group_id][0].get("source_file") or "")
        by_file.setdefault(rel, []).append(group_id)
    bucket["files"] = len(by_file)

    #: `group_id → List[verdict]`（批量命中）或 `"slow"`（退回逐组）
    prepared: Dict[str, object] = {}
    for rel, gids in by_file.items():
        source = source_map.get(rel)
        if source is None:
            continue  # 交给逐组路径报「源文件不在输入中」，文案不变
        copies: List[dict] = []
        for group_id in gids:
            copies.extend(_rebuild_copy(member) for member in groups[group_id])
        try:
            plan = apply.plan_file(source, copies, reader=reader)
        except (apply.ApplyError, nbt.NbtError, region.RegionError, sources.SourcesError):
            for group_id in gids:
                prepared[group_id] = "slow"
            continue

        by_uid = {str(item["entry"].get("uid")): item for item in plan["verdicts"]}
        for group_id in gids:
            members = groups[group_id]
            items = [by_uid.get(str(member.get("uid"))) for member in members]
            if any(item is None for item in items) or len(items) != len(members):
                prepared[group_id] = "slow"
                continue
            prepared[group_id] = items

        # 防御：整文件一条 `apply` 都没有却改了字节 ⇒ 重建器自身不等价。
        # 全组退回慢路径，让旧口径的「仍改动了文件字节」原样报出来。
        if (
            not plan.get("langs")
            and plan["new_bytes"] != plan["old_bytes"]
            and all(str(item["kind"]) != "apply" for item in plan["verdicts"])
        ):
            for group_id in gids:
                prepared[group_id] = "slow"

    def identity_of(rel: str) -> Tuple[bool, str]:
        if rel not in identity:
            identity[rel] = _payload_identity(
                source_map[rel], reader, touched.get(rel, set())
            )
        return identity[rel]

    for group_id in sorted(groups):
        members = groups[group_id]
        rel = str(members[0].get("source_file") or "")
        source = source_map.get(rel)
        if source is None:
            _fail(bucket, f"{group_id}：源文件不在输入中（{rel}）")
            continue

        ready = prepared.get(group_id, "slow")
        if ready != "slow":
            _judge_rebuild_group(
                group_id, members, rel, ready, bucket, recorder, identity_of  # type: ignore[arg-type]
            )
            continue

        # 临时副本（不写回 entries.json）：已写回的保留真实译文、其余回到 original，
        # 逐条理由见 `_rebuild_copy` 的 docstring。
        copies = [_rebuild_copy(member) for member in members]
        try:
            plan = apply.plan_file(source, copies, reader=reader)
        except (apply.ApplyError, nbt.NbtError, region.RegionError, sources.SourcesError) as exc:
            _fail(
                bucket,
                f"{group_id}（{rel} · {entries.loc_type(members[0])}）重建失败：{exc}",
            )
            recorder.append(group_id)
            continue

        _judge_rebuild_group(
            group_id,
            members,
            rel,
            plan["verdicts"],
            bucket,
            recorder,
            identity_of,
            plan["new_bytes"] != plan["old_bytes"] and not bool(plan.get("langs")),
        )

    return bucket


# --------------------------------------------------------------------------
# 第 5 / 6 道
# --------------------------------------------------------------------------


def _gate_glossary(out_dir: pathlib.Path, bucket: dict, empty_input: bool) -> str:
    """第 5 道：冻结术语表（+a 三档）。

    | 情形 | 判定 |
    | --- | --- |
    | 文件不存在 | fail（空输入时只记 note，见「空输入」段） |
    | 存在但格式坏 | fail（带行号） |
    | 存在、0 行、候选表**非空** | **fail** —— 0 字节表等于「没建表」，等于把未定稿伪装成已冻结 |
    | 存在、0 行、候选表不可读 / 非 UTF-8 | **fail** —— 表坏了不等于没有候选（反面） |
    | 存在、0 行、候选表也空 | pass —— 本图没有专名要冻结，空表是**唯一可能**的表（唯一例外） |

    为什么 0 行也要拦：`translate` 只比 `glossary_hash`，空表的哈希
    也「一致」⇒ 一路放行；于是 `term_violations()` 空表直接 `return []`，V4 与跨条目
    一致性全部静默失效，人名 243 处一字未译就是这么来的。
    """
    path = out_dir / "glossary.tsv"
    candidates_path = out_dir / "glossary.candidates.tsv"
    digest = glossary.frozen_hash(path)
    # 两条 fail 文案都要给「重跑 check」的命令，图名与产物根不许让执行者自己拼。
    next_check = config.self_command("check", "--work", str(out_dir.parent))
    if not path.is_file():
        if empty_input:
            #  空输入段：`gate = pass（不是 blocked）`；0 条 todo 不发提示词、
            # V4 术语子项天然跳过，术语表无从作用，故不阻断
            _note(bucket, f"空输入：未建术语表，跳过（{path.name} 可后续再建）")
            return digest
        _fail(
            bucket,
            f"缺少冻结术语表 {path}：候选表见 {candidates_path}；"
            f"把候选表里的专名定稿后写进 {path.name}（至少 1 条），再重跑 check。"
            f"下一步：{next_check}",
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
            # 给一个可执行的起点，别让人对着几十行候选发愣。`SUGGEST_FROZEN` 条
            # 是「先冻最关键的一批」的经验值，不改变闸门判据（有候选就得给表）。
            suggest = min(SUGGEST_FROZEN, len(candidates))
            _fail(
                bucket,
                f"冻结术语表 {path} 是 0 行，但候选表里有 {len(candidates)} 条专名待定稿："
                f"{preview}{more}；候选文件 {candidates_path}。"
                f"建议先冻结前 {suggest} 条（候选表前 {suggest} 行，按出现次数降序）"
                "打通流程，后续再补；"
                "0 字节表等于「没建表」——空表照跑会让 V4 术语校验与跨条目一致性"
                "全部静默失效。请给候选表定稿后写进 glossary.tsv 再重跑 check。"
                f"下一步：{next_check}",
            )
            return digest
        _note(
            bucket,
            f"0 行冻结术语表放行：本图没有专名候选（{candidates_path.name} 为空），"
            "空表是唯一可能的表",
        )
    _note(bucket, f"glossary_hash = {digest[:12]}…")
    # 重叠登记是**合法且常见**的（`Smith` / `Smith & Sons`）。但「长词优先」是**逐次出现**
    # 判的：只有当这一次出现被某个已登记长词完整包住，才不单独要求短词。说成无条件的
    # 「短词仅在独立出现时才要求」，人会以为登记了 `RING` 就不必再管 `RED RING` 里的
    # 「金环」—— 而 `RED RING` 自己没登记，那一处照旧要求定译，于是攒出一批莫名其妙的
    # V4 拒收。判据在 `glossary._covered_by_longer()`，这里只把话说准，不参与判定。
    for short, long in glossary.overlapping_terms(frozen):
        _note(
            bucket,
            f"术语表重叠登记：{short} ⊂ {long}。长词优先只在**这一次出现被某个已登记长词"
            f"完整包住**时生效；{short} 只要有任意一次落在长词之外（`{long}` 本身没登记"
            "也算），照旧要求它的定译",
        )
    return digest


def _reverse_stable_keys(payload: Mapping[str, object]) -> Dict[str, str]:
    """`stable_keys` 是 `uid → 序列化串`，第 6 道要的是反向表。"""
    mapping = payload.get("stable_keys")
    if not isinstance(mapping, Mapping):
        return {}
    return {str(value): str(uid) for uid, value in mapping.items()}


def overrides_hash(out_dir: str | pathlib.Path) -> str:
    """`overrides.tsv` 的内容哈希（唯一实现；文件不存在按空字节串哈希）。

    `--only` 重放 `run` 要复验 `overrides_hash` 未变，而它**不得**重跑第 6 道
    闸门（那会重新校验反查关系）—— 所以哈希取法必须是可独立调用的公开函数，
    不能只埋在闸门里（同一口径只写一份）。
    """
    path = pathlib.Path(out_dir) / "overrides.tsv"
    try:
        raw = path.read_bytes() if path.is_file() else b""
    except OSError:
        raw = b""
    return hashlib.sha256(raw).hexdigest()


def _override_satisfied(entry: Mapping[str, object], expected: str) -> bool:
    """`text:` 行是否已在这条载体上生效。

    ① 正是目标状态且 `why` 是 `override:*` —— 人工决定真的落到这条上；
    ② scan 阶段就已判不翻的终态（`kept` / `skipped`，`why` 不是 `override:*`）——
       `LastOutput` 这类固定跳过位不可能被 `validate` 改判（`_OVERRIDE_TERMINAL`），
       要求它们变成 `override:KEEP` 会让整行永远过不了闸门。
    """
    status = str(entry.get("status") or "")
    why = str(entry.get("why") or "")
    if status == expected and why.startswith("override:"):
        return True
    return status in ("kept", "skipped") and not why.startswith("override:")


#: 「已定局」：`validate` 不会再改判、`text:` 行也拦不住的状态。
#:
#: 只读镜像 —— **不 import validate**（check 是只读闸门，反向依赖会把两个阶段绑死），
#: 判据本体在 `validate._OVERRIDE_TERMINAL`，两处必须同步。这里的差别只有一处：
#: `kept` / `skipped` 不列进来 —— 它们正是 `text:` 行**已经生效**的形态（由
#: `_override_satisfied()` 判），列进来会把「已生效」和「已定局、改不动」混成一档。
_SETTLED_STATUSES = frozenset({"written", "written_noop", "unsupported"})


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
        _note(bucket, "overrides.tsv 不存在或为空，视为无人工决定")
        return digest, 0

    reverse = _reverse_stable_keys(payload)
    by_uid = {str(entry.get("uid")): entry for entry in payload["entries"]}  # type: ignore[index]
    by_text: Dict[str, List[Mapping[str, object]]] = {}
    for entry in payload["entries"]:  # type: ignore[index]
        original = str(entry.get("original") or "")
        if original:
            by_text.setdefault(original, []).append(entry)
    risky: List[str] = []
    reopenable_rows, refused_rows = 0, 0
    for key, record in overrides.items():
        lineno = record.get("line")
        #: `text:<原文>` 行按原文命中所有载体，不进 stable_key 反查（那里必然查不到，
        # 会多报一条假错）。只做两件事：ref 自校验 + 「决定确实生效了」。
        if record.get("kind") == "text":
            original = str(record.get("text") or "")
            if record.get("ref") != original:
                _fail(
                    bucket,
                    f"第 {lineno} 行是 `text:` 行，但第三列 ref 与原文不一致"
                    f"（ref {record.get('ref')!r} / 原文 {original!r}）；ref 是原文的自校验位，"
                    "必须逐字相等",
                )
                continue
            matched = by_text.get(original, [])
            if not matched:
                _fail(
                    bucket,
                    f"第 {lineno} 行的 `text:{original}` 在 entries.json 里命中 0 条"
                    "（原文写错、或该文本本轮没被扫出来）",
                )
                continue
            expected = "kept" if record.get("flag") == "KEEP" else "skipped"
            applied = [entry for entry in matched if _override_satisfied(entry, expected)]
            pending = [
                entry
                for entry in matched
                if not _override_satisfied(entry, expected)
                and (
                    str(entry.get("status") or "") not in _SETTLED_STATUSES
                    # `written` 一般算已定局，但「已落盘 + 译文不含中文」的 KEEP
                    # 仍会被 `validate` 改判 ⇒ 那是 pending，不是 settled。
                    or classify.keep_reopenable(entry, record)
                )
            ]
            # 已定局 = 命中项里既不满足、也不等待改判的那部分（written 等）。
            settled = len(matched) - len(applied) - len(pending)
            # 顺序：先报「还有载体等着改判」（最可执行），再报「这行字面完全不起作用」。
            # 混合形态（written + todo）走前者 —— 让用户跑 validate 就能推进，比「全已定局」准确。
            if pending:
                _fail(
                    bucket,
                    f"第 {lineno} 行的 `text:{original}` 尚未生效：命中 {len(matched)} 条，"
                    f"其中 {len(pending)} 条不是 {expected}/override:{record.get('flag')}"
                    f"（如 uid={pending[0].get('uid')} status={pending[0].get('status')}"
                    f" why={pending[0].get('why')}）；先跑 validate（入口会就地应用 overrides）"
                    "或重跑 scan —— check 只读，不替你改条目"
                    "（scan 阶段已判不翻的固定跳过位不计）",
                )
                continue
            if not applied:
                # 全命中项都已定局 ⇒ 这行字面完全不起作用。以前这种行被判「未生效」
                # 永远过不了闸门（validate 又不许改判 written），人工只能删行。
                # 但 `written` + 译文不含中文仍可改判，所以「已落盘」不再等于
                # 「一定拦得住」—— 这里只报事实，不再指向「按 uid 写行」这条死路
                # （stable_key 行同样要被 validate 应用，换写法并不能绕过终态判断）。
                if record.get("flag") == "KEEP":
                    tail = (
                        "已落盘条目只在现行译文不含中文时才接受 KEEP（这类条目落盘后仍是"
                        "英文，改判保留与磁盘一致）；译文已是中文时，保留它等于保留中文"
                    )
                else:
                    tail = (
                        "SKIP 只对还没落盘的条目有意义 —— 已落盘的译文早就在文件里，"
                        "改判 skipped 只会让报告与磁盘对不上"
                    )
                _fail(
                    bucket,
                    f"第 {lineno} 行的 `text:{original}` 命中 {len(matched)} 条，"
                    f"但全部已定局（{settled} 条已落盘 / 已终态），本行不起作用；" + tail,
                )
                continue
            if settled:
                _note(
                    bucket,
                    f"text:{original} 命中 {len(matched)} 条，其中 {settled} 条已定局"
                    "（written 等），本行只对未定局载体生效",
                )
            if record.get("flag") == "SKIP" and classify.visible_english(original):
                risky.append(f"text:{original} · 命中 {len(matched)} 条")
            continue
        uid = reverse.get(key)
        if uid is None:
            _fail(
                bucket,
                f"第 {lineno} 行的 stable_key 在 entries.json 的 stable_keys 里反查不到 uid；"
                f"建议用本轮 entries.json 顶层 stable_keys 的值重写该行",
            )
            continue
        entry = by_uid.get(uid)
        if entry is None:
            _fail(bucket, f"第 {lineno} 行反查到 uid {uid} 但 entries.json 里没有该条目")
            continue
        # `ref` 在 schema 3 已不再落盘（恒等于 `original`，实测 29,630/29,630 条全等），
        # 第三列自校验的比对对象改成条目 `original` —— 与旧 `entry["ref"]` 逐字节相同。
        if record.get("ref") != str(entry.get("original") or ""):
            _fail(
                bucket,
                f"第 {lineno} 行的 ref 与条目 {uid} 不一致（文件 {record.get('ref')!r} / "
                f"条目 {str(entry.get('original') or '')!r}）；建议先重跑 scan 再按新 ref 重写该行",
            )
            continue
        # SKIP 命中即静默吞掉，`Key Card` 这种还含可见英文的条目就这样
        # 无声消失。**语义不变**（命中即 SKIP 是用户手工裁决，不得推翻），只让它可见：
        # 计数进闸门提示 + 明细落 `lists/overrides-risky.txt`。
        if record.get("flag") == "SKIP" and classify.visible_english(
            str(entry.get("original") or "")
        ):
            risky.append(
                f"{entry.get('source_file')} · {entry.get('field_path')} · "
                f"{str(entry.get('original') or '')[:80]}"
            )
        # stable_key 行本来不校验「决定是否生效」（校验要读全量条目，代价在 text: 行那边
        # 已经付过）。但这里有一个**新的死路**：KEEP 行对准已落盘条目时，
        # 译文含中文的不会被 validate 改判，用户在闸门上完全看不到任何提示。这里只计数、
        # 不拦闸门 —— 拦了会让老产物里那些历史行突然全红。
        if (
            record.get("flag") == "KEEP"
            and str(entry.get("status") or "") in classify.REOPENABLE_STATUSES
            and not _override_satisfied(entry, "kept")
        ):
            if classify.keep_reopenable(entry, record):
                reopenable_rows += 1
            else:
                refused_rows += 1
    digest_note = f"overrides_hash = {digest[:12]}…（{len(overrides)} 行）"
    _note(bucket, digest_note)
    # 术语表与 overrides 对同一条原文给出相反结论 ⇒ 报错并给两边行号。
    # 放在通过/失败判定之前：这是「两份人工决定打架」，不是某一行写坏了。
    for conflict in _glossary_override_conflicts(out_dir, overrides, payload):
        _fail(bucket, conflict)
    if reopenable_rows:
        _note(
            bucket,
            f"{reopenable_rows} 行 KEEP 命中已写回、译文不含中文的条目："
            "validate 入口会改判保留（本道只读，本轮不算已生效）",
        )
    if refused_rows:
        _note(
            bucket,
            f"{refused_rows} 行 KEEP 命中已写回、译文含中文的条目：validate 不会改判"
            "（保留它等于保留中文，报告会与磁盘矛盾）",
        )
    # 明细**每轮重写**（含空表）：否则上一轮的名单会留在盘上，报告说「0 条」而文件里
    # 还有一堆旧行，读的人分不清哪个是现状。
    _write_risky_overrides(out_dir, risky)
    if risky:
        _note(
            bucket,
            f"override SKIP 命中但原文仍含可见英文 {len(risky)} 条"
            "（语义不变、照样不翻；明细见 lists/overrides-risky.txt）",
        )
    return digest, len(overrides)


#: SKIP 但仍然「像没翻」的条目清单（人工复核用）。
OVERRIDES_RISKY_NAME = "overrides-risky.txt"

def _write_risky_overrides(out_dir: pathlib.Path, rows: Sequence[str]) -> pathlib.Path:
    """把 SKIP 风险明细写进 `out_dir/lists/overrides-risky.txt`（与报告外置同一目录）。"""
    base = pathlib.Path(out_dir) / "lists"
    base.mkdir(parents=True, exist_ok=True)
    path = base / OVERRIDES_RISKY_NAME
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# 闸门总控
# --------------------------------------------------------------------------


def _gate_fingerprint(root: str, out_dir: pathlib.Path) -> dict:
    """第 0 道：存档在 `scan` 之后有没有被改过。

    **纯只读**：只比对登记过的那批源文件的修改时刻，不读内容、不碰 `entries.json`。
    三态里只有 `drift` 会 `_fail`；`missing`（老产物）与 `ok` 都只留一条**信息项**，
    而信息项一律会由 `run()` 提升成 message、并写进 `report.md` 的「闸门提示」段 ——
    「这行提示被吞掉」就等于这道闸门静默失效（旧产物永远存在，所以这不是一次性问题）。

    为什么必须在第 4 道**之前**：第 4 道是「`ref` 与当前源比对」，存档被改写时它会报
    上千条 `ref 不符` —— 那是**后果**。第 0 道报的是**根因**，且只有一行结论，用户不用
    自己去比 mtime。
    """
    bucket = _gate(0)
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


def _gate_keep_candidates(
    out_dir: pathlib.Path, payload: Mapping[str, object], bucket: dict
) -> None:
    """第 8 道：`lists/keep-candidates.tsv` 的裁决已填且已生效。

    这张表是「整串要不要译」的裁决入口，缺了它，署名 / 品牌 / 罗马数字 / 纯格式串
    会照常进派工、照常被「译」回原文，最后在 `validate` 集中爆成 V5 —— 事后一轮
    裁决加两轮闸门往返。所以它必须在**派工前**拦住：

    | 情形 | 判定 |
    | --- | --- |
    | 无该文件（无候选 / 小图） | pass（不生成空文件，也不拦） |
    | 有 `裁决` 为空的行 | **fail** —— 未裁决就派工 |
    | `裁决` 取值越界 | **fail** —— 带行号，只认「保留」/「照翻」 |
    | `裁决=保留` 但条目仍是 `todo` | **fail** —— 裁决还没生效（`scan` 是唯一生效点） |

    第三条特别重要：裁决只在 `scan` 建条目时生效，填完不重扫的话，`translate` 照样
    把这几条派出去 —— 表面「填过了」，实际一个字都没落到条目上。
    """
    path = out_dir / "lists" / "keep-candidates.tsv"
    rows = glossary.load_keep_candidates(path)
    if not rows:
        _note(bucket, f"无保留项候选表（{path.name}）：本图没有疑似保留的文本")
        return
    # 只有**还会被派工**的候选才必须裁决：同一原文若已被别的判据定了局
    # （`kept/shape`、术语表 identity、override…），它根本进不了派工，
    # 逼人给它填裁决只会制造无意义的往返。
    dispatchable_texts = {
        str(entry.get("original") or "")
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("status") or "") == "todo"
    }
    active = [row for row in rows if str(row["原文"]) in dispatchable_texts]
    dormant = len(rows) - len(active)
    if dormant:
        _note(bucket, f"{dormant} 条候选已被其他判据定论（不进派工），无需裁决")
    invalid = [row for row in active if str(row["裁决"]) and str(row["裁决"]) not in glossary.KEEP_DECISIONS]
    for row in invalid[:10]:
        _fail(
            bucket,
            f"第 {row['行']} 行`裁决`取值越界：{row['裁决']!r}（只认 "
            + " / ".join(f"`{value}`" for value in glossary.KEEP_DECISIONS)
            + f"）；原文 {str(row['原文'])[:40]!r}",
        )
    pending = [row for row in active if not str(row["裁决"])]
    if pending:
        preview = "、".join(f"{str(row['原文'])[:30]}" for row in pending[:5])
        more = f" 等 {len(pending)} 条" if len(pending) > 5 else ""
        _fail(
            bucket,
            f"疑似保留 {len(pending)} 条未裁决（署名 / 品牌 / 罗马数字 / 纯格式串）："
            f"{preview}{more}；在 {path} 的`裁决`列填「保留」或「照翻」后重跑 scan，再 check",
        )
        return
    # 裁决已填：核对「保留」是否真的落到条目上（唯一生效点是 scan）
    kept_texts = {
        str(entry.get("original") or "")
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("why") or "") == "keep:candidate"
    }
    wanted = [row for row in rows if str(row["裁决"]) == "保留"]
    # 只核对**还会被派工**的那批：休眠候选（已被 shape / identity 定局）本来就不该
    # 出现 `keep:candidate`，拿它报「未生效」是假错。
    unapplied = [row for row in active if str(row["裁决"]) == "保留" and str(row["原文"]) not in kept_texts]
    if unapplied:
        preview = "、".join(f"{str(row['原文'])[:30]}" for row in unapplied[:5])
        more = f" 等 {len(unapplied)} 条" if len(unapplied) > 5 else ""
        _fail(
            bucket,
            f"{len(unapplied)} 条裁决「保留」尚未生效：{preview}{more}；"
            f"裁决在 scan 建条目时生效，填完要重跑 scan（{out_dir}）再 check",
        )
        return
    _note(
        bucket,
        f"保留项裁决 {len(rows)} 条：保留 {len(wanted)} 条 / 照翻 "
        f"{sum(1 for row in rows if str(row['裁决']) == '照翻')} 条",
    )


def _glossary_override_conflicts(
    out_dir: pathlib.Path, overrides: Mapping[str, dict], payload: Mapping[str, object]
) -> List[str]:
    """术语表「要译」与 `overrides.tsv`「不译」对同一条原文给出相反结论的行。

    为什么必须报：这两处都是人工决定，谁后生效完全取决于代码里的判定顺序。实测
    同一条原文先被术语表定译、后被写进 `overrides.tsv` 的 KEEP 行，两边都不报错，
    于是译文一会儿有、一会儿没有，人只能靠回忆判断「到底哪个算数」。

    只报**指向不同结果**的情形：术语表说「译成中文」而 overrides 说 KEEP / SKIP。
    两边都指「玩家看英文」的（identity 行 + KEEP）不算冲突 —— 那是同一决定写了两处。
    """
    try:
        frozen = glossary.load_frozen(out_dir / "glossary.tsv")
    except (glossary.GlossaryError, OSError):
        return []
    if not frozen:
        return []
    lines = glossary.load_frozen_lines(out_dir / "glossary.tsv")
    reverse = _reverse_stable_keys(payload)
    by_uid = {str(entry.get("uid")): entry for entry in payload["entries"]}  # type: ignore[index]
    found: List[str] = []
    for key, record in overrides.items():
        flag = str(record.get("flag") or "")
        if flag not in ("KEEP", "SKIP"):
            continue
        if record.get("kind") == "text":
            original = str(record.get("text") or "")
        else:
            uid = reverse.get(key)
            if uid is None:
                continue
            original = str((by_uid.get(uid) or {}).get("original") or "")
        translated = frozen.get(original)
        if translated is None or translated == original:
            continue
        found.append(
            f"原文 {original[:40]!r}：术语表第 {lines.get(original, '?')} 行定为「{translated}」，"
            f"overrides 第 {record.get('line')} 行却是 {flag}（两者指向相反结果）"
        )
    return found


def precheck(root: str, work: str = scan.DEFAULT_WORK) -> dict:
    """只跑第 5 / 8 道（术语表 + 保留项裁决），给 `run` 在 `scan` 之后用。

    为什么只这两道：八道里只有它们是「**人还没准备好**」的闸门 —— 其余六道判的是产物
    与源的一致性，`scan` 刚跑完时必然成立。而 `run` 被定为默认入口「一条命令跑完」，
    有候选的图却注定在 `check` 停一次，那一次的花费（实测 63.9 s，其中第 4 道 62.5 s）
    是纯损失：明明两条 `0.0 s` 的判定就能提前说「先去填表」。

    **判据一条不放宽**：调的是 `gate()` 里同一对实现（`_gate_glossary` /
    `_gate_keep_candidates`），只是不跑其余六道；`check` 之后仍按原样全跑。
    """
    out_dir = scan.out_dir_for(root, work)
    scan.require_entries(out_dir, CheckError)
    try:
        registry.apply_config(config.load(require_key=False), out_dir)
    except config.ConfigError as exc:
        raise CheckError(f"默认配置不可用: {exc}") from exc
    except registry.RegistryError as exc:
        raise CheckError(str(exc)) from exc
    payload = scan.load_entries(out_dir, CheckError)
    manifest = entries.read_json_map(out_dir / "manifest.json")
    problem = scan.schema_error(manifest) or scan.structural_error(manifest, out_dir)
    if problem:
        raise CheckError(problem)
    row_list = list(payload["entries"])  # type: ignore[index]
    todo = sum(1 for entry in row_list if entry.get("status") == "todo")
    empty_input = not row_list or todo == 0

    glossary_bucket = _gate(5)
    _gate_glossary(out_dir, glossary_bucket, empty_input)
    keep_bucket = _gate(8)
    _gate_keep_candidates(out_dir, payload, keep_bucket)
    gaps = [bucket for bucket in (glossary_bucket, keep_bucket) if not bucket["ok"]]
    return {
        "gate": GATE_BLOCKED if gaps else GATE_PASS,
        "out_dir": str(out_dir),
        "checks": [glossary_bucket, keep_bucket],
        "gaps": gaps,
        "empty_input": empty_input,
    }


def gate(root: str, work: str = scan.DEFAULT_WORK) -> dict:
    """跑完第 0 道 + 八道闸门并汇总（**纯只读**，不落盘）；返回 `checks` / `gaps` / `gate`。

    **第 4 道只在写回前是充分判据。** 它靠 `ref` 与当前源比对证明「定位 + 重建」忠实，
    前提是源仍为原文。`write` 之后源已是译文：满足 `_rebuild_stale_reason()` 的三条
    守卫时本道记 `stale`（整体仍 `pass`，报告单列）；缺守卫时才照旧报
    `源已被改写（ref 不符）`，那时才需要重跑 `scan`。
    """
    out_dir = scan.out_dir_for(root, work)
    scan.require_entries(out_dir, CheckError)
    # check 是独立进程入口，配置追加与本图声明的 structural 命令必须在本进程同样生效
    # —— 否则 `scan` 认得出、`check` 第 2 道却判「表外前缀」，人工放行口形同虚设。
    try:
        registry.apply_config(config.load(require_key=False), out_dir)
    except config.ConfigError as exc:
        raise CheckError(f"默认配置不可用: {exc}") from exc
    except registry.RegistryError as exc:
        raise CheckError(str(exc)) from exc
    payload = scan.load_entries(out_dir, CheckError)
    try:
        source_map = {item.rel: item for item in sources.iter_sources(root)}
    except sources.SourcesError as exc:
        raise CheckError(str(exc)) from exc

    manifest = entries.read_json_map(out_dir / "manifest.json")
    #: 旧产物（schema 1）拒跑并提示重扫 —— 阶段链无法从旧结构推出。
    schema_problem = scan.schema_error(manifest)
    if schema_problem:
        raise CheckError(schema_problem)
    #: `structural.tsv` 声明晚于 scan ⇒ 拒跑并提示重扫。声明的效果只在建条目那一刻
    #: 存在，晚写的声明会让第 2 道按新 census 通过、而条目还是旧视图。
    declaration_problem = scan.structural_error(manifest, out_dir)
    if declaration_problem:
        raise CheckError(declaration_problem)
    row_list = list(payload["entries"])  # type: ignore[index]
    todo = sum(1 for entry in row_list if entry.get("status") == "todo")
    # `todo` 混着「有原文」与「空槽」两类，口径与 `scan` 共用一份实现。
    todo_with_text, todo_empty = scan.todo_split(row_list)
    empty_input = not row_list or todo == 0

    checks: List[dict] = []

    # 0. 存档在 scan 之后未被修改
    checks.append(_gate_fingerprint(root, out_dir))

    # 1. unsupported 清单为空
    bucket = _gate(1)
    for entry in row_list:
        if entry.get("status") == "unsupported":
            _fail(
                bucket,
                f"`{entry.get('uid')}` {entry.get('source_file')}：{entry.get('original')!r}"
                f"（why={entry.get('why')}）—— 须补 registry 或显式登记 exempt；"
                + _family_hint(out_dir),
            )
    # 原版闸门：**信息项**，不参与本道判定。它们不是 `unsupported`（有正式条目、
    # 有 why），所以只如实报条数，让人知道「为什么这些语言键没翻」。
    vanilla_rows = [
        entry for entry in row_list if str(entry.get("why") or "") == "scope:vanilla"
    ]
    tier = manifest.get("snapshot_tier")
    if tier is None:
        _note(bucket, "原版闸门未生效：词库档位未定（不得按包格式号猜档）")
    else:
        _note(
            bucket,
            f"原版闸门（档位 {tier}）：{len(vanilla_rows)} 条语言键与官方词库同键同值"
            " ⇒ skipped / scope:vanilla（不删键、不写译文、回落官方中文；不计 unsupported）",
        )
    checks.append(bucket)

    # 2. census 无表外前缀
    bucket = _gate(2)
    known = known_prefixes()
    census = manifest.get("census") if isinstance(manifest.get("census"), Mapping) else {}
    for word, count in sorted(dict(census).items()):
        if not str(word).strip() or str(word) == "<unknown>":
            continue
        if str(word).lower() in known:
            continue
        _fail(
            bucket,
            f"表外前缀 {word!r} × {count}：补 registry.COMMAND_PATTERNS 或显式登记 exempt；"
            + _family_hint(out_dir),
        )
    _note(bucket, f"表内前缀 {len(known)} 个；census {len(census)} 个桶")
    checks.append(bucket)

    # 3. registry 双向断言（用例已随测试搬出 skill，生产只跑这一条）
    bucket = _gate(3)
    try:
        registry.check_routes()
    except AssertionError as exc:
        _fail(bucket, f"registry.check_routes() 失败：{exc}")
    checks.append(bucket)

    # 4. 按组重建器往返
    broken: List[str] = []
    bucket = _rebuild_reused(out_dir, manifest)
    if bucket is not None:
        _note(bucket, REBUILD_REUSE_NOTE)
    else:
        bucket = _gate(4)
        _gate_rebuild(payload, source_map, bucket, broken)
        # 写回之后本道的前提失效（源已是译文）：有写前通过记录时记 `stale`，**不阻断**，
        # 但差异明细一条不删 —— 报告里要能看到「哪些组按写回后的源重建会不一致」。
        stale_reason = (
            _rebuild_stale_reason(manifest, out_dir, checks[0]["ok"]) if not bucket["ok"] else ""
        )
        if stale_reason:
            bucket["stale"] = True
            bucket["stale_reason"] = stale_reason
            bucket["ok"] = True
            _note(bucket, f"写回后不复检：{len(bucket['items'])} 项往返差异按「前提已变」处理")
        _note(
            bucket,
            f"往返自检 {bucket.get('groups', 0)} 组：按源文件批量重建"
            f"（{bucket.get('files', 0)} 次 plan_file 覆盖全文件，逐组判定）",
        )
        _note(bucket, "载荷自检只覆盖参与 chunk（未建条目的 chunk 不解析）")
    checks.append(bucket)

    # 5. 术语表
    bucket = _gate(5)
    glossary_hash = _gate_glossary(out_dir, bucket, empty_input)
    checks.append(bucket)

    # 6. overrides
    bucket = _gate(6)
    overrides_hash, _count = _gate_overrides(out_dir, payload, bucket)
    checks.append(bucket)

    # 7. scan_failures
    bucket = _gate(7)
    failures = manifest.get("scan_failures")
    if isinstance(failures, list):
        for item in failures:
            _fail(
                bucket,
                f"{item.get('source_file')} chunk {item.get('chunk_index')}"
                f"（{item.get('reason', 'SCAN_PARSE')}）—— 不得静默跳过",
            )
    checks.append(bucket)

    # 8. 保留项候选表：裁决已填 + 已生效（排在术语表之后：两处都是「该不该翻」的人工入口）
    bucket = _gate(8)
    _gate_keep_candidates(out_dir, payload, bucket)
    checks.append(bucket)

    gaps = [bucket for bucket in checks if not bucket["ok"]]
    #: 记 `stale` 的道（目前只有第 4 道）：整体 `gate` 仍是 pass，但报告要写明
    #: 「哪几道是沿用旧结论、为什么」—— 否则「闸门通过」会被读成「八道全跑过」。
    stale = [bucket for bucket in checks if bucket.get("stale")]
    return {
        "gate": GATE_BLOCKED if gaps else GATE_PASS,
        "checks": checks,
        "gaps": gaps,
        "stale": stale,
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
            # 候选表裁决也是「闸门结论能否复用」的失效条件：只改这张表、别的都不动时，
            # 第 8 道必须重跑，否则「填了裁决但没重扫」的条目会从复用的闸门底下溜过。
            "keep_candidates_hash": keep_candidates_hash(out_dir),
        },
        "broken_groups": broken,
    }


# --------------------------------------------------------------------------
# 闸门结论复用（`manifest.gate_stamp`）
# --------------------------------------------------------------------------

#: 闸门结论凭据的 schema（格式一变就必须整体失效，不许「旧格式当新格式读」）。
#: 2 起多记 `keep_candidates_hash`：裁决表改了而凭据还能复用，等于让「填了但不重扫」
#: 的那批条目直接从复用的闸门底下溜过去。
#: 3 起多记 `rebuild` 子凭据（只服务第 4 道，见 `rebuild_key()`）。
GATE_STAMP_SCHEMA = 3

#: 第 4 道子凭据在 `gate_stamp` 里的键名。
REBUILD_STAMP_KEY = "rebuild"

#: 第 4 道沿用上次结论时追加的信息项。它**不进凭据**：进了就会一轮一轮地累积
#: （沿用 → 记下含「沿用」的 notes → 下次沿用又把它们读回来再加一条）。
REBUILD_REUSE_NOTE = "第 4 道沿用上次通过结论（产物 / 源 / 载体表 / 代码均未变）"


def keep_candidates_hash(out_dir: str | pathlib.Path) -> str:
    """`lists/keep-candidates.tsv` 的内容哈希（不存在按空字节串哈希）。

    与 `overrides_hash()` 同一作用：它是「闸门结论还能不能复用」的失效开关 ——
    只改裁决表、别的都不动时，必须让复用的闸门凭据立刻作废，否则第 8 道被跳过。
    """
    path = pathlib.Path(out_dir) / "lists" / "keep-candidates.tsv"
    try:
        raw = path.read_bytes() if path.is_file() else b""
    except OSError:
        raw = b""
    return hashlib.sha256(raw).hexdigest()


def _gate_entries_stat(out_dir: pathlib.Path) -> dict:
    """`entries.json` 的 `(size, mtime_ns)` —— 复用凭据里最便宜的那道失效开关。"""
    path = pathlib.Path(out_dir) / "entries.json"
    try:
        stat = path.stat()
    except OSError:
        return {}
    return {"size": int(stat.st_size), "mtime_ns": int(stat.st_mtime_ns)}


def code_fingerprint() -> str:
    """`scripts/*.py` 的 `(名字, 大小, mtime_ns)` 摘要 —— 第 4 道判据的**代码侧**开关。

    改了第 4 道的判据代码却沿用上次结论，等于拿旧结论给新代码背书。glob 一次覆盖
    全部模块（含以后新增的），不必手工维护清单。
    """
    items: List[str] = []
    for path in sorted(pathlib.Path(__file__).resolve().parent.glob("*.py")):
        try:
            stat = path.stat()
        except OSError:
            continue
        items.append(f"{path.name}\t{stat.st_size}\t{stat.st_mtime_ns}")
    return hashlib.sha256("\n".join(items).encode("utf-8")).hexdigest()


def rebuild_key(out_dir: pathlib.Path) -> dict:
    """第 4 道结论的失效条件：产物 / 源 / 载体表 / 代码，四项全不变才认上次的结论。

    **不含术语表**：这正是本道独立凭据的全部意义 —— 第 4 道做的是「按 ref 重建源字节」，
    与术语表定译了什么无关；把它算进 key 就退化成「改术语表陪跑 62.5 秒」。
    """
    recorded = fingerprint.load(out_dir) or {}
    return {
        "entries": _gate_entries_stat(out_dir),
        "fingerprint_digest": str(recorded.get("digest") or ""),
        "registry_hash": registry.registry_hash(),
        "code": code_fingerprint(),
    }


def _rebuild_reused(
    out_dir: pathlib.Path, manifest: Mapping[str, object]
) -> Optional[dict]:
    """第 4 道能否沿用上次结论：能则返回**等价 bucket**，否则 `None`。

    为什么单给这一道做凭据：整体 `gate_stamp` 是全有或全无，改一次术语表就把第 1–8
    道全部重跑，而第 4 道与术语表无关 —— 实测 6 次 `check` 共 438.9 秒，其中 4 次是
    这种陪跑。其余 7 道合计 1.4 秒，再各造一套凭据只会多出失效面、不换来时间。

    只认「干净通过」的记录（`ok` 且非 `stale`、差异为空）：差异项与 stale 判据都是
    **当时那一版产物**的结论，换个时刻未必成立；而且差异项里带路径，塞进凭据就破了
    「凭据只放判据」这条。这两种情形宁可重跑，省下的时间不值这个风险。
    `notes` / `groups` / `files` 一并还原 —— 它们决定报告里那两行信息项，重算就得
    重跑本道，等于没省。
    """
    stamp = manifest.get("gate_stamp")
    if not isinstance(stamp, Mapping) or stamp.get("schema") != GATE_STAMP_SCHEMA:
        return None
    recorded = stamp.get(REBUILD_STAMP_KEY)
    if not isinstance(recorded, Mapping) or not recorded.get("ok"):
        return None
    if recorded.get("items") or recorded.get("stale"):
        return None
    try:
        current = rebuild_key(out_dir)
    except (registry.RegistryError, OSError):
        return None
    if dict(recorded.get("key") or {}) != current:
        return None
    bucket = _gate(4)
    bucket["notes"] = [str(note) for note in (recorded.get("notes") or [])]
    for name in ("groups", "files"):
        if recorded.get(name):
            bucket[name] = int(recorded[name])  # type: ignore[arg-type]
    return bucket


def _rebuild_stamp(result: Mapping[str, object], out_dir: pathlib.Path) -> dict:
    """从本次 `gate()` 的结果里抽出第 4 道，连同它的失效条件一起记下。

    不记差异项：它只在「本道没过」或「写回后不复检」时非空，而这两种情形一律不复用
    （理由见 `_rebuild_reused()`），记下来只是把路径写进凭据。`ok` / `items` / `stale`
    三个字段仍留在结构里，读侧据此判「这条不能复用」。
    """
    for bucket in result["checks"]:  # type: ignore[union-attr]
        if int(bucket.get("no") or 0) != 4:
            continue
        try:
            key = rebuild_key(out_dir)
        except (registry.RegistryError, OSError):
            key = {}
        return {
            "ok": bool(bucket.get("ok")),
            "items": len(bucket.get("items") or []),
            "stale": bool(bucket.get("stale")),
            "notes": [
                str(note)
                for note in (bucket.get("notes") or [])
                if str(note) != REBUILD_REUSE_NOTE
            ],
            "groups": int(bucket.get("groups") or 0),
            "files": int(bucket.get("files") or 0),
            "key": key,
        }
    return {}


def gate_stamp(out_dir: pathlib.Path, result: Mapping[str, object]) -> dict:
    """把本次闸门结论连同**失效条件**一起记下来。

    为什么必须记「凭什么还能用」：`translate` 每轮开头重跑八道闸门，其中第 4 道要对
    每个组调 `apply.plan_file` 做重建往返 —— 实测 5,675 组，这是每轮最贵的一块固定
    开销，而它在「输入与产物都没变」时给出的结论必然相同。

    凭据里**只放判据，不放路径**（同一条路子）：`entries.json` 的
    `(size, mtime_ns)`、存档指纹 digest、四个哈希、schema 号。任何一项变了，
    `gate_stamp_reusable()` 立刻判「不可复用」并退回全量闸门。
    """
    recorded = fingerprint.load(out_dir) or {}
    hashes = result.get("hashes") or {}
    return {
        "schema": GATE_STAMP_SCHEMA,
        "gate": str(result.get("gate") or ""),
        "empty_input": bool(result.get("empty_input")),
        "entries": _gate_entries_stat(out_dir),
        "fingerprint_digest": str(recorded.get("digest") or ""),
        "fingerprint_count": int(recorded.get("count") or 0),
        "glossary_hash": str(hashes.get("glossary_hash") or ""),  # type: ignore[union-attr]
        "overrides_hash": str(hashes.get("overrides_hash") or ""),  # type: ignore[union-attr]
        "registry_hash": str(hashes.get("registry_hash") or ""),  # type: ignore[union-attr]
        "keep_candidates_hash": str(hashes.get("keep_candidates_hash") or ""),  # type: ignore[union-attr]
        # 第 4 道的独立凭据：整体凭据失效（如改了术语表）时，本道仍可能命中。
        REBUILD_STAMP_KEY: _rebuild_stamp(result, out_dir),
    }


def save_state_gate(root: str, out_dir: pathlib.Path) -> dict:
    """第 0 道：存档在 `scan` 之后未被改写。**永远跑，不许省**。

    闸门结论可以复用，这一道不行：它读的是 `fingerprint.json` 的 `(size, mtime_ns)`，
    是毫秒级的 stat 比对，而它挡住的是「半新半旧的存档」这类会毁掉整轮工作的情形。
    """
    return _gate_fingerprint(root, out_dir)


def gate_stamp_reusable(
    out_dir: pathlib.Path, manifest: Mapping[str, object]
) -> Tuple[bool, str]:
    """`manifest.gate_stamp` 还能不能用；返回 `(可复用, 原因)`。

    判定顺序按「查得越便宜越靠前」排：schema → 上次结论 → `entries.json` 的 stat →
    存档指纹 → 四个哈希。**任何一项读不到就当不可复用**（宁可多跑一遍闸门）。
    """
    stamp = manifest.get("gate_stamp")
    if not isinstance(stamp, Mapping):
        return False, "无闸门结论凭据（首轮 / 旧产物）"
    if stamp.get("schema") != GATE_STAMP_SCHEMA:
        return False, f"凭据格式已变（schema={stamp.get('schema')!r}）"
    if str(stamp.get("gate") or "") != GATE_PASS:
        return False, f"上次闸门未过（gate={stamp.get('gate')!r}）"
    if dict(stamp.get("entries") or {}) != _gate_entries_stat(out_dir):
        return False, "entries.json 已变（size / mtime）"
    recorded = fingerprint.load(out_dir) or {}
    if str(stamp.get("fingerprint_digest") or "") != str(recorded.get("digest") or ""):
        return False, "存档指纹已变（scan 之后动过存档）"
    try:
        current = {
            "glossary_hash": glossary.frozen_hash(out_dir / "glossary.tsv"),
            "overrides_hash": overrides_hash(out_dir),
            "registry_hash": registry.registry_hash(),
            "keep_candidates_hash": keep_candidates_hash(out_dir),
        }
    except (glossary.GlossaryError, OSError) as exc:
        return False, f"哈希读不到（{exc}）"
    drifted = [
        name for name, value in current.items() if str(stamp.get(name) or "") != value
    ]
    if drifted:
        return False, f"四哈希已变（{', '.join(sorted(drifted))}）"
    return True, "闸门结论可复用（entries.json / 存档指纹 / 四哈希均未变）"


def refresh_gate_stamp(
    out_dir: pathlib.Path, manifest: Mapping[str, object]
) -> dict:
    """按**当前**产物把凭据里的「失效条件」重签一次。

    为什么必须重签：`translate` 每轮都会改 `entries.json`（`status` / `translation`），
    凭据若一直停在「`check` 看到的那一版 stat」，下一轮必然判「entries.json 已变」——
    复用就永远不会命中，等于白造一个键。

    重签的**只有失效条件**（`entries` stat + 存档指纹摘要）；结论部分（`gate` /
    `empty_input` / 三哈希）一律沿用 `manifest` 里已有的值，**不重判**
    —— 重判就成了「顺手把闸门也重跑一遍」，与复用的目的正相反。
    """
    recorded = fingerprint.load(out_dir) or {}
    previous = manifest.get("gate_stamp")
    rebuild = dict(previous.get(REBUILD_STAMP_KEY) or {}) if isinstance(previous, Mapping) else {}
    return {
        "schema": GATE_STAMP_SCHEMA,
        "gate": str(manifest.get("gate") or ""),
        "empty_input": bool(manifest.get("empty_input")),
        "entries": _gate_entries_stat(out_dir),
        "fingerprint_digest": str(recorded.get("digest") or ""),
        "fingerprint_count": int(recorded.get("count") or 0),
        "glossary_hash": str(manifest.get("glossary_hash") or ""),
        "overrides_hash": str(manifest.get("overrides_hash") or ""),
        "registry_hash": str(manifest.get("registry_hash") or ""),
        # 失效条件，按**现场**重签（不是结论，不重判）：重签发生在闸门刚跑过的同一轮，
        # 此刻的裁决表就是被校验过的那一份。
        "keep_candidates_hash": keep_candidates_hash(out_dir),
        # 子凭据原样带上，**不重签**：它的 key 含 `entries.json` 的 stat，而本函数正是
        # 在 `entries.json` 刚被改过之后调用 —— 重签等于把「产物已变」洗成「没变」，
        # 下一轮第 4 道就会拿旧结论去背书新产物。原样带着，key 自然对不上，本道重跑。
        REBUILD_STAMP_KEY: rebuild,
    }


def _notes_body(result: Mapping[str, object]) -> List[str]:
    """`report.md` 的「闸门提示」段：各道闸门的**信息项**（该道通过时也照列）。

    以前这些 `notes` 只活在 `gate()` 的返回值里：`run()` 不吐 message、`report.md` 不写。
    实测验收时「存档指纹缺失，跳过检测」就这样被吞掉 —— `grep -c 指纹 report.md` = 0，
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


def _gap_body(result: Mapping[str, object], out_dir: pathlib.Path | None = None) -> List[str]:
    """`report.md` 缺口清单段正文（明细走 `_section_body()` 外置）。

    外置的理由与 `report._section_body()` 完全同一份实现：实测第 4 道一次能报
    上千条「按组重建往返」缺口，全内联会把 `report.md` 撑到几 MB、编辑器直接打不开，
    而人要看的只是「哪一道、几项、头几条长什么样」。超出 `INLINE_LIMIT` 的部分写进
    `lists/gate-<no>.txt`（一行一项，可直接 grep），段尾补一行「其余 N 条见 …」。

    **段头与计数仍按全量**：`（5000 项）` 说的是总数，不是内联条数。
    """
    body: List[str] = []
    if result["gate"] == GATE_PASS:
        body.append("闸门通过（`manifest.gate = pass`）。")
        stale = list(result.get("stale") or [])
        if stale:
            nos = "、".join(f"第 {int(bucket['no'])} 道" for bucket in stale)  # type: ignore[index]
            body.append("")
            # 不加这句，「闸门通过」会被读成「八道闸门全部本轮跑过」；实际有若干道是
            # 写回后不复检、沿用旧结论（见「闸门写回后不复检」段）。
            body.append(
                f"其中 {nos} 在写回后**未复检**（前提已变、结论沿旧），"
                "明细见「闸门写回后不复检」段。"
            )
        if result["empty_input"]:
            body.append("")
            body.append(
                "无可译文本（空输入）：第 0 道 + 八道闸门照常执行，`empty_input = true`。"
            )
        return body
    body.append(f"闸门 **blocked**：{len(result['gaps'])} / {len(result['checks'])} 道不通过。")
    for bucket in result["gaps"]:
        body.append("")
        body.append(f"**第 {bucket['no']} 道 · {bucket['title']}**（{len(bucket['items'])} 项）")
        body.append("")
        body.extend(
            report._section_body(
                bucket["items"],
                out_dir,
                f"gate-{bucket['no']}",
                render=_gap_line,
            )
        )
    return body


def _stale_body(result: Mapping[str, object], out_dir: pathlib.Path | None = None) -> List[str]:
    """`report.md` 的「闸门写回后不复检」段正文。

    与「闸门缺口清单」分开成段，因为两者的**语义不同**：缺口是「现在不通过」，本段是
    「现在没法判、沿用写回前的通过结论」。混进缺口段会让 `grep 闸门通过` 读到矛盾的
    两句话（归档实测正是这个问题：抬头 blocked、正文 1435 行「通过」）。

    明细照旧外置（`lists/gate-<no>-post-write.txt`）：写回后的往返差异可能上千条，
    读者要的是「几项、依据是什么、明细在哪」。
    """
    body: List[str] = [
        "以下闸门在 `write` 之后**未复检**：沿用写回前那次 `check` 的结论。",
        "它们不是「本轮通过」，是「前提已变、结论沿旧」—— 差异明细仍全部外置，可逐条查。",
    ]
    for bucket in result["stale"]:  # type: ignore[union-attr]
        body.append("")
        body.append(
            f"**第 {bucket['no']} 道 · {bucket['title']}**"
            f"（{len(bucket['items'])} 项差异，不阻断判定）"
        )
        body.append("")
        reason = str(bucket.get("stale_reason") or "")
        if reason:
            body.append(f"- 依据：{reason}")
            body.append("")
        body.extend(
            report._section_body(
                bucket["items"],
                out_dir,
                f"gate-{bucket['no']}-post-write",
                render=_gap_line,
            )
        )
    return body


def _gap_line(item: object) -> str:
    """缺口段的一行明细（与旧版逐字节一致：`- <item>`）。"""
    return f"- {item}"


def run(root: str, work: str = scan.DEFAULT_WORK) -> dict:
    """执行 `check`（`gate` + 落盘）；返回 `{"ok", "out_dir", "counts", "messages", "gaps"}`。"""
    # 计时必须**包住 `gate()`** —— 八道闸门才是本阶段的全部耗时，落在后面等于只量落盘。
    started = time.monotonic()
    result = gate(root, work)
    out_dir = pathlib.Path(result["out_dir"])
    messages: List[str] = []

    manifest = entries.read_json_map(out_dir / "manifest.json")
    if not manifest:
        raise CheckError("缺少 manifest.json，请先跑 scan")
    manifest["gate"] = result["gate"]
    # 缺口清单（道号 / 标题 / 项数）落进 manifest：报告抬头要在**不重跑闸门**的前提下
    # 说出「哪一道没过」。以前抬头只能写「闸门未过」，正文却印着写回与验收数字 ——
    # 两句话互相矛盾，读者只能靠猜。通过时写空表，避免上一轮的缺口残留。
    manifest["gate_gaps"] = [
        {"no": int(bucket["no"]), "title": str(bucket["title"]), "count": len(bucket["items"])}
        for bucket in result["gaps"]
    ]
    manifest["gate_stale"] = [
        {
            "no": int(bucket["no"]),
            "title": str(bucket["title"]),
            "count": len(bucket["items"]),
            "reason": str(bucket.get("stale_reason") or ""),
        }
        for bucket in result["stale"]
    ]
    manifest["empty_input"] = bool(result["empty_input"])
    manifest["glossary_hash"] = result["hashes"]["glossary_hash"]
    manifest["registry_hash"] = result["hashes"]["registry_hash"]
    manifest["overrides_hash"] = result["hashes"]["overrides_hash"]
    # `stage` 改成派生量 —— 只有「闸门 pass」这一种 `ok` 才 push `checked`
    #（blocked 的 check 没跑完，阶段链停在上一阶段，报告抬头会如实写出来）。
    scan.record_stage(manifest, STAGE_CHECKED, produced=result["gate"] == GATE_PASS)
    # 闸门结论与其失效条件一起落盘（下一轮 `translate` 据此省掉 1–8 道）。
    manifest["gate_stamp"] = gate_stamp(out_dir, result)
    scan.write_manifest(out_dir / "manifest.json", manifest)

    counts = {
        "entries": result["counts"]["entries"],
        "todo": result["counts"]["todo"],
        "todo_with_text": result["counts"]["todo_with_text"],
        "todo_empty": result["counts"]["todo_empty"],
    }
    counter = stats_mod.Stats()
    counter.set("check", "entries", counts["entries"])
    counter.set("check", "todo", counts["todo"])
    # 与 `scan` 同一份拆口径（`stats.COUNT_KEYS` 里的两个新键）
    counter.set("check", "todo_with_text", counts["todo_with_text"])
    counter.set("check", "todo_empty", counts["todo_empty"])
    counter.set("check", "unsupported", 0)
    counter.set("check", "scan_failed", 0)
    # 只替换 `check` 段，其余段原样保留（`stats.merge()` 是唯一写入口）
    stats_payload = stats_mod.merge(
        out_dir, "check", counter.to_dict()["check"], elapsed=time.monotonic() - started
    )
    # 阶段收尾追加一行快照（`stats.check.jsonl`）
    stats_mod.snapshot(out_dir, "check", stats_payload)

    report_path = out_dir / "report.md"
    if not report_path.is_file():
        report_path.write_text("# mc-l10n 验收报告\n", encoding="utf-8")
    report.merge_section(report_path, "闸门缺口清单", _gap_body(result, out_dir))
    # 写回后不复检的那一道：单独成段。它**不阻断**，但与「八道全跑过」不是同一件事，
    # 必须在报告里留下可 grep 的痕迹（`manifest.gate_stale` 是机器可读版本）。
    if result["stale"]:
        report.merge_section(report_path, "闸门写回后不复检", _stale_body(result, out_dir))
    # 信息项单独成段：缺口清单只说「哪几道不通过」，而「第 0 道跑了没有」属于另一类事实
    # —— 它必须在 gate=pass 时也留下痕迹（否则=静默失效）。
    report.merge_section(report_path, "闸门提示", _notes_body(result))

    if result["empty_input"]:
        report.merge_section(report_path, "无可译文本", ["`entries == []` 或 `todo == 0`：本图没有待译文本。"])
        messages.append("无可译文本（空输入）：闸门照跑、产物照写")
    for bucket in result["gaps"]:
        messages.append(f"第 {bucket['no']} 道不通过：{bucket['title']}（{len(bucket['items'])} 项）")
    for bucket in result["stale"]:
        messages.append(
            f"第 {bucket['no']} 道写回后不复检：沿用写回前通过结论"
            f"（{len(bucket['items'])} 项差异按「前提已变」处理，明细见闸门写回后不复检段）"
        )
    # 缺口在前、信息项在后：先给「必须处理的事」，再给「你应该知道的事」。
    messages.extend(_note_messages(result))
    # 报告体积预算**只告警**，不影响 `ok` / `gate`（明细早已外置到 lists）。
    messages.extend(report.budget_warnings(out_dir))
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
