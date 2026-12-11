# 产物目录：每个文件是什么、能不能删

> 只在要判断「这个文件能不能删 / 能不能手改」时读。目录树与「真正不能删的六件」
> 都在本页，`SKILL.md` 只留一行指针。

## 目录树（`--work` 根下，每个输入路径一个 `<图名>_<hash>` 子目录）

`<hash>` 取**解析后路径**的 sha256 前 8 位，所以 `<path>` 与 `<path>/` 是同一个目录。
目录不存在时会回看同级目录的 `manifest.json`：`root` 解析后相同的那个直接复用 ——
升级前按入参字符串取 hash 的老目录，因此不会被当成另一张图、另起一个目录。

代码目录与产物目录严格分开，产物目录里不会出现工具代码。

```
./.mc-l10n/<图名>_<hash>/
  glossary.tsv              术语表（人写，check 冻结后只读）
  glossary.candidates.tsv   专名候选表（旁路）；.filtered.tsv = 被剔掉的普通名词
  overrides.tsv             人工「不翻」决定（三列）
  structural.tsv            本图专用命令族声明（人写，一行一个首词；首次 scan 前建才生效）
  lists/audit_allow.txt     残留审计白名单（每行 `source_file|field_path|原文`）
  lists/keep-candidates.tsv 保留项裁决（署名 / 罗马数字 / 格式串 / 命令）：整串要不要译
  lists/idle-pending.tsv    待人工裁决（V5 的 c 档）
  lists/decisions.tsv       待裁决统一清单：unsupported / idle_pending / rejected 逐条 + 建议列
  lists/override-candidates.tsv  术语表装不下的多行原文：`text:` KEEP 行，可直接追加进 overrides.tsv
  lists/v5-keep-candidates.txt  V5 疑似署名 / 代号：数据行可直接贴进 glossary.tsv
  lists/alias-unlanded.txt  同键别名本轮没抄到译文的槽（保持 todo，非失败）
  lists/agent-batches.jsonl 派工清单（仅 agent 后端）
  lists/agent-plan.json    派工 / 预算计划：dispatch[] 本轮新批 / inflight[] 在途批 / last_batch 批号水位 / produced_by 谁写的
  lists/agent-waiting.tsv  待译组（仅 agent 后端）：group_id / 缺失 uid / 原文首 40 字
  lists/agent-system.txt    派工用系统提示（仅 agent 后端）
  lists/agent-translations.jsonl  译文修正层（仅 agent 后端，追加写；同 uid 优先于派工文件）
  lists/agent-dispatch/batch-<n>.md  指派文件（仅 agent 后端）：模板 + 本批条目，整份交给子代理
  lists/agent-dispatch/batch-<n>.translated.jsonl  子代理的回填口（仅 agent 后端）
  lists/agent-dispatch/archive/<时间戳>/  已回填的旧指派文件（留底，可清）
  lists/agent-dispatch/.last_batch    批号水位（一行整数；删了会撞号，别手改）
  lists/agent-ignored.tsv   回填里没被采用的行（批 / n / 给出的 uid / 期望 uid / 原因）；
                            它在就说明有人抄错了，先看它再重发；无行即不存在
  lists/status.tsv          只读现状（每轮重写）：uid / status / why / 原文首 80 字，
                            只列非终态与待裁决，**不含定位字段**（别拿它当条目表改）；
                            空槽不逐条列，条数在末尾一行 `#` 注释里
  lists/digits-warn.tsv     数字差异 warn 账（uid / source_file / 原文 / 译文 / kinds），
                            报告「数字差异（未拒收）」段从它重建，复验轮不会冲成 0
  rejects.json              拒收记录（`uid` 恒为数组，`scope` 区分 entry / group）
  replay.txt                未完成组：一行一个 uid
  entries.json              条目表（schema 3，紧凑 JSON；定位/原文/译文/状态的唯一真相源）
  containers.json           组→命令整行的对照表（`entries.json` 的配对件，缺一不可）
  entries.json.bak          上一代条目表的备份（`save()` 在建新代之前逐字节复制，
  containers.json.bak       停顿见下节；不进清单、不进指纹，别当输入读）
  其余派生（不要手改）：manifest.json / stats.json /
    stats.<阶段>.jsonl / fingerprint.json / cache.sqlite / report.md
