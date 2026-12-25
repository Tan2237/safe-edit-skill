# safe-edit

通用的安全文本编辑工具，提供自包含 MCP 和独立 CLI Skill 两种通道，尽量保留原文件的编码、BOM、行尾格式、普通权限和写入完整性。

适合 Agent 修改源代码、配置文件、中文项目文件、MSVC/Windows 项目文件，以及任何不希望被 `cat`、`sed`、`Set-Content` 或临时脚本弄乱编码和 Git diff 的场景。

## 特性

- 单文件 Python 标准库实现，Windows/Linux/macOS 通用；native binding 按需解析并在进程内复用，handle、buffer 和错误状态仍按调用创建。
- `inspect` 只检查不写入，可输出编码、BOM、行尾统计、文件大小、行数、NUL 字符和权限位。
- `stat` 简洁摘要，包含编码、BOM、行尾统计、文件大小、行数，以及推荐的编辑策略（`editStrategy`）。
- `stat-many` 在一个进程内检查多个文件，并用随机临时名探测能力；同父目录结果短期合并，temp/lock 标志共用一次 probe；结果只是 best-effort 观测。文件访问或解码失败只标记对应条目，其他文件的摘要和内容仍返回。
- `preflight` 在写入前报告 Python、stdin、Base64、临时目录、锁和目标目录能力。
- `transaction` 接收结构化多文件请求，先生成不可变 prepared plan，再按稳定顺序加锁并统一重验路径、身份与哈希后写入；失败时执行冲突安全的尽力回滚。
- 结构化事务先精确匹配，再仅对多行目标或上下文回退到 LF/CRLF/CR 兼容匹配；混合行尾文件也无需为纯 EOL 差异开启 `autoMatch`。
- MCP dry-run 默认返回有上限的精简 diff；只有预演结果成功进入有界缓存时才签发有效期最长 10 分钟的一次性 `transactionId`，确认时无需重传大 payload。
- 成功编辑或新建会返回新 `sha256`，可直接作为下一轮 `expectedSha256`；删除成功返回 `removed` 并驱逐缓存；`old == new` 操作会明确跳过。
- Codex 插件及跨客户端安装器提供常驻 MCP 工具，直接接收结构化正文，避免 Base64、Windows argv 限制和重复启动 Python。
- `create` 受控新建任务成果文件：拒绝覆盖、要求父目录已存在，并强制显式选择编码和行尾。
- MCP `action: "remove"` 强制先 dry-run 预演、再凭 `transactionId` 确认删除受信工作区内的普通文件；复验路径、身份与哈希并支持事务回滚，拒绝符号链接和越界路径。
- `convert` 显式转换编码、行尾、最终换行，或清理尾随空白；ASCII space/tab 优先走分阶段短运行快路，复杂或残留模式回退 regex；普通编辑仍保留原格式。
- 自动检测并保留 `utf-8`、`utf-8-bom`、`gbk`、`big5`、`shift-jis`、`euc-kr`、UTF-16 BOM，以及清晰 NUL 模式下的无 BOM UTF-16；多编码候选置信度不足时明确报错并返回 `suggestedEncodings`。
- 支持手动指定 `cp1252`、`latin-1`、`utf-16-le`、`utf-16-be` 等编码。
- 自动检测并保留 CRLF、LF、CR 行尾风格。
- 支持字面量替换、显式正则替换、插入行、文件头追加、文件尾追加、删除行、替换行范围、删除行范围。
- 支持 stdin、URL-safe/标准 Base64 和文件三类载荷通道，避免 Windows shell 改写多行代码与特殊字符。
- 支持 `--dry-run --diff` 预览、`--expected-count` 防误匹配、`--backup` 备份、JSON batch 一次读写多步编辑。
- **结构化 JSON 错误输出**：`--json` 模式下错误也输出 JSON，包含错误类型分类、根因分析、最近匹配、Agent 恢复协议（`failureClass`、`recommendedAction`、`retryStrategy`）。
- **匹配级别报告**：成功时在 operations 中报告 `matchStrategy`（exact、ignore-eol、ignore-indent、fuzzy 等）；允许 no-op 但未匹配时报告 `no-match`。
- **自动容错匹配**：`--auto-match` 精确匹配失败后自动尝试宽松匹配（ignore-eol → ignore-indent → normalize-whitespace），`--fuzzy` 启用模糊匹配。
- **上下文消歧**：`--context-before` / `--context-after` 辅助多匹配消歧。
- **SEARCH/REPLACE 输入格式**：`--diff-input`、`--diff-input-file`、`--diff-input-stdin`、`--diff-input-base64` 支持 Agent 友好的 diff 格式输入。
- 支持备份目录/后缀自定义，以及 stale lock 自动清理。
- 同目录临时文件写入、原子替换；无法安全替换时失败关闭，不退回可能部分覆盖目标的跨卷复制；create/直接单文件写入后以 1 MiB 分块严格比对全部字节和 EOF；诊断 SHA 仅在稳定性复验通过时返回，分块且最多读取 50 MiB；协作锁用于降低并发写入风险。
- v2 锁在整个编辑生命周期持有 kernel stripe；legacy marker 继续使用旧 namespace 以兼容 v1，但混跑时仍保留旧协议固有的窄竞态窗口。
- 如果变换后的字节和原文件完全一致，默认跳过写入，避免无意义的 mtime 和 Git 状态变化。
- `--explain-match-failure` 匹配失败时显示详细诊断，可视化空白差异。
- `--anchor-pattern` 锚点定位替换，配合 `--offset-start/end` 实现相对行号定位。
- `--interactive/-i` 交互确认模式，类似 `git add -p` 的 y/n/a/q/? 提示。
- `--ignore-indent`、`--ignore-eol`、`--normalize-whitespace` 可控空白匹配放宽。
- 附带 `unittest` 测试套件和 GitHub Actions，覆盖 Windows、Linux、macOS。

## 安装

### 安装独立 CLI Skill（无 MCP）

适合无法使用 MCP 的 Agent；只安装 CLI 工作流和 `safe_edit.py`，不注册服务：

```bash
npx skills add Tan2237/safe-edit-skill -s safe-edit
npx skills add Tan2237/safe-edit-skill -g -s safe-edit
npx skills add Tan2237/safe-edit-skill -a opencode -s safe-edit
npx skills add Tan2237/safe-edit-skill -a claude-code -s safe-edit
```

该 Skill 及其 references 只描述 CLI，不包含 MCP 的令牌或会话缓存操作。

### 安装跨客户端 MCP 命令（推荐）

使用 `pipx` 或 `uv` 从 Git 仓库安装零运行时依赖的命令：

```bash
pipx install git+https://github.com/Tan2237/safe-edit-skill.git
# 或
uv tool install git+https://github.com/Tan2237/safe-edit-skill.git
```

安装后会得到两个稳定入口：

- `safe-edit`：原 CLI 回退。
- `safe-edit-mcp`：常驻 stdio MCP 服务及跨客户端安装器。

MCP 工作流由 initialize、工具 schema 和结构化错误提供，**无需加载 Skill**。
该 Python 包不把 `SKILL.md`/`references` 安装到全局 skill 目录；安装版 doctor
无法定位 canonical 文档时会明确报告“不可验证”并给出 warning。

```bash
safe-edit-mcp --version
safe-edit-mcp install --client all --scope project --project-dir . --dry-run
```

### 可选：MCP → CLI 自动回退

默认 MCP 和 CLI 通道都不安装路由。确需自动回退时，同时安装两个独立 Skill：

```bash
npx skills add Tan2237/safe-edit-skill -s safe-edit safe-edit-router
```

`safe-edit-router` 只选择通道；MCP 可用时遵循工具 schema，不可用时加载 CLI Skill。

## Codex 结构化工具（推荐）

仓库自带 Codex marketplace 和插件清单。先按上文安装 `safe-edit-mcp` 并确保其在
`PATH` 中，再执行：

```bash
codex plugin marketplace add Tan2237/safe-edit-skill
codex plugin add safe-edit-skill@safe-edit
```

仓库根目录的 `.codex-plugin/plugin.json` 只加载 `.mcp.json`，不安装 Skill。
插件启用后提供三个自包含工具：

- `safe_edit_preflight`：检查 Python、临时目录、锁和目标目录能力。
- `safe_edit_stat`：一次检查一个或多个文件，返回 `editStrategy` 与 SHA-256；
  对对象项传 `read: true` 时可在同一次文件快照中返回有界代码片段与 `readWindow`。
