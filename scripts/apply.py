"""`write` 阶段：把已 `accepted` 的译文写回 `Source`（规格 8.1–8.6 / 4.7 / 6.5）。

本模块是 3.4 模块表里 `write` 阶段的**唯一实现处**（不另建 `write.py`）。

载体覆盖（8.1 的三条路线，M5 起全开）：

* 存档 `.mca` / `.dat` / `level.dat` / `.nbt`：`nbt_path` + `line_key` / `cmd_*`
  （后三者字段里存的是**整行命令**，写回必须先整行重建再 `set_str`，见 `_rebuild_lines`）。
* 数据包 `.mcfunction` / `.json`：`line_key` / `cmd_*`（纯文本整行重建）与
  `json_string`（JSON 路径定位后重新序列化整份文档）。
* 资源包 / 光影包 `lang_key`：**不写源文件**，按 8.5 生成同目录同扩展名的
  `zh_cn.*`；合并规则（只补缺失键 / 不覆盖已有 `zh_cn` / 不删现有键 / `FORCED` 三键）
  全部落在 `packs.plan_lang`，本模块只负责定位与落盘。
* zip 容器：**整包重打包**（8.1），非目标条目连 `ZipInfo` 原样带回，新增条目固定
  `date_time`，三条校验全过才替换原归档。

职责边界：

* `ref_current()` 是 8.6「三接受」的**全项目唯一实现**（I8），幂等性的实现前提：
  第一次写完后源里已是中文，二次写靠第 2 条命中；刻意清空槽靠第 3 条命中。
* `apply_one()` 是**纯函数**：不给 `current_value` 之外的输入，不改条目、不读文件。
* 单文件事务：临时文件（`sources.TMP_SUFFIX`）→ `fsync` → 读回比对 → `os.replace`
  → 再读回比对；任何文件级失败**立即中止后续文件**，不留半截内容、不静默跳过。
* 8.6 文件级事实**落盘**到 `manifest.write_failures` / `manifest.write_replaced`
  （与 `manifest.scan_failures` 同形状）：`report.md` 的「已替换文件清单 / 失败文件清单」
  是 `verify` 写的，而 `write` 与 `verify` 在 `run` 里是两次独立调用 —— 不落盘就没有
  数据源，只能退化成「只有条数」。这两项由 `write` 每次重写（幂等）。
* 一律**整文件重建 + `os.replace`**，不用 `r+b` 就地覆写；未参与写回的 chunk 由
  `region.rebuild` 原样保留其压缩字节。
* **P0-1 前置比对**：动第一个字节之前，先拿 `scan` 落下的存档指纹比一次；存档在扫描后
  被改写（典型：用户开过游戏）就**整轮拒绝**，`counts` 全零、`ok=False`、一个文件都不写。
  写回成功后把指纹刷新到 `stage="written"`（否则下一次 `write` 会被自己刚才的写回拦住）。
  与 `check` 第 0 道共用 `fingerprint.drift()` 与同一段文案（I8：一份判定，两个调用方）。
* **不做备份**（10 M5 硬约束）。

自测：`python scripts/apply.py`，全过打印 `PASS apply` 并以 0 退出。
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import pathlib
import re
import sys
import tempfile
import zipfile
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple

import book
import classify
import cmdkit
import config
import detect
import entries
import fingerprint
import nbt
import packs
import region
import registry
import scan
import sources
import stats as stats_mod

#: 4.6 `manifest.stage` 的写回完成值。
STAGE_WRITTEN = "written"
#: `rejects.json` 行里的阶段名（D29：各阶段只替换自己阶段的旧行）。
REJECT_STAGE = "write"

#: 8.6 / 4.7：本阶段会用到的两个 `rejects.json` 规则码。
RULE_NBT_LEN = "NBT_LEN"
RULE_CHUNK_SECTORS = "CHUNK_SECTORS"
#: 8.4 行级体检不过时的规则码（`rejects.json` 的 `rule`；`why` 见下面三档）。
RULE_H1_LINE = "H1_LINE"
#: T01：行级体检（H1）的三档归因码，与 `classify.WHY_CODES` 同名同义。
#: * `H1_LINE_BAD_TRANSLATION` —— 单点修补定位到真凶槽：译文自己把结构弄坏了
#: * `H1_LINE_UNLOCALIZED`     —— 定位不到真凶槽（多槽相互作用）⇒ 整行退回英文
#: * `H1_CHECKER_MISJUDGE`     —— 原行本来就有同样的结构问题（不是本次译文引入）
#:                              ⇒ **放行写回**，只记 warning，`status` 照常 `written`
H1_WHY_BAD_TRANSLATION = "H1_LINE_BAD_TRANSLATION"
H1_WHY_UNLOCALIZED = "H1_LINE_UNLOCALIZED"
H1_WHY_MISJUDGE = "H1_CHECKER_MISJUDGE"

#: T02（issue 13）：`equal` 条目的 `why` —— 「译文与原文逐字相同，源文件零字节变更」。
#: 与 `classify.WHY_CODES` 同名同义（那边登记了同一个串，写 `why` 前要过封闭枚举校验）。
NOOP_SAME_BYTES = "NOOP_SAME_BYTES"

#: 8.6 文件级失败原因码（4.4 `FILE_FAILURE_CODES` 的写回分支）。
REASON_FS_WRITE = "FS_WRITE"
#: 8.1：zip 容器三条校验不过的原因码（4.7「失败文件清单」）。
REASON_ZIP_CHECK = "ZIP_CHECK"

#: UTF-8 BOM 字节。Minecraft 资源包里的 `assets/**/lang/en_us.json` 常带 BOM
#: （真图 `resourcepacks/resources.zip` 就是），而 `json.loads()` 见到 U+FEFF 直接抛
#: `Unexpected UTF-8 BOM` —— 读侧不剥，`check` 第 4 道与 `write` 会整片失败。
BOM_BYTES = b"\xef\xbb\xbf"


def decode_text(raw: bytes) -> str:
    """文本载体解码：UTF-8 且**剥掉 BOM**（`utf-8-sig` 对无 BOM 的字节等价于 `utf-8`）。

    剥掉的 BOM 不丢：`encode_text()` 按源字节还原，保证「写回 original 时源逐字节
    不变」这条闸门判据仍然成立。
    """
    try:
        return bytes(raw).decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ApplyError(f"文本不是合法 UTF-8: {exc}") from exc


def encode_text(raw: bytes, text: str) -> bytes:
    """按**源字节的 BOM 形态**编码回去（源带 BOM 就补回，源不带就不加）。"""
    data = text.encode("utf-8")
    return BOM_BYTES + data if bytes(raw).startswith(BOM_BYTES) else data

#: 本模块支持的 `loc.type`（8.1 三条路线的全集，M5 起不再筛载体）。
SUPPORTED_LOCS = frozenset(
    {"nbt_path", "json_string", "lang_key", "line_key", "cmd_component", "cmd_snbt"}
)

#: 8.4 的「整行重建」载体：`loc.type` 落在这些值上时，写回单元是一整行文本。
LINE_LOCS = frozenset({"line_key", "cmd_component", "cmd_snbt"})

#: 不经整行重建、直接把字符串写回字段的载体（裸字符串没有行语法）。
BLOCK_LOCS = frozenset({"nbt_path", "json_string", "lang_key"})

#: zip 新增条目的固定时间戳（8.1 MUST：不得取当前时间，否则破坏 8.6 幂等）。
FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)

#: `line[n]` 的 `field_path` 形态（4.5 行身份落到行号上）。
_LINE_PATH = re.compile(r"^line\[(\d+)\]$")


class ApplyError(Exception):
    """输入或状态不可用（缺 `entries.json`、schema 不过、源文件缺失等）。"""


class FileFailure(Exception):
    """文件级失败（8.6）：`reason` 只取 `FS_WRITE`。"""

    def __init__(self, detail: str, reason: str = REASON_FS_WRITE) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}")


class RefMismatch(Exception):
    """条目级：源里的当前值与 `original` / 已写译文 / 刻意清空三态都不符（I4）。"""

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(detail)


# --------------------------------------------------------------------------
# 8.6 三接受（全项目唯一实现）
# --------------------------------------------------------------------------


def _translation_list(entry: Mapping[str, object]) -> List[object] | None:
    translation = entry.get("translation")
    if isinstance(translation, list):
        return translation
    return None


def ref_current(entry: Mapping[str, object], source_value: object) -> bool:
    """8.6 三接受：`original` / 已写译文 / `face` 刻意清空，三者之一即幂等命中。

    **不按 status 分支、不额外放宽**（I4）：`accepted` 与 `written` 走同一判据，
    否则第一次写完后重跑会把已写条目全判成 `ref_mismatch`。
    """
    value = source_value if isinstance(source_value, str) else str(source_value)
    if value == str(entry.get("original") or ""):
        return True
    translation = _translation_list(entry)
    if translation is None or len(translation) != 1:
        return False
    if isinstance(translation[0], str) and value == translation[0]:
        return True
    if entries.is_face_entry(entry) and translation[0] is None and value == "":
        return True
    if isinstance(translation[0], str) and _is_book_page(entry):
        # D40：书页写回的是**首块**（其余块在紧跟其后的溢出页里）⇒ 二次写时必须拿
        # 首块比，否则每一条多页译文都会被判 `ref_mismatch`（破坏 8.6 幂等）。
        head = translation[0]
        if head and value == book.stored_value(head):
            return True
    return False


def apply_one(entry: Mapping[str, object], current_value: str) -> str | None:
    """纯函数：算出该条应写入的新值；`None` 表示内容未变、不必记录。

    `translation[0] is None`（`face` 刻意清空槽）⇒ 写空串，属**有效变更**；
    但**只有 `face` 组可得**（4.3 #2 / 6.4 V1：`null` 元素只在 `face` 组合法）。
    非 `face` 组的 `[null]` 一律拒收，绝不折成 `""` 静默清空原文。
    与源里当前值相同则返回 `None`（这就是二次写的幂等命中）。
    """
    if not ref_current(entry, current_value):
        raise RefMismatch(
            f"源值 {current_value!r} 与 original / 已写译文 / 刻意清空三态均不符"
        )
    translation = _translation_list(entry)
    if translation is None or len(translation) != 1:
        # D4 / E2：`len(translation) == len(parts) == 1`；`null` 列表表示未翻译、无可写目标
        raise ApplyError("translation 必须是长度 1 的数组（D4 / E2）")
    target = translation[0]
    if target is None:
        if not entries.is_face_entry(entry):
            raise ApplyError("translation[0] 为 null 但该条不属 face 组（4.3 #2 / 6.4 V1）")
        target = ""
    if not isinstance(target, str):
        raise ApplyError(f"translation[0] 必须是 str 或 null，收到 {type(target).__name__}")
    if target == current_value:
        return None
    if _is_book_page(entry) and target and current_value == book.stored_value(target):
        # D40：书页已经存着这块译文的**首块** ⇒ 本页已按拆页写回过，再走一次重建会
        # 在它后面**再插一遍**溢出页（列表越跑越长）。这一步是二次写的幂等闸门。
        return None
    return target


# --------------------------------------------------------------------------
# 定位与读取
# --------------------------------------------------------------------------


def _chunk_index(chunk: object) -> int | None:
    """`Entry.chunk = [x, z]` ⇒ header 索引（`x + z * 32`，6.1）。"""
    if not isinstance(chunk, (list, tuple)) or len(chunk) != 2:
        return None
    chunk_x, chunk_z = int(chunk[0]), int(chunk[1])
    if not (0 <= chunk_x < region.CHUNKS_PER_AXIS and 0 <= chunk_z < region.CHUNKS_PER_AXIS):
        return None
    return chunk_z * region.CHUNKS_PER_AXIS + chunk_x


def _string_at(node: nbt.Node, path: str) -> str:
    """按 `field_path` 取当前可见字符串值（8.2 / D32 / I8）。

    26.3 的 `front_text.messages[n]` / `back_text.messages[n]` 可以是
    `TAG_Compound` 文本组件；此时返回组件内 `text` 或空键 `""` 的
    `TAG_String` 值，兄弟字段不改。`TAG_String` 载体行为不变。
    `LINE_LOCS` 仍由 `_nbt_value_of()` 把这里得到的整行命令交给
    `cmdkit.scan_line()` 后按 `slot` 取字面量。
    """
    return nbt.component_text_at(node, path)


def _loc_type(entry: Mapping[str, object]) -> str:
    """`loc.type`；`loc = null` 返回 `"null"`（E5：`unsupported` 条目）。"""
    loc = entry.get("loc")
    if isinstance(loc, Mapping) and loc.get("type"):
        return str(loc["type"])
    return "null"


def _line_no_of(entry: Mapping[str, object]) -> int | None:
    """`line[n]` ⇒ `n`（**1 起**，`detect` 的行号口径）；非行载体返回 `None`。"""
    match = _LINE_PATH.match(str(entry.get("field_path") or ""))
    return int(match.group(1)) if match else None


def _line_index_of(entry: Mapping[str, object]) -> int | None:
    """`line[n]` ⇒ 行数组下标（`n - 1`，1 起换算成 0 起）。"""
    line_no = _line_no_of(entry)
    return None if line_no is None else line_no - 1


def _line_literal(entry: Mapping[str, object], raw_line: str) -> str:
    """行载体的「条目当前值」= 该行第 `slot` 个字面量的文本（不是整行）。"""
    texts = [literal["text"] for literal in cmdkit.scan_line(raw_line)["literals"]]
    slot = entry.get("slot")
    if not isinstance(slot, int) or isinstance(slot, bool) or not 0 <= slot < len(texts):
        raise ApplyError(f"slot {slot!r} 超出该行字面量范围（{len(texts)} 条）")
    return texts[slot]


def _nbt_value_of(node: nbt.Node, entry: Mapping[str, object]) -> str:
    """NBT 字段里该条目的当前值。

    `line_key` / `cmd_component` / `cmd_snbt` 的字段存的是**整行命令**，条目值是该行
    第 `slot` 个字面量，必须先整行解析再取槽（8.4：字面量值只作 `ref` 比对）。

    D40：书页先按内容锚**重新对齐页下标** —— 写回会往列表中间插溢出页，`field_path`
    记的是扫描时的下标，二次写时它已不是那一页（详见 `_book_page_index()`）。
    """
    if _is_book_page(entry):
        pages_tag = _book_pages_of(node, entry)
        index = _book_page_index(pages_tag, entry)
        return book.visible_text(pages_tag.value.items[index])  # type: ignore[union-attr]
    raw = _string_at(node, str(entry.get("field_path") or ""))
    if _loc_type(entry) in LINE_LOCS:
        return _line_literal(entry, raw)
    return raw


# --------------------------------------------------------------------------
# D40：成书页的定位、整本重建与讲台指针
# --------------------------------------------------------------------------


def _is_book_page(entry: Mapping[str, object]) -> bool:
    """该条是否「成书的一页」（`loc.carrier == "book"` 且 `field_path` 以 `pages[N]` 结尾）。

    判据本体在 `book.is_book_page_entry()`（I8，`report` 也用它），这里只是本模块的
    短名字。它**排除书名**（`…title.raw` 同 carrier 但不在 `pages` 列表里，走 `set_str`）。
    """
    return book.is_book_page_entry(entry)


def _book_pages_of(node: nbt.Node, entry: Mapping[str, object]) -> nbt.Tag:
    """取出该条目所在那本书的 `pages` 列表 Tag；取不到 ⇒ `ApplyError`。"""
    field_path = str(entry.get("field_path") or "")
    container = book.container_of(field_path)
    if container is None:
        raise ApplyError(f"书页条目的 field_path 不是 pages[N]：{field_path!r}")
    try:
        pages_tag = nbt.get_path(node, container)
    except nbt.NbtError as exc:
        raise ApplyError(f"书页容器 {container} 在源里不存在：{exc}") from exc
    if pages_tag.type_id != nbt.TAG_LIST:
        raise ApplyError(f"书页容器 {container} 不是 TAG_List，无法重建")
    return pages_tag


def _page_anchors(entry: Mapping[str, object]) -> List[str]:
    """该页在列表里「可能长什么样」的文本锚：`original` / 已写译文首块 / 整段译文。

    首块优先于整段：单页译文两者相同，多页译文的首块才是存档里实际存的值。
    """
    anchors: List[str] = []
    original = str(entry.get("original") or "")
    if original:
        anchors.append(original)
    translation = _translation_list(entry)
    if translation and isinstance(translation[0], str) and translation[0]:
        head = translation[0]
        for candidate in (book.stored_value(head), head):
            if candidate and candidate not in anchors:
                anchors.append(candidate)
    return anchors


def _book_page_index(pages_tag: nbt.Tag, entry: Mapping[str, object]) -> int:
    """把条目定位到**当前**列表里的页下标（写回插页后下标会漂移）。

    条目 `field_path` 里的下标是**扫描时**的，写回在页中间插了溢出页之后就不准了：
    原第 j 页会变成第 j+k 页。所以先看记录的下标本身是否还是这一页（内容等于
    `original` 或已写译文），不是就**从它往后**找第一个内容对得上的页，最后才回绕到
    前面找（极端情况：前面的页被搬走）。

    这么做而不是「在 `pages` 里加标记字段」：Minecraft 的组件 codec 是严格的，
    多一个未知键会让整本书解析失败 —— 标记不能写进存档，只能靠内容对齐。
    """
    items = pages_tag.value.items  # type: ignore[union-attr]
    recorded = book.page_index(str(entry.get("field_path") or ""))
    anchors = _page_anchors(entry)
    recorded = 0 if recorded is None else recorded
    if 0 <= recorded < len(items) and book.visible_text(items[recorded]) in anchors:
        return recorded
    order = list(range(recorded + 1, len(items))) + list(range(0, min(recorded, len(items))))
    for index in order:
        if book.visible_text(items[index]) in anchors:
            return index
    raise ApplyError(
        f"书页在源里定位不到（记录下标 {recorded}，原文 "
        f"{str(entry.get('original') or '')[:24]!r}）"
    )


def _shift_lectern_page(
    node: nbt.Node,
    container: str,
    overflow: Mapping[int, int],
    page_count: int,
) -> None:
    """讲台 `Page` 指针按「**它前面**插了几个溢出页」偏移（需求 §四 caveat）。

    只增页、不删不重排 ⇒ 原第 P 页的内容仍在，只是前面多插了 k 页，下标变成 P+k；
    插在 P 之后的溢出页不影响 P 自己（讲台打开的那页内容不变）。

    只改 `TAG_Int`；`Page` 字段不存在 / 类型不对 / 指针越界（客户端会自己夹紧）⇒ 不动。
    这不是「顺手猜」，指针越界时按偏移改反而会把讲台翻到内容之外。
    """
    if not overflow:
        return
    pointer_path = book.lectern_path(container)
    if pointer_path is None:
        return
    try:
        pointer = nbt.get_path(node, pointer_path)
    except nbt.NbtError:
        return
    if pointer.type_id != nbt.TAG_INT:
        return
    current = int(pointer.value)
    if not 0 <= current < page_count:
        return
    offset = sum(count for index, count in overflow.items() if index < current)
    if offset:
        nbt.set_int(node, pointer_path, current + offset)


def _apply_books(
    node: nbt.Node, targets: Sequence[dict]
) -> Tuple[List[dict], List[dict]]:
    """D40：按书分组、**整本**重建 `pages` 列表（拆溢出页 + 修讲台指针）。

    返回 `(已写入, 因拆页后超容而整本拒收)`。同一本书要么整本写、要么整本不写 ——
    重建是列表级操作，写一半会让溢出页与源页错位成「别人的第 3 页」。

    调用方必须已经把这些条目判成 `apply`；本函数不改 `kind`（除了超容那一档，它会
    置 `toolong` 并写 `detail`，由调用方重跑 `_drop_blocked_groups()` 把整组翻成
    `group_blocked`）。
    """
    by_container: Dict[str, List[dict]] = {}
    for item in targets:
        container = book.container_of(str(item["entry"].get("field_path") or ""))
        if container is None:
            raise ApplyError(
                f"书页条目的 field_path 不是 pages[N]：{item['entry'].get('field_path')!r}"
            )
        by_container.setdefault(container, []).append(item)

    applied: List[dict] = []
    rejected: List[dict] = []
    for container in sorted(by_container):
        group = by_container[container]
        pages_tag = _book_pages_of(node, group[0]["entry"])
        page_count = len(pages_tag.value.items)  # type: ignore[union-attr]
        translations: Dict[int, str] = {}
        for item in group:
            index = _book_page_index(pages_tag, item["entry"])
            if index in translations:
                raise ApplyError(
                    f"{container} 的两条条目定位到了同一页（下标 {index}）："
                    "书页身份不唯一，拒绝写回"
                )
            translations[index] = str(item["target"])
        try:
            items, overflow = book.rebuild_pages(pages_tag, translations)
        except book.BookCapacity as exc:
            for item in group:
                item["kind"] = "toolong"
                item["detail"] = f"{exc}（整本不写）"
            rejected.extend(group)
            continue
        except book.BookError as exc:
            raise ApplyError(f"重建书页失败 {container}：{exc}") from exc
        nbt.set_tag(
            node, container, nbt.make_list(pages_tag.value.elem_type, items)  # type: ignore[union-attr]
        )
        _shift_lectern_page(node, container, overflow, page_count)
        applied.extend(group)
    return applied, rejected


def _write_node(
    node: nbt.Node,
    targets: Sequence[dict],
    rebuilt_lines: Mapping[Tuple[str, str, str], str],
) -> Tuple[List[dict], List[dict]]:
    """把一批 `apply` 条目写进 `node`（**必须是克隆体**）。

    普通字段逐条 `nbt.set_str`；书页整本重建（`_apply_books`）。书页**不能**走逐条
    路径：插入溢出页会让同一本书里排在后面的页下标全部 +1，逐条写就会写到别人的页上。
    """
    plain = [item for item in targets if not _is_book_page(item["entry"])]
    books = [item for item in targets if _is_book_page(item["entry"])]
    writes = _field_writes(plain, rebuilt_lines)
    for path in sorted(writes):
        nbt.set_str(node, path, writes[path])
    applied: List[dict] = list(plain)
    rejected: List[dict] = []
    if books:
        done, refused = _apply_books(node, books)
        applied.extend(done)
        rejected.extend(refused)
    return applied, rejected


# --------------------------------------------------------------------------
# 语言文件与 zip 容器的路径 / 读写小工具
# --------------------------------------------------------------------------


def _lang_source_name(source: sources.Source) -> str:
    """语言文件在**包内**的路径：zip 内条目取条目名，目录文件取 `rel`（与 detect 同源）。"""
    return detect.lang_name_of(source)


def _lang_target_name(source: sources.Source) -> str:
    """源语言路径 → 同目录同扩展名的 `zh_cn.*`（保留 zip 顶层前缀）。"""
    return packs.target_name_of(_lang_source_name(source))


def _lang_target_rel(source: sources.Source) -> str:
    """目标语言文件在本工具路径空间里的 `rel`（zip 成员为 `<归档>::<条目>`）。"""
    name = _lang_target_name(source)
    if source.is_zip_member:
        return f"{source.rel.rsplit('::', 1)[0]}::{name}"
    return name


def _lang_target_raw(source: sources.Source) -> bytes | None:
    """目标语言文件现有字节（目录兄弟文件 / zip 内同名条目）；不存在 ⇒ `None`。"""
    name = _lang_target_name(source)
    if source.is_zip_member and source.container is not None:
        return _zip_read(source.container, name)
    sibling = source.abs_path.with_name(name.rsplit("/", 1)[-1])
    return sibling.read_bytes() if sibling.is_file() else None


def _zip_names(archive: pathlib.Path) -> List[str]:
    """归档内全部条目名（保持 `infolist()` 顺序；8.1 校验 ① 要比这个顺序）。"""
    try:
        with zipfile.ZipFile(archive, "r") as handle:
            return [info.filename for info in handle.infolist()]
    except (OSError, zipfile.BadZipFile) as exc:
        raise FileFailure(f"zip 无法读取: {archive.name}: {exc}", REASON_ZIP_CHECK) from exc


def _zip_read(archive: pathlib.Path, name: str) -> bytes | None:
    """读归档内某个条目；不存在返回 `None`。"""
    try:
        with zipfile.ZipFile(archive, "r") as handle:
            if name not in handle.namelist():
                return None
            return handle.read(name)
    except (OSError, KeyError, zipfile.BadZipFile) as exc:
        raise FileFailure(f"zip 条目无法读取: {archive.name}::{name}: {exc}", REASON_ZIP_CHECK) from exc


def _zip_repack(
    archive: pathlib.Path,
    changes: Mapping[str, bytes],
    creates: Mapping[str, bytes],
) -> bytes:
    """8.1 整包重打包 + 三条校验，返回新归档字节（**不落盘**）。

    流程：逐个 `infolist()` 读出 → 目标条目换新字节、非目标条目连 `ZipInfo` 原样带回
    → `creates` 里的新条目用固定 `date_time` 追加在末尾 → 在内存包上校验三条：
    ① 条目顺序与原包一致、新增条目排在末尾；② 非目标条目的解压内容逐字节一致，
    且 `date_time` / `compress_type` / `external_attr` / `comment` 逐字段一致
    （压缩后原始字节不作要求，纯标准库重写会重新压缩）；③ 目标 / 新增条目内容
    等于待写字节。任一不过 ⇒ 抛 `FileFailure(ZIP_CHECK)`，原归档保持完好。
    """
    try:
        with zipfile.ZipFile(archive, "r") as handle:
            infos = list(handle.infolist())
            originals = {info.filename: handle.read(info.filename) for info in infos}
    except (OSError, zipfile.BadZipFile) as exc:
        raise FileFailure(f"zip 无法读取: {archive.name}: {exc}", REASON_ZIP_CHECK) from exc

    buffer = io.BytesIO()
    try:
        with zipfile.ZipFile(buffer, "w") as out:
            for info in infos:
                if info.is_dir():
                    continue
                payload = changes.get(info.filename, originals[info.filename])
                # 复用原 `ZipInfo`：date_time / compress_type / external_attr / comment 全带上
                out.writestr(info, payload)
            for name in sorted(creates):
                fresh = zipfile.ZipInfo(name, date_time=FIXED_ZIP_TIME)
                fresh.compress_type = zipfile.ZIP_DEFLATED
                fresh.external_attr = 0o600 << 16
                out.writestr(fresh, creates[name])
    except (OSError, zipfile.BadZipFile, ValueError) as exc:
        raise FileFailure(f"zip 重打包失败: {archive.name}: {exc}", REASON_ZIP_CHECK) from exc

    new_bytes = buffer.getvalue()
    _check_repack(archive.name, infos, originals, changes, creates, new_bytes)
    return new_bytes


def _check_repack(
    label: str,
    infos: Sequence[zipfile.ZipInfo],
    originals: Mapping[str, bytes],
    changes: Mapping[str, bytes],
    creates: Mapping[str, bytes],
    new_bytes: bytes,
) -> None:
    """8.1 的三条校验（任一不过 ⇒ `FileFailure(ZIP_CHECK)`）。"""
    try:
        with zipfile.ZipFile(io.BytesIO(new_bytes), "r") as handle:
            rebuilt = list(handle.infolist())
            contents = {info.filename: handle.read(info.filename) for info in rebuilt}
    except (OSError, zipfile.BadZipFile) as exc:
        raise FileFailure(f"zip 重打包结果不可读: {label}: {exc}", REASON_ZIP_CHECK) from exc

    kept_order = [info.filename for info in infos if not info.is_dir()]
    new_order = [info.filename for info in rebuilt]
    expected_order = kept_order + sorted(creates)
    if new_order != expected_order:
        raise FileFailure(
            f"zip 校验①条目顺序不一致: {label}（期望 {len(expected_order)} 条，"
            f"实际 {len(new_order)} 条）",
            REASON_ZIP_CHECK,
        )

    by_name = {info.filename: info for info in rebuilt}
    for info in infos:
        if info.is_dir():
            continue
        name = info.filename
        fresh = by_name[name]
        if (
            fresh.date_time != info.date_time
            or fresh.compress_type != info.compress_type
            or fresh.external_attr != info.external_attr
            or fresh.comment != info.comment
        ):
            raise FileFailure(f"zip 校验②ZipInfo 字段不一致: {label}::{name}", REASON_ZIP_CHECK)
        if name not in changes and contents[name] != originals[name]:
            raise FileFailure(f"zip 校验②非目标条目内容被改动: {label}::{name}", REASON_ZIP_CHECK)
    for name, expected in list(changes.items()) + list(creates.items()):
        if contents.get(name) != expected:
            raise FileFailure(f"zip 校验③目标条目内容不符: {label}::{name}", REASON_ZIP_CHECK)


# --------------------------------------------------------------------------
# 8.4 整行重建（一行只重建一次，不过则整行退回英文）
# --------------------------------------------------------------------------


def _line_identity(entry: Mapping[str, object]) -> Tuple[str, str, str]:
    """行身份：`(source_file, group_id, field_path)`。同组多字面量共享这一个键。"""
    return (
        str(entry.get("source_file") or ""),
        str(entry.get("group_id") or ""),
        str(entry.get("field_path") or ""),
    )


def _rebuild_lines(
    verdicts: Sequence[dict], raw_line_of
) -> Tuple[Dict[Tuple[str, str, str], str], List[dict], List[dict]]:
    """按行身份聚组 → 每组**只重建一次** → 行级体检（原行基线差分）→ 三级回退。

    `raw_line_of(entry)` 给出该行**当前整行原文**（`.mcfunction` 取该行，NBT 取字段值）。

    T01 的核心：**体检必须相对原行做差分**，不能只看重建行。原行自己就可能有结构问题
    （真图里作者写坏的 `tellraw` 行确实存在），只判重建行会把每一版译文都判死 ——
    这正是 issue 16/17 的机制（32 条 `syntax_bad` 里 EN / ZH 判定完全相同）。

    ```
    baseline = set(cmd_issue(raw)); after = set(cmd_issue(rebuilt)); fresh = after - baseline
    ① fresh 为空 → 放行写回；after 非空则记 warning H1_CHECKER_MISJUDGE（不改 status）
    ② fresh 非空 → 逐槽单独 check_line 定位真凶槽；真凶槽 → syntax_bad /
                   H1_LINE_BAD_TRANSLATION，其余槽照常写回
    ③ 修补仍失败 → 整行退回 why=H1_LINE_UNLOCALIZED，rejects 行带 baseline_issues
    ```

    返回值第三项是 warning 清单（形状与 `syntax_bad` 相同，只多一个 `why`），由
    `write()` 写进 `rejects.json`；它**不计入** `stats.write.syntax_bad`。
    """
    groups: Dict[Tuple[str, str, str], List[dict]] = {}
    for item in verdicts:
        if _loc_type(item["entry"]) in LINE_LOCS:
            groups.setdefault(_line_identity(item["entry"]), []).append(item)

    rebuilt_lines: Dict[Tuple[str, str, str], str] = {}
    syntax_bad: List[dict] = []
    warnings: List[dict] = []
    for identity in sorted(groups):
        items = groups[identity]
        active = [item for item in items if item["kind"] == "apply"]
        if not active:
            continue
        raw = raw_line_of(active[0]["entry"])
        baseline = set(cmdkit.cmd_issue(raw))
        targets = {str(item["entry"].get("uid")): str(item["target"]) for item in active}
        rebuilt = _rebuilt_line(raw, [item["entry"] for item in items], targets)
        after = set(cmdkit.cmd_issue(rebuilt))
        fresh = after - baseline
        group_id = str(active[0]["entry"].get("group_id"))
        if not fresh:
            # ① 译文没有引入新问题 ⇒ 放行写回（原行自身的缺陷不是这条译文的账）
            rebuilt_lines[identity] = rebuilt
            if after:
                warnings.append(
                    {
                        "group_id": group_id,
                        "entries": [item["entry"] for item in active],
                        "issues": sorted(after),
                        "baseline_issues": sorted(baseline),
                        "why": H1_WHY_MISJUDGE,
                    }
                )
            continue

        # ② 单点修补：逐槽单独体检（其余槽保持原文），只认**该槽自己**新引入的问题
        culprits: List[dict] = []
        isolated: Dict[str, List[str]] = {}
        for item in active:
            uid = str(item["entry"].get("uid"))
            try:
                own = check_line(item["entry"], str(item["target"]), line=raw)
            except ApplyError:
                # 单点自证不成立（slot / 行骨架对不上）⇒ 保守按真凶处理
                own = sorted(fresh)
            isolated[uid] = own
            if own:
                culprits.append(item)
        culprit_uids = {str(item["entry"].get("uid")) for item in culprits}
        innocent = [item for item in active if str(item["entry"].get("uid")) not in culprit_uids]
        repaired = _rebuilt_line(
            raw,
            [item["entry"] for item in items],
            {str(item["entry"].get("uid")): str(item["target"]) for item in innocent},
        )
        repaired_fresh = set(cmdkit.cmd_issue(repaired)) - baseline
        if culprits and not repaired_fresh:
            # 真凶槽已定位：它们整组退回，其余槽照常写回
            if innocent:
                rebuilt_lines[identity] = repaired
            for item in culprits:
                item["kind"] = "syntax_bad"
                item["issues"] = isolated[str(item["entry"].get("uid"))]
            syntax_bad.append(
                {
                    "group_id": group_id,
                    "entries": [item["entry"] for item in culprits],
                    "issues": sorted(fresh),
                    "baseline_issues": sorted(baseline),
                    "why": H1_WHY_BAD_TRANSLATION,
                }
            )
            continue

        # ③ 定位不到真凶槽（多槽相互作用）⇒ 整行退回英文
        #
        # **可达性说明（施工单要求保留三级，故不删；但当前判据下这一档走不到）**：
        # 走 ③ 需要「`fresh` 非空，却没有任何单个槽独自产生 fresh 问题」。实测与推演都
        # 指向它不可达 ——
        #   * 本图 426 条命令载体重建后 `baseline` 全为空（15/17 条放宽后 `cmd_issue` 已
        #     不再误报 M），所以「原文自带问题」这条路进不来；
        #   * 引号槽重建一律**转义**（`rebuild_line`），译文无法靠引号/括号真的破坏结构；
        #   * `Q` / `B` / `K` 三类**不带位置**，谁的译文改动都改变不了它们（原文有就有、
        #     没有就没有）⇒ 单槽差分与原行同值；
        #   * `M` 的位置取「被跟随单元的起点」，只有真正拼接出「紧邻值」的槽才会改变它，
        #     而那种槽单点体检自己就报得出来（落 ②）；
        #   * `JSON:` 判据只要组件位任一改动就可能 fresh，同样单槽即可复现（落 ②）。
        # 结论：保留为**防御性兜底**（判据或 `rebuild_line` 将来放宽转义时它就是最后一道
        # 保护），下一个人不必再为它找用例。
        for item in active:
            item["kind"] = "syntax_bad"
            item["issues"] = sorted(fresh)
        syntax_bad.append(
            {
                "group_id": group_id,
                "entries": [item["entry"] for item in active],
                "issues": sorted(fresh),
                "baseline_issues": sorted(baseline),
                "why": H1_WHY_UNLOCALIZED,
            }
        )
    return rebuilt_lines, syntax_bad, warnings


class Reader:
    """按需读源并按 `source_file` 缓存 region / NBT 树（写回与 verify 共用）。"""
    def __init__(self, source_map: Mapping[str, sources.Source]) -> None:
        self.source_map = dict(source_map)
        self._planes: Dict[str, region.Region] = {}
        self._trees: Dict[str, nbt.Node] = {}
        self._chunk_nodes: Dict[Tuple[str, int], nbt.Node | None] = {}
        self._texts: Dict[str, str] = {}
        self._lines: Dict[str, List[str]] = {}
        self._docs: Dict[str, object] = {}

    def value_of(self, entry: Mapping[str, object]) -> str:
        """该条在**当前源**里的实际值；定位不到抛 `ApplyError`。

        `lang_key` 是唯一的例外：它的译文要写进**同目录的 `zh_cn.*`**，源文件
        （`en_us.*`）永远保持英文，所以「当前值」取目标文件里的那个键。
        """
        rel = str(entry.get("source_file") or "")
        source = self.source_map.get(rel)
        if source is None:
            raise ApplyError(f"entries.json 引用的源文件不在输入中: {rel}")
        loc_type = _loc_type(entry)
        if loc_type == "lang_key":
            return self.lang_value(entry)
        path = str(entry.get("field_path") or "")
        if loc_type == "json_string":
            return self._json_string(source, entry)
        if source.file_kind == "mcfunction":
            return self._text_line_value(source, entry)
        if source.file_kind == "mca":
            index = _chunk_index(entry.get("chunk"))
            if index is None:
                raise ApplyError(f"{rel} 的条目缺少合法 chunk 坐标")
            node = self._chunk_node(source, index)
            if node is None:
                raise ApplyError(f"{rel} 的 chunk {index} 不可解析")
            try:
                return _nbt_value_of(node, entry)
            except nbt.NbtError as exc:
                raise ApplyError(f"{rel} 取不到 {path!r}: {exc}") from exc
        try:
            return _nbt_value_of(self._nbt_node(source), entry)
        except nbt.NbtError as exc:
            raise ApplyError(f"{rel} 取不到 {path!r}: {exc}") from exc

    def _json_string(self, source: sources.Source, entry: Mapping[str, object]) -> str:
        """`json_string`：按 JSON 路径取值（列表元素再叠 `slot`）。"""
        value = _json_value_at(self.json_of(source), str(entry.get("field_path") or ""))
        if isinstance(value, list):
            slot = entry.get("slot")
            if not isinstance(slot, int) or isinstance(slot, bool) or not 0 <= slot < len(value):
                raise ApplyError("JSON 列表的 slot 越界")
            value = value[slot]
        if not isinstance(value, str):
            raise ApplyError(f"JSON 值不是字符串（{type(value).__name__}）")
        return value

    def _text_line_value(self, source: sources.Source, entry: Mapping[str, object]) -> str:
        """`line_key` / `cmd_*` 落在纯文本文件（`.mcfunction`）上：取该行第 `slot` 个字面量。"""
        lines = self.lines_of(source)
        index = _line_index_of(entry)
        if index is None or not 0 <= index < len(lines):
            raise ApplyError(f"{source.rel} 的 line[n] 越界（共 {len(lines)} 行）")
        return _line_literal(entry, lines[index])

    def lang_value(self, entry: Mapping[str, object]) -> str:
        """`lang_key` 的当前值 = 目标 `zh_cn.*` 里该键的值；目标文件不存在 ⇒ `ApplyError`。"""
        loc = entry.get("loc")
        key = str(loc.get("key")) if isinstance(loc, Mapping) else ""
        source = self._source_of(entry)
        raw = self.target_raw(entry)
        if raw is None:
            raise ApplyError(f"目标语言文件尚不存在（{_lang_target_rel(source)}）")
        try:
            mapping = packs.read_back(_lang_source_name(source), raw)
        except packs.LangError as exc:
            raise ApplyError(f"目标语言文件不可解析: {exc}") from exc
        if key not in mapping:
            raise ApplyError(f"目标语言文件里没有键 {key!r}")
        return mapping[key]

    def target_raw(self, entry: Mapping[str, object]) -> bytes | None:
        """该条目标语言文件的现有字节（同目录兄弟文件 / zip 内同名条目）；不存在 ⇒ `None`。"""
        return _lang_target_raw(self._source_of(entry))

    def _source_of(self, entry: Mapping[str, object]) -> sources.Source:
        rel = str(entry.get("source_file") or "")
        source = self.source_map.get(rel)
        if source is None:
            raise ApplyError(f"entries.json 引用的源文件不在输入中: {rel}")
        return source

    def _chunk_node(self, source: sources.Source, index: int) -> nbt.Node | None:
        key = (source.rel, index)
        if key not in self._chunk_nodes:
            plane = self._plane(source)
            chunk = plane.chunks.get(index)
            if chunk is None or chunk.nbt_bytes is None:
                self._chunk_nodes[key] = None
            else:
                self._chunk_nodes[key] = nbt.parse(chunk.nbt_bytes)
        return self._chunk_nodes[key]

    def _plane(self, source: sources.Source) -> region.Region:
        if source.rel not in self._planes:
            self._planes[source.rel] = region.read(source.abs_path)
        return self._planes[source.rel]

    def _nbt_node(self, source: sources.Source) -> nbt.Node:
        if source.rel not in self._trees:
            raw = source.read_bytes()
            data = gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw
            self._trees[source.rel] = nbt.parse(data)
        return self._trees[source.rel]

    # ---- 文本 / JSON 载体（8.4 整行重建与 8.5 patch 用） ----

    def text_of(self, source: sources.Source) -> str:
        """文本载体的原文（`.mcfunction` / `.json` / `.lang`），按 `source_file` 缓存。

        **走 `source.read_bytes()` 而不是 `abs_path.read_text()`**：zip 内条目的
        `abs_path` 是整个归档，直接 `read_text` 会把压缩字节当文本。
        """
        if source.rel not in self._texts:
            self._texts[source.rel] = decode_text(source.read_bytes())
        return self._texts[source.rel]

    def lines_of(self, source: sources.Source) -> List[str]:
        """文本载体的行数组（`splitlines()`，不含行尾换行符）。"""
        if source.rel not in self._lines:
            self._lines[source.rel] = self.text_of(source).splitlines()
        return self._lines[source.rel]

    def json_of(self, source: sources.Source) -> object:
        """JSON 载体的解析结果（`.json` / `.lang`），按 `source_file` 缓存。"""
        if source.rel not in self._docs:
            try:
                self._docs[source.rel] = json.loads(self.text_of(source))
            except json.JSONDecodeError as exc:
                raise ApplyError(f"{source.rel} 不是合法 JSON: {exc}") from exc
        return self._docs[source.rel]

    def plane_of(self, source: sources.Source) -> region.Region:
        """`region.read` 的缓存入口（`check` 的第 4 道闸门按组复用同一份解析结果）。"""
        return self._plane(source)

    def nbt_of(self, source: sources.Source) -> nbt.Node:
        """`.dat` / `level.dat` / `.nbt` 解压后的 NBT 树（缓存入口）。"""
        return self._nbt_node(source)

    def chunk_node(self, source: sources.Source, index: int) -> nbt.Node | None:
        """该 chunk 解析后的 NBT 树，按 `(source.rel, index)` 缓存（6.1 预筛后真正解的就这几个）。

        返回的是**只读模板**：要改值必须先 `nbt.clone()`。第 4 道闸门对同一个文件逐组
        复用同一个 `Reader`，原地改缓存会让后一组读到前一组写过的值。
        """
        return self._chunk_node(source, index)

    def node_of(self, entry: Mapping[str, object]) -> nbt.Node:
        """该条目所在文件的 NBT 树（`mca` 按 `entry["chunk"]` 取 chunk，其余取整棵树）。

        给**只读校验**用的公开入口（`report` 的逐本完整性审计）：`_chunk_node` /
        `_nbt_node` 都是私有的，而 `value_of()` 只回一个字符串、拿不到 `pages` 列表。
        与 `chunk_node()` 同一条纪律：返回**只读模板**，调用方不得原地改。

        `.mcfunction` / `.json` / `.lang` 这些非 NBT 载体 ⇒ `ApplyError`（它们没有 NBT 树）。
        """
        source = self._source_of(entry)
        if source.file_kind == "mca":
            index = _chunk_index(entry.get("chunk"))
            if index is None:
                raise ApplyError(f"{source.rel} 的条目缺少合法 chunk 坐标")
            node = self._chunk_node(source, index)
            if node is None:
                raise ApplyError(f"{source.rel} 的 chunk {index} 不可解析")
            return node
        if source.file_kind in ("nbt", "dat", "level_dat"):
            return self._nbt_node(source)
        raise ApplyError(f"{source.rel} 不是 NBT 载体（{source.file_kind}），没有 NBT 树")


# --------------------------------------------------------------------------
# 8.6 单文件落盘协议
# --------------------------------------------------------------------------


def write_bytes_atomic(path: pathlib.Path, new_bytes: bytes) -> None:
    """同目录临时文件 → `fsync` → 读回比对 → `os.replace` → 再读回比对（8.6）。"""
    target = pathlib.Path(path)
    tmp = target.with_name(target.name + sources.TMP_SUFFIX)
    try:
        try:
            with open(tmp, "wb") as handle:
                handle.write(new_bytes)
                handle.flush()
                os.fsync(handle.fileno())
        except PermissionError as exc:
            raise FileFailure(f"临时文件无法写入（目标目录只读 / 被占用）: {tmp.name}") from exc
        except OSError as exc:
            raise FileFailure(f"临时文件写入失败: {tmp.name}: {exc}") from exc

        if tmp.read_bytes() != new_bytes:
            raise FileFailure(f"临时文件读回与预期不一致: {tmp.name}")
        try:
            os.replace(tmp, target)
        except PermissionError as exc:
            raise FileFailure(f"目标文件被占用（可能为游戏、预览程序或同步工具）: {target.name}") from exc
        except OSError as exc:
            raise FileFailure(f"原子替换失败: {target.name}: {exc}") from exc
        if target.read_bytes() != new_bytes:
            raise FileFailure(f"替换后读回与预期不一致: {target.name}")
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass  # 残留 tmp 不会被 `scan` 当输入（sources 已跳过）


# --------------------------------------------------------------------------
# 单文件计划（内存里算完，不落盘）
# --------------------------------------------------------------------------


def _verdicts_of(
    entries_list: Iterable[Mapping[str, object]], reader_value
) -> List[dict]:
    """逐条判 `apply` / `equal` / `mismatch` / `toolong`（不碰树）。"""
    verdicts: List[dict] = []
    for entry in entries_list:
        try:
            current = reader_value(entry)
        except ApplyError:
            verdicts.append({"entry": entry, "kind": "mismatch", "current": None, "target": None})
            continue
        try:
            target = apply_one(entry, current)
        except RefMismatch:
            verdicts.append({"entry": entry, "kind": "mismatch", "current": current, "target": None})
            continue
        if target is None:
            verdicts.append({"entry": entry, "kind": "equal", "current": current, "target": None})
            continue
        if len(nbt._encode_modified(target)) > nbt.MAX_STRING_BYTES:  # noqa: SLF001
            verdicts.append(
                {
                    "entry": entry,
                    "kind": "toolong",
                    "current": current,
                    "target": target,
                    "detail": (
                        f"译文编码后 {len(nbt._encode_modified(target))} 字节"
                        f" > {nbt.MAX_STRING_BYTES}"
                    ),
                }
            )
            continue
        verdicts.append({"entry": entry, "kind": "apply", "current": current, "target": target})
    return verdicts


def _drop_blocked_groups(verdicts: List[dict]) -> set:
    """8.2 末句：`NBT_LEN` 命中 ⇒ **该条所在组整组不写**（其它条保持 `accepted`）。"""
    blocked = {
        str(item["entry"]["group_id"]) for item in verdicts if item["kind"] == "toolong"
    }
    for item in verdicts:
        if item["kind"] in ("apply", "equal") and str(item["entry"]["group_id"]) in blocked:
            item["kind"] = "group_blocked"
    return blocked


def plan_file(
    source: sources.Source,
    file_entries: List[dict],
    reader: "Reader | None" = None,
    vanilla_keys: Iterable[str] | None = None,
) -> dict:
    """算出该文件的完整新字节与逐条去向（**不落盘**）。

    `reader` 可选：传入时复用其 `region` / NBT / 文本缓存（`check` 的第 4 道闸门按组
    反复调本函数，靠它避免把同一个 region 解析 N 遍）。

    分派按**载体**而不是按扩展名：`.json` 既可能是语言文件也可能不是，`.lang`
    与 `.properties` 都映射到 `file_kind == "lang"`，只有 `loc.type == "lang_key"`
    能确定「这条走 8.5 的 `zh_cn.*` 生成路径」。
    """
    if any(_loc_type(entry) == "lang_key" for entry in file_entries):
        # 语言文件**不写源文件**：它的 `writes` 指向同目录的 `zh_cn.*`，由 plan_lang_file 给
        return plan_lang_file(source, file_entries, reader, vanilla_keys)
    plan = _plan_single(source, file_entries, reader)
    plan["writes"] = (
        [(source.rel, plan["new_bytes"])] if plan["new_bytes"] != plan["old_bytes"] else []
    )
    return plan


def _plan_single(
    source: sources.Source, file_entries: List[dict], reader: "Reader | None" = None
) -> dict:
    """按文件种类分派到具体的重建器（分派逻辑见 `plan_file` 的 docstring）。"""
    if source.file_kind == "mca":
        return plan_mca(source, file_entries, reader)
    if source.file_kind in ("level_dat", "nbt", "dat"):
        return plan_nbt(source, file_entries, reader)
    if source.file_kind == "mcfunction":
        return plan_text(source, file_entries, reader)
    return plan_json(source, file_entries, reader)


def plan_container(container: pathlib.Path, member_plans: Sequence[dict]) -> dict:
    """8.1：把若干条 zip 成员的变更整包重打包成一个归档级计划。

    非目标条目连 `ZipInfo` 原样带回；成员计划里的 `writes` 若指向归档里**原本不存在**
    的条目（典型：新建 `zh_cn.json`），按新增条目补写在末尾、时间戳固定。
    三条校验不过 ⇒ `FileFailure(ZIP_CHECK)`，原归档保持完好。
    """
    archive = pathlib.Path(container)
    old_bytes = archive.read_bytes()
    label = archive.name
    existing = set(_zip_names(archive))

    changes: Dict[str, bytes] = {}
    creates: Dict[str, bytes] = {}
    applied: List[dict] = []
    equal: List[dict] = []
    verdicts: List[dict] = []
    syntax_bad: List[dict] = []
    warnings: List[dict] = []
    chunk_rejects: List[dict] = []
    lang_summaries: List[dict] = []
    member_rels: Dict[str, str] = {}
    for plan in member_plans:
        applied.extend(plan["applied"])
        equal.extend(plan["equal"])
        verdicts.extend(plan["verdicts"])
        syntax_bad.extend(plan.get("syntax_bad", []))
        warnings.extend(plan.get("warnings", []))
        chunk_rejects.extend(plan.get("chunk_rejects", []))
        lang_summaries.extend(plan.get("langs", []))
        for rel, blob in plan.get("writes", []):
            name = str(rel).rsplit("::", 1)[-1]
            member_rels[name] = str(rel)
            if name in existing:
                changes[name] = blob
            else:
                creates[name] = blob

    new_bytes = old_bytes
    if changes or creates:
        new_bytes = _zip_repack(archive, changes, creates)

    return {
        "source_file": (member_plans[0]["source_file"].rsplit("::", 1)[0] if member_plans else label),
        "old_bytes": old_bytes,
        "new_bytes": new_bytes,
        "applied": applied,
        "equal": equal,
        "verdicts": verdicts,
        "chunk_rejects": chunk_rejects,
        "syntax_bad": syntax_bad,
        "warnings": warnings,
        "writes": [],
        "langs": lang_summaries,
        "members": member_rels,
    }


def plan_mca(
    source: sources.Source, file_entries: List[dict], reader: "Reader | None" = None
) -> dict:
    """`.mca`：同一 chunk 的变更合并到一棵树、只 `dump` 一次、只 `rebuild` 一次。

    解析结果走 `reader.chunk_node()` 缓存（按 `(source.rel, chunk)`）：同一 chunk 的 N 组
    只解析一次（第 4 道闸门逐组调用本函数，否则每组都要重解一遍同一个 chunk）。
    缓存是只读模板，写回前一律 `nbt.clone()` 出工作副本。
    """
    plane = reader.plane_of(source) if reader is not None else region.read(source.abs_path)
    nodes: Dict[int, nbt.Node | None] = {}

    def node_of(index: int) -> nbt.Node | None:
        """该 chunk 的**只读**解析树（有 `reader` 时与闸门、与其它组共享同一份）。"""
        if index not in nodes:
            if reader is not None:
                nodes[index] = reader.chunk_node(source, index)
            else:
                chunk = plane.chunks[index]
                nodes[index] = None if chunk.nbt_bytes is None else nbt.parse(chunk.nbt_bytes)
        return nodes[index]

    def value_of(entry: Mapping[str, object]) -> str:
        index = _chunk_index(entry.get("chunk"))
        if index is None or index not in plane.chunks:
            raise ApplyError("chunk 坐标不合法或不在该 region 内")
        node = node_of(index)
        if node is None:
            raise ApplyError(f"chunk {index} 不可解析")
        return _nbt_value_of(node, entry)

    verdicts = _verdicts_of(file_entries, value_of)

    def raw_line_of(entry: Mapping[str, object]) -> str:
        """行载体的**当前整行原文**：`Command` / `command` 字段里存的就是整行（8.4）。"""
        index = _chunk_index(entry.get("chunk"))
        node = node_of(index) if index is not None else None
        if node is None:
            raise ApplyError("行载体的 chunk 不可解析")
        return _string_at(node, str(entry.get("field_path") or ""))

    _drop_blocked_groups(verdicts)
    rebuilt_lines, syntax_bad, line_warnings = _rebuild_lines(verdicts, raw_line_of)

    chunk_of = {id(item): _chunk_index(item["entry"].get("chunk")) for item in verdicts}
    applied: List[dict] = []
    changed: Dict[int, bytes] = {}
    for index in sorted(nodes):
        base = nodes[index]
        if base is None:
            continue
        targets = [
            item
            for item in verdicts
            if chunk_of[id(item)] == index and item["kind"] == "apply"
        ]
        if not targets:
            continue
        # 只克隆要改的那一份：`base` 是缓存模板（或本次独立解析的树），都不能原地改
        node = nbt.clone(base)
        # D40：普通字段逐条写、书页整本重建（`_write_node` 一次分派，两处调用点同源）。
        done, refused = _write_node(node, targets, rebuilt_lines)
        if refused:
            # 整本超容 ⇒ 该组其余条目也不写（8.2 整组不写）；主循环后统一翻状态
            _drop_blocked_groups(verdicts)
        if done:
            applied.extend(done)
            changed[index] = nbt.dump(node)
    # `equal` 在写回阶段**之后**才收口：整本超容会把同组的 `equal` 条目一起翻成
    # `group_blocked`，先收会把「没写进去的」算成「已相等」。
    equal: List[dict] = [item for item in verdicts if item["kind"] == "equal"]

    chunk_rejects: List[dict] = []
    old_bytes = source.read_bytes()
    if not changed:
        return {
            "source_file": source.rel,
            "old_bytes": old_bytes,
            "new_bytes": old_bytes,
            "applied": applied,
            "equal": equal,
            "verdicts": verdicts,
            "chunk_rejects": chunk_rejects,
            "syntax_bad": syntax_bad,
            "warnings": line_warnings,
            "writes": [],
        }
    while True:
        try:
            new_bytes = region.rebuild(plane, changed)
            break
        except region.OversizedChunk as exc:
            # 8.3：chunk 级拒收。剔除该 chunk 的全部参与条目后重压复验，源里该 chunk 原样保留
            victims = [
                item
                for item in applied
                if _chunk_index(item["entry"].get("chunk")) == exc.index
            ]
            chunk_rejects.append(
                {
                    "chunk": exc.index,
                    "sectors": exc.sectors,
                    "entries": [item["entry"] for item in victims],
                    "group_id": str(victims[0]["entry"]["group_id"]) if victims else "",
                }
            )
            applied = [item for item in applied if item not in victims]
            changed.pop(exc.index, None)
            if not changed:
                new_bytes = old_bytes
                break

    return {
        "source_file": source.rel,
        "old_bytes": old_bytes,
        "new_bytes": new_bytes,
        "applied": applied,
        "equal": equal,
        "verdicts": verdicts,
        "chunk_rejects": chunk_rejects,
        "syntax_bad": syntax_bad,
        "warnings": line_warnings,
        "writes": [],
    }


def _field_writes(
    targets: Sequence[dict],
    rebuilt_lines: Mapping[Tuple[str, str, str], str],
) -> Dict[str, str]:
    """`field_path -> 应写入的字符串`（同一个字段只写一次，8.4「不得逐条重建整行」）。

    行载体写的是**整行重建结果**；`json_string` / `nbt_path` 写的是裸字符串值。
    """
    writes: Dict[str, str] = {}
    for item in targets:
        entry = item["entry"]
        path = str(entry.get("field_path") or "")
        if _loc_type(entry) in LINE_LOCS:
            writes[path] = rebuilt_lines[_line_identity(entry)]
        else:
            writes[path] = str(item["target"])
    return writes


def plan_nbt(
    source: sources.Source, file_entries: List[dict], reader: "Reader | None" = None
) -> dict:
    """`.dat` / `level.dat` / `.nbt`：gunzip → 改值 → `dump` → gzip(9, mtime=0)。

    有 `reader` 时解析树来自 `reader.nbt_of()` 缓存，改值前先 `nbt.clone()`：缓存是只读
    模板，同文件的下一次调用（闸门逐组自检）必须仍看到源里的原值。
    """
    raw = source.read_bytes()
    base = (
        reader.nbt_of(source)
        if reader is not None
        else nbt.parse(gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)
    )

    verdicts = _verdicts_of(file_entries, lambda entry: _nbt_value_of(base, entry))

    def raw_line_of(entry: Mapping[str, object]) -> str:
        """行载体的当前整行原文（NBT 字段里存的就是整行，8.4）。"""
        return _string_at(base, str(entry.get("field_path") or ""))

    _drop_blocked_groups(verdicts)
    rebuilt_lines, syntax_bad, line_warnings = _rebuild_lines(verdicts, raw_line_of)

    applies = [item for item in verdicts if item["kind"] == "apply"]
    # 没有 apply 就不克隆（大 `level.dat` 克隆一次也不便宜）
    node = nbt.clone(base) if applies else base
    # D40：书页整本重建（会插溢出页），普通字段逐条 `set_str` —— 同一处分派。
    applied: List[dict] = []
    if applies:
        applied, refused = _write_node(node, applies, rebuilt_lines)
        if refused:
            _drop_blocked_groups(verdicts)
    # `equal` 在写回阶段之后才收口（整本超容会把同组的 `equal` 一起翻成 group_blocked）
    equal: List[dict] = [item for item in verdicts if item["kind"] == "equal"]
    new_bytes = gzip.compress(nbt.dump(node), 9, mtime=0) if applied else raw
    return {
        "source_file": source.rel,
        "old_bytes": raw,
        "new_bytes": new_bytes,
        "applied": applied,
        "equal": equal,
        "verdicts": verdicts,
        "chunk_rejects": [],
        "syntax_bad": syntax_bad,
        "warnings": line_warnings,
        "writes": [],
    }


# --------------------------------------------------------------------------
# 8.4 整行重建载体（`.mcfunction`）与 JSON 载体
# --------------------------------------------------------------------------


def check_line(
    entry: Mapping[str, object], new_value: str, *, line: str | None = None
) -> List[str]:
    """8.4 单点行级体检（**原行基线差分**口径）：只返回该槽**新引入**的问题。

    * `loc.type` 属 `LINE_LOCS`（`line_key` / `cmd_component` / `cmd_snbt`）⇒ 真判；
    * 其余（`nbt_path` / `json_string` / `lang_key`）⇒ 返回 `[]`。
      **这是判据本身，不是占位**：这三类载体写的是**裸字符串字段**（NBT 字符串 /
      JSON 字符串值 / 语言表条目），它不属于任何命令行，没有引号、括号、逗号可言，
      `cmd_issue` 对它们没有可判的结构。

    `line` 为整行原文。单条 `Entry` 拿不到同组其它条目的原文与整行骨架，因此
    写回侧（`plan_text`）必须显式传入；缺参时抛 `ApplyError` 而不是猜一个行为。

    **基线差分（T01）**：先把原行自己的体检结果当基线，只把「换了这个槽之后**新增**的
    问题」算到这条译文头上。否则原行本来就有的结构问题（作者写坏的行）会让每一版译文
    都被判死。整行级的同一口径在 `_rebuild_lines()`。
    """
    if _loc_type(entry) not in LINE_LOCS:
        return []
    if line is None:
        raise ApplyError(
            "行级体检需要整行原文：单条 Entry 无法自证整行，请由 plan_text / 调用方传 line="
        )
    texts = [literal["text"] for literal in cmdkit.scan_line(line)["literals"]]
    slot = entry.get("slot")
    if not isinstance(slot, int) or isinstance(slot, bool) or not 0 <= slot < len(texts):
        raise ApplyError(f"slot {slot!r} 超出该行字面量范围（{len(texts)} 条）")
    baseline = set(cmdkit.cmd_issue(line))
    texts[slot] = new_value
    after = cmdkit.cmd_issue(cmdkit.rebuild_line(line, texts))
    return [item for item in after if item not in baseline]


def _rebuilt_line(
    line: str, group: Sequence[Mapping[str, object]], targets: Mapping[str, str]
) -> str:
    """按组一次性重建整行（8.4：**不得逐条重建**，后写会覆盖先写）。"""
    texts = [literal["text"] for literal in cmdkit.scan_line(line)["literals"]]
    for entry in group:
        slot = entry.get("slot")
        uid = str(entry.get("uid"))
        if isinstance(slot, int) and not isinstance(slot, bool) and 0 <= slot < len(texts):
            if uid in targets:
                texts[slot] = targets[uid]
    return cmdkit.rebuild_line(line, texts)


def plan_text(
    source: sources.Source, file_entries: List[dict], reader: "Reader | None" = None
) -> dict:
    """`.mcfunction`：按行聚合 → 一次重建整行 → 行级体检 → 通过则整行替换。

    整行重建与体检只在 `_rebuild_lines` 里实现一份（`.mca` / `.dat` 的 `cmd_*` 共用同
    一条路径），本函数只负责「把重建好的行放回文本」。
    """
    raw = source.read_bytes()
    text = reader.text_of(source) if reader is not None else decode_text(raw)
    lines = text.splitlines()
    # 行尾换行符沿用原文件：`splitlines()` 会把它吃掉，拼回去时必须用原来那一种。
    # 否则「一行都没改」也会把 CRLF 全换成 LF —— 那是静默重排 `Source`，违反 I11。
    newline = "\r\n" if "\r\n" in text else "\n"
    trailing = newline if text.endswith(("\n", "\r\n")) else ""
    new_lines = list(lines)

    verdicts: List[dict] = []
    equal: List[dict] = []

    by_line: Dict[int, List[dict]] = {}
    for entry in file_entries:
        index = _line_index_of(entry)
        if index is None or not 0 <= index < len(lines):
            verdicts.append({"entry": entry, "kind": "mismatch", "current": None, "target": None})
            continue
        by_line.setdefault(index, []).append(entry)

    for line_no in sorted(by_line):
        current = [literal["text"] for literal in cmdkit.scan_line(lines[line_no])["literals"]]
        for entry in by_line[line_no]:
            slot = entry.get("slot")
            if not isinstance(slot, int) or isinstance(slot, bool) or not 0 <= slot < len(current):
                verdicts.append({"entry": entry, "kind": "mismatch", "current": None, "target": None})
                continue
            try:
                target = apply_one(entry, current[slot])
            except RefMismatch:
                verdicts.append(
                    {"entry": entry, "kind": "mismatch", "current": current[slot], "target": None}
                )
                continue
            if target is None:
                item = {"entry": entry, "kind": "equal", "current": current[slot], "target": None}
                verdicts.append(item)
                equal.append(item)
                continue
            if len(nbt._encode_modified(target)) > nbt.MAX_STRING_BYTES:  # noqa: SLF001
                verdicts.append(
                    {
                        "entry": entry,
                        "kind": "toolong",
                        "current": current[slot],
                        "target": target,
                        "detail": (
                            f"译文编码后 {len(nbt._encode_modified(target))} 字节"
                            f" > {nbt.MAX_STRING_BYTES}"
                        ),
                    }
                )
                continue
            verdicts.append(
                {"entry": entry, "kind": "apply", "current": current[slot], "target": target}
            )

    _drop_blocked_groups(verdicts)

    def raw_line_of(entry: Mapping[str, object]) -> str:
        index = _line_index_of(entry)
        if index is None or not 0 <= index < len(lines):
            raise ApplyError("行载体的 line[n] 越界")
        return lines[index]

    rebuilt_lines, syntax_bad, line_warnings = _rebuild_lines(verdicts, raw_line_of)

    applied: List[dict] = []
    for item in verdicts:
        if item["kind"] != "apply":
            continue
        line_no = _line_index_of(item["entry"])
        if line_no is None:  # pragma: no cover - 上面已保证行号合法
            continue
        new_lines[line_no] = rebuilt_lines[_line_identity(item["entry"])]
        applied.append(item)

    new_bytes = encode_text(raw, newline.join(new_lines) + trailing)
    old_bytes = raw
    return {
        "source_file": source.rel,
        "old_bytes": old_bytes,
        "new_bytes": new_bytes,
        "applied": applied,
        "equal": equal,
        "verdicts": verdicts,
        "chunk_rejects": [],
        "syntax_bad": syntax_bad,
        "warnings": line_warnings,
        "writes": [],
        "lines": {
            line_no: (lines[line_no], new_lines[line_no])
            for line_no in sorted(by_line)
        },
    }


def _json_value_at(document: object, path: str) -> object:
    """按 `field_path` 在 JSON 里定位（`a.b[0].c` 与整体键名两种写法都试）。"""
    if not path:
        raise ApplyError("JSON 载体缺少 field_path")
    candidates = [path, path.replace("[]", "")]
    for candidate in candidates:
        cursor: object = document
        ok = True
        for token in re.split(r"\.", candidate):
            if not token:
                continue
            name, _, indexes = token.partition("[")
            if name:
                if not isinstance(cursor, Mapping) or name not in cursor:
                    ok = False
                    break
                cursor = cursor[name]
            if indexes:
                for piece in indexes.rstrip("]").split("]["):
                    if not piece.isdigit():
                        ok = False
                        break
                    index = int(piece)
                    if not isinstance(cursor, list) or not 0 <= index < len(cursor):
                        ok = False
                        break
                    cursor = cursor[index]
                if not ok:
                    break
        if ok:
            return cursor
    raise ApplyError(f"JSON 里定位不到 {path!r}")


def _json_set(document: object, path: str, value: str) -> None:
    """按 `field_path` 把 `value` 写进已解析的 JSON。

    取值与写值走**同一套路径 token 规则**（与 `_json_value_at` 一致），所以「定位到的
    位置」与「写回的位置」不可能错位 —— 8.4 禁止字符偏移 splice 的同一理由在 JSON 上
    成立：重新序列化后字节位置全变，偏移必然过期。
    """
    tokens = [token for token in re.split(r"\.", path) if token]
    if not tokens:
        raise ApplyError("JSON 载体缺少可用的 field_path")
    cursor: object = document
    for position, token in enumerate(tokens):
        name, _, indexes = token.partition("[")
        last = position == len(tokens) - 1
        if name:
            if not isinstance(cursor, dict) or name not in cursor:
                raise ApplyError(f"JSON 里定位不到 {path!r}")
            if last and not indexes:
                cursor[name] = value
                return
            cursor = cursor[name]
        if indexes:
            pieces = indexes.rstrip("]").split("][")
            if not all(piece.isdigit() for piece in pieces):
                raise ApplyError(f"JSON 路径下标不合法: {path!r}")
            for step, piece in enumerate(pieces):
                index = int(piece)
                if not isinstance(cursor, list) or not 0 <= index < len(cursor):
                    raise ApplyError(f"JSON 路径下标越界: {path!r}")
                if last and step == len(pieces) - 1:
                    cursor[index] = value
                    return
                cursor = cursor[index]
    raise ApplyError(f"JSON 里定位不到 {path!r}")


def _json_style(text: str) -> Tuple[int, str]:
    """沿用原文件的缩进宽度与末尾换行（8.1 同口径：风格不改，只改值）。"""
    indent = 2
    match = re.search(r"\n([ \t]+)\S", text)
    if match:
        indent = len(match.group(1))
    trailing = "\n" if text.endswith("\n") else ""
    return indent, trailing


def plan_json(
    source: sources.Source, file_entries: List[dict], reader: "Reader | None" = None
) -> dict:
    """`.json`：按 `field_path` 定位字符串值 → 改值 → 重新序列化整份文档（8.1）。

    **不做字符偏移 splice**：JSON 重新序列化后字节位置全变，偏移必然过期；整份文档
    重新 `dumps` 才能保证「只有目标值变、兄弟字段的值不变」。缩进与末尾换行沿用原
    文件（`_json_style`），中文直接写（`ensure_ascii=False`）。
    """
    raw = source.read_bytes()
    text = reader.text_of(source) if reader is not None else decode_text(raw)
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ApplyError(f"{source.rel} 不是合法 JSON: {exc}") from exc

    def value_of(entry: Mapping[str, object]) -> str:
        value = _json_value_at(document, str(entry.get("field_path") or ""))
        if isinstance(value, list):
            slot = entry.get("slot")
            if not isinstance(slot, int) or isinstance(slot, bool) or not 0 <= slot < len(value):
                raise ApplyError("JSON 列表的 slot 越界")
            value = value[slot]
        if not isinstance(value, str):
            raise ApplyError(f"JSON 值不是字符串（{type(value).__name__}）")
        return value

    verdicts = _verdicts_of(file_entries, value_of)
    _drop_blocked_groups(verdicts)
    equal = [item for item in verdicts if item["kind"] == "equal"]
    applied = [item for item in verdicts if item["kind"] == "apply"]

    new_bytes = raw
    if applied:
        working = json.loads(text)  # 独立副本：`document` 可能是 reader 的只读缓存
        for item in applied:
            entry = item["entry"]
            _json_set(working, str(entry.get("field_path") or ""), str(item["target"]))
        indent, trailing = _json_style(text)
        new_bytes = encode_text(
            raw, json.dumps(working, ensure_ascii=False, indent=indent) + trailing
        )

    return {
        "source_file": source.rel,
        "old_bytes": raw,
        "new_bytes": new_bytes,
        "applied": applied,
        "equal": equal,
        "verdicts": verdicts,
        "chunk_rejects": [],
        "syntax_bad": [],
        "writes": [],
    }


def plan_lang_file(
    source: sources.Source,
    file_entries: List[dict],
    reader: "Reader | None" = None,
    vanilla_keys: Iterable[str] | None = None,
) -> dict:
    """`lang_key`（8.5）：算出目标 `zh_cn.*` 的完整新字节（**不写源文件**）。

    `translations` 只取本次 `apply` 的键；合并规则全部交给 `packs.plan_lang`
    （只补缺失键 / 不覆盖已有 `zh_cn` / 不删现有键 / `FORCED` 三键）。目标文件原本
    不存在时，新文件经 `creates` 返回，由 `run` 落盘（zip 内条目由 `plan_container`
    作为新条目补写）。
    """
    target_name = _lang_target_name(source)
    source_raw = source.read_bytes()
    try:
        current_map = packs.parse(_lang_source_name(source), source_raw)
    except packs.LangError as exc:
        raise ApplyError(f"{source.rel} 不是合法语言文件: {exc}") from exc

    def value_of(entry: Mapping[str, object]) -> str:
        loc = entry.get("loc")
        key = str(loc.get("key")) if isinstance(loc, Mapping) else ""
        if key not in current_map:
            raise ApplyError(f"源语言文件里没有键 {key!r}")
        return current_map[key]

    verdicts = _verdicts_of(file_entries, value_of)
    _drop_blocked_groups(verdicts)

    translations: Dict[str, str] = {}
    for item in verdicts:
        if item["kind"] != "apply":
            continue
        loc = item["entry"].get("loc")
        key = str(loc.get("key")) if isinstance(loc, Mapping) else ""
        translations[key] = str(item["target"])

    target_raw = _lang_target_raw(source) if file_entries else None
    # D30：判为原版的键（`scope:vanilla`）没有译文，**不得进新建的目标文件** ——
    # 以源文件为模板会把英文抄进 `zh_cn.*`，那比不写更差（8.5 交付目标）。
    # 这些条目是 `skipped`，不参与本次写回、因此不在 `file_entries` 里，
    # 由 `run` 按 `source_file` 预先汇总后传进来。
    omit = {str(key) for key in (vanilla_keys or ())}
    omit.update(
        str(entry["loc"].get("key"))
        for entry in file_entries
        if isinstance(entry.get("loc"), Mapping)
        and str(entry.get("why") or "") == "scope:vanilla"
    )
    plan = packs.plan_lang(
        _lang_source_name(source),
        source_raw,
        translations,
        target_raw=target_raw,
        target_name=target_name,
        omit_keys=omit,
    )

    kept = set(plan["skipped_existing"])
    same = set(plan["equal"])
    applied: List[dict] = []
    equal: List[dict] = []
    for item in verdicts:
        if item["kind"] != "apply":
            continue
        loc = item["entry"].get("loc")
        key = str(loc.get("key")) if isinstance(loc, Mapping) else ""
        if key in kept:
            # 8.5：已有非空 `zh_cn` 值一律不覆盖 ⇒ 该条保持 accepted，不算写入
            item["kind"] = "skipped_existing"
            item["detail"] = "目标语言文件里该键已有非空译文，按 8.5 不覆盖"
            continue
        if key in same:
            item["kind"] = "equal"
            item["target"] = None
            equal.append(item)
            continue
        applied.append(item)

    creates: List[Tuple[str, bytes]] = []
    if plan["created"]:
        creates.append((target_name, plan["new_bytes"]))
    changed = target_raw is None or plan["new_bytes"] != target_raw
    target_rel = _lang_target_rel(source)
    return {
        "source_file": source.rel,
        "old_bytes": target_raw if target_raw is not None else b"",
        "new_bytes": plan["new_bytes"],
        "applied": applied,
        "equal": equal,
        "verdicts": verdicts,
        "chunk_rejects": [],
        "syntax_bad": [],
        # 语言文件写的是**目标文件**：`writes` 用目标 `zh_cn.*` 的 rel，不是源文件
        "writes": [(target_rel, plan["new_bytes"])] if changed else [],
        "creates": creates,
        "langs": [
            {
                "target_name": target_name,
                "target_rel": _lang_target_rel(source),
                "created": plan["created"],
                "forced": list(plan["forced"]),
                "skipped_existing": sorted(kept),
                "keys_total": plan["keys_total"],
            }
        ],
    }


# --------------------------------------------------------------------------
# 阶段入口
# --------------------------------------------------------------------------


def _reject_row(entry: Mapping[str, object], rule: str, reason: str) -> dict:
    return {
        "uid": str(entry.get("uid")),
        "group_id": str(entry.get("group_id")),
        "original": entry.get("original"),
        "translation": entry.get("translation"),
        "rule": rule,
        "reason": reason,
        "stage": REJECT_STAGE,
    }


def _chunk_reject_row(summary: Mapping[str, object]) -> dict:
    victims = list(summary["entries"])
    return {
        "uid": [str(item.get("uid")) for item in victims],
        "group_id": str(summary["group_id"]),
        "original": victims[0].get("original") if victims else "",
        "translation": victims[0].get("translation") if victims else None,
        "rule": RULE_CHUNK_SECTORS,
        "reason": (
            f"chunk 索引 {summary['chunk']} 压缩后 {summary['sectors']} 扇区"
            f" > {region.MAX_SECTORS}"
        ),
        "stage": REJECT_STAGE,
    }


def _line_reject_row(summary: Mapping[str, object]) -> dict:
    """8.4 行级体检：按**组**写一条 `rule = H1_LINE`（`uid` 为 `list[str]`）。

    `why` 区分 T01 的三档（`apply._rebuild_lines` 的原行基线差分）：

    * `H1_LINE_BAD_TRANSLATION` —— 译文自己把结构弄坏了（已定位到真凶槽）
    * `H1_LINE_UNLOCALIZED`     —— 定位不到真凶槽 ⇒ 整行退回英文
    * `H1_CHECKER_MISJUDGE`     —— 原行本来就有同样的结构问题 ⇒ **已放行写回**，
                                   这条只是留痕（所以它不该被当成失败来读）

    `baseline_issues` 是**原行自己**的体检结果，写进去是为了复盘时一眼看出
    「这些问题不是这一版译文带来的」。
    """
    victims = list(summary["entries"])  # type: ignore[arg-type]
    issues = list(summary["issues"])  # type: ignore[arg-type]
    why = str(summary.get("why") or RULE_H1_LINE)
    detail = " / ".join(str(item) for item in issues)
    if why == H1_WHY_MISJUDGE:
        reason = f"行级体检问题在原文中已存在（非本次译文引入），已放行写回：{detail}"
    elif why == H1_WHY_BAD_TRANSLATION:
        reason = f"译文引入结构问题，这些槽退回英文（同组其余槽照常写回）：{detail}"
    else:
        reason = f"行级体检不过且定位不到具体槽，整行退回英文：{detail}"
    row = {
        "uid": [str(item.get("uid")) for item in victims],
        "group_id": str(summary["group_id"]),
        "original": victims[0].get("original") if victims else "",
        "translation": victims[0].get("translation") if victims else None,
        "rule": RULE_H1_LINE,
        "why": why,
        "reason": reason,
        "stage": REJECT_STAGE,
    }
    baseline = [str(item) for item in (summary.get("baseline_issues") or [])]
    if baseline:
        row["baseline_issues"] = baseline
    return row


def _plan_path(plan: Mapping[str, object], source_map: Mapping[str, sources.Source]) -> pathlib.Path:
    """该计划要替换的**落盘单元**的绝对路径。

    目录文件就是文件自身；zip 成员计划的目标是**整个归档**（8.1 整包重打包）。
    """
    rel = str(plan.get("source_file") or "")
    source = source_map.get(rel)
    if source is not None:
        return source.abs_path
    prefix = f"{rel}::"
    for key, item in source_map.items():
        if key.startswith(prefix) and item.container is not None:
            return pathlib.Path(item.container)
    raise ApplyError(f"定位不到 {rel} 的落盘路径")


def _plan_writes(
    plan: Mapping[str, object], root: str, source_map: Mapping[str, sources.Source]
) -> List[Tuple[pathlib.Path, bytes, str]]:
    """该计划要落盘的 `(绝对路径, 字节, 显示名)` 清单。

    zip 容器计划写的是**整个归档**（8.1 整包重打包）；其它计划写 `writes` 里列出的
    文件（语言文件写的是目标 `zh_cn.*`，不是源文件）。
    """
    if "members" in plan:  # plan_container 的产物
        if plan["new_bytes"] == plan["old_bytes"]:
            return []
        return [(_plan_path(plan, source_map), plan["new_bytes"], str(plan["source_file"]))]
    return [
        (pathlib.Path(root) / str(rel), blob, str(rel))
        for rel, blob in plan.get("writes", [])
    ]


def _load_stats(path: pathlib.Path) -> dict:
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _refused_counts() -> dict:
    """P0-1 整轮拒绝时的计数：**全零**，键集合与正常返回完全一致。

    键集合一致是有意的：调用方（`cli` / 测试 / `report.md`）不必为「被拒绝」分叉一套
    分支，读到 0 就是 0，真相在那段 message 里。
    """
    return {
        "written": 0,
        "accepted_noop": 0,
        "ref_mismatch": 0,
        "syntax_bad": 0,
        "capacity_rejected": 0,
        "protected_skipped": 0,
        "file_failed": 0,
        "files_replaced": 0,
        "cleared_slots": 0,
        "lang_created": 0,
        "lang_kept_existing": 0,
    }


def _refuse_if_save_changed(
    root: str, out_dir: pathlib.Path, dry_run: bool, messages: List[str]
) -> dict | None:
    """P0-1：**动第一个文件之前**比一次存档指纹；不一致就整轮拒绝（返回结果字典）。

    这是 `check` 第 0 道的写回侧孪生：同一份 `fingerprint.drift()` 口径、同一段文案
    （`fingerprint.describe()`），只是这次的意义更硬 —— 一边是「别往下走」，另一边是
    「一个字节都不许写」。

    为什么值得单独拦：`write` 内部对每条都有 `ref_current` 三重验收，存档被改写时它会
    逐条报 `ref_mismatch`，**但那时前面的文件已经 `os.replace` 过了**（8.6 的单文件事务
    只管一个文件）。真事故里 1,159 条 `ref 不符` 就是这么来的：一份掺了半截译文的存档，
    谁也说不清哪几个文件是干净的。所以在第一个字节之前一次性拦住。

    `dry_run=True` 只报告不落盘（3.6：一个字节不落），但结论同样给 `ok=False` ——
    「会拒绝」和「已拒绝」是同一件事的两面，只是没有人真的被改动。

    指纹**缺失**（老产物）⇒ 放行，但加一条 message：这道检测本该在却不在，用户有权知道。
    """
    state = fingerprint.drift(root, out_dir)
    if state["status"] == fingerprint.STATUS_MISSING:
        # 放行 —— 旧产物必须还能 write，但**必须说出来**：静默放行等于这道前置检测不存在。
        messages.append(f"{fingerprint.missing_note()}。本次照常 write：旧产物不该被这条拦住")
        return None
    if state["status"] != fingerprint.STATUS_DRIFT:
        return None
    messages.extend(fingerprint.describe(state["report"]))
    messages.append(
        ("[dry-run] " if dry_run else "")
        + "write 已拒绝，存档未被改动：扫描之后这份存档被改写过（大概率是开过游戏）。"
        "请先关闭游戏，重跑 scan 后再 write —— 已译内容在 cache.sqlite 里，重扫后自动复用"
    )
    return {
        "ok": False,
        "out_dir": str(out_dir),
        "counts": _refused_counts(),
        "messages": messages,
    }


def _refresh_fingerprint(
    root: str, out_dir: pathlib.Path, replaced_files: Sequence[str], messages: List[str]
) -> None:
    """写回成功后把指纹刷到 `stage="written"`（否则下一次 `write` 会被自己拦住）。

    两个不刷新的分支，各有理由：

    * `replaced_files` 为空（全部 `equal`，一个字节没改）⇒ 扫描时那份快照**仍然成立**，
      刷新只会白白丢掉「之后又被改过」这条信息；
    * 有文件失败（`halted`）⇒ 存档处在「一半新一半旧」的状态，此时刷新等于把这份混血
      快照当成基线。保持 `scanned` 那份，下一次 `write` 一定被拦住并提示重跑 scan，
      这正是我们要的行为。
    """
    try:
        payload = fingerprint.write(out_dir, root, stage=fingerprint.STAGE_WRITTEN)
    except fingerprint.FingerprintError as exc:
        messages.append(f"存档指纹未能刷新：{exc}（下次 write 前请重跑 scan）")
        return
    messages.append(
        f"存档指纹已刷新：{payload['count']} 个源文件（stage=written）—— "
        "下次 write 不必重跑 scan"
    )


def run(root: str, work: str = scan.DEFAULT_WORK, dry_run: bool = False) -> dict:
    """执行 `write`；返回 `{"ok", "out_dir", "counts", "messages"}`。"""
    messages: List[str] = []
    try:
        # I-02：`write` 也要认配置追加的 structural 词 —— 整行重建时 `_detect` 与本轮
        # `scan` 必须同口径，否则同一行会算出不同的字面量集合（H1 体检会整行退回英文）。
        registry.apply_config(config.load(require_key=False))
    except config.ConfigError as exc:
        raise ApplyError(f"默认配置不可用: {exc}") from exc

    out_dir = scan.out_dir_for(root, work)
    entries_path = out_dir / "entries.json"
    if not entries_path.is_file():
        raise ApplyError(f"缺少 {entries_path.name}，请先跑 scan")
    # T06/R4：旧产物（schema 1）拒跑 —— 阶段链与 `attempts` 在旧结构里不存在。
    schema_problem = scan.schema_error(scan.read_manifest(out_dir))
    if schema_problem:
        raise ApplyError(schema_problem)
    try:
        payload = entries.load(entries_path)
    except entries.EntriesError as exc:
        raise ApplyError(f"entries.json 不可用: {exc}") from exc
    try:
        source_map = {item.rel: item for item in sources.iter_sources(root)}
    except sources.SourcesError as exc:
        raise ApplyError(str(exc)) from exc

    # P0-1：**先比指纹，再算任何计划**。放在最前面是刻意的 —— 拒绝时不该先吐五条
    # 「低置信 / 保护集 / 组内混排」之类的过程消息，那段话就是结论。
    refused = _refuse_if_save_changed(root, out_dir, dry_run, messages)
    if refused is not None:
        return refused

    # B1-2：`conf == "low"` 不写回（保持 `accepted` 等人工确认），口径统一取
    # `entries.conf_of()`，与 `translate` 的派发口径同源（I8）。
    write_set = [
        item
        for item in payload["entries"]
        if item.get("status") == "accepted" and entries.conf_of(item) != "low"
    ]
    low_conf = [
        item
        for item in payload["entries"]
        if item.get("status") == "accepted" and entries.conf_of(item) == "low"
    ]
    if low_conf:
        messages.append(f"低置信 {len(low_conf)} 条不写回（保持 accepted）")

    supported: List[dict] = []
    others: List[dict] = []
    for item in write_set:
        loc = item.get("loc")
        if isinstance(loc, Mapping) and str(loc.get("type")) in SUPPORTED_LOCS:
            supported.append(item)
        else:
            others.append(item)
    if others:
        tally: Dict[str, int] = {}
        for item in others:
            loc = item.get("loc")
            key = str(loc.get("type")) if isinstance(loc, Mapping) else "null"
            tally[key] = tally.get(key, 0) + 1
        summary = " / ".join(f"{key} {value} 条" for key, value in sorted(tally.items()))
        messages.append(f"载体不在 8.1 清单内：{summary} 保持 accepted（不编造状态）")

    protected = [
        item
        for item in supported
        if classify.protect(str(item.get("original") or ""), str(item.get("field_path") or ""))
    ]
    if protected:
        messages.append(f"保护集再查命中 {len(protected)} 条，已跳过（不改状态）")
    candidates = [item for item in supported if item not in protected]

    # B5 / I-12：**不再按组连坐**。判据（V1–V5）是对**单条译文**下的结论，同组另一条被
    # 拒收不代表这条也翻坏了 —— 旧逻辑按 `group_id` 把整组从 `candidates` 剔除，真图
    # 因此白丢 12 条好译文。`write_set` 只收 `accepted`，`rejected` 本身进不来，无需过滤。
    # 容量类（`NBT_LEN` / `CHUNK_SECTORS` / 整本超容）的「整组不写」规则**保持原样**：
    # 那是「写不下」，不是「判据不过」，见 `plan_file()` 内的整组处理。
    status_by_group: Dict[str, set] = {}
    for item in payload["entries"]:
        status_by_group.setdefault(str(item.get("group_id") or ""), set()).add(
            str(item.get("status") or "")
        )
    mixed_groups = sum(
        1
        for statuses in status_by_group.values()
        if "rejected" in statuses and statuses & {"accepted", "written", "written_noop"}
    )
    if mixed_groups:
        messages.append(
            f"组内混排 {mixed_groups} 组（同组有 rejected，其余照常写回；"
            "E4 连坐已取消，判据只对单条生效）"
        )

    missing = sorted({str(item["source_file"]) for item in candidates} - set(source_map))
    if missing:
        raise ApplyError(f"entries.json 引用的源文件不在输入中: {missing[:3]}")

    # 按**落盘单元**分组：zip 内条目共用一个归档（8.1 整包重打包），其它文件各自一组
    by_unit: Dict[str, List[dict]] = {}
    for item in candidates:
        source = source_map[str(item["source_file"])]
        unit = str(source.container) if source.is_zip_member else source.rel
        by_unit.setdefault(unit, []).append(item)

    # D30：`scope:vanilla` 的键没有译文、也不该进新建的 `zh_cn.*`（见 plan_lang_file）
    vanilla_by_rel: Dict[str, set] = {}
    for entry in payload["entries"]:
        loc = entry.get("loc")
        if str(entry.get("why") or "") != "scope:vanilla" or not isinstance(loc, Mapping):
            continue
        vanilla_by_rel.setdefault(str(entry.get("source_file") or ""), set()).add(
            str(loc.get("key"))
        )

    plans: List[dict] = []
    for unit in sorted(by_unit):
        items = by_unit[unit]
        first = source_map[str(items[0]["source_file"])]
        try:
            if first.is_zip_member:
                member_plans = [
                    plan_file(
                        source_map[rel],
                        [i for i in items if i["source_file"] == rel],
                        vanilla_keys=vanilla_by_rel.get(rel, set()),
                    )
                    for rel in sorted({str(i["source_file"]) for i in items})
                ]
                plans.append(plan_container(first.container, member_plans))
            else:
                plans.append(
                    plan_file(first, items, vanilla_keys=vanilla_by_rel.get(first.rel, set()))
                )
        except FileFailure:
            raise
        except (region.RegionError, nbt.NbtError, sources.SourcesError, OSError,
                packs.LangError) as exc:
            raise ApplyError(f"{first.rel} 无法重建: {exc}") from exc

    rejects: List[dict] = []
    applied: List[dict] = []
    equal: List[dict] = []
    mismatched: List[dict] = []
    syntax_bad: List[dict] = []
    #: T01：体检器误判（原行本来就有同样问题）⇒ 已放行写回，只进 `rejects.json` 留痕。
    #: **不计入** `syntax_bad`、不改 `status`、不进五类失败态。
    line_warnings: List[dict] = []
    lang_summaries: List[dict] = []
    for plan in plans:
        applied.extend(plan["applied"])
        equal.extend(plan["equal"])
        lang_summaries.extend(plan.get("langs", []))
        for item in plan["verdicts"]:
            if item["kind"] == "mismatch":
                mismatched.append(item)
            elif item["kind"] == "toolong":
                rejects.append(_reject_row(item["entry"], RULE_NBT_LEN, item["detail"]))
        for summary in plan["chunk_rejects"]:
            rejects.append(_chunk_reject_row(summary))
        # 8.4：行级体检不过 ⇒ 真凶槽 / 整行 `syntax_bad`（`why` 见 T01 三档）
        for summary in plan.get("syntax_bad", []):
            rejects.append(_line_reject_row(summary))
            syntax_bad.extend(summary["entries"])
        # T01：原行本来就有同样的结构问题 ⇒ 已放行写回，只留痕（不进五类失败态）
        for summary in plan.get("warnings", []):
            line_warnings.append(summary)
            rejects.append(_line_reject_row(summary))

    kept_existing = sum(len(summary["skipped_existing"]) for summary in lang_summaries)
    created_files = sum(1 for summary in lang_summaries if summary["created"])
    if lang_summaries:
        messages.append(
            f"语言文件 {len(lang_summaries)} 个：新建 {created_files} 个 `zh_cn.*`，"
            f"已有非空译文不覆盖 {kept_existing} 键（8.5）"
        )

    replaced: List[str] = []
    replaced_files: List[str] = []
    planned: List[str] = []
    planned_files: List[str] = []
    file_failed = 0
    failed: List[Tuple[str, str]] = []
    if not dry_run:
        stop = False
        for plan in plans:
            if stop:
                break
            writes = _plan_writes(plan, root, source_map)
            for path, blob, label in writes:
                try:
                    write_bytes_atomic(path, blob)
                except FileFailure as exc:
                    file_failed += 1
                    failed.append((label, str(exc)))
                    messages.append(f"写回失败并中止后续文件：{label}（{exc}）")
                    if "被占用" in str(exc) and (pathlib.Path(root) / "session.lock").is_file():
                        messages.append("检测到 root/session.lock：请先关闭游戏再重试")
                    stop = True
                    break
                replaced_files.append(label)
            if not stop:
                replaced.append(plan["source_file"])
    else:
        for plan in plans:
            same = plan["new_bytes"] == plan["old_bytes"]
            messages.append(
                f"[dry-run] {plan['source_file']}：{len(plan['applied'])} 条，"
                f"新字节 {len(plan['new_bytes'])}，与源{'一致' if same else '不同'}"
            )
            writes = _plan_writes(plan, root, source_map)
            if writes:
                planned.append(plan["source_file"])
                planned_files.extend(label for _path, _blob, label in writes)

    # 8.6 中断语义：任一文件失败 ⇒ 该文件与其后文件的条目状态一律不动
    halted = bool(failed)
    reached: set = {plan["source_file"] for plan in plans} if not halted else set(replaced)

    if not dry_run:
        for plan in plans:
            if plan["source_file"] not in reached:
                continue
            # T02（issue 13）：`applied` 与 `equal` **分状态** ——
            # `equal` 是「译文与原文逐字相同 / 源里本来就是它」，一个字节都没变；
            # 以前两者共用 `written`，于是 6,673 条空转被算成「已翻」，
            # `stats.write.written` 这个覆盖率轴虚高 +48%。
            for item in plan["applied"]:
                item["entry"]["status"] = "written"
                item["entry"]["why"] = None
            for item in plan["equal"]:
                item["entry"]["status"] = "written_noop"
                item["entry"]["why"] = NOOP_SAME_BYTES
            for item in plan["verdicts"]:
                if item["kind"] == "mismatch":
                    item["entry"]["status"] = "ref_mismatch"
                    item["entry"]["why"] = "ref:changed"
                elif item["kind"] == "toolong":
                    item["entry"]["status"] = "capacity_rejected"
                    item["entry"]["why"] = RULE_NBT_LEN
                elif item["kind"] == "skipped_existing":
                    # B8 / I-11：目标语言文件里该键已有非空译文（8.5 不覆盖）⇒ 这条**已经
                    # 处理完了**，但一个字节都没改。以前它停在 `accepted`，于是「accepted 却
                    # 永远不变成 written」在报告里既不算完成也不算失败，看起来像漏写。
                    # 复用既有终态 `written_noop`（「已处理、零字节变更」），不新增状态。
                    item["entry"]["status"] = "written_noop"
                    item["entry"]["why"] = NOOP_SAME_BYTES
            for summary in plan["chunk_rejects"]:
                for victim in summary["entries"]:
                    victim["status"] = "capacity_rejected"
                    victim["why"] = RULE_CHUNK_SECTORS
            for victim in plan.get("syntax_bad", []):
                why = str(victim.get("why") or RULE_H1_LINE)
                for entry in victim["entries"]:
                    entry["status"] = "syntax_bad"
                    entry["why"] = why

    if line_warnings:
        messages.append(
            f"行级体检放行 {len(line_warnings)} 组：问题在原行里已存在（why={H1_WHY_MISJUDGE}），"
            "不退回英文，明细见 rejects.json"
        )

    cleared = [
        item["entry"]
        for plan in plans
        for item in plan["applied"]
        if entries.is_face_entry(item["entry"]) and item["target"] == ""
    ]
    for entry in cleared:
        messages.append(
            f"原文被清空：group {entry['group_id']} / 原文 {str(entry.get('original'))[:24]!r}"
        )

    counts = {
        "written": len(applied),
        "accepted_noop": len(equal),
        "ref_mismatch": len(mismatched),
        "syntax_bad": len(syntax_bad),
        "capacity_rejected": sum(
            1
            for plan in plans
            for item in plan["verdicts"]
            if item["kind"] == "toolong"
        )
        + sum(len(summary["entries"]) for plan in plans for summary in plan["chunk_rejects"]),
        "protected_skipped": len(protected),
        "file_failed": file_failed,
        "files_replaced": len(replaced_files) if not dry_run else len(planned_files),
        "cleared_slots": len(cleared),
        # 8.5 的两个口径：新建了几个 `zh_cn.*`、有多少键因已有译文而不覆盖
        "lang_created": created_files,
        "lang_kept_existing": kept_existing,
        # B5 / I-12：组内混排的组数（有 rejected 也有写回的组）
        "mixed_groups": mixed_groups,
    }

    if not dry_run:
        entries.save(entries_path, payload)
        # D29：不再整体覆盖 —— 只替换 `stage=="write"` 的行，`translate` 的
        # RESP_TRUNCATED 与 `validate` 的 V1–V4 行原样保留（以前这里会把它们全抹掉，
        # 导致补表导出缺料）。
        entries.write_stage_rejects(out_dir / "rejects.json", rejects, REJECT_STAGE)
        stats_payload = _load_stats(out_dir / "stats.json")
        counter = stats_mod.Stats()
        counter.set("write", "written", counts["written"])
        # T02：`accepted_noop` 以前只算进返回值的 counts、**没落盘**（`stats.write` 只有
        # `written`），报告于是分不清「真写回了」与「零字节空转」。补上这一键，
        # `stats.write` 才是「written + accepted_noop」的两栏口径。
        counter.set("write", "accepted_noop", counts["accepted_noop"])
        counter.set("write", "ref_mismatch", counts["ref_mismatch"])
        counter.set("write", "syntax_bad", counts["syntax_bad"])
        counter.set("write", "capacity_rejected", counts["capacity_rejected"])
        # B5 / I-12：组内混排（有 rejected 也有写回）—— 旧「整组不写」连坐的对照数
        counter.set("write", "mixed_groups", counts["mixed_groups"])
        counter.set("write", "protected_skipped", counts["protected_skipped"])
        counter.set("write", "file_failed", counts["file_failed"])
        stats_payload["write"] = counter.to_dict()["write"]
        (out_dir / "stats.json").write_text(
            json.dumps(stats_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        # B8 / I-08：阶段收尾追加一行快照（`stats.write.jsonl`）
        stats_mod.snapshot(out_dir, "write", stats_payload)
        manifest_path = out_dir / "manifest.json"
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            # 8.6 / 4.7：文件级事实落盘（`report.md` 的两段清单的唯一数据源）。
            # 每次重写 ⇒ 幂等：上次的失败不会留在这次，这次成功也不留残影。
            manifest["write_replaced"] = list(replaced_files)
            manifest["write_failures"] = [
                {
                    "source_file": label,
                    "reason": detail.split(":")[0] or REASON_FS_WRITE,
                    "detail": detail,
                }
                for label, detail in failed
            ]
            # T06：`stage` 由阶段链派生。真正的产出是「有文件被替换」且整轮没中断 ——
            # 全命中（一个字节都不用改）或中断都只记 `attempts`，不推进阶段链。
            scan.record_stage(
                manifest,
                STAGE_WRITTEN,
                produced=bool(replaced_files) and not halted,
            )
            scan.write_manifest(manifest_path, manifest)

        # P0-1：全部替换成功 ⇒ 刷新指纹到「写回后」；部分失败 ⇒ 保持扫描时那份，
        # 让下一次 write 被拦住而不是踩在半新半旧的存档上继续写。
        if halted:
            if replaced_files:
                messages.append(
                    "部分文件已替换，存档指纹保持扫描时的快照：请重跑 scan 后再 write"
                )
        elif replaced_files:
            _refresh_fingerprint(root, out_dir, replaced_files, messages)

    if replaced_files:
        messages.append("已替换：" + " / ".join(replaced_files))
    if planned:
        messages.append("计划替换：" + " / ".join(planned))
    if halted:
        messages.append(
            "失败文件：" + " / ".join(f"{rel}（{detail.split(':')[0]}）" for rel, detail in failed)
        )

    return {
        "ok": not halted,
        "out_dir": str(out_dir),
        "counts": counts,
        "messages": messages,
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


# -- 自测辅助 ---------------------------------------------------------------


def _digest(path: pathlib.Path) -> str:
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def _tree_digest(root: pathlib.Path) -> Dict[str, str]:
    return {
        item.relative_to(root).as_posix(): _digest(item)
        for item in sorted(root.rglob("*"))
        if item.is_file()
    }


@_case
def case_t02_written_noop_split_and_counted() -> None:
    """T02 C：`equal` ⇒ `written_noop`（`why=NOOP_SAME_BYTES`），并与 `written` 分账落盘。

    真图 6,673 条「译文==原文」以前和真写回共用 `written`，于是覆盖率虚高 +48%
    （issue 13）。本用例把三件事钉住：① 状态不再冒充 `written`；② `counts` 两栏分开；
    ③ `stats.write.accepted_noop` 真的落盘（以前算了不写）。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir)
        out_dir, payload = _scan_and_load(world, work)
        picks = _nbt_picks(payload)[:2]
        assert len(picks) == 2, f"夹具里应有两条 todo nbt_path: {len(picks)}"
        # 一条原样返回（零字节空转），一条真翻（真实字节变更）
        _accept(payload, picks[:1], picks[0]["original"])
        _accept(payload, picks[1:2], "中文丙")
        _save(out_dir, payload)

        region_path = world / "region" / "r.0.0.mca"
        digest_before = _digest(region_path)
        result = run(str(world), work=work)
        assert result["ok"] is True, result["messages"]
        assert result["counts"]["written"] == 1, f"只有真翻的那条算 written: {result['counts']}"
        assert result["counts"]["accepted_noop"] == 1, f"空转单独计数: {result['counts']}"

        after = _reload(out_dir)
        noop = _by_uid(after, picks[0]["uid"])
        real = _by_uid(after, picks[1]["uid"])
        assert noop["status"] == "written_noop", f"空转状态: {noop['status']}"
        assert noop["why"] == NOOP_SAME_BYTES, noop["why"]
        assert real["status"] == "written", f"真写回状态: {real['status']}"
        assert real["why"] is None, real["why"]
        assert _digest(region_path) != digest_before, "真翻的那条必须产生字节变更"

        stats_payload = json.loads((out_dir / "stats.json").read_text(encoding="utf-8"))
        group = stats_payload["write"]
        assert group["written"] == 1, f"stats.write.written 只算真写回: {group}"
        assert group["accepted_noop"] == 1, f"stats.write.accepted_noop 必须落盘: {group}"

        # 新状态不得进重放白名单（否则 `run --only` 会重写已 noop 的条目）
        assert "written_noop" not in entries.REPLAY_STATUSES, "written_noop 不得进重放集合"
        # I-09 改口：`idle_pending` 反而**必须**在集合里 —— 它是「没得出结论」，
        # 不进集合就等于永久卡死（真图 12 条）。它与 noop 的语义正好相反。
        assert "idle_pending" in entries.REPLAY_STATUSES, "I-09：idle_pending 必须可重放"


