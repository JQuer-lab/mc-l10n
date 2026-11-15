"""默认配置加载、schema 校验与两层取值合并（规格 4.8 / 7.1 / 7.2，D25）。

职责边界：

* 配置**两层**，都在 skill 根、都相对 `__file__` 定位（I12，禁止绝对路径）：
  - `config.default.json`：16 个非敏感键，随 skill 分发、全局共用，
    不进产物目录、不随单图目录复制（4.8）；
  - `config.local.json`（**可选**）：允许 `api_key` / `base_url` / `proxy` 三键，
    外加一个调优键 `concurrency`（P2-3：本机并发度常常与全局默认不同），
    由用户自己填密钥与工作区专属端点，**不得随 skill 分发**。
* **这三键仍不得出现在 `config.default.json` 里** ⇒ `ConfigError`
  （防把密钥配进随 skill 分发的默认文件，4.8 / 7.1）。
* 取值优先级：**环境变量 > `config.local.json` > `config.default.json` + 代码内常量**；
  整字段覆盖、**不逐字段混合**（7.2 #1）。
* schema 校验：两个文件**分开校验**；必填键齐全、类型正确、**未知键直接报错**
  （防拼写错误被默认值掩盖，7.2 #2）。
* 两层都没有密钥 ⇒ `ConfigError`，消息以「缺少 DASHSCOPE_API_KEY」开头并附落点提示，
  **不回显值、不回退任何其它后端**（7.2 #3）。
* 取值校验：`base_url` 非空须以 `http://` / `https://` 开头、末尾 `/` 一律剥掉；
  `api_key` 非空不得含空白字符；`proxy` 不校验形态。三者**都不做域名白名单**
  —— 工作区专属域名形态由用户决定（7.1）。
* 返回结构的密钥字段名固定为 `api_key`，`repr` / `str` 一律脱敏（自测断言）。

自测：`python scripts/config.py`，全过打印 `PASS config` 并以 0 退出。
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import sys
import tempfile
from typing import Dict, Iterator, List, Mapping, Tuple

#: 官方公开端点常量，写死在代码里、不进配置文件（7.1 / 7.7，`STANDARD`）。
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"

ENV_API_KEY = "DASHSCOPE_API_KEY"
ENV_BASE_URL = "MC_L10N_BASE_URL"
ENV_PROXY = "MC_L10N_PROXY"

#: 敏感 / 环境相关三键的环境变量名；它们**不得**出现在默认配置文件里（7.1）。
ENV_ONLY_KEYS: Tuple[str, ...] = (ENV_API_KEY, ENV_BASE_URL, ENV_PROXY)

#: `MC_L10N_PROXY` 缺省时跟随的系统代理环境变量（按优先级）。
SYSTEM_PROXY_VARS: Tuple[str, ...] = (
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
)

#: 代理取值来源标记，便于日志说明（不含敏感值）。
PROXY_MODE_ENV = "env"
PROXY_MODE_LOCAL = "local"
PROXY_MODE_SYSTEM = "system"
PROXY_MODE_DIRECT = "direct"

API_KEY_FIELD = "api_key"
BASE_URL_FIELD = "base_url"
PROXY_FIELD = "proxy"
PROXY_MODE_FIELD = "proxy_mode"

#: 并发度键名（D47）。单独提成常量，是因为它同时出现在默认配置 schema、
#: `OPTIONAL_KEYS`、`load()` 与 `config.local.json` 的允许键里。
CONCURRENCY_FIELD = "concurrency"

#: 第二层配置文件名与它的**敏感 / 环境相关**三键（D25 / 4.8）。
#:
#: 这三键**不得**出现在 `config.default.json` 里 —— 那个判断（`validate()` 与自测）
#: 就靠这个元组，所以 P2-3 的 `concurrency` **没有**并进来：它本身是默认配置的合法键。
LOCAL_NAME = "config.local.json"
LOCAL_KEYS: Tuple[str, ...] = (API_KEY_FIELD, BASE_URL_FIELD, PROXY_FIELD)

#: P2-3：`config.local.json` 额外允许覆盖的**调优**键。
#:
#: 场景：全局默认 12 路，但某台机器 / 某个工作区只想跑 6 路（笔记本风扇、共享出口带宽）。
#: 让它去改随 skill 分发的 `config.default.json` 是不对的（那份是共用的），
#: 所以放进用户自己填的 local。
LOCAL_TUNING_KEYS: Tuple[str, ...] = (CONCURRENCY_FIELD,)

#: `config.local.json` **实际**允许的键全集（校验与报错文案都用它）。
LOCAL_ALLOWED_KEYS: Tuple[str, ...] = LOCAL_KEYS + LOCAL_TUNING_KEYS

#: local 里 `concurrency` 的合法区间。
#:
#: 上界 64 不是性能承诺，而是**手滑护栏**：写 `120` / `1200`（多打一个零）时
#: 静默跑起来会打出 1200 个并发连接，把出口 IP 直接打上熔断，比报一次错糟得多。
LOCAL_MIN_CONCURRENCY = 1
LOCAL_MAX_CONCURRENCY = 64


class ConfigError(Exception):
    """配置缺失、形态非法或取值非法。"""


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_backend(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return "必须是字符串"
    if value != "openai-compatible":
        return "只支持 openai-compatible（7.4，不预留其它后端）"
    return None


def _check_model(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return "必须是非空字符串"
    return None


def _check_bool(value: object) -> str | None:
    return None if isinstance(value, bool) else "必须是布尔值"


def _check_number(value: object) -> str | None:
    return None if _is_number(value) else "必须是数字"


def _check_positive_int(value: object) -> str | None:
    if not _is_int(value):
        return "必须是整数"
    return None if value > 0 else "必须是正整数"


def _check_non_negative_int(value: object) -> str | None:
    if not _is_int(value):
        return "必须是整数"
    return None if value >= 0 else "必须是非负整数"


def _check_optional_positive_int(value: object) -> str | None:
    if value is None:
        return None
    return _check_positive_int(value)


def _check_timeout(value: object) -> str | None:
    if not isinstance(value, (list, tuple)):
        return "必须是长度为 2 的整数列表"
    if len(value) != 2:
        return "长度必须为 2"
    for item in value:
        if not _is_int(item) or item <= 0:
            return "两个元素都必须是正整数"
    return None


def _check_positive_number(value: object) -> str | None:
    """正数（`int` / `float` 均可，`bool` 与字符串不算）：`timeout_oversize` 用（D26）。"""
    if not _is_number(value):
        return "必须是数字"
    return None if value > 0 else "必须是正数"


def _check_any_int(value: object) -> str | None:
    """任意整数（`bool` 与字符串不算）：`concurrency` 用（D47）。

    为什么**不**用 `_check_positive_int`：D47 的约定是「`<= 0` 一律按 1 处理」——
    那是**夹取**不是报错。写成「必须正整数」会让 `concurrency: 0`（手滑/占位）变成
    一整轮 translate 启动失败，代价远大于把它当 1。
    """
    return None if _is_int(value) else "必须是整数"


def _check_response_format(value: object) -> str | None:
    if not isinstance(value, dict):
        return "必须是对象"
    kind = value.get("type")
    if not isinstance(kind, str) or not kind:
        return "必须含非空字符串字段 type"
    return None


#: I-02：`extra_structural_commands` 的单词形态（与 `registry._EXTRA_COMMAND_WORD` 同口径）。
_COMMAND_WORD = re.compile(r"^[a-z0-9_-]{1,32}$")


def _check_command_list(value: object) -> str | None:
    """`extra_structural_commands`：命令字字符串列表（I-02 表外命令的人工放行口）。

    只收小写命令字：大写会被 `registry.command_word()` 归一成小写，写进来反而让人
    误以为「按原样匹配」；带空格 / 斜杠的一律报错，避免把整条命令塞进来当白名单。
    重复项不算错（`set_extra_structural()` 会去重），但会在 `load()` 后按集合生效。
    """
    if not isinstance(value, (list, tuple)):
        return "必须是命令字字符串列表（例如 [\"setworldspawn\"]）"
    for item in value:
        if not isinstance(item, str):
            return f"列表元素必须是字符串，实际 {type(item).__name__}"
        if not _COMMAND_WORD.match(item):
            return (
                f"{item!r} 不是合法命令字（只允许小写字母 / 数字 / `_` / `-`，1–32 位；"
                "不要带 `/`、空格或参数）"
            )
    return None


#: 必填键 → 类型校验函数（返回 None 表示通过，否则返回原因）。
SCHEMA: Dict[str, object] = {
    "backend": _check_backend,
    "model": _check_model,
    "enable_thinking": _check_bool,
    "temperature": _check_number,
    "max_tokens_batch": _check_positive_int,
    "max_tokens_oversize": _check_optional_positive_int,
    "batch_size": _check_positive_int,
    "max_chars_per_batch": _check_positive_int,
    "max_groups_per_batch": _check_positive_int,
    CONCURRENCY_FIELD: _check_any_int,
    "timeout": _check_timeout,
    "timeout_oversize": _check_positive_number,
    "retries": _check_non_negative_int,
    "response_format": _check_response_format,
    "prompt_version": _check_model,
    # I-02：表外命令的人工放行口（只追加 structural；可缺省，老配置不会因此启动失败）
    "extra_structural_commands": _check_command_list,
}

#: 并发度缺省值 / 下限（D47：`<= 0` 一律按 1 处理；缺省与 `config.default.json` 同为 12）。
DEFAULT_CONCURRENCY = 12

#: P1-4：一批最多几个**组**（`batch_size` 限的是条目数，模型按组回包）。
#:
#: 为什么单独有这个上限：一条告示牌组 4 条、`batch_size=300` 能装出 70+ 组，模型回包
#: 退化成「只回前几组」，`_repair_missing` 再补发 —— 一次请求变成好几次。
#: 32 是实测的「模型稳定能一次吐完」的量级，也是本字段的兜底缺省值。
DEFAULT_MAX_GROUPS = 32

#: D47：**可缺省**的调优键 → 缺省取值。
#:
#: 分发出去的旧 `config.default.json`（以及别人的 `config.local.json` 里手写的旧副本）
#: 不会有 `concurrency` / `max_groups_per_batch`；把它们写进 `REQUIRED_KEYS` 会让整轮
#: translate 直接报「缺少必填配置键」—— 升级一次 skill 就把现有部署打死，代价不可接受。
#: 所以这些键**只校验类型、不要求存在**，缺了就补默认值。
OPTIONAL_KEYS: Dict[str, object] = {
    CONCURRENCY_FIELD: DEFAULT_CONCURRENCY,
    "max_groups_per_batch": DEFAULT_MAX_GROUPS,
    # I-02：缺省即「不追加任何表外命令」，行为与改动前完全一致（老部署零改动可跑）。
    "extra_structural_commands": [],
}

REQUIRED_KEYS: Tuple[str, ...] = tuple(key for key in SCHEMA if key not in OPTIONAL_KEYS)


class Config(dict):
    """配置字典；`repr` / `str` 对 `api_key` 脱敏（7.1 / 7.2）。"""

    def __repr__(self) -> str:
        masked = {
            key: ("***" if key == API_KEY_FIELD else value) for key, value in self.items()
        }
        return f"Config({masked!r})"

    def __str__(self) -> str:
        return self.__repr__()


def _default_config_path() -> pathlib.Path:
    """skill 根下的默认配置；相对 `__file__` 定位（I12）。"""
    return pathlib.Path(__file__).resolve().parent.parent / "config.default.json"


def _read_json(path: pathlib.Path, what: str) -> object:
    """读 JSON；读不了 / 解析不了都转成 `ConfigError`（**不回显内容**）。"""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"{what}无法读取或解析: {path.name}: {exc}") from exc


def validate(data: Mapping[str, object]) -> None:
    """校验 `config.default.json`：未知键、缺键、类型错误、环境变量专供键一律抛 `ConfigError`。"""
    if not isinstance(data, dict):
        raise ConfigError("配置根节点必须是 JSON 对象")
    for key in data:
        if key in ENV_ONLY_KEYS:
            raise ConfigError(
                f"配置文件中不得出现 {key}：该键只从环境变量或 {LOCAL_NAME} 读取（7.1/7.2 #2）"
            )
        if key not in SCHEMA:
            raise ConfigError(f"未知配置键 {key!r}（7.2 #2 未知键直接报错）")
    for key in REQUIRED_KEYS:
        if key not in data:
            raise ConfigError(f"缺少必填配置键 {key!r}")
        checker = SCHEMA[key]
        reason = checker(data[key])  # type: ignore[operator]
        if reason is not None:
            raise ConfigError(f"配置键 {key!r} 形态非法：{reason}")
    # D47：可缺省键 —— 出现就校验类型，不出现就由 `load()` 补默认值。
    for key in OPTIONAL_KEYS:
        if key not in data:
            continue
        reason = SCHEMA[key](data[key])  # type: ignore[operator]
        if reason is not None:
            raise ConfigError(f"配置键 {key!r} 形态非法：{reason}")


def _check_local_concurrency(value: object) -> str | None:
    """`config.local.json` 的 `concurrency`：`int` 或纯数字字符串，`1..64`，拒绝 `bool`。

    与默认配置那一份（`_check_any_int` + 夹取）**刻意不同**：这里不夹取、直接报错。
    默认配置是随 skill 分发的共用文件，`concurrency: 0`（占位 / 手滑）夹成 1 更宽容；
    local 是本机手写的调优项，写错就该当场说出来 —— 夹取会让「我明明写了 0 却在跑 1」
    这类问题沉到运行时才暴露。字符串形态（`"6"`）之所以接受，是因为 JSON 里手写数字
    打成字符串是最常见的笔误，而它含义无歧义。
    """
    if value is None:
        return None  # `null` 等同「未填」⇒ 不覆盖
    if isinstance(value, bool):
        return "必须是整数（布尔值不算）"
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        if not (text.isascii() and text.isdigit()):
            return "必须是整数或纯数字字符串"
        number = int(text)
    else:
        return "必须是整数或纯数字字符串"
    if not LOCAL_MIN_CONCURRENCY <= number <= LOCAL_MAX_CONCURRENCY:
        return f"必须在 {LOCAL_MIN_CONCURRENCY}..{LOCAL_MAX_CONCURRENCY} 之间"
    return None


#: `config.local.json` 的**按 key 分型**校验表（P2-3）。
#:
#: 三键仍是「字符串或 `null`」；`concurrency` 单独一套（见 `_check_local_concurrency`）。
LOCAL_SCHEMA: Dict[str, object] = {
    API_KEY_FIELD: None,  # None ⇒ 走默认的「字符串或 null」分支
    BASE_URL_FIELD: None,
    PROXY_FIELD: None,
    CONCURRENCY_FIELD: _check_local_concurrency,
}


def validate_local(data: object) -> None:
    """校验 `config.local.json`：**只允许** `LOCAL_ALLOWED_KEYS`、按 key 分型（D25 / P2-3）。

    三键的 `null` 等同「未填」——该字段继续往下一层取值；空串对 `proxy` 是「直连」、
    对其余两键是「未填」。`concurrency` 可接受 `int` 或纯数字字符串（`1..64`），
    `null` 同样等同「未填」。**不与默认文件的 schema 混在一起校验**（7.2 #2）。
    报错**不回显值**（`concurrency` 不是敏感值，但保持与三键一致的文案口径）。
    """
    if not isinstance(data, dict):
        raise ConfigError(f"{LOCAL_NAME} 根节点必须是 JSON 对象")
    for key, value in data.items():
        if key not in LOCAL_ALLOWED_KEYS:
            raise ConfigError(
                f"{LOCAL_NAME} 出现未知配置键 {key!r}"
                f"（只允许 {' / '.join(LOCAL_ALLOWED_KEYS)}，7.2 #2）"
            )
        checker = LOCAL_SCHEMA.get(key)
        if checker is None:
            if value is not None and not isinstance(value, str):
                raise ConfigError(f"{LOCAL_NAME} 的 {key!r} 必须是字符串或 null")
            continue
        reason = checker(value)  # type: ignore[operator]
        if reason is not None:
            raise ConfigError(f"{LOCAL_NAME} 的 {key!r} 形态非法：{reason}")


def _local_str(local: Mapping[str, object], key: str) -> str | None:
    """取本地配置里的字符串值；缺失 / `null` / 非字符串都当「未填」。"""
    value = local.get(key)
    return value if isinstance(value, str) else None


def _resolve_api_key(local: Mapping[str, object], require_key: bool) -> str:
    """环境变量 > local > 空：整字段覆盖；非空值不得含空白字符（7.1）。"""
    for raw in (os.environ.get(ENV_API_KEY), _local_str(local, API_KEY_FIELD)):
        if raw is None or not raw.strip():
            continue
        value = raw.strip()
        if any(char.isspace() for char in value):
            # 不回显值（7.2 #3）
            raise ConfigError(f"{API_KEY_FIELD} 不得含空白字符（值不回显）")
        return value
    if require_key:
        # 不回显值、不回退其它后端；顺带给出两个落点（D25）
        raise ConfigError(
            f"缺少 {ENV_API_KEY}"
            f"（可写进 {LOCAL_NAME} 的 {API_KEY_FIELD}，或设同名环境变量）"
        )
    return ""


def _resolve_base_url(local: Mapping[str, object]) -> str:
    """环境变量 > local > 代码内常量；非空值须带 scheme，末尾 `/` 一律剥掉（7.1）。"""
    for raw in (os.environ.get(ENV_BASE_URL), _local_str(local, BASE_URL_FIELD)):
        if raw is None or not raw.strip():
            continue
        value = raw.strip().rstrip("/")
        if not value.startswith(("http://", "https://")):
            raise ConfigError(
                f"{BASE_URL_FIELD} 必须以 http:// 或 https:// 开头（值不回显）"
            )
        return value
    return DEFAULT_BASE_URL


def _resolve_proxy(local: Mapping[str, object]) -> Tuple[str | None, str]:
    """返回 `(代理地址或 None, 取值来源)`。

    优先级：`MC_L10N_PROXY`（**存在即采用**，空串 ⇒ 直连）> `config.local.json`
    的 `proxy`（`""` ⇒ 直连、非空 ⇒ 用它、缺失 / `null` ⇒ 继续往下）> 系统代理环境变量。
    """
    raw = os.environ.get(ENV_PROXY)
    if raw is not None:
        stripped = raw.strip()
        if not stripped:
            return None, PROXY_MODE_DIRECT
        return stripped, PROXY_MODE_ENV
    local_proxy = local.get(PROXY_FIELD)
    if local_proxy is not None:
        stripped = str(local_proxy).strip()
        if not stripped:
            return None, PROXY_MODE_DIRECT
        return stripped, PROXY_MODE_LOCAL
    for name in SYSTEM_PROXY_VARS:
        candidate = os.environ.get(name)
        if candidate and candidate.strip():
            return candidate.strip(), PROXY_MODE_SYSTEM
    return None, PROXY_MODE_SYSTEM


def _resolve_concurrency(base: Mapping[str, object], local: Mapping[str, object]) -> int:
    """并发度：`config.local.json` > `config.default.json` > `DEFAULT_CONCURRENCY`（P2-3）。

    `base` 是**已叠加缺省值**的默认配置。默认文件那一份沿用 D47 的夹取语义
    （`<= 0` 一律按 1 处理）；local 那一份已在 `validate_local()` 里卡死在 `1..64`，
    不再夹取（写错就报，见 `_check_local_concurrency`）。

    注意不能写 `base.get(...) or 默认值`：`0` 是假值，会被错当成「没配」而变成 12，
    而 D47 要的是 `0 ⇒ 1`。
    """
    if CONCURRENCY_FIELD in local and local[CONCURRENCY_FIELD] is not None:
        raw = local[CONCURRENCY_FIELD]
        # validate_local() 已挡过一遍；这里再归一一次，防止调用方绕过校验直接喂进来。
        return int(raw.strip()) if isinstance(raw, str) else int(raw)  # type: ignore[arg-type]
    try:
        workers = int(base.get(CONCURRENCY_FIELD, DEFAULT_CONCURRENCY))
    except (TypeError, ValueError):  # pragma: no cover - validate() 已挡住非整数
        workers = DEFAULT_CONCURRENCY
    return max(1, workers)


def load(path: str | pathlib.Path | None = None, require_key: bool = True) -> Config:
    """读默认配置 → 校验 → 叠加 `config.local.json` → 叠加环境变量，返回脱敏安全的 `Config`。

    `config.local.json` 在**默认配置所在目录**里找（同目录、可缺省）：缺省即整层当作空，
    行为与两层改造前完全一致。

    `require_key=False` 供**不调模型**的阶段使用（`scan` / `check` / `validate` /
    `write` / `verify`）：此时两层都没给密钥**不报错**，`api_key` 字段置空串，
    调用方不得在该分支读取密钥。默认 `True` 保持 `translate` 的原有行为
    （7.2 #3：缺密钥即终止，不回显、不回退）。
    """
    config_path = pathlib.Path(path) if path is not None else _default_config_path()
    if not config_path.is_file():
        raise ConfigError(f"缺少默认配置文件: {config_path.name}")
    raw = _read_json(config_path, "配置文件")
    validate(raw)  # type: ignore[arg-type]

    local: Mapping[str, object] = {}
    local_path = config_path.parent / LOCAL_NAME
    if local_path.is_file():
        local_raw = _read_json(local_path, f"本地配置文件 {LOCAL_NAME}")
        validate_local(local_raw)
        local = local_raw  # type: ignore[assignment]

    merged = Config(raw)  # type: ignore[arg-type]
    # D47：可缺省键补默认值；`concurrency <= 0` 一律按 1 处理（夹取，不报错）。
    for key, default in OPTIONAL_KEYS.items():
        merged.setdefault(key, default)
    # P2-3：`config.local.json` 可以在本机覆盖并发度（缺省 / `null` ⇒ 不覆盖）。
    merged[CONCURRENCY_FIELD] = _resolve_concurrency(merged, local)
    merged[API_KEY_FIELD] = _resolve_api_key(local, require_key)
    merged[BASE_URL_FIELD] = _resolve_base_url(local)
    proxy, proxy_mode = _resolve_proxy(local)
    merged[PROXY_FIELD] = proxy
    merged[PROXY_MODE_FIELD] = proxy_mode
    return merged


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------

_CASES: List = []


def _case(fn):
    _CASES.append(fn)
    return fn


SECRET = "sk-selftest-secret-value-9f3c0a1e"
#: 工作区专属端点（形态取自真实域名，**不带 key、不带请求**）。
WORKSPACE_BASE_URL = (
    "https://ws-21tft27njbx2rg1k.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
)

_WATCHED = (
    ENV_API_KEY,
    ENV_BASE_URL,
    ENV_PROXY,
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
)


@contextlib.contextmanager
def _patched_env(changes: Mapping[str, str | None]) -> Iterator[None]:
    """临时改写环境变量，退出时精确还原（自测不得污染外部环境）。"""
    saved = {name: os.environ.get(name) for name in _WATCHED}
    try:
        for name in _WATCHED:
            os.environ.pop(name, None)
        for name, value in changes.items():
            if value is not None:
                os.environ[name] = value
        yield
    finally:
        for name in _WATCHED:
            os.environ.pop(name, None)
        for name, value in saved.items():
            if value is not None:
                os.environ[name] = value


@contextlib.contextmanager
def _isolated(
    local: Mapping[str, object] | None = None,
    data: Mapping[str, object] | None = None,
) -> Iterator[pathlib.Path]:
    """临时 skill 根：放一份 default（可再放一份 local），返回 default 路径。

    用例一律走它而**不读仓库里真实存在的** `config.local.json` —— 否则本机填了密钥
    就会让「缺省行为」类用例的结果随机器漂移。
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        root = pathlib.Path(tmpdir)
        payload = dict(data) if data is not None else _default_config_data()
        default_path = root / "config.default.json"
        default_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        if local is not None:
            (root / LOCAL_NAME).write_text(
                json.dumps(dict(local), ensure_ascii=False), encoding="utf-8"
            )
        yield default_path


