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
- [x] `core/llm.py`：ChatOpenAI 工厂（OpenAI 兼容 base_url，DeepSeek / Qwen / OpenAI 通吃）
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

### P3 并行研究 + RAG → `v0.3.0` ✅（2026-12-10 验收通过，tag 待打）

- [x] Researcher 并行执行计划步骤：async 节点 + `asyncio.gather` + 信号量（2026-12-02，45 测试全绿）
- [x] ES 8.x 单引擎知识库：BM25 + dense_vector kNN，应用层 RRF 融合（2026-12-10）
- [x] `POST /api/v1/ingest`：文档切分、嵌入、bulk 入库（2026-12-10，sha256 指纹幂等）
- [x] 检索融合：web 搜索 + 本地知识库多路召回（2026-12-10，KB 路可降级）
- [ ] （可选演进）拆分 ES(BM25) + Qdrant(向量)，RRF 融合函数原样复用

学习点：asyncio.gather / 信号量限流；ES dense_vector 与 kNN；RRF 融合算法；嵌入接缝与 Fake 替身。
产出标准：上传的知识库文档可被研究引用；多步骤并行执行有可测加速。

### P4 生产化 + admin 集成 → `v1.0.0`

- [ ] JWT 校验：与 admin 共享 HS512 密钥，打通登录态（三集成点中最难，放最后）
- [ ] `PostgresSaver` 持久化 checkpoint
- [ ] 质检回环：Reporter 前加 reflection 节点，报告不达标回 Researcher 补研
- [ ] 可观测：OpenTelemetry / Langfuse trace
- [ ] docker compose 全容器化验证
- [ ] admin 侧：任务管理 + 报告展示页面（调 ai API）

学习点：生产级鉴权、可观测性、容器化交付。

## 技术决策记录

| 决策点 | 结论 | 理由 |
|---|---|---|
| LLM 接入 | OpenAI 兼容接口，`base_url` / `model` 全部可配 | DeepSeek / Qwen / OpenAI 通吃，换模型零成本（2026-10 定） |
| State 定义 | TypedDict + Annotated reducer | LangGraph 社区惯例，比纯 Pydantic state 少踩坑 |
| 结构化输出 | Pydantic + `with_structured_output` | planner / reflect 场景标准做法，顺带练 Pydantic V2 |
| Prompt 管理 | `prompts/` 独立文件，代码只做加载渲染 | 便于对照 Java 原版调优 |
| 测试策略 | 节点单测 mock LLM + fake LLM 图集成测试 | 图的 bug 多在边不在节点 |
| 依赖引入 | 按 P1-P4 分阶段加 | 骨架期不背重依赖树（见 pyproject.toml 注释） |
| 向量检索 | ES 单引擎起步（BM25 + dense_vector kNN，应用层 RRF）；预留拆 ES+Qdrant | 贴合 ES 技术栈学习目标；单组件免双写一致性；RRF 融合函数拆分后原样复用。与 Java 原版 pgvector 分道（2026-12-02 定） |
| LLM key 策略 | 无回退，缺 base/key 直接报错 | 静默回退曾把 DeepSeek key 发去千问端点，报误导性 401（2026-12-10 改 fail-fast） |
| LLM 供应商 | 千问 token-plan 代理（qwen4-max），OpenAI 兼容 | DeepSeek 余额不足后切换；base/key/model 全可配决策兑现零代码换商（2026-12-10） |

## 与 admin 的集成点（P2 后陆续接通）

1. **JWT 共享**：admin 登录签发（HS512），ai 用同一密钥校验 → P4
2. **数据分治**：admin 用 MySQL，ai 检索用 ES（P3），checkpoint P4 落 Postgres，Redis 共享实例、db 号隔离（admin=0，ai=1）→ 已定（P3 改 ES）
3. **任务/文件 API**：admin 上传知识库文件调 ai 的 ingest；研究任务由 ai 写库、admin 展示 → P3 起
