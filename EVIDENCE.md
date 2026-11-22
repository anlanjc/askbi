# AskBI EVIDENCE —— 证据链首页（面试时直接打开本文件）

> 六节结构：我做了什么/没做什么 → 关键决策 → 真实 bug → 评测表 → 复现命令 → 已知边界。
> 所有数字来自实际运行输出（evidence/ 归档），mock 与 real 严格分开标注。更新：2026-10-28/29 跨夜窗口。

## 1. 我做了什么 / 没做什么

**做了**：多 Agent ChatBI 全链路（LangGraph 7 节点状态机、NL→DSL→SQL 白名单编译器、DuckDB 只读沙箱、QA 数值质检闭环、行级权限、MCP stdio server、FastAPI SSE）；2026-10-28/29 补齐工程证据链：可靠性层（LLMError+指数退避+四节点降级）、故障注入 6 场景压测归因、压测矩阵与缓存性能 bug 修复、116 条分层评测集（构建期自检）、多轮对话评测（30 条 64 轮）、PROFILE 功能档位、净销售额口径治理、本证据链；2026-11-05 补齐：**HTTP 全栈压测双口径**（uvicorn 真进程 SSE 全链 vs 进程内，evidence/load_test_http.md）与**管理面审计日志**（谁在何时通过什么改了什么，变更与审计同窗口落盘、审计失败变更回滚，app/audit.py + /api/admin/* 四端点）。

**演示资产（10-29，界面可看可点）**：六帧真实浏览器截图（[docs/screenshots/](docs/screenshots/)，README 顶部嵌入）——首答 Vega 图表+数据表 / 复问 ⚡ 缓存命中徽章 / SQL 全文+口径逐字溯源 / 行级权限三角色 7·1·2 行对比（同题 boss/south/north）；答案卡一键「⬇ 导出 CSV」全链路落地（`app/export.py` 标准库 csv 零依赖：BOM 元信息段+SQL+数据表，Excel 直开；`/api/export?task_id=` 端点 RFC 5987 中文文件名，前端优先服务端/失败降级前端同构格式；9 项单测含注入转义 roundtrip 与 API 集成 404/409，真服务端到端实测 200）；零 key 一键演示复验全通：`scripts/demo.py`（5 问）+ `scripts/demo_full.py`（四场景）输出归档 [evidence/demo_smoke_ab4.txt](evidence/demo_smoke_ab4.txt) / [demo_full_ab4.txt](evidence/demo_full_ab4.txt)，真实答案导出样例 [export_csv_sample_ab4.csv](evidence/export_csv_sample_ab4.csv)；web 深链 `?q=&role=` 支持直达演示帧（截图与分享同一条路）。截图方法注记：SSE 流式页面 Edge `--headless --screenshot` 的 virtual-time-budget/--timeout 均截不到最终异步态，改用浏览器自动化等待答案卡 DOM 出现后截帧，并以服务重启清缓存区分首答与缓存命中帧——两次渲染均为 mock 服务真实响应，无摆拍。

**没做（诚实边界）**：未上生产（无真实 DAU/QPS，压测是 mock+模拟延迟形态）；数据是固定种子合成（10.4 万订单/19.8 万明细/24 个月，注入了可归因的业务故事）——合成是**评测可复现**的设计选择，真实企业接入时换 generator 即可，schema/口径/权限层按真实 BI 场景设计；开发过程 AI 辅助（Claude Code/GLM），所有权策略：理解密度+原创扩展背书，不虚构手写叙事。

## 2. 四个关键决策

1. **为什么不直接 NL2SQL**：LLM 只产出白名单约束的 DSL（枚举校验），物理 SQL 由编译器渲染——注入/幻觉表名在编译期不可达；DSL 可 diff 可单测，行级权限/LIMIT 策略编译期统一注入。
2. **为什么 QA 闭环值得做**：反向消融实证（no_qa 单跑 real 口径，v1 33 条；v2 116 条同口径消融为 94.8%→93.1%、100%→95.5%，见 §4）——准确率 100%→93.9%、叙述数值一致率 100%→90.9%（ASK-12 勘误：原把同一跑的两个指标错标成「关叙述/关质检」两次消融，消融 runner 实无「关叙述」臂）。
3. **为什么缓存默认关 + PROFILE 档位**：实验功能保守上线（零行为变化可回滚），PROFILE=full 一键演示——压测同时证明缓存修复后 +12% 吞吐，档位与证据互相背书。
4. **为什么语义层做成可注册数据源（AB-3，11-05 扩展到第三源）**：语义层（维度/指标/取值白名单/NL 词表）从模块级常量升级为 DatasetSpec 注册表——数据集 B（线下连锁咖啡，tickets/ticket_lines）与数据集 C（B2B SaaS 订阅，invoices/invoice_lines，11-05）物理表结构完全不同，**上层零改动**（图/节点/QA/评测/MCP 无一行 if dataset）；DEFAULT_SPEC 引用原常量对象 + 全部新参数带默认值，95 项存量测试零改动全绿、v1/v2 mock 100% 重跑作回归裁判。三源三套物理模型证明编译器只依赖 spec 声明。"支持多数据源接入"从口号变成可复现实证。ADR：docs/registry_adr.md。

## 3. 三个真实 bug（含复现与修复）

1. **缓存负收益（压测发现，10-28）**：开启缓存吞吐 -30%（69.3 vs 110.8 QPS @50 并发）。定位：`data_version` 每次 get 新开 DuckDB 连接跑 4 个聚合扫描，版本探测比被缓存查询还贵。修复：版本号 30s 记忆化（错误方向仍是误失效）。修复后 124.0 vs 110.8（**+12%**），P50 300 vs 341ms。回归：`tests/test_cache.py::test_version_probe_memoized_within_window`。
2. **LLM 不可用会 500（故障注入发现，10-28）**：任一节点 LLM 调用失败直接炸穿图。修复：客户端指数退避重试（429/5xx/超时×3）+ 四节点各自降级语义（澄清放行/生成拒答/叙述留空/质检回退确定性）。故障注入 6 场景 60 次注入零崩溃（evidence/fault_injection.md）。
3. **系统代理半死导致 API 全断（评测冒烟发现，10-29）**：httpx 连 DashScope 全部 WinError 10054 而 curl 正常。诊断链：手工 TLS 通 → 排除网络/DNS/TLS/ALPN → 跟踪 socket 发现连接目标是 **127.0.0.1:65533（系统代理）** → 代理对该域名转发损坏 → `NO_PROXY=dashscope.aliyuncs.com` 绕过后 401 直达。教训：connect 失败先查代理再查网络。

## 4. 评测表（分层口径）

| 层 | 集合 | 数字 | 说明 |
|---|---|---|---|
| smoke 回归 | v1 33 条 | mock 100% / real 100%（10-26 口径） | 回归集不是 benchmark |
| full 分层 | v2 116 条（80 query/12 归因/12 澄清/12 拒答，13 条 holdout） | mock **100%**（10-28） | 金标由 compile_sql 生成，构建期自检 mock 可答性 |
| full real | v2 116 条 | **94.8%**（110/116，数值一致率 100%）；分类别 query 79/80 · drill 12/12 · clarify 12/12 · refusal 7/12 | 10-29，成本 560,550 token ≈ ¥1.7 |
| 校准迭代 | refusal/clarify 子集 | clarifier prompt 增补 4 类 refuse 规则（**只用 main split 失败信号**）→ 两子集 **12/12 + 12/12** | holdout 不参与调参 |
| holdout 盲测 | 13 条 | run1 84.6% / run2 **100%**（失败均为 drill 类运行间波动，主跑同题全 ✓） | 真实口径 ≈92.3%±波动 |
| **no_qa 消融（real）** | v2 116 条 | **93.1%**：drill **5/12=42%**（vs 主跑 12/12）——**QA 修订循环在 drill 类价值 +58pp**；叙述数值一致率 100%→95.5%；refusal/clarify 校准后无 QA 也 12/12 | 成本 544,462 token；v2-078 失败经 trace 定位=**维度顺序漂移**（非语义错）→ 判分已修为列序无关 |
| 多轮 | 30 条 64 轮 | mock **100%**（**[1B6] 已批回改**：主人批准 3 条 stale 期望回改——fu04"换成搜索呢"clarify→answer（搜索已入 channel 词表，金标=解析器探针现行 compile_sql 输出）、fu05"换成电商呢"refusal→clarify（现行保守反问）、fu06"那华北呢"clarify→answer（全国退出实体表后守卫不触发，金标=region='华北' L1）；逐条注明回改原因，全量复跑 **30/30** 缓存命中 4；历史漂移注记 11-18 [1B4-AB] 保留：3 条系 ab20e62 词表收敛后未全量重跑，已用原版 runner 复现隔离证明非当批引入）；real **24/30 条目、57/64 轮=89.1%**（10-29，221,065 token）：**机制场景全绿**——指代消解 16/17+时间追问 6/6+组合 3/3+缓存复问 10/10（命中 4/4）+澄清流 4/4+行级权限多轮 6/6+无上下文 1/1；失败 7 轮全在**边界探针**（fallback/词表边界/多实体守卫——mock 期望编码 mock 的保守规则，真实模型边界判断不同，属预期差异非机制缺陷） | evidence/multiturn_report_real.md |
| **多轮长对话（[1B4-AB] 任务四，11-18）** | 20 组 × 4-6 轮 = **95 轮**（multiturn_deep.jsonl） | mock **100%**（条目全对 20/20、轮次 95/95、缓存命中轮 3，evidence/multiturn_deep_report.md）；覆盖 跨轮指代消解（实体链式换血 5 组）/口径约束保持（骨架继承 4 组）/澄清后钻取（挂起→恢复→同 thread 归因 3 组）/中途换话题回指（回指不可达→保守回退可观测 4 组）+角色×拒答×澄清混合长流 4 组 | 金标由 compile_sql(role) 生成（scripts/build_multiturn_deep.py 构建期自检：逐轮模拟 runner resolve 接线后 mock 重答比对+verdict 实判+from_cache 指纹钉死）；判分复用 judge_query；**评测驱动修复 1 真缺陷**：run_multiturn_eval 挂起轮 payload 曾漏传 depth 键，thread 的 depth 通道被首轮路由冻结（澄清恢复后再问"为什么…"恒走轻量链路无叙述/QA）——与 API 每请求显式带 depth 同构当日修 |
| **多数据源 B（AB-3）** | B 集 26 条（18 query/3 归因/2 澄清/3 拒答，咖啡域） | mock **100%**（26/26，DATASET=coffee 全链路落 B 库）；金标由 compile_sql(spec=coffee) 生成+构建期自检 | 语义层解耦实证；同问题多源 SQL/结果不同、缓存互不命中 |
| **多数据源 C（11-05）** | C 集 26 条（18 query/3 归因/2 澄清/3 拒答，B2B SaaS 订阅域） | mock **100%**（26/26，DATASET=saas 全链路落 C 库，data/askbi_c.duckdb ~1.5 万账单）；金标由 compile_sql(spec=saas) 生成+构建期自检——**自检真抓出 1 条**：tier 词表"档位"首词命中顺序导致"各套餐档位"混入 plan 维，长词前置修复 | 三源三套物理模型（订单/小票/账单）证编译器只依赖 spec；drill 分解维度随 spec.drill_dims |
| **评测 v3 扩容（[1B4-AB] 任务一，11-17）** | v3 300 条（148 冻结逐字保留 + 新增 152：96 query/19 归因/19 澄清/18 拒答，配比实读 v2_140 分布取整） | mock **100%**（300/300 首跑，`--dataset v3` 具名别名）；冻结旧集回归复现 v1 33/33 · v2_140 148/148 · B 26/26 · C 26/26 均 100% | 金标由 compile_sql 生成；构建期自检升级三重（query mock 重答 LIMIT 剥离口径防并列截断翻转 + clarify/refusal clarifier 实判 + drill 解析+heavy 路由断言）；探针-定稿修正 4 类措辞/口径问题（详见提交 askbi-11），冻结评测集文件 md5 批前后零变化 |
| **多数据源 D hotel（[1B4-AB] 任务二，11-17）** | D 集 26 条（18 query/3 归因/2 澄清/3 拒答，连锁酒店酒旅域） | mock **100%**（26/26，DATASET=hotel 全链路落 D 库，data/askbi_d.duckdb ~1.2 万预订单/住宿行）；金标由 compile_sql(spec=hotel) 生成+构建期自检（LIMIT 剥离口径+drill heavy 断言+clarifier 实判） | 四源四套物理模型（订单/小票/账单/**预订单+住宿行按间夜计量**）证编译器只依赖 spec；few-shot 样例按 spec 标签隔离复用 AB-3 机制（seed +8 条 hotel 标签，tests/test_rag_isolation.py 9 项双向守门） |
| 故障注入 | 6 场景 ×10 | 零崩溃，全部诚实降级 | evidence/fault_injection.md |
| 压测（进程内） | 12 点位矩阵 | 编排上限 110-124 QPS；300ms 模拟延迟下 P50≈1.2s≈4×LLM（10-28 存档，11-05 同日复测 ±4% 内复现） | evidence/load_test.md |
| **压测（HTTP 全栈双口径）** | 22 点位（进程内 vs uvicorn 真进程 SSE 全链，11-05） | c=1 差值法附加开销 **5.1ms**（框架地板 3.9ms + SSE 净附加 ≈1.2ms）；delay=300ms 下 HTTP≈进程内 **0.92~0.97×**（瓶颈=LLM 串行调用，框架被摊薄）；delay=0 高并发 0.53× 系**共址 CPU 争抢伪影**（诚实标注）；缓存收益随瓶颈位置变化（c=1 +36% / 高并发 +3~4%） | evidence/load_test_http.md |

pytest：**516 项全绿**（11-19 [1B5] 实测；**测试数单一出处=本行**，README badge/项目结构节与这里同步刷新。ASK-14 勘误（评审 3.0）：此数曾停在 137/268，连续批次修复未刷数——现改为实跑滚动口径，各批次终态留档见 §7/§8/§9。最新增量 = S9-OPT2 两文件 +14（曾未刷数，本行一并清账）+ AB 车道查询单飞批 +7 + 评审 4.0 批回归 +18（ASKBI-1/2/3/4/6 各一问题一批：3+8+2+2+3，tests/test_llm_client.py 等四件新建）+ 评审 4.0 P2 独立复核批 +6（ASKBI-7/8/9/10 各一问题一批：2+1+1+2）+ [1B4-AB] 批 +53（任务二 hotel 注册表/隔离/全链路 12：tests/test_hotel_dataset.py 新建 10+tests/test_rag_isolation.py 扩 2；任务三红队 round 2 41：tests/test_redteam2.py 新建）+ [1B5] 批 +150（AST 白名单守卫 tests/test_guard_ast.py 63 + 红队 round 3 tests/test_redteam3.py 74 + 指代词表 spec 化 tests/test_followup_vocab_spec.py 13）。历史快照（137/268）保留在对应批次终态行不回写。金标生成：`scripts/build_dataset_v2.py` / `scripts/build_dataset_b.py` / `scripts/build_dataset_c.py` / `scripts/build_dataset_v3_300.py` / `scripts/build_dataset_d.py` / `scripts/build_multiturn_deep.py`（可重建/自检）。

## 5. 复现命令

```bash
# 安装（无 key 可跑全链路）
pip install -r requirements.txt
python scripts/gen_data.py                 # 种子 42，确定性重建 DuckDB

# 测试与评测
python -m pytest -q                        # 516 项（测试数单一出处=本文件 §4）
LLM_PROVIDER=mock python scripts/run_eval.py                          # v1 smoke 33
LLM_PROVIDER=mock python scripts/run_eval.py --dataset eval/dataset_v2.json   # v2 116
LLM_PROVIDER=mock python scripts/run_eval.py --dataset eval/dataset_v2.json --split holdout
LLM_PROVIDER=mock python scripts/run_eval.py --dataset v3               # v3 扩容 300（[1B4-AB]，具名别名）
python scripts/build_dataset_v2.py --check   # 金标自检（可重建评测集）
python scripts/run_multiturn_eval.py         # 多轮 30 条（PROFILE=full 内部处理）
python scripts/fault_inject.py --n 10        # 故障注入 → evidence/fault_injection.md
python scripts/load_test.py                  # 压测矩阵（进程内）→ evidence/load_test.md
python scripts/load_test_http.py             # HTTP 全栈双口径（uvicorn 真进程）→ evidence/load_test_http.md
python scripts/demo_full.py                  # PROFILE=full 四场景演示

# 管理面（审计日志：谁在何时通过什么改了什么，app/audit.py）
curl -X POST http://127.0.0.1:8000/api/admin/tasks/clear   # 任务清除（JSONL 归档改名可回放）
curl -X POST http://127.0.0.1:8000/api/admin/cache/clear   # 缓存清空
curl -X POST http://127.0.0.1:8000/api/admin/config -H "Content-Type: application/json" -d "{\"cache_enabled\": true}"   # 运行期开关 from→to
curl http://127.0.0.1:8000/api/admin/audit                 # 审计只读查询（最新在前）
# ADMIN_TOKEN 配置后所有 /api/admin/* 须带 X-Admin-Token 头（常量时间比较）

# 第二数据源（AB-3：线下连锁咖啡，DATASET 环境变量切换，默认 ecommerce）
python scripts/gen_data_b.py                 # 生成 B 库（~5 万行，种子 42，双业务故事可归因）
DATASET=coffee LLM_PROVIDER=mock python scripts/run_eval.py --dataset eval/dataset_b.json   # B 集 26 条
python scripts/build_dataset_b.py --check    # B 金标自检（compile_sql(spec=coffee) 同源）

# 第三数据源（11-05：B2B SaaS 订阅，同 DATASET 机制）
python scripts/gen_data_c.py                 # 生成 C 库（~1.5 万账单明细，种子 42，三业务故事可归因）
DATASET=saas LLM_PROVIDER=mock python scripts/run_eval.py --dataset eval/dataset_c.json     # C 集 26 条
python scripts/build_dataset_c.py --check    # C 金标自检（compile_sql(spec=saas) 同源）

# 第四数据源（[1B4-AB] 任务二：连锁酒店酒旅，同 DATASET 机制）
python scripts/gen_data_d.py                 # 生成 D 库（~1.2 万预订单/住宿行，种子 42，三业务故事可归因）
DATASET=hotel LLM_PROVIDER=mock python scripts/run_eval.py --dataset eval/dataset_d.json    # D 集 26 条
python scripts/build_dataset_d.py --check    # D 金标自检（compile_sql(spec=hotel) 同源）

# 真模型（需 DashScope key 于 .env；系统代理半死时先 NO_PROXY）
LLM_PROVIDER=openai_compatible python scripts/run_eval.py --dataset eval/dataset_v2.json
```

## 6. 已知边界与下一步

- 评测是 mock 可判定集（措辞对齐解析器词表），真实模型泛化上限由 real 报告的失败明细界定；holdout 13 条不参与调参。
- 多轮 followup 的渠道词表已收敛到 DIMENSION_VALUES 单一来源；"换成 X 渠道"重复后缀 bug 已修复（AB-2 评审发现）。
- clarify_suspend 需 API 层 thread_id/resume（图内 run_ask 不挂起）——多轮评测脚本按此适配（ADR 见 docs/multiturn_adr.md）。
- 第二/第三/第四数据源适配器已落地（registry_adr.md）：B/C/D 数据集共享全局 ROLE_SCOPES（同一大区划分）；RAG 样例库已按数据集隔离（S9-OPT2/3b2becd 落地：seed 条目带 spec 标签，get_example_store(dataset) 只装载同标签样例，跨源 few-shot 不再串扰，tests/test_rag_isolation.py 9 项金标守门——[1B4-AB] 第四源 hotel 双向覆盖扩充）；多轮指代消解词表已随激活 spec 走（[1B5] 收口，registry_adr.md §7 同步勘误）：context.py 每次现算 `get_spec().dimension_values ∩ dimensions`（与 schema_prompt 取值域展示同构，剔除路由值"全国"）——切 DATASET=coffee/saas/hotel 后跨源实体随对应词表消解，跨源隔离双向；默认 ecommerce 推导结果与旧硬编码逐项相同（改动前快照守门 + 字节级输出钉死，followup 30 条冻结集与 multiturn_deep 95 轮语义零变化）；region 七大区系组织级概念四源共享（ADR 口径）。通用后缀词（店型/档位）未随 spec 扩展——裸实体形态可消解，后缀形态为遗留边界。守门：tests/test_followup_vocab_spec.py 13 项。
- 管理面审计日志（11-05）："同事务"语义由 JSONL 翻译实现——变更与审计同锁窗口落盘、审计写失败变更回滚（app/audit.py 模块头有完整推导）；任务清除的归档改名假定单 worker 部署口径，多 worker 管理面属 PRODUCTION_GAP；ADMIN_TOKEN 留空=开放但全审计（与 api_key 同哲学）。
- HTTP 全栈压测（11-05）：客户端与 uvicorn 同机共址，delay=0 高并发点位 QPS 受 CPU 争抢压制（0.53×），**不当服务端容量上限使用**；delay=300ms（真实形态近似）下 0.92~0.97× 才是部署参考口径。
- 下一步：200+ 条评测集（v3 300 条已落地，[1B4-AB] 任务一）、真实部署与灰度。

## 7. 安全纵深批次（AB-HR，2026-11-09，任务卡 HANDOFF_askbi-hardening.md）

四任务四提交（ead5667→0221df3），红线自查：全程 mock、冻结口径逐字复现、冻结评测集文件 md5 零改动、.env 零改动、未 push。

- **T1 红队攻击面套件**（ead5667）：`tests/test_redteam.py` 93 测试项 + `evidence/redteam_report.md`（47 SQL 注入 + 24 行级权限绕过 + 12 提示注入 payload 逐条行为判定 + 12 XSS sink 静态钉死）。发现并修复 2 真缺陷：①沙箱黑名单缺 `*_scan` 文件读取函数家族（parquet_scan 等曾穿 guard，只剩 enable_external_access=False 单层防御）→ 补齐恢复双层纵深；②前端 renderAnswer 分支漏 esc()（refusal 消息可携带 LLM 原始字段名——校验错误回显，真模型下二阶注入链）→ 按 ASK-5 原则补齐。观察项 2 条如实记录（OrderBy.metric 无校验但物理不可达 SQL——不变量钉死；duckdb_functions 自省低危接受）。
- **T2 thread 属主隔离**（a9c458d）：`OWNER_CHECK_ENABLED` 开关（默认关=存量零变化），开启后 X-Owner-Token→SHA-256 绑定任务与 thread（内存注册表，与 checkpointer 同生命周期，setdefault 防绑定劫持），resume/明细/反馈/导出/列表过滤全路径校验，非属主 403 fail-closed；设计记录 docs/owner_isolation_adr.md（含被否方案），PRODUCTION_GAP 2b 落地注记。
- **T3 ruff 存量清零**（a6b5dd1）：118→0（规则扩张后实际量，超 S2 注记的 ~30）；手工项逐处核运行时等价性；B017 收窄暴露 test_engine_blocks_external_access 名实不符（旧载荷实际测的是 guard 层非引擎墙）→ 改直连引擎真墙测试；顺带补同族漏词 read_parquet。
- **T4 评测扩容**（0221df3）：`eval/dataset_v2_140.json` = 冻结 116 条逐字保留 + 新增 32 条（query 13/drill 6/clarify 7/refusal 6，batch 字段标注）；金标一律 compile_sql 生成；构建期自检（scripts/build_dataset_v2_140.py）一次通过。评测驱动修复 2 真缺陷：①router heavy 正则漏「归因」（route_reason 文案与实现不同源，误入 light 跳过叙述与质检）；②runner drill 判分裸 and 链在空叙述答案上短路成 str 致聚合崩溃（抽 judge_item 显式 bool 化）。回归 tests/test_eval_runner.py 6 项。

**终态（0221df3 后复测）**：pytest **257 绿**（基线 146 + 红队 94 + 属主 11 + 评测回归 6）；ruff 全绿；mock 评测五套全 100%——v1 33/33、冻结 v2 116/116、扩容 v2_140 **148/148**、B 集 26/26（DATASET=coffee）、C 集 26/26（DATASET=saas）；冻结评测集五文件 md5 与批次前逐一相同。

**险情如实记录**：T4 期间因 .env 默认 provider=openai_compatible，两次评测启动误触真模型链路（请求挂系统代理层未完成、无 item 完成、即杀）——可能产生少量真模型调用花费（上限≈单次全量评测的 ¥2 级别，很可能近零），账单以百炼/DeepSeek 后台为准；此后所有评测与脚本显式 `LLM_PROVIDER=mock`。

## 8. 评审 3.0 修复批（S9-ASKFIX，2026-11-11）

三条 P2（interview/reviews/review_report_3.md §2.7，askbi 仓）一问题一 commit，先红后绿，全程 mock、不碰冻结评测集与冻结口径数字：

- **ASK-13**（2b2fd91，AB-HR2 特性缺口收口）：属主校验从 resume 扩展到非 resume 写路径——非属主对已绑定 thread 发新问题 403（原 setdefault 只防"改属主"，不防"用别人的 thread 跑图"顶掉受害者挂起中的澄清状态）；`OWNER_CHECK_ENABLED` 语义保持（默认关=存量行为逐字零变化，存量断言零改动）。回归 2 项：跨属主新问题 403+受害者 resume 完整性（修复前实测红：bob 200 跑图）、属主本人重问放行。ADR 校验面表格"—"同步改为 403。
- **ASK-15**（3ded431，纵深收口）：沙箱黑名单通配化——`read_\w+|sniff_\w+|parquet_\w+|\w*_scan` + 显式 `st_read`。三代排查实锤（duckdb 2.0.0 全量 105 个表函数逐个过 guard 探查）：修复前漏网 30 个，文件读取族含评审通配建议（`read_\w+`+`*_scan`）仍收不掉的 **parquet_metadata/parquet_schema/parquet_*_metadata**（同样打开 parquet 文件）；修复后放行 75 个均为元数据/内存对象/数据生成器类，无文件读取面；demo schema 无同形命名表列，编译器产物零误伤。`test_fixed_file_scan_family_now_rejected_by_guard` 参数表 +9（评审点名的 read_json_auto/read_ndjson/sniff_csv 修复前实测红）。
- **ASK-14**（本 commit）：README badge/项目结构节 + 本文件 §4/§5 测试数刷到实跑数，并注明**单一出处=本文件 §4**（137 停留跨两修复批未刷数，评审 3.0 ASK-14）。

**终态（3ded431 后实跑）**：pytest **268 绿**（AB-HR 终态 257 + ASK-13 属主回归 2 + ASK-15 沙箱同族参数 9）；ruff 全绿；eval/ 与评测脚本本批零改动。

## 9. 查询单飞批（AB 车道，2026-11-16）

任务卡（1B3-AB 车道，独占 askbi）候选定案：①"缓存并发击穿防护（singleflight）"采纳；②"审计日志查询端点"实读发现**已存在**（`GET /api/admin/audit`，app/api/main.py + AuditLog.list，T2 已落地）→ 按卡换项不重复做。

- **singleflight 三原语**（app/cache.py：`claim_flight/publish_flight/fail_flight`）：同 key 并发未命中只放一个 leader 执行，等待者共享 leader 结果（计 `singleflight_coalesced`）；等待上界 `cache_flight_wait_seconds`（默认 5s，config.py 新增字段）超时 fail-open 自行执行（计 `singleflight_timeouts`）——**单飞是优化，绝不成为可用性风险**；leader 执行失败 `fail_flight` 拆 flight 唤醒等待者重新竞选接棒，执行责任不丢。设计全文 docs/cache_adr.md §8（含被否方案：get_or_load 一体化会丢 Sandbox 超时 interrupt 语义；asyncio 原语会撕裂同步 API）。
- **executor 接线**（app/agents/nodes.py）：快慢路径 claim 都走 to_thread，执行留在事件循环原位（Sandbox 超时 interrupt 语义不迁移）；leader 成功 publish/失败 fail；`cache_hit` 事件 data 新增 `shared` 标记单飞共享（SSE 契约只加字段不加类型，前端零改动）。禁用态 claim 恒 leader、不起 flight、不计数——CACHE_ENABLED 默认关的零漂移原则不变。
- **回归 7 项**（tests/test_cache.py 18→25，TDD 先红后绿）：单测 6（leader 竞选+等待者共享、超时 fail-open、失败重竞选恰一名接棒、快路径命中、禁用态零 flight、等待上界默认取自 settings）+ e2e 1（mock 全图两路并发同问：修复前实测红 calls==2 两路都执行沙箱；修复后沙箱只执行一次、第二路 from_cache=true + cache_hit(shared=true)）。

**终态（本批提交实跑）**：pytest **289 绿**（HEAD 实收 282 + 本批 7；§4 的 268 为陈旧口径漂移，ASKBI-5 清账收口）；ruff 全绿；mock 评测五套 100%——v1 33/33、v2 116/116、v2_140 **148/148**、B 集 26/26（DATASET=coffee）、C 集 26/26（DATASET=saas）；冻结评测集 md5 批前后逐一相同。

## 10. [1B4] W2 车道批（[1B4-AB]，2026-11-17/18，四任务串行）

基线 HEAD=8da9d48（313 绿 + ruff 清），一任务一提交（askbi-11 起），全程显式 `LLM_PROVIDER=mock`、未 push、冻结评测集旧文件零字节改动（md5 批前后逐一相同）、路径限定 add。

- **任务一 评测 v3 扩容 148→300**（askbi-11，97aeea6）：`eval/dataset_v3_300.json` = 冻结 v2_140 148 条逐 dict 相等保留 + 新增 152 条（ids v3-149..v3-300，batch=1B4-AB-v3-expansion），配比实读现有分布定（v2_140 query 62.8%/drill 12.2%/clarify 12.8%/refusal 12.2% → 新增 96/19/19/18）；`scripts/build_dataset_v3_300.py` 金标一律 compile_sql 生成 + 构建期自检升级三重（①query mock 重答同库比对改 **LIMIT 剥离口径**——分组行数 > LIMIT 时截断在并列值边界执行间非确定，同 SQL 跑两次尾行都可能翻，实测复现后才改；②clarify/refusal 用 mock clarifier 实判 verdict；③drill 断言解析合法 + heavy 路由——drill 判分依赖 full 链路）；runner `--dataset` 支持具名别名 v1/v2/v2_140/v3/b/c（未命中按路径处理，向后兼容）。**首跑 300/300=100%**；探针-定稿修正 4 类问题（按已验证句式修期望不修码）：『全部时间内各渠道退货率』值提取把"间内"当渠道值 /『下个季度』≠拒答关键词『下季度』/ 省份×渠道=110、城市×品类=138 超 LIMIT 100 截断边界 → 换 ≤100 组的维度组合 / 多维金标 dims 顺序对齐解析器 dim_keywords 遍历序。回归复现：v1 33/33、v2_140 148/148、B 26/26、C 26/26 均 100%（再生报告已还原保持树净）。
- **任务二 第四数据源 hotel（连锁酒店酒旅）**（askbi-12）：领域选型实读三既有源 spec 结构后取**语义距离最大**的酒旅域——电商订单行/咖啡小票行/SaaS 账单行都按"件/席位"计量，hotel 按**"间夜"计量**（房间数×晚数），且带可空宾客登记（coffee member_id 形态的第四种事实形态）。`app/data/dataset_d.py`（HOTEL_SPEC：7 指标含 ADR/间夜数/入住宾客数 + hotel_type/room_type 维度白名单）+ `app/data/generator_d.py`（60 酒店 × 24 个月 ~1.2 万预订单/1.3 万住宿行，≥30 行远超；三业务故事：度假占比逐月上升/旅行社渠道毛利率系统性低于直销（渠道价 0.88）/暑期旺季·国庆放量·冬季淡季）+ `scripts/gen_data_d.py`；registry reset_specs/_ensure_builtins 接线 hotel、config 注释同步。金标 26 条（18/3/2/3 对照 B/C 结构）由 `scripts/build_dataset_d.py` 生成（compile_sql(spec=hotel) + 三重自检，探针一次通过）；DATASET=hotel 跑通 **26/26=100%**（eval/report_mock_dataset_d.md）。few-shot 样例按 spec 标签隔离复用 AB-3 机制：seed_examples.json 追加 8 条 hotel 标签（既有字节零改动，git diff 仅闭合括号 1 行）；隔离测试扩充 tests/test_rag_isolation.py 7→9 项（hotel 库检索不到他源样例 + 任一既有源检索不到 hotel 样例，双向）；tests/test_hotel_dataset.py 新增 10 项（注册表/编译器标识符/跨源拒编译/mock 词表/缓存指纹隔离/版本探测/全链路 answer+drill）；README 多数据源节四源表+EVIDENCE §4 两行+复现命令同步。
- **任务四 多轮长对话评测**（askbi-14）：`eval/multiturn_deep.jsonl` 20 组 × 4-6 轮 = 95 轮（mock 100%，条目全对 20/20，evidence/multiturn_deep_report.md）。四能力面：①跨轮指代消解 5 组（实体链式换血：region 五轮链/channel/member_level/category 链/跨维度链）②口径约束保持 4 组（骨架继承——换实体不丢指标与时间窗，金标钉住 L6/L12 窗口与净销售额口径延续）③澄清后钻取 3 组（suspend→resume→同 thread 追问归因，含 one-shot 澄清形态）④中途换话题回指 4 组（回指不可达→resolver 保守回退 note 可观测——「回指只看上一轮」是设计边界，金标如实编码该语义而非伪装可达）+角色(south)×拒答×澄清混合长流 4 组。`scripts/build_multiturn_deep.py` 金标一律 compile_sql(role) 生成+构建期自检（逐轮模拟 runner resolve_followup 接线推导有效问题→mock 重答同库比对 LIMIT 剥离口径+LIMIT 行相等；clarify/refusal/suspend verdict 实判；from_cache 轮断言同组早前轮同 DSL 指纹；note_contains/merged_contains 期望与 resolver/clarify_suspend 合并规则逐条核对）。runner `scripts/run_multiturn_eval.py` 扩展 --dataset/--out（缺省 30 条口径逐字向后兼容），判分复用 judge_query 零修改。**评测驱动修复 1 真缺陷（当日修，随本笔提交）**：挂起条目非 resume 轮 payload 曾漏传 depth 键（API 每请求显式带 depth）——thread 的 depth 通道保留首轮路由值，澄清恢复后同 thread 再问"为什么…"被冻结在轻量链路（叙述/QA 永不产出）；深评探针撞出后按 API 同构补 `depth: ""` 当日修，回归深评 100%+既有 30 条口径不回归。诚实登记：既有 followup 30 条冻结集实测 27/30（3 条 stale 期望系 ab20e62 词表收敛后未全量重跑，基线即如此——已用原版 runner 复现隔离，冻结集零字节不回改，逐条归因见 §4 多轮行漂移注记）。

## 11. [1B5] 车道批（2026-11-19，AST 白名单沙箱 + 指代词表单一来源）

基线 HEAD=fe16c08（366 绿 + ruff 清），主会话统一分组提交，全程显式 `LLM_PROVIDER=mock`、未 push、冻结评测集旧文件零字节改动、路径限定 add。

- **任务一 SQL 守卫升级 sqlglot AST 白名单 + 红队 round 3**（[1B5-AB] 主车道）：guard() 从三代关键词黑名单修补（AB-HR1 parquet_scan→ASK-15 通配化）结构性升级为解析级白名单四层纵深——①**解析层** sqlglot 30.33 duckdb 方言，ParseError/多语句拒绝；②**AST 白名单层**三道结构校验：根节点仅 Select/Union/Except/Intersect、全树禁写/DDL/连接节点 28 类（逐类经 sqlglot 解析产物核对，PREPARE/CALL/LOAD 退化为 Command 同入禁）、**函数白名单 141 键**（编译器产物全集探针+duckdb 安全函数 6 形状自动推导；read_*/sniff_*/parquet_*/\w*_scan/glob/st_read/write 系/url 系/getenv 一律不在名单，**Anonymous 一律拒绝**=未来新同族不依赖名单更新 fail-closed）、**表引用白名单**（registry.spec_for_db 按库路径反查 spec——"在哪个库上执行就用哪个 spec 的表集合"；∪ 本查询 CTE 名；duckdb 元数据表全仓零使用故收紧不放行；duckdb `FROM '文件路径'` 字面量读文件被表白名单拒绝专项钉住）；③掩码列守卫原语义；④旧关键词黑名单保留为第 4 层（防方言解析盲区纵深不拆墙）。ASK-15 时代 query_table/query "放行但受全文扫描"混合口径收紧为明确拒绝（fail-closed）。**兼容性实证：四数据源 810 条编译产物变体 + 440 条冻结评测集金标 SQL 穿新 guard 零拒绝**；性能 guard 单次 median 1.94ms/p95 2.23ms（测试上界 50ms 留 20 倍余量）、导入期一次性 435ms 不进查询路径。tests/test_guard_ast.py 63 项（四源真实编译产物穿 guard 非手写 SQL）+ tests/test_redteam3.py 74 项 15 攻击面（CTE 藏写/UNION 包装/函数混淆/嵌套表函数/注释夹带/字符串内外分号/文件字面量 FROM 5 变体/read 系全家桶 21 成员/query_table 封装/元数据表/预编译旁路/pragma-set/generate_series 口径钉/假想未来同族），每条断言被拒且消息指向正确层；test_redteam.py 唯一语义变更加 1 项=黑名单缺口观察项（test_guard_passes_load_extension_but_engine_refuses）被本代结构性闭合改断言 AST 层拒绝（历史口径注释保留）。遗留观察项 4 条如实留档：generate_series 纯内存生成器依赖资源层超时兜底（AST 层不做参数上限防误伤合法月份序列）/掩码列 concat 拆字拼接文本扫描不可见（真实引用必现连续列名，未做 AST 级列分析收益复杂度比低）/引号怪名折叠宽松一档（引擎 CatalogException 兜底非安全面）/sqlglot 方言盲区 Command 双保险。
- **任务二 多轮指代消解词表单一来源（收 §6 边界）**（[1B5-AB] 辅车道）：context.py 删除模块导入期硬编码 `_ENTITY_TYPES/_ENTITY_TO_TYPE`（ecommerce 词表），改每次现算 `get_spec().dimension_values ∩ dimensions`（与 schema_prompt 取值域展示同构，剔除路由值"全国"）——切 DATASET=coffee/saas/hotel 后跨源实体（"那外卖呢/那旗舰版呢/那度假呢"）随对应词表消解，跨源隔离双向；**默认 ecommerce 推导结果与旧硬编码逐项相同**（改动前快照守门+独立程序化对账 vocab/reverse 双 True+字节级输出钉死三重证明），followup 30 条冻结集与 multiturn_deep 95 轮语义零变化；四源 spec 本就自带 dimension_values 故零 spec 改动，取舍=交集规则非全量（ecommerce status 非分组维度不扩词表）/每调用现算不缓存（微秒级，DATASET 切换与测试 replace 变体即时生效）/有意不做 _GENERIC_SUFFIX 按 spec 扩展（店型/档位后缀形态留边界，裸实体形态全源可用）。tests/test_followup_vocab_spec.py 13 项（快照/等价对账/字节级/指纹解耦/跨源隔离）；registry_adr.md §7 同款边界旧文同步勘误。followup 3 条 stale 期望（27/30 历史口径）未顺手修——待主人批准项不动。
- **终态复测（主会话实跑，fe16c08+车道改动后）**：pytest **516 绿**（366+137+13）+ ruff app tests 全清；mock 评测**单轮六套全 100%**（v1 33/v3 300/v2_140 148/B 26/C 26/D 26——报告已还原树净）+ 多轮深评 20/20 条目 95/95 轮缓存命中轮 3（与 [1B4] 口径逐字一致）；多轮 runner `--dataset` 只收路径无具名别名（与单轮 runner 不同，踩坑记录；**[1B6] 已消**：scripts/run_multiturn_eval.py 补 multiturn_deep/followup 具名别名+判分库随 DATASET 接线）。遗留项：真模型口径全留复验窗口（现金审批项）。

