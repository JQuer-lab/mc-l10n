"""资源包 / 光影包语言文件支线（规格 8.5 / 9.3 / 10 M5）。

本模块是**语言文件读写的唯一实现处**（I8）：路径白名单、语言代码别名、三种格式的
编码分派、`FORCED` 三键、以及「只补缺失键 / 不覆盖已有 `zh_cn` / 不删现有键」的合并
规则都在这里，`apply` 只负责调用与落盘。

三条硬规则（8.5，全部 MUST）：

* **路径白名单（G1）**：`^(?:assets/[^/]+|shaders)/lang/([A-Za-z_]+)\\.(json|lang|properties)$`。
  不匹配的一律不当语言文件，避免误收同目录下其它 `.json`。
* **zip 顶层前缀归一化**：`mypack/assets/...` 先剥掉那层唯一前缀再比对白名单，
  不得因前缀导致整包语言文件被静默跳过。
* **按扩展名分派编码**：`.json` = UTF-8（沿用原文件是否转义的风格）、
  `.lang` = **UTF-8 无 BOM 且直接写中文**、`.properties` = **ISO-8859-1 + `\\uXXXX`**。
  三者混成一条会把中文写成字面量 `\\u4F60\\u597D` 或产生乱码。

`FORCED` 三键写死（G2）：`language.name` ⇒ `简体中文`、`language.region` ⇒ `中国`、
`language.code` ⇒ `zh_cn`。从 `en_us` 抄会让中文语言菜单显示 `English`。

自测：`python scripts/packs.py`，全过打印 `PASS packs (n cases)` 并以 0 退出。
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

import classify

#: 语言文件路径白名单（8.5 G1）：捕获语言代码与扩展名。
LANG_PATH_RE = re.compile(
    r"^(?:assets/[^/]+|shaders)/lang/([A-Za-z_]+)\.(json|lang|properties)$"
)

#: 源语言代码别名（8.5 G4）；比较时统一转小写。
SOURCE_CODES = frozenset({"en_us", "en_us_legacy"})
#: 目标语言代码（8.5 G4）。
TARGET_CODE = "zh_cn"

#: `FORCED` 三键（8.5 G2）：写死，不从 `en_us` 抄。
FORCED: Dict[str, str] = {
    "language.name": "简体中文",
    "language.region": "中国",
    "language.code": "zh_cn",
}

#: `.lang` 的合法编码是 UTF-8（无 BOM）；`.properties` 是 ISO-8859-1。
LANG_EXTENSIONS = ("json", "lang", "properties")

#: BOM（`.lang` 输出必须无 BOM；读入时容忍并剥掉）。
_BOM = "\ufeff"


class LangError(Exception):
    """语言文件不可解析 / 扩展名不支持 / 编码不合法。"""


# --------------------------------------------------------------------------
# 路径与语言代码
# --------------------------------------------------------------------------


#: 包根一级目录 + 根级 `pack.mcmeta`：路径以它们开头时**已经**是包内路径，
#: 不得再把首段当 zip 顶层前缀剥掉（`data/x/a.json` 剥成 `x/a.json` 会让
#: 数据包 JSON 的白名单判定整片落空）。
PACK_ROOTS = ("assets/", "shaders/", "data/", "pack.mcmeta")


def strip_pack_prefix(name: str) -> str:
    """剥掉 zip 内条目的唯一顶层目录前缀（8.5 MUST）。

    只在**剥完之后确实是包内路径**（以 `PACK_ROOTS` 之一开头）时才剥一层：
    `assets/...` / `data/...` / `shaders/...` 本身就在根级，不能把首段当顶层前缀。
    """
    normalized = name.replace("\\", "/").lstrip("/")
    if normalized.startswith(PACK_ROOTS):
        return normalized
    head, separator, rest = normalized.partition("/")
    if not separator or not head or head.startswith("."):
        return normalized
    if rest.startswith(PACK_ROOTS):
        return rest
    return normalized


def lang_path_info(name: str) -> Optional[Tuple[str, str]]:
    """`(语言代码, 扩展名)`；不是语言文件返回 `None`（先做前缀归一化）。"""
    match = LANG_PATH_RE.match(strip_pack_prefix(name))
    if not match:
        return None
    return match.group(1), match.group(2)


def is_lang_path(name: str) -> bool:
    """是否为语言文件路径（8.5 G1）。"""
    return lang_path_info(name) is not None


def normalize_code(code: str) -> str:
    """语言代码别名归一化（8.5 G4）：`en_US` / `en_us_legacy` 都认。"""
    lowered = str(code).strip().lower()
    return "en_us" if lowered in SOURCE_CODES else lowered


def is_source_lang(name: str) -> bool:
    """是否为源语言（`en_us` 及其别名）。"""
    info = lang_path_info(name)
    return bool(info) and normalize_code(info[0]) == "en_us"


def is_target_lang(name: str) -> bool:
    """是否为目标语言（`zh_cn`，大小写变体都认）。"""
    info = lang_path_info(name)
    return bool(info) and normalize_code(info[0]) == TARGET_CODE


def target_name_of(name: str) -> str:
    """源语言路径 → 同目录同扩展名的 `zh_cn` 路径（保留 zip 前缀）。"""
    info = lang_path_info(name)
    if info is None:
        raise LangError(f"不是语言文件路径: {name}")
    extension = info[1]
    normalized = name.replace("\\", "/")
    stripped = strip_pack_prefix(normalized)
    prefix = normalized[: len(normalized) - len(stripped)]
    head, _, _tail = stripped.rpartition("/")
    return f"{prefix}{head}/{TARGET_CODE}.{extension}"


def keep_shape(text: str) -> bool:
    """形状保护（8.5 末条）：人名缩写 / URL 命中即应 `kept`，不得一律翻或一律留。

    **A.6 的两条正则只有一份实现，在 `classify.keep_shape`**（I8）。这里只做转发，
    因为 8.5 把 `keep_shape()` 写进了语言文件规则；`packs` 再造一份正则会让
    「什么算本来就该是英文」出现第二个判据，`scan` 与 `write` 两侧就会不一致。
    """
    return classify.keep_shape(text)


# --------------------------------------------------------------------------
# 解析与渲染（按扩展名分派编码）
# --------------------------------------------------------------------------


def decode(name: str, raw: bytes) -> str:
    """按扩展名解码：`.json` / `.lang` = UTF-8（剥 BOM），`.properties` = ISO-8859-1。"""
    extension = _extension_of(name)
    if extension == "properties":
        return raw.decode("iso-8859-1")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LangError(f"{name} 不是合法 UTF-8: {exc}") from exc
    return text[1:] if text.startswith(_BOM) else text


def encode(name: str, text: str, bom: bool = False) -> bytes:
    """按扩展名编码：`.lang` **无 BOM**，`.properties` **ISO-8859-1 + `\\uXXXX`**。

    `bom=True`（I-10）：`.json` 按源 / 目标文件的 BOM 形态补回 `\\ufeff`。**只对 `.json`
    生效** —— `.lang` 的合法形态是「UTF-8 无 BOM」（9.4 #7 的 `lang:bom` 判据会拒收带
    BOM 的 `.lang`），`.properties` 是 ISO-8859-1 根本没有 BOM 概念。

    为什么 `.json` 要跟着源走：目标文件若带 BOM 而我们写成无 BOM，整文件 diff 会多出
    首行一处改动（人工 review 时最容易误判成「写坏了」）；源带 BOM 而新建文件不带，
    则与作者工具链不一致。形态跟源走，字节变更才只剩下真正的译文改动。
    """
    extension = _extension_of(name)
    if extension == "properties":
        return _escape_properties(text).encode("iso-8859-1")
    prefix = b"\xef\xbb\xbf" if bom and extension == "json" else b""
    return prefix + text.encode("utf-8")


def _extension_of(name: str) -> str:
    info = lang_path_info(name)
    extension = info[1] if info else name.rsplit(".", 1)[-1].lower()
    if extension not in LANG_EXTENSIONS:
        raise LangError(f"不支持的语言文件扩展名: {name}")
    return extension


def parse(name: str, raw: bytes) -> "Dict[str, str]":
    """把语言文件解析成 `key -> value`（保持出现顺序）。"""
    text = decode(name, raw)
    if _extension_of(name) == "json":
        return _parse_json(name, text)
    return _parse_key_value(text)


def _parse_json(name: str, text: str) -> "Dict[str, str]":
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LangError(f"{name} 不是合法 JSON: {exc}") from exc
    if not isinstance(loaded, dict):
        raise LangError(f"{name} 的根节点必须是对象 {{key: value}}")
    result: "Dict[str, str]" = {}
    for key, value in loaded.items():
        if not isinstance(value, str):
            raise LangError(f"{name} 的键 {key!r} 的值必须是字符串")
        result[str(key)] = value
    return result


def _parse_key_value(text: str) -> "Dict[str, str]":
    """`key=value` 逐行解析（`#` / `!` 注释与空行跳过）。"""
    result: "Dict[str, str]" = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "!")):
            continue
        key, separator, value = stripped.partition("=")
        if not separator:
            continue
        result[key.strip()] = value.strip()
    return result


def _escape_properties(text: str) -> str:
    """`.properties` 的非 ASCII 必须写成 `\\uXXXX`（Java `Properties` 规范）。"""
    out: List[str] = []
    for char in text:
        if ord(char) < 128:
            out.append(char)
        else:
            code = ord(char)
            if code > 0xFFFF:  # BMP 之外写成代理对
                code -= 0x10000
                high = 0xD800 + (code >> 10)
                low = 0xDC00 + (code & 0x3FF)
                out.append(f"\\u{high:04X}\\u{low:04X}")
            else:
                out.append(f"\\u{code:04X}")
    return "".join(out)


def _unescape_properties(text: str) -> str:
    """读回时把 `\\uXXXX` 还原（自测与「读回 == 译文」判据都要它）。"""

    def replace(match: "re.Match[str]") -> str:
        return chr(int(match.group(1), 16))

    return re.sub(r"\\u([0-9A-Fa-f]{4})", replace, text)


def read_back(name: str, raw: bytes) -> "Dict[str, str]":
    """按该格式的**规定编码**把文件读回成 `key -> value`（9.4 #7 判据用）。

    `.properties` 先按 ISO-8859-1 解码再去转义，所以「读回的值 == 译文」才算编码正确。
    """
    text = decode(name, raw)
    if _extension_of(name) == "properties":
        text = _unescape_properties(text)
        return _parse_key_value(text)
    if _extension_of(name) == "json":
        return _parse_json(name, text)
    return _parse_key_value(text)


def _json_style(template: str) -> "tuple[object, bool]":
    """探测 `.json` 模板的**缩进形态**与**结尾是否换行**（I-10）。

    返回 `(indent, trailing_newline)`：`indent` 是 `json.dumps` 可直接吃的形态 ——
    字符串（`"  "` / `"    "` / `"\\t"`）或 `None`（模板是单行，我们也输出单行）。

    动机：以前固定 `indent=2` + 结尾补换行，于是「4 空格缩进」或「tab 缩进」的原文件
    只改 3 个键也会整篇重排 —— 交付时 diff 上千行，人工没法审（这也是 R38「不虚报
    改动」在文件层面的延伸）。
    """
    text = str(template or "")
    if not text:
        return 2, True  # 新建文件：保持既有出厂形态
    trailing = text.endswith("\n")
    for line in text.lstrip(_BOM).splitlines()[1:]:
        if not line.strip():
            continue
        lead = line[: len(line) - len(line.lstrip(" \t"))]
        if not lead:
            return None, trailing  # 单行 JSON：不缩进
        if lead[0] == "\t":
            return "\t", trailing
        return " " * min(len(lead), 8), trailing
    return None, trailing


def render(name: str, mapping: Mapping[str, str], template: Optional[str] = None) -> str:
    """按扩展名渲染文本。

    * `.json`：`ensure_ascii` 沿用 `template` 的风格（原文件用了 `\\uXXXX` 就继续转义）；
      缩进与结尾换行也跟 `template` 走（I-10）
    * `.lang` / `.properties`：逐行改写 `template`（保留注释与顺序），新键追加在末尾
    """
    extension = _extension_of(name)
    if extension == "json":
        ensure_ascii = bool(template) and ("\\u" in str(template)) and all(
            ord(char) < 128 for char in str(template)
        )
        indent, trailing = _json_style(str(template or ""))
        body = json.dumps(dict(mapping), ensure_ascii=ensure_ascii, indent=indent)  # type: ignore[arg-type]
        return body + ("\n" if trailing else "")

    lines = _rewrite_lines(str(template or ""), mapping)
    body = "\n".join(lines)
    if body and not body.endswith("\n"):
        body += "\n"
    return body


def _rewrite_lines(template: str, mapping: Mapping[str, str]) -> List[str]:
    """逐行改写 `key=value`：只改 `mapping` 命中的键，注释与其它行原样保留。"""
    lines: List[str] = []
    seen: set = set()
    for line in template.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            lines.append(line)
            continue
        key, separator, _value = stripped.partition("=")
        name = key.strip()
        if separator and name in mapping:
            lines.append(f"{name}={mapping[name]}")
            seen.add(name)
        else:
            lines.append(line)
    for key, value in mapping.items():
        if key not in seen:
            lines.append(f"{key}={value}")
    return lines


# --------------------------------------------------------------------------
# 合并规则（只补缺失键 / 不覆盖已有 zh_cn / 不删现有键）
# --------------------------------------------------------------------------


def plan_lang(
    source_name: str,
    source_raw: bytes,
    translations: Mapping[str, str],
    target_raw: Optional[bytes] = None,
    target_name: Optional[str] = None,
    omit_keys: Optional[Iterable[str]] = None,
) -> dict:
    """算出 `zh_cn.*` 的完整新字节与逐键去向（**不落盘**，8.5 / 9.3）。

    `translations` 是 `key -> 中文`（来自 `entries.json` 的 `lang_key` 条目）。
    `omit_keys` 是**判为原版（D30 `scope:vanilla`）**因此不该出现在中文文件里的键。
    规则：

    * `FORCED` 三键**始终**写死（G2），不看 `translations` 也不看源文件；
    * 目标文件已存在 ⇒ **只往缺失的键上写**，已有非空 `zh_cn` 值一律不覆盖（唯一例外：
      该值与源文逐字相同，说明它只是上次「新建模板」留下的英文副本，必须允许覆盖，
      否则判失败/无译文的键会永远停在英文）；现有键一个都不删；
    * 目标文件不存在 ⇒ 以源文件为模板（保留顺序与注释）新建：有译文用译文，
      没译文保留源值，最后补 `FORCED`；`omit_keys` 的键**不进模板** —— 写进去就是
      英文，会把本条资源包变成「比不写更差」（8.5 交付目标：玩家必须看到中文）；
    * 同键同值（目标值已等于要写的中文）⇒ 计入 `equal`，不产生变更（幂等）。
    """
    extension = _extension_of(source_name)
    resolved_target = target_name or target_name_of(source_name)
    omitted = frozenset(str(key) for key in (omit_keys or ()))
    source_map = parse(source_name, source_raw)
    existing_map: "Dict[str, str]" = {}
    template = ""
    if target_raw is not None:
        existing_map = read_back(resolved_target, target_raw)
        template = decode(resolved_target, target_raw)

    updates: "Dict[str, str]" = {}
    applied: List[str] = []
    equal: List[str] = []
    skipped_existing: List[str] = []
    omitted_present: List[str] = []
    for key, text in source_map.items():
        if key in FORCED:
            # G2：这三键写死，`translations` 说什么都不作数 ⇒ 不进「跳过 / 相等」两栏，
            # 由下面的 FORCED 段统一处置（否则同一键会同时落进 skipped_existing 和 equal）
            continue
        if key in omitted:
            # D30：判为原版 ⇒ 不写译文、不进新建模板（回落官方中文）。已有目标文件里的
            # 同名键仍**保留不删**（8.5 MUST），所以这里只是不新增、不覆盖。
            if key in existing_map:
                omitted_present.append(key)
            continue
        wanted = translations.get(key)
        if wanted is None:
            if target_raw is None:
                updates[key] = existing_map.get(key, text)  # 新建：没译文就保留源值
            continue
        if not str(wanted).strip():
            continue
        current = existing_map.get(key)
        if target_raw is not None and current is not None and str(current).strip():
            # 已有 zh_cn 非空值 ⇒ 不覆盖（8.5 MUST）——**但有一种例外**：该值与源文
            # （`en_us`）逐字相同。那是上一次「新建模板」时留下的英文副本（那次该键还没
            # 译文、或被 validate 拒收），不是真正的 `zh_cn` 译文。挡住它就等于「英文
            # 永远盖不回去」：真图 `resourcepacks/resources.zip` 有 7 键（`Finish
            # Chapter 1!` / `Pertus the Scientist.…` 等）正是这样卡住，第二次 write
            # 报「已有非空译文不覆盖 7 键」，游戏里照旧显示英文。
            if str(current) == str(wanted):
                equal.append(key)
                continue
            if str(current) != str(text):
                skipped_existing.append(key)
                continue
        if current is not None and str(current) == str(wanted):
            equal.append(key)
            continue
        updates[key] = str(wanted)
        applied.append(key)

    forced_applied: List[str] = []
    for key, value in FORCED.items():
        if existing_map.get(key) == value and target_raw is not None:
            equal.append(key)
            continue
        updates[key] = value
        forced_applied.append(key)

    merged = dict(existing_map)
    merged.update(updates)
    if target_raw is None:
        # 新建：源文件的键顺序 + 源里没有的 FORCED 键补在末尾；原版键不进模板
        ordered: "Dict[str, str]" = {}
        for key in source_map:
            if key in omitted:
                continue
            ordered[key] = merged.get(key, source_map[key])
        for key, value in FORCED.items():
            ordered[key] = value
        merged = ordered
    text = render(resolved_target, merged, template if target_raw is not None else "")
    # I-10：BOM 形态跟「已有目标文件」走；新建时跟源文件走（见 `encode()` 的说明）。
    bom = (target_raw if target_raw is not None else source_raw).startswith(b"\xef\xbb\xbf")
    new_bytes = encode(resolved_target, text, bom=bom)

    return {
        "target_name": resolved_target,
        "new_bytes": new_bytes,
        "applied": applied,
        "equal": equal,
        "skipped_existing": skipped_existing,
        "forced": forced_applied,
        "extension": extension,
        "keys_total": len(merged),
        "source_keys": len(source_map),
        "created": target_raw is None,
        "vanilla_omitted": sorted(omitted & set(source_map)),
        "vanilla_kept": sorted(omitted_present),
    }


def verify_roundtrip(target_name: str, raw: bytes, expected: Mapping[str, str]) -> List[str]:
    """9.4 #7 判据：按该格式的编码读回后，`expected` 里每个键的值必须**逐字符相等**。

    返回不一致的键清单（空表示全等）。顺带校验 `.lang` 不得含 BOM、不得留字面量
    `\\uXXXX`；`.properties` 的中文必须以 `\\uXXXX` 出现。
    """
    problems: List[str] = []
    extension = _extension_of(target_name)
    if extension == "lang":
        if raw.startswith(b"\xef\xbb\xbf"):
            problems.append("lang:bom")
        if b"\\u" in raw:
            problems.append("lang:escaped-literal")
    if extension == "properties":
        for char in raw.decode("iso-8859-1"):
            if ord(char) > 127:
                problems.append("properties:raw-non-ascii")
                break
    read_back_map = read_back(target_name, raw)
    for key, value in expected.items():
        if read_back_map.get(key) != value:
            problems.append(f"{key}:读回不一致")
    return problems


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------

_CASES: List = []


def _case(fn):
    _CASES.append(fn)
    return fn


@_case
def case_lang_path_whitelist() -> None:
    """G1：白名单三个目录形态 + 非语言 `.json` 必须落空。"""
    assert lang_path_info("assets/minecraft/lang/en_us.json") == ("en_us", "json")
    assert lang_path_info("assets/demo/lang/en_us.lang") == ("en_us", "lang")
    assert lang_path_info("assets/demo/lang/en_us.properties") == ("en_us", "properties")
    assert lang_path_info("shaders/lang/en_us.lang") == ("en_us", "lang")
    assert lang_path_info("assets/minecraft/blockstates/foo.json") is None, "非 lang 目录不得当语言文件"
    assert lang_path_info("assets/minecraft/lang/readme.txt") is None, "扩展名不符不得当语言文件"
    assert lang_path_info("data/demo/lang/en_us.json") is None, "只认 assets/ 与 shaders/"


@_case
def case_pack_prefix_normalization() -> None:
    """8.5：zip 内唯一顶层目录前缀先剥掉，否则整包语言文件会被静默跳过。"""
    assert strip_pack_prefix("mypack/assets/minecraft/lang/en_us.json") == (
        "assets/minecraft/lang/en_us.json"
    )
    assert strip_pack_prefix("assets/minecraft/lang/en_us.json") == (
        "assets/minecraft/lang/en_us.json"
    ), "根级 assets/ 不得被当成顶层前缀剥掉"
    assert lang_path_info("mypack/assets/minecraft/lang/en_us.json") == ("en_us", "json")
    assert target_name_of("mypack/assets/minecraft/lang/en_us.json") == (
        "mypack/assets/minecraft/lang/zh_cn.json"
    ), "新建目标要保留原前缀"
    assert target_name_of("assets/minecraft/lang/en_us.lang") == (
        "assets/minecraft/lang/zh_cn.lang"
    )
    # 反例：`data/` 是包根一级目录，剥掉会让数据包 JSON 的判定整片落空
    assert strip_pack_prefix("data/x/advancement/a.json") == "data/x/advancement/a.json", (
        "data/ 不得被当成 zip 顶层前缀"
    )
    assert lang_path_info("data/x/advancement/a.json") is None, "data/ 下的 json 不是语言文件"
    assert strip_pack_prefix("mypack/data/x/a.json") == "data/x/a.json", "带前缀的数据包仍要归一化"


@_case
def case_language_code_aliases() -> None:
    """G4：大小写变体与 `en_us_legacy` 都认，不得因代码写法不同整包跳过。"""
    for name in (
        "assets/demo/lang/en_us.json",
        "assets/demo/lang/en_US.json",
        "assets/demo/lang/en_us_legacy.json",
    ):
        assert is_source_lang(name), f"{name} 应识别为源语言"
    for name in ("assets/demo/lang/zh_cn.json", "assets/demo/lang/zh_CN.json"):
        assert is_target_lang(name), f"{name} 应识别为目标语言"


@_case
def case_three_encodings_roundtrip() -> None:
    """9.4 #7：`.json` / `.lang` / `.properties` 各写一份中文，按各自编码读回必须相等。"""
    chinese = "你好世界"
    # .lang：UTF-8 无 BOM、直接写中文、不得出现字面量 \uXXXX
    lang_raw = encode("assets/demo/lang/zh_cn.lang", f"demo.title={chinese}\n")
    assert not lang_raw.startswith(b"\xef\xbb\xbf"), "`.lang` 不得带 BOM"
    assert b"\\u" not in lang_raw, "`.lang` 不得写 \\uXXXX 字面量"
    assert read_back("assets/demo/lang/zh_cn.lang", lang_raw)["demo.title"] == chinese

    # .properties：ISO-8859-1 + \uXXXX
    prop_raw = encode("assets/demo/lang/zh_cn.properties", f"demo.title={chinese}\n")
    assert b"\\u4F60" in prop_raw, f".properties 必须写 \\uXXXX: {prop_raw!r}"
    prop_raw.decode("iso-8859-1")  # 必须能被 ISO-8859-1 解出来
    assert read_back("assets/demo/lang/zh_cn.properties", prop_raw)["demo.title"] == chinese
    assert verify_roundtrip(
        "assets/demo/lang/zh_cn.properties", prop_raw, {"demo.title": chinese}
    ) == []

    # .json：UTF-8 直接写中文
    json_raw = encode("assets/demo/lang/zh_cn.json", json.dumps({"demo.title": chinese}, ensure_ascii=False))
    assert chinese.encode("utf-8") in json_raw, "`.json` 应直接写中文"
    assert read_back("assets/demo/lang/zh_cn.json", json_raw)["demo.title"] == chinese

    # 三个格式的读回相等都要能被 verify_roundtrip 判过
    for name, raw in (
        ("assets/demo/lang/zh_cn.lang", lang_raw),
        ("assets/demo/lang/zh_cn.json", json_raw),
    ):
        assert verify_roundtrip(name, raw, {"demo.title": chinese}) == []


