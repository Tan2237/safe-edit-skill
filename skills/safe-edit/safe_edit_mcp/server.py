#!/usr/bin/env python3
"""Long-lived MCP transport for safe-edit structured requests."""

import copy
import json
from collections import OrderedDict
import math
import os
import re
import secrets
import sys
import time
import traceback
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

import safe_edit as core

from . import __version__


MAX_REQUEST_BYTES = 64 * 1024 * 1024
MAX_FILE_BYTES = 128 * 1024 * 1024
DEFAULT_FILE_BYTES = 50 * 1024 * 1024
MAX_FILES = 128
MAX_OPERATIONS_PER_FILE = 256
MAX_TOTAL_OPERATIONS = 1024
MAX_JSON_INTEGER_DIGITS = 128
MAX_JSON_NESTING = 128
SERVER_NAME = "safe-edit"
SERVER_VERSION = __version__
SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-11-25",
    "2025-06-18",
    "2024-11-05",
)
PENDING_TRANSACTION_TTL_SECONDS = 10 * 60
MAX_PENDING_TRANSACTIONS = 32
MAX_PENDING_TRANSACTION_BYTES = 64 * 1024 * 1024
MAX_PENDING_TOTAL_BYTES = 128 * 1024 * 1024
MAX_PENDING_PREPARED_OUTPUT_BYTES = 16 * 1024 * 1024
PENDING_TRANSACTION_OVERHEAD_BYTES = 512
MAX_LOCK_TIMEOUT_SECONDS = 60 * 60
MAX_COMPAT_TEXT_BYTES = 256 * 1024
MAX_COMPAT_FILES_BYTES = 64 * 1024
MAX_COMPAT_ERROR_MESSAGE_CHARS = 512
MAX_COMPAT_LABEL_CHARS = 128
MAX_COMPAT_FILE_CHARS = 1024
MAX_SESSION_HASH_CACHE_ENTRIES = 1024
MAX_COMPAT_READ_FILES_BYTES = 240 * 1024
COMPAT_SMALL_FIELDS = (
    "dryRun",
    "failureReason",
    "rootCause",
    "failureClass",
    "statRequired",
    "transactionIdConsumed",
    "partialWrite",
    "written",
    "rolledBack",
    "rollbackConflict",
)
COMPAT_RETRY_FIELDS = (
    "expectedSha256",
    "autoMatch",
    "autoEolMatch",
    "ignoreIndent",
    "ignoreEol",
    "normalizeWhitespace",
)
SERVER_INSTANCE_ID = secrets.token_hex(8)
_PENDING_TRANSACTIONS: Dict[str, Dict[str, Any]] = {}
_SESSION_HASH_CACHE: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()


class ToolInputError(Exception):
    def __init__(
        self, message: str, *, hint: Optional[str] = None
    ) -> None:
        super().__init__(message)
        self.hint = hint


class ToolExecutionError(Exception):
    """A valid tool request that cannot execute in the current server state."""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "execution_error",
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.details = dict(details or {})


class ToolInternalError(Exception):
    """An unexpected failure with a safe, structured execution context."""

    def __init__(
        self,
        cause: Exception,
        *,
        failure_stage: str,
        write_attempted: Optional[bool],
        transaction_id_consumed: Optional[bool] = False,
    ) -> None:
        super().__init__("unexpected internal tool failure")
        self.cause = cause
        self.failure_stage = failure_stage
        self.write_attempted = write_attempted
        self.transaction_id_consumed = transaction_id_consumed


def _run_tool_stage(
    operation: Any,
    *,
    failure_stage: str,
    write_attempted: Optional[bool],
    transaction_id_consumed: Optional[bool] = False,
) -> Any:
    try:
        return operation()
    except (ToolInputError, ToolExecutionError, core.SafeEditError) as error:
        if transaction_id_consumed is not None:
            setattr(error, "_transaction_id_consumed", transaction_id_consumed)
        raise
    except Exception as error:
        raise ToolInternalError(
            error,
            failure_stage=failure_stage,
            write_attempted=write_attempted,
            transaction_id_consumed=transaction_id_consumed,
        ) from error


_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_PREFLIGHT_ARGUMENT_KEYS = frozenset({"file"})
_STAT_ARGUMENT_KEYS = frozenset(
    {
        "files",
        "encoding",
        "maxBytes",
        "lockTimeout",
        "lockStaleSeconds",
        "detail",
        "totalMaxChars",
    }
)
_STAT_FILE_KEYS = frozenset(
    {
        "file",
        "encoding",
        "inputEncoding",
        "followSymlink",
        "maxBytes",
        "expectedSha256",
        "read",
        "startLine",
        "endLine",
        "aroundPattern",
        "contextLines",
        "maxLines",
        "maxChars",
    }
)
_TRANSACTION_ARGUMENT_KEYS = frozenset(
    {
        "files",
        "transactionId",
        "cancelTransactionId",
        "dryRun",
        "maxBytes",
        "autoMatch",
        "autoEolMatch",
        "fuzzy",
        "fuzzyWorkers",
        "lockTimeout",
        "lockStaleSeconds",
        "detail",
    }
)
_TRANSACTION_FILE_KEYS = frozenset(
    {
        "file",
        "action",
        "expectedSha256",
        "operations",
        "text",
        "encoding",
        "inputEncoding",
        "lineEnding",
        "finalNewline",
        "trimTrailingWhitespace",
        "forceWrite",
        "allowNul",
        "followSymlink",
        "diff",
    }
)
_TRANSACTION_OPERATION_KEYS = {
    "edit": frozenset(
        {
            "op",
            "old",
            "new",
            "expected_count",
            "context_before",
            "context_after",
            "first",
            "no_op_ok",
        }
    ),
    "regex": frozenset(
        {
            "op",
            "pattern",
            "replacement",
            "flags",
            "count",
            "expected_count",
            "first",
            "no_op_ok",
            "literal_replacement",
        }
    ),
    "insert": frozenset({"op", "line", "text"}),
    "prepend": frozenset({"op", "text"}),
    "append": frozenset({"op", "text"}),
    "delete": frozenset({"op", "line"}),
    "delete-lines": frozenset(
        {
            "op",
            "start",
            "end",
            "anchor_pattern",
            "anchor_occurrence",
            "offset_start",
            "offset_end",
        }
    ),
    "replace-lines": frozenset(
        {
            "op",
            "start",
            "end",
            "text",
            "preserve_indent",
            "anchor_pattern",
            "anchor_occurrence",
            "offset_start",
            "offset_end",
        }
    ),
}
_TRANSACTION_OPERATION_REQUIRED_KEYS = {
    "edit": ("old", "new"),
    "regex": ("pattern", "replacement"),
    "insert": ("line", "text"),
    "prepend": ("text",),
    "append": ("text",),
    "delete": ("line",),
    "delete-lines": (),
    "replace-lines": ("text",),
}
_TOP_LEVEL_FIELDS_BY_TOOL = {
    "safe_edit_preflight": tuple(sorted(_PREFLIGHT_ARGUMENT_KEYS)),
    "safe_edit_stat": tuple(sorted(_STAT_ARGUMENT_KEYS)),
    "safe_edit_transaction": tuple(sorted(_TRANSACTION_ARGUMENT_KEYS)),
}


PARSER = core.build_parser()
ARG_TEMPLATES = {
    command: PARSER.parse_args([command, "--json"])
    for command in ("preflight", "stat-many", "transaction")
}


def _fresh_args(command: str):
    args = copy.copy(ARG_TEMPLATES[command])
    args._fs_capability_cache = None
    return args


def _require_arguments(value: Any) -> Dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ToolInputError("arguments must be an object")
    return value


def _require_files(arguments: Dict[str, Any]) -> List[Any]:
    files = arguments.get("files")
    if not isinstance(files, list) or not files:
        raise ToolInputError(
            "files must be a non-empty array",
            hint=(
                'Pass a top-level files array: ["path"] or '
                '[{"file":"path", ...}]. Use safe_edit_stat for read-only '
                "inspection; use files[i].operations for edits."
            ),
        )
    if len(files) > MAX_FILES:
        raise ToolInputError(f"files must contain at most {MAX_FILES} items")
    return files


def _operation_field_names() -> FrozenSet[str]:
    return frozenset().union(*_TRANSACTION_OPERATION_KEYS.values())


def _unknown_field_hint(
    unknown: List[str],
    allowed: FrozenSet[str],
    scope: str,
    op: Optional[str] = None,
) -> Optional[str]:
    names = set(unknown)
    if scope == "transaction_top":
        if "operations" in names:
            return (
                "operations belongs inside files[i], not at the top level: "
                'pass {"files":[{"file":"...","operations":[{"op":"edit",'
                '"old":"...","new":"..."}]}]}. Run safe_edit_stat first for '
                "expectedSha256."
            )
        if names & {"path", "paths"}:
            return (
                'Use files: ["path"] or files: [{"file":"path"}]; run '
                "safe_edit_stat first for expectedSha256."
            )
        if names & {
            "oldString",
            "newString",
            "old_string",
            "new_string",
            "kind",
            "edits",
        }:
            return (
                'Use files[i].operations[j] entries such as {"op":"edit",'
                '"old":"...","new":"..."}; use old/new rather than '
                "oldString/newString."
            )
        if "read" in names:
            return (
                "read is a safe_edit_stat per-file option, not a transaction "
                'field: use safe_edit_stat(files:[{"file":"...","read":true}]) '
                "first, then pass expectedSha256 here."
            )
        return "Allowed top-level fields: " + ", ".join(sorted(allowed))
    if scope == "transaction_file":
        if "read" in names:
            return (
                "read belongs to safe_edit_stat, not safe_edit_transaction: "
                'safe_edit_stat(files:[{"file":"...","read":true}]).'
            )
        if names & (_operation_field_names() - {"op"}):
            return (
                "Put operation fields inside files[i].operations entries, e.g. "
                '{"op":"edit","old":"...","new":"..."} or '
                '{"op":"append","text":"..."}.'
            )
        if names & {"path", "paths"}:
            return 'Use "file": "path" inside each files item.'
        return "Allowed file fields: " + ", ".join(sorted(allowed))
    if scope == "transaction_operation":
        if op in _TRANSACTION_OPERATION_KEYS:
            allowed_text = ", ".join(sorted(_TRANSACTION_OPERATION_KEYS[op]))
            required = _TRANSACTION_OPERATION_REQUIRED_KEYS.get(op, ())
            required_text = ", ".join(required) if required else "none"
            return (
                f"Allowed fields for op {op!r}: {allowed_text}. Required: "
                f"{required_text}. Use old/new (not oldString/newString) and "
                "keep operations inside files[i].operations."
            )
        return "Allowed operation fields: " + ", ".join(sorted(allowed))
    if scope == "stat_top":
        if names & {"path", "paths"}:
            return 'Use files: ["path"] or files: [{"file":"path"}].'
        if "read" in names:
            return (
                'read is a per-file option: use files: [{"file":"path",'
                '"read":true}].'
            )
        if names & {"oldString", "newString", "kind", "edits"}:
            return "safe_edit_stat only inspects files; use safe_edit_transaction for edits."
        return "Allowed top-level fields: " + ", ".join(sorted(allowed))
    if scope == "stat_file":
        if "path" in names:
            return 'Use "file": "path" inside each files item.'
        if names & {"oldString", "newString", "kind", "edits"}:
            return "safe_edit_stat does not accept edit fields; use safe_edit_transaction."
        return "Allowed file fields: " + ", ".join(sorted(allowed))
    if scope == "preflight":
        return 'safe_edit_preflight accepts only the optional "file" field.'
    if allowed:
        return "Allowed fields here: " + ", ".join(sorted(allowed))
    return None


def _reject_unknown_keys(
    value: Dict[str, Any],
    allowed: frozenset,
    label: str,
    *,
    scope: str = "generic",
    op: Optional[str] = None,
) -> None:
    unknown = sorted(str(key) for key in set(value) - allowed)
    if unknown:
        raise ToolInputError(
            f"{label} contains unknown field(s): {', '.join(unknown)}",
            hint=_unknown_field_hint(unknown, allowed, scope, op),
        )


