"""`.mca` 解压字节预筛（规格 6.1 第 3 步 / 5.4 ③）。

* 词表**从 `registry` 派生**（`registry.PREFILTER_WORDS` 的 22 个词），
  本模块不重复维护任何词表。
* 匹配对象是**未解析的解压字节**：`scan` 在读 8 KiB header、解压 payload 之后、
  `nbt.parse` 之前调用（6.1）。NBT 键名以明文存放，故裸子串匹配即可。
* 匹配是**裸字节子串匹配、无词边界、区分大小写**：误命中只增加解析量，
  漏词会整块跳过，故词表宁宽勿窄；`Command` 与 `command` 必须都能命中。
* 预筛**只作用于 `.mca` 区块**；`.mcfunction` / `.json` / `.dat` / `level.dat` /
  `.nbt` 不走这一层（6.1）。预筛是召回闸门，不判断「是否有文本」。
"""

from __future__ import annotations

from typing import List, Tuple

import registry

#: `(词, UTF-8 字节)` 对照表；顺序即 `registry.PREFILTER_WORDS` 的顺序（确定性）。
_WORDS: Tuple[Tuple[str, bytes], ...] = tuple(
    (word, word.encode("utf-8")) for word in registry.PREFILTER_WORDS
)


def words() -> Tuple[str, ...]:
    """A.2 的 22 个预筛词（唯一来源：`registry`）。"""
    return registry.prefilter_words()


def match_detail(raw: bytes) -> List[str]:
    """返回命中的词（按词表顺序、去重）；`scan` 调试用。"""
    data = bytes(raw)
    return [word for word, needle in _WORDS if needle in data]


def match(raw: bytes) -> bool:
    """区块字节是否命中预筛；命中 ⇒ 需要 `nbt.parse` 精扫（6.1 第 4 步）。"""
    data = bytes(raw)
    for _word, needle in _WORDS:
        if needle in data:
            return True
    return False
