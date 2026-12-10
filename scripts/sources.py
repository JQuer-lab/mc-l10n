"""唯一的「去哪找文件」迭代器。

所有阶段都从这里拿文件，**不得**在其它模块重复实现目录遍历。

* `detect_kind()` 按输入根的目录结构判定四类输入；判不出抛 `SourcesError`
  （**不猜**）。`pack.mcmeta` 同时存在 `data/` 与 `assets/` 时按 `assets/` 优先
  判 `resourcepack`；证据串由 `detect_kind_detail()` 返回，供 `report.md` 用。
* `Source` 是唯一的文件句柄形状：目录文件与 zip 内条目同形，
  zip 内条目的 `rel` 为 `<归档相对路径>：<条目路径>`。
* `iter_sources()` 的顺序即最终扫描顺序：按 `rel` **字典序**逐个产出
  （zip 内条目按归档内路径字典序，随 `：` 前缀一起参与字典序）。
* 跳过落盘中间态的残留临时文件 `*.mcl10n.tmp`、`__MACOSX/`、`.DS_Store`、
  隐藏文件 / 隐藏目录；这些既不是输入，也不得当成备份。
*  的 zip 顶层前缀归一化只用于**白名单匹配**：`mypack/assets/...` 先剥掉
  唯一顶层前缀再比对，`rel` 仍保留原始条目名，写回侧据此定位。
"""

from __future__ import annotations

import gzip
import os
import pathlib
import zipfile
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Tuple

#: `detect_kind()` 认的四类输入 —— 清单只在这里维护一份。`detect_kind_detail()`
#: 按目录结构分派，不拿它做 `in` 判断（判定靠证据串，不是靠列表成员）；但每个结果都过
#: `_kind_result()` 校验：新增一类载体却忘了登记，会当场报错而不是悄悄流进 `manifest.kind`
#: 与报告文案（下游按字符串分派，静默多出一个值没人接）。
KINDS: tuple = ("world", "datapack", "resourcepack", "shaderpack")

_KIND_SET = frozenset(KINDS)

#: `Source.file_kind` 的封闭枚举。
FILE_KINDS: tuple = (
    "mca",
    "level_dat",
    "nbt",
    "dat",
    "mcfunction",
    "json",
    "lang",
    "mcmeta",
    "other",
)

#: 落盘中间态临时文件的后缀，绝不可被当成输入。
TMP_SUFFIX = ".mcl10n.tmp"

#: Windows 长路径前缀。**字面量别手打**：`"\\" * 2` 只是为了让这里一眼看出是
#: 「两个反斜杠 + ? + 一个反斜杠」，运行时必须恰好 4 个字符（多一个就 `[Errno 22]`）。
_LONG_PREFIX = "\\" * 2 + "?\\"


def fs_path(path: "str | pathlib.Path") -> str:
    r"""打开文件用的路径串：Windows 一律加 `\\?\` 前缀，其它平台原样返回。

    前缀要求**绝对且已规范化**（`\\?\` 会关掉 Win32 的路径规范化），所以统一过
    `os.path.abspath`；UNC 走 `\\?\UNC\server\share` 形态。已是前缀形态则幂等返回。

    存在理由：`write_bytes_atomic()` 的临时文件名比目标多 `TMP_SUFFIX`（12 字符），
    目标路径接近 MAX_PATH=260 时只有临时文件那一条会 `[Errno 2]`，写回中途失败
    （`LongPathsEnabled=0` 的 Windows 上 Python 3.14 仍受此限制）。
    """
    text = os.fspath(path)
    if os.name != "nt":
        return text
    if text.startswith(_LONG_PREFIX):
        return text
    absolute = os.path.abspath(text)
    if absolute.startswith("\\\\"):
        return _LONG_PREFIX + "UNC" + absolute[1:]
    return _LONG_PREFIX + absolute


