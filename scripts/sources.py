"""唯一的「去哪找文件」迭代器（规格 2.1 / 3.4 / 8.5 / 8.6）。

所有阶段都从这里拿文件，**不得**在其它模块重复实现目录遍历（3.4 / I8）。

* `detect_kind()` 按 2.1 的目录结构判定四类输入；判不出抛 `SourcesError`
  （**不猜**）。`pack.mcmeta` 同时存在 `data/` 与 `assets/` 时按 `assets/` 优先
  判 `resourcepack`；证据串由 `detect_kind_detail()` 返回，供 `report.md` 用。
* `Source` 是唯一的文件句柄形状：目录文件与 zip 内条目同形，
  zip 内条目的 `rel` 为 `<归档相对路径>::<条目路径>`。
* `iter_sources()` 的顺序即 6.1 的扫描顺序：按 `rel` **字典序**逐个产出
  （zip 内条目按归档内路径字典序，随 `::` 前缀一起参与字典序）。
* 跳过 8.6 #5 的残留临时文件 `*.mcl10n.tmp`、`__MACOSX/`、`.DS_Store`、
  隐藏文件 / 隐藏目录；这些既不是输入，也不得当成备份。
* 8.5 的 zip 顶层前缀归一化只用于**白名单匹配**：`mypack/assets/...` 先剥掉
  唯一顶层前缀再比对，`rel` 仍保留原始条目名，写回侧据此定位。

自测：`python scripts/sources.py`，全过打印 `PASS sources` 并以 0 退出。
"""

from __future__ import annotations

import io
import pathlib
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Tuple

#: 2.1 的四类输入。
KINDS: tuple = ("world", "datapack", "resourcepack", "shaderpack")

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

#: 8.6 #5：落盘中间态临时文件的后缀，绝不可被当成输入。
TMP_SUFFIX = ".mcl10n.tmp"

_EXT_KINDS = {
    ".mca": "mca",
    ".nbt": "nbt",
    ".dat": "dat",
    ".mcfunction": "mcfunction",
    ".json": "json",
    ".lang": "lang",
    ".properties": "lang",
}

#: 数据包 / 资源包内部纳入的文件扩展名（2.1 的「纳入」清单）。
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
    """统一输入句柄：目录文件与 zip 内条目同形（3.4）。"""

    #: 相对 `root` 的路径；zip 内条目为 `<归档相对路径>::<条目路径>`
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
        """是否为 zip 内条目（8.1 整包重打包路径）。"""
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

    def open_binary(self):
        """返回二进制流；zip 内条目返回随流关闭的包装（不整条读入内存）。"""
        if self.container is not None and self.entry is not None:
            try:
                archive = zipfile.ZipFile(self.container, "r")
                handle = archive.open(self.entry, "r")
            except (OSError, KeyError, zipfile.BadZipFile) as exc:
                raise SourcesError(f"zip 条目无法打开: {self.rel}: {exc}") from exc
            return _ZipMemberStream(handle, archive)
        try:
            return self.abs_path.open("rb")
        except OSError as exc:
            raise SourcesError(f"文件无法打开: {self.rel}: {exc}") from exc

    def __repr__(self) -> str:
        return f"Source(rel={self.rel!r}, file_kind={self.file_kind!r})"


class _ZipMemberStream:
    """把 zip 条目流与其归档的关闭绑在一起，避免句柄泄漏。"""

    __slots__ = ("_handle", "_archive")

    def __init__(self, handle: io.BufferedIOBase, archive: zipfile.ZipFile) -> None:
        self._handle = handle
        self._archive = archive

    def read(self, size: int = -1) -> bytes:
        return self._handle.read(size)

    def readline(self) -> bytes:
        return self._handle.readline()

    def __enter__(self) -> "_ZipMemberStream":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        try:
            self._handle.close()
        finally:
            self._archive.close()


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
    """8.6 #5 与 macOS 垃圾：不得作为输入。"""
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
    """取 zip 的唯一顶层目录前缀（8.5 归一化）；根级有文件时返回空串。"""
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
        return "resourcepack", [f"pack.mcmeta+assets/（前缀 {prefix or '无'}）"]
    if has_meta and has_data:
        return "datapack", [f"pack.mcmeta+data/（前缀 {prefix or '无'}）"]
    if has_shaders:
        return "shaderpack", [f"shaders/（前缀 {prefix or '无'}）"]
    raise SourcesError("无法判定的包类型：既无 assets/ 与 data/，也无 shaders/")