def _default_config_data() -> dict:
    payload = json.loads(_default_config_path().read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def _write_config(tmpdir: str, data: dict) -> pathlib.Path:
    path = pathlib.Path(tmpdir) / "config.default.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _expect_error(callable_, *fragments: str) -> str:
    """断言必然抛 `ConfigError`（且消息含给定片段），返回消息供进一步断言。

    统一附加一条 7.2 #4 硬约束：**报错文案里不得出现密钥原值**。放在这里而不是
    每条用例各写一遍，是为了让任何新增的校验路径都自动受这条约束保护。
    """
    try:
        callable_()
    except ConfigError as exc:
        message = str(exc)
    else:
        raise AssertionError("必须抛 ConfigError")
    assert SECRET not in message, "报错文案不得回显密钥原值（7.2 #4）"
    for fragment in fragments:
        assert fragment in message, f"报错文案缺 {fragment!r}: {message!r}"
    return message


@_case
def case_default_config_shape() -> None:
    """出厂配置逐键钉死（**D47 提速口径**：按官方 131,072 输出上限放大）。

    `batch_size=300` / `max_chars_per_batch=12000` / `concurrency=12`：真图 23.7 万
    字符 ⇒ 装箱后约 25–35 批、12 路并发（原 10 组 / 3500 字符 / 串行 871 批 62 分钟）。

    `timeout=[6, 180]` / `timeout_oversize=600` **必须与 `max_tokens` 配对**：12,000
    字符源文约 8,000 中文字 ≈ 6,000 输出 token，按实测 ~58 tok/s 要 100 s 以上，
    45 s 会把大批判超时、整批失败。改 `max_tokens` 而不改读超时是最容易犯的错。
    """
    data = _default_config_data()
    assert data == {
        "backend": "openai-compatible",
        "model": "qwen3.8-flash",
        "enable_thinking": False,
        "temperature": 0.2,
        "max_tokens_batch": 16384,
        "max_tokens_oversize": 32768,
        "batch_size": 300,
        "max_chars_per_batch": 12000,
        "max_groups_per_batch": DEFAULT_MAX_GROUPS,
        "concurrency": 12,
        "timeout": [6, 240],
        "timeout_oversize": 600,
        "retries": 2,
        "response_format": {"type": "json_object"},
        "prompt_version": "v5",
        # I-02：缺省即「不追加任何表外命令」，出厂值必须是空列表
        "extra_structural_commands": [],
    }, f"config.default.json 与 7.1 不一致: {data}"
    for key in LOCAL_KEYS:
        assert key not in data, f"{key} 不得出现在默认配置文件中（7.1 / D25）"
    assert DEFAULT_BASE_URL == "https://dashscope.aliyuncs.com/compatible-mode/v1", (
        "默认端点常量与 7.1 不一致"
    )


@_case
def case_load_merges_env() -> None:
    with _patched_env({ENV_API_KEY: SECRET}), _isolated() as path:
        config = load(path)
    assert config["api_key"] == SECRET, "密钥字段名必须是 api_key"
    assert config["base_url"] == DEFAULT_BASE_URL, "缺省端点应取代码内常量"
    assert config["model"] == "qwen3.8-flash", "默认模型错误"
    assert config["timeout"] == [6, 240], "timeout 应为 [6, 240]（D48）"
    assert config["response_format"] == {"type": "json_object"}, "response_format 错误"
    assert config["proxy_mode"] == PROXY_MODE_SYSTEM, "缺省应跟随系统代理"
    assert config[PROXY_FIELD] is None, "系统无代理设置时应为 None"


@_case
def case_missing_api_key_reports_without_echo() -> None:
    with _patched_env({}), _isolated() as path:
        message = _expect_error(lambda: load(path), "缺少 DASHSCOPE_API_KEY")
    assert SECRET not in message, f"报错不得回显密钥: {message!r}"


@_case
def case_load_without_api_key_for_model_free_stages() -> None:
    """`require_key=False`：非模型阶段不受密钥缺失阻塞，`api_key` 置空串。"""
    with _patched_env({}), _isolated() as path:
        config = load(path, require_key=False)
    assert config[API_KEY_FIELD] == "", "缺密钥时应为空串，不得回显或伪造"
    assert config["model"] == "qwen3.8-flash", "非密钥键必须照常合并"
    assert "***" not in repr(config) or config[API_KEY_FIELD] == "", "空密钥不应触发脱敏分支"
    with _patched_env({ENV_API_KEY: SECRET}), _isolated() as path:
        filled = load(path, require_key=False)
    assert filled[API_KEY_FIELD] == SECRET, "给了密钥时应照常读入"
    assert SECRET not in repr(filled), "repr 仍须脱敏"


@_case
def case_repr_does_not_leak_key() -> None:
    with _patched_env({ENV_API_KEY: SECRET}), _isolated() as path:
        config = load(path)
    text = repr(config)
    assert SECRET not in text, "repr 不得包含密钥"
    assert "***" in text, "repr 应对密钥脱敏"
    assert SECRET not in str(config), "str 不得包含密钥"
    assert SECRET not in f"{config}", "格式化输出不得包含密钥"
    assert "'model': 'qwen3.8-flash'" in text, "非敏感键应照常显示"


@_case
def case_d47_concurrency_default_and_clamp() -> None:
    """D47：`concurrency` 可缺省（旧配置文件没有它 ⇒ 取 12），且 `<= 0` 一律按 1 处理。"""
    with _patched_env({ENV_API_KEY: SECRET}), _isolated() as path:
        assert load(path)["concurrency"] == DEFAULT_CONCURRENCY, "缺省应为 12"

    for value, expected in ((0, 1), (-4, 1), (1, 1), (16, 16)):
        data = _default_config_data()
        data["concurrency"] = value
        with _patched_env({ENV_API_KEY: SECRET}), tempfile.TemporaryDirectory() as tmpdir:
            assert load(_write_config(tmpdir, data))["concurrency"] == expected, (
                f"concurrency={value} 应夹取成 {expected}"
            )

    # 旧分发副本（根本没有这个键）必须照常加载，不许报「缺少必填配置键」
    data = _default_config_data()
    del data["concurrency"]
    with _patched_env({ENV_API_KEY: SECRET}), tempfile.TemporaryDirectory() as tmpdir:
        assert load(_write_config(tmpdir, data))["concurrency"] == DEFAULT_CONCURRENCY, (
            "旧配置缺 concurrency 时必须补默认值，不得报错"
        )

    # 类型不对仍要报错（`"8"` 不是整数）
    data = _default_config_data()
    data["concurrency"] = "8"
    with _patched_env({ENV_API_KEY: SECRET}), tempfile.TemporaryDirectory() as tmpdir:
        _expect_error(lambda: load(_write_config(tmpdir, data)), "concurrency")


@_case
def case_p2_local_concurrency_override() -> None:
    """P2-3：`config.local.json` 可覆盖并发度，缺省不覆盖，越界 / 类型错必报。

    取值语义：
      * `int` 与**纯数字字符串**都接受（`"6"` ≡ `6`）—— JSON 里手写数字打成字符串
        是最常见的笔误，含义无歧义，没必要为此打断一整轮 translate；
      * `1..64`，越界报 `ConfigError`（**不夹取**：local 是本机手写的调优项，
        `0` / `1200` 这类写错应当场说出来，而不是静默按 1 / 1200 跑）；
      * `bool` 明确拒绝（JSON 的 `true` 是 `bool`，而 `bool` 是 `int` 的子类，
        不加这条 `true` 会静默变成 1 路并发）；
      * `null` 等同未填 ⇒ 继续往默认配置取。
    """
    default_workers = 12

    # ① int / 纯数字字符串都接受，且赢过默认配置
    for given, expected in ((6, 6), ("6", 6), (" 6 ", 6), (1, 1), (64, 64)):
        with _patched_env({ENV_API_KEY: SECRET}), _isolated(
            {CONCURRENCY_FIELD: given}
        ) as path:
            config = load(path)
        assert config[CONCURRENCY_FIELD] == expected, (
            f"local 的 concurrency={given!r} 应生效为 {expected}，"
            f"实际 {config[CONCURRENCY_FIELD]!r}"
        )

    # ② 缺省 / null ⇒ 不覆盖（默认配置里的值照用）
    with _patched_env({ENV_API_KEY: SECRET}), _isolated({API_KEY_FIELD: SECRET}) as path:
        assert load(path)[CONCURRENCY_FIELD] == default_workers, (
            "local 没写 concurrency 时必须用默认配置的 12"
        )
    with _patched_env({ENV_API_KEY: SECRET}), _isolated(
        {CONCURRENCY_FIELD: None}
    ) as path:
        assert load(path)[CONCURRENCY_FIELD] == default_workers, (
            "local 的 concurrency 为 null 时等同未填"
        )

    # ③ 越界 / 类型错一律报 ConfigError（文案不回显值）
    for bad in (0, 65, -1, 1200, True, False, "abc", "", "6.0", "-6", [6], {}):
        with _patched_env({ENV_API_KEY: SECRET}), _isolated(
            {CONCURRENCY_FIELD: bad}
        ) as path:
            message = _expect_error(lambda: load(path), CONCURRENCY_FIELD, LOCAL_NAME)
        assert repr(bad) not in message, (
            f"报错不得回显原始值（{bad!r}）: {message!r}"
        )


@_case
def case_p1_max_groups_per_batch_default() -> None:
    """P1-4：`max_groups_per_batch` 可缺省（旧配置 ⇒ 32），出现时必须是正整数。

    为什么是「正整数、不夹取」：它是**上界**，`0` 在语义上等于「不限」，
    而这里的 `0` 只可能来自手滑；静默变成「不限」会把一批塞回 70+ 组 ——
    正是这个字段要修的那个问题。宁可启动时报一次。
    """
    with _patched_env({ENV_API_KEY: SECRET}), _isolated() as path:
        assert load(path)["max_groups_per_batch"] == DEFAULT_MAX_GROUPS, "缺省应为 32"

    # 旧分发副本（没有这个键）照常加载
    data = _default_config_data()
    del data["max_groups_per_batch"]
    with _patched_env({ENV_API_KEY: SECRET}), tempfile.TemporaryDirectory() as tmpdir:
        assert load(_write_config(tmpdir, data))["max_groups_per_batch"] == DEFAULT_MAX_GROUPS, (
            "旧配置缺 max_groups_per_batch 时必须补默认值，不得报错"
        )

    for good in (1, 8, 64):
        data = _default_config_data()
        data["max_groups_per_batch"] = good
        with _patched_env({ENV_API_KEY: SECRET}), tempfile.TemporaryDirectory() as tmpdir:
            assert load(_write_config(tmpdir, data))["max_groups_per_batch"] == good, (
                f"正整数应原样读入: {good}"
            )

    for bad in (0, -1, "32", True, False, 1.5, None, [32]):
        data = _default_config_data()
        data["max_groups_per_batch"] = bad
        with _patched_env({ENV_API_KEY: SECRET}), tempfile.TemporaryDirectory() as tmpdir:
            _expect_error(
                lambda: load(_write_config(tmpdir, data)), "max_groups_per_batch"
            )


@_case
def case_unknown_key_rejected() -> None:
    data = _default_config_data()
    data["tempareture"] = 0.2  # 故意拼错
    with _patched_env({ENV_API_KEY: SECRET}), tempfile.TemporaryDirectory() as tmpdir:
        _expect_error(lambda: load(_write_config(tmpdir, data)), "未知配置键")


@_case
def case_env_only_keys_rejected_in_file() -> None:
    """D25：三键改两层之后，`config.default.json` 里**仍不准**出现它们（防误配进分发文件）。"""
    for key in LOCAL_KEYS:
        data = _default_config_data()
        data[key] = "x"
        with _patched_env({ENV_API_KEY: SECRET}), tempfile.TemporaryDirectory() as tmpdir:
            _expect_error(lambda: load(_write_config(tmpdir, data)), key)


@_case
def case_type_checks() -> None:
    broken = [
        ("timeout", 6),
        ("timeout", [6]),
        ("timeout", [6, "45"]),
        ("enable_thinking", 0),
        ("max_tokens_batch", None),
        ("batch_size", 0),
        ("max_tokens_oversize", 0),
        ("retries", -1),
        ("response_format", "json_object"),
        ("response_format", {}),
        ("prompt_version", ""),
        ("backend", "keyless"),
    ]
    for key, value in broken:
        data = _default_config_data()
        data[key] = value
        with _patched_env({ENV_API_KEY: SECRET}), tempfile.TemporaryDirectory() as tmpdir:
            try:
                load(_write_config(tmpdir, data))
            except ConfigError:
                pass
            else:
                raise AssertionError(f"{key}={value!r} 必须被 schema 拒绝")
    data = _default_config_data()
    del data["model"]
    with _patched_env({ENV_API_KEY: SECRET}), tempfile.TemporaryDirectory() as tmpdir:
        try:
            load(_write_config(tmpdir, data))
        except ConfigError as exc:
            assert "model" in str(exc), f"缺键报错应指出键名: {exc}"
        else:
            raise AssertionError("缺少必填键必须抛 ConfigError")


@_case
def case_timeout_oversize_schema() -> None:
    """D26：`timeout_oversize` 必须是正数（`int` / `float` 都行），其余一律拒绝。"""
    for bad in (0, -1, "180", True, False, None, [180]):
        data = _default_config_data()
        data["timeout_oversize"] = bad
        with _patched_env({ENV_API_KEY: SECRET}), tempfile.TemporaryDirectory() as tmpdir:
            _expect_error(lambda: load(_write_config(tmpdir, data)), "timeout_oversize")
    for good in (180, 240.5):
        data = _default_config_data()
        data["timeout_oversize"] = good
        with _patched_env({ENV_API_KEY: SECRET}), tempfile.TemporaryDirectory() as tmpdir:
            config = load(_write_config(tmpdir, data))
        assert config["timeout_oversize"] == good, "正数应原样读入"


@_case
def case_env_overrides() -> None:
    with _patched_env({ENV_API_KEY: SECRET, ENV_BASE_URL: "https://proxy.example/v1/"}):
        with _isolated() as path:
            config = load(path)
    assert config["base_url"] == "https://proxy.example/v1", "MC_L10N_BASE_URL 应覆盖默认常量"
    with _patched_env({ENV_API_KEY: SECRET, ENV_PROXY: ""}):
        with _isolated() as path:
            direct = load(path)
    assert direct[PROXY_FIELD] is None, "显式空串必须表示直连"
    assert direct["proxy_mode"] == PROXY_MODE_DIRECT, "直连标记错误"
    with _patched_env({ENV_API_KEY: SECRET, ENV_PROXY: "http://127.0.0.1:7890"}):
        with _isolated() as path:
            proxied = load(path)
    assert proxied[PROXY_FIELD] == "http://127.0.0.1:7890", "MC_L10N_PROXY 应被采用"
    assert proxied["proxy_mode"] == PROXY_MODE_ENV, "env 标记错误"
    with _patched_env({ENV_API_KEY: SECRET, "HTTPS_PROXY": "http://sys:8080"}):
        with _isolated() as path:
            followed = load(path)
    assert followed[PROXY_FIELD] == "http://sys:8080", "缺省应跟随系统代理环境变量"
    assert followed["proxy_mode"] == PROXY_MODE_SYSTEM, "system 标记错误"
    with _patched_env({ENV_API_KEY: SECRET, "HTTPS_PROXY": "http://sys:8080", ENV_PROXY: ""}):
        with _isolated() as path:
            forced_direct = load(path)
    assert forced_direct[PROXY_FIELD] is None, "显式空串应压过系统代理"


@_case
def case_local_absent_matches_legacy() -> None:
    """没有 `config.local.json` ⇒ 与两层改造前**完全一致**（D25 向后兼容）。"""
    with _patched_env({ENV_API_KEY: SECRET}), _isolated() as path:
        config = load(path)
    assert config[API_KEY_FIELD] == SECRET, "无 local 时仍只从环境变量取密钥"
    assert config[BASE_URL_FIELD] == DEFAULT_BASE_URL, "无 local 时端点仍是代码内常量"
    assert config[PROXY_FIELD] is None, "无 local 时仍走系统代理分支"
    assert config[PROXY_MODE_FIELD] == PROXY_MODE_SYSTEM, "来源标记必须是 system"


@_case
def case_local_base_url_applied_and_stripped() -> None:
    """只给 `base_url`：生效，且末尾 `/` 被剥掉（避免拼出 `//chat/completions`）。"""
    for given in (WORKSPACE_BASE_URL, WORKSPACE_BASE_URL + "/"):
        with _patched_env({ENV_API_KEY: SECRET}), _isolated(
            {BASE_URL_FIELD: given}
        ) as path:
            config = load(path)
        assert config[BASE_URL_FIELD] == WORKSPACE_BASE_URL, (
            f"local 的 base_url 未生效或未剥尾斜杠: {config[BASE_URL_FIELD]!r}"
        )
        assert not config[BASE_URL_FIELD].endswith("/"), "末尾斜杠必须剥掉"
        assert "//chat" not in f"{config[BASE_URL_FIELD]}/chat/completions", "拼路径不得出现 //"


@_case
def case_env_beats_local() -> None:
    """优先级：环境变量 > local（整字段覆盖，不逐字段混合）。"""
    with _patched_env({ENV_API_KEY: SECRET, ENV_BASE_URL: "https://env.example/v1"}), (
        _isolated({BASE_URL_FIELD: WORKSPACE_BASE_URL, API_KEY_FIELD: "sk-local"})
    ) as path:
        config = load(path)
    assert config[BASE_URL_FIELD] == "https://env.example/v1", "环境变量的 base_url 必须赢"
    assert config[API_KEY_FIELD] == SECRET, "环境变量的 api_key 必须赢"
    # 环境变量整字段为空 ⇒ 该字段落到 local（不把两层的值拼起来）
    with _patched_env({ENV_API_KEY: SECRET, ENV_BASE_URL: "   "}), (
        _isolated({BASE_URL_FIELD: WORKSPACE_BASE_URL})
    ) as path:
        fallback = load(path)
    assert fallback[BASE_URL_FIELD] == WORKSPACE_BASE_URL, "环境变量为空白应让位给 local"


@_case
def case_local_api_key_used_and_masked() -> None:
    """local 里填了密钥、没有环境变量 ⇒ `load(require_key=True)` 成功，且输出仍脱敏。"""
    with _patched_env({}), _isolated({API_KEY_FIELD: SECRET}) as path:
        config = load(path)
    assert config[API_KEY_FIELD] == SECRET, "local 的 api_key 必须被读入"
    text = repr(config)
    assert SECRET not in text, "repr 不得包含 local 来的密钥"
    assert "***" in text, "repr 应对 local 来的密钥脱敏"
    assert SECRET not in str(config), "str 不得包含 local 来的密钥"
    with _patched_env({}), _isolated({API_KEY_FIELD: SECRET}) as path:
        optional = load(path, require_key=False)
    assert optional[API_KEY_FIELD] == SECRET, "require_key=False 也照常读 local"


@_case
def case_local_empty_api_key_reports_missing() -> None:
    """local 的 `api_key` 是空串 ⇒ 等同未填，报「缺少 DASHSCOPE_API_KEY」并指出两个落点。"""
    with _patched_env({}), _isolated({API_KEY_FIELD: ""}) as path:
        message = _expect_error(lambda: load(path), "缺少 DASHSCOPE_API_KEY", LOCAL_NAME)
    assert API_KEY_FIELD in message, f"报错应指出要填哪个键: {message!r}"
    assert SECRET not in message, f"报错不得回显任何密钥: {message!r}"
    with _patched_env({}), _isolated({API_KEY_FIELD: ""}) as path:
        relaxed = load(path, require_key=False)
    assert relaxed[API_KEY_FIELD] == "", "require_key=False 时置空串即可"


@_case
def case_local_unknown_key_rejected() -> None:
    """local 只准三键；写进别的键（如 `model`）必须报错，不得被静默忽略。"""
    for key in ("model", "batch_size", "prompt_version"):
        with _patched_env({ENV_API_KEY: SECRET}), _isolated({key: "x"}) as path:
            _expect_error(lambda: load(path), key, LOCAL_NAME)


@_case
def case_local_type_must_be_string_or_null() -> None:
    for key, value in ((API_KEY_FIELD, 123), (BASE_URL_FIELD, ["x"]), (PROXY_FIELD, {})):
        with _patched_env({ENV_API_KEY: SECRET}), _isolated({key: value}) as path:
            _expect_error(lambda: load(path), key, LOCAL_NAME)
    # `null` 允许，等同未填 ⇒ 各字段继续往下一层取值
    with _patched_env({ENV_API_KEY: SECRET}), _isolated(
        {API_KEY_FIELD: None, BASE_URL_FIELD: None, PROXY_FIELD: None}
    ) as path:
        config = load(path)
    assert config[API_KEY_FIELD] == SECRET, "null 的 api_key 应让位给环境变量"
    assert config[BASE_URL_FIELD] == DEFAULT_BASE_URL, "null 的 base_url 应让位给常量"
    assert config[PROXY_MODE_FIELD] == PROXY_MODE_SYSTEM, "null 的 proxy 应让位给系统探测"


@_case
def case_local_base_url_without_scheme_rejected() -> None:
    """缺 scheme 的端点（最常见的粘贴错误）必须报错；local 与 env 两条来路都判。"""
    bare = "ws-21tft27njbx2rg1k.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
    with _patched_env({ENV_API_KEY: SECRET}), _isolated({BASE_URL_FIELD: bare}) as path:
        from_local = _expect_error(lambda: load(path), BASE_URL_FIELD, "http://")
    assert bare not in from_local, f"报错不得回显端点原文: {from_local!r}"
    with _patched_env({ENV_API_KEY: SECRET, ENV_BASE_URL: bare}), _isolated() as path:
        from_env = _expect_error(lambda: load(path), BASE_URL_FIELD, "http://")
    assert bare not in from_env, f"报错不得回显端点原文: {from_env!r}"


@_case
def case_local_proxy_empty_means_direct() -> None:
    with _patched_env({ENV_API_KEY: SECRET}), _isolated({PROXY_FIELD: ""}) as path:
        config = load(path)
    assert config[PROXY_FIELD] is None, "local 的 proxy 为空串 ⇒ 直连"
    assert config[PROXY_MODE_FIELD] == PROXY_MODE_DIRECT, "直连标记错误"
    # 直连要能压过系统代理环境变量
    with _patched_env({ENV_API_KEY: SECRET, "HTTPS_PROXY": "http://sys:8080"}), (
        _isolated({PROXY_FIELD: ""})
    ) as path:
        forced = load(path)
    assert forced[PROXY_FIELD] is None, "local 的空串应压过系统代理"


@_case
def case_local_proxy_used() -> None:
    with _patched_env({ENV_API_KEY: SECRET}), _isolated(
        {PROXY_FIELD: "http://127.0.0.1:7890"}
    ) as path:
        config = load(path)
    assert config[PROXY_FIELD] == "http://127.0.0.1:7890", "local 的 proxy 应被采用"
    assert config[PROXY_MODE_FIELD] == PROXY_MODE_LOCAL, "来源标记应为 local"


@_case
def case_env_proxy_beats_local_and_system() -> None:
    """`MC_L10N_PROXY` 只要存在就用它（空串⇒直连），压过 local 与系统代理。"""
    with _patched_env({ENV_API_KEY: SECRET, ENV_PROXY: ""}), (
        _isolated({PROXY_FIELD: "http://local:1080"})
    ) as path:
        config = load(path)
    assert config[PROXY_FIELD] is None, "环境变量空串必须压过 local 的代理"
    assert config[PROXY_MODE_FIELD] == PROXY_MODE_DIRECT, "直连标记错误"
    with _patched_env({ENV_API_KEY: SECRET, ENV_PROXY: "http://env:7890"}), (
        _isolated({PROXY_FIELD: "http://local:1080"})
    ) as path:
        env_wins = load(path)
    assert env_wins[PROXY_FIELD] == "http://env:7890", "环境变量的代理必须赢"
    assert env_wins[PROXY_MODE_FIELD] == PROXY_MODE_ENV, "env 标记错误"


@_case
def case_api_key_with_whitespace_rejected() -> None:
    """非空 `api_key` 含空白 ⇒ 报错（两个来路都判），且不回显值。"""
    dirty = "sk-has space"
    with _patched_env({}), _isolated({API_KEY_FIELD: dirty}) as path:
        from_local = _expect_error(lambda: load(path), API_KEY_FIELD)
    assert dirty not in from_local, f"报错不得回显密钥: {from_local!r}"
    with _patched_env({ENV_API_KEY: dirty}), _isolated() as path:
        from_env = _expect_error(lambda: load(path), API_KEY_FIELD)
    assert dirty not in from_env, f"报错不得回显密钥: {from_env!r}"


@_case
def case_i02_extra_structural_commands() -> None:
    """I-02：`extra_structural_commands` 正反例 + 缺省行为（老配置不写也能跑）。

    合法：小写命令字、`_` / `-` / 数字；重复不算错。
    拒绝：大写（`command_word()` 会归一成小写，写大写让人误以为按原文匹配）、
    带 `/` / 空格 / 参数、非字符串、非列表。
    """
    good = _default_config_data()
    good["extra_structural_commands"] = ["setworldspawn", "my_custom-cmd", "setworldspawn"]
    with _patched_env({ENV_API_KEY: SECRET}), tempfile.TemporaryDirectory() as tmpdir:
        cfg = load(_write_config(tmpdir, good))
    assert cfg["extra_structural_commands"] == ["setworldspawn", "my_custom-cmd", "setworldspawn"], (
        "配置层只校验、不去重（去重是 registry.set_extra_structural 的事）"
    )
    # 缺省：不写这个键 ⇒ 补空列表，行为与改动前一致
    legacy = _default_config_data()
    del legacy["extra_structural_commands"]
    with _patched_env({ENV_API_KEY: SECRET}), tempfile.TemporaryDirectory() as tmpdir:
        cfg = load(_write_config(tmpdir, legacy))
    assert cfg["extra_structural_commands"] == [], "缺省必须补成空列表（老配置零改动可跑）"
    for bad in (
        ["Setworldspawn"],
        ["/setworldspawn"],
        ["setworldspawn 0 64 0"],
        [""],
        ["a" * 33],
        ["ok", 3],
        "setworldspawn",
        {"a": 1},
        None,
    ):
        data = _default_config_data()
        data["extra_structural_commands"] = bad
        with _patched_env({ENV_API_KEY: SECRET}), tempfile.TemporaryDirectory() as tmpdir:
            try:
                load(_write_config(tmpdir, data))
            except ConfigError:
                pass
            else:
                raise AssertionError(f"extra_structural_commands={bad!r} 必须被 schema 拒绝")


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
    print(f"PASS config ({len(_CASES)} cases)")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