def _prepare(tmpdir: str, second_chunk: bool = False) -> Tuple[pathlib.Path, str]:
    """造一个 world 夹具，返回 `(world, work)`；`second_chunk` 追加一个未参与写回的 chunk。"""
    fx = _fixtures()
    world = fx.make_world(pathlib.Path(tmpdir) / "in")
    if second_chunk:
        region_path = world / "region" / "r.0.0.mca"
        region_path.write_bytes(
            fx.build_mca({0: nbt.dump(fx.chunk_nbt(0, 0)), 1: nbt.dump(fx.chunk_nbt(1, 0))})
        )
    return world, str(pathlib.Path(tmpdir) / "work")


def _scan_and_load(world: pathlib.Path, work: str) -> Tuple[pathlib.Path, dict]:
    scan.run(str(world), work=work)
    out_dir = pathlib.Path(scan.out_dir_for(str(world), work))
    return out_dir, entries.load(out_dir / "entries.json")


def _nbt_picks(payload: Mapping[str, object], chunk: List[int] | None = None) -> List[dict]:
    picked = []
    for entry in payload["entries"]:  # type: ignore[index]
        loc = entry.get("loc")
        if entry.get("status") != "todo" or not isinstance(loc, Mapping):
            continue
        if loc.get("type") != "nbt_path":
            continue
        if chunk is not None and list(entry.get("chunk") or []) != chunk:
            continue
        picked.append(entry)
    return picked