def atomic_write_text(target: "str | pathlib.Path", text: str) -> None:
    r"""文本落盘事务：同目录临时文件 → `fsync` → `os.replace`。

    为什么要原子：这些文件（`entries.json` / `containers.json` / `rejects.json` /
    `fingerprint.json` / `stats.json` / 验收缓存）都被别的阶段当**输入**读，裸写被
    中断（Ctrl-C / 断电 / 进程被杀）会留下**截断的坏 JSON**，而调用方对坏 JSON 的
    口径普遍是「读不出来就当没有」——一张本来不达标的图会静默变成「达标」
    （`rejects.json` 截断 ⇒ `rejects_now = 0`）。

    临时文件与目标**同目录**：`os.replace` 只在同一分区内保证原子，跨分区会退化成
    「复制 + 删除」。临时名固定（`TMP_SUFFIX`，不加随机后缀）—— 同一份产物目录不会
    被两个进程同时写，固定名反而让残留可被发现。IO 一律经 `fs_path()`：临时名比目标
    多 12 字符，长路径下只有它那一条会 `[Errno 2]`。
    """
    path = pathlib.Path(target)
    tmp_fs = fs_path(path.with_name(path.name + TMP_SUFFIX))
    try:
        with open(tmp_fs, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_fs, fs_path(path))
    except BaseException:
        try:
            os.unlink(tmp_fs)
        except FileNotFoundError:
            pass
        raise


def atomic_copy(source: "str | pathlib.Path", target: "str | pathlib.Path") -> None:
    """字节级复制，事务与 `atomic_write_text()` 同一套：同目录临时文件 → `fsync` → 替换。

    备份要求**逐字节等同**原件：走文本编解码会多出一道「解码再编码」的改写机会，
    而 74 MB 的条目表解一次也只是白花内存。半份的 `.bak` 比没有备份更糟 ——
    读侧会把它当成「上一代」恢复。
    """
    src_fs = fs_path(source)
    dst = pathlib.Path(target)
    tmp_fs = fs_path(dst.with_name(dst.name + TMP_SUFFIX))
    try:
        with open(src_fs, "rb") as reader, open(tmp_fs, "wb") as writer:
            for block in iter(lambda: reader.read(1 << 20), b""):
                writer.write(block)
            writer.flush()
            os.fsync(writer.fileno())
        os.replace(tmp_fs, fs_path(dst))
    except BaseException:
        try:
            os.unlink(tmp_fs)
        except FileNotFoundError:
            pass
        raise


def maybe_gunzip(raw: bytes) -> bytes:
    """gzip 魔数就解压，否则原样返回 —— 「NBT / `.dat` 可能是 gzip」的唯一判断点。

    只认魔数不猜：`\\x1f\\x8b` 是 gzip 的固定头两字节，而裸 NBT 的首字节是 tag 类型，
    两者不相交。解压失败照旧抛给调用方 —— 各处的外层 `except` 与文案不变，这里不吞。
    """
    return gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw


_EXT_KINDS = {
    ".mca": "mca",
    ".nbt": "nbt",
    ".dat": "dat",
    ".mcfunction": "mcfunction",
    ".json": "json",
    ".lang": "lang",
    ".properties": "lang",
}

#: 数据包 / 资源包内部纳入的文件扩展名（「纳入」清单）。
_PACK_SUFFIXES = {
    "datapack": (".json", ".mcfunction"),
    "resourcepack": (".json", ".lang", ".properties"),
    "shaderpack": (".lang", ".properties"),
}

#: 数据包 / 资源包内部纳入的路径前缀（已剥顶层前缀的相对路径）。
_PACK_PREFIXES = {
    "datapack": ("data/",),
    "resourcepack": ("assets/",),
    "shaderpack": ("shaders/",),
}


class SourcesError(Exception):
    """输入路径判不出类型、不存在或 zip 无法读取。"""


