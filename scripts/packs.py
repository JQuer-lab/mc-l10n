"""资源包 / 光影包语言文件支线。

本模块是**语言文件读写的唯一实现处**：路径白名单、语言代码别名、三种格式的
编码分派、`FORCED` 三键、以及「只补缺失键 / 不覆盖已有 `zh_cn` / 不删现有键」的合并
规则都在这里，`apply` 只负责调用与落盘。

三条硬规则（全部 MUST）：

* **路径白名单**：`^(?:assets/[^/]+|shaders)/lang([A-Za-z_]+)\\.(json|lang|properties)$`。
  不匹配的一律不当语言文件，避免误收同目录下其它 `.json`。
* **zip 顶层前缀归一化**：`mypack/assets/...` 先剥掉那层唯一前缀再比对白名单，
  不得因前缀导致整包语言文件被静默跳过。
* **按扩展名分派编码**：`.json` = UTF-8（沿用原文件是否转义的风格）、
  `.lang` = **UTF-8 无 BOM 且直接写中文**、`.properties` = **ISO-8859-1 + `\\uXXXX`**。
  三者混成一条会把中文写成字面量 `\\u4F60\\u597D` 或产生乱码。
  `.properties` 的转义是**可逆**的：反斜杠写成 `\\\\`、BMP 外字符写成高/低代理对，
  读回（`_unescape_properties()`）按同一规范合并——只做 `\\uXXXX` 一步会读出一对
  孤立代理，`verify_roundtrip()` 判「读回不一致」。

`FORCED` 三键写死：`language.name` ⇒ `简体中文`、`language.region` ⇒ `中国`、
`language.code` ⇒ `zh_cn`。从 `en_us` 抄会让中文语言菜单显示 `English`。
"""

from __future__ import annotations

import json
import re
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

import classify

#: 语言文件路径白名单：捕获语言代码与扩展名。
LANG_PATH_RE = re.compile(
    r"^(?:assets/[^/]+|shaders)/lang/([A-Za-z_]+)\.(json|lang|properties)$"
)

#: 源语言代码别名；比较时统一转小写。
SOURCE_CODES = frozenset({"en_us", "en_us_legacy"})
#: 目标语言代码。
TARGET_CODE = "zh_cn"

#: `FORCED` 三键：写死，不从 `en_us` 抄。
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

#: 世界内目录包多出的一层容器：`<容器>/<包名>/` 之后才是真正的包内路径。
#: zip 形态的 rel 是 `<归档>::<条目>`，条目名本身不带这层 ⇒ 只对目录形态生效。
_WORLD_PACK_ROOTS = ("datapacks/", "resourcepacks/")


def strip_pack_prefix(name: str) -> str:
    """剥掉「容器 + 包名」两级前缀，得到包内路径（MUST）。

    两种形态都要剥，否则包内文件全部静默跳过：
    * 世界内目录包 `datapacks/<包名>/data/...`、`resourcepacks/<包名>/assets/...`；
    * zip 内条目 `mypack/assets/...`（唯一顶层目录前缀）。

    只在**剥完之后确实是包内路径**（以 `PACK_ROOTS` 之一开头）时才剥：
    `assets/...` / `data/...` / `shaders/...` 本身就在根级，不能把首段当顶层前缀。
    """
    normalized = name.replace("\\", "/").lstrip("/")
    for root in _WORLD_PACK_ROOTS:
        if not normalized.startswith(root):
            continue
        head, separator, tail = normalized[len(root):].partition("/")
        # 不是「包名/包内路径」形态（如 `datapacks/readme.txt`）⇒ 不动
        if separator and head and tail.startswith(PACK_ROOTS):
            return tail
        break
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
    """是否为语言文件路径。"""
    return lang_path_info(name) is not None