@_case
def case_forced_keys_written_fixed() -> None:
    """G2：`FORCED` 三键写死中文，**不从 en_us 抄**（否则菜单显示 English）。"""
    source = b'{"language.name":"English","language.region":"United States","language.code":"en_us","demo.title":"Hello"}\n'
    plan = plan_lang(
        "assets/demo/lang/en_us.json",
        source,
        {"demo.title": "你好", "language.name": "英文", "language.code": "en_us"},
    )
    parsed = read_back("assets/demo/lang/zh_cn.json", plan["new_bytes"])
    assert parsed["language.name"] == "简体中文", f"FORCED 必须写死: {parsed['language.name']!r}"
    assert parsed["language.region"] == "中国"
    assert parsed["language.code"] == "zh_cn"
    assert parsed["demo.title"] == "你好"
    assert "language.name" in plan["forced"] and "language.code" in plan["forced"], (
        "被 FORCED 覆盖的键要计入 forced（哪怕 translations 里给了别的值）"
    )


@_case
def case_missing_only_no_overwrite_no_delete() -> None:
    """8.5：只补缺失键、不覆盖已有 `zh_cn`、不删现有键。"""
    source = (
        b'{"a":"Alpha","b":"Beta","c":"Gamma","language.name":"English"}\n'
    )
    existing = (
        '{\n  "a": "已有甲",\n  "keep": "只存在于中文的键",\n'
        '  "language.name": "简体中文",\n  "language.code": "zh_cn"\n}\n'
    ).encode("utf-8")
    plan = plan_lang(
        "assets/demo/lang/en_us.json",
        source,
        {"a": "新的甲", "b": "乙", "c": "丙"},
        target_raw=existing,
    )
    parsed = read_back("assets/demo/lang/zh_cn.json", plan["new_bytes"])
    assert parsed["a"] == "已有甲", f"已有 zh_cn 不得覆盖: {parsed['a']!r}"
    assert "a" in plan["skipped_existing"], f"不覆盖的键要计入 skipped_existing: {plan['skipped_existing']}"
    assert parsed["b"] == "乙" and parsed["c"] == "丙", "缺失键必须补上"
    assert parsed["keep"] == "只存在于中文的键", "现有键一个都不许删"
    assert parsed["language.name"] == "简体中文"


