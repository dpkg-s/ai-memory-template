#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""vault_backup.py —— 记忆库 vault 快照 / 校验 / 恢复 / 恢复演练（B3）

为什么自己写而不是 `cp -r`
--------------------------
路线图 B3 的验收判据不是「备份命令成功」，而是「从独立备份恢复出服务，关键笔记
完整，MCP 与 Web 均可工作」。所以工具必须提供四件事，缺一不可：

1. **快照**：单文件 tar.gz（含 .git / .obsidian / .trash / ai-memory 运行副本），
   一个字节不落。目录镜像散成一地，搬去另一台设备容易漏。
2. **校验**：逐文件 sha256 清单（manifest），能对「源 vs 快照 vs 恢复出来的树」
   三方比对，而不是只看文件数。
3. **恢复**：解到隔离目录，绝不碰生产 vault。
4. **演练**：恢复出来的副本要真的**起得来服务**——拉起它自带的
   ``ai-memory/serve_http.py``，用真实 MCP 协议做 读→写→删 全链，再拉
   ``serve_web.py`` 证明控制台可启动。只测「文件都在」不算恢复。

设计约束
--------
- **只依赖标准库**（tarfile/hashlib/urllib/subprocess），换台机器不用装东西。
- **生产只读**：除 ``--dest`` 下新建快照外，不做任何写入；恢复一律落在隔离目录。
- 索引库（``memory_index_*.db`` + wal/shm）是**易变且可重建**的：快照照抄，
  演练时默认删掉让服务重建，以此证明「Markdown 是事实源」。

用法
----
::

    # 1) 快照（默认 tag = 快照时刻）
    python vault_backup.py snapshot --vault "D:/ai记忆" --dest "D:/ai记忆-整库备份"

    # 2) 校验快照自身（逐文件 sha256 对比 manifest）
    python vault_backup.py verify --dest "D:/ai记忆-整库备份" --tag 20261026_1600

    # 3) 只恢复不解压到生产（隔离目录 + 逐文件校验）
    python vault_backup.py restore --dest ... --tag ... --into "D:/_restore_test"

    # 4) 恢复演练：恢复 → 校验 → 重建索引 → 起 MCP → 读/写/删 → 起 Web
    python vault_backup.py drill --vault "D:/ai记忆" --dest "D:/ai记忆-整库备份" --tag latest

    # 5) 列快照
    python vault_backup.py list --dest "D:/ai记忆-整库备份"

退出码：0 = 全部判据通过；1 = 有判据失败；2 = 参数/环境错误。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import time
from datetime import datetime
from pathlib import Path

MANIFEST_PREFIX = "_manifest_"
SNAPSHOT_SUFFIX = ".tar.gz"
CHUNK = 1 << 20

# 演练时用于证明「索引可重建」的易变文件模式（仅作用于恢复副本）
VOLATILE_INDEX = re.compile(r"^memory_index_.*\.db(-shm|-wal)?$")

# 统计「盘上笔记篇数」时要跳过的保留目录（与 server.py 的保留目录口径一致）
RESERVED_DIRS = {".git", ".obsidian", ".trash", ".archive", "ai-memory", "__pycache__", "_drill"}

# 选端口时避开的区间：见主人机器上的 TCP 保留区漂移（9252–9351 / 9331–9430），
# 以及被历史服务占用的 8700 / 8811 / 8890。
PORT_SCAN = list(range(9520, 9620)) + list(range(9620, 9700))


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def now_tag() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def die(msg: str, code: int = 2) -> "None":
    print(f"[ERROR] {msg}", file=sys.stderr)
    raise SystemExit(code)


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024.0
    return f"{n} B"


