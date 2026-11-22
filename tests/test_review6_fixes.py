r"""评审 6.0 修复轮回归（AB-6a-F1/F2/F3/F4 + AB-6b-F1/F2/F3/F4）。

- AB-6a-F1 (P1) 跨指标 what-if 静默套错指标：_extract_scenario 逐系数识别紧邻
  指标别名，命中 ≠ 查询指标 → 如实填 field=<被提及指标> → compile 层守门
  CompileError → 拒答（修复前一律钉查询指标，产出错误确定性重算）；
- AB-6a-F2 (P2) _fallback_usage 运算符优先级（测试在 test_stream.py 字面数值断言）；
- AB-6a-F3 (P2) QA 修订循环下 delta 拼接契约例外（测试在 test_stream.py）；
- AB-6a-F4 (P2) 显式未来年月绕过拒答：_clarifier 解析句面 20\d{2} 年月超出
  spec.end_month → 拒答时间外推（评测集 sc13 金标同步，见 test_scenario.py）；
- AB-6b-F1 (P1) clear×轮转跨重启复活：clear 在写锁窗口内把编号备份 .1..K 一并
  归档（修复前只归档活动文件，重启 _load 回放复活已清除任务）；
- AB-6b-F2 (P2) audit list 同步扫描冻结事件循环：/api/admin/audit 扫描移入
  asyncio.to_thread（扫描期间事件循环保持响应）；
- AB-6b-F3 (P2) 轮转阈值字节/字符混用：轮转判定按 UTF-8 字节口径（中文行
  1 字 = 3 字节，字符口径阈值虚高）；
- AB-6b-F4 (P2) 不变量声明措辞（纯注释/docstring，无行为断言）。

红线：冻结集零字节；修复只收窄错误路径不改正常路径。
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from app.api.task_store import TaskStore
from app.audit import AuditLog
from app.llm.mock import _clarifier, _parse_question

# ---------------- AB-6a-F1 (P1)：跨指标 what-if 静默套错指标 ----------------


def test_ab6af1_cross_metric_scenario_hands_off_to_compile_gate():
    """系数短语紧邻的指标别名 ≠ 查询指标 → field=<被提及指标>（不再钉查询指标）。

    "假如订单量提高10%，销售额是多少"：查询指标 revenue，紧邻"提高10%"的是
    "订单量"（order_count）——修复前 field=revenue 静默产出销售额×1.1 的错误
    确定性重算；修复后如实填 order_count，compile 层『调整目标≠查询指标』守门
    CompileError → 拒答路径（守门从 NL 路径结构性不可达变为可达）。
    """
    d = _parse_question("假如订单量提高10%，销售额是多少")
    assert d["metric"] == "revenue"
    assert d["scenario"]["adjustments"] == [
        {"field": "order_count", "op": "percent", "value": 10.0},
    ]


def test_ab6af1_same_metric_scenario_unchanged():
    """正常路径零变化锚：紧邻别名 == 查询指标（或紧邻无别名）→ field=查询指标，
    解析结果与历史逐字节一致。"""
    assert _parse_question("假如销售额提高10%，总销售额是多少")["scenario"] == {
        "adjustments": [{"field": "revenue", "op": "percent", "value": 10.0}],
    }
    # 双系数组合：第二系数紧邻是"10%再"（无别名）→ 回落查询指标（历史缺省）
    assert _parse_question("假如销售额提高10%再降低5%，总销售额是多少")["scenario"] == {
        "adjustments": [
            {"field": "revenue", "op": "percent", "value": 10.0},
            {"field": "revenue", "op": "percent", "value": -5.0},
        ],
    }
    # 把字句式："把销售额提高10%"——连接词剥离后紧邻别名仍命中
    assert _parse_question("假如把销售额提高10%，是多少")["scenario"] == {
        "adjustments": [{"field": "revenue", "op": "percent", "value": 10.0}],
    }


async def test_ab6af1_cross_metric_whatif_refuses_end_to_end(db_path):
    """端到端：跨指标 what-if 拒答（compile 守门 CompileError → refusal），
    不再产出错误确定性重算的 answer。"""
    from app.agents.graph import run_ask

    state = await run_ask("假如订单量提高10%，销售额是多少")
    a = state["answer"]
    assert a["kind"] == "refusal", f"跨指标 what-if 必须拒答，实际: {a.get('kind')}"
    assert "情景调整目标" in a["message"] and "不一致" in a["message"]


# ---------------- AB-6a-F4 (P2)：显式未来年月绕过拒答 ----------------


@pytest.mark.parametrize(
    "q",
    [
        "假如2027年1月销售额提高10%，是多少",   # 年超覆盖年
        "假如2026年12月销售额提高10%，是多少",  # 年内月超覆盖月（2026-09 截止）
        "2026年10月的销售额是多少",             # 非 what-if 同样拒（时间外推同害）
        "2026-12的销售额是多少",                # 连字符月形式
        "2027年销售额是多少",                   # 裸年份（超覆盖年）
        "假如2026年10月到12月销售额提高10%",    # 区间末端超出覆盖
    ],
)
def test_ab6af4_explicit_future_ym_refused(q):
    """句面写死超出数据覆盖（spec.end_month=2026-09）的年月 → 拒答时间外推。

    修复前未来词表（预测/未来/下个月/…）绕不过句面日期："2027年1月…" 判 clear
    → 解析器照答空数据 / what-if 系数重算静默编造。
    """
    assert _clarifier({"question": q})["verdict"] == "refuse"


@pytest.mark.parametrize(
    "q",
    [
        "2026年8月的销售额是多少",              # 覆盖内
        "2025年1月到2026年9月的销售额趋势",     # 区间全部覆盖内
        "2024年10月的销售额是多少",             # 覆盖内裸年份+月
    ],
)
def test_ab6af4_in_coverage_explicit_ym_not_refused(q):
    """覆盖内显式年月不受影响（正常路径零变化）。"""
    assert _clarifier({"question": q})["verdict"] == "clear"


# ---------------- AB-6b-F1 (P1)：clear×轮转跨重启复活 ----------------


def test_ab6bf1_clear_archives_rotated_backups_no_resurrect(tmp_path):
    """轮转发生 → clear → 重启回放 = 空：编号备份 .1..K 必须在 clear 的写锁
    窗口内一并改名归档（修复前只归档活动文件，.1..K 留盘，重启 _load 回放
    复活已清除任务——探针实证 12 建 5 复活）。"""
    p = tmp_path / "tasks.jsonl"
    store = TaskStore(path=p, rotate_max_bytes=1000, rotate_keep=5)
    for i in range(40):
        store.create(f"问题{i}" * 5, "boss")
    assert (tmp_path / "tasks.jsonl.1").exists(), "前置：轮转必须已发生"
    assert (tmp_path / "tasks.jsonl.5").exists(), "前置：多份编号备份在盘"
    store.clear()
    assert not (tmp_path / "tasks.jsonl.1").exists(), "编号备份必须随 clear 一并归档"
    store2 = TaskStore(path=p, rotate_max_bytes=1000, rotate_keep=5)
    assert store2._tasks == {}, "已清除任务不得跨重启复活（编号备份回放面已撤）"


def test_ab6bf1_clear_rollback_restores_numbered_backups(tmp_path):
    """审计失败回滚：编号备份成对恢复原位（不留半状态）——"同事务"语义在
    编号备份上同样成立；回滚后磁盘状态与 clear 前一致（回放面不变）。

    注：超出轮转窗口的记录按设计淘汰，回放只覆盖窗口内留存（与 ASK-9 内存
    上限口径一致），故回放数 < create 数属预期。
    """
    p = tmp_path / "tasks.jsonl"
    store = TaskStore(path=p, rotate_max_bytes=1000, rotate_keep=5)
    for i in range(40):
        store.create(f"问题{i}" * 5, "boss")
    assert (tmp_path / "tasks.jsonl.1").exists()
    replayable_before = len(TaskStore(path=p, rotate_max_bytes=1000, rotate_keep=5)._tasks)

    def boom(info):
        raise OSError("disk full")

    with pytest.raises(OSError):
        store.clear(audit=boom)
    assert len(store._tasks) == 40                     # 内存索引恢复
    assert (tmp_path / "tasks.jsonl").exists()         # 活动文件恢复
    assert (tmp_path / "tasks.jsonl.1").exists()       # 编号备份恢复原位
    assert list(tmp_path.glob("*.bak-*")) == []        # 不留半状态
    store2 = TaskStore(path=p, rotate_max_bytes=1000, rotate_keep=5)
    assert len(store2._tasks) == replayable_before, \
        "回滚后磁盘状态与 clear 前一致（编号备份成对恢复，回放面不变）"


def test_ab6bf1_clear_audit_detail_contract_unchanged(tmp_path):
    """审计 detail 契约逐字零变化：archived_to 仍是活动文件归档名（str），
    info 仅 removed/archived_to 两键（test_audit 的 detail 全等断言是回归裁判）。"""
    p = tmp_path / "tasks.jsonl"
    store = TaskStore(path=p, rotate_max_bytes=1000, rotate_keep=5)
    store.create("上月销售额", "boss")
    seen: list[dict] = []
    info = store.clear(audit=seen.append)
    assert seen == [info]
    assert set(info) == {"removed", "archived_to"}
    assert isinstance(info["archived_to"], str)
    assert info["archived_to"].startswith("tasks.jsonl.bak-")
    assert (tmp_path / info["archived_to"]).exists()


# ---------------- AB-6b-F2 (P2)：audit list 同步扫描冻结事件循环 ----------------


async def test_ab6bf2_audit_list_runs_off_event_loop(tmp_path, monkeypatch):
    """/api/admin/audit 的扫描移入工作线程：扫描期间事件循环保持响应。

    修复前 list 在 async 端点内同步执行——大日志扫描冻结事件循环，ping 全部
    被推迟。用慢 list 桩（0.3s）模拟扫描段，双断言：①list 不在主线程执行；
    ②扫描窗口内 ping 持续推进（首 ping < 0.15s）。
    """
    import threading

    from app.api.main import app
    from app.config import get_settings

    monkeypatch.setattr("app.audit._AUDIT", AuditLog(path=tmp_path / "audit.jsonl"))
    monkeypatch.setattr(get_settings(), "admin_token", "")

    main_thread = threading.current_thread().name
    ran_on: list[str] = []

    # 慢 list 桩：模拟大日志同步扫描段（真实扫描同为纯 CPU 循环）
    real_list = AuditLog.list

    def slow_list(self, limit: int = 100):
        ran_on.append(threading.current_thread().name)
        time.sleep(0.3)
        return real_list(self, limit)

    monkeypatch.setattr(AuditLog, "list", slow_list)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        t0 = time.perf_counter()
        req_task = asyncio.create_task(c.get("/api/admin/audit"))
        pings: list[float] = []
        for _ in range(20):
            await asyncio.sleep(0.02)
            pings.append(time.perf_counter() - t0)
        resp = await req_task

    assert resp.status_code == 200
    assert ran_on, "list 必须被调用"
    assert all(name != main_thread for name in ran_on), \
        "list 扫描不得在事件循环线程执行（AB-6b-F2：须移入工作线程）"
    assert pings[0] < 0.15, \
        f"事件循环在 audit list 扫描期间被冻结（首 ping {pings[0]:.2f}s > 0.15s）"
    # json 序列化契约不变（最新在前）
    assert isinstance(resp.json(), list)


# ---------------- AB-6b-F3 (P2)：轮转阈值字节/字符混用 ----------------


def test_ab6bf3_task_rotation_threshold_is_utf8_bytes(tmp_path):
    """轮转判定按 UTF-8 字节口径（stat().st_size 本就是字节，incoming 曾传字符数）。

    单行中文任务 340 字符 / 640 字节、阈值 1000：第 1 行落盘 641 字节后，
    第 2 行 641+640=1281 字节 > 1000 必须轮转；修复前字符口径 641+340=981
    不轮转——中文行 1 字 = 3 字节，字符口径阈值虚高近 2/3。
    """
    p = tmp_path / "tasks.jsonl"
    store = TaskStore(path=p, rotate_max_bytes=1000, rotate_keep=5)
    t = {"id": "a" * 12, "question": "销" * 150, "role": "boss", "status": "running",
         "kind": None, "created_at": "2026-01-01T00:00:00", "elapsed_ms": None,
         "answer": None, "usage": {}, "events": []}
    assert len(json.dumps(t, ensure_ascii=False)) == 339  # 前置：字符口径 < 1000
    for _ in range(2):
        store.create("销" * 150, "boss")
    assert (tmp_path / "tasks.jsonl.1").exists(), \
        "轮转阈值必须按 UTF-8 字节口径：第 2 行后 1281 字节 > 1000 必须轮转"


def test_ab6bf3_audit_rotation_threshold_is_utf8_bytes(tmp_path):
    """audit 调用点同口径（中文审计 detail 行 293 字符 / 593 字节）。"""
    audit = AuditLog(path=tmp_path / "audit.jsonl", rotate_max_bytes=1000, rotate_keep=5)
    for _ in range(2):
        audit.record("admin", "task.clear", "task_store", "*", {"note": "销" * 150})
    assert (tmp_path / "audit.jsonl.1").exists(), \
        "audit 轮转阈值必须按 UTF-8 字节口径"
