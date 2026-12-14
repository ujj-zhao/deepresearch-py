# DeepResearch AI 服务路线图

> 参考原型：[spring-ai-alibaba-deepresearch](https://github.com/alibaba/spring-ai-alibaba/tree/main/spring-ai-alibaba-examples/deepresearch)（Java）。
> 推进原则：**先 CLI 跑通闭环 → 再服务化 → 再加能力 → 最后生产化**。
> 每阶段结束都是可运行、可演示的状态；完成即打 tag，并对照 Java 原版写实现笔记（记录设计差异，沉淀学习素材）。

## 目标图编排

```mermaid
flowchart TD
    START([START]) --> C["协调员 Coordinator<br/>意图路由 · P1"]
    C -->|闲聊| CHAT([直接回复])
    C -->|深度研究| P["规划器 Planner<br/>生成步骤化研究计划 · P1"]
    P --> HF["人工确认 Human Feedback<br/>interrupt 暂停 · P2"]
    HF -->|修改计划| P
    HF -->|接受计划| R["研究员 Researcher<br/>循环：检索 → 压缩 → 反思 · P3 并行+RAG"]
    R -->|信息不足| R
    R -->|信息足够| RP["报告员 Reporter<br/>汇总生成 Markdown 报告 · P1"]
    RP --> E([END])
```

- 实线主路径：协调 → 规划 → 确认 → 研究 → 报告
- 虚线分支：闲聊直接回复 / 修改计划回退 / 信息不足继续检索
- 研究员是复杂度核心：P1 先串行循环，P3 再并行化 + 接 RAG

## 阶段计划

### P1 最小图闭环 → `v0.1.0` ✅（2026-11-08 真模型验收通过）

- [x] 依赖引入：`langgraph`、`langchain-core`、`openai`
- [x] `core/config.py` 扩展：LLM 配置（`LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`，预留按节点覆盖）
- [x] `core/llm.py`：ChatOpenAI 工厂（OpenAI 兼容 base\_url，DeepSeek / Qwen / OpenAI 通吃）
- [x] `graph/state.py`：`ResearchState`（TypedDict + Annotated reducer）→ 实际落在 `domain/state.py`
- [x] `graph/nodes/`：planner / researcher / reporter 节点函数（coordinator 未做，意图路由延后）
- [x] planner 结构化输出：Pydantic `ResearchPlan`（`with_structured_output`）
- [x] `graph/build.py`：StateGraph 组装 + 条件边（researcher 循环；coordinator 分支未做）
- [x] `prompts/`：各节点 prompt 模板独立文件
- [x] CLI 入口：`uv run deepresearch "研究问题"` 输出 Markdown 报告
- [x] 测试：节点单测（mock LLM）+ 图整体集成测试（fake LLM）

学习点：StateGraph / 条件边 / reducer 模型（对照 Spring 状态机思维）；Pydantic V2 结构化输出。
产出标准：CLI 端到端出报告，打 tag `v0.1.0`。

### P2 服务化 + 人机协同 → `v0.2.0` ✅（人机协同 2026-11-22 CLI 级；服务化 M2.5 补齐，curl 验收通过）

- [x] `POST /api/v1/research`：SSE 流式（`StreamingResponse` + async generator）→ M2.5 完成
- [x] SSE 事件协议：`start` / `node_start` / `token` / `node_end` / `interrupt` / `done` / `error` → M2.5 完成
- [x] planner 后 `interrupt()`：计划生成即暂停（节点内 `interrupt(payload)`，CLI `--review` 驱动）
- [x] 反馈恢复执行（接受 / 驳回重规划）：CLI 级 `Command(resume=...)` + `--resume` 跨进程续跑；HTTP 端点随服务化补
- [x] checkpointer 工厂：`core/checkpoint.py`（MemorySaver 测试 / SqliteSaver 落盘，P4 换 Postgres 只改此文件）

学习点：async generator / yield；SSE 协议；LangGraph interrupt + checkpoint 状态恢复。
产出标准：curl 能看到流式进度，能在计划处暂停并恢复。（暂停-恢复已达成；流式随服务化验收）

### P3 并行研究 + RAG → `v0.3.0` ✅（2026-12-10 验收通过；2026-12-12 IQS 真引擎收尾，tag 待打）

- [x] Researcher 并行执行计划步骤：async 节点 + `asyncio.gather` + 信号量（2026-12-02，45 测试全绿）
- [x] ES 8.x 单引擎知识库：BM25 + dense\_vector kNN，应用层 RRF 融合（2026-12-10）
- [x] `POST /api/v1/ingest`：文档切分、嵌入、bulk 入库（2026-12-10，sha256 指纹幂等）
- [x] 检索融合：web 搜索 + 本地知识库多路召回（2026-12-10，KB 路可降级；web 路 2026-12-12 接 IQS 真引擎）
- [x] web_search 接真实搜索引擎（IQS HTTP 直连，2026-12-12 完成，74 测试全绿）：
      `POST cloud-iqs.aliyuncs.com/search/unified`，httpx 异步 + 重试 3 次·间隔 500ms；
      替换 `core/tooling.py` mock，title/url/content 契约不变，追加 weight（rerankScore 映射）；
      researcher 调用点 `to_thread(invoke)` → `ainvoke`；测试用 httpx.MockTransport 假引擎

学习点：asyncio.gather / 信号量限流；ES dense\_vector 与 kNN；RRF 融合算法；嵌入接缝与 Fake 替身。
产出标准：上传的知识库文档可被研究引用；多步骤并行执行有可测加速。

### P4 agent 能力深化 + 生产化 → `v1.0.0`（agent 为主，生产化在后，JWT 收尾）

**agent 主线（优先推进）**

- [x] coordinator 意图路由：寒暄直答 / 研究入流水线（2026-12-14 验收通过；
      实战坑：thinking 模型禁强制 tool_choice，models.json 加 enable\_thinking 关闭）
- [x] 信息过滤：按 IQS rerankScore 权重过滤检索结果（2026-12-14 验收通过；
      对应原版 queryAndFilter，KB 策展信任 weight=1.0 恒过闸）
- [x] 质检回环 a：步骤级反思（2026-12-14 验收通过；researcher 协程内有界循环，
      不足补检索重做，REFLECTION\_MAX\_ATTEMPTS 封顶，裁判 fail-open）
- [x] 质检回环 b：报告级质检（2026-12-14 验收通过；quality\_check 孤儿节点复活，
      不达标写补研步骤回 researcher，MAX\_QUALITY\_ROUNDS 到顶强放行，死循环回归测试在位）
- [ ] professional\_kb\_decision（顺带）：现为每步必查 KB + 降级；"要不要查"判断属优化
- [ ] user\_file\_rag：随 admin 文件上传链路落地（请求级临时附件 RAG；依赖 admin 侧，可后移）

**生产化与 admin 集成（agent 主线之后）**

- [ ] `PostgresSaver` 持久化 checkpoint
- [ ] 可观测：OpenTelemetry / Langfuse trace
- [ ] docker compose 全容器化验证
- [ ] admin 侧：任务管理 + 报告展示页面（调 ai API）
- [ ] JWT 校验：与 admin 共享 HS512 密钥，打通登录态（三集成点中最难，压轴最后）

学习点：意图路由 / 分支 handoff；reflection 状态机；生产级鉴权、可观测性、容器化交付。

### P5 现代 agent 补强 → `v1.1.0`（原版架构图也没有、但现代 agent 必须有的层）

- [ ] 不可信内容注入防御：web/KB 注入内容隔离与标记（spotlighting/定界符 + 指令剥离），
  防提示注入劫持 researcher（搜索结果与 KB 内容皆不可信输入）
- [ ] 上下文预算：累积研究结果的截断/压缩策略与 token 预算分配（IQS 双闸是其雏形）
- [ ] 成本上限：全图 token 预算封顶 + 超限降级/熔断（reflection 重试也烧钱，要管总账）
- [ ] （可选演进，自 P3 移入）拆分 ES(BM25) + Qdrant(向量)，RRF 融合函数原样复用

学习点：prompt injection 防御、上下文工程、token 计量与韧性设计。
产出标准：注入攻击样例不劫持流程；长研究不炸上下文；超预算任务可控终止。

## 原版节点覆盖与时机（对照理解报告 §1.1）

> 移植 ≠ 照抄每个节点：等价消解的记消解理由，未做的记排期与依赖。
> 原版功能架构图存档：[original-functional-architecture.png](original-functional-architecture.png)
> （模块级视角；覆盖参考而非规格书，见决策记录"ROADMAP 定位"）。

| 原版节点                                              | 状态       | 时机 / 理由                                             |
| ------------------------------------------------- | -------- | --------------------------------------------------- |
| planner / reporter / researcher / human\_feedback | ✅        | M1 / M2 / P3-1（researcher 的结果反思/信息过滤子项未做，见下）        |
| researcher 结果反思 / 信息过滤                            | P4       | 步骤级反思（waiting\_reflecting 状态机等价物）+ rerankScore 权重过滤 |
| information                                       | 消解       | `with_structured_output` 直接解析 + 重试，解析回炉环节点消失（M1）    |
| research\_team / parallel\_executor               | 消解       | 条件边 + 节点内 gather 替代完成度中枢与分发器（P3-1）                  |
| professional\_kb\_rag                             | ✅        | P3-2/3 ES 知识库 + 融合                                  |
| quality\_check                                    | P4       | 原版孤儿节点（无入边，上游 bug）；P4 reflection 质检回环为其正确复活         |
| coordinator                                       | P4 开头    | 意图路由小节点：寒暄直答 / 研究入流水线，练分支 + handoff                 |
| user\_file\_rag                                   | P4       | 随 admin 文件上传链路落地（请求级临时附件 RAG）                       |
| professional\_kb\_decision                        | P4 顺带    | 现为每步必查 KB + 降级；"要不要查"判断属优化                          |
| rewrite\_multi\_query / background\_investigator  | 选修（P4 后） | 查询改写/多查询扩展 + 规划前背景调查；多查询召回喂 RRF，真引擎接完后收益最大          |
| short\_user\_role\_memory                         | 选修（P4 后） | 跨会话画像依赖 Redis/PG 与 admin 登录态，生产化地基先行                |
| coder\_0..3                                       | 长期搁置     | 真代码执行需沙箱安全边界，复杂度最高主线收益最低；processing 维持 LLM 分析降级     |

## 技术决策记录

| 决策点        | 结论                                                       | 理由                                                                          |
| ---------- | -------------------------------------------------------- | --------------------------------------------------------------------------- |
| LLM 接入     | OpenAI 兼容接口，`base_url` / `model` 全部可配                    | DeepSeek / Qwen / OpenAI 通吃，换模型零成本（2026-10 定）                               |
| State 定义   | TypedDict + Annotated reducer                            | LangGraph 社区惯例，比纯 Pydantic state 少踩坑                                        |
| 结构化输出      | Pydantic + `with_structured_output`                      | planner / reflect 场景标准做法，顺带练 Pydantic V2                                    |
| Prompt 管理  | `prompts/` 独立文件，代码只做加载渲染                                 | 便于对照 Java 原版调优                                                              |
| 测试策略       | 节点单测 mock LLM + fake LLM 图集成测试                           | 图的 bug 多在边不在节点                                                              |
| 依赖引入       | 按 P1-P4 分阶段加                                             | 骨架期不背重依赖树（见 pyproject.toml 注释）                                              |
| 向量检索       | ES 单引擎起步（BM25 + dense\_vector kNN，应用层 RRF）；预留拆 ES+Qdrant | 贴合 ES 技术栈学习目标；单组件免双写一致性；RRF 融合函数拆分后原样复用。与 Java 原版 pgvector 分道（2026-12-02 定） |
| LLM key 策略 | 无回退，缺 base/key 直接报错                                      | 静默回退曾把 DeepSeek key 发去千问端点，报误导性 401（2026-12-10 改 fail-fast）                 |
| LLM 供应商    | 千问 token-plan 代理（qwen4-max），OpenAI 兼容                    | DeepSeek 余额不足后切换；base/key/model 全可配决策兑现零代码换商（2026-12-10）                    |
| web 搜索引擎 | IQS HTTP 直连，不走千问平台 MCP | 确定性预搜索管道用不上 MCP 的 LLM 自主选工具；MCP 标准化传输而非结果 schema，换商适配器照样要写；IQS 原生 rerankScore/权威分是 P4 过滤与 P5 预算的质量信号。Token Plan key（sk-sp-）不覆盖 IQS 与 MCP 商店，IQS 需阿里云控制台独立开通。MCP 学习延后到 LLM tool-calling 场景（2026-12-11 定） |
| P4 排序 | agent 能力优先（coordinator → 信息过滤 → 质检回环），生产化在后，JWT 压轴；ES+Qdrant 拆分移 P5 | 学习主线是 agent 本身；JWT 依赖 admin 登录态最难放最后；向量拆分属纯架构练习让路（2026-12-12 定） |
| ROADMAP 定位 | 能力主线；原版架构图仅作覆盖参考；现代缺口补 P5                                | 学习目标 ≠ 功能对齐；原版自身有缺陷（孤儿节点/未绑定工具），不做移动靶（2026-12-10 定）                         |

## 与 admin 的集成点（P2 后陆续接通）

1. **JWT 共享**：admin 登录签发（HS512），ai 用同一密钥校验 → P4
2. **数据分治**：admin 用 MySQL，ai 检索用 ES（P3），checkpoint P4 落 Postgres，Redis 共享实例、db 号隔离（admin=0，ai=1）→ 已定（P3 改 ES）
3. **任务/文件 API**：admin 上传知识库文件调 ai 的 ingest；研究任务由 ai 写库、admin 展示 → P3 起
