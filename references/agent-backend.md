# `--backend agent` 的文件通道细节

> 只在用 `translate` 时读。**主流程在本文末尾两节**（`translate` 的两个后端、批次计划与
> 后端选择）：两段执行者分工、三步、禁令、补翻入口、`rejects.json` 的 `rule` 怎么改都在那里；
> 前面的章节是文件通道与字段全表（`agent-plan.json` / 派工单 / 回填校验 / 摘要口径）。

## 派工计划 `lists/agent-plan.json`

主 Agent **只读这一份**就够（不必碰 160 MB 的 `entries.json`）。整文件重写，无待译组时删掉。

```json
{
  "pending": {"groups": 205, "items": 817, "chars": 43000, "max_item": 120},
  "plan": {
    "planned_batches": 6, "batches": 6, "extended": true, "over_cap": false,
    "caps": {"chars": 7167, "items": 137, "groups": 35},
    "per_batch": [{"batch": 1, "groups": 35, "items": 137, "chars": 7000, "minutes": 3.6, "oversize": false}],
    "est_translate": 22.5, "est_check": 0.6, "est_total": 27.1, "est_api": 20.5,
    "budget_min": 15, "hard_budget_min": 20,
    "recommend": "api", "reason": "over_hard_budget", "api_ready": true,
    "tuning": {"target_chars": 8000, "max_batches": 4, "max_batches_cap": 6}
  },
  "plan_epoch": "2026-12-05 11:20:31",
  "produced_by": "agent-export",
  "last_batch": 6,
  "inflight": [{"batch": 4, "md": "E:/…/lists/agent-dispatch/batch-4.md",
                "target": "E:/…/lists/agent-dispatch/batch-4.translated.jsonl"}],
  "dispatch": [{"batch": 7, "md": "lists/agent-dispatch/batch-7.md",
                "target": "E:/…/lists/agent-dispatch/batch-7.translated.jsonl",
                "groups": 35, "items": 137, "chars": 7000, "minutes": 3.6}]
}
```

- `dispatch[]` 只列**本轮新分配**的批；`inflight[]` 是上一轮派出去、同号
  `*.translated.jsonl` 还没出现的批（**绝对路径**）—— 等它回来，别重发。
- `last_batch` 是批号水位，下一轮从 `max(last_batch, 目录里最大批号) + 1` 起编；
  同号永不用于不同内容（重导重排批号会让在途成员写错槽）。
  水位另有 `lists/agent-dispatch/.last_batch` 兜底 —— 无待译组时计划文件会删，
  水位不能跟着丢。
- `produced_by` 记这份计划是谁写的：`agent-export`（`translate` 导出派工单）或
  `api-preflight`（`translate --backend api` 的预算前置）。`--backend api` 首跑只认后者 ——
  导出过派工单不等于「人已经看过这一轮的成本」，拿它放行等于跳过预算前置。

- `batches` 是**实际装箱**结果（可能大于 `planned_batches`：贪心装箱且同一 `group_id`
  的两片不能同批）；`over_cap` 在 `batches > max_batches_cap` 时为真。
- `est_total = est_translate + stage_overhead_min + est_check`：`stage_overhead_min` 是
  scan / validate / write / verify 与拒收修补的固定预留（默认 4 分钟，**不含** `check`）；
  `est_check` 是闸门按组数的估算（固定 0.4 分钟 + 每组 0.00006 分钟）。闸门必须单列：
  万级组的图光 `check` 就可能吃掉十几分钟，混进 4 分钟会把「全流程 15 分钟」说成真的。
- `est_api` 是改走 api 的**量级**估算：`ceil(ceil(组数/32)/12) × 1.5 + 4`。它是上限侧
  （重复原文会被同轮去重合成一个请求），只能写成「估 ~X 分钟」；实测 541k 字符 / 4016 组
  的图按此口径 20.5 分钟、实际 6 分钟跑完。
- `reason` 的取值：`over_budget`（>15 分钟）/ `over_hard_budget`（>20 分钟）/
  `over_cap`（批数超上限）/ `infeasible_caps`（单条原文就超硬上限），多个用 `;` 连接。
- `api_ready` 只表示「本机配了非空 api_key」，**不回显值**；为假时不要给「API 提速」选项。

## 派工清单 `lists/agent-batches.jsonl` 的落盘形态

**整文件重写，不是追加** —— 每一次都必须完全取代上一轮，否则旧组会变成幽灵。

