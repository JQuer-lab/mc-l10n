---
name: mc-l10n
description: 把 Minecraft Java 版的存档、数据包、资源包、光影包里的玩家可见英文就地替换为简体中文。当用户要求汉化一张存档或一个包（告示牌、成书、命令文本、物品名、语言文件），或要求先只读盘点有哪些英文待翻、导出待翻清单时使用；工具直接改写原文件，不生成补丁包或备份。
---

# mc-l10n

把 Minecraft Java 版世界里**玩家看得见的英文**换成中文，改动落在原文件上。
全流程为六阶段流水线，阶段之间以产物目录中的结构化文件交接，
中途任一步判据不过即停止并给出下一步该执行的固定命令。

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

## 成书怎么处理（唯一会「加页」的载体）

按**页里的形态**分两条路，不按载体分（背包 / 箱子 / 讲台结构一样，讲台多一个 `Page` 指针）：

| 页里的形态 | 做法 |
| --- | --- |
| `text`（含 `raw:{text:…}`、复合组件） | 抽可见文本（页首槽 **+ `extra` 按渲染顺序**）→ 翻 → **整本重建 `pages`** 写回。页首槽写译文、`extra` 里的槽清空，兄弟字段（`click_event`、`color`、`bold`…）原样保留 |
| `translate`（含 `with` 参数） | 书页**一个字节都不改**；按键名去语言文件定位，中文写进 `zh_cn.*` 同名键，`en_us` 保持英文 |
| `title` / `author` | 照常翻、照常写回原字段 |

**判定看键不看字面**：任意一层出现 `translate` 键，整页就按 `translate` 走 —— 实际地图里规则书的
分隔页页首有 `---`，但整页靠键显示；按字面判会把它当 `text` 页写回。

超长页**不截断、也不就地写更长中文**：按客户端口径切页，第 2 页起插在原页正后方 ——
只加页、不删页、不重排；整本超 100 页（`pages` 上限）时该组不写、记 `NBT_LEN`。
`verify` 会把已写回页重拆后逐字比对，对不上记 `book_gaps`，大于 0 即全量段不达标
—— 溢出页被吞掉时「该翻未翻」照样是 0，只有它能看见丢的字。

**悬停提示（`hover_event`）也算正文**：页里 `show_text` 的提示逐条建条目（载体
`book_hover`、`width=none`），写回精确到页内那**一个** `text` 叶子 —— 兄弟字段
（`action` / `color` / `italic`）与相邻 `extra` 槽一个字节都不动。页下标在扫描时记下，
写回前先按「相对路径 + 原值」重新定位那一页，所以拆页插出来的溢出页不会把提示写到邻居页上。
但整页重写会把 `extra[i]` 的文本槽清空，挂在 `extra[i]` 上的提示因此**失去锚点**：条目照建、
照翻、照写回，玩家却再也悬不到（见「已知限制」最后一条）。

## 八个命令

命令面固定为八个（六个阶段 + `run` + `dedup`），没有别的命令名、也没有隐藏开关。

| 命令                | 作用                                              |
| ----------------- | --------------------------------------------- |
| `scan <路径>`       | 只读盘点，建 `entries.json` / `manifest.json` / census、专名候选表与存档指纹 |
| `check`           | 翻译前覆盖闸门：**先查存档指纹**，再是缺口清单、登记表自检、重建往返（每个源文件批量重建、判定仍逐组）、术语表冻结、保留项裁决已填且已生效 |
| `translate`       | 默认 `--backend agent`：把待译内容导出成派工单（不联网、不要密钥）；`--backend api` 联网批量回填 |
| `validate`        | 逐条校验译文（分段完整、占位符残留、显示宽度、术语与数字）                   |
| `write`           | 事务写回，动第一个文件前先复查存档指纹；还有未到终态的条目时**默认拒绝**（`--allow-pending` 放行）；`--dry-run` 算到写盘前一步，一个字节不落盘 |
| `verify`          | 验收并导出报告与清单                                      |
| `run <路径>`       | 串六阶段，任一阶段不过即停止                                  |
| `dedup [<图名_hash>]` | 维护命令：给已有产物**重打**去重标记（`scan` 末尾本就自动打，这里用于旧产物补标 / 标错后重跑）。只写 `dedup_*` 三个字段，不改状态、不写 `stats` |

**`run` 是批处理入口，不是常规用法**：分步跑 `scan`（看候选表）→ 定稿 `glossary.tsv` →
`check` → `translate` → `validate` → `write` → `verify`，每步之间看产物再决定下一步
（补术语表、写 override、按 `replay.txt` 重放）。**已经手工跑过 `scan` / `check` 时，
直接按 `translate → validate → write → verify` 往下跑，不要再套 `run`** —— 它从 `scan`
重来，会盖掉手工确认过的中间产物。

通用开关：

- `--work <目录>`：产物根，默认 `./.mc-l10n`。也可指向单图目录（半成品同样认），此时取
  父目录当根、不会再套一层。全部阶段都适用。
- `--mcver <版本串>`：版本判定不出来时人工指定（如 `1.21.11` / `26.3`）。**只有 `scan` 读它**，
  给别的命令加上不报错、也不起作用。
- `write --dry-run`：只在 `translate` 与 `validate` 之后可用。
- `write --allow-pending`：放行「仍有未到终态条目」的写回。默认拒绝的理由是死锁：写回后源
  已是中文，闸门 4 要重扫才能复核，而 `translate` 要求 `gate=pass` —— 带着待翻条目写回，
  等于把补翻通道关死。非终态指 `todo` / `translate_failed` / `rejected` / `idle_pending` /
  `ref_mismatch` / `syntax_bad` / `capacity_rejected`；正常收尾是补翻或写 `overrides.tsv`
  后重跑 `validate`，让它们都落到终态，而不是加这个开关。
  **空槽（`face:empty-slot`，原文空串）不算阻断**：它们一个字都写不了，拦住不产生任何保护，
  只会逼人加这个开关把真阻断一起放出去。正常收尾**不需要** `--allow-pending`；摘要里会单列
  「N 条空槽无文本、不阻断」。这个开关只在真有**带字**的待翻条目时用。
