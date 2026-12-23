#!/usr/bin/env python3
"""目录策略（阶段三）测试 —— memory_write 新建条目自动归类。

背景：阶段二（2026-09-20）放行了标题里的 `/`，写入端**能**写进子目录了；但
「能」不等于「会」—— 只要写入方忘了写目录前缀，新笔记就静静躺在 vault 根，
扁平格局照旧长回来。阶段三把既有的语义分桶 `_entry_bucket()`（原本只服务索引
草稿）接到写入路径上：新建条目按标题与 tags 自动推断规范目录。

本测试守十一类风险：

    A. 自动归类落点 —— 各语义桶落到对应规范目录、目录不存在时自动创建
    B. **裸标题** —— frontmatter 的 title 绝不能带目录前缀（目录只体现在路径上）
    C. **更新不搬运** —— 已存在的根目录条目切到 auto 后仍就地更新，不被搬走
    D. 策略 warn / strict / off 的差异化行为
    E. 非法策略值回落默认档，大小写不敏感
    F. 桶 -> 目录映射表完备（新增桶而漏配会静默落根，是最隐蔽的回归）
    G. 与阶段二政策共存（保留目录 / 层级上限仍生效）
    H. 核心页豁免 —— CORE_PAGES 始终留根
    I. title 与落点分离 —— 显式 `目录/条目` 只把叶子名写进 frontmatter
    J. 同茎异主不串档 —— 不同目录下的同名叶子条目各写各的
    K. **前缀命中既有目录**（2026-10-09）—— `故障_XX` → `故障/`；前缀优先于
       tags 推断、核心页下划线变体豁免、无同名目录时回落语义桶、保留目录与
       点目录不作为归类目标、传 `dirs=None` 时行为与改动前逐字一致

脚本把 AI_MEMORY_DIR 指向临时目录，绝不触碰真实记忆库。

运行:
    python tests/test_dir_policy.py        # 退出码 0=全绿, 1=有失败
依赖:
    需在装有 mcp 的 venv 里跑（server.py import mcp）。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

# ---- 先把 MEMORY_DIR 指到临时目录, 再 import server -------------------
_TMP = tempfile.mkdtemp(prefix="ai-memory-dirpolicy-")
os.environ["AI_MEMORY_DIR"] = _TMP
os.environ["AI_MEMORY_FSYNC"] = "0"          # 纯逻辑测试，不需要每次落盘同步
os.environ["AI_MEMORY_DIR_POLICY"] = "auto"  # 显式钉住默认档，防宿主环境干扰
_SERVER_DIR = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(_SERVER_DIR))

import server  # noqa: E402

_ROOT = Path(_TMP)
_passed: list[str] = []
_failed: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        _passed.append(name)
        print(f"  PASS  {name}")
    else:
        _failed.append(name)
        print(f"  FAIL  {name}   {detail}")


def _set_policy(value: str | None) -> None:
    """改策略。注意 _dir_policy() 每次调用都实时读环境变量 ⇒ 无需 reload。"""
    if value is None:
        os.environ.pop("AI_MEMORY_DIR_POLICY", None)
    else:
        os.environ["AI_MEMORY_DIR_POLICY"] = value


def _exists(rel: str) -> bool:
    return (_ROOT / rel).exists()


def _all_md() -> list[str]:
    """全库 md 的相对路径（含子目录），用于「有没有多出一份」这类判据。"""
    return sorted(p.relative_to(_ROOT).as_posix() for p in _ROOT.rglob("*.md"))


def _count_stem(stem: str) -> int:
    return sum(1 for p in _ROOT.rglob("*.md") if p.stem == stem)


def main() -> int:
    # =================================================================
    # A. auto：语义桶自动归类
    print("\n[A] 策略 auto —— 新建条目自动归类")
    cases = [
        (["阶段三测试条目A"], ["project"], "项目"),
        (["阶段三测试条目B"], ["network"], "运维"),
        (["2026-09-20 阶段三测试日志"], [], "时间线"),
        (["阶段三测试条目C"], ["workflow"], "规则"),
        (["阶段三测试条目D"], ["tool"], "工具"),
        (["阶段三测试条目E"], ["fix"], "修复"),
        (["阶段三测试条目F"], ["template"], "模板"),
        (["阶段三测试条目G"], [], "其他"),
        (["阶段三测试条目H"], ["ai"], "技术"),
        (["阶段三测试条目I"], ["identity"], "身份"),
    ]
    for (titles, tags, want_dir) in cases:
        title = titles[0]
        r = server.memory_write(title, f"# {title}\n\n阶段三自动归类测试。", tags=tags)
        # ⚠️ 期望路径必须用 _safe_filename 算，不能拿标题硬拼：标题里的空格等
        # 会被归一化成 '_'（"2026-09-20 阶段三测试日志" → "2026-09-20_阶段三测试日志.md"）。
        # 硬编码标题会得到假失败 —— 归类逻辑其实是对的。
        rel = f"{want_dir}/{server._safe_filename(title)}"
        check(f"A 落点 {title} -> {want_dir}/",
              _exists(rel),
              f"返回={r!r} 全库={_all_md()}")

    # 模板/ 目录此前不存在，验证 mkdir(parents=True) 生效
    check("A11 不存在的规范目录被自动创建",
          (_ROOT / "模板").is_dir())

    # 返回消息给出落点说明
    r = server.memory_write("阶段三测试条目J", "测试返回消息。", tags=["tool"])
    check("A12 返回消息注明已自动归类", "已自动归类到 工具/" in r, repr(r))

    # 显式含 '/' 时完全尊重写入方
    r = server.memory_write("阶段三手工目录/手工指定条目", "显式路径优先。")
    check("A13 含 '/' 时尊重写入方",
          _exists("阶段三手工目录/手工指定条目.md") and "阶段三手工目录/" in r,
          f"返回={r!r}")
    check("A14 含 '/' 时不做二次推断（不落 其他/）",
          not _exists("其他/阶段三手工目录_手工指定条目.md"),
          str(_all_md()))

    # =================================================================
    # B. 裸标题 —— 目录只体现在路径，不写进 frontmatter
    print("\n[B] frontmatter 的 title 必须保持裸名")
    meta, _body = server._load_memory(_ROOT / "项目" / "阶段三测试条目A.md")
    check("B1 frontmatter title == 裸标题", meta.get("title") == "阶段三测试条目A",
          repr(meta.get("title")))
    check("B2 title 不含目录前缀", "/" not in str(meta.get("title")), repr(meta.get("title")))
    raw = (_ROOT / "项目" / "阶段三测试条目A.md").read_text(encoding="utf-8")
    check("B3 文件正文首行 frontmatter 无 '/'",
          "title: 阶段三测试条目A" in raw.split("---")[1],
          raw.split("---")[1][:120])
    check("B4 文件确实位于子目录",
          (_ROOT / "项目" / "阶段三测试条目A.md").exists())

    # =================================================================
    # C. 更新不搬运（本次最关键的回归点）
    print("\n[C] 已存在条目的更新绝不搬运")
    _set_policy("off")
    r = server.memory_write("阶段三测试_根目录存量", "第一版，off 策略。")
    check("C1 off 策略下新条目落根", _exists("阶段三测试_根目录存量.md"), repr(r))
    _set_policy("auto")
    r = server.memory_write("阶段三测试_根目录存量", "第二版，切到 auto。")
    check("C2 切 auto 后仍就地更新（未搬运）",
          _exists("阶段三测试_根目录存量.md") and "已更新记忆" in r, repr(r))
    check("C3 未被搬进子目录",
          not any(p.name == "阶段三测试_根目录存量.md" and p.parent != _ROOT
                  for p in _ROOT.rglob("*.md")),
          str(_all_md()))
    check("C4 全库仅一份", _count_stem("阶段三测试_根目录存量") == 1,
          f"count={_count_stem('阶段三测试_根目录存量')}")
    check("C5 正文已更新为第二版",
          "第二版" in (_ROOT / "阶段三测试_根目录存量.md").read_text(encoding="utf-8"))

    # 子目录里的既有条目同样就地更新
    r = server.memory_write("阶段三测试条目B", "第二版内容。", tags=["network"])
    check("C6 子目录内条目就地更新",
          "已更新记忆" in r and _exists("运维/阶段三测试条目B.md"), repr(r))
    check("C7 未在根目录另建一份", not _exists("阶段三测试条目B.md"))
    check("C8 全库仍仅一份", _count_stem("阶段三测试条目B") == 1)

    # =================================================================
    # D. warn / strict / off
    print("\n[D] 策略 warn")
    _set_policy("warn")
    r = server.memory_write("阶段三测试条目K", "warn 策略。", tags=["fix"])
    check("D1 warn 不改落点（仍落根）", _exists("阶段三测试条目K.md"), repr(r))
    check("D2 warn 返回建议归类", "建议归类" in r and "修复/" in r, repr(r))
    check("D3 warn 未自动建子目录副本", not _exists("修复/阶段三测试条目K.md"))

    print("\n[E] 策略 strict")
    _set_policy("strict")
    r = server.memory_write("阶段三测试条目L", "strict 策略应被拒。", tags=["fix"])
    check("E1 strict 拒绝写入", r.startswith("错误："), repr(r))
    check("E2 文件确实未创建",
          not _exists("阶段三测试条目L.md") and not _exists("修复/阶段三测试条目L.md"),
          str(_all_md()))
    r = server.memory_write("阶段三/显式路径放行", "strict 下显式目录应放行。")
    check("E3 strict 下显式含 '/' 放行", _exists("阶段三/显式路径放行.md"), repr(r))
    r = server.memory_write("记忆库总规范", "核心页在 strict 下也不该被拒。")
    check("E4 strict 下核心页放行", _exists("记忆库总规范.md"), repr(r))

    print("\n[F] 策略 off")
    _set_policy("off")
    r = server.memory_write("阶段三测试条目M", "off 策略。", tags=["fix"])
    check("F1 off 落根", _exists("阶段三测试条目M.md"), repr(r))
    check("F2 off 无任何归类提示",
          "建议归类" not in r and "自动归类" not in r, repr(r))

    # =================================================================
    # G. 映射表完备性
    print("\n[G] 桶 -> 目录 映射表完备性")
    expected_buckets = {"索引", "时间线", "项目", "工具", "运维", "修复",
                        "规则", "身份与配置", "模板", "AI相关", "其他"}
    check("G1 BUCKET_DIRS 覆盖全部桶（用 set 比对）",
          set(server.BUCKET_DIRS) == expected_buckets,
          f"缺={expected_buckets - set(server.BUCKET_DIRS)} "
          f"多={set(server.BUCKET_DIRS) - expected_buckets}")

    bucket_probe = [
        ("桶探测_索引入口", ["moc"], None),
        ("桶探测_时间线", ["timeline"], "时间线"),
        ("桶探测_项目", ["project"], "项目"),
        ("桶探测_工具", ["tool"], "工具"),
        ("桶探测_运维", ["network"], "运维"),
        ("桶探测_修复", ["fix"], "修复"),
        ("桶探测_规则", ["workflow"], "规则"),
        ("桶探测_身份", ["identity"], "身份"),
        ("桶探测_模板", ["template"], "模板"),
        ("桶探测_ai", ["ai"], "技术"),
        ("桶探测_其他", [], "其他"),
    ]
    for title, tags, want in bucket_probe:
        got_bucket, _reason = server._entry_bucket({"title": title, "tags": tags},
                                                   Path(server._safe_filename(title)))
        got = server._suggest_dir(title, tags)
        check(f"G 桶 {got_bucket} -> {want}（实际 {got}）", got == want,
              f"_entry_bucket={got_bucket} _suggest_dir={got}")

    check("G2 映射目标不含保留目录",
          not {d for d in server.BUCKET_DIRS.values() if d} & set(server.RESERVED_DIRS),
          str({d for d in server.BUCKET_DIRS.values() if d} & set(server.RESERVED_DIRS)))
    check("G3 索引桶映射为 None（留根）", server.BUCKET_DIRS["索引"] is None)
    check("G4 规范目录清单取自映射表",
          set(server.BUCKET_DIRS.values()) >= {"项目", "运维", "工具", "规则"})

    # =================================================================
    # H. 核心页豁免 + 默认档 + 非法策略值回落
    print("\n[H] 核心页豁免、默认档与非法策略值")
    check("H1 核心页不参与自动归类",
          server._suggest_dir("记忆索引", ["moc"]) is None
          and server._suggest_dir("用户画像", ["identity"]) is None,
          f"索引={server._suggest_dir('记忆索引', ['moc'])} "
          f"画像={server._suggest_dir('用户画像', ['identity'])}")
    # 默认档钉死为 warn，这是一条**护栏**：auto 一旦成为默认，所有客户端的新
    # 条目落点都会变，而既有代码/习惯/多套测试都建立在「新条目在根」之上。
    check("H2 默认档为 warn（保守，不改落点）",
          server.DEFAULT_DIR_POLICY == "warn", server.DEFAULT_DIR_POLICY)
    _set_policy("GARBAGE")
    check("H3 非法策略值回落默认档",
          server._dir_policy() == server.DEFAULT_DIR_POLICY, server._dir_policy())
    r = server.memory_write("阶段三测试条目N", "非法策略值应回落默认档。", tags=["fix"])
    check("H4 非法策略值下按默认档落根",
          _exists("阶段三测试条目N.md") and not _exists("修复/阶段三测试条目N.md"),
          repr(r))
    _set_policy("AUTO")
    check("H5 合法值大小写不敏感", server._dir_policy() == "auto", server._dir_policy())
    _set_policy(None)
    check("H6 未设置时取默认档", server._dir_policy() == server.DEFAULT_DIR_POLICY,
          server._dir_policy())
    r = server.memory_write("阶段三测试条目O", "默认档提示测试。", tags=["fix"])
    check("H7 默认档给出建议且不搬动落点",
          _exists("阶段三测试条目O.md") and "建议归类" in r, repr(r))
    r = server.memory_write("阶段三测试条目P", "默认档下的无标签条目。")
    check("H8 默认档下无标签条目也落根",
          _exists("阶段三测试条目P.md"), repr(r))
    _set_policy("auto")

    # =================================================================
    # I. 与阶段二政策共存
    print("\n[I] 与阶段二政策共存")
    for bad, label in ((  ".archive/偷偷归档", "保留目录 .archive"),
                       ("ai-memory/代码副本", "保留目录 ai-memory"),
                       ("a/b/c/d/太深了", "层级超限")):
        r = server.memory_write(bad, "不该被写入。")
        check(f"I 拒绝 {label}", r.startswith("错误："), repr(r))

    # =================================================================
    # J. title 与落点分离：frontmatter 只存叶子名
    print("\n[J] title 只存叶子名 + 显式路径按路径精确命中")
    r = server.memory_write("阶段三/J测试目录/叶子名条目", "第一版。")
    p_j = _ROOT / "阶段三" / "J测试目录" / "叶子名条目.md"
    check("J1 显式路径条目已创建", p_j.exists(), repr(r))
    meta_j, _bj = server._load_memory(p_j)
    check("J2 frontmatter title == 叶子名（无目录前缀）",
          meta_j.get("title") == "叶子名条目", repr(meta_j.get("title")))
    check("J3 title 不含 '/'", "/" not in str(meta_j.get("title")), repr(meta_j.get("title")))

    r = server.memory_write("阶段三/J测试目录/叶子名条目", "第二版。")
    check("J4 同标题再写 → 就地更新", "已更新记忆" in r, repr(r))
    check("J5 全库仅一份（未重复建档）", _count_stem("叶子名条目") == 1,
          f"count={_count_stem('叶子名条目')}")
    check("J6 正文已替换为第二版", "第二版" in p_j.read_text(encoding="utf-8"))

    # 不同目录下的同名叶子名必须互不串档
    server.memory_write("阶段三/另一目录/叶子名条目", "另一个目录。")
    check("J7 同名叶子名可分处不同目录",
          (_ROOT / "阶段三" / "另一目录" / "叶子名条目.md").exists()
          and _count_stem("叶子名条目") == 2,
          f"count={_count_stem('叶子名条目')}")
    r = server.memory_write("阶段三/另一目录/叶子名条目", "第二个目录的第二版。")
    check("J8 再次更新仍只 2 份（路径精确命中生效）",
          _count_stem("叶子名条目") == 2, f"count={_count_stem('叶子名条目')} 返回={r!r}")
    meta_j2, _bj2 = server._load_memory(_ROOT / "阶段三" / "另一目录" / "叶子名条目.md")
    check("J9 第二份的 title 同为叶子名",
          meta_j2.get("title") == "叶子名条目", repr(meta_j2.get("title")))
    check("J10 更新命中的是 target 目录那一份",
          "第二个目录的第二版" in
          (_ROOT / "阶段三" / "另一目录" / "叶子名条目.md").read_text(encoding="utf-8")
          and "第二个目录的第二版" not in p_j.read_text(encoding="utf-8"))

    # =================================================================
    # K. 前缀命中既有分类目录（2026-10-09）
    # 背景：语义桶表 `BUCKET_DIRS` 只覆盖 11 个规范目录，而真实 vault 里另有十余个
    # **语义同样明确**的既有目录（故障 / 排坑 / 排查 / 经验 / 调研 / 核验 / 技能 /
    # 移动端 / 素材 / 需求 / 偏好 / 技术）。不接这条规则，`故障_XX` 会被兜底成
    # 「其他」—— 2026-10-09 实测：22 篇根目录笔记里错 8 篇（判准 11/22）。
    print("\n[K] 标题前缀命中既有分类目录")
    for d in ("故障", "核验", "Codex", "ai-memory", ".trash"):
        (_ROOT / d).mkdir(exist_ok=True)

    _set_policy("auto")
    title_k = "故障_前缀归类测试"
    rel_k = f"故障/{server._safe_filename(title_k)}"
    r = server.memory_write(title_k, "前缀命中测试。", tags=["project"])
    check("K1 前缀命中既有目录 -> 故障/", _exists(rel_k), repr(r))
    check("K2 前缀优先于 tags 推断（带 project 也不落 项目/）",
          not _exists(f"项目/{server._safe_filename(title_k)}"), str(_all_md()))
    check("K3 返回消息注明落点", "已自动归类到 故障/" in r, repr(r))
    meta_k, _bk = server._load_memory(_ROOT / rel_k)
    check("K4 frontmatter 仍是裸标题", meta_k.get("title") == title_k,
          repr(meta_k.get("title")))

    title_o = "无同名目录的前缀_兜底测试"
    r = server.memory_write(title_o, "无同名目录应回落桶表。", tags=[])
    check("K5 无同名目录时回落语义桶（其他/）",
          _exists(f"其他/{server._safe_filename(title_o)}"), repr(r))

    check("K6 核心页下划线变体豁免（Codex/ 存在也不送进去）",
          server._suggest_dir("Codex_身份档案", []) is None,
          repr(server._suggest_dir("Codex_身份档案", [])))
    check("K7 _known_dirs 不含保留目录与点目录",
          not (server._known_dirs() & set(server.RESERVED_DIRS))
          and not any(d.startswith(".") for d in server._known_dirs()),
          str(sorted(server._known_dirs())))

    b_with, reason_k = server._entry_bucket(
        {"title": "故障_X", "tags": []}, Path("故障_X"), server._known_dirs())
    b_without, _rk = server._entry_bucket({"title": "故障_X", "tags": []}, Path("故障_X"))
    check("K8 传 dirs 时桶名 == 目录名", b_with == "故障", f"{b_with} / {reason_k}")
    check("K9 dirs=None 行为与改动前一致（向后兼容）", b_without == "其他", b_without)

    draft = server.memory_index_draft()
    check("K10 索引草稿渲染出目录名桶（不丢条目）",
          "## 故障" in draft and title_k in draft, draft[-300:])
    probe_order = server._bucket_order({"故障": [1], "项目": [1], "其他": [1]})
    check("K11 渲染序：规范桶在前、额外桶附后",
          probe_order == ["项目", "其他", "故障"], str(probe_order))

    # =================================================================
    # L. 二级延伸（2026-10-29 方案 B）
    # 背景：vault 实测 558 篇里 91 篇平铺在 `项目/` 根下，其中 11 篇标题写作
    # `项目_记忆库v3.1_xxx`，语义上明确属于已存在的 `项目/记忆库v3.1/`。
    # 规则只认**已存在的二级目录**（绝不创造新目录）：目录不存在就退回一级，
    # 故落点永远不会比改动前更差 —— 最坏也只是停在语义正确的父目录内。
    print("\n[L] 标题前缀的二级延伸（只认已存在子目录）")
    (_ROOT / "项目").mkdir(exist_ok=True)
    (_ROOT / "项目" / "记忆库v3.1").mkdir(exist_ok=True)
    (_ROOT / "项目" / "A").mkdir(exist_ok=True)
    (_ROOT / "项目" / "A_B").mkdir(exist_ok=True)

    check("L1 二级存在时延伸（纯函数）",
          server._subdir_extend("项目_记忆库v3.1_主题切换", "项目") == "项目/记忆库v3.1",
          repr(server._subdir_extend("项目_记忆库v3.1_主题切换", "项目")))
    check("L2 二级不存在时返回 None",
          server._subdir_extend("项目_不存在的子目录_某条目", "项目") is None,
          repr(server._subdir_extend("项目_不存在的子目录_某条目", "项目")))
    check("L3 两段式不延伸（至少留一段作条目名）",
          server._subdir_extend("项目_记忆库v3.1", "项目") is None,
          repr(server._subdir_extend("项目_记忆库v3.1", "项目")))
    check("L4 长匹配优先（A_B 存在时不被 A 抢先）",
          server._subdir_extend("项目_A_B_条目", "项目") == "项目/A_B",
          repr(server._subdir_extend("项目_A_B_条目", "项目")))
    check("L5 一级不匹配则不做任何延伸（桶表推断的父目录不参与）",
          server._subdir_extend("记忆库v3.1_某条目", "项目") is None,
          repr(server._subdir_extend("记忆库v3.1_某条目", "项目")))
    check("L6 核心页不延伸",
          server._subdir_extend("记忆索引_副标题", "项目") is None,
          repr(server._subdir_extend("记忆索引_副标题", "项目")))

    title_l = "项目_记忆库v3.1_二级落点测试"
    r = server.memory_write(title_l, "二级延伸落地测试。", tags=[])
    check("L7 memory_write 落入二级目录",
          _exists(f"项目/记忆库v3.1/{server._safe_filename(title_l)}"), repr(r))
    check("L8 返回消息注明二级落点",
          "已自动归类到 项目/记忆库v3.1/" in r, repr(r))
    meta_l, _bl = server._load_memory(
        _ROOT / "项目" / "记忆库v3.1" / server._safe_filename(title_l))
    check("L9 frontmatter title 仍是裸标题（不含目录）",
          meta_l.get("title") == title_l, repr(meta_l.get("title")))

    title_l2 = "项目_无此子目录_兜底测试"
    r = server.memory_write(title_l2, "子目录不存在应退回一级。", tags=[])
    check("L10 子目录不存在 -> 退回一级 项目/",
          _exists(f"项目/{server._safe_filename(title_l2)}"), repr(r))

    check("L11 桶表推断的一级不外溢成二级",
          server._suggest_dir("随便一个条目", ["project"]) == "项目",
          repr(server._suggest_dir("随便一个条目", ["project"])))

    draft = server.memory_index_draft()
    seg = draft.split("## 项目", 1)[-1].split("\n## ", 1)[0] if "## 项目" in draft else ""
    check("L12 二级落点仍归 项目 桶（索引分组不受落盘深度影响）",
          title_l in seg, seg[:200])

    # =================================================================
    # M. 标题开头匹配 + TTS 主题桶（2026-10-29）
    # 背景：`其他/` 里 13 篇 `AstrBot启动失败_…`、3 篇 `Windows_…`，首段带着
    # 修饰语，永远不等于目录名 ⇒ 全沉在「其他」。放开为「标题以目录名开头」
    # 后即可归位；同时用 GENERIC_DIRS 白名单挡住 `项目xxx`/`技术yyy` 这类误吸。
    print("\n[M] 标题开头匹配、通用词白名单与 TTS 主题桶")
    for d in ("AstrBot", "Windows", "TTS", "技术", "H29K", "H29K网络"):
        (_ROOT / d).mkdir(exist_ok=True)

    check("M1 标题以目录名开头即命中（首段带修饰语也认）",
          server._dir_prefix_hit("AstrBot启动失败_端口保留段", server._known_dirs()) == "AstrBot",
          repr(server._dir_prefix_hit("AstrBot启动失败_端口保留段", server._known_dirs())))
    check("M2 首段等于目录名仍优先（原有行为不变）",
          server._dir_prefix_hit("Windows_异常关机排查", server._known_dirs()) == "Windows",
          repr(server._dir_prefix_hit("Windows_异常关机排查", server._known_dirs())))
    check("M3 通用词目录不参与开头匹配（技术选型记录 不落 技术/）",
          server._suggest_dir("技术选型记录", []) != "技术",
          repr(server._suggest_dir("技术选型记录", [])))
    check("M4 多目录命中取最长（H29K网络 优先于 H29K）",
          server._dir_prefix_hit("H29K网络设备调试", server._known_dirs()) == "H29K网络",
          repr(server._dir_prefix_hit("H29K网络设备调试", server._known_dirs())))
    check("M5 TTS 关键词归 TTS 桶（GPT-SoVITS）",
          server._suggest_dir("GPT-SoVITS本机部署评估", []) == "TTS",
          repr(server._suggest_dir("GPT-SoVITS本机部署评估", [])))
    check("M6 目录前缀优先于 TTS 关键词（AstrBot关闭TTS 归 AstrBot/）",
          server._suggest_dir("AstrBot关闭TTS_纯文字", []) == "AstrBot",
          repr(server._suggest_dir("AstrBot关闭TTS_纯文字", [])))
    check("M7 TTS 桶不在 BUCKET_DIRS 里（走桶名即目录名路径）",
          "TTS" not in server.BUCKET_DIRS, str(sorted(server.BUCKET_DIRS)))

    title_m = "AstrBot发言层三项修复"
    r = server.memory_write(title_m, "开头匹配落地测试。", tags=["fix"])
    check("M8 memory_write 落入 AstrBot/（fix 标签不抢）",
          _exists(f"AstrBot/{server._safe_filename(title_m)}"), repr(r))

    # =================================================================
    # 汇总
    # ⚠️ 措辞刻意避开裸 "FAIL" 字样：run_all_tests.py 会 grep 各套件输出统计断言数，
    # 若这里打印 "FAIL=0" 会被它当成一条失败断言重复计入。
    print("\n== 汇总 ==")
    print(f"通过 {len(_passed)} / 失败 {len(_failed)}")
    if _failed:
        for n in _failed:
            print("  - " + n)
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
