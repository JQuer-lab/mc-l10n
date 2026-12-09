"""默认配置加载、schema 校验与两层取值合并。

职责边界：

* 配置**两层**，都在 skill 根、都相对 `__file__` 定位（禁止绝对路径）：
  - `config.default.json`：非敏感键的默认值，随 skill 分发、全局共用，
    不进产物目录、不随单图目录复制；
  - `config.local.json`（**可选**）：允许 `api_key` / `base_url` / `proxy` 三键，
    外加两个调优键：`concurrency`（本机并发度）、`agent_plan`（派工批数 / 每批体量 /
    吞吐与预算，子键见 `agentplan.DEFAULTS`；可只写要改的那几个），
    由用户自己填密钥与工作区专属端点，**不得随 skill 分发**。
* **这三键仍不得出现在 `config.default.json` 里** ⇒ `ConfigError`
  （防把密钥配进随 skill 分发的默认文件）。
* 取值优先级：**环境变量 > `config.local.json` > `config.default.json` + 代码内常量**；
  整字段覆盖、**不逐字段混合**。
* schema 校验：两个文件**分开校验**；必填键齐全、类型正确、**未知键直接报错**
  （防拼写错误被默认值掩盖）。
* 两层都没有密钥 ⇒ `ConfigError`，消息以「缺少 DASHSCOPE_API_KEY」开头并附落点提示，
  **不回显值、不回退任何其它后端**。
* 取值校验：`base_url` 非空须以 `http://` / `https://` 开头、末尾 `/` 一律剥掉；
  `api_key` 非空不得含空白字符；`proxy` 不校验形态。三者**都不做域名白名单**
  —— 工作区专属域名形态由用户决定。
* 返回结构的密钥字段名固定为 `api_key`，`repr` / `str` 一律脱敏（自测断言）。
"""

from __future__ import annotations

import copy
import json
import os
import pathlib
import re
import sys
from typing import Dict, Mapping, Tuple

import agentplan

#: 官方公开端点常量，写死在代码里、不进配置文件（`STANDARD`）。
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"

ENV_API_KEY = "DASHSCOPE_API_KEY"
ENV_BASE_URL = "MC_L10N_BASE_URL"
ENV_PROXY = "MC_L10N_PROXY"

#: 敏感 / 环境相关三键的环境变量名；它们**不得**出现在默认配置文件里。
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

#: 并发度键名。单独提成常量，是因为它同时出现在默认配置 schema、
#: `OPTIONAL_KEYS`、`load()` 与 `config.local.json` 的允许键里。
CONCURRENCY_FIELD = "concurrency"

#: agent 派工计划的调优键（批数 / 每批体量 / 吞吐 / 预算）。
#:
#: 单独成**一个对象**而不是十四个平铺键：这些数是同一个模型的一组参数，改批数时
#: 常常要连 `max_batches_cap` 一起改；平铺会把 `config.default.json` 撑成两屏。
#: 子键与缺省值只有一份权威表 —— `agentplan.DEFAULTS`，这里不重复抄数字。
AGENT_PLAN_FIELD = "agent_plan"

#: 第二层配置文件名与它的**敏感 / 环境相关**三键。
#:
#: 这三键**不得**出现在 `config.default.json` 里 —— 那个判断（`validate()` 与自测）
#: 就靠这个元组，所以 `config.local.json` 的 `concurrency` **没有**并进来：它本身是默认配置的合法键。
LOCAL_NAME = "config.local.json"
LOCAL_KEYS: Tuple[str, ...] = (API_KEY_FIELD, BASE_URL_FIELD, PROXY_FIELD)

#: `config.local.json` 额外允许覆盖的**调优**键。
#:
#: 场景：全局默认 12 路，但某台机器 / 某个工作区只想跑 6 路（笔记本风扇、共享出口带宽）。
#: 让它去改随 skill 分发的 `config.default.json` 是不对的（那份是共用的），
#: 所以放进用户自己填的 local。
LOCAL_TUNING_KEYS: Tuple[str, ...] = (CONCURRENCY_FIELD, AGENT_PLAN_FIELD)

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
        return "只支持 openai-compatible（不预留其它后端）"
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
    """正数（`int` / `float` 均可，`bool` 与字符串不算）：`timeout_oversize` 用。"""
    if not _is_number(value):
        return "必须是数字"
    return None if value > 0 else "必须是正数"


