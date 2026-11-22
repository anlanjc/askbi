"""JSONL 追加文件的大小轮转工具（tasks.jsonl / audit.jsonl 共用，[1B7] 可观测升级）。

评审 5.0 AB-3/AB-5 观察项：tasks.jsonl 曾实测涨到 6.6 MB 单文件无界增长——
超 N 字节换新保留 K 份（.1 最新 … .K 最旧，超出淘汰最旧）。

- **原子性**：os.replace 同卷原子改名，轮转只挪整文件，不搬行——已在盘的行
  一个字节不丢；撕裂行（崩溃残留的无换行半行）随文件整体滚入备份，加载端按
  损坏行容错跳过（追加端负责在新行前补 \n，见各写入方的 heal 逻辑）。
- **并发**：改名必须与追加在同一把写锁窗口内（写入方职责），否则并发追加会
  追到已改名的旧句柄上（行丢失）；本模块只提供纯文件操作，不持锁。
- **多 worker 注记**：轮转假定单进程口径（与 task_store 归档改名同一假设），
  多进程写同一 JSONL 属 PRODUCTION_GAP 存量项，不在本批范围。
"""

from __future__ import annotations

import os
from pathlib import Path


def shift_backups(path: Path, keep: int) -> None:
    """把编号备份整体后移一格（.i → .i+1），再把当前文件滚成 .1。

    从最旧端开始移（.K-1 → .K 先行）：os.replace 原子覆盖目标位，恰好实现
    "超出 K 份淘汰最旧"；不足 K 份时缺失位自然跳过。
    """
    for i in range(keep - 1, 0, -1):
        src = path.with_name(f"{path.name}.{i}")
        if src.exists():
            os.replace(src, path.with_name(f"{path.name}.{i + 1}"))
    if path.exists():
        os.replace(path, path.with_name(f"{path.name}.1"))


def rotated_paths(path: Path, keep: int) -> list[Path]:
    """存在的编号备份，按旧 → 新排序（.K … .1）——重启加载/流式读按此序追
    时序（后写覆盖先写，last-wins 去重与单文件时代逐字同语义）。"""
    out: list[Path] = []
    for i in range(keep, 0, -1):
        p = path.with_name(f"{path.name}.{i}")
        if p.exists():
            out.append(p)
    return out


def rotate_if_needed(path: Path, max_bytes: int, incoming: int, keep: int) -> int:
    """追加前调用：当前文件 + 新行超过 max_bytes 则先轮转。返回追加起点语义
    （0=新文件；>0=现存字节数）。调用方必须持有自己的写锁（本模块不持锁）。

    AB-6b-F3（评审 6.0）：口径契约——max_bytes 与 stat().st_size 同为**UTF-8
    字节**，incoming 必须传新行的 len(line.encode('utf-8'))（不得传字符数：
    中文行 1 字 = 3 字节，字符口径阈值虚高近 2/3）。
    """
    if max_bytes <= 0:
        return 0
    try:
        size = path.stat().st_size
    except OSError:
        return 0
    if size + incoming > max_bytes:
        shift_backups(path, keep)
        return 0
    return size


def needs_newline_heal(path: Path, size: int) -> bool:
    """现存文件末行是否缺换行（崩溃撕裂残留）：是则写入方须先补 \n 再追加，
    防止新记录与撕裂半行拼成一行的静默合并（拼上的记录会随撕裂行一起被
    损坏行容错吞掉——"半写不丢"的红线在写入端收口）。"""
    if size <= 0:
        return False
    try:
        with path.open("rb") as f:
            f.seek(-1, os.SEEK_END)
            return f.read(1) != b"\n"
    except OSError:
        return False