- `verify --export-unsupported`：导出「结构认得出、但没有写回能力」的 `unsupported.tsv`，
  供补登记表。**只有 `verify` 读它**。
- `run --only <uid>`（可重复）：只重放指定条目，自动扩展到同组全部槽位；只挂在 `run` 上。
  四槽全空的告示牌面**不建条目**（`stats.scan.skipped_empty_faces` 记数），拿这类旧 uid
  重放会报「未命中」，属正常现象。
  **已写回的条目（`written` / `written_noop`）同样可重放** —— 写回之后发现错译，
  `run --only <uid>` 会把它退回 `todo` 重翻一次并重新写回：起始阶段 `translate`，
  定位靠写回时记下的锚点 `written_value`，**不重扫**。三点要知道：
  ① `run` 恒走 api，所以这一轮会**真发一次请求**（需要密钥；`--only` 不查缓存 ——
  缓存键只看「提示词 + 原文」，改译的输入一字未变，查缓存只会把旧译文原样还回来）；
  ② 只重翻**点名的**那条，同组其它已写回的兄弟条目只重写一遍、不重调 API；
  ③ 锚点不是「想写就写」的许可证：源文件若被人改过照样报 `ref_mismatch`、一个字节不写。
- `translate --retry-failed`：先把上一轮 `translate_failed` 的条目**整组**退回 `todo` 再重翻。
- `validate --retry-rejected`：把 `rejected` / `capacity_rejected` 退回 `todo`，**只做重置、
  不进校验**，随即返回并打印条数。这是 api 路线的开关：重置后是 `todo` 而非 `translated`，
  agent 路线用它跑校验只会得到「0 条候选」的假成功。
- `dedup [<图名_hash>]`：维护命令，给已有产物**重打**去重标记（`scan` 末尾本就自动打，
  这里用于旧产物补标 / 标错后重跑）。只写 `dedup_*` 三个字段，不改状态、不写 `stats`。

`check` / `translate` / `validate` / `write` / `verify` 允许一个**可选位置参数**
`<图名_hash>`：产物根下有多个图目录时必须显式给，或用 `--work` 指向单图目录；
两者都不给且存在多个候选时工具会报错并列出全部候选，不会替你任选一个。

## `translate` 的两个后端（agent 默认 / api 提速）

`--backend agent` 是**默认**：不联网 —— 把「要翻什么」写成派工清单、把「翻成什么」从
译文清单读回来，**不需要密钥、不计量**。
`--backend api` 是**提速选项**：HTTP 调翻译接口，需要密钥（见「配置」），只在体量超预算、
用户在询问里选了「API 提速」时才用。

执行者按两段分工，**不要混**：

- **首翻由子代理完成**：按工具算出的批次**顺序派给同一个具名子代理**，一次一批（见「批次计划与后端选择」）；
- **`validate` 打回、需要重译的少量条目由主 Agent 自己补**：不派子代理，也不走 api。

三步：

1. `translate`（默认 agent）—— 有译文的组照常走校验回填；**组内只要有一个 uid 还没有
   译文，整组不进批**（状态不动，不算失败），该组原文落进 `lists/agent-batches.jsonl`，
   同时写出 `lists/agent-plan.json`（批数 / 每批体量 / 耗时估算 / 建议后端）。
   清单任何一行不超过 1800 字符，例外是 meta 的 `long_lines`（单条文本自身超限，
   必须**整段读**，不许按行截断读）。
2. **首翻：子代理**逐批翻译（`system` 只读 `lists/agent-system.txt`，那是模型本该收到的
   原样系统提示、含术语表，**未做 JSON 转义**），结果按一行一条
   `{"uid": "…", "translation": "…"}` 写进该批的
   `lists/agent-dispatch/batch-<n>.translated.jsonl`（**绝对路径**印在派工文件里）。
   `translation` 可为 `null`，表示该槽刻意留空。
3. 再跑一次 `translate`（默认 agent）—— 齐了的组回填、仍不齐的重新导出清单，然后照常
   `validate` → `write` → `verify`（被 `validate` 判拒的见下段）。
   重跑**不会**让已在手里的派工单失效：批号单调往后编、没回填的单原地保留
   （列进 `agent-plan.json` 的 `inflight[]`），只派 `dispatch[]` 里的；`inflight[]`
   里的等它回来。所以中途重导是安全的，把整批跑完再统一回填仍然是首选。

**改译文写总清单**：`lists/agent-translations.jsonl` 是修正层 —— 同一个 uid 只要它里面有，
就以它为准；派工文件只补它没有的 uid。`validate` 打回要改译文时，把新行追加到这里，
不必回头找该 uid 落在哪一批。

**派工**：每批另有一份 `lists/agent-dispatch/batch-<n>.md`（模板 + 本批条目，路径列在
清单 meta 的 `dispatch_files`，批数 / 体量 / 耗时在 `lists/agent-plan.json`）。
**把该文件全文原样交给子代理** —— 不得自行增删、改写，
更不得把它改写成「可用 bash / Python」；子代理只回一个文件
`lists/agent-dispatch/batch-<n>.translated.jsonl`（绝对路径已印在文里）。下一次 `translate`
会把总清单与目录内全部 `*.translated.jsonl` 合并读入（同一 uid **总清单优先**）。

- **批号是单调的**：`agent-plan.json` 的 `first_batch` / `last_batch` 是**全局**批号，
  重导不会重排；页首另有「本轮第 k / N 批」供报进度用。派工时说清是哪一批。
- **只派 `dispatch[]` 里的批**：`inflight[]` 是上一轮派出去、回填文件还没出现的批
  （给的是绝对路径）—— 它们**等回来**，不要重发。重导后 `translate` 的摘要会印
  「另有 N 批在途（第 … 批）」。
- 已回填的旧派工单移进 `lists/agent-dispatch/archive/<时间戳>/` 留底；**没有回填文件的
  单一律原地不动**（那是唯一能证明「谁还没交」的凭据，删了就无从判断）。
