# ADR：可观测升级——Prometheus /metrics 抓取面 + OTel 指标骨架 + JSONL 轮转（2026-11-22）

> 状态：已实现（[1B7] 特性车道，与 PC 仓对称车道同批）。
> 背景：PRODUCTION_GAP #3——"可观测性：trace 落盘 JSONL+进程内计数器；生产要
> 实时告警与跨服务追踪"。本批落地指标抓取面（Prometheus 文本格式）、OTel SDK
> 指标骨架（请求计数/延迟直方图）、JSONL 追加日志的大小轮转与流式读（评审 5.0
> AB-3/AB-5 观察项收口）与 SLO 告警规则表（YAML 示例，**未接线**，见 §5）。

## 1. 决策总览

| 决策点 | 选择 | 一句话理由 |
|---|---|---|
| 指标骨架 | OTel SDK（`opentelemetry-sdk/api` 1.45.2，已入 requirements） | 装得上就用 OTel（自定义 pull MetricReader，抓取时 collect+渲染）；装不上自动降级内置兜底实现，同接口同输出，零配置环境不缺功能 |
| 抓取面 | `GET /metrics`，Prometheus 文本格式，**无鉴权只读** | 只读聚合计数面（零任务明文/零密钥/零 SQL），与 `/api/health` 同级暴露面；成本口径留在鉴权面 |
| 与 `/api/metrics` 的关系 | 两个面互不覆盖 | `/api/metrics` = /api 鉴权中间件覆盖的 token 记账聚合（面板/租户对账）；`/metrics` = Prometheus/Grafana 抓取器直连面（运行时健康计数） |
| 存量计数器 | **不双写**：渲染时实读各模块现行 stats 结构 | 缓存 `QueryCache.stats()` / 任务 `TaskStore.terminal_kind_counts()`+`resume_ttl_reclaims` / 审计 `AuditLog.write_failures`——Prometheus 面是这些结构的只读视图，不自建第二套计数 |
| 观测中间件 | **纯 ASGI**（`RequestMetricsMiddleware`），不用第二个 BaseHTTPMiddleware | 实测（redteam4 断连风暴）第二层 BaseHTTPMiddleware 扰动 SSE 断连取消传播——4 路并发断连时部分生成器收不到取消、任务滞留 running（基线 10/10 过，加层后随机失败）；纯 ASGI 逐字透传 receive/send，断连链路与基线一致 |
| JSONL 轮转 | tasks.jsonl / audit.jsonl 超 N 字节换新保留 K 份（缺省 10 MB × 5 份） | tasks.jsonl 曾实测 6.6 MB 无界单文件增长（AB-3）；轮转后文件体积/内存尖峰/重启加载三面同时受控 |
| 读路径 | list/重启加载改**流式逐行读**（AB-5） | 全量 `read_text` 内存尖峰收口：audit.list 用 `deque(maxlen=limit)` 只留最新 limit 条；`TaskStore._load` 跨编号备份逐行回放 |

## 2. 指标清单（GET /metrics）

### 2.1 请求面（OTel 骨架 / 兜底双实现）

| 指标 | 类型 | 标签 | 说明 |
|---|---|---|---|
| `askbi_http_requests_total` | counter | method / route / status | 请求总数；动态路径（`/api/tasks/{id}`）经 `normalize_route` 收敛为模板（标签基数有界）；断连/取消按 **499** 留痕（nginx 惯例口径） |
| `askbi_http_request_duration_seconds` | histogram（bucket 0.005→30s） | route | 延迟直方图；**SSE 为流式全程口径**（纯 ASGI `await self.app(...)` 全程计，断连算到取消点）；OTel 原生区间制计数渲染时折算为 Prometheus 累计桶 |
| `askbi_process_start_time_seconds` | gauge | — | 进程启动 Unix 秒（抓取器算 uptime） |

### 2.2 运行时健康计数（存量结构只读视图，评测准确率无关）

