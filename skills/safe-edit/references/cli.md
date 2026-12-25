# CLI fallback

Read this file before invoking `safe_edit.py`. The hard rules in `SKILL.md`
still apply. When the cached strategy is `safe-edit`, use these commands for
all edits; `edit-tool` instead permits the host's built-in editing tool.

## Runtime Script Resolution

Before invoking any command, resolve `SAFE_EDIT_SCRIPT` once:

1. Start from the absolute path of the loaded `SKILL.md`.
2. Set `SAFE_EDIT_SCRIPT` to the sibling file `safe_edit.py` in the same directory.
3. Convert it to an absolute path and verify that it exists before first use.
4. Reuse that exact absolute path for every `safe_edit.py` command in the task.

`SAFE_EDIT_SCRIPT` in the examples is a placeholder, not a shell environment
variable; never pass it literally. Never resolve it from the current directory
or target file, and never search the filesystem. If it is missing, **STOP** and
report both the resolved `SKILL.md` path and expected script path.

Resolve the Python executable before editing: prefer a host-supplied runtime,
then `python`, then `py -3` on Windows. Run `preflight --json` before a related
edit set or when runtime or transport support is uncertain. If no Python runtime
can execute the script, stop before modifying anything.

## Required Workflow

Before the first edit or removal of each existing file, inspect it:

```bash
python "SAFE_EDIT_SCRIPT" stat --file F --json
```

For two or more related files, use one request to share Python startup and
capability observations:

```json
{"files":["src/a.py",{"file":"src/b.py","encoding":"utf-8"}]}
```

```bash
python "SAFE_EDIT_SCRIPT" stat-many --request-stdin --json
```

The returned `files` array contains each file's `editStrategy` and `sha256`.
Cache both. File access/hash/decoding errors are isolated to their entries; the
top-level `partial`, `succeededFileCount`, and `failedFileCount` summarize the
batch, and encoding errors include `suggestedEncodings` when available. Request
validation errors still reject the whole call. The selected strategy is locked
for the lifetime of the file; never switch editing mechanisms after a failure.

Object entries in `stat-many` payloads also accept `read: true` with optional
`startLine`/`endLine` or `aroundPattern`/`contextLines` to include a bounded
`content` window and `readWindow` from the same snapshot (2000 body characters
per line with original EOL preserved, 1,000 lines / 65,536 characters per file
by default, 5,000 lines / 262,144 characters with explicit ranges, and a shared
1,048,576 character budget). Override per-file limits with `maxLines`/`maxChars`
and the batch limit with top-level `totalMaxChars`; per-file `maxChars` may go
up to that item's `maxBytes` (50 MiB by default, 128 MiB maximum), and the batch
budget may go up to 128 MiB characters. Single-file CLI `stat` supports the
same window through `--read`, `--start-line`, `--end-line`, `--around-pattern`,
`--context-lines`, `--max-lines`, and `--max-chars`. Pass returned hashes
explicitly to later CLI calls; separate processes do not share hash state.

For an explicitly requested deletion, pass the returned `sha256` and containing
workspace root to `remove-file`. Never remove a directory or symbolic link.

Create only a requested task artifact:

```bash
python "SAFE_EDIT_SCRIPT" create --file F --to-encoding utf-8 --to-line-ending lf --text-base64 B64
```

The target must not exist and its parent must already exist. `create` never
overwrites or creates parents. After creation, reuse the result's `sha256`.

Use `transaction --request-stdin` with native stdin for related files. Without
native stdin, use an existing request file, then URL-safe UTF-8 Base64. Raw
multiline or shell-sensitive content must not be passed through shell parsing.

The latest trusted hash is authoritative. Initially it comes from stat; after a
successful transaction, replace it with that result's `sha256`. Re-run stat only
after recreation without a returned hash, a failed write phase that may have
changed state, or an uncertain outcome. Do not re-run it after confirmed success,
pre-process tool rejection, or argument-parse failure before target access.

For `stat`, `inspect`, `edit`, and `transaction`, `hash_mismatch` carries the
current hash: use `actualSha256` or `retryStrategy.expectedSha256` after
revalidating context instead of re-running stat. Never use this shortcut for
`remove-file`; re-read and reconfirm before deletion. A `create` failure on an
existing file must not be converted automatically into an edit.

A transaction claim/install collision returns `transaction_conflict`,
`publishConflict: true`, and `re_stat_and_retry`. A confirmed SHA-256 mismatch
remains `hash_mismatch` with current-hash recovery fields.

