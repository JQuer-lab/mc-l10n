"""`.mca` 解压字节预筛（规格 6.1 第 3 步 / 5.4 ③）。

* 词表**从 `registry` 派生**（`registry.PREFILTER_WORDS`，A.2 的 22 个词），
  本模块不重复维护任何词表（I8）。
* 匹配对象是**未解析的解压字节**：`scan` 在读 8 KiB header、解压 payload 之后、
  `nbt.parse` 之前调用（6.1）。NBT 键名以明文存放，故裸子串匹配即可。
* 匹配是**裸字节子串匹配、无词边界、区分大小写**（A.2）：误命中只增加解析量，
  漏词会整块跳过，故词表宁宽勿窄；`Command` 与 `command` 必须都能命中。
* 预筛**只作用于 `.mca` 区块**；`.mcfunction` / `.json` / `.dat` / `level.dat` /
  `.nbt` 不走这一层（6.1）。预筛是召回闸门，不判断「是否有文本」。

自测：`python scripts/prefilter.py`，全过打印 `PASS prefilter` 并以 0 退出。
"""

from __future__ import annotations

import sys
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
    """返回命中的词（按词表顺序、去重）；`scan` 调试与 selftest 用。"""
    data = bytes(raw)
    return [word for word, needle in _WORDS if needle in data]


def match(raw: bytes) -> bool:
    """区块字节是否命中预筛；命中 ⇒ 需要 `nbt.parse` 精扫（6.1 第 4 步）。"""
    data = bytes(raw)
    for _word, needle in _WORDS:
        if needle in data:
            return True
    return False


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------

_CASES: List = []


def _case(fn):
    _CASES.append(fn)
    return fn


@_case
def case_words_derived_from_registry() -> None:
    """词表由 `registry.PREFILTER_WORDS` 派生（I8）；规模 = A.2 基线 + P1-A 扩展词。

    P1-A：词表从 22 扩到 `PREFILTER_WORDS_TOTAL`（+bossbar/team/scoreboard/storage/
    text_display/dialogue）。**代价已实测并接受**：全图 `match` 耗时 3.31 s → 4.29 s，
    因为匹配是「逐词扫全部解压字节、命中即 break」。不得为此改成单遍正则交替
    （实测 5.45 s，比 `bytes.__contains__` 的 memmem 短路更慢）。
    """
    assert words() == registry.PREFILTER_WORDS, "词表必须由 registry 派生，不得另抄一份"
    assert len(words()) == registry.PREFILTER_WORDS_TOTAL, (
        f"预筛词应为 {registry.PREFILTER_WORDS_TOTAL} 个，实际 {len(words())}"
    )
    derived = set(registry.DERIVED_KEYS)
    supplements = {"messages", "with", "extra", "fallback", "title", "subtitle",
                   "actionbar", "description"}
    assert set(words()) == derived | supplements | set(registry.EXTRA_SOURCE_WORDS), (
        "词表必须等于 14 派生键 + 补录词 + P1-A 扩展词"
    )


@_case
def case_command_case_sensitive() -> None:
    upper = b"\x08\x00\x07Command"
    lower = b"\x08\x00\x07command"
    assert match(upper) and match(lower), "两种大小写都必须命中（A.2 MUST）"
    upper_hits = match_detail(upper)
    lower_hits = match_detail(lower)
    assert upper_hits == ["Command"], f"大写只应命中 Command，实际 {upper_hits}"
    assert lower_hits == ["command"], f"小写只应命中 command，实际 {lower_hits}"
    assert match_detail(b"COMMAND") == [], "裸子串匹配区分大小写，全大写不应命中"


@_case
def case_every_word_matches() -> None:
    for word in words():
        blob = b"\x0a\x00\x00\x08\x00\x03foo" + word.encode("utf-8") + b"\x00"
        assert match(blob), f"词 {word!r} 未命中"
        assert word in match_detail(blob), f"词 {word!r} 未出现在命中明细里"


@_case
def case_empty_and_negative() -> None:
    assert match(b"") is False, "空字节串不得命中"
    assert match_detail(b"") == [], "空字节串命中明细必须为空"
    assert match(b"\x0a\x00\x00\x00") is False, "无任何词头的区块不得命中"
    assert match(b"NothingToSeeHere") is False, "无关字节不得命中"


@_case
def case_prefilter_true_false_equivalence_at_word_level() -> None:
    """5.3 对照：`prefilter=True` 的路由键必须全部在词表内，`False` 的不参与。"""
    enabled = {route["key"] for route in registry.ROUTES if route["prefilter"]}
    disabled = {route["key"] for route in registry.ROUTES if not route["prefilter"]}
    assert enabled <= set(words()), f"prefilter=True 的键必须在词表内: {sorted(enabled - set(words()))}"
    assert enabled | disabled == {route["key"] for route in registry.ROUTES}, "路由键分类必须完备"
    for word in enabled:
        assert match(word.encode("utf-8")), f"启用预筛的键 {word!r} 必须能命中自身"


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
    print("PASS prefilter")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
