import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = REPO_ROOT / "skills" / "safe-edit"
sys.path.insert(0, str(SKILL_DIR))

from safe_edit_mcp import __version__, doctor  # noqa: E402

SAFE_EDIT_COMMAND = [sys.executable, str(SKILL_DIR / "safe_edit.py")]


def run_doctor(arguments):
    stream = io.StringIO()
    with redirect_stdout(stream):
        code = doctor.main(arguments)
    return code, json.loads(stream.getvalue())


def run_doctor_for_root(root, *extra):
    return run_doctor(
        [
            "--json",
            "--no-handshake",
            "--home",
            str(root),
            "--project-dir",
            str(root),
            *extra,
        ]
    )


class DoctorTests(unittest.TestCase):
    def test_core_only_reports_current_hash(self):
        code, report = run_doctor(["--core-sha256", "--json"])
        self.assertEqual(code, 0)
        expected = doctor._sha256(SKILL_DIR / "safe_edit.py")
        self.assertEqual(report["core"]["sha256"], expected)
        self.assertEqual(report["version"], __version__)

    def test_clean_environment_without_handshake(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            code, report = run_doctor(
                [
                    "--json",
                    "--no-handshake",
                    "--home",
                    str(root),
                    "--project-dir",
                    str(root),
                ]
            )
        self.assertEqual(code, 0)
        self.assertTrue(report["ok"])
        self.assertEqual(report["drift"], [])

    def test_expected_core_mismatch_is_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            code, report = run_doctor(
                [
                    "--json",
                    "--no-handshake",
                    "--home",
                    str(root),
                    "--project-dir",
                    str(root),
                    "--expect-core-sha256",
                    "0" * 64,
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn(
            "core_sha256_mismatch",
            [item["code"] for item in report["drift"]],
        )

    def test_stale_skill_copy_is_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            skill = root / ".agents" / "skills" / "safe-edit"
            (skill / "safe_edit_mcp").mkdir(parents=True)
            (skill / "safe_edit.py").write_text("stale\n", encoding="utf-8")
            (skill / "safe_edit_mcp" / "__init__.py").write_text(
                '__version__ = "1.0.0"\n', encoding="utf-8"
            )
            code, report = run_doctor(
                [
                    "--json",
                    "--no-handshake",
                    "--home",
                    str(root),
                    "--project-dir",
                    str(root),
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn(
            "skill_core_mismatch",
            [item["code"] for item in report["drift"]],
        )

    def test_stale_skill_version_or_docs_is_drift(self):
        cases = (
            ("version", "skill_version_mismatch"),
            ("docs", "skill_docs_mismatch"),
        )
        for kind, expected_drift in cases:
            with self.subTest(kind=kind):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    skill = root / ".agents" / "skills" / "safe-edit"
                    shutil.copytree(
                        SKILL_DIR,
                        skill,
                        ignore=shutil.ignore_patterns(
                            "__pycache__", "*.egg-info"
                        ),
                    )
                    if kind == "version":
                        (skill / "safe_edit_mcp" / "__init__.py").write_text(
                            '__version__ = "0.0.0"\n', encoding="utf-8"
                        )
                    else:
                        with (skill / "SKILL.md").open(
                            "a", encoding="utf-8"
                        ) as stream:
                            stream.write("stale documentation\n")
                    code, report = run_doctor(
                        [
                            "--json",
                            "--no-handshake",
                            "--home",
                            str(root),
                            "--project-dir",
                            str(root),
                        ]
                    )

                self.assertEqual(code, 1)
                self.assertIn(
                    expected_drift,
                    [item["code"] for item in report["drift"]],
                )
                copied = next(
                    item
                    for item in report["skillCopies"]
                    if Path(item["path"]).resolve() == skill.resolve()
                )
                self.assertFalse(copied["matchesCurrent"])

    def test_kimi_user_config_path_is_scanned(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / ".kimi-code" / "mcp.json"
            path.parent.mkdir(parents=True)
            path.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "safe-edit": {
                                "command": sys.executable,
                                "args": ["--version"],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            code, report = run_doctor(
                [
                    "--json",
                    "--no-handshake",
                    "--home",
                    str(root),
                    "--project-dir",
                    str(root),
                    "--client",
                    "kimi-code",
                    "--scope",
                    "user",
                ]
            )
        self.assertEqual(code, 0)
        configs = [item for item in report["configs"] if item["exists"]]
        self.assertEqual(len(configs), 1)
        self.assertEqual(configs[0]["section"], "mcpServers")
        self.assertEqual(configs[0]["clients"], ["kimi-code"])
        self.assertTrue(configs[0]["entryPresent"])

    def test_missing_configured_script_or_module_is_drift(self):
        cases = (
            (["missing_launcher.py"], "config_launcher_missing"),
            (
                ["-m", "definitely_missing.safe_edit_module"],
                "config_module_missing",
            ),
        )
        for args, expected_drift in cases:
            with self.subTest(expected_drift=expected_drift):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    path = root / ".kimi-code" / "mcp.json"
                    path.parent.mkdir(parents=True)
                    path.write_text(
                        json.dumps(
                            {
                                "mcpServers": {
                                    "safe-edit": {
                                        "command": sys.executable,
                                        "args": args,
                                    }
                                }
                            }
                        ),
                        encoding="utf-8",
                    )
                    code, report = run_doctor(
                        [
                            "--json",
                            "--no-handshake",
                            "--home",
                            str(root),
                            "--project-dir",
                            str(root),
                            "--client",
                            "kimi-code",
                            "--scope",
                            "user",
                        ]
                    )

                self.assertEqual(code, 1)
                self.assertIn(
                    expected_drift,
                    [item["code"] for item in report["drift"]],
                )
                config = next(
                    item for item in report["configs"] if item["exists"]
                )
                self.assertEqual(config["status"], "invalid")
                self.assertFalse(config["launcherExists"])

    def test_invalid_json_config_is_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / ".kimi-code" / "mcp.json"
            path.parent.mkdir(parents=True)
            path.write_text("{not json", encoding="utf-8")
            code, report = run_doctor(
                [
                    "--json",
                    "--no-handshake",
                    "--home",
                    str(root),
                    "--project-dir",
                    str(root),
                    "--client",
                    "kimi-code",
                    "--scope",
                    "user",
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn(
            "config_invalid", [item["code"] for item in report["drift"]]
        )

    def test_opencode_native_and_legacy_entries_are_recognized(self):
        cases = (
            (
                "native",
                {
                    "mcp": {
                        "servers": {
                            "safe-edit": {
                                "type": "local",
                                "command": SAFE_EDIT_COMMAND,
                            }
                        }
                    }
                },
            ),
            (
                "legacy",
                {
                    "mcp": {
                        "safe-edit": {
                            "type": "local",
                            "command": SAFE_EDIT_COMMAND,
                            "enabled": True,
                        }
                    }
                },
            ),
        )
        for source, config in cases:
            with self.subTest(source=source):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    path = root / ".config" / "opencode" / "opencode.json"
                    path.parent.mkdir(parents=True)
                    path.write_text(json.dumps(config), encoding="utf-8")
                    code, report = run_doctor_for_root(
                        root,
                        "--client",
                        "opencode",
                        "--scope",
                        "user",
                    )

                self.assertEqual(code, 0)
                entry = next(
                    item
                    for item in report["configs"]
                    if Path(item["path"]).resolve() == path.resolve()
                )
                self.assertTrue(entry["entryPresent"])
                self.assertEqual(entry["entrySource"], source)
                self.assertEqual(entry["status"], "ok")

    def test_opencode_disabled_entries_are_warnings_not_ok(self):
        cases = (
            (
                "native",
                {
                    "mcp": {
                        "servers": {
                            "safe-edit": {
                                "type": "local",
                                "command": SAFE_EDIT_COMMAND,
                                "disabled": True,
                            }
                        }
                    }
                },
            ),
            (
                "legacy",
                {
                    "mcp": {
                        "safe-edit": {
                            "type": "local",
                            "command": SAFE_EDIT_COMMAND,
                            "enabled": False,
                        }
                    }
                },
            ),
        )
        for source, config in cases:
            with self.subTest(source=source):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    path = root / ".config" / "opencode" / "opencode.json"
                    path.parent.mkdir(parents=True)
                    path.write_text(json.dumps(config), encoding="utf-8")
                    code, report = run_doctor_for_root(
                        root,
                        "--client",
                        "opencode",
                        "--scope",
                        "user",
                    )

                self.assertEqual(code, 0)
                entry = next(
                    item
                    for item in report["configs"]
                    if Path(item["path"]).resolve() == path.resolve()
                )
                self.assertEqual(entry["status"], "disabled")
                self.assertFalse(entry["entryEnabled"])
                self.assertNotEqual(entry["status"], "ok")
                self.assertIn(
                    "config_server_disabled",
                    [item["code"] for item in report["warnings"]],
                )

    def test_opencode_native_entry_wins_over_legacy_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / ".config" / "opencode" / "opencode.json"
            path.parent.mkdir(parents=True)
            path.write_text(
                json.dumps(
                    {
                        "mcp": {
                            "servers": {
                                "safe-edit": {
                                    "type": "local",
                                    "command": SAFE_EDIT_COMMAND,
                                }
                            },
                            "safe-edit": {
                                "type": "local",
                                "command": ["definitely-missing-command"],
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            code, report = run_doctor_for_root(
                root, "--client", "opencode", "--scope", "user"
            )

        self.assertEqual(code, 0)
        entry = next(
            item for item in report["configs"] if Path(item["path"]).resolve() == path.resolve()
        )
        self.assertEqual(entry["entrySource"], "native")
        self.assertEqual(entry["status"], "ok")
        self.assertIn(
            "config_entry_duplicate",
            [item["code"] for item in report["warnings"]],
        )

    def test_vscode_copilot_user_config_is_checked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            copilot_home = root / "copilot-home"
            path = copilot_home / "mcp-config.json"
            path.parent.mkdir(parents=True)
            path.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "safe-edit": {
                                "type": "stdio",
                                "command": sys.executable,
                                "args": [str(SKILL_DIR / "safe_edit.py")],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            with patch.dict(
                os.environ, {"COPILOT_HOME": str(copilot_home)}
            ):
                code, report = run_doctor_for_root(
                    root,
                    "--client",
                    "vscode",
                    "--scope",
                    "user",
                )

        self.assertEqual(code, 0)
        entry = next(
            item for item in report["configs"] if Path(item["path"]).resolve() == path.resolve()
        )
        self.assertEqual(entry["section"], "mcpServers")
        self.assertEqual(entry["clients"], ["vscode"])
        self.assertTrue(entry["entryPresent"])
        self.assertEqual(entry["status"], "ok")

    def test_vscode_copilot_user_config_falls_back_to_home(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / ".copilot" / "mcp-config.json"
            path.parent.mkdir(parents=True)
            path.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "safe-edit": {
                                "type": "stdio",
                                "command": sys.executable,
                                "args": [str(SKILL_DIR / "safe_edit.py")],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"COPILOT_HOME": ""}):
                code, report = run_doctor_for_root(
                    root,
                    "--client",
                    "vscode",
                    "--scope",
                    "user",
                )

        self.assertEqual(code, 0)
        entry = next(
            item for item in report["configs"] if Path(item["path"]).resolve() == path.resolve()
        )
        self.assertEqual(entry["clients"], ["vscode"])
        self.assertTrue(entry["entryPresent"])
        self.assertEqual(entry["status"], "ok")

    def test_vscode_workspace_root_config_aggregates_with_shared_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / ".mcp.json"
            path.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "safe-edit": {
                                "type": "stdio",
                                "command": sys.executable,
                                "args": [str(SKILL_DIR / "safe_edit.py")],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            code, report = run_doctor_for_root(
                root,
                "--client",
                "claude-code",
                "--client",
                "vscode",
                "--scope",
                "project",
            )

        self.assertEqual(code, 0)
        entries = [
            item for item in report["configs"] if Path(item["path"]).resolve() == path.resolve()
        ]
        self.assertEqual(len(entries), 1)
        self.assertEqual(
            sorted(entries[0]["clients"]), ["claude-code", "vscode"]
        )
        self.assertTrue(entries[0]["shared"])
        self.assertEqual(entries[0]["status"], "ok")

    def test_missing_canonical_skill_md_is_unverifiable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical = root / "canonical"
            canonical.mkdir()
            canonical_core = canonical / "safe_edit.py"
            canonical_core.write_bytes(
                (SKILL_DIR / "safe_edit.py").read_bytes()
            )
            skill = root / ".agents" / "skills" / "safe-edit"
            shutil.copytree(
                SKILL_DIR,
                skill,
                ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"),
            )
            drift = []
            warnings = []
            with patch.object(doctor, "CORE_PATH", canonical_core):
                copies = doctor._collect_skill_copies(
                    root,
                    root,
                    [skill],
                    doctor._normalized_sha256(canonical_core),
                    drift,
                    warnings,
                )

        copied = next(
            item for item in copies if Path(item["path"]).resolve() == skill.resolve()
        )
        self.assertTrue(copied["coreMatches"])
        self.assertTrue(copied["versionMatches"])
        self.assertFalse(copied["docsVerifiable"])
        self.assertIsNone(copied["docsMatch"])
        self.assertFalse(copied["matchesCurrent"])
        self.assertEqual(drift, [])
        self.assertIn(
            "skill_docs_unverifiable",
            [item["code"] for item in warnings],
        )

    def test_crlf_only_skill_copy_is_not_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            skill = root / ".agents" / "skills" / "safe-edit"
            shutil.copytree(
                SKILL_DIR,
                skill,
                ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"),
            )
            for name in ("safe_edit.py", "SKILL.md"):
                path = skill / name
                data = path.read_bytes()
                data = data.replace(b"\r\n", b"\n")
                path.write_bytes(data.replace(b"\n", b"\r\n"))
            code, report = run_doctor_for_root(root)

        self.assertEqual(code, 0)
        self.assertEqual(report["drift"], [])
        copied = next(
            item
            for item in report["skillCopies"]
            if Path(item["path"]).resolve() == skill.resolve()
        )
        self.assertTrue(copied["coreMatches"])
        self.assertTrue(copied["docsVerifiable"])
        self.assertTrue(copied["docsMatch"])
        self.assertTrue(copied["matchesCurrent"])

    def test_non_eol_skill_changes_are_drift(self):
        cases = (
            ("core", "skill_core_mismatch"),
            ("docs", "skill_docs_mismatch"),
        )
        for kind, expected in cases:
            with self.subTest(kind=kind):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    skill = root / ".agents" / "skills" / "safe-edit"
                    shutil.copytree(
                        SKILL_DIR,
                        skill,
                        ignore=shutil.ignore_patterns(
                            "__pycache__", "*.egg-info"
                        ),
                    )
                    target = skill / (
                        "safe_edit.py" if kind == "core" else "SKILL.md"
                    )
                    target.write_bytes(
                        target.read_bytes() + b"\nreal content change\n"
                    )
                    code, report = run_doctor_for_root(root)

                self.assertEqual(code, 1)
                self.assertIn(
                    expected,
                    [item["code"] for item in report["drift"]],
                )
                copied = next(
                    item
                    for item in report["skillCopies"]
                    if Path(item["path"]).resolve() == skill.resolve()
                )
                self.assertFalse(copied["matchesCurrent"])
                if kind == "core":
                    self.assertFalse(copied["coreMatches"])
                else:
                    self.assertTrue(copied["docsVerifiable"])
                    self.assertFalse(copied["docsMatch"])

    def test_live_handshake(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            code, report = run_doctor(
                [
                    "--json",
                    "--home",
                    str(root),
                    "--project-dir",
                    str(root),
                    "--timeout",
                    "15",
                ]
            )
        self.assertEqual(code, 0)
        self.assertTrue(report["handshake"]["ok"])
        self.assertEqual(report["handshake"]["serverName"], "safe-edit")
        self.assertEqual(
            sorted(report["handshake"]["tools"]),
            sorted(doctor.EXPECTED_TOOLS),
        )

    def test_server_module_dispatches_doctor(self):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SKILL_DIR)
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "safe_edit_mcp.server",
                "doctor",
                "--core-sha256",
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["version"], __version__)


if __name__ == "__main__":
    unittest.main()
