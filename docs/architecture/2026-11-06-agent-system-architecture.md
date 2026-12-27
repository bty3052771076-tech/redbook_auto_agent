# 采编智能体整体架构

> 核对日期：2026-11-06（北京时间）。
> 对象：独立程序 `E:/AI/codex/redbook_agent`，源码提交 `730d70ef5b2f4c09b9f58ca9a826da9fca22a2ea`。
> 本文依据源码静态核对，不代表当天已实机验收。没有启动模型、数据库、浏览器或生成任务。
> GitNexus MCP 与本地 CLI 本次均返回“没有已登记仓库”；已有索引文件不能直接作为最新证据，以下使用实际源码核对。
> **最新内存自适应代码已存在，但此前按要求未进行实际运行测试。**

## 1. 先看总览

![采编智能体分层架构总览](2026-11-06-agent-system-architecture.svg)

这是一个**本机运行、受约束的采编智能体**：

- React 负责对话、计划确认、配置和进度展示。
- FastAPI 负责本机会话、计划版本、持续目标和任务入口。
- Workbench 把已确认计划交给无窗口 CLI 子进程。
- LangGraph 决定同步、编排、生成、审核、交付及恢复的状态转移。
- 内置领域工具负责实际采集、写稿、生图、审稿、上传与回读。
- PostgreSQL/pgvector 负责核心结构化状态和 RAG；运行区文件保留图片、稿件及部分操作账本。
- 模型只能在已授权的任务和工具范围内工作，不能自行更改发布权限或绕过来源核验。

**不是**一个任意调用 Shell 的通用聊天机器人，也不是已部署的多智能体集群。
主控、写稿、生图是不同职责和模型绑定，不等于三个独立自治 Agent。

### 1.1 完整模块关系图

图中箭头表示调用或依赖；虚线表示可选接入或外部调用。每个方框是逻辑模块，不一定是独立进程。

```mermaid
flowchart LR
    subgraph ui ["交互层 · React + Vite"]
        chat["对话任务 / 计划编辑"]
        monitor["运行播报 / 草稿审查"]
        manage["模型 / 能力 / 信源 / 图库管理"]
    end
    subgraph api ["本机后端 · FastAPI"]
        entry["本机会话与 API"]
        intent["本地识别 / 可选 LLM 校准"]
        plan["计划版本 / 确认 / 冻结"]
        goal["持续目标 / 用户回合控制"]
        workbench["Workbench / 幂等提交"]
    end
    subgraph worker ["无窗口 CLI 子进程"]
        schedule["LangGraph 状态机"]
        dispatcher["ToolDispatcher 权限与审计"]
        domain["五类内容工作流"]
        models["主控 / 写稿 / 生图适配"]
        delivery["专用 profile 串行交付"]
    end
    subgraph support ["共享能力"]
        sources["统一信源 / AI 专属采集"]
        context["记忆 / RAG / 上下文压缩"]
        extensions["可选 MCP / SKILLS"]
        resources["队列 / 内存准入 / 进程租约"]
    end
    subgraph persistence ["持久化"]
        pg[("PostgreSQL + pgvector")]
        files[("运行区文件与素材")]
    end
    subgraph outside ["外部依赖"]
        feeds["新闻原站 / 可选本地信息服务"]
        providers["模型厂商 / 本机生图代理"]
        xhs["小红书创作者中心"]
    end
    chat --> entry
    monitor -->|"轮询"| entry
    manage --> entry
    entry --> intent
    intent --> plan
    plan --> goal
    goal --> workbench
    workbench -->|"启动 CLI"| schedule
    schedule --> dispatcher
    dispatcher --> domain
    dispatcher --> delivery
    dispatcher -.-> extensions
    domain --> sources
    domain --> models
    schedule --> context
    context --> pg
    schedule --> pg
    entry --> pg
    workbench --> files
    domain --> files
    delivery --> files
    resources -.-> domain
    resources -.-> delivery
    sources -.-> feeds
    models -.-> providers
    delivery -->|"保存与回读"| xhs
```

## 2. 实际部署和进程边界

