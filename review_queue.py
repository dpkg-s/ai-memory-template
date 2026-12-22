# -*- coding: utf-8 -*-
"""入库审核队列（严格写闸门 + 独立暂存区 + 审计，2026-12-22）。

设计要点
--------
* **独立暂存区**：待审内容不落入 vault 正文，而是以 JSON 存放在
  ``<vault>/.review/pending/<id>.json``。``.review`` 已登记进 ``RESERVED_DIRS``
  ⇒ 不进检索、双链、索引与 MOC；被拒绝的条目永远不会进入记忆库。
* **全量审核**：由环境变量 ``AI_MEMORY_REVIEW_MODE=all`` 开启（默认 ``off``，
  保持既有测试与旧行为不变）。开启后 ``memory_write`` / ``memory_commit``
  一律只入队，不直接写盘；批准入口 ``memory_review(action="approve")`` 在
  服务端以旁路上下文调用原写入实现，保证分类、索引、时间线、审计一致。
* **审计可追溯**：每次批准 / 拒绝 / 合并 / 替代 / 失败都追加一行到
  ``.review/audit.jsonl``，并保留完整条目档案到 ``.review/done/``。
* **原子认领**：``claim()`` 用 ``os.replace`` 把条目从 ``pending/`` 原子移入
  ``processing/`` ⇒ 并发点两次批准只有一次能拿到条目。

本模块只依赖标准库（属叶子模块），不 import server；由 server 组装调用。
"""
from __future__ import annotations

import json
import os
import re
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any

REVIEW_DIRNAME = ".review"
REVIEW_MODE_ENV = "AI_MEMORY_REVIEW_MODE"

_ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4}$")
_TRUTHY = {"all", "on", "strict", "1", "true", "yes"}


def review_mode() -> str:
    """返回当前审核档位：``all``（全量审核）或 ``off``（默认关闭）。"""
    raw = os.environ.get(REVIEW_MODE_ENV, "").strip().lower()
    return "all" if raw in _TRUTHY else "off"


def review_enabled() -> bool:
    return review_mode() == "all"


def actor() -> str:
    """审计操作者标识：优先来源上下文环境变量。"""
    return (os.environ.get("AI_MEMORY_SOURCE_CONTEXT") or "unknown").strip()


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def review_dir(vault: Path) -> Path:
    return Path(vault) / REVIEW_DIRNAME


def pending_dir(vault: Path) -> Path:
    return review_dir(vault) / "pending"


def processing_dir(vault: Path) -> Path:
    return review_dir(vault) / "processing"


def done_dir(vault: Path) -> Path:
    return review_dir(vault) / "done"


def audit_path(vault: Path) -> Path:
    return review_dir(vault) / "audit.jsonl"


def _ensure(vault: Path) -> None:
    for d in (pending_dir(vault), processing_dir(vault), done_dir(vault)):
        d.mkdir(parents=True, exist_ok=True)


