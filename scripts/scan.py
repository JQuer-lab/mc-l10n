"""`scan` 阶段：只读盘点，产出 `entries.json` / `manifest.json` / `stats.json` / 候选表
/ 存档指纹 `fingerprint.json`。

落点：（扫描流程与扫描期落盘）（产物与产物根）（版本
判定链）、 ②（census）（词库档位）（重扫搬运与 `.mcl10n.tmp` 检测）、
（存档在扫描后被改写的硬检测）。

职责边界：

* 本阶段**一个字节都不改 `root` 下的文件**：`pack.mcmeta` / `level.dat` /
  `.mca` / `.mcfunction` 全部只读。
* 扫描**最后一步**落 `fingerprint.json`：只登记「本次真正读过的源文件」的
  `(size, mtime_ns)`，不读内容 ⇒ 不是第二次扫描，也不改变「只读」这条性质。
  落盘失败只降级成一条 message（`check` 侧按「指纹缺失」放行），不把 scan 打断在
  一个已经产出完整结果的时刻。
* `detect` 负责「找文本 + 定身份」，`classify` 负责「该不该翻」，本模块只做**编排 +
  产物落盘**，不另写任何一条判定。
* 重扫搬运用 `entries.carry()`：旧侧稳定键只取自旧 `stable_keys`，不重算。
* 空输入：`todo == 0` 时仍写全部产物，不提前退出、不报错。

`pack` 三类（datapack / resourcepack / shaderpack）**没有游戏版本串**：`pack.mcmeta`
给的是包格式号，经 `snapshot.parse_pack_format()` 只产 `mc_band`，**不得据以反推
游戏版本串或跳档取词库**。因此这三类的 `snapshot_tier` 恒为 `null`，除非调用方
用 `--mcver` 显式给出档位；档位为空时原版闸门（`scope:vanilla`）不生效，
消息里如实上报，不猜档。
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
import time
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple

import agentplan
import classify
import config
import dedup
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

#: 产物根默认值。
DEFAULT_WORK = "./.mc-l10n"

#: `manifest.json` 的固定取值。
#:
#: `1 → 2`。schema 2 相对 1 的三处结构变化，全部由本模块的
#: `record_stage()` 维护，各阶段**不再自己硬写 `stage`**：
#:
#: * `completed_stages`：**单调追加**的阶段名链（只在本阶段 ok 且确有产出时 push，
#: 同一阶段重复跑不重复 push ⇒ 幂等）；
#: * `attempts`：每阶段跑一次 +1，纯观测，**不参与任何判定**；
#: * `stage`：**派生量** = `completed_stages[-1]`，不再是各阶段自报的值。
#:
#: 旧产物（schema 1）没有 `completed_stages`，「阶段链」与「本阶段是否真的跑完」
#: 无从判定，因此各阶段一律**拒跑并提示重扫**，见 `schema_error()`。
MANIFEST_SCHEMA = 2
STAGE_SCANNED = "scanned"
GATE_UNSET = "unset"

#: 扫描器签名：**改了「能扫出什么」就必须变**。
#:
#: 计算方式见 `scanner_signature()`。它与 `MANIFEST_SCHEMA` 分工不同：
#: * `MANIFEST_SCHEMA` —— manifest **字段结构**变了（读不懂旧文件）；
#: * `SCANNER_KEY` —— **覆盖范围**变了（文件读得懂，但扫出来的条目数不一样）。
#: 2026-12-02 之前只有前者，于是「新增 `line1`/`line2` 两个键」这类改动完全没有痕迹，
#: 旧产物比新代码少 2529 条却照样被当成有效产物继续跑。
SCANNER_NAME = "mc-l10n-scan"
#: 手工版本号：判据/提取逻辑改了、但 `registry.serialize()` 没变时，**必须手工加一**。
#: 改了 `detect` / `classify` / `cmdkit` 里任何「收不收 / 收哪些键」的逻辑都要加。
#:
#: 2026-12-02 审计修复期间一次性设为 4，覆盖判据链同源 / 代号收紧 / 混排归因 /
#: 嵌套命令下钻四批改动 —— 逐批 +1 只会得到一串假版本号
#: （中间态产物本就不该被认），一个覆盖全部改动的终值才是可核对的。
#:
#: 2026-12-03 审计修复：5 = 包内路径识别多剥「容器 + 包名」两级（世界内目录包
#: 的 JSON 与语言文件从此才收得到）；6 = 可见性读官方字段 `DisplaySlots`；
#: 7 = 可见性判据认前导 `/` 与 `$` 宏行（同一行采到的引用变多 ⇒ status 会变）；
#: 8 = `DisplayName == Name` 不再等于不可见（objective 档改由可见性证据判，Teams 不动）；
#: 9 = 小写连字符复合词判文本（`co-workers` 不再当标识符）+ 连串标点不判代号
#: （`DONT DO IT!!!!11!!!1!` 不再当机器串）；
#: 10 = 作者起了人话标题的 objective（`DisplayName != Name`）算可见，不再进「推断
#: 不可见」名单（实测两张图 139 条带标题的全被这条误判成不用翻）；
#: 11 = 可见性判据补采 `players get` / `players list <目标>` 两条命令的回显路径。
#: 十者都改了判据结果 ⇒ 旧产物必须重扫。
SCANNER_REVISION = 11


def scanner_signature() -> str:
    """`sha256(SCANNER_NAME + revision + registry.serialize())` 前 16 位。

    三项合起来覆盖「扫出什么」的全部决定因素：
    * `registry.serialize()` —— 载体键表（`INLINE_TEXT_KEYS` / `ARRAY_TEXT_KEYS` /
      `CMD_CARRIER_KEYS` / `ROUTES` 等）。新增载体键那类改动直接改它 ⇒ 签名自动变；
    * `SCANNER_REVISION` —— 纯逻辑改动（判据顺序、抽取出入口）；
    * `SCANNER_NAME` —— 防串用。
    """
    blob = entries.canon([SCANNER_NAME, SCANNER_REVISION, registry.serialize()])
    return hashlib.sha256(blob).hexdigest()[:16]

#: 六个阶段的**合法取值**。判定从不按顺序推（允许跳级：实测里 `write` 之后可以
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

#: 残留临时文件后缀（与 `sources.TMP_SUFFIX` 同一来源）。
TMP_SUFFIX = sources.TMP_SUFFIX

#: `version_source` 的可选值（判定链的出处标记）。
SRC_LEVEL_DAT = "level.dat:Data.Version.Name"
SRC_MCVER = "--mcver"
SRC_MIN_FORMAT = "pack.mcmeta:min_format"
SRC_MAX_FORMAT = "pack.mcmeta:max_format"
SRC_PACK_FORMAT = "pack.mcmeta:pack_format"
SRC_SUPPORTED = "pack.mcmeta:supported_formats"

#: 不参与 `detect` 的文件种类：语言键与 JSON 载体由 `packs` 单独处理。
_NON_TEXT_KINDS = ("json", "lang", "mcmeta", "other")

#: `why` →  `manifest.protect` 的规则名（只列保护类，筛除类不计）。
_WHY_TO_RULE = {
    "protect:border": "border",
    "protect:ident": "ident",
    "shape": "keep_shape",
    "scope:level-dat": "scope_exempt:level.dat",
}

#: 有重建器的载体（`rebuilder` 非空）—— `registry` 是唯一来源。
_REBUILDABLE_CARRIERS: frozenset = frozenset(
    name for name, carrier in registry.CARRIERS.items() if carrier["rebuilder"]
)

#: 载体表之外的 `loc.type`，各自有独立重建器：语言文件 → `packs.py`，
#: 数据包 JSON 字符串 → `apply.plan_json`。`CARRIERS` 是六类存放形态，
#: 不含这两档，故在此单列 —— 但重建器仍各只有一份实现，不属第二份判据。
_PACK_LOC_TYPES: frozenset = frozenset({"lang_key", "json_string"})


class ScanError(Exception):
    """前置条件不满足（路径 / 类型 / 版本判不出）⇒ CLI 退出码 2。"""


# --------------------------------------------------------------------------
# 产物目录
# --------------------------------------------------------------------------


def _legacy_out_dir(work_dir: pathlib.Path, resolved: pathlib.Path) -> pathlib.Path | None:
    """旧写法留下的产物目录：`manifest.root` 解析后与本次相同、且 `entries.json` 最新。

    `manifest.root` 按需求原样保存入参，所以判「同一张图」只能靠解析后比较 ——
    旧产物的 hash 取的是入参字符串，同一张图换个写法就是另一个目录。
    """
    try:
        candidates = [item for item in work_dir.iterdir() if item.is_dir()]
    except OSError:
        return None
    best: pathlib.Path | None = None
    newest = -1.0
    for candidate in candidates:
        entries_path = candidate / "entries.json"
        if not entries_path.is_file():
            continue
        try:
            manifest = json.loads((candidate / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        recorded = manifest.get("root")
        if not isinstance(recorded, str) or not recorded:
            continue
        try:
            if pathlib.Path(recorded).resolve() != resolved:
                continue
            stamp = entries_path.stat().st_mtime
        except OSError:
            continue
        if stamp > newest:
            best, newest = candidate, stamp
    return best


def out_dir_for(root: str, work: str = DEFAULT_WORK) -> pathlib.Path:
    """`<work>/<图名>_<hash8>`；`hash8` 用**解析后路径**（`<path>` 与 `<path>/` 同键）。

    目录身份是「这个路径」，不是「这串字符」。目标目录不存在时再回看同级目录：升级前
    的产物按入参字符串取 hash，同一张图换个写法就会落进第二个目录，已翻译文跟着「消失」
    —— 复用 `manifest.root` 解析后相同的那个（多个取 `entries.json` 最新的）。
    """
    resolved = pathlib.Path(root).resolve()
    name = resolved.name or "map"
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:8]
    out_dir = pathlib.Path(work) / f"{name}_{digest}"
    if out_dir.is_dir():
        return out_dir
    return _legacy_out_dir(pathlib.Path(work), resolved) or out_dir


#: 六个阶段共用的前置：产物目录 → `entries.json` 存在 → 读回。
#:
#: 为什么拆成三段、而不是一个 `open_stage()` 包办：六处的**插入顺序不同** —— `apply`
#: 的配置追加在「存在」之后、「读回」之前；`check` 的配置追加夹在存在性与读回之间；
#: `translate` 的 agent 计划要在读回**之前**早退（省掉一次 163 MB 解析）；`apply` /
#: `translate` / `validate` 还要在读回之前过旧产物 schema 闸门。合成一个函数必然改变
#: 出错文案的先后（顺序本身也是行为的一部分），所以这里只统一「文案一份、异常包装一份」，
#: 由调用方按各自顺序拼。
def require_entries(
    out_dir: pathlib.Path, error: type[Exception] = entries.EntriesError
) -> pathlib.Path:
    """`entries.json` 必须存在（缺失文案只有这一份）；返回其路径。

    `error` 由调用方给：`cli` 按命令分发异常类型，各阶段必须抛自己的类型。
    """
    path = out_dir / "entries.json"
    if not path.is_file():
        raise error(f"缺少 {path.name}，请先跑 scan")
    return path


def load_entries(
    out_dir: pathlib.Path, error: type[Exception] = entries.EntriesError
) -> Dict[str, object]:
    """读 `entries.json`，把 `EntriesError` 换成调用方阶段的异常类型。"""
    path = out_dir / "entries.json"
    try:
        return entries.load(path)
    except entries.EntriesError as exc:
        raise error(f"entries.json 不可用: {exc}") from exc


def open_stage(
    root: str, work: str = DEFAULT_WORK, error: type[Exception] = entries.EntriesError
) -> Tuple[pathlib.Path, Dict[str, object]]:
    """三段无中间插入时一次成型（`report` 用）；有插入顺序要求的调用方用上面两个半段。"""
    out_dir = out_dir_for(root, work)
    require_entries(out_dir, error)
    return out_dir, load_entries(out_dir, error)


# --------------------------------------------------------------------------
# 版本判定（三级链）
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
    """`supported_formats` 的**下界**（不得取上界）。"""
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
    """按 `pack_format` 的优先级从 `pack.mcmeta` 取 `((major, minor), version_source)`。"""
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
            data = sources.maybe_gunzip(raw)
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
    """判定链；判不出且未给 `--mcver` ⇒ `ScanError`（不得静默套默认值）。"""
    normalized_mcver: str | None = None
    if mcver is not None:
        try:
            normalized_mcver = _canonical_version(mcver)
        except snapshot.VersionError as exc:
            raise ScanError(f"--mcver 无法解析: {exc}") from exc

    if normalized_mcver is not None:
        # `--mcver` 为人工强制覆盖，优先于文件内证据（辅助开关的本意）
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
    """词库档位：精确档优先，否则不高于目标的最近档；判不出返回 `None`。"""
    if not mc_version:
        return None
    try:
        probe = snapshot.load()  # 只为定位 data/snap（唯一数据来源）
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
    """按词库档位取官方快照；档位未知或数据缺失 ⇒ `None`（闸门不生效，不猜档）。

    包类（数据包 / 资源包 / 光影包）**没有游戏版本串**，包格式号只产 `mc_band`，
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
    """`manifest.scoreboard` —— objective 显示名的可见性对账。

    * `referenced`：全图能静态判定的「objective 正在显示」证据里的 objective 内部名 ——
      来源是 `scoreboard.dat` 的 `DisplaySlots` 字段（权威、记的是当前槽位）、
      `scoreboard objectives setdisplay` 命令、`scoreboard players get` 命令（含宏行
      内层），取并集；
    * `listed`：全图是否出现过**会逐个打印显示名**的命令 —— `scoreboard objectives list`
      或带参数的 `scoreboard players list <目标>`。后者不带参数时只列有哪些 score
      holder、一个显示名都不打，故不算。只要出现一次，所有显示名都算可见（保守方向：
      宁可多翻）；
    * `titled`：作者**起了人话标题**（`DisplayName != Name`）的 objective 内部名。标题
      是写给人看的，作者不会给一个永远不上屏的 objective 起标题 —— 这本身就是可见证据，
      故这批不进下一档，哪怕全图都没采到引用它们的命令；
    * `unreferenced_displays`：既没被引用、也没被 `list` 打印、作者也没起标题的显示名
      条目（带 `uid` 与 `field_path`）。收的是 `detect` 初判仍是 `todo` 的那批 ——
      objective 显示名在 `detect` 阶段一律不按「值是否等于内部名」下结论（那是错的因果），
      可见性就在这一层定。

    `entries.json` 里不新增字段：可见性判据的结论只落在 `status` / `why` 上，清单本身
    是**审计侧**与报告要用的对账信息，故只进 `manifest`。
    """
    referenced = sorted({str(name) for name in refs if str(name)})
    ref_set = set(referenced)
    titled = sorted(
        {
            str(item.get("objective") or "")
            for item in displays
            if item.get("titled") and str(item.get("objective") or "")
        }
    )
    titled_set = set(titled)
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
        and str(item.get("objective") or "") not in titled_set
    ]
    return {
        "referenced": referenced,
        "listed": bool(listed),
        "titled": titled,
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

    `coupled`是全图「被选择器按名引用的实体名」并集，供 `classify` 判
    `kept / coupled`。跨文件的并集是必须的：引用可能在 `.mcfunction` 里，而被引用的
    `CustomName` 在同图某个 `.mca` 的实体 NBT 里。

    `book_translate`是全图成书里**靠 `translate` 键显示**的页清单。跨文件合并
    同样必须：书在区块里，语言文件在资源包里，两边的键名要在 `manifest` 这一层才对得上。

    `objective_refs` / `objectives_listed` / `objective_displays`同理：
    `DisplayName` 与 `DisplaySlots` 都在 `scoreboard.dat` 里，`setdisplay` 引用可能写在
    `.mcfunction` 或某个区块的命令方块里 —— 只有全图并集才能判出「哪些显示名根本没人引用」。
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
            # 数据包 JSON 除外，另两个载体：`lang_key` / `json_string`）
        try:
            result = detect.detect_file(source, mc_band)
        except (sources.SourcesError, nbt.NbtError, OSError, detect.DetectError) as exc:
            # 兜底：`detect` 内部已按文件记账，走到这里说明有意料外的读取失败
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
        # 整行命令按 `group_id` 汇集（`detect` 已按组去重）。跨文件合并：`group_id`
        # 由 `source_file` 参与计算，不同文件不会撞同一组，`update` 是安全的。
        containers = payload.setdefault("containers", {})
        for group_id, line in (result.get("containers") or {}).items():
            containers.setdefault(str(group_id), str(line))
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
    """`rel(源语言文件) → {键: 目标语言（`zh_cn`）已有值}`。

    为什么要在这里读：语言包常常**已经带中文**（作者发布时附了 `zh_cn.json`，或上一轮
    写过一部分）。以前只在 `write` 阶段判 `skipped_existing`，于是 scan 之后
    `check` / 报告 / `--only` 全都把它当待翻，白跑一遍 API 再在最后丢掉。

    三条口径与 `packs.plan_lang` 保持一致（判据仍只有 `plan_lang` 一份，这里只做读取）：

    * 目标文件不存在 ⇒ 该源没有映射（空），不建键；
    * 目标文件解析失败（坏 JSON / 坏编码）⇒ 当空 —— **不阻断 scan**，写回阶段会自己报；
    * 值的「非空且不等于源值」由 `_classify_all()` 判（等于源值的是上一轮留下的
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
            # 坏文件当空：只为「省一次翻译」，不是校验器。真坏档由 check / write 报。
            maps[rel] = {}
    return maps


def _classify_all(
    payload: dict,
    overrides: Mapping[str, dict],
    vanilla: object | None = None,
    coupled_names: Sequence[str] = (),
    target_maps: Mapping[str, Mapping[str, str]] | None = None,
    objective_unreferenced: Sequence[str] = (),
    keep_decisions: Mapping[str, str] | None = None,
) -> None:
    """对 `status == "todo"` 的条目调 `classify`；终态条目一律不改写。

    `vanilla` 是官方词库（`snapshot.Snapshot`）；给定则对资源包语言键执行原版闸门。
    `coupled_names`是全图被选择器按名引用的实体名集合，交给 `classify` 判
    `kept / coupled`。`target_maps`是 `_target_lang_maps()` 的结果：目标语言里
    已有**不同**的非空译文 ⇒ 直接 `skipped / target:exists`，不调 `classify`、不送翻。
    `objective_unreferenced`是「没有被 `setdisplay` / `objectives list`
    引用到的 objective 显示名条目 uid」—— 这些名字玩家看不到，翻了也没人看。
    `keep_decisions`是 `lists/keep-candidates.tsv` 里已填的裁决（键已归一），
    命中「保留」的整串原文直接判 `kept / keep:candidate`。
    """
    stable_keys = payload["stable_keys"]
    names = set(coupled_names)
    maps = target_maps or {}
    decisions = dict(keep_decisions or {})
    unreferenced = {str(uid) for uid in objective_unreferenced}
    for entry in payload["entries"]:
        if entry.get("status") != "todo":
            continue
        loc = entry.get("loc")
        if isinstance(loc, Mapping) and str(loc.get("type") or "") == "lang_key":
            source_rel = str(entry.get("source_file") or "").replace("\\", "/")
            existing = maps.get(source_rel, {}).get(str(loc.get("key") or ""))
            #: 等于源值的只是上一轮留下的英文副本（`plan_lang` 已开口子），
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
            "keep_decisions": decisions,
        }
        if entry.get("why") == "face:empty-slot":
            status, why = classify.classify_face_empty_slot(entry, context)
        else:
            status, why = classify.classify(entry, context)
        entry["status"] = status
        entry["why"] = why


def _apply_group_collisions(payload: dict, scan_failures: List[dict]) -> int:
    """撞组条目置 `unsupported`，每条冲突记一条 `scan_failures`。"""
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
            # E5（`loc = null ⟺ status = unsupported`）：本函数是**第二个**写 unsupported 的
            # 入口，必须与 detect 侧同口径，否则 `entries.validate_schema()` 抛错、整图 scan
            # 零产物（实测 8 条）。**只清 loc，`field_path` 必须保留** —— `audit`
            # 的 D 桶按 `(source_file, field_path)` 认领条目，清掉路径会让这批原文被误报成
            # 残留英文；`write` 只看 accepted，留着路径不会被写回去。
            entry["loc"] = None
        scan_failures.append(
            {
                "source_file": str(members[0]["source_file"]) if members else "",
                "chunk_index": None,
                "reason": f"{detect.SCAN_PARSE}: group collision {group_id}",
            }
        )
    return len(collisions)


def _describe_identity_conflict(payload: Mapping[str, object]) -> str:
    """按 `group_id` 找重复 `slot`，输出最多 3 处 `source_file / chunk / field_path`。

    `entries.save()` 的 schema 校验只会说「同组同 slot 撞车」，不说是哪一组；
    实测排查要靠这三个字段回原始 NBT 定位。**只列前 3 组**，避免一张图撞 20 组时
    把错误消息刷成一屏。
    """
    by_group: Dict[str, List[Mapping[str, object]]] = {}
    for entry in payload["entries"]:  # type: ignore[index]
        by_group.setdefault(str(entry["group_id"]), []).append(entry)  # type: ignore[arg-type]
    bad: List[str] = []
    for members in by_group.values():
        slots = [int(str(member.get("slot") or 0)) for member in members]
        if len(set(slots)) == len(slots):
            continue
        head = members[0]
        bad.append(
            f"{head.get('source_file')} chunk={head.get('chunk')} {head.get('field_path')}"
        )
    if not bad:
        return "未发现同组同 slot 的重复（可能是别的 schema 约束）"
    tail = "…" if len(bad) > 3 else ""
    return "冲突组：" + "；".join(bad[:3]) + tail


def todo_split(items: Sequence[Mapping[str, object]]) -> Tuple[int, int]:
    """待翻条目拆两个口径 —— 返回 `(有原文可翻, 空槽)`。

    `todo` 这一个数混着两类完全不同的东西：

    * **有原文**：真正要花钱调模型去翻的；
    * **空槽**（`original` 去掉空白后为空）：游戏留下的占位 —— 告示牌空行、
      空书名、空行 lore，`classify` 会把它们保持 `todo`/`face:empty-slot`，
      而 API 对这种条目也翻不出任何东西。

    只看 `todo` 会把它算进「还剩多少要花钱」，实测里这类条目成百上千，
    于是「还剩 1,200 条待翻」看着吓人、实际只有 300 条要发请求。
    两个口径都由 `scan` / `check` 一起写进 `stats.json`，`manifest.counts`
    仍是原来的三键（形态不扩）。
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


#: 命令侧载体类型 —— 只有这两类条目的 `original_component` 是一条运行时
#: 会执行的命令（`cmd_component` 是组件字段定位、不整行执行，不收）。
RUNTIME_OVERRIDE_LOC_TYPES: frozenset = frozenset({"cmd_snbt", "line_key"})

#: 「运行时会重写告示牌 / 成书」的键对判据。把前两类写作
#: `front_text.messages` / `written_book_content.pages`，但真实命令里两个键之间
#: 隔着别的 NBT 键（`{front_text:{color:…,messages:[…]}}`、
#: `{"minecraft:written_book_content":{pages:[…]}}`），逐字子串永远匹配不上 ——
#: 故按「一对键都出现在命令文本里」判定；`click_event` 单键即可（实测命中的
#: 形态就是 `click_event:{action:"run_command",…}`）。
RUNTIME_OVERRIDE_KEY_PAIRS: Sequence[Sequence[str]] = (
    ("front_text", "messages"),
    ("written_book_content", "pages"),
    ("click_event",),
)


def _is_runtime_override_command(
    entry: Mapping[str, object], containers: Mapping[str, str] | None = None
) -> bool:
    """该条目是不是「运行时会用英文重写牌面/成书」的命令侧条目。

    `containers` 是 `{group_id: 整行命令}`；缺省时回落条目的 `original_component`
    （内存形态里 `load()` 会把它挂回去）。两者取到的值相同 —— 传 `containers` 只是
    避免为了这一条判据去按住整份 `entries.json`。
    """
    loc = entry.get("loc")
    if not (isinstance(loc, Mapping) and str(loc.get("type") or "") in RUNTIME_OVERRIDE_LOC_TYPES):
        return False
    command_text = ""
    if containers:
        command_text = str(containers.get(str(entry.get("group_id") or "")) or "")
    if not command_text:
        command_text = str(entry.get("original_component") or "") or str(entry.get("original") or "")
    return any(
        all(key in command_text for key in pair) for pair in RUNTIME_OVERRIDE_KEY_PAIRS
    )


def runtime_override_map(payload: Mapping[str, object]) -> Dict[str, dict]:
    """建「命令侧文本 → 静态牌」的内存映射（**只读纯函数**，不落盘）。

    命令侧条目（`loc.type ∈ {cmd_snbt, line_key}`）的 `original_component` 在玩家
    触发时会用**英文**整面重写静态告示牌 / 成书—— 静态牌翻得再好也会被盖
    回去。本映射把「命令侧字面量文本」对到「静态 `front_text` 面里同文的位置」，
    供 `report` 单列「运行时会被英文覆盖」段（**只报不改**）。

    * 静态侧：`entries.is_face_entry()` 且 `field_path` 落在 `front_text` 的面
      （只认正面；`back_text` 不混进本段）。
    * 命令侧：`_is_runtime_override_command()`（判据见常量注释）。
    * 交叉匹配口径（**定死：逐字节精确相等**）：命令侧 `original`（抽出的文本片段，
      如 `TIME`）与静态牌面行 `original` 逐字节比对，仅以 `strip()` 排除空串。
      **不做**去空白 / 大小写归一 —— 实测归一（去空白 + 小写）与精确匹配命中
      完全一致（都是 14 值、零差异），取更严格的精确口径，避免把大小写不同的
      「另一个词」误挂到同一块牌上。若未来出现大小写漂移的实测，再议归一。
    * 返回 `{文本: {"static": [...], "commands": [...]}}`，只含非空文本。
    * **状态过滤不在这里做**：失败态集合的定义在 `report`，scan 不抄第二份
      —— report 侧拿 `FAILED_STATUSES ∪ {todo, idle_pending}` 再筛。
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
    """按状态统计（`counts` 与 CLI 摘要共用）。

    除按状态分桶外，另给 `todo` 拆两个派生口径（`todo_with_text` /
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
    """`manifest.book_translate` —— `translate` 页在**语言文件这一侧**的对账摘要。

    `translate` 页的书页一个字节都不改（「不做覆盖」），中文写进资源包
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


def _keep_candidate_rows(
    payload: Mapping[str, object], dropped: Sequence[Mapping[str, object]]
) -> List[dict]:
    """把**待派工**条目里「疑似该保留」的原文聚成清单行，供 `lists/keep-candidates.tsv`。

    只收 `status == "todo"`：`kept` / `skipped` 的条目本来就不到派工，把它们也收进来
    只会让清单淹掉（实测一张图 647 条 `kept/shape`）。判据全部来自
    `classify.keep_candidate_reason()`，本函数只做**聚合**（按原文计数、留一个示例路径），
    不改任何条目状态。

    `dropped` 是 `glossary.candidates.filtered.tsv` 那批被剔掉的候选：其中因「小写形式
    在语料里出现过」被剔、但自身不是全小写的（`C418` ← 资源 ID 里的 `c418`）同样是
    署名嫌疑，交给人工一并裁决。
    """
    dropped_terms = {
        str(row.get("term") or "")
        for row in dropped
        if str(row.get("reason") or "") == "lowercase"
    }
    grouped: Dict[str, dict] = {}
    for entry in payload["entries"]:  # type: ignore[index]
        if str(entry.get("status") or "") != "todo":
            continue
        original = str(entry.get("original") or "")
        if not original.strip():
            continue
        reason = classify.keep_candidate_reason(
            original,
            str(entry.get("field_path") or ""),
            str((entry.get("loc") or {}).get("type") or "")
            if isinstance(entry.get("loc"), Mapping)
            else "",
            dropped_terms,
        )
        if not reason:
            continue
        record = grouped.get(original)
        if record is None:
            grouped[original] = {
                "original": original,
                "count": 1,
                "reason": reason,
                "example": str(entry.get("field_path") or ""),
            }
        else:
            record["count"] += 1
            # 同一原文可能落在多处（书页 + NBT）：示例取首个，原因取首个命中的那条 ——
            # 归因只用于人工分流，不值得为「多因并存」再造一种写法。
    return sorted(
        grouped.values(), key=lambda row: (-int(row["count"]), str(row["original"]))
    )


def _protect_rules(payload: Mapping[str, object]) -> List[str]:
    """`manifest.protect`：本次实际生效的保护规则名（字典序、去重）。"""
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


#: 合法命令首词的形态（与 `registry.command_word()` 的归一口径一致，只多一个长度限）。
_COMMAND_WORD_FULL = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def _registry_coverage(payload: Mapping[str, object]) -> dict:
    """`registry_coverage`：被 `registry` 认领（载体有重建器）的条目数 + 缺口清单。

    `missing` 只统计 **`loc is None`** 的条目（真·无载体 = 真·表外命令）。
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
    """列出 `root` 下残留的 `*.mcl10n.tmp`（只上报，不删除）。"""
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


# --------------------------------------------------------------------------
#  `manifest.json` 的读写与阶段链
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
    """旧产物的**拒跑提示**；当前产物返回 `None`。两条判据：结构 + 覆盖。

    为什么必须拒跑而不是「按缺键兜底」：schema 2 的 `stage` 是 `completed_stages[-1]`
    的派生量，「本阶段跑完没有」这件事在 schema 1 里根本无法表达（旧产物只有一个
    自报的 `stage`）。按缺键兜底会让报告抬头、闸门复用、拒收历史三处同时读到
    假结论 —— 那比让人重扫一次贵得多。

    第二条判据（`scanner` 签名）解决的是**另一种**过期：文件读得懂、字段都在，
    但扫描器的载体键表 / 提取判据变了 ⇒ 旧产物是在**旧覆盖面**上建的。本图实测
    旧产物 14234 条、当前代码 16763 条（差 2488 条对话）—— 不拦就会在一个少 2500 条
    的集合上宣布「100% 翻完」。

    提示必须是**可执行**的：只说「重跑 scan」，且点明不会丢已翻内容（`scan` 按
    `source_file + stable_key` 搬运旧译文）。
    """
    schema = manifest.get("schema")
    if not manifest:
        # 空 dict（文件缺失 / 损坏）走各阶段自己的「缺少产物，请先跑 scan」，不在这里重复。
        return None
    if schema != MANIFEST_SCHEMA:
        found = "缺失" if schema is None else repr(schema)
        return (
            f"产物由旧版 scan 生成（manifest.schema={found}，当前需要 {MANIFEST_SCHEMA}）："
            "schema 2 把 `stage` 改成 `completed_stages[-1]` 的派生量，旧产物无从判定"
            "「哪个阶段真的跑完了」。请重跑 scan 后继续（重扫按 stable_keys 搬运旧译文、"
            "不会丢已翻内容；旧条目表读不出则停下给丢弃命令，不静默清零）"
        )
    expected = scanner_signature()
    found_sig = str(manifest.get("scanner") or "")
    if found_sig != expected:
        return (
            f"产物由**不同版本**的扫描器生成（manifest.scanner="
            f"{found_sig or '缺失'}，当前需要 {expected}）："
            "扫描器的载体键表或提取判据已变，沿用旧产物会在**旧覆盖面**上继续跑 ——"
            "本图实测旧产物 14234 条、当前代码 16763 条（差 2488 条对话）。"
            "请重跑 scan 后继续（重扫按 source_file + stable_key 搬运旧译文、不会丢已翻内容；"
            "旧表读不出则停下、不覆盖）"
        )
    return None


def structural_error(
    manifest: Mapping[str, object], out_dir: str | pathlib.Path
) -> str | None:
    """`structural.tsv` 声明与产物记录不一致时的**拒跑提示**；一致返回 `None`。

    声明只在 `scan` 建条目那一刻生效：`cmdkit` 对**表外**族一个字面量都不抽，
    所以「扫描之后才把某个词声明成 structural」对已有条目**没有追溯力** ——
    `entries.json` 里已经抽出来的字面量照旧在那儿，条目也照旧是 `todo`。
    不提示的话现场是：声明写了 → `check` 第 2 道过了（census 是新的）→ 人以为生效了。

    判据比的是**内容哈希**（`registry.declared_hash()`），不是文件 mtime：读一遍文件
    不改内容会把 mtime 刷新，据此提示重扫是噪音；而补一行注释 / 调行序不改变判定，
    也必须静默通过。

    两种「读不到记录」的情形分开处理：

    * 产物没有 `manifest.structural`（本版之前的产物）且当下也没有声明 ⇒ 静默
      （最常见的场景就是没有 `structural.tsv`，为它每次都提示等于狼来了）；
    * 有声明但产物没有记录 ⇒ 报错：无法确认这些词在扫描时就已生效，只能重扫。
    """
    if not manifest:
        # 空 dict（产物缺失 / 损坏）由各阶段自己的「请先跑 scan」负责，不在这里重复。
        return None
    try:
        current = registry.load_map_structural(out_dir)
    except registry.RegistryError as exc:
        # 声明文件本身不合法（词形 / 命中已登记族）：与 `scan` 同一份报错，带行号。
        return str(exc)
    recorded_raw = manifest.get("structural")
    recorded: set = set()
    has_record = isinstance(recorded_raw, Mapping)
    if has_record:
        listed = recorded_raw.get("declared")  # type: ignore[union-attr]
        if isinstance(listed, list):
            recorded = {str(word) for word in listed}
            if str(recorded_raw.get("hash") or "") != registry.declared_hash(recorded):
                # 记录自相矛盾（词表与哈希对不上）：产物被手改过，按不可信处理。
                has_record = False
    if not has_record and not current:
        return None
    added = sorted(current - recorded)
    removed = sorted(recorded - current)
    if has_record and not added and not removed:
        return None
    detail: List[str] = []
    if not has_record:
        detail.append(
            f"产物没有记录声明（{len(current)} 个词：{', '.join(sorted(current))}）——"
            "这份产物由旧版 scan 生成，无法确认它们在建条目时就已生效"
        )
    else:
        if added:
            detail.append(f"新增 {len(added)} 个：{', '.join(added)}")
        if removed:
            detail.append(f"删除 {len(removed)} 个：{', '.join(removed)}")
    root = str(manifest.get("root") or "<存档路径>")
    work = str(pathlib.Path(out_dir).parent)
    return (
        f"{registry.MAP_STRUCTURAL_FILE} 的声明与产物不一致（声明只在 scan 建条目那一刻"
        f"生效，对已有条目没有追溯力）：{'；'.join(detail)}。"
        "继续跑会在**旧视图**上出清单（该抽的字面量没抽、该放行的地方还在待办里）。"
        f"下一步：{config.self_command('scan', root, '--work', work)}"
        "（重扫按 source_file + stable_key 搬运旧译文、不会丢已翻内容；旧表读不出则停下、不覆盖）"
    )


def stage_of(manifest: Mapping[str, object]) -> str:
    """`stage` 的派生口径（不变量）：`completed_stages[-1]`，缺键时退回 `stage`。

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

    这条断言是阶段记账的核心不变量：任何阶段忘了走 `record_stage()` 而是硬写 `stage`
    （之前 `check` / `apply` / `translate` / `validate` / `report` 各写各的），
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
    entries.write_json(pathlib.Path(path), dict(manifest))


#: 重扫搬运的六个计数键 —— `_carry_previous()` 的各处返回（无旧产物 / 显式丢弃 /
#: 正常搬运）必须同一形态，抽成常量免得三处抄错。
_CARRIED_KEYS: Tuple[str, ...] = (
    "carried_translation",
    "carried_anchor",
    "carried_manual",
    "carried_override",
    "carried_auto",
    "missed",
)


def _empty_carried() -> Dict[str, int]:
    """搬运计数全零。每次返回新 dict（调用方可能就地加），不共享可变对象。"""
    return {key: 0 for key in _CARRIED_KEYS}


def _unreadable_error(
    out_dir: pathlib.Path,
    root: str,
    work: str,
    cause: Exception,
    backup_exc: Exception | None = None,
) -> ScanError:
    """旧表读不出时的结论：说清原异常、盘上没动、以及唯一出路那条命令。"""
    tail = f"，上一代也恢复不了（{backup_exc}）" if backup_exc is not None else ""
    # 解析成绝对路径：提示说「直接粘贴」，相对路径换个目录就失效。
    command = config.self_command(
        "scan",
        str(pathlib.Path(root).resolve()),
        "--work",
        str(pathlib.Path(work).resolve()),
        "--discard-old",
    )
    return ScanError(
        f"上一轮条目表读不出（{cause}）；{out_dir.name} 下的 entries.json / "
        f"containers.json 一个字节都没动{tail}。\n"
        "确认丢弃上一轮条目表（已翻的译文会一并丢失）后，直接粘贴下面这条：\n"
        f"  {command}"
    )


def _restore_previous(
    out_dir: pathlib.Path,
    path: pathlib.Path,
    messages: List[str],
    root: str,
    work: str,
    cause: Exception,
) -> dict:
    """读写到一半的产物 ⇒ 先试上一代；上一代也没有才停下，一份都不覆盖。"""
    try:
        previous = entries.restore_backup(path)
    except entries.EntriesError as backup_exc:
        raise _unreadable_error(out_dir, root, work, cause, backup_exc) from cause
    messages.append(
        "上一代已恢复：上一次保存的两次写之间有中断，已用 "
        f"entries.json{entries.BACKUP_SUFFIX} / containers.json{entries.BACKUP_SUFFIX} "
        "覆盖那份半成品"
    )
    return previous


def _carry_previous(
    out_dir: pathlib.Path,
    payload: dict,
    messages: List[str],
    root: str,
    work: str,
    discard_old: bool = False,
) -> dict:
    """重扫搬运：旧 `entries.json` 存在则按 `stable_key` 搬运译文与人工决定。"""
    path = out_dir / "entries.json"
    if discard_old:
        entries.discard_old(path)
        messages.append(
            "已按 --discard-old 丢弃上一轮条目表：不再读入，正式名与备份都已删除"
        )
        return _empty_carried()
    if not path.is_file():
        return _empty_carried()
    try:
        previous = entries.load(path)
    except entries.SchemaError as exc:
        # 旧结构不是「写到一半」：它结构完整、读得懂，只是这一版不认。恢复上一代
        # 会把比它更旧的条目表悄悄顶上来，故直接停。**必须排在 `EntriesError` 前**：
        # `SchemaError` 是它的子类，顺序反了这条永远走不到。
        raise _unreadable_error(out_dir, root, work, exc) from exc
    except entries.EntriesError as exc:
        previous = _restore_previous(out_dir, path, messages, root, work, exc)
    carried = entries.carry(previous, payload)
    if any(
        carried[key] for key in ("carried_translation", "carried_manual", "carried_auto")
    ):
        messages.append(
            f"重扫搬运：译文 {carried['carried_translation']} 条"
            f"（其中带盘上锚点 {carried['carried_anchor']} 条）、"
            f"人工决定 {carried['carried_manual']} 条（`override:`）、"
            f"自动判定 {carried['carried_auto']} 条"
        )
    return carried


def _write_fingerprint(
    out_dir: pathlib.Path, root: str, messages: List[str]
) -> dict | None:
    """把「本次扫描读了哪些源文件、各自多大 / 何时改」落到 `fingerprint.json`。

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


def run(
    root: str,
    work: str = DEFAULT_WORK,
    mcver: str | None = None,
    discard_old: bool = False,
) -> dict:
    """执行 `scan`；返回 `{"ok", "out_dir", "counts", "messages"}`。"""
    # 阶段墙钟计时（写进 `stats.scan.elapsed`，诊断量、不进任何判定）。
    started = time.monotonic()
    messages: List[str] = []
    # 不调模型的阶段：缺 `DASHSCOPE_API_KEY` 不得阻塞
    try:
        cfg = config.load(require_key=False)
    except config.ConfigError as exc:
        raise ScanError(f"默认配置不可用: {exc}") from exc
    # 把 `extra_structural_commands` 与本图 `structural.tsv` 灌进登记表视图（本进程内
    # `cmdkit._detect` 立刻按 structural 认这些词、0 字面量）。census / coverage 都基于
    # 同一份视图。产物目录必须在**这里**算出来（纯路径计算、无副作用）：
    # 声明文件就住在里面，算晚了这一轮就读不到，`check` 第 2 道照样报表外前缀。
    out_dir = out_dir_for(root, work)
    try:
        extra_structural = registry.apply_config(cfg, out_dir)
    except registry.RegistryError as exc:
        raise ScanError(str(exc)) from exc
    if extra_structural:
        messages.append(
            f"配置追加 structural：{len(extra_structural)} 族"
            f"（{', '.join(sorted(extra_structural))}）"
            "—— 按「无玩家可见文本」处理，不抽字面量"
        )
    # 本图声明的**独立**一份（不含配置追加）：manifest 要记的是「这张图的声明是哪一版」，
    # 配置追加属于全局口径，改它由 scanner 签名 / 配置校验负责，不该混进这份账。
    declared_structural = registry.load_map_structural(out_dir)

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
            " 原版闸门不生效（不得反推版本串；需要它请用 --mcver 指定档位）"
        )
    elif tier is None:
        messages.append("词库档位判不出：check 将 blocked，可用 --mcver 或补 data/snap")
    elif version["mc_version"] and tier != version["mc_version"]:
        messages.append(f"词库档位取不到精确档，退到 {tier}（report 须标注）")
    if tier is not None and vanilla is None:
        messages.append(f"词库档位 {tier} 取不到快照：原版闸门不生效（检查 data/snap）")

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

    out_dir.mkdir(parents=True, exist_ok=True)

    overrides = classify.load_overrides(out_dir / "overrides.tsv")
    # 候选表裁决「保留」在**建条目时**就生效（与 `overrides.tsv` 同一时机）：
    # 候选表在上一轮 `scan` 产出、人工填完裁决后重扫，本轮的这批文本直接落终态，
    # 不再进派工。裁决文件不存在 ⇒ 空表，本行为空操作。
    keep_table = out_dir / "lists" / "keep-candidates.tsv"
    keep_decisions = classify.normalize_keep_decisions(glossary.keep_decisions(keep_table))
    scoreboard = _scoreboard_summary(objective_refs, objectives_listed, objective_displays)
    # 目标语言里已有的非空译文由 scan 阶段就跳过（不等到 write）。
    # 没被 setdisplay / objectives list 引用到的 objective 显示名也在这里跳过。
    _classify_all(
        payload,
        overrides,
        vanilla,
        coupled,
        _target_lang_maps(source_list),
        [str(row["uid"]) for row in scoreboard["unreferenced_displays"]],
        keep_decisions,
    )
    carried = _carry_previous(
        out_dir, payload, messages, root=root, work=work, discard_old=discard_old
    )
    collisions = _apply_group_collisions(payload, scan_failures)

    for name in _find_tmp_files(root):
        messages.append(f"发现残留临时文件 {name}：不作为输入、本次不清理")
    for item in version_exempt:
        messages.append(
            f"chunk 压缩类型不支持，原样保留：{item['source_file']} #{item['chunk_index']}"
        )

    # 去重前移：**落盘之前**打 primary / alias 标记。只写 `dedup_role` /
    # `dedup_of` / `dedup_key` 三个字段，不删条目、不改 `status` / `translation`，
    # 也不进任何缓存键 —— 它只说明「这一组的译文可以从别处抄」，不说明「送模型的
    # 提示词长什么样」。`prompt_version` / `model` 取自配置，与 `translate` 同源；
    # `glossary_hash` 取空（扫图时术语表还没产出，且它对所有条目是同一个常量，
    # 不影响「哪些组同键」这个等价关系）。
    dedup_summary = dedup.mark(
        payload["entries"], str(cfg["prompt_version"]), str(cfg["model"])
    )

    try:
        entries.save(out_dir / "entries.json", payload)
    except entries.SchemaError as exc:
        # `SchemaError` 不许裸穿到 `main()`：要求失败即停且落到结构化状态，
        # 裸 traceback 既进不了 `manifest` 也进不了 `scan_failures`。
        raise ScanError(
            f"条目表自检不过（{exc}）；{_describe_identity_conflict(payload)}"
        ) from exc
    # 候选表先过滤再落盘：普通名词 / 品牌 / 所有格修饰的名词逐行剔除，
    # 剔掉的写 `glossary.candidates.filtered.tsv` 留痕（不静默丢弃，也不动闸门）。
    candidate_rows = glossary.candidates(payload["entries"])
    kept_candidates, dropped_candidates = glossary.filter_candidates(
        candidate_rows, glossary.corpus_of(payload["entries"])
    )
    #: 只出现 1–2 句的大写词不进主表（门槛 3 句是既定的降噪值，不降），但也不
    # 让它彻底消失 —— 以 `rare:<n>` 落到 filtered 表，人工仍能看到「这个人名只出现一次」。
    dropped_candidates += glossary.low_frequency_candidates(
        payload["entries"], {row["term"] for row in kept_candidates}
    )
    glossary.write_candidates(out_dir / "glossary.candidates.tsv", kept_candidates)
    glossary.write_filtered(out_dir / "glossary.candidates.filtered.tsv", dropped_candidates)
    if dropped_candidates:
        rare_rows = [
            row
            for row in dropped_candidates
            if str(row.get("reason") or "").startswith("rare:")
        ]
        noun_rows = len(dropped_candidates) - len(rare_rows)
        parts: List[str] = []
        if noun_rows:
            parts.append(f"过滤掉普通名词 {noun_rows} 行")
        if rare_rows:
            parts.append(f"低频候选 {len(rare_rows)} 行（reason=rare:<句数>）")
        messages.append(
            f"专名候选表：剩 {len(kept_candidates)} 行；"
            + "、".join(parts)
            + "，明细见 glossary.candidates.filtered.tsv"
        )

    # 保留项候选：署名 / 品牌 / 罗马数字 / 纯格式串在**派工之前**露面。
    # 这批文本本就该留在英文，但扫描链把它们判 `todo` 送进派工，模型照常译、
    # 译回原文，最后在 `validate` 集中变成 V5 空转 —— 一次派工 + 一轮裁决 +
    # 两轮闸门往返全是可省的。本步只产清单、不改任何条目状态；裁决生效在
    # 「填了裁决后再扫一遍」这一步（与 overrides.tsv 同位置、同时机）。
    keep_added, keep_total, keep_undecided = glossary.merge_keep_candidates(
        out_dir / "lists" / "keep-candidates.tsv",
        _keep_candidate_rows(payload, dropped_candidates),
    )
    if keep_total:
        messages.append(
            f"保留项候选：{keep_total} 条（本轮新增 {keep_added}，未裁决 {keep_undecided}）"
            "，见 lists/keep-candidates.tsv（裁决填「保留」或「照翻」后重跑 scan）"
        )

    counts = _counts_of(payload)
    protect = _protect_rules(payload)
    coverage = _registry_coverage(payload)
    book_summary = _book_translate_summary(book_translate, payload)

    manifest = {
        "schema": MANIFEST_SCHEMA,
        # 扫描器签名：覆盖范围变了就变（见 `scanner_signature()`）。与 `schema` 分工
        # 不同 —— schema 管结构，它管「扫出来的是不是同一批条目」。
        "scanner": scanner_signature(),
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
        # 「本次未改写清单」：常规扫描产物没有这个键，
        # 但 report.md 必须能列出它，故在此落一份（见报告 ⑦ 的偏差说明）
        "version_exempt": version_exempt,
        # `translate` 页的审计摘要。这类页书里只有键名、中文落在资源包
        # `zh_cn.*`，所以「有没有翻到」只能在语言文件这一侧核对；`uncovered`
        # 就是「书里引用了、但没有任何 en_us 语言文件提供该键」的键名清单 ——
        # 它非空就意味着玩家切到简体中文仍会看到英文，属交付缺口，必须显形。
        "book_translate": book_summary,
        # objective 显示名的可见性对账（`referenced` / `listed` /
        # `unreferenced_displays`）。没被引用的那批已在上面判 `skipped`，审计侧
        # 按同一份名单跳过 —— 否则它们会以「原文是英文、条目又不该翻」的形态
        # 出现在残留审计的 D 桶里，把真缺陷埋掉。
        "scoreboard": scoreboard,
        # `structural.tsv` 声明的**内容哈希 + 归一后词表**：声明只在建条目那一刻生效
        # （`cmdkit` 对未登记族一个字面量都不抽），所以「扫描之后又加了声明」必须能被
        # `check` / `translate` 认出来并让人重扫。比 mtime 可靠（读文件不改内容会被骗过），
        # 比字节可靠（补一行注释不该触发重扫）。见 `scan.structural_error()`。
        "structural": {
            "hash": registry.declared_hash(declared_structural),
            "declared": sorted(declared_structural),
        },
    }
    # `stage` 不是常量，而是 `completed_stages[-1]` 的派生量 —— 唯一入口。
    record_stage(manifest, STAGE_SCANNED, produced=True)
    write_manifest(out_dir / "manifest.json", manifest)

    counter = stats_mod.Stats()
    counter.set("scan", "entries", counts["entries"])
    counter.set("scan", "skipped_empty_faces", empty_faces)
    counter.set("scan", "todo", counts["todo"])
    # `todo` 拆两个口径（键表已随之扩到 20 项，见 `stats.COUNT_KEYS`）
    counter.set("scan", "todo_with_text", counts["todo_with_text"])
    counter.set("scan", "todo_empty", counts["todo_empty"])
    counter.set("scan", "unsupported", counts["unsupported"])
    counter.set("scan", "protected_skipped", counts["skipped"])
    counter.set("scan", "version_exempt", len(version_exempt))
    counter.set("scan", "scan_failed", len(scan_failures))
    # 搬运记账：的 20 个口径键没有这几项，走 `extra`（阶段内附加计数）。
    # 只替换 `scan` 段 —— 以前这里是 `to_dict()` 整体覆盖，一轮重扫就把上一轮的
    # `validate` / `write` / `verify` 全抹掉了。
    # 三项去重计数同样进 `extra`：`stats.COUNT_KEYS` 是冻结的封闭集合，
    # 新增计数**只许**走 extra，否则 `test_stats` 与本轮口径全得改。
    extra_counts = dict(carried)
    extra_counts["dedup_primary_groups"] = dedup_summary["primary_groups"]
    extra_counts["dedup_alias_groups"] = dedup_summary["alias_groups"]
    extra_counts["dedup_saved_chars"] = dedup_summary["saved_chars"]
    # 中英混排条目数。状态是 `skipped`、`why = mixed:latin` —— 它不是状态名，
    # 所以只能走 `extra`（`stats.COUNT_KEYS` 是冻结集合）。报告 ⑧ 段与
    # `lists/mixed-residue.txt` 的行数都用这个数对账。
    extra_counts["mixed_latin"] = sum(
        1
        for entry in payload.get("entries", [])  # type: ignore[union-attr]
        if isinstance(entry, Mapping) and str(entry.get("why") or "") == "mixed:latin"
    )
    stats_payload = stats_mod.merge(
        out_dir,
        "scan",
        counter.to_dict()["scan"],
        extra=extra_counts,
        elapsed=time.monotonic() - started,
    )
    # 阶段收尾追加一行快照（`stats.scan.jsonl`），供跨轮比对
    stats_mod.snapshot(out_dir, "scan", stats_payload)

    if dedup_summary["alias_groups"]:
        messages.append(
            f"同键去重：{dedup_summary['primary_groups']} 个 primary 组 / "
            f"{dedup_summary['alias_groups']} 个别名组"
            f"（省 {dedup_summary['saved_items']} 条 / {dedup_summary['saved_chars']} 字符，"
            "派工只发 primary，别名回填时按位置抄）"
        )

    # **最后一步**拍存档指纹（放在所有产物写完之后，绝不插在中间 —— 万一落盘
    # 失败也不影响任何既有产物）。只 stat 不读内容，300+ 个 `.mca` 也只是毫秒级。
    _write_fingerprint(out_dir, root, messages)

    if collisions:
        messages.append(f"组键撞车 {collisions} 组：该组条目已置 unsupported")
    if counts["entries"] == 0:
        messages.append("空输入：本次无可译文本，产物照常写出")
    else:
        # 派工体量估算（**只读、不落盘**）：扫完就知道「大概几批、要不要走 api」，
        # 不必等 translate 导完才发现。口径与 `translate` 的 `agentplan` 同一份代码；
        # 这里只数**原文非空**的 todo 条目、只数 primary 组（`dedup_role=alias` 不发请求），
        # 且不扣术语表 identity / overrides，所以是**上限估算**，给量级用，不是承诺值。
        # 真实值看 `lists/agent-plan.json`。
        volume = agentplan.volume_of_entries(
            [entry for entry in payload["entries"] if entry.get("status") == "todo"]
        )
        if volume["groups"]:
            estimate = agentplan.plan(volume)
            messages.append(
                "派工估算（粗估：只数原文非空的 todo 条目，未扣术语表 identity / overrides）："
                f"{volume['groups']} 组 / {volume['items']} 条 / {volume['chars']} 字符"
                f" → 约 {estimate['batches']} 批，全流程约 "
                f"{agentplan.fmt_number(estimate['est_total'])} 分钟"
                f"（agent 后端，预算 {agentplan.fmt_number(estimate['budget_min'])}）"
            )

    return {
        "ok": True,
        "out_dir": str(out_dir),
        "counts": {
            **counts,
            "scan_failed": len(scan_failures),
            "version_exempt": len(version_exempt),
            "carried_translation": int(carried["carried_translation"]),
            "carried_anchor": int(carried["carried_anchor"]),
            "carried_override": int(carried["carried_override"]),
            "carried_auto": int(carried["carried_auto"]),
            "dedup_primary_groups": dedup_summary["primary_groups"],
            "dedup_alias_groups": dedup_summary["alias_groups"],
            "dedup_saved_items": dedup_summary["saved_items"],
        },
        "messages": messages,
    }