- `safe_edit_transaction`：直接接收结构化编辑、新建和 `action: "remove"` 删除，
  支持会话哈希缓存、dry-run prepared plan 和一次性 `transactionId`；删除限制在
  服务启动时的受信工作区内，并复用事务复验与回滚。

推荐一次批量 `stat`，随后一次批量 transaction。MCP 服务是常驻进程，
只导入一次编辑内核并只构建一次参数解析器；普通热路径不启动子进程（大型 fuzzy 查找除外），
不会把已结构化请求再次 JSON 解码，也不会产生 Base64 的约 33% 体积膨胀。
大型、相互独立的 exact batch 只有在能严格证明与有序逐操作语义等价时才会合并为
单次扫描；无法完成证明时会自动回退到常规逐操作路径。

结构化 transaction 示例：

```json
{
  "files": [
    {
      "file": "src/a.py",
      "action": "edit",
      "expectedSha256": "SHA256_FROM_SAFE_EDIT_STAT",
      "operations": [
        {"op": "edit", "old": "before", "new": "after", "expected_count": 1}
      ]
    }
  ],
  "dryRun": true
}
```

operation 只接受各操作已声明的字段；`old_string`、`expectedCount` 等未知字段会
直接返回 `validation_error`，不会静默忽略。MCP operation 不接受 `*_file`、
`*_stdin` 或 `*_base64` 外部参数通道，复杂内容应直接放入 `old`、`new` 或 `text`。
广播的 MCP `inputSchema` 保持扁平，避免 `oneOf`/`anyOf`/`not`/`maxProperties`
或 `const` 判别联合导致 code-mode 无法渲染类型签名；按 `op` 的必填字段与顶层
互斥仍由服务端严格校验。`validation_error` 的 `error` 附带 `allowedFields` 和
针对常见误用（顶层 `operations`、旧参数名 `paths`/`path`/`read`/`kind`/`edits`、
`oldString`/`newString` 等）的 `hint`，并保留原有 `type`/`message`/`reason` 字段。

已有文件的解码默认自动探测，可用 `inputEncoding` 显式覆盖；`encoding` 在 edit
中是输出编码，在 create 中是新建文件的显式编码。`safe_edit_stat` 返回的
`encoding` 描述输入；同编码写回会保留原有 BOM。自动探测覆盖文档列出的
UTF、GBK、Big5、Shift-JIS 与 EUC-KR；候选评分接近时返回 `encoding_error`
和 `suggestedEncodings`，此时必须显式选择，不能依赖乱码内容继续编辑。GBK 文件若因 Git
冲突标记写入 UTF-8 分支名而混合编码，会自动以字节保持方式解码并标记
`mixedEncoding: true`；其他混合编码可用 `inputEncoding: "latin-1"` 与
`encoding: "latin-1"` 做字节保持编辑。

#### 一次读取片段与哈希（`stat` 的 `read` 模式）

改代码前如果还需要看目标片段，优先用 `safe_edit_stat` 的 `read: true` 替代
「宿主 Read + `safe_edit_stat`」两步，一次拿到与 `sha256` 严格同一文件快照的
`content`（不加行号前缀、保留原始 CRLF/LF 行尾），并自动把 `sha256` 写入
MCP 常驻进程内的会话哈希缓存。宿主内置 Read 工具不会写服务端缓存。

第 1 轮（`safe_edit_stat`）：

```json
{"files":[{"file":"src/a.py","read":true,"aroundPattern":"def target","contextLines":15}],"detail":"compact"}
```

第 2 轮（`safe_edit_transaction` 可省略 `expectedSha256`，直接由会话缓存补入并在提交时复验整文件 SHA-256）：

```json
{"detail":"compact","files":[{"file":"src/a.py","operations":[{"op":"edit","old":"def target(x):\n    return 1","new":"def target(x):\n    return 2","expected_count":1}]}]}
```

读取窗口与防撑爆预算（预算均按字符数计）：

| 层级 | 规则 |
|---|---|
| 窗口选择 | 每个文件在 `files` 中只能传一条（重复路径返回 `validation_error`；同一文件的多个不相邻窗口请合并为较大区间或分次调用）；默认从第 1 行起；显式 `startLine`/`endLine`（须成对、`startLine <= endLine`，闭区间）与 `aroundPattern`（单行字面量子串、非正则、取首个命中行，配 `contextLines` 默认上下各 40 行）互斥；窗口参数必须与 `read: true` 一起用 |
| 单行截断 | 行正文（不含 EOL）上限 2,000 字符；超长正文切到前 2,000 字符后完整保留原 EOL（CRLF 不会切成孤立 CR），不注入标记文本，并标 `hasTruncatedLines: true` |
| 单文件上限 | 默认 1,000 行 / 65,536（64 KiB）字符；显式 `startLine`+`endLine` 放宽到 5,000 行 / 262,144（256 KiB）字符；对象项可用 `maxLines`（最高 1,000,000）和 `maxChars`（不超过该项 `maxBytes`，默认 50 MiB、最高 128 MiB）覆盖；截短时标 `truncatedByLimit: true` 并给 `nextStartLine` |
| 批次总预算 | 所有 `read: true` 文件默认共享 1,048,576（1 MiB）字符，可用顶层 `totalMaxChars` 调整到最高 128 MiB 字符。不同文件可用各自的 `maxChars` 分配额度，并让 `totalMaxChars` 覆盖所需总额；总预算不足时按 Water-filling 均分，全部按完整行边界截取。空窗口和 NUL 省略窗口不占预算 |

例如给第一个文件约 600,000 字符、第二个约 200,000 字符，可传 `totalMaxChars: 800000`，并分别设置两项 `maxChars: 600000` 和 `maxChars: 200000`。实际返回仍按完整行截取，不切断行尾。

输出标记约定：

- 文件访问、哈希或解码失败不再让整批失败：顶层 `ok: true`，以 `partial`、`succeededFileCount`、`failedFileCount` 汇总；失败条目带自己的 `ok: false`、`error`，编码错误可带 `suggestedEncodings`。请求结构或字段校验错误仍整体拒绝。
- 窗口正常返回：`content` + `readWindow`（含 `startLine`、`requestedEndLine`、`endLine`、`totalLines`、`hasTruncatedLines`，可选 `nextStartLine`、`matchLine`/`matchCount`、`truncatedByLimit`/`truncatedByBudget`）。未截断行或不跨截断点的原文片段可直接复制为 `old`；**`hasTruncatedLines: true` 时的截断行（或跨截断点拼接文本）不得作为 `old`**。
- 空窗口（B1 空文件/`startLine > lineCount`，B2 `aroundPattern` 未命中）：`content: ""` 和空窗口 `readWindow`（`requestedEndLine = startLine - 1`；B2 另带 `patternNotFound: true`、`matchCount: 0`），不带 `endLine` 或预算省略标记。空窗口优先于 NUL 判定，窗口之外的 NUL 不影响本窗口输出。
- 预算省略（C1）：窗口非空但配额连一行完整行都放不下（含配额为 0 或小额正配额小于首行）时省略 `content`，返回 `contentOmittedByBudget: true` 和 `readWindow.truncatedByBudget: true`（此时 `sha256` 等哈希元数据仍有效）。
- NUL 省略（C2）：非空窗口内部含 `\x00` 时省略 `content` 并标 `readWindow.omittedReason: "nul-bytes"`，不标 `contentOmittedByBudget`。

会话哈希缓存与直写边界规则：

- 缓存由每次成功的 `safe_edit_stat`（无论是否 `read`、`compact` 或 `full`）和每次成功的非 dryRun 编辑/新建（含 `transactionId` 确认与 create）刷新；删除成功驱逐对应项。容量上限 1,024 项，超出淘汰最旧条目。
- `safe_edit_transaction` 的 edit/batch/remove 条目显式传 `expectedSha256` 时永远优先（即使过期也不被缓存覆盖）；省略时查本会话缓存，命中则补入并继续走完整文件 SHA-256 校验与提交复验，结果带 `sessionCacheUsed: true`。服务端不支持也**不允许**从未读取/缓存过的文件凭锚点盲写。
- 未命中缓存的省略哈希请求在 core 执行前整体拒绝（磁盘零写入），返回 `isError: true` 与 `failureReason: "hash_guard_required"`、`failureClass: "RE_READ_REQUIRED"`、`statRequired: true` 及 `missingSha256Files`；此时先调用 `safe_edit_stat`（可用 `read: true`）再重试。
- `hash_mismatch` 时服务端不会把 `actualSha256` 写进缓存；缓存里的旧哈希继续保留，下次仍安全失败（fail-closed），直到重新 `stat` 或显式传经核对的 `actualSha256`。prepare 阶段失败和 `dryRun` 失败保留缓存；提交写入/回滚不确定或内部异常会驱逐本次目标文件缓存。
- `dryRun` 在生成 `transactionId` 前就已把 `expectedSha256` 物化进缓存请求/prepared plan，因此 `transactionId` 确认不依赖会话缓存后续状态。
- 防重复写入保护：如果写入已执行但结果序列化失败（`result_serialization`）或错误格式化失败（`error_serialization`），服务端会驱逐目标文件缓存（无法确定目标时清空整个会话缓存），返回 `statRequired: true`。此时**必须先重新 `stat` 核对文件再重试** `append`/`prepend` 等非幂等操作，切勿直接盲重试。
- 直写（默认 `dryRun: false`）白名单：单文件局部 `edit`、`expected_count: 1`、有新鲜哈希（刚 `stat` 或成功写入）、未开 `autoMatch`/`fuzzy`（默认 `autoEolMatch` 允许）。触发 `dryRun: true` 的红线：任意多文件事务、开启 `autoMatch`/`fuzzy`、多匹配或无上限正则替换、不确定的行级结构修改；其中每次删除由服务端强制预演，直删会被拒绝。