def detect_kind_detail(path: str | pathlib.Path) -> Dict[str, Any]:
    """返回 `{"kind": ..., "evidence": [...]}`；证据串供 `report.md` 的版本溯源输出。"""
    target = pathlib.Path(path)
    if not target.exists():
        raise SourcesError(f"输入路径不存在: {target.name}")
    if target.is_dir():
        if (target / "level.dat").is_file():
            return {"kind": "world", "evidence": [f"level.dat（{target.name}）"]}
        has_meta = (target / "pack.mcmeta").is_file()
        has_assets = (target / "assets").is_dir()
        has_data = (target / "data").is_dir()
        if has_meta and has_assets:
            note = " 同时存在 data/，按 2.1 以 assets/ 优先" if has_data else ""
            return {"kind": "resourcepack", "evidence": [f"pack.mcmeta+assets/{note}"]}
        if has_meta and has_data:
            return {"kind": "datapack", "evidence": ["pack.mcmeta+data/"]}
        if (target / "shaders").is_dir():
            return {"kind": "shaderpack", "evidence": ["shaders/"]}
        raise SourcesError(
            f"无法判定输入类型（需 level.dat / pack.mcmeta+data/ / pack.mcmeta+assets/ / shaders/）: "
            f"{target.name}"
        )
    if zipfile.is_zipfile(target):
        kind, evidence = _detect_kind_from_names(_zip_names(target))
        return {"kind": kind, "evidence": evidence}
    raise SourcesError(f"输入既不是目录也不是 zip 归档: {target.name}")


def detect_kind(path: str | pathlib.Path) -> str:
    """按 2.1 判定 `world` / `datapack` / `resourcepack` / `shaderpack`。"""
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
    """数据包 / 资源包 / 光影包的纳入判据（2.1）。"""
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
    # 2.1 也要求 `resourcepacks/` 下的一级子项按整包处理、其它文件忽略）。
    for path in _walk(root, skip_dirs=("datapacks", "resourcepacks")):
        rel = path.relative_to(root).as_posix()
        if _is_skipped(rel):
            continue
        if rel == "resources.zip":
            continue  # 资源包容器，按整包展开
        suffix = path.suffix.lower()
        # 2.1 的 world 纳入清单：level.dat / region/*.mca / data/*.dat / *.nbt。
        # `.mca` 递归纳入（下界 / 末地 / 自定义维度的 region 目录同名，只认一级会漏图）；
        # `.dat` 限 `data/` 下（`players/*.dat` 等玩家数据不在 2.1 清单内）。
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
    """按 `rel` 字典序产出全部输入（6.1 的扫描顺序口径）。"""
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


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------

_CASES: List = []


def _case(fn):
    _CASES.append(fn)
    return fn


