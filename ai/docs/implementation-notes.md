# 移植实现笔记（对照 Java 原版）

> 约定（grilling Q10）：每完成一个节点/关键决策，记 3-5 行「Java 原版怎么做 / Python 版怎么做 / 差异原因」。
> 本文件同时是学习素材库：记录实测踩坑，避免后续里程碑重蹈。

## M1 · planner（2026-11-06）

**Java 原版**：`PlannerNode.apply()` 把模板渲染成一条 system 消息，用户 query 由
`TemplateUtil.getOptQueryMessage()` 作为**独立 UserMessage** 追加；背景调查、用户反馈、RAG
结果同样各是一条 user 消息。结构化输出用 `BeanOutputConverter<Plan>`。

**Python 版**：`[SystemMessage(模板), HumanMessage(query)]` +
`with_structured_output(ResearchPlan, method="function_calling")`。

**差异与坑（全部实测得出）**：

1. **query 不是模板占位符**。照抄 prompt 文件后 `replace("{{input}}", query)` 会静默空转——
   原版根本没有该占位符。移植必须对照节点代码，不能只看 prompt 资源文件。
2. **DeepSeek 不支持 `json_schema` 型 response_format**（400 报错），`with_structured_output`
   默认走它，须显式 `method="function_calling"`。OpenAI 兼容 ≠ 行为全兼容。
3. **DeepSeek 偶发返回空 tool_calls**：`finish_reason=tool_calls` 但 `tool_calls=[]`、
   `parsed=None`。同一请求重试即恢复 → planner 内置 3 次重试后抛错（对应架构文档 §14.6）。
4. **`{{ locale }}` 原版从未替换**（理解报告第 6 节指出的上游 bug）→ 移植时显式定 `zh-CN`。
5. **`@task` 不属于 StateGraph**：它是 LangGraph functional API（`@entrypoint/@task`）的装饰器。
   StateGraph 节点 = 裸函数，契约只有一条：**读 state，返回增量 dict，绝不原地改 state**。
6. **步骤上限双保险**：prompt 里 `{{ max_step_num }}` 必须替换（模型靠它约束），代码里
   `plan.steps[:max_step_num]` 再截断兜底。

## 状态语义决策（黑板设计）

- `messages` / `research_results` / `site_information` → `operator.add` 累加：它们是
  **只追加、互不修改的事实**，并行写入不会冲突（P3 并行 researcher 的前提）。
- `current_plan` / `final_report` → 覆盖：它们是**单一演进实体的最新快照**。若误用累加，
  state 里会出现多份步骤状态互相矛盾的 plan 副本（旧副本里 pending、新副本里 completed），
  下游无法判定权威版本。Java 版靠引用语义原地改 Plan 对象规避了这个问题；
  Python 值语义的等价写法 = 每次写回完整新对象。
- 推论（P3 伏笔）：并行 researcher 可以并发写 `research_results`（累加安全），
  但**不能**并发写 `current_plan`（覆盖会 last-writer-wins 丢更新），届时需重新设计步骤认领。

## 概念对照（一次性备忘）

| Java (spring-ai-alibaba) | Python (LangGraph/LangChain) |
|---|---|
| `OverAllState`（无类型 Map + 按 key 注册策略） | `ResearchState`（TypedDict + `Annotated` reducer，编译期定型） |
| `NodeAction.apply()` 类 | 裸函数 `def node(state) -> dict` |
| `*Dispatcher` 类 | 条件边路由纯函数 |
| `BeanOutputConverter<Plan>` | `with_structured_output(ResearchPlan, method="function_calling")` |
| `interruptBefore` + 手工 resume | `interrupt()` + checkpointer（M2） |
| `AgentState`（prebuilt ReAct 层的固定黑板） | 我们**不用** prebuilt 层：深研黑板有业务结构，不止消息流 |

## M1 · researcher（2026-11-07）

**Java 原版**：4 个 `researcher_i` 静态并行，`parallel_executor` 轮询分发并把步骤标成
`assigned_researcher_i`，认领靠精确匹配"assigned_自己"防重复；每轮每节点最多认领 1 步。
预搜索是节点代码直调 `SearchInfoService`（researcher.md 宣传的 built-in `searchFilterTool`
在本 fork 从未绑定，就是被预搜索顶替的）。

