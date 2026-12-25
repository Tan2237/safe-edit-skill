import base64
import codecs
import errno
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "skills" / "safe-edit" / "safe_edit.py"


def _get_tmp_dir():
    """Get the best available temporary directory (matches safe_edit.py)."""
    if os.name != "nt":
        fd = None
        probe = None
        try:
            fd, probe = tempfile.mkstemp(
                prefix=".safe-edit-probe-", dir="/tmp"
            )
            os.close(fd)
            fd = None
            return "/tmp"
        except OSError:
            pass
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if probe is not None:
                try:
                    os.unlink(probe)
                except OSError:
                    pass
    return tempfile.gettempdir()

def _get_lock_dir():
    """Return the legacy marker namespace shared with protocol 1."""
    lock_dir = Path(_get_tmp_dir()) / "safe-edit" / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir


def _get_lock_key(file_path):
    """Generate the stable canonical-path lock key used by safe_edit.py."""
    try:
        path = Path(file_path).resolve(strict=False)
    except (OSError, RuntimeError):
        path = Path(os.path.abspath(file_path))
    identity = os.path.normcase(os.path.abspath(str(path)))
    value = f"path\0{identity}".encode("utf-8", errors="surrogatepass")
    return hashlib.sha256(value).hexdigest()[:32]


def _get_lock_path(target_file):
    """Calculate the lock file path for a given target file (matches safe_edit.py logic)."""
    lock_key = _get_lock_key(target_file)
    return _get_lock_dir() / f"{lock_key}.lock"


class SafeEditTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="safe-edit-test-"))

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def run_tool(self, *args, expect=0, input_text=None):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *map(str, args)],
            input=input_text,
            text=True,
            capture_output=True,
            encoding="utf-8",
        )
        if result.returncode != expect:
            self.fail(
                f"unexpected exit {result.returncode}, expected {expect}\n"
                f"args={args}\nstdout={result.stdout}\nstderr={result.stderr}"
            )
        return result

    def run_interactive(self, *args, input_text="y\n"):
        """Run tool with forced interactive mode and simulated user input."""
        env = os.environ.copy()
        env['SAFE_EDIT_FORCE_INTERACTIVE'] = '1'
        return subprocess.run(
            [sys.executable, str(SCRIPT), *map(str, args)],
            input=input_text,
            text=True,
            capture_output=True,
            encoding="utf-8",
            env=env,
        )

    def test_inspect_reports_encoding_and_line_endings(self):
        path = self.tmpdir / "utf8-bom-crlf.txt"
        path.write_bytes(codecs.BOM_UTF8 + b"alpha\r\nbeta\r\n")
        result = self.run_tool("inspect", "--file", path, "--json")
        payload = json.loads(result.stdout)
        self.assertEqual(payload["encoding"], "utf-8-bom")
        self.assertEqual(payload["lineEnding"], "crlf")
        self.assertEqual(payload["lineEndingCounts"]["crlf"], 2)
        self.assertFalse(payload["written"])

    def test_literal_edit_preserves_utf8_bom_and_crlf(self):
        path = self.tmpdir / "literal.txt"
        path.write_bytes(codecs.BOM_UTF8 + b"alpha\r\nfoo\r\nomega\r\n")
        self.run_tool("edit", "--file", path, "--old", "foo", "--new", "bar", "--expected-count", "1")
        self.assertEqual(path.read_bytes(), codecs.BOM_UTF8 + b"alpha\r\nbar\r\nomega\r\n")

    def test_gbk_regex_replacement_preserves_bytes(self):
        path = self.tmpdir / "gbk.txt"
        path.write_bytes(bytes.fromhex("c4 e3 ba c3 0d 0a 66 6f 6f 0d 0a"))
        replacement = chr(0x4E16) + chr(0x754C)
        result = self.run_tool(
            "regex",
            "--file",
            path,
            "--encoding",
            "gbk",
            "--pattern",
            "f.o",
            "--replacement",
            replacement,
            "--expected-count",
            "1",
            "--json",
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["encoding"], "gbk")
        self.assertEqual(path.read_bytes(), bytes.fromhex("c4 e3 ba c3 0d 0a ca c0 bd e7 0d 0a"))

    def test_prepend_and_append_preserve_lf_shape(self):
        path = self.tmpdir / "append.txt"
        path.write_bytes(b"middle\n")
        self.run_tool("prepend", "--file", path, "--text", "top")
        self.run_tool("append", "--file", path, "--text", "bottom")
        self.assertEqual(path.read_bytes(), b"top\nmiddle\nbottom")

    def test_same_output_skips_write(self):
        path = self.tmpdir / "same.txt"
        path.write_bytes(b"foo\n")
        before_mtime = os.stat(path).st_mtime_ns
        time.sleep(0.02)
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "foo",
            "--new",
            "foo",
            "--expected-count",
            "1",
            "--json",
        )
        payload = json.loads(result.stdout)
        self.assertTrue(payload["skipped"])
        self.assertFalse(payload["written"])
        self.assertEqual(path.read_bytes(), b"foo\n")
        self.assertEqual(os.stat(path).st_mtime_ns, before_mtime)

    def test_replace_lines_and_delete_lines(self):
        path = self.tmpdir / "lines.txt"
        block = self.tmpdir / "block.txt"
        path.write_bytes(b"1\n2\n3\n4\n5\n")
        block.write_text("A\nB", encoding="utf-8")
        self.run_tool("replace-lines", "--file", path, "--start", "2", "--end", "4", "--text-file", block)
        self.assertEqual(path.read_bytes(), b"1\nA\nB\n5\n")
        self.run_tool("delete-lines", "--file", path, "--start", "2", "--end", "3")
        self.assertEqual(path.read_bytes(), b"1\n5\n")

    def test_batch_runs_multiple_operations(self):
        path = self.tmpdir / "batch.txt"
        ops = self.tmpdir / "ops.json"
        path.write_bytes(b"foo\nversion = \"0\"\nkeep\nremove1\nremove2\n")
        ops.write_text(
            json.dumps(
                [
                    {"op": "edit", "old": "foo", "new": "bar", "expected_count": 1},
                    {
                        "op": "regex",
                        "pattern": r"version = \"[^\"]+\"",
                        "replacement": 'version = "9"',
                        "expected_count": 1,
                    },
                    {"op": "delete-lines", "start": 4, "end": 5},
                ]
            ),
            encoding="utf-8",
        )
        self.run_tool("batch", "--file", path, "--ops-file", ops)
        self.assertEqual(path.read_bytes(), b"bar\nversion = \"9\"\nkeep\n")

    def test_failure_leaves_file_unchanged(self):
        path = self.tmpdir / "fail.txt"
        path.write_bytes(b"abc\n")
        before = path.read_bytes()
        self.run_tool("regex", "--file", path, "--pattern", "zzz", "--replacement", "x", expect=2)
        self.assertEqual(path.read_bytes(), before)

    def test_dry_run_diff_does_not_write(self):
        path = self.tmpdir / "dry.txt"
        path.write_bytes(b"foo\n")
        before = path.read_bytes()
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "foo",
            "--new",
            "bar",
            "--expected-count",
            "1",
            "--dry-run",
            "--diff",
        )
        self.assertIn("bar", result.stdout)
        self.assertEqual(path.read_bytes(), before)

    def test_convert_encoding_line_endings_and_final_newline(self):
        path = self.tmpdir / "convert.txt"
        path.write_bytes("alpha\nbeta".encode("utf-8"))
        result = self.run_tool(
            "convert",
            "--file",
            path,
            "--to-encoding",
            "utf-8-bom",
            "--to-line-ending",
            "crlf",
            "--final-newline",
            "ensure",
            "--json",
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["outputEncoding"], "utf-8-bom")
        self.assertEqual(payload["outputLineEnding"], "crlf")
        self.assertTrue(payload["written"])
        self.assertEqual(path.read_bytes(), codecs.BOM_UTF8 + b"alpha\r\nbeta\r\n")

    def test_convert_can_trim_and_strip_final_newline(self):
        path = self.tmpdir / "trim.txt"
        path.write_bytes(b"a  \n\tb\t\n")
        self.run_tool("convert", "--file", path, "--trim-trailing-whitespace", "--final-newline", "strip")
        self.assertEqual(path.read_bytes(), b"a\n\tb")

    def test_backup_dir_and_suffix(self):
        path = self.tmpdir / "backup.txt"
        backup_dir = self.tmpdir / "backups"
        path.write_bytes(b"before\n")
        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "before",
            "--new",
            "after",
            "--expected-count",
            "1",
            "--backup",
            "--backup-dir",
            backup_dir,
            "--backup-suffix",
            ".bak",
        )
        self.assertEqual(path.read_bytes(), b"after\n")
        backup = backup_dir / "backup.txt.bak"
        self.assertTrue(backup.exists())
        self.assertEqual(backup.read_bytes(), b"before\n")

    def test_stale_lock_can_be_removed(self):
        path = self.tmpdir / "locked.txt"
        path.write_bytes(b"foo\n")
        lock = _get_lock_path(path)
        lock.write_text("stale", encoding="utf-8")
        old_time = time.time() - 120
        os.utime(lock, (old_time, old_time))
        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "foo",
            "--new",
            "bar",
            "--expected-count",
            "1",
            "--lock-timeout",
            "1",
            "--lock-stale-seconds",
            "10",
        )
        self.assertEqual(path.read_bytes(), b"bar\n")
        self.assertFalse(lock.exists())

    def test_explain_match_failure_shows_diagnostics(self):
        """Test that --explain-match-failure provides detailed diagnostics."""
        path = self.tmpdir / "explain.txt"
        # File has tabs instead of spaces
        path.write_bytes(b"def foo():\n\treturn 42\n")
        
        # Try to match with spaces (should fail)
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "    return 42",  # 4 spaces instead of tab
            "--new",
            "    return 43",
            "--explain-match-failure",
            expect=2,
        )
        
        # Should contain diagnostic information
        self.assertIn("Match failed", result.stderr)
        self.assertIn("Closest match", result.stderr)
        self.assertIn("EXPECTED:", result.stderr)
        self.assertIn("ACTUAL:", result.stderr)
        self.assertIn("Differences:", result.stderr)

    def test_anchor_pattern_replace_lines(self):
        """Test anchor-based line replacement."""
        path = self.tmpdir / "anchor.txt"
        path.write_bytes(b"header\nAcGePoint3d ptCenter\nline1\nline2\nline3\nfooter\n")
        
        # Replace lines relative to anchor
        # anchor at line 2, +2 = line 4, +3 = line 5 (inclusive)
        self.run_tool(
            "replace-lines",
            "--file",
            path,
            "--anchor-pattern",
            "AcGePoint3d ptCenter",
            "--offset-start",
            "+2",
            "--offset-end",
            "+3",
            "--text",
            "new_line",
        )
        
        # Should replace lines 4-5 (line2 and line3)
        self.assertEqual(
            path.read_bytes(),
            b"header\nAcGePoint3d ptCenter\nline1\nnew_line\nfooter\n"
        )

    def test_anchor_pattern_delete_lines(self):
        """Test anchor-based line deletion."""
        path = self.tmpdir / "anchor_delete.txt"
        path.write_bytes(b"header\nAcGePoint3d ptCenter\nline1\nline2\nline3\nfooter\n")
        
        # Delete lines relative to anchor
        self.run_tool(
            "delete-lines",
            "--file",
            path,
            "--anchor-pattern",
            "AcGePoint3d ptCenter",
            "--offset-start",
            "+2",
            "--offset-end",
            "+3",
        )
        
        # Should delete lines 4-5 (anchor at line 2, +2 = line 4, +3 = line 5)
        self.assertEqual(
            path.read_bytes(),
            b"header\nAcGePoint3d ptCenter\nline1\nfooter\n"
        )

    def test_anchor_pattern_ambiguous_fails(self):
        """Test that ambiguous anchor pattern fails without occurrence."""
        path = self.tmpdir / "ambiguous.txt"
        path.write_bytes(b"pattern\nline1\npattern\nline2\n")
        
        # Should fail because pattern appears twice
        result = self.run_tool(
            "replace-lines",
            "--file",
            path,
            "--anchor-pattern",
            "pattern",
            "--offset-start",
            "+1",
            "--offset-end",
            "+1",
            "--text",
            "new",
            expect=2,
        )
        
        self.assertIn("found 2 times", result.stderr)
        self.assertIn("--anchor-occurrence", result.stderr)

    def test_anchor_pattern_with_occurrence(self):
        """Test anchor pattern with specific occurrence."""
        path = self.tmpdir / "occurrence.txt"
        path.write_bytes(b"pattern\nline1\npattern\nline2\npattern\nline3\n")
        
        # Use second occurrence
        self.run_tool(
            "replace-lines",
            "--file",
            path,
            "--anchor-pattern",
            "pattern",
            "--anchor-occurrence",
            "2",
            "--offset-start",
            "+1",
            "--offset-end",
            "+1",
            "--text",
            "new",
        )
        
        # Should replace line 4 (second pattern at line 3, +1 = line 4)
        self.assertEqual(
            path.read_bytes(),
            b"pattern\nline1\npattern\nnew\npattern\nline3\n"
        )

    # =========================================================================
    # --explain-match-failure tests
    # =========================================================================

    def test_explain_match_failure_multiline(self):
        """Test --explain-match-failure with multiline pattern mismatch."""
        path = self.tmpdir / "multiline.txt"
        # File has different content than expected
        path.write_bytes(b"def foo():\n    x = 1\n    y = 2\n")
        
        # Try to match a multiline pattern that doesn't exist
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "def foo():\n    x = 1\n    z = 3",  # z = 3 instead of y = 2
            "--new",
            "def bar():\n    x = 1\n    z = 3",
            "--explain-match-failure",
            expect=2,
        )
        
        # Should show diagnostics
        self.assertIn("Match failed", result.stderr)
        self.assertIn("Closest match", result.stderr)
        self.assertIn("EXPECTED:", result.stderr)
        self.assertIn("ACTUAL:", result.stderr)

    def test_explain_match_failure_line_ending_crlf_vs_lf(self):
        """Test --explain-match-failure with different line endings."""
        path = self.tmpdir / "line_ending.txt"
        # File uses CRLF
        path.write_bytes(b"line1\r\nline2\r\n")
        
        # Try to match with LF in a CRLF file - this should fail
        # because the tool does NOT auto-normalize line endings
        # (user must use --ignore-eol for that)
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "line1\nline2",
            "--new",
            "new1\nnew2",
            "--explain-match-failure",
            expect=2,
        )
        
        # Should show match failure diagnostics
        self.assertIn("Match failed", result.stderr)

    def test_explain_match_failure_missing_line(self):
        """Test --explain-match-failure when pattern has more lines than file."""
        path = self.tmpdir / "missing.txt"
        # File has 3 lines
        path.write_bytes(b"line1\nline2\nline3\n")
        
        # Try to match 4-line pattern that doesn't exist
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "line1\nline2\nline3\nline4",  # Extra line
            "--new",
            "new1\nnew2\nnew3\nnew4",
            "--explain-match-failure",
            expect=2,
        )
        
        # Should report match failure
        self.assertIn("Match failed", result.stderr)

    def test_explain_match_failure_extra_line(self):
        """Test --explain-match-failure when file has more lines than pattern."""
        path = self.tmpdir / "extra.txt"
        # File has 4 lines
        path.write_bytes(b"line1\nline2\nline3\nline4\n")
        
        # Try to match 2-line pattern that doesn't exist
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "line1\nline2",  # This should match
            "--new",
            "new1\nnew2",
            "--expected-count",
            "99",  # Wrong count to trigger failure
            "--explain-match-failure",
            expect=2,
        )
        
        # Should report count mismatch
        self.assertIn("expected 99", result.stderr)

    def test_explain_match_failure_pattern_not_found_at_all(self):
        """Test --explain-match-failure when pattern is completely unrelated."""
        path = self.tmpdir / "unrelated.txt"
        path.write_bytes(b"alpha\nbeta\ngamma\n")
        
        # Try to match something completely different
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "xyz123\nabc456",
            "--new",
            "new_content",
            "--explain-match-failure",
            expect=2,
        )
        
        # Should report no close match found
        self.assertIn("Match failed", result.stderr)

    def test_explain_match_failure_close_match_vs_no_match(self):
        """Test --explain-match-failure distinguishes close match from no match."""
        path1 = self.tmpdir / "close_match.txt"
        path1.write_bytes(b"function foo():\n    return 42\n")
        
        # Close match - typo in pattern
        result1 = self.run_tool(
            "edit",
            "--file",
            path1,
            "--old",
            "function foo():\n    return 43",  # 43 instead of 42
            "--new",
            "function bar():\n    return 43",
            "--explain-match-failure",
            expect=2,
        )
        
        # Should find close match
        self.assertIn("Closest match", result1.stderr)
        
        # No match - completely different
        path2 = self.tmpdir / "no_match.txt"
        path2.write_bytes(b"alpha beta gamma\n")
        
        result2 = self.run_tool(
            "edit",
            "--file",
            path2,
            "--old",
            "xyz123\nabc456\ndef789",
            "--new",
            "new",
            "--explain-match-failure",
            expect=2,
        )
        
        # Should report no close match
        self.assertIn("Match failed", result2.stderr)

    # =========================================================================
    # --anchor-pattern tests
    # =========================================================================

    def test_anchor_pattern_negative_offset(self):
        """Test --anchor-pattern with negative offset (backward positioning)."""
        path = self.tmpdir / "negative_offset.txt"
        path.write_bytes(b"line1\nline2\nANCHOR\nline4\nline5\n")
        
        # Use negative offset to target lines before anchor
        # anchor at line 3, -1 = line 2, anchor = line 3
        self.run_tool(
            "replace-lines",
            "--file",
            path,
            "--anchor-pattern",
            "ANCHOR",
            "--offset-start",
            "-1",
            "--offset-end",
            "-1",
            "--text",
            "REPLACED",
        )
        
        # Should replace line 2 (anchor at 3, -1 = 2)
        self.assertEqual(
            path.read_bytes(),
            b"line1\nREPLACED\nANCHOR\nline4\nline5\n"
        )

    def test_anchor_pattern_not_found(self):
        """Test --anchor-pattern when pattern doesn't exist in file."""
        path = self.tmpdir / "no_anchor.txt"
        path.write_bytes(b"line1\nline2\nline3\n")
        
        # Try to use non-existent anchor
        result = self.run_tool(
            "delete-lines",
            "--file",
            path,
            "--anchor-pattern",
            "NONEXISTENT_PATTERN",
            "--offset-start",
            "+1",
            "--offset-end",
            "+2",
            expect=2,
        )
        
        self.assertIn("anchor pattern not found", result.stderr)

    def test_anchor_pattern_offset_out_of_bounds(self):
        """Test --anchor-pattern when offset exceeds file boundaries."""
        path = self.tmpdir / "bounds.txt"
        path.write_bytes(b"line1\nANCHOR\nline3\n")
        
        # Offset that would go beyond file end
        result = self.run_tool(
            "replace-lines",
            "--file",
            path,
            "--anchor-pattern",
            "ANCHOR",
            "--offset-start",
            "+5",  # Would be line 7, but file only has 3 lines
            "--offset-end",
            "+10",
            "--text",
            "new",
            expect=2,
        )
        
        self.assertIn("end must be", result.stderr)

    def test_anchor_pattern_at_file_boundary(self):
        """Test --anchor-pattern when anchor is at first or last line."""
        # Anchor at first line
        path1 = self.tmpdir / "first_line_anchor.txt"
        path1.write_bytes(b"ANCHOR\nline2\nline3\n")
        
        self.run_tool(
            "replace-lines",
            "--file",
            path1,
            "--anchor-pattern",
            "ANCHOR",
            "--offset-start",
            "+1",
            "--offset-end",
            "+1",
            "--text",
            "NEW",
        )
        
        self.assertEqual(
            path1.read_bytes(),
            b"ANCHOR\nNEW\nline3\n"
        )
        
        # Anchor at last line - delete line before anchor
        path2 = self.tmpdir / "last_line_anchor.txt"
        path2.write_bytes(b"line1\nline2\nANCHOR\n")
        
        self.run_tool(
            "delete-lines",
            "--file",
            path2,
            "--anchor-pattern",
            "ANCHOR",
            "--offset-start",
            "-1",
            "--offset-end",
            "-1",
        )
        
        # Should delete line2 (anchor at line 3, -1 = line 2)
        self.assertEqual(
            path2.read_bytes(),
            b"line1\nANCHOR\n"
        )

    def test_anchor_pattern_conflict_with_absolute_lines(self):
        """Test that when both anchor and absolute line params are provided, absolute lines are used."""
        path = self.tmpdir / "conflict.txt"
        path.write_bytes(b"line1\nline2\nline3\nline4\n")
        
        # When both anchor and absolute line numbers are provided,
        # the implementation uses absolute line numbers (start/end)
        # because they are checked first in the code
        self.run_tool(
            "replace-lines",
            "--file",
            path,
            "--start",
            "1",
            "--end",
            "2",
            "--anchor-pattern",
            "line2",
            "--offset-start",
            "+1",
            "--offset-end",
            "+1",
            "--text",
            "new",
        )
        
        # Should use absolute lines (1-2), not anchor (line2 at line 2, +1=3)
        self.assertEqual(
            path.read_bytes(),
            b"new\nline3\nline4\n"
        )

    def test_anchor_pattern_occurrence_out_of_range(self):
        """Test --anchor-occurrence when it exceeds actual occurrences."""
        path = self.tmpdir / "occurrence_range.txt"
        path.write_bytes(b"pattern\nline1\npattern\nline2\n")
        
        # Pattern appears twice, but we ask for 99th occurrence
        result = self.run_tool(
            "replace-lines",
            "--file",
            path,
            "--anchor-pattern",
            "pattern",
            "--anchor-occurrence",
            "99",
            "--offset-start",
            "+1",
            "--offset-end",
            "+1",
            "--text",
            "new",
            expect=2,
        )
        
        self.assertIn("out of range", result.stderr)

    # =========================================================================
    # Boundary case tests
    # =========================================================================

    def test_empty_file_handling(self):
        """Test operations on empty file."""
        path = self.tmpdir / "empty.txt"
        path.write_bytes(b"")
        
        # Inspect should work
        result = self.run_tool("inspect", "--file", path, "--json")
        payload = json.loads(result.stdout)
        self.assertEqual(payload["lineCount"], 0)
        
        # Append should work
        self.run_tool("append", "--file", path, "--text", "first line")
        self.assertEqual(path.read_bytes(), b"first line")
        
        # Edit should fail
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "something",
            "--new",
            "other",
            expect=2,
        )
        self.assertIn("not found", result.stderr)

    def test_single_line_file_handling(self):
        """Test operations on single-line file."""
        path = self.tmpdir / "single.txt"
        path.write_bytes(b"only line")
        
        # Edit should work
        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "only line",
            "--new",
            "new line",
            "--expected-count",
            "1",
        )
        self.assertEqual(path.read_bytes(), b"new line")
        
        # Delete the line should result in empty file
        self.run_tool("delete", "--file", path, "--line", "1")
        self.assertEqual(path.read_bytes(), b"")

    def test_special_characters_literal_edit(self):
        """Test that literal edit handles regex special characters correctly."""
        path = self.tmpdir / "special.txt"
        path.write_bytes(b"function test() { return $1 + $2; }\n")
        
        # Pattern contains regex special characters: $ ( ) { }
        # Should be treated literally, not as regex
        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "$1 + $2",
            "--new",
            "$10 + $20",
            "--expected-count",
            "1",
        )
        
        self.assertEqual(
            path.read_bytes(),
            b"function test() { return $10 + $20; }\n"
        )

    def test_special_characters_in_regex_mode(self):
        """Test regex special characters work correctly in regex mode."""
        path = self.tmpdir / "regex_special.txt"
        path.write_bytes(b"price: $100, discount: $20\n")
        
        # Use regex to match dollar amounts
        self.run_tool(
            "regex",
            "--file",
            path,
            "--pattern",
            r"\$(\d+)",
            "--replacement",
            r"USD_\1",
            "--expected-count",
            "2",
        )
        
        self.assertEqual(
            path.read_bytes(),
            b"price: USD_100, discount: USD_20\n"
        )

    def test_literal_replacement_flag(self):
        """Test --literal-replacement prevents backreference interpretation."""
        path = self.tmpdir / "literal.txt"
        path.write_bytes(b"replace \\n with newline\n")
        
        # Without literal-replacement, \1 would be a backreference
        # With literal-replacement, it's treated literally
        self.run_tool(
            "regex",
            "--file",
            path,
            "--pattern",
            r"replace",
            "--replacement",
            r"\1test\1",
            "--expected-count",
            "1",
            "--literal-replacement",
        )
        
        # Should contain literal \1, not a backreference
        self.assertEqual(
            path.read_bytes(),
            b"\\1test\\1 \\n with newline\n"
        )

    def test_unicode_content_handling(self):
        """Test handling of Unicode content in various encodings."""
        # UTF-8 with Chinese characters
        path1 = self.tmpdir / "chinese_utf8.txt"
        path1.write_text("你好世界\nHello World\n", encoding="utf-8")
        
        self.run_tool(
            "edit",
            "--file",
            path1,
            "--old",
            "你好世界",
            "--new",
            "世界你好",
            "--expected-count",
            "1",
        )
        
        self.assertEqual(
            path1.read_text(encoding="utf-8"),
            "世界你好\nHello World\n"
        )

    def test_mixed_line_endings_detection(self):
        """Test that mixed line endings are detected and reported."""
        path = self.tmpdir / "mixed.txt"
        # Mix of CRLF and LF
        path.write_bytes(b"line1\r\nline2\nline3\r\nline4\n")
        
        result = self.run_tool("inspect", "--file", path, "--json")
        payload = json.loads(result.stdout)
        
        self.assertTrue(payload["mixedLineEndings"])
        self.assertIn("crlf", payload["lineEndingCounts"])
        self.assertIn("lf", payload["lineEndingCounts"])

    def test_preserve_line_endings_on_edit(self):
        """Test that edit preserves original line ending style."""
        # CRLF file
        path_crlf = self.tmpdir / "crlf.txt"
        path_crlf.write_bytes(b"alpha\r\nbeta\r\ngamma\r\n")
        
        self.run_tool(
            "edit",
            "--file",
            path_crlf,
            "--old",
            "beta",
            "--new",
            "delta",
            "--expected-count",
            "1",
        )
        
        # Should still have CRLF
        self.assertEqual(
            path_crlf.read_bytes(),
            b"alpha\r\ndelta\r\ngamma\r\n"
        )
        
        # LF file
        path_lf = self.tmpdir / "lf.txt"
        path_lf.write_bytes(b"alpha\nbeta\ngamma\n")
        
        self.run_tool(
            "edit",
            "--file",
            path_lf,
            "--old",
            "beta",
            "--new",
            "delta",
            "--expected-count",
            "1",
        )
        
        # Should still have LF
        self.assertEqual(
            path_lf.read_bytes(),
            b"alpha\ndelta\ngamma\n"
        )

    def test_no_op_ok_flag(self):
        """Test --no-op-ok allows zero matches without error."""
        path = self.tmpdir / "noop.txt"
        path.write_bytes(b"alpha\nbeta\ngamma\n")
        
        # Without --no-op-ok, this should fail
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "nonexistent",
            "--new",
            "newvalue",
            expect=2,
        )
        self.assertIn("not found", result.stderr)
        
        # With --no-op-ok, it should succeed without changes
        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "nonexistent",
            "--new",
            "newvalue",
            "--no-op-ok",
        )
        
        # File should be unchanged
        self.assertEqual(path.read_bytes(), b"alpha\nbeta\ngamma\n")

    def test_first_flag_replaces_only_first(self):
        """Test --first flag replaces only the first occurrence."""
        path = self.tmpdir / "first.txt"
        path.write_bytes(b"foo bar foo bar foo\n")
        
        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "foo",
            "--new",
            "baz",
            "--first",
        )
        
        # Only first occurrence should be replaced
        self.assertEqual(
            path.read_bytes(),
            b"baz bar foo bar foo\n"
        )

    def test_expected_count_validation(self):
        """Test --expected-count validates match count."""
        path = self.tmpdir / "count.txt"
        path.write_bytes(b"foo\nfoo\nfoo\n")
        
        # Should fail when count doesn't match
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "foo",
            "--new",
            "bar",
            "--expected-count",
            "5",  # Actual count is 3
            expect=2,
        )
        
        self.assertIn("expected 5", result.stderr)
        self.assertIn("found 3", result.stderr)

    def test_insert_at_various_positions(self):
        """Test insert at beginning, middle, and end of file."""
        path = self.tmpdir / "insert.txt"
        path.write_bytes(b"line1\nline2\nline3\n")
        
        # Insert at beginning
        self.run_tool("insert", "--file", path, "--line", "1", "--text", "NEW_FIRST")
        self.assertEqual(
            path.read_bytes(),
            b"NEW_FIRST\nline1\nline2\nline3\n"
        )
        
        # Insert in middle
        self.run_tool("insert", "--file", path, "--line", "3", "--text", "NEW_MIDDLE")
        self.assertEqual(
            path.read_bytes(),
            b"NEW_FIRST\nline1\nNEW_MIDDLE\nline2\nline3\n"
        )
        
        # Insert at end
        self.run_tool("insert", "--file", path, "--line", "6", "--text", "NEW_LAST")
        self.assertEqual(
            path.read_bytes(),
            b"NEW_FIRST\nline1\nNEW_MIDDLE\nline2\nline3\nNEW_LAST\n"
        )

    def test_insert_out_of_bounds(self):
        """Test insert with invalid line number."""
        path = self.tmpdir / "insert_bounds.txt"
        path.write_bytes(b"line1\nline2\n")
        
        # Line 0 is invalid
        result = self.run_tool(
            "insert",
            "--file",
            path,
            "--line",
            "0",
            "--text",
            "new",
            expect=2,
        )
        self.assertIn("must be between", result.stderr)
        
        # Line 10 is too far (file has 2 lines, max is 3)
        result = self.run_tool(
            "insert",
            "--file",
            path,
            "--line",
            "10",
            "--text",
            "new",
            expect=2,
        )
        self.assertIn("must be between", result.stderr)

    def test_delete_preserves_remaining_content(self):
        """Test that delete-lines preserves content and line endings."""
        path = self.tmpdir / "delete.txt"
        path.write_bytes(b"line1\r\nline2\r\nline3\r\nline4\r\n")
        
        # Delete middle lines
        self.run_tool("delete-lines", "--file", path, "--start", "2", "--end", "3")
        
        # Should preserve CRLF and remaining content
        self.assertEqual(
            path.read_bytes(),
            b"line1\r\nline4\r\n"
        )

    def test_replace_lines_with_multiline_text(self):
        """Test replace-lines with multiline replacement text."""
        path = self.tmpdir / "replace_multi.txt"
        path.write_bytes(b"header\nOLD1\nOLD2\nOLD3\nfooter\n")
        
        block = self.tmpdir / "block.txt"
        block.write_text("NEW_A\nNEW_B\nNEW_C", encoding="utf-8")
        
        self.run_tool(
            "replace-lines",
            "--file",
            path,
            "--start",
            "2",
            "--end",
            "4",
            "--text-file",
            block,
        )
        
        self.assertEqual(
            path.read_bytes(),
            b"header\nNEW_A\nNEW_B\nNEW_C\nfooter\n"
        )

    def test_batch_atomicity(self):
        """Test that batch operations are atomic - all or nothing."""
        path = self.tmpdir / "atomic.txt"
        path.write_bytes(b"alpha\nbeta\ngamma\n")
        original = path.read_bytes()
        
        # Batch with one operation that will fail
        ops = self.tmpdir / "ops_fail.json"
        ops.write_text(
            json.dumps([
                {"op": "edit", "old": "alpha", "new": "ALPHA", "expected_count": 1},
                {"op": "edit", "old": "nonexistent", "new": "FAIL", "expected_count": 1},
            ]),
            encoding="utf-8",
        )
        
        result = self.run_tool("batch", "--file", path, "--ops-file", ops, expect=2)
        
        # File should be unchanged
        self.assertEqual(path.read_bytes(), original)
        # Should contain error about the failed operation
        self.assertIn("not found", result.stderr)

    def test_dry_run_with_json_output(self):
        """Test --dry-run with --json shows what would change."""
        path = self.tmpdir / "dry_json.txt"
        path.write_bytes(b"foo\n")
        before = path.read_bytes()
        
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "foo",
            "--new",
            "bar",
            "--expected-count",
            "1",
            "--dry-run",
            "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertTrue(payload["dryRun"])
        self.assertFalse(payload["written"])
        self.assertTrue(payload["wouldChangeBytes"])
        
        # File should be unchanged
        self.assertEqual(path.read_bytes(), before)

    # =========================================================================
    # Controlled file removal tests
    # =========================================================================

    def test_stat_reports_sha256_for_remove_file_precondition(self):
        path = self.tmpdir / "remove-stat.txt"
        content = b"remove me\n"
        path.write_bytes(content)

        result = self.run_tool("stat", "--file", path, "--json")
        payload = json.loads(result.stdout)

        self.assertEqual(payload["sha256"], hashlib.sha256(content).hexdigest())

    def test_remove_file_removes_verified_regular_file(self):
        path = self.tmpdir / "remove.txt"
        content = b"obsolete\r\n"
        path.write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()

        result = self.run_tool(
            "remove-file",
            "--file", path,
            "--workspace-root", self.tmpdir,
            "--expected-sha256", digest,
            "--json",
        )
        payload = json.loads(result.stdout)

        self.assertFalse(path.exists())
        self.assertTrue(payload["removed"])
        self.assertTrue(payload["written"])
        self.assertEqual(payload["sha256"], digest)
        self.assertEqual(payload["workspaceRoot"], str(self.tmpdir.resolve()))

    def test_remove_file_dry_run_preserves_target(self):
        path = self.tmpdir / "remove-dry-run.txt"
        content = b"keep during preview\n"
        path.write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()

        result = self.run_tool(
            "remove-file",
            "--file", path,
            "--workspace-root", self.tmpdir,
            "--expected-sha256", digest,
            "--dry-run",
            "--json",
        )
        payload = json.loads(result.stdout)

        self.assertTrue(path.exists())
        self.assertTrue(payload["wouldRemove"])
        self.assertFalse(payload["removed"])
        self.assertFalse(payload["written"])

    def test_remove_file_rejects_sha256_mismatch(self):
        path = self.tmpdir / "remove-hash-mismatch.txt"
        path.write_bytes(b"current content\n")

        result = self.run_tool(
            "remove-file",
            "--file", path,
            "--workspace-root", self.tmpdir,
            "--expected-sha256", "0" * 64,
            "--json",
            expect=2,
        )
        payload = json.loads(result.stdout)

        self.assertTrue(path.exists())
        self.assertIn("SHA-256 mismatch", payload["error"]["message"])
        self.assertEqual(payload["error"]["type"], "hash_mismatch")
        self.assertEqual(payload["expectedSha256"], "0" * 64)
        self.assertEqual(
            payload["actualSha256"],
            hashlib.sha256(b"current content\n").hexdigest(),
        )
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(
            payload["recommendedAction"]["type"], "re_read_file"
        )
        self.assertNotIn("retryStrategy", payload)

    def test_edit_sha256_mismatch_reports_retry_fields(self):
        path = self.tmpdir / "edit-hash-mismatch.txt"
        path.write_bytes(b"alpha\n")

        result = self.run_tool(
            "edit",
            "--file", path,
            "--old", "alpha",
            "--new", "beta",
            "--expected-sha256", "0" * 64,
            "--json",
            expect=2,
        )
        payload = json.loads(result.stdout)

        self.assertEqual(payload["error"]["type"], "hash_mismatch")
        self.assertEqual(payload["rootCause"], "stale_expected_sha256")
        self.assertEqual(
            payload["actualSha256"], hashlib.sha256(b"alpha\n").hexdigest()
        )
        self.assertEqual(
            payload["retryStrategy"],
            {"expectedSha256": hashlib.sha256(b"alpha\n").hexdigest()},
        )
        self.assertEqual(path.read_bytes(), b"alpha\n")

    def test_stat_missing_file_suggests_create(self):
        path = self.tmpdir / "missing.txt"

        result = self.run_tool(
            "stat", "--file", path, "--json", expect=2,
        )
        payload = json.loads(result.stdout)

        self.assertEqual(payload["error"]["type"], "file_error")
        self.assertEqual(payload["rootCause"], "target_not_found")
        self.assertEqual(
            payload["recommendedAction"]["type"], "create_file_if_intended"
        )

    def test_transaction_sha256_mismatch_reports_failed_file_and_retry_fields(self):
        path = self.tmpdir / "transaction-hash-mismatch.txt"
        path.write_bytes(b"alpha\n")
        request = self.tmpdir / "hash-mismatch-transaction.json"
        request.write_text(
            json.dumps(
                {
                    "files": [
                        {
                            "file": str(path),
                            "action": "edit",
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
                    ]
                }
            ),
            encoding="utf-8",
        )

        result = self.run_tool(
            "transaction", "--request-file", request, "--json", expect=2,
        )
        payload = json.loads(result.stdout)

        self.assertEqual(payload["error"]["type"], "hash_mismatch")
        self.assertEqual(payload["failedFile"]["index"], 1)
        self.assertEqual(
            payload["failedFile"]["file"], str(path.resolve(strict=False))
        )
        self.assertEqual(
            payload["retryStrategy"]["expectedSha256"],
            hashlib.sha256(b"alpha\n").hexdigest(),
        )
        self.assertEqual(path.read_bytes(), b"alpha\n")

    def test_transaction_create_collision_reports_failed_file_without_edit_retry(self):
        path = self.tmpdir / "transaction-create-collision.txt"
        path.write_bytes(b"existing\n")
        request = self.tmpdir / "create-collision-transaction.json"
        request.write_text(
            json.dumps(
                {
                    "files": [
                        {
                            "file": str(path),
                            "action": "create",
                            "text": "replacement\n",
                            "encoding": "utf-8",
                            "lineEnding": "lf",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        result = self.run_tool(
            "transaction", "--request-file", request, "--json", expect=2,
        )
        payload = json.loads(result.stdout)

        self.assertEqual(payload["rootCause"], "target_already_exists")
        self.assertEqual(payload["failedFile"]["index"], 1)
        self.assertEqual(payload["failedFile"]["file"], str(path))
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(
            payload["recommendedAction"]["type"], "re_read_file"
        )
        self.assertNotIn("retryStrategy", payload)
        self.assertEqual(path.read_bytes(), b"existing\n")

    def test_remove_file_requires_workspace_root(self):
        path = self.tmpdir / "remove-no-root.txt"
        content = b"content\n"
        path.write_bytes(content)

        result = self.run_tool(
            "remove-file",
            "--file", path,
            "--expected-sha256", hashlib.sha256(content).hexdigest(),
            expect=2,
        )

        self.assertTrue(path.exists())
        self.assertIn("requires --workspace-root", result.stderr)

    def test_remove_file_rejects_file_outside_workspace_root(self):
        with tempfile.TemporaryDirectory(prefix="safe-edit-outside-") as outside_dir:
            path = Path(outside_dir) / "outside.txt"
            content = b"outside\n"
            path.write_bytes(content)

            result = self.run_tool(
                "remove-file",
                "--file", path,
                "--workspace-root", self.tmpdir,
                "--expected-sha256", hashlib.sha256(content).hexdigest(),
                expect=2,
            )

            self.assertTrue(path.exists())
            self.assertIn("outside workspace root", result.stderr)

    def test_remove_file_rejects_directory(self):
        result = self.run_tool(
            "remove-file",
            "--file", self.tmpdir,
            "--workspace-root", self.tmpdir,
            "--expected-sha256", "0" * 64,
            expect=2,
        )

        self.assertTrue(self.tmpdir.exists())
        self.assertIn("not a regular file", result.stderr)

    def test_remove_file_rejects_symbolic_link(self):
        if not self._can_create_symlink():
            self.skipTest("symlink creation not available (requires admin on Windows)")

        target = self.tmpdir / "remove-link-target.txt"
        target.write_bytes(b"target\n")
        link = self.tmpdir / "remove-link.txt"
        link.symlink_to(target)

        result = self.run_tool(
            "remove-file",
            "--file", link,
            "--workspace-root", self.tmpdir,
            "--expected-sha256", hashlib.sha256(target.read_bytes()).hexdigest(),
            expect=2,
        )

        self.assertTrue(link.is_symlink())
        self.assertTrue(target.exists())
        self.assertIn("refuses symbolic links", result.stderr)

    # =========================================================================
    # Symlink tests
    # =========================================================================

    def _can_create_symlink(self):
        """Check if we can create symlinks (requires admin on Windows)."""
        try:
            target = self.tmpdir / "symlink_test_target.txt"
            target.write_bytes(b"test")
            link = self.tmpdir / "symlink_test_link.txt"
            link.symlink_to(target)
            link.unlink()
            target.unlink()
            return True
        except (OSError, NotImplementedError):
            return False

    def test_symlink_without_follow_fails(self):
        """Test that editing a symlink without --follow-symlink fails."""
        if not self._can_create_symlink():
            self.skipTest("symlink creation not available (requires admin on Windows)")
        
        # Create target file
        target = self.tmpdir / "target.txt"
        target.write_bytes(b"original content\n")
        
        # Create symlink pointing to target
        link = self.tmpdir / "link.txt"
        link.symlink_to(target)
        
        # Verify symlink is created correctly
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.read_bytes(), b"original content\n")
        
        # Try to edit through symlink without --follow-symlink
        result = self.run_tool(
            "edit",
            "--file",
            link,
            "--old",
            "original content",
            "--new",
            "modified content",
            "--expected-count",
            "1",
            expect=2,
        )
        
        # Should fail with appropriate error message
        self.assertIn("refusing to edit a symlink", result.stderr)
        self.assertIn("--follow-symlink", result.stderr)
        
        # Target file should be unchanged
        self.assertEqual(target.read_bytes(), b"original content\n")

    def test_symlink_with_follow_edits_target(self):
        """Test that editing a symlink with --follow-symlink modifies the target."""
        if not self._can_create_symlink():
            self.skipTest("symlink creation not available (requires admin on Windows)")
        
        # Create target file
        target = self.tmpdir / "target.txt"
        target.write_bytes(b"original content\n")
        
        # Create symlink pointing to target
        link = self.tmpdir / "link.txt"
        link.symlink_to(target)
        
        # Verify symlink is created correctly
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.read_bytes(), b"original content\n")
        
        # Edit through symlink with --follow-symlink
        self.run_tool(
            "edit",
            "--file",
            link,
            "--old",
            "original content",
            "--new",
            "modified content",
            "--expected-count",
            "1",
            "--follow-symlink",
        )
        
        # Target file should be modified
        self.assertEqual(target.read_bytes(), b"modified content\n")
        
        # Symlink should still exist and point to target
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.read_bytes(), b"modified content\n")

    def test_symlink_preserves_encoding_and_line_endings(self):
        """Test that editing through symlink preserves target's encoding and line endings."""
        if not self._can_create_symlink():
            self.skipTest("symlink creation not available (requires admin on Windows)")
        
        # Create target file with GBK encoding and CRLF
        target = self.tmpdir / "target_gbk.txt"
        # GBK encoded Chinese text with CRLF
        target.write_bytes(bytes.fromhex("c4 e3 ba c3 0d 0a 66 6f 6f 0d 0a"))
        
        # Create symlink
        link = self.tmpdir / "link_gbk.txt"
        link.symlink_to(target)
        
        # Edit through symlink with --follow-symlink
        self.run_tool(
            "edit",
            "--file",
            link,
            "--encoding",
            "gbk",
            "--old",
            "foo",
            "--new",
            "bar",
            "--expected-count",
            "1",
            "--follow-symlink",
        )
        
        # Target should have modified content with preserved encoding and line endings
        # "你好\r\nbar\r\n" in GBK
        self.assertEqual(target.read_bytes(), bytes.fromhex("c4 e3 ba c3 0d 0a 62 61 72 0d 0a"))


    # =========================================================================
    # --interactive mode tests
    # =========================================================================

    def test_interactive_with_dry_run_fails(self):
        """Test that --interactive with --dry-run fails."""
        path = self.tmpdir / "interactive_dry.txt"
        path.write_bytes(b"foo\n")
        
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "foo",
            "--new",
            "bar",
            "--expected-count",
            "1",
            "--interactive",
            "--dry-run",
            expect=2,
        )
        
        self.assertIn("--interactive cannot be used with --dry-run", result.stderr)

    def test_interactive_with_inspect_fails(self):
        """Test that --interactive with inspect command fails."""
        path = self.tmpdir / "interactive_inspect.txt"
        path.write_bytes(b"foo\n")
        
        result = self.run_tool(
            "inspect",
            "--file",
            path,
            "--interactive",
            expect=2,
        )
        
        self.assertIn("--interactive is not applicable to inspect command", result.stderr)

    def test_interactive_in_non_tty_fails(self):
        """Test that --interactive fails in non-interactive terminal (piped)."""
        path = self.tmpdir / "interactive_nontty.txt"
        path.write_bytes(b"foo\n")
        
        # When running via subprocess, stdin/stdout are pipes, not TTY
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "foo",
            "--new",
            "bar",
            "--expected-count",
            "1",
            "--interactive",
            expect=2,
        )
        
        self.assertIn("--interactive requires an interactive terminal", result.stderr)

    def test_interactive_accept_with_y(self):
        """Test --interactive with 'y' (yes) input applies the change."""
        path = self.tmpdir / "interactive_y.txt"
        path.write_bytes(b"foo\n")
        
        result = self.run_interactive(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--expected-count", "1",
            "--interactive",
        )
        
        # Should show diff and prompt
        self.assertIn("-foo", result.stdout)
        self.assertIn("+bar", result.stdout)
        self.assertIn("Apply this change?", result.stdout)
        
        # File should be modified
        self.assertEqual(path.read_bytes(), b"bar\n")

    def test_interactive_reject_with_n(self):
        """Test --interactive with 'n' (no) input skips the change."""
        path = self.tmpdir / "interactive_n.txt"
        path.write_bytes(b"foo\n")
        original = path.read_bytes()
        
        result = self.run_interactive(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--expected-count", "1",
            "--interactive",
            input_text="n\n",
        )
        
        # Should show diff and prompt
        self.assertIn("Apply this change?", result.stdout)
        
        # File should NOT be modified
        self.assertEqual(path.read_bytes(), original)
        
        # Should show skipped message
        self.assertIn("Skipped write: user declined in interactive mode", result.stdout)

    def test_interactive_apply_all_with_a(self):
        """Test --interactive with 'a' (all) input applies all changes."""
        path = self.tmpdir / "interactive_a.txt"
        path.write_bytes(b"foo\nbar\n")
        
        result = self.run_interactive(
            "edit", "--file", path,
            "--old", "foo", "--new", "baz",
            "--expected-count", "1",
            "--interactive",
            input_text="a\n",
        )
        
        # File should be modified
        self.assertEqual(path.read_bytes(), b"baz\nbar\n")

    def test_interactive_quit_with_q(self):
        """Test --interactive with 'q' (quit) input skips the change."""
        path = self.tmpdir / "interactive_q.txt"
        path.write_bytes(b"foo\n")
        original = path.read_bytes()
        
        result = self.run_interactive(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--expected-count", "1",
            "--interactive",
            input_text="q\n",
        )
        
        # File should NOT be modified
        self.assertEqual(path.read_bytes(), original)

    def test_interactive_help_with_question(self):
        """Test --interactive with '?' shows help and re-prompts."""
        path = self.tmpdir / "interactive_help.txt"
        path.write_bytes(b"foo\n")
        
        result = self.run_interactive(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--expected-count", "1",
            "--interactive",
            input_text="?\nn\n",
        )
        
        # Should show help
        self.assertIn("y - yes", result.stdout)
        self.assertIn("n - no", result.stdout)
        self.assertIn("a - all", result.stdout)
        self.assertIn("q - quit", result.stdout)

    def test_interactive_shows_diff_context(self):
        """Test --interactive shows diff with proper context."""
        path = self.tmpdir / "interactive_context.txt"
        # Create file with multiple lines
        content_lines = ["line1", "line2", "line3", "target", "line5", "line6", "line7"]
        path.write_bytes(("\n".join(content_lines) + "\n").encode())
        
        result = self.run_interactive(
            "edit", "--file", path,
            "--old", "target", "--new", "replaced",
            "--expected-count", "1",
            "--interactive",
            "--context", "2",
        )
        
        # Should show context lines in diff
        self.assertIn("line2", result.stdout)
        self.assertIn("line3", result.stdout)
        self.assertIn("target", result.stdout)
        self.assertIn("replaced", result.stdout)
        self.assertIn("line5", result.stdout)
        self.assertIn("line6", result.stdout)

    def test_interactive_short_flag(self):
        """Test -i short flag works same as --interactive."""
        path = self.tmpdir / "interactive_short.txt"
        path.write_bytes(b"foo\n")
        
        result = self.run_interactive(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--expected-count", "1",
            "-i",
        )
        
        # File should be modified
        self.assertEqual(path.read_bytes(), b"bar\n")

    # =========================================================================
    # Controlled whitespace matching tests (--ignore-indent, --ignore-eol, --normalize-whitespace)
    # =========================================================================

    def test_ignore_indent_tab_vs_space(self):
        """Test --ignore-indent allows matching tab-indented text with space-indented pattern."""
        path = self.tmpdir / "indent_tab.txt"
        # File uses tab indentation
        path.write_bytes(b"def foo():\n\treturn 42\n")
        
        # Match with space indentation (should fail without flag)
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "    return 42",  # 4 spaces instead of tab
            "--new",
            "    return 43",
            expect=2,
        )
        self.assertIn("not found", result.stderr)
        
        # Match with space indentation (should succeed with flag)
        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "    return 42",  # 4 spaces instead of tab
            "--new",
            "    return 43",
            "--expected-count",
            "1",
            "--ignore-indent",
        )
        
        # Should have replaced, but kept original indentation (tab)
        self.assertEqual(path.read_bytes(), b"def foo():\n\treturn 43\n")

    def test_ignore_indent_space_vs_tab(self):
        """Test --ignore-indent allows matching space-indented text with tab-indented pattern."""
        path = self.tmpdir / "indent_space.txt"
        # File uses space indentation
        path.write_bytes(b"def foo():\n    return 42\n")
        
        # Match with tab indentation (should succeed with flag)
        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "\treturn 42",  # tab instead of spaces
            "--new",
            "\treturn 43",
            "--expected-count",
            "1",
            "--ignore-indent",
        )
        
        # Should have replaced, but kept original indentation (spaces)
        self.assertEqual(path.read_bytes(), b"def foo():\n    return 43\n")

    def test_ignore_eol_crlf_vs_lf(self):
        """Test --ignore-eol allows matching CRLF text with LF pattern."""
        path = self.tmpdir / "eol_crlf.txt"
        # File uses CRLF
        path.write_bytes(b"line1\r\nline2\r\n")
        
        # Match with LF (should fail without flag)
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "line1\nline2",
            "--new",
            "new1\nnew2",
            expect=2,
        )
        self.assertIn("not found", result.stderr)
        
        # Match with LF (should succeed with flag)
        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "line1\nline2",
            "--new",
            "new1\nnew2",
            "--expected-count",
            "1",
            "--ignore-eol",
        )
        
        # Should have replaced, but kept original line endings (CRLF)
        self.assertEqual(path.read_bytes(), b"new1\r\nnew2\r\n")

    def test_ignore_eol_lf_vs_crlf(self):
        """Test --ignore-eol allows matching LF text with CRLF pattern."""
        path = self.tmpdir / "eol_lf.txt"
        # File uses LF
        path.write_bytes(b"line1\nline2\n")
        
        # Match with CRLF (should succeed with flag)
        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "line1\r\nline2",
            "--new",
            "new1\r\nnew2",
            "--expected-count",
            "1",
            "--ignore-eol",
        )
        
        # Should have replaced, but kept original line endings (LF)
        self.assertEqual(path.read_bytes(), b"new1\nnew2\n")

    def test_normalize_whitespace_multiple_vs_single(self):
        """Test --normalize-whitespace treats multiple spaces as single space."""
        path = self.tmpdir / "whitespace.txt"
        # File has multiple spaces
        path.write_bytes(b"foo    bar\n")
        
        # Match with single space (should fail without flag)
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "foo bar",
            "--new",
            "baz qux",
            expect=2,
        )
        self.assertIn("not found", result.stderr)
        
        # Match with single space (should succeed with flag)
        # Use replacement that matches original whitespace pattern
        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "foo bar",
            "--new",
            "baz    qux",  # Keep original whitespace pattern
            "--expected-count",
            "1",
            "--normalize-whitespace",
        )
        
        # Should have replaced with the provided new text
        self.assertEqual(path.read_bytes(), b"baz    qux\n")

    def test_normalize_whitespace_tabs_and_spaces(self):
        """Test --normalize-whitespace treats tabs and spaces as equivalent."""
        path = self.tmpdir / "whitespace_mixed.txt"
        # File has tabs and spaces mixed
        path.write_bytes(b"foo\t \tbar\n")
        
        # Match with single space (should succeed with flag)
        # Use replacement that matches original whitespace pattern
        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "foo bar",
            "--new",
            "baz\t \tqux",  # Keep original whitespace pattern
            "--expected-count",
            "1",
            "--normalize-whitespace",
        )
        
        # Should have replaced with the provided new text
        self.assertEqual(path.read_bytes(), b"baz\t \tqux\n")

    def test_combined_flags(self):
        """Test combination of --ignore-indent, --ignore-eol, --normalize-whitespace."""
        path = self.tmpdir / "combined.txt"
        # File has tabs, CRLF, and multiple spaces
        path.write_bytes(b"def foo():\r\n\treturn    42\r\n")
        
        # Match with spaces, LF, and single space (should succeed with all flags)
        # Use replacement that matches original formatting
        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "def foo():\n    return 42",
            "--new",
            "def bar():\n\treturn    43",  # Keep original formatting (tab + multiple spaces)
            "--expected-count",
            "1",
            "--ignore-indent",
            "--ignore-eol",
            "--normalize-whitespace",
        )
        
        # Should have replaced with the provided new text
        self.assertEqual(path.read_bytes(), b"def bar():\r\n\treturn    43\r\n")

    def test_replacement_not_affected(self):
        """Test that whitespace flags don't affect replacement text."""
        path = self.tmpdir / "replacement.txt"
        # File has tabs
        path.write_bytes(b"\tfoo\n")
        
        # Match with spaces, replace with different indentation
        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "    foo",
            "--new",
            "        bar",  # 8 spaces
            "--expected-count",
            "1",
            "--ignore-indent",
        )
        
        # Replacement should be inserted as-is (8 spaces), not converted to tabs
        # But the original line's indentation (tab) should be preserved
        # Actually, the replacement replaces the entire matched text
        self.assertEqual(path.read_bytes(), b"\tbar\n")  # Original tab preserved, but "foo" -> "bar"

    def test_ignore_indent_multiline(self):
        """Test --ignore-indent with multiline pattern."""
        path = self.tmpdir / "multiline_indent.txt"
        # File has mixed indentation
        path.write_bytes(b"if (x) {\n\t\tdoSomething();\n\t}\n")
        
        # Match with different indentation
        # Use replacement that matches original indentation pattern
        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "if (x) {\n        doSomething();\n    }",
            "--new",
            "if (y) {\n\t\tdoSomething();\n\t}",  # Keep original indentation
            "--expected-count",
            "1",
            "--ignore-indent",
        )
        
        # Should have replaced with the provided new text
        self.assertEqual(path.read_bytes(), b"if (y) {\n\t\tdoSomething();\n\t}\n")

    def test_ignore_indent_deep_multiline_replaces_all_matches(self):
        path = self.tmpdir / "deep_multiline_indent.txt"
        old = "\n".join(f"t{index}" for index in range(9))
        shallow = "\n".join(f"    t{index}" for index in range(9))
        deep = "\n".join(f"{' ' * 24}t{index}" for index in range(9))
        path.write_bytes(
            f"head\n{shallow}\nmid\n{deep}\ntail\n".encode()
        )

        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            old,
            "--new",
            "X",
            "--expected-count",
            "2",
            "--ignore-indent",
        )

        self.assertEqual(
            path.read_bytes(),
            f"head\n    X\nmid\n{' ' * 24}X\ntail\n".encode(),
        )

    def test_ignore_indent_first_deep_multiline_is_not_silent(self):
        path = self.tmpdir / "first_deep_multiline_indent.txt"
        old = "\n".join("foo();" for _ in range(10))
        indented = "\n".join(f"{' ' * 16}foo();" for _ in range(10))
        path.write_bytes(f"{indented}\n".encode())

        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            old,
            "--new",
            "BAR();",
            "--first",
            "--ignore-indent",
        )

        self.assertEqual(path.read_bytes(), f"{' ' * 16}BAR();\n".encode())

    def test_whitespace_only_old_does_not_hang_normalized_matching(self):
        for flag in ("--ignore-indent", "--auto-match"):
            with self.subTest(flag=flag):
                path = self.tmpdir / f"whitespace_only_{flag[2:]}.txt"
                path.write_bytes(b"abc\ndef\n")
                result = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPT),
                        "edit",
                        "--file",
                        str(path),
                        "--old",
                        " \t",
                        "--new",
                        "X",
                        flag,
                        "--json",
                    ],
                    text=True,
                    capture_output=True,
                    encoding="utf-8",
                    timeout=5,
                )
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 2, output)
                self.assertIn("empty after normalization", output)
                self.assertEqual(path.read_bytes(), b"abc\ndef\n")

    def test_whitespace_flags_only_affect_edit(self):
        """Test that whitespace flags only affect edit command, not other commands."""
        path = self.tmpdir / "other_command.txt"
        path.write_bytes(b"\tfoo\nbar\n")
        
        # insert should work normally (not affected by --ignore-indent)
        self.run_tool(
            "insert",
            "--file",
            path,
            "--line",
            "1",
            "--text",
            "new line",
            "--ignore-indent",  # Should be ignored for insert
        )
        
        # Should insert at beginning
        self.assertEqual(path.read_bytes(), b"new line\n\tfoo\nbar\n")

    def test_whitespace_flags_with_regex_not_affected(self):
        """Test that whitespace flags don't affect regex command."""
        path = self.tmpdir / "regex_not_affected.txt"
        path.write_bytes(b"\tfoo\n")
        
        # regex should work normally (not affected by --ignore-indent)
        self.run_tool(
            "regex",
            "--file",
            path,
            "--pattern",
            r"\s+foo",
            "--replacement",
            "bar",
            "--expected-count",
            "1",
            "--ignore-indent",  # Should be ignored for regex
        )
        
        # Should replace whitespace+foo with bar
        self.assertEqual(path.read_bytes(), b"bar\n")

    def test_whitespace_flags_with_expected_count(self):
        """Test that whitespace flags work correctly with --expected-count."""
        path = self.tmpdir / "expected_count.txt"
        # File has 3 occurrences with different indentation
        path.write_bytes(b"\tfoo\n    foo\n\t\tfoo\n")
        
        # Should find all 3 with --ignore-indent
        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "foo",
            "--new",
            "bar",
            "--expected-count",
            "3",
            "--ignore-indent",
        )
        
        # All should be replaced
        self.assertEqual(path.read_bytes(), b"\tbar\n    bar\n\t\tbar\n")

    def test_whitespace_flags_with_first(self):
        """Test that whitespace flags work correctly with --first."""
        path = self.tmpdir / "first_flag.txt"
        # File has 2 occurrences with different indentation
        path.write_bytes(b"\tfoo\n    foo\n")
        
        # Should replace only first with --first
        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "foo",
            "--new",
            "bar",
            "--first",
            "--ignore-indent",
        )
        
        # Only first should be replaced
        self.assertEqual(path.read_bytes(), b"\tbar\n    foo\n")

    # =========================================================================
    # stat command tests
    # =========================================================================

    def test_stat_basic_output(self):
        """Test stat command produces concise output."""
        path = self.tmpdir / "stat_basic.txt"
        path.write_bytes(b"line1\nline2\nline3\n")
        
        result = self.run_tool("stat", "--file", path)
        
        # Should have concise output format
        self.assertIn("Encoding: UTF-8", result.stdout)
        self.assertIn("Line endings: LF", result.stdout)
        self.assertIn("Size:", result.stdout)
        self.assertIn("Lines: 3", result.stdout)

    def test_stat_json_output(self):
        """Test stat command with --json produces machine-readable output."""
        path = self.tmpdir / "stat_json.txt"
        path.write_bytes(b"alpha\r\nbeta\r\n")

        result = self.run_tool("stat", "--file", path, "--json")
        payload = json.loads(result.stdout)

        # Core fields
        self.assertEqual(payload["encoding"], "utf-8")
        self.assertEqual(payload["lineEnding"], "crlf")
        self.assertEqual(payload["sizeBytes"], 13)  # "alpha\r\nbeta\r\n" = 13 bytes
        self.assertEqual(payload["lineCount"], 2)
        self.assertEqual(payload["command"], "stat")

        # Edit Guard fields
        self.assertIn("editMode", payload)
        self.assertIn("editStrategy", payload)
        self.assertIn("why", payload)
        self.assertIn("hasBom", payload)
        self.assertIn("mixedLineEndings", payload)

        # Current host edit tools preserve pure CRLF.
        self.assertEqual(payload["editMode"], "builtin")
        self.assertEqual(payload["editStrategy"], "edit-tool")
        self.assertNotIn("crlf", payload["why"])

        # Should NOT have detailed inspect-only fields
        self.assertNotIn("lineEndingCounts", payload)
        self.assertNotIn("permissionsOctal", payload)

    def test_auto_detects_big5_shift_jis_and_euc_kr(self):
        samples = (
            ("big5", "中文測試"),
            ("shift-jis", "日本語テスト"),
            ("euc-kr", "한국어테스트"),
        )
        for encoding, text in samples:
            with self.subTest(encoding=encoding):
                path = self.tmpdir / f"auto-{encoding}.txt"
                path.write_bytes((text + "\r\n").encode(encoding))
                result = self.run_tool(
                    "stat", "--file", path, "--read", "--json"
                )
                payload = json.loads(result.stdout)
                self.assertEqual(payload["encoding"], encoding)
                self.assertEqual(payload["content"], text + "\r\n")

    def test_encoding_error_includes_suggested_encodings(self):
        path = self.tmpdir / "legacy-cp1252.txt"
        path.write_bytes(b"caf\xe9\r\n")
        result = self.run_tool(
            "stat", "--file", path, "--json", expect=2
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "encoding_error")
        self.assertEqual(
            payload["suggestedEncodings"], ["latin-1", "cp1252"]
        )
        self.assertEqual(
            payload["recommendedAction"]["type"], "specify_input_encoding"
        )

    def test_ambiguous_legacy_bytes_fail_closed(self):
        path = self.tmpdir / "ambiguous-legacy.bin"
        path.write_bytes(b"\xa1\xa1")
        result = self.run_tool(
            "stat", "--file", path, "--json", expect=2
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "encoding_error")
        self.assertIn("gbk", payload["suggestedEncodings"])
        self.assertIn("big5", payload["suggestedEncodings"])
        self.assertIn("latin-1", payload["suggestedEncodings"])

    def test_stat_cli_read_supports_custom_limits(self):
        path = self.tmpdir / "stat-read.txt"
        text = "".join(f"row{index:04d}\n" for index in range(600))
        path.write_bytes(text.encode("utf-8"))
        result = self.run_tool(
            "stat", "--file", path, "--read",
            "--start-line", 1, "--end-line", 600,
            "--max-lines", 600, "--max-chars", 10_000, "--json",
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["content"], text)
        self.assertEqual(payload["readWindow"]["endLine"], 600)
        self.assertNotIn("nextStartLine", payload["readWindow"])

    def test_stat_utf8_bom_file(self):
        """Test stat command with UTF-8 BOM file."""
        path = self.tmpdir / "stat_bom.txt"
        path.write_bytes(codecs.BOM_UTF8 + b"content\n")
        
        result = self.run_tool("stat", "--file", path)
        
        # Should show UTF-8-BOM encoding
        self.assertIn("Encoding: UTF-8-BOM", result.stdout)

        read_result = self.run_tool(
            "stat", "--file", path, "--read", "--json"
        )
        payload = json.loads(read_result.stdout)
        self.assertEqual(payload["content"], "content\n")
        self.assertEqual(payload["editMode"], "builtin")
        self.assertEqual(payload["editStrategy"], "edit-tool")

    def test_stat_gbk_file(self):
        """Test stat command with GBK encoded file."""
        path = self.tmpdir / "stat_gbk.txt"
        # GBK encoded Chinese text
        path.write_bytes(bytes.fromhex("c4 e3 ba c3 0d 0a"))
        
        result = self.run_tool("stat", "--file", path, "--encoding", "gbk", "--json")
        payload = json.loads(result.stdout)
        
        self.assertEqual(payload["encoding"], "gbk")
        self.assertEqual(payload["lineEnding"], "crlf")

    def test_gbk_conflict_markers_mixed_encoding_roundtrip(self):
        path = self.tmpdir / "mixed_conflict.cpp"
        branch_line = ">>>>>>> 填充可编辑-圆弧面融合\r\n".encode("utf-8")
        original = (
            "中文\r\n".encode("gbk")
            + b"<<<<<<< HEAD\r\nold\r\n=======\r\nnew\r\n"
            + branch_line
            + "中文\r\n".encode("gbk")
        )
        path.write_bytes(original)

        stat_result = self.run_tool("stat", "--file", path, "--json")
        stat_payload = json.loads(stat_result.stdout)
        self.assertEqual(stat_payload["encoding"], "gbk")
        self.assertTrue(stat_payload["mixedEncoding"])
        self.assertIn("mixed_encoding", stat_payload["why"])

        edit_result = self.run_tool(
            "edit", "--file", path,
            "--old", "中文", "--new", "内容",
            "--expected-count", "2", "--json",
        )
        edit_payload = json.loads(edit_result.stdout)
        self.assertTrue(edit_payload["written"])
        self.assertTrue(edit_payload["mixedEncoding"])
        expected = (
            "内容\r\n".encode("gbk")
            + b"<<<<<<< HEAD\r\nold\r\n=======\r\nnew\r\n"
            + branch_line
            + "内容\r\n".encode("gbk")
        )
        self.assertEqual(path.read_bytes(), expected)

        remove_result = self.run_tool(
            "regex", "--file", path,
            "--pattern", r"(?m)^(?:<<<<<<<|=======|>>>>>>>).*(?:\r\n|\r|\n)?",
            "--replacement", "", "--expected-count", "3", "--json",
        )
        remove_payload = json.loads(remove_result.stdout)
        self.assertTrue(remove_payload["written"])
        self.assertEqual(
            path.read_bytes(),
            "内容\r\nold\r\nnew\r\n内容\r\n".encode("gbk"),
        )

    def test_mixed_encoding_without_complete_conflict_markers_still_fails(self):
        m = self._import_safe_edit()
        data = (
            "中文\n".encode("gbk")
            + ">>>>>>> 填充可编辑-圆弧面融合\n".encode("utf-8")
        )
        with self.assertRaises(m.SafeEditError) as ctx:
            m.detect_and_decode(data, "auto")
        message = str(ctx.exception)
        self.assertIn("inputEncoding", message)
        self.assertIn("latin-1", message)

    def test_stat_empty_file(self):
        """Test stat command with empty file."""
        path = self.tmpdir / "stat_empty.txt"
        path.write_bytes(b"")
        
        result = self.run_tool("stat", "--file", path, "--json")
        payload = json.loads(result.stdout)
        
        self.assertEqual(payload["lineCount"], 0)
        self.assertEqual(payload["sizeBytes"], 0)
        self.assertEqual(payload["encoding"], "utf-8")
        self.assertEqual(payload["lineEnding"], "lf")

    def test_stat_large_file_size_format(self):
        """Test stat command formats size correctly for larger files."""
        path = self.tmpdir / "stat_large.txt"
        # Create a file larger than 1 KB
        content = "line\n" * 300  # 300 lines, ~1500 bytes
        path.write_bytes(content.encode("utf-8"))
        
        result = self.run_tool("stat", "--file", path)
        
        # Size should be shown in KB
        self.assertIn("KB", result.stdout)
        self.assertIn("Lines: 300", result.stdout)

    def test_stat_small_file_size_format(self):
        """Test stat command formats size correctly for small files."""
        path = self.tmpdir / "stat_small.txt"
        path.write_bytes(b"tiny")
        
        result = self.run_tool("stat", "--file", path)
        
        # Size should be shown in bytes (less than 1 KB)
        self.assertIn("bytes", result.stdout)
        self.assertNotIn("KB", result.stdout)

    def test_stat_vs_inspect_difference(self):
        """Test that stat output is more concise than inspect."""
        path = self.tmpdir / "compare.txt"
        path.write_bytes(b"line1\r\nline2\n")
        
        # Get stat output
        stat_result = self.run_tool("stat", "--file", path)
        stat_lines = stat_result.stdout.strip().split("\n")
        
        # Get inspect output
        inspect_result = self.run_tool("inspect", "--file", path)
        
        # stat should have exactly 4 lines (Encoding, Line endings, Size, Lines)
        self.assertEqual(len(stat_lines), 4)
        
        # stat output should be more concise (shorter total length)
        self.assertLess(len(stat_result.stdout), len(inspect_result.stdout))
        
        # stat should not contain detailed info like inspect
        self.assertNotIn("mixedLineEndings", stat_result.stdout)
        self.assertNotIn("hasNul", stat_result.stdout)
        self.assertNotIn("permissionsOctal", stat_result.stdout)

    def test_stat_preserves_encoding_detection(self):
        """Test that stat uses same encoding detection as inspect."""
        path = self.tmpdir / "stat_detect.txt"
        path.write_bytes(codecs.BOM_UTF8 + b"test\r\n")
        
        # Both should detect UTF-8-BOM
        stat_result = self.run_tool("stat", "--file", path, "--json")
        inspect_result = self.run_tool("inspect", "--file", path, "--json")
        
        stat_payload = json.loads(stat_result.stdout)
        inspect_payload = json.loads(inspect_result.stdout)
        
        self.assertEqual(stat_payload["encoding"], inspect_payload["encoding"])
        self.assertEqual(stat_payload["lineEnding"], inspect_payload["lineEnding"])


    # =========================================================================
    # Structured JSON error output tests
    # =========================================================================

    def test_json_error_output_on_match_not_found(self):
        """Test --json emits structured error when match not found."""
        path = self.tmpdir / "json_err.txt"
        path.write_bytes(b"alpha\nbeta\ngamma\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "nonexistent", "--new", "bar",
            "--json", expect=2,
        )
        
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["type"], "match_not_found")
        self.assertIn("not found", payload["error"]["message"])

    def test_json_error_has_retry_strategy(self):
        """Test --json error includes retryStrategy for match_not_found."""
        path = self.tmpdir / "json_sugg.txt"
        path.write_bytes(b"alpha\nbeta\ngamma\n")

        result = self.run_tool(
            "edit", "--file", path,
            "--old", "nonexistent", "--new", "bar",
            "--json", expect=2,
        )

        payload = json.loads(result.stdout)
        self.assertIn("failureClass", payload)
        self.assertIn("rootCause", payload)

    def test_json_error_has_closest_match(self):
        """Test --json error includes closestMatch when pattern is close."""
        path = self.tmpdir / "json_nearby.txt"
        path.write_bytes(b"def foo():\n    return 42\n")

        result = self.run_tool(
            "edit", "--file", path,
            "--old", "return 43", "--new", "return 44",
            "--json", expect=2,
        )

        payload = json.loads(result.stdout)
        self.assertIn("closestMatch", payload)
        closest = payload["closestMatch"]
        self.assertIn("line", closest)
        self.assertIn("similarity", closest)

    # =========================================================================
    # Structured error recovery tests
    # =========================================================================

    def test_error_recovery_indentation_difference(self):
        """Test indentation_difference is diagnosed and --ignore-indent is recommended."""
        path = self.tmpdir / "indent_diff.txt"
        # File uses 4 spaces
        path.write_bytes(b"def foo():\n    print('hello')\n")

        # Try to match with tabs
        old_path = self.tmpdir / "old_tabs.txt"
        old_path.write_bytes(b"def foo():\n\tprint('hello')\n")

        result = self.run_tool(
            "edit", "--file", path,
            "--old-file", old_path, "--new", "bar",
            "--json", expect=2,
        )

        payload = json.loads(result.stdout)
        self.assertEqual(payload["failureClass"], "RETRYABLE")
        self.assertEqual(payload["rootCause"], "indentation_difference")
        self.assertEqual(payload["recommendedAction"]["type"], "retry")
        self.assertIn("--ignore-indent", payload["retryStrategy"]["flags"])

        # Verify retry with suggested flag works
        result2 = self.run_tool(
            "edit", "--file", path,
            "--old-file", old_path, "--new", "def bar():\n    print('world')\n",
            "--ignore-indent", "--json",
        )
        payload2 = json.loads(result2.stdout)
        self.assertTrue(payload2["ok"])
        self.assertEqual(payload2["changed"], 1)

    def test_error_recovery_indent_location_without_whitespace_span(self):
        """Indent-only diagnostics report the real line without a regex span."""
        module = self._import_safe_edit()

        payload = module.analyze_match_failure(
            "    foo",
            "foo\nbar\nbaz\n",
        )

        self.assertEqual(payload["rootCause"], "indentation_difference")
        self.assertEqual(payload["closestMatch"]["line"], 1)

    def test_error_recovery_line_ending_difference(self):
        """Test line_ending_difference is diagnosed and --ignore-eol is recommended."""
        path = self.tmpdir / "eol_diff.txt"
        # File uses CRLF
        path.write_bytes(b"def foo():\r\n    print('hello')\r\n")

        # Try to match with LF
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "def foo():\n    print('hello')", "--new", "bar",
            "--json", expect=2,
        )

        payload = json.loads(result.stdout)
        self.assertEqual(payload["failureClass"], "RETRYABLE")
        self.assertEqual(payload["rootCause"], "line_ending_difference")
        self.assertEqual(payload["recommendedAction"]["type"], "retry")
        self.assertIn("--ignore-eol", payload["retryStrategy"]["flags"])
        self.assertEqual(
            payload["retryStrategy"]["argumentsPatch"],
            {"autoEolMatch": True},
        )

    def test_error_recovery_logical_line_wrap_is_retryable(self):
        """Prose reflow should recommend structured autoMatch recovery."""
        path = self.tmpdir / "logical_wrap.txt"
        path.write_bytes(b"alpha\nbeta\n")

        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "alpha beta",
            "--new",
            "done",
            "--json",
            expect=2,
        )

        payload = json.loads(result.stdout)
        self.assertEqual(payload["failureClass"], "RETRYABLE")
        self.assertEqual(payload["rootCause"], "whitespace_difference")
        self.assertEqual(
            payload["retryStrategy"]["argumentsPatch"],
            {"autoMatch": True},
        )

    def test_context_failure_reports_context_without_false_eol_diagnosis(self):
        """A single-line target in a CRLF file is not itself an EOL mismatch."""
        path = self.tmpdir / "context_diagnostic.txt"
        path.write_bytes(b"header\r\ntarget\r\n")

        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "target",
            "--new",
            "done",
            "--context-before",
            "missing\ncontext",
            "--json",
            expect=2,
        )

        payload = json.loads(result.stdout)
        self.assertEqual(payload["failureStage"], "context_filter")
        self.assertEqual(payload["contextField"], "context_before")
        self.assertEqual(payload["matchesBeforeContext"], 1)
        self.assertEqual(payload["matchesAfterContext"], 0)
        self.assertEqual(payload["rootCause"], "context_mismatch")
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(
            payload["recommendedAction"]["type"],
            "re_read_candidate_window",
        )
        self.assertNotEqual(
            payload["rootCause"],
            "line_ending_difference",
        )

    def test_error_recovery_content_not_found(self):
        """Test content_not_found recommends re-reading instead of ask_user."""
        path = self.tmpdir / "not_found.txt"
        path.write_bytes(b"alpha\nbeta\ngamma\n")

        result = self.run_tool(
            "edit", "--file", path,
            "--old", "nonexistent_pattern_xyz", "--new", "bar",
            "--json", expect=2,
        )

        payload = json.loads(result.stdout)
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(payload["rootCause"], "content_not_found")
        self.assertEqual(payload["recommendedAction"]["type"], "re_read_file")
        self.assertNotIn("retryStrategy", payload)

    def test_error_recovery_empty_file_match_not_found(self):
        path = self.tmpdir / "empty_file.txt"
        path.write_bytes(b"")
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "nonexistent_on_empty", "--new", "x",
            "--json", expect=2,
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "match_not_found")
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(payload["rootCause"], "content_not_found")
        self.assertEqual(payload["failureReason"], "content_not_found")
        self.assertEqual(payload["recommendedAction"]["type"], "re_read_file")
        self.assertNotIn("retryStrategy", payload)
        self.assertFalse(payload["written"])

    def _session_fence_fixture(self):
        fence = "   ```"
        text = (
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
        return text, old_bad, fence

    def test_missing_fence_not_diagnosed_as_indentation_retry(self):
        module = self._import_safe_edit()
        text, old_bad, fence = self._session_fence_fixture()

        for _label, ii, ie, nw in module._AUTO_MATCH_PIPELINE:
            norm_old = module.normalize_for_match(
                old_bad, ignore_indent=ii, ignore_eol=ie, normalize_whitespace=nw
            )
            norm_text = module.normalize_for_match(
                text, ignore_indent=ii, ignore_eol=ie, normalize_whitespace=nw
            )
            self.assertNotIn(norm_old, norm_text)

        analysis = module.analyze_match_failure(old_bad, text, "match_not_found")
        self.assertEqual(analysis["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(analysis["rootCause"], "content_not_found")
        self.assertEqual(analysis["recommendedAction"]["type"], "re_read_file")
        self.assertIsNone(analysis["retryStrategy"])
        self.assertLess(analysis["closestMatch"]["similarity"], module.SIMILAR_CONTENT_THRESHOLD)
        fragment = analysis["closestMatch"].get("fragment")
        self.assertIsNotNone(fragment)
        self.assertIn(fragment, text)
        self.assertIn(fence, fragment)

        path = self.tmpdir / "agents_md_repro.txt"
        path.write_bytes(text.encode("utf-8"))
        old_path = self.tmpdir / "agents_md_old.txt"
        old_path.write_bytes(old_bad.encode("utf-8"))

        result = self.run_tool(
            "edit", "--file", path,
            "--old-file", old_path, "--new", "replacement",
            "--expected-count", "1", "--json", expect=2,
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(payload["rootCause"], "content_not_found")
        self.assertEqual(payload["recommendedAction"]["type"], "re_read_file")
        self.assertNotIn("retryStrategy", payload)
        closest = payload["closestMatch"]
        self.assertIn(closest["fragment"], text)
        self.assertIn(fence, closest["fragment"])
        self.assertFalse(payload["written"])
        self.assertEqual(path.read_bytes(), text.encode("utf-8"))

        source_line = next(
            line for line in closest["fragment"].splitlines()
            if '"DFC_ACADSDK_SOURCE_DIR"' in line
        )
        self.assertIn(source_line, text)
        updated = self.run_tool(
            "edit", "--file", path,
            "--old", source_line,
            "--new", source_line.replace("<本机 AcadSDK 路径>", "<已更新路径>"),
            "--expected-count", "1", "--json",
        )
        self.assertTrue(json.loads(updated.stdout)["ok"])

    def test_retry_strategy_only_when_relaxation_matches(self):
        module = self._import_safe_edit()
        fence_text, missing_fence_old, _fence = self._session_fence_fixture()
        cases = [
            (
                "indent_only",
                "def foo():\n\treturn 1",
                "def foo():\n    return 1\n",
                "indentation_difference",
            ),
            (
                "line_wrap",
                "alpha beta",
                "alpha\nbeta\n",
                "whitespace_difference",
            ),
            (
                "eol_only",
                "alpha\r\nbeta",
                "alpha\nbeta\n",
                "line_ending_difference",
            ),
            (
                "missing_fence",
                missing_fence_old,
                fence_text,
                None,
            ),
            (
                "extra_line_in_old",
                "alpha\nEXTRA LINE\nbeta",
                "alpha\nbeta\n",
                None,
            ),
            (
                "whitespace_only_missing",
                "    ",
                "a\nb\n",
                None,
            ),
            (
                "eol_only_target_missing",
                "\r\n",
                "a\nb\n",
                None,
            ),
        ]
        for label, old, text, expected_cause in cases:
            with self.subTest(case=label):
                self.assertNotIn(old, text)
                analysis = module.analyze_match_failure(old, text, "match_not_found")
                if expected_cause is not None:
                    self.assertEqual(analysis["failureClass"], "RETRYABLE")
                    self.assertEqual(analysis["rootCause"], expected_cause)
                    self.assertEqual(analysis["recommendedAction"]["type"], "retry")
                else:
                    self.assertNotEqual(analysis["failureClass"], "RETRYABLE")
                    self.assertEqual(analysis["failureClass"], "RE_READ_REQUIRED")
                    self.assertEqual(analysis["recommendedAction"]["type"], "re_read_file")

                patch = (analysis.get("retryStrategy") or {}).get("argumentsPatch")
                if analysis["failureClass"] == "RETRYABLE":
                    self.assertIsNotNone(patch)
                    op = {"op": "edit", "old": old, "new": "REPLACED_SENTINEL", "expected_count": 1}
                    if patch.get("autoMatch"):
                        _out, changed, _strategy = module.apply_literal_edit_cascade(
                            text, op, "\n"
                        )
                        self.assertGreaterEqual(changed, 1)
                    elif patch.get("autoEolMatch"):
                        _out, changed, _strategy = module.apply_literal_edit(
                            text, op, "\n", ignore_eol=True
                        )
                        self.assertGreaterEqual(changed, 1)
                    else:
                        self.fail(f"unexpected retryStrategy patch: {patch}")
                else:
                    self.assertIsNone(analysis["retryStrategy"])

    def test_retry_patch_ground_truth_with_context_count_and_op_kind(self):
        module = self._import_safe_edit()

        def analyze(text, op):
            try:
                module.apply_operations(text, [dict(op)], "\n")
            except module.SafeEditError as exc:
                return module.build_error_payload(
                    exc, file_path="unit.txt", command="transaction", text=text
                )
            self.fail(f"expected match failure for {op}")

        context_text = "START\n    foo\n    bar\nEND\n"
        context_op = {
            "op": "edit", "old": "START\n\tfoo", "new": "X",
            "expected_count": 1, "context_after": "END",
        }
        context_payload = analyze(context_text, context_op)
        self.assertEqual(context_payload["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(context_payload["recommendedAction"]["type"], "re_read_file")
        self.assertNotIn("retryStrategy", context_payload)

        multi_text = "def a():\n    return 1\n\ndef b():\n  return 1\n"
        multi_op = {
            "op": "edit", "old": "\treturn 1", "new": "X",
            "expected_count": 1,
        }
        multi_payload = analyze(multi_text, multi_op)
        self.assertEqual(multi_payload["failureClass"], "RE_READ_REQUIRED")
        self.assertNotIn("retryStrategy", multi_payload)

        regex_text = "a   b\n"
        regex_op = {
            "op": "regex", "pattern": "a b", "replacement": "ab",
            "expected_count": 1,
        }
        regex_payload = analyze(regex_text, regex_op)
        self.assertEqual(regex_payload["failureClass"], "RE_READ_REQUIRED")
        self.assertNotIn("retryStrategy", regex_payload)

        clean_text = "def foo():\n    return 1\n"
        clean_op = {
            "op": "edit", "old": "def foo():\n\treturn 1",
            "new": "def foo():\n    return 2", "expected_count": 1,
        }
        clean_payload = analyze(clean_text, clean_op)
        self.assertEqual(clean_payload["failureClass"], "RETRYABLE")
        self.assertEqual(
            clean_payload["retryStrategy"]["argumentsPatch"], {"autoMatch": True}
        )

    def test_batch_global_context_fallback_ground_truth_for_retry_patch(self):
        negative_cases = [
            (
                "--context-before",
                "OTHER\n    foo\nEND\nCTX\nplain\n",
                "CTX",
            ),
            (
                "--context-after",
                "plain\nCTX\nEND\n    foo\nOTHER\n",
                "CTX",
            ),
        ]
        for flag, text, ctx in negative_cases:
            with self.subTest(flag=flag):
                path = self.tmpdir / ("neg" + flag + ".txt")
                raw = text.encode("utf-8")
                path.write_bytes(raw)
                ops_json = json.dumps([
                    {"op": "edit", "old": "\tfoo", "new": "BAR", "expected_count": 1}
                ])
                result = self.run_tool(
                    "batch", "--file", path, "--ops", ops_json,
                    flag, ctx, "--json", expect=2,
                )
                payload = json.loads(result.stdout)
                self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
                self.assertNotIn("retryStrategy", payload)
                self.assertEqual(path.read_bytes(), raw)
                self.run_tool(
                    "batch", "--file", path, "--ops", ops_json,
                    flag, ctx, "--auto-match", "--json", expect=2,
                )

        positive_cases = [
            ("--context-before", "CTX\n    foo\nEND\n", "CTX", b"CTX\n    BAR\nEND\n"),
            ("--context-after", "    foo\nEND\n", "END", b"    BAR\nEND\n"),
        ]
        for flag, text, ctx, expected_bytes in positive_cases:
            with self.subTest(positive=flag):
                path = self.tmpdir / ("pos" + flag + ".txt")
                path.write_bytes(text.encode("utf-8"))
                ops_json = json.dumps([
                    {"op": "edit", "old": "\tfoo", "new": "BAR", "expected_count": 1}
                ])
                result = self.run_tool(
                    "batch", "--file", path, "--ops", ops_json,
                    flag, ctx, "--json", expect=2,
                )
                payload = json.loads(result.stdout)
                self.assertEqual(payload["failureClass"], "RETRYABLE")
                self.assertEqual(
                    payload["retryStrategy"]["argumentsPatch"], {"autoMatch": True}
                )
                self.run_tool(
                    "batch", "--file", path, "--ops", ops_json,
                    flag, ctx, "--auto-match", expect=0,
                )
                self.assertEqual(path.read_bytes(), expected_bytes)

        override_path = self.tmpdir / "override_ctx.txt"
        override_path.write_bytes(b"LOCAL_CTX\n    foo\nEND\nGLOBAL_CTX\n")
        override_ops = json.dumps([
            {
                "op": "edit", "old": "\tfoo", "new": "BAR",
                "expected_count": 1, "context_before": "LOCAL_CTX",
            }
        ])
        override_result = self.run_tool(
            "batch", "--file", override_path, "--ops", override_ops,
            "--context-before", "GLOBAL_CTX", "--json", expect=2,
        )
        override_payload = json.loads(override_result.stdout)
        self.assertEqual(override_payload["failureClass"], "RETRYABLE")
        self.assertEqual(
            override_payload["retryStrategy"]["argumentsPatch"], {"autoMatch": True}
        )

    def test_default_context_fallback_preserved_for_error_payload(self):
        module = self._import_safe_edit()
        text = "OTHER\n    foo\nEND\nCTX\nplain\n"
        op = {"op": "edit", "old": "\tfoo", "new": "BAR", "expected_count": 1}
        exc = None
        try:
            module.apply_operations(text, [dict(op)], "\n", context_before="CTX")
        except module.SafeEditError as caught:
            exc = caught
        self.assertIsNotNone(exc)
        setattr(exc, "_diagnostic_default_context_before", "CTX")
        setattr(exc, "_diagnostic_default_context_after", None)
        payload = module.build_error_payload(
            exc, file_path="unit.txt", command="batch", text=text
        )
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertNotIn("retryStrategy", payload)

        cause = module.SafeEditError("cause")
        setattr(cause, "_diagnostic_default_context_before", "CTX")
        setattr(cause, "_diagnostic_default_context_after", "AFTER")
        try:
            module._fail_preserving_diagnostics("wrapped", cause)
        except module.SafeEditError as wrapped:
            self.assertEqual(
                getattr(wrapped, "_diagnostic_default_context_before", None), "CTX"
            )
            self.assertEqual(
                getattr(wrapped, "_diagnostic_default_context_after", None), "AFTER"
            )
        else:
            self.fail("expected wrapped SafeEditError")

    def test_retry_not_recommended_after_auto_match_exhausted(self):
        module = self._import_safe_edit()
        direct = module.analyze_match_failure(
            "    foo", "foo\nbar\n", "match_not_found",
            auto_match_exhausted=True,
        )
        self.assertEqual(direct["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(direct["recommendedAction"]["type"], "re_read_file")
        self.assertIsNone(direct["retryStrategy"])

        text = "START\n    foo\n    bar\nEND\n"
        op = {
            "op": "edit", "old": "START\n\tfoo", "new": "X",
            "expected_count": 1, "context_after": "END",
        }
        try:
            module.apply_operations(text, [op], "\n", auto_match=True)
        except module.SafeEditError as exc:
            self.assertTrue(getattr(exc, "_diagnostic_auto_match_exhausted", False))
            payload = module.build_error_payload(
                exc, file_path="unit.txt", command="transaction", text=text
            )
        else:
            self.fail("expected auto-match exhaustion")
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertNotIn("retryStrategy", payload)

        class _Cause(Exception):
            pass

        cause = _Cause("wrapped")
        setattr(cause, "_diagnostic_auto_match_exhausted", True)
        setattr(cause, "_diagnostic_newline", "\r\n")
        try:
            module._fail_preserving_diagnostics("wrapped", cause)
        except module.SafeEditError as wrapped_exc:
            self.assertTrue(
                getattr(wrapped_exc, "_diagnostic_auto_match_exhausted", False)
            )
            self.assertEqual(
                getattr(wrapped_exc, "_diagnostic_newline", None), "\r\n"
            )
        else:
            self.fail("expected wrapped SafeEditError")

    def test_closest_match_fragment_bounded_and_on_similar_content(self):
        module = self._import_safe_edit()
        text = "def calculate(x, y):\n    return x + y\n"
        old = "def calculate(x, y):\n    return x * y\n"
        analysis = module.analyze_match_failure(old, text, "match_not_found")
        self.assertEqual(analysis["rootCause"], "similar_content_exists")
        fragment = analysis["closestMatch"].get("fragment")
        self.assertIsNotNone(fragment)
        self.assertIn(fragment, text)

        long_line = "value = '" + ("a" * 1500) + "'"
        long_text = long_line + "\nsecond = 1\nthird = 2\n"
        long_old = long_line.replace("aaaa", "bbbb", 1)
        long_analysis = module.analyze_match_failure(long_old, long_text, "match_not_found")
        closest = long_analysis["closestMatch"]
        self.assertEqual(len(closest["fragment"]), module._DIAGNOSTIC_FRAGMENT_MAX_CHARS)
        self.assertTrue(closest["fragmentTruncated"])
        self.assertIn(closest["fragment"], long_text)

    def test_error_recovery_multiple_matches(self):
        """Test multiple matches scenario."""
        path = self.tmpdir / "multi.txt"
        path.write_bytes(b"foo\nbar foo baz\nfoo end\n")

        result = self.run_tool(
            "edit", "--file", path,
            "--old", "foo", "--new", "qux",
            "--expected-count", "1",
            "--json", expect=2,
        )

        payload = json.loads(result.stdout)
        # When there are multiple matches but expected-count is 1, it's a count mismatch
        # The error type should reflect this
        self.assertIn(payload["error"]["type"], ["match_count_mismatch", "expected_count_mismatch"])

    def test_error_retry_strategy_structure(self):
        """Test recommendedAction and retryStrategy structure for RETRYABLE cases."""
        path = self.tmpdir / "confidence.txt"
        path.write_bytes(b"def hello():\n    return 42\n")

        result = self.run_tool(
            "edit", "--file", path,
            "--old", "def hello():\n\treturn 42", "--new", "bar",
            "--json", expect=2,
        )

        payload = json.loads(result.stdout)
        # Check recommendedAction structure
        self.assertIn("recommendedAction", payload)
        self.assertIn("type", payload["recommendedAction"])
        self.assertIn("confidence", payload["recommendedAction"])
        self.assertGreater(payload["recommendedAction"]["confidence"], 0.5)
        self.assertEqual(payload["recommendedAction"]["type"], "retry")

        # Check retryStrategy structure (only present for RETRYABLE)
        self.assertIn("retryStrategy", payload)
        self.assertIn("flags", payload["retryStrategy"])
        self.assertIn("alternativeFlags", payload["retryStrategy"])

    def test_failure_class_action_consistency(self):
        """Test failureClass and recommendedAction.type are always consistent.

        This ensures Single Source of Truth - failureClass determines action type.
        """
        # Test RETRYABLE cases
        path = self.tmpdir / "consistency.txt"

        # indentation_difference -> RETRYABLE -> retry
        path.write_bytes(b"def foo():\n    pass\n")
        old_path = self.tmpdir / "old_tabs.txt"
        old_path.write_bytes(b"def foo():\n\tpass\n")
        result = self.run_tool("edit", "--file", path, "--old-file", old_path, "--new", "x", "--json", expect=2)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["failureClass"], "RETRYABLE")
        self.assertEqual(payload["recommendedAction"]["type"], "retry")
        self.assertIn("retryStrategy", payload)  # Only RETRYABLE has retryStrategy

        # content_not_found -> RE_READ_REQUIRED -> re_read_file
        path.write_bytes(b"alpha\n")
        result = self.run_tool("edit", "--file", path, "--old", "nonexistent_xyz", "--new", "x", "--json", expect=2)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(payload["recommendedAction"]["type"], "re_read_file")
        self.assertNotIn("retryStrategy", payload)

    def test_error_similar_content_exists_re_read_required(self):
        """Test similar_content_exists results in RE_READ_REQUIRED."""
        path = self.tmpdir / "similar.txt"
        # Content that is highly similar (only one char different)
        path.write_bytes(b"def calculate(x, y):\n    return x + y\n")

        result = self.run_tool(
            "edit", "--file", path,
            # Try to match with slightly different content (x * y vs x + y)
            "--old", "def calculate(x, y):\n    return x * y\n", "--new", "bar",
            "--json", expect=2,
        )

        payload = json.loads(result.stdout)
        # Should have closestMatch with high similarity
        self.assertIn("closestMatch", payload)
        # Similarity should be high (only one character different)
        self.assertGreaterEqual(payload["closestMatch"]["similarity"], 0.6)
        # Similar but not whitespace difference -> similar_content_exists -> RE_READ_REQUIRED
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(payload["rootCause"], "similar_content_exists")
        self.assertEqual(payload["recommendedAction"]["type"], "re_read_file")
        # Should NOT have retryStrategy
        self.assertNotIn("retryStrategy", payload)

    def test_json_error_classifies_expected_count_mismatch(self):
        """Test --json error classifies expected_count mismatch."""
        path = self.tmpdir / "json_count.txt"
        path.write_bytes(b"foo\nfoo\nfoo\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--expected-count", "99",
            "--json", expect=2,
        )
        
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])
        self.assertIn(payload["error"]["type"], ("match_count_mismatch", "expected_count_mismatch"))

    def test_json_success_includes_match_strategy(self):
        """Test --json success output includes matchStrategy in operations."""
        path = self.tmpdir / "json_strategy.txt"
        path.write_bytes(b"foo\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--expected-count", "1", "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["operations"][0]["matchStrategy"], "exact")

    # =========================================================================
    # Auto-match tests
    # =========================================================================

    def test_auto_match_crlf_vs_lf(self):
        """Test --auto-match resolves CRLF vs LF mismatch."""
        path = self.tmpdir / "auto_eol.txt"
        path.write_bytes(b"line1\r\nline2\r\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "line1\nline2",
            "--new", "new1\nnew2",
            "--auto-match", "--expected-count", "1", "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["operations"][0]["matchStrategy"], "ignore-eol")

    def test_auto_match_indent_mismatch(self):
        """Test --auto-match resolves indentation mismatch."""
        path = self.tmpdir / "auto_indent.txt"
        path.write_bytes(b"def foo():\n\treturn 42\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "    return 42",
            "--new", "    return 43",
            "--auto-match", "--expected-count", "1", "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["operations"][0]["matchStrategy"], "ignore-indent")
        # File keeps original tab indentation
        self.assertIn(b"\treturn 43", path.read_bytes())

    def test_auto_match_exact_succeeds_first(self):
        """Test --auto-match uses exact strategy when possible."""
        path = self.tmpdir / "auto_exact.txt"
        path.write_bytes(b"foo\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--auto-match", "--expected-count", "1", "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertEqual(payload["operations"][0]["matchStrategy"], "exact")

    def test_auto_match_exhausted_reports_error(self):
        """Test --auto-match error when all strategies fail."""
        path = self.tmpdir / "auto_fail.txt"
        path.write_bytes(b"alpha beta gamma\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "completely_different_text",
            "--new", "bar",
            "--auto-match", expect=2,
        )
        
        self.assertIn("auto-match exhausted all strategies", result.stderr)

    # =========================================================================
    # Fuzzy match tests
    # =========================================================================

    def test_fuzzy_match_similar_text(self):
        """Test --fuzzy matches similar text with auto-match."""
        path = self.tmpdir / "fuzzy_similar.txt"
        path.write_bytes(b"function calculateTotal(price, quantity):\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "function calculateTotal(cost, qty):",
            "--new", "def calculateTotal(cost, qty):",
            "--auto-match", "--fuzzy", "--expected-count", "1", "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["operations"][0]["matchStrategy"], "fuzzy")

    def test_fuzzy_below_threshold_fails(self):
        """Test --fuzzy fails when similarity is too low."""
        path = self.tmpdir / "fuzzy_low.txt"
        path.write_bytes(b"alpha beta gamma\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "xyz123 abc789 def456 completely_different",
            "--new", "bar",
            "--auto-match", "--fuzzy", expect=2,
        )
        
        self.assertIn("auto-match exhausted all strategies", result.stderr)

    def test_fuzzy_requires_auto_match(self):
        """Test --fuzzy without --auto-match doesn't enable fuzzy matching."""
        path = self.tmpdir / "fuzzy_no_auto.txt"
        path.write_bytes(b"function foo():\n    return 42\n")
        
        # --fuzzy alone should not help; it requires --auto-match
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "function bar():",
            "--new", "function baz():",
            "--fuzzy", expect=2,
        )
        
        self.assertIn("not found", result.stderr)

    # =========================================================================
    # Context disambiguation tests
    # =========================================================================

    def test_context_before_filters_matches(self):
        """Test --context-before disambiguates multiple matches."""
        path = self.tmpdir / "ctx_before.txt"
        path.write_bytes(b"header\ntarget\nmiddle\ntarget\nend\n")
        
        self.run_tool(
            "edit", "--file", path,
            "--old", "target", "--new", "replaced",
            "--context-before", "middle", "--expected-count", "1",
        )
        
        self.assertEqual(path.read_bytes(), b"header\ntarget\nmiddle\nreplaced\nend\n")

    def test_context_after_filters_matches(self):
        """Test --context-after disambiguates multiple matches."""
        path = self.tmpdir / "ctx_after.txt"
        path.write_bytes(b"prefix_alpha\ntarget\nprefix_beta\ntarget\nsuffix_gamma\n")
        
        # "suffix_gamma" only appears after the second target
        self.run_tool(
            "edit", "--file", path,
            "--old", "target", "--new", "replaced",
            "--context-after", "suffix_gamma", "--expected-count", "1",
        )
        
        self.assertEqual(path.read_bytes(), b"prefix_alpha\ntarget\nprefix_beta\nreplaced\nsuffix_gamma\n")

    def test_context_before_and_after_combined(self):
        """Test both --context-before and --context-after together."""
        path = self.tmpdir / "ctx_both.txt"
        path.write_bytes(b"A\ntarget\nB\ntarget\nC\ntarget\nD\n")
        
        self.run_tool(
            "edit", "--file", path,
            "--old", "target", "--new", "replaced",
            "--context-before", "B", "--context-after", "C",
        )
        
        self.assertEqual(path.read_bytes(), b"A\ntarget\nB\nreplaced\nC\ntarget\nD\n")

    def test_context_no_match_after_filtering(self):
        """Test error when context filtering eliminates all matches."""
        path = self.tmpdir / "ctx_nomatch.txt"
        path.write_bytes(b"header\nfoo\nfooter\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--context-before", "nonexistent_context",
            expect=2,
        )
        
        self.assertIn("context filtering", result.stderr)

    def test_context_with_auto_match(self):
        """Test context disambiguation works with --auto-match."""
        path = self.tmpdir / "ctx_auto.txt"
        path.write_bytes(b"header\r\ntarget\r\nmiddle\r\ntarget\r\nend\r\n")
        
        self.run_tool(
            "edit", "--file", path,
            "--old", "target\nmiddle\ntarget",
            "--new", "replaced\nmiddle\nreplaced",
            "--context-before", "header",
            "--auto-match", "--expected-count", "1",
        )
        
        content = path.read_bytes()
        self.assertIn(b"replaced", content)

    def test_multiline_context_uses_active_eol_match_strategy(self):
        """Multiline LF context can disambiguate targets in a CRLF file."""
        path = self.tmpdir / "ctx_multiline_eol.txt"
        path.write_bytes(
            b"scope_a\r\nscope_b\r\ntarget\r\n"
            b"other_a\r\nother_b\r\ntarget\r\n"
        )

        self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "target",
            "--new",
            "replaced",
            "--context-before",
            "other_a\nother_b",
            "--auto-match",
            "--expected-count",
            "1",
        )

        self.assertEqual(
            path.read_bytes(),
            b"scope_a\r\nscope_b\r\ntarget\r\n"
            b"other_a\r\nother_b\r\nreplaced\r\n",
        )

    # =========================================================================
    # diff-input tests
    # =========================================================================

    def test_diff_input_single_block(self):
        """Test --diff-input with a single SEARCH/REPLACE block."""
        path = self.tmpdir / "diff_single.txt"
        path.write_bytes(b"hello world\n")
        
        self.run_tool(
            "edit", "--file", path,
            "--diff-input", "------- SEARCH\nhello world\n=======\nhello universe\n+++++++ REPLACE",
        )
        
        self.assertEqual(path.read_bytes(), b"hello universe\n")

    def test_diff_input_multiple_blocks(self):
        """Test --diff-input with multiple SEARCH/REPLACE blocks."""
        path = self.tmpdir / "diff_multi.txt"
        path.write_bytes(b"alpha\nbeta\ngamma\n")
        
        self.run_tool(
            "edit", "--file", path,
            "--diff-input", "------- SEARCH\nalpha\n=======\nALPHA\n+++++++ REPLACE\n------- SEARCH\ngamma\n=======\nGAMMA\n+++++++ REPLACE",
        )
        
        self.assertEqual(path.read_bytes(), b"ALPHA\nbeta\nGAMMA\n")

    def test_diff_input_file(self):
        """Test --diff-input-file reads from file."""
        path = self.tmpdir / "diff_file.txt"
        path.write_bytes(b"old text\n")
        
        diff_file = self.tmpdir / "diff.txt"
        diff_file.write_text("------- SEARCH\nold text\n=======\nnew text\n+++++++ REPLACE", encoding="utf-8")
        
        self.run_tool(
            "edit", "--file", path,
            "--diff-input-file", diff_file,
        )
        
        self.assertEqual(path.read_bytes(), b"new text\n")

    def test_diff_input_alternative_markers(self):
        """Test --diff-input with alternative marker formats."""
        path = self.tmpdir / "diff_alt.txt"
        path.write_bytes(b"foo\n")
        
        self.run_tool(
            "edit", "--file", path,
            "--diff-input", "<<< SEARCH\nfoo\n===\nbar\n>>> REPLACE",
        )
        
        self.assertEqual(path.read_bytes(), b"bar\n")

    def test_diff_input_invalid_format(self):
        """Test --diff-input with invalid format fails."""
        path = self.tmpdir / "diff_invalid.txt"
        path.write_bytes(b"foo\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--diff-input", "this is not a valid diff format",
            expect=2,
        )
        
        self.assertIn("no valid SEARCH/REPLACE blocks", result.stderr)

    def test_diff_input_unterminated_block(self):
        """Test --diff-input with unterminated block (missing REPLACE marker)."""
        path = self.tmpdir / "diff_unterm.txt"
        path.write_bytes(b"foo\n")
        
        self.run_tool(
            "edit", "--file", path,
            "--diff-input", "------- SEARCH\nfoo\n=======\nbar",
        )
        
        self.assertEqual(path.read_bytes(), b"bar\n")

    def test_diff_input_with_context(self):
        """Test --diff-input with --context-before disambiguation."""
        path = self.tmpdir / "diff_ctx.txt"
        path.write_bytes(b"header\ntarget\nmiddle\ntarget\nend\n")
        
        self.run_tool(
            "edit", "--file", path,
            "--diff-input", "------- SEARCH\ntarget\n=======\nreplaced\n+++++++ REPLACE",
            "--context-before", "middle",
        )
        
        self.assertEqual(path.read_bytes(), b"header\ntarget\nmiddle\nreplaced\nend\n")

    # =========================================================================
    # matchStrategy field tests
    # =========================================================================

    def test_match_strategy_exact(self):
        """Test matchStrategy is 'exact' for simple literal match."""
        path = self.tmpdir / "ms_exact.txt"
        path.write_bytes(b"foo\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--expected-count", "1", "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertEqual(payload["operations"][0]["matchStrategy"], "exact")

    def test_match_strategy_ignore_eol(self):
        """Test matchStrategy is 'ignore-eol' when --ignore-eol is used."""
        path = self.tmpdir / "ms_eol.txt"
        path.write_bytes(b"line1\r\nline2\r\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "line1\nline2",
            "--new", "new1\nnew2",
            "--ignore-eol", "--expected-count", "1", "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertEqual(payload["operations"][0]["matchStrategy"], "ignore-eol")

    def test_match_strategy_ignore_indent(self):
        """Test matchStrategy is 'ignore-indent' when --ignore-indent is used."""
        path = self.tmpdir / "ms_indent.txt"
        path.write_bytes(b"\tfoo\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "    foo",
            "--new", "    bar",
            "--ignore-indent", "--expected-count", "1", "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertEqual(payload["operations"][0]["matchStrategy"], "ignore-indent")

    def test_match_strategy_normalize_whitespace(self):
        """Test matchStrategy is 'normalize-whitespace' when used."""
        path = self.tmpdir / "ms_ws.txt"
        path.write_bytes(b"foo    bar\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "foo bar",
            "--new", "baz qux",
            "--normalize-whitespace", "--expected-count", "1", "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertEqual(payload["operations"][0]["matchStrategy"], "normalize-whitespace")

    def test_match_strategy_regex(self):
        """Test matchStrategy is 'regex' for regex command."""
        path = self.tmpdir / "ms_regex.txt"
        path.write_bytes(b"foo123\n")
        
        result = self.run_tool(
            "regex", "--file", path,
            "--pattern", r"foo\d+", "--replacement", "bar",
            "--expected-count", "1", "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertEqual(payload["operations"][0]["matchStrategy"], "regex")

    def test_match_strategy_line_based(self):
        """Test matchStrategy is 'line-based' for line operations."""
        path = self.tmpdir / "ms_line.txt"
        path.write_bytes(b"line1\nline2\n")
        
        result = self.run_tool(
            "delete", "--file", path,
            "--line", "1", "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertEqual(payload["operations"][0]["matchStrategy"], "line-based")

    # =========================================================================
    # closestMatch field tests
    # =========================================================================

    def test_closest_match_on_close_match(self):
        """Test closestMatch contains line and similarity for close match."""
        path = self.tmpdir / "nearby_close.txt"
        path.write_bytes(b"function foo():\n    return 42\n")

        result = self.run_tool(
            "edit", "--file", path,
            "--old", "function foo():\n    return 43",
            "--new", "bar",
            "--json", expect=2,
        )

        payload = json.loads(result.stdout)
        closest = payload.get("closestMatch")
        self.assertIsNotNone(closest)
        self.assertGreaterEqual(closest["similarity"], 0.5)

    def test_closest_match_missing_on_non_match_error(self):
        """Test closestMatch may be absent for completely unrelated patterns."""
        path = self.tmpdir / "nearby_none.txt"
        path.write_bytes(b"alpha\n")

        result = self.run_tool(
            "edit", "--file", path,
            "--old", "zzzzzzzzzzzzzzzzz",
            "--new", "bar",
            "--json", expect=2,
        )

        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "match_not_found")
        self.assertNotIn("closestMatch", payload)
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(payload["rootCause"], "content_not_found")
        self.assertEqual(payload["failureReason"], "content_not_found")
        self.assertEqual(payload["error"]["reason"], "content_not_found")
        self.assertEqual(payload["recommendedAction"]["type"], "re_read_file")
        self.assertGreater(payload["recommendedAction"]["confidence"], 0)
        self.assertFalse(payload["written"])

    # =========================================================================
    # classify_error_type tests (via --json error output)
    # =========================================================================

    def test_error_type_encoding_error(self):
        """Test error type classification for encoding errors."""
        path = self.tmpdir / "err_encoding.txt"
        # Write invalid UTF-8 bytes
        path.write_bytes(b"\xff\xfe\x00\x00invalid")
        
        result = self.run_tool(
            "inspect", "--file", path,
            "--encoding", "utf-8",
            "--json", expect=2,
        )
        
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "encoding_error")

    def test_error_type_validation_error(self):
        """Test error type classification for validation errors."""
        path = self.tmpdir / "err_validation.txt"
        path.write_bytes(b"foo\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "", "--new", "bar",
            "--json", expect=2,
        )
        
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "validation_error")

    # =========================================================================
    # --json ok field tests
    # =========================================================================

    def test_json_ok_true_on_success(self):
        """Test ok is true on successful edit."""
        path = self.tmpdir / "ok_true.txt"
        path.write_bytes(b"foo\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--expected-count", "1", "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])

    def test_json_ok_true_on_inspect(self):
        """Test ok is true on successful inspect."""
        path = self.tmpdir / "ok_inspect.txt"
        path.write_bytes(b"foo\n")
        
        result = self.run_tool("inspect", "--file", path, "--json")
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])

    def test_json_match_options_in_summary(self):
        """Test matchOptions is included in JSON summary."""
        path = self.tmpdir / "match_opts.txt"
        path.write_bytes(b"foo\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--auto-match", "--expected-count", "1", "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertIn("matchOptions", payload)
        self.assertTrue(payload["matchOptions"]["autoMatch"])

    # =========================================================================
    # classify_error_type coverage tests
    # =========================================================================

    def test_error_type_match_ambiguous(self):
        """Test error type classification for ambiguous anchor match."""
        path = self.tmpdir / "err_ambiguous.txt"
        path.write_bytes(b"pattern\nline1\npattern\nline2\n")
        
        result = self.run_tool(
            "replace-lines", "--file", path,
            "--anchor-pattern", "pattern",
            "--offset-start", "+1", "--offset-end", "+1",
            "--text", "new",
            "--json", expect=2,
        )
        
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "match_ambiguous")

    def test_error_type_file_error(self):
        """Test error type classification for missing file."""
        path = self.tmpdir / "nonexistent_file_xyz.txt"
        
        result = self.run_tool(
            "inspect", "--file", path,
            "--json", expect=2,
        )
        
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "file_error")

    def test_error_type_lock_error(self):
        """Test error type classification for lock contention."""
        path = self.tmpdir / "err_lock.txt"
        path.write_bytes(b"foo\n")
        
        # Create a lock file that is not stale
        lock = _get_lock_path(path)
        lock.write_text("active", encoding="utf-8")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--expected-count", "1",
            "--lock-timeout", "0.1",
            "--lock-stale-seconds", "0",
            "--json", expect=2,
        )
        
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "lock_error")

    def test_error_type_format_error(self):
        """Test error type classification for diff-input format error."""
        path = self.tmpdir / "err_format.txt"
        path.write_bytes(b"foo\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--diff-input", "this is not a valid diff format",
            "--json", expect=2,
        )
        
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "format_error")

    # =========================================================================
    # --allow-nul tests
    # =========================================================================

    def test_allow_nul_permits_nul_bytes(self):
        """Test --allow-nul allows editing files with NUL bytes."""
        path = self.tmpdir / "nul_allowed.txt"
        path.write_bytes(b"hello\x00world\n")
        
        # Without --allow-nul, should fail
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "hello", "--new", "hi",
            "--expected-count", "1",
            expect=2,
        )
        self.assertIn("NUL", result.stderr)
        
        # With --allow-nul, should succeed
        self.run_tool(
            "edit", "--file", path,
            "--old", "hello", "--new", "hi",
            "--expected-count", "1",
            "--allow-nul",
        )
        self.assertEqual(path.read_bytes(), b"hi\x00world\n")

    # =========================================================================
    # --max-bytes tests
    # =========================================================================

    def test_max_bytes_rejects_large_file(self):
        """Test --max-bytes rejects files exceeding the limit."""
        path = self.tmpdir / "large.txt"
        path.write_bytes(b"x" * 1000)
        
        result = self.run_tool(
            "inspect", "--file", path,
            "--max-bytes", "100",
            "--json", expect=2,
        )
        
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "file_error")

    def test_max_bytes_allows_file_under_limit(self):
        """Test --max-bytes allows files within the limit."""
        path = self.tmpdir / "small.txt"
        path.write_bytes(b"small content\n")
        
        result = self.run_tool(
            "inspect", "--file", path,
            "--max-bytes", "1000",
            "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])

    # =========================================================================
    # Additional encoding tests
    # =========================================================================

    def test_latin1_encoding_edit(self):
        """Test editing a Latin-1 encoded file."""
        path = self.tmpdir / "latin1.txt"
        # Latin-1 encoded: "café" = 63 61 66 e9
        path.write_bytes(bytes.fromhex("63 61 66 e9 0a"))
        
        self.run_tool(
            "edit", "--file", path,
            "--encoding", "latin-1",
            "--old", "caf", "--new", "CAF",
            "--expected-count", "1",
        )
        
        # "CAFé\n" in Latin-1
        self.assertEqual(path.read_bytes(), bytes.fromhex("43 41 46 e9 0a"))

    def test_utf16_le_encoding_inspect(self):
        """Test inspecting a UTF-16-LE file with BOM."""
        path = self.tmpdir / "utf16le.txt"
        # UTF-16-LE BOM + "hello\n"
        content = codecs.BOM_UTF16_LE + "hello\n".encode("utf-16-le")
        path.write_bytes(content)
        
        result = self.run_tool("inspect", "--file", path, "--json")
        payload = json.loads(result.stdout)
        self.assertEqual(payload["encoding"], "utf-16-le")

    # =========================================================================
    # --count flag for regex
    # =========================================================================

    def test_regex_count_limits_replacements(self):
        """Test --count limits the number of regex replacements."""
        path = self.tmpdir / "regex_count.txt"
        path.write_bytes(b"aaa bbb aaa bbb aaa\n")
        
        self.run_tool(
            "regex", "--file", path,
            "--pattern", "aaa", "--replacement", "xxx",
            "--count", "2",
        )
        
        # Only first 2 occurrences should be replaced
        self.assertEqual(path.read_bytes(), b"xxx bbb xxx bbb aaa\n")

    # =========================================================================
    # diff-input + auto-match combination
    # =========================================================================

    def test_diff_input_with_auto_match(self):
        """Test --diff-input with --auto-match for flexible matching."""
        path = self.tmpdir / "diff_auto.txt"
        # CRLF line endings in file, LF in diff input, multiline
        path.write_bytes(b"hello world\r\nfoo bar\r\n")
        
        # Diff input uses LF for multiline, file uses CRLF
        result = self.run_tool(
            "edit", "--file", path,
            "--diff-input", "------- SEARCH\nhello world\nfoo bar\n=======\nhello universe\nfoo baz\n+++++++ REPLACE",
            "--auto-match", "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["operations"][0]["matchStrategy"], "ignore-eol")

    # =========================================================================
    # Fuzzy multiline match
    # =========================================================================

    def test_fuzzy_multiline_match(self):
        """Test --fuzzy with multiline content where most lines match exactly."""
        path = self.tmpdir / "fuzzy_multi.txt"
        path.write_bytes(b"def calculate(price, qty):\n    total = price * qty\n    return total\n")
        
        # Only one line differs (cost vs price in first line)
        # Note: fuzzy multiline uses line-level SequenceMatcher, so we need
        # most lines to match exactly for similarity >= 0.6
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "def calculate(cost, qty):\n    total = price * qty\n    return total",
            "--new", "def compute(price, qty):\n    result = price * qty\n    return result",
            "--auto-match", "--fuzzy", "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["operations"][0]["matchStrategy"], "fuzzy")

    def test_fuzzy_ignores_line_boundary_whitespace_and_eol(self):
        path = self.tmpdir / "fuzzy_boundary_whitespace_crlf.txt"
        path.write_bytes(
            b"def calculate(price, qty):   \r\n"
            b"\tvalue = price * qty\t\r\n"
            b"  return value   \r\n"
        )

        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "def calculate(cost, qty):\nvalue = price * qty\nreturn value",
            "--new",
            "def compute(price, qty):\nvalue = price * qty\nreturn value",
            "--auto-match",
            "--fuzzy",
            "--expected-count",
            "1",
            "--json",
        )

        payload = json.loads(result.stdout)
        self.assertEqual(payload["operations"][0]["matchStrategy"], "fuzzy")
        self.assertEqual(
            path.read_bytes(),
            b"def compute(price, qty):\r\n"
            b"value = price * qty\r\n"
            b"return value\r\n",
        )

    def test_fuzzy_normalization_preserves_original_fragment(self):
        m = self._import_safe_edit()
        self.assertEqual(
            m._normalize_fuzzy_lines("  alpha  \r\n\tbeta\t\r\n"),
            ["alpha", "beta"],
        )
        self.assertEqual(
            m._normalize_fuzzy_lines("alpha\nbeta"),
            m._normalize_fuzzy_lines("alpha\r\nbeta\r\n"),
        )
        self.assertNotEqual(
            m._normalize_fuzzy_lines("alpha  beta"),
            m._normalize_fuzzy_lines("alpha beta"),
        )

        result = m.find_closest_match(
            "  alpha  \r\n\tbeta \r\n gamma\t\r\n",
            "alpha\nbeta\ngamma",
        )
        self.assertEqual(
            result,
            (1, "  alpha  \r\n\tbeta \r\n gamma\t"),
        )

    # =========================================================================
    # Context disambiguation + expected-count
    # =========================================================================

    def test_context_with_expected_count(self):
        """Test context filtering reduces matches to match expected-count."""
        path = self.tmpdir / "ctx_count.txt"
        # "target" appears 3 times
        path.write_bytes(b"prefix_A\ntarget\nmiddle\nprefix_B\ntarget\nsuffix\nprefix_C\ntarget\nend\n")
        
        # After context filtering (only matches after "prefix_B"), should find 1
        self.run_tool(
            "edit", "--file", path,
            "--old", "target", "--new", "replaced",
            "--context-before", "prefix_B",
            "--expected-count", "1",
        )
        
        self.assertEqual(
            path.read_bytes(),
            b"prefix_A\ntarget\nmiddle\nprefix_B\nreplaced\nsuffix\nprefix_C\ntarget\nend\n"
        )

    # =========================================================================
    # Empty SEARCH section in diff-input
    # =========================================================================

    def test_diff_input_empty_search_skipped(self):
        """Test --diff-input with empty SEARCH section is skipped."""
        path = self.tmpdir / "diff_empty_search.txt"
        path.write_bytes(b"hello\n")
        
        # Empty SEARCH section followed by a valid one
        self.run_tool(
            "edit", "--file", path,
            "--diff-input", "------- SEARCH\n=======\nshould_be_skipped\n+++++++ REPLACE\n------- SEARCH\nhello\n=======\nworld\n+++++++ REPLACE",
        )
        
        self.assertEqual(path.read_bytes(), b"world\n")

    # =========================================================================
    # adjust_replacement_for_indent edge cases
    # =========================================================================

    def test_ignore_indent_preserves_original_indentation_multiline(self):
        """Test --ignore-indent preserves original indentation on first line."""
        path = self.tmpdir / "indent_multi.txt"
        # File uses tabs
        path.write_bytes(b"class Foo:\n\tdef bar(self):\n\t\treturn 42\n")
        
        # Match with spaces, replace with different content
        self.run_tool(
            "edit", "--file", path,
            "--old", "def bar(self):\n        return 42",
            "--new", "def baz(self):\n        return 99",
            "--expected-count", "1",
            "--ignore-indent",
        )
        
        # Should keep original tab indentation on first line
        content = path.read_bytes()
        self.assertIn(b"\tdef baz(self):", content)

    # =========================================================================
    # classify_error_type: unknown branch
    # =========================================================================

    def test_error_type_unknown_for_unclassified_error(self):
        """Test error type classification falls back to 'unknown'."""
        # Import the module directly to test classify_error_type
        sys.path.insert(0, str(REPO_ROOT / "skills" / "safe-edit"))
        try:
            import safe_edit
            result = safe_edit.classify_error_type("something completely unexpected happened")
            self.assertEqual(result, "unknown")
        finally:
            sys.path.pop(0)

    # =========================================================================
    # Shift-JIS encoding
    # =========================================================================

    def test_shift_jis_encoding_edit(self):
        """Test editing a Shift-JIS encoded file."""
        path = self.tmpdir / "sjis.txt"
        # "こんにちは" in Shift-JIS: 82 b1 82:f1 82:c9 82 bf 82 cd
        content = b"\x82\xb1\x82\xf1\x82\xc9\x82\xbf\x82\xcd\n"
        path.write_bytes(content)
        
        self.run_tool(
            "edit", "--file", path,
            "--encoding", "shift-jis",
            "--old", "こんにちは", "--new", "世界",
            "--expected-count", "1",
        )
        
        # "世界" in Shift-JIS: 90 a2 8a 45
        expected = b"\x90\xa2\x8a\x45\n"
        self.assertEqual(path.read_bytes(), expected)

    # =========================================================================
    # Big5 encoding
    # =========================================================================

    def test_big5_encoding_edit(self):
        """Test editing a Big5 encoded file."""
        path = self.tmpdir / "big5.txt"
        # "你好" in Big5
        content = "你好".encode("big5") + b"\n"
        path.write_bytes(content)
        
        self.run_tool(
            "edit", "--file", path,
            "--encoding", "big5",
            "--old", "你好", "--new", "世界",
            "--expected-count", "1",
        )
        
        expected = "世界".encode("big5") + b"\n"
        self.assertEqual(path.read_bytes(), expected)

    # =========================================================================
    # --no-op-ok + --expected-count interaction
    # =========================================================================

    def test_no_op_ok_with_expected_count_zero_matches(self):
        """Test --no-op-ok with --expected-count when there are zero matches."""
        path = self.tmpdir / "noop_count.txt"
        path.write_bytes(b"hello world\n")
        
        # --no-op-ok should allow 0 matches even with --expected-count
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "nonexistent", "--new", "bar",
            "--no-op-ok", "--expected-count", "1",
            "--json",
        )
        
        # After fix: no_op_ok with 0 matches should succeed with 0 changes
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["changed"], 0)

    def test_no_op_ok_with_zero_expected_count(self):
        """Test --no-op-ok with --expected-count 0 means 'must not exist'."""
        path = self.tmpdir / "noop_zero.txt"
        path.write_bytes(b"hello world\n")
        
        # --expected-count 0 with --no-op-ok: "nonexistent" not found = 0 matches = OK
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "nonexistent", "--new", "bar",
            "--no-op-ok", "--expected-count", "0",
            "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["changed"], 0)

    def test_no_op_ok_regex_zero_matches(self):
        """Test --no-op-ok with regex when there are zero matches."""
        path = self.tmpdir / "noop_regex.txt"
        path.write_bytes(b"hello world\n")
        
        result = self.run_tool(
            "regex", "--file", path,
            "--pattern", "nonexistent_pattern", "--replacement", "bar",
            "--no-op-ok", "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["changed"], 0)

    # =========================================================================
    # --count + --first conflict
    # =========================================================================

    def test_count_and_first_conflict(self):
        """Test --count and --first are mutually exclusive for regex."""
        path = self.tmpdir / "count_first.txt"
        path.write_bytes(b"aaa bbb aaa\n")
        
        result = self.run_tool(
            "regex", "--file", path,
            "--pattern", "aaa", "--replacement", "xxx",
            "--count", "1", "--first",
            "--json", expect=2,
        )
        
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "validation_error")

    # =========================================================================
    # --force-write with identical content
    # =========================================================================

    def test_force_write_with_identical_content(self):
        """Test --force-write writes even when output is identical."""
        path = self.tmpdir / "force.txt"
        path.write_bytes(b"unchanged\n")
        before_mtime = os.stat(path).st_mtime_ns
        time.sleep(0.05)
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "unchanged", "--new", "unchanged",
            "--expected-count", "1",
            "--force-write", "--json",
        )
        
        payload = json.loads(result.stdout)
        self.assertTrue(payload["written"])
        self.assertFalse(payload["skipped"])

    # =========================================================================
    # --explain-match-failure output verification
    # =========================================================================

    def test_explain_match_failure_output(self):
        """Test --explain-match-failure produces diagnostic output when match fails."""
        path = self.tmpdir / "explain.txt"
        path.write_bytes(b"    foo bar\n")
        
        # Use exact match that won't find "    foo bar" (4 spaces + content)
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "foo baz", "--new", "qux",
            "--explain-match-failure",
            expect=2,
        )
        
        # Should mention "not found" and show diagnostic info
        self.assertIn("not found", result.stderr.lower())

    def test_explain_match_failure_indent_diagnosis(self):
        """Test --explain-match-failure detects indentation differences."""
        path = self.tmpdir / "explain_indent.txt"
        path.write_bytes(b"\tfoo bar\n")
        
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "    foo bar", "--new", "baz",
            "--explain-match-failure",
            expect=2,
        )
        
        # Should mention indentation or tab/space difference
        combined = (result.stderr + result.stdout).lower()
        # The diagnostic should show the closest match
        self.assertTrue(
            "indent" in combined or "tab" in combined or "closest" in combined or "not found" in combined,
            f"Expected diagnostic info in output, got: {combined[:200]}"
        )

    # =========================================================================
    # Encoding alias normalization
    # =========================================================================

    def test_encoding_alias_utf8(self):
        """Test 'utf8' is normalized to 'utf-8'."""
        path = self.tmpdir / "alias.txt"
        path.write_bytes(b"hello\n")
        
        result = self.run_tool("inspect", "--file", path, "--encoding", "utf8", "--json")
        payload = json.loads(result.stdout)
        self.assertEqual(payload["encoding"], "utf-8")

    def test_encoding_alias_sjis(self):
        """Test 'sjis' is normalized to 'shift-jis'."""
        path = self.tmpdir / "alias_sjis.txt"
        path.write_bytes(b"hello\n")
        
        result = self.run_tool("inspect", "--file", path, "--encoding", "sjis", "--json")
        payload = json.loads(result.stdout)
        self.assertEqual(payload["encoding"], "shift-jis")

    # =========================================================================
    # stat command
    # =========================================================================

    def test_stat_command_output(self):
        """Test stat command produces concise summary."""
        path = self.tmpdir / "stat_test.txt"
        path.write_bytes(b"line1\nline2\nline3\n")
        
        result = self.run_tool("stat", "--file", path)
        self.assertIn("UTF-8", result.stdout)
        self.assertIn("3", result.stdout)

    # =========================================================================
    # convert command validation
    # =========================================================================

    def test_convert_requires_at_least_one_option(self):
        """Test convert without any transformation option fails."""
        path = self.tmpdir / "convert_noop.txt"
        path.write_bytes(b"hello\n")
        
        result = self.run_tool(
            "convert", "--file", path,
            "--json", expect=2,
        )
        
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "validation_error")

    # =========================================================================
    # Context after filtering
    # =========================================================================

    def test_context_after_filters_matches(self):
        """Test --context-after filters matches by following text."""
        path = self.tmpdir / "ctx_after.txt"
        # "target" appears 3 times with different following text
        path.write_bytes(b"target\nsuffix_A\ntarget\nsuffix_B\ntarget\nsuffix_C\n")
        
        self.run_tool(
            "edit", "--file", path,
            "--old", "target", "--new", "replaced",
            "--context-after", "suffix_B",
            "--expected-count", "1",
        )
        
        self.assertEqual(
            path.read_bytes(),
            b"target\nsuffix_A\nreplaced\nsuffix_B\ntarget\nsuffix_C\n"
        )

    # =========================================================================
    # --first flag for literal edit
    # =========================================================================

    def test_first_flag_replaces_only_first(self):
        """Test --first replaces only the first occurrence."""
        path = self.tmpdir / "first_edit.txt"
        path.write_bytes(b"aaa\nbbb\naaa\nbbb\n")
        
        self.run_tool(
            "edit", "--file", path,
            "--old", "aaa", "--new", "xxx",
            "--first",
        )
        
        self.assertEqual(path.read_bytes(), b"xxx\nbbb\naaa\nbbb\n")

    # =========================================================================
    # Encoding aliases
    # =========================================================================

    def test_encoding_alias_cp936(self):
        """Test cp936 alias resolves to gbk."""
        path = self.tmpdir / "cp936.txt"
        path.write_bytes(bytes.fromhex("c4 e3 ba c3 0a"))  # GBK "你好\n"
        result = self.run_tool("inspect", "--file", path, "--encoding", "cp936", "--json")
        payload = json.loads(result.stdout)
        self.assertEqual(payload["encoding"], "gbk")

    def test_encoding_alias_gb2312(self):
        """Test gb2312 alias resolves to gbk."""
        path = self.tmpdir / "gb2312.txt"
        path.write_bytes(bytes.fromhex("c4 e3 ba c3 0a"))
        result = self.run_tool("inspect", "--file", path, "--encoding", "gb2312", "--json")
        payload = json.loads(result.stdout)
        self.assertEqual(payload["encoding"], "gbk")

    def test_encoding_alias_cp932(self):
        """Test cp932 alias resolves to shift-jis."""
        path = self.tmpdir / "cp932.txt"
        # Shift-JIS "こんにちは" in CP932 encoding
        path.write_bytes(b"\x82\xb1\x82\xf1\x82\xc9\x82\xbf\x82\xcd\x0a")
        result = self.run_tool("inspect", "--file", path, "--encoding", "cp932", "--json")
        payload = json.loads(result.stdout)
        self.assertEqual(payload["encoding"], "shift-jis")

    def test_encoding_alias_ms932(self):
        """Test ms932 alias resolves to shift-jis."""
        path = self.tmpdir / "ms932.txt"
        path.write_bytes(b"\x82\xb1\x82\xf1\x82\xc9\x82\xbf\x82\xcd\x0a")
        result = self.run_tool("inspect", "--file", path, "--encoding", "ms932", "--json")
        payload = json.loads(result.stdout)
        self.assertEqual(payload["encoding"], "shift-jis")

    def test_encoding_alias_sjis(self):
        """Test sjis alias resolves to shift-jis."""
        path = self.tmpdir / "sjis.txt"
        path.write_bytes(b"\x82\xb1\x82\xf1\x82\xc9\x82\xbf\x82\xcd\x0a")
        result = self.run_tool("inspect", "--file", path, "--encoding", "sjis", "--json")
        payload = json.loads(result.stdout)
        self.assertEqual(payload["encoding"], "shift-jis")

    def test_encoding_alias_latin1(self):
        """Test latin1 alias resolves to latin-1."""
        path = self.tmpdir / "latin1.txt"
        path.write_bytes(b"Espa\xf1a\n")
        result = self.run_tool("inspect", "--file", path, "--encoding", "latin1", "--json")
        payload = json.loads(result.stdout)
        self.assertEqual(payload["encoding"], "latin-1")

    def test_encoding_alias_iso_8859_1(self):
        """Test iso-8859-1 alias resolves to latin-1."""
        path = self.tmpdir / "iso8859.txt"
        path.write_bytes(b"Espa\xf1a\n")
        result = self.run_tool("inspect", "--file", path, "--encoding", "iso-8859-1", "--json")
        payload = json.loads(result.stdout)
        self.assertEqual(payload["encoding"], "latin-1")

    def test_encoding_alias_utf8_sig(self):
        """Test utf-8-sig alias resolves to utf-8-bom."""
        path = self.tmpdir / "utf8sig.txt"
        path.write_bytes(codecs.BOM_UTF8 + b"hello\n")
        result = self.run_tool("inspect", "--file", path, "--encoding", "utf-8-sig", "--json")
        payload = json.loads(result.stdout)
        self.assertEqual(payload["encoding"], "utf-8-bom")

    def test_encoding_alias_utf16_le_no_hyphen(self):
        """Test utf16-le alias (no hyphen) resolves to utf-16-le."""
        path = self.tmpdir / "utf16le.txt"
        content = codecs.BOM_UTF16_LE + "hello\n".encode("utf-16-le")
        path.write_bytes(content)
        result = self.run_tool("inspect", "--file", path, "--encoding", "utf16-le", "--json")
        payload = json.loads(result.stdout)
        self.assertEqual(payload["encoding"], "utf-16-le")

    def test_encoding_alias_utf16_be_no_hyphen(self):
        """Test utf16-be alias (no hyphen) resolves to utf-16-be."""
        path = self.tmpdir / "utf16be.txt"
        content = codecs.BOM_UTF16_BE + "hello\n".encode("utf-16-be")
        path.write_bytes(content)
        result = self.run_tool("inspect", "--file", path, "--encoding", "utf16-be", "--json")
        payload = json.loads(result.stdout)
        self.assertEqual(payload["encoding"], "utf-16-be")

    # =========================================================================
    # Error paths and CLI edge cases
    # =========================================================================

    def test_encode_text_failure_on_gbk_with_invalid_char(self):
        """Test editing a GBK file with a character that cannot be encoded in GBK."""
        path = self.tmpdir / "gbk_invalid.txt"
        path.write_bytes(bytes.fromhex("c4 e3 ba c3 0a"))  # GBK "你好\n"
        result = self.run_tool(
            "edit", "--file", path, "--encoding", "gbk",
            "--old", "\u4f60\u597d", "--new", "\U0001f600",  # 😀 cannot be encoded in GBK
            "--json", expect=2,
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "encoding_error")

    def test_detect_encoding_auto_fails_on_unknown_binary(self):
        """Test auto-detection fails on bytes that are not UTF-8, GBK, or UTF-16."""
        path = self.tmpdir / "unknown.bin"
        # 0x80-0xBF are continuation bytes in UTF-8, invalid as start;
        # also not valid GBK start bytes for a two-byte sequence
        path.write_bytes(bytes([0x80, 0x81, 0x82, 0x83, 0x84, 0x85, 0x86, 0x87]))
        result = self.run_tool("inspect", "--file", path, "--json", expect=2)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "encoding_error")

    def test_old_and_new_base64_replace_exact_text(self):
        path = self.tmpdir / "old_new_base64.txt"
        original = 'quoted "%!"'
        replacement = """frozenset({'"', '%', '!', '\\r', '\\n'})"""
        path.write_text(original + "\n", encoding="utf-8")
        old_encoded = base64.urlsafe_b64encode(original.encode("utf-8")).decode("ascii").rstrip("=")
        new_encoded = base64.urlsafe_b64encode(replacement.encode("utf-8")).decode("ascii").rstrip("=")
        self.run_tool(
            "edit", "--file", path, "--old-base64", old_encoded,
            "--new-base64", new_encoded, "--expected-count", "1",
        )
        self.assertEqual(path.read_text(encoding="utf-8"), replacement + "\n")

    def test_base64_source_conflict_fails_before_write(self):
        path = self.tmpdir / "base64_conflict.txt"
        original = b"unchanged\n"
        path.write_bytes(original)
        self.run_tool(
            "append", "--file", path, "--text", "x", "--text-base64", "eA",
            expect=2,
        )
        self.assertEqual(path.read_bytes(), original)

    def test_text_base64_preserves_shell_sensitive_multiline_content(self):
        path = self.tmpdir / "text_base64.txt"
        path.write_bytes(b"placeholder\r\n")
        content = """'''doc'''
value = frozenset({'"', '%', '!', '\\r', '\\n', '`'})"""
        encoded = base64.urlsafe_b64encode(content.encode("utf-8")).decode("ascii").rstrip("=")
        self.run_tool(
            "replace-lines", "--file", path, "--start", "1", "--end", "1",
            "--text-base64", encoded, "--no-preserve-indent",
        )
        self.assertEqual(path.read_bytes(), (content.replace("\n", "\r\n") + "\r\n").encode("utf-8"))

    def test_ops_base64_carries_old_and_new_without_shell_parsing(self):
        path = self.tmpdir / "ops_base64.txt"
        path.write_bytes(b"before\r\nafter\r\n")
        replacement = """frozenset({'"', '%', '!', '\\r', '\\n'})"""
        operations = json.dumps([
            {"op": "edit", "old": "before", "new": replacement, "expected_count": 1}
        ], ensure_ascii=False)
        encoded = base64.urlsafe_b64encode(operations.encode("utf-8")).decode("ascii")
        self.run_tool("batch", "--file", path, "--ops-base64", encoded)
        self.assertEqual(path.read_text(encoding="utf-8"), replacement + "\nafter\n")

    def test_diff_input_stdin_and_base64(self):
        for option in ("--diff-input-stdin", "--diff-input-base64"):
            path = self.tmpdir / (option.removeprefix("--") + ".txt")
            path.write_bytes(b"alpha\nbeta\ngamma\n")
            diff = "------- SEARCH\nbeta\n=======\nBETA % ! \" \\ \u0060\n+++++++ REPLACE"
            if option.endswith("stdin"):
                self.run_tool("edit", "--file", path, option, input_text=diff)
            else:
                encoded = base64.urlsafe_b64encode(diff.encode("utf-8")).decode("ascii").rstrip("=")
                self.run_tool("edit", "--file", path, option, encoded)
            self.assertEqual(path.read_text(encoding="utf-8"), "alpha\nBETA % ! \" \\ \u0060\ngamma\n")

    def test_invalid_base64_does_not_modify_file(self):
        path = self.tmpdir / "invalid_base64.txt"
        original = b"unchanged\n"
        path.write_bytes(original)
        result = self.run_tool(
            "append", "--file", path, "--text-base64", "not*base64", "--json", expect=2,
        )
        payload = json.loads(result.stdout)
        self.assertIn("expected Base64 text", payload["error"]["message"])
        self.assertEqual(path.read_bytes(), original)

    def test_ops_stdin_batch_mode(self):
        """Test --ops-stdin reads batch JSON from stdin."""
        path = self.tmpdir / "ops_stdin.txt"
        path.write_bytes(b"foo bar\n")
        ops_json = json.dumps([
            {"op": "edit", "old": "foo", "new": "baz", "expected_count": 1}
        ])
        self.run_tool("batch", "--file", path, "--ops-stdin", input_text=ops_json)
        self.assertEqual(path.read_bytes(), b"baz bar\n")

    def test_diff_input_with_angle_bracket_markers(self):
        """Test diff-input with <<< SEARCH / === / >>> REPLACE markers."""
        path = self.tmpdir / "angle_markers.txt"
        path.write_bytes(b"alpha\nbeta\ngamma\n")
        diff = "<<< SEARCH\nbeta\n===\nBETA\n>>> REPLACE"
        self.run_tool("edit", "--file", path, "--diff-input", diff)
        self.assertEqual(path.read_bytes(), b"alpha\nBETA\ngamma\n")

    def test_diff_input_empty_search_block_skipped(self):
        """Test diff-input with an empty SEARCH block followed by a valid block."""
        path = self.tmpdir / "empty_search.txt"
        path.write_bytes(b"alpha\nbeta\ngamma\n")
        # Empty old_text block is skipped, valid block is applied
        diff = "------- SEARCH\n=======\nsomething\n+++++++ REPLACE\n------- SEARCH\nbeta\n=======\nBETA\n+++++++ REPLACE"
        self.run_tool("edit", "--file", path, "--diff-input", diff)
        self.assertEqual(path.read_bytes(), b"alpha\nBETA\ngamma\n")

    def test_diff_input_unterminated_block_applied(self):
        """Test diff-input with unterminated block (missing REPLACE marker) is still applied."""
        path = self.tmpdir / "unterminated.txt"
        path.write_bytes(b"alpha\nbeta\ngamma\n")
        # Missing >>> REPLACE at the end - should still apply
        diff = "------- SEARCH\nbeta\n=======\nBETA"
        self.run_tool("edit", "--file", path, "--diff-input", diff)
        self.assertEqual(path.read_bytes(), b"alpha\nBETA\ngamma\n")

    def test_backup_suffix_with_path_separator_fails(self):
        """Test --backup-suffix with path separator is rejected."""
        path = self.tmpdir / "baksuffix.txt"
        path.write_bytes(b"hello\n")
        result = self.run_tool(
            "edit", "--file", path, "--old", "hello", "--new", "world",
            "--backup", "--backup-suffix", "/evil.bak",
            "--json", expect=2,
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "validation_error")

    def test_backup_suffix_with_backslash_fails(self):
        """Test --backup-suffix with backslash separator is rejected."""
        path = self.tmpdir / "baksuffix2.txt"
        path.write_bytes(b"hello\n")
        result = self.run_tool(
            "edit", "--file", path, "--old", "hello", "--new", "world",
            "--backup", "--backup-suffix", "\\evil.bak",
            "--json", expect=2,
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "validation_error")

    def test_convert_gbk_to_utf8(self):
        """Test convert from GBK to UTF-8 encoding."""
        path = self.tmpdir / "gbk2utf8.txt"
        path.write_bytes(bytes.fromhex("c4 e3 ba c3 0a"))  # GBK "你好\n"
        result = self.run_tool(
            "convert", "--file", path, "--encoding", "gbk",
            "--to-encoding", "utf-8", "--json",
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["outputEncoding"], "utf-8")
        self.assertEqual(path.read_bytes(), "你好\n".encode("utf-8"))

    def test_convert_utf8_to_gbk(self):
        """Test convert from UTF-8 to GBK encoding."""
        path = self.tmpdir / "utf82gbk.txt"
        path.write_bytes("你好\n".encode("utf-8"))
        result = self.run_tool(
            "convert", "--file", path,
            "--to-encoding", "gbk", "--json",
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["outputEncoding"], "gbk")
        self.assertEqual(path.read_bytes(), bytes.fromhex("c4 e3 ba c3 0a"))

    def test_convert_utf8_to_utf16_le(self):
        """Test convert from UTF-8 to UTF-16-LE encoding (no BOM added when not in original)."""
        path = self.tmpdir / "utf82utf16.txt"
        path.write_bytes("hello\n".encode("utf-8"))
        result = self.run_tool(
            "convert", "--file", path,
            "--to-encoding", "utf-16-le", "--json",
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["outputEncoding"], "utf-16-le")
        # --to-encoding utf-16-le does not add BOM automatically
        expected = "hello\n".encode("utf-16-le")
        self.assertEqual(path.read_bytes(), expected)

    def test_strict_decode_bom_mismatch(self):
        """Test that specifying utf-8-bom encoding on a file without BOM fails."""
        path = self.tmpdir / "no_bom.txt"
        path.write_bytes(b"hello\n")
        result = self.run_tool(
            "inspect", "--file", path, "--encoding", "utf-8-bom", "--json", expect=2,
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "encoding_error")

    def test_resolve_operation_value_conflict(self):
        """Test batch operation with both 'old' and 'old_file' fails."""
        path = self.tmpdir / "op_conflict.txt"
        path.write_bytes(b"hello\n")
        old_file = self.tmpdir / "old_content.txt"
        old_file.write_bytes(b"hello")
        ops_json = json.dumps([
            {"op": "edit", "old": "hello", "old_file": str(old_file), "new": "world"}
        ])
        result = self.run_tool("batch", "--file", path, "--ops", ops_json, "--json", expect=2)
        payload = json.loads(result.stdout)
        # "batch operation uses both old and old_file" doesn't match validation keywords,
        # so it's classified as "unknown" — but the key thing is it errors out
        self.assertFalse(payload["ok"])
        self.assertIn("both", payload["error"]["message"])

    # =========================================================================
    # Internal function unit tests (direct import)
    # =========================================================================

    def _import_safe_edit(self):
        """Helper to import safe_edit module for direct function testing."""
        sys.path.insert(0, str(REPO_ROOT / "skills" / "safe-edit"))
        try:
            import safe_edit
            return safe_edit
        finally:
            sys.path.pop(0)

    def _transaction_args(self, m, *, no_lock=True):
        values = ["transaction", "--json"]
        if no_lock:
            values.append("--no-lock")
        return m.build_parser().parse_args(values)

    def _windows_handle_identity_case(self, expected_kind, include_full=True):
        import ctypes

        m = self._import_safe_edit()
        legacy = m.PreparedPathIdentity(
            device=0x12345678,
            inode=(0x12345678 << 32) | 0x90ABCDEF,
            file_type=m.stat.S_IFDIR,
        )
        full_bytes = bytes(range(16))
        full = m.PreparedPathIdentity(
            device=0x1234567890ABCDEF,
            inode=int.from_bytes(full_bytes, "little"),
            file_type=m.stat.S_IFDIR,
        )

        class FakeFunction:
            def __init__(self, implementation):
                self.implementation = implementation
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self.implementation(*args)

        def legacy_call(_handle, output):
            information = output._obj
            information.file_attributes = 0x00000010
            information.volume_serial_number = legacy.device
            information.file_index_high = legacy.inode >> 32
            information.file_index_low = legacy.inode & 0xFFFFFFFF
            return 1

        def full_call(_handle, _kind, output, _size):
            information = output._obj
            information.volume_serial_number = full.device
            for index, value in enumerate(full_bytes):
                information.file_id.identifier[index] = value
            return 1

        class FakeKernel32:
            pass

        kernel32 = FakeKernel32()
        kernel32.CreateFileW = FakeFunction(lambda *_args: 7)
        kernel32.CloseHandle = FakeFunction(lambda *_args: 1)
        kernel32.GetFileInformationByHandle = FakeFunction(legacy_call)
        if include_full:
            kernel32.GetFileInformationByHandleEx = FakeFunction(full_call)
        expected = full if expected_kind == "full" else legacy
        m._load_directory_native_bindings.cache_clear()
        try:
            with patch.object(
                ctypes, "WinDLL", return_value=kernel32, create=True
            ), patch.object(
                ctypes, "set_last_error", create=True
            ), patch.object(
                ctypes, "get_last_error", create=True, return_value=0
            ):
                actual = m._windows_directory_handle_identity(7, expected)
        finally:
            m._load_directory_native_bindings.cache_clear()
        return actual, legacy, full

    def test_windows_handle_identity_prefers_full_runtime_candidate(self):
        actual, _legacy, full = self._windows_handle_identity_case("full")
        self.assertEqual(actual, full)

    def test_windows_handle_identity_retains_legacy_runtime_candidate(self):
        actual, legacy, _full = self._windows_handle_identity_case("legacy")
        self.assertEqual(actual, legacy)

    def test_windows_handle_identity_uses_legacy_without_optional_ex(self):
        actual, legacy, _full = self._windows_handle_identity_case("legacy", include_full=False)
        self.assertEqual(actual, legacy)

    def test_process_native_bindings_are_lazy_cached_and_configured(self):
        import ctypes

        m = self._import_safe_edit()

        class FakeFunction:
            def __init__(self):
                self.argtypes = None
                self.restype = None

            def __call__(self, *_args):
                return 0

        class FakeKernel32:
            pass

        kernel32 = FakeKernel32()
        kernel32.OpenProcess = FakeFunction()
        kernel32.CloseHandle = FakeFunction()
        m._load_process_native_bindings.cache_clear()
        try:
            with patch.object(
                ctypes, "WinDLL", return_value=kernel32, create=True
            ) as win_dll:
                first = m._load_process_native_bindings()
                second = m._load_process_native_bindings()
                self.assertIs(first, second)
                self.assertEqual(win_dll.call_count, 1)
                self.assertEqual(len(first.open_process.argtypes), 3)
                self.assertEqual(len(first.close_handle.argtypes), 1)
                self.assertIsNotNone(first.open_process.restype)
                self.assertIsNotNone(first.close_handle.restype)
                m._load_process_native_bindings.cache_clear()
                third = m._load_process_native_bindings()
                self.assertIsNot(first, third)
                self.assertEqual(win_dll.call_count, 2)
        finally:
            m._load_process_native_bindings.cache_clear()

    def test_process_liveness_does_not_load_windows_bindings_on_posix(self):
        import ctypes

        m = self._import_safe_edit()
        m._load_process_native_bindings.cache_clear()
        try:
            with patch.object(ctypes, "WinDLL", create=True) as win_dll:
                with patch.object(m.os, "name", "posix"), patch.object(
                    m.os, "kill", return_value=None
                ):
                    self.assertEqual(
                        m._process_liveness(os.getpid() + 1),
                        m._PROCESS_ALIVE,
                    )
                win_dll.assert_not_called()
        finally:
            m._load_process_native_bindings.cache_clear()

    def test_lock_native_bindings_cache_types_and_signatures(self):
        import ctypes

        m = self._import_safe_edit()

        class FakeFunction:
            def __init__(self):
                self.argtypes = None
                self.restype = None

        class FakeKernel32:
            pass

        kernel32 = FakeKernel32()
        kernel32.LockFileEx = FakeFunction()
        kernel32.UnlockFileEx = FakeFunction()
        m._load_lock_native_bindings.cache_clear()
        try:
            with patch.object(
                ctypes, "WinDLL", return_value=kernel32, create=True
            ) as win_dll:
                first = m._load_lock_native_bindings()
                second = m._load_lock_native_bindings()
                self.assertIs(first, second)
                self.assertEqual(win_dll.call_count, 1)
                self.assertEqual(len(first.lock_file_ex.argtypes), 6)
                self.assertEqual(len(first.unlock_file_ex.argtypes), 5)
                self.assertIs(first.overlapped_type, second.overlapped_type)
                self.assertIsNot(first.overlapped_type(), first.overlapped_type())
                m._load_lock_native_bindings.cache_clear()
                third = m._load_lock_native_bindings()
                self.assertIsNot(first, third)
                self.assertEqual(win_dll.call_count, 2)
        finally:
            m._load_lock_native_bindings.cache_clear()

    def test_directory_native_bindings_cache_and_signatures(self):
        import ctypes

        m = self._import_safe_edit()

        class FakeFunction:
            def __init__(self):
                self.argtypes = None
                self.restype = None

        class FakeKernel32:
            pass

        kernel32 = FakeKernel32()
        for name in (
            "CreateFileW",
            "GetFileInformationByHandle",
            "GetFileInformationByHandleEx",
            "CloseHandle",
        ):
            setattr(kernel32, name, FakeFunction())
        m._load_directory_native_bindings.cache_clear()
        try:
            with patch.object(
                ctypes, "WinDLL", return_value=kernel32, create=True
            ) as win_dll:
                first = m._load_directory_native_bindings()
                second = m._load_directory_native_bindings()
                self.assertIs(first, second)
                self.assertEqual(win_dll.call_count, 1)
                self.assertEqual(len(first.create_file_w.argtypes), 7)
                self.assertEqual(len(first.get_file_information_by_handle.argtypes), 2)
                self.assertEqual(len(first.get_file_information_by_handle_ex.argtypes), 4)
                self.assertEqual(len(first.close_handle.argtypes), 1)
                self.assertIs(first.file_id_128_type, second.file_id_128_type)
                self.assertIs(first.file_id_information_type, second.file_id_information_type)
                self.assertIs(first.by_handle_file_information_type, second.by_handle_file_information_type)
                m._load_directory_native_bindings.cache_clear()
                third = m._load_directory_native_bindings()
                self.assertIsNot(first, third)
                self.assertEqual(win_dll.call_count, 2)
        finally:
            m._load_directory_native_bindings.cache_clear()

    def test_move_native_bindings_are_cached_and_configured(self):
        import ctypes

        m = self._import_safe_edit()

        class FakeFunction:
            def __init__(self):
                self.argtypes = None
                self.restype = None

        class FakeKernel32:
            pass

        kernel32 = FakeKernel32()
        kernel32.MoveFileExW = FakeFunction()
        m._load_move_native_bindings.cache_clear()
        try:
            with patch.object(
                ctypes, "WinDLL", return_value=kernel32, create=True
            ) as win_dll:
                first = m._load_move_native_bindings()
                second = m._load_move_native_bindings()
                self.assertIs(first, second)
                self.assertEqual(win_dll.call_count, 1)
                self.assertEqual(len(first.move_file_ex_w.argtypes), 3)
                self.assertIsNotNone(first.move_file_ex_w.restype)
                m._load_move_native_bindings.cache_clear()
                third = m._load_move_native_bindings()
                self.assertIsNot(first, third)
                self.assertEqual(win_dll.call_count, 2)
        finally:
            m._load_move_native_bindings.cache_clear()

    def test_posix_rename_native_bindings_cache_and_errno_each_call(self):
        import ctypes

        m = self._import_safe_edit()

        class FakeFunction:
            def __init__(self, result):
                self.result = result
                self.calls = []
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                self.calls.append(args)
                return self.result

        class FakeLibC:
            pass

        libc = FakeLibC()
        libc.renameat2 = FakeFunction(-1)
        m._load_posix_rename_native_bindings.cache_clear()
        try:
            with patch.object(ctypes, "CDLL", return_value=libc) as cdll:
                first = m._load_posix_rename_native_bindings()
                second = m._load_posix_rename_native_bindings()
                self.assertIs(first, second)
                self.assertEqual(cdll.call_count, 1)
                self.assertIs(first.renameat2, libc.renameat2)
                self.assertIsNone(first.renameatx_np)
                self.assertEqual(len(first.renameat2.argtypes), 5)
                with patch.object(ctypes, "set_errno") as set_errno, patch.object(
                    ctypes, "get_errno", side_effect=[17, 18]
                ) as get_errno:
                    for error_number in (17, 18):
                        with self.assertRaises(OSError) as context:
                            m._posix_rename_atomic(
                                1, "source", 2, "destination",
                                m._RENAME_NOREPLACE,
                                Path("source"), Path("destination"),
                            )
                        self.assertEqual(context.exception.errno, error_number)
                self.assertEqual(get_errno.call_count, 2)
                self.assertEqual(
                    [entry.args for entry in set_errno.call_args_list],
                    [(0,), (0,)],
                )
                self.assertEqual(libc.renameat2.calls[0][1], b"source")
                self.assertEqual(libc.renameat2.calls[1][3], b"destination")
                m._load_posix_rename_native_bindings.cache_clear()
                third = m._load_posix_rename_native_bindings()
                self.assertIsNot(first, third)
                self.assertEqual(cdll.call_count, 2)
        finally:
            m._load_posix_rename_native_bindings.cache_clear()

    def test_posix_rename_native_bindings_select_mac_and_report_missing(self):
        import ctypes

        m = self._import_safe_edit()

        class FakeFunction:
            def __init__(self, result=0):
                self.result = result
                self.calls = []
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                self.calls.append(args)
                return self.result

        class FakeLibC:
            pass

        mac_libc = FakeLibC()
        mac_libc.renameatx_np = FakeFunction()
        m._load_posix_rename_native_bindings.cache_clear()
        try:
            with patch.object(m.sys, "platform", "darwin"), patch.object(
                ctypes, "CDLL", return_value=mac_libc
            ):
                bindings = m._load_posix_rename_native_bindings()
                self.assertIsNone(bindings.renameat2)
                self.assertIs(bindings.renameatx_np, mac_libc.renameatx_np)
                m._posix_rename_atomic(
                    1, "source", 2, "destination", 999,
                    Path("source"), Path("destination"),
                )
                self.assertEqual(mac_libc.renameatx_np.calls[0][-1], m._RENAME_MAC_EXCL)
        finally:
            m._load_posix_rename_native_bindings.cache_clear()

        missing_libc = FakeLibC()
        m._load_posix_rename_native_bindings.cache_clear()
        try:
            with patch.object(m.sys, "platform", "linux"), patch.object(
                ctypes, "CDLL", return_value=missing_libc
            ):
                bindings = m._load_posix_rename_native_bindings()
                self.assertIsNone(bindings.renameat2)
                self.assertIsNone(bindings.renameatx_np)
                with self.assertRaisesRegex(
                    m.SafeEditError,
                    "this POSIX platform lacks renameat2/renameatx_np; refusing an unsafe transaction pathname replacement",
                ):
                    m._posix_rename_atomic(
                        1, "source", 2, "destination",
                        m._RENAME_NOREPLACE,
                        Path("source"), Path("destination"),
                    )
        finally:
            m._load_posix_rename_native_bindings.cache_clear()

    def test_posix_rename_native_bindings_missing_mac_symbol_keeps_mac_error(self):
        import ctypes

        m = self._import_safe_edit()

        class FakeLibC:
            pass

        m._load_posix_rename_native_bindings.cache_clear()
        try:
            with patch.object(m.sys, "platform", "darwin"), patch.object(
                ctypes, "CDLL", return_value=FakeLibC()
            ):
                bindings = m._load_posix_rename_native_bindings()
                self.assertIsNone(bindings.renameat2)
                self.assertIsNone(bindings.renameatx_np)
                with self.assertRaisesRegex(
                    m.SafeEditError,
                    "macOS renameatx_np is unavailable; refusing an unsafe transaction pathname replacement",
                ):
                    m._posix_rename_atomic(
                        1, "source", 2, "destination",
                        m._RENAME_NOREPLACE,
                        Path("source"), Path("destination"),
                    )
        finally:
            m._load_posix_rename_native_bindings.cache_clear()

    def test_windows_process_liveness_native_error_slots_and_close(self):
        import ctypes

        m = self._import_safe_edit()

        class SequenceFunction:
            def __init__(self, values):
                self.values = list(values)
                self.calls = []

            def __call__(self, *args):
                self.calls.append(args)
                return self.values.pop(0)

        open_process = SequenceFunction([0, 0, 99])
        close_handle = SequenceFunction([1])
        bindings = m._ProcessNativeBindings(
            object(), open_process, close_handle
        )
        test_pids = [
            pid for pid in range(1, 5) if pid != os.getpid()
        ][:3]
        with patch.object(m.os, "name", "nt"), patch.object(
            m, "_load_process_native_bindings", return_value=bindings
        ), patch.object(
            ctypes, "set_last_error", create=True
        ) as set_last_error, patch.object(
            ctypes,
            "get_last_error",
            side_effect=[87, 5],
            create=True,
        ) as get_last_error:
            self.assertEqual(
                m._process_liveness(test_pids[0]), m._PROCESS_DEAD
            )
            self.assertEqual(
                m._process_liveness(test_pids[1]), m._PROCESS_UNKNOWN
            )
            self.assertEqual(
                m._process_liveness(test_pids[2]), m._PROCESS_ALIVE
            )

        self.assertEqual(len(open_process.calls), 3)
        self.assertEqual(len(close_handle.calls), 1)
        self.assertEqual(close_handle.calls[0][0].value, 99)
        self.assertEqual(set_last_error.call_count, 3)
        self.assertEqual(get_last_error.call_count, 2)
        self.assertTrue(
            all(call.args == (0,) for call in set_last_error.call_args_list)
        )

    def test_windows_lock_native_results_state_and_error_slots(self):
        import ctypes
        import types

        m = self._import_safe_edit()

        class Overlapped(ctypes.Structure):
            _fields_ = [("marker", ctypes.c_int)]

        class SequenceFunction:
            def __init__(self, values):
                self.values = list(values)
                self.calls = []

            def __call__(self, *args):
                self.calls.append(args)
                return self.values.pop(0)

        lock_file_ex = SequenceFunction([1, 0, 0])
        unlock_file_ex = SequenceFunction([1])
        bindings = m._LockNativeBindings(
            object(), Overlapped, lock_file_ex, unlock_file_ex
        )
        fake_msvcrt = types.SimpleNamespace(
            get_osfhandle=lambda fd: fd + 1000
        )
        with patch.object(m.os, "name", "nt"), patch.dict(
            sys.modules, {"msvcrt": fake_msvcrt}
        ), patch.object(
            m, "_load_lock_native_bindings", return_value=bindings
        ), patch.object(
            ctypes, "set_last_error", create=True
        ) as set_last_error, patch.object(
            ctypes,
            "get_last_error",
            side_effect=[33, 5],
            create=True,
        ) as get_last_error, patch.object(
            ctypes,
            "WinError",
            side_effect=lambda code: OSError(code, f"native-{code}"),
            create=True,
        ):
            locked, platform_state = m._try_lock_kernel_fd(7)
            self.assertTrue(locked)
            self.assertIsInstance(platform_state, Overlapped)

            locked, busy_state = m._try_lock_kernel_fd(8)
            self.assertFalse(locked)
            self.assertIsNone(busy_state)

            with self.assertRaisesRegex(
                m.SafeEditError, "kernel file locking failed"
            ):
                m._try_lock_kernel_fd(9)

            m._unlock_kernel_fd(7, platform_state)

        self.assertEqual(len(lock_file_ex.calls), 3)
        self.assertEqual(len(unlock_file_ex.calls), 1)
        self.assertIs(
            unlock_file_ex.calls[0][-1]._obj,
            platform_state,
        )
        self.assertIs(type(platform_state), bindings.overlapped_type)
        self.assertEqual(set_last_error.call_count, 4)
        self.assertEqual(get_last_error.call_count, 2)
        self.assertTrue(
            all(call.args == (0,) for call in set_last_error.call_args_list)
        )

    def test_windows_directory_and_move_native_error_mapping(self):
        import ctypes

        m = self._import_safe_edit()

        class SequenceFunction:
            def __init__(self, values):
                self.values = list(values)
                self.calls = []

            def __call__(self, *args):
                self.calls.append(args)
                return self.values.pop(0)

        invalid_handle = ctypes.c_void_p(-1).value
        create_file_w = SequenceFunction([invalid_handle])
        close_handle = SequenceFunction([0])
        directory_bindings = m._DirectoryNativeBindings(
            object(),
            create_file_w,
            SequenceFunction([]),
            None,
            close_handle,
            object,
            object,
            object,
        )
        with patch.object(
            m,
            "_load_directory_native_bindings",
            return_value=directory_bindings,
        ), patch.object(
            ctypes, "set_last_error", create=True
        ) as directory_set_last_error, patch.object(
            ctypes,
            "get_last_error",
            side_effect=[5, 6],
            create=True,
        ), patch.object(
            ctypes,
            "WinError",
            side_effect=lambda code: OSError(code, f"native-{code}"),
            create=True,
        ):
            with self.assertRaisesRegex(
                m.SafeEditError, "cannot pin directory"
            ):
                m._open_windows_directory_handle(Path("directory"))
            with self.assertRaises(OSError) as close_context:
                m._close_windows_handle(77)

        self.assertEqual(close_context.exception.errno, 6)
        self.assertEqual(directory_set_last_error.call_count, 2)
        self.assertTrue(
            all(
                call.args == (0,)
                for call in directory_set_last_error.call_args_list
            )
        )

        move_file_ex_w = SequenceFunction([1, 0, 0, 0])
        move_bindings = m._MoveNativeBindings(object(), move_file_ex_w)
        source = Path("source.txt")
        destination = Path("destination.txt")
        with patch.object(
            m, "_load_move_native_bindings", return_value=move_bindings
        ), patch.object(
            ctypes, "set_last_error", create=True
        ) as move_set_last_error, patch.object(
            ctypes,
            "get_last_error",
            side_effect=[2, 183, 5],
            create=True,
        ) as move_get_last_error, patch.object(
            ctypes,
            "WinError",
            side_effect=lambda code: OSError(code, f"native-{code}"),
            create=True,
        ):
            m._windows_move_noreplace(source, destination)
            with self.assertRaises(FileNotFoundError) as missing_context:
                m._windows_move_noreplace(source, destination)
            with self.assertRaises(FileExistsError) as exists_context:
                m._windows_move_noreplace(source, destination)
            with self.assertRaises(OSError) as other_context:
                m._windows_move_noreplace(source, destination)

        self.assertEqual(missing_context.exception.errno, errno.ENOENT)
        self.assertEqual(missing_context.exception.filename, str(source))
        self.assertEqual(exists_context.exception.errno, errno.EEXIST)
        self.assertEqual(
            exists_context.exception.filename, str(destination)
        )
        self.assertEqual(other_context.exception.errno, 5)
        self.assertEqual(other_context.exception.filename, str(source))
        self.assertEqual(move_set_last_error.call_count, 4)
        self.assertEqual(move_get_last_error.call_count, 3)
        self.assertTrue(
            all(call.args == (0,) for call in move_set_last_error.call_args_list)
        )

    def test_capability_process_cache_ttl_and_copy_isolation(self):
        m = self._import_safe_edit()

        def capability(label):
            return {
                "directoryWritable": True,
                "canWriteTmp": True,
                "canCreateLock": True,
                "executionMode": "full",
                "suggestions": [label],
            }

        m.clear_fs_capability_cache()
        try:
            with patch.object(
                m,
                "check_fs_capability",
                side_effect=[capability("first"), capability("refreshed")],
            ) as probe, patch.object(
                m.time, "monotonic", side_effect=[10.0, 11.0, 13.0]
            ):
                first_args = m.argparse.Namespace()
                first = m._cached_fs_capability(
                    first_args, str(self.tmpdir / "first.txt")
                )
                first["suggestions"].append("caller mutation")
                first["directoryWritable"] = False

                cached = m._cached_fs_capability(
                    m.argparse.Namespace(), str(self.tmpdir / "second.txt")
                )
                self.assertEqual(cached["suggestions"], ["first"])
                self.assertTrue(cached["directoryWritable"])

                refreshed = m._cached_fs_capability(
                    m.argparse.Namespace(), str(self.tmpdir / "third.txt")
                )

            self.assertEqual(probe.call_count, 2)
            self.assertEqual(refreshed["suggestions"], ["refreshed"])
            self.assertEqual(
                first_args._fs_capability_cache[
                    m._fs_capability_cache_key(
                        str(self.tmpdir / "first.txt")
                    )
                ]["suggestions"],
                ["first"],
            )
        finally:
            m.clear_fs_capability_cache()

    def test_capability_process_cache_evicts_oldest_entry(self):
        m = self._import_safe_edit()

        def capability_for(target):
            return {
                "directoryWritable": True,
                "canWriteTmp": True,
                "canCreateLock": True,
                "executionMode": "full",
                "suggestions": [str(target)],
            }

        targets = [
            self.tmpdir / name / "target.txt"
            for name in ("cache-a", "cache-b", "cache-c")
        ]
        m.clear_fs_capability_cache()
        try:
            with patch.object(
                m, "_FS_CAPABILITY_CACHE_MAX_ENTRIES", 2
            ), patch.object(
                m, "_FS_CAPABILITY_TTL_SECONDS", 100.0
            ), patch.object(
                m.time, "monotonic", side_effect=[0.0, 1.0, 2.0, 3.0]
            ), patch.object(
                m,
                "check_fs_capability",
                side_effect=capability_for,
            ) as probe:
                for target in targets:
                    m._cached_fs_capability(
                        m.argparse.Namespace(), str(target)
                    )
                m._cached_fs_capability(
                    m.argparse.Namespace(), str(targets[0])
                )

            self.assertEqual(probe.call_count, 4)
            self.assertEqual(len(m._FS_CAPABILITY_CACHE), 2)
            self.assertIn(
                m._fs_capability_cache_key(str(targets[0])),
                m._FS_CAPABILITY_CACHE,
            )
            self.assertIn(
                m._fs_capability_cache_key(str(targets[2])),
                m._FS_CAPABILITY_CACHE,
            )
        finally:
            m.clear_fs_capability_cache()

    def test_capability_invalidation_clears_process_and_local_cache(self):
        m = self._import_safe_edit()
        target = str(self.tmpdir / "invalidate.txt")
        key = m._fs_capability_cache_key(target)
        value = {
            "directoryWritable": True,
            "canWriteTmp": True,
            "canCreateLock": True,
            "executionMode": "full",
            "suggestions": [],
        }
        args = m.argparse.Namespace(
            _fs_capability_cache={key: m._copy_fs_capability(value)}
        )
        m.clear_fs_capability_cache()
        try:
            m._FS_CAPABILITY_CACHE[key] = (
                time.monotonic() + 60.0,
                m._copy_fs_capability(value),
            )
            m._invalidate_fs_capability(target, args)
            self.assertNotIn(key, m._FS_CAPABILITY_CACHE)
            self.assertNotIn(key, args._fs_capability_cache)
        finally:
            m.clear_fs_capability_cache()
    def _edit_transaction_payload(self, target):
        original = b"alpha\n"
        return {
            "files": [
                {
                    "file": str(target),
                    "action": "edit",
                    "expectedSha256": hashlib.sha256(
                        original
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
        }

    def _create_transaction_payload(self, target, text="owned"):
        return {
            "files": [
                {
                    "file": str(target),
                    "action": "create",
                    "text": text,
                    "encoding": "utf-8",
                    "lineEnding": "lf",
                }
            ]
        }

    def test_visualize_whitespace_format(self):
        """Test visualize_whitespace converts whitespace to visible symbols."""
        m = self._import_safe_edit()
        result = m.visualize_whitespace("\thello world\r\n")
        self.assertIn("[TAB]", result)
        self.assertIn("[SP]", result)
        self.assertIn("[CR]", result)
        self.assertIn("[LF]", result)

    def test_find_closest_match_empty_pattern(self):
        """Test find_closest_match returns None for empty pattern."""
        m = self._import_safe_edit()
        self.assertIsNone(m.find_closest_match("some text", ""))

    def test_find_closest_match_empty_text(self):
        """Test find_closest_match returns None for empty text."""
        m = self._import_safe_edit()
        self.assertIsNone(m.find_closest_match("", "pattern"))

    def test_find_closest_match_none_inputs(self):
        """Test find_closest_match returns None when either arg is falsy."""
        m = self._import_safe_edit()
        self.assertIsNone(m.find_closest_match("text", ""))
        self.assertIsNone(m.find_closest_match("", "text"))

    def test_find_closest_match_caches_repeated_lines(self):
        m = self._import_safe_edit()
        sequence_matcher = m.difflib.SequenceMatcher
        calls = 0

        def counted_matcher(*args, **kwargs):
            nonlocal calls
            calls += 1
            return sequence_matcher(*args, **kwargs)

        with patch.object(m.difflib, "SequenceMatcher", side_effect=counted_matcher):
            result = m.find_closest_match(
                "ordinary generated line\n" * 1000,
                "zzzzzzzzzz",
            )
        self.assertIsNone(result)
        self.assertEqual(calls, 1)

    def test_find_closest_match_skips_disjoint_multiline_windows(self):
        m = self._import_safe_edit()
        sequence_matcher = m.difflib.SequenceMatcher
        calls = 0

        def counted_matcher(*args, **kwargs):
            nonlocal calls
            calls += 1
            return sequence_matcher(*args, **kwargs)

        with patch.object(m.difflib, "SequenceMatcher", side_effect=counted_matcher):
            result = m.find_closest_match(
                "ordinary generated line\n" * 1000,
                "missing one\nmissing two\nmissing three",
            )
        self.assertIsNone(result)
        self.assertEqual(calls, 0)

    def test_find_closest_match_multiline_shared_line(self):
        m = self._import_safe_edit()
        result = m.find_closest_match(
            "beta\ngamma\nalpha\nbeta\nsame\ndelta\nbeta",
            "delta\nbeta\ngamma",
        )
        self.assertEqual(result, (1, "beta\ngamma\nalpha"))

    def test_fuzzy_workers_parser(self):
        m = self._import_safe_edit()
        self.assertEqual(m.parse_fuzzy_workers("auto"), "auto")
        self.assertEqual(m.parse_fuzzy_workers("1"), 1)
        self.assertEqual(m.parse_fuzzy_workers("8"), 8)
        for invalid in ("0", "9", "two"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(m.argparse.ArgumentTypeError):
                    m.parse_fuzzy_workers(invalid)

    def test_choose_fuzzy_worker_plan(self):
        m = self._import_safe_edit()
        heavy = m.FuzzyWorkload(
            text_storage_bytes=9 * 1024 * 1024,
            line_count=100000,
            pattern_line_count=1,
            candidate_count=100000,
            comparison_units=20000000,
            unique_line_count=4097,
        )
        light = m.FuzzyWorkload(
            text_storage_bytes=9 * 1024 * 1024,
            line_count=100000,
            pattern_line_count=1,
            candidate_count=100000,
            comparison_units=100,
            unique_line_count=1,
        )

        self.assertEqual(
            m.choose_fuzzy_worker_plan("auto", heavy, logical_cpus=16),
            m.FuzzyWorkerPlan(4, "auto-heavy"),
        )
        self.assertEqual(
            m.choose_fuzzy_worker_plan("auto", light, logical_cpus=16).workers,
            1,
        )
        self.assertEqual(
            m.choose_fuzzy_worker_plan("auto", heavy, logical_cpus=3).workers,
            1,
        )
        self.assertEqual(
            m.choose_fuzzy_worker_plan(2, light, logical_cpus=16).workers,
            2,
        )

    def test_fuzzy_workload_extrapolates_high_diversity(self):
        m = self._import_safe_edit()
        lines = [f"{index:04x}" + ("x" * 96) for index in range(5000)]
        workload = m._build_fuzzy_workload(
            "\n".join(lines), lines, ("z" * 100,)
        )
        self.assertGreater(workload.comparison_units, 40_000_000)

    def test_parallel_fuzzy_process_pool_executes(self):
        m = self._import_safe_edit()
        module_dir = str(REPO_ROOT / "skills" / "safe-edit")
        sys.path.insert(0, module_dir)
        try:
            outcomes = m._run_parallel_fuzzy_tasks(
                [(["target"], ("target",), 0, 7)],
                2,
            )
        finally:
            sys.path.pop(0)
        self.assertEqual(outcomes, [(1, 1.0, 7)])

    def test_parallel_fuzzy_avoids_unhelpful_processes(self):
        m = self._import_safe_edit()
        no_pool = AssertionError("fuzzy pool should not start")
        with patch.object(m, "_FUZZY_AUTO_MIN_TEXT_BYTES", 1):
            with patch.object(
                m, "_run_parallel_fuzzy_tasks", side_effect=no_pool
            ):
                repeated = m.find_closest_match_parallel(
                    "same\n" * 32,
                    "changed\nsame\nsame",
                    "auto",
                )
                lines = [f"line-{index}" for index in range(20)]
                large_pattern = m.find_closest_match_parallel(
                    "\n".join(lines),
                    "\n".join(lines[:15]),
                    4,
                )
        self.assertEqual(repeated, (1, "same\nsame\nsame"))
        self.assertEqual(large_pattern, (1, "\n".join(lines[:15])))

    def test_parallel_fuzzy_preserves_global_priority_and_crlf(self):
        m = self._import_safe_edit()
        text = (
            "a\r\nb\r\nx\r\nseparator\r\n"
            "  a  \r\n\tb\r\nc  \r\n"
        )
        pattern = "a\nb\nc"

        def run_in_process(tasks, _workers):
            return [m._fuzzy_chunk_worker(task) for task in tasks]

        with patch.object(
            m,
            "_run_parallel_fuzzy_tasks",
            side_effect=run_in_process,
        ) as runner:
            parallel = m.find_closest_match_parallel(text, pattern, 3)

        self.assertEqual(parallel, m.find_closest_match(text, pattern))
        self.assertEqual(parallel, (5, "  a  \r\n\tb\r\nc  "))
        self.assertEqual(runner.call_count, 1)

    def test_parallel_fuzzy_falls_back_after_pool_failure(self):
        m = self._import_safe_edit()
        text = "a\nb\nx\nseparator\na\nb\nc\n"
        pattern = "a\nb\nc"
        with patch.object(
            m,
            "_run_parallel_fuzzy_tasks",
            side_effect=OSError("process creation failed"),
        ):
            result = m.find_closest_match_parallel(text, pattern, 2)
        self.assertEqual(result, m.find_closest_match(text, pattern))

    def test_exact_auto_match_does_not_start_fuzzy_workers(self):
        m = self._import_safe_edit()
        operation = {"old": "target", "new": "done"}
        with patch.object(
            m,
            "_run_parallel_fuzzy_tasks",
            side_effect=AssertionError("fuzzy pool should not start"),
        ):
            result, changed, strategy = m.apply_literal_edit_cascade(
                "target\n",
                operation,
                "\n",
                fuzzy=True,
                fuzzy_workers=4,
            )
        self.assertEqual((result, changed, strategy), ("done\n", 1, "exact"))

    def test_fuzzy_workers_cli_processes(self):
        path = self.tmpdir / "fuzzy_workers_processes.txt"
        path.write_bytes(
            b"prefix\r\n"
            b"def calculate(price, qty):\r\n"
            b"value = price * qty\r\n"
            b"return value\r\n"
            b"suffix\r\n"
        )
        result = self.run_tool(
            "edit",
            "--file",
            path,
            "--old",
            "def calculate(cost, qty):\nvalue = price * qty\nreturn value",
            "--new",
            "done",
            "--auto-match",
            "--fuzzy",
            "--fuzzy-workers",
            "2",
            "--expected-count",
            "1",
            "--json",
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["operations"][0]["matchStrategy"], "fuzzy")
        self.assertEqual(payload["matchOptions"]["fuzzyWorkers"], 2)
        self.assertEqual(path.read_bytes(), b"prefix\r\ndone\r\nsuffix\r\n")

    def test_extract_nearby_content_no_match(self):
        """Test extract_nearby_content returns None when no close match found."""
        m = self._import_safe_edit()
        result = m.extract_nearby_content("hello world\nfoo bar\n", "zzzzzzzz")
        self.assertIsNone(result)

    def test_classify_error_type_priority(self):
        """Test classify_error_type returns correct type for overlapping patterns."""
        m = self._import_safe_edit()
        # "was not found" should match match_not_found before validation_error
        self.assertEqual(m.classify_error_type("old text was not found"), "match_not_found")
        # "not found" + "refusing" should match match_not_found
        self.assertEqual(m.classify_error_type("pattern not found, refusing"), "match_not_found")
        # "anchor pattern" + "not found" should match match_not_found
        self.assertEqual(m.classify_error_type("anchor pattern not found"), "match_not_found")
        # "anchor pattern found" + "times" should match match_ambiguous
        self.assertEqual(m.classify_error_type("anchor pattern found 3 times"), "match_ambiguous")
        # "expected" + "occurrence" should match match_count_mismatch
        self.assertEqual(m.classify_error_type("expected 2 occurrence(s)"), "match_count_mismatch")
        # "expected" + "match" + "found" should match match_count_mismatch
        self.assertEqual(m.classify_error_type("expected 1 match, found 2"), "match_count_mismatch")
        # "decode" should match encoding_error
        self.assertEqual(m.classify_error_type("failed to decode as utf-8"), "encoding_error")
        # "unsupported" should match validation_error
        self.assertEqual(m.classify_error_type("unsupported encoding: foo"), "encoding_error")
        # "file not found" should match file_error
        self.assertEqual(m.classify_error_type("file not found: test.txt"), "file_error")
        # stale-hash messages should match hash_mismatch
        self.assertEqual(
            m.classify_error_type("SHA-256 mismatch: expected aaa, actual bbb"),
            "hash_mismatch",
        )
        self.assertEqual(
            m.classify_error_type("target changed after transaction prevalidation: f"),
            "hash_mismatch",
        )
        self.assertEqual(
            m.classify_error_type("file changed while remove-file was verifying it"),
            "hash_mismatch",
        )

    def test_set_final_newline_invalid_mode(self):
        """Test set_final_newline raises SafeEditError for invalid mode."""
        m = self._import_safe_edit()
        with self.assertRaises(m.SafeEditError):
            m.set_final_newline("hello\n", "invalid_mode", "\n")

    def test_linear_post_transforms_preserve_semantics(self):
        m = self._import_safe_edit()
        self.assertEqual(
            m.trim_trailing_whitespace("a  \r\nb\t\rc \n d\t"),
            "a\r\nb\rc\n d",
        )
        self.assertEqual(
            m.set_final_newline("payload\r\n\r\n\n\r", "strip", "\n"),
            "payload",
        )

    def test_trim_long_internal_whitespace_is_linear(self):
        m = self._import_safe_edit()
        text = "left" + (" " * 40000) + "right\ntrim me  \n"
        started = time.perf_counter()
        result = m.trim_trailing_whitespace(text)
        elapsed = time.perf_counter() - started

        self.assertEqual(
            result,
            "left" + (" " * 40000) + "right\ntrim me\n",
        )
        self.assertLess(elapsed, 1.0)

    def test_trim_trailing_whitespace_randomized_differential(self):
        m = self._import_safe_edit()
        rng = __import__("random").Random(0x5AFE)
        characters = "abXYZ \t\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029\u00a0"
        for index in range(20000):
            text = "".join(
                rng.choice(characters) for _ in range(rng.randrange(120))
            )
            expected = m._TRAILING_WHITESPACE_RE.sub("", text)
            self.assertEqual(
                m.trim_trailing_whitespace(text),
                expected,
                f"random trim case {index}",
            )

    def test_trim_trailing_whitespace_runs_eol_and_identity(self):
        m = self._import_safe_edit()
        clean = "prefix\r\nsuffix\u2028tail"
        self.assertIs(m.trim_trailing_whitespace(clean), clean)

        for run_length in (1, 4, 5, 100000):
            for character in (" ", "\t"):
                for line_end in ("\n", "\r", "\r\n"):
                    text = "head" + (character * run_length) + line_end + "tail"
                    self.assertEqual(
                        m.trim_trailing_whitespace(text),
                        "head" + line_end + "tail",
                        (run_length, repr(character), repr(line_end)),
                    )

        for pair in (" \t", "\t "):
            for run_length in (1, 4, 5, 100000):
                mixed_run = "".join(
                    pair[index % 2] for index in range(run_length)
                )
                for line_end in ("\n", "\r", "\r\n", ""):
                    if line_end:
                        text = "head" + mixed_run + line_end + "tail"
                        expected = "head" + line_end + "tail"
                    else:
                        text = "head" + mixed_run
                        expected = "head"
                    self.assertEqual(
                        m.trim_trailing_whitespace(text),
                        expected,
                        (repr(pair), run_length, repr(line_end)),
                    )
        mixed = "a \r\nb\t\rc \n d\t\v\f\x85\u2028\u2029\u00a0"
        self.assertEqual(
            m.trim_trailing_whitespace(mixed),
            "a\r\nb\rc\n d\t\v\f\x85\u2028\u2029\u00a0",
        )

    def test_append_and_prepend_bypass_full_line_split(self):
        m = self._import_safe_edit()
        operations = [
            {"op": "append", "text": "tail"},
            {"op": "prepend", "text": "head"},
        ]
        with patch.object(
            m,
            "_split_keepends_records",
            side_effect=AssertionError("full text should not be split"),
        ):
            result, summaries = m.apply_operations("base", operations, "\n")

        self.assertEqual(result, "head\nbase\ntail")
        self.assertEqual([item["changed"] for item in summaries], [1, 1])

    def test_closest_match_caches_repeated_windows(self):
        m = self._import_safe_edit()
        text = "same\n" * 100
        pattern = "changed\nsame\nsame"
        with patch.object(
            m.difflib,
            "SequenceMatcher",
            wraps=m.difflib.SequenceMatcher,
        ) as matcher_mock:
            result = m.find_closest_match(text, pattern)

        self.assertEqual(result, (1, "same\nsame\nsame"))
        # One matcher selects the window; one computes the final true score.
        self.assertEqual(matcher_mock.call_count, 2)

    def test_json_match_failure_reuses_loaded_text(self):
        m = self._import_safe_edit()
        path = self.tmpdir / "diagnostic_reuse.txt"
        path.write_bytes(b"present\n")
        stdout = io.StringIO()

        with (
            patch.object(m, "read_target", wraps=m.read_target) as read_mock,
            patch("sys.stdout", stdout),
        ):
            result = m.main([
                "edit",
                "--file",
                str(path),
                "--old",
                "missing",
                "--new",
                "changed",
                "--json",
                "--no-lock",
            ])

        self.assertEqual(result, 2)
        self.assertEqual(read_mock.call_count, 1)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["error"]["type"], "match_not_found")

    def test_make_backup_path_with_slash_fails(self):
        """Test make_backup_path rejects path separators in suffix."""
        m = self._import_safe_edit()
        path = Path(self.tmpdir / "test.txt")
        path.write_bytes(b"hello\n")
        with self.assertRaises(m.SafeEditError):
            m.make_backup_path(path, None, "/evil.bak")

    def test_make_backup_path_with_backslash_fails(self):
        """Test make_backup_path rejects backslash in suffix."""
        m = self._import_safe_edit()
        path = Path(self.tmpdir / "test2.txt")
        path.write_bytes(b"hello\n")
        with self.assertRaises(m.SafeEditError):
            m.make_backup_path(path, None, "\\evil.bak")

    def test_find_context_anchor_with_regex_special_chars(self):
        """Test find_context_anchor treats pattern as literal, not regex."""
        m = self._import_safe_edit()
        # Pattern with regex special chars should be matched literally
        text = "func(*args, **kwargs)\nother line\n"
        result = m.find_context_anchor(text, "*args, **kwargs")
        self.assertEqual(result, 1)  # Found on line 1

    def test_find_context_anchor_dot_star(self):
        """Test find_context_anchor with .* pattern is literal match."""
        m = self._import_safe_edit()
        text = "some text\npattern: .*\nother\n"
        # ".*" should match literally, not as regex
        result = m.find_context_anchor(text, ".*")
        self.assertEqual(result, 2)  # Found on line 2

    def test_parse_regex_flags_combined(self):
        """Test parse_regex_flags with combined flags."""
        m = self._import_safe_edit()
        import re
        flags = m.parse_regex_flags("ims")
        self.assertEqual(flags, re.IGNORECASE | re.MULTILINE | re.DOTALL)

    def test_parse_regex_flags_with_separator(self):
        """Test parse_regex_flags with comma/space separators."""
        m = self._import_safe_edit()
        import re
        flags = m.parse_regex_flags("i, m")
        self.assertEqual(flags, re.IGNORECASE | re.MULTILINE)

    def test_parse_regex_flags_invalid_char(self):
        """Test parse_regex_flags raises on invalid character."""
        m = self._import_safe_edit()
        with self.assertRaises(m.SafeEditError):
            m.parse_regex_flags("z")

    def test_apply_operation_unknown_op(self):
        """Test apply_operation raises SafeEditError for unknown op."""
        m = self._import_safe_edit()
        with self.assertRaises(m.SafeEditError):
            m.apply_operation("hello\n", {"op": "nonsense"}, "\n")

    def test_normalize_encoding_underscore_to_hyphen(self):
        """Test normalize_encoding converts underscores to hyphens."""
        m = self._import_safe_edit()
        self.assertEqual(m.normalize_encoding("utf_8"), "utf-8")
        self.assertEqual(m.normalize_encoding("UTF_8_BOM"), "utf-8-bom")

    def test_normalize_encoding_none_defaults_to_auto(self):
        """Test normalize_encoding returns 'auto' for None input."""
        m = self._import_safe_edit()
        self.assertEqual(m.normalize_encoding(None), "auto")

    def test_strict_decode_bom_missing(self):
        """Test strict_decode fails when BOM is expected but missing."""
        m = self._import_safe_edit()
        info = m.EncodingInfo("utf-8-bom", "utf-8", codecs.BOM_UTF8)
        with self.assertRaises(m.SafeEditError):
            m.strict_decode(b"hello\n", info)

    def test_detect_encoding_auto_empty_file(self):
        """Test detect_encoding auto mode returns utf-8 for empty file."""
        m = self._import_safe_edit()
        result = m.detect_encoding(b"", "auto")
        self.assertEqual(result.name, "utf-8")

    def test_detect_encoding_auto_utf8_bom(self):
        """Test detect_encoding auto detects UTF-8 BOM."""
        m = self._import_safe_edit()
        result = m.detect_encoding(codecs.BOM_UTF8 + b"hello\n", "auto")
        self.assertEqual(result.name, "utf-8-bom")
        self.assertEqual(result.bom, codecs.BOM_UTF8)

    def test_detect_encoding_auto_utf16_le_bom(self):
        """Test detect_encoding auto detects UTF-16 LE BOM."""
        m = self._import_safe_edit()
        result = m.detect_encoding(codecs.BOM_UTF16_LE + "hello\n".encode("utf-16-le"), "auto")
        self.assertEqual(result.name, "utf-16-le")

    def test_detect_encoding_auto_utf16_be_bom(self):
        """Test detect_encoding auto detects UTF-16 BE BOM."""
        m = self._import_safe_edit()
        result = m.detect_encoding(codecs.BOM_UTF16_BE + "hello\n".encode("utf-16-be"), "auto")
        self.assertEqual(result.name, "utf-16-be")

    def test_detect_encoding_auto_plain_utf8(self):
        """Test detect_encoding auto detects plain UTF-8 (no BOM)."""
        m = self._import_safe_edit()
        result = m.detect_encoding(b"hello world\n", "auto")
        self.assertEqual(result.name, "utf-8")
        self.assertEqual(result.bom, b"")

    def test_detect_and_decode_reuses_auto_decode_result(self):
        m = self._import_safe_edit()
        with patch.object(m, "strict_decode", side_effect=AssertionError):
            encoding, text = m.detect_and_decode(b"hello world\n", "auto")
        self.assertEqual(encoding.name, "utf-8")
        self.assertEqual(text, "hello world\n")

    def test_detect_encoding_auto_gbk(self):
        """Test detect_encoding auto falls back to GBK for non-UTF-8 CJK."""
        m = self._import_safe_edit()
        # GBK-encoded Chinese text is not valid UTF-8
        result = m.detect_encoding(bytes.fromhex("c4 e3 ba c3 0a"), "auto")
        self.assertEqual(result.name, "gbk")

    def test_detect_encoding_auto_all_fail(self):
        """Test detect_encoding auto raises SafeEditError for undetectable bytes."""
        m = self._import_safe_edit()
        # Bytes that are not valid UTF-8, not valid GBK, not UTF-16
        with self.assertRaises(m.SafeEditError) as ctx:
            m.detect_encoding(bytes([0x80, 0x81, 0x82, 0x83, 0x84, 0x85, 0x86, 0x87]), "auto")
        self.assertIn("auto-detect", str(ctx.exception))

    def test_looks_like_utf16_without_bom_short_data(self):
        """Test looks_like_utf16_without_bom returns None for data < 4 bytes."""
        m = self._import_safe_edit()
        self.assertIsNone(m.looks_like_utf16_without_bom(b"\x00"))
        self.assertIsNone(m.looks_like_utf16_without_bom(b"\x00\x00"))
        self.assertIsNone(m.looks_like_utf16_without_bom(b""))

    def test_looks_like_utf16_without_bom_le(self):
        """Test looks_like_utf16_without_bom detects UTF-16 LE without BOM."""
        m = self._import_safe_edit()
        # UTF-16 LE: ASCII chars followed by \x00
        data = "hello\n".encode("utf-16-le")
        result = m.looks_like_utf16_without_bom(data)
        self.assertIsNotNone(result)
        self.assertEqual(result.name, "utf-16-le")

    def test_looks_like_utf16_without_bom_be(self):
        """Test looks_like_utf16_without_bom detects UTF-16 BE without BOM."""
        m = self._import_safe_edit()
        # UTF-16 BE: \x00 followed by ASCII chars
        data = "hello\n".encode("utf-16-be")
        result = m.looks_like_utf16_without_bom(data)
        self.assertIsNotNone(result)
        self.assertEqual(result.name, "utf-16-be")

    def test_looks_like_utf16_without_bom_plain_ascii(self):
        """Test looks_like_utf16_without_bom returns None for plain ASCII."""
        m = self._import_safe_edit()
        self.assertIsNone(m.looks_like_utf16_without_bom(b"hello world this is plain ascii\n"))

    def test_normalize_for_match_no_flags(self):
        """Test normalize_for_match returns text unchanged when no flags set."""
        m = self._import_safe_edit()
        text = "  hello\r\nworld  "
        self.assertEqual(m.normalize_for_match(text), text)

    def test_normalize_for_match_ignore_indent(self):
        """Test normalize_for_match strips leading whitespace with ignore_indent."""
        m = self._import_safe_edit()
        text = "  hello\n    world"
        result = m.normalize_for_match(text, ignore_indent=True)
        self.assertNotIn("  hello", result)
        self.assertEqual(result, "hello\nworld")

    def test_normalize_for_match_ignore_eol(self):
        """Test normalize_for_match normalizes line endings with ignore_eol."""
        m = self._import_safe_edit()
        text = "hello\r\nworld"
        result = m.normalize_for_match(text, ignore_eol=True)
        self.assertNotIn("\r\n", result)
        self.assertEqual(result, "hello\nworld")

    def test_normalize_for_match_normalize_whitespace(self):
        """Test normalize_for_match collapses whitespace."""
        m = self._import_safe_edit()
        text = "hello   world\n\tfoo  bar"
        result = m.normalize_for_match(text, normalize_whitespace=True)
        # All whitespace collapsed to single space
        self.assertNotIn("  ", result)
        self.assertNotIn("\t", result)

    def test_split_records_and_join_roundtrip(self):
        """Test split_records and join_records are inverse operations."""
        m = self._import_safe_edit()
        text = "alpha\r\nbeta\n gamma\r"
        records = m.split_records(text)
        result = m.join_records(records)
        self.assertEqual(result, text)

    def test_split_records_homogeneous_fast_paths(self):
        m = self._import_safe_edit()

        class RejectRegexSplit:
            def split(self, _text):
                raise AssertionError("homogeneous input used regex fallback")

        samples = (
            "alpha\nbeta\n",
            "alpha\r\nbeta\r\n",
            "alpha\rbeta\r",
            "alpha",
        )
        with patch.object(m, "_LINE_ENDING_RE", RejectRegexSplit()):
            for text in samples:
                with self.subTest(text=repr(text)):
                    self.assertEqual(m.join_records(m.split_records(text)), text)

    def test_detect_line_ending_no_newlines(self):
        """Test detect_line_ending returns 'lf' for text with no newlines."""
        m = self._import_safe_edit()
        style, counts, mixed = m.detect_line_ending("hello world")
        self.assertEqual(style, "lf")
        self.assertFalse(mixed)

    def test_detect_line_ending_crlf(self):
        """Test detect_line_ending correctly identifies CRLF."""
        m = self._import_safe_edit()
        style, counts, mixed = m.detect_line_ending("hello\r\nworld\r\n")
        self.assertEqual(style, "crlf")
        self.assertEqual(counts["crlf"], 2)

    def test_detect_line_ending_mixed(self):
        """Test detect_line_ending detects mixed line endings."""
        m = self._import_safe_edit()
        style, counts, mixed = m.detect_line_ending("hello\r\nworld\nfoo")
        self.assertTrue(mixed)
        self.assertEqual(counts["crlf"], 1)
        self.assertEqual(counts["lf"], 1)

    def test_encode_text_roundtrip(self):
        """Test encode_text and strict_decode roundtrip for GBK."""
        m = self._import_safe_edit()
        original_text = "你好世界"
        info = m.EncodingInfo("gbk", "gbk")
        encoded = m.encode_text(original_text, info)
        decoded = m.strict_decode(encoded, info)
        self.assertEqual(decoded, original_text)

    def test_encoding_for_output_preserve(self):
        """Test encoding_for_output with 'preserve' returns original."""
        m = self._import_safe_edit()
        original = m.EncodingInfo("gbk", "gbk")
        result = m.encoding_for_output("preserve", original)
        self.assertEqual(result.name, "gbk")

    def test_encoding_for_output_explicit(self):
        """Test encoding_for_output with explicit encoding name."""
        m = self._import_safe_edit()
        original = m.EncodingInfo("gbk", "gbk")
        result = m.encoding_for_output("utf-8", original)
        self.assertEqual(result.name, "utf-8")
        self.assertEqual(result.codec, "utf-8")

    # =========================================================================
    # CRLF + ignore_eol + ignore_indent combined (CLI indirect test for
    # _find_original_position_line_based)
    # =========================================================================

    def test_crlf_file_ignore_eol_edit(self):
        """Test editing a CRLF file with --ignore-eol finds and replaces correctly."""
        path = self.tmpdir / "crlf_ignroeol.txt"
        path.write_bytes(b"alpha\r\n  beta\r\ngamma\r\n")
        self.run_tool(
            "edit", "--file", path,
            "--old", "beta", "--new", "BETA",
            "--ignore-eol", "--expected-count", "1",
        )
        self.assertEqual(path.read_bytes(), b"alpha\r\n  BETA\r\ngamma\r\n")

    def test_crlf_file_ignore_indent_edit(self):
        """Test editing a CRLF file with --ignore-indent finds indented text."""
        path = self.tmpdir / "crlf_indent.txt"
        path.write_bytes(b"alpha\r\n  beta\r\ngamma\r\n")
        self.run_tool(
            "edit", "--file", path,
            "--old", "beta", "--new", "BETA",
            "--ignore-indent", "--expected-count", "1",
        )
        self.assertEqual(path.read_bytes(), b"alpha\r\n  BETA\r\ngamma\r\n")

    def test_crlf_file_ignore_eol_and_indent_combined(self):
        """Test editing a CRLF file with both --ignore-eol and --ignore-indent."""
        path = self.tmpdir / "crlf_both.txt"
        path.write_bytes(b"alpha\r\n  beta\r\ngamma\r\n")
        self.run_tool(
            "edit", "--file", path,
            "--old", "beta", "--new", "BETA",
            "--ignore-eol", "--ignore-indent", "--expected-count", "1",
        )
        self.assertEqual(path.read_bytes(), b"alpha\r\n  BETA\r\ngamma\r\n")

    def test_crlf_file_auto_match(self):
        """Test auto-match on a CRLF file with LF-style --old text."""
        path = self.tmpdir / "crlf_automatch.txt"
        path.write_bytes(b"alpha\r\n  beta\r\ngamma\r\n")
        # --old uses LF, file uses CRLF; auto-match should resolve via ignore-eol
        self.run_tool(
            "edit", "--file", path,
            "--old", "beta", "--new", "BETA",
            "--auto-match", "--expected-count", "1",
        )
        self.assertEqual(path.read_bytes(), b"alpha\r\n  BETA\r\ngamma\r\n")

    # =========================================================================
    # Additional edge cases
    # =========================================================================

    def test_edit_empty_old_text_fails(self):
        """Test editing with empty --old fails."""
        path = self.tmpdir / "empty_old.txt"
        path.write_bytes(b"hello\n")
        result = self.run_tool(
            "edit", "--file", path, "--old", "", "--new", "world",
            "--json", expect=2,
        )
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])

    def test_regex_invalid_pattern_fails(self):
        """Test regex with invalid pattern fails gracefully."""
        path = self.tmpdir / "bad_regex.txt"
        path.write_bytes(b"hello\n")
        result = self.run_tool(
            "regex", "--file", path, "--pattern", "[invalid", "--replacement", "x",
            "--json", expect=2,
        )
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])

    def test_replace_lines_anchor_with_offset(self):
        """Test replace-lines with anchor pattern and positive offsets."""
        path = self.tmpdir / "anchor_offset.txt"
        path.write_bytes(b"line1\nmarker\nline3\nline4\nline5\n")
        # marker on line 2, offset_start=+1 → line 3, offset_end=+1 → line 3
        # Replace only line 3 with "replaced"
        self.run_tool(
            "replace-lines", "--file", path,
            "--anchor-pattern", "marker",
            "--offset-start", "+1", "--offset-end", "+1",
            "--text", "replaced\n",
        )
        self.assertEqual(path.read_bytes(), b"line1\nmarker\nreplaced\nline4\nline5\n")

    def test_delete_lines_anchor_with_negative_offset(self):
        """Test delete-lines with anchor pattern and negative/positive offsets."""
        path = self.tmpdir / "anchor_neg.txt"
        path.write_bytes(b"line1\nline2\nmarker\nline4\nline5\n")
        # marker on line 3, offset_start=-1 → line 2, offset_end=+1 → line 4
        # Delete lines 2 through 4 (inclusive), leaving line1 and line5
        self.run_tool(
            "delete-lines", "--file", path,
            "--anchor-pattern", "marker",
            "--offset-start", "-1", "--offset-end", "+1",
        )
        self.assertEqual(path.read_bytes(), b"line1\nline5\n")

    def test_create_new_file_with_explicit_format(self):
        path = self.tmpdir / "created.txt"
        result = self.run_tool(
            "create", "--file", path,
            "--to-encoding", "utf-8",
            "--to-line-ending", "crlf",
            "--final-newline", "ensure",
            "--text", "alpha\nbeta",
            "--json",
        )
        payload = json.loads(result.stdout)
        self.assertTrue(payload["created"])
        self.assertTrue(payload["written"])
        self.assertEqual(path.read_bytes(), b"alpha\r\nbeta\r\n")

        stat_result = self.run_tool("stat", "--file", path, "--json")
        stat_payload = json.loads(stat_result.stdout)
        self.assertEqual(stat_payload["encoding"], "utf-8")
        self.assertEqual(stat_payload["lineEnding"], "crlf")

    def test_create_refuses_to_overwrite_existing_file(self):
        path = self.tmpdir / "existing.txt"
        path.write_text("original", encoding="utf-8")
        result = self.run_tool(
            "create", "--file", path,
            "--to-encoding", "utf-8",
            "--to-line-ending", "lf",
            "--text", "replacement",
            "--json",
            expect=2,
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "file_error")
        self.assertIn("file already exists", payload["error"]["message"])
        self.assertEqual(payload["rootCause"], "target_already_exists")
        self.assertEqual(
            payload["actualSha256"],
            hashlib.sha256(b"original").hexdigest(),
        )
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(
            payload["recommendedAction"]["type"], "re_read_file"
        )
        self.assertNotIn("retryStrategy", payload)
        self.assertEqual(path.read_text(encoding="utf-8"), "original")

    def test_existing_file_hash_does_not_follow_symlinks(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "symlink-target.txt"
        link = self.tmpdir / "possible-symlink.txt"
        target.write_bytes(b"target\n")
        try:
            link.symlink_to(target)
        except OSError as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        self.assertIsNone(m._existing_regular_file_sha256(link))

    def test_create_requires_existing_parent_and_explicit_format(self):
        missing_parent = self.tmpdir / "missing" / "new.txt"
        result = self.run_tool(
            "create", "--file", missing_parent,
            "--to-encoding", "utf-8",
            "--to-line-ending", "lf",
            "--text", "content",
            "--json",
            expect=2,
        )
        self.assertIn("parent directory not found", json.loads(result.stdout)["error"]["message"])

        path = self.tmpdir / "format-required.txt"
        result = self.run_tool(
            "create", "--file", path,
            "--to-line-ending", "lf",
            "--text", "content",
            "--json",
            expect=2,
        )
        self.assertIn("explicit --to-encoding", json.loads(result.stdout)["error"]["message"])
        self.assertFalse(path.exists())

        result = self.run_tool(
            "create", "--file", path,
            "--to-encoding", "utf-8",
            "--text", "content",
            "--json",
            expect=2,
        )
        self.assertIn("explicit --to-line-ending", json.loads(result.stdout)["error"]["message"])
        self.assertFalse(path.exists())

    def test_create_dry_run_and_base64_payload(self):
        path = self.tmpdir / "preview.txt"
        encoded = base64.urlsafe_b64encode(b"encoded\ntext").decode("ascii").rstrip("=")
        result = self.run_tool(
            "create", "--file", path,
            "--to-encoding", "utf-8-bom",
            "--to-line-ending", "lf",
            "--text-base64", encoded,
            "--dry-run", "--diff", "--json",
        )
        payload = json.loads(result.stdout)
        self.assertTrue(payload["wouldCreate"])
        self.assertFalse(payload["created"])
        self.assertFalse(payload["written"])
        self.assertIn("encoded", payload["diff"])
        self.assertFalse(path.exists())

    def test_create_enforces_text_safety_limits(self):
        nul_path = self.tmpdir / "contains-nul.txt"
        nul_payload = base64.urlsafe_b64encode(b"a\x00b").decode("ascii").rstrip("=")
        result = self.run_tool(
            "create", "--file", nul_path,
            "--to-encoding", "utf-8",
            "--to-line-ending", "lf",
            "--text-base64", nul_payload,
            "--dry-run", "--json",
            expect=2,
        )
        self.assertIn("NUL bytes", json.loads(result.stdout)["error"]["message"])
        self.assertFalse(nul_path.exists())

        large_path = self.tmpdir / "large.txt"
        result = self.run_tool(
            "create", "--file", large_path,
            "--to-encoding", "utf-8",
            "--to-line-ending", "lf",
            "--text", "12345",
            "--max-bytes", "4",
            "--dry-run", "--json",
            expect=2,
        )
        self.assertIn("exceeding --max-bytes", json.loads(result.stdout)["error"]["message"])
        self.assertFalse(large_path.exists())

    def test_file_not_found_fails(self):
        """Test editing a non-existent file fails with file_error."""
        path = self.tmpdir / "nonexistent.txt"
        result = self.run_tool(
            "inspect", "--file", path, "--json", expect=2,
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "file_error")

    def test_edit_file_not_found_fails(self):
        """Test editing a non-existent file fails."""
        path = self.tmpdir / "no_such_file.txt"
        result = self.run_tool(
            "edit", "--file", path, "--old", "x", "--new", "y",
            "--json", expect=2,
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "file_error")

    def test_nul_bytes_rejected_in_edit_without_flag(self):
        """Test editing a file with NUL bytes is rejected without --allow-nul."""
        path = self.tmpdir / "has_nul.txt"
        path.write_bytes(b"hello\x00world\n")
        result = self.run_tool(
            "edit", "--file", path, "--old", "hello", "--new", "hi",
            "--json", expect=2,
        )
        payload = json.loads(result.stdout)
        # "decoded text contains NUL bytes" matches "decode" → encoding_error
        self.assertIn(payload["error"]["type"], ("encoding_error", "validation_error"))
        self.assertFalse(payload["ok"])

    def test_nul_bytes_detected_in_inspect(self):
        """Test inspect reports hasNul=true for files with NUL bytes."""
        path = self.tmpdir / "nul_inspect.txt"
        path.write_bytes(b"hello\x00world\n")
        result = self.run_tool("inspect", "--file", path, "--json")
        payload = json.loads(result.stdout)
        self.assertTrue(payload["hasNul"])

    def test_diff_input_with_expected_count(self):
        """Test diff-input with --expected-count applies to each block."""
        path = self.tmpdir / "diff_count.txt"
        path.write_bytes(b"alpha\nbeta\ngamma\n")
        diff = "------- SEARCH\nbeta\n=======\nBETA\n+++++++ REPLACE"
        self.run_tool("edit", "--file", path, "--diff-input", diff, "--expected-count", "1")
        self.assertEqual(path.read_bytes(), b"alpha\nBETA\ngamma\n")

    def test_auto_match_crlf_boundary_preserves_line_endings(self):
        """Test that --auto-match on CRLF file does not introduce standalone LF.

        Regression: when ignore-eol matching found a candidate ending with \r
        (truncated CRLF), the trailing \n was left as a standalone LF in the file.
        Fix: extend match to include the trailing \n when candidate ends with \r.
        """
        # CRLF file content
        path = self.tmpdir / "crlf_boundary.cpp"
        path.write_bytes(
            b"void Func() {\r\n    if (a) {\r\n        doSoft();\r\n    }\r\n"
            b"    else {\r\n        doHard();\r\n    }\r\n}\r\n"
        )

        # LF-only old and new (simulating Agent passing LF text to CRLF file)
        old_file = self.tmpdir / "crlf_old.txt"
        old_file.write_text("    else {\n        doHard();\n    }\n", encoding="utf-8")
        new_file = self.tmpdir / "crlf_new.txt"
        new_file.write_text(
            "    else {\n        ListFaceSoft();\n        entityList = true;\n    }\n",
            encoding="utf-8",
        )

        result = self.run_tool(
            "edit", "--file", path, "--encoding", "utf-8",
            "--old-file", str(old_file), "--new-file", str(new_file),
            "--auto-match", "--expected-count", "1", "--json",
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["changed"], 1)
        self.assertEqual(payload["operations"][0]["matchStrategy"], "ignore-eol")

        # Verify no standalone LF in the result
        # On Windows, read_text() auto-converts \r\n to \n, so use read_bytes().decode()
        new_content = path.read_bytes().decode("utf-8")
        crlf_count = new_content.count("\r\n")
        lf_count = new_content.count("\n")
        standalone_lf = lf_count - crlf_count
        self.assertEqual(standalone_lf, 0, "No standalone LF should exist in CRLF file")


# =========================================================================
    # Lock stale cleanup & JSON enrichment tests
    # =========================================================================

    def test_is_process_alive_current_pid(self):
        """Test _is_process_alive returns True for current process PID."""
        m = self._import_safe_edit()
        self.assertTrue(m._is_process_alive(os.getpid()))

    def test_is_process_alive_dead_pid(self):
        """Test _is_process_alive returns False for non-existent PID."""
        m = self._import_safe_edit()
        # Very large PID is almost certainly not alive on any system
        self.assertFalse(m._is_process_alive(99999999))

    def test_is_process_alive_zero_pid(self):
        """Test _is_process_alive returns False for PID 0."""
        m = self._import_safe_edit()
        self.assertFalse(m._is_process_alive(0))

    def test_read_lock_pid_parses_correctly(self):
        """Test _read_lock_pid parses PID from lock file content."""
        m = self._import_safe_edit()
        lock = self.tmpdir / ".test_read.txt.safe-edit.lock"
        lock.write_text(f"pid={os.getpid()} time={time.time()} file=.test_read.txt.safe-edit.lock\n", encoding="utf-8")
        self.assertEqual(m._read_lock_pid(lock), os.getpid())

    def test_read_lock_pid_returns_none_on_missing_file(self):
        """Test _read_lock_pid returns None when lock file doesn't exist."""
        m = self._import_safe_edit()
        lock = self.tmpdir / ".nonexistent.txt.safe-edit.lock"
        self.assertIsNone(m._read_lock_pid(lock))

    def test_read_lock_pid_returns_none_on_bad_content(self):
        """Test _read_lock_pid returns None for unparseable content."""
        m = self._import_safe_edit()
        lock = self.tmpdir / ".bad.txt.safe-edit.lock"
        lock.write_text("garbage content no pid field\n", encoding="utf-8")
        self.assertIsNone(m._read_lock_pid(lock))

    def test_stale_lock_removed_when_pid_dead(self):
        """Test lock is removed immediately when owner PID is dead (even with stale_seconds=0)."""
        path = self.tmpdir / "dead_pid.txt"
        path.write_bytes(b"foo\n")
        lock = _get_lock_path(path)
        # Use a non-existent PID
        lock.write_text(f"pid=99999999 time={time.time()} file=.dead_pid.txt.safe-edit.lock\n", encoding="utf-8")

        # With stale_seconds=0, PID-based cleanup should still work
        self.run_tool(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--expected-count", "1",
            "--lock-timeout", "1",
            "--lock-stale-seconds", "0",
        )
        self.assertEqual(path.read_bytes(), b"bar\n")
        self.assertFalse(lock.exists())

    def test_stale_lock_preserved_when_pid_alive_even_if_old(self):
        """An old lock owned by a live process must never be stolen."""
        path = self.tmpdir / "stale_alive.txt"
        path.write_bytes(b"foo\n")
        lock = _get_lock_path(path)
        lock.write_text(
            f"pid={os.getpid()} time={time.time() - 200} "
            "file=.stale_alive.txt.safe-edit.lock\n",
            encoding="utf-8",
        )
        old_time = time.time() - 200
        os.utime(lock, (old_time, old_time))

        result = self.run_tool(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--expected-count", "1",
            "--lock-timeout", "0.05",
            "--lock-stale-seconds", "60",
            "--json", expect=2,
        )
        self.assertEqual(json.loads(result.stdout)["error"]["type"], "lock_error")
        self.assertEqual(path.read_bytes(), b"foo\n")
        self.assertTrue(lock.exists())

    def test_stale_lock_preserved_when_pid_alive_and_not_stale(self):
        """Test lock is NOT removed when PID is alive and age < stale_seconds."""
        path = self.tmpdir / "fresh_lock.txt"
        path.write_bytes(b"foo\n")
        lock = _get_lock_path(path)
        # Use current PID (alive) + fresh timestamp
        lock.write_text(f"pid={os.getpid()} time={time.time()} file=.fresh_lock.txt.safe-edit.lock\n", encoding="utf-8")

        result = self.run_tool(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--expected-count", "1",
            "--lock-timeout", "0.1",
            "--lock-stale-seconds", "120",
            "--json", expect=2,
        )

        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "lock_error")
        # Lock file should still exist
        self.assertTrue(lock.exists())

    def test_lock_error_json_includes_metadata(self):
        """Test lock_error JSON output includes targetFile, lockPid, lockAgeSeconds, failureClass, recommendedAction."""
        path = self.tmpdir / "lock_meta.txt"
        path.write_bytes(b"foo\n")
        lock = _get_lock_path(path)
        # Use current PID (alive) + stale_seconds > lock age so lock is NOT removed
        lock_pid = os.getpid()
        lock_time = time.time() - 37.2
        lock.write_text(f"pid={lock_pid} time={lock_time} file=.lock_meta.txt.safe-edit.lock\n", encoding="utf-8")
        # Set mtime to match the timestamp in the content
        os.utime(lock, (lock_time, lock_time))

        result = self.run_tool(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--expected-count", "1",
            "--lock-timeout", "0.1",
            "--lock-stale-seconds", "120",
            "--json", expect=2,
        )

        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "lock_error")
        self.assertEqual(payload["targetFile"], "lock_meta.txt")
        self.assertEqual(payload["lockPid"], lock_pid)
        self.assertAlmostEqual(payload["lockAgeSeconds"], 37.2, delta=2.0)
        self.assertEqual(payload["failureClass"], "RETRYABLE")
        self.assertEqual(payload["recommendedAction"]["type"], "retry_after_lock_clears")
        self.assertEqual(payload["recommendedAction"]["confidence"], 0.8)

    def test_lock_error_json_with_alive_pid_lock(self):
        """Test lock_error JSON when PID is alive — still includes metadata."""
        path = self.tmpdir / "lock_alive_meta.txt"
        path.write_bytes(b"foo\n")
        lock = _get_lock_path(path)
        lock_time = time.time()
        lock.write_text(f"pid={os.getpid()} time={lock_time} file=.lock_alive_meta.txt.safe-edit.lock\n", encoding="utf-8")

        result = self.run_tool(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--expected-count", "1",
            "--lock-timeout", "0.1",
            "--lock-stale-seconds", "120",
            "--json", expect=2,
        )

        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "lock_error")
        self.assertEqual(payload["targetFile"], "lock_alive_meta.txt")
        self.assertEqual(payload["lockPid"], os.getpid())
        self.assertEqual(payload["failureClass"], "RETRYABLE")
        self.assertEqual(payload["recommendedAction"]["type"], "retry_after_lock_clears")

    def test_lock_error_json_missing_metadata_when_lock_deleted(self):
        """Test lock_error JSON still has targetFile even if lock file is deleted between fail and JSON output."""
        path = self.tmpdir / "lock_gone.txt"
        path.write_bytes(b"foo\n")
        lock = _get_lock_path(path)
        lock.write_text(f"pid={os.getpid()} time={time.time()} file=.lock_gone.txt.safe-edit.lock\n", encoding="utf-8")

        # Run with very short timeout so it fails, then delete lock before reading JSON
        # Note: in practice, the lock file might be deleted by a concurrent process.
        # We test this by creating a scenario where lock parsing fails.
        result = self.run_tool(
            "edit", "--file", path,
            "--old", "foo", "--new", "bar",
            "--expected-count", "1",
            "--lock-timeout", "0.1",
            "--lock-stale-seconds", "120",
            "--json", expect=2,
        )

        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "lock_error")
        # targetFile should always be present (computed from args, not lock file)
        self.assertEqual(payload["targetFile"], "lock_gone.txt")
        # failureClass and recommendedAction should always be present for lock_error
        self.assertEqual(payload["failureClass"], "RETRYABLE")
        self.assertEqual(payload["recommendedAction"]["type"], "retry_after_lock_clears")

    def test_default_lock_stale_seconds_is_120(self):
        """Test that --lock-stale-seconds defaults to 120."""
        m = self._import_safe_edit()
        # Verify by inspecting the argument parser default
        parser = m.build_parser()
        action = next(a for a in parser._actions if "--lock-stale-seconds" in a.option_strings)
        self.assertEqual(action.default, 120.0)

    def test_stale_cleanup_timeout_zero_retries_without_sleep(self):
        m = self._import_safe_edit()
        path = self.tmpdir / "timeout-zero-stale.txt"
        path.write_bytes(b"content\n")
        lock_path = _get_lock_path(path)
        lock_path.write_text("damaged legacy lock\n", encoding="utf-8")
        old_time = time.time() - 60
        os.utime(lock_path, (old_time, old_time))

        with patch.object(
            m.time,
            "sleep",
            side_effect=AssertionError("stale recovery must retry immediately"),
        ):
            with m.FileLock(path, timeout=0, stale_seconds=1):
                self.assertTrue(lock_path.exists())
        self.assertFalse(lock_path.exists())

    def test_lock_retry_sleep_never_exceeds_remaining_timeout(self):
        m = self._import_safe_edit()
        with patch.object(m.time, "monotonic", return_value=10.0), patch.object(
            m.time, "sleep"
        ) as sleep_mock:
            self.assertTrue(
                m._sleep_for_lock_retry(10.0005, 6, "0" * 32)
            )
        self.assertEqual(sleep_mock.call_count, 1)
        self.assertLessEqual(sleep_mock.call_args.args[0], 0.0005001)

    def test_stale_cleanup_does_not_unlink_replaced_metadata(self):
        m = self._import_safe_edit()
        lock_path = self.tmpdir / "metadata-race.lock"
        lock_path.write_bytes(
            m._build_lock_payload(lock_path, "a" * 32, "owner")
        )
        real_snapshot = m._read_lock_snapshot
        calls = 0

        def replace_before_second_snapshot(path):
            nonlocal calls
            calls += 1
            if calls == 2:
                path.unlink()
                path.write_bytes(
                    m._build_lock_payload(path, "b" * 32, "owner")
                )
            return real_snapshot(path)

        with patch.object(
            m, "_process_liveness", return_value=m._PROCESS_DEAD
        ), patch.object(
            m,
            "_read_lock_snapshot",
            side_effect=replace_before_second_snapshot,
        ):
            outcome = m._inspect_and_remove_stale_lock(lock_path, 0)

        self.assertEqual(outcome.state, m._LOCK_CLEANUP_RACED)
        self.assertTrue(lock_path.exists())
        self.assertEqual(real_snapshot(lock_path).token, "b" * 32)

    def test_permission_denied_liveness_is_unknown_and_not_stale(self):
        m = self._import_safe_edit()
        denied = PermissionError(errno.EPERM, "not permitted")
        with patch.object(m.os, "name", "posix"), patch.object(
            m.os, "kill", side_effect=denied
        ):
            self.assertEqual(
                m._process_liveness(12345),
                m._PROCESS_UNKNOWN,
            )
            self.assertTrue(m._is_process_alive(12345))

        lock_path = self.tmpdir / "unknown-owner.lock"
        lock_path.write_text(
            f"pid={os.getpid()} token={'c' * 32} "
            f"time={time.time()} protocol=1\n",
            encoding="utf-8",
        )
        old_time = time.time() - 600
        os.utime(lock_path, (old_time, old_time))
        with patch.object(
            m, "_process_liveness", return_value=m._PROCESS_UNKNOWN
        ):
            outcome = m._inspect_and_remove_stale_lock(lock_path, 1)
        self.assertEqual(outcome.state, m._LOCK_CLEANUP_BUSY)
        self.assertTrue(lock_path.exists())

    def test_lock_handoff_uses_low_latency_backoff(self):
        m = self._import_safe_edit()
        timings = {}
        for delay in (0.001, 0.005, 0.020):
            samples = []
            for sample in range(2):
                path = self.tmpdir / f"handoff-{delay}-{sample}.txt"
                path.write_bytes(b"content\n")
                ready = threading.Event()
                released_at = []
                errors = []

                def holder():
                    try:
                        with m.FileLock(path, 1, 0):
                            ready.set()
                            time.sleep(delay)
                        released_at.append(time.perf_counter())
                    except BaseException as exc:
                        errors.append(exc)
                        ready.set()

                thread = threading.Thread(target=holder)
                thread.start()
                self.assertTrue(ready.wait(1))
                contender = m.FileLock(path, 1, 0)
                contender.__enter__()
                acquired_at = time.perf_counter()
                contender.__exit__(None, None, None)
                thread.join(1)
                self.assertFalse(thread.is_alive())
                if errors:
                    raise errors[0]
                self.assertTrue(released_at)
                samples.append(acquired_at - released_at[0])
            timings[delay] = min(samples)

        for delay, elapsed in timings.items():
            with self.subTest(delay=delay, elapsed=elapsed):
                self.assertGreaterEqual(elapsed, 0)
                # The retry schedule tops out near 55 ms per cycle; leave
                # headroom for slow shared CI runners (macOS VMs can add
                # ~100 ms of scheduling latency) while still catching a
                # regression to coarse fixed-interval polling.
                self.assertLess(elapsed, 0.25)

    def test_release_token_mismatch_does_not_delete_new_owner(self):
        m = self._import_safe_edit()
        path = self.tmpdir / "release-token.txt"
        path.write_bytes(b"content\n")
        lock = m.FileLock(path, 1, 0)
        lock.__enter__()
        replacement_token = "d" * 32
        lock.lock_path.write_bytes(
            m._build_lock_payload(path, replacement_token, "owner")
        )
        lock.__exit__(None, None, None)

        snapshot = m._read_lock_snapshot(lock.lock_path)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot.token, replacement_token)
        lock.lock_path.unlink()

    def test_release_holds_kernel_stripes_until_markers_removed(self):
        m = self._import_safe_edit()
        path = self.tmpdir / "release-kernel-order.txt"
        path.write_bytes(b"content\n")
        lock = m.FileLock(path, 1, 0)
        lock.__enter__()
        owned_paths = tuple(lock.acquired_lock_paths)
        real_release = m._release_owned_lock

        def assert_kernel_held(lock_path, token):
            self.assertTrue(lock._kernel_guards)
            return real_release(lock_path, token)

        with patch.object(
            m,
            "_release_owned_lock",
            side_effect=assert_kernel_held,
        ):
            lock.__exit__(None, None, None)

        self.assertTrue(all(not item.exists() for item in owned_paths))
        self.assertFalse(lock._acquired_lock_tokens)
        self.assertFalse(lock._kernel_guards)

    def test_kernel_group_partial_acquire_releases_everything(self):
        m = self._import_safe_edit()
        paths = []
        stripes = set()
        index = 0
        while len(stripes) < 2:
            path = self.tmpdir / f"partial-stripe-{index}.txt"
            path.write_bytes(b"content\n")
            paths.append(path)
            probe = m.FileLockSet(paths, 1, 0)
            stripes = set(
                probe._stripes_for_specs(probe._desired_lock_specs())
            )
            index += 1

        lock = m.FileLockSet(paths, 1, 0)
        ordered = tuple(sorted(stripes))
        real_acquire = m._try_acquire_kernel_stripe
        calls = 0

        def fail_after_first(stripe):
            nonlocal calls
            calls += 1
            if calls == 2:
                return None
            return real_acquire(stripe)

        with patch.object(
            m,
            "_try_acquire_kernel_stripe",
            side_effect=fail_after_first,
        ):
            self.assertFalse(lock._try_acquire_kernel_group(ordered))

        self.assertFalse(lock._kernel_guards)
        self.assertTrue(lock._try_acquire_kernel_group(ordered))
        lock._release_kernel_group()
        self.assertFalse(lock._kernel_guards)

    def test_kernel_group_cleanup_attempts_all_guards_after_error(self):
        m = self._import_safe_edit()
        paths = []
        stripes = set()
        index = 0
        while len(stripes) < 3:
            path = self.tmpdir / f"cleanup-stripe-{index}.txt"
            path.write_bytes(b"content\n")
            paths.append(path)
            probe = m.FileLockSet(paths, 1, 0)
            stripes = set(
                probe._stripes_for_specs(probe._desired_lock_specs())
            )
            index += 1

        lock = m.FileLockSet(paths, 1, 0)
        ordered = tuple(sorted(stripes))
        real_acquire = m._try_acquire_kernel_stripe
        real_close = m._KernelStripeGuard.close
        acquire_calls = 0
        close_calls = []

        def fail_third_acquire(stripe):
            nonlocal acquire_calls
            acquire_calls += 1
            if acquire_calls == 3:
                return None
            return real_acquire(stripe)

        def close_all_then_report(guard):
            close_calls.append(guard.stripe)
            real_close(guard)
            if len(close_calls) == 1:
                raise OSError("injected close diagnostic")

        with patch.object(
            m,
            "_try_acquire_kernel_stripe",
            side_effect=fail_third_acquire,
        ), patch.object(
            m._KernelStripeGuard,
            "close",
            side_effect=close_all_then_report,
            autospec=True,
        ):
            with self.assertRaises(m.SafeEditError):
                lock._try_acquire_kernel_group(ordered)

        self.assertEqual(len(close_calls), 2)
        self.assertFalse(lock._kernel_guards)
        self.assertTrue(lock._try_acquire_kernel_group(ordered))
        lock._release_kernel_group()

    def test_marker_release_failure_is_recovered_as_v2_orphan(self):
        m = self._import_safe_edit()
        path = self.tmpdir / "release-failure-orphan.txt"
        path.write_bytes(b"content\n")
        failed = m.FileLock(path, 1, 0)
        failed.__enter__()
        orphan_paths = tuple(failed.acquired_lock_paths)

        with patch.object(
            m,
            "_release_owned_lock",
            return_value=m._LOCK_RELEASE_RACED,
        ):
            with self.assertRaises(m.SafeEditError):
                failed.__exit__(None, None, None)

        self.assertFalse(failed._kernel_guards)
        self.assertFalse(failed.acquired_lock_paths)
        self.assertFalse(failed._acquired_lock_tokens)
        with patch.object(
            m,
            "_release_owned_lock",
            side_effect=AssertionError(
                "uncovered repeated release must not touch markers"
            ),
        ) as release_mock:
            failed._release_all(suppress_errors=True)
        release_mock.assert_not_called()

        replacement = m.FileLock(path, 0, 0)
        replacement.__enter__()
        try:
            replacement_tokens = {
                marker: m._read_lock_snapshot(marker).token
                for marker in replacement.acquired_lock_paths
            }
            failed._release_all(suppress_errors=True)
            for marker, token in replacement_tokens.items():
                self.assertEqual(
                    m._read_lock_snapshot(marker).token,
                    token,
                )
        finally:
            replacement.__exit__(None, None, None)

        self.assertTrue(all(not marker.exists() for marker in orphan_paths))


    def test_file_lock_recreates_deleted_lock_directories(self):
        m = self._import_safe_edit()
        temp_root = self.tmpdir / "temp"
        temp_root.mkdir()
        path = self.tmpdir / "deleted-lock-directories.txt"
        path.write_bytes(b"content\n")

        with patch.object(m, "_get_tmp_dir", return_value=str(temp_root)):
            lock = m.FileLock(path, 1, 0)
            legacy_root = temp_root / "safe-edit"
            kernel_root = m._get_kernel_lock_dir().parent
            shutil.rmtree(legacy_root)
            if kernel_root != legacy_root:
                shutil.rmtree(kernel_root)

            with lock:
                self.assertTrue((legacy_root / "locks").is_dir())
                self.assertTrue((kernel_root / "kernel-v2").is_dir())

    def test_protocol2_uses_legacy_marker_namespace(self):
        m = self._import_safe_edit()
        legacy_dir = Path(m._get_tmp_dir()) / "safe-edit" / "locks"
        self.assertEqual(m._get_lock_dir(), legacy_dir)

        path = self.tmpdir / "legacy-visible-v2.txt"
        path.write_bytes(b"content\n")
        with m.FileLock(path, 1, 0) as lock:
            snapshot = m._read_lock_snapshot(lock.lock_path)
            self.assertIsNotNone(snapshot)
            self.assertEqual(snapshot.protocol, 2)
            self.assertEqual(lock.lock_path.parent, legacy_dir)

    def test_live_protocol1_marker_blocks_protocol2(self):
        m = self._import_safe_edit()
        path = self.tmpdir / "v1-blocks-v2.txt"
        path.write_bytes(b"content\n")
        legacy_dir = Path(m._get_tmp_dir()) / "safe-edit" / "locks"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        marker = legacy_dir / f"{m._get_lock_key(str(path))}.lock"
        marker.write_text(
            f"pid={os.getpid()} time={time.time()} protocol=1\n",
            encoding="utf-8",
        )

        with self.assertRaises(m.SafeEditError):
            with m.FileLock(path, 0.03, 120):
                pass
        self.assertTrue(marker.exists())
        marker.unlink()

    @unittest.skipIf(os.name == "nt", "POSIX legacy namespace test")
    def test_independent_protocol1_process_interoperates_with_v2(self):
        m = self._import_safe_edit()
        if m._get_tmp_dir() != "/tmp":
            self.skipTest("requires the historical /tmp namespace")
        path = self.tmpdir / "independent-v1-v2.txt"
        ready = self.tmpdir / "independent-v1.ready"
        release = self.tmpdir / "independent-v1.release"
        path.write_bytes(b"content\n")
        v1_code = (
            "import hashlib,os,pathlib,sys,time\n"
            "target=os.path.realpath(sys.argv[1])\n"
            "value=('path\\0'+os.path.normcase(target)).encode('utf-8')\n"
            "key=hashlib.sha256(value).hexdigest()[:32]\n"
            "lock=pathlib.Path('/tmp/safe-edit/locks')/(key+'.lock')\n"
            "lock.parent.mkdir(parents=True,exist_ok=True)\n"
            "fd=os.open(str(lock),os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)\n"
            "os.write(fd,f'pid={os.getpid()} time={time.time()} protocol=1\\n'.encode())\n"
            "os.close(fd)\n"
            "pathlib.Path(sys.argv[2]).write_text('ready')\n"
            "while not pathlib.Path(sys.argv[3]).exists(): time.sleep(0.005)\n"
            "lock.unlink(missing_ok=True)\n"
        )
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                v1_code,
                str(path),
                str(ready),
                str(release),
            ]
        )
        try:
            deadline = time.monotonic() + 3
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertTrue(ready.exists())
            with self.assertRaises(m.SafeEditError):
                with m.FileLock(path, 0.05, 120):
                    pass
        finally:
            release.write_text("release", encoding="utf-8")
            try:
                holder.wait(timeout=3)
            except subprocess.TimeoutExpired:
                holder.kill()
                holder.wait(timeout=3)
        self.assertEqual(holder.returncode, 0)

        with m.FileLock(path, 1, 0):
            probe_code = (
                "import hashlib,os,pathlib,sys\n"
                "target=os.path.realpath(sys.argv[1])\n"
                "value=('path\\0'+os.path.normcase(target)).encode('utf-8')\n"
                "key=hashlib.sha256(value).hexdigest()[:32]\n"
                "lock=pathlib.Path('/tmp/safe-edit/locks')/(key+'.lock')\n"
                "try:\n"
                " fd=os.open(str(lock),os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)\n"
                "except FileExistsError: raise SystemExit(0)\n"
                "os.close(fd); lock.unlink(missing_ok=True)\n"
                "raise SystemExit(8)\n"
            )
            probe = subprocess.run(
                [sys.executable, "-c", probe_code, str(path)],
                timeout=3,
            )
        self.assertEqual(probe.returncode, 0)

    def test_protocol2_same_pid_orphan_is_recovered_without_sleep(self):
        m = self._import_safe_edit()
        path = self.tmpdir / "protocol2-orphan.txt"
        path.write_bytes(b"content\n")
        lock = m.FileLock(path, 0, 0)
        lock.lock_path.write_bytes(
            m._build_lock_payload(path, "e" * 32, "owner")
        )

        with patch.object(
            m.time,
            "sleep",
            side_effect=AssertionError("v2 orphan must be reclaimed immediately"),
        ):
            with lock:
                self.assertTrue(lock.lock_path.exists())

        self.assertFalse(lock.lock_path.exists())
        stripe_paths = {
            m._kernel_stripe_path(
                m._kernel_stripe_for_lock(marker)
            )
            for marker, _target in lock._desired_lock_specs()
        }
        self.assertTrue(all(item.exists() for item in stripe_paths))

    def test_own_lock_payload_is_bounded_for_very_long_target(self):
        m = self._import_safe_edit()
        target = Path("x" * 20000)
        payload = m._build_lock_payload(target, "f" * 32, "owner")
        self.assertLess(len(payload), m._LOCK_PAYLOAD_MAX_BYTES)
        self.assertIn(b"protocol=2", payload)
        self.assertIn(b"fileHash=", payload)

    def test_external_oversized_lock_backs_off_then_ages_out(self):
        m = self._import_safe_edit()
        lock_path = self.tmpdir / "oversized-external.lock"
        lock_path.write_bytes(b"x" * (m._LOCK_PAYLOAD_MAX_BYTES + 1))

        snapshot = m._read_lock_snapshot(lock_path)
        self.assertIsNotNone(snapshot)
        self.assertFalse(snapshot.complete)
        outcome = m._inspect_and_remove_stale_lock(lock_path, 120)
        self.assertEqual(outcome.state, m._LOCK_CLEANUP_BUSY)
        self.assertTrue(lock_path.exists())

        old_time = time.time() - 10
        os.utime(lock_path, (old_time, old_time))
        outcome = m._inspect_and_remove_stale_lock(lock_path, 1)
        self.assertEqual(outcome.state, m._LOCK_CLEANUP_REMOVED)
        self.assertFalse(lock_path.exists())

    def test_malformed_huge_pid_is_invalid_not_live(self):
        m = self._import_safe_edit()
        lock_path = self.tmpdir / "huge-pid.lock"
        lock_path.write_bytes(
            b"pid=999999999999999999999999 token=legacy time=1\n"
        )
        snapshot = m._read_lock_snapshot(lock_path)
        self.assertIsNotNone(snapshot)
        self.assertIsNone(snapshot.pid)
        with patch.object(
            m,
            "_process_liveness",
            side_effect=AssertionError("invalid PID must not reach liveness"),
        ):
            outcome = m._inspect_and_remove_stale_lock(lock_path, 120)
        self.assertEqual(outcome.state, m._LOCK_CLEANUP_BUSY)
        self.assertTrue(lock_path.exists())
        self.assertEqual(
            m._process_liveness(10 ** 100),
            m._PROCESS_UNKNOWN,
        )

    def test_nonfinite_and_negative_lock_options_are_rejected(self):
        path = self.tmpdir / "invalid-lock-option.txt"
        path.write_bytes(b"foo\n")
        cases = (
            ("--lock-timeout", "nan"),
            ("--lock-timeout", "inf"),
            ("--lock-stale-seconds", "-1"),
        )
        for option, value in cases:
            with self.subTest(option=option, value=value):
                result = self.run_tool(
                    "edit",
                    "--file",
                    path,
                    "--old",
                    "foo",
                    "--new",
                    "bar",
                    option,
                    value,
                    "--json",
                    expect=2,
                )
                payload = json.loads(result.stdout)
                self.assertIn(
                    "finite non-negative",
                    payload["error"]["message"],
                )
                self.assertEqual(path.read_bytes(), b"foo\n")

    def test_many_file_release_has_no_per_marker_timeout(self):
        m = self._import_safe_edit()
        paths = []
        for index in range(24):
            path = self.tmpdir / f"release-many-{index}.txt"
            path.write_bytes(b"content\n")
            paths.append(path)

        lock = m.FileLockSet(paths, 1, 0)
        lock.__enter__()
        started = time.perf_counter()
        lock.__exit__(None, None, None)
        elapsed = time.perf_counter() - started

        self.assertLess(elapsed, 0.75)
        self.assertFalse(lock._kernel_guards)
        self.assertFalse(lock.acquired_lock_paths)

    def test_kernel_stripe_blocks_legacy_marker_aba_across_processes(self):
        m = self._import_safe_edit()
        path = self.tmpdir / "kernel-aba-process.txt"
        ready = self.tmpdir / "kernel-aba.ready"
        release = self.tmpdir / "kernel-aba.release"
        path.write_bytes(b"content\n")
        holder_code = (
            "import pathlib,runpy,sys,time\n"
            "m=runpy.run_path(sys.argv[1])\n"
            "target=pathlib.Path(sys.argv[2])\n"
            "ready=pathlib.Path(sys.argv[3])\n"
            "release=pathlib.Path(sys.argv[4])\n"
            "with m['FileLock'](target,2,0):\n"
            " ready.write_text('ready')\n"
            " while not release.exists(): time.sleep(0.005)\n"
        )
        contender_code = (
            "import pathlib,runpy,sys\n"
            "m=runpy.run_path(sys.argv[1])\n"
            "target=pathlib.Path(sys.argv[2])\n"
            "try:\n"
            " with m['FileLock'](target,0.08,0): pass\n"
            "except m['SafeEditError']:\n"
            " raise SystemExit(0)\n"
            "raise SystemExit(9)\n"
        )
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                holder_code,
                str(SCRIPT),
                str(path),
                str(ready),
                str(release),
            ]
        )
        try:
            deadline = time.monotonic() + 3
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertTrue(ready.exists())

            marker = _get_lock_path(path)
            snapshot = m._read_lock_snapshot(marker)
            self.assertIsNotNone(snapshot)
            marker.unlink()
            marker.write_text(
                f"pid={os.getpid()} token={'a' * 32} "
                f"time={time.time()} protocol=1\n",
                encoding="utf-8",
            )

            contender = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    contender_code,
                    str(SCRIPT),
                    str(path),
                ],
                timeout=3,
            )
            self.assertEqual(contender.returncode, 0)
        finally:
            release.write_text("release", encoding="utf-8")
            try:
                holder.wait(timeout=3)
            except subprocess.TimeoutExpired:
                holder.kill()
                holder.wait(timeout=3)
            marker = _get_lock_path(path)
            marker.unlink(missing_ok=True)

        self.assertEqual(holder.returncode, 0)


    def test_replace_lines_preserves_indent_by_default(self):
        """Test that replace-lines preserves original indentation by default."""
        path = self.tmpdir / "indent_default.txt"
        path.write_bytes(b"void foo()\n{\n    bar();\n}\n")

        self.run_tool(
            "replace-lines",
            "--file", path,
            "--start", "3",
            "--end", "3",
            "--text", "baz();",
        )

        self.assertEqual(
            path.read_bytes(),
            b"void foo()\n{\n    baz();\n}\n",
        )

    def test_replace_lines_no_preserve_indent(self):
        """Test that --no-preserve-indent disables indent preservation."""
        path = self.tmpdir / "no_preserve.txt"
        path.write_bytes(b"void foo()\n{\n    bar();\n}\n")

        self.run_tool(
            "replace-lines",
            "--file", path,
            "--start", "3",
            "--end", "3",
            "--text", "baz();",
            "--no-preserve-indent",
        )

        self.assertEqual(
            path.read_bytes(),
            b"void foo()\n{\nbaz();\n}\n",
        )

    def test_replace_lines_preserve_indent_already_indented(self):
        """Test that already-indented replacement text is not doubled."""
        path = self.tmpdir / "already_indented.txt"
        path.write_bytes(b"void foo()\n{\n    bar();\n}\n")

        self.run_tool(
            "replace-lines",
            "--file", path,
            "--start", "3",
            "--end", "3",
            "--text", "    baz();",
        )

        self.assertEqual(
            path.read_bytes(),
            b"void foo()\n{\n    baz();\n}\n",
        )

    def test_replace_lines_preserve_indent_empty_lines(self):
        """Test that empty lines in replacement don't get indent added."""
        path = self.tmpdir / "empty_lines.txt"
        path.write_bytes(b"void foo()\n{\n    bar();\n}\n")

        block = self.tmpdir / "block.txt"
        block.write_text("alpha();\n\nbeta();", encoding="utf-8")

        self.run_tool(
            "replace-lines",
            "--file", path,
            "--start", "3",
            "--end", "3",
            "--text-file", block,
        )

        self.assertEqual(
            path.read_bytes(),
            b"void foo()\n{\n    alpha();\n\n    beta();\n}\n",
        )

    def test_replace_lines_preserve_indent_multiline(self):
        """Test indent preservation across multiline replacement."""
        path = self.tmpdir / "multiline_indent.txt"
        path.write_bytes(b"void foo()\n{\n    bar();\n    baz();\n}\n")

        block = self.tmpdir / "block.txt"
        block.write_text("alpha();\nbeta();", encoding="utf-8")

        self.run_tool(
            "replace-lines",
            "--file", path,
            "--start", "3",
            "--end", "4",
            "--text-file", block,
        )

        self.assertEqual(
            path.read_bytes(),
            b"void foo()\n{\n    alpha();\n    beta();\n}\n",
        )

    def test_msys2_detection_with_git_prefix(self):
        """Test _detect_msys2_path_corruption detects Git prefix corruption."""
        m = self._import_safe_edit()
        with patch.object(m.sys, "platform", "win32"), \
             patch.dict(os.environ, {
                 "MSYSTEM": "MINGW64",
                 "MINGW_PREFIX": "C:/Program Files/Git",
             }, clear=False):
            os.environ.pop("MSYS2_ARG_CONV_EXCL", None)
            result = m._detect_msys2_path_corruption(
                "C:/Program Files/Git/if (iScale > 30)", "old"
            )
            self.assertIsNotNone(result)
            self.assertIn("MSYS2_ARG_CONV_EXCL", result)

    def test_msys2_detection_single_slash(self):
        """Test _detect_msys2_path_corruption warns on / prefix under MSYS2."""
        m = self._import_safe_edit()
        with patch.object(m.sys, "platform", "win32"), \
             patch.dict(os.environ, {"MSYSTEM": "MINGW64"}, clear=False):
            os.environ.pop("MSYS2_ARG_CONV_EXCL", None)
            result = m._detect_msys2_path_corruption("/if (x > 0)", "old")
            self.assertIsNotNone(result)
            self.assertIn("MSYS2_ARG_CONV_EXCL", result)

    def test_msys2_detection_no_env(self):
        """Test _detect_msys2_path_corruption returns None without MSYS2 env."""
        m = self._import_safe_edit()
        with patch.object(m.sys, "platform", "win32"), \
             patch.dict(os.environ, {}, clear=True):
            result = m._detect_msys2_path_corruption("/if (x > 0)", "old")
            self.assertIsNone(result)

    def test_msys2_detection_with_conv_excl_set(self):
        """Test _detect_msys2_path_corruption returns None when MSYS2_ARG_CONV_EXCL is set."""
        m = self._import_safe_edit()
        with patch.object(m.sys, "platform", "win32"), \
             patch.dict(os.environ, {
                 "MSYSTEM": "MINGW64",
                 "MSYS2_ARG_CONV_EXCL": "*",
             }, clear=False):
            result = m._detect_msys2_path_corruption("/if (x > 0)", "old")
            self.assertIsNone(result)

    def test_msys2_detection_normal_text(self):
        """Test _detect_msys2_path_corruption returns None for normal text."""
        m = self._import_safe_edit()
        with patch.object(m.sys, "platform", "win32"), \
             patch.dict(os.environ, {"MSYSTEM": "MINGW64"}, clear=False):
            os.environ.pop("MSYS2_ARG_CONV_EXCL", None)
            result = m._detect_msys2_path_corruption("if (x > 0)", "old")
            self.assertIsNone(result)

    # =========================================================================
    # check_fs_capability tests
    # =========================================================================

    def test_probe_temp_file_uses_random_names_and_cleans_failures(self):
        m = self._import_safe_edit()
        tmp_dir = m._get_tmp_dir()
        self.assertTrue(m._probe_temp_file(tmp_dir, ".safe-edit-probe-"))

        real_mkstemp = m.tempfile.mkstemp
        fd, path = real_mkstemp(
            prefix=".safe-edit-close-", dir=tmp_dir
        )
        real_close = m.os.close
        close_calls = [0]

        def fail_first_close(value):
            close_calls[0] += 1
            if close_calls[0] == 1:
                raise OSError("close-failure")
            return real_close(value)

        with patch.object(
            m.tempfile, "mkstemp", return_value=(fd, path)
        ), patch.object(m.os, "close", side_effect=fail_first_close):
            self.assertFalse(m._probe_temp_file(tmp_dir, ".safe-edit-close-"))
        self.assertFalse(Path(path).exists())

        fd, path = real_mkstemp(
            prefix=".safe-edit-unlink-", dir=tmp_dir
        )
        real_unlink = m.os.unlink
        unlink_calls = [0]

        def fail_first_unlink(value):
            unlink_calls[0] += 1
            if unlink_calls[0] == 1:
                raise OSError("unlink-failure")
            return real_unlink(value)

        with patch.object(
            m.tempfile, "mkstemp", return_value=(fd, path)
        ), patch.object(m.os, "unlink", side_effect=fail_first_unlink):
            self.assertFalse(m._probe_temp_file(tmp_dir, ".safe-edit-unlink-"))
        self.assertFalse(Path(path).exists())

        with patch.object(
            m.tempfile, "mkstemp", side_effect=OSError("probe-failure")
        ):
            self.assertFalse(m._probe_temp_file(tmp_dir, ".safe-edit-fail-"))

    def test_check_fs_capability_random_probes_and_shared_tmp_flags(self):
        m = self._import_safe_edit()
        path = self.tmpdir / "cap-random.txt"
        path.write_bytes(b"test\n")
        tmp_dir = m._get_tmp_dir()
        real_mkstemp = m.tempfile.mkstemp

        with patch.object(
            m.tempfile, "mkstemp", wraps=real_mkstemp
        ) as mkstemp_mock:
            result = m.check_fs_capability(str(path))
        self.assertEqual(mkstemp_mock.call_count, 2)
        self.assertTrue(result["canWriteTmp"])
        self.assertTrue(result["canCreateLock"])
        prefixes = [call.kwargs.get("prefix", "") for call in mkstemp_mock.call_args_list]
        self.assertEqual(prefixes, [".safe-edit-probe-"] * 2)
        self.assertTrue(all(call.kwargs["dir"] for call in mkstemp_mock.call_args_list))
        self.assertIn(tmp_dir, [call.kwargs["dir"] for call in mkstemp_mock.call_args_list])

        calls = [0]

        def fail_tmp_probe(*args, **kwargs):
            calls[0] += 1
            if calls[0] == 2:
                raise OSError("tmp-probe-failure")
            return real_mkstemp(*args, **kwargs)

        with patch.object(
            m.tempfile, "mkstemp", side_effect=fail_tmp_probe
        ):
            failed = m.check_fs_capability(str(path))
        self.assertFalse(failed["canWriteTmp"])
        self.assertFalse(failed["canCreateLock"])
        self.assertIn("Cannot write to", " ".join(failed["suggestions"]))
        self.assertIn("Cannot create lock in", " ".join(failed["suggestions"]))

    def test_fixed_temp_probe_name_does_not_block_tmp_selection(self):
        if os.name == "nt":
            self.skipTest("fixed /tmp probe is POSIX-only")
        m = self._import_safe_edit()
        fixed = Path("/tmp/.safe-edit-probe")
        created_by_test = False
        try:
            try:
                fd = os.open(
                    str(fixed),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                )
            except FileExistsError:
                pass
            else:
                created_by_test = True
                os.close(fd)
            m._get_tmp_dir.cache_clear()
            self.assertEqual(m._get_tmp_dir(), "/tmp")
        finally:
            if created_by_test:
                fixed.unlink(missing_ok=True)
            m._get_tmp_dir.cache_clear()

    def test_target_directory_fixed_probe_name_does_not_block_random_probe(self):
        m = self._import_safe_edit()
        fixed = self.tmpdir / ".safe-edit-probe"
        created_by_test = False
        try:
            try:
                fd = os.open(
                    str(fixed),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                )
            except FileExistsError:
                pass
            else:
                created_by_test = True
                os.close(fd)
            result = m.check_fs_capability(str(self.tmpdir / "target.txt"))
            self.assertTrue(result["directoryWritable"])
        finally:
            if created_by_test:
                fixed.unlink(missing_ok=True)

    def test_check_fs_capability_returns_required_keys(self):
        """Test check_fs_capability returns all required keys."""
        m = self._import_safe_edit()
        path = self.tmpdir / "cap_test.txt"
        path.write_bytes(b"test\n")
        result = m.check_fs_capability(str(path))
        self.assertIn("directoryWritable", result)
        self.assertIn("canWriteTmp", result)
        self.assertIn("canCreateLock", result)
        self.assertIn("executionMode", result)
        self.assertIn("suggestions", result)

    def test_check_fs_capability_directory_writable(self):
        """Test check_fs_capability detects writable directory."""
        m = self._import_safe_edit()
        path = self.tmpdir / "cap_writable.txt"
        path.write_bytes(b"test\n")
        result = m.check_fs_capability(str(path))
        self.assertTrue(result["directoryWritable"])
        self.assertIn(result["executionMode"], ("full", "sandbox-safe"))

    def test_check_fs_capability_tmp_writable(self):
        """Test check_fs_capability detects writable tmp."""
        m = self._import_safe_edit()
        path = self.tmpdir / "cap_tmp.txt"
        path.write_bytes(b"test\n")
        result = m.check_fs_capability(str(path))
        self.assertTrue(result["canWriteTmp"])

    def test_check_fs_capability_lock_creatable(self):
        """Test check_fs_capability detects lock capability."""
        m = self._import_safe_edit()
        path = self.tmpdir / "cap_lock.txt"
        path.write_bytes(b"test\n")
        result = m.check_fs_capability(str(path))
        self.assertTrue(result["canCreateLock"])

    def test_check_fs_capability_full_mode_when_writable(self):
        """Test executionMode is 'full' when target dir is writable."""
        m = self._import_safe_edit()
        path = self.tmpdir / "cap_full.txt"
        path.write_bytes(b"test\n")
        result = m.check_fs_capability(str(path))
        if result["directoryWritable"]:
            self.assertEqual(result["executionMode"], "full")

    def test_check_fs_capability_sandbox_mode_when_not_writable(self):
        """Test executionMode is 'sandbox-safe' when target dir not writable but tmp works."""
        m = self._import_safe_edit()
        path = self.tmpdir / "cap_sandbox.txt"
        path.write_bytes(b"test\n")

        original_open = os.open
        def mock_open_for_probe(*args, **kwargs):
            probe_path = args[0] if args else ""
            if ".safe-edit-probe" in probe_path:
                raise OSError("read-only")
            return original_open(*args, **kwargs)

        with patch("os.open", side_effect=mock_open_for_probe):
            result = m.check_fs_capability(str(path))
            if result["canWriteTmp"]:
                self.assertIn(result["executionMode"], ("sandbox-safe", "no-lock-mode"))

    def test_check_fs_capability_suggestions_populated_on_issues(self):
        """Test suggestions list is populated when there are issues."""
        m = self._import_safe_edit()
        path = self.tmpdir / "cap_suggest.txt"
        path.write_bytes(b"test\n")
        result = m.check_fs_capability(str(path))
        # If directory is not writable, should have a suggestion
        if not result["directoryWritable"]:
            self.assertTrue(len(result["suggestions"]) > 0)

    def test_check_fs_capability_readonly_fallback(self):
        """Test executionMode is 'readonly-fallback' when nothing works."""
        m = self._import_safe_edit()
        path = self.tmpdir / "cap_readonly.txt"
        path.write_bytes(b"test\n")
        # Mock all filesystem operations to fail
        original_open = os.open
        def mock_open_readonly(*args, **kwargs):
            raise OSError("read-only filesystem")
        with patch("os.open", side_effect=mock_open_readonly):
            result = m.check_fs_capability(str(path))
            self.assertEqual(result["executionMode"], "readonly-fallback")
            self.assertFalse(result["canWriteTmp"])
            self.assertFalse(result["canCreateLock"])

    def test_stat_includes_capability_fields(self):
        """Test stat command output includes capability fields."""
        path = self.tmpdir / "stat_cap.txt"
        path.write_bytes(b"test\n")
        result = self.run_tool("stat", "--file", path, "--json")
        payload = json.loads(result.stdout)
        self.assertIn("directoryWritable", payload)
        self.assertIn("canCreateTemp", payload)
        self.assertIn("canCreateLock", payload)
        self.assertIn("executionMode", payload)
        self.assertIn("suggestions", payload)

    def test_get_lock_key_same_file_same_key(self):
        """Test _get_lock_key returns same key for same file."""
        m = self._import_safe_edit()
        path = self.tmpdir / "lock_key.txt"
        path.write_bytes(b"test\n")
        key1 = m._get_lock_key(str(path))
        key2 = m._get_lock_key(str(path))
        self.assertEqual(key1, key2)

    def test_get_lock_key_different_files_different_keys(self):
        """Test _get_lock_key returns different keys for different files."""
        m = self._import_safe_edit()
        path1 = self.tmpdir / "lock_key1.txt"
        path2 = self.tmpdir / "lock_key2.txt"
        path1.write_bytes(b"test1\n")
        path2.write_bytes(b"test2\n")
        key1 = m._get_lock_key(str(path1))
        key2 = m._get_lock_key(str(path2))
        self.assertNotEqual(key1, key2)

    def test_get_lock_key_nonexistent_file_uses_path(self):
        """Test _get_lock_key falls back to path hash for non-existent file."""
        m = self._import_safe_edit()
        path = self.tmpdir / "nonexistent.txt"
        key = m._get_lock_key(str(path))
        self.assertIsInstance(key, str)
        self.assertEqual(len(key), 32)

    def test_get_lock_key_resolves_symlinks(self):
        """Test _get_lock_key resolves symlinks to get same key."""
        m = self._import_safe_edit()
        if os.name == "nt":
            self.skipTest("Symlink test not reliable on Windows")
        path = self.tmpdir / "lock_key_symlink.txt"
        path.write_bytes(b"test\n")
        link = self.tmpdir / "lock_key_link.txt"
        try:
            link.symlink_to(path)
            key1 = m._get_lock_key(str(path))
            key2 = m._get_lock_key(str(link))
            self.assertEqual(key1, key2)
        except OSError:
            self.skipTest("Symlinks not supported")

    def test_is_cross_device_error_exdev(self):
        """EXDEV (Unix cross-device link) is recognised."""
        m = self._import_safe_edit()
        self.assertTrue(m._is_cross_device_error(OSError(errno.EXDEV, "cross-device link")))

    def test_is_cross_device_error_winerror(self):
        """Windows ERROR_NOT_SAME_DEVICE (winerror 17) is recognised."""
        m = self._import_safe_edit()
        exc = OSError(17, "The system cannot move the file to a different disk drive")
        exc.winerror = 17
        self.assertTrue(m._is_cross_device_error(exc))

    def test_is_cross_device_error_rejects_other(self):
        """Non cross-device errors are not treated as cross-device."""
        m = self._import_safe_edit()
        self.assertFalse(m._is_cross_device_error(OSError(errno.EACCES, "denied")))
        self.assertFalse(m._is_cross_device_error(OSError(errno.ENOENT, "no such file")))
        self.assertFalse(m._is_cross_device_error(OSError(errno.ENOSPC, "no space")))

    def test_replace_file_same_device_is_atomic(self):
        """On the same filesystem os.replace is used directly (one call)."""
        m = self._import_safe_edit()
        src = self.tmpdir / "src_same.txt"
        dst = self.tmpdir / "dst_same.txt"
        src.write_bytes(b"new contents\n")
        dst.write_bytes(b"old contents\n")

        calls = []
        real_replace = os.replace

        def spy(a, b):
            calls.append((str(a), str(b)))
            return real_replace(a, b)

        with patch.object(m.os, "replace", side_effect=spy):
            m._replace_file(str(src), str(dst))

        self.assertEqual(dst.read_bytes(), b"new contents\n")
        self.assertFalse(src.exists())
        self.assertEqual(len(calls), 1)

    def test_replace_file_cross_device_stages_beside_target(self):
        """A cross-device os.replace failure re-stages beside the target.

        The first os.replace raises EXDEV; the second (stage -> dst) must
        succeed, leaving the destination updated and the staging src removed.
        """
        m = self._import_safe_edit()
        src = self.tmpdir / "src_xdev.txt"
        dst = self.tmpdir / "dst_xdev.txt"
        src.write_bytes(b"new contents\n")
        dst.write_bytes(b"old contents\n")

        calls = {"n": 0}
        real_replace = os.replace

        def fake_replace(a, b):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real_replace(a, b)

        with patch.object(m.os, "replace", side_effect=fake_replace):
            m._replace_file(str(src), str(dst))

        self.assertEqual(dst.read_bytes(), b"new contents\n")
        self.assertFalse(src.exists(), "staging src must be cleaned up")
        # No leftover stage files in the target directory.
        leftovers = [p for p in self.tmpdir.iterdir() if p.name.endswith(".stage")]
        self.assertEqual(leftovers, [])

    def test_replace_file_cross_device_target_dir_unwritable_fails_closed(self):
        """When the target dir cannot stage, fail closed and keep the target."""
        m = self._import_safe_edit()
        src = self.tmpdir / "src_fallback.txt"
        dst = self.tmpdir / "dst_fallback.txt"
        src.write_bytes(b"new contents\n")
        dst.write_bytes(b"old contents\n")

        def fake_replace(a, b):
            # Every replace crosses devices in this sandbox scenario.
            raise OSError(errno.EXDEV, "Invalid cross-device link")

        def fake_mkstemp(*args, **kwargs):
            # Target-dir staging is impossible in this sandbox scenario.
            raise OSError(errno.EACCES, "Permission denied")

        with patch.object(m.os, "replace", side_effect=fake_replace), \
                patch.object(m.tempfile, "mkstemp", side_effect=fake_mkstemp), \
                patch.object(
                    m.shutil,
                    "move",
                    side_effect=AssertionError("must not use non-atomic move"),
                ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m._replace_file(str(src), str(dst))

        message = str(ctx.exception)
        self.assertIn(str(dst), message)
        self.assertIn("Permission denied", message)
        self.assertEqual(dst.read_bytes(), b"old contents\n")
        self.assertEqual(src.read_bytes(), b"new contents\n")

    def test_replace_file_copy_failure_preserves_target(self):
        """A failed staging copy must leave both target and source untouched."""
        m = self._import_safe_edit()
        src = self.tmpdir / "src_copy_failure.txt"
        dst = self.tmpdir / "dst_copy_failure.txt"
        src.write_bytes(b"new contents\n")
        dst.write_bytes(b"old contents\n")

        def fake_replace(a, b):
            raise OSError(errno.EXDEV, "Invalid cross-device link")

        def fail_copy(*args, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        with patch.object(m.os, "replace", side_effect=fake_replace), \
                patch.object(m.shutil, "copyfileobj", side_effect=fail_copy), \
                patch.object(
                    m.shutil,
                    "move",
                    side_effect=AssertionError("must not use non-atomic move"),
                ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m._replace_file(str(src), str(dst))

        self.assertIn(str(dst), str(ctx.exception))
        self.assertIn("No space left on device", str(ctx.exception))
        self.assertEqual(dst.read_bytes(), b"old contents\n")
        self.assertEqual(src.read_bytes(), b"new contents\n")
        leftovers = [
            p for p in self.tmpdir.iterdir() if p.name.endswith(".stage")
        ]
        self.assertEqual(leftovers, [])

    def test_replace_file_non_cross_device_error_reraised(self):
        """A permission error (not cross-device) must propagate unchanged."""
        m = self._import_safe_edit()
        src = self.tmpdir / "src_perm.txt"
        dst = self.tmpdir / "dst_perm.txt"
        src.write_bytes(b"new\n")
        dst.write_bytes(b"old\n")

        def fake_replace(a, b):
            raise OSError(errno.EACCES, "Permission denied")

        with patch.object(m.os, "replace", side_effect=fake_replace):
            with self.assertRaises(OSError) as ctx:
                m._replace_file(str(src), str(dst))
        self.assertEqual(ctx.exception.errno, errno.EACCES)
        # Neither file should have been changed.
        self.assertEqual(src.read_bytes(), b"new\n")
        self.assertEqual(dst.read_bytes(), b"old\n")


    def test_atomic_replace_stages_beside_target_first(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "target-stage-first.txt"
        target.write_bytes(b"old\n")
        real_mkstemp = m.tempfile.mkstemp

        with patch.object(m.tempfile, "mkstemp", wraps=real_mkstemp) as mkstemp_mock:
            m.atomic_replace(target, b"new\n", False, None, ".bak")

        self.assertEqual(target.read_bytes(), b"new\n")
        self.assertEqual(len(mkstemp_mock.call_args_list), 1)
        stage_dir = mkstemp_mock.call_args_list[0].kwargs["dir"]
        self.assertEqual(Path(stage_dir).resolve(), target.parent.resolve())

    def test_atomic_replace_falls_back_when_target_staging_is_denied(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "target-stage-fallback.txt"
        target.write_bytes(b"old\n")
        real_mkstemp = m.tempfile.mkstemp
        stage_dirs = []

        def deny_target_staging(*args, **kwargs):
            stage_dir = Path(kwargs["dir"]).resolve()
            stage_dirs.append(stage_dir)
            if stage_dir == target.parent.resolve():
                raise OSError(errno.EACCES, "Permission denied")
            return real_mkstemp(*args, **kwargs)

        with patch.object(m.tempfile, "mkstemp", side_effect=deny_target_staging):
            m.atomic_replace(target, b"new\n", False, None, ".bak")

        self.assertEqual(target.read_bytes(), b"new\n")
        self.assertEqual(stage_dirs[0], target.parent.resolve())
        self.assertEqual(stage_dirs[1], Path(m._get_tmp_dir()).resolve())

    def test_preflight_reports_runtime_and_transports(self):
        result = self.run_tool("preflight", "--json")
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["base64Available"])
        self.assertIn("stdin", payload["requestTransports"])
        self.assertTrue(payload["pythonExecutable"])

    def test_stat_many_reuses_parent_capability_probe(self):
        m = self._import_safe_edit()
        first = self.tmpdir / "stat-many-first.txt"
        second = self.tmpdir / "stat-many-second.txt"
        request = self.tmpdir / "stat-many.json"
        first.write_bytes(b"first\n")
        second.write_bytes(b"second\n")
        request.write_text(
            json.dumps({"files": [str(first), {"file": str(second)}]}),
            encoding="utf-8",
        )
        args = m.build_parser().parse_args(
            ["stat-many", "--request-file", str(request)]
        )

        with patch.object(
            m, "check_fs_capability", wraps=m.check_fs_capability
        ) as capability_mock:
            result = m.run(args)

        self.assertEqual(result["command"], "stat-many")
        self.assertEqual(result["fileCount"], 2)
        self.assertEqual(capability_mock.call_count, 1)
        self.assertEqual(
            result["files"][0]["sha256"], hashlib.sha256(b"first\n").hexdigest()
        )
        self.assertEqual(
            result["files"][1]["sha256"], hashlib.sha256(b"second\n").hexdigest()
        )

    def test_stat_many_isolates_file_errors(self):
        first = self.tmpdir / "stat-many-ok.txt"
        second = self.tmpdir / "stat-many-unknown.txt"
        third = self.tmpdir / "stat-many-also-ok.txt"
        missing = self.tmpdir / "stat-many-missing.txt"
        first.write_bytes(b"first\n")
        second.write_bytes(b"caf\xe9\n")
        third.write_bytes(b"third\n")
        request = {
            "files": [
                {"file": str(first), "read": True},
                {"file": str(second), "read": True},
                {"file": str(missing), "read": True},
                {"file": str(third), "read": True},
            ]
        }
        result = self.run_tool(
            "stat-many", "--request-stdin", "--json",
            input_text=json.dumps(request),
        )
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["partial"])
        self.assertEqual(payload["succeededFileCount"], 2)
        self.assertEqual(payload["failedFileCount"], 2)
        self.assertEqual(payload["files"][0]["content"], "first\n")
        self.assertEqual(payload["files"][3]["content"], "third\n")
        self.assertFalse(payload["files"][1]["ok"])
        self.assertEqual(
            payload["files"][1]["error"]["type"], "encoding_error"
        )
        self.assertIn("latin-1", payload["files"][1]["suggestedEncodings"])
        self.assertFalse(payload["files"][2]["ok"])
        self.assertEqual(
            payload["files"][2]["error"]["reason"], "target_not_found"
        )

    def test_transaction_edits_and_creates_as_one_request(self):
        existing = self.tmpdir / "existing-transaction.txt"
        created = self.tmpdir / "created-transaction.txt"
        request = self.tmpdir / "transaction.json"
        existing.write_bytes(b"alpha\n")
        request.write_text(
            json.dumps(
                {
                    "files": [
                        {
                            "file": str(existing),
                            "action": "edit",
                            "expectedSha256": hashlib.sha256(b"alpha\n").hexdigest(),
                            "operations": [
                                {
                                    "op": "edit",
                                    "old": "alpha",
                                    "new": "beta",
                                    "expected_count": 1,
                                }
                            ],
                        },
                        {
                            "file": str(created),
                            "action": "create",
                            "text": "new\nfile\n",
                            "encoding": "utf-8",
                            "lineEnding": "lf",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        result = self.run_tool(
            "transaction", "--request-file", request, "--json"
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["fileCount"], 2)
        self.assertEqual(payload["atomicity"], "prevalidated-with-rollback")
        self.assertFalse(payload["crashAtomic"])
        self.assertEqual(existing.read_bytes(), b"beta\n")
        self.assertEqual(created.read_bytes(), b"new\nfile\n")

    def test_transaction_reuses_prevalidated_edit_plan(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "planned-transaction.txt"
        request = self.tmpdir / "planned-transaction.json"
        target.write_bytes(b"alpha\n")
        request.write_text(
            json.dumps(
                {
                    "files": [
                        {
                            "file": str(target),
                            "action": "edit",
                            "expectedSha256": hashlib.sha256(b"alpha\n").hexdigest(),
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
                }
            ),
            encoding="utf-8",
        )
        args = m.build_parser().parse_args(
            ["transaction", "--request-file", str(request)]
        )

        with patch.object(m, "read_target", wraps=m.read_target) as read_mock, \
                patch.object(m, "apply_operation", wraps=m.apply_operation) as apply_mock, \
                patch.object(m.json, "loads", wraps=m.json.loads) as json_loads_mock:
            result = m.run(args)

        target_reads = [
            call for call in read_mock.call_args_list
            if os.path.samefile(str(call.args[0]), str(target))
        ]
        self.assertEqual(len(target_reads), 1)
        self.assertEqual(apply_mock.call_count, 1)
        self.assertEqual(json_loads_mock.call_count, 1)
        self.assertTrue(result["written"])
        self.assertEqual(target.read_bytes(), b"beta\n")

    def test_transaction_revalidates_target_before_committing_plan(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "concurrent-transaction.txt"
        request = self.tmpdir / "concurrent-transaction.json"
        target.write_bytes(b"alpha\n")
        request.write_text(
            json.dumps(
                {
                    "files": [
                        {
                            "file": str(target),
                            "action": "edit",
                            "expectedSha256": hashlib.sha256(b"alpha\n").hexdigest(),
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
                }
            ),
            encoding="utf-8",
        )
        args = m.build_parser().parse_args(
            ["transaction", "--request-file", str(request)]
        )
        def mutate_before_commit(_plans):
            target.write_bytes(b"external\n")

        with patch.object(
            m,
            "_transaction_before_mutations",
            side_effect=mutate_before_commit,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run(args)

        self.assertIn(
            "target metadata changed after transaction prevalidation",
            str(ctx.exception),
        )
        self.assertEqual(target.read_bytes(), b"external\n")

    def test_transaction_commit_mismatch_preserves_hash_diagnostics(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "commit-mismatch.txt"
        request = self.tmpdir / "commit-mismatch.json"
        target.write_bytes(b"alpha\n")
        request.write_text(
            json.dumps(
                {
                    "files": [
                        {
                            "file": str(target),
                            "action": "edit",
                            "expectedSha256": hashlib.sha256(b"alpha\n").hexdigest(),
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
                }
            ),
            encoding="utf-8",
        )
        args = m.build_parser().parse_args(
            ["transaction", "--request-file", str(request)]
        )
        real_checkpoint = m._revalidate_prepared_checkpoint
        mutated = {"done": False}

        def mutate_after_checkpoint(runtime):
            checked = real_checkpoint(runtime)
            if not mutated["done"]:
                target.write_bytes(b"external\n")
                mutated["done"] = True
            return checked

        with patch.object(
            m,
            "_revalidate_prepared_checkpoint",
            side_effect=mutate_after_checkpoint,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run(args)

        payload = m.build_error_payload(ctx.exception, command="transaction")
        self.assertEqual(payload["error"]["type"], "hash_mismatch")
        self.assertTrue(payload["publishConflict"])
        self.assertEqual(payload["failedFile"]["index"], 1)
        self.assertEqual(
            payload["expectedSha256"], hashlib.sha256(b"alpha\n").hexdigest()
        )
        self.assertEqual(
            payload["actualSha256"], hashlib.sha256(b"external\n").hexdigest()
        )
        self.assertEqual(
            payload["retryStrategy"]["expectedSha256"],
            payload["actualSha256"],
        )
        self.assertEqual(target.read_bytes(), b"external\n")

    def test_transaction_request_base64_dry_run_does_not_write(self):
        created = self.tmpdir / "base64-transaction.txt"
        request = json.dumps(
            {
                "file": str(created),
                "text": "content",
                "encoding": "utf-8",
                "lineEnding": "lf",
            }
        )
        encoded = base64.urlsafe_b64encode(request.encode("utf-8")).decode("ascii")
        result = self.run_tool(
            "transaction", "--request-base64", encoded,
            "--dry-run", "--json",
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["atomicity"], "prevalidated")
        self.assertFalse(payload["written"])
        self.assertFalse(created.exists())

    def test_transaction_payload_dry_run_does_not_write(self):
        target = self.tmpdir / "payload-dry-run.txt"
        target.write_bytes(b"    before\n")
        request = {
            "dryRun": True,
            "autoMatch": True,
            "files": [
                {
                    "file": str(target),
                    "expectedSha256": hashlib.sha256(
                        b"    before\n"
                    ).hexdigest(),
                    "operations": [
                        {
                            "op": "edit",
                            "old": "\tbefore",
                            "new": "after",
                            "expected_count": 1,
                        }
                    ],
                }
            ],
        }

        result = self.run_tool(
            "transaction",
            "--request-stdin",
            "--json",
            input_text=json.dumps(request),
        )

        payload = json.loads(result.stdout)
        self.assertTrue(payload["dryRun"])
        self.assertFalse(payload["written"])
        self.assertEqual(target.read_bytes(), b"    before\n")
        self.assertEqual(
            payload["files"][0]["operations"][0]["matchStrategy"],
            "ignore-indent",
        )

    def test_transaction_payload_rejects_unknown_top_level_option(self):
        target = self.tmpdir / "payload-unknown-option.txt"
        target.write_bytes(b"before\n")
        request = {
            "dryRun": True,
            "dryrun": False,
            "files": [
                {
                    "file": str(target),
                    "expectedSha256": hashlib.sha256(b"before\n").hexdigest(),
                    "operations": [
                        {"op": "edit", "old": "before", "new": "after"}
                    ],
                }
            ],
        }

        result = self.run_tool(
            "transaction",
            "--request-stdin",
            "--json",
            input_text=json.dumps(request),
            expect=2,
        )

        self.assertIn("unknown field", result.stdout + result.stderr)
        self.assertEqual(target.read_bytes(), b"before\n")

    def test_batch_rejects_invalid_native_operation_values(self):
        invalid_operations = (
            {"op": "delete-lines"},
            {"op": "delete", "line": 1.9},
            {"op": "insert", "line": 1},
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
                "expected_count": 2.9,
            },
            {
                "op": "replace-lines",
                "start": 1,
                "end": 1,
                "text": "x",
                "preserve_indent": "false",
            },
        )
        for operation in invalid_operations:
            with self.subTest(operation=operation):
                target = self.tmpdir / "invalid-native-operation.txt"
                target.write_bytes(b"before\n")
                result = self.run_tool(
                    "batch",
                    "--file",
                    target,
                    "--ops",
                    json.dumps([operation]),
                    "--json",
                    expect=2,
                )

                payload = json.loads(result.stdout)
                self.assertFalse(payload["ok"])
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(target.read_bytes(), b"before\n")

    def test_diff_input_rejects_hunk_missing_separator(self):
        target = self.tmpdir / "malformed-diff-input.txt"
        target.write_bytes(b"alpha\nbeta\n")
        diff = (
            "--- SEARCH\n"
            "alpha\n"
            "=======\n"
            "ALPHA\n"
            "+++ REPLACE\n"
            "--- SEARCH\n"
            "beta\n"
            "+++ REPLACE\n"
        )

        result = self.run_tool(
            "edit",
            "--file",
            target,
            "--diff-input-stdin",
            "--json",
            input_text=diff,
            expect=2,
        )

        self.assertIn("missing separator", result.stdout + result.stderr)
        self.assertEqual(target.read_bytes(), b"alpha\nbeta\n")

    def test_single_file_edit_rechecks_source_before_replace(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "single-file-lost-update.txt"
        target.write_bytes(b"alpha\n")
        expected = hashlib.sha256(b"alpha\n").hexdigest()
        args = m.build_parser().parse_args(
            [
                "edit",
                "--file",
                str(target),
                "--old",
                "alpha",
                "--new",
                "beta",
                "--expected-count",
                "1",
                "--expected-sha256",
                expected,
                "--interactive",
            ]
        )

        def external_edit_during_review(*_args):
            target.write_bytes(b"external\n")
            return True, False

        with patch.object(
            m, "prompt_interactive", side_effect=external_edit_during_review
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run(args)

        self.assertIn("changed before write", str(ctx.exception))
        self.assertEqual(target.read_bytes(), b"external\n")

    def test_edit_rejects_nul_in_output_without_allow_nul(self):
        target = self.tmpdir / "nul-output.txt"
        target.write_bytes(b"abc\n")
        replacement = self.tmpdir / "nul-output-payload.bin"
        replacement.write_bytes(b"a\x00b")

        result = self.run_tool(
            "edit",
            "--file",
            target,
            "--old",
            "abc",
            "--new-file",
            replacement,
            "--expected-count",
            "1",
            "--json",
            expect=2,
        )

        self.assertIn("output text contains NUL", result.stdout)
        self.assertEqual(target.read_bytes(), b"abc\n")

    def test_edit_enforces_max_bytes_on_output(self):
        target = self.tmpdir / "max-output-bytes.txt"
        target.write_bytes(b"a\n")

        result = self.run_tool(
            "edit",
            "--file",
            target,
            "--old",
            "a",
            "--new",
            "abcdef",
            "--expected-count",
            "1",
            "--max-bytes",
            "4",
            "--json",
            expect=2,
        )

        self.assertIn("output is 7 bytes", result.stdout)
        self.assertEqual(target.read_bytes(), b"a\n")

    def test_backup_paths_are_unique_within_one_second(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "unique-backup.txt"
        target.write_bytes(b"first\n")

        def edit(old, new):
            args = m.build_parser().parse_args(
                [
                    "edit",
                    "--file",
                    str(target),
                    "--old",
                    old,
                    "--new",
                    new,
                    "--expected-count",
                    "1",
                    "--backup",
                ]
            )
            return m.run(args)

        with patch.object(m.time, "strftime", return_value="20261106-120000"):
            first = edit("first", "second")
            second = edit("second", "third")

        first_backup = Path(first["backup"])
        second_backup = Path(second["backup"])
        self.assertNotEqual(first_backup, second_backup)
        self.assertEqual(first_backup.read_bytes(), b"first\n")
        self.assertEqual(second_backup.read_bytes(), b"second\n")
        self.assertEqual(target.read_bytes(), b"third\n")

    def test_empty_backup_suffix_is_a_structured_error(self):
        target = self.tmpdir / "empty-backup-suffix.txt"
        target.write_bytes(b"before\n")

        result = self.run_tool(
            "edit",
            "--file",
            target,
            "--old",
            "before",
            "--new",
            "after",
            "--backup",
            "--backup-suffix",
            "",
            "--json",
            expect=2,
        )

        self.assertIn("must not be empty", result.stdout + result.stderr)
        self.assertEqual(target.read_bytes(), b"before\n")

    def test_transaction_rolls_back_files_written_before_runtime_failure(self):
        m = self._import_safe_edit()
        first = self.tmpdir / "first-rollback.txt"
        second = self.tmpdir / "second-rollback.txt"
        request = self.tmpdir / "rollback-transaction.json"
        request.write_text(
            json.dumps(
                {
                    "files": [
                        {
                            "file": str(first),
                            "action": "create",
                            "text": "first",
                            "encoding": "utf-8",
                            "lineEnding": "lf",
                        },
                        {
                            "file": str(second),
                            "action": "create",
                            "text": "second",
                            "encoding": "utf-8",
                            "lineEnding": "lf",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        args = m.build_parser().parse_args(
            ["transaction", "--request-file", str(request)]
        )
        def fail_after_first(_mutation, _file_index):
            raise m.SafeEditError("injected write failure")

        with patch.object(
            m,
            "_transaction_after_mutation",
            side_effect=fail_after_first,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run(args)
        self.assertIn("transaction rolled back", str(ctx.exception))
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())

    def test_transaction_prepare_rejects_same_hash_identity_swap(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "preview-swap.txt"
        alternate = self.tmpdir / "preview-alternate.txt"
        target.write_bytes(b"alpha\n")
        alternate.write_bytes(b"alpha\n")
        alternate_identity = m._prepared_path_identity(alternate)
        args = self._transaction_args(m)
        payload = self._edit_transaction_payload(target)
        real_read = m.read_target
        swapped = {"done": False}

        def swap_before_preview_read(path, max_bytes):
            if (
                not swapped["done"]
                and os.path.realpath(str(path))
                == os.path.realpath(str(target))
            ):
                os.replace(alternate, target)
                swapped["done"] = True
            return real_read(path, max_bytes)

        with patch.object(
            m,
            "read_target",
            side_effect=swap_before_preview_read,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.prepare_transaction(args, payload)

        self.assertTrue(swapped["done"])
        self.assertIn("target identity changed", str(ctx.exception))
        self.assertEqual(
            m._prepared_path_identity(target),
            alternate_identity,
        )
        self.assertEqual(target.read_bytes(), b"alpha\n")

    def test_transaction_commit_rejects_parent_swap_with_same_hash(self):
        m = self._import_safe_edit()
        parent = self.tmpdir / "prepared-parent"
        moved = self.tmpdir / "moved-parent"
        parent.mkdir()
        target = parent / "target.txt"
        target.write_bytes(b"alpha\n")
        args = self._transaction_args(m)
        prepared = m.prepare_transaction(
            args,
            self._edit_transaction_payload(target),
        )

        parent.rename(moved)
        parent.mkdir()
        rebound = parent / target.name
        rebound.write_bytes(b"alpha\n")

        with self.assertRaises(m.SafeEditError) as ctx:
            m.commit_prepared_transaction(prepared)

        self.assertIn("parent", str(ctx.exception).lower())
        self.assertEqual((moved / target.name).read_bytes(), b"alpha\n")
        self.assertEqual(rebound.read_bytes(), b"alpha\n")

    def test_transaction_last_same_hash_swap_causes_zero_writes(self):
        m = self._import_safe_edit()
        first = self.tmpdir / "zero-write-first.txt"
        second = self.tmpdir / "zero-write-second.txt"
        alternate = self.tmpdir / "zero-write-alternate.txt"
        first.write_bytes(b"alpha\n")
        second.write_bytes(b"alpha\n")
        alternate.write_bytes(b"alpha\n")
        args = self._transaction_args(m)
        first_file = self._edit_transaction_payload(first)["files"][0]
        second_file = self._edit_transaction_payload(second)["files"][0]
        prepared = m.prepare_transaction(
            args,
            {"files": [first_file, second_file]},
        )

        def replace_last_with_same_hash(_plans):
            os.replace(alternate, second)

        with patch.object(
            m,
            "_transaction_before_mutations",
            side_effect=replace_last_with_same_hash,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.commit_prepared_transaction(prepared)

        self.assertIn("identity changed", str(ctx.exception))
        self.assertEqual(first.read_bytes(), b"alpha\n")
        self.assertEqual(second.read_bytes(), b"alpha\n")

    def test_transaction_type_change_causes_zero_writes(self):
        m = self._import_safe_edit()
        first = self.tmpdir / "type-first.txt"
        second = self.tmpdir / "type-second.txt"
        first.write_bytes(b"alpha\n")
        second.write_bytes(b"alpha\n")
        args = self._transaction_args(m)
        prepared = m.prepare_transaction(
            args,
            {
                "files": [
                    self._edit_transaction_payload(first)["files"][0],
                    self._edit_transaction_payload(second)["files"][0],
                ]
            },
        )
        second.unlink()
        second.mkdir()

        with self.assertRaises(m.SafeEditError):
            m.commit_prepared_transaction(prepared)

        self.assertEqual(first.read_bytes(), b"alpha\n")
        self.assertTrue(second.is_dir())

    @unittest.skipIf(os.name == "nt", "POSIX directory-fd semantics")
    def test_transaction_posix_parent_rebind_after_pin_causes_zero_writes(self):
        m = self._import_safe_edit()
        parent = self.tmpdir / "pinned-parent"
        moved = self.tmpdir / "pinned-parent-moved"
        parent.mkdir()
        target = parent / "target.txt"
        target.write_bytes(b"alpha\n")
        args = self._transaction_args(m)
        prepared = m.prepare_transaction(
            args,
            self._edit_transaction_payload(target),
        )

        def rebind_parent_after_pin(_plans):
            parent.rename(moved)
            parent.mkdir()
            (parent / target.name).write_bytes(b"alpha\n")

        with patch.object(
            m,
            "_transaction_before_mutations",
            side_effect=rebind_parent_after_pin,
        ):
            with self.assertRaises(m.SafeEditError):
                m.commit_prepared_transaction(prepared)

        self.assertEqual((moved / target.name).read_bytes(), b"alpha\n")
        self.assertEqual((parent / target.name).read_bytes(), b"alpha\n")

    @unittest.skipIf(os.name == "nt", "backslash is a separator on Windows")
    def test_transaction_posix_allows_backslash_in_basename(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "literal\\backslash.txt"
        target.write_bytes(b"alpha\n")

        result = m.run_transaction_payload(
            self._transaction_args(m),
            self._edit_transaction_payload(target),
        )

        self.assertTrue(result["written"])
        self.assertEqual(target.read_bytes(), b"beta\n")

    def test_transaction_successful_rollback_reports_actual_state(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "rollback-state.txt"
        target.write_bytes(b"alpha\n")

        def fail_after_write(_mutation, _file_index):
            raise RuntimeError("injected post-write failure")

        with patch.object(
            m,
            "_transaction_after_mutation",
            side_effect=fail_after_write,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertEqual(target.read_bytes(), b"alpha\n")
        self.assertFalse(payload["written"])
        self.assertTrue(payload["rolledBack"])
        self.assertFalse(payload["partialWrite"])
        self.assertFalse(payload["rollbackConflict"])

    def test_transaction_create_rollback_preserves_external_replacement(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "create-external-replace.txt"
        create_payload = {
            "files": [
                {
                    "file": str(target),
                    "action": "create",
                    "text": "owned",
                    "encoding": "utf-8",
                    "lineEnding": "lf",
                }
            ]
        }

        def replace_then_fail(_mutation, _file_index):
            target.unlink()
            target.write_bytes(b"external")
            raise RuntimeError("external replacement")

        with patch.object(
            m,
            "_transaction_after_mutation",
            side_effect=replace_then_fail,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    create_payload,
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertEqual(target.read_bytes(), b"external")
        self.assertFalse(payload["written"])
        self.assertFalse(payload["rolledBack"])
        self.assertTrue(payload["partialWrite"])
        self.assertTrue(payload["rollbackConflict"])

    def test_transaction_create_rollback_preserves_external_modification(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "create-external-modify.txt"
        create_payload = {
            "files": [
                {
                    "file": str(target),
                    "action": "create",
                    "text": "owned",
                    "encoding": "utf-8",
                    "lineEnding": "lf",
                }
            ]
        }

        def modify_then_fail(_mutation, _file_index):
            target.write_bytes(b"external")
            raise RuntimeError("external modification")

        with patch.object(
            m,
            "_transaction_after_mutation",
            side_effect=modify_then_fail,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    create_payload,
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertEqual(target.read_bytes(), b"external")
        self.assertFalse(payload["written"])
        self.assertFalse(payload["rolledBack"])
        self.assertTrue(payload["partialWrite"])
        self.assertTrue(payload["rollbackConflict"])

    def test_transaction_edit_rollback_preserves_external_replacement(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "edit-external-replace.txt"
        alternate = self.tmpdir / "edit-external-alternate.txt"
        target.write_bytes(b"alpha\n")

        def replace_then_fail(_mutation, _file_index):
            alternate.write_bytes(b"external")
            os.replace(alternate, target)
            raise RuntimeError("external replacement")

        with patch.object(
            m,
            "_transaction_after_mutation",
            side_effect=replace_then_fail,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertEqual(target.read_bytes(), b"external")
        self.assertFalse(payload["written"])
        self.assertFalse(payload["rolledBack"])
        self.assertTrue(payload["partialWrite"])
        self.assertTrue(payload["rollbackConflict"])

    def test_transaction_rollback_failure_reports_remaining_output(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "rollback-failure.txt"
        create_payload = {
            "files": [
                {
                    "file": str(target),
                    "action": "create",
                    "text": "owned",
                    "encoding": "utf-8",
                    "lineEnding": "lf",
                }
            ]
        }

        with patch.object(
            m,
            "_transaction_after_mutation",
            side_effect=RuntimeError("post-write failure"),
        ), patch.object(
            m,
            "_rollback_prepared_mutation",
            side_effect=m.SafeEditError("rollback injected failure"),
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    create_payload,
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertEqual(target.read_bytes(), b"owned")
        self.assertTrue(payload["written"])
        self.assertFalse(payload["rolledBack"])
        self.assertTrue(payload["partialWrite"])
        self.assertFalse(payload["rollbackConflict"])
        self.assertTrue(payload["rollbackErrors"])

    def test_transaction_post_write_verify_failure_rolls_back(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "post-verify-failure.txt"
        target.write_bytes(b"alpha\n")
        real_read = m._read_pinned_entry
        corrupted = {"done": False}
        output_sha = hashlib.sha256(b"beta\n").hexdigest()

        def corrupt_one_post_write_snapshot(*args, **kwargs):
            snapshot = real_read(*args, **kwargs)
            if (
                snapshot.sha256 == output_sha
                and args[1] == target.name
                and not corrupted["done"]
            ):
                corrupted["done"] = True
                return snapshot._replace(sha256="0" * 64)
            return snapshot

        with patch.object(
            m,
            "_read_pinned_entry",
            side_effect=corrupt_one_post_write_snapshot,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertTrue(corrupted["done"])
        self.assertEqual(target.read_bytes(), b"alpha\n")
        self.assertFalse(payload["written"])
        self.assertTrue(payload["rolledBack"])
        self.assertFalse(payload["partialWrite"])

    def test_transaction_partial_create_is_safely_rolled_back(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "partial-create.txt"
        create_payload = {
            "files": [
                {
                    "file": str(target),
                    "action": "create",
                    "text": "abcdef",
                    "encoding": "utf-8",
                    "lineEnding": "lf",
                }
            ]
        }
        real_write = m.os.write
        calls = {"count": 0}

        def write_part_then_fail(fd, data):
            calls["count"] += 1
            if calls["count"] == 1:
                return real_write(fd, data[:2])
            raise OSError("injected partial write")

        with patch.object(
            m.os,
            "write",
            side_effect=write_part_then_fail,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    create_payload,
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertFalse(target.exists())
        self.assertFalse(payload["written"])
        self.assertFalse(payload["rolledBack"])
        self.assertFalse(payload["partialWrite"])
        self.assertFalse(payload["rollbackConflict"])

    def test_transaction_create_fstat_failure_retains_unverified_stage(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "create-fstat-failure.txt"
        create_payload = {
            "files": [
                {
                    "file": str(target),
                    "action": "create",
                    "text": "owned",
                    "encoding": "utf-8",
                    "lineEnding": "lf",
                }
            ]
        }
        captured = {"fd": None}
        real_open = m._PreparedParentPin.open_exclusive
        real_fstat = m.os.fstat

        def capture_create_fd(pin, basename, mode):
            fd = real_open(pin, basename, mode)
            if basename.endswith(".txn"):
                captured["fd"] = fd
            return fd

        def fail_created_fstat(fd):
            if fd == captured["fd"]:
                raise OSError("injected created fstat failure")
            return real_fstat(fd)

        with patch.object(
            m._PreparedParentPin,
            "open_exclusive",
            new=capture_create_fd,
        ), patch.object(
            m.os,
            "fstat",
            side_effect=fail_created_fstat,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    create_payload,
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertFalse(target.exists())
        self.assertFalse(payload["written"])
        self.assertFalse(payload["rolledBack"])
        self.assertTrue(payload["partialWrite"])
        artifacts = list(self.tmpdir.glob(".safe-edit-*.txn"))
        self.assertEqual(len(artifacts), 1)
        diagnostics = " ".join(payload["rollbackErrors"])
        self.assertIn(
            f"artifact basename={artifacts[0].name!r}",
            diagnostics,
        )
        self.assertIn("pinned parent identity=", diagnostics)
        self.assertIn("best-effort path=", diagnostics)

    def test_transaction_stage_fstat_failure_retains_unverified_stage(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "stage-fstat-failure.txt"
        target.write_bytes(b"alpha\n")
        captured = {"fd": None}
        real_open = m._PreparedParentPin.open_exclusive
        real_fstat = m.os.fstat

        def capture_stage_fd(pin, basename, mode):
            fd = real_open(pin, basename, mode)
            if basename.endswith(".txn"):
                captured["fd"] = fd
            return fd

        def fail_stage_fstat(fd):
            if fd == captured["fd"]:
                raise OSError("injected stage fstat failure")
            return real_fstat(fd)

        with patch.object(
            m._PreparedParentPin,
            "open_exclusive",
            new=capture_stage_fd,
        ), patch.object(
            m.os,
            "fstat",
            side_effect=fail_stage_fstat,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertEqual(target.read_bytes(), b"alpha\n")
        self.assertFalse(payload["written"])
        self.assertTrue(payload["partialWrite"])
        artifacts = list(self.tmpdir.glob(".safe-edit-*.txn"))
        self.assertEqual(len(artifacts), 1)
        diagnostics = " ".join(payload["rollbackErrors"])
        self.assertIn(
            f"artifact basename={artifacts[0].name!r}",
            diagnostics,
        )
        self.assertIn("pinned parent identity=", diagnostics)
        self.assertIn("best-effort path=", diagnostics)

    def test_transaction_create_close_failure_rolls_back(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "create-close-failure.txt"
        create_payload = {
            "files": [
                {
                    "file": str(target),
                    "action": "create",
                    "text": "owned",
                    "encoding": "utf-8",
                    "lineEnding": "lf",
                }
            ]
        }
        captured = {"fd": None, "failed": False}
        real_open = m._PreparedParentPin.open_exclusive
        real_close = m.os.close

        def capture_create_fd(pin, basename, mode):
            fd = real_open(pin, basename, mode)
            if basename.endswith(".txn"):
                captured["fd"] = fd
            return fd

        def close_then_fail(fd):
            if fd == captured["fd"] and not captured["failed"]:
                captured["failed"] = True
                real_close(fd)
                raise OSError("injected created close failure")
            return real_close(fd)

        with patch.object(
            m._PreparedParentPin,
            "open_exclusive",
            new=capture_create_fd,
        ), patch.object(
            m.os,
            "close",
            side_effect=close_then_fail,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    create_payload,
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertTrue(captured["failed"])
        self.assertFalse(target.exists())
        self.assertFalse(payload["written"])
        self.assertFalse(payload["rolledBack"])
        self.assertEqual(
            list(self.tmpdir.glob(".safe-edit-*.txn")),
            [],
        )

    def test_transaction_create_fsync_failure_rolls_back(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "create-fsync-failure.txt"
        create_payload = {
            "files": [
                {
                    "file": str(target),
                    "action": "create",
                    "text": "owned",
                    "encoding": "utf-8",
                    "lineEnding": "lf",
                }
            ]
        }
        captured = {"fd": None, "failed": False}
        real_open = m._PreparedParentPin.open_exclusive
        real_fsync = m.os.fsync

        def capture_create_fd(pin, basename, mode):
            fd = real_open(pin, basename, mode)
            if basename.endswith(".txn"):
                captured["fd"] = fd
            return fd

        def fail_created_fsync(fd):
            if fd == captured["fd"] and not captured["failed"]:
                captured["failed"] = True
                raise OSError("injected created fsync failure")
            return real_fsync(fd)

        with patch.object(
            m._PreparedParentPin,
            "open_exclusive",
            new=capture_create_fd,
        ), patch.object(
            m.os,
            "fsync",
            side_effect=fail_created_fsync,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    create_payload,
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertTrue(captured["failed"])
        self.assertFalse(target.exists())
        self.assertFalse(payload["written"])
        self.assertFalse(payload["rolledBack"])
        self.assertEqual(
            list(self.tmpdir.glob(".safe-edit-*.txn")),
            [],
        )

    def test_transaction_stage_close_failure_cleans_stage(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "stage-close-failure.txt"
        target.write_bytes(b"alpha\n")
        captured = {"fd": None, "failed": False}
        real_open = m._PreparedParentPin.open_exclusive
        real_close = m.os.close

        def capture_stage_fd(pin, basename, mode):
            fd = real_open(pin, basename, mode)
            if basename.endswith(".txn"):
                captured["fd"] = fd
            return fd

        def close_stage_then_fail(fd):
            if fd == captured["fd"] and not captured["failed"]:
                captured["failed"] = True
                real_close(fd)
                raise OSError("injected stage close failure")
            return real_close(fd)

        with patch.object(
            m._PreparedParentPin,
            "open_exclusive",
            new=capture_stage_fd,
        ), patch.object(
            m.os,
            "close",
            side_effect=close_stage_then_fail,
        ):
            with self.assertRaises(m.SafeEditError):
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        self.assertTrue(captured["failed"])
        self.assertEqual(target.read_bytes(), b"alpha\n")
        self.assertEqual(
            list(self.tmpdir.glob(".safe-edit-*.txn")),
            [],
        )

    def test_transaction_stage_fsync_failure_cleans_stage(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "stage-fsync-failure.txt"
        target.write_bytes(b"alpha\n")
        captured = {"fd": None, "failed": False}
        real_open = m._PreparedParentPin.open_exclusive
        real_fsync = m.os.fsync

        def capture_stage_fd(pin, basename, mode):
            fd = real_open(pin, basename, mode)
            if basename.endswith(".txn"):
                captured["fd"] = fd
            return fd

        def fail_stage_fsync(fd):
            if fd == captured["fd"] and not captured["failed"]:
                captured["failed"] = True
                raise OSError("injected stage fsync failure")
            return real_fsync(fd)

        with patch.object(
            m._PreparedParentPin,
            "open_exclusive",
            new=capture_stage_fd,
        ), patch.object(
            m.os,
            "fsync",
            side_effect=fail_stage_fsync,
        ):
            with self.assertRaises(m.SafeEditError):
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        self.assertTrue(captured["failed"])
        self.assertEqual(target.read_bytes(), b"alpha\n")
        self.assertEqual(
            list(self.tmpdir.glob(".safe-edit-*.txn")),
            [],
        )

    def test_transaction_claim_preserves_external_generation(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "claim-external.txt"
        replacement = self.tmpdir / "claim-external-replacement.txt"
        target.write_bytes(b"alpha\n")
        real_move = m._PreparedParentPin.move_entry_noreplace
        injected = {"done": False}

        def replace_before_claim(
            pin,
            source,
            destination,
            *,
            recovery=False,
        ):
            if (
                not recovery
                and source == target.name
                and destination.endswith(".txn")
                and not injected["done"]
            ):
                replacement.write_bytes(b"external\n")
                os.replace(replacement, target)
                injected["done"] = True
            return real_move(
                pin,
                source,
                destination,
                recovery=recovery,
            )

        with patch.object(
            m._PreparedParentPin,
            "move_entry_noreplace",
            new=replace_before_claim,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertTrue(injected["done"])
        self.assertEqual(target.read_bytes(), b"external\n")
        self.assertFalse(payload["written"])
        self.assertFalse(payload["partialWrite"])
        self.assertTrue(payload["rollbackConflict"])
        self.assertEqual(
            list(self.tmpdir.glob(".safe-edit-*.txn")),
            [],
        )

    def test_transaction_edit_install_collision_preserves_external(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "edit-install-collision.txt"
        target.write_bytes(b"alpha\n")
        real_move = m._PreparedParentPin.move_entry_noreplace
        injected = {"done": False}

        def collide_before_install(
            pin,
            source,
            destination,
            *,
            recovery=False,
        ):
            if (
                not recovery
                and source.endswith(".txn")
                and destination == target.name
                and not injected["done"]
            ):
                target.write_bytes(b"external\n")
                injected["done"] = True
            return real_move(
                pin,
                source,
                destination,
                recovery=recovery,
            )

        with patch.object(
            m._PreparedParentPin,
            "move_entry_noreplace",
            new=collide_before_install,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        artifacts = list(self.tmpdir.glob(".safe-edit-*.txn"))
        self.assertEqual(target.read_bytes(), b"external\n")
        self.assertFalse(payload["written"])
        self.assertTrue(payload["partialWrite"])
        self.assertTrue(payload["rollbackConflict"])
        self.assertEqual(len(artifacts), 1)
        self.assertIn(
            str(artifacts[0].resolve()),
            " ".join(payload["rollbackErrors"]),
        )

    def test_transaction_create_install_collision_preserves_external(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "create-install-collision.txt"
        real_move = m._PreparedParentPin.move_entry_noreplace
        injected = {"done": False}

        def collide_before_install(
            pin,
            source,
            destination,
            *,
            recovery=False,
        ):
            if (
                not recovery
                and source.endswith(".txn")
                and destination == target.name
                and not injected["done"]
            ):
                target.write_bytes(b"external")
                injected["done"] = True
            return real_move(
                pin,
                source,
                destination,
                recovery=recovery,
            )

        with patch.object(
            m._PreparedParentPin,
            "move_entry_noreplace",
            new=collide_before_install,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._create_transaction_payload(target),
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertEqual(target.read_bytes(), b"external")
        self.assertFalse(payload["written"])
        self.assertFalse(payload["partialWrite"])
        self.assertTrue(payload["rollbackConflict"])
        self.assertEqual(
            list(self.tmpdir.glob(".safe-edit-*.txn")),
            [],
        )

    def test_transaction_edit_install_error_after_move_rolls_back(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "edit-install-after-move.txt"
        target.write_bytes(b"alpha\n")
        real_move = m._PreparedParentPin.move_entry_noreplace
        injected = {"done": False}

        def move_then_fail(
            pin,
            source,
            destination,
            *,
            recovery=False,
        ):
            result = real_move(
                pin,
                source,
                destination,
                recovery=recovery,
            )
            if (
                not recovery
                and source.endswith(".txn")
                and destination == target.name
                and not injected["done"]
            ):
                injected["done"] = True
                raise OSError("injected error after install")
            return result

        with patch.object(
            m._PreparedParentPin,
            "move_entry_noreplace",
            new=move_then_fail,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertEqual(target.read_bytes(), b"alpha\n")
        self.assertFalse(payload["written"])
        self.assertTrue(payload["rolledBack"])
        self.assertFalse(payload["partialWrite"])
        self.assertFalse(payload["rollbackConflict"])
        self.assertEqual(
            list(self.tmpdir.glob(".safe-edit-*.txn")),
            [],
        )

    def test_transaction_claim_error_after_move_restores_original(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "claim-after-move.txt"
        target.write_bytes(b"alpha\n")
        real_move = m._PreparedParentPin.move_entry_noreplace
        real_restore = m._restore_claimed_entry
        restore_phases = []
        injected = {"done": False}

        def move_then_fail(
            pin,
            source,
            destination,
            *,
            recovery=False,
        ):
            result = real_move(
                pin,
                source,
                destination,
                recovery=recovery,
            )
            if (
                not recovery
                and source == target.name
                and destination.endswith(".txn")
                and not injected["done"]
            ):
                injected["done"] = True
                raise OSError("injected error after claim")
            return result

        def observe_restore(*args, **kwargs):
            result = real_restore(*args, **kwargs)
            journal = kwargs["journal"]
            restore_phases.append(
                (kwargs["phase_prefix"], journal.phase)
            )
            return result
        with patch.object(
            m._PreparedParentPin,
            "move_entry_noreplace",
            new=move_then_fail,
        ), patch.object(
            m,
            "_restore_claimed_entry",
            side_effect=observe_restore,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertEqual(target.read_bytes(), b"alpha\n")
        self.assertFalse(payload["written"])
        self.assertFalse(payload["partialWrite"])
        self.assertTrue(payload["rollbackConflict"])
        self.assertEqual(
            list(self.tmpdir.glob(".safe-edit-*.txn")),
            [],
        )
        self.assertEqual(
            restore_phases,
            [
                (
                    "RECONCILE_CLAIM_RESTORE",
                    "RECONCILE_CLAIM_RESTORE_SYNCED",
                )
            ],
        )
    def test_transaction_cleanup_error_after_unlink_is_verified(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "unlink-after-success.txt"
        target.write_bytes(b"alpha\n")
        real_unlink = m._PreparedParentPin.unlink_entry
        injected = {"done": False}

        def unlink_then_fail(pin, basename, *, recovery=False):
            result = real_unlink(
                pin,
                basename,
                recovery=recovery,
            )
            if basename.endswith(".txn") and not injected["done"]:
                injected["done"] = True
                raise OSError("injected error after unlink")
            return result

        with patch.object(
            m._PreparedParentPin,
            "unlink_entry",
            new=unlink_then_fail,
        ):
            result = m.run_transaction_payload(
                self._transaction_args(m),
                self._edit_transaction_payload(target),
            )

        self.assertTrue(result["written"])
        self.assertNotIn("cleanupWarnings", result)
        self.assertEqual(target.read_bytes(), b"beta\n")
        self.assertEqual(
            list(self.tmpdir.glob(".safe-edit-*.txn")),
            [],
        )

    def test_transaction_cleanup_failure_retains_diagnostic_artifact(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "unlink-retained.txt"
        target.write_bytes(b"alpha\n")
        real_unlink = m._PreparedParentPin.unlink_entry
        injected = {"done": False}

        def fail_one_unlink(pin, basename, *, recovery=False):
            if basename.endswith(".txn") and not injected["done"]:
                injected["done"] = True
                raise OSError("injected unlink failure")
            return real_unlink(
                pin,
                basename,
                recovery=recovery,
            )

        with patch.object(
            m._PreparedParentPin,
            "unlink_entry",
            new=fail_one_unlink,
        ):
            result = m.run_transaction_payload(
                self._transaction_args(m),
                self._edit_transaction_payload(target),
            )

        artifacts = list(self.tmpdir.glob(".safe-edit-*.txn"))
        self.assertTrue(result["written"])
        self.assertEqual(target.read_bytes(), b"beta\n")
        self.assertEqual(len(artifacts), 1)
        self.assertIn("cleanupWarnings", result)
        diagnostics = " ".join(result["cleanupWarnings"])
        self.assertIn(str(artifacts[0].resolve()), diagnostics)
        self.assertIn(
            f"artifact basename={artifacts[0].name!r}",
            diagnostics,
        )
        self.assertIn("pinned parent identity=", diagnostics)
        self.assertIn("best-effort path=", diagnostics)

    def test_transaction_keyboard_interrupt_after_mutation_rolls_back(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "keyboard-after-mutation.txt"
        target.write_bytes(b"alpha\n")

        with patch.object(
            m,
            "_transaction_after_mutation",
            side_effect=KeyboardInterrupt("injected interrupt"),
        ):
            with self.assertRaises(KeyboardInterrupt) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        self.assertEqual(target.read_bytes(), b"alpha\n")
        self.assertFalse(ctx.exception._transaction_written)
        self.assertTrue(ctx.exception._transaction_rolled_back)
        self.assertFalse(ctx.exception._transaction_partial_write)
        self.assertEqual(
            list(self.tmpdir.glob(".safe-edit-*.txn")),
            [],
        )

    def test_transaction_keyboard_interrupt_during_stage_is_hidden(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "keyboard-hidden-stage.txt"

        with patch.object(
            m,
            "_write_transaction_fd",
            side_effect=KeyboardInterrupt("injected interrupt"),
        ):
            with self.assertRaises(KeyboardInterrupt) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._create_transaction_payload(target),
                )

        self.assertFalse(target.exists())
        self.assertFalse(ctx.exception._transaction_written)
        self.assertFalse(ctx.exception._transaction_partial_write)
        self.assertEqual(
            list(self.tmpdir.glob(".safe-edit-*.txn")),
            [],
        )


    def test_transaction_stage_open_success_then_interrupt_is_retained(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "stage-open-interrupt.txt"
        interrupt = KeyboardInterrupt("stage open returned then interrupted")
        captured = {"fd": None}
        real_open = m._PreparedParentPin.open_exclusive

        def open_then_interrupt(pin, basename, mode):
            fd = real_open(pin, basename, mode)
            captured["fd"] = fd
            raise interrupt

        try:
            with patch.object(
                m._PreparedParentPin,
                "open_exclusive",
                new=open_then_interrupt,
            ):
                with self.assertRaises(KeyboardInterrupt) as ctx:
                    m.run_transaction_payload(
                        self._transaction_args(m),
                        self._create_transaction_payload(target),
                    )
        finally:
            if captured["fd"] is not None:
                m.os.close(captured["fd"])

        self.assertIs(ctx.exception, interrupt)
        self.assertFalse(ctx.exception._transaction_written)
        self.assertTrue(ctx.exception._transaction_partial_write)
        artifacts = list(self.tmpdir.glob(".safe-edit-*.txn"))
        self.assertEqual(len(artifacts), 1)
        diagnostics = " ".join(
            ctx.exception._transaction_rollback_errors
        )
        self.assertIn(f"artifact basename={artifacts[0].name!r}", diagnostics)
        self.assertIn("pinned parent identity=", diagnostics)
        self.assertIn("best-effort path=", diagnostics)

    def test_transaction_stage_replacement_without_marker_is_retained(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "stage-replacement-no-marker.txt"
        external = self.tmpdir / "external-stage-generation.txt"
        external.write_bytes(b"external stage generation")
        interrupt = KeyboardInterrupt(
            "stage identity capture interrupted"
        )
        real_open = m._PreparedParentPin.open_exclusive
        real_fstat = m.os.fstat
        real_close = m.os.close
        captured = {
            "fd": None,
            "pin": None,
            "basename": None,
            "identity_failed": False,
            "replaced": False,
        }

        def capture_stage_open(pin, basename, mode):
            fd = real_open(pin, basename, mode)
            captured["fd"] = fd
            captured["pin"] = pin
            captured["basename"] = basename
            return fd

        def interrupt_before_stage_identity(fd):
            if (
                fd == captured["fd"]
                and not captured["identity_failed"]
            ):
                captured["identity_failed"] = True
                raise interrupt
            return real_fstat(fd)

        def close_then_replace_stage(fd):
            if (
                fd == captured["fd"]
                and captured["identity_failed"]
                and not captured["replaced"]
            ):
                result = real_close(fd)
                stage_path = captured["pin"].entry_path(
                    captured["basename"]
                )
                os.replace(external, stage_path)
                captured["replaced"] = True
                return result
            return real_close(fd)

        with patch.object(
            m._PreparedParentPin,
            "open_exclusive",
            new=capture_stage_open,
        ), patch.object(
            m.os,
            "fstat",
            side_effect=interrupt_before_stage_identity,
        ), patch.object(
            m.os,
            "close",
            side_effect=close_then_replace_stage,
        ):
            with self.assertRaises(KeyboardInterrupt) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._create_transaction_payload(target),
                )

        self.assertIs(ctx.exception, interrupt)
        self.assertTrue(captured["replaced"])
        self.assertFalse(target.exists())
        self.assertFalse(interrupt._transaction_written)
        self.assertTrue(interrupt._transaction_partial_write)
        artifacts = list(self.tmpdir.glob(".safe-edit-*.txn"))
        self.assertEqual(len(artifacts), 1)
        self.assertEqual(
            artifacts[0].read_bytes(),
            b"external stage generation",
        )
        diagnostics = " ".join(interrupt._transaction_rollback_errors)
        self.assertIn(
            "retained unowned or externally changed",
            diagnostics,
        )
        self.assertIn(
            f"artifact basename={artifacts[0].name!r}",
            diagnostics,
        )
    def test_transaction_install_both_endpoints_absent_is_uncertain(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "install-both-endpoints-absent.txt"
        real_move = m._PreparedParentPin.move_entry_noreplace
        injected = {"deleted": False}

        def install_then_delete_target(
            pin,
            source,
            destination,
            *,
            recovery=False,
        ):
            result = real_move(
                pin,
                source,
                destination,
                recovery=recovery,
            )
            if (
                not recovery
                and source.endswith(".txn")
                and destination == target.name
                and not injected["deleted"]
            ):
                target.unlink()
                injected["deleted"] = True
                raise OSError("install returned after target disappeared")
            return result

        with patch.object(
            m._PreparedParentPin,
            "move_entry_noreplace",
            new=install_then_delete_target,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._create_transaction_payload(target),
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertTrue(injected["deleted"])
        self.assertFalse(target.exists())
        self.assertTrue(payload["written"])
        self.assertTrue(payload["partialWrite"])
        self.assertFalse(payload["rolledBack"])
        diagnostics = " ".join(payload["rollbackErrors"])
        self.assertIn("install outcome is ambiguous", diagnostics)
        self.assertGreaterEqual(diagnostics.count("is ABSENT"), 2)

    def test_transaction_install_after_move_probe_failure_is_conservative(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "install-probe-failure.txt"
        target.write_bytes(b"alpha\n")
        real_move = m._PreparedParentPin.move_entry_noreplace
        real_stat = m._PreparedParentPin.stat_entry
        injected = {"moved": False}

        def move_then_fail(
            pin,
            source,
            destination,
            *,
            recovery=False,
        ):
            result = real_move(
                pin,
                source,
                destination,
                recovery=recovery,
            )
            if (
                not recovery
                and source.endswith(".txn")
                and destination == target.name
                and not injected["moved"]
            ):
                injected["moved"] = True
                raise OSError("install returned then failed")
            return result

        def fail_recovery_probes(pin, basename, *, recovery=False):
            if injected["moved"] and recovery:
                raise OSError("all endpoint probes failed")
            return real_stat(pin, basename, recovery=recovery)

        with patch.object(
            m._PreparedParentPin,
            "move_entry_noreplace",
            new=move_then_fail,
        ), patch.object(
            m._PreparedParentPin,
            "stat_entry",
            new=fail_recovery_probes,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertEqual(target.read_bytes(), b"beta\n")
        self.assertTrue(payload["written"])
        self.assertTrue(payload["partialWrite"])
        diagnostics = " ".join(payload["rollbackErrors"])
        self.assertIn("artifact basename=", diagnostics)
        self.assertIn("pinned parent identity=", diagnostics)
        self.assertIn("best-effort path=", diagnostics)

    def test_transaction_claim_interrupt_with_probe_failure_preserves_object(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "claim-probe-interrupt.txt"
        target.write_bytes(b"alpha\n")
        interrupt = KeyboardInterrupt("claim returned then interrupted")
        real_move = m._PreparedParentPin.move_entry_noreplace
        real_stat = m._PreparedParentPin.stat_entry
        injected = {"moved": False}

        def move_then_interrupt(
            pin,
            source,
            destination,
            *,
            recovery=False,
        ):
            result = real_move(
                pin,
                source,
                destination,
                recovery=recovery,
            )
            if (
                not recovery
                and source == target.name
                and not injected["moved"]
            ):
                injected["moved"] = True
                raise interrupt
            return result

        def fail_recovery_probes(pin, basename, *, recovery=False):
            if injected["moved"] and recovery:
                raise OSError("claim endpoint probes failed")
            return real_stat(pin, basename, recovery=recovery)

        with patch.object(
            m._PreparedParentPin,
            "move_entry_noreplace",
            new=move_then_interrupt,
        ), patch.object(
            m._PreparedParentPin,
            "stat_entry",
            new=fail_recovery_probes,
        ):
            with self.assertRaises(KeyboardInterrupt) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        self.assertIs(ctx.exception, interrupt)
        self.assertFalse(ctx.exception._transaction_written)
        self.assertTrue(ctx.exception._transaction_partial_write)
        diagnostics = " ".join(
            ctx.exception._transaction_rollback_errors
        )
        self.assertIn("artifact basename=", diagnostics)
        self.assertIn("pinned parent identity=", diagnostics)
        self.assertIn("best-effort path=", diagnostics)


    def test_transaction_helper_return_control_gap_rolls_back_same_object(self):
        m = self._import_safe_edit()
        cases = (
            ("create", KeyboardInterrupt("create helper return gap")),
            ("edit", MemoryError("edit helper return gap")),
        )
        for action, primary in cases:
            with self.subTest(action=action):
                target = self.tmpdir / f"helper-gap-{action}.txt"
                if action == "edit":
                    target.write_bytes(b"alpha\n")
                    payload = self._edit_transaction_payload(target)
                    helper_name = "_replace_pinned_bytes"
                else:
                    payload = self._create_transaction_payload(target)
                    helper_name = "_create_pinned_output"
                real_helper = getattr(m, helper_name)

                def return_then_raise(*args, **kwargs):
                    real_helper(*args, **kwargs)
                    raise primary

                with patch.object(
                    m,
                    helper_name,
                    side_effect=return_then_raise,
                ):
                    with self.assertRaises(type(primary)) as ctx:
                        m.run_transaction_payload(
                            self._transaction_args(m),
                            payload,
                        )

                self.assertIs(ctx.exception, primary)
                if action == "edit":
                    self.assertEqual(target.read_bytes(), b"alpha\n")
                else:
                    self.assertFalse(target.exists())
                self.assertFalse(primary._transaction_written)
                self.assertTrue(primary._transaction_rolled_back)
                self.assertFalse(primary._transaction_partial_write)
                self.assertEqual(
                    list(self.tmpdir.glob(".safe-edit-*.txn")),
                    [],
                )

    def test_transaction_response_control_gap_reports_committed_state(self):
        m = self._import_safe_edit()
        for index, primary in enumerate(
            (
                MemoryError("response memory error"),
                KeyboardInterrupt("response interrupt"),
            )
        ):
            with self.subTest(error=type(primary).__name__):
                target = self.tmpdir / f"response-gap-{index}.txt"
                target.write_bytes(b"alpha\n")
                with patch.object(
                    m,
                    "_transaction_before_response",
                    side_effect=primary,
                ):
                    with self.assertRaises(type(primary)) as ctx:
                        m.run_transaction_payload(
                            self._transaction_args(m),
                            self._edit_transaction_payload(target),
                        )

                self.assertIs(ctx.exception, primary)
                self.assertEqual(target.read_bytes(), b"beta\n")
                self.assertTrue(primary._transaction_written)
                self.assertTrue(primary._transaction_partial_write)
                self.assertFalse(primary._transaction_rolled_back)
                self.assertIn(
                    type(primary).__name__,
                    " ".join(primary._transaction_rollback_errors),
                )
                self.assertEqual(
                    list(self.tmpdir.glob(".safe-edit-*.txn")),
                    [],
                )

    def test_transaction_context_exit_control_reports_committed_state(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "context-exit-control.txt"
        target.write_bytes(b"alpha\n")
        primary = SystemExit("context exit failed")
        real_close = m._PreparedParentPin.close
        injected = {"done": False}

        def close_then_exit(pin, suppress_errors=False):
            result = real_close(pin, suppress_errors=suppress_errors)
            if not injected["done"]:
                injected["done"] = True
                raise primary
            return result

        with patch.object(
            m._PreparedParentPin,
            "close",
            new=close_then_exit,
        ):
            with self.assertRaises(SystemExit) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        self.assertIs(ctx.exception, primary)
        self.assertEqual(target.read_bytes(), b"beta\n")
        self.assertTrue(primary._transaction_written)
        self.assertTrue(primary._transaction_partial_write)
        self.assertIn(
            "context exit failed",
            " ".join(primary._transaction_rollback_errors),
        )

    def test_transaction_primary_control_survives_context_cleanup_control(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "primary-and-context-control.txt"
        target.write_bytes(b"alpha\n")
        primary = MemoryError("primary mutation failure")
        secondary = KeyboardInterrupt("secondary close failure")
        real_close = m._PreparedParentPin.close
        injected = {"done": False}

        def close_then_interrupt(pin, suppress_errors=False):
            result = real_close(pin, suppress_errors=suppress_errors)
            if not injected["done"]:
                injected["done"] = True
                raise secondary
            return result

        with patch.object(
            m,
            "_transaction_after_mutation",
            side_effect=primary,
        ), patch.object(
            m._PreparedParentPin,
            "close",
            new=close_then_interrupt,
        ):
            with self.assertRaises(MemoryError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        self.assertIs(ctx.exception, primary)
        self.assertEqual(target.read_bytes(), b"alpha\n")
        self.assertTrue(primary._transaction_rolled_back)
        self.assertFalse(primary._transaction_partial_write)
        self.assertIn(
            "secondary close failure",
            " ".join(primary._transaction_rollback_errors),
        )

    def test_transaction_primary_control_survives_rollback_control_and_bad_str(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "rollback-control-primary.txt"
        target.write_bytes(b"alpha\n")
        primary = KeyboardInterrupt("primary rollback trigger")
        secondary = SystemExit("rollback fsync control")
        real_fsync = m._PreparedParentPin.fsync
        injected = {"done": False}

        def fail_rollback_sync(pin, *, recovery=False):
            if recovery and not injected["done"]:
                injected["done"] = True
                raise secondary
            return real_fsync(pin, recovery=recovery)

        with patch.object(
            m,
            "_transaction_after_mutation",
            side_effect=primary,
        ), patch.object(
            m._PreparedParentPin,
            "fsync",
            new=fail_rollback_sync,
        ):
            with self.assertRaises(KeyboardInterrupt) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        self.assertIs(ctx.exception, primary)
        self.assertEqual(target.read_bytes(), b"alpha\n")
        self.assertFalse(primary._transaction_written)
        self.assertTrue(primary._transaction_partial_write)
        self.assertIn(
            "rollback fsync control",
            " ".join(primary._transaction_rollback_errors),
        )

        class UnprintableRollback(m.SafeEditError):
            def __str__(self):
                raise RuntimeError("cannot stringify rollback")

        target2 = self.tmpdir / "rollback-unprintable.txt"
        primary2 = MemoryError("primary for unprintable rollback")
        with patch.object(
            m,
            "_transaction_after_mutation",
            side_effect=primary2,
        ), patch.object(
            m,
            "_rollback_prepared_mutation",
            side_effect=UnprintableRollback(),
        ):
            with self.assertRaises(MemoryError) as ctx2:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._create_transaction_payload(target2),
                )

        self.assertIs(ctx2.exception, primary2)
        self.assertTrue(primary2._transaction_written)
        self.assertTrue(primary2._transaction_partial_write)
        self.assertIn(
            "UnprintableRollback",
            " ".join(primary2._transaction_rollback_errors),
        )


    def test_transaction_install_target_read_failure_is_ambiguous(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "install-target-read-failure.txt"
        target.write_bytes(b"alpha\n")
        real_move = m._PreparedParentPin.move_entry_noreplace
        real_read = m._read_pinned_entry
        injected = {"moved": False}

        def move_then_fail(
            pin,
            source,
            destination,
            *,
            recovery=False,
        ):
            result = real_move(
                pin,
                source,
                destination,
                recovery=recovery,
            )
            if (
                not recovery
                and source.endswith(".txn")
                and destination == target.name
                and not injected["moved"]
            ):
                injected["moved"] = True
                raise OSError("install returned then target read failed")
            return result

        def fail_installed_target_read(
            pin,
            basename,
            max_bytes,
            *,
            capture_data=True,
            recovery=False,
        ):
            if (
                injected["moved"]
                and recovery
                and basename == target.name
            ):
                raise OSError("installed target is unreadable")
            return real_read(
                pin,
                basename,
                max_bytes,
                capture_data=capture_data,
                recovery=recovery,
            )

        with patch.object(
            m._PreparedParentPin,
            "move_entry_noreplace",
            new=move_then_fail,
        ), patch.object(
            m,
            "_read_pinned_entry",
            new=fail_installed_target_read,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertTrue(injected["moved"])
        self.assertEqual(target.read_bytes(), b"beta\n")
        self.assertTrue(payload["written"])
        self.assertTrue(payload["partialWrite"])
        self.assertFalse(payload["rolledBack"])
        diagnostics = " ".join(payload["rollbackErrors"])
        self.assertIn("install outcome is ambiguous", diagnostics)
        self.assertIn("installed target is unreadable", diagnostics)
        self.assertIn("artifact basename=", diagnostics)

    def test_transaction_install_hardlink_alias_is_ambiguous(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "install-hardlink-alias.txt"
        target.write_bytes(b"alpha\n")
        probe = self.tmpdir / "hardlink-support-probe.txt"
        try:
            os.link(target, probe)
        except (NotImplementedError, OSError) as exc:
            self.skipTest(f"hard links are unavailable: {exc}")
        finally:
            if probe.exists():
                probe.unlink()

        real_move = m._PreparedParentPin.move_entry_noreplace
        injected = {"linked": False}

        def install_then_link_stage(
            pin,
            source,
            destination,
            *,
            recovery=False,
        ):
            result = real_move(
                pin,
                source,
                destination,
                recovery=recovery,
            )
            if (
                not recovery
                and source.endswith(".txn")
                and destination == target.name
                and not injected["linked"]
            ):
                os.link(target, pin.entry_path(source))
                injected["linked"] = True
                raise OSError("install returned with a hardlink alias")
            return result

        with patch.object(
            m._PreparedParentPin,
            "move_entry_noreplace",
            new=install_then_link_stage,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertTrue(injected["linked"])
        self.assertEqual(target.read_bytes(), b"beta\n")
        self.assertTrue(payload["written"])
        self.assertTrue(payload["partialWrite"])
        self.assertFalse(payload["rolledBack"])
        diagnostics = " ".join(payload["rollbackErrors"])
        self.assertIn("install outcome is ambiguous", diagnostics)
        self.assertIn("stage", diagnostics)
        self.assertIn("target", diagnostics)

    def test_transaction_claim_absent_target_unknown_quarantine_is_partial(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "claim-unknown-quarantine.txt"
        target.write_bytes(b"alpha\n")
        primary = KeyboardInterrupt("claim returned before verification")
        real_move = m._PreparedParentPin.move_entry_noreplace
        real_stat = m._PreparedParentPin.stat_entry
        injected = {"moved": False, "quarantine": None}

        def claim_then_interrupt(
            pin,
            source,
            destination,
            *,
            recovery=False,
        ):
            result = real_move(
                pin,
                source,
                destination,
                recovery=recovery,
            )
            if (
                not recovery
                and source == target.name
                and not injected["moved"]
            ):
                injected["moved"] = True
                injected["quarantine"] = destination
                raise primary
            return result

        def make_claim_state_partial(
            pin,
            basename,
            *,
            recovery=False,
        ):
            if injected["moved"] and recovery:
                if basename == target.name:
                    return None
                if basename == injected["quarantine"]:
                    raise OSError("claimed quarantine state is unknown")
            return real_stat(pin, basename, recovery=recovery)

        with patch.object(
            m._PreparedParentPin,
            "move_entry_noreplace",
            new=claim_then_interrupt,
        ), patch.object(
            m._PreparedParentPin,
            "stat_entry",
            new=make_claim_state_partial,
        ):
            with self.assertRaises(KeyboardInterrupt) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        self.assertIs(ctx.exception, primary)
        self.assertFalse(target.exists())
        self.assertFalse(primary._transaction_written)
        self.assertTrue(primary._transaction_partial_write)
        self.assertFalse(primary._transaction_rolled_back)
        diagnostics = " ".join(primary._transaction_rollback_errors)
        self.assertIn("claim endpoints are both absent or unverified", diagnostics)
        self.assertIn("artifact basename=", diagnostics)
        self.assertIn("pinned parent identity=", diagnostics)

    def test_transaction_finalization_cleanup_controls_propagate(self):
        m = self._import_safe_edit()
        for point in ("inspect", "unlink", "post_stat"):
            with self.subTest(point=point):
                target = self.tmpdir / f"finalize-control-{point}.txt"
                target.write_bytes(b"alpha\n")
                primary = KeyboardInterrupt(
                    f"finalization {point} interrupt"
                )
                real_stat = m._PreparedParentPin.stat_entry
                real_unlink = m._PreparedParentPin.unlink_entry
                state = {
                    "armed": False,
                    "injected": False,
                    "unlinked": None,
                }

                def arm_finalization(_mutation, _file_index):
                    state["armed"] = True

                def maybe_interrupt_stat(
                    pin,
                    basename,
                    *,
                    recovery=False,
                ):
                    should_interrupt = (
                        state["armed"]
                        and recovery
                        and not state["injected"]
                        and (
                            (
                                point == "inspect"
                                and basename.endswith(".txn")
                            )
                            or (
                                point == "post_stat"
                                and basename == state["unlinked"]
                            )
                        )
                    )
                    if should_interrupt:
                        state["injected"] = True
                        raise primary
                    return real_stat(
                        pin,
                        basename,
                        recovery=recovery,
                    )

                def maybe_interrupt_unlink(
                    pin,
                    basename,
                    *,
                    recovery=False,
                ):
                    if (
                        point == "unlink"
                        and state["armed"]
                        and recovery
                        and basename.endswith(".txn")
                        and not state["injected"]
                    ):
                        state["injected"] = True
                        raise primary
                    result = real_unlink(
                        pin,
                        basename,
                        recovery=recovery,
                    )
                    if (
                        point == "post_stat"
                        and state["armed"]
                        and recovery
                        and basename.endswith(".txn")
                        and state["unlinked"] is None
                    ):
                        state["unlinked"] = basename
                    return result

                with patch.object(
                    m,
                    "_transaction_after_mutation",
                    side_effect=arm_finalization,
                ), patch.object(
                    m._PreparedParentPin,
                    "stat_entry",
                    new=maybe_interrupt_stat,
                ), patch.object(
                    m._PreparedParentPin,
                    "unlink_entry",
                    new=maybe_interrupt_unlink,
                ):
                    with self.assertRaises(KeyboardInterrupt) as ctx:
                        m.run_transaction_payload(
                            self._transaction_args(m),
                            self._edit_transaction_payload(target),
                        )

                self.assertIs(ctx.exception, primary)
                self.assertTrue(state["injected"])
                if point == "post_stat":
                    self.assertEqual(target.read_bytes(), b"beta\n")
                    self.assertTrue(primary._transaction_written)
                    self.assertFalse(primary._transaction_rolled_back)
                    self.assertTrue(primary._transaction_partial_write)
                else:
                    self.assertEqual(target.read_bytes(), b"alpha\n")
                    self.assertFalse(primary._transaction_written)
                    self.assertTrue(primary._transaction_rolled_back)
                    self.assertFalse(primary._transaction_partial_write)

    def test_transaction_finalized_target_change_is_not_reported_written(self):
        m = self._import_safe_edit()
        for action in ("delete", "replace"):
            with self.subTest(action=action):
                target = self.tmpdir / f"finalized-target-{action}.txt"
                replacement = (
                    self.tmpdir / f"finalized-replacement-{action}.txt"
                )
                target.write_bytes(b"alpha\n")
                primary = MemoryError(
                    f"finalization target {action} control"
                )
                real_unlink = m._PreparedParentPin.unlink_entry
                injected = {"done": False}

                def finalize_then_change_target(
                    pin,
                    basename,
                    *,
                    recovery=False,
                ):
                    result = real_unlink(
                        pin,
                        basename,
                        recovery=recovery,
                    )
                    if (
                        recovery
                        and basename.endswith(".txn")
                        and not injected["done"]
                    ):
                        if action == "delete":
                            target.unlink()
                        else:
                            replacement.write_bytes(b"external\n")
                            os.replace(replacement, target)
                        injected["done"] = True
                        raise primary
                    return result

                with patch.object(
                    m._PreparedParentPin,
                    "unlink_entry",
                    new=finalize_then_change_target,
                ):
                    with self.assertRaises(MemoryError) as ctx:
                        m.run_transaction_payload(
                            self._transaction_args(m),
                            self._edit_transaction_payload(target),
                        )

                self.assertIs(ctx.exception, primary)
                self.assertTrue(injected["done"])
                self.assertFalse(primary._transaction_written)
                self.assertFalse(primary._transaction_rolled_back)
                self.assertTrue(primary._transaction_partial_write)
                if action == "delete":
                    self.assertFalse(target.exists())
                else:
                    self.assertEqual(target.read_bytes(), b"external\n")

    def test_transaction_unprintable_finalization_probe_preserves_primary(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "unprintable-finalization-probe.txt"
        target.write_bytes(b"alpha\n")
        primary = KeyboardInterrupt("primary finalization interrupt")
        real_unlink = m._PreparedParentPin.unlink_entry
        injected = {"done": False}

        class UnprintableProbeError(Exception):
            def __str__(self):
                raise RuntimeError("probe text is unavailable")

        def interrupt_finalization_unlink(
            pin,
            basename,
            *,
            recovery=False,
        ):
            if (
                recovery
                and basename.endswith(".txn")
                and not injected["done"]
            ):
                injected["done"] = True
                raise primary
            return real_unlink(
                pin,
                basename,
                recovery=recovery,
            )

        with patch.object(
            m._PreparedParentPin,
            "unlink_entry",
            new=interrupt_finalization_unlink,
        ), patch.object(
            m,
            "_probe_journal_artifact",
            side_effect=UnprintableProbeError(),
        ):
            with self.assertRaises(KeyboardInterrupt) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        self.assertIs(ctx.exception, primary)
        self.assertTrue(injected["done"])
        self.assertEqual(target.read_bytes(), b"beta\n")
        self.assertTrue(primary._transaction_written)
        self.assertFalse(primary._transaction_rolled_back)
        self.assertTrue(primary._transaction_partial_write)
        diagnostics = " ".join(primary._transaction_rollback_errors)
        self.assertIn("UnprintableProbeError", diagnostics)
        self.assertIn("artifact basename=", diagnostics)
        self.assertIn("pinned parent identity=", diagnostics)
        self.assertIn("best-effort path=", diagnostics)

    def test_transaction_noop_jit_revalidation_after_prior_mutation(self):
        m = self._import_safe_edit()
        for action in ("changed", "deleted", "replaced"):
            with self.subTest(action=action):
                first = self.tmpdir / f"noop-first-{action}.txt"
                second = self.tmpdir / f"noop-second-{action}.txt"
                first.write_bytes(b"alpha\n")
                second.write_bytes(b"same\n")
                payload = {
                    "files": [
                        {
                            "file": str(first),
                            "action": "edit",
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
                        },
                        {
                            "file": str(second),
                            "action": "edit",
                            "expectedSha256": hashlib.sha256(
                                b"same\n"
                            ).hexdigest(),
                            "operations": [
                                {
                                    "op": "edit",
                                    "old": "same",
                                    "new": "same",
                                    "expected_count": 1,
                                }
                            ],
                        },
                    ]
                }

                def mutate_second(_mutation, file_index):
                    if file_index != 1:
                        return
                    if action == "changed":
                        second.write_bytes(b"external\n")
                    elif action == "deleted":
                        second.unlink()
                    else:
                        replacement = (
                            self.tmpdir / f"noop-replacement-{action}.txt"
                        )
                        replacement.write_bytes(b"same\n")
                        os.replace(replacement, second)

                with patch.object(
                    m,
                    "_transaction_after_mutation",
                    side_effect=mutate_second,
                ):
                    with self.assertRaises(m.SafeEditError) as ctx:
                        m.run_transaction_payload(
                            self._transaction_args(m),
                            payload,
                        )

                error = m.build_error_payload(
                    ctx.exception,
                    command="transaction",
                )
                self.assertEqual(first.read_bytes(), b"alpha\n")
                if action == "changed":
                    self.assertEqual(second.read_bytes(), b"external\n")
                elif action == "deleted":
                    self.assertFalse(second.exists())
                else:
                    self.assertEqual(second.read_bytes(), b"same\n")
                self.assertTrue(error["rolledBack"])
                self.assertFalse(error["partialWrite"])
                self.assertEqual(
                    list(self.tmpdir.glob(".safe-edit-*.txn")),
                    [],
                )

    def test_transaction_stage_fault_and_unlink_failure_is_diagnostic(self):
        m = self._import_safe_edit()
        for fault in ("write", "fstat", "close"):
            with self.subTest(fault=fault):
                target = self.tmpdir / f"stage-cleanup-{fault}.txt"
                captured = {
                    "fd": None,
                    "fstat_failed": False,
                    "close_failed": False,
                }
                real_open = m._PreparedParentPin.open_exclusive
                real_write = m._write_transaction_fd
                real_fstat = m.os.fstat
                real_close = m.os.close
                real_unlink = m._PreparedParentPin.unlink_entry

                def capture_open(pin, basename, mode):
                    fd = real_open(pin, basename, mode)
                    captured["fd"] = fd
                    return fd

                def maybe_fail_write(fd, data):
                    if fault == "write":
                        raise OSError("stage write failed")
                    return real_write(fd, data)

                def maybe_fail_fstat(fd):
                    if (
                        fault == "fstat"
                        and fd == captured["fd"]
                        and not captured["fstat_failed"]
                    ):
                        captured["fstat_failed"] = True
                        raise OSError("stage fstat failed")
                    return real_fstat(fd)

                def maybe_fail_close(fd):
                    if (
                        fault in ("write", "close")
                        and fd == captured["fd"]
                        and not captured["close_failed"]
                    ):
                        captured["close_failed"] = True
                        real_close(fd)
                        raise OSError("stage close failed")
                    return real_close(fd)

                def fail_unlink(pin, basename, *, recovery=False):
                    if basename.endswith(".txn"):
                        raise OSError("stage unlink failed")
                    return real_unlink(
                        pin,
                        basename,
                        recovery=recovery,
                    )

                with patch.object(
                    m._PreparedParentPin,
                    "open_exclusive",
                    new=capture_open,
                ), patch.object(
                    m,
                    "_write_transaction_fd",
                    new=maybe_fail_write,
                ), patch.object(
                    m.os,
                    "fstat",
                    side_effect=maybe_fail_fstat,
                ), patch.object(
                    m.os,
                    "close",
                    side_effect=maybe_fail_close,
                ), patch.object(
                    m._PreparedParentPin,
                    "unlink_entry",
                    new=fail_unlink,
                ):
                    with self.assertRaises(m.SafeEditError) as ctx:
                        m.run_transaction_payload(
                            self._transaction_args(m),
                            self._create_transaction_payload(target),
                        )

                error = m.build_error_payload(
                    ctx.exception,
                    command="transaction",
                )
                artifacts = list(self.tmpdir.glob(".safe-edit-*.txn"))
                self.assertEqual(len(artifacts), 1)
                self.assertFalse(error["written"])
                self.assertTrue(error["partialWrite"])
                diagnostics = " ".join(error["rollbackErrors"])
                self.assertIn(
                    f"artifact basename={artifacts[0].name!r}",
                    diagnostics,
                )
                self.assertIn("pinned parent identity=", diagnostics)
                self.assertIn("best-effort path=", diagnostics)
                if fault == "write":
                    self.assertIn(
                        "staging descriptor close failed for artifact basename=",
                        diagnostics,
                    )
                    self.assertIn("OSError: stage close failed", diagnostics)
                artifacts[0].unlink()

    def test_transaction_success_leaves_no_transaction_artifacts(self):
        m = self._import_safe_edit()
        edited = self.tmpdir / "success-clean-edit.txt"
        created = self.tmpdir / "success-clean-create.txt"
        edited.write_bytes(b"alpha\n")
        payload = {
            "files": [
                self._edit_transaction_payload(edited)["files"][0],
                self._create_transaction_payload(created)["files"][0],
            ]
        }

        result = m.run_transaction_payload(
            self._transaction_args(m),
            payload,
        )

        self.assertTrue(result["written"])
        self.assertEqual(edited.read_bytes(), b"beta\n")
        self.assertEqual(created.read_bytes(), b"owned")
        self.assertEqual(
            list(self.tmpdir.glob(".safe-edit-*.txn")),
            [],
        )

    def test_transaction_same_byte_metadata_change_blocks_rollback(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "same-byte-metadata.txt"
        target.write_bytes(b"alpha\n")
        external_mtime = {"value": None}

        def rewrite_same_bytes_then_fail(mutation, _file_index):
            current = target.stat()
            target.write_bytes(b"beta\n")
            changed_mtime = current.st_mtime_ns + 2_000_000_000
            os.utime(
                target,
                ns=(current.st_atime_ns, changed_mtime),
            )
            external_mtime["value"] = target.stat().st_mtime_ns
            raise RuntimeError("external same-byte rewrite")

        with patch.object(
            m,
            "_transaction_after_mutation",
            side_effect=rewrite_same_bytes_then_fail,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertEqual(target.read_bytes(), b"beta\n")
        self.assertEqual(
            target.stat().st_mtime_ns,
            external_mtime["value"],
        )
        self.assertFalse(payload["written"])
        self.assertTrue(payload["partialWrite"])
        self.assertTrue(payload["rollbackConflict"])
        self.assertEqual(
            len(list(self.tmpdir.glob(".safe-edit-*.txn"))),
            1,
        )

    @unittest.skipIf(os.name == "nt", "POSIX directory-fd recovery")
    def test_transaction_rollback_uses_pinned_parent_after_rebind(self):
        m = self._import_safe_edit()
        parent = self.tmpdir / "rollback-parent"
        moved = self.tmpdir / "rollback-parent-moved"
        parent.mkdir()
        target = parent / "target.txt"
        target.write_bytes(b"alpha\n")

        def rebind_parent_then_fail(_mutation, _file_index):
            parent.rename(moved)
            parent.mkdir()
            (parent / target.name).write_bytes(b"new-parent")
            raise RuntimeError("parent rebound after mutation")

        with patch.object(
            m,
            "_transaction_after_mutation",
            side_effect=rebind_parent_then_fail,
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        payload = m.build_error_payload(
            ctx.exception,
            command="transaction",
        )
        self.assertEqual(
            (moved / target.name).read_bytes(),
            b"alpha\n",
        )
        self.assertEqual(
            (parent / target.name).read_bytes(),
            b"new-parent",
        )
        self.assertTrue(payload["rolledBack"])
        self.assertEqual(
            list(moved.glob(".safe-edit-*.txn")),
            [],
        )
        self.assertEqual(
            list(parent.glob(".safe-edit-*.txn")),
            [],
        )

    def test_transaction_large_commit_verification_is_streaming(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "large-streaming.txt"
        original = b"alpha\n" + (b"x" * (10 * 1024 * 1024))
        target.write_bytes(original)
        payload = {
            "files": [
                {
                    "file": str(target),
                    "action": "edit",
                    "expectedSha256": hashlib.sha256(
                        original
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
        }
        args = self._transaction_args(m)
        prepared = m.prepare_transaction(args, payload)
        real_read = m._read_pinned_entry
        capture_flags = []

        def record_capture(*args, **kwargs):
            capture_flags.append(
                kwargs.get("capture_data", True)
            )
            return real_read(*args, **kwargs)

        with patch.object(
            m,
            "_read_pinned_entry",
            side_effect=record_capture,
        ):
            result = m.commit_prepared_transaction(prepared)

        self.assertTrue(result["written"])
        self.assertTrue(capture_flags)
        self.assertFalse(any(capture_flags))
        self.assertEqual(
            target.stat().st_size,
            len(original) - 1,
        )

    def test_path_lock_key_survives_atomic_replace(self):
        m = self._import_safe_edit()
        path = self.tmpdir / "stable-path-lock.txt"
        path.write_bytes(b"before\n")
        before = m._get_lock_key(str(path))
        m.atomic_replace(path, b"after\n", False, None, ".bak")
        self.assertEqual(m._get_lock_key(str(path)), before)

    def test_file_lock_survives_atomic_replace(self):
        m = self._import_safe_edit()
        path = self.tmpdir / "held-path-lock.txt"
        path.write_bytes(b"before\n")
        with m.FileLock(path, 0.1, 0):
            m.atomic_replace(path, b"after\n", False, None, ".bak")
            with self.assertRaises(m.SafeEditError):
                with m.FileLock(path, 0.05, 0):
                    pass

    def test_hardlink_alias_uses_inode_lock_and_releases_partial_lock(self):
        m = self._import_safe_edit()
        first = self.tmpdir / "hardlink-first.txt"
        alias = self.tmpdir / "hardlink-alias.txt"
        first.write_bytes(b"content\n")
        try:
            os.link(first, alias)
        except OSError as exc:
            self.skipTest(f"hardlinks unavailable: {exc}")

        with m.FileLock(first, 0.1, 0):
            with self.assertRaises(m.SafeEditError):
                with m.FileLock(alias, 0.05, 0):
                    pass
        with m.FileLock(alias, 0.1, 0):
            pass

    def test_stat_and_inspect_do_not_split_records_for_line_count(self):
        m = self._import_safe_edit()
        path = self.tmpdir / "line-count.txt"
        original = b"alpha\r\nbeta"
        path.write_bytes(original)
        encoding, text = m.detect_and_decode(original, "auto")
        capability = {
            "directoryWritable": True,
            "canWriteTmp": True,
            "canCreateLock": True,
            "executionMode": "full",
            "suggestions": [],
        }
        with patch.object(
            m, "split_records", side_effect=AssertionError("unexpected split")
        ):
            stat_result = m.stat_target(
                path, original, encoding, text, capability
            )
            inspect_result = m.inspect_target(path, original, encoding, text)
        self.assertEqual(stat_result["lineCount"], 2)
        self.assertEqual(inspect_result["lineCount"], 2)

    def test_apply_operations_reuses_line_records(self):
        m = self._import_safe_edit()
        text = "one\ntwo\nthree\nfour\nfive\n"
        operations = [
            {"op": "insert", "line": 2, "text": "inserted"},
            {"op": "replace-lines", "start": 3, "end": 3, "text": "TWO"},
            {"op": "delete-lines", "start": 5, "end": 5},
            {"op": "append", "text": "tail"},
        ]
        expected = text
        expected_results = []
        for operation in operations:
            expected, changed, op, strategy = m.apply_operation(
                expected, operation, "\n"
            )
            expected_results.append(
                {"index": len(expected_results) + 1, "op": op,
                 "changed": changed, "matchStrategy": strategy}
            )

        with patch.object(
            m,
            "_split_keepends_records",
            wraps=m._split_keepends_records,
        ) as split_mock:
            actual, actual_results = m.apply_operations(
                text, operations, "\n"
            )
        self.assertEqual(actual, expected)
        self.assertEqual(actual_results, expected_results)
        self.assertEqual(split_mock.call_count, 1)

    def test_apply_operations_absolute_line_batch_uses_input_coordinates(self):
        m = self._import_safe_edit()
        text = "one\ntwo\nthree\nfour\nfive\nsix\n"
        operations = [
            {"op": "delete-lines", "start": 2, "end": 2},
            {"op": "replace-lines", "start": 4, "end": 4, "text": "FOUR"},
            {"op": "delete-lines", "start": 6, "end": 6},
            {"op": "insert", "line": 1, "text": "zero"},
        ]
        actual, results = m.apply_operations(text, operations, "\n")
        self.assertEqual(actual, "zero\none\nthree\nFOUR\nfive\n")
        self.assertEqual([item["index"] for item in results], [1, 2, 3, 4])
        self.assertEqual(
            [item["op"] for item in results],
            ["delete-lines", "replace-lines", "delete-lines", "insert"],
        )

    def test_mixed_batch_line_error_explains_sequential_semantics(self):
        m = self._import_safe_edit()
        text = "one\ntwo\nthree\n"
        operations = [
            {"op": "delete-lines", "start": 1, "end": 1},
            {"op": "edit", "old": "three", "new": "THREE", "expected_count": 1},
            {"op": "delete-lines", "start": 3, "end": 3},
        ]
        with self.assertRaises(m.SafeEditError) as ctx:
            m.apply_operations(text, operations, "\n")
        message = str(ctx.exception)
        self.assertIn("end must be <= line count", message)
        self.assertIn("mixed batch", message)
        self.assertIn("anchor_pattern", message)

    def test_ignore_indent_builds_line_index_once(self):
        m = self._import_safe_edit()
        text = "".join(
            "    target line\n" if index % 10 == 0 else "    ordinary line\n"
            for index in range(500)
        )
        operation = {
            "old": "\ttarget line",
            "new": "changed",
            "expected_count": 50,
        }
        with patch.object(
            m,
            "_build_line_position_index",
            wraps=m._build_line_position_index,
        ) as index_mock:
            result, changed, _strategy = m.apply_literal_edit(
                text, operation, "\n", ignore_indent=True
            )
        self.assertEqual(changed, 50)
        self.assertEqual(result.count("changed"), 50)
        self.assertEqual(index_mock.call_count, 1)

    def test_context_filter_uses_local_windows(self):
        m = self._import_safe_edit()
        text = "scope-A\nneedle\n" * 200
        operation = {"old": "needle", "new": "changed", "first": True}
        with patch.object(
            m, "_context_before_window", wraps=m._context_before_window
        ) as window_mock:
            result, changed, _strategy = m.apply_literal_edit(
                text,
                operation,
                "\n",
                context_before="scope-A",
            )
        self.assertEqual(changed, 1)
        self.assertIn("changed", result)
        self.assertEqual(window_mock.call_count, 1)

    def test_context_first_scans_all_when_expected_count_is_set(self):
        m = self._import_safe_edit()
        text = "scope-A\nneedle\n" * 200
        operation = {
            "old": "needle",
            "new": "changed",
            "first": True,
            "expected_count": 200,
        }
        with patch.object(
            m, "_context_before_window", wraps=m._context_before_window
        ) as window_mock:
            result, changed, _strategy = m.apply_literal_edit(
                text,
                operation,
                "\n",
                context_before="scope-A",
            )

        self.assertEqual(changed, 1)
        self.assertEqual(result.count("changed"), 1)
        self.assertEqual(window_mock.call_count, 200)

    def test_normalize_whitespace_context_uses_direct_spans(self):
        m = self._import_safe_edit()
        text = "scope-A\nneedle   one\nscope-B\nneedle \t one\n"
        operation = {
            "old": "needle one",
            "new": "changed",
            "expected_count": 1,
        }
        with patch.object(
            m,
            "_WhitespacePositionMapper",
            side_effect=AssertionError("direct spans should bypass the mapper"),
        ):
            result, changed, strategy = m.apply_literal_edit(
                text,
                operation,
                "\n",
                normalize_whitespace=True,
                context_before="scope-B",
            )
        self.assertEqual(result, "scope-A\nneedle   one\nscope-B\nchanged\n")
        self.assertEqual(changed, 1)
        self.assertEqual(strategy, "normalize-whitespace")

    def test_regex_unlimited_path_skips_precount(self):
        m = self._import_safe_edit()
        real_pattern = m.re.compile(r"value=\d+")

        class PatternProxy:
            def finditer(self, _text):
                raise AssertionError("unlimited regex path should not pre-count")

            def subn(self, replacement, text, count=0):
                return real_pattern.subn(replacement, text, count=count)

        operation = {
            "pattern": r"value=\d+",
            "replacement": "value=0",
            "expected_count": 2,
        }
        with patch.object(m.re, "compile", return_value=PatternProxy()):
            result, changed, strategy = m.apply_regex_edit(
                "value=1 value=2", operation, "\n"
            )
        self.assertEqual(result, "value=0 value=0")
        self.assertEqual(changed, 2)
        self.assertEqual(strategy, "regex")

    def test_performance_benchmark_quick_json(self):
        benchmark = REPO_ROOT / "tests" / "perf" / "benchmark.py"
        completed = subprocess.run(
            [
                sys.executable,
                str(benchmark),
                "--sizes-mib",
                "0.01",
                "--iterations",
                "1",
                "--warmups",
                "0",
                "--context-matches",
                "10",
                "--json",
            ],
            cwd=self.tmpdir,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        names = {item["name"] for item in payload["results"]}
        results_by_name = {
            item["name"]: item for item in payload["results"]
        }
        self.assertIn("core.verify-file-bytes-streaming", names)
        self.assertFalse(
            results_by_name["core.batch-literal-ops"]["fastPathEligible"]
        )
        self.assertIn("cli.inspect", names)
        self.assertIn("cli.stat", names)
        self.assertIn("core.batch-line-ops", names)
        self.assertIn("core.batch-literal-ops", names)
        self.assertIn("core.normalize-whitespace-tail", names)
        self.assertIn("core.normalize-whitespace-first-many", names)
        self.assertIn("core.normalize-whitespace-context-tail", names)
        self.assertIn("core.trim-trailing-whitespace", names)
        self.assertIn("core.closest-match-repeated-miss", names)
        self.assertIn("core.closest-match-multiline-miss", names)
        self.assertIn("core.closest-match-high-diversity-miss", names)
        self.assertIn("core.compact-diff-reordered-repetitions", names)
        for item in payload["results"]:
            self.assertGreaterEqual(item["medianMs"], 0)
            self.assertGreaterEqual(item["p95Ms"], item["minMs"])


    def test_ignore_eol_mapper_maps_mixed_line_endings(self):
        m = self._import_safe_edit()
        text = "a\r\nb\rc\nd\r\n"
        mapper = m._EolPositionMapper(text)
        expected_boundaries = (0, 1, 3, 4, 5, 6, 7, 8, 10)
        self.assertEqual(
            [mapper._advance_to(index) for index in range(9)],
            list(expected_boundaries),
        )
        self.assertEqual(mapper._advance_to(2), 3)

    def test_ignore_eol_mapper_handles_many_matches(self):
        m = self._import_safe_edit()
        text = "value\r\n" * 500
        operation = {
            "old": "value\n",
            "new": "done\n",
            "expected_count": 500,
        }
        result, changed, _strategy = m.apply_literal_edit(
            text, operation, "\r\n", ignore_eol=True
        )
        self.assertEqual(changed, 500)
        self.assertEqual(result, "done\r\n" * 500)

    def test_normalize_whitespace_mapper_handles_tail_and_multiple_matches(self):
        m = self._import_safe_edit()
        prefix = "ordinary value " * 1000
        text = prefix + "alpha   beta / alpha beta"
        normalized = m.normalize_for_match(text, normalize_whitespace=True)
        normalized_start = normalized.index("alpha beta")
        mapper = m._WhitespacePositionMapper(text)
        original_start, original_length = mapper.map_span(
            normalized_start,
            len("alpha beta"),
        )
        self.assertEqual(text[original_start:original_start + original_length], "alpha   beta")

        result, changed, _strategy = m.apply_literal_edit(
            text,
            {"old": "alpha beta", "new": "done", "expected_count": 2},
            "\n",
            normalize_whitespace=True,
        )
        self.assertEqual(changed, 2)
        self.assertEqual(result, prefix + "done / done")

    def test_ignore_indent_line_index_is_lazy(self):
        m = self._import_safe_edit()
        with patch.object(
            m,
            "_build_line_position_index",
            wraps=m._build_line_position_index,
        ) as index_mock:
            with self.assertRaises(m.SafeEditError):
                m.apply_literal_edit(
                    "    ordinary\n",
                    {"old": "\tmissing", "new": "changed"},
                    "\n",
                    ignore_indent=True,
                )
            with self.assertRaises(m.SafeEditError):
                m.apply_literal_edit(
                    "    target\n    target\n",
                    {
                        "old": "\ttarget",
                        "new": "changed",
                        "expected_count": 3,
                    },
                    "\n",
                    ignore_indent=True,
                )
            result, changed, _strategy = m.apply_literal_edit(
                "    target\n    target\n",
                {
                    "old": "    target",
                    "new": "changed",
                    "expected_count": 2,
                },
                "\n",
                ignore_indent=True,
            )
        self.assertEqual(changed, 2)
        self.assertEqual(result, "    changed\n    changed\n")
        self.assertEqual(index_mock.call_count, 0)

    def test_regex_no_match_precedes_invalid_replacement(self):
        m = self._import_safe_edit()
        operation = {"pattern": "missing", "replacement": r"\9"}
        with self.assertRaises(m.SafeEditError) as ctx:
            m.apply_regex_edit("content", operation, "\n")
        self.assertIn("not found", str(ctx.exception))

        unchanged, changed, strategy = m.apply_regex_edit(
            "content",
            {**operation, "no_op_ok": True},
            "\n",
        )
        self.assertEqual((unchanged, changed, strategy), ("content", 0, "regex"))


    def test_compact_diff_bounds_reordered_repetitive_input(self):
        m = self._import_safe_edit()
        before = "left\nright\n" * 4000
        after = "right\nleft\n" * 4000
        real_unified_diff = m.difflib.unified_diff
        compared_sizes = []

        def track_window(before_lines, after_lines, *args, **kwargs):
            compared_sizes.append((len(before_lines), len(after_lines)))
            return real_unified_diff(before_lines, after_lines, *args, **kwargs)

        started = time.perf_counter()
        with patch.object(
            m.difflib, "unified_diff", side_effect=track_window
        ):
            diff, truncated = m.generate_compact_diff(
                Path("reordered.txt"), before, after, 3
            )
        elapsed = time.perf_counter() - started

        self.assertTrue(truncated)
        self.assertIn("--- reordered.txt (before)", diff)
        self.assertIn("+++ reordered.txt (after)", diff)
        self.assertLessEqual(
            len(diff),
            m._COMPACT_DIFF_MAX_CHARS
            + len("\n... [compact diff truncated]"),
        )
        self.assertTrue(
            all(
                max(pair) <= m._COMPACT_DIFF_MAX_INPUT_LINES
                for pair in compared_sizes
            )
        )
        self.assertLess(elapsed, 5.0)

    def test_normalize_whitespace_first_consumes_only_first_span(self):
        m = self._import_safe_edit()
        text = "alpha   beta / alpha\tbeta / alpha beta"
        real_iter = m._iter_whitespace_spans

        def guarded_spans(*args, **kwargs):
            spans = real_iter(*args, **kwargs)
            yield next(spans)
            raise AssertionError("first=True must not materialize later spans")

        with patch.object(
            m, "_iter_whitespace_spans", side_effect=guarded_spans
        ):
            result, changed, strategy = m.apply_literal_edit(
                text,
                {"old": "alpha beta", "new": "done", "first": True},
                "\n",
                normalize_whitespace=True,
            )

        self.assertEqual(result, "done / alpha\tbeta / alpha beta")
        self.assertEqual(changed, 1)
        self.assertEqual(strategy, "normalize-whitespace")

    def test_fuzzy_single_line_prefilter_adapts_without_changing_result(self):
        m = self._import_safe_edit()
        pattern = "abcdefghijklmnopqrstuvwxyz" * 4
        lines = [
            hashlib.sha512(f"candidate-{index}".encode("ascii")).hexdigest()
            for index in range(512)
        ]
        lines[400] = pattern[:-1] + "X"
        with patch.object(
            m,
            "_fuzzy_lcs_ratio_upper",
            side_effect=AssertionError("small workload must skip LCS"),
        ):
            direct = m._single_line_prefilter(lines, pattern, len(lines) - 1)
        with patch.object(
            m, "_FUZZY_SINGLELINE_LCS_MIN_COMPARISON_UNITS", 1
        ), patch.object(
            m, "_fuzzy_lcs_ratio_upper", wraps=m._fuzzy_lcs_ratio_upper
        ) as lcs:
            filtered = m._single_line_prefilter(lines, pattern, len(lines) - 1)
        self.assertEqual(direct, filtered)
        self.assertEqual(direct[2], 400)
        self.assertGreater(lcs.call_count, 0)

    def test_high_diversity_fuzzy_miss_scans_once_without_candidate_loss(self):
        m = self._import_safe_edit()

        class CountingText(str):
            def __new__(cls, value):
                instance = super().__new__(cls, value)
                instance.splitlines_calls = 0
                return instance

            def splitlines(self, keepends=False):
                self.splitlines_calls += 1
                return super().splitlines(keepends)

        def digest(seed):
            return "".join(
                hashlib.sha512(f"{seed}-{part}".encode("ascii")).hexdigest()
                for part in range(2)
            )

        text = CountingText(
            "\n".join(digest(f"line-{index}") for index in range(1000))
        )
        pattern = digest("not-present")
        real_matcher = m.difflib.SequenceMatcher
        ratio_calls = 0

        class CountingMatcher:
            def __init__(self, *args, **kwargs):
                self._inner = real_matcher(*args, **kwargs)

            def ratio(self):
                nonlocal ratio_calls
                ratio_calls += 1
                return self._inner.ratio()

            def __getattr__(self, name):
                return getattr(self._inner, name)

        with patch.object(m.difflib, "SequenceMatcher", CountingMatcher):
            result = m.find_closest_match(text, pattern)

        self.assertIsNone(result)
        self.assertLessEqual(text.splitlines_calls, 1)
        # The top-256 set is only a seed. Every candidate whose safe upper
        # bound can still reach the threshold must remain eligible.
        self.assertGreater(ratio_calls, 256)
        self.assertLessEqual(ratio_calls, 1000)

    def test_fuzzy_seed_does_not_hide_best_candidate_after_256_lines(self):
        m = self._import_safe_edit()
        pattern = "abcdefghijklmnopqrstuvwxyz"
        distractors = [
            ("ab" * 13) + f"-{index:03d}"
            for index in range(300)
        ]
        best = "acegikmoqsuwy"
        match = m.find_closest_match_result(
            "\n".join(distractors + [best]),
            pattern,
        )

        self.assertIsNotNone(match)
        self.assertEqual(match.line, 301)
        self.assertEqual(match.fragment, best)
        self.assertAlmostEqual(match.similarity, 2 / 3)

    def test_fuzzy_workers_agree_and_choose_earliest_cross_chunk_tie(self):
        m = self._import_safe_edit()
        lines = [f"noise-{index:04d}-zzzz" for index in range(1024)]
        lines[300] = "abcdxfghij"
        lines[900] = "abcdxfghij"
        text = "\n".join(lines)
        pattern = "abcdefghij"
        module_dir = str(REPO_ROOT / "skills" / "safe-edit")
        sys.path.insert(0, module_dir)
        try:
            results = [
                m.find_closest_match_result(text, pattern, workers=workers)
                for workers in (1, 2, 4)
            ]
        finally:
            sys.path.pop(0)

        self.assertTrue(all(result is not None for result in results))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0], results[2])
        self.assertEqual(results[0].line, 301)

    def test_fuzzy_single_line_substring_selection_and_true_similarity(self):
        m = self._import_safe_edit()
        match = m.find_closest_match_result(
            "xx target yy\ntarget",
            "target",
        )
        self.assertIsNotNone(match)
        self.assertEqual(match.line, 1)
        self.assertEqual(
            m._find_closest_start(
                ["xx target yy", "target"],
                ("target",),
            ),
            (1, 1.0, 0),
        )
        self.assertAlmostEqual(match.similarity, 2 * 6 / (6 + 12))
        self.assertEqual(match.expected, "target")

        self.assertIsNone(
            m.find_closest_match("ab", "abcdefghij")
        )
        boundary = m.find_closest_match_result("abc", "abcdefghij")
        self.assertIsNotNone(boundary)
        self.assertAlmostEqual(boundary.similarity, 6 / 13)

    def test_fuzzy_cached_full_expected_is_not_reused_for_truncated_old(self):
        m = self._import_safe_edit()
        actual = "alpha\nalpha beta gamma deltX\n"
        full_expected = "alpha beta gamma delta"
        cached = m.find_closest_match_result(actual, full_expected)
        self.assertIsNotNone(cached)
        self.assertEqual(cached.line, 2)

        analysis = m.analyze_match_failure(
            "alpha",
            actual,
            closest_match=cached,
        )
        explanation = m.explain_match_failure(
            "alpha",
            actual,
            closest_match=cached,
        )
        self.assertEqual(analysis["closestMatch"]["line"], 1)
        self.assertIn("at line 1:", explanation)

    def test_fuzzy_span_handles_all_splitline_separators_and_unicode(self):
        m = self._import_safe_edit()
        separators = (
            "\n", "\r\n", "\r", "\v", "\f", "\x1c",
            "\x1d", "\x1e", "\x85", "\u2028", "\u2029",
        )
        prefix = "前🙂"
        fragment = "  目标Ω  "
        for separator in separators:
            with self.subTest(separator=repr(separator)):
                text = prefix + separator + fragment + separator + "尾"
                match = m.find_closest_match_result(text, "目标Ω")
                self.assertIsNotNone(match)
                self.assertEqual(match.line, 2)
                self.assertEqual(match.start, len(prefix + separator))
                self.assertEqual(match.length, len(fragment))
                self.assertEqual(match.fragment, fragment)

        self.assertEqual(
            m.find_closest_match("a\n\nb", "a\n\n"),
            (1, "a\n"),
        )

    def test_transaction_hashes_each_planned_buffer_once(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "transaction-hash-count.txt"
        original = b"alpha\n"
        output = b"beta\n"
        target.write_bytes(original)
        expected = hashlib.sha256(original).hexdigest()
        args = m.build_parser().parse_args(
            ["transaction", "--no-lock", "--json"]
        )
        calls = []
        real_sha256 = m.hashlib.sha256

        def counted_sha256(value=b""):
            calls.append(value)
            return real_sha256(value)

        with patch.object(m.hashlib, "sha256", side_effect=counted_sha256):
            result = m.run_transaction_payload(
                args,
                {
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
                    ]
                },
            )

        self.assertTrue(result["written"])
        self.assertEqual(target.read_bytes(), output)
        self.assertEqual(
            sum(value == original for value in calls),
            1,
            calls,
        )
        self.assertEqual(
            sum(value == output for value in calls),
            1,
            calls,
        )

    def test_import_defers_process_pool_modules(self):
        module_dir = REPO_ROOT / "skills" / "safe-edit"
        code = (
            "import sys;"
            f"sys.path.insert(0, {str(module_dir)!r});"
            "import safe_edit;"
            "print('concurrent.futures.process' in sys.modules)"
        )
        completed = subprocess.run(
            [sys.executable, "-c", code],
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "False")


    def test_strict_file_compare_chunk_boundaries_and_errors(self):
        m = self._import_safe_edit()
        chunk_size = m._TRANSACTION_VERIFY_CHUNK_BYTES
        path = self.tmpdir / "strict-compare.bin"

        for size in (0, chunk_size - 1, chunk_size, chunk_size + 1, chunk_size * 2 + 17):
            payload = bytes(index % 251 for index in range(size))
            path.write_bytes(payload)
            self.assertTrue(m._compare_file_bytes_strict(path, payload))
            self.assertTrue(m._file_bytes_equal(path, payload))
            if payload:
                for index in (0, len(payload) // 2, len(payload) - 1):
                    altered = bytearray(payload)
                    altered[index] ^= 1
                    self.assertFalse(
                        m._compare_file_bytes_strict(path, bytes(altered))
                    )
                self.assertFalse(
                    m._compare_file_bytes_strict(path, payload[:-1])
                )
                self.assertFalse(
                    m._compare_file_bytes_strict(path, payload + b"x")
                )
            else:
                self.assertFalse(m._compare_file_bytes_strict(path, b"x"))

        payload = b"q" * (chunk_size + 1)
        requests = []

        class Reader:
            def __init__(self, value):
                self.value = value
                self.offset = 0

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def read(self, amount):
                requests.append(amount)
                start = self.offset
                self.offset = min(len(self.value), start + amount)
                return self.value[start:self.offset]

        with patch.object(
            m.Path, "open", return_value=Reader(payload)
        ):
            self.assertTrue(
                m._compare_file_bytes_strict(path, payload)
            )
        self.assertTrue(requests)
        self.assertLessEqual(max(requests), chunk_size)

        class ErrorReader:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def read(self, amount):
                raise OSError("strict-read-failure")

        with patch.object(m.Path, "open", return_value=ErrorReader()):
            with self.assertRaisesRegex(OSError, "strict-read-failure"):
                m._compare_file_bytes_strict(path, b"payload")

        with patch.object(
            m, "_compare_file_bytes_strict", side_effect=OSError("best effort")
        ):
            self.assertFalse(m._file_bytes_equal(path, b"payload"))
        with patch.object(
            m, "_compare_file_bytes_strict", side_effect=ValueError("strict")
        ):
            with self.assertRaisesRegex(ValueError, "strict"):
                m._file_bytes_equal(path, b"payload")

    def test_existing_regular_file_sha256_streams_and_checks_bounds(self):
        m = self._import_safe_edit()
        path = self.tmpdir / "existing-hash.bin"
        chunk_size = m._EXISTING_FILE_HASH_CHUNK_BYTES
        payload = (b"sha-stream-" * ((chunk_size + 17) // 11))[: chunk_size + 17]
        path.write_bytes(payload)
        real_read = m.os.read
        requests = []

        def checked_read(fd, amount):
            requests.append(amount)
            self.assertLessEqual(amount, chunk_size)
            return real_read(fd, amount)

        with patch.object(
            m.Path,
            "read_bytes",
            side_effect=AssertionError("read_bytes must not be used"),
        ):
            with patch.object(m.os, "read", side_effect=checked_read):
                digest = m._existing_regular_file_sha256(path)
        self.assertEqual(digest, hashlib.sha256(payload).hexdigest())
        self.assertTrue(requests)
        self.assertLessEqual(max(requests), chunk_size)

        path.write_bytes(b"")
        self.assertEqual(
            m._existing_regular_file_sha256(path),
            hashlib.sha256(b"").hexdigest(),
        )

        original_cap = m._EXISTING_FILE_HASH_MAX_BYTES
        with patch.object(m, "_EXISTING_FILE_HASH_MAX_BYTES", 9):
            path.write_bytes(b"123456789")
            self.assertEqual(
                m._existing_regular_file_sha256(path),
                hashlib.sha256(b"123456789").hexdigest(),
            )
            path.write_bytes(b"0123456789")
            with patch.object(
                m.os, "read", side_effect=AssertionError("over-cap read")
            ):
                self.assertIsNone(m._existing_regular_file_sha256(path))

        path.write_bytes(b"stable")
        real_fstat = m.os.fstat
        fstat_calls = [0]

        def changed_fstat(fd):
            info = real_fstat(fd)
            fstat_calls[0] += 1
            if fstat_calls[0] == 2:
                values = list(info)
                values[6] += 1
                return os.stat_result(values)
            return info

        with patch.object(m.os, "fstat", side_effect=changed_fstat):
            self.assertIsNone(m._existing_regular_file_sha256(path))

        real_stat = m.os.stat

        def changed_stat(path_value, *args, **kwargs):
            info = real_stat(path_value, *args, **kwargs)
            values = list(info)
            values[1] += 1
            return os.stat_result(values)

        with patch.object(m.os, "stat", side_effect=changed_stat):
            self.assertIsNone(m._existing_regular_file_sha256(path))

        with patch.object(m.os, "read", side_effect=OSError("hash-read")):
            self.assertIsNone(m._existing_regular_file_sha256(path))
        with patch.object(m.os, "fstat", side_effect=OSError("hash-fstat")):
            self.assertIsNone(m._existing_regular_file_sha256(path))
        with patch.object(m.os, "stat", side_effect=OSError("hash-stat")):
            self.assertIsNone(m._existing_regular_file_sha256(path))
        with patch.object(m.os, "open", side_effect=MemoryError("control")):
            with self.assertRaisesRegex(MemoryError, "control"):
                m._existing_regular_file_sha256(path)

        self.assertIsNone(
            m._existing_regular_file_sha256(self.tmpdir)
        )
        link = self.tmpdir / "existing-hash-link.bin"
        try:
            link.symlink_to(path)
        except OSError:
            pass
        else:
            self.assertIsNone(m._existing_regular_file_sha256(link))

        # A sparse file exercises the real 50 MiB boundary without a large fixture.
        with path.open("wb") as handle:
            handle.seek(original_cap - 1)
            handle.write(b"Z")
        self.assertIsNotNone(m._existing_regular_file_sha256(path))

    def test_post_write_verification_uses_strict_stream(self):
        m = self._import_safe_edit()
        create_path = self.tmpdir / "strict-create.txt"
        create_args = m.build_parser().parse_args(
            [
                "create",
                "--file",
                str(create_path),
                "--text",
                "created\n",
                "--to-encoding",
                "utf-8",
                "--to-line-ending",
                "lf",
                "--no-lock",
            ]
        )
        with patch.object(
            m.Path,
            "read_bytes",
            side_effect=AssertionError("post-write read_bytes must not be used"),
        ):
            created = m.run(create_args)
        with create_path.open("rb") as handle:
            self.assertEqual(handle.read(), b"created\n")
        self.assertTrue(created["written"])

        edit_path = self.tmpdir / "strict-edit.txt"
        edit_path.write_bytes(b"alpha\n")
        edit_args = m.build_parser().parse_args(
            [
                "edit",
                "--file",
                str(edit_path),
                "--old",
                "alpha",
                "--new",
                "beta",
                "--expected-count",
                "1",
                "--no-lock",
            ]
        )
        with patch.object(
            m.Path,
            "read_bytes",
            side_effect=AssertionError("post-write read_bytes must not be used"),
        ):
            edited = m.run(edit_args)
        with edit_path.open("rb") as handle:
            self.assertEqual(handle.read(), b"beta\n")
        self.assertTrue(edited["written"])

        failed_create = self.tmpdir / "strict-create-false.txt"
        failed_create_args = m.build_parser().parse_args(
            [
                "create",
                "--file",
                str(failed_create),
                "--text",
                "created",
                "--to-encoding",
                "utf-8",
                "--to-line-ending",
                "lf",
                "--no-lock",
            ]
        )
        with patch.object(m, "_compare_file_bytes_strict", return_value=False):
            with self.assertRaises(m.SafeEditError) as context:
                m.run(failed_create_args)
        self.assertIn(
            "post-write verification failed: bytes on disk do not match intended output",
            str(context.exception),
        )

        error_path = self.tmpdir / "strict-edit-error.txt"
        error_path.write_bytes(b"alpha\n")
        error_args = m.build_parser().parse_args(
            [
                "edit",
                "--file",
                str(error_path),
                "--old",
                "alpha",
                "--new",
                "beta",
                "--expected-count",
                "1",
                "--no-lock",
            ]
        )
        with patch.object(
            m, "_compare_file_bytes_strict", side_effect=OSError("verify-io")
        ):
            with self.assertRaisesRegex(OSError, "verify-io"):
                m.run(error_args)

    def test_exact_literal_batch_randomized_differential(self):
        m = self._import_safe_edit()
        rng = __import__("random").Random(0x5AFE)
        fast_path_hits = 0

        def outcome(call):
            try:
                value = call()
            except Exception as exc:
                return (
                    "error",
                    type(exc),
                    str(exc),
                    getattr(exc, "_diagnostic_operation_index", None),
                    getattr(exc, "_completed_operations", None),
                )
            return ("ok", value)

        real_fast_path = m._try_apply_exact_literal_batch

        def counted_fast_path(*args, **kwargs):
            nonlocal fast_path_hits
            value = real_fast_path(*args, **kwargs)
            if value is not None:
                fast_path_hits += 1
            return value

        with patch.object(
            m, "_EXACT_LITERAL_BATCH_MIN_SAVED_SCAN_CHARS", 0
        ):
            for case in range(5000):
                operation_count = 5 if case % 3 == 0 else 4
                olds = []
                for index in range(operation_count):
                    suffix = "".join(
                        rng.choice("abcdefghijklmno0123456789")
                        for _ in range(8)
                    )
                    olds.append(f"batch-old-{case:04d}-{index}-{suffix}Z")

                chunks = []
                for old in olds:
                    chunks.extend(("x" * 128, old, "y"))
                text = "".join(chunks)
                newline = "\r\n" if case & 1 else "\n"
                operations = []
                for index, old in enumerate(olds):
                    if case % 11 == 0 and index + 1 < operation_count:
                        new = olds[index + 1]
                    elif case % 13 == 0 and index + 1 < operation_count:
                        new = "prefix-" + olds[index + 1] + "-suffix"
                    elif case % 7 == 0:
                        new = f"replacement-{case}-{index}\r\nnext"
                    else:
                        new = f"replacement-{case}-{index}-{rng.randrange(1000000)}"
                    operation = {
                        "op": "edit",
                        "old": old,
                        "new": new,
                        "expected_count": 1,
                    }
                    if case % 5 == 0:
                        operation["first"] = bool(index & 1)
                    operations.append(operation)

                with patch.object(
                    m,
                    "_try_apply_exact_literal_batch",
                    side_effect=counted_fast_path,
                ):
                    fast = outcome(
                        lambda: m.apply_operations(text, operations, newline)
                    )
                with patch.object(
                    m, "_try_apply_exact_literal_batch", return_value=None
                ):
                    reference = outcome(
                        lambda: m.apply_operations(text, operations, newline)
                    )
                self.assertEqual(fast, reference, f"random case {case}")

        self.assertGreater(fast_path_hits, 3000)
    def test_exact_literal_batch_overlap_budget_falls_back(self):
        m = self._import_safe_edit()
        shared_prefix = "P" * 4090
        olds = [shared_prefix + f"{index:06d}" for index in range(16)]
        text = "\n".join(olds)
        operations = [
            {"op": "edit", "old": old, "new": "", "expected_count": 1}
            for old in olds
        ]

        started = time.perf_counter()
        self.assertIsNone(
            m._try_apply_exact_literal_batch(text, operations, "\n")
        )
        self.assertLess(time.perf_counter() - started, 2.0)

        fast = m.apply_operations(text, operations, "\n")
        with patch.object(
            m, "_try_apply_exact_literal_batch", return_value=None
        ):
            fallback = m.apply_operations(text, operations, "\n")
        self.assertEqual(fast, fallback)

    def test_exact_literal_batch_probe_passes_just_over_scan_threshold(self):
        m = self._import_safe_edit()
        operation_count = 16
        chunk = max(
            64,
            m._EXACT_LITERAL_BATCH_MIN_SAVED_SCAN_CHARS
            // (operation_count * (operation_count - 1))
            + 32,
        )
        olds = [f"threshold-marker-{index:02d}" for index in range(operation_count)]
        text = "".join("x" * chunk + old + "\n" for old in olds)
        operations = [
            {
                "op": "edit",
                "old": old,
                "new": f"replacement-{index}",
                "expected_count": 1,
            }
            for index, old in enumerate(olds)
        ]
        self.assertGreaterEqual(
            len(text) * (operation_count - 1),
            m._EXACT_LITERAL_BATCH_MIN_SAVED_SCAN_CHARS,
        )
        self.assertIsNotNone(
            m._try_apply_exact_literal_batch(text, operations, "\n")
        )

    def test_exact_literal_batch_eligibility_and_fallback_boundaries(self):
        m = self._import_safe_edit()

        def outcome(call):
            try:
                value = call()
            except Exception as exc:
                return (
                    "error",
                    type(exc),
                    str(exc),
                    getattr(exc, "_diagnostic_operation_index", None),
                    getattr(exc, "_completed_operations", None),
                )
            return ("ok", value)

        def compare_with_reference(text, operations, newline="\n"):
            fast = outcome(
                lambda: m.apply_operations(text, operations, newline)
            )
            with patch.object(
                m, "_try_apply_exact_literal_batch", return_value=None
            ):
                reference = outcome(
                    lambda: m.apply_operations(text, operations, newline)
                )
            self.assertEqual(fast, reference)

        valid_text = "".join(
            ("x" * 30000) + marker + "y"
            for marker in ("BATCH-0", "BATCH-1", "BATCH-2", "BATCH-3")
        )
        valid_operations = [
            {
                "op": "edit",
                "old": marker,
                "new": "line-1\r\nline-2",
                "expected_count": 1,
            }
            for marker in ("BATCH-0", "BATCH-1", "BATCH-2", "BATCH-3")
        ]
        fast_value = m._try_apply_exact_literal_batch(
            valid_text, valid_operations, "\r\n"
        )
        self.assertIsNotNone(fast_value)
        self.assertEqual(
            m.apply_operations(valid_text, valid_operations, "\r\n"),
            fast_value,
        )
        self.assertEqual(fast_value[1][0]["index"], 1)
        self.assertEqual(fast_value[1][0]["matchStrategy"], "exact")

        duplicate = [
            {
                "op": "edit",
                "old": "DUPLICATE",
                "new": "first",
                "expected_count": 1,
            },
            {
                "op": "edit",
                "old": "DUPLICATE",
                "new": "second",
                "expected_count": 1,
            },
            {
                "op": "edit",
                "old": "TAIL-C",
                "new": "tail-c",
                "expected_count": 1,
            },
            {
                "op": "edit",
                "old": "TAIL-D",
                "new": "tail-d",
                "expected_count": 1,
            },
        ]
        duplicate_text = "x" * 90000 + "DUPLICATE" + "TAIL-C" + "TAIL-D"
        self.assertIsNone(
            m._try_apply_exact_literal_batch(duplicate_text, duplicate, "\n")
        )
        compare_with_reference(duplicate_text, duplicate)

        containment = [
            {"op": "edit", "old": "ABC", "new": "abc", "expected_count": 1},
            {"op": "edit", "old": "BC", "new": "bc", "expected_count": 1},
            {"op": "edit", "old": "TAIL-C", "new": "tail-c", "expected_count": 1},
            {"op": "edit", "old": "TAIL-D", "new": "tail-d", "expected_count": 1},
        ]
        containment_text = "x" * 90000 + "ABC" + "TAIL-C" + "TAIL-D"
        self.assertIsNone(
            m._try_apply_exact_literal_batch(containment_text, containment, "\n")
        )
        compare_with_reference(containment_text, containment)

        partial_overlap = [
            {"op": "edit", "old": "ABC", "new": "abc", "expected_count": 1},
            {"op": "edit", "old": "CDE", "new": "cde", "expected_count": 1},
            {"op": "edit", "old": "TAIL-C", "new": "tail-c", "expected_count": 1},
            {"op": "edit", "old": "TAIL-D", "new": "tail-d", "expected_count": 1},
        ]
        partial_text = "x" * 90000 + "ABCDE" + "TAIL-C" + "TAIL-D"
        self.assertIsNone(
            m._try_apply_exact_literal_batch(partial_text, partial_overlap, "\n")
        )
        compare_with_reference(partial_text, partial_overlap)

        adjacent = [
            {"op": "edit", "old": "AAA", "new": "111", "expected_count": 1},
            {"op": "edit", "old": "BBB", "new": "222", "expected_count": 1},
            {"op": "edit", "old": "TAIL-C", "new": "tail-c", "expected_count": 1},
            {"op": "edit", "old": "TAIL-D", "new": "tail-d", "expected_count": 1},
        ]
        adjacent_text = "x" * 90000 + "AAABBBTAIL-CTAIL-D"
        self.assertIsNone(
            m._try_apply_exact_literal_batch(adjacent_text, adjacent, "\n")
        )
        compare_with_reference(adjacent_text, adjacent)

        creates_later_target = [
            {"op": "edit", "old": "ONE", "new": "TWO", "expected_count": 1},
            {"op": "edit", "old": "TWO", "new": "done", "expected_count": 1},
            {"op": "edit", "old": "TAIL-C", "new": "tail-c", "expected_count": 1},
            {"op": "edit", "old": "TAIL-D", "new": "tail-d", "expected_count": 1},
        ]
        creates_text = "x" * 90000 + "ONE" + ("y" * 100) + "TWO" + "TAIL-C" + "TAIL-D"
        self.assertIsNone(
            m._try_apply_exact_literal_batch(
                creates_text, creates_later_target, "\n"
            )
        )
        compare_with_reference(creates_text, creates_later_target)

        valid_copy = [dict(item) for item in valid_operations]
        for kwargs in (
            {"ignore_indent": True},
            {"ignore_eol": True},
            {"normalize_whitespace": True},
            {"auto_match": True},
            {"fuzzy": True},
            {"auto_eol_match": True},
            {"context_before": "scope"},
            {"context_after": "scope"},
        ):
            self.assertIsNone(
                m._try_apply_exact_literal_batch(
                    valid_text, valid_copy, "\n", **kwargs
                )
            )

        for invalid in (
            {**valid_copy[0], "unknown": True},
            {**valid_copy[0], "expected_count": True},
            {**valid_copy[0], "expected_count": "1"},
            {**valid_copy[0], "no_op_ok": True},
            {**valid_copy[0], "context_before": "scope"},
            {**valid_copy[0], "old": 1},
            {**valid_copy[0], "new": 1},
        ):
            invalid_operations = [dict(item) for item in valid_copy]
            invalid_operations[0] = invalid
            self.assertIsNone(
                m._try_apply_exact_literal_batch(
                    valid_text, invalid_operations, "\n"
                )
            )

    def test_exact_literal_batch_dependency_order_and_diagnostics(self):
        m = self._import_safe_edit()

        def outcome(call):
            try:
                value = call()
            except Exception as exc:
                return (
                    "error",
                    type(exc),
                    str(exc),
                    getattr(exc, "_diagnostic_operation_index", None),
                    getattr(exc, "_completed_operations", None),
                )
            return ("ok", value)

        def compare(text, operations, newline="\n"):
            fast = outcome(
                lambda: m.apply_operations(text, operations, newline)
            )
            with patch.object(
                m, "_try_apply_exact_literal_batch", return_value=None
            ):
                reference = outcome(
                    lambda: m.apply_operations(text, operations, newline)
                )
            self.assertEqual(fast, reference)
            return fast

        # A replacement can delete a later target that contains the old text.
        delete_later = [
            {"op": "edit", "old": "PREFIX", "new": "", "expected_count": 1},
            {"op": "edit", "old": "PREFIX-TARGET", "new": "ok", "expected_count": 1},
            {"op": "edit", "old": "TAIL-C", "new": "tail-c", "expected_count": 1},
            {"op": "edit", "old": "TAIL-D", "new": "tail-d", "expected_count": 1},
        ]
        delete_text = "x" * 90000 + "PREFIX-TARGETTAIL-CTAIL-D"
        self.assertIsNone(
            m._try_apply_exact_literal_batch(delete_text, delete_later, "\n")
        )
        deleted = compare(delete_text, delete_later)
        self.assertEqual(deleted[3], 2)
        self.assertEqual(deleted[4][0]["index"], 1)

        # Newline normalization must participate in dependency detection.
        normalized_dependency = [
            {"op": "edit", "old": "ONE", "new": "T\r\nWO", "expected_count": 1},
            {"op": "edit", "old": "T\nWO", "new": "done", "expected_count": 1},
            {"op": "edit", "old": "TAIL-C", "new": "tail-c", "expected_count": 1},
            {"op": "edit", "old": "TAIL-D", "new": "tail-d", "expected_count": 1},
        ]
        normalized_text = "x" * 90000 + "ONE" + ("y" * 100) + "T\nWO" + "TAIL-C" + "TAIL-D"
        self.assertIsNone(
            m._try_apply_exact_literal_batch(
                normalized_text, normalized_dependency, "\n"
            )
        )
        normalized_error = compare(normalized_text, normalized_dependency, "\n")
        self.assertEqual(normalized_error[3], 2)

        # A target created across the replacement boundary is also unsafe.
        cross_boundary = [
            {"op": "edit", "old": "LEFT", "new": "Y", "expected_count": 1},
            {"op": "edit", "old": "YZ", "new": "done", "expected_count": 1},
            {"op": "edit", "old": "TAIL-C", "new": "tail-c", "expected_count": 1},
            {"op": "edit", "old": "TAIL-D", "new": "tail-d", "expected_count": 1},
        ]
        cross_text = "x" * 90000 + "LEFTZ" + ("y" * 100) + "YZ" + "TAIL-C" + "TAIL-D"
        self.assertIsNone(
            m._try_apply_exact_literal_batch(cross_text, cross_boundary, "\n")
        )
        cross_error = compare(cross_text, cross_boundary)
        self.assertEqual(cross_error[3], 2)

        # Input operation order may differ from spatial order without changing semantics.
        spatial_text = "".join(
            ("x" * 30000) + marker + "y"
            for marker in ("B", "A", "C", "D")
        )
        spatial_operations = [
            {"op": "edit", "old": "A", "new": "a", "expected_count": 1},
            {"op": "edit", "old": "B", "new": "b", "expected_count": 1},
            {"op": "edit", "old": "C", "new": "c", "expected_count": 1},
            {"op": "edit", "old": "D", "new": "d", "expected_count": 1},
        ]
        spatial_fast = m._try_apply_exact_literal_batch(
            spatial_text, spatial_operations, "\n"
        )
        self.assertIsNotNone(spatial_fast)
        self.assertEqual(
            m.apply_operations(spatial_text, spatial_operations, "\n"),
            spatial_fast,
        )

        # Missing, ambiguous, no-op, and invalid expected-count paths retain diagnostics.
        missing = [
            {"op": "edit", "old": "MISSING", "new": "x", "expected_count": 1},
            {"op": "edit", "old": "TAIL-B", "new": "b", "expected_count": 1},
            {"op": "edit", "old": "TAIL-C", "new": "c", "expected_count": 1},
            {"op": "edit", "old": "TAIL-D", "new": "d", "expected_count": 1},
        ]
        missing_text = "x" * 90000 + "TAIL-BTAIL-CTAIL-D"
        self.assertIsNone(
            m._try_apply_exact_literal_batch(missing_text, missing, "\n")
        )
        missing_error = compare(missing_text, missing)
        self.assertEqual(missing_error[3], 1)
        self.assertEqual(missing_error[4], [])

        ambiguous = [
            {"op": "edit", "old": "DUP", "new": "x", "expected_count": 1},
            {"op": "edit", "old": "TAIL-B", "new": "b", "expected_count": 1},
            {"op": "edit", "old": "TAIL-C", "new": "c", "expected_count": 1},
            {"op": "edit", "old": "TAIL-D", "new": "d", "expected_count": 1},
        ]
        ambiguous_text = "x" * 90000 + "DUPDUPTAIL-BTAIL-CTAIL-D"
        self.assertIsNone(
            m._try_apply_exact_literal_batch(ambiguous_text, ambiguous, "\n")
        )
        ambiguous_error = compare(ambiguous_text, ambiguous)
        self.assertEqual(ambiguous_error[3], 1)
        self.assertIn("expected 1", ambiguous_error[2])

        no_op = [
            {"op": "edit", "old": "MISSING", "new": "x", "expected_count": 1, "no_op_ok": True},
            {"op": "edit", "old": "TAIL-B", "new": "b", "expected_count": 1},
            {"op": "edit", "old": "TAIL-C", "new": "c", "expected_count": 1},
            {"op": "edit", "old": "TAIL-D", "new": "d", "expected_count": 1},
        ]
        self.assertIsNone(
            m._try_apply_exact_literal_batch(missing_text, no_op, "\n")
        )
        self.assertEqual(compare(missing_text, no_op)[0], "ok")

        for expected in (True, "1", 2):
            invalid_expected = [dict(item) for item in missing]
            invalid_expected[0]["expected_count"] = expected
            self.assertIsNone(
                m._try_apply_exact_literal_batch(
                    missing_text, invalid_expected, "\n"
                )
            )

    # =========================================================================
    # Safety regressions for shared locks, atomic replacement, and JSON errors
    # =========================================================================

    def test_setup_preserves_unrelated_shared_lock_markers(self):
        sentinel = _get_lock_dir() / (
            f"shared-lock-sentinel-{os.getpid()}-{self.tmpdir.name}.lock"
        )
        sentinel.write_text("sentinel", encoding="utf-8")
        self.addCleanup(lambda: sentinel.unlink(missing_ok=True))
        case = SafeEditTests(
            "test_setup_preserves_unrelated_shared_lock_markers"
        )
        case.setUp()
        self.addCleanup(case.tearDown)
        self.assertTrue(
            sentinel.exists(),
            "SafeEditTests.setUp must not delete unrelated shared locks",
        )

    def test_atomic_replace_cleanup_failure_does_not_mask_primary_error(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "atomic-cleanup-primary.txt"
        target.write_bytes(b"old\n")

        def fail_chmod(path, mode):
            raise OSError(errno.EACCES, "injected chmod failure")

        real_unlink = os.unlink

        def fail_unlink(path, *args, **kwargs):
            if str(path).endswith(".tmp"):
                raise PermissionError(
                    errno.EACCES,
                    "injected unlink failure",
                    str(path),
                )
            return real_unlink(path, *args, **kwargs)

        with patch.object(m.os, "chmod", side_effect=fail_chmod), \
                patch.object(m.os, "unlink", side_effect=fail_unlink):
            with self.assertRaises(OSError) as ctx:
                m.atomic_replace(target, b"new\n", False, None, ".bak")

        self.assertEqual(ctx.exception.errno, errno.EACCES)
        self.assertIn("injected chmod failure", str(ctx.exception))
        self.assertEqual(target.read_bytes(), b"old\n")

    def test_atomic_replace_close_failure_does_not_mask_primary_error(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "atomic-cleanup-close.txt"
        target.write_bytes(b"old\n")
        captured = []
        real_close = os.close

        def fail_fdopen(fd, *args, **kwargs):
            captured.append(fd)
            raise OSError(errno.EIO, "injected fdopen failure")

        def fail_close(fd):
            if captured and fd == captured[0]:
                raise OSError(errno.EBADF, "injected close failure")
            return real_close(fd)

        try:
            with patch.object(m.os, "fdopen", side_effect=fail_fdopen), \
                    patch.object(m.os, "close", side_effect=fail_close):
                with self.assertRaises(OSError) as ctx:
                    m.atomic_replace(target, b"new\n", False, None, ".bak")
        finally:
            if captured:
                try:
                    real_close(captured[0])
                except OSError:
                    pass

        self.assertIn("injected fdopen failure", str(ctx.exception))
        self.assertEqual(target.read_bytes(), b"old\n")

    def test_main_json_reports_unexpected_exception_as_internal_error(self):
        m = self._import_safe_edit()
        stdout = io.StringIO()
        stderr = io.StringIO()
        detail = "boom\n" + ("x" * 2000)
        with patch.object(
            m, "run", side_effect=ValueError(detail)
        ), patch("sys.stdout", stdout), patch("sys.stderr", stderr):
            result = m.main(
                ["stat", "--file", str(self.tmpdir / "missing.txt"), "--json"]
            )

        self.assertEqual(result, 2)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["error"]["type"], "internal_error")
        self.assertIn("ValueError", payload["error"]["message"])
        self.assertIn("boom xxx", payload["error"]["message"])
        self.assertLessEqual(len(payload["error"]["message"]), 600)
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_main_does_not_swallow_control_flow_exceptions(self):
        m = self._import_safe_edit()
        controls = (KeyboardInterrupt(), SystemExit(3))
        for control in controls:
            with self.subTest(control=type(control).__name__):
                with patch.object(m, "run", side_effect=control):
                    with self.assertRaises(type(control)):
                        m.main(
                            [
                                "stat",
                                "--file",
                                str(self.tmpdir / "control.txt"),
                                "--json",
                            ]
                        )

    def test_transaction_invalid_line_ending_reports_validation_error(self):
        target = self.tmpdir / "invalid-line-ending.txt"
        request = self.tmpdir / "invalid-line-ending.json"
        request.write_text(
            json.dumps(
                {
                    "files": [
                        {
                            "file": str(target),
                            "action": "create",
                            "text": "content\n",
                            "encoding": "utf-8",
                            "lineEnding": "bogus",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        result = self.run_tool(
            "transaction", "--request-file", request, "--json", expect=2
        )
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["type"], "validation_error")
        self.assertIn("lineEnding", payload["error"]["message"])
        self.assertFalse(target.exists())

    def test_transaction_non_string_input_encoding_reports_validation_error(self):
        target = self.tmpdir / "input-encoding-type.txt"
        target.write_bytes(b"alpha\n")
        request = self.tmpdir / "input-encoding-type.json"
        request.write_text(
            json.dumps(
                {
                    "files": [
                        {
                            "file": str(target),
                            "action": "edit",
                            "inputEncoding": 7,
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
                }
            ),
            encoding="utf-8",
        )

        result = self.run_tool(
            "transaction", "--request-file", request, "--json", expect=2
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "validation_error")
        self.assertIn("inputEncoding", payload["error"]["message"])
        self.assertEqual(target.read_bytes(), b"alpha\n")

    def test_stat_many_invalid_max_bytes_reports_validation_error(self):
        target = self.tmpdir / "stat-many-max-bytes.txt"
        target.write_bytes(b"alpha\n")
        invalid_values = (
            True,
            1.5,
            "1024",
            0,
            -1,
            128 * 1024 * 1024 + 1,
        )
        for index, value in enumerate(invalid_values):
            with self.subTest(value=value):
                request = self.tmpdir / f"stat-many-max-bytes-{index}.json"
                request.write_text(
                    json.dumps(
                        {
                            "files": [
                                {
                                    "file": str(target),
                                    "maxBytes": value,
                                }
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                result = self.run_tool(
                    "stat-many",
                    "--request-file",
                    request,
                    "--json",
                    expect=2,
                )
                payload = json.loads(result.stdout)
                self.assertEqual(
                    payload["error"]["type"], "validation_error"
                )
                self.assertIn("maxBytes", payload["error"]["message"])
        self.assertEqual(target.read_bytes(), b"alpha\n")

    def test_transaction_rejects_nul_file_path(self):
        request = self.tmpdir / "nul-file-path.json"
        nul_path = str(self.tmpdir / "nul\x00target.txt")
        request.write_text(
            json.dumps(
                {
                    "files": [
                        {
                            "file": nul_path,
                            "action": "create",
                            "text": "content\n",
                            "encoding": "utf-8",
                            "lineEnding": "lf",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        result = self.run_tool(
            "transaction", "--request-file", request, "--json", expect=2
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "validation_error")
        self.assertIn("NUL", payload["error"]["message"])
        self.assertNotIn("Traceback", result.stderr)

    def test_create_overlong_name_reports_validation_error(self):
        target = self.tmpdir / (("x" * 300) + ".txt")
        result = self.run_tool(
            "create",
            "--file",
            target,
            "--to-encoding",
            "utf-8",
            "--to-line-ending",
            "lf",
            "--text",
            "content\n",
            "--json",
            expect=2,
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "validation_error")
        self.assertIn("file name exceeds", payload["error"]["message"])
        self.assertNotIn(target.name, os.listdir(target.parent))
        self.assertNotIn("Traceback", result.stderr)

    def test_transaction_create_overlong_name_reports_validation_error(self):
        target = self.tmpdir / (("y" * 300) + ".txt")
        request = self.tmpdir / "transaction-overlong-name.json"
        request.write_text(
            json.dumps(
                {
                    "files": [
                        {
                            "file": str(target),
                            "action": "create",
                            "text": "content\n",
                            "encoding": "utf-8",
                            "lineEnding": "lf",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        result = self.run_tool(
            "transaction", "--request-file", request, "--json", expect=2
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["error"]["type"], "validation_error")
        self.assertIn("file name exceeds", payload["error"]["message"])
        self.assertNotIn(target.name, os.listdir(target.parent))
        self.assertNotIn("Traceback", result.stderr)

    def test_remove_file_permission_error_reports_file_error_json(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "remove-permission.txt"
        content = b"keep\n"
        target.write_bytes(content)
        stdout = io.StringIO()
        stderr = io.StringIO()

        def deny_unlink(self, *args, **kwargs):
            raise PermissionError(
                errno.EACCES,
                "injected denial",
                str(self),
            )

        with patch.object(m.Path, "unlink", deny_unlink), \
                patch("sys.stdout", stdout), patch("sys.stderr", stderr):
            result = m.main(
                [
                    "remove-file",
                    "--file",
                    str(target),
                    "--workspace-root",
                    str(self.tmpdir),
                    "--expected-sha256",
                    hashlib.sha256(content).hexdigest(),
                    "--no-lock",
                    "--json",
                ]
            )

        self.assertEqual(result, 2)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["error"]["type"], "file_error")
        self.assertIn("failed to remove file", payload["error"]["message"])
        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), content)

    def _readonly_capability(self):
        return {
            "directoryWritable": False,
            "canWriteTmp": False,
            "canCreateLock": False,
            "executionMode": "readonly-fallback",
            "suggestions": [],
        }

    def _run_readonly(self, m, argv):
        stdout = io.StringIO()
        m.clear_fs_capability_cache()
        with patch.object(
            m, "check_fs_capability", return_value=self._readonly_capability()
        ), patch("sys.stdout", stdout):
            result = m.main(argv)
        return result, stdout.getvalue()

    def test_readonly_fallback_allows_edit_dry_run(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "readonly-edit-dry-run.txt"
        target.write_bytes(b"before\n")

        result, output = self._run_readonly(
            m,
            [
                "edit",
                "--file",
                str(target),
                "--old",
                "before",
                "--new",
                "after",
                "--expected-count",
                "1",
                "--dry-run",
                "--no-lock",
                "--json",
            ],
        )

        self.assertEqual(result, 0)
        payload = json.loads(output)
        self.assertTrue(payload["dryRun"])
        self.assertFalse(payload["written"])
        self.assertEqual(target.read_bytes(), b"before\n")

    def test_readonly_fallback_rejects_edit_write(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "readonly-edit-write.txt"
        target.write_bytes(b"before\n")

        result, output = self._run_readonly(
            m,
            [
                "edit",
                "--file",
                str(target),
                "--old",
                "before",
                "--new",
                "after",
                "--expected-count",
                "1",
                "--no-lock",
                "--json",
            ],
        )

        self.assertEqual(result, 2)
        payload = json.loads(output)
        self.assertFalse(payload["ok"])
        self.assertIn("Sandbox does not allow", payload["error"]["message"])
        self.assertEqual(target.read_bytes(), b"before\n")

    def test_readonly_fallback_allows_create_dry_run(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "readonly-create-dry-run.txt"

        result, output = self._run_readonly(
            m,
            [
                "create",
                "--file",
                str(target),
                "--to-encoding",
                "utf-8",
                "--to-line-ending",
                "lf",
                "--text",
                "content\n",
                "--dry-run",
                "--json",
            ],
        )

        self.assertEqual(result, 0)
        payload = json.loads(output)
        self.assertTrue(payload["dryRun"])
        self.assertFalse(target.exists())

    def test_readonly_fallback_rejects_create_write(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "readonly-create-write.txt"

        result, output = self._run_readonly(
            m,
            [
                "create",
                "--file",
                str(target),
                "--to-encoding",
                "utf-8",
                "--to-line-ending",
                "lf",
                "--text",
                "content\n",
                "--json",
            ],
        )

        self.assertEqual(result, 2)
        payload = json.loads(output)
        self.assertFalse(payload["ok"])
        self.assertIn("not writable", payload["error"]["message"])
        self.assertFalse(target.exists())

    def test_readonly_fallback_allows_remove_dry_run(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "readonly-remove-dry-run.txt"
        content = b"keep\n"
        target.write_bytes(content)

        result, output = self._run_readonly(
            m,
            [
                "remove-file",
                "--file",
                str(target),
                "--workspace-root",
                str(self.tmpdir),
                "--expected-sha256",
                hashlib.sha256(content).hexdigest(),
                "--dry-run",
                "--json",
            ],
        )

        self.assertEqual(result, 0)
        payload = json.loads(output)
        self.assertTrue(payload["wouldRemove"])
        self.assertFalse(payload["removed"])
        self.assertEqual(target.read_bytes(), content)

    def test_readonly_fallback_rejects_remove_write(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "readonly-remove-write.txt"
        content = b"keep\n"
        target.write_bytes(content)

        result, output = self._run_readonly(
            m,
            [
                "remove-file",
                "--file",
                str(target),
                "--workspace-root",
                str(self.tmpdir),
                "--expected-sha256",
                hashlib.sha256(content).hexdigest(),
                "--json",
            ],
        )

        self.assertEqual(result, 2)
        payload = json.loads(output)
        self.assertFalse(payload["ok"])
        self.assertIn("not writable", payload["error"]["message"])
        self.assertEqual(target.read_bytes(), content)

    # =========================================================================
    # Phase 2: structured conflicts, CR/rare separators, and scan budgets
    # =========================================================================

    def test_transaction_publish_conflict_payload_is_locale_independent(self):
        m = self._import_safe_edit()
        for message in ("file already exists", "文件已存在"):
            with self.subTest(message=message):
                exc = m.SafeEditError(message)
                setattr(exc, "_transaction_publish_conflict", True)
                payload = m.build_error_payload(
                    exc, file_path="target.txt", command="transaction"
                )
                self.assertEqual(
                    payload["error"]["type"], "transaction_conflict"
                )
                self.assertTrue(payload["publishConflict"])
                self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
                self.assertEqual(
                    payload["rootCause"], "transaction_publish_conflict"
                )
                self.assertEqual(
                    payload["failureReason"],
                    "transaction_publish_conflict",
                )
                self.assertEqual(
                    payload["error"]["reason"],
                    "transaction_publish_conflict",
                )
                self.assertEqual(
                    payload["recommendedAction"]["type"],
                    "re_stat_and_retry",
                )

    def test_transaction_claim_move_collision_reports_publish_conflict(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "phase2-claim-collision.txt"
        target.write_bytes(b"alpha\n")
        real_move = m._PreparedParentPin.move_entry_noreplace

        def collide(pin, source, destination, *, recovery=False):
            if (
                not recovery
                and source == target.name
                and destination.endswith(".txn")
            ):
                raise FileExistsError("文件已存在")
            return real_move(
                pin, source, destination, recovery=recovery
            )

        with patch.object(
            m._PreparedParentPin, "move_entry_noreplace", new=collide
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        payload = m.build_error_payload(
            ctx.exception, command="transaction"
        )
        self.assertEqual(payload["error"]["type"], "transaction_conflict")
        self.assertTrue(payload["publishConflict"])
        self.assertEqual(payload["failureClass"], "RE_READ_REQUIRED")
        self.assertEqual(target.read_bytes(), b"alpha\n")
        self.assertEqual(
            list(self.tmpdir.glob(".safe-edit-*.txn")), []
        )

    def test_transaction_install_move_collision_reports_publish_conflict(self):
        m = self._import_safe_edit()
        target = self.tmpdir / "phase2-install-collision.txt"
        target.write_bytes(b"alpha\n")
        real_move = m._PreparedParentPin.move_entry_noreplace

        def collide(pin, source, destination, *, recovery=False):
            if (
                not recovery
                and source.endswith(".txn")
                and destination == target.name
            ):
                raise FileExistsError("file already exists")
            return real_move(
                pin, source, destination, recovery=recovery
            )

        with patch.object(
            m._PreparedParentPin, "move_entry_noreplace", new=collide
        ):
            with self.assertRaises(m.SafeEditError) as ctx:
                m.run_transaction_payload(
                    self._transaction_args(m),
                    self._edit_transaction_payload(target),
                )

        payload = m.build_error_payload(
            ctx.exception, command="transaction"
        )
        self.assertEqual(payload["error"]["type"], "transaction_conflict")
        self.assertTrue(payload["publishConflict"])
        self.assertFalse(payload["written"])
        self.assertEqual(target.read_bytes(), b"alpha\n")

    def test_ignore_indent_cr_only_reports_ignore_indent(self):
        m = self._import_safe_edit()
        path = self.tmpdir / "phase2-cr-only.txt"
        path.write_bytes(b"    alpha\r\tbeta\r")

        result = self.run_tool(
            "edit", "--file", path,
            "--old", "alpha\rbeta",
            "--new", "gamma\rdelta",
            "--ignore-indent", "--expected-count", "1", "--json",
        )

        payload = json.loads(result.stdout)
        self.assertEqual(
            payload["operations"][0]["matchStrategy"], "ignore-indent"
        )
        self.assertEqual(path.read_bytes(), b"    gamma\rdelta\r")

        cascade_result, cascade_changed, cascade_strategy = (
            m.apply_literal_edit_cascade(
                "    alpha\r\tbeta\r",
                {
                    "old": "alpha\rbeta",
                    "new": "gamma\rdelta",
                    "expected_count": 1,
                },
                "\r",
            )
        )
        self.assertEqual(cascade_changed, 1)
        self.assertEqual(cascade_strategy, "ignore-indent")
        self.assertEqual(cascade_result, "    gamma\rdelta\r")

    def test_ignore_indent_separator_matrix(self):
        m = self._import_safe_edit()
        separators = (
            "\n", "\r", "\r\n", "\v", "\f", "\x1c",
            "\x1d", "\x1e", "\x85", "\u2028", "\u2029",
        )
        for separator in separators:
            with self.subTest(separator=repr(separator)):
                newline = (
                    separator
                    if separator in ("\n", "\r", "\r\n")
                    else "\n"
                )
                text = f"    alpha{separator}\tbeta{separator}"
                result, changed, strategy = m.apply_literal_edit(
                    text,
                    {
                        "old": f"alpha{separator}beta",
                        "new": f"gamma{separator}delta",
                        "expected_count": 1,
                    },
                    newline,
                    ignore_indent=True,
                )
                self.assertEqual(changed, 1)
                self.assertEqual(strategy, "ignore-indent")
                self.assertEqual(
                    result,
                    f"    gamma{separator}delta{separator}",
                )

    def test_ignore_indent_mixed_separators_preserve_untouched_bytes(self):
        m = self._import_safe_edit()
        text = "prefix\r\n  alpha\v  beta\n"
        result, changed, strategy = m.apply_literal_edit(
            text,
            {
                "old": "alpha\vbeta",
                "new": "gamma\vdelta",
                "expected_count": 1,
            },
            "\n",
            ignore_indent=True,
        )
        self.assertEqual(changed, 1)
        self.assertEqual(strategy, "ignore-indent")
        self.assertEqual(result, "prefix\r\n  gamma\vdelta\n")

    def test_auto_match_no_op_ok_continues_to_ignore_indent(self):
        m = self._import_safe_edit()
        text = "    alpha\n\tbeta\n"
        result, changed, strategy = m.apply_literal_edit_cascade(
            text,
            {
                "old": "alpha\nbeta",
                "new": "gamma\ndelta",
                "expected_count": 1,
                "no_op_ok": True,
            },
            "\n",
        )
        self.assertEqual(changed, 1)
        self.assertEqual(strategy, "ignore-indent")
        self.assertEqual(result, "    gamma\ndelta\n")

    def test_auto_match_no_op_ok_all_strategies_reports_no_match(self):
        m = self._import_safe_edit()
        text = "    alpha\n\tbeta\n"
        result, changed, strategy = m.apply_literal_edit_cascade(
            text,
            {
                "old": "missing",
                "new": "replacement",
                "expected_count": 1,
                "no_op_ok": True,
            },
            "\n",
        )
        self.assertEqual(result, text)
        self.assertEqual(changed, 0)
        self.assertEqual(strategy, "no-match")

    def test_auto_match_expected_count_zero_keeps_exact_noop(self):
        m = self._import_safe_edit()
        text = "    alpha\n\tbeta\n"
        result, changed, strategy = m.apply_literal_edit_cascade(
            text,
            {
                "old": "missing",
                "new": "replacement",
                "expected_count": 0,
                "no_op_ok": True,
            },
            "\n",
        )
        self.assertEqual(result, text)
        self.assertEqual(changed, 0)
        self.assertEqual(strategy, "exact")

    def test_auto_match_no_op_ok_cli_regression(self):
        path = self.tmpdir / "phase2-auto-noop.txt"
        path.write_bytes(b"    alpha\n\tbeta\n")

        result = self.run_tool(
            "edit", "--file", path,
            "--old", "alpha\nbeta",
            "--new", "gamma\ndelta",
            "--auto-match", "--no-op-ok",
            "--expected-count", "1", "--json",
        )

        payload = json.loads(result.stdout)
        self.assertEqual(payload["changed"], 1)
        self.assertEqual(
            payload["operations"][0]["matchStrategy"], "ignore-indent"
        )
        self.assertEqual(path.read_bytes(), b"    gamma\ndelta\n")

        missing = self.tmpdir / "phase2-auto-noop-missing.txt"
        missing.write_bytes(b"    alpha\n")
        result = self.run_tool(
            "edit", "--file", missing,
            "--old", "absent", "--new", "replacement",
            "--auto-match", "--no-op-ok",
            "--expected-count", "1", "--json",
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["changed"], 0)
        self.assertEqual(
            payload["operations"][0]["matchStrategy"], "no-match"
        )
        self.assertEqual(missing.read_bytes(), b"    alpha\n")

    def test_compact_diff_profiles_each_text_once(self):
        m = self._import_safe_edit()
        before = "header\n" + ("row\n" * 500)
        after = before + "tail\n"
        with patch.object(
            m, "_line_break_profile", wraps=m._line_break_profile
        ) as profile_mock:
            diff, _truncated = m.generate_compact_diff(
                Path("profile.txt"), before, after, 3
            )
        self.assertEqual(profile_mock.call_count, 2)
        self.assertIn("tail", diff)

    def test_compact_diff_separator_matrix(self):
        m = self._import_safe_edit()
        separators = (
            "\n", "\r", "\r\n", "\v", "\f", "\x1c",
            "\x1d", "\x1e", "\x85", "\u2028", "\u2029",
        )
        for separator in separators:
            with self.subTest(separator=repr(separator)):
                text = f"a{separator}b{separator}c"
                self.assertEqual(
                    m._count_line_breaks(text, 0, len(text)), 2
                )
                offset = 0
                for line_number, part in enumerate(
                    ("a", "b", "c"), start=1
                ):
                    self.assertEqual(
                        m._line_number_at(text, offset), line_number
                    )
                    self.assertEqual(
                        m._line_start_at(text, offset), offset
                    )
                    end = min(
                        len(text),
                        offset + len(part) + len(separator),
                    )
                    self.assertEqual(
                        m._line_end_at(text, offset), end
                    )
                    offset = end

                before = (
                    f"alpha{separator}beta{separator}gamma{separator}"
                )
                after = before + f"delta{separator}"
                diff, _truncated = m.generate_compact_diff(
                    Path("separator.txt"), before, after, 3
                )
                self.assertIn("delta", diff)

    def test_take_compact_lines_bounds_search_to_window_end(self):
        m = self._import_safe_edit()
        text = "a\nb\n" + ("x" * 1000) + "\n"
        with patch.object(
            m, "_line_end_at", wraps=m._line_end_at
        ) as end_mock:
            lines, truncated = m._take_compact_lines(text, 0, 4, 10)
        self.assertEqual(lines, ["a", "b"])
        self.assertFalse(truncated)
        self.assertTrue(end_mock.call_count)
        for call in end_mock.call_args_list:
            self.assertEqual(call.args[2], 4)

    def test_context_lf_only_skips_cr_scans_first(self):
        m = self._import_safe_edit()
        text = "scope-A\nneedle\n" * 200
        with patch.object(
            m, "_context_break_profile", wraps=m._context_break_profile
        ) as profile_mock, patch.object(
            m, "_rfind_break", wraps=m._rfind_break
        ) as scan_mock:
            result, changed, _strategy = m.apply_literal_edit(
                text,
                {"old": "needle", "new": "changed", "first": True},
                "\n",
                context_before="scope-A",
            )
        self.assertEqual(changed, 1)
        self.assertIn("changed", result)
        self.assertEqual(profile_mock.call_count, 1)
        self.assertTrue(scan_mock.call_count)
        for call in scan_mock.call_args_list:
            character = call.args[1]
            profile = call.args[4]
            if character == "\r":
                self.assertFalse(profile.has_cr)
            else:
                self.assertEqual(character, "\n")
                self.assertTrue(profile.has_lf)

    def test_context_lf_only_skips_cr_scans_expected_count(self):
        m = self._import_safe_edit()
        text = "scope-A\nneedle\n" * 200
        with patch.object(
            m, "_context_break_profile", wraps=m._context_break_profile
        ) as profile_mock, patch.object(
            m, "_rfind_break", wraps=m._rfind_break
        ) as scan_mock:
            result, changed, _strategy = m.apply_literal_edit(
                text,
                {
                    "old": "needle",
                    "new": "changed",
                    "first": True,
                    "expected_count": 200,
                },
                "\n",
                context_before="scope-A",
            )
        self.assertEqual(changed, 1)
        self.assertIn("changed", result)
        self.assertEqual(profile_mock.call_count, 1)
        self.assertTrue(scan_mock.call_count)
        for call in scan_mock.call_args_list:
            character = call.args[1]
            profile = call.args[4]
            if character == "\r":
                self.assertFalse(profile.has_cr)
            else:
                self.assertEqual(character, "\n")
                self.assertTrue(profile.has_lf)

    def test_context_after_lf_only_skips_cr_scans(self):
        m = self._import_safe_edit()
        text = "needle\nscope-B\n" * 200
        with patch.object(
            m, "_context_break_profile", wraps=m._context_break_profile
        ) as profile_mock, patch.object(
            m, "_find_break", wraps=m._find_break
        ) as scan_mock:
            result, changed, _strategy = m.apply_literal_edit(
                text,
                {"old": "needle", "new": "changed", "first": True},
                "\n",
                context_after="scope-B",
            )
        self.assertEqual(changed, 1)
        self.assertIn("changed", result)
        self.assertEqual(profile_mock.call_count, 1)
        self.assertTrue(scan_mock.call_count)
        for call in scan_mock.call_args_list:
            character = call.args[1]
            profile = call.args[3]
            if character == "\r":
                self.assertFalse(profile.has_cr)
            else:
                self.assertEqual(character, "\n")
                self.assertTrue(profile.has_lf)


class StdioEncodingTests(unittest.TestCase):
    """CLI stdio must stay UTF-8 even when the host codepage differs."""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="safe-edit-test-"))

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    @staticmethod
    def _b64(text):
        return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")

    def _run_raw(self, args, env=None, input_bytes=None):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *map(str, args)],
            input=input_bytes,
            capture_output=True,
            env=env,
        )

    def test_diff_output_is_utf8_under_legacy_stdio_encoding(self):
        target = self.tmpdir / "utf8.txt"
        target.write_bytes(("alpha" + chr(10)).encode("ascii"))
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "gbk"
        result = self._run_raw(
            [
                "edit", "--file", target,
                "--old-base64", self._b64("alpha"),
                "--new-base64", self._b64("中文内容"),
                "--dry-run", "--diff",
            ],
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout.decode("utf-8")
        self.assertIn("中文内容", out)

    def test_json_error_echo_is_utf8_under_legacy_stdio_encoding(self):
        target = self.tmpdir / "utf8.txt"
        target.write_bytes(("alpha" + chr(10)).encode("ascii"))
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "gbk"
        result = self._run_raw(
            [
                "edit", "--file", target,
                "--old-base64", self._b64("中文旧文本"),
                "--new-base64", self._b64("x"),
                "--expected-count", "1", "--json",
            ],
            env=env,
        )
        self.assertEqual(result.returncode, 2, result.stdout)
        payload = json.loads(result.stdout.decode("utf-8"))
        self.assertEqual(payload["failureReason"], "content_not_found")
        self.assertIn("中文旧文本", json.dumps(payload, ensure_ascii=False))

    def test_stdin_json_is_utf8_under_legacy_stdio_encoding(self):
        target = self.tmpdir / "utf8.txt"
        target.write_bytes(("alpha" + chr(10)).encode("ascii"))
        ops = json.dumps(
            [{"op": "edit", "old": "alpha", "new": "中文内容", "expected_count": 1}],
            ensure_ascii=False,
        ).encode("utf-8")
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "gbk"
        result = self._run_raw(
            ["batch", "--file", target, "--ops-stdin", "--json"],
            env=env,
            input_bytes=ops,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.read_bytes(), ("中文内容" + chr(10)).encode("utf-8"))

    def test_write_json_line_falls_back_to_ascii_escapes(self):
        sys.path.insert(0, str(REPO_ROOT / "skills" / "safe-edit"))
        try:
            import safe_edit
        finally:
            sys.path.pop(0)

        safe_edit._configure_stdio_for_json_transport()

        buffer = io.BytesIO()
        stream = io.TextIOWrapper(buffer, encoding="utf-8")
        safe_edit._write_json_line(stream, {"text": "中文"})
        stream.flush()
        expected = ("{" + chr(34) + "text" + chr(34) + ": " + chr(34) + "中文" + chr(34) + "}" + chr(10)).encode("utf-8")
        self.assertEqual(buffer.getvalue(), expected)

        payload = {"text": "A" + chr(0xD800) + "B"}
        ascii_buffer = io.BytesIO()
        ascii_stream = io.TextIOWrapper(ascii_buffer, encoding="ascii")
        safe_edit._write_json_line(ascii_stream, payload)
        ascii_stream.flush()
        line = ascii_buffer.getvalue()
        self.assertLessEqual(max(line), 0x7F)
        self.assertEqual(json.loads(line.decode("ascii"))["text"], payload["text"])

class StatReadBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "safe_edit_core_stat_read_tests", SCRIPT
        )
        cls.core = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.core
        spec.loader.exec_module(cls.core)

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="safe-edit-read-test-"))

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write(self, name, data):
        path = self.tmpdir / name
        if isinstance(data, str):
            data = data.encode("utf-8")
        path.write_bytes(data)
        return path

    def _stat_read(self, items, **options):
        parser = self.core.build_parser()
        args = parser.parse_args(["stat-many", "--json"])
        payload = {"files": items, **options}
        return self.core.run_stat_many_payload(args, payload)["files"]

    def test_line_regex_matches_line_count_convention(self):
        cases = ["", "a\n", "a\n\n", "\n", "\r\n", "abc", "\r\r\n", "a\rb\nc\r\nd"]
        for text in cases:
            _, counts, _ = self.core.detect_line_ending(text)
            expected = sum(counts.values()) + (
                1 if text and not text.endswith(("\n", "\r")) else 0
            )
            lines = self.core._STAT_READ_LINE_RE.findall(text)
            self.assertEqual(len(lines), expected, repr(text))

    def test_full_read_same_snapshot_and_default_smoke(self):
        text = "alpha\nbeta\ngamma\n"
        path = self._write("smoke.txt", text.encode("utf-8"))
        items = self._stat_read([{"file": str(path), "read": True}])
        self.assertEqual(items[0]["content"], text)
        self.assertEqual(
            items[0]["sha256"], hashlib.sha256(text.encode("utf-8")).hexdigest()
        )
        window = items[0]["readWindow"]
        self.assertEqual(window["startLine"], 1)
        self.assertEqual(window["endLine"], 3)
        self.assertEqual(window["requestedEndLine"], 3)
        self.assertEqual(window["totalLines"], 3)
        self.assertFalse(window["hasTruncatedLines"])
        self.assertNotIn("contentOmittedByBudget", items[0])
        self.assertNotIn("_readDraft", items[0])

        plain = self._stat_read([str(path)])[0]
        self.assertNotIn("content", plain)
        self.assertNotIn("readWindow", plain)

    def test_crlf_line_truncation_boundaries(self):
        for body_len, expected_trunc in ((1999, False), (2000, False), (2001, True)):
            path = self._write(
                f"b{body_len}.txt", ("x" * body_len + "\r\n").encode("utf-8")
            )
            item = self._stat_read([{"file": str(path), "read": True}])[0]
            content = item["content"]
            self.assertTrue(content.endswith("\r\n"))
            self.assertNotIn("\r", content[:-2])
            self.assertEqual(len(content[:-2]), min(body_len, 2000))
            self.assertEqual(item["readWindow"]["hasTruncatedLines"], expected_trunc)

        combined = self._write(
            "crlf3.txt",
            ("x" * 1999 + "\r\n" + "y" * 2000 + "\r\n" + "z" * 2001 + "\r\n").encode("utf-8"),
        )
        item = self._stat_read([{"file": str(combined), "read": True}])[0]
        self.assertEqual(len(item["content"].split("\r\n")) - 1, 3)
        self.assertNotIn("\r", item["content"].replace("\r\n", ""))

    def test_range_and_around_pattern_windows(self):
        path = self._write(
            "range.txt",
            "".join(f"line{i}\n" for i in range(10)),
        )
        item = self._stat_read(
            [{"file": str(path), "read": True, "startLine": 3, "endLine": 5}]
        )[0]
        self.assertEqual(item["content"], "line2\nline3\nline4\n")
        self.assertEqual(item["readWindow"]["endLine"], 5)
        self.assertNotIn("nextStartLine", item["readWindow"])

        partial = self._stat_read(
            [{"file": str(path), "read": True, "startLine": 2, "endLine": 50}]
        )[0]
        self.assertEqual(partial["readWindow"]["startLine"], 2)
        self.assertEqual(partial["readWindow"]["requestedEndLine"], 10)
        self.assertEqual(partial["readWindow"]["endLine"], 10)
        self.assertEqual(partial["content"].count("\n"), 9)

        literal_path = self._write(
            "lit.txt", "axb(\nkeep1\nkeep2\na.b( target\nafter1\n"
        )
        lit = self._stat_read(
            [
                {
                    "file": str(literal_path),
                    "read": True,
                    "aroundPattern": "a.b(",
                    "contextLines": 1,
                }
            ]
        )[0]
        self.assertEqual(lit["readWindow"]["matchLine"], 4)
        self.assertEqual(lit["readWindow"]["matchCount"], 1)
        self.assertEqual(lit["readWindow"]["startLine"], 3)
        self.assertEqual(lit["readWindow"]["endLine"], 5)
        self.assertIn("a.b( target", lit["content"])

        miss = self._stat_read(
            [
                {
                    "file": str(literal_path),
                    "read": True,
                    "aroundPattern": "no-such-substring",
                }
            ]
        )[0]
        self.assertEqual(miss["content"], "")
        self.assertTrue(miss["readWindow"]["patternNotFound"])
        self.assertEqual(miss["readWindow"]["matchCount"], 0)
        self.assertNotIn("matchLine", miss["readWindow"])
        self.assertEqual(miss["readWindow"]["startLine"], 1)
        self.assertEqual(miss["readWindow"]["requestedEndLine"], 0)

    def test_empty_and_nul_window_semantics(self):
        empty = self._write("empty.txt", b"")
        item = self._stat_read([{"file": str(empty), "read": True}])[0]
        self.assertEqual(item["content"], "")
        self.assertEqual(item["readWindow"]["startLine"], 1)
        self.assertEqual(item["readWindow"]["requestedEndLine"], 0)
        self.assertNotIn("endLine", item["readWindow"])
        self.assertNotIn("contentOmittedByBudget", item)

        three = self._write("three.txt", "a\nb\nc\n")
        beyond = self._stat_read(
            [{"file": str(three), "read": True, "startLine": 10, "endLine": 20}]
        )[0]
        self.assertEqual(beyond["content"], "")
        self.assertEqual(beyond["readWindow"]["startLine"], 10)
        self.assertEqual(beyond["readWindow"]["requestedEndLine"], 9)

        nul_file = self._write("has-nul-byte.txt", b"ok line\nbad\x00line\nlast\n")
        nul_raw = nul_file.read_bytes()
        nul_c2 = self._stat_read(
            [{"file": str(nul_file), "read": True, "startLine": 2, "endLine": 2}]
        )[0]
        self.assertNotIn("content", nul_c2)
        self.assertEqual(nul_c2["readWindow"]["omittedReason"], "nul-bytes")
        self.assertEqual(nul_c2["readWindow"]["requestedEndLine"], 2)
        self.assertNotIn("contentOmittedByBudget", nul_c2)
        self.assertEqual(nul_c2["sha256"], hashlib.sha256(nul_raw).hexdigest())

        nul_b1 = self._stat_read(
            [{"file": str(nul_file), "read": True, "startLine": 50, "endLine": 60}]
        )[0]
        self.assertEqual(nul_b1["content"], "")
        self.assertNotIn("omittedReason", nul_b1["readWindow"])

        nul_b2 = self._stat_read(
            [
                {
                    "file": str(nul_file),
                    "read": True,
                    "aroundPattern": "absent-token",
                }
            ]
        )[0]
        self.assertEqual(nul_b2["content"], "")
        self.assertTrue(nul_b2["readWindow"]["patternNotFound"])
        self.assertNotIn("omittedReason", nul_b2["readWindow"])

        outside_window = self._stat_read(
            [{"file": str(nul_file), "read": True, "startLine": 1, "endLine": 1}]
        )[0]
        self.assertEqual(outside_window["content"], "ok line\n")

    def test_per_file_limit_flags_and_continuation(self):
        path = self._write(
            "many.txt", "".join(f"row{i:04d}\n" for i in range(1200))
        )
        default_read = self._stat_read([{"file": str(path), "read": True}])[0]
        self.assertEqual(default_read["readWindow"]["endLine"], 1000)
        self.assertTrue(default_read["readWindow"]["truncatedByLimit"])
        self.assertEqual(default_read["readWindow"]["nextStartLine"], 1001)

        ranged = self._stat_read(
            [{"file": str(path), "read": True, "startLine": 1, "endLine": 1200}]
        )[0]
        self.assertEqual(ranged["readWindow"]["endLine"], 1200)
        self.assertNotIn("nextStartLine", ranged["readWindow"])

    def test_custom_total_read_budget(self):
        text = ("x" * 99 + "\n") * 300
        first = self._write("custom-budget-first.txt", text)
        second = self._write("custom-budget-second.txt", text)
        items = [
            {"file": str(first), "read": True, "startLine": 1, "endLine": 300},
            {"file": str(second), "read": True, "startLine": 1, "endLine": 300},
        ]
        limited = self._stat_read(items, totalMaxChars=49_152)
        self.assertTrue(
            any(
                item["readWindow"].get("truncatedByBudget")
                for item in limited
            )
        )
        expanded = self._stat_read(items, totalMaxChars=65_536)
        self.assertEqual([item["content"] for item in expanded], [text, text])

    def test_custom_per_file_read_budget_allocation(self):
        text = ("x" * 99 + "\n") * 10
        first = self._write("allocation-first.txt", text)
        second = self._write("allocation-second.txt", text)
        items = [
            {
                "file": str(first), "read": True,
                "startLine": 1, "endLine": 10, "maxChars": 600,
            },
            {
                "file": str(second), "read": True,
                "startLine": 1, "endLine": 10, "maxChars": 200,
            },
        ]
        allocated = self._stat_read(items, totalMaxChars=800)
        self.assertEqual(len(allocated[0]["content"]), 600)
        self.assertEqual(len(allocated[1]["content"]), 200)
        self.assertEqual(allocated[0]["readWindow"]["endLine"], 6)
        self.assertEqual(allocated[1]["readWindow"]["endLine"], 2)

        spec = self.core._normalize_stat_read_options(
            {"read": True, "maxChars": 2 * 1024 * 1024},
            "large-read",
            3 * 1024 * 1024,
        )
        self.assertEqual(spec["maxChars"], 2 * 1024 * 1024)

    def test_water_fill_and_budget_allocator_invariants(self):
        core = self.core
        self.assertEqual(core._water_fill([10, 20], 30), [10, 20])
        fair_zero = core._allocate_stat_read_budget(
            [2047] * 24 + [5000] * 25, ["normal"] * 49, 49_152
        )
        self.assertEqual(fair_zero[:24], [2047] * 24)
        self.assertEqual(fair_zero[24:48], [1] * 24)
        self.assertEqual(fair_zero[48:], [0])
        self.assertEqual(sum(fair_zero), 49152)

        empty_first = core._allocate_stat_read_budget(
            [0] * 24 + [5000] * 2,
            ["empty"] * 24 + ["normal"] * 2,
            49_152,
        )
        self.assertEqual(empty_first[:24], [0] * 24)
        self.assertGreater(empty_first[24], 0)

        recycled = core._allocate_stat_read_budget(
            [1000] * 24 + [20000], ["normal"] * 25, 49_152
        )
        self.assertEqual(recycled[:24], [1000] * 24)
        self.assertGreater(recycled[24], 2048)

        import random

        rng = random.Random(2026)
        for _ in range(200):
            n = rng.randint(0, 70)
            demands = [rng.randint(0, 30000) for _ in range(n)]
            kinds = [
                rng.choice(["normal", "empty", "nul"]) for _ in range(n)
            ]
            alloc = core._allocate_stat_read_budget(demands, kinds, 49_152)
            expected_sum = min(
                49_152,
                sum(
                    demands[i]
                    for i in range(n)
                    if kinds[i] == "normal" and demands[i] > 0
                ),
            )
            self.assertEqual(sum(alloc), expected_sum)
            for i in range(n):
                self.assertGreaterEqual(alloc[i], 0)
                self.assertLessEqual(alloc[i], demands[i])

    def test_multi_file_water_filling_and_c1_end_to_end(self):
        items = []
        expected_full = []
        for i in range(2):
            p = self._write(f"big{i}.txt", ("x" * 99 + "\n") * 330)
            items.append({"file": str(p), "read": True, "startLine": 1, "endLine": 330})
        for i in range(2):
            text = f"small-{i}-full"
            p = self._write(f"small{i}.txt", text)
            items.append({"file": str(p), "read": True})
            expected_full.append(text)
        out = self._stat_read(items, totalMaxChars=49_152)
        self.assertEqual(out[2]["content"], expected_full[0])
        self.assertEqual(out[3]["content"], expected_full[1])
        self.assertTrue(out[0]["readWindow"].get("truncatedByBudget"))
        self.assertTrue(out[1]["readWindow"].get("truncatedByBudget"))
        for big in (out[0], out[1]):
            self.assertTrue(big["content"].endswith("\n"))
            self.assertEqual(big["readWindow"]["nextStartLine"], big["readWindow"]["endLine"] + 1)

        c1_items = []
        for i in range(24):
            p = self._write(
                f"c1a{i}.txt", ("a" * 2000 + "\n" + "b" * 45 + "\n").encode("utf-8")
            )
            c1_items.append({"file": str(p), "read": True})
        for i in range(24, 49):
            p = self._write(f"c1b{i}.txt", ("c" * 99 + "\n") * 50)
            c1_items.append({"file": str(p), "read": True})
        c1_out = self._stat_read(c1_items, totalMaxChars=49_152)
        for i in range(24):
            self.assertEqual(len(c1_out[i]["content"]), 2047)
            self.assertEqual(c1_out[i]["readWindow"]["endLine"], 2)
            self.assertEqual(c1_out[i]["readWindow"]["requestedEndLine"], 2)
            self.assertFalse(c1_out[i]["readWindow"]["hasTruncatedLines"])
        for i in range(24, 49):
            item = c1_out[i]
            self.assertNotIn("content", item)
            self.assertTrue(item["contentOmittedByBudget"])
            self.assertTrue(item["readWindow"]["truncatedByBudget"])
            self.assertEqual(item["readWindow"]["startLine"], 1)
            self.assertEqual(item["readWindow"]["requestedEndLine"], 50)
            self.assertNotIn("endLine", item["readWindow"])
            self.assertNotIn("nextStartLine", item["readWindow"])
            self.assertEqual(len(item["sha256"]), 64)

    def _reference_stat_read_draft(self, text, read_spec, line_count):
        lines = self.core._STAT_READ_LINE_RE.findall(text)
        pattern = read_spec.get("aroundPattern")
        match_line = None
        match_count = None
        if pattern is not None:
            matches = [
                index + 1
                for index, line in enumerate(lines)
                if pattern in self.core._split_line_eol(line)[0]
            ]
            match_count = len(matches)
            if match_count == 0:
                return {
                    "kind": "empty",
                    "start": 1,
                    "reqEnd": 0,
                    "totalLines": line_count,
                    "patternNotFound": True,
                    "matchCount": 0,
                    "cappedLines": [],
                    "cappedTruncated": [],
                    "windowLinesTotal": 0,
                    "limitTruncated": False,
                    "demand": 0,
                }
            match_line = matches[0]
            context_lines = read_spec.get("contextLines", 40)
            start = max(1, match_line - context_lines)
            end = min(match_line + context_lines, line_count)
        elif read_spec.get("explicitRange"):
            start = read_spec["startLine"]
            end = min(read_spec["endLine"], line_count)
        else:
            start = 1
            end = line_count
        if line_count == 0 or start > line_count:
            return {
                "kind": "empty",
                "start": start,
                "reqEnd": start - 1,
                "totalLines": line_count,
                "patternNotFound": False,
                "matchLine": match_line,
                "matchCount": match_count,
                "cappedLines": [],
                "cappedTruncated": [],
                "windowLinesTotal": 0,
                "limitTruncated": False,
                "demand": 0,
            }
        window_raw = lines[start - 1:end]
        base = {
            "start": start,
            "reqEnd": end,
            "totalLines": line_count,
            "patternNotFound": False,
            "matchLine": match_line,
            "matchCount": match_count,
        }
        if "\x00" in "".join(window_raw):
            return {
                **base,
                "kind": "nul",
                "cappedLines": [],
                "cappedTruncated": [],
                "windowLinesTotal": 0,
                "limitTruncated": False,
                "demand": 0,
            }
        window_out = []
        window_trunc = []
        for line in window_raw:
            body, eol = self.core._split_line_eol(line)
            was_truncated = len(body) > self.core.STAT_READ_LINE_MAX_CHARS
            window_out.append(
                body[: self.core.STAT_READ_LINE_MAX_CHARS] + eol
                if was_truncated
                else line
            )
            window_trunc.append(was_truncated)
        if read_spec.get("explicitRange"):
            max_lines = self.core.STAT_READ_RANGE_MAX_LINES
            max_chars = self.core.STAT_READ_RANGE_MAX_CHARS
        else:
            max_lines = self.core.STAT_READ_DEFAULT_MAX_LINES
            max_chars = self.core.STAT_READ_DEFAULT_MAX_CHARS
        capped_lines = []
        capped_trunc = []
        used_chars = 0
        for line_out, was_trunc in zip(window_out, window_trunc):
            if (
                len(capped_lines) >= max_lines
                or used_chars + len(line_out) > max_chars
            ):
                break
            capped_lines.append(line_out)
            capped_trunc.append(was_trunc)
            used_chars += len(line_out)
        return {
            **base,
            "kind": "normal",
            "cappedLines": capped_lines,
            "cappedTruncated": capped_trunc,
            "windowLinesTotal": len(window_out),
            "limitTruncated": len(capped_lines) < len(window_out),
            "demand": used_chars,
        }

    def test_fast_stat_read_matches_reference_draft(self):
        texts = [
            "",
            "\n",
            "a\rb\nc\r\nd",
            "a\u2028b\nc\n",
            "x\vy\r\nz",
            "a" * 2100 + "\r\n" + "b" * 2000 + "\n" + "c" * 2001,
            "a\nb\x00c\nd\n",
            "row\n" * 600,
            "same a a\nb\na a a\n",
        ]
        specs = [
            {"read": True},
            {"read": True, "startLine": 2, "endLine": 4},
            {"read": True, "startLine": 590, "endLine": 700},
            {"read": True, "startLine": 1, "endLine": 100000},
            {"read": True, "aroundPattern": "a", "contextLines": 0},
            {"read": True, "aroundPattern": "a", "contextLines": 2},
            {"read": True, "aroundPattern": "a", "contextLines": 1500},
            {"read": True, "aroundPattern": "b\x00c", "contextLines": 1},
            {"read": True, "aroundPattern": "row", "contextLines": 3},
            {"read": True, "aroundPattern": "absent-token"},
        ]
        for text in texts:
            newline_style, counts, mixed = self.core.detect_line_ending(text)
            line_count = sum(counts.values()) + (
                1 if text and not text.endswith(("\n", "\r")) else 0
            )
            for options in specs:
                read_spec = self.core._normalize_stat_read_options(options, "test")
                expected = self._reference_stat_read_draft(
                    text, read_spec, line_count
                )
                self.assertEqual(
                    expected,
                    self.core._stat_read_window_draft(
                        text, read_spec, line_count, newline_style, mixed
                    ),
                    msg=(repr(text[:40]), options),
                )

    def test_stat_read_split_helpers_match_exotic_line_breaks(self):
        for text in (
            "a\u2028b\nc\n",
            "a\x0bb\r\nc",
            "a\x0cb\x1cc\x85d",
            "a\r\n\rb\n\n",
        ):
            self.assertEqual(
                self.core._stat_read_split_lines(text),
                self.core._STAT_READ_LINE_RE.findall(text),
            )

    def test_invalid_read_options_and_cli_and_prepare_markers(self):
        path = self._write("val.txt", "one\ntwo\n")
        invalid_items = [
            {"file": str(path), "startLine": 1, "endLine": 2},
            {"file": str(path), "read": True, "startLine": 1},
            {"file": str(path), "read": True, "startLine": 3, "endLine": 2},
            {"file": str(path), "read": True, "startLine": 1, "endLine": 2, "aroundPattern": "one"},
            {"file": str(path), "read": True, "contextLines": 3},
            {"file": str(path), "read": "yes"},
            {"file": str(path), "read": True, "startLine": True, "endLine": 2},
            {"file": str(path), "read": True, "contextLines": -1, "aroundPattern": "one"},
            {"file": str(path), "read": True, "aroundPattern": "a\nb"},
            {"file": str(path), "read": True, "maxLines": 0},
            {"file": str(path), "read": True, "maxChars": True},
            {"file": str(path), "read": True, "maxBytes": 4, "maxChars": 5},
        ]
        for item in invalid_items:
            with self.assertRaises(self.core.SafeEditError, msg=repr(item)):
                self._stat_read([item])

        request = json.dumps({"files": [{"file": str(path), "read": True}]})
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), "stat-many", "--request-stdin", "--json"],
            input=request,
            text=True,
            capture_output=True,
            encoding="utf-8",
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        parsed = json.loads(completed.stdout)
        self.assertEqual(parsed["files"][0]["content"], "one\ntwo\n")
        self.assertNotIn("_readDraft", parsed["files"][0])

        parser = self.core.build_parser()
        args = parser.parse_args(["transaction", "--json"])
        args.dry_run = False
        with self.assertRaises(self.core.SafeEditError) as ctx:
            self.core.run_transaction_payload(
                args,
                {
                    "files": [
                        {
                            "file": str(path),
                            "expectedSha256": "0" * 64,
                            "operations": [{"op": "edit", "old": "one", "new": "uno"}],
                        }
                    ]
                },
            )
        self.assertFalse(getattr(ctx.exception, "_transaction_written"))
        self.assertFalse(getattr(ctx.exception, "_transaction_partial_write"))


if __name__ == "__main__":
    unittest.main()