def collect_entries(vault: Path, excludes: list[str]) -> tuple[list[dict], list[str], int]:
    """遍历 vault，返回 (文件条目, 目录列表, 总字节)。不跟随符号链接。"""
    files: list[dict] = []
    dirs: list[str] = []
    total = 0
    vex = vault.resolve()

    for root, dnames, fnames in os.walk(vault, followlinks=False):
        dnames.sort()
        fnames.sort()
        rp = Path(root)
        rel_root = rp.relative_to(vault)
        if rel_root != Path("."):
            dirs.append(rel_root.as_posix())
        for name in fnames:
            p = rp / name
            rel = (rel_root / name).as_posix()
            if any(rel == e or rel.startswith(e.rstrip("/") + "/") for e in excludes):
                continue
            try:
                st = p.lstat()
            except OSError as e:  # pragma: no cover
                die(f"无法 stat {rel}: {e}")
            if p.is_symlink():
                files.append({
                    "path": rel, "kind": "symlink",
                    "link": os.readlink(p), "size": 0, "sha256": None, "mode": 0o777,
                })
                continue
            digest = sha256_file(p)
            files.append({
                "path": rel, "kind": "file", "size": st.st_size,
                "sha256": digest, "mode": st.st_mode & 0o777,
                "mtime": int(st.st_mtime),
            })
            total += st.st_size

    files.sort(key=lambda x: x["path"])
    dirs.sort()
    # 树指纹：只看路径与内容哈希，不看 mtime ⇒ 内容相同则指纹相同
    h = hashlib.sha256()
    for f in files:
        h.update(f["path"].encode("utf-8") + b"\0")
        h.update((f["sha256"] or ("L:" + f.get("link", ""))).encode("utf-8") + b"\n")
    return files, dirs, total


# --------------------------------------------------------------------------- #
# snapshot
# --------------------------------------------------------------------------- #
def cmd_snapshot(args) -> int:
    vault = Path(args.vault)
    dest = Path(args.dest)
    if not vault.is_dir():
        die(f"vault 不存在：{vault}")
    dest.mkdir(parents=True, exist_ok=True)

    tag = args.tag or now_tag()
    snap = dest / f"{tag}{SNAPSHOT_SUFFIX}"
    manifest_path = dest / f"{MANIFEST_PREFIX}{tag}.json"
    if snap.exists() and not args.force:
        die(f"快照已存在：{snap}（要覆盖加 --force）")

    t0 = time.time()
    files, dirs, total = collect_entries(vault, args.exclude)
    t_scan = time.time() - t0

    t1 = time.time()
    with tarfile.open(snap, "w:gz", compresslevel=6) as tf:
        for d in dirs:
            ti = tarfile.TarInfo(d)
            ti.type = tarfile.DIRTYPE
            ti.mode = 0o755
            ti.mtime = 0
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = ""
            tf.addfile(ti)
        for f in files:
            p = vault / f["path"]
            ti = tarfile.TarInfo(f["path"])
            ti.mode = f.get("mode", 0o644)
            ti.mtime = f.get("mtime", 0)
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = ""
            if f["kind"] == "symlink":
                ti.type = tarfile.SYMTYPE
                ti.linkname = f["link"]
                ti.size = 0
                tf.addfile(ti)
            else:
                ti.size = f["size"]
                with p.open("rb") as fh:
                    tf.addfile(ti, fh)
    t_pack = time.time() - t1

    tree = hashlib.sha256()
    for f in files:
        tree.update(f["path"].encode("utf-8") + b"\0")
        tree.update((f["sha256"] or ("L:" + f.get("link", ""))).encode("utf-8") + b"\n")

    manifest = {
        "tag": tag,
        "created": datetime.now().isoformat(timespec="seconds"),
        "source": str(vault.resolve()),
        "snapshot": snap.name,
        "snapshot_bytes": snap.stat().st_size,
        "file_count": len(files),
        "dir_count": len(dirs),
        "total_bytes": total,
        "tree_sha256": tree.hexdigest(),
        "excludes": args.exclude,
        "timing": {"scan_s": round(t_scan, 2), "pack_s": round(t_pack, 2)},
        "entries": {f["path"]: {
            "size": f["size"], "sha256": f["sha256"],
            "mode": f.get("mode"), "kind": f["kind"],
            **({"link": f["link"]} if f["kind"] == "symlink" else {}),
        } for f in files},
        "dirs": dirs,
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"[snapshot] tag={tag}")
    print(f"  源        : {vault.resolve()}")
    print(f"  文件/目录 : {len(files)} / {len(dirs)}")
    print(f"  内容字节  : {human(total)}")
    print(f"  包体积    : {human(snap.stat().st_size)}  ({snap})")
    print(f"  tree_sha  : {manifest['tree_sha256'][:16]}…")
    print(f"  耗时      : scan {t_scan:.1f}s + pack {t_pack:.1f}s")
    return 0