dry-run 会先生成不可变 prepared plan；编辑/新建预演每项返回精简 `diff` 与
`resultSha256`（删除预演返回 `wouldRemove`，无 diff 和新哈希）。只有计划成功进入有界缓存时，顶层才会返回一次性事务 ID；
缓存已满时会拒绝新的 dry-run admission，不会逐出尚未过期的已签发 token。
确认缓存最多保留 32 个 token、合计 128 MiB，单项最多 64 MiB；不再需要的
预演可只传 `{"cancelTransactionId":"..."}` 取消并释放，不会写入文件。
正式执行只需：

```json
{"transactionId": "tx_FROM_DRY_RUN"}
```

确认 ID 只可消费一次、有效期最长 10 分钟。确认时先取得协作锁，再统一重验
canonical path、parent/target identity 与原始哈希。缓存的是 prepared plan 时，
确认不会重跑解码、匹配或编辑计算；若计划超过 MCP prepared 保留阈值，则缓存
有界 JSON 请求，确认时会重新 prepare。也可以用 `dryRun: false` 直接提交完整请求。
编辑或新建成功结果中的 `sha256` 是落盘后的新 guard，后续迭代无需重新
`safe_edit_stat`；删除成功不返回新哈希，并驱逐对应缓存。

结构化事务默认启用 `autoEolMatch`：先做精确匹配，仅在未找到时对多行
`old` 或上下文追加 EOL-only 回退，因此可处理 CRLF、LF、CR 与混合行尾，
同时避免把原本唯一的精确目标放宽成多匹配。计数不符时不会继续放宽；如需
严格 EOL 匹配可显式设为 `false`。

MCP 每条 JSON-RPC wire request 上限为 64 MiB。`maxBytes` 是逐文件输入/输出
限制，默认 50 MiB、最大 128 MiB；事务总输入和总输出分别最多 128 MiB，
prepared plan 最多保留 160 MiB。每次最多 128 个文件、每个文件最多 256 个
操作、合计最多 1,024 个操作，JSON 最大嵌套深度为 128。服务端
以 `2025-11-25` 为当前稳定协议版本，同时兼容 `2025-06-18` 和
`2024-11-05`；不宣称支持 `2025-03-26` 的 batch 过渡版本。

对于已经识别的工具，字段、类型、SHA-256、限额或执行状态错误会作为正常
`tools/call` 响应返回，并设置 `result.isError: true`。无效 JSON-RPC envelope、
无效 request id、未知工具名或非对象 `params`/`arguments` 属于协议层错误，
返回对应 JSON-RPC error；二者不应混为一类。

CLI 保留为未加载插件时的兼容回退。

## Claude Code、Cursor、OpenCode、VS Code 与 Kimi Code

这些客户端都使用 `safe-edit-mcp` 命令；每个客户端或工作区各自启动一个常驻
stdio 进程，会话哈希缓存和 `transactionId` 不跨进程共享，同一进程内的调用
不会重复启动 Python。统一安装器只合并
`safe-edit` 条目，不覆盖其它 MCP 配置；修改已有 JSON 前会创建
`.safe-edit.bak` 备份。备份以独占方式创建、不跟随符号链接，POSIX 权限为 `0600`。
备份可能包含其它 server 的敏感配置，不应提交或分享；本仓库用 `*.safe-edit.bak*`
忽略它们，其它项目也应加入等价规则。

```bash
# 当前用户；VS Code 需要 code CLI
safe-edit-mcp install --client all --scope user

# 当前项目，适合提交团队配置（各机器需让 safe-edit-mcp 在 PATH 中可用）
safe-edit-mcp install --client all --scope project --project-dir .

# 先查看将写入的路径和配置
safe-edit-mcp install --client cursor --scope user --dry-run --json
```

客户端配置位置：

| 客户端 | 用户级 | 项目级 |
|---|---|---|
| Claude Code | `~/.claude.json` | `.mcp.json` |
| Kimi Code | `~/.kimi-code/mcp.json` | `.mcp.json`（共享） |
| Cursor | `~/.cursor/mcp.json` | `.cursor/mcp.json` |
| OpenCode | `~/.config/opencode/opencode.json` | `opencode.json` |
| VS Code | 通过 `code --add-mcp` | `.vscode/mcp.json` |

项目级 `.mcp.json` 由 Claude Code、Kimi Code（读取 git 根目录）和 Codex
插件共用，安装器按真实路径去重，只写一次。项目条目使用可移植的
`safe-edit-mcp --workspace-root .`，不写本机绝对路径；每台机器需先安装并让该命令
在 `PATH` 中可用。未显式配置根目录时，MCP 以启动工作目录作为删除边界；可重复
`--workspace-root DIR` 配置多个受信根目录，模型不能在请求中覆盖它们。文件系统根
目录和用户主目录不能作为删除根；根目录只在执行删除时校验，不影响普通编辑、新建
或服务启动。显式传入自定义 `invocation` 时安装器原样使用其参数，不自动追加根参数。
Kimi 的用户级配置独立，并遵循 `KIMI_CODE_HOME`；未设置时使用
`~/.kimi-code/mcp.json`。项目级 stdio 配置还受客户端 workspace trust 约束，
CI 需按客户端文档显式信任工作区。Codex CLI 的用户级配置是
`~/.codex/config.toml` 的 TOML 表，安装器不写 TOML，Codex 继续使用插件
marketplace。

doctor 同时识别 OpenCode legacy `mcp.safe-edit` 与原生 V2
`mcp.servers.safe-edit`，并报告 `disabled`/`enabled: false` 状态；安装器保留仍受
官方支持的 legacy 写法以兼容旧客户端。VS Code 诊断还会读取用户级
`$COPILOT_HOME/mcp-config.json`（默认 `~/.copilot/mcp-config.json`）和项目根
`.mcp.json`，共享配置按路径聚合，不重复握手。skill 比较仅规范化 CRLF/LF，
输出的原始 SHA-256 不变；真实内容差异仍会报告漂移。

如果目标配置不是有效 JSON（例如含 JSONC 注释），安装器会拒绝重写并保持
原文件不变，`--dry-run` 也不例外；此时需手工合并 `safe-edit` 条目。
`--dry-run --json` 仅用于有效配置预览，输出也只包含 `safe-edit` 自己的条目，
不会回显其他 server 的密钥。

## 安装诊断（doctor）

`doctor` 报告包/模块版本、核心脚本 SHA-256、已知 MCP 配置、skill 副本哈希，
并发起一次真实 stdio 握手：

```bash
safe-edit-mcp doctor
safe-edit-mcp doctor --json
safe-edit-mcp doctor --json --skill-dir ~/.agents/skills/safe-edit
```

退出码：0 无漂移（warning 允许），1 发现版本/核心哈希/配置/握手漂移，
2 用法或内部错误。`--core-sha256` 只输出当前核心哈希，`--no-handshake`
跳过握手。

## MCP Workflow

MCP 无需加载 Skill。把所有相关文件放进一次 `safe_edit_stat` 调用；仅在运行时或
目标目录能力不确定时先调用 `safe_edit_preflight`。独立 CLI Skill 的检查流程如下：

```bash
python skills/safe-edit/safe_edit.py preflight --file foo.cpp --json
python skills/safe-edit/safe_edit.py stat --file foo.cpp --json
```

多个相关文件优先在一个进程内检查。请求可以是路径字符串或带编码选项的对象：

