# 武汉城市智能体（Wuhan City Agent · 3D Digital Twin）

![Architecture](https://img.shields.io/badge/Architecture-Unified%20Supervisor%20StateGraph-0f766e)
![Agents](https://img.shields.io/badge/Multi--Agent-1%20Supervisor%20%2B%204%20Specialists%20%2B%20Critic-168ca9)
![RAG](https://img.shields.io/badge/Hybrid%20RAG-5--Table%20SQLite%20(1%2C184%20Places)-2563eb)
![MCP](https://img.shields.io/badge/MCP-Streamable%20HTTP%202025--06--18-7c3aed)
![Observability](https://img.shields.io/badge/Tracing-OpenTelemetry%20%2B%20Phoenix-d97706)
![Eval](https://img.shields.io/badge/TDAD%20Eval-14%2F14%20(100%25)-16a34a)

> **项目简介**：面向武汉市智慧出行与空间探索场景的 **WebGIS 3D 数字孪生 + 统一多智能体编排平台**。系统将 **1 个主管编排智能体 + 4 个均衡领域专家（出行决策 / 空间地图 / 城市知识 / 多日行程）+ 1 个全链路共享质检反思智能体** 统一收口到同一套 Python `StateGraph` 运行时，共用 **5 表时空混合 RAG（1,184 条真实武汉实体 + 382 条空间走廊）、统一 SQLite 长期记忆、标准 Streamable HTTP MCP 协议、OpenTelemetry 追踪与全平台 TDAD 自动化评测**，并通过 Mapbox 3D 与高德真实路网完成可视化交互与确定性校验。

### 核心工程亮点

- **统一单运行时多智能体状态图**：废弃“聊天薄壳 + 多日重服务”割裂结构，全部 4 个专家运行在同一 Python `StateGraph` + SQLite WAL Checkpointer 之上，支持单轮最多 2 个专家协同、动态工具裁剪、流式 SSE 节点播报与状态回滚。
- **共享 5 表时空混合 RAG 与统一记忆**：基于开源真实数据集 `ChinaTravel-Sandbox`（CC-BY-4.0，1,159 条武汉真实实体，BD-09→GCJ-02 纠偏）叠加 2026 官方核验规则，实现 FTS5 中文二元组 BM25 + `text-embedding-v3` 向量 RRF 混合检索、空间走廊分析、跨会话统一记忆与用户删点负反馈降权。
- **全链路 Critic、接地护栏、终止门与元认知**：对话侧统一执行空承诺 Reflexion 重试、回复接地率审计与目的地闭馆/过江限行安全核验；多日行程子图实现 **5 维 Rubric 评分 + 1 轮反思重写 + HITL 人工确认中断 + 显式 Termination Gate + 步行受限一键切公交/地铁元认知建议**。
- **4 档预算分档与防折返空间优化**：根据总预算/人数/天数自动映射 `value / comfort / upscale / luxury` 消费档次，结合武汉 6 大片区聚类、食堂/奶茶过滤与走廊锚点 2-opt 排序，消除路径折返与预算失真。
- **更深空间推理与真实动态城市数据**：新增 **沿真实高德路线缓冲区检索**（`route_corridor_search`，点到折线精确投影 + 沿线充电站/停车场实时 POI + 3D 地图路线走廊高亮）、**基于真实路网的 N 分钟等时圈可达性分析**（`isochrone_reachable_search`，并行高德真路网探测 + 凸包多边形图层），以及融合高德 5 条主干道实时 TMC 拥堵、高德实时天气、Open-Meteo 实时 AQI/降水概率与限行的 **真实动态城市脉搏**（`fetch_live_city_pulse`）。
- **标准 Streamable HTTP MCP 生态**：内置本地 MCP Server（`:8003/mcp`），暴露 **10 个 Tools、9 个 Resources 与 1 个 Prompt**，Node 边缘网关支持白名单、超时与断线自动重连。
- **生产级安全、可观测性与可回归评测**：服务端严格隔离高德/DashScope 密钥、IP 限流与日配额保护；OpenTelemetry Span 覆盖全链路（可接 Arize Phoenix）；提供 **14 项全平台 TDAD 评测 + 49 项 Python 单测 + 27 项 Node 单测** 及 `docker-compose.yml` 一键部署。

---

## 一、整体系统架构

```mermaid
flowchart LR
    UI["Vue 3 + Mapbox 3D 前端<br/>QwenAssistant · SceneViewer3D · TravelStudio"] --> Edge["薄 Node.js 边缘网关 :4173<br/>静态托管 · Origin/IP 限流 · Key 隔离代理"]
    Edge --> Sup

    subgraph Py["统一 Python Supervisor StateGraph 运行时 :8002"]
        Sup["supervisor_route<br/>混合主管路由（规则快路径 + 轻量模型分类）"] --> Shared["memory_and_rag_enrich（共享平台节点）<br/>5 表 RAG 检索 · 统一 SQLite 记忆同步 · 实体抽取"]
        Shared --> S1["commute_specialist<br/>多约束出行决策专家"]
        Shared --> S2["map_specialist<br/>空间探索与三维可视化专家"]
        Shared --> S3["city_intel_specialist<br/>武汉知识与城市情报专家"]
        Shared --> S4["itinerary_specialist<br/>多日行程与行中应变专家"]
        S1 & S2 & S3 & S4 --> Critic["response_critic_guardrail（共享质检反思节点）<br/>空承诺 Reflexion 重试 · 通用 Grounding 核验 · 闭馆安全兜底"]
    end

    S4 -. "下钻多日行程子图" .-> Travel["Multi-Day Travel StateGraph<br/>4 档预算 · 6 片区聚类 · 5 维 Rubric 反思 · HITL · 终止门 · 元认知"]
    Py <--> RAG["5 表 SQLite 时空混合 RAG<br/>1,184 真实实体 · 382 走廊边 · 1,193 向量块"]
    Edge <--> MCP["Streamable HTTP MCP Server :8003<br/>7 Tools · 8 Resources · 1 Prompt · MCP Memory"]
    MCP <--> RAG
    Py --> OBS["OpenTelemetry Tracing & TDAD 评测<br/>/api/agent/traces · Arize Phoenix OTLP"]
```

---

## 二、多智能体调度与协作总表（1 + 4 + 1 核心团队）

所有对话与地图/出行任务统一进入 [server/supervisor_graph.py](server/supervisor_graph.py) 的单运行时 `StateGraph`，按意图动态路由并裁剪工具 Schema：

| 序号 | 智能体角色 | 标识 / 状态图节点 | 路由触发条件（规则快路径 + 模糊意图分类） | 核心职责与专属能力 | 工具集（动态裁剪） | 共享底座集成 | LLM 与确定性边界 |
| :---: | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **0** | **主管编排智能体** | `Supervisor`<br/>`supervisor_route` | 全量入口（Tier-1 正则 + 上下文强化；未命中时降级 Tier-2 轻量 LLM 分类） | 意图拆解、上下文状态感知（草稿/已确认行程/已有比价方案）、单轮最多联合激活 **2 个** 领域专家、按状态裁剪工具并触发前置共享 RAG/记忆 | — | 驱动全链路 `SQLiteCheckpointer` 持久化与 `supervisor.*` Span 追踪 | 明确意图零 LLM 延迟；模糊口语调用轻量分类 |
| **1** | **多约束出行决策专家** | `commute_agent`<br/>`commute_specialist` | 路线、导航、公交/地铁/驾车/步行/骑行、最省钱/少走路/最快、经停充电桩、回家/去公司 | 点到点路线规划、多方式耗时/费用对比、多站经停导航，并自动执行 `audit_commute_constraints`：**核验长江大桥/江汉桥单双号限行、目的地闭馆日、需提前预约与跨江风险** | `plan_trip`、`navigate`、`search_place`、`clear_route`、`query_weather`、`query_traffic`、`query_restriction` | 预注入统一记忆（家/公司）+ 目的地 RAG 事实 + 多约束审计 | LLM 负责意图与综合讲解；算路、限行、闭馆、跨江风险全部为确定性算法 |
| **2** | **空间探索与三维可视化专家** | `map_agent`<br/>`map_specialist` | 底图、卫星、3D、视角、天际线、定位、停车场/充电站图层、片区探索/对比、沿线美食景点、在地图标出来 | 操控 Mapbox 3D 视角与图层，并调用 `rag.explore_spatial_zone` 对武汉 6 片区与 382 条空间走廊做条件筛选（价位/免预约/品类），通过 **`highlight_places`** 在 3D 地图批量高亮编号标点 + 自动缩放 | `highlight_places`、`fly_to`、`enter_city`、`show_globe`、`set_map_style`、`toggle_3d`、`set_view`、`show_facilities`、`toggle_traffic_layer`、`open_tool`、`search_place` | 预注入 `places_fact` 真实坐标与 `place_relations` 走廊图谱 | LLM 负责空间推荐讲解与工具参数组织；片区过滤、走廊查询、坐标校验为确定性查询 |
| **3** | **武汉知识与城市情报专家** | `city_intel_agent`<br/>`city_intel_specialist` | 门票/票价、预约、闭馆、开放时间、攻略、招牌菜/推荐美食、天气、AQI、限行、路况、热点新闻、政务通报、记住偏好 | **本地 RAG 事实优先**回答武汉景点/餐饮/酒店权威规则，不足时调用 `query_city_web` 联网检索带 `[1][2]` 来源；支持 MCP 实时工具与统一 SQLite 用户画像更新 | `query_weather`、`query_air_quality`、`query_restriction`、`query_traffic`、`toggle_traffic_layer`、`query_city_web`、`update_memory`、`call_external_tool` | 预注入 FTS5 + 向量 RRF 检索结果、官方核验实体事实、统一记忆同步 | LLM 综合多源信息；RAG 检索、来源校验与记忆落盘为确定性执行 |
| **4** | **多日行程与行中应变专家** | `itinerary_agent`<br/>`itinerary_specialist` | 多日/几日游/1-5 天游、旅游规划、确认骨架、替换景点/餐厅/酒店、延误重排 | 收集约束条件并触发底层多日 `StateGraph` 子图（骨架生成、HITL 人工确认、真实路网算路、预算分档、局部替换与行中延误重排） | `plan_itinerary`、`confirm_itinerary`（仅 draft）、`replace_itinerary_stop`、`delay_itinerary`（仅 confirmed）、`query_weather` | 复用同一份 5 表 RAG、统一用户记忆与负反馈降权表 | LLM 负责条件追问与骨架创意；子图算路、2-opt 排序、预算与冲突修补为确定性引擎 |
| **5** | **共享质检与反思智能体** | `Critic & Guardrail`<br/>`response_critic_guardrail` + `critic_review` | **全量后置必经节点**（4 个领域专家共享） | ① 检测空头承诺并触发 `tool_choice="required"` 反思重试；② 对全部回复计算 `groundingScore` 事实接地率；③ 若出行终态回复漏报目的地今日闭馆，自动追加核验安全提醒；④ 同步 `update_memory` 至 SQLite | — | 统一输出 `grounding`、`commuteAudit`、`graph` 元数据至前端徽章与 OTel Span | 规则/量表确定性审计 + 必要时触发 1 轮 LLM Reflexion 重写 |

### 跨智能体调度与协同机制

1. **共享前置节点（`memory_and_rag_enrich`）**：在任意领域专家推理前，统一完成前端画像 → SQLite `user_memory_items` 同步、语义记忆召回、武汉实体抽取（`extract_mentioned_places`）、5 表混合 RAG 检索及按需触发通勤多约束审计 / 空间走廊探索。
2. **双专家协同节点（`coordinated_specialist`）**：当用户请求跨领域（例如“武昌片区有哪些免预约景点？在地图标出来”同时命中 `map_agent + city_intel_agent`，或“下雨天从江汉路开车去省博怎么走”命中 `commute_agent + city_intel_agent`）时，主管路由合并两者裁剪后的工具白名单与前置审计结果，在单次图执行中完成协同。
3. **非 LLM 自动化巡检模块**：前端 [src/utils/cityEventMonitor.js](src/utils/cityEventMonitor.js) 每 3 分钟轮询路况与 AQI，基于冷却时间与严重度阈值触发主动预警，**不消耗大模型 Token**。

---

## 三、`itinerary_agent` 下钻多日行程 `StateGraph` 子图

多日行程规划（[server/travel.py](server/travel.py) + [server/state_graph.py](server/state_graph.py) + [server/critic.py](server/critic.py)）是一个支持 **SQLite WAL 检查点、HITL 人工中断（`interrupt_before=["evaluate_plan"]`）、时间旅行回滚与 SSE 流式进度** 的独立子图：

```mermaid
flowchart LR
    R["research_and_context<br/>并行: 目的地调研 + 高德 POI + 天气/限行"] --> S["schedule_draft<br/>4 档预算 + 6 片区聚类 + 2-opt 顺路"]
    S --> C["critic_review<br/>5 维 Rubric + Grounding + 1 轮 Reflexion 重写"]
    C --> H{{"HITL 人工确认中断<br/>前端调整/增删点位"}}
    H --> E["evaluate_plan<br/>高德真实路网 + 官方预约核验 + 房型预算"]
    E --> G{"Termination Gate<br/>显式终止门"}
    G -- "有冲突且有增益" --> P["repair_step<br/>自动删减/重排超载点"] --> E
    G -- "通过 / 无增益 / 达上限" --> F["finalize<br/>终态评分 + 元认知策略建议"]
```

| 子图内部节点 | 类型 | 核心实现 |
| :--- | :--- | :--- |
| `destination_agent` | LLM + 工具并发 | 按偏好提取检索词，并发拉取高德 POI，并叠加本地 5 表 RAG 实价、闭馆日与预约规则 |
| `context_agent` | 确定性外部感知 | 按行程日期读取高德天气预报与交通管制公告 |
| `schedule_agent` | LLM + 启发式算法 | 根据总预算划分 **4 档预算（`value / comfort / upscale / luxury`）**，按武汉 **6 大片区** 聚类防跨江/远郊混排，按预算区间筛选 RAG 餐厅与酒店（过滤食堂/奶茶），并以走廊锚点 + multi-start NN / 2-opt 消除折返 |
| `critic_review` | Rubric + Reflexion | 5 维 0–10 量表（片区连贯、预算贴合、节奏、天气与开放时间、餐饮酒店质量）+ 事实接地率审计；`overall < 7.8` 或单维 `< 6.0` 时触发 1 轮反思重写，仅在分数严格提升时采纳 |
| `map_agent` / `booking_agent` / `budget_agent` | 确定性校验 | 真实路网耗时、按 RAG `reservationPolicy` 区分免预约/需提前预约、按房间数而非人数核算酒店预算 |
| `repair_step` + Termination Gate | 可控修补闭环 | 最多采纳 3 次有效修订；显式输出终止原因（`passed_early`、`resolved_after_repair`、`stalled_no_gain`、`max_repairs_reached`、`needs_user_decision`） |
| Metacognitive Monitor | 元认知策略监控 | 识别策略级失配（例如步行模式导致大量餐厅被删），自动给出**一键切换公交/地铁**操作建议 |

---

## 四、5 表时空混合 RAG 与真实数据底座

位于 [server/rag.py](server/rag.py)，基于单文件 SQLite（WAL 模式，跨平台免原生向量插件编译）：

- **真实数据来源**：开源基准 `LAMDA-NeSy/ChinaTravel-Sandbox`（CC-BY-4.0，导入 1,159 条真实武汉景点/餐厅/酒店，已完成 BD-09 → GCJ-02 坐标纠偏，见 [server/scripts/import_chinatravel.py](server/scripts/import_chinatravel.py)）+ 2026 官方核验规则覆盖层（[server/data/wuhan_knowledge.json](server/data/wuhan_knowledge.json)）。
- **5 张核心表**：
  1. `places_fact`（1,184 条）：门票/人均、片区、闭馆日、预约策略、开放时间、招牌菜、来源等级与核验日期。
  2. `place_relations`（382 条）：步行走廊、地铁联游、同日避坑关系边。
  3. `knowledge_chunks` + `chunks_fts`（1,193 条）：全量接入 DashScope `text-embedding-v3`（512 维向量），**中文二元组 FTS5 BM25 + 向量余弦相似度 RRF 融合 + 来源权威/时效/片区重排**。
  4. `user_memory_items`：跨对话与跨多日行程的统一语义长期记忆。
  5. `retrieval_feedback`：用户删除/替换点位后的负反馈降权闭环。

---

## 五、标准 Streamable HTTP MCP Server（`:8003/mcp`）

位于 [server/mcp_server.py](server/mcp_server.py)，遵循 MCP `2025-06-18` Streamable HTTP 规范（`Mcp-Session-Id`）：

- **10 个 Tools**：`wuhan_rag_search`、`wuhan_nearby_places`、`wuhan_route_corridor_search`（沿真实路线缓冲区）、`wuhan_isochrone_reachable`（真实路网等时圈）、`wuhan_live_city_pulse`（高德 TMC + 天气 + Open-Meteo AQI/降水）、`realtime_traffic`（升级为真实高德 5 通道 TMC 路况）、`wuhan_traffic_restriction`、`government_service_search`、`agent_memory_get`、`agent_memory_save`。
- **9 个 Resources**：`wuhan://rag/status`、`wuhan://city/live_pulse`、`wuhan://zones/{zone}/places`（6 片区）、`wuhan://users/{user_id}/memory`。
- **1 个 Prompt**：`wuhan_itinerary_brief`。

---

## 六、可观测性（OpenTelemetry）与全平台 TDAD 评测

- **统一 Span 追踪与成本报表**（[server/telemetry.py](server/telemetry.py)）：覆盖 `supervisor.*`、`spatial.*`、`city_data.*` 与 `travel.*` 全部图节点，持久化至 SQLite WAL（`agent_traces.db`），暴露 `GET /api/agent/traces` 与 P50/P95/Token/CNY 成本报表 `GET /api/agent/traces/report`；设置 `OTEL_EXPORTER_OTLP_ENDPOINT` 可无缝对接 **Arize Phoenix**。
- **自动化测试、多轮评测与消融基准**：
  - 全平台 4-Agent TDAD 离线评测：[server/eval_agent_platform.py](server/eval_agent_platform.py)（**14/14 通过，100%**）
  - 多轮指代与抗记忆污染评测：[server/eval/multi_turn_eval.py](server/eval/multi_turn_eval.py)（**6/6 通过，100%**）
  - 量化消融对照与 Badcase 归因：[server/eval/ablation_eval.py](server/eval/ablation_eval.py)（输出 [metrics_report.json](server/eval/metrics_report.json) 与 [badcases.json](server/eval/badcases.json)）
  - Python 后端单元测试：`server/test_memory_multiturn_eval.py`、`test_spatial.py`、`test_supervisor_graph.py`、`test_critic_and_mcp.py`、`test_rag.py`、`test_travel.py`、`test_state_graph.py`（**53/53 通过**）
  - Node 网关与地图单元测试：`tests/*.test.mjs`（**27/27 通过**）

```bash
# 运行全平台 4-Agent TDAD 评测（14 项基准）
python -m server.eval_agent_platform

# 运行消融对照实验 + 多轮指代/抗污染评测 + Badcase/成本报告
python -m server.eval.ablation_eval

# 运行全部 Python 单元测试（53 项）
python -m unittest server.test_memory_multiturn_eval server.test_spatial server.test_supervisor_graph server.test_critic_and_mcp server.test_rag server.test_travel server.test_state_graph -v

# 运行 Node 网关与前端工具单元测试（27 项）
pnpm test
```

### 实测消融对照实验结论（`server/eval/metrics_report.json`）

| 对照实验 | 基线组（关闭优化） | 实验组（当前架构） | 实测提升 |
| :--- | :---: | :---: | :---: |
| **实验 A：5 表混合 RAG（12 项武汉票价/闭馆/预约/避坑真值）** | 关 RAG 启发式兜底：**0.0%（0/12）** | 开 5 表混合 RAG：**100.0%（12/12）** | **+100.0%** 事实准确度 |
| **实验 B：单 Agent 全量 25 工具 vs 统一 Supervisor 动态裁剪（16 问）** | 每轮 **25 个工具 / 2,301 tokens**<br/>16 轮预估成本 `¥0.039952` | 每轮均值 **8.1 个工具 / 702.9 tokens**<br/>16 轮预估成本 `¥0.019491` | **-69.5%** 工具 Schema Token<br/>**-51.2%** 费用 · **100%** 跨领域工具隔离 |
| **多轮指代承接与抗记忆污染（6 个多轮场景）** | 无状态 / 混存临时偏好易串台 | Checkpoint 实体承接 + 临时/稳定记忆分层 | **6/6（100%）** 通过 · **0** 记忆污染 |

### 工程踩坑实录（真实定位与修复）

1. **坑 1：多日行程出现“1→2→3→4→5”折返与食堂/奶茶混入**
   - **根因**：初版在当日景点质心附近取最近两家餐馆，导致午/晚餐扎堆在同一校区，且 `optimize_day_order` 对超过 5 站直接跳过优化。
   - **修复**：引入午餐/晚餐走廊锚点与 ≥600m 间距约束、多起点最近邻 + 2-opt 顺路优化（离线基准实测总里程从 `4,471m → 2,886m`，缩短 **35.5%**），并叠加高德类型码过滤 + RAG `non_meal` 黑名单（餐饮过滤准确率 **10/10**）。
2. **坑 2：输入预算 ¥1,000 和 ¥5,000，最终报价全都落在 ¥739 附近**
   - **根因**：`schedule_agent` 未将预算档位下发到餐厅/酒店候选筛选，且 `infer_hotel_tier` 上限锁死在 ¥480。
   - **修复**：设计 4 档预算映射（`value / comfort / upscale / luxury`）联动 RAG 真实价位区间选店，并修正酒店按房间数而非人数计价（实测 600/1000/2000/5000 四档餐标与房价严格单调递增）。
3. **坑 3：长期记忆“记性太好”导致临时场景污染下一轮**
   - **根因**：把“今天带老人/带宝宝出门”这类单次临时上下文和“我家在光谷广场”这类稳定画像混存进同一长期记忆，导致用户下一轮说“明天我一个人去东湖”时仍被旧伴游偏好污染。
   - **修复**：在 `user_memory_items` 拆分为 `stable`（稳定画像）与 `ephemeral`（绑定 `thread_id` + TTL 的临时上下文），且检测到“一个人/独自”时自动清理冲突的伴游临时记忆。
4. **坑 4：等时圈初版在光谷广场查出 0 个 30 分钟公交可达景点**
   - **根因**：探测池先按 `sourceTier` 官方权重排序，把 10km 外的武昌老城地标塞满了 Top-12 探测池；且深夜时段高德实时公交无班次返回空结果。
   - **修复**：改为“距离优先 + 质量加分”的距离加权探测池，并对夜间无班次请求自动回退 `10:00` 日间基准班次，实测光谷广场 30 分钟 `amap_live_transit` 稳定返回 6 个可达点 + 8 顶点凸包多边形。
5. **坑 5：架构“一头极重、三头极轻”的烟囱割裂与路由漏判**
   - **根因**：最初将 StateGraph、RAG、Critic、Tracing 全堆在多日行程服务里，聊天侧另外 3 个专家退化成薄壳 Prompt；且消融实验首次运行立刻揪出“多日游提公交误拉 `commute_agent`”与“把第一天的餐厅换成…”漏路由两处真 Bug。
   - **修复**：重构为统一 Python Supervisor `StateGraph` 单运行时，将 5 表 RAG、统一记忆、多约束核验、接地护栏与 SQLite Tracing 全部下沉为 4 个专家共享底座，并基于 `BadcaseCollector` 归因一次性修复两处路由缺陷，路由与跨领域隔离双双达到 **100%**。

---

## 七、核心接口一览

| 端点 | 方法 | 说明 |
| :--- | :---: | :--- |
| `/api/agent/status`（兼容 `/api/qwen/status`） | `GET` | 查询统一 Python Supervisor 运行时状态、4 专家清单与 RAG 指标 |
| `/api/agent/chat` / `/api/agent/chat/stream`（兼容 `/api/qwen*`） | `POST` | 统一多智能体对话（同步 JSON / SSE 流式 `route`·`graph_node`·`delta`·`done`） |
| `/api/agent/spatial/explore` | `POST` | Map Agent 空间片区/走廊/价位/免预约探索接口 |
| `/api/agent/spatial/corridor` | `POST` | 沿真实高德路线缓冲区检索（景点/餐饮/充电站/停车场 + 路线走廊几何） |
| `/api/agent/spatial/isochrone` | `POST` | 基于真实路网的 N 分钟等时圈可达性分析（返回可达点位 + 凸包多边形） |
| `/api/agent/city/pulse` | `GET` | 武汉真实动态城市脉搏（高德 5 通道 TMC 实况 + 高德天气 + Open-Meteo AQI/降水 + 限行） |
| `/api/agent/commute/audit` | `POST` | Commute Agent 多约束核验（过江限行 + 目的地闭馆/预约） |
| `/api/agent/memory` / `/api/agent/memory/sync` | `GET` / `POST` | 统一 SQLite 长期记忆查询与前端画像同步 |
| `/api/agent/traces` / `/api/agent/traces/report` | `GET` | 统一 OpenTelemetry SQLite 持久化 Span 追踪与 P50/P95/Token/CNY 成本报表 |
| `/api/agent/threads` / `/api/agent/threads/{id}/history` | `GET` | 对话 Supervisor 状态图 Checkpoint 历史 |
| `/api/travel/draft/stream` / `/api/travel/confirm/stream` | `POST` | 多日行程骨架生成（含 Critic/Reflexion）与 HITL 确认后算路校验 SSE |
| `/api/travel/rag/{status,search,nearby,ingest,memory,feedback}` | `GET` / `POST` | 5 表混合 RAG 检索、周边按价选点、入库与反馈接口 |
| `/mcp`（`:8003`） | `POST` | Streamable HTTP MCP 服务端 |

---

## 八、目录结构

```text
.
├─ server/
│  ├─ supervisor_graph.py       # 统一 Python Supervisor StateGraph（1+4+1 核心智能体 + 多轮指代承接）
│  ├─ spatial.py                # 沿真实路线缓冲区检索、真实路网等时圈与高德 5 通道 TMC 实时城市脉搏
│  ├─ travel.py                 # FastAPI 主服务 + 多日行程 StateGraph 子图
│  ├─ state_graph.py            # 自研 StateGraph + SQLite WAL Checkpointer（HITL / 回滚）
│  ├─ critic.py                 # 共享 Critic：5 维 Rubric、Grounding、通勤约束核验、元认知
│  ├─ rag.py                    # 5 表 SQLite 时空混合 RAG（FTS5 BM25 + 向量 RRF + 临时/稳定记忆分层 + 负反馈）
│  ├─ mcp_server.py             # 标准 Streamable HTTP MCP Server（10 Tools / 9 Resources / 1 Prompt）
│  ├─ telemetry.py              # OpenTelemetry + SQLite 持久化 Span 追踪与 P50/P95/CNY 成本报表
│  ├─ eval/                     # 消融对照（ablation_eval）、多轮评测（multi_turn_eval）、cost 与 badcase 归因
│  ├─ gateway.mjs               # 薄 Node.js 边缘网关（静态托管 + 限流 + 反向代理）
│  ├─ cityGateway.mjs           # 边缘安全中间件、高德 Key 隔离代理、MCP 客户端与联网搜索
│  ├─ securityAndMetrics.mjs    # Origin/Token 校验、IP 限流、每日配额与运行指标
│  ├─ eval_agent_platform.py    # 全平台 4-Agent TDAD 离线评测（14 项）
│  ├─ eval_travel.py            # 多日行程专项 TDAD 评测（7 项）
│  ├─ scripts/import_chinatravel.py  # ChinaTravel-Sandbox 真实数据导入与纠偏脚本
│  ├─ data/                     # wuhan_knowledge.json（2026 官方核验）+ chinatravel_wuhan.json
│  └─ test_*.py                 # 53 项后端单元测试
├─ src/
│  ├─ components/               # QwenAssistant（接地/指代/临时场景徽章）、SceneViewer3D（走廊/等时圈渲染）、BannerBar（实时脉搏）、TravelStudio 等
│  ├─ pages/                    # PlatformPage 极简主工作台（出行规划 + 空间图层）
│  └─ utils/                    # 高德代理、城市巡检器、统一记忆、动作互斥与地图工具
├─ tests/                       # 27 项 Node 网关与地图单元测试
├─ docker-compose.yml           # 一键编排 Travel+Supervisor、MCP、Gateway 与可选 Phoenix 面板
├─ Dockerfile.travel            # Python 统一智能体运行时镜像
├─ Dockerfile.gateway           # Node.js 边缘网关 + 前端构建镜像
└─ .env.example                 # 环境变量模板（不含真实密钥）
```

---

## 九、本地运行与容器化部署

### 1. 配置环境变量

```bash
cp .env.example .env.local
```

核心必填项：
- `VITE_MAPBOX_TOKEN`：Mapbox 公开渲染 Token（唯一允许 `VITE_` 前缀的浏览器端 Token）
- `AMAP_WEB_SERVICE_KEY`：高德 Web 服务 Key（仅服务端读取，严禁使用 `VITE_` 前缀）
- `DASHSCOPE_API_KEY`：阿里云 DashScope Key（驱动 Qwen 与 `text-embedding-v3`）
- `CITY_MCP_SERVER_URL=http://127.0.0.1:8003/mcp`：本地 MCP Server 地址

### 2. 本地三服务启动

```bash
# 1) 启动统一 Python Supervisor + 多日行程 + RAG 运行时 (:8002)
python -m uvicorn server.travel:app --host 127.0.0.1 --port 8002

# 2) 启动 Streamable HTTP MCP Server (:8003)
python -m uvicorn server.mcp_server:app --host 127.0.0.1 --port 8003

# 3) 构建前端并启动薄 Node 边缘网关 (:4173)
pnpm install && pnpm build
node server/gateway.mjs
```

打开浏览器访问：`http://127.0.0.1:4173/platform`

### 3. Docker Compose 一键部署（可选 Arize Phoenix 追踪面板）

```bash
# 启动核心三服务
docker compose up --build

# 如需同时启动 Arize Phoenix 可观测性 UI (:6006)
docker compose --profile observability up --build
```

---

## 十、数据来源与安全声明

| 数据类别 | 来源 | 说明 |
| :--- | :--- | :--- |
| 武汉真实景点 / 餐厅 / 酒店基础库 | `LAMDA-NeSy/ChinaTravel-Sandbox`（CC-BY-4.0） | 1,159 条真实实体，已执行 BD-09 → GCJ-02 纠偏 |
| 核心地标门票 / 闭馆 / 预约覆盖层 | 武汉官方景区与博物馆公开公告（2026 核验） | 用于覆盖静态基准中的时效变动项 |
| 实时 POI / 路网耗时 / 票价 / 天气 | 高德开放平台 Web Service | 经服务端 `/api/amap/*` 代理隔离 Key |
| 空气质量 | Open-Meteo | 免密钥实时与预报监测 |
| 公开网络情报 | DashScope Qwen 联网搜索 | 强制附带可核验来源角标 `[1][2]` |
| 安全边界 | 服务端密钥隔离 + 限流配额 | `.env.local` 与 `*.db` 已加入 `.gitignore`，禁止提交真实密钥 |
