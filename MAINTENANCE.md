# HepAI provider 维护记录

最后核对：2026-12-19（服务器时间）。本文记录 hepai model-provider 及其伴侣插件 hepai-portal 的目录、计费、平台元数据现状与已知坑，供后续维护查阅。

## 1. 模型目录与发现链路

| 来源 | 数量 | 说明 |
| --- | --- | --- |
| `GET https://aiapi.ihep.ac.cn/apiv2/models`（key 作用域） | 179 | 原始目录（含 agent/tool/embedding/图像/无 display name 条目） |
| `GET https://aiapi.ihep.ac.cn/apiv2/portal/model/list_cloud_models?page=1&page_size=-1` | 140 | 公开云目录 |
| hepai 插件 `fetch_models()`（过滤后） | **107** | 实际提供给 Hermes 的 hepai 目录；含 3 个 pin 的隐藏 Gemini |
| Hermes picker / chat_catalog | **100** | `without_generation_models()` 再滤掉 7 个纯图像生成模型：`openai/gpt-image-1/2`, `gpt-image-2.5-flare/2.5-sunburst`, `aliyun/qwen-image-2.0`, `qwen-image-edit`, `google/gemini-3.1-flash-image-preview` |

过滤流水线（`catalog.py::discover`）：display name → demo → 无前缀别名 → test（`is_test_model`，分隔符 token，不误伤 `bge-m3:latest`）→ specific 关键词（`BOSS/COMET/BESIII/…`）→ agent 关键词（`Agent/master/Dr/explorer`；`Dr` 已改为词首/CamelCase 边界，避免把 `hydrogen` 当 Dr）。

**pin 的隐藏模型**（不在 `/apiv2/models`，`cloud_models_details` 为 `status=unregistered`、`in_db=false`，但直连 chat/completions 可返回）：`google/gemini-4-neon`、`google/gemini-4-carbon`、`google/gemini-4-hydrogen`；通过 `catalog.EXTRA_MODEL_IDS` 固定加入（`label_extra_models()` 补 display label）。它们的 TTFB 抖动大（实测 8–70 s），非流式短超时会失败。

**不可用条目**（已用 key 实测）：`cloud_models_details` 里另有 61 条 `active` 但 `is_available=false` 的记录（如 `openai/gpt-5.4`、`anthropic/claude-opus-4-5`、`google/gemini-3.8-flash`、`zhipu/glm-4.6`、`aliyun/qwen3.7-max`、`moonshot/kimi-k2.7-code` 等），调用全部 `403 model_forbidden: catalog_unavailable`，不要加入列表。`minimax/MiniMax-M4`、`MiniMax-M3.1-Flash`、step 系列完全没有记录，调用 `400 MODEL_UNAVAILABLE`。

## 2. 平台元数据与能力分类（hepai 107 逐条核对 2026-12-19）

平台 `cloud_models_details.capabilities` 与顶层字段经常不一致，且 Hermes payload 不一定带出平台能力。**当前 go-forward 约定**：以插件流程为准，平台能力只作参考；人工修正由 `~/.hermes/plugin-data/model-manager/overrides.json`（model-manager 插件，非本仓库）承担，本仓库不写死逐个模型表。核对中发现的问题分类：

