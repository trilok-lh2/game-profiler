#!/usr/bin/env python3
"""Mercurial support: real repositories built here, read only through a temporary view, with known answers.

The Unity and Unreal projects use the same files as the Perforce tests, so their lines of code must be the same.
Skipped when Mercurial (requirements-hg.txt) or scc is not installed; ``test.Dockerfile`` has both.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

import game_metrics
import game_profiler as gp
import game_sources
import hg_metrics as hgm
from tests.test_p4_metrics import (DOTWEEN, ENEMY_V1, ENEMY_V2, ENEMY_V3, EXPECTED_ROW, EXPECTED_UNITY_RULES,
                             EXPECTED_UNREAL_RULES, GENERATED, GRIDMAP, MARKER, MINIJSON, NEW_FEATURE, PLAYER_V1,
                             PLAYER_V2, SCENE, UNREAL_BINARIES, UNREAL_FILES, result, snapshot)
from progress import Steps

# Line counts of every commit: 0 now means none (only the log is read).
ALL_COMMITS = 1_000_000
HAVE_HG = hgm.hg_available()
HAVE_SCC = shutil.which("scc") is not None
ALICE, BOB_WORK, BOB_HOME = "Alice <alice@studio.example>", "Bob <bob@studio.example>", "Bob <bob@home.example>"
BOT, DANA = "buildbot <ci@studio.example>", "dana@studio.example"
SPECIAL = "Docs/Läs mig (svenska).txt"  # a file name with spaces and non-English letters in the Unity project


def hg(repo: Path, *args: str, user: str = ALICE, date: str = "", check: bool = True) -> str:
    """Plain hg for building the test repositories (never the profiler's view)."""
    env = {**hgm.hg_env(), "HGUSER": user}
    env.pop("HGRCSKIPREPO")
    cmd = [*hgm.HG_COMMAND, *args, *(["-d", date] if date else [])]
    proc = subprocess.run(cmd, cwd=repo, env=env, capture_output=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"hg {args}: {proc.stderr.decode(errors='replace')}")
    return proc.stdout.decode("utf-8", "replace")


def write(repo: Path, rel: str, content: str | bytes) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))


def commit(repo: Path, message: str, user: str, day: str, *extra: str) -> str:
    hg(repo, "commit", "-q", "-A", "-m", message, *extra, user=user, date=f"{day} 12:00 +0000")
    return hg(repo, "log", "-r", ".", "-T", "{node}")


UNITY_FILES = {
    "ProjectSettings/ProjectVersion.txt": "m_EditorVersion: 2022.3.10f1\n",
    "Assets/Scripts/Player.cs": PLAYER_V1,
    "Assets/Scripts/Player.cs.meta": "fileFormatVersion: 2\nguid: 0123456789abcdef\n",
    "Assets/Scripts/Enemy.cs": ENEMY_V1,
    "Assets/Scripts/Generated/NetMessages.cs": GENERATED,
    "Assets/Scenes/Main.unity": SCENE,
    "Assets/Prefabs/Hero.prefab": SCENE,
    "Assets/Prefabs/Hero.mat": "%YAML 1.1\nMaterial:\n  m_Name: Hero\n",
    "Assets/Prefabs/Hero.anim": "%YAML 1.1\nAnimationClip:\n  m_Name: Run\n",
    "Packages/manifest.json": '{\n  "dependencies": {\n    "com.unity.ugui": "1.0.0"\n  }\n}\n',
    "Docs/build@v2.txt": "how to build\n",
    "Assets/Plugins/Demigiant/DOTween/Modules/DOTweenModuleUI.cs": DOTWEEN,
    "Assets/Plugins/GridKit/GridMap.cs": GRIDMAP,
    SPECIAL: "hej\n",
    "Assets/Art/hero.png": b"\x89PNG\r\n\x1a\n\x00" + bytes(range(256)) * 40,
    "Assets/Audio/theme.wav": b"RIFF\x00\x00WAVE" + bytes(4000),
    "Assets/Plugins/Demigiant/DOTween/DOTween.dll": b"MZ\x90\x00" + bytes(3000),
}


def build_unity_repo(repo: Path) -> dict[str, str]:
    """The Perforce test's Unity game as a Mercurial repository; returns the hashes of the commits below.

      r0  alice     initial import                                 default  2023-01-10
      r1  alice     take MiniJSON (Assets/ThirdParty)               default  2023-01-12
      r2  Bob       faster player       (bob@studio)                default  2023-02-01
      r3  Bob       enemy armor         (bob@home, a second email)  dev      2023-04-01
      r4  buildbot  ci: bump ugui                                   default  2023-05-01
      r5  alice     merge dev                          (merge)      default  2023-06-01
      r6  Bob       enemy level, not merged                         dev      2023-07-01
      r7  dana@…    try a spike (an author with an email only)      spike    2023-06-15
      r8  dana@…    close spike                     (closed branch) spike    2023-06-16
      r9  alice     tag v1.0 on r5 (.hgtags); bookmark "release"   default  2023-06-25
      r10 alice     wip, a secret commit: never counted             default  2023-08-01
    plus a local tag "stable" on r2.
    """
    repo.mkdir(parents=True)
    hg(repo, "init")
    for rel, content in UNITY_FILES.items():
        write(repo, rel, content)
    n = {"r0": commit(repo, "initial import", ALICE, "2023-01-10")}
    write(repo, "Assets/ThirdParty/MiniJSON/MiniJSON.cs", MINIJSON)
    n["r1"] = commit(repo, "take MiniJSON", ALICE, "2023-01-12")
    write(repo, "Assets/Scripts/Player.cs", PLAYER_V2)
    n["r2"] = commit(repo, "faster player", BOB_WORK, "2023-02-01")
    hg(repo, "branch", "-q", "dev")
    write(repo, "Assets/Scripts/Enemy.cs", ENEMY_V2)
    n["r3"] = commit(repo, "enemy armor", BOB_HOME, "2023-04-01")
    hg(repo, "update", "-q", "default")
    write(repo, "Packages/manifest.json", '{\n  "dependencies": {\n    "com.unity.ugui": "1.0.1"\n  }\n}\n')
    n["r4"] = commit(repo, "ci: bump ugui", BOT, "2023-05-01")
    hg(repo, "merge", "-q", "dev")
    n["r5"] = commit(repo, "merge dev", ALICE, "2023-06-01")
    hg(repo, "update", "-q", "dev")
    write(repo, "Assets/Scripts/Enemy.cs", ENEMY_V3)
    n["r6"] = commit(repo, "enemy level", BOB_HOME, "2023-07-01")
    hg(repo, "update", "-q", "default")
    hg(repo, "branch", "-q", "spike")
    write(repo, "Docs/spike.txt", "an idea\n")
    n["r7"] = commit(repo, "try a spike", DANA, "2023-06-15")
    n["r8"] = commit(repo, "close spike", DANA, "2023-06-16", "--close-branch")
    hg(repo, "update", "-q", "default")
    hg(repo, "tag", "-q", "-r", n["r5"], "v1.0", user=ALICE, date="2023-06-25 12:00 +0000")
    n["r9"] = hg(repo, "log", "-r", ".", "-T", "{node}")
    hg(repo, "tag", "-q", "--local", "-r", n["r2"], "stable")
    hg(repo, "bookmark", "-q", "-r", n["r9"], "release")
    write(repo, "Assets/Scripts/Player.cs", PLAYER_V2 + "// wip\n")
    n["r10"] = commit(repo, "wip", ALICE, "2023-08-01", "--secret")
    return n