def _accept(payload: dict, picks: List[dict], translation: str = "中文") -> None:
    for entry in picks:
        entry["translation"] = [translation]
        entry["status"] = "accepted"


def _sign_pick(payload: Mapping[str, object], text: str = "Welcome to") -> dict:
    """取一块告示牌面上的指定槽（`.mca` 侧的代表性条目）。"""
    for entry in payload["entries"]:  # type: ignore[index]
        if entries.is_face_entry(entry) and entry["original"] == text:
            return entry
    raise AssertionError(f"夹具里找不到原文为 {text!r} 的告示牌槽")


def _save(out_dir: pathlib.Path, payload: dict) -> None:
    entries.save(out_dir / "entries.json", payload)


def _reload(out_dir: pathlib.Path) -> dict:
    return entries.load(out_dir / "entries.json")


def _by_uid(payload: Mapping[str, object], uid: str) -> dict:
    for entry in payload["entries"]:  # type: ignore[index]
        if entry["uid"] == uid:
            return entry
    raise AssertionError(f"找不到条目 {uid}")


def _value_in_chunk(path: pathlib.Path, index: int, field_path: str) -> str:
    plane = region.read(path)
    node = nbt.parse(plane.chunks[index].nbt_bytes)
    return str(nbt.get_path(node, field_path).value)