def _require_non_empty_string(
    value: Dict[str, Any], key: str, label: str, required: bool = False
) -> None:
    if key not in value:
        if required:
            raise ToolInputError(f"{label}.{key} is required")
        return
    item = value[key]
    if not isinstance(item, str) or not item:
        raise ToolInputError(f"{label}.{key} must be a non-empty string")


def _validate_boolean(value: Dict[str, Any], key: str, label: str) -> None:
    if key in value and not isinstance(value[key], bool):
        raise ToolInputError(f"{label}.{key} must be a boolean")


def _validate_sha256(
    value: Dict[str, Any], key: str, label: str, required: bool = False
) -> None:
    if key not in value:
        if required:
            raise ToolInputError(f"{label}.{key} is required")
        return
    digest = value[key]
    if not isinstance(digest, str) or _SHA256_RE.fullmatch(digest) is None:
        raise ToolInputError(
            f"{label}.{key} must be a 64-character hexadecimal SHA-256"
        )


def _validate_positive_integer(
    value: Dict[str, Any],
    key: str,
    label: str,
    maximum: Optional[int] = None,
) -> None:
    if key not in value:
        return
    item = value[key]
    if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
        raise ToolInputError(f"{label}.{key} must be a positive integer")
    if maximum is not None and item > maximum:
        raise ToolInputError(f"{label}.{key} must be at most {maximum}")


def _validate_preflight_arguments(arguments: Dict[str, Any]) -> None:
    _reject_unknown_keys(
        arguments, _PREFLIGHT_ARGUMENT_KEYS, "arguments", scope="preflight"
    )
    _require_non_empty_string(arguments, "file", "arguments")


def _validate_stat_file(item: Any, index: int) -> None:
    label = f"files[{index}]"
    if isinstance(item, str):
        if not item:
            raise ToolInputError(f"{label} must be a non-empty string")
        return
    if not isinstance(item, dict):
        raise ToolInputError(f"{label} must be a string or object")
    _reject_unknown_keys(item, _STAT_FILE_KEYS, label, scope="stat_file")
    _require_non_empty_string(item, "file", label, required=True)
    _require_non_empty_string(item, "encoding", label)
    _require_non_empty_string(item, "inputEncoding", label)
    _validate_boolean(item, "followSymlink", label)
    _validate_positive_integer(
        item, "maxBytes", label, MAX_FILE_BYTES
    )
    _validate_sha256(item, "expectedSha256", label)
    _validate_boolean(item, "read", label)
    read = item.get("read", False)
    window_keys = (
        "startLine",
        "endLine",
        "aroundPattern",
        "contextLines",
        "maxLines",
        "maxChars",
    )
    if not read:
        if any(key in item for key in window_keys):
            raise ToolInputError(
                f"{label} window fields require read: true"
            )
        return
    has_start = "startLine" in item
    has_end = "endLine" in item
    if has_start != has_end:
        raise ToolInputError(
            f"{label}.startLine and endLine must be provided together"
        )
    _validate_positive_integer(item, "startLine", label)
    _validate_positive_integer(item, "endLine", label)
    if has_start and item["startLine"] > item["endLine"]:
        raise ToolInputError(f"{label}.startLine must be <= endLine")
    if "aroundPattern" in item:
        _require_non_empty_string(item, "aroundPattern", label, required=True)
        pattern = item["aroundPattern"]
        if "\n" in pattern or "\r" in pattern:
            raise ToolInputError(
                f"{label}.aroundPattern must be a single-line string"
            )
        if has_start:
            raise ToolInputError(
                f"{label} startLine/endLine cannot be combined with aroundPattern"
            )
    if "contextLines" in item:
        value = item["contextLines"]
        if type(value) is not int or value < 0:
            raise ToolInputError(
                f"{label}.contextLines must be a non-negative integer"
            )
        if "aroundPattern" not in item:
            raise ToolInputError(
                f"{label}.contextLines requires aroundPattern"
            )
    _validate_positive_integer(
        item, "maxLines", label, core.STAT_READ_MAX_LINES
    )
    _validate_positive_integer(
        item, "maxChars", label, core.STAT_READ_MAX_CHARS
    )
    if (
        "maxChars" in item
        and "maxBytes" in item
        and item["maxChars"] > item["maxBytes"]
    ):
        raise ToolInputError(f"{label}.maxChars must not exceed maxBytes")


def _validate_detail(arguments: Dict[str, Any]) -> None:
    if arguments.get("detail", "full") not in ("compact", "full"):
        raise ToolInputError("detail must be compact or full")


def _validate_stat_arguments(arguments: Dict[str, Any]) -> None:
    _reject_unknown_keys(
        arguments, _STAT_ARGUMENT_KEYS, "arguments", scope="stat_top"
    )
    _validate_detail(arguments)
    files = _require_files(arguments)
    seen_files: Dict[str, int] = {}
    for index, item in enumerate(files):
        _validate_stat_file(item, index)
        file_value = item if isinstance(item, str) else item["file"]
        identity = os.path.normcase(os.path.abspath(file_value))
        if identity in seen_files:
            first_index = seen_files[identity]
            raise ToolInputError(
                f"files[{index}].file is a duplicate of files[{first_index}].file "
                f"({file_value}); pass one entry per file (merge windows into one "
                "range or issue separate stat calls)"
            )
        seen_files[identity] = index
    _require_non_empty_string(arguments, "encoding", "arguments")
    _validate_positive_integer(
        arguments, "maxBytes", "arguments", MAX_FILE_BYTES
    )
    _validate_positive_integer(
        arguments,
        "totalMaxChars",
        "arguments",
        core.STAT_READ_TOTAL_MAX_CHARS_LIMIT,
    )


def _validate_transaction_operation(
    operation: Any, file_label: str, index: int
) -> None:
    label = f"{file_label}.operations[{index}]"
    if not isinstance(operation, dict):
        raise ToolInputError(f"{label} must be an object")
    _require_non_empty_string(operation, "op", label, required=True)
    op = operation["op"]
    if op not in _TRANSACTION_OPERATION_KEYS:
        raise ToolInputError(
            f"{label}.op has unsupported operation: {op}",
            hint=(
                "op must be one of: "
                + ", ".join(sorted(_TRANSACTION_OPERATION_KEYS))
                + "."
            ),
        )
    _reject_unknown_keys(
        operation,
        _TRANSACTION_OPERATION_KEYS[op],
        label,
        scope="transaction_operation",
        op=op,
    )

    for key in _TRANSACTION_OPERATION_REQUIRED_KEYS[op]:
        if key not in operation:
            required = _TRANSACTION_OPERATION_REQUIRED_KEYS[op]
            hint = None
            if required:
                hint = (
                    f"op {op!r} requires: {', '.join(required)}. Use field "
                    "names old/new, pattern/replacement, line/text, "
                    "start/end, or anchor_pattern (not oldString/newString)."
                )
            raise ToolInputError(f"{label}.{key} is required", hint=hint)
    for key in (
        "old",
        "new",
        "pattern",
        "replacement",
        "flags",
        "text",
        "context_before",
        "context_after",
        "anchor_pattern",
    ):
        if key in operation and not isinstance(operation[key], str):
            raise ToolInputError(f"{label}.{key} must be a string")
    for key in ("first", "no_op_ok", "literal_replacement", "preserve_indent"):
        _validate_boolean(operation, key, label)
    for key in ("expected_count", "count", "line", "start", "end", "anchor_occurrence"):
        if key not in operation:
            continue
        minimum = 0 if key in ("expected_count", "count") else 1
        value = operation[key]
        if type(value) is not int or value < minimum:
            raise ToolInputError(
                f"{label}.{key} must be an integer greater than or equal to {minimum}"
            )
    for key in ("offset_start", "offset_end"):
        if key not in operation:
            continue
        value = operation[key]
        if type(value) is int:
            continue
        if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value):
            continue
        raise ToolInputError(
            f"{label}.{key} must be an integer or signed decimal string"
        )

    if op not in ("delete-lines", "replace-lines"):
        return
    if "anchor_pattern" in operation:
        if not operation["anchor_pattern"]:
            raise ToolInputError(
                f"{label}.anchor_pattern must be a non-empty string"
            )
        for key in ("start", "end"):
            if key in operation:
                raise ToolInputError(
                    f"{label}.{key} is not allowed with anchor_pattern"
                )
        return
    for key in ("start", "end"):
        if key not in operation:
            raise ToolInputError(f"{label}.{key} is required")
    for key in ("anchor_occurrence", "offset_start", "offset_end"):
        if key in operation:
            raise ToolInputError(
                f"{label}.{key} requires anchor_pattern"
            )


def _validate_transaction_file(
    item: Any, index: int, require_expected_sha256: bool = True
) -> int:
    label = f"files[{index}]"
    if not isinstance(item, dict):
        raise ToolInputError(f"{label} must be an object")
    _reject_unknown_keys(
        item, _TRANSACTION_FILE_KEYS, label, scope="transaction_file"
    )
    _require_non_empty_string(item, "file", label, required=True)
    for key in ("encoding", "inputEncoding"):
        _require_non_empty_string(item, key, label)
    for key in (
        "trimTrailingWhitespace",
        "forceWrite",
        "allowNul",
        "followSymlink",
        "diff",
    ):
        _validate_boolean(item, key, label)
    _validate_sha256(item, "expectedSha256", label)

    if "lineEnding" in item and item["lineEnding"] not in (
        "lf",
        "crlf",
        "cr",
        "preserve",
    ):
        raise ToolInputError(
            f"{label}.lineEnding must be lf, crlf, cr, or preserve"
        )
    if "finalNewline" in item and item["finalNewline"] not in (
        "preserve",
        "ensure",
        "strip",
    ):
        raise ToolInputError(
            f"{label}.finalNewline must be preserve, ensure, or strip"
        )

    action = item.get("action")
    if action is not None and action not in ("edit", "batch", "create", "remove"):
        raise ToolInputError(
            f"{label}.action must be edit, batch, create, or remove"
        )
    has_text = "text" in item
    has_operations = "operations" in item
    if has_text and not isinstance(item["text"], str):
        raise ToolInputError(f"{label}.text must be a string")
    if has_text and has_operations:
        raise ToolInputError(f"{label} must not mix text and operations")
    if action is None:
        if has_text:
            action = "create"
        elif has_operations:
            action = "edit"
        else:
            raise ToolInputError(
                f"{label} requires text for create or operations for edit",
                hint=(
                    'Create as {"file":"...","action":"create","text":"...",'
                    '"encoding":"utf-8","lineEnding":"lf"}; edit as '
                    '{"file":"...","action":"edit","expectedSha256":"...",'
                    '"operations":[{"op":"edit","old":"...","new":"..."}]}. '
                    "Put operation fields inside files[i].operations[j], not "
                    "oldString/newString on the file item."
                ),
            )

    if action == "create":
        if not has_text:
            raise ToolInputError(f"{label}.text is required for create")
        if has_operations:
            raise ToolInputError(
                f"{label}.operations is not allowed for create"
            )
        if "expectedSha256" in item:
            raise ToolInputError(
                f"{label}.expectedSha256 is not allowed for create"
            )
        for key in ("forceWrite", "inputEncoding", "followSymlink"):
            if key in item:
                raise ToolInputError(
                    f"{label}.{key} is not allowed for create"
                )
        _require_non_empty_string(
            item, "encoding", label, required=True
        )
        if item["encoding"] == "preserve":
            raise ToolInputError(
                f"{label}.encoding must be explicit for create"
            )
        if item.get("lineEnding") not in ("lf", "crlf", "cr"):
            raise ToolInputError(
                f"{label}.lineEnding must be lf, crlf, or cr for create"
            )
        return 0

    if action == "remove":
        if has_text or has_operations:
            raise ToolInputError(
                f"{label}.remove accepts only file, action, and expectedSha256"
            )
        for key in (
            "encoding",
            "inputEncoding",
            "lineEnding",
            "finalNewline",
            "trimTrailingWhitespace",
            "forceWrite",
            "allowNul",
            "followSymlink",
            "diff",
        ):
            if key in item:
                raise ToolInputError(
                    f"{label}.{key} is not allowed for remove"
                )
        _validate_sha256(
            item,
            "expectedSha256",
            label,
            required=require_expected_sha256,
        )
        return 0

    if has_text:
        raise ToolInputError(f"{label}.text is not allowed for edit")
    operations = item.get("operations")
    if not isinstance(operations, list) or not operations:
        raise ToolInputError(
            f"{label}.operations must be a non-empty array for edit"
        )
    if len(operations) > MAX_OPERATIONS_PER_FILE:
        raise ToolInputError(
            f"{label}.operations must contain at most "
            f"{MAX_OPERATIONS_PER_FILE} items"
        )
    for operation_index, operation in enumerate(operations):
        _validate_transaction_operation(operation, label, operation_index)
    _validate_sha256(
        item,
        "expectedSha256",
        label,
        required=require_expected_sha256,
    )
    return len(operations)


