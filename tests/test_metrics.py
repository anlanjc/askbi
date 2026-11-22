"""可观测指标面（app/obs/metrics.py）+ JSONL 大小轮转/流式读测试。

评审 5.0 AB-3/AB-5 观察项落地（[1B7] 可观测升级）：

- **GET /metrics Prometheus 文本格式**：格式合法性 / 请求计数 / 延迟直方图 /
  零配置降级（OTel 缺席时兜底实现同接口同输出）。
- **存量计数器同源（不双写）**：/metrics 的缓存/任务/审计系列是各模块现行
  stats 结构（QueryCache.stats() / TaskStore 终态窗口与 resume_ttl_reclaims /
  AuditLog.write_failures）的只读渲染视图——测试钉住"渲染值 == 源结构值"。
- **tasks.jsonl / audit.jsonl 大小轮转**（主链改动，TDD 先红后绿）：
  超 N 字节换新保留 K 份、半写行不丢（损坏行容错跳过、完整行全量保留）、
  并发追加过轮转点零丢行零撕裂、重启加载跨轮转文件流式逐行读。

口径区分：/metrics 是无鉴权只读抓取面（Prometheus 文本，零任务明文），
/api/metrics 是 /api 鉴权面（token 记账聚合）——两个面互不覆盖。
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from app.api.task_store import TaskStore
from app.audit import AuditLog
from app.cache import QueryCache
from app.obs import metrics as obs

# Prometheus 文本格式值行：name{labels} value（浮点/整数/计数）
# 标签值可含嵌套大括号（route="/api/tasks/{id}"），故用贪婪 .* 不设 } 排除类
_VALUE_LINE = re.compile(
    r"^[a-zA-Z_:][a-zA-Z0-9_:]*(\{.*\})?\s+[-+0-9.eE]+$"
)


def _parse(text: str) -> dict[str, float]:
    """把 Prometheus 文本解析为 {完整系列名(含标签串): value}（histogram 展开行照收）。"""
    out: dict[str, float] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        assert _VALUE_LINE.match(line), f"非法 Prometheus 值行: {line!r}"
        name, _, value = line.rpartition(" ")
        out[name] = float(value)
    return out


def _series(text: str, name: str) -> float:
    """按系列名（含标签串）取值；缺系列视为 0（诚实口径：未发生≠缺面）。"""
    return _parse(text).get(name, 0.0)


def _totals(text: str) -> float:
    return sum(
        v for k, v in _parse(text).items() if k.startswith("askbi_http_requests_total")
    )


@pytest.fixture
async def client(db_path):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


from app.api.main import app

# ---------------------------------------------------------------------------
# /metrics 端点与格式
# ---------------------------------------------------------------------------


async def test_metrics_endpoint_format(client):
    """/metrics 可达（无鉴权），输出是合法 Prometheus 文本（HELP/TYPE/值行全可解析）。"""
    await client.get("/api/health")   # 先造一个观测点（直方图有系列才可断言 bucket 行）
    r = await client.get("/metrics")
    assert r.status_code == 200
    assert "text/plain" in r.headers["content-type"]
    text = r.text
    assert "# HELP" in text and "# TYPE" in text
    assert "askbi_http_requests_total" in text
    assert "askbi_http_request_duration_seconds_bucket" in text
    # 运行时健康计数面必须在场（曾因 obs 内相对 import 层级写错（.api 误解析为
    # app.obs.api）静默整面缺失——缺省解析链走 app 包单例，不依赖注入，此断言钉住）
    assert "askbi_task_terminal" in text
    assert "askbi_clarifies" in text
    assert "askbi_audit_write_failures_total" in text
    assert "askbi_cache_singleflight_coalesced_total" in text
    # TYPE 行声明 counter/histogram/gauge 三种形态齐备
    types = {m.group(2) for m in re.finditer(r"^# TYPE (\S+) (\S+)", text, re.MULTILINE)}
    assert {"counter", "histogram", "gauge"} <= types
    # 值行全量可解析（含标签转义后的形态）
    _parse(text)


async def test_metrics_request_counter_increments(client):
    """请求计数随请求增长（中间件观测面），且 /metrics 自身抓取也被计数。"""
    before = _totals((await client.get("/metrics")).text)
    assert (await client.get("/api/health")).status_code == 200
    after = _totals((await client.get("/metrics")).text)
    # 两次抓取之间恰好 2 个请求：health 1 + 第二次抓取自身 1
    # （渲染发生在 call_next 内、observe 在响应构造后——抓取不含自身，故 delta 精确为 2）
    assert after - before == 2


async def test_metrics_latency_histogram_has_buckets(client):
    """延迟直方图：bucket 求和等于 count（histogram 一致性不变量，含累计口径）。"""
    await client.get("/api/health")
    text = (await client.get("/metrics")).text
    parsed = _parse(text)

    def _labels(key: str) -> dict[str, str]:
        inner = key[key.index("{") + 1 : key.rindex("}")] if "{" in key else ""
        if not inner:
            return {}
        return {p.split("=", 1)[0]: p.split("=", 1)[1].strip('"')
                for p in inner.split(",") if p}

    buckets = {k: v for k, v in parsed.items() if "_bucket" in k}
    buckets_inf = {k: v for k, v in buckets.items() if 'le="+Inf"' in k}
    counts = {k: v for k, v in parsed.items() if re.search(r"_count(\{|$)", k)}
    assert buckets_inf and counts
    for name, b_val in buckets_inf.items():
        base_labels = {k: v.strip('"') for k, v in _labels(name).items() if k != "le"}
        base = "askbi_http_request_duration_seconds_count" + (
            "{" + ",".join(f'{k}="{v}"' for k, v in sorted(base_labels.items())) + "}"
            if base_labels else "")
        assert base in counts, f"缺 _count 系列: {base}"
        assert b_val == counts[base], f"{name}: +Inf bucket {b_val} != count {counts[base]}"
    # 单个路由内部 bucket 单调不减（Prometheus 累计语义；OTel 原生计数是区间制，渲染已折算）
    by_route: dict[str, list[tuple[float, float]]] = {}
    for k, v in buckets.items():
        labs = _labels(k)
        le = float("inf") if labs["le"] == "+Inf" else float(labs["le"])
        by_route.setdefault(labs["route"], []).append((le, v))
    for route, seq in by_route.items():
        values = [v for _, v in sorted(seq)]
        assert values == sorted(values), f"{route} bucket 非累计"


# ---------------------------------------------------------------------------
# 存量计数器同源（不双写：渲染值 == 源结构值）
# ---------------------------------------------------------------------------


def _fresh_store(path: Path) -> TaskStore:
    return TaskStore(path=path, resume_ttl_seconds=0.0)


def test_metrics_counters_same_source_as_cache(tmp_path):
    """缓存系列：QueryCache 实际操作后，渲染值逐项等于 cache.stats()（同源不双写）。"""
    cache = QueryCache(enabled=True, version_provider=lambda: "v1")
    assert cache.get("k") is None            # miss 1
    cache.set("k", {"rows": [[1]], "columns": ["c"]})
    assert cache.get("k") is not None        # hit 1
    text = obs.render_metrics(cache_stats=cache.stats(), task_store=None, audit_log=None)
    stats = cache.stats()
    for key, metric in [
        ("hits", "askbi_cache_hits_total"),
        ("misses", "askbi_cache_misses_total"),
        ("stores", "askbi_cache_stores_total"),
        ("singleflight_coalesced", "askbi_cache_singleflight_coalesced_total"),
        ("singleflight_timeouts", "askbi_cache_singleflight_timeouts_total"),
        ("singleflight_overflow", "askbi_cache_singleflight_overflow_total"),
        ("version_probe_failures", "askbi_cache_version_probe_failures_total"),
    ]:
        assert _series(text, metric) == stats[key], f"{metric} 与 stats()['{key}'] 不同源"


def test_metrics_task_terminal_distribution_and_reclaims(tmp_path):
    """任务终态分布/clarifies/resume_ttl_reclaims：渲染值 == TaskStore 现行结构。"""
    store = _fresh_store(tmp_path / "tasks.jsonl")
    t1 = store.create("上月销售额", "boss")
    store.finish(t1["id"], {"kind": "answer"}, {}, [], 1.0)
    t2 = store.create("什么渠道", "boss")
    store.finish(t2["id"], {"kind": "clarify"}, {}, [], 1.0)
    # resume TTL 收回：ttl=0 → 占用即刻超龄，第二次 acquire 收回留痕并重新占用成功
    assert store.acquire_thread_resume("th") is True
    assert store.acquire_thread_resume("th") is True   # TTL 收回 + 重新占用（AB-18② 语义）
    assert store.resume_ttl_reclaims == 1

    text = obs.render_metrics(task_store=store)
    assert _series(text, 'askbi_task_terminal{kind="answer"}') == 1
    assert _series(text, 'askbi_task_terminal{kind="clarify"}') == 1
    assert _series(text, "askbi_clarifies") == 1          # clarifies 与终态分布同源
    assert _series(text, "askbi_task_resume_ttl_reclaims_total") == store.resume_ttl_reclaims


def test_metrics_audit_write_failures(tmp_path):
    """审计写失败留痕：写失败计数随失败增长且渲染同源；成功路径计数为 0。"""
    ok_audit = AuditLog(path=tmp_path / "audit.jsonl")
    ok_audit.record("admin", "task.clear", "task_store", "*", {"removed": 1})
    broken = AuditLog(path=tmp_path)          # 路径指向目录 → 写入必失败
    with pytest.raises(OSError):              # Windows=PermissionError / POSIX=IsADirectoryError
        broken.record("admin", "cache.clear", "query_cache", "*", {})
    assert broken.write_failures == 1
    assert ok_audit.write_failures == 0
    text = obs.render_metrics(audit_log=broken)
    assert _series(text, "askbi_audit_write_failures_total") == 1


# ---------------------------------------------------------------------------
# JSONL 大小轮转 + 流式读（task_store / audit 主链）
# ---------------------------------------------------------------------------


def _iter_lines(path: Path) -> Iterator[str]:
    with path.open(encoding="utf-8") as f:
        yield from f


def _all_lines(path: Path, keep: int, skip_corrupt: bool = False) -> list[dict]:
    """跨活动文件与编号备份读全部行（测试自用，非生产路径）。

    skip_corrupt=True 时按生产加载端同款容错跳过损坏行（撕裂行场景用）；
    默认 strict——任何解析失败都算轮转/追加缺陷。
    """
    rows = []
    files = sorted(
        p for p in path.parent.glob(path.name + ".*")
        if re.fullmatch(re.escape(path.name) + r"\.\d+", p.name)
    )
    files.append(path)
    for f in files:
        for line in _iter_lines(f):
            line = line.strip()
            if not line:
                continue
            if skip_corrupt:
                try:
                    rows.append(json.loads(line))
                except Exception:  # noqa: BLE001  # 与生产加载端同款容错
                    continue
            else:
                rows.append(json.loads(line))
    return rows


def test_jsonl_rotation_no_loss_k_copies_and_torn_line(tmp_path):
    """轮转：超限换新保留 K 份；半写（撕裂行）不丢不炸；重启加载跨轮转文件恢复。

    口径注记：轮转的"不丢"指改名原子性（已在盘的行随文件整体滚入备份、写入
    与轮转零交叉），而非无限保留——超出 K 份的最旧备份按设计淘汰。
    """
    path = tmp_path / "tasks.jsonl"
    store = TaskStore(path=path, rotate_max_bytes=250, rotate_keep=2)
    ids = [store.create(f"问题{i}", "boss")["id"] for i in range(4)]

    backups = sorted(p for p in tmp_path.glob("tasks.jsonl.*"))
    assert [p.name for p in backups] == ["tasks.jsonl.1", "tasks.jsonl.2"], "K=2 份上限"
    # 每个文件每行都可解析（无撕裂行写入轮转边界）
    for row in _all_lines(path, 2):
        assert row["id"]

    # 半写：崩溃残留的撕裂行（无换行、非法 JSON）——追加照常（新行先补 \n 不与
    # 撕裂半行拼行）、加载按损坏行容错跳过、既有完整行零丢失
    with path.open("a", encoding="utf-8") as f:
        f.write('{"id": "torn", "status"')   # 故意不写 \n
    ids.append(store.create("问题4", "boss")["id"])

    replay = TaskStore(path=path, rotate_max_bytes=250, rotate_keep=2)
    loaded = {t["id"] for t in replay.list(limit=200)}
    # 磁盘现存行的 id 全部可加载；撕裂行前的完整行零丢失（存盘行 ⊆ 创建集 ⊇ 加载集）
    disk_ids = {row["id"] for row in _all_lines(path, 2, skip_corrupt=True)}
    assert disk_ids <= set(ids), f"磁盘出现未创建的 id: {disk_ids - set(ids)}"
    assert disk_ids <= loaded, f"重启后丢任务: {disk_ids - loaded}"
    # 撕裂行原样留盘（未被静默改写/吞并到相邻行；恰一处）
    all_text = "".join(f.read_text(encoding="utf-8") for f in sorted(tmp_path.glob("tasks.jsonl*")))
    assert all_text.count('{"id": "torn"') == 1, "撕裂行应恰留盘一处"
    assert '{"id": "torn", "status"' in all_text


def test_jsonl_rotation_concurrent_appends(tmp_path):
    """并发追加过轮转点：写锁串行化追加+轮转，零撕裂、零交叉、K 份上限不破。"""
    path = tmp_path / "tasks.jsonl"
    store = TaskStore(path=path, rotate_max_bytes=800, rotate_keep=3)
    n_threads, per_thread = 6, 15
    all_ids = set()
    barrier = threading.Barrier(n_threads)
    errors: list[Exception] = []

    def worker(k: int):
        try:
            barrier.wait()
            for i in range(per_thread):
                all_ids.add(store.create(f"线程{k}-问题{i}", "boss")["id"])
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(k,)) for k in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors

    rows = _all_lines(path, 3)
    # 留盘窗口内零丢行零撕裂：每一行都可解析且 id ∈ 创建集（窗口外最旧备份按设计淘汰）
    disk_ids = {row["id"] for row in rows}
    assert disk_ids <= all_ids
    assert len(rows) == len(disk_ids), "同 id 重复落盘（追加交叉的痕迹）"
    backups = list(tmp_path.glob("tasks.jsonl.[0-9]*"))
    assert len(backups) <= 3, "K=3 份上限"
    for p in [*backups, path]:
        assert p.stat().st_size <= 800, f"{p.name} 超过单文件上限（轮转未触发）"
    replay = TaskStore(path=path, rotate_max_bytes=800, rotate_keep=3)
    assert {t["id"] for t in replay.list(limit=200)} == disk_ids, "重启加载与磁盘现存一致"


def test_audit_rotation_and_streaming_list(tmp_path):
    """审计轮转 + list 流式读：跨轮转文件取最新 K 条，重启后历史可读、内存受 limit 约束。"""
    path = tmp_path / "audit.jsonl"
    audit = AuditLog(path=path, rotate_max_bytes=400, rotate_keep=3)
    for i in range(6):
        audit.record("admin", "task.clear", "task_store", "*", {"removed": i})

    backups = list(tmp_path.glob("audit.jsonl.[0-9]*"))
    assert 1 <= len(backups) <= 3, "轮转发生且不超过 K 份"
    events = audit.list(limit=100)
    assert [e["detail"]["removed"] for e in events] == [5, 4, 3, 2, 1, 0], "最新在前全量"
    assert audit.list(limit=2)[0]["detail"]["removed"] == 5

    # 重启（新实例）后跨轮转文件可读（流式逐行，非 read_text 全量）
    restarted = AuditLog(path=path, rotate_max_bytes=400, rotate_keep=3)
    assert [e["detail"]["removed"] for e in restarted.list(limit=100)] == [5, 4, 3, 2, 1, 0]


# ---------------------------------------------------------------------------
# 零配置降级（OTel 缺席 → 兜底实现同接口同输出）
# ---------------------------------------------------------------------------


def test_metrics_fallback_without_otel(tmp_path):
    """零配置降级：强制兜底注册表仍产出合法 Prometheus 文本；主注册表走 OTel 骨架。"""
    fb = obs.build_registry(force_fallback=True)
    assert fb.backend == "fallback"
    fb.observe_request("POST", "/api/ask", 200, 0.123)
    fb.observe_request("POST", "/api/ask", 500, 0.456)
    text = obs.render_metrics(registry=fb, task_store=None, audit_log=None, cache_stats={})
    assert _series(text, 'askbi_http_requests_total{method="POST",route="/api/ask",status="200"}') == 1
    assert _series(text, 'askbi_http_requests_total{method="POST",route="/api/ask",status="500"}') == 1
    assert _series(text, 'askbi_http_request_duration_seconds_count{route="/api/ask"}') == 2
    _parse(text)   # 全量格式合法

    assert obs.REGISTRY.backend == "otel"   # 主路径：OTel SDK 已装（requirements 固定）


def test_normalize_route_cardinality():
    """动态路径归一：任务 id 收敛为模板，防止标签基数随任务数无界增长。"""
    assert obs.normalize_route("/api/tasks/1a2b3c4d5e6f") == "/api/tasks/{id}"
    assert obs.normalize_route("/api/tasks") == "/api/tasks"
    assert obs.normalize_route("/api/ask") == "/api/ask"
    assert obs.normalize_route("/metrics") == "/metrics"