- **第 1 行是 meta**：`{meta: 1, system_file, dispatch_files, plan_file, expected: {groups, items, lines}, line_max, note?, long_lines?}`
  - `expected` 的语义是**本文件合计**（逻辑组数 / 条目数 / 物理行数），不是每批；
  - `dispatch_files` 是逐批指派文件的相对路径（见下一节）；`plan_file` 指向 `agent-plan.json`；
  - `system` **不在这一行**：提示词自身 2000+ 字符，JSON 转义后塞进一行会被读取侧
    （Read 工具 2000 字符截断）砍掉，砍掉的正是译风规则。它整段落在 `lists/agent-system.txt`，
    meta 只用 `system_file` 指过去；
  - `note` 原本是**批级**的（本批有没有 `hints.context` / `ui_label`），一行一组后无处安放；
    两条都是全局性措辞（「`hints.context` 只用于理解」「`ui_label` 要译」），取并集放 meta
    不影响任何一组的判读。
- **之后每行一组**：`{batch, group_id, items[, slots, face_text, line_budget]}`。
  整组超过 `AGENT_LINE_MAX`（1800）时按 `items` 边界拆成多行，每片带 `part` / `parts`，
  **每片都带组级字段**（读一行就知道整面长什么样）。
  组行直接展开 `build_body()` 里 user 消息的 `groups[i]`，所以天然**不含**
  `source_file` / `field_path` / `ref` / `status` —— 主 Agent 只看这一份，不看 `entries.json`。
- **任何一行都不超过 `line_max`（1800）**，唯一例外是 meta 的 `long_lines`（1-based 物理行号，
  含 meta 行）：那是「单条文本自身就超限」，读的时候必须**整段读**，不许按行截断读。

批数 / 每批体量 / 吞吐 / 预算**都在配置里**（`agent_plan` 对象，见 `references/config.md`），
不再有「120 组一批 × 最多 4 批」这种代码常量。要调就改 `config.local.json`：

```json
{"agent_plan": {"max_batches": 6, "max_batches_cap": 8}}
```

`AGENT_LINE_MAX`（1800）仍是代码常量 —— 它对应的是 Read 工具的截断长度，不是可调参数。

## 什么时候删除 / 重写

清单只在**候选为空**时删除并提示「派工清单已删除（无待译组）」，`agent-system.txt` 与
`agent-plan.json` 同时删；还有待译组就整文件重写。

**指派文件不跟着删、也不整目录重写**：派新单之前先做一次 housekeeping ——

- 同号 `batch-<n>.translated.jsonl` 存在 ⇒ 这批已经回来了，把 `batch-<n>.md` 移进
  `lists/agent-dispatch/archive/<时间戳>/`（留底可查，不占批号）；
- 不存在 ⇒ **在途**：一个字节都不动，只把批号与绝对路径记进 `inflight[]`。

理由是一条实测事故：三个成员在跑，主 Agent 回填了第一批就重导，旧实现
按剩余组重切批、清空目录重写，批数从 6 变 3，`batch-4.md` / `batch-5.md` 消失，
两个在途成员按旧指令去读，读到的是别的组、或者干脆读不到。

## 指派文件 `lists/agent-dispatch/batch-<n>.md`

每批一份，由 `translate` 写、**整份**交给当前这个具名子代理：

**卡片与成员的关系**（框架事实）：一次 `Agent` 调用登记一个 task，
界面上就是**一张独立卡片**；用同一个 `name` + `resume` 续跑，成员身份与上下文是同一个，
但卡片会再开一张。所以「每批一张卡」是展示层的结果，既不等于并行、也不等于换人；
真正的判据是**调用是否串行**与**`agent_id` 是否同一个**。同名冲突时框架加 `-2` / `-3`
后缀（避让），那不是新成员。成员**结束后**再发消息不会有回填，还会收到重复完成通知 ——
要续跑就 `resume` 重新派。

- 文首是模板（角色 / 本批数量 / 体量 / 耗时估算 / 禁令 / 回填路径 / 行格式）。模板住在
  `translate.py` 的 `_DISPATCH_TEMPLATE`，与 `SYSTEM_PROMPT` 同受 `PROMPT_VERSION` 管，
  **`SKILL.md` 不抄**。首行固定是 `# mc-l10n 派工 · 第 n 批（本轮 k / N）`（n 是全局
  单调批号、k/N 是本轮次序），第二行固定是
  `本批 X 组 / Y 条 / Z 字符 ｜ 估 ~m 分钟 ｜ 术语快照 <hash12> ｜ 提示词版本`：主 Agent
  复述进度都靠这两行（要不要问用户见「什么时候问用户」那节，只有三类）。