```text
E:/AI/codex/
├─ redbook_agent/                         独立智能体源码
│  ├─ Start-Agent.cmd                     启动数据库管理脚本和 Uvicorn
│  ├─ backend/                            FastAPI、对话控制、计划、运行展示
│  ├─ frontend/                           React + TypeScript + Vite
│  ├─ tools/redbook_tools/                 内置工作流工具包，随智能体版本管理
│  ├─ tools/RSSHub/                        可选本地服务副本
│  ├─ tools/AIHOT/                         可选本地服务副本
│  ├─ tools/worldmonitor/                  可选服务与地图资源
│  └─ tools/postgresql/                    本机数据库二进制
├─ redbook_runtime/                       默认运行区，不随源码上传
│  ├─ .env.gui                            本机设置及环境变量凭据
│  ├─ data/knowledge/postgresql-local/     PostgreSQL 数据与连接配置
│  ├─ data/models/fastembed/               本地嵌入模型
│  ├─ data/posts/                         稿件 JSON 和图片等产物
│  ├─ data/runs/                          任务、检查点投影、回执与诊断
│  ├─ data/browser/chrome-profile/        专用浏览器状态
│  ├─ data/model_platforms/               模型注册表与凭据存储
│  └─ assets/wool/                        候选图、参考原图、人设图及描改图
└─ redbook_workflow/                      人工表单/CLI 工作流，独立仓库
```

| 边界 | 当前实现 |
| --- | --- |
| 工作台浏览器 | 访问 `http://127.0.0.1:8786`，不直接承担平台上传 |
| Web 服务进程 | Uvicorn + FastAPI；生产静态资源来自 `frontend/dist`，日常启动不要求 Vite 开发服务器 |
| 任务执行进程 | Workbench 通过 `subprocess.Popen` 启动 CLI，Windows 使用 `CREATE_NO_WINDOW` |
| 后端后台线程 | 接收子进程日志；持续目标控制线程处理待应用指令 |
| PostgreSQL | 独立数据库进程；启动脚本负责启动，应用使用 app/migration 不同权限角色 |
| 领域并发 | 任务进程内部使用线程池及有界队列；不是 Celery/Redis 分布式队列 |
| 专用浏览器 | Playwright 使用指定 profile；平台写入串行，不能被默认浏览器或人工占用同一 profile 替代 |
| 外部本机服务 | RSSHub、World Monitor 等按配置接入；已集成的进程租约只回收项目拥有且已无人使用的服务 |
| 旧工作流 | 智能体使用自己的 `tools/redbook_tools` 副本，不从旧仓库动态导入；两边代码不自动同步 |

当前 `configure_runtime()` 明确检查运行区为现有 E 盘目录并检查 PostgreSQL 凭据。
这是面向本机的实现，不能据此声称已经支持任意目录、Linux、多租户公网或多服务器部署。

## 3. 从一句话到可执行计划

```mermaid
flowchart TD
    input["用户发送消息"] --> route["ConversationService：识别回合意图"]
    route -->|"新任务"| rules["本地关键词 / 正则解析栏目、数量和条件"]
    route -->|"继续 / 修改 / 暂停 / 查询"| goals["关联已有目标与执行记录"]
    rules --> candidate["计划草案"]
    candidate -.->|"用户点击大模型校准"| llm["RecognitionService 调用主控模型"]
    llm --> validate["结构化校验 / 差异与提示"]
    validate -->|"用户采用"| edit["PlanService 保存新版本"]
    candidate -->|"直接编辑"| edit
    edit --> confirm["用户确认执行"]
    confirm --> freeze["冻结计划、模型、能力与上下文"]
    freeze --> submit["Workbench 幂等提交"]
    goals -->|"有未确认修改"| pending["等待用户确认，不沿用旧版执行"]
    goals -->|"原运行仍活跃"| progress["返回当前进度，不另起一批"]
    goals -->|"确认原目标续跑"| resume["恢复原目标和检查点"]
    resume --> submit
```

### 3.1 三层身份

| 身份 | 含义 | 作用 |
| --- | --- | --- |
| Conversation / 对话 | 多条消息、多个计划或目标 | 维持交互历史 |
| Goal / 目标 | 如“今天 10 条新闻 + 1 篇 AI 讯息” | 记录目标、剩余数量、计划修订和控制回合 |
| Run / Attempt / 执行尝试 | 某次启动或续跑 | 记录实际执行、模型快照、阶段和产物证据 |