@dataclass(frozen=True)
class Source:
    """统一输入句柄：目录文件与 zip 内条目同形。"""

    #: 相对 `root` 的路径；zip 内条目为 `<归档相对路径>：<条目路径>`
    rel: str
    #: 目录文件为文件自身；zip 内条目为**归档文件**的绝对路径
    abs_path: pathlib.Path
    #: None 或 zip 归档的绝对路径
    container: pathlib.Path | None
    #: None 或 zip 内条目名
    entry: str | None
    #: `mca / level_dat / nbt / dat / mcfunction / json / lang / mcmeta / other`
    file_kind: str

    @property
    def is_zip_member(self) -> bool:
        """是否为 zip 内条目（整包重打包路径）。"""
        return self.container is not None

    @property
    def name(self) -> str:
        """文件名（zip 内条目取条目路径的末段）。"""
        if self.entry is not None:
            return self.entry.rsplit("/", 1)[-1]
        return self.abs_path.name

    def read_bytes(self) -> bytes:
        """读整份字节；zip 内条目按条目读取。"""
        if self.container is not None and self.entry is not None:
            try:
                with zipfile.ZipFile(self.container, "r") as archive:
                    return archive.read(self.entry)
            except (OSError, KeyError, zipfile.BadZipFile) as exc:
                raise SourcesError(f"zip 条目无法读取: {self.rel}: {exc}") from exc
        try:
            return self.abs_path.read_bytes()
        except OSError as exc:
            raise SourcesError(f"文件无法读取: {self.rel}: {exc}") from exc

    def __repr__(self) -> str:
        return f"Source(rel={self.rel!r}, file_kind={self.file_kind!r})"


def file_kind_of(name: str) -> str:
    """按扩展名与文件名映射到 `FILE_KINDS`；`level.dat` 单独识别。"""
    base = str(name).rsplit("/", 1)[-1]
    if base == "level.dat":
        return "level_dat"
    if base == "pack.mcmeta":
        return "mcmeta"
    lowered = base.lower()
    for suffix, kind in _EXT_KINDS.items():
        if lowered.endswith(suffix):
            return kind
    return "other"


def _is_skipped(rel: str) -> bool:
    """残留临时文件与 macOS 垃圾：不得作为输入。"""
    path = rel.replace("::", "/")
    if path.endswith(TMP_SUFFIX):
        return True
    for part in path.split("/"):
        if part in ("__MACOSX", ".DS_Store"):
            return True
        if part.startswith("."):
            return True
    return False


def _top_prefix(names: List[str]) -> str:
    """取 zip 的唯一顶层目录前缀（归一化）；根级有文件时返回空串。"""
    heads = set()
    for name in names:
        if not name or name.endswith("/"):
            continue
        if "/" not in name:
            return ""
        heads.add(name.split("/", 1)[0])
        if len(heads) > 1:
            return ""
    return heads.pop() if heads else ""


def _normalize(name: str, prefix: str) -> str:
    if prefix and name.startswith(prefix + "/"):
        return name[len(prefix) + 1:]
    return name


def _zip_names(zip_path: pathlib.Path) -> List[str]:
    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            return [
                info.filename
                for info in archive.infolist()
                if not info.is_dir() and not _is_skipped(info.filename)
            ]
    except (OSError, zipfile.BadZipFile) as exc:
        raise SourcesError(f"zip 无法读取: {zip_path.name}: {exc}") from exc


def _detect_kind_from_names(names: List[str]) -> Tuple[str, List[str]]:
    """按归一化后的条目名判类型（zip 形态与目录形态共用一套判据）。"""
    prefix = _top_prefix(names)
    normalized = {_normalize(name, prefix) for name in names}
    has_meta = "pack.mcmeta" in normalized
    has_data = any(name.startswith("data/") for name in normalized)
    has_assets = any(name.startswith("assets/") for name in normalized)
    has_shaders = any(name.startswith("shaders/") for name in normalized)
    if has_meta and has_assets:
        return "resourcepack", [f"pack.mcmeta+assets（前缀 {prefix or '无'}）"]
    if has_meta and has_data:
        return "datapack", [f"pack.mcmeta+data（前缀 {prefix or '无'}）"]
    if has_shaders:
        return "shaderpack", [f"shaders（前缀 {prefix or '无'}）"]
    raise SourcesError("无法判定的包类型：既无 assets/ 与 data/，也无 shaders/")


def _kind_result(kind: str, evidence: List[str]) -> Dict[str, Any]:
    """判定结果的统一出口：`kind` 必须已登记在 `KINDS`。

    四个目录分支与 zip 分支都从这里返回，`KINDS` 因此不是注释性清单 —— 它是下游
    （`manifest.kind`、报告文案、`snapshot` 的资源类判定）真正依赖的契约。
    """
    if kind not in _KIND_SET:
        raise SourcesError(f"内部错误：判定结果 {kind!r} 未登记在 KINDS")
    return {"kind": kind, "evidence": evidence}


