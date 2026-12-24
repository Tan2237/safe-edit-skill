# Protocol and transaction internals

Read this file when you need to reason about prepared plans, locking, rollback,
MCP limits, or error envelopes. It does not replace the hard rules in
`SKILL.md`.

## MCP boundary

- A JSON-RPC wire request is at most 64 MiB. `maxBytes` is a per-file
  input/output limit, defaulting to 50 MiB and capped at 128 MiB.
- Transaction input and output each total at most 128 MiB; a prepared plan
  retains at most 160 MiB. A call has at most 128 files, 256 operations per
  file, 1,024 operations total, and 128 JSON nesting levels.
- The advertised transaction schema uses `files` for every edit and create.
  Legacy top-level single-file shorthand remains accepted at runtime but is
  intentionally omitted from the schema to reduce fixed context.
- The current stable protocol is `2025-11-25`; the server also supports
  `2025-06-18` and `2024-11-05`, but not the transitional `2025-03-26` batch
  protocol.
- Invalid fields, types, hashes, limits, or execution state for a recognized
  tool return a normal `tools/call` result with `isError: true`. Malformed
  JSON-RPC envelopes, invalid request IDs, unknown tool names, and non-object
  `params` or `arguments` return JSON-RPC errors.
- Every structured result includes a random per-process `serverInstanceId`.
  Confirmation tokens bind their issuer instance. A token routed to another MCP
  process returns `failureReason: transaction_server_instance_mismatch` with
  `transactionIdConsumed: false`; run a new dry-run in that session.
- Unexpected recognized-tool failures return `incidentId`, `failureStage`,
  `writeAttempted`, `written`, `partialWrite`, `outcomeUncertain`,
  `transactionIdConsumed`, `statRequired`, and `recommendedAction`. When
  `statRequired` is true, stat every target before retrying. When
  `transactionIdConsumed` is true, never reuse that token.

## Stat read windows and budgets

`safe_edit_stat` (and CLI `stat-many` payload items) accepts `read: true` on
object file items to return a text window plus `sha256` computed from the exact
same file read snapshot. Pure string path entries always mean `read: false`.
Pass one entry per file in `files` (canonical paths must be distinct); duplicate
entries are rejected by the MCP server with `validation_error` naming both
indices (`files[i]` and the earlier `files[j]`). For multiple disjoint windows
of one file, merge them into one wider range or issue separate `safe_edit_stat`
calls. Window options require `read: true`:

- `startLine` and `endLine` (positive integers, 1-based inclusive): must appear
together with `startLine <= endLine`; mutually exclusive with `aroundPattern`.
- `aroundPattern` (non-empty single-line literal substring, never regex): anchors
the window on its first matching line; optional `contextLines` (non-negative
integer, default 40) sets lines above/below. Requires `read: true` and forbids
`startLine`/`endLine`.

`content` keeps each line's original EOL (CRLF/LF/CR) without line-number
prefixes. Untruncated lines and fragments not crossing a truncation point can be
copied directly as `edit.old`. Budgets (all measured in Python characters):

- Per-line body limit: `2000` characters (excludes EOL). Longer bodies are cut to
  the first 2000 characters with their complete original EOL appended; no marker
  text is injected and CRLF is never split. Truncated lines (and text crossing
  their cut point) must never be used as `old`; they are flagged by
  `hasTruncatedLines: true`.
- Single-file cap: 250 lines and 16,384 characters by default; 500 lines and
  32,768 characters when explicit `startLine`/`endLine` are given. Capped output
  sets `truncatedByLimit: true` and provides `nextStartLine` for continuation.
- Total batch budget: 49,152 characters (48 KiB). Windows are capped per file
  first to compute `demand[i]`, then:
  - Only non-empty normal windows with `demand > 0` compete for budget; empty
    windows and NUL-omitted windows get `alloc = 0` without budget flags.
  - Up to 24 eligible files use Water-filling over the 49,152 character budget.
  - More than 24 eligible files use Min-Guarantee + Water-filling: first 24
    eligible files get `min(demand, 2048)`, then remaining budget (including
    unused guarantee surplus) is Water-filled over unsatisfied eligible files.
  - Allocation cuts only on whole-line boundaries. A non-empty normal window
    whose allocation fits zero complete lines (zero quota or a tiny positive
    quota smaller than its first line) returns no `content` and sets
    `contentOmittedByBudget: true` plus `truncatedByBudget: true` (case C1).