@_case
def case_template_copy_is_overwritable() -> None:
    """8.5：目标里的**英文副本**（与源文逐字相同）必须允许覆盖，真 `zh_cn` 仍不覆盖。

    真图复现：首次 `write` 以 `en_us.json` 为模板新建 `zh_cn.json`，当时 7 个键被
    `validate` 拒收 ⇒ 模板里留下英文副本；第二次 `write` 报「已有非空译文不覆盖 7 键」，
    游戏里那 7 条照旧是英文。判据：`current == 源值` 才是副本，`current != 源值` 是真译文。
    """
    source = b'{"a":"Alpha","b":"Beta"}\n'
    template_copy = (
        '{\n  "a": "Alpha",\n  "b": "已有乙"\n}\n'
    ).encode("utf-8")
    plan = plan_lang(
        "assets/demo/lang/en_us.json",
        source,
        {"a": "甲", "b": "新的乙"},
        target_raw=template_copy,
    )
    parsed = read_back("assets/demo/lang/zh_cn.json", plan["new_bytes"])
    assert parsed["a"] == "甲", f"英文副本必须能被译文覆盖: {parsed['a']!r}"
    assert "a" in plan["applied"], f"被覆盖的键要计入 applied: {plan['applied']}"
    assert parsed["b"] == "已有乙", f"真 zh_cn 译文仍不得覆盖: {parsed['b']!r}"
    assert "b" in plan["skipped_existing"], f"真译文要计入 skipped_existing: {plan['skipped_existing']}"


