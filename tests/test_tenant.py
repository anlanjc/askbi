"""多租户收口测试（PRODUCTION_GAP 2b 第二块拼图）：tenant_map 声明式映射。

红线：tenant_map 空（默认）= 单租户模式，任务/审计/metrics 全路径零新增键——
存量行为逐字零变化（675 基线测试零改动全绿是证据）；"关"用例只断言既有契约，
"开"用例全部走 monkeypatch 注入 tenant_map（自动还原，不污染其他测试）。
两层正交语义：tenant（X-API-Key 用量归属）× owner（X-Owner-Token 结果分发）
互不替代——同租户内属主隔离照常生效。
设计记录：docs/tenant_adr.md（含被否方案与剩余面）。
"""

from __future__ import annotations

import hashlib
import json

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request as StarletteRequest

from app.api.main import _resolve_tenant, app
from app.api.task_store import TaskStore
from app.audit import AuditLog
from app.config import Settings, get_settings


@pytest.fixture
def client(db_path):
    return TestClient(app)


@pytest.fixture
def tenant_on(monkeypatch):
    """租户模式（tenant_map 非空）：sk-a→t1、sk-b→t2；sk-global 留给中间件用例。"""
    monkeypatch.setattr(get_settings(), "tenant_map", {"sk-a": "t1", "sk-b": "t2"})


@pytest.fixture
def audit_env(tmp_path, monkeypatch):
    """隔离审计单例（get_audit_log 是会话级单例，落盘指向测试专用临时目录）。"""
    audit = AuditLog(path=tmp_path / "audit.jsonl")
    monkeypatch.setattr("app.audit._AUDIT", audit)
    return audit


@pytest.fixture
def store_env(tmp_path, monkeypatch):
    """隔离任务存储单例（tasks.jsonl 跨 pytest run 持久化——计数断言必须隔离）。"""
    store = TaskStore(path=tmp_path / "tasks.jsonl")
    monkeypatch.setattr("app.api.task_store._STORE", store)
    return store


def _h(api_key: str) -> dict:
    return {"X-API-Key": api_key}


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _final_task_id(text: str) -> str:
    for line in text.splitlines():
        if line.startswith("data: "):
            try:
                frame = json.loads(line[6:])
            except json.JSONDecodeError:
                continue
            if frame.get("type") == "final":
                return frame["task_id"]
    raise AssertionError(f"未收到 final 帧: {text[:200]}")