因此，“继续”应当关联原目标与产物，而不是重新解释为一批相同的新任务。
跨日继续会核对原目标日期，防止把旧稿计为今日新稿。

### 3.2 确认与安全边界

- 本地识别是第一层；点击大模型校准才走相应模型请求。
- 校准候选不会自动获得执行权；用户可以修改、采用或放弃。
- 计划有版本、语义摘要和幂等键，避免旧页面覆盖新计划或重复点击启动两次。
- 运行前冻结角色模型和能力快照；修改默认配置不应偷偷改变在途任务。
- 持续目标控制线程每约 0.5 秒处理待应用指令；真正暂停在安全操作边界执行。
- 启动前对 PostgreSQL 做就绪检查；不可用时报告错误，不静默换用 SQLite。

## 4. LangGraph 编排和恢复

以下为真实节点名称；为可读性，图中合并了部分条件分支，精确分支见 `_build_graph()`。

```mermaid
flowchart TD
    start["开始 / 从持久检查点恢复"] --> sync["sync_context：历史、偏好、知识库"]
    sync -->|"尚未编排"| planning["plan：主控编排及可选只读工具"]
    planning --> sync
    sync -->|"需要新产物"| generate["generate：按栏目生成"]
    sync -->|"已有产物"| review["review：内容、图像与证据核验"]
    sync -->|"已审核且待交付"| upload["upload：只交付合格且尚未确认的稿件"]
    generate -->|"有产物"| review
    generate -->|"可恢复失败"| recover["recover：分类错误并保留状态"]
    review -->|"有合格稿"| upload
    review -->|"无合格稿"| recover
    upload -->|"交付完成或平台终止类错误"| nextJob["next_job：记录本栏目状态"]
    upload -->|"其他可恢复缺口"| recover
    recover --> nextJob
    nextJob -->|"还有栏目"| sync
    nextJob -->|"本轮结束"| finish["finish：completed / partial / blocked 等结果"]
    sync -->|"准备被阻断或供应商暂停"| finish
    generate -->|"供应商暂停"| finish
    review -->|"供应商暂停"| finish
    nextJob -.->|"持久调度边界"| driver["外层驱动检查保留产物和可重试缺口"]
    driver -.->|"允许继续的下一轮"| sync
```

### 4.1 主控模型并非每个步骤的唯一决策者

`controller_plan` 根据已确认任务和可用能力提出任务顺序、编辑提示以及获准的只读工具调用。
LangGraph 的可执行节点、权限、状态转换、平台写入规则仍由代码控制。

各栏目主要通过一个调度图顺序推进；**栏目内部**可以并发采集、写稿和生图。
不能将“10 篇新闻并发生产”理解为“10 个智能体同时操作小红书”。

### 4.2 四层保留与恢复

| 层级 | 保存内容 | 为什么需要 |
| --- | --- | --- |
| 目标与回合账本 | 用户要求版本、剩余任务、待应用的暂停/修改 | 避免续跑丢失最新指令 |
| LangGraph PostgreSQL 检查点 | 图状态、待执行节点和节点写入 | 从持久边界恢复编排 |
| 逐篇产物与阶段缓存 | `agent.task_artifacts`、`news_work_items`、`news_stage_cache` | 长节点中途失败也尽量保留已经完成的稿件和阶段 |
| 平台动作与回执 | 内容版本、专用 profile、动作、平台观察结果 | 防止把“未读到结果”误判成“没有上传”，造成重复写入 |

本地 `data/runs/agent/<run_id>/checkpoint.json` 是可读的检查点投影/审计材料，
**不是独立智能体唯一的恢复依据**。

平台写入不确定、登录失效、平台风控/限制、数据库或模型在途状态不确定时，系统仍会停在可核对边界。
“尽量补齐目标”不是忽略外部副作用和权限继续无限重试。

## 5. 内容生产与信源链路

