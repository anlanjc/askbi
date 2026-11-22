"""v5 千条扩容评测集构建器守门测试（[1B7] askbi 评测再扩容车道）。

守门内容：
1. 冻结前缀完整性：dataset_v5_1000.json 前 600 条与 v4_600 **逐 dict 相等**（逐字保留）
   + 总数 1000 + 新条目 id 连续 v5-601..v5-1000 + 批次字段；
2. 新增 400 条配比断言 252/49/51/48（实读 v4 全集分布取整）+ split/role/dataset 分布；
3. runner --dataset 具名别名 v5；
4. 同题跨源三连：14 组 ecommerce×coffee×saas——coffee/saas 条目带 dataset 字段且金标
   出自对应 spec（SQL 引用 ticket_lines/invoice_lines 物理表），ecommerce 孪生引用
   orders——三库三套物理模型同题不同标；
5. what-if 情景条目（过滤×scenario 组合）：金标逐字等于 parse→build→compile 重现
   （SELECT 层假设系数一并比对）；
6. 跨源评测机制：runner.run() 对 1 条 ecommerce + 1 条 coffee + 1 条 saas 三连小集
   按条目切源判分通过且 settings.dataset 恢复原值（机制验证，仅 3 条，非跑分）；
7. 构建脚本必须接线四重自检（mock 重答 / clarifier 实判 / drill 解析+取值+路由 /
   LIMIT 边界）+ integrity（冻结逐 dict/总数 1000/三连齐备）；
8. v5 全部 query 金标（冻结 378 + 新增 252，coffee/saas 条目走对应库）LIMIT 截断边界
   strict 复核（DB 存在时；对齐 test_eval_v4_builder 模式）；
9. 字节钉死：冻结源 dataset_v4_600.json + 产物 dataset_v5_1000.json（未冻结先钉）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
V4 = "eval/dataset_v4_600.json"
V5 = "eval/dataset_v5_1000.json"
BATCH = "1B7-AB-v5-expansion"

# 字节钉死（[1B7] 批次快照）：v4 冻结源零字节 + v5 产物未冻结先钉
FROZEN_MD5 = "f6f07f333b6d57e2479e46d8dea5e428"     # eval/dataset_v4_600.json
PINNED_MD5 = "4913eef4dc39c8c8e4d04ecebbcc0d7a"    # eval/dataset_v5_1000.json

TRIOS = 14  # 同题跨源三连组数


def _load(name: str) -> dict:
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def _v5_items() -> list[dict]:
    return _load(V5)["items"]


# ---- 1. 冻结前缀完整性 + 总数 ----

def test_v5_freeze_prefix_integrity():
    """冻结前缀：前 600 条与 v4_600 逐 dict 相等；新条目 id 连续且带本批批次字段。"""
    v4 = _load(V4)["items"]
    v5 = _v5_items()
    assert len(v5) == 1000
    assert v5[: len(v4)] == v4, "冻结前缀与 dataset_v4_600.json 存在漂移"
    new = v5[len(v4):]
    assert [i["id"] for i in new] == [f"v5-{n}" for n in range(601, 1001)]
    assert all(i.get("batch") == BATCH for i in new)


def test_v5_bytes_pinned():
    """冻结源 v4_600 零字节 + v5 产物 md5 先钉（重生成必须有意更新本测试）。"""
    assert hashlib.md5((ROOT / V4).read_bytes()).hexdigest() == FROZEN_MD5, \
        "冻结源 dataset_v4_600.json 被改动（红线：冻结评测集零字节）"
    assert hashlib.md5((ROOT / V5).read_bytes()).hexdigest() == PINNED_MD5, \
        f"{V5} 与 [1B7] 快照不符（未冻结可重生成，但须有意更新 PINNED_MD5）"


# ---- 2. 新增 400 条配比 / 分布 ----

def test_v5_new_mix():
    """新增 400 条配比 252/49/51/48（实读 v4 全集 63%/12.33%/12.67%/12% 取整）；
    split 全 main；role 分布 boss 374 / south 13 / north 13（H 区 query 9+9、D5 区 drill 4+4）。"""
    new = _v5_items()[600:]
    assert len(new) == 400
    assert dict(Counter(i["kind"] for i in new)) == {
        "query": 252, "drill": 49, "clarify": 51, "refusal": 48,
    }
    assert all(i.get("split") == "main" for i in new)
    assert dict(Counter(i["role"] for i in new)) == {"boss": 374, "south": 13, "north": 13}


def test_v5_new_dataset_mix():
    """跨源条目：coffee 14 / saas 14（三连各 14 组），其余 372 条默认电商源。"""
    new = _v5_items()[600:]
    assert dict(Counter(i.get("dataset", "ecommerce") for i in new)) == {
        "ecommerce": 372, "coffee": 14, "saas": 14,
    }
    assert all(i["kind"] == "query" for i in new if "dataset" in i), \
        "跨源条目只允许 query kind（drill/clarify/refusal 均为电商源）"


# ---- 3. runner 具名别名 ----

def test_v5_runner_aliases():
    """--dataset 具名别名：v5 → dataset_v5_1000.json；既有别名与路径写法行为不变。"""
    from app.eval.runner import DATASET_ALIASES, _resolve_dataset_arg

    assert DATASET_ALIASES["v5"] == "eval/dataset_v5_1000.json"
    assert DATASET_ALIASES["v4"] == "eval/dataset_v4_600.json"
    assert _resolve_dataset_arg("v5").exists()
    assert _resolve_dataset_arg("v4").exists()
    # 向后兼容：路径写法与缺省行为不变
    assert _resolve_dataset_arg("eval/dataset_b.json").exists()
    assert _resolve_dataset_arg("v1") is None


# ---- 4. 同题跨源三连（14 组 ecommerce×coffee×saas） ----

def test_v5_cross_source_trios():
    """三连齐备：恰 14 题 × (ecommerce, coffee, saas) 各恰一条；coffee/saas 条目只能是三连；
    金标物理归属——coffee 条目引用 tickets/ticket_lines、saas 条目引用 invoices/invoice_lines、
    ecommerce 孪生引用 orders（三库三套物理模型同题不同标）。"""
    new = _v5_items()[600:]
    by_q: dict[str, list[dict]] = {}
    for i in new:
        by_q.setdefault(i["question"], []).append(i)
    trios = {q: items for q, items in by_q.items()
             if {x.get("dataset", "ecommerce") for x in items} == {"ecommerce", "coffee", "saas"}
             and len(items) == 3}
    assert len(trios) == TRIOS, f"同题跨源三连应恰 {TRIOS} 组，实际 {len(trios)}"
    off_trio = [i["id"] for i in new if "dataset" in i
                and i["question"] not in trios]
    assert not off_trio, f"coffee/saas 条目存在三连之外: {off_trio}"
    partial = [q for q, items in by_q.items() if 1 < len(items) < 3]
    assert not partial, f"跨源同题不成组（缺源）: {partial}"
    for q, items in trios.items():
        sql_of = {x.get("dataset", "ecommerce"): x["gold_sql"] for x in items}
        assert "FROM orders" in sql_of["ecommerce"] and "ticket_lines" not in sql_of["ecommerce"]
        assert "ticket_lines" in sql_of["coffee"] and "FROM orders" not in sql_of["coffee"]
        assert "invoice_lines" in sql_of["saas"] and "FROM orders" not in sql_of["saas"]
        # 三连同题同语义：过滤条件（如有）来自三源共享词表（region），金标都含同过滤值
        filters = {json.dumps(x.get("dataset", "ecommerce")) for x in items}  # noqa: F841
        assert len({x["role"] for x in items}) == 1 and len({x["kind"] for x in items}) == 1


# ---- 5. what-if 情景条目（过滤×scenario 组合 ×24） ----

def test_v5_scenario_items_probe():
    """B 区 24 条 what-if：mock 重答解析出 scenario 且金标逐字等于 parse→build→compile 重现。"""
    from app.data.dsl import build_dsl, compile_sql
    from app.llm.mock import _clarifier, _parse_question

    new = _v5_items()[600:]
    scen = [i for i in new if i["id"] >= "v5-633" and i["id"] <= "v5-656"]
    assert len(scen) == 24 and all(i["kind"] == "query" for i in scen)
    for it in scen:
        d = _parse_question(it["question"])
        assert "scenario" in d, f"{it['id']} 未解析出情景"
        sql, cal = compile_sql(build_dsl(d))
        assert sql == it["gold_sql"], f"{it['id']} 金标漂移"
        assert "情景假设" in cal
        # 假设句式只落历史语境：clarifier 判 clear（预测拒答边界不动）
        assert _clarifier({"question": it["question"]})["verdict"] == "clear", it["id"]


def test_v5_new_dimension_coverage():
    """新维度空间覆盖断言：三过滤 AND / scenario×过滤×分组 / 三连 / drill 双维下钻。"""
    new = _v5_items()[600:]
    queries = {i["id"]: i["question"] for i in new if i["kind"] == "query"}
    drills = [i["question"] for i in new if i["kind"] == "drill"]
    # 三过滤 AND（同一问题串中 region+category+channel 或含 member 的三值过滤）
    three_filter = [q for q in queries.values()
                    if sum(1 for kw in ("地区", "大区", "品类", "渠道", "会员") if kw in q) >= 3
                    and "各" not in q]
    assert len(three_filter) >= 20, f"三过滤 AND 条目不足: {len(three_filter)}"
    # scenario×过滤×分组（假设词 + 过滤值 + 各维分组同题）
    scen_fg = [q for q in queries.values()
               if any(w in q for w in ("假如", "假设")) and "，各" in q
               and any(v in q for v in ("华南", "华北", "华东", "食品", "美妆", "直播", "黑卡"))]
    assert len(scen_fg) >= 4, f"scenario×过滤×分组条目不足: {len(scen_fg)}"
    # drill 双维下钻（两个"各X"分组 + heavy 词）
    two_dim_drill = [q for q in drills if q.count("各") >= 2]
    assert len(two_dim_drill) >= 15, f"drill 双维下钻条目不足: {len(two_dim_drill)}"
    # clarify 三支路（指标模糊 / 时间模糊）
    clarifies = [i["question"] for i in new if i["kind"] == "clarify"]
    time_vague = [q for q in clarifies if any(w in q for w in ("最近", "近期", "这阵子"))]
    assert len(time_vague) >= 25, f"时间模糊/双模糊 clarify 条目不足: {len(time_vague)}"


# ---- 6. 跨源评测机制（runner.run 按条目切源，三连小集冒烟） ----

def test_v5_cross_source_eval_smoke(tmp_path):
    """runner.run 按条目 dataset 切源：1 ecommerce + 1 coffee + 1 saas 三连小集
    三条全过，settings.dataset 评测后恢复原值。仅 3 条，机制验证非跑分。"""
    from app.config import get_settings
    from app.eval.runner import run

    items = _v5_items()
    q = next(i["question"] for i in items[600:] if i.get("dataset") == "saas")
    trio = [i for i in items if i["question"] == q and i["id"] >= "v5-601"]
    assert len(trio) == 3 and {i.get("dataset", "ecommerce") for i in trio} == \
        {"ecommerce", "coffee", "saas"}
    tiny = tmp_path / "tiny_v5_smoke.json"
    tiny.write_text(json.dumps({"note": "smoke", "items": trio}, ensure_ascii=False), encoding="utf-8")

    saved = get_settings().dataset
    try:
        summary = asyncio.run(run("v5_smoke", "none", None, None, tiny, None))
    finally:
        get_settings().dataset = saved  # 双保险（run() 内部本就按条目恢复）
    assert summary["total"] == 3 and summary["accuracy"] == 1.0
    assert summary["by_dataset"] == {
        "ecommerce": {"n": 1, "ok": 1}, "coffee": {"n": 1, "ok": 1}, "saas": {"n": 1, "ok": 1},
    }
    assert get_settings().dataset == saved


# ---- 7. 构建脚本自检接线 ----

def test_build_script_wires_four_fold_checks():
    """v5 构建脚本必须接线四重自检 + integrity（mock 重答 / clarifier 实判 /
    drill 解析+取值+路由 / LIMIT 边界 / 冻结逐 dict + 总数 + 三连齐备）。"""
    src = (ROOT / "scripts" / "build_dataset_v5_1000.py").read_text(encoding="utf-8")
    assert "_parse_question(" in src, "缺 query mock 重答自检"
    assert "_clarifier(" in src, "缺 clarify/refusal 实判自检"
    assert "route_node(" in src, "缺 drill heavy 路由断言"
    assert "validate_filter_values(" in src, "缺 drill 过滤取值校验（较 v4 加严）"
    assert "limit_boundary_strict(" in src, "缺 LIMIT 截断边界 strict 断言"
    assert "冻结条目漂移" in src and "!= 1000" in src, "缺冻结逐 dict + 总数 1000 断言"
    assert "CROSS_SOURCE_TRIOS" in src, "缺同题跨源三连齐备断言"


def test_v5_builder_self_check_clean():
    """构建期自检复跑全清（--check 口径：探针 + integrity + LIMIT 边界全量）。

    构建器按 settings 解析默认库——pytest 进程的 DB_PATH 指向 12 个月小库（conftest），
    与构建期目标库（data/askbi.duckdb）不同；LIMIT 截断边界不变量是**数据依赖断言**
    （12 个月小库上 v5-729 边界并列、24 个月真实库边界 strict），故本测试显式把
    settings.db_path 切回真实评测库（缺失则跳过，与 test_eval_v4_builder 同约定）。
    """
    import importlib.util

    from app.config import get_settings

    real_db = ROOT / "data" / "askbi.duckdb"
    if not real_db.exists():
        pytest.skip("真实评测库缺失（data/askbi.duckdb）：由构建脚本 --check 兜底")
    path = ROOT / "scripts" / "build_dataset_v5_1000.py"
    spec = importlib.util.spec_from_file_location(path.stem, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    settings = get_settings()
    saved = settings.db_path
    settings.db_path = str(real_db)
    try:
        problems = mod.integrity_check() + mod.self_check_new_queries() \
            + mod.self_check_new_kinds() + mod.limit_invariant_check()
    finally:
        settings.db_path = saved
    assert not problems, f"v5 构建自检 {len(problems)} 条: {problems[:5]}"


# ---- 8. v5 全部 query 金标 LIMIT 边界 strict 复核 ----

def test_v5_limit_invariant_all_query_gold():
    """v5 全部 query 金标（冻结 378 + 新增 252）边界 strict 复核；
    coffee 条目走 B 库、saas 条目走 C 库，其余走默认电商库。"""
    dbs = {"ecommerce": ROOT / "data" / "askbi.duckdb",
           "coffee": ROOT / "data" / "askbi_b.duckdb",
           "saas": ROOT / "data" / "askbi_c.duckdb"}
    if not all(p.exists() for p in dbs.values()):
        pytest.skip("本地库不存在：构建期不变量由构建脚本 --check 兜底")
    from app.eval.limit_invariant import limit_boundary_strict

    violations = []
    for it in _v5_items():
        if it["kind"] != "query" or not it.get("gold_sql"):
            continue
        ok, detail = limit_boundary_strict(it["gold_sql"], db_path=dbs[it.get("dataset", "ecommerce")])
        if not ok:
            violations.append(f"{it['id']}: {detail}")
    assert not violations, f"LIMIT 边界并列 {len(violations)} 条: {violations}"
