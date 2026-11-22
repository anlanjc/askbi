"""what-if 情景模拟（[1B7] askbi 特性车道）测试。

边界主张：what-if = 对**已有历史数据**做"假设参数下的确定性重算"——历史数据
WHERE 原样、SELECT 层对目标指标乘假设系数，不是时间外推。"预测/未来/下个月/
下季度/明年/预计"拒答语义原样保留（防编造的正确行为），本文件钉住：

1. DSL 校验（系数范围/字段白名单/负值拒绝/结构调整目标一致）；
2. 编译 SQL 形态（SELECT 乘系数、WHERE 零改动、口径注记）；
3. mock 解析器（假设句式识别 / 预测拒答优先 / 无假设问题零变化）；
4. 执行数值（系数乘法数值正确 + 端到端判分通过）；
5. 评测集构建期自检探针（金标=compile_sql(scenario) 逐字重现）；
6. 冻结集零变化守门（v1/v3 抽样语义相等 + 基线解析/编译逐字节不变）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.data.dsl import CompileError, build_dsl, compile_sql
from app.data.sandbox import execute_sync
from app.llm.mock import _clarifier, _parse_question

ROOT = Path(__file__).resolve().parent.parent


def _dsl(**kw) -> object:
    base = {"intent": "aggregate", "metric": "revenue", "dimensions": [], "filters": []}
    base.update(kw)
    return build_dsl(base)


def _sc(*adjs: dict) -> dict:
    return {"adjustments": list(adjs)}


def _pct(field: str, value: float) -> dict:
    return {"field": field, "op": "percent", "value": value}


# ---------------- 1. DSL 校验 ----------------


def test_multiply_factor_range():
    """multiply 倍率：0 < value <= 10；0/负值/超上界一律拒绝。"""
    for bad in (0, -1, -0.5, 11, 100):
        with pytest.raises(ValidationError):
            _dsl(scenario=_sc({"field": "revenue", "op": "multiply", "value": bad}))
    for good in (0.001, 0.5, 1, 10):
        _dsl(scenario=_sc({"field": "revenue", "op": "multiply", "value": good}))


def test_percent_range_and_negative_boundary():
    """percent 变化：-100 < value <= 900；-100（清零）与更低拒绝。"""
    for bad in (-100, -150, 901):
        with pytest.raises(ValidationError):
            _dsl(scenario=_sc(_pct("revenue", bad)))
    for good in (-99.5, -5, 0, 10, 900):
        _dsl(scenario=_sc(_pct("revenue", good)))


def test_adjustment_field_whitelist():
    """调整目标字段 = 指标白名单（随 spec 走）；未知字段 pydantic 拒绝。"""
    with pytest.raises(ValidationError):
        _dsl(scenario=_sc(_pct("satisfaction", 10)))
    from app.data.dataset_b import COFFEE_SPEC

    # net_revenue 在默认电商源合法，coffee 源无此指标——白名单随 spec 上下文收紧
    with pytest.raises(ValidationError):
        build_dsl(
            {"metric": "revenue", "scenario": _sc(_pct("net_revenue", 10))},
            COFFEE_SPEC,
        )


def test_scenario_shape_limits():
    """adjustments 非空、数量上界 4、op 枚举封闭。"""
    with pytest.raises(ValidationError):
        _dsl(scenario={"adjustments": []})
    with pytest.raises(ValidationError):
        _dsl(scenario=_sc(*[_pct("revenue", 1 + i) for i in range(5)]))
    with pytest.raises(ValidationError):
        _dsl(scenario=_sc({"field": "revenue", "op": "add", "value": 1}))
    _dsl(scenario=_sc(_pct("revenue", 10), _pct("revenue", -5)))  # 双系数合法


def test_adjustment_target_must_match_query_metric():
    """编译期一致性：调整目标 ≠ 查询指标 → CompileError（系数无落点即拒，宁缺毋滥）。"""
    dsl = _dsl(scenario=_sc(_pct("order_count", 10)))
    with pytest.raises(CompileError):
        compile_sql(dsl)


def test_default_no_scenario_is_none():
    """零变化根基：不传 scenario 时 DSL 字段为 None，model_dump 与解析输出无 scenario 键。"""
    dsl = build_dsl({"metric": "revenue"})
    assert dsl.scenario is None
    assert "scenario" not in _parse_question("上个月的销售额是多少")


# ---------------- 2. 编译 SQL 形态 ----------------


def test_compile_scenario_multiplies_in_select_only():
    """SELECT 层乘系数；WHERE 原样（历史数据不动）；ORDER BY 仍按 value。"""
    dsl = _dsl(
        dimensions=["category"],
        filters=[{"field": "region", "op": "=", "value": "华南"}],
        scenario=_sc(_pct("revenue", 10)),
    )
    sql, _ = compile_sql(dsl)
    assert "* 1.1 AS value" in sql
    where = sql.split("\nWHERE ", 1)[1]
    assert "1.1" not in where and "o.region = '华南'" in where
    assert "GROUP BY p.category" in sql and "ORDER BY value DESC" in sql


def test_compile_scenario_percent_negative_and_combo():
    sql, _ = compile_sql(_dsl(scenario=_sc(_pct("revenue", -5))))
    assert "* 0.95 AS value" in sql
    sql, _ = compile_sql(_dsl(scenario=_sc(_pct("revenue", 10), _pct("revenue", -5))))
    assert "* 1.1 * 0.95 AS value" in sql
    sql, _ = compile_sql(_dsl(scenario=_sc({"field": "revenue", "op": "multiply", "value": 1.5})))
    assert "* 1.5 AS value" in sql


def test_compile_scenario_caliber_note():
    """口径带情景说明（可解释性）；无 scenario 口径零变化（无情景字样）。"""
    _sql, cal = compile_sql(_dsl(scenario=_sc(_pct("revenue", 10))))
    assert "情景假设" in cal and "销售额" in cal and "非预测" in cal
    _sql2, cal2 = compile_sql(_dsl())
    assert "情景" not in cal2


# ---------------- 3. mock 解析器 ----------------


def test_parse_hypothesis_single_percent():
    d = _parse_question("假如销售额提高10%，总销售额是多少")
    assert d["metric"] == "revenue"
    assert d["scenario"] == {"adjustments": [{"field": "revenue", "op": "percent", "value": 10.0}]}


def test_parse_hypothesis_negative_and_multiply_form():
    d = _parse_question("假如华南地区销售额降低5%，华南的销售额是多少")
    assert d["scenario"]["adjustments"] == [{"field": "revenue", "op": "percent", "value": -5.0}]
    assert {"field": "region", "op": "=", "value": "华南"} in d["filters"]
    d2 = _parse_question("假如销售额乘以1.5，总销售额是多少")
    assert d2["scenario"]["adjustments"] == [{"field": "revenue", "op": "multiply", "value": 1.5}]


def test_parse_hypothesis_combo_two_adjustments():
    d = _parse_question("假如销售额提高10%再降低5%，总销售额是多少")
    assert d["scenario"]["adjustments"] == [
        {"field": "revenue", "op": "percent", "value": 10.0},
        {"field": "revenue", "op": "percent", "value": -5.0},
    ]


def test_parse_no_marker_or_no_adjustment_no_scenario():
    """无假设词、或有假设词但无可提取系数 → 无 scenario（确定性解析宁缺毋滥）。"""
    assert "scenario" not in _parse_question("上个月的销售额是多少")
    assert "scenario" not in _parse_question("如果按渠道看销售额")
    assert "scenario" not in _parse_question("假如销售额翻倍，是多少")


# ---------------- 4. 预测拒答优先（边界钉住） ----------------


@pytest.mark.parametrize(
    "q",
    [
        "预测下个月哪个品类销售额最高",            # 原有拒答语义（回归钉）
        "假如下个月销售额提高10%，是多少",        # 假如 + 未来时间词 → 仍拒
        "假如明年销售额翻倍，预计能到多少",
        "假如未来一年销售额提高10%，能到多少",
        "假如华南下个月销售额提高10%",            # 混合句：地区假设+未来时间 → 时间外推优先拒
        "假如销售额提高10%，预计总销售额是多少",  # 假如 + 预计措辞 → 仍拒
    ],
)
def test_prediction_refusal_priority(q):
    assert _clarifier({"question": q})["verdict"] == "refuse"


@pytest.mark.parametrize(
    "q",
    [
        "假如销售额提高10%，总销售额是多少",
        "假设最近3个月销售额提高8%，这期间的销售额是多少",
        "假如退货率降低3%，上个月的退货率是多少",
    ],
)
def test_whatif_on_history_clears(q):
    """只含历史时间 + 假设系数 → what-if 放行（非预测）。"""
    assert _clarifier({"question": q})["verdict"] == "clear"


# ---------------- 5. 执行数值 ----------------


async def test_scenario_execution_math(db_path):
    """系数乘法数值正确：情景值 == 历史真值 × 1.1（同一库执行比对）。"""
    base_sql, _ = compile_sql(_dsl())
    sc_sql, _ = compile_sql(_dsl(scenario=_sc(_pct("revenue", 10))))
    base = execute_sync(base_sql, db_path=db_path)
    sc = execute_sync(sc_sql, db_path=db_path)
    assert sc.rows[0][0] == pytest.approx(base.rows[0][0] * 1.1, rel=1e-9)


async def test_scenario_end_to_end_judged(db_path):
    """端到端：mock 全链路产出情景答案，与金标（compile_sql 生成）判分通过 + 徽章可解释。"""
    from app.agents.graph import run_ask
    from app.eval.runner import judge_query

    state = await run_ask("假如销售额提高10%，总销售额是多少")
    a = state["answer"]
    assert a["kind"] == "answer"
    assert a["scenario"]["note"] and "非预测" in a["scenario"]["note"]
    assert a["scenario"]["adjustments"][0]["name"] == "销售额"
    d = build_dsl(_parse_question("假如销售额提高10%，总销售额是多少"))
    gold, _ = compile_sql(d)
    ok, detail = judge_query(a, gold, db_path=db_path)
    assert ok, detail


# ---------------- 6. 评测集构建期自检探针 + runner 别名 ----------------


def test_scenario_dataset_probe():
    """dataset_scenario.json：query 金标逐字等于 parse→build→compile 重现；refusal 全拒。"""
    from app.eval.runner import DATASET_ALIASES, _resolve_dataset_arg

    assert DATASET_ALIASES["scenario"] == "eval/dataset_scenario.json"
    path = _resolve_dataset_arg("scenario")
    assert path is not None and path.exists()
    items = json.loads(path.read_text(encoding="utf-8"))["items"]
    assert len(items) == 12
    queries = [i for i in items if i["kind"] == "query"]
    refusals = [i for i in items if i["kind"] == "refusal"]
    assert len(queries) == 9 and len(refusals) == 3
    assert {i["kind"] for i in items} <= {"query", "refusal"}
    for it in queries:
        d = _parse_question(it["question"])
        assert "scenario" in d, f"{it['id']} 未解析出情景"
        sql, cal = compile_sql(build_dsl(d))
        assert sql == it["gold_sql"], f"{it['id']} 金标漂移"
        assert "情景假设" in cal
    for it in refusals:
        assert _clarifier({"question": it["question"]})["verdict"] == "refuse", it["id"]


def test_scenario_dataset_type_mix():
    """题型配比：单系数/双系数/系数×过滤/系数×分组/乘法形式/比率指标 + 拒答边界 3 条。"""
    items = json.loads((ROOT / "eval/dataset_scenario.json").read_text(encoding="utf-8"))["items"]
    qs = {i["id"]: i["question"] for i in items if i["kind"] == "query"}
    assert len(qs) == 9
    assert any("提高10%再降低5%" in q for q in qs.values())          # 双系数组合
    assert any("华南" in q for q in qs.values())                     # 系数×过滤
    assert any("各品类" in q or "各渠道" in q for q in qs.values())  # 系数×分组
    assert any("乘以" in q for q in qs.values())                     # multiply 形式
    assert any("退货率" in q for q in qs.values())                   # 比率型指标


# ---------------- 7. 冻结集零变化守门 ----------------

# 基线快照（HEAD f754904 处采集）：新可选字段默认 None 时，解析/编译输出必须逐字节不变
_V1_PARSE_BASELINE = {
    "intent": "aggregate", "metric": "revenue", "dimensions": [], "filters": [],
    "time": {"mode": "last_n_months", "n": 1},
    "order_by": {"metric": "revenue", "direction": "desc"}, "limit": None,
}
_V1_SQL_BASELINE = (
    "SELECT SUM(oi.quantity * oi.unit_price * (1 - oi.discount)) AS value\n"
    "FROM orders o JOIN order_items oi ON o.order_id = oi.order_id "
    "JOIN products p ON oi.product_id = p.product_id "
    "JOIN customers c ON o.customer_id = c.customer_id\n"
    "WHERE strftime('%Y-%m', o.order_date) >= strftime('%Y-%m', date_trunc('month', "
    "DATE '2026-09-01') - INTERVAL (0) MONTH)\n"
    "ORDER BY value DESC\n"
    "LIMIT 100"
)
_V1_CAL_BASELINE = "指标口径｜销售额：折后销售额 = Σ(数量×单价×(1-折扣))，含所有订单状态"


def test_parse_and_compile_zero_change():
    """无 scenario 路径逐字节不变：解析 dict 与基线逐键相等（无 scenario 键）+ SQL/口径逐字节一致。"""
    d = _parse_question("上个月的销售额是多少")
    assert d == _V1_PARSE_BASELINE
    sql, cal = compile_sql(build_dsl(d))
    assert sql == _V1_SQL_BASELINE
    assert cal == _V1_CAL_BASELINE


def _canon(rows):
    return sorted(
        tuple(round(v, 4) if isinstance(v, (int, float)) and not isinstance(v, bool) else v for v in r)
        for r in rows
    )


def test_frozen_v1_v3_samples_semantic_unchanged(db_path):
    """冻结评测集零变化：v1/v3 抽样金标经 mock 解析→编译→执行与金标执行语义相等。"""
    for name, ids in (("eval/dataset.json", ["q01", "q02"]),
                      ("eval/dataset_v3_300.json", ["v2-001", "v2-002"])):
        items = {i["id"]: i for i in json.loads((ROOT / name).read_text(encoding="utf-8"))["items"]}
        for iid in ids:
            it = items[iid]
            sql, _ = compile_sql(build_dsl(_parse_question(it["question"])))
            got = _canon(execute_sync(sql, db_path=db_path).rows)
            gold = _canon(execute_sync(it["gold_sql"], db_path=db_path).rows)
            assert got == gold, f"{name}#{iid} 冻结金标语义漂移"


def test_cache_fingerprint_distinguishes_scenario():
    """缓存指纹：scenario 参与指纹（同 DSL 不同系数绝不跨键命中）；无 scenario 与基线同形。"""
    from app.cache import canonical_dsl, fingerprint

    a = {"metric": "revenue", "filters": [], "time": {"mode": "all"}}
    b = {**a, "scenario": _sc(_pct("revenue", 10))}
    c = {**a, "scenario": _sc(_pct("revenue", 20))}
    assert fingerprint(a) != fingerprint(b) != fingerprint(c)
    assert fingerprint(b) == fingerprint({**a, "scenario": _sc(_pct("revenue", 10))})
    assert canonical_dsl(a)["scenario"] is None
    assert canonical_dsl(b)["scenario"] == b["scenario"]