```

`lists/` 下每份清单的首行是 `# scope: …`（条目级 / 组级、判决 / 待办）—— 文件名看不出
这一层，读清单先看那一行。要回答「这几百条分别是什么、该翻还是该留」看 `decisions.tsv`：
它逐条列出 `unsupported` / `idle_pending` / `rejected` 并给处置建议，`todo` /
`translate_failed` 只在表头计数（待补翻，清单见 `replay.txt`）。原文里的换行 / Tab 按
`\n` / `\t` 两字符写，一行一条，不会把 TSV 撑断。

## `lists/<名>.txt` 由谁写、怎么命名

报告的外置通路**按需**生成清单，所以文件名不是一张固定名单，而是
**报告里那一段的英文名**：

- **`report` 的明细段**：`missing` / `still-english` / `failed` /
  `failed-<状态>` / `inferred-invisible` / `coupled` / `fixed` / `mixed` /
  `residual-manual` / `residual-others` / `residual-audit` /
  `syntax-bad-<规则>` / `low-conf` / `idle-pending`。名字就是
  `_section_body(..., slug)` 的那个 slug。
- **并进台账的五段**：`已翻` / `已完成组` / `本来不该翻` / `人工保留` /
  `人工裁决保留` 的明细**不各占一个文件**，全部落在 `lists/ledger.tsv`，
  由 `kind` 列区分（`done` / `done-group` / `by-design` / `override-keep` /
  `keep-decided`）。报告段尾指向的是那份台账与对应的 `kind`。
- **`validate` / `translate` 的独立清单**：`decisions.tsv`、`override-candidates.tsv`、
  `idle-pending.tsv`、`v5-keep-candidates.txt`、`codename-keep-candidates.txt`、
  `mixed-residue.txt`、`rejects-faces.txt`、`alias-unlanded.txt`、
  `rejects-<规则>.txt`、`status.tsv`。
- 首行 `# scope:` 的文案由 `entries.LIST_SCOPES` 一处定义；**有 scope 的 `.txt`
  就是「本版仍会产出」的**，`report` 清理陈旧件时按它 + `report.CURRENT_LIST_SLUGS`
  双重判断，不会误删。

清单的落盘时机决定了「文件在不在」：**本轮该段没有超出内联上限时文件不存在**
（不是空文件）；全内联 / 整段为空时，上一轮的同名文件会被删掉。台账例外 ——
它一份文件收五个区的全量行，某一区为空只是该区没有行（整份都空才删文件）。
所有清单都可在下次跑到相应阶段时重建，**都能删**。原文与译文里的 `\n` `\r` `\t` `\\`
写成两字符，一行一条（与 `overrides.tsv` / `decisions.tsv` 同规则）。

**真正不能删的只有六件**：`glossary.tsv`、`overrides.tsv`、`structural.tsv`、
`lists/keep-candidates.tsv`（人工填的`裁决`）、`lists/audit_allow.txt`、
`lists/agent-translations.jsonl`（它是输入不是产出）—— 外加
`lists/agent-dispatch/*.translated.jsonl`（同样是写进去的译文）。其余全是派生，删了下次跑到相应阶段会重建；
`agent-batches` / `agent-plan` / `agent-system` / `agent-dispatch/*.md` 每次整文件重写，
没有待译组时一并删除；**`translate --backend api` 启动时也会先清掉它们**（清单还在就
等于说「还没翻完」，会让人对着已被 api 取代的清单反复派工）。

**`entries.json` 与 `containers.json` 是一对**：缺任一件都算产物不完整 ——
`entries.load()` 见到 `entries.json` 的 `container_count > 0` 却找不到
`containers.json` 会直接报 `EntriesError`，**不会静默降级**（静默降级会让
`original_component` 全空，运行时覆盖判定随之失效）。反过来 `containers.json` 单独
存在时说明它是别的目录的残渣，删掉即可。

