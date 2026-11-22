"""查询 DSL 与编译器 —— NL2DSL2SQL 的核心。

设计主张（面试答"为什么不直接 NL2SQL"）：
1. LLM 只产出受白名单约束的结构化意图（metric/dimension/filter 均为枚举校验），
   物理标识符由编译器渲染 —— 提示注入/幻觉表名在编译期就不可达；
2. DSL 可解释、可 diff、可单测（编译器是纯函数），SQL 复杂度收敛在指标字典；
3. 行级权限、口径、LIMIT 策略在编译期统一注入，LLM 无法绕过。
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from .metrics import METRICS
from .registry import DEFAULT_SPEC, DatasetSpec
from .schema import DIMENSIONS, FILTER_FIELDS

Ops = Literal["=", "!=", "in", "not in", ">", "<", ">=", "<="]

# 行级权限作用域维度（全局约定）：角色 -> 可见 region 取值（None = 不限）
_SCOPE_DIM = "region"


def _whitelists(info: ValidationInfo | None) -> tuple[dict, dict, dict]:
    """校验白名单解析：context 携带 spec 用 spec；否则模块全局（默认数据集，行为不变）。

    pydantic v2 的 context 会自动传播到嵌套模型（QueryDSL -> Filter），
    因此 Filter 单独构造（无 context）时同样回退全局白名单。
    """
    ctx = getattr(info, "context", None)
    spec = ctx.get("spec") if isinstance(ctx, dict) else None
    if spec is None:
        return METRICS, DIMENSIONS, FILTER_FIELDS
    return spec.metrics, spec.dimensions, spec.filter_fields


class Filter(BaseModel):
    field: str
    op: Ops
    value: Any

    @field_validator("field")
    @classmethod
    def _check_field(cls, v: str, info: ValidationInfo) -> str:
        _metrics, _dimensions, filter_fields = _whitelists(info)
        if v not in filter_fields:
            raise ValueError(f"未知过滤字段: {v}，可用: {list(filter_fields)}")
        return v


class TimeRange(BaseModel):
    mode: Literal["last_n_months", "between", "all"] = "all"
    n: int | None = None
    start: str | None = None  # YYYY-MM
    end: str | None = None

    @field_validator("start", "end")
    @classmethod
    def _check_month(cls, v: str | None) -> str | None:
        # ASK-1 修复：start/end 曾未校验直拼 SQL，可注释行级权限或借表函数读文件——
        # 现强制 YYYY-MM 白名单格式（评审 2.0 P0）
        if v is None:
            return v
        if not re.fullmatch(r"\d{4}-\d{2}", v):
            raise ValueError(f"时间格式必须为 YYYY-MM，收到: {v!r}")
        return v

    @field_validator("n")
    @classmethod
    def _check_n(cls, v: int | None) -> int | None:
        if v is not None and v < 1:
            raise ValueError(f"n 必须为正整数，收到: {v}")
        return v

    def to_sql(self, time_field: str = "o.order_date", end_month: str | None = None) -> str:
        f = f"strftime('%Y-%m', {time_field})"
        em = end_month or _END_MONTH
        if self.mode == "last_n_months" and self.n:
            return (
                f"{f} >= strftime('%Y-%m', date_trunc('month', "
                f"DATE '{em}-01') - INTERVAL ({int(self.n) - 1}) MONTH)"
            )
        if self.mode == "between":
            parts = []
            if self.start:
                parts.append(f"{f} >= {_q(self.start)}")  # 纵深：校验之上再走统一转义
            if self.end:
                parts.append(f"{f} <= {_q(self.end)}")
            return " AND ".join(parts) or "TRUE"
        return "TRUE"


# 数据截止月：与生成器一致，保证 last_n_months 语义稳定
_END_MONTH = "2026-09"

MAX_LIMIT = 200

# AB-7（评审 5.0，P1）：filters 数量上界。MCP/DSL 是客户端直达面——此前无上界，
# 20k 个合法 filter 单项全部通过白名单校验，编译出 0.4MB SQL 直达沙箱（guard 同步
# 解析实测 1277ms 冻结事件循环，drill_down ≤9 次 ≈11s 的 DoS 链入口）。
# 上界 16 对现有四源全部合法 DSL（编译产物 810 条探针 + 冻结评测集金标）零影响。
MAX_FILTERS = 16


class OrderBy(BaseModel):
    metric: str  # 排序依据指标（通常是主指标）
    direction: Literal["asc", "desc"] = "desc"


# ---------------- what-if 情景模拟（[1B7] 特性车道） ----------------
#
# 定位边界：what-if ≠ 预测。预测 = 时间外推（数据不可达 → 拒答语义保留）；
# what-if = 对**已有历史数据**做"假设参数下的确定性重算"——WHERE（历史数据）
# 原样不动，仅 SELECT 层对目标指标乘假设系数。因此 scenario 是可选字段，
# 缺省 None 时编译输出与无该字段时逐字节一致（默认行为零变化）。

# 情景调整条数上界（对齐 MAX_FILTERS 的 DoS 收口思路：客户端直达面必须有界）
MAX_ADJUSTMENTS = 4


class ScenarioAdjustment(BaseModel):
    """单条假设调整：对目标指标乘一个确定性系数。

    op=multiply：value 为倍率，0 < value <= 10（负值/零/超界拒绝——
    负倍率语义混乱且宁可拒答也不猜）；
    op=percent：value 为百分比变化（+10 表示 ×1.1），-100 < value <= 900
    （等价倍率落在 (0, 10] 内；-100 意味清零、更低意味着翻转，均拒）。
    """

    field: str
    op: Literal["multiply", "percent"] = "percent"
    value: float

    @field_validator("field")
    @classmethod
    def _check_field(cls, v: str, info: ValidationInfo) -> str:
        metrics, _dims, _ff = _whitelists(info)
        if v not in metrics:
            raise ValueError(f"未知情景调整指标: {v}，可用: {list(metrics)}")
        return v

    @model_validator(mode="after")
    def _check_value_range(self) -> ScenarioAdjustment:
        # 系数范围按 op 分域（NaN/inf 落在比较区间外自然被拒）；负值/清零拒绝——
        # 假设系数必须保持"正的重算"语义，宁可拒答也不猜负倍率/翻转的意图
        if self.op == "multiply":
            if not (0 < self.value <= 10):
                raise ValueError(f"multiply 倍率必须在 (0, 10] 内，收到: {self.value}")
        else:
            if not (-100 < self.value <= 900):
                raise ValueError(f"percent 变化必须在 (-100, 900] 内（等价倍率 (0, 10]），收到: {self.value}")
        return self

    def multiplier(self) -> float:
        return self.value if self.op == "multiply" else 1 + self.value / 100


class ScenarioSpec(BaseModel):
    """假设参数集：多条调整对同一目标指标复合（系数按序连乘，SQL 可读可审计）。"""

    adjustments: list[ScenarioAdjustment] = Field(min_length=1, max_length=MAX_ADJUSTMENTS)

    def factor_sql(self) -> str:
        """连乘系数的 SQL 表达（逐项格式化，不做浮点预合并——保留可审计形态）。"""
        return " * ".join(repr(m.multiplier()) for m in self.adjustments)

    def describe(self, metric_name: str) -> str:
        """人类可读假设说明（进口径与前端徽章）：如『销售额+10%×销售额−5%』。"""
        parts = []
        for a in self.adjustments:
            if a.op == "multiply":
                parts.append(f"{metric_name}×{a.value!r}")
            else:
                sign = "+" if a.value >= 0 else "−"
                parts.append(f"{metric_name}{sign}{abs(a.value):g}%")
        return "×".join(parts)


class QueryDSL(BaseModel):
    intent: Literal["aggregate", "breakdown", "topn", "trend", "compare"] = "aggregate"
    metric: str
    dimensions: list[str] = Field(default_factory=list)
    # AB-7：filters 数量上界（校验层即拒，pydantic 422——DoS 链第一层收口）
    filters: list[Filter] = Field(default_factory=list, max_length=MAX_FILTERS)
    time: TimeRange = Field(default_factory=TimeRange)
    order_by: OrderBy | None = None
    limit: int | None = None
    # what-if 情景模拟（可选）：None = 普通查询，编译行为与历史版本逐字节一致
    scenario: ScenarioSpec | None = None

    @field_validator("metric")
    @classmethod
    def _check_metric(cls, v: str, info: ValidationInfo) -> str:
        metrics, _dims, _ff = _whitelists(info)
        if v not in metrics:
            raise ValueError(f"未知指标: {v}，可用: {list(metrics)}")
        return v

    @field_validator("dimensions")
    @classmethod
    def _check_dims(cls, v: list[str], info: ValidationInfo) -> list[str]:
        _metrics, dims, _ff = _whitelists(info)
        for d in v:
            if d not in dims:
                raise ValueError(f"未知维度: {d}，可用: {list(dims)}")
        return v

    @field_validator("limit")
    @classmethod
    def _check_limit(cls, v: int | None) -> int | None:
        if v is None:
            return None
        # 钳制而非报错：LLM 输出的越界 limit 不值得一次修复循环
        return max(1, min(v, MAX_LIMIT))


# 行级权限：角色 -> 可见区域（None = 不限）。作用域维度全局约定为 region（_SCOPE_DIM），
# 角色表不随数据集重定义——组织级概念（详见 docs/registry_adr.md）
ROLE_SCOPES: dict[str, list[str] | None] = {
    "boss": None,
    "south": ["华南"],
    "north": ["华北", "东北"],
}


class CompileError(ValueError):
    pass


def build_dsl(payload: dict, spec: DatasetSpec | None = None) -> QueryDSL:
    """按 spec 校验并构建 DSL。spec=None 时与 QueryDSL(**payload) 行为完全一致。"""
    ctx = {"spec": spec} if spec is not None else None
    return QueryDSL.model_validate(payload, context=ctx)


def compile_sql(dsl: QueryDSL, role: str = "boss", spec: DatasetSpec | None = None) -> tuple[str, str]:
    """DSL -> (SQL, 口径说明)。编译期统一注入：权限、时间、LIMIT。

    spec 指定目标数据集的语义层（None = 默认数据集，行为与硬编码时期一致）。
    纵深防御：值参数化不现实（DuckDB线程限制），因此维度值走
    dimension_values 白名单 + 引号转义双保险；标识符全部来自 spec 声明。
    """
    spec = spec or DEFAULT_SPEC
    metric = spec.metrics.get(dsl.metric)
    if metric is None:
        raise CompileError(f"未知指标: {dsl.metric}（数据集 {spec.name} 不含该指标）")
    scope = ROLE_SCOPES.get(role)
    if scope is None and role != "boss":
        raise CompileError(f"未知角色: {role}")

    def _dim(d: str) -> str:
        expr = spec.dimensions.get(d)
        if expr is None:
            raise CompileError(f"未知维度: {d}（数据集 {spec.name} 不支持）")
        return expr

    # 情景一致性守门（宁缺毋滥）：假设系数必须落在被查询指标上——
    # 调整目标 ≠ 查询指标时系数没有语义落点（如"调订单量系数却查销售额"），拒编译
    if dsl.scenario is not None:
        for a in dsl.scenario.adjustments:
            if a.field != dsl.metric:
                raise CompileError(
                    f"情景调整目标 {a.field} 与查询指标 {dsl.metric} 不一致（假设系数必须作用于被查询指标）"
                )

    # 维度列在前，指标值在后；scenario 存在时仅在 SELECT 层乘假设系数
    # （WHERE 历史数据原样——what-if 是假设参数重算，不改数据范围）
    value_expr = metric.expr
    if dsl.scenario is not None:
        value_expr = f"({metric.expr}) * {dsl.scenario.factor_sql()}"
    selects = [f"{_dim(d)} AS {d}" for d in dsl.dimensions] + [f"{value_expr} AS value"]
    group_by = [_dim(d) for d in dsl.dimensions]

    conds: list[str] = []
    conds.append(dsl.time.to_sql(spec.time_field, spec.end_month))
    if scope is not None:
        scope_expr = spec.dimensions.get(_SCOPE_DIM)
        if scope_expr is None:
            raise CompileError(f"数据集 {spec.name} 未定义行级权限维度 {_SCOPE_DIM}")
        vals = ", ".join(_q(v) for v in scope)
        conds.append(f"{scope_expr} IN ({vals})")
    for f in dsl.filters:
        col = spec.filter_fields.get(f.field)
        if col is None:
            raise CompileError(f"未知过滤字段: {f.field}（数据集 {spec.name} 不支持）")
        if f.op in ("in", "not in"):
            if not isinstance(f.value, list) or not f.value:
                raise CompileError(f"filter {f.field} {f.op} 需要非空列表值")
            vals = ", ".join(_q(v) for v in f.value)
            conds.append(f"{col} {f.op.upper()} ({vals})")
        elif isinstance(f.value, list):
            raise CompileError(f"filter {f.field} {f.op} 不接受列表")
        else:
            conds.append(f"{col} {f.op} {_q(f.value)}")

    sql = f"SELECT {', '.join(selects)}\nFROM {spec.base_from}\nWHERE {' AND '.join(conds)}"
    if group_by:
        sql += "\nGROUP BY " + ", ".join(str(g) for g in group_by)
    ob = dsl.order_by or OrderBy(metric=dsl.metric, direction="desc")
    sql += f"\nORDER BY value {ob.direction.upper()}"
    limit = min(dsl.limit or 100, MAX_LIMIT)
    sql += f"\nLIMIT {limit}"

    caliber = f"指标口径｜{metric.name}：{metric.caliber}"
    if dsl.scenario is not None:
        caliber += f"；情景假设：{dsl.scenario.describe(metric.name)}（假设系数重算历史数据，非预测）"
    caliber += f"；权限范围：{'+'.join(scope)}（角色 {role}）" if scope else ""
    return sql, caliber


def _q(v: Any) -> str:
    """白名单校验 + 转义。数字直出；字符串校验枚举/格式后加引号。"""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(v)
    s = str(v).replace("'", "''")
    return f"'{s}'"


def validate_filter_values(dsl: QueryDSL, spec: DatasetSpec | None = None) -> list[str]:
    """对枚举维度做取值校验，返回问题列表（clarifier/sql 修复循环用）。"""
    spec = spec or DEFAULT_SPEC
    problems = []
    for f in dsl.filters:
        allowed = spec.dimension_values.get(f.field)
        if not allowed:
            continue
        vals = f.value if isinstance(f.value, list) else [f.value]
        for v in vals:
            if str(v) not in allowed:
                problems.append(f"过滤值 {f.field}={v} 不在数据集取值内（可选：{allowed}）")
    return problems