```mermaid
flowchart LR
    task["冻结的栏目任务与检索词"] --> select["栏目路由"]
    select --> news["每日新闻"]
    select --> digest["每日 AI 讯息"]
    select --> wow["每日我去"]
    select --> wool["AI 鸡蛋"]
    select --> map["全球事件关注图"]
    news --> common["统一 API / RSS 信源"]
    wow --> common
    map --> common
    digest --> aiSources["AI 专属信源与检索计划"]
    wool --> benefits["福利来源及有效期核验"]
    common --> evidence["清洗 / 原文证据 / 日期 / 同事件查重"]
    aiSources --> evidence
    benefits --> evidence
    evidence --> write["总结正文 / 标题 / 评价"]
    write --> visual["按栏目选择配图或渲染"]
    visual --> check["事实与完整性审核"]
    check --> artifact["逐篇保存产物和审核结果"]
```

| 栏目 | 筛选与文本 | 图片机制 |
| --- | --- | --- |
| 每日新闻 | 默认主题与用户方向、读者历史软偏好；自动窗口策略；来源、时间和重复检查 | 由绑定生图适配器生成，与新闻事实和评价关联 |
| 每日 AI 讯息 | AI 专属采集、排序和增量去重，优先具体模型/厂商事件；近两天；平台正文不超过 800 字符 | **本地卡片渲染**，不是每一页都调用生图模型 |
| 每日我去 | 复用新闻生产链，但筛选反常事件；严格核验旧闻、标题带栏目标识、戏谑评价 | 恶搞但避免恶心的生成提示词 |
| AI 鸡蛋 | 优惠/额度/试用信息、可领取条件与有效期 | 人工批准的参考原图 + 厂商人设图，双图描改 |
| 全球事件关注图 | 事件证据、地理位置、选题与翻译 | 本地底图/地理渲染，使用地图资源，不靠模型凭空画地图 |

### 5.1 信源不是只靠 World Monitor

- `sources/registry.py` 管理审阅后的公开来源配置。
- `sources/service.py` 复用原 API 采集回调，加入 RSS/Atom 与可选 World Monitor 摘要补充。
- `ai_digest/` 另有面向 AI 动态的来源、检索计划、采集器、排序和增量去重。
- RSSHub、AIHOT、World Monitor 是可选的本地信息依赖；未配置、未部署或请求失败时不能视为可用。
- 聚合来源返回的是线索，不能自动获得“官方/真实/新鲜”的身份，仍需下游核验。
- `sources/diagnostics.py`、`health.py` 区分缺配置、无近期材料、限流和请求失败。
- 本文描述接入能力，不宣称当天所有信源都健康；此次未对新闻网站发请求。

### 5.2 审核和修复

审核不只是“让模型给一分”，包含文本长度、事件日期、事实证据、重复事件、
图片文件有效性、图文对应和平台保存证据等不同检查。

图片“分数仅参考”不是绕过图片缺失或事实错误的总开关。
通过审核的稿件可单独交付；未通过的稿件保留原因，由剩余任务修复/补齐，
但平台写入不确定属于另一类问题，不能用重传合格稿的方式解决。

## 6. 模型、队列和内存

```mermaid
flowchart TD
    binding["默认角色 / 本次覆盖"] --> frozen["冻结连接、模型、协议与参数"]
    frozen --> controller["主控：校准 / 编排 / 压缩"]
    frozen --> writer["写稿：正文 / 摘要 / 编辑修复"]
    frozen --> image["生图：生成 / 双参考图编辑"]
    controller --> textAdapter["文本协议适配"]
    writer --> textAdapter
    textAdapter --> protocols["Chat Completions / Responses / Anthropic Messages"]
    protocols --> vendors["MiniMax 或配置的其他厂商"]
    image --> imageAdapter["专用图像适配"]
    imageAdapter --> imageVendors["CC Switch / OpenCodex / MiniMax 等"]
    queues["ModelWorkQueues：文本和图片分别排队"] -.-> textAdapter
    queues -.-> imageAdapter
    capacity["PostgreSQL 模型请求租约"] -.-> queues
    memory["系统内存采样与共享准入"] -.-> queues
    memory -.-> embedding["嵌入小批次"]
    memory -.-> browser["浏览器 / 本地服务启动"]
```

- 连接、模型、能力验证、默认角色与当前任务冻结快照是不同对象。
- 模型凭据可通过环境变量引用；新增平台保存的凭据走本机 `CredentialStore`，Windows 使用 DPAPI。
  这不意味着 `.env.gui` 等所有配置文件都已加密。