**读不出就停下，不覆盖**：`scan` 读到两份不是同一代（两次原子写之间被打断）、或读到
上一版结构时，先试同目录的 `.bak` 对；备份可用就自动恢复上一代并在 `messages` 里说一句，
备份也不可用则**整轮中止**（退出码 2），`entries.json` / `containers.json` 一个字节都不动，
提示里带一条可直接粘贴的 `scan … --discard-old`。丢弃必须是显式动作：加上该开关才删掉
旧表与它的 `.bak`（不加就永远不删），删完这一轮从零重建。

`.bak` 是工具自己的落盘中间态：不进 `lists/`、不进存档指纹、不进交付清单，也别手改 ——
它只在「上一次保存写到一半」时被读一次。

下面按文件逐一说明语义与写入方。
## 逐文件语义

| 文件 | 语义 | 谁写 | 能不能删 |
| --- | --- | --- | --- |
| `entries.json` | 条目表：定位、原文、译文、状态的唯一真相源。schema 3 起**紧凑写**（无缩进），并把「组 → 命令整行」搬到配对的 `containers.json`（同一 `group_id` 只存一份，schema 2 时它是每条目重复一遍的 `original_component`）；`stable_keys` 改同序平行数组；`hints` 只存非默认键。字段全集以 `entries.FIELD_ORDER` 为准 | `scan` 建、各阶段改状态 | 不能（Agent 不得直接读写，见 `SKILL.md`） |
| `containers.json` | **`entries.json` 的配对件**：`{group_id: 命令整行}`。用于「运行时覆盖 / 命令嵌命令」这类要按整行判断的场合 —— 条目上不再各存一份。两者必须同时存在，缺任一件 `load()` 会报错（不静默降级） | `scan` | 不能（与 `entries.json` 同生命周期） |
| `manifest.json` | 阶段状态、覆盖闸门、版本溯源、解析失败登记；`scoreboard` 键记 objective 显示名的可见性对账（四键：`referenced` 被 `DisplaySlots` / `setdisplay` / `players get` 引用、`listed` 全图出现过 `objectives list` 或带参数的 `players list`、`titled` 作者起了人话标题、`unreferenced_displays` 四条证据都没采到）；`backend` 键记本次实际走的后端（`chosen`：`agent` / `api`，`ran_at`：落账时刻，后续阶段只读不改） | 各阶段 | 不能（删了等于丢阶段链） |
| `stats.json` | 各阶段计数合并视图 | 各阶段替换自己那段 | 派生，可删 |
| `glossary.candidates.tsv` | 专名候选表（旁路文件） | `scan` | 派生，可删 |
| `glossary.candidates.filtered.tsv` | 被自动剔掉的普通名词（词 / 次数 / 原因 / 示例）；`reason = rare:<句数>` 表示只出现 1–2 句的低频候选 | `scan` | 派生，可删 |
| `glossary.tsv` | 术语表，人工定稿后由 `check` 冻结、之后只读 | 人写 | **不能删** |
| `overrides.tsv` | 人工「不翻」决定（三列），工具永不改写 | 人写 | **不能删** |
| `structural.tsv` | 本图专用命令族声明（一行一个首词，`#` 注释）；`scan` / `check` / `write` / `translate` 四个入口都读它，把该首词按「无玩家可见文本」处理。**首次 `scan` 之前建好才生效** | 人写 | **不能删**（删了闸门 1 / 2 立刻回到「表外前缀」） |
| `rejects.json` | 条目级与组级拒收记录（`uid` 恒为数组，`scope` 区分 entry / group）：`source_file` / `field_path` / `chunk` 定位到源文件与槽位，`rule` + `reason` 只写判据身份（`reason` 是差分键，不含片段与下标） | `validate` | 派生，可删 |
| `report.md` | 面向人工阅读的验收报告与各类清单 | `verify` | 派生，可删 |
| `replay.txt` | 未完成组清单：一行一个 uid（可直接抄进 `run --only`） | `validate` / `verify` | 派生，可删 |
| `lists/keep-candidates.tsv` | **保留项裁决表**：`原文` / `次数` / `原因` / `示例` / `裁决` 五列（`#` 注释行照计行号）。`裁决` 只认空 / `保留` / `照翻`；`原因` 五种：`署名语境` / `罗马数字` / `格式串` / `命令` / `候选表剔出`。`scan` 只追加新原文、已有行与裁决逐字保留（人工结论不被重扫抹掉）；`保留` 在**下一次 `scan`** 生效为 `kept / keep:candidate`（与 `overrides.tsv` 同机） | `scan` 建、人填 | **不能删**（人工裁决） |
| `lists/idle-pending.tsv` | 待人工裁决（V5 的 c 档）按原文分组：原文 / 条数 / 载体 / 示例路径 | `validate` | 派生，可删 |
| `lists/projection-defect.tsv` | **工具缺陷**（不是待裁决）：请求投影里**一个字母都没有**、只剩占位符的组件条目，`uid` / 载体 / 字段 / 原文首 200 字。任何后端都翻不动（重发零收益），条目状态**保持原样**；处置只有「改载体解析」或「人工写回」。只收整条组件字面量（纯格式符 / 颜色码属空槽档，不收）。每轮重写，**无缺陷即删文件** | `translate` | 派生，可删（但它在就是有工具 bug，先看再重发） |
| `lists/stalled.tsv` | **停派工**：同一 `uid` + 同一 `rule` 已连续失败 2 次（数据源是 `rejects-history.jsonl`，`idle_pending` 不计），`uid` / 原文首 80 字 / 原因 / 同因次数 / 位置。这些条目**本轮不派发**（组里还有从没失败过的条目则整组照发），状态不改、`ok` 不改 —— 它们停在失败态，写回前置照旧拒绝。状态退回 `todo`（显式 `--retry-failed`）即重新计入派发。每轮重写，**无条目即删文件** | `translate` | 派生，可删（但它在就是该换路线或交人工了） |
| `lists/decisions.tsv` | **待裁决统一清单**：`unsupported` / `idle_pending` / `rejected` 逐条一行，9 列（`uid` / `status` / `why` / 来源 / 位置 / `slot` / 原文 / 译文 / `建议`）；`todo` / `translate_failed` 只在表头计数。原文与译文按 `\n\r\t\\` 两字符转义、一行一条；每轮重写（含空表） | `validate` | 派生，可删 |
| `lists/override-candidates.tsv` | 术语表装不下的多行原文（`why=V5` 且含换行 / Tab）：`text:<转义原文>\tKEEP\t<转义原文>`，与 `overrides.tsv` 逐字节同形，整段追加即生效；单行原文不进这张表（走 glossary 的 identity 行） | `validate` | 派生，可删 |
| `lists/residual-audit.txt` | 残留审计逐**片段**明细（报告内联按 `(桶, 文件, 行)` 聚合、行尾 `×N`）；白名单就是照着这份抄 | `verify` | 派生，可删 |
| `lists/audit_allow.txt` | 残留审计白名单（每行 `source_file\|field_path\|原文`），唯一降噪口 | 人写 | **不能删** |
| `lists/rejects-<rule>.txt` | 某条规则拒收超过 200 条时的外置明细（如 `rejects-v4.txt`），与报告内联行逐字节相同 | `validate` | 派生，可删 |
| `lists/agent-batches.jsonl` | 派工清单（仅 agent 后端） | `translate` | 派生（每次整文件重写；api 路线启动时也清） |
| `lists/agent-plan.json` | 派工 / 预算计划：`dispatch[]` 本轮新批（含绝对回填路径）/ `inflight[]` 在途批（上一轮派出、回填未出现）/ `last_batch` 批号水位 / `plan_epoch` / `produced_by`（`agent-export` 导出派工单，`api-preflight` 预算前置）/ 批数 / 每批体量 / 耗时估算 / 建议后端 | `translate` | 派生（每次重写，无待译组即删；**`last_batch` 另有 `.last_batch` 小文件兜底**；`produced_by` 决定 api 首跑是否放行） |
| `lists/agent-waiting.tsv` | 待译组（仅 agent 后端）：`group_id` / 缺失 uid（逗号分隔）/ 原文首 40 字；「缺失」与 `_agent_ready()` 同源，每轮整文件重写（无待译组时只留表头） | `translate` | 派生，可删 |
| `lists/agent-system.txt` | 派工用系统提示（仅 agent 后端），原样 `system`、不转义 | `translate` | 派生（同上） |
| `lists/agent-translations.jsonl` | 译文修正层（仅 agent 后端），`uid` / `translation`，追加写；同一 uid 优先于派工文件 | **人 / 主 Agent 写**（子代理写自己那批） | **不能删**（是输入不是产出） |
| `lists/agent-dispatch/batch-<n>.md` | 指派文件（仅 agent 后端）：模板 + 本批条目，整份交给子代理；路径列在清单 meta 的 `dispatch_files`；批号**单调分配、永不复用**，页首印「第 n 批（本轮 k / N）」 | `translate` | 派生（**没有回填文件的单不动**＝在途；已回填的移入 `archive/`） |
| `lists/agent-dispatch/archive/<时间戳>/batch-<n>.md` | 已回填的旧指派文件（留底：可查「这批是哪个模板 / 术语快照派出去的」） | `translate` | 可清（清之前确认对应 `*.translated.jsonl` 仍在） |
| `lists/agent-dispatch/.last_batch` | 批号水位（一行整数）。**别手改、别删**：删了批号会回退，与遗留的 `batch-<n>.translated.jsonl` 撞号 | `translate` | 派生的记账件，删了会撞号（见左） |
| `lists/agent-ignored.tsv` | 回填里**没被采用**的行：`批` / `n` / 给出的 uid / 期望 uid / 原因（`n 与 uid 不属于同一条原文` / `缺 n` / `重复 uid` / `该 uid 不在本批派工单里`）。每轮重写，**无行即删** | `translate` | 诊断件，可删（但它在就是有行被丢，先看再重发） |
| `lists/digits-warn.tsv` | **数字差异 warn 账**：`uid` / `source_file` / 原文首 80 / 译文首 80 / kinds。这些条目已按 warn 层放行、会被写回，数字与原文不完全一致 —— 只供抽查。全量轮整份重写，子集轮（本轮没有重判全部条目）按 `uid` 增删；报告「数字差异（未拒收）」段从它重建，所以复验轮不会把全量告警冲成 0 | `validate` | 派生，可删（删了下一轮重新算，只丢「没重判的那批」的告警） |
| `lists/status.tsv` | **只读现状**：`uid` / `status` / `why` / 原文首 80 字，只列非终态（`todo` / `translate_failed` / `rejected` / `capacity_rejected` / `ref_mismatch` / `syntax_bad` / `unsupported` / `idle_pending`）与 `why=keep:candidate`；**不含 `source_file` / `field_path`、不含译文** —— 它回答「还剩什么没落定」，不回答「在哪」。**空槽（`todo` + `face:empty-slot`）不逐条列**（实测一张图 2913 条空槽、真待办 0 条，逐条列等于用噪声填满清单），条数在末尾一行 `# 另有 N 条空槽（四槽全空、本来就没字，不待办）` 报出。`translate` / `validate` 各写一次，每轮整文件重写 | `translate` / `validate` | 派生，可删（**不能当条目表改**：改了下一轮就被覆盖） |
| `lists/agent-dispatch/batch-<n>.translated.jsonl` | 逐批回填口（仅 agent 后端），`uid` / `translation`，一个子代理只写自己那份 | **子代理写** | **不能删**（是输入） |
| `cache.sqlite` | 按组缓存 + 「原文→译文」缓存（排查 / 复盘现场，**不无差别清空**）；`grp` 按提示词版本只留最近 2 代（当前 + 上一版，供对照），更早的才清；`orig` 键不含版本、写时覆盖，不清 | `translate` | 派生，可删（删了只是重翻） |
| `fingerprint.json` | 存档指纹：读过的源文件各自的大小 / mtime | `scan` | 派生（见下） |
| `stats.<阶段>.jsonl` | 六个阶段快照：每跑完一次该阶段追加一行（时间戳 + 全量计数） | 各阶段 | 派生，可删 |
| `lists/mixed-residue.txt` | 组内混排（同组既有拒收又有写回）的逐条明细，报告「组内混排」段的数据源；报告不重算，只读它 | `validate` | 派生，可删 |
| `lists/codename-keep-candidates.txt` | 疑似打码串候选，每行是可直接贴进 `overrides.tsv` 的 `text:` KEEP 行；报告「疑似打码串」段的数据源 | `validate` | 派生，可删 |
| `lists/ledger.tsv` | **结论台账**：五段明细（已翻 / 已完成组 / 本来不该翻 / 人工保留 / 人工裁决保留）合一份，列 `kind` / `uid` / `status` / `why` / 摘要；`kind` ∈ `done` / `done-group` / `by-design` / `override-keep` / `keep-decided`。段头数字与某个 `kind` 的行数必须相等；取原来某一份就 `awk -F'\t' '$1=="by-design"'` | `translate`（`kind=done-group`）/ `verify`（其余四区） | 派生，可删 |
| `lists/overrides-risky.txt` | `overrides.tsv` 里「看起来该翻却被 KEEP」的风险行（`check` 落盘，只报不改） | `check` | 派生，可删 |
| `lists/rejects-faces.txt` | `face` 组拒收的逐槽明细（人工兜底时看它，不用再从 `block_pos` 反推是哪一槽） | `validate` | 派生，可删 |
| `smoke.json` | **冒烟凭据**：记录已通过冒烟的那一组（`SMOKE_SCHEMA` 号 + 组快照），用来跳过重复冒烟；schema 号不符即整体失效 | `translate` | 派生，可删（删了下次重跑一次冒烟） |
| `verify.cache.json` | 验收缓存：按「源文件指纹 + 目标语言文件指纹 + 条目种子」失效；只复用结论，不改任何统计范围 | `verify` | 派生，可删（删了只是下次全量重算） |
| `lists/rejects-history.jsonl` | **拒收留痕**（追加，不重写）：每条被写下的拒收 + 每次「本阶段清掉 N 条旧行」。回答「上一轮 9 条这轮 0 条是修好了还是被覆盖了」 | `validate` / `write` | 派生，可删（删了只丢历史，不影响任何判定） |
| `lists/net.jsonl` | 观测日志，一请求一行（追加）。字段集固定且只收标量与计数 —— **不含路径、堆栈、请求体** | `translate` | 派生，可删 |
| `unsupported.tsv` | `verify --export-unsupported` 导出的补表输入（清单 + 建议），默认不生成 | `verify`（仅带该开关时） | 派生，可删 |