- **回填行必须带 `n`**（派工条目第一条字段，本批内连续编号）：`n` 与 `uid` 必须属于
  同一条原文。抄错 `n` 或串了 uid ⇒ 该行**不会被写到任何槽**，只记进
  `lists/agent-ignored.tsv`（批 / n / 给出的 uid / 期望 uid / 原因）。整批都不带 `n` 的
  旧格式仍按 uid 照收；同批混用（部分行有 `n`）按严格模式处理，缺 `n` 的行也忽略。
- **`lists/agent-ignored.tsv` 在，就说明有行没被采用**：先看清单、按里面的批号重发那一批，
  别在「清单还在」的假象里继续等。

**派工必须显式，进度必须由主 Agent 报**（用户看不到子代理的对话与内部进度）：

- **用 Agent 工具显式派子代理**，prompt = 指派文件全文（不改写、不摘要）+ 回填绝对路径；
  不要只在自己的计划里写「派发子代理」，也不要自己代翻。
- **一次一批、串行**：上一批的 `batch-<n>.translated.jsonl` 没出现在磁盘上，**不得**发下一批；
  不并行、不同一条消息里发两个 `Agent`。派工时传 `name`（如 `l10n-translator`，**不带批号**）
  与 `resume`（续跑时用上一批返回的 `agent_id`），让上下文接得上。
- **卡片与成员是两回事**（框架事实，别据此改口径）：一次 `Agent` 调用 = 一个新 task =
  界面上**一张独立卡片**；用 `name` + `resume` 续跑，成员身份与上下文是同一个，卡片仍会
  再开一张。看到「每批一张卡」不代表并行、也不代表换人 —— 判据是**调用是否串行**与
  **`agent_id` 是否同一个**，不是卡片数。
- **同名后缀不是新成员**：同时存在同名成员时框架自动加 `-2` / `-3`（`l10n-translator-2`），
  那是避让、不是换人，**不得**据后缀改汇报口径或另起一条流水线。
- **不得向已结束的成员发消息**：成员结束后再发消息不会有任何回填，还会收到重复的完成通知。
  要续跑就用 `resume` 重新派，或按 `agent-plan.json` 的 `inflight[]` 判断谁还没交。
- **前台运行**：不要传 `run_in_background`。用户要在侧边窗口看到子代理的工作过程，
  后台跑等于把过程藏起来。
- 每批返回后**在主 Agent 自己的回复里**报一行，格式固定：
  `第 k/N 批（<成员名>）完成：G 组 / I 条；剩余 N-k 批`。
  数字取自 `agent-plan.json` 与本批回填行数；只报「已派发」「已开始」不合格。
- 全部批次返回后再跑一次 `translate` 回填。中途重导**不会**作废在途单（批号单调 +
  `inflight[]`），但仍建议整轮跑完再回填，少一次对账。

三条差异：**不冒烟**、**不自动重出**（超宽不重发，直接交 `validate` 的 V3 终判）、
**不要密钥**；agent 译文**不进 `cache.sqlite`**。清单字段全表、`long_lines` 读法、
摘要三个口径见 `references/agent-backend.md`。

**补翻统一入口就是这里，api 轮漏下来的也一样**：`rejected` / `capacity_rejected` /
`translate_failed` 不用先 `--retry-*` 重置，直接进候选，缺的原样落进派工清单
（`idle_pending` 另算：它是待人工裁决，看 `lists/idle-pending.tsv`，翻不翻由人定）。
`validate` 打回的条目也走这里，由主 Agent 自己补 —— 不要改用 api + `--retry-rejected`
重翻：那个开关只服务 api 路径（先重置成 `todo` 让候选收下，代价是再联网重发整批），
只为几条拒收不值当。

**任何 Agent（子代理与主 Agent）都不得直接读写 `entries.json`**：要翻什么，一律由
`translate`（默认 agent）扫进派工清单；要查进度，看 `translate` / `validate` 摘要、
`lists/agent-plan.json`、`lists/agent-waiting.tsv`（待译组 / 缺哪个 uid / 原文首 40 字，
一行一组，**每轮重写**）、`lists/status.tsv`（当前还剩哪些没落定：`uid` / `status` /
`why` / 原文首 80 字，同样每轮重写，**没有定位字段、不带译文**，空槽只在末尾一行 `#`
注释里报条数）或 `rejects.json`（小文件，
只列被拒的那几条）。`replay.txt`（一行一个 uid）也是给 `run --only`
用的，不是条目表。

`rejects.json` 只回答「为什么被拒」，**不是待办单**（按阶段整体替换、旧行会残留、组级行
一个 `uid` 数组含多条）—— 待办始终由第 1 步重新导出。`rule` 决定改法：

| `rule` | 怎么改 |
| --- | --- |
| `V1`–`V4` | 重译 |
| `V5` | 空转 = 照抄了原文，必须**重新译**；改短没用（还是英文，下轮照旧被拒）。它的 (c) 档落 `idle_pending`，翻不翻由人定。**先看 `lists/v5-keep-candidates.txt`**：那是「V5 说得翻、作者其实是当署名/代号用」的原文清单，确认保留就把它的**数据行**（严格两列）贴进 `glossary.tsv` 重跑 `validate` —— identity 行一条覆盖全部同名槽，比逐条写 `text:` 省事 |
| `V3` | 超宽，才需要改短 |
| `NBT_LEN` / `CHUNK_SECTORS` | 字节或扇区塞不下，重译没用、只能改短 |
| `H1_LINE` | `reason` 写「在原文中已存在…已放行写回」的**不是失败，不要补** |

`V1` 的换行不守恒只针对**单行载体**（`.lang`、命令串、告示牌单行、物品名）：修正译文里
不许插 `\n`，要分段就用空格 —— 换行在这些载体里不是排版，是另一个字符串。
成书页按折行判、不受这条约束。

**组件载体的译文有两种合法形态**（告示牌一行、物品名、命令里的组件都是组件）：写成投影内层
字符串（`渔网`）或整条组件对象（`{"text":"渔网","italic":false}`）**都接受**，推荐写投影内层。
回填只取内层文本，再拿**原文**的骨架拼回去，所以 `color` / `italic` / `click_event` 这些兄弟
样式字段永远是原文的、不会被译文改坏。写成组件却取不到唯一 `text`（多个 `text`、只有
`translate`）判 `translate:shape`：不拼接、不猜。