def _normalize_transaction_arguments(
    arguments: Dict[str, Any],
) -> Dict[str, Any]:
    if "file" not in arguments:
        return arguments
    if any(
        key in arguments
        for key in ("files", "transactionId", "cancelTransactionId")
    ):
        raise ToolInputError(
            "single-file shorthand cannot be combined with files, "
            "transactionId, or cancelTransactionId"
        )
    _reject_unknown_keys(
        arguments,
        _TRANSACTION_ARGUMENT_KEYS | _TRANSACTION_FILE_KEYS,
        "arguments",
        scope="transaction_top",
    )
    normalized = {
        key: value
        for key, value in arguments.items()
        if key in _TRANSACTION_ARGUMENT_KEYS
    }
    normalized["files"] = [
        {
            key: value
            for key, value in arguments.items()
            if key in _TRANSACTION_FILE_KEYS
        }
    ]
    return normalized


def _validate_transaction_arguments(
    arguments: Dict[str, Any],
    require_expected_sha256: bool = True,
) -> None:
    _reject_unknown_keys(
        arguments,
        _TRANSACTION_ARGUMENT_KEYS,
        "arguments",
        scope="transaction_top",
    )
    _validate_detail(arguments)
    has_files = "files" in arguments
    has_transaction_id = "transactionId" in arguments
    has_cancellation_id = "cancelTransactionId" in arguments
    if sum((has_files, has_transaction_id, has_cancellation_id)) != 1:
        raise ToolInputError(
            "provide exactly one of files, transactionId, or "
            "cancelTransactionId",
            hint=(
                'Pass files: [{"file":"...","expectedSha256":"...",'
                '"operations":[{"op":"edit","old":"...","new":"..."}]}] to '
                "edit/create/remove, transactionId alone to confirm a dryRun, "
                "or cancelTransactionId alone to cancel. Top-level "
                "operations, paths/path, read, kind, edits, and "
                "oldString/newString are not accepted; use old/new inside "
                "files[i].operations[j]."
            ),
        )
    if has_transaction_id:
        _require_non_empty_string(
            arguments, "transactionId", "arguments", required=True
        )
        if set(arguments) != {"transactionId"}:
            raise ToolInputError(
                "confirm with transactionId only; do not resend files or options"
            )
        return
    if has_cancellation_id:
        _require_non_empty_string(
            arguments, "cancelTransactionId", "arguments", required=True
        )
        if set(arguments) != {"cancelTransactionId"}:
            raise ToolInputError(
                "cancel with cancelTransactionId only"
            )
        return

    for key in ("dryRun", "autoMatch", "autoEolMatch", "fuzzy"):
        _validate_boolean(arguments, key, "arguments")
    _validate_positive_integer(
        arguments, "maxBytes", "arguments", MAX_FILE_BYTES
    )
    if "fuzzyWorkers" in arguments:
        workers = arguments["fuzzyWorkers"]
        if workers != "auto" and (
            isinstance(workers, bool)
            or not isinstance(workers, int)
            or workers < 1
            or workers > core._FUZZY_MAX_WORKERS
        ):
            raise ToolInputError(
                "fuzzyWorkers must be auto or an integer from 1 to 8"
            )
    files = _require_files(arguments)
    operation_count = 0
    for index, item in enumerate(files):
        operation_count += _validate_transaction_file(
            item, index, require_expected_sha256
        )
        if operation_count > MAX_TOTAL_OPERATIONS:
            raise ToolInputError(
                "files must contain at most "
                f"{MAX_TOTAL_OPERATIONS} operations in total"
            )


def _prune_pending_transactions(now: Optional[float] = None) -> None:
    current = time.monotonic() if now is None else now
    expired = [
        transaction_id
        for transaction_id, item in _PENDING_TRANSACTIONS.items()
        if item["expiresAt"] <= current
    ]
    for transaction_id in expired:
        _PENDING_TRANSACTIONS.pop(transaction_id, None)


def _prepared_output_bytes(prepared: Any) -> Optional[int]:
    output_bytes = getattr(prepared, "output_bytes", None)
    if type(output_bytes) is int and output_bytes >= 0:
        return output_bytes

    plans = getattr(prepared, "plans", None)
    if not isinstance(plans, (list, tuple)):
        return None
    total = 0
    for plan in plans:
        if not isinstance(plan, dict):
            return None
        output = plan.get("output")
        if not isinstance(output, bytes):
            return None
        total += len(output)
    return total