`entries.json` 里 `slot` 的含义随载体变，判读时别一律当「第几个槽」：

* 告示牌面（`face` 组）：该面的第几槽（0–3），空槽也建条目；
* 成书页（`carrier=book`，路径以 `pages[N]` 结尾）：**整本书里**第几个发出的条目
  （不是页号、也不是页内槽号）—— 组内必须唯一，撞车会被判 `unsupported`；
* 成书交互页的页内槽（`carrier=book`，路径形如 `pages[N].raw.extra[0].text`）：同上的
  整本书内序号，一槽一条；
* 其它载体：同一组内的成员序号，用于稳定键分档。

## `report.md` 的截断规则

每段只内联前 5 条明细（`translate` 的两段各前 20 行），其余落到 `lists/<段名>.txt`
（`uid` / 状态 / 原文→译文 / 路径，单值截 200 字符）并在段尾写明「其余 N 条见 …」。
**段头数字仍按全量统计**，截断只影响排版、不影响判定。

正文只留「结论 + 前 5 条样式」，性质判完就停：明细本来就在清单里（`grep` / Excel 都行），
正文复制一遍只会把报告撑到几百 KB、推到面板上读不动。

段序也是交付物的一部分：**摘要 → 全量达标状态 → 本次重放集合状态 → 工具缺陷 → 阶段耗时
→ 闸门缺口 / 写回后不复检 / 提示 → 其余**。段是各阶段各自合并进来的，谁先跑谁在前，
不排一次序，读者第一眼看到的会是「哪道闸门过了」而不是「翻译做完了没有」。