# --------------------------------------------------------------------------- #
# verify
# --------------------------------------------------------------------------- #
def load_manifest(dest: Path, tag: str) -> dict:
    if tag == "latest":
        cands = sorted(dest.glob(f"{MANIFEST_PREFIX}*.json"))
        if not cands:
            die(f"{dest} 下没有 manifest")
        return json.loads(cands[-1].read_text(encoding="utf-8"))
    p = dest / f"{MANIFEST_PREFIX}{tag}.json"
    if not p.is_file():
        die(f"manifest 不存在：{p}")
    return json.loads(p.read_text(encoding="utf-8"))


def cmd_verify(args) -> int:
    dest = Path(args.dest)
    man = load_manifest(dest, args.tag)
    snap = dest / man["snapshot"]
    if not snap.is_file():
        die(f"快照不存在：{snap}")

    expect: dict = man["entries"]
    seen: set[str] = set()
    bad: list[str] = []
    t0 = time.time()
    with tarfile.open(snap, "r:gz") as tf:
        for m in tf:
            if not m.isreg():
                if m.name in expect:
                    bad.append(f"{m.name}: 类型不符（快照内非普通文件）")
                continue
            seen.add(m.name)
            e = expect.get(m.name)
            fh = tf.extractfile(m)
            h = hashlib.sha256()
            n = 0
            while True:
                b = fh.read(CHUNK)
                if not b:
                    break
                h.update(b)
                n += len(b)
            if e is None:
                bad.append(f"{m.name}: 快照多出的文件")
            elif e["size"] != n:
                bad.append(f"{m.name}: 大小 {n} != 期望 {e['size']}")
            elif e["sha256"] != h.hexdigest():
                bad.append(f"{m.name}: sha256 不符")
    missing = sorted(set(expect) - seen)
    for x in missing:
        bad.append(f"{x}: manifest 有、快照缺失")

    dt = time.time() - t0
    print(f"[verify] tag={man['tag']}  快照={snap.name}")
    print(f"  期望文件 {len(expect)} / 实际命中 {len(seen)}")
    print(f"  差异 {len(bad)} 项  耗时 {dt:.1f}s")
    for b in bad[:20]:
        print(f"    ✗ {b}")
    if len(bad) > 20:
        print(f"    … 另有 {len(bad) - 20} 项")
    print(f"  结论：{'PASS' if not bad else 'FAIL'}")
    return 0 if not bad else 1


# --------------------------------------------------------------------------- #
# restore
# --------------------------------------------------------------------------- #
def _safe_extract(tf: tarfile.TarFile, into: Path) -> None:
    into = into.resolve()
    for m in tf:
        target = (into / m.name).resolve()
        if not str(target).startswith(str(into)):
            die(f"拒绝解压越界路径：{m.name}")
    # Python 3.14 起 extractall 默认启用过滤；显式声明以免行为随版本漂移。
    # filter="data" 会拒绝绝对路径与越界软链，是比手写检查更硬的一层。
    try:
        tf.extractall(into, filter="data")
    except TypeError:  # <3.12 没有 filter 参数
        tf.extractall(into)


def restore_snapshot(dest: Path, tag: str, into: Path) -> tuple[dict, dict]:
    man = load_manifest(dest, tag)
    snap = dest / man["snapshot"]
    if not snap.is_file():
        die(f"快照不存在：{snap}")
    if into.exists():
        shutil.rmtree(into)
    into.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    with tarfile.open(snap, "r:gz") as tf:
        _safe_extract(tf, into)
    t_extract = time.time() - t0
    return man, {"extract_s": round(t_extract, 2)}


def verify_tree(root: Path, man: dict) -> list[str]:
    """把恢复出来的树与 manifest 逐文件比对。"""
    expect = man["entries"]
    bad: list[str] = []
    got: set[str] = set()
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        got.add(rel)
        e = expect.get(rel)
        if e is None:
            bad.append(f"{rel}: 多余文件")
            continue
        if e["size"] != p.stat().st_size:
            bad.append(f"{rel}: 大小不符")
            continue
        if e["sha256"] != sha256_file(p):
            bad.append(f"{rel}: sha256 不符")
    for x in sorted(set(expect) - got):
        bad.append(f"{x}: 缺失")
    return bad