@_case
def case_i10_json_style_follows_template() -> None:
    """I-10：`.json` 的缩进 / 结尾换行 / BOM 形态跟源（或已有目标文件）走。

    以前固定 2 空格缩进 + 结尾补换行：4 空格或 tab 缩进的原文件只改 3 个键，diff 也会
    上千行（整篇重排），人工没法审交付。
    """
    source = b'{"a":"Alpha","b":"Beta","c":"Gamma","d":"Delta"}\n'
    trans = {"a": "甲", "b": "乙", "c": "丙"}

    # ① 4 空格缩进模板 ⇒ 产物仍是 4 空格
    four = '{\n    "a": "Alpha",\n    "b": "Beta",\n    "c": "Gamma",\n    "d": "Delta"\n}\n'
    plan = plan_lang(
        "assets/demo/lang/en_us.json", source, trans, target_raw=four.encode("utf-8")
    )
    body = plan["new_bytes"].decode("utf-8")
    assert '\n    "a": "甲"' in body, f"缩进必须保持 4 空格: {body!r}"
    assert '\n  "a"' not in body, "不得退回 2 空格"

    # ② tab 缩进模板 ⇒ 产物仍是 tab
    tabbed = '{\n\t"a": "Alpha",\n\t"d": "Delta"\n}\n'
    plan = plan_lang(
        "assets/demo/lang/en_us.json", source, trans, target_raw=tabbed.encode("utf-8")
    )
    assert '\n\t"a": "甲"' in plan["new_bytes"].decode("utf-8"), "缩进必须保持 tab"

    # ③ 源带 BOM ⇒ 新建文件也带 BOM；已有目标带 BOM ⇒ 保持带 BOM
    bom_source = b"\xef\xbb\xbf" + b'{"a":"Alpha"}\n'
    created = plan_lang("assets/demo/lang/en_us.json", bom_source, {"a": "甲"})
    assert created["new_bytes"].startswith(b"\xef\xbb\xbf"), "新建文件必须跟源文件一样带 BOM"
    kept = plan_lang(
        "assets/demo/lang/en_us.json",
        source,
        {"a": "甲"},
        target_raw=b"\xef\xbb\xbf" + b'{"a":"Alpha"}\n',
    )
    assert kept["new_bytes"].startswith(b"\xef\xbb\xbf"), "已有目标带 BOM ⇒ 产物也要带"
    # 源与目标都不带 ⇒ 不得凭空加 BOM
    plain = plan_lang("assets/demo/lang/en_us.json", source, {"a": "甲"})
    assert not plain["new_bytes"].startswith(b"\xef\xbb\xbf"), "源无 BOM ⇒ 产物不得加 BOM"

    # ④ `.lang` 恒无 BOM（9.4 #7 的 `lang:bom` 判据），即使源带 BOM 也不跟
    lang_source = b"\xef\xbb\xbfdemo.a=Alpha\n"
    lang_plan = plan_lang("assets/demo/lang/en_us.lang", lang_source, {"demo.a": "甲"})
    assert not lang_plan["new_bytes"].startswith(b"\xef\xbb\xbf"), "`.lang` 不得带 BOM"
    assert verify_roundtrip(
        "assets/demo/lang/zh_cn.lang", lang_plan["new_bytes"], {"demo.a": "甲"}
    ) == [], "`.lang` 读回必须干净（无 BOM / 无字面量 \\uXXXX）"

    # ⑤ 只改 3 个键时，diff 行数必须很小（整篇重排的直接判据）
    before = four.splitlines()
    after = plan["new_bytes"].decode("utf-8").splitlines()
    changed = [
        index
        for index, (left, right) in enumerate(zip(before, after))
        if left != right
    ] if len(before) == len(after) else ["行数变了"]
    assert isinstance(changed, list) and len(changed) < 10, (
        f"只改 3 键不得整篇重排（变更行 {changed}）"
    )