def _json_bytes(value: Any) -> bytes:
    text = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(
            value,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("ascii")


def _json_string_size_with_limit(value: str, limit: int) -> Optional[int]:
    """Return an ensure-ASCII JSON string-size upper bound without copying it."""
    minimum_size = len(value) + 2
    if minimum_size > limit:
        return None
    if (
        value.isascii()
        and value.isprintable()
        and '"' not in value
        and "\\" not in value
    ):
        return minimum_size

    size = 2
    for character in value:
        codepoint = ord(character)
        if character in ('"', "\\") or character in "\b\f\n\r\t":
            increment = 2
        elif codepoint < 0x20 or 0x7F <= codepoint <= 0xFFFF:
            increment = 6
        elif codepoint > 0xFFFF:
            increment = 12
        else:
            increment = 1
        size += increment
        if size > limit:
            return None
    return size


def _json_size_with_limit(
    value: Any,
    limit: int,
    seen: Optional[set] = None,
) -> Optional[int]:
    """Measure a compact-JSON size upper bound without a large serialization."""
    if limit < 0:
        return None
    if value is None:
        return 4 if limit >= 4 else None
    if value is True:
        return 4 if limit >= 4 else None
    if value is False:
        return 5 if limit >= 5 else None
    if isinstance(value, str):
        return _json_string_size_with_limit(value, limit)
    if isinstance(value, int):
        size = len(str(value))
        return size if size <= limit else None
    if isinstance(value, float):
        rendered = json.dumps(
            value, ensure_ascii=True, allow_nan=False, separators=(",", ":")
        )
        size = len(rendered)
        return size if size <= limit else None

    if not isinstance(value, (dict, list, tuple)):
        raise TypeError(
            f"Object of type {type(value).__name__} is not JSON serializable"
        )
    if seen is None:
        seen = set()
    identity = id(value)
    if identity in seen:
        raise ValueError("Circular reference detected")
    seen.add(identity)
    try:
        size = 2
        if size > limit:
            return None
        if isinstance(value, dict):
            iterator = value.items()
        else:
            iterator = ((None, item) for item in value)
        for index, (key, item) in enumerate(iterator):
            if index:
                size += 1
            if isinstance(value, dict):
                if not isinstance(key, str):
                    raise TypeError("JSON object keys must be strings")
                key_size = _json_string_size_with_limit(key, limit - size)
                if key_size is None:
                    return None
                size += key_size + 1
            item_size = _json_size_with_limit(item, limit - size, seen)
            if item_size is None:
                return None
            size += item_size
            if size > limit:
                return None
        return size
    finally:
        seen.remove(identity)


def _encode_pending_arguments(arguments: Dict[str, Any]) -> bytes:
    cached_arguments = dict(arguments)
    cached_arguments["dryRun"] = False
    try:
        return _json_bytes(cached_arguments)
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ToolInputError(
            f"dryRun transaction cannot be cached: {exc}"
        ) from exc


def _pending_total_bytes() -> int:
    return sum(
        int(item.get("sizeBytes", 0))
        for item in _PENDING_TRANSACTIONS.values()
    )


def _remember_pending_transaction(
    arguments: Dict[str, Any],
    prepared: Any = None,
    workspace_roots: Tuple[str, ...] = (),
) -> str:
    now = time.monotonic()
    _prune_pending_transactions(now)

    cached_prepared = None
    cached_arguments_json = None
    prepared_bytes = (
        _prepared_output_bytes(prepared) if prepared is not None else None
    )
    prepared_size = getattr(prepared, "retained_bytes", None)
    if (
        prepared_bytes is not None
        and prepared_bytes <= MAX_PENDING_PREPARED_OUTPUT_BYTES
        and type(prepared_size) is int
        and prepared_size >= prepared_bytes
        and prepared_size + PENDING_TRANSACTION_OVERHEAD_BYTES
        <= MAX_PENDING_TRANSACTION_BYTES
    ):
        cached_prepared = prepared
        retained_bytes = (
            prepared_size + PENDING_TRANSACTION_OVERHEAD_BYTES
        )
    else:
        cached_arguments_json = _encode_pending_arguments(arguments)
        retained_bytes = (
            len(cached_arguments_json)
            + PENDING_TRANSACTION_OVERHEAD_BYTES
        )

    if (
        retained_bytes > MAX_PENDING_TRANSACTION_BYTES
        or retained_bytes > MAX_PENDING_TOTAL_BYTES
    ):
        raise ToolExecutionError(
            "dryRun transaction exceeds the pending confirmation cache limit"
        )

    if (
        len(_PENDING_TRANSACTIONS) >= MAX_PENDING_TRANSACTIONS
        or _pending_total_bytes() + retained_bytes
        > MAX_PENDING_TOTAL_BYTES
    ):
        raise ToolExecutionError(
            "pending confirmation cache is full; confirm or wait for an "
            "existing transactionId before retrying dryRun"
        )
    transaction_id = (
        "tx_" + SERVER_INSTANCE_ID + "_" + secrets.token_urlsafe(24)
    )
    _PENDING_TRANSACTIONS[transaction_id] = {
        "expiresAt": now + PENDING_TRANSACTION_TTL_SECONDS,
        "argumentsJson": cached_arguments_json,
        "prepared": cached_prepared,
        "sizeBytes": retained_bytes,
        "detail": arguments.get("detail", "full"),
        "workspaceRoots": tuple(workspace_roots),
    }
    return transaction_id


def _consume_pending_transaction(transaction_id: str) -> Dict[str, Any]:
    _prune_pending_transactions()
    pending = _PENDING_TRANSACTIONS.pop(transaction_id, None)
    if pending is None:
        parts = transaction_id.split("_", 2)
        if (
            len(parts) == 3
            and parts[0] == "tx"
            and re.fullmatch(r"[0-9a-f]{16}", parts[1])
            and parts[1] != SERVER_INSTANCE_ID
        ):
            raise ToolExecutionError(
                "transactionId belongs to a different MCP server "
                "instance; run dryRun again in this tool session",
                reason="transaction_server_instance_mismatch",
                details={
                    "transactionServerInstanceId": parts[1],
                    "serverInstanceId": SERVER_INSTANCE_ID,
                    "transactionIdConsumed": False,
                    "statRequired": False,
                    "recommendedAction": {
                        "type": "run_new_dry_run",
                        "confidence": 0.99,
                    },
                },
            )
        raise ToolExecutionError(
            "unknown or expired transactionId; run dryRun again"
        )
    return pending


def _session_cache_key(file_value: str, follow_symlink: bool = False) -> str:
    abs_path = os.path.abspath(file_value)
    if follow_symlink:
        try:
            abs_path = os.path.realpath(abs_path)
        except OSError:
            pass
    return os.path.normcase(abs_path)


def _put_session_cache_entry(
    key: str, sha256: str, summary_item: Dict[str, Any]
) -> None:
    entry: Dict[str, Any] = {"sha256": sha256}
    for field in ("encoding", "lineEnding", "sizeBytes"):
        value = summary_item.get(field)
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            entry[field] = value
    _SESSION_HASH_CACHE.pop(key, None)
    _SESSION_HASH_CACHE[key] = entry
    while len(_SESSION_HASH_CACHE) > MAX_SESSION_HASH_CACHE_ENTRIES:
        _SESSION_HASH_CACHE.popitem(last=False)


def _evict_session_cache_keys(keys: FrozenSet[str]) -> None:
    for key in keys:
        _SESSION_HASH_CACHE.pop(key, None)


def _is_valid_digest(value: Any) -> bool:
    return isinstance(value, str) and _SHA256_RE.fullmatch(value) is not None


def _remember_stat_session_cache(summary: Dict[str, Any]) -> None:
    files = summary.get("files")
    if not isinstance(files, list):
        return
    for item in files:
        if (
            isinstance(item, dict)
            and isinstance(item.get("file"), str)
            and item["file"]
            and _is_valid_digest(item.get("sha256"))
        ):
            key = _session_cache_key(item["file"], False)
            _put_session_cache_entry(key, item["sha256"], item)


def _prepared_plan_cache_keys(plan: Any) -> Tuple[str, ...]:
    keys: List[str] = []
    path_value = getattr(plan, "path", None)
    if isinstance(path_value, str) and path_value:
        keys.append(_session_cache_key(path_value, False))
    if not bool(getattr(plan, "follow_symlink", False)):
        requested_path = getattr(plan, "requested_path", None)
        if isinstance(requested_path, str) and requested_path:
            key = _session_cache_key(requested_path, False)
            if key not in keys:
                keys.append(key)
    return tuple(keys)


def _transaction_file_cache_keys(
    item: Dict[str, Any],
    req_item: Optional[Dict[str, Any]],
    prepared: Any,
    index: int,
) -> Tuple[str, ...]:
    if prepared is not None and index < len(prepared.plans):
        return _prepared_plan_cache_keys(prepared.plans[index])
    path_value = item.get("path")
    if not isinstance(path_value, str) or not path_value:
        path_value = item.get("file")
    if (
        (not isinstance(path_value, str) or not path_value)
        and req_item is not None
    ):
        path_value = req_item.get("file")
    if not isinstance(path_value, str) or not path_value:
        return ()
    follow = False
    if (
        req_item is not None
        and isinstance(req_item.get("followSymlink"), bool)
    ):
        follow = req_item["followSymlink"]
    keys = [_session_cache_key(path_value, follow)]
    if not follow and req_item is not None:
        requested_path = req_item.get("file")
        if isinstance(requested_path, str) and requested_path:
            key = _session_cache_key(requested_path, False)
            if key not in keys:
                keys.append(key)
    return tuple(keys)


def _remember_transaction_session_cache(
    summary: Dict[str, Any],
    prepared: Any,
    arguments: Dict[str, Any],
) -> FrozenSet[str]:
    files = summary.get("files")
    if not isinstance(files, list):
        return frozenset()
    req_files = arguments.get("files")
    remembered: List[str] = []
    for index, item in enumerate(files):
        if not isinstance(item, dict):
            continue
        req_item = (
            req_files[index]
            if isinstance(req_files, list)
            and index < len(req_files)
            and isinstance(req_files[index], dict)
            else None
        )
        keys = _transaction_file_cache_keys(item, req_item, prepared, index)
        if item.get("removed") is True:
            _evict_session_cache_keys(frozenset(keys))
            for key in keys:
                if key not in remembered:
                    remembered.append(key)
            continue
        if not _is_valid_digest(item.get("sha256")):
            continue
        for key in keys:
            _put_session_cache_entry(key, item["sha256"], item)
            if key not in remembered:
                remembered.append(key)
    return frozenset(remembered)


def _transaction_argument_cache_keys(arguments: Any) -> FrozenSet[str]:
    keys: List[str] = []
    if not isinstance(arguments, dict):
        return frozenset()
    files = arguments.get("files")
    if not isinstance(files, list):
        return frozenset()
    for entry in files:
        if not isinstance(entry, dict):
            continue
        path_value = entry.get("file")
        if not isinstance(path_value, str) or not path_value:
            continue
        fs = entry.get("followSymlink")
        follow = fs if isinstance(fs, bool) else False
        for key in (
            _session_cache_key(path_value, follow),
            _session_cache_key(path_value, True),
        ):
            if key not in keys:
                keys.append(key)
    return frozenset(keys)


def _extract_request_cache_keys(
    name: str, arguments: Any, summary: Any = None
) -> Optional[FrozenSet[str]]:
    try:
        pairs: List[Tuple[str, bool]] = []
        if isinstance(summary, dict) and isinstance(summary.get("files"), list):
            for item in summary["files"]:
                if isinstance(item, dict):
                    path_val = item.get("path")
                    if not isinstance(path_val, str) or not path_val:
                        path_val = item.get("file")
                    if isinstance(path_val, str) and path_val:
                        fs = item.get("followSymlink")
                        pairs.append((path_val, fs if isinstance(fs, bool) else False))
        if isinstance(arguments, dict):
            files = arguments.get("files")
            if isinstance(files, list):
                for entry in files:
                    if isinstance(entry, str) and entry:
                        pairs.append((entry, False))
                    elif isinstance(entry, dict):
                        fv = entry.get("file")
                        if isinstance(fv, str) and fv:
                            fs = entry.get("followSymlink")
                            pairs.append((fv, fs if isinstance(fs, bool) else False))
            fv = arguments.get("file")
            if isinstance(fv, str) and fv:
                pairs.append((fv, False))
        if not pairs:
            return None
        return frozenset(_session_cache_key(p, f) for p, f in pairs)
    except Exception:
        return None


def _pending_cache_keys(pending: Dict[str, Any]) -> Optional[FrozenSet[str]]:
    try:
        prepared = pending.get("prepared")
        if prepared is not None and getattr(prepared, "plans", None):
            keys: List[str] = []
            for plan in prepared.plans:
                for key in _prepared_plan_cache_keys(plan):
                    if key not in keys:
                        keys.append(key)
            return frozenset(keys)
        raw = pending.get("argumentsJson")
        if isinstance(raw, bytes):
            cached_args = json.loads(raw)
            return _extract_request_cache_keys("safe_edit_transaction", cached_args)
    except Exception:
        pass
    return None


def _materialize_transaction_hashes(
    arguments: Dict[str, Any]
) -> Tuple[Dict[str, Any], bool]:
    files = arguments.get("files")
    if not isinstance(files, list):
        return arguments, False

    new_files: List[Any] = []
    missing: List[str] = []
    used_cache = False
    for item in files:
        if not isinstance(item, dict):
            new_files.append(item)
            continue
        file_value = item.get("file")
        if not isinstance(file_value, str) or not file_value:
            new_files.append(item)
            continue
        action = item.get("action")
        needs_hash = action in ("edit", "batch", "remove") or (
            action is None
            and isinstance(item.get("operations"), list)
            and "text" not in item
        )
        if not needs_hash or "expectedSha256" in item:
            new_files.append(item)
            continue
        fs = item.get("followSymlink")
        follow = fs if isinstance(fs, bool) else False
        entry = _SESSION_HASH_CACHE.get(_session_cache_key(file_value, follow))
        if entry is not None and _is_valid_digest(entry.get("sha256")):
            copied = dict(item)
            copied["expectedSha256"] = entry["sha256"]
            new_files.append(copied)
            used_cache = True
        else:
            new_files.append(item)
            missing.append(file_value)

    if missing:
        shown = ", ".join(path[:100] for path in missing[:3])
        raise ToolExecutionError(
            "missing expectedSha256 and no session hash cache entry for "
            f"{len(missing)} file(s); call safe_edit_stat first: {shown}",
            reason="hash_guard_required",
            details={
                "failureClass": "RE_READ_REQUIRED",
                "statRequired": True,
                "written": False,
                "partialWrite": False,
                "missingSha256Files": missing[:16],
                "recommendedAction": {
                    "type": "run_safe_edit_stat",
                    "confidence": 0.99,
                },
            },
        )

    materialized = dict(arguments)
    materialized["files"] = new_files
    return materialized, used_cache


def _resolve_serialization_eviction_keys(
    name: str,
    arguments: Any,
    error: Optional[BaseException] = None,
    summary: Any = None,
) -> Optional[FrozenSet[str]]:
    keys = getattr(error, "_session_cache_keys", None) if error is not None else None
    if keys is not None:
        return keys
    return _extract_request_cache_keys(name, arguments, summary)


def _apply_serialization_cache_cleanup(keys: Optional[FrozenSet[str]]) -> None:
    try:
        if keys is None:
            _SESSION_HASH_CACHE.clear()
        else:
            _evict_session_cache_keys(keys)
    except Exception:
        pass


def _set_positive_int(
    args: Any,
    arguments: Dict[str, Any],
    source: str,
    target: str,
    maximum: Optional[int] = None,
) -> None:
    if source not in arguments:
        return
    value = arguments[source]
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ToolInputError(f"{source} must be a positive integer")
    if maximum is not None and value > maximum:
        raise ToolInputError(f"{source} must be at most {maximum}")
    setattr(args, target, value)


def _set_finite_number(
    args: Any,
    arguments: Dict[str, Any],
    source: str,
    target: str,
    maximum: Optional[float] = None,
    allow_zero: bool = False,
) -> None:
    if source not in arguments:
        return
    value = arguments[source]
    requirement = "non-negative" if allow_zero else "positive"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolInputError(
            f"{source} must be a finite {requirement} number"
        )
    try:
        number = float(value)
    except (OverflowError, ValueError):
        raise ToolInputError(
            f"{source} must be a finite {requirement} number"
        ) from None
    if (
        not math.isfinite(number)
        or number < 0
        or (number == 0 and not allow_zero)
    ):
        raise ToolInputError(
            f"{source} must be a finite {requirement} number"
        )
    if maximum is not None and number > maximum:
        raise ToolInputError(f"{source} must be at most {maximum:g}")
    setattr(args, target, number)


def _configure_common(args: Any, arguments: Dict[str, Any]) -> None:
    _set_positive_int(
        args, arguments, "maxBytes", "max_bytes", MAX_FILE_BYTES
    )
    _set_finite_number(
        args,
        arguments,
        "lockTimeout",
        "lock_timeout",
        MAX_LOCK_TIMEOUT_SECONDS,
        allow_zero=True,
    )
    _set_finite_number(
        args,
        arguments,
        "lockStaleSeconds",
        "lock_stale_seconds",
        allow_zero=True,
    )


def _configure_match_options(
    args: Any, arguments: Dict[str, Any]
) -> None:
    for source, target, default in (
        ("autoMatch", "auto_match", False),
        ("autoEolMatch", "auto_eol_match", True),
        ("fuzzy", "fuzzy", False),
    ):
        value = arguments.get(source, default)
        if not isinstance(value, bool):
            raise ToolInputError(f"{source} must be a boolean")
        setattr(args, target, value)

    if "fuzzyWorkers" not in arguments:
        return
    value = arguments["fuzzyWorkers"]
    if value == "auto":
        args.fuzzy_workers = "auto"
        return
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 1
        or value > core._FUZZY_MAX_WORKERS
    ):
        raise ToolInputError(
            "fuzzyWorkers must be auto or an integer from 1 to 8"
        )
    args.fuzzy_workers = value


def _transaction_has_remove(arguments: Dict[str, Any]) -> bool:
    files = arguments.get("files")
    if not isinstance(files, list):
        return False
    return any(
        isinstance(item, dict) and item.get("action") == "remove"
        for item in files
    )


