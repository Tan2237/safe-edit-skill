import re
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = REPO_ROOT / "skills" / "safe-edit"
SKILL = SKILL_DIR / "SKILL.md"
README = REPO_ROOT / "README.md"


class DocumentationTests(unittest.TestCase):
    def test_skill_body_has_a_context_budget(self):
        text = SKILL.read_text(encoding="utf-8")
        metadata, body = text.split("---", 2)[1:]
        self.assertLessEqual(len(body.splitlines()), 180)
        self.assertLessEqual(len(text.encode("utf-8")), 9_000)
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

    def test_skill_keeps_hard_rules(self):
        text = SKILL.read_text(encoding="utf-8")
        self.assertIn("Do NOT infer, generate, or invent", text)
        self.assertIn("STOP", text)
        self.assertIn("transactionIdConsumed", text)
        self.assertIn("Read `references/cli.md` before any CLI invocation", text)

        cli = (SKILL_DIR / "references" / "cli.md").read_text(encoding="utf-8")
        self.assertIn("## Allowed Commands", cli)
        self.assertIn("SAFE_EDIT_SCRIPT", cli)
        self.assertIn("sibling file `safe_edit.py`", cli)

        protocol = (SKILL_DIR / "references" / "protocol.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("serverInstanceId", protocol)

    def test_skill_documents_batching_contract(self):
        text = SKILL.read_text(encoding="utf-8")
        self.assertIn("## Batching and Confirmation Rules", text)
        self.assertIn("same dry-run or preview twice", text)
        self.assertIn("diffBudget", text)
        self.assertIn("Simple single-file edit", text)

    def test_readme_documents_new_workflow(self):
        text = README.read_text(encoding="utf-8")
        self.assertIn("doctor", text)
        self.assertIn("kimi-code", text)
        self.assertIn("~/.kimi-code/mcp.json", text)
        self.assertIn("32,000", text)
        self.assertIn("diffBudget", text)
        self.assertIn("同一请求不重复 preview", text)
        self.assertIn('{"transactionId":"..."}', text)

    def test_mcp_limits_and_preview_contract_are_explicit(self):
        documents = (
            README.read_text(encoding="utf-8"),
            (SKILL_DIR / "references" / "protocol.md").read_text(
                encoding="utf-8"
            ),
        )
        for text in documents:
            for value in (
                "64 MiB",
                "160 MiB",
                "256 KiB",
                "cancelTransactionId",
            ):
                self.assertIn(value, text)

    def test_compact_response_contract_is_explicit(self):
        documents = (
            SKILL.read_text(encoding="utf-8"),
            README.read_text(encoding="utf-8"),
            (SKILL_DIR / "references" / "protocol.md").read_text(
                encoding="utf-8"
            ),
        )
        for text in documents:
            self.assertIn('detail: "compact"', text)
            self.assertIn('detail: "full"', text)

    def test_encoding_and_installer_contracts_are_explicit(self):
        skill = SKILL.read_text(encoding="utf-8")
        readme = README.read_text(encoding="utf-8")
        for text in (skill, readme):
            self.assertIn("inputEncoding", text)
            self.assertIn("old_string", text)
        self.assertIn("KIMI_CODE_HOME", readme)
        self.assertIn("`PATH`", readme)
        self.assertIn("`--dry-run` 也不例外", readme)
        self.assertIn("不会回显其他 server 的密钥", readme)

    def test_readme_cli_examples_resolve_from_repository_root(self):
        text = README.read_text(encoding="utf-8")
        self.assertNotRegex(
            text, r"(?:python3?|py -3) safe_edit\.py"
        )
        self.assertIn("python skills/safe-edit/safe_edit.py", text)
        self.assertIn("创建成功后直接复用结果中的 `sha256`", text)

    def test_skill_route_and_cli_option_rules_are_unambiguous(self):
        text = SKILL.read_text(encoding="utf-8")
        self.assertRegex(text, r"regardless\s+of `editStrategy`")

        cli = (SKILL_DIR / "references" / "cli.md").read_text(encoding="utf-8")
        self.assertIn("Options documented by `--help`", cli)
        self.assertIn('python "SAFE_EDIT_SCRIPT" --help', cli)

    def test_git_conflict_checklist_has_semantic_steps(self):
        text = (SKILL_DIR / "references" / "git-conflicts.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("stage 2", text)
        self.assertIn("complete function", text)
        self.assertIn("callers", text)
        self.assertIn("no markers", text)
        self.assertIn("rollbackConflict", text)

    def test_manual_compact_hunk_no_longer_forces_truncation(self):
        text = (SKILL_DIR / "safe_edit.py").read_text(encoding="utf-8")
        self.assertNotIn("        True\n        or prefix_truncated", text)


if __name__ == "__main__":
    unittest.main()