def cmd_restore(args) -> int:
    dest = Path(args.dest)
    into = Path(args.into)
    man, tm = restore_snapshot(dest, args.tag, into)
    bad = verify_tree(into, man)
    print(f"[restore] tag={man['tag']} → {into}")
    print(f"  解压 {tm['extract_s']}s，文件 {len(man['entries'])}")
    print(f"  差异 {len(bad)} 项")
    for b in bad[:20]:
        print(f"    ✗ {b}")
    print(f"  结论：{'PASS' if not bad else 'FAIL'}")
    return 0 if not bad else 1


# --------------------------------------------------------------------------- #
# 最小 MCP 客户端（urllib，零依赖，支持 streamable-http 的 SSE 响应）
# --------------------------------------------------------------------------- #
class McpClient:
    def __init__(self, url: str, timeout: float = 30.0):
        self.url = url
        self.timeout = timeout
        self.sid: str | None = None
        self._id = 0

    def _post(self, payload: dict, notify: bool = False):
        import urllib.request
        import urllib.error

        data = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-06-18",
        }
        if self.sid:
            headers["Mcp-Session-Id"] = self.sid
        req = urllib.request.Request(self.url, data=data, headers=headers, method="POST")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self.timeout) as r:
                body = r.read()
                sid = r.headers.get("mcp-session-id")
                ctype = r.headers.get("content-type", "")
                status = r.status
        except urllib.error.HTTPError as e:
            body = e.read()
            sid = e.headers.get("mcp-session-id")
            ctype = e.headers.get("content-type", "")
            status = e.code
        if sid:
            self.sid = sid
        if notify or status == 202 or not body:
            return status, None
        text = body.decode("utf-8", "replace")
        if "text/event-stream" in ctype:
            obj = None
            for line in text.splitlines():
                if line.startswith("data:"):
                    try:
                        obj = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        pass
            return status, obj
        try:
            return status, json.loads(text)
        except json.JSONDecodeError:
            return status, {"_raw": text[:2000]}

    def _rpc(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        st, obj = self._post({"jsonrpc": "2.0", "id": self._id, "method": method,
                              "params": params or {}})
        if obj is None:
            die(f"MCP {method} 无响应体（HTTP {st}）", 1)
        if "error" in obj:
            return {"ok": False, "error": obj["error"], "status": st}
        return {"ok": True, "result": obj.get("result", {}), "status": st}

    def initialize(self) -> dict:
        r = self._rpc("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "vault-backup-drill", "version": "1.0"},
        })
        if r["ok"]:
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, notify=True)
        return r

    def tools_list(self) -> dict:
        return self._rpc("tools/list")

    def call(self, name: str, arguments: dict) -> dict:
        return self._rpc("tools/call", {"name": name, "arguments": arguments})


def _tool_text(result: dict) -> str:
    """把 tools/call 的 content 数组拍成纯文本。"""
    out = []
    for c in (result or {}).get("content", []) or []:
        if isinstance(c, dict) and c.get("type") == "text":
            out.append(c.get("text", ""))
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# drill
# --------------------------------------------------------------------------- #
def _free_port(used: set[int]) -> int:
    for p in PORT_SCAN:
        if p in used:
            continue
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", p))
        except OSError:
            s.close()
            continue
        s.close()
        used.add(p)
        return p
    die("9520–9700 没有可用端口", 1)


def _wait_http(url: str, timeout: float) -> tuple[bool, str]:
    import urllib.request
    import urllib.error
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    t0 = time.time()
    last = ""
    while time.time() - t0 < timeout:
        try:
            with opener.open(url, timeout=3) as r:
                return True, f"HTTP {r.status}"
        except urllib.error.HTTPError as e:
            return True, f"HTTP {e.code}"  # 有响应即算活（401/404 也是活）
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
            time.sleep(0.6)
    return False, last


def _kill(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=8)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


