"""`.mca` 区域文件读写（规格 8.3，证据等级 `STANDARD`）。

格式要点：

* 8 KiB header：前 1024 格为 4 字节 offset 表（3 字节扇区号 + 1 字节扇区数），
  后 1024 格为 4 字节 timestamp 表；扇区 4 KiB。
* 每个 chunk 的 payload 前 4 字节为长度（含类型字节），第 5 字节为压缩类型。

实现要点（与 8.3 逐条对应）：

* **整文件重建**：`rebuild()` 产出重排后的完整 `.mca` 字节，调用方按 8.6 整体替换；
  本模块**不**实现 `write_atomic`（属 M2 事务，8.6）。
* 未改 chunk **保留原始压缩字节**（连压缩类型字节一起），改后 chunk 统一写
  zlib 级别 `6` + 类型字节 `2`（D15）。
* **timestamp 表原样保留**：header 第 4096–8191 字节逐字节沿用原值（8.3 MUST）。
* 单 chunk 压缩后**不得超过 255 扇区**；超限抛 `OversizedChunk(index, sectors)`，
  由调用方按 chunk 整体拒收，本模块只抛异常、不做状态处置。
* 压缩类型 `4`（LZ4）/ `127`（custom）**不解压、不重压**，`nbt_bytes = None`
  且 `compression` 保留原值；`.mcc` 外部块与截断头只做读侧容错，不得崩溃。

自测：`python scripts/region.py`，全过打印 `PASS region` 并以 0 退出。
"""

from __future__ import annotations

import gzip
import math
import pathlib
import random
import sys
import tempfile
import zlib
from typing import Dict, List, Sequence, Tuple

import nbt

SECTOR_BYTES = 4096
HEADER_BYTES = 8192
ENTRIES = 1024
#: sector count 只有 1 字节，压缩后单 chunk 不得超过 255 扇区（8.3 MUST）。
MAX_SECTORS = 255
#: 改后 chunk 的压缩参数写死（D15 / 8.2）。
ZLIB_LEVEL = 6

COMPRESSION_GZIP = 1
COMPRESSION_ZLIB = 2
COMPRESSION_NONE = 3
COMPRESSION_LZ4 = 4
COMPRESSION_CUSTOM = 127

#: 可读可改写的压缩类型；`4` / `127` 只原样保留（8.2 读侧 MUST）。
SUPPORTED_COMPRESSION = (COMPRESSION_GZIP, COMPRESSION_ZLIB, COMPRESSION_NONE)

#: 长度字段不可信时可以「整段重试」的类型：这两种都自带校验和，重试不会误收脏数据。
#: 类型 3（无压缩）没有校验，不做重试，避免把补零读进正文。
_SALVAGEABLE = (COMPRESSION_GZIP, COMPRESSION_ZLIB)

CHUNKS_PER_AXIS = 32


class RegionError(Exception):
    """区域文件结构错误或调用参数错误。"""


class OversizedChunk(RegionError):
    """压缩后单 chunk 超过 255 扇区（8.3）。"""

    def __init__(self, index: int, sectors: int) -> None:
        self.index = int(index)
        self.sectors = int(sectors)
        super().__init__(
            f"chunk 索引 {self.index} 压缩后 {self.sectors} 扇区，超过上限 {MAX_SECTORS}"
        )


class Chunk:
    """一个非空区块的读侧表示。"""

    __slots__ = ("index", "x", "z", "compression", "raw_payload", "nbt_bytes", "offset", "sectors")

    def __init__(
        self,
        index: int,
        x: int,
        z: int,
        compression: int | None,
        raw_payload: bytes,
        nbt_bytes: bytes | None,
        offset: int,
        sectors: int,
    ) -> None:
        self.index = index
        self.x = x
        self.z = z
        self.compression = compression
        self.raw_payload = raw_payload
        self.nbt_bytes = nbt_bytes
        self.offset = offset
        self.sectors = sectors

    @property
    def compression_supported(self) -> bool:
        """是否为可改写压缩类型（`1` / `2` / `3`）。"""
        return self.compression in SUPPORTED_COMPRESSION

    def __repr__(self) -> str:
        return (
            f"Chunk(index={self.index}, x={self.x}, z={self.z}, "
            f"compression={self.compression}, nbt={'yes' if self.nbt_bytes else 'none'})"
        )


