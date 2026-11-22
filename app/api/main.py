"""FastAPI 应用：SSE 流式问答 + 任务回放 + 指标口径 + 成本看板 + 静态前端。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from ..agents.graph import get_graph
from ..agents.nodes import DELTA_SINK
from ..audit import get_audit_log
from ..cache import get_query_cache
from ..config import get_settings
from ..data.registry import get_spec
from ..data.schema import schema_prompt
from ..export import answer_to_csv, export_filename
from .schemas import AdminConfigRequest, AskRequest, FeedbackRequest
from .task_store import get_task_store


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """关停钩子（ASKBI-2，评审 4.0）：释放 LLM 客户端连接池（曾从不关闭靠 GC 兜底）。"""
    yield
    from ..llm.factory import close_all_llm_clients

    await close_all_llm_clients()


app = FastAPI(title="AskBI 问数引擎", version="0.1.0", lifespan=_lifespan)

app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)


@app.middleware("http")
async def api_key_guard(request: Request, call_next):
    """可选 API Key：留空不启用（演示友好），配置后所有 /api 请求必须携带。

    多租户（PRODUCTION_GAP 2b）：tenant_map 非空时其键同为合法 API key（租户 key
    即租户凭证，映射见 _resolve_tenant）；tenant_map 空（默认）时条件短路，判定
    路径与原实现逐字一致。
    """
    key = get_settings().api_key
    if (
        key
        and request.url.path.startswith("/api")
        and request.url.path != "/api/health"
        and request.headers.get("X-API-Key") != key
        and request.headers.get("X-API-Key") not in get_settings().tenant_map
    ):
        return JSONResponse(status_code=401, content={"detail": "invalid or missing X-API-Key"})
    return await call_next(request)


class RequestMetricsMiddleware:
    """[1B7] 请求计数/延迟观测（app/obs/metrics.py 的 Prometheus 抓取面数据源）。

    **纯 ASGI 中间件（不是 BaseHTTPMiddleware）**：实测（test_rt4_disc_storm
    断连风暴）第二个 BaseHTTPMiddleware 层会扰动 SSE 断连取消传播——4 路并发
    断连时部分生成器收不到取消、任务滞留 running（基线单层无此现象，10/10 vs
    加层后随机失败）。纯 ASGI 的 send/receive 逐字透传，断连取消链路与基线
    完全一致；只多一层观测包装（send 包装读状态码，receive 原样）。

    只记聚合计数（方法/归一路由/状态码/时长），不记路径参数明文（normalize_route
    收敛任务 id 等动态段）。延迟口径 = self.app 返回/抛出全程（SSE 为流式全程，
    含断连取消点）；取消/断连路径（BaseException）按 499 口径留痕后原样上抛。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":   # websocket/lifespan 原样透传（不观测）
            await self.app(scope, receive, send)
            return
        from ..obs.metrics import normalize_route, observe_request

        route = normalize_route(scope.get("path", ""))
        method = scope.get("method", "GET")
        t0 = time.perf_counter()
        status_code = 500

        async def send_wrapper(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message.get("status", 500)
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except BaseException:
            observe_request(method, route, 499, time.perf_counter() - t0)
            raise
        observe_request(method, route, status_code, time.perf_counter() - t0)


# 注册顺序：add_middleware 后加者先执行（在最外层）——纯 ASGI 观测层在最外，
# 逐字透传 receive/send，内层 api_key_guard 的断连取消链路与基线一致
app.add_middleware(RequestMetricsMiddleware)


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


async def _with_deltas(updates: AsyncIterator, sink: asyncio.Queue) -> AsyncIterator[dict]:
    """[1B7] 流式 SSE 专用：把 token 增量（sink 队列）与图节点更新（updates）
    合并为单一迭代流——delta 以 {"__delta__": (node, token)} 伪更新形态插入主循环
    （主循环按键名分派为 delta 帧；默认非流式模式不经此路径，行为逐字节不变）。

    顺序保证：节点在完成前同步推增量（put_nowait 使 get 立即就绪）——增量就绪
    时优先排干（continue 让位），图更新只在队列为空后才出帧，故某节点的全部
    delta 帧严格先于其 node_done 帧（曾同轮双就绪时更新先出、增量迟到，违反
    契约且会误触发前端修订重置）。
    取消传播（AB-18 断连语义的流式延伸）：本迭代器被关闭/取消时，两个挂起任务
    一并 cancel——upd_task 取消链式终止底层 astream（图运行与流式 LLM 调用同步
    中断，任务终态由 gen() 的 finally 兜底）；纯 cancel 不 await（生成器关闭期
    禁止挂起）。
    """
    it = updates.__aiter__()
    upd_task = asyncio.ensure_future(anext(it, None))
    tok_task = asyncio.ensure_future(sink.get())
    try:
        while True:
            done, _pending = await asyncio.wait(
                {upd_task, tok_task}, return_when=asyncio.FIRST_COMPLETED)
            if tok_task in done:
                node, token = tok_task.result()
                yield {"__delta__": (node, token)}
                tok_task = asyncio.ensure_future(sink.get())
                continue   # 先排干增量：图更新让位到队列为空之后
            upd = upd_task.result()   # 图异常在此浮出（与直连 async-for 同语义）
            if upd is None:           # 图迭代耗尽：finally 取消残留 tok_task
                return
            yield upd
            upd_task = asyncio.ensure_future(anext(it, None))
    finally:
        upd_task.cancel()
        tok_task.cancel()


_SUSPEND_GRAPH = None


class _LRUSaver(InMemorySaver):
    """ASK-8 修复（评审 2.0）：进程级 InMemorySaver 只增不减——每检查点含全量结果行，
    长跑内存随请求线性爬升至 OOM。LRU 子类：超容量淘汰最旧 thread 并删除其检查点
    （容量对齐 context.MAX_SESSIONS 量级）。继承而非鸭子包装——langgraph 1.2.17 在
    types.py:122 对 checkpointer 做实例类型强校验。"""

    def __init__(self, max_threads: int = 256):
        super().__init__()
        self._max = max_threads
        self._order: OrderedDict[str, None] = OrderedDict()

    def _touch(self, thread_id: str) -> None:
        if thread_id in self._order:
            self._order.move_to_end(thread_id)
        else:
            self._order[thread_id] = None
            while len(self._order) > self._max:
                oldest, _ = self._order.popitem(last=False)
                self.delete_thread(oldest)  # 继承实现：清 storage/writes 并释放内存

    def put(self, config, checkpoint, metadata, new_versions):
        self._touch(config["configurable"]["thread_id"])
        return super().put(config, checkpoint, metadata, new_versions)

    async def aput(self, config, checkpoint, metadata, new_versions):
        self._touch(config["configurable"]["thread_id"])
        return await super().aput(config, checkpoint, metadata, new_versions)

    def get_tuple(self, config):
        tid = config["configurable"]["thread_id"]
        if tid in self._order:
            self._order.move_to_end(tid)
        return super().get_tuple(config)

    async def aget_tuple(self, config):
        tid = config["configurable"]["thread_id"]
        if tid in self._order:
            self._order.move_to_end(tid)
        return await super().aget_tuple(config)


def _get_suspend_graph():
    """挂起拓扑专用图（带 checkpointer；与默认单例隔离，flag 关时不构建）。"""
    global _SUSPEND_GRAPH
    if _SUSPEND_GRAPH is None:
        from ..agents.graph import build_graph
        _SUSPEND_GRAPH = build_graph(clarify_suspend=True, checkpointer=_LRUSaver(max_threads=256))
    return _SUSPEND_GRAPH


@app.post("/api/ask")
async def ask(body: AskRequest, request: Request):
    """SSE 流式执行：node_done / event / final 三类消息。"""
    from ..config import get_settings
    from ..context import get_session_context, resolve_followup

    question = body.question
    followup_note = ""
    if get_settings().followup_enabled and body.session_id:
        ctx = get_session_context()
        question, followup_note = resolve_followup(
            body.question, ctx.get(body.session_id),
            enabled=get_settings().followup_enabled)
        ctx.set(body.session_id, question)   # 存改写后的完整问题作下轮上下文
    owner = _owner_hash(request)   # AB-HR2：开启时无 token → 401（落任务前拒绝）
    tenant = _resolve_tenant(request)   # 多租户：单租户模式恒 None（任务记录零新增键）

    # E4②：澄清挂起拓扑（CLARIFY_SUSPEND_ENABLED=1 时启用挂起图 + thread 配置）
    suspend_on = get_settings().clarify_suspend_enabled
    # ASK-7 修复（评审 2.0）：resume 前置条件曾零校验——开关关时 resume=true 被静默
    # 丢弃，澄清答案被当全新问题跑图出数；thread 缺失同样静默错跑。请求期显式拒绝。
    # ASKBI-1（评审 4.0）：全部校验 raise 先于 create——曾 create 先行，校验失败的
    # 早退把任务永久滞留 running 绕过内存上限。
    if body.resume:
        if not suspend_on:
            raise HTTPException(status_code=422, detail="澄清挂起未启用，resume 请求无效")
        if not body.thread_id:
            raise HTTPException(status_code=422, detail="resume 请求必须携带 thread_id")
        # AB-HR2：属主校验在取图状态之前——thread 未登记/无绑定均 fail-closed 403
        # （无法证明属主的 thread 一律不放行，宁拒不误放）。
        if get_settings().owner_check_enabled:
            bound = get_task_store().thread_owner(body.thread_id)
            if bound is None:
                raise HTTPException(status_code=403,
                                    detail="thread has no owner binding; cannot verify ownership")
            if not hmac.compare_digest(_owner_hash(request) or "", bound):
                raise HTTPException(status_code=403, detail="not the owner of this thread")
        graph = _get_suspend_graph()
        snap = await graph.aget_state({"configurable": {"thread_id": body.thread_id}})
        if not snap.next:
            raise HTTPException(status_code=409, detail="该 thread 无挂起的澄清可恢复")
    # AB-HR2：挂起 thread 建立（新问题，非 resume）时登记属主（thread_id 可由客户端
    # 自供，与任务 id 不同命名空间——注册表是属主校验的权威源，与 InMemorySaver
    # 同生命周期）。resume 不绑定：否则会先给未知 thread 绑上属主再校验，绕过 fail-closed。
    # ASK-13 修复（评审 3.0）：属主校验从 resume 扩展到非 resume 写路径——
    # bind 的 setdefault 只防"改属主"，不防"用别人的 thread 跑图"（可在受害者
    # 挂起中的 thread 上追加超步顶掉澄清状态）。thread 已绑定且非本人 → 403，
    # 与 resume 侧同款 fail-closed；未绑定/本人绑定 → 放行（后者 setdefault 保持原绑定）。
    # ASKBI-1：403 冲突检查拆到 create 之前（新任务 id 恒未绑定，检查只在客户端
    # 自供 thread_id 时才有意义），绑定落表仍在 create 后——校验失败不留孤儿任务。
    if suspend_on and owner is not None and not body.resume and body.thread_id:
        bound = get_task_store().thread_owner(body.thread_id)
        if bound is not None and not hmac.compare_digest(owner, bound):
            raise HTTPException(status_code=403, detail="not the owner of this thread")
    task = get_task_store().create(question, body.role, owner=owner, tenant=tenant)
    t0 = time.perf_counter()
    if suspend_on and owner is not None and not body.resume:
        get_task_store().bind_thread_owner(body.thread_id or task["id"], owner)
    graph = _get_suspend_graph() if suspend_on else get_graph()
    astream_config = ({"configurable": {"thread_id": body.thread_id or task["id"]}}
                      if suspend_on else None)

    async def gen():
        sent_events = 0
        final_state: dict = {}
        sink_token = None   # [1B7] DELTA_SINK 的 ContextVar 令牌（流式模式注册）
        delta_queue = None
        # ASKBI-7：try 上移覆盖首帧——生成器若在首个 yield 即被关闭（客户端秒断），
        # 也必须走 finally 释放在途标记，否则该 thread 永久不可恢复。
        try:
            yield _sse({"type": "start", "task_id": task["id"]})
            if followup_note:
                yield _sse({"type": "event", "node": "followup", "message": followup_note})
            if body.stream:
                # [1B7] 流式模式：注册增量外推通道（ContextVar 传播进图执行上下文，
                # insight 节点经它把 token 增量实时推给本生成器）
                delta_queue = asyncio.Queue()
                sink_token = DELTA_SINK.set(delta_queue)
            try:
                if suspend_on and body.resume:
                    payload = Command(resume=question)   # 恢复挂起的澄清（question=用户回答）
                else:
                    # ASK-10 修复（评审 2.0）：payload 曾不含 depth——schemas 声明的显式
                    # 覆盖从未接线，评测用 depth=full 实际无效果。
                    payload = {"question": question, "role": body.role, "depth": body.depth,
                               "events": [], "usage": {}}
                    # [1B7] stream 透传：默认 False 时 payload 键零新增（行为零变化）
                    if body.stream:
                        payload["stream"] = True
                raw_aiter = graph.astream(payload, config=astream_config,
                                          stream_mode="updates")
                # [1B7] 流式模式：delta 队列与图更新合并为单一流；默认模式直连
                # astream（执行路径与现状逐字节一致）
                aiter = (_with_deltas(raw_aiter, delta_queue)
                         if delta_queue is not None else raw_aiter)
                async for update in aiter:
                    if "__interrupt__" in update:        # 澄清挂起：通知客户端带 thread_id 回答
                        intr = update["__interrupt__"][0]
                        value = intr.value if isinstance(intr.value, dict) else {}
                        get_task_store().finish(
                            task["id"], {"kind": "clarify_pending", "thread_id": astream_config[
                                "configurable"]["thread_id"], "clarify": value},
                            final_state.get("usage", {}), final_state.get("events", []),
                            (time.perf_counter() - t0) * 1000)
                        yield _sse({"type": "clarify_pending",
                                    "thread_id": astream_config["configurable"]["thread_id"],
                                    **value})
                        return
                    for node, delta in update.items():
                        if node == "__delta__":          # [1B7] 流式增量 → delta 帧（新增类型）
                            dnode, dtok = delta
                            yield _sse({"type": "delta", "node": dnode, "delta": dtok})
                            continue
                        if not isinstance(delta, dict):
                            continue
                        if delta.get("status"):
                            yield _sse({"type": "node_done", "node": node, "status": delta["status"]})
                        events = delta.get("events") or []
                        for ev in events[sent_events:]:
                            # ASK-2 修复（评审 2.0）：曾 `{"type":"event", **ev}`——内层事件恒含
                            # "type"，dict 展开后内层胜出，三类帧契约失效、前端执行日志恒空。
                            # 内层事件类型改走 event_type 子字段，顶层 type 契约保住。
                            yield _sse({"type": "event", "ts": ev.get("ts"),
                                        "node": ev.get("node"),
                                        "event_type": ev.get("type"),
                                        "data": ev.get("data")})
                        sent_events = max(sent_events, len(events))
                        final_state.update(delta)
            except Exception as e:  # noqa: BLE001
                yield _sse({"type": "error", "message": str(e)})
                get_task_store().finish(
                    task["id"], {"kind": "error", "message": str(e)}, final_state.get("usage", {}),
                    final_state.get("events", []), (time.perf_counter() - t0) * 1000,
                )
                return

            answer = final_state.get("answer") or {"kind": "error", "message": "no answer produced"}
            usage = final_state.get("usage", {})
            events = final_state.get("events", [])
            elapsed = (time.perf_counter() - t0) * 1000
            get_task_store().finish(task["id"], answer, usage, events, elapsed)
            yield _sse({
                "type": "final", "task_id": task["id"], "answer": answer,
                "usage": usage, "elapsed_ms": round(elapsed, 1),
            })
        finally:
            # [1B7] 增量通道注销：所有退出路径（正常/出错/clarify_pending 早退/
            # 断连取消）必经此处，通道不跨请求泄漏。
            if sink_token is not None:
                DELTA_SINK.reset(sink_token)
            # ASKBI-7（评审 4.0）：resume 在途标记释放——astream 正常结束/出错/
            # clarify_pending 早退/断连取消均必经此处；释放幂等。
            # AB-6：非 resume 的执行互斥标记同样在此统一释放（suspend_on 下所有
            # astream 都先 acquire）。AB-18①：task_id 属主校验——标记已被 TTL 收回
            # 且新 run 接管时，迟到的 finally 不偷新标记（终态联动释放已先行处理）。
            if suspend_on:
                get_task_store().release_thread_resume(
                    astream_config["configurable"]["thread_id"], task_id=task["id"])
            # ASKBI-1（评审 4.0）：任何退出路径的终态兜底——客户端断连（GeneratorExit）/
            # 请求取消（CancelledError）均 BaseException，except Exception 接不住，
            # 任务曾永久滞留 running 绕过内存上限。已终态（正常/error/clarify_pending）
            # → finish_if_running no-op；断连 → kind=aborted（含 partial usage/events）。
            # finally 内不得 yield（生成器正在关闭，RuntimeError）。
            get_task_store().finish_if_running(
                task["id"], {"kind": "aborted", "message": "客户端断连或请求早退"},
                final_state.get("usage", {}), final_state.get("events", []),
                (time.perf_counter() - t0) * 1000,
            )

    # ASKBI-7（评审 4.0）：resume 曾是无保护 check-then-act——aget_state 确认 snap.next
    # 到 astream(Command(resume)) 之间无 per-thread 在途标记，两个并发 resume 都能通过
    # 检查并各自恢复同一挂起 thread（同一次澄清跑两遍图/双倍记账/竞写 checkpointer）。
    # setdefault 式占用：已在途 → 409。占用放响应返回前的最后一步——从 aget_state
    # 返回到这里全部同步无 await（单事件循环内不存在插队窗口），create() 等先行步骤
    # 抛错时也不会留下无 gen 兜底释放的孤儿标记。
    # AB-6（评审 5.0）：互斥泛化到非 resume——suspend_on 开启时任何 astream 启动都先
    # acquire（同一开关前提，新参数默认行为零变化），同 thread 第二个并发 run（含同
    # 属主自撞——互斥保护的是图/checkpointer 一致性，不是属主边界）一律 409。
    # task_id 同步绑定：终态联动释放 + TTL 收回定位滞留任务（AB-18①②）。
    exec_thread_id = (body.thread_id or task["id"]) if suspend_on else None
    if (suspend_on
            and not get_task_store().acquire_thread_resume(exec_thread_id, task_id=task["id"])):
        # RT2-1（红队 round 2，[1B4-AB]）：409 拒绝路径必须先给本次 create 的任务落
        # 终态再拒绝——create 先于 acquire（保持 ASKBI-7 的无 await 占用窗口），拒绝时
        # 若无兜底，任务永久滞留 running 且永不被 _evict_if_over 淘汰（running 不可
        # 淘汰）→ 任务列表/内存索引泄漏。
        get_task_store().finish_if_running(
            task["id"], {"kind": "aborted", "message": "resume 并发冲突被拒绝（409）"},
            {}, [], (time.perf_counter() - t0) * 1000,
        )
        raise HTTPException(status_code=409,
                            detail=("该 thread 的澄清已在恢复中，请勿重复提交" if body.resume
                                    else "该 thread 已有在途执行，请勿重复提交"))
    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/tasks")
async def list_tasks(request: Request):
    """任务列表。AB-HR2：owner_check_enabled 开启时按属主过滤（只回本人任务）。"""
    store = get_task_store()
    if not get_settings().owner_check_enabled:
        return store.list()
    owner = _owner_hash(request)   # 401 when token missing
    mine = [t for t in store.list(limit=200) if t.get("owner") == owner]
    return mine[:50]


@app.get("/api/export")
async def export_csv(request: Request, task_id: str = Query(min_length=1, max_length=200)):
    """把一次问答的答案表导出 CSV（BOM+元信息+SQL 口径+数据表，Excel 直开）。"""
    t = get_task_store().get(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="task not found")
    _require_owner(request, t)   # AB-HR2：非属主 403（在暴露答案存在性之前）
    if not t.get("answer"):
        raise HTTPException(status_code=409, detail="task has no answer yet")
    csv_text = answer_to_csv(t["answer"], question=t.get("question") or "", role=t.get("role") or "")
    # 中文文件名走 RFC 5987 filename*（percent-encode 后才可入 latin-1 header），ASCII fallback 兜底
    fname = quote(export_filename(t.get("question") or ""))
    return Response(
        content=csv_text.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=\"askbi_export.csv\"; filename*=UTF-8''{fname}"},
    )