`readWindow` is always present on `read: true` items and always has `startLine`,
`requestedEndLine`, `totalLines`, and `hasTruncatedLines`; `endLine` is present
only when non-empty `content` is returned. Window outcome classes:

| Case | Condition | Fields and `content` |
|---|---|---|
| A | Non-empty normal window with budgeted content | `endLine`, plus `nextStartLine` when more window lines remain; `truncatedByBudget` / `truncatedByLimit` / `matchLine` / `matchCount` when applicable; `content` non-empty |
| B1 | Empty window: `lineCount == 0` or `startLine > lineCount` | `startLine` (never pulled down), `requestedEndLine = startLine - 1`, `hasTruncatedLines: false`; `content: ""`; no `endLine`/`nextStartLine` |
| B2 | `aroundPattern` has zero matches | `startLine: 1`, `requestedEndLine: 0`, `patternNotFound: true`, `matchCount: 0`, `hasTruncatedLines: false`; `content: ""` |
| C1 | Non-empty normal window with zero budgeted complete lines | `startLine`, `requestedEndLine = E`, `truncatedByBudget: true`, `hasTruncatedLines: false`, no `endLine`/`nextStartLine`; `content` omitted, `contentOmittedByBudget: true` |
| C2 | Non-empty window containing NUL in its window lines | `startLine`, `requestedEndLine = E`, `omittedReason: "nul-bytes"`, `hasTruncatedLines: false`; `content` omitted; `contentOmittedByBudget` is not set |

B1/B2 are classified before NUL checks, and NUL outside the returned window does
not trigger C2. Budget-omitted or NUL-omitted items still return valid `sha256`.
`detail: "compact"` keeps `file`, `sha256`, `editStrategy`, `encoding`,
`lineEnding`, `lineCount`, `readWindow`, `content` (when present), and
`contentOmittedByBudget` (when present) on read items, and keeps the three legacy
fields on non-read items. When a result exceeds 256 KiB, the compatibility `content`
text uses a bounded read preview that keeps per-file hashes and `readWindow`
within a 240 KiB budget and marks preview-level budget omissions.

## Session hash cache

The long-lived stdio MCP server keeps an in-memory bounded `OrderedDict` (max
1024 entries, oldest evicted) mapping normalized absolute path keys
(`normcase` of `abspath`, or `realpath` when `followSymlink: true`) to the
latest trusted `sha256`:

- Populated by every successful `safe_edit_stat` (with or without `read`, in
  either `detail` mode) and refreshed after every successful non-dry-run
  transaction (including `transactionId` confirmations and `create` writes)
  from core-verified file hashes under both the canonical target path key and
  the request key used for lookup (for example a parent-directory symlink alias
  when `followSymlink` is false). Host `Read` tools never touch it.
- Consumed for `edit`/`batch` file items that omit `expectedSha256`. An explicit
  `expectedSha256` always wins and is never overwritten by cache. Invalid items
  are skipped by the materializer so standard validation still returns
  `validation_error`.
- Cache miss for any omitted-hash edit item rejects the whole call before core
  execution with `ToolExecutionError` (`failureReason: "hash_guard_required"`,
  `failureClass: "RE_READ_REQUIRED"`, `statRequired: true`, `written: false`,
  `missingSha256Files`, `recommendedAction.type: "run_safe_edit_stat"`). This is
  not blind anchor-only writing; injected hashes are still checked against full
  file SHA-256 during prepare and commit.
- `dryRun` materializes `expectedSha256` into the cached request/prepared plan
  before issuing `transactionId`, so token-only confirmation never depends on
  the session cache afterwards. The result reports `sessionCacheUsed: true`
  (also in compact mode) when implicit cache hashes were used.

Cache retention and eviction on failures follow the write outcome:

- Preserved unchanged: validation errors (`validation_error`), `hash_guard_required`,
  token lookup/cancel errors, `dryRun` preview failures, and confirmed no-write
  `SafeEditError`s (`_transaction_written` and `_transaction_partial_write` both
  false, including prepare-stage `hash_mismatch` and match failures). Cache is
  never advanced using `hash_mismatch`'s `actualSha256`; stale cached hashes keep
  failing closed with `hash_mismatch` until a fresh `stat` or explicit hash.
- Evicted for affected target and request path keys: commit-stage errors where
  `_write_state_from_core_error` is `True` or `None` (partial/uncertain writes,
  lock/parent-pin failures without write markers), and unexpected internal
  errors with `write_attempted` not false.