## Allowed Commands

Options documented by `--help` may be combined when applicable and consistent
with payload rules. Unsupported commands or options are prohibited.

```bash
# List supported commands and options
python "SAFE_EDIT_SCRIPT" --help

# Check runtime, stdin/Base64 support, temp storage, locks, and writability
python "SAFE_EDIT_SCRIPT" preflight --json
python "SAFE_EDIT_SCRIPT" preflight --file F --json

# Inspect before editing or removing an existing file
python "SAFE_EDIT_SCRIPT" stat --file F --json
python "SAFE_EDIT_SCRIPT" stat --file F --read --start-line 1 --end-line 200 --json
python "SAFE_EDIT_SCRIPT" stat-many --request-stdin --json
python "SAFE_EDIT_SCRIPT" stat-many --request-file EXISTING_JSON --json
python "SAFE_EDIT_SCRIPT" stat-many --request-base64 B64 --json

# Prevalidate and apply a related multi-file request
python "SAFE_EDIT_SCRIPT" transaction --request-stdin --json
python "SAFE_EDIT_SCRIPT" transaction --request-file EXISTING_JSON --json
python "SAFE_EDIT_SCRIPT" transaction --request-base64 B64 --json
python "SAFE_EDIT_SCRIPT" transaction --request-stdin --dry-run --json

# Remove one explicitly requested regular file
python "SAFE_EDIT_SCRIPT" remove-file --file F --workspace-root ROOT --expected-sha256 SHA256
python "SAFE_EDIT_SCRIPT" remove-file --file F --workspace-root ROOT --expected-sha256 SHA256 --dry-run --json

# Create a requested artifact
python "SAFE_EDIT_SCRIPT" create --file F --to-encoding ENC --to-line-ending EOL --text-stdin
python "SAFE_EDIT_SCRIPT" create --file F --to-encoding ENC --to-line-ending EOL --text-base64 B64
python "SAFE_EDIT_SCRIPT" create --file F --to-encoding ENC --to-line-ending EOL --text-file EXISTING_FILE
python "SAFE_EDIT_SCRIPT" create --file F --to-encoding ENC --to-line-ending EOL --text T
python "SAFE_EDIT_SCRIPT" create --file F --to-encoding ENC --to-line-ending EOL --text-base64 B64 --dry-run --diff

# Shell-safe payload transports
python "SAFE_EDIT_SCRIPT" batch --file F --ops-stdin
python "SAFE_EDIT_SCRIPT" batch --file F --ops-base64 B64
python "SAFE_EDIT_SCRIPT" edit --file F --diff-input-stdin
python "SAFE_EDIT_SCRIPT" edit --file F --diff-input-base64 B64
python "SAFE_EDIT_SCRIPT" edit --file F --old-stdin --new-base64 B64 --expected-count 1
python "SAFE_EDIT_SCRIPT" edit --file F --old-base64 B64 --new-stdin --expected-count 1
python "SAFE_EDIT_SCRIPT" edit --file F --old-base64 OLD_B64 --new-base64 NEW_B64 --expected-count 1
python "SAFE_EDIT_SCRIPT" regex --file F --pattern-stdin --replacement-base64 B64
python "SAFE_EDIT_SCRIPT" regex --file F --pattern-base64 B64 --replacement-stdin
python "SAFE_EDIT_SCRIPT" regex --file F --pattern-base64 PATTERN_B64 --replacement-base64 REPLACEMENT_B64
python "SAFE_EDIT_SCRIPT" insert --file F --line N --text-stdin
python "SAFE_EDIT_SCRIPT" insert --file F --line N --text-base64 B64
python "SAFE_EDIT_SCRIPT" prepend --file F --text-stdin
python "SAFE_EDIT_SCRIPT" prepend --file F --text-base64 B64
python "SAFE_EDIT_SCRIPT" append --file F --text-stdin
python "SAFE_EDIT_SCRIPT" append --file F --text-base64 B64
python "SAFE_EDIT_SCRIPT" replace-lines --file F --start N --end M --text-stdin
python "SAFE_EDIT_SCRIPT" replace-lines --file F --start N --end M --text-base64 B64
python "SAFE_EDIT_SCRIPT" replace-lines --file F --anchor-pattern X --offset-start A --offset-end B --text-stdin
python "SAFE_EDIT_SCRIPT" replace-lines --file F --anchor-pattern X --offset-start A --offset-end B --text-base64 B64

# Replace text
python "SAFE_EDIT_SCRIPT" edit --file F --old "old" --new "new" --expected-count 1
python "SAFE_EDIT_SCRIPT" edit --file F --old "old" --new "new" --auto-match --expected-count 1
python "SAFE_EDIT_SCRIPT" edit --file F --old "old" --new "new" --dry-run --diff

# Replace by anchor or line range
python "SAFE_EDIT_SCRIPT" replace-lines --file F --anchor-pattern "sig" --offset-start A --offset-end B --text T
python "SAFE_EDIT_SCRIPT" replace-lines --file F --start N --end M --text T

# Insert, add at boundaries, or delete
python "SAFE_EDIT_SCRIPT" insert --file F --line N --text T
python "SAFE_EDIT_SCRIPT" prepend --file F --text T
python "SAFE_EDIT_SCRIPT" append --file F --text T
python "SAFE_EDIT_SCRIPT" delete --file F --line N
python "SAFE_EDIT_SCRIPT" delete-lines --file F --start N --end M

# Last-resort matching and diagnosis
python "SAFE_EDIT_SCRIPT" edit --file F --old "old" --new "new" --auto-match --fuzzy --expected-count 1
python "SAFE_EDIT_SCRIPT" edit --file F --old "old" --new "new" --explain-match-failure

# Existing payload files only
python "SAFE_EDIT_SCRIPT" edit --file F --old-file old.txt --new-file new.txt
python "SAFE_EDIT_SCRIPT" replace-lines --file F --anchor-pattern "X" --offset-start A --offset-end B --text-file body.txt

# Multi-block edits
python "SAFE_EDIT_SCRIPT" edit --file F --diff-input-file diff.txt
python "SAFE_EDIT_SCRIPT" edit --file F --diff-input-stdin
python "SAFE_EDIT_SCRIPT" edit --file F --diff-input-base64 B64
```