```json
{"files":["src/a.py",{"file":"src/b.py","encoding":"utf-8"}]}
```

```bash
python skills/safe-edit/safe_edit.py stat-many --request-stdin --json
```

如果 `python` 和 `py -3` 都不可用，应优先使用宿主提供的 Python
运行时绝对路径；仍无法执行时，在修改任何文件前停止。

MCP 的编辑、新建和明确删除统一使用 `safe_edit_transaction`。
独立 CLI Skill 按返回的 `editStrategy` 选择编辑工具：

| editStrategy | 含义 |
|---|---|
| `edit-tool` | 使用宿主提供的内置文件编辑工具即可（实际工具名称可能不同） |
| `safe-edit` | 必须用 safe-edit（非 UTF-8 编码、CR-only 或混合行尾等）；UTF-8 BOM 与纯 CRLF 可使用当前宿主内置编辑工具 |

如果回退策略是 `safe-edit`，后续对该文件的所有回退编辑都应使用 safe-edit。

### MCP 工作流硬规则

1. 相关文件一次批量 `safe_edit_stat`，缓存每个 `sha256`；需要同时读代码片段时在对象项加 `read: true`（一次返回片段与哈希并写入服务端会话缓存）。
2. 成功编辑或新建后直接复用返回的 `sha256`（会话缓存同步刷新）；省略 `expectedSha256` 仅限本服务已 `stat` 或写过的文件，未缓存须先 `stat`。删除成功返回 `removed: true`，不签发新哈希并驱逐对应缓存。
3. 单文件精确 `edit`（`expected_count: 1`、新鲜哈希、无 `autoMatch`/`fuzzy`）默认直写；多文件事务、`autoMatch`/`fuzzy`、多匹配或无上限正则、不确定行修改只做一次 `dryRun`。删除强制 `dryRun: true`（直删返回 `remove_preview_required`，零写入）。确认只发 `{"transactionId":"..."}`，不重传 files/options；放弃时只发 `{"cancelTransactionId":"..."}`，不会写入。
4. 同一请求不重复 preview；过期或已消费 token 均不复用。因 token 状态需要重试时重新 stat 并预演；编辑/新建确认成功后复用返回哈希，删除确认后对应缓存已驱逐。
5. compact diff 有事务总预算（240 行 / 32,000 字符），检查 `diffBudget`、`diffTruncatedBy`、`diffOmitted`；需要完整 diff 时只对指定文件设 `diff: true`。
6. 正常 stat 和 transaction 使用 `detail: "compact"` 精简成功结果，保留编辑哈希、预览 diff、`wouldRemove`/`removed`/`removedSha256` 和异常写入状态；错误始终完整返回。只用 transactionId 确认时会沿用预览的 detail；需要诊断或编码元数据时改用 `detail: "full"`（默认）。

| 场景 | 调用次数 |
|---|---|
| 普通单文件编辑（宿主 Read 已读代码） | 2：stat + transaction |
| 需要先看代码片段再编辑（`stat` `read: true`） | 2：stat(read) + transaction |
| 需要预演的修改 | 3：stat + dryRun + transactionId 确认 |
| 成功写入后的重复 stat | 0 |

## 基本用法

以下示例假设从源码仓库根目录运行；通过 pipx/uv 安装后，也可把
`python skills/safe-edit/safe_edit.py` 换成 `safe-edit`。Windows 上如果
`python` 不在 `PATH`，CLI 示例可改用 `py -3`。仓库根目录 `.mcp.json` 使用
`safe-edit-mcp --workspace-root .` 启动 MCP；运行前需按上文安装并确保命令在 `PATH` 中。

```bash
python skills/safe-edit/safe_edit.py preflight --json
python skills/safe-edit/safe_edit.py stat --file path/to/file --json
python skills/safe-edit/safe_edit.py stat-many --request-stdin --json
python skills/safe-edit/safe_edit.py transaction --request-stdin --json
python skills/safe-edit/safe_edit.py create --file path/to/new.txt --to-encoding utf-8 --to-line-ending lf --text-base64 B64
python skills/safe-edit/safe_edit.py remove-file --file path/to/obsolete.txt --workspace-root path/to/workspace --expected-sha256 SHA256
python skills/safe-edit/safe_edit.py convert --file path/to/file --to-encoding utf-8-bom --to-line-ending crlf --final-newline ensure
python skills/safe-edit/safe_edit.py edit --file path/to/file --old "foo" --new "bar" --expected-count 1
python skills/safe-edit/safe_edit.py edit --file path/to/file --old "foo" --new "bar" --auto-match --expected-count 1
python skills/safe-edit/safe_edit.py edit --file path/to/file --diff-input "------- SEARCH
foo
=======
bar
+++++++ REPLACE"
python skills/safe-edit/safe_edit.py regex --file path/to/file --pattern "foo\\d+" --replacement "bar" --expected-count 1
python skills/safe-edit/safe_edit.py insert --file path/to/file --line 10 --text "new line"
python skills/safe-edit/safe_edit.py prepend --file path/to/file --text-file header.txt
python skills/safe-edit/safe_edit.py append --file path/to/file --text-file footer.txt
python skills/safe-edit/safe_edit.py delete --file path/to/file --line 10
python skills/safe-edit/safe_edit.py replace-lines --file path/to/file --start 10 --end 20 --text-file block.txt
python skills/safe-edit/safe_edit.py replace-lines --file path/to/file --anchor-pattern "keyword" --offset-start +2 --offset-end +4 --text "new line"
python skills/safe-edit/safe_edit.py delete-lines --file path/to/file --start 10 --end 20
python skills/safe-edit/safe_edit.py edit --file path/to/file --old "foo" --new "bar" -i
python skills/safe-edit/safe_edit.py batch --file path/to/file --ops-file ops.json
```

## 受控新建文件

新文件不能先执行 `stat`。当任务确实需要新增源码、测试、配置或文档时，使用 `create`：

```bash
python skills/safe-edit/safe_edit.py create \
  --file path/to/new-file.txt \
  --to-encoding utf-8 \
  --to-line-ending lf \
  --text-base64 B64
```

`create` 的约束：

- 目标必须不存在，绝不隐式覆盖。
- 父目录必须已经存在，不会递归创建目录。
- 必须显式指定 `--to-encoding` 和 `--to-line-ending`。
- 支持 `--text`、`--text-file`、`--text-stdin`、`--text-base64`。
- 支持 `--dry-run --diff`，预览时不会落盘。
- 创建成功后直接复用结果中的 `sha256`；仅在没有返回哈希或结果不确定时重新 `stat`。

`create` 只用于任务成果文件，不用于临时脚本、补丁工具或为了绕过载荷传输规则而生成的中转文件。

## 受控删除文件

仅当用户明确要求删除文件时才执行。MCP 先 `stat`，再用一次 dry-run 预演；已缓存文件可省略哈希：

```json
{"dryRun": true, "files": [{"file": "path/to/obsolete.txt", "action": "remove"}]}
```

预演返回 `wouldRemove: true`（无 diff），目标保持不变；核对路径、当前哈希和大小后只发送返回的 `transactionId` 确认，直接发送 `remove`（`dryRun` 为 false 或省略）会被拒绝。删除仅接受普通文件，拒绝目录、符号链接和受信根目录之外的路径，也不允许文件系统根目录或用户主目录作为删除根；成功后返回 `removed: true` 和 `removedSha256`，原始 generation 在事务成功前可用于回滚。

独立 CLI 使用 `remove-file`。先运行 `stat --json` 取得当前 SHA-256，再把工作区根目录和哈希一并传入：

```bash
python skills/safe-edit/safe_edit.py stat --file path/to/obsolete.txt --json
python skills/safe-edit/safe_edit.py remove-file \
  --file path/to/obsolete.txt \
  --workspace-root path/to/workspace \
  --expected-sha256 SHA256 \
  --dry-run \
  --json
python skills/safe-edit/safe_edit.py remove-file \
  --file path/to/obsolete.txt \
  --workspace-root path/to/workspace \
  --expected-sha256 SHA256
```

安全约束：

- MCP 可在同一事务删除多个明确列出的文件；CLI `remove-file` 一次只删除一个。
- 拒绝目录、符号链接、通配符和递归删除。
- 文件内容或身份在检查后发生变化时拒绝删除。
- `--expected-sha256` 必须与当前文件内容一致。
- `--dry-run` 只报告 `wouldRemove`，不会删除文件。
- 不支持 `--follow-symlink`、`--backup`、`--diff` 或 `--interactive`。
- 删除仍受 `--max-bytes` 限制；大文件需要显式提高限制。

## 自动容错匹配