def _check_any_int(value: object) -> str | None:
    """任意整数（`bool` 与字符串不算）：`concurrency` 用。

    为什么**不**用 `_check_positive_int`：的约定是「`<= 0` 一律按 1 处理」——
    那是**夹取**不是报错。写成「必须正整数」会让 `concurrency: 0`（手滑/占位）变成
    一整轮 translate 启动失败，代价远大于把它当 1。
    """
    return None if _is_int(value) else "必须是整数"


def _check_agent_plan(value: object) -> str | None:
    """`agent_plan`：只允许 `agentplan.DEFAULTS` 里的子键，且必须是正数。

    允许**只写一部分**（本机只想改批数就只写 `max_batches`），缺的由
    `agentplan.settings()` 补 —— 这与「两层配置各写一半」的用法一致。
    批数类子键必须是整数（` 批` 没有意义）；不允许未知子键（拼错了会被缺省值
    静默盖掉，用户以为改了其实没改）。
    """
    if not isinstance(value, Mapping):
        return "必须是对象（例如 {\"max_batches\": 6}）"
    for key, item in value.items():
        if key not in agentplan.DEFAULTS:
            return f"未知子键 {key!r}（只允许 {' / '.join(agentplan.DEFAULTS)}）"
        if not _is_number(item):
            return f"子键 {key!r} 必须是数字"
        if item <= 0:
            return f"子键 {key!r} 必须是正数"
        if key in agentplan.INT_KEYS and not _is_int(item):
            return f"子键 {key!r} 必须是整数"
    return None


def _check_response_format(value: object) -> str | None:
    if not isinstance(value, dict):
        return "必须是对象"
    kind = value.get("type")
    if not isinstance(kind, str) or not kind:
        return "必须含非空字符串字段 type"
    return None


#: `extra_structural_commands` 的单词形态（与 `registry._EXTRA_COMMAND_WORD` 同口径）。
_COMMAND_WORD = re.compile(r"^[a-z0-9_-]{1,32}$")