@app.get("/api/tasks/{task_id}")
async def task_detail(task_id: str, request: Request):
    t = get_task_store().get(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="task not found")
    _require_owner(request, t)   # AB-HR2：明细含全量 events/答案，非属主 403
    return t


@app.post("/api/feedback")
async def feedback(body: FeedbackRequest, request: Request):
    """thumbs 反馈：👍/👎 附着到任务，随任务落盘（指标看板 /api/metrics 可见汇总）。"""
    existing = get_task_store().get(body.task_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="task not found")
    _require_owner(request, existing)   # AB-HR2：先校验属主再落反馈
    t = get_task_store().set_feedback(body.task_id, body.value, body.comment)
    if t is None:
        raise HTTPException(status_code=404, detail="task not found")
    return {"task_id": body.task_id, "feedback": t["feedback"]}


# ---------------- 管理面（审计日志见 app/audit.py：谁在何时通过什么改了什么） ----------------

def _owner_hash(request: Request) -> str | None:
    """属主标识（AB-HR2）：owner_check_enabled 时从 X-Owner-Token 派生 SHA-256。

    明文 token 不落盘（tasks.jsonl 可回放可导出，存哈希与 agentgate virtual key
    的 SHA-256 指纹同哲学）；开关关时恒返回 None——存量行为逐字零变化。
    开启且未出示 token → 401（未认证），与 403（非属主）语义分离。
    """
    if not get_settings().owner_check_enabled:
        return None
    token = request.headers.get("X-Owner-Token", "")
    if not token:
        raise HTTPException(status_code=401,
                            detail="owner check enabled: X-Owner-Token required")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _resolve_tenant(request: Request) -> str | None:
    """租户解析（PRODUCTION_GAP 2b 第二块拼图）：认证态（X-API-Key）→ tenant_id。

    tenant_map 空（默认）= 单租户模式恒返回 None——任务/审计/metrics 全路径
    零新增键，存量行为逐字零变化。非空 = 精确匹配映射租户；未出示/未匹配
    → 缺省租户 "default"（未归属流量不丢失，进缺省租户桶可观测）。
    与 _owner_hash 正交：tenant 管用量归属（X-API-Key），owner 管结果分发
    （X-Owner-Token），同租户内属主隔离照常生效（两层叠加不互扰）。
    """
    tmap = get_settings().tenant_map
    if not tmap:
        return None
    return tmap.get(request.headers.get("X-API-Key", ""), "default")