- 文本协议支持 OpenAI Chat Completions、OpenAI Responses、Anthropic Messages；
  生图另走明确支持的适配器，不能将任意兼容文本端点当成生图端点。
- MiniMax 当前代码对相应型号有独立推理等级、输出上限、超时和并发配置。
  更换型号仍需验证，不属于“所有模型完全等价”。
- CC Switch 生图适配只读当前路由/登录信息；不要求启动 OpenCodex，不应修改其他客户端正在使用的配置。
- “主控/写稿/生图”三种角色不表示视觉审核一定存在一个独立的第四个角色下拉框；
  审核由实际视觉配置和 `image.review` 适配决定。

### 6.1 当前并发不是简单地改线程数

`ModelWorkQueues` 分离文本与图片执行器，以信号量限制待提交任务数；
`ModelCapacityStore` 在 PostgreSQL 中记录跨进程模型请求租约。
远端结果未知的请求不能仅凭本地超时就释放为“空闲额度”。

内存控制进一步通过共享文件锁/租约限制实际操作准入，影响新请求和嵌入批次：

| 状态 | 实现意图 |
| --- | --- |
| normal | 在原配置及厂商上限内放行 |
| tight / unknown | 使用保守准入和较小批次 |
| critical | 等待资源恢复后再启动新的高内存操作 |
| 恢复 | 使用多次采样与恢复等待，避免并发数反复跳变 |

内存状态依据可用物理内存及 Windows 提交余量等指标。
它**不是**操作系统级硬内存上限，不会保证进程绝不 OOM，也不是强制杀掉已经发出的远端请求。

本地嵌入模型在每个 Python 进程内懒加载缓存，限制线程和批次；
不能据此宣称所有进程共享同一份模型对象，独立嵌入服务尚未启用。
这些最新优化仍需实际负载验证。

## 7. PostgreSQL、知识库和记忆

### 7.1 数据归属

| 存储 | 真实对象 | 职责 |
| --- | --- | --- |
| PostgreSQL `agent` | `conversations`、`messages`、`compaction_snapshots` | 对话、原始消息与版本化压缩摘要 |
| PostgreSQL `agent` | `conversation_goals`、`conversation_turns`、`goal_artifact_links` | 持续目标、控制回合和目标产物关联 |
| PostgreSQL `agent` | `task_artifacts` | 逐篇保留，长阶段失败时不整批丢弃 |
| PostgreSQL `agent` | `news_stage_cache`、`news_work_items` | 阶段缓存和工作项状态 |
| PostgreSQL `agent` | `model_request_leases` | 跨进程模型在途请求协调 |
| PostgreSQL `agent` | `capability_settings`、`resource_versions`、`capability_snapshots`、`capability_calls`、`resource_changes` | 工具/MCP/Skill/记忆配置、快照与审计 |
| PostgreSQL `agent` | `draft_reviews` | 人工草稿审查记录 |
| PostgreSQL `knowledge` | `documents`、`document_versions`、`chunks`、`document_policies`、`feedback`、`ingestion_runs` | 文档、索引、用途隔离和反馈 |
| PostgreSQL 默认 schema | LangGraph `checkpoints`、`checkpoint_blobs`、`checkpoint_writes` 等 | 官方 PostgresSaver 检查点 |
| 本地运行区文件 | `post.json`、图片、地图、来源快照、平台证据、模型注册表、日志 | 大文件、产物与可读诊断 |
| 本地平台动作账本 | `data/runs/platform/delivery-actions.json` | 平台外部副作用状态；**当前不是 PostgreSQL 表** |
| 专用浏览器目录 | profile、Cookie 等 | 账号登录态；不应进入 RAG 或 Git |

**PostgreSQL 目前确实承担核心架构职责，但不是所有数据都在数据库里。**
没有在这条运行链中发现作为核心任务队列的 Redis、Kafka 或 Celery。

### 7.2 RAG 实际流程