- 「翻译规则」一节**原样内嵌**系统提示（含术语表），子代理不必再读 `agent-system.txt`。
- 「条目」一节是**组头一行 + 一条一行**（不再整组 `indent=2`）：组头带 `group_id` /
  `slots` / `face_text` / `line_budget` / `hints`，随后 `"items":[`、逐条紧凑 JSON、
  最后 `]}` 收尾 —— 整块仍是**合法 JSON**，可整块解析也可按行读。
  组内 `hints` 全同时上提到组头（实测：逐条重复同一份 `{"width":"book",…}` 是体积
  第一大来源，整图 4.3 MB → 2.4 MB，最大单份 113 KB → 57 KB）；只要有一条不同就不上提，
  各条自带自己的 `hints`。单条紧凑形态超过 `DISPATCH_ITEM_LINE_MAX`（1500）时那一条退回
  `indent=2` 多行，保证任何一行都短于读取侧 2000 字符的截断线（截断 = 静默丢原文）。
- 回填口写成**绝对路径**（`<产物目录>/lists/agent-dispatch/batch-<n>.translated.jsonl`）：
  子代理的工作目录不一定是产物目录，相对路径要它自己猜基准，猜错就是「文件写在别处、
  下一轮全判没翻」。
- **每条带 `n`（本批内跨组连续，1 起）**，写在 `uid` 前面。回填行照抄 `n` 与 `uid`，
  两者必须属于同一条原文；工具先按 `n` 定位、再核 `uid`，对不上就整行记进
  `lists/agent-ignored.tsv` 而**不落槽**（错位会让 `in the Nether` 拿到
  「做关卡」的译文）。整批都不带 `n` 的旧格式仍按 uid 收；同批混用按严格模式处理。
- 一次 `translate` 会把**总清单 + 目录内全部 `*.translated.jsonl`** 合并读入：先按文件名读
  目录内全部 `*.translated.jsonl`，最后读总清单，**同一 uid 总清单优先**（它是主 Agent 的
  修正层），坏行报错带文件名。

## 同键去重（两条后端一致）

缓存键相同的组**只翻一次**（键含原文、载体、宽度预算、上下文、提示词版本、模型、术语表）。

- **api**：同轮现场算键，键相同的组只发一次请求，其余按槽位抄 primary 的译文；
  完成后打印「提示: 同轮去重：…」。
- **agent**：`scan` 末尾已把 `primary` / `alias` 写进 `entries.json`，`translate` 进批前
  就把别名组挑走 —— 派工单里只有 primary，别名不占请求、不占条目。primary 落盘时
  （真实译文或缓存命中）工具按**位置**把译文抄给别名组，不需要子代理参与。
  派工单头部会印「本批另有 N 组同键别名」，是告知而非任务。

两条路都是**复用**，不是漏翻。实测：1168 个候选组 → 120 组进批、1048 组别名。

## 摘要的三个口径

`候选组` 是本轮参与判定的组数，`已回填` 是本次校验通过并回填的条数，`待译组` 是
「组内还有 uid 没译文」的组数。**「导出批」不为 0 就说明还没翻完** —— 退出码 0
只表示这一轮本身没失败，不表示全图翻完了。

## 术语快照不一致时的处置

派工单页首与 `lists/agent-system.txt` 页首都印 `术语快照 <glossary_hash 前 12 位> ·
提示词 vN`，`agent-plan.json` 记完整哈希。下一轮 `translate` 若发现「派工时的快照 ≠
当前 `manifest.glossary_hash`」：

1. 同号的 `batch-<n>.translated.jsonl` 一律**弃用**（改后缀 `.stale` 留档，不删），
   同号派工单移进 `archive/<时间戳>/`（它的回填口已废，留着只会被算成在途）；
2. 按新术语表**重新导出**（批号继续往后编），摘要在最前面写明两边的哈希；
3. `lists/agent-ignored.tsv` 里每一份弃用文件留一行 `术语快照已变（派工 …），整份弃用`。

为什么不在 `translate` 里直接报错：恢复动作本身就是「重跑 `check` → 再跑 `translate`
重新导出」，报错会把这条恢复路堵死（重跑必然再报）。弃用的代价是多派一轮，换掉的是
「同一个词两种译名、事后无从判定」。

**残余风险（记录在案）**：仍在工作的成员若在这轮之后才写回原文件名，那份旧术语译文会被
下一轮正常读取（此时无法再凭哈希区分）。发现同一术语两种译名时，按
`lists/agent-ignored.tsv` 与 `lists/agent-dispatch/*.translated.jsonl.stale` 追查。