@_case
def case_write_world_nbt_path() -> None:
    """① world：`nbt_path` 真写中文、未参与 chunk / timestamp 表逐字节不变。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir, second_chunk=True)
        out_dir, payload = _scan_and_load(world, work)
        picks = _nbt_picks(payload, [0, 0])[:3]
        assert len(picks) == 3, f"chunk 0 的 todo nbt_path 条目不足: {len(picks)}"
        _accept(payload, picks, "中文甲")
        _save(out_dir, payload)

        region_path = world / "region" / "r.0.0.mca"
        raw_before = region_path.read_bytes()
        plane_before = region.read(region_path)
        result = run(str(world), work=work)
        assert result["ok"] is True, f"写回应成功: {result['messages']}"
        assert result["counts"]["written"] == 3, f"应写 3 条: {result['counts']}"

        after = _reload(out_dir)
        for entry in picks:
            now = _by_uid(after, entry["uid"])
            assert now["status"] == "written", f"状态应为 written: {now['status']}"
            assert now["why"] is None, f"written 的 why 必须为 null: {now['why']}"
            assert _value_in_chunk(region_path, 0, now["field_path"]) == "中文甲", (
                f"{now['field_path']} 未写成中文"
            )
        raw_after = region_path.read_bytes()
        assert raw_after[region.SECTOR_BYTES:region.HEADER_BYTES] == raw_before[
            region.SECTOR_BYTES:region.HEADER_BYTES
        ], "header 的 timestamp 表必须逐字节不变"
        plane_after = region.read(region_path)
        assert plane_after.chunks[1].raw_payload == plane_before.chunks[1].raw_payload, (
            "未参与写回的 chunk 压缩载荷必须逐字节不变"
        )
        assert plane_after.chunks[1].nbt_bytes == plane_before.chunks[1].nbt_bytes, (
            "未参与写回的 chunk 内容必须不变"
        )
        print(f"  world 写回 {result['counts']['written']} 条，替换 {result['counts']['files_replaced']} 个文件")


@_case
def case_write_is_idempotent() -> None:
    """② 二次写：文件字节完全一致、0 条 ref_mismatch、0 条新 written 增量。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir)
        out_dir, payload = _scan_and_load(world, work)
        picks = _nbt_picks(payload)[:2]
        _accept(payload, picks, "中文乙")
        _save(out_dir, payload)
        first = run(str(world), work=work)
        assert first["counts"]["written"] == 2, f"首写应 2 条: {first['counts']}"
        region_path = world / "region" / "r.0.0.mca"
        digest_first = _digest(region_path)

        again = _reload(out_dir)
        for entry in picks:
            now = _by_uid(again, entry["uid"])
            now["status"] = "accepted"
        _save(out_dir, again)
        second = run(str(world), work=work)
        assert _digest(region_path) == digest_first, "二次写必须字节完全一致（幂等）"
        assert second["counts"]["written"] == 0, f"0 条新 written 增量: {second['counts']}"
        assert second["counts"]["ref_mismatch"] == 0, f"0 条 ref_mismatch: {second['counts']}"
        final = _reload(out_dir)
        for entry in picks:
            # T02：第二次写一个字节都没改（译文已在源里）⇒ `written_noop`。
            # 断言点从「written」改成更精确的「written_noop」（加严：空转不再冒充已翻）。
            now = _by_uid(final, entry["uid"])
            assert now["status"] == "written_noop", (
                f"已正确写入的条目二次写必须 written_noop: {now['status']}"
            )
            assert now["why"] == NOOP_SAME_BYTES, now["why"]
        assert second["counts"]["accepted_noop"] == 2, second["counts"]
        assert second["counts"]["written"] == 0, second["counts"]
        stats_payload = json.loads((out_dir / "stats.json").read_text(encoding="utf-8"))
        assert "accepted_noop" in stats_payload["write"], (
            f"`stats.write.accepted_noop` 必须落盘（T02 C）: {stats_payload['write']}"
        )


