---
name: mc-l10n
description: 把 Minecraft Java 版的存档、数据包、资源包、光影包里的玩家可见英文就地替换为简体中文。当用户要求汉化一张存档或一个包（告示牌、成书、命令文本、物品名、语言文件），或要求先只读盘点有哪些英文待翻、导出待翻清单时使用；工具直接改写原文件，不生成补丁包或备份。
---

# mc-l10n

把 Minecraft Java 版世界里**玩家看得见的英文**换成中文，改动落在原文件上。
全流程为六阶段流水线，阶段之间以产物目录中的结构化文件交接，
中途任一步判据不过即停止并给出下一步该执行的固定命令。

## 现在就开工

**你是执行者，不是顾问。** 这份技能被挂上，说明用户已经点名要「把英文换成中文」这件事被执行，
不是要一份方案、一份评估或一份待批计划。拿到输入的当下按下面这张表决定第一个动作，不要先征求许可：

| 输入 | 第一个动作 |
| --- | --- |
| 只给了路径（说「汉化」「翻译」「改成中文」，或什么也没多说） | 直接起跑 `scan`，一路跑到 `write` 交回成品 |
| 路径 + 明说要「只读盘点」「先看看有哪些要翻」「导出待翻清单」 | 只跑 `scan`，交清单后停 |
| 没给路径，或给的路径不存在、不唯一 | 只问路径一次，问清就起跑 |

这一段必须留在正文前部：加载后进入视线的是正文，命令表与 `references/` 是「查」不是「读」，
开工与否的判断不能等到查的时候才出现。

## 什么时候适用

先判定用户给的那一个路径属于哪一类（由目录结构自动判定，不需要用户声明）：

| 判定          | 依据                                                    |
| ----------- | ----------------------------------------------------- |
| `world`     | 含 `level.dat`；其内部自带的数据包与资源包一并纳入扫描                  |
| `datapack`  | 含 `pack.mcmeta` 与 `data/`                             |
| `resourcepack` | 含 `pack.mcmeta` 与 `assets/`                        |
| `shaderpack` | 含 `shaders/`                                          |

覆盖的文本形态：区块内方块实体与物品的自定义名称（含 `lore` 多段）、告示牌正反面四行、
成书页面、命令与 `.mcfunction` 中的文本组件与 SNBT（含 `$` 宏行按内层命令解析）、
记分板 / Boss 栏 / 地图的名称、`level.dat` 的世界名与 Boss 栏名称
（`LevelName`、`Data.CustomBossEvents.*.Name`）、资源包与光影包的 `en_us` 语言文件。

**只翻玩家看得见的显示名**：命令动词 / 子命令 / 选择器 / 坐标 / ID / NBT 键 /
组件字段名 / `LastOutput` / 计分板内部名一律不翻 —— 翻到标识符即命令失效、地图逻辑崩。
聊天栏历史、`options.txt`、`en_us.*` 与世界设置里的其余字段不在范围内。

人名、称谓、方括号 UI 文案（`[CLICK HERE]`）要译；同一人物 / 术语全图只能有一种译法；
复合词按整体译（`SHOOTING` + `RANGE` ⇒「射击范围」），不逐槽切碎。

## 动手前必读（硬规范）

**未读对应文件就执行该动作，视为违规操作，不得以「文件太长」为由跳过。**
本页只讲「先做什么、按什么顺序」，细则在下面这张表指向的文件里。

| 要执行的动作 | 执行前必须先读 |
| --- | --- |
| 任何 `translate`（含 agent 派工、`--backend api`、中途重导、补翻）、后端选择、批次问询 | `references/agent-backend.md` |
| 某个开关 / 位置参数拿不准（`--work` / `--mcver` / `--allow-pending` / `--only` / `--retry-*` / `--export-unsupported`） | `references/commands.md` |
| 成书相关的翻译、校验、写回、验收（页形态、拆页、悬停提示） | `references/book.md` |
| 写 `overrides.tsv` / 裁决 `lists/keep-candidates.tsv` / 声明 `structural.tsv` / 读报告口径 / 人工收尾 | `references/keep-decisions.md` |
| 判「这个文件能不能删 / 能不能手改」、写 `lists/audit_allow.txt` | `references/artifacts.md` |
| 配密钥、改并发 / 批大小 / 超时 / 模型 / 派工批数 | `references/config.md` |
| 被判据拦住要弄清机制，或要指导用户亲手改产物 | `references/troubleshooting.md` |
| 任何非零退出、`rejects.json` 非空、验收不达标、要查「已知限制」 | `references/limits.md` |

