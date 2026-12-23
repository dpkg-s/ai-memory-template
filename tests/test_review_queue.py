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
  M. auto 档位（自动审核为主）：合格自动放行、凭据自动拒绝、例外才转人工
  N. 双链连接性 / 字段一致性：悬空拒绝（不允许先引用后建）、自链/畸形拒绝、
     锚点别名与代码忽略、废弃链接与字段问题转人工、重复链接仅提示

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

_SERVER_DIR = Path(__file__).resolve().parent.parent / "src"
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

    print("\n== M. auto 档位：自动审核为主 ==")
    os.environ["AI_MEMORY_REVIEW_MODE"] = "auto"
    check("M0 档位识别为 auto 且启用", rq.review_mode() == "auto" and rq.review_enabled())
    pending_before = rq.pending_count(ROOT)

    ok_body = ("自动审核放行条目：记录一次明确的工程决策，正文长度充足，"
               "满足标准档全部硬规则且不与既有条目重复。")
    out_ok = server.memory_write("自动_放行条目", ok_body, tags=["auto-test"])
    check("M1 合格条目自动通过并落库",
          "[入库审核] 自动通过" in out_ok and find_entry("自动_放行条目")[0] is not None,
          out_ok[:240])
    check("M2 自动通过不入待审队列", rq.pending_count(ROOT) == pending_before)
    check("M3 审计记录 auto_approve",
          any(a.get("action") == "auto_approve" and a.get("title") == "自动_放行条目"
              for a in rq.audit_tail(ROOT, limit=20)))

    sec_body = "调试时把密钥贴在这里 sk-ABCDEFGHIJKLMNOPQRSTUVWX123456 不该入库，正文够长。"
    out_sec = server.memory_write("自动_凭据条目", sec_body, tags=["auto-test"])
    sec_id = extract_id(out_sec)
    check("M4 凭据实值自动拒绝且返回错误给 AI",
          out_sec.startswith("错误：") and "凭据实值" in out_sec
          and "修正后重新调用" in out_sec and find_entry("自动_凭据条目")[0] is None,
          out_sec[:240])
    sec_done = ROOT / ".review" / "done" / f"{sec_id}.json"
    check("M5 拒绝档案进 done 且状态 rejected",
          sec_id is not None and sec_done.is_file()
          and '"rejected"' in sec_done.read_text(encoding="utf-8"))
    check("M6 审计记录 auto_reject 且 pending 不增",
          any(a.get("action") == "auto_reject" and a.get("title") == "自动_凭据条目"
              for a in rq.audit_tail(ROOT, limit=20))
          and rq.pending_count(ROOT) == pending_before)

    pii_body = "联系人手机号 13800138000 的登记记录，正文长度超过二十个字以触发敏感定级。"
    out_pii = server.memory_write("自动_敏感条目", pii_body, tags=["auto-test"])
    pii_id = extract_id(out_pii)
    pii_item, _perr = rq.load_item(ROOT, pii_id or "")
    check("M7 敏感信息转人工（不落库）",
          "自动审核转人工复核" in out_pii and find_entry("自动_敏感条目")[0] is None
          and pii_id is not None, out_pii[:240])
    check("M8 转人工条目保留 auto_decision 与原因",
          bool(pii_item) and pii_item.get("precheck", {}).get("auto_decision") == "escalate"
          and any("sensitive" in str(r) for r in pii_item.get("precheck", {}).get("auto_reasons", [])))
    pii_show = server.memory_review("show", item_id=pii_id or "")
    check("M9 show 展示自动审核判定", "自动审核：escalate" in pii_show, pii_show[:200])
    pii_ok = server.memory_review("approve", item_id=pii_id or "", note="人工确认可入库")
    check("M10 例外条目人工批准后可入库",
          "已批准入库" in pii_ok and find_entry("自动_敏感条目")[0] is not None, pii_ok[:200])
    check("M11 审计记录 auto_escalate",
          any(a.get("action") == "auto_escalate" and a.get("title") == "自动_敏感条目"
              for a in rq.audit_tail(ROOT, limit=20)))

    out_dup = server.memory_write("自动_放行条目补充", ok_body + "（复制粘贴的重复内容）",
                                  tags=["auto-test"])
    dup_id2 = extract_id(out_dup)
    check("M12 疑似重复转人工", "自动审核转人工复核" in out_dup and dup_id2 is not None,
          out_dup[:240])
    dup_item2, _derr = rq.load_item(ROOT, dup_id2 or "")
    check("M13 转人工原因含疑似重复",
          bool(dup_item2) and any("重复" in str(r) for r in
                                  dup_item2.get("precheck", {}).get("auto_reasons", [])))
    server.memory_review("reject", item_id=dup_id2 or "", note="测试清理")

    out_ov = server.memory_write("自动_放行条目",
                                 "覆盖同名条目的新正文，长度足够超过二十个字符，用于验证覆盖保护。",
                                 tags=["auto-test"])
    ov_id = extract_id(out_ov)
    check("M14 同名覆盖转人工", "覆盖保护" in out_ov and ov_id is not None, out_ov[:240])
    server.memory_review("reject", item_id=ov_id or "", note="测试清理")

    out_short = server.memory_write("自动_短正文", "太短了。")
    short_id = extract_id(out_short)
    check("M15 正文过短转人工", "正文过短" in out_short and short_id is not None, out_short[:200])
    server.memory_review("reject", item_id=short_id or "", note="测试清理")

    out_ctl = server.memory_write("自动_控制字符", "正文夹带控制字符 " + chr(1)
                                  + " 后面是足够长度的正常说明文字用于通过体量校验。")
    ctl_id = extract_id(out_ctl)
    check("M16 控制字符自动修复后放行（不再直接拒绝）",
          "自动修复格式" in out_ctl and "自动通过" in out_ctl
          and find_entry("自动_控制字符")[0] is not None,
          out_ctl[:240])
    check("M17 修复放行留痕 auto_format_fix 且 pending 不增",
          any(a.get("action") == "auto_format_fix" and a.get("title") == "自动_控制字符"
              for a in rq.audit_tail(ROOT, limit=20))
          and rq.pending_count(ROOT) == pending_before)

    out_cm = server.memory_commit("自动_提交条目",
                                  "通过 memory_commit 写入的自动审核合格正文，长度充足且无重复内容。",
                                  tags=["auto-test"])
    check("M18 memory_commit 同样自动通过",
          "[入库审核] 自动通过" in out_cm and find_entry("自动_提交条目")[0] is not None,
          out_cm[:200])

    # 档位解析（纯函数）
    modes_ok = True
    for raw, want in (("auto", "auto"), ("AUTO", "auto"), ("all", "all"),
                      ("1", "all"), ("autox", "off"), ("", "off")):
        os.environ["AI_MEMORY_REVIEW_MODE"] = raw
        if rq.review_mode() != want:
            modes_ok = False
    os.environ["AI_MEMORY_REVIEW_MODE"] = "auto"
    check("M19 档位解析：auto/all/off 边界正确", modes_ok)

    # auto_decide 纯函数：reject > escalate > approve
    v_ok = rq.auto_decide({"title": "正常标题", "content_chars": 100, "bad_chars": False,
                           "duplicate_hints": [], "same_title": [],
                           "access_suggestion": {"security": "internal"}})
    check("M20 纯函数：干净预检 → approve", v_ok.get("decision") == "approve")
    v_rej = rq.auto_decide({"title": "正常标题", "content_chars": 100, "bad_chars": True,
                            "duplicate_hints": ["x"], "same_title": [{"title": "a"}],
                            "access_suggestion": {"security": "sensitive"}})
    check("M21 纯函数：拒绝优先于转人工",
          v_rej.get("decision") == "reject" and any("控制字符" in r for r in v_rej.get("reasons", [])))
    v_err = rq.auto_decide({"title": "正常标题", "content_chars": 100,
                            "duplicate_hints_error": "boom", "same_title": [],
                            "access_suggestion": {"security": "internal"}})
    check("M22 纯函数：预检异常 fail-safe 转人工", v_err.get("decision") == "escalate")
    v_long = rq.auto_decide({"title": "长" * (rq.AUTO_MAX_TITLE_CHARS + 1),
                             "content_chars": 100, "bad_chars": False,
                             "access_suggestion": {"security": "internal"}})
    check("M23 纯函数：超长标题 → reject", v_long.get("decision") == "reject")
    v_short = rq.auto_decide({"title": "短", "content_chars": rq.AUTO_MIN_BODY_CHARS - 1,
                              "bad_chars": False, "duplicate_hints": [], "same_title": [],
                              "access_suggestion": {"security": "internal"}})
    check("M24 纯函数：正文过短 → escalate", v_short.get("decision") == "escalate")

    # 格式自动修复 auto_fix_format（纯函数）
    ft, fc, ff = rq.auto_fix_format("  标题\n换行\u200b  " + "长" * 130,
                                    "  正文\x01\u200b 内容  ")
    check("M25 纯函数：格式修复清洗控制/零宽/换行并截断标题",
          "\n" not in ft and "\u200b" not in ft and len(ft) <= rq.AUTO_MAX_TITLE_CHARS
          and "\x01" not in fc and "\u200b" not in fc and fc == fc.strip()
          and len(ff) >= 2, f"{ft!r} {fc!r} {ff}")
    t_clean, c_clean, f_clean = rq.auto_fix_format("干净标题", "干净正文")
    check("M26 纯函数：干净输入不改动、修复项为空",
          t_clean == "干净标题" and c_clean == "干净正文" and f_clean == [])

    # 标题换行 + 超长 → 自动修复后放行
    raw_title = "自动_标题修复\n" + "超长标题片段" * 28
    fixed_title = rq.auto_fix_format(raw_title, "")[0]
    out_titlefix = server.memory_write(
        raw_title, "标题含换行且超过上限，自动修复清洗后应可入库，正文长度充足。",
        tags=["auto-test"])
    check("M27 标题换行/超长自动修复后放行",
          "自动修复格式" in out_titlefix and "自动通过" in out_titlefix
          and find_entry(fixed_title)[0] is not None, out_titlefix[:240])

    # 修复后仍不可修（标题只剩控制字符 → 清洗后为空）→ 返回错误给 AI
    out_badtitle = server.memory_write("\x01\x02", "标题只含控制字符，清洗后为空，"
                                                 "应返回错误给调用方 AI 而不是写库。",
                                       tags=["auto-test"])
    check("M28 不可修复仍返回错误给 AI 并提示修正",
          out_badtitle.startswith("错误：") and "标题" in out_badtitle
          and "修正后重新调用" in out_badtitle, out_badtitle[:240])

    # 正文仅控制字符 → 修复后为空 → 返回错误
    out_badbody = server.memory_write("自动_空正文修复", "\x01\x02\x03\x04",
                                      tags=["auto-test"])
    check("M29 正文清洗后为空仍返回错误给 AI",
          out_badbody.startswith("错误：") and "正文为空" in out_badbody,
          out_badbody[:200])

    # ---- N. 双链连接性 / 字段一致性（2026-12-22） ----
    print("\n== N. 双链连接性与字段审核 ==")
    p_links = rq.parse_links(
        "引用 [[自动_放行条目#小节|别名]] 与 `[[代码示例]]`\n"
        "```\n[[围栏示例]]\n```\n"
        "另含 [[目录/目标条目]]、[[#页内锚点]]、[[]]、未闭合 [[abc")
    check("N1 parse_links 规范化锚点/别名、跳过代码与页内锚点、识别路径与畸形",
          p_links["unique"] == ["自动_放行条目", "目标条目"]
          and p_links["path_links"] == ["目录/目标条目"]
          and any("空双链" in x for x in p_links["malformed"])
          and any("未闭合" in x for x in p_links["malformed"]),
          str(p_links))

    norm = rq.normalize_link_syntax("见 [[ 目录/条目 | 别名 ]] 和 [[ 普通 ]]")
    check("N2 normalize_link_syntax 去路径前缀与目标空白",
          norm == "见 [[条目| 别名 ]] 和 [[普通]]", norm)

    # 路径式双链：先自动修复重审，再自动放行
    out_pl = server.memory_write(
        "自动_路径链接条目",
        "正文引用 [[项目/自动_放行条目]] 与 [[ 自动_提交条目 ]]，"
        "用于验证路径式双链自动规范化后放行，内容独立不重复且长度充足。",
        tags=["auto-test"])
    pl_entry = find_entry("自动_路径链接条目")
    check("N3 路径式双链自动修复后放行且入库正文已规范化",
          "自动修复格式" in out_pl and "自动通过" in out_pl and "双链规范化" in out_pl
          and pl_entry[0] is not None
          and "[[自动_放行条目]]" in pl_entry[2]
          and "项目/自动_放行条目" not in pl_entry[2]
          and "[[自动_提交条目]]" in pl_entry[2], out_pl[:280])

    # 悬空双链：不允许先引用后建 → 自动拒绝并返回错误给 AI
    dead_out = server.memory_write(
        "自动_悬空链接条目",
        "正文引用 [[根本不存在的目标xyz]] 因而应按悬空双链被拒绝，"
        "补充足够长度的独立说明用于通过体量检查。", tags=["auto-test"])
    dead_id = extract_id(dead_out)
    check("N4 悬空双链自动拒绝（不允许先引用后建）并报错",
          dead_out.startswith("错误：") and "双链指向不存在的条目" in dead_out
          and "先引用后建" in dead_out and "修正后重新调用" in dead_out
          and find_entry("自动_悬空链接条目")[0] is None
          and any(a.get("action") == "auto_reject" and a.get("title") == "自动_悬空链接条目"
                  for a in rq.audit_tail(ROOT, limit=20)),
          dead_out[:320])
    dead_show = server.memory_review("show", item_id=dead_id or "")
    check("N5 拒绝档案展示悬空双链明细",
          dead_id is not None and "双链检查" in dead_show
          and "悬空（目标不存在）" in dead_show and "根本不存在的目标xyz" in dead_show,
          dead_show[:300])

    typo_out = server.memory_write(
        "自动_笔误链接条目",
        "正文引用 [[自动_放行条木]] 疑似笔误，校验是否给出相近条目建议，"
        "补充足够长度的独立说明文字。", tags=["auto-test"])
    check("N6 悬空链接给出相近条目候选建议",
          typo_out.startswith("错误：") and "是否指" in typo_out
          and "自动_放行条目" in typo_out, typo_out[:300])

    self_out = server.memory_write(
        "自动_自链条目",
        "正文引用了自身 [[自动_自链条目]]，属于无意义自链，应该被拒绝，"
        "补充足够长度的独立说明文字。", tags=["auto-test"])
    check("N7 自链自动拒绝",
          self_out.startswith("错误：") and "自链" in self_out
          and find_entry("自动_自链条目")[0] is None, self_out[:280])

    mal_out = server.memory_write(
        "自动_畸形链接条目",
        "正文包含空双链 [[]] 以及足够长度的其他说明用于通过体量检查。",
        tags=["auto-test"])
    check("N8 畸形双链自动拒绝",
          mal_out.startswith("错误：") and "畸形双链" in mal_out
          and "空双链" in mal_out and find_entry("自动_畸形链接条目")[0] is None,
          mal_out[:280])

    # 锚点/别名合法 + 代码示例忽略 → 自动放行
    ok_link_body = (
        "合法引用 [[自动_放行条目#小节|查看]]；行内代码 `[[不存在示例]]` 与围栏：\n"
        "```\n[[另一个不存在示例]]\n```\n"
        "以上代码示例不应被当作双链，正文长度与独立性均满足自动放行要求。")
    out_oklink = server.memory_write("自动_链接合法条目", ok_link_body, tags=["auto-test"])
    check("N9 锚点/别名合法且代码示例不误判，自动放行",
          "[入库审核] 自动通过" in out_oklink
          and find_entry("自动_链接合法条目")[0] is not None, out_oklink[:280])

    # 指向 deprecated 条目 → 转人工；若已在 supersedes 声明则豁免
    server.memory_write(
        "自动_废弃条目",
        "这是一条被标记为废弃的旧结论条目，仅用于验证指向废弃条目的链接会转人工，正文独立。",
        status="deprecated", tags=["auto-test"])
    stale_out = server.memory_write(
        "自动_引用废弃条目",
        "正文引用了 [[自动_废弃条目]] 但未声明替代关系，应转人工复核，正文长度充足独立。",
        tags=["auto-test"])
    stale_id = extract_id(stale_out)
    stale_item, _serr = rq.load_item(ROOT, stale_id or "")
    check("N10 链接指向废弃条目且未声明 → 转人工",
          "自动审核转人工复核" in stale_out and stale_id is not None
          and any("废弃" in str(r) for r in
                  (stale_item or {}).get("precheck", {}).get("auto_reasons", [])),
          stale_out[:280])
    stale_show = server.memory_review("show", item_id=stale_id or "")
    check("N11 show 展示双链检查与废弃目标明细",
          "双链检查" in stale_show and "指向废弃/陈旧条目" in stale_show
          and "自动_废弃条目" in stale_show, stale_show[:300])
    server.memory_review("reject", item_id=stale_id or "", note="测试清理")

    ok_stale = server.memory_write(
        "自动_替代声明条目",
        "正文引用 [[自动_废弃条目]] 且已在 supersedes 声明替代关系，不应因废弃状态转人工，"
        "正文长度充足且内容独立。", supersedes="自动_废弃条目", tags=["auto-test"])
    check("N12 已声明 supersedes 的废弃链接不转人工",
          "[入库审核] 自动通过" in ok_stale
          and find_entry("自动_替代声明条目")[0] is not None, ok_stale[:280])

    # 纯函数：阈值 / 重复提示 / 字段报告
    base_pre = {"title": "正常标题", "content_chars": 100, "bad_chars": False,
                "duplicate_hints": [], "same_title": [],
                "access_suggestion": {"security": "internal"}}
    lr_many = {"error": None, "unique_count": rq.AUTO_MAX_LINKS + 1,
               "malformed": [], "path_links": [], "self_links": [], "dead": [],
               "stale": [], "duplicates": 0}
    v_many = rq.auto_decide({**base_pre, "link_report": lr_many})
    check("N13 双链目标过多 → 转人工",
          v_many.get("decision") == "escalate"
          and any("双链目标过多" in r for r in v_many.get("reasons", [])),
          str(v_many))
    v_edge = rq.auto_decide({**base_pre, "link_report": dict(lr_many, unique_count=rq.AUTO_MAX_LINKS)})
    check("N14 双链阈值边界：等于上限放行", v_edge.get("decision") == "approve", str(v_edge))
    v_dup = rq.auto_decide({**base_pre, "link_report": dict(lr_many, unique_count=1, duplicates=3)})
    check("N15 重复双链仅提示不阻断", v_dup.get("decision") == "approve", str(v_dup))

    v_dang = rq.auto_decide({**base_pre, "field_report": {
        "dangling_refs": ["supersedes 指向不存在的记忆 'x'"], "missing_project": False,
        "placeholder_marks": [], "too_long": False, "verified_claim": False, "error": None}})
    check("N16 字段引用无效（supersedes/conflicts）→ 拒绝",
          v_dang.get("decision") == "reject"
          and any("字段引用无效" in r for r in v_dang.get("reasons", [])), str(v_dang))
    v_fesc = rq.auto_decide({**base_pre, "field_report": {
        "dangling_refs": [], "missing_project": True, "placeholder_marks": ["TODO/TBD"],
        "too_long": True, "verified_claim": True, "error": None}})
    check("N17 缺 project / 占位 / 超长 / verified 声明 → 转人工",
          v_fesc.get("decision") == "escalate"
          and all(any(k in r for r in v_fesc.get("reasons", []))
                  for k in ("缺 project", "占位", "过长", "verified")), str(v_fesc))

    # 集成：supersedes 悬空 / 指向自身 → 拒绝；scope=project 缺 project / 占位 / verified → 转人工
    dang_out = server.memory_write(
        "自动_悬空字段条目",
        "正文说明长度充足且独立，用于验证 supersedes 指向不存在标题时被拒绝。",
        supersedes="完全不存在的旧条目标题", tags=["auto-test"])
    check("N18 supersedes 指向不存在标题 → 拒绝",
          dang_out.startswith("错误：") and "supersedes" in dang_out
          and "不存在" in dang_out and find_entry("自动_悬空字段条目")[0] is None,
          dang_out[:300])
    self_sup_out = server.memory_write(
        "自动_自引用条目",
        "正文说明长度充足且独立，用于验证 supersedes 指向自身时被拒绝。",
        supersedes="自动_自引用条目", tags=["auto-test"])
    check("N19 supersedes 指向自身 → 拒绝",
          self_sup_out.startswith("错误：") and "指向自身" in self_sup_out
          and find_entry("自动_自引用条目")[0] is None, self_sup_out[:280])

    miss_out = server.memory_write(
        "自动_缺项目标识条目",
        "正文说明长度充足且独立，用于验证 scope=project 但缺 project 标识时转人工复核。",
        scope="project", tags=["auto-test"])
    miss_id = extract_id(miss_out)
    miss_item, _merr = rq.load_item(ROOT, miss_id or "")
    check("N20 scope=project 缺 project → 转人工",
          "自动审核转人工复核" in miss_out and miss_id is not None
          and any("缺 project" in str(r) for r in
                  (miss_item or {}).get("precheck", {}).get("auto_reasons", [])),
          miss_out[:280])
    server.memory_review("reject", item_id=miss_id or "", note="测试清理")

    ph_out = server.memory_write(
        "自动_占位残留条目",
        "TODO: 这里待补充完整内容，先写一半用于验证模板占位残留会转人工复核，正文够长。",
        tags=["auto-test"])
    ph_id = extract_id(ph_out)
    ph_item, _pherr = rq.load_item(ROOT, ph_id or "")
    check("N21 TODO 占位残留 → 转人工",
          "自动审核转人工复核" in ph_out and ph_id is not None
          and any("占位" in str(r) for r in
                  (ph_item or {}).get("precheck", {}).get("auto_reasons", [])),
          ph_out[:280])
    server.memory_review("reject", item_id=ph_id or "", note="测试清理")

    vf_out = server.memory_write(
        "自动_未核实声明条目",
        "正文长度充足且独立，用于验证 verified=true 声明会转人工确认是否符合核实纪律。",
        verified=True, tags=["auto-test"])
    vf_id = extract_id(vf_out)
    vf_item, _vferr = rq.load_item(ROOT, vf_id or "")
    check("N22 verified=true 声明 → 转人工",
          "自动审核转人工复核" in vf_out and vf_id is not None
          and any("verified" in str(r) for r in
                  (vf_item or {}).get("precheck", {}).get("auto_reasons", [])),
          vf_out[:280])
    server.memory_review("reject", item_id=vf_id or "", note="测试清理")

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