**数字守恒（V4）是三级，不是两级**：严格（按序逐位）→ 宽松等价（数字一个没丢，只是
换了汉字读法 / 换了顺序）→ 拒收。宽松成立的**形态类**差异（三位以上数字、一两位数字、
leet、驼峰内数字）降为 warn 并记进报告；**坐标三元组、`#编号`、`code/password/key`
语境**三类永不降级（玩家照着做会出错）。例：`100-meter` → 「百米」放行、`1 of 23` →
「23 个中的第 1 个」放行、`500,000` → 「50 万」放行；`1500 coins` → 「一堆金币」仍拒，
`12106 66 11735` 重排成 `11735 66 12106` 仍拒（传送点会指错）。

**续句并入前一行、本槽置空**：同一载体被切成多槽时（告示牌四行、物品 lore 多段），中文常
比英文短，把后半句并进上一槽、本槽留空比硬拆更像人话。这类**刻意留空**要在条目上标
`"null_slot": "sibling"`（`translation` 写成 `[null]`），`write` 才会落空串。`validate`
只在两种情形放行：上一槽原文没收句、且上一槽已有译文；或上一槽译文已是完整中文句、本槽
原文以小写字母或标点开头。放行凭据由 `validate` 自己补，手工别乱写 —— 没有凭据的 `[null]`
照旧按 `V1` 拒。成书页不适用（页文本是整段重建的）。

同组只有个别槽被拒时，只给那几条追加新行、其余槽别动；整组反复被判拒，通常就是忘了追加
（不追加就会拿旧译文再回填一次）。agent 路线不需要 `--only`：候选判据已覆盖全部未完成状态。
**派工清单还在，就是还没翻完** —— 它在候选为空时才被删除。

## 批次计划与后端选择

批次**由工具算，不由 Agent 拍**：`translate`（默认 agent）把待译体量（组 / 条 / 字符）
折成「每批 8k 字符 / 220 条 / 96 组」的批次，**首选 4 批、必要时 6 批**，并写出
`lists/agent-plan.json`：

| 字段 | 含义 |
| --- | --- |
| `pending` | 待译体量（`groups` / `items` / `chars` / `max_item`） |
| `plan.batches` / `plan.extended` | 实际批数 / 是否超过首选 4 批 |
| `plan.per_batch` | 每批 `groups` / `items` / `chars` / `minutes` |
| `plan.est_translate` / `plan.est_check` | 子代理翻译估算 / 闸门 `check` 单轮估算（按组数：固定项 + 每组系数） |
| `plan.est_total` | **全流程**估算 = 翻译 + 非翻译阶段固定开销（4 分钟，**不含** `check`）+ `est_check` |
| `plan.est_api` | 改走 api 时的**量级**估算（按每批 32 组 / 12 并发 / 单请求 1.5 分钟，同轮去重会让实际更快） |
| `plan.recommend` / `plan.reason` | `agent` 或 `api`；`over_budget` / `over_hard_budget` / `over_cap` / `infeasible_caps` |
| `plan.api_ready` | 本机是否已配密钥（只判有无，不回显） |
| `dispatch[]` | 每批的指派文件、**绝对**回填路径、体量与耗时 |

流程固定：

1. 读 `lists/agent-plan.json`（小文件，不要读 `entries.json`）。
2. `recommend=agent` ⇒ 直接按 `dispatch` 顺序派；`recommend=api` ⇒ **必须**用
   `AskUserQuestion` 问，数字只能来自这个文件，不许自己估：
   - `api_ready=true`：`API 提速（估 ~plan.est_api 分钟）` / `继续 agent（全流程估 ~Y 分钟）`；
     `est_api` 是**上限侧**量级（重复原文会被同轮去重合成一个请求），文案只说「估 ~X 分钟」，
     不许当承诺 —— 实测 541k 字符 / 4016 组的图按此口径估 20 分钟、实际 6 分钟跑完；
   - `api_ready=false`：`先配密钥再回来` / `继续 agent（全流程估 ~Y 分钟）`，
     **不得**给一个点了就报错的「API 提速」。
3. 选 api ⇒ `translate --backend api`；选「先配密钥」⇒ 停下等人配好再问一次；
   选 agent ⇒ 按批派。
4. **禁止**在 `recommend=api` 时静默直接派 —— 那等于把「单图 ≤20 分钟」的承诺作废。

**`--backend api` 的第一跑会被拦一次，这是正常的**：入口先按内存里的待译量现算一份
`lists/agent-plan.json`（不派工、不发请求、不碰状态机），打印待译组 / 条目数与两条路线
的粘贴命令，然后**退出码 2**。看过数字、确认要走 api，**再跑一次同样的命令**才真发请求。
拦的判据是「计划比 `entries.json` / 术语表新」，所以改过条目（重置、补翻、`--retry-failed`）
之后的第一跑又会拦一次 —— 体量变了，旧估算必然不准，重算一次是应该的。
api 轮结束时若有 `translate_failed`，摘要只给一条下一步：同一命令加 `--retry-failed` 原地补发；
补不齐再交主 Agent 手工补（**不建议换路线派工**：那要重导重排，为几条失败不值当）。
本次实际走的后端记在 `manifest.backend`（`chosen` / `ran_at`），后续阶段只读不改。

**收尾检查点（第二个请示点）**：上面四步只管「首翻派工」。`validate` 之后还有一段真正的
长尾 —— 逐条看拒收、补 `overrides.tsv`、重翻、再验收。它一旦过阈值，`validate` 的收尾摘要
与 `report.md` 的验收段都会印一句 `收尾闭环：N 条待人工裁决 ⇒ … ≈ M 分钟（估算）`：

- 看到这一句，**必须**用 `AskUserQuestion` 问：`人工裁决（估 ~M 分钟）` / `重翻` / `继续`；
- `M` 只能用那一句里给的数，**不许自己估**（估算口径是 `agentplan.finishing_min()`：
  固定 3 分钟 + 每条 0.06 分钟）；
- 那句是**告警不是判据**：它不改变任何条目的状态、不影响 `ok`，别拿它当验收结论；
- 阈值是 `max(50, 本轮判定条数 × 10%)`，所以小图不会天天喊。

