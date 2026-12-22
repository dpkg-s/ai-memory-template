# -*- coding: utf-8 -*-
"""入库审核队列（严格写闸门 + 独立暂存区 + 审计，2026-12-22）。

设计要点
--------
* **三种档位**（由环境变量 ``AI_MEMORY_REVIEW_MODE`` 控制，默认 ``off``）：
  - ``off``：旧行为，写入直接落盘（既有测试与默认不变）。
  - ``auto``：**自动审核为主**（2026-12-22）——``memory_write`` /
    ``memory_commit`` 先过确定性规则引擎 ``auto_decide()``：全部硬规则通过
    则自动放行并写入；命中高置信红线（凭据实值、正文空/控制字符、标题非法）
    自动拒绝并留档；格式类问题（控制字符、标题换行/超长等）先由
    ``auto_fix_format()`` 自动修复后重审，仍不通过则把原因作为**错误返回给
    调用方 AI** 修正重试；只有低置信/高影响的例外（疑似重复、同名覆盖、敏感
    信息、正文过短、预检异常）才入队等人工。
  - 审核结果是给调用方 AI 的反馈：拒绝返回以 ``错误：`` 开头并附可执行修正
    提示，而不是静默成功。
  - ``all``：**全量人工审核**——一律只入队不直接写盘，全部由
    ``memory_review(action="approve")`` 处理。
* **独立暂存区**：待审内容不落入 vault 正文，而是以 JSON 存放在
  ``<vault>/.review/pending/<id>.json``。``.review`` 已登记进 ``RESERVED_DIRS``
  ⇒ 不进检索、双链、索引与 MOC；被拒绝的条目永远不会进入记忆库。
* **批准写入一致性**：批准入口 ``memory_review(action="approve")`` 在服务端以
  旁路上下文调用原写入实现，保证分类、索引、时间线、审计一致。
* **审计可追溯**：每次批准 / 拒绝 / 合并 / 替代 / 失败（含自动判定
  ``auto_approve`` / ``auto_reject`` / ``auto_escalate``）都追加一行到
  ``.review/audit.jsonl``，需留档的完整条目档案保留到 ``.review/done/``。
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
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
# 零宽字符 / 双向控制符 / BOM：AI 或网页复制常见隐形脏字符，与 _CTRL_RE 一起清洗。
_INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_TRUTHY = {"all", "on", "strict", "1", "true", "yes"}

# 自动审核（mode=auto · 标准档）的阈值：模块常量，便于单测与后续调参。
AUTO_MIN_BODY_CHARS = 20      # 正文低于此字数 → 转人工（低体量存疑）
AUTO_MAX_TITLE_CHARS = 120    # 标题超过此长度 → 自动拒绝（结构非法）


def review_mode() -> str:
    """返回当前审核档位：``auto``（自动审核为主）/ ``all``（全量人工）/ ``off``。

    ``auto`` 单独识别（不做前缀匹配，避免 ``autox`` 之类误开）；其余旧的真值
    写法（``all``/``on``/``strict``/``1``/``true``/``yes``）仍映射到 ``all``。
    """
    raw = os.environ.get(REVIEW_MODE_ENV, "").strip().lower()
    if raw == "auto":
        return "auto"
    if raw in _TRUTHY:
        return "all"
    return "off"


def review_enabled() -> bool:
    return review_mode() != "off"


def has_control_chars(text: str) -> bool:
    """正文是否含除 \\t \\n \\r 之外的控制字符（结构校验用）。"""
    return bool(_CTRL_RE.search(str(text or "")))


def auto_fix_format(title: str, content: str) -> tuple[str, str, list[str]]:
    """自动修复**格式类**问题（不改语义）：返回 ``(新标题, 新正文, 修复项)``。

    覆盖的高置信可修项：
      * 标题：去控制字符/隐形字符、换行与连续空白折叠为单空格、截断至
        ``AUTO_MAX_TITLE_CHARS``；过短/为空不臆造，交由拒绝报错给 AI。
      * 正文：去控制字符与零宽/双向控制符；去首尾空白。
    修复项为空表示无需修复。凭据实值等语义红线不在此处理。
    """
    fixes: list[str] = []
    t0 = str(title or "")
    t = _INVISIBLE_RE.sub("", _CTRL_RE.sub("", t0))
    t = re.sub(r"[\r\n\t]+", " ", t)
    t = re.sub(r" {2,}", " ", t).strip()
    if t != t0:
        fixes.append("标题去控制/换行/多余空白")
    if len(t) > AUTO_MAX_TITLE_CHARS:
        t = t[:AUTO_MAX_TITLE_CHARS].rstrip()
        fixes.append(f"标题截断至 {AUTO_MAX_TITLE_CHARS} 字")

    c0 = str(content or "")
    c = _INVISIBLE_RE.sub("", _CTRL_RE.sub("", c0)).strip()
    if c != c0:
        fixes.append("正文去控制/隐形字符并去首尾空白")
    return t, c, fixes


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


def append_auto_audit(vault: Path, *, action: str, tool: str, title: str,
                      note: str = "", result_preview: str = "") -> None:
    """追加一行「自动审核」审计（无待审条目的凡例：auto_approve 等）。"""
    append_audit(vault, {
        "at": _now(),
        "action": action,
        "item_id": None,
        "status": action,
        "tool": tool,
        "title": title,
        "note": note,
        "actor": "auto-review",
        "result_preview": str(result_preview)[:500],
    })


def auto_decide(precheck: dict[str, Any], tool: str = "") -> dict[str, Any]:
    """自动审核（mode=auto · 标准档）：只读 precheck 做确定性判定。

    返回 ``{"decision": "approve"|"reject"|"escalate", "reasons": [...]}``：
      * ``reject``  —— 高置信不该入库：正文空/含控制字符、标题非法（空、
        过长、含换行）、安全定级 ``secret``（疑似凭据实值）。自动拒绝、留档，
        不写 vault。
      * ``escalate`` —— 低置信/高影响，**才**转人工：疑似重复/冲突、同名覆盖、
        安全定级 ``sensitive``、正文过短（< ``AUTO_MIN_BODY_CHARS``）、预检项
        本身异常（fail-safe：判不了就不放行）。
      * ``approve`` —— 其余自动放行（写后走轻量整理）。

    优先级 reject > escalate > approve；本函数不依赖 server、不读盘。
    """
    pre = precheck if isinstance(precheck, dict) else {}
    title = str(pre.get("title") or "").strip()
    chars = int(pre.get("content_chars") or 0)
    acc = pre.get("access_suggestion")
    acc = acc if isinstance(acc, dict) else {}
    sec = str(acc.get("security") or "")

    reject: list[str] = []
    escalate: list[str] = []

    if chars <= 0:
        reject.append("正文为空")
    if pre.get("bad_chars"):
        reject.append("正文含控制字符")
    if (not title or len(title) > AUTO_MAX_TITLE_CHARS
            or "\n" in title or "\r" in title
            or has_control_chars(title) or _INVISIBLE_RE.search(title)):
        reject.append(
            f"标题非法（空 / 超过 {AUTO_MAX_TITLE_CHARS} 字 / 含换行或控制字符）")
    if sec == "secret":
        reject.append("疑似凭据实值（安全定级 secret），凭据类内容不得入库")

    # 以下都是「转人工」的例外；预检异常按 fail-safe 转人工而非放行
    if pre.get("duplicate_hints_error"):
        escalate.append(f"重复检查异常：{str(pre.get('duplicate_hints_error'))[:160]}")
    elif pre.get("duplicate_hints"):
        escalate.append(f"疑似重复/冲突 {len(pre.get('duplicate_hints') or [])} 条")
    if pre.get("same_title_error"):
        escalate.append(f"同名检查异常：{str(pre.get('same_title_error'))[:160]}")
    elif pre.get("same_title"):
        escalate.append("将覆盖同名条目（覆盖保护）")
    if pre.get("access_error"):
        escalate.append(f"安全定级异常：{str(pre.get('access_error'))[:160]}")
    elif sec == "sensitive":
        escalate.append("含敏感信息（自动定级 sensitive）")
    if 0 < chars < AUTO_MIN_BODY_CHARS:
        escalate.append(f"正文过短（{chars} < {AUTO_MIN_BODY_CHARS} 字）")

    if reject:
        return {"decision": "reject", "reasons": reject + escalate}
    if escalate:
        return {"decision": "escalate", "reasons": escalate}
    return {"decision": "approve", "reasons": [
        f"硬规则全过：无重复、非同名覆盖、无敏感实值"
        f"（安全定级 {sec or 'unknown'}）、正文 {chars} 字"
    ]}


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
    # 结案即清掉未结状态：正常流经 claim() 后只剩 processing/，自动拒绝等
    # 直接结案的流里条目仍在 pending/；两处都清，避免同一 ID 残留成双份。
    for leftover in (processing_dir(vault) / f"{item_id}.json",
                     pending_dir(vault) / f"{item_id}.json"):
        try:
            leftover.unlink()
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