def _resolve_workspace_roots(values: Any) -> Tuple[str, ...]:
    candidates = (os.getcwd(),) if values is None else values
    if isinstance(candidates, (str, os.PathLike)):
        candidates = (candidates,)
    home = os.path.realpath(os.path.expanduser("~"))
    roots: List[str] = []
    for value in candidates:
        if not isinstance(value, (str, os.PathLike)) or not os.fspath(value):
            raise ToolInputError("workspace roots must be non-empty paths")
        root = os.path.realpath(os.path.abspath(os.fspath(value)))
        if not os.path.isdir(root):
            problem = f"workspace root is not a directory: {root}"
        elif os.path.dirname(root) == root or root == home:
            problem = (
                "workspace root cannot be a filesystem root or the "
                f"user home directory: {root}"
            )
        else:
            problem = None
        if problem is not None:
            raise ToolExecutionError(
                problem,
                reason="workspace_root_invalid",
                details={
                    "written": False,
                    "statRequired": False,
                    "recommendedAction": {
                        "type": "configure_workspace_root",
                        "confidence": 1.0,
                    },
                },
            )
        if root not in roots:
            roots.append(root)
    return tuple(roots)


def execute_tool(
    name: str,
    raw_arguments: Any,
    *,
    workspace_roots: Any = None,
    _cache_keys_out: Optional[List[FrozenSet[str]]] = None,
) -> Dict[str, Any]:
    """Execute one tool call with an already-decoded request object."""
    _prune_pending_transactions()
    arguments = _require_arguments(raw_arguments)
    started = time.perf_counter_ns()

    if name == "safe_edit_preflight":
        _validate_preflight_arguments(arguments)
        args = _fresh_args("preflight")
        file_value = arguments.get("file")
        if file_value is not None and (
            not isinstance(file_value, str) or not file_value
        ):
            raise ToolInputError("file must be a non-empty string")
        args.file = file_value
        summary = _run_tool_stage(
            lambda: core.run_preflight(args),
            failure_stage="preflight_execution",
            write_attempted=False,
        )
    elif name == "safe_edit_stat":
        _validate_stat_arguments(arguments)
        args = _fresh_args("stat-many")
        _configure_common(args, arguments)
        payload: Dict[str, Any] = {"files": _require_files(arguments)}
        if "encoding" in arguments:
            encoding = arguments["encoding"]
            if not isinstance(encoding, str) or not encoding:
                raise ToolInputError("encoding must be a non-empty string")
            payload["encoding"] = encoding
        if "totalMaxChars" in arguments:
            payload["totalMaxChars"] = arguments["totalMaxChars"]
        summary = _run_tool_stage(
            lambda: core.run_stat_many_payload(args, payload),
            failure_stage="stat_execution",
            write_attempted=False,
        )
        _remember_stat_session_cache(summary)
    elif name == "safe_edit_transaction":
        trusted_workspace_roots: Tuple[str, ...] = ()
        arguments = _normalize_transaction_arguments(arguments)
        _validate_transaction_arguments(
            arguments, require_expected_sha256=False
        )
        arguments, session_cache_used = _materialize_transaction_hashes(
            arguments
        )
        _validate_transaction_arguments(arguments)
        cancellation_id = arguments.get("cancelTransactionId")
        if cancellation_id is not None:
            _run_tool_stage(
                lambda: _consume_pending_transaction(cancellation_id),
                failure_stage="cancellation_cache_lookup",
                write_attempted=False,
                transaction_id_consumed=None,
            )
            return {
                "ok": True,
                "command": "transaction",
                "cancelled": True,
                "transactionId": cancellation_id,
                "transactionIdConsumed": True,
                "written": False,
                "transport": "mcp-structured",
                "serverInstanceId": SERVER_INSTANCE_ID,
                "elapsedMs": round(
                    (time.perf_counter_ns() - started) / 1_000_000, 3
                ),
            }

        tx_cache_keys: Optional[FrozenSet[str]] = frozenset()
        is_preview = False
        pending = None
        prepared = None
        try:
            confirmation_id = arguments.get("transactionId")
            if confirmation_id is not None:
                if (
                    not isinstance(confirmation_id, str)
                    or not confirmation_id
                ):
                    raise ToolInputError(
                        "transactionId must be a non-empty string"
                    )
                if set(arguments) != {"transactionId"}:
                    raise ToolInputError(
                        "confirm with transactionId only; do not resend files or options"
                    )
                pending = _run_tool_stage(
                    lambda: _consume_pending_transaction(confirmation_id),
                    failure_stage="confirmation_cache_lookup",
                    write_attempted=False,
                )
                prepared = pending.get("prepared")
                trusted_workspace_roots = tuple(
                    pending.get("workspaceRoots") or ()
                )
                tx_cache_keys = _pending_cache_keys(pending)
                if prepared is None:
                    arguments_json = pending.get("argumentsJson")
                    if not isinstance(arguments_json, bytes):
                        raise ToolInternalError(
                            RuntimeError("cached transaction is invalid"),
                            failure_stage="confirmation_cache_restore",
                            write_attempted=False,
                            transaction_id_consumed=True,
                        )
                    arguments = _run_tool_stage(
                        lambda: _require_arguments(json.loads(arguments_json)),
                        failure_stage="confirmation_cache_restore",
                        write_attempted=False,
                        transaction_id_consumed=True,
                    )
                    _run_tool_stage(
                        lambda: _validate_transaction_arguments(arguments),
                        failure_stage="confirmation_cache_restore",
                        write_attempted=False,
                        transaction_id_consumed=True,
                    )
                    if tx_cache_keys is None:
                        tx_cache_keys = _extract_request_cache_keys(
                            "safe_edit_transaction", arguments
                        )
            else:
                tx_cache_keys = _extract_request_cache_keys(
                    "safe_edit_transaction", arguments
                )
                is_preview = arguments.get("dryRun", False) is True
                if _transaction_has_remove(arguments):
                    if not is_preview:
                        raise ToolExecutionError(
                            "remove requires dryRun:true preview, then "
                            "confirm with only transactionId",
                            reason="remove_preview_required",
                            details={
                                "written": False,
                                "partialWrite": False,
                                "statRequired": False,
                                "recommendedAction": {
                                    "type": "run_safe_edit_dry_run",
                                    "confidence": 1.0,
                                },
                            },
                        )
                    trusted_workspace_roots = _resolve_workspace_roots(
                        workspace_roots
                    )

            if prepared is not None:
                summary = _run_tool_stage(
                    lambda: core.commit_prepared_transaction(prepared),
                    failure_stage="transaction_commit",
                    write_attempted=None,
                    transaction_id_consumed=True,
                )
            else:
                args = _fresh_args("transaction")
                _configure_common(args, arguments)
                _configure_match_options(args, arguments)
                dry_run = arguments.get("dryRun", False)
                if not isinstance(dry_run, bool):
                    raise ToolInputError("dryRun must be a boolean")
                args.dry_run = dry_run
                summary = _run_tool_stage(
                    lambda: core.run_transaction_payload(
                        args,
                        {"files": _require_files(arguments)},
                        trusted_workspace_roots=trusted_workspace_roots,
                    ),
                    failure_stage=(
                        "transaction_preview"
                        if dry_run
                        else "transaction_commit"
                    ),
                    write_attempted=False if dry_run else None,
                    transaction_id_consumed=(
                        True if confirmation_id is not None else False
                    ),
                )
                if dry_run:
                    transaction_id = _run_tool_stage(
                        lambda: _remember_pending_transaction(
                            arguments,
                            getattr(args, "_prepared_transaction", None),
                            trusted_workspace_roots,
                        ),
                        failure_stage="confirmation_cache_store",
                        write_attempted=False,
                    )
                    summary["transactionId"] = transaction_id
                    summary["transactionExpiresInSeconds"] = (
                        PENDING_TRANSACTION_TTL_SECONDS
                    )

            if confirmation_id is not None:
                summary["transactionId"] = confirmation_id
                summary["confirmed"] = True
            if confirmation_id is not None or not summary.get("dryRun", True):
                remembered_keys = _remember_transaction_session_cache(
                    summary, prepared, arguments
                )
                if _cache_keys_out is not None and remembered_keys:
                    _cache_keys_out.append(remembered_keys)
            if session_cache_used:
                summary["sessionCacheUsed"] = True
        except Exception as err:
            if isinstance(err, (ToolInputError, ToolExecutionError)):
                evict = False
            elif isinstance(err, core.SafeEditError):
                evict = False if is_preview else (
                    _write_state_from_core_error(err) is not False
                )
            elif isinstance(err, ToolInternalError):
                evict = err.write_attempted is not False
            else:
                evict = True
            eviction_keys = tx_cache_keys
            extra_keys = _transaction_argument_cache_keys(arguments)
            if extra_keys:
                eviction_keys = (
                    extra_keys
                    if eviction_keys is None
                    else eviction_keys | extra_keys
                )
            try:
                if evict and eviction_keys is not None:
                    _evict_session_cache_keys(eviction_keys)
                if eviction_keys is not None:
                    setattr(err, "_session_cache_keys", eviction_keys)
            except Exception:
                pass
            raise
    else:
        raise ToolInputError(f"unknown tool: {name}")

    result = dict(summary)
    result["transport"] = "mcp-structured"
    result["serverInstanceId"] = SERVER_INSTANCE_ID
    result["elapsedMs"] = round(
        (time.perf_counter_ns() - started) / 1_000_000, 3
    )
    return result