1. **能力数据完全没有（caps 为空 / unregistered）— 4 条**：`anthropic/claude-fable-5-2`、`google/gemini-4-carbon/hydrogen/neon`（后者 3 个为 unregistered）→ 由 models.dev 补 vision/audio/reasoning。
2. **同一记录两套 input_modalities 矛盾 — 7 条**：`zhipu/glm-4.7`（caps `[text]` vs 顶层 `[text,image]`）、`glm-5`（vs `[text,image,file]`）、`glm-5.1`（vs `[text,image]`）、`aliyun/qwen3.6-plus`（caps 含 image/video vs 顶层 `[text]`）、`anthropic/claude-sonnet-4-5`（caps 多 file）、`google/gemini-3.1-flash-lite-preview`（caps 多 audio/video/file）、`zhipu/glm-4.6v`（caps 少 file）。
3. **category 与模态字段冲突 — 2 条**：`openai/gpt-5.4-pro`、`openai/gpt-5.5` 的 `category=image-text-to-text` 但 input_modalities 仅 `[text]` → 补 vision。
4. **reasoning 仅藏在 `capabilities.reasoning`（True 或 `{"mandatory": false}`）/`supported_parameters`/`category=reasoning` — 42 条**：Hermes 原 payload 未反映，已补 Reasoning（如 `aliyun/qwen3-*`、`deepseek-ai/*`、`moonshot/kimi-k2.5/2.6/k3*`、`zhipu/glm-4.6v/4.7/5/5.1/5.2/5.3*`、`openai/gpt-5.4-pro/5.5/5.6-sol/6.3-astra`、`google/gemini-3*`、`anthropic/claude-sonnet-4-5` 等）。
5. **reasoning 字段明确写 False 或缺失但实际支持 — 3 条**：`xai/grok-4.5`（`reasoning=false`）、`hepai/qwen3.6-27b`、`hepai/CaseReasoner_8b`（平台无数据，按命名判断）→ 保留/补 reasoning。
6. **平台 category/模态写错 — 4 条**：`hepai/segment-anything-model-2`（category `text-generation`、input `[text]`，实为图像分割 → vision）、`hepai/hainougat`（`text-generation`，实为 OCR → ocr）、`hepai/web_search`（`text-generation`，实为搜索工具 → search）、`deepseek-ai/deepseek-tools-search`（category/input 空 → search）。
7. **平台无该模态信号、由 models.dev/命名补**：补 vision 10 条、补 audio 9 条、reasoning 无平台信号 11 条（含上面第 1/5 条）。

共计 58 条 override（见附录），全部写在 model-manager 的 `~/.hermes/plugin-data/model-manager/overrides.json`，重启/刷新后生效；平台字段修正后删对应条目即可回归自动。

## 3. 定价与计费 JSON 结构（2026-12-19 实测）

- **模型价格**：`list_cloud_models` 里 `deepseek-v4.1-flash` 等大量模型 `input/output_price_per_mtoken` 为 null（140 条仅 17 条有价）；真实价格在登录后的 `cloud_models_details.model_pricing.pricing_details`：
  - 新格式 `schema_version: 3`：`rates = {"input": {"price": "2", "per": 1000000, "unit": "token"}, "output": {"price": "8", ...}, "input_cache_read": {"price": "0.04", ...}, "input_cache_write": {"price": "2", ...}}`，折扣在 `model_pricing.discount_rate`（deepseek-v4.1-flash=0.3）；
  - 部分模型仍用旧扁平原字段（`input_cost_per_million_tokens` 等，hydrogen 为例）；两种格式 `catalog.py` 的 `_per_million()` 都兼容。
  - 换算：`CNY × discount_rate / 7` 存入 USD 账本（展示 ×7；deepseek-v4.1-flash 实测 native CNY input 0.6 / output 2.4 / cache_read 0.012，账本值 input 0.085714 / output 0.342857 / cache_read 0.001714）。
- **账单记录** `/apiv2/portal/billing/invoke_records`：响应封套仍是 `items/total/page/page_size`；record 原字段都在，新增 `api_key, duration, final_worker_address, funding_sources, retry_count, request_channel, resource_type, is_billing_failed, username`；`remarks` 扩到 53 字段；`std_amounts` 新增 audio/image/video/web_search/web_fetch 等键 —— 向后兼容，`billing.settle_record()` 对旧缓存 1208 条与实时记录均成功。
- **SSO**：`~/.hermes/hepai-sso.json` 只能用合法 JSON（曾出现尾部多余 `}` 导致 `load_credentials` 失败，已修复）；access token 1h 过期，refresh cookie 也会过期（401 后需 `hermes hepai-login` 重新登录）。登录后 worker 会自动结算；旧的 11 月遗留 23 条在平台窗口查不到对应 invoice，已从 pending 清理。
- **request-id 捕获**：依赖 hepai 插件 `_ids_module()` 找到伴侣 `hepai-portal/ids.py`；原路径只按源码树相对路径，运行时快照 `~/.hermes/runtime/provider-plugins/owned-*/…/hepai/` 下找不到 → `ids.jsonl` 长期为空。已加 `$HERMES_HOME/plugins/hepai-portal/ids.py` 回退（`_website_token()` 的 `sso.py` 查找同样修复）。
- **账号折扣**：`plugins.entries.hepai-provider.settings.pricing.discount_rate: 0.3`；若目录详情带 `catalog_discount` 则不再叠加账号折扣（避免双折）。

