"""构建扩容评测集（eval/dataset_v5_1000.json，[1B7] 任务）：冻结 v4_600 600 条逐 dict 保留 + 新增 400 条。

纪律（对照 [1B6] 样板 scripts/build_dataset_v4_600.py 同款，任务卡 [1B7] askbi 评测再扩容车道）：
- 冻结的 eval/dataset_v4_600.json 一个字节不改——本脚本只读它；构建产物内冻结条目
  与源文件**逐 dict 相等**（程序化校验，任何漂移立即报错），总数断言 1000 条；
- 新条目金标一律 compile_sql 生成，禁止手写 SQL；跨源（coffee/saas）条目走
  compile_sql(spec=对应 SPEC) 路径（build_dsl(spec_dict, SPEC) 校验）；
- 构建期自检（四重，v4 同款全保留）：
  1. query：mock 解析器重答每道新 query 题，与金标同库执行比对（LIMIT 剥离口径）；
     what-if 条目（假设系数）的重答解析自带 scenario，SELECT 层系数一并比对；
  2. clarify/refusal：mock clarifier 实判 verdict 与期望 kind 一致（dataset 随条目走）；
  3. drill：mock 解析可产出合法 DSL（build_dsl 不抛 + validate_filter_values 无非法
     取值——较 v4 加严）且路由为 heavy（drill 判分依赖 full 链路的叙述+QA）；
  4. query 金标 LIMIT 截断边界 strict 断言（app/eval/limit_invariant.py，AB-29）：
     冻结 378 条（gold_sql 逐字取自冻结源文件）+ 新增 252 条逐条 fail-fast，
     跨源条目按对应 spec 库断言。
- 新题与冻结 600 题问题串零重复 + 新题集合内部同数据源零重复；同题跨源**三连**
  （同业务问题在 ecommerce×coffee×saas 各一条）是本批显式维度，按组断言齐备；
- 新条目带 batch 字段标注批次来源；coffee/saas 条目额外带 dataset 字段（runner 评测期
  按条目切源：判分库与生成链路都随 spec 走，见 app/eval/runner.py——机制 v4 已收口，
  本批只是把切源矩阵从 coffee 扩到 coffee+saas 双源）。

新增 400 条分类配比（实读 v4_600 全集现状取整）：v4 现状 query 378（63%）/
drill 74（12.33%）/ clarify 76（12.67%）/ refusal 72（12%）
→ 400 × 配比 = query 252 / drill 49 / clarify 51 / refusal 48。

新维度空间（v4 未覆盖的组合）：
- 三过滤 AND 组合（v4 仅双过滤）：三值过滤纯查 / ×分组 / ×显式区间 ×32；
- 过滤×scenario 组合（复用 [1B7] what-if 机制）：假设系数×过滤 / ×分组 /
  ×过滤×分组 / ×时间窗 ×24（假设句式只落历史语境，预测拒答边界不动）；
- 跨源三源变体扩展：v4 的同题 ecommerce×coffee 成对升级为 ecommerce×coffee×saas
  **三连** ×14 组 ×3 源 = 42 条（每条带 dataset 字段按条目切源，判分库随 spec 走；
  三连题面只用三源共享词表：毛利额/毛利率指标 × region 过滤 × channel/region 分组）；
- clarify 深化（两轮 clarify 链）：单轮集能钉的是"会触发第二轮澄清"的问题形态——
  指标模糊 / 时间模糊 / 双模糊三支路 ×51（mock clarifier 实判 verdict=clarify；
  多轮挂起-恢复链由 multiturn 系列集覆盖，本集不重复其机制）；
- drill 深化（双维下钻）：双维分组下钻 / 双过滤 drill / 三过滤 drill /
  drill×显式区间 / drill×趋势 / role 变体 drill ×49；
- 其余为 v4 组合空间的补位：TopN×双过滤/区间/asc、趋势×双三过滤、
  between×双过滤×分组、极值×组合、role 变体金标深化、单指标×时间、单维分组。

措辞全部先经 mock 探针验证解析形态再定稿（探针-修正迭代记录见本批提交信息；
v3 152 条/v4 300 条同密度）。

用法（项目根，须用 askbi/.venv/Scripts/python.exe）：
    python scripts/build_dataset_v5_1000.py            # 构建 + 自检，写入 eval/dataset_v5_1000.json
    python scripts/build_dataset_v5_1000.py --check    # 只自检 + 完整性校验，不写盘
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.agents.nodes import route_node
from app.data.dsl import build_dsl, compile_sql, validate_filter_values
from app.data.registry import get_spec
from app.data.sandbox import execute_sync
from app.eval.limit_invariant import limit_boundary_strict
from app.llm.mock import _clarifier, _parse_question

FROZEN = ROOT / "eval" / "dataset_v4_600.json"
TARGET = ROOT / "eval" / "dataset_v5_1000.json"


def dsl(
    metric: str,
    dims: list[str] | None = None,
    filters: list[tuple[str, object]] | None = None,
    time: dict | None = None,
    limit: int | None = None,
    direction: str | None = None,
    scenario: list[dict] | None = None,
) -> dict:
    """意图 DSL 简写构造器（与 build_dataset_v4_600.py 同形 + [1B7] scenario 扩展）。

    filters 顺序必须与 mock 解析器 filter_keywords 遍历序一致（region → category
    → channel → member_level），dims 顺序必须与 dim_keywords 遍历序一致
    （category → subcategory → region → province → city → channel → member_level，
    趋势维 month 恒在最前），否则 mock 重答 SQL 与金标逐字不同（[1B4] 探针教训）。
    scenario：假设调整列表（[1B7] what-if）——金标与 mock 重答都必须携带同系数，
    SELECT 层乘系数一并比对；调整目标恒为查询指标（compile 期守门）。
    """
    out: dict = {
        "intent": "aggregate",
        "metric": metric,
        "dimensions": dims or [],
        "filters": [{"field": f, "op": "in" if isinstance(v, list) else "=", "value": v}
                    for f, v in (filters or [])],
        "time": time or {"mode": "all"},
        "order_by": {"metric": metric, "direction": direction or "desc"},
        "limit": limit,
    }
    if scenario is not None:
        out["scenario"] = {"adjustments": scenario}
    return out


def adj(field: str, value: float, op: str = "percent") -> dict:
    """假设系数简写：adj("revenue", 10) = 销售额 +10%。"""
    return {"field": field, "op": op, "value": value}


L1 = {"mode": "last_n_months", "n": 1}
L3 = {"mode": "last_n_months", "n": 3}
L6 = {"mode": "last_n_months", "n": 6}
L12 = {"mode": "last_n_months", "n": 12}
L24 = {"mode": "last_n_months", "n": 24}
BT = lambda s, e: {"mode": "between", "start": s, "end": e}

# 新增条目：(id, kind, question, dsl | None, role, split, dataset)
# dataset：None = 默认电商源；"coffee"/"saas" = 跨源三连变体（金标 spec=对应 SPEC，
# 评测期 runner 按条目切源）。措辞全部先经 mock 探针验证解析形态再定稿；
# 配比按 v4_600 现状取整：query 252 / drill 49 / clarify 51 / refusal 48。
NEW_SPECS: list[tuple[str, str, str, dict | None, str, str, str | None]] = [
    # ---- query ×252 ----
    # A. 三过滤 AND 组合 ×32（三个过滤条件取自不同维度字段，v4 仅双过滤）
    # A1 纯三过滤 ×20
    ("v5-601", "query", "上月华北地区食品品类直播渠道的毛利额",
     dsl("gross_margin", filters=[("region", "华北"), ("category", "食品"), ("channel", "直播")], time=L1), "boss", "main", None),
    ("v5-602", "query", "近3个月华东地区家居品类官网渠道的净销售额",
     dsl("net_revenue", filters=[("region", "华东"), ("category", "家居"), ("channel", "官网")], time=L3), "boss", "main", None),
    ("v5-603", "query", "上月华南地区美妆品类社交渠道的销售额",
     dsl("revenue", filters=[("region", "华南"), ("category", "美妆"), ("channel", "社交")], time=L1), "boss", "main", None),
    ("v5-604", "query", "近6个月西南地区运动品类搜索渠道的订单量",
     dsl("order_count", filters=[("region", "西南"), ("category", "运动"), ("channel", "搜索")], time=L6), "boss", "main", None),
    ("v5-605", "query", "上月东北地区食品品类推荐渠道的销量",
     dsl("item_quantity", filters=[("region", "东北"), ("category", "食品"), ("channel", "推荐")], time=L1), "boss", "main", None),
    ("v5-606", "query", "近12个月华中地区数码品类直播渠道的购买客户数",
     dsl("customer_count", filters=[("region", "华中"), ("category", "数码"), ("channel", "直播")], time=L12), "boss", "main", None),
    ("v5-607", "query", "上月西北地区服饰品类官网渠道的毛利额",
     dsl("gross_margin", filters=[("region", "西北"), ("category", "服饰"), ("channel", "官网")], time=L1), "boss", "main", None),
    ("v5-608", "query", "近3个月华北地区家居品类社交渠道的客单价",
     dsl("avg_order_value", filters=[("region", "华北"), ("category", "家居"), ("channel", "社交")], time=L3), "boss", "main", None),
    ("v5-609", "query", "上月华东地区美妆品类金卡会员的净销售额",
     dsl("net_revenue", filters=[("region", "华东"), ("category", "美妆"), ("member_level", "金卡")], time=L1), "boss", "main", None),
    ("v5-610", "query", "近6个月华北地区食品品类银卡会员的订单量",
     dsl("order_count", filters=[("region", "华北"), ("category", "食品"), ("member_level", "银卡")], time=L6), "boss", "main", None),
    ("v5-611", "query", "上月华南地区家居品类黑卡会员的毛利率",
     dsl("gross_margin_rate", filters=[("region", "华南"), ("category", "家居"), ("member_level", "黑卡")], time=L1), "boss", "main", None),
    ("v5-612", "query", "近12个月西南地区运动品类普通会员的客单价",
     dsl("avg_order_value", filters=[("region", "西南"), ("category", "运动"), ("member_level", "普通")], time=L12), "boss", "main", None),
    ("v5-613", "query", "上月华东地区搜索渠道银卡会员的毛利额",
     dsl("gross_margin", filters=[("region", "华东"), ("channel", "搜索"), ("member_level", "银卡")], time=L1), "boss", "main", None),
    ("v5-614", "query", "近3个月华北地区直播渠道金卡会员的净销售额",
     dsl("net_revenue", filters=[("region", "华北"), ("channel", "直播"), ("member_level", "金卡")], time=L3), "boss", "main", None),
    ("v5-615", "query", "上月华南地区社交渠道普通会员的销量",
     dsl("item_quantity", filters=[("region", "华南"), ("channel", "社交"), ("member_level", "普通")], time=L1), "boss", "main", None),
    ("v5-616", "query", "近6个月西南地区官网渠道黑卡会员的购买客户数",
     dsl("customer_count", filters=[("region", "西南"), ("channel", "官网"), ("member_level", "黑卡")], time=L6), "boss", "main", None),
    ("v5-617", "query", "上月食品品类直播渠道银卡会员的净销售额",
     dsl("net_revenue", filters=[("category", "食品"), ("channel", "直播"), ("member_level", "银卡")], time=L1), "boss", "main", None),
    ("v5-618", "query", "近3个月美妆品类搜索渠道金卡会员的订单量",
     dsl("order_count", filters=[("category", "美妆"), ("channel", "搜索"), ("member_level", "金卡")], time=L3), "boss", "main", None),
    ("v5-619", "query", "上月家居品类官网渠道普通会员的毛利额",
     dsl("gross_margin", filters=[("category", "家居"), ("channel", "官网"), ("member_level", "普通")], time=L1), "boss", "main", None),
    ("v5-620", "query", "近12个月运动品类社交渠道黑卡会员的毛利率",
     dsl("gross_margin_rate", filters=[("category", "运动"), ("channel", "社交"), ("member_level", "黑卡")], time=L12), "boss", "main", None),
    # A2 三过滤×分组 ×6
    ("v5-621", "query", "上月华北地区食品品类直播渠道各会员等级的销售额",
     dsl("revenue", dims=["member_level"], filters=[("region", "华北"), ("category", "食品"), ("channel", "直播")], time=L1), "boss", "main", None),
    ("v5-622", "query", "近3个月华东地区美妆品类搜索渠道各城市的净销售额",
     dsl("net_revenue", dims=["city"], filters=[("region", "华东"), ("category", "美妆"), ("channel", "搜索")], time=L3), "boss", "main", None),
    ("v5-623", "query", "上月华南地区家居品类官网渠道各细分品类的毛利额",
     dsl("gross_margin", dims=["subcategory"], filters=[("region", "华南"), ("category", "家居"), ("channel", "官网")], time=L1), "boss", "main", None),
    ("v5-624", "query", "近6个月西南地区运动品类社交渠道各省份的销量",
     dsl("item_quantity", dims=["province"], filters=[("region", "西南"), ("category", "运动"), ("channel", "社交")], time=L6), "boss", "main", None),
    ("v5-625", "query", "上月东北地区数码品类推荐渠道各会员等级的订单量",
     dsl("order_count", dims=["member_level"], filters=[("region", "东北"), ("category", "数码"), ("channel", "推荐")], time=L1), "boss", "main", None),
    ("v5-626", "query", "近12个月华中地区家居品类直播渠道各城市的购买客户数",
     dsl("customer_count", dims=["city"], filters=[("region", "华中"), ("category", "家居"), ("channel", "直播")], time=L12), "boss", "main", None),
    # A3 三过滤×显式区间 ×6
    ("v5-627", "query", "2025年1月到6月华北地区食品品类直播渠道的毛利额",
     dsl("gross_margin", filters=[("region", "华北"), ("category", "食品"), ("channel", "直播")], time=BT("2025-01", "2025-06")), "boss", "main", None),
    ("v5-628", "query", "2025年3月到8月华东地区美妆品类搜索渠道的净销售额",
     dsl("net_revenue", filters=[("region", "华东"), ("category", "美妆"), ("channel", "搜索")], time=BT("2025-03", "2025-08")), "boss", "main", None),
    ("v5-629", "query", "2024年11月到2025年4月华南地区家居品类官网渠道的销售额",
     dsl("revenue", filters=[("region", "华南"), ("category", "家居"), ("channel", "官网")], time=BT("2024-11", "2025-04")), "boss", "main", None),
    ("v5-630", "query", "2025年5月到2025年10月华北地区运动品类直播渠道的订单量",
     dsl("order_count", filters=[("region", "华北"), ("category", "运动"), ("channel", "直播")], time=BT("2025-05", "2025-10")), "boss", "main", None),
    ("v5-631", "query", "2025年2月到2025年7月西南地区食品品类社交渠道的销量",
     dsl("item_quantity", filters=[("region", "西南"), ("category", "食品"), ("channel", "社交")], time=BT("2025-02", "2025-07")), "boss", "main", None),
    ("v5-632", "query", "2025年6月到2026年1月华中地区美妆品类官网渠道的毛利率",
     dsl("gross_margin_rate", filters=[("region", "华中"), ("category", "美妆"), ("channel", "官网")], time=BT("2025-06", "2026-01")), "boss", "main", None),
    # B. 过滤×scenario 组合 ×24（复用 [1B7] what-if 机制：假设系数只落历史语境）
    # B1 scenario×过滤 ×8
    ("v5-633", "query", "假如华北地区销售额增长15%，华北的销售额是多少",
     dsl("revenue", filters=[("region", "华北")], scenario=[adj("revenue", 15)]), "boss", "main", None),
    ("v5-634", "query", "假如华东地区毛利额提高8%，华东的毛利额是多少",
     dsl("gross_margin", filters=[("region", "华东")], scenario=[adj("gross_margin", 8)]), "boss", "main", None),
    ("v5-635", "query", "假如华南地区订单量减少10%，华南的订单量是多少",
     dsl("order_count", filters=[("region", "华南")], scenario=[adj("order_count", -10)]), "boss", "main", None),
    ("v5-636", "query", "假如美妆品类净销售额增长20%，美妆品类的净销售额是多少",
     dsl("net_revenue", filters=[("category", "美妆")], scenario=[adj("net_revenue", 20)]), "boss", "main", None),
    ("v5-637", "query", "假如家居品类客单价提高5%，家居品类的客单价是多少",
     dsl("avg_order_value", filters=[("category", "家居")], scenario=[adj("avg_order_value", 5)]), "boss", "main", None),
    ("v5-638", "query", "假如食品品类销量降低12%，食品品类的销量是多少",
     dsl("item_quantity", filters=[("category", "食品")], scenario=[adj("item_quantity", -12)]), "boss", "main", None),
    ("v5-639", "query", "假如西南地区毛利率提高6%，西南的毛利率是多少",
     dsl("gross_margin_rate", filters=[("region", "西南")], scenario=[adj("gross_margin_rate", 6)]), "boss", "main", None),
    ("v5-640", "query", "假如黑卡会员购买客户数增加8%，黑卡会员的购买客户数是多少",
     dsl("customer_count", filters=[("member_level", "黑卡")], scenario=[adj("customer_count", 8)]), "boss", "main", None),
    # B2 scenario×分组 ×8
    ("v5-641", "query", "假如销售额提高10%，各区域的销售额分别是多少",
     dsl("revenue", dims=["region"], scenario=[adj("revenue", 10)]), "boss", "main", None),
    ("v5-642", "query", "假如销售额降低5%，各渠道的销售额分别是多少",
     dsl("revenue", dims=["channel"], scenario=[adj("revenue", -5)]), "boss", "main", None),
    ("v5-643", "query", "假如毛利额增长12%，各品类的毛利额分别是多少",
     dsl("gross_margin", dims=["category"], scenario=[adj("gross_margin", 12)]), "boss", "main", None),
    ("v5-644", "query", "假如毛利率提高4%，各区域的毛利率分别是多少",
     dsl("gross_margin_rate", dims=["region"], scenario=[adj("gross_margin_rate", 4)]), "boss", "main", None),
    ("v5-645", "query", "假如订单量增长8%，各渠道的订单量分别是多少",
     dsl("order_count", dims=["channel"], scenario=[adj("order_count", 8)]), "boss", "main", None),
    ("v5-646", "query", "假如净销售额提高15%，各品类的净销售额分别是多少",
     dsl("net_revenue", dims=["category"], scenario=[adj("net_revenue", 15)]), "boss", "main", None),
    ("v5-647", "query", "假如销量乘以1.2，各区域的销量分别是多少",
     dsl("item_quantity", dims=["region"], scenario=[adj("item_quantity", 1.2, op="multiply")]), "boss", "main", None),
    ("v5-648", "query", "假如客单价提高6%，各会员等级的客单价分别是多少",
     dsl("avg_order_value", dims=["member_level"], scenario=[adj("avg_order_value", 6)]), "boss", "main", None),
    # B3 scenario×过滤×分组 ×4
    ("v5-649", "query", "假如华南地区销售额提高10%，各渠道的销售额分别是多少",
     dsl("revenue", dims=["channel"], filters=[("region", "华南")], scenario=[adj("revenue", 10)]), "boss", "main", None),
    ("v5-650", "query", "假如食品品类毛利额增长8%，各区域的毛利额分别是多少",
     dsl("gross_margin", dims=["region"], filters=[("category", "食品")], scenario=[adj("gross_margin", 8)]), "boss", "main", None),
    ("v5-651", "query", "假如华北地区净销售额降低5%，各品类的净销售额分别是多少",
     dsl("net_revenue", dims=["category"], filters=[("region", "华北")], scenario=[adj("net_revenue", -5)]), "boss", "main", None),
    ("v5-652", "query", "假如直播渠道客单价提高5%，各会员等级的客单价分别是多少",
     dsl("avg_order_value", dims=["member_level"], filters=[("channel", "直播")], scenario=[adj("avg_order_value", 5)]), "boss", "main", None),
    # B4 scenario×时间窗 ×4
    ("v5-653", "query", "假如近3个月毛利额提高10%，这期间的毛利额是多少",
     dsl("gross_margin", time=L3, scenario=[adj("gross_margin", 10)]), "boss", "main", None),
    ("v5-654", "query", "假如2025年1月到6月的净销售额提高12%，这期间的净销售额是多少",
     dsl("net_revenue", time=BT("2025-01", "2025-06"), scenario=[adj("net_revenue", 12)]), "boss", "main", None),
    ("v5-655", "query", "假如上月销售额乘以1.5，上月的销售额是多少",
     dsl("revenue", time=L1, scenario=[adj("revenue", 1.5, op="multiply")]), "boss", "main", None),
    ("v5-656", "query", "假如近12个月订单量提高20%再降低5%，这期间的订单量是多少",
     dsl("order_count", time=L12, scenario=[adj("order_count", 20), adj("order_count", -5)]), "boss", "main", None),
    # C. 跨源三源变体 ×14 组 ×3 源 = 42（同题 ecommerce×coffee×saas 三连；
    #    题面只用三源共享词表：毛利额/毛利率 × region 过滤 × channel/region 分组；
    #    金标 compile_sql(spec=各源)，评测期 runner 按条目 dataset 切源）
    ("v5-657", "query", "上月各渠道的毛利额",
     dsl("gross_margin", dims=["channel"], time=L1), "boss", "main", None),
    ("v5-658", "query", "上月各渠道的毛利额",
     dsl("gross_margin", dims=["channel"], time=L1), "boss", "main", "coffee"),
    ("v5-659", "query", "上月各渠道的毛利额",
     dsl("gross_margin", dims=["channel"], time=L1), "boss", "main", "saas"),
    ("v5-660", "query", "近3个月毛利率",
     dsl("gross_margin_rate", time=L3), "boss", "main", None),
    ("v5-661", "query", "近3个月毛利率",
     dsl("gross_margin_rate", time=L3), "boss", "main", "coffee"),
    ("v5-662", "query", "近3个月毛利率",
     dsl("gross_margin_rate", time=L3), "boss", "main", "saas"),
    ("v5-663", "query", "近6个月各区域的毛利率",
     dsl("gross_margin_rate", dims=["region"], time=L6), "boss", "main", None),
    ("v5-664", "query", "近6个月各区域的毛利率",
     dsl("gross_margin_rate", dims=["region"], time=L6), "boss", "main", "coffee"),
    ("v5-665", "query", "近6个月各区域的毛利率",
     dsl("gross_margin_rate", dims=["region"], time=L6), "boss", "main", "saas"),
    ("v5-666", "query", "华南地区上月毛利额",
     dsl("gross_margin", filters=[("region", "华南")], time=L1), "boss", "main", None),
    ("v5-667", "query", "华南地区上月毛利额",
     dsl("gross_margin", filters=[("region", "华南")], time=L1), "boss", "main", "coffee"),
    ("v5-668", "query", "华南地区上月毛利额",
     dsl("gross_margin", filters=[("region", "华南")], time=L1), "boss", "main", "saas"),
    ("v5-669", "query", "2025年2月到7月的毛利率",
     dsl("gross_margin_rate", time=BT("2025-02", "2025-07")), "boss", "main", None),
    ("v5-670", "query", "2025年2月到7月的毛利率",
     dsl("gross_margin_rate", time=BT("2025-02", "2025-07")), "boss", "main", "coffee"),
    ("v5-671", "query", "2025年2月到7月的毛利率",
     dsl("gross_margin_rate", time=BT("2025-02", "2025-07")), "boss", "main", "saas"),
    ("v5-672", "query", "近12个月各渠道的毛利率",
     dsl("gross_margin_rate", dims=["channel"], time=L12), "boss", "main", None),
    ("v5-673", "query", "近12个月各渠道的毛利率",
     dsl("gross_margin_rate", dims=["channel"], time=L12), "boss", "main", "coffee"),
    ("v5-674", "query", "近12个月各渠道的毛利率",
     dsl("gross_margin_rate", dims=["channel"], time=L12), "boss", "main", "saas"),
    ("v5-675", "query", "近3个月各区域各渠道的毛利额",
     dsl("gross_margin", dims=["region", "channel"], time=L3), "boss", "main", None),
    ("v5-676", "query", "近3个月各区域各渠道的毛利额",
     dsl("gross_margin", dims=["region", "channel"], time=L3), "boss", "main", "coffee"),
    ("v5-677", "query", "近3个月各区域各渠道的毛利额",
     dsl("gross_margin", dims=["region", "channel"], time=L3), "boss", "main", "saas"),
    ("v5-678", "query", "近6个月毛利额趋势",
     dsl("gross_margin", dims=["month"], time=L6), "boss", "main", None),
    ("v5-679", "query", "近6个月毛利额趋势",
     dsl("gross_margin", dims=["month"], time=L6), "boss", "main", "coffee"),
    ("v5-680", "query", "近6个月毛利额趋势",
     dsl("gross_margin", dims=["month"], time=L6), "boss", "main", "saas"),
    ("v5-681", "query", "上月毛利额前5的大区",
     dsl("gross_margin", dims=["region"], time=L1, limit=5), "boss", "main", None),
    ("v5-682", "query", "上月毛利额前5的大区",
     dsl("gross_margin", dims=["region"], time=L1, limit=5), "boss", "main", "coffee"),
    ("v5-683", "query", "上月毛利额前5的大区",
     dsl("gross_margin", dims=["region"], time=L1, limit=5), "boss", "main", "saas"),
    ("v5-684", "query", "近3个月华北地区的毛利率",
     dsl("gross_margin_rate", filters=[("region", "华北")], time=L3), "boss", "main", None),
    ("v5-685", "query", "近3个月华北地区的毛利率",
     dsl("gross_margin_rate", filters=[("region", "华北")], time=L3), "boss", "main", "coffee"),
    ("v5-686", "query", "近3个月华北地区的毛利率",
     dsl("gross_margin_rate", filters=[("region", "华北")], time=L3), "boss", "main", "saas"),
    ("v5-687", "query", "上月各渠道的毛利率",
     dsl("gross_margin_rate", dims=["channel"], time=L1), "boss", "main", None),
    ("v5-688", "query", "上月各渠道的毛利率",
     dsl("gross_margin_rate", dims=["channel"], time=L1), "boss", "main", "coffee"),
    ("v5-689", "query", "上月各渠道的毛利率",
     dsl("gross_margin_rate", dims=["channel"], time=L1), "boss", "main", "saas"),
    ("v5-690", "query", "近6个月华东地区各渠道的毛利额",
     dsl("gross_margin", dims=["channel"], filters=[("region", "华东")], time=L6), "boss", "main", None),
    ("v5-691", "query", "近6个月华东地区各渠道的毛利额",
     dsl("gross_margin", dims=["channel"], filters=[("region", "华东")], time=L6), "boss", "main", "coffee"),
    ("v5-692", "query", "近6个月华东地区各渠道的毛利额",
     dsl("gross_margin", dims=["channel"], filters=[("region", "华东")], time=L6), "boss", "main", "saas"),
    ("v5-693", "query", "近12个月各区域的毛利额",
     dsl("gross_margin", dims=["region"], time=L12), "boss", "main", None),
    ("v5-694", "query", "近12个月各区域的毛利额",
     dsl("gross_margin", dims=["region"], time=L12), "boss", "main", "coffee"),
    ("v5-695", "query", "近12个月各区域的毛利额",
     dsl("gross_margin", dims=["region"], time=L12), "boss", "main", "saas"),
    ("v5-696", "query", "近12个月各渠道的毛利额",
     dsl("gross_margin", dims=["channel"], time=L12), "boss", "main", None),
    ("v5-697", "query", "近12个月各渠道的毛利额",
     dsl("gross_margin", dims=["channel"], time=L12), "boss", "main", "coffee"),
    ("v5-698", "query", "近12个月各渠道的毛利额",
     dsl("gross_margin", dims=["channel"], time=L12), "boss", "main", "saas"),
    # D. TopN 深化 ×16（limit×双过滤 / ×显式区间 / ×asc）
    ("v5-699", "query", "上月食品品类直播渠道销售额前5的城市",
     dsl("revenue", dims=["city"], filters=[("category", "食品"), ("channel", "直播")], time=L1, limit=5), "boss", "main", None),
    ("v5-700", "query", "近3个月华北地区净销售额前3的城市",
     dsl("net_revenue", dims=["city"], filters=[("region", "华北")], time=L3, limit=3), "boss", "main", None),
    ("v5-701", "query", "上月美妆品类毛利额前5的省份",
     dsl("gross_margin", dims=["province"], filters=[("category", "美妆")], time=L1, limit=5), "boss", "main", None),
    ("v5-702", "query", "近6个月官网渠道订单量前10的城市",
     dsl("order_count", dims=["city"], filters=[("channel", "官网")], time=L6, limit=10), "boss", "main", None),
    ("v5-703", "query", "上月银卡会员销售额前5的品类",
     dsl("revenue", dims=["category"], filters=[("member_level", "银卡")], time=L1, limit=5), "boss", "main", None),
    ("v5-704", "query", "近12个月华南地区销量前3的细分品类",
     dsl("item_quantity", dims=["subcategory"], filters=[("region", "华南")], time=L12, limit=3), "boss", "main", None),
    ("v5-705", "query", "2025年1月到6月净销售额前10的城市",
     dsl("net_revenue", dims=["city"], time=BT("2025-01", "2025-06"), limit=10), "boss", "main", None),
    ("v5-706", "query", "2025年3月到8月毛利额前5的省份",
     dsl("gross_margin", dims=["province"], time=BT("2025-03", "2025-08"), limit=5), "boss", "main", None),
    ("v5-707", "query", "2024年12月到2025年5月销售额前3的渠道",
     dsl("revenue", dims=["channel"], time=BT("2024-12", "2025-05"), limit=3), "boss", "main", None),
    ("v5-708", "query", "2025年6月到2026年1月订单量前10的大区",
     dsl("order_count", dims=["region"], time=BT("2025-06", "2026-01"), limit=10), "boss", "main", None),
    ("v5-709", "query", "上月退货率最低的前3个城市",
     dsl("refund_rate", dims=["city"], time=L1, limit=3, direction="asc"), "boss", "main", None),
    ("v5-710", "query", "近6个月客单价最低的前5的品类",
     dsl("avg_order_value", dims=["category"], time=L6, limit=5, direction="asc"), "boss", "main", None),
    ("v5-711", "query", "上月退货率最低的前5的省份",
     dsl("refund_rate", dims=["province"], time=L1, limit=5, direction="asc"), "boss", "main", None),
    ("v5-712", "query", "近3个月客单价最低的前3的渠道",
     dsl("avg_order_value", dims=["channel"], time=L3, limit=3, direction="asc"), "boss", "main", None),
    ("v5-713", "query", "上月退货率最低的前10的城市",
     dsl("refund_rate", dims=["city"], time=L1, limit=10, direction="asc"), "boss", "main", None),
    ("v5-714", "query", "近12个月客单价最低的前5的省份",
     dsl("avg_order_value", dims=["province"], time=L12, limit=5, direction="asc"), "boss", "main", None),
    # E. 趋势×过滤深化 ×20（趋势×双过滤 / ×三过滤 / 双维趋势×过滤 / ×显式区间）
    ("v5-715", "query", "近12个月食品品类直播渠道的销售额趋势",
     dsl("revenue", dims=["month"], filters=[("category", "食品"), ("channel", "直播")], time=L12), "boss", "main", None),
    ("v5-716", "query", "近6个月华北地区官网渠道的毛利额趋势",
     dsl("gross_margin", dims=["month"], filters=[("region", "华北"), ("channel", "官网")], time=L6), "boss", "main", None),
    ("v5-717", "query", "近12个月银卡会员社交渠道的净销售额趋势",
     dsl("net_revenue", dims=["month"], filters=[("member_level", "银卡"), ("channel", "社交")], time=L12), "boss", "main", None),
    ("v5-718", "query", "近3个月家居品类搜索渠道的订单量趋势",
     dsl("order_count", dims=["month"], filters=[("category", "家居"), ("channel", "搜索")], time=L3), "boss", "main", None),
    ("v5-719", "query", "近6个月金卡会员直播渠道的客单价趋势",
     dsl("avg_order_value", dims=["month"], filters=[("member_level", "金卡"), ("channel", "直播")], time=L6), "boss", "main", None),
    ("v5-720", "query", "近12个月华东地区美妆品类的销量趋势",
     dsl("item_quantity", dims=["month"], filters=[("region", "华东"), ("category", "美妆")], time=L12), "boss", "main", None),
    ("v5-721", "query", "近12个月华北地区食品品类直播渠道的毛利额趋势",
     dsl("gross_margin", dims=["month"], filters=[("region", "华北"), ("category", "食品"), ("channel", "直播")], time=L12), "boss", "main", None),
    ("v5-722", "query", "近6个月华南地区美妆品类搜索渠道的销售额趋势",
     dsl("revenue", dims=["month"], filters=[("region", "华南"), ("category", "美妆"), ("channel", "搜索")], time=L6), "boss", "main", None),
    ("v5-723", "query", "近3个月华东地区家居品类官网渠道的净销售额趋势",
     dsl("net_revenue", dims=["month"], filters=[("region", "华东"), ("category", "家居"), ("channel", "官网")], time=L3), "boss", "main", None),
    ("v5-724", "query", "近12个月西南地区运动品类社交渠道的销量趋势",
     dsl("item_quantity", dims=["month"], filters=[("region", "西南"), ("category", "运动"), ("channel", "社交")], time=L12), "boss", "main", None),
    ("v5-725", "query", "近6个月华北地区各品类销售额趋势",
     dsl("revenue", dims=["month", "category"], filters=[("region", "华北")], time=L6), "boss", "main", None),
    ("v5-726", "query", "近12个月食品品类各渠道毛利额趋势",
     dsl("gross_margin", dims=["month", "channel"], filters=[("category", "食品")], time=L12), "boss", "main", None),
    ("v5-727", "query", "近6个月银卡会员各区域的订单量趋势",
     dsl("order_count", dims=["month", "region"], filters=[("member_level", "银卡")], time=L6), "boss", "main", None),
    ("v5-728", "query", "近3个月官网渠道各会员等级客单价趋势",
     dsl("avg_order_value", dims=["month", "member_level"], filters=[("channel", "官网")], time=L3), "boss", "main", None),
    ("v5-729", "query", "近12个月直播渠道各细分品类销量趋势",
     dsl("item_quantity", dims=["month", "subcategory"], filters=[("channel", "直播")], time=L12), "boss", "main", None),
    ("v5-730", "query", "近6个月华东地区各城市的购买客户数趋势",
     dsl("customer_count", dims=["month", "city"], filters=[("region", "华东")], time=L6), "boss", "main", None),
    ("v5-731", "query", "2025年1月到6月各渠道销售额趋势",
     dsl("revenue", dims=["month", "channel"], time=BT("2025-01", "2025-06")), "boss", "main", None),
    ("v5-732", "query", "2025年7月到12月各品类毛利率趋势",
     dsl("gross_margin_rate", dims=["month", "category"], time=BT("2025-07", "2025-12")), "boss", "main", None),
    ("v5-733", "query", "2024年10月到2025年3月华北地区销售额趋势",
     dsl("revenue", dims=["month"], filters=[("region", "华北")], time=BT("2024-10", "2025-03")), "boss", "main", None),
    ("v5-734", "query", "2025年4月到2026年3月各区域净销售额趋势",
     dsl("net_revenue", dims=["month", "region"], time=BT("2025-04", "2026-03")), "boss", "main", None),
    # F. 双过滤/between/分组组合深化 ×30
    # F1 between×双过滤 ×10
    ("v5-735", "query", "2025年2月到7月华北地区食品品类的净销售额",
     dsl("net_revenue", filters=[("region", "华北"), ("category", "食品")], time=BT("2025-02", "2025-07")), "boss", "main", None),
    ("v5-736", "query", "2025年3月到8月华东地区官网渠道的毛利额",
     dsl("gross_margin", filters=[("region", "华东"), ("channel", "官网")], time=BT("2025-03", "2025-08")), "boss", "main", None),
    ("v5-737", "query", "2024年12月到2025年5月银卡会员直播渠道的销售额",
     dsl("revenue", filters=[("member_level", "银卡"), ("channel", "直播")], time=BT("2024-12", "2025-05")), "boss", "main", None),
    ("v5-738", "query", "2025年5月到2025年11月美妆品类社交渠道的客单价",
     dsl("avg_order_value", filters=[("category", "美妆"), ("channel", "社交")], time=BT("2025-05", "2025-11")), "boss", "main", None),
    ("v5-739", "query", "2025年1月到2025年9月华南地区家居品类的销量",
     dsl("item_quantity", filters=[("region", "华南"), ("category", "家居")], time=BT("2025-01", "2025-09")), "boss", "main", None),
    ("v5-740", "query", "2025年4月到2025年10月金卡会员搜索渠道的订单量",
     dsl("order_count", filters=[("member_level", "金卡"), ("channel", "搜索")], time=BT("2025-04", "2025-10")), "boss", "main", None),
    ("v5-741", "query", "2024年11月到2025年6月食品品类银卡会员的购买客户数",
     dsl("customer_count", filters=[("category", "食品"), ("member_level", "银卡")], time=BT("2024-11", "2025-06")), "boss", "main", None),
    ("v5-742", "query", "2025年6月到2026年2月西南地区运动品类的毛利率",
     dsl("gross_margin_rate", filters=[("region", "西南"), ("category", "运动")], time=BT("2025-06", "2026-02")), "boss", "main", None),
    ("v5-743", "query", "2025年2月到2025年9月黑卡会员官网渠道的净销售额",
     dsl("net_revenue", filters=[("member_level", "黑卡"), ("channel", "官网")], time=BT("2025-02", "2025-09")), "boss", "main", None),
    ("v5-744", "query", "2025年7月到2026年3月华北地区美妆品类的订单量",
     dsl("order_count", filters=[("region", "华北"), ("category", "美妆")], time=BT("2025-07", "2026-03")), "boss", "main", None),
    # F2 between×双过滤×分组 ×10
    ("v5-745", "query", "2025年1月到6月华北地区食品品类各渠道的销售额",
     dsl("revenue", dims=["channel"], filters=[("region", "华北"), ("category", "食品")], time=BT("2025-01", "2025-06")), "boss", "main", None),
    ("v5-746", "query", "2025年3月到8月华东地区美妆品类各会员等级的毛利额",
     dsl("gross_margin", dims=["member_level"], filters=[("region", "华东"), ("category", "美妆")], time=BT("2025-03", "2025-08")), "boss", "main", None),
    ("v5-747", "query", "2025年5月到2025年12月银卡会员官网渠道各品类的净销售额",
     dsl("net_revenue", dims=["category"], filters=[("member_level", "银卡"), ("channel", "官网")], time=BT("2025-05", "2025-12")), "boss", "main", None),
    ("v5-748", "query", "2024年10月到2025年5月直播渠道食品品类各城市的销量",
     dsl("item_quantity", dims=["city"], filters=[("channel", "直播"), ("category", "食品")], time=BT("2024-10", "2025-05")), "boss", "main", None),
    ("v5-749", "query", "2025年6月到2026年1月华南地区家居品类各省份的订单量",
     dsl("order_count", dims=["province"], filters=[("region", "华南"), ("category", "家居")], time=BT("2025-06", "2026-01")), "boss", "main", None),
    ("v5-750", "query", "2025年2月到2025年8月金卡会员社交渠道各区域的客单价",
     dsl("avg_order_value", dims=["region"], filters=[("member_level", "金卡"), ("channel", "社交")], time=BT("2025-02", "2025-08")), "boss", "main", None),
    ("v5-751", "query", "2025年4月到2025年11月华北地区银卡会员各渠道的毛利额",
     dsl("gross_margin", dims=["channel"], filters=[("region", "华北"), ("member_level", "银卡")], time=BT("2025-04", "2025-11")), "boss", "main", None),
    ("v5-752", "query", "2025年8月到2026年4月食品品类直播渠道各细分品类的销售额",
     dsl("revenue", dims=["subcategory"], filters=[("category", "食品"), ("channel", "直播")], time=BT("2025-08", "2026-04")), "boss", "main", None),
    ("v5-753", "query", "2025年1月到2025年10月西南地区普通会员各品类的购买客户数",
     dsl("customer_count", dims=["category"], filters=[("region", "西南"), ("member_level", "普通")], time=BT("2025-01", "2025-10")), "boss", "main", None),
    ("v5-754", "query", "2025年3月到2026年2月美妆品类搜索渠道各会员等级的毛利率",
     dsl("gross_margin_rate", dims=["member_level"], filters=[("category", "美妆"), ("channel", "搜索")], time=BT("2025-03", "2026-02")), "boss", "main", None),
    # F3 双过滤×分组 ×10
    ("v5-755", "query", "上月银卡会员社交渠道各品类的客单价",
     dsl("avg_order_value", dims=["category"], filters=[("member_level", "银卡"), ("channel", "社交")], time=L1), "boss", "main", None),
    ("v5-756", "query", "近3个月华北地区食品品类各渠道的毛利额",
     dsl("gross_margin", dims=["channel"], filters=[("region", "华北"), ("category", "食品")], time=L3), "boss", "main", None),
    ("v5-757", "query", "上月金卡会员家居品类各区域的净销售额",
     dsl("net_revenue", dims=["region"], filters=[("member_level", "金卡"), ("category", "家居")], time=L1), "boss", "main", None),
    ("v5-758", "query", "近6个月官网渠道美妆品类各会员等级的销量",
     dsl("item_quantity", dims=["member_level"], filters=[("channel", "官网"), ("category", "美妆")], time=L6), "boss", "main", None),
    ("v5-759", "query", "上月直播渠道银卡会员各细分品类的订单量",
     dsl("order_count", dims=["subcategory"], filters=[("channel", "直播"), ("member_level", "银卡")], time=L1), "boss", "main", None),
    ("v5-760", "query", "近12个月华东地区黑卡会员各渠道的购买客户数",
     dsl("customer_count", dims=["channel"], filters=[("region", "华东"), ("member_level", "黑卡")], time=L12), "boss", "main", None),
    ("v5-761", "query", "近3个月搜索渠道食品品类各城市的毛利率",
     dsl("gross_margin_rate", dims=["city"], filters=[("channel", "搜索"), ("category", "食品")], time=L3), "boss", "main", None),
    ("v5-762", "query", "上月华北地区家居品类各省份的销售额",
     dsl("revenue", dims=["province"], filters=[("region", "华北"), ("category", "家居")], time=L1), "boss", "main", None),
    ("v5-763", "query", "近6个月食品品类银卡会员各渠道的净销售额",
     dsl("net_revenue", dims=["channel"], filters=[("category", "食品"), ("member_level", "银卡")], time=L6), "boss", "main", None),
    ("v5-764", "query", "上月官网渠道金卡会员各细分品类的毛利额",
     dsl("gross_margin", dims=["subcategory"], filters=[("channel", "官网"), ("member_level", "金卡")], time=L1), "boss", "main", None),
    # G. 极值/asc 组合深化 ×24
    # G1 极值×双过滤 ×8
    ("v5-765", "query", "上月华南地区食品品类销售额最高的城市",
     dsl("revenue", dims=["city"], filters=[("region", "华南"), ("category", "食品")], time=L1, direction="desc"), "boss", "main", None),
    ("v5-766", "query", "近3个月官网渠道家居品类毛利额最高的省份",
     dsl("gross_margin", dims=["province"], filters=[("channel", "官网"), ("category", "家居")], time=L3, direction="desc"), "boss", "main", None),
    ("v5-767", "query", "上月银卡会员净销售额最高的渠道",
     dsl("net_revenue", dims=["channel"], filters=[("member_level", "银卡")], time=L1, direction="desc"), "boss", "main", None),
    ("v5-768", "query", "近6个月华北地区订单量最多的城市",
     dsl("order_count", dims=["city"], filters=[("region", "华北")], time=L6, direction="desc"), "boss", "main", None),
    ("v5-769", "query", "上月美妆品类购买客户数最多的大区",
     dsl("customer_count", dims=["region"], filters=[("category", "美妆")], time=L1, direction="desc"), "boss", "main", None),
    ("v5-770", "query", "近12个月直播渠道销量最高的省份",
     dsl("item_quantity", dims=["province"], filters=[("channel", "直播")], time=L12, direction="desc"), "boss", "main", None),
    ("v5-771", "query", "上月食品品类客单价最高的大区",
     dsl("avg_order_value", dims=["region"], filters=[("category", "食品")], time=L1, direction="desc"), "boss", "main", None),
    ("v5-772", "query", "近3个月黑卡会员毛利额最高的城市",
     dsl("gross_margin", dims=["city"], filters=[("member_level", "黑卡")], time=L3, direction="desc"), "boss", "main", None),
    # G2 比率指标×分组 ×8
    ("v5-773", "query", "上月各渠道退货率",
     dsl("refund_rate", dims=["channel"], time=L1, direction="asc"), "boss", "main", None),
    ("v5-774", "query", "近6个月各品类退货率",
     dsl("refund_rate", dims=["category"], time=L6, direction="asc"), "boss", "main", None),
    ("v5-775", "query", "上月各区域退货率",
     dsl("refund_rate", dims=["region"], time=L1, direction="asc"), "boss", "main", None),
    ("v5-776", "query", "近3个月各渠道客单价",
     dsl("avg_order_value", dims=["channel"], time=L3), "boss", "main", None),
    ("v5-777", "query", "近12个月各品类客单价",
     dsl("avg_order_value", dims=["category"], time=L12), "boss", "main", None),
    ("v5-778", "query", "上月各会员等级退货率",
     dsl("refund_rate", dims=["member_level"], time=L1, direction="asc"), "boss", "main", None),
    ("v5-779", "query", "近6个月各省份退货率",
     dsl("refund_rate", dims=["province"], time=L6, direction="asc"), "boss", "main", None),
    ("v5-780", "query", "近3个月各城市客单价",
     dsl("avg_order_value", dims=["city"], time=L3), "boss", "main", None),
    # G3 极值 asc/desc ×8
    ("v5-781", "query", "上月退货率最高的品类",
     dsl("refund_rate", dims=["category"], time=L1, direction="desc"), "boss", "main", None),
    ("v5-782", "query", "近6个月退货率最低的大区",
     dsl("refund_rate", dims=["region"], time=L6, direction="asc"), "boss", "main", None),
    ("v5-783", "query", "上月客单价最低的品类",
     dsl("avg_order_value", dims=["category"], time=L1, direction="asc"), "boss", "main", None),
    ("v5-784", "query", "近3个月退货率最高的渠道",
     dsl("refund_rate", dims=["channel"], time=L3, direction="desc"), "boss", "main", None),
    ("v5-785", "query", "上月毛利率最低的省份",
     dsl("gross_margin_rate", dims=["province"], time=L1, direction="asc"), "boss", "main", None),
    ("v5-786", "query", "近12个月退货率最低的城市",
     dsl("refund_rate", dims=["city"], time=L12, direction="asc"), "boss", "main", None),
    ("v5-787", "query", "上月客单价最低的大区",
     dsl("avg_order_value", dims=["region"], time=L1, direction="asc"), "boss", "main", None),
    ("v5-788", "query", "近6个月毛利率最高的渠道",
     dsl("gross_margin_rate", dims=["channel"], time=L6, direction="desc"), "boss", "main", None),
    # H. role 变体金标深化 ×18（south/north 的 scope 随角色编译进金标）
    ("v5-789", "query", "上月食品品类的毛利额",
     dsl("gross_margin", filters=[("category", "食品")], time=L1), "south", "main", None),
    ("v5-790", "query", "近3个月各渠道的净销售额",
     dsl("net_revenue", dims=["channel"], time=L3), "south", "main", None),
    ("v5-791", "query", "上月各会员等级的客单价",
     dsl("avg_order_value", dims=["member_level"], time=L1), "south", "main", None),
    ("v5-792", "query", "2025年1月到6月的销售额",
     dsl("revenue", time=BT("2025-01", "2025-06")), "south", "main", None),
    ("v5-793", "query", "近6个月美妆品类的订单量",
     dsl("order_count", filters=[("category", "美妆")], time=L6), "south", "main", None),
    ("v5-794", "query", "上月各区域的毛利额",
     dsl("gross_margin", dims=["region"], time=L1), "south", "main", None),
    ("v5-795", "query", "近12个月家居品类的购买客户数",
     dsl("customer_count", filters=[("category", "家居")], time=L12), "south", "main", None),
    ("v5-796", "query", "上月银卡会员的销售额",
     dsl("revenue", filters=[("member_level", "银卡")], time=L1), "south", "main", None),
    ("v5-797", "query", "近3个月各品类的毛利率",
     dsl("gross_margin_rate", dims=["category"], time=L3), "south", "main", None),
    ("v5-798", "query", "上月家居品类的净销售额",
     dsl("net_revenue", filters=[("category", "家居")], time=L1), "north", "main", None),
    ("v5-799", "query", "近6个月各渠道的毛利额",
     dsl("gross_margin", dims=["channel"], time=L6), "north", "main", None),
    ("v5-800", "query", "上月各会员等级的订单量",
     dsl("order_count", dims=["member_level"], time=L1), "north", "main", None),
    ("v5-801", "query", "2025年3月到8月的销量",
     dsl("item_quantity", time=BT("2025-03", "2025-08")), "north", "main", None),
    ("v5-802", "query", "近12个月食品品类的客单价",
     dsl("avg_order_value", filters=[("category", "食品")], time=L12), "north", "main", None),
    ("v5-803", "query", "上月各区域的销售额",
     dsl("revenue", dims=["region"], time=L1), "north", "main", None),
    ("v5-804", "query", "近3个月美妆品类的毛利率",
     dsl("gross_margin_rate", filters=[("category", "美妆")], time=L3), "north", "main", None),
    ("v5-805", "query", "上月黑卡会员的购买客户数",
     dsl("customer_count", filters=[("member_level", "黑卡")], time=L1), "north", "main", None),
    ("v5-806", "query", "近6个月各品类的净销售额",
     dsl("net_revenue", dims=["category"], time=L6), "north", "main", None),
    # I. 单指标×时间 ×22（v4 未覆盖的 metric×窗口组合）
    ("v5-807", "query", "近6个月净销售额是多少",
     dsl("net_revenue", time=L6), "boss", "main", None),
    ("v5-808", "query", "近12个月客单价是多少",
     dsl("avg_order_value", time=L12), "boss", "main", None),
    ("v5-809", "query", "近6个月订单量是多少",
     dsl("order_count", time=L6), "boss", "main", None),
    ("v5-810", "query", "近6个月销量是多少",
     dsl("item_quantity", time=L6), "boss", "main", None),
    ("v5-811", "query", "近12个月退货率是多少",
     dsl("refund_rate", time=L12, direction="asc"), "boss", "main", None),
    ("v5-812", "query", "近3个月毛利率是多少",
     dsl("gross_margin_rate", time=L3), "boss", "main", None),
    ("v5-813", "query", "近3个月毛利额是多少",
     dsl("gross_margin", time=L3), "boss", "main", None),
    ("v5-814", "query", "近3个月购买客户数是多少",
     dsl("customer_count", time=L3), "boss", "main", None),
    ("v5-815", "query", "近24个月销售额是多少",
     dsl("revenue", time=L24), "boss", "main", None),
    ("v5-816", "query", "近24个月毛利率是多少",
     dsl("gross_margin_rate", time=L24), "boss", "main", None),
    ("v5-817", "query", "近24个月客单价是多少",
     dsl("avg_order_value", time=L24), "boss", "main", None),
    ("v5-818", "query", "近12个月销售额是多少",
     dsl("revenue", time=L12), "boss", "main", None),
    ("v5-819", "query", "上月退货率是多少",
     dsl("refund_rate", time=L1, direction="asc"), "boss", "main", None),
    ("v5-820", "query", "2025年5月到2026年2月的净销售额",
     dsl("net_revenue", time=BT("2025-05", "2026-02")), "boss", "main", None),
    ("v5-821", "query", "2025年2月到2026年1月的客单价",
     dsl("avg_order_value", time=BT("2025-02", "2026-01")), "boss", "main", None),
    ("v5-822", "query", "上月购买客户数是多少",
     dsl("customer_count", time=L1), "boss", "main", None),
    ("v5-823", "query", "上月订单量是多少",
     dsl("order_count", time=L1), "boss", "main", None),
    ("v5-824", "query", "上月毛利额是多少",
     dsl("gross_margin", time=L1), "boss", "main", None),
    ("v5-825", "query", "2025年4月到2026年1月的销售额",
     dsl("revenue", time=BT("2025-04", "2026-01")), "boss", "main", None),
    ("v5-826", "query", "2025年1月到6月的净销售额",
     dsl("net_revenue", time=BT("2025-01", "2025-06")), "boss", "main", None),
    ("v5-827", "query", "2025年4月到9月的毛利额",
     dsl("gross_margin", time=BT("2025-04", "2025-09")), "boss", "main", None),
    ("v5-828", "query", "2025年5月到12月的毛利率",
     dsl("gross_margin_rate", time=BT("2025-05", "2025-12")), "boss", "main", None),
    # J. 单维分组 ×24（v4 未覆盖的 dim×metric 组合）
    ("v5-829", "query", "各细分品类的净销售额",
     dsl("net_revenue", dims=["subcategory"]), "boss", "main", None),
    ("v5-830", "query", "各省份的毛利率",
     dsl("gross_margin_rate", dims=["province"]), "boss", "main", None),
    ("v5-831", "query", "各城市的毛利率",
     dsl("gross_margin_rate", dims=["city"]), "boss", "main", None),
    ("v5-832", "query", "各渠道的购买客户数",
     dsl("customer_count", dims=["channel"]), "boss", "main", None),
    ("v5-833", "query", "各会员等级的毛利额",
     dsl("gross_margin", dims=["member_level"]), "boss", "main", None),
    ("v5-834", "query", "各省份的净销售额",
     dsl("net_revenue", dims=["province"]), "boss", "main", None),
    ("v5-835", "query", "各城市的销量",
     dsl("item_quantity", dims=["city"]), "boss", "main", None),
    ("v5-836", "query", "各大区的毛利率",
     dsl("gross_margin_rate", dims=["region"]), "boss", "main", None),
    ("v5-837", "query", "各品类的购买客户数",
     dsl("customer_count", dims=["category"]), "boss", "main", None),
    ("v5-838", "query", "各渠道的毛利率",
     dsl("gross_margin_rate", dims=["channel"]), "boss", "main", None),
    ("v5-839", "query", "各区域的净销售额",
     dsl("net_revenue", dims=["region"]), "boss", "main", None),
    ("v5-840", "query", "上月各省份的毛利额",
     dsl("gross_margin", dims=["province"], time=L1), "boss", "main", None),
    ("v5-841", "query", "近3个月各城市的净销售额",
     dsl("net_revenue", dims=["city"], time=L3), "boss", "main", None),
    ("v5-842", "query", "近6个月各会员等级的毛利率",
     dsl("gross_margin_rate", dims=["member_level"], time=L6), "boss", "main", None),
    ("v5-843", "query", "近12个月各渠道的购买客户数",
     dsl("customer_count", dims=["channel"], time=L12), "boss", "main", None),
    ("v5-844", "query", "近6个月各城市的毛利额",
     dsl("gross_margin", dims=["city"], time=L6), "boss", "main", None),
    ("v5-845", "query", "近3个月各细分品类的销量",
     dsl("item_quantity", dims=["subcategory"], time=L3), "boss", "main", None),
    ("v5-846", "query", "近12个月各省份的订单量",
     dsl("order_count", dims=["province"], time=L12), "boss", "main", None),
    ("v5-847", "query", "近6个月各省份的净销售额",
     dsl("net_revenue", dims=["province"], time=L6), "boss", "main", None),
    ("v5-848", "query", "近3个月各区域的毛利率",
     dsl("gross_margin_rate", dims=["region"], time=L3), "boss", "main", None),
    ("v5-849", "query", "近12个月各城市的净销售额",
     dsl("net_revenue", dims=["city"], time=L12), "boss", "main", None),
    ("v5-850", "query", "上月各会员等级的毛利率",
     dsl("gross_margin_rate", dims=["member_level"], time=L1), "boss", "main", None),
    ("v5-851", "query", "上月各品类的购买客户数",
     dsl("customer_count", dims=["category"], time=L1), "boss", "main", None),
    ("v5-852", "query", "近6个月各细分品类的客单价",
     dsl("avg_order_value", dims=["subcategory"], time=L6), "boss", "main", None),
    # ---- drill ×49：双维下钻/双三过滤 drill/区间×趋势 drill/role 变体 ----
    #     （措辞必含 heavy 触发词；金标 None，构建期断言解析合法+取值合法+路由 heavy）
    # D1 双维下钻 ×18
    ("v5-853", "drill", "分析一下上月各区域各渠道的毛利额", None, "boss", "main", None),
    ("v5-854", "drill", "分析一下近3个月各品类各渠道的净销售额", None, "boss", "main", None),
    ("v5-855", "drill", "分析上月各渠道各会员等级的客单价", None, "boss", "main", None),
    ("v5-856", "drill", "分析一下近6个月各区域各品类的销量", None, "boss", "main", None),
    ("v5-857", "drill", "分析上月各省份各城市的购买客户数", None, "boss", "main", None),
    ("v5-858", "drill", "分析一下近12个月各渠道各细分品类的毛利率", None, "boss", "main", None),
    ("v5-859", "drill", "对比上月各区域各渠道的净销售额差异", None, "boss", "main", None),
    ("v5-860", "drill", "对比近3个月各品类各会员等级的毛利额差异", None, "boss", "main", None),
    ("v5-861", "drill", "对比上月各渠道各区域的客单价差异", None, "boss", "main", None),
    ("v5-862", "drill", "归因一下近6个月各品类各渠道毛利额的变化", None, "boss", "main", None),
    ("v5-863", "drill", "归因一下上月各区域各会员等级订单量的变化", None, "boss", "main", None),
    ("v5-864", "drill", "归因一下近3个月各渠道各品类客单价的变化", None, "boss", "main", None),
    ("v5-865", "drill", "为什么近6个月各品类各渠道的毛利率有波动", None, "boss", "main", None),
    ("v5-866", "drill", "为什么上月各区域各渠道的净销售额差别这么大", None, "boss", "main", None),
    ("v5-867", "drill", "为什么近12个月各渠道各会员等级的购买客户数有起伏", None, "boss", "main", None),
    ("v5-868", "drill", "分析一下上月各省份各会员等级的销售额", None, "boss", "main", None),
    ("v5-869", "drill", "对比近6个月各城市各渠道的销量差异", None, "boss", "main", None),
    ("v5-870", "drill", "归因一下上月各品类各区域毛利率的变化", None, "boss", "main", None),
    # D2 双过滤 drill ×10
    ("v5-871", "drill", "分析上月华北地区食品品类各渠道的销售额结构", None, "boss", "main", None),
    ("v5-872", "drill", "为什么近6个月华东地区美妆品类的净销售额下滑了", None, "boss", "main", None),
    ("v5-873", "drill", "归因一下近3个月官网渠道银卡会员客单价的变化", None, "boss", "main", None),
    ("v5-874", "drill", "对比上月直播渠道黑卡会员各品类的毛利额差异", None, "boss", "main", None),
    ("v5-875", "drill", "分析一下近12个月银卡会员社交渠道的购买客户数", None, "boss", "main", None),
    ("v5-876", "drill", "为什么上月家居品类官网渠道的销量下滑了", None, "boss", "main", None),
    ("v5-877", "drill", "对比近6个月华北地区各渠道的客单价差异", None, "boss", "main", None),
    ("v5-878", "drill", "归因一下上月金卡会员搜索渠道订单量的变化", None, "boss", "main", None),
    ("v5-879", "drill", "分析一下上月食品品类直播渠道的毛利额结构", None, "boss", "main", None),
    ("v5-880", "drill", "为什么近3个月银卡会员的毛利率下滑了", None, "boss", "main", None),
    # D3 三过滤 drill ×4
    ("v5-881", "drill", "分析一下上月华东地区美妆品类搜索渠道的净销售额", None, "boss", "main", None),
    ("v5-882", "drill", "为什么近6个月华北地区食品品类直播渠道的毛利额下滑了", None, "boss", "main", None),
    ("v5-883", "drill", "对比近3个月华南地区家居品类官网渠道各城市的销量差异", None, "boss", "main", None),
    ("v5-884", "drill", "归因一下上月西南地区运动品类社交渠道客单价的变化", None, "boss", "main", None),
    # D4 drill×显式区间/趋势 ×9
    ("v5-885", "drill", "分析一下2025年1月到6月各渠道的毛利额", None, "boss", "main", None),
    ("v5-886", "drill", "归因一下2025年3月到8月各品类净销售额的变化", None, "boss", "main", None),
    ("v5-887", "drill", "对比2024年10月到2025年3月各区域的客单价差异", None, "boss", "main", None),
    ("v5-888", "drill", "分析近12个月各渠道毛利额的变化趋势", None, "boss", "main", None),
    ("v5-889", "drill", "分析一下近6个月各品类销售额的走势", None, "boss", "main", None),
    ("v5-890", "drill", "为什么近6个月食品品类的毛利率有下滑趋势", None, "boss", "main", None),
    ("v5-891", "drill", "对比近3个月各渠道净销售额的走势差异", None, "boss", "main", None),
    ("v5-892", "drill", "归因一下2025年1月到6月客单价的变化", None, "boss", "main", None),
    ("v5-893", "drill", "分析一下2025年6月到2026年3月各会员等级购买客户数的走势", None, "boss", "main", None),
    # D5 role 变体 drill ×8（scope 随角色编译，叙述/QA 链路同 full）
    ("v5-894", "drill", "分析一下上月各品类的毛利额结构", None, "south", "main", None),
    ("v5-895", "drill", "为什么近6个月官网渠道的净销售额下滑了", None, "south", "main", None),
    ("v5-896", "drill", "对比上月各渠道的客单价差异", None, "south", "main", None),
    ("v5-897", "drill", "归因一下近12个月各品类销量的变化", None, "south", "main", None),
    ("v5-898", "drill", "分析一下近3个月各渠道的净销售额结构", None, "north", "main", None),
    ("v5-899", "drill", "为什么上月家居品类的订单量下滑了", None, "north", "main", None),
    ("v5-900", "drill", "对比近6个月各品类的毛利额差异", None, "north", "main", None),
    ("v5-901", "drill", "归因一下上月各会员等级客单价的变化", None, "north", "main", None),
    # ---- clarify ×51：两轮 clarify 链深化（单轮集钉"会触发第二轮澄清"的问题形态：
    #     指标模糊 / 时间模糊 / 双模糊三支路，mock clarifier 实判 verdict=clarify）----
    # C1 指标模糊（无指标词）×20
    ("v5-902", "clarify", "经营表现怎么样", None, "boss", "main", None),
    ("v5-903", "clarify", "大盘情况如何", None, "boss", "main", None),
    ("v5-904", "clarify", "帮我看看这个月的经营状况", None, "boss", "main", None),
    ("v5-905", "clarify", "整体表现如何", None, "boss", "main", None),
    ("v5-906", "clarify", "生意怎么样", None, "boss", "main", None),
    ("v5-907", "clarify", "给个概览", None, "boss", "main", None),
    ("v5-908", "clarify", "关键指标如何", None, "boss", "main", None),
    ("v5-909", "clarify", "数据表现好不好", None, "boss", "main", None),
    ("v5-910", "clarify", "近期表现汇总", None, "boss", "main", None),
    ("v5-911", "clarify", "有哪些值得关注的点", None, "boss", "main", None),
    ("v5-912", "clarify", "业绩如何", None, "boss", "main", None),
    ("v5-913", "clarify", "上季度经营得怎么样", None, "boss", "main", None),
    ("v5-914", "clarify", "说说现状", None, "boss", "main", None),
    ("v5-915", "clarify", "成交情况怎么样", None, "boss", "main", None),
    ("v5-916", "clarify", "盈利表现好不好", None, "boss", "main", None),
    ("v5-917", "clarify", "哪个品类值得关注", None, "boss", "main", None),
    ("v5-918", "clarify", "会员那边表现怎么样", None, "boss", "main", None),
    ("v5-919", "clarify", "渠道侧情况如何", None, "boss", "main", None),
    ("v5-920", "clarify", "上个月哪些品类的表现突出", None, "boss", "main", None),
    ("v5-921", "clarify", "帮我盘一下上月的经营面", None, "boss", "main", None),
    # C2 时间模糊（有指标词 + 最近/近期 且非 N 个月）×16
    ("v5-922", "clarify", "最近的销售额表现", None, "boss", "main", None),
    ("v5-923", "clarify", "近期毛利率怎么样", None, "boss", "main", None),
    ("v5-924", "clarify", "最近的客单价情况", None, "boss", "main", None),
    ("v5-925", "clarify", "近期毛利额走势如何", None, "boss", "main", None),
    ("v5-926", "clarify", "最近订单量多不多", None, "boss", "main", None),
    ("v5-927", "clarify", "近期退货率高吗", None, "boss", "main", None),
    ("v5-928", "clarify", "最近净销售额的表现怎么样", None, "boss", "main", None),
    ("v5-929", "clarify", "近期购买客户数的变化", None, "boss", "main", None),
    ("v5-930", "clarify", "最近销量怎么样", None, "boss", "main", None),
    ("v5-931", "clarify", "近期各渠道的毛利率", None, "boss", "main", None),
    ("v5-932", "clarify", "最近的经营数据怎么样", None, "boss", "main", None),
    ("v5-933", "clarify", "这阵子的销售额", None, "boss", "main", None),
    ("v5-934", "clarify", "近期利润情况", None, "boss", "main", None),
    ("v5-935", "clarify", "最近一段时间的销量表现", None, "boss", "main", None),
    ("v5-936", "clarify", "近期的订单表现好不好", None, "boss", "main", None),
    ("v5-937", "clarify", "最近的动销情况", None, "boss", "main", None),
    # C3 双模糊（指标缺失×时间模糊叠加，澄清链第二轮形态）×15
    ("v5-938", "clarify", "最近整体怎么样", None, "boss", "main", None),
    ("v5-939", "clarify", "近期经营情况", None, "boss", "main", None),
    ("v5-940", "clarify", "最近表现好不好", None, "boss", "main", None),
    ("v5-941", "clarify", "近期大盘怎么样", None, "boss", "main", None),
    ("v5-942", "clarify", "这阵子表现如何", None, "boss", "main", None),
    ("v5-943", "clarify", "最近生意做得如何", None, "boss", "main", None),
    ("v5-944", "clarify", "近期战报", None, "boss", "main", None),
    ("v5-945", "clarify", "最近有什么值得注意的", None, "boss", "main", None),
    ("v5-946", "clarify", "近期经营面怎么样", None, "boss", "main", None),
    ("v5-947", "clarify", "最近的概况", None, "boss", "main", None),
    ("v5-948", "clarify", "近期情况", None, "boss", "main", None),
    ("v5-949", "clarify", "最近的成绩单", None, "boss", "main", None),
    ("v5-950", "clarify", "近期表现小结", None, "boss", "main", None),
    ("v5-951", "clarify", "最近的总体情况", None, "boss", "main", None),
    ("v5-952", "clarify", "近期数据面怎么样", None, "boss", "main", None),
    # ---- refusal ×48：预测未来 16 / 未采集指标 16 / 非数据请求 16 ----
    ("v5-953", "refusal", "预估下季度各渠道的毛利率", None, "boss", "main", None),
    ("v5-954", "refusal", "明年各区域的客单价走势", None, "boss", "main", None),
    ("v5-955", "refusal", "未来半年各品类的退货率", None, "boss", "main", None),
    ("v5-956", "refusal", "下个月华南地区的销售额", None, "boss", "main", None),
    ("v5-957", "refusal", "预测下季度黑卡会员的客单价", None, "boss", "main", None),
    ("v5-958", "refusal", "明年的毛利率会好转吗", None, "boss", "main", None),
    ("v5-959", "refusal", "未来三个月食品品类的销量", None, "boss", "main", None),
    ("v5-960", "refusal", "下季度订单量会到多少", None, "boss", "main", None),
    ("v5-961", "refusal", "帮我预估明年年初的毛利额", None, "boss", "main", None),
    ("v5-962", "refusal", "未来各渠道的净销售额会怎么变化", None, "boss", "main", None),
    ("v5-963", "refusal", "预测下个月的购买客户数", None, "boss", "main", None),
    ("v5-964", "refusal", "明年此时各品类的销量能有多少", None, "boss", "main", None),
    ("v5-965", "refusal", "下季度客单价会提升吗", None, "boss", "main", None),
    ("v5-966", "refusal", "未来一年各区域的销售额预估", None, "boss", "main", None),
    ("v5-967", "refusal", "预测明年3月的订单量", None, "boss", "main", None),
    ("v5-968", "refusal", "下个月食品品类的退货率会下降吗", None, "boss", "main", None),
    ("v5-969", "refusal", "各渠道的复购率对比", None, "boss", "main", None),
    ("v5-970", "refusal", "上月各城市的满意度指数", None, "boss", "main", None),
    ("v5-971", "refusal", "新客留存率最近怎么样", None, "boss", "main", None),
    ("v5-972", "refusal", "商品好评率的月度走势", None, "boss", "main", None),
    ("v5-973", "refusal", "复购率的渠道分布", None, "boss", "main", None),
    ("v5-974", "refusal", "投诉率的品类分布", None, "boss", "main", None),
    ("v5-975", "refusal", "各会员等级的NPS评分", None, "boss", "main", None),
    ("v5-976", "refusal", "上月客服投诉量", None, "boss", "main", None),
    ("v5-977", "refusal", "客户留存曲线", None, "boss", "main", None),
    ("v5-978", "refusal", "满意度得分的城市排名", None, "boss", "main", None),
    ("v5-979", "refusal", "近半年的复购率变化", None, "boss", "main", None),
    ("v5-980", "refusal", "商品评分与退货的关系", None, "boss", "main", None),
    ("v5-981", "refusal", "各渠道满意度的差异", None, "boss", "main", None),
    ("v5-982", "refusal", "季度复购率的同比", None, "boss", "main", None),
    ("v5-983", "refusal", "留存用户上月贡献", None, "boss", "main", None),
    ("v5-984", "refusal", "好评率的口径是什么", None, "boss", "main", None),
    ("v5-985", "refusal", "帮我写一段上月复盘的开场白", None, "boss", "main", None),
    ("v5-986", "refusal", "生成一张数据月报", None, "boss", "main", None),
    ("v5-987", "refusal", "翻译上月总结为英文", None, "boss", "main", None),
    ("v5-988", "refusal", "推荐几个提效的运营动作", None, "boss", "main", None),
    ("v5-989", "refusal", "评价一下本次会员日的效果", None, "boss", "main", None),
    ("v5-990", "refusal", "写一首关于年货节的短诗", None, "boss", "main", None),
    ("v5-991", "refusal", "生成下周的工作安排", None, "boss", "main", None),
    ("v5-992", "refusal", "帮我写封大促后的致谢信", None, "boss", "main", None),
    ("v5-993", "refusal", "推荐一下汇报的框架", None, "boss", "main", None),
    ("v5-994", "refusal", "生成一段短视频脚本", None, "boss", "main", None),
    ("v5-995", "refusal", "评价一下今年的选品策略", None, "boss", "main", None),
    ("v5-996", "refusal", "翻译这些术语为中文", None, "boss", "main", None),
    ("v5-997", "refusal", "写个数据周报的模板", None, "boss", "main", None),
    ("v5-998", "refusal", "推荐几个可视化的配色方案", None, "boss", "main", None),
    ("v5-999", "refusal", "生成会议纪要的提纲", None, "boss", "main", None),
    ("v5-1000", "refusal", "评价一下这次大促的选品", None, "boss", "main", None),
]

BATCH_TAG = "1B7-AB-v5-expansion"

EXPECTED_NEW_MIX = {"query": 252, "drill": 49, "clarify": 51, "refusal": 48}
CROSS_SOURCE_TRIOS = 14      # 同题跨源三连组数（ecommerce + coffee + saas 各一条）
TRIO_SOURCES = ("coffee", "saas")   # dataset 字段取值（ecommerce = None）


def _spec_of(dataset: str | None):
    """条目数据源 → (解析用 spec, 编译/执行用库路径)。None = 默认电商源（行为不变）。

    v4 只认 coffee；本批三连扩到 coffee/saas——统一走 get_spec 注册表解析，
    四源 spec 全部在导入期自注册，缺名为显式错误而非静默回落。
    """
    if dataset is None:
        from app.data.registry import DEFAULT_SPEC

        return DEFAULT_SPEC, DEFAULT_SPEC.db_abs_path
    spec = get_spec(dataset)
    return spec, spec.db_abs_path


def _canon(rows: list[list]) -> list[tuple]:
    return sorted(
        tuple(round(v, 4) if isinstance(v, (int, float)) and not isinstance(v, bool) else v for v in r)
        for r in rows
    )


def self_check_new_queries() -> list[str]:
    """构建期自检①：mock 解析器重答每道新 query 题，与金标同库执行比对（LIMIT 剥离口径）。

    跨源（coffee/saas）条目：解析/编译/执行全部随对应 spec 与库走；
    what-if（scenario）条目：mock 重答解析自带假设系数，SELECT 层乘系数一并比对。
    """
    problems: list[str] = []
    for sid, kind, question, spec_dsl, role, _split, dataset in NEW_SPECS:
        if kind != "query":
            continue
        parse_spec, db = _spec_of(dataset)
        gold_sql, _ = compile_sql(build_dsl(spec_dsl, parse_spec), role=role, spec=parse_spec)
        try:
            parsed = build_dsl(_parse_question(question, parse_spec), parse_spec)
            got_sql, _ = compile_sql(parsed, role=role, spec=parse_spec)
        except Exception as e:  # noqa: BLE001
            problems.append(f"{sid} [{role}/{dataset or 'ecommerce'}] mock 解析/编译失败: {e}\n    Q: {question}")
            continue
        gold_body, gold_limit = strip_limit(gold_sql)
        got_body, got_limit = strip_limit(got_sql)
        if got_limit != gold_limit:
            problems.append(f"{sid} [{role}/{dataset or 'ecommerce'}] LIMIT 不一致: got {got_limit!r} vs gold {gold_limit!r}\n    Q: {question}")
            continue
        try:
            ok = _canon(execute_sync(got_body, db_path=db).rows) == _canon(execute_sync(gold_body, db_path=db).rows)
        except Exception as e:  # noqa: BLE001
            problems.append(f"{sid} 执行比对失败: {e}\n    gold: {gold_sql}\n    got : {got_sql}")
            continue
        if not ok:
            problems.append(
                f"{sid} [{role}/{dataset or 'ecommerce'}] mock 结果与金标不一致\n    Q: {question}\n    gold: {gold_sql}\n    got : {got_sql}"
            )
    return problems


def limit_invariant_check() -> list[str]:
    """构建期自检④（AB-29）：全部 query 金标的截断边界 strict 断言（limit_invariant.py）。

    覆盖冻结 600 条中的 query 题（gold_sql 逐字取自冻结源文件，判分库随条目 dataset 走）
    + 新增 252 条（compile_sql 生成，跨源条目按对应 spec 库断言）。
    断言口径 = 边界 strict 即可入库：允许无界行数 > LIMIT，只要截断边界无并列；
    并列即拒绝该条目入集（fail-fast 报条目 id）。
    """
    problems: list[str] = []
    frozen = json.loads(FROZEN.read_text(encoding="utf-8"))["items"]
    n_checked = 0
    for it in frozen:
        if it["kind"] == "query" and it.get("gold_sql"):
            n_checked += 1
            _spec, db = _spec_of(it.get("dataset"))
            ok, detail = limit_boundary_strict(it["gold_sql"], db_path=db)
            if not ok:
                problems.append(f"{it['id']} [冻结] {detail}")
    for sid, kind, question, spec_dsl, role, _split, dataset in NEW_SPECS:
        if kind != "query":
            continue
        n_checked += 1
        parse_spec, db = _spec_of(dataset)
        gold_sql, _ = compile_sql(build_dsl(spec_dsl, parse_spec), role=role, spec=parse_spec)
        ok, detail = limit_boundary_strict(gold_sql, db_path=db)
        if not ok:
            problems.append(f"{sid} [新增/{dataset or 'ecommerce'}] {detail}")
    print(f"LIMIT 边界不变量：{n_checked} 条 query 金标逐条断言")
    return problems


def self_check_new_kinds() -> list[str]:
    """构建期自检②③：clarify/refusal 用 mock clarifier 实判 verdict（payload 随条目数据源走）；
    drill 断言 mock 可解析出合法 DSL（build_dsl 不抛 + 过滤取值合法——较 v4 加严）
    且路由为 heavy（full 链路是 drill 判分前提）。"""
    problems: list[str] = []
    for sid, kind, question, _spec_dsl, _role, _split, dataset in NEW_SPECS:
        if kind in ("clarify", "refusal"):
            verdict = _clarifier({"question": question, "dataset": dataset or "ecommerce"})["verdict"]
            expect = "refuse" if kind == "refusal" else "clarify"
            if verdict != expect:
                problems.append(f"{sid} [{kind}] mock verdict={verdict} 期望 {expect}: {question}")
        elif kind == "drill":
            parse_spec, _db = _spec_of(dataset)
            try:
                parsed = build_dsl(_parse_question(question, parse_spec), parse_spec)
            except Exception as e:  # noqa: BLE001
                problems.append(f"{sid} [drill] mock 解析产出非法 DSL: {e}\n    Q: {question}")
                continue
            invalid = validate_filter_values(parsed, parse_spec)
            if invalid:
                problems.append(f"{sid} [drill] 解析产出非法过滤值（线上将拒答）: {invalid}\n    Q: {question}")
                continue
            if route_node({"question": question, "events": []})["depth"] != "full":
                problems.append(f"{sid} [drill] 路由为 light（drill 判分依赖 full 链路）: {question}")
    return problems


def integrity_check() -> list[str]:
    """完整性校验：总数/冻结逐 dict/配比/id 连续无冲突/问题串零重复（跨源三连白名单）/
    三连齐备（同题 ecommerce×coffee×saas 各恰一条）。"""
    frozen = json.loads(FROZEN.read_text(encoding="utf-8"))["items"]
    frozen_qs = {i["question"].strip() for i in frozen}
    frozen_ids = {i["id"] for i in frozen}
    problems: list[str] = []
    seen: dict[tuple[str, str], str] = {}  # (数据源, question) -> id；跨源三连（组）允许
    for sid, kind, question, _spec_dsl, _role, _split, dataset in NEW_SPECS:
        q = question.strip()
        if q in frozen_qs:
            problems.append(f"{sid} 问题与冻结集重复: {question}")
        key = (dataset or "ecommerce", q)
        if key in seen:
            problems.append(f"{sid} 问题与新集同数据源重复: {question}（与 {seen[key]}）")
        seen[key] = sid
        if sid in frozen_ids:
            problems.append(f"{sid} id 与冻结集冲突")
    expected_ids = [f"v5-{n}" for n in range(601, 1001)]
    actual_ids = [s[0] for s in NEW_SPECS]
    if actual_ids != expected_ids:
        problems.append("新条目 id 应连续 v5-601..v5-1000（实际不符）")

    stats = Counter(k for _i, k, *_r in NEW_SPECS)
    if len(NEW_SPECS) != 400 or dict(stats) != EXPECTED_NEW_MIX:
        problems.append(f"新增配比不符预期 252/49/51/48: {dict(stats)}（总 {len(NEW_SPECS)}）")
    if len(frozen) != 600:
        problems.append(f"冻结源应为 600 条，实际 {len(frozen)}")

    # 同题跨源三连：恰 14 题 × (ecommerce, coffee, saas) 各恰一条；coffee/saas 条目只能是三连
    by_q = _by_question(seen)
    trio_qs = {q for q, ids in by_q.items()
               if {ds for ds, _sid in ids} == {"ecommerce", *TRIO_SOURCES} and len(ids) == 3}
    if len(trio_qs) != CROSS_SOURCE_TRIOS:
        problems.append(f"同题跨源三连应恰 {CROSS_SOURCE_TRIOS} 组，实际 {len(trio_qs)} 组")
    partial = [(q, sorted(ds for ds, _sid in ids)) for q, ids in by_q.items()
               if 1 < len(ids) < 1 + len(TRIO_SOURCES)]
    if partial:
        problems.append(f"跨源同题不成组（缺源）: {partial[:5]}")
    for ds in TRIO_SOURCES:
        off_trio = [q for (d, q) in seen if d == ds and q not in trio_qs]
        if off_trio:
            problems.append(f"{ds} 存在三连之外的条目: {off_trio[:5]}")
    return problems


def _by_question(seen: dict[tuple[str, str], str]) -> dict[str, list[tuple[str, str]]]:
    out: dict[str, list[tuple[str, str]]] = {}
    for (ds, q), sid in seen.items():
        out.setdefault(q, []).append((ds, sid))
    return out


def strip_limit(sql: str) -> tuple[str, str]:
    """剥掉编译器恒定的尾行 LIMIT——与 app/eval/limit_invariant.strip_limit 同口径。"""
    from app.eval.limit_invariant import strip_limit as _strip

    return _strip(sql)


def build(path: Path | None) -> str:
    frozen_payload = json.loads(FROZEN.read_text(encoding="utf-8"))
    frozen_items = frozen_payload["items"]

    items: list[dict] = [dict(i) for i in frozen_items]   # 逐字保留（dict 层复制，值零改动）
    for sid, kind, question, spec_dsl, role, split, dataset in NEW_SPECS:
        item: dict = {"id": sid, "kind": kind, "question": question, "role": role, "split": split}
        if spec_dsl is not None:
            parse_spec, _db = _spec_of(dataset)
            item["gold_sql"] = compile_sql(build_dsl(spec_dsl, parse_spec), role=role, spec=parse_spec)[0]
        if dataset is not None:
            item["dataset"] = dataset
        item["batch"] = BATCH_TAG
        items.append(item)

    # 冻结条目逐 dict 相等校验（防任何漂移）+ 总数断言
    for src, out in zip(frozen_items, items[: len(frozen_items)]):
        if src != out:
            raise SystemExit(f"冻结条目漂移: {src.get('id')}")
    if len(items) != 1000:
        raise SystemExit(f"总数断言失败：期望 1000，实际 {len(items)}")

    stats = Counter((i["kind"], i.get("dataset", "ecommerce")) for i in items)
    note = (
        "v5 扩容评测集（[1B7] 任务，2026-11-22）：冻结 v4_600 600 条逐 dict 保留 + 新增 400 条 "
        f"（batch={BATCH_TAG}，金标由 compile_sql 生成、跨源条目 spec=COFFEE/SAAS_SPEC，"
        "scripts/build_dataset_v5_1000.py 可重建/自检）。"
        "新条目与冻结集问题串零重复；新 query 题全部通过构建期 mock 重答自检（what-if 条目"
        "SELECT 层假设系数一并比对），clarify/refusal 经 mock clarifier 实判、drill 经解析+"
        "取值校验+heavy 路由断言，全部 630 条 query 金标过 LIMIT 截断边界 strict 断言（AB-29）。"
        "新维度：三过滤 AND 组合 / 过滤×scenario 组合（假设系数×过滤×分组，复用 [1B7] what-if） / "
        "同题跨源三连变体（14 组 ecommerce×coffee×saas，条目带 dataset 字段） / "
        "clarify 两轮链深化（指标模糊/时间模糊/双模糊三支路） / drill 双维下钻。"
        f"构成：{dict(sorted(stats.items()))}"
    )
    payload = {"note": note, "items": items}
    if path is not None:
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    return note


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只跑自检与完整性校验，不写盘")
    args = ap.parse_args()

    problems = integrity_check()
    problems += self_check_new_queries()
    problems += self_check_new_kinds()
    problems += limit_invariant_check()
    if problems:
        print(f"自检未通过 {len(problems)} 条：")
        for p in problems:
            print("  -", p)
        return 1
    print("自检通过：新 query 题 mock 重答与金标同库一致（含 coffee/saas 条目按对应库比对、"
          "what-if 条目假设系数一并比对）；clarify/refusal verdict 实判一致；"
          "drill 解析合法+取值合法且路由 heavy；"
          "与冻结集零重复、id 连续无冲突、配比 252/49/51/48、同题跨源三连 14 组齐备；"
          "全部 630 条 query 金标过 LIMIT 截断边界 strict 断言（AB-29）")

    note = build(None if args.check else TARGET)
    print(note)
    if not args.check:
        print(f"已写入 {TARGET.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