## 六阶段与交接产物

`scan → check → translate → validate → write → verify`。阶段之间以 `<work>/<图名>_<hash>/`
里的结构化文件交接，**任一步判据不过就停**；停的时候只看那一阶段自己印的「下一步该跑什么」，
不要凭印象往下走。

| 阶段 | 读什么 | 产出 / 交接物 | 停下时先看 |
| --- | --- | --- | --- |
| `scan` | 存档 / 包本身（只读） | `entries.json` + `containers.json`（一对，缺一不可）、`manifest.json`、census、`glossary.candidates.tsv`、`lists/keep-candidates.tsv`、`fingerprint.json` | 候选表；`lists/decisions.tsv` 里的 `unsupported` |
| `check` | `entries.json` + 人写的 `glossary.tsv` / `overrides.tsv` / `structural.tsv` | 闸门结论写进 `manifest.gate_stamp`，不产生新条目 | 第 1 / 2 / 4 / 6 / 8 道各自的清单 |
| `translate` | `entries.json` 里待译的组 | agent：`lists/agent-plan.json` + `lists/agent-dispatch/batch-<n>.md`；api：直接回填译文 | `agent-plan.json` 的 `dispatch[]` / `inflight[]` |
| `validate` | `entries.json` + 术语表哈希 | 逐条校验结论、`rejects.json`、`lists/idle-pending.tsv`、`lists/status.tsv` | `rejects.json` 与 `lists/decisions.tsv` 的 `建议` 列 |
| `write` | `entries.json` 里已到终态的条目 | **直接改写原文件**（唯一改盘的阶段）、`manifest.write` | 「仍有 N 条未到终态」、文件被占用 / 磁盘错 |
| `verify` | 原文件 + `entries.json` | `report.md`、`lists/*.txt`、`lists/residual-audit.txt` | 报告「达标」段与残留审计 A / B 桶 |

- **阶段边界就是崩溃恢复边界**：不要为了省一次读盘把多个阶段塞进一个进程，也不要手工删中间产物
  「跑一遍干净的」—— 重跑只会往前重算，不会更干净。
- **重扫不丢已翻内容**：`scan` 按 `source_file + stable_key` 搬运旧译文。旧表读不出（上一版结构 /
  上一次保存写到一半）时它先试 `.bak` 恢复上一代，仍不行就**停下不覆盖**（退出码 2，给一条可粘贴的
  `--discard-old` 命令）；丢弃只能显式做。但**写回之后**源里已是中文，
  重扫会把译文当新基线 ⇒ 验收不达标先看报告定位，别急着 `scan`。
- **Agent 不读写 `entries.json`**：要翻什么由 `translate` 导出，要查进度看阶段摘要、`lists/status.tsv`、
  `lists/agent-plan.json` 或 `rejects.json`（小文件）。进度一律由主 Agent 在回复里报。

## 八个命令（速查）

命令面固定为八个（六个阶段 + `run` + `dedup`），没有别的命令名、也没有隐藏开关。
**开关全表、位置参数、两段执行者分工见 `references/commands.md`。**

