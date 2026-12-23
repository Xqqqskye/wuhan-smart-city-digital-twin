# 武汉城市智能体（Wuhan City Agent · 3D Digital Twin）

![Architecture](https://img.shields.io/badge/Architecture-Unified%20Supervisor%20StateGraph-0f766e)
![Agents](https://img.shields.io/badge/Multi--Agent-1%20Supervisor%20%2B%205%20Specialists%20%2B%20Critic-168ca9)
![B2B](https://img.shields.io/badge/B2B%20Decision-EV%20%26%20Retail%20Site%20Selection%20ROI-0d9488)
![RAG](https://img.shields.io/badge/Hybrid%20RAG-5--Table%20SQLite%20(1%2C184%20Places)-2563eb)
![MCP](https://img.shields.io/badge/MCP-Streamable%20HTTP%202025--06--18-7c3aed)
![Eval](https://img.shields.io/badge/Eval-114%20Unit%2FAPI%20%7C%20ChinaTravel%2093.3%25-16a34a)

> **一句话定位**：面向武汉市 **B 端商业选址 / 新能源超充站投资决策** 与智慧出行的 **WebGIS 3D 数字孪生 + 统一多智能体编排平台**。  
> 系统将 **1 个主管编排智能体 + 5 个领域专家（含 B 端空间选址与投资精算专家）+ 1 个共享质检反思智能体** 收口到同一套自研持久化 Python `StateGraph` 运行时，共享 **5 表时空混合 RAG（1,184 条真实武汉实体 + 湖北分时电价/商业选址政策库）、临时/稳定分层长期记忆、真实路网空间推理（路线走廊缓冲区 / 等时圈 / 竞品去重勘察）、高德 5 通道 TMC 实时动态数据源、确定性三档财务 ROI 与三态硬约束门控、HITL 人工踏勘审批与 Checkpoint 回滚、标准 Streamable HTTP MCP 协议与 OpenTelemetry 追踪体系**。

### 核心量化指标一览

| 维度 | 实测结果 | 验证方式 |
| :--- | :--- | :--- |
| **上下文工程（Offloading / Pinned / KV-Cache）** | 工具输出落盘压缩 **-98.7%**（`45.6K→0.6K chars`）；16 轮长对话数值约束召回 **`0%→100%`**；6 轮 KV-Cache 静态前缀复用 **`0%→93.4%`**（Prompt 计费 **-62.6%**） | [trajectory_eval.py](server/eval/trajectory_eval.py) |
| **并行隔离 Subagent 与安全计算沙箱** | 5 候选选址并行隔离上下文噪音 **-88.6%**（`4,873→556 tok`）；AST 受限 Python 沙箱 NPV/IRR 精度 **100%（10/10）**、逃逸拦截 **100%（5/5）** | [agent_engineering_report.json](server/eval/agent_engineering_report.json) |
| **28 工具动态裁剪与轨迹自进化** | 每轮工具 Schema Token `2,881 → 664.7`（**-76.9%**）；失败驱动修复 6 处路由缺陷后 75 轨迹运行时 **`Pass^5: 0.60→1.00`**、**`Tool F1: 0.47→1.00`** | [trajectory_eval.py](server/eval/trajectory_eval.py) |
| **B 端选址实时勘察与 HITL 审批** | 高德多图层并发勘察 + 确定性三档 ROI + 三态无解门控（`unsat` 拒绝编造）+ Dry-Run 预演、幂等审批与 SQLite Checkpoint 回滚 | [test_siting.py](server/test_siting.py) |
| **5 表混合 RAG 事实增益** | 武汉真实票价 / 闭馆 / 预约 / 非正餐过滤准确度 **0% → 100%（12/12）** | [ablation_eval.py](server/eval/ablation_eval.py) |
| **长会话防卡死与响应提速** | 历史压缩 + 进度占位语过滤 + 持久连接复用 + 首字节重试，20 条长历史单轮 `19.9s（卡死）→ ~2.0s` | [test_history_compaction.py](server/test_history_compaction.py) |
| **外部权威基准（ChinaTravel 武汉）** | 未修改官方校验器盲测 **93.33%（14/15，human 9/9）** vs 纯 LLM 基线 **0%（0/15）** | [chinatravel_wuhan_report.json](server/eval/chinatravel_wuhan_report.json) |
| **工程回归保障** | Python 单测 **81/81** + Node 单测 **33/33**（共 **114/114**）+ 平台 TDAD **14/14** + `ablation_eval` 0 Badcase | `pnpm test:all` |

---

## 一、整体架构设计

### 1.1 系统分层拓扑

```mermaid
flowchart LR
    UI["Vue 3 + Mapbox 3D 前端<br/>QwenAssistant · SceneViewer3D · BannerBar 实时脉搏"] --> Edge["薄 Node.js 边缘网关 :4173<br/>静态托管 · Origin/IP 限流 · 日配额 · Key 隔离代理"]
    Edge --> Sup

    subgraph Py["统一 Python Supervisor StateGraph 单运行时 :8002"]
        Sup["① supervisor_route（主 Agent）<br/>Tier-1 确定性规则 + Tier-2 模糊意图分类"] --> Shared["② memory_and_rag_enrich（共享平台节点）<br/>Checkpoint 多轮指代承接 · 临时/稳定记忆分层<br/>5 表 RAG · 路线走廊 / 等时圈 · 实时 TMC 脉搏"]
        Shared --> S1["commute_specialist<br/>多约束出行决策专家"]
        Shared --> S2["map_specialist<br/>空间探索与 3D 可视化专家"]
        Shared --> S3["city_intel_specialist<br/>武汉知识与实时情报专家"]
        Shared --> S4["itinerary_specialist<br/>多日行程与行中应变专家"]
        Shared --> S5["siting_specialist<br/>B 端空间选址与投资精算专家"]
        S1 & S2 & S3 & S4 & S5 --> Critic["③ response_critic_guardrail（共享质检反思）<br/>空承诺 Reflexion 重试 · Grounding 接地核验<br/>闭馆安全兜底 · 真实路网几何自动挂载"]
    end

    S4 -. "下钻多日行程子图" .-> Travel["Multi-Day Travel StateGraph<br/>4 档预算 · 6 片区聚类 · 5 维 Rubric 反思 · HITL · 终止门 · 元认知"]
    S5 -. "下钻 B 端选址引擎" .-> Siting["Spatial Siting & ROI Engine<br/>高德多图层勘察 · 确定性三档 ROI · 三态门控 · HITL 踏勘回滚"]
    Py <--> RAG["5 表 SQLite 时空混合 RAG<br/>1,184 实体 · 382 走廊边 · 1,193 向量 · 分层记忆 · 负反馈"]
    Edge <--> MCP["Streamable HTTP MCP Server :8003<br/>10 Tools · 9 Resources · 1 Prompt"]
    MCP <--> RAG
    Py --> OBS["OpenTelemetry + SQLite 持久化追踪与成本报表<br/>/api/agent/traces/report · Arize Phoenix OTLP"]
```

### 1.2 单次请求的端到端执行流

```mermaid
sequenceDiagram
    participant U as 用户 / 3D 地图前端
    participant E as 薄 Node 边缘网关 (:4173)
    participant S as Python Supervisor StateGraph (:8002)
    participant D as 5 表 RAG / 高德真路网 / Open-Meteo

    U->>E: POST /api/qwen/stream (threadId + messages + context)
    E->>E: Origin/Token 校验 + IP 限流 (30/min) + 日配额 (500/day)
    E->>S: 透明 SSE 代理 → /api/agent/chat/stream
    S->>S: supervisor_route (规则快路径 / 轻量模型分类, 裁剪工具 Schema)
    S-->>U: SSE event: route + graph_node
    S->>D: memory_and_rag_enrich (Checkpoint 指代承接 + RAG + 走廊/等时圈/TMC 并发预取)
    D-->>S: 真实实体事实 + 路线几何 + 实时 TMC/天气/AQI + 分层记忆
    S->>S: 领域专家节点流式推理 (Qwen Function Calling)
    S-->>U: SSE event: delta (流式文本)
    S->>S: response_critic_guardrail (空承诺重试 + Grounding 审计 + 闭馆兜底 + 挂载几何)
    S->>S: SQLite Checkpoint 落盘 + OTel/SQLite Span 与 CNY 成本记录
    S-->>U: SSE event: done (actions + grounding + carriedOver + graph)
    U->>U: 并行执行只读工具 / 串行执行地图写操作 (3D 路线走廊 / 等时圈多边形 / 标点)
```

---

## 二、核心架构决策（为什么这样设计）

### 2.1 为什么采用「统一 Python Supervisor StateGraph」而不是“聊天薄壳 + 行程重服务”？
早期架构曾出现“一头极重、三头极轻”的烟囱割裂：StateGraph、RAG、Critic、Tracing 全堆在多日行程后端，而通勤、地图、城市情报只是 Node 里的薄壳 Prompt，且浏览器 `localStorage` 与 SQLite 记忆割裂。重构为**统一单运行时**后：
- 4 个领域专家共用同一份 **5 表 RAG、统一 SQLite 分层记忆、Grounding 护栏、Checkpoint 持久化与 OTel 追踪**；
- Node.js 退化为纯边缘安全网关（静态托管、限流配额、高德/DashScope 密钥隔离、MCP 代理），职责清晰。

### 2.2 为什么用多 Agent（1 + 4 + 1），而不是单 Agent + 全量 25 个工具？
1. **消除工具膨胀与误调**：全量 25 个工具 Schema 每轮消耗 **2,301 tokens**，且极易误触（如多日游里提“坐地铁”误调单次 `plan_trip`）。动态裁剪后均值仅 **8.1 个工具 / 702.9 tokens（-69.5%）**，跨领域工具隔离率 **100%**。
2. **避免巨型 Prompt 指令冲突**：出行比价（过路费≠总价 + 跨江限行）、地图探索（强制用真实坐标批量标点）、多日行程（7 槽位追问）约束各异，拆分后指令遵循度更稳。
3. **生成与评审解耦**：独立出 `Critic & Guardrail` 节点，打破单 LLM 边生成边自查的确认偏差，仅在 Reflexion 改写严格提分时采纳。
4. **匹配不同计算范式且保持克制**：问答/标点走秒级流式，多日规划下钻持久化 HITL 子图；单轮最多协同激活 **2 个** 专家，且所有确定性计算绝不套 LLM。

### 2.3 LLM 与确定性工程的严格边界

| 能力类别 | 承担方 | 原因 |
| :--- | :--- | :--- |
| 意图理解、口语追问、多轮自然语言组织、行程骨架创意、Reflexion 改写 | **LLM（Qwen-Plus）** | 擅长开放语义归纳、偏好理解与表达组织 |
| 高德真实算路、2-opt 顺路排序、4 档预算与房型计价、单双号限行、闭馆/预约校验、点到折线距离、凸包多边形、接地核验、终止门 | **确定性算法 & SQLite 事实库** | 彻底杜绝模型算错账、编造闭馆日/坐标、排折返路线与无限修补死循环 |

---

## 三、多智能体调度与协作总表（1 + 4 + 1 核心团队）

全部调度逻辑位于 [server/supervisor_graph.py](server/supervisor_graph.py)：

| 角色 | 标识 / 状态图节点 | 路由触发机制 | 核心职责与专属能力 | 动态裁剪工具集 | 共享底座集成 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **主 Agent（主管编排）** | `Supervisor`<br/>`supervisor_route` | 全量入口（Tier-1 确定性正则 + 上下文状态强化；未命中降级 Tier-2 轻量 LLM 分类） | 意图识别、单轮最多联合调度 **2 个** 专家、按行程阶段（`draft / confirmed`）动态裁剪工具、驱动共享前置节点与 Checkpoint 持久化 | — | 统一 `SQLiteCheckpointer` + `supervisor.*` Span |
| **专家 1：多约束出行决策** | `commute_agent`<br/>`commute_specialist` | 路线、导航、公交/地铁/驾车/步行/骑行、最省钱/少走路/最快、经停、回家/去公司 | 点到点比价、多站经停导航，自动触发 `audit_commute_constraints` 联合核验 **长江大桥/江汉桥单双号限行、目的地闭馆日、提前预约与跨江风险** | `plan_trip`、`navigate`、`search_place`、`clear_route`、`query_weather`、`query_traffic`、`query_restriction` | 统一记忆（家/公司）+ 目的地 RAG 事实 + 多约束审计 |
| **专家 2：空间探索与 3D 可视化** | `map_agent`<br/>`map_specialist` | 地图/底图/3D/视角、片区探索对比、沿线/沿途/顺路、N 分钟可达圈/等时圈、在地图标出来 | 执行 **沿真实路线缓冲区检索**、**真实路网 N 分钟等时圈分析** 与片区走廊探索，调用 `highlight_places` 在 3D 地图绘制路线走廊/等时圈多边形 + 编号标点 | `highlight_places`、`fly_to`、`enter_city`、`show_globe`、`set_map_style`、`toggle_3d`、`set_view`、`show_facilities`、`toggle_traffic_layer`、`open_tool`、`search_place` | `places_fact` 真实坐标 + `place_relations` 走廊 + 自动挂载真实路网几何 |
| **专家 3：武汉知识与实时情报** | `city_intel_agent`<br/>`city_intel_specialist` | 门票/票价、预约、闭馆、开放时间、美食/招牌菜、实时路况/城市脉搏、天气/AQI/限行、热点新闻、记住偏好 | **本地 RAG 事实优先**回答景点/餐饮/酒店规则；自动融合 **高德 5 通道 TMC + 天气 + Open-Meteo AQI/降水** 实时脉搏；热点走联网搜索带 `[1][2]` 来源 | `query_weather`、`query_air_quality`、`query_restriction`、`query_traffic`、`toggle_traffic_layer`、`query_city_web`、`update_memory`、`call_external_tool` | FTS5+向量 RRF 检索 + 实时城市脉搏 + 分层记忆同步 |
| **专家 4：多日行程与行中应变** | `itinerary_agent`<br/>`itinerary_specialist` | 多日/几日游/1-5 天游、旅游规划、确认骨架、第 X 天替换站点、延误重排 | 条件槽位追问并下钻多日行程 `StateGraph` 子图，支持 HITL 人工确认、局部换点与行中延误重排 | `plan_itinerary`、`confirm_itinerary`（仅 draft）、`replace_itinerary_stop`、`delay_itinerary`（仅 confirmed）、`query_weather` | 复用 5 表 RAG、统一记忆与删点负反馈降权表 |
| **专家 5：B 端空间选址与投资精算** | `siting_agent`<br/>`siting_specialist` | 选址、布点、建超充站/充电站、开咖啡店/茶饮店、回本周期、坪租、ROI、竞品密度 | 联动高德多图层空间勘察、确定性五维评分、三档财务敏感性 ROI 与三态无解门控，直接驱动左侧 `SitingStudio` 与 3D 地图辐射圈/竞品标点 | `evaluate_site_selection`、`highlight_places`、`fly_to`、`query_city_web` | 湖北分时电价/选址政策知识库 + `siting_checkpoints.db` HITL 审批回滚 |
| **共享质检与反思智能体** | `Critic & Guardrail`<br/>`response_critic_guardrail` + `critic_review` | **全量后置必经节点**（5 专家共享） | ① 空承诺检测 + `tool_choice="required"` 反思重试；② 全量回复 `groundingScore` 审计；③ 终态漏报目的地今日闭馆自动安全兜底；④ 自动挂载高德折线/等时圈多边形防坐标幻觉 | — | 输出 `grounding`、`commuteAudit`、`carriedOverEntities` 至前端徽章 |

> **非 LLM 辅助自动化模块**：前端主动巡检器 [src/utils/cityEventMonitor.js](src/utils/cityEventMonitor.js) 每 3 分钟按规则轮询路况与 AQI，基于冷却和阈值主动告警，不消耗大模型 Token。

---

## 四、核心子系统深度设计

### 4.1 `itinerary_agent` 多日行程 `StateGraph` 子图

位于 [server/travel.py](server/travel.py)、[server/state_graph.py](server/state_graph.py)、[server/critic.py](server/critic.py)，支持 SQLite WAL 检查点持久化、HITL 人工确认中断（`interrupt_before=["evaluate_plan"]`）与时间旅行回滚：

```mermaid
flowchart LR
    R["research_and_context<br/>并行: 目的地调研 + 高德 POI + 天气/限行"] --> S["schedule_draft<br/>4 档预算 + 6 片区聚类 + 2-opt 顺路"]
    S --> C["critic_review<br/>5 维 Rubric 0-10 + Grounding + 1 轮 Reflexion"]
    C --> H{{"HITL 人工确认中断<br/>用户拖动顺序 / 增删点位"}}
    H --> E["evaluate_plan<br/>高德真实路网 + 官方预约核验 + 房型预算"]
    E --> G{"Termination Gate<br/>显式终止门"}
    G -- "有冲突且有增益" --> P["repair_step<br/>自动删减/重排超载点"] --> E
    G -- "通过 / 无增益 / 达上限" --> F["finalize<br/>终态质检 + 元认知策略建议"]
```

- **4 档预算分档**：按总预算/天数/人数划分 `value / comfort / upscale / luxury`，联动 RAG 真实餐标与房价区间选店，酒店严格按房间数而非人数计价。
- **5 维 Rubric 质检 + 1 轮 Reflexion**：围绕片区连贯、预算贴合、节奏、天气与开放时间、餐饮酒店质量打分；`overall < 7.8` 或单维 `< 6.0` 时触发反思重写，**仅当新方案分数严格提升时才采纳**。
- **显式 Termination Gate + 元认知监控**：区分 `passed_early`、`resolved_after_repair`、连续 2 轮无增益 `stalled_no_gain`、`max_repairs_reached`、`needs_user_decision`；若检测到步行模式导致大量餐厅被删，主动给出**一键切换公交/地铁**策略建议。

### 4.2 5 表时空混合 RAG 与临时/稳定记忆分层

位于 [server/rag.py](server/rag.py)，基于单文件 SQLite WAL（跨平台免原生向量插件编译）：

- **真实数据底座**：导入开源基准 `LAMDA-NeSy/ChinaTravel-Sandbox`（CC-BY-4.0，1,159 条真实武汉景点/餐厅/酒店，已完成 BD-09 → GCJ-02 纠偏，见 [import_chinatravel.py](server/scripts/import_chinatravel.py)）+ 2026 官方核验规则覆盖层（[wuhan_knowledge.json](server/data/wuhan_knowledge.json)）。
- **5 张核心表**：
  1. `places_fact`（1,184 条）：门票/人均、6 片区、闭馆日、预约策略、开放时间、招牌菜、来源等级与核验日期。
  2. `place_relations`（382 条）：步行走廊、地铁联游、同日避坑关系边。
  3. `knowledge_chunks` + `chunks_fts`（1,193 条）：全量接入 DashScope `text-embedding-v3`（512 维），采用 **中文二元组 FTS5 BM25 + 向量相似度 RRF 融合 + 来源权威/时效/片区重排**。
  4. `user_memory_items`（**分层防污染**）：区分 **`stable` 稳定画像**（家/公司/日常通勤方式）与 **`ephemeral` 临时上下文**（带宝宝/带老人/赶时间/拉行李，绑定 `thread_id` + TTL 跨会话隔离；当用户说“一个人出门”时自动清理冲突伴游标签）。
  5. `retrieval_feedback`：用户删除/替换站点后的负反馈降权闭环。

### 4.3 深度空间推理与真实动态城市数据源

位于 [server/spatial.py](server/spatial.py)，零静态造假，全部对接真实在线 API 并带离线降级：

- **沿真实路线缓冲区检索（`route_corridor_search`）**：调用高德 `/v5/direction/*` 获取真实道路折线，对 1,184 条 RAG 实体做**点到折线精确投影**（输出 `distanceToRouteM` 与行程进度 `alongProgress`）；查询充电站/停车场时同步沿路线锚点调高德 `/v5/place/around` 检索实时设施 POI，前端 3D 地图自动执行 `GCJ-02 → WGS-84` 纠偏并绘制路线走廊线图层。
- **真实路网等时圈可达性（`isochrone_reachable_search`）**：基于距离加权探测池并发调用高德真实算路核验 `N` 分钟可达点位（夜间自动回退 `10:00` 日间班次基准），输出精确耗时与 **凸包可达多边形（`isochronePolygon`）** 在 3D 地图渲染半透明可达圈。
- **真实动态城市脉搏（`fetch_live_city_pulse`）**：并发融合 **高德 5 条主干道实时 TMC 拥堵与车速**（长江大桥、水果湖-东湖、光谷大道、汉口江滩-江汉路、武汉站-徐东）+ **高德实时天气** + **Open-Meteo 实时 AQI & 未来 6 小时降水概率** + **长江大桥/江汉桥单双号限行**（90 秒缓存，直接展示在顶部 `BannerBar`）。

### 4.4 标准 Streamable HTTP MCP Server（`:8003/mcp`）

位于 [server/mcp_server.py](server/mcp_server.py)，遵循 MCP `2025-06-18` Streamable HTTP 规范（`Mcp-Session-Id`）：
- **10 个 Tools**：`wuhan_rag_search`、`wuhan_nearby_places`、`wuhan_route_corridor_search`、`wuhan_isochrone_reachable`、`wuhan_live_city_pulse`、`realtime_traffic`（高德 5 通道实时 TMC）、`wuhan_traffic_restriction`、`government_service_search`、`agent_memory_get`、`agent_memory_save`。
- **9 个 Resources**：`wuhan://rag/status`、`wuhan://city/live_pulse`、`wuhan://zones/{zone}/places`（6 片区）、`wuhan://users/{user_id}/memory`。
- **1 个 Prompt**：`wuhan_itinerary_brief`。

### 4.5 B 端「空间选址与投资决策 Agent」（新能源超充站 & 连锁茶饮/咖啡）

位于 [server/siting.py](server/siting.py)、[server/api_siting.py](server/api_siting.py) 与 [src/components/SitingStudio.vue](src/components/SitingStudio.vue)，将城市数字孪生从通用聊天问答升级为企业级空间投资决策工作台：

- **多图层高德实时勘察 + 空间去重聚类**：针对武汉 8 大预置核心板块或任意自定义点位，并发拉取高德 v5 竞品（`011100` 充电站 / `050500` 茶饮咖啡，75m 同场站子 POI 自动去重聚类）、物理可落地载体（`150900` 停车场 / 商圈底商）、写字楼、住宅、购物中心、地铁站与实时主干道拥堵指数，内置 QPS 并发门控与 15 分钟图层缓存。
- **确定性五维评分 + 三档财务敏感性 ROI（零 LLM 算账）**：纯 Python 确定性计算 CAPEX 拆解、固定成本及 **保守 / 中性 / 乐观** 三档产出、月净现金流、静态回本周期与年化 ROI，口径直接溯源 **《鄂发改价管〔2024〕77号》** 与 **武汉夏季 14:00–17:00 低谷「三小时挪移」** 官方政策。
- **三态硬约束门控（绝不编造达标方案）**：严格区分 `approved_candidate`（绿灯立项）、`needs_tradeoff`（达标需踏勘）与 `unsat`（预算 / 回本周期 / 竞品上限无解时输出逐项冲突诊断及一键松弛建议）。
- **HITL 人工现场踏勘与 Checkpoint 回滚**：前端 3 标签页工作台（`1. 参数配置` / `2. 选址榜单` / `3. ROI 与踏勘`）支持录入现场实测车位月租、箱变增容费与日产出，实时重算前后 Diff、Dry-Run 预演、幂等审批（`idempotencyKey`）并持久化至 `SQLiteCheckpointer`，随时一键回滚至历史版本；点击候选板块同步在 3D 地图渲染覆盖圈、竞品红标与载体蓝标。

### 4.6 生产级 Agent 工程底座（Context Engineering · Durable Loop · Safe Sandbox · Isolated Subagents）

- **上下文工程（[server/context_engineering.py](server/context_engineering.py)）**：SQLite WAL `ArtifactStore` 自动将超长工具输出/子代理原始数据落盘指针化（`-98.7%` 字符），按需经 `read_artifact` 分节回读；长历史压缩前提取并锚定关键数值约束（预算/回本/租金/枪数/板块名，16 轮召回 `0% → 100%`）；静态系统前缀与动态尾轮后缀解耦，配合规范化 Tool Schema 排序将 6 轮 KV-Cache 前缀复用提升至 `93.4%`。
- **Durable Loop 熔断与工具副作用治理**：`StateGraph` 运行时原生支持 `max_steps`、`max_token_budget` 与 `max_repeat_node` 三重熔断（死循环率 `0%`）；全量 28 个工具均在 `TOOL_GOVERNANCE` 中标注 `read_only / write_reversible / write_irreversible`、幂等与 Dry-Run 能力。
- **受限 Python 财务/空间计算沙箱（[server/sandbox.py](server/sandbox.py)）**：AST 白名单校验、禁 `import/eval/open/while/__dunder__`，内置 `npv/irr/payback_months/compound_growth/haversine_m`，10 项复杂财务精算 `100%` 精确、5 类恶意逃逸 `100%` 拦截。
- **上下文隔离的并行 Subagent 编排**：`evaluate_site_selection` 作为 Orchestrator 并行扇出 N 个 `SiteAuditorSubagent`，子代理内部消化高德多图层原始数据并落盘 Artifact，仅向上返回严格 Pydantic Schema `SiteAuditBrief`（5 候选噪音隔离 `-88.6%`）。

---

## 五、评测体系、可观测性与实测消融实验

### 5.1 三层工程评测 + 可观测闭环

- **第一层（确定性单测，共 114 项）**：Python **81 项**（`test_agent_engineering.py`、`test_siting.py`、`test_history_compaction.py`、`test_llm_resilience.py`、`test_memory_multiturn_eval.py`、`test_spatial.py`、`test_supervisor_graph.py`、`test_critic_and_mcp.py`、`test_rag.py`、`test_travel.py`、`test_state_graph.py`、`test_api_hardening.py`）+ Node **33 项**（`tests/*.test.mjs`）。
- **第二层（任务、轨迹与多轮评测）**：
  - 6 维 Agent 工程与轨迹评测：[server/eval/trajectory_eval.py](server/eval/trajectory_eval.py)（75 轨迹 `Pass@1 / Pass@5 / Pass^5`、Tool F1、KV-Cache 前缀复用、Subagent 降噪、帕累托前沿与失败驱动自进化，结果见 [agent_engineering_report.json](server/eval/agent_engineering_report.json)）
  - 全平台 TDAD 基准：[server/eval_agent_platform.py](server/eval_agent_platform.py)（**14/14，100%**）
  - 多轮指代承接与抗记忆污染：[server/eval/multi_turn_eval.py](server/eval/multi_turn_eval.py)（**6/6，100%**）
  - Badcase 7 类自动归因与成本核算：[server/eval/badcase.py](server/eval/badcase.py)、[server/eval/cost.py](server/eval/cost.py)
- **第三层（在线 Tracing & 成本报表）**：[server/telemetry.py](server/telemetry.py) 记录全链路 OpenTelemetry Span 并持久化至 SQLite WAL（`agent_traces.db`），通过 `GET /api/agent/traces/report` 输出各节点 **P50/P95 延迟、错误率、Token 与 DashScope CNY 成本**，支持 OTLP 一键导出到 **Arize Phoenix**。

### 5.2 实测消融对照实验（`server/eval/metrics_report.json`）

| 对照实验 | 基线组（关闭优化） | 实验组（当前架构） | 实测提升 |
| :--- | :---: | :---: | :---: |
| **实验 A：5 表混合 RAG（12 项武汉票价/闭馆/预约/避坑真值）** | 关 RAG 启发式兜底：**0.0%（0/12）** | 开 5 表混合 RAG：**100.0%（12/12）** | **+100.0%** 事实准确度 |
| **实验 B：单 Agent 全量 25 工具 vs 统一 Supervisor 动态裁剪（16 问）** | 每轮 **25 个工具 / 2,301 tokens**<br/>16 轮预估成本 `¥0.039952` | 每轮均值 **8.1 个工具 / 702.9 tokens**<br/>16 轮预估成本 `¥0.019491` | **-69.5%** 工具 Schema Token<br/>**-51.2%** 费用 · **100%** 跨领域工具隔离 |
| **多轮指代承接与抗记忆污染（6 个多轮场景）** | 无状态 / 混存临时偏好易串台 | Checkpoint 实体承接 + 临时/稳定记忆分层 | **6/6（100%）** 通过 · **0** 记忆污染 |

```bash
# 运行全平台 4-Agent TDAD 评测（14 项基准）
python -m server.eval_agent_platform

# 运行消融对照实验 + 多轮指代/抗污染评测 + Badcase/成本报告
python -m server.eval.ablation_eval

# 运行 6 维 Agent 工程与轨迹评测（输出 server/eval/agent_engineering_report.json）
python -m server.eval.trajectory_eval

# 运行全部 Python 单元测试（81 项；自动选择带依赖的解释器，可用 PYTHON=... 覆盖）
pnpm test:py

# 运行 Node 网关与前端工具单元测试（33 项）
pnpm test

# 一次跑完 Python + Node 全部测试
pnpm test:all
```

### 5.3 外部权威基准：ChinaTravel（ICLR 2026）官方武汉中文真题

使用上游 [`LAMDA-NeSy/ChinaTravel`](https://github.com/LAMDA-NeSy/ChinaTravel) **未修改的官方校验器**（Schema + 25 项常识 + Python DSL 硬约束），在其武汉子集 **15 题**（`human` 全部 9 道真实人类中文需求 + `medium` 6 道多约束题）上实测，两个系统均使用 `qwen-plus`、盲测（规划器看不到标答 `hard_logic_py`）：

| 系统 | Schema | 常识 Micro / Macro | 硬约束 DSL Micro / Macro | **最终通过率** |
| :--- | :---: | :---: | :---: | :---: |
| 纯 LLM 直接生成（基线） | 13.33% | 70.95% / 0.00% | 82.76% / 26.67% | **0.00%（0/15）** |
| 武汉城市智能体（约束解析 + 沙盒落库装配 + 预算自愈） | 100% | 99.75% / 93.33% | 100% / 100% | **93.33%（14/15）** |

> **如何解读（请勿过度宣称）**：样本仅 15 题、单次运行；基线是“把候选数据塞进 prompt 让 LLM 一次性输出 JSON”，对比的本质是 **「落库的确定性装配」vs「无约束生成」**，并非与论文 SOTA Agent 的横向对比。我们的武汉 RAG 底库同样导入自 ChinaTravel-Sandbox（见第八节），因此该成绩衡量的是“在官方沙盒内的可行性与约束满足”，不代表对沙盒外真实世界的泛化。唯一失败用例为地铁换乘到高铁站的时间衔接（`Does not follow Chronological Order`）。
> 复现：`bash scripts/setup-chinatravel.sh && ../ChinaTravel/.venv/bin/python -u server/eval/chinatravel_wuhan_eval.py`，结果写入 [chinatravel_wuhan_report.json](server/eval/chinatravel_wuhan_report.json)。

---

## 六、真实工程踩坑实录（项目演进中的 5 个典型 Case）

1. **坑 1：多日行程出现“1→2→3→4→5”折返与校园食堂/奶茶混入**
   - **根因**：初版在当日景点质心附近取最近两家餐馆，导致午/晚餐扎堆在同一校区，且 `optimize_day_order` 对超过 5 站直接跳过优化。
   - **修复**：引入午餐/晚餐走廊锚点与 ≥600m 间距约束、多起点最近邻 + 2-opt 顺路优化（总里程 `4,471m → 2,886m`，缩短 **35.5%**），叠加高德类型码过滤 + RAG `non_meal` 黑名单（餐饮过滤 **10/10**）。
2. **坑 2：输入预算 ¥1,000 和 ¥5,000，最终报价全都落在 ¥739 附近**
   - **根因**：`schedule_agent` 未把预算档位传入餐厅/酒店候选筛选，且 `infer_hotel_tier` 上限锁死在 ¥480。
   - **修复**：构建 4 档预算映射（`value / comfort / upscale / luxury`）联动 RAG 真实价位区间选店，并修正酒店按房间数而非人数计价（四档预算餐标与房价严格单调递增）。
3. **坑 3：长期记忆“记性太好”导致临时伴游偏好污染下一轮**
   - **根因**：把“今天带老人/带宝宝”这类一次性场景和“家在光谷广场”这类稳定画像混存，导致用户下一轮说“明天我一个人去东湖”仍被旧偏好干扰。
   - **修复**：拆分为 `stable` 与 `ephemeral`（`thread_id` 隔离 + TTL），检测到“一个人/独自”时自动清除冲突伴游临时记忆。
4. **坑 4：等时圈初版在光谷广场查出 0 个 30 分钟公交可达景点**
   - **根因**：探测池先按官方权重排序，把 10km 外武昌老城地标塞满探测池；且深夜时段高德公交无班次返回空结果。
   - **修复**：改为距离优先 + 质量加分探测池，夜间无班次自动回退 `10:00` 日间班次基准，实测稳定返回 6 个可达点 + 8 顶点凸包多边形。
5. **坑 5：架构割裂 + 消融实验自动揪出 2 处隐蔽路由缺陷**
   - **根因**：初版仅多日行程具备 StateGraph/RAG/Critic；首次运行消融 `BadcaseCollector` 时立刻暴露“多日游提公交误拉 `commute_agent`”与“把第一天的餐厅换成…”漏路由两处真 Bug。
   - **修复**：重构为统一 Python Supervisor `StateGraph` 单运行时，并一次性修复路由规则，路由准确率与跨领域工具隔离双双达到 **100%**。
6. **坑 6：长对话后模型响应暴涨至 ~20s 且反复卡死在「正在执行：规划并比较路线。」**
   - **根因**：浏览器历史里混入了早期助手进度占位语和连续 AQI 告警，导致模型模仿旧历史只输出占位句而不触发 `tool_calls`；同时每次请求都新建 TLS 连接且流式读超时过长。
   - **修复**：实现 `compact_history` 上下文裁剪与进度占位语过滤、扩展空承诺正则触发 Reflexion 重试、改为持久保活 `httpx.AsyncClient` + 显式关闭 `enable_thinking` + 首字节超时单次重试，实测 20 条脏历史单轮耗时从 **`19.9s`（卡死）降至 `~2.0s`** 并稳定触发工具调用。

---

## 七、核心接口、目录结构与快速启动

### 7.1 核心 API 端点

| 端点 | 方法 | 说明 |
| :--- | :---: | :--- |
| `/api/agent/status`（兼容 `/api/qwen/status`） | `GET` | 统一 Python Supervisor 运行时状态、4 专家清单与 RAG 指标 |
| `/api/agent/chat` / `/api/agent/chat/stream`（兼容 `/api/qwen*`） | `POST` | 统一多智能体对话（同步 JSON / SSE 流式 `route`·`graph_node`·`delta`·`done`） |
| `/api/agent/spatial/explore` | `POST` | 空间片区/走廊/价位/免预约探索 |
| `/api/agent/spatial/corridor` | `POST` | 沿真实高德路线缓冲区检索（景点/餐饮/充电站/停车场 + 路线走廊几何） |
| `/api/agent/spatial/isochrone` | `POST` | 基于真实路网的 N 分钟等时圈可达性分析（可达点位 + 凸包多边形） |
| `/api/agent/city/pulse` | `GET` | 武汉真实动态城市脉搏（高德 5 通道 TMC + 天气 + Open-Meteo AQI/降水 + 限行） |
| `/api/agent/commute/audit` | `POST` | 多约束出行核验（过江限行 + 目的地闭馆/预约） |
| `/api/agent/memory` / `/api/agent/memory/sync` | `GET` / `POST` | 统一 SQLite 分层记忆查询与前端画像同步 |
| `/api/agent/traces` / `/api/agent/traces/report` / `/api/agent/traces/{trace_id}` | `GET` | OpenTelemetry SQLite 持久化 Span 追踪、P50/P95/CNY 成本报表与单次 Trace 执行树回放 |
| `/api/agent/governance` / `/api/agent/artifacts/{id}` / `/api/agent/sandbox/calc` | `GET` / `POST` | 28 工具读写副作用治理矩阵、落盘 Artifact 分节读取与安全 Python 财务/空间计算沙箱 |
| `/api/agent/threads` / `/api/agent/threads/{id}/history` | `GET` | 对话 Supervisor 状态图 Checkpoint 历史 |
| `/api/siting/catalog` / `/api/siting/evaluate` | `GET` / `POST` | B 端选址场景目录与高德多图层勘察 + 确定性三档 ROI + 三态硬约束门控评估 |
| `/api/siting/hitl` / `/api/siting/rollback` / `/api/siting/threads` | `POST` / `GET` | HITL 现场踏勘覆写重算 Diff、立项审批/驳回与 SQLite Checkpoint 历史回滚 |
| `/api/travel/draft/stream` / `/api/travel/confirm/stream` | `POST` | 多日行程骨架生成（含 Critic/Reflexion）与 HITL 确认后算路校验 SSE |
| `/api/travel/rag/{status,search,nearby,ingest,memory,feedback}` | `GET` / `POST` | 5 表混合 RAG 检索、周边按价选点、入库与负反馈接口 |
| `/mcp`（`:8003`） | `POST` | Streamable HTTP MCP 服务端 |

### 7.2 目录结构

```text
.
├─ server/
│  ├─ supervisor_graph.py       # 统一 Python Supervisor StateGraph（1+5+1 核心智能体 + KV 前缀优化 + 历史压缩）
│  ├─ context_engineering.py    # Context Engineering 运行时（SQLite Artifact 落盘指针化 + 数值锚定压缩 + KV-Cache 前缀构造）
│  ├─ sandbox.py                # AST 受限 Python 财务/空间计算沙箱（npv/irr/payback/haversine，零 I/O）
│  ├─ siting.py                 # B 端选址引擎（并行隔离 Subagent 编排 + 确定性三档 ROI + 三态门控 + Dry-Run/幂等 HITL）
│  ├─ api_siting.py             # `/api/siting/*` 选址评估、HITL 踏勘审批与 Checkpoint 回滚路由
│  ├─ spatial.py                # 沿真实路线缓冲区检索、真实路网等时圈与高德 5 通道 TMC 实时城市脉搏
│  ├─ travel.py                 # FastAPI 应用装配 + 多日行程 StateGraph 子图与 `/api/travel/*` 行程路由
│  ├─ api_agent.py              # `/api/agent/*`、`/api/qwen*` 统一智能体路由（对话/SSE/Trace树/Artifact/沙箱/治理）
│  ├─ api_rag.py                # `/api/travel/rag/*` 混合 RAG 知识与记忆路由
│  ├─ http_client.py            # 进程级共享 httpx 连接池（lifespan 管理）
│  ├─ state_graph.py            # 自研 StateGraph（步数/Token/防死循环熔断 + SQLite WAL Checkpointer）
│  ├─ critic.py                 # 共享 Critic：5 维 Rubric、Grounding、通勤约束核验、元认知
│  ├─ rag.py                    # 5 表 SQLite 时空混合 RAG（FTS5 BM25 + 向量 RRF + 临时/稳定记忆分层 + 负反馈）
│  ├─ mcp_server.py             # 标准 Streamable HTTP MCP Server（10 Tools / 9 Resources / 1 Prompt）
│  ├─ telemetry.py              # OpenTelemetry + SQLite 持久化 Span 树追踪与 P50/P95/CNY 成本报表
│  ├─ eval/                     # 6 维轨迹评测（trajectory_eval）、失败驱动自进化（self_evolution）、消融对照、多轮与 ChinaTravel 基准
│  ├─ gateway.mjs               # 薄 Node.js 边缘网关（静态托管 + 对 /api/agent|travel|siting 代理统一鉴权限流 + 断连取消上游）
│  ├─ cityGateway.mjs           # 边缘安全中间件、高德/天行 Key 隔离代理、MCP 客户端与联网搜索
│  ├─ securityAndMetrics.mjs    # Origin/Token 校验、IP 限流、每日配额与运行指标
│  ├─ eval_agent_platform.py    # 全平台 TDAD 离线评测（14 项）
│  ├─ eval_travel.py            # 多日行程专项 TDAD 评测（7 项）
│  ├─ scripts/import_chinatravel.py  # ChinaTravel-Sandbox 真实数据导入与纠偏脚本
│  ├─ data/                     # wuhan_knowledge.json（2026 官方核验 + 湖北分时电价/选址政策）+ chinatravel_wuhan.json
│  └─ test_*.py                 # 81 项后端单元测试（覆盖 6 维工程能力、选址 ROI/HITL 与防卡死回归）
├─ src/
│  ├─ components/               # SitingStudio（B 端选址 3 标签页工作台）、QwenAssistant、SceneViewer3D、BannerBar、TravelStudio 等
│  ├─ pages/                    # PlatformPage 极简主工作台（空间选址决策 + 出行规划 + 空间图层）
│  └─ utils/                    # 高德代理、城市巡检器、统一记忆、动作互斥与地图工具
├─ tests/                       # 33 项 Node 网关（含鉴权/限流/SSE 集成）与地图单元测试
├─ scripts/                     # test-py.sh（统一 Python 测试入口）、setup-chinatravel.sh（外部基准一键准备）
├─ docker-compose.yml           # 一键编排 Travel+Supervisor、MCP、Gateway 与可选 Phoenix 面板
├─ Dockerfile.travel            # Python 统一智能体运行时镜像
├─ Dockerfile.gateway           # Node.js 边缘网关 + 前端构建镜像
└─ .env.example                 # 环境变量模板（不含真实密钥）
```

### 7.3 本地运行与 Docker Compose 部署

```bash
# 1. 复制环境变量并填入 VITE_MAPBOX_TOKEN / AMAP_WEB_SERVICE_KEY / DASHSCOPE_API_KEY（天行 Key 用服务端 TIANAPI_KEY）
#    非本机部署务必设置 API_ACCESS_TOKEN；置于反向代理之后再设置 TRUST_PROXY=1
cp .env.example .env.local

# 2. 启动统一 Python Supervisor + 空间推理 + 多日行程 + RAG (:8002)
python -m uvicorn server.travel:app --host 127.0.0.1 --port 8002

# 3. 启动 Streamable HTTP MCP Server (:8003)
python -m uvicorn server.mcp_server:app --host 127.0.0.1 --port 8003

# 4. 构建前端并启动薄 Node 边缘网关 (:4173)
pnpm install && pnpm build && node server/gateway.mjs
# 访问 http://127.0.0.1:4173/platform

# 或使用 Docker Compose 一键编排（加 --profile observability 启动 Arize Phoenix :6006）
docker compose --profile observability up --build
```

---

## 八、数据来源与安全声明

| 数据类别 | 来源 | 说明 |
| :--- | :--- | :--- |
| 武汉真实景点 / 餐厅 / 酒店基础库 | `LAMDA-NeSy/ChinaTravel-Sandbox`（CC-BY-4.0） | 1,159 条真实实体，已执行 BD-09 → GCJ-02 纠偏 |
| 核心地标门票 / 闭馆 / 预约覆盖层 | 武汉官方景区与博物馆公开公告（2026 核验） | 覆盖静态基准中的时效变动项 |
| 实时路况 TMC / 路网耗时 / 天气 / POI | 高德开放平台 Web Service | 经服务端 `/api/amap/*` 与 Python 引擎隔离密钥 |
| 实时空气质量与逐小时降水概率 | Open-Meteo | 免密钥实时与预报监测 |
| 公开网络情报 | DashScope Qwen 联网搜索 | 强制附带可核验来源角标 `[1][2]` |
| 安全边界 | 服务端密钥隔离（高德/天行/DashScope 均不进浏览器）+ 网关对 `/api/qwen*`、`/api/agent*`、`/api/travel*`、`/api/amap*`、`/api/tianapi*` 统一 Origin/Token/分级限流/日配额；默认仅按真实连接 IP 限流（`TRUST_PROXY=1` 才信任 `X-Forwarded-For`）；Docker 后端端口仅绑定 `127.0.0.1`，容器以非 root 运行 | `.env.local`、`.venv*/` 与 `*.db` 均已 `.gitignore`，严禁提交真实密钥 |
