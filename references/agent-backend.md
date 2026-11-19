# `--backend agent` 的文件通道细节

> 只在用 `translate --backend agent` 时读。主流程（两段分工、三步、禁令、补翻入口、
> `rejects.json` 的 `rule` 怎么改）在 `SKILL.md` 的「`translate` 的两个后端」里，不重复。

## 派工清单 `lists/agent-batches.jsonl` 的落盘形态

**整文件重写，不是追加** —— 每一次都必须完全取代上一轮，否则旧组会变成幽灵。

- **第 1 行是 meta**：`{meta: 1, system_file, dispatch_files, expected: {groups, items, lines}, line_max, note?, long_lines?}`
  - `expected` 的语义是**本文件合计**（逻辑组数 / 条目数 / 物理行数），不是每批；
  - `dispatch_files` 是逐批指派文件的相对路径（见下一节）；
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

`AGENT_GROUPS_PER_BATCH`（120）/ `AGENT_MAX_BATCHES`（4）/ `AGENT_LINE_MAX`（1800）都是
`translate.py` 里的代码常量，**不在配置文件里**；一批吞不下时改这几个数。

## 什么时候删除 / 重写

清单只在**候选为空**时删除并提示「派工清单已删除（无待译组）」，`agent-system.txt` 与
`agent-dispatch/*.md` 同时删；还有待译组就整文件重写。

## 指派文件 `lists/agent-dispatch/batch-<n>.md`

每批一份，由 `translate` 写、**整份**交给一个子代理：

- 文首是模板（角色 / 禁令 / 本批数量 / 回填路径 / 行格式）。模板住在 `translate.py` 的
  `_DISPATCH_TEMPLATE`，与 `SYSTEM_PROMPT` 同受 `PROMPT_VERSION` 管，**`SKILL.md` 不抄**。
- 「翻译规则」一节**原样内嵌**系统提示（含术语表），子代理不必再读 `agent-system.txt`。
- 「条目」一节把本批 groups 按 `indent=2` 展开：合并清单压 1800 字符是为了躲读取侧截断，
  这里不压 —— 整本书那种组一行就是几 KB，压不住；缩进展开后每行都短，截不动。
- 回填口是同目录的 `batch-<n>.translated.jsonl`，一次 `translate` 会把**总清单 + 目录内
  全部 `*.translated.jsonl`** 合并读入：先按文件名读目录内全部 `*.translated.jsonl`，
  最后读总清单，**同一 uid 总清单优先**（它是主 Agent 的修正层），坏行报错带文件名。

## api 侧的同轮去重（反向对照，别和 agent 混）

缓存键相同的组只发一次请求（键含原文、载体、宽度预算、上下文、提示词版本、模型、术语表），
其余（同键别名）按槽位抄 primary 的译文；完成后打印「提示: 同轮去重：…」—— 那是复用，不是漏翻。
**`--backend agent` 不做这个去重**：内容相同的重复组各占一条、被各翻一遍，回填不会错
（别名按槽位照抄 primary），只是工作量约翻倍。

## 摘要的三个口径

`候选组` 是本轮参与判定的组数，`已回填` 是本次校验通过并回填的条数，`待译组` 是
「组内还有 uid 没译文」的组数。**「导出批」不为 0 就说明还没翻完** —— 退出码 0
只表示这一轮本身没失败，不表示全图翻完了。