## 4. 本仓库代码修复（含提交）

- `2d8f969` fix: resolve companion hepai-portal ids.py from runtime snapshot copies (`_ids_module` 回退路径)
- `8d517e9` fix: website token lookup in runtime snapshots; map schema_version 3 rate objects
- `e67b18a` feat: filter test deployments, prefer local models.dev limits for placeholder metadata（`is_test_model`、`_reference_limits` 别名 + `max_output` 修复、占位 ctx 优先 models.dev、`max_out=0` fallback）
- `4815cf8` feat: pin unlisted google/gemini-4-neon and google/gemini-4-carbon (`EXTRA_MODEL_IDS` + `label_extra_models`)
- `f375a53` feat: pin google/gemini-4-hydrogen；`Dr` agent 关键词改词首/CamelCase 边界（修复 `hydrogen` 误判）

伴侣 `hepai-portal` 仓库早期提交 `93781a2`（初始）；本次无代码改动。

## 5. 已知平台行为 / 坑

- 模型吞吐受共享集群影响：decode 2k→500k 大致 320–380 tok/s 中位，偶发 0.1–1.2 s（个别更长）流式停顿；TTFT 随上下文增长（500k 约 20–30 s，prefill ~17–25k tok/s）；reasoning 不推送 delta，时间计入 TTFT。
- 缓存：前缀缓存命中时 500k prompt 的 TTFT 可降到 ~3 s；hepai `cache_read` 价格 0.04 CNY/M（deepseek-v4.1-flash）。
- `cloud_models_details` 只能按名查询，没有全量列举接口，排查隐藏模型要靠候选名探测。
- 平台 `capabilities` 与顶层 `input_modalities` 可能不一致（见 §2）；如需在 Hermes 侧修正实际运行时能力，还有 Hermes 层 `model_overrides`（与 model-manager overrides 是两回事）。
- 不要用测试/占位小值直接信任：平台偶有 ctx/max 占位（如 128/64 → K 单位）；`record_to_model` 已优先 models.dev 并保留 ×1000 回退。

## 6. 维护检查清单

```bash
# 端点与传输探针（真实计费请求，每端点 16 tokens）
python ~/.hermes/plugins/model-providers/hepai/probe_cli.py hepai/deepseek-v4.1-flash

# 目录刷新（登录状态下会合并 cloud_models_details）
hermes hepai-refresh
hermes hepai-auth              # SSO 状态 / 待结算数
hermes hepai-settle --help     # 结算

# 测试
python -m unittest discover -s ~/.hermes/plugins/model-providers/hepai/tests -v
python -m unittest discover -s ~/.hermes/plugins/hepai-portal/tests -v

# 核对模型面板（model-manager 插件）
hermes model-manager roles
hermes model-manager list --provider hepai --kind image
hermes model-manager override list
```

升级或平台发布后重点检查：`/apiv2/models` 数量与 107 是否大幅变化、`cloud_models_details` 字段是否新增/改名、`pricing_details` 版本、`invoke_records` 顶层/remarks 字段、SSO 登录与 `ids.jsonl` 是否正常捕获。

## 附录：hepai 人工分类 override（model-manager，共 58 条）