批数 / 每批体量 / 吞吐量 / 预算都可调，**改配置不改代码**（`agent_plan` 对象）：

```json
{"agent_plan": {"max_batches": 6, "max_batches_cap": 8}}
```

写进 `config.local.json` 只覆盖写到的子键，其余沿用 `config.default.json`；子键全表见
`references/config.md`。`plan.tuning` 里记着本次实际生效的那一套数。

## 配置

`--backend api` 需要密钥：写 `<skill 根>/config.local.json`（只允许 `api_key` / `base_url` /
`proxy` / 可选 `concurrency` / 可选 `agent_plan`），缺 key 会明确报错并终止；该文件
**不随 skill 分发**。**默认的 agent 路线不校验密钥、不联网**，没有密钥也能全程跑完。
其余参数（模型、批次大小、超时、重试次数、提示词版本、派工批数）改
`<skill 根>/config.default.json`，不要改代码。逐键说明、环境变量优先级、`concurrency` /
`max_groups_per_batch` / `agent_plan` 的取舍见 `references/config.md`。

## 产物目录

产物全部写在 `--work` 指定的根下，每个输入路径一个 `<图名>_<hash>` 子目录。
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
  lists/agent-plan.json    派工计划（仅 agent 后端）：dispatch[] 本轮新批 / inflight[] 在途批 / last_batch 批号水位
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
  rejects.json              拒收记录（`uid` 恒为数组，`scope` 区分 entry / group）
  replay.txt                未完成组：一行一个 uid
  其余派生（不要手改）：entries.json / manifest.json / stats.json /
    stats.<阶段>.jsonl / fingerprint.json / cache.sqlite / report.md
```

`lists/` 下每份清单的首行是 `# scope: …`（条目级 / 组级、判决 / 待办）—— 文件名看不出
这一层，读清单先看那一行。要回答「这几百条分别是什么、该翻还是该留」看 `decisions.tsv`：
它逐条列出 `unsupported` / `idle_pending` / `rejected` 并给处置建议，`todo` /
`translate_failed` 只在表头计数（待补翻，清单见 `replay.txt`）。原文里的换行 / Tab 按
`\n` / `\t` 两字符写，一行一条，不会把 TSV 撑断。

**真正不能删的只有六件**：`glossary.tsv`、`overrides.tsv`、`structural.tsv`、
`lists/keep-candidates.tsv`（人工填的`裁决`）、`lists/audit_allow.txt`、
`lists/agent-translations.jsonl`（它是输入不是产出）—— 外加
`lists/agent-dispatch/*.translated.jsonl`（同样是写进去的译文）。其余全是派生，删了下次跑到相应阶段会重建；
`agent-batches` / `agent-plan` / `agent-system` / `agent-dispatch/*.md` 每次整文件重写，
没有待译组时一并删除；**`translate --backend api` 启动时也会先清掉它们**（清单还在就
等于说「还没翻完」，会让人对着已被 api 取代的清单反复派工）。
逐文件的语义与写入方见 `references/artifacts.md`。

## 本图专用命令族（`structural.tsv`）

模组注入的命令族（`metfunction` 这类）不在原版命令表里，按表外前缀会把闸门 1 / 2 卡死。
别改代码、也别改全局 `config.default.json`，在本图的产物目录写一行声明：

```
./.mc-l10n/<图名>_<hash>/structural.tsv
metfunction
# `#` 起头是注释行；一行一个首词，重复自动去重
```

- **先建文件，再跑 `scan`**：四个入口（`scan` / `check` / `write` / `translate`）都读它，
  但 `scan` 决定的 census 与条目表已经定型，声明晚建就得重跑 `scan`。
- 只在**确实没有玩家可见文本**时写。族内真有文本却写进声明，等于把漏翻洗成正常 ——
  那不是修复，是把缺口藏起来（闸门 2 的报错文案里也是这句）。
- 词形：小写字母 / 数字 / `_` / `-` / `.` / `:`；带空格或参数的行会**报错并给行号**，
  不会被静默忽略。
- 全局登记表（`registry.py` 的 `COMMAND_FAMILIES`）只收「所有图都成立」的族；
  一张图的特例一律走这个文件。

报告里有三条**互不顶替**的口径，读表时别混：

- `write_axis_written`（write 轴）= 真实字节变更条数，唯一干净的覆盖率；
- `write_axis_noop`（零字节变更）= 写回层实测字节没变的条数，**不是已翻**；
  其中 `write_axis_noop_shape` 是「译文与原文等价」（含空槽清空），加总恒等于
  `written`+`written_noop`；
- `residual`（残留英文）= 译文看着仍是英文、需人工确认；**代号 / 玩家 ID 形状**
  （`DW47:`、`OS37：`、`BT - 30`，判据 `classify.is_codename_shape`）不入列 ——
  它们只做了标点全角化，不是「该翻没翻」；与 `lists/audit_allow.txt` 是两条独立通路。

`verify` 末尾还有一道**残留审计**（`lists/residual-audit.txt`）：它不复用 `entries.json`
的提取结果，而是独立再读一遍源文件，报出「有可见英文、但条目表里没有」的整段漏扫。
判为「该翻」的直接算作不达标；确实不该翻的（专名、缩写、人名）写进 `lists/audit_allow.txt`
人工放行 —— 这是唯一降噪口，每行必须写**三列** `source_file|field_path|原文`（只写路径
会连累同路径在其他文件里的同名文本），第三列可写完整原文、也可写**前缀**（≥32 字符生效）；
写法细节见 `references/artifacts.md`。

五个桶只有 **A 漏扫**（源里有、条目表里根本没有）与 **B 漏写**（有译文却始终没落盘）
计入不达标；**C 白名单**与 **D 已裁决**（`kept` / `skipped` / 原版闸门 / 人工 KEEP）
只列不计；**E 未写成**（`todo` / `idle_pending` / 各类 `rejected`）同样只列不计 ——
它们已经分别被「该翻未翻」与「有效拒收」两道门各挡一次，再算进残留会让
`A + B = 0` 在有任一条拒收时永远不成立，真漏写反而被淹掉。

A 桶里不会出现 `#minecraft:is_fire` / 假玩家名 `#cb_ok` 这类**整串资源标识符**，也不会
出现 `$(finish_command)` 这类**纯宏占位**、或 `minecraft:item/custom/$(model)` 这类
**宏变量 + 资源位置模板** —— 审计侧分别判 `skip:identifier` / `skip:macro`，
与提取侧「本来就不收」是同一个结论，不是漏掉了。明细里同一条路径的多个文本片段会聚合成
一行、行尾标 `×N`（真正逐片段的清单在 `lists/residual-audit.txt`）。