精确匹配失败时，使用 `--auto-match` 自动尝试宽松匹配策略：

```bash
# 自动尝试: exact → ignore-eol → ignore-indent → normalize-whitespace
python skills/safe-edit/safe_edit.py edit --file path/to/file --old "foo" --new "bar" --auto-match --expected-count 1
```

启用模糊匹配作为最后手段（相似度 ≥ 0.6）：

```bash
python skills/safe-edit/safe_edit.py edit --file path/to/file --old "foo" --new "bar" --auto-match --fuzzy --expected-count 1
```

模糊比较会忽略每行开头和结尾的空白、CRLF/LF/CR 差异，以及文件末尾是否有换行；行内空白仍然有意义，不会被折叠。

`--fuzzy-workers auto`（默认）只为解码后占用约 8 MiB 以上且计算量足够的 fuzzy 查找启用低优先级多进程，最多使用 4 个进程并预留 2 个逻辑核；低基数重复内容和普通文件保持串行。使用 `--fuzzy-workers 1` 可强制串行，`2`–`8` 可显式设置进程上限。

**关键安全约束**：自动容错在输出中报告使用的匹配级别（`matchStrategy` 字段），不会静默降级。

## 结构化 JSON 输出

`--json` 模式下，成功和失败都输出结构化 JSON：

```bash
# 成功时包含 matchStrategy
python skills/safe-edit/safe_edit.py edit --file path/to/file --old "foo" --new "bar" --auto-match --expected-count 1 --json

# 失败时输出错误类型、诊断和恢复建议
python skills/safe-edit/safe_edit.py edit --file path/to/file --old "missing" --new "bar" --json
```

错误类型包括：`match_not_found`、`match_ambiguous`、`match_count_mismatch`、`hash_mismatch`、`transaction_conflict`、`encoding_error`、`file_error`、`lock_error`、`validation_error`、`format_error`、`internal_error`、`unknown`。

stdout/stderr 契约：CLI 把 stdio 固定为 UTF-8——`--json` 结果行经 `sys.stdout.buffer` 以 UTF-8 字节写出（非 ASCII 内容不转义），仅当内容无法以 UTF-8 编码时整行退回 `ensure_ascii=True`；stderr 诊断同样为 UTF-8。宿主经 Git Bash、cmd 或管道捕获时按 UTF-8 解码即可，无需 `PYTHONIOENCODING`。

### Agent Recovery Protocol

匹配失败时，JSON 错误输出包含完整的恢复协议字段，供 Agent 自动决策。以下以结构化事务 prepare 阶段的失败为例：

```json
{
  "ok": false,
  "error": {
    "type": "match_not_found",
    "message": "old text was not found"
  },
  "failedFile": {"index": 1, "file": "src/a.py"},
  "failedOperation": {
    "index": 7,
    "op": "edit",
    "targetFragment": "expected source fragment"
  },
  "operationIndex": 7,
  "failureReason": "indentation_difference",
  "failureClass": "RETRYABLE",
  "rootCause": "indentation_difference",
  "closestMatch": {"line": 42, "similarity": 0.91},
  "recommendedAction": {"type": "retry", "confidence": 0.9},
  "retryStrategy": {"flags": ["--ignore-indent"], "alternativeFlags": ["--auto-match"], "argumentsPatch": {"autoMatch": true}},
  "phase": "prepare",
  "failureStage": "target",
  "writeAttempted": false,
  "statRequired": false
}
```

| 字段 | 说明 |
|------|------|
| `failedFile` | 事务内失败文件的 1-based 序号和路径 |
| `failedOperation` | 失败操作的 1-based 序号、操作类型和有上限的目标片段 |
| `failureReason` | 面向调用方的直接失败原因；匹配错误时等同于 `rootCause` |
| `failureClass` | `RETRYABLE`（可自动重试）、`RE_READ_REQUIRED`（需重新读取或对照附近片段修正目标）、`FATAL`（不可恢复）；匹配失败不再返回 `USER_INPUT` |
| `rootCause` | 根因分类：`indentation_difference`、`line_ending_difference`、`whitespace_difference`、`context_mismatch`、`count_mismatch`、`content_not_found`、`multiple_matches`、`similar_content_exists` |
| `closestMatch` | 最接近匹配的行号 `line` 和相似度 `similarity`（0.0–1.0）；有模糊候选的非重试类匹配失败时还附原文候选片段 `fragment`（上限 1000 字符，截断时附 `fragmentTruncated: true`，仅作定位参考） |
| `recommendedAction` | 推荐的恢复动作（`retry`、`re_read_file`、`re_stat_and_retry`、`stop`）及其置信度；`content_not_found` 和 `similar_content_exists` 返回 `re_read_file`，不再对匹配失败返回 `ask_user` |
| `retryStrategy` | 仅经真实等价匹配校验通过的 `RETRYABLE` 返回；`argumentsPatch` 是事务级参数，只能在所有 edit 均有 `expected_count` 时合并到一次 dry-run |
| `phase` / `failureStage` | 事务匹配失败时标识 prepare 阶段及 target/context_filter；后者再由 `contextField` 指出 before/after |
| `writeAttempted` | `false` 表示尚未进入写阶段 |
| `statRequired` | `false` 表示可复用原 `expectedSha256`，无需重新 stat |
| `contextField` / `contextFragment` | 上下文过滤失败时指出需要重新读取的上下文字段及有界片段 |
| `expectedCount` / `actualCount` | 计数不符时给出期望值与实际值；实际过多为 `multiple_matches`，实际不足为 `count_mismatch` |

`argumentsPatch` 可能放宽整个多文件事务。只有当每个 edit 都显式设置了
`expected_count` 时，才可复用原哈希把 patch 合并到 `dryRun: true` 请求；
检查预演后仅用返回的 `transactionId` 确认。缺少计数或预演不符合预期时应
重新读取，不能直接提交放宽后的请求。

只有对应补丁在失败操作实际面对的文本状态上按真实参数（含 `context_before`/`context_after`
与 `expected_count`）做等价匹配模拟能通过时，才会返回 `RETRYABLE` 与 `argumentsPatch`；
放宽后目标虽存在但上下文不匹配、命中次数不符，目标不是 `edit` 操作，或 `autoMatch`
已经失败过的，同样返回 `RE_READ_REQUIRED` 而不是重试建议。这类
`content_not_found` / `similar_content_exists` 失败返回 `re_read_file`；有模糊候选时还附
`closestMatch.fragment`（原文候选片段），供直接摘取核对无误的行修正 `old` 并复用原哈希
重试，无需先重新 stat 或向用户提问。注意 `fragment` 是定位上下文而非完整的 `old`
替代品：不要整段盲替目标；当 `fragmentTruncated: true`、片段未覆盖差异点或边界无法
确认时，先用 `safe_edit_stat(read: true)` 读取精确窗口再改。

### 过期哈希恢复

当 `stat`、`inspect`、`edit` 或 `transaction` 的 `expectedSha256` 与目标文件当前内容不一致时，错误类型为 `hash_mismatch`，并直接携带可用于重试的字段，无需重新运行 `stat`：

```json
{
  "ok": false,
  "error": {"type": "hash_mismatch", "message": "SHA-256 mismatch: ..."},
  "failureClass": "RETRYABLE",
  "rootCause": "stale_expected_sha256",
  "expectedSha256": "0000...",
  "actualSha256": "e49c...",
  "recommendedAction": {"type": "retry_with_actual_sha256", "confidence": 0.9},
  "retryStrategy": {"expectedSha256": "e49c..."}
}
```

`retryStrategy.expectedSha256` 就是文件当前的哈希，可直接作为下一次非删除请求的 `expectedSha256`。文件内容已经变化，重试前应重新核对编辑上下文。

事务 claim/install 的普通外部碰撞返回 `transaction_conflict`、`publishConflict: true`、
`RE_READ_REQUIRED` 与 `re_stat_and_retry`。若重验已明确是 SHA-256 不匹配，则仍返回
`hash_mismatch` 及其当前哈希/重试字段，即使同时带有 `publishConflict`，也不会被
通用事务冲突分类覆盖。

有两个安全例外：

- `remove-file` 哈希失效时仍返回 `actualSha256`，但不会返回 `retryStrategy`；必须重新读取并确认变化后的文件，再决定是否删除。
- `create` 目标已存在时返回现有文件的 `actualSha256`（若能安全计算），但不会自动建议改成 `edit`；必须先检查既有文件，避免把“创建新文件”升级成“修改已有文件”。

此外，`stat`/`edit` 目标不存在时会返回 `recommendedAction: {"type": "create_file_if_intended"}`。