def detect_kind_detail(path: str | pathlib.Path) -> Dict[str, Any]:
    """返回 `{"kind": ..., "evidence": [...]}`；证据串供 `report.md` 的版本溯源输出。"""
    target = pathlib.Path(path)
    if not target.exists():
        raise SourcesError(f"输入路径不存在: {target.name}")
    if target.is_dir():
        if (target / "level.dat").is_file():
            return _kind_result("world", [f"level.dat（{target.name}）"])
        has_meta = (target / "pack.mcmeta").is_file()
        has_assets = (target / "assets").is_dir()
        has_data = (target / "data").is_dir()
        if has_meta and has_assets:
            note = " 同时存在 data/，以 assets/ 优先" if has_data else ""
            return _kind_result("resourcepack", [f"pack.mcmeta+assets/{note}"])
        if has_meta and has_data:
            return _kind_result("datapack", ["pack.mcmeta+data/"])
        if (target / "shaders").is_dir():
            return _kind_result("shaderpack", ["shaders/"])
        raise SourcesError(
            f"无法判定输入类型（需 level.dat / pack.mcmeta+data/ / pack.mcmeta+assets/ / shaders）: "
            f"{target.name}"
        )
    if zipfile.is_zipfile(target):
        kind, evidence = _detect_kind_from_names(_zip_names(target))
        return _kind_result(kind, evidence)
    raise SourcesError(f"输入既不是目录也不是 zip 归档: {target.name}")


def detect_kind(path: str | pathlib.Path) -> str:
    """按目录结构判定 `world` / `datapack` / `resourcepack` / `shaderpack`。"""
    return detect_kind_detail(path)["kind"]


def _walk(root: pathlib.Path, skip_dirs: Tuple[str, ...] = ()) -> List[pathlib.Path]:
    """按字典序递归列出文件；`skip_dirs` 为相对 `root` 的目录名（一级子目录）。"""
    results: List[pathlib.Path] = []
    for child in sorted(root.iterdir(), key=lambda item: item.name):
        name = child.name
        if name in skip_dirs or _is_skipped(name):
            continue
        if child.is_dir():
            results.extend(_walk(child))
        elif child.is_file():
            results.append(child)
    return results


def _file_source(path: pathlib.Path, rel: str) -> Source:
    return Source(
        rel=rel,
        abs_path=path,
        container=None,
        entry=None,
        file_kind=file_kind_of(path.name),
    )


def _accepts_in_pack(kind: str, normalized: str, name: str) -> bool:
    """数据包 / 资源包 / 光影包的纳入判据。"""
    if normalized == "pack.mcmeta" or name.rsplit("/", 1)[-1] == "pack.mcmeta":
        return True
    prefixes = _PACK_PREFIXES.get(kind, ())
    if not any(normalized.startswith(prefix) for prefix in prefixes):
        return False
    suffixes = _PACK_SUFFIXES.get(kind, ())
    return normalized.lower().endswith(suffixes)


def _pack_sources_from_zip(
    zip_path: pathlib.Path, zip_rel: str, kind: str | None = None
) -> List[Source]:
    """展开 zip 内的包文件；`kind=None` 时按内容判定（world 自带的 datapacks/*.zip）。"""
    names = _zip_names(zip_path)
    if kind is None:
        try:
            kind, _evidence = _detect_kind_from_names(names)
        except SourcesError:
            return []
    prefix = _top_prefix(names)
    sources: List[Source] = []
    for name in sorted(names):
        normalized = _normalize(name, prefix)
        if not _accepts_in_pack(kind, normalized, name):
            continue
        sources.append(
            Source(
                rel=f"{zip_rel}::{name}",
                abs_path=zip_path,
                container=zip_path,
                entry=name,
                file_kind=file_kind_of(name),
            )
        )
    return sources


