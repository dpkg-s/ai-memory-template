#!/usr/bin/env python3
"""26 个 MCP 工具全量冒烟测试。

用途:
    确认 server.py 的**全部** MCP 工具都能被正常调用且不抛异常。与
    test_roundtrip.py 分工互补:
      - test_roundtrip.py 验证「语义正确性」(frontmatter 写读无损、反斜杠
        不雪崩、read 不污染 updated、SQLite 索引自愈等)
      - 本脚本验证「覆盖面」(29 个工具一个不漏、全部可调用)
    两者结合才能支撑 server.py 的安全重构（P3 模块化即以此护航）。

    脚本把 AI_MEMORY_DIR 指向临时目录, 绝不触碰真实记忆库。

    ⚠️ memory_restart **不在此调用**：它会真的 execv 掉当前进程。行为测试见
    tests/test_restart.py（用替身记录 execv，绝不真换进程）。

运行:
    python tests/test_tools_smoke.py        # 退出码 0=全绿, 1=有失败
依赖:
    需在装有 mcp 的 venv 里跑(server.py import mcp)。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

# ---- 先把 MEMORY_DIR 指到临时目录, 再 import server -------------------
_TMP = tempfile.mkdtemp(prefix="ai-memory-smoke-")
os.environ["AI_MEMORY_DIR"] = _TMP
_SERVER_DIR = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(_SERVER_DIR))

import server  # noqa: E402

_passed: list[str] = []
_failed: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        _passed.append(name)
        print(f"  PASS  {name}")
    else:
        _failed.append(name)
        print(f"  FAIL  {name}   {detail}")


def call(name: str, fn, *args, expect: str = "", **kwargs) -> str:
    """调用一个工具, 断言不抛异常且返回值为字符串。"""
    try:
        out = fn(*args, **kwargs)
    except Exception as e:  # noqa: BLE001 - 冒烟测试需要捕获一切异常
        check(name, False, f"抛出异常 {type(e).__name__}: {e}")
        return ""
    if not isinstance(out, str):
        check(name, False, f"返回值非字符串: {type(out).__name__}")
        return ""
    if expect and expect not in out:
        check(name, False, f"返回未含期望文本 {expect!r}: {out[:120]}")
        return out
    check(name, True)
    return out


def section(name: str) -> None:
    print(f"\n== {name} ==")


# =====================================================================
section("准备测试数据")
call("write 主笔记", server.memory_write, "冒烟_主笔记", "正文含 [[冒烟_关联笔记]] 链接, 讲 python 与 mcp。",
     tags=["smoke", "mcp"], summary="冒烟测试主笔记")
call("write 关联笔记", server.memory_write, "冒烟_关联笔记", "被主笔记引用的笔记, 讲 sqlite。", tags=["smoke"])
call("write 冷笔记", server.memory_write, "冒烟_冷笔记", "用于测试归档与批量分层。", tags=["smoke"], tier="cold")

# =====================================================================
section("读取类工具")
call("memory_read", server.memory_read, "冒烟_主笔记", expect="正文含")
call("memory_list", server.memory_list, expect="冒烟_")
call("memory_search", server.memory_search, "python", expect="冒烟_")
call("memory_recent", server.memory_recent, 7, expect="冒烟_")
call("memory_smart_search", server.memory_smart_search, "sqlite", expect="冒烟_")

# =====================================================================
section("统计与审计类工具")
call("memory_stats", server.memory_stats, expect="")
call("memory_audit", server.memory_audit, expect="")
call("memory_index_draft", server.memory_index_draft, expect="")
call("memory_heat_suggest", server.memory_heat_suggest, expect="")
call("memory_orphans", server.memory_orphans, expect="")

# =====================================================================
section("关系图与链接工具")
call("memory_graph", server.memory_graph, "冒烟_主笔记", expect="冒烟_")
call("memory_context", server.memory_context, "冒烟_主笔记", expect="冒烟_关联笔记")
call("memory_context(depth=0)", server.memory_context, "冒烟_主笔记", depth=0, expect="上下文")
call("memory_rebuild_links", server.memory_rebuild_links, expect="")

# =====================================================================
section("元数据修改类工具")
call("memory_update_metadata", server.memory_update_metadata, "冒烟_关联笔记", tier="cold", expect="")
call("memory_batch_tag", server.memory_batch_tag, "smoke", "smoke2", expect="")
call("memory_batch_tier", server.memory_batch_tier, "warm", expect="")

# =====================================================================
section("入库审核与库后整理")
call("memory_review(list)", server.memory_review, expect="待审核条目")
call("memory_review(audit)", server.memory_review, action="audit", expect="")
call("memory_tidy(preview)", server.memory_tidy, expect="库后整理报告")
call("memory_tidy(apply)", server.memory_tidy, apply=True, expect="处理结果")

# =====================================================================
section("归档类工具")
call("memory_archive", server.memory_archive, "冒烟_冷笔记", expect="")
call("memory_restore", server.memory_restore, "冒烟_冷笔记", expect="")
call("memory_archive_old", server.memory_archive_old, 90, expect="")

# =====================================================================
section("删除类工具")
call("memory_delete(trash)", server.memory_delete, "冒烟_关联笔记", expect="")
call("memory_delete(purge)", server.memory_delete, "冒烟_主笔记", trash=False, purge=True, expect="")

# =====================================================================
# 配置面（2026-10-16）：阈值读写是 Web 控制台与 MCP 之间的**唯一**通道，
# 冒烟必须真走一遍 get / set / 拒绝路径 —— 否则「工具注册了但一点就炸」不会被发现。
section("配置面工具")
call("memory_config(get)", server._memory_config_tool, expect="运行时阈值")
call("memory_config(get json)", server._memory_config_tool, output_format="json",
     expect='"keys"')
call("memory_config(set 缺键被拒)", server._memory_config_tool, action="set", values={},
     expect="缺少配置键")
call("memory_config(set 非法键值)", server._memory_config_tool, action="set",
     values={"lock_timeout": "abc"}, expect="错误")
call("memory_config(action 非法)", server._memory_config_tool, action="nope", expect="错误")

_cfg_values = dict(server.memory_config.DEFAULTS)
call("memory_config(set 全量)", server._memory_config_tool, action="set",
     values=_cfg_values, expect="已写入")
check("memory_config(set) 真的落盘并生效",
      (Path(_TMP) / "memory.toml").is_file()
      and server.memory_config.get("lock_timeout") == _cfg_values["lock_timeout"])
_cfg_values["lock_timeout"] = _cfg_values["lock_timeout"] + 1.0
call("memory_config(set 改值)", server._memory_config_tool, action="set",
     values=_cfg_values, expect="备份")
check("memory_config(set) 二次写入留下备份（且不触碰 *.md）",
      bool(list(Path(_TMP).glob("memory.toml.bak.*")))
      and not list(Path(_TMP).glob("memory.toml.bak.*.md")))

# =====================================================================
section("MCP 工具注册完整性")
import asyncio  # noqa: E402

EXPECTED_TOOLS = {
    "memory_write", "memory_read", "memory_rebuild_links", "memory_search",
    "memory_list", "memory_delete", "memory_update_metadata", "memory_audit",
    "memory_doctor", "memory_index_draft", "memory_archive", "memory_restore",
    "memory_heat_suggest", "memory_restart", "memory_schema_diff",
    "memory_graph", "memory_context", "memory_orphans", "memory_batch_tag",
    "memory_batch_tier",
    "memory_archive_old", "memory_smart_search", "memory_recent", "memory_stats",
    # 2026-10-16：阈值配置面（memory.toml）纳入 MCP —— Web 控制台由此不再 import
    # memory_config，两仓之间只剩「连接」。注册名 memory_config，Python 函数名
    # 为 _memory_config_tool（避免遮蔽同名模块，见 server.py 该处注释）。
    "memory_config",
    # 2026-10-25：统一写入口（core 侧后加）—— 带当日时间线条目与项目状态行同步，
    # 语义上属内容读写；此前本表未同步，导致「工具总数 = 25」恒红。
    "memory_commit",
    # 2026-11-08：访问档位审计（只收紧、默认只预览）。它是写工具（apply=True 落盘），
    # 故不在 EXPECTED_READONLY 里。
    "memory_access_suggest",
    # 2026-12-22：严格入库审核队列 + 库后整理（全量审核模式由环境变量开启）。
    "memory_review", "memory_tidy",
}
# A1 (2026-09-17) 行为标注：MCP 规范里 destructiveHint / openWorldHint 默认都是
# True，漏标会让客户端把普通 upsert 也当成需二次确认的破坏性操作，并误以为工具
# 会触达外部世界。此处把「只读集」「破坏性集」「非幂等集」三组钉死，防后续新增
# 工具漏标。
EXPECTED_READONLY = {
    "memory_read", "memory_search", "memory_smart_search", "memory_list",
    "memory_recent", "memory_stats", "memory_graph", "memory_context",
    "memory_orphans",
    "memory_audit", "memory_doctor", "memory_index_draft", "memory_rebuild_links",
    "memory_schema_diff",
}
EXPECTED_DESTRUCTIVE = {
    "memory_archive", "memory_archive_old", "memory_delete", "memory_batch_tag",
}
# 非幂等（重复调用语义不同或有额外副作用）：
#   memory_restore —— 从 .archive 移回后再次调用，目标位置可能已被新条目占用；
#   memory_restart —— 每调用一次就真的再换一次进程，重复调用有真实副作用。
#   memory_commit — 重复提交会替换当日时间线条目而非追加，语义非幂等。
EXPECTED_NONIDEM = {"memory_restore", "memory_restart", "memory_commit", "memory_review"}
try:
    tools = asyncio.run(server.mcp.list_tools())
    registered = {t.name for t in tools}
    check("工具总数 = 29", len(registered) == 29, f"实际 {len(registered)}: {sorted(registered)}")
    check("工具集合与预期一致", registered == EXPECTED_TOOLS,
          f"缺失={sorted(EXPECTED_TOOLS - registered)} 多余={sorted(registered - EXPECTED_TOOLS)}")

    ann = {t.name: t.annotations for t in tools}
    check("全部工具均有 annotations", all(a is not None for a in ann.values()),
          f"缺失={sorted(n for n, a in ann.items() if a is None)}")
    check("openWorldHint 全为 False（纯本地 Vault）",
          all(a.openWorldHint is False for a in ann.values() if a is not None))
    check("readOnlyHint 集合与预期一致",
          {n for n, a in ann.items() if a and a.readOnlyHint} == EXPECTED_READONLY,
          f"实际={sorted(n for n, a in ann.items() if a and a.readOnlyHint)}")
    check("destructiveHint 集合与预期一致",
          {n for n, a in ann.items() if a and a.destructiveHint} == EXPECTED_DESTRUCTIVE,
          f"实际={sorted(n for n, a in ann.items() if a and a.destructiveHint)}")
    check("idempotentHint=False 集合与预期一致",
          {n for n, a in ann.items() if a and a.idempotentHint is False} == EXPECTED_NONIDEM,
          f"实际={sorted(n for n, a in ann.items() if a and a.idempotentHint is False)}")
except Exception as e:  # noqa: BLE001
    check("列出注册工具", False, f"{type(e).__name__}: {e}")

# =====================================================================
# cleanup
shutil.rmtree(_TMP, ignore_errors=True)

print(f"\n==== 结果: {len(_passed)} passed / {len(_failed)} failed ====")
if _failed:
    print("失败项:")
    for f in _failed:
        print(f"  - {f}")
    sys.exit(1)
sys.exit(0)