def _require_owner(request: Request, task: dict) -> None:
    """thread 属主校验（AB-HR2，fail-closed）：开关关=不校验（零变化）；
    开=任务无绑定（开关开启前创建）、记录哈希与出示哈希不匹配 → 一律 403。"""
    if not get_settings().owner_check_enabled:
        return
    task_owner = task.get("owner")
    if task_owner is None:
        raise HTTPException(status_code=403,
                            detail="task has no owner binding (created before owner check enabled)")
    owner = _owner_hash(request) or ""
    if not hmac.compare_digest(owner, task_owner):
        raise HTTPException(status_code=403, detail="not the owner of this thread")


def _require_admin(request: Request) -> None:
    """管理面门禁：admin_token 配置后要求 X-Admin-Token（常量时间比较）；
    留空=开放但全审计（演示友好，与 api_key 中间件同哲学）。"""
    token = get_settings().admin_token
    if token and not hmac.compare_digest(request.headers.get("X-Admin-Token", ""), token):
        raise HTTPException(status_code=401, detail="invalid or missing X-Admin-Token")


def _audit_fn(request: Request, action: str, target_type: str, target_id: str):
    """生成审计回调（agentgate _audit(db, ...) 的同窗体形态）：由各变更方法在其锁窗口内调用。

    多租户（PRODUCTION_GAP 2b）：租户模式（tenant_map 非空）下 detail 附带请求方
    租户（谁代表哪个租户做的管理操作）；单租户模式恒 None → detail 零新增键，
    审计行逐字零变化（test_audit 的 detail 全等断言是回归裁判）。
    """
    tenant = _resolve_tenant(request)

    def _record(detail: dict) -> None:
        get_audit_log().record("admin", action, target_type, target_id,
                               {**detail, "tenant": tenant} if tenant else detail)
    return _record


