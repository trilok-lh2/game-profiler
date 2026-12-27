#!/usr/bin/env python3
"""Whole runs from the command line: a real Subversion repository, and Plastic through a stub ``cm``.

The stub proves the parsing and the wiring, NOT that a real Plastic server prints what the stub prints.
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import game_profiler as gp
import game_sources
import svn_metrics as sv
from tests.test_svn_metrics import HAVE_SVN, svn

HAVE_SCC = shutil.which("scc") is not None
SECRET = "launchCodeForLevelNine"


def run_cli(out: Path, *args: str, env: dict[str, str] | None = None, ok: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run([sys.executable, str(Path(gp.__file__)), "--output-dir", str(out), *args],
                          capture_output=True, text=True, timeout=300, env={**os.environ, "LLM_MODE": "disabled", "OPENAI_API_KEY": "", **(env or {})})
    if ok and proc.returncode != 0:
        raise AssertionError(proc.stdout[-3000:] + proc.stderr[-3000:])
    return proc


def result(out: Path) -> tuple[Path, dict[str, str], dict[str, dict]]:
    run = next(p for p in out.iterdir() if p.is_dir())
    with (run / "summary.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1, rows
    detail = {p.name: json.loads(p.read_text()) for p in run.glob("projects/*/*.json")}
    return run, rows[0], detail


class TestResumeCompatibility(unittest.TestCase):
    def test_old_merge_count_survives_summary_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary = root / "summary.csv"
            summary.write_text(
                f"org,repo,vcs,{gp.LEGACY_MERGE_COLUMN},error\n"
                "svnhost,legacy,subversion,7,\nplastichost,old,plastic,0,\n",
                encoding="utf-8",
            )
            checkpoint = gp.JobCheckpoint.load_or_create(root, total=2)
            self.assertEqual(len(checkpoint.completed_ok_keys()), 2)
            checkpoint.write_summary()
            with summary.open(encoding="utf-8", newline="") as handle:
                rows = {row["repo"]: row for row in csv.DictReader(handle)}
            self.assertEqual(rows["legacy"][gp.MERGE_COLUMN], "7")
            self.assertEqual(rows["old"][gp.MERGE_COLUMN], "0")


@unittest.skipUnless(HAVE_SVN and HAVE_SCC, "svn, svnadmin or scc not installed")
class TestSvnGame(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        root = cls.root = Path(cls.tmp.name)
        for name in ("repo", "lib"):
            subprocess.run(["svnadmin", "create", str(root / name)], check=True)
        cls.url, lib = ((root / n).as_uri() for n in ("repo", "lib"))
        (root / "seed").mkdir()
        (root / "seed" / "z.cs").write_text("int z;\nint y;\n")
        svn("import", "-q", "-m", "library", str(root / "seed"), f"{lib}/net")
        svn("mkdir", "-q", "--parents", "-m", "layout", f"{cls.url}/game/trunk", f"{cls.url}/game/branches")  # r1
        svn("mkdir", "-q", "-m", "other project", f"{cls.url}/other", user="stranger")  # r2, outside the project
        wc = cls.wc = root / "wc"
        svn("checkout", "-q", f"{cls.url}/game/trunk", str(wc))

        def put(base: Path, path: str, text: str) -> None:
            (base / path).parent.mkdir(parents=True, exist_ok=True)
            (base / path).write_text(text)

        put(wc, "ProjectSettings/ProjectVersion.txt", "m_EditorVersion: 2022.3.1f1\n")
        put(wc, "Assets/Hero.cs", f"int {SECRET};\nint b;\nint c;\n")
        put(wc, "Assets/Plugins/DOTween/d.cs", "int d;\n")
        put(wc, "Assets/In.g.cs", "int g;\n")
        svn("add", "-q", "ProjectSettings", "Assets", cwd=wc)
        svn("propset", "-q", "svn:externals", f"{lib}/net Assets/Net", ".", cwd=wc)
        svn("commit", "-q", "-m", "first version", cwd=wc, user="asha")  # r3
        svn("copy", "-q", "-m", "branch", f"{cls.url}/game/trunk", f"{cls.url}/game/branches/f", user="ravi")  # r4
        branch = root / "branch"
        svn("checkout", "-q", "--ignore-externals", f"{cls.url}/game/branches/f", str(branch))
        put(branch, "Assets/Hero.cs", f"int {SECRET};\nint b;\nint c;\nint e;\nint f;\n")
        svn("commit", "-q", "-m", "add dash\n\nCo-Authored-By: Claude <noreply@anthropic.com>", cwd=branch,
            user="RAVI")  # r5
        svn("update", "-q", "--ignore-externals", cwd=wc)
        svn("merge", "-q", f"{cls.url}/game/branches/f", cwd=wc)
        svn("commit", "-q", "-m", "merge dash", cwd=wc, user="jenkins")  # r6
        svn("update", "-q", cwd=wc)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def check(self, row: dict[str, str]) -> None:
        self.assertEqual(row["error"], "")
        got = {k: row[k] for k in ("total_loc", "handwritten_loc", "data_loc", "generated_loc", "third_party_loc")}
        self.assertEqual(got, {"total_loc": "10", "handwritten_loc": "5", "data_loc": "1", "generated_loc": "1", "third_party_loc": "3"})
        self.assertEqual(row["commit_count"], "5")  # r1, r3, r4, r5, r6: every branch, not the other project
        self.assertEqual(row[gp.MERGE_COLUMN], "1")  # r6; the branch creation r4 is not a merge
        self.assertEqual(row[gp.REVIEW_COLUMN], "")  # Subversion has no code reviews
        self.assertEqual(row["contributor_count"], "3")  # alice, asha, ravi; not jenkins
        # The two merged lines belong to the signed branch commit, not to the merge.
        self.assertEqual((row["vibe_coded"], row["vibe_reason"]),
                         ("Yes", "1 of 5 commits signed by an AI coding tool (2 of 5 handwritten lines)"))

    def test_trunk_url_and_output_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_cli(Path(tmp), "--svn-url", f"{self.url}/game/trunk")
            run, row, detail = result(Path(tmp))
            self.check(row)
            self.assertEqual(list(row), gp.SUMMARY_FIELDS)
            for key in gp.LOC_FIELDS:
                self.assertEqual(int(row[key]), detail["game_loc.json"][key])
            import openpyxl
            book = openpyxl.load_workbook(run / "summary.xlsx", read_only=True)
            try:
                headers, values = book.active.values
                cells = dict(zip(headers, values))
                self.assertEqual([cells[k] for k in gp.LOC_FIELDS], [10, 5, 1, 3, 1])
            finally:
                book.close()
            self.assertEqual(set(detail), {"game_loc.json", "game_history.json", "ai_evidence.json"})
            self.assertFalse((run / "clones").exists())
            self.assertTrue((run / "summary.xlsx").is_file())
            self.assertTrue(gp.zip_path_for(run).is_file())
            self.assertEqual(gp.zip_path_for(Path("x/raw-extract-svn.host.net-2026Z")).name, "raw-extract-svn.host.net-2026Z.zip")
            for path in run.rglob("*"):
                if path.is_file():
                    self.assertNotIn(SECRET.encode(), path.read_bytes(), f"source text in {path.name}")
            self.assertEqual(detail["game_loc.json"]["engine"], "Unity")
            history = detail["game_history.json"]
            self.assertEqual((history["measured_branch"], history["measured_revision"]), ("^/game/trunk", 6))

            # A finished run has nothing left to do when it is resumed.
            run_cli(Path(tmp), "--resume", str(run))
            self.assertEqual(result(Path(tmp))[1]["total_loc"], row["total_loc"])

    def test_project_root_is_measured_on_trunk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_cli(Path(tmp), "--svn-url", f"{self.url}/game")
            self.check(result(Path(tmp))[1])

    def test_signed_geometry_edit_does_not_inherit_handwritten_loc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            subprocess.run(["svnadmin", "create", str(repo)], check=True)
            url = f"{repo.as_uri()}/trunk"
            svn("mkdir", "-q", "-m", "layout", url)
            wc = root / "wc"
            svn("checkout", "-q", url, str(wc))
            payload = "".join(f" {i}, {i + 1}, {i + 2},\n" for i in range(1, 19, 3))
            original = "static int track[] = {\n" + payload + "};\nint lap(void) { return 1; }\n"
            src = wc / "track.c"
            src.write_text(original)
            svn("add", "-q", "track.c", cwd=wc)
            svn("commit", "-q", "-m", "track and lap logic", cwd=wc)
            src.write_text(original.replace(payload, payload.replace(" 1, 2, 3,", " 40, 41, 42,")))
            svn("commit", "-q", "-m", "Adjust track geometry\n\nCo-Authored-By: Claude <noreply@anthropic.com>", cwd=wc)
            out = root / "out"
            run_cli(out, "--svn-url", url)
            _, row, detail = result(out)
            self.assertEqual((row["error"], row["data_loc"]), ("", "6"))
            evidence = detail["ai_evidence.json"]
            self.assertEqual((evidence["ai_signed_commits"], evidence["flagged_loc"]), (1, 0))
            self.assertEqual(evidence["blame_coverage_pct"], 100.0)

    def test_local_working_copy_is_not_changed(self) -> None:
        stray = self.wc / "Assets" / "Stray.cs"
        stray.write_text("int never_committed;\n")
        self.addCleanup(stray.unlink)
        url = f"{self.url}/game/trunk"
        with tempfile.TemporaryDirectory() as tmp:
            run_cli(Path(tmp), "--svn-url", url, "--svn-local-dir", f"{url}={self.wc}")
            _, row, detail = result(Path(tmp))
            self.check(row)
            self.assertEqual(detail["game_loc.json"]["unversioned_files_skipped"], 1)
        self.assertTrue(stray.is_file())

    def test_part_of_a_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_cli(Path(tmp), "--svn-url", f"{self.url}/game/trunk/ProjectSettings")
            row = result(Path(tmp))[1]
            self.assertEqual((row["error"], row["commit_count"], row["total_loc"]), ("", "1", "1"))

    def test_refused_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for args in ([], ["--svn-url", self.url, "--plastic-server", "h:8087"],
                         ["--svn-url", "https://u:pw@host/r"], ["--resume", tmp]):
                proc = run_cli(Path(tmp), *args, ok=False)
                self.assertNotEqual(proc.returncode, 0)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertNotIn(":pw@", proc.stdout + proc.stderr)


class TestBotNames(unittest.TestCase):
    def test_names_ending_in_bot_are_bots_and_people_are_not(self) -> None:
        for name, email in (("acme[bot]", ""), ("acme[bot]", "12+acme[bot]@users.noreply.github.com"),
                            ("Release Helper [bot]", ""), ("dependabot", "")):
            self.assertTrue(gp.is_bot_author(name, email), name)
        for name in ("Abbott", "Talbot", "bot", "Bottom Line", "Robot Studio", "[bot]x"):
            self.assertFalse(gp.is_bot_author(name, ""), name)

    def test_bot_accounts_are_not_counted_as_contributors(self) -> None:
        rows = [{"user": "acme[bot]", "date": "2024-01-01T00:00:00+00:00"},
                {"user": "Abbott", "date": "2024-01-02T00:00:00+00:00"}]
        out = gp.game_metrics.history_summary(rows, gp.is_bot_author)
        self.assertEqual((out["contributor_count"], out["automated_accounts"]), (1, 1))


class TestOpenSource(unittest.TestCase):
    MIT = "MIT License\n\nCopyright (c) 2024 A\n\nPermission is hereby granted, free of charge, to any person"

    def tree(self, files: dict[str, str]) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, text in {"src/game.c": "int a;\n" * 90, "src/net/host.c": "int b;\n" * 10, **files}.items():
            path = Path(tmp.name, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return Path(tmp.name)

    def test_same_results_as_codebase_profiler(self) -> None:
        for files, pct in (
            ({}, 0.0),
            ({"LICENSE": self.MIT}, 100.0),
            ({"src/net/LICENSE": self.MIT}, 10.0),
            ({"LICENSE": self.MIT.split("\n\n", 1)[1]}, 0.0),  # wording without the name
            ({"LICENSE": "Copyright Studio. All rights reserved. Confidential."}, 0.0),
            ({"README.md": "MIT License"}, 0.0),
            ({"src/net/host.c": "// SPDX-License-Identifier: MIT\n" + "int b;\n" * 9}, 10.0),
            ({"package.json": "{}", "node_modules/x/i.js": "a;\n" * 100}, 50.0),
        ):
            self.assertEqual(gp.open_source_loc_pct(self.tree(files)), pct, files)

    def test_the_teams_own_licence_in_a_subfolder(self) -> None:
        mit = "MIT License\n\nCopyright (c) {}\n\nPermission is hereby granted, free of charge, to any person\n"
        with tempfile.TemporaryDirectory() as tmp:
            for path, text in {"LICENSE": mit.format("2019-present Orama Interactive"),
                               "tools/LICENSE": mit.format("2021 Orama Interactive"), "gif/LICENSE": mit.format("2020 Igor"),
                               "default/COPYING": "This includes artwork, music and scripts.\n" + mit.format("")}.items():
                file = Path(tmp, path)
                file.parent.mkdir(exist_ok=True)
                file.write_text(text)
            self.assertEqual(set(gp._collect_oss_license_roots(Path(tmp), wording=True)), {"", "gif/"})
            self.assertEqual(len(gp._collect_oss_license_roots(Path(tmp))), 4)  # open_source_loc_pct is not affected

    def test_quoted_licence_counts_for_third_party_only(self) -> None:
        tree = self.tree({"src/net/LICENSE": self.MIT.split("\n\n", 1)[1]})
        self.assertEqual(gp._collect_oss_license_roots(tree), [])
        self.assertEqual(gp._collect_oss_license_roots(tree, wording=True), ["src/net/"])


class TestSvnLayout(unittest.TestCase):
    def test_split_and_map(self) -> None:
        self.assertEqual(sv.split_layout("/game/trunk"), ("game", "trunk"))
        self.assertEqual(sv.split_layout("/game/branches/r1/src"), ("game", "branches/r1/src"))
        self.assertEqual(sv.split_layout("/plain/folder"), ("plain/folder", ""))
        to_tree = game_sources.tree_path_mapper("trunk/Client")
        self.assertEqual(to_tree("trunk/Client/a.cs"), "a.cs")
        self.assertEqual(to_tree("branches/x/Client/a.cs"), "a.cs")
        self.assertNotEqual(to_tree("trunk/Server/a.cs"), "a.cs")
        self.assertEqual(game_sources.tree_path_mapper("")("branches/a.cs"), "branches/a.cs")

    def test_externals_lines(self) -> None:
        self.assertEqual(sv.parse_external("^/lib Third"), ("^/lib", "Third", ""))
        self.assertEqual(sv.parse_external("-r 5 http://h/lib@7 'My Lib'"), ("http://h/lib", "My Lib", "5"))
        self.assertEqual(sv.parse_external("Third -r12 http://h/lib"), ("http://h/lib", "Third", "12"))
        self.assertIsNone(sv.parse_external("# note"))

    def test_credentials_stay_on_their_server(self) -> None:
        self.assertTrue(sv.same_server("https://h/svn/a", "https://h/svn/b"))
        self.assertFalse(sv.same_server("https://evil/svn/a", "https://h/svn/b"))
        self.assertFalse(sv.same_server("http://h/a", "https://h/b"))


CM = r'''#!/usr/bin/env python3
import os, re, shutil, sys
FS, RS = "\x1f", "\x1e"
a = sys.argv[1:]
CS = [(0, "server", "2019-01-01T00:00:00+00:00", "/main", "root"),
      (1, "asha", "2019-02-01T00:00:00+00:00", "/main", "start"),
      (2, "ravi", "2024-01-01T00:00:00+00:00", "/main/dash", "dash\n\nGenerated with ChatGPT"),
      (3, "asha", "2024-02-01T00:00:00+00:00", "/main", "merge"),
      (4, "ravi", "2024-03-01T00:00:00+00:00", "/main/later", "not merged")]
HERO = "int a;\nint b;\nint c;\n"
fmt = next((x[9:] for x in a if x.startswith("--format=")), "")
fields = re.findall(r"\{(\w+)", fmt)
if a[0] == "find" and a[1] == "changeset":
    for i, o, d, b, c in CS:
        if "changesetid = 0" in " ".join(a) and i: continue
        v = dict(changesetid=str(i), parent=str(i - 1), owner=o, date=d, branch=b, comment=c)
        sys.stdout.write(FS.join(v[f] for f in fields) + RS)
elif a[0] == "find" and a[1] == "merge":
    sys.stdout.write("3" + RS)
elif a[0] == "find" and a[1] == "review":
    if os.environ.get("CM_NO_REVIEWS"): sys.exit("unknown object")
    assert "on repository 'game@localhost:8087'" in a, a
    sys.stdout.write("7" + RS + "8" + RS)
elif a[0] == "log":
    if os.environ.get("CM_NO_LOG"): sys.exit("unknown option")
    sys.stdout.write(RS + "2" + FS + "C/Assets/Hero.cs" + RS + "1" + FS + "A/Assets" + FS + "A/Assets/Hero.cs")
elif a[0] == "diff":
    n = int(a[1].split(":")[1].split("@")[0])
    rows = {1: [("A", "F", "10", "-1", '"/Assets/Hero.cs"', '""')], 2: [("C", "F", "12", "10", '"/Assets/Hero.cs"', '""')]}.get(n, [])
    for r in rows: sys.stdout.write(FS.join(r) + RS)
elif a[0] == "diffmetrics":
    sys.stdout.write(FS.join("010"))
elif a[0] == "cat":
    sys.stdout.write("int a;\nint b;\n")
elif a[0] == "ls":
    if os.environ.get("CM_NO_LS"): sys.exit("unknown option")
    assert a[1] == "/" and "--tree=3@" in " ".join(a), a
    sys.stdout.write(FS.join(["/Assets", "1", "asha", "2019-02-01T00:00:00+00:00", "dir"]) + RS)
    sys.stdout.write(FS.join(["/Assets/Hero.cs", "3", "asha", "2024-02-01T00:00:00+00:00", "txt"]) + RS)
elif a[0] == "annotate":
    assert a[1].startswith("serverpath:/Assets/Hero.cs#cs:3@"), a
    sys.stdout.write("1\n1\n2\n")
elif a[0] == "switch":
    assert a[1] == "cs:3", a
elif a[0] == "update":
    os.makedirs(os.path.join(a[1], "Assets"), exist_ok=True)
    open(os.path.join(a[1], "Assets", "Hero.cs"), "w").write(HERO)
    if os.environ.get("CM_LEGACY_TREE"):
        shutil.copytree(os.environ["CM_LEGACY_TREE"], a[1], dirs_exist_ok=True)
'''


@unittest.skipUnless(HAVE_SCC, "scc not installed")
class TestPlasticGame(unittest.TestCase):
    def run_plastic(self, *extra: str, env: dict[str, str] | None = None) -> tuple[dict[str, str], dict[str, dict]]:
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp, "bin")
            bin_dir.mkdir()
            cm = bin_dir / "cm"
            cm.write_text(CM)
            cm.chmod(cm.stat().st_mode | stat.S_IEXEC)
            out = Path(tmp, "out")
            run_cli(out, "--plastic-server", "localhost:8087", "--plastic-repo", "game", *extra,
                    env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "PLASTIC_PASSWORD": "S3cret!", **(env or {})})
            run, row, detail = result(out)
            self.assertEqual(row["error"], "")
            history = detail["game_history.json"]
            self.assertEqual((history["measured_branch"], history["measured_revision"]), ("/main", 3))
            for path in run.rglob("*"):
                if path.is_file():
                    self.assertNotIn(b"S3cret!", path.read_bytes(), path.name)
            return row, detail

    def check(self, row: dict[str, str]) -> None:
        self.assertEqual((row["commit_count"], row["contributor_count"]), ("4", "2"))  # changeset 0 is not a commit
        self.assertEqual(row["development_period"], "2019-02-01 to 2024-03-01")
        self.assertEqual((row["total_loc"], row["vibe_coded"]), ("3", "Yes"))
        self.assertIn("(1 of 3 handwritten lines)", row["vibe_reason"])

    def test_download(self) -> None:
        row, _ = self.run_plastic()
        self.check(row)
        self.assertEqual((row[gp.MERGE_COLUMN], row[gp.REVIEW_COLUMN]), ("1", "2"))

    def test_unreadable_reviews_are_left_empty(self) -> None:
        row, detail = self.run_plastic(env={"CM_NO_REVIEWS": "1"})
        self.check(row)
        self.assertEqual(row[gp.REVIEW_COLUMN], "")  # not 0: nobody knows the number
        self.assertIn("code reviews could not be read", row["warnings"])
        self.assertIsNone(detail["game_history.json"]["code_reviews"])

    @unittest.skipUnless(HAVE_SVN, "svn or svnadmin not installed")
    def test_legacy_snapshot_agrees_across_vcs(self) -> None:
        """Run the same mixed-format tree through real SVN and the Plastic CLI fixture."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seed = root / "seed"
            files = {
                "Assets/Hero.cs": b"int a;\nint b;\nint c;\n",
                "src/renderer.c": (b"static const int points[] = {\n1, 2, 3,\n4, 5, 6,\n7, 8, 9,\n"
                                   b"10, 11, 12,\n13, 14, 15,\n16, 17, 18\n};\n"),
                "src/legacy header.h": "/* old Windows tool */\r\nint legacy;\r\n".encode("utf-16"),
                "tests/legacy smoke.nut": b"# old test\r\nreturn true;\r\n",
                "vendor/compat.c": b"int compat_call;\n",
                "src/generated.h": b"// Generated by asset tool. DO NOT EDIT.\nint generated_table;\n",
                "assets/fr.tab": b"# localisation\nPr\xe9f\xe9rences\n",
                "assets/mesh.rawgeom": b"\x00\x01\x02\x7f",
            }
            for name, contents in files.items():
                destination = seed / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(contents)
            repo = root / "repo"
            subprocess.run(["svnadmin", "create", str(repo)], check=True)
            url = f"{repo.as_uri()}/trunk"
            svn("import", "-q", "-m", "import legacy game", str(seed), url)
            out = root / "out"
            run_cli(out, "--svn-url", url)
            run, svn_row, svn_detail = result(out)
            plastic_row, plastic_detail = self.run_plastic(env={"CM_LEGACY_TREE": str(seed)})
            self.assertTrue(gp.zip_path_for(run).is_file())
            self.assertEqual(svn_row["error"], "")
            self.assertEqual({k: svn_row[k] for k in gp.LOC_FIELDS}, {k: plastic_row[k] for k in gp.LOC_FIELDS})
            for detail in (svn_detail, plastic_detail):
                loc = detail["game_loc.json"]
                self.assertEqual(loc["total_loc"], sum(loc[f"{bucket}_loc"] for bucket in (
                    "handwritten", "data", "third_party", "generated",
                )))
                self.assertEqual(loc["utf16_files_converted"], 1)
                self.assertEqual(loc["data_loc"], 6)
                self.assertEqual(loc["test_source_by_bucket"], {"handwritten": {"files": 1, "loc": 1}})
                self.assertEqual(set(loc["skipped_text_by_extension"]), {".tab"})

    def test_projects_starting_together_share_one_login(self) -> None:
        logins = []

        def slow_connect(conn, log=None):
            logins.append(conn)
            time.sleep(0.05)

        target = gp.build_plastic_targets("h:8087", "u", ["a"])[0]
        with mock.patch.object(gp.plastic_metrics, "connect", slow_connect), ThreadPoolExecutor(4) as pool:
            conns = list(pool.map(gp.plastic_connection, [target] * 4))
        gp.close_plastic_connections()
        self.assertEqual(len(logins), 1)
        self.assertTrue(all(c is conns[0] for c in conns))

    def test_local_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp, "game", "Assets")
            tree.mkdir(parents=True)
            (tree / "Hero.cs").write_text("int a;\nint b;\nint c;\n")
            (tree / "Private.cs").write_text("int p;\n")
            row, detail = self.run_plastic("--plastic-local-root", tmp)
            self.check(row)
            self.assertEqual(detail["game_loc.json"]["unversioned_files_skipped"], 1)

    def test_without_a_file_list_the_history_is_used(self) -> None:
        row, _ = self.run_plastic(env={"CM_NO_LS": "1"})
        self.check(row)
        self.assertIn("file list could not be read", row["warnings"])


if __name__ == "__main__":
    unittest.main()