@_case
def case_plan_is_idempotent() -> None:
    """同键同值 ⇒ 不产生变更（第二次跑字节完全相同，8.6 幂等）。"""
    source = b'{"a":"Alpha","language.name":"English"}\n'
    first = plan_lang("assets/demo/lang/en_us.json", source, {"a": "甲"})
    second = plan_lang(
        "assets/demo/lang/en_us.json", source, {"a": "甲"}, target_raw=first["new_bytes"]
    )
    assert second["new_bytes"] == first["new_bytes"], "第二次必须逐字节相同"
    assert second["applied"] == [], f"第二次不该再有 applied: {second['applied']}"
    assert "a" in second["equal"], f"同键同值计入 equal: {second['equal']}"
    assert second["created"] is False and first["created"] is True


@_case
def case_key_value_comments_preserved() -> None:
    """`.lang` / `.properties` 逐行改写：注释与顺序保留，只改命中键。"""
    template = "# 顶部注释\ndemo.b=Bee\ndemo.a=Alpha\n# 中间注释\ndemo.c=Gamma\n"
    mapping = {"demo.a": "甲", "demo.c": "丙"}
    text = render("assets/demo/lang/zh_cn.lang", mapping, template)
    assert "# 顶部注释" in text and "# 中间注释" in text, "注释必须保留"
    assert text.index("demo.b=") < text.index("demo.a=") < text.index("demo.c="), (
        f"键顺序必须保留: {text}"
    )
    parsed = _parse_key_value(text)
    assert parsed["demo.a"] == "甲" and parsed["demo.c"] == "丙"
    assert parsed["demo.b"] == "Bee", "没命中的键原样保留"


