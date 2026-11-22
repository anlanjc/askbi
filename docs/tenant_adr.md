# ADR：多租户收口（tenant_map 声明式映射，2026-11-22）

> 状态：已实现（`TENANT_MAP` 环境变量，默认空 = 单租户模式）。
> 背景：PRODUCTION_GAP 2b / owner_isolation_adr 剩余面——属主隔离（AB-HR2）解决
> "结果分发"的越权读取，但**用量归属**仍是单租户口径：任务不知道"这笔查询是谁家
> 的"，/api/metrics 只有全局聚合，审计不知道管理操作代表哪个租户。本 ADR 补第二块
> 拼图（"正式多租户身份体系、/api/metrics 聚合口径"收口）；per-tenant 配额/账单
> 仍留档 PRODUCTION_GAP（诚实边界，见剩余面）。

## 决策

**声明式 key→tenant 映射，两层正交**：`TENANT_MAP`（settings 层 `tenant_map:
dict[str, str]`，env JSON 形态 `TENANT_MAP='{"sk-a":"tenant-a","sk-b":"tenant-b"}'`）。

- **身份形态（最小实现）**：复用现有 `X-API-Key` 作租户凭证——不做新身份源。
  精确匹配 tenant_map → 该 tenant_id；未出示/未匹配 → 缺省租户 `"default"`
  （未归属流量不丢失，进缺省桶可观测）。tenant_map 非空时其键同为合法 API key
  （api_key 鉴权开启时一并放行——租户 key 即租户凭证；tenant_map 空时判定路径
  逐字不变）。
- **归属面**：
  - 任务级：`TaskStore.create(tenant=...)` → 任务记录 `tenant` 键（单租户模式
    该键不出现，JSONL 逐字节零变化）。
  - 审计级：租户模式下管理操作（task.clear / cache.clear / config.update）的
    detail 附带请求方租户 `detail.tenant`（"谁代表哪个租户做的"）；单租户模式
    detail 零新增键。
  - 聚合面：`/api/metrics?tenant=X` 只聚合该租户任务（响应带 `tenant` 回显，
    未知租户=零任务聚合，不 404——幂等过滤语义）；缺省=全局聚合，形态与单租户
    时代逐字一致，仅当存在租户归属任务时追加 `by_tenant` 分解（admin 面板
    tenant 列的数据源）。**未归属任务只进全局聚合、不进任何租户桶**——诚实口径。

## 两层正交语义（tenant × owner）

| 层 | 凭证 | 管什么 | 端点形态 |
|---|---|---|---|
| tenant | `X-API-Key`（用量归属） | 任务记在谁家账上、metrics 按谁过滤、审计代表谁 | 过滤/归属，不拒绝 |
| owner | `X-Owner-Token`（结果分发） | 谁能读这份答案/events/导出 | 403/401 fail-closed |

- 互相独立可启用：只开 tenant_map → 归属照记、无 owner 键、列表匿名可用；
  只开 OWNER_CHECK_ENABLED → 属主校验照常、任务无租户归属。
- 同租户内属主隔离照常生效：同 `X-API-Key`（同租户）下不同 `X-Owner-Token`
  读他人明细仍 403——tenant 是记账面，不是权限面，**不因同租户放宽属主校验**。
- 管理面豁免不变：/api/admin/* 与 /api/metrics 不做属主校验（admin_token 门禁
  可选 + 全审计，与 owner_isolation_adr 口径一致）。

## 被否方案

1. **请求体带 tenant 字段**——客户端可自报身份，等于没做；租户必须绑定在凭证上。
2. **新身份源（JWT/session）**——单机演示引入完整身份体系是负债；现有 api_key
   就是唯一可信凭证，映射一份声明式表即可讲清机制，部署日只配一个环境变量。
3. **未匹配 key → 403**——会把"部署期还没配全的 key"打成故障；进 default 桶
   保可用性、可观测，运营再收口。
4. **metrics 按租户强制隔离（非本人租户 403）**——metrics 是管理面口径端点
   （成本看板），当前无 per-tenant 调用方鉴权可借用；加 403 是假门禁。诚实留档
   剩余面，不硬凑。

## 剩余面（诚实交底）

- **per-tenant 配额/账单**：无配额中间件、无计费口径——tenant 只是归属标签，
  超量限流/成本分摊仍属 PRODUCTION_GAP 2/6（触发条件表：真实流量出现时）。
- **/api/metrics?tenant=X 无调用方鉴权**：任何人可查任意租户聚合（无敏感内容、
  与全局聚合同信息量，但多租户生产化时应改为"只能查自己的租户 or admin"）。
- **租户身份无撤销/轮换**：tenant_map 是静态声明，改映射需重启（get_settings
  单例）；运行期热更属管理面扩展。
- **未归属流量桶**：default 租户是兜底不是身份——正式化时应要求"无映射 key
  一律拒绝"（配合 api_key 白名单）。

## 测试锚点

`tests/test_tenant.py`（12 项）：settings 解析 ×2 / 解析语义（空 map=单租户、
匹配、未出示/未匹配→default）/ 单租户默认零变化（任务/审计/metrics 三面无新键）/
任务归属含 default 兜底+列表直通 / metrics 过滤+by_tenant 分解 / 未知租户零聚合 /
存储层逐项口径单元（token/feedback/by_node 互不串）/ 审计 detail 含 tenant /
tenant_map 键过 api_key 中间件+未知 key 仍 401 / 中间件默认路径零变化 /
同租户内属主隔离 403 / 只开租户不开属主的独立启用。