## Command Selection

- New requested artifact: `create`; never use it for temporary scripts, patch
  tools, or payload bootstrapping.
- Exact text: `edit --old X --new Y --expected-count 1`.
- Function or class body: prefer exact `edit` when the full body is known;
  otherwise use unique `replace-lines --anchor-pattern` or an explicit range.
- Normal insertion: `insert --line N`, which inserts before line N.
- File boundaries: `prepend` or `append`.
- Lines: `delete` or `delete-lines`.

Risk order, safest first: `edit`, anchored `replace-lines`, ranged
`replace-lines`, `insert`/`delete`, then `regex`. `remove-file` is destructive
and outside this hierarchy.

## Core Rules

1. Always add `--expected-count 1` for normal replacement. Copy `old` verbatim
   from the latest read and prefer the shortest stable unique fragment. Add
   short context only for a duplicated target. Omit the count only for intentional
   multiple matches, diagnosis, or commands with their own matching semantics.
2. Prefer native stdin for complex CLI content; otherwise use unpadded URL-safe
   UTF-8 Base64. Base64 expands payloads and remains subject to argv limits.
3. Transactions try exact matching, then EOL-only matching for multiline targets
   and contexts. They do not broaden count mismatches. Use `--auto-match` only
   for indentation or prose line-wrap drift.
4. Treat explicit no-ops as skipped with `reason: old_equals_new`; do not retry.
5. Batch related files, require `expectedSha256` on every edit, and include
   controlled creates in the same transaction. Use returned hashes for later
   transactions. Rollback is conflict-safe best effort, not crash atomicity.
6. Re-read and validate after edits. Direct create/edit uses strict byte/EOF
   comparison; success does not prove semantic correctness.
7. Review `--dry-run --diff`, then resend the full request without `--dry-run`;
   its hash guards are revalidated. Keep related files in one request and do not
   spawn helpers.

## Structural Editing Rules

1. `insert --line N` inserts before line N. To add inside a closing `}`, replace
   its line with `new_content\n}`; to add after it, use `}\nnew_content`.
2. Verify anchor uniqueness; use a more specific anchor or explicit line range
   when it occurs more than once.
3. A batch whose operations are all absolute line operations (`insert`,
   `delete`, `delete-lines`, `replace-lines` without `anchor_pattern`) resolves
   their line numbers against the batch input; reusing line numbers from the
   same read is safe. Mixed batches apply sequentially, so line numbers after a
   line-count change must include the shift; alternatively order ranged
   operations bottom-up or use `anchor_pattern`.
4. Verify that ranges include or exclude braces as intended.
5. Check bracket matching or compile immediately after structural edits.

For the full option list, run `python "SAFE_EDIT_SCRIPT" --help`.
