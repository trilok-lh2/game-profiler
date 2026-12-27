#!/usr/bin/env python3
"""Plastic SCM metrics against a stub ``cm``, so the tests need no Plastic server.

The stub answers the exact commands ``plastic_metrics`` issues, from a small in-memory repository. Its answers follow what
a live 11.0.16 server printed: quoted paths in ``cm diff``, the deleted revision in ``revid``, dates in local time, and no
``revid:`` specs in ``cm diffmetrics``.
"""
from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import plastic_metrics as pl

STUB = r'''#!/usr/bin/env python3
import os, re, sys
FS, RS = "\x1f", "\x1e"
a = sys.argv[1:]
log = os.environ.get("CM_STUB_LOG")
if log:
    open(log, "a").write(" ".join(a) + "\nHOME=" + os.environ.get("HOME", "") + "\n")
CS = {  # id: (owner, date, branch, comment)
    0: ("alice@x.io", "2024-01-01T10:00:00", "/main", "initial\nsecond line"),
    1: ("alice@x.io", "2024-01-02T10:00:00", "/main", "edit"),
    2: ("bob", "2024-01-03T10:00:00", "/main/feat", "feature work"),
    3: ("bob", "2024-01-04T10:00:00", "/main", "merge feat"),
    4: ("ci-bot", "2024-01-05T10:00:00", "/main", "remove"),
    5: ("bob", "2024-01-06T10:00:00", "/main", "move and edit"),
}
def fmt():
    return [x for x in a if x.startswith("--format=")][0][9:]
cmd = a[0]
if cmd == "configure":
    if os.environ.get("CM_STUB_BAD_AUTH"):
        sys.stderr.write("bad password " + [x for x in a if x.startswith("--password=")][0][11:]); sys.exit(1)
    sys.exit(0)
if cmd == "repository":
    if a[1] == "list":
        print("game\nlibs"); sys.exit(0)
if cmd == "find":
    obj = a[1]
    where = next((x for x in a if x.startswith("where ")), "")
    if obj == "changeset":
        fields = re.findall(r"\{(\w+)\}", fmt())
        for i, (o, d, b, c) in CS.items():
            if "changesetid = 0" in where and i != 0:
                continue
            v = {"changesetid": str(i), "owner": o, "date": d + "+05:30", "parent": str(i - 1), "branch": b, "comment": c}
            sys.stdout.write(FS.join(v[f] for f in fields) + RS + "\n")
    elif obj == "merge":
        sys.stdout.write("3" + RS + "\n")
    elif obj == "branch":
        sys.stdout.write("/main" + RS + "\n/main/feat" + RS + "\n")
    sys.exit(0)
if cmd == "log":
    ACTS = {1: [("C", "/src/a.py")], 2: [("A", "/src"), ("C", "/src"), ("A", "/src/b c.py")], 3: [], 4: [("D", "/src/b c.py"), ("M", "/lib.py")]}
    hi, lo = (int(next(x for x in a if x.startswith(p)).split("cs:")[1].split("@")[0]) for p in ("cs:", "--from="))
    for i in range(hi, lo, -1):
        sys.stdout.write(RS + str(i) + "".join(FS + s + p for s, p in ACTS.get(i, [])))
    sys.exit(0)
if cmd == "diff":
    n = int(a[1].split(":")[1].split("@")[0])
    rows = {
        0: [("A", "F", "10", "-1", "/src/a.py"), ("A", "B", "11", "-1", "/img.png"), ("A", "D", "9", "-1", "/src")],
        1: [("C", "F", "12", "10", "/src/a.py")],
        2: [("A", "F", "13", "-1", "/src/b.py")],
        4: [("D", "F", "13", "-1", "/src/b.py"), ("M", "F", "12", "-1", "/src/c.py", "/src/a.py")],
        5: [("M", "D", "20", "9", "/lib", "/src"), ("C", "F", "21", "12", "/lib/d.py"),
            ("M", "F", "21", "12", "/lib/d.py", "/lib/c.py"), ("C", "F", "22", "30", "/lib/C#/e.py")],
    }.get(n, [])
    if os.environ.get("CM_STUB_BAD_DIFF") == str(n):
        sys.stderr.write("no such changeset"); sys.exit(1)
    for r in rows:
        r = (*r, "")[:6]
        sys.stdout.write(FS.join([*r[:4], '"%s"' % r[4], '"%s"' % r[5]]) + RS + "\n")
    sys.exit(0)
if cmd == "diffmetrics":
    if not all(x.startswith("serverpath:/") and "#cs:" in x for x in a[1:3]):
        sys.stderr.write("Error: Could not find file"); sys.exit(1)
    sys.stdout.write("1" + FS + "2" + FS + "0")  # changed, added, deleted
    sys.exit(0)
if cmd == "cat":
    rev = a[1].split(":")[1].split("@")[0]
    sys.stdout.buffer.write({"10": b"l1\nl2\nl3\n", "11": b"\x89PNG\x00\x00", "13": b"x\ny"}.get(rev, b""))
    sys.exit(0)
if cmd == "workspace":
    if a[1] == "create":
        os.makedirs(a[3], exist_ok=True)
    sys.exit(0)
if cmd == "update":
    open(os.path.join(a[1], "main.py"), "w").write("print(1)\n")
    sys.exit(0)
sys.exit(0)
'''


class PlasticStubCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.bin = Path(cls.tmp.name, "bin")
        cls.bin.mkdir()
        cm = cls.bin / "cm"
        cm.write_text(STUB)
        cm.chmod(cm.stat().st_mode | stat.S_IEXEC)
        cls._path = os.environ["PATH"]
        os.environ["PATH"] = f"{cls.bin}{os.pathsep}{cls._path}"

    @classmethod
    def tearDownClass(cls) -> None:
        os.environ["PATH"] = cls._path
        cls.tmp.cleanup()

    def conn(self, **kw) -> pl.PlasticConn:
        return pl.PlasticConn(server="localhost:8087", **kw)


class TestHistory(PlasticStubCase):
    def test_changesets_newest_first_multiline_comment(self) -> None:
        cs = list(pl.iter_changesets(self.conn(), "game"))
        self.assertEqual([c["change"] for c in cs], [5, 4, 3, 2, 1, 0])
        self.assertEqual(cs[-1]["subject"], "initial")
        self.assertEqual(cs[-1]["desc"], "initial\nsecond line")
        self.assertEqual(cs[-1]["date"], "2024-01-01T04:30:00+00:00")  # printed as 10:00 +05:30

    def test_main_branch(self) -> None:
        self.assertEqual(pl.main_branch(self.conn(), "game"), "/main")

    def test_changed_files_come_from_the_log_without_folders(self) -> None:
        changes = [{"change": n} for n in (4, 3, 2, 1)]
        want = {1: [{"path": "src/a.py", "action": "modified"}], 2: [{"path": "src/b c.py", "action": "added"}], 3: [],
                4: [{"path": "lib.py", "action": "moved"}, {"path": "src/b c.py", "action": "deleted"}]}
        self.assertEqual(pl.changed_files(self.conn(), "game", changes), want)
        with mock.patch.object(pl, "LOG_CHANGESETS", 3):  # in parts: nothing twice, nothing lost
            self.assertEqual(pl.changed_files(self.conn(), "game", changes), want)

    def test_merge_destinations(self) -> None:
        self.assertEqual(pl.merge_destinations(self.conn(), "game"), {3})


