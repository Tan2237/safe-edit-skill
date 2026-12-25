# CLI transaction internals

Read this file for prepared plans, read windows, locking, or rollback. The hard
rules in `SKILL.md` still apply.

## Limits

- `maxBytes` is a per-file input/output limit, defaulting to 50 MiB and capped
  at 128 MiB.
- Transaction input and output each total at most 128 MiB; a prepared plan
  retains at most 160 MiB.
- A call has at most 128 files, 256 operations per file, and 1,024 operations
  in total.

## Stat read windows and budgets

CLI `stat-many` object items accept `read: true` to return a text window and
`sha256` from the same file snapshot. String paths mean `read: false`. Use one
entry per file; merge disjoint windows into a wider range or use separate calls.
Single-file `stat --read` accepts corresponding dashed CLI options.

- `startLine` and `endLine` are positive, 1-based, inclusive, required together,
  and mutually exclusive with `aroundPattern`.
- `aroundPattern` is a non-empty single-line literal substring. `contextLines`
  sets lines above/below its first match and defaults to 40.
- `content` preserves raw CRLF/LF/CR without line-number prefixes.
- A line body is capped at 2,000 characters without splitting its EOL. Never use
  a truncated line or text crossing its cut as `old`; `hasTruncatedLines` marks it.
- Default per-file limits are 1,000 lines and 65,536 characters; explicit ranges
  allow 5,000 lines and 262,144 characters. `maxLines` (up to 1,000,000) and
  `maxChars` (up to the item's `maxBytes`, 50 MiB by default and 128 MiB maximum)
  override them. `nextStartLine` continues capped output.
- All files share 1,048,576 characters by default; top-level `totalMaxChars`
  allows up to 128 MiB characters. Assign different per-file `maxChars` values to
  distribute the total. Budget cuts use whole lines and set `truncatedByBudget`;
  a window with no complete line omits `content` and sets `contentOmittedByBudget`.
- Empty windows return `content: ""`. A non-empty window containing NUL omits
  content with `readWindow.omittedReason: "nul-bytes"`. Hashes remain valid.

`readWindow` reports `startLine`, `requestedEndLine`, `totalLines`, and
`hasTruncatedLines`, plus outcome fields such as `endLine`, `nextStartLine`,
`matchLine`, `matchCount`, `patternNotFound`, and truncation markers. File-level
failures return `ok: false` and `error` in their own entries without discarding
successful siblings; inspect top-level `partial` and file counts.

## Prepared plans

- A CLI transaction builds an immutable prepared plan before commit. Dry-run
  returns its preview without writing. Apply by sending the full request again
  without `--dry-run`; canonical paths, identities, and hashes are revalidated.
- Direct apply prepares and commits within one invocation, without repeating
  decoding or matching between preparation and commit.
- Compact diffs are transaction-budgeted. Inspect `diffBudget`,
  `diffTruncatedBy`, and `diffOmitted`; set per-file `diff: true` only when a
  full diff is required.

## Staging and rollback

- Each edit/create output is written to a random hidden sibling stage under its
  pinned parent, completely written, file-fsynced, and verified.
- An edit no-replace claims the current basename into a random quarantine,
  verifies identity, SHA-256, mode, size, and mtime, then no-replace installs the
  complete stage. A create only installs a complete verified stage.
- The target basename can be briefly absent between claim and installation.
- Rollback claims and verifies the transaction output before restoring the
  original or removing an owned create. Unknown or external targets are preserved.
- Linux requires `renameat2(RENAME_NOREPLACE)`, macOS requires
  `renameatx_np(RENAME_EXCL)`, and Windows uses non-replacing `MoveFileExW`.
  Missing primitives fail closed.
- An in-memory journal advances through `ATTEMPT_*` phases before state-changing
  syscalls. Recovery probes endpoints and rolls proven mutations back in reverse
  order. It is not a persistent WAL; `crashAtomic` is false.
- Original quarantines are finalized only after all mutations and the final
  parent validation sweep succeed. Cleanup problems appear in `cleanupWarnings`.
- Inspect `written`, `rolledBack`, `partialWrite`, `rollbackConflict`,
  `publishConflict`, and `rollbackErrors`. Ordinary claim/install collisions are
  `transaction_conflict`; confirmed SHA-256 mismatches retain `hash_mismatch`.
- Recovery retains stage and quarantine artifacts when ownership cannot be proven.
  Artifact labels include basename, pinned-parent identity, and best-effort path.

## Concurrency boundaries

- No-replace publication and generation verification conflict safely with
  ordinary target-basename writers. Cooperative locks protect only participants
  using the same protocol.
- Deliberate same-permission name hijacking, mutation through an open writable
  descriptor, and mutation through another hardlink are outside the guarantee.
- Direct single-file atomic replacement uses cooperative locking, not strict
  basename CAS. Use `transaction` for stronger concurrency checks and rollback.
- Protocol 2 retains kernel stripes for the edit lifetime. Mixed protocol-1
  operation retains the old protocol's narrow race window.

## Multi-block diff-input

Use this optional format for multiple literal replacements with CLI `edit`;
CLI `batch` accepts an operation array instead.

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

Use `--diff-input-file` only for an existing file or one created through its own
authorized workflow.
