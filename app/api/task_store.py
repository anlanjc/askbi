"""任务存储：内存索引 + JSONL 追加日志（可回放、可重启恢复）。

为什么不用数据库：单机演示场景下，追加式 JSONL 已经提供持久化与回放，
同时避免演示环境多一个依赖 —— DESIGN.md「选型判断」有此权衡。
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from ..config import get_settings
from ..jsonl_rotation import needs_newline_heal, rotate_if_needed, rotated_paths

# ASK-9：内存索引上限——淘汰仅影响常驻查询窗口，轮转窗口（K=5×10MB）内留盘
# 可回放，超出窗口按设计淘汰（AB-6b-F4 措辞校准：JSONL 不是"全量留盘"）
_MAX_IN_MEMORY = 200

# [1B7] JSONL 大小轮转（评审 5.0 AB-3/AB-5 观察项）：超 N 字节换新保留 K 份。
# 缺省 10 MB / 5 份——tasks.jsonl 曾实测 6.6 MB 无界单文件增长；轮转后重启
# 加载跨编号备份流式逐行读（旧→新，last-wins 去重），内存尖峰与文件体积同步
# 受控。构造参数显式覆盖（测试用极小值），None=取缺省。
_ROTATE_MAX_BYTES_DEFAULT = 10 * 1024 * 1024
_ROTATE_KEEP_DEFAULT = 5

# AB-18②：resume 在途标记 TTL——超过此占用时长视为"生成器未启动窗口"的死标记
# （starlette 首帧 send 前不保证首迭代生成器、从不 aclose StreamingResponse——
# gen 未创建即取消时 finally 不跑，标记永久泄漏），下次 acquire 时收回。
# 默认上界 = max(sql_timeout) + LLM 预算：一次合法 astream 的最长在途时长
# （SQL 超时上界 + 单次 LLM 请求上界 120s（app/llm/deepseek.py）+ 连接余量 10s）；
# 构造参数 resume_ttl_seconds 显式覆盖优先（config 不新增字段的折中：TTL 语义
# 属 TaskStore 内部纪律，非部署面配置）。误收回的最坏后果 = 同 thread 可再占
# （退回 ASKBI-7 修复前的并发窗口，有属主校验与任务终态兜底），故上界取宽不取窄。
_LLM_REQUEST_BUDGET_SECONDS = 130.0


def _default_resume_ttl_seconds() -> float:
    s = get_settings()
    return max(float(s.sql_timeout_seconds), 0.0) + _LLM_REQUEST_BUDGET_SECONDS


class TaskStore:
    def __init__(self, path: Path | None = None, resume_ttl_seconds: float | None = None,
                 rotate_max_bytes: int | None = None, rotate_keep: int | None = None):
        self.path = path or (get_settings().db_abs_path.parent / "tasks.jsonl")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.rotate_max_bytes = (
            _ROTATE_MAX_BYTES_DEFAULT if rotate_max_bytes is None else rotate_max_bytes
        )
        self.rotate_keep = _ROTATE_KEEP_DEFAULT if rotate_keep is None else rotate_keep
        self._tasks: dict[str, dict] = {}
        self._lock = threading.Lock()   # 守护管理面复合变更窗口（见 clear）
        # [1B7] 追加/轮转写锁：JSONL 落盘与轮转改名的串行化窗口（与 _lock 分离——
        # _lock 守内存索引，_write_lock 守文件；追加路径只取 _write_lock，不反向
        # 嵌套，无死锁面）。
        self._write_lock = threading.Lock()
        # AB-HR2：thread_id → 属主哈希注册表（仅属主隔离开启且有挂起拓扑时写入）。
        # 与 InMemorySaver checkpointer 同生命周期：挂起的 thread 本就不跨重启，
        # 内存态注册表不引入新的持久化面。FIFO 上限防长跑无界增长（ASK-9 同思路）。
        self._thread_owners: dict[str, str | None] = {}
        # ASKBI-7（评审 4.0）：resume 在途标记——thread_id → (占用起点 monotonic, 绑定任务 id)。
        # 占用窗口 = 校验挂起通过 → astream 结束（gen finally 或终态联动释放，见下）。
        # AB-18②（评审 5.0）：SSE 生成器存在"未启动窗口"——starlette 首帧 send 前不保证
        # 首迭代生成器、从不 aclose StreamingResponse，gen 未创建即取消时 finally 不跑，
        # 标记曾永久泄漏（resume 恒 409）、绑定任务永驻 running 绕过 _evict_if_over。
        # 条目带单调时间戳：acquire 对超龄占用（> resume_ttl_seconds）收回 + 留痕计数，
        # 并联动把滞留任务落 aborted 终态。纯内存态：与挂起拓扑 checkpointer 同生命周期。
        self._resuming_threads: dict[str, tuple[float, str | None]] = {}
        self._resume_ttl_seconds = (
            _default_resume_ttl_seconds() if resume_ttl_seconds is None else resume_ttl_seconds
        )
        self._resume_ttl_reclaims = 0   # AB-18②：TTL 收回留痕计数（评审可观测）
        self._load()

    # ---- AB-HR2 thread 属主注册表 ----

    _MAX_THREAD_OWNERS = 4096

    def bind_thread_owner(self, thread_id: str, owner: str | None) -> None:
        """挂起 thread 建立时登记属主。setdefault 语义：已有绑定不覆盖——
        防止攻击者以同 thread_id 重新提问改写属主（绑定劫持）。"""
        if not thread_id:
            return
        with self._lock:
            if len(self._thread_owners) >= self._MAX_THREAD_OWNERS and thread_id not in self._thread_owners:
                self._thread_owners.pop(next(iter(self._thread_owners)), None)
            self._thread_owners.setdefault(thread_id, owner)

    def thread_owner(self, thread_id: str) -> str | None:
        """未登记的 thread 返回 None（fail-closed：无法证明属主）。"""
        with self._lock:
            return self._thread_owners.get(thread_id)

    # ---- ASKBI-7（评审 4.0）resume 在途标记（AB-18：TTL 收回 + 终态联动释放） ----

    @property
    def resume_ttl_reclaims(self) -> int:
        """AB-18② 留痕：超龄占用被 TTL 收回的次数（评审/运维可观测）。"""
        return self._resume_ttl_reclaims

    def acquire_thread_resume(self, thread_id: str, task_id: str | None = None) -> bool:
        """per-thread 在途占用（setdefault 语义）：第一个 caller 占用成功返回 True；
        同 thread 其余并发 caller 得 False（API 层据此 409 拒绝第二个并发 run——
        曾两个 resume 都能通过 snap.next 检查并各自恢复同一挂起 thread）。

        task_id 绑定本占用：①终态联动释放（finish/finish_if_running 按绑定反查）；
        ②TTL 收回时联动把滞留 running 的绑定任务落 aborted 终态。
        AB-18②：条目带单调时间戳——占用超过 resume_ttl_seconds 视为"生成器未启动
        窗口"的死标记（gen 未创建即取消时 finally 不跑），本次 acquire 收回 + 留痕，
        新鲜占用不受影响（不误伤在途 run）。
        """
        now = time.monotonic()
        stale_task: str | None = None
        with self._lock:
            entry = self._resuming_threads.get(thread_id)
            if entry is not None and now - entry[0] < self._resume_ttl_seconds:
                return False
            if entry is not None:
                stale_task = entry[1]
                self._resume_ttl_reclaims += 1
            self._resuming_threads[thread_id] = (now, task_id)
            if task_id is not None and task_id in self._tasks:
                self._tasks[task_id]["resume_thread"] = thread_id
        if stale_task is not None:
            # 超龄占用联动终态：任务曾永驻 running 绕过内存上限（running 不可淘汰）。
            # 在锁外调 finish_if_running（同锁非重入）；迟到的真实终态与本兜底幂等。
            self.finish_if_running(
                stale_task,
                {"kind": "aborted", "message": "resume 标记超龄未释放，被 TTL 收回（SSE 生成器未启动窗口）"},
                {}, [], 0.0,
            )
        return True

    def release_thread_resume(self, thread_id: str, task_id: str | None = None) -> None:
        """释放 resume 在途占用（SSE 生成器 finally 必经 + 终态联动释放共用）。幂等。

        task_id 提供时做属主校验：仅当在途条目仍绑定本任务（或条目无绑定）才释放——
        TTL 收回 + 新 run 接管后，旧 run 迟到的 finally 不得偷走新 run 的标记（否则
        互斥被静默拆除，第二个并发 run 得以放行）。
        """
        with self._lock:
            entry = self._resuming_threads.get(thread_id)
            if entry is None:
                return
            if task_id is not None and entry[1] is not None and entry[1] != task_id:
                return   # 标记已归属新 run：本次为旧 run 的迟到释放，不偷
            del self._resuming_threads[thread_id]

    def _load(self) -> None:
        """[1B7] 流式逐行读（评审 5.0 AB-3：全量 read_text 内存尖峰收口）。

        轮转后历史跨编号备份（.K 最旧 … .1 次新 + 活动文件最新）——按旧→新序
        逐行回放，同 id 后写覆盖先写（与单文件时代 last-wins 语义逐字一致）。
        撕裂行/损坏行跳过（追加日志的有意容错，不因轮转改变）。
        """
        files = [*rotated_paths(self.path, self.rotate_keep), self.path]
        for file in files:
            if not file.exists():
                continue
            with file.open(encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        t = json.loads(line)
                        # ASKBI-1（评审 4.0）：JSONL 里滞留的 running 条目在载入时即标终态——
                        # 重启后不可能还有在跑的 SSE（进程都死了），历史僵尸必须可被淘汰，
                        # 否则把 ASK-9 的 200 上限永久顶满（载入不淘汰曾使其不可回收）。
                        # 内存态标记；JSONL 追加日志保持原样可回放。
                        if t.get("status") == "running":
                            t.update(status="done", kind="aborted",
                                     answer={"kind": "aborted", "message": "服务重启，任务中断"})
                        self._tasks[t["id"]] = t
                    except Exception:  # noqa: BLE001, S112  # 损坏行跳过（追加日志的有意容错）
                        continue
        self._evict_if_over()   # ASKBI-1：载入同样受 200 上限约束（淘汰此前只在 create 触发）

    def create(self, question: str, role: str, owner: str | None = None,
               tenant: str | None = None) -> dict:
        t = {
            "id": uuid.uuid4().hex[:12],
            "question": question,
            "role": role,
            "status": "running",
            "kind": None,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "elapsed_ms": None,
            "answer": None,
            "usage": {},
            "events": [],
        }
        if owner:
            # AB-HR2：属主绑定只在开关开启时存在（owner=SHA-256 哈希）——
            # 开关关时任务记录逐字节零变化（owner 键不出现）。
            t["owner"] = owner
        if tenant:
            # 多租户（PRODUCTION_GAP 2b 第二块拼图）：tenant 键只在租户模式
            # （tenant_map 非空，API 层解析出非 None 租户）下出现——单租户模式
            # 任务记录逐字节零变化（tenant 键不出现）。与 owner 正交：owner 管
            # 结果分发校验，tenant 管用量归属，同租户内属主隔离照常生效。
            t["tenant"] = tenant
        with self._lock:
            # ASK-3 修复（评审 2.0）：create/finish/set_feedback 曾不取锁，与 clear 的
            # 复合变更窗口竞态——finish 下标直接 KeyError 冲出 SSE 生成器，客户端
            # 只收 start 无终帧无限等待。
            self._tasks[t["id"]] = t
            self._evict_if_over()
        self._append(t)
        return t

    def _evict_if_over(self) -> None:
        """ASK-9 修复（评审 2.0）：内存索引曾只增不减——每任务带全量 events+答案表，
        长跑 RSS 随请求数线性上涨。上限淘汰仅影响常驻查询窗口，轮转窗口（K=5×10MB）
        内留盘可回放，超出窗口按设计淘汰（AB-6b-F4 措辞校准）。"""
        limit = _MAX_IN_MEMORY
        if len(self._tasks) <= limit:
            return
        finished = [t for t in self._tasks.values() if t.get("status") != "running"]
        finished.sort(key=lambda t: t.get("created_at", ""))
        for t in finished[: len(self._tasks) - limit]:
            self._tasks.pop(t["id"], None)

    def finish(self, task_id: str, answer: dict, usage: dict, events: list, elapsed_ms: float) -> None:
        with self._lock:
            t = self._tasks.get(task_id)
            if t is None:
                # ASK-3 修复：任务已被管理面归档 → 幂等视为完成，不抛 KeyError
                return
            t.update(
                status="done",
                kind=(answer or {}).get("kind"),
                answer=answer,
                usage=usage,
                events=events,
                elapsed_ms=round(elapsed_ms, 1),
            )
            resume_thread = t.pop("resume_thread", None)   # AB-18①：绑定随终态拆走
        if resume_thread:
            # AB-18①（评审 5.0）：任一终态路径联动释放在途标记——gen finally 不再是
            # 唯一释放点（"finish 后 finally 前抛错"之类的残余窗口不再泄漏标记）。
            # 属主校验：标记已被 TTL 收回 + 新 run 接管时，此处迟到释放不偷新标记。
            self.release_thread_resume(resume_thread, task_id=task_id)
        self._append(t)

    def finish_if_running(
        self, task_id: str, answer: dict, usage: dict, events: list, elapsed_ms: float
    ) -> bool:
        """终态兜底（ASKBI-1，评审 4.0）：任务仍 running 才落终态并落盘。

        与 finish 的差别：已终态（正常/error/clarify_pending）→ no-op 返回 False。
        供 SSE 生成器的 finally 兜底使用——客户端断连（GeneratorExit）/请求取消
        （CancelledError，均 BaseException，except Exception 接不住）走这里落
        kind=aborted，任务不再永久滞留 running 绕过内存上限。
        AB-18①（评审 5.0）：落终态时联动释放在途标记（同 finish）——任务已死，
        标记必不活过它的任务（gen 未启动窗口之外的第二道防线）。
        """
        with self._lock:
            t = self._tasks.get(task_id)
            if t is None or t.get("status") != "running":
                return False
            t.update(
                status="done",
                kind=(answer or {}).get("kind"),
                answer=answer,
                usage=usage,
                events=events,
                elapsed_ms=round(elapsed_ms, 1),
            )
            resume_thread = t.pop("resume_thread", None)
        if resume_thread:
            self.release_thread_resume(resume_thread, task_id=task_id)
        self._append(t)
        return True

    def set_feedback(self, task_id: str, value: str, comment: str = "") -> dict | None:
        """thumbs 反馈：附着到任务并随任务一起追加落盘（重启可回放）。"""
        with self._lock:
            t = self._tasks.get(task_id)
            if t is None:
                return None
            t["feedback"] = {"value": value, "comment": comment,
                             "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        self._append(t)
        return t

    def _append(self, t: dict) -> None:
        """[1B7] 追加落盘 + 大小轮转（写锁串行化：追加与轮转改名零交叉）。

        超限先轮转（.1…K 份编号备份）；现存文件末行缺换行（崩溃撕裂残留）时
        先补 \n 再写——新记录不得与撕裂半行拼行（拼行会随撕裂行被容错吞掉）。
        轮转阈值按 UTF-8 字节口径（AB-6b-F3：中文行 1 字 = 3 字节，与 stat
        字节口径一致，不得传字符数）。
        """
        line = json.dumps(t, ensure_ascii=False, default=str) + "\n"
        with self._write_lock:
            size = rotate_if_needed(
                self.path, self.rotate_max_bytes, len(line.encode("utf-8")), self.rotate_keep)
            prefix = "\n" if needs_newline_heal(self.path, size) else ""
            with self.path.open("a", encoding="utf-8") as f:
                f.write(prefix + line)

    def clear(self, audit: Callable[[dict], None] | None = None) -> dict:
        """管理面任务清除：JSONL 归档改名 + 内存索引清空。

        审计与变更在同一把锁窗口内先后落盘（"同事务"的 JSONL 翻译，语义见 app/audit.py
        模块头）：审计回调写失败 → 立即回滚（归档文件改名回去 + 内存索引恢复）并向上抛，
        不存在"改了但没记"或"记了但没改"的窗口。
        [1B7] 归档改名挪进写锁窗口：与追加/大小轮转共用 _write_lock，管理面归档
        不再与并发追加在同一文件上赛跑（改名原子性此前靠行级小写入的运气）。
        AB-6b-F1（评审 6.0）：编号备份 .1..K 一并在同一写锁窗口改名归档
        （bak-<stamp>-<n> 序列）——此前只归档活动文件，.1..K 留盘，重启 _load
        按"旧→新"回放复活已清除任务（探针实证 12 建 5 复活）。
        """
        with self._lock, self._write_lock:
            snapshot = dict(self._tasks)
            removed = len(snapshot)
            archived_to = self._rotate_file()
            self._tasks.clear()
            info = {"removed": removed, "archived_to": archived_to}
            if audit is not None:
                try:
                    audit(info)
                except Exception:
                    self._restore_file(archived_to)
                    self._tasks.update(snapshot)
                    raise
            return info

    def _rotate_file(self) -> str:
        """tasks.jsonl → tasks.jsonl.bak-<时间戳>-<随机>，编号备份 .1..K →
        .bak-<stamp>-<n>（AB-6b-F1：一并归档，回放面随 clear 一起撤；归档可追溯，
        改名是原子操作）。

        返回值保持为活动文件归档名（audit detail 契约逐字零变化）；编号备份
        归档名由同一 stamp 派生（<活动归档名>-<n>），_restore_file 据此成对恢复。
        """
        stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{uuid.uuid4().hex[:6]}"
        archived_to = ""
        if self.path.exists():
            dest = self.path.with_name(f"{self.path.name}.bak-{stamp}")
            self.path.rename(dest)
            archived_to = dest.name
        for i in range(self.rotate_keep, 0, -1):
            src = self.path.with_name(f"{self.path.name}.{i}")
            if src.exists():
                src.rename(self.path.with_name(f"{self.path.name}.bak-{stamp}-{i}"))
        return archived_to

    def _restore_file(self, archived_to: str) -> None:
        """审计失败回滚：活动文件与编号备份按同一 stamp 成对恢复原位（不留半状态）。"""
        if archived_to:
            dest = self.path.with_name(archived_to)
            if dest.exists():
                dest.rename(self.path)
            stamp = archived_to[len(f"{self.path.name}.bak-"):]
            for i in range(1, self.rotate_keep + 1):
                src = self.path.with_name(f"{self.path.name}.bak-{stamp}-{i}")
                if src.exists():
                    src.rename(self.path.with_name(f"{self.path.name}.{i}"))

    def list(self, limit: int = 50) -> list[dict]:
        items = sorted(self._tasks.values(), key=lambda x: x["created_at"], reverse=True)
        return [{k: v for k, v in t.items() if k not in ("answer", "events", "usage")} for t in items[:limit]]

    def get(self, task_id: str) -> dict | None:
        return self._tasks.get(task_id)

    def terminal_kind_counts(self) -> dict[str, int]:
        """[1B7] 任务终态分布（/metrics 运行时计数的数据源，只读不双写）。

        口径 = 常驻内存窗口（ASK-9 的 200 上限内）按 answer.kind 计数；running
        不入终态分布（用 running_count 单列）。clarify_pending 是挂起态而非终态，
        同样单列——终态 kind 词表：answer / clarify / refusal / error / aborted。
        Prometheus 面渲染成 askbi_task_terminal{kind=...} 系列（见 app/obs/metrics.py）。
        """
        counts: dict[str, int] = {}
        running = 0
        with self._lock:
            for t in self._tasks.values():
                kind = t.get("kind")
                if t.get("status") == "running" or kind is None:
                    running += 1
                    continue
                counts[kind] = counts.get(kind, 0) + 1
        counts["running"] = running
        return counts

    def usage_stats(self, tenant: str | None = None) -> dict:
        """token 记账聚合（/api/metrics 的数据源）。

        tenant=None（缺省）=全局聚合：聚合范围与响应形态同单租户时代逐字一致，
        仅当库内存在带租户的任务时追加 by_tenant 分解（单租户模式零任务带
        tenant 键 → 该键永不出现，响应零变化）。tenant=X=只聚合 tenant==X 的
        任务（响应带 tenant 回显；未知租户=零任务聚合，不 404——幂等过滤语义）。
        未归属任务（无 tenant 键）只进全局聚合，不进任何租户桶——诚实口径。
        """
        scope = list(self._tasks.values())
        if tenant is not None:
            scope = [t for t in scope if t.get("tenant") == tenant]
        total_prompt = total_completion = 0
        by_node: dict[str, dict] = {}
        feedback: dict[str, int] = {"up": 0, "down": 0}
        by_tenant: dict[str, dict] = {}
        for t in scope:
            fb = (t.get("feedback") or {}).get("value")
            if fb in feedback:
                feedback[fb] += 1
            task_prompt = task_completion = 0
            for node, u in (t.get("usage") or {}).items():
                p, c = u.get("prompt_tokens", 0), u.get("completion_tokens", 0)
                total_prompt += p
                total_completion += c
                task_prompt += p
                task_completion += c
                cur = by_node.setdefault(node, {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0})
                cur["prompt_tokens"] += p
                cur["completion_tokens"] += c
                cur["calls"] += 1
            tn = t.get("tenant")
            if tenant is None and tn is not None:
                # 全局聚合附带租户分解（仅租户归属的任务；admin 面板 tenant 列的数据源）
                agg = by_tenant.setdefault(
                    tn, {"tasks": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
                agg["tasks"] += 1
                agg["prompt_tokens"] += task_prompt
                agg["completion_tokens"] += task_completion
                agg["total_tokens"] += task_prompt + task_completion
        stats = {
            "tasks": len(scope),
            "total_tokens": total_prompt + total_completion,
            "prompt_tokens": total_prompt,
            "completion_tokens": total_completion,
            "by_node": by_node,
            "feedback": feedback,
        }
        if tenant is not None:
            stats["tenant"] = tenant
        elif by_tenant:
            stats["by_tenant"] = by_tenant
        return stats


_STORE: TaskStore | None = None


def get_task_store() -> TaskStore:
    global _STORE
    if _STORE is None:
        _STORE = TaskStore()
    return _STORE