| 模型 | kinds |
| --- | --- |
| `aliyun/qwen-omni-turbo` | chat, vision, audio, reasoning |
| `aliyun/qwen3-235b-a22b` | chat, reasoning |
| `aliyun/qwen3-32b` | chat, reasoning |
| `aliyun/qwen3.5-flash` | chat, vision, reasoning |
| `aliyun/qwen3.5-plus` | chat, reasoning |
| `aliyun/qwen3.6-plus` | chat, vision, reasoning |
| `aliyun/qwen3.7-plus` | chat, vision, reasoning |
| `aliyun/qwen3.8-flash` | chat, vision, reasoning |
| `aliyun/qwen3.8-max` | chat, vision, reasoning |
| `anthropic/claude-fable-5-2` | chat, vision, reasoning |
| `anthropic/claude-sonnet-4-5` | chat, vision, reasoning |
| `deepseek-ai/deepseek-flash` | chat, vision, reasoning |
| `deepseek-ai/deepseek-pro` | chat, reasoning |
| `deepseek-ai/deepseek-tools-search` | search |
| `deepseek-ai/deepseek-v4-flash` | chat, vision, reasoning |
| `deepseek-ai/deepseek-v4-pro` | chat, vision, reasoning |
| `deepseek-ai/deepseek-v4.1-flash` | chat, vision, reasoning |
| `google/gemini-3-flash-preview` | chat, vision, audio, reasoning |
| `google/gemini-3.1-flash-lite-preview` | chat, vision, audio, reasoning |
| `google/gemini-3.1-pro-preview` | chat, vision, audio, reasoning |
| `google/gemini-4-argon` | chat, vision, audio, reasoning |
| `google/gemini-4-carbon` | chat, vision, audio, reasoning |
| `google/gemini-4-hydrogen` | chat, vision, audio, reasoning |
| `google/gemini-4-neon` | chat, vision, audio, reasoning |
| `hepai/CaseReasoner_8b` | chat, reasoning |
| `hepai/deepseek-flash` | chat, vision, reasoning |
| `hepai/deepseek-v4-flash` | chat, vision, reasoning |
| `hepai/deepseek-v4-pro` | chat, vision, reasoning |
| `hepai/glm-5.3-flash` | chat, vision, reasoning |
| `hepai/hainougat` | ocr |
| `hepai/qwen3.6-27b` | chat, reasoning |
| `hepai/qwen3_30b` | chat, reasoning |
| `hepai/segment-anything-model-2` | vision |
| `hepai/spark-scilit-x1-13b` | chat, reasoning |
| `hepai/web_search` | search |
| `llm-vl-normal-auto` | chat, vision |
| `moonshot/kimi-k2.5` | chat, reasoning |
| `moonshot/kimi-k2.6` | chat, reasoning |
| `moonshot/kimi-k3` | chat, vision, reasoning |
| `moonshot/kimi-k3.1-pro` | chat, vision, reasoning |
| `moonshot/kimi-k3.1-pro-highspeed` | chat, vision, reasoning |
| `moonshot/moonshot-v1-128k` | chat, reasoning |
| `openai/gpt-5.4-pro` | chat, vision, reasoning |
| `openai/gpt-5.5` | chat, vision, reasoning |
| `openai/gpt-5.6-sol` | chat, vision, reasoning |
| `openai/gpt-6-luna` | chat, vision, reasoning |
| `openai/gpt-6.3-astra` | chat, vision, audio, reasoning |
| `xai/grok-4.5` | chat, vision, reasoning |
| `xiaomi/mimo-v2.6-flash` | chat, vision, audio, reasoning |
| `xiaomi/mimo-v2.6-pro` | chat, vision, audio, reasoning |
| `xiaomi/mimo-v2.6-pro-ultraspeed` | chat, vision, audio, reasoning |
| `zhipu/glm-4.6v` | chat, vision, reasoning |
| `zhipu/glm-4.7` | chat, vision, reasoning |
| `zhipu/glm-5` | chat, vision, reasoning |
| `zhipu/glm-5.1` | chat, vision, reasoning |
| `zhipu/glm-5.2` | chat, vision, reasoning |
| `zhipu/glm-5.3` | chat, vision, reasoning |
| `zhipu/glm-5.3-flash` | chat, vision, reasoning |