| 命令 | 作用 |
| --- | --- |
| `scan <路径>` | 只读盘点：建条目表 / manifest / census / 候选表 / 存档指纹（`--discard-old` 丢弃上一轮条目表） |
| `check` | 翻译前覆盖闸门：先查存档指纹，再到缺口、自检、重建往返、术语冻结、保留项裁决 |
| `translate` | 默认 `--backend agent`：导出派工单（不联网、不要密钥）；`--backend api` 联网批量回填 |
| `validate` | 逐条校验译文（分段完整、占位符残留、显示宽度、术语与数字） |
| `write` | 事务写回，动第一个文件前复查存档指纹；有未到终态条目时**默认拒绝**写回 |
| `verify` | 验收并导出报告与清单 |
| `run <路径>` | 批量入口（需 API key）：串六阶段，任一阶段不过即停。**无密钥时走分步路线**，不要用它 |
| `dedup [<图名_hash>]` | 维护命令：给旧产物重打去重标记（只写 `dedup_*` 三个字段） |

- **默认走分步路线**：`scan` → `check` → `translate`（默认 `--backend agent`，只导出派工单）→
  `validate` → `write` → `verify`。这条路线不联网、不要密钥，用户给出一张图 / 一个包时照它跑，
  不要逐阶段问「要不要继续」。
- `run <路径>` 是**联网批处理入口**，只在已配 `api_key` 且要一次跑到底时用：它没有子代理可派，
  agent 模式下导出派工单后原地不动、六阶段必然断在 `translate`，所以未配密钥时它在 `scan` 之前就拒绝。
- **三处必须停下来等人拍板**：① 按 `glossary.candidates.tsv` 定术语（写 `glossary.tsv`）；
  ② 写 `overrides.tsv` / `structural.tsv` 裁决「该不该翻」；③ 按 `lists/keep-candidates.tsv` 人工裁决保留项。
  其余情形不必逐阶段确认，按顺序跑完即可。
- **已经手工跑过 `scan` / `check` 时不要套 `run`** —— 它从 `scan` 重来，会盖掉手工确认过的中间产物；
  此时从 `translate` 接着往下跑。
- `check` / `translate` / `validate` / `write` / `verify` 可带一个可选位置参数 `<图名_hash>`：
  产物根下有多个图目录时必须显式给，或用 `--work` 指向单图目录；两者都不给时工具报错并列出候选，
  不会替你任选一个。报错里印出的那行命令可以直接粘（图名是位置参数，不是 `--map`）。

## 不可违反的硬规则

1. **改原文件，不生成副本**：只有 `write` 动原文件，之前所有阶段只读；不生成补丁包、不做备份
   （要留底自己复制到别处）。
2. **`translate:"X"` 绝不 patch**：语言键的可见文本由语言文件决定，改组件里的键值等于改坏指向。
   译文写进同目录的 `zh_cn.*`，`en_us.*` 一个字节都不动。同目录若有多个源语言文件
   （`en_us.*` 与 `en_us_legacy.*`），它们**合并进同一个** `zh_cn.*` —— 不是各写一份。
3. **已有中文不覆盖**：资源包只补缺失的 `zh_cn` 键，不覆盖已有非空值。唯一例外是该值与 `en_us`
   逐字相同 —— 那只是上次「新建模板」留下的英文副本。
4. **标识符一律不翻**：命令动词 / 子命令 / 选择器 / 坐标 / ID / NBT 键 / 组件字段名 /
   `LastOutput` / 计分板内部名。翻到标识符即命令失效、地图逻辑崩。
5. **Agent 不碰条目表与派生件**：`entries.json` 只由工具读写；`glossary.tsv` / `overrides.tsv` /
   `structural.tsv` / `lists/keep-candidates.tsv` / `lists/audit_allow.txt` /
   `lists/agent-translations.jsonl` 是人写的输入；其余派生件不要手改，下一阶段会整份重写。

## 运行期边界

这一节回答「什么前提下跑得动、跑不动时先做什么」，避免在错误前提下反复重试。

- **一个输入一次**：`scan <路径>` 只吃一个 world / 包目录，或单个 zip / `.mcpack`。多张图要分别跑，
  各占一个 `<图名>_<hash>/` 目录（同一产物根下多图共存是支持的，命令要给 `<图名_hash>`）。
- **跑得动的前提**：源目录可读写（`write` 是唯一改盘阶段）、Python 3.10+、`scripts/` 与 `data/snap/`
  完整。agent 路线不联网、不要密钥；api 路线要 `<skill 根>/config.local.json` 里的 `api_key`。
