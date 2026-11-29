"""成书汉化：载体识别、拆页、整本 `pages` 重建。

## 为什么书要单开一个模块

书是唯一「写回单元 ≠ 条目单元」的载体：条目是**一页**，写回却是**整本书的 `pages`
列表**（超长页要往列表中间插溢出页）。`apply` 因此不能走 `nbt.set_str` 的逐条路径，
必须先把同一本书的所有待写页收集起来、一次性重建列表、再整体替换。这套判定
（哪条是书页、书页属于哪个容器、拆几页、讲台指针偏移几格）与 `detect` / `validate` /
`report` 三处都要用，放一个模块里只写一遍。

## 三条硬约束（与需求逐条对应）

* **绝不丢字**：超长译文由 `layout.split_pages()` 切成整页，第 2 页起作为**新页**
  插在原页正后方 ⇒ 每一个字都在存档里、都看得见。
* **只加页、不删页、不重排**：`rebuild_pages()` 只做「原位改写 + 插入」，原页顺序不变、
  未命中的页连 Tag 对象都不换（`is` 相等），作者的分页 / 留白意图原样保留。
* **`translate` 页零字节改动**：这类页里只有键名（英文在材质包），书页不能动，写回落在
  资源包的 `zh_cn.*`（既有 `lang_key` 路径）。本模块**不**碰它，只负责把它识别出来
  （`page_kind() == "translate"` / `translate_keys()`）。注意「有没有键」优先于
  「有没有可见字面」—— 实测规则书的分隔页是「一段 `---` + `extra` 里的键」，
  先判可见文本会把它误判成 `text` 页并写书页（见 `page_kind()`）。

## 层号

L3：只 import `nbt` / `layout`（以及标准库）。不 import `apply` / `detect`，避免环。
"""

from __future__ import annotations

import re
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
#: * 早期把「讲台」当路径前缀时写的 `Lectern.Book` / `Lectern.Page`；
#: * 真存档里讲台 BE 的字段是**直接** `Book` / `Page`（没有 `Lectern` 这一层复合），
#: 我们的 `field_path` 是 `block_entities[i].<字段>`，所以实际是 `block_entities[i].Book`。
#:
#: 两种都要认，否则实测里一个讲台都修不到指针。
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
    """拆页后总页数超过 `MAX_PAGES`（100）⇒ 该组整本不写（整组不写口径）。"""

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

    实测形态（`.mc-l10n/s4` 的 `entries.json` 实证）：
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
    见 `_LECTERN_MARKERS`）。只因「插入溢出页会让后面页的下标 +1」才需要它。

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
    这里的用途是「这一页**画出来**的字」，hover 提示是另一层 UI（玩家必须悬停才看得到），
    由 `hover_slots()` 单独收集。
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

    `extra` **必须**算进来（复合页的可见文本 = 页首槽 + 按渲染顺序的 `extra`）。实测 5/8 的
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


#: 悬停事件的键名（26.3 是 `hover_event`，1.20.x 及更早是驼峰 `hoverEvent`）。
_HOVER_KEYS: Tuple[str, ...] = ("hover_event", "hoverEvent")

#: 悬停事件里承载文本的键（新版 `value`，老版 `contents`）。
_HOVER_VALUE_KEYS: Tuple[str, ...] = ("value", "contents")


def hover_slots(page: nbt.Tag) -> List[Tuple[str, str]]:
    """该页所有**悬停提示文本**，按渲染顺序给出 `(相对路径, 文本)`。

    `hover_event` 里的字是玩家把鼠标停在书页某一段上才看到的提示（笑点 / 注释），
    它不在 `text_slots()` 里（那是「画出来的字」），但同样是玩家可见英文，必须建条目。
    实测（26.3 真图 105 处）只有一种形态：

        {show_text, value:{text:"Like this!", color:"…", italic:…}}

    相对路径形如 `raw.extra[10].hover_event.value.text`，由调用方拼上
    `…pages[3].` 前缀成为可导航的 `field_path`（`nbt.get_path` / `set_str` 都能解）。
    只走**页自身 → `extra[i]` 递归**这条渲染路径，与 `text_slots()` 同一条链 ——
    hover 里 `value` 组件的 `extra` 不追（那层文本与 `value.text` 同属一个悬停块，
    单取 `text` 叶子就能写入，追进去反而会拿到无法定位的路径）。

    三条判据：

    * `action` 缺省或等于 `show_text` 才收（`show_item` / `show_entity` 的 `value`
      是物品 / 实体描述，不是这段提示的正文）；
    * `value` / `contents` 是**字符串** ⇒ 整串当文本，路径指到该键本身；
    * 是**复合** ⇒ 取 `text` 叶子（空键写成 `""` 的形态路径表达不了，跳过）；
      `translate` 值不收（英文在语言文件里，书页零字节改动）。
    """
    out: List[Tuple[str, str]] = []
    _collect_hover_slots(page, "", out)
    return out


