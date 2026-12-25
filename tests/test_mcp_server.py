import codecs
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_PATH = REPO_ROOT / "mcp" / "safe_edit_server.py"


def _load_server():
    spec = importlib.util.spec_from_file_location(
        "safe_edit_mcp_server_test", SERVER_PATH
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("unable to load MCP server")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


server = _load_server()
ToolInputError = server.execute_tool.__globals__["ToolInputError"]
ToolExecutionError = server.execute_tool.__globals__["ToolExecutionError"]
implementation = sys.modules[server.execute_tool.__module__]


def _load_benchmark():
    benchmark_path = REPO_ROOT / "tests" / "perf" / "benchmark.py"
    spec = importlib.util.spec_from_file_location(
        "safe_edit_benchmark_test", benchmark_path
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("unable to load benchmark")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeBenchmarkStdout:
    def __init__(self, lines=(), block_if_empty=True):
        self._lines = list(lines)
        self._block_if_empty = block_if_empty
        self.closed = False
        self.released = threading.Event()

    def __iter__(self):
        if not self._lines and self._block_if_empty:
            self.released.wait(5)
            return iter(())
        return iter(self._lines)

    def close(self):
        self.closed = True
        self.released.set()


class _FakeBenchmarkProcess:
    def __init__(self, stdout):
        self.stdout = stdout
        self.stdin = io.StringIO()
        self.killed = False
        self._returncode = None

    def poll(self):
        return self._returncode

    def kill(self):
        self.killed = True
        self._returncode = -9
        self.stdout.close()

    def wait(self, timeout=None):
        if self._returncode is None:
            self._returncode = 0
        self.stdout.close()
        return self._returncode


def _initialize_params(protocol_version="2025-11-25"):
    return {
        "protocolVersion": protocol_version,
        "capabilities": {},
        "clientInfo": {"name": "safe-edit-test", "version": "1.0"},
    }


def _tool_call(name, arguments, request_id=1, workspace_roots=None):
    return server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        workspace_roots=workspace_roots,
    )


def _schema_accepts(schema, instance):
    if not isinstance(schema, dict):
        return True
    if "oneOf" in schema:
        matches = sum(
            1 for branch in schema["oneOf"] if _schema_accepts(branch, instance)
        )
        if matches != 1:
            return False
    if "anyOf" in schema:
        if not any(_schema_accepts(branch, instance) for branch in schema["anyOf"]):
            return False
    if "not" in schema:
        if _schema_accepts(schema["not"], instance):
            return False
    expected_type = schema.get("type")
    if isinstance(expected_type, list):
        if not any(
            _schema_accepts({**schema, "type": item}, instance)
            for item in expected_type
        ):
            return False
    if expected_type == "object" and not isinstance(instance, dict):
        return False
    if expected_type == "array" and not isinstance(instance, list):
        return False
    if expected_type == "string" and not isinstance(instance, str):
        return False
    if expected_type == "boolean" and not isinstance(instance, bool):
        return False
    if expected_type == "integer" and (
        isinstance(instance, bool) or not isinstance(instance, int)
    ):
        return False
    if expected_type == "number" and (
        isinstance(instance, bool) or not isinstance(instance, (int, float))
    ):
        return False
    if "enum" in schema and instance not in schema["enum"]:
        return False
    if "const" in schema and instance != schema["const"]:
        return False
    if isinstance(instance, dict):
        for key in schema.get("required", ()):
            if key not in instance:
                return False
        if "maxProperties" in schema and len(instance) > schema["maxProperties"]:
            return False
        properties = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        for key, value in instance.items():
            if key in properties:
                if not _schema_accepts(properties[key], value):
                    return False
            elif additional is False:
                return False
            elif isinstance(additional, dict) and not _schema_accepts(additional, value):
                return False
    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            return False
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            return False
        if "items" in schema:
            for item in instance:
                if not _schema_accepts(schema["items"], item):
                    return False
    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            return False
        if "pattern" in schema and re.search(schema["pattern"], instance) is None:
            return False
    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            return False
        if "maximum" in schema and instance > schema["maximum"]:
            return False
    return True


class SafeEditMcpTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory(
            prefix="safe-edit-mcp-test-"
        )
        self.root = Path(self.tempdir.name)
        server.execute_tool.__globals__[
            "_PENDING_TRANSACTIONS"
        ].clear()
        fs_cache = getattr(server.core, "_FS_CAPABILITY_CACHE", None)
        if fs_cache is not None:
            fs_cache.clear()

    def tearDown(self):
        self.tempdir.cleanup()

    def test_tools_list_exposes_structured_fast_path(self):
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        names = [tool["name"] for tool in response["result"]["tools"]]
        self.assertEqual(
            names,
            [
                "safe_edit_preflight",
                "safe_edit_stat",
                "safe_edit_transaction",
            ],
        )
        transaction = response["result"]["tools"][-1]
        self.assertIn("no Skill document is needed", transaction["description"])
        self.assertIn(
            "remove",
            transaction["inputSchema"]["properties"]["files"]["items"][
                "properties"
            ]["action"]["enum"],
        )
        initialized = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": _initialize_params(),
            }
        )
        self.assertIn(
            "server-trusted workspace roots",
            initialized["result"]["instructions"],
        )

    def test_remove_preview_confirm_evicts_session_hash(self):
        target = self.root / "remove-me.txt"
        target.write_bytes(b"alpha\n")
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]
        arguments = {
            "dryRun": True,
            "files": [{"file": str(target), "action": "remove"}],
        }

        preview = _tool_call(
            "safe_edit_transaction", arguments, workspace_roots=[self.root]
        )
        preview_payload = preview["result"]["structuredContent"]
        self.assertTrue(preview_payload["dryRun"])
        self.assertTrue(preview_payload["files"][0]["wouldRemove"])
        self.assertEqual(target.read_bytes(), b"alpha\n")

        confirmed = _tool_call(
            "safe_edit_transaction",
            {"transactionId": preview_payload["transactionId"]},
            workspace_roots=[self.root],
        )
        payload = confirmed["result"]["structuredContent"]
        removed = payload["files"][0]
        self.assertTrue(removed["removed"])
        self.assertEqual(removed["removedSha256"], expected)
        self.assertNotIn("sha256", removed)
        self.assertFalse(target.exists())
        self.assertNotIn(
            implementation._session_cache_key(str(target)),
            implementation._SESSION_HASH_CACHE,
        )

        retry = _tool_call(
            "safe_edit_transaction",
            {"files": [{"file": str(target), "action": "remove"}]},
            workspace_roots=[self.root],
        )
        self.assertEqual(
            retry["result"]["structuredContent"]["failureReason"],
            "hash_guard_required",
        )

    def test_remove_direct_apply_rejected_and_compact_fields_kept(self):
        target = self.root / "compact-remove.txt"
        target.write_bytes(b"alpha\n")
        expected = hashlib.sha256(b"alpha\n").hexdigest()
        server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )

        direct = _tool_call(
            "safe_edit_transaction",
            {"files": [{"file": str(target), "action": "remove"}]},
            workspace_roots=[self.root],
        )
        self.assertTrue(direct["result"]["isError"])
        direct_payload = direct["result"]["structuredContent"]
        self.assertEqual(
            direct_payload["failureReason"], "remove_preview_required"
        )
        self.assertFalse(direct_payload["written"])
        self.assertEqual(target.read_bytes(), b"alpha\n")

        preview = _tool_call(
            "safe_edit_transaction",
            {
                "dryRun": True,
                "detail": "compact",
                "files": [{"file": str(target), "action": "remove"}],
            },
            workspace_roots=[self.root],
        )["result"]["structuredContent"]
        item = preview["files"][0]
        self.assertTrue(item["wouldRemove"])
        self.assertNotIn("removed", item)
        self.assertNotIn("sha256", item)
        self.assertNotIn("operations", item)

        compat = implementation._compact_compatibility_preview(
            {
                "command": "transaction",
                "files": [
                    {
                        "file": str(target),
                        "sha256": expected,
                        "wouldRemove": True,
                    },
                    {
                        "file": "other.txt",
                        "sha256": expected,
                        "removed": True,
                        "removedSha256": expected,
                    },
                ],
            }
        )
        self.assertTrue(compat["files"][0]["wouldRemove"])
        self.assertNotIn("sha256", compat["files"][0])
        self.assertTrue(compat["files"][1]["removed"])
        self.assertEqual(compat["files"][1]["removedSha256"], expected)
        self.assertNotIn("sha256", compat["files"][1])

        confirmed = _tool_call(
            "safe_edit_transaction",
            {"transactionId": preview["transactionId"]},
            workspace_roots=[self.root],
        )["result"]["structuredContent"]
        removed = confirmed["files"][0]
        self.assertTrue(removed["removed"])
        self.assertEqual(removed["removedSha256"], expected)
        self.assertNotIn("sha256", removed)
        self.assertFalse(target.exists())

    def test_remove_roots_reject_filesystem_and_home_but_edits_unaffected(self):
        home = os.path.realpath(os.path.expanduser("~"))
        fs_root = str(Path(self.root.anchor).resolve())
        for bad_root in (home, fs_root):
            with self.assertRaises(implementation.ToolExecutionError) as ctx:
                implementation._resolve_workspace_roots([bad_root])
            self.assertEqual(
                ctx.exception.reason, "workspace_root_invalid"
            )

        target = self.root / "edit-under-broad-root.txt"
        target.write_bytes(b"alpha\n")
        edited = server.execute_tool(
            "safe_edit_transaction",
            {
                "files": [
                    {
                        "file": str(target),
                        "expectedSha256": hashlib.sha256(
                            b"alpha\n"
                        ).hexdigest(),
                        "operations": [
                            {
                                "op": "edit",
                                "old": "alpha",
                                "new": "beta",
                                "expected_count": 1,
                            }
                        ],
                    }
                ]
            },
            workspace_roots=[home, fs_root],
        )
        self.assertTrue(edited["files"][0]["written"])
        self.assertEqual(target.read_bytes(), b"beta\n")

        removed_target = self.root / "blocked-remove.txt"
        removed_target.write_bytes(b"keep\n")
        blocked = _tool_call(
            "safe_edit_transaction",
            {
                "dryRun": True,
                "files": [
                    {
                        "file": str(removed_target),
                        "action": "remove",
                        "expectedSha256": hashlib.sha256(
                            b"keep\n"
                        ).hexdigest(),
                    }
                ],
            },
            workspace_roots=[home],
        )
        self.assertTrue(blocked["result"]["isError"])
        self.assertEqual(
            blocked["result"]["structuredContent"]["failureReason"],
            "workspace_root_invalid",
        )
        self.assertTrue(removed_target.exists())

    def test_remove_rejects_outside_root_and_request_root_override(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        target = self.root / "outside.txt"
        target.write_bytes(b"outside\n")
        expected = hashlib.sha256(target.read_bytes()).hexdigest()
        item = {
            "file": str(target),
            "action": "remove",
            "expectedSha256": expected,
        }

        response = _tool_call(
            "safe_edit_transaction",
            {"dryRun": True, "files": [item]},
            workspace_roots=[workspace],
        )
        self.assertIn(
            "outside workspace root",
            response["result"]["structuredContent"]["error"]["message"],
        )
        self.assertEqual(target.read_bytes(), b"outside\n")

        spoofed = _tool_call(
            "safe_edit_transaction",
            {"files": [dict(item, workspaceRoot=str(workspace))]},
            workspace_roots=[workspace],
        )
        self.assertEqual(
            spoofed["result"]["structuredContent"]["error"]["type"],
            "validation_error",
        )
        self.assertEqual(target.read_bytes(), b"outside\n")

    def test_remove_failure_rolls_back_original(self):
        target = self.root / "remove-rollback.txt"
        target.write_bytes(b"alpha\n")
        expected = hashlib.sha256(target.read_bytes()).hexdigest()

        preview = _tool_call(
            "safe_edit_transaction",
            {
                "dryRun": True,
                "files": [
                    {
                        "file": str(target),
                        "action": "remove",
                        "expectedSha256": expected,
                    }
                ],
            },
            workspace_roots=[self.root],
        )["result"]["structuredContent"]

        with patch.object(
            server.core,
            "_transaction_after_mutation",
            side_effect=RuntimeError("injected remove failure"),
        ):
            response = _tool_call(
                "safe_edit_transaction",
                {"transactionId": preview["transactionId"]},
                workspace_roots=[self.root],
            )

        payload = response["result"]["structuredContent"]
        self.assertEqual(target.read_bytes(), b"alpha\n")
        self.assertFalse(payload["written"])
        self.assertTrue(payload["rolledBack"])
        self.assertFalse(payload["partialWrite"])

    def test_remove_rollback_preserves_external_replacement(self):
        target = self.root / "remove-external.txt"
        target.write_bytes(b"alpha\n")
        expected = hashlib.sha256(target.read_bytes()).hexdigest()

        def replace_then_fail(_mutation, _index):
            target.write_bytes(b"external\n")
            raise RuntimeError("external replacement")

        preview = _tool_call(
            "safe_edit_transaction",
            {
                "dryRun": True,
                "files": [
                    {
                        "file": str(target),
                        "action": "remove",
                        "expectedSha256": expected,
                    }
                ],
            },
            workspace_roots=[self.root],
        )["result"]["structuredContent"]

        with patch.object(
            server.core,
            "_transaction_after_mutation",
            side_effect=replace_then_fail,
        ):
            response = _tool_call(
                "safe_edit_transaction",
                {"transactionId": preview["transactionId"]},
                workspace_roots=[self.root],
            )

        payload = response["result"]["structuredContent"]
        self.assertEqual(target.read_bytes(), b"external\n")
        self.assertTrue(payload["partialWrite"])
        self.assertTrue(payload["rollbackConflict"])
        self.assertFalse(payload["rolledBack"])

    def test_mixed_edit_remove_rollback_restores_all_files(self):
        edited = self.root / "mixed-edit.txt"
        removed = self.root / "mixed-remove.txt"
        edited.write_bytes(b"alpha\n")
        removed.write_bytes(b"remove\n")
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(edited), str(removed)]}
        )["files"]

        def fail_after_remove(_mutation, index):
            if index == 2:
                raise RuntimeError("injected mixed failure")

        preview = _tool_call(
            "safe_edit_transaction",
            {
                "dryRun": True,
                "files": [
                    {
                        "file": str(edited),
                        "expectedSha256": expected[0]["sha256"],
                        "operations": [
                            {
                                "op": "edit",
                                "old": "alpha",
                                "new": "beta",
                                "expected_count": 1,
                            }
                        ],
                    },
                    {"file": str(removed), "action": "remove"},
                ],
            },
            workspace_roots=[self.root],
        )["result"]["structuredContent"]

        with patch.object(
            server.core,
            "_transaction_after_mutation",
            side_effect=fail_after_remove,
        ):
            response = _tool_call(
                "safe_edit_transaction",
                {"transactionId": preview["transactionId"]},
                workspace_roots=[self.root],
            )

        payload = response["result"]["structuredContent"]
        self.assertTrue(payload["rolledBack"])
        self.assertEqual(edited.read_bytes(), b"alpha\n")
        self.assertEqual(removed.read_bytes(), b"remove\n")

    def test_remove_json_reprepare_keeps_preview_workspace_roots(self):
        target = self.root / "remove-cached-request.txt"
        target.write_bytes(b"alpha\n")
        expected = hashlib.sha256(target.read_bytes()).hexdigest()
        arguments = {
            "dryRun": True,
            "files": [
                {
                    "file": str(target),
                    "action": "remove",
                    "expectedSha256": expected,
                }
            ],
        }
        preview = server.execute_tool(
            "safe_edit_transaction", arguments, workspace_roots=[self.root]
        )
        pending = implementation._PENDING_TRANSACTIONS[
            preview["transactionId"]
        ]
        pending["prepared"] = None
        pending["argumentsJson"] = implementation._encode_pending_arguments(
            arguments
        )
        other_root = self.root / "other-root"
        other_root.mkdir()

        confirmed = _tool_call(
            "safe_edit_transaction",
            {"transactionId": preview["transactionId"]},
            workspace_roots=[other_root],
        )

        self.assertFalse(confirmed["result"].get("isError", False))
        self.assertFalse(target.exists())

    def test_main_accepts_repeated_workspace_roots(self):
        other = self.root / "other"
        other.mkdir()
        with patch.object(implementation, "serve") as serve_mock:
            result = server.main(
                [
                    "--workspace-root",
                    str(self.root),
                    f"--workspace-root={other}",
                ]
            )
        self.assertEqual(result, 0)
        serve_mock.assert_called_once_with(
            workspace_roots=[str(self.root), str(other)]
        )

    def test_compact_stat_result_keeps_only_editing_guards(self):
        target = self.root / "compact-stat.txt"
        target.write_bytes(b"alpha\n")

        full = _tool_call("safe_edit_stat", {"files": [str(target)]})
        compact = _tool_call(
            "safe_edit_stat",
            {"files": [str(target)], "detail": "compact"},
        )
        full_payload = full["result"]["structuredContent"]
        compact_payload = compact["result"]["structuredContent"]

        self.assertIn("encoding", full_payload["files"][0])
        self.assertEqual(
            set(compact_payload),
            {
                "ok", "partial", "fileCount", "succeededFileCount",
                "failedFileCount", "files",
            },
        )
        self.assertEqual(
            set(compact_payload["files"][0]),
            {"file", "ok", "sha256", "editStrategy"},
        )
        self.assertEqual(
            compact_payload["files"][0]["sha256"],
            full_payload["files"][0]["sha256"],
        )
        self.assertEqual(
            json.loads(compact["result"]["content"][0]["text"]),
            compact_payload,
        )
        self.assertLess(
            len(json.dumps(compact_payload)), len(json.dumps(full_payload))
        )

    def test_compact_preview_and_confirmation_keep_review_fields(self):
        target = self.root / "compact-transaction.txt"
        target.write_bytes(b"alpha\n")
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]
        preview = _tool_call(
            "safe_edit_transaction",
            {
                "dryRun": True,
                "detail": "compact",
                "files": [
                    {
                        "file": str(target),
                        "expectedSha256": expected,
                        "operations": [
                            {
                                "op": "edit",
                                "old": "alpha",
                                "new": "beta",
                                "expected_count": 1,
                            }
                        ],
                    }
                ],
            },
        )
        preview_payload = preview["result"]["structuredContent"]
        preview_file = preview_payload["files"][0]

        self.assertIn("transactionId", preview_payload)
        self.assertIn("diffBudget", preview_payload)
        self.assertIn("diff", preview_file)
        self.assertIn("resultSha256", preview_file)
        self.assertEqual(
            set(preview_file["operations"][0]),
            {"index", "op", "changed", "matchStrategy"},
        )
        self.assertNotIn("transport", preview_payload)
        self.assertNotIn("serverInstanceId", preview_payload)

        applied = _tool_call(
            "safe_edit_transaction",
            {"transactionId": preview_payload["transactionId"]},
        )
        applied_payload = applied["result"]["structuredContent"]
        self.assertTrue(applied_payload["confirmed"])
        self.assertEqual(
            applied_payload["files"][0]["sha256"],
            preview_file["resultSha256"],
        )
        self.assertNotIn("operations", applied_payload["files"][0])
        self.assertNotIn("elapsedMs", applied_payload)
        self.assertEqual(target.read_bytes(), b"beta\n")
        self.assertEqual(
            json.loads(applied["result"]["content"][0]["text"]),
            applied_payload,
        )

    def test_compact_errors_remain_full(self):
        target = self.root / "compact-error.txt"
        target.write_bytes(b"alpha\n")
        response = _tool_call(
            "safe_edit_stat",
            {
                "detail": "compact",
                "files": [
                    {"file": str(target), "expectedSha256": "0" * 64}
                ],
            },
        )
        payload = response["result"]["structuredContent"]

        self.assertNotIn("isError", response["result"])
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["files"][0]["ok"])
        self.assertEqual(payload["files"][0]["error"]["type"], "hash_mismatch")
        self.assertIn("recommendedAction", payload["files"][0])
        self.assertEqual(
            json.loads(response["result"]["content"][0]["text"]), payload
        )

        invalid = _tool_call(
            "safe_edit_stat",
            {"files": [str(target)], "detail": "verbose"},
        )
        self.assertTrue(invalid["result"]["isError"])
        self.assertIn(
            "detail must be compact or full",
            invalid["result"]["content"][0]["text"],
        )

    def test_invalid_confirmation_id_returns_tool_error(self):
        response = _tool_call(
            "safe_edit_transaction", {"transactionId": []}
        )

        self.assertTrue(response["result"]["isError"])
        self.assertIn(
            "transactionId must be a non-empty string",
            response["result"]["content"][0]["text"],
        )

    def test_stat_many_failure_identifies_file(self):
        target = self.root / "stat-wrong-hash.txt"
        target.write_bytes(b"actual\n")

        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "safe_edit_stat",
                    "arguments": {
                        "files": [
                            {
                                "file": str(target),
                                "expectedSha256": "0" * 64,
                            }
                        ]
                    },
                },
            }
        )

        payload = response["result"]["structuredContent"]
        self.assertNotIn("isError", response["result"])
        self.assertTrue(payload["ok"])
        failed = payload["files"][0]
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["failedFile"]["index"], 1)
        self.assertEqual(failed["failedFile"]["file"], str(target))

    def test_raw_structured_transaction_needs_no_base64(self):
        target = self.root / "raw-payload.txt"
        target.write_bytes(b"alpha\n")
        stat_summary = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )
        expected = stat_summary["files"][0]["sha256"]
        self.assertEqual(expected, hashlib.sha256(b"alpha\n").hexdigest())

        replacement = (
            "<script>\n"
            'const path = "C:\\\\temp\\\\quoted";\n'
            "</script>"
        )
        result = server.execute_tool(
            "safe_edit_transaction",
            {
                "files": [
                    {
                        "file": str(target),
                        "action": "edit",
                        "expectedSha256": expected,
                        "operations": [
                            {
                                "op": "edit",
                                "old": "alpha",
                                "new": replacement,
                                "expected_count": 1,
                            }
                        ],
                    }
                ]
            },
        )

        self.assertTrue(result["written"])
        self.assertEqual(
            target.read_text(encoding="utf-8"), replacement + "\n"
        )
        self.assertEqual(result["transport"], "mcp-structured")

    def test_stat_encoding_roundtrip_preserves_utf16_bom(self):
        target = self.root / "utf16-roundtrip.txt"
        target.write_bytes(
            codecs.BOM_UTF16_LE + "before\n".encode("utf-16-le")
        )
        stat = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]
        self.assertTrue(stat["hasBom"])

        result = server.execute_tool(
            "safe_edit_transaction",
            {
                "files": [
                    {
                        "file": str(target),
                        "expectedSha256": stat["sha256"],
                        "encoding": stat["encoding"],
                        "operations": [
                            {
                                "op": "edit",
                                "old": "before",
                                "new": "after",
                                "expected_count": 1,
                            }
                        ],
                    }
                ]
            },
        )

        self.assertTrue(result["written"])
        self.assertEqual(result["files"][0]["outputEncoding"], "utf-16-le")
        self.assertEqual(
            target.read_bytes(),
            codecs.BOM_UTF16_LE + "after\n".encode("utf-16-le"),
        )

    def test_single_file_transaction_shorthand(self):
        target = self.root / "single-file-shorthand.txt"
        created = server.execute_tool(
            "safe_edit_transaction",
            {
                "file": str(target),
                "text": "before\n",
                "encoding": "utf-8",
                "lineEnding": "lf",
            },
        )
        self.assertTrue(created["written"])
        self.assertEqual(target.read_bytes(), b"before\n")

        edited = server.execute_tool(
            "safe_edit_transaction",
            {
                "file": str(target),
                "expectedSha256": created["files"][0]["sha256"],
                "operations": [
                    {
                        "op": "edit",
                        "old": "before",
                        "new": "after",
                        "expected_count": 1,
                    }
                ],
            },
        )
        self.assertTrue(edited["written"])
        self.assertEqual(target.read_bytes(), b"after\n")

    def test_replace_lines_preserves_indent_by_default(self):
        target = self.root / "replace-lines-indent.txt"
        target.write_bytes(b"void foo()\n{\n    bar();\n}\n")
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        result = server.execute_tool(
            "safe_edit_transaction",
            {
                "files": [
                    {
                        "file": str(target),
                        "expectedSha256": expected,
                        "operations": [
                            {
                                "op": "replace-lines",
                                "start": 3,
                                "end": 3,
                                "text": "baz();",
                            }
                        ],
                    }
                ]
            },
        )

        self.assertTrue(result["written"])
        self.assertEqual(
            target.read_bytes(), b"void foo()\n{\n    baz();\n}\n"
        )

    def test_dry_run_can_be_confirmed_without_resending_payload(self):
        target = self.root / "confirmable.txt"
        target.write_bytes(b"before\n")
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        preview = server.execute_tool(
            "safe_edit_transaction",
            {
                "dryRun": True,
                "files": [
                    {
                        "file": str(target),
                        "expectedSha256": expected,
                        "operations": [
                            {
                                "op": "edit",
                                "old": "before",
                                "new": "after",
                                "expected_count": 1,
                            }
                        ],
                    }
                ],
            },
        )

        self.assertEqual(target.read_bytes(), b"before\n")
        self.assertTrue(preview["transactionId"].startswith("tx_"))
        self.assertEqual(preview["files"][0]["diffMode"], "compact")
        self.assertIn("-before", preview["files"][0]["diff"])
        planned_sha = hashlib.sha256(b"after\n").hexdigest()
        self.assertEqual(
            preview["files"][0]["resultSha256"], planned_sha
        )

        applied = server.execute_tool(
            "safe_edit_transaction",
            {"transactionId": preview["transactionId"]},
        )
        self.assertTrue(applied["confirmed"])
        self.assertTrue(applied["written"])
        self.assertEqual(applied["files"][0]["sha256"], planned_sha)
        self.assertEqual(target.read_bytes(), b"after\n")

        with self.assertRaisesRegex(
            ToolExecutionError, "unknown or expired transactionId"
        ):
            server.execute_tool(
                "safe_edit_transaction",
                {"transactionId": preview["transactionId"]},
            )

    def test_dry_run_can_be_cancelled(self):
        target = self.root / "cancellable.txt"
        target.write_bytes(b"before\n")
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]
        preview = server.execute_tool(
            "safe_edit_transaction",
            {
                "file": str(target),
                "expectedSha256": expected,
                "operations": [
                    {
                        "op": "edit",
                        "old": "before",
                        "new": "after",
                        "expected_count": 1,
                    }
                ],
                "dryRun": True,
            },
        )

        cancelled = server.execute_tool(
            "safe_edit_transaction",
            {"cancelTransactionId": preview["transactionId"]},
        )
        self.assertTrue(cancelled["cancelled"])
        self.assertTrue(cancelled["transactionIdConsumed"])
        self.assertFalse(cancelled["written"])
        self.assertEqual(target.read_bytes(), b"before\n")
        with self.assertRaisesRegex(
            ToolExecutionError, "unknown or expired transactionId"
        ):
            server.execute_tool(
                "safe_edit_transaction",
                {"transactionId": preview["transactionId"]},
            )

    def test_transaction_auto_matches_detected_crlf(self):
        target = self.root / "auto-eol.txt"
        target.write_bytes(b"alpha\r\nbeta\r\n")
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        result = server.execute_tool(
            "safe_edit_transaction",
            {
                "files": [
                    {
                        "file": str(target),
                        "expectedSha256": expected,
                        "operations": [
                            {
                                "op": "edit",
                                "old": "alpha\nbeta",
                                "new": "ALPHA\nBETA",
                                "expected_count": 1,
                            }
                        ],
                    }
                ]
            },
        )

        operation = result["files"][0]["operations"][0]
        self.assertEqual(operation["matchStrategy"], "ignore-eol")
        self.assertTrue(operation["autoEolMatch"])
        self.assertEqual(target.read_bytes(), b"ALPHA\r\nBETA\r\n")

    def test_transaction_auto_eol_prefers_exact_mixed_match(self):
        target = self.root / "auto-eol-exact-first.txt"
        target.write_bytes(b"same\r\nblock\r\nsame\nblock\n")
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        result = server.execute_tool(
            "safe_edit_transaction",
            {
                "files": [
                    {
                        "file": str(target),
                        "expectedSha256": expected,
                        "operations": [
                            {
                                "op": "edit",
                                "old": "same\nblock",
                                "new": "changed",
                                "expected_count": 1,
                            }
                        ],
                    }
                ]
            },
        )

        operation = result["files"][0]["operations"][0]
        self.assertEqual(operation["matchStrategy"], "exact")
        self.assertNotIn("autoEolMatch", operation)
        self.assertEqual(
            target.read_bytes(),
            b"same\r\nblock\r\nchanged\n",
        )

    def test_transaction_auto_eol_matches_mixed_segment(self):
        target = self.root / "auto-eol-mixed-segment.txt"
        target.write_bytes(
            b"head\none\ntwo\nsame\r\nblock\r\ntail\n"
        )
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        result = server.execute_tool(
            "safe_edit_transaction",
            {
                "files": [
                    {
                        "file": str(target),
                        "expectedSha256": expected,
                        "operations": [
                            {
                                "op": "edit",
                                "old": "same\nblock",
                                "new": "SAME\nBLOCK",
                                "expected_count": 1,
                            }
                        ],
                    }
                ]
            },
        )

        operation = result["files"][0]["operations"][0]
        self.assertEqual(operation["matchStrategy"], "ignore-eol")
        self.assertTrue(operation["autoEolMatch"])
        self.assertEqual(
            target.read_bytes(),
            b"head\none\ntwo\nSAME\r\nBLOCK\r\ntail\n",
        )

    def test_transaction_auto_eol_normalizes_multiline_context(self):
        target = self.root / "auto-eol-context.txt"
        target.write_bytes(
            b"scope-a\r\nscope-b\r\ntarget\r\n"
            b"other-a\r\nother-b\r\ntarget\r\n"
        )
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        result = server.execute_tool(
            "safe_edit_transaction",
            {
                "files": [
                    {
                        "file": str(target),
                        "expectedSha256": expected,
                        "operations": [
                            {
                                "op": "edit",
                                "old": "target",
                                "new": "done",
                                "context_before": "other-a\nother-b",
                                "expected_count": 1,
                            }
                        ],
                    }
                ]
            },
        )

        operation = result["files"][0]["operations"][0]
        self.assertEqual(operation["matchStrategy"], "ignore-eol")
        self.assertTrue(operation["autoEolMatch"])
        self.assertEqual(
            target.read_bytes(),
            b"scope-a\r\nscope-b\r\ntarget\r\n"
            b"other-a\r\nother-b\r\ndone\r\n",
        )

    def test_transaction_auto_eol_uses_local_cr_only_context_window(self):
        target = self.root / "auto-eol-cr-context.txt"
        target.write_bytes(
            b"wanted-a\rwanted-b\rtarget\r"
            b"other-a\rother-b\rtarget\r"
        )
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        result = server.execute_tool(
            "safe_edit_transaction",
            {
                "files": [
                    {
                        "file": str(target),
                        "expectedSha256": expected,
                        "operations": [
                            {
                                "op": "edit",
                                "old": "target",
                                "new": "done",
                                "context_before": "wanted-a\nwanted-b",
                                "expected_count": 1,
                            }
                        ],
                    }
                ]
            },
        )

        operation = result["files"][0]["operations"][0]
        self.assertEqual(operation["matchStrategy"], "ignore-eol")
        self.assertTrue(operation["autoEolMatch"])
        self.assertEqual(
            target.read_bytes(),
            b"wanted-a\rwanted-b\rdone\r"
            b"other-a\rother-b\rtarget\r",
        )

    def test_transaction_auto_eol_uses_local_cr_only_after_context(self):
        target = self.root / "auto-eol-cr-after-context.txt"
        target.write_bytes(
            b"target\rother-a\rother-b\r"
            b"target\rwanted-a\rwanted-b\r"
        )
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        result = server.execute_tool(
            "safe_edit_transaction",
            {
                "files": [
                    {
                        "file": str(target),
                        "expectedSha256": expected,
                        "operations": [
                            {
                                "op": "edit",
                                "old": "target",
                                "new": "done",
                                "context_after": "wanted-a\nwanted-b",
                                "expected_count": 1,
                            }
                        ],
                    }
                ]
            },
        )

        operation = result["files"][0]["operations"][0]
        self.assertEqual(operation["matchStrategy"], "ignore-eol")
        self.assertTrue(operation["autoEolMatch"])
        self.assertEqual(
            target.read_bytes(),
            b"target\rother-a\rother-b\r"
            b"done\rwanted-a\rwanted-b\r",
        )

    def test_transaction_auto_eol_runs_after_no_op_ok_exact_miss(self):
        target = self.root / "auto-eol-no-op-ok.txt"
        target.write_bytes(b"alpha\r\nbeta\r\n")
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        result = server.execute_tool(
            "safe_edit_transaction",
            {
                "files": [
                    {
                        "file": str(target),
                        "expectedSha256": expected,
                        "operations": [
                            {
                                "op": "edit",
                                "old": "alpha\nbeta",
                                "new": "done",
                                "expected_count": 1,
                                "no_op_ok": True,
                            }
                        ],
                    }
                ]
            },
        )

        operation = result["files"][0]["operations"][0]
        self.assertEqual(operation["changed"], 1)
        self.assertEqual(operation["matchStrategy"], "ignore-eol")
        self.assertTrue(operation["autoEolMatch"])
        self.assertEqual(target.read_bytes(), b"done\r\n")

    def test_transaction_auto_eol_can_be_disabled(self):
        target = self.root / "auto-eol-disabled.txt"
        target.write_bytes(b"alpha\r\nbeta\r\n")
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "safe_edit_transaction",
                    "arguments": {
                        "dryRun": True,
                        "autoEolMatch": False,
                        "files": [
                            {
                                "file": str(target),
                                "expectedSha256": expected,
                                "operations": [
                                    {
                                        "op": "edit",
                                        "old": "alpha\nbeta",
                                        "new": "done",
                                        "expected_count": 1,
                                    }
                                ],
                            }
                        ],
                    },
                },
            }
        )
        payload = response["result"]["structuredContent"]

        self.assertTrue(response["result"]["isError"])
        self.assertEqual(payload["rootCause"], "line_ending_difference")
        self.assertEqual(payload["failureStage"], "target")
        self.assertEqual(
            payload["retryStrategy"]["argumentsPatch"],
            {"autoEolMatch": True},
        )
        self.assertEqual(target.read_bytes(), b"alpha\r\nbeta\r\n")

    def test_transaction_auto_match_handles_line_wrap_both_directions(self):
        cases = (
            ("space-to-line", b"alpha\nbeta\n", "alpha beta"),
            ("line-to-space", b"alpha beta\n", "alpha\nbeta"),
        )
        for name, original, old in cases:
            with self.subTest(name=name):
                target = self.root / f"auto-match-{name}.txt"
                target.write_bytes(original)
                expected = server.execute_tool(
                    "safe_edit_stat", {"files": [str(target)]}
                )["files"][0]["sha256"]

                result = server.execute_tool(
                    "safe_edit_transaction",
                    {
                        "autoMatch": True,
                        "files": [
                            {
                                "file": str(target),
                                "expectedSha256": expected,
                                "operations": [
                                    {
                                        "op": "edit",
                                        "old": old,
                                        "new": "done",
                                        "expected_count": 1,
                                    }
                                ],
                            }
                        ],
                    },
                )

                operation = result["files"][0]["operations"][0]
                self.assertEqual(
                    operation["matchStrategy"],
                    "normalize-whitespace",
                )
                self.assertEqual(target.read_bytes(), b"done\n")

    def test_transaction_auto_match_count_mismatch_fails_closed(self):
        target = self.root / "auto-match-count-mismatch.txt"
        target.write_bytes(b"alpha\tbeta\nalpha\nbeta\n")
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "safe_edit_transaction",
                    "arguments": {
                        "dryRun": True,
                        "autoMatch": True,
                        "files": [
                            {
                                "file": str(target),
                                "expectedSha256": expected,
                                "operations": [
                                    {
                                        "op": "edit",
                                        "old": "alpha  beta",
                                        "new": "done",
                                        "expected_count": 1,
                                    }
                                ],
                            }
                        ],
                    },
                },
            }
        )
        payload = response["result"]["structuredContent"]

        self.assertTrue(response["result"]["isError"])
        self.assertEqual(payload["error"]["type"], "match_count_mismatch")
        self.assertEqual(payload["rootCause"], "multiple_matches")
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(payload["expectedCount"], 1)
        self.assertEqual(payload["actualCount"], 2)
        self.assertEqual(payload["failureStage"], "target")
        self.assertFalse(payload["writeAttempted"])
        self.assertNotIn("retryStrategy", payload)
        self.assertEqual(
            target.read_bytes(),
            b"alpha\tbeta\nalpha\nbeta\n",
        )

    def test_transaction_context_count_mismatch_is_not_retryable(self):
        target = self.root / "context-count-mismatch.txt"
        target.write_bytes(
            b"scope-a\r\nscope-b\r\ntarget\r\n"
            b"scope-a\r\nscope-b\r\ntarget\r\n"
        )
        original = target.read_bytes()
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "safe_edit_transaction",
                    "arguments": {
                        "dryRun": True,
                        "files": [
                            {
                                "file": str(target),
                                "expectedSha256": expected,
                                "operations": [
                                    {
                                        "op": "edit",
                                        "old": "target",
                                        "new": "done",
                                        "context_before": "scope-a\nscope-b",
                                        "expected_count": 1,
                                    }
                                ],
                            }
                        ],
                    },
                },
            }
        )
        payload = response["result"]["structuredContent"]

        self.assertTrue(response["result"]["isError"])
        self.assertEqual(payload["error"]["type"], "match_count_mismatch")
        self.assertEqual(payload["rootCause"], "multiple_matches")
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(payload["expectedCount"], 1)
        self.assertEqual(payload["actualCount"], 2)
        self.assertEqual(payload["failureStage"], "context_filter")
        self.assertEqual(payload["contextField"], "context_before")
        self.assertEqual(payload["matchesBeforeContext"], 2)
        self.assertEqual(payload["matchesAfterContext"], 2)
        self.assertNotIn("retryStrategy", payload)
        self.assertEqual(target.read_bytes(), original)

    def test_transaction_count_shortfall_is_not_multiple_matches(self):
        target = self.root / "count-shortfall.txt"
        target.write_bytes(b"alpha\n")
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "safe_edit_transaction",
                    "arguments": {
                        "dryRun": True,
                        "files": [
                            {
                                "file": str(target),
                                "expectedSha256": expected,
                                "operations": [
                                    {
                                        "op": "edit",
                                        "old": "alpha",
                                        "new": "done",
                                        "expected_count": 2,
                                    }
                                ],
                            }
                        ],
                    },
                },
            }
        )
        payload = response["result"]["structuredContent"]

        self.assertTrue(response["result"]["isError"])
        self.assertEqual(payload["error"]["type"], "match_count_mismatch")
        self.assertEqual(payload["rootCause"], "count_mismatch")
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(payload["expectedCount"], 2)
        self.assertEqual(payload["actualCount"], 1)
        self.assertNotIn("retryStrategy", payload)
        self.assertEqual(target.read_bytes(), b"alpha\n")

    def test_transaction_regex_count_details_cover_excess_and_shortfall(self):
        cases = (
            ("excess", 1, 2, "multiple_matches"),
            ("shortfall", 3, 2, "count_mismatch"),
        )
        for name, expected_count, actual_count, root_cause in cases:
            with self.subTest(name=name):
                target = self.root / f"regex-count-{name}.txt"
                target.write_bytes(b"alpha alpha\n")
                expected_sha = server.execute_tool(
                    "safe_edit_stat", {"files": [str(target)]}
                )["files"][0]["sha256"]

                response = server.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "safe_edit_transaction",
                            "arguments": {
                                "dryRun": True,
                                "files": [
                                    {
                                        "file": str(target),
                                        "expectedSha256": expected_sha,
                                        "operations": [
                                            {
                                                "op": "regex",
                                                "pattern": "alpha",
                                                "replacement": "done",
                                                "expected_count": expected_count,
                                            }
                                        ],
                                    }
                                ],
                            },
                        },
                    }
                )
                payload = response["result"]["structuredContent"]

                self.assertTrue(response["result"]["isError"])
                self.assertEqual(
                    payload["error"]["type"],
                    "match_count_mismatch",
                )
                self.assertEqual(payload["rootCause"], root_cause)
                self.assertEqual(payload["expectedCount"], expected_count)
                self.assertEqual(payload["actualCount"], actual_count)
                self.assertNotIn("retryStrategy", payload)
                self.assertEqual(target.read_bytes(), b"alpha alpha\n")

    def test_transaction_missing_target_is_not_reported_as_context_failure(self):
        target = self.root / "missing-target-with-context.txt"
        target.write_bytes(b"header\ncontext\n")
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "safe_edit_transaction",
                    "arguments": {
                        "dryRun": True,
                        "files": [
                            {
                                "file": str(target),
                                "expectedSha256": expected,
                                "operations": [
                                    {
                                        "op": "edit",
                                        "old": "missing",
                                        "new": "done",
                                        "context_before": "header\ncontext",
                                        "expected_count": 1,
                                    }
                                ],
                            }
                        ],
                    },
                },
            }
        )
        payload = response["result"]["structuredContent"]

        self.assertTrue(response["result"]["isError"])
        self.assertEqual(payload["failureStage"], "target")
        self.assertEqual(payload["rootCause"], "content_not_found")
        self.assertNotIn("contextField", payload)
        self.assertEqual(target.read_bytes(), b"header\ncontext\n")

    def test_transaction_failure_identifies_operation_and_target(self):
        target = self.root / "diagnostic.txt"
        target.write_bytes(b"alpha\n")
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "safe_edit_transaction",
                    "arguments": {
                        "dryRun": True,
                        "files": [
                            {
                                "file": str(target),
                                "expectedSha256": expected,
                                "operations": [
                                    {
                                        "op": "edit",
                                        "old": "alpha",
                                        "new": "beta",
                                        "expected_count": 1,
                                    },
                                    {
                                        "op": "edit",
                                        "old": "missing target",
                                        "new": "replacement",
                                        "expected_count": 1,
                                    },
                                ],
                            }
                        ],
                    },
                },
            }
        )
        payload = response["result"]["structuredContent"]

        self.assertTrue(response["result"]["isError"])
        self.assertEqual(payload["failedFile"]["index"], 1)
        self.assertEqual(payload["operationIndex"], 2)
        self.assertEqual(
            payload["failedOperation"]["targetFragment"],
            "missing target",
        )
        self.assertEqual(payload["failureReason"], "content_not_found")
        self.assertTrue(payload["dryRun"])
        self.assertEqual(payload["phase"], "prepare")
        self.assertEqual(payload["failureStage"], "target")
        self.assertFalse(payload["writeAttempted"])
        self.assertFalse(payload["statRequired"])
        self.assertEqual(target.read_bytes(), b"alpha\n")

    def test_multi_file_line_wrap_failure_retries_without_restat(self):
        first = self.root / "line-wrap-first.txt"
        second = self.root / "line-wrap-second.txt"
        first.write_bytes(b"before\n")
        second.write_bytes(b"alpha\nbeta\n")
        stats = server.execute_tool(
            "safe_edit_stat", {"files": [str(first), str(second)]}
        )["files"]
        first_sha = stats[0]["sha256"]
        second_sha = stats[1]["sha256"]

        files = [
            {
                "file": str(first),
                "expectedSha256": first_sha,
                "operations": [
                    {
                        "op": "edit",
                        "old": "before",
                        "new": "after",
                        "expected_count": 1,
                    }
                ],
            },
            {
                "file": str(second),
                "expectedSha256": second_sha,
                "operations": [
                    {
                        "op": "edit",
                        "old": "alpha beta",
                        "new": "ALPHA BETA",
                        "expected_count": 1,
                    }
                ],
            },
        ]
        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "safe_edit_transaction",
                    "arguments": {"dryRun": True, "files": files},
                },
            }
        )
        payload = response["result"]["structuredContent"]

        self.assertTrue(response["result"]["isError"])
        self.assertEqual(payload["failedFile"]["index"], 2)
        self.assertEqual(payload["rootCause"], "whitespace_difference")
        self.assertEqual(payload["failureClass"], "RETRYABLE")
        self.assertEqual(
            payload["retryStrategy"]["argumentsPatch"],
            {"autoMatch": True},
        )
        self.assertTrue(payload["dryRun"])
        self.assertEqual(payload["phase"], "prepare")
        self.assertFalse(payload["writeAttempted"])
        self.assertFalse(payload["statRequired"])
        self.assertEqual(first.read_bytes(), b"before\n")
        self.assertEqual(second.read_bytes(), b"alpha\nbeta\n")

        preview = server.execute_tool(
            "safe_edit_transaction",
            {"dryRun": True, "files": files, "autoMatch": True},
        )
        self.assertFalse(preview["written"])
        self.assertEqual(first.read_bytes(), b"before\n")
        self.assertEqual(second.read_bytes(), b"alpha\nbeta\n")

        applied = server.execute_tool(
            "safe_edit_transaction",
            {"transactionId": preview["transactionId"]},
        )
        self.assertTrue(applied["written"])
        self.assertEqual(first.read_bytes(), b"after\n")
        self.assertEqual(second.read_bytes(), b"ALPHA BETA\n")

    def test_hash_mismatch_returns_retryable_actual_sha256(self):
        target = self.root / "stale-hash.txt"
        target.write_bytes(b"alpha\n")

        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "safe_edit_transaction",
                    "arguments": {
                        "files": [
                            {
                                "file": str(target),
                                "expectedSha256": "0" * 64,
                                "operations": [
                                    {
                                        "op": "edit",
                                        "old": "alpha",
                                        "new": "beta",
                                        "expected_count": 1,
                                    }
                                ],
                            }
                        ],
                    },
                },
            }
        )
        payload = response["result"]["structuredContent"]

        self.assertTrue(response["result"]["isError"])
        self.assertEqual(payload["error"]["type"], "hash_mismatch")
        self.assertEqual(payload["failureClass"], "RETRYABLE")
        self.assertEqual(payload["expectedSha256"], "0" * 64)
        self.assertEqual(
            payload["actualSha256"], hashlib.sha256(b"alpha\n").hexdigest()
        )
        self.assertEqual(
            payload["recommendedAction"]["type"], "retry_with_actual_sha256"
        )
        self.assertEqual(
            payload["retryStrategy"]["expectedSha256"],
            payload["actualSha256"],
        )
        self.assertEqual(payload["failedFile"]["index"], 1)
        self.assertEqual(target.read_bytes(), b"alpha\n")

    def test_identical_edit_is_explicitly_skipped(self):
        target = self.root / "no-op.txt"
        target.write_bytes(b"same\n")
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        result = server.execute_tool(
            "safe_edit_transaction",
            {
                "files": [
                    {
                        "file": str(target),
                        "expectedSha256": expected,
                        "operations": [
                            {
                                "op": "edit",
                                "old": "same",
                                "new": "same",
                                "expected_count": 1,
                            }
                        ],
                    }
                ]
            },
        )

        operation = result["files"][0]["operations"][0]
        self.assertTrue(operation["skipped"])
        self.assertEqual(operation["reason"], "old_equals_new")
        self.assertFalse(result["written"])
        self.assertEqual(result["files"][0]["sha256"], expected)

    def test_transaction_exposes_fuzzy_worker_options(self):
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        transaction = next(
            tool
            for tool in response["result"]["tools"]
            if tool["name"] == "safe_edit_transaction"
        )
        properties = transaction["inputSchema"]["properties"]
        self.assertIn("autoMatch", properties)
        self.assertIn("autoEolMatch", properties)
        self.assertIn("transactionId", properties)
        self.assertIn("fuzzy", properties)
        self.assertIn("fuzzyWorkers", properties)
        self.assertEqual(
            properties["detail"]["enum"], ["compact", "full"]
        )
        self.assertEqual(
            properties["lockTimeout"]["maximum"],
            implementation.MAX_LOCK_TIMEOUT_SECONDS,
        )
        self.assertEqual(properties["lockTimeout"]["minimum"], 0)
        self.assertEqual(properties["lockStaleSeconds"]["minimum"], 0)
        self.assertTrue(transaction["annotations"]["destructiveHint"])

        stat_tool = next(
            tool
            for tool in response["result"]["tools"]
            if tool["name"] == "safe_edit_stat"
        )
        stat_properties = stat_tool["inputSchema"]["properties"]
        self.assertEqual(
            stat_properties["detail"]["enum"], ["compact", "full"]
        )
        self.assertEqual(stat_properties["lockTimeout"]["minimum"], 0)
        self.assertEqual(
            stat_properties["lockStaleSeconds"]["minimum"], 0
        )

    def test_transaction_operation_schema_matches_runtime_allowlist(self):
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        transaction = next(
            tool
            for tool in response["result"]["tools"]
            if tool["name"] == "safe_edit_transaction"
        )
        operation_schema = transaction["inputSchema"]["properties"][
            "files"
        ]["items"]["properties"]["operations"]["items"]
        allowed = set().union(
            *implementation._TRANSACTION_OPERATION_KEYS.values()
        )

        self.assertFalse(operation_schema["additionalProperties"])
        self.assertEqual(set(operation_schema["properties"]), allowed)

    def test_transaction_operation_schema_requires_operation_fields(self):
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        transaction = next(
            tool
            for tool in response["result"]["tools"]
            if tool["name"] == "safe_edit_transaction"
        )
        operation_schema = transaction["inputSchema"]["properties"][
            "files"
        ]["items"]["properties"]["operations"]["items"]
        self.assertEqual(operation_schema["required"], ["op"])
        self.assertEqual(
            operation_schema["properties"]["op"]["enum"],
            [
                "edit",
                "regex",
                "insert",
                "prepend",
                "append",
                "delete",
                "replace-lines",
                "delete-lines",
            ],
        )
        for forbidden in ("oneOf", "anyOf", "not", "const", "allOf"):
            self.assertNotIn(forbidden, operation_schema)
        description = operation_schema["description"]
        op_description = operation_schema["properties"]["op"]["description"]
        for op in implementation._TRANSACTION_OPERATION_REQUIRED_KEYS:
            self.assertIn(op, op_description)
            self.assertIn(op, description)
        self.assertIn("old+new", op_description)
        self.assertIn("pattern+replacement", op_description)
        self.assertIn("start+end or anchor_pattern", op_description)
        self.assertIn("text", op_description)
        self.assertEqual(
            set(operation_schema["properties"]),
            set().union(*implementation._TRANSACTION_OPERATION_KEYS.values()),
        )
        for key in ("offset_start", "offset_end"):
            self.assertEqual(
                operation_schema["properties"][key]["type"],
                ["integer", "string"],
            )
            self.assertEqual(
                operation_schema["properties"][key]["pattern"],
                "^[+-]?\\d+$",
            )

    def test_transaction_operation_validation_rejects_unknown_fields(self):
        for key in (
            "old_file",
            "new_file",
            "pattern_file",
            "replacement_file",
            "text_file",
            "old_base64",
            "new_stdin",
            "old_string",
            "new_string",
            "expectedCount",
        ):
            with self.subTest(key=key):
                arguments = {
                    "files": [
                        {
                            "file": "unused",
                            "expectedSha256": "0" * 64,
                            "operations": [
                                {
                                    "op": "edit",
                                    "old": "before",
                                    "new": "after",
                                    key: "invalid",
                                }
                            ],
                        }
                    ]
                }
                with self.assertRaisesRegex(
                    ToolInputError, "contains unknown field"
                ):
                    implementation._validate_transaction_arguments(arguments)

    def test_transaction_operation_validation_rejects_invalid_values(self):
        invalid_operations = (
            {"op": "edit", "old": 123, "new": "after"},
            {
                "op": "edit",
                "old": "before",
                "new": "after",
                "expected_count": 2.9,
            },
            {
                "op": "edit",
                "old": "before",
                "new": "after",
                "expected_count": True,
            },
            {
                "op": "edit",
                "old": "before",
                "new": "after",
                "first": "false",
            },
            {
                "op": "edit",
                "old": "before",
                "new": "after",
                "no_op_ok": "false",
            },
            {"op": "insert", "line": 1},
            {"op": "delete", "line": 1.9},
            {"op": "delete-lines", "start": 1.9, "end": 2},
            {"op": "delete-lines", "start": 1},
            {
                "op": "replace-lines",
                "start": 1,
                "end": 1,
                "text": "x",
                "preserve_indent": "false",
            },
            {
                "op": "replace-lines",
                "anchor_pattern": "anchor",
                "start": 1,
                "end": 1,
                "text": "x",
            },
            {
                "op": "replace-lines",
                "start": 1,
                "end": 1,
                "text": "x",
                "offset_start": 1,
            },
        )
        for operation in invalid_operations:
            with self.subTest(operation=operation):
                arguments = {
                    "files": [
                        {
                            "file": "unused",
                            "expectedSha256": "0" * 64,
                            "operations": [operation],
                        }
                    ]
                }
                with self.assertRaises(ToolInputError):
                    implementation._validate_transaction_arguments(arguments)

    def test_transaction_operation_file_transport_is_rejected_end_to_end(self):
        target = self.root / "target.txt"
        target.write_bytes(b"before\n")
        secret = self.root / "argument.txt"
        secret.write_bytes(b"must-not-be-read\n")
        expected = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "safe_edit_transaction",
                    "arguments": {
                        "files": [
                            {
                                "file": str(target),
                                "expectedSha256": expected,
                                "operations": [
                                    {"op": "append", "text_file": str(secret)}
                                ],
                            }
                        ]
                    },
                },
            }
        )

        payload = response["result"]["structuredContent"]
        self.assertTrue(response["result"]["isError"])
        self.assertEqual(payload["failureReason"], "validation_error")
        self.assertFalse(payload["written"])
        self.assertEqual(target.read_bytes(), b"before\n")
        self.assertNotIn("must-not-be-read", response["result"]["content"][0]["text"])

    def test_transaction_schema_advertises_only_batch_file_payloads(self):
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        transaction = next(
            tool
            for tool in response["result"]["tools"]
            if tool["name"] == "safe_edit_transaction"
        )
        schema = transaction["inputSchema"]
        properties = schema["properties"]

        self.assertEqual(schema["type"], "object")
        self.assertFalse(schema["additionalProperties"])
        self.assertNotIn("required", schema)
        self.assertEqual(
            set(properties), set(implementation._TRANSACTION_ARGUMENT_KEYS)
        )
        self.assertTrue(
            set(implementation._TRANSACTION_FILE_KEYS).isdisjoint(properties)
        )
        for key in ("oneOf", "anyOf", "not", "maxProperties", "const"):
            self.assertNotIn(key, schema)
        for key in ("files", "transactionId", "cancelTransactionId"):
            self.assertIn(key, properties["files"]["description"])

    def test_broadcast_schemas_render_safe_flat_json_schema(self):
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        tools = response["result"]["tools"]
        forbidden_keys = {
            "oneOf",
            "anyOf",
            "not",
            "maxProperties",
            "const",
            "allOf",
            "$ref",
            "$defs",
            "definitions",
        }

        def walk(value, path):
            if isinstance(value, dict):
                for key, child in value.items():
                    self.assertNotIn(
                        key, forbidden_keys, f"{path}.{key}"
                    )
                    walk(child, f"{path}.{key}")
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    walk(child, f"{path}[{index}]")

        def render_depth(schema, current=0):
            if not isinstance(schema, dict):
                return current
            depths = [current]
            if "items" in schema:
                depths.append(render_depth(schema["items"], current + 1))
            for child in (schema.get("properties") or {}).values():
                depths.append(render_depth(child, current + 1))
            return max(depths)

        for tool in tools:
            with self.subTest(tool=tool["name"]):
                self.assertEqual(tool["inputSchema"]["type"], "object")
                self.assertFalse(tool["inputSchema"]["additionalProperties"])
                walk(tool["inputSchema"], tool["name"] + ".inputSchema")
                self.assertLess(
                    render_depth(tool["inputSchema"]),
                    8,
                    "OpenCode code-mode renderer degrades at depth > 8",
                )

        transaction_schema = next(
            tool["inputSchema"]
            for tool in tools
            if tool["name"] == "safe_edit_transaction"
        )
        properties = transaction_schema["properties"]
        for key in (
            "files",
            "dryRun",
            "transactionId",
            "cancelTransactionId",
            "detail",
            "maxBytes",
            "autoMatch",
            "autoEolMatch",
            "fuzzy",
            "fuzzyWorkers",
            "lockTimeout",
            "lockStaleSeconds",
        ):
            self.assertIn(key, properties)
        self.assertEqual(
            properties["fuzzyWorkers"]["type"], ["string", "integer"]
        )
        self.assertEqual(properties["fuzzyWorkers"]["pattern"], "^auto$")

        file_schema = properties["files"]["items"]
        self.assertEqual(file_schema["type"], "object")
        self.assertEqual(file_schema["required"], ["file"])
        for key in (
            "file",
            "action",
            "expectedSha256",
            "operations",
            "text",
            "encoding",
            "lineEnding",
            "finalNewline",
        ):
            self.assertIn(key, file_schema["properties"])
        operation_schema = file_schema["properties"]["operations"]["items"]
        self.assertEqual(
            operation_schema["properties"]["op"]["enum"],
            [
                "edit",
                "regex",
                "insert",
                "prepend",
                "append",
                "delete",
                "replace-lines",
                "delete-lines",
            ],
        )
        for key in (
            "old",
            "new",
            "expected_count",
            "pattern",
            "replacement",
            "text",
            "line",
            "start",
            "end",
            "anchor_pattern",
            "offset_start",
            "offset_end",
        ):
            self.assertIn(key, operation_schema["properties"])

        second = server.handle_message(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        )
        self.assertEqual(
            json.dumps(tools, sort_keys=True, separators=(",", ":")),
            json.dumps(
                second["result"]["tools"],
                sort_keys=True,
                separators=(",", ":"),
            ),
        )

    def test_transaction_item_schema_routes_cross_field_errors_to_server(self):
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        transaction_schema = next(
            tool["inputSchema"]
            for tool in response["result"]["tools"]
            if tool["name"] == "safe_edit_transaction"
        )
        target = self.root / "cross-field.txt"
        original = b"alpha\n"
        target.write_bytes(original)
        sha = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]
        marker_old = "SESSION_MARKER_OLD_" + ("x" * 600)

        cases = [
            (
                {
                    "detail": "compact",
                    "files": [{
                        "file": str(target),
                        "expectedSha256": sha,
                        "text": "",
                        "operations": [{
                            "op": "edit",
                            "old": marker_old,
                            "new": "replacement",
                            "expected_count": 1,
                        }],
                    }],
                },
                "files[0] must not mix text and operations",
            ),
            (
                {
                    "detail": "compact",
                    "files": [{
                        "file": str(target),
                        "action": "edit",
                        "text": marker_old,
                    }],
                },
                "files[0].text is not allowed for edit",
            ),
            (
                {
                    "detail": "compact",
                    "files": [{
                        "file": str(self.root / "missing-encoding.txt"),
                        "action": "create",
                        "text": "new\n",
                        "lineEnding": "lf",
                    }],
                },
                "files[0].encoding is required",
            ),
            (
                {
                    "detail": "compact",
                    "files": [{
                        "file": str(self.root / "preserve-encoding.txt"),
                        "action": "create",
                        "text": "new\n",
                        "encoding": "preserve",
                        "lineEnding": "lf",
                    }],
                },
                "files[0].encoding must be explicit for create",
            ),
            (
                {
                    "detail": "compact",
                    "files": [{
                        "file": str(self.root / "preserve-eol.txt"),
                        "action": "create",
                        "text": "new\n",
                        "encoding": "utf-8",
                        "lineEnding": "preserve",
                    }],
                },
                "files[0].lineEnding must be lf, crlf, or cr for create",
            ),
            (
                {
                    "detail": "compact",
                    "files": [{
                        "file": str(self.root / "create-with-hash.txt"),
                        "action": "create",
                        "text": marker_old,
                        "encoding": "utf-8",
                        "lineEnding": "lf",
                        "expectedSha256": sha,
                    }],
                },
                "files[0].expectedSha256 is not allowed for create",
            ),
        ]

        for arguments, expected_message in cases:
            with self.subTest(message=expected_message):
                self.assertTrue(_schema_accepts(transaction_schema, arguments))
                result = _tool_call(
                    "safe_edit_transaction", arguments
                )["result"]
                self.assertTrue(result["isError"])
                payload = result["structuredContent"]
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["failureReason"], "validation_error")
                self.assertEqual(
                    payload["error"]["message"], expected_message
                )
                self.assertFalse(payload["written"])
                text_out = result["content"][0]["text"]
                self.assertNotIn("Received arguments", text_out)
                self.assertNotIn(marker_old, text_out)
                self.assertNotIn(marker_old, json.dumps(payload))
                self.assertEqual(target.read_bytes(), original)

    def test_transaction_item_schema_still_enforces_types_and_keys(self):
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        transaction_schema = next(
            tool["inputSchema"]
            for tool in response["result"]["tools"]
            if tool["name"] == "safe_edit_transaction"
        )
        valid_edit = {
            "file": "existing.txt",
            "expectedSha256": "a" * 64,
            "operations": [{
                "op": "edit",
                "old": "alpha",
                "new": "beta",
                "expected_count": 1,
            }],
        }
        valid_payloads = [
            {"files": [valid_edit]},
            {
                "files": [{
                    "file": "new.txt",
                    "action": "create",
                    "text": "hello\n",
                    "encoding": "utf-8",
                    "lineEnding": "lf",
                }]
            },
            {
                "files": [{
                    "file": "inferred-create.txt",
                    "text": "hello\n",
                    "encoding": "utf-8",
                    "lineEnding": "lf",
                }]
            },
            {"transactionId": "tx_abc"},
            {"cancelTransactionId": "tx_abc"},
        ]
        for arguments in valid_payloads:
            with self.subTest(valid=arguments):
                self.assertTrue(_schema_accepts(transaction_schema, arguments))

        invalid_payloads = [
            {"files": [{"operations": valid_edit["operations"]}]},
            {"files": [dict(valid_edit, file="")]},
            {"files": [dict(valid_edit, text=123)]},
            {"files": [{"file": "a.txt", "text": 123}]},
            {"files": [dict(valid_edit, operations=[])]},
            {"files": [dict(valid_edit, action="bogus")]},
            {"files": [dict(valid_edit, lineEnding="bogus")]},
            {"files": [dict(valid_edit, expectedSha256="nothex")]},
        ]
        for arguments in invalid_payloads:
            with self.subTest(invalid=arguments):
                self.assertFalse(_schema_accepts(transaction_schema, arguments))

        # Per-op required fields and top-level mutual exclusion stay enforced by
        # the server even though the flattened schema no longer encodes them.
        runtime_invalid_payloads = [
            {
                "files": [
                    dict(
                        valid_edit,
                        operations=[{"op": "edit", "old": "a"}],
                    )
                ]
            },
            {"files": [valid_edit], "transactionId": "tx_abc"},
        ]
        for arguments in runtime_invalid_payloads:
            with self.subTest(runtime_invalid=arguments):
                self.assertTrue(_schema_accepts(transaction_schema, arguments))
                result = _tool_call(
                    "safe_edit_transaction", arguments
                )["result"]
                self.assertTrue(result["isError"])
                payload = result["structuredContent"]
                self.assertEqual(payload["failureReason"], "validation_error")
                self.assertEqual(payload["error"]["type"], "validation_error")
                self.assertEqual(
                    payload["error"]["allowedFields"],
                    sorted(implementation._TRANSACTION_ARGUMENT_KEYS),
                )

    def test_transaction_item_unknown_fields_route_to_concise_server_error(self):
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        transaction_schema = next(
            tool["inputSchema"]
            for tool in response["result"]["tools"]
            if tool["name"] == "safe_edit_transaction"
        )
        target = self.root / "misplaced-item-field.txt"
        original = b"alpha beta\n"
        target.write_bytes(original)
        sha = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]
        marker_old = "MISPLACED_MARKER_" + ("y" * 12000)

        for field in ("expected_count", "old_string"):
            value = 1 if field == "expected_count" else "alpha"
            item = {
                "file": str(target),
                "expectedSha256": sha,
                field: value,
                "operations": [{
                    "op": "edit",
                    "old": marker_old,
                    "new": "z",
                    "expected_count": 1,
                }],
            }
            arguments = {"dryRun": True, "detail": "compact", "files": [item]}
            with self.subTest(field=field):
                self.assertTrue(_schema_accepts(transaction_schema, arguments))
                result = _tool_call("safe_edit_transaction", arguments)["result"]
                self.assertTrue(result["isError"])
                payload = result["structuredContent"]
                self.assertEqual(payload["failureReason"], "validation_error")
                self.assertEqual(payload["error"]["type"], "validation_error")
                message = payload["error"]["message"]
                self.assertIn("files[0]", message)
                self.assertIn(field, message)
                self.assertIn("unknown field", message)
                text_out = result["content"][0]["text"]
                self.assertLess(len(text_out), 1500)
                self.assertNotIn("Received arguments", text_out)
                self.assertNotIn(marker_old, text_out)
                self.assertNotIn(marker_old, json.dumps(payload))
                self.assertEqual(target.read_bytes(), original)

    def test_validation_error_reports_allowed_fields_and_recovery_hint(self):
        result = _tool_call(
            "safe_edit_transaction",
            {"operations": [{"op": "edit", "old": "a", "new": "b"}]},
        )["result"]
        self.assertTrue(result["isError"])
        payload = result["structuredContent"]
        error = payload["error"]
        self.assertEqual(payload["failureReason"], "validation_error")
        self.assertEqual(error["type"], "validation_error")
        self.assertIn("unknown field", error["message"])
        self.assertIn("operations", error["message"])
        self.assertEqual(
            error["allowedFields"],
            sorted(implementation._TRANSACTION_ARGUMENT_KEYS),
        )
        self.assertIn("operations belongs inside files[i]", error["hint"])
        self.assertIn("safe_edit_stat", error["hint"])
        self.assertIn("allowedFields", result["content"][0]["text"])

        hints = {
            "paths": "files",
            "path": "files",
            "read": "safe_edit_stat",
            "oldString": "old/new",
            "newString": "old/new",
            "kind": "operations",
            "edits": "operations",
        }
        for key, expected in hints.items():
            with self.subTest(key=key):
                value = ["x"] if key in ("paths", "edits") else "x"
                payload = _tool_call(
                    "safe_edit_transaction", {key: value}
                )["result"]["structuredContent"]
                self.assertEqual(payload["failureReason"], "validation_error")
                self.assertIn(expected, payload["error"]["hint"])
                self.assertEqual(
                    payload["error"]["allowedFields"],
                    sorted(implementation._TRANSACTION_ARGUMENT_KEYS),
                )

        nested = _tool_call(
            "safe_edit_transaction",
            {
                "files": [
                    {
                        "file": "unused.txt",
                        "expectedSha256": "0" * 64,
                        "operations": [
                            {
                                "op": "edit",
                                "oldString": "a",
                                "newString": "b",
                            }
                        ],
                    }
                ]
            },
        )["result"]["structuredContent"]
        self.assertEqual(nested["failureReason"], "validation_error")
        self.assertIn("old", nested["error"]["hint"])
        self.assertIn("new", nested["error"]["hint"])
        self.assertEqual(
            nested["error"]["allowedFields"],
            sorted(implementation._TRANSACTION_ARGUMENT_KEYS),
        )

        stat_payload = _tool_call(
            "safe_edit_stat", {"paths": ["unused.txt"]}
        )["result"]["structuredContent"]
        self.assertEqual(stat_payload["failureReason"], "validation_error")
        self.assertIn("files", stat_payload["error"]["hint"])
        self.assertEqual(
            stat_payload["error"]["allowedFields"],
            sorted(implementation._STAT_ARGUMENT_KEYS),
        )

        missing = _tool_call("safe_edit_transaction", {})["result"][
            "structuredContent"
        ]
        self.assertEqual(missing["failureReason"], "validation_error")
        self.assertIn("operations", missing["error"]["hint"])
        self.assertIn("old/new", missing["error"]["hint"])
        self.assertEqual(
            missing["error"]["allowedFields"],
            sorted(implementation._TRANSACTION_ARGUMENT_KEYS),
        )

        missing_op = _tool_call(
            "safe_edit_transaction",
            {
                "files": [
                    {
                        "file": "unused.txt",
                        "expectedSha256": "0" * 64,
                        "operations": [{"op": "edit", "old": "a"}],
                    }
                ]
            },
        )["result"]["structuredContent"]
        self.assertEqual(missing_op["failureReason"], "validation_error")
        self.assertIn("old, new", missing_op["error"]["hint"])
        self.assertIn("oldString", missing_op["error"]["hint"])

    def test_transaction_retry_patch_ground_truth_and_loop_termination(self):
        def dry_run(path, op, extra=None):
            sha = server.execute_tool(
                "safe_edit_stat", {"files": [str(path)]}
            )["files"][0]["sha256"]
            arguments = {
                "dryRun": True,
                "detail": "compact",
                "files": [{
                    "file": str(path),
                    "expectedSha256": sha,
                    "operations": [op],
                }],
            }
            if extra:
                arguments.update(extra)
            result = _tool_call("safe_edit_transaction", arguments)["result"]
            return arguments, result

        p1 = self.root / "ctx-loop.txt"
        original1 = b"START\n    foo\n    bar\nEND\n"
        p1.write_bytes(original1)
        op1 = {
            "op": "edit", "old": "START\n\tfoo", "new": "X",
            "expected_count": 1, "context_after": "END",
        }
        _args1, res1 = dry_run(p1, op1)
        sc1 = res1["structuredContent"]
        self.assertEqual(sc1["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(sc1["recommendedAction"]["type"], "re_read_file")
        self.assertNotIn("retryStrategy", sc1)

        _args1b, res1b = dry_run(p1, op1, {"autoMatch": True})
        self.assertTrue(res1b["isError"])
        sc1b = res1b["structuredContent"]
        self.assertEqual(sc1b["failureClass"], "RE_READ_REQUIRED")
        self.assertNotIn("retryStrategy", sc1b)
        self.assertNotEqual(sc1b.get("recommendedAction", {}).get("type"), "retry")
        self.assertEqual(p1.read_bytes(), original1)

        p2 = self.root / "multi-relaxed.txt"
        p2.write_bytes(b"def a():\n    return 1\n\ndef b():\n  return 1\n")
        op2 = {
            "op": "edit", "old": "\treturn 1", "new": "X",
            "expected_count": 1,
        }
        _args2, res2 = dry_run(p2, op2)
        sc2 = res2["structuredContent"]
        self.assertEqual(sc2["failureClass"], "RE_READ_REQUIRED")
        self.assertNotIn("retryStrategy", sc2)

        p3 = self.root / "long-old.txt"
        original3 = (("x" * 1050) + "\n").encode("utf-8")
        p3.write_bytes(original3)
        long_old = (" " + "x" * 1050) + "\nmissing_tail\n"
        op3 = {"op": "edit", "old": long_old, "new": "X", "expected_count": 1}
        _args3, res3 = dry_run(p3, op3)
        sc3 = res3["structuredContent"]
        self.assertEqual(sc3["failureClass"], "RE_READ_REQUIRED")
        self.assertNotIn("retryStrategy", sc3)
        self.assertTrue(sc3["failedOperation"]["targetTruncated"])
        self.assertEqual(len(sc3["targetFragment"]), 1000)
        self.assertEqual(p3.read_bytes(), original3)

        p4 = self.root / "clean-indent.txt"
        original4 = b"def foo():\n    return 1\n"
        p4.write_bytes(original4)
        op4 = {
            "op": "edit", "old": "def foo():\n\treturn 1",
            "new": "def foo():\n    return 2", "expected_count": 1,
        }
        args4, res4 = dry_run(p4, op4)
        sc4 = res4["structuredContent"]
        self.assertEqual(sc4["failureClass"], "RETRYABLE")
        patch4 = sc4["retryStrategy"]["argumentsPatch"]
        self.assertEqual(patch4, {"autoMatch": True})
        retry_args = dict(args4)
        retry_args.update(patch4)
        retry_res = _tool_call("safe_edit_transaction", retry_args)["result"]
        retry_sc = retry_res["structuredContent"]
        self.assertTrue(retry_sc["ok"])
        tx_id = retry_sc["transactionId"]
        cancel_res = _tool_call(
            "safe_edit_transaction", {"cancelTransactionId": tx_id}
        )["result"]["structuredContent"]
        self.assertTrue(cancel_res["ok"])
        self.assertTrue(cancel_res["cancelled"])
        self.assertEqual(p4.read_bytes(), original4)

    def test_transaction_retry_patch_checks_post_prior_ops_buffer(self):
        def run_dry(path, ops, extra=None):
            sha = server.execute_tool(
                "safe_edit_stat", {"files": [str(path)]}
            )["files"][0]["sha256"]
            args = {
                "dryRun": True,
                "detail": "compact",
                "files": [{
                    "file": str(path),
                    "expectedSha256": sha,
                    "operations": ops,
                }],
            }
            if extra:
                args.update(extra)
            return args, _tool_call("safe_edit_transaction", args)["result"]

        neg = self.root / "seq-neg.txt"
        original_neg = b"foo\nbar\n"
        neg.write_bytes(original_neg)
        neg_ops = [
            {"op": "edit", "old": "bar\n", "new": "", "expected_count": 1},
            {"op": "edit", "old": "\tbar", "new": "baz", "expected_count": 1},
        ]
        _args, res = run_dry(neg, neg_ops)
        sc = res["structuredContent"]
        self.assertEqual(sc["failureClass"], "RE_READ_REQUIRED")
        self.assertNotIn("retryStrategy", sc)

        _args_b, res_b = run_dry(neg, neg_ops, {"autoMatch": True})
        sc_b = res_b["structuredContent"]
        self.assertEqual(sc_b["failureClass"], "RE_READ_REQUIRED")
        self.assertNotIn("retryStrategy", sc_b)
        self.assertEqual(neg.read_bytes(), original_neg)

        pos = self.root / "seq-pos.txt"
        original_pos = b"foo\nbar\n"
        pos.write_bytes(original_pos)
        pos_ops = [
            {"op": "edit", "old": "foo", "new": "FOO", "expected_count": 1},
            {"op": "edit", "old": "\tbar", "new": "baz", "expected_count": 1},
        ]
        pos_args, pos_res = run_dry(pos, pos_ops)
        pos_sc = pos_res["structuredContent"]
        self.assertEqual(pos_sc["failureClass"], "RETRYABLE")
        patch = pos_sc["retryStrategy"]["argumentsPatch"]
        self.assertEqual(patch, {"autoMatch": True})
        retry_args = dict(pos_args)
        retry_args.update(patch)
        retry_sc = _tool_call(
            "safe_edit_transaction", retry_args
        )["result"]["structuredContent"]
        self.assertTrue(retry_sc["ok"])
        cancel = _tool_call(
            "safe_edit_transaction",
            {"cancelTransactionId": retry_sc["transactionId"]},
        )["result"]["structuredContent"]
        self.assertTrue(cancel["ok"])
        self.assertEqual(pos.read_bytes(), original_pos)

    def test_stat_rejects_duplicate_files_with_indexed_validation_error(self):
        target = self.root / "dup-stat.txt"
        target.write_bytes(b"l1\nl2\nl3\nl4\nl5\n")
        other = self.root / "other-stat.txt"
        other.write_bytes(b"x\n")

        tools_resp = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )["result"]["tools"]
        stat_tool = next(t for t in tools_resp if t["name"] == "safe_edit_stat")
        self.assertIn("one entry per file", stat_tool["description"])
        self.assertIn(
            "one entry per file",
            stat_tool["inputSchema"]["properties"]["files"]["description"],
        )

        dup_cases = [
            [
                {"file": str(target), "read": True, "startLine": 1, "endLine": 2},
                {"file": str(target), "read": True, "startLine": 3, "endLine": 4},
            ],
            [str(target), {"file": str(target), "read": True, "startLine": 2, "endLine": 3}],
        ]
        for files in dup_cases:
            with self.subTest(files=files):
                result = _tool_call(
                    "safe_edit_stat", {"detail": "compact", "files": files}
                )["result"]
                self.assertTrue(result["isError"])
                payload = result["structuredContent"]
                self.assertEqual(payload["failureReason"], "validation_error")
                self.assertEqual(payload["error"]["type"], "validation_error")
                msg = payload["error"]["message"]
                self.assertIn("files[1]", msg)
                self.assertIn("files[0]", msg)
                self.assertIn("duplicate", msg)
                self.assertLess(len(result["content"][0]["text"]), 1200)

        ok_result = _tool_call(
            "safe_edit_stat",
            {"detail": "compact", "files": [str(target), str(other)]},
        )["result"]["structuredContent"]
        self.assertTrue(ok_result["ok"])
        self.assertEqual(len(ok_result["files"]), 2)

    def test_transaction_missing_fence_failure_returns_fragment_for_recovery(self):
        fence = "   ```"
        content = (
            '         "binaryDir": "${sourceDir}/build",\n'
            '         "cacheVariables": {\n'
            '           "SKETCHUP_SDK": "<本机 SketchUp SDK 路径>",\n'
            '           "BOOST_SDK": "<本机 Boost 1.80 路径>",\n'
            '           "OPENSSL_SDK": "<本机 OpenSSL 路径>",\n'
            '           "DFC_ACADSDK_SOURCE_DIR": "<本机 AcadSDK 路径>"\n'
            '         }\n'
            '       }\n'
            '     ]\n'
            '   }\n'
            '   ```\n'
            '\n'
            '   配置后用 `cmake --preset local`、`cmake --build build --config Release --target dfc-sulayout`。\n'
            '3. **本机环境变量**：`SKETCHUP_SDK`、`BOOST_SDK`、`OPENSSL_SDK` 与 `DFC_ACCORECONSOLE` 均支持同名环境变量注入；也可把 `set` 语句写到 `build/local-env.bat`（位于已忽略的 `build/` 下）在本地终端先执行。`test/run_probe.py` 未指定 `--accoreconsole` 时直接读取 `DFC_ACCORECONSOLE`，两者都未设置会明确报错退出。\n\n'
        )
        old_bad = (
            '          "DFC_ACADSDK_SOURCE_DIR": "<本机 AcadSDK 路径>"\n'
            '         }\n'
            '       }\n'
            '     ]\n'
            '   }\n'
            '\n'
            '   配置后用 `cmake --preset local`、`cmake --build build --config Release --target dfc-sulayout`。\n'
            '3. **本机环境变量**：`SKETCHUP_SDK`、`BOOST_SDK`、`OPENSSL_SDK` 与 `DFC_ACCORECONSOLE` 均支持同名环境变量注入；也可把 `set` 语句写到 `build/local-env.bat`（位于已忽略的 `build/` 下）在本地终端先执行。`test/run_probe.py` 未指定 `--accoreconsole` 时直接读取 `DFC_ACCORECONSOLE`，两者都未设置会明确报错退出。'
        )
        self.assertIn(fence, content)
        target = self.root / "AGENTS-repro.md"
        original_bytes = content.encode("utf-8")
        target.write_bytes(original_bytes)
        sha = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )["files"][0]["sha256"]

        result = _tool_call(
            "safe_edit_transaction",
            {
                "dryRun": True,
                "detail": "compact",
                "files": [{
                    "file": str(target),
                    "expectedSha256": sha,
                    "operations": [{
                        "op": "edit",
                        "old": old_bad,
                        "new": "updated",
                        "expected_count": 1,
                    }],
                }],
            },
        )["result"]
        self.assertTrue(result["isError"])
        payload = result["structuredContent"]
        self.assertEqual(payload["rootCause"], "content_not_found")
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(payload["recommendedAction"]["type"], "re_read_file")
        self.assertNotIn("retryStrategy", payload)
        self.assertFalse(payload["writeAttempted"])
        self.assertFalse(payload["statRequired"])
        fragment = payload["closestMatch"]["fragment"]
        self.assertIn(fragment, content)
        self.assertIn(fence, fragment)
        self.assertEqual(target.read_bytes(), original_bytes)

        source_line = next(
            line for line in fragment.splitlines()
            if '"DFC_ACADSDK_SOURCE_DIR"' in line
        )
        preview = _tool_call(
            "safe_edit_transaction",
            {
                "dryRun": True,
                "detail": "compact",
                "files": [{
                    "file": str(target),
                    "operations": [{
                        "op": "edit",
                        "old": source_line,
                        "new": source_line.replace(
                            "<本机 AcadSDK 路径>", "<已更新路径>"
                        ),
                        "expected_count": 1,
                    }],
                }],
            },
        )["result"]["structuredContent"]
        self.assertTrue(preview["ok"])
        self.assertIn("transactionId", preview)

        confirmed = _tool_call(
            "safe_edit_transaction",
            {"transactionId": preview["transactionId"]},
        )["result"]["structuredContent"]
        self.assertTrue(confirmed["written"])
        self.assertIn(
            "<已更新路径>", target.read_text(encoding="utf-8")
        )

    def test_resource_limits_match_runtime_and_tool_schemas(self):
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        tools = {
            tool["name"]: tool for tool in response["result"]["tools"]
        }
        stat_schema = tools["safe_edit_stat"]["inputSchema"]
        transaction_schema = tools["safe_edit_transaction"]["inputSchema"]
        stat_files = stat_schema["properties"]["files"]
        transaction_files = transaction_schema["properties"]["files"]

        self.assertEqual(stat_files["maxItems"], implementation.MAX_FILES)
        self.assertEqual(
            transaction_files["maxItems"], implementation.MAX_FILES
        )
        self.assertEqual(
            stat_schema["properties"]["maxBytes"]["maximum"],
            implementation.MAX_FILE_BYTES,
        )
        self.assertEqual(
            transaction_schema["properties"]["maxBytes"]["maximum"],
            implementation.MAX_FILE_BYTES,
        )
        self.assertEqual(
            stat_schema["properties"]["maxBytes"]["default"],
            implementation.DEFAULT_FILE_BYTES,
        )
        self.assertEqual(
            transaction_schema["properties"]["maxBytes"]["default"],
            implementation.DEFAULT_FILE_BYTES,
        )
        self.assertEqual(
            implementation.ARG_TEMPLATES["transaction"].max_bytes,
            implementation.DEFAULT_FILE_BYTES,
        )
        stat_item_max = stat_files["items"]["properties"]["maxBytes"][
            "maximum"
        ]
        self.assertEqual(stat_item_max, implementation.MAX_FILE_BYTES)
        operation_schema = transaction_files["items"]["properties"][
            "operations"
        ]
        self.assertEqual(
            operation_schema["maxItems"],
            implementation.MAX_OPERATIONS_PER_FILE,
        )
        for key in ("oneOf", "anyOf", "not", "maxProperties", "const"):
            self.assertNotIn(key, transaction_schema)
        self.assertEqual(
            set(transaction_schema["properties"]),
            set(implementation._TRANSACTION_ARGUMENT_KEYS),
        )
        transaction_bytes = json.dumps(
            tools["safe_edit_transaction"], separators=(",", ":")
        ).encode("utf-8")
        self.assertLessEqual(len(transaction_bytes), 7_000)
        operation_properties = operation_schema["items"]["properties"]
        self.assertTrue(operation_properties["preserve_indent"]["default"])

        implementation._validate_stat_arguments(
            {
                "files": [
                    f"unused-{i}" for i in range(implementation.MAX_FILES)
                ],
                "maxBytes": implementation.MAX_FILE_BYTES,
            }
        )
        with self.assertRaisesRegex(ToolInputError, "at most 128 items"):
            implementation._validate_stat_arguments(
                {"files": ["unused"] * (implementation.MAX_FILES + 1)}
            )
        with self.assertRaisesRegex(ToolInputError, "maxBytes must be at most"):
            implementation._validate_stat_arguments(
                {
                    "files": ["unused"],
                    "maxBytes": implementation.MAX_FILE_BYTES + 1,
                }
            )
        with self.assertRaisesRegex(ToolInputError, "maxBytes must be at most"):
            implementation._validate_stat_arguments(
                {
                    "files": [
                        {
                            "file": "unused",
                            "maxBytes": implementation.MAX_FILE_BYTES + 1,
                        }
                    ]
                }
            )

        def edit_item(index, operation_count):
            return {
                "file": f"unused-{index}",
                "expectedSha256": "0" * 64,
                "operations": [
                    {"op": "append", "text": ""}
                    for _ in range(operation_count)
                ],
            }

        implementation._validate_transaction_arguments(
            {
                "files": [
                    edit_item(0, implementation.MAX_OPERATIONS_PER_FILE)
                ],
                "maxBytes": implementation.MAX_FILE_BYTES,
            }
        )
        with self.assertRaisesRegex(ToolInputError, "at most 256 items"):
            implementation._validate_transaction_arguments(
                {
                    "files": [
                        edit_item(
                            0, implementation.MAX_OPERATIONS_PER_FILE + 1
                        )
                    ]
                }
            )
        aggregate = [
            edit_item(index, implementation.MAX_OPERATIONS_PER_FILE)
            for index in range(
                implementation.MAX_TOTAL_OPERATIONS
                // implementation.MAX_OPERATIONS_PER_FILE
            )
        ]
        implementation._validate_transaction_arguments({"files": aggregate})
        with self.assertRaisesRegex(
            ToolInputError, "at most 1024 operations"
        ):
            implementation._validate_transaction_arguments(
                {"files": aggregate + [edit_item(99, 1)]}
            )
        with self.assertRaisesRegex(ToolInputError, "at most 128 items"):
            implementation._validate_transaction_arguments(
                {
                    "files": [
                        edit_item(index, 1)
                        for index in range(implementation.MAX_FILES + 1)
                    ]
                }
            )
        with self.assertRaisesRegex(ToolInputError, "transactionId only"):
            implementation._validate_transaction_arguments(
                {"transactionId": "tx_example", "dryRun": False}
            )

    def test_transaction_validates_fuzzy_worker_options(self):
        for value in (0, 9, True, 2.5, "2"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(
                    ToolInputError,
                    "fuzzyWorkers must be auto or an integer from 1 to 8",
                ):
                    server.execute_tool(
                        "safe_edit_transaction",
                        {
                            "files": [{"file": "unused"}],
                            "fuzzyWorkers": value,
                        },
                    )

    def test_transaction_validates_fuzzy_flags(self):
        for name in ("autoMatch", "fuzzy"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(
                    ToolInputError,
                    f"{name} must be a boolean",
                ):
                    server.execute_tool(
                        "safe_edit_transaction",
                        {
                            "files": [{"file": "unused"}],
                            name: 1,
                        },
                    )

    def test_tool_content_validation_returns_error_results(self):
        valid_create = {
            "file": str(self.root / "new.txt"),
            "action": "create",
            "text": "content\n",
            "encoding": "utf-8",
            "lineEnding": "lf",
        }
        invalid_calls = (
            (
                "safe_edit_preflight",
                {"file": "example.txt", "unknown": True},
            ),
            (
                "safe_edit_stat",
                {
                    "files": [
                        {
                            "file": "example.txt",
                            "followSymlink": "false",
                        }
                    ]
                },
            ),
            (
                "safe_edit_stat",
                {"files": [{"file": "example.txt", "unknown": 1}]},
            ),
            (
                "safe_edit_transaction",
                {
                    "files": [
                        {**valid_create, "followSymlink": "false"}
                    ]
                },
            ),
            (
                "safe_edit_transaction",
                {"files": [{**valid_create, "unknown": 1}]},
            ),
            (
                "safe_edit_transaction",
                {
                    "files": [
                        {
                            "file": "edit.txt",
                            "operations": [{"op": "append", "text": "x"}],
                            "expectedSha256": "0" * 63,
                        }
                    ]
                },
            ),
            (
                "safe_edit_transaction",
                {
                    "files": [
                        {
                            "file": "edit.txt",
                            "operations": ["not-an-object"],
                            "expectedSha256": "0" * 64,
                        }
                    ]
                },
            ),
            (
                "safe_edit_transaction",
                {
                    "files": [
                        {
                            "file": "new.txt",
                            "action": "create",
                            "text": "content",
                        }
                    ]
                },
            ),
            (
                "safe_edit_transaction",
                {"files": [valid_create], "unknown": True},
            ),
            (
                "safe_edit_transaction",
                {"files": [valid_create], "action": "batch"},
            ),
            (
                "safe_edit_transaction",
                {"files": [{**valid_create, "forceWrite": True}]},
            ),
            (
                "safe_edit_transaction",
                {"files": [{**valid_create, "inputEncoding": "gbk"}]},
            ),
            (
                "safe_edit_transaction",
                {"files": [{**valid_create, "followSymlink": True}]},
            ),
        )

        for request_id, (name, arguments) in enumerate(
            invalid_calls, start=100
        ):
            with self.subTest(name=name, arguments=arguments):
                response = server.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    }
                )
                self.assertNotIn("error", response)
                result = response["result"]
                self.assertTrue(result["isError"])
                payload = result["structuredContent"]
                self.assertEqual(payload["failureReason"], "validation_error")
                self.assertFalse(payload["written"])
                self.assertEqual(
                    json.loads(result["content"][0]["text"]), payload
                )

    def test_false_transaction_flags_are_not_truthiness_coerced(self):
        item = {
            "file": str(self.root / "new.txt"),
            "action": "create",
            "text": "content\n",
            "encoding": "utf-8",
            "lineEnding": "lf",
            "allowNul": False,
            "trimTrailingWhitespace": False,
            "diff": False,
        }
        implementation._validate_transaction_arguments({"files": [item]})
        args = implementation._fresh_args("transaction")
        implementation._configure_match_options(args, {})
        child = server.core.request_item_args(args, item, True)

        self.assertFalse(child.follow_symlink)
        self.assertFalse(child.force_write)
        self.assertFalse(child.allow_nul)
        self.assertFalse(child.trim_trailing_whitespace)
        self.assertFalse(child.diff)

    def test_transaction_rejects_non_finite_and_excessive_lock_numbers(self):
        invalid_values = (
            -1,
            float("nan"),
            float("inf"),
            float("-inf"),
            1e999,
            10 ** 1000,
        )
        for name in ("lockTimeout", "lockStaleSeconds"):
            for value in invalid_values:
                with self.subTest(name=name, value=value), self.assertRaisesRegex(
                    ToolInputError, "finite non-negative number"
                ):
                    server.execute_tool(
                        "safe_edit_stat",
                        {"files": ["unused"], name: value},
                    )

        with self.assertRaisesRegex(ToolInputError, "must be at most"):
            server.execute_tool(
                "safe_edit_stat",
                {
                    "files": ["unused"],
                    "lockTimeout": (
                        implementation.MAX_LOCK_TIMEOUT_SECONDS + 1
                    ),
                },
            )

        target = self.root / "zero-lock-options.txt"
        target.write_bytes(b"content\n")
        result = server.execute_tool(
            "safe_edit_stat",
            {
                "files": [str(target)],
                "lockTimeout": 0,
                "lockStaleSeconds": 0,
            },
        )
        self.assertTrue(result["ok"])

    def test_stdio_rejects_invalid_wire_json_and_continues(self):
        ping = b'{"jsonrpc":"2.0","id":7,"method":"ping"}\n'
        long_integer = (
            b'{"jsonrpc":"2.0","id":'
            + b"9" * (implementation.MAX_JSON_INTEGER_DIGITS + 1)
            + b',"method":"ping"}\n'
        )
        deep_nesting = (
            b"[" * 2000 + b"0" + b"]" * 2000 + b"\n"
        )
        invalid_packets = (
            b'{"jsonrpc":"2.0","id":NaN,"method":"ping"}\n',
            b'{"jsonrpc":"2.0","id":Infinity,"method":"ping"}\n',
            b'{"jsonrpc":"2.0","id":-Infinity,"method":"ping"}\n',
            b'{"jsonrpc":"2.0","id":1e999,"method":"ping"}\n',
            long_integer,
            deep_nesting,
            b"\xff\n",
        )

        for packet in invalid_packets:
            with self.subTest(packet=packet[:80]):
                source = io.BytesIO(packet + ping)
                target = io.BytesIO()
                implementation.serve(source, target)
                responses = [
                    json.loads(line)
                    for line in target.getvalue().splitlines()
                ]
                self.assertEqual(len(responses), 2)
                self.assertEqual(responses[0]["error"]["code"], -32700)
                self.assertIsNone(responses[0]["id"])
                self.assertEqual(responses[1], {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "result": {},
                })

    def test_wire_json_nesting_boundary_is_explicit(self):
        at_limit = (
            b"[" * implementation.MAX_JSON_NESTING
            + b"0"
            + b"]" * implementation.MAX_JSON_NESTING
        )
        too_deep = b"[" + at_limit + b"]"

        self.assertIsInstance(
            implementation._decode_wire_message(at_limit), list
        )
        with self.assertRaisesRegex(ValueError, "nesting is too deep"):
            implementation._decode_wire_message(too_deep)

    def test_transaction_runs_fuzzy_workers(self):
        target = self.root / "fuzzy-workers.txt"
        target.write_bytes(
            b"prefix\r\n"
            b"def calculate(price, qty):\r\n"
            b"value = price * qty\r\n"
            b"return value\r\n"
            b"suffix\r\n"
        )
        stat_summary = server.execute_tool(
            "safe_edit_stat", {"files": [str(target)]}
        )
        expected = stat_summary["files"][0]["sha256"]

        result = server.execute_tool(
            "safe_edit_transaction",
            {
                "autoMatch": True,
                "fuzzy": True,
                "fuzzyWorkers": 2,
                "files": [
                    {
                        "file": str(target),
                        "action": "edit",
                        "expectedSha256": expected,
                        "operations": [
                            {
                                "op": "edit",
                                "old": (
                                    "def calculate(cost, qty):\n"
                                    "value = price * qty\n"
                                    "return value"
                                ),
                                "new": "done",
                                "expected_count": 1,
                            }
                        ],
                    }
                ],
            },
        )

        self.assertTrue(result["written"])
        self.assertEqual(
            result["files"][0]["matchOptions"]["fuzzyWorkers"], 2
        )
        self.assertEqual(
            target.read_bytes(), b"prefix\r\ndone\r\nsuffix\r\n"
        )

    def test_large_create_dry_run_stays_in_memory(self):
        target = self.root / "large.html"
        content = (
            "<style>body{font-family:\"A B\"}</style>\n"
            + ("x" * (512 * 1024))
        )
        result = server.execute_tool(
            "safe_edit_transaction",
            {
                "dryRun": True,
                "files": [
                    {
                        "file": str(target),
                        "action": "create",
                        "text": content,
                        "encoding": "utf-8",
                        "lineEnding": "lf",
                    }
                ],
            },
        )

        self.assertTrue(result["dryRun"])
        self.assertFalse(target.exists())
        self.assertEqual(result["transport"], "mcp-structured")
        self.assertGreater(result["files"][0]["sizeBytes"], 512 * 1024)
        self.assertEqual(result["files"][0]["diffMode"], "compact")
        self.assertTrue(result["files"][0]["diffTruncated"])
        self.assertLess(len(result["files"][0]["diff"]), 13_000)

    def test_hot_path_reuses_parser_and_skips_json_decode(self):
        target = self.root / "hot-path.txt"
        target.write_bytes(b"hot\n")
        real_loads = server.core.json.loads

        with patch.object(
            server.core,
            "build_parser",
            side_effect=AssertionError("parser rebuilt on hot path"),
        ), patch.object(
            server.core.json, "loads", wraps=real_loads
        ) as loads_mock:
            first = server.execute_tool(
                "safe_edit_stat", {"files": [str(target)]}
            )
            second = server.execute_tool(
                "safe_edit_stat", {"files": [str(target)]}
            )

        self.assertEqual(first["files"][0]["sha256"], second["files"][0]["sha256"])
        self.assertEqual(loads_mock.call_count, 0)

    def test_confirmed_dry_run_commits_prepared_plan_without_repreparing(self):
        target = self.root / "prepared-confirm.txt"
        target.write_bytes(b"before\n")
        expected = hashlib.sha256(b"before\n").hexdigest()
        arguments = {
            "dryRun": True,
            "files": [
                {
                    "file": str(target),
                    "expectedSha256": expected,
                    "operations": [
                        {
                            "op": "edit",
                            "old": "before",
                            "new": "after",
                            "expected_count": 1,
                        }
                    ],
                }
            ],
        }

        with patch.object(
            server.core,
            "prepare_transaction",
            wraps=server.core.prepare_transaction,
        ) as prepare_mock, patch.object(
            server.core,
            "commit_prepared_transaction",
            wraps=server.core.commit_prepared_transaction,
        ) as commit_mock:
            preview = server.execute_tool(
                "safe_edit_transaction", arguments
            )
            self.assertEqual(prepare_mock.call_count, 1)
            pending = implementation._PENDING_TRANSACTIONS[
                preview["transactionId"]
            ]
            prepared = pending["prepared"]
            self.assertIsInstance(prepared, server.core.PreparedTransaction)
            self.assertIsNone(pending["argumentsJson"])
            self.assertGreaterEqual(
                prepared.retained_bytes, prepared.output_bytes
            )

            with patch.object(
                server.core,
                "prepare_transaction",
                side_effect=AssertionError("confirmation must not reprepare"),
            ):
                applied = server.execute_tool(
                    "safe_edit_transaction",
                    {"transactionId": preview["transactionId"]},
                )

        self.assertEqual(commit_mock.call_count, 1)
        self.assertTrue(applied["confirmed"])
        self.assertTrue(applied["written"])
        self.assertEqual(target.read_bytes(), b"after\n")

    def test_pending_dry_run_does_not_deepcopy_payload(self):
        target = self.root / "no-deepcopy.txt"
        target.write_bytes(b"before\n")
        expected = hashlib.sha256(b"before\n").hexdigest()

        with patch(
            "copy.deepcopy",
            side_effect=AssertionError("pending payload must not be deep-copied"),
        ):
            preview = server.execute_tool(
                "safe_edit_transaction",
                {
                    "dryRun": True,
                    "files": [
                        {
                            "file": str(target),
                            "expectedSha256": expected,
                            "operations": [
                                {
                                    "op": "edit",
                                    "old": "before",
                                    "new": "after",
                                    "expected_count": 1,
                                }
                            ],
                        }
                    ],
                },
            )

        self.assertIn(
            preview["transactionId"], implementation._PENDING_TRANSACTIONS
        )

    def test_pending_snapshot_is_detached_from_caller_mutation(self):
        arguments = {
            "dryRun": True,
            "files": [
                {
                    "file": "example.txt",
                    "operations": [{"op": "append", "text": "original"}],
                }
            ],
        }

        transaction_id = implementation._remember_pending_transaction(
            arguments
        )
        arguments["files"][0]["operations"][0]["text"] = "mutated"
        arguments["files"].append({"file": "injected.txt"})
        pending = implementation._consume_pending_transaction(transaction_id)
        snapshot = json.loads(pending["argumentsJson"])

        self.assertFalse(snapshot["dryRun"])
        self.assertEqual(len(snapshot["files"]), 1)
        self.assertEqual(
            snapshot["files"][0]["operations"][0]["text"],
            "original",
        )

    def test_pending_json_rejects_nan_and_preserves_lone_surrogates(self):
        surrogate = chr(0xD800)
        encoded = implementation._encode_pending_arguments(
            {"dryRun": True, "files": [], "label": surrogate}
        )
        self.assertEqual(json.loads(encoded)["label"], surrogate)

        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value), self.assertRaisesRegex(
                ToolInputError, "cannot be cached"
            ):
                implementation._encode_pending_arguments(
                    {"dryRun": True, "files": [], "value": value}
                )

    def test_pending_prepared_plan_uses_real_retained_byte_admission(self):
        target = self.root / "prepared-size.txt"
        target.write_bytes(b"before\n" + (b"x" * (64 * 1024)))
        expected = hashlib.sha256(target.read_bytes()).hexdigest()
        arguments = {
            "dryRun": True,
            "files": [
                {
                    "file": str(target),
                    "expectedSha256": expected,
                    "operations": [
                        {
                            "op": "edit",
                            "old": "before",
                            "new": "after",
                            "expected_count": 1,
                        }
                    ],
                }
            ],
        }
        preview = server.execute_tool("safe_edit_transaction", arguments)
        prepared = implementation._PENDING_TRANSACTIONS[
            preview["transactionId"]
        ]["prepared"]

        self.assertIsInstance(prepared, server.core.PreparedTransaction)
        self.assertGreaterEqual(prepared.retained_bytes, prepared.output_bytes)

        oversized = prepared._replace(
            output_bytes=(
                implementation.MAX_PENDING_PREPARED_OUTPUT_BYTES + 1
            ),
            retained_bytes=max(
                prepared.retained_bytes,
                implementation.MAX_PENDING_PREPARED_OUTPUT_BYTES + 1,
            ),
        )
        inconsistent = prepared._replace(
            retained_bytes=prepared.output_bytes - 1
        )
        for case, candidate in (
            ("output-limit", oversized),
            ("inconsistent-size", inconsistent),
        ):
            with self.subTest(case=case):
                transaction_id = implementation._remember_pending_transaction(
                    arguments, candidate
                )
                pending = implementation._PENDING_TRANSACTIONS[transaction_id]
                self.assertIsNone(pending["prepared"])
                self.assertIsInstance(pending["argumentsJson"], bytes)

        admission_limit = (
            prepared.retained_bytes
            + implementation.PENDING_TRANSACTION_OVERHEAD_BYTES
            - 1
        )
        with patch.object(
            implementation,
            "MAX_PENDING_TRANSACTION_BYTES",
            admission_limit,
        ):
            transaction_id = implementation._remember_pending_transaction(
                arguments, prepared
            )
        pending = implementation._PENDING_TRANSACTIONS[transaction_id]
        self.assertIsNone(pending["prepared"])
        self.assertIsInstance(pending["argumentsJson"], bytes)

    def test_pending_single_item_limit_preserves_existing_tokens(self):
        existing_id = implementation._remember_pending_transaction(
            {"dryRun": True, "files": [{"file": "existing.txt"}]}
        )

        with patch.object(
            implementation, "MAX_PENDING_TRANSACTION_BYTES", 512
        ), self.assertRaisesRegex(ToolExecutionError, "cache limit"):
            implementation._remember_pending_transaction(
                {
                    "dryRun": True,
                    "files": [{"file": "new.txt", "text": "x" * 4096}],
                }
            )

        self.assertIn(existing_id, implementation._PENDING_TRANSACTIONS)

    def test_pending_ttl_expires_at_exact_boundary(self):
        now = 1234.5
        with patch.object(
            implementation.time, "monotonic", return_value=now
        ):
            transaction_id = implementation._remember_pending_transaction(
                {"dryRun": True, "files": [{"file": "example.txt"}]}
            )
        expires_at = implementation._PENDING_TRANSACTIONS[transaction_id][
            "expiresAt"
        ]

        implementation._prune_pending_transactions(expires_at - 0.001)
        self.assertIn(transaction_id, implementation._PENDING_TRANSACTIONS)
        implementation._prune_pending_transactions(expires_at)
        self.assertNotIn(transaction_id, implementation._PENDING_TRANSACTIONS)

    def test_stale_confirmation_is_business_error_and_consumes_token(self):
        target = self.root / "stale-confirmation.txt"
        target.write_bytes(b"before\n")
        expected = hashlib.sha256(b"before\n").hexdigest()
        preview = server.execute_tool(
            "safe_edit_transaction",
            {
                "dryRun": True,
                "files": [
                    {
                        "file": str(target),
                        "expectedSha256": expected,
                        "operations": [
                            {
                                "op": "edit",
                                "old": "before",
                                "new": "after",
                                "expected_count": 1,
                            }
                        ],
                    }
                ],
            },
        )
        transaction_id = preview["transactionId"]
        target.write_bytes(b"changed externally\n")

        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 41,
                "method": "tools/call",
                "params": {
                    "name": "safe_edit_transaction",
                    "arguments": {"transactionId": transaction_id},
                },
            }
        )

        self.assertNotIn("error", response)
        self.assertTrue(response["result"]["isError"])
        payload = response["result"]["structuredContent"]
        self.assertEqual(payload["error"]["type"], "hash_mismatch")
        self.assertTrue(payload["transactionIdConsumed"])
        self.assertNotIn(transaction_id, implementation._PENDING_TRANSACTIONS)
        retry = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 42,
                "method": "tools/call",
                "params": {
                    "name": "safe_edit_transaction",
                    "arguments": {"transactionId": transaction_id},
                },
            }
        )
        self.assertNotIn("error", retry)
        self.assertTrue(retry["result"]["isError"])
        retry_payload = retry["result"]["structuredContent"]
        self.assertEqual(retry_payload["failureReason"], "execution_error")
        self.assertIn("unknown or expired", retry_payload["error"]["message"])
        self.assertFalse(retry_payload["written"])

    def test_confirmation_internal_failure_reports_uncertain_write_state(self):
        target = self.root / "internal-confirmation.txt"
        target.write_bytes(b"before\n")
        expected = hashlib.sha256(b"before\n").hexdigest()
        preview = server.execute_tool(
            "safe_edit_transaction",
            {
                "dryRun": True,
                "files": [
                    {
                        "file": str(target),
                        "expectedSha256": expected,
                        "operations": [
                            {
                                "op": "edit",
                                "old": "before",
                                "new": "after",
                                "expected_count": 1,
                            }
                        ],
                    }
                ],
            },
        )
        transaction_id = preview["transactionId"]
        stderr = io.StringIO()

        with patch.object(
            implementation.core,
            "commit_prepared_transaction",
            side_effect=RuntimeError("sensitive commit detail"),
        ), patch.object(implementation.sys, "stderr", stderr):
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 411,
                    "method": "tools/call",
                    "params": {
                        "name": "safe_edit_transaction",
                        "arguments": {"transactionId": transaction_id},
                    },
                }
            )

        self.assertNotIn("error", response)
        self.assertTrue(response["result"]["isError"])
        payload = response["result"]["structuredContent"]
        self.assertEqual(payload["failureStage"], "transaction_commit")
        self.assertIsNone(payload["writeAttempted"])
        self.assertIsNone(payload["written"])
        self.assertIsNone(payload["partialWrite"])
        self.assertTrue(payload["outcomeUncertain"])
        self.assertTrue(payload["statRequired"])
        self.assertTrue(payload["transactionIdConsumed"])
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(
            payload["recommendedAction"]["type"],
            "re_stat_and_retry_with_fresh_dry_run",
        )
        self.assertEqual(
            payload["serverInstanceId"], preview["serverInstanceId"]
        )
        self.assertNotIn(transaction_id, implementation._PENDING_TRANSACTIONS)
        self.assertEqual(target.read_bytes(), b"before\n")
        self.assertNotIn("sensitive commit detail", json.dumps(payload))
        log_event = json.loads(stderr.getvalue())
        self.assertEqual(log_event["failureStage"], "transaction_commit")
        self.assertTrue(log_event["transactionIdConsumed"])
        self.assertTrue(log_event["frames"])
        self.assertNotIn("sensitive commit detail", stderr.getvalue())

    def test_direct_transaction_internal_failure_requires_restat(self):
        target = self.root / "internal-direct.txt"
        target.write_bytes(b"before\n")
        expected = hashlib.sha256(b"before\n").hexdigest()
        stderr = io.StringIO()
        with patch.object(
            implementation.core,
            "run_transaction_payload",
            side_effect=RuntimeError("sensitive direct detail"),
        ), patch.object(implementation.sys, "stderr", stderr):
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 413,
                    "method": "tools/call",
                    "params": {
                        "name": "safe_edit_transaction",
                        "arguments": {
                            "files": [
                                {
                                    "file": str(target),
                                    "expectedSha256": expected,
                                    "operations": [
                                        {
                                            "op": "edit",
                                            "old": "before",
                                            "new": "after",
                                            "expected_count": 1,
                                        }
                                    ],
                                }
                            ]
                        },
                    },
                }
            )

        payload = response["result"]["structuredContent"]
        self.assertTrue(response["result"]["isError"])
        self.assertEqual(payload["failureStage"], "transaction_commit")
        self.assertIsNone(payload["writeAttempted"])
        self.assertTrue(payload["outcomeUncertain"])
        self.assertTrue(payload["statRequired"])
        self.assertFalse(payload["transactionIdConsumed"])
        self.assertEqual(target.read_bytes(), b"before\n")
        self.assertNotIn("sensitive direct detail", json.dumps(payload))
        self.assertNotIn("sensitive direct detail", stderr.getvalue())

    def test_foreign_server_transaction_id_has_specific_recovery_feedback(self):
        foreign_instance = "0" * 16
        if foreign_instance == implementation.SERVER_INSTANCE_ID:
            foreign_instance = "f" * 16
        transaction_id = f"tx_{foreign_instance}_example"

        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 412,
                "method": "tools/call",
                "params": {
                    "name": "safe_edit_transaction",
                    "arguments": {"transactionId": transaction_id},
                },
            }
        )

        self.assertNotIn("error", response)
        self.assertTrue(response["result"]["isError"])
        payload = response["result"]["structuredContent"]
        self.assertEqual(
            payload["failureReason"],
            "transaction_server_instance_mismatch",
        )
        self.assertEqual(
            payload["transactionServerInstanceId"], foreign_instance
        )
        self.assertEqual(
            payload["serverInstanceId"], implementation.SERVER_INSTANCE_ID
        )
        self.assertFalse(payload["transactionIdConsumed"])
        self.assertFalse(payload["statRequired"])
        self.assertEqual(
            payload["recommendedAction"]["type"], "run_new_dry_run"
        )

    def test_symlink_target_change_rejects_confirmation(self):
        first = self.root / "symlink-first.txt"
        second = self.root / "symlink-second.txt"
        link = self.root / "symlink-target.txt"
        first.write_bytes(b"before\n")
        second.write_bytes(b"before\n")
        transaction_target = link
        follow_symlink = True
        confirmation_context = nullcontext()
        try:
            link.symlink_to(first)
        except (NotImplementedError, OSError):
            transaction_target = first
            follow_symlink = False
            confirmation_context = patch.object(
                server.core,
                "resolve_target_path",
                return_value=second,
            )

        expected = hashlib.sha256(b"before\n").hexdigest()
        preview = server.execute_tool(
            "safe_edit_transaction",
            {
                "dryRun": True,
                "files": [
                    {
                        "file": str(transaction_target),
                        "followSymlink": follow_symlink,
                        "expectedSha256": expected,
                        "operations": [
                            {
                                "op": "edit",
                                "old": "before",
                                "new": "after",
                                "expected_count": 1,
                            }
                        ],
                    }
                ],
            },
        )
        transaction_id = preview["transactionId"]
        if link.is_symlink():
            link.unlink()
            link.symlink_to(second)

        with confirmation_context:
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 43,
                    "method": "tools/call",
                    "params": {
                        "name": "safe_edit_transaction",
                        "arguments": {"transactionId": transaction_id},
                    },
                }
            )

        self.assertTrue(response["result"]["isError"])
        payload = response["result"]["structuredContent"]
        self.assertIn("canonical path changed", payload["error"]["message"])
        self.assertNotIn(transaction_id, implementation._PENDING_TRANSACTIONS)
        self.assertEqual(first.read_bytes(), b"before\n")
        self.assertEqual(second.read_bytes(), b"before\n")

    def test_pending_transactions_enforce_aggregate_byte_budget(self):
        target = self.root / "pending-budget.txt"
        target.write_bytes(b"before\n")
        expected = hashlib.sha256(b"before\n").hexdigest()
        arguments = {
            "dryRun": True,
            "files": [
                {
                    "file": str(target),
                    "expectedSha256": expected,
                    "operations": [
                        {
                            "op": "edit",
                            "old": "before",
                            "new": "after",
                            "expected_count": 1,
                        }
                    ],
                }
            ],
        }

        sample = server.execute_tool("safe_edit_transaction", arguments)
        sample_size = implementation._PENDING_TRANSACTIONS[
            sample["transactionId"]
        ]["sizeBytes"]
        implementation._PENDING_TRANSACTIONS.clear()
        total_limit = max(1, sample_size * 2 - 1)

        with patch.object(
            implementation, "MAX_PENDING_TOTAL_BYTES", total_limit
        ), patch.object(implementation, "MAX_PENDING_TRANSACTIONS", 32):
            first_id = server.execute_tool(
                "safe_edit_transaction", arguments
            )["transactionId"]
            with self.assertRaisesRegex(
                ToolExecutionError, "cache is full"
            ):
                server.execute_tool("safe_edit_transaction", arguments)

        self.assertLessEqual(
            sum(
                item["sizeBytes"]
                for item in implementation._PENDING_TRANSACTIONS.values()
            ),
            total_limit,
        )
        self.assertIn(first_id, implementation._PENDING_TRANSACTIONS)
        confirmed = server.execute_tool(
            "safe_edit_transaction", {"transactionId": first_id}
        )
        self.assertTrue(confirmed["confirmed"])
        self.assertEqual(target.read_bytes(), b"after\n")

    def test_pending_count_limit_preserves_existing_token(self):
        first_id = implementation._remember_pending_transaction(
            {"dryRun": True, "files": [{"file": "existing.txt"}]}
        )
        with patch.object(
            implementation, "MAX_PENDING_TRANSACTIONS", 1
        ), self.assertRaisesRegex(ToolExecutionError, "cache is full"):
            implementation._remember_pending_transaction(
                {"dryRun": True, "files": [{"file": "new.txt"}]}
            )

        self.assertIn(first_id, implementation._PENDING_TRANSACTIONS)

    def test_stdio_writer_avoids_concatenating_large_packet_and_newline(self):
        class RecordingStream:
            def __init__(self):
                self.writes = []
                self.flushes = 0

            def write(self, value):
                self.writes.append(value)

            def flush(self):
                self.flushes += 1

        stream = RecordingStream()
        implementation._write_message(
            stream,
            {"jsonrpc": "2.0", "id": 1, "result": {"text": "x" * 4096}},
        )

        self.assertEqual(len(stream.writes), 2)
        self.assertEqual(stream.writes[1], b"\n")
        self.assertEqual(stream.flushes, 1)
        self.assertEqual(json.loads(stream.writes[0])["id"], 1)

    def test_stdio_reader_checks_whitespace_without_strip_copy(self):
        class NoStripBytes(bytes):
            def strip(self, *args, **kwargs):
                raise AssertionError("serve must not copy packets with strip()")

        class Source:
            def __init__(self):
                self.lines = [
                    NoStripBytes(
                        b'{"jsonrpc":"2.0","id":7,"method":"ping"}\n'
                    ),
                    b"",
                ]

            def readline(self, _limit):
                return self.lines.pop(0)

        class Target:
            def __init__(self):
                self.writes = []

            def write(self, value):
                self.writes.append(value)

            def flush(self):
                pass

        target = Target()
        implementation.serve(Source(), target)
        response = json.loads(b"".join(target.writes))
        self.assertEqual(response["id"], 7)
        self.assertEqual(response["result"], {})

    def test_filesystem_capability_cache_survives_fresh_mcp_args(self):
        target = self.root / "cached-capability.txt"
        target.write_bytes(b"content\n")

        with patch.object(
            server.core,
            "check_fs_capability",
            wraps=server.core.check_fs_capability,
        ) as capability_mock:
            server.execute_tool("safe_edit_stat", {"files": [str(target)]})
            server.execute_tool("safe_edit_stat", {"files": [str(target)]})

        self.assertEqual(capability_mock.call_count, 1)

    def test_transaction_preview_exposes_diff_budget(self):
        paths = []
        for index in range(6):
            path = self.root / f"budget-{index}.txt"
            path.write_text(
                "\n".join(f"line {line}" for line in range(140)) + "\n",
                encoding="utf-8",
            )
            paths.append(path)
        stat = server.execute_tool(
            "safe_edit_stat", {"files": [str(path) for path in paths]}
        )
        hashes = {
            Path(item["file"]).name: item["sha256"]
            for item in stat["files"]
        }
        added = "\n".join(f"added {line}" for line in range(100))
        request = {
            "dryRun": True,
            "files": [
                {
                    "file": str(path),
                    "expectedSha256": hashes[path.name],
                    "operations": [{"op": "append", "text": added}],
                }
                for path in paths
            ],
        }
        preview = server.execute_tool("safe_edit_transaction", request)
        budget = preview["diffBudget"]

        self.assertEqual(budget["scope"], "transaction")
        self.assertLessEqual(
            budget["compactLinesUsed"], budget["compactMaxLines"]
        )
        self.assertLessEqual(
            budget["compactCharsUsed"], budget["compactMaxChars"]
        )
        self.assertTrue(budget["truncated"])
        self.assertTrue(
            all(
                "diffTruncatedBy" in item
                for item in preview["files"]
                if item.get("diff")
            )
        )

    def test_repository_version_entry_does_not_import_editing_core(self):
        code = (
            "import runpy,sys\n"
            f"sys.argv = [{str(SERVER_PATH)!r}, '--version']\n"
            "try:\n"
            f"    runpy.run_path({str(SERVER_PATH)!r}, run_name='__main__')\n"
            "except SystemExit as exc:\n"
            "    print('exit=' + str(exc.code))\n"
            "print('core-loaded=' + str('safe_edit' in sys.modules))\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", code],
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=10,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn(implementation.SERVER_VERSION, completed.stdout)
        self.assertIn("exit=0", completed.stdout)
        self.assertIn("core-loaded=False", completed.stdout)

    def test_stdio_initialize_and_tool_discovery(self):
        messages = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": _initialize_params(),
            },
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            },
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "ping"},
        ]
        completed = subprocess.run(
            [sys.executable, str(SERVER_PATH)],
            input="\n".join(json.dumps(item) for item in messages) + "\n",
            text=True,
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        responses = [
            json.loads(line)
            for line in completed.stdout.splitlines()
            if line.strip()
        ]

        self.assertEqual([item["id"] for item in responses], [1, 2, 3])
        self.assertEqual(
            responses[0]["result"]["serverInfo"]["name"], "safe-edit"
        )
        self.assertEqual(len(responses[1]["result"]["tools"]), 3)

    def test_stdio_dry_run_and_confirmation_share_server_instance(self):
        target = self.root / "stdio-confirmation.txt"
        target.write_bytes(b"before\n")
        expected = hashlib.sha256(b"before\n").hexdigest()
        process = subprocess.Popen(
            [sys.executable, str(SERVER_PATH)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self.assertIsNotNone(process.stdin)
        self.assertIsNotNone(process.stdout)
        self.assertIsNotNone(process.stderr)
        stderr_output = ""

        def exchange(message):
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()
            response_line = process.stdout.readline()
            if not response_line:
                self.fail(process.stderr.read())
            return json.loads(response_line)

        try:
            initialized = exchange(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": _initialize_params(),
                }
            )
            self.assertEqual(
                initialized["result"]["serverInfo"]["name"], "safe-edit"
            )
            preview = exchange(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "safe_edit_transaction",
                        "arguments": {
                            "dryRun": True,
                            "files": [
                                {
                                    "file": str(target),
                                    "expectedSha256": expected,
                                    "operations": [
                                        {
                                            "op": "edit",
                                            "old": "before",
                                            "new": "after",
                                            "expected_count": 1,
                                        }
                                    ],
                                }
                            ],
                        },
                    },
                }
            )
            preview_payload = preview["result"]["structuredContent"]
            self.assertFalse(preview_payload["written"])
            transaction_id = preview_payload["transactionId"]
            server_instance_id = preview_payload["serverInstanceId"]
            self.assertTrue(
                transaction_id.startswith(f"tx_{server_instance_id}_")
            )

            confirmed = exchange(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "safe_edit_transaction",
                        "arguments": {"transactionId": transaction_id},
                    },
                }
            )
            confirmed_payload = confirmed["result"]["structuredContent"]
            self.assertFalse(confirmed["result"].get("isError", False))
            self.assertTrue(confirmed_payload["written"])
            self.assertTrue(confirmed_payload["confirmed"])
            self.assertEqual(
                confirmed_payload["serverInstanceId"], server_instance_id
            )
            self.assertEqual(target.read_bytes(), b"after\n")
        finally:
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
            stderr_output = process.stderr.read()
            process.stdout.close()
            process.stderr.close()

        self.assertEqual(process.returncode, 0, stderr_output)

    def test_initialize_negotiates_supported_protocol_version(self):
        supported = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": _initialize_params("2024-11-05"),
            }
        )
        unsupported = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": _initialize_params("2099-01-01"),
            }
        )
        retired = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "initialize",
                "params": _initialize_params("2025-03-26"),
            }
        )

        self.assertEqual(
            supported["result"]["protocolVersion"], "2024-11-05"
        )
        self.assertEqual(
            unsupported["result"]["protocolVersion"], "2025-11-25"
        )
        self.assertEqual(
            retired["result"]["protocolVersion"], "2025-11-25"
        )
        self.assertNotIn(
            "2025-03-26", implementation.SUPPORTED_PROTOCOL_VERSIONS
        )

    def test_initialize_requires_protocol_capabilities_and_client_info(self):
        invalid_params = (
            {},
            {
                "protocolVersion": "",
                "capabilities": {},
                "clientInfo": {"name": "client", "version": "1.0"},
            },
            {
                "protocolVersion": "2025-11-25",
                "capabilities": [],
                "clientInfo": {"name": "client", "version": "1.0"},
            },
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": [],
            },
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "", "version": "1.0"},
            },
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "client", "version": 1},
            },
        )
        for params in invalid_params:
            with self.subTest(params=params):
                response = server.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "initialize",
                        "params": params,
                    }
                )
                self.assertEqual(response["error"]["code"], -32602)

    def test_non_object_params_return_json_rpc_error(self):
        response = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
                "params": [],
            }
        )
        self.assertEqual(response["error"]["code"], -32602)

    def test_json_rpc_rejects_invalid_envelopes_and_ids(self):
        invalid_messages = (
            {"id": 1, "method": "ping"},
            {"jsonrpc": "1.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "id": 1, "method": 7},
            {"method": "ping"},
            {"jsonrpc": "1.0", "method": "ping"},
            {"jsonrpc": "2.0", "method": 7},
            {"jsonrpc": "2.0", "id": True, "method": "ping"},
            {"jsonrpc": "2.0", "id": None, "method": "ping"},
            {"jsonrpc": "2.0", "id": 1.5, "method": "ping"},
        )
        for message in invalid_messages:
            with self.subTest(message=message):
                response = server.handle_message(message)
                self.assertEqual(response["error"]["code"], -32600)
                self.assertIsNone(response["id"])

    def test_notifications_never_execute_request_methods_or_respond(self):
        notifications = (
            {
                "jsonrpc": "2.0",
                "method": "tools/call",
                "params": {
                    "name": "safe_edit_preflight",
                    "arguments": {},
                },
            },
            {"jsonrpc": "2.0", "method": "ping"},
            {"jsonrpc": "2.0", "method": "tools/call", "params": []},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "method": "unknown/notification"},
        )
        with patch.object(implementation, "execute_tool") as execute_mock:
            for message in notifications:
                with self.subTest(message=message):
                    self.assertIsNone(server.handle_message(message))
        execute_mock.assert_not_called()

    def test_unknown_tool_and_malformed_calls_are_invalid_params(self):
        calls = (
            {
                "name": "does_not_exist",
                "arguments": {},
            },
            {"name": 7, "arguments": {}},
            {"name": "safe_edit_stat", "arguments": []},
            {"name": "safe_edit_stat", "arguments": None},
            {"name": "safe_edit_stat", "arguments": "files"},
        )
        for params in calls:
            with self.subTest(params=params):
                response = server.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": "request-id",
                        "method": "tools/call",
                        "params": params,
                    }
                )
                self.assertEqual(response["error"]["code"], -32602)
                self.assertEqual(response["id"], "request-id")

    def test_safe_edit_error_preserves_core_write_state_in_tool_result(self):
        error = implementation.core.SafeEditError("commit failed")
        core_payload = {
            "ok": False,
            "command": "transaction",
            "error": {
                "type": "rollback_error",
                "message": "commit failed",
                "reason": "rollback_error",
            },
            "failureReason": "rollback_error",
            "written": True,
            "rolledBack": False,
            "partialWrite": True,
            "rollbackConflict": True,
        }
        with patch.object(
            implementation, "execute_tool", side_effect=error
        ), patch.object(
            implementation.core,
            "build_error_payload",
            return_value=core_payload,
        ) as build_payload:
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {
                        "name": "safe_edit_transaction",
                        "arguments": {},
                    },
                }
            )

        self.assertNotIn("error", response)
        result = response["result"]
        self.assertTrue(result["isError"])
        payload = result["structuredContent"]
        self.assertEqual(
            json.loads(result["content"][0]["text"]), payload
        )
        self.assertTrue(payload["written"])
        self.assertFalse(payload["rolledBack"])
        self.assertTrue(payload["partialWrite"])
        self.assertTrue(payload["rollbackConflict"])
        self.assertEqual(payload["transport"], "mcp-structured")
        build_payload.assert_called_once_with(
            error, command="safe_edit_transaction"
        )

    def test_validation_tool_failure_remains_non_written_error(self):
        result = implementation._tool_failure(
            ValueError("invalid input"), "safe_edit_stat"
        )

        self.assertTrue(result["isError"])
        payload = result["structuredContent"]
        self.assertEqual(
            json.loads(result["content"][0]["text"]), payload
        )
        self.assertFalse(payload["written"])
        self.assertEqual(payload["failureReason"], "validation_error")
        self.assertEqual(payload["transport"], "mcp-structured")

    def test_large_tool_failure_uses_bounded_compatibility_text(self):
        marker = "failure-marker-"
        expected_sha256 = "a" * 64
        error = ToolExecutionError(
            marker + "x" * implementation.MAX_COMPAT_TEXT_BYTES,
            details={
                "failureClass": "RETRYABLE",
                "rootCause": "indentation_difference",
                "statRequired": False,
                "transactionIdConsumed": True,
                "partialWrite": False,
                "rolledBack": True,
                "rollbackConflict": False,
                "recommendedAction": {
                    "type": "retry",
                    "confidence": 0.9,
                    "note": "x" * implementation.MAX_COMPAT_TEXT_BYTES,
                },
                "retryStrategy": {
                    "expectedSha256": expected_sha256,
                    "autoMatch": True,
                    "autoEolMatch": True,
                    "argumentsPatch": {
                        "autoMatch": True,
                        "blob": "x" * implementation.MAX_COMPAT_TEXT_BYTES,
                    },
                },
            },
        )
        result = implementation._tool_failure(error, "safe_edit_transaction")
        compatibility = json.loads(result["content"][0]["text"])
        text = result["content"][0]["text"]

        self.assertTrue(result["isError"])
        self.assertTrue(compatibility["truncated"])
        self.assertEqual(
            compatibility["compatibilityTextLimitBytes"],
            implementation.MAX_COMPAT_TEXT_BYTES,
        )
        self.assertNotIn(marker, text)
        self.assertNotIn("argumentsPatch", text)
        self.assertTrue(compatibility["error"]["messageOmitted"])
        self.assertEqual(
            compatibility["error"]["messageChars"],
            len(marker) + implementation.MAX_COMPAT_TEXT_BYTES,
        )
        self.assertIn(
            marker, result["structuredContent"]["error"]["message"]
        )
        self.assertIn(
            "argumentsPatch",
            result["structuredContent"]["retryStrategy"],
        )
        self.assertEqual(compatibility["failureClass"], "RETRYABLE")
        self.assertEqual(
            compatibility["rootCause"], "indentation_difference"
        )
        self.assertIs(compatibility["statRequired"], False)
        self.assertIs(compatibility["transactionIdConsumed"], True)
        self.assertIs(compatibility["partialWrite"], False)
        self.assertIs(compatibility["rolledBack"], True)
        self.assertIs(compatibility["rollbackConflict"], False)
        self.assertEqual(
            compatibility["recommendedAction"],
            {"type": "retry", "confidence": 0.9},
        )
        self.assertEqual(
            compatibility["retryStrategy"],
            {
                "expectedSha256": expected_sha256,
                "autoMatch": True,
                "autoEolMatch": True,
            },
        )
        self.assertLess(len(text), 1024)
        self.assertLess(
            len(text.encode("utf-8")),
            implementation.MAX_COMPAT_TEXT_BYTES,
        )

    def test_large_tool_failure_keeps_short_error_message(self):
        error = ToolExecutionError(
            "short failure",
            reason="content_not_found",
            details={
                "failureClass": "USER_INPUT",
                "rootCause": "content_not_found",
                "recommendedAction": {
                    "type": "ask_user",
                    "confidence": 0.7,
                    "note": "x" * implementation.MAX_COMPAT_TEXT_BYTES,
                },
                "blob": "x" * implementation.MAX_COMPAT_TEXT_BYTES,
            },
        )
        result = implementation._tool_failure(error, "safe_edit_stat")
        compatibility = json.loads(result["content"][0]["text"])
        text = result["content"][0]["text"]

        self.assertTrue(compatibility["truncated"])
        self.assertEqual(compatibility["error"]["message"], "short failure")
        self.assertEqual(compatibility["error"]["type"], "content_not_found")
        self.assertEqual(
            compatibility["error"]["reason"], "content_not_found"
        )
        self.assertEqual(compatibility["failureClass"], "USER_INPUT")
        self.assertEqual(compatibility["rootCause"], "content_not_found")
        self.assertEqual(
            compatibility["recommendedAction"],
            {"type": "ask_user", "confidence": 0.7},
        )
        self.assertNotIn("blob", text)
        self.assertIn("blob", result["structuredContent"])
        self.assertLess(
            len(text.encode("utf-8")),
            implementation.MAX_COMPAT_TEXT_BYTES,
        )

    def test_large_tool_failure_projects_safe_retry_arguments_patch(self):
        error = ToolExecutionError(
            "whitespace retry",
            details={
                "retryStrategy": {
                    "flags": ["--auto-match"],
                    "alternativeFlags": ["--normalize-whitespace"],
                    "argumentsPatch": {
                        "autoMatch": True,
                        "autoEolMatch": False,
                        "blob": "x" * implementation.MAX_COMPAT_TEXT_BYTES,
                    },
                },
                "blob": "x" * implementation.MAX_COMPAT_TEXT_BYTES,
            },
        )
        result = implementation._tool_failure(error, "safe_edit_transaction")
        compatibility = json.loads(result["content"][0]["text"])
        text = result["content"][0]["text"]

        self.assertTrue(compatibility["truncated"])
        self.assertEqual(
            compatibility["retryStrategy"],
            {"autoMatch": True, "autoEolMatch": False},
        )
        self.assertNotIn("argumentsPatch", text)
        self.assertNotIn("alternativeFlags", text)
        self.assertIn(
            "argumentsPatch",
            result["structuredContent"]["retryStrategy"],
        )

    def test_unexpected_tool_exception_is_diagnostic_tool_failure(self):
        stderr = io.StringIO()
        with patch.object(
            implementation,
            "execute_tool",
            side_effect=RuntimeError("sensitive detail"),
        ), patch.object(implementation.sys, "stderr", stderr):
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {
                        "name": "safe_edit_preflight",
                        "arguments": {},
                    },
                }
            )

        self.assertNotIn("error", response)
        self.assertTrue(response["result"]["isError"])
        payload = response["result"]["structuredContent"]
        self.assertEqual(payload["failureReason"], "internal_execution_error")
        self.assertEqual(payload["failureStage"], "preflight_execution")
        self.assertEqual(payload["exception"]["type"], "RuntimeError")
        self.assertFalse(payload["writeAttempted"])
        self.assertFalse(payload["outcomeUncertain"])
        self.assertFalse(payload["statRequired"])
        self.assertEqual(
            payload["serverInstanceId"], implementation.SERVER_INSTANCE_ID
        )
        self.assertNotIn("sensitive detail", json.dumps(payload))
        log_event = json.loads(stderr.getvalue())
        self.assertEqual(log_event["incidentId"], payload["incidentId"])
        self.assertEqual(log_event["exception"]["type"], "RuntimeError")
        self.assertNotIn("sensitive detail", stderr.getvalue())

    def test_result_serialization_failure_keeps_write_state(self):
        stderr = io.StringIO()
        summary = {
            "ok": True,
            "command": "preflight",
            "written": False,
        }
        with patch.object(
            implementation, "execute_tool", return_value=summary
        ), patch.object(
            implementation,
            "_tool_result",
            side_effect=RuntimeError("sensitive result detail"),
        ), patch.object(implementation.sys, "stderr", stderr):
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 91,
                    "method": "tools/call",
                    "params": {
                        "name": "safe_edit_preflight",
                        "arguments": {},
                    },
                }
            )

        payload = response["result"]["structuredContent"]
        self.assertTrue(response["result"]["isError"])
        self.assertEqual(payload["failureStage"], "result_serialization")
        self.assertFalse(payload["writeAttempted"])
        self.assertFalse(payload["written"])
        self.assertNotIn("sensitive result detail", json.dumps(payload))
        self.assertNotIn("sensitive result detail", stderr.getvalue())

    def test_internal_os_error_reports_safe_metadata_without_filename(self):
        stderr = io.StringIO()
        error = PermissionError(13, "permission denied", "sensitive-name.txt")
        with patch.object(
            implementation,
            "execute_tool",
            side_effect=error,
        ), patch.object(implementation.sys, "stderr", stderr):
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 92,
                    "method": "tools/call",
                    "params": {
                        "name": "safe_edit_stat",
                        "arguments": {"files": ["target.txt"]},
                    },
                }
            )

        payload = response["result"]["structuredContent"]
        self.assertEqual(payload["exception"]["type"], "PermissionError")
        self.assertEqual(payload["exception"]["errno"], 13)
        self.assertEqual(payload["exception"]["strerror"], "permission denied")
        self.assertNotIn("sensitive-name.txt", json.dumps(payload))
        log_event = json.loads(stderr.getvalue())
        self.assertEqual(log_event["exception"], payload["exception"])
        self.assertNotIn("sensitive-name.txt", stderr.getvalue())

    def test_valid_request_execution_state_error_is_tool_result(self):
        with patch.object(
            implementation,
            "execute_tool",
            side_effect=ToolExecutionError("pending cache is full"),
        ):
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "safe_edit_transaction",
                        "arguments": {
                            "files": [
                                {
                                    "file": "new.txt",
                                    "text": "content",
                                    "encoding": "utf-8",
                                    "lineEnding": "lf",
                                }
                            ]
                        },
                    },
                }
            )

        self.assertNotIn("error", response)
        self.assertTrue(response["result"]["isError"])
        payload = response["result"]["structuredContent"]
        self.assertEqual(payload["failureReason"], "execution_error")
        self.assertFalse(payload["written"])

    def test_stdio_remove_uses_startup_workspace_root(self):
        target = self.root / "stdio-remove.txt"
        target.write_bytes(b"remove\n")
        process = subprocess.Popen(
            [
                sys.executable,
                str(SERVER_PATH),
                "--workspace-root",
                str(self.root),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self.assertIsNotNone(process.stdin)
        self.assertIsNotNone(process.stdout)
        self.assertIsNotNone(process.stderr)

        def exchange(message):
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()
            response_line = process.stdout.readline()
            if not response_line:
                self.fail(process.stderr.read())
            return json.loads(response_line)

        try:
            exchange(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": _initialize_params(),
                }
            )
            stat = exchange(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "safe_edit_stat",
                        "arguments": {"files": [str(target)]},
                    },
                }
            )
            self.assertEqual(
                stat["result"]["structuredContent"]["files"][0]["sha256"],
                hashlib.sha256(b"remove\n").hexdigest(),
            )
            preview = exchange(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "safe_edit_transaction",
                        "arguments": {
                            "dryRun": True,
                            "files": [
                                {"file": str(target), "action": "remove"}
                            ],
                        },
                    },
                }
            )
            preview_payload = preview["result"]["structuredContent"]
            self.assertTrue(preview_payload["files"][0]["wouldRemove"])
            self.assertTrue(target.exists())

            confirmed = exchange(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "safe_edit_transaction",
                        "arguments": {
                            "transactionId": preview_payload["transactionId"]
                        },
                    },
                }
            )
            confirmed_payload = confirmed["result"]["structuredContent"]
            self.assertTrue(confirmed_payload["files"][0]["removed"])
            self.assertFalse(target.exists())
        finally:
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
            stderr_output = process.stderr.read()
            process.stdout.close()
            process.stderr.close()

        self.assertEqual(process.returncode, 0, stderr_output)


    def test_success_content_text_contains_structured_json(self):
        summary = {
            "ok": True,
            "command": "preflight",
            "dryRun": True,
            "written": False,
            "message": "兼容",
        }
        with patch.object(
            implementation, "execute_tool", return_value=summary
        ):
            response = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "safe_edit_preflight",
                        "arguments": {},
                    },
                }
            )

        result = response["result"]
        self.assertEqual(
            json.loads(result["content"][0]["text"]),
            result["structuredContent"],
        )

    def test_json_string_size_fast_path_matches_json_encoding(self):
        values = (
            "",
            "plain ASCII metadata",
            'quote: "',
            "backslash: \\",
            "controls: \b\f\n\r\t",
            "boundary: \x00\x1f\x20\x7f",
            "兼容",
            "emoji: \U0001f680",
            "surrogate: \ud800",
        )
        for value in values:
            with self.subTest(value=repr(value)):
                expected = len(
                    json.dumps(
                        value,
                        ensure_ascii=True,
                        separators=(",", ":"),
                    ).encode("ascii")
                )
                self.assertEqual(
                    implementation._json_string_size_with_limit(
                        value, expected
                    ),
                    expected,
                )
                self.assertIsNone(
                    implementation._json_string_size_with_limit(
                        value, expected - 1
                    )
                )

    def test_json_string_size_plain_ascii_fast_path_does_not_iterate(self):
        class NonIterableAscii(str):
            def __iter__(self):
                raise AssertionError("plain ASCII fast path iterated")

        value = NonIterableAscii("serverInstanceId-0123456789abcdef")
        self.assertEqual(
            implementation._json_string_size_with_limit(value, 100),
            len(value) + 2,
        )

    def test_large_structured_result_uses_compact_compatibility_preview(self):
        marker = "large-diff-marker-"
        summary = {
            "ok": True,
            "command": "transaction",
            "fileCount": 1,
            "written": False,
            "dryRun": True,
            "transactionId": "tx_test",
            "transactionIdConsumed": False,
            "statRequired": False,
            "partialWrite": False,
            "rolledBack": False,
            "files": [
                {
                    "file": "large.txt",
                    "diff": marker
                    + ("x" * implementation.MAX_COMPAT_TEXT_BYTES),
                }
            ],
        }

        with patch.object(
            implementation,
            "_json_bytes",
            wraps=implementation._json_bytes,
        ) as json_bytes:
            result = implementation._tool_result(summary)
        compatibility = json.loads(result["content"][0]["text"])

        self.assertFalse(
            any(call.args and call.args[0] is summary for call in json_bytes.call_args_list)
        )
        self.assertIs(result["structuredContent"], summary)
        self.assertTrue(compatibility["truncated"])
        self.assertEqual(compatibility["ok"], True)
        self.assertEqual(compatibility["command"], "transaction")
        self.assertEqual(compatibility["fileCount"], 1)
        self.assertEqual(compatibility["written"], False)
        self.assertEqual(
            compatibility["compatibilityTextLimitBytes"],
            implementation.MAX_COMPAT_TEXT_BYTES,
        )
        self.assertEqual(compatibility["transactionId"], "tx_test")
        preview = compatibility["files"][0]
        self.assertEqual(preview["diffMode"], "compact")
        self.assertIn(marker, preview["diff"])
        self.assertTrue(preview["diffTruncated"])
        self.assertTrue(compatibility["diffBudget"]["truncated"])
        self.assertIs(compatibility["statRequired"], False)
        self.assertIs(compatibility["transactionIdConsumed"], False)
        self.assertIs(compatibility["partialWrite"], False)
        self.assertIs(compatibility["rolledBack"], False)
        self.assertEqual(
            summary["files"][0]["diff"],
            marker + ("x" * implementation.MAX_COMPAT_TEXT_BYTES),
        )
        self.assertLess(
            len(result["content"][0]["text"]),
            implementation.MAX_COMPAT_TEXT_BYTES,
        )

    def test_large_stat_many_compatibility_text_keeps_bounded_file_hashes(
        self,
    ):
        files = [
            {
                "file": f"/tmp/large-{index}-" + ("p" * 2000),
                "sha256": f"{index:064x}",
                "sizeBytes": index * 17,
                "suggestions": [
                    "large-stat-suggestion-" + ("x" * 4096)
                ],
            }
            for index in range(80)
        ]
        summary = {
            "ok": True,
            "command": "stat-many",
            "file": None,
            "files": files,
            "fileCount": len(files),
            "dryRun": True,
            "written": False,
            "skipped": True,
        }

        result = implementation._tool_result(summary)
        compatibility = json.loads(result["content"][0]["text"])
        text = result["content"][0]["text"]

        self.assertIs(result["structuredContent"], summary)
        self.assertTrue(compatibility["truncated"])
        self.assertEqual(compatibility["filesTotal"], len(files))
        self.assertTrue(compatibility["filesTruncated"])
        self.assertEqual(
            compatibility["filesReturned"], len(compatibility["files"])
        )
        self.assertGreater(len(compatibility["files"]), 0)
        self.assertLess(len(compatibility["files"]), len(files))
        preview = compatibility["files"][0]
        self.assertEqual(preview["sha256"], files[0]["sha256"])
        self.assertEqual(preview["sizeBytes"], files[0]["sizeBytes"])
        self.assertTrue(preview["file"].startswith("/tmp/large-0-"))
        self.assertLessEqual(
            len(preview["file"]), implementation.MAX_COMPAT_FILE_CHARS + 3
        )
        self.assertNotIn("suggestions", text)
        self.assertNotIn("large-stat-suggestion-", text)
        self.assertLessEqual(
            len(
                json.dumps(
                    compatibility["files"],
                    ensure_ascii=True,
                    separators=(",", ":"),
                ).encode("ascii")
            ),
            implementation.MAX_COMPAT_FILES_BYTES,
        )
        self.assertLess(
            len(text.encode("utf-8")),
            implementation.MAX_COMPAT_TEXT_BYTES,
        )
        self.assertEqual(len(summary["files"]), len(files))

    def test_large_stat_compatibility_text_keeps_single_file_hash(self):
        sha256 = "b" * 64
        summary = {
            "ok": True,
            "file": "/tmp/single-stat-target-" + ("p" * 2000),
            "command": "stat",
            "sizeBytes": 12345,
            "sha256": sha256,
            "editStrategy": "safe-edit",
            "suggestions": [
                "large-stat-suggestion-" + ("x" * 4096)
            ] * 80,
            "dryRun": True,
            "written": False,
            "skipped": True,
        }

        result = implementation._tool_result(summary)
        compatibility = json.loads(result["content"][0]["text"])
        text = result["content"][0]["text"]

        self.assertIs(result["structuredContent"], summary)
        self.assertTrue(compatibility["truncated"])
        self.assertEqual(compatibility["filesTotal"], 1)
        self.assertFalse(compatibility["filesTruncated"])
        self.assertEqual(len(compatibility["files"]), 1)
        preview = compatibility["files"][0]
        self.assertEqual(preview["sha256"], sha256)
        self.assertEqual(preview["sizeBytes"], 12345)
        self.assertTrue(preview["file"].startswith("/tmp/single-stat-target-"))
        self.assertLessEqual(
            len(preview["file"]), implementation.MAX_COMPAT_FILE_CHARS + 3
        )
        self.assertNotIn("large-stat-suggestion-", text)
        self.assertLess(
            len(text.encode("utf-8")),
            implementation.MAX_COMPAT_TEXT_BYTES,
        )
        self.assertEqual(summary["sha256"], sha256)

    def test_repository_launcher_reports_package_version(self):
        completed = subprocess.run(
            [sys.executable, str(SERVER_PATH), "--version"],
            text=True,
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        self.assertEqual(completed.stdout.strip(), implementation.SERVER_VERSION)

    def test_benchmark_validates_every_timed_result(self):
        benchmark_path = REPO_ROOT / "tests" / "perf" / "benchmark.py"
        spec = importlib.util.spec_from_file_location(
            "safe_edit_benchmark_test", benchmark_path
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        benchmark = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(benchmark)
        outputs = iter([1, 2, 3])
        validated = []

        result = benchmark.measure(
            "validation-test",
            lambda: next(outputs),
            input_bytes=0,
            iterations=3,
            warmups=0,
            validate=validated.append,
            trace_memory=False,
        )

        self.assertEqual(validated, [1, 2, 3])
        self.assertEqual(result["iterations"], 3)

    def test_benchmark_mcp_request_timeout_kills_and_names_method(self):
        benchmark = _load_benchmark()
        stdout = _FakeBenchmarkStdout()
        process = _FakeBenchmarkProcess(stdout)
        with patch.object(
            benchmark.subprocess, "Popen", return_value=process
        ):
            session = benchmark.McpSession(timeout=0.05)
        reader = session._reader
        try:
            with self.assertRaisesRegex(
                RuntimeError, "timed out.*initialize"
            ):
                session.request("initialize")
        finally:
            session.close()
            session.close()

        self.assertTrue(process.killed)
        self.assertFalse(reader.is_alive())
        self.assertTrue(process.stdin.closed)
        self.assertTrue(stdout.closed)

    def test_benchmark_mcp_request_eof_names_method(self):
        benchmark = _load_benchmark()
        stdout = _FakeBenchmarkStdout(block_if_empty=False)
        process = _FakeBenchmarkProcess(stdout)
        with patch.object(
            benchmark.subprocess, "Popen", return_value=process
        ):
            session = benchmark.McpSession(timeout=5.0)
        reader = session._reader
        try:
            with self.assertRaisesRegex(RuntimeError, "closed.*ping"):
                session.request("ping")
        finally:
            session.close()
            session.close()

        self.assertFalse(reader.is_alive())
        self.assertTrue(stdout.closed)

    def test_benchmark_mcp_request_reads_line_and_preserves_wire_bytes(
        self,
    ):
        benchmark = _load_benchmark()
        response = {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"message": "兼容"},
        }
        line = json.dumps(response, ensure_ascii=False) + "\n"
        stdout = _FakeBenchmarkStdout([line])
        process = _FakeBenchmarkProcess(stdout)
        with patch.object(
            benchmark.subprocess, "Popen", return_value=process
        ):
            session = benchmark.McpSession(timeout=5.0)
        reader = session._reader
        try:
            parsed, wire_bytes = session.request("ping")
            written = process.stdin.getvalue()
        finally:
            session.close()
            session.close()

        self.assertEqual(parsed, response)
        self.assertEqual(wire_bytes, len(line.encode("utf-8")))
        message = json.loads(written.splitlines()[0])
        self.assertEqual(message["jsonrpc"], "2.0")
        self.assertEqual(message["id"], 1)
        self.assertEqual(message["method"], "ping")
        self.assertFalse(reader.is_alive())
        self.assertTrue(process.stdin.closed)
        self.assertTrue(stdout.closed)

    def test_benchmark_confirm_does_not_reprepare_across_iterations(self):
        benchmark = REPO_ROOT / "tests" / "perf" / "benchmark.py"
        completed = subprocess.run(
            [
                sys.executable,
                str(benchmark),
                "--sizes-mib",
                "0.004",
                "--iterations",
                "2",
                "--warmups",
                "1",
                "--context-matches",
                "10",
                "--batch-operations",
                "4",
                "--json",
            ],
            cwd=self.root,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=60,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        confirm = next(
            item
            for item in payload["results"]
            if item["name"] == "core.transaction-confirm-revalidate"
        )
        self.assertEqual(confirm["iterations"], 2)
        self.assertFalse(confirm["replanned"])


class StatReadAndSessionCacheTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="safe-edit-mcp-read-"))
        implementation._SESSION_HASH_CACHE.clear()

    def tearDown(self):
        implementation._SESSION_HASH_CACHE.clear()
        import shutil

        shutil.rmtree(self.root, ignore_errors=True)

    def _cache_key(self, path, follow=False):
        return implementation._session_cache_key(str(path), follow)

    def test_stat_read_validation_and_compact_fields(self):
        target = self.root / "v.txt"
        target.write_bytes(b"alpha\nbeta\n")
        bad_items = [
            {"file": str(target), "startLine": 1, "endLine": 2},
            {"file": str(target), "read": True, "startLine": 1},
            {"file": str(target), "read": True, "startLine": 3, "endLine": 1},
            {"file": str(target), "read": True, "startLine": 1, "endLine": 2, "aroundPattern": "a"},
            {"file": str(target), "read": True, "contextLines": 2},
            {"file": str(target), "read": True, "startLine": True, "endLine": 2},
            {"file": str(target), "read": True, "startLine": 0, "endLine": 2},
            {"file": str(target), "read": "yes"},
            {"file": str(target), "read": True, "aroundPattern": "x\ny"},
            {"file": str(target), "read": True, "contextLines": True, "aroundPattern": "a"},
        ]
        for item in bad_items:
            response = _tool_call("safe_edit_stat", {"files": [item]})
            self.assertTrue(response["result"].get("isError"), msg=repr(item))
            self.assertEqual(
                response["result"]["structuredContent"]["failureReason"],
                "validation_error",
            )

        compact = _tool_call(
            "safe_edit_stat",
            {"files": [{"file": str(target), "read": True}], "detail": "compact"},
        )["result"]["structuredContent"]["files"][0]
        self.assertIn("content", compact)
        self.assertIn("readWindow", compact)
        self.assertIn("sha256", compact)
        self.assertIn("encoding", compact)
        self.assertIn("lineEnding", compact)
        self.assertEqual(compact["content"], "alpha\nbeta\n")

    def test_stat_partial_errors_survive_compact_and_compatibility_output(self):
        big5 = self.root / "big5.txt"
        unknown = self.root / "unknown.txt"
        missing = self.root / "missing.txt"
        big5.write_bytes("中文測試\r\n".encode("big5"))
        unknown.write_bytes(b"caf\xe9\r\n")
        response = _tool_call(
            "safe_edit_stat",
            {
                "files": [
                    {"file": str(big5), "read": True},
                    {"file": str(unknown), "read": True},
                    {"file": str(missing), "read": True},
                ],
                "detail": "compact",
            },
        )["result"]
        self.assertNotIn("isError", response)
        payload = response["structuredContent"]
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["partial"])
        self.assertEqual(payload["succeededFileCount"], 1)
        self.assertEqual(payload["failedFileCount"], 2)
        self.assertEqual(payload["files"][0]["encoding"], "big5")
        self.assertEqual(payload["files"][0]["content"], "中文測試\r\n")
        self.assertFalse(payload["files"][1]["ok"])
        self.assertEqual(
            payload["files"][1]["error"]["type"], "encoding_error"
        )
        self.assertIn("latin-1", payload["files"][1]["suggestedEncodings"])
        self.assertEqual(
            payload["files"][2]["error"]["reason"], "target_not_found"
        )
        compatibility = json.loads(response["content"][0]["text"])
        self.assertEqual(len(compatibility["files"]), 3)
        self.assertEqual(compatibility["files"][1]["error"]["type"], "encoding_error")
        self.assertEqual(compatibility["files"][2]["error"]["reason"], "target_not_found")

    def test_stat_custom_total_read_budget(self):
        text = ("x" * 99 + "\n") * 300
        first = self.root / "budget-first.txt"
        second = self.root / "budget-second.txt"
        first.write_bytes(text.encode("utf-8"))
        second.write_bytes(text.encode("utf-8"))
        response = _tool_call(
            "safe_edit_stat",
            {
                "files": [
                    {"file": str(first), "read": True, "startLine": 1, "endLine": 300},
                    {"file": str(second), "read": True, "startLine": 1, "endLine": 300},
                ],
                "totalMaxChars": 65_536,
                "detail": "compact",
            },
        )["result"]["structuredContent"]
        self.assertEqual(
            [item["content"] for item in response["files"]], [text, text]
        )

    def test_two_round_edit_with_session_cache_and_encodings(self):
        gbk = self.root / "gbk.txt"
        gbk_bytes = "你好\r\n目标行\r\n结尾\r\n".encode("gbk")
        gbk.write_bytes(gbk_bytes)
        bom = self.root / "bom.txt"
        bom.write_bytes(b"\xef\xbb\xbfhello\r\nworld\r\n")

        stat = _tool_call(
            "safe_edit_stat",
            {"files": [{"file": str(gbk), "read": True, "aroundPattern": "目标", "contextLines": 0}], "detail": "compact"},
        )["result"]["structuredContent"]["files"][0]
        self.assertEqual(stat["content"], "目标行\r\n")
        self.assertEqual(stat["lineEnding"], "crlf")
        self.assertEqual(
            stat["sha256"], hashlib.sha256(gbk_bytes).hexdigest()
        )

        tx = _tool_call(
            "safe_edit_transaction",
            {
                "files": [
                    {
                        "file": str(gbk),
                        "operations": [{"op": "edit", "old": "目标行", "new": "已改行", "expected_count": 1}],
                    }
                ],
                "detail": "compact",
            },
        )["result"]["structuredContent"]
        self.assertTrue(tx["written"])
        self.assertTrue(tx["sessionCacheUsed"])
        self.assertEqual(gbk.read_bytes(), "你好\r\n已改行\r\n结尾\r\n".encode("gbk"))

        # Second consecutive edit reuses refreshed cache hash without stat.
        tx2 = _tool_call(
            "safe_edit_transaction",
            {
                "files": [
                    {
                        "file": str(gbk),
                        "operations": [{"op": "edit", "old": "结尾", "new": "末尾", "expected_count": 1}],
                    }
                ],
                "detail": "compact",
            },
        )["result"]["structuredContent"]
        self.assertTrue(tx2["sessionCacheUsed"])
        self.assertEqual(gbk.read_bytes(), "你好\r\n已改行\r\n末尾\r\n".encode("gbk"))

        # UTF-8 BOM roundtrip with explicit sha256 then cache.
        bom_stat = _tool_call(
            "safe_edit_stat", {"files": [{"file": str(bom), "read": True}]}
        )["result"]["structuredContent"]["files"][0]
        self.assertTrue(bom_stat["hasBom"])
        tx3 = _tool_call(
            "safe_edit_transaction",
            {"files": [{"file": str(bom), "operations": [{"op": "edit", "old": "world", "new": "earth", "expected_count": 1}]}]},
        )["result"]["structuredContent"]
        self.assertTrue(tx3["written"])
        self.assertEqual(bom.read_bytes(), b"\xef\xbb\xbfhello\r\nearth\r\n")

    def test_hash_guard_required_and_uncached_explicit_priority(self):
        uncached = self.root / "uncached.txt"
        uncached.write_text("abc\n", encoding="utf-8")
        response = _tool_call(
            "safe_edit_transaction",
            {"files": [{"file": str(uncached), "operations": [{"op": "edit", "old": "abc", "new": "xyz", "expected_count": 1}]}]},
        )
        payload = response["result"]["structuredContent"]
        self.assertTrue(response["result"]["isError"])
        self.assertEqual(payload["failureReason"], "hash_guard_required")
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertTrue(payload["statRequired"])
        self.assertFalse(payload["written"])
        self.assertIn(str(uncached), payload["missingSha256Files"])
        self.assertEqual(uncached.read_text(encoding="utf-8"), "abc\n")

        # Stat then external modify: explicit stale hash wins over cache, cached fallback hash_mismatch keeps old cache.
        cached_target = self.root / "stale.txt"
        cached_target.write_text("old\n", encoding="utf-8")
        old_sha = _tool_call("safe_edit_stat", {"files": [str(cached_target)]})["result"]["structuredContent"]["files"][0]["sha256"]
        cached_target.write_text("external\n", encoding="utf-8")
        key = self._cache_key(cached_target)

        explicit = _tool_call(
            "safe_edit_transaction",
            {"files": [{"file": str(cached_target), "expectedSha256": "f" * 64, "operations": [{"op": "edit", "old": "external", "new": "bad", "expected_count": 1}]}]},
        )["result"]["structuredContent"]
        self.assertEqual(explicit["error"]["type"], "hash_mismatch")
        self.assertEqual(implementation._SESSION_HASH_CACHE[key]["sha256"], old_sha)

        implicit = _tool_call(
            "safe_edit_transaction",
            {"files": [{"file": str(cached_target), "operations": [{"op": "edit", "old": "external", "new": "bad", "expected_count": 1}]}]},
        )["result"]["structuredContent"]
        self.assertEqual(implicit["error"]["type"], "hash_mismatch")
        self.assertIn("actualSha256", implicit)
        self.assertEqual(implementation._SESSION_HASH_CACHE[key]["sha256"], old_sha)
        self.assertEqual(cached_target.read_text(encoding="utf-8"), "external\n")

        # Repeating implicit attempt still fails (cache not advanced to actualSha256).
        again = _tool_call(
            "safe_edit_transaction",
            {"files": [{"file": str(cached_target), "operations": [{"op": "edit", "old": "external", "new": "bad", "expected_count": 1}]}]},
        )["result"]["structuredContent"]
        self.assertEqual(again["error"]["type"], "hash_mismatch")

    def test_cache_decision_table_rows(self):
        target = self.root / "decision.txt"
        target.write_text("hello\n", encoding="utf-8")
        sha = _tool_call("safe_edit_stat", {"files": [str(target)]})["result"]["structuredContent"]["files"][0]["sha256"]
        key = self._cache_key(target)

        # Prepare-stage match failure keeps cache.
        miss = _tool_call(
            "safe_edit_transaction",
            {"files": [{"file": str(target), "operations": [{"op": "edit", "old": "missing-text", "new": "nope", "expected_count": 1}]}]},
        )["result"]["structuredContent"]
        self.assertFalse(miss.get("ok"))
        self.assertEqual(implementation._SESSION_HASH_CACHE[key]["sha256"], sha)

        # dryRun hash_mismatch keeps cache.
        dry_mm = _tool_call(
            "safe_edit_transaction",
            {"dryRun": True, "files": [{"file": str(target), "expectedSha256": "0" * 64, "operations": [{"op": "edit", "old": "hello", "new": "hi", "expected_count": 1}]}]},
        )["result"]["structuredContent"]
        self.assertEqual(dry_mm["error"]["type"], "hash_mismatch")
        self.assertEqual(implementation._SESSION_HASH_CACHE[key]["sha256"], sha)

        # Simulated commit error with uncertain write state evicts cache.
        marked = server.core.SafeEditError("partial write failure")
        implementation.core._set_transaction_error_state(
            marked, written=True, rolled_back=False, partial_write=True, rollback_conflict=False, rollback_errors=[]
        )
        with patch.object(implementation.core, "commit_prepared_transaction", side_effect=marked):
            resp = _tool_call(
                "safe_edit_transaction",
                {"files": [{"file": str(target), "expectedSha256": sha, "operations": [{"op": "edit", "old": "hello", "new": "hi", "expected_count": 1}]}]},
            )
        self.assertTrue(resp["result"].get("isError"))
        self.assertNotIn(key, implementation._SESSION_HASH_CACHE)

        # Unmarked SafeEditError inside commit (write_state None) also evicts.
        _tool_call("safe_edit_stat", {"files": [str(target)]})
        self.assertIn(key, implementation._SESSION_HASH_CACHE)
        with patch.object(implementation.core, "commit_prepared_transaction", side_effect=server.core.SafeEditError("lock failed")):
            _tool_call(
                "safe_edit_transaction",
                {"files": [{"file": str(target), "expectedSha256": sha, "operations": [{"op": "edit", "old": "hello", "new": "hi", "expected_count": 1}]}]},
            )
        self.assertNotIn(key, implementation._SESSION_HASH_CACHE)

        # hash_guard_required does not evict unrelated cache entries.
        other = self.root / "other.txt"
        other.write_text("other\n", encoding="utf-8")
        _tool_call("safe_edit_stat", {"files": [str(other)]})
        other_key = self._cache_key(other)
        _tool_call(
            "safe_edit_transaction",
            {"files": [{"file": str(self.root / 'never-seen.txt'), "operations": [{"op": "edit", "old": "a", "new": "b", "expected_count": 1}]}]},
        )
        self.assertIn(other_key, implementation._SESSION_HASH_CACHE)

    def test_dry_run_token_independent_of_session_cache_and_create_populates(self):
        target = self.root / "token.txt"
        target.write_text("one\n", encoding="utf-8")
        _tool_call("safe_edit_stat", {"files": [str(target)]})
        preview = _tool_call(
            "safe_edit_transaction",
            {"dryRun": True, "detail": "compact", "files": [{"file": str(target), "operations": [{"op": "edit", "old": "one", "new": "two", "expected_count": 1}]}]},
        )["result"]["structuredContent"]
        self.assertIn("transactionId", preview)
        implementation._SESSION_HASH_CACHE.clear()
        confirmed = _tool_call(
            "safe_edit_transaction", {"transactionId": preview["transactionId"]}
        )["result"]["structuredContent"]
        self.assertTrue(confirmed["confirmed"])
        self.assertEqual(target.read_text(encoding="utf-8"), "two\n")
        # Confirmation also refreshed cache, so subsequent edit can omit hash.
        followup = _tool_call(
            "safe_edit_transaction",
            {"files": [{"file": str(target), "operations": [{"op": "edit", "old": "two", "new": "three", "expected_count": 1}]}]},
        )["result"]["structuredContent"]
        self.assertTrue(followup.get("written"), msg=str(followup))

        created = self.root / "created.txt"
        _tool_call(
            "safe_edit_transaction",
            {"files": [{"file": str(created), "action": "create", "text": "x\n", "encoding": "utf-8", "lineEnding": "lf"}]},
        )
        edit_created = _tool_call(
            "safe_edit_transaction",
            {"files": [{"file": str(created), "operations": [{"op": "edit", "old": "x", "new": "y", "expected_count": 1}]}]},
        )["result"]["structuredContent"]
        self.assertTrue(edit_created.get("written"), msg=str(edit_created))
        self.assertEqual(created.read_text(encoding="utf-8"), "y\n")

    def test_materializer_defensive_skips_preserve_validation_errors(self):
        target = self.root / "m.txt"
        target.write_text("abc\n", encoding="utf-8")
        _tool_call("safe_edit_stat", {"files": [str(target)]})
        op = [{"op": "edit", "old": "abc", "new": "def", "expected_count": 1}]
        payloads = [
            {"files": ["x"]},
            {"files": [{"operations": op}]},
            {"files": [{"file": None, "operations": op}]},
            {"files": None},
            {"files": [123]},
            {"files": [{"file": str(target), "action": "bogus", "operations": op}]},
            {"files": [{"file": str(target), "action": 123, "operations": op}]},
            {"file": None, "operations": op},
            {"files": [{"file": str(target), "operations": op, "followSymlink": "yes"}]},
        ]
        for body in payloads:
            resp = _tool_call("safe_edit_transaction", body)
            self.assertTrue(resp["result"].get("isError"), msg=repr(body))
            content = resp["result"]["structuredContent"]
            self.assertEqual(content["failureReason"], "validation_error", msg=repr(body))
            self.assertNotIn("incidentId", content)

    def test_serialization_failure_evicts_cache_and_blocks_double_append(self):
        target = self.root / "append.txt"
        target.write_bytes(b"a")
        _tool_call("safe_edit_stat", {"files": [str(target)]})
        key = self._cache_key(target)

        real_tool_result = implementation._tool_result
        failed_once = []

        def flaky_tool_result(*args, **kwargs):
            if not failed_once:
                failed_once.append(True)
                raise RuntimeError("simulated serialization failure")
            return real_tool_result(*args, **kwargs)

        append_body = {
            "files": [{"file": str(target), "operations": [{"op": "append", "text": "x"}]}]
        }
        with patch.object(implementation, "_tool_result", side_effect=flaky_tool_result):
            resp = server.handle_message(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "safe_edit_transaction", "arguments": append_body}}
            )
        self.assertTrue(resp["result"].get("isError"))
        self.assertEqual(resp["result"]["structuredContent"]["failureStage"], "result_serialization")
        self.assertNotIn(key, implementation._SESSION_HASH_CACHE)

        retry = _tool_call("safe_edit_transaction", append_body)
        self.assertTrue(retry["result"].get("isError"))
        self.assertEqual(retry["result"]["structuredContent"]["failureReason"], "hash_guard_required")
        self.assertEqual(target.read_bytes(), b"a\nx")

        # stat result_serialization failure also evicts cached entry.
        _tool_call("safe_edit_stat", {"files": [str(target)]})
        self.assertIn(key, implementation._SESSION_HASH_CACHE)
        failed_once.clear()
        with patch.object(implementation, "_tool_result", side_effect=flaky_tool_result):
            sresp = server.handle_message(
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "safe_edit_stat", "arguments": {"files": [str(target)]}}}
            )
        self.assertEqual(sresp["result"]["structuredContent"]["failureStage"], "result_serialization")
        self.assertNotIn(key, implementation._SESSION_HASH_CACHE)

    def test_token_confirm_error_serialization_evicts_via_attached_keys(self):
        target = self.root / "tokerr.txt"
        target.write_text("abc\n", encoding="utf-8")
        _tool_call("safe_edit_stat", {"files": [str(target)]})
        sha = _tool_call("safe_edit_stat", {"files": [str(target)]})["result"]["structuredContent"]["files"][0]["sha256"]
        key = self._cache_key(target)
        preview = _tool_call(
            "safe_edit_transaction",
            {"dryRun": True, "files": [{"file": str(target), "expectedSha256": sha, "operations": [{"op": "edit", "old": "abc", "new": "def", "expected_count": 1}]}]},
        )["result"]["structuredContent"]
        txid = preview["transactionId"]
        self.assertIn(key, implementation._SESSION_HASH_CACHE)

        with patch.object(implementation.core, "commit_prepared_transaction", side_effect=server.core.SafeEditError("commit boom")):
            with patch.object(implementation, "_tool_failure", side_effect=RuntimeError("format boom")):
                resp = server.handle_message(
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "safe_edit_transaction", "arguments": {"transactionId": txid}}}
                )
        self.assertTrue(resp["result"].get("isError"))
        self.assertEqual(resp["result"]["structuredContent"]["failureStage"], "error_serialization")
        self.assertNotIn(key, implementation._SESSION_HASH_CACHE)

        # Unknown key fallback clears whole cache.
        implementation._SESSION_HASH_CACHE["unrelated"] = {"sha256": "0" * 64}
        keys = implementation._resolve_serialization_eviction_keys(
            "safe_edit_transaction", {"transactionId": "tx_unknown"}, RuntimeError("plain")
        )
        self.assertIsNone(keys)
        implementation._apply_serialization_cache_cleanup(keys)
        self.assertEqual(len(implementation._SESSION_HASH_CACHE), 0)

    def test_cache_lru_bound(self):
        implementation._SESSION_HASH_CACHE.clear()
        for index in range(implementation.MAX_SESSION_HASH_CACHE_ENTRIES + 50):
            implementation._put_session_cache_entry(f"key-{index}", "a" * 64, {})
        self.assertEqual(len(implementation._SESSION_HASH_CACHE), implementation.MAX_SESSION_HASH_CACHE_ENTRIES)
        self.assertNotIn("key-0", implementation._SESSION_HASH_CACHE)
        self.assertIn(f"key-{implementation.MAX_SESSION_HASH_CACHE_ENTRIES + 49}", implementation._SESSION_HASH_CACHE)

    def test_large_cjk_compat_text_keeps_hashes_and_budgeted_content(self):
        files = []
        for index in range(2):
            p = self.root / f"cjk{index}.txt"
            p.write_bytes((("汉" * 150 + "\n") * 200).encode("utf-8"))
            files.append({"file": str(p), "read": True, "startLine": 1, "endLine": 200})
        response = server.handle_message(
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "safe_edit_stat", "arguments": {"files": files}}}
        )["result"]
        structured = response["structuredContent"]
        self.assertTrue(structured["ok"])
        self.assertEqual(len(structured["files"]), 2)
        self.assertTrue(all(len(f["content"]) > 20000 for f in structured["files"]))
        compat = json.loads(response["content"][0]["text"])
        self.assertEqual(compat["filesTotal"], 2)
        self.assertEqual(compat["filesReturned"], 2)
        for entry in compat["files"]:
            self.assertEqual(len(entry["sha256"]), 64)
            self.assertIn("readWindow", entry)
        self.assertTrue(any("content" in e for e in compat["files"]))
        self.assertTrue(any(e.get("contentOmittedByBudget") for e in compat["files"]))


    def test_validation_errors_precede_session_hash_lookup(self):
        missing = self.root / "uncached-invalid.txt"
        missing.write_text("abc\n", encoding="utf-8")
        operation = [
            {"op": "edit", "old": "abc", "new": "x", "expected_count": 1}
        ]
        payloads = [
            {
                "files": [
                    {
                        "file": str(missing),
                        "lineEnding": "bogus",
                        "operations": operation,
                    }
                ]
            },
            {
                "bogus": 1,
                "files": [{"file": str(missing), "operations": operation}],
            },
            {
                "cancelTransactionId": "tx_unknown",
                "files": [{"file": str(missing), "operations": operation}],
            },
        ]
        for body in payloads:
            response = _tool_call("safe_edit_transaction", body)
            self.assertTrue(response["result"].get("isError"), msg=repr(body))
            content = response["result"]["structuredContent"]
            self.assertEqual(
                content["failureReason"], "validation_error", msg=repr(body)
            )
            self.assertNotEqual(content.get("statRequired"), True)

    def test_session_cache_key_uses_cheap_canonical_paths(self):
        target = self.root / "keyed.txt"
        target.write_text("value\n", encoding="utf-8")
        dotted = os.path.join(str(target.parent), ".", target.name)
        self.assertEqual(
            implementation._session_cache_key(dotted),
            os.path.normcase(os.path.abspath(str(target))),
        )
        missing = self.root / "missing" / "never.txt"
        self.assertEqual(
            implementation._session_cache_key(str(missing)),
            os.path.normcase(os.path.abspath(str(missing))),
        )
        try:
            os.symlink(target, self.root / "keyed-link.txt")
        except (OSError, NotImplementedError):
            return
        link = self.root / "keyed-link.txt"
        self.assertEqual(
            implementation._session_cache_key(str(link), True),
            implementation._session_cache_key(str(target), True),
        )
        _tool_call(
            "safe_edit_stat",
            {"files": [{"file": str(link), "followSymlink": True}]},
        )
        edited = _tool_call(
            "safe_edit_transaction",
            {
                "files": [
                    {
                        "file": str(link),
                        "followSymlink": True,
                        "operations": [
                            {
                                "op": "edit",
                                "old": "value",
                                "new": "changed",
                                "expected_count": 1,
                            }
                        ],
                    }
                ]
            },
        )["result"]["structuredContent"]
        self.assertTrue(edited.get("sessionCacheUsed"), msg=str(edited))
        self.assertTrue(edited.get("written"), msg=str(edited))

    def test_parent_symlink_edits_refresh_request_and_real_cache_keys(self):
        real_dir = self.root / "real"
        real_dir.mkdir()
        alias_dir = self.root / "alias"
        try:
            os.symlink(
                str(real_dir), str(alias_dir), target_is_directory=True
            )
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"directory symlinks are unavailable: {exc}")

        def exercise(
            name,
            original,
            first_old,
            first_new,
            first_expected,
            second_old,
            second_new,
            final_expected,
            confirm,
        ):
            real_file = real_dir / name
            alias_file = alias_dir / name
            real_file.write_bytes(original.encode("utf-8"))
            _tool_call("safe_edit_stat", {"files": [str(alias_file)]})
            alias_key = self._cache_key(alias_file)
            real_key = self._cache_key(real_file, True)
            self.assertNotEqual(alias_key, real_key)
            first_payload = {
                "files": [
                    {
                        "file": str(alias_file),
                        "operations": [
                            {
                                "op": "edit",
                                "old": first_old,
                                "new": first_new,
                                "expected_count": 1,
                            }
                        ],
                    }
                ]
            }
            if confirm:
                first_payload["dryRun"] = True
                preview = _tool_call(
                    "safe_edit_transaction", first_payload
                )["result"]["structuredContent"]
                self.assertTrue(preview.get("dryRun"), msg=str(preview))
                self.assertTrue(
                    preview.get("sessionCacheUsed"), msg=str(preview)
                )
                self.assertEqual(
                    real_file.read_bytes(), original.encode("utf-8")
                )
                first = _tool_call(
                    "safe_edit_transaction",
                    {"transactionId": preview["transactionId"]},
                )["result"]["structuredContent"]
                self.assertTrue(first.get("confirmed"), msg=str(first))
            else:
                first = _tool_call(
                    "safe_edit_transaction", first_payload
                )["result"]["structuredContent"]
                self.assertTrue(
                    first.get("sessionCacheUsed"), msg=str(first)
                )
            self.assertTrue(first.get("written"), msg=str(first))
            self.assertEqual(
                real_file.read_bytes(), first_expected.encode("utf-8")
            )
            first_sha = hashlib.sha256(
                first_expected.encode("utf-8")
            ).hexdigest()
            self.assertEqual(
                implementation._SESSION_HASH_CACHE[alias_key]["sha256"],
                first_sha,
            )
            self.assertEqual(
                implementation._SESSION_HASH_CACHE[real_key]["sha256"],
                first_sha,
            )

            second = _tool_call(
                "safe_edit_transaction",
                {
                    "files": [
                        {
                            "file": str(alias_file),
                            "operations": [
                                {
                                    "op": "edit",
                                    "old": second_old,
                                    "new": second_new,
                                    "expected_count": 1,
                                }
                            ],
                        }
                    ]
                },
            )["result"]["structuredContent"]
            self.assertTrue(second.get("sessionCacheUsed"), msg=str(second))
            self.assertTrue(second.get("written"), msg=str(second))
            self.assertEqual(
                real_file.read_bytes(), final_expected.encode("utf-8")
            )
            final_sha = hashlib.sha256(
                final_expected.encode("utf-8")
            ).hexdigest()
            self.assertEqual(
                implementation._SESSION_HASH_CACHE[alias_key]["sha256"],
                final_sha,
            )
            self.assertEqual(
                implementation._SESSION_HASH_CACHE[real_key]["sha256"],
                final_sha,
            )

        exercise(
            "direct.txt",
            "alpha\nbeta\ngamma\n",
            "alpha",
            "ALPHA",
            "ALPHA\nbeta\ngamma\n",
            "beta",
            "BETA",
            "ALPHA\nBETA\ngamma\n",
            False,
        )
        exercise(
            "confirmed.txt",
            "one\ntwo\nthree\n",
            "one",
            "ONE",
            "ONE\ntwo\nthree\n",
            "two",
            "TWO",
            "ONE\nTWO\nthree\n",
            True,
        )


if __name__ == "__main__":
    unittest.main()
