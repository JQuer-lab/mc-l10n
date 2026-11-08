"""官方词库读取与版本归一化（规格 2.1 / 2.5 / A.8，只读）。

两条**互不相通**的数轴，各自单一实现（I7 / I8）：

* **游戏版本串** → `parse_version()`：只接 `1.x` 与 2026 年起的 `YY.D.H`
  （`26.1` → `(26, 1, 0)`），修补号缺失按 0；快照名 / 预发布 / 无法解析
  ⇒ `VersionError`，**不猜**。
* **包格式号** → `parse_pack_format()`：边界常量
  `PACK_FMT_1_21_5_RESOURCE = 55` / `PACK_FMT_1_21_5_DATA = 71`（`STANDARD`）。
  包格式号**绝不**进 `parse_version()`。

词库读取口径（2.5）：「`index.json` → 按版本取 `<ver>.json.gz` →
`gzip.decompress` → `json.loads` → 校验 `_meta.version` → 建索引」。
不转换格式、不重新生成；`_meta.version` 缺失或不符 ⇒ `SnapshotError`，
**不得静默降级为空词库**。

自测：`python scripts/snapshot.py`，全过打印 `PASS snapshot` 并以 0 退出。
"""

from __future__ import annotations

import gzip
import json
import pathlib
import re
import sys
import tempfile
from typing import Dict, Iterable, Mapping, Tuple

#: 1.21.5 分界的包格式号（`STANDARD`，附录 B）。
PACK_FMT_1_21_5_RESOURCE = 55
PACK_FMT_1_21_5_DATA = 71

BAND_PRE = "pre-1.21.5"
BAND_POST = "post-1.21.5"

#: `mc_band` 的文本分界版本（2.1：1.21.5 是文本组件写法分界，不随 26.0 改变）。
BAND_BOUNDARY = (1, 21, 5)

_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")

_RESOURCE_LIKE_KINDS = ("resourcepack", "shaderpack")


class VersionError(Exception):
    """版本串无法归一化。"""


class SnapshotError(Exception):
    """词库文件缺失、损坏或 `_meta` 不符。"""


class TierError(Exception):
    """没有可用词库档位。"""


def _default_data_dir() -> pathlib.Path:
    """skill 内部资源一律相对 `__file__` 定位（I12，禁止绝对路径）。"""
    return pathlib.Path(__file__).resolve().parent.parent / "data" / "snap"


def parse_version(text: str) -> Tuple[int, int, int]:
    """把游戏版本串归一化为 `(major, minor, patch)`。

    只接受 `1.x` 与 `YY.D.H` 两种命名；其余一律 `VersionError`。
    """
    if not isinstance(text, str):
        raise VersionError(f"版本串必须是字符串，收到 {type(text).__name__}")
    candidate = text.strip()
    matched = _VERSION_RE.fullmatch(candidate)
    if not matched:
        raise VersionError(f"无法解析的版本串: {text!r}（只接 `1.x` / `YY.D.H`）")
    parts = [matched.group(1), matched.group(2), matched.group(3)]
    for part in parts:
        if part is not None and len(part) > 1 and part.startswith("0"):
            raise VersionError(f"无法解析的版本串: {text!r}（分量有前导零）")
    major = int(parts[0])
    minor = int(parts[1])
    patch = int(parts[2]) if parts[2] is not None else 0
    if major == 1:
        return (1, minor, patch)
    if 10 <= major <= 99:
        # YY.D.H：两位年份 + 当年第几个 drop + 修补号
        return (major, minor, patch)
    raise VersionError(f"无法解析的版本串: {text!r}（既非 `1.x` 也非 `YY.D.H`）")


def parse_pack_format(major: int, minor: int | None, kind: str) -> str:
    """按包格式号判 `mc_band`；`kind` 决定用资源包边界还是数据包边界。"""
    if kind in _RESOURCE_LIKE_KINDS:
        boundary = (PACK_FMT_1_21_5_RESOURCE, 0)
    elif kind == "datapack":
        boundary = (PACK_FMT_1_21_5_DATA, 0)
    else:
        raise SnapshotError(f"未知包类型: {kind!r}（只支持 resourcepack / shaderpack / datapack）")
    value = (int(major), int(minor or 0))
    return BAND_PRE if value < boundary else BAND_POST


def _normalize(version: str | Tuple[int, int, int]) -> Tuple[int, int, int]:
    if isinstance(version, tuple):
        if len(version) == 2:
            return (int(version[0]), int(version[1]), 0)
        if len(version) == 3:
            return (int(version[0]), int(version[1]), int(version[2]))
        raise VersionError(f"版本元组必须是 2 或 3 元: {version!r}")
    return parse_version(version)


