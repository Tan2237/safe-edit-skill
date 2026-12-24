---
name: safe-edit
description: >-
  MANDATORY for every file create, edit, or deletion. Use safe_edit_stat and
  safe_edit_transaction when available; otherwise follow the cached editStrategy.
  Ad-hoc writers and shell-redirection edits are forbidden.
---

# safe-edit — Hard Protocol

## Priority Order

1. Follow this editing protocol.
2. Use the lowest-risk allowed command.
3. Preserve file integrity.
4. Complete the requested change.

Never violate a higher priority to satisfy a lower priority.

## Forbidden

- Do NOT construct custom code or temporary helper programs to modify files.
- Do NOT invoke `safe_edit.py` indirectly or replace it with inline scripts,
  regex writers, ad-hoc writes, or shell redirection (`>`, `>>`, `cat <<EOF`).
- Do NOT infer, generate, or invent unsupported commands, options, or edit
  workflows. Use documented structured fields or CLI `--help`.
- Do NOT create payload files to bootstrap an edit. A `--*-file` option requires
  an existing file or one created through its own authorized workflow.

If the required modification cannot be completed through this protocol, **STOP
and report the limitation**. Completing the task is lower priority than following
the protocol.

## Reference Files

Read these only when their trigger applies; they are part of the protocol:

- `references/cli.md` — **required before any CLI fallback**; runtime resolution,
  allowed commands, command selection, and structural editing.
- `references/protocol.md` — prepared plans, locking, rollback, MCP limits, and
  multi-block format.
- `references/recovery.md` — match failure escalation, stale hashes, and match
  options. Read after a match or transaction recovery failure.
- `references/windows.md` — Windows/PowerShell/MSYS2 CLI payload transport.
- `references/git-conflicts.md` — merge-conflict resolution checklist.

## Batching and Confirmation Rules

1. Call `safe_edit_stat` once with all related existing files (one entry per
   file — never repeat a file to read two windows; merge ranges or make separate
   calls); use object items with `read: true` (optional `startLine`/`endLine` or
   `aroundPattern` with `contextLines`) to also read snippets in that same call.
   Cache `sha256` and `editStrategy`.
2. After a confirmed successful write, reuse the returned `sha256` (the server
   session cache also refreshes it). Re-run stat only after file recreation
   without a returned hash, an uncertain or failed write phase, or eviction.
3. Direct apply (`dryRun: false`) is the default only for single-file exact
   `edit` with `expected_count: 1`, fresh hash, and no `autoMatch`/`fuzzy`. For a
   risky change (3+ files, `autoMatch`/`fuzzy`, multi-match regex, or uncertain
   line edits), send one `dryRun`; confirm an admitted preview with only
   `{"transactionId":"..."}`. Cancel an abandoned preview with only
   `{"cancelTransactionId":"..."}`. Never resend the payload.
4. Do not run the same dry-run or preview twice. If its token expired or was
   consumed, stat again and start a new preview.
5. Compact diffs are transaction-budgeted. Inspect `diffBudget`,
   `diffTruncatedBy`, and `diffOmitted`; request per-file `diff: true` only when
   a full diff is required.

Simple single-file edit: stat + transaction. Risky edit: stat + dryRun + token
confirmation. Confirmed successful write: no additional stat.

## Structured MCP Fast Path

When `safe_edit_preflight`, `safe_edit_stat`, and `safe_edit_transaction` are
callable, use `safe_edit_transaction` for every existing-file edit, regardless
of `editStrategy`. The strategy selects a fallback only when MCP is unavailable.

1. Call `safe_edit_preflight` once only when runtime or target-directory
   capability is uncertain.
2. To read code before editing, call `safe_edit_stat` with `read: true` instead
   of host Read plus stat: it returns `content` and `sha256` from one snapshot
   and populates the server session hash cache (host Read does not).
3. Call `safe_edit_transaction` with raw `old`, `new`, `text`, and `operations`.
   Pass `expectedSha256` explicitly or omit it for files statted/written by this
   server (explicit hash wins; session cache fills omitted hashes; uncached
   files fail with `hash_guard_required` and must be statted first). Do not
   JSON-stringify, Base64-encode, or create payload files for structured calls.