def _req(headers: dict) -> StarletteRequest:
    scope = {"type": "http",
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
    return StarletteRequest(scope)


# ---------------- 一、映射解析与配置层 ----------------

def test_settings_parse_tenant_map(monkeypatch):
    """settings 层声明式映射：构造参数与 env JSON 两种形态都能解析成 dict。"""
    assert Settings(tenant_map={"sk-a": "t1"}).tenant_map == {"sk-a": "t1"}
    monkeypatch.setenv("TENANT_MAP", '{"sk-a": "t1", "sk-b": "t2"}')
    assert Settings().tenant_map == {"sk-a": "t1", "sk-b": "t2"}


def test_resolve_tenant_semantics(monkeypatch):
    """解析语义：空 map 恒 None（单租户）；非空=精确匹配，未出示/未匹配→default。"""
    monkeypatch.setattr(get_settings(), "tenant_map", {})
    assert _resolve_tenant(_req({})) is None
    assert _resolve_tenant(_req({"X-API-Key": "sk-a"})) is None   # 空模式不认 key

    monkeypatch.setattr(get_settings(), "tenant_map", {"sk-a": "t1"})
    assert _resolve_tenant(_req({"X-API-Key": "sk-a"})) == "t1"
    assert _resolve_tenant(_req({})) == "default"                 # 未出示 → 缺省租户
    assert _resolve_tenant(_req({"X-API-Key": "sk-zzz"})) == "default"  # 未匹配 → 缺省租户


# ---------------- 二、单租户默认零变化 ----------------

def test_disabled_roundtrip_zero_change(client, audit_env):
    """tenant_map 空（默认）：任务记录/审计 detail/metrics 响应零新增键（存量契约）。"""
    r = client.post("/api/ask", json={"question": "上月销售额", "role": "boss"},
                    headers=_h("sk-any"))   # 任意 key：无 map 时既不鉴权也不归属
    assert r.status_code == 200
    tid = _final_task_id(r.text)

    detail = client.get(f"/api/tasks/{tid}")
    assert detail.status_code == 200
    assert "tenant" not in detail.json()             # 任务记录不出现 tenant 键

    assert client.post("/api/admin/config", json={"cache_enabled": True}).status_code == 200
    ev = audit_env.list()[0]
    assert "tenant" not in ev["detail"]              # 审计 detail 零新增键
    assert "tenant" not in client.post("/api/admin/tasks/clear").json()

    m = client.get("/api/metrics").json()
    assert "tenant" not in m and "by_tenant" not in m   # metrics 全局聚合形态不变
    assert get_settings().tenant_map == {}           # 单例 map 未被污染


# ---------------- 三、租户模式：任务归属 / metrics 过滤 / 审计带 tenant ----------------

def test_enabled_task_records_tenant(client, tenant_on):
    """租户模式：X-API-Key 归属租户落任务记录；未出示/未匹配 → default。"""
    r1 = client.post("/api/ask", json={"question": "上月销售额"}, headers=_h("sk-a"))
    r2 = client.post("/api/ask", json={"question": "上月销售额"})
    r3 = client.post("/api/ask", json={"question": "上月销售额"}, headers=_h("sk-zzz"))
    for r in (r1, r2, r3):
        assert r.status_code == 200
    assert client.get(f"/api/tasks/{_final_task_id(r1.text)}").json()["tenant"] == "t1"
    assert client.get(f"/api/tasks/{_final_task_id(r2.text)}").json()["tenant"] == "default"
    assert client.get(f"/api/tasks/{_final_task_id(r3.text)}").json()["tenant"] == "default"
    # 列表同样携带 tenant（list() 只裁剪 answer/events/usage，租户字段直通）
    tasks = client.get("/api/tasks").json()
    assert any(t.get("tenant") == "t1" for t in tasks)


def test_enabled_metrics_filter_and_by_tenant(client, tenant_on, store_env):
    """?tenant=X 只聚合该租户（带回显）；缺省=全局聚合并附 by_tenant 分解。"""
    client.post("/api/ask", json={"question": "上月销售额"}, headers=_h("sk-a"))
    r2 = client.post("/api/ask", json={"question": "上月销售额"}, headers=_h("sk-b"))
    tid2 = _final_task_id(r2.text)

    m1 = client.get("/api/metrics", params={"tenant": "t1"}).json()
    assert m1["tenant"] == "t1"
    assert m1["tasks"] == 1 and tid2 not in str(m1)   # t2 的任务不进 t1 聚合
    m2 = client.get("/api/metrics", params={"tenant": "t2"}).json()
    assert m2["tasks"] == 1
    # 缺省=全局聚合（>=两笔）+ by_tenant 双租户分解（tenant 列的数据源）
    mall = client.get("/api/metrics").json()
    assert mall["tasks"] >= 2
    assert set(mall["by_tenant"]) >= {"t1", "t2"}
    assert mall["by_tenant"]["t1"]["tasks"] >= 1 and mall["by_tenant"]["t2"]["tasks"] >= 1


def test_enabled_metrics_unknown_tenant_zero_aggregate(client, tenant_on, store_env):
    """未知租户=零任务聚合（幂等过滤语义，不 404 不崩）。"""
    client.post("/api/ask", json={"question": "上月销售额"}, headers=_h("sk-a"))
    m = client.get("/api/metrics", params={"tenant": "no-such-tenant"}).json()
    assert m["tenant"] == "no-such-tenant"
    assert m["tasks"] == 0 and m["total_tokens"] == 0 and m["by_node"] == {}


def test_usage_stats_tenant_scope_unit(tmp_path):
    """存储层单元口径：按租户过滤聚合逐项（tasks/token/by_node/feedback）互不串。"""
    store = TaskStore(path=tmp_path / "tasks.jsonl")
    u = {"router": {"prompt_tokens": 10, "completion_tokens": 5}}
    for tenant, fb in (("t1", "up"), ("t1", "down"), ("t2", "up")):
        t = store.create("q", "boss", tenant=tenant)
        store.finish(t["id"], {"kind": "answer"}, u, [], 1.0)
        store.set_feedback(t["id"], fb)
    t_free = store.create("q", "boss")               # 未归属任务：只进全局
    store.finish(t_free["id"], {"kind": "answer"}, u, [], 1.0)

    m1 = store.usage_stats(tenant="t1")
    assert m1["tasks"] == 2 and m1["total_tokens"] == 30
    assert m1["feedback"] == {"up": 1, "down": 1}
    assert m1["by_node"]["router"]["calls"] == 2
    m2 = store.usage_stats(tenant="t2")
    assert m2["tasks"] == 1 and m2["total_tokens"] == 15
    mall = store.usage_stats()
    assert mall["tasks"] == 4 and mall["total_tokens"] == 60
    assert mall["by_tenant"]["t1"]["tasks"] == 2 and mall["by_tenant"]["t2"]["total_tokens"] == 15
    # 未归属任务只进全局聚合，不进任何租户桶
    assert sum(v["tasks"] for v in mall["by_tenant"].values()) == 3


def test_enabled_audit_detail_carries_tenant(client, tenant_on, audit_env):
    """租户模式：管理操作的审计 detail 含请求方租户（config.update / cache.clear）。"""
    r = client.post("/api/admin/config", json={"followup_enabled": True}, headers=_h("sk-a"))
    assert r.status_code == 200
    ev = audit_env.list()[0]
    assert ev["action"] == "config.update"
    assert ev["detail"]["tenant"] == "t1"            # 谁代表哪个租户做的变更
    assert ev["detail"]["changes"]["followup_enabled"]["to"] is True

    client.post("/api/admin/cache/clear", headers=_h("sk-b"))
    assert audit_env.list()[0]["detail"]["tenant"] == "t2"


# ---------------- 四、tenant_map 键即租户凭证（api_key 鉴权组合） ----------------

def test_tenant_keys_pass_api_key_middleware(client, monkeypatch, tenant_on):
    """api_key 鉴权开启时 tenant_map 的键同为合法凭证；未知 key 仍 401（零放宽）。"""
    monkeypatch.setattr(get_settings(), "api_key", "sk-global")
    assert client.get("/api/tasks", headers=_h("sk-a")).status_code == 200      # 租户 key 放行
    assert client.get("/api/tasks", headers=_h("sk-b")).status_code == 200
    assert client.get("/api/tasks", headers=_h("sk-global")).status_code == 200  # 全局 key 照旧
    assert client.get("/api/tasks", headers=_h("sk-unknown")).status_code == 401
    assert client.get("/api/tasks").status_code == 401                          # 未出示仍 401


def test_middleware_unchanged_when_map_empty(client, monkeypatch):
    """tenant_map 空（默认）：api_key 鉴权判定路径与原实现一致（租户 key 不放宽）。"""
    monkeypatch.setattr(get_settings(), "api_key", "sk-global")
    assert client.get("/api/tasks", headers=_h("sk-global")).status_code == 200
    assert client.get("/api/tasks", headers=_h("sk-a")).status_code == 401
    assert client.get("/api/tasks").status_code == 401


# ---------------- 五、两层正交：tenant × owner 组合语义 ----------------

def test_owner_isolation_holds_within_same_tenant(client, tenant_on, store_env, monkeypatch):
    """同租户内属主隔离照常生效：同 tenant key、不同 owner token → 明细 403；
    metrics 租户聚合不问属主（两层各管各的面）。"""
    monkeypatch.setattr(get_settings(), "owner_check_enabled", True)
    alice = {**_h("sk-a"), "X-Owner-Token": "alice-token"}
    bob = {**_h("sk-a"), "X-Owner-Token": "bob-token"}   # 同租户（sk-a），不同属主
    r = client.post("/api/ask", json={"question": "上月销售额"}, headers=alice)
    assert r.status_code == 200
    tid = _final_task_id(r.text)

    detail = client.get(f"/api/tasks/{tid}", headers=alice).json()
    assert detail["owner"] == _sha("alice-token") and detail["tenant"] == "t1"
    assert client.get(f"/api/tasks/{tid}", headers=bob).status_code == 403   # 同租户仍隔离
    assert client.get(f"/api/tasks/{tid}").status_code == 401                # 未出示仍 401

    m = client.get("/api/metrics", params={"tenant": "t1"}).json()
    assert m["tasks"] >= 1                       # 用量聚合面不受属主校验影响


def test_tenant_mode_independent_of_owner_check(client, tenant_on):
    """只开租户、不开属主校验：归属照记、无 owner 键、匿名列表照旧（可独立启用）。"""
    r = client.post("/api/ask", json={"question": "上月销售额"}, headers=_h("sk-a"))
    assert r.status_code == 200
    tid = _final_task_id(r.text)
    detail = client.get(f"/api/tasks/{tid}").json()
    assert detail["tenant"] == "t1"
    assert "owner" not in detail                 # 属主层未启用 → 不出现 owner 键
    tasks = client.get("/api/tasks")             # 属主层未启用 → 列表无需 token
    assert tasks.status_code == 200
    assert any(t.get("tenant") == "t1" for t in tasks.json())