def compare_versions(
    left: str | Tuple[int, int, int], right: str | Tuple[int, int, int]
) -> int:
    """比较两个版本，返回 -1 / 0 / 1；`26.x` 整体排在 `1.21.x` 之后。"""
    left_value = _normalize(left)
    right_value = _normalize(right)
    if left_value < right_value:
        return -1
    if left_value > right_value:
        return 1
    return 0


def band_for(version_str: str) -> str:
    """`< 1.21.5` ⇒ `pre-1.21.5`；其余（含全部 26.x）⇒ `post-1.21.5`。"""
    value = parse_version(version_str)
    return BAND_PRE if value < BAND_BOUNDARY else BAND_POST


class Snapshot:
    """一个词库档位的只读视图。"""

    __slots__ = ("version", "meta", "_by_key", "path")

    def __init__(
        self,
        version: str,
        meta: Mapping[str, object],
        by_key: Mapping[str, Tuple[str, str | None]],
        path: pathlib.Path | None = None,
    ) -> None:
        self.version = version
        self.meta = dict(meta)
        self._by_key = dict(by_key)
        self.path = path

    def __len__(self) -> int:
        return len(self._by_key)

    def lookup(self, key: str) -> Tuple[str, str | None] | None:
        """按语言键取 `(en, zh)`；键不存在返回 None。"""
        return self._by_key.get(key)

    def is_vanilla(self, key: str, en: str, zh: str) -> bool:
        """**同键同值**才算原版（I13 / 8.5）：作者改过值的原版键不跳过。"""
        record = self._by_key.get(key)
        if record is None:
            return False
        vanilla_en, vanilla_zh = record
        if vanilla_zh is None:
            return False
        return en == vanilla_en and zh == vanilla_zh

    def is_vanilla_key(self, key: str, en: str) -> bool:
        """D30 原版闸门判据：该**英文值**与原版逐字节相同，且原版 `zh` 可用。

        比较本体**只走 `is_vanilla`**（I8：同键同值只有一个实现），本方法只补 D30 的
        两条边界 —— 走到这里说明「`en` 与原版一致」，还需排除原版 `zh` **为空**或
        **等于英文**的键：跳过它们，玩家看到的就是英文，直接违背交付目标。
        """
        record = self._by_key.get(key)
        if record is None:
            return False
        vanilla_en, vanilla_zh = record
        if vanilla_zh is None:
            return False
        if not self.is_vanilla(key, en, vanilla_zh):
            return False
        chinese = str(vanilla_zh)
        return bool(chinese.strip()) and chinese != str(vanilla_en)

    def __repr__(self) -> str:
        return f"Snapshot(version={self.version!r}, keys={len(self._by_key)})"