def normalize_code(code: str) -> str:
    """语言代码别名归一化：`en_US` / `en_us_legacy` 都认。"""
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
    """形状保护（末条）：人名缩写 / URL 命中即应 `kept`，不得一律翻或一律留。

    **这两条正则只有一份实现，在 `classify.keep_shape`**。这里只做转发，
    因为 `classify` 把 `keep_shape()` 写进了语言文件规则；`packs` 再造一份正则会让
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

    `bom=True`：`.json` 按源 / 目标文件的 BOM 形态补回 `\\ufeff`。**只对 `.json`
    生效** —— `.lang` 的合法形态是「UTF-8 无 BOM」（`lang:bom` 判据会拒收带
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
    """`.properties` 的非 ASCII 必须写成 `\\uXXXX`（Java `Properties` 规范）。

    反斜杠先写成 `\\\\`：它是读回的转义引导符，不转义的话 `C:\\tmp` 里那个 `\\t`
    会被读成制表符。BMP 之外写成代理对（`\\uD83D\\uDE00`），读回时按同一规范合并。
    """
    out: List[str] = []
    for char in text:
        if char == "\\":
            out.append("\\\\")
            continue
        code = ord(char)
        if code < 128:
            out.append(char)
        else:
            if code > 0xFFFF:  # BMP 之外写成代理对
                code -= 0x10000
                high = 0xD800 + (code >> 10)
                low = 0xDC00 + (code & 0x3FF)
                out.append(f"\\u{high:04X}\\u{low:04X}")
            else:
                out.append(f"\\u{code:04X}")
    return "".join(out)


def _hex4(text: str) -> bool:
    """这 4 个字符是否全是十六进制（`\\u` 后面那一段）。"""
    return len(text) == 4 and all(char in "0123456789abcdefABCDEF" for char in text)


def _unescape_properties(text: str) -> str:
    """读回时走完 `_escape_properties()` 的逆过程（单趟左到右）。

    三个都必须做：`\\uXXXX` 换码点、**相邻代理对合并**成一个码点、`\\` + 其它字符
    还原成该字符（含 `\\\\` ⇒ `\\`）。旧实现只有第一步，于是写得出、读不回：
    `😀` 读回来是两个孤立代理，`verify_roundtrip` 判「读回不一致」。
    """
    out: List[str] = []
    index = 0
    size = len(text)
    while index < size:
        char = text[index]
        if char != "\\" or index + 1 >= size:
            out.append(char)
            index += 1
            continue
        following = text[index + 1]
        if following == "u" and index + 6 <= size and _hex4(text[index + 2 : index + 6]):
            code = int(text[index + 2 : index + 6], 16)
            index += 6
            # 只有「高代理 + 紧随的低代理」才是合成的 BMP 外字符；落单的代理
            # 原样留着（js 侧也这么处理），不猜它原本该是什么。
            if 0xD800 <= code <= 0xDBFF and index + 6 <= size:
                if text[index : index + 2] == "\\u" and _hex4(text[index + 2 : index + 6]):
                    low = int(text[index + 2 : index + 6], 16)
                    if 0xDC00 <= low <= 0xDFFF:
                        code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                        index += 6
            out.append(chr(code))
            continue
        out.append(following)
        index += 2
    return "".join(out)


def read_back(name: str, raw: bytes) -> "Dict[str, str]":
    """按该格式的**规定编码**把文件读回成 `key -> value`（判据用）。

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
    """探测 `.json` 模板的**缩进形态**与**结尾是否换行**。

    返回 `(indent, trailing_newline)`：`indent` 是 `json.dumps` 可直接吃的形态 ——
    字符串（`"  "` / `"    "` / `"\\t"`）或 `None`（模板是单行，我们也输出单行）。

    动机：以前固定 `indent=2` + 结尾补换行，于是「4 空格缩进」或「tab 缩进」的原文件
    只改 3 个键也会整篇重排 —— 交付时 diff 上千行，人工没法审（这也是「不虚报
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
      缩进与结尾换行也跟 `template` 走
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
    extra: Optional[Mapping[str, str]] = None,
) -> dict:
    """算出 `zh_cn.*` 的完整新字节与逐键去向（**不落盘**）。

    `translations` 是 `key -> 中文`（来自 `entries.json` 的 `lang_key` 条目）。
    `omit_keys` 是**判为原版（`scope:vanilla`）**因此不该出现在中文文件里的键。
    `extra` 是**模板源没有、同目录其它源语言文件有**的键（`en_us_legacy.*` 之类）：
    只按模板源的键集算，那些键的译文永远写不出来 —— 两个源映射同一个 `zh_cn.*` 时
    必须合并键集。`extra` 的键按字典序排在模板源之后（顺序只影响新建文件）。
    规则：

    * `FORCED` 三键**始终**写死，不看 `translations` 也不看源文件；
    * 目标文件已存在 ⇒ **只往缺失的键上写**，已有非空 `zh_cn` 值一律不覆盖（唯一例外：
      该值与源文逐字相同，说明它只是上次「新建模板」留下的英文副本，必须允许覆盖，
      否则判失败/无译文的键会永远停在英文）；现有键一个都不删；
    * 目标文件不存在 ⇒ 以源文件为模板（保留顺序与注释）新建：有译文用译文，
      没译文保留源值，最后补 `FORCED`；`omit_keys` 的键**不进模板** —— 写进去就是
      英文，会把本条资源包变成「比不写更差」（交付目标：玩家必须看到中文）；
    * 同键同值（目标值已等于要写的中文）⇒ 计入 `equal`，不产生变更（幂等）。
    """
    extension = _extension_of(source_name)
    resolved_target = target_name or target_name_of(source_name)
    omitted = frozenset(str(key) for key in (omit_keys or ()))
    source_map = parse(source_name, source_raw)
    for key, value in sorted(dict(extra or {}).items()):
        source_map.setdefault(key, value)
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
            # 这三键写死，`translations` 说什么都不作数 ⇒ 不进「跳过 / 相等」两栏，
            # 由下面的 FORCED 段统一处置（否则同一键会同时落进 skipped_existing 和 equal）
            continue
        if key in omitted:
            # 判为原版 ⇒ 不写译文、不进新建模板（回落官方中文）。已有目标文件里的
            # 同名键仍**保留不删**（MUST），所以这里只是不新增、不覆盖。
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
            # 已有 zh_cn 非空值 ⇒ 不覆盖（MUST）——**但有一种例外**：该值与源文
            # （`en_us`）逐字相同。那是上一次「新建模板」时留下的英文副本（那次该键还没
            # 译文、或被 validate 拒收），不是真正的 `zh_cn` 译文。挡住它就等于「英文
            # 永远盖不回去」：实测 `resourcepacks/resources.zip` 有 7 键（`Finish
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
    # BOM 形态跟「已有目标文件」走；新建时跟源文件走（见 `encode()` 的说明）。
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
    """读回判据：按该格式的编码读回后，`expected` 里每个键的值必须**逐字符相等**。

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
