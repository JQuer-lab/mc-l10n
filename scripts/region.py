"""`.mca` 区域文件读写（证据等级 `STANDARD`）。

格式要点：

* 8 KiB header：前 1024 格为 4 字节 offset 表（3 字节扇区号 + 1 字节扇区数），
  后 1024 格为 4 字节 timestamp 表；扇区 4 KiB。
* 每个 chunk 的 payload 前 4 字节为长度（含类型字节），第 5 字节为压缩类型。

实现要点（与区域文件二进制格式逐条对应）：

* **整文件重建**：`rebuild()` 产出重排后的完整 `.mca` 字节，调用方按整文件整体替换；
  本模块**不**实现 `write_atomic`（事务型写回由落盘层负责）。
* 未改 chunk **保留原始压缩字节**（连压缩类型字节一起），改后 chunk 统一写
  zlib 级别 `6` + 类型字节 `2`。
* **timestamp 表原样保留**：header 第 4096–8191 字节逐字节沿用原值（MUST）。
* **`.mcc` 外部块与截断头的 header 原值逐字节保留**：`rebuild()` 先把
  `raw_entries` 整块铺回，再覆写本轮搬运的索引。官方规范只规定「压缩方案 +128、
  长度 1、数据存 `c.x.z.mcc`」，未规定 header offset 哨兵值 ⇒ 只能原样保留，
  既不许钉死某个值，也不许归零（归零 = 该区块判空 ⇒ 数据销毁）。
* 单 chunk 压缩后**不得超过 255 扇区**；超限抛 `OversizedChunk(index, sectors)`，
  由调用方按 chunk 整体拒收，本模块只抛异常、不做状态处置。
* 压缩类型 `4`（LZ4）/ `127`（custom）**不解压、不重压**，`nbt_bytes = None`
  且 `compression` 保留原值；`.mcc` 外部块与截断头只做读侧容错，不得崩溃。
"""

from __future__ import annotations

import gzip
import math
import pathlib
import zlib
from typing import Dict, List, Sequence, Tuple

import nbt

SECTOR_BYTES = 4096
HEADER_BYTES = 8192
ENTRIES = 1024
#: sector count 只有 1 字节，压缩后单 chunk 不得超过 255 扇区（MUST）。
MAX_SECTORS = 255
#: 改后 chunk 的压缩参数写死。
ZLIB_LEVEL = 6

COMPRESSION_GZIP = 1
COMPRESSION_ZLIB = 2
COMPRESSION_NONE = 3
COMPRESSION_LZ4 = 4
COMPRESSION_CUSTOM = 127

#: 可读可改写的压缩类型；`4` / `127` 只原样保留（读侧 MUST）。
SUPPORTED_COMPRESSION = (COMPRESSION_GZIP, COMPRESSION_ZLIB, COMPRESSION_NONE)

#: 长度字段不可信时可以「整段重试」的类型：这两种都自带校验和，重试不会误收脏数据。
#: 类型 3（无压缩）没有校验，不做重试，避免把补零读进正文。
_SALVAGEABLE = (COMPRESSION_GZIP, COMPRESSION_ZLIB)

CHUNKS_PER_AXIS = 32


class RegionError(Exception):
    """区域文件结构错误或调用参数错误。"""


class OversizedChunk(RegionError):
    """压缩后单 chunk 超过 255 扇区。"""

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

    __slots__ = ("path", "chunks", "broken", "timestamps", "size", "raw_entries")

    def __init__(self) -> None:
        self.path: pathlib.Path | None = None
        #: `index -> Chunk`，只含 header 里 offset != 0 且可定位的区块
        self.chunks: Dict[int, Chunk] = {}
        #: 无法定位的 header 索引（截断头 / `.mcc` 外部块），读侧容错用
        self.broken: List[int] = []
        #: 1024 格 timestamp 表原始字节（重建时逐字节沿用）
        self.timestamps: bytes = b"\x00" * 4096
        self.size: int = 0
        #: 1024 条 header 位置表的**原始 4 字节**（含 `.mcc` 外置块与截断头）。
        #: 重建时原样写回未被搬运的索引 —— 这是 `.mcc` 指针不丢的唯一保证：
        #: 官方 wiki 只规定「压缩方案 +128、长度=1」，**没有**规定 header offset 的哨兵值，
        #: 所以既不能钉死 `0xFFFFFF`，也不能把它归零（归零 = 删区块）。
        self.raw_entries: bytes = b"\x00" * SECTOR_BYTES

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

    只在「按声明的长度解压失败」时才走这里（实测某图有 422 个 chunk 的 4 字节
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
    region.raw_entries = offset_table.ljust(SECTOR_BYTES, b"\x00")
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
        # 长度字段与「本块被分配的字节数」对不上就说明它不可信（实测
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
    """拼出「4 字节长度 + 1 字节类型 + 载荷」；长度含类型字节。"""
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
                "（只原样保留原始压缩字节）"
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
    # 先把原始位置表整块铺上，再把本轮搬运的 chunk 覆盖掉 —— 顺序不能反：
    # 反了就等于「先把 broken 归零，再补 chunks」，`.mcc` 指针照样丢。
    header[:SECTOR_BYTES] = region.raw_entries.ljust(SECTOR_BYTES, b"\x00")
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
