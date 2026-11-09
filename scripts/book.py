"""成书汉化：载体识别、拆页、整本 `pages` 重建（D40 / 需求 §一~§四）。

## 为什么书要单开一个模块

书是唯一「写回单元 ≠ 条目单元」的载体：条目是**一页**，写回却是**整本书的 `pages`
列表**（超长页要往列表中间插溢出页）。`apply` 因此不能走 `nbt.set_str` 的逐条路径，
必须先把同一本书的所有待写页收集起来、一次性重建列表、再整体替换。这套判定
（哪条是书页、书页属于哪个容器、拆几页、讲台指针偏移几格）与 `detect` / `validate` /
`report` 三处都要用，放一个模块里只写一遍（I8）。

## 三条硬约束（与需求逐条对应）

* **绝不丢字**：超长译文由 `layout.split_pages()` 切成整页，第 2 页起作为**新页**
  插在原页正后方 ⇒ 每一个字都在存档里、都看得见（§四）。
* **只加页、不删页、不重排**：`rebuild_pages()` 只做「原位改写 + 插入」，原页顺序不变、
  未命中的页连 Tag 对象都不换（`is` 相等），作者的分页 / 留白意图原样保留。
* **`translate` 页零字节改动**：这类页里只有键名（英文在材质包），书页不能动，写回落在
  资源包的 `zh_cn.*`（既有 `lang_key` 路径）。本模块**不**碰它，只负责把它识别出来
  （`page_kind() == "translate"` / `translate_keys()`）。注意「有没有键」优先于
  「有没有可见字面」—— 真图规则书的分隔页是「一段 `---` + `extra` 里的键」，
  先判可见文本会把它误判成 `text` 页并写书页（见 `page_kind()`）。

## 层号

L3：只 import `nbt` / `layout`（以及标准库）。不 import `apply` / `detect`，避免环。

自测：`python scripts/book.py`，全过打印 `PASS book` 并以 0 退出。
"""

from __future__ import annotations

import re
import sys
from typing import Dict, Iterator, List, Mapping, Tuple

import layout
import nbt

#: 成书 / 书与笔的页列表键名（新旧两版都是 `pages`）。
PAGE_PATH = "pages"

#: 一本成书的页数硬上限。26.3 客户端 `WrittenBookContent` 的 `pages` 编解码上限是
#: 100 条（`Codec.list(...)` 的 `size(0, 100)`），超了整本书读不出来 ⇒ 宁可拒收
#: 整组、也不写出一个客户端解析不了的存档。
MAX_PAGES = 100

#: 成书内容的复合键（新版在 `components` 下、旧版在 `tag` 下，键名相同）。
BOOK_CONTENT_KEYS: Tuple[str, ...] = ("written_book_content", "writable_book_content")

#: 页下标后缀：`…pages[3]`。前置必须是行首或 `.`，避免误认 `mypages[3]`。
_PAGE_INDEX = re.compile(r"(?:^|\.)pages\[(\d+)\]$")

#: 讲台方块实体的两种路径写法：
#:
#: * 需求 §2.1 写的 `Lectern.Book` / `Lectern.Page` —— 把「讲台」当成路径前缀的写法；
#: * 真存档里讲台 BE 的字段是**直接** `Book` / `Page`（没有 `Lectern` 这一层复合），
#:   我们的 `field_path` 是 `block_entities[i].<字段>`，所以实际是 `block_entities[i].Book`。
#:
#: 两种都要认，否则真图里一个讲台都修不到指针。
_LECTERN_MARKERS: Tuple[Tuple[str, str], ...] = (
    ("Lectern.Book", "Lectern.Page"),
    ("Book", "Page"),
)
_PAGE_FIELD = "Page"

_TRANSLATE = "translate"
_EXTRA = "extra"


class BookError(Exception):
    """书的 NBT 形态不可写回（不是列表 / 页不可改写 / 下标越界等）。"""


class BookCapacity(BookError):
    """拆页后总页数超过 `MAX_PAGES`（100）⇒ 该组整本不写（8.2 整组不写口径）。"""

    def __init__(self, pages: int, limit: int = MAX_PAGES) -> None:
        self.pages = int(pages)
        self.limit = int(limit)
        super().__init__(f"拆页后 {self.pages} 页，超过成书上限 {self.limit} 页")


# --------------------------------------------------------------------------
# 路径判定（条目 → 页 / 容器 / 讲台指针）
# --------------------------------------------------------------------------


def page_index(path: str | None) -> int | None:
    """`…pages[3]` ⇒ `3`；不是页路径返回 `None`。"""
    match = _PAGE_INDEX.search(str(path or ""))
    return int(match.group(1)) if match else None


def is_page_path(path: str | None) -> bool:
    """该 `field_path` 是否指向**某一页**（`…pages[N]`）。

    真图形态（`.mc-l10n/s4` 的 `entries.json` 实证）：
    `block_entities[9].Items[0].components.minecraft:written_book_content.pages[0]`
    —— 纯点号路径，键名 `minecraft:written_book_content` 含冒号但不含 `.` / `[`。
    """
    return page_index(path) is not None


