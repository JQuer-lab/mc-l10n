# `--backend agent` 的文件通道细节

> 只在用 `translate`（默认 agent）时读。主流程（两段分工、三步、禁令、批次计划与后端选择、
> 补翻入口、`rejects.json` 的 `rule` 怎么改）在 `SKILL.md` 里，不重复。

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
  同号永不用于不同内容（2026-12-05 I-14：重导重排批号会让在途成员写错槽）。
  水位另有 `lists/agent-dispatch/.last_batch` 兜底 —— 无待译组时计划文件会删，
  水位不能跟着丢。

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

理由是一条实测事故（12-05 I-14）：三个成员在跑，主 Agent 回填了第一批就重导，旧实现
按剩余组重切批、清空目录重写，批数从 6 变 3，`batch-4.md` / `batch-5.md` 消失，
两个在途成员按旧指令去读，读到的是别的组、或者干脆读不到。

## 指派文件 `lists/agent-dispatch/batch-<n>.md`

每批一份，由 `translate` 写、**整份**交给当前这个具名子代理：

**卡片与成员的关系**（框架事实，12-05 I-15 / I-17）：一次 `Agent` 调用登记一个 task，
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
  复述进度、判断要不要中途问用户都靠这两行。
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
  `lists/agent-ignored.tsv` 而**不落槽**（12-05 I-16：错位会让 `in the Nether` 拿到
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
