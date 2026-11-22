"""Prometheus 文本格式指标面（GET /metrics）——OTel SDK 指标骨架 + 存量计数器同源接线。

**口径区分（两面互不覆盖）**：

- ``GET /metrics``（本模块，main.py 注册）：Prometheus 抓取面——**无鉴权、只读、
  零敏感内容**（不落 .env/密钥，不落任务明文与 SQL）：请求计数、延迟直方图、
  运行时健康计数（缓存 singleflight/版本闸、任务终态分布、resume 收回、审计
  写失败留痕）。无鉴权的正当性：只读聚合计数面，与只读 /api/health 同级；
  管理面口径（token 成本/租户对账/任务明文）全部留在鉴权面。
- ``GET /api/metrics``（app/api/main.py）：成本看板——/api 鉴权中间件覆盖
  （API key/租户），token 记账聚合 + 可选租户过滤。

**架构决策（装得上就用 OTel，装不上降级不缺功能）**：

- opentelemetry-sdk/api 已入 requirements（1.45.2 实测）→ 请求计数/延迟直方图
  走 OTel MeterProvider + 自定义 pull MetricReader（``_receive_metrics`` 缓存
  最近一次 collect 的 MetricsData，抓取时渲染 Prometheus 文本）。直方图边界经
  View 显式指定（SDK 默认边界是毫秒制，不合秒级延迟）。
- SDK import/构建失败（零配置环境）→ ``build_registry(force_fallback=True)`` 的
  纯 dict 兜底实现，同接口同输出——``/metrics`` 照常可用（tests/test_metrics.py
  的 fallback 用例钉住）。
- **存量模块计数器不双写**：缓存/任务/审计系列是各模块现行 stats 结构的只读
  渲染视图（QueryCache.stats() / TaskStore.terminal_kind_counts() 与
  resume_ttl_reclaims / AuditLog.write_failures），渲染时实读，Prometheus 面
  不自建第二套计数（评审红线：复用 stats 结构，不双写）。

**SSE 延迟口径注记**：RequestMetricsMiddleware 是纯 ASGI 包装（不用
BaseHTTPMiddleware——实测第二个 BaseHTTP 层会扰动 SSE 断连取消传播，见
app/api/main.py 类注释），``await self.app(...)`` 全程计——SSE 延迟为流式全程
口径（断连取消算到取消点，按 499 留痕）；任务内分段耗时由 /api/tasks 的
elapsed_ms 承载。动态路径（/api/tasks/{id}）经 normalize_route 收敛为模板，
防标签基数无界增长。
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

# HTTP 延迟直方图边界（秒）：覆盖 10ms（缓存命中）到 30s（LLM 全链路上界）
HTTP_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)

_DYNAMIC_ID = re.compile(r"[0-9a-fA-F]{6,}")


def normalize_route(path: str) -> str:
    """动态路径段收敛为模板（标签基数有界）：/api/tasks/<12hex> → /api/tasks/{id}。

    只收敛「/api/ 前缀 + 末段为 6 位以上十六进制（任务 id 空间）」形态，其余
    路径原样——误收敛比基数泄漏更危险（诚实口径：不确定就不动）。
    """
    if path.startswith("/api/"):
        parts = path.split("/")
        if len(parts) >= 3 and _DYNAMIC_ID.fullmatch(parts[-1]):
            return "/".join(parts[:-1]) + "/{id}"
    return path


def _esc_label(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _esc_help(v: str) -> str:
    return v.replace("\\", "\\\\").replace("\n", "\\n")


def _fmt(v: float) -> str:
    if isinstance(v, int) or (isinstance(v, float) and v.is_integer()):
        return str(int(v))
    return f"{v:.6g}"


@dataclass
class _Family:
    """一个指标族：TYPE 声明 + 系列列表（name, labels, value；histogram 用 bucket 扩展行）。"""

    name: str
    typ: str
    help: str
    series: list[tuple[str, dict[str, str], float]] = field(default_factory=list)
    histograms: list[tuple[dict[str, str], list[float], list[int], float, int]] = field(
        default_factory=list)


def _render(families: list[_Family]) -> str:
    """Prometheus 文本格式渲染（稳定排序：族按加入序，系列按标签串排序保确定性）。"""
    lines: list[str] = []
    for fam in families:
        lines.append(f"# HELP {fam.name} {_esc_help(fam.help)}")
        lines.append(f"# TYPE {fam.name} {fam.typ}")
        if fam.typ == "histogram":
            for labels, bounds, counts, total, n in fam.histograms:
                inner = "".join(f',{k}="{_esc_label(v)}"' for k, v in sorted(labels.items()))
                prefix = inner[1:] if inner else ""
                # OTel bucket_counts 是各区间计数（非累计），Prometheus 语义要求
                # 累计——渲染时逐桶累加（含 +Inf 终桶 = count）。
                cumulative = 0
                for bound, cnt in zip([*bounds, None], counts):
                    cumulative += cnt
                    le = "+Inf" if bound is None else f"{bound:g}"
                    label_str = f'{{{prefix},le="{le}"}}' if prefix else f'{{le="{le}"}}'
                    lines.append(f"{fam.name}_bucket{label_str} {_fmt(cumulative)}")
                sum_count = f"{{{prefix}}}" if prefix else ""
                lines.append(f"{fam.name}_sum{sum_count} {_fmt(total)}")
                lines.append(f"{fam.name}_count{sum_count} {_fmt(n)}")
        else:
            for name, labels, value in fam.series:
                inner = "".join(f',{k}="{_esc_label(v)}"' for k, v in sorted(labels.items()))
                if inner:
                    lines.append(f"{name}{{{inner[1:]}}} {_fmt(value)}")
                else:
                    lines.append(f"{name} {_fmt(value)}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 兜底实现（OTel 缺席时的零配置降级；OTel 在场时不用）
# ---------------------------------------------------------------------------


class _FallbackCounter:
    def __init__(self, state: _FallbackState, name: str):
        self._state, self._name = state, name

    def add(self, amount: float, attributes: dict | None = None) -> None:
        key = (self._name, tuple(sorted((k, str(v)) for k, v in (attributes or {}).items())))
        with self._state.lock:
            self._state.counters[key] = self._state.counters.get(key, 0) + amount


class _FallbackHistogram:
    def __init__(self, state: _FallbackState, name: str, bounds: tuple[float, ...]):
        self._state, self._name, self._bounds = state, name, bounds

    def record(self, value: float, attributes: dict | None = None) -> None:
        key = tuple(sorted((k, str(v)) for k, v in (attributes or {}).items()))
        with self._state.lock:
            counts, total, n = self._state.histograms.setdefault(
                (self._name, key), ([0] * (len(self._bounds) + 1), 0.0, 0))
            counts = list(counts)
            idx = len(self._bounds)
            for i, b in enumerate(self._bounds):
                if value <= b:
                    idx = i
                    break
            counts[idx] += 1
            self._state.histograms[(self._name, key)] = (counts, total + value, n + 1)


class _FallbackState:
    def __init__(self):
        self.lock = threading.Lock()
        self.counters: dict[tuple, float] = {}
        self.histograms: dict[tuple, tuple[list[int], float, int]] = {}


class _Registry:
    """请求指标注册表：otel 骨架（主路径）或纯 dict 兜底，同接口同输出。"""

    def __init__(self, force_fallback: bool = False):
        self.backend = "fallback"
        self._fallback_state = _FallbackState()
        self._reader = None
        self._req_counter = None
        self._req_hist = None
        self.start_time = time.time()
        if not force_fallback:
            try:
                self._build_otel()
                self.backend = "otel"
            except Exception:  # noqa: BLE001  # 零配置降级：SDK 缺席/构建失败 → 兜底
                self.backend = "fallback"

    def _build_otel(self) -> None:
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics._internal.export import MetricReader
        from opentelemetry.sdk.metrics.view import (
            ExplicitBucketHistogramAggregation,
            View,
        )

        class _PromPullReader(MetricReader):
            """抓取式 reader：collect() 由 /metrics 端点按需调用，_receive_metrics
            缓存最近一次 MetricsData 供渲染（与官方 Prometheus exporter 同型）。"""

            def __init__(self):
                super().__init__()
                self.latest = None
                self.lock = threading.Lock()

            def _receive_metrics(self, metrics_data, timeout_millis: float = 10_000, **kwargs):
                with self.lock:
                    self.latest = metrics_data

            def shutdown(self, timeout_millis: float = 30_000, **kwargs) -> bool:
                return True

        reader = _PromPullReader()
        hist_view = View(
            instrument_name="askbi_http_request_duration_seconds",
            aggregation=ExplicitBucketHistogramAggregation(boundaries=list(HTTP_BUCKETS)),
        )
        provider = MeterProvider(metric_readers=[reader], views=[hist_view])
        meter = provider.get_meter("askbi.obs")
        self._reader = reader
        self._req_counter = meter.create_counter(
            "askbi_http_requests_total", description="HTTP 请求总数（按方法/路由/状态码）")
        self._req_hist = meter.create_histogram(
            "askbi_http_request_duration_seconds", unit="s",
            description="HTTP 请求时长（秒，SSE 为 TTFB 口径，见模块头）")

    def observe_request(self, method: str, route: str, status: int, elapsed_seconds: float) -> None:
        if self.backend == "otel":
            self._req_counter.add(1, {"method": method, "route": route, "status": str(status)})
            self._req_hist.record(elapsed_seconds, {"route": route})
        else:
            _FallbackCounter(self._fallback_state, "askbi_http_requests_total").add(
                1, {"method": method, "route": route, "status": str(status)})
            _FallbackHistogram(
                self._fallback_state, "askbi_http_request_duration_seconds", HTTP_BUCKETS
            ).record(elapsed_seconds, {"route": route})

    def request_families(self) -> list[_Family]:
        if self.backend == "otel":
            self._reader.collect()
            return _families_from_otel(self._reader.latest, self.start_time)
        return _families_from_fallback(self._fallback_state, self.start_time)


def _families_from_fallback(state: _FallbackState, start_time: float) -> list[_Family]:
    req = _Family("askbi_http_requests_total", "counter", "HTTP 请求总数（按方法/路由/状态码）")
    for (name, labels), value in sorted(state.counters.items()):
        req.series.append((name, dict(labels), value))
    lat = _Family(
        "askbi_http_request_duration_seconds", "histogram", "HTTP 请求时长（秒）")
    for (name, labels), (counts, total, n) in sorted(state.histograms.items()):
        if name == "askbi_http_request_duration_seconds":
            lat.histograms.append((dict(labels), list(HTTP_BUCKETS), counts, total, n))
    return [req, lat, _process_start_family(start_time)]


def _families_from_otel(metrics_data, start_time: float) -> list[_Family]:
    """把 OTel MetricsData 渲染成 Prometheus 族（cumulative temporality）。"""
    req = _Family("askbi_http_requests_total", "counter", "HTTP 请求总数（按方法/路由/状态码）")
    lat = _Family("askbi_http_request_duration_seconds", "histogram", "HTTP 请求时长（秒）")
    if metrics_data is not None:
        for resource in metrics_data.resource_metrics:
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    data = metric.data
                    if metric.name == "askbi_http_requests_total":
                        for dp in data.data_points:
                            req.series.append(
                                (metric.name, {str(k): str(v) for k, v in dp.attributes.items()},
                                 dp.value))
                    elif metric.name == "askbi_http_request_duration_seconds":
                        for dp in data.data_points:
                            lat.histograms.append(
                                ({str(k): str(v) for k, v in dp.attributes.items()},
                                 list(dp.explicit_bounds), list(dp.bucket_counts),
                                 float(dp.sum), int(dp.count)))
    return [req, lat, _process_start_family(start_time)]


def _process_start_family(start_time: float) -> _Family:
    fam = _Family("askbi_process_start_time_seconds", "gauge",
                  "进程启动时间（Unix 秒，抓取器算 uptime 用）")
    fam.series.append(("askbi_process_start_time_seconds", {}, start_time))
    return fam


_REGISTRY: _Registry | None = None
_REGISTRY_LOCK = threading.Lock()


def __getattr__(name: str):
    """模块级属性访问：REGISTRY → 惰性单例（测试断言主路径后端形态用）。"""
    if name == "REGISTRY":
        return get_registry()
    raise AttributeError(name)


def build_registry(force_fallback: bool = False) -> _Registry:
    """构建注册表（测试显式建兜底/主路径用；模块级单例走 get_registry）。"""
    return _Registry(force_fallback=force_fallback)


def get_registry() -> _Registry:
    global _REGISTRY
    if _REGISTRY is None:
        with _REGISTRY_LOCK:
            if _REGISTRY is None:
                _REGISTRY = _Registry()
    return _REGISTRY


def observe_request(method: str, route: str, status: int, elapsed_seconds: float) -> None:
    """中间件入口：请求计数 + 延迟观测（模块级单例）。"""
    get_registry().observe_request(method, route, status, elapsed_seconds)


# ---------------------------------------------------------------------------
# 存量计数器同源接线（只读渲染视图，不双写）
# ---------------------------------------------------------------------------


def _runtime_families(cache_stats: dict | None, task_store, audit_log) -> list[_Family]:
    """实读各模块现行 stats 结构，渲染存量计数器系列（每次抓取现算，零缓存面）。"""
    fams: list[_Family] = []

    # ① 查询缓存计数器（app/cache.py::stats()——singleflight/版本闸留痕全在此）
    if cache_stats is not None:
        cache = _Family("askbi_cache", "counter",
                        "查询缓存计数器（来源 QueryCache.stats()，同源不双写）")
        for key, metric in [
            ("hits", "askbi_cache_hits_total"),
            ("misses", "askbi_cache_misses_total"),
            ("ttl_expired", "askbi_cache_ttl_expired_total"),
            ("version_invalidations", "askbi_cache_version_invalidations_total"),
            ("stores", "askbi_cache_stores_total"),
            ("evictions", "askbi_cache_evictions_total"),
            ("singleflight_coalesced", "askbi_cache_singleflight_coalesced_total"),
            ("singleflight_timeouts", "askbi_cache_singleflight_timeouts_total"),
            ("singleflight_overflow", "askbi_cache_singleflight_overflow_total"),
            ("version_probe_failures", "askbi_cache_version_probe_failures_total"),
        ]:
            cache.series.append((metric, {}, float(cache_stats.get(key, 0))))
        fams.append(cache)

    # ② 任务终态分布 / clarifies / resume TTL 收回（app/api/task_store.py）
    if task_store is not None:
        try:
            counts = task_store.terminal_kind_counts()
            reclaims = task_store.resume_ttl_reclaims
        except Exception:  # noqa: BLE001  # 存量结构缺席（如旧版本）→ 跳过不渲染，不炸抓取面
            counts, reclaims = {}, None
        if counts:
            term = _Family("askbi_task_terminal", "gauge",
                           "任务终态分布（常驻内存窗口口径，kind=running 单列）")
            for kind in sorted(k for k in counts if k != "running"):
                term.series.append(("askbi_task_terminal", {"kind": kind}, float(counts[kind])))
            term.series.append(("askbi_task_terminal", {"kind": "running"},
                                float(counts.get("running", 0))))
            fams.append(term)
            clarifies = _Family("askbi_clarifies", "gauge",
                                "clarify 终态任务数（与 askbi_task_terminal 同源子集）")
            clarifies.series.append(
                ("askbi_clarifies", {}, float(counts.get("clarify", 0))))
            fams.append(clarifies)
        if reclaims is not None:
            rec = _Family("askbi_task_resume_ttl_reclaims_total", "counter",
                          "resume 在途标记超龄被 TTL 收回次数（AB-18② 留痕）")
            rec.series.append(("askbi_task_resume_ttl_reclaims_total", {}, float(reclaims)))
            fams.append(rec)

    # ③ 审计写失败留痕（app/audit.py——写失败仍上抛，这里只读计数）
    if audit_log is not None:
        audit = _Family("askbi_audit_write_failures_total", "counter",
                        "审计日志落盘失败次数（同事务回滚语义下的留痕）")
        audit.series.append(("askbi_audit_write_failures_total", {},
                             float(getattr(audit_log, "write_failures", 0))))
        fams.append(audit)

    return fams


def render_metrics(
    cache_stats: dict | None = None,
    task_store=None,
    audit_log=None,
    registry: _Registry | None = None,
) -> str:
    """渲染 /metrics 全量文本：请求指标（OTel/兜底注册表）+ 存量计数器视图。

    cache_stats/task_store/audit_log 可注入（测试/复用）；缺省惰性解析各模块
    单例（惰性 import：本模块不反向依赖 api 层，防 import 环）。
    注意相对层级：本模块在 app/obs/ 下，回 app 包要用 `..`（曾误写 `.api`
    解析成 app.obs.api 静默吞掉运行时系列——live 冒烟钉住，见
    tests/test_metrics.py::test_metrics_endpoint_format 的 task 系列断言）。
    """
    if task_store is None:
        try:
            from ..api.task_store import get_task_store
            task_store = get_task_store()
        except Exception:  # noqa: BLE001
            task_store = None
    if audit_log is None:
        try:
            from ..audit import get_audit_log
            audit_log = get_audit_log()
        except Exception:  # noqa: BLE001
            audit_log = None
    if cache_stats is None:
        try:
            from ..cache import get_query_cache
            cache_stats = get_query_cache().stats()
        except Exception:  # noqa: BLE001
            cache_stats = {}
    reg = registry or get_registry()
    return _render([*reg.request_families(), *_runtime_families(cache_stats, task_store, audit_log)])