def is_book_page_entry(entry: Mapping[str, object]) -> bool:
    """条目 → 是否「成书的一页」（`loc.carrier == "book"` 且 `field_path` 以 `pages[N]` 结尾）。

    两个条件都要：

    * `carrier == "book"` 还覆盖**书名**（`…title.raw`）—— 书名是普通字符串字段，
      走 `nbt.set_str` 就够，绝不能进整本重建（它不在 `pages` 列表里）；
    * 只认 `pages[N]` —— 同一本书的 `generation` / `resolved` 之类根本不建条目。

    `apply`（要不要整本重建）与 `report`（对账该拿首块还是整段比）都用它，只此一份。
    """
    loc = entry.get("loc")
    if not isinstance(loc, Mapping) or loc.get("carrier") != "book":
        return False
    return is_page_path(str(entry.get("field_path") or ""))


def container_of(path: str | None) -> str | None:
    """页路径 ⇒ `pages` 列表自身的路径（去掉末尾 `[N]`）；不是页路径返回 `None`。

    这就是「同一本书」的分组键：同一容器路径下的所有页共享一个 `group_id`
    （`entries._book_container_path()` 只去末尾下标，正是同一口径）。
    """
    text = str(path or "")
    if not is_page_path(text):
        return None
    return text[: text.rfind("[")]


def lectern_path(path: str | None) -> str | None:
    """书路径（页或容器）⇒ 讲台 `Page` 指针的路径；不挂在讲台下则返回 `None`。

    `…Lectern.Book.components.minecraft:written_book_content.pages` ⇒ `…Lectern.Page`；
    真存档的写法 `block_entities[3].Book.…pages` ⇒ `block_entities[3].Page`（两种都认，
    见 `_LECTERN_MARKERS`）。只因「插入溢出页会让后面页的下标 +1」才需要它（需求 §四）。

    判据是**路径形态**（`Book` 是讲台物品栈的唯一挂点），调用方还须确认目标字段确实是
    `TAG_Int` 才动手 —— 那是讲台 `Page` 的类型签名，两者合起来足够把误判压到 0。
    """
    text = str(path or "")
    for marker, pointer in _LECTERN_MARKERS:
        at = text.find(marker)
        if at < 0:
            continue
        if at > 0 and text[at - 1] != ".":
            continue  # 防止误匹配 `…XBook` / `…NotABook`
        return text[:at] + pointer
    return None


def is_book_content_path(path: str | None) -> bool:
    """`path` 是否落在成书内容复合之下（`…written_book_content.<字段>`）。

    用于 `detect` 判 `author`：`author` 是极常见的键名，必须限定在成书内容里才建条目。
    按**路径段**比对（不切 `:`），所以 `minecraft:written_book_content` 也能命中。
    """
    for token in str(path or "").split("."):
        for key in BOOK_CONTENT_KEYS:
            if token == key or token.endswith(":" + key):
                return True
    return False


# --------------------------------------------------------------------------
# 组件解析（页 → 可见文本 / translate 键 / 槽位清单）
# --------------------------------------------------------------------------


def _join(prefix: str, name: str) -> str:
    return f"{prefix}.{name}" if prefix else name


def _label(prefix: str, name: str) -> str:
    """槽位标签：`raw.text` / `raw.extra[0].text`；空键组件写 `raw.""`。

    26.3 的组件允许空键（`{"": "…"}`）—— 拿它去拼路径会得到 `raw.` 这种带尾点的
    伪路径（`parse_path` 会把它当两个 token），所以这里**显式加引号**，并注明标签
    只给人看、不参与导航（写回拿的是 Tag 引用，见 `text_slots()`）。
    """
    if not name:
        return f'{prefix}.""' if prefix else '""'
    return _join(prefix, name)


def _unwrap_filterable(tag: nbt.Tag) -> Tuple[str, nbt.Tag] | None:
    """`Filterable<Component>` 包装只解一层，返回 `(包装键名, 内部节点)`；无包装返回 `None`。

    与 `nbt.component_text_tag()` 同口径（`raw` 优先、`filtered` 回退、只解一层），
    但这里要把**包装键名**带出来，才能给 `text_slots()` 拼出 `raw.text` 这种相对路径。
    """
    if tag is None or tag.type_id != nbt.TAG_COMPOUND:
        return None
    for name in nbt.FILTERABLE_KEYS:
        child = nbt.compound_get(tag, name)
        if child is not None and child.type_id in (nbt.TAG_COMPOUND, nbt.TAG_STRING):
            return name, child
    return None


def _iter_components(tag: nbt.Tag) -> Iterator[nbt.Tag]:
    """按渲染顺序产出该页的**文本组件**：页自身 → 每个 `extra[i]`（递归）。

    只走 `extra`，不走 `click_event` / `hover_event` / `custom_data` 等字段 ——
    那些字段里的字符串不是本页画出来的字（hover 提示是另一层 UI，需求没要求翻）。
    """
    if tag is None:
        return
    node = tag
    unwrapped = _unwrap_filterable(node)
    if unwrapped is not None:
        node = unwrapped[1]
    if node.type_id == nbt.TAG_STRING:
        yield node
        return
    if node.type_id != nbt.TAG_COMPOUND:
        return
    yield node
    extra = nbt.compound_get(node, _EXTRA)
    if extra is not None and extra.type_id == nbt.TAG_LIST:
        for item in extra.value.items:  # type: ignore[union-attr]
            yield from _iter_components(item)


