---
name: safe-edit
description: >-
  Use for file create, edit, or deletion when safe-edit MCP tools are unavailable.
  Complete CLI-only workflow with encoding, line-ending, and hash protection.
---

# safe-edit — CLI-Only Protocol

## Priority Order

1. Follow this protocol and the lowest-risk allowed command.
2. Preserve file integrity.
3. Complete the requested change.

Never violate a higher priority to satisfy a lower priority.

## Forbidden

- Do NOT construct custom code or temporary helper programs to modify files.
- Do NOT invoke `safe_edit.py` indirectly or replace it with inline scripts,
  regex writers, ad-hoc writes, or shell redirection (`>`, `>>`, `cat <<EOF`).
- Do NOT infer, generate, or invent unsupported commands, options, or edit
  workflows. Use documented fields or CLI `--help`.
- Do NOT create payload files to bootstrap an edit. A `--*-file` option requires
  an existing file or one created through its own authorized workflow.

If the required modification cannot be completed through this protocol, **STOP
and report the limitation**.

## Required CLI Workflow

1. Read `references/cli.md` before any CLI invocation. Resolve its script and
   Python runtime, then run `preflight --json` before a related edit set or when
   capability is uncertain.
2. Inspect all related existing files with one `stat` or `stat-many` call. Cache
   each `sha256` and `editStrategy`; pass hashes explicitly to later CLI calls.
3. For `editStrategy: "safe-edit"`, use `safe_edit.py` for every edit. For
   `editStrategy: "edit-tool"`, use the host's built-in editing tool. Never
   switch mechanisms after a failure.
4. Prefer exact `edit` with the shortest stable unique `old` and
   `--expected-count 1`. Use `replace-lines` for structural ranges and regex
   only when simpler operations cannot do the job.
5. Batch `safe-edit`-strategy files with `transaction --request-stdin` and
   `expectedSha256` on every edit. Review `--dry-run --diff`, then resend the
   full request without `--dry-run`; hashes are revalidated.
6. Create only requested artifacts with a non-existing target and existing
   parent. Pass explicit `--to-encoding` and `--to-line-ending`. Reuse `sha256`.
7. Delete only when explicitly requested. Immediately stat the file, then use
   `remove-file` with its current hash and exact workspace root. Never delete a
   directory or symbolic link, recurse, or use wildcards. Re-read changed files.
8. Reuse hashes returned by successful writes. Re-stat after uncertain or failed
   writes. A `hash_mismatch` carries `actualSha256`; revalidate context before
   retrying, but never use that shortcut for deletion.

## Reference Files

Read only when their trigger applies:

- `references/cli.md` — required before any CLI invocation.
- `references/protocol.md` — transaction internals and read-window limits.
- `references/recovery.md` — match, stale-hash, and rollback recovery.
- `references/windows.md` — Windows, PowerShell, MSYS2, and Git Bash transport.
- `references/git-conflicts.md` — semantic merge-conflict checklist.

## Validation

Follow `written`, `rolledBack`, `partialWrite`, `rollbackConflict`, and
`publishConflict` after failures. Re-read, compile, or test to verify intent.
Successful byte verification confirms the received payload, not correctness.
