#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""库后整理引擎 tidy_engine 的纯函数 / 扩展点回归测试（2026-12-22）。

覆盖：
  A. 内置规则在合成快照上的判定（归类/空壳/死链/生命周期/元数据/索引漂移）
  B. 报告渲染（预览 / 执行、分节顺序、内容截断提示）
  C. 内置整理动作（刷新 MOC / 重建 SQLite）与失败隔离
  D. 扩展点：注册新规则自动进报告；注册新动作 safe=False 不自动跑、
     only= / include_unsafe= 显式启用；重复 key/id 拒绝；规则异常 fail-soft

不读写真实 vault（全部为内存快照 + 假 api）。退出码 0 = 全绿。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "src"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tidy_engine as te

_passed: list[str] = []
_failed: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        _passed.append(name)
        print(f"  PASS  {name}")
    else:
        _failed.append(name)
        print(f"  FAIL  {name}   {detail}")


def make_ctx() -> dict:
    entries = [
        {
            "title": "未分类笔记",
            "tags": ["a"],
            "scope": "project",
            "meta": {"scope": "project", "supersedes": "不存在的旧条目"},
            "body": "正文含链接 [[死链目标]] 与 [[X]] 和 [[有效标题]]。",
            "rel": "未分类笔记.md", "top": "",
            "dir_suggestion": "项目",
            "links": ["死链目标", "X", "有效标题"],
        },
        {
            "title": "空壳笔记",
            "tags": [],
            "scope": "global",
            "meta": {"scope": "global", "source": "manual"},
            "body": "   \n",
            "rel": "空壳笔记.md", "top": "",
            "dir_suggestion": "",
            "links": [],
        },
        {
            "title": "有效标题",
            "tags": ["ok"],
            "scope": "global",
            "meta": {"scope": "global", "source": "manual", "supersedes": "有效标题"},
            "body": "正常正文",
            "rel": "项目/有效标题.md", "top": "项目",
            "dir_suggestion": "项目",
            "links": [],
        },
    ]
    return {
        "entries": entries,
        "all_titles": {"未分类笔记", "空壳笔记", "有效标题", "有效标题"},
        "index": {"stale": 2, "unindexed": 1, "error": None},
    }


