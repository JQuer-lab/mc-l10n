"""`write` 阶段：把已 `accepted` 的译文写回 `Source`。

本模块是 `write` 阶段的**唯一实现处**（不另建 `write.py`）。

载体覆盖（三条路线，全开）：

* 存档 `.mca` / `.dat` / `level.dat` / `.nbt`：`nbt_path` + `line_key` / `cmd_*`
  （后三者字段里存的是**整行命令**，写回必须先整行重建再 `set_str`，见 `_rebuild_lines`）。
* 数据包 `.mcfunction` / `.json`：`line_key` / `cmd_*`（纯文本整行重建）与
  `json_string`（JSON 路径定位后重新序列化整份文档）。
* 资源包 / 光影包 `lang_key`：**不写源文件**，按资源包语言文件的路径规则生成同目录同扩展名的
  `zh_cn.*`；合并规则（只补缺失键 / 不覆盖已有 `zh_cn` / 不删现有键 / `FORCED` 三键）
  全部落在 `packs.plan_lang`，本模块只负责定位与落盘。
* zip 容器：**整包重打包**，非目标条目连 `ZipInfo` 原样带回，新增条目固定
  `date_time`，三条校验全过才替换原归档。

职责边界：

* `ref_current()` 是「三接受」的**全项目唯一实现**，幂等性的实现前提：
  第一次写完后源里已是中文，二次写靠第 2 条命中；刻意清空槽靠第 3 条命中。
* `apply_one()` 是**纯函数**：不给 `current_value` 之外的输入，不改条目、不读文件。
* 单文件事务：临时文件（`sources.TMP_SUFFIX`）→ `fsync` → 读回比对 → `os.replace`
  → 再读回比对；任何文件级失败**立即中止后续文件**，不留半截内容、不静默跳过。
*  文件级事实**落盘**到 `manifest.write_failures` / `manifest.write_replaced`
  （与 `manifest.scan_failures` 同形状）：`report.md` 的「已替换文件清单 / 失败文件清单」
  是 `verify` 写的，而 `write` 与 `verify` 在 `run` 里是两次独立调用 —— 不落盘就没有
  数据源，只能退化成「只有条数」。这两项由 `write` 每次重写（幂等）。
* 一律**整文件重建 + `os.replace`**，不用 `r+b` 就地覆写；未参与写回的 chunk 由
  `region.rebuild` 原样保留其压缩字节。
* **前置比对**：动第一个字节之前，先拿 `scan` 落下的存档指纹比一次；存档在扫描后
  被改写（典型：用户开过游戏）就**整轮拒绝**，`counts` 全零、`ok=False`、一个文件都不写。
  写回成功后把指纹刷新到 `stage="written"`（否则下一次 `write` 会被自己刚才的写回拦住）。
  与 `check` 第 0 道共用 `fingerprint.drift()` 与同一段文案（一份判定，两个调用方）。
* **不做备份**（硬约束）。
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import pathlib
import re
import time
import zipfile
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple

import book
import classify
import cmdkit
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

#: `manifest.stage` 的写回完成值。
STAGE_WRITTEN = "written"
#: `rejects.json` 行里的阶段名（各阶段只替换自己阶段的旧行）。
REJECT_STAGE = "write"

#: 本阶段会用到的两个 `rejects.json` 规则码。
RULE_NBT_LEN = "NBT_LEN"
RULE_CHUNK_SECTORS = "CHUNK_SECTORS"
#: 逐槽写回的书页「一页装不下」—— 与 `NBT_LEN`（单个字符串超字节上限）不是一回事：
#: 这里每一条都合法，是**一页的总容量**不够，且这类页不拆页（拆了按钮会错位）。
RULE_BOOK_PAGE_FULL = "BOOK_PAGE_FULL"
#: 行级体检不过时的规则码（`rejects.json` 的 `rule`；`why` 见下面三档）。
RULE_H1_LINE = "H1_LINE"
#: 行级体检的三档归因码，与 `classify.WHY_CODES` 同名同义（各档释义见该枚举处）。
H1_WHY_BAD_TRANSLATION = "H1_LINE_BAD_TRANSLATION"
H1_WHY_UNLOCALIZED = "H1_LINE_UNLOCALIZED"
H1_WHY_MISJUDGE = "H1_CHECKER_MISJUDGE"

#: `equal` 条目的 `why` —— 「译文与原文逐字相同，源文件零字节变更」。
#: 与 `classify.WHY_CODES` 同名同义（那边登记了同一个串，写 `why` 前要过封闭枚举校验）。
NOOP_SAME_BYTES = "NOOP_SAME_BYTES"

#: 文件级失败原因码，落进 `manifest.write_failures` 的 `reason`。
REASON_FS_WRITE = "FS_WRITE"
#: zip 容器三条校验不过的原因码（「失败文件清单」）。
REASON_ZIP_CHECK = "ZIP_CHECK"
#: 写盘阶段内存不足的原因码。计划阶段同一根因，但那时还没动盘，整轮报错即可、不必记文件级失败。
REASON_OOM = "OOM"
#: 第二段重建与第一段不一致（两段之间源被改，或重建本身不确定）——都不许写这一份。
REASON_RECHECK = "RECHECK"

#: UTF-8 BOM 字节。Minecraft 资源包里的 `assets/**/lang/en_us.json` 常带 BOM
#: （实测 `resourcepacks/resources.zip` 就是），而 `json.loads()` 见到 U+FEFF 直接抛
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

#: 本模块支持的 `loc.type`（三条路线的全集，不再筛载体）。
SUPPORTED_LOCS = frozenset(
    {"nbt_path", "json_string", "lang_key", "line_key", "cmd_component", "cmd_snbt"}
)

#: `LINE_LOCS` 的「整行重建」载体：`loc.type` 落在这些值上时，写回单元是一整行文本。
LINE_LOCS = frozenset({"line_key", "cmd_component", "cmd_snbt"})

#: 不经整行重建、直接把字符串写回字段的载体（裸字符串没有行语法）。
BLOCK_LOCS = frozenset({"nbt_path", "json_string", "lang_key"})

#: zip 新增条目的固定时间戳（MUST：不得取当前时间，否则破坏 zip 条目的字节幂等）。
FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)

#: `line[n]` 的 `field_path` 形态（行身份落到行号上）。
_LINE_PATH = re.compile(r"^line\[(\d+)\]$")


class ApplyError(Exception):
    """输入或状态不可用（缺 `entries.json`、schema 不过、源文件缺失等）。"""


class FileFailure(Exception):
    """文件级失败：`reason` 只取 `FS_WRITE`。"""

    def __init__(self, detail: str, reason: str = REASON_FS_WRITE) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}")


class RefMismatch(Exception):
    """条目级：源里的当前值与 `original` / 已写译文 / 刻意清空三态都不符。"""

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(detail)


# --------------------------------------------------------------------------
#  三接受（全项目唯一实现）
# --------------------------------------------------------------------------


def _translation_list(entry: Mapping[str, object]) -> List[object] | None:
    translation = entry.get("translation")
    if isinstance(translation, list):
        return translation
    return None


#: `hints.wrap == "quote"` 允许的引号字符。
_WRAP_CHARS: Tuple[str, str] = ('"', "'")


def _wrap_char_of(entry: Mapping[str, object]) -> str | None:
    """该条目的值在源里是否被一层引号整包 ⇒ 返回引号字符，否则 `None`。

    只有 `detect` 在 `display.Name` 这类名字键上写 `hints.wrap`；绝大多数条目没有，
    走原路径（不剥也不补）。
    """
    hints = entry.get("hints")
    if not isinstance(hints, Mapping) or hints.get("wrap") != "quote":
        return None
    char = hints.get("wrap_char")
    return char if char in _WRAP_CHARS else '"'


def _wrap_back(entry: Mapping[str, object], value: str) -> str:
    """写回形态：`hints.wrap == "quote"` ⇒ 补回一层引号（只补一层，不做转义推断）。"""
    char = _wrap_char_of(entry)
    return value if char is None else f"{char}{value}{char}"


def _unwrap_quoted(entry: Mapping[str, object], raw: str) -> str:
    """读侧：带 `hints.wrap` 的条目在源里存的是 `'"a good potion"'` ⇒ 剥回内层。

    `verify`（`report._expected` 拿 `translation[0]` 裸值比）与 `ref_current`
    都按「条目值 = 可见文本」比对；读侧不剥会让这些条目永远判「该翻未翻」。
    源里已经不是包着的形态（被手改过）就原样返回，让 `ref_current` 照常报不符。
    """
    char = _wrap_char_of(entry)
    if char is None or len(raw) < 2 or raw[0] != char or raw[-1] != char:
        return raw
    return raw[1:-1]


def ref_current(entry: Mapping[str, object], source_value: object) -> bool:
    """四接受：`original` / 已写译文 / 盘上锚点 / 刻意清空，四者之一即幂等命中。

    「刻意清空」的白名单是 `entries.null_slot_allowed()`（`face` 组，或
    打了 `null_slot="sibling"` 的续句槽）—— 与 schema 自检共用同一份判据，不另写。

    「盘上锚点」是 `written_value`：上一次**真正写进源**的那一版。它的用处只有一个 ——
    写回之后发现错译、改了 `translation` 再重放时，源里躺的是上一次的译文而不是新译文，
    没有锚点这条就会被判 `ref_mismatch`（写回后条目再也改不动）。锚点**不放宽判据**：
    只有「源里确实是上一次我们自己写的那一版」才命中，改成别的值照样 `ref_mismatch`。

    **不按 status 分支、不额外放宽**：`accepted` 与 `written` 走同一判据，
    否则第一次写完后重跑会把已写条目全判成 `ref_mismatch`。
    """
    value = source_value if isinstance(source_value, str) else str(source_value)
    if value == str(entry.get("original") or ""):
        return True
    translation = _translation_list(entry)
    if translation is not None and len(translation) == 1:
        if isinstance(translation[0], str) and value == translation[0]:
            return True
    anchor = entry.get("written_value")
    if isinstance(anchor, str) and anchor and value == anchor:
        return True
    if (
        isinstance(anchor, str)
        and anchor
        and _is_book_page(entry)
        and value == book.stored_value(anchor)
    ):
        # 成书一页在盘上只存**首块**（其余块在紧跟其后的溢出页里）⇒ 锚点必须按同一份
        # 换算比，否则每一条多页译文在二次写时都会被判 `ref_mismatch`，
        # 重放则会重复插溢出页。
        return True
    if translation is None or len(translation) != 1:
        return False
    if entries.null_slot_allowed(entry) and translation[0] is None and value == "":
        return True
    if isinstance(translation[0], str) and _is_book_page(entry):
        # 书页写回的是**首块**（其余块在紧跟其后的溢出页里）⇒ 二次写时必须拿
        # 首块比，否则每一条多页译文都会被判 `ref_mismatch`（破坏二次写幂等）。
        head = translation[0]
        if head and value == book.stored_value(head):
            return True
    return False


def _anchor_of(item: Mapping[str, object], wrote: bool) -> object:
    """这条写完之后，**它自己的 `loc` 上**应该是什么值 —— 记进 `written_value`。

    口径只有一条：`ref_current()` 比的是「源文件里 `loc` 处的现值」，所以锚点必须记
    那一处的值，而不是「我们想让它看见的中文」。

    * 写进了自己的源载体（NBT 字段 / 命令文本 / 书页）⇒ 锚点 = 写进去的 `target`；
    * 一个字节没动的（`equal`）⇒ 锚点 = 现值 `current`；
    * **`lang_key` 特殊**：译文写进的是同目录的 `zh_cn.*`，`en_us.*` 这个源文件一个字节
      都没变 ⇒ `loc` 处的值仍是源语言原文，锚点只能记 `current`。记 `target` 会把中文
      当成「源文件现值」，`ref_current()` 事后拿它比对等于凭空多一个永不成立的分支。
    """
    loc = item["entry"].get("loc")
    is_lang = isinstance(loc, Mapping) and str(loc.get("type")) == "lang_key"
    if wrote and not is_lang:
        return item.get("target")
    return item.get("current")


def apply_one(entry: Mapping[str, object], current_value: str) -> str | None:
    """纯函数：算出该条应写入的新值；`None` 表示内容未变、不必记录。

    `translation[0] is None`（刻意清空）⇒ 写空串，属**有效变更**；但只有
    `entries.null_slot_allowed()` 认可的条目可得 —— `face` 组（V1）
    或显式打了 `null_slot="sibling"` 的续句槽（`validate` 已用结构判据复核过）。
    其余非 `face` 组的 `[null]` 一律拒收，绝不折成 `""` 静默清空原文。
    与源里当前值相同则返回 `None`（这就是二次写的幂等命中）。
    """
    if not ref_current(entry, current_value):
        raise RefMismatch(
            f"源值 {current_value!r} 与 original / 已写译文 / 刻意清空三态均不符"
        )
    translation = _translation_list(entry)
    if translation is None or len(translation) != 1:
        # `len(translation) == len(parts) == 1`；`null` 列表表示未翻译、无可写目标
        #
        # **文案必须带上状态**：`E2` 只描述「数组长度」，实测真因多半是「这条已不是
        # 可写态」（`KEEP` / `SKIP` 清空译文），只有状态才定位得到。状态与 `why`
        # 都不含译文内容——此串是「译文有没有引入新问题」的差分键，不得内嵌值
        # （完整论证见 `cmdkit._component_json_issue()` 的 docstring）。
        status = str(entry.get("status") or "") or "?"
        why = str(entry.get("why") or "")
        what = f"status={status}" + (f"，why={why}" if why else "")
        raise ApplyError(
            f"translation 必须是长度 1 的数组（E2）；本条 {what}"
            "（kept / skipped 的 translation 已被人工决定清空；其余是译文数组长度不为 1）"
        )
    target = translation[0]
    if target is None:
        if not entries.null_slot_allowed(entry):
            raise ApplyError(
                "translation[0] 为 null 但该条既非 face 组、也没有 null_slot 标记"
                "（`face` 组续句槽）"
            )
        target = ""
    if not isinstance(target, str):
        raise ApplyError(f"translation[0] 必须是 str 或 null，收到 {type(target).__name__}")
    if target == current_value:
        return None
    if _is_book_page(entry) and target and current_value == book.stored_value(target):
        # 书页已经存着这块译文的**首块** ⇒ 本页已按拆页写回过，再走一次重建会
        # 在它后面**再插一遍**溢出页（列表越跑越长）。这一步是二次写的幂等闸门。
        return None
    return target


# --------------------------------------------------------------------------
# 定位与读取
# --------------------------------------------------------------------------


def _chunk_index(chunk: object) -> int | None:
    """`Entry.chunk = [x, z]` ⇒ header 索引（`x + z * 32`）。"""
    if not isinstance(chunk, (list, tuple)) or len(chunk) != 2:
        return None
    chunk_x, chunk_z = int(chunk[0]), int(chunk[1])
    if not (0 <= chunk_x < region.CHUNKS_PER_AXIS and 0 <= chunk_z < region.CHUNKS_PER_AXIS):
        return None
    return chunk_z * region.CHUNKS_PER_AXIS + chunk_x


def _string_at(node: nbt.Node, path: str) -> str:
    """按 `field_path` 取当前可见字符串值。

    26.3 的 `front_text.messages[n]` / `back_text.messages[n]` 可以是
    `TAG_Compound` 文本组件；此时返回组件内 `text` 或空键 `""` 的
    `TAG_String` 值，兄弟字段不改。`TAG_String` 载体行为不变。
    `LINE_LOCS` 仍由 `_nbt_value_of()` 把这里得到的整行命令交给
    `cmdkit.scan_line()` 后按 `slot` 取字面量。
    """
    return nbt.component_text_at(node, path)


def _line_no_of(entry: Mapping[str, object]) -> int | None:
    """`line[n]` ⇒ `n`（**1 起**，`detect` 的行号口径）；非行载体返回 `None`。"""
    match = _LINE_PATH.match(str(entry.get("field_path") or ""))
    return int(match.group(1)) if match else None


def _line_index_of(entry: Mapping[str, object]) -> int | None:
    """`line[n]` ⇒ 行数组下标（`n - 1`，1 起换算成 0 起）。"""
    line_no = _line_no_of(entry)
    return None if line_no is None else line_no - 1


def _line_literal(entry: Mapping[str, object], raw_line: str) -> str:
    """行载体的「条目当前值」= 该行该字面量的文本（不是整行）。

    定位轴优先用**物理序号**（`_lex_map`）：写回后某条余量可能只剩纯空白，
    它会被 `_filter_component_tokens()` 剔出已收列表，按 `slot` 取就会读到**下一个**
    槽（那正是闸门 4 报「源里取不到该字段」与补翻死锁的成因）。物理序号不受内容影响。
    `slot` 越界的报错口径与取值兜底保持原样（旧产物缺 `original_component` 时走它）。
    """
    scan = cmdkit.scan_line(raw_line, keep_all=True)
    lex_map = _lex_map([entry])
    if lex_map is not None:
        lex = lex_map.get(str(entry.get("uid")))
        for token in scan["tokens"]:
            if lex is not None and int(token["lex"]) == lex:
                return str(token["text"])
    texts = [literal["text"] for literal in scan["literals"]]
    slot = entry.get("slot")
    if not isinstance(slot, int) or isinstance(slot, bool) or not 0 <= slot < len(texts):
        raise ApplyError(f"slot {slot!r} 超出该行字面量范围（{len(texts)} 条）")
    return texts[slot]


def _nbt_value_of(node: nbt.Node, entry: Mapping[str, object]) -> str:
    """NBT 字段里该条目的当前值。

    `line_key` / `cmd_component` / `cmd_snbt` 的字段存的是**整行命令**，条目值是该行
    第 `slot` 个字面量，必须先整行解析再取槽（字面量值只作 `ref` 比对）。

    书页先按内容锚**重新对齐页下标** —— 写回会往列表中间插溢出页，`field_path`
    记的是扫描时的下标，二次写时它已不是那一页（详见 `_book_page_index()`）。
    书页悬停同理（`_book_hover_path()`），只是锚落在页内某条相对路径上而不是整页文本。
    """
    if _is_book_page(entry):
        pages_tag = _book_pages_of(node, entry)
        index = _book_page_index(pages_tag, entry)
        return book.visible_text(pages_tag.value.items[index])  # type: ignore[union-attr]
    if _is_book_hover(entry):
        return _unwrap_quoted(entry, _string_at(node, _book_hover_path(node, entry)))
    raw = _string_at(node, str(entry.get("field_path") or ""))
    if entries.loc_type(entry) in LINE_LOCS:
        return _line_literal(entry, raw)
    #: 带 `hints.wrap` 的名字键存的是「整值被一层引号包住」，读侧剥回内层，
    # 这样 `ref_current` / `verify` 拿到的始终是「可见文本」（与 `original` 同口径）。
    return _unwrap_quoted(entry, raw)


# --------------------------------------------------------------------------
# 成书页的定位、整本重建与讲台指针
# --------------------------------------------------------------------------


def _is_book_page(entry: Mapping[str, object]) -> bool:
    """该条是否「成书的一页」（`loc.carrier == "book"` 且 `field_path` 以 `pages[N]` 结尾）。

    判据本体在 `book.is_book_page_entry()`（`report` 也用它），这里只是本模块的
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
    """该页在列表里「可能长什么样」的文本锚：`original` / 写回锚点 / 译文首块或整段。

    首块优先于整段：单页译文两者相同，多页译文的首块才是存档里实际存的值。

    **`written_value` 也必须在内**：改译（写回后重放）时 `translation` 已经是新译文，
    盘上那一页仍是上一版 —— 少了这个锚点，`_book_page_index()` 会在整本里一页都对不上，
    直接抛「书页在源里定位不到」，再被上层记成 `ref_mismatch`（改译永远改不动）。
    这与 `ref_current()` 认锚点是同一条理由，两处必须同时有，只补一处等于没修。
    """
    anchors: List[str] = []
    original = str(entry.get("original") or "")
    if original:
        anchors.append(original)
    written = entry.get("written_value")
    if isinstance(written, str) and written:
        for candidate in (book.stored_value(written), written):
            if candidate and candidate not in anchors:
                anchors.append(candidate)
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