def cmd_drill(args) -> int:
    dest = Path(args.dest)
    man = load_manifest(dest, args.tag)
    tag = man["tag"]
    work = Path(args.work) if args.work else dest / "_drill" / f"{tag}__{now_tag()}"
    vault_copy = work / "vault"
    report: dict = {
        "tag": tag,
        "started": datetime.now().isoformat(timespec="seconds"),
        "work_dir": str(work),
        "steps": {},
        "checks": {},
    }
    t_start = time.time()
    ok_all = True

    # 1) 恢复
    man2, tm = restore_snapshot(dest, tag, vault_copy)
    report["steps"]["restore"] = tm
    print(f"[drill] ① 恢复 → {vault_copy}（{tm['extract_s']}s）")

    # 2) 逐文件校验
    t = time.time()
    bad = verify_tree(vault_copy, man2)
    report["checks"]["files_identical"] = {"ok": not bad, "diffs": len(bad),
                                           "sample": bad[:10],
                                           "seconds": round(time.time() - t, 2)}
    ok_all &= not bad
    print(f"[drill] ② 逐文件校验：{'PASS' if not bad else f'FAIL（{len(bad)} 项）'}")

    # 3) 索引重建（证明 Markdown 是事实源）
    removed = []
    if args.rebuild_index:
        adm = vault_copy / "ai-memory"
        for p in adm.glob("memory_index_*"):
            if VOLATILE_INDEX.match(p.name):
                p.unlink(missing_ok=True)
                removed.append(p.name)
    report["checks"]["index_reset"] = {"removed": removed, "enabled": bool(args.rebuild_index)}
    print(f"[drill] ③ 索引重置：{len(removed)} 个易变文件已删（服务将重建）")

    py = args.python
    entry = vault_copy / "ai-memory" / "serve_http.py"
    if not entry.is_file():
        die(f"恢复副本里没有 {entry}", 1)

    used: set[int] = set()
    mcp_port = _free_port(used)
    web_port = _free_port(used)
    env = dict(os.environ)
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        env.pop(k, None)
    env.update({
        "AI_MEMORY_DIR": str(vault_copy),
        "AI_MEMORY_TRANSPORT": "http",
        "AI_MEMORY_HTTP_HOST": "127.0.0.1",
        "AI_MEMORY_HTTP_PORT": str(mcp_port),
        "AI_MEMORY_RESTART": "0",
        "AI_MEMORY_DIR_POLICY": "warn",
        "PYTHONIOENCODING": "utf-8",
        "NO_PROXY": "*",
    })
    env.pop("AI_MEMORY_HTTP_ALLOWED_HOSTS", None)
    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW

    log_mcp = work / "mcp.log"
    log_web = work / "web.log"
    fmcp = log_mcp.open("wb")
    fweb = log_web.open("wb")
    proc_mcp = proc_web = None
    try:
        # 4) 起 MCP（恢复副本自带的代码 + 恢复出来的数据）
        t = time.time()
        proc_mcp = subprocess.Popen([py, str(entry)], cwd=str(vault_copy / "ai-memory"),
                                    env=env, stdout=fmcp, stderr=subprocess.STDOUT,
                                    creationflags=flags)
        url = f"http://127.0.0.1:{mcp_port}/mcp"
        alive, detail = _wait_http(url.replace("/mcp", "/"), 90)
        # MCP 端点对 GET / 返 404/405 也算活；用 initialize 做真实判据
        client = McpClient(url, timeout=120)
        init = client.initialize()
        mcp_up_s = round(time.time() - t, 2)
        report["checks"]["mcp_boot"] = {"ok": bool(init.get("ok")), "seconds": mcp_up_s,
                                        "port": mcp_port, "detail": detail,
                                        "server": (init.get("result") or {}).get("serverInfo")}
        ok_all &= bool(init.get("ok"))
        print(f"[drill] ④ MCP 启动：{'PASS' if init.get('ok') else 'FAIL'} "
              f"（{mcp_up_s}s，端口 {mcp_port}）")
        if not init.get("ok"):
            print(f"    initialize 错误：{init.get('error')}")
            raise SystemExit(1)

        # 5) tools/list
        tl = client.tools_list()
        names = [x.get("name") for x in (tl.get("result") or {}).get("tools", [])]
        report["checks"]["tools_list"] = {"ok": bool(names), "count": len(names),
                                          "names": names}
        ok_all &= bool(names)
        print(f"[drill] ⑤ tools/list：{len(names)} 个工具")

        # 6) 真实读取（含重建后的索引）
        t = time.time()
        probe_title = args.probe_title
        read = client.call("memory_read", {"title": probe_title, "max_chars": 400})
        text = _tool_text(read.get("result") or {})
        report["checks"]["read_after_rebuild"] = {
            "ok": bool(text) and "未找到" not in text[:20],
            "title": probe_title, "chars": len(text),
            "seconds": round(time.time() - t, 2),
        }
        ok_all &= report["checks"]["read_after_rebuild"]["ok"]
        print(f"[drill] ⑥ 读《{probe_title}》："
              f"{'PASS' if report['checks']['read_after_rebuild']['ok'] else 'FAIL'} "
              f"（{len(text)} 字）")

        # 7) stats（按字段名精确取数：早期版本用「第一个 N 条」，会误抓「已核验 198 条」）
        st = client.call("memory_stats", {})
        stext = _tool_text(st.get("result") or {})

        def _num(pattern: str):
            m = re.search(pattern + r"[^\n\d]{0,12}(\d+)", stext)
            return int(m.group(1)) if m else None

        total_n = _num(r"总条目数")
        active_n = _num(r"- active:")
        verified_n = _num(r"已核验 verified")
        notes_md = 0
        for p in vault_copy.rglob("*.md"):
            parts = p.relative_to(vault_copy).parts
            if parts and parts[0] in RESERVED_DIRS:
                continue
            notes_md += 1
        report["checks"]["stats"] = {
            "ok": bool(stext) and bool(total_n),
            "total_entries": total_n,
            "active": active_n,
            "verified": verified_n,
            "notes_md_on_disk": notes_md,
            "chars": len(stext),
            "head": stext[:200],
        }
        ok_all &= bool(stext) and bool(total_n)
        print(f"[drill] ⑦ memory_stats：{'PASS' if total_n else 'FAIL'}"
              f"（总条目 {total_n} / 活跃 {active_n}；盘上 md {notes_md} 篇）")

        # 8) 写→读→删（证明恢复出的副本可写，且删除生效）
        tmp_title = f"恢复演练探针_{tag}"
        w = client.call("memory_write", {
            "title": tmp_title,
            "content": f"# 恢复演练探针\n\n由 vault_backup.py drill 于 {datetime.now().isoformat(timespec='seconds')} 写入，用于验证恢复副本的写入链路。\n",
            "tags": ["drill", "temporary"],
            "mem_type": "temporary",
        })
        wtext = _tool_text(w.get("result") or {})
        r2 = client.call("memory_read", {"title": tmp_title, "max_chars": 200})
        r2text = _tool_text(r2.get("result") or {})
        d = client.call("memory_delete", {"title": tmp_title})
        dtext = _tool_text(d.get("result") or {})
        r3 = client.call("memory_read", {"title": tmp_title, "max_chars": 200})
        r3text = _tool_text(r3.get("result") or {})
        write_ok = bool(wtext) and "错误" not in wtext[:40]
        readback_ok = tmp_title in r2text or "恢复演练探针" in r2text
        delete_ok = ("未找到" in r3text) or ("不存在" in r3text)
        report["checks"]["write_read_delete"] = {
            "ok": write_ok and readback_ok and delete_ok,
            "write": write_ok, "readback": readback_ok, "deleted": delete_ok,
            "delete_msg": dtext[:120],
        }
        ok_all &= write_ok and readback_ok and delete_ok
        print(f"[drill] ⑧ 写→读→删：write={write_ok} readback={readback_ok} deleted={delete_ok}")

        # 9) Web 控制台可启动（代理到恢复出的 MCP）
        #    v3 起控制台已拆为独立仓 ai-memory-web：运行副本可能不再随带 serve_web.py，
        #    找不到入口时记 skipped（不算失败），找到则照常拉起验收。
        web_entry = None
        for cand in (vault_copy / "ai-memory" / "serve_web.py",
                     vault_copy / "ai-memory" / "web-console" / "serve_web.py"):
            if cand.is_file():
                web_entry = cand
                break
        if web_entry is None:
            report["checks"]["web_console"] = {
                "ok": True, "skipped": True,
                "detail": "未找到 serve_web.py（控制台已拆分为 ai-memory-web 独立仓），跳过启动项"}
            print("[drill] ⑨ Web 控制台：SKIP（独立仓形态，恢复副本未随带 serve_web.py）")
        else:
            try:
                t = time.time()
                wen = dict(env)
                wen["AI_MEMORY_WEB_HOST"] = "127.0.0.1"
                wen["AI_MEMORY_WEB_PORT"] = str(web_port)
                wen["AI_MEMORY_WEB_MCP"] = url
                proc_web = subprocess.Popen(
                    [py, str(web_entry), "--port", str(web_port), "--mcp", url],
                    cwd=str(web_entry.parent), env=wen,
                    stdout=fweb, stderr=subprocess.STDOUT, creationflags=flags)
                w_alive, w_detail = _wait_http(f"http://127.0.0.1:{web_port}/", 60)
                report["checks"]["web_console"] = {"ok": w_alive, "detail": w_detail,
                                                   "port": web_port,
                                                   "seconds": round(time.time() - t, 2)}
                ok_all &= w_alive
                print(f"[drill] ⑨ Web 控制台：{'PASS' if w_alive else 'FAIL'}（{w_detail}）")
            except Exception as e:  # noqa: BLE001
                report["checks"]["web_console"] = {"ok": False, "detail": f"{type(e).__name__}: {e}"}
                ok_all = False
                print(f"[drill] ⑨ Web 控制台：FAIL（{e}）")
    finally:
        _kill(proc_web)
        _kill(proc_mcp)
        fmcp.close()
        fweb.close()

    report["total_seconds"] = round(time.time() - t_start, 2)
    report["ok"] = ok_all
    report_path = work / "drill_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")

    print("\n" + "=" * 62)
    print(f"演练结论：{'PASS —— 恢复出的服务可用' if ok_all else 'FAIL —— 见上方失败项'}")
    print(f"  报告：{report_path}")
    print(f"  日志：{log_mcp.name} / {log_web.name}（同目录）")
    print(f"  总耗时：{report['total_seconds']}s")
    print("=" * 62)

    if not args.keep:
        shutil.rmtree(vault_copy, ignore_errors=True)
        print(f"  已清理恢复副本（保留报告与日志）。要留用请加 --keep")
    return 0 if ok_all else 1