## 上下文消歧

当 `--old` 出现多次时，用上下文文本过滤：

```bash
# 只替换 "target" 前面有 "middle" 的那次
python skills/safe-edit/safe_edit.py edit --file path/to/file --old "target" --new "replaced" \
  --context-before "middle" --expected-count 1

# 只替换 "target" 后面有 "suffix" 的那次
python skills/safe-edit/safe_edit.py edit --file path/to/file --old "target" --new "replaced" \
  --context-after "suffix" --expected-count 1
```

上下文匹配在匹配位置附近的窗口内搜索（不搜索整个文件），使用子串包含。

## SEARCH/REPLACE 输入格式

Agent 友好的 diff 格式，一个字符串包含所有编辑信息：

```bash
python skills/safe-edit/safe_edit.py edit --file path/to/file --diff-input "------- SEARCH
old text
=======
new text
+++++++ REPLACE"
```

支持多块编辑：

```bash
python skills/safe-edit/safe_edit.py edit --file path/to/file --diff-input "------- SEARCH
first_old
=======
first_new
+++++++ REPLACE
------- SEARCH
second_old
=======
second_new
+++++++ REPLACE"
```

也支持从文件读取：`--diff-input-file diff.txt`

标记格式灵活（3个以上 `-`/`<`/`=`/`+`/`>` 均可，不区分大小写）：
- 搜索开始：`------- SEARCH` / `<<< SEARCH`
- 分隔符：`=======` / `===`
- 替换结束：`+++++++ REPLACE` / `>>> REPLACE`

## 预览和防误操作

建议在风险较高的修改前使用：

```bash
python skills/safe-edit/safe_edit.py inspect --file src/main.cpp --json

python skills/safe-edit/safe_edit.py edit \
  --file src/main.cpp \
  --old "oldName" \
  --new "newName" \
  --expected-count 1 \
  --dry-run \
  --diff
```

`--expected-count` 不匹配时会失败并保持文件不变。默认情况下，没有找到匹配也会失败，避免静默 no-op。

## 显式转换和规范化

普通编辑默认保留原编码和行尾。只有明确需要规范化时才使用 `convert` 或后处理选项：

```bash
python skills/safe-edit/safe_edit.py convert --file a.cpp --to-encoding utf-8-bom
python skills/safe-edit/safe_edit.py convert --file a.cpp --to-line-ending crlf
python skills/safe-edit/safe_edit.py convert --file a.cpp --final-newline ensure
python skills/safe-edit/safe_edit.py convert --file a.cpp --trim-trailing-whitespace
```

这些后处理选项也可以和 `edit`、`regex`、`batch` 等写入命令组合，做到一次读写内完成内容修改和格式规范化。

## 锚点定位替换

使用 `--anchor-pattern` 替代绝对行号，防止文件变动后改错位置：

```bash
python skills/safe-edit/safe_edit.py replace-lines \
  --file a.cpp \
  --anchor-pattern "AcGePoint3d ptCenter" \
  --offset-start +2 \
  --offset-end +4 \
  --text "new line"
```

可选参数：
- `--anchor-occurrence N` - 当锚点匹配多处时指定第 N 个
- `--offset-start +N/-N` - 相对锚点的起始偏移
- `--offset-end +N/-N` - 相对锚点的结束偏移

同一 `batch` 中若全部操作都是绝对行号操作（`insert`、`delete`、`delete-lines`
和不带 `anchor_pattern` 的 `replace-lines`），行号统一按批处理输入文件解析，
可以直接复用同一次读取得到的行号；混合批次仍按顺序逐条生效，前面的操作改变行数
时后面的行号必须计入偏移，或改用 `anchor_pattern`。

## 可控空白匹配

放宽匹配条件，但保持行为可控：

```bash
python skills/safe-edit/safe_edit.py edit --file a.cpp --old "    foo" --new "bar" --ignore-indent
python skills/safe-edit/safe_edit.py edit --file a.cpp --old "foo\r\nbar" --new "baz" --ignore-eol
python skills/safe-edit/safe_edit.py edit --file a.cpp --old "foo   bar" --new "baz" --normalize-whitespace
```

**原则**：只影响匹配，不影响替换内容。

## 交互确认

类似 `git add -p` 的交互模式：

```bash
python skills/safe-edit/safe_edit.py edit --file a.cpp --old "foo" --new "bar" -i
```

提示选项：
- `y` - 应用此修改
- `n` - 跳过此修改
- `a` - 应用全部剩余修改
- `q` - 退出
- `?` - 显示帮助

## 匹配失败诊断

```bash
python skills/safe-edit/safe_edit.py edit --file a.cpp --old "    foo" --new "bar" --explain-match-failure
```

输出：
```
Closest match found at line 284:
EXPECTED:
[SP][SP][SP][SP]foo
ACTUAL:
[TAB]foo
Differences:
- indentation uses tabs instead of spaces
```

## 安全载荷传输与跨平台传参

PowerShell、Windows 原生命令行和 MSYS2 都可能在 Python 收到参数前改写引号、反斜杠或路径形态。此时即使 safe-edit 报告成功，也只能证明“实际收到的载荷”被安全写入，不能证明它仍与调用者的原始文本一致。

推荐顺序：

1. 插件工具可用时，直接调用 `safe_edit_stat` 和 `safe_edit_transaction`，传入原始结构化字符串。
2. CLI 回退且执行工具提供原生 stdin 时，使用 `--ops-stdin`、`--diff-input-stdin` 或 `--text-stdin`。
3. 载荷文件已经存在时，使用 `--ops-file`、`--old-file`、`--new-file` 或 `--text-file`。
4. 没有原生 stdin 或现有载荷文件时，使用 URL-safe UTF-8 Base64。
5. 仅对短且不含 shell 敏感字符的内容使用字面 `--old`、`--new`、`--text`。

### Stdin 方式

一个 stdin 流只能供一个 `--*-stdin` 参数读取。只有一个文本字段时可以直接使用：

```bash
python skills/safe-edit/safe_edit.py replace-lines --file a.cpp --start 10 --end 20 --text-stdin
python skills/safe-edit/safe_edit.py edit --file a.cpp --diff-input-stdin
```

精确替换同时需要 `old` 和 `new`，应把整个操作封装为 JSON，交给：

```bash
python skills/safe-edit/safe_edit.py batch --file a.cpp --ops-stdin
```

JSON 示例：

```json
[
  {
    "op": "edit",
    "old": "frozenset({\"old\", \"%\"})",
    "new": "frozenset({\"new\", \"!\"})",
    "expected_count": 1
  }
]
```

应优先通过执行工具的 stdin 字段传入 JSON，而不是把源码先放进 PowerShell here-string。若载荷已经存在于文件中，也可通过管道读取；这不用于绕过载荷文件本身的创建规则：

```powershell
Get-Content -Raw ops.json | py -3 skills/safe-edit/safe_edit.py batch --file a.cpp --ops-stdin
```

```bash
cat ops.json | python3 skills/safe-edit/safe_edit.py batch --file a.cpp --ops-stdin
```

### Base64 方式

所有 Base64 参数都将解码为严格 UTF-8。支持标准 Base64 和 URL-safe Base64，也支持省略末尾 `=`；Windows/MSYS2 下推荐无填充的 URL-safe 形式。

```bash
python skills/safe-edit/safe_edit.py batch --file a.cpp --ops-base64 B64
python skills/safe-edit/safe_edit.py edit --file a.cpp --diff-input-base64 B64
python skills/safe-edit/safe_edit.py replace-lines --file a.cpp --start 10 --end 20 --text-base64 B64
python skills/safe-edit/safe_edit.py edit --file a.cpp --old-base64 OLD_B64 --new-base64 NEW_B64 --expected-count 1
```

字段级入口包括：

- `--old-base64` / `--new-base64`
- `--pattern-base64` / `--replacement-base64`
- `--text-base64`
- `--diff-input-base64`
- `--ops-base64`

### 文件方式

`--*-file` 适合已经存在的 UTF-8 载荷文件：

```bash
python skills/safe-edit/safe_edit.py edit --file a.cpp --old-file old.txt --new-file new.txt
python skills/safe-edit/safe_edit.py insert --file a.cpp --line 5 --text-file block.txt
```

不要为了使用文件参数而通过 shell 重定向或临时脚本创建载荷文件。参数文件默认按 UTF-8 读取；需要时使用 `--arg-encoding` 覆盖。

## 多行内容