#: 书页悬停条目的 `field_path`：`…pages[N].<页内相对路径>`。
#:
#: `container` 用贪婪 `.*` 取**最后一个** `pages[`：书路径里
#: `components.minecraft:written_book_content.pages` 只出现一次，但贪婪能防住
#: 「组件里恰好有别的 `pages` 段」这种畸形路径把前缀切短。
_BOOK_HOVER_PATH = re.compile(
    r"^(?P<container>.*pages)\[(?P<index>\d+)\]\.(?P<relative>.+)$"
)


def _is_book_hover(entry: Mapping[str, object]) -> bool:
    """该条是否「书页里的一条悬停提示」（`loc.carrier == "book_hover"`）。

    与 `_is_book_page()` 是**两个载体**：悬停条目的 `field_path` 指到页内某个
    `hover_event.value.text` 叶子，写回只改那一个字符串，不进整本重建
    （`_apply_books()` 只认 `book`）。判据只看载体名 + 路径形态，不看值。
    """
    loc = entry.get("loc")
    if not isinstance(loc, Mapping) or loc.get("carrier") != "book_hover":
        return False
    return _BOOK_HOVER_PATH.match(str(entry.get("field_path") or "")) is not None


def _hover_value_on(page: nbt.Tag, relative: str) -> str | None:
    """该页在这条相对路径上的当前悬停文本；路径不存在 / 不是字符串 ⇒ `None`。"""
    try:
        return nbt.component_text_at(page, relative)
    except nbt.NbtError:
        return None


def _book_hover_path(node: nbt.Node, entry: Mapping[str, object]) -> str:
    """把悬停条目的 `field_path` 解析成**当前**页下标下的绝对路径。

    写回会往 `pages` 中间插溢出页 ⇒ 扫描时记下的下标在二次读时已不是那一页。
    三级定位，**任一级对不上就往下走，全不中直接拒**（绝不「就按记录下标写」）：

    1. 记录下标处该相对路径存在、且值仍是 `original` —— 正常写回阶段必命中
       （悬停写在整本重建**之前**，那时列表还没动过）；
    2. 遍历全部页，取「该路径存在且值等于 `original`」的第一页 —— 整本重建后
       原页被挤到别处时靠这一级；
    3. 遍历全部页，取「值等于已写译文」的第一页 —— `verify` 二次读的场景。

    不拿整页可见文本当锚（那是 `book` 页的口径）：悬停可以挂在 `extra[i].text`
    为空串的组件上，整页可见文本与它无关，按页文本锚
    会认错页。两级都比较**剥掉包裹引号后**的值，与读侧同一口径。
    """
    field_path = str(entry.get("field_path") or "")
    match = _BOOK_HOVER_PATH.match(field_path)
    if match is None:
        raise ApplyError(f"悬停条目的 field_path 形态不对：{field_path!r}")
    container = match.group("container")
    recorded = int(match.group("index"))
    relative = match.group("relative")
    try:
        pages_tag = nbt.get_path(node, container)
    except nbt.NbtError as exc:
        raise ApplyError(f"悬停条目的书页容器 {container} 在源里不存在：{exc}") from exc
    if pages_tag.type_id != nbt.TAG_LIST:
        raise ApplyError(f"书页容器 {container} 不是 TAG_List，无法定位悬停")
    items = pages_tag.value.items  # type: ignore[union-attr]

    def value_at(index: int) -> str | None:
        raw = _hover_value_on(items[index], relative)
        return None if raw is None else _unwrap_quoted(entry, raw)

    original = str(entry.get("original") or "")
    translation = _translation_list(entry)
    written = (
        translation[0]
        if translation and len(translation) == 1 and isinstance(translation[0], str)
        else ""
    )
    if 0 <= recorded < len(items) and value_at(recorded) == original:
        return f"{container}[{recorded}].{relative}"
    for index in range(len(items)):
        if value_at(index) == original:
            return f"{container}[{index}].{relative}"
    if written:
        for index in range(len(items)):
            if value_at(index) == written:
                return f"{container}[{index}].{relative}"
    raise ApplyError(
        f"悬停提示在源里定位不到（记录下标 {recorded}，原文 {original[:24]!r}）"
    )