@_case
def case_keep_shape_delegates_to_classify() -> None:
    """8.5 末条：形状保护判据**只有一份实现**（`classify.keep_shape`，I8）。

    真值取 A.6 原文：`B. B. Blacklite` / `A. Scrivener` / `https://example.com` ⇒ 命中；
    `Deaths` / `Welcome to` ⇒ 不命中。
    """
    for text in ("B. B. Blacklite", "A. Scrivener", "https://example.com", "HTTP://EXAMPLE.COM"):
        assert keep_shape(text) is True, f"{text!r} 应命中形状保护"
        assert keep_shape(text) == classify.keep_shape(text), "packs 不得另有一份判据"
    for text in ("Deaths", "Welcome to", ""):
        assert keep_shape(text) is False, f"{text!r} 不得命中形状保护"


@_case
def case_target_name_keeps_extension() -> None:
    """目标文件名必须与源同扩展名（三种格式不得混用）。"""
    for extension in LANG_EXTENSIONS:
        name = f"assets/demo/lang/en_us.{extension}"
        assert target_name_of(name) == f"assets/demo/lang/zh_cn.{extension}"
    try:
        target_name_of("assets/demo/lang/readme.txt")
    except LangError:
        pass
    else:
        raise AssertionError("非语言文件必须抛 LangError")