多行、超过 100 个字符，或包含 `"`、`'`、`%`、`!`、反引号、反斜杠等字符时，优先直接通过 `safe_edit_transaction` 传递原始结构化正文。只有 CLI 回退才使用 `batch --ops-stdin`；无原生 stdin 时再使用 `batch --ops-base64`。完成后仍应重新读取，并按文件类型执行编译或测试。

## 正则替换

`edit` 永远是字面量替换；只有 `regex` 命令会启用正则。

```bash
python skills/safe-edit/safe_edit.py regex \
  --file package.toml \
  --pattern 'version = "[^"]+"' \
  --replacement 'version = "1.2.3"' \
  --expected-count 1
```

支持的 flag：`i`、`m`、`s`、`x`、`a`。如果 replacement 中的 `\1` 等内容不应被当作反向引用解释，使用 `--literal-replacement`。

## Batch JSON

多步编辑可以一次读、一次变换、一次原子写：

```json
[
  {"op": "edit", "old": "foo", "new": "bar", "expected_count": 1},
  {"op": "regex", "pattern": "version = \"[^\"]+\"", "replacement": "version = \"1.2.3\"", "expected_count": 1},
  {"op": "prepend", "text_file": "header.txt"},
  {"op": "replace-lines", "start": 10, "end": 12, "text_file": "block.txt"},
  {"op": "append", "text": "done"},
  {"op": "delete-lines", "start": 30, "end": 35}
]
```

执行：

```bash
# 原生 stdin
python skills/safe-edit/safe_edit.py batch --file path/to/file --ops-stdin

# URL-safe UTF-8 Base64
python skills/safe-edit/safe_edit.py batch --file path/to/file --ops-base64 B64

# 已存在的 JSON 文件
python skills/safe-edit/safe_edit.py batch --file path/to/file --ops-file ops.json
```

`*_file` 相对路径会按 `ops.json` 所在目录解析。

## 结构化多文件事务

`transaction` 用一个 JSON 对象承载文件路径、正文、编码、行尾和编辑操作，
避免每个文本字段分别做 shell 转义或 Base64。所有新调用（包括单文件）统一使用
`files` 清单：

```json
{"files": [{"file": "src/new.py", "action": "create", "text": "print('ok')\n", "encoding": "utf-8", "lineEnding": "lf"}]}
```

旧版顶层单文件 shorthand 仍在运行时保持兼容，但不再加入对外 schema，以减少
固定上下文。多文件请求在同一清单中列出各文件：

```json
{
  "files": [
    {
      "file": "src/index.py",
      "action": "edit",
      "expectedSha256": "stat 返回的 SHA-256",
      "operations": [
        {"op": "edit", "old": "from .old import x", "new": "from .new import x", "expected_count": 1}
      ]
    },
    {
      "file": "src/new.py",
      "action": "create",
      "text": "def x():\n    return 1\n",
      "encoding": "utf-8",
      "lineEnding": "lf"
    }
  ]
}
```

优先通过宿主的结构化工具参数或原生 stdin 传入：

```bash
python skills/safe-edit/safe_edit.py transaction --request-stdin --dry-run --json
python skills/safe-edit/safe_edit.py transaction --request-stdin --json
```

没有原生 stdin 时，官方 fallback 顺序为：已存在的 JSON 文件
（`--request-file`），然后 URL-safe UTF-8 Base64
（`--request-base64`）。已有文件必须提供本轮 `stat` 或 `stat-many` 返回的
`expectedSha256`；新文件仍拒绝覆盖并要求显式 `encoding` 和
`lineEnding`。

事务先生成不可变 prepared plan；提交阶段取得协作锁后统一重验 canonical path、
parent/target identity 和输入哈希，再直接写入计划字节，不重跑解码、匹配或编辑计算。
结构化 MCP 优先缓存该计划；超过 prepared 保留阈值时才缓存有界 JSON 请求并在
确认时重新 prepare。dry-run 未显式设置 `diff` 时返回精简 diff：单文件最多 80 行、12,000 字符；
整个 transaction 的 compact diff 另受 240 行、32,000 字符总预算约束，超限时
通过 `diffBudget`、`diffTruncatedBy`、`diffOmitted` 显式标记。超限的变更
窗口按 `-` / `+` 直接抽样展示，省略部分用 `[removed lines omitted]` /
`[added lines omitted]` 标记。显式
`diff: true` 的文件在 `structuredContent` 中返回完整 diff，不消耗 compact
总预算。工具结果超过 256 KiB 时，文本兼容 `content` 保留关键错误/恢复字段、
按预算截断的 stat 文件哈希摘要（对 `read: true` 结果还会在 240 KiB 预览预算内
尽量保留各文件片段并附 `readWindow`，放不下的片段在兼容文本中标记
`contentOmittedByBudget: true`，`structuredContent` 不受影响），以及受事务预算
约束的 compact diff 和截断标记。
默认 `detail: "full"` 的 `structuredContent` 是完整结果；显式使用
`detail: "compact"` 时，`content` 与 `structuredContent` 均为精简成功结果
（`read: true` 项会保留 `content`、`readWindow`、`encoding`、`lineEnding` 等编辑所需字段），
错误响应不受影响，调用方可先审查再确认。

每个输出先在已 pin 的父目录内写入随机隐藏 sibling stage，完成全部字节写入、文件
`fsync` 和内容复验后才进入发布步骤。编辑已有文件时，事务先用 no-replace 操作把
当前 basename claim 到随机 quarantine，复验 identity、SHA-256、mode、size 和
mtime，再用 no-replace 操作把完整 stage 安装为目标 basename；创建文件只会安装
已经完整复验的 stage。删除操作只 claim 并复验原始 generation，不安装 stage；目标 basename 随后缺失。所有编辑和删除的原始 quarantine 会保留到全部 planned mutation 完成复验，且全部 pinned 父目录通过最终 validation sweep。两个 no-replace 步骤之间，编辑目标 basename 可能短暂不存在。

rollback 对编辑和新建先 claim 并验证事务输出，再恢复原始 generation 或删除本事务创建的文件；删除回滚仅在目标 basename 仍缺失时 no-replace 恢复原始 generation。它不会覆盖已经出现的未知或外部目标。Linux 需要 `renameat2(RENAME_NOREPLACE)`，
macOS 需要 `renameatx_np(RENAME_EXCL)`，Windows 使用不允许覆盖的
`MoveFileExW`。平台或文件系统缺少所需 primitive 时会安全失败，而不会退回到
可能覆盖其它 generation 的实现。

对每个将要写入的文件，内存 journal entry（不是持久化 WAL）会在该文件首次 staging
syscall 前创建。它预分配随机 stage 和 rollback-quarantine basename；编辑操作还会
预分配 original-quarantine basename。每个可能改变文件或目录状态的 syscall 前，
journal 先进入对应的 `ATTEMPT_*` phase。调用结果不明、捕获到进程内 control-flow
exception 或后续复验失败时，恢复逻辑会重新探测相关端点，按 marker 盘点 stage、
target 和 quarantine，并按相反顺序回滚已确认写入。只有观测到的 generation 经
identity、SHA-256、mode、size 和 mtime 证明归属后，恢复逻辑才会尝试清理或恢复；
下述同权限竞态边界仍适用。

全部 planned mutation 完成 post-install 复验，且全部 pinned 父目录通过最终
validation sweep 后，原始 quarantine 才进入 `ATTEMPT_FINALIZE` 清理并同步父目录。
提交成功时的清理或目录同步问题会出现在 `cleanupWarnings`。如果 finalization 中断，
已删除、被替换或状态不明的原始 generation 不会被误报为已回滚；状态字段和
`rollbackErrors` 会按实际盘点结果报告 partial/uncertain outcome。

如果 publish、盘点、rollback 或 finalization 的结果无法证明，safe-edit 会优先保留
stage/quarantine，不会有意删除未经验证或 unknown 的对象。错误结果中凡涉及 recovery
artifact 的 `rollbackErrors` 条目都使用固定 label：`artifact basename=...; pinned
parent identity=(device=..., inode=..., file_type=...); best-effort path=...`。恢复以 pinned
parent 和 basename 为准；path 仅供定位，父目录被重新绑定后可能已过时。`written`、
`rolledBack`、`partialWrite` 和 `rollbackConflict` 用于判断真实结果。

每个预演编辑或新建返回计划值 `resultSha256`；成功落盘或无字节变化时返回当前 `sha256`。删除预演返回 `wouldRemove`，确认后返回 `removed` 和 `removedSha256`，不返回新 `sha256`；compact 与 full 一致保留这些删除字段，compact 预览不附原文件 `sha256`。字面编辑中 `old` 与 `new` 完全相同时，操作结果为
`skipped: true`、`reason: old_equals_new`。返回的 `atomicity` 为
`prevalidated-with-rollback`，`crashAtomic` 为 `false`；事务不保证进程崩溃、
断电、跨文件系统或跨文件的全局原子提交。