报告摘要另有一行 `agent_ready`：`lists/agent-translations.jsonl` 里**译文已交出、条目仍未
写回**的条数。它不是门、不进达标判定，只说明「差一次 `translate → validate → write`」。

## 退出码

`0` 成功；`1` 阶段判据不通过（缺口、拒收、验收不达标）；`2` 用法 / 配置错误（含缺密钥、
未知配置键、多图未指定、`write` 因「仍有未到终态条目」拒绝写回）。`3` 未使用 ——
八个命令均已实现，不会出现。

`run` 只有六阶段全部通过才返回 0；带 `--only` 的重放按「本次重放集合」判定，
其它组仍存在的待处理项会单列成清单，不影响本次重放的判定结果。

**写回不需要为了空槽加开关**：四槽全空的告示牌面停在 `todo / face:empty-slot` 是正常的
（它们没有原文、也可能是同面长译文的续行槽位），`write` 会把它们单列成「N 条空槽无文本、
不阻断」，照常写回。

## 人工收尾

跑完常有几十条要人工收尾，**agent 在这里只做一件事：写 `overrides.tsv`**。

从 `lists/decisions.tsv` 开始看：它把 `unsupported` / `idle_pending` / `rejected` 逐条列出，
每行带 `建议` 列（补登记 / 改译文重放 / 整串 KEEP）。`unsupported` 那一档例外 —— 它只能
补载体 / 解析器后重扫，KEEP 不改判它。确认整串保留英文时，含换行 / Tab 的原文用
`lists/override-candidates.tsv` 里现成的 `text:` KEEP 行（整段追加进 `overrides.tsv`
即生效），单行原文走下面的 identity 行或 `text:` 行。

术语表里把两列写成同一个词（`Unbound<TAB>Unbound`，即 identity 行）= 人工决定「保留原文」。
条目**整串**等于该术语时，`validate` 会直接改判 `kept`（`why=glossary:keep`），不必再补
`overrides.tsv`；剥掉 `§` 格式码后等值也算（`§bReimagined` 命中 `Reimagined`）。
只写「玩家必须看到英文」的专名 —— 普通名词写成 identity 会让整串条目不翻。
句子里含该词不算 identity，照常翻（但**标题槽**会单独收到该术语，见下）。

**账号名 / URL 里的专名不参与术语判定**：`username:` / `用户名：` / `账号：` / `handle:`
紧邻的串、紧跟 `@` 的名字、`http(s)://` 与 `www.` 之后的路径都算「引用语境」，那里的
英文是标识符不是正文专名（`searching the username: Dream World Team` 不得要求译文出现
「梦境世界」）。正文里的同一专名照常强制定译；同一条里既有正文又有账号时，正文那处仍要译。

**标题槽不例外**：物品名 / 实体名（`carrier=name`）、成书第 0 页（书名页）、告示牌首行、
`title`/`subtitle` 档这类「会被读成标题」的行，`translate` 会把该行原文命中的术语
（`en → zh`，identity 行原样成对）单独放进请求体的 `hints.terms`，提示词规则 6 也点明
「不得因为它是标题就留英文」。这部分只进请求体：不改 `entries.json`、不进 `cache_key`。

`text:<原文>` 这一条最省事：一行命中该原文的**所有载体**（命令侧 / 实体名 / 告示牌一起
生效），不必先跑 scan 抄键；第三列 `ref` 必须逐字等于原文。入口是 `validate` 落的
`lists/idle-pending.tsv`（按原文分组，几十条常常只有十个原文）。

**`text:` 行对已写回的载体只在一种情形下生效**：同原文里已 `written` / `written_noop` 的
条目，**现行译文不含中文**时才会被改判成 `kept` —— 自造词 / 双关（`SHMUG` → `SHMUG!`、
`The {Viewing}` → `{Viewing}`）落盘后仍是英文，「保留英文」与磁盘一致，不产生矛盾。
译文已含中文的一律不翻案（改了状态报告就会与磁盘矛盾），`SKIP` 对已落盘条目更是没有意义。
这类行仍可用，但 `check` 会提示「命中 N 条，其中 M 条已定局」；若命中项**全部**已定局，
该行不起作用、`check` 直接报错并说明是「译文含中文」还是「已终态」。
**别改用「按 uid 写行」来绕**：stable_key 行同样要经 `validate` 的同一条终态判断，
换写法不改变结果。

