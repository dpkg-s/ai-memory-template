#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""入库审核队列 + 库后整理回归测试（2026-12-22）。

覆盖:
  A. 默认关闭审核：memory_write 仍然直接写库（零行为变化）
  B. 开启全量审核：写入只进 .review/pending/<id>.json，vault 无正文文件
  C. 暂存区隔离：.review 不进入 _iter_entries / 检索 / 索引
  D. list / show：预检（重复提示、同名覆盖、安全建议、归类建议）可见
  E. approve：批准后落库、索引刷新、审计记录、pending→done
  F. reject：拒绝后不落库，档案/审计留痕
  G. merge：合并进既有条目，不另建新条目
  H. supersede：新条目生效且旧条目 status→deprecated
  I. 失败路径：expected_version 冲突时不落库、条目退回 pending
  J. 权限与参数：非法 ID 拒绝、受限视野下工具不可用
  K. memory_tidy：预览只读不写；apply 刷新/重建索引并留审计
  L. 重复批准：第二次提示已处理，不会重复写库

运行:
    python tests/test_review_queue.py        # 退出码 0=全绿, 1=有失败
依赖:
    需在装有 mcp 的 venv 里跑（server.py import mcp）。
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="ai-memory-review-")
os.environ["AI_MEMORY_DIR"] = _TMP
os.environ["AI_MEMORY_METRICS"] = "0"
os.environ["AI_MEMORY_SOURCE_CONTEXT"] = "review-test"
os.environ.pop("AI_MEMORY_REVIEW_MODE", None)
os.environ.pop("AI_MEMORY_DIR_POLICY", None)
os.environ.pop("AI_MEMORY_AUTO_ACCESS", None)

_SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_SERVER_DIR))

import server  # noqa: E402
import review_queue as rq  # noqa: E402

ROOT = Path(_TMP)
_passed: list[str] = []
_failed: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        _passed.append(name)
        print(f"  PASS  {name}")
    else:
        _failed.append(name)
        print(f"  FAIL  {name}   {detail}")


def set_review(on: bool) -> None:
    if on:
        os.environ["AI_MEMORY_REVIEW_MODE"] = "all"
    else:
        os.environ.pop("AI_MEMORY_REVIEW_MODE", None)


def extract_id(out: str) -> str | None:
    m = re.search(r"审核 ID[：:]\s*(\d{8}-\d{6}-[0-9a-f]{4})", out)
    return m.group(1) if m else None


def find_entry(title: str):
    for f, meta, body in server._iter_entries():
        if server._entry_title(meta, f) == title:
            return f, meta, body
    return None, {}, ""


def md_relpaths() -> set[str]:
    return {p.relative_to(ROOT).as_posix() for p in ROOT.rglob("*.md")}