def main() -> int:
    print("== A. 内置规则 ==")
    ctx = make_ctx()
    rep = te.scan(ctx)
    check("A1 entries 计数", rep["entries"] == 3, str(rep))
    check("A2 归类建议只报可改进项",
          rep["unclassified"] == ["未分类笔记 -> 项目/"],
          str(rep["unclassified"]))
    check("A3 空壳条目识别", rep["empty_shells"] == ["空壳笔记"], str(rep["empty_shells"]))
    check("A4 死链识别（跳过占位符/有效标题）",
          rep["dead_links"] == ["未分类笔记 -> [[死链目标]]"], str(rep["dead_links"]))
    check("A5 生命周期问题（supersedes 缺失/自身、project 缺 project）",
          len(rep["p1_issues"]) == 3
          and any("不存在的旧条目" in x for x in rep["p1_issues"])
          and any("指向自身" in x for x in rep["p1_issues"])
          and any("scope=project 但缺 project" in x for x in rep["p1_issues"]),
          str(rep["p1_issues"]))
    check("A6 元数据缺失（source/tags）",
          rep["missing_meta"] == ["未分类笔记：缺 source", "空壳笔记：缺 tags"],
          str(rep["missing_meta"]))
    check("A7 索引漂移数字透传", rep["stale_index"] == 2 and rep["unindexed"] == 1)
    check("A8 索引异常透传", "index_error" not in rep)
    ctx_err = make_ctx()
    ctx_err["index"] = {"stale": 0, "unindexed": 0, "error": "boom"}
    check("A9 index.error 进入报告",
          te.scan(ctx_err).get("index_error") == "boom")

    print("\n== B. 报告渲染 ==")
    prev = te.render_report(rep, pending=3, apply=False, limit=2)
    check("B1 预览标题与统计",
          prev.startswith("# 库后整理报告（预览）")
          and "- 扫描条目：3 条" in prev
          and "- 待审队列：3 条（用 memory_review(action=\"list\") 处理）" in prev
          and "- 索引漂移：stale 2 / unindexed 1" in prev, prev[:200])
    check("B2 分节顺序",
          [prev.index(x) for x in ("## 归类建议（1）", "## 空壳条目（1）", "## 死链（1）",
                                   "## 生命周期/字段问题（3）", "## 元数据缺失（2）")]
          == sorted(prev.index(x) for x in ("## 归类建议（1）", "## 空壳条目（1）", "## 死链（1）",
                                            "## 生命周期/字段问题（3）", "## 元数据缺失（2）")),
          prev)
    check("B3 预览不改写提示", "预览模式未做任何修改" in prev and "处理结果" in prev)
    check("B4 limit 截断提示（3 条显示前 2 条）",
          "共 3 条，显示前 2 条" in prev, prev)
    applied = te.render_report(rep, pending=0, apply=True, limit=20,
                               notes=["MOC 索引已刷新", "SQLite 索引已全量重建"])
    check("B5 执行报告含处理结果与边界声明",
          applied.startswith("# 库后整理报告（执行）")
          and "- MOC 索引已刷新" in applied
          and "- SQLite 索引已全量重建" in applied
          and "只报告不自动改写" in applied
          and "- 待审队列：0 条\n" in applied, applied[-260:])

    print("\n== C. 内置整理动作 ==")
    calls = {"refresh": 0, "rebuild": 0}
    api = {"refresh_index": lambda: calls.__setitem__("refresh", calls["refresh"] + 1),
           "rebuild_index": lambda: calls.__setitem__("rebuild", calls["rebuild"] + 1)}
    notes = te.apply_fixers(ctx, rep, api)
    check("C1 有漂移：刷新 + 重建各一次",
          notes == ["MOC 索引已刷新", "SQLite 索引已全量重建"]
          and calls == {"refresh": 1, "rebuild": 1}, f"{notes} {calls}")
    calls2 = {"refresh": 0, "rebuild": 0}
    api2 = {"refresh_index": lambda: calls2.__setitem__("refresh", calls2["refresh"] + 1),
            "rebuild_index": lambda: calls2.__setitem__("rebuild", calls2["rebuild"] + 1)}
    rep_clean = dict(rep, stale_index=0, unindexed=0)
    notes2 = te.apply_fixers(ctx, rep_clean, api2)
    check("C2 无漂移：不重建，提示无需重建",
          "SQLite 索引无需重建" in notes2 and calls2["rebuild"] == 0, str(notes2))

    def boom() -> None:
        raise RuntimeError("disk full")

    api_fail = {"refresh_index": boom, "rebuild_index": lambda: None}
    notes_fail = te.apply_fixers(ctx, rep, api_fail)
    check("C3 单个动作失败被捕获且后续动作仍执行",
          any("MOC 索引刷新失败：disk full" in n for n in notes_fail)
          and "SQLite 索引已全量重建" in notes_fail, str(notes_fail))

    print("\n== D. 扩展点 ==")
    before_rules = len(te.RULES)
    dupe_rule_ok = False
    try:
        @te.register_rule(key="unclassified", title="重复 key")
        def _dup_rule(_ctx):
            return []
    except ValueError:
        dupe_rule_ok = True
    check("D1 规则 key 重复被拒绝", dupe_rule_ok and len(te.RULES) == before_rules)

    @te.register_rule(key="ext_custom", title="扩展检查")
    def _ext_rule(c):
        return [f"发现 {len(c.get('entries', []))} 条待复核"]
    try:
        rep_ext = te.scan(ctx)
        out_ext = te.render_report(rep_ext, 0, apply=False)
        check("D2 新规则自动进入报告字典与渲染节",
              rep_ext.get("ext_custom") == ["发现 3 条待复核"]
              and "## 扩展检查（1）" in out_ext, str(rep_ext.get("ext_custom")))
    finally:
        te.RULES[:] = [r for r in te.RULES if r.key != "ext_custom"]

    @te.register_rule(key="ext_boom", title="会炸的规则")
    def _boom_rule(_c):
        raise RuntimeError("rule err")
    try:
        rep_boom = te.scan(ctx)
        check("D3 扩展规则异常 fail-soft 不拖垮报告",
              any("rule err" in x for x in rep_boom.get("ext_boom", []))
              and rep_boom["entries"] == 3, str(rep_boom.get("ext_boom")))
    finally:
        te.RULES[:] = [r for r in te.RULES if r.key != "ext_boom"]

    before_fixers = len(te.FIXERS)
    dupe_fixer_ok = False
    try:
        @te.register_fixer(fid="refresh_moc", title="重复 id")
        def _dup_fixer(_c, _r, _a):
            return []
    except ValueError:
        dupe_fixer_ok = True
    check("D4 动作 id 重复被拒绝", dupe_fixer_ok and len(te.FIXERS) == before_fixers)

    unsafe_calls: list[str] = []

    @te.register_fixer(fid="ext_unsafe", title="需确认动作", safe=False)
    def _unsafe(c, r, a):
        unsafe_calls.append("ran")
        return ["执行了需确认动作"]

    try:
        n_default = te.apply_fixers(ctx, rep, {"refresh_index": lambda: None,
                                               "rebuild_index": lambda: None})
        check("D5 safe=False 新动作默认不执行",
              unsafe_calls == [] and "执行了需确认动作" not in n_default, str(unsafe_calls))
        n_only = te.apply_fixers(ctx, rep, {"refresh_index": lambda: None,
                                            "rebuild_index": lambda: None},
                                 only={"ext_unsafe"})
        check("D6 only={fid} 可显式启用扩展动作",
              unsafe_calls == ["ran"] and n_only == ["执行了需确认动作"], f"{unsafe_calls} {n_only}")
    finally:
        te.FIXERS[:] = [f for f in te.FIXERS if f.fid != "ext_unsafe"]

    safe_calls: list[str] = []

    @te.register_fixer(fid="ext_safe", title="安全扩展动作")
    def _safe(c, r, a):
        safe_calls.append("ran")
        return ["安全扩展动作已执行"]

    try:
        n_safe = te.apply_fixers(ctx, rep, {"refresh_index": lambda: None,
                                            "rebuild_index": lambda: None})
        check("D7 safe=True 新动作自动执行并汇入处理结果",
              safe_calls == ["ran"] and "安全扩展动作已执行" in n_safe, str(n_safe))
    finally:
        te.FIXERS[:] = [f for f in te.FIXERS if f.fid != "ext_safe"]

    print("\n==== 结果: %d passed / %d failed ====" % (len(_passed), len(_failed)))
    if _failed:
        print("失败项:")
        for name in _failed:
            print(f"  - {name}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