class Region:
    """一个 `.mca` 文件的读侧结果。"""

    __slots__ = ("path", "chunks", "broken", "timestamps", "size")

    def __init__(self) -> None:
        self.path: pathlib.Path | None = None
        #: `index -> Chunk`，只含 header 里 offset != 0 且可定位的区块
        self.chunks: Dict[int, Chunk] = {}
        #: 无法定位的 header 索引（截断头 / `.mcc` 外部块），读侧容错用
        self.broken: List[int] = []
        #: 1024 格 timestamp 表原始字节（重建时逐字节沿用）
        self.timestamps: bytes = b"\x00" * 4096
        self.size: int = 0

    def __repr__(self) -> str:
        return f"Region(path={self.path!r}, chunks={len(self.chunks)}, broken={len(self.broken)})"


def _decompress(compression: int, payload: bytes) -> bytes | None:
    """按类型字节解压；不可解或解压失败返回 None（读侧容错）。"""
    try:
        if compression == COMPRESSION_GZIP:
            return gzip.decompress(payload)
        if compression == COMPRESSION_ZLIB:
            return zlib.decompress(payload)
        if compression == COMPRESSION_NONE:
            return bytes(payload)
    except (OSError, EOFError, zlib.error):
        return None
    # 4 / 127 / 其它：不解压，保留原值
    return None


def _salvage(
    compression: int, payload: bytes
) -> Tuple[bytes, bytes] | None:
    """长度字段不可信时的兜底：把整段候选都喂进去，成功则返回 `(解压结果, 精确载荷)`。

    只在「按声明的长度解压失败」时才走这里（真图 Timeless 有 422 个 chunk 的 4 字节
    长度字段比实际 zlib 流短：声明 507 字节、实际流 4231 字节，`zlib.decompress`
    报 `Error -5 incomplete or truncated stream`，正文其实完好）。
    zlib / gzip 自带 Adler-32 / CRC 校验，喂进来的尾巴是邻块数据或补零都只会解出
    原来的正文（`unused_data` 会告诉我们流在哪里结束），所以这条兜底不会读进脏数据。
    """
    try:
        if compression == COMPRESSION_GZIP:
            stream = zlib.decompressobj(zlib.MAX_WBITS | 16)
        elif compression == COMPRESSION_ZLIB:
            stream = zlib.decompressobj(zlib.MAX_WBITS)
        else:  # pragma: no cover - 调用方已按 `_SALVAGEABLE` 过滤
            return None
        out = stream.decompress(payload)
        out += stream.flush()
        if not stream.eof:
            return None
        used = len(payload) - len(stream.unused_data)
        return out, payload[:used]
    except zlib.error:
        return None