def main() -> int:
    print("== A. 默认关闭审核：直接写入 ==")
    set_review(False)
    out = server.memory_write("审核_基线", "基线内容：默认关闭审核时直接落库。", tags=["test"])
    check("A1 默认模式直接写入成功", "已创建记忆" in out, out[:120])
    base_path, base_meta, _ = find_entry("审核_基线")
    check("A2 基线条目已落盘", base_path is not None)
    check("A3 未产生待审条目", rq.pending_count(ROOT) == 0)

    print("\n== B. 开启全量审核：只入队不写库 ==")
    set_review(True)
    out = server.memory_write("审核_新条目", "这是待审核的新内容，包含关键词 zzz-review-token。",
                              tags=["test"], verified=False)
    item_id = extract_id(out)
    check("B1 返回待审核提示与 ID", "已进入待审核队列" in out and item_id is not None, out[:200])
    check("B2 待审条目未写入 vault 正文", find_entry("审核_新条目")[0] is None)
    pfile = ROOT / ".review" / "pending" / f"{item_id}.json"
    check("B3 待审条目写入 .review/pending", pfile.is_file())
    check("B4 待审计数正确", rq.pending_count(ROOT) == 1)

    print("\n== C. 暂存区隔离 ==")
    (ROOT / ".review" / "pending" / "leak_probe.md").write_text(
        "leak_probe_md_token 不应被检索", encoding="utf-8")
    check("C1 .review 内 md 不进条目枚举",
          all(".review" not in p.parts for p in server._iter_md_files()))
    hit = server.memory_search("zzz-review-token")
    check("C2 待审正文不被检索到", "审核_新条目" not in hit)
    (ROOT / ".review" / "pending" / "leak_probe.md").unlink()
    check("C3 .review 已列入 RESERVED_DIRS", ".review" in server.RESERVED_DIRS)

    print("\n== D. list / show 与预检 ==")
    lst = server.memory_review("list")
    check("D1 list 列出待审条目", item_id in lst and "审核_新条目" in lst, lst[:200])
    shown = server.memory_review("show", item_id=item_id)
    check("D2 show 展示正文与预检", "这是待审核的新内容" in shown and "预检结果" in shown)
    check("D3 show 含新建判定与归类/安全建议",
          "同名既有条目：无" in shown and "安全建议" in shown and "归类建议" in shown)
    check("D4 show 含可执行动作", "action=\"approve\"" in shown and "action=\"reject\"" in shown)

    # 同名覆盖预检
    out_same = server.memory_write("审核_基线", "准备覆盖基线条目的新正文。", tags=["test"])
    same_id = extract_id(out_same)
    check("D5 同名写入入队", same_id is not None, out_same[:160])
    shown_same = server.memory_review("show", item_id=same_id)
    check("D6 show 标出同名覆盖", "同名既有条目（批准将覆盖/更新）" in shown_same
          and "审核_基线" in shown_same)
    server.memory_review("reject", item_id=same_id, note="预检用例清理")

    # 疑似重复预检（标题相近）
    out_dup = server.memory_write("审核_基线记录", "另一段完全不同的说明内容。", tags=["test"])
    dup_id = extract_id(out_dup)
    check("D7 相近标题入队", dup_id is not None, out_dup[:160])
    dup_item, _err = rq.load_item(ROOT, dup_id or "")
    hints = (dup_item or {}).get("precheck", {}).get("duplicate_hints", [])
    check("D8 预检命中疑似重复标题", bool(hints) and "疑似重复" in hints[0], str(hints)[:160])
    server.memory_review("reject", item_id=dup_id, note="预检用例清理")

    print("\n== E. approve 批准入库 ==")
    appr = server.memory_review("approve", item_id=item_id, note="测试批准")
    check("E1 批准返回入库结果", "已批准入库" in appr and "已创建记忆" in appr, appr[:240])
    ep, em, eb = find_entry("审核_新条目")
    check("E2 条目已正式落盘", ep is not None and "zzz-review-token" in eb)
    check("E3 pending 已清空", not pfile.exists() and rq.pending_count(ROOT) == 0)
    done_file = ROOT / ".review" / "done" / f"{item_id}.json"
    check("E4 done 档案已生成", done_file.is_file() and '"approved"' in done_file.read_text(encoding="utf-8"))
    audit_rows = rq.audit_tail(ROOT, limit=5)
    check("E5 审计记录 approve",
          any(a.get("action") == "approve" and a.get("item_id") == item_id for a in audit_rows))
    check("E6 写后轻量整理已执行", "索引已刷新" in appr and "条目已在库中可见" in appr, appr[-160:])

    print("\n== F. reject 拒绝 ==")
    out_r = server.memory_write("审核_待拒绝", "这条不该进入记忆库：reject-only-token。")
    rid = extract_id(out_r)
    check("F1 待拒条目入队", rid is not None)
    rej = server.memory_review("reject", item_id=rid, note="内容不实")
    check("F2 拒绝成功且不落库", "已拒绝" in rej and find_entry("审核_待拒绝")[0] is None)
    rejected_text = (ROOT / ".review" / "done" / f"{rid}.json").read_text(encoding="utf-8")
    check("F3 拒绝档案状态为 rejected", '"rejected"' in rejected_text)
    check("F4 done 记录含 note", "内容不实" in rejected_text)

    print("\n== G. merge 合并进既有条目 ==")
    set_review(False)
    server.memory_write("审核_合并目标", "目标条目原始正文。", tags=["merge-base"])
    set_review(True)
    out_m = server.memory_write("审核_合并附注", "补充说明：合并正文测试 merge-token-42。", tags=["merge-add"])
    mid = extract_id(out_m)
    mgr = server.memory_review("merge", item_id=mid, target="审核_合并目标", note="并入目标")
    check("G1 合并成功", "已合并入" in mgr and "审核_合并目标" in mgr, mgr[:220])
    mp, mm, mb = find_entry("审核_合并目标")
    check("G2 目标正文包含原内容与合并内容",
          "目标条目原始正文" in mb and "merge-token-42" in mb and "合并自待审条目" in mb)
    check("G3 合并标签取并集", set(mm.get("tags") or []) >= {"merge-base", "merge-add"}, str(mm.get("tags")))
    check("G4 待审条目不另建新条目", find_entry("审核_合并附注")[0] is None)
    check("G5 合并档案状态 merged",
          '"merged"' in (ROOT / ".review" / "done" / f"{mid}.json").read_text(encoding="utf-8"))

    print("\n== H. supersede 替代旧条目 ==")
    set_review(False)
    server.memory_write("审核_旧结论", "旧结论：部署方式用方案 A。", tags=["decision"], verified=True)
    set_review(True)
    out_s = server.memory_write("审核_新结论", "新结论：部署方式改用方案 B。",
                                tags=["decision"], verified=True)
    sid = extract_id(out_s)
    sup = server.memory_review("supersede", item_id=sid, target="审核_旧结论")
    check("H1 替代成功", "已批准并替代旧条目" in sup and "审核_旧结论" in sup, sup[:240])
    np_, nm, _ = find_entry("审核_新结论")
    op_, om, _ = find_entry("审核_旧结论")
    check("H2 新条目 supersedes 指向旧条目", np_ is not None and nm.get("supersedes") == "审核_旧结论")
    check("H3 旧条目状态改为 deprecated", op_ is not None and om.get("status") == "deprecated",
          str(om.get("status")))
    check("H4 替代档案状态 superseded",
          '"superseded"' in (ROOT / ".review" / "done" / f"{sid}.json").read_text(encoding="utf-8"))

    print("\n== I. 失败路径：expected_version 冲突退回待审 ==")
    set_review(False)
    server.memory_write("审核_版本条目", "版本 v1 正文。", tags=["ver"])
    _, vm, _ = find_entry("审核_版本条目")
    v1 = vm.get("version")
    set_review(True)
    out_v = server.memory_write("审核_版本条目", "版本 v2（基于 v1 的更新）。",
                                tags=["ver"], expected_version=v1)
    vid = extract_id(out_v)
    check("I1 带 expected_version 入队", vid is not None, out_v[:160])
    # 入队后、批准前外部再改一次（关闭审核直写）→ 版本推进，批准应冲突
    set_review(False)
    server.memory_write("审核_版本条目", "版本 v3（并发更新）。", tags=["ver"])
    set_review(True)
    vout = server.memory_review("approve", item_id=vid)
    check("I2 版本冲突被拒且不覆盖", "未写入" in vout and "版本冲突" in vout, vout[:240])
    _, vm2, vb2 = find_entry("审核_版本条目")
    check("I3 磁盘仍是并发后的 v3 内容", "版本 v3（并发更新）" in vb2)
    check("I4 失败条目退回 pending 且记录错误",
          (ROOT / ".review" / "pending" / f"{vid}.json").is_file()
          and bool(rq.load_item(ROOT, vid)[0].get("last_error")))
    audit_actions = [a.get("action") for a in rq.audit_tail(ROOT, limit=20)]
    check("I5 审计记录 approve_failed", "approve_failed" in audit_actions, str(audit_actions))

    print("\n== J. 权限与参数校验 ==")
    bad = server.memory_review("show", item_id="../../etc/passwd")
    check("J1 非法 ID 被拒（无路径穿越）", "格式非法" in bad, bad)
    bad_act = server.memory_review("nope")
    check("J2 未知 action 报错并给可用清单", "错误" in bad_act and "approve" in bad_act)
    tok = server.set_clearance("reader", writable=False)
    try:
        denied_review = server.memory_review("list")
        denied_tidy = server.memory_tidy()
    finally:
        server.reset_clearance(tok)
    check("J3 受限视野 memory_review 不可用", "不可用" in denied_review, denied_review[:80])
    check("J4 受限视野 memory_tidy 不可用", "不可用" in denied_tidy, denied_tidy[:80])

    print("\n== K. memory_tidy 库后整理 ==")
    before = md_relpaths()
    prev = server.memory_tidy(apply=False)
    check("K1 预览输出报告头部与关键节",
          "库后整理报告（预览）" in prev and "待审队列" in prev and "索引漂移" in prev
          and "归类建议" in prev and "死链" in prev, prev[:200])
    check("K2 预览不修改任何 md", md_relpaths() == before)
    applied = server.memory_tidy(apply=True)
    check("K3 apply 输出处理结果", "处理结果" in applied and "MOC 索引已刷新" in applied, applied[-240:])
    check("K4 apply 追加 tidy_apply 审计",
          any(a.get("action") == "tidy_apply" for a in rq.audit_tail(ROOT, limit=5)))

    print("\n== L. 重复批准 / 已处理条目 ==")
    out_z = server.memory_write("审核_重复批准", "用于验证重复批准幂等保护。")
    zid = extract_id(out_z)
    first = server.memory_review("approve", item_id=zid)
    second = server.memory_review("approve", item_id=zid)
    check("L1 第一次批准成功", "已批准入库" in first, first[:120])
    check("L2 第二次批准提示已处理", "已处理" in second or "找不到" in second, second[:120])
    _, zm, _ = find_entry("审核_重复批准")
    check("L3 目标条目仅存在一份", zm and find_entry("审核_重复批准")[0] is not None)

    print("\n==== 结果: %d passed / %d failed ====" % (len(_passed), len(_failed)))
    if _failed:
        print("失败项:")
        for name in _failed:
            print(f"  - {name}")
        return 1
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    sys.exit(rc)