@app.post("/api/admin/tasks/clear")
async def admin_tasks_clear(request: Request):
    """清除全部任务：JSONL 归档改名（可追溯）+ 内存索引清空，审计同窗口落盘。

    审计写失败（如磁盘满）→ 变更已回滚，向客户端显式 500。
    """
    _require_admin(request)
    try:
        info = get_task_store().clear(audit=_audit_fn(request, "task.clear", "task_store", "*"))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"audit write failed; task clear rolled back ({e})")
    return info


@app.post("/api/admin/cache/clear")
async def admin_cache_clear(request: Request):
    """清空查询缓存（跨数据集全部条目），审计记录清空规模与清空前命中率。"""
    _require_admin(request)
    stats_before = get_query_cache().stats()
    try:
        info = get_query_cache().clear(audit=_audit_fn(request, "cache.clear", "query_cache", "*"))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"audit write failed; cache clear rolled back ({e})")
    return {**info, "enabled": stats_before["enabled"], "hit_rate_before": stats_before["hit_rate"]}


@app.post("/api/admin/config")
async def admin_config(body: AdminConfigRequest, request: Request):
    """运行期配置变更（仅三个演示开关）：from→to 全程入审计；审计写失败回滚变更。"""
    _require_admin(request)
    provided = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    if not provided:
        raise HTTPException(status_code=422, detail="no config fields provided")
    s = get_settings()
    changes = {k: {"from": getattr(s, k), "to": v} for k, v in provided.items()}
    for k, v in provided.items():
        setattr(s, k, v)
    tenant = _resolve_tenant(request)
    detail = {"changes": changes}
    if tenant:
        detail["tenant"] = tenant   # 租户模式：管理操作归属租户入审计（单租户零新增键）
    try:
        get_audit_log().record("admin", "config.update", "settings", "*", detail)
    except Exception:  # noqa: BLE001  审计失败 → 写回原值（同事务语义，见 app/audit.py）
        for k, old in changes.items():
            setattr(s, k, old["from"])
        raise HTTPException(status_code=500, detail="audit write failed; config change rolled back")
    return {"applied": provided, "changes": changes}


