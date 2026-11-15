"""`scan` 阶段：只读盘点，产出 `entries.json` / `manifest.json` / `stats.json` / 候选表
/ 存档指纹 `fingerprint.json`。

规格落点：6.1（扫描流程与扫描期落盘）、4.1 / 4.6 / 4.9（产物与产物根）、2.1（版本
判定链）、5.4 ②（census）、A.8（词库档位）、8.6（重扫搬运与 `.mcl10n.tmp` 检测）、
P0-1（存档在扫描后被改写的硬检测）。

职责边界：

* 本阶段**一个字节都不改 `root` 下的文件**（2.2）：`pack.mcmeta` / `level.dat` /
  `.mca` / `.mcfunction` 全部只读。
* 扫描**最后一步**落 `fingerprint.json`（P0-1）：只登记「本次真正读过的源文件」的
  `(size, mtime_ns)`，不读内容 ⇒ 不是第二次扫描，也不改变「只读」这条性质。
  落盘失败只降级成一条 message（`check` 侧按「指纹缺失」放行），不把 scan 打断在
  一个已经产出完整结果的时刻。
* `detect` 负责「找文本 + 定身份」，`classify` 负责「该不该翻」，本模块只做**编排 +
  产物落盘**，不另写任何一条判定（I8）。
* 重扫搬运用 `entries.carry()`（D17/D19）：旧侧稳定键只取自旧 `stable_keys`，不重算。
* 空输入（5.5）：`todo == 0` 时仍写全部产物，不提前退出、不报错。

`pack` 三类（datapack / resourcepack / shaderpack）**没有游戏版本串**：`pack.mcmeta`
给的是包格式号，经 `snapshot.parse_pack_format()` 只产 `mc_band`，**不得据以反推
游戏版本串或跳档取词库**（A.8）。因此这三类的 `snapshot_tier` 恒为 `null`，除非调用方
用 `--mcver` 显式给出档位；档位为空时 D30 的原版闸门（`scope:vanilla`）不生效，
消息里如实上报，不猜档。

自测：`python scripts/scan.py`，全过打印 `PASS scan` 并以 0 退出。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import pathlib
import re
import sys
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple

import classify
import config
import detect
import entries
import fingerprint
import glossary
import nbt
import packs
import registry
import snapshot
import sources
import stats as stats_mod

#: 产物根默认值（3.5 / 4.9）。
DEFAULT_WORK = "./.mc-l10n"

#: 4.6 `manifest.json` 的固定取值。
#:
#: T06（G3）：`1 → 2`。schema 2 相对 1 的三处结构变化，全部由本模块的
#: `record_stage()` 维护，各阶段**不再自己硬写 `stage`**：
#:
#: * `completed_stages`：**单调追加**的阶段名链（只在本阶段 ok 且确有产出时 push，
#:   同一阶段重复跑不重复 push ⇒ 幂等）；
#: * `attempts`：每阶段跑一次 +1，纯观测，**不参与任何判定**；
#: * `stage`：**派生量** = `completed_stages[-1]`，不再是各阶段自报的值。
#:
#: 旧产物（schema 1）没有 `completed_stages`，「阶段链」与「本阶段是否真的跑完」
#: 无从判定，因此各阶段一律**拒跑并提示重扫**（R4），见 `schema_error()`。
MANIFEST_SCHEMA = 2
STAGE_SCANNED = "scanned"
GATE_UNSET = "unset"

#: T06：六个阶段的**合法取值**。判定从不按顺序推（允许跳级：真图里 `write` 之后可以
#: 直接重跑 `verify`），它只在 `write_manifest()` 里当**名字白名单**用 —— 阶段名写岔
#: （`verifed` / `Verified`）会让报告抬头印出一个谁都不认识的阶段，必须当场炸。
STAGE_ORDER: Tuple[str, ...] = (
    "scanned",
    "checked",
    "translated",
    "validated",
    "written",
    "verified",
)

#: 8.6 #5：残留临时文件后缀（与 `sources.TMP_SUFFIX` 同一来源，I8）。
TMP_SUFFIX = sources.TMP_SUFFIX

#: 4.6 `version_source` 的可选值（判定链的出处标记）。
SRC_LEVEL_DAT = "level.dat:Data.Version.Name"
SRC_MCVER = "--mcver"
SRC_MIN_FORMAT = "pack.mcmeta:min_format"
SRC_MAX_FORMAT = "pack.mcmeta:max_format"
SRC_PACK_FORMAT = "pack.mcmeta:pack_format"
SRC_SUPPORTED = "pack.mcmeta:supported_formats"

#: 不参与 `detect` 的文件种类：语言键与 JSON 载体属 packs 批次（本批不实现）。
_NON_TEXT_KINDS = ("json", "lang", "mcmeta", "other")

#: `why` → 4.6 `manifest.protect` 的规则名（只列保护类，筛除类不计）。
_WHY_TO_RULE = {
    "protect:border": "border",
    "protect:ident": "ident",
    "shape": "keep_shape",
    "scope:level-dat": "scope_exempt:level.dat",
}

#: 有重建器的载体（5.1 `rebuilder` 非空）—— `registry` 是唯一来源（I8）。
_REBUILDABLE_CARRIERS: frozenset = frozenset(
    name for name, carrier in registry.CARRIERS.items() if carrier["rebuilder"]
)

#: 载体表之外的 `loc.type`，各自有独立重建器（8.1）：语言文件 → `packs.py`，
#: 数据包 JSON 字符串 → `apply.plan_json`。`CARRIERS` 是 A.1 的六类存放形态，
#: 不含这两档，故在此单列 —— 但重建器仍各只有一份实现，不属第二份判据（I8）。
_PACK_LOC_TYPES: frozenset = frozenset({"lang_key", "json_string"})


class ScanError(Exception):
    """前置条件不满足（路径 / 类型 / 版本判不出）⇒ CLI 退出码 2。"""


# --------------------------------------------------------------------------
# 产物目录（3.5 / 4.9）
# --------------------------------------------------------------------------


def out_dir_for(root: str, work: str = DEFAULT_WORK) -> pathlib.Path:
    """`<work>/<图名>_<hash8>`；`hash8` 用**传入的 root 串**（I12，不用绝对路径）。"""
    name = pathlib.Path(root).resolve().name or pathlib.Path(root).name or "map"
    digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:8]
    return pathlib.Path(work) / f"{name}_{digest}"


# --------------------------------------------------------------------------
# 版本判定（2.1 三级链）
# --------------------------------------------------------------------------


def _canonical_version(text: str) -> str:
    """归一化版本串：`26.3.0` ⇒ `26.3`，`1.21.11` 保持。"""
    major, minor, patch = snapshot.parse_version(text)
    return f"{major}.{minor}" if patch == 0 else f"{major}.{minor}.{patch}"


def _as_pair(value: object) -> Tuple[int, int] | None:
    """把包格式号取成 `(major, minor)`；`97.1` / `121` / `[121, 0]` 均支持。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return (int(value), 0)
    if isinstance(value, float):
        text = repr(float(value))
        major_text, _, minor_text = text.partition(".")
        try:
            return (int(major_text), int(minor_text or 0))
        except ValueError:
            return None
    if isinstance(value, (list, tuple)):
        items = list(value)
        if len(items) == 2 and all(
            isinstance(item, int) and not isinstance(item, bool) for item in items
        ):
            return (int(items[0]), int(items[1]))
        if items:
            return _as_pair(items[0])
        return None
    if isinstance(value, Mapping):
        for key in ("min_inclusive", "min_format", "min"):
            if key in value:
                return _as_pair(value[key])
        return None
    return None


def _lower_bound(value: object) -> Tuple[int, int] | None:
    """`supported_formats` 的**下界**（2.1：不得取上界）。"""
    if isinstance(value, (list, tuple)):
        items = list(value)
        return _as_pair(items[0]) if items else None
    if isinstance(value, Mapping):
        for key in ("min_inclusive", "min_format", "min"):
            if key in value:
                return _as_pair(value[key])
        return None
    return _as_pair(value)


def _pack_format_of(document: object) -> Tuple[Tuple[int, int], str] | None:
    """按 2.1 的优先级从 `pack.mcmeta` 取 `((major, minor), version_source)`。"""
    if not isinstance(document, Mapping):
        return None
    pack = document.get("pack")
    if not isinstance(pack, Mapping):
        return None
    for key, source_name, reader in (
        ("min_format", SRC_MIN_FORMAT, _as_pair),
        ("max_format", SRC_MAX_FORMAT, _as_pair),
        ("pack_format", SRC_PACK_FORMAT, _as_pair),
        ("supported_formats", SRC_SUPPORTED, _lower_bound),
    ):
        if key not in pack:
            continue
        pair = reader(pack[key])
        if pair is not None:
            return pair, source_name
    return None


def _read_level_dat(source_list: Sequence[sources.Source]) -> nbt.Node | None:
    """取该输入里的 `level.dat` 树；没有或解析失败返回 `None`。"""
    for source in source_list:
        if source.file_kind != "level_dat":
            continue
        try:
            raw = source.read_bytes()
            data = gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw
            return nbt.parse(data)
        except (OSError, EOFError, sources.SourcesError, nbt.NbtError):
            return None
    return None


def _world_version(node: nbt.Node | None) -> Tuple[str, int | None] | None:
    """`(Data.Version.Name 归一化串, Data.DataVersion 或 None)`；取不到返回 `None`。"""
    if node is None:
        return None
    try:
        name_tag = nbt.get_path(node, "Data.Version.Name")
    except nbt.NbtError:
        return None
    if name_tag.type_id != nbt.TAG_STRING:
        return None
    try:
        version = _canonical_version(str(name_tag.value))
    except snapshot.VersionError:
        return None
    data_version: int | None = None
    try:
        sentinel = nbt.get_path(node, "Data.DataVersion")
        if sentinel.type_id == nbt.TAG_INT:
            data_version = int(sentinel.value)
    except nbt.NbtError:
        data_version = None
    return version, data_version