## 12. [1B6] 深耕批次（2026-11-20/22，评审 5.0 全链 + 评测大扩容 + followup 回改）

基线 HEAD=fe16c08（516 绿），八笔提交 askbi-16~23（fe16c08→da08fa6），一任务一提交、路径限定 add、全程显式 `LLM_PROVIDER=mock`、冻结评测集除已批回改外零字节。批次全景见工作区 PROGRESS.md [1B6]/[1B7] 节与 interview/reviews/review_report_5.md。

- **评审 5.0 全链（W1）**：两主项目 × 7 视角 = **14 只读切片**（资源生命周期/并发时序/注入守卫纵深/配置部署漂移/口径文档漂移/降级错误路径/**修复对账专项**）→ 归并（73 条原始→60：askbi 7 P1+23 P2 / PC 13 P1+17 P2）→ **P1 全量 20 条+P2 抽样 6 条独立证伪复核（26 条三值 verdict：confirmed 25+rejected 1）**→ review_report_5.md。**证伪机制产出**：AB-12"评测 CI 假绿"P1 被复核员降级（同 workflow eval-gate job 是真门禁——切片断言漏洞被独立复核抓出，GATE-3 同款案例）。**修复对账专项结论**：两仓 30 项历史修复逐个复验零"修复引入真缺陷"（2 条不完整残留 AB-29/AB-30 当批修）。
- **W2 修复轮（askbi-19/20/21，confirmed 10 条全修，TDD 先红后绿）**：①**车道 A（API 并发降级）**：AB-1 singleflight 取消泄漏+等待者线程池占用反转（claim 拆登记/等待两段原语+事件循环内轮询零线程占用+waiters 名额上限 16+BaseException 路径 fail_flight 幂等必调——40 路风暴默认池缩 4 修复前 37 次重执行全超时→修复后恰 1 次执行 coalesced=39）/AB-18 SSE 生成器未启动窗口（_resuming_threads 改 TTL 收回+任务绑定联动释放+属主校验三道防线）/AB-19 缓存版本闸探测异常哨兵 fail-open（对齐 cache_adr"误失效"方向+version_probe_failures 留痕）/AB-6 非 resume 路径 per-thread 互斥泛化（同属主自撞也 409）。②**车道 B（守卫与配置）**：AB-7 注入 DoS 链三层收口（MAX_FILTERS=16+MAX_SQL_BYTES 64KB 入口即拒+guard 入 to_thread 同处超时——4050 条编译产物探针零拒绝）/AB-17 profile 改 Literal fail-fast/AB-29 LIMIT 不变量程序化（新建 app/eval/limit_invariant.py 单边函数，三构建脚本接线 189+85+18 条逐条断言，7 条 top-N 条目实测全边界 strict）。③**车道 C（文档清账）**：AB-23 PRODUCTION_GAP 刷新 313→516/AB-24 PROJECT_BOOK 三处误述边界勘误（复核铁证=仓库自己的 doc-consistency 测试定性过该措辞却漏列此文件）/AB-30 owner_isolation_adr 剩余面补记抢注绑定 DoS。**pytest 516→546（+30）**；ruff 全清；兼容性探针 4050 条编译产物+525 条冻结金标零影响。
- **W3 评测大扩容（askbi-22，三车道）**：①**v4 600 条**（冻结 v3 300 逐 dict 保留+新增 300：双过滤 AND/role 变体金标/显式区间×分组/同题跨源变体 20 条按条目 dataset 字段切源判分/TopN 变体；探针-定稿 2 轮修 2 类期望；四重自检含 limit_invariant 边界 strict）——**首跑 600/600=100%**；runner DATASET_ALIASES 加 v4/d+按条目 dataset 切源判分机制。②**跨源多轮 22 组 99 轮**（run_multiturn_eval.py 金标库接线 judge_db=get_spec().db_abs_path——修 DATASET=coffee 时金标恒在电商库执行的错配；ecommerce 恒等映射零变化守门；--dataset 具名别名消 1B5 踩坑；coffee 8 组/saas 7 组/hotel 7 组实体链全用各源词表）——**三源首跑全 100%**。③**deep 扩容 60 组 307 轮**（冻结 20 组逐字节保留+新增 40 组 212 轮九类新能力面：角色×链交叉/between 窗口继承/双挂起链/缓存指纹边界/拒答后降维/口径保持加深/链式换血加深/mixed_long 7-8 轮/多实体守卫）——**首跑 60/60 条目 100%**。pytest 546→578。
- **W4 followup 3 条 stale 期望回改（askbi-23，主人已批）**：fu04"换成搜索呢"clarify→answer（搜索已入 channel 词表，金标=解析器探针现行 compile_sql 输出）/fu05"换成电商呢"refusal→clarify（现行保守反问）/fu06"那华北呢"clarify→answer（"全国"退出实体表后守卫不触发）——逐条注明回改原因，**全量复跑 30/30 缓存命中 4**（27/30 历史口径清账）。EVIDENCE §4 注记更新（历史漂移注记保留）。
- **诚实登记**：①W7 素材车道题库 part10-12=78 题落盘（interview/ 不入 git）；②11-20 运行时崩溃中断两后台代理（PC 攻坚半成品 8 failed 已回滚干净重启/[1B7] 续做；手册半成重审续写）——后台代理产物落盘前不信任，重启先盘点 git status+pytest 的教训入黑板；③真模型现金窗口 ¥5 已批未跑（[1B7] Phase A 执行）；④特性车道 7 条裁剪留档（时间窗优先保质量收口，[1B7] Phase B 立项）。

## 13. [1B7] 深耕批次（2026-11-22/23，评审 6.0 + 特性五件 + 评测再扩容 + 现金窗口）

基线 HEAD=da08fa6（578 绿），十笔提交 askbi-24~31+2（631b810→f754904 等），全程显式 mock、冻结评测集除已批回改外零字节。全景见 PROGRESS.md [1B7] 节。

- **红队 round 4（askbi-24）**：tests/test_redteam4.py **61 项 8 攻击面**（UNI Unicode 同形字全链路/DEEP 深嵌套/AUDIT JSONL 洪水/CPT checkpointer 生命周期/DISC 真 ASGI 断连三线联动/MCP 工具面契约/FAULT 故障×并发风暴叠加/ESC 掩码列转义）+AB-9 最小修复（_parse_single 增捕 RecursionError→SqlRejected）+非预期发现（RT2 monkeypatch 泄漏全局单例如实披露）。**askbi-25**：followup md5 守门常量同步（W4 回改台账遗漏修复）。
- **B2 特性四件**：①**token 级 LLM 流式**（askbi-26，646 绿）：ChatRequest.stream 默认 False 零变化+TokenStream 聚合壳+deepseek stream=True（usage 末帧回填+POLICY-10 首字节重试边界）+DELTA_SINK ContextVar 旁路+delta 帧契约（严格先于 node_done+拼接一致性钉）+前端打字机；过程修 1 真缺陷（合并迭代器同轮双就绪顺序）。②**what-if 情景模拟**（askbi-27，675 绿）：ScenarioSpec（multiply/percent 同域 (0,10]+MAX_ADJUSTMENTS=4）+compile SELECT 层系数连乘（WHERE 原样=历史数据重算非预测）+编译守门"调整目标≠查询指标→CompileError"+预测拒答优先（6 条边界钉）+指纹 v2。③**admin 面板+多租户**（askbi-28，687 绿）：六页签（任务/审计/开关/字典/成本 by_tenant/清缓存）+TENANT_MAP 声明式映射+两层正交（API-Key=tenant 记账×Owner-Token=owner 权限）——PRODUCTION_GAP 2b"前端接线 token+聚合口径"收口。④**OTel+JSONL 轮转+CI 矩阵**（askbi-29，698 绿）：/metrics（OTel 主路径+Prometheus 自研渲染+降级兜底）+tasks/audit 10MB×5 轮转+流式读（AB-3/AB-5 落地）+CI 加 ruff/v3 check/BCD check/min-accuracy 评测/multiturn/fault_inject+**--min-accuracy**（AB-12 残留收口，默认 None 零变化）；过程修 2 真问题（BaseHTTPMiddleware 扰动 SSE 断连→纯 ASGI/obs 相对 import 静默丢系列）。
- **B3 评测再扩容（askbi-30，714 绿）**：**v5 1000 条**（冻结 v4 600+400 新增：三过滤 AND/过滤×scenario/跨源三连 42 条按条目切源/between×双过滤×分组）+**跨源 40 组 198 轮**（deep_v2 五类能力面移植跨源）——首跑 v5 1000/1000=100%+跨源三源全 100%。**评测资产终态：单轮 v1 33/v2 116/v3 300/v4 600/**v5 1000**/B·C·D 26×3/scenario 13=2139 条+多轮 followup 30 条 64 轮+deep 60 组 307 轮+跨源 40 组 198 轮**。
- **评审 6.0 全链（askbi-31）**：两切片（AB-6a 流式/what-if/tenant 新面+AB-6b OTel/轮转/修复对账 7 笔）9 条发现（2 P1+7 P2）→修复 8 条（跨指标 what-if 静默套错指标→别名识别+CompileError 拒答/clear×轮转跨重启复活→bak 序列归档/_fallback_usage 运算符优先级/修订循环拼接契约例外守卫/显式未来年月拒答/audit list to_thread/轮转字节阈值/四处声明如实化）+留档 1（gauge 标签口径）——**733 绿**。
- **现金窗口（≈¥2-4 ≤¥5）**：v1 real 冒烟 **100%（33/33）**（eval/report_openai_compatible.md，real 口径重新验证）。
