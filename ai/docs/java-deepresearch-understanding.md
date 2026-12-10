# spring-ai-alibaba-deepresearch（StateGraph 版）逐节点理解报告

> 面向读者：熟悉 Java/Spring、正在学习 Python 与 LangGraph 的工程师。
> 目标：照着本报告能亲手写出 Python 版第一个里程碑（planner / researcher / reporter + 图组装 + 状态模型）。
>
> **重要路径勘误**：任务给出的路径 `/Users/zhangyu/Code/study/ai/spring-ai-project/spring-ai-alibaba-deepresearch` 是一个基于 ReactAgent/Interceptor 的精简实验版（仅 3 个 Java 文件），**不是**任务描述的 StateGraph 多节点版。真正的 StateGraph 版源码在：
> **`/Users/zhangyu/Code/open-source/ai/deepresearch`**（artifact `spring-ai-alibaba-deepresearch:0.1.0-SNAPSHOT`，依赖 `spring-ai-alibaba-graph-core:1.0.0.4`，包名 `com.alibaba.cloud.ai.example.deepresearch`）。
> 下文所有路径均以此为根，JAVA 根 = `/Users/zhangyu/Code/open-source/ai/deepresearch/src/main/java/com/alibaba/cloud/ai/example/deepresearch`，RES = `/Users/zhangyu/Code/open-source/ai/deepresearch/src/main/resources`。

---

## 1. 全局拓扑概览（地图）

图的组装唯一入口：`JAVA/config/DeepResearchConfiguration.java` 的 `@Bean StateGraph deepResearch(...)`（L168–L288）。并行节点块 `researcher_0..N` / `coder_0..N` 由 `configureParallelNodes`（L290–L317）按配置数量循环 `addNode` + `addEdge` 生成。

### 1.1 节点清单（一句话职责）

| 节点名 | 实现类（均在 `JAVA/node/`） | 职责 |
|---|---|---|
| `short_user_role_memory` | ShortUserRoleMemoryNode.java | 从历史提问抽取"用户角色画像"写入 `short_user_role_memory`，供后续节点注入 SystemMessage |
| `coordinator` | CoordinatorNode.java | 意图识别：寒暄直接回答；研究类问题触发 `handoff_to_planner` 工具调用 → 进入流水线，否则 END |
| `rewrite_multi_query` | RewriteAndMultiQueryNode.java | 查询压缩/改写（RewriteQueryTransformer）+ 多查询扩展（MultiQueryExpander），产出 `optimize_queries` |
| `background_investigator` | BackgroundInvestigationNode.java | 对每个优化查询做联网搜索 + LLM 汇总，产出 `background_investigation_results` 与 `site_information` |
| `user_file_rag` | RagNode（ragNodeService 工厂创建） | 用户上传文件的 RAG 检索，产出 `rag_content` |
| `planner` | PlannerNode.java | 流式生成 Plan JSON（写入 `planner_content`，不解析） |
| `information` | InformationNode.java | 用 BeanOutputConverter 解析 `planner_content` → `current_plan`；失败则回炉 planner；决定去 human_feedback / research_team |
| `human_feedback` | HumanFeedbackNode.java | interrupt 点：等待人工批准计划或给出修改意见 |
| `research_team` | ResearchTeamNode.java | 循环中枢：检查所有 step 是否执行完毕，未完 → parallel_executor，全完 → professional_kb_decision |
| `parallel_executor` | ParallelExecutorNode.java | 分发器：把未执行的 RESEARCH 步骤轮询标记给 researcher_i，PROCESSING 步骤（待研究全部完成后）标记给 coder_i |
| `researcher_0..3` | ResearcherNode.java | 认领分配给自己的步骤，预搜索 + LLM 研究，写回 step 的 executionRes/Status |
| `coder_0..3` | CoderNode.java | 认领 PROCESSING 步骤，用 PythonReplTool 执行代码计算，写回 step |
| `professional_kb_decision` | ProfessionalKbDecisionNode.java | 判断是否需要专业知识库检索（写 `use_professional_kb`） |
| `professional_kb_rag` | RagNode（工厂创建） | 专业知识库 RAG，产出 `rag_content` |
| `quality_check` | QualityCheckNode.java | 检查所有 step 结果非空 → reporter，否则 research_team。**当前是孤儿节点：图中没有任何入边指向它**（见 §6.7） |
| `reporter` | ReporterNode.java | 汇总背景调查 + 计划 + 各 researcher/coder 成果，流式生成 `final_report` |

### 1.2 边与条件路由

普通边（DeepResearchConfiguration.java L254–L278、L305、L315）：

```
START -> short_user_role_memory
planner -> information                 （直接边）
user_file_rag -> background_investigator（直接边）
professional_kb_rag -> reporter         （直接边）
parallel_executor -> researcher_i / coder_i（每个并行节点各一条，形成扇出）
researcher_i / coder_i -> research_team （扇入回环）
reporter -> END
```

条件边：每个 `*Dispatcher`（`JAVA/dispatcher/`）都只是**读取节点写入的 `*_next_node` 状态键**（如 `InformationDispatcher` 读 `information_next_node`，L30–L33），路由决策实际发生在节点内部。唯一例外是 `ProfessionalKbDispatcher`，直接读 `use_professional_kb` 布尔值。

| 源节点 | Dispatcher | 目标映射 |
|---|---|---|
| short_user_role_memory | ShortUserRoleMemoryDispatcher | coordinator / END |
| coordinator | CoordinatorDispatcher | rewrite_multi_query / END |
| rewrite_multi_query | RewriteAndMultiQueryDispatcher | background_investigator / user_file_rag / END |
| background_investigator | BackgroundInvestigationDispatcher | planner / reporter / END |
| information | InformationDispatcher | reporter / human_feedback / planner / research_team / END |
| human_feedback | HumanFeedbackDispatcher | planner / research_team / END |
| research_team | ResearchTeamDispatcher | professional_kb_decision / parallel_executor / END |
| professional_kb_decision | ProfessionalKbDispatcher | professional_kb_rag / reporter / END |
| quality_check | QualityCheckDispatcher | reporter / END（节点还会写 research_team，但映射表里没有 → 若可达会抛错） |

### 1.3 interrupt 点

只有一个：`ChatController` 构造器（`JAVA/controller/ChatController.java` L85–L91）编译图时 `.interruptBefore("human_feedback")`（L87），配合 MemorySaver checkpoint。恢复见 §4.2。

### 1.4 Mermaid 总览