纯列举段（正文恰好一行「无」）空轮次**不渲染段头**，段名折进摘要一行
`- 本轮为 0、未单列：…`。结论段（摘要 / 全量达标状态 / 重放 / 工具缺陷 / 阶段耗时 /
闸门缺口 / 无可译文本）一条都不折叠 —— 「本轮需人工裁剪 0 条」与「本轮没跑这一步」
是两件事。

残留审计例外：内联按 `(桶, 文件, 行)` 聚合（同一行的多个文本片段合成一条、行尾 `×N`），
外置 `lists/residual-audit.txt` 仍逐**片段**列出且不截断 —— 它是照着抄进白名单的输入，
聚合或截断都会把 `source_file|field_path|原文` 抄错。

## 清单开头的作用域注释

`lists/` 下各清单首行统一写 `# scope: …`（条目级 / 组级、判决 / 待办），由
`entries.LIST_SCOPES` 一处定义、`validate` / `translate` / `report` 三处取同一句话。
读清单先看这一行：文件名看不出「一条 = 一个条目」还是「一条 = 一个组」。

## 白名单 `lists/audit_allow.txt` 的写法

每行**固定三段**：`source_file|field_path|原文`，两个路径都必须写。

- **为什么必须三段**：只写一个路径时无法确定「哪个文件的哪一行」——写 `line[1]`
  会跨文件放行所有同名列，写某个 `source_file` 会放行它下面所有片段。实测一条
  `line[1]|…` 能同时放行三个不同文件里的 `line[1]`，白名单就成了「放行一整片」的口子。
