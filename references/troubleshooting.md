# 排障：已知限制的机制解释 + 收尾人工干预

> 只在两种情况读：① 被判据拦住、想弄清「为什么这么判 / 是不是误报」；
> ② 用户要亲手改产物（`entries.json` 的禁令见 `SKILL.md` 硬规则 5）。
> 决策级结论（超宽只能重翻、`write` 中途失败怎么恢复、`uid` 含容器格位、资源包唯一例外等）
> 在 `references/limits.md`；收尾的操作口径（`overrides.tsv` 写法、保留项裁决）在
> `references/keep-decisions.md`，两处都不重复。

## 一、机制类

### 词库档位退档

`data/snap/` 只有 `1.21.11` / `26.3` 两档时，`26.1.2` 会退到 `1.21.11`。报告抬头
「版本：26.1.2 / post-1.21.5（…；词库档位 1.21.11）」里的档位就是**实际用的那一档**，
与版本不一致只说明退过档，不是故障 —— 只影响「原版闸门」能认出多少官方译文
（退档 ⇒ 少认几条 ⇒ 多翻几条），不影响结构解析与写回。`--mcver` 可以强制指定档位，
但它同时把版本串改成该值，只在该版本确实是目标版本时用。

### 候选表自动过滤（只影响「建议」，不影响闸门）

`glossary.candidates.tsv` 里被剔掉的词（小写形态在语料里出现过、或 ≥80% 出现在 `X's` 之后）
明细在 `glossary.candidates.filtered.tsv`，判断错了照旧可以手工写进 `glossary.tsv` ——
冻结表是人写的输入，工具不会据此拒翻。单个候选最长 **5 个词**（再长的名字仍会被切，
属已知边界），小写虚词（`of` / `the`）不穿透。

**两个坑**：

1. **重扫后候选表不再是 0 字节**：`candidates()` 原先只吃 `status == "todo"`，而重扫会把
   `written` / `accepted` 的译文搬回来、`todo` 归零 ⇒ 候选表与 filtered 表双双变成空文件，
   等于把「这图有哪些专名」这份人工输入抹掉。现在 `todo` 全空时回退全量原文
   （`original` 与是否已写回无关）。
2. **低频候选不再彻底消失**：主表门槛（非句首 + ≥3 句）不动，只出现 1–2 句的大写词以
   `reason = rare:<句数>` 落到 filtered 表 —— 人名只出现一次也是线索，只是不该进主表。

### 残留审计的「方括号标签」判法

对**闭合方括号标签**按 1 个英文词判（`[Next]` / `[ Rounds ]` / `[CLICK HERE]` 这类 UI 文案
必须译，方括号不是「不可翻的标识符」）：其它文本仍是「≥2 个词」，单个英文专名 /
缩写照旧交人工。所以 A 桶里会**正常出现**单词方括号标签 —— 那是漏译，不是误报；不译的就写进
`lists/audit_allow.txt`。不闭合的（`[ PVP` 这种被拆成多片的标签首段）不在放宽形状内。

### 命令谓词与物品端只有单侧可比

`clear @p minecraft:glass_bottle[minecraft:lore=[…]]` 这类谓词与物品端的 `lore` 是两处独立
文本，`validate` 会要求两边同译法；但若物品是**战利品表 / 客户端动态生成**的（全图找不到
同原文的物品端条目），工具无从比较，只能保留单侧判据。遇到「条件不触发 / 物品不消失」
先怀疑这一条。

### 大图 `validate` 一批批报 `translate:shape` 时先看组件形态

组件载体（告示牌一行、物品名、命令里的组件）的译文允许两种写法：投影内层字符串，或整条
组件对象。两者都能回填，**推荐投影内层**。若一批里连续出现 `translate:shape`，多半是回填的
组件里有多个 `text`、或只有 `translate` 键 —— 工具不拼接也不猜，只能重译那几条。
先抽两三条看 `rejects.json` 的 `reason`，确认是形态问题再决定重译，别急着整批重跑。

### 改完术语表顺序固定为 `check` → `validate`

`check` 把术语表哈希写进 `manifest.glossary_hash`；`validate` 入口逐字比对，不一致直接报
「术语表在 check 之后被改动」并停下。补 identity 行、加定译、修错别字都属于改术语表 ——
**每次都要先 `check`**，否则 `validate` 只会拦住你，不会替你把哈希刷新。

### 认得出的命令却没抽出字面量 ⇒ `unsupported`（不是漏扫）