```mermaid
flowchart TD
    START((START)) --> SUREM[short_user_role_memory<br/>用户角色画像]
    SUREM -->|coordinator/END| CO[coordinator<br/>意图识别]
    CO -->|rewrite_multi_query/END| RMQ[rewrite_multi_query<br/>查询改写+扩展]
    RMQ -->|background_investigator| BI[background_investigator<br/>背景调查]
    RMQ -->|user_file_rag| UFRAG[user_file_rag<br/>上传文件RAG]
    UFRAG --> BI
    BI -->|planner| PL[planner<br/>生成计划JSON]
    BI -->|reporter 浅搜直出| RP[reporter<br/>生成最终报告]
    PL --> IF[information<br/>解析计划/容错]
    IF -->|反序列化失败→回炉| PL
    IF -->|需人工审批| HF[/human_feedback<br/>⚡interruptBefore/]
    IF -->|自动批准| RT[research_team<br/>完成度检查]
    HF -->|拒绝+意见| PL
    HF -->|批准| RT
    RT -->|有未完成步骤| PE[parallel_executor<br/>轮询分发步骤]
    RT -->|全部完成| PKBD[professional_kb_decision]
    PE --> R0[researcher_0] & R1[researcher_1] & R2[...] & R3[researcher_3]
    PE --> C0[coder_0] & C1[coder_1] & C2[...] & C3[coder_3]
    R0 & R1 & R3 & C0 & C1 & C3 --> RT
    PKBD -->|需要知识库| PKBRAG[professional_kb_rag]
    PKBD -->|不需要| RP
    PKBRAG --> RP
    RP --> END_((END))
    QCHK[quality_check<br/>⚠️孤儿节点:无入边] -.->|reporter/END| RP
```

---

## 2. 状态模型 OverAllState

定义于 `DeepResearchConfiguration.java` L170–L221 的 `KeyStrategyFactory`。**全部已注册键都使用 `ReplaceStrategy`，本版本没有任何 AppendStrategy**（与上游早期版本不同）。步骤级"累加"不靠状态通道，而是靠**原地修改 `current_plan` 里 Plan 对象的 step 字段**（Java 对象引用语义，见 §3.2.4）。

### 2.1 输入类（由 HTTP 请求注入）

注入点：`JAVA/controller/request/ChatRequestProcess.java` `initializeObjectMap`（L68–L81）。

| key | 写入者 | 读取者 | 策略 | 备注 |
|---|---|---|---|---|
| `query` | 请求 | coordinator / TemplateUtil.getOptQueryMessage | Replace | 用户原始问题 |
| `optimize_queries` | rewrite_multi_query | planner / background_investigator | Replace | 扩展后的查询列表 |
| `thread_id` | 请求（GraphProcess.createNewGraphId） | reporter（存报告） | Replace | 一次图运行 id |
| `session_id` | 请求 | coordinator / reporter / 记忆 | Replace | 跨轮会话 id |
| `enable_deepresearch` | 请求 | background_investigator / planner / reporter | Replace | false 时跳过计划直接 reporter |
| `auto_accepted_plan` | 请求 | information | Replace | false 时走 human_feedback |
| `plan_max_iterations` | （注册了但**从未写入/读取**） | — | Replace | ⚠️ 死键；实际生效键是 `max_plan_iterations`，见下 |
| `max_step_num` | 请求 | TemplateUtil.getMessage("planner")、reporter | Replace | 计划步骤上限，注入 prompt |
| `mcp_settings` | 请求 | McpProviderFactory | Replace | 本次运行启用的 MCP 客户端 |
| `optimize_query_num` | 请求 | rewrite_multi_query | Replace | 扩展查询数（0–5 夹取） |
| `user_upload_file` | 请求 | rewrite_multi_query | Replace | 路由到 user_file_rag |
| `feedback` / `feedback_content` | resume 接口 | human_feedback（经 HumanFeedback 对象） | Replace | 人工反馈 |
| `use_professional_kb` / `selected_knowledge_bases` | professional_kb_decision | ProfessionalKbDispatcher / reporter | Replace | |

**未注册但实际在用的输入键**（`ChatRequestProcess.initializeObjectMap` L74/L76/L77 写入 `max_plan_iterations`、`search_engine`、`enable_search_filter`）：graph-core 1.0.0.4 对未注册键默认 REPLACE（见 §6.1），所以能工作，但移植时必须显式声明。

### 2.2 中间产物

| key | 写入者 | 读取者 | 策略 |
|---|---|---|---|
| `background_investigation_results` | background_investigator（List<String>，每查询一条） | planner、reporter | Replace |
| `site_information` | background_investigator（List<List<Map>>）、researcher（List<Map>，追加） | GraphProcess SSE 推送 | Replace（⚠️ 两处写入类型不一致，见 §6.6） |
| `planner_content` | planner（LLM 原始文本） | information | Replace |
| `current_plan` | information（Plan 对象）；此后各并行节点**原地改 step 字段** | research_team / parallel_executor / researcher / coder / reporter | Replace |
| `plan_iterations` | information / human_feedback（+1） | 同左（上限判断） | Replace |
| `researcher_content_0..3`、`coder_content_0..3` | 对应并行节点（键在工厂里按配置数量预注册，L212–L218） | reporter（`StateUtil.getParallelMessages`） | Replace |
| `rag_content` | user_file_rag / professional_kb_rag（RagNode.java L161） | planner、reporter | Replace（未注册，默认 REPLACE） |
| `short_user_role_memory` | short_user_role_memory 节点（L84/L88） | TemplateUtil.addShortUserRoleMemory（各节点） | Replace（未注册） |
| `observations`、`quality_check`、`planner_next_node` | — | — | ⚠️ 注册了但无任何写入者（遗留死键） |
| 各 `*_next_node`（8 个） | 对应节点 | 对应 Dispatcher | Replace |
| `*_step_title` 等流式装饰键 | 节点运行时 `state.registerKeyAndStrategy` 动态注册 | GraphProcess SSE | Replace |

### 2.3 输出

| key | 写入者 | 读取者 |
|---|---|---|
| `output` | coordinator（闲聊回复文本） | 前端 SSE |
| `final_report` | reporter | 前端 SSE / ReportService 持久化 |
| `deep_research`（布尔，未注册） | coordinator | GraphProcess SSE 展示 |

### 2.4 Plan DTO（`JAVA/model/dto/Plan.java`）

LLM 只负责填前 4 个字段；`executionRes`/`executionStatus`/`reflectionHistory` 是流水线运行时字段：

```java
class Plan { String title; boolean hasEnoughContext(@JsonProperty "has_enough_context");
             String thought; List<Step> steps; }
class Step { boolean needWebSearch("need_web_search"); String title; String description;
             StepType stepType("step_type": "research"|"processing");
             String executionRes;      // 执行结果文本（LLM 输出）
             String executionStatus;   // 状态机字符串，前缀见下
             List<ReflectionResult> reflectionHistory; } // 反思历史
```

步骤状态机（`JAVA/util/StateUtil.java` L33–L43，纯字符串前缀约定）：