```mermaid
flowchart LR
    posts["本地稿件与元信息"] --> ingest["增量导入 / 内容哈希 / 版本"]
    ingest --> documents[("knowledge.documents")]
    documents --> chunk["文本分块"]
    chunk --> embed["本地 MiniLM / FastEmbed / ONNX"]
    embed --> vectors[("knowledge.chunks · vector 384")]
    query["当前任务检索问题"] --> queryEmbedding["同模型查询向量"]
    queryEmbedding --> semantic["pgvector 余弦距离检索"]
    vectors --> semantic
    query --> lexical["pg_trgm 文本相似度检索"]
    documents --> lexical
    semantic --> fusion["RRF 排名融合 / 账号与用途过滤"]
    lexical --> fusion
    fusion --> context["来源可追踪的知识上下文"]
    context --> task["查重 / 风格参考 / 任务辅助"]
```

嵌入模型：`sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`，384 维，
经 FastEmbed 使用 ONNX 版本，模型缓存留在 E 盘。

当前主流程 `prepare_local_knowledge_snapshot()` 重点增量导入本地稿件。
历史表现另由已发布指标分析提供给编排和选题。
不能仅因“有知识库”就断言平台活动、全部评论、所有网站原文都已自动完整入库。

检索有账号命名空间、文档版本、允许用途与排除策略。
生成的旧稿可作为查重或风格参考，**不能充当新新闻事实证据**。
向量索引未完成或模型不可用会报告阻断，而非悄悄退回没有向量的搜索。

### 7.3 记忆与上下文压缩

```mermaid
flowchart TD
    raw["PostgreSQL 原始消息"] --> build["ContextBuilder"]
    goal["当前目标 / 计划 / 执行事实"] --> build
    memory["按账号、栏目、对话筛选的显式记忆"] --> build
    snapshot["最新有效摘要"] --> build
    rag["任务 RAG 命中"] --> build
    build --> budget["按模型窗口预留输出和安全余量"]
    budget -->|"可发送"| model["本次模型请求"]
    budget -->|"需要压缩"| group["按完整对话组整理旧消息"]
    group --> keep["保留最新用户输入、未解决工具调用与待确认要求"]
    keep --> summary["模型生成结构化摘要"]
    summary --> verify["验证证据引用、压缩收益与版本冲突"]
    verify --> save["保存不可变摘要快照"]
    save --> build
    verify -->|"仍过长或冲突未解决"| wait["保留断点，报告需处理状态"]
```

设计借鉴长对话智能体的压缩思路，但不能称为 Codex 内部实现的完整复刻：

- 保留原始消息，摘要是派生版本，不覆盖原文。
- 不拆散工具调用与工具结果。
- 大体积工具结果转为产物引用，二进制图片不反复塞入上下文。
- 以宿主账本为准保存完成数量、权限、平台回执等事实，摘要无权重新定义这些内容。
- 显式遗忘的记忆还要从后续上下文与摘要筛选中排除，避免旧摘要重新带回。
- Token 预算会结合估算及用量校准；不能把所有模型输入的估算都视作精确 tokenizer 计数。

## 8. 工具、MCP 与 SKILLS

```mermaid
flowchart LR
    center["能力中心"] --> registry["登记 / 启用 / 健康 / 版本"]
    registry --> snapshot["冻结当前任务能力快照"]
    snapshot --> dispatch["ToolDispatcher"]
    dispatch -->|"内置绑定"| builtin["17 项内置能力"]
    dispatch -.->|"获准阶段只读调用"| mcp["MCPRuntime / MCPManager"]
    dispatch -.->|"参考正文和资源读取"| skills["SkillCatalog / skill_runtime"]
    dispatch --> audit[("PostgreSQL 调用审计")]
    mcp --> local["项目 MCP：状态 / 新闻检索 / 知识检索"]
    mcp -.-> remote["用户配置的 stdio / Streamable HTTP 服务"]
    skills --> materials["SKILL.md 和获准的附属资源"]
```

| 能力组 | 代表工具 |
| --- | --- |
| 准备 | `account.sync`、`news.search`、`ai.search`、`wool.search` |
| 栏目生成 | `news.generate`、`ai.generate`、`wow.generate`、`wool.generate`、`global_map.generate` |
| 图文模型 | `writer.generate`、`image.generate`、`image.review` |
| 审核与交付 | `content.review`、`xhs.drafts.save_batch`、`xhs.drafts.read` |
| 编排与恢复 | `controller.plan`、`artifacts.read` |

重要限制：