def _pack_mcmeta(source_list: Sequence[sources.Source]) -> sources.Source | None:
    """最外层的 `pack.mcmeta`（zip 内条目按条目内路径深度排序取最浅的一条）。"""
    candidates = [source for source in source_list if source.file_kind == "mcmeta"]
    if not candidates:
        return None
    candidates.sort(
        key=lambda source: (
            len(source.rel.split("::")[-1].split("/")),
            source.rel,
        )
    )
    return candidates[0]


def _resolve_version(
    kind: str, root: str, source_list: Sequence[sources.Source], mcver: str | None
) -> dict:
    """2.1 判定链；判不出且未给 `--mcver` ⇒ `ScanError`（不得静默套默认值）。"""
    normalized_mcver: str | None = None
    if mcver is not None:
        try:
            normalized_mcver = _canonical_version(mcver)
        except snapshot.VersionError as exc:
            raise ScanError(f"--mcver 无法解析: {exc}") from exc

    if normalized_mcver is not None:
        # `--mcver` 为人工强制覆盖，优先于文件内证据（3.6 辅助开关的本意）
        return {
            "mc_version": normalized_mcver,
            "mc_band": snapshot.band_for(normalized_mcver),
            "version_source": SRC_MCVER,
            "data_version": None,
        }

    if kind == "world":
        node = _read_level_dat(source_list)
        found = _world_version(node)
        if found is None:
            raise ScanError(
                f"无法从 {pathlib.Path(root).name}/level.dat 的 Data.Version.Name 判定版本；"
                "请显式传 --mcver <游戏版本串>（如 26.3）"
            )
        version, data_version = found
        return {
            "mc_version": version,
            "mc_band": snapshot.band_for(version),
            "version_source": SRC_LEVEL_DAT,
            "data_version": data_version,
        }

    meta = _pack_mcmeta(source_list)
    if meta is not None:
        try:
            document = json.loads(meta.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError, sources.SourcesError):
            document = None
        parsed = _pack_format_of(document)
        if parsed is not None:
            (major, minor), source_name = parsed
            return {
                "mc_version": None,
                "mc_band": snapshot.parse_pack_format(major, minor, kind),
                "version_source": source_name,
                "data_version": None,
            }
    raise ScanError(
        f"无法从 {pathlib.Path(root).name} 的 pack.mcmeta 判定包格式号；"
        "请显式传 --mcver <游戏版本串>（如 26.3）"
    )