def commit_after_pin(repo: Path) -> str:
    hg(repo, "update", "-q", "release")
    write(repo, "Assets/Scripts/NewFeature.cs", NEW_FEATURE)
    write(repo, "Assets/Scripts/Player.cs", PLAYER_V2 + "// later\n")
    return commit(repo, "after the pin", ALICE, "2023-08-02")


# Known answers at the pin: files of default's head r9 = the Perforce test's Main at change 9, plus .hgtags and SPECIAL
# (.hgtags is skipped; the additional documentation file contributes one Data LOC).
# Handwritten 28, data 8, generated 5, third party 15. Commits r0..r9 (r10 is
# secret); people Alice, Bob (two emails, one person) and dana (email only); buildbot is a build account; the newest
# commit is r6 (2023-07-01).
EXPECTED_UNITY_ROW = {
    "vcs": "mercurial", "repo": "unity-game",
    "total_loc": "56", "handwritten_loc": "28", "data_loc": "8", "generated_loc": "5", "third_party_loc": "15",
    "commit_count": "10", "contributor_count": "3", "development_period": "2023-01-10 to 2023-07-01",
    "vibe_coded": "No", "error": "",
}


def build_unreal_repo(repo: Path) -> None:
    """The Perforce test's Unreal game: r0 alice adds everything, r1 bob clamps the ammo, r2 alice updates CoolFX."""
    repo.mkdir(parents=True)
    hg(repo, "init")
    for rel, content in {**UNREAL_FILES, **UNREAL_BINARIES}.items():
        write(repo, rel, content)
    commit(repo, "initial import", "alice <alice@shooter.example>", "2023-01-10")
    cpp = "Source/Shooter/ShooterCharacter.cpp"
    write(repo, cpp, UNREAL_FILES[cpp].replace("    Ammo -= 1;\n", "    Ammo -= 1;\n    if (Ammo < 0) Ammo = 0;\n"))
    commit(repo, "clamp ammo", "bob <bob@shooter.example>", "2023-01-11")
    fx = "Plugins/CoolFX/Source/CoolFX/Private/CoolFX.cpp"
    write(repo, fx, UNREAL_FILES[fx].replace("1.0f", "2.0f"))
    commit(repo, "CoolFX 1.1 from the marketplace", "alice <alice@shooter.example>", "2023-01-12")


EXPECTED_UNREAL_ROW = {
    "vcs": "mercurial", "repo": "shooter",
    "total_loc": "45", "handwritten_loc": "28", "data_loc": "2", "generated_loc": "3", "third_party_loc": "12",
    "commit_count": "3", "contributor_count": "2", "development_period": "2023-01-10 to 2023-01-12",
    "vibe_coded": "No", "error": "",
}


def run_cli(out: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "LLM_MODE": "disabled", "OPENAI_API_KEY": "", "EXTRACT_COMMIT_DETAIL_LIMIT": str(ALL_COMMITS), **(env or {})}
    return subprocess.run([sys.executable, str(Path(gp.__file__)), "--output-dir", str(out), *args],
                          capture_output=True, text=True, env=env, timeout=600)


def start_cli(out: Path, *args: str) -> subprocess.Popen:
    env = {**os.environ, "LLM_MODE": "disabled", "OPENAI_API_KEY": "", "EXTRACT_COMMIT_DETAIL_LIMIT": str(ALL_COMMITS)}
    return subprocess.Popen([sys.executable, str(Path(gp.__file__)), "--output-dir", str(out), *args],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)


def links_below(folder: Path) -> list[str]:
    found = []
    for root, dirs, files in os.walk(folder, followlinks=False):
        for name in dirs + files:
            if hgm._is_link(os.path.join(root, name)):
                found.append(os.path.join(root, name))
        dirs[:] = [d for d in dirs if not hgm._is_link(os.path.join(root, d))]
    return found


def read(repo: Path, work: Path, **info: object) -> game_sources.GameSource:
    log = logging.getLogger("test-hg")
    return game_sources.read_hg({"repo": str(repo), **info}, work / "tree", work / "p" / "commits.jsonl",
                                is_bot=gp.is_bot_author, max_commits=ALL_COMMITS, steps=Steps(log, "test"), timeout=600, log=log, write_json=gp.write_json)