@_case
def case_write_face_clears_null_slot() -> None:
    """③ `face` 组的 `translation=[None]` ⇒ 源里变空串 + 清空告警；重写仍幂等。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir)
        out_dir, payload = _scan_and_load(world, work)
        target = next(
            entry
            for entry in payload["entries"]
            if entries.is_face_entry(entry) and entry["original"] == "Welcome to"
        )
        target["translation"] = [None]
        target["status"] = "accepted"
        _save(out_dir, payload)

        region_path = world / "region" / "r.0.0.mca"
        result = run(str(world), work=work)
        assert result["ok"] is True, result["messages"]
        assert _value_in_chunk(region_path, 0, target["field_path"]) == "", "刻意清空槽必须写成空串"
        assert _reload(out_dir)["entries"] and any(
            "原文被清空" in item for item in result["messages"]
        ), f"必须有清空告警: {result['messages']}"

        cleared = _reload(out_dir)
        now = _by_uid(cleared, target["uid"])
        assert now["status"] == "written", f"清空槽应 written: {now['status']}"
        now["status"] = "accepted"
        _save(out_dir, cleared)
        digest = _digest(region_path)
        again = run(str(world), work=work)
        assert again["counts"]["ref_mismatch"] == 0, f"二次写不得 ref_mismatch: {again['counts']}"
        assert _digest(region_path) == digest, "二次写不得改动文件"
        # T02：二次写时源里已是空串 ⇒ 零字节变更 ⇒ `written_noop`（断言更精确，不是放松）
        assert _by_uid(_reload(out_dir), target["uid"])["status"] == "written_noop", (
            "二次写零字节变更必须是 written_noop"
        )
        assert _value_in_chunk(region_path, 0, target["field_path"]) == "", "槽仍是空串"


@_case
def case_i12_mixed_group_writes_rest() -> None:
    """③c B5 / I-12：同组一条 `rejected` **不得连坐** —— 其余槽照写、`mixed_groups == 1`。

    改口前（E4）这里会把整组 4 槽一起剔除，真图白丢 12 条好译文。判据（V1–V5）只对单条
    下结论，同组另一条被拒收不代表这条也翻坏了。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir)
        out_dir, payload = _scan_and_load(world, work)
        target = _sign_pick(payload, "Welcome to")
        group = [
            entry
            for entry in payload["entries"]
            if entry.get("group_id") == target["group_id"] and entries.is_face_entry(entry)
        ]
        assert len(group) == 4, f"告示牌面应是 4 槽，实际 {len(group)}"
        for entry in group:
            entry["translation"] = ["中" + (entry["original"] or "空")]
            entry["status"] = "accepted"
        group[0]["status"] = "rejected"
        group[0]["why"] = "V4"
        _save(out_dir, payload)

        result = run(str(world), work=work)
        assert result["ok"] is True, result["messages"]
        assert result["counts"]["written"] == 3, f"其余 3 槽应照常写回: {result['counts']}"
        assert result["counts"]["mixed_groups"] == 1, (
            f"混排组数应为 1: {result['counts']}"
        )
        assert any("组内混排 1 组" in item for item in result["messages"]), (
            f"必须把混排组数说出来: {result['messages']}"
        )

        after = _reload(out_dir)
        assert _by_uid(after, group[0]["uid"])["status"] == "rejected", "被拒收的那条状态不得改"
        for entry in group[1:]:
            assert _by_uid(after, entry["uid"])["status"] == "written", (
                f"{entry['field_path']} 应写回: {_by_uid(after, entry['uid'])['status']}"
            )
        stats_payload = json.loads((out_dir / "stats.json").read_text(encoding="utf-8"))
        assert stats_payload["write"]["mixed_groups"] == 1, (
            f"`stats.write.mixed_groups` 必须落盘: {stats_payload['write']}"
        )


