# 收尾：报告口径、人工裁决与本图命令族

> `verify` 之后要读报告、写 `overrides.tsv`、裁决保留项、声明本图命令族时读本页。
> 本页只写「怎么做」；为什么这样判见各节里引用的源码常量与 `references/limits.md`。

## 一、读报告的三条口径与残留审计五桶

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

## 二、人工收尾

跑完常有几十条要人工收尾，**agent 在这里只做一件事：写 `overrides.tsv`**。

这些收尾裁决（补登记 / 改译文重放 / 整串 KEEP / 术语定稿）**由执行者按判据自己判，不问用户**，
判完在回复里回报结论即可。只有三类要问：预算与后端、要动 skill 本体或写回半成品存档的授权、
`--allow-pending` 这类不可逆取舍 —— 清单见 `references/agent-backend.md` 的「什么时候问用户」。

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

## 三、保留项裁决（`lists/keep-candidates.tsv`）

`scan` 会顺手把「疑似该保留」的文本列成一张表，**派工之前**就要裁决。它解决的是
「本来就该是英文的串被派出去翻，模型照常译、译回原文，最后在 `validate` 集中变成空转」
这条来回：一次派工 + 一轮裁决 + 两轮闸门，全是可省的。

裁决**自己判**：按下面的形状 / 键位判据逐行填，不逐条问用户；填完在回复里说清「保留了几条、
照翻了几条」。判不准的先填`照翻`（多翻一条的代价是它下轮可能被判 V5 空转，少翻一条的代价
是玩家看到英文），别把整张表挂在那里等答复。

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
见 `SKILL.md` 的硬规则 5（Agent 不碰条目表）。细节见 `references/troubleshooting.md`。

## 四、本图专用命令族（`structural.tsv`）

模组注入的命令族（`metfunction` 这类）不在原版命令表里，按表外前缀会把闸门 1 / 2 卡死。
别改代码、也别改全局 `config.default.json`，在本图的产物目录写一行声明：

```
./.mc-l10n/<图名>_<hash>/structural.tsv
metfunction
# `#` 起头是注释行；一行一个首词，重复自动去重
```

- **先建文件，再跑 `scan`**：四个入口（`scan` / `check` / `write` / `translate`）都读它，
  但 `scan` 决定的 census 与条目表已经定型，声明晚建就得重跑 `scan`。晚建的声明会被
  `check` / `translate` **直接拒跑**并给可粘贴的重扫命令（不会静默按新声明继续）。
- 已在命令族表里登记为 `pattern` / `component` 的首词**不能**写进这里：登记表优先于声明，
  写了判定一点不变 —— 这类行会**报错并给行号**（已登记为 `structural` 的词不报错，两者同结论）。
- 只在**确实没有玩家可见文本**时写。族内真有文本却写进声明，等于把漏翻洗成正常 ——
  那不是修复，是把缺口藏起来（闸门 2 的报错文案里也是这句）。
- 词形：小写字母 / 数字 / `_` / `-` / `.` / `:`；带空格或参数的行会**报错并给行号**，
  不会被静默忽略。
- 全局登记表（`registry.py` 的 `COMMAND_FAMILIES`）只收「所有图都成立」的族；
  一张图的特例一律走这个文件。