def _compact_compatibility_preview(
    summary: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    files = summary.get("files")
    if summary.get("command") != "transaction" or not isinstance(files, list):
        return None
    previews = []
    for item in files:
        if not isinstance(item, dict):
            return None
        preview = {
            key: item[key]
            for key in (
                "file",
                "written",
                "skipped",
                "sha256",
                "resultSha256",
            )
            if key in item
        }
        if item.get("removed"):
            preview.pop("sha256", None)
            preview.update(
                _result_fields(item, ("removed", "removedSha256"))
            )
        elif item.get("wouldRemove"):
            preview.pop("sha256", None)
            preview["wouldRemove"] = True
        diff = item.get("diff")
        if isinstance(diff, str) and diff:
            preview["diff"] = diff
            preview["diffMode"] = "compact"
            preview["diffTruncated"] = bool(item.get("diffTruncated"))
        previews.append(preview)
    return {
        "files": previews,
        "diffBudget": core._apply_transaction_diff_budget(previews),
    }


def _bounded_compat_text(value: Any, max_chars: int) -> Optional[str]:
    if not isinstance(value, str):
        return None
    if len(value) <= max_chars:
        return value
    return value[:max_chars] + "..."


def _compat_small_value(value: Any) -> Any:
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is float:
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return _bounded_compat_text(value, MAX_COMPAT_LABEL_CHARS)
    return None


def _compact_compatibility_error(
    error: Any,
) -> Optional[Dict[str, Any]]:
    if not isinstance(error, dict):
        return None
    preview: Dict[str, Any] = {}
    for key in ("type", "reason"):
        text = _bounded_compat_text(error.get(key), MAX_COMPAT_LABEL_CHARS)
        if text is not None:
            preview[key] = text
    message = error.get("message")
    if isinstance(message, str):
        if len(message) <= MAX_COMPAT_ERROR_MESSAGE_CHARS:
            preview["message"] = message
        else:
            preview["messageOmitted"] = True
            preview["messageChars"] = len(message)
    return preview or None


def _compact_compatibility_recommended_action(
    action: Any,
) -> Optional[Dict[str, Any]]:
    if not isinstance(action, dict):
        return None
    preview: Dict[str, Any] = {}
    action_type = _bounded_compat_text(
        action.get("type"), MAX_COMPAT_LABEL_CHARS
    )
    if action_type is not None:
        preview["type"] = action_type
    confidence = action.get("confidence")
    if type(confidence) is int:
        preview["confidence"] = confidence
    elif type(confidence) is float and math.isfinite(confidence):
        preview["confidence"] = confidence
    return preview or None


def _compact_compatibility_retry_strategy(
    strategy: Any,
) -> Optional[Dict[str, Any]]:
    if not isinstance(strategy, dict):
        return None
    preview: Dict[str, Any] = {}
    sources = [strategy]
    patch = strategy.get("argumentsPatch")
    if isinstance(patch, dict):
        sources.append(patch)
    for source in sources:
        for key in COMPAT_RETRY_FIELDS:
            if key in preview or key not in source:
                continue
            value = source[key]
            if key == "expectedSha256":
                text = _bounded_compat_text(value, 64)
                if text is not None:
                    preview[key] = text
            elif type(value) is bool:
                preview[key] = value
    return preview or None


def _compact_compatibility_stat_files(
    summary: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    command = summary.get("command")
    if command == "stat":
        items: List[Any] = [summary]
    elif command == "stat-many":
        files = summary.get("files")
        if not isinstance(files, list):
            return None
        items = files
    else:
        return None
    previews: List[Dict[str, Any]] = []
    used_bytes = 0
    has_read = any(
        isinstance(item, dict) and "readWindow" in item for item in items
    )
    if has_read:
        for item in items:
            if not isinstance(item, dict):
                break
            preview: Dict[str, Any] = {}
            file_path = _bounded_compat_text(
                item.get("file"), MAX_COMPAT_FILE_CHARS
            )
            if file_path is not None:
                preview["file"] = file_path
            if item.get("ok") is False:
                preview["ok"] = False
                error = _compact_compatibility_error(item.get("error"))
                if error is not None:
                    preview["error"] = error
            sha256 = _bounded_compat_text(item.get("sha256"), 64)
            if sha256 is not None:
                preview["sha256"] = sha256
            for key in ("encoding", "lineEnding"):
                val = _bounded_compat_text(
                    item.get(key), MAX_COMPAT_LABEL_CHARS
                )
                if val is not None:
                    preview[key] = val
            if isinstance(item.get("readWindow"), dict):
                preview["readWindow"] = item["readWindow"]
            if item.get("contentOmittedByBudget"):
                preview["contentOmittedByBudget"] = True
            if not preview:
                break
            separator = 1 if previews else 0
            budget_left = MAX_COMPAT_READ_FILES_BYTES - used_bytes - separator
            base_size = _json_size_with_limit(preview, budget_left)
            if base_size is None:
                break
            if isinstance(item.get("content"), str):
                cand = dict(preview)
                cand["content"] = item["content"]
                cand_size = _json_size_with_limit(cand, budget_left)
                if cand_size is not None:
                    used_bytes += cand_size + separator
                    previews.append(cand)
                    continue
                preview["contentOmittedByBudget"] = True
                base_size = _json_size_with_limit(preview, budget_left)
                if base_size is None:
                    break
            used_bytes += base_size + separator
            previews.append(preview)
        return {
            "files": previews,
            "filesReturned": len(previews),
            "filesTotal": len(items),
            "filesTruncated": len(previews) < len(items),
        }
    for item in items:
        if not isinstance(item, dict):
            break
        preview: Dict[str, Any] = {}
        file_path = _bounded_compat_text(
            item.get("file"), MAX_COMPAT_FILE_CHARS
        )
        if file_path is not None:
            preview["file"] = file_path
        if item.get("ok") is False:
            preview["ok"] = False
            error = _compact_compatibility_error(item.get("error"))
            if error is not None:
                preview["error"] = error
        sha256 = _bounded_compat_text(item.get("sha256"), 64)
        if sha256 is not None:
            preview["sha256"] = sha256
        size_bytes = item.get("sizeBytes")
        if (
            type(size_bytes) is int
            and 0 <= size_bytes <= MAX_FILE_BYTES
        ):
            preview["sizeBytes"] = size_bytes
        if not preview:
            break
        separator = 1 if previews else 0
        entry_size = _json_size_with_limit(
            preview, MAX_COMPAT_FILES_BYTES - used_bytes - separator
        )
        if entry_size is None:
            break
        used_bytes += entry_size + separator
        previews.append(preview)
    return {
        "files": previews,
        "filesReturned": len(previews),
        "filesTotal": len(items),
        "filesTruncated": len(previews) < len(items),
    }


def _result_fields(value: Dict[str, Any], fields: tuple) -> Dict[str, Any]:
    return {key: value[key] for key in fields if key in value}


def _compact_success_result(summary: Dict[str, Any]) -> Dict[str, Any]:
    command = summary.get("command")
    files = summary.get("files")
    if command == "stat-many" and isinstance(files, list):
        compact_files = []
        for item in files:
            if not isinstance(item, dict):
                continue
            if item.get("ok") is False:
                compact_files.append(
                    _result_fields(
                        item,
                        (
                            "file",
                            "ok",
                            "error",
                            "failureReason",
                            "suggestedEncodings",
                            "recommendedAction",
                        ),
                    )
                )
                continue
            if "readWindow" not in item:
                compact_files.append(
                    _result_fields(
                        item, ("file", "ok", "sha256", "editStrategy")
                    )
                )
                continue
            entry = _result_fields(
                item,
                (
                    "file",
                    "ok",
                    "sha256",
                    "editStrategy",
                    "encoding",
                    "lineEnding",
                    "lineCount",
                    "content",
                    "contentOmittedByBudget",
                    "readWindow",
                ),
            )
            compact_files.append(entry)
        compact = _result_fields(
            summary,
            (
                "ok",
                "partial",
                "fileCount",
                "succeededFileCount",
                "failedFileCount",
            ),
        )
        compact["files"] = compact_files
        return compact
    if command != "transaction" or not isinstance(files, list):
        return summary

    compact = _result_fields(
        summary,
        (
            "ok",
            "dryRun",
            "written",
            "skipped",
            "cancelled",
            "transactionIdConsumed",
            "transactionId",
            "transactionExpiresInSeconds",
            "confirmed",
            "diffBudget",
            "sessionCacheUsed",
        ),
    )
    for key in (
        "rolledBack",
        "partialWrite",
        "rollbackConflict",
        "publishConflict",
        "rollbackErrors",
        "cleanupWarnings",
    ):
        if summary.get(key):
            compact[key] = summary[key]
    compact["files"] = []
    for item in files:
        if not isinstance(item, dict):
            continue
        compact_item = _result_fields(
            item,
            (
                "file",
                "written",
                "created",
                "skipped",
                "reason",
                "sha256",
                "resultSha256",
                "wouldCreate",
                "diff",
                "diffMode",
                "diffTruncated",
                "diffTruncatedBy",
                "diffOmitted",
            ),
        )
        if item.get("removed"):
            compact_item.update(
                _result_fields(item, ("removed", "removedSha256"))
            )
            compact_item.pop("sha256", None)
        elif item.get("wouldRemove"):
            compact_item["wouldRemove"] = True
            compact_item.pop("sha256", None)
        if (
            summary.get("dryRun")
            and not item.get("wouldRemove")
            and isinstance(item.get("operations"), list)
        ):
            compact_item["operations"] = [
                _result_fields(
                    operation,
                    ("index", "op", "changed", "matchStrategy"),
                )
                for operation in item["operations"]
                if isinstance(operation, dict)
            ]
        for key in ("rollbackErrors", "cleanupWarnings"):
            if item.get(key):
                compact_item[key] = item[key]
        compact["files"].append(compact_item)
    return compact


def _tool_result(
    summary: Dict[str, Any], *, detail: str = "full"
) -> Dict[str, Any]:
    if detail == "compact":
        summary = _compact_success_result(summary)
    compatibility_size = _json_size_with_limit(
        summary, MAX_COMPAT_TEXT_BYTES
    )
    if compatibility_size is not None:
        content_text = _json_bytes(summary).decode("utf-8")
    else:
        compatibility_summary: Dict[str, Any] = {
            "ok": summary.get("ok"),
            "command": summary.get("command"),
            "fileCount": summary.get("fileCount"),
            "written": summary.get("written"),
            "serverInstanceId": summary.get("serverInstanceId"),
            "truncated": True,
            "compatibilityTextLimitBytes": MAX_COMPAT_TEXT_BYTES,
        }
        for key in COMPAT_SMALL_FIELDS:
            if key not in summary or key in compatibility_summary:
                continue
            compatibility_summary[key] = _compat_small_value(
                summary[key]
            )
        if summary.get("transactionId") is not None:
            compatibility_summary["transactionId"] = summary[
                "transactionId"
            ]
        error_preview = _compact_compatibility_error(summary.get("error"))
        if error_preview is not None:
            compatibility_summary["error"] = error_preview
        action_preview = _compact_compatibility_recommended_action(
            summary.get("recommendedAction")
        )
        if action_preview is not None:
            compatibility_summary["recommendedAction"] = action_preview
        retry_preview = _compact_compatibility_retry_strategy(
            summary.get("retryStrategy")
        )
        if retry_preview is not None:
            compatibility_summary["retryStrategy"] = retry_preview
        files_preview = _compact_compatibility_stat_files(summary)
        if files_preview is not None:
            compatibility_summary.update(files_preview)
        else:
            preview = _compact_compatibility_preview(summary)
            if preview is not None:
                compatibility_summary.update(preview)
        content_text = _json_bytes(compatibility_summary).decode("utf-8")
    return {
        "content": [
            {
                "type": "text",
                "text": content_text,
            }
        ],
        "structuredContent": summary,
    }


def _tool_failure(error: Exception, command: str) -> Dict[str, Any]:
    if isinstance(error, core.SafeEditError):
        payload = core.build_error_payload(error, command=command)
    else:
        failure_reason = (
            getattr(error, "reason", "execution_error")
            if isinstance(error, ToolExecutionError)
            else "validation_error"
        )
        payload = {
            "ok": False,
            "command": command,
            "error": {
                "type": failure_reason,
                "message": str(error),
                "reason": failure_reason,
            },
            "failureReason": failure_reason,
            "written": False,
        }
        if isinstance(error, ToolExecutionError):
            payload.update(error.details)
    transaction_id_consumed = getattr(
        error, "_transaction_id_consumed", None
    )
    if transaction_id_consumed is not None:
        payload["transactionIdConsumed"] = transaction_id_consumed
    payload["transport"] = "mcp-structured"
    payload["serverInstanceId"] = SERVER_INSTANCE_ID
    error_payload = payload.get("error")
    if isinstance(error_payload, dict) and (
        payload.get("failureReason") == "validation_error"
        or error_payload.get("type") == "validation_error"
    ):
        allowed_fields = _TOP_LEVEL_FIELDS_BY_TOOL.get(command)
        if allowed_fields is not None:
            error_payload["allowedFields"] = list(allowed_fields)
        hint = getattr(error, "hint", None)
        if hint:
            error_payload["hint"] = hint
    result = _tool_result(payload)
    result["isError"] = True
    return result


def _write_state_from_core_error(error: Exception) -> Optional[bool]:
    written = getattr(error, "_transaction_written", None)
    partial_write = getattr(error, "_transaction_partial_write", None)
    if written is True or partial_write is True:
        return True
    if written is False and partial_write is False:
        return False
    return None


def _write_state_from_summary(summary: Any) -> Optional[bool]:
    if not isinstance(summary, dict):
        return None
    written = summary.get("written")
    if isinstance(written, bool):
        return written
    return None


def _infer_internal_failure_context(
    command: str, arguments: Any
) -> Dict[str, Any]:
    if command == "safe_edit_preflight":
        return {
            "failure_stage": "preflight_execution",
            "write_attempted": False,
            "transaction_id_consumed": False,
        }
    if command == "safe_edit_stat":
        return {
            "failure_stage": "stat_execution",
            "write_attempted": False,
            "transaction_id_consumed": False,
        }
    if isinstance(arguments, dict) and "cancelTransactionId" in arguments:
        return {
            "failure_stage": "transaction_cancellation",
            "write_attempted": False,
            "transaction_id_consumed": None,
        }
    if isinstance(arguments, dict) and arguments.get("dryRun") is True:
        return {
            "failure_stage": "transaction_preview",
            "write_attempted": False,
            "transaction_id_consumed": False,
        }
    if isinstance(arguments, dict) and "transactionId" in arguments:
        return {
            "failure_stage": "transaction_confirmation",
            "write_attempted": None,
            "transaction_id_consumed": None,
        }
    return {
        "failure_stage": "transaction_commit",
        "write_attempted": None,
        "transaction_id_consumed": False,
    }


def _safe_exception_metadata(error: Exception) -> Dict[str, Any]:
    metadata: Dict[str, Any] = {"type": type(error).__name__}
    if isinstance(error, OSError):
        if isinstance(error.errno, int):
            metadata["errno"] = error.errno
        winerror = getattr(error, "winerror", None)
        if isinstance(winerror, int):
            metadata["winerror"] = winerror
        if isinstance(error.strerror, str) and error.strerror:
            safe_strerror = error.strerror[:256]
            metadata["strerror"] = safe_strerror.replace(
                "\r", " "
            ).replace("\n", " ")
    return metadata


def _log_internal_failure(
    error: Exception,
    *,
    incident_id: str,
    command: str,
    failure_stage: str,
    write_attempted: Optional[bool],
    transaction_id_consumed: Optional[bool],
) -> None:
    try:
        frames = [
            {
                "file": os.path.basename(frame.filename),
                "line": frame.lineno,
                "function": frame.name,
            }
            for frame in traceback.extract_tb(error.__traceback__)[-8:]
        ]
        event = {
            "level": "error",
            "event": "safe_edit_internal_failure",
            "incidentId": incident_id,
            "serverInstanceId": SERVER_INSTANCE_ID,
            "command": command,
            "failureStage": failure_stage,
            "writeAttempted": write_attempted,
            "transactionIdConsumed": transaction_id_consumed,
            "exception": _safe_exception_metadata(error),
            "frames": frames,
        }
        sys.stderr.write(
            json.dumps(
                event,
                ensure_ascii=True,
                allow_nan=False,
                separators=(",", ":"),
            )
            + "\n"
        )
        sys.stderr.flush()
    except Exception:
        pass


def _internal_tool_failure(
    error: Exception,
    command: str,
    *,
    failure_stage: Optional[str] = None,
    write_attempted: Optional[bool] = None,
    transaction_id_consumed: Optional[bool] = False,
) -> Dict[str, Any]:
    if isinstance(error, ToolInternalError):
        cause = error.cause
        failure_stage = error.failure_stage
        write_attempted = error.write_attempted
        transaction_id_consumed = error.transaction_id_consumed
    else:
        cause = error
    stage = failure_stage or "tool_execution"
    incident_id = "se_" + secrets.token_hex(12)
    outcome_uncertain = write_attempted is not False
    if outcome_uncertain:
        recommended_action = {
            "type": "re_stat_and_retry_with_fresh_dry_run",
            "confidence": 0.95,
        }
        failure_class = "RE_READ_REQUIRED"
    else:
        recommended_action = {
            "type": "retry_with_fresh_request",
            "confidence": 0.85,
        }
        failure_class = "RETRYABLE"
    exception_metadata = _safe_exception_metadata(cause)
    payload: Dict[str, Any] = {
        "ok": False,
        "command": command,
        "error": {
            "type": "internal_execution_error",
            "message": (
                "unexpected internal failure during "
                f"{stage}; incidentId={incident_id}"
            ),
            "reason": "internal_execution_error",
            "incidentId": incident_id,
            "exceptionType": exception_metadata["type"],
            "failureStage": stage,
        },
        "failureReason": "internal_execution_error",
        "failureClass": failure_class,
        "failureStage": stage,
        "incidentId": incident_id,
        "exception": exception_metadata,
        "writeAttempted": write_attempted,
        "written": False if write_attempted is False else None,
        "rolledBack": False if write_attempted is False else None,
        "partialWrite": False if write_attempted is False else None,
        "outcomeUncertain": outcome_uncertain,
        "transactionIdConsumed": transaction_id_consumed,
        "statRequired": outcome_uncertain,
        "recommendedAction": recommended_action,
        "transport": "mcp-structured",
        "serverInstanceId": SERVER_INSTANCE_ID,
    }
    _log_internal_failure(
        cause,
        incident_id=incident_id,
        command=command,
        failure_stage=stage,
        write_attempted=write_attempted,
        transaction_id_consumed=transaction_id_consumed,
    )
    content_text = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    return {
        "content": [{"type": "text", "text": content_text}],
        "structuredContent": payload,
        "isError": True,
    }


FILE_ITEM_SCHEMA = {
    "type": ["string", "object"],
    "minLength": 1,
    "properties": {
        "file": {"type": "string", "minLength": 1},
        "encoding": {"type": "string", "minLength": 1},
        "inputEncoding": {"type": "string", "minLength": 1},
        "followSymlink": {"type": "boolean"},
        "maxBytes": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_FILE_BYTES,
        },
        "expectedSha256": {
            "type": "string",
            "pattern": "^[0-9a-fA-F]{64}$",
        },
        "read": {
            "type": "boolean",
            "description": (
                "Return a bounded text window and sha256 from the same "
                "file snapshot. Window fields require read: true."
            ),
        },
        "startLine": {
            "type": "integer",
            "minimum": 1,
            "description": (
                "First line of inclusive range; requires endLine. "
                "Mutually exclusive with aroundPattern."
            ),
        },
        "endLine": {
            "type": "integer",
            "minimum": 1,
            "description": "Last line of inclusive range; requires startLine."
        },
        "aroundPattern": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Literal single-line substring (not regex); window "
                "centers on its first match. Mutually exclusive with "
                "startLine/endLine."
            ),
        },
        "contextLines": {
            "type": "integer",
            "minimum": 0,
            "description": (
                "Lines above/below aroundPattern match (default 40); "
                "requires aroundPattern."
            ),
        },
        "maxLines": {
            "type": "integer",
            "minimum": 1,
            "maximum": core.STAT_READ_MAX_LINES,
            "description": "Per-file read window line limit.",
        },
        "maxChars": {
            "type": "integer",
            "minimum": 1,
            "maximum": core.STAT_READ_MAX_CHARS,
            "description": (
                "Per-file read window character limit; cannot exceed "
                "maxBytes."
            ),
        },
    },
    "required": ["file"],
    "additionalProperties": False,
}