| 指标 | 类型 | 数据源（同源，不双写） | 说明 |
|---|---|---|---|
| `askbi_cache_hits_total` / `misses` / `ttl_expired` / `version_invalidations` / `stores` / `evictions` | counter | `QueryCache.stats()` | 缓存命中率拆解 |
| `askbi_cache_singleflight_coalesced_total` / `singleflight_timeouts_total` / `singleflight_overflow_total` | counter | 同上 | flight 风暴三态：合并执行 / 等待超时 fail-open / 等待者超名额 fail-open（AB-1③） |
| `askbi_cache_version_probe_failures_total` | counter | 同上 | 版本闸探测异常留痕（AB-19 fail-open） |
| `askbi_task_terminal{kind=...}` | gauge | `TaskStore.terminal_kind_counts()` | 终态分布：answer/clarify/refusal/error/aborted + running 单列；**口径 = 常驻内存窗口**（ASK-9 的 200 上限内），不是进程生命周期累计——诚实标注 |
| `askbi_clarifies` | gauge | 同上（`terminal[\"clarify\"]`） | 澄清终态任务数（与终态分布同源的便利系列，非第二套计数） |
| `askbi_task_resume_ttl_reclaims_total` | counter | `TaskStore.resume_ttl_reclaims` | resume 在途标记超龄被 TTL 收回次数（AB-18② 留痕，进程生命周期） |
| `askbi_audit_write_failures_total` | counter | `AuditLog.write_failures` | 审计落盘失败留痕——"同事务"回滚语义下"改了但没记"窗口的监控面（计数后原样上抛，不吞异常） |

**无鉴权正当性**：以上全部为聚合计数，不含任务明文/SQL/token 成本/密钥；
与 `/api/health` 同级只读暴露面。管理面口径（成本、租户对账、任务明细）
全部留在 `/api` 鉴权中间件之后。若部署环境需要收紧，`api_key` 中间件
口径为 `/api` 前缀判定，`/metrics` 天然豁免——反向收紧需改 `api_key_guard`
的路径前缀条件（留档，本批不做）。

## 3. JSONL 轮转与流式读（评审 5.0 AB-3/AB-5 收口）

- **触发**：追加前 `stat` 现文件，`size + incoming > rotate_max_bytes` 则先轮转
  （`app/jsonl_rotation.py::rotate_if_needed`）；缺省 10 MB / 保留 5 份
  （`.1` 最新 … `.5` 最旧，`os.replace` 原子覆盖 = 超份自动淘汰最旧）。
  `TaskStore` / `AuditLog` 构造参数显式覆盖（测试用极小值），零配置=缺省。
- **原子性**：轮转只挪整文件不搬行——已在盘的行随 `os.replace` 整体滚入备份；
  追加与轮转在同一把写锁窗口内（`TaskStore._write_lock` / `AuditLog._lock`），
  并发追加过轮转点零交叉零撕裂（tests/test_metrics.py 并发竞态用例钉住）。
- **半写（崩溃撕裂行）**：现存文件末行缺 `\n` 时先补换行再追加（
  `needs_newline_heal`）——新记录绝不与撕裂半行拼行（拼行会随撕裂行一起被
  损坏行容错吞掉）；撕裂行自身原样留盘，加载端按损坏行容错跳过（与既有
  容错策略一致，不新增行为）。
- **流式读**：
  - `AuditLog.list(limit)`：跨编号备份（旧→新）+ 活动文件逐行扫，
    `deque(maxlen=limit)` 只留最新 limit 条后反转——历史全量可读，内存峰值
    受 limit 约束（曾 `read_text` 全量进内存）。读在 `_lock` 窗口内
    （Windows 上改名撞上打开中的读句柄会 PermissionError，锁窗口关死）。
  - `TaskStore._load`：按 `.K → .1 → 活动文件` 旧→新序逐行回放，同 id
    后写覆盖先写（last-wins 去重与单文件时代逐字同语义）；ASK-9 的 200
    内存上限与 ASKBI-1 的 running 僵尸标终态逻辑不变。
