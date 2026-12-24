#!/usr/bin/env python3
"""Subversion metrics against a real throw-away repository (skipped when svn/svnadmin are missing).

The repository is a local ``file://`` one built with the real ``svn`` CLI, so parsing and line
counting are exercised against genuine output. Not covered: http(s)/svn:// servers, auth, and
certificate handling, which need a server.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import svn_metrics as sv

HAVE_SVN = shutil.which("svn") is not None and shutil.which("svnadmin") is not None


def svn(*args: str, cwd: Path | None = None, user: str = "alice") -> str:
    return subprocess.run(
        ["svn", *args, "--non-interactive", "--no-auth-cache", "--username", user],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout


@unittest.skipUnless(HAVE_SVN, "svn / svnadmin not installed")
class SvnRepoCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        subprocess.run(["svnadmin", "create", str(root / "repo")], check=True)
        cls.url = (root / "repo").as_uri()
        svn("mkdir", "-m", "layout", f"{cls.url}/trunk", f"{cls.url}/branches", f"{cls.url}/tags")  # r1
        wc = root / "wc"
        svn("checkout", "-q", f"{cls.url}/trunk", str(wc))
        (wc / "src").mkdir()
        (wc / "src" / "a.py").write_text("one\ntwo\nthree\n")
        (wc / "logo.bin").write_bytes(b"\x00\x01\x02" * 100)
        svn("add", "-q", "src", "logo.bin", cwd=wc)
        svn("commit", "-q", "-m", "add files\n\nmore", cwd=wc)  # r2 alice
        (wc / "src" / "a.py").write_text("one\nTWO\nthree\nfour\nfive\n")
        svn("commit", "-q", "-m", "edit", cwd=wc, user="bob")  # r3: +3 -1 (git numstat style)
        svn("copy", "-m", "branch", f"{cls.url}/trunk", f"{cls.url}/branches/feat")  # r4
        bwc = root / "bwc"
        svn("checkout", "-q", f"{cls.url}/branches/feat", str(bwc))
        (bwc / "b.py").write_text("x\ny\n")
        svn("add", "-q", "b.py", cwd=bwc)
        svn("commit", "-q", "-m", "feature", cwd=bwc, user="bob")  # r5
        svn("update", "-q", cwd=wc)
        svn("merge", "-q", f"{cls.url}/branches/feat", cwd=wc)
        svn("commit", "-q", "-m", "merge feat", cwd=wc, user="ci-bot")  # r6 (mergeinfo + b.py)
        svn("rm", "-q", "src/a.py", cwd=wc)
        svn("commit", "-q", "-m", "remove", cwd=wc)  # r7: -5
        cls.root, cls.wc = root, wc
        cls.trunk = f"{cls.url}/trunk"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def conn(self) -> sv.SvnConn:
        return sv.SvnConn()


class TestHistory(SvnRepoCase):
    def test_info_and_revisions(self) -> None:
        info = sv.connect(self.conn(), self.trunk)
        self.assertEqual(info["relative"], "^/trunk")
        revs = list(sv.iter_revisions(self.conn(), self.trunk, info))
        # trunk is touched by r1 (created), r2, r3, r4 (copy source: not a change to trunk), r6, r7
        ids = [r["change"] for r in revs]
        self.assertEqual(ids, sorted(ids, reverse=True))
        self.assertIn(2, ids)
        self.assertNotIn(5, ids)  # a change on another branch is out of scope
        r2 = next(r for r in revs if r["change"] == 2)
        self.assertEqual((r2["user"], r2["subject"], r2["desc"]), ("alice", "add files", "add files\n\nmore"))
        self.assertTrue(r2["date"].endswith("+00:00"))

    def test_branch_scope_is_a_copy(self) -> None:
        revs = list(sv.iter_revisions(self.conn(), self.url, sv.connect(self.conn(), self.url)))
        self.assertTrue(sv.is_layout_copy(next(r for r in revs if r["change"] == 4)))
        self.assertFalse(sv.is_layout_copy(next(r for r in revs if r["change"] == 5)))


class TestChurn(SvnRepoCase):
    def export(self, **kw):
        info = sv.connect(self.conn(), self.trunk)
        changes = list(sv.iter_revisions(self.conn(), self.trunk, info))
        out = Path(self.tmp.name, f"c{len(kw)}.jsonl")
        n, merges = sv.export_commits_jsonl(self.conn(), self.trunk, out, changes=changes, is_bot=lambda n, e: False, **kw)
        return n, merges, {r["sha"]: r for r in map(json.loads, out.read_text().splitlines())}

    def test_line_counts(self) -> None:
        _, _, recs = self.export()
        self.assertEqual(recs["2"]["additions"], 3)  # binary file adds no lines
        self.assertEqual({f["path"] for f in recs["2"]["files"]}, {"src/a.py", "logo.bin"})
        self.assertEqual((recs["3"]["additions"], recs["3"]["deletions"]), (3, 1))
        self.assertEqual((recs["7"]["additions"], recs["7"]["deletions"]), (0, 5))

    def test_dropped_connection_is_tried_again_and_a_checkout_continues(self) -> None:
        real, calls = subprocess.run, []

        def flaky(cmd, **kw):
            calls.append(cmd[1])
            if cmd[1] in ("log", "checkout") and calls.count(cmd[1]) <= 2:
                return subprocess.CompletedProcess(cmd, 1, b"<half", b"svn: E120106: The server sent a truncated HTTP response body.")
            return real(cmd, **kw)

        dest = Path(self.tmp.name, "flaky")
        with mock.patch.object(sv.subprocess, "run", flaky), mock.patch.object(sv, "RETRY_PAUSE", 0):
            self.export()
            sv.checkout_head(self.conn(), self.trunk, dest, logging.getLogger("t"), "HEAD")
            self.assertEqual((calls.count("log"), calls.count("checkout")), (3, 3))
            with self.assertRaises(sv.SvnError):  # a real error is not repeated
                sv.run_svn(self.conn(), "list", self.trunk + "/nothing-here")
            self.assertEqual(calls.count("list"), 1)
        self.assertTrue(any(p.is_file() for p in dest.iterdir()))

    def test_without_details_only_possible_merges_are_read(self) -> None:
        real, asked = sv.run_svn, []

        def spy(conn, *args, **kw):
            if args[0] == "diff":
                asked.append(args[args.index("-c") + 1])
            return real(conn, *args, **kw)

        with_details = self.export()
        with mock.patch.object(sv, "run_svn", spy):
            n, merges, recs = self.export(details=False)
        self.assertEqual((n, merges), with_details[:2])
        self.assertIn("6", asked)
        self.assertLess(len(asked), n)
        self.assertEqual(recs["2"]["message"], "add files\n\nmore")
        self.assertNotIn("additions", recs["2"])
        self.assertEqual(recs["2"]["files_changed"], len(recs["2"]["changed_files"]))
        self.assertIn("added", {f["action"] for f in recs["2"]["changed_files"]})

    def test_mergeinfo_revision_is_a_merge_without_files(self) -> None:
        _, merges, recs = self.export()
        self.assertEqual([m["sha"] for m in merges], ["6"])
        self.assertEqual(recs["6"]["files"], [])

    def test_cap_detail(self) -> None:
        _, _, recs = self.export(max_commits=2)
        self.assertTrue(recs["7"]["files"])
        self.assertEqual(recs["2"]["files"], [])


class TestTrees(SvnRepoCase):
    def test_properties_are_the_same_from_a_copy_and_the_server(self) -> None:
        repo = Path(self.tmp.name, "props")  # its own repository: the shared one must keep its head
        subprocess.run(["svnadmin", "create", str(repo)], check=True)
        url = repo.as_uri()
        copy = Path(self.tmp.name, "a@b copy")
        svn("checkout", "-q", url, str(copy))
        svn("mkdir", "-q", "sub dir", cwd=copy)
        svn("propset", "-q", "svn:ignore", ".cursor", "sub dir", cwd=copy)
        svn("commit", "-q", "-m", "ignore", cwd=copy)
        head = sv.connect(self.conn(), url)["head"]
        server = sv._property(self.conn(), "svn:ignore", url, head)
        self.assertEqual([(f, v.strip()) for f, v in server], [("sub dir", ".cursor")])
        self.assertEqual(sv._property(self.conn(), "svn:ignore", url, head, copy), server)
        plain = Path(self.tmp.name, "plain")
        plain.mkdir()
        self.assertEqual(sv._property(self.conn(), "svn:ignore", url, head, plain), server)

    def test_export_head_has_no_metadata(self) -> None:
        dest = Path(self.tmp.name, "exp")
        n = sv.export_head(self.conn(), self.trunk, dest)
        self.assertEqual(n, 2)  # logo.bin and b.py (a.py was removed)
        self.assertFalse((dest / ".svn").exists())

    def test_workspace_check(self) -> None:
        svn("update", "-q", cwd=self.wc)  # a commit leaves the root at its old revision until updated
        self.assertTrue(sv.workspace_check(self.conn(), self.trunk, self.wc)["within_tolerance"])
        behind = Path(self.tmp.name, "behind")
        svn("checkout", "-q", "-r", "3", self.trunk, str(behind))
        chk = sv.workspace_check(self.conn(), self.trunk, behind)
        self.assertFalse(chk["within_tolerance"])
        self.assertEqual((chk["working_copy_revision"], chk["head_revision"]), (3, 7))
        (self.wc / "dirty.txt").write_text("x")
        svn("add", "-q", "dirty.txt", cwd=self.wc)
        try:
            self.assertFalse(sv.workspace_check(self.conn(), self.trunk, self.wc)["within_tolerance"])
        finally:
            svn("revert", "-q", "dirty.txt", cwd=self.wc)
            (self.wc / "dirty.txt").unlink()

    def test_tree_stats_ignores_svn_dir(self) -> None:
        files, _ = sv.tree_stats(self.wc)
        self.assertEqual(files, 2)

    def test_resolve_local_tree(self) -> None:
        with self.assertRaises(sv.SvnError):
            sv.resolve_local_tree(self.trunk, Path(self.tmp.name, "nowhere"))
        root = Path(self.tmp.name, "wcs")
        (root / sv.slug_for(self.trunk)).mkdir(parents=True)
        (root / sv.slug_for(self.trunk) / "f").write_text("x")
        self.assertEqual(sv.resolve_local_tree(self.trunk, root), root / sv.slug_for(self.trunk))

    def test_list_children(self) -> None:
        self.assertEqual(sv.list_children(self.conn(), self.url), ["branches", "tags", "trunk"])



class TestUrlHandling(unittest.TestCase):
    def test_credentials_in_url_refused(self) -> None:
        for bad in ("https://u:p@host/svn/r", "ftp://host/r", "/just/a/path"):
            with self.assertRaises(ValueError):
                sv.normalize_url(bad)
        self.assertEqual(sv.normalize_url("https://host/svn/r/trunk/"), "https://host/svn/r/trunk")

    def test_password_goes_to_stdin_not_argv(self) -> None:
        args = sv.SvnConn(user="u", password="S3cret!").base()
        self.assertNotIn("S3cret!", " ".join(args))
        self.assertIn("--password-from-stdin", args)

    def test_parse_diff_ignores_property_lines(self) -> None:
        text = "Index: a\n===\n--- a\t(rev 1)\n+++ a\t(rev 2)\n@@ -1 +1 @@\n-x\n+y\n\nProperty changes on: .\n___\nAdded: svn:mergeinfo\n## -0,0 +0,1 ##\n   Merged /b:r1\n"
        files, merged = sv.parse_diff(text)
        self.assertEqual(files, {"a": [1, 1]})
        self.assertTrue(merged)


if __name__ == "__main__":
    unittest.main()