TRANSACTION_OPERATION_SCHEMA = {
    "type": "object",
    "description": (
        "A structured safe-edit operation; use op to select the operation. "
        "Required fields per op: edit old+new; regex pattern+replacement; "
        "insert line+text; prepend/append text; delete line; delete-lines "
        "start+end or anchor_pattern; replace-lines text and start+end or "
        "anchor_pattern. Set expected_count on every edit before relaxed "
        "matching. Unknown fields and cross-field combinations are rejected."
    ),
    "properties": {
        "op": {
            "type": "string",
            "enum": [
                "edit",
                "regex",
                "insert",
                "prepend",
                "append",
                "delete",
                "replace-lines",
                "delete-lines",
            ],
            "description": (
                "edit needs old+new; regex needs pattern+replacement; insert "
                "needs line+text; prepend/append need text; delete needs line; "
                "delete-lines needs start+end or anchor_pattern; replace-lines "
                "needs text and start+end or anchor_pattern."
            ),
        },
        "old": {"type": "string", "description": "Text to replace (edit)."},
        "new": {"type": "string", "description": "Replacement text (edit)."},
        "expected_count": {
            "type": "integer",
            "minimum": 0,
            "description": (
                "Expected occurrence count; allowed only on edit and regex "
                "operations, never on line/insert operations."
            ),
        },
        "context_before": {"type": "string"},
        "context_after": {"type": "string"},
        "first": {"type": "boolean"},
        "no_op_ok": {"type": "boolean"},
        "pattern": {"type": "string", "description": "Regex pattern."},
        "replacement": {
            "type": "string",
            "description": "Regex replacement text.",
        },
        "flags": {"type": "string"},
        "count": {"type": "integer", "minimum": 0},
        "literal_replacement": {"type": "boolean"},
        "text": {
            "type": "string",
            "description": "Text for insert, prepend, append, replace-lines.",
        },
        "line": {"type": "integer", "minimum": 1},
        "start": {"type": "integer", "minimum": 1},
        "end": {"type": "integer", "minimum": 1},
        "anchor_pattern": {"type": "string", "minLength": 1},
        "anchor_occurrence": {"type": "integer", "minimum": 1},
        "offset_start": {
            "type": ["integer", "string"],
            "pattern": "^[+-]?\\d+$",
        },
        "offset_end": {
            "type": ["integer", "string"],
            "pattern": "^[+-]?\\d+$",
        },
        "preserve_indent": {
            "type": "boolean",
            "default": True,
            "description": (
                "For replace-lines, automatically preserve the replaced "
                "block's base indentation. Set false only for literal text."
            ),
        },
    },
    "required": ["op"],
    "additionalProperties": False,
}

TRANSACTION_ITEM_SCHEMA = {
    "type": "object",
    "description": (
        "Edit/batch an existing file with operations, create with text, "
        "encoding, and lineEnding, or remove with only file, action, and "
        "expectedSha256. Edit/remove hashes may come from the session cache. "
        "Remove requires user authorization, trusted workspace roots, and "
        "dryRun:true. Unknown keys and cross-field combinations are rejected."
    ),
    "properties": {
        "file": {"type": "string", "minLength": 1},
        "action": {
            "type": "string",
            "enum": ["edit", "batch", "create", "remove"],
        },
        "expectedSha256": {
            "type": "string",
            "pattern": "^[0-9a-fA-F]{64}$",
            "description": (
                "Explicit guard for edit/remove. Omit only when a prior "
                "safe_edit_stat or successful write populated the session cache."
            ),
        },
        "operations": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_OPERATIONS_PER_FILE,
            "items": TRANSACTION_OPERATION_SCHEMA,
            "description": "Operations for edit; never pass together with text.",
        },
        "text": {
            "type": "string",
            "description": "Content for create; never pass together with operations.",
        },
        "encoding": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Output encoding for edit; explicit encoding for create. "
                "Use inputEncoding to override source decoding."
            ),
        },
        "inputEncoding": {
            "type": "string",
            "minLength": 1,
            "description": (
                "Source decoding override for an existing file; not allowed "
                "for create."
            ),
        },
        "lineEnding": {
            "type": "string",
            "enum": ["lf", "crlf", "cr", "preserve"],
        },
        "finalNewline": {
            "type": "string",
            "enum": ["preserve", "ensure", "strip"],
        },
        "trimTrailingWhitespace": {"type": "boolean"},
        "forceWrite": {
            "type": "boolean",
            "description": (
                "Force write even when unchanged (edit only; not for create)."
            ),
        },
        "allowNul": {"type": "boolean"},
        "followSymlink": {
            "type": "boolean",
            "description": (
                "Follow target symlink (edit only; not allowed for create)."
            ),
        },
        "diff": {
            "type": "boolean",
            "description": (
                "Request a full diff. Omit during dryRun for a compact diff."
            ),
        },
    },
    "required": ["file"],
}

RESPONSE_DETAIL_SCHEMA = {
    "type": "string",
    "enum": ["compact", "full"],
    "default": "full",
    "description": (
        "Compact omits routine edit metadata but keeps remove fields; errors stay full."
    ),
}