命令被认出（首词已登记），但静态解析一条字面量都没抽到、独立审计读法又确实看到可见英文 ⇒
建一条 `status = unsupported`、`loc = null` 的条目，**闸门 1 会当场拦住**。`why` 分两档，
处置完全不同：

- `carrier:unregistered`：载体键没登记（作者自造的参数键 `greeting:"…"`，或新的对话键如
  `line1` / `line2`）—— 补 `registry` 的载体表后**重扫**。
- `carrier:macro-line`：`$` 宏行**内层解析不出来** —— 内层仍是宏（`$$(cmd)` /
  `$(thecommand)`）、内层首词未登记，或这条可见文本整条挂在宏变量上（`{text:"$(x)"}`）。
  内层是已登记命令的宏行（`$tellraw` / `$title` / `$execute … run tellraw …`）已按内层
  命令解析，文本照常进条目、`$` 原样写回，落不到这一档。剩下的这几条只能等解析器支持；
  逐条明细在 `lists/decisions.tsv`。

**`overrides.tsv` 的 KEEP 清不掉它**：`unsupported` 是终态（`validate._apply_overrides()`
的 `_OVERRIDE_TERMINAL` 里有它），写了只会得到一句「命中已终态条目」，闸门 1 照旧卡住。
`structural.tsv` 也不适用 —— 它按首词整族放行，会把该命令的可见文本全部洗成正常。

反控：整串是 `#minecraft:is_fire` 这类资源标识符、`$(finish_command)` 这类纯宏占位、或
`minecraft:item/custom/$(model)` 这类宏变量 + 资源位置模板时不会命中 —— 审计侧判
`skip:identifier` / `skip:macro`，与提取侧「本来就不收」同结论。

### `write` 报「仍有 N 条未到终态，拒绝写回」

`write` 默认要求条目都落到终态：`todo` / `translate_failed` / 各类 `rejected` /
`idle_pending` / `ref_mismatch` / `syntax_bad` / `capacity_rejected` 只要还有一条，就拒绝
写回。这不是工具在刁难 —— 写回后源已是中文，闸门 4 要重扫才能复核，而 `translate` 要求
`gate=pass`，带着待翻条目写回等于把补翻通道关死。

处置：补翻（`translate`，或 `translate --retry-failed` 重来一轮）或写 `overrides.tsv` 后
重跑 `validate`；先看 `lists/decisions.tsv` 点名的条数。确实只写已判定部分时才加
`--allow-pending`，输出会逐类点名。

### 其余

- 光影包的选项说明文字由源码注释生成，工具改不到，交付时会注明。
- 版本或压缩算法明确写不了的条目会单列为「本次未改写清单」，既不算失败、也不算已翻。
- 路径过长这一档已修：落盘 IO 一律带 `\\?\` 前缀（`sources.fs_path()`），
  临时文件比目标名长 12 字符也不再撞 260 的线。

## 二、用户亲手改产物的四个坑（agent 不执行）

下面四条只适用于**用户自己动手改产物**。agent 一律走 `overrides.tsv`（见 `SKILL.md`
的「人工收尾」），不得照做 —— 尤其不得直接改 `entries.json`。

- **改 `entries.json` 一律用四元组列表**：`[(pos, side, slot, text)]`，**不要**按
  `{pos: slots}` / `{slot: text}` 这种字典遍历去写。字典顺序与「牌上第几槽」没有关系，
  按它遍历会把译文按错的槽位写进去（实际地图一处 17 面簇两块墙的译文整体错位，
  `Congratulations` 对应成「你可以随意」）。
- **`text:<原文>` 行写不了含制表符 / 换行的原文**（TSV 会断行），这类仍走 `stable_key`。
  其余写法与「改完重跑 `validate` 而不是重扫」见 `SKILL.md` 的「人工收尾」。
- **`manual:credit` 只用于创作者墙**：作者 / 鸣谢署名之外的「人工保留」不要打这个标。
  上一轮按「看着像人名的牌子」批量误标，27 条里有 4 条其实是墓碑碎片
  （两块牌左右拼成一个人名），复核时全被当成「人工决定」放过。角色名 / 宠物名的
  一致性问题走术语表（一角色一条定译），不要靠逐条 `manual:*`。
- **区域编号的两种写法要在术语表里钉死**，否则同一张图会混用：
  `Area I/II/III` → 「区域 I/II/III」（保留罗马数字）、`to the 3rd area` → 「第三区域」
  （中文数字）、`area 3` → 「区域 3」（阿拉伯数字）。
  这三条一进 `glossary.tsv`，`V4` 的跨条目一致性就会替你守住。