# --------------------------------------------------------------------------- #
# list
# --------------------------------------------------------------------------- #
def cmd_list(args) -> int:
    dest = Path(args.dest)
    rows = []
    for m in sorted(dest.glob(f"{MANIFEST_PREFIX}*.json")):
        try:
            d = json.loads(m.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        snap = dest / d.get("snapshot", "")
        rows.append((d.get("tag"), d.get("created"), d.get("file_count"),
                     d.get("total_bytes"), d.get("snapshot_bytes"),
                     "OK" if snap.is_file() else "缺失"))
    if not rows:
        print(f"{dest} 下没有快照")
        return 0
    print(f"{'tag':<20}{'created':<21}{'files':>7}{'内容':>12}{'包':>12}  状态")
    for t, c, n, tb, sb, st in rows:
        print(f"{t:<20}{(c or ''):<21}{n:>7}{human(tb or 0):>12}{human(sb or 0):>12}  {st}")
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="记忆库 vault 快照 / 校验 / 恢复 / 恢复演练")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("snapshot", help="创建全量 tar.gz 快照 + sha256 清单")
    s.add_argument("--vault", required=True)
    s.add_argument("--dest", required=True)
    s.add_argument("--tag")
    s.add_argument("--exclude", action="append", default=[])
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_snapshot)

    v = sub.add_parser("verify", help="校验快照自身完好（逐文件 sha256）")
    v.add_argument("--dest", required=True)
    v.add_argument("--tag", default="latest")
    v.set_defaults(func=cmd_verify)

    r = sub.add_parser("restore", help="恢复到隔离目录并逐文件校验")
    r.add_argument("--dest", required=True)
    r.add_argument("--tag", default="latest")
    r.add_argument("--into", required=True)
    r.set_defaults(func=cmd_restore)

    d = sub.add_parser("drill", help="恢复演练：恢复→校验→重建索引→起 MCP/Web→读写删")
    d.add_argument("--dest", required=True)
    d.add_argument("--tag", default="latest")
    d.add_argument("--work")
    d.add_argument("--python", default=sys.executable, help="跑服务的解释器（需装 mcp）")
    d.add_argument("--probe-title", default="近期工作动态", help="读取探针用的条目标题")
    d.add_argument("--rebuild-index", action="store_true", default=True)
    d.add_argument("--no-rebuild-index", dest="rebuild_index", action="store_false")
    d.add_argument("--keep", action="store_true", help="保留恢复副本（默认删掉省空间）")
    d.set_defaults(func=cmd_drill)

    l = sub.add_parser("list", help="列出快照")
    l.add_argument("--dest", required=True)
    l.set_defaults(func=cmd_list)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
