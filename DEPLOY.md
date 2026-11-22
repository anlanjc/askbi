# AskBI 部署手册（公开演示版）

> 目标：把 mock 版公开部署为一个可分享的链接（零 API 成本），用于简历/面试"可现场点开"的证据。
> 真实模型版部署方式相同，只需在平台环境变量里配 key（注意费用与限流）。

## 方案 A：Render（推荐，免费档够用）

> 2026-11-06 实测记录：Blueprint（render.yaml）已备好（本仓库根目录），但 Render 新账号强制绑卡验证（Stripe $1 临时预授权）才允许创建服务——免费档也不例外。有卡的话这是最省事路线：New → Blueprint → 选本仓库 → Apply。

## 方案 A'：本地 + 免费隧道（零绑卡，2026-11-06 定案）

> 背景实测：HF Spaces 2026 起免费档仅 Static（Docker/Gradio 需 PRO $9/月）；localhost.run 匿名隧道已要 SSH key；pinggy/cloudflared 当晚出站不稳。故定案：**演示当天跑一键脚本出临时公网链接**（链接随机、会话结束即断，简历写"在线演示（演示时段可现场拉起）"口径，或附演示 GIF/截图兜底）。
>
> 一键脚本：`bash D:/1/1/1Tasks/tooling/demo_tunnel.sh`——自动起本地服务（PROFILE=full mock 零成本）+ 三级降级隧道（cloudflared → pinggy → localhost.run）+ 公网 health 验证，全日志落 tooling/demo_tunnel.log。

1. 把仓库推到 GitHub（见下方"前置"）。
2. Render 控制台 → New → Web Service → 连接仓库。
3. 配置：
   - Runtime: **Docker**（仓库根有 Dockerfile，自动识别）
   - Instance Type: Free
   - Environment Variables: `LLM_PROVIDER=mock`（默认即 mock，可不填）
4. 部署后拿到 `https://<app>.onrender.com`，打开即是 Web 工作台。
5. 验证：问"上月各品类销售额"→ 出答案卡 + SQL 溯源；开 PROFILE=full 环境变量可演示缓存徽章/多轮。

**注意**：Free 档 15 分钟无流量会休眠，首次唤醒要 30-60 秒——演示前先自己点开一次。

## 方案 B：Railway / Fly.io

- Railway：New Project → Deploy from Repo → 自动识别 Dockerfile；环境变量同上。
- Fly.io：`fly launch`（检测 Dockerfile）→ `fly deploy`。免费额度需绑卡，介意可略过。

## 前置（一次性）

```bash
cd askbi
git remote add origin git@github.com:<user>/askbi.git
git push -u origin main        # 本地已有 15 笔分模块提交，真实时间线
```

## 部署后的证据动作（很重要，部署本身不是目的）

1. 链接写进简历项目行与 README 顶部（`在线演示（mock）`徽章）。
2. 开 **thumbs up/down 反馈**（web 已有 SSE 通道，加两个按钮+一个 JSONL 落盘即可，约 20 行）——收集到的真实使用记录就是"真实用户"证据链起点。
3. 找 5-10 个同学每人问 10 个真问题，按 [PILOT_TEMPLATE.md](PILOT_TEMPLATE.md) 模板记录成功率/失败/主观分——"没有上线"从此变成"有小规模真实使用数据"。

## 环境变量清单（Docker/平台通用）

| 变量 | 默认 | 说明 |
|---|---|---|
| `LLM_PROVIDER` | `mock` | mock 零成本；`openai_compatible` 需配 key |
| `PROFILE` | `conservative` | `full` 一键开缓存/多轮/挂起（演示推荐） |
| `API_KEY` | 空 | 配置后所有 /api 请求需 `X-API-Key` |
| `ADMIN_TOKEN` | 空 | 配置后 /api/admin/* 需 `X-Admin-Token`（留空=开放但全审计） |
| `OWNER_CHECK_ENABLED` | `false` | 属主隔离：开启后任务绑定 `X-Owner-Token`（非属主 403），docs/owner_isolation_adr.md |
| `TENANT_MAP` | 空 | 多租户：api_key→租户 JSON 映射（如 `'{"sk-a":"tenant-a"}'`），任务/审计/metrics 按租户归属，docs/tenant_adr.md |
| `OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL` | - | 真模型三件套（DashScope 兼容模式已验证） |
| `NO_PROXY` | - | 本机系统代理半死时需 `dashscope.aliyuncs.com`（见 EVIDENCE 真 bug #3） |

**管理面板口径**：Web 工作台右上角「管理面板」含任务回放/审计日志/配置开关/数据字典/成本看板五个页签。`X-Admin-Token` 与 `X-Owner-Token` 在面板内填写，**只存浏览器 sessionStorage（前端态，关闭标签页即清空）**——不落盘、不进 cookie、不进 URL；属主校验开启时前端为全部 /api 请求自动带头。运行期可写开关仅三个演示项（POST /api/admin/config，from→to 全程入审计）；OWNER_CHECK_ENABLED / TENANT_MAP 属部署期环境变量（只读展示，无运行期读端点）。
