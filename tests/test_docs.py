import json
import re
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = REPO_ROOT / "skills" / "safe-edit"
SKILL = SKILL_DIR / "SKILL.md"
ROUTER = REPO_ROOT / "skills" / "safe-edit-router" / "SKILL.md"
README = REPO_ROOT / "README.md"
REFERENCES = tuple(
    SKILL_DIR / "references" / name
    for name in (
        "cli.md",
        "protocol.md",
        "recovery.md",
        "windows.md",
        "git-conflicts.md",
    )
)


class DocumentationTests(unittest.TestCase):
    def test_cli_skill_has_a_small_context_budget(self):
        text = SKILL.read_text(encoding="utf-8")
        metadata, body = text.split("---", 2)[1:]
        self.assertLessEqual(len(body.splitlines()), 100)
        self.assertLessEqual(len(text.encode("utf-8")), 6_000)
        self.assertLessEqual(len(metadata.encode("utf-8")), 400)

    def test_reference_files_exist_and_are_linked(self):
        text = SKILL.read_text(encoding="utf-8")
        links = set(re.findall(r"`(references/[^`]+\.md)`", text))
        self.assertEqual(
            links,
            {
                "references/cli.md",
                "references/protocol.md",
                "references/recovery.md",
                "references/windows.md",
                "references/git-conflicts.md",
            },
        )
        for link in links:
            self.assertTrue((SKILL_DIR / link).is_file(), link)

    def test_cli_channel_excludes_mcp_workflow(self):
        for path in (SKILL, *REFERENCES):
            text = path.read_text(encoding="utf-8")
            for term in (
                "safe_edit_stat",
                "safe_edit_transaction",
                "transactionId",
                "cancelTransactionId",
                "dryRun",
                "serverInstanceId",
                "session hash cache",
                "tools/call",
                "JSON-RPC",
                'detail: "compact"',
            ):
                with self.subTest(path=path.name, term=term):
                    self.assertNotIn(term, text)

    def test_cli_skill_keeps_hard_rules(self):
        text = SKILL.read_text(encoding="utf-8")
        self.assertIn("Do NOT infer, generate, or invent", text)
        self.assertIn("STOP", text)
        self.assertIn("hash_mismatch", text)
        self.assertIn("Read `references/cli.md` before any CLI invocation", text)
        protocol = (SKILL_DIR / "references" / "protocol.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("prepared plan", protocol)
        self.assertIn("160 MiB", protocol)

    def test_cli_preview_and_structural_rules_are_unambiguous(self):
        cli = (SKILL_DIR / "references" / "cli.md").read_text(encoding="utf-8")
        self.assertIn("## Allowed Commands", cli)
        self.assertIn("SAFE_EDIT_SCRIPT", cli)
        self.assertIn("sibling file `safe_edit.py`", cli)
        self.assertIn("Options documented by `--help`", cli)
        self.assertIn('python "SAFE_EDIT_SCRIPT" --help', cli)
        for fragment in (
            "full request without `--dry-run`",
            "prefer exact `edit` when the full body is known",
            "`new_content\\n}`",
            "`}\\nnew_content`",
        ):
            self.assertIn(fragment, cli)

    def test_readme_documents_mcp_workflow(self):
        text = README.read_text(encoding="utf-8")
        for fragment in (
            "doctor",
            "kimi-code",
            "~/.kimi-code/mcp.json",
            "32,000",
            "diffBudget",
            "同一请求不重复 preview",
            '{"transactionId":"..."}',
            '"action": "remove"',
            "--workspace-root",
            "无需加载 Skill",
        ):
            self.assertIn(fragment, text)

    def test_mcp_limits_and_response_contract_are_explicit(self):
        text = README.read_text(encoding="utf-8")
        for value in (
            "64 MiB",
            "160 MiB",
            "256 KiB",
            "cancelTransactionId",
            'detail: "compact"',
            'detail: "full"',
        ):
            self.assertIn(value, text)

    def test_router_is_optional_small_and_not_in_codex_plugin(self):
        text = ROUTER.read_text(encoding="utf-8")
        self.assertLessEqual(len(text.encode("utf-8")), 2_000)
        self.assertIn("safe_edit_stat", text)
        self.assertIn("safe_edit_transaction", text)
        self.assertIn("`safe-edit` skill", text)
        plugin = json.loads(
            (REPO_ROOT / ".codex-plugin" / "plugin.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertNotIn("skills", plugin)

    def test_encoding_and_installer_contracts_are_explicit(self):
        text = README.read_text(encoding="utf-8")
        for fragment in (
            "inputEncoding",
            "old_string",
            "KIMI_CODE_HOME",
            "`PATH`",
            "`--dry-run` 也不例外",
            "不会回显其他 server 的密钥",
            "指定输入解码",
        ):
            self.assertIn(fragment, text)

    def test_readme_cli_examples_resolve_from_repository_root(self):
        text = README.read_text(encoding="utf-8")
        self.assertNotRegex(text, r"(?:python3?|py -3) safe_edit\.py")
        self.assertIn("python skills/safe-edit/safe_edit.py", text)
        self.assertIn("创建成功后直接复用结果中的 `sha256`", text)

    def test_windows_and_git_guides_remain_actionable(self):
        windows = (SKILL_DIR / "references" / "windows.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("if none exists, use Base64", windows)
        conflicts = (SKILL_DIR / "references" / "git-conflicts.md").read_text(
            encoding="utf-8"
        )
        for fragment in (
            "stage 2",
            "complete function",
            "callers",
            "no markers",
            "rollbackConflict",
            "without `--dry-run`",
        ):
            self.assertIn(fragment, conflicts)

    def test_manual_compact_hunk_no_longer_forces_truncation(self):
        text = (SKILL_DIR / "safe_edit.py").read_text(encoding="utf-8")
        self.assertNotIn("        True\n        or prefix_truncated", text)


if __name__ == "__main__":
    unittest.main()