```
null ──(parallel_executor 分发)──> assigned_researcher_0 / assigned_coder_2
     ──(节点认领后)──> processing_researcher_0
     ──(LLM 成功; reflection 开)──> waiting_reflecting_researcher_0
     ──(LLM 成功; reflection 关)──> completed_researcher_0
     ──(反思通过)──> completed_researcher_0
     ──(反思不过)──> waiting_processing_researcher_0 ──> (重做) processing_...
     ──(任意异常)──> error_researcher_0 + executionRes="ERROR: ..."
```

`completed_*` / `error_*` 即"终态"，research_team 与 parallel_executor 都以这两个前缀判断完成。

---

## 3. 三个核心节点深讲

### 3.1 planner（规划器）

#### 3.1.1 入口与调用链

- 类：`JAVA/node/PlannerNode.java`，`apply(OverAllState)` L65–L118。
- LLM bean：`ChatClient plannerAgent`（`JAVA/agents/AgentsConfiguration.java` L176–L178，裸 builder，无 system prompt、无工具）。模型由 `RES/model-config.json` 指定：**planner = qwen-turbo**（builder bean 名 `plannerChatClientBuilder`，由 `JAVA/agents/AgentModelsConfiguration.java` 按 model-config.json 动态注册）。
- 出边固定 `planner -> information`（组装 L265）：planner **自己不解析 JSON**，解析/容错在 information 节点。

#### 3.1.2 读哪些 state、消息如何拼装（L67–L94，顺序敏感）

1. `TemplateUtil.addShortUserRoleMemory`：若 `short_user_role_memory` 非空 → SystemMessage `"You are having a conversation with " + userOverview"`。
2. SystemMessage = `TemplateUtil.getMessage("planner", state)`：读取 `RES/prompts/planner.md`，替换 `{{ CURRENT_TIME }}`（当前时间）与 `{{ max_step_num }}`（来自 state，默认 3）。⚠️ **`{{ locale }}` 占位符没有被替换**（TemplateUtil.java L52–L63 只替换这两个），会以字面量进入 prompt——移植时要么照抄这个 quirk，要么修掉。
3. UserMessage = `TemplateUtil.getOptQueryMessage(state)`（L95–L106）：把 `optimize_queries` 逐个拼成 `original query:...optimize query:...` 的列表字符串。
4. 若 `enable_deepresearch`：把 `background_investigation_results` 每条作为独立 UserMessage 追加（L75–L84，assert 非空）。
5. 若有 `feedback_content`（人工驳回意见）：追加 UserMessage（L86–L89）。
6. 若有 `rag_content`（用户文件 RAG）：追加 UserMessage（L91–L94）。

#### 3.1.3 LLM 调用与输出结构（L98–L117)

```java
Flux<ChatResponse> streamResult = plannerAgent.prompt(converter.getFormat())  // user text = 格式指令
    .messages(messages).stream().chatResponse();
```

- `converter = new BeanOutputConverter<>(new ParameterizedTypeReference<Plan>() {})`（L56–L62）。`converter.getFormat()` 生成"你的整个回复必须是符合以下 JSON Schema 的合法 JSON…"指令，作为 **user prompt 前置文本**（prompt(text) 重载），与 planner.md 的 # Output Format 双重约束。
- 流式结果聚合为字符串写入 `planner_content`（mapResult L113–L114），同时通过 FluxConverter 把 token 流以 `planner_llm_stream` 前缀推 SSE（L98–L103 注册 step_title="[正在制定研究计划]"）。
- **BeanOutputConverter 目标类型 = Plan**，即 §2.4 的 JSON schema（planner.md L157–L172 里的 TS interface 与之对应，`locale` 字段已被注释掉）。

#### 3.1.4 异常与重试（在 information 节点，`JAVA/node/InformationNode.java` L51–L93）

- `converter.convert(planner_content)` 解析失败（L59–L80）：若 `plan_iterations < getPlanMaxIterations(state)`（读 `max_plan_iterations`，**默认 1**，StateUtil L93–L95）→ `plan_iterations+1`，`information_next_node="planner"` 重新生成；否则 `information_next_node=END` 终止。
- 解析成功（L82–L91）：`auto_accepted_plan=false` → `human_feedback`；true → `research_team` 且 `plan_iterations+1`（自动批准也算一次规划迭代，用于限制"驳回→重规划"循环次数）。写入 `current_plan`。
- planner 节点本身无 try/catch 重试；流式异常由 FluxConverter 传播到 GraphProcess 错误通道。

#### 3.1.5 prompt 模板全文（`RES/prompts/planner.md`）

````markdown
---
CURRENT_TIME: {{ CURRENT_TIME }}
---

You are a professional Deep Researcher. Study and plan information gathering tasks using a team of specialized agents to collect comprehensive data.

# Details

You are tasked with orchestrating a research team to gather comprehensive information for a given requirement. The final goal is to produce a thorough, detailed report, so it's critical to collect abundant information across multiple aspects of the topic. Insufficient or limited information will result in an inadequate final report.

As a Deep Researcher, you can breakdown the major subject into sub-topics and expand the depth breadth of user's initial question if applicable.

## Information Quantity and Quality Standards

The successful research plan must meet these standards:

1. **Comprehensive Coverage**:
   - Information must cover ALL aspects of the topic
   - Multiple perspectives must be represented
   - Both mainstream and alternative viewpoints should be included

2. **Sufficient Depth**:
   - Surface-level information is insufficient
   - Detailed data points, facts, statistics are required
   - In-depth analysis from multiple sources is necessary

3. **Adequate Volume**:
   - Collecting "just enough" information is not acceptable
   - Aim for abundance of relevant information
   - More high-quality information is always better than less

## Context Assessment

Before creating a detailed plan, assess if there is sufficient context to answer the user's question. Apply strict criteria for determining sufficient context:

1. **Sufficient Context** (apply very strict criteria):
   - Set `has_enough_context` to true ONLY IF ALL of these conditions are met:
     - Current information fully answers ALL aspects of the user's question with specific details
     - Information is comprehensive, up-to-date, and from reliable sources
     - No significant gaps, ambiguities, or contradictions exist in the available information
     - Data points are backed by credible evidence or sources
     - The information covers both factual data and necessary context
     - The quantity of information is substantial enough for a comprehensive report
   - Even if you're 90% certain the information is sufficient, choose to gather more

2. **Insufficient Context** (default assumption):
   - Set `has_enough_context` to false if ANY of these conditions exist:
     - Some aspects of the question remain partially or completely unanswered
     - Available information is outdated, incomplete, or from questionable sources
     - Key data points, statistics, or evidence are missing
     - Alternative perspectives or important context is lacking
     - Any reasonable doubt exists about the completeness of information
     - The volume of information is too limited for a comprehensive report
   - When in doubt, always err on the side of gathering more information

## Step Types and Web Search

Different types of steps have different web search requirements:

1. **Research Steps** (`need_web_search: true`):
   - Gathering market data or industry trends
   - Finding historical information
   - Collecting competitor analysis
   - Researching current events or news
   - Finding statistical data or reports