def visible_text(tag: nbt.Tag) -> str:
    """该页**渲染出来的全部可见文本**：页首槽 + 按渲染顺序的 `extra` 槽。

    D40 修正 2：`extra` **必须**算进来（需求 §2.3「复合 ⇒ 抽可见文本」）。真图 5/8 的
    `text` 页带 `extra`，其中新闻书第 0 页是
    `{text:"…标题…", extra:[{color:dark_gray, bold:0, text:"\\n Recently …"}]}` ——
    只取页首槽的话，这一整段英文**永远抽不到、永远翻不了**（`detect` 建条目时就丢了）。

    写回侧的「不重复显示」不靠少抽，而靠 `rewrite_page()`：页首槽写译文、其余槽**清空**
    ⇒ 渲染出来只有一段中文（页首的中文），`extra` 那一段英文已被它覆盖。

    `translate` 页因没有文本槽，这里只可能返回 `extra` 之外的空白字面（如分隔线）；
    「这页算不算 translate 页」是 `page_kind()` 的事，`detect` 在那里拦。
    """
    return "".join(str(slot.value) for _label, slot in text_slots(tag))


def text_slots(tag: nbt.Tag) -> List[Tuple[str, nbt.Tag]]:
    """该页内**所有**承载可见文本的 `TAG_String` 槽，按渲染顺序给出 `(标签, Tag 本身)`。

    标签（`raw.text` / `raw.extra[0].text` / `raw.""`）**只给人看**，不参与导航：26.3 的
    组件允许空键，路径表达式表达不了空段，所以返回的是 **Tag 引用** —— 写回直接改它的
    `value`，不需要再按路径找回。

    收集规则：

    * 裸 `TAG_String` 页 ⇒ 一个槽，标签为空串（旧版形态）；
    * 复合页 ⇒ 先解一层 `Filterable`（`raw` / `filtered`），取**页首文本槽**（`text`，
      没有则回退空键 `""`），再按序递归 `extra[i]`；
    * `translate` / `click_event` / `color` / `with` 等不渲染字面的字段不进列表。
    """
    out: List[Tuple[str, nbt.Tag]] = []
    _collect_slots(tag, "", out)
    return out


def _collect_slots(tag: nbt.Tag, prefix: str, out: List[Tuple[str, nbt.Tag]]) -> None:
    if tag is None:
        return
    if tag.type_id == nbt.TAG_STRING:
        out.append((prefix, tag))
        return
    if tag.type_id != nbt.TAG_COMPOUND:
        return
    unwrapped = _unwrap_filterable(tag)
    if unwrapped is not None:
        _collect_slots(unwrapped[1], _join(prefix, unwrapped[0]), out)
        return
    for name in nbt.COMPONENT_TEXT_KEYS:
        child = nbt.compound_get(tag, name)
        if child is not None and child.type_id == nbt.TAG_STRING:
            out.append((_label(prefix, name), child))
            break
    extra = nbt.compound_get(tag, _EXTRA)
    if extra is not None and extra.type_id == nbt.TAG_LIST:
        for index, item in enumerate(extra.value.items):  # type: ignore[union-attr]
            _collect_slots(item, _join(prefix, f"extra[{index}]"), out)


def translate_keys(tag: nbt.Tag) -> List[str]:
    """该页里所有 `translate` 键名（页首组件 + 各 `extra` 组件，按渲染顺序去重保序）。

    `translate` 页的英文在材质包语言文件里，书里只有键名 ⇒ 这是「按**键名**去定位」
    的输入（需求 §一.1）。书页本身一个字节都不改，中文写进 `zh_cn.*` 的同名键。
    """
    keys: List[str] = []
    for component in _iter_components(tag):
        if component.type_id != nbt.TAG_COMPOUND:
            continue
        child = nbt.compound_get(component, _TRANSLATE)
        if child is not None and child.type_id == nbt.TAG_STRING:
            text = str(child.value)
            if text and text not in keys:
                keys.append(text)
    return keys


def has_translate(tag: nbt.Tag) -> bool:
    """该页是否靠 `translate` 键显示（含带 `with` 参数的模板）。"""
    return bool(translate_keys(tag))


def page_kind(tag: nbt.Tag) -> str:
    """页的分类：`translate` / `text` / `bare` / `empty`（顺序即判定优先级）。

    * `translate` —— **只要页里（含 `extra` 任意层）出现 `translate` 键**就归这一类，
      书页一个字节都不改，中文写进 `zh_cn.*` 的同名键；
    * `text` —— 没有 `translate` 键、且有承载可见文本的槽 ⇒ 走「重建 `pages`」；
    * `bare` —— 整页就是个 `TAG_String`（旧版形态），值即文本；
    * `empty` —— 没有任何带字的可见槽（空页 / `{raw:""}` / 非文本类型）。

    **`translate` 必须最先判（D40 修正 1）**：真图规则书的分隔页形态是
    `{raw:{text:"-------------------\\n", extra:[{translate:"book.iskerside.rules.madeby"}]}}`
    —— 页首有可见字面（分隔线）、`extra` 里是键。若按「先判可见文本」的顺序，这页会被
    判成 `text`、建出一条「分隔线」条目，模型一旦返回非空译文就会**写书页**，
    直接违反需求 §一.1「`translate` 页书页一个字节都不改」。判定顺序是这条不变量的
    唯一实现点，不可调换。

    原先的 `extra` 分类已删除：只有 `extra` 有字的页也属 `text`（它有可写槽，见
    `text_slots()` / `rewrite_page()`）—— 「字在哪一槽」不再是分类依据。
    """
    if tag is None:
        return "empty"
    if has_translate(tag):
        return "translate"
    slots = text_slots(tag)
    if not any(str(slot.value) for _label, slot in slots):
        return "empty"
    return "bare" if tag.type_id == nbt.TAG_STRING else "text"