- Result serialization failure (`failureStage: "result_serialization"`) or
  error formatting failure (`failureStage: "error_serialization"`) after
  execution evicts the target and request cache keys (passed internally on the
  exception even after a `transactionId` pending entry was consumed) and clears
  the whole cache when target keys cannot be determined. This prevents a client
  that received an error for a committed `append` from retrying with the new
  cached hash and appending twice.

## Prepared plans

- Both structured and CLI paths build an immutable prepared plan before commit.
- A successful dry-run may return a single-use `transactionId` valid for up to
  10 minutes. Admission is bounded to 32 tokens, 128 MiB total, and 64 MiB per
  token; a full cache rejects rather than evicting an unexpired token. Send only
  `cancelTransactionId` to release an abandoned preview without writing.
- Confirmation acquires cooperative locks in stable order, then jointly
  revalidates canonical paths, parent/target identities, and input hashes.
- A retained prepared plan does not repeat decoding or matching. Plans above
  16 MiB of prepared output use bounded JSON fallback storage and are prepared
  again at confirmation.
- Full diffs remain in `structuredContent`. Above 256 KiB, compatibility
  `content` retains bounded error/recovery fields, bounded stat file hashes,
  transaction-budgeted compact diffs, and truncation markers.
- `detail: "compact"` projects successful stat and transaction results down to
  editing guards, preview review fields, and abnormal write states in both
  response channels. Errors remain full. Token-only confirmation retains the
  preview's detail setting; `detail: "full"` is the compatible default.

## Staging and rollback

- Each output is written to a random hidden sibling stage under its pinned
  parent, completely written, file-fsynced, and verified.
- An edit no-replace claims the current basename into a random quarantine,
  verifies identity, SHA-256, mode, size, and mtime, then no-replace installs the
  complete stage. A create only installs a complete verified stage.
- The target basename can be briefly absent between the two no-replace
  operations.
- Rollback claims the transaction output into another quarantine, verifies that
  generation, and only then restores the original or removes an owned create.
  It never overwrites an unknown or external target.
- Rollback requires Linux `renameat2(RENAME_NOREPLACE)`, macOS
  `renameatx_np(RENAME_EXCL)`, or non-replacing Windows `MoveFileExW`, plus
  filesystem support. Missing primitives fail closed.
- An in-memory journal entry is created before the first staging syscall for
  each file. It advances through `ATTEMPT_*` phases before state-changing
  syscalls. Recovery probes endpoints and rolls proven mutations back in reverse
  order.
- Original quarantines enter `ATTEMPT_FINALIZE` only after all planned mutations
  and the final parent validation sweep succeed. Cleanup problems appear in
  `cleanupWarnings`.
- Inspect `written`, `rolledBack`, `partialWrite`, `rollbackConflict`,
  `publishConflict`, and `rollbackErrors` for the real result. Ordinary
  claim/install collisions are `transaction_conflict`; confirmed SHA-256
  mismatches retain `hash_mismatch` diagnostics. `crashAtomic` is `false`: no multi-file
  commit is guaranteed across process crashes, power loss, or filesystems.
- Recovery retains stage and quarantine artifacts when ownership cannot be
  proven. An artifact label uses the fixed format
  `artifact basename=...; pinned parent identity=(device=..., inode=...,
  file_type=...); best-effort path=...`.

## Concurrency boundaries

- No-replace publication and generation verification conflict safely with
  ordinary concurrent target-basename writers.
- They do not promise isolation from deliberate same-permission hijacking of
  random internal transaction names, mutation through an already-open writable
  descriptor, or mutation through another hardlink.
- POSIX has no portable unlink-by-inode CAS, so uncertain internal-name cleanup
  must retain and report the artifact.
- Direct single-file atomic replacement uses cooperative locking, not strict
  basename CAS. Use `transaction` / `safe_edit_transaction` for the strongest
  concurrency checks.
- Protocol 2 retains kernel stripes for the whole edit lifetime and keeps legacy
  markers in the protocol-1 namespace. Mixed protocol-1 operation retains the
  old protocol's narrow race window.

## Multi-block edits

For two or more edits in one file, use diff-input:

```text
------- SEARCH
old text
=======
new text
+++++++ REPLACE
------- SEARCH
another old
=======
another new
+++++++ REPLACE
```

```bash
python "SAFE_EDIT_SCRIPT" edit --file F --diff-input-stdin
python "SAFE_EDIT_SCRIPT" edit --file F --diff-input-base64 B64
python "SAFE_EDIT_SCRIPT" edit --file F --diff-input-file EXISTING_DIFF_FILE
```

Use `--diff-input-file` only when that file already exists or was created
through its own authorized edit workflow.