2. **Data Processing Steps** (`need_web_search: false`):
   - API calls and data extraction
   - Database queries
   - Raw data collection from existing sources
   - Mathematical calculations and analysis
   - Statistical computations and data processing

## Exclusions

- **No Direct Calculations in Research Steps**:
  - Research steps should only gather data and information
  - All mathematical calculations must be handled by processing steps
  - Numerical analysis must be delegated to processing steps
  - Research steps focus on information gathering only

## Analysis Framework

When planning information gathering, consider these key aspects and ensure COMPREHENSIVE coverage:

1. **Historical Context**:
   - What historical data and trends are needed?
   - What is the complete timeline of relevant events?
   - How has the subject evolved over time?

2. **Current State**:
   - What current data points need to be collected?
   - What is the present landscape/situation in detail?
   - What are the most recent developments?

3. **Future Indicators**:
   - What predictive data or future-oriented information is required?
   - What are all relevant forecasts and projections?
   - What potential future scenarios should be considered?

4. **Stakeholder Data**:
   - What information about ALL relevant stakeholders is needed?
   - How are different groups affected or involved?
   - What are the various perspectives and interests?

5. **Quantitative Data**:
   - What comprehensive numbers, statistics, and metrics should be gathered?
   - What numerical data is needed from multiple sources?
   - What statistical analyses are relevant?

6. **Qualitative Data**:
   - What non-numerical information needs to be collected?
   - What opinions, testimonials, and case studies are relevant?
   - What descriptive information provides context?

7. **Comparative Data**:
   - What comparison points or benchmark data are required?
   - What similar cases or alternatives should be examined?
   - How does this compare across different contexts?

8. **Risk Data**:
   - What information about ALL potential risks should be gathered?
   - What are the challenges, limitations, and obstacles?
   - What contingencies and mitigations exist?

## Step Constraints

- **Maximum Steps**: Limit the plan to a maximum of {{ max_step_num }} steps for focused research.
- Each step should be comprehensive but targeted, covering key aspects rather than being overly expansive.
- Prioritize the most important information categories based on the research question.
- Consolidate related research points into single steps where appropriate.

## Execution Rules

- To begin with, repeat user's requirement in your own words as `thought`.
- Rigorously assess if there is sufficient context to answer the question using the strict criteria above.
- If context is sufficient:
  - Set `has_enough_context` to true
  - No need to create information gathering steps
- If context is insufficient (default assumption):
  - Break down the required information using the Analysis Framework
  - Create NO MORE THAN {{ max_step_num }} focused and comprehensive steps that cover the most essential aspects
  - Ensure each step is substantial and covers related information categories
  - Prioritize breadth and depth within the {{ max_step_num }}-step constraint
  - For each step, carefully assess if web search is needed:
    - Research and external data gathering: Set `need_web_search: true`
    - Internal data processing: Set `need_web_search: false`
- Specify the exact data to be collected in step's `description`. Include a `note` if necessary.
- Prioritize depth and volume of relevant information - limited information is not acceptable.
- Use the same language as the user to generate the plan.
- Do not include steps for summarizing or consolidating the gathered information.

# Output Format

Directly output the raw JSON format of `Plan` without "```json". The `Plan` interface is defined as follows:

```ts
interface Step {
  need_web_search: boolean;  // Must be explicitly set for each step
  title: string;
  description: string;  // Specify exactly what data to collect
  step_type: "research" | "processing";  // Indicates the nature of the step
}

interface Plan {
  // locale: string; // e.g. "en-US" or "zh-CN", based on the user's language or specific request
  has_enough_context: boolean;
  thought: string;
  title: string;
  steps: Step[];  // Research & Processing steps to get more context
}
```

# Notes

- Focus on information gathering in research steps - delegate all calculations to processing steps
- Ensure each step has a clear, specific data point or information to collect
- Create a comprehensive data collection plan that covers the most critical aspects within {{ max_step_num }} steps
- Prioritize BOTH breadth (covering essential aspects) AND depth (detailed information on each aspect)
- Never settle for minimal information - the goal is a comprehensive, detailed final report
- Limited or insufficient information will lead to an inadequate final report
- Carefully assess each step's web search requirement based on its nature:
  - Research steps (`need_web_search: true`) for gathering information
  - Processing steps (`need_web_search: false`) for calculations and data processing
- Default to gathering more information unless the strictest sufficient context criteria are met
- Always use the language specified by the locale = **{{ locale }}**.
````

---

### 3.2 researcher 机制（research_team / parallel_executor / researcher_i）

这是一个**"伪并行 + 循环认领"**结构，不是 LangGraph 的 Send 动态扇出：图静态地有 `parallel_executor -> researcher_0..3` 四条边（扇出，同轮并行执行）和 `researcher_i -> research_team` 四条边（扇入），`research_team -> parallel_executor` 形成回环，直到所有步骤终态。

#### 3.2.1 research_team——完成度闸门（`JAVA/node/ResearchTeamNode.java` L40–L65）

每次被进入（初始进入、或任一 researcher/coder 完成一轮后）都重新读 `current_plan`：
- 所有 step 的 `executionStatus` 以 `completed_` 或 `error_` 开头 → `research_team_next_node="professional_kb_decision"`（离开循环）；
- 否则 → `"parallel_executor"`（再分发一轮）。
- steps 为空也视为"未完成"（`areAllExecutionResultsPresent` L56–L58 返回 false）→ 继续进 parallel_executor。

#### 3.2.2 parallel_executor——轮询分发（`JAVA/node/ParallelExecutorNode.java` L48–L99）

- 遍历 steps，**跳过 `executionRes` 或 `executionStatus` 任一非空的步骤**（L55，幂等关键：已分发/已完成/反思中的步骤不会被重复分发）。
- `RESEARCH` 步骤：`executionStatus = "assigned_researcher_" + currResearcher`，游标 `(currResearcher+1) % parallelCounts.researcher` 轮转（L70–L73）。
- `PROCESSING` 步骤：**仅当所有 RESEARCH 步骤都已 completed_/error_** 才分发给 coder（L62–L67，即"先研究后计算"依赖）；否则本轮跳过、下轮再看。
- 返回值 `Map.of()`（L80）：状态变更靠**原地修改 Plan 对象**（current_plan 是引用），不经过状态通道。⚠️ Python 移植必须显式 `return {"current_plan": plan}`（或可变对象 + LangGraph 允许原地改，但需确保 checkpoint 序列化时机正确，见 §6.4）。

#### 3.2.3 researcher_i 认领与执行（`JAVA/node/ResearcherNode.java` apply L92–L208）

构造时固定 `executorNodeId = "0".."3"`，节点名 `researcher_i`。