**Python 版**：单节点串行，认领**第一个 `pending` 步骤**，靠条件边自循环推进；
消息拼装顺序照抄原版（system 模板 → 任务卡 → 引用硬约束 → 预搜索结果）；
检索直调 `@tool web_search`（mock），结果注入消息并记账进 `site_information`。

**差异与坑**：

1. **深拷贝先于认领修改**（最隐蔽）：`state["current_plan"]` 是活对象，认领/标终态必须
   在 `deepcopy` 后的副本上做。Java 引用语义原地改 Plan 没人察觉；Python 里原地改 =
   违反"节点只返回增量"契约，且 checkpointer 序列化时机一错就产生脏快照。
2. **不写回中间态 `processing`**：原版认领后立刻标 processing 是给**其他并行节点**看的；
   M1 单次调用一口气执行到终态再返回，中间态没人观察，写了反而是死代码。
3. **失败路径不丢检索记账**：LLM 挂了 → `failed` + `ERROR: ` 前缀、不抛异常（FR-7），
   但已发生的 `site_information` 照常返回——它是累加的"事实通道"，搜过就是搜过。
4. `{{ locale }}` / `{{ CURRENT_TIME }}` 原版 researcher.md 同样从未替换（上游 bug 一致），
   移植按 planner 方式显式替换为 `zh-CN` / 当天日期。
5. PROCESSING 步骤 M1 无 coder，降级为无检索 LLM 分析；`research` 但 `need_web_search=false`
   的步骤走同一条免搜路径。

---

## M1 · researcher 设计要点备忘（实现前记录）

> 先读理解报告 3.2 节（Java 原版机制）。已定设计要点：
>
> - M1 串行：单节点单次认领一个 `pending` 步骤，靠条件边自循环（架构文档 §6.2）
> - 检索沿用 Java 的**程序化预搜索**：节点内直接调 `@tool web_search`（mock），结果注入消息，
>   不是 LLM 自主 tool-calling
> - PROCESSING 步骤：M1 无 coder，降级为无检索 LLM 分析（真代码执行延到 P3）
> - 值语义：修改 plan 后把**完整新对象**写回 `current_plan`（拷贝与认领的先后顺序自己体会，
>   这是本课最隐蔽的坑）
> - 错误处理：LLM 失败 → 步骤标 `failed` + `ERROR:` 前缀，不抛异常（PRD FR-7）
> - `{{ locale }}` / `{{ CURRENT_TIME }}` 替换，与 planner 一致
>
> 写完把「Java vs Python 差异 + 你自己踩的坑」补在这里。

---

## M1 · edges + build（路由与组装，2026-11-08）

**Java 原版**：`*Dispatcher` 类只读节点写好的 `*_next_node` 状态键做转发；图组装在
`DeepResearchConfiguration.deepResearch()` 一个 @Bean 里完成。

**Python 版**：路由 = 纯函数从 state **现算**（`after_planner` 看 `has_enough_context`，
`after_researcher` 只看有无 pending），不引入 `*_next_node` 键；组装包成
`build_graph() -> compiled`，杜绝模块顶层副作用。

**差异与坑**：

1. **固定边与条件边不能并存**：planner/researcher 的出口已被 `add_conditional_edges`
   接管，再写 `add_edge("planner", "researcher")` 会在 `compile()` 时报多重出边。
2. **`from deepresearch.graph.nodes import planner` 拿到的是模块不是函数**（`__init__.py`
   未再导出），`add_node` 绑上后运行必炸；必须 `from ...nodes.planner import planner`。
3. **路由函数里 raise = 整图炸**。plan 缺失返回 `"reporter"` 兜底放行，与原版闸门
   "error 当终态"哲学一致；路由只读不写、返回 path_map 里的字符串。
4. 判据只留一条「没有 pending = 完成」：空 steps / 全 failed / plan 缺失统统走
   reporter，天然免疫原版空 steps 死循环 bug（理解报告 §3.2.1）。
5. `has_enough_context` 只在 planner 出口有语义，混进 researcher 出口"碰巧能跑"
   是脆弱设计——两个出口拆成两个函数。