`overrides.tsv` 的行语法：**`#` 开头的行是注释**（文件头写一句「为什么保留这段英文」不必
另建文件），空行忽略，报错时的行号仍按物理行算；多行原文（ASCII art / 规则书段落）写成
`\n` 两字符（另支持 `\r` / `\t` / `\\`），读侧还原成真字符再逐字比，一行 TSV 因此装得下
整段多行文本。原文本身就含反斜杠时按同一规则写（`\` 写成 `\\`）。**旧表格升级要留意**：
升级前照原样抄下的含反斜杠行，读侧会多解一层 ⇒ 闸门第 6 道报「命中 0 条」，把这一行的
反斜杠加倍即可（除此之外没有别的转义会被误读）。

命中固定跳过位（`LastOutput` 等 scan 阶段已判不翻的槽）不影响判定 —— 那些条目本来就
不翻，闸门不要求它们变成 `override:KEEP`。仍是 `todo` / `translated` 的载体照旧拦住。

**写完不必重扫**：`validate` 入口会按 `overrides.tsv` 就地改判（`KEEP` ⇒ `kept`、
`SKIP` ⇒ `skipped`，清译文），代价是重跑一次 `validate`，不是重解全部 mca。已 `written` /
`written_noop` 的条目里，`SKIP` 一律不改判（译文早就在文件里）；`KEEP` 仅当**现行译文不含
中文**时改判（磁盘上本来就是英文，报告与磁盘一致），译文含中文的不动。
`check` 第 6 道负责把「写了但没命中任何条目」的行拦住。

`overrides.tsv` **按本包重写，不要跨包照搬**：`text:<原文>` 行是拿原文逐字匹配的，
上一版包里的串在这一版常常已经改了（换行、`§` 码、措辞），命中 0 条会被 `check` 第 6 道
拦住。逐条对着本包 `lists/idle-pending.tsv` 与 `rejects.json` 写，别 cp。

改动 `overrides.tsv` 后的跑法是 **`validate` → `check` → 往下走**：`validate` 入口就地改判，
`check` 只读、不替你改条目（先跑 `check` 会看到「尚未生效」）。要撤掉或改写一条已经进了
派工文件的译文，只能往总清单**追加同 uid 的新行**（总清单最后读、同 uid 后写覆盖）；
删掉总清单那一行没用 —— 旧译文还在 `lists/agent-dispatch/batch-<n>.translated.jsonl` 里，
下一轮 `translate` 会把它再回填一次。

改 `glossary.tsv` 后的跑法**反过来：`check` → `validate`**（顺序不能颠倒）。`check` 把术语表
哈希写进 `manifest.glossary_hash`，`validate` 入口逐字比对，不一致直接停下报「术语表在 check
之后被改动」—— 它不会拿旧哈希继续跑，也不会自己重算。补完术语表（含 identity 行）一律先
`check`。

`glossary.tsv` 的行语法与 `overrides.tsv` 一致：**`#` 开头的行是注释**（只认行首，
第二列的 `#` 仍是正文），空行忽略，行号按物理行算。只有注释没有数据行等同于显式空表。
「只加注释」同样会让 `glossary_hash` 变、要求重跑 `check` —— 哈希按文件原始字节算、
不剥注释，这样「表动过」与「键变了」永远一致。

## 保留项裁决（`lists/keep-candidates.tsv`）

`scan` 会顺手把「疑似该保留」的文本列成一张表，**派工之前**就要裁决。它解决的是
「本来就该是英文的串被派出去翻，模型照常译、译回原文，最后在 `validate` 集中变成空转」
这条来回：一次派工 + 一轮裁决 + 两轮闸门，全是可省的。

```
./.mc-l10n/<图名>_<hash>/lists/keep-candidates.tsv
# scope: 条目级 · 裁决（署名 / 品牌 / 罗马数字 / 纯格式串：整串要不要译）
原文<TAB>次数<TAB>原因<TAB>示例<TAB>裁决
Kristoffer Zetterstrand	40	署名语境	lang:painting.minecraft.alban.author
```

- **`裁决` 只允许三个值**：空（未裁决）、`保留`、`照翻`。其它取值 `check` 第 8 道报错并给行号。
- **判据只看形状与键位，不看语义**，`原因` 五种：`署名语境`（书作者 / 画作作者 / 曲目键位，
  或 `Music by X` / `艺人 - 曲目` 形态）、`罗马数字`（`II`～`IX`、`IIII`）、`格式串`（含
  `%s` 之类占位符且剥掉后不足 2 个可读词）、`命令`（`/tick freeze` 这类）、`候选表剔出`
  （被当普通名词剔掉、但自身有大小写的项）。
- **分工**：`glossary.tsv` 管「这一串怎么译」，`overrides.tsv` 管「这一条载体不译」，
  本表管「**这串原文整串要不要译**」—— 判据是整串等值（剥 `§` 码后逐字比），不命中句子里的子串。
- **生效点在 `scan`**：填完`保留`后**必须重跑 `scan`** 才会落成 `kept`（与 `overrides.tsv`
  同一时机）。填了不重扫，第 8 道会拦住并提示「尚未生效」，不会带着它派工。
- **闸门**：还有会被派工的候选没裁决 ⇒ `check` 第 8 道 blocked。已被别的判据定局
  （`kept/shape`、术语表 identity、override）的候选不需要裁决，闸门会单列一条提示。
- **只增不删**：重扫只追加新出现的原文，已有行与已有裁决逐字保留（人工结论不该被重扫抹掉）。
  改判就把该行`裁决`改成 `照翻` 再重扫 —— 不需要删行。
- 判错了的后果只落在「本来能翻的没翻」：`report.md` 的「仍英文分类」里有
  **人工裁决保留（keep:candidate）** 一节，逐条列出来供复核。

改这张表后的跑法是 **`scan` → `check` → 往下走**（不是 `validate → check`，也不是光跑 `check`）。

其余几条（手改 `entries.json` 的四元组写法、`manual:credit` 只给创作者墙、区域编号三种
写法要在术语表钉死）**只适用于用户亲手改产物，agent 不得照做** —— 尤其 `entries.json`，
见上面的禁令。细节见 `references/troubleshooting.md`。

## 已知限制

- 不生成备份、不生成补丁包；只有 `write` 会修改原文件，之前的阶段全部只读。
- 不做自动折行，也不做「超长就地写回」：成书溢出页见上文；告示牌 / 物品名 / 标题类没有
  第二块地方可放，放不下就判超宽，需要更短译文就重翻那一条，不许工具切字符串。
- **`write` 中途失败（文件被占用 / 磁盘错）后不是「重头再来」**：已替换的文件在磁盘上
  已经是中文，重扫会把它们判成固定槽跳过；未替换的文件 `ref` 没变，重扫按 `stable_keys`
  把译文搬回来。恢复路径就是 `scan → check → write`，不必手工改 `fingerprint.json`；
  也别把「半新半旧」的存档拍成新基线 —— 那等于把扫描后的外部改动一起吃掉。
- **写回之后再跑 `check` 不会卡在第 4 道**：`check` 第 4 道闸门按**磁盘现值**做恒等往返，
  但有两个例外必须知道：
  - **`lang_key` 载体一律取 `original`**（不论 `status`）：`en_us` 源文件确实没变，
    写回不会动它，所以按原文模拟才是对的。
  - **`written_noop` 取 `original`**：这类条目零字节变更，按原文模拟恰好等价于
    「什么都没写」—— 行为无害，但别以为它按磁盘现值走。

  其余 `written` 条目（`loc.type != "lang_key"`）才按真实译文重建。所以「写完复核」直接
  `check` 即可，不必重扫 —— 重扫会把源里已经是译文的内容当成新基线。
