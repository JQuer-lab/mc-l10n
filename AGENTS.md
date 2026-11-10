# AGENTS.md — mc-l10n 开发者导航

> 给「要改进这个 skill」的 agent 看。使用者说明是 `SKILL.md`；本文只回答三件事：改哪、别碰哪、怎么验。
> 时间基准 2026-11-10，具体代码版本以 `git log -1` 为准。

## 一句话

把 Minecraft Java 存档 / 数据包 / 资源包 / 光影包里**玩家可见英文**就地改成简体中文，直接改原文件、不做备份。唯一入口 `scripts/cli.py`，七个命令 = 六个阶段 + `run` 编排器，阶段间靠 `--work` 产物目录里的结构化文件交接。

三条铁律：

- `scan`…`verify` 之中，**只有 `write`（`apply.py`）会改源文件**；此前五阶段只读，`translate` 只回填 `entries.json`。
- 产物不进 skill 目录，全在 `--work`（默认 `./.mc-l10n/<图名>_<hash>/`）；`entries.json` 是唯一真相源，单独复制它即可重放。
- 顺序不可换：`scan → check → translate → validate → write → verify`。

## 命令 → 模块

| 命令 | 实现 | 主要产物 |
| --- | --- | --- |
| `scan` | `scan.py` → `sources.py` / `detect.py` / `classify.py` / `fingerprint.py` | `entries.json`、`manifest.json`、`fingerprint.json`、专名候选 |
| `check` | `check.py`（8 道闸门，第 4 道反向调 `apply.plan_file`） | 冻结 `gate` 与三哈希 |
| `translate` | `translate.py`（组批 / HTTP / 同轮去重 / 缓存） | 回填 `translation`、`cache.sqlite` |
| `validate` | `validate.py` + `glossary.py` + `layout.py` | `accepted` / `rejected`、`rejects.json` |
| `write` | `apply.py` + `cmdkit.py` / `packs.py` / `nbt.py` / `region.py` | 改写源文件、`status=written` |
| `verify` | `report.py` | `report.md` 与各类清单 |
| `run` | `cli.py::_run_pipeline` | 串六阶段，`--only` 重放跳过 `scan` |

## 按任务找文件（先查这张表）

| 要改什么 | 主文件 | 配套 |
| --- | --- | --- |
| 新增/修正文本载体识别（NBT、组件、书页） | `detect.py` | `registry.py`、`prefilter.py`、`sources.py` |
| 「该不该翻」判据、跳过规则 | `classify.py` | `registry.py`、`overrides.tsv` |
| 翻译请求、提示词、批次、并发、补发、缓存 | `translate.py` | `config.default.json` |
| 校验规则 V1–V4、拒收 | `validate.py` | `glossary.py`、`layout.py` |
| 显示像素 / 折行 / 成书拆页 | `layout.py` | `book.py` |
| 写回事务、原子替换、zip 重建 | `apply.py` | `nbt.py`、`region.py` |
| 命令字面量扫描、整行重建、语法体检 | `cmdkit.py` | `apply.py` |
| 语言文件 `zh_cn` 合并规则 | `packs.py` | `snapshot.py`、`data/snap/` |
| 覆盖闸门、存档指纹 | `check.py` | `fingerprint.py` |
| 验收报告、达标口径 | `report.py` | `stats.py` |
| 条目 schema / uid / 状态机 / 缓存键 | `entries.py` | 全项目 |
| 配置加载、版本判定、计数 | `config.py` / `snapshot.py` / `stats.py` | `config.default.json` |
| 命令面与编排 | `cli.py` | 六个阶段模块 |

## 单一真源（不要另写第二份）

`classify.dispatchable()`（该不该派给模型）· `entries.py`（schema / `uid` / `stable_key` / `cache_key` / 状态机）· `registry.py`（键名路由，哈希进闸门）· `layout.LIMITS`（全部显示数值）· `sources.py`（唯一路径迭代器）· `cmdkit.py`（命令纯函数）· `nbt.py` / `region.py`（二进制读写）· `packs.py`（语言文件编解码）。

## 改代码前必须知道的约束

1. `translate:"X"` 是翻译键、不是字面量，**绝不 patch**（`cmdkit.NEVER_COLLECT_KEYS`）；中文落同目录 `zh_cn.*`，书页 `translate` 页零字节改动（`book.py`）。
2. `parts` 恒为 `[原文]`（长度 1），`translation` 恒为长度 1 数组；`uid` 含容器下标，物品换格会换 uid、译文需重放。
3. 去重只在 `translate` 发送前发生，`scan` 不去重；`group_cache_key` 是**整组按 slot 排序的原文序列**哈希，不含 uid / 位置 / slot 数值，别名按位置 zip 回填。
4. 命令串写回禁用字符偏移 splice：整行重建 + H1 行级语法体检，不过就整行退回英文。
5. `check` 第 4 道只读调 `apply.plan_file`：已 `written` 的条目用**真实译文**重建、`lang_key` 仍用 `original`，保证 write 后往返恒等（P0-3）。
6. 文本载体读侧剥 UTF-8 BOM、写侧按源还原（`apply.decode_text` / `encode_text`）。
7. `zh_cn.*` 只补缺失键、不覆盖已有非空值；唯一例外是「现值 == `en_us` 源值」（上次模板残留）。
8. 成书 112px 折行 / 每页 14 行、不自动折行；`text` 页拆溢出页，`translate` 页靠语言文件。`run --only` 只重放白名单状态，且进流水线前先重置落盘。

## 验证与提交

- 测试**不在本目录**，在工作区 `mc-l10n-tests/`；整套跑 `cd mc-l10n-tests && python run_all.py`（runner 自行传 `MC_L10N_TESTS`）。单模块 `selftest()` 需先 `export MC_L10N_TESTS=<测试目录>`；生产路径永不调用它。
- 改动 `classify.py` / `entries.py` / `apply.py` / `check.py` 后，除整套测试外还要拿真图产物复验 `check` 与 `write --dry-run`。
- `config.local.json` 含真实密钥且已被 `.gitignore` 排除：不要读、不要提交；密钥不许写进 `config.default.json`。
- 提交由用户决定，agent 不要自行 `git commit`。本机未配置 `user.name/email`，提交时用 `git -c user.name='mc-l10n' -c user.email='mc-l10n@local'` 单次覆盖。
- `data/snap/*.json.gz` 是官方词库快照，别手改；行为有变化时同步更新 `SKILL.md`。
