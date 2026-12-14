"""API 请求模型（Pydantic，FastAPI 自动校验并生成 OpenAPI 文档）。"""

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class ResearchRequest(BaseModel):
    """POST /api/v1/research 请求体。"""

    query: str = Field(min_length=1, description="研究问题")
    max_step_num: int | None = Field(default=None, ge=1, le=10, description="缺省用服务端配置")
    auto_accept_plan: bool = Field(default=True, description="False = 计划生成后暂停等人工审批")


class FeedbackRequest(BaseModel):
    """POST /api/v1/research/{thread_id}/feedback 请求体。

    与 CLI ask_human 的 resume 契约同构：{"accept": bool, "feedback": str}。
    节点侧把"驳回但意见为空"当通过，所以驳回必须带意见——这条校验和
    CLI 里"空意见重收"是同一道闸门，少了它 HTTP 端的驳回会被静默变成通过。
    """

    accept: bool
    feedback: str = ""

    @model_validator(mode="after")
    def _reject_needs_feedback(self) -> "FeedbackRequest":
        if not self.accept and not self.feedback.strip():
            raise ValueError("驳回（accept=false）必须附修改意见")
        return self


class IngestRequest(BaseModel):
    """POST /api/v1/ingest 请求体。"""

    text: str = Field(min_length=1, description="待索引的文本")
    source: str = Field(min_length=1, description="来源标识（文件名/URL），供引用溯源")


class IngestResponse(BaseModel):
    """POST /api/v1/ingest 响应体。"""

    chunks: int
    source: str


class CoordinatorDecision(BaseModel):
    intent: Literal["chat", "research"] = Field(description="寒暄闲聊=chat，需要检索研究=research")
    reply: str = Field(default="", description="intent=chat 时的直接回复；research 时留空")


class StepReflection(BaseModel):
    sufficient: bool = Field(description="现有信息是否足以支撑本步骤结论")
    gaps: str = Field(default="", description="不足时：缺什么")
    follow_up_query: str = Field(default="", description="不足时：补检索查询")

class QualityVerdict(BaseModel):
    passed: bool = Field(description="报告是否达标：覆盖研究问题、有引用、结构完整")
    issues: str = Field(default="", description="不达标时：具体问题")
    gap_queries: list[str] = Field(default_factory=list, description="不达标时：补研查询列表")