- **语义边界（诚实账）**：轮转的"不丢"指改名原子性（已在盘的行零丢失），
  **不是无限保留**——超出 K 份的最旧备份按设计淘汰，盘上只留最近
  (K+1)×10MB 窗口；需要无限回放的场合应改接对象存储（PRODUCTION_GAP 存量项）。
  redteam4 曾钉"全量 read_text"的 AB-3/AB-5 口径测试随本批翻新为流式口径钉
  （tests/test_redteam4.py，docstring 注明翻新缘由）。
- **多 worker 注记**：轮转假定单进程口径（与 task_store 归档改名同一假设），
  多进程写同一 JSONL 属 PRODUCTION_GAP 存量项，不在本批范围。

## 4. OTel 取舍（装得上就用，装不上降级不缺功能）

- **主路径**：`MeterProvider(metric_readers=[_PromPullReader], views=[直方图边界])`。
  `_PromPullReader` 是抓取式 MetricReader（与官方 Prometheus exporter 同型）：
  `/metrics` 端点调用 `reader.collect()` 触发 SDK 聚合 → `_receive_metrics`
  缓存最近一次 MetricsData → 渲染 Prometheus 文本。直方图边界经 View 显式
  指定（SDK 默认边界是毫秒制，不合秒级延迟）。
- **降级路径**：SDK import/构建失败 → `_Registry(force_fallback=True)` 的纯
  dict 兜底（同接口同输出），`/metrics` 照常可用——tests/test_metrics.py 的
  fallback 用例钉住格式等价性。**取舍披露**：PC 仓对称车道同批决策为
  "自实现 Prometheus 文本格式优先、OTel 可选层"，本仓按同型实现保持两仓
  形态一致（渲染层自研、OTel 作骨架/可选层，不做 exporter 强依赖）。
- **不做**（诚实边界）：trace/OTLP 导出、external exporter 进程、
  `PeriodicExportingMetricReader` 周期推送——本批只有 pull 型抓取面；
  trace 面沿用既有 JSONL 留痕（PRODUCTION_GAP #3 的跨服务追踪部分仍留档）。

## 5. SLO 与告警规则（**示例，未接线——如实声明**）

以下 PrometheusRule YAML 是**告警规则示例**：本仓库当前部署形态（Render/
docker-compose 单进程 uvicorn）没有 Prometheus/Alertmanager，规则未接任何
告警通道，纯文档件。接线步骤：部署 Prometheus 抓 `/metrics`（15s 间隔）→
导入下述规则 → Alertmanager 路由（邮件/webhook）。SLO 数值为同规模单机
服务的经验起点，上线路后按真实流量校准。

```yaml
# docs/observability_adr.md 附带示例——未接线（本仓库无 Prometheus/Alertmanager）
groups:
  - name: askbi-slo
    rules:
      # ── 错误率：5xx+499 占比 > 5% 持续 5 分钟 ──
      - alert: AskbiErrorRateHigh
        expr: |
          sum(rate(askbi_http_requests_total{status=~"5..|499"}[5m]))
            / sum(rate(askbi_http_requests_total[5m])) > 0.05
        for: 5m
        labels: {severity: critical}
        annotations:
          summary: "AskBI 错误率 >5%（5m 窗口）"
          description: "5xx+断连占比 {{ $value | humanizePercentage }}——先看 /api/tasks 的 error/aborted 分布"

      # ── P95 延迟：> 5s 持续 10 分钟（LLM 全链路预算上界量级） ──
      - alert: AskbiP95LatencyHigh
        expr: |
          histogram_quantile(0.95,
            sum by (le) (rate(askbi_http_request_duration_seconds_bucket[10m]))) > 5
        for: 10m
        labels: {severity: warning}
        annotations:
          summary: "AskBI P95 > 5s"
          description: "瓶颈归因顺序：LLM 供应商侧 → SQL 超时 → 编排（压测基线 P50≈1.2s/300ms LLM）"

      # ── 降级面：审计写失败（"同事务"回滚语义被触发）——出现即告警 ──
      - alert: AskbiAuditWriteFailures
        expr: increase(askbi_audit_write_failures_total[10m]) > 0
        labels: {severity: critical}
        annotations:
          summary: "审计日志落盘失败（管理面变更已回滚）"
          description: "磁盘/权限故障面——管理操作此刻不可用（fail-closed），先查磁盘"

      # ── 降级面：resume 标记 TTL 收回出现（SSE 生成器未启动窗口复现） ──
      - alert: AskbiResumeTtlReclaims
        expr: increase(askbi_task_resume_ttl_reclaims_total[15m]) > 0
        labels: {severity: warning}
        annotations:
          summary: "resume 在途标记被 TTL 收回（AB-18② 兜底生效）"
          description: "正常应为 0；非零=存在 gen 未启动即取消的窗口，检查客户端断连模式"

      # ── 降级面：缓存 fail-open 三态任何一态显著增长 ──
      - alert: AskbiCacheFailOpen
        expr: |
          increase(askbi_cache_singleflight_timeouts_total[10m])
            + increase(askbi_cache_singleflight_overflow_total[10m])
            + increase(askbi_cache_version_probe_failures_total[10m]) > 10
        labels: {severity: warning}
        annotations:
          summary: "缓存 fail-open 频发（超时/超名额/版本探测异常）"
          description: "fail-open 是可用性优先的有意设计；频发说明 leader 慢或库文件异常"

      # ── 容量面：aborted 终态占比突增（客户端侧或代理超时） ──
      - alert: AskbiAbortedRatioHigh
        expr: |
          sum(askbi_task_terminal{kind="aborted"})
            / clamp_min(sum(askbi_task_terminal{kind!="running"}), 1) > 0.2
        for: 15m
        labels: {severity: warning}
        annotations:
          summary: "aborted 占比 > 20%（常驻窗口口径）"
          description: "任务在完成前被断连/取消——查代理超时与客户端重试策略"
```