## M1 · reporter（最小版，2026-11-08）

**Java 原版**：ReporterNode 渲染 reporter.md + LLM 总结 `researcher_content_i` 成终稿。

**Python 版 M1**：**不接 LLM**，纯代码把 `research_results` 拼成 markdown（failed 步骤
标 `（FAILED）` 不隐身，对应原版 error 也进报告），先让管道端到端跑通；
prompt 版升级挂在 M2 待办。理由：reporter 是"最后一公里"，拼装逻辑正确与否
与 LLM 文采无关，测试成本却低一个数量级。

## M1 · 真模型验收（2026-11-08，DeepSeek + mock 检索）

- **models.json 路径 bug**：`MODEL_DIR = parents[1] / "src"` 数错层级，28 个测试全绿
  照样炸——所有节点单测都 mock 了 `get_model`，**接缝之后的代码不被单测覆盖**。
  已补 `tests/test_models.py` 直接调 `load_model_registry()` 锁路径 + 节点名契约。
- **遗留隐患（M2 变长驻服务前必修）**：`researcher._build_system_prompt` 用 `@lru_cache`
  缓存的是**渲染结果**，`CURRENT_TIME` 会被进程冻死在首次调用当天；应改为只缓存模板
  原文、每次调用再替换占位符。
- DeepSeek 遵守度实测：输出全中文（locale 替换生效）、无行内引用、参考文献
  链接格式且条间空行（`_CITATION_RULE` 生效）、步骤数压住 `max_step_num` 上限。
- 意外惊喜：三步 LLM 均**主动识破 mock 检索数据**（[mock] 前缀 + example.com 域名），
  拒绝编造事实并输出信息缺口表格——"verify credibility" 约束有效，也印证
  M1 报告内容天花板 = mock 检索，接真实引擎后同管道出真内容。

---

## M2 · checkpoint + human_feedback（人机协同，2026-11-22）

**Java 原版**：编译期 `interruptBefore("human_feedback")` 停在节点**前**；恢复要
Controller/GraphProcess 手工 `getState → withResume → withHumanFeedback(对象)` 把决定
塞进 state 键；驳回时还得 `withoutResume()` 才能让下次路过再暂停。checkpointer 用
`MemorySaver`，`/chat/resume` 只在同进程存活期有效，重启即丢暂停任务。

**Python 版**：节点内 `interrupt(payload)` + `Command(resume=值)`；
`core/checkpoint.py` 工厂（空路径 MemorySaver 给测试 / SqliteSaver 给 CLI 跨进程）。

**差异与坑（全部实测得出）**：

1. **三合一**：节点内 interrupt 让暂停点在代码里可见、resume 值直接是函数返回值、
   "驳回后还能再停"免费获得（节点重跑天然再触发）——原版三处机制合成一行。
2. **interrupt() 会从头重放节点**：interrupt 之前的代码禁止有副作用（每次恢复都重跑）。
   human_feedback 只读 state，天然满足，但要明白**为什么**满足。
3. **强放行必须清空 feedback_content**（最隐蔽）：路由从 state 现算，
   `after_human_feedback` 看见上轮驳回残留意见会再弹回 planner → 死循环炸 recursion_limit。
   推论：**谁产生路由依据，谁负责善后**。原版靠显式 `*_next_node` 键反而没这坑。
4. **checkpointer 是注入策略，不是组装决策**：曾在 `build_graph()` 里硬编码
   `get_checkpoint_saver()`（MemorySaver），会静默废掉跨进程 `--resume`——CLI 传进来的
   SqliteSaver 被忽略。签名改为 `build_graph(checkpointer=None)`，策略归调用方。
5. **偏离架构文档"MemorySaver 起步"**：验收标准含"q 终止后 --resume 续跑"，必须落盘，
   直接 SqliteSaver。另：不用 `from_conn_string`（context manager 退出即关连接，
   CLI 需要活到进程结束的对象）；首次读写自动建表，无需预迁移。
6. **interrupt 硬依赖 checkpointer**（架构文档 §14.4）：没挂检查点的图走到审批节点直接
   报错——所有 M2 图级测试必须 `build_graph(get_checkpoint_saver(...))`。