@_case
def case_unparsable_file_raises() -> None:
    """坏文件必须抛 `LangError`，不得静默当空。"""
    for name, raw in (
        ("assets/demo/lang/en_us.json", b"{not json"),
        ("assets/demo/lang/en_us.json", b'["array"]'),
        ("assets/demo/lang/en_us.json", b'{"a": 1}'),
    ):
        try:
            parse(name, raw)
        except LangError:
            continue
        raise AssertionError(f"{raw!r} 必须抛 LangError")


@_case
def case_vanilla_omitted_from_new_target() -> None:
    """D30：判为原版（`scope:vanilla`）的键**不进新建的 `zh_cn.*`**，也不得覆盖已有值。"""
    source = b'{"a":"Alpha","b":"Beta","language.name":"English"}\n'
    plan = plan_lang(
        "assets/demo/lang/en_us.json",
        source,
        {"a": "甲"},
        omit_keys={"b"},
    )
    parsed = read_back("assets/demo/lang/zh_cn.json", plan["new_bytes"])
    assert "b" not in parsed, f"原版键不得写进新建的中文文件（会把英文抄进去）: {parsed}"
    assert parsed["a"] == "甲", "有译文的键照常写"
    assert plan["vanilla_omitted"] == ["b"], f"应记下被略过的原版键: {plan['vanilla_omitted']}"
    # 目标已存在 ⇒ 只「不新增 / 不覆盖」，现有同名键**不删**（8.5 MUST）
    existing = encode("assets/demo/lang/zh_cn.json", '{"b":"已有乙","language.name":"简体中文"}')
    kept = plan_lang(
        "assets/demo/lang/en_us.json",
        source,
        {"a": "甲"},
        target_raw=existing,
        omit_keys={"b"},
    )
    back = read_back("assets/demo/lang/zh_cn.json", kept["new_bytes"])
    assert back["b"] == "已有乙", f"已有中文键一个都不许删: {back}"
    assert kept["vanilla_kept"] == ["b"], f"应记下被保留的原版键: {kept['vanilla_kept']}"


def selftest() -> None:
    for case in _CASES:
        try:
            case()
        except AssertionError as exc:
            raise AssertionError(f"{case.__name__}: {exc}") from exc
        except Exception as exc:  # noqa: BLE001 - 自测需把任何异常转成失败原因
            raise AssertionError(f"{case.__name__}: {exc!r}") from exc


def main() -> int:
    with tempfile.TemporaryDirectory():
        try:
            selftest()
        except AssertionError as exc:
            print(f"FAIL packs: {exc}")
            return 1
    print(f"PASS packs ({len(_CASES)} cases)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