**口径提示**：`askbi_task_terminal` 是常驻窗口 gauge（ASK-9 上限内），不做
生命周期累计——占比告警在该口径下自洽（窗口即"当前服务健康快照"）；
`askbi_cache_*` 与 `askbi_task_resume_ttl_reclaims_total` 是进程生命周期
counter（重启归零，rate/increase 语义正常）。

## 6. 被否方案

1. **`opentelemetry-exporter-prometheus` 官方 exporter**——多一个依赖
   （prometheus_client 传递依赖）只为省一个渲染函数；自研渲染 ~60 行且
   同时服务兜底路径（OTel 缺席时 exporter 用不了，兜底还是要写渲染）。
   两仓形态一致性优先（PC 仓同款决策）。
2. **第二个 BaseHTTPMiddleware 做观测**——实测扰动 SSE 断连取消传播
   （test_rt4_disc_storm 断连风暴随机失败：部分任务收不到取消滞留 running）。
   纯 ASGI 包装是零行为扰动的等价观测面（10/10 复稳）。
3. **/metrics 走 /api 鉴权**——抓取器（Prometheus）不持有业务 API key，
   鉴权抓取面需要 scrape config 带凭证，运维成本换不来安全收益
   （计数面零敏感内容）；管理面成本口径留在鉴权面不动。
4. **任务终态分布做成生命周期 counter（请求时累加）**——要么在 API 层
   双写计数（违反"复用 stats 结构不双写"红线），要么改成读现结构——
   现结构就是常驻窗口 dict，诚实标注口径为窗口 gauge 而非硬凑 counter。

## 7. 遗留观察项（诚实账）

- 告警规则未接线（§5 声明）；接 Prometheus 属部署面工作（DEPLOY.md 范围）。
- `/metrics` 无鉴权是有意取舍；若租户部署要求计数面也鉴权，改
  `api_key_guard` 的前缀判定一行 + scrape 配置（留档不在本批做）。
- trace 面（跨服务追踪/OTLP 导出）未做——PRODUCTION_GAP #3 的另一半，
  当前单机形态收益低。
- JSONL 轮转缺省 10 MB×5 份是拍定值（无生产流量校准依据）；真实流量后按
  磁盘预算与回放窗口需求调整。
- 任务终态分布的常驻窗口口径随 ASK-9 上限（200）截断——全生命周期分布
  需读盘聚合（刻意不做：/metrics 是高频抓取面，读盘聚合不该发生在抓取路径）。