# --------------------------------------------------------------------------
# 拆页与整本重建
# --------------------------------------------------------------------------


def split_pages(text: str, lines: int | None = None) -> List[str]:
    """把一段译文按「每页 `LIMITS["book"].lines`（14）行」切成若干整页。

    薄封装：实现与三条不变量都在 `layout.split_pages()`（I8，只有一份）。
    `book` 这一侧只负责「宽度档固定为 book」，不让调用方各自写死档位字符串。
    """
    return layout.split_pages(text, "book", lines)


def pages_needed(text: str, lines: int | None = None) -> int:
    """这段译文要占几页（≥ 1）。"""
    return len(split_pages(text, lines))


def exceeds_capacity(text: str, lines: int | None = None) -> bool:
    """这段译文拆页后是否超过 `MAX_PAGES`（唯一拒收条件，`validate` / `translate` 共用）。"""
    return pages_needed(text, lines) > MAX_PAGES


def stored_value(text: str, lines: int | None = None) -> str:
    """译文写回后**页首槽里实际存的那一段**（= 首块）。

    `apply` 与 `report` 的对账口径：书页的 `field_path` 指向原页，写回后它存的是
    首块（其余块在后面的溢出页里）⇒ 「已翻」判据必须拿首块比，而不是整段译文比，
    否则每一条多页译文都会被判成「该翻未翻」。
    """
    if not text:
        return ""
    return split_pages(text, lines)[0]


def rewrite_page(page: nbt.Tag, text: str) -> nbt.Tag:
    """把一页的可写文本槽换成 `text`：**页首槽写译文、其余槽清空**，返回同一个 Tag。

    兄弟字段（`click_event` / `color` / `bold` / `extra` 列表本身 / `with` …）逐字节保留，
    只改槽里的 `TAG_String.value`：

    * **页首槽**（`text`）← 译文 —— 这是渲染出来的一段；
    * **`extra[i]` 里的槽** ← 空串 —— 它们的英文已被译文的正文覆盖，不清空就会
      **重复显示**（页首是整段中文，`extra` 后面再跟一段英文原文）。

    这就是「`extra` 的英文既被抽取、又不会被重复渲染」的解法（D40 修正 2）：抽取侧
    靠 `visible_text()` 并入 `extra`，写回侧靠这里清空其余槽。两侧必须成对。

    `translate` 页（含「分隔线 + `extra` 里的键」的混合页）⇒ `BookError`：那类页的书页
    必须一个字节都不改（需求 §一.1 / §三「不做覆盖」）。
    """
    if has_translate(page):
        raise BookError(
            "该页靠 translate 键显示"
            f"（{', '.join(translate_keys(page))}），书页不得改写"
        )
    slots = text_slots(page)
    if not slots:
        raise BookError(
            "该页没有可写的可见文本槽"
            f"（{nbt.TAG_NAMES.get(getattr(page, 'type_id', -1))}），不能写入译文"
        )
    slots[0][1].value = str(text)
    for _label, slot in slots[1:]:
        slot.value = ""
    return page


def _overflow_page(sample: nbt.Tag, text: str) -> nbt.Tag:
    """按源页的**版本形态**造一个只含 `text` 的溢出页（需求 §2.2「保持原版本形态」）。

    * 源页是 `TAG_String` ⇒ 新页也是 `TAG_String`（旧版形态）；
    * 源页是 `{raw: <组件>}` ⇒ 新页 `{raw: {text: …}}`（1.21.5+ 的 SNBT 复合形态）；
    * 源页是 `{filtered: …}` ⇒ 镜像 `filtered`；
    * 源页是无包装复合 ⇒ 新页 `{text: …}`。

    溢出页**不带**源页的 `click_event` / `color`：那些是原页的展示属性，复制到溢出页
    会让「下一页」按钮在溢出文本上再出现一次（点一下跳两页）。只复制**包装层**。
    """
    if sample.type_id == nbt.TAG_STRING:
        return nbt.make_string(text)
    if sample.type_id != nbt.TAG_COMPOUND:
        raise BookError(
            f"页元素类型 {nbt.TAG_NAMES.get(sample.type_id, sample.type_id)} 无法派生溢出页"
        )
    unwrapped = _unwrap_filterable(sample)
    if unwrapped is not None:
        return nbt.make_compound([(unwrapped[0], _overflow_page(unwrapped[1], text))])
    return nbt.make_compound([("text", nbt.make_string(text))])