def _pack_sources_from_dir(pack_dir: pathlib.Path, rel_prefix: str, kind: str) -> List[Source]:
    sources: List[Source] = []
    for path in _walk(pack_dir):
        inner = path.relative_to(pack_dir).as_posix()
        if _is_skipped(inner):
            continue
        if not _accepts_in_pack(kind, inner, inner):
            continue
        sources.append(_file_source(path, f"{rel_prefix}/{inner}" if rel_prefix else inner))
    return sources


def _world_sources(root: pathlib.Path) -> List[Source]:
    sources: List[Source] = []
    # `resourcepacks/` 由下面的整包分支统一展开：放进 `skip_dirs` 是为了**不重复**纳入
    # （通用遍历只认 level.dat / *.mca / *.nbt / data/*.dat，包内的同名文件不是世界数据，
    #  也要求 `resourcepacks/` 下的一级子项按整包处理、其它文件忽略）。
    for path in _walk(root, skip_dirs=("datapacks", "resourcepacks")):
        rel = path.relative_to(root).as_posix()
        if _is_skipped(rel):
            continue
        if rel == "resources.zip":
            continue  # 资源包容器，按整包展开
        suffix = path.suffix.lower()
        #  的 world 纳入清单：level.dat / region/*.mca / data/*.dat / *.nbt。
        # `.mca` 递归纳入（下界 / 末地 / 自定义维度的 region 目录同名，只认一级会漏图）；
        # `.dat` 限 `data/` 下（`players/*.dat` 等玩家数据不在扫描清单内）。
        if path.name == "level.dat" or suffix in (".mca", ".nbt"):
            sources.append(_file_source(path, rel))
        elif suffix == ".dat" and rel.startswith("data/"):
            sources.append(_file_source(path, rel))

    datapacks = root / "datapacks"
    if datapacks.is_dir():
        for child in sorted(datapacks.iterdir(), key=lambda item: item.name):
            if _is_skipped(child.name):
                continue
            if child.is_dir():
                try:
                    kind = detect_kind(child)
                except SourcesError:
                    continue  # 非包目录（如 README）不纳入
                sources.extend(
                    _pack_sources_from_dir(child, f"datapacks/{child.name}", kind)
                )
            elif child.is_file() and zipfile.is_zipfile(child):
                # 归档类型按其内容判定（`datapacks/` 下也可能放资源包 zip）
                sources.extend(_pack_sources_from_zip(child, f"datapacks/{child.name}"))

    resources_zip = root / "resources.zip"
    if resources_zip.is_file() and zipfile.is_zipfile(resources_zip):
        sources.extend(_pack_sources_from_zip(resources_zip, "resources.zip", kind="resourcepack"))

    # 世界自带资源包的**规范 id** 是 `resourcepacks/resources.zip`
    # （26.3 `net/minecraft/world/level/storage/LevelResource` 的 `ldc` 实证；根目录
    # `resources.zip` 只是旧版本形态）。漏掉这里 ⇒ 资源包里的 `lang/*.json` 一条都扫不到。
    # 一级子项按名字排序保证确定性：`*.zip` 与目录各按整包展开，其它文件忽略。
    pack_root = root / "resourcepacks"
    if pack_root.is_dir():
        for child in sorted(pack_root.iterdir(), key=lambda item: item.name):
            if _is_skipped(child.name):
                continue
            if child.is_dir():
                sources.extend(
                    _pack_sources_from_dir(
                        child, f"resourcepacks/{child.name}", "resourcepack"
                    )
                )
            elif child.is_file() and zipfile.is_zipfile(child):
                sources.extend(
                    _pack_sources_from_zip(
                        child, f"resourcepacks/{child.name}", kind="resourcepack"
                    )
                )
    return sources


def iter_sources(root: str | pathlib.Path) -> Iterator[Source]:
    """按 `rel` 字典序产出全部输入（扫描顺序口径）。"""
    target = pathlib.Path(root)
    detail = detect_kind_detail(target)
    kind = detail["kind"]

    if target.is_file():
        sources = _pack_sources_from_zip(target, target.name, kind=kind)
    elif kind == "world":
        sources = _world_sources(target)
    else:
        sources = _pack_sources_from_dir(target, "", kind)

    for source in sorted(sources, key=lambda item: item.rel):
        yield source