def _read_index(data_dir: pathlib.Path) -> dict:
    path = data_dir / "index.json"
    if not path.is_file():
        raise SnapshotError(f"缺少词库索引文件: {path.name}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SnapshotError(f"词库索引无法读取或解析: {path.name}: {exc}") from exc


def load(version: str | None = None, data_dir: str | pathlib.Path | None = None) -> Snapshot:
    """读取指定档位的官方词库；`version=None` 取索引的 `default`。"""
    base = pathlib.Path(data_dir) if data_dir is not None else _default_data_dir()
    index = _read_index(base)
    versions = index.get("versions")
    if not isinstance(versions, dict) or not versions:
        raise SnapshotError("词库索引缺少 versions 表")
    target = version if version is not None else index.get("default")
    if not isinstance(target, str) or not target:
        raise SnapshotError("词库索引缺少 default 档位，且未显式指定版本")
    if target not in versions:
        raise SnapshotError(f"词库索引中没有档位 {target!r}，可选: {sorted(versions)}")

    path = base / f"{target}.json.gz"
    if not path.is_file():
        raise SnapshotError(f"缺少词库文件: {path.name}")
    try:
        payload = gzip.decompress(path.read_bytes())
    except (OSError, EOFError) as exc:
        raise SnapshotError(f"词库文件无法解压: {path.name}: {exc}") from exc
    try:
        document = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SnapshotError(f"词库文件无法解析: {path.name}: {exc}") from exc

    meta = document.get("_meta")
    if not isinstance(meta, dict) or "version" not in meta:
        raise SnapshotError(f"词库文件缺少 _meta.version（不得降级为空词库）: {path.name}")
    if meta["version"] != target:
        raise SnapshotError(
            f"词库档位不符: 文件 _meta.version={meta['version']!r}，期望 {target!r}"
        )

    pairs = document.get("k")
    if not isinstance(pairs, dict):
        raise SnapshotError(f"词库文件缺少 k（键对齐表）: {path.name}")

    by_key: Dict[str, Tuple[str, str | None]] = {}
    for key, record in pairs.items():
        if not isinstance(record, dict):
            raise SnapshotError(f"词库记录形态非法: 键 {key!r}")
        english = record.get("en")
        if not isinstance(english, str):
            raise SnapshotError(f"词库记录缺少 en: 键 {key!r}")
        chinese = record.get("zh")
        if chinese is not None and not isinstance(chinese, str):
            raise SnapshotError(f"词库记录的 zh 类型非法: 键 {key!r}")
        by_key[key] = (english, chinese)
    return Snapshot(version=target, meta=meta, by_key=by_key, path=path)


def pick_tier(
    version_tuple: str | Tuple[int, int, int], available: Mapping[str, object] | Iterable[str]
) -> str:
    """按 A.8 取档：精确档优先，否则取**不高于**目标版本的最近档，否则 `TierError`。"""
    target = _normalize(version_tuple)
    names = list(available.keys()) if isinstance(available, Mapping) else list(available)
    candidates: list[Tuple[Tuple[int, int, int], str]] = []
    for name in names:
        try:
            candidates.append((parse_version(name), name))
        except VersionError:
            continue
    if not candidates:
        raise TierError(f"没有可用词库档位（候选: {sorted(map(str, names))}）")
    for value, name in candidates:
        if value == target:
            return name
    lower = [item for item in candidates if item[0] < target]
    if not lower:
        raise TierError(
            f"目标版本 {target} 低于全部词库档位 {sorted(value for value, _ in candidates)}，"
            "须显式 --mcver 或补数据"
        )
    lower.sort()
    return lower[-1][1]


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------

_CASES: list = []


def _case(fn):
    _CASES.append(fn)
    return fn


@_case
def case_parse_version() -> None:
    assert parse_version("1.21.11") == (1, 21, 11), "1.21.11 应为 (1, 21, 11)"
    assert parse_version("26.3") == (26, 3, 0), "26.3 应为 (26, 3, 0)"
    assert parse_version("26.1.1") == (26, 1, 1), "26.1.1 应为 (26, 1, 1)"
    assert parse_version("1.21.5") == (1, 21, 5), "1.21.5 应为 (1, 21, 5)"
    for bad in ("24w14a", "26.3-pre1", "1.21.5-rc1", "snapshot", "1", "", "01.21"):
        try:
            parse_version(bad)
        except VersionError:
            continue
        raise AssertionError(f"{bad!r} 必须抛 VersionError")


@_case
def case_compare_versions_order() -> None:
    assert compare_versions("1.21.11", "26.1") == -1, "1.21.11 < 26.1"
    assert compare_versions("26.1", "26.1.1") == -1, "26.1 < 26.1.1"
    assert compare_versions("26.1.1", "26.2") == -1, "26.1.1 < 26.2"
    assert compare_versions("26.2", "26.3") == -1, "26.2 < 26.3"
    assert compare_versions("26.3", "26.3") == 0, "相同版本应相等"
    assert compare_versions("26.3", "1.21.11") == 1, "26.3 > 1.21.11"


@_case
def case_parse_pack_format() -> None:
    assert parse_pack_format(55, 0, "resourcepack") == BAND_POST, "资源包格式 55 应判 post"
    assert parse_pack_format(54, 0, "resourcepack") == BAND_PRE, "资源包格式 54 应判 pre"
    assert parse_pack_format(71, 0, "datapack") == BAND_POST, "数据包格式 71 应判 post"
    assert parse_pack_format(70, 0, "datapack") == BAND_PRE, "数据包格式 70 应判 pre"
    assert parse_pack_format(97, 1, "shaderpack") == BAND_POST, "26.3 的 97.1 应判 post"
    assert parse_pack_format(15, None, "datapack") == BAND_PRE, "1.20 的 15 应判 pre"
    try:
        parse_pack_format(55, 0, "world")
    except SnapshotError:
        pass
    else:
        raise AssertionError("未知包类型必须抛 SnapshotError")


@_case
def case_band_for() -> None:
    assert band_for("1.20.4") == BAND_PRE, "1.20.4 应判 pre"
    assert band_for("1.21.5") == BAND_POST, "1.21.5 是分界点，应判 post"
    assert band_for("1.21.11") == BAND_POST, "1.21.11 应判 post"
    assert band_for("26.1") == BAND_POST, "26.1 应判 post"


@_case
def case_real_snapshot_loads() -> None:
    base = _default_data_dir()
    index = _read_index(base)
    versions = index["versions"]
    assert sorted(versions) == ["1.21.11", "26.3"], f"索引档位应有两档，实际 {sorted(versions)}"
    for name in versions:
        snapshot = load(name)
        assert snapshot.version == name, f"{name} 档位加载后 version 不符"
        assert snapshot.meta["version"] == name, f"{name} 档位 _meta.version 不符"

    old = load("1.21.11")
    assert old.meta["en_keys"] == 7767, f"1.21.11 的 en_keys 应为 7767，实际 {old.meta['en_keys']}"
    assert old.meta["zh_only"] == 797, f"1.21.11 的 zh_only 应为 797，实际 {old.meta['zh_only']}"
    assert versions["1.21.11"]["en_keys"] == 7767, "index.json 的 en_keys 与 _meta 必须一致"
    assert len(old) == old.meta["pairs"], "pairs 数应等于键对齐表长度"

    new = load("26.3")
    assert new.meta["en_keys"] == 8559, f"26.3 的 en_keys 应为 8559，实际 {new.meta['en_keys']}"


@_case
def case_lookup_and_is_vanilla() -> None:
    snapshot = load("1.21.11")
    key = "accessibility.onboarding.accessibility.button"
    record = snapshot.lookup(key)
    assert record is not None, "已知键必须能查到"
    english, chinese = record
    assert english == "Accessibility Settings...", f"en 取值错误: {english!r}"
    assert chinese == "辅助功能设置…", f"zh 取值错误: {chinese!r}"
    assert snapshot.is_vanilla(key, english, chinese) is True, "同键同值应判为原版"
    assert snapshot.is_vanilla(key, english, chinese + "改") is False, "同键不同值不得判为原版"
    assert snapshot.is_vanilla(key, "改", chinese) is False, "英文改过也不得判为原版"
    assert snapshot.lookup("no.such.key") is None, "不存在的键应返回 None"
    assert snapshot.is_vanilla("no.such.key", "a", "b") is False, "未知键不得判为原版"


@_case
def case_is_vanilla_key_boundaries() -> None:
    """D30 三条边界：作者改过值不跳；原版 `zh` 为空 / 等于英文不跳；`.properties` 不看这里。"""
    live = load("1.21.11")
    key = "block.minecraft.stone"
    record = live.lookup(key)
    assert record is not None, f"{key} 必须在词库内"
    english, chinese = record
    assert live.is_vanilla_key(key, english) is True, "同键同值且原版 zh 可用 ⇒ 该跳过"
    assert live.is_vanilla_key(key, english + "s") is False, "作者改过值 ⇒ 必须照常翻"
    assert live.is_vanilla_key("no.such.key", english) is False, "词库没有该键 ⇒ 不跳过"

    empty = Snapshot("t", {}, {key: (english, "")})
    assert empty.is_vanilla_key(key, english) is False, "原版 zh 为空 ⇒ 不得跳过（会显示英文）"
    blank = Snapshot("t", {}, {key: (english, "   ")})
    assert blank.is_vanilla_key(key, english) is False, "原版 zh 纯空白 ⇒ 不得跳过"
    same = Snapshot("t", {}, {key: (english, english)})
    assert same.is_vanilla_key(key, english) is False, "原版 zh 等于英文 ⇒ 不得跳过"
    missing = Snapshot("t", {}, {key: (english, None)})
    assert missing.is_vanilla_key(key, english) is False, "原版 zh 缺失 ⇒ 不得跳过"


@_case
def case_meta_mismatch_raises() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        base = pathlib.Path(tmpdir)
        (base / "index.json").write_text(
            json.dumps({"default": "9.9.9", "versions": {"9.9.9": {}}}), encoding="utf-8"
        )
        # 缺少 _meta
        (base / "9.9.9.json.gz").write_bytes(gzip.compress(b'{"k": {}}'))
        try:
            load("9.9.9", base)
        except SnapshotError:
            pass
        else:
            raise AssertionError("缺少 _meta.version 必须抛 SnapshotError")
        # _meta 档位不符
        (base / "9.9.9.json.gz").write_bytes(
            gzip.compress(json.dumps({"_meta": {"version": "1.0"}, "k": {}}).encode("utf-8"))
        )
        try:
            load("9.9.9", base)
        except SnapshotError:
            pass
        else:
            raise AssertionError("_meta.version 不符必须抛 SnapshotError")
        try:
            load("8.8.8", base)
        except SnapshotError:
            pass
        else:
            raise AssertionError("索引中没有的档位必须抛 SnapshotError")


@_case
def case_pick_tier() -> None:
    available = {"1.21.11": {}, "26.3": {}}
    assert pick_tier((1, 21, 11), available) == "1.21.11", "精确档优先"
    assert pick_tier((26, 3, 0), available) == "26.3", "精确档优先"
    assert pick_tier((26, 1, 0), available) == "1.21.11", "无精确档取不高于目标的最近档"
    assert pick_tier((26, 2, 5), available) == "1.21.11", "26.2.5 低于 26.3，应降到 1.21.11"
    assert pick_tier("1.21.11", available) == "1.21.11", "版本串也应可入参"
    try:
        pick_tier((1, 20, 4), available)
    except TierError:
        pass
    else:
        raise AssertionError("低于全部档位必须抛 TierError")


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
    print("PASS snapshot")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