def rebuild_pages(
    pages_tag: nbt.Tag,
    translations: Mapping[int, str],
    lines: int | None = None,
) -> Tuple[List[nbt.Tag], Dict[int, int]]:
    """重建整本书的 `pages` 元素列表：原位改写 + 在其后插入溢出页。

    返回 `(新元素列表, {源页下标: 该页后插入的溢出页数})`。第二个返回值供讲台
    `Page` 指针按「前面插了几页」修正（需求 §四 caveat）。

    行为约定（逐条可测）：

    1. **未命中的页原样保留**（连 Tag 对象都不换），顺序不变；
    2. 命中的页：第 1 块**就地**写入原页（兄弟字段不动），第 2..k 块依次插在它正后方；
    3. 空译文（`""`）视为「不需要改」，不插页；
    4. 总页数超过 `MAX_PAGES` ⇒ `BookCapacity`，**且此时一个 Tag 都还没被改**
       （先算总量再动手），调用方可以安全地把整组判 `toolong`；
    5. 下标越界 / 不是列表 ⇒ `BookError`。
    """
    if pages_tag is None or pages_tag.type_id != nbt.TAG_LIST:
        raise BookError("pages 不是 TAG_List，无法重建")
    pages: List[nbt.Tag] = list(pages_tag.value.items)  # type: ignore[union-attr]

    chunks: Dict[int, List[str]] = {}
    for index in sorted(translations):
        if not isinstance(index, int) or isinstance(index, bool):
            raise BookError(f"页下标必须是 int，收到 {index!r}")
        if not 0 <= index < len(pages):
            raise BookError(f"页下标 {index} 越界（本书共 {len(pages)} 页）")
        text = translations[index]
        if text:
            chunks[index] = split_pages(str(text), lines)

    total = len(pages) + sum(len(chunk) - 1 for chunk in chunks.values())
    if total > MAX_PAGES:
        raise BookCapacity(total)  # 先算总量：此时还没有任何 Tag 被改动

    items: List[nbt.Tag] = []
    overflow: Dict[int, int] = {}
    for index, page in enumerate(pages):
        chunk = chunks.get(index)
        if not chunk:
            items.append(page)
            continue
        rewrite_page(page, chunk[0])
        items.append(page)
        for piece in chunk[1:]:
            items.append(_overflow_page(page, piece))
        overflow[index] = len(chunk) - 1
    return items, overflow


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------

_CASES: List = []


def _case(fn):
    _CASES.append(fn)
    return fn


#: 真图实测的页路径（`.mc-l10n/s4` 的 `entries.json`，逐字照抄）。
_REAL_PAGE = (
    "block_entities[9].Items[0].components.minecraft:written_book_content.pages[0]"
)


def _page(text: str, **extra: nbt.Tag) -> nbt.Tag:
    """一页 26.3 形态：`{raw: {text: …}}`，可带兄弟字段。"""
    inner = [("text", nbt.make_string(text))] + list(extra.items())
    return nbt.make_compound([("raw", nbt.make_compound(inner))])


@_case
def case_page_path_shape() -> None:
    """真图路径形态：页下标 / 容器 / 讲台指针三件套。"""
    assert is_page_path(_REAL_PAGE) is True, "真图页路径必须认出来"
    assert page_index(_REAL_PAGE) == 0, "页下标应为 0"
    assert is_page_path(_REAL_PAGE.replace("pages[0]", "pages[12]")) is True, "多位下标"
    assert page_index(_REAL_PAGE.replace("pages[0]", "pages[12]")) == 12, "多位下标取值错误"
    assert container_of(_REAL_PAGE) == (
        "block_entities[9].Items[0].components.minecraft:written_book_content.pages"
    ), f"容器路径错误: {container_of(_REAL_PAGE)}"
    # 只去**末尾**下标：容器内第几格（Items[0]）必须保住，否则同箱两本书撞组
    assert container_of(_REAL_PAGE).endswith("Items[0].components.minecraft:written_book_content.pages"), (
        "容器路径不得剥掉 Items[0]"
    )
    for not_page in (
        "block_entities[9].Items[0].components.minecraft:written_book_content.title.raw",
        "block_entities[9].Items[0].components.minecraft:written_book_content.pages",
        "block_entities[9].mypages[0]",
        "",
        None,
    ):
        assert is_page_path(not_page) is False, f"误认成页路径: {not_page!r}"
        assert container_of(not_page) is None, f"非页路径不该给容器: {not_page!r}"

    # 讲台：Lectern.Book 下的书 ⇒ Page 指针是 Lectern 的兄弟
    lectern_page = (
        "block_entities[3].Lectern.Book.components.minecraft:written_book_content.pages[2]"
    )
    assert lectern_path(lectern_page) == "block_entities[3].Lectern.Page", (
        f"讲台指针路径错误: {lectern_path(lectern_page)}"
    )
    assert lectern_path(container_of(lectern_page)) == "block_entities[3].Lectern.Page", (
        "容器路径也要能给讲台指针"
    )
    assert lectern_path(_REAL_PAGE) is None, "箱子里的书不该给讲台指针"
    # 真存档写法：讲台 BE 的字段就是 `Book` / `Page`（没有 `Lectern` 这一层）
    bare_book = "block_entities[3].Book.components.minecraft:written_book_content.pages[1]"
    assert lectern_path(bare_book) == "block_entities[3].Page", (
        f"真存档形态的讲台指针错误: {lectern_path(bare_book)}"
    )
    assert lectern_path("block_entities[3].Book.tag.pages[0]") == "block_entities[3].Page", (
        "旧版 `tag.pages` 挂在讲台下也要给指针"
    )
    assert lectern_path("block_entities[0].NotABook.pages[0]") is None, (
        "`NotABook` 不得被误认成 `Book` 字段"
    )
    assert lectern_path("block_entities[0].Items[0].components.minecraft:written_book_content.pages[0]") is None, (
        "`written_book_content`（小写 book）不得被当成 `Book` 字段"
    )
    assert lectern_path(None) is None and lectern_path("") is None, "空路径应返回 None"

    # 成书内容路径判定（`author` 分支的守卫）
    assert is_book_content_path(_REAL_PAGE) is True, "真图页路径在成书内容下"
    assert is_book_content_path(
        "block_entities[9].Items[0].components.minecraft:written_book_content.author"
    ) is True, "`minecraft:` 前缀也要命中"
    assert is_book_content_path("Entities[0].tag.author") is False, "普通 author 不算成书"
    assert is_book_content_path("block_entities[0].Items[0].tag.pages[0]") is False, (
        "旧版 `tag.pages` 路径不含内容键"
    )

    # 条目级判据：页 vs 书名（书名同 carrier，但不在 pages 列表里 ⇒ 不得进整本重建）
    page_entry = {"loc": {"type": "nbt_path", "carrier": "book"}, "field_path": _REAL_PAGE}
    title_entry = {
        "loc": {"type": "nbt_path", "carrier": "book"},
        "field_path": _REAL_PAGE.replace("pages[0]", "title.raw"),
    }
    author_entry = {
        "loc": {"type": "nbt_path", "carrier": "name"},
        "field_path": _REAL_PAGE.replace("pages[0]", "author"),
    }
    assert is_book_page_entry(page_entry) is True, "书页条目必须认出来"
    assert is_book_page_entry(title_entry) is False, "书名不是页（走 set_str）"
    assert is_book_page_entry(author_entry) is False, "作者不是页（走 set_str）"
    assert is_book_page_entry({"loc": None, "field_path": _REAL_PAGE}) is False, "loc=null 不是页"


