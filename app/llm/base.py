"""LLM 抽象层：所有节点只依赖这里的接口，不感知具体厂商。

调用约定：
- node 字段标识调用方（clarifier/sql_agent/insight/qa），便于记账与 mock 分发；
- user 字段统一放 JSON 序列化的上下文 payload，真实模型可读，mock 可解析；
- json_mode=True 时要求返回合法 JSON 文本，由调用方用 pydantic 校验并进入修复循环。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol

from pydantic import BaseModel, Field


class LLMError(RuntimeError):
    """LLM 调用在重试耗尽后仍失败（网络/限流/超时/坏响应）。

    节点层捕获它做各自语义的降级（澄清放行/生成拒答/叙述留空/质检走确定性结论），
    保证 LLM 服务不可用时系统仍给出诚实答案而不是 500。
    """


class TokenUsage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0

    @property
    def total(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class ChatRequest(BaseModel):
    node: str
    system: str
    user: str
    json_mode: bool = False
    temperature: float = 0.1
    # [1B7] token 级流式意图标记：默认 False=一次性返回（现有行为零变化）。
    # 请求流式走 LLMClient.chat_stream(req)（方法即入口）；本字段供调用方/实现方
    # 识别意图，chat() 不据此改变行为。
    stream: bool = False


class LLMResponse(BaseModel):
    content: str
    usage: TokenUsage = Field(default_factory=TokenUsage)
    provider: str = "mock"
    model: str = "mock"


class TokenStream:
    """token 级流式应答的统一聚合壳（chat_stream 契约的返回载体）。

    - 消费方视角：本壳实现 AsyncIterator[str]——async-for 逐 token 取增量
      （SSE delta 帧的直接来源）；流耗尽后 content/usage/provider/model 可读，
      as_response() 与 chat() 的 LLMResponse 同口径——流式模式的记账回填
      （节点层 _record_usage 直接收 LLMResponse，token 记账不因流式而中断）。
    - 实现方视角：构造后 bind() 接线内部生成器；生成器迭代中逐 token 产出
      （壳自动聚合）并在终局回填 usage/provider/model——增量聚合与 usage
      回填在同一处收口，无全局状态、无并发竞态。
    中途停止消费（断连取消）：content 为已消费部分（诚实部分聚合），
    未读增量随底层流一并被取消丢弃。
    """

    def __init__(self) -> None:
        self._gen: AsyncIterator[str] | None = None
        self._parts: list[str] = []
        self.usage = TokenUsage()
        self.provider = ""
        self.model = ""

    def bind(self, gen: AsyncIterator[str]) -> TokenStream:
        """接线内部生成器（实现方构造后立即调用；async-for 前必须已接线）。"""
        self._gen = gen
        return self

    @property
    def content(self) -> str:
        """增量聚合全文（chunk.delta 拼接口径）。"""
        return "".join(self._parts)

    def as_response(self) -> LLMResponse:
        """聚合为 LLMResponse（与 chat() 同口径；provider/model 缺省按 mock 兜底）。"""
        return LLMResponse(
            content=self.content,
            usage=self.usage,
            provider=self.provider or "mock",
            model=self.model or "mock",
        )

    def __aiter__(self) -> AsyncIterator[str]:
        return self

    async def __anext__(self) -> str:
        if self._gen is None:
            raise StopAsyncIteration
        token = await self._gen.__anext__()
        self._parts.append(token)
        return token


class LLMClient(Protocol):
    async def chat(self, req: ChatRequest) -> LLMResponse: ...

    def chat_stream(self, req: ChatRequest) -> TokenStream:
        """token 级流式的默认实现：chat 整体生成后单帧 yield。

        兼容降级语义（[1B7]）：未实现真流式的客户端（mock/第三方鸭子实现）
        零成本获得 chat_stream 能力——SSE 契约不变（delta 退化为单帧），
        行为可预期。实现方覆写时保持同一返回壳（TokenStream）与记账口径。
        """
        ts = TokenStream()

        async def _gen() -> AsyncIterator[str]:
            resp = await self.chat(req)
            ts.usage = resp.usage
            ts.provider = resp.provider
            ts.model = resp.model
            yield resp.content

        return ts.bind(_gen())
