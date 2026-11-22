"""OpenAI 兼容实现：DeepSeek / GLM / Qwen / OpenAI 共用一套代码。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
from collections.abc import AsyncIterator

from .base import ChatRequest, LLMClient, LLMError, LLMResponse, TokenStream, TokenUsage

_RETRY_ATTEMPTS = 3
_RETRY_BASE_SECONDS = 0.5
# ASKBI-2（评审 4.0）：SDK 默认 timeout=600s 对本链路过长（SSE 挂死无兜底），
# 显式收紧；SDK 内层重试归零（曾默认 2 次，叠加应用层 3 次 → 单次 chat 最多 9 次 HTTP），
# 重试完全自管（退避+抖动+尊重 Retry-After，见 _retry_delay_seconds）。
_REQUEST_TIMEOUT_SECONDS = 120.0
_CONNECT_TIMEOUT_SECONDS = 10.0
_MAX_RETRY_AFTER_SECONDS = 30.0


class OpenAICompatibleClient(LLMClient):
    def __init__(self, base_url: str, api_key: str, model: str, provider: str):
        import httpx
        from openai import AsyncOpenAI

        self._client = AsyncOpenAI(
            base_url=base_url, api_key=api_key,
            max_retries=0,   # ASKBI-2：SDK 重试归零，上限语义收敛到应用层 _RETRY_ATTEMPTS
            timeout=httpx.Timeout(_REQUEST_TIMEOUT_SECONDS, connect=_CONNECT_TIMEOUT_SECONDS),
        )
        self._model = model
        self._provider = provider
        self._closed = False

    async def chat(self, req: ChatRequest) -> LLMResponse:
        messages = [
            {"role": "system", "content": req.system},
            {"role": "user", "content": req.user},
        ]
        kwargs: dict = {
            "model": self._model,
            "messages": messages,
            "temperature": req.temperature,
        }
        if req.json_mode:
            # DeepSeek 开启 json_object 时要求 prompt 中出现 "json" 字样，这里天然满足
            kwargs["response_format"] = {"type": "json_object"}

        last_err: Exception | None = None
        for attempt in range(_RETRY_ATTEMPTS):
            try:
                resp = await self._client.chat.completions.create(**kwargs)
                break
            except self._retryable_errors() as e:
                # 瞬时故障（连接/超时/限流/服务端错误）：自管退避重试；4xx 语义错误不重试
                last_err = e
                if attempt < _RETRY_ATTEMPTS - 1:
                    await asyncio.sleep(_retry_delay_seconds(e, attempt))
            except Exception as e:
                raise LLMError(f"LLM 调用失败（不重试）: {e}") from e
        else:
            raise LLMError(f"LLM 调用重试 {_RETRY_ATTEMPTS} 次仍失败: {last_err}") from last_err

        choice = resp.choices[0]
        usage = TokenUsage(
            prompt_tokens=getattr(resp.usage, "prompt_tokens", 0) or 0,
            completion_tokens=getattr(resp.usage, "completion_tokens", 0) or 0,
        )
        return LLMResponse(
            content=choice.message.content or "",
            usage=usage,
            provider=self._provider,
            model=self._model,
        )

    @staticmethod
    def _retryable_errors() -> tuple[type[Exception], ...]:
        import openai

        return (
            openai.APIConnectionError,
            openai.APITimeoutError,
            openai.RateLimitError,
            openai.InternalServerError,
        )

    def chat_stream(self, req: ChatRequest) -> TokenStream:
        """token 级流式（[1B7]）：openai SDK stream=True 增量产出 + usage 终局回填。

        usage 口径（实测确认 DashScope compatible-mode 行为）：传
        stream_options={"include_usage": True} 后 usage 随**最后一个 chunk** 返回
        （该 chunk choices 为空、usage 非 None，此前 chunk 的 usage 恒 None）——
        故逐 chunk 捕获、最后写入为准，天然兼容「末帧回 usage」与「中途回 usage」
        两种形态；全程无 usage 时按字符数粗估兜底（_fallback_usage），记账不中断。

        重试边界（PC POLICY-10 先例同款）：首字节前（尚未产出任何增量）瞬时故障
        按 chat 同口径自管退避重试（重试从建流开始，消费方未收到任何内容）；一旦
        已产出增量（字节已外推给消费方/SSE 已发给前端）**绝不重试**——重试会造成
        已外推内容重复，只能以 LLMError 终止本次流（节点层走各自降级路径）。
        """
        ts = TokenStream()
        messages = [
            {"role": "system", "content": req.system},
            {"role": "user", "content": req.user},
        ]
        kwargs: dict = {
            "model": self._model,
            "messages": messages,
            "temperature": req.temperature,
            "stream": True,                              # token 级流式
            "stream_options": {"include_usage": True},   # usage 随流末 chunk 回传
        }
        if req.json_mode:
            kwargs["response_format"] = {"type": "json_object"}

        async def _gen() -> AsyncIterator[str]:
            last_err: Exception | None = None
            yielded = False   # 诚实边界标记：首字节后不可重试（POLICY-10）
            for attempt in range(_RETRY_ATTEMPTS):
                stream = None
                try:
                    stream = await self._client.chat.completions.create(**kwargs)
                    async for chunk in stream:
                        usage = getattr(chunk, "usage", None)
                        if usage is not None:
                            ts.usage = TokenUsage(
                                prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
                                completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
                            )
                        choices = getattr(chunk, "choices", None) or []
                        delta = (getattr(choices[0], "delta", None) if choices else None)
                        token = getattr(delta, "content", None) if delta is not None else None
                        if token:
                            yielded = True
                            yield token
                    ts.provider, ts.model = self._provider, self._model
                    if ts.usage.total == 0:
                        ts.usage = _fallback_usage(req, ts.content)
                    return
                except self._retryable_errors() as e:
                    if yielded:
                        raise LLMError(
                            "LLM 流式首字节后中断（不重试——增量已外推，重试会重复内容）"
                        ) from e
                    last_err = e
                    if attempt < _RETRY_ATTEMPTS - 1:
                        await asyncio.sleep(_retry_delay_seconds(e, attempt))
                except Exception as e:
                    raise LLMError(f"LLM 流式调用失败（不重试）: {e}") from e
                finally:
                    if stream is not None:
                        await self._drain_close(stream)   # 释放传输层连接（幂等）
            raise LLMError(
                f"LLM 流式调用重试 {_RETRY_ATTEMPTS} 次仍失败: {last_err}"
            ) from last_err

        return ts.bind(_gen())

    @staticmethod
    async def _drain_close(stream: object) -> None:
        """best-effort 释放流式传输层连接（错误路径防连接池泄漏；正常耗尽路径幂等）。

        关闭失败不得掩盖主错误（真 AsyncStream.aclose 与测试桩均兼容）。
        """
        aclose = getattr(stream, "aclose", None)
        if aclose is None:
            return
        with contextlib.suppress(Exception):
            await aclose()

    async def aclose(self) -> None:
        """关停时释放连接池（ASKBI-2：连接曾从不显式关闭，创建/关闭不配对靠 GC 兜底）。"""
        if not self._closed:
            self._closed = True
            await self._client.aclose()


def _retry_delay_seconds(err: Exception, attempt: int) -> float:
    """自管重试退避（ASKBI-2）：指数退避 + 随机抖动（防惊群）；
    限流响应携带 Retry-After 时尊重之（钳上界防恶意大值挂死重试预算）。"""
    headers = getattr(getattr(err, "response", None), "headers", None) or {}
    raw = headers.get("retry-after") if hasattr(headers, "get") else None
    if raw is not None:
        try:
            return min(float(raw), _MAX_RETRY_AFTER_SECONDS)
        except (TypeError, ValueError):
            pass
    return _RETRY_BASE_SECONDS * (2**attempt) + random.uniform(0, _RETRY_BASE_SECONDS)


def _fallback_usage(req: ChatRequest, content: str) -> TokenUsage:
    """OpenAI 兼容服务偶尔不回 usage，用字符数粗估，保证记账不中断。

    AB-6a-F2（评审 6.0）：prompt 曾写成 len(system) + len(user)//4 + 1——
    除法只作用在 user 段（运算符优先级真 bug，system 段全额计入）；修正为
    两段合计后整除（(len(system)+len(user))//4+1），与 completion 口径一致。
    """
    return TokenUsage(
        prompt_tokens=(len(req.system) + len(req.user)) // 4 + 1,
        completion_tokens=len(content) // 4 + 1,
    )


def load_json_loose(text: str) -> dict:
    """容错解析：剥掉 ```json 围栏后解析。"""
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[-1].rsplit("```", 1)[0]
    return json.loads(t)