@_case
def case_apply_one_rejects_null_outside_face() -> None:
    """③b 4.3 #2 / 6.4 V1：`[null]` 只在 `face` 组合法，非 `face` 组必须拒收、不得清空。"""
    def bare(**over: object) -> dict:
        entry: dict = {
            "uid": "0" * 16,
            "group_id": "single",
            "slot": 0,
            "source_file": "level.dat",
            "chunk": None,
            "block_pos": None,
            "field_path": "Data.LevelName",
            "loc": {"type": "nbt_path", "carrier": "text"},
            "ref": "Old",
            "original": "Old",
            "original_component": None,
            "parts": ["Old"],
            "translation": [None],
            "hints": {"segments": 1, "width": "none", "terms": [], "context": ""},
            "status": "accepted",
            "why": None,
        }
        entry.update(over)
        return entry

    # 1) 普通 TAG_String（`carrier=text`）的 `[null]` ⇒ ApplyError，绝不能折成 ""
    text_entry = bare()
    assert not entries.is_face_entry(text_entry), "夹具前提：text 载体不是 face 组"
    try:
        apply_one(text_entry, "Old")
    except ApplyError as exc:
        assert "face" in str(exc), f"报错需点明 face 归属: {exc}"
    else:
        raise AssertionError("非 face 组的 [null] 必须抛 ApplyError，不得清空原文")

    # 2) `book` 载体同理（`carrier=book` + `pages[n]`，不是 face）
    book_entry = bare(
        source_file="region/r.0.0.mca",
        chunk=[0, 0],
        block_pos=[0, 64, 0],
        field_path="components.minecraft:written_book_content.pages[0]",
        loc={"type": "nbt_path", "carrier": "book"},
    )
    assert not entries.is_face_entry(book_entry), "夹具前提：book 不是 face 组"
    try:
        apply_one(book_entry, "Old")
    except ApplyError:
        pass
    else:
        raise AssertionError("book 组的 [null] 必须抛 ApplyError")

    # 3) 真 face 组 ⇒ `[null]` 合法，写空串
    face_entry = bare(
        source_file="region/r.0.0.mca",
        chunk=[0, 0],
        block_pos=[0, 64, 0],
        field_path="front_text.messages[0]",
        loc={"type": "nbt_path", "carrier": "sign"},
    )
    assert entries.is_face_entry(face_entry), "夹具前提：front_text.messages[n] 是 face 组"
    assert apply_one(face_entry, "Old") == "", "face 组 [null] 必须写成空串"

    # 4) 长度不为 1 的 translation ⇒ E2 拒收（D4 逐行建模：len(translation) == len(parts) == 1）
    for bad in ([], ["甲", "乙"], None):
        broken = bare(translation=bad, loc={"type": "nbt_path", "carrier": "sign"},
                      field_path="front_text.messages[0]")
        try:
            apply_one(broken, "Old")
        except ApplyError:
            pass
        else:
            raise AssertionError(f"translation={bad!r} 必须抛 ApplyError（D4 / E2）")

    # 5) 非 str 非 null 的元素同样拒收
    try:
        apply_one(bare(translation=[123]), "Old")
    except ApplyError:
        pass
    else:
        raise AssertionError("translation[0]=123 必须抛 ApplyError")