def _atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _read_item(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _new_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


def valid_id(item_id: str | None) -> bool:
    return bool(item_id and _ID_RE.match(item_id))


def enqueue(vault: Path, tool: str, args: dict[str, Any],
            precheck: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """把一次写入放进待审队列；返回 ``(item_id, item)``。"""
    _ensure(vault)
    for _ in range(8):
        item_id = _new_id()
        path = pending_dir(vault) / f"{item_id}.json"
        item = {
            "id": item_id,
            "status": "pending",
            "created_at": _now(),
            "tool": tool,
            "args": args,
            "precheck": precheck,
            "attempts": 0,
        }
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(item, fh, ensure_ascii=False, indent=2)
        return item_id, item
    raise RuntimeError("无法生成唯一审核 ID（同一秒内冲突过多）")


def list_pending(vault: Path, limit: int = 50) -> list[dict[str, Any]]:
    """列出待审条目（新→旧）。``limit<=0`` 表示不限量。"""
    d = pending_dir(vault)
    if not d.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(d.glob("*.json"), reverse=True):
        data = _read_item(path)
        if data is not None:
            items.append(data)
    if limit > 0:
        return items[:limit]
    return items


def pending_count(vault: Path) -> int:
    d = pending_dir(vault)
    return len(list(d.glob("*.json"))) if d.is_dir() else 0


def load_item(vault: Path, item_id: str) -> tuple[dict[str, Any] | None, str | None]:
    """按 ID 读取条目（pending → processing → done），找不到返回 ``(None, None)``。"""
    if not valid_id(item_id):
        return None, "审核 ID 格式非法（应形如 20261222-113000-a1b2）"
    for sub in (pending_dir(vault), processing_dir(vault), done_dir(vault)):
        path = sub / f"{item_id}.json"
        if path.is_file():
            item = _read_item(path)
            if item is None:
                return None, f"条目文件损坏：{path.name}"
            return item, None
    return None, "找不到该审核条目（可能已处理或 ID 错误）"


def claim(vault: Path, item_id: str) -> tuple[Path | None, dict[str, Any] | None, str | None]:
    """原子认领待审条目：pending → processing。返回 ``(路径, 条目, 错误)``。"""
    if not valid_id(item_id):
        return None, None, "审核 ID 格式非法"
    _ensure(vault)
    src = pending_dir(vault) / f"{item_id}.json"
    dst = processing_dir(vault) / f"{item_id}.json"
    if dst.exists():
        return None, None, "该条目正在处理中"
    try:
        os.replace(src, dst)
    except FileNotFoundError:
        if (done_dir(vault) / f"{item_id}.json").exists():
            return None, None, "该条目已处理（见 done 档案或 memory_review(action=\"audit\")）"
        return None, None, "找不到待审条目（可能已处理或 ID 错误）"
    except OSError as exc:
        return None, None, f"认领待审条目失败：{exc}"
    item = _read_item(dst)
    if item is None:
        return None, None, "待审条目文件损坏，已保留在 processing/ 等待人工检查"
    return dst, item, None


def release(vault: Path, item_id: str, item: dict[str, Any]) -> None:
    """把已认领但未写入成功的条目退回 pending/（附最后一次错误信息）。"""
    _ensure(vault)
    src = processing_dir(vault) / f"{item_id}.json"
    dst = pending_dir(vault) / f"{item_id}.json"
    _atomic_write_json(dst, item)
    try:
        src.unlink()
    except FileNotFoundError:
        pass


def record_error(vault: Path, item_id: str, item: dict[str, Any], error: str) -> dict[str, Any]:
    """给 processing/ 中的条目标注失败原因并写回。"""
    item = dict(item)
    item["attempts"] = int(item.get("attempts") or 0) + 1
    item["last_error"] = str(error)[:1000]
    item["last_attempt_at"] = _now()
    path = processing_dir(vault) / f"{item_id}.json"
    _ensure(vault)
    _atomic_write_json(path, item)
    return item


def append_audit(vault: Path, entry: dict[str, Any]) -> None:
    """向 audit.jsonl 追加一行审计记录（单行 JSON）。"""
    _ensure(vault)
    line = json.dumps(entry, ensure_ascii=False)
    with open(audit_path(vault), "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def finish(vault: Path, item_id: str, item: dict[str, Any], status: str,
           *, action: str, note: str | None = None, target: str | None = None,
           result: str | None = None, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """结案：写入 done 档案、移除 processing、追加审计记录。"""
    _ensure(vault)
    done = dict(item)
    done["status"] = status
    done["decided_at"] = _now()
    done["decided_by"] = actor()
    if note:
        done["note"] = note
    if target:
        done["target"] = target
    if result is not None:
        done["result"] = result[:4000]
    if extra:
        done.update(extra)
    done_path = done_dir(vault) / f"{item_id}.json"
    _atomic_write_json(done_path, done)
    proc = processing_dir(vault) / f"{item_id}.json"
    try:
        proc.unlink()
    except FileNotFoundError:
        pass
    args = done.get("args") if isinstance(done.get("args"), dict) else {}
    entry = {
        "at": done["decided_at"],
        "action": action,
        "item_id": item_id,
        "status": status,
        "tool": done.get("tool"),
        "title": args.get("title"),
        "target": target,
        "note": note,
        "actor": done.get("decided_by"),
        "result_preview": (result or "")[:500],
    }
    append_audit(vault, entry)
    return done


def audit_tail(vault: Path, limit: int = 20) -> list[dict[str, Any]]:
    """读取最近 ``limit`` 条审计记录（新→旧）。"""
    path = audit_path(vault)
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in reversed(lines[-max(limit, 1) * 2:]):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict):
            out.append(obj)
        if len(out) >= limit:
            break
    return out
