# HepAI provider for Hermes Agent

[English](README.md) | 简体中文

[HepAI](https://ai.ihep.ac.cn) 是中国科学院高能物理研究所计算中心建设的 AI 平台，面向粒子物理、天体物理、同步辐射、中子科学与加速器科学。它通过兼容标准协议的接口聚合主流大模型以及科学工具、数据与智能体。

本仓库是 HepAI 的 **Hermes Agent 插件**：注册 `hepai` 模型 provider、按当前 API key 发现可用模型、合并目录与详情元数据、把 HepAI 的人民币价目表换算成 USD，并附带 SSO 登录与账单结算插件 `hepai-portal/`。通过 HepAI 模型 API key 完成推理与模型发现，并可选使用网页 SSO 会话获取模型详情与发票结算。

**HepAI API 兼容性核对日期：** 2026-12-19（完整记录见 [MAINTENANCE.md](MAINTENANCE.md)）。

## HepAI 相关链接

- HepAI 门户：<https://ai.ihep.ac.cn>
- 生产 API：<https://aiapi.ihep.ac.cn/apiv2>
- API 文档：<https://aiapi.ihep.ac.cn/#/api-reference/docs> · <https://docs-ai.ihep.ac.cn/s/hai/doc/api-UticaXRzFe>
- HaiDDF 源码：<https://github.com/stcapo/hai-ddf>
- 平台介绍与教程：<https://indico.ihep.ac.cn/event/30798/>

HepAI 金额单位是人民币（CNY）：目录价、`original_price`、`discount_amount`、`payable_amount` 以及 `cost_breakdown.*.cost`。插件写入 Hermes 账本时按 `CNY / 7` 存为 USD 字段，展示时 × 7 精确还原原生人民币；token 数量、ID 与 `total_discount_rate` 保持原值。

## 仓库结构

```text
__init__.py        HepAIProfile（ProviderProfile）+ provider hooks + get_usage_cost + probe_transports
catalog.py         发现 / 合并 / 过滤 / 价格与限制映射 / 探针分类
probe_cli.py       CLI 诊断：三个端点各 16-token 的真实探针
plugin.yaml        Hermes model-provider 清单（name: hepai-provider）
tests/             catalog + 过滤 + 定价的 stdlib unittest 用例
hepai-portal/      独立伴侣插件：网页 SSO + 发票结算
  __init__.py      CLI（hepai-login|auth|settle|test|refresh|bill）、worker、hook
  billing.py       发票归一化 + sidecar + 权威成本写回
  ids.py           与 provider 共享的 x-request-id 捕获队列
  portal.py        发票客户端（精确匹配 remarks.request_id，±1 天窗口）
  sso.py           IHEP SSO 浏览器捕获 + hai_refresh → JWT 刷新
  tests/           计费解析单元测试
MAINTENANCE.md     实测记录：目录 / 计费 schema / 平台元数据与 override
install.sh         把两个插件复制到 $HERMES_HOME/plugins
```

## 快速开始

要求：Hermes Agent（启用用户插件）、Python 3.11+、HepAI 模型 API key。

```bash
git clone https://github.com/HayabusaC/hermes-provider-hepai.git
cd hermes-provider-hepai
./install.sh                      # provider → ~/.hermes/plugins/model-providers/hepai
                                  # portal   → ~/.hermes/plugins/hepai-portal

echo 'HEPAI_API_KEY=sk-...' >> ~/.hermes/.env

hermes hepai-login                # 可选：网页 SSO，用于详情富化与发票结算
hermes hepai-auth
hermes -z "hello" -m hepai/deepseek-v4.1-flash --provider hepai
```

`plugins/model-providers/` 下的 provider 插件自动被发现；伴侣插件是 standalone 类型，需要启用（`hermes plugins enable hepai-portal`，首次可能提示确认）。在**运行中**的 gateway/desktop 进程里，插件代码或配置改动要到该进程重载后才生效（provider 快照会在下一次模型查找时切换；standalone 插件代码需要重启）。

不借助脚本手动安装：

```bash
cp __init__.py catalog.py probe_cli.py plugin.yaml ~/.hermes/plugins/model-providers/hepai/
cp -r hepai-portal ~/.hermes/plugins/hepai-portal
```

## HepAI API 一览

模型 API 与公开目录走 `https://aiapi.ihep.ac.cn`；网页 SSO、模型详情、账单走 `https://ai.ihep.ac.cn`。

| 方法 | Host | 路径 | 认证 | 用途 |
| --- | --- | --- | --- | --- |
| `GET` | `aiapi.ihep.ac.cn` | `/apiv2/models` | 模型 API key | 当前 key 可用的权威模型清单 |
| `GET` | `aiapi.ihep.ac.cn` | `/apiv2/portal/model/list_cloud_models?page=1&page_size=-1` | 无 | 公开目录 / 元数据兜底 |
| `POST` | `aiapi.ihep.ac.cn` | `/apiv2/chat/completions` | 模型 API key | Chat Completions 传输与探针 |
| `POST` | `aiapi.ihep.ac.cn` | `/apiv2/responses` | 模型 API key | Responses 传输与探针 |
| `POST` | `aiapi.ihep.ac.cn` | `/apiv2/anthropic/v1/messages` | 模型 API key | Anthropic 传输与探针 |
| `GET` | `ai.ihep.ac.cn` | `/oauth/ihep/login` | 浏览器 SSO | 捕获 `hai_refresh` cookie |
| `POST` | `ai.ihep.ac.cn` | `/api/v1/auths/refresh` | `hai_refresh` + `X-HAI-Session: 1` | 换取 / 刷新网页 JWT |
| `GET` | `ai.ihep.ac.cn` | `/apiv2/portal/model/cloud_models_details?model_name=<id>` | 网页 token（Bearer + `token` cookie） | 单模型详情（可选富化） |
| `POST` | `ai.ihep.ac.cn` | `/apiv2/portal/billing/invoke_records` | 网页 token | 调用记录 / 权威账单金额 |

## 凭据

| 凭据 | 使用者 | 存放位置 |
| --- | --- | --- |
| HepAI 模型 API key | provider：发现 + 推理；provider hook 捕获 `x-request-id` | 环境变量 `HEPAI_API_KEY` 或 `~/.hermes/.env` |
| 网页 SSO（`hai_refresh`、JWT） | portal：详情富化、发票查询、结算 | `~/.hermes/hepai-sso.json`（0600），到期前 15 分钟自动刷新 |
| `HEPAI_WEBSITE_TOKEN` / `HEPAI_SSO_TOKEN`（可选） | provider 详情富化覆盖 | env 或 `.env` |

模型 API key 以 `Authorization: Bearer` 发送；网页 token 同时以 Bearer 和 `token` cookie 发送给 details/billing；公开云目录匿名访问。

## 模型发现

发现流程（`catalog.py::discover`）在 Hermes 构建模型选择器、`hermes hepai-refresh` 或 `hermes model-manager refresh` 时执行：

1. 用模型 API key 请求 `GET /apiv2/models`，其 `data[].id` 为权威；失败时退回 `list_cloud_models` 的 ID。
2. 请求一次 `list_cloud_models?page=1&page_size=-1` 做元数据与过滤兜底。
3. 去重后先追加 pin 的隐藏模型（`google/gemini-4-neon/carbon/hydrogen`：可直接调用但不在 `/apiv2/models`，详情接口显示 `unregistered`），再用网页 token 并发（8 路）请求 `cloud_models_details`。
4. 按 `云目录 → 网站详情 → /apiv2/models` 顺序浅合并；后者非空字段覆盖前者。
5. 依次过滤：无合法 display name → 含 `demo` → 无前缀别名重复 → **test token** → **Specific** → **Agent**；精确豁免 `moonshot/kimi-k3`、`anthropic/claude-fable-5-1`。
6. 仅对通过全部五级过滤的集合做 limit 修复（见下），再映射为 Hermes 模型配置（`record_to_model`）并自然排序。

当前快照（2026-12-19）：`/apiv2/models` 179 → 插件 `fetch_models()` **107** → Hermes picker/chat 目录 **100**（Hermes 核心再过滤掉 7 个图像生成模型）。详见 [MAINTENANCE.md](MAINTENANCE.md)。

### 过滤与设置

设置位于 `plugins.entries.hepai-provider.settings`（`providers.hepai` 是旧位置，仍兼容但会触发 unknown-key 警告）：

```yaml
plugins:
  entries:
    hepai-provider:
      settings:
        filters:
          filter_specific_models: true   # BOSS/COMET/HXMT/BESIII/HEPS/NRS/NPD/XRD/…
          filter_agent_models: true      # Agent/master/Dr/explorer
        pricing:
          discount_rate: 0.3             # 仅在目录无单模型折扣时作为兜底
          cache_read_ratio: 0.02
          models:
            hepai/deepseek-v4.1-flash: 0.7
```

**Specific** 关键词（不区分大小写子串）：`BOSS`, `COMET`, `Reconstruct`, `Sensor`, `HXMT`, `simulation`, `NRS`, `XRD`, `BESIII`, `HEPS`, `Metadata`, `xiwu`, `filter`, `OCLIMAX`, `NPD`, `Materials`, `analysis`, `number`, `protein`, `Algorithm`, `particle`, `PWA`。

**Agent** 关键词：`Agent`, `master`, `Dr`, `explorer`。`Dr` 仅按词首或 CamelCase 边界匹配（`Dr.Sai`、`OpenDrSai`、`drsai`），不会误伤 `hydrogen`。

**test 过滤**：按分隔符 token 匹配 `test`（`deepseek-flash-test`、`hai-test-llm`），不会匹配 `bge-m3:latest`。

`catalog.EXTRA_MODEL_IDS` 中的 ID 会被 pin 到目录中；平台没有 display label 时补裸 id 作为标签。

### 限制值与元数据映射

| Hermes 字段 | HepAI 来源 / 行为 |
| --- | --- |
| `id` | `/apiv2/models.data[].id`，原样保留 |
| `name` | `display_name` → `display_label` → pinned 模型裸 id；`{}`/`[]`/`null`/`undefined` 视为无效 |
| `input` | 默认 `["text"]`，平台/缓存 modalities 含 `image` 时加 `"image"` |
| `context_window` / `max_tokens` | `context_window` + `max_output_tokens`（兼容嵌套 `limitations`） |
| 占位修复 | `8192/2048` 或 `<1024` 的 K-token 占位值（如 128/256）：优先查 Hermes 本地 models.dev（别名 `moonshot→moonshotai`、`aliyun→alibaba`、`zhipu→zhipuai`、`deepseek-ai→deepseek`），无记录再 ×1000；`max_out=0` 回退 `min(32768, ctx)` |
| `reasoning` | 目录 `reasoning` + models.dev；可由 model-manager 插件的能力 override 修正 |
| `cost` | CNY/M × `model_pricing.discount_rate` / 7 存入 USD 账本（展示时 × 7 还原原生 CNY）；同时支持旧扁平原字段与 schema v3 `rates: {input|output|input_cache_read|input_cache_write: {price, per, unit}}` |

缓存：`~/.hermes/cache/hepai-catalog.json`（TTL 6 h），删除或运行 `hermes hepai-refresh` 强制刷新。`hepai-catalog.json`、`provider_models_cache.json` 与 `cloud_models_details` 的能力字段可能互相矛盾——见 [MAINTENANCE.md](MAINTENANCE.md) §2 的逐条记录与 model-manager 插件维护的 58 条 override（`~/.hermes/plugin-data/model-manager/overrides.json`）。

### 隐藏 / 未登记 / 不可用模型

- 隐藏但**可调用**：`google/gemini-4-neon`、`google/gemini-4-carbon`、`google/gemini-4-hydrogen`（unregistered、无目录条目；TTFB 8–70 s，建议流式 + 长超时）；`gemini-4-helium` 及 effort 后缀变体均不存在。
- 详情里 `active` 但 `is_available=false` 的 61 条（如 `openai/gpt-5.4`、`anthropic/claude-opus-4-5`、`google/gemini-3.8-flash`）：调用返回 `403 model_forbidden: catalog_unavailable`，不要 pin。
- `minimax/MiniMax-M4`、`step-*` 等完全无记录 → `400 MODEL_UNAVAILABLE`。

## 计价、成本估算与结算

### 估算（provider）

`get_usage_cost` 返回 `CostResult(status="estimated", source="provider_models_api")`，按目录 USD/M 计价。目录自带 `model_pricing.discount_rate` 时已在映射时应用一次，配置的 `pricing.discount_rate` 仅作兜底（不重复打折）。全零/免费模型返回 `None`，让 Hermes 显示 `unknown` 而不是虚假的 `$0.00`。目录价是标价，最终以发票 `payable_amount` 为准。

### 权威结算（伴侣插件 `hepai-portal`）

1. provider 包装 OpenAI client：每次响应的 `x-request-id` / `x-trace-id` 写入共享 JSONL 队列 `~/.hermes/cache/hepai-billing/ids.jsonl`。
2. 每次 API 调用结束，portal 的 `post_api_request` hook 消费 id，入队 `pending.json`，后台 worker 结算。
3. 结算按 `requested_at ± 1 天` 查询 `POST /apiv2/portal/billing/invoke_records`，**只接受** `remarks.request_id` 精确匹配（有 `trace_id` 时同时核对），不做任何近似匹配。
4. `billing.settle_record` 要求有限 `payable_amount`；按 `CNY / 7` 存入 USD 账本（展示时 × 7 还原原生 CNY）；写 sidecar `~/.hermes/cache/hepai-billing/<session>.json`；当该会话没有 pending 调用时把 `sessions.actual_cost_usd` 写为 `actual` / `provider_cost_api`（幂等 SET，不累加）。

实测账单 JSON（2026-12-19）：`invoke_records` 封套不变（`items/total/page/page_size`）；record 原字段保留并新增 `api_key, duration, final_worker_address, funding_sources, retry_count, request_channel, resource_type, is_billing_failed, username`；`remarks` 扩到 53 字段；`std_amounts` 新增 audio/image/video/web_search/web_fetch。旧缓存 1208 条与实时记录均可解析。

命令：

```bash
hermes hepai-login                 # 隔离 Chromium，捕获 hai_refresh 并换 JWT
hermes hepai-auth                  # SSO 状态；--cookie <hai_refresh> 可直接导入
hermes hepai-refresh               # 重新发现目录（已登录时合并网站详情）
hermes hepai-settle                # 立即结算 pending
hermes hepai-bill [--session S]    # 查看各会话已结算金额
hermes hepai-test <model-id>       # 三端点探针（每端点 16 tokens）
```

SSO 说明：access JWT 有效期 1 h；refresh cookie 使用时会轮换并最终过期（401 时重新 `hermes hepai-login`）。`~/.hermes/hepai-sso.json` 必须是合法 JSON（0600）。`x-request-id` 捕获依赖能找到伴侣 `hepai-portal`：`_ids_module()`/`_website_token()` 依次查找源码树兄弟目录、本仓库内的 `hepai-portal/`、以及 `$HERMES_HOME/plugins/hepai-portal/`。登录后 worker 按退避重试 pending；在 ±1 天窗口内查不到发票的旧条目会一直 pending，过期应清理。

实测费率（2026-10-29 发票，`shency@ihep.ac.cn`）：`deepseek-v4.1-flash` 标价 input 2.00 / output 8.00 / cache-read 0.04 / cache-write 2.0 CNY per Mtok；cache read 另有 0.35（10%）、2.8（10%）等；账户折扣 0.30（部分模型 0.50）；`total_discount_rate` 经常为 null，应以 `payable_amount / original_price` 推导。`internal_reasoning` 已包含在 `std_amounts.completion` 中——**不要重复相加**。

## 传输与诊断

Hermes 每个 provider 固定一个 `api_mode`，本插件固定 `chat_completions`（已实测：目录 `api_types` 不含 chat 的模型同样可答）。没有按请求依次回退 Responses → Chat → Anthropic 的阶梯；模型异常时用探针检查：

```bash
python ~/.hermes/plugins/model-providers/hepai/probe_cli.py hepai/deepseek-v4.1-flash
python ~/.hermes/plugins/model-providers/hepai/probe_cli.py openai/gpt-5.6-sol
```

每次探针发出 3 个真实计费请求（responses / chat/completions / anthropic/v1/messages，各 16 tokens），分类并打印建议传输，不修改路由。库入口为 `probe_transports()`。

## 已知平台行为

- 吞吐/停顿受共享集群影响：2k–500k 上下文 decode ≈ 320–380 tok/s；偶发 0.1–1.2 s（有时更长）流式停顿；TTFT 随上下文增长（500k 首字约 20–30 s，prefill ≈ 17–25k tok/s）；reasoning token **不会**作为 `reasoning_content` 推流，其时间计入 TTFT。
- 前缀缓存有效：500k 命中缓存时 TTFT 可降到约 3 s；`deepseek-v4.1-flash` cache-read 0.04 CNY/M。
- `cloud_models_details` 只能按名查，没有全量列举接口；隐藏模型排查要靠候选名探测。
- 平台元数据可能缺失或自相矛盾（`capabilities.input_modalities` 与顶层 `input_modalities` 不一致；OCR/分割工具 `category=text-generation`；reasoning 只写在 `capabilities.reasoning`/`supported_parameters`）。逐条记录与 model-manager 的 58 条 override 见 `MAINTENANCE.md`。
- `minimax/MiniMax-M4`、`step-*`、`gemini-4-helium` 未部署（400/404）。

## 配置参考

```yaml
plugins:
  entries:
    hepai-provider:
      settings:
        filters:
          filter_specific_models: true
          filter_agent_models: true
        pricing:
          discount_rate: 0.3        # 仅目录未给单模型折扣时兜底
          cache_read_ratio: 0.02    # 模型有输入价但无缓存价时使用
          models: {}
```

环境变量：`HEPAI_API_KEY`，可选 `HEPAI_WEBSITE_TOKEN` / `HEPAI_SSO_TOKEN`、`HEPAI_SSO_CHROME` / `CHROME_PATH`、`HERMES_HOME`。

文件：`~/.hermes/cache/hepai-catalog.json`、`~/.hermes/cache/hepai-billing/`（ids.jsonl、pending.json、会话 sidecar）、`~/.hermes/cache/hepai-invoices.json`、`~/.hermes/hepai-sso.json`。

## 开发与验证

```bash
python -m unittest discover -s tests -v
python -m unittest discover -s hepai-portal/tests -v
python -m py_compile __init__.py catalog.py probe_cli.py hepai-portal/*.py

hermes hepai-refresh
hermes hepai-auth
python ~/.hermes/plugins/model-providers/hepai/probe_cli.py hepai/deepseek-v4.1-flash
hermes -z "仅回答 ok" -m hepai/deepseek-v4.1-flash --provider hepai
```

单元测试离线确定性；live 探针需显式执行且会计费。修改发现/过滤逻辑时保持 `tests/test_catalog.py` 通过，并在平台变化时同步更新 `MAINTENANCE.md` 中的计数。

## 安全

- `.env`、`~/.hermes/hepai-sso.json` 保持私有（0600）；sidecar 只含用量与金额，不含 prompt 或原始 key。
- `ids.jsonl`/`pending.json` 只存 request/trace id 与会话 id。
- SSO 浏览器使用隔离 profile，凭据留在浏览器；不要把 token 提交进仓库。
- 结算 fail-closed：没有 `payable_amount` 的记录直接拒绝；未按 `request_id` 精确匹配到发票时绝不写回权威成本。

## 许可

MIT（见 [LICENSE](LICENSE)）。
