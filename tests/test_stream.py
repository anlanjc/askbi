"""token 级 LLM 流式回归（[1B7]）：SSE 从帧级推进到 token 级的完整叙事。

四层契约位各有着落：
- ChatRequest.stream 开关（默认 False=现有一次性返回行为零变化）；
- LLMClient.chat_stream 默认实现（chat 后整体 yield 一次——mock/第三方兼容降级）；
- mock 确定性分片（句界+定长，拼接与 chat() 逐字节一致）；
- openai 兼容真流式（chunk.delta 增量聚合 + usage 终局回填 + POLICY-10 首字节
  重试边界：首字节前可重试/首字节后绝不重试）。
SSE 侧：delta 是新增帧类型（现有帧契约不动，final 整帧契约不变）；断连清理
复用 AB-18 三线联动语义（流式中断任务同样落终态）。
全链路无网络（deepseek 用桩替身传输层），不触真模型。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace

import httpx
import openai
import pytest

from app.api.main import app
from app.llm.base import (
    ChatRequest,
    LLMClient,
    LLMError,
    LLMResponse,
    TokenStream,
    TokenUsage,
)
from app.llm.deepseek import OpenAICompatibleClient
from app.llm.mock import MockLLM

# ---------------- 桩替身：openai SDK 传输层（无网络） ----------------


class _FakeChunk:
    """chat.completions.create(stream=True) 的 chunk 形态：delta 或 usage-only 终帧。"""

    def __init__(self, delta: str | None = None, usage=None):
        self.choices = (
            [SimpleNamespace(delta=SimpleNamespace(content=delta))]
            if delta is not None
            else []
        )
        self.usage = usage


class _FakeUsage:
    def __init__(self, prompt_tokens: int, completion_tokens: int):
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens


class _FakeStream:
    """异步块流：items 里的 Exception 在迭代到该位置时抛出（模拟中途断流）。"""

    def __init__(self, items: list):
        self._items = list(items)
        self._i = 0

    def __aiter__(self) -> _FakeStream:
        return self

    async def __anext__(self):
        if self._i >= len(self._items):
            raise StopAsyncIteration
        item = self._items[self._i]
        self._i += 1
        if isinstance(item, Exception):
            raise item
        return item

    async def aclose(self) -> None:  # 与真 AsyncStream 同名（错误路径 drain-close 目标）
        pass


def _rate_limit_error() -> openai.RateLimitError:
    return openai.RateLimitError(
        "rate limited",
        response=httpx.Response(429, request=httpx.Request("POST", "http://localhost:9")),
        body=None,
    )


def _bad_request_error() -> openai.BadRequestError:
    return openai.BadRequestError(
        "bad request",
        response=httpx.Response(400, request=httpx.Request("POST", "http://localhost:9")),
        body=None,
    )


def _ds_client() -> OpenAICompatibleClient:
    return OpenAICompatibleClient(
        base_url="http://localhost:9", api_key="k", model="m", provider="test",
    )


def _insight_req() -> ChatRequest:
    payload = {
        "facts": {
            "metric": "销售额",
            "top_rows": [
                {"渠道": "直营店", "销售额": 12345.5},
                {"渠道": "电商", "销售额": 6789.0},
            ],
            "total_rows": 2,
        },
    }
    return ChatRequest(node="insight", system="s", user=json.dumps(payload, ensure_ascii=False))


# ---------------- 1. 契约默认零变化 ----------------


def test_chat_request_stream_defaults_false():
    req = ChatRequest(node="insight", system="s", user="u")
    assert req.stream is False, "stream 必须默认 False——现有一次性返回行为零变化"


async def test_default_chat_stream_yields_once_and_backfills_meta():
    """默认实现（只实现 chat 的客户端）：chat 后整体 yield 一次 + 元数据回填。"""

    class _ChatOnly(LLMClient):
        def __init__(self):
            self.calls = 0

        async def chat(self, req: ChatRequest) -> LLMResponse:
            self.calls += 1
            return LLMResponse(
                content="整体内容",
                usage=TokenUsage(prompt_tokens=7, completion_tokens=3),
                provider="p", model="m",
            )

    c = _ChatOnly()
    req = ChatRequest(node="insight", system="s", user="u")
    ts = c.chat_stream(req)
    chunks = [t async for t in ts]
    assert chunks == ["整体内容"], "默认实现必须整体 yield 一次（非流式客户端兼容降级）"
    assert c.calls == 1
    resp = ts.as_response()
    assert resp.content == "整体内容"
    assert (resp.usage.prompt_tokens, resp.usage.completion_tokens) == (7, 3)
    assert (resp.provider, resp.model) == ("p", "m")


def test_token_stream_is_async_iterator_of_str():
    ts = TokenStream()
    assert isinstance(ts, AsyncIterator), "TokenStream 必须实现 AsyncIterator[str] 契约"


# ---------------- 2. mock 分片：确定性 + 零损失 ----------------


async def test_mock_chat_stream_chunks_deterministic_and_lossless():
    m = MockLLM()
    req = _insight_req()
    chat = await m.chat(req)
    ts1, ts2 = m.chat_stream(req), m.chat_stream(req)
    chunks1 = [t async for t in ts1]
    chunks2 = [t async for t in ts2]
    assert chunks1 == chunks2, "同请求两次分片必须逐块一致（确定性可测试）"
    assert all(c for c in chunks1), "不得产出空分片"
    assert len(chunks1) > 1, "叙述型内容必须被分片（模拟流式）"
    assert "".join(chunks1) == chat.content, "分片拼接必须与 chat() 内容逐字节一致（切片零损失）"
    resp = ts1.as_response()
    assert resp.content == chat.content
    assert resp.usage == chat.usage, "流式与一次性模式的记账口径必须一致"
    assert (resp.provider, resp.model) == ("mock", "mock-rules")


# ---------------- 3. deepseek 真流式：聚合 + usage 回填（桩传输层） ----------------


async def test_deepseek_stream_aggregates_deltas_and_backfills_usage():
    c = _ds_client()
    calls: list[dict] = []

    async def fake_create(**kw):
        calls.append(kw)
        return _FakeStream([
            _FakeChunk(delta="销售额"),
            _FakeChunk(delta="为 "),
            _FakeChunk(delta="123 元。"),
            # DashScope compatible-mode 口径：usage 随最后一个 chunk 回传（choices 空）
            _FakeChunk(usage=_FakeUsage(11, 7)),
        ])

    c._client.chat.completions.create = fake_create
    ts = c.chat_stream(ChatRequest(node="insight", system="s", user="u"))
    chunks = [t async for t in ts]
    assert chunks == ["销售额", "为 ", "123 元。"], "增量必须按到达顺序逐帧产出"
    resp = ts.as_response()
    assert resp.content == "销售额为 123 元。", "chunk.delta 拼接口径"
    assert (resp.usage.prompt_tokens, resp.usage.completion_tokens) == (11, 7), \
        "usage 必须从流末 chunk 回填（真实 token 计量）"
    assert (resp.provider, resp.model) == ("test", "m")
    assert calls and calls[0]["stream"] is True
    assert calls[0]["stream_options"] == {"include_usage": True}, \
        "DashScope 口径：include_usage 请求 usage 随流回传"


async def test_deepseek_stream_usage_fallback_when_stream_carries_none():
    """全程无 usage chunk → 字符数粗估兜底（记账不中断）。

    AB-6a-F2：断言改字面数值防同义反复（曾断言 == _fallback_usage(req, ...) 自身，
    运算符优先级真 bug 永远测不出）——两段各 8 字符 →
    prompt=(8+8)//4+1=5（修复前 len(system)+len(user)//4+1=8+2+1=11）；completion
    "abcde" 5 字符 → 5//4+1=2。
    """
    c = _ds_client()

    async def fake_create(**kw):
        return _FakeStream([_FakeChunk(delta="abc"), _FakeChunk(delta="de")])

    c._client.chat.completions.create = fake_create
    req = ChatRequest(node="insight", system="12345678", user="87654321")
    ts = c.chat_stream(req)
    _ = [t async for t in ts]
    resp = ts.as_response()
    assert (resp.usage.prompt_tokens, resp.usage.completion_tokens) == (5, 2)
    assert resp.usage.total > 0


# ---------------- 4. 重试边界：首字节前可重试 / 首字节后绝不重试（POLICY-10） ----------------


async def test_deepseek_stream_never_retries_after_first_delta():
    c = _ds_client()
    calls = {"n": 0}

    async def fake_create(**kw):
        calls["n"] += 1
        return _FakeStream([_FakeChunk(delta="首帧已外推"), _rate_limit_error()])

    c._client.chat.completions.create = fake_create
    got: list[str] = []
    with pytest.raises(LLMError, match="不重试"):
        async for t in c.chat_stream(ChatRequest(node="insight", system="s", user="u")):
            got.append(t)
    assert got == ["首帧已外推"], "首帧必须先于失败外推给消费方"
    assert calls["n"] == 1, "首字节后绝不可重试（重试会向消费方重复已外推内容）"


async def test_deepseek_stream_retries_before_first_byte(monkeypatch):
    c = _ds_client()
    calls = {"n": 0}
    outcomes = [_rate_limit_error(), _rate_limit_error(),
                _FakeStream([_FakeChunk(delta="重试后成功")])]

    async def fake_create(**kw):
        calls["n"] += 1
        item = outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    c._client.chat.completions.create = fake_create
    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    monkeypatch.setattr("app.llm.deepseek.asyncio.sleep", fake_sleep)
    ts = c.chat_stream(ChatRequest(node="insight", system="s", user="u"))
    chunks = [t async for t in ts]
    assert chunks == ["重试后成功"]
    assert calls["n"] == 3, "首字节前的瞬时故障按 chat 同口径重试"
    assert len(sleeps) == 2, "退避次数 = 尝试数 - 1"


async def test_deepseek_stream_retry_exhausted_raises_llm_error(monkeypatch):
    c = _ds_client()
    calls = {"n": 0}

    async def fake_create(**kw):
        calls["n"] += 1
        raise _rate_limit_error()

    c._client.chat.completions.create = fake_create

    async def fake_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr("app.llm.deepseek.asyncio.sleep", fake_sleep)
    with pytest.raises(LLMError, match="重试 3 次仍失败"):
        async for _ in c.chat_stream(ChatRequest(node="insight", system="s", user="u")):
            pass
    assert calls["n"] == 3


async def test_deepseek_stream_bad_request_fails_fast():
    """4xx 语义错误首字节前也快速失败（与 chat 的不可重试口径对齐）。"""
    c = _ds_client()
    calls = {"n": 0}

    async def fake_create(**kw):
        calls["n"] += 1
        raise _bad_request_error()

    c._client.chat.completions.create = fake_create
    with pytest.raises(LLMError, match="不重试"):
        async for _ in c.chat_stream(ChatRequest(node="insight", system="s", user="u")):
            pass
    assert calls["n"] == 1


# ---------------- 5. SSE delta 帧序列（start → delta* → final） ----------------


@pytest.fixture
async def client(db_path):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _parse_sse(text: str) -> list[dict]:
    frames = []
    for chunk in text.split("\n\n"):
        if chunk.startswith("data: "):
            frames.append(json.loads(chunk[6:]))
    return frames


async def test_sse_stream_delta_frame_sequence(client):
    """stream=true：start → delta*（node=insight）→ … → final；delta 拼接 == final.narrative。

    AB-6a-F3：拼接等价**仅在不触发 QA 修订时成立**——QA 打回后 insight 重跑会
    产出第二段 delta，全量拼接 ≠ final.narrative；修订在途时的口径见下一条
    test_sse_stream_delta_concat_under_qa_revision（按 node_done(insight) 分段后
    最后一段 == final.narrative）。本用例的确定性 mock 路径不触发修订，等价成立。
    """
    async with client.stream(
        "POST", "/api/ask",
        json={"question": "上月各品类销售额", "role": "boss", "stream": True},
    ) as resp:
        text = (await resp.aread()).decode()
    frames = _parse_sse(text)
    types = [f["type"] for f in frames]
    assert types[0] == "start"
    assert "final" in types
    deltas = [f for f in frames if f["type"] == "delta"]
    assert deltas, "stream=true 必须产出 delta 帧"
    assert all(f["node"] == "insight" for f in deltas)
    assert all(f.get("delta") for f in deltas), "delta 帧不得携带空增量"
    # 顺序：delta 全部（不只首帧）严格先于 insight 的 node_done——增量就绪优先
    # 排干，节点完成只在队列为空后出帧（曾同轮双就绪时更新先出、增量迟到）
    insight_done = next(i for i, f in enumerate(frames)
                        if f["type"] == "node_done" and f["node"] == "insight")
    delta_idx = [i for i, f in enumerate(frames) if f["type"] == "delta"]
    assert max(delta_idx) < insight_done, \
        f"delta 必须全部先于 node_done(insight)：deltas={delta_idx}, insight_done={insight_done}"
    # final 整帧契约不变 + delta 拼接与 final.narrative 同文（strip 后）
    final = next(f for f in frames if f["type"] == "final")
    assert final["answer"]["kind"] == "answer"
    concat = "".join(f["delta"] for f in deltas)
    assert concat.strip() == final["answer"]["narrative"]
    # 记账诚实：insight 的流式调用同样回填 usage（不因流式丢账）
    assert final["usage"].get("insight", {}).get("completion_tokens", 0) > 0


async def test_sse_stream_delta_concat_under_qa_revision(client, monkeypatch):
    """AB-6a-F3：stream=true + 强制 QA 修订（SLOPPY 消融）下的 delta 拼接契约。

    QA 打回 → insight 重跑 → 同一请求产出**多段** delta，全量拼接 ≠
    final.narrative（上一条的等价只在不触发修订时成立）。修订在途的口径：
    按 node_done(insight) 分段后**最后一段**拼接 == final.narrative
    （finalizer 取 state 末次 narrative = 最后一次 insight 的流式聚合）。
    """
    from app.llm import mock as mock_mod

    monkeypatch.setattr(mock_mod, "SLOPPY", True)
    # 问题必须走下钻链路（为什么 → 变化率事实）——SLOPPY 只在变化率叙事上失真
    async with client.stream(
        "POST", "/api/ask",
        json={"question": "为什么上月美妆品类毛利率下滑了", "role": "boss", "stream": True},
    ) as resp:
        text = (await resp.aread()).decode()
    frames = _parse_sse(text)
    final = next(f for f in frames if f["type"] == "final")
    assert final["answer"]["kind"] == "answer"
    # 修订确实发生了：insight 至少完成两轮（node_done(insight) ≥ 2）
    insight_dones = [f for f in frames if f["type"] == "node_done" and f["node"] == "insight"]
    assert len(insight_dones) >= 2, "QA 修订必须让 insight 重跑（≥2 次 node_done）"
    assert final["answer"]["qa"]["passed"] is False, "前置：本用例必须处于 QA 打回路径"
    # 按 node_done(insight) 分段：每段 = 两次 node_done(insight) 之间的 delta 串
    segments: list[list[str]] = [[]]
    for f in frames:
        if f["type"] == "delta":
            segments[-1].append(f["delta"])
        elif f["type"] == "node_done" and f["node"] == "insight":
            segments.append([])
    segments = [s for s in segments if s]  # 空段（node_done 后未再流式）丢弃
    assert len(segments) >= 2, "修订在途必须产出多段 delta"
    # 全量拼接 ≠ final.narrative（契约例外实证：拼接等价只在不触发修订时成立）
    assert "".join(d for s in segments for d in s).strip() != final["answer"]["narrative"]
    # 正确口径：最后一段 == final.narrative（strip 后）
    assert "".join(segments[-1]).strip() == final["answer"]["narrative"]


async def test_sse_default_request_produces_no_delta_frames(client):
    """默认请求（不带 stream 字段）帧契约与现状完全一致：零 delta 帧。"""
    async with client.stream(
        "POST", "/api/ask", json={"question": "上月各品类销售额", "role": "boss"}
    ) as resp:
        text = (await resp.aread()).decode()
    frames = _parse_sse(text)
    allowed = {"start", "node_done", "event", "final", "error", "clarify_pending"}
    assert frames, "SSE 应有帧"
    assert {f["type"] for f in frames} <= allowed, "默认请求不得越出既有帧类型集合"
    assert not [f for f in frames if f["type"] == "delta"], "默认请求不得出现 delta 帧"


# ---------------- 6. 断连清理：AB-18 三线联动的流式延伸 ----------------


async def test_sse_stream_disconnect_marks_task_aborted(db_path):
    """stream=true 下客户端断连：任务必须落终态（复用 AB-18 finally 兜底语义）。"""
    from app.api.task_store import get_task_store

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/api/ask", "raw_path": b"/api/ask", "query_string": b"",
        "root_path": "", "headers": [(b"content-type", b"application/json")],
        "client": ("testclient", 123), "server": ("testserver", 80),
    }
    payload = json.dumps({"question": "上月各品类销售额", "role": "boss", "stream": True}).encode()
    messages: list[dict] = []
    start_seen = asyncio.Event()
    request_sent = False

    async def receive():
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await start_seen.wait()          # start 帧送达后模拟客户端断连
        return {"type": "http.disconnect"}

    async def send(msg):
        messages.append(msg)
        if msg["type"] == "http.response.body" and b'"start"' in (msg.get("body") or b""):
            start_seen.set()

    app_task = asyncio.create_task(app(scope, receive, send))
    await asyncio.wait_for(start_seen.wait(), timeout=30)
    start_frame = next(m for m in messages
                       if m["type"] == "http.response.body" and b'"start"' in (m.get("body") or b""))
    task_id = json.loads(start_frame["body"].decode().split("data: ", 1)[1])["task_id"]
    assert get_task_store().get(task_id)["status"] == "running"

    await asyncio.wait_for(app_task, timeout=30)   # 断连 → 取消流式生成器 → 兜底落终态
    final = get_task_store().get(task_id)
    assert final["status"] != "running", f"断连后任务仍滞留 {final['status']}"
    assert final["kind"] == "aborted"