---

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
| `V5` | 空转 = 照抄了原文，必须**重新译**；改短没用（还是英文，下轮照旧被拒）。它的 (c) 档落 `idle_pending`，翻不翻由人定。**先判形态再看候选表**：① 原文是整条组件字面量（`{` / `[` 开头）⇒ 结构问题，不是「该保留」，候选表里**已经不含**这类（表头只写条数），别去贴术语表；整条组件现在按内层文本下发（多段也拆得开），还翻不动的已经落到 `lists/projection-defect.tsv`（工具缺陷，**重发零收益**，见报告「工具缺陷」段）；② 正文句子 ⇒ 就是该翻未翻，重译；③ 只有看起来像署名 / 代号（`SHMUG ROOT GEAR`、`---By; El stulio--`）才看 `lists/v5-keep-candidates.txt`，确认保留就把它的**数据行**（严格两列）贴进 `glossary.tsv` 重跑 `validate` —— identity 行一条覆盖全部同名槽，比逐条写 `text:` 省事 |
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

### 什么时候问用户（只有三类）

**只有下面三类**要 `AskUserQuestion`，其余一律自己按规则判，并在回复里回报结论：

| 类 | 判据 | 为什么必须问 |
| --- | --- | --- |
| 预算与后端 | 工具算出走 api 或全流程超预算（`plan.recommend` / 收尾闭环那句） | 花的是用户的钱与时间，口径由用户定 |
| 授权 | 要动 skill 本体、要写回半成品存档（`--allow-pending`） | 动作越出「汉化这一张图」的范围，且不可逆 |
| 不可逆取舍 | `--allow-pending` 放行后那些条目补不回来 | 写回后源已是中文，重扫把中文当基线 |

**不许问的**（问了自己判就行）：术语怎么定（按候选表与语境定稿）、拒收怎么处置（按 `rule`
对照表走）、保留项裁决（`lists/keep-candidates.tsv` 填`保留` / `照翻`）、成书组件页怎么写回
（写回规则已定）、要不要分步跑、要不要现在开始。**「工具没印提示」本身就是「不需要问」的证据**
—— 判据在工具里，不在印象里。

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
补不齐再交主 Agent 手工补。**换不换路线按判据，不按习惯**：同一原文同一原因连续 2 轮没动 ⇒
换路线（改载体 / 手工写回）或交人工，继续重发零收益；只失败一次、或换了原因再失败 ⇒ 照常重发
（那说明上一轮确实动了）。判据由工具执行：同因失败到上限的条目 `translate` 直接不派发，
明细落 `lists/stalled.tsv`，报告失败态段也点一行 —— **别把它们再塞回批次**，重发只会得到同一份回包。
本次实际走的后端记在 `manifest.backend`（`chosen` / `ran_at`），后续阶段只读不改。

**收尾检查点（第二个请示点）**：上面四步只管「首翻派工」。`validate` 之后还有一段真正的
长尾 —— 逐条看拒收、补 `overrides.tsv`、重翻、再验收。它一旦过阈值，`validate` 的收尾摘要
与 `report.md` 的验收段都会印一句 `收尾闭环：N 条待人工裁决 ⇒ … ≈ M 分钟（估算）`：

- **工具印了这句才问，没印就是不需要问**：判据在工具里，不靠印象估；
- 看到这一句，用 `AskUserQuestion` 问：`人工裁决（估 ~M 分钟）` / `重翻` / `继续`；
- `M` 只能用那一句里给的数，**不许自己估**（估算口径是 `agentplan.finishing_min()`：
  固定 3 分钟 + 每条 0.06 分钟）；
- 那句是**告警不是判据**：它不改变任何条目的状态、不影响 `ok`，别拿它当验收结论；
- 阈值按**分钟**判：估算超过 8 分钟（≈84 条）就印，不按「本轮判定条数的占比」——
  占比会随图变大而变宽，大图恰恰是长尾最痛的地方，越该报越报不出来。

批数 / 每批体量 / 吞吐量 / 预算都可调，**改配置不改代码**（`agent_plan` 对象）：

```json
{"agent_plan": {"max_batches": 6, "max_batches_cap": 8}}
```

写进 `config.local.json` 只覆盖写到的子键，其余沿用 `config.default.json`；子键全表见
`references/config.md`。`plan.tuning` 里记着本次实际生效的那一套数。