def _slots(tag: nbt.Tag) -> List[Tuple[str, str]]:
    """自测辅助：把 `text_slots()` 折成 `(标签, 值)`，便于逐字断言。"""
    return [(label, str(slot.value)) for label, slot in text_slots(tag)]


@_case
def case_page_kind_and_visible_text() -> None:
    """页分类与可见文本：`translate` 先判、`extra` 并入可见文本（D40 修正 1 / 2）。"""
    plain = _page("Hello")
    assert page_kind(plain) == "text", "带字面的页应判 text"
    assert visible_text(plain) == "Hello", "页首文本抽取错误"
    assert _slots(plain) == [("raw.text", "Hello")], f"槽位标签错误: {_slots(plain)}"

    bare = nbt.make_string("Plain page")
    assert page_kind(bare) == "bare", "TAG_String 页应判 bare"
    assert visible_text(bare) == "Plain page", "旧版裸字符串页读不到文本"
    assert _slots(bare) == [("", "Plain page")], "裸字符串槽标签应为空串"

    # translate 页：书里只有键，没有文本槽
    keyed = nbt.make_compound([("raw", nbt.make_compound([("translate", nbt.make_string("book.rules"))]))])
    assert page_kind(keyed) == "translate", "translate 页应判 translate"
    assert visible_text(keyed) == "", "translate 页不得有可见文本（否则会被覆盖）"
    assert text_slots(keyed) == [], "translate 页没有可写文本槽"
    assert translate_keys(keyed) == ["book.rules"], "键名抽取错误"
    assert has_translate(keyed) is True, "has_translate 判错"

    # 带参数 / 兄弟字段的 translate 页
    param = nbt.make_compound(
        [
            (
                "raw",
                nbt.make_compound(
                    [
                        ("translate", nbt.make_string("death.attack")),
                        ("with", nbt.make_list(nbt.TAG_STRING, [nbt.make_string("Steve")])),
                    ]
                ),
            )
        ]
    )
    assert translate_keys(param) == ["death.attack"], "带 with 参数的键抽取错误"

    # ---- 修正 1：混合页（页首有分隔线 + extra 里是键）必须最先判成 translate
    # 真图形态逐字照抄：`{raw:{text:"-------------------\n", extra:[{translate:"…madeby"}]}}`
    mixed = nbt.make_compound(
        [
            (
                "raw",
                nbt.make_compound(
                    [
                        ("text", nbt.make_string("-------------------\n")),
                        (
                            "extra",
                            nbt.make_list(
                                nbt.TAG_COMPOUND,
                                [
                                    nbt.make_compound(
                                        [
                                            (
                                                "translate",
                                                nbt.make_string("book.iskerside.rules.madeby"),
                                            )
                                        ]
                                    )
                                ],
                            ),
                        ),
                    ]
                ),
            )
        ]
    )
    assert page_kind(mixed) == "translate", (
        "页首有分隔线、extra 里是 translate 键 ⇒ 必须先判 translate（否则会写书页）"
    )
    assert translate_keys(mixed) == ["book.iskerside.rules.madeby"], "混合页的键抽取错误"
    try:
        rewrite_page(mixed, "误写")
    except BookError:
        pass
    else:
        raise AssertionError("混合 translate 页不得被改写")

    # ---- 修正 2：只有 extra 有字 ⇒ 也属 text（不再有 extra 分类）
    extra_only = nbt.make_compound(
        [("raw", nbt.make_compound([("extra", nbt.make_list(nbt.TAG_COMPOUND, [_page("Tail")]))]))]
    )
    assert page_kind(extra_only) == "text", "只有 extra 有字也属 text（有可写槽）"
    assert visible_text(extra_only) == "Tail", "extra 里的字必须被抽出来（修正 2）"
    assert [label for label, _v in _slots(extra_only)] == ["raw.extra[0].raw.text"], (
        f"槽位标签错误: {_slots(extra_only)}"
    )

    # ---- 修正 2：页首 + extra 都有字 ⇒ 可见文本是两段按渲染顺序拼接
    both = nbt.make_compound(
        [
            (
                "raw",
                nbt.make_compound(
                    [
                        ("text", nbt.make_string("Head")),
                        ("extra", nbt.make_list(nbt.TAG_COMPOUND, [nbt.make_compound([("text", nbt.make_string(" Tail"))])])),
                    ]
                ),
            )
        ]
    )
    assert page_kind(both) == "text", "有页首字面应判 text"
    assert visible_text(both) == "Head Tail", "可见文本必须含 extra（否则那段英文永远翻不了）"
    assert _slots(both) == [("raw.text", "Head"), ("raw.extra[0].text", " Tail")], (
        f"槽位顺序/标签错误: {_slots(both)}"
    )

    # 空键组件的标签：`{"": "…"}` 不得拼成 `raw.`（带尾点的伪路径）
    empty_key = nbt.make_compound([("raw", nbt.make_compound([("", nbt.make_string("Dotless"))]))])
    assert _slots(empty_key) == [('raw.""', "Dotless")], f"空键槽标签错误: {_slots(empty_key)}"
    assert visible_text(empty_key) == "Dotless", "空键组件也是可见文本"

    # 空页 / 什么都不认
    assert page_kind(nbt.make_compound([("raw", nbt.make_string(""))])) == "empty", "空页应判 empty"
    assert page_kind(nbt.make_compound([("raw", nbt.make_compound([]))])) == "empty", "空复合应判 empty"
    assert page_kind(nbt.make_int(7)) == "empty", "非文本类型应判 empty"
    assert page_kind(None) == "empty", "None 应判 empty"


