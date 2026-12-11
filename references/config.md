# 配置：密钥、端点与代理（两层配置）

> 只在**首次配置**、报「缺少 DASHSCOPE_API_KEY」、或要改用 `translate --backend api` 时读。
> 默认的 agent 路线全程不联网、不校验 `api_key`，用不着这一页的前三键；
> 要调批数 / 每批体量 / 耗时预算，看最后一节「`agent_plan`」。

`api_key` / `base_url` / `proxy` 这三个键有两种给法，任选其一；**同时给出时环境变量优先**
（整字段覆盖，不逐字段混合）。推荐直接填文件，不用碰环境变量。

| 配置键（可写进 `config.local.json`） | 对应环境变量              | 用途          | 两层都没有时                       |
| ------------------------ | ------------------- | ----------- | ---------------------------- |
| `api_key`                | `DASHSCOPE_API_KEY` | 翻译接口的 Bearer 密钥 | 明确报「缺少 DASHSCOPE_API_KEY」并终止，不回显值、不回退其它后端（`translate --backend agent` 不校验此键） |
| `base_url`               | `MC_L10N_BASE_URL`  | 工作区 / 地域专属端点 | 用代码内写死的官方公开端点；末尾 `/` 一律剥掉     |
| `proxy`                  | `MC_L10N_PROXY`     | 私有代理        | 跟随系统代理环境变量；显式空串表示直连          |

- 本地配置文件是 **`<skill 根>/config.local.json`**（可选，缺省即全部走下一层）：

  ```json
  {
    "api_key": "在这里填你的密钥",
    "base_url": "https://ws-xxxxxxxx.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
    "proxy": ""
  }
  ```

  只允许这三个键，外加可选的 `concurrency` 与 `agent_plan`；出现别的键会直接报错；
  `null` 等同「未填」。
- **`concurrency`（可选，1–64）**：只想在本机 / 本工作区改并发度时写进 `config.local.json`，
  例如 `{"api_key": "…", "concurrency": 6}`。它压过 `config.default.json` 的 12，不写就是
  默认值；写 `0` / `65` / `true` / `"abc"` 会直接报错（**不夹取**）—— 并发度写错静默跑起来，
  代价比一次启动失败大得多。
- **这个文件不随 skill 分发、密钥值也不回显**：复制 / 分享 skill 目录前先删掉或清空它；日志、清单、条目表与调试输出里都不会出现它们的值（`api_key` 恒为 `***`）。
- 这三个键**不会**出现也**不允许**出现在 `config.default.json` 里（那是随 skill 分发的默认文件，
  写进去就等于把密钥发给所有人）；`config.default.json` 里出现它们会直接报错。
- `base_url` 必须以 `http://` 或 `https://` 开头，工具剥掉尾部 `/` 再拼 `/chat/completions`。
- 其余参数（模型、批次大小、超时、重试次数、提示词版本等）改 skill 根目录的
  `config.default.json`，不要改代码。
- **`max_groups_per_batch`（默认 32）**：一次请求里最多塞多少组。
  它和 `batch_size`（条目数）、`max_chars_per_batch`（字符数）是三个独立上限，先到先切。
  要单列这一条，是因为模型按组回包：一条告示牌拆 4 条槽位也只算 1 组，
  所以 `batch_size` 调大后很容易装出 70+ 组，回包会开始漏组 / 退化。
  `translate` 结束时会统计「退化批」（返回组数不到请求组数一半的批次），
  出现这种提示就把它往下调（如 16）。

## `agent_plan`：派工批次与预算（默认 agent 路线）

agent 路线把待译体量折成批次，参数都在这个对象里。下表的值来自 `config.default.json`，只有最后一行两项是**代码内置兜底**（默认文件里没有，要改就写进 `config.local.json`）：

| 子键 | 默认值 | 含义 |
| --- | --- | --- |
| `target_chars` / `target_items` / `target_groups` | 8000 / 220 / 96 | 每批**目标**：达到就切下一批 |
| `hard_chars` / `hard_items` / `hard_groups` | 12000 / 300 / 120 | 每批**硬上限**：只在批数到顶、摊不动时才顶到 |
| `max_batches` | 4 | 首选批数；超过就标 `extended` |
| `max_batches_cap` | 6 | 批数上限；再超就标 `over_cap` 并建议 api（**不截断体量**） |
| `chars_per_min` / `items_per_min` | 2200 / 65 | 吞吐标定（长文本实测取保守值） |
| `batch_overhead_min` | 0.5 | 每批固定开销（子代理起停 + 读派工单） |
| `stage_overhead_min` | 4 | 非翻译阶段固定开销（scan / validate / write / verify；**不含** `check`） |
| `check_fixed_min` / `check_min_per_group` | 0.4 / 0.00006 | 闸门 `check` 的单轮估算：固定分钟 + 每组分钟（万级组约 0.6 分钟，替代以前拍进上一条的 5 分钟） |
| `budget_min` / `hard_budget_min` | 15 / 20 | 全流程预算：超过前者建议 api，超过后者必须问用户 |

只在 `config.local.json` 写要改的那几个，其余沿用默认：

```json
{"agent_plan": {"max_batches": 6, "max_batches_cap": 8}}
```

- **批数写成小数、写 0、拼错子键、数字写成字符串一律报错**（静默忽略等于「我改了却没生效」）；
- 改这些数会直接影响「要不要问用户走 api」，`lists/agent-plan.json` 的 `plan.tuning`
  里记着本次实际生效的一整套值，事后可对账。
