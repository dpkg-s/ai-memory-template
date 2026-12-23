> 本页由仓库主页拆分而来，内容与拆分前逐字一致。返回 [主页](../README.md)。

# 29 个工具速查

> 带 `output_format` 的四个只读工具（`memory_read` / `memory_list` / `memory_recent` / `memory_orphans`）可传 `output_format="json"` 拿到结构化输出，详见[脚本化调用](#脚本化调用可选-json-输出)。

### 读写

| 工具 | 签名 | 说明 |
|------|------|------|
| `memory_write` | `(title, content, tags?, source?, summary?, tier?, mem_type?, confidence?, verified?, scope?, project?, status?, supersedes?, conflicts?, source_context?, security?, clearance?, expected_version?)` | 写入或更新。自动标签 + 自动归档；同标题 upsert；支持乐观锁、可信度、作用域/生命周期标记与访问控制两字段 |
| `memory_commit` | `(title, content, timeline_summary?, project_name?, project_status?, project_focus?, tags?, source?, summary?, tier?, mem_type?, confidence?, verified?, scope?, project?, status?, supersedes?, conflicts?, source_context?, security?, clearance?, expected_version?, duplicate_reviewed?)` | 标准提交入口：写前查重；同名更新要求读取并携带版本；项目提交同步「近期工作动态」当日项与「项目状态」表，支持安全重试 |
| `memory_read` | `(title, max_chars=None, output_format=None)` | 按标题精确读取（含文件名回退，含 `permalink` 与文件名 stem 回退，可命中 `.archive`）。`max_chars` 省略时取 `memory.toml` 的 `body_truncate_chars`（内置 8000），`0` = 取全文；`output_format="json"` 可拿结构化输出 |
| `memory_delete` | `(title, trash=True, purge=False, empty_trash=False)` | 删除。默认软删到 `.trash/` 可恢复，`purge=True` 永久删除，`empty_trash=True` 清空回收站 |
| `memory_update_metadata` | `(title, tier?, tags?, summary?, source?, mem_type?, confidence?, verified?, scope?, project?, status?, supersedes?, conflicts?, source_context?, security?, clearance?)` |
| `memory_review` | `(action="list", item_id?, note?, target?, limit=20)` | **入库审核队列（2026-12-22）**，档位由 `AI_MEMORY_REVIEW_MODE` 控制：`auto`（自动审核为主——硬规则全过自动放行；格式类问题先由 `auto_fix_format` 自动修复重审：控制字符/零宽、标题换行与超长等；仍不可修（凭据实值/空正文等）则留档拒绝并把以「错误：」开头的修正提示返回给调用方 AI 重试；双链连接性检查（悬空目标不允许先引用后建/自链/畸形 → 拒绝并给相近标题建议；路径写法自动规范化；指向 deprecated/stale 且未声明替代 → 转人工；目标过多/重复仅提示）；字段一致性（supersedes/conflicts 悬空或指向自身 → 拒绝；scope=project 缺 project、TODO/TBD 占位残留、正文超长、verified=true 声明 → 转人工）；其余例外（重复冲突、同名覆盖、敏感信息、正文过短）入 `.review/` 等人工）、`all`（全量人工，一律先入 `.review/` 待审）、`off`（默认，直接写库）。`action`：`list`/`show`/`approve`/`reject`/`merge`/`supersede`/`audit`。所有判定写入 `.review/audit.jsonl`；批准后写盘并刷新索引 |
| `memory_tidy` | `(apply=False, limit=20)` | **库后整理（2026-12-22）**：预览归类建议、空壳、死链、生命周期/字段问题、元数据缺失与索引漂移；`apply=True` 只执行安全整理（刷新 MOC 索引，必要时重建 SQLite 索引），不改写正文 | 只改 frontmatter 元数据（含可信度、作用域、生命周期与访问控制字段），不重写正文。传空串 / 空列表可清除 |
| `memory_recent` | `(days=7, limit=20, output_format=None)` | 列出近 N 天更新的记忆，最新优先 |

### 查询

| 工具 | 说明 |
|------|------|
| `memory_search(keyword, tag?, limit=20, mem_type?, scope?, project?, status?)` | 关键词搜索标题 / 标签 / 正文，命中处 `**` 高亮；可按标签 / 类型 / 作用域 / 项目过滤。**省略 `status` 时默认隐藏 `archived`**，隐藏条数会在末尾提示。精确零命中时自动降级为中文 bigram 模糊匹配（结果会显式标注） |
| `memory_smart_search(query, tag?, limit=10, mem_type?, scope?, project?, status?)` | 多字段加权搜索：标题 ×10、标签 ×4、摘要 ×3、正文 ×1，另加时效性加权。**零词法命中即非候选**，时效性不能单独决定入选 |
| `memory_list(tag?, limit=20, tier?, mem_type?, scope?, project?, status?, include_trash?, output_format?)` | 罗列记忆摘要，过滤语义同上；`include_trash=True` 改为列出回收站内容 |
| `memory_graph(title, limit=10, include_all=False)` | 显示指定笔记的出链与反向链接图谱，默认截断 10 条 |
| `memory_context(title, depth=2, max_related=10, timeframe?, max_chars?)` | **上下文组装**：沿 `[[wikilink]]` 出链与反链 BFS 到 `depth` 层（`0` = 只要起点），把沿途正文拼成一段可直接喂给模型的 Markdown，每块标注关系 / 深度 / tier / 读取次数 / 更新时间。周边按 `tier → access_count ↓ → updated ↓` 排序取前 `max_related` 条；`timeframe` 支持自然语言（`last week` / `2 days ago` / `3d` / `2026-09-01`）且只过滤周边；`max_chars` 为**整段预算**（在起点与周边间分摊，`0` = 不限） |
| `memory_orphans(output_format?)` | 查找没有任何笔记引用的孤立笔记。反链按**标识映射**解析（`title` / 文件名 stem / `permalink` 三种写法都认），生成页 `记忆索引` 不计为引用方 |
| `memory_stats()` | 健康度统计：各 tier 数量、记忆类型 / 可信度 / 作用域 / 生命周期 / 写入方上下文 / 结构版本分布、访问 TOP10、近 7/30/90 天更新量、热门标签 TOP10、孤立笔记数，以及**运行时指标**（检索零结果率 / 锁等待 / 索引重建） |

### 维护

| 工具 | 说明 |
|------|------|
| `memory_archive(title)` | 归档：正文移入 `.archive/`，原位留摘要 stub |
| `memory_archive_old(days=90)` | 批量归档 N 天未更新的条目，自动跳过核心页 |
| `memory_restore(title, source="archive")` | 恢复。默认从 `.archive/` 取回并把 tier 重置为 warm；`source="trash"` 从回收站取回（根目录已有同名条目则拒绝，不静默覆盖） |
| `memory_batch_tag(old_tag, new_tag)` | 全库标签重命名 |
| `memory_batch_tier(target_tier, min_score?, max_score?)` | 按热度分数批量调整 tier |
| `memory_config(action="get", values?, output_format?)` | **运行时阈值的 MCP 通道**（2026-10-16 新增，现共 29 个工具）。`get` 返回当前生效值 / 每键来源（`env`/`file`/`default`）/ 中文名与作用说明 / 类型 / 默认值 / 配置文件路径 / 解析错误；`set` 是**整状态写**（须提交全部 8 个键，缺键即拒），写前备份为同目录 `memory.toml.bak.<时间戳>`（保留最近 10 份）、写前自解析、原子替换。**只写 `memory.toml`，绝不触碰任何 `*.md`**。Web 控制台的阈值面板走的就是它 |
| `memory_heat_suggest(apply=False)` | 按访问频次与陈旧度给出 tier 升降建议。默认 `apply=False` **只预览不写盘**；`apply=True` 才真正批量落地（核心页豁免，预览与执行共用同一判据函数，不会漂移） |
| `memory_access_suggest(apply=False, limit=20)` | **访问档位审计（v3.4.0）**：按内置规则核对全库 `security` / `clearance`，默认只预览。判定标准：凭据实值（`sk-…` / PEM 私钥 / JWT / `password=真值`）→ `secret`；手机号/身份证/银行卡等 PII 实值、敏感标签或弱信号 ≥2 分 → `sensitive`；公开标签/示例标题且无敏感证据 → `public`；其余 `internal`。**只收紧不放宽**，核心页固定 `internal/reader`；`apply=True` 只落「需收紧」项。写入时同一规则自动运行（显式传参优先；已有档位只提示不改；受限写入方不参与） |
| `memory_restart(delay?)` | **原地热重启**：改完 `server.py` 或任一模块后让新代码立刻生效，不必重连客户端、不必重启应用。`os.execv` 替换进程映像并保留 stdin/stdout，会话不断；重启前先在子进程**预检**新代码可导入、会话恢复补丁装得上，失败即放弃。⚠️ 换进程后 **pid 会变**；接力链上限 5 次防重启风暴 |

### 审计

| 工具 | 说明 |
|------|------|
| `memory_audit()` | 全库扫描：空壳检测 / 死链检测（跳过代码块）/ 命名漂移 / 缺 source·tags 汇总 |
| `memory_doctor(limit=20)` | **索引一致性自检（只读不修）**：报告索引与磁盘的三类偏差 —— 索引有行但文件已不在（stale rows）、磁盘有 `.md` 却无索引行（unindexed）、`title` 与 `(size, mtime)` 两侧不一致（field drift）。刻意**跳过惰性重建**，否则修完再报永远「一致」；扫描范围与索引加载器一致（库根 + `.archive`），归档副本不会被误报为 stale |
| `memory_schema_diff()` | **结构对账（只读）**：把「写入端承诺写出什么」与「磁盘上实际有什么」对照。契约来源就是代码（`yaml_io.build_frontmatter` 是唯一写出源），不另立 schema 文件。键分三层 —— core（`title`/`tags`/`created`/`updated`/`tier`/`access_count`，缺失即真实缺陷）/ v2（`type`/`confidence`/`verified`/`scope`/`status`/`schema_version`，v1 存量缺属预期）/ opt（按需写出）。输出六节：核心键缺失 / v2 缺键 / v1 迁移清单 / 未知键（附行号）/ 可选键使用率 / **无 frontmatter 文件**（普通 Markdown 不受结构契约约束，单列且不计入缺陷数） |
| `memory_index_draft()` | 自动生成记忆索引草稿（不回写，需人工确认） |
| `memory_rebuild_links()` | 只读校验：扫描正文双链，报告死链与计数，不修改文件 |

---

### 访问控制（v3，2026-10-25；2026-10-26 加只读端点）

两条互不相同的轴，**故意不合并成一个字段**：

| 字段 | 取值 | 含义 |
|------|------|------|
| `security` | `public` / `internal`（默认）/ `sensitive` / `secret` | 内容本身多敏感，用于审计与展示 |
| `clearance` | `guest` / `reader`（默认）/ `member` / `owner` | 读它所需的最低权级 |

两者只收紧不放宽：`security=secret` 隐含 `clearance>=owner`，传 `secret + guest` 会被自动抬到 `owner`。

**权级从哪来**：HTTP 端点路径决定，不由调用方自报 ——

| 端点 | 视野 | 能读什么 | 能写吗 |
|------|------|----------|--------|
| `/mcp` | owner | 全部 | 能 |
| `/mcp/owner-ro` | owner | 全部 | **不能** |
| `/mcp/member` | member | `public` + `internal` + `sensitive` | 能写普通条目 |
| `/mcp/member-ro` | member | 同上 | 不能 |
| `/mcp/reader` | reader | `public` + `internal` | 不能 |
| `/mcp/guest` | guest | 只有 `public` | 不能 |

**读写能力是与视野正交的第二根轴**（2026-10-26）。此前它焊死在档位上 —— owner 必能写、reader 必不能写，于是「全库可读、一字不许改」这个需求没有坐标。现在判据是：

    实到写权 = 档位允许写 AND 本次端点允许写

所以 `owner-ro` 是「读得和主人一样全、写权和访客一样没有」，正好给别的设备上的分析客户端 / 只读镜像用。`guest` / `reader` 不提供 `-ro` 变体（它们本来就只读，多一条等价路径只是多一个可绕过的口子）。`AI_MEMORY_HTTP_CLEARANCE_ROUTES` 可自定义生成哪些端点，写 `off` 则只剩 `/mcp`。

stdio（本机 `python src/server.py`）恒为 owner 且可写，行为与改动前完全一致。受限端点上越权读取返回的**与「条目不存在」逐字节同构**（不给 403、不说「权限不足」），图谱 / 索引 / 孤立清单也一并按标题过滤 —— 否则光列标题就泄了。

**令牌从哪来、谁在管生命周期**（2026-11-05 复核）：MCP 上游（`transport_http`）只认**路径档位**，不持有任何 token —— 它假定自己在回环上、只被控制台反代。per-client 令牌的全部生命周期（签发、`expires_at`、`max_uses`/`uses`、`enabled` 停用、`revoke` 吊销、`last_used_at`、角色 → 视野 / 读写上限）在 **Web 控制台** `web-console/web_store.py` 的 `TokenStore` 里；`AuthMiddleware` 对 `/mcp` 与 `/api/*` 同一口径校验，再按该令牌的 `clearance` / `access` 把请求转发到对应档位端点（`resolve_mcp`）。

因此**部署边界是安全边界**：MCP 上游若被容器网络内其它成员或外部直连，等于绕过令牌。保持它只在回环监听（或由控制台独占反代）是这条链成立的前提，不是可选优化。入口级回归见 `web-console/tests/test_web.py` 的 D20~D28（吊销 / 过期 / 停用 / 次数耗尽 / `?token=` 通道 / 视野落点）。

写侧的拒绝语则**明说**「该端点为只读」：调用方本来就是从 `-ro` 端点进来的，这句话不泄露任何它尚未知道的信息，而且能让人一眼分清「选错了身份」还是「选错了端点」。

### 工具门禁声明自检（2026-11-05）

`@_owner_gate` 是**人工约定** —— 新增一只写工具忘了挂，代码照跑、既有测试照绿，直到有人从受限端点调到了它。这类退化不会自己暴露，只会随时间累积，是权限护栏最现实的失效路径。故把「哪些工具必须有门」写成声明表，在模块加载末尾（工具全部注册之后）反射校验：**漏挂即启动失败**，绝不让一个「表面隔离、实际全权」的端点上线。

判据分三类，语义不同、不能合并：

| 类别 | 工具 | 要求 |
| --- | --- | --- |
| 分级写 | `memory_write` / `memory_commit` | 函数体必须调用 `_readonly_endpoint`（`member` 可写普通条目，但不得抬高敏感度） |
| 其余写 / 破坏性 | `delete` / `archive` / `restore` / `batch_*` / `archive_old` / `update_metadata` / `heat_suggest` / `config` / `restart` / `review` / `tidy` | 必须挂 `@_owner_gate` |
| 只读但泄底 | `memory_doctor` / `memory_schema_diff` | 必须挂 `@_owner_gate`（返回值本身就是情报，没有「过滤后仍可用」的形态） |

新增工具时：

- 写 / 破坏性工具挂了 `@_owner_gate` 即自动通过，**不需要**改声明表。
- 新增一只「只读但会吐出全库结构」的诊断工具，须同时挂 `@_owner_gate` 并加入 `_OWNER_ONLY_READ_TOOLS`，否则自检拒启（错误信息会点名该工具）。
- 普通只读工具**不**做源码文本检查：过滤常经 `_filter_readable` / 索引候选剪枝等多条路径发生，按字符串判定只会制造假阳性；那类覆盖由 `tests/test_tool_gates.py` 的**行为**测试钉住（受限视野下 stats / orphans / graph 的输出逐项断言）。

排障开关：`AI_MEMORY_TOOL_GATE_AUDIT=warn` 把自检降级为只告警 —— 仅用于第三方 `mcp` 版本差异导致的误判，不应长期设置。自检输出一律走 stderr（stdio 模式下 stdout 是 MCP 协议通道，任何 print 都会破坏会话）。

---