@app.get("/api/admin/audit")
async def admin_audit_list(request: Request, limit: int = Query(default=100, ge=1, le=1000)):
    """审计日志只读查询（最新在前）。

    AB-6b-F2（评审 6.0）：跨编号备份 + 活动文件的逐行扫描是同步 CPU 段，曾在
    事件循环内直接执行（大日志冻结循环，期间所有请求/SSE 被推迟）——移入工作
    线程执行；_lock 锁窗口整体随线程走（Windows 上读句柄与轮转改名互斥的语义
    不变，见 app/audit.py::list）。
    """
    _require_admin(request)
    return await asyncio.to_thread(get_audit_log().list, limit)


@app.get("/api/schema")
async def schema():
    spec = get_spec(get_settings().dataset)
    return {
        "schema": schema_prompt(spec),
        "dimensions": {k: spec.dimension_values.get(k) for k in spec.dimensions},
        "metrics": {mid: {"name": m.name, "unit": m.unit, "caliber": m.caliber} for mid, m in spec.metrics.items()},
        "roles": {"boss": "全区域", "south": "仅华南", "north": "华北+东北"},
    }


@app.get("/api/metrics")
async def metrics(tenant: str | None = Query(default=None, min_length=1, max_length=100)):
    """成本看板：token 记账聚合（预算路由的效果在这里可观测）。

    多租户（PRODUCTION_GAP 2b）：?tenant=X 只聚合该租户任务（带 tenant 回显）；
    缺省=全局聚合（形态与单租户时代逐字一致，存在租户数据时追加 by_tenant 分解）。
    面板豁免不变：/api/metrics 属管理面口径端点，不做属主校验（与 /api/admin/*
    同哲学，admin_token 门禁可选）。
    """
    return get_task_store().usage_stats(tenant=tenant)


@app.get("/api/health")
async def health():
    s = get_settings()
    db = get_spec(s.dataset).db_abs_path
    db_ok = db.exists()
    return {"status": "ok", "db": str(db), "db_exists": db_ok, "llm": s.llm_provider}


@app.get("/metrics")
async def prometheus_metrics():
    """[1B7] Prometheus 文本格式抓取面（无鉴权只读，口径区分见 app/obs/metrics.py 模块头）。

    与 /api/metrics（鉴权面 token 记账）互不覆盖：本端点零任务明文零成本口径，
    只暴露请求计数/延迟直方图/运行时健康计数——抓取器（Prometheus/Grafana）
    直连面；放 /metrics 而非 /api/metrics/prometheus 是为豁免 /api key 中间件
    （无鉴权只读，与 /api/health 同级的暴露面）。
    """
    from ..obs.metrics import CONTENT_TYPE, render_metrics

    return Response(content=render_metrics(), media_type=CONTENT_TYPE)


# 静态前端（放最后，避免吞掉 /api 路由）——/metrics 路由必须在本挂载之前注册
_web_dir = Path(__file__).resolve().parent.parent.parent / "web"
if _web_dir.exists():
    app.mount("/", StaticFiles(directory=str(_web_dir), html=True), name="web")