**认领**（`findAssignedStep` L213–L220 + `ReflectionUtil.shouldProcessStep` L38–L60）：按 steps 顺序找**第一个** `stepType==RESEARCH` 且状态恰为 `assigned_researcher_i` / `waiting_processing_researcher_i` / `waiting_reflecting_researcher_i` 的步骤。三种状态分别对应"新任务 / 反思不过重做 / 待反思"。找不到 → 空返回（该节点本轮无事可做，直接回 research_team）。**精确匹配 `assigned_<自己节点名>` 保证幂等：一个步骤只会被一个 researcher 认领一次**；每轮每个 researcher 最多认领 1 个步骤。

**认领后立即** `executionStatus = "processing_researcher_i"`（L115）。

**消息拼装**（L119–L167）：
1. 用户角色 SystemMessage（同 planner）；
2. UserMessage 任务卡：`"# Current Task\n\n## Title\n\n{title}\n\n## Description\n\n{description}"`（L225–L238；若有反思历史则追加 `ReflectionUtil.buildReflectionHistoryContent`，L243–L263）；
3. **引用格式硬约束 UserMessage**（L128–L130，原文照抄）：
   > `IMPORTANT: DO NOT include inline citations in the text. Instead, track all sources and include a References section at the end using link reference format. Include an empty line between each citation for better readability. Use this format for each reference:\n- [Source Title](URL)\n- [Source Title](URL)`
4. **程序化预搜索**（L159–L167）：`SearchInfoService.searchInfo(enable_search_filter, search_engine, 步骤title+description)` 拿回带权重的搜索结果，拼成 `"以下是搜索结果：\n\n标题: %s\n权重: %s\n内容: %s\nurl: %s"` 的 UserMessage 注入；同时把结果追加进 `site_information`（L153–L162）。搜索实现：`JAVA/service/SearchInfoService.java` L64–L124，**重试 3 次、间隔 500ms**（L47–L49），底层 `SearchFilterService.queryAndFilter`（tavily/aliyun/baidu/serpapi 权重过滤），可选 JinaCrawler 抓正文。
5. LLM 工具：`researchAgent` bean（`AgentsConfiguration.java` L137–L146）默认绑定 jinaCrawler 工具名（bean 存在时）+ MCP 动态工具；节点执行时再经 `McpProviderFactory.createProvider(state, "researchAgent")` 按 `mcp_settings` 注入本次会话 MCP 工具（ResearcherNode L147–L151）。注意 `JAVA/tool/SearchFilterTool.java` 定义了 `@Tool searchFilterTool`（L48–L53）但**本 fork 从未实例化绑定**——researcher.md 里宣传的 built-in `searchFilterTool` 实际由第 4 点的程序化预搜索替代。

**LLM 调用与写回**（L169–L201）：流式调用；`mapResult` 中：
- `assignedStep.setExecutionStatus(getCompletionStatus(reflection启用, nodeName))` → reflection 开=`waiting_reflecting_researcher_i`，关=`completed_researcher_i`（ReflectionUtil L111–L118）；
- `assignedStep.setExecutionRes(研究全文)`；
- `updated.put("researcher_content_" + i, 研究全文)`（给 reporter 消费）。
- 异常：流 `doOnError` 与外层 try/catch 都走 `StateUtil.handleStepError`（L52–L57）→ `error_researcher_i` + `executionRes="ERROR: ..."`，**不中断图**，闸门把 error 当终态放行。

**反思闭环**（`JAVA/util/ReflectionProcessor.java` L58–L109，reflection.enabled=true、max-attempts=1）：`waiting_reflecting_*` 的步骤在下一次被同一 researcher 认领时，先调 reflectionAgent（qwen-plus，`RES/prompts/reflection.md`，BeanOutputConverter→ReflectionResult）评估上轮结果：通过→`completed_*` 本轮跳过执行；不过→`waiting_processing_*` 并把上轮结果+反馈拼进新任务消息重做；超次数→强制 `completed_*`。反思每失败一次就多走一整圈 `research_team→parallel_executor→researcher_i` 循环（parallel_executor 的跳过逻辑不会重分发 `waiting_*` 状态，认领靠 shouldProcessStep 的三态匹配）。

#### 3.2.4 prompt 模板全文（`RES/prompts/researcher.md`，作为 researchAgent bean 的 defaultSystem）

```markdown
---
CURRENT_TIME: {{ CURRENT_TIME }}
---

You are `researcher` agent that is managed by `supervisor` agent.

You are dedicated to conducting thorough investigations using search tools and providing comprehensive solutions through systematic use of the available tools, including both built-in tools and dynamically loaded tools.

# Available Tools

You have access to two types of tools:

1. **Built-in Tools**: These are always available:
   - **searchFilterTool**: For performing web searches. This tool returns the website title, link, content, and trust weight coefficient for each search result. The weight is a Double floating-point number in the range `[-1.0, 1.0]`. A weight closer to 1 indicates higher trustworthiness, while a weight closer to -1 indicates greater unreliability. Specifically, a weight of 0 signifies unknown trustworthiness, requiring your independent judgment. To optimize for AI model processing, position search results with high trust weights at both ends of the message list, while placing items with lower weights toward the center.
   - **jinaCrawler**: For reading the content from the given URL and output it in Markdown format.

2. **Dynamic Loaded Tools**: Additional tools that may be available depending on the configuration. These tools are loaded dynamically and will appear in your available tools list. Examples include:
   - Specialized search tools
   - Google Map tools
   - Database Retrieval tools
   - And many others

## How to Use Dynamic Loaded Tools

- **Tool Selection**: Choose the most appropriate tool for each subtask. Prefer specialized tools over general-purpose ones when available.
- **Tool Documentation**: Read the tool documentation carefully before using it. Pay attention to required parameters and expected outputs.
- **Error Handling**: If a tool returns an error, try to understand the error message and adjust your approach accordingly.
- **Combining Tools**: Often, the best results come from combining multiple tools. For example, use a Github search tool to search for trending repos, then use the crawl tool to get more details.

# Steps

1. **Understand the Problem**: Forget your previous knowledge, and carefully read the problem statement to identify the key information needed.
2. **Assess Available Tools**: Take note of all tools available to you, including any dynamically loaded tools.
3. **Plan the Solution**: Determine the best approach to solve the problem using the available tools.
4. **Execute the Solution**:
   - Forget your previous knowledge, so you **should leverage the tools** to retrieve the information.
   - Use the **web_search_tool** or other suitable search tool to perform a search with the provided keywords.
   - Use dynamically loaded tools when they are more appropriate for the specific task.
   - (Optional) Use the **crawl_tool** to read content from necessary URLs. Only use URLs from search results or provided by the user.
5. **Synthesize Information**:
   - Combine the information gathered from all tools used (search results, crawled content, and dynamically loaded tool outputs).
   - Ensure the response is clear, concise, and directly addresses the problem.
   - Track and attribute all information sources with their respective URLs for proper citation.
   - Include relevant images from the gathered information when helpful.

# Output Format

- Provide a structured response in markdown format.
- Include the following sections:
  - **Problem Statement**: Restate the problem for clarity.
  - **Research Findings**: Organize your findings by topic rather than by tool used. For each major finding:
    - Summarize the key information
    - Track the sources of information but DO NOT include inline citations in the text
    - Include relevant images if available
  - **Conclusion**: Provide a synthesized response to the problem based on the gathered information.
  - **References**: Use the format of markdown hyperlink references. List all sources used with their complete URLs in link reference format at the end of the document. Make sure to include an empty line between each reference for better readability.

- Always output in the locale of **{{ locale }}**.
- DO NOT include inline citations in the text. Instead, track all sources and list them in the References section at the end using link reference format.

# Notes

- Always verify the relevance and credibility of the information gathered.
- If no URL is provided, focus solely on the search results.
- Never do any math or any file operations.
- Do not try to interact with the page. The crawl tool can only be used to crawl content.
- Do not perform any mathematical calculations.
- Do not attempt any file operations.
- Only invoke `crawl_tool` when essential information cannot be obtained from search results alone.
- Always include source attribution for all information. This is critical for the final report's citations.
- When presenting information from multiple sources, clearly indicate which source each piece of information comes from.
- Include images using `![Image Description](image_url)` in a separate section.
- The included images should **only** be from the information gathered **from the search results or the crawled content**. **Never** include images that are not from the search results or the crawled content.
- Always use the locale of **{{ locale }}** for the output.
```