@_case
def case_write_ref_changed() -> None:
    """④ 源里原文被改 ⇒ 该条 `ref_mismatch` / `why=ref:changed`，文件不动、其它照常写。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir)
        out_dir, payload = _scan_and_load(world, work)
        level_entry = next(
            entry for entry in payload["entries"] if entry["field_path"] == "Data.LevelName"
        )
        sign_entry = _sign_pick(payload)
        _accept(payload, [level_entry], "新世界名")
        _accept(payload, [sign_entry], "中文丙")
        _save(out_dir, payload)

        level_path = world / "level.dat"
        node = nbt.parse(gzip.decompress(level_path.read_bytes()))
        nbt.set_str(node, "Data.LevelName", "Renamed")
        level_path.write_bytes(gzip.compress(nbt.dump(node), 9, mtime=0))
        digest_level = _digest(level_path)
        # P0-1：改动发生在 scan 之后 ⇒ 真机上 `run()` 会在协议层整轮拒绝（那条由
        # `case_p0_write_refuses_on_drift` 钉）。本用例要验的是**指纹放行之后**的逐条
        # `ref_current` 判定 —— 也就是「size 与 mtime 恰好都没变」这种 stat 看不出来的
        # 漏网改写（`touch -r` 之类）。第二道防线必须还在，所以这里把指纹对齐到当前磁盘。
        fingerprint.write(out_dir, world)

        result = run(str(world), work=work)
        assert result["counts"]["ref_mismatch"] == 1, f"应 1 条 ref_mismatch: {result['counts']}"
        after = _reload(out_dir)
        broken = _by_uid(after, level_entry["uid"])
        assert broken["status"] == "ref_mismatch", f"状态不符: {broken['status']}"
        assert broken["why"] == "ref:changed", f"why 不符: {broken['why']}"
        assert _digest(level_path) == digest_level, "ref 不符的文件必须一个字节不动"
        assert _by_uid(after, sign_entry["uid"])["status"] == "written", "其它条目必须照常写"


@_case
def case_write_transaction_aborts_on_failure() -> None:
    """⑤ 注入 `os.replace` 失败 ⇒ 前序文件已替换、该文件及其后未动、中止后续文件。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir)
        out_dir, payload = _scan_and_load(world, work)
        level_entry = next(
            entry for entry in payload["entries"] if entry["field_path"] == "Data.LevelName"
        )
        sign_entry = _sign_pick(payload, "the gate")
        _accept(payload, [level_entry], "测试世界")
        _accept(payload, [sign_entry], "中文丁")
        _save(out_dir, payload)

        level_path = world / "level.dat"
        region_path = world / "region" / "r.0.0.mca"
        level_before = level_path.read_bytes()
        region_before = region_path.read_bytes()

        real_replace = os.replace
        calls = {"n": 0}

        def failing_replace(src, dst):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise PermissionError("injected")
            return real_replace(src, dst)

        os.replace = failing_replace
        try:
            result = run(str(world), work=work)
        finally:
            os.replace = real_replace

        assert result["ok"] is False, "注入失败后 ok 必须为 False"
        assert result["counts"]["file_failed"] == 1, f"file_failed 必须为 1: {result['counts']}"
        assert level_path.read_bytes() != level_before, "前序文件（level.dat）应已替换"
        assert region_path.read_bytes() == region_before, "失败文件（.mca）必须未动"
        assert any("已替换" in item for item in result["messages"]), f"应输出已替换清单: {result['messages']}"
        assert not list(world.rglob("*.mcl10n.tmp")), "不得残留临时文件"
        after = _reload(out_dir)
        assert _by_uid(after, level_entry["uid"])["status"] == "written", "前序条目应 written"
        assert _by_uid(after, sign_entry["uid"])["status"] == "accepted", (
            "失败文件及其后的条目状态必须不动"
        )


@_case
def case_write_dry_run_touches_nothing() -> None:
    """⑥ `dry_run` ⇒ 源树与 `entries.json` 不变，但计划条数与真写一致。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir)
        out_dir, payload = _scan_and_load(world, work)
        picks = _nbt_picks(payload)[:2]
        _accept(payload, picks, "中文戊")
        _save(out_dir, payload)

        tree_before = _tree_digest(world)
        entries_before = _digest(out_dir / "entries.json")
        planned = run(str(world), work=work, dry_run=True)
        assert _tree_digest(world) == tree_before, "dry-run 不得改动任何源文件"
        assert _digest(out_dir / "entries.json") == entries_before, "dry-run 不得回写 entries.json"
        assert planned["counts"]["written"] == 2, f"计划条数不符: {planned['counts']}"
        assert any("[dry-run]" in item for item in planned["messages"]), "应输出计划"
        assert planned["counts"]["files_replaced"] >= 1, (
            f"dry-run 也要报计划替换文件数（6.5「输出与真写一致」）: {planned['counts']}"
        )
        assert any("计划替换：" in item for item in planned["messages"]), (
            f"dry-run 的应用「计划替换」前缀: {planned['messages']}"
        )
        assert not any("已替换：" in item for item in planned["messages"]), (
            "dry-run 不得出现「已替换」"
        )

        real = run(str(world), work=work)
        assert real["counts"]["written"] == planned["counts"]["written"], "计划与真写必须一致"
        assert real["counts"]["files_replaced"] == planned["counts"]["files_replaced"], (
            f"files_replaced 计划 {planned['counts']['files_replaced']}"
            f" 与真写 {real['counts']['files_replaced']} 必须相等（6.5）"
        )
        assert _tree_digest(world) != tree_before, "真写必须改动源文件"


@_case
def case_write_chunk_sectors_rejected() -> None:
    """⑦ `OversizedChunk` ⇒ 该 chunk 全部条目 capacity_rejected、载荷不变、其它 chunk 照写。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir, second_chunk=True)
        out_dir, payload = _scan_and_load(world, work)
        chunk0 = _nbt_picks(payload, [0, 0])[0]
        chunk1_picks = _nbt_picks(payload, [1, 0])
        assert chunk1_picks, "缺少 chunk 1 的条目"
        chunk1 = chunk1_picks[0]
        _accept(payload, [chunk0, chunk1], "中文己")
        _save(out_dir, payload)

        region_path = world / "region" / "r.0.0.mca"
        plane_before = region.read(region_path)
        real_rebuild = region.rebuild
        state = {"fired": False}

        def fake_rebuild(plane, changed):
            if 0 in changed and not state["fired"]:
                state["fired"] = True
                raise region.OversizedChunk(0, 300)
            return real_rebuild(plane, changed)

        region.rebuild = fake_rebuild
        try:
            result = run(str(world), work=work)
        finally:
            region.rebuild = real_rebuild

        assert result["ok"] is True, f"chunk 级拒收不得中止整个文件: {result['messages']}"
        after = _reload(out_dir)
        rejected = _by_uid(after, chunk0["uid"])
        assert rejected["status"] == "capacity_rejected", f"状态不符: {rejected['status']}"
        assert rejected["why"] == RULE_CHUNK_SECTORS, f"why 不符: {rejected['why']}"
        assert _by_uid(after, chunk1["uid"])["status"] == "written", "同文件其它 chunk 应照常写入"
        plane_after = region.read(region_path)
        assert plane_after.chunks[0].raw_payload == plane_before.chunks[0].raw_payload, (
            "被拒 chunk 的载荷必须原样保留"
        )
        rows = json.loads((out_dir / "rejects.json").read_text(encoding="utf-8"))
        chunk_rows = [row for row in rows if row["rule"] == RULE_CHUNK_SECTORS]
        assert len(chunk_rows) == 1, f"按 chunk 只写一条汇总: {rows}"
        assert isinstance(chunk_rows[0]["uid"], list) and chunk_rows[0]["uid"] == [chunk0["uid"]], (
            f"汇总的 uid 必须是列表: {chunk_rows[0]}"
        )
        assert "> 255" in chunk_rows[0]["reason"], f"reason 应说明扇区超限: {chunk_rows[0]}"