def _shift_lectern_page(
    node: nbt.Node,
    container: str,
    overflow: Mapping[int, int],
    page_count: int,
) -> None:
    """讲台 `Page` 指针按「**它前面**插了几个溢出页」偏移（只加页不重排 ⇒ 指针要跟着挪）。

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
    """按书分组、**整本**重建 `pages` 列表（拆溢出页 + 修讲台指针）。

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

    书页悬停（`_is_book_hover()`）走普通 `set_str`，但**必须排在整本重建之前**：
    那时 `pages` 还没插过页、下标记的仍是扫描时的位置；重建会把原页 Tag 连同
    已写入的叶子一起搬到新下标，所以挪动不影响「悬停跟着它那一页走」。
    """
    plain = [item for item in targets if not _is_book_page(item["entry"])]
    books = [item for item in targets if _is_book_page(item["entry"])]
    hovers = [item for item in plain if _is_book_hover(item["entry"])]
    writes = _field_writes(
        [item for item in plain if not _is_book_hover(item["entry"])], rebuilt_lines
    )
    for item in hovers:
        entry = item["entry"]
        resolved = _book_hover_path(node, entry)
        if resolved in writes:
            raise ApplyError(f"两条悬停条目解析到同一位置：{resolved}")
        writes[resolved] = _wrap_back(entry, str(item["target"]))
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
    """目标语言文件在本工具路径空间里的 `rel`（zip 成员为 `<归档>：<条目>`）。"""
    name = _lang_target_name(source)
    if source.is_zip_member:
        return f"{source.rel.rsplit('::', 1)[0]}::{name}"
    return name


def lang_target_fp(source: sources.Source) -> List[int] | None:
    """目标语言文件的 `(size, mtime_ns)`；目标不存在 ⇒ `None`（该条不进缓存）。

    `lang_key` 条目的值取自 `zh_cn.*` 而不是源 `en_us.*`：校验结论的输入里有目标文件，
    缓存键只记源指纹就会漏掉「源没变、`write` 改过目标」这一整类失效。zip 成员取
    **归档**的 stat —— 整包重打包必然改归档时间戳，保守但正确。
    """
    name = _lang_target_name(source)
    if source.is_zip_member and source.container is not None:
        path = source.container
    else:
        path = source.abs_path.with_name(name.rsplit("/", 1)[-1])
    try:
        stat = path.stat()
    except OSError:
        return None
    return [int(stat.st_size), int(stat.st_mtime_ns)]


def _lang_target_raw(source: sources.Source) -> bytes | None:
    """目标语言文件现有字节（目录兄弟文件 / zip 内同名条目）；不存在 ⇒ `None`。"""
    name = _lang_target_name(source)
    if source.is_zip_member and source.container is not None:
        return _zip_read(source.container, name)
    sibling = source.abs_path.with_name(name.rsplit("/", 1)[-1])
    return sibling.read_bytes() if sibling.is_file() else None


def _zip_names(archive: pathlib.Path) -> List[str]:
    """归档内全部条目名（保持 `infolist()` 顺序；校验 ① 要比这个顺序）。"""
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
        raise FileFailure(f"zip 条目无法读取: {archive.name}：{name}: {exc}", REASON_ZIP_CHECK) from exc


def _zip_repack(
    archive: pathlib.Path,
    changes: Mapping[str, bytes],
    creates: Mapping[str, bytes],
) -> bytes:
    """整包重打包 + 三条校验，返回新归档字节（**不落盘**）。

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
    """的三条校验（任一不过 ⇒ `FileFailure(ZIP_CHECK)`）。"""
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
            raise FileFailure(f"zip 校验②ZipInfo 字段不一致: {label}：{name}", REASON_ZIP_CHECK)
        if name not in changes and contents[name] != originals[name]:
            raise FileFailure(f"zip 校验②非目标条目内容被改动: {label}：{name}", REASON_ZIP_CHECK)
    for name, expected in list(changes.items()) + list(creates.items()):
        if contents.get(name) != expected:
            raise FileFailure(f"zip 校验③目标条目内容不符: {label}：{name}", REASON_ZIP_CHECK)