def _check_command_list(value: object) -> str | None:
    """`extra_structural_commands`：命令字字符串列表（表外命令的人工放行口）。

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
    # agent 派工计划（批数 / 每批体量 / 吞吐 / 预算）；可缺省，缺省即 `agentplan.DEFAULTS`。
    AGENT_PLAN_FIELD: _check_agent_plan,
    # 表外命令的人工放行口（只追加 structural；可缺省，老配置不会因此启动失败）
    "extra_structural_commands": _check_command_list,
}

#: 并发度缺省值 / 下限（`<= 0` 一律按 1 处理；缺省与 `config.default.json` 同为 12）。
DEFAULT_CONCURRENCY = 12

#: 一批最多几个**组**（`batch_size` 限的是条目数，模型按组回包）。
#:
#: 为什么单独有这个上限：一条告示牌组 4 条、`batch_size=300` 能装出 70+ 组，模型回包
#: 退化成「只回前几组」，`_repair_missing` 再补发 —— 一次请求变成好几次。
#: 32 是实测的「模型稳定能一次吐完」的量级，也是本字段的兜底缺省值。
DEFAULT_MAX_GROUPS = 32

#: **可缺省**的调优键 → 缺省取值。
#:
#: 分发出去的旧 `config.default.json`（以及别人的 `config.local.json` 里手写的旧副本）
#: 不会有 `concurrency` / `max_groups_per_batch`；把它们写进 `REQUIRED_KEYS` 会让整轮
#: translate 直接报「缺少必填配置键」—— 升级一次 skill 就把现有部署打死，代价不可接受。
#: 所以这些键**只校验类型、不要求存在**，缺了就补默认值。
OPTIONAL_KEYS: Dict[str, object] = {
    CONCURRENCY_FIELD: DEFAULT_CONCURRENCY,
    "max_groups_per_batch": DEFAULT_MAX_GROUPS,
    # 缺省即 `agentplan.DEFAULTS`（批数首选 4 / 上限 6）。**深拷贝**：字典值若共用同一份，
    # 谁改了 `merged["agent_plan"]` 就改掉了模块级缺省，后续所有轮次跟着漂。
    AGENT_PLAN_FIELD: dict(agentplan.DEFAULTS),
    # 缺省即「不追加任何表外命令」，行为与不设这个键时完全一致（老部署零改动可跑）。
    "extra_structural_commands": [],
}

REQUIRED_KEYS: Tuple[str, ...] = tuple(key for key in SCHEMA if key not in OPTIONAL_KEYS)


class Config(dict):
    """配置字典；`repr` / `str` 对 `api_key` 脱敏。"""

    def __repr__(self) -> str:
        masked = {
            key: ("***" if key == API_KEY_FIELD else value) for key, value in self.items()
        }
        return f"Config({masked!r})"

    def __str__(self) -> str:
        return self.__repr__()


def _default_config_path() -> pathlib.Path:
    """skill 根下的默认配置；相对 `__file__` 定位。"""
    return pathlib.Path(__file__).resolve().parent.parent / "config.default.json"


def _quote_argument(text: str) -> str:
    """需要引号就加双引号：空串、含空白、含反斜杠（bash 与 cmd 都认这一种）。

    反斜杠那条是为 bash 留的：`E:\\saves\\world` 不加引号会被当成转义序列吃掉，
    粘过去就变成一个不存在的路径。
    """
    if not text or any(char.isspace() or char == "\\" for char in text):
        return f'"{text}"'
    return text


def self_command(*args: object) -> str:
    """拼一条**任意 CWD 都能粘**的自身调用命令：`<python> "<skill 根>/scripts/cli.py" <参数…>`。

    只此一种形态：skill 里没有装成可执行文件的 `mc-l10n`，`python cli.py` 又只在
    `scripts/` 里成立 —— 文档与报错照抄这两种旧写法都会当场失败。解释器与脚本都走
    绝对路径并按需加引号（`sys.executable` 自己也可能带空格）。
    """
    parts = [sys.executable, str(pathlib.Path(__file__).resolve().parent / "cli.py")]
    parts.extend(str(arg) for arg in args)
    return " ".join(_quote_argument(part) for part in parts)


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
                f"配置文件中不得出现 {key}：该键只从环境变量或 {LOCAL_NAME} 读取"
            )
        if key not in SCHEMA:
            raise ConfigError(f"未知配置键 {key!r}（未知键直接报错）")
    for key in REQUIRED_KEYS:
        if key not in data:
            raise ConfigError(f"缺少必填配置键 {key!r}")
        checker = SCHEMA[key]
        reason = checker(data[key])  # type: ignore[operator]
        if reason is not None:
            raise ConfigError(f"配置键 {key!r} 形态非法：{reason}")
    # 可缺省键 —— 出现就校验类型，不出现就由 `load()` 补默认值。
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


#: `config.local.json` 的**按 key 分型**校验表。
#:
#: 三键仍是「字符串或 `null`」；`concurrency` 单独一套（见 `_check_local_concurrency`）。
LOCAL_SCHEMA: Dict[str, object] = {
    API_KEY_FIELD: None,  # None ⇒ 走默认的「字符串或 null」分支
    BASE_URL_FIELD: None,
    PROXY_FIELD: None,
    CONCURRENCY_FIELD: _check_local_concurrency,
    # 本机只改批数（例如验收时想让某张图多切两批）就写
    # `{"agent_plan": {"max_batches": 6}}`，未写的子键沿用默认配置。
    AGENT_PLAN_FIELD: _check_agent_plan,
}


def validate_local(data: object) -> None:
    """校验 `config.local.json`：**只允许** `LOCAL_ALLOWED_KEYS`、按 key 分型。

    三键的 `null` 等同「未填」——该字段继续往下一层取值；空串对 `proxy` 是「直连」、
    对其余两键是「未填」。`concurrency` 可接受 `int` 或纯数字字符串（`1..64`），
    `null` 同样等同「未填」。**不与默认文件的 schema 混在一起校验**。
    报错**不回显值**（`concurrency` 不是敏感值，但保持与三键一致的文案口径）。
    """
    if not isinstance(data, dict):
        raise ConfigError(f"{LOCAL_NAME} 根节点必须是 JSON 对象")
    for key, value in data.items():
        if key not in LOCAL_ALLOWED_KEYS:
            raise ConfigError(
                f"{LOCAL_NAME} 出现未知配置键 {key!r}"
                f"（只允许 {' / '.join(LOCAL_ALLOWED_KEYS)}）"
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
    """环境变量 > local > 空：整字段覆盖；非空值不得含空白字符。"""
    for raw in (os.environ.get(ENV_API_KEY), _local_str(local, API_KEY_FIELD)):
        if raw is None or not raw.strip():
            continue
        value = raw.strip()
        if any(char.isspace() for char in value):
            # 不回显值
            raise ConfigError(f"{API_KEY_FIELD} 不得含空白字符（值不回显）")
        return value
    if require_key:
        # 不回显值、不回退其它后端；顺带给出两个落点
        raise ConfigError(
            f"缺少 {ENV_API_KEY}"
            f"（可写进 {LOCAL_NAME} 的 {API_KEY_FIELD}，或设同名环境变量）"
        )
    return ""


def _resolve_base_url(local: Mapping[str, object]) -> str:
    """环境变量 > local > 代码内常量；非空值须带 scheme，末尾 `/` 一律剥掉。"""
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
    """并发度：`config.local.json` > `config.default.json` > `DEFAULT_CONCURRENCY`。

    `base` 是**已叠加缺省值**的默认配置。默认文件那一份沿用既有的夹取语义
    （`<= 0` 一律按 1 处理）；local 那一份已在 `validate_local()` 里卡死在 `1..64`，
    不再夹取（写错就报，见 `_check_local_concurrency`）。

    注意不能写 `base.get(...) or 默认值`：`0` 是假值，会被错当成「没配」而变成 12，
    而并发度要的是 `0 ⇒ 1`。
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