4. Use `detail: "compact"` for routine stat and transaction calls. It preserves
   editing guards, preview diffs, and abnormal write states; errors remain full.
   Token-only confirmation remembers the preview's detail setting. Use
   `detail: "full"` only when diagnostic or encoding metadata is needed.
5. Batch related files into one transaction. Treat
   `atomicity: prevalidated-with-rollback` as conflict-safe best-effort rollback;
   `crashAtomic` is false.

Operations accept only documented fields. `old_string`, `expectedCount`, and
external `*_file`/`*_stdin`/`*_base64` transports are rejected. For existing
files, `inputEncoding` overrides source decoding; `encoding` selects output.

For exact replacement, copy the shortest stable unique `old` fragment from the
latest read and set `expected_count: 1`. Add short `context_before` or
`context_after` only when the target is duplicated. Treat `old == new` as a
skipped no-op; do not retry it.

Create only a requested task artifact. A new file needs `text`, an explicit
`encoding`, and `lineEnding`; it must not exist and its parent must already
exist. Use the `files` array for every call, including one create:

```json
{"files":[{"file":"new.txt","action":"create","text":"content\n","encoding":"utf-8","lineEnding":"lf"}]}
```

After creation, reuse the returned `sha256` for later edits.

## Hashes and Failure Routing

- The latest trusted hash is authoritative. Initially it comes from stat; after
  success, replace it with that file result's `sha256`.
- A `hash_mismatch` for stat, inspect, edit, or transaction already carries the
  current hash. Use `actualSha256` (or `retryStrategy.expectedSha256`) after
  revalidating the changed context; do not re-run stat. This shortcut never
  authorizes file deletion.
- A transaction claim/install collision returns `transaction_conflict`; re-stat
  and review before retrying.
- Follow `statRequired`, `recommendedAction`, and rollback fields on failure.
  When `transactionIdConsumed` is true, never reuse that token. Read
  `references/recovery.md` for match or recovery escalation.
- Unexpected success absence is not proof of failure. Inspect `written`,
  `partialWrite`, `rolledBack`, `rollbackConflict`, and `publishConflict` before
  acting; never assume crash atomicity.

## Matching and Validation

- `content` from `stat` `read: true` keeps raw EOL without line-number prefixes:
  untruncated lines or fragments not crossing a cut can be copied as `old`.
  With `hasTruncatedLines: true`, never use a truncated line or text crossing
  the cut as `old`; use `nextStartLine` or `startLine`/`endLine` for omitted
  windows (`contentOmittedByBudget`, `patternNotFound`, `truncatedByLimit`).
- Transactions try exact matching first, then only logical LF/CRLF/CR differences
  in multiline targets or contexts. Count mismatches never trigger broader
  matching. Use `autoMatch` only for indentation or prose line-wrap drift, with
  counts and a dry-run. Fuzzy matching is a last resort after re-reading.
- Prefer `edit` over `replace-lines`; use regex only when simpler operations
  cannot do the job. Verify anchor uniqueness. A batch of absolute line
  operations resolves line numbers against the input file; mixed batches apply
  sequentially. Check braces after structural edits.
- Re-read, compile, or test to verify intent. Successful write verification
  confirms the payload received by the editing core, not semantic correctness.

## Fallback and Deletion

When MCP is unavailable, keep the cached strategy for the lifetime of the file:

- `editStrategy: "safe-edit"` — all edits must use `safe_edit.py`; never switch
  to a built-in editor after a failure.
- `editStrategy: "edit-tool"` — use the host-provided built-in editing tool.

Read `references/cli.md` before any CLI invocation. Resolve Python and run
preflight before a related CLI edit set or when support is uncertain.

Delete a file only when the user explicitly requests deletion. Immediately
before removal, stat it, then use the CLI `remove-file` workflow with its current
hash and exact workspace root. Never remove a directory or symbolic link,
recurse, or use wildcards. Re-read and reconfirm changed files before deletion.