TOOLS = [
    {
        "name": "safe_edit_preflight",
        "title": "Check safe-edit runtime",
        "description": (
            "Check Python, temporary storage, locking, and target-directory "
            "capabilities when runtime or directory support is uncertain."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Optional absolute target file path.",
                }
            },
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "safe_edit_stat",
        "title": "Inspect files for safe editing",
        "description": (
            "Inspect one or more files in a single call (one entry per file; "
            "duplicate files are rejected with validation_error — merge windows "
            "into one range or call stat separately). Returns encoding, line "
            "endings, editStrategy, and SHA-256 guards for transactions. Set "
            "read: true on object entries to also return a bounded content "
            "window from the same snapshot plus readWindow metadata (raw EOL, "
            "no line-number prefixes). File access/decoding failures are isolated "
            "to their entries; maxLines/maxChars and totalMaxChars adjust budgets."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "files": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_FILES,
                    "items": FILE_ITEM_SCHEMA,
                    "description": (
                        "Files to inspect; pass one entry per file (no duplicate "
                        "paths). For disjoint windows of one file, merge into "
                        "one range or make separate stat calls."
                    ),
                },
                "encoding": {"type": "string", "default": "auto"},
                "detail": RESPONSE_DETAIL_SCHEMA,
                "totalMaxChars": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": core.STAT_READ_TOTAL_MAX_CHARS_LIMIT,
                    "default": core.STAT_READ_TOTAL_MAX_CHARS,
                    "description": "Shared character budget across read windows.",
                },
                "maxBytes": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_FILE_BYTES,
                    "default": DEFAULT_FILE_BYTES,
                    "description": "Per-file input/output byte limit.",
                },
                "lockTimeout": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": MAX_LOCK_TIMEOUT_SECONDS,
                },
                "lockStaleSeconds": {
                    "type": "number",
                    "minimum": 0,
                },
            },
            "required": ["files"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "safe_edit_transaction",
        "title": "Apply a safe-edit transaction",
        "description": (
            "Self-contained edits, creates, and requested removals; no Skill "
            "document is needed. Stat files first (read:true for content). "
            "Edit/remove may omit expectedSha256 only when the session cache "
            "is populated. action:'remove' takes no other file options, refuses "
            "symlinks, and requires dryRun:true then only transactionId to "
            "confirm (direct remove is rejected); cancel with only "
            "cancelTransactionId. Remove stays in trusted roots (--workspace-root "
            "or cwd; filesystem root and home dir rejected). Direct apply fits "
            "single-file exact expected_count:1 edits; use dryRun:true for "
            "multi-file, autoMatch/fuzzy, multi-match regex, or uncertain line "
            "edits. Reuse sha256 after edit/create; remove returns wouldRemove "
            "(preview) or removed:true plus removedSha256 (no sha256) in compact "
            "and full."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "files": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_FILES,
                    "items": TRANSACTION_ITEM_SCHEMA,
                    "description": (
                        "Payload for preview or direct apply. Pass exactly one "
                        "of files, transactionId, or cancelTransactionId; omit "
                        "files when confirming a cached dry-run transaction."
                    ),
                },
                "transactionId": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "Returned by dryRun. Call again with only this field "
                        "to apply the cached, SHA-guarded request."
                    ),
                },
                "cancelTransactionId": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "Cancel and release a pending dry-run without writing. "
                        "Call with only this field."
                    ),
                },
                "dryRun": {"type": "boolean", "default": False},
                "detail": RESPONSE_DETAIL_SCHEMA,
                "maxBytes": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_FILE_BYTES,
                    "default": DEFAULT_FILE_BYTES,
                    "description": "Per-file input/output byte limit.",
                },
                "autoMatch": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "After exact and EOL-only matching fail, also try "
                        "indentation and general-whitespace normalization. "
                        "This affects the whole transaction: require an "
                        "expected_count on every edit, retry with dryRun, and "
                        "confirm only the returned transactionId."
                    ),
                },
                "autoEolMatch": {
                    "type": "boolean",
                    "default": True,
                    "description": (
                        "Try exact matching first, then retry multiline targets "
                        "and contexts with EOL-only normalization. Count "
                        "mismatches never trigger a broader retry."
                    ),
                },
                "fuzzy": {"type": "boolean", "default": False},
                "fuzzyWorkers": {
                    "type": ["string", "integer"],
                    "pattern": "^auto$",
                    "minimum": 1,
                    "maximum": 8,
                    "default": "auto",
                    "description": (
                        'Either "auto" or a worker count from 1 to 8.'
                    ),
                },
                "lockTimeout": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": MAX_LOCK_TIMEOUT_SECONDS,
                },
                "lockStaleSeconds": {
                    "type": "number",
                    "minimum": 0,
                },
            },
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
]
TOOL_NAMES = frozenset(tool["name"] for tool in TOOLS)


def _rpc_result(request_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _rpc_error(
    request_id: Any, code: int, message: str
) -> Dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _negotiate_protocol_version(requested: Any) -> str:
    if requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested
    return SUPPORTED_PROTOCOL_VERSIONS[0]


def _validate_initialize_params(params: Dict[str, Any]) -> None:
    _require_non_empty_string(
        params, "protocolVersion", "params", required=True
    )
    capabilities = params.get("capabilities")
    if not isinstance(capabilities, dict):
        raise ToolInputError("params.capabilities must be an object")
    client_info = params.get("clientInfo")
    if not isinstance(client_info, dict):
        raise ToolInputError("params.clientInfo must be an object")
    _require_non_empty_string(
        client_info, "name", "params.clientInfo", required=True
    )
    _require_non_empty_string(
        client_info, "version", "params.clientInfo", required=True
    )


def _response_detail(name: str, arguments: Any) -> str:
    if not isinstance(arguments, dict):
        return "full"
    detail = arguments.get("detail", "full")
    if name == "safe_edit_transaction" and "transactionId" in arguments:
        transaction_id = arguments["transactionId"]
        pending = (
            _PENDING_TRANSACTIONS.get(transaction_id)
            if isinstance(transaction_id, str)
            else None
        )
        if pending is not None:
            detail = pending.get("detail", "full")
    return detail if detail in ("compact", "full") else "full"


def handle_message(
    message: Any, *, workspace_roots: Any = None
) -> Optional[Dict[str, Any]]:
    _prune_pending_transactions()
    if not isinstance(message, dict):
        return _rpc_error(None, -32600, "Invalid Request")

    has_id = "id" in message
    request_id = message.get("id")
    method = message.get("method")
    if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
        return _rpc_error(None, -32600, "Invalid Request")
    if has_id and (
        isinstance(request_id, bool)
        or not isinstance(request_id, (int, str))
    ):
        return _rpc_error(None, -32600, "Invalid Request")

    if "params" not in message:
        params = {}
    else:
        params = message["params"]
    if not isinstance(params, dict):
        if not has_id:
            return None
        return _rpc_error(request_id, -32602, "Invalid params")

    # Notifications have no response and must never execute request methods.
    if not has_id:
        return None

    if method == "initialize":
        try:
            _validate_initialize_params(params)
        except ToolInputError:
            return _rpc_error(request_id, -32602, "Invalid params")
        requested_version = params["protocolVersion"]
        return _rpc_result(
            request_id,
            {
                "protocolVersion": _negotiate_protocol_version(
                    requested_version
                ),
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": SERVER_NAME,
                    "version": SERVER_VERSION,
                },
                "instructions": (
                    "No Skill document is needed. Call safe_edit_stat once for "
                    "related files, then follow safe_edit_transaction's schema "
                    "for edits, creates, and explicitly requested removals. Reuse "
                    "returned hashes and structured recovery fields. Removal "
                    "needs dryRun preview and stays within server-trusted "
                    "workspace roots (--workspace-root or cwd; filesystem root "
                    "and home dir rejected)."
                ),
            },
        )
    if method == "ping":
        return _rpc_result(request_id, {})
    if method == "tools/list":
        return _rpc_result(request_id, {"tools": TOOLS})
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in TOOL_NAMES:
            return _rpc_error(request_id, -32602, "Invalid params")
        if "arguments" in params and not isinstance(
            params["arguments"], dict
        ):
            return _rpc_error(request_id, -32602, "Invalid params")
        arguments = params.get("arguments")
        detail = _response_detail(name, arguments)
        cache_keys_out: List[FrozenSet[str]] = []
        try:
            summary = execute_tool(
                name,
                arguments,
                workspace_roots=workspace_roots,
                _cache_keys_out=cache_keys_out,
            )
        except ToolInputError as error:
            result = _tool_failure(error, name)
        except ToolExecutionError as error:
            result = _tool_failure(error, name)
        except ToolInternalError as error:
            result = _internal_tool_failure(error, name)
        except core.SafeEditError as error:
            try:
                result = _tool_failure(error, name)
            except Exception as formatting_error:
                try:
                    _apply_serialization_cache_cleanup(
                        _resolve_serialization_eviction_keys(
                            name, arguments, error
                        )
                    )
                except Exception:
                    pass
                result = _internal_tool_failure(
                    formatting_error,
                    name,
                    failure_stage="error_serialization",
                    write_attempted=_write_state_from_core_error(error),
                )
        except Exception as error:
            context = _infer_internal_failure_context(name, arguments)
            result = _internal_tool_failure(error, name, **context)
        else:
            try:
                result = _tool_result(summary, detail=detail)
            except Exception as error:
                try:
                    eviction_keys = (
                        cache_keys_out[-1]
                        if cache_keys_out
                        else _resolve_serialization_eviction_keys(
                            name, arguments, None, summary
                        )
                    )
                    _apply_serialization_cache_cleanup(eviction_keys)
                except Exception:
                    pass
                result = _internal_tool_failure(
                    error,
                    name,
                    failure_stage="result_serialization",
                    write_attempted=_write_state_from_summary(summary),
                )
        return _rpc_result(request_id, result)
    return _rpc_error(request_id, -32601, f"Method not found: {method}")


def _write_message(stream: Any, message: Dict[str, Any]) -> None:
    data = _json_bytes(message)
    stream.write(data)
    stream.write(b"\n")
    stream.flush()


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"non-finite JSON number: {token}")


def _parse_json_integer(token: str) -> int:
    digits = token[1:] if token.startswith("-") else token
    if len(digits) > MAX_JSON_INTEGER_DIGITS:
        raise ValueError("JSON integer is too long")
    return int(token)


def _parse_json_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("JSON float must be finite")
    return value


def _validate_json_nesting(value: Any) -> None:
    if not isinstance(value, (dict, list)):
        return
    children = value.values() if isinstance(value, dict) else value
    stack = [iter(children)]
    while stack:
        try:
            child = next(stack[-1])
        except StopIteration:
            stack.pop()
            continue
        if not isinstance(child, (dict, list)):
            continue
        if len(stack) >= MAX_JSON_NESTING:
            raise ValueError("JSON nesting is too deep")
        children = child.values() if isinstance(child, dict) else child
        stack.append(iter(children))


def _decode_wire_message(line: bytes) -> Any:
    value = json.loads(
        line.decode("utf-8"),
        parse_constant=_reject_json_constant,
        parse_int=_parse_json_integer,
        parse_float=_parse_json_float,
    )
    _validate_json_nesting(value)
    return value


def serve(
    input_stream: Any = None,
    output_stream: Any = None,
    workspace_roots: Any = None,
) -> None:
    source = input_stream or sys.stdin.buffer
    target = output_stream or sys.stdout.buffer

    while True:
        line = source.readline(MAX_REQUEST_BYTES + 1)
        if not line:
            return
        if len(line) > MAX_REQUEST_BYTES:
            while line and not line.endswith(b"\n"):
                line = source.readline(MAX_REQUEST_BYTES + 1)
            _write_message(
                target,
                _rpc_error(None, -32600, "Request exceeds 64 MiB limit"),
            )
            continue
        if line.isspace():
            continue
        try:
            message = _decode_wire_message(line)
        except (UnicodeDecodeError, ValueError, RecursionError, OverflowError):
            _write_message(target, _rpc_error(None, -32700, "Parse error"))
            continue
        response = handle_message(message, workspace_roots=workspace_roots)
        if response is not None:
            _write_message(target, response)


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "install":
        from .installer import main as install_main

        return install_main(args[1:])
    if args and args[0] == "doctor":
        from .doctor import main as doctor_main

        return doctor_main(args[1:])
    if args == ["--version"]:
        print(SERVER_VERSION)
        return 0
    workspace_roots: List[str] = []
    index = 0
    while index < len(args):
        argument = args[index]
        if argument == "--workspace-root" and index + 1 < len(args):
            workspace_roots.append(args[index + 1])
            index += 2
            continue
        if argument.startswith("--workspace-root="):
            value = argument.split("=", 1)[1]
            if value:
                workspace_roots.append(value)
                index += 1
                continue
        print(
            "usage: safe-edit-mcp [--version] | "
            "safe-edit-mcp [--workspace-root DIR]... | "
            "safe-edit-mcp install [options] | "
            "safe-edit-mcp doctor [options]",
            file=sys.stderr,
        )
        return 2
    try:
        serve(workspace_roots=workspace_roots or None)
    except ToolExecutionError as error:
        print(f"safe-edit-mcp: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