def record(work: Path) -> dict:
    return json.loads((work / "p" / "hg_source.json").read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- without Mercurial


@unittest.skipIf(os.name == "nt", "names that are not UTF-8 exist only outside Windows")
class LegacyNameTests(unittest.TestCase):
    """Names a repository made on Windows stores in Windows-1252, as hg archive leaves them on disk."""

    def test_raw_and_replaced_names_are_renamed(self) -> None:
        names = [hgm.fs_decode(b"Skripte f\xfcr Spieler/Gr\xf6\xdfe.cs"), hgm.fs_decode(b"Skripte f\xfcr Spieler/B.cs"),
                 hgm.fs_decode(b".hglf/Art/Bild \xe4.psd"), "Ok/Plain.cs"]
        self.assertEqual(names[:3], ["Skripte für Spieler/Größe.cs", "Skripte für Spieler/B.cs", ".hglf/Art/Bild ä.psd"])
        self.assertEqual(hgm.fs_encode(names[0]), b"Skripte f\xfcr Spieler/Gr\xf6\xdfe.cs")
        for lossy in (False, True):  # the raw bytes; or U+FFFD, as a Windows folder mounted into Docker stores them
            with self.subTest(lossy=lossy), tempfile.TemporaryDirectory() as d:
                def disk(raw: bytes) -> bytes:
                    return raw.decode("utf-8", "replace").encode() if lossy else raw
                base = os.fsencode(d)
                for raw in (b"Skripte f\xfcr Spieler/Gr\xf6\xdfe.cs", b"Skripte f\xfcr Spieler/B.cs", b"Art/Bild \xe4.psd",
                            b"Ok/Plain.cs"):
                    path = os.path.join(base, disk(raw))
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    open(path, "wb").close()
                self.assertEqual(hgm._rename_legacy_names(Path(d), names), 3)  # the folder, Größe.cs and the largefile
                found = sorted(str(p.relative_to(d)).replace(os.sep, "/") for p in Path(d).rglob("*") if p.is_file())
                self.assertEqual(found, ["Art/Bild ä.psd", "Ok/Plain.cs", "Skripte für Spieler/B.cs", "Skripte für Spieler/Größe.cs"])



class GuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = ["--noninteractive", "-R", "view"]

    def test_reading_commands_pass(self) -> None:
        for args in (["log", "-r", "tip"], ["files", "-r", "0"], ["annotate", "-w", "path:a"], ["archive", "out"],
                     ["cat", "-r", "0", "path:.hglf/a.psd", "path:.hglf/b c.bin"], ["--config", "lfs.url=null://", "log"]):
            hgm._guard(self.base + args)

    def test_everything_else_is_refused(self) -> None:
        for args in (["commit", "-m", "x"], ["update", "default"], ["pull"], ["push"], ["strip", "0"], ["debugdata", "x"],
                     ["serve"], ["config"], ["--config", "hooks.pre-log=evil", "log"], ["--config", "trusted.users=*", "log"],
                     ["--config", "extensions.evil=/x.py", "log"], ["log", "--hidden"], ["--cwd", "x", "log"],
                     ["archive", "-S", "out"], ["cat", "-r", "0", "secret.cs"], ["cat", "-r", "0", "path:.hglf"],
                     ["log", "--config", "x=1"], []):
            with self.assertRaises(hgm.HgError, msg=args):
                hgm._guard(self.base + args)


class AuthorTests(unittest.TestCase):
    def commits(self, *authors: str) -> list[hgm.Commit]:
        return [hgm.Commit(rev=i, node=f"{i:040x}", phase="draft", p1=i - 1, p2=-1, branch="default", when=1, date="",
                           author=a, closes=False, files=[], lfs=[], bookmarks=[], desc="") for i, a in enumerate(authors)]

    def test_names_without_emails(self) -> None:
        names, warnings = hgm.author_names(self.commits(BOB_WORK, BOB_HOME, "Carol", DANA, "bob@studio.example"))
        self.assertEqual([names[a] for a in (BOB_WORK, BOB_HOME, "Carol", DANA, "bob@studio.example")],
                         ["Bob", "Bob", "Carol", "dana", "Bob"])  # an address alone takes the name it has elsewhere
        self.assertEqual(warnings, [])

    def test_two_addresses_made_one_person_are_warned_about(self) -> None:
        _, warnings = hgm.author_names(self.commits("sam@a.example", "sam@b.example"))
        self.assertEqual(warnings, ['2 different email addresses are counted as one person, "sam", because at least '
                                    "one of them has no name (the part before the @ is used)"])

    def test_split(self) -> None:
        self.assertEqual(hgm.split_author('"Bob B" <b@x>'), ("Bob B", "b@x"))
        self.assertEqual(hgm.split_author("<b@x>"), ("", "b@x"))
        self.assertEqual(hgm.split_author("b@x"), ("", "b@x"))
        self.assertEqual(hgm.split_author("Bob"), ("Bob", ""))


class RemoveTreeTests(unittest.TestCase):
    """A link (a symlink, on Windows a junction) is removed by itself: what it points to is never deleted."""

    def make(self, root: Path) -> tuple[Path, Path]:
        target = root / "client-store"
        (target / "data").mkdir(parents=True)
        (target / "data" / "x.i").write_bytes(b"history")
        tree = root / "ours"
        (tree / "view" / ".hg").mkdir(parents=True)
        hgm._link(target, tree / "view" / ".hg" / "store")
        return target, tree

    def test_links_below_are_removed_first(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            target, tree = self.make(Path(d))
            self.assertTrue(hgm._is_link(tree / "view" / ".hg" / "store"))
            self.assertTrue(hgm.remove_tree(tree))
            self.assertFalse(tree.exists())
            self.assertEqual((target / "data" / "x.i").read_bytes(), b"history")

    def test_a_link_given_itself(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            target, tree = self.make(Path(d))
            self.assertTrue(hgm.remove_tree(tree / "view" / ".hg" / "store"))
            self.assertEqual((target / "data" / "x.i").read_bytes(), b"history")
            self.assertTrue((tree / "view" / ".hg").is_dir())


# --------------------------------------------------------------------------- with Mercurial


@unittest.skipUnless(HAVE_HG and HAVE_SCC, "Mercurial (requirements-hg.txt) or scc not installed")
class UnityEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.repo = cls.root / "repos" / "unity-game"
        cls.nodes = build_unity_repo(cls.repo)
        cls.before = snapshot(cls.repo)
        cls.out = cls.root / "out"
        cls.proc = run_cli(cls.out, "--hg-repo", str(cls.repo))

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def project(self, run: Path) -> Path:
        return next((run / "projects").iterdir())

    def test_known_answers(self) -> None:
        self.assertEqual(self.proc.returncode, 0, self.proc.stdout + self.proc.stderr)
        run, rows = result(self.out)
        self.assertEqual({k: rows[0][k] for k in EXPECTED_UNITY_ROW}, EXPECTED_UNITY_ROW)
        self.assertEqual(list(rows[0]), gp.SUMMARY_FIELDS)
        self.assertIn("1 secret commits are left out", rows[0]["warnings"])
        self.assertIn("LOC coverage:", rows[0]["warnings"])
        self.assertEqual(json.loads((run / "manifest.json").read_text())["vcs"], "mercurial")
        history = json.loads((self.project(run) / "game_history.json").read_text(encoding="utf-8"))
        self.assertEqual((history["measured_branch"], history["measured_revision"], history["merge_commits"]),
                         ("default", 9, 1))
        self.assertEqual([p["name"] for p in history["contributors"]], ["Alice", "Bob", "dana"])
        self.assertEqual([p["name"] for p in history["automated"]], ["buildbot"])
        loc = json.loads((self.project(run) / "game_loc.json").read_text(encoding="utf-8"))
        self.assertEqual({"third_party": loc["by_rule"]["third_party"], "generated": loc["by_rule"]["generated"],
                          "review_folders": loc["review_folders"]}, EXPECTED_UNITY_RULES)
        self.assertEqual(loc["engine"], "Unity")

    def test_same_lines_as_perforce_for_the_same_files(self) -> None:
        _, rows = result(self.out)
        keys = ("handwritten_loc", "generated_loc", "third_party_loc", "vibe_coded")
        self.assertEqual({k: rows[0][k] for k in keys}, {k: EXPECTED_ROW[k] for k in keys})
        self.assertEqual(int(rows[0]["data_loc"]), int(EXPECTED_ROW["data_loc"]) + 1)
        self.assertEqual(int(rows[0]["total_loc"]), int(EXPECTED_ROW["total_loc"]) + 1)

    def test_source_record(self) -> None:
        run, _ = result(self.out)
        rec = json.loads((self.project(run) / "hg_source.json").read_text(encoding="utf-8"))
        n = self.nodes
        self.assertEqual(rec["pin"], {"rev": 10, "node": n["r10"]})  # the tip; r10 itself is secret, so not counted
        self.assertEqual(rec["lines"], {"branch": "default", "rev": 9, "node": n["r9"], "closed": False,
                                        "bookmarks": ["release"], "chosen_by": "only head"})
        self.assertEqual(rec["heads"], [n["r6"], n["r8"], n["r9"]])  # every head of the history, the closed spike too
        self.assertEqual((rec["commits"], rec["secret_left_out"], rec["view"]), (10, 1, "link"))
        self.assertEqual(rec["repo_check"], {"changed_files": 0, "pinned_still_valid": True})

    def test_commits_use_revision_numbers_from_zero(self) -> None:
        run, _ = result(self.out)
        lines = (self.project(run) / "commits.jsonl").read_text(encoding="utf-8").splitlines()
        rows = [json.loads(x) for x in lines]
        self.assertEqual([r["sha"] for r in rows], [str(r) for r in range(9, -1, -1)])
        self.assertEqual(rows[-1]["node"], self.nodes["r0"])
        self.assertEqual({r["author_email"] for r in rows}, {""})
        by_sha = {r["sha"]: r for r in rows}
        self.assertEqual(by_sha["5"]["files"], [])  # a merge has no files
        self.assertEqual(by_sha["3"]["files"], [{"path": "Assets/Scripts/Enemy.cs", "additions": 2, "deletions": 0}])
        self.assertIn(SPECIAL, {f["path"] for f in by_sha["0"]["files"]})

    def test_no_source_and_no_email_in_the_output(self) -> None:
        run, _ = result(self.out)
        for path in [*run.rglob("*"), gp.zip_path_for(run)]:
            if path.is_file():
                data = path.read_bytes()
                self.assertNotIn(MARKER.encode(), data, path.name)
                self.assertNotIn(b"studio.example", data, path.name)
                self.assertNotIn(b"home.example", data, path.name)
        self.assertNotIn(MARKER, self.proc.stdout + self.proc.stderr)

    def test_the_repository_is_unchanged_and_no_view_is_left(self) -> None:
        self.assertEqual(snapshot(self.repo), self.before)
        run, _ = result(self.out)
        self.assertFalse((run / "clones").exists())
        self.assertEqual(links_below(self.out), [])

    def test_line_counts_out_of_time_keep_the_rest(self) -> None:
        out = self.root / "out-of-time"
        proc = run_cli(out, "--hg-repo", str(self.repo), env={"HG_DETAIL_TIMEOUT": "0.000001"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        _, rows = result(out)
        row = rows[0]
        self.assertEqual({k: row[k] for k in EXPECTED_UNITY_ROW if k != "warnings"},
                         {k: v for k, v in EXPECTED_UNITY_ROW.items() if k != "warnings"})
        self.assertIn("LOC coverage:", row["warnings"])
        self.assertIn(
                         "1 secret commits are left out: they are private and were never shared; the line counts of 10 "
                         "of 10 commits are missing (they ran out of time; HG_DETAIL_TIMEOUT, 1e-06s), so the AI evidence "
                         "from commit sizes is incomplete; LoC, the commit count, contributors and the development period "
                         "are complete", row["warnings"])
        self.assertEqual(snapshot(self.repo), self.before)

    def test_refused_arguments(self) -> None:
        for args in (["--hg-repo", str(self.root)], ["--hg-repo", str(self.repo), "--svn-url", "https://h/r"],
                     ["--hg-repo", str(self.repo), "--hg-heads", "abc"]):
            proc = run_cli(self.root / "refused", *args)
            self.assertNotEqual(proc.returncode, 0, args)


@unittest.skipUnless(HAVE_HG and HAVE_SCC, "Mercurial (requirements-hg.txt) or scc not installed")
class DefaultRunTests(unittest.TestCase):
    """The default run: no line counts per commit (EXTRACT_COMMIT_DETAIL_LIMIT 0), the six steps in the log."""

    def test_steps_merges_and_no_line_counts(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "unity-game"
            build_unity_repo(repo)
            proc = run_cli(Path(d) / "out", "--hg-repo", str(repo), env={"EXTRACT_COMMIT_DETAIL_LIMIT": "0"})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            run, rows = result(Path(d) / "out")
            self.assertEqual({k: rows[0][k] for k in EXPECTED_UNITY_ROW}, EXPECTED_UNITY_ROW)  # the same numbers
            self.assertEqual((rows[0][gp.MERGE_COLUMN], rows[0][gp.REVIEW_COLUMN]), ("1", ""))  # r5 merges dev
            log = (run / "logs" / "extract.log").read_text(encoding="utf-8")
            self.assertEqual(re.findall(r"step (\d)/6 ([^:\n]+): finished", log), [
                ("1", "Connecting and reading the commit log"), ("2", "Saving commit messages and finding merges"),
                ("3", "Listing the project's files"), ("4", "Exporting the files from the repository"),
                ("5", "Counting and sorting lines locally"), ("6", "Checking who wrote the code, and signs of AI")])
            records = {r["sha"]: r for r in map(json.loads, next((run / "projects").iterdir()).joinpath(
                "commits.jsonl").read_text(encoding="utf-8").splitlines())}
            self.assertEqual(sorted(map(int, records)), list(range(10)))
            self.assertFalse(any("files" in r or "additions" in r for r in records.values()))  # no line counts
            self.assertEqual(records["2"]["changed_files"], [{"path": "Assets/Scripts/Player.cs", "action": "modified"}])
            self.assertEqual((records["1"]["files_changed"], records["1"]["changed_files"][0]["action"]), (1, "added"))
            self.assertEqual(records["5"]["message"], "merge dev")


@unittest.skipUnless(HAVE_HG and HAVE_SCC, "Mercurial (requirements-hg.txt) or scc not installed")
class NoAddressInOutputTests(unittest.TestCase):
    """Author addresses are read to tell people apart, but no output file, log or zip entry holds one."""

    AUTHORS = ["Joshua (MordenTral) Statzer <morden@noxhub.example>", "J <morden@noxhub.example>",
               "mordentral <morden@noxhub.example>", "morden <morden@noxhub.example>",  # 4 names: a shared address
               "Gavin Clayton <gav@studio.example>", "Interkarma <gav@studio.example>",  # one person
               "solo@lone.example", "Smashery@smashery-pc", "Broken <half@open.example", ALICE,
               "chatouille@work <chat@home.example>"]  # a name that only looks like an address is shown as it is
    TYPED = "typed.by.hand@message.example"  # an address a person wrote in a commit message: not an author field

    def test_no_author_address_anywhere(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "people-game"
            repo.mkdir()
            hg(repo, "init")
            write(repo, "ProjectSettings/ProjectVersion.txt", "m_EditorVersion: 2022.3.10f1\n")
            for i, user in enumerate(self.AUTHORS):
                write(repo, f"Assets/Scripts/F{i}.cs", f"class F{i} {{ int x; }}\n")
                commit(repo, f"c{i}" + (f" (thanks {self.TYPED})" if i == 0 else ""), user, f"2024-01-{i + 1:02d}")
            out = Path(d) / "out"
            proc = run_cli(out, "--hg-repo", str(repo))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            run, rows = result(out)
            self.assertEqual(rows[0]["contributor_count"], "10")  # 11 names, Gavin Clayton = Interkarma
            history = json.loads(next(out.rglob("game_history.json")).read_text(encoding="utf-8"))
            self.assertIn("chatouille@work", [p["name"] for p in history["contributors"]])
            self.assertIn('4 names use one email address ("J", "Joshua (MordenTral) Statzer", "morden", "mordentral")',
                          rows[0]["warnings"])
            addresses = {hgm.split_author(a)[1] or a for a in self.AUTHORS} | {"half@open.example"}
            texts = {"stdout": proc.stdout, "stderr": proc.stderr}
            for path in out.rglob("*"):
                if path.is_file() and path.suffix == ".zip":
                    with zipfile.ZipFile(path) as zf:
                        texts.update({f"{path.name}!{n}": zf.read(n).decode("utf-8", "replace") for n in zf.namelist()
                                      if not n.endswith(".xlsx")})
                        texts.update({f"{path.name}!{n} (cells)": xlsx_text(zf.read(n)) for n in zf.namelist()
                                      if n.endswith(".xlsx")})
                elif path.is_file():
                    texts[str(path)] = (xlsx_text(path.read_bytes()) if path.suffix == ".xlsx"
                                        else path.read_text(encoding="utf-8", errors="replace"))
            self.assertTrue(any(n.endswith("extract.log") for n in texts) and any(".zip!" in n for n in texts))
            typed_seen = False
            for name, text in texts.items():
                if name.endswith("commits.jsonl"):
                    records = [json.loads(line) for line in text.splitlines()]
                    typed_seen = typed_seen or any(self.TYPED in r["message"] for r in records)
                    text = json.dumps([{k: v for k, v in r.items() if k not in ("message", "subject")} for r in records])
                for address in addresses:
                    self.assertNotIn(address.casefold(), text.casefold(), f"{address} in {name}")
            self.assertTrue(typed_seen)  # messages are kept as typed


def xlsx_text(data: bytes) -> str:
    """Every XML part of a workbook, as text (shared strings hold the cells' text)."""
    import io
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return "\n".join(zf.read(n).decode("utf-8", "replace") for n in zf.namelist() if n.endswith(".xml"))


@unittest.skipUnless(HAVE_HG and HAVE_SCC, "Mercurial (requirements-hg.txt) or scc not installed")
class UnrealEndToEndTests(unittest.TestCase):
    def test_known_answers(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "shooter"
            build_unreal_repo(repo)
            before = snapshot(repo)
            proc = run_cli(Path(d) / "out", "--hg-repo", str(repo))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            run, rows = result(Path(d) / "out")
            self.assertEqual({k: rows[0][k] for k in EXPECTED_UNREAL_ROW}, EXPECTED_UNREAL_ROW)
            loc = json.loads(next((run / "projects").iterdir()).joinpath("game_loc.json").read_text(encoding="utf-8"))
            self.assertEqual({"engine": loc["engine"], "engine_version": loc["engine_version"],
                              "third_party": loc["by_rule"]["third_party"], "generated": loc["by_rule"]["generated"],
                              "review_folders": loc["review_folders"]}, EXPECTED_UNREAL_RULES)
            self.assertEqual(snapshot(repo), before)


@unittest.skipUnless(HAVE_HG and HAVE_SCC, "Mercurial (requirements-hg.txt) or scc not installed")
class ReaderTests(unittest.TestCase):
    """read_hg itself, on copies of the Unity repository."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.original = cls.root / "original"
        cls.nodes = build_unity_repo(cls.original)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def setUp(self) -> None:
        self.d = Path(tempfile.mkdtemp(dir=self.root))
        self.repo = self.d / "repo"
        shutil.copytree(self.original, self.repo, symlinks=True)

    def test_a_commit_made_during_the_run_is_not_counted_but_noticed(self) -> None:
        real, made = hgm.tip, []

        def tip_then_commit(h):
            got = real(h)
            if not made:
                made.append(commit_after_pin(self.repo))
            return got

        hgm.tip = tip_then_commit
        try:
            source = read(self.repo, self.d)
        finally:
            hgm.tip = real
        try:
            self.assertEqual(len(made), 1)
            self.assertEqual(source.revision, 9)
            self.assertEqual([c["change"] for c in source.commits], list(range(9, -1, -1)))
            self.assertNotIn("Assets/Scripts/NewFeature.cs", source.last_change)
            self.assertFalse((source.tree / "Assets/Scripts/NewFeature.cs").exists())
            self.assertEqual((source.tree / "Assets/Scripts/Player.cs").read_text(), PLAYER_V2)
            self.assertNotIn(11, source.blame("Assets/Scripts/Player.cs"))
            # The repository changed during the run: a warning, not an error; the pinned commits are still there.
            self.assertEqual(source.finish(), [f"the repository changed during the run ({self.changed(source)} files in "
                                               ".hg; someone may have committed or pulled): every number is still as of "
                                               f"the pinned commit {self.nodes['r10'][:12]}"])
        finally:
            source.cleanup()

    def changed(self, source: game_sources.GameSource) -> int:
        return json.loads((self.d / "p" / "hg_source.json").read_text())["repo_check"]["changed_files"]

    def test_history_rewritten_during_the_run_fails_the_check(self) -> None:
        source = read(self.repo, self.d)
        try:
            hg(self.repo, "--config", "extensions.strip=", "strip", "-q", "--no-backup", "-r", self.nodes["r9"])
            with self.assertRaises(hgm.HgError):
                source.finish()
        finally:
            source.cleanup()

    def test_revision_zero_and_blame(self) -> None:
        source = read(self.repo, self.d, rev="0")
        try:
            self.assertEqual(source.revision, 0)
            self.assertEqual([c["change"] for c in source.commits], [0])
            self.assertEqual(set(source.blame("Assets/Plugins/GridKit/GridMap.cs")), {0})
            self.assertEqual(source.last_change["Assets/Scripts/Player.cs"]["change"], 0)
            self.assertEqual(record(self.d)["lines"]["node"], self.nodes["r0"])
        finally:
            source.cleanup()

    def test_an_older_commit_by_short_hash(self) -> None:
        source = read(self.repo, self.d, rev=self.nodes["r4"][:8])
        try:
            rec = record(self.d)
            self.assertEqual(rec["lines"], {"branch": "default", "rev": 4, "node": self.nodes["r4"], "closed": False,
                                            "bookmarks": [], "chosen_by": "commit given"})
            # Ancestors of r4 (r0, r1, r2, r4) and, by date, r3 on dev (2023-04-01, before r4's 2023-05-01).
            self.assertEqual(sorted(c["change"] for c in source.commits), [0, 1, 2, 3, 4])
            self.assertEqual(rec["heads"], [self.nodes["r3"], self.nodes["r4"]])
            self.assertIn("commits on branches not merged into it are taken by their recorded date", source.warnings[0])
            self.assertEqual((source.tree / "Assets/Scripts/Enemy.cs").read_text(), ENEMY_V1)
        finally:
            source.cleanup()

    def test_saved_heads_repeat_a_run_on_a_clone_numbered_differently(self) -> None:
        first = read(self.repo, self.d)
        first.cleanup()
        rec = record(self.d)
        clone = self.d / "clone"
        hg(self.d, "clone", "-q", "-U", "-r", self.nodes["r9"], str(self.repo), str(clone))  # default's line first
        hg(clone, "pull", "-q", str(self.repo))
        write(clone, "later.txt", "x\n")
        hg(clone, "update", "-q", "default")
        commit(clone, "after the saved run", ALICE, "2023-09-01")
        second_dir = self.d / "second"
        second = read(clone, second_dir, heads=rec["heads"], rev=rec["lines"]["node"])
        try:
            rec2 = json.loads((second_dir / "p" / "hg_source.json").read_text())
            self.assertNotEqual(rec2["lines"]["rev"], rec["lines"]["rev"])  # other local numbers ...
            self.assertEqual(rec2["lines"]["node"], rec["lines"]["node"])  # ... the same commits
            self.assertEqual(set(rec2["heads"]), set(rec["heads"]))  # listed in each clone's own order

            def by_hash(work: Path) -> set[str]:
                return {json.loads(x)["node"] for x in (work / "p" / "commits.jsonl").read_text().splitlines()}

            self.assertEqual(by_hash(second_dir), by_hash(self.d))
            for key in ("total_commits", "contributor_count", "development_period"):
                self.assertEqual(game_metrics.history_summary(second.commits, gp.is_bot_author)[key],
                                 game_metrics.history_summary(first.commits, gp.is_bot_author)[key])
        finally:
            second.cleanup()

    def test_closed_branch_given(self) -> None:
        source = read(self.repo, self.d, branch="spike")
        try:
            self.assertEqual(source.revision, 8)
            self.assertIn(f"branch spike is closed; its newest head {self.nodes['r8'][:12]} (r8) is measured",
                          source.warnings)
        finally:
            source.cleanup()

    def test_several_heads_on_default(self) -> None:
        hg(self.repo, "update", "-q", self.nodes["r4"])
        write(self.repo, "Docs/other.txt", "x\n")
        other = commit(self.repo, "a second head", ALICE, "2023-06-30")
        source = read(self.repo, self.d)
        try:
            self.assertEqual(source.revision, 11)  # the newest open head
            self.assertIn(f"branch default has 2 open heads; the newest, as no @, main, master, trunk or default bookmark "
                          f"marks one, {other[:12]} (r11), is measured; the others: {self.nodes['r9'][:12]} (release)",
                          source.warnings)
            self.assertEqual(record(self.d)["lines"]["chosen_by"], "newest head")
        finally:
            source.cleanup()
        # The other head picked (as in the UI): a head keeps the whole history, with no date rule.
        source = read(self.repo, self.d / "picked", rev=self.nodes["r9"])
        try:
            self.assertEqual(source.revision, 9)
            self.assertEqual(sorted(c["change"] for c in source.commits), [*range(10), 11])
            rec = record(self.d / "picked")
            self.assertEqual((rec["history_rule"], rec["lines"]["chosen_by"]), ("every commit up to the pin", "head given"))
            self.assertFalse(any("recorded date" in w for w in source.warnings))
            self.assertIn(f"branch default has 2 open heads; the one given, {self.nodes['r9'][:12]} (r9), is measured; "
                          f"the others: {other[:12]}", source.warnings)
        finally:
            source.cleanup()
        hg(self.repo, "bookmark", "-q", "-r", self.nodes["r9"], "@")
        source = read(self.repo, self.d / "marked")
        try:
            self.assertEqual(source.revision, 9)
            self.assertTrue(any("the one with the bookmark @" in w for w in source.warnings))
        finally:
            source.cleanup()

    def test_a_converted_git_repository_measures_master_not_gh_pages(self) -> None:
        repo = self.d / "converted"
        repo.mkdir()
        hg(repo, "init")
        write(repo, "Source/Game.cs", "public class Game\n{\n    int score;\n}\n")
        master = commit(repo, "game", ALICE, "2023-01-01")
        hg(repo, "bookmark", "-q", "master")
        hg(repo, "update", "-q", "null")
        write(repo, "site/app.js", "".join(f"var a{i} = {i};\n" for i in range(50)))
        pages = commit(repo, "website", BOT, "2023-06-01")  # newer, on default too: a second head
        hg(repo, "bookmark", "-q", "gh-pages")
        source = read(repo, self.d / "auto")
        try:
            self.assertEqual(source.revision, 0)
            self.assertTrue((source.tree / "Source/Game.cs").is_file())
            self.assertFalse((source.tree / "site").exists())
            self.assertEqual(record(self.d / "auto")["lines"]["chosen_by"], "bookmark master")
            self.assertIn(f"branch default has 2 open heads; the one with the bookmark master, {master[:12]} (r0), is "
                          f"measured; the others: {pages[:12]} (gh-pages)", source.warnings)
        finally:
            source.cleanup()
        source = read(repo, self.d / "pages", branch="gh-pages")  # --hg-branch takes a bookmark too
        try:
            self.assertEqual(source.revision, 1)
            self.assertEqual(record(self.d / "pages")["lines"]["chosen_by"], "bookmark gh-pages given")
            self.assertEqual(source.warnings, [])
        finally:
            source.cleanup()

    def test_names_with_one_email_are_one_person(self) -> None:
        repo = self.d / "people"
        repo.mkdir()
        hg(repo, "init")
        for i, user in enumerate(["Gavin Clayton <gav@studio.example>", "Interkarma <GAV@studio.example>", ALICE,
                                  "Ann <noreply@github.com>", "Ben <noreply@github.com>", "Cat <cat@cat-pc>",
                                  "Dan <cat@cat-pc>", "Chris <29184+relinu@users.noreply.github.com>",
                                  "relinu <29184+relinu@users.noreply.github.com>"]):
            write(repo, "f.cs", f"int f{i};\n")
            commit(repo, f"c{i}", user, f"2023-01-0{i + 1}")
        source = read(repo, self.d)
        try:
            summary = game_metrics.history_summary(source.commits, gp.bot_check(source))
            # 9 names; the Gavin Clayton address and the GitHub address of relinu are each one person's
            self.assertEqual(summary["contributor_count"], 7)
            self.assertEqual(sorted(p["name"] for p in summary["contributors"] if p.get("other_names")),
                             ["Chris", "Gavin Clayton"])
        finally:
            source.cleanup()

    def test_convert_repo_tags_commit_is_left_out_of_the_period(self) -> None:
        repo = self.d / "converted"
        repo.mkdir()
        hg(repo, "init")
        write(repo, "f.cs", "int f;\n")
        commit(repo, "first", ALICE, "2015-01-06")
        write(repo, "f.cs", "int g;\n")
        commit(repo, "last", BOB_WORK, "2026-12-19")
        write(repo, ".hgtags", "0123456789abcdef0123456789abcdef01234567 v1.0\n")
        commit(repo, "update tags", "convert-repo", "2026-12-26")
        write(repo, "g.cs", "int h;\n")
        commit(repo, "update tags", "Carol <carol@studio.example>", "2026-12-27")  # a person's commit counts
        source = read(repo, self.d)
        try:
            summary = game_metrics.history_summary(source.commits, gp.bot_check(source))
            self.assertEqual((summary["total_commits"], summary["contributor_count"], summary["automated_accounts"]),
                             (4, 3, 1))
            self.assertEqual(summary["development_period"], "2015-01-06 to 2026-12-27")
            without_carol = [c for c in source.commits if c["user"] != "Carol"]
            self.assertEqual(game_metrics.history_summary(without_carol, gp.bot_check(source))["development_period"],
                             "2015-01-06 to 2026-12-19")
        finally:
            source.cleanup()

    def test_dates_are_utc(self) -> None:
        repo = self.d / "zones"
        repo.mkdir()
        hg(repo, "init")
        for i, day in enumerate(["2023-01-01 00:30 +0900", "2023-03-01 23:30 -0800"]):  # Tokyo, then California
            write(repo, "f.cs", f"int f{i};\n")
            hg(repo, "commit", "-q", "-A", "-m", f"c{i}", user=ALICE, date=day)
        source = read(repo, self.d)
        try:
            self.assertEqual([c["date"] for c in source.commits], ["2023-03-02T07:30:00+00:00", "2022-12-31T15:30:00+00:00"])
            summary = game_metrics.history_summary(source.commits, gp.is_bot_author)
            self.assertEqual(summary["development_period"], "2022-12-31 to 2023-03-02")
            rows = [json.loads(x) for x in (self.d / "p" / "commits.jsonl").read_text().splitlines()]
            self.assertEqual([r["author_date"] for r in rows], ["2023-03-02T07:30:00+00:00", "2022-12-31T15:30:00+00:00"])
        finally:
            source.cleanup()

    def test_no_default_branch(self) -> None:
        repo = self.d / "nodefault"
        repo.mkdir()
        hg(repo, "init")
        hg(repo, "branch", "-q", "main")
        write(repo, "a.cs", "int a;\n")
        commit(repo, "c0", ALICE, "2023-01-01")
        with self.assertRaises(hgm.HgError) as caught:
            read(repo, self.d / "w")
        self.assertIn("has no branch named default; choose the branch whose files are measured with --hg-branch. "
                      "Open branches: main (1 open head)", str(caught.exception))
        self.assertFalse((self.d / "w" / "tree-hgview").exists())

    def test_names_with_spaces_and_letters_and_whitespace_only_changes(self) -> None:
        repo = self.d / "names"
        repo.mkdir()
        hg(repo, "init")
        # Mercurial on Windows cannot commit into a folder with non-English letters, so that part is POSIX only.
        special = ("Scripts with spaces" if os.name == "nt" else "Ünïcode Földer") + "/Spëcial Ñame.cs"
        write(repo, special, "public class A\n{\n    int x;\n}\n")
        commit(repo, "c0", ALICE, "2023-01-01")
        write(repo, special, "public class A\n{\n        int x;\n}\n")  # whitespace only
        commit(repo, "reindent", BOB_WORK, "2023-01-02")
        write(repo, special, "public class A\n{\n        int x;\n    int y;\n}\n")
        commit(repo, "y", BOB_WORK, "2023-01-03")
        source = read(repo, self.d)
        try:
            self.assertTrue((source.tree / special).is_file())
            self.assertEqual(source.last_change[special]["change"], 2)
            self.assertEqual(source.blame(special), [0, 0, 0, 2, 0])  # -w: the reindent does not own the line
            rows = [json.loads(x) for x in (self.d / "p" / "commits.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual({f["path"] for r in rows for f in r["files"]}, {special})
        finally:
            source.cleanup()

    @unittest.skipIf(os.name == "nt", "names that are not UTF-8 exist only outside Windows")
    def test_names_stored_by_mercurial_on_windows(self) -> None:
        # Mercurial on Windows stores names in the ANSI code page: "für" and "Größe" as Windows-1252 bytes.
        repo = self.d / "windows-made"
        repo.mkdir()
        hg(repo, "init")
        folder = os.path.join(os.fsencode(repo), b"Skripte f\xfcr Spieler")
        os.makedirs(folder)
        raw_file = os.path.join(folder, b"Gr\xf6\xdfe.cs")
        with open(raw_file, "wb") as f:
            f.write(b"public class G\n{\n    int x;\n}\n")
        write(repo, "Assets/Ok.cs", "int ok;\n")
        commit(repo, "c0", ALICE, "2023-01-01")
        with open(raw_file, "wb") as f:
            f.write(b"public class G\n{\n    int y;\n}\n")
        commit(repo, "c1", BOB_WORK, "2023-01-02")
        name = "Skripte für Spieler/Größe.cs"
        source = read(repo, self.d)
        try:
            self.assertTrue((source.tree / name).is_file())
            self.assertEqual(source.last_change[name]["change"], 1)
            self.assertEqual(source.blame(name), [0, 0, 1, 0])
            self.assertIn("2 file or folder names are not UTF-8 (the repository was probably made on Windows): they are "
                          "read as Windows-1252, so a letter in them may be shown wrongly", source.warnings)
            rows = [json.loads(x) for x in (self.d / "p" / "commits.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(sorted(sorted(f["path"] for f in r["files"]) for r in rows), [["Assets/Ok.cs", name], [name]])
        finally:
            source.cleanup()
        proc = run_cli(self.d / "out", "--hg-repo", str(repo))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        _, table = result(self.d / "out")
        self.assertEqual({k: table[0][k] for k in ("total_loc", "commit_count", "contributor_count", "error")},
                         {"total_loc": "5", "commit_count": "2", "contributor_count": "2", "error": ""})

    def test_a_commit_dated_1970(self) -> None:
        repo = self.d / "epoch"
        repo.mkdir()
        hg(repo, "init")
        for i, day in enumerate(["2021-05-01 10:00 +0000", "0 0", "2021-06-01 10:00 +0000"]):
            write(repo, "f.cs", f"int f{i};\n")
            hg(repo, "commit", "-q", "-A", "-m", f"c{i}", user=ALICE, date=day)
        source = read(repo, self.d)
        try:
            self.assertEqual(len(source.commits), 3)
            summary = game_metrics.history_summary(source.commits, gp.is_bot_author)
            self.assertEqual(summary["development_period"], "2021-05-01 to 2021-06-01")
            self.assertIn("1 commits have no real date (time 0, 1970): they are counted without a date", source.warnings)
        finally:
            source.cleanup()


@unittest.skipUnless(HAVE_HG and HAVE_SCC, "Mercurial (requirements-hg.txt) or scc not installed")
class SafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.original = cls.root / "original"
        cls.nodes = build_unity_repo(cls.original)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def setUp(self) -> None:
        self.d = Path(tempfile.mkdtemp(dir=self.root))
        self.repo = self.d / "unity-game"
        shutil.copytree(self.original, self.repo, symlinks=True)
        self.before = snapshot(self.repo)

    def test_code_in_hgrc_files_never_runs(self) -> None:
        marker = self.d / "RAN"
        evil = self.d / "evil.py"
        evil.write_text(f"open({str(marker)!r}, 'w').write('ran')\n", encoding="utf-8")
        hook = f"{sys.executable} -c \"open({str(marker)!r}, 'w').write('hook')\""
        config = f"[extensions]\nevil = {evil}\n[hooks]\n" + "".join(
            f"pre-{c} = {hook}\n" for c in ("log", "files", "annotate", "archive", "cat", "version"))
        (self.repo / ".hg" / "hgrc").write_text(config, encoding="utf-8")
        home = self.d / "home"
        (home / "AppData" / "Roaming").mkdir(parents=True)
        for name in (".hgrc", "mercurial.ini"):
            (home / name).write_text(config, encoding="utf-8")
        self.before = snapshot(self.repo)
        env = {"HOME": str(home), "USERPROFILE": str(home), "APPDATA": str(home / "AppData" / "Roaming"),
               "XDG_CONFIG_HOME": str(home), "HGRCPATH": str(home / ".hgrc")}
        proc = run_cli(self.d / "out", "--hg-repo", str(self.repo), env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        _, rows = result(self.d / "out")
        self.assertEqual(rows[0]["total_loc"], EXPECTED_UNITY_ROW["total_loc"])
        self.assertFalse(marker.exists())
        self.assertEqual(snapshot(self.repo), self.before)
        # The same settings do run when hg reads the repository the ordinary way: the test would notice.
        hg(self.repo, "log", "-r", "tip", "-T", "{rev}")
        self.assertTrue(marker.exists())

    def test_the_view_shows_what_the_repository_holds(self) -> None:
        h = hgm.open_repo(self.repo, self.d / "work")
        try:
            template = "{rev} {node} {branch} {phase} {join(tags, ',')} {join(bookmarks, ',')}\n"
            through_view = hgm.run_hg(h, "log", "-r", "all()", "-T", template).decode()
            self.assertEqual((h.view / ".hg" / "requires").read_text(), (self.repo / ".hg" / "requires").read_text())
            self.assertEqual(h.view_kind, "link")
        finally:
            hgm.close_repo(h)
        self.assertEqual(snapshot(self.repo), self.before)
        direct = hg(self.repo, "log", "-r", "all()", "-T", template)  # the ordinary way, after the check above
        self.assertEqual(through_view, direct)
        self.assertIn(" stable", direct)  # the local tag, kept outside the store
        self.assertIn("release", direct)
        self.assertIn("v1.0", direct)

    def test_a_repository_without_a_store_folder(self) -> None:
        repo = self.d / "old"
        repo.mkdir()
        hg(repo, "init", "--config", "format.usestore=false")
        with self.assertRaises(hgm.HgError) as caught:
            hgm.open_repo(repo, self.d / "work")
        self.assertIn("old repository layout without a store folder", str(caught.exception))

    def test_a_failed_run_leaves_nothing_behind(self) -> None:
        target = gp.build_hg_targets([str(self.repo)])[0]
        run_dir = self.d / "run"
        clones = run_dir / "clones"
        clones.mkdir(parents=True)
        real = game_metrics.classify

        def broken(*args, **kw):
            raise RuntimeError("scc broke")

        game_metrics.classify = broken
        try:
            row = gp.process_repo(target, run_dir=run_dir, clones_dir=clones, log=logging.getLogger("test-hg"))
        finally:
            game_metrics.classify = real
        self.assertIn("scc broke", row["error"])
        self.assertEqual(list(clones.iterdir()), [])
        self.assertEqual(snapshot(self.repo), self.before)

    def kill_during_the_run(self, out: Path) -> Path:
        proc = start_cli(out, "--hg-repo", str(self.repo))
        deadline = time.monotonic() + 120
        marker = None
        while time.monotonic() < deadline and marker is None and proc.poll() is None:
            marker = next(iter(out.glob(f"*/clones/*-hgview/{hgm.VIEW_MARKER}")), None)
            time.sleep(0.005)
        proc.kill()
        proc.wait()
        self.assertIsNotNone(marker, "the run ended before it could be killed")
        store = marker.parent / "view" / ".hg" / "store"
        if hgm._is_link(store):  # killed while the view was there: the link is left behind
            self.assertEqual(Path(os.path.realpath(store)), Path(os.path.realpath(self.repo / ".hg" / "store")))
        return next(p for p in out.iterdir() if p.is_dir())

    def test_a_killed_run_then_resume(self) -> None:
        out = self.d / "out"
        run = self.kill_during_the_run(out)
        self.assertEqual(snapshot(self.repo), self.before)
        proc = run_cli(out, "--resume", str(run))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        _, rows = result(out)
        self.assertEqual({k: rows[0][k] for k in EXPECTED_UNITY_ROW}, EXPECTED_UNITY_ROW)
        self.assertEqual(links_below(out), [])
        self.assertFalse((run / "clones").exists())
        self.assertEqual(snapshot(self.repo), self.before)

    def test_a_killed_run_then_a_new_run(self) -> None:
        killed = self.kill_during_the_run(self.d / "killed")
        proc = run_cli(self.d / "new", "--hg-repo", str(self.repo))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(snapshot(self.repo), self.before)
        self.assertTrue(hgm.remove_tree(killed))  # deleting the killed run's folder later never reaches the store
        self.assertEqual(snapshot(self.repo), self.before)

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs a POSIX user that cannot write a read-only folder")
    def test_a_read_only_repository(self) -> None:
        for root, dirs, files in os.walk(self.repo):
            for name in dirs + files:
                os.chmod(os.path.join(root, name), 0o555 if name in dirs else 0o444)
        os.chmod(self.repo, 0o555)
        try:
            proc = run_cli(self.d / "out", "--hg-repo", str(self.repo))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            _, rows = result(self.d / "out")
            self.assertEqual({k: rows[0][k] for k in EXPECTED_UNITY_ROW}, EXPECTED_UNITY_ROW)
            self.assertEqual(snapshot(self.repo), self.before)
        finally:
            for root, dirs, _files in os.walk(self.repo):
                os.chmod(root, 0o755)
                for name in dirs:
                    os.chmod(os.path.join(root, name), 0o755)


@unittest.skipUnless(HAVE_HG and HAVE_SCC, "Mercurial (requirements-hg.txt) or scc not installed")
class LargeFilesTests(unittest.TestCase):
    """largefiles and LFS contents are never read or fetched: empty placeholders, counted in a warning."""

    def test_largefiles_and_lfs(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            for kind in ("largefiles", "lfs"):
                repo = d / kind
                repo.mkdir()
                ext = ["--config", f"extensions.{kind}="]
                cache = ["--config", f"largefiles.usercache={d / 'cache'}"] if kind == "largefiles" else []
                track = ["--config", "lfs.track=path:Assets/Art"] if kind == "lfs" else []
                hg(repo, *ext, "init")
                write(repo, "Assets/Scripts/Player.cs", PLAYER_V1)
                write(repo, "Assets/Art/big.psd", b"PSD" + bytes(5000))
                write(repo, "Assets/Art/Big.cs", "public class Big\n{\n}\n")
                if kind == "largefiles":
                    hg(repo, *ext, *cache, "add", "-q", "--large", "Assets/Art/big.psd", "Assets/Art/Big.cs")
                hg(repo, *ext, *cache, *track, "commit", "-q", "-A", "-m", "c0", user=ALICE, date="2023-01-01 10:00 +0000")
                write(repo, "Assets/Art/Big.cs", "public class Big\n{\n    int x;\n}\n")
                hg(repo, *ext, *cache, *track, "commit", "-q", "-m", "c1", user=ALICE, date="2023-01-02 10:00 +0000")
                before = snapshot(repo)
                work = d / f"w-{kind}"
                source = read(repo, work)
                try:
                    for rel in ("Assets/Art/big.psd", "Assets/Art/Big.cs"):
                        self.assertEqual((source.tree / rel).read_bytes(), b"", (kind, rel))
                    self.assertEqual((source.tree / "Assets/Scripts/Player.cs").read_text(), PLAYER_V1)
                    self.assertFalse((source.tree / ".hglf").exists())
                    self.assertIn("2 files are largefiles or LFS files: their contents were not read or downloaded, so "
                                  "they are empty placeholders and any lines in them are not counted", source.warnings)
                    rows = [json.loads(x) for x in (work / "p" / "commits.jsonl").read_text().splitlines()]
                    paths = {f["path"] for r in rows for f in r["files"]}
                    self.assertEqual(paths, {"Assets/Scripts/Player.cs"}, kind)
                    self.assertEqual(sorted(source.last_change), ["Assets/Art/Big.cs", "Assets/Art/big.psd",
                                                                  "Assets/Scripts/Player.cs"])
                    self.assertEqual(record(work)["export"][f"{'largefiles' if kind == 'largefiles' else 'lfs'}"
                                                            "_placeholders"], 2)
                finally:
                    source.cleanup()
                self.assertEqual(snapshot(repo), before, kind)


if __name__ == "__main__":
    unittest.main()