def _merge_agent_plan(
    base: object, local: Mapping[str, object]
) -> Dict[str, float]:
    """派工计划调优值：`DEFAULTS` → 默认配置 → `config.local.json`（逐子键覆盖）。

    与三键的「整字段覆盖」不同，这里是**逐子键**合并 —— 本机常常只想改一个批数，
    让用户把十四个数重抄一遍既啰嗦又容易抄错。返回完整字典（不缺键）。
    """
    merged: Dict[str, float] = dict(agentplan.DEFAULTS)
    for layer in (base, local.get(AGENT_PLAN_FIELD)):
        if not isinstance(layer, Mapping):
            continue
        for key, value in layer.items():
            if key in merged and isinstance(value, (int, float)) and not isinstance(value, bool):
                merged[key] = value
    return merged


def load(path: str | pathlib.Path | None = None, require_key: bool = True) -> Config:
    """读默认配置 → 校验 → 叠加 `config.local.json` → 叠加环境变量，返回脱敏安全的 `Config`。

    `config.local.json` 在**默认配置所在目录**里找（同目录、可缺省）：缺省即整层当作空，
    行为与两层改造前完全一致。

    `require_key=False` 供**不调模型**的阶段使用（`scan` / `check` / `validate` /
    `write` / `verify`）：此时两层都没给密钥**不报错**，`api_key` 字段置空串，
    调用方不得在该分支读取密钥。默认 `True` 保持 `translate` 的原有行为
    （缺密钥即终止，不回显、不回退）。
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
    # 可缺省键补默认值；`concurrency <= 0` 一律按 1 处理（夹取，不报错）。
    for key, default in OPTIONAL_KEYS.items():
        if key not in merged:
            # 字典缺省值**深拷贝**：`OPTIONAL_KEYS` 是模块级单例，共用一份就等于
            # 「谁改了这一轮的配置，后面所有轮次跟着漂」。
            merged[key] = copy.deepcopy(default) if isinstance(default, dict) else default
    # `config.local.json` 可以在本机覆盖并发度（缺省 / `null` ⇒ 不覆盖）。
    merged[CONCURRENCY_FIELD] = _resolve_concurrency(merged, local)
    # 派工计划的子键逐项覆盖（部分写就只覆盖写到的那些），未写的沿用默认。
    merged[AGENT_PLAN_FIELD] = _merge_agent_plan(merged.get(AGENT_PLAN_FIELD), local)
    merged[API_KEY_FIELD] = _resolve_api_key(local, require_key)
    merged[BASE_URL_FIELD] = _resolve_base_url(local)
    proxy, proxy_mode = _resolve_proxy(local)
    merged[PROXY_FIELD] = proxy
    merged[PROXY_MODE_FIELD] = proxy_mode
    return merged