def _collect_hover_slots(
    tag: nbt.Tag, prefix: str, out: List[Tuple[str, str]]
) -> None:
    """`hover_slots()` 的递归体：页自身 → `extra[i]`，只在 `hover_event` 处取值。"""
    if tag is None:
        return
    if tag.type_id == nbt.TAG_STRING:
        return
    if tag.type_id != nbt.TAG_COMPOUND:
        return
    unwrapped = _unwrap_filterable(tag)
    if unwrapped is not None:
        _collect_hover_slots(unwrapped[1], _join(prefix, unwrapped[0]), out)
        return
    for name in _HOVER_KEYS:
        event = nbt.compound_get(tag, name)
        if event is None or event.type_id != nbt.TAG_COMPOUND:
            continue
        hit = _hover_text_of(event)
        if hit is not None:
            out.append((_join(_join(prefix, name), hit[0]), hit[1]))
    extra = nbt.compound_get(tag, _EXTRA)
    if extra is not None and extra.type_id == nbt.TAG_LIST:
        for index, item in enumerate(extra.value.items):  # type: ignore[union-attr]
            _collect_hover_slots(item, _join(prefix, f"extra[{index}]"), out)


def _hover_text_of(event: nbt.Tag) -> Tuple[str, str] | None:
    """一个 `hover_event` 节点 ⇒ `(相对路径, 文本)`；不是 `show_text` 则 `None`。"""
    action = nbt.compound_get(event, "action")
    if action is not None and action.type_id == nbt.TAG_STRING:
        if str(action.value) != "show_text":
            return None
    for key in _HOVER_VALUE_KEYS:
        node = nbt.compound_get(event, key)
        if node is None:
            continue
        if node.type_id == nbt.TAG_STRING:
            text = str(node.value)
            return (key, text) if text else None
        if node.type_id != nbt.TAG_COMPOUND:
            continue
        if nbt.compound_get(node, _TRANSLATE) is not None:
            return None
        for name in nbt.COMPONENT_TEXT_KEYS:
            if not name:
                continue  # 空键写不成路径（`parse_path` 会多切一段）
            leaf = nbt.compound_get(node, name)
            if leaf is not None and leaf.type_id == nbt.TAG_STRING:
                text = str(leaf.value)
                return (f"{key}.{name}", text) if text else None
        return None
    return None


def translate_keys(tag: nbt.Tag) -> List[str]:
    """该页里所有 `translate` 键名（页首组件 + 各 `extra` 组件，按渲染顺序去重保序）。

    `translate` 页的英文在材质包语言文件里，书里只有键名 ⇒ 这是「按**键名**去定位」
    的输入。书页本身一个字节都不改，中文写进 `zh_cn.*` 的同名键。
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

    **`translate` 必须最先判**：实测规则书的分隔页形态是
    `{raw:{text:"-------------------\\n", extra:[{translate:"book.iskerside.rules.madeby"}]}}`
    —— 页首有可见字面（分隔线）、`extra` 里是键。若按「先判可见文本」的顺序，这页会被
    判成 `text`、建出一条「分隔线」条目，模型一旦返回非空译文就会**写书页**，
    直接违反「`translate` 页书页一个字节都不改」。判定顺序是这条不变量的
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

    薄封装：实现与三条不变量都在 `layout.split_pages()`（只有一份）。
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

    这就是「`extra` 的英文既被抽取、又不会被重复渲染」的解法：抽取侧
    靠 `visible_text()` 并入 `extra`，写回侧靠这里清空其余槽。两侧必须成对。

    `translate` 页（含「分隔线 + `extra` 里的键」的混合页）⇒ `BookError`：那类页的书页
    必须一个字节都不改（「不做覆盖」）。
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
    """按源页的**版本形态**造一个只含 `text` 的溢出页（保持源页的版本形态）。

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
    `Page` 指针按「前面插了几页」修正（只加页不重排 ⇒ 指针要跟着挪）。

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