# --------------------------------------------------------------------------
#  整行重建（一行只重建一次，不过则整行退回英文）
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

     的核心：**体检必须相对原行做差分**，不能只看重建行。原行自己就可能有结构问题
    （实测里作者写坏的 `tellraw` 行确实存在），只判重建行会把每一版译文都判死 ——
    这正是「原行基线差分」的机制（32 条 `syntax_bad` 里 EN / ZH 判定完全相同）。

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
        if entries.loc_type(item["entry"]) in LINE_LOCS:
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
        # **可达性说明（要求保留三级；当前判据下这一档走不到）**：
        # 走 ③ 需要「`fresh` 非空，却没有任何单个槽独自产生 fresh 问题」。实测与推演都
        # 指向它不可达 ——
        #   * 实测 426 条命令载体重建后 `baseline` 全为空（15/17 条放宽后 `cmd_issue` 已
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
    """按需读源并按 `source_file` 缓存 region / NBT 树（写回与 verify 共用）。

    缓存**有上限**（按源文件数）：`check` 的第 4 道与 `report` 的逐条读回都是一张图
    从头读到尾，缓存的价值只在「同一文件的多个组连着跑」；不设上限时 500 个 region
    的解析结果会全部钉在内存里（压缩 8 MB、解压后几十 MB 的那种），而这张图根本
    不会再回头读第 1 个文件。淘汰只丢缓存、不丢正确性：重读会从源重新算，结果一致。
    """

    #: 同时缓存的源文件数。取 8 是因为一个文件的组在批处理里是连续的，
    #: 留几个余量足够覆盖「同目录的兄弟文件（`en_us` / `zh_cn`）交替访问」。
    MAX_CACHED_FILES = 8

    def __init__(
        self, source_map: Mapping[str, sources.Source], max_cached: int | None = None
    ) -> None:
        self.source_map = dict(source_map)
        self.max_cached = (
            self.MAX_CACHED_FILES if max_cached is None else max(1, int(max_cached))
        )
        self._planes: Dict[str, region.Region] = {}
        self._trees: Dict[str, nbt.Node] = {}
        self._chunk_nodes: Dict[Tuple[str, int], nbt.Node | None] = {}
        self._texts: Dict[str, str] = {}
        self._lines: Dict[str, List[str]] = {}
        self._docs: Dict[str, object] = {}
        #: 最近访问的源文件（尾部最新）。淘汰按它从头开始。
        self._recent: List[str] = []

    def forget(self, rel: str) -> None:
        """丢掉该源文件的全部解析结果；下次访问会重新从源读。

        `rebuild` / `value_of` 只依赖「同一文件内一致」，跨文件不共享任何状态，
        所以淘汰点放在文件边界上是安全的。
        """
        self._planes.pop(rel, None)
        self._trees.pop(rel, None)
        self._texts.pop(rel, None)
        self._lines.pop(rel, None)
        self._docs.pop(rel, None)
        for key in [item for item in self._chunk_nodes if item[0] == rel]:
            del self._chunk_nodes[key]
        if rel in self._recent:
            self._recent.remove(rel)

    def _touch(self, rel: str) -> None:
        """标记该文件刚被访问，并在超限时淘汰最久没碰的那个。"""
        if rel in self._recent:
            self._recent.remove(rel)
        self._recent.append(rel)
        while len(self._recent) > self.max_cached:
            self.forget(self._recent[0])

    def value_of(self, entry: Mapping[str, object]) -> str:
        """该条在**当前源**里的实际值；定位不到抛 `ApplyError`。

        `lang_key` 是唯一的例外：它的译文要写进**同目录的 `zh_cn.*`**，源文件
        （`en_us.*`）永远保持英文，所以「当前值」取目标文件里的那个键。
        """
        rel = str(entry.get("source_file") or "")
        source = self.source_map.get(rel)
        if source is None:
            raise ApplyError(f"entries.json 引用的源文件不在输入中: {rel}")
        loc_type = entries.loc_type(entry)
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
        self._touch(source.rel)
        if key not in self._chunk_nodes:
            plane = self._plane(source)
            chunk = plane.chunks.get(index)
            if chunk is None or chunk.nbt_bytes is None:
                self._chunk_nodes[key] = None
            else:
                self._chunk_nodes[key] = nbt.parse(chunk.nbt_bytes)
        return self._chunk_nodes[key]

    def _plane(self, source: sources.Source) -> region.Region:
        self._touch(source.rel)
        if source.rel not in self._planes:
            self._planes[source.rel] = region.read(source.abs_path)
        return self._planes[source.rel]

    def _nbt_node(self, source: sources.Source) -> nbt.Node:
        self._touch(source.rel)
        if source.rel not in self._trees:
            raw = source.read_bytes()
            data = sources.maybe_gunzip(raw)
            self._trees[source.rel] = nbt.parse(data)
        return self._trees[source.rel]

    # ---- 只读取用（`audit` 复用已缓存结果，绝不触发新读取） ----
    #
    # 三个 `cached_*` 一律**只查不改**：取不到就返回 `None`，由调用方回退到自己的读法。
    # 这样 `verify` 里的审计不会把「全图 chunk 节点」都钉在内存里 —— 只复用 `report`
    # 先前已经解析过的那部分，最坏情况与优化前同开销。

    def cached_plane(self, source: sources.Source) -> region.Region | None:
        """已缓存的 region 解析结果；没读过 ⇒ `None`。"""
        return self._planes.get(source.rel)

    def cached_chunk_node(self, source: sources.Source, index: int) -> nbt.Node | None:
        """已缓存的 chunk 树；没读过或上次解析失败 ⇒ `None`。"""
        return self._chunk_nodes.get((source.rel, index))

    def cached_tree(self, source: sources.Source) -> nbt.Node | None:
        """已缓存的整份 NBT 树（`.dat` / `level.dat` / `.nbt`）；没读过 ⇒ `None`。"""
        return self._trees.get(source.rel)

    # ---- 文本 / JSON 载体（整行重建与 patch 用） ----

    def text_of(self, source: sources.Source) -> str:
        """文本载体的原文（`.mcfunction` / `.json` / `.lang`），按 `source_file` 缓存。

        **走 `source.read_bytes()` 而不是 `abs_path.read_text()`**：zip 内条目的
        `abs_path` 是整个归档，直接 `read_text` 会把压缩字节当文本。
        """
        self._touch(source.rel)
        if source.rel not in self._texts:
            self._texts[source.rel] = decode_text(source.read_bytes())
        return self._texts[source.rel]

    def lines_of(self, source: sources.Source) -> List[str]:
        """文本载体的行数组（`splitlines()`，不含行尾换行符）。"""
        self._touch(source.rel)
        if source.rel not in self._lines:
            self._lines[source.rel] = self.text_of(source).splitlines()
        return self._lines[source.rel]

    def json_of(self, source: sources.Source) -> object:
        """JSON 载体的解析结果（`.json` / `.lang`），按 `source_file` 缓存。"""
        self._touch(source.rel)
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
        """该 chunk 解析后的 NBT 树，按 `(source.rel, index)` 缓存（预筛后真正解的就这几个）。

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
#  单文件落盘协议
# --------------------------------------------------------------------------


def write_bytes_atomic(path: pathlib.Path, new_bytes: bytes) -> None:
    r"""同目录临时文件 → `fsync` → 读回比对 → `os.replace` → 再读回比对。

    五处 IO 一律经 `sources.fs_path()` 拿**带 `\\?\` 前缀的路径串**（Windows）：临时
    文件名比目标多 `TMP_SUFFIX`（12 字符），目标接近 MAX_PATH=260 时只有临时文件
    那一条会失败 —— 语义、顺序、`fsync`、两次读回比对、`finally` 清临时文件都不变。
    """
    target = pathlib.Path(path)
    tmp = target.with_name(target.name + sources.TMP_SUFFIX)
    target_fs = sources.fs_path(target)
    tmp_fs = sources.fs_path(tmp)
    try:
        try:
            with open(tmp_fs, "wb") as handle:
                handle.write(new_bytes)
                handle.flush()
                os.fsync(handle.fileno())
        except PermissionError as exc:
            raise FileFailure(f"临时文件无法写入（目标目录只读 / 被占用）: {tmp.name}") from exc
        except OSError as exc:
            raise FileFailure(f"临时文件写入失败: {tmp.name}: {exc}") from exc

        with open(tmp_fs, "rb") as handle:
            if handle.read() != new_bytes:
                raise FileFailure(f"临时文件读回与预期不一致: {tmp.name}")
        try:
            os.replace(tmp_fs, target_fs)
        except PermissionError as exc:
            raise FileFailure(f"目标文件被占用（可能为游戏、预览程序或同步工具）: {target.name}") from exc
        except OSError as exc:
            raise FileFailure(f"原子替换失败: {target.name}: {exc}") from exc
        with open(target_fs, "rb") as handle:
            if handle.read() != new_bytes:
                raise FileFailure(f"替换后读回与预期不一致: {target.name}")
    finally:
        try:
            if os.path.exists(tmp_fs):
                os.unlink(tmp_fs)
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
        # 长度按**实际落盘形态**量（`wrap` 会多两个引号字节）。
        stored = _wrap_back(entry, target)
        if len(nbt._encode_modified(stored)) > nbt.MAX_STRING_BYTES:  # noqa: SLF001
            verdicts.append(
                {
                    "entry": entry,
                    "kind": "toolong",
                    "current": current,
                    "target": target,
                    "detail": (
                        f"译文编码后 {len(nbt._encode_modified(stored))} 字节"
                        f" > {nbt.MAX_STRING_BYTES}"
                    ),
                }
            )
            continue
        verdicts.append({"entry": entry, "kind": "apply", "current": current, "target": target})
    return verdicts


def _drop_blocked_groups(verdicts: List[dict]) -> set:
    """末句：`NBT_LEN` 命中 ⇒ **该条所在组整组不写**（其它条保持 `accepted`）。"""
    blocked = {
        str(item["entry"]["group_id"]) for item in verdicts if item["kind"] == "toolong"
    }
    for item in verdicts:
        if item["kind"] in ("apply", "equal") and str(item["entry"]["group_id"]) in blocked:
            item["kind"] = "group_blocked"
    return blocked


def _mark_full_slot_pages(verdicts: List[dict]) -> None:
    """逐槽写回的书页在**写回前**再核一次页容量：合计超一页 ⇒ 该页各条判 `toolong`。

    为什么写回还要算一遍：`validate` 与 `write` 之间隔着 `translate --retry-failed`
    与手工改 `entries.json`，而判据只看译文本身，重算一次几乎不花时间，却能挡住
    「validate 之后又被改长」的那一类。判据是 `book.page_capacity()`，与 `validate`
    同一个函数 —— 这是信任边界的复核，不是第二套判据。

    只碰 `kind == "apply"` 的条目，且**不**把整组（整本书）翻成 `group_blocked`：
    超页的只是这一页，同书其它页照常写。
    """
    groups: Dict[tuple, List[dict]] = {}
    for item in verdicts:
        if item["kind"] != "apply":
            continue
        entry = item["entry"]
        if not book.is_book_slot_entry(entry):
            continue
        page = book.page_of_slot(str(entry.get("field_path") or ""))
        if page is None:
            continue
        groups.setdefault((str(entry.get("source_file") or ""), page), []).append(item)
    for items in groups.values():
        ordered = sorted(items, key=lambda item: int(item["entry"].get("slot") or 0))
        need, limit = book.page_capacity([str(item["target"]) for item in ordered])
        if need <= limit:
            continue
        detail = f"页内交互槽合计折行 {need} 行 > 一页 {limit} 行（不拆页，需人工裁剪）"
        for item in items:
            item["kind"] = "toolong"
            item["detail"] = detail
            item["why"] = RULE_BOOK_PAGE_FULL


def plan_file(
    source: sources.Source,
    file_entries: List[dict],
    reader: "Reader | None" = None,
    vanilla_keys: Iterable[str] | None = None,
) -> dict:
    """算出该文件的完整新字节与逐条去向（**不落盘**）。

    `reader` 可选：传入时复用其 `region` / NBT / 文本缓存（`check` 的第 4 道闸门
    **按文件**批量调本函数 —— 同一文件的多组共享一次重建，只在该文件失败时才退回
    逐组调用；`write` 侧同理按文件计划）。

    分派按**载体**而不是按扩展名：`.json` 既可能是语言文件也可能不是，`.lang`
    与 `.properties` 都映射到 `file_kind == "lang"`，只有 `loc.type == "lang_key"`
    能确定「这条走语言文件的 `zh_cn.*` 生成路径」。
    """
    if any(entries.loc_type(entry) == "lang_key" for entry in file_entries):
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
    """把若干条 zip 成员的变更整包重打包成一个归档级计划。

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
            target = changes if name in existing else creates
            if name in target:
                # 同一归档条目被两个成员计划各写一次：合并生效后不该出现，出现即拒绝，
                # 静默覆盖会让「哪一份生效」成了没人知道的随机结果。
                raise FileFailure(
                    f"归档内条目 {name} 被两个计划各写一次（成员计划未合并）",
                    REASON_ZIP_CHECK,
                )
            target[name] = blob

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
        """行载体的**当前整行原文**：`Command` / `command` 字段里存的就是整行。"""
        index = _chunk_index(entry.get("chunk"))
        node = node_of(index) if index is not None else None
        if node is None:
            raise ApplyError("行载体的 chunk 不可解析")
        return _string_at(node, str(entry.get("field_path") or ""))

    _drop_blocked_groups(verdicts)
    _mark_full_slot_pages(verdicts)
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
        # 普通字段逐条写、书页整本重建（`_write_node` 一次分派，两处调用点同源）。
        done, refused = _write_node(node, targets, rebuilt_lines)
        if refused:
            # 整本超容 ⇒ 该组其余条目也不写（整组不写）；主循环后统一翻状态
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
            #: chunk 级拒收。剔除该 chunk 的全部参与条目后重压复验，源里该 chunk 原样保留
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
    """`field_path -> 应写入的字符串`（同一个字段只写一次，「不得逐条重建整行」）。

    行载体写的是**整行重建结果**；`json_string` / `nbt_path` 写的是裸字符串值。
    """
    writes: Dict[str, str] = {}
    for item in targets:
        entry = item["entry"]
        path = str(entry.get("field_path") or "")
        if entries.loc_type(entry) in LINE_LOCS:
            writes[path] = rebuilt_lines[_line_identity(entry)]
        elif entries.loc_type(entry) == "nbt_path":
            #: 源里被一层引号整包的值，写回按原形态补回（只补一层）。
            writes[path] = _wrap_back(entry, str(item["target"]))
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
        else nbt.parse(sources.maybe_gunzip(raw))
    )

    verdicts = _verdicts_of(file_entries, lambda entry: _nbt_value_of(base, entry))

    def raw_line_of(entry: Mapping[str, object]) -> str:
        """行载体的当前整行原文（NBT 字段里存的就是整行）。"""
        return _string_at(base, str(entry.get("field_path") or ""))

    _drop_blocked_groups(verdicts)
    _mark_full_slot_pages(verdicts)
    rebuilt_lines, syntax_bad, line_warnings = _rebuild_lines(verdicts, raw_line_of)

    applies = [item for item in verdicts if item["kind"] == "apply"]
    # 没有 apply 就不克隆（大 `level.dat` 克隆一次也不便宜）
    node = nbt.clone(base) if applies else base
    # 书页整本重建（会插溢出页），普通字段逐条 `set_str` —— 同一处分派。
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
#  整行重建载体（`.mcfunction`）与 JSON 载体
# --------------------------------------------------------------------------


def _lex_map(entries_list: Sequence[Mapping[str, object]]) -> Dict[str, int] | None:
    """组内条目 → **整行物理序号** `{uid: lex}`；算不出就返回 `None`。

    序号取自已落盘的 `original_component`（该行原文）：用 `scan_line()` 重扫一遍，
    `literals[slot]["lex"]` 就是这条译文在整行全部字符串字面量里的物理位置。
    `slot` 指的是**已收列表**下标，正是它在纯空白余量出现后整体前移（35 组闸门失败
    与补翻死锁的共同根因），物理序号不受内容影响。

    三条落空都退回 `None`（调用方走旧的 `slot` 路径，旧产物不会因此更差）：
    没有 `original_component`、`slot` 越界、`slot` 不是整数。**不猜**。
    """
    reference = ""
    for entry in entries_list:
        candidate = str(entry.get("original_component") or "")
        if candidate:
            reference = candidate
            break
    if not reference:
        return None
    literals = cmdkit.scan_line(reference)["literals"]
    mapping: Dict[str, int] = {}
    for entry in entries_list:
        slot = entry.get("slot")
        if not isinstance(slot, int) or isinstance(slot, bool) or not 0 <= slot < len(literals):
            return None
        mapping[str(entry.get("uid"))] = int(literals[slot]["lex"])
    return mapping


def check_line(
    entry: Mapping[str, object], new_value: str, *, line: str | None = None
) -> List[str]:
    """单点行级体检（**原行基线差分**口径）：只返回该槽**新引入**的问题。

    * `loc.type` 属 `LINE_LOCS`（`line_key` / `cmd_component` / `cmd_snbt`）⇒ 真判；
    * 其余（`nbt_path` / `json_string` / `lang_key`）⇒ 返回 `[]`。
      **这是判据本身，不是占位**：这三类载体写的是**裸字符串字段**（NBT 字符串 /
      JSON 字符串值 / 语言表条目），它不属于任何命令行，没有引号、括号、逗号可言，
      `cmd_issue` 对它们没有可判的结构。

    `line` 为整行原文。单条 `Entry` 拿不到同组其它条目的原文与整行骨架，因此
    写回侧（`plan_text`）必须显式传入；缺参时抛 `ApplyError` 而不是猜一个行为。

    **基线差分**：先把原行自己的体检结果当基线，只把「换了这个槽之后**新增**的
    问题」算到这条译文头上。否则原行本来就有的结构问题（作者写坏的行）会让每一版译文
    都被判死。整行级的同一口径在 `_rebuild_lines()`。
    """
    if entries.loc_type(entry) not in LINE_LOCS:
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
    lex_map = _lex_map([entry])
    if lex_map is None:
        texts[slot] = new_value
        rebuilt = cmdkit.rebuild_line(line, texts)
    else:
        # 物理序号定位：同组其它槽（尤其已写回的空白余量）不参与本次重建，
        # 未给值的位置由 `rebuild_line_tokens` 逐字节原样回写。
        rebuilt = cmdkit.rebuild_line_tokens(line, {lex_map[str(entry.get("uid"))]: new_value})
    after = cmdkit.cmd_issue(rebuilt)
    return [item for item in after if item not in baseline]


def _rebuilt_line(
    line: str, group: Sequence[Mapping[str, object]], targets: Mapping[str, str]
) -> str:
    """按组一次性重建整行（**不得逐条重建**，后写会覆盖先写）。

    优先按物理序号重建（`_lex_map`）：组内已写回的条目可能留着一个纯空白余量，
    已收列表因它少一项，按 `slot` 写就会把译文怼进下一个槽。算不出序号
    （旧产物缺 `original_component`）才退回 `slot` 路径。
    """
    lex_map = _lex_map(group)
    if lex_map is not None:
        new_by_lex = {
            lex_map[uid]: value for uid, value in targets.items() if uid in lex_map
        }
        return cmdkit.rebuild_line_tokens(line, new_by_lex)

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
    # 否则「一行都没改」也会把 CRLF 全换成 LF —— 那是静默重排 `Source`，违反「源文件不得静默重排」。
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
        line_entries = by_line[line_no]
        scan = cmdkit.scan_line(lines[line_no], keep_all=True)
        #: 物理序号 → 当前文本（整行全部字符串字面量，含未收 / 空串 / 纯空白）
        phys = {int(token["lex"]): str(token["text"]) for token in scan["tokens"]}
        current = [literal["text"] for literal in scan["literals"]]
        lex_map = _lex_map(line_entries)
        for entry in line_entries:
            value: str | None = None
            if lex_map is not None:
                lex = lex_map.get(str(entry.get("uid")))
                if lex is not None:
                    value = phys.get(lex)
            else:
                slot = entry.get("slot")
                if isinstance(slot, int) and not isinstance(slot, bool) and 0 <= slot < len(current):
                    value = current[slot]
            if value is None:
                verdicts.append({"entry": entry, "kind": "mismatch", "current": None, "target": None})
                continue
            try:
                target = apply_one(entry, value)
            except RefMismatch:
                verdicts.append({"entry": entry, "kind": "mismatch", "current": value, "target": None})
                continue
            if target is None:
                item = {"entry": entry, "kind": "equal", "current": value, "target": None}
                verdicts.append(item)
                equal.append(item)
                continue
            if len(nbt._encode_modified(target)) > nbt.MAX_STRING_BYTES:  # noqa: SLF001
                verdicts.append(
                    {
                        "entry": entry,
                        "kind": "toolong",
                        "current": value,
                        "target": target,
                        "detail": (
                            f"译文编码后 {len(nbt._encode_modified(target))} 字节"
                            f" > {nbt.MAX_STRING_BYTES}"
                        ),
                    }
                )
                continue
            verdicts.append(
                {"entry": entry, "kind": "apply", "current": value, "target": target}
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
    位置」与「写回的位置」不可能错位 ——  禁止字符偏移 splice 的同一理由在 JSON 上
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


def plan_json(
    source: sources.Source, file_entries: List[dict], reader: "Reader | None" = None
) -> dict:
    """`.json`：按 `field_path` 定位字符串值 → 改值 → 重新序列化整份文档。

    **不做字符偏移 splice**：JSON 重新序列化后字节位置全变，偏移必然过期；整份文档
    重新 `dumps` 才能保证「只有目标值变、兄弟字段的值不变」。缩进与末尾换行沿用原
    文件（`packs._json_style`，与语言文件同口径），中文直接写（`ensure_ascii=False`）。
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
        indent, trailing_newline = packs._json_style(text)
        new_bytes = encode_text(
            raw,
            json.dumps(working, ensure_ascii=False, indent=indent)
            + ("\n" if trailing_newline else ""),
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


def plan_lang_unit(
    unit_sources: Sequence["sources.Source"],
    file_entries: List[dict],
    reader: "Reader | None" = None,
    vanilla_keys: Iterable[str] | None = None,
) -> dict:
    """一组源语言文件合并成**同一个** `zh_cn.*` 的完整新字节（**不写源文件**）。

    `translations` 只取本次 `apply` 的键；合并规则全部交给 `packs.plan_lang`
    （只补缺失键 / 不覆盖已有 `zh_cn` / 不删现有键 / `FORCED` 三键）。目标文件原本
    不存在时，新文件经 `creates` 返回，由 `run` 落盘（zip 内条目由 `plan_container`
    作为新条目补写）。

    为什么收「一组」而不是一个源：落盘单元的身份是**被写的那个文件**。`en_us.json` 与
    `en_us_legacy.json` 在同一个 `lang/` 目录下映射同一个 `zh_cn.json`，按源各算一份完整
    目标的话，后写的那份覆盖前一份、前一个源的译文整批消失。所以键集要合并：模板取文件名
    序最小的源（键序与注释跟它走），其余源的键按字典序追加。
    """
    ordered = sorted(unit_sources, key=_lang_source_name)
    primary = ordered[0]
    primary_name = _lang_source_name(primary)
    tables: Dict[str, Dict[str, str]] = {}
    raws: Dict[str, bytes] = {}
    for source in ordered:
        raw = source.read_bytes()
        try:
            tables[source.rel] = packs.parse(_lang_source_name(source), raw)
        except packs.LangError as exc:
            raise ApplyError(f"{source.rel} 不是合法语言文件: {exc}") from exc
        raws[source.rel] = raw

    # 同键同值不算冲突（两个源写同一句英文很常见）；不同值按文件名序取先者，并留一行
    # 说明 —— 静默挑一个会让人以为另一个源的译法生效了。
    union: Dict[str, str] = {}
    conflicts: List[str] = []
    for source in ordered:
        for key, value in tables[source.rel].items():
            if key not in union:
                union[key] = value
            elif union[key] != value:
                conflicts.append(f"{key}（{source.rel} 与更早的源不同，取更早的值）")
    extra = {key: value for key, value in union.items() if key not in tables[primary.rel]}

    def value_of(entry: Mapping[str, object]) -> str:
        loc = entry.get("loc")
        key = str(loc.get("key")) if isinstance(loc, Mapping) else ""
        rel = str(entry.get("source_file") or "")
        table = tables.get(rel)
        if table is None:
            raise ApplyError(f"条目的源文件不在本单元内：{rel}")
        if key not in table:
            raise ApplyError(f"源语言文件里没有键 {key!r}")
        return table[key]

    verdicts = _verdicts_of(file_entries, value_of)
    _drop_blocked_groups(verdicts)

    translations: Dict[str, str] = {}
    for item in verdicts:
        if item["kind"] != "apply":
            continue
        loc = item["entry"].get("loc")
        key = str(loc.get("key")) if isinstance(loc, Mapping) else ""
        translations[key] = str(item["target"])

    target_name = _lang_target_name(primary)
    target_raw = _lang_target_raw(primary) if file_entries else None
    # 判为原版的键（`scope:vanilla`）没有译文，**不得进新建的目标文件** ——
    # 以源文件为模板会把英文抄进 `zh_cn.*`，那比不写更差（交付目标）。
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
        primary_name,
        raws[primary.rel],
        translations,
        target_raw=target_raw,
        target_name=target_name,
        omit_keys=omit,
        extra=extra,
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
            #: 已有非空 `zh_cn` 值一律不覆盖 ⇒ 该条保持 accepted，不算写入
            item["kind"] = "skipped_existing"
            item["detail"] = "目标语言文件里该键已有非空译文，按不覆盖规则保留现值"
            continue
        if key in same:
            item["kind"] = "equal"
            item["target"] = None
            equal.append(item)
            continue
        applied.append(item)

    changed = target_raw is None or plan["new_bytes"] != target_raw
    target_rel = _lang_target_rel(primary)
    # 写回前读回校验：`plan_lang()` 不落盘，`new_bytes` 是内存里的成品 ⇒ 这里判失败时
    # 磁盘上不存在半成品，也不需要新状态 / 新计数 —— `ApplyError` 走 `write` 现有出口。
    # 期望值只取**本次实际写入**的键（`applied`）加 `FORCED` 三键：`equal` /
    # `skipped_existing` 的键本来就在原文件里，不属于本次写入口径，混进来会把
    # 「已有合法值」误判成写坏。
    if changed:
        expected: Dict[str, str] = {}
        for item in applied:
            loc_entry = item["entry"].get("loc")
            if not isinstance(loc_entry, Mapping):
                continue
            target_text = str(item.get("target") or "")
            if target_text.strip():
                expected[str(loc_entry.get("key"))] = target_text
        expected.update(packs.FORCED)
        problems = packs.verify_roundtrip(target_name, plan["new_bytes"], expected)
        if problems:
            raise ApplyError(
                f"语言文件读回与译文不一致（{target_rel}）：{len(problems)} 处，"
                f"前 5 个 {problems[:5]}"
            )

    creates: List[Tuple[str, bytes]] = []
    if plan["created"]:
        creates.append((target_name, plan["new_bytes"]))
    return {
        "source_file": primary.rel,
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
        "notes": conflicts,
        "langs": [
            {
                "target_name": target_name,
                "target_rel": target_rel,
                "created": plan["created"],
                "forced": list(plan["forced"]),
                "skipped_existing": sorted(kept),
                "keys_total": plan["keys_total"],
            }
        ],
    }


def plan_lang_file(
    source: sources.Source,
    file_entries: List[dict],
    reader: "Reader | None" = None,
    vanilla_keys: Iterable[str] | None = None,
) -> dict:
    """单个源语言文件的语言计划（多源合并同一目标见 `plan_lang_unit`）。"""
    return plan_lang_unit([source], file_entries, reader, vanilla_keys)


# --------------------------------------------------------------------------
# 阶段入口
# --------------------------------------------------------------------------


def _locator_of(entry: Mapping[str, object], source_file: str = "") -> dict:
    """拒收行的定位字段：`source_file` 恒有，`field_path` / `chunk` 有则带。

    问题串（`reason`）是**差分键**，只写判据身份 —— 嵌源片段或下标会让「原文本来就坏」
    的行在重建后被判成另一个问题。定位必须走独立字段，否则留痕无法复核。
    """
    found = {"source_file": str(entry.get("source_file") or source_file)}
    for key in ("field_path", "chunk"):
        value = entry.get(key)
        if value:
            found[key] = value
    return found


def _reject_row(entry: Mapping[str, object], rule: str, reason: str) -> dict:
    return {
        "uid": [str(entry.get("uid"))],
        "group_id": str(entry.get("group_id")),
        **_locator_of(entry),
        "original": entry.get("original"),
        "translation": entry.get("translation"),
        "rule": rule,
        "reason": reason,
        "stage": REJECT_STAGE,
        "scope": entries.REJECT_SCOPE_ENTRY,
    }


def _chunk_reject_row(summary: Mapping[str, object], source_file: str = "") -> dict:
    victims = list(summary["entries"])
    locator = (
        _locator_of(victims[0], source_file)
        if victims
        else {"source_file": source_file}
    )
    # 组级行不带 `field_path` 时，`chunk` 号是唯一能定位到 `.mca` 哪一段的线索
    locator["chunk"] = summary["chunk"]
    return {
        "uid": [str(item.get("uid")) for item in victims],
        "group_id": str(summary["group_id"]),
        **locator,
        "original": victims[0].get("original") if victims else "",
        "translation": victims[0].get("translation") if victims else None,
        "rule": RULE_CHUNK_SECTORS,
        "reason": (
            f"chunk 索引 {summary['chunk']} 压缩后 {summary['sectors']} 扇区"
            f" > {region.MAX_SECTORS}"
        ),
        "stage": REJECT_STAGE,
        "scope": entries.REJECT_SCOPE_GROUP,
    }


def _line_reject_row(summary: Mapping[str, object], source_file: str = "") -> dict:
    """行级体检：按**组**写一条 `rule = H1_LINE`（`uid` 为 `list[str]`）。

    `why` 区分行级体检的三档（`apply._rebuild_lines` 的原行基线差分）：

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
        **(
            _locator_of(victims[0], source_file)
            if victims
            else {"source_file": source_file}
        ),
        "original": victims[0].get("original") if victims else "",
        "translation": victims[0].get("translation") if victims else None,
        "rule": RULE_H1_LINE,
        "why": why,
        "reason": reason,
        "stage": REJECT_STAGE,
        "scope": entries.REJECT_SCOPE_GROUP,
    }
    baseline = [str(item) for item in (summary.get("baseline_issues") or [])]
    if baseline:
        row["baseline_issues"] = baseline
    return row


def _plan_path(plan: Mapping[str, object], source_map: Mapping[str, sources.Source]) -> pathlib.Path:
    """该计划要替换的**落盘单元**的绝对路径。

    目录文件就是文件自身；zip 成员计划的目标是**整个归档**（整包重打包）。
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

    zip 容器计划写的是**整个归档**（整包重打包）；其它计划写 `writes` 里列出的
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


def _sha(blob: bytes) -> str:
    return hashlib.sha256(bytes(blob)).hexdigest()


def _plan_digest(plan: Mapping[str, object]) -> Dict[str, object]:
    """判断「第二次重建是否与第一次一致」的凭据：两条哈希 + 逐类条目计数。

    只比 verdict 不够 —— 同一条目、不同译文也会重建出不同字节；新旧字节哈希才是
    「同一输入两次重建结果一致」的证据。重建是确定性的，不一致即真缺陷，不许猜。
    """
    kinds: Dict[str, int] = {}
    for item in plan["verdicts"]:  # type: ignore[union-attr]
        kinds[str(item["kind"])] = kinds.get(str(item["kind"]), 0) + 1
    return {
        "old_sha": _sha(plan["old_bytes"]),  # type: ignore[arg-type]
        "new_sha": _sha(plan["new_bytes"]),  # type: ignore[arg-type]
        "new_len": len(plan["new_bytes"]),  # type: ignore[arg-type]
        "applied": len(plan["applied"]),  # type: ignore[arg-type]
        "equal": len(plan["equal"]),  # type: ignore[arg-type]
        "kinds": dict(sorted(kinds.items())),
        "writes": [(str(rel), _sha(blob)) for rel, blob in plan.get("writes", [])],  # type: ignore[union-attr]
    }


def _lang_rels(items: Sequence[dict]) -> set:
    """这些条目涉及的源文件里，哪些是语言文件（**任一** `lang_key` 即算）。"""
    return {
        str(item["source_file"])
        for item in items
        if entries.loc_type(item) == "lang_key"
    }


def _plan_unit(
    first: sources.Source,
    items: List[dict],
    source_map: Mapping[str, sources.Source],
    vanilla_by_rel: Mapping[str, set],
) -> dict:
    """一个落盘单元的计划：语言文件先按**目标**合并，zip 成员再整包重打包。

    zip 容器是一个单元，里面还要按**目标成员名**再分一次：两个源成员映射同一目标成员
    （`en_us.json` + `en_us_legacy.json` ⇒ `zh_cn.json`）时必须合成一份，否则
    `plan_container` 的 `creates` 会拿到同名两遍、后一份覆盖前一份。
    """
    if not first.is_zip_member:
        rels = sorted({str(item["source_file"]) for item in items})
        if len(rels) > 1:
            return plan_lang_unit(
                [source_map[rel] for rel in rels],
                items,
                vanilla_keys=_vanilla_of(rels, vanilla_by_rel),
            )
        return plan_file(first, items, vanilla_keys=vanilla_by_rel.get(first.rel, set()))

    lang_rels = _lang_rels(items)
    groups: Dict[str, List[dict]] = {}
    for item in items:
        source = source_map[str(item["source_file"])]
        key = _lang_target_rel(source) if str(item["source_file"]) in lang_rels else source.rel
        groups.setdefault(key, []).append(item)

    member_plans: List[dict] = []
    for key in sorted(groups):
        group = groups[key]
        rels = sorted({str(item["source_file"]) for item in group})
        if len(rels) > 1:
            member_plans.append(
                plan_lang_unit(
                    [source_map[rel] for rel in rels],
                    group,
                    vanilla_keys=_vanilla_of(rels, vanilla_by_rel),
                )
            )
            continue
        member_plans.append(
            plan_file(
                source_map[rels[0]],
                group,
                vanilla_keys=vanilla_by_rel.get(rels[0], set()),
            )
        )
    return plan_container(first.container, member_plans)


def _vanilla_of(rels: Sequence[str], vanilla_by_rel: Mapping[str, set]) -> set:
    """合并多个源的原版键集（判为原版的键都不进新建的 `zh_cn.*`）。"""
    merged: set = set()
    for rel in rels:
        merged |= set(vanilla_by_rel.get(rel, set()))
    return merged


#: 未到终态的状态（`write` 默认据此拒绝，见 `run()` 的 docstring）。
PENDING_STATUSES: Tuple[str, ...] = (
    "todo",
    "translate_failed",
    "rejected",
    "idle_pending",
    "ref_mismatch",
    "syntax_bad",
    "capacity_rejected",
)


#: 「已翻未校验」——`translate` 的产出、`validate` 的输入。
#:
#: 它**不在** `PENDING_STATUSES` 里：那一档的口径是「还需人做点什么」，而这一档只差一条
#: 命令。但它同样不能写回 —— 写回会整段跳过 V1–V5，未校验的译文直接落进存档。所以单列
#: 一条硬拦，`--allow-pending` 也不放行（那个开关的语义是「放行已知遗留」，不是「跳过校验」）。
UNVALIDATED_STATUSES: Tuple[str, ...] = ("translated",)


def pending_counts(payload: Mapping[str, object]) -> Dict[str, int]:
    """未到终态的条目按状态计数（只列非零项，顺序即 `PENDING_STATUSES`）。

    口径只看 `status`：`kept` / `skipped` / `written` / `written_noop` / `accepted`
    （待写回本身是本阶段的输入）都不是「遗留」。上面七类都意味着「还需要人做点什么」，
    写回之后补做就得多一轮重扫（源已是译文，闸门 4 的 `ref` 对不上）。
    """
    tally: Dict[str, int] = {}
    for entry in payload["entries"]:  # type: ignore[index]
        status = str(entry.get("status") or "")
        if status in PENDING_STATUSES:
            tally[status] = tally.get(status, 0) + 1
    return {name: tally[name] for name in PENDING_STATUSES if tally.get(name)}


#: 空槽的 `why`（四槽全空的告示牌面，原文空串）。
_EMPTY_SLOT_WHY = "face:empty-slot"


def _is_empty_slot(entry: Mapping[str, object]) -> bool:
    """这条是不是「没有字节可写」的空槽：`todo` + `face:empty-slot` + 无译文。

    三个条件缺一不可：`face:empty-slot` 只是来源标签，**写成 `translated` 的空槽
    （`[null]` 凭据）已经是待写回的输入了**，那时它不算「无字可写」。
    """
    if str(entry.get("status") or "") != "todo":
        return False
    if str(entry.get("why") or "") != _EMPTY_SLOT_WHY:
        return False
    translation = entry.get("translation")
    if translation is None:
        return True
    if isinstance(translation, list):
        return all(str(part or "") == "" for part in translation)
    return str(translation) == ""


def blocking_counts(payload: Mapping[str, object]) -> Dict[str, int]:
    """**真正拦住写回**的计数 —— 在 `pending_counts()` 的基础上去掉无字空槽。

    空槽（四槽全空的告示牌面）永远停在 `todo`：它没有原文可翻，`classify_face_empty_slot()`
    恒给 `("todo", "face:empty-slot")`。但空槽**必须保留非终态** —— 它是同一面长译文的
    溢出承接槽（续行写进空槽是允许的），判成 `kept` 就永久关掉这部分容量。

    所以问题不在状态，而在「阻断」这一步：空槽一个字都写不了，拦住它不产生任何保护，
    只会逼人加 `--allow-pending` —— 那个开关一加，**真阻断的条目也一起放出去了**。
    这里把空槽从阻断里剔掉，`pending_counts()` 保留原口径（报告与 `stats` 照旧分账）。
    """
    tally: Dict[str, int] = {}
    for entry in payload["entries"]:  # type: ignore[index]
        if _is_empty_slot(entry):
            continue
        status = str(entry.get("status") or "")
        if status in PENDING_STATUSES:
            tally[status] = tally.get(status, 0) + 1
    return {name: tally[name] for name in PENDING_STATUSES if tally.get(name)}


def empty_slot_counts(payload: Mapping[str, object]) -> int:
    """无字可写的空槽条数（不阻断写回，但要在报告与摘要里印出来）。"""
    return sum(1 for entry in payload["entries"] if _is_empty_slot(entry))  # type: ignore[index]


def _refused_counts() -> dict:
    """整轮拒绝时的计数：**全零**，键集合与正常返回完全一致。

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
    """**动第一个文件之前**比一次存档指纹；不一致就整轮拒绝（返回结果字典）。

    这是 `check` 第 0 道的写回侧孪生：同一份 `fingerprint.drift()` 口径、同一段文案
    （`fingerprint.describe()`），只是这次的意义更硬 —— 一边是「别往下走」，另一边是
    「一个字节都不许写」。

    为什么值得单独拦：`write` 内部对每条都有 `ref_current` 三重验收，存档被改写时它会
    逐条报 `ref_mismatch`，**但那时前面的文件已经 `os.replace` 过了**（单文件事务
    只管一个文件）。真事故里 1,159 条 `ref 不符` 就是这么来的：一份掺了半截译文的存档，
    谁也说不清哪几个文件是干净的。所以在第一个字节之前一次性拦住。

    `dry_run=True` 只报告不落盘（一个字节不落），但结论同样给 `ok=False` ——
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


def _oom_note(units: int, disk_untouched: bool) -> str:
    """`MemoryError` 的统一文案：先交代源文件有没有被动过，再给真实出口。

    峰值口径与同一句提示同时写在 `references/limits.md`：两段式逐单元重建，驻留的只是
    当前单元的新旧字节 ⇒ 规模看「最大单元」而不是「整图总量」，`--dry-run` 因此与正式写
    同界（能估规模，不能替代腾内存）。「源文件零改动」只在第一段成立；第二段已经换过
    文件，那句话会变成假话。
    """
    where = "源文件未被改动" if disk_untouched else "已替换的文件见下方清单，其余未动"
    return (
        f"内存不足，写回中止（{where}）：本次共 {units} 个落盘单元，"
        "峰值按单个单元计（该单元新旧字节同时驻留，zip 归档按单个包整包计），"
        "整图文件再多也不叠加。"
        "可做：关闭游戏 / 编辑器等占内存的程序后重试；一次只写一张图；"
        "先用 --dry-run 看清要写多少个文件（内存与正式写同一量级，不能替代腾内存）；"
        "单个包本身就超出可用内存时，换体量更小的图或加内存"
    )


def _write_targets(
    payload: Mapping[str, object],
    source_map: Mapping[str, sources.Source],
    messages: List[str],
) -> tuple:
    """决定这一轮写哪些条目、按哪个落盘单元分组。

    返回 `(candidates, protected, by_unit, vanilla_by_rel, mixed_groups)` ——
    `candidates` 已剔掉低置信、载体不支持与保护集；`by_unit` 的键是落盘单元
    （zip 内条目共用归档，其它文件各自一组）。判定与提示都只在这一处，别再散回 `run()`。
    """
    #: `conf == "low"` 不写回（保持 `accepted` 等人工确认），口径统一取
    # `entries.conf_of()`，与 `translate` 的派发口径同源。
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
        messages.append(f"载体类型不在写回支持清单内：{summary} 保持 accepted（不编造状态）")

    protected = [
        item
        for item in supported
        if classify.protect(str(item.get("original") or ""))
    ]
    if protected:
        messages.append(f"保护集再查命中 {len(protected)} 条，已跳过（不改状态）")
    candidates = [item for item in supported if item not in protected]

    # **不再按组连坐**。判据（V1–V5）是对**单条译文**下的结论，同组另一条被
    # 拒收不代表这条也翻坏了 —— 旧逻辑按 `group_id` 把整组从 `candidates` 剔除，实测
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
        messages.append(f"组内混排 {mixed_groups} 组（同组有 rejected，其余照常写回）")

    missing = sorted({str(item["source_file"]) for item in candidates} - set(source_map))
    if missing:
        raise ApplyError(f"entries.json 引用的源文件不在输入中: {missing[:3]}")

    # 按**落盘单元**分组：zip 内条目共用一个归档（整包重打包）；语言文件按**目标**
    # 路径分组（同一目标的多个源必须一起算，见 `plan_lang_unit`）；其余文件各自一组。
    # 判「是不是语言文件」看**文件**而不是单条：`plan_file()` 是按文件分派的
    # （任一 `lang_key` ⇒ 整文件走语言路径），按条分组会让同一文件被计划两次。
    lang_rels = _lang_rels(candidates)
    by_unit: Dict[str, List[dict]] = {}
    for item in candidates:
        source = source_map[str(item["source_file"])]
        if source.is_zip_member:
            unit = str(source.container)
        elif str(item["source_file"]) in lang_rels:
            unit = _lang_target_rel(source)
        else:
            unit = source.rel
        by_unit.setdefault(unit, []).append(item)

    # `scope:vanilla` 的键没有译文、也不该进新建的 `zh_cn.*`（见 plan_lang_file）
    vanilla_by_rel: Dict[str, set] = {}
    for entry in payload["entries"]:
        loc = entry.get("loc")
        if str(entry.get("why") or "") != "scope:vanilla" or not isinstance(loc, Mapping):
            continue
        vanilla_by_rel.setdefault(str(entry.get("source_file") or ""), set()).add(
            str(loc.get("key"))
        )

    return candidates, protected, by_unit, vanilla_by_rel, mixed_groups


def _validate_units(
    by_unit: Mapping[str, List[dict]],
    source_map: Mapping[str, sources.Source],
    vanilla_by_rel: Mapping[str, set],
    messages: List[str],
) -> List[dict]:
    """第一段：逐单元完整校验，只留摘要 —— 新字节在这里就死掉。

    峰值内存因此降到「单个落盘单元」（口径见 `references/limits.md`），而
    「全部能重建成功之后才动第一个字节」这条安全属性不变：校验仍是全量的。
    任何单元失败都在这里整轮报错 —— 此刻一次 `os.replace` 都没执行，源文件零改动。
    """
    metas: List[dict] = []
    for unit in sorted(by_unit):
        items = by_unit[unit]
        first = source_map[str(items[0]["source_file"])]
        try:
            plan = _plan_unit(first, items, source_map, vanilla_by_rel)
        except FileFailure:
            raise
        except MemoryError as exc:
            # 计划阶段整轮丢弃即可：还没执行任何 `os.replace`，源文件零改动
            raise ApplyError(_oom_note(len(by_unit), disk_untouched=True)) from exc
        except (region.RegionError, nbt.NbtError, sources.SourcesError, OSError,
                packs.LangError) as exc:
            raise ApplyError(f"{first.rel} 无法重建: {exc}") from exc
        # 多个源映射同一目标时的取值分歧：只影响「模板取哪句英文」，不影响译文，
        # 但必须让人看见，否则会以为另一个源的写法生效了
        for note in plan.get("notes", []):
            messages.append(f"语言文件同名键取值不同：{note}")
        # 只留摘要与逐条去向：`applied` / `equal` 里是条目引用和小串，不含文件字节
        metas.append(
            {
                "unit_key": unit,
                "source_file": plan["source_file"],
                "applied": plan["applied"],
                "equal": plan["equal"],
                "verdicts": plan["verdicts"],
                "chunk_rejects": plan["chunk_rejects"],
                "syntax_bad": plan.get("syntax_bad", []),
                "warnings": plan.get("warnings", []),
                "langs": plan.get("langs", []),
                "digest": _plan_digest(plan),
            }
        )
        del plan
    return metas


def _collect_rejects(metas: List[dict]) -> List[dict]:
    """把各单元的拒收行摊平 —— `rejects.json` 的正文。

    **全量口径**（不按 `reached` 过滤）：失败文件里的拒收也必须留痕，否则人看到的
    「为什么没写回」会缺一半。计数走 `_summarize()` 的 `live` 口径，两者分工不同。
    """
    rejects: List[dict] = []
    for plan in metas:
        meta_source = str(plan.get("source_file") or "")
        for item in plan["verdicts"]:
            if item["kind"] == "toolong":
                rejects.append(
                    _reject_row(
                        item["entry"], str(item.get("why") or RULE_NBT_LEN), item["detail"]
                    )
                )
        for summary in plan["chunk_rejects"]:
            rejects.append(_chunk_reject_row(summary, meta_source))
        #: 行级体检不过 ⇒ 真凶槽 / 整行 `syntax_bad`（`why` 见行级体检三档）
        for summary in plan.get("syntax_bad", []):
            rejects.append(_line_reject_row(summary, meta_source))
        # 原行本来就有同样的结构问题 ⇒ 已放行写回，只留痕（不进五类失败态）
        for summary in plan.get("warnings", []):
            rejects.append(_line_reject_row(summary, meta_source))
    return rejects


def _commit_units(
    metas: List[dict],
    by_unit: Mapping[str, List[dict]],
    source_map: Mapping[str, sources.Source],
    vanilla_by_rel: Mapping[str, set],
    root: str,
    dry_run: bool,
    messages: List[str],
) -> Dict[str, object]:
    """第二段：按单元重建、与第一段摘要比对，一致才落盘。

    摘要不符或重建失败都**不写这一份**：前者说明源在两段之间被改过（或重建不确定），
    后者在第一段已证明能重建 —— 只能是环境变了。两种都停手，已替换的照实列出而
    不抛异常，否则 `entries.save()` 会被连带跳过，落个「文件换了、条目没记账」。
    """
    replaced: List[str] = []
    replaced_files: List[str] = []
    planned: List[str] = []
    planned_files: List[str] = []
    file_failed = 0
    failed: List[Tuple[str, str]] = []
    stop = False
    for meta in metas:
        if stop:
            break
        items = by_unit[str(meta["unit_key"])]
        first = source_map[str(items[0]["source_file"])]
        try:
            plan = _plan_unit(first, items, source_map, vanilla_by_rel)
        except MemoryError:
            file_failed += 1
            failed.append((str(meta["source_file"]), f"{REASON_OOM}: 内存不足"))
            messages.append(_oom_note(len(metas), disk_untouched=not replaced_files))
            stop = True
            break
        except (FileFailure, region.RegionError, nbt.NbtError, sources.SourcesError,
                OSError, packs.LangError) as exc:
            # 第一段已证明这个单元能重建；这里失败只能是两段之间环境变了
            file_failed += 1
            failed.append((str(meta["source_file"]), f"{REASON_RECHECK}: 第二段重建失败 {exc}"))
            messages.append(f"第二段重建失败并中止后续文件：{meta['source_file']}（{exc}）")
            stop = True
            break
        if _plan_digest(plan) != meta["digest"]:
            # 两种可能：源在两段之间被改过，或重建本身不确定。都不能写这一份，也不猜。
            file_failed += 1
            failed.append((str(meta["source_file"]), f"{REASON_RECHECK}: 两段重建结果不一致"))
            messages.append(
                f"第二段与第一段重建结果不一致，已停止：{meta['source_file']}"
                "（源在两段之间被改动，或重建不确定；已替换的文件见下方清单）"
            )
            stop = True
            break
        try:
            if dry_run:
                same = meta["digest"]["old_sha"] == meta["digest"]["new_sha"]
                messages.append(
                    f"[dry-run] {meta['source_file']}：{len(meta['applied'])} 条，"
                    f"新字节 {meta['digest']['new_len']}，与源{'一致' if same else '不同'}"
                )
            writes = _plan_writes(plan, root, source_map)
            for path, blob, label in writes:
                if dry_run:
                    continue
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
        except MemoryError:
            # 走失败态而不是抛出去：已替换的文件必须落进 `manifest.write_failures` /
            # `write_replaced`，抛出去会连 `entries.save()` 一起跳过。
            file_failed += 1
            failed.append((str(meta["source_file"]), f"{REASON_OOM}: 内存不足"))
            messages.append(_oom_note(len(metas), disk_untouched=not replaced_files))
            stop = True
        finally:
            del plan
        if stop:
            break
        if dry_run:
            if writes:
                planned.append(str(meta["source_file"]))
                planned_files.extend(label for _path, _blob, label in writes)
        else:
            replaced.append(str(meta["source_file"]))
    return {
        "replaced": replaced,
        "replaced_files": replaced_files,
        "planned": planned,
        "planned_files": planned_files,
        "file_failed": file_failed,
        "failed": failed,
    }


def _settle_entries(metas: List[dict], reached: set, dry_run: bool) -> None:
    """把 `reached` 里各单元的条目推进到终态；没走到的单元一条不动。

    `reached` 在中断时只含已替换的单元 —— 失败文件与其后文件的条目必须保持原状，
    否则「条目说已写、文件还是英文」这种半截状态会骗过下一次 `check`。
    """
    if dry_run:
        return
    for meta in metas:
        if meta["source_file"] not in reached:
            continue
        # `applied` 与 `equal` **分状态** ——
        # `equal` 是「译文与原文逐字相同 / 源里本来就是它」，一个字节都没变；
        # 以前两者共用 `written`，于是 6,673 条空转被算成「已翻」，
        # `stats.write.written` 这个覆盖率轴虚高 +48%。
        for item in meta["applied"]:
            item["entry"]["status"] = "written"
            item["entry"]["why"] = None
            item["entry"]["written_value"] = _anchor_of(item, wrote=True)
        for item in meta["equal"]:
            item["entry"]["status"] = "written_noop"
            item["entry"]["why"] = NOOP_SAME_BYTES
            item["entry"]["written_value"] = _anchor_of(item, wrote=False)
        for item in meta["verdicts"]:
            if item["kind"] == "mismatch":
                item["entry"]["status"] = "ref_mismatch"
                item["entry"]["why"] = "ref:changed"
            elif item["kind"] == "toolong":
                item["entry"]["status"] = "capacity_rejected"
                # `toolong` 有两个来源：单个字符串超字节上限（`NBT_LEN`）与逐槽书页
                # 一页装不下（`BOOK_PAGE_FULL`，由 `_mark_full_slot_pages()` 标在条目上）。
                item["entry"]["why"] = str(item.get("why") or RULE_NBT_LEN)
            elif item["kind"] == "skipped_existing":
                # 目标语言文件里该键已有非空译文（不覆盖）⇒ 这条**已经
                # 处理完了**，但一个字节都没改。以前它停在 `accepted`，于是「accepted 却
                # 永远不变成 written」在报告里既不算完成也不算失败，看起来像漏写。
                # 复用既有终态 `written_noop`（「已处理、零字节变更」），不新增状态。
                item["entry"]["status"] = "written_noop"
                item["entry"]["why"] = NOOP_SAME_BYTES
                item["entry"]["written_value"] = _anchor_of(item, wrote=False)
        for summary in meta["chunk_rejects"]:
            for victim in summary["entries"]:
                victim["status"] = "capacity_rejected"
                victim["why"] = RULE_CHUNK_SECTORS
        for victim in meta.get("syntax_bad", []):
            why = str(victim.get("why") or RULE_H1_LINE)
            for entry in victim["entries"]:
                entry["status"] = "syntax_bad"
                entry["why"] = why


def _summarize(
    metas: List[dict],
    reached: set,
    protected: List[dict],
    mixed_groups: int,
    file_failed: int,
    files_replaced: int,
    messages: List[str],
) -> dict:
    """结算：行级放行与清空槽位的提示 + `run()` 的 `counts`。

    每个数字都只看 `live`（`reached` 里的单元）—— 与 `_settle_entries()` 同一口径。
    各按各算时，一次 `file_failed` 就足以让终端与 `stats.write` 比 `entries.json`
    多算那些**状态根本没动**的条目。`written` 与 `accepted_noop` 仍必须分开，
    否则覆盖率轴会虚高。
    """
    live = [meta for meta in metas if meta["source_file"] in reached]
    applied = [item for meta in live for item in meta["applied"]]
    equal = [item for meta in live for item in meta["equal"]]
    mismatched = [
        item for meta in live for item in meta["verdicts"] if item["kind"] == "mismatch"
    ]
    syntax_bad = [
        entry
        for meta in live
        for summary in meta.get("syntax_bad", [])
        for entry in summary["entries"]
    ]
    line_warnings = [summary for meta in live for summary in meta.get("warnings", [])]
    langs = [summary for meta in live for summary in meta.get("langs", [])]

    if line_warnings:
        messages.append(
            f"行级体检放行 {len(line_warnings)} 组：问题在原行里已存在（why={H1_WHY_MISJUDGE}），"
            "不退回英文，明细见 rejects.json"
        )

    created_files = sum(1 for summary in langs if summary["created"])
    kept_existing = sum(len(summary["skipped_existing"]) for summary in langs)
    if langs:
        messages.append(
            f"语言文件 {len(langs)} 个：新建 {created_files} 个 `zh_cn.*`，"
            f"已有非空译文不覆盖 {kept_existing} 键"
        )

    cleared = [
        item["entry"]
        for meta in live
        for item in meta["applied"]
        if entries.null_slot_allowed(item["entry"]) and item["target"] == ""
    ]
    for entry in cleared:
        messages.append(
            f"原文被清空：group {entry['group_id']} / 原文 {str(entry.get('original'))[:24]!r}"
        )

    return {
        "written": len(applied),
        "accepted_noop": len(equal),
        "ref_mismatch": len(mismatched),
        "syntax_bad": len(syntax_bad),
        "capacity_rejected": sum(
            1 for meta in live for item in meta["verdicts"] if item["kind"] == "toolong"
        )
        + sum(len(summary["entries"]) for meta in live for summary in meta["chunk_rejects"]),
        "protected_skipped": len(protected),
        "file_failed": file_failed,
        "files_replaced": files_replaced,
        "cleared_slots": len(cleared),
        # 语言文件的两个口径：新建了几个 `zh_cn.*`、有多少键因已有译文而不覆盖
        "lang_created": created_files,
        "lang_kept_existing": kept_existing,
        # 组内混排的组数（有 rejected 也有写回的组）
        "mixed_groups": mixed_groups,
    }


def _record_stats(out_dir: pathlib.Path, counts: Mapping[str, int], elapsed: float) -> None:
    """`stats.write` 段：只替换本段，其余段原样保留（`stats_mod.merge()` 是唯一写入口）。"""
    counter = stats_mod.Stats()
    counter.set("write", "written", counts["written"])
    # `accepted_noop` 以前只算进返回值的 counts、**没落盘**（`stats.write` 只有
    # `written`），报告于是分不清「真写回了」与「零字节空转」。补上这一键，
    # `stats.write` 才是「written + accepted_noop」的两栏口径。
    counter.set("write", "accepted_noop", counts["accepted_noop"])
    counter.set("write", "ref_mismatch", counts["ref_mismatch"])
    counter.set("write", "syntax_bad", counts["syntax_bad"])
    counter.set("write", "capacity_rejected", counts["capacity_rejected"])
    # 组内混排（有 rejected 也有写回）—— 旧「整组不写」连坐的对照数
    counter.set("write", "mixed_groups", counts["mixed_groups"])
    counter.set("write", "protected_skipped", counts["protected_skipped"])
    counter.set("write", "file_failed", counts["file_failed"])
    stats_payload = stats_mod.merge(out_dir, "write", counter.to_dict()["write"], elapsed=elapsed)
    # 阶段收尾追加一行快照（`stats.write.jsonl`）
    stats_mod.snapshot(out_dir, "write", stats_payload)


def _record_manifest(
    root: str,
    out_dir: pathlib.Path,
    replaced_files: List[str],
    failed: List[Tuple[str, str]],
    halted: bool,
    messages: List[str],
) -> None:
    """落 `manifest` 的文件级事实并定指纹。

    指纹只在「整轮没中断」时刷到写回后：部分失败时保持扫描那份，让下一次 `write`
    被拦住 —— 否则会在半新半旧的存档上继续写。
    """
    manifest_path = out_dir / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        # 文件级事实落盘（`report.md` 的两段清单的唯一数据源）。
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
        # `stage` 由阶段链派生。真正的产出是「有文件被替换」且整轮没中断 ——
        # 全命中（一个字节都不用改）或中断都只记 `attempts`，不推进阶段链。
        scan.record_stage(
            manifest,
            STAGE_WRITTEN,
            produced=bool(replaced_files) and not halted,
        )
        scan.write_manifest(manifest_path, manifest)

    # 全部替换成功 ⇒ 刷新指纹到「写回后」；部分失败 ⇒ 保持扫描时那份，
    # 让下一次 write 被拦住而不是踩在半新半旧的存档上继续写。
    if halted:
        if replaced_files:
            messages.append("部分文件已替换，存档指纹保持扫描时的快照：请重跑 scan 后再 write")
    elif replaced_files:
        _refresh_fingerprint(root, out_dir, replaced_files, messages)


def run(
    root: str,
    work: str = scan.DEFAULT_WORK,
    dry_run: bool = False,
    allow_pending: bool = False,
) -> dict:
    """执行 `write`；返回 `{"ok", "out_dir", "counts", "messages"}`。

    `allow_pending=False`（默认）：内存里还有未到终态的条目就**拒绝写回**。
    理由是一次真实事故：604 条未裁决 + 56 条 `translate_failed` 的情况下先写了回，
    之后闸门 4 必然要重扫才能复核（源已是译文），而 `translate` 要求 `gate=pass`
    —— 补翻通道当场关闭，只能整图重扫重翻。默认拒绝把这条死锁挡在写回之前；
    确实要先写回（例如只写回已判定部分）再显式加 `--allow-pending`。
    另一条独立的硬拦不受该开关影响：还有 `translated` 条目（已翻未校验）时一律拒绝 ——
    写回会跳过 V1–V5，跑一次 `validate` 就能过，没有放行的理由。
    """
    started = time.monotonic()
    messages: List[str] = []
    out_dir = scan.out_dir_for(root, work)
    try:
        # `write` 也要认本图声明的 structural 词 —— 整行重建时 `_detect` 与本轮
        # `scan` 必须同口径，否则同一行会算出不同的字面量集合（体检会整行退回英文）。
        registry.apply_config(out_dir)
    except registry.RegistryError as exc:
        raise ApplyError(str(exc)) from exc

    entries_path = scan.require_entries(out_dir, ApplyError)
    #: 旧产物（schema 1）拒跑 —— 阶段链与 `attempts` 在旧结构里不存在。
    schema_problem = scan.schema_error(scan.read_manifest(out_dir))
    if schema_problem:
        raise ApplyError(schema_problem)
    payload = scan.load_entries(out_dir, ApplyError)
    try:
        source_map = {item.rel: item for item in sources.iter_sources(root)}
    except sources.SourcesError as exc:
        raise ApplyError(str(exc)) from exc

    # **先比指纹，再算任何计划**。放在最前面是刻意的 —— 拒绝时不该先吐五条
    # 「低置信 / 保护集 / 组内混排」之类的过程消息，那段话就是结论。
    refused = _refuse_if_save_changed(root, out_dir, dry_run, messages)
    if refused is not None:
        return refused

    # **未到终态就不写回**（第二道前置，见 `run()` 的 docstring）。放在指纹之后：
    # 「存档已变」是更根本的前提，两个都不满足时先说那一个。
    #
    # 阻断口径用 `blocking_counts()`：无字空槽不算阻断（它们一个字都写不了，
    # 拦住不产生任何保护，只会逼人用 `--allow-pending` 把真阻断一起放出去）。
    pending = blocking_counts(payload)
    idle_slots = empty_slot_counts(payload)
    if pending and not allow_pending:
        detail = "、".join(f"{name} {count}" for name, count in pending.items())
        extra = f"；另有 {idle_slots} 条空槽无文本、不阻断" if idle_slots else ""
        raise ApplyError(
            f"仍有 {sum(pending.values())} 条未到终态（{detail}）{extra}，拒绝写回："
            "写回后闸门 4 需要重扫才能复核，这些条目将无法补翻。"
            "请先补翻（`translate`）/ 写 `overrides.tsv` 后重跑 `validate`；"
            "确实要先写回请加 `--allow-pending`"
        )
    if pending:
        messages.append(
            f"`--allow-pending`：{sum(pending.values())} 条未到终态照常写回"
            f"（{'、'.join(f'{name} {count}' for name, count in pending.items())}）"
            "—— 本开关只应在真有带字待翻条目时使用"
        )
    if idle_slots:
        messages.append(
            f"{idle_slots} 条空槽无文本（原文空串），不阻断写回；"
            "它们仍是同一面的续行槽位，保持 todo 不改判"
        )

    # **已翻未校验也不能写回**（见 `UNVALIDATED_STATUSES`）。放在 `--allow-pending` 之后
    # 是刻意的：这个开关放行的是「已知遗留」，不是「跳过校验」。
    unvalidated = sum(
        1
        for entry in payload["entries"]  # type: ignore[index]
        if str(entry.get("status") or "") in UNVALIDATED_STATUSES
    )
    if unvalidated:
        raise ApplyError(
            f"有 {unvalidated} 条已翻译但未校验（status=translated），拒绝写回："
            "写回会跳过 V1–V5，未校验的译文直接落到存档里。"
            "请先跑 `validate`（它会把它们判成待写回或拒收）；"
            "本项不受 `--allow-pending` 放行"
        )

    # 第一个返回值只需要计数（分组结果已在 `by_unit` 里），不参与后文
    _candidates, protected, by_unit, vanilla_by_rel, mixed_groups = _write_targets(
        payload, source_map, messages
    )
    # **第一段：逐单元完整校验，字节当场丢弃。**
    metas = _validate_units(by_unit, source_map, vanilla_by_rel, messages)

    rejects: List[dict] = _collect_rejects(metas)

    committed = _commit_units(
        metas, by_unit, source_map, vanilla_by_rel, root, dry_run, messages
    )
    replaced: List[str] = committed["replaced"]  # type: ignore[assignment]
    replaced_files: List[str] = committed["replaced_files"]  # type: ignore[assignment]
    planned: List[str] = committed["planned"]  # type: ignore[assignment]
    planned_files: List[str] = committed["planned_files"]  # type: ignore[assignment]
    file_failed = int(committed["file_failed"])  # type: ignore[arg-type]
    failed: List[Tuple[str, str]] = committed["failed"]  # type: ignore[assignment]

    #  中断语义：任一文件失败 ⇒ 该文件与其后文件的条目状态一律不动
    halted = bool(failed)
    reached: set = {plan["source_file"] for plan in metas} if not halted else set(replaced)

    _settle_entries(metas, reached, dry_run)

    counts = _summarize(
        metas,
        reached,
        protected,
        mixed_groups,
        file_failed,
        len(replaced_files) if not dry_run else len(planned_files),
        messages,
    )

    if not dry_run:
        entries.save(entries_path, payload)
        # 不再整体覆盖 —— 只替换 `stage=="write"` 的行，`translate` 的
        # RESP_TRUNCATED 与 `validate` 的 V1–V5 行原样保留（以前这里会把它们全抹掉，
        # 导致补表导出缺料）。
        entries.write_stage_rejects(out_dir / "rejects.json", rejects, REJECT_STAGE)
        _record_stats(out_dir, counts, time.monotonic() - started)
        _record_manifest(root, out_dir, replaced_files, failed, halted, messages)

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