## 编码注意事项

自动检测先处理 BOM、UTF-16 NUL 模式和 UTF-8，再对 GBK、Big5、Shift-JIS、EUC-KR 做严格解码与文本特征评分。只有最佳候选具有明确优势时才自动接受；否则返回 `encoding_error`、`suggestedEncodings` 和 `specify_input_encoding` 建议。纯 ASCII 文件会被视为 UTF-8；如果它属于非 UTF-8 项目，并且本次要插入非 ASCII 字符，请显式指定：

```bash
python skills/safe-edit/safe_edit.py edit --encoding gbk --file a.cpp --old "name" --new "中文"
python skills/safe-edit/safe_edit.py edit --encoding shift-jis --file a.cpp --old "name" --new "日本語"
python skills/safe-edit/safe_edit.py edit --encoding big5 --file a.cpp --old "name" --new "繁體"
```

## 测试

```bash
python -m py_compile skills/safe-edit/safe_edit.py
python -m unittest discover -s tests -v
```

GitHub Actions 在 Windows、Linux、macOS 上分别运行 Python 3.9 与最新 Python，共 6 个组合；每个组合都会执行源码编译、完整测试、安装包、installed import、CLI preflight 和 stdio MCP initialize handshake，性能 smoke 仅在 3 个最新 Python 组合运行。

## 常用选项

| 选项 | 说明 |
| --- | --- |
| `safe_edit_preflight` | 常驻结构化工具：检查运行时、临时目录、锁和目标目录能力 |
| `safe_edit_stat` | 常驻结构化工具：批量检查文件并返回 SHA-256，可选 `read: true` 同快照返回有界片段并填充会话缓存 |
| `safe_edit_transaction` | 自包含编辑、新建和受控删除；已缓存文件可省略 `expectedSha256`，无需 Skill |
| `preflight` | CLI 回退：检查运行时、载荷传输、临时目录、锁和目标目录能力 |
| `stat-many` | 在一个进程内检查多个文件并返回逐文件摘要和 SHA-256；单项访问/解码错误与其他成功结果共存 |
| `transaction` | 结构化多文件预演、写入和失败回滚 |
| `create` | 受控创建不存在的任务成果文件；要求显式编码和行尾 |
| `remove-file` | 受控删除一个明确指定的普通文件；要求工作区根目录和 SHA-256 |
| `--workspace-root DIR` | CLI `remove-file` 的路径边界；MCP 启动时的受信删除根目录，可重复配置 |
| `--expected-sha256 HASH` | 要求当前文件 SHA-256 与 `stat` 输出一致 |
| `--request-stdin` / `--request-file PATH` / `--request-base64 B64` | 读取 `stat-many` 或 transaction JSON |
| `--encoding` | 指定输入解码，默认 `auto`；输出编码由 `--to-encoding` 控制 |
| `--to-encoding` | 指定输出编码，默认 `preserve` |
| `--to-line-ending` | 指定输出行尾，支持 `preserve`、`lf`、`crlf`、`cr` |
| `--final-newline` | 控制最终换行，支持 `preserve`、`ensure`、`strip` |
| `--trim-trailing-whitespace` | 清理每行末尾的空格和 tab |
| `--expected-count N` | 要求匹配次数恰好为 `N` |
| `--first` | 只替换第一个匹配 |
| `--count N` | 正则替换数量限制，`0` 表示全部 |
| `--no-op-ok` | 允许没有匹配 |
| `-i, --interactive` | 交互确认，y/n/a/q/? |
| `--explain-match-failure` | 匹配失败时显示诊断 |
| `--auto-match` | 自动容错匹配（exact → ignore-eol → ignore-indent → normalize-whitespace） |
| `--auto-eol-match` / `--no-auto-eol-match` | 开启或关闭基于目标文件行尾的多行兼容匹配；transaction 默认开启 |
| `--fuzzy` | 启用模糊匹配（需配合 `--auto-match`，相似度 ≥ 0.6；忽略逐行首尾空白、行尾格式和最终换行） |
| `--fuzzy-workers auto\|N` | fuzzy 进程上限；默认 `auto`，`1` 强制串行，`N` 为 2–8 |
| `--context-before T` | 匹配位置前面必须包含的文本 |
| `--context-after T` | 匹配位置后面必须包含的文本 |
| `--diff-input TEXT` | SEARCH/REPLACE 格式输入 |
| `--diff-input-file PATH` | 从文件读取 SEARCH/REPLACE 格式 |
| `--diff-input-stdin` | 从 stdin 读取 SEARCH/REPLACE 格式 |
| `--diff-input-base64 B64` | 从 Base64 UTF-8 读取 SEARCH/REPLACE 格式 |
| `--old-base64 B64` / `--new-base64 B64` | Base64 UTF-8 字面替换载荷 |
| `--pattern-base64 B64` / `--replacement-base64 B64` | Base64 UTF-8 正则载荷 |
| `--text-base64 B64` | Base64 UTF-8 插入或行替换载荷 |
| `--ops-stdin` / `--ops-base64 B64` | 从 stdin 或 Base64 UTF-8 读取 batch JSON |
| `--anchor-pattern` | 锚点定位模式 |
| `--offset-start` | 起始偏移（如 +2、-1） |
| `--offset-end` | 结束偏移 |
| `--anchor-occurrence` | 消除锚点歧义 |
| `--ignore-indent` | 匹配时忽略缩进 |
| `--ignore-eol` | 匹配时忽略行尾 |
| `--normalize-whitespace` | 连续空白视为相同 |
| `--param-encoding` | `--arg-encoding` 别名 |
| `--input-encoding` | `--arg-encoding` 别名 |
| `--dry-run` | 只验证和预览，不写入 |
| `--force-write` | 即使输出字节相同也强制写入 |
| `--diff --context N` | 输出 unified diff |
| `--backup` | 写入前创建时间戳备份 |
| `--backup-dir DIR` | 把备份放到指定目录 |
| `--backup-suffix SUFFIX` | 自定义备份后缀，支持 `{timestamp}` |
| `--json` | 输出机器可读状态（成功和失败均输出 JSON） |
| `--follow-symlink` | 编辑符号链接目标 |
| `--max-bytes N` | 覆盖默认 50 MiB 文件大小限制 |
| `--lock-timeout N` | 等待 safe-edit 协作锁，默认 10 秒 |
| `--lock-stale-seconds N` | 删除超过 `N` 秒的 stale safe-edit 锁 |
| `--no-lock` | 跳过协作锁 |

## 边界

- 不适合二进制文件和复杂结构化文件格式。
- 事务的 no-replace publish 与 generation 复验会在普通并发写者修改目标 basename 时安全冲突，并保留无法证明归属的外部对象；协作锁只保证遵守同一锁协议的参与者互斥。
- POSIX 没有可移植的 unlink-by-inode CAS。随机内部 `.txn` 名称的清理不承诺抵御拥有相同目录写权限的 deliberate name hijack；不确定时选择保留 artifact 并报告恢复信息。
- 无法阻止通过已经打开的可写文件描述符修改 generation，也无法阻止经其它 hardlink 路径修改同一 inode；原子替换通常会生成新文件对象，不保证保留硬链接关系。
- 直接单文件 `edit`/`batch` 的 atomic replace 依赖协作锁，并不是严格的 basename CAS。需要最强并发检查与冲突安全回滚时应使用 `transaction` / `safe_edit_transaction`。
- 直接单文件写入若在目标目录外 staging 后遇到跨卷替换，会返回错误并保留原文件，不会用非原子复制覆盖目标；应让目标目录可写或改用同卷临时目录。
- 仅尽力保留普通权限位，不完整保留 ACL、扩展属性或创建时间。
- 多文件事务使用冲突安全的 best-effort rollback，并通过状态字段报告部分写入；`crashAtomic` 为 `false`，不保证进程崩溃、断电或跨文件系统时的全局原子性。
- v2 进程以全生命周期 kernel stripe 保证新版之间互斥；legacy marker 保留旧 namespace，但与 v1 混跑仍有旧协议无法消除的窄竞态窗口。
- Windows 锁依赖用户私有 TEMP 目录的 ACL；弱 ACL 或共享 TEMP 是已知安全边界。
- Windows 上无法像 Unix 一样 fsync 目录，因此断电级别保证受平台限制。

## 许可证

[MITNC-1.0](LICENSE)