- **产物由不同版本的扫描器生成时，六阶段一律拒跑**：`manifest.scanner` 是
  `sha256(名字 + revision + registry 键表)` 的前 16 位。它管「覆盖范围」而不是「字段结构」
  （那是 `manifest.schema`）—— 加了新载体键、改了提取判据，旧产物的条目数就不对了，
  在旧覆盖面上继续跑等于少翻一批还不自知。提示里会点名「重跑 scan 不会丢已翻内容」
  （重扫按 `source_file + stable_key` 搬运旧译文）。
- **数据包 JSON 与资源包语言文件都按「包内路径」识别，不区分容器形态**：目录形式
  （`datapacks/<名字>/data/…`、`resourcepacks/<名字>/assets/…`）与 zip 形式
  （`datapacks/<名字>.zip`、`resources.zip`）覆盖范围一致。**但 `assets/**/*.json` 一律
  不按可译文本收** —— 那里的 `subtitle` 是翻译键而不是字面量，按字面量改写会毁掉指向。
- 资源包只补中文缺失的键，不覆盖已有的 `zh_cn`，也不删除任何现有键。**唯一例外**：该值与
  `en_us` 源值逐字相同时必须覆盖 —— 那只是上次「新建模板」留下的英文副本。
- **`uid` 会把「容器内第几格」算进去**（`Items[0]` / `extra[2]` 都算数），否则同一容器里
  两个结构相同的对象路径完全相同、`uid` 撞车、整盘扫描中止。代价：**物品换格会换 `uid`，
  已译内容需重放那一批**；告示牌与命令行条目不受影响。
- **候选表的自动过滤只影响「建议」，不影响闸门**：判断错了照旧可以手工写进 `glossary.tsv`。
- **残留审计对「闭合方括号标签」按 1 个英文词判**（`[Next]` / `[CLICK HERE]` 这类 UI 文案
  必须译，方括号不是「不可翻的标识符」）：A 桶里出现单词方括号标签是漏译，不是误报；
  不闭合的（`[ PVP`）不在放宽形状内。
- **`--work` 指向单图目录时，产物目录名与副本自己的位置无关**：产物根取该目录的**父目录**，
  目录名 `<图名_hash>` 由 `manifest.json` 里记的 `root`（原存档路径）算出来。所以「把
  `.mc-l10n/<图名_hash>` 拷一份到别处当沙盒试跑」不成立 —— 父目录若正好是另一张图的产物根
  （典型：工作区根），写操作会落到**原图的产物目录**上，把它重写一遍。
- **产物目录（`.mc-l10n/<图名_hash>`）不要手工改名、移动，也不要做 `.prev` / `.bak` 备份**：
  路径写进了 `manifest.root` 与 `agent-plan.json`，改名之后 `check` 找的是旧路径、派工单里
  记的是旧目录，两边对不上时报错不会指出「你改过名」。要留底就**复制**到工作区别处，
  别在原地留副本 —— 同一个产物根下的两个目录会被当成「多个图目录」，每次都要 `--map`。
  要试跑就这样摆：副本放独立根下并**保持目录名不变**，`--work <新根>/<图名_hash>`，此时
  产物根 `<新根>`、产物目录正好是副本自身，`manifest.root` 仍指原存档（只读）。
- 一次性交付：验收目标是「该翻未翻 = 0」，不是「没有无法识别的结构」；真有漏网时只补
  登记表并重放相关条目，不重扫整图。
- **认得出的命令族、却一条字面量都没抽到、而独立审计读法能看到可见英文 ⇒ 建 `unsupported`
  条目，闸门 1 当场拦住**（以前是静默跳过，报告却按漏扫点名，两头都不对）。`why` 两档：
  `carrier:unregistered` = 载体键没登记；`carrier:macro-line` = `$` 宏行**内层解析不出来**
  （内层仍是宏 `$$(cmd)` / `$(thecommand)`、内层首词未登记，或可见文本整条挂在宏变量上）。
  两档的出口都只有「补 `registry` / 解析器后重扫」—— `unsupported` 是终态，`overrides.tsv`
  的 KEEP 对它不生效。内层是已登记命令的宏行（`$tellraw` / `$title` / `$execute … run …`）
  已按内层解析：文本照常进条目、`$` 与 `$(…)` 原样写回，明细见 `lists/decisions.tsv`。
- **派工清单按内容去重**（`scan` 打 `primary` / `alias` 标记）：同键别名不进派工单、不占请求，
  primary 落盘时工具按位置把译文抄过去（实测 1168 → 120 组）；派工单里会印
  「本批另有 N 组同键别名」，不需要子代理处理。
- **书页 `extra[i]` 上的悬停提示，整页重写后玩家再也看不到**：条目照建、照翻、照写回（提示
  本身是中文），但那一槽的可见文本已被译文覆盖并清空，页面上没有可悬的位置。这是「整页压成
  一段」写回模型的代价，不是漏扫 —— 想让人看得见只能改回逐槽写回，不在本工具范围内。
  挂在页首组件上的提示不受影响。

## 参考文件（按需读，都在 skill 根的 `references/` 下）

| 文件 | 什么时候读 |
| --- | --- |
| `references/config.md` | 首次配密钥、报「缺少 DASHSCOPE_API_KEY」、调并发或批大小 |
| `references/agent-backend.md` | 走 agent 后端时：计划与清单字段全表、派工文件、摘要口径 |
| `references/artifacts.md` | 判断「这个文件能不能删 / 能不能手改」、白名单怎么写 |
| `references/troubleshooting.md` | 被判据拦住要弄清为什么（词库退档、候选过滤、`clear` 谓词、光影包） |
| `README.md`（skill 根，**不在** `references/`） | 面向**安装者**：安装步骤、版本要求、许可、常见问题。**执行期不要读** —— 它讲「怎么装」，不讲「怎么跑」，里面的操作顺序与本文冲突时以本文为准 |

这几份**不要一次全读**：按上表的触发条件读对应那一份。
