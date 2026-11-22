"""管理面审计日志：谁在何时通过什么对什么做了什么（只追加 JSONL，结构化字段）。

对齐 agentgate 的 admin 审计模式（app/api/admin.py::_audit + AuditLog 表）：

- **结构化字段**：actor / action / target_type / target_id / detail——detail 只放
  非敏感摘要（计数、归档文件名、配置 from→to）；密钥类内容永不入审计面
  （本仓库密钥都在 .env，配置端点只收布尔开关，天然隔离）。
- **"同事务"语义的 JSONL 翻译**：agentgate 用 SQLAlchemy 同 session 提交实现
  "审计与业务变更要么都落要么都不落"；本仓库存储层是追加 JSONL（无 DB，见
  task_store 模块头的权衡），对应实现 = 变更与审计在**同一把锁窗口**内先后落盘，
  审计写失败 → 已执行变更立即回滚（任务清除=归档改名回去、缓存清空=条目恢复、
  配置变更=写回原值）并向客户端返回 500——"改了但没记"/"记了但没改"两个窗口都关死。
- **只追加**：审计行一经写入不修改不删除；轮转窗口（K=5×10MB）内留盘可回放，
  超出窗口按设计淘汰（AB-6b-F4 措辞校准）；查询端点（GET /api/admin/audit）只读。

多 worker 注记：JSONL 追加在多进程下行级原子性靠单行小写入；任务清除的归档
改名假定单 worker 口径（演示/单机部署）——多 worker 管理面属 PRODUCTION_GAP。
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from pathlib import Path

from .config import get_settings
from .jsonl_rotation import needs_newline_heal, rotate_if_needed, rotated_paths

# [1B7] JSONL 大小轮转缺省（评审 5.0 AB-3/AB-5，与 task_store 同参数同语义）
_ROTATE_MAX_BYTES_DEFAULT = 10 * 1024 * 1024
_ROTATE_KEEP_DEFAULT = 5


class AuditLog:
    """追加式 JSONL 审计日志（损坏行跳过，容错策略与 TaskStore 一致）。

    [1B7] 升级：①大小轮转（超 N 字节换新保留 K 份，追加前在同一把 _lock 窗口内
    改名——追加与轮转零交叉）；②list 改流式逐行读（deque(maxlen=limit) 只留最新
    limit 条，全量 read_text 内存尖峰收口，历史跨编号备份可读）；③写失败留痕
    计数 write_failures（/metrics 渲染 askbi_audit_write_failures_total）——
    语义零变化：写失败仍向上抛（"同事务"回滚语义由调用方执行，见模块头）。
    """

    def __init__(self, path: Path | None = None,
                 rotate_max_bytes: int | None = None, rotate_keep: int | None = None):
        self.path = path or (get_settings().db_abs_path.parent / "audit.jsonl")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.rotate_max_bytes = (
            _ROTATE_MAX_BYTES_DEFAULT if rotate_max_bytes is None else rotate_max_bytes
        )
        self.rotate_keep = _ROTATE_KEEP_DEFAULT if rotate_keep is None else rotate_keep
        self._lock = threading.Lock()   # 追加/轮转原子性：并发管理操作的行不交叉
        self._write_failures = 0        # [1B7] 写失败留痕（计数后原样上抛）

    @property
    def write_failures(self) -> int:
        """审计落盘失败次数（留痕可观测；失败本身仍向上抛，不吞）。"""
        return self._write_failures

    def record(
        self, actor: str, action: str, target_type: str, target_id: str,
        detail: dict | None = None,
    ) -> dict:
        event = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "actor": actor,
            "action": action,             # task.clear / cache.clear / config.update / ...
            "target_type": target_type,   # task_store / query_cache / settings / ...
            "target_id": target_id,
            "detail": detail or {},
        }
        line = json.dumps(event, ensure_ascii=False, default=str) + "\n"
        with self._lock:
            try:
                # 轮转阈值按 UTF-8 字节口径（AB-6b-F3：中文行 1 字 = 3 字节，
                # 与 stat 字节口径一致，不得传字符数）
                size = rotate_if_needed(
                    self.path, self.rotate_max_bytes,
                    len(line.encode("utf-8")), self.rotate_keep)
                prefix = "\n" if needs_newline_heal(self.path, size) else ""
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(prefix + line)
            except Exception:
                # [1B7] 写失败留痕后原样上抛：调用方（task/cache clear 的"同事务"
                # 翻译）据此回滚业务变更——本类不吞异常，只补观测。
                self._write_failures += 1
                raise
        return event

    def list(self, limit: int = 100) -> list[dict]:
        """最新在前（与 /api/tasks 的阅读顺序一致）。

        [1B7] 流式读：跨编号备份（旧→新）+ 活动文件逐行扫，deque(maxlen=limit)
        只留最新 limit 条后反转——轮转窗口（K=5×10MB）内留盘可回放，超出窗口
        按设计淘汰（AB-6b-F4 措辞校准），内存峰值受 limit 约束
        （曾 read_text 全量进内存）。读在 _lock 窗口内：与追加/轮转互不交叉
        （Windows 上改名撞上打开中的读句柄会 PermissionError，锁窗口关死）。
        """
        events: deque[dict] = deque(maxlen=max(0, limit))
        with self._lock:
            files = [*rotated_paths(self.path, self.rotate_keep), self.path]
            for file in files:
                if not file.exists():
                    continue
                with file.open(encoding="utf-8") as f:
                    for raw in f:
                        if not raw.strip():
                            continue
                        try:
                            events.append(json.loads(raw))
                        except Exception:  # noqa: BLE001, S112  # 损坏行跳过（追加日志的有意容错，与 TaskStore 同策略）
                            continue
        return list(reversed(events))


_AUDIT: AuditLog | None = None


def get_audit_log() -> AuditLog:
    global _AUDIT
    if _AUDIT is None:
        _AUDIT = AuditLog()
    return _AUDIT