def _write(path: pathlib.Path, data: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _make_world_tree(base: pathlib.Path) -> pathlib.Path:
    root = base / "world"
    root.mkdir(parents=True, exist_ok=True)
    _write(root / "level.dat", b"level")
    _write(root / "region" / "r.0.0.mca", b"a")
    _write(root / "region" / "r.0.1.mca", b"b")
    _write(root / "data" / "map_1.dat", b"dat")
    _write(root / "generated" / "s" / "hut.nbt", b"nbt")
    _write(root / "datapacks" / "demo" / "pack.mcmeta", b'{"pack":{}}')
    _write(root / "datapacks" / "demo" / "data" / "demo" / "function" / "main.mcfunction", b"say hi")
    _write(root / "datapacks" / "demo" / "data" / "demo" / "x.txt", b"ignored")
    return root


def _make_zip(path: pathlib.Path, entries: Dict[str, bytes]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name in sorted(entries):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, entries[name])
    return path


@_case
def case_detect_kind_four_kinds() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        base = pathlib.Path(tmpdir)
        world = _make_world_tree(base)
        assert detect_kind(world) == "world", "含 level.dat 应判 world"
        assert detect_kind_detail(world)["evidence"], "必须给出证据串"

        datapack = base / "dp"
        _write(datapack / "pack.mcmeta", b"{}")
        _write(datapack / "data" / "x" / "function" / "a.mcfunction", b"say a")
        assert detect_kind(datapack) == "datapack", "含 pack.mcmeta + data/ 应判 datapack"

        both = base / "both"
        _write(both / "pack.mcmeta", b"{}")
        (both / "data").mkdir(parents=True)
        (both / "assets").mkdir(parents=True)
        assert detect_kind(both) == "resourcepack", "data/ 与 assets/ 并存时 assets/ 优先"
        assert "assets" in "".join(detect_kind_detail(both)["evidence"]), "证据应指向 assets/"

        shader = base / "sp"
        _write(shader / "shaders" / "lang" / "en_us.lang", b"a=b")
        assert detect_kind(shader) == "shaderpack", "含 shaders/ 应判 shaderpack"

        try:
            detect_kind(base / "nothing")
        except SourcesError:
            pass
        else:
            raise AssertionError("判不出类型必须抛 SourcesError")
        (base / "empty").mkdir()
        try:
            detect_kind(base / "empty")
        except SourcesError:
            pass
        else:
            raise AssertionError("空目录必须抛 SourcesError")


@_case
def case_world_order_and_determinism() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        root = _make_world_tree(pathlib.Path(tmpdir))
        first = [source.rel for source in iter_sources(root)]
        second = [source.rel for source in iter_sources(root)]
        assert first == second, "两次迭代顺序必须完全一致"
        assert first == sorted(first), f"必须按 rel 字典序产出: {first}"
        assert first[0] == "datapacks/demo/data/demo/function/main.mcfunction" or (
            first[0] == "data/map_1.dat"
        ), f"排序口径错误: {first[:3]}"
        assert "level.dat" in first, "world 必须纳入 level.dat"
        assert "region/r.0.0.mca" in first and "region/r.0.1.mca" in first, "必须纳入 region/*.mca"
        assert "generated/s/hut.nbt" in first, "必须纳入 *.nbt 结构文件"
        assert "data/map_1.dat" in first, "必须纳入 data/*.dat"
        assert "datapacks/demo/pack.mcmeta" in first, "world 自带数据包必须展开"
        assert not any(rel.endswith(".txt") for rel in first), "包内非纳入扩展名不得进产出"
        kind_map = {source.rel: source.file_kind for source in iter_sources(root)}
        assert kind_map["level.dat"] == "level_dat", "level.dat 需单独识别"
        assert kind_map["region/r.0.0.mca"] == "mca", "mca 扩展名映射错误"


@_case
def case_tmp_and_junk_skipped() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        root = _make_world_tree(pathlib.Path(tmpdir))
        _write(root / "region" / "r.0.0.mca.mcl10n.tmp", b"leftover")
        _write(root / "__MACOSX" / "junk.json", b"{}")
        _write(root / ".DS_Store", b"x")
        _write(root / ".hidden" / "a.json", b"{}")
        rels = [source.rel for source in iter_sources(root)]
        assert not any(rel.endswith(".mcl10n.tmp") for rel in rels), (
            "残留临时文件不得被当成输入（8.6 #5）"
        )
        assert not any("__MACOSX" in rel for rel in rels), "__MACOSX 必须跳过"
        assert ".DS_Store" not in rels, ".DS_Store 必须跳过"
        assert not any(rel.startswith(".hidden") for rel in rels), "隐藏目录必须跳过"


@_case
def case_world_resourcepacks_zip_included() -> None:
    """26.3 的规范形态：世界自带资源包在 `resourcepacks/resources.zip`（`LevelResource`）。

    真图 `Against Iskerside [26.3]` 的语言文件就在这里，此前一条都扫不到。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        base = pathlib.Path(tmpdir)
        root = _make_world_tree(base)
        _make_zip(
            root / "resourcepacks" / "resources.zip",
            {
                "assets/minecraft/lang/en_us.json": b'{"a":"b"}',
                "assets/minecraft/textures/x.png": b"\x89PNG",
                "pack.mcmeta": b"{}",
            },
        )
        rels = [source.rel for source in iter_sources(root)]
        target = "resourcepacks/resources.zip::assets/minecraft/lang/en_us.json"
        assert target in rels, f"世界资源包的语言文件必须纳入，实际 rel: {rels}"
        assert "resourcepacks/resources.zip::pack.mcmeta" in rels, "pack.mcmeta 必须纳入"
        # `.png` 不在 `_PACK_SUFFIXES["resourcepack"]`（`.json` / `.lang` / `.properties`）内，
        # 与根 `resources.zip` 同一判据 ⇒ 不得进产出。
        # **注意**：`assets/**/*.json` 是**全收**的（含 `models/`），这是 `_PACK_SUFFIXES`
        # 的既有口径，两种 resources.zip 形态一致；本条不改它。
        assert not any(rel.endswith(".png") for rel in rels), (
            f"非纳入扩展名不得进产出: {[rel for rel in rels if rel.endswith('.png')]}"
        )
        member = next(source for source in iter_sources(root) if source.rel == target)
        assert member.is_zip_member, "zip 内条目 is_zip_member 必须为 True"
        assert member.file_kind == "json", f"语言文件应映射 json: {member.file_kind}"
        assert member.read_bytes() == b'{"a":"b"}', "必须能读到资源包内的正确字节"
        assert rels == sorted(rels), f"仍须按 rel 字典序产出: {rels}"


@_case
def case_world_resourcepacks_dir_included() -> None:
    """世界内资源包也可能是**目录**形态：`resourcepacks/<名>/assets/...`。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        base = pathlib.Path(tmpdir)
        root = _make_world_tree(base)
        _write(
            root / "resourcepacks" / "MyPack" / "assets" / "minecraft" / "lang" / "en_us.json",
            b'{"a":"b"}',
        )
        _write(root / "resourcepacks" / "MyPack" / "pack.mcmeta", b"{}")
        _write(root / "resourcepacks" / "lost.txt", b"not a pack")
        rels = [source.rel for source in iter_sources(root)]
        target = "resourcepacks/MyPack/assets/minecraft/lang/en_us.json"
        assert target in rels, f"目录形态资源包必须纳入，实际 rel: {rels}"
        assert "resourcepacks/MyPack/pack.mcmeta" in rels, "pack.mcmeta 必须纳入"
        assert not any(rel == "resourcepacks/lost.txt" for rel in rels), (
            "`resourcepacks/` 下的一级普通文件不是包，必须忽略"
        )
        assert rels == sorted(rels), f"仍须按 rel 字典序产出: {rels}"


@_case
def case_world_root_resources_zip_still_included() -> None:
    """旧版本形态（根 `resources.zip`）不得因新分支而丢；两种形态并存时都要在。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        base = pathlib.Path(tmpdir)
        root = _make_world_tree(base)
        _make_zip(
            root / "resources.zip",
            {"assets/minecraft/lang/en_us.json": b'{"old":1}', "pack.mcmeta": b"{}"},
        )
        _make_zip(
            root / "resourcepacks" / "resources.zip",
            {"assets/minecraft/lang/en_us.json": b'{"new":2}', "pack.mcmeta": b"{}"},
        )
        rels = [source.rel for source in iter_sources(root)]
        assert "resources.zip::assets/minecraft/lang/en_us.json" in rels, (
            f"根 resources.zip 必须保留（旧版本兼容），实际 rel: {rels}"
        )
        assert "resourcepacks/resources.zip::assets/minecraft/lang/en_us.json" in rels, (
            f"resourcepacks/resources.zip 必须纳入，实际 rel: {rels}"
        )
        # 没有 `resourcepacks/` 的世界：行为与改动前完全一致
        plain = _make_world_tree(base / "plain")
        plain_rels = [source.rel for source in iter_sources(plain)]
        assert not any(rel.startswith("resourcepacks/") for rel in plain_rels), (
            f"无 resourcepacks/ 时不得凭空多出条目: {plain_rels}"
        )
        assert "level.dat" in plain_rels and "region/r.0.0.mca" in plain_rels, (
            "既有 world 纳入清单不得回退"
        )


@_case
def case_zip_member_rel_and_bytes() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        base = pathlib.Path(tmpdir)
        root = _make_world_tree(base)
        payload = b'{"language.name":"English"}'
        _make_zip(
            root / "resources.zip",
            {
                "assets/minecraft/lang/en_us.json": payload,
                "assets/minecraft/textures/x.png": b"\x89PNG",
                "pack.mcmeta": b"{}",
            },
        )
        rels = [source.rel for source in iter_sources(root)]
        target = "resources.zip::assets/minecraft/lang/en_us.json"
        assert target in rels, f"zip 内条目 rel 必须是 <归档>::<条目>，实际 {rels}"
        member = next(source for source in iter_sources(root) if source.rel == target)
        assert member.is_zip_member, "zip 内条目 is_zip_member 必须为 True"
        assert member.container == (root / "resources.zip").resolve() or (
            member.container == root / "resources.zip"
        ), "container 必须是归档路径"
        assert member.read_bytes() == payload, "zip 内条目必须能读到正确字节"
        with member.open_binary() as handle:
            assert handle.read() == payload, "open_binary 必须读到正确字节"
        local = next(source for source in iter_sources(root) if source.rel == "level.dat")
        assert not local.is_zip_member, "普通文件 is_zip_member 必须为 False"
        assert local.read_bytes() == b"level", "普通文件必须能读到正确字节"
        with local.open_binary() as handle:
            assert handle.read() == b"level", "普通文件 open_binary 必须正确"


@_case
def case_resourcepack_zip_root_with_prefix() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        base = pathlib.Path(tmpdir)
        pack = base / "MyPack.zip"
        _make_zip(
            pack,
            {
                "mypack/pack.mcmeta": b"{}",
                "mypack/assets/minecraft/lang/en_us.json": b'{"a":"b"}',
                "mypack/assets/minecraft/lang/en_US.lang": b"a=b",
                "mypack/assets/minecraft/sounds.json": b"{}",
                "mypack/README.txt": b"ignored",
            },
        )
        assert detect_kind(pack) == "resourcepack", "带顶层前缀的 zip 也必须判出 resourcepack"
        rels = [source.rel for source in iter_sources(pack)]
        assert rels == sorted(rels), "zip 根也要按字典序"
        assert any(rel.endswith("mypack/pack.mcmeta") for rel in rels), "pack.mcmeta 必须纳入"
        assert any(rel.endswith("en_us.json") for rel in rels), "语言文件必须纳入（8.5 归一化）"
        assert any(rel.endswith("en_US.lang") for rel in rels), "语言别名不得漏（8.5 G4）"
        assert not any(rel.endswith(".txt") for rel in rels), "非白名单扩展名不得纳入"


@_case
def case_datapack_and_shaderpack_scope() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        base = pathlib.Path(tmpdir)
        datapack = base / "dp"
        _write(datapack / "pack.mcmeta", b"{}")
        _write(datapack / "data" / "x" / "function" / "a.mcfunction", b"say a")
        _write(datapack / "data" / "x" / "advancement" / "a.json", b"{}")
        _write(datapack / "logo.png", b"x")
        rels = [source.rel for source in iter_sources(datapack)]
        assert rels == [
            "data/x/advancement/a.json",
            "data/x/function/a.mcfunction",
            "pack.mcmeta",
        ], f"datapack 纳入范围错误: {rels}"

        shader = base / "sp"
        _write(shader / "shaders" / "lang" / "en_us.lang", b"a=b")
        _write(shader / "shaders" / "lib" / "common.glsl", b"// code")
        shader_rels = [source.rel for source in iter_sources(shader)]
        assert shader_rels == ["shaders/lang/en_us.lang"], (
            f"光影包只处理 shaders/lang，实际 {shader_rels}"
        )


@_case
def case_file_kind_mapping() -> None:
    cases = {
        "level.dat": "level_dat",
        "r.0.0.mca": "mca",
        "hut.nbt": "nbt",
        "map_1.dat": "dat",
        "main.mcfunction": "mcfunction",
        "en_us.json": "json",
        "en_us.lang": "lang",
        "en_us.properties": "lang",
        "pack.mcmeta": "mcmeta",
        "logo.png": "other",
        "a/assets/en_us.json": "json",
    }
    for name, expected in cases.items():
        assert file_kind_of(name) == expected, f"{name} 应映射为 {expected}，实际 {file_kind_of(name)}"
    assert set(FILE_KINDS) >= set(cases.values()), "映射结果必须落在 FILE_KINDS 内"
    assert detected_all_in_enum(), "所有映射值必须在封闭枚举内"


def detected_all_in_enum() -> bool:
    probes = ["level.dat", "a.mca", "a.nbt", "a.dat", "a.mcfunction", "a.json",
              "a.lang", "a.properties", "pack.mcmeta", "a.png"]
    return all(file_kind_of(name) in FILE_KINDS for name in probes)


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
    print("PASS sources")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