- **api 路线首跑只算账**：第一次 `translate --backend api` 只给出组数、条数、体量估算与两条下一步命令，
  **一个请求都不发**、退出码 2；确认成本后再跑一次才真发。大图不要跳过这一步。
- **改不到的东西**（都不算失败，交付时如实说明）：光影包选项说明（由源码注释生成）、
  已判 `unsupported` 的结构（补载体或解析器后重扫才有出口）、游戏运行期生成 / 动态拼出的文本。
- **卡住时的顺序**：① 照做该阶段自己印的「下一步」命令；② 按上面「动手前必读」的表读对应
  `references/`；③ 仍不通就停下，把现象报给人（哪一阶段、哪条命令、报错原文）。
  **不要**放宽判据、不要手改派生产物、也不要为了「跑一遍干净的」删中间产物重来。
- **耗时与成本集中处**：`translate`（逐组调用）与 `verify`（全量重读源文件）；具体数字看报告
  「阶段耗时」段。四槽全空的告示牌面不产生调用，也不阻断写回。

## 配置

`--backend api` 需要密钥：写 `<skill 根>/config.local.json`（只允许 `api_key` / `base_url` /
`proxy` / 可选 `concurrency` / 可选 `agent_plan`），缺 key 明确报错并终止，该文件不随 skill 分发。
**默认的 agent 路线不校验密钥、不联网**，没有密钥也能全程跑完。
逐键说明、环境变量优先级、`concurrency` / `max_groups_per_batch` / `agent_plan` 的取舍见
`references/config.md`。
其余参数（模型 / 批次大小 / 超时 / 重试次数 / 提示词版本 / 派工批数）一律改
`<skill 根>/config.default.json`，**不要改代码**。

## 退出码

`0` 成功；`1` 阶段判据不通过（缺口、拒收、验收不达标）；`2` 用法 / 配置错误（含缺密钥、
未知配置键、多图未指定、`write` 因「仍有未到终态条目」拒绝写回）。`3` 未使用 ——
八个命令均已实现，不会出现。

`run` 只有六阶段全部通过才返回 0；带 `--only` 的重放按「本次重放集合」判定，
其它组仍存在的待处理项会单列成清单，不影响本次重放的判定结果。

**写回不需要为了空槽加开关**：四槽全空的告示牌面停在 `todo / face:empty-slot` 是正常的
（它们没有原文、也可能是同面长译文的续行槽位），`write` 会把它们单列成「N 条空槽无文本、
不阻断」，照常写回。

## 参考文件（按需读，都在 skill 根的 `references/` 下）

| 文件 | 什么时候读 |
| --- | --- |
| `references/commands.md` | 开关 / 位置参数 / 两段执行者分工拿不准 |
| `references/book.md` | 成书：页形态判定、拆页、悬停提示、验收口径 |
| `references/keep-decisions.md` | 收尾：`overrides.tsv` 写法、保留项裁决、`structural.tsv`、报告口径与残留审计五桶 |
| `references/agent-backend.md` | 走 agent 后端：两个后端细则、批次计划、字段全表、摘要口径 |
| `references/artifacts.md` | 目录树、逐文件语义、「能不能删 / 能不能手改」、白名单怎么写 |
| `references/config.md` | 配密钥、并发 / 批大小 / 超时 / 模型、`agent_plan` 调参 |
| `references/troubleshooting.md` | 被判据拦住要弄清机制（词库退档、候选过滤、`clear` 谓词、光影包） |
| `references/limits.md` | 已知限制、写回失败后的恢复路径、产物不可改名 |
| `README.md`（skill 根，**不在** `references/`） | 面向**安装者**：安装步骤、版本要求、许可、常见问题。**执行期不要读** —— 它讲「怎么装」，不讲「怎么跑」，里面的操作顺序与本文冲突时以本文为准 |

这几份**不要一次全读**：按上表的触发条件读对应那一份；上表没列的细节不要凭印象补。
