# -*- coding: utf-8 -*-
"""库后整理引擎（tidy_engine，2026-12-22 模块化拆分）。

为什么单独成模块
----------------
``memory_tidy`` 的**规则**与**执行器**以前内联在 ``server.py``，而自动整理
后续必然扩展（例如自动归档空壳、修 frontmatter、合并重复、批量归类等）。
把确定性逻辑收进本叶子模块后：

* 新增一条**检查规则**：在本模块写一个 ``rule(ctx) -> list[str]`` 函数并
  ``@register_rule(key=..., title=...)``，报告自动多出一节，**无需改 server**；
* 新增一个**整理动作**：写 ``fixer(ctx, report, api) -> list[str]`` 并
  ``@register_fixer(fid=..., title=..., safe=...)``。``safe=True`` 的动作会被
  ``memory_tidy(apply=True)`` 自动执行；破坏性/需确认的动作保持 ``safe=False``，
  留待后续显式开启，不会因注册就悄悄改数据；
* ``server.py`` 只负责**采集快照**（``_tidy_collect``）与**提供写能力**
  （``api`` 回调：刷新 MOC / 重建 SQLite 索引 / 后续新增的受控写操作），
  并负责加锁与审计。本模块无任何本地 import、不读盘、不写盘、不 import
  server（属叶子模块，登记在 ``tests/test_import_layers.py`` 的 LEAF_MODULES）。

上下文快照约定（``ctx``）
-------------------------
``server._tidy_collect()`` 产出的纯数据字典::

    {
      "entries": [
        {"title": str, "tags": list[str], "scope": str, "meta": dict,
         "body": str, "rel": str, "top": str,
         "dir_suggestion": str, "links": list[str]}
      ],
      "all_titles": set[str],          # 全库（含 .archive）标题与文件名 stem
      "index": {"stale": int, "unindexed": int, "error": str | None},
    }

扩展者应只依赖上述字段；不要在规则里触碰文件系统或全局 server 状态。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

PLACEHOLDER_LINKS = {
    "X", "XX", "XXX", "笔记名", "示例", "example", "placeholder", "Placeholder",
}


# ---------------------------------------------------------------------------
# 检查规则注册表（顺序即报告小节顺序）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Rule:
    key: str
    title: str
    run: Callable[[dict[str, Any]], list[str]]


RULES: list[Rule] = []


def register_rule(*, key: str, title: str,
                  run: Callable[[dict[str, Any]], list[str]] | None = None):
    """注册检查规则（可作装饰器或直接传 ``run``）。

    ``key`` 必须唯一；重复注册抛 ``ValueError``（防止两个规则悄悄互相覆盖）。
    返回的规则如需在测试里临时注册，可自行保存并 ``RULES.remove(...)``。
    """
    def _add(fn: Callable[[dict[str, Any]], list[str]]) -> Callable[[dict[str, Any]], list[str]]:
        if any(r.key == key for r in RULES):
            raise ValueError(f"重复的 tidy 规则 key：{key}")
        RULES.append(Rule(key=key, title=title, run=fn))
        return fn

    return _add(run) if run is not None else _add


def _entries(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    items = ctx.get("entries")
    return items if isinstance(items, list) else []


def _titles(ctx: dict[str, Any]) -> set[str]:
    raw = ctx.get("all_titles")
    return raw if isinstance(raw, set) else set(raw or [])


# ---------------------------------------------------------------------------
# 内置检查规则（与拆分前 server._tidy_scan 行为逐条一致）
# ---------------------------------------------------------------------------
@register_rule(key="unclassified", title="归类建议")
def rule_unclassified(ctx: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for it in _entries(ctx):
        suggest = str(it.get("dir_suggestion") or "")
        if suggest and str(it.get("top") or "") != suggest:
            out.append(f"{it.get('title', '')} -> {suggest}/")
    return out


@register_rule(key="empty_shells", title="空壳条目")
def rule_empty_shells(ctx: dict[str, Any]) -> list[str]:
    return [str(it.get("title", "")) for it in _entries(ctx)
            if not str(it.get("body") or "").strip()]


@register_rule(key="dead_links", title="死链")
def rule_dead_links(ctx: dict[str, Any]) -> list[str]:
    all_titles = _titles(ctx)
    out: list[str] = []
    for it in _entries(ctx):
        title = str(it.get("title", ""))
        for link in it.get("links") or []:
            link = str(link)
            if link in PLACEHOLDER_LINKS:
                continue
            if link != title and link not in all_titles:
                out.append(f"{title} -> [[{link}]]")
    return out


@register_rule(key="p1_issues", title="生命周期/字段问题")
def rule_lifecycle(ctx: dict[str, Any]) -> list[str]:
    all_titles = _titles(ctx)
    out: list[str] = []
    for it in _entries(ctx):
        title = str(it.get("title", ""))
        meta = it.get("meta") if isinstance(it.get("meta"), dict) else {}
        sup = str(meta.get("supersedes") or "").strip()
        if sup:
            if sup == title:
                out.append(f"{title}：supersedes 指向自身")
            elif sup not in all_titles:
                out.append(f"{title}：supersedes 指向不存在的 '{sup}'")
        if it.get("scope") == "project" and not str(meta.get("project") or "").strip():
            out.append(f"{title}：scope=project 但缺 project")
    return out


@register_rule(key="missing_meta", title="元数据缺失")
def rule_missing_meta(ctx: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for it in _entries(ctx):
        tags = it.get("tags") if isinstance(it.get("tags"), list) else []
        meta = it.get("meta") if isinstance(it.get("meta"), dict) else {}
        missing: list[str] = []
        if not str(meta.get("source") or "").strip():
            missing.append("source")
        if not tags:
            missing.append("tags")
        if missing:
            out.append(f"{it.get('title', '')}：缺 {'/'.join(missing)}")
    return out


# ---------------------------------------------------------------------------
# 扫描汇总
# ---------------------------------------------------------------------------
def scan(ctx: dict[str, Any]) -> dict[str, Any]:
    """对快照跑全部已注册规则，返回报告字典（不读盘、不写盘）。"""
    idx = ctx.get("index") if isinstance(ctx.get("index"), dict) else {}
    report: dict[str, Any] = {
        "entries": len(_entries(ctx)),
        "unclassified": [],
        "empty_shells": [],
        "dead_links": [],
        "p1_issues": [],
        "missing_meta": [],
        "stale_index": int(idx.get("stale") or 0),
        "unindexed": int(idx.get("unindexed") or 0),
    }
    if idx.get("error"):
        report["index_error"] = str(idx["error"])
    for rule in RULES:
        try:
            report[rule.key] = list(rule.run(ctx))
        except Exception as exc:  # 单条扩展规则异常不得拖垮整份报告（fail-soft）
            report[rule.key] = [f"（规则 {rule.key} 执行异常：{exc}）"]
    return report


# ---------------------------------------------------------------------------
# 整理执行器注册表（apply=True 时的安全动作）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Fixer:
    fid: str
    title: str
    run: Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], list[str]]
    safe: bool = True


FIXERS: list[Fixer] = []


def register_fixer(*, fid: str, title: str, safe: bool = True,
                   run: Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], list[str]] | None = None):
    """注册整理动作。``safe=True`` 才会被 ``memory_tidy(apply=True)`` 自动执行。

    ``run(ctx, report, api) -> list[str]``：
      * ``api`` 由 server 注入，当前提供 ``refresh_index()`` / ``rebuild_index()``；
        后续扩展的受控写操作也通过 ``api`` 暴露（规则/执行器不得自己开关文件）；
      * 返回给用户看的处理结果行（如 ``MOC 索引已刷新``）；
      * 抛异常时由 ``apply_fixers`` 捕获并记为该动作失败行，不影响后续动作。
    """
    def _add(fn):
        if any(f.fid == fid for f in FIXERS):
            raise ValueError(f"重复的 tidy 整理动作 id：{fid}")
        FIXERS.append(Fixer(fid=fid, title=title, run=fn, safe=safe))
        return fn

    return _add(run) if run is not None else _add


@register_fixer(fid="refresh_moc", title="刷新 MOC 索引")
def fix_refresh_moc(ctx: dict[str, Any], report: dict[str, Any],
                    api: dict[str, Any]) -> list[str]:
    fn = api.get("refresh_index")
    if not callable(fn):
        return ["MOC 索引刷新失败：缺少 refresh_index 能力"]
    try:
        fn()
        return ["MOC 索引已刷新"]
    except Exception as exc:
        return [f"MOC 索引刷新失败：{exc}"]


@register_fixer(fid="rebuild_sqlite_index", title="重建 SQLite 索引")
def fix_rebuild_index(ctx: dict[str, Any], report: dict[str, Any],
                      api: dict[str, Any]) -> list[str]:
    if not (report.get("stale_index") or report.get("unindexed")):
        return ["SQLite 索引无需重建"]
    fn = api.get("rebuild_index")
    if not callable(fn):
        return ["SQLite 索引重建失败：缺少 rebuild_index 能力"]
    try:
        fn()
        return ["SQLite 索引已全量重建"]
    except Exception as exc:
        return [f"SQLite 索引重建失败：{exc}"]


def apply_fixers(ctx: dict[str, Any], report: dict[str, Any], api: dict[str, Any],
                 *, include_unsafe: bool = False,
                 only: set[str] | None = None) -> list[str]:
    """顺序执行整表动作并汇总处理结果行。

    默认只跑 ``safe=True``（未来登记但未确认的扩展动作不会被自动触发）；
    预演/后续显式启用时可传 ``only={fid,...}`` 或 ``include_unsafe=True``。
    """
    notes: list[str] = []
    for fx in FIXERS:
        if only is not None:
            if fx.fid not in only:
                continue
        elif not fx.safe and not include_unsafe:
            continue
        try:
            out = fx.run(ctx, report, api) or []
            notes.extend(str(x) for x in out)
        except Exception as exc:
            notes.append(f"{fx.title}失败：{exc}")
    return notes


# ---------------------------------------------------------------------------
# 报告渲染（输出格式与拆分前逐字一致）
# ---------------------------------------------------------------------------
def render_report(report: dict[str, Any], pending: int, *,
                  apply: bool = False, limit: int = 20,
                  notes: list[str] | None = None) -> str:
    """把扫描结果渲染为 memory_tidy 的 Markdown 文本。"""
    limit = max(int(limit or 1), 1)
    lines = [f"# 库后整理报告（{'执行' if apply else '预览'}）", ""]
    lines.append(f"- 扫描条目：{report.get('entries', 0)} 条")
    pend = int(pending or 0)
    pend_note = "（用 memory_review(action=\"list\") 处理）" if pend else ""
    lines.append(f"- 待审队列：{pend} 条{pend_note}")
    lines.append(f"- 索引漂移：stale {report.get('stale_index', 0)}"
                 f" / unindexed {report.get('unindexed', 0)}")
    if report.get("index_error"):
        lines.append(f"- 索引检查异常：{report['index_error']}")

    for rule in RULES:
        items = report.get(rule.key) or []
        lines.append("")
        lines.append(f"## {rule.title}（{len(items)}）")
        if items:
            for it in items[:limit]:
                lines.append(f"- {it}")
            if len(items) > limit:
                lines.append(f"- ... 共 {len(items)} 条，显示前 {limit} 条")
        else:
            lines.append("- 无")

    lines.append("")
    lines.append("## 处理结果")
    if apply:
        lines.extend(f"- {n}" for n in (notes or []))
        lines.append("- 归类/死链/空壳/元数据问题只报告不自动改写；需逐条确认后改正文或送审。")
    else:
        lines.append("- 预览模式未做任何修改；传 apply=True 可执行安全整理（刷新/重建索引）。")
    return "\n".join(lines)