7. **Pydantic 对象没有 `.get`**：`after_planner` 里 `plan.get("auto_accept_plan")` 双重错——
   对象错（那是 state 键不是 plan 字段）+ 方法错，运行时秒崩；且 state 读取必须给缺省
   `True`，否则 M1 全部图测试（输入没这键）集体变红。
8. **interrupt payload 要 plain dict**：它会被 checkpointer 序列化落盘，裸 Pydantic 对象
   进 payload 是赌序列器兼容；逐字段挑成 dict 最干净。
9. **IDE 自动导入两次塞幻觉模块**（`from turtle import title`、
   `from langgraph.core.config import Settings`）——review 清单加一条"扫未用/不存在导入"。

## M2 · reporter prompt 版（2026-11-22）

**Java 原版**：ReporterNode 组消息（system=reporter.md + 需求卡 + `getParallelMessages`
按 `researcher_content_i` 收集**连续前缀**）→ reporterAgent 流式成稿。

**Python 版**：同序；`research_results` 累加通道天然有序，直接遍历每条一个
HumanMessage——连续前缀收集逻辑整个消失（黑板设计的红利）。LLM 失败/无素材回退
M1 拼接版（保留为 `_assemble_fallback`，FR-7 错误不炸图）。

**差异与坑**：

1. **reporter.md 零占位符**（grep 实测）：`@lru_cache` 缓存原文安全——与 researcher 的
   教训对照，判断标准是"缓存内容是否含动态部分"，不是"能不能缓存"。
2. **接缝连锁第二次应验**：reporter 开始调 `get_model` → 所有图级测试必须补
   reporter patch，否则直接打真 API（models.json 教训同款：新增外部调用接缝，
   跨接缝测试要同步更新）。拼接版特征（FAILED/参考来源）移入 BoomReporter 降级专测。
3. failed 素材（带 `ERROR:` 前缀）照常喂 LLM，与原版一致，由 prompt 的
   credibility 约束处置，代码不做筛选。

## M2 · 真模型验收（2026-11-22）

CLI `--review` 审批环（暂停/驳回重规划/通过）与 `q` 终止 → `--resume` 跨进程续跑
验收通过。检索仍为 mock，报告内容天花板同 M1（管道验证优先）。

---

## P3-1 · researcher 并行化（2026-12-02）

**Java 原版**：4 个 `researcher_i` 静态并行节点，`assigned_<节点名>` 精确匹配防重复认领。

**Python 版**：单节点 `async def` + `asyncio.gather` 一次清空全部 pending，
`Semaphore(RESEARCH_CONCURRENCY=4)` 限流保护下游；条件边自循环退化为保险。

**差异与坑**：

1. **不用 Send API 的原因**：`current_plan` 是覆盖通道，Send 多分支各回写完整计划会
   last-writer-wins 互相抹掉终态——不报错、静默坏状态。gather 在同一节点同一份副本上
   写，仍是单写者。Send 的正确用法需"分支只返回累加结果 + join 节点回填计划"的拓扑
   重构，留作选修。
2. **LangGraph 1.x 同步 invoke 不驱动 async 节点**：直接抛 `No synchronous function
   provided`（实测，推翻"内部会起事件循环"的想当然）。CLI 连带迁 `ainvoke/aget_state`；
   同步 SqliteSaver 不支持 async 执行 → 统一 AsyncSqliteSaver，同步工厂删除。
3. **deepcopy 先于 pending 筛选**：筛选基于原 plan 会把活对象交给 `_run_step` 原地改。
4. **try/except 在 `_run_step` 内部**消化成 failed，绝不冒到 gather（否则一步失败丢掉
   其他步已完成结果）；信号量包住"检索+模型"整段。
5. **gather 保序**：三个累加通道按步骤顺序展平；按完成顺序收集会让引用来源跨运行漂移。
6. **lru_cache 只缓存模板原文**，CURRENT_TIME 每次现取——M1 遗留隐患在此修复。
7. **可测加速**：3 步各 sleep(0.1) 总耗时 0.104s（串行 ≥0.3s），计时断言阈值 0.25 留余量。
8. **契约变更要显式记录**："单次认领一步"→"一次清空 pending"，test_researcher 同步迁移，
   不是把测试改绿而是承认语义变了。