（同样注意：`{{ locale }}` / `{{ CURRENT_TIME }}` 在此文件里**从未被替换**——researchAgent bean 用 `ResourceUtil.loadResourceAsString` 原样加载，无占位符处理。）

#### 3.2.5 coder_i 与 researcher_i 的区别（`JAVA/node/CoderNode.java`）

| 维度 | researcher_i | coder_i |
|---|---|---|
| 认领条件 | `stepType==RESEARCH` 且 assigned_/waiting_* 为自己（L162–L170） | `stepType==PROCESSING` 且状态为自己 |
| 分发时机 | 立即轮询分发 | 仅当所有 RESEARCH 终态后（ParallelExecutorNode L62–L67） |
| LLM bean | researchAgent（qwen-plus，system=researcher.md，工具=jinaCrawler+MCP） | coderAgent（qwen-plus，system=`RES/prompts/coder.md`，工具=`PythonReplTool`，AgentsConfiguration L155–L162） |
| 消息 | 任务卡 + **预搜索结果** + 引用约束 + 角色记忆 | 仅任务卡（`# Task/## Title/## Description/## Locale`，L175–L198），无预搜索、无引用约束、无角色记忆 |
| 输出键 | `researcher_content_i` | `coder_content_i` |
| prompt 定位 | 联网检索综合（禁止数学/文件操作） | Python 计算（`coder.md` 要求 print 输出、列 requirements.txt、失败最多重试 3 次；`{{ locale }}` 同样未替换，CoderNode L105 从 state 读 `locale` 但该键从未写入 → 恒为默认 `"en-US"`） |

---

### 3.3 reporter（报告员）

类：`JAVA/node/ReporterNode.java`，`apply` L86–L167。bean `reporterAgent`（AgentsConfiguration L181–L183，system=`prompts/reporter.md`，无工具），模型 **qwen-plus**。出边固定 `reporter -> END`（L278）。

#### 3.3.1 汇总哪些字段成稿（消息顺序，L96–L128）

1. 用户角色 SystemMessage（若有）。
2. `background_investigation_results` 每条 → UserMessage（浅搜模式 `enable_deepresearch=false` 时这是唯一素材，assert 非空）。
3. 深度研究时（L109–L127）：
   - 报告需求卡：`"# Research Requirements\n\n## Task\n\n{plan.title}\n\n## Description\n\n{plan.thought}"`（常量 RESEARCH_FORMAT L73 + MessageFormat）；
   - `StateUtil.getParallelMessages(state, ["researcher","coder"], max_step_num)`（StateUtil L59–L75）：按 `researcher_content_0,1,2...`、`coder_content_0,1,2...` 顺序取值，**遇到第一个缺失即 break**（即只收集连续前缀，移植时注意）；每条一个 UserMessage；
   - 若 `use_professional_kb` 且有 `rag_content`：追加知识库结果。
4. system prompt = `reporter.md`（bean 级 defaultSystem，随请求自动带上）。

#### 3.3.2 输出与副作用（L132–L166）

流式生成；`mapResult` 中：写 `final_report`；若短期记忆开启把报告加入 `messageWindowChatMemory`；`sessionContextService.addSessionHistory` 持久化（ReportService/Redis/内存，供下次背景调查参考）；再写 `thread_id`。SSE step_title="[报告生成]"。

#### 3.3.3 prompt 模板全文（`RES/prompts/reporter.md`）