- 17 是内置目录条目数，**不代表当前账号 17 项都已健康可用**。
- 调用检查启用状态、阶段、依赖与撤销状态，并保存父子调用、耗时和结果摘要。
- 目前 MCP 的任务自动调用路径强调已批准的只读工具，准备/证据阶段每阶段最多选择 3 项。
- MCP 接口存在不等于默认有任意远程服务器连接。
- Skill 模式支持 off/auto/manual；人工最多选 3 个。
- Skill 的正文和读取资源是参考输入，不会仅因文档中写了一条命令就自动获得 Shell 执行权限。
- 独立 CLI 工具仍可人工使用，但不等于对话模型拥有无限制终端。

## 9. 平台草稿交付状态机

```mermaid
flowchart TD
    approved["审核通过的稿件与内容版本"] --> ledger["查平台动作账本 / 当前回执"]
    ledger -->|"已确认同版本保存"| reuse["复用回执，不再次上传"]
    ledger -->|"尚未提交"| lock["获取跨进程上传锁和浏览器准入"]
    ledger -->|"之前提交结果未知"| reconcile["先核对原草稿"]
    lock --> profile["打开指定持久 profile"]
    profile --> write["逐篇填写 / 上传 / 保存草稿"]
    write --> readback["读取平台实际标题、正文、图片与状态"]
    readback -->|"有足够正向证据"| saved["saved_draft：保存回执和本地产物状态"]
    readback -->|"无法确认"| uncertain["uncertain：保留证据，停止盲目重传"]
    profile -->|"登录 / 验证 / 风控限制"| stop["需要人工或外部状态恢复"]
    reconcile -->|"确认已保存"| saved
    reconcile -->|"有证据允许补传"| lock
    reconcile -->|"仍然不确定"| uncertain
```

当前独立 GUI 对公开发布有明确拦截：
`backend/app.py` 的消息/确认入口和 `ConversationService` 都会拒绝公开发布计划。
底层 CLI 工具包仍包含发布、草稿管理和批量发布能力，不能把它们画成 GUI 已开放功能。

在明确启用底层发布链路时，`upload_batch()` 的小红书公开发布分支先逐篇保存，
再用一次持久浏览器会话串行处理批量发布。
**默认草稿交付分支并不因此变成多篇并行上传。**

状态“本地生成”“审查通过”“平台已保存”“平台回读确认”“已公开发布”互不等价。
平台反自动化限制也不会因为改用批处理、换模型或多重重试而自动消失。

## 10. 可观测性、配置与风险边界

| 机制 | 当前实际情况 |
| --- | --- |
| 用户进度 | 前端可见时约 2 秒轮询，页面隐藏时约 15 秒；读取简版任务状态并按需加载历史 |
| SSE | 后端存在 `/api/runs/{run_id}/stream`；当前前端主进度路径仍是轮询，没有使用 WebSocket |
| 技术日志 | 子进程标准输出由 Workbench 接收、脱敏、保存；前端分页读取 |
| 业务完成判断 | 查看持久化业务终态和平台回执，不只看 CLI 退出码 |
| 上下文 | 保存摘要版本、输入组成和用量信息；不展示模型隐藏推理 |
| 资源 | `/api/resources` 及运行详情提供内存压力、可用量和在途操作信息 |
| 本机安全 | 精确 Host/Origin 检查、会话 Cookie、写入请求校验头、CSP 等 |
| 密钥 | 本地环境配置与凭据存储，不需要发送到前端作为普通显示字段；审计摘要需脱敏 |
| 并发规模 | 单个 Workbench 实例通过空闲检查限制活跃工作；不是多租户高吞吐作业平台 |
| 数据库故障 | 明确报错与保留状态，不把无法读取数据库当作“没有历史”继续生成 |
| 内存优化验收 | 源码已加入，节省幅度和真实负载稳定性尚未实测 |
| 此次核对边界 | 没有验证当前登录态、模型额度、信源健康、数据库实际行数或当天任务成功率 |

## 11. 源码导航

以下路径相对于 `redbook_agent`，便于从架构追踪实际实现。