## P3-2 · ES 知识库基建（2026-12-10）

**Java 原版**：`rag.vector-store-type: pgvector`（Spring AI PgVectorStore）。

**Python 版**：ES 8.x 单引擎（BM25 + dense_vector kNN）+ **应用层 RRF**。选型分道理由：
贴合 ES 学习目标、单组件免双写一致性、RRF 纯函数在日后拆 ES+Qdrant 时原样复用。

**差异与坑**：

1. **替身必须复刻真实接缝契约**（本次最贵教训）：`_hits` 实现返回 `doc_id` 键，
   消费方与测试替身全用 `id` → 真 ES 路径 KeyError，而 59 个测试全绿——替身按错误
   契约造数据，测试保护的是假世界。修实现对齐文档契约，并应给 `_hits` 本身补契约单测。
2. **refresh ≈1s**：bulk 用 `refresh="wait_for"`，不靠 sleep 赌近实时窗口。
3. **dims 建索引时焊死**：`ensure_index` 不更新已存在索引的 mapping；换嵌入模型 =
   删索引 + 全量重 ingest（新旧模型向量空间不兼容，维度相同也不能混）。
4. **嵌入接缝**：Protocol + FakeEmbedder"关键词轴"（共享关键词向量相近，语义排序可
   断言）+ crc32 兜底；DashScope 兼容模式批量 ≤10，内部分批保序拼接。
5. **RRF 纯函数**：score=Σ1/(k+rank)，缺席不计；同分按 id 升序保证确定性；
   "双路共识 > 单路冠军"有专测。引擎内 RRF 有 license 门槛且黑盒，应用层自写反而
   是拆分后唯一保留的资产。
6. **ES 客户端生命周期**：lru_cache 单例，lifespan/脚本 finally 显式 close。

## P3-3 · ingest 端点 + 多路融合（2026-12-10）

**Java 原版**：RagNode 产出 `rag_content` 注入 planner/reporter 消息。

**Python 版**：`POST /api/v1/ingest` 薄端点 → `ingest_text`（切分/嵌入/bulk，
sha256 指纹 doc_id + 先清场再写 = 幂等）；researcher 内 `_kb_results_safe` 把
`hybrid_search` 结果适配成 web_search 契约后与 web 路 gather 并行注入。

**差异与坑**：

1. **契约适配是边界职责**：hybrid 返回 `{id,score,content,source,seq}`，注入/记账/
   引用认 `{title,url,content}`——两头契约都不改，消费处映射。`url=kb://{chunk_id}`
   约定让报告引用可溯源到 chunk（admin 展示日后可解析）。
2. **KB 路可降级**：ES 是可选基建，失败 → warning + 空列表，步骤照走 web 路完成
   （FR-7 精神延伸到检索层）；try 只包 KB 路，不包 gather 整体。
3. **conftest autouse 掐断真 IO**：接线后所有走 researcher 的测试默认会打真 ES；
   autouse 把 `knowledge.hybrid_search` 换空假函数。要测真融合的用例在模块导入时
   捕获原函数、用例内恢复（fixture 运行前捕获才拿得到真身）。
4. **模块引用 vs from-import**：`import knowledge as kb` 使 patch 模块属性一处穿透；
   from-import 拷贝引用则必须 patch 消费方命名空间（test_knowledge 头部坑位提醒）。
5. **裸 return 半成品被 except 掩盖**：`_kb_results_safe` 曾写一半（裸 return → None），
   `web + None` TypeError 被降级 except 吞掉 → 联网步骤静默全 failed。降级兜底会
   掩盖半成品代码，review 时"return 后面有没有东西"要扫一眼。
6. **配置陷阱 fail-fast**：LLM key 为空静默回退 DeepSeek key 打去千问端点 → 误导性
   401。改为缺 base/key 直接 RuntimeError。.env 存取值/密钥，config.py 存声明/
   非敏感缺省——密钥进源码即进 git。
7. **验收**：千问 token-plan（qwen4-max + 新嵌入模型）真 ES 实测 ingest → hybrid →
   researcher 注入 web 3 条 + KB 5 条，契约与降级路径均验证。
