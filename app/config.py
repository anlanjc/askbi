"""全局配置：单一来源，pydantic-settings 驱动，.env 可覆盖。"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    # 功能档位：conservative（默认）= 实验功能全关，行为可预测、可随时回滚；
    # full = 一键开启缓存/指代消解/澄清挂起（演示与个人使用），单开关仍可显式覆盖。
    # AB-17（评审 5.0）：改 Literal 枚举启动期 fail-fast——此前 str 无校验，
    # PROFILE=ful/production 这类拼错静默按 conservative 行为跑（无任何提示，
    # 实验开关永远开不起来）。conservative/full 合法值行为零变化。
    profile: Literal["conservative", "full"] = "conservative"

    # LLM
    llm_provider: str = "mock"  # mock | deepseek | openai_compatible
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"
    openai_base_url: str = ""
    openai_api_key: str = ""
    openai_model: str = ""

    # 数据
    db_path: str = "data/askbi.duckdb"
    dataset: str = "ecommerce"  # 数据源选择（app/data/registry.py 注册表：ecommerce | coffee | saas | hotel）
    generator_seed: int = 42
    generator_months: int = 24
    generator_end_month: str = "2026-09"

    # 安全
    sql_timeout_seconds: float = 10.0
    # 注（ASKBI-4，评审 4.0）：曾声明 ROLE 字段并文档化「环境级行级权限角色」，
    # 但全仓零消费——实际角色永远来自请求体（schemas.py 默认 boss）。死配置已删，
    # 不留"设了毫无效果"的假开关；行级权限的合法入口是请求体 role 字段。

    # 编排
    max_sql_repairs: int = 2
    max_qa_revisions: int = 2
    rag_backend: str = "tfidf"
    rag_topk: int = 3

    # 查询缓存（E4③：同 DSL 指纹回放 + TTL/版本双闸；默认关闭，行为与无缓存一致）
    cache_enabled: bool = False
    followup_enabled: bool = False   # 多轮指代消解（E 系原创），默认关闭
    clarify_suspend_enabled: bool = False  # E4②：澄清挂起/恢复（checkpointer interrupt），默认关闭
    cache_ttl_seconds: int = 300
    cache_max_entries: int = 256
    # singleflight 等待上界（AB 车道）：同 key 在飞时等待者最多等这么久，超时 fail-open 自行执行
    cache_flight_wait_seconds: float = 5.0

    # 服务
    api_key: str = ""
    # 管理面门禁：留空=开放但全审计（演示友好，与 api_key 同哲学）；配置后 /api/admin/* 须带 X-Admin-Token
    admin_token: str = ""
    # AB-HR2 属主隔离（PRODUCTION_GAP 2b 第一块拼图）：默认关=存量行为逐字零变化；
    # 开启后 thread 创建绑定 X-Owner-Token（SHA-256 落盘，明文不落盘），
    # resume/任务明细/反馈/导出/列表过滤全路径校验属主，非属主 403（fail-closed）。
    # 属安全姿态开关而非演示功能——不进 PROFILE=full 自动开启清单。
    owner_check_enabled: bool = False

    # 多租户（PRODUCTION_GAP 2b 第二块拼图）：api_key → tenant_id 声明式映射。
    # 空 dict（默认）= 单租户模式：任务/审计/metrics 全路径零新增键（行为逐字零变化）；
    # 非空 = 多租户模式：X-API-Key 在 map 中精确匹配 → 该 tenant_id（未出示/未匹配
    # → 缺省租户 "default"，未归属流量不丢失）；tenant_map 的键同时成为合法 API key
    # （api_key 鉴权开启时一并放行——租户 key 即租户凭证）。env 形态为 JSON：
    # TENANT_MAP='{"sk-a":"tenant-a","sk-b":"tenant-b"}'。
    # 任务记录键名 tenant；/api/metrics?tenant=X 按租户过滤聚合（缺省=全局聚合）。
    # 与属主隔离两层正交：owner 管结果分发（X-Owner-Token），tenant 管用量归属
    # （X-API-Key）——同租户内属主隔离照常生效。
    # 正式租户体系（per-tenant 配额/账单/独立身份源）仍留档 PRODUCTION_GAP。
    tenant_map: dict[str, str] = {}

    @property
    def db_abs_path(self) -> Path:
        p = Path(self.db_path)
        return p if p.is_absolute() else PROJECT_ROOT / p

    def model_post_init(self, __context, /) -> None:
        """PROFILE=full 时为未显式配置的实验功能补默认开（显式配置永远优先）。

        只翻转"默认关"的三个实验开关，不碰安全/编排参数——
        档位是演示便利，不是绕过配置的旁路。
        """
        if self.profile == "full":
            for field in ("cache_enabled", "followup_enabled", "clarify_suspend_enabled"):
                if field not in self.model_fields_set:
                    setattr(self, field, True)


@lru_cache
def get_settings() -> Settings:
    return Settings()