class TestChurn(PlasticStubCase):
    def export(self, max_commits: int = 0):
        conn = self.conn()
        changes = list(pl.iter_changesets(conn, "game"))
        out = Path(self.tmp.name, f"c{max_commits}.jsonl")
        n, merges = pl.export_commits_jsonl(
            conn, "game", out, changes=changes, merges=pl.merge_destinations(conn, "game"),
            is_bot=lambda n, e: False, max_commits=max_commits,
        )
        return n, merges, {r["sha"]: r for r in map(json.loads, out.read_text().splitlines())}

    def test_line_counts(self) -> None:
        n, merges, recs = self.export()
        self.assertEqual(n, 6)
        # added text file counted with cat, binary + directory contribute nothing
        self.assertEqual(recs["0"]["additions"], 3)
        self.assertEqual({f["path"] for f in recs["0"]["files"]}, {"src/a.py", "img.png"})
        # changed file: changed(1)+added(2) / changed(1)+deleted(0)
        self.assertEqual((recs["1"]["additions"], recs["1"]["deletions"]), (3, 1))
        # no trailing newline still counts the last line
        self.assertEqual(recs["2"]["additions"], 2)
        # deleted file counted from the deleted revision; a move is 0/0
        self.assertEqual((recs["4"]["additions"], recs["4"]["deletions"]), (0, 2))

    def test_owner_addresses_are_not_written(self) -> None:
        _, merges, recs = self.export()
        self.assertEqual({r["author_name"] for r in recs.values()}, {"alice", "bob", "ci-bot"})
        self.assertEqual({r["author_email"] for r in recs.values()}, {""})
        self.assertNotIn("x.io", json.dumps([recs, merges]))

    def test_moved_and_edited_file_is_listed_once_and_compared_with_its_old_path(self) -> None:
        items = {i["path"]: i for i in pl.changeset_items(self.conn(), "game", 5)}
        self.assertEqual({p: (i["status"], i["old_path"]) for p, i in items.items()},
                         {"lib/d.py": ("C", "lib/c.py"), "lib/C#/e.py": ("C", "src/C#/e.py")})
        _, _, recs = self.export()
        self.assertEqual((recs["5"]["additions"], recs["5"]["deletions"]), (6, 2))

    def test_unreadable_changeset_is_reported_not_hidden(self) -> None:
        os.environ["CM_STUB_BAD_DIFF"] = "1"
        meta = {}
        try:
            conn = self.conn()
            pl.export_commits_jsonl(conn, "game", Path(self.tmp.name, "bad.jsonl"),
                                    changes=list(pl.iter_changesets(conn, "game")), merges=set(),
                                    is_bot=lambda n, e: False, write_json=lambda p, m: meta.update(m))
        finally:
            os.environ.pop("CM_STUB_BAD_DIFF")
        self.assertEqual(meta["changesets_diff_failed"], 1)

    def test_merge_changeset_has_no_files(self) -> None:
        _, merges, recs = self.export()
        self.assertEqual(recs["3"]["files"], [])
        self.assertEqual([m["sha"] for m in merges], ["3"])

    def test_cap_detail(self) -> None:
        _, _, recs = self.export(max_commits=3)
        self.assertTrue(recs["4"]["files"])
        self.assertEqual(recs["2"]["files"], [])  # past the cap: counted, no per-file churn


class TestConnectionAndTree(PlasticStubCase):
    def test_password_uses_private_home_and_is_removed(self) -> None:
        log = Path(self.tmp.name, "cm.log")
        os.environ["CM_STUB_LOG"] = str(log)
        conn = self.conn(user="u", password="S3cret!")
        try:
            pl.connect(conn)
            home = conn.home
            self.assertTrue(home and Path(home, ".plastic4").is_dir())
            self.assertNotEqual(home, os.environ.get("HOME"))
            self.assertIn(f"HOME={home}", log.read_text())
            self.assertNotIn("S3cret!", repr(conn))
        finally:
            os.environ.pop("CM_STUB_LOG")
            pl.close(conn)
        self.assertFalse(Path(home).exists())

    def test_failed_auth_error_hides_password(self) -> None:
        os.environ["CM_STUB_BAD_AUTH"] = "1"
        try:
            with self.assertRaises(pl.PlasticError) as cm:
                pl.connect(self.conn(user="u", password="S3cret!"))
        finally:
            os.environ.pop("CM_STUB_BAD_AUTH")
        self.assertNotIn("S3cret!", str(cm.exception))

    def test_no_password_leaves_home_alone(self) -> None:
        conn = self.conn()
        pl.connect(conn)
        self.assertEqual(conn.home, "")

    def test_list_repositories(self) -> None:
        self.assertEqual(pl.list_repositories(self.conn()), ["game", "libs"])

    def test_sync_working_tree(self) -> None:
        dest = Path(self.tmp.name, "tree")
        self.assertEqual(pl.sync_working_tree(self.conn(), "game", dest), 1)
        self.assertTrue((dest / "main.py").is_file())

    def test_local_tree_resolution(self) -> None:
        root = Path(self.tmp.name, "wk")
        (root / "game").mkdir(parents=True)
        with self.assertRaises(pl.PlasticError):
            pl.resolve_local_tree("game", root)  # empty folder: never silently download
        (root / "game" / "f.txt").write_text("x")
        self.assertEqual(pl.resolve_local_tree("game", root), root / "game")
        with self.assertRaises(pl.PlasticError):
            pl.resolve_local_tree("libs", root)

    def test_tree_stats_ignores_plastic_metadata(self) -> None:
        t = Path(self.tmp.name, "ts")
        (t / ".plastic").mkdir(parents=True)
        (t / ".plastic" / "x").write_text("meta")
        (t / "ignore.conf").write_text("meta")
        (t / "a.txt").write_text("abc")
        self.assertEqual(pl.tree_stats(t), (1, 3))



if __name__ == "__main__":
    unittest.main()