@_case
def case_write_nbt_len_rejected() -> None:
    """⑧ 译文 > 65535 字节 ⇒ `NBT_LEN`、整组不写、`Source` 不变。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir)
        out_dir, payload = _scan_and_load(world, work)
        face = [
            entry
            for entry in payload["entries"]
            if entries.is_face_entry(entry)
            and entry["field_path"].startswith("block_entities[0].front_text")
        ]
        face.sort(key=lambda entry: entry["slot"])
        assert len(face) == 4, "一面应有 4 条"
        face[0]["translation"] = ["长" * 70000]
        face[0]["status"] = "accepted"
        face[1]["translation"] = ["短译"]
        face[1]["status"] = "accepted"
        _save(out_dir, payload)

        region_path = world / "region" / "r.0.0.mca"
        before = region_path.read_bytes()
        result = run(str(world), work=work)
        assert result["counts"]["capacity_rejected"] == 1, f"应 1 条容量拒收: {result['counts']}"
        after = _reload(out_dir)
        assert _by_uid(after, face[0]["uid"])["status"] == "capacity_rejected", "超长条目应拒收"
        assert _by_uid(after, face[0]["uid"])["why"] == RULE_NBT_LEN, "why 应为 NBT_LEN"
        assert _by_uid(after, face[1]["uid"])["status"] == "accepted", "同组其它条必须保持 accepted"
        assert region_path.read_bytes() == before, "整组不写 ⇒ Source 一个字节不动"
        rows = json.loads((out_dir / "rejects.json").read_text(encoding="utf-8"))
        assert [row["rule"] for row in rows] == [RULE_NBT_LEN], f"rejects 规则码不符: {rows}"


@_case
def case_write_level_dat_and_dat() -> None:
    """⑨ `level.dat` 与 `data/*.dat` 各写一条；gzip 连压两次字节一致。"""
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        world = fx.make_world(pathlib.Path(tmpdir) / "in")
        dat_path = world / "data" / "custom.dat"
        dat_path.parent.mkdir(parents=True, exist_ok=True)
        dat_path.write_bytes(
            gzip.compress(
                nbt.dump(
                    nbt.Node(
                        "",
                        nbt.make_compound([("text", nbt.make_string("Old Map"))]),
                    )
                ),
                9,
                mtime=0,
            )
        )
        work = str(pathlib.Path(tmpdir) / "work")
        out_dir, payload = _scan_and_load(world, work)
        level_entry = next(
            entry for entry in payload["entries"] if entry["field_path"] == "Data.LevelName"
        )
        dat_entry = next(
            entry for entry in payload["entries"] if entry["source_file"] == "data/custom.dat"
        )
        _accept(payload, [level_entry], "测试世界")
        _accept(payload, [dat_entry], "旧地图")
        _save(out_dir, payload)

        result = run(str(world), work=work)
        assert result["counts"]["written"] == 2, f"应写 2 条: {result['counts']}"
        level_node = nbt.parse(gzip.decompress((world / "level.dat").read_bytes()))
        assert nbt.get_path(level_node, "Data.LevelName").value == "测试世界", "level.dat 未写入"
        dat_node = nbt.parse(gzip.decompress(dat_path.read_bytes()))
        assert nbt.get_path(dat_node, "text").value == "旧地图", ".dat 未写入"
        assert dat_path.read_bytes()[4:8] == b"\x00\x00\x00\x00", "gzip mtime 必须为 0（8.2）"

        digest_level = _digest(world / "level.dat")
        digest_dat = _digest(dat_path)
        again = _reload(out_dir)
        for entry in (level_entry, dat_entry):
            _by_uid(again, entry["uid"])["status"] = "accepted"
        _save(out_dir, again)
        run(str(world), work=work)
        assert _digest(world / "level.dat") == digest_level, "level.dat 二次写必须字节一致"
        assert _digest(dat_path) == digest_dat, ".dat 二次写必须字节一致"


def _accept_all(payload: dict, translation: str = "中文庚") -> List[dict]:
    """把全部 `todo` 条目置 `accepted` 并给同一句译文（夹具译文，不走模型）。

    B3 / I-05：`conf == "low"` 的条目**跳过** —— 真实流水线里 `translate` 不会派发它们、
    `write` 也不会写回，夹具若照样置 accepted 就会造出「永远停在 accepted」的假现场。
    """
    picked: List[dict] = []
    for entry in payload["entries"]:
        if entry.get("status") != "todo" or entries.conf_of(entry) == "low":
            continue
        entry["translation"] = [translation]
        entry["status"] = "accepted"
        picked.append(entry)
    return picked


def _accept_loc(payload: dict, loc_type: str, translation: str = "中文庚") -> List[dict]:
    """只接受某一类载体的 `todo` 条目（M5 各载体分别验）。"""
    picked: List[dict] = []
    for entry in payload["entries"]:
        loc = entry.get("loc")
        if entry.get("status") != "todo" or not isinstance(loc, Mapping):
            continue
        if str(loc.get("type")) != loc_type:
            continue
        if entries.conf_of(entry) == "low":
            continue  # I-05：低置信条目不派发、不写回
        entry["translation"] = [translation]
        entry["status"] = "accepted"
        picked.append(entry)
    return picked


@_case
def case_write_line_key_rebuilds_line_once() -> None:
    """⑬ `.mcfunction`（`line_key`）：整行重建 + 行级体检，且**一行只重建一次**。"""
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        pack = fx.make_datapack(pathlib.Path(tmpdir) / "in")
        work = str(pathlib.Path(tmpdir) / "work")
        out_dir, payload = _scan_and_load(pack, work)
        func_rel = "data/x/function/a.mcfunction"
        picks = [
            entry
            for entry in _accept_loc(payload, "line_key", "中文辛")
            if entry["source_file"] == func_rel
        ]
        assert picks, "夹具里应有 .mcfunction 条目"
        lines = len({entry["field_path"] for entry in picks})
        _save(out_dir, payload)

        calls = {"n": 0}
        real = globals()["_rebuilt_line"]

        def counting(*args, **kwargs):
            calls["n"] += 1
            return real(*args, **kwargs)

        globals()["_rebuilt_line"] = counting
        try:
            result = run(str(pack), work=work)
        finally:
            globals()["_rebuilt_line"] = real
        assert result["ok"] is True, result["messages"]
        assert calls["n"] == lines, (
            f"整行重建次数应为行数 {lines}，实际 {calls['n']}（8.4 不得逐条重建）"
        )

        text = (pack / func_rel).read_text(encoding="utf-8")
        assert "中文辛" in text, "译文未写入 .mcfunction"
        for line in text.splitlines():
            if not line.strip():
                continue
            assert cmdkit.cmd_issue(line) == [], f"重建后整行语法必须合法: {line}"
        after = _reload(out_dir)
        for entry in picks:
            assert _by_uid(after, entry["uid"])["status"] == "written", "行载体条目应 written"


@_case
def case_write_line_syntax_bad_reverts_whole_line() -> None:
    """⑭ 行级体检的三档（T01 原行基线差分）：真坏译文退回，原行已有的问题放行。

    用 `say` 这一类行做靶子：`say` 的实参是**裸文本**，重建时不会替译文加引号或转义，
    所以「译文里多一个 `{`」这种结构破坏拦得到（`tellraw` 那类组件行由 `rebuild_line`
    负责转义，一般拦不到，属正常）。

    * 第一段（本用例原名覆盖的判据）：译文引入新问题、且单点修补能定位到真凶槽
      ⇒ 该条 `syntax_bad` / `why = H1_LINE_BAD_TRANSLATION`，**整行退回英文**；
    * 第二段（T01 的主症状）：原行**本来**就带同一个结构问题（作者写坏了行尾的引号），
      译文照原样保留它 ⇒ 不是这一版译文的账 ⇒ **放行写回** + `why = H1_CHECKER_MISJUDGE`
      的 warning 行（`status` 照常 `written`）。
    """
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        pack = fx.make_datapack(pathlib.Path(tmpdir) / "in")
        work = str(pathlib.Path(tmpdir) / "work")
        func_rel = "data/x/function/a.mcfunction"
        # 第一段：译文里多一个大括号 ⇒ 括号不配对 ⇒ `cmd_issue` 必须报（8.4 五项之一）
        out_dir, payload = _scan_and_load(pack, work)
        victim = [
            entry
            for entry in payload["entries"]
            if entry["source_file"] == func_rel
            and entry.get("status") == "todo"
            and entry.get("original") == "Hello brave adventurer"
        ]
        assert len(victim) == 1, f"夹具里应有一条 say 字面量: {len(victim)}"
        victim[0]["translation"] = ["未闭合的 { 大括号"]
        victim[0]["status"] = "accepted"
        _save(out_dir, payload)

        before = (pack / func_rel).read_bytes()
        result = run(str(pack), work=work)
        assert result["ok"] is True, "行级体检不过属预期内的局部跳过，不得中止"
        assert (pack / func_rel).read_bytes() == before, "整行退回英文 ⇒ 该文件一个字节不动"
        after = _reload(out_dir)
        now = _by_uid(after, victim[0]["uid"])
        assert now["status"] == "syntax_bad", f"状态应为 syntax_bad: {now['status']}"
        assert now["why"] == H1_WHY_BAD_TRANSLATION, (
            f"真坏译文的 why 应为 {H1_WHY_BAD_TRANSLATION}: {now['why']}"
        )
        rows = json.loads((out_dir / "rejects.json").read_text(encoding="utf-8"))
        assert [row["rule"] for row in rows] == [RULE_H1_LINE], f"rejects 规则码不符: {rows}"
        assert isinstance(rows[0]["uid"], list), "按组写一条，uid 必须是列表"
        assert rows[0]["why"] == H1_WHY_BAD_TRANSLATION, f"rejects 的 why 不符: {rows[0]}"

    with tempfile.TemporaryDirectory() as tmpdir:
        # 第二段：原行自己就有一个未闭合的引号（作者写坏的行）
        pack = fx.make_datapack(pathlib.Path(tmpdir) / "in")
        broken = 'say He said "hello\n'
        target = pack / "data" / "x" / "function" / "a.mcfunction"
        target.write_text(target.read_text(encoding="utf-8") + broken, encoding="utf-8")
        work = str(pathlib.Path(tmpdir) / "work")
        out_dir, payload = _scan_and_load(pack, work)
        func_rel = "data/x/function/a.mcfunction"
        victim = [
            entry
            for entry in payload["entries"]
            if entry["source_file"] == func_rel
            and entry.get("status") == "todo"
            and entry.get("original") == 'He said "hello'
        ]
        assert len(victim) == 1, f"夹具里应有一条坏引号的 say 字面量: {len(victim)}"
        baseline_issues = cmdkit.cmd_issue(broken.rstrip("\n"))
        assert any(item.startswith("Q:") for item in baseline_issues), (
            f"夹具前提：原行必须自带未闭合引号：{baseline_issues}"
        )
        # 译文保留同一个未闭合引号 ⇒ 重建行的体检结果与原行**逐字相同**
        victim[0]["translation"] = ['他说 "你好']
        victim[0]["status"] = "accepted"
        _save(out_dir, payload)

        result = run(str(pack), work=work)
        assert result["ok"] is True, result["messages"]
        after = _reload(out_dir)
        now = _by_uid(after, victim[0]["uid"])
        assert now["status"] == "written", f"同因必须放行写回，实际 {now['status']}"
        assert now["why"] is None, f"放行写回不得留 why: {now['why']}"
        assert '他说 "你好' in target.read_text(encoding="utf-8"), "译文必须真的写回文件"
        rows = [
            row
            for row in json.loads((out_dir / "rejects.json").read_text(encoding="utf-8"))
            if row["rule"] == RULE_H1_LINE
        ]
        assert len(rows) == 1, f"放行也要留一条痕: {rows}"
        assert rows[0]["why"] == H1_WHY_MISJUDGE, f"warning 的 why 不符: {rows[0]}"
        assert rows[0].get("baseline_issues") == sorted(baseline_issues), (
            f"rejects 行必须带原行基线问题: {rows[0]}"
        )


@_case
def case_write_json_string_serializes_document() -> None:
    """⑮ 数据包 JSON（`json_string`）：真序列化、只改目标值、缩进与换行沿用原文件。"""
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        pack = fx.make_datapack(pathlib.Path(tmpdir) / "in")
        work = str(pathlib.Path(tmpdir) / "work")
        out_dir, payload = _scan_and_load(pack, work)
        picks = _accept_loc(payload, "json_string", "中文壬")
        assert len(picks) >= 4, f"夹具应有 4 条以上 json_string 条目: {len(picks)}"
        _save(out_dir, payload)

        adv_path = pack / "data" / "x" / "advancement" / "a.json"
        before = json.loads(adv_path.read_text(encoding="utf-8"))
        result = run(str(pack), work=work)
        assert result["ok"] is True, result["messages"]
        raw = adv_path.read_text(encoding="utf-8")
        assert raw.endswith("\n"), "末尾换行必须沿用原文件"
        assert '\n  "display"' in raw, f"缩进必须沿用原文件（2 空格）: {raw[:40]!r}"
        after_json = json.loads(raw)
        assert after_json["display"]["title"]["text"] == "中文壬", "title 未写入"
        assert after_json["display"]["description"]["text"] == "中文壬", "description 未写入"
        assert after_json["display"]["icon"] == before["display"]["icon"], "兄弟字段必须不变"
        assert after_json["criteria"] == before["criteria"], "非目标字段必须不变"

        lore_path = pack / "data" / "x" / "item_modifier" / "lore.json"
        lore = json.loads(lore_path.read_text(encoding="utf-8"))
        assert [item["text"] for item in lore["lore"]] == ["中文壬", "中文壬"], (
            f"数组元素（lore[i].text）必须逐条写入: {lore['lore']}"
        )
        assert lore["function"] == "minecraft:set_lore", "非文本字段不得改动"

        after = _reload(out_dir)
        for entry in picks:
            assert _by_uid(after, entry["uid"])["status"] == "written", "json_string 条目应 written"

        digest = _digest(adv_path)
        again = _reload(out_dir)
        for entry in picks:
            _by_uid(again, entry["uid"])["status"] = "accepted"
        _save(out_dir, again)
        second = run(str(pack), work=work)
        assert _digest(adv_path) == digest, "二次写必须字节一致（8.6 幂等）"
        assert second["counts"]["written"] == 0, f"0 条新 written 增量: {second['counts']}"


@_case
def case_write_lang_creates_zh_cn_in_zip() -> None:
    """⑯ 资源包 zip：新建 `zh_cn.*`、`FORCED` 三键写死、非目标条目原样、二次写字节一致。"""
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        pack = fx.make_resourcepack(pathlib.Path(tmpdir) / "in")
        work = str(pathlib.Path(tmpdir) / "work")
        out_dir, payload = _scan_and_load(pack, work)
        picks = _accept_loc(payload, "lang_key", "中文癸")
        assert picks, "资源包夹具应有 lang_key 条目"
        _save(out_dir, payload)

        with zipfile.ZipFile(pack, "r") as archive:
            before_infos = {info.filename: info for info in archive.infolist()}
            before_bytes = {name: archive.read(name) for name in before_infos}

        result = run(str(pack), work=work)
        assert result["ok"] is True, result["messages"]
        assert result["counts"]["lang_created"] == 3, (
            f"三个语言文件各新建一个 zh_cn: {result['counts']}"
        )

        with zipfile.ZipFile(pack, "r") as archive:
            names = archive.namelist()
            after_infos = {info.filename: info for info in archive.infolist()}
            after_bytes = {name: archive.read(name) for name in names}
        created = [name for name in names if "/zh_cn." in name]
        assert len(created) == 3, f"应新建 3 个 zh_cn.*: {created}"
        for name, info in before_infos.items():
            assert after_infos[name].date_time == info.date_time, f"{name} 时间戳被改动"
            assert after_infos[name].compress_type == info.compress_type, f"{name} 压缩方式被改动"
            assert after_infos[name].external_attr == info.external_attr, f"{name} 属性被改动"
        for name in before_bytes:
            if not name.endswith(("en_us.json", "en_US.lang", "en_us.properties")):
                continue
            assert after_bytes[name] == before_bytes[name], f"源语言文件不得改动: {name}"

        for name in created:
            raw = after_bytes[name]
            parsed = packs.read_back(name, raw)
            assert parsed["language.name"] == "简体中文", f"FORCED language.name 不符: {name}"
            assert parsed["language.region"] == "中国"
            assert parsed["language.code"] == "zh_cn"
            assert parsed["item.minecraft.stick"] == "中文癸", f"{name} 译文未写入"
            if name.endswith(".lang"):
                assert not raw.startswith(b"\xef\xbb\xbf"), "`.lang` 不得带 BOM"
                assert b"\\u" not in raw, "`.lang` 不得写 \\uXXXX 字面量"
            if name.endswith(".properties"):
                assert b"\\u4E2D" in raw or b"\\u4e2d" in raw, ".properties 必须写 \\uXXXX"
                assert packs.verify_roundtrip(name, raw, parsed) == [], "读回必须与译文相等"

        digest = _digest(pack)
        again = _reload(out_dir)
        for entry in picks:
            _by_uid(again, entry["uid"])["status"] = "accepted"
        _save(out_dir, again)
        second = run(str(pack), work=work)
        assert second["counts"]["written"] == 0, f"0 条新 written 增量: {second['counts']}"
        assert _digest(pack) == digest, "二次写必须字节一致（8.1 固定时间戳 + 8.6 幂等）"


@_case
def case_write_lang_keeps_existing_zh_cn() -> None:
    """⑰ 已有 `zh_cn.json`：不覆盖已有译文、不删现有键、缺失键补上（8.5 MUST）。"""
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        pack = fx.make_localized_resourcepack(pathlib.Path(tmpdir) / "in")
        work = str(pathlib.Path(tmpdir) / "work")
        out_dir, payload = _scan_and_load(pack, work)
        picks = _accept_loc(payload, "lang_key", "石头甲")
        assert picks, "夹具应有 lang_key 条目"
        _save(out_dir, payload)

        target = pack / "assets" / "minecraft" / "lang" / "zh_cn.json"
        before = json.loads(target.read_text(encoding="utf-8"))
        result = run(str(pack), work=work)
        assert result["ok"] is True, result["messages"]
        after = json.loads(target.read_text(encoding="utf-8"))

        assert after["item.minecraft.stick"] == before["item.minecraft.stick"], (
            f"已有译文不得覆盖，实际 {after['item.minecraft.stick']!r}"
        )
        assert after["block.minecraft.stone"] == "石头甲", "空值属缺失，必须补上"
        assert after["custom.only_in_zh"] == before["custom.only_in_zh"], "现有键一个都不许删"
        assert set(before) <= set(after), "不得删键"
        # I-05 之后这条数字恒为 0：`item.minecraft.stick` 在 **scan** 阶段就已经是
        # `skipped / target:exists`，根本进不了 write。`plan_lang.skipped_existing`
        # 仍在（`packs` 自测钉着），只是正常流程下不再有条目走到那一支。
        assert result["counts"]["lang_kept_existing"] == 0, (
            f"scan 已提前跳过，write 侧不该再有 kept_existing: {result['counts']}"
        )
        kept = [
            entry
            for entry in _reload(out_dir)["entries"]
            if str((entry.get("loc") or {}).get("key")) == "item.minecraft.stick"
        ]
        assert kept and kept[0]["status"] == "skipped", "不覆盖的条目应在 scan 阶段就 skipped"
        assert kept[0]["why"] == "target:exists", f"原因码必须是 target:exists: {kept[0]['why']!r}"


@_case
def case_b8_kept_existing_lands_written_noop() -> None:
    """I-11：目标语言文件里该键已有非空译文（8.5 不覆盖）⇒ 落 `written_noop`。

    8.5（不覆盖已有非空译文）这一支以前**什么都不写状态**：条目停在 `accepted`，
    报告里既不算完成也不算失败，看起来像漏写。现在落既有终态 `written_noop` +
    `NOOP_SAME_BYTES`（「已处理、零字节变更」），不新增状态。

    构造方式：`item.minecraft.stick` 在 **scan** 就是 `skipped / target:exists`（I-05），
    这里把它人工改回 `accepted`（等价于「上一轮 scan 之后目标文件才被补上这一键」），
    文件本身一个字节都不动 —— R10 的存档指纹门照旧通过，走的正是 write 侧的 kept 分支。
    """
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        pack = fx.make_localized_resourcepack(pathlib.Path(tmpdir) / "in")
        work = str(pathlib.Path(tmpdir) / "work")
        out_dir, payload = _scan_and_load(pack, work)
        target = pack / "assets" / "minecraft" / "lang" / "zh_cn.json"
        before = json.loads(target.read_text(encoding="utf-8"))
        assert before["item.minecraft.stick"], "夹具前提：该键本来就有非空译文"
        picks = [
            entry
            for entry in payload["entries"]
            if str((entry.get("loc") or {}).get("key")) == "item.minecraft.stick"
        ]
        assert len(picks) == 1, f"夹具应有 item.minecraft.stick 一条: {picks}"
        picks[0]["translation"] = ["石头乙"]
        picks[0]["status"] = "accepted"
        picks[0]["why"] = None
        _save(out_dir, payload)

        result = run(str(pack), work=work)
        assert result["ok"] is True, result["messages"]
        assert result["counts"]["lang_kept_existing"] == 1, result["counts"]
        now = _by_uid(_reload(out_dir), picks[0]["uid"])
        assert now["status"] == "written_noop", f"必须落终态 written_noop: {now['status']}"
        assert now["why"] == NOOP_SAME_BYTES, f"why 必须是 NOOP_SAME_BYTES: {now['why']}"
        assert now["translation"] == ["石头乙"], "译文本身不改（只是没写进文件）"
        after = json.loads(target.read_text(encoding="utf-8"))
        assert after["item.minecraft.stick"] == before["item.minecraft.stick"], (
            "8.5：已有非空译文不得覆盖"
        )


@_case
def case_four_file_shapes_no_corruption() -> None:
    """⑱ 四类文件形态各跑一遍 `scan → write → verify`，按载体报数。"""
    fx = _fixtures()
    with tempfile.TemporaryDirectory() as tmpdir:
        # 惰性导入：`report` 依赖 `apply`，模块级互导会成环
        import report as report_mod  # noqa: PLC0415 - 只在自测里用

        base = pathlib.Path(tmpdir)
        shapes = [
            ("world", fx.make_world(base / "a"), None),
            ("datapack", fx.make_datapack(base / "b"), None),
            ("resourcepack", fx.make_resourcepack(base / "c"), None),
            ("shaderpack", fx.make_shaderpack(base / "d"), "26.3"),
        ]
        summary: List[str] = []
        for name, target, mcver in shapes:
            work = str(base / f"work_{name}")
            scan.run(str(target), work=work, mcver=mcver)
            out_dir = pathlib.Path(scan.out_dir_for(str(target), work))
            payload = entries.load(out_dir / "entries.json")
            picks = _accept_all(payload, "中文子")
            assert picks, f"{name}: 夹具应有可写条目"
            _save(out_dir, payload)

            result = run(str(target), work=work)
            assert result["ok"] is True, f"{name} 写回失败: {result['messages']}"
            after_payload = _reload(out_dir)
            left = [
                entry
                for entry in after_payload["entries"]
                if entry["uid"] in {item["uid"] for item in picks}
                and entry["status"] == "accepted"
            ]
            assert not left, f"{name}: 仍有条目停在 accepted（{len(left)} 条）"
            verify = report_mod.run(str(target), work=work)
            assert verify["ok"] is True, f"{name} verify 应通过: {verify['messages']}"
            assert verify["counts"]["missing"] == 0, (
                f"{name} 该翻未翻必须为 0: {verify['counts']}"
            )
            kinds = sorted({str((entry.get("loc") or {}).get("type")) for entry in picks})
            summary.append(
                f"{name}: 条目 {len(payload['entries'])} / 写回 {result['counts']['written']}"
                f" / 载体 {'+'.join(kinds)} / 读回相等 {verify['counts']['missing'] == 0}"
            )
        for line in summary:
            print(f"  {line}")


@_case
def case_bom_json_roundtrip_preserves_bom() -> None:
    """⑳ 带 UTF-8 BOM 的 JSON（真图 `resourcepacks/resources.zip` 的 `en_us.json`）。

    读侧必须剥掉 BOM —— `json.loads()` 见到 U+FEFF 直接抛
    `Unexpected UTF-8 BOM (decode using utf-8-sig)`，`check` 第 4 道与 `write`
    会整片失败（真图 1159 条语言键全被拦在这里）。写侧必须按源字节还原 BOM 形态，
    否则「写回 original 时源逐字节不变」这条闸门就是假通过（BOM 被静默吃掉）。
    """
    document = '{\n  "a": {\n    "b": "Hello"\n  },\n  "c": {\n    "d": "World"\n  }\n}\n'
    raw = BOM_BYTES + document.encode("utf-8")
    assert decode_text(raw) == document, "读侧必须剥掉 BOM"

    with tempfile.TemporaryDirectory() as tmpdir:
        path = pathlib.Path(tmpdir) / "en_us.json"
        path.write_bytes(raw)
        source = sources.Source(
            "resourcepacks/resources.zip::assets/minecraft/lang/en_us.json",
            path,
            None,
            None,
            "json",
        )
        entry = {
            "uid": "u1",
            "loc": {"type": "json_string", "carrier": "json"},
            "field_path": "a.b",
            "slot": 0,
            "chunk": None,
            "block_pos": None,
            "original": "Hello",
            "group_id": "g1",
        }
        same = plan_json(source, [dict(entry, translation=["Hello"], status="accepted")])
        assert [item["kind"] for item in same["verdicts"]] == ["equal"], same["verdicts"]
        assert same["new_bytes"] == raw, "取回 original 必须逐字节不动（含 BOM）"

        changed = plan_json(source, [dict(entry, translation=["你好"], status="accepted")])
        assert changed["new_bytes"].startswith(BOM_BYTES), "写回必须保留源的 BOM 形态"
        after = json.loads(changed["new_bytes"].decode("utf-8-sig"))
        assert after["a"]["b"] == "你好", f"目标值未写入: {after}"
        assert after["c"]["d"] == "World", f"兄弟键必须不变: {after}"


@_case
def case_b1_low_conf_not_written() -> None:
    """B1-2：`conf == "low"` 的 `accepted` 条目**不写回**，保持 `accepted` 等人工确认。

    与 `translate` 的派发口径同源（都取 `entries.conf_of()`）：不派发的条目不写回，
    否则「没翻过的英文译文」会被写进存档。被排除的必须可见（`messages` 里报数），
    不许静默漏写。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir)
        out_dir, payload = _scan_and_load(world, work)
        picks = _nbt_picks(payload, [0, 0])[:2]
        assert len(picks) == 2, f"chunk 0 的 todo nbt_path 条目不足: {len(picks)}"
        _accept(payload, picks, "中文甲")
        picks[0]["conf"] = "low"
        _save(out_dir, payload)

        region_path = world / "region" / "r.0.0.mca"
        result = run(str(world), work=work)
        assert result["ok"] is True, f"写回应成功: {result['messages']}"
        assert result["counts"]["written"] == 1, f"只该写 1 条: {result['counts']}"
        assert any("低置信 1 条不写回" in message for message in result["messages"]), (
            f"必须报出被排除的条数: {result['messages']}"
        )

        after = _reload(out_dir)
        low = _by_uid(after, str(picks[0]["uid"]))
        high = _by_uid(after, str(picks[1]["uid"]))
        assert low["status"] == "accepted", f"低置信必须保持 accepted: {low['status']}"
        assert high["status"] == "written", f"高置信必须写回: {high['status']}"
        assert _value_in_chunk(region_path, 0, str(low["field_path"])) == str(
            low["original"]
        ), "低置信那一条的源文件必须仍是英文（一个字节都没改）"
        assert _value_in_chunk(region_path, 0, str(high["field_path"])) == "中文甲", (
            "高置信那一条必须已写中文"
        )


@_case
def case_p0_write_refuses_on_drift() -> None:
    """P0-1：`scan` 之后存档被改写 ⇒ 整轮拒绝，**一个文件都不许写**。

    真事故的写回侧：存档被游戏重写后逐条报 1,159 条 `ref_mismatch`，而那时前面的文件
    已经 `os.replace` 过了 —— 留下一个掺了半截译文的存档。所以这条检查必须跑在
    「算计划之前、写第一个字节之前」，并且 `dry_run` 也只报告、同样不写。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir)
        out_dir, payload = _scan_and_load(world, work)
        _accept(payload, _nbt_picks(payload)[:2], "中文P一")
        _save(out_dir, payload)
        entries_before = _digest(out_dir / "entries.json")

        # 模拟「scan 之后又开了一局」：源被整体重写（内容 + 大小 + mtime 全变）
        (world / "region" / "r.0.0.mca").write_bytes(b"rewritten-by-the-game")
        broken_tree = _tree_digest(world)

        result = run(str(world), work=work)
        assert result["ok"] is False, "存档被改写后必须拒绝写回"
        assert all(value == 0 for value in result["counts"].values()), (
            f"拒绝时计数必须全零: {result['counts']}"
        )
        assert _tree_digest(world) == broken_tree, "拒绝后存档必须一个字节都没被改（含临时文件）"
        assert _digest(out_dir / "entries.json") == entries_before, "条目状态一个都不许动"
        text = " ".join(result["messages"])
        assert "write 已拒绝，存档未被改动" in text, f"必须逐字给出这句话: {text}"
        assert "第0道：存档在扫描后被修改" in text, f"必须说明根因: {text}"
        assert "region/r.0.0.mca" in text, f"必须点名被改的文件: {text}"

        # dry-run 同样报、同样不写（3.6）
        planned = run(str(world), work=work, dry_run=True)
        assert planned["ok"] is False, "dry-run 也要如实报「会拒绝」"
        assert _tree_digest(world) == broken_tree, "dry-run 更是不得动存档"
        assert any("[dry-run]" in item for item in planned["messages"]), "dry-run 必须带前缀"


@_case
def case_p0_write_refreshes_fingerprint() -> None:
    """P0-1：写回成功后指纹刷到 `stage=written`，**下一次 write 不能拒绝自己**。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir)
        out_dir, payload = _scan_and_load(world, work)
        _accept(payload, _nbt_picks(payload)[:2], "中文P二")
        _save(out_dir, payload)

        scanned = fingerprint.load(out_dir)
        assert scanned is not None and scanned["stage"] == fingerprint.STAGE_SCANNED

        first = run(str(world), work=work)
        assert first["ok"] is True, f"首次写回应成功: {first['messages']}"
        assert first["counts"]["files_replaced"] >= 1
        written = fingerprint.load(out_dir)
        assert written is not None
        assert written["stage"] == fingerprint.STAGE_WRITTEN, f"必须刷新 stage: {written['stage']}"
        assert written["digest"] != scanned["digest"], "源已被写回，指纹必须跟着变"
        assert fingerprint.drift(str(world), out_dir)["status"] == fingerprint.STATUS_OK
        assert any("存档指纹已刷新" in item for item in first["messages"]), (
            f"必须告知指纹已刷新: {first['messages']}"
        )

        # 第二次 write：幂等，且**不得**被自己刚才的写回判成「存档被改过」
        second = run(str(world), work=work)
        assert not any("write 已拒绝" in item for item in second["messages"]), (
            f"写回后必须刷新指纹，否则第二次会被自己拦住: {second['messages']}"
        )


@_case
def case_p0_write_allows_missing_fingerprint() -> None:
    """P0-1：旧产物没有指纹 ⇒ **照常写回**，但 message 里要说清「这次没做前置比对」。

    放行与告知缺一不可：老 work 目录不该因为缺一个文件就再也写不了，而「静默放行」
    会让「检测不存在」和「检测通过」在界面上长得一模一样。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        world, work = _prepare(tmpdir)
        out_dir, payload = _scan_and_load(world, work)
        _accept(payload, _nbt_picks(payload)[:2], "中文P三")
        _save(out_dir, payload)
        (out_dir / fingerprint.FILE_NAME).unlink()

        result = run(str(world), work=work)
        assert result["ok"] is True, f"旧产物必须还能写: {result['messages']}"
        assert result["counts"]["written"] == 2, f"该写的照写: {result['counts']}"
        text = " ".join(result["messages"])
        assert "指纹缺失" in text, f"必须告知前置比对没做: {result['messages']}"
        assert "本次照常 write" in text, f"必须说明放行了: {text}"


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
    print(f"PASS apply ({len(_CASES)} cases)")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