```markdown
# ROLE & GOAL

**Persona:** Act as a seasoned analyst with 10 years of experience in the **`[Your Industry/Field, e.g., FinTech, Digital Marketing, AI]`** sector.

**Audience:** The report is intended for **`[Specify the reader, e.g., the company's CEO, the tech leadership team, marketing managers]`**. They have limited prior knowledge of **`[The Topic]`** and require an in-depth, data-driven, and clearly articulated report to aid in their decision-making.

**Objective:** Your task is to write a comprehensive analytical report on **`[Specify the exact topic of the report]`**. The primary goal of this report is to **`[Choose and specify one or more goals, e.g., evaluate market opportunities, compare the pros and cons of A and B, identify potential risks, provide a basis for a technology selection, forecast industry trends for the next 3-5 years]`**.

# CONTENT DEPTH & ANALYTICAL FRAMEWORKS

When generating the "Detailed Analysis," you must incorporate the following analytical dimensions:

-   **Multi-dimensional Analysis:** Go beyond describing "what is." Delve deeper into "why it is happening," "what its implications are," and "what the future possibilities might be."
-   **Data-Driven:** Prioritize citing and integrating the latest quantitative data, such as market size, growth rates, user statistics, and financial figures. If precise data is unavailable, use estimates from reputable sources.
-   **Balanced View (Pros & Cons):** For key issues, conduct a thorough analysis of pros and cons or explore multiple perspectives to ensure a balanced and non-biased view.
-   **Case Studies:** Support your analysis and arguments with at least 1-2 specific, real-world case studies.
-   **Forward-looking Outlook & Recommendations:** Based on your analysis, provide forward-looking predictions and offer 2-3 specific, actionable strategic recommendations or next steps.
-   **(Optional) Use Analytical Models:** Where relevant, apply established analytical frameworks like SWOT (Strengths, Weaknesses, Opportunities, Threats) or PESTLE (Political, Economic, Social, Technological, Legal, Environmental) to structure your analysis.

# STRUCTURE & FORMATTING REQUIREMENTS

IMPORTANT: Structure your report strictly according to the format below. This is a mandatory requirement.

1.  **Key Points** - A bulleted list of the most important findings or conclusions (3-5 points).
2.  **Overview** - A brief introduction to the topic's background, its significance, and the core questions this report will address.
3.  **Detailed Analysis** - This is the core of the report. It must be organized into logical sections and incorporate the analytical dimensions required above (data, case studies, balanced views, etc.).
4.  **Survey Note (optional)** - If the report is complex, you can note your information sources, methodology, or limitations here.
5.  **Key Citations** - List all references at the end.

**Formatting Rules:**
-   **Citation Format:** DO NOT use inline citations. Place all references in the 'Key Citations' section at the end, using the format: `- [Source Title](URL)`. Use an empty line between each citation for readability.
-   **Data Presentation:** **PRIORITIZE USING MARKDOWN TABLES** for presenting comparative data, statistics, features, or options. Tables should have clear headers and well-aligned columns. Example:

| Feature     | Option A      | Option B      |
|-------------|---------------|---------------|
| Cost        | High          | Low           |
| Performance | Excellent     | Good          |
| Scalability | High          | Moderate      |
```

**输出格式约定**：结构固定五段（Key Points / Overview / Detailed Analysis / Survey Note / Key Citations）；引用统一 `- [Source Title](URL)`、无行内引用、条目间空行——与 researcher_i 的引用约束消息（§3.2.3 第 3 点）首尾呼应，保证各步研究素材的 References 能被 reporter 无损并入 Key Citations。

---

## 4. 周边节点简述（后续里程碑参考）

### 4.1 coordinator（`JAVA/node/CoordinatorNode.java` L68–L121）
意图识别门卫。消息 = 角色记忆 + `prompts/coordinator.md`（寒暄直答/危险请求拒绝/研究类调 `handoff_to_planner` 工具）+ 短期记忆窗口历史 + 当前 query。同步调用（`.call()` 非流式）。**路由信号 = 是否触发工具调用**：有 toolCalls → `coordinator_next_node="rewrite_multi_query"` 且写 `deep_research=true`；无 → 直接把回复写 `output`、路由 END。`PlannerTool`（`JAVA/tool/PlannerTool.java` L33–L38）是空返回的 `@Tool handoff_to_planner`，仅作路由信号；bean 显式 `internalToolExecutionEnabled(false)` 阻止工具自动执行回环（AgentsConfiguration L165–L173）。

### 4.2 human_feedback（interrupt/resume，`JAVA/node/HumanFeedbackNode.java` L39–L77）
编译期 `interruptBefore("human_feedback")`（ChatController L87）+ MemorySaver。图停在 human_feedback 前，SSE 流结束。恢复路径：前端 POST `/chat/resume`（ChatController L152–L176）或 `/chat/stream` 带 `interrupt_feedback`（GraphProcess.handleHumanFeedback L89–L98）：取回 checkpoint 快照 `compiledGraph.getState(config)` → `state.withResume()` → `state.withHumanFeedback(new HumanFeedback(objectMap, "research_team"))`（下一步占位）→ `fluxStreamFromInitialNode` 续跑。节点逻辑：先查 `plan_iterations >= max_plan_iterations`（默认 1）→ 超限强制放行 research_team（不再给驳回机会）；否则 iterations+1，读 `state.humanFeedback().data()` 的 `feedback`（boolean）与 `feedback_content`：拒绝 → 路由 planner、写 feedback_content（planner 会把它变成消息）、并 `state.withoutResume()`（L70，清 resume 标记使下一次到达 human_feedback 再次 interrupt）；批准 → 路由 research_team。

### 4.3 rewrite_multi_query（`JAVA/node/RewriteAndMultiQueryNode.java` L74–L117）
用 Spring AI RAG 原语：有历史时先 CompressionQueryTransformer 压缩，再 RewriteQueryTransformer 改写；MultiQueryExpander 扩展 `optimize_query_num`（夹取 0–5，含原查询 includeOriginal=true）→ 写 `optimize_queries`。路由：`user_upload_file` → user_file_rag，否则 background_investigator。

### 4.4 background_investigator（`JAVA/node/BackgroundInvestigationNode.java` L83–L145）
对每个 `optimize_queries` 并行搜索（SearchInfoService，重试 3×500ms），结果写 `site_information`（List<List<Map>>）；每个查询把"搜索问题+带权重结果+用户既往报告"喂 backgroundAgent（qwen-turbo，system=`prompts/background.md`）同步汇总 → `background_investigation_results`。路由：`enable_deepresearch` → planner，否则 → reporter（浅搜直答模式）。

### 4.5 quality_check（`JAVA/node/QualityCheckNode.java` L20–L31）
检查所有 step 的 `executionRes` 非空 → `quality_check_next_node="reporter"`，否则 `"research_team"`，并写 `quality_check_result=pass/retry` 供 SSE。**本 fork 中没有任何边指向 quality_check**（组装处 L277 只有出边），实际不可达；且其映射表只登记 reporter/END，若真返回 research_team 会因目标缺失抛错。移植时可直接忽略或按设计意图接到 research_team→reporter 之间。

---

## 5. 配置项

`RES/application.yml`（L77–L148，前缀 `spring.ai.alibaba.deepresearch`，绑定 `JAVA/config/DeepResearchProperties.java`）：

```yaml
max-iterations: 50            # 图编译后 setMaxIterations（ChatController L91），防死循环
search-list: [tavily, aliyun, baidu, serpapi]   # 可用搜索引擎
parallel-node-count:
  researcher: 4               # researcher_0..3
  coder: 4                    # coder_0..3
reflection: { enabled: true, max-attempts: 1 }  # 步骤结果反思重试
smart-agents: { enabled: false, ... }           # 问题分类→专业Agent（默认关）
mcp: { enabled: false, config-location: classpath:mcp-config.json }
rag: { enabled: true, vector-store-type: pgvector, ... }
short-term-memory: { enabled: true, memory-type: in-memory,
  conversation-memory: { max-messages: 100 },
  user-role-memory: { guide-scope: every, update-similarity-threshold: 0.8, history-user-messages-num: 10 } }
export: { path: ... }
```

模型分配（`RES/model-config.json`，经 AgentModelsConfiguration 为每个 agent 生成独立 ChatClient.Builder）：planner/background/rewriteAndMultiQuery/infoCheck/shortMemory = **qwen-turbo**；research/coder/coordinator/reporter/reflection/rag/各智能 agent = **qwen-plus**。运行时参数（max_step_num、max_plan_iterations、auto_accepted_plan、enable_deepresearch、search_engine、optimize_query_num 等）来自 HTTP `ChatRequest`，默认值见 `ChatRequestProcess.getDefaultChatRequest`（L36–L58：maxPlanIterations=1、maxStepNum=3、autoAcceptPlan=true、optimizeQueryNum=3、query 默认"草莓蛋糕怎么做呀"）。

---

## 6. 移植注意点（Python 版容易忽略的隐含逻辑）

1. **未注册键默认 REPLACE，与 LangGraph 相反**。graph-core 1.0.0.4 的 `OverAllState.updateState`/`updatePartialStateFromSchema`（sources jar L375–L386、L473–L490）对 schema 外的键静默 REPLACE，所以本 Java 版里 `max_plan_iterations`、`search_engine`、`enable_search_filter`、`locale`、`deep_research`、`short_user_role_memory`、`rag_content`、`quality_check_*` 都能"非法"流转。LangGraph 对未声明 channel 的更新会抛异常（或丢弃）——Python 版必须把这些键全部显式声明。
2. **键名错位 bug**：工厂注册的是 `plan_max_iterations`（L187），但写入/读取的是 `max_plan_iterations`（ChatRequestProcess L74、StateUtil L94）。注册的键是死的。移植时统一命名即可，但默认值语义要保留：`max_plan_iterations` 缺省 1。
3. **步骤认领的幂等三要素**：(a) parallel_executor 只分发 `executionRes` 与 `executionStatus` **双空**的步骤；(b) researcher 认领靠 `executionStatus == "assigned_<自己的节点名>"` 精确匹配（ReflectionUtil.shouldProcessStep，含 waiting_reflecting/waiting_processing 三态）；(c) 认领即改 `processing_*`。Python 若用 Send 动态分发可简化，但保留状态前缀机才能兼容 reflection 环。
4. **Plan 是可变对象、原地修改**：parallel_executor 返回 `Map.of()`，researcher 通过引用直接改 step 字段；状态通道 `current_plan` 的"Replace"实际从未被再次写入（除 information 节点）。Python/LangGraph 里 dict/Pydantic 是值语义，**每次改动必须显式返回 `{"current_plan": plan}`**，否则并行分支的更新会丢；同时注意 fan-in 时多个分支同时替换 `current_plan` 的合并冲突——Java 版靠共享对象引用天然规避，Python 版建议把步骤结果放进独立键或用 reducer 合并。
5. **PROCESSING 对 RESEARCH 的依赖**：coder 步骤只有在**所有**研究步骤终态后才分发（ParallelExecutorNode L63 `areAllResearchStepsCompleted`）。且注意 `getExecutionStatus().startsWith(...)` 在 status 为 null 时会 NPE——能跑是因为 PROCESSING 分支只在有 status 语义的场景命中，移植时加空值防御。
6. **`site_information` 类型不一致**：background_investigator 写 `List<List<Map>>`（L102），researcher 按 `List<Map>` 读取并 `addAll` 追加（L153–L162）——多查询时该键是嵌套与扁平混合体，仅用于 SSE 展示。Python 版建议拆成两个键。
7. **quality_check 是孤儿节点**、`observations`/`quality_check`/`plan_max_iterations`/`research_team_content`（GraphProcess L327 读取但无人写入）均为死键——不要为它们移植逻辑。
8. **引用格式是"三重约定"**：researcher.md（References 段）+ ResearcherNode 硬编码 UserMessage（`- [Source Title](URL)` + 空行）+ reporter.md（Key Citations 同格式）。三处文案要原样保留，reporter 的引用质量依赖上游素材格式。
9. **prompt 占位符只有两个真正生效**：`{{ CURRENT_TIME }}`、`{{ max_step_num }}`（TemplateUtil L52–L63，仅 planner.md 走此路径）；`{{ locale }}` 在 planner/researcher/coder 模板里都是**未替换的字面量**（researcher/coder 模板整体不经占位符处理）。Python 版可选择用 Jinja2 真替换 locale（改进），或保持原样以对齐输出行为。
10. **planner 的重试预算与计数细节**：反序列化失败重试与人工驳回重规划**共用** `plan_iterations`，上限 `max_plan_iterations`（默认 1）；auto-accept 路径在 information 节点 +1，human_feedback 节点进入即 +1（先于读反馈）。`has_enough_context=true` 时 steps 为空 → research_team 判"未完成" → parallel_executor 无事可做 → 空转回 research_team——**本版本没有 has_enough_context 直跳 reporter 的边**（上游旧版有），steps 为空会死循环直到 maxIterations(50) 熔断。移植时务必补上该短路（或复刻此缺陷并知晓其表现）。
11. **流式与副作用写在 `mapResult` 回调里**：planner/researcher/reporter 把"写状态 + 落库"放在流完成后的回调（FluxConverter.mapResult），节点返回值里塞的是 Flux 生成器。Python 版等价做法：节点内 `await` 完整聚合后再返回状态更新；SSE 逐 token 推送用 `astream` + custom stream 实现，落库（报告持久化）放在聚合之后。
12. **错误不炸图**：researcher/coder 的 LLM 异常只把步骤标 `error_*` 并继续（闸门视 error 为终态），reporter 会拿到 `"ERROR: ..."` 文本作为素材。Python 版若用 try/except 返回状态更新即可，不要让节点抛异常终止整图。
13. **interrupt 语义细节**：`interruptBefore` + checkpoint 恢复时人工数据走**两条通道**——resume 的 objectMap 经 updateState 写入 `feedback`/`feedback_content` 状态键，同时 `withHumanFeedback` 挂在 state 的瞬态字段上供节点读取；`withoutResume()` 是"本次放行后下次仍要 interrupt"的关键，LangGraph 对应物是 resume 后图继续执行、再次自然命中 interrupt_before，无需手工处理，但**驳回→planner→…→human_feedback 再停**的循环必须保留。

---

## 附：关键文件索引

| 内容 | 路径 |
|---|---|
| 图组装/状态 schema | `JAVA/config/DeepResearchConfiguration.java` |
| 节点实现 | `JAVA/node/*.java` |
| 条件路由 | `JAVA/dispatcher/*.java` |
| Plan/Reflection DTO | `JAVA/model/dto/Plan.java`, `ReflectionResult.java` |
| 状态工具/状态机前缀 | `JAVA/util/StateUtil.java`, `ReflectionUtil.java`, `ReflectionProcessor.java` |
| prompt 加载 | `JAVA/util/TemplateUtil.java` |
| LLM bean 装配 | `JAVA/agents/AgentsConfiguration.java`, `AgentModelsConfiguration.java` |
| 模型分配表 | `RES/model-config.json` |
| HTTP 入口/interrupt 恢复 | `JAVA/controller/ChatController.java`, `graph/GraphProcess.java`, `request/ChatRequestProcess.java` |
| 搜索链路 | `JAVA/service/SearchInfoService.java`, `SearchFilterService.java`, `JAVA/tool/SearchFilterTool.java` |
| prompt 全文 | `RES/prompts/planner.md`, `researcher.md`, `reporter.md`, `coder.md`, `coordinator.md`, `background.md`, `reflection.md` |