- **旧两段行（`路径|原文`）不再生效**，且会计入报告的「N 行旧格式不生效」提示 ——
  不会静默失效，但也不会被放行。
- 「原文」可写**完整原文**，也可写**前缀**（≥32 字符即生效，命中同前缀的长串）：
  报告内联按 120 字符截断排版，外置清单 `lists/residual-audit.txt` 给全文，抄哪一份都对。
- 短串（<32 字符）仍按精确命中，防「一行 8 字符前缀放行一整片」。
- 原文里可以含 `|`（`a|b` 形态的告示牌文字）—— 解析按「前两段是路径、第三段起全是原文」，
  不会被切断。
- 抄写来源：`lists/residual-audit.txt` 每行已给出 `source_file` 与 `field_path`，加一列原文即可。
- 文件带 UTF-8 BOM 也能读。

## `fingerprint.json` 与 `stats.json` 的两个容易搞混的点

- `fingerprint.json` 是「扫描后有没有人动过存档」的依据（`check` 第 0 道、`write` 前置比对
  都读它）：只记 `(size, mtime)`、不读内容，`session.lock` 不登记；删了不损坏东西，但这两处会
  退化成「跳过存档变更检测」并提示重跑 `scan`，下一次 `scan` 自动重新生成。
- `stats.json` 是**各阶段最后一次运行的合并视图**：每段只由该阶段替换，其余段原样保留，
  每段都带 `ran_at`（零计数也写 `{"ran_at": …}`，所以「没跑」与「跑了零失败」分得清），
  完整跑完的阶段另带 `elapsed`（秒，一位小数）—— 它是**诊断量**，不进任何判定。
  **报告里的「阶段耗时」不读它**：这一段按 `stats.<阶段>.jsonl` 的**全部行**累计
  （累计 / 运行次数 / 最后一次三列），因为 `stats.json` 只留最后一次，拿它当合计会低报
  （实测 `check` 真实累计 438.9 s 被印成 82.8 s）；旧产物没有这个键时整段省略。
  它不留历史，跨轮比对看 `stats.<阶段>.jsonl`（每阶段收尾追加一行，只增不改）。

## `entries.json` 的可搬运性

**必须与 `containers.json` 一起搬**：定位、原文、译文、状态在 `entries.json`，而
「组 → 命令整行」在 `containers.json`（同一 `group_id` 只存一份）。只复制前者，
`load()` 会在 `container_count > 0` 时因缺件直接报错 —— 复制不出来才报错，比搬过去
之后「运行时覆盖」判定静默失效要好。
`.bak` 两份**不必搬**：它们只是「上一次保存写到一半」时的退路，搬过去反而会让一份旧代
在新目录里被当成待恢复的备份（新目录首轮 `save` 会自己清掉没有正式名对应的 `.bak`）。
（这句讲的是产物可搬运性，**不是读取许可** —— Agent 取待翻内容一律走派工清单。）