@_case
def case_rewrite_page_clears_extra() -> None:
    """修正 2 的写回侧：页首写译文、`extra` 槽清空、兄弟字段全部保留、不重复显示。"""
    dark = nbt.make_compound(
        [
            ("color", nbt.make_string("dark_gray")),
            ("bold", nbt.make_int(0)),
            ("text", nbt.make_string("\n Recently, the scientists officially declared …")),
        ]
    )
    page = nbt.make_compound(
        [
            (
                "raw",
                nbt.make_compound(
                    [
                        ("text", nbt.make_string("…中文标题…")),
                        ("extra", nbt.make_list(nbt.TAG_COMPOUND, [dark])),
                    ]
                ),
            )
        ]
    )
    before = nbt.dump(nbt.Node("", page))
    rewritten = rewrite_page(page, "头 尾")

    assert rewritten is page, "rewrite_page 必须原位返回同一个 Tag"
    # 页首槽是译文、extra 槽清空
    assert _slots(page) == [("raw.text", "头 尾"), ("raw.extra[0].text", "")], (
        f"写回后槽位错误: {_slots(page)}"
    )
    # 不重复显示：拼接出来只有一段中文
    assert visible_text(page) == "头 尾", f"写回后可见文本应只有译文: {visible_text(page)!r}"
    # 兄弟字段逐字节保留（color / bold）
    raw = nbt.compound_get(page, "raw")
    extra0 = nbt.compound_get(raw, "extra").value.items[0]  # type: ignore[union-attr]
    assert str(nbt.compound_get(extra0, "color").value) == "dark_gray", "color 兄弟字段被破坏"
    assert int(nbt.compound_get(extra0, "bold").value) == 0, "bold 兄弟字段被破坏"
    # 结构没变：字段名 / 列表长度一个不少
    assert [name for name, _t in raw.value] == ["text", "extra"], "raw 的字段被增删"
    assert len(nbt.compound_get(raw, "extra").value.items) == 1, "extra 列表被改成别的长度"  # type: ignore[union-attr]
    # 只有槽里的值变了：`color` / `bold` 的字节仍在 dump 里
    after_dump = nbt.dump(nbt.Node("", page))
    assert b"dark_gray" in after_dump, "写回后 dump 里找不到 color 值"
    assert before != after_dump, "写回后 dump 应该变（文本槽变了）"


@_case
def case_rebuild_pages_inserts_overflow() -> None:
    """拆页写回：只加页、不删不重排、兄弟字段不丢、字一个不少。"""
    click = nbt.make_compound(
        [("action", nbt.make_string("change_page")), ("page", nbt.make_int(2))]
    )
    page0 = _page("PAGE ZERO")
    page1 = _page("PAGE ONE", click_event=click)
    page2 = _page("PAGE TWO")
    pages_tag = nbt.make_list(nbt.TAG_COMPOUND, [page0, page1, page2])

    long_text = "长" * 200  # 12 字/行 ⇒ 17 行 ⇒ 2 页
    assert pages_needed(long_text) == 2, f"夹具应需 2 页，实际 {pages_needed(long_text)}"
    items, overflow = rebuild_pages(pages_tag, {1: long_text})

    assert len(items) == 4, f"3 页 + 1 溢出页应为 4，实际 {len(items)}"
    assert overflow == {1: 1}, f"溢出页计数错误: {overflow}"
    assert items[0] is page0, "第 0 页对象不得被替换"
    assert items[1] is page1, "被改写的原页必须原位（对象不变）"
    assert items[3] is page2, "原第 2 页必须仍在最后（只插入、不重排）"

    # 原页存首块，溢出页存其余块
    first_chunk, second_chunk = split_pages(long_text)
    assert visible_text(items[1]) == first_chunk, "原页应存首块"
    assert visible_text(items[2]) == second_chunk, "溢出页应存第 2 块"
    # 不丢字：两块拼回去（只比非空白字符）
    joined = visible_text(items[1]) + visible_text(items[2])
    assert "".join(ch for ch in joined if not ch.isspace()) == long_text, "拆页后丢了字"

    # 兄弟字段：click_event 留在原页，溢出页**不带**（否则「下一页」按钮会出现两次）
    component = nbt.compound_get(items[1], "raw")
    assert nbt.compound_get(component, "click_event") is not None, "click_event 兄弟字段不得丢"
    assert nbt.compound_get(nbt.compound_get(items[2], "raw"), "click_event") is None, (
        "溢出页不得复制 click_event"
    )
    # 溢出页保持版本形态（raw 包装）
    assert nbt.compound_get(items[2], "raw") is not None, "溢出页必须保持 {raw: …} 形态"

    # 未给译文的页一字不动
    assert visible_text(items[0]) == "PAGE ZERO", "未命中页被改动"
    assert visible_text(items[3]) == "PAGE TWO", "未命中页被改动"

    # 空译文 = 不需要改，不插页
    items2, overflow2 = rebuild_pages(pages_tag, {1: ""})
    assert len(items2) == 3 and overflow2 == {}, "空译文不该插页"

    # 没有译文时列表逐字节等价（幂等基础）
    items3, overflow3 = rebuild_pages(pages_tag, {})
    assert [nbt.dump(nbt.Node("", t)) for t in items3] == [
        nbt.dump(nbt.Node("", t)) for t in pages_tag.value.items
    ], "无译文时重建结果必须与原列表逐字节一致"
    assert overflow3 == {}


