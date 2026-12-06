# 八个命令：开关、位置参数与执行者分工

> 命令名与一句作用在 `SKILL.md` 的速查表里；本页是开关细则、边界条件与两段执行者分工，
> 拿不准某个开关该不该加时读这里。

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