| 主题 | 文件与关键入口 |
| --- | --- |
| 启动与运行区 | [Start-Agent.cmd](../../Start-Agent.cmd)、[backend/settings.py](../../backend/settings.py) |
| API 与本机安全 | [backend/app.py](../../backend/app.py)：`local_only`、`authenticated`、`confirm_plan` |
| 前端工作台 | [App.tsx](../../frontend/src/App.tsx)、[RunProgress.tsx](../../frontend/src/RunProgress.tsx)、[api.ts](../../frontend/src/api.ts) |
| 持续对话 | [conversation_service.py](../../backend/conversation_service.py)：`handle_message`、`process_pending` |
| 计划与校准 | [plan_service.py](../../backend/plan_service.py)、[task_recognition.py](../../backend/task_recognition.py) |
| 任务启动 | [web_service.py](../../tools/redbook_tools/apps/web_service.py)：`Workbench.execute_agent_plan`、`submit`、`_run` |
| CLI 绑定 | [cli.py](../../tools/redbook_tools/apps/cli.py)：`editorial_agent_command` |
| 执行图 | [editorial_agent.py](../../tools/redbook_tools/src/agent/editorial_agent.py)：`_build_graph`、`run_editorial_agent` |
| 逐篇保留 | [artifact_store.py](../../tools/redbook_tools/src/agent/artifact_store.py)、[stage_store.py](../../tools/redbook_tools/src/workflow/stage_store.py) |
| 新闻生产 | [create_post.py](../../tools/redbook_tools/src/workflow/create_post.py)、[news_discovery.py](../../tools/redbook_tools/src/workflow/news_discovery.py) |
| 统一采集 | [sources/service.py](../../tools/redbook_tools/src/sources/service.py)、[registry.py](../../tools/redbook_tools/src/sources/registry.py) |
| AI 讯息 | [ai_digest/collect.py](../../tools/redbook_tools/src/ai_digest/collect.py)、[rank.py](../../tools/redbook_tools/src/ai_digest/rank.py)、[render.py](../../tools/redbook_tools/src/ai_digest/render.py) |
| 图片与栏目 | [images/auto_image.py](../../tools/redbook_tools/src/images/auto_image.py)、[wool/image_edit.py](../../tools/redbook_tools/src/wool/image_edit.py)、[global_map/workflow.py](../../tools/redbook_tools/src/global_map/workflow.py) |
| 模型管理 | [model_platforms/store.py](../../tools/redbook_tools/src/model_platforms/store.py)、[runtime.py](../../tools/redbook_tools/src/model_platforms/runtime.py) |
| 能力管理 | [capabilities/registry.py](../../tools/redbook_tools/src/agent/capabilities/registry.py)、[dispatcher.py](../../tools/redbook_tools/src/agent/capabilities/dispatcher.py)、[execution.py](../../tools/redbook_tools/src/agent/capabilities/execution.py) |
| RAG | [knowledge/store.py](../../tools/redbook_tools/src/knowledge/store.py)、[embeddings.py](../../tools/redbook_tools/src/knowledge/embeddings.py)、[ingest.py](../../tools/redbook_tools/src/knowledge/ingest.py) |
| 上下文与记忆 | [context_builder.py](../../tools/redbook_tools/src/agent/context_builder.py)、[compaction.py](../../tools/redbook_tools/src/agent/compaction.py)、[memory_service.py](../../tools/redbook_tools/src/agent/memory_service.py) |
| 资源和并发 | [resources.py](../../tools/redbook_tools/src/workflow/resources.py)、[model_queues.py](../../tools/redbook_tools/src/workflow/model_queues.py)、[model_capacity.py](../../tools/redbook_tools/src/workflow/model_capacity.py) |
| 平台交付 | [concurrency.py](../../tools/redbook_tools/src/publish/concurrency.py)、[delivery_state.py](../../tools/redbook_tools/src/publish/delivery_state.py)、[playwright_steps.py](../../tools/redbook_tools/src/publish/playwright_steps.py) |

## 12. 总结

当前形态是：**有持续目标、真实持久化、领域工具和安全边界的采编智能体，运行在本机单体控制服务与独立任务子进程之上。**

已经具备对话、可编辑计划、模型分工、MCP/Skill 接口、RAG、上下文压缩、逐篇保留、
恢复和平台草稿交付的实现；它不是“一个提示词直接操作所有外部服务”，
也不是已经验收的全自动公开发布平台。