@_case
def case_rebuild_pages_capacity_and_errors() -> None:
    """页数上限与各类非法输入：先算总量再动手（失败时一个 Tag 都没被改）。"""
    pages = [nbt.make_string(f"p{i}") for i in range(MAX_PAGES)]
    pages_tag = nbt.make_list(nbt.TAG_STRING, pages)
    long_text = "长" * 200  # 2 页 ⇒ 100 + 1 = 101 > 100
    before = nbt.dump(nbt.Node("", pages_tag))
    try:
        rebuild_pages(pages_tag, {0: long_text})
    except BookCapacity as exc:
        assert exc.pages == MAX_PAGES + 1 and exc.limit == MAX_PAGES, f"容量异常信息错误: {exc}"
    else:
        raise AssertionError("超过 100 页必须报 BookCapacity")
    assert nbt.dump(nbt.Node("", pages_tag)) == before, "报容量时不得留下半改的树"

    # 恰好 100 页（99 页 + 1 页溢出）必须放行
    ok_pages = [nbt.make_string(f"p{i}") for i in range(MAX_PAGES - 1)]
    ok_items, ok_overflow = rebuild_pages(nbt.make_list(nbt.TAG_STRING, ok_pages), {0: long_text})
    assert len(ok_items) == MAX_PAGES and ok_overflow == {0: 1}, "恰好 100 页应放行"
    # 溢出页沿用源页形态：源页是 TAG_String ⇒ 新页也是 TAG_String
    assert ok_items[1].type_id == nbt.TAG_STRING, "旧版裸字符串页的溢出页也必须是字符串"

    # 非法输入
    for bad, why in (
        (nbt.make_string("x"), "pages 不是列表"),
        (None, "pages 为 None"),
    ):
        try:
            rebuild_pages(bad, {})
        except BookError:
            pass
        else:
            raise AssertionError(f"{why} 必须报 BookError")
    try:
        rebuild_pages(pages_tag, {MAX_PAGES: "x"})
    except BookError:
        pass
    else:
        raise AssertionError("页下标越界必须报 BookError")
    try:
        rebuild_pages(pages_tag, {-1: "x"})
    except BookError:
        pass
    else:
        raise AssertionError("负下标必须报 BookError")
    # translate 页不得被改写
    keyed = nbt.make_list(
        nbt.TAG_COMPOUND,
        [nbt.make_compound([("raw", nbt.make_compound([("translate", nbt.make_string("k"))]))])],
    )
    try:
        rebuild_pages(keyed, {0: "误写"})
    except BookError:
        pass
    else:
        raise AssertionError("translate 页不得被写入可见文本")


@_case
def case_capacity_helpers_agree_with_max_pages() -> None:
    """`exceeds_capacity` / `stored_value` 与 `MAX_PAGES`、`split_pages` 同口径。"""
    assert MAX_PAGES == 100, "成书页上限必须是 100"
    short = "短" * 10
    assert pages_needed(short) == 1, "短文只需 1 页"
    assert exceeds_capacity(short) is False, "短文不得判超容"
    assert stored_value(short) == short, "单页译文的「已存值」就是译文本身"
    assert stored_value("") == "", "空译文已存值为空串"

    # 单页容量 14 行 × 12 个汉字 = 168 字；造 100 页 = 16800 字，再多 1 页就超容
    per_page = 14 * 12
    exactly = "字" * (per_page * MAX_PAGES)
    assert pages_needed(exactly) == MAX_PAGES, f"16800 字应恰好 100 页，实际 {pages_needed(exactly)}"
    assert exceeds_capacity(exactly) is False, "恰好 100 页不得判超容"
    assert exceeds_capacity(exactly + "字") is True, "101 页必须判超容"
    many = split_pages("字" * (per_page * 2 + 5))
    assert len(many) == 3, f"2 页零 5 行应为 3 页，实际 {len(many)}"
    assert stored_value("字" * (per_page * 2 + 5)) == many[0], "已存值必须是首块"
    for index, chunk in enumerate(many):
        assert layout.wrap_lines(chunk, "book") <= 14, f"第 {index} 块超过 14 行"


def selftest() -> None:
    """依次执行全部自测用例；失败抛 `AssertionError("用例名: 原因")`。"""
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
    print("PASS book")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