def _tier_for(mc_version: str | None) -> str | None:
    """A.8 词库档位：精确档优先，否则不高于目标的最近档；判不出返回 `None`。"""
    if not mc_version:
        return None
    try:
        probe = snapshot.load()  # 只为定位 data/snap（A.8 的唯一数据来源）
    except (snapshot.SnapshotError, OSError):
        return None
    if probe.path is None:
        return None
    try:
        index = json.loads((probe.path.parent / "index.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    versions = index.get("versions") if isinstance(index, Mapping) else None
    if not isinstance(versions, Mapping) or not versions:
        return None
    try:
        return snapshot.pick_tier(mc_version, versions)
    except (snapshot.TierError, snapshot.VersionError):
        return None


# --------------------------------------------------------------------------
# 探测 + 分类
# --------------------------------------------------------------------------


def _snapshot_for(tier: str | None) -> object | None:
    """按词库档位取官方快照；档位未知或数据缺失 ⇒ `None`（D30 闸门不生效，不猜档）。

    A.8：包类（数据包 / 资源包 / 光影包）**没有游戏版本串**，包格式号只产 `mc_band`，
    不得据以反推版本串或跳档取词库 ⇒ 这三类的 `snapshot_tier` 为 `null`，除非调用方
    用 `--mcver` 显式给出档位。档位为空时原版闸门**不生效**，且必须如实上报。
    """
    if not tier:
        return None
    try:
        return snapshot.load(str(tier))
    except (snapshot.SnapshotError, OSError):
        return None


def _scoreboard_summary(
    refs: Iterable[str], listed: bool, displays: Sequence[Mapping[str, object]]
) -> dict:
    """B6 / I-03b：`manifest.scoreboard` —— objective 显示名的可见性对账。

    * `referenced`：全图被 `scoreboard objectives setdisplay` 引用的 objective 内部名；
    * `listed`：全图是否出现过 `scoreboard objectives list` —— 它会把**全部** objective
      的显示名打进聊天栏，所以只要出现一次，所有显示名都算可见（保守方向：宁可多翻）；
    * `unreferenced_displays`：既没被引用、也没被 `list` 打印的显示名条目（带 `uid` 与
      `field_path`）。只列 scan 阶段仍是 `todo` 的 —— `DisplayName == Name` 那批已被
      I-07 判 `kept / shape:id`，不需要这条判据再救一次。

    `entries.json` 里不新增字段：可见性判据的结论只落在 `status` / `why` 上，清单本身
    是**审计侧**与报告要用的对账信息，故只进 `manifest`。
    """
    referenced = sorted({str(name) for name in refs if str(name)})
    ref_set = set(referenced)
    unreferenced = [
        {
            "objective": str(item.get("objective") or ""),
            "text": str(item.get("text") or ""),
            "field_path": str(item.get("field_path") or ""),
            "uid": str(item.get("uid") or ""),
        }
        for item in displays
        if str(item.get("status") or "") == "todo"
        and str(item.get("field_path") or "")
        and not listed
        and str(item.get("objective") or "") not in ref_set
    ]
    return {
        "referenced": referenced,
        "listed": bool(listed),
        "unreferenced_displays": unreferenced,
    }


def _scan_sources(
    source_list: Iterable[sources.Source], mc_band: str
) -> Tuple[
    dict,
    Dict[str, int],
    List[dict],
    List[dict],
    List[str],
    List[dict],
    int,
    set,
    bool,
    List[dict],
]:
    """逐文件 `detect`；返回 `(payload, census, scan_failures, version_exempt, coupled,
    book_translate, empty_faces, objective_refs, objectives_listed, objective_displays)`。

    `coupled`（P1-D）是全图「被选择器按名引用的实体名」并集，供 `classify` 判
    `kept / coupled`。跨文件的并集是必须的：引用可能在 `.mcfunction` 里，而被引用的
    `CustomName` 在同图某个 `.mca` 的实体 NBT 里。

    `book_translate`（D40）是全图成书里**靠 `translate` 键显示**的页清单。跨文件合并
    同样必须：书在区块里，语言文件在资源包里，两边的键名要在 `manifest` 这一层才对得上。

    `objective_refs` / `objectives_listed` / `objective_displays`（B6 / I-03b）同理：
    `DisplayName` 在 `scoreboard.dat` 里，`setdisplay` 引用可能写在 `.mcfunction` 或
    某个区块的命令方块里 —— 只有全图并集才能判出「哪些显示名根本没人引用」。
    """
    payload = entries.new_payload()
    census: Dict[str, int] = {}
    scan_failures: List[dict] = []
    version_exempt: List[dict] = []
    coupled: set = set()
    book_translate: List[dict] = []
    empty_faces = 0
    objective_refs: set = set()
    objectives_listed = False
    objective_displays: List[dict] = []

    for source in source_list:
        if source.file_kind in _NON_TEXT_KINDS and not (
            detect.is_lang_source(source) or detect.is_data_json_source(source)
        ):
            continue  # mcmeta / 非语言非数据包 json / other 不产出条目（语言文件与
            # 数据包 JSON 除外，M5 的两个新载体：`lang_key` / `json_string`）
        try:
            result = detect.detect_file(source, mc_band)
        except (sources.SourcesError, nbt.NbtError, OSError, detect.DetectError) as exc:
            # 兜底：`detect` 内部已按 6.1 记账，走到这里说明有意料外的读取失败
            scan_failures.append(
                {
                    "source_file": source.rel,
                    "chunk_index": None,
                    "reason": f"{detect.SCAN_PARSE}: {exc}",
                }
            )
            continue
        for entry in result["entries"]:
            payload["entries"].append(entry)
        payload["stable_keys"].update(result["stable_keys"])
        for word, count in result["census"].items():
            census[word] = census.get(word, 0) + int(count)
        scan_failures.extend(result["scan_failures"])
        for chunk in result["skipped_compression"]:
            version_exempt.append({**chunk, "reason": "region:compression"})
        coupled.update(result.get("coupled_names") or [])
        book_translate.extend(result.get("book_translate") or [])
        empty_faces += int(result.get("skipped_empty_faces") or 0)
        objective_refs.update(result.get("objective_refs") or [])
        objectives_listed = objectives_listed or bool(result.get("objectives_listed"))
        objective_displays.extend(result.get("objective_displays") or [])
    return (
        payload,
        census,
        scan_failures,
        version_exempt,
        sorted(coupled),
        book_translate,
        empty_faces,
        objective_refs,
        objectives_listed,
        objective_displays,
    )


def _target_lang_maps(source_list: Iterable[sources.Source]) -> Dict[str, Dict[str, str]]:
    """I-05：`rel(源语言文件) → {键: 目标语言（`zh_cn`）已有值}`。

    为什么要在这里读：语言包常常**已经带中文**（作者发布时附了 `zh_cn.json`，或上一轮
    写过一部分）。以前只在 `write` 阶段判 `skipped_existing`，于是 scan 之后
    `check` / 报告 / `--only` 全都把它当待翻，白跑一遍 API 再在最后丢掉。

    三条口径与 `packs.plan_lang` 保持一致（判据仍只有 `plan_lang` 一份，这里只做读取）：

    * 目标文件不存在 ⇒ 该源没有映射（空），不建键；
    * 目标文件解析失败（坏 JSON / 坏编码）⇒ 当空 —— **不阻断 scan**，写回阶段会自己报；
    * 值的「非空且不等于源值」由 `_classify_all()` 判（R23：等于源值的是上一轮留下的
      英文副本，必须重写，不能跳）。

    返回的键按 `rel` 归一成 `/` 分隔，与 `entry["source_file"]` 同口径比对。
    """
    by_rel = {str(source.rel).replace("\\", "/"): source for source in source_list}
    maps: Dict[str, Dict[str, str]] = {}
    for rel, source in by_rel.items():
        if not packs.is_source_lang(rel):
            continue
        try:
            target_rel = packs.target_name_of(rel)
        except packs.LangError:
            continue
        target = by_rel.get(target_rel.replace("\\", "/"))
        if target is None:
            continue
        try:
            maps[rel] = packs.parse(target_rel, target.read_bytes())
        except (packs.LangError, sources.SourcesError, OSError):
            # 坏文件当空：I-05 是「省一次翻译」，不是校验器。真坏档由 check / write 报。
            maps[rel] = {}
    return maps


def _classify_all(
    payload: dict,
    overrides: Mapping[str, dict],
    vanilla: object | None = None,
    coupled_names: Sequence[str] = (),
    target_maps: Mapping[str, Mapping[str, str]] | None = None,
    objective_unreferenced: Sequence[str] = (),
) -> None:
    """对 `status == "todo"` 的条目调 `classify`；终态条目一律不改写（6.1）。

    `vanilla` 是官方词库（`snapshot.Snapshot`）；给定则对资源包语言键执行 D30 原版闸门。
    `coupled_names`（P1-D）是全图被选择器按名引用的实体名集合，交给 `classify` 判
    `kept / coupled`。`target_maps`（I-05）是 `_target_lang_maps()` 的结果：目标语言里
    已有**不同**的非空译文 ⇒ 直接 `skipped / target:exists`，不调 `classify`、不送翻。
    `objective_unreferenced`（B6 / I-03b）是「没有被 `setdisplay` / `objectives list`
    引用到的 objective 显示名条目 uid」—— 这些名字玩家看不到，翻了也没人看。
    """
    stable_keys = payload["stable_keys"]
    names = set(coupled_names)
    maps = target_maps or {}
    unreferenced = {str(uid) for uid in objective_unreferenced}
    for entry in payload["entries"]:
        if entry.get("status") != "todo":
            continue
        loc = entry.get("loc")
        if isinstance(loc, Mapping) and str(loc.get("type") or "") == "lang_key":
            source_rel = str(entry.get("source_file") or "").replace("\\", "/")
            existing = maps.get(source_rel, {}).get(str(loc.get("key") or ""))
            # R23：等于源值的只是上一轮留下的英文副本（`plan_lang` D41 已开口子），
            # 必须重写；只有**不同的**非空值才算「目标语言已有译文」。
            if existing is not None and existing.strip() and existing != str(
                entry.get("original") or ""
            ):
                # 走 `classify.set_status()` 而不是直接赋值：状态与原因码都要过封闭枚举
                # （模块约定「写 `Entry.why` 前必须过 `validate_why()`」）。
                classify.set_status(entry, "skipped", "target:exists")
                continue
        if str(entry.get("uid") or "") in unreferenced:
            classify.set_status(entry, "skipped", "scoreboard:unreferenced")
            continue
        key_str = str(stable_keys.get(str(entry["uid"])) or "")
        context = {
            "overrides": overrides,
            "stable_key": key_str or None,
            "vanilla": vanilla,
            "coupled_names": names,
        }
        if entry.get("why") == "face:empty-slot":
            status, why = classify.classify_face_empty_slot(entry, context)
        else:
            status, why = classify.classify(entry, context)
        entry["status"] = status
        entry["why"] = why


def _apply_group_collisions(payload: dict, scan_failures: List[dict]) -> int:
    """D20：撞组条目置 `unsupported`，每条冲突记一条 `scan_failures`。"""
    collisions = entries.check_group_collision(payload["entries"])
    if not collisions:
        return 0
    by_group: Dict[str, List[dict]] = {}
    for entry in payload["entries"]:
        by_group.setdefault(str(entry["group_id"]), []).append(entry)
    for collision in collisions:
        group_id = str(collision["group_id"])
        members = by_group.get(group_id, [])
        for entry in members:
            entry["status"] = "unsupported"
            entry["why"] = None
            entry["translation"] = None  # 该组不可写，不留与 unsupported 矛盾的已翻态
        scan_failures.append(
            {
                "source_file": str(members[0]["source_file"]) if members else "",
                "chunk_index": None,
                "reason": f"{detect.SCAN_PARSE}: group collision {group_id}",
            }
        )
    return len(collisions)


def todo_split(items: Sequence[Mapping[str, object]]) -> Tuple[int, int]:
    """P1-1：待翻条目拆两个口径 —— 返回 `(有原文可翻, 空槽)`。

    `todo` 这一个数混着两类完全不同的东西：

    * **有原文**：真正要花钱调模型去翻的；
    * **空槽**（`original` 去掉空白后为空）：游戏留下的占位 —— 告示牌空行、
      空书名、空行 lore，`classify` 会把它们保持 `todo`/`face:empty-slot`，
      而 API 对这种条目也翻不出任何东西。

    只看 `todo` 会把它算进「还剩多少要花钱」，真图里这类条目成百上千，
    于是「还剩 1,200 条待翻」看着吓人、实际只有 300 条要发请求。
    两个口径都由 `scan` / `check` 一起写进 `stats.json`，`manifest.counts`
    仍是原来的三键（4.6 的形态不扩）。
    """
    total = 0
    empty = 0
    for entry in items:
        if str(entry.get("status") or "") != "todo":
            continue
        total += 1
        if not str(entry.get("original") or "").strip():
            empty += 1
    return total - empty, empty


#: T05/R46：命令侧载体类型 —— 只有这两类条目的 `original_component` 是一条运行时
#: 会执行的命令（`cmd_component` 是组件字段定位、不整行执行，不收）。
RUNTIME_OVERRIDE_LOC_TYPES: frozenset = frozenset({"cmd_snbt", "line_key"})

#: T05/R46：「运行时会重写告示牌 / 成书」的键对判据。施工单把前两类写作
#: `front_text.messages` / `written_book_content.pages`，但真实命令里两个键之间
#: 隔着别的 NBT 键（`{front_text:{color:…,messages:[…]}}`、
#: `{"minecraft:written_book_content":{pages:[…]}}`），逐字子串永远匹配不上 ——
#: 故按「一对键都出现在命令文本里」判定；`click_event` 单键即可（真图命中的
#: 形态就是 `click_event:{action:"run_command",…}`）。
RUNTIME_OVERRIDE_KEY_PAIRS: Sequence[Sequence[str]] = (
    ("front_text", "messages"),
    ("written_book_content", "pages"),
    ("click_event",),
)


def _is_runtime_override_command(entry: Mapping[str, object]) -> bool:
    """T05/R46：该条目是不是「运行时会用英文重写牌面/成书」的命令侧条目。"""
    loc = entry.get("loc")
    if not (isinstance(loc, Mapping) and str(loc.get("type") or "") in RUNTIME_OVERRIDE_LOC_TYPES):
        return False
    # `original_component` 是整条命令；缺失时回落 `original`（合成夹具/旧产物容错）
    command_text = str(entry.get("original_component") or "") or str(entry.get("original") or "")
    return any(
        all(key in command_text for key in pair) for pair in RUNTIME_OVERRIDE_KEY_PAIRS
    )


def runtime_override_map(payload: Mapping[str, object]) -> Dict[str, dict]:
    """T05/R46：建「命令侧文本 → 静态牌」的内存映射（**只读纯函数**，不落盘）。

    命令侧条目（`loc.type ∈ {cmd_snbt, line_key}`）的 `original_component` 在玩家
    触发时会用**英文**整面重写静态告示牌 / 成书（R46）—— 静态牌翻得再好也会被盖
    回去。本映射把「命令侧字面量文本」对到「静态 `front_text` 面里同文的位置」，
    供 `report` 单列「运行时会被英文覆盖」段（**只报不改**，R16）。

    * 静态侧：`entries.is_face_entry()` 且 `field_path` 落在 `front_text` 的面
      （施工单 R46 只认正面；`back_text` 不混进本段）。
    * 命令侧：`_is_runtime_override_command()`（判据见常量注释）。
    * 交叉匹配口径（**定死：逐字节精确相等**）：命令侧 `original`（抽出的文本片段，
      如 `TIME`）与静态牌面行 `original` 逐字节比对，仅以 `strip()` 排除空串。
      **不做**去空白 / 大小写归一 —— 真图实测归一（去空白 + 小写）与精确匹配命中
      完全一致（都是 14 值、零差异），取更严格的精确口径，避免把大小写不同的
      「另一个词」误挂到同一块牌上。若未来出现大小写漂移的真图，再议归一。
    * 返回 `{文本: {"static": [...], "commands": [...]}}`，只含非空文本。
    * **状态过滤不在这里做**：失败态集合的定义在 `report`（4.4），scan 不抄第二份
      （I8）—— report 侧拿 `FAILED_STATUSES ∪ {todo, idle_pending}` 再筛。
    """
    static: Dict[str, List[dict]] = {}
    for entry in payload.get("entries") or []:  # type: ignore[union-attr]
        if not entries.is_face_entry(entry):  # type: ignore[arg-type]
            continue
        if "front_text" not in str(entry.get("field_path") or ""):
            continue
        text = str(entry.get("original") or "")
        if not text.strip():
            continue
        static.setdefault(text, []).append(
            {
                "source_file": str(entry.get("source_file") or ""),
                "field_path": str(entry.get("field_path") or ""),
            }
        )

    mapping: Dict[str, dict] = {}
    for entry in payload.get("entries") or []:  # type: ignore[union-attr]
        if not _is_runtime_override_command(entry):  # type: ignore[arg-type]
            continue
        text = str(entry.get("original") or "")
        if not text.strip():
            continue
        slot = mapping.setdefault(text, {"static": static.get(text, []), "commands": []})
        slot["commands"].append(
            {
                "uid": str(entry.get("uid") or ""),
                "status": str(entry.get("status") or ""),
                "source_file": str(entry.get("source_file") or ""),
            }
        )
    return mapping


def _counts_of(payload: Mapping[str, object]) -> Dict[str, int]:
    """按状态统计（4.6 `counts` 与 CLI 摘要共用）。

    P1-1：除按状态分桶外，另给 `todo` 拆两个派生口径（`todo_with_text` /
    `todo_empty`，见 `todo_split`）。它们**不是**状态名，只是同一批 `todo`
    条目的两个子集大小，因此不进 `manifest.counts`。
    """
    tally: Dict[str, int] = {
        "entries": 0,
        "todo": 0,
        "todo_with_text": 0,
        "todo_empty": 0,
        "unsupported": 0,
        "kept": 0,
        "skipped": 0,
        "translated": 0,
    }
    for entry in payload["entries"]:  # type: ignore[index]
        tally["entries"] += 1
        status = str(entry.get("status") or "")
        tally[status] = tally.get(status, 0) + 1
        if status == "todo":
            if str(entry.get("original") or "").strip():
                tally["todo_with_text"] += 1
            else:
                tally["todo_empty"] += 1
    return tally


def _book_translate_summary(
    records: Sequence[Mapping[str, object]], payload: Mapping[str, object]
) -> dict:
    """D40：`manifest.book_translate` —— `translate` 页在**语言文件这一侧**的对账摘要。

    `translate` 页的书页一个字节都不改（需求 §三「不做覆盖」），中文写进资源包
    `zh_cn.*` 的同名键，所以「这些页到底翻到没有」只能在语言文件这一侧核对：

    * `pages`：全图靠 `translate` 键显示的书页数；
    * `books`：这些页分布在几本书里（按容器路径去重）；
    * `keys`：去重后的键名个数；
    * `uncovered`：书里引用了、但**没有任何 `lang_key` 条目提供该键**的键名（字典序）。
      非空 ⇒ 玩家切到简体中文仍会看到英文，属交付缺口，必须在报告里显形。

    覆盖率只按「条目里的 `loc.key`」算，不读文件 —— `scan` 阶段本来就刚把语言文件
    逐键变成了条目，这是同一份数据，不另开一条读盘路径。
    """
    lang_keys = set()
    for entry in payload.get("entries") or []:  # type: ignore[union-attr]
        loc = entry.get("loc")
        if isinstance(loc, Mapping) and loc.get("type") == "lang_key":
            key = str(loc.get("key") or "")
            if key:
                lang_keys.add(key)
    containers = {str(item.get("container") or "") for item in records}
    keys = set()
    for item in records:
        for key in item.get("keys") or []:  # type: ignore[union-attr]
            keys.add(str(key))
    return {
        "pages": len(records),
        "books": len({name for name in containers if name}),
        "keys": len(keys),
        "uncovered": sorted(key for key in keys if key not in lang_keys),
    }


def _protect_rules(payload: Mapping[str, object]) -> List[str]:
    """4.6 `manifest.protect`：本次实际生效的保护规则名（字典序、去重）。"""
    used = set()
    for entry in payload["entries"]:  # type: ignore[index]
        code = entry.get("why")
        if not isinstance(code, str):
            continue
        if code.startswith("exempt:"):
            used.add(code.split(":", 1)[1])
        elif code in _WHY_TO_RULE:
            used.add(_WHY_TO_RULE[code])
    return sorted(used)


#: I-11：合法命令首词的形态（与 `registry.command_word()` 的归一口径一致，只多一个长度限）。
_COMMAND_WORD_FULL = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def _registry_coverage(payload: Mapping[str, object]) -> dict:
    """4.6 `registry_coverage`：被 `registry` 认领（载体有重建器）的条目数 + 缺口清单。

    I-11：`missing` 只统计 **`loc is None`** 的条目（真·无载体 = 真·表外命令）。
    此前对**所有**未认领条目取首词，把 `text_display` 的正文（`0..9`、`↷`、牌面
    分隔线）也算成「缺 14 个命令」—— 那些条目有 `loc`，只是重建器不在 `CARRIERS` 里，
    与「命令表缺族」是两件事。首词还要过命令字形态，空串 / 标点一律丢掉。
    """
    covered = 0
    missing = set()
    for entry in payload["entries"]:  # type: ignore[index]
        loc = entry.get("loc")
        if isinstance(loc, Mapping) and (
            str(loc.get("carrier") or "") in _REBUILDABLE_CARRIERS
            or str(loc.get("type") or "") in _PACK_LOC_TYPES  # 语言文件走 packs.py、
            # 数据包 JSON 走 apply.plan_json —— 两者的重建器都不在 CARRIERS 里
        ):
            covered += 1
            continue
        if loc is not None:
            # 有载体、只是不在这张「一份实现」的表里 ⇒ 归 unsupported / 逐条 why 去说，
            # 不是「命令表缺族」。放进 missing 只会把报告的数字变成噪音。
            continue
        text = str(entry.get("original") or "").strip().lstrip("/")
        word = text.split()[0].lower() if text else ""
        if _COMMAND_WORD_FULL.match(word):
            missing.add(word)
    return {"registered": covered, "missing": sorted(missing)}


def _find_tmp_files(root: str) -> List[str]:
    """8.6 #5：列出 `root` 下残留的 `*.mcl10n.tmp`（只上报，不删除）。"""
    base = pathlib.Path(root)
    if not base.is_dir():
        return []
    found: List[str] = []
    for path in sorted(base.rglob(f"*{TMP_SUFFIX}")):
        if path.is_file():
            found.append(path.relative_to(base).as_posix())
    return found


# --------------------------------------------------------------------------
# 落盘
# --------------------------------------------------------------------------


def _write_json(path: pathlib.Path, payload: object) -> None:
    """UTF-8 无 BOM、`ensure_ascii=False`、缩进 2、末尾换行（8.1 同口径）。"""
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------
# 4.6 `manifest.json` 的读写与阶段链（T06 / G3）
# --------------------------------------------------------------------------


def read_manifest(out_dir: str | pathlib.Path) -> dict:
    """读 `manifest.json`；不存在 / 不可解析 / 根节点不是对象 ⇒ 空 dict（宽容）。"""
    path = pathlib.Path(out_dir) / "manifest.json"
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def schema_error(manifest: Mapping[str, object]) -> str | None:
    """旧产物（`manifest.schema != 2`）的**拒跑提示**（R4）；当前产物返回 `None`。

    为什么必须拒跑而不是「按缺键兜底」：schema 2 的 `stage` 是 `completed_stages[-1]`
    的派生量，「本阶段跑完没有」这件事在 schema 1 里根本无法表达（旧产物只有一个
    自报的 `stage`）。按缺键兜底会让报告抬头、闸门复用、拒收历史三处同时读到
    假结论 —— 那比让人重扫一次贵得多。

    提示必须是**可执行**的：只说「重跑 scan」，且点明不会丢已翻内容（`scan` 按
    `entries.stable_keys` 搬运旧译文，D17/D19）。
    """
    schema = manifest.get("schema")
    if schema == MANIFEST_SCHEMA:
        return None
    if not manifest:
        # 空 dict（文件缺失 / 损坏）走各阶段自己的「缺少产物，请先跑 scan」，不在这里重复。
        return None
    found = "缺失" if schema is None else repr(schema)
    return (
        f"产物由旧版 scan 生成（manifest.schema={found}，当前需要 {MANIFEST_SCHEMA}）："
        "schema 2 把 `stage` 改成 `completed_stages[-1]` 的派生量，旧产物无从判定"
        "「哪个阶段真的跑完了」。请重跑 scan（不会丢已翻内容：重扫按 stable_keys 搬运"
        "旧译文）后继续"
    )


def stage_of(manifest: Mapping[str, object]) -> str:
    """`stage` 的派生口径（T06 不变量）：`completed_stages[-1]`，缺键时退回 `stage`。

    为什么留 `stage` 这条退路：手工构造 / 被测试改写过的 manifest 可能只有 `stage`。
    派生量优先，`stage` 只在阶段链为空时作兜底 —— 两者在正常产物里恒等（见
    `write_manifest()` 的断言）。
    """
    completed = manifest.get("completed_stages")
    if isinstance(completed, list) and completed:
        return str(completed[-1])
    return str(manifest.get("stage") or "")


def record_stage(manifest: dict, stage: str, *, produced: bool = True) -> dict:
    """把「本阶段跑了一次」记进 `manifest`：`attempts += 1`，必要时 push 阶段链。

    * `attempts[stage] += 1`：**每跑一次就 +1**（含失败重试），纯观测值，
      任何判定都不许读它；
    * `completed_stages`：只在 `produced=True`（本阶段 ok **且确有产出**）时追加，
      且**同一阶段不重复追加**（重复跑幂等）；
    * `stage`：写完恒等于 `completed_stages[-1]`（不变量由 `write_manifest()` 断言）。
    """
    attempts = manifest.get("attempts")
    if not isinstance(attempts, dict):
        attempts = {}
    attempts[str(stage)] = int(attempts.get(str(stage)) or 0) + 1
    manifest["attempts"] = attempts

    completed = manifest.get("completed_stages")
    completed = [str(name) for name in completed] if isinstance(completed, list) else []
    if produced and str(stage) not in completed:
        completed.append(str(stage))
    manifest["completed_stages"] = completed
    # 派生量：阶段链非空就取末位；空链（只可能是 `produced=False` 的首个阶段）保留
    # 传入值，`stage` 仍是「最近一个跑完的阶段」。
    if completed:
        manifest["stage"] = completed[-1]
    else:
        manifest.setdefault("stage", "")
    return manifest


def write_manifest(path: str | pathlib.Path, manifest: Mapping[str, object]) -> None:
    """写 `manifest.json` 的**唯一出口**：先把 `stage == completed_stages[-1]` 钉住。

    这条断言是 T06 的核心不变量：任何阶段忘了走 `record_stage()` 而是硬写 `stage`
    （G3 之前 `check` / `apply` / `translate` / `validate` / `report` 各写各的），
    会在这里当场炸掉，而不是在几周后被人从报告抬头里读出一句假话。
    """
    completed = manifest.get("completed_stages")
    if isinstance(completed, list) and completed:
        expected = str(completed[-1])
        actual = str(manifest.get("stage") or "")
        assert actual == expected, (
            f"manifest.stage 必须是 completed_stages[-1]（期望 {expected!r}，实际 {actual!r}）："
            "阶段名只能由 record_stage() 派生，不许硬写"
        )
        # QA 观察 1：`STAGE_ORDER` 不是文档摆件 —— 它在**唯一写出口**上守一件事：
        # 阶段名写岔（`verifed` / `Verified`）时，报告抬头会印出一个谁都不认识的阶段，
        # 而 `stage_of()` 会把它当成合法值一路传下去。这里当场炸，比事后读假话便宜。
        unknown = [str(name) for name in completed if str(name) not in STAGE_ORDER]
        assert not unknown, (
            f"completed_stages 里出现未知阶段名 {unknown}（合法值：{list(STAGE_ORDER)}）"
        )
    _write_json(pathlib.Path(path), dict(manifest))


def _carry_previous(out_dir: pathlib.Path, payload: dict, messages: List[str]) -> dict:
    """8.6 重扫搬运：旧 `entries.json` 存在则按 D17/D19 搬运译文与人工决定。"""
    path = out_dir / "entries.json"
    if not path.is_file():
        return {"carried_translation": 0, "carried_manual": 0, "missed": 0}
    try:
        previous = entries.load(path)
    except (entries.EntriesError, entries.SchemaError) as exc:
        messages.append(f"旧 entries.json 无法读取，本次不搬运（{exc}）")
        return {"carried_translation": 0, "carried_manual": 0, "missed": 0}
    carried = entries.carry(previous, payload)
    if carried["carried_translation"] or carried["carried_manual"]:
        messages.append(
            f"重扫搬运：译文 {carried['carried_translation']} 条、"
            f"人工决定 {carried['carried_manual']} 条"
        )
    return carried


def _write_fingerprint(
    out_dir: pathlib.Path, root: str, messages: List[str]
) -> dict | None:
    """P0-1：把「本次扫描读了哪些源文件、各自多大 / 何时改」落到 `fingerprint.json`。

    失败的两种情形都**不抛**（scan 的产物此时已经齐了，抛出去只会白扔一轮扫描）：

    * `FingerprintError`：清点或落盘失败 ⇒ 一条 message，`check` 侧按「指纹缺失」放行；
    * 源文件在扫描与拍指纹之间被删 ⇒ 少登记一条，下一次比对会以「缺失」报出来。

    返回写下的那份指纹（落盘失败返回 `None`）。
    """
    try:
        payload = fingerprint.write(out_dir, root, stage=fingerprint.STAGE_SCANNED)
    except fingerprint.FingerprintError as exc:
        messages.append(f"存档指纹未能落盘：{exc}（check 将跳过存档变更检测，建议重跑 scan）")
        return None
    messages.append(
        f"存档指纹：{payload['count']} 个源文件已登记（{fingerprint.FILE_NAME}）"
        "—— 若扫描后开过游戏，check / write 会直接点出这一条"
    )
    return payload


def run(root: str, work: str = DEFAULT_WORK, mcver: str | None = None) -> dict:
    """执行 `scan`；返回 `{"ok", "out_dir", "counts", "messages"}`。"""
    messages: List[str] = []
    # 不调模型的阶段：缺 `DASHSCOPE_API_KEY` 不得阻塞（本批变更 0）
    try:
        cfg = config.load(require_key=False)
    except config.ConfigError as exc:
        raise ScanError(f"默认配置不可用: {exc}") from exc
    # I-02：把 `extra_structural_commands` 灌进登记表视图（本进程内 `cmdkit._detect`
    # 立刻按 structural 认这些词、0 字面量）。census / coverage 都基于同一份视图。
    extra_structural = registry.apply_config(cfg)
    if extra_structural:
        messages.append(
            f"配置追加 structural：{len(extra_structural)} 族"
            f"（{', '.join(sorted(extra_structural))}）"
            "—— 按「无玩家可见文本」处理，不抽字面量"
        )

    try:
        detail = sources.detect_kind_detail(root)
        kind = str(detail["kind"])
        source_list = list(sources.iter_sources(root))
    except sources.SourcesError as exc:
        raise ScanError(str(exc)) from exc

    version = _resolve_version(kind, root, source_list, mcver)
    mc_band = str(version["mc_band"])
    tier = _tier_for(version["mc_version"])
    vanilla = _snapshot_for(tier)
    if kind != "world" and version["mc_version"] is None:
        messages.append(
            f"{kind} 无游戏版本串：mc_band 由包格式号判定，snapshot_tier=null、"
            "D30 原版闸门不生效（A.8 不得反推版本串；需要它请用 --mcver 指定档位）"
        )
    elif tier is None:
        messages.append("词库档位判不出：check 将 blocked，可用 --mcver 或补 data/snap")
    elif version["mc_version"] and tier != version["mc_version"]:
        messages.append(f"词库档位取不到精确档，退到 {tier}（A.8，report 须标注）")
    if tier is not None and vanilla is None:
        messages.append(f"词库档位 {tier} 取不到快照：D30 原版闸门不生效（检查 data/snap）")

    (
        payload,
        census,
        scan_failures,
        version_exempt,
        coupled,
        book_translate,
        empty_faces,
        objective_refs,
        objectives_listed,
        objective_displays,
    ) = _scan_sources(source_list, mc_band)

    out_dir = out_dir_for(root, work)
    out_dir.mkdir(parents=True, exist_ok=True)

    overrides = classify.load_overrides(out_dir / "overrides.tsv")
    scoreboard = _scoreboard_summary(objective_refs, objectives_listed, objective_displays)
    # I-05：目标语言里已有的非空译文由 scan 阶段就跳过（不等到 write）。
    # B6：没被 setdisplay / objectives list 引用到的 objective 显示名也在这里跳过。
    _classify_all(
        payload,
        overrides,
        vanilla,
        coupled,
        _target_lang_maps(source_list),
        [str(row["uid"]) for row in scoreboard["unreferenced_displays"]],
    )
    carried = _carry_previous(out_dir, payload, messages)
    collisions = _apply_group_collisions(payload, scan_failures)

    for name in _find_tmp_files(root):
        messages.append(f"发现残留临时文件 {name}：不作为输入、本次不清理（8.6 #5）")
    for item in version_exempt:
        messages.append(
            f"chunk 压缩类型不支持，原样保留：{item['source_file']} #{item['chunk_index']}"
        )

    entries.save(out_dir / "entries.json", payload)
    glossary.write_candidates(
        out_dir / "glossary.candidates.tsv", glossary.candidates(payload["entries"])
    )

    counts = _counts_of(payload)
    protect = _protect_rules(payload)
    coverage = _registry_coverage(payload)
    book_summary = _book_translate_summary(book_translate, payload)

    manifest = {
        "schema": MANIFEST_SCHEMA,
        "root": root,
        "kind": kind,
        "mc_version": version["mc_version"],
        "mc_band": mc_band,
        "version_source": version["version_source"],
        "data_version": version["data_version"],
        "counts": {name: counts.get(name, 0) for name in ("entries", "todo", "unsupported")},
        "census": dict(sorted(census.items())),
        "protect": protect,
        "registry_coverage": coverage,
        "scan_failures": scan_failures,
        "gate": GATE_UNSET,
        "snapshot_tier": tier,
        # 8.2 / 5.4 的「本次未改写清单」：4.6 的 scanned 形态没有这个键，
        # 但 report.md 必须能列出它，故在此落一份（见报告 ⑦ 的偏差说明）
        "version_exempt": version_exempt,
        # D40：`translate` 页的审计摘要。这类页书里只有键名、中文落在资源包
        # `zh_cn.*`，所以「有没有翻到」只能在语言文件这一侧核对；`uncovered`
        # 就是「书里引用了、但没有任何 en_us 语言文件提供该键」的键名清单 ——
        # 它非空就意味着玩家切到简体中文仍会看到英文，属交付缺口，必须显形。
        "book_translate": book_summary,
        # B6 / I-03b：objective 显示名的可见性对账（`referenced` / `listed` /
        # `unreferenced_displays`）。没被引用的那批已在上面判 `skipped`，审计侧
        # 按同一份名单跳过 —— 否则它们会以「原文是英文、条目又不该翻」的形态
        # 出现在残留审计的 D 桶里，把真缺陷埋掉。
        "scoreboard": scoreboard,
    }
    # T06：`stage` 不是常量，而是 `completed_stages[-1]` 的派生量 —— 唯一入口。
    record_stage(manifest, STAGE_SCANNED, produced=True)
    write_manifest(out_dir / "manifest.json", manifest)

    counter = stats_mod.Stats()
    counter.set("scan", "entries", counts["entries"])
    counter.set("scan", "skipped_empty_faces", empty_faces)
    counter.set("scan", "todo", counts["todo"])
    # P1-1：`todo` 拆两个口径（键表已随之扩到 20 项，见 `stats.COUNT_KEYS`）
    counter.set("scan", "todo_with_text", counts["todo_with_text"])
    counter.set("scan", "todo_empty", counts["todo_empty"])
    counter.set("scan", "unsupported", counts["unsupported"])
    counter.set("scan", "protected_skipped", counts["skipped"])
    counter.set("scan", "version_exempt", len(version_exempt))
    counter.set("scan", "scan_failed", len(scan_failures))
    stats_payload = counter.to_dict()
    # D19 搬运记账：4.7 的 14 个口径键没有这三项，按「阶段内附加计数」追加
    for key, value in carried.items():
        if value:
            stats_payload["scan"][key] = value
    _write_json(out_dir / "stats.json", stats_payload)
    # B8 / I-08：阶段收尾追加一行快照（`stats.scan.jsonl`），供跨轮比对
    stats_mod.snapshot(out_dir, "scan", stats_payload)

    # P0-1：**最后一步**拍存档指纹（放在所有产物写完之后，绝不插在中间 —— 万一落盘
    # 失败也不影响任何既有产物）。只 stat 不读内容，300+ 个 `.mca` 也只是毫秒级。
    _write_fingerprint(out_dir, root, messages)

    if collisions:
        messages.append(f"组键撞车 {collisions} 组：该组条目已置 unsupported（D20）")
    if counts["entries"] == 0:
        messages.append("空输入：本次无可译文本，产物照常写出（5.5）")

    return {
        "ok": True,
        "out_dir": str(out_dir),
        "counts": {
            **counts,
            "scan_failed": len(scan_failures),
            "version_exempt": len(version_exempt),
            "carried_translation": int(carried["carried_translation"]),
        },
        "messages": messages,
    }


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------

_CASES: List = []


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


_FIXTURES: object | None = None


def _case(fn):
    _CASES.append(fn)
    return fn


def _tree_digest(root: pathlib.Path) -> Dict[str, str]:
    """整棵树的 `相对路径 -> sha256`，用于断言 `scan` 一个字节都不改源文件。"""
    digest: Dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            digest[path.relative_to(root).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    return digest


@_case
def case_world_scan_writes_full_artifacts() -> None:
    """① `make_world`：产物齐全、schema 通过、`stage/gate/mc_version/mc_band` 正确。"""
    fx = _fixtures()
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        world = fx.make_world(pathlib.Path(tmpdir) / "src")
        result = run(str(world), work=str(pathlib.Path(tmpdir) / "work"))
        assert result["ok"] is True, "world 扫描应成功"
        out_dir = pathlib.Path(result["out_dir"])
        for name in (
            "entries.json",
            "manifest.json",
            "stats.json",
            "glossary.candidates.tsv",
            fingerprint.FILE_NAME,  # P0-1：存档指纹与其它产物同级
        ):
            assert (out_dir / name).is_file(), f"缺少产物 {name}"
        payload = entries.load(out_dir / "entries.json")
        entries.validate_schema(payload)
        manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["stage"] == STAGE_SCANNED, f"stage 不符: {manifest['stage']}"
        assert manifest["gate"] == GATE_UNSET, f"gate 不符: {manifest['gate']}"
        assert manifest["mc_version"] == "26.3", f"mc_version 不符: {manifest['mc_version']}"
        assert manifest["mc_band"] == "post-1.21.5", f"mc_band 不符: {manifest['mc_band']}"
        assert manifest["version_source"] == SRC_LEVEL_DAT, "version_source 不符"
        assert manifest["data_version"] == 5023, f"data_version 不符: {manifest['data_version']}"
        assert manifest["kind"] == "world", "kind 不符"
        assert manifest["root"] == str(world), "root 必须原样保存传入串（I12）"
        assert manifest["snapshot_tier"] == "26.3", f"档位不符: {manifest['snapshot_tier']}"
        assert out_dir.name.startswith(f"{world.name}_"), (
            f"目录名应为 <图名>_<hash>: {out_dir.name}"
        )
        assert len(out_dir.name.rsplit("_", 1)[1]) == 8, "hash 段必须 8 位"
        expected_hash = hashlib.sha256(str(world).encode("utf-8")).hexdigest()[:8]
        assert out_dir.name == f"{world.name}_{expected_hash}", (
            f"hash8 必须由传入串算出: {out_dir.name} != {world.name}_{expected_hash}"
        )

        # P0-1：指纹六项、`count` 与登记条数一致、`digest` 是 sha256 hex
        recorded = fingerprint.load(out_dir)
        assert recorded is not None, "scan 结束必须落 fingerprint.json"
        assert set(recorded) == {"schema", "taken_at", "stage", "digest", "count", "files"}, (
            f"指纹只该有六项: {sorted(recorded)}"
        )
        assert recorded["schema"] == fingerprint.SCHEMA
        assert recorded["stage"] == fingerprint.STAGE_SCANNED, f"stage 不符: {recorded['stage']}"
        assert recorded["count"] == len(recorded["files"]), "count 必须等于登记条数"
        assert len(recorded["digest"]) == 64 and all(
            ch in "0123456789abcdef" for ch in recorded["digest"]
        ), "digest 必须是 sha256 hex"
        assert {"level.dat", "region/r.0.0.mca"} <= set(recorded["files"]), (
            f"扫描读过的源文件必须登记: {sorted(recorded['files'])}"
        )
        assert not [rel for rel in recorded["files"] if rel.endswith("session.lock")], (
            "session.lock 不得登记（游戏每次进出都重写它）"
        )
        assert any("存档指纹" in item for item in result["messages"]), (
            f"必须告知已登记指纹: {result['messages']}"
        )
        print(f"  world 条目 {result['counts']['entries']} 条（todo {result['counts']['todo']}）")


@_case
def case_datapack_band_from_mcmeta() -> None:
    """② `make_datapack`：`mc_band` 由 `min_format` 判定、`mc_version` 为 null。"""
    fx = _fixtures()
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        pack = fx.make_datapack(pathlib.Path(tmpdir) / "src")
        result = run(str(pack), work=str(pathlib.Path(tmpdir) / "work"))
        manifest = json.loads((pathlib.Path(result["out_dir"]) / "manifest.json").read_text("utf-8"))
        assert manifest["kind"] == "datapack", "kind 不符"
        assert manifest["mc_band"] == "post-1.21.5", f"mc_band 不符: {manifest['mc_band']}"
        assert manifest["version_source"].startswith("pack.mcmeta:"), (
            f"version_source 应指向 pack.mcmeta: {manifest['version_source']}"
        )
        assert manifest["data_version"] is None, "非 world 的 data_version 必须是 null"
        assert manifest["mc_version"] is None, "pack 无游戏版本串，mc_version 必须是 null"
        assert manifest["snapshot_tier"] is None, "pack 的 snapshot_tier 必须是 null"
        assert any("D30 原版闸门不生效" in item for item in result["messages"]), (
            f"pack 无版本串时必须如实上报原版闸门未生效（A.8 不猜档）: {result['messages']}"
        )
        assert result["counts"]["entries"] >= 2, "a.mcfunction 应产出条目"


@_case
def case_resourcepack_and_shaderpack() -> None:
    """③ zip 资源包（97.1）判 post；光影包无 `pack.mcmeta` ⇒ 要求 `--mcver`。"""
    fx = _fixtures()
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        base = pathlib.Path(tmpdir) / "src"
        rp = fx.make_resourcepack(base)
        result = run(str(rp), work=str(pathlib.Path(tmpdir) / "work_rp"))
        manifest = json.loads((pathlib.Path(result["out_dir"]) / "manifest.json").read_text("utf-8"))
        assert manifest["kind"] == "resourcepack", f"kind 不符: {manifest['kind']}"
        assert manifest["mc_band"] == "post-1.21.5", f"97.1 应判 post: {manifest['mc_band']}"
        assert manifest["version_source"] == SRC_MIN_FORMAT, (
            f"应取 min_format: {manifest['version_source']}"
        )

        shader = fx.make_shaderpack(pathlib.Path(tmpdir) / "src2")
        try:
            run(str(shader), work=str(pathlib.Path(tmpdir) / "work_sp"))
        except ScanError as exc:
            assert "--mcver" in str(exc), f"报错必须要求 --mcver: {exc}"
        else:
            raise AssertionError("无 pack.mcmeta 的光影包必须报错要求 --mcver")
        forced = run(
            str(shader), work=str(pathlib.Path(tmpdir) / "work_sp2"), mcver="26.3"
        )
        shader_manifest = json.loads(
            (pathlib.Path(forced["out_dir"]) / "manifest.json").read_text("utf-8")
        )
        assert shader_manifest["version_source"] == SRC_MCVER, "给了 --mcver 应记为 --mcver"
        assert shader_manifest["mc_version"] == "26.3", "mc_version 应取 --mcver"


@_case
def case_rescan_carries_translation() -> None:
    """④ 手工写入译文后重扫 ⇒ `translated` 且译文保留，stats 记搬运数（D19）。"""
    fx = _fixtures()
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        world = fx.make_world(pathlib.Path(tmpdir) / "src")
        work = str(pathlib.Path(tmpdir) / "work")
        first = run(str(world), work=work)
        out_dir = pathlib.Path(first["out_dir"])
        payload = entries.load(out_dir / "entries.json")
        victim = next(
            entry
            for entry in payload["entries"]
            if entry["status"] == "todo" and entry["original"] == "Welcome to"
        )
        victim["translation"] = ["欢迎来到"]
        victim["status"] = "written"
        entries.save(out_dir / "entries.json", payload)

        second = run(str(world), work=work)
        assert second["counts"]["carried_translation"] >= 1, (
            f"应搬运到至少 1 条译文: {second['counts']}"
        )
        after = entries.load(out_dir / "entries.json")
        match = next(
            entry for entry in after["entries"] if entry["uid"] == victim["uid"]
        )
        print(
            f"  搬运前 status=written translation=['欢迎来到'] ⇒ "
            f"搬运后 status={match['status']} translation={match['translation']}"
        )
        assert match["status"] == "translated", f"D19 应归一为 translated: {match['status']}"
        assert match["why"] is None, f"translated 的 why 必须为 null: {match['why']}"
        assert match["translation"] == ["欢迎来到"], "译文必须原样保留"
        stats_payload = json.loads((out_dir / "stats.json").read_text("utf-8"))
        assert stats_payload["scan"]["carried_translation"] >= 1, (
            f"stats 应记搬运数: {stats_payload['scan']}"
        )


@_case
def case_rescan_is_idempotent() -> None:
    """⑤ 连跑两次：`uid` / `group_id` / `stable_keys` 完全一致。"""
    fx = _fixtures()
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        world = fx.make_world(pathlib.Path(tmpdir) / "src")
        work = str(pathlib.Path(tmpdir) / "work")
        first = run(str(world), work=work)
        out_dir = pathlib.Path(first["out_dir"])
        before = entries.load(out_dir / "entries.json")
        run(str(world), work=work)
        after = entries.load(out_dir / "entries.json")
        assert before["stable_keys"] == after["stable_keys"], "两次扫描的 stable_keys 必须一致"
        assert [e["uid"] for e in before["entries"]] == [
            e["uid"] for e in after["entries"]
        ], "两次扫描的 uid 序列必须一致"
        assert [e["group_id"] for e in before["entries"]] == [
            e["group_id"] for e in after["entries"]
        ], "两次扫描的 group_id 序列必须一致"


@_case
def case_empty_input_still_writes_artifacts() -> None:
    """⑥ 空输入：`todo == 0` 也写全部产物、`ok=True`（5.5）。"""
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        base = pathlib.Path(tmpdir) / "EmptyPack"
        (base / "assets" / "minecraft" / "textures").mkdir(parents=True)
        (base / "assets" / "minecraft" / "textures" / "x.png").write_bytes(b"\x89PNG")
        (base / "pack.mcmeta").write_text(
            json.dumps({"pack": {"min_format": 97, "max_format": 97, "description": "空包"}}),
            encoding="utf-8",
        )
        result = run(str(base), work=str(pathlib.Path(tmpdir) / "work"))
        assert result["ok"] is True, "空输入也必须 ok"
        assert result["counts"]["entries"] == 0, f"应为空输入: {result['counts']}"
        assert result["counts"]["todo"] == 0, "todo 必须为 0"
        out_dir = pathlib.Path(result["out_dir"])
        payload = entries.load(out_dir / "entries.json")
        assert payload["entries"] == [] and payload["stable_keys"] == {}, "空 entries 必须是合法最小实例"
        manifest = json.loads((out_dir / "manifest.json").read_text("utf-8"))
        assert manifest["scan_failures"] == [], "空输入的 scan_failures 必须是空数组"
        assert manifest["census"] == {}, "空输入的 census 必须是空对象"
        assert (out_dir / "glossary.candidates.tsv").is_file(), "候选表照常产出"
        assert (out_dir / "glossary.candidates.tsv").read_bytes() == b"", "无候选时应为零字节"
        print("  空输入产物齐全：" + ", ".join(sorted(item.name for item in out_dir.iterdir())))


@_case
def case_mcver_overrides_pack() -> None:
    """⑦ 给 pack 传 `--mcver` ⇒ `version_source == "--mcver"`。"""
    fx = _fixtures()
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        pack = fx.make_datapack(pathlib.Path(tmpdir) / "src")
        result = run(str(pack), work=str(pathlib.Path(tmpdir) / "work"), mcver="26.3")
        manifest = json.loads((pathlib.Path(result["out_dir"]) / "manifest.json").read_text("utf-8"))
        assert manifest["version_source"] == SRC_MCVER, (
            f"--mcver 应强制覆盖: {manifest['version_source']}"
        )
        assert manifest["mc_version"] == "26.3", f"mc_version 不符: {manifest['mc_version']}"
        assert manifest["snapshot_tier"] == "26.3", "给了游戏版本串后应能取到档位"


@_case
def case_scan_never_touches_source() -> None:
    """② 硬约束：`scan` 一个字节都不许改 `root` 下的文件（2.2）。"""
    fx = _fixtures()
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        world = fx.make_world(pathlib.Path(tmpdir) / "src")
        before = _tree_digest(world)
        run(str(world), work=str(pathlib.Path(tmpdir) / "work"))
        after = _tree_digest(world)
        assert before == after, "scan 不得修改源文件"


@_case
def case_tmp_file_reported_not_deleted() -> None:
    """8.6 #5：残留 `*.mcl10n.tmp` 被上报、不被当输入、不被删除。"""
    fx = _fixtures()
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        world = fx.make_world(pathlib.Path(tmpdir) / "src")
        stray = world / "region" / "r.0.0.mca.mcl10n.tmp"
        stray.write_bytes(b"leftover")
        result = run(str(world), work=str(pathlib.Path(tmpdir) / "work"))
        assert stray.is_file(), "残留临时文件不得被删除"
        assert any("mcl10n.tmp" in item for item in result["messages"]), (
            f"应上报残留临时文件: {result['messages']}"
        )
        payload = entries.load(pathlib.Path(result["out_dir"]) / "entries.json")
        assert not any("mcl10n.tmp" in str(entry["source_file"]) for entry in payload["entries"]), (
            "残留临时文件不得作为输入"
        )


@_case
def case_manifest_key_set() -> None:
    """4.6：`scanned` 形态的键集合与取值类型。"""
    fx = _fixtures()
    import tempfile

    expected = {
        "schema",
        "root",
        "kind",
        "mc_version",
        "mc_band",
        "version_source",
        "data_version",
        "stage",
        "counts",
        "census",
        "protect",
        "registry_coverage",
        "scan_failures",
        "gate",
        "snapshot_tier",
        "version_exempt",
        "book_translate",
        # B6 / I-03b：objective 显示名的可见性对账（referenced / listed /
        # unreferenced_displays）。
        "scoreboard",
        # T06（schema 2）：阶段链 + 尝试次数。`stage` 是 `completed_stages[-1]` 的派生量。
        "completed_stages",
        "attempts",
    }
    with tempfile.TemporaryDirectory() as tmpdir:
        world = fx.make_world(pathlib.Path(tmpdir) / "src")
        result = run(str(world), work=str(pathlib.Path(tmpdir) / "work"))
        manifest = json.loads((pathlib.Path(result["out_dir"]) / "manifest.json").read_text("utf-8"))
    assert set(manifest) == expected, (
        f"manifest 键集合不符：多 {sorted(set(manifest) - expected)}，"
        f"少 {sorted(expected - set(manifest))}"
    )
    assert set(manifest["counts"]) == {"entries", "todo", "unsupported"}, "counts 只允许三键"
    assert set(manifest["registry_coverage"]) == {"registered", "missing"}, "覆盖键不符"
    assert isinstance(manifest["protect"], list) and isinstance(manifest["census"], dict)
    # T06：schema 2 的三条硬不变量（键集之外的语义）
    assert manifest["schema"] == MANIFEST_SCHEMA == 2, f"schema 必须是 2: {manifest['schema']}"
    assert manifest["completed_stages"] == [STAGE_SCANNED], (
        f"扫描后阶段链应只有 scanned: {manifest['completed_stages']}"
    )
    assert manifest["attempts"] == {STAGE_SCANNED: 1}, (
        f"attempts 应只记一次 scanned: {manifest['attempts']}"
    )
    assert manifest["stage"] == manifest["completed_stages"][-1], (
        "stage 必须恒等于 completed_stages[-1]（派生量）"
    )


@_case
def case_p1_todo_split_two_buckets() -> None:
    """P1-1：`todo` 拆「有原文」/「空槽」两个口径，且 `manifest.counts` 仍只三键。

    口径钉在纯函数层（`todo_split` / `_counts_of`），不依赖夹具里恰好有空槽 ——
    真图里空槽成百上千，但测试夹具是手写的，硬塞一个空告示牌反而会连带别的用例。
    端到端只钉**不变量**：`stats.scan` 的两个子集之和 == `todo`（`stats.json` 按
    模块既有约定「只列非零项」，所以某一侧为 0 时那个键不出现，这是 4.7 输出形态，
    不是漏写）。
    """
    fx = _fixtures()
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        world = fx.make_world(pathlib.Path(tmpdir) / "src")
        result = run(str(world), work=str(pathlib.Path(tmpdir) / "work"))
        out_dir = pathlib.Path(result["out_dir"])
        stats_payload = json.loads((out_dir / "stats.json").read_text("utf-8"))
        manifest = json.loads((out_dir / "manifest.json").read_text("utf-8"))

    group = stats_payload["scan"]
    assert group.get("todo_with_text", 0) + group.get("todo_empty", 0) == group.get("todo", 0), (
        f"两个待翻子口径之和必须等于 todo: {group}"
    )
    assert set(manifest["counts"]) == {"entries", "todo", "unsupported"}, (
        "P1-1 不得扩 manifest.counts（4.6 的三键形态不动）"
    )
    counts = result["counts"]
    assert counts["todo_with_text"] + counts["todo_empty"] == counts["todo"], (
        f"run() 返回的 counts 也要一致: {counts}"
    )

    # 纯函数口径：只有空槽算空槽，`written` 不参与
    items = [
        {"status": "todo", "original": "Hello"},
        {"status": "todo", "original": "   "},
        {"status": "todo", "original": ""},
        {"status": "todo", "original": None},
        {"status": "written", "original": ""},
    ]
    assert todo_split(items) == (1, 3), f"todo_split 口径错误: {todo_split(items)}"
    tally = _counts_of({"entries": items})
    assert (tally["todo"], tally["todo_with_text"], tally["todo_empty"]) == (4, 1, 3), (
        f"_counts_of 的两个派生口径错误: {tally}"
    )


@_case
def case_i05_target_lang_exists_skipped() -> None:
    """I-05：目标语言已有非空**且不同**的译文 ⇒ scan 阶段就 `skipped / target:exists`。

    四条边界同时钉住（R23 不覆盖已有中文 / 英文副本必须重写）：

    * `custom.alpha` 中文已有「阿尔法文本」⇒ 跳过，不送翻；
    * `custom.beta` 中文值是空串 ⇒ 仍 `todo`（属缺失，要补）；
    * `custom.gamma` 中文值**等于英文**（上一轮留下的副本）⇒ 仍 `todo`；
    * `custom.delta` 中文文件里没这个键 ⇒ 仍 `todo`。

    用 `custom.*` 而非原版键：原版键会被 D30 闸门先判成 `scope:vanilla`，
    那样测的就不是本判据了。
    """
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        root = pathlib.Path(tmpdir) / "Pack"
        lang = root / "assets" / "minecraft" / "lang"
        lang.mkdir(parents=True)
        (root / "pack.mcmeta").write_text(
            json.dumps({"pack": {"min_format": 97, "max_format": 97, "description": "t"}}),
            encoding="utf-8",
        )
        (lang / "en_us.json").write_text(
            json.dumps(
                {
                    "custom.alpha": "Alpha Text",
                    "custom.beta": "Beta Text",
                    "custom.gamma": "Gamma Text",
                    "custom.delta": "Delta Text",
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        (lang / "zh_cn.json").write_text(
            json.dumps(
                {"custom.alpha": "阿尔法文本", "custom.beta": "", "custom.gamma": "Gamma Text"},
                indent=2,
            ),
            encoding="utf-8",
        )
        result = run(str(root), work=str(pathlib.Path(tmpdir) / "work"), mcver="26.3")
        payload = entries.load(pathlib.Path(result["out_dir"]) / "entries.json")

    by_key = {str(entry["loc"]["key"]): entry for entry in payload["entries"]}
    assert set(by_key) == {"custom.alpha", "custom.beta", "custom.gamma", "custom.delta"}, (
        f"四个键都应建条目: {sorted(by_key)}"
    )
    assert by_key["custom.alpha"]["status"] == "skipped", "已有中文译文必须跳过"
    assert by_key["custom.alpha"]["why"] == "target:exists", (
        f"跳过原因必须是 target:exists: {by_key['custom.alpha']['why']!r}"
    )
    for key in ("custom.beta", "custom.gamma", "custom.delta"):
        assert by_key[key]["status"] == "todo", (
            f"{key} 不该被跳过（空串 / 英文副本 / 缺键 都必须重写）: {by_key[key]['status']}"
        )


@_case
def case_i03b_scoreboard_manifest() -> None:
    """B6 / I-03b：`manifest.scoreboard` 三键齐全，未引用的 objective 显示名判 `skipped`。

    判据必须看**全图并集**：`DisplayName` 在 `data/minecraft/scoreboard.dat` 里，
    `setdisplay` 引用写在 `.mcfunction` 里，只看单个文件永远对不上。
    """
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        root = _fixtures().make_world(pathlib.Path(tmpdir) / "src")
        dat = root / "data" / "minecraft"
        dat.mkdir(parents=True, exist_ok=True)
        node = detect._scoreboard_node(
            teams=[("teamIskerside", "Team Display")],
            objectives=[
                ("killmonster", "Arena 2 Attempts"),
                ("barrier", "Barrier State"),
                ("shown", "Side Objective"),
            ],
        )
        (dat / "scoreboard.dat").write_bytes(nbt.dump(node))
        function = (
            root / "datapacks" / "demo" / "data" / "demo" / "function" / "main.mcfunction"
        )
        function.write_text(
            function.read_text(encoding="utf-8")
            + "scoreboard objectives setdisplay sidebar shown\n",
            encoding="utf-8",
        )
        result = run(str(root), work=str(pathlib.Path(tmpdir) / "work"))
        out_dir = pathlib.Path(result["out_dir"])
        manifest = json.loads((out_dir / "manifest.json").read_text("utf-8"))
        payload = entries.load(out_dir / "entries.json")

    board = manifest["scoreboard"]
    assert set(board) == {"referenced", "listed", "unreferenced_displays"}, (
        f"scoreboard 三键不符: {sorted(board)}"
    )
    assert board["referenced"] == ["shown"], f"引用名单不符: {board['referenced']}"
    assert board["listed"] is False, "没写 objectives list 就不该置位"
    assert [row["objective"] for row in board["unreferenced_displays"]] == [
        "killmonster",
        "barrier",
    ], f"未引用名单不符: {board['unreferenced_displays']}"

    by_path = {str(entry["field_path"]): entry for entry in payload["entries"]}
    for index, why in ((0, "scoreboard:unreferenced"), (1, "scoreboard:unreferenced")):
        entry = by_path[f"data.Objectives[{index}].DisplayName"]
        assert (entry["status"], entry["why"]) == ("skipped", why), (
            f"Objectives[{index}] 应判 skipped/{why}: {entry['status']}/{entry['why']}"
        )
    assert by_path["data.Objectives[2].DisplayName"]["status"] == "todo", (
        "被 setdisplay 引用的显示名必须照常待翻"
    )
    assert by_path["data.Teams[0].DisplayName"]["status"] != "skipped", (
        "Teams 的显示名不受本条判据影响（I-03b 只管 objective）"
    )


@_case
def case_t05_runtime_override_map() -> None:
    """T05/R46：「命令侧文本 → 静态牌」映射的判据与反例（纯函数层）。

    正例取真图 `setblock 550 192 -888 …` 的形态（`front_text:{…,messages:[
    {text:"METALLIC",…,click_event:{…}}]}`）—— 施工单写作的 `front_text.messages`
    逐字子串在真实命令里不存在（两键之间隔着 `color` 等 NBT 键），故按键对判定。
    反例钉三个边界：键不全不收、`cmd_component` 不收、静态侧只认 `front_text`。
    """
    static_face = {
        "uid": "s0",
        "group_id": "g-face",
        "slot": 1,
        "source_file": "region/r.0.0.mca",
        "field_path": "block_entities[0].front_text.messages[1]",
        "loc": {"type": "nbt_path", "carrier": "sign"},
        "original": "METALLIC",
        "status": "written",
    }
    back_face = dict(static_face, uid="s1", field_path="block_entities[0].back_text.messages[1]")
    command_hit = {
        "uid": "c0",
        "group_id": "g-cmd",
        "slot": 1,
        "source_file": "data/x/function/a.mcfunction",
        "field_path": "line[3]",
        "loc": {"type": "cmd_snbt", "carrier": "command"},
        "original": "METALLIC",
        "original_component": (
            'setblock 550 192 -888 minecraft:crimson_wall_sign{front_text:'
            '{color:"pink",messages:["",{text:"METALLIC",click_event:{action:"run_command"}}]}}'
        ),
        "status": "todo",
    }
    command_wrong_status = dict(command_hit, uid="c1", status="written")
    command_no_key = dict(
        command_hit,
        uid="c2",
        original="orphan",
        original_component='setblock 0 0 0 minecraft:stone',
    )
    component_only = dict(
        command_hit,
        uid="c3",
        loc={"type": "cmd_component", "carrier": "command"},
        original="METALLIC",
    )
    payload = {
        "entries": [
            static_face,
            back_face,
            command_hit,
            command_wrong_status,
            command_no_key,
            component_only,
        ]
    }
    mapping = runtime_override_map(payload)
    # 命中：文本归并去重；静态侧只认 front_text（back_text 不进）
    assert set(mapping) == {"METALLIC"}, f"映射键必须只有 METALLIC: {sorted(mapping)}"
    info = mapping["METALLIC"]
    assert [c["uid"] for c in info["commands"]] == ["c0", "c1"], (
        f"命令侧只收两类载体的命中条目: {info['commands']}"
    )
    assert info["static"] == [
        {"source_file": "region/r.0.0.mca", "field_path": "block_entities[0].front_text.messages[1]"}
    ], f"静态侧必须只认 front_text 面: {info['static']}"
    assert info["commands"][0]["status"] == "todo", "命令侧摘要必须带 status（report 侧再筛）"
    # 键不全的命令 / 组件定位条目不进映射
    assert all("orphan" not in key for key in mapping), "无键对标志的命令不得命中"
    assert [c["uid"] for c in info["commands"]] != ["c3"], "cmd_component 不得命中"
    # 空输入
    assert runtime_override_map({"entries": []}) == {}


@_case
def case_i11_registry_coverage_missing_only_unsupported() -> None:
    """I-11：`registry_coverage.missing` 只收「真·无载体」的命令首词。

    真事故：报告说「缺 14 个命令」，实际是 `0..9`、`↷`、牌面分隔线这类**有载体**的
    正文（`text_display` 之类重建器不在 `CARRIERS` 表里的载体），以及纯标点。
    判据（纯函数层验，不造整张图）：
      * `loc` 非空但载体不在重建表 ⇒ 不计 covered、也不进 missing（I-11 的核心）；
      * `loc is None` 且首词是合法命令字 ⇒ 进 missing；
      * `loc is None` 但首词是 `0..9` / `↷` / 空串 ⇒ 不进 missing。
    """
    rebuildable = sorted(_REBUILDABLE_CARRIERS)[0]

    def entry(loc: object, original: str) -> dict:
        return {"loc": loc, "original": original}

    payload = {
        "entries": [
            entry({"carrier": rebuildable, "type": "nbt"}, "the sign text"),
            entry({"carrier": "", "type": "nbt_path"}, "0..9"),
            entry({"carrier": "", "type": "nbt_path"}, "↷"),
            entry({}, "----====----"),
            entry(None, "setworldspawn 0 64 0"),
            entry(None, "Some_Modded_Cmd @a"),
            entry(None, "↷ 3"),
            entry(None, ""),
        ]
    }
    coverage = _registry_coverage(payload)
    assert coverage["registered"] == 1, f"只有重建表内的载体算 covered: {coverage}"
    assert coverage["missing"] == ["setworldspawn", "some_modded_cmd"], (
        f"missing 只该剩真表外命令（且小写归一），实际 {coverage['missing']}"
    )
    assert "0..9" not in coverage["missing"] and "↷" not in coverage["missing"], (
        "有载体的正文不是「命令表缺族」（I-11）"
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
    print(f"PASS scan ({len(_CASES)} cases)")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