def read(path: str | pathlib.Path) -> Region:
    """读取 `.mca`；截断头、`.mcc` 外部块与坏载荷均不抛异常。

    长度字段（每块开头 4 字节）**不可信时按扇区上限纠回**：声明短了会用本块被分配的
    整段重试解压，声明长了会截到本块末尾 —— 两种情况都不许读到邻块的字节。
    """
    region = Region()
    region.path = pathlib.Path(path)
    data = region.path.read_bytes()
    region.size = len(data)

    if len(data) >= HEADER_BYTES:
        region.timestamps = data[SECTOR_BYTES:HEADER_BYTES]
    elif len(data) > SECTOR_BYTES:
        region.timestamps = data[SECTOR_BYTES:].ljust(SECTOR_BYTES, b"\x00")
    else:
        region.timestamps = b"\x00" * SECTOR_BYTES

    offset_table = data[:SECTOR_BYTES]
    readable_entries = min(ENTRIES, len(offset_table) // 4)
    for index in range(readable_entries):
        raw = offset_table[index * 4:index * 4 + 4]
        value = int.from_bytes(raw, "big")
        sector_offset = value >> 8
        sector_count = value & 0xFF
        if sector_offset == 0:
            continue
        start = sector_offset * SECTOR_BYTES
        if start + 5 > len(data) or sector_count == 0:
            # 截断头 / `.mcc` 外部块：定位不到载荷，读侧容错登记
            region.broken.append(index)
            continue
        length = int.from_bytes(data[start:start + 4], "big")
        compression = data[start + 4]
        # 本块被分配的载荷上限（扣掉 4 字节长度 + 1 字节类型）：长度字段越界时
        # 不得越过它去读邻块的字节。
        allowance = min(sector_count * SECTOR_BYTES - 5, len(data) - start - 5)
        declared_raw = length - 1
        declared = max(0, min(declared_raw, allowance))
        payload = data[start + 5:start + 5 + declared]
        nbt_bytes = _decompress(compression, payload)
        # 长度字段与「本块被分配的字节数」对不上就说明它不可信（真图 Timeless
        # `r.1.-2.mca` / `r.0.-2.mca` 共 422 个 chunk 声明得比实际 zlib 流短）：
        # 声明短了 ⇒ 上面必然解压失败，用整段重试；声明长了 ⇒ 载荷里混进了补零，
        # 用 `unused_data` 修回精确长度。声明正好时一步都不多做。
        if compression in _SALVAGEABLE and allowance > 0 and (
            nbt_bytes is None or declared_raw > allowance
        ):
            salvaged = _salvage(compression, data[start + 5:start + 5 + allowance])
            if salvaged is not None:
                nbt_bytes, payload = salvaged
        chunk_x = index % CHUNKS_PER_AXIS
        chunk_z = index // CHUNKS_PER_AXIS
        region.chunks[index] = Chunk(
            index=index,
            x=chunk_x,
            z=chunk_z,
            compression=compression,
            raw_payload=payload,
            nbt_bytes=nbt_bytes,
            offset=sector_offset,
            sectors=sector_count,
        )
    return region


def _payload_block(compression: int, payload: bytes) -> bytes:
    """拼出「4 字节长度 + 1 字节类型 + 载荷」；长度含类型字节（8.3）。"""
    return (len(payload) + 1).to_bytes(4, "big") + bytes([compression]) + payload


def rebuild(region: Region, changed: Dict[int, bytes]) -> bytes:
    """整文件重建：重排 header offset 表，未改 chunk 保留原始压缩字节。

    `changed` 的键为 header 索引、值为改后的完整 NBT 字节；改后 chunk 用
    zlib 级别 6 + 类型字节 2。超 255 扇区抛 `OversizedChunk`。
    """
    for index in changed:
        if index not in region.chunks:
            raise RegionError(f"待写 chunk 索引 {index} 不在该 region 中，拒绝新建区块")
        chunk = region.chunks[index]
        if not chunk.compression_supported:
            raise RegionError(
                f"chunk 索引 {index} 的压缩类型 {chunk.compression} 不支持改写"
                "（只原样保留，4.4 / 8.2）"
            )

    blocks: List[Tuple[int, bytes, int]] = []
    for index in sorted(region.chunks):
        chunk = region.chunks[index]
        if index in changed:
            compressed = zlib.compress(bytes(changed[index]), ZLIB_LEVEL)
            block = _payload_block(COMPRESSION_ZLIB, compressed)
        else:
            if chunk.compression is None:
                raise RegionError(f"chunk 索引 {index} 缺少压缩类型字节，无法重建")
            block = _payload_block(chunk.compression, chunk.raw_payload)
        sectors = int(math.ceil(len(block) / SECTOR_BYTES)) or 1
        if sectors > MAX_SECTORS:
            raise OversizedChunk(index, sectors)
        blocks.append((index, block, sectors))

    header = bytearray(HEADER_BYTES)
    header[SECTOR_BYTES:HEADER_BYTES] = region.timestamps[:SECTOR_BYTES].ljust(
        SECTOR_BYTES, b"\x00"
    )
    body = bytearray()
    next_sector = HEADER_BYTES // SECTOR_BYTES
    for index, block, sectors in blocks:
        if next_sector > 0xFFFFFF:
            raise RegionError("扇区号超出 header 的 3 字节 offset 表示范围")
        header[index * 4:index * 4 + 4] = ((next_sector << 8) | sectors).to_bytes(4, "big")
        body += block
        padding = sectors * SECTOR_BYTES - len(block)
        if padding:
            body += b"\x00" * padding
        next_sector += sectors
    return bytes(header) + bytes(body)


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------

_CASES: List = []


def _case(fn):
    _CASES.append(fn)
    return fn


def _chunk_nbt(x: int, z: int, marker: str) -> bytes:
    """构造一个最小可解析的区块 NBT（含 xPos / zPos / Status / 一个字符串）。"""
    return nbt.dump(
        nbt.Node(
            "",
            nbt.make_compound(
                [
                    ("DataVersion", nbt.Tag(nbt.TAG_INT, 5023)),
                    ("xPos", nbt.make_int(x)),
                    ("zPos", nbt.make_int(z)),
                    ("Status", nbt.make_string("minecraft:full")),
                    ("Marker", nbt.make_string(marker)),
                ]
            ),
        )
    )


def _assemble_region(chunks: Sequence[Tuple[int, bytes, int]], timestamps: bytes) -> bytes:
    """自测专用：把 `(index, nbt 字节, 压缩类型)` 列表拼成一个合法 `.mca`。"""
    header = bytearray(HEADER_BYTES)
    header[SECTOR_BYTES:HEADER_BYTES] = timestamps.ljust(SECTOR_BYTES, b"\x00")
    body = bytearray()
    next_sector = 2
    for index, payload, compression in chunks:
        if compression == COMPRESSION_GZIP:
            compressed = gzip.compress(payload, 9)
        elif compression == COMPRESSION_ZLIB:
            compressed = zlib.compress(payload, ZLIB_LEVEL)
        else:
            compressed = payload
        block = _payload_block(compression, compressed)
        sectors = int(math.ceil(len(block) / SECTOR_BYTES))
        header[index * 4:index * 4 + 4] = ((next_sector << 8) | sectors).to_bytes(4, "big")
        body += block
        body += b"\x00" * (sectors * SECTOR_BYTES - len(block))
        next_sector += sectors
    return bytes(header) + bytes(body)


def _timestamp_table() -> bytes:
    out = bytearray()
    for index in range(ENTRIES):
        out += ((index + 1) * 7).to_bytes(4, "big")
    return bytes(out)


def _write_temp(tmpdir: str, name: str, data: bytes) -> pathlib.Path:
    path = pathlib.Path(tmpdir) / name
    path.write_bytes(data)
    return path


@_case
def case_rebuild_preserves_untouched_chunk() -> None:
    stamps = _timestamp_table()
    raw = _assemble_region(
        [
            (0, _chunk_nbt(0, 0, "Alpha"), COMPRESSION_ZLIB),
            (33, _chunk_nbt(1, 1, "Beta"), COMPRESSION_GZIP),
        ],
        stamps,
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        path = _write_temp(tmpdir, "r.0.0.mca", raw)
        region = read(path)
        assert sorted(region.chunks) == [0, 33], f"应读到 2 个 chunk，实际 {sorted(region.chunks)}"
        assert region.chunks[0].x == 0 and region.chunks[0].z == 0, "索引 0 应映射 (0, 0)"
        assert region.chunks[33].x == 1 and region.chunks[33].z == 1, "索引 33 应映射 (1, 1)"
        assert region.chunks[33].compression == COMPRESSION_GZIP, "原压缩类型应保留"
        beta_payload = region.chunks[33].raw_payload
        beta_type = region.chunks[33].compression
        assert region.chunks[33].nbt_bytes is not None, "gzip chunk 应可解压"

        new_nbt = _chunk_nbt(0, 0, "Alpha 改后")
        out = rebuild(region, {0: new_nbt})
        new_path = _write_temp(tmpdir, "rebuilt.mca", out)

        assert out[SECTOR_BYTES:HEADER_BYTES] == stamps, "timestamp 表必须逐字节沿用原值"
        again = read(new_path)
        assert again.chunks[33].raw_payload == beta_payload, "未改 chunk 载荷字节必须不变"
        assert again.chunks[33].compression == beta_type, "未改 chunk 压缩类型字节必须不变"
        assert again.chunks[0].compression == COMPRESSION_ZLIB, "改后 chunk 应写类型字节 2"
        assert again.chunks[0].nbt_bytes == new_nbt, "改后 chunk 载荷应等于新 NBT 字节"
        nbt.parse(again.chunks[0].nbt_bytes)
        nbt.parse(again.chunks[33].nbt_bytes)


@_case
def case_header_self_consistent() -> None:
    raw = _assemble_region(
        [
            (0, _chunk_nbt(0, 0, "A"), COMPRESSION_ZLIB),
            (5, _chunk_nbt(0, 1, "B"), COMPRESSION_ZLIB),
            (1023, _chunk_nbt(31, 31, "C"), COMPRESSION_ZLIB),
        ],
        _timestamp_table(),
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        region = read(_write_temp(tmpdir, "r.mca", raw))
        out = rebuild(region, {5: _chunk_nbt(0, 1, "B 改后")})
    assert len(out) % SECTOR_BYTES == 0, "重建结果必须是整扇区长度"
    total = len(out) // SECTOR_BYTES
    seen: List[Tuple[int, int]] = []
    for index in (0, 5, 1023):
        value = int.from_bytes(out[index * 4:index * 4 + 4], "big")
        offset = value >> 8
        count = value & 0xFF
        assert offset >= 2, f"索引 {index} 的 offset 必须落在数据区"
        assert count >= 1, f"索引 {index} 的扇区数必须 >= 1"
        assert offset + count <= total, f"索引 {index} 的扇区范围越界"
        seen.append((offset, count))
    ordered = sorted(seen)
    for previous, current in zip(ordered, ordered[1:]):
        assert previous[0] + previous[1] <= current[0], "chunk 扇区区间不得重叠"
    used = sum(count for _, count in seen) + 2
    assert used <= total, "扇区占用不得超过文件长度"


@_case
def case_oversized_chunk_rejected() -> None:
    raw = _assemble_region([(7, _chunk_nbt(0, 0, "small"), COMPRESSION_ZLIB)], _timestamp_table())
    with tempfile.TemporaryDirectory() as tmpdir:
        region = read(_write_temp(tmpdir, "big.mca", raw))
        noisy = random.Random(20261105).randbytes(1_200_000)
        try:
            rebuild(region, {7: noisy})
        except OversizedChunk as exc:
            assert exc.index == 7, "异常必须带 chunk 索引"
            assert exc.sectors > MAX_SECTORS, "异常必须带实际扇区数"
        else:
            raise AssertionError("超 255 扇区必须抛 OversizedChunk")


@_case
def case_unsupported_compression_kept_as_is() -> None:
    raw = _assemble_region(
        [
            (2, b"lz4-placeholder-bytes", COMPRESSION_LZ4),
            (3, b"custom-placeholder", COMPRESSION_CUSTOM),
            (4, _chunk_nbt(0, 0, "Ok"), COMPRESSION_NONE),
        ],
        _timestamp_table(),
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        region = read(_write_temp(tmpdir, "odd.mca", raw))
        assert region.chunks[2].nbt_bytes is None, "LZ4 chunk 不得解压"
        assert region.chunks[2].compression == COMPRESSION_LZ4, "LZ4 类型号应保留"
        assert region.chunks[3].nbt_bytes is None, "custom chunk 不得解压"
        assert region.chunks[3].compression == COMPRESSION_CUSTOM, "custom 类型号应保留"
        assert region.chunks[4].nbt_bytes is not None, "类型 3 原样即 NBT 字节"
        out = rebuild(region, {4: _chunk_nbt(0, 0, "Ok 改后")})
        again = read(_write_temp(tmpdir, "odd2.mca", out))
        assert again.chunks[2].raw_payload == b"lz4-placeholder-bytes", "LZ4 载荷必须原样保留"
        assert again.chunks[2].compression == COMPRESSION_LZ4, "LZ4 类型字节必须原样保留"
        assert again.chunks[3].raw_payload == b"custom-placeholder", "custom 载荷必须原样保留"
        try:
            rebuild(region, {2: b"whatever"})
        except RegionError:
            pass
        else:
            raise AssertionError("改写不支持的压缩类型必须报错")


@_case
def case_truncated_header_tolerated() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        empty = _write_temp(tmpdir, "empty.mca", b"")
        region = read(empty)
        assert region.chunks == {}, "空文件不得崩溃，应读到 0 个 chunk"
        header_only = _write_temp(tmpdir, "short.mca", b"\x00" * 4096)
        assert read(header_only).chunks == {}, "只有 4 KiB 头也不得崩溃"
        full = _assemble_region([(0, _chunk_nbt(0, 0, "X"), COMPRESSION_ZLIB)], _timestamp_table())
        truncated = _write_temp(tmpdir, "cut.mca", full[:SECTOR_BYTES + 10])
        cut = read(truncated)
        assert cut.chunks == {}, "截断数据区不得崩溃"
        assert 0 in cut.broken, "定位不到的 chunk 应登记到 broken"


@_case
def case_short_length_field_salvaged() -> None:
    """长度字段比实际 zlib 流短：按扇区上限兜底读回，且载荷修到精确长度。

    真图 Timeless（26.1.2）`r.1.-2.mca` 271 个、`r.0.-2.mca` 151 个 chunk 就是这样：
    声明 507 字节、实际流 4231 字节，`zlib.decompress` 报 `Error -5`，正文却完好。
    改动前这 422 个 chunk 全部掉进 `scan_failures`、正文年久失收。
    """
    nbt_bytes = _chunk_nbt(0, 0, "Salvage me " * 20)
    stamps = _timestamp_table()
    raw = bytearray(_assemble_region([(0, nbt_bytes, COMPRESSION_ZLIB)], stamps))
    start = 2 * SECTOR_BYTES
    real = int.from_bytes(raw[start:start + 4], "big")
    assert real > 60, f"夹具太短，压缩后只有 {real} 字节"
    raw[start:start + 4] = (real - 40).to_bytes(4, "big")  # 声明少 40 字节，正文完好

    with tempfile.TemporaryDirectory() as tmpdir:
        path = _write_temp(tmpdir, "short.mca", bytes(raw))
        region = read(path)
        chunk = region.chunks[0]
        assert chunk.nbt_bytes is not None, "长度字段短了也必须解出来（不能只记 scan_failure）"
        assert chunk.nbt_bytes == nbt_bytes, "解出来的正文必须与原始 NBT 一致"
        assert chunk.raw_payload == zlib.compress(nbt_bytes, ZLIB_LEVEL), (
            "载荷必须精确等于原 zlib 流（不含补零），否则重建会把垃圾写回去"
        )

        # 写侧连带修复：重建后长度字段应是真实值，正文仍可解
        out = rebuild(region, {})
        again = read(_write_temp(tmpdir, "rebuilt.mca", out))
        assert again.chunks[0].nbt_bytes == nbt_bytes, "重建后仍要解出同一份正文"
        fixed = int.from_bytes(out[2 * SECTOR_BYTES:2 * SECTOR_BYTES + 4], "big")
        assert fixed == real, f"重建必须把长度字段写回真实值 {real}，实际 {fixed}"


@_case
def case_declared_length_beyond_allocation_capped() -> None:
    """长度字段比本块扇区还大：载荷必须截到本块末尾，不许吃进邻块字节。"""
    stamps = _timestamp_table()
    first_nbt = _chunk_nbt(0, 0, "First")
    raw = bytearray(
        _assemble_region(
            [
                (0, first_nbt, COMPRESSION_ZLIB),
                (1, _chunk_nbt(1, 0, "Second"), COMPRESSION_ZLIB),
            ],
            stamps,
        )
    )
    first_start = 2 * SECTOR_BYTES
    raw[first_start:first_start + 4] = (99999).to_bytes(4, "big")  # 声明远超 1 扇区

    with tempfile.TemporaryDirectory() as tmpdir:
        region = read(_write_temp(tmpdir, "over.mca", bytes(raw)))
        first = region.chunks[0]
        assert first.raw_payload == zlib.compress(first_nbt, ZLIB_LEVEL), (
            "声明长度越界时要用 `unused_data` 把载荷修回精确长度（既不吃邻块、也不留补零）"
        )
        assert first.nbt_bytes == first_nbt, "正文仍要解出来"
        assert region.chunks[1].nbt_bytes is not None, "邻块必须仍可读（指针没跑偏）"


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
    print("PASS region")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
