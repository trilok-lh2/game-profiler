#!/usr/bin/env python3
"""The Mercurial mode of the browser UI: building the command, the head preview and its confirmation, and one full
run through the real HTTP UI. The repository tests are skipped when Mercurial (requirements-hg.txt) or scc is not
installed; ``test.Dockerfile`` has both."""
from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

import game_ui as ui
from tests import test_hg_metrics as t

NODE_A, NODE_B = "a" * 40, "b" * 40


def form(**values: str) -> dict[str, list[str]]:
    return {k: [v] for k, v in values.items()}


class CommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        for name in ("game", "tools"):
            (self.root / name / ".hg").mkdir(parents=True)
        (self.root / "plain").mkdir()
        ui._HG_PREVIEWED.clear()
        self.have = mock.patch.object(ui.hg_metrics, "hg_available", return_value=True)
        self.have.start()

    def tearDown(self) -> None:
        self.have.stop()
        ui._HG_PREVIEWED.clear()
        self._tmp.cleanup()

    def folder(self, name: str) -> str:
        return str((self.root / name).resolve())

    def seen(self, name: str, node: str, branch: str = "", rev: str = "", heads: str = "") -> None:
        ui._HG_PREVIEWED[(self.folder(name), branch, rev, heads)] = node

    def build(self, resume: bool = False, **values: str) -> tuple[str, list[str]]:
        command = ["profiler"]
        error = ui.hg_add_to_command(form(**values), command, resume=resume, repos_dir=str(self.root))
        return error, command[1:]

    def test_command(self) -> None:
        self.seen("game", NODE_A, branch="main")
        self.seen("tools", NODE_B, branch="trunk", rev="", heads=f"{NODE_A},{NODE_B}")
        error, command = self.build(hg_repos="game\ntools/\n", hg_branch="main\ntools=trunk",
                                    hg_heads=f"tools={NODE_A} {NODE_B.upper()}")
        self.assertEqual(error, "")
        game, tools = self.folder("game"), self.folder("tools")
        self.assertEqual(command, ["--hg-repo", game, "--hg-branch", f"{game}=main",
                                   "--hg-repo", tools, "--hg-branch", f"{tools}=trunk",
                                   "--hg-heads", f"{tools}={NODE_A},{NODE_B}"])
        self.assertEqual(self.build(resume=True), ("", []))  # the targets come from the run's repos.json

    def test_a_picked_head_is_measured_without_the_branch(self) -> None:
        error, command = self.build(hg_repos="game", hg_branch="default", hg_picks=f"game={NODE_B}")
        self.assertEqual(error, "")
        self.assertEqual(command, ["--hg-repo", self.folder("game"), "--hg-rev", f"{self.folder('game')}={NODE_B}"])

    def test_the_heads_must_be_shown_and_a_newest_head_confirmed(self) -> None:
        self.assertIn("press Show heads first", self.build(hg_repos="game")[0])
        self.seen("game", "")  # the preview chose the newest head: not confirmed yet
        self.assertIn("chosen only for being the newest", self.build(hg_repos="game")[0])
        self.assertEqual(self.build(hg_repos="game", hg_picks=f"game={NODE_A}")[0], "")  # confirming = picking it
        self.seen("game", NODE_A)
        self.assertEqual(self.build(hg_repos="game")[0], "")

    def test_refused_input(self) -> None:
        for values in (dict(), dict(hg_repos="../outside"), dict(hg_repos="plain"), dict(hg_repos="nowhere"),
                       dict(hg_repos="game\ntools", hg_rev="5"), dict(hg_repos="game", hg_heads="abc123"),
                       dict(hg_repos="game", hg_branch="other=x"), dict(hg_repos="game", hg_picks="game=12ab")):
            self.assertNotEqual(self.build(**values)[0], "", values)
        with mock.patch.object(ui.hg_metrics, "hg_available", return_value=False):
            self.assertIn("Mercurial is missing", self.build(hg_repos="game")[0])
        self.assertIn("Repositories folder not found", ui.hg_add_to_command(
            form(hg_repos="game"), [], resume=False, repos_dir=str(self.root / "none")))

    def test_settings_and_page(self) -> None:
        settings = ui.extract_form_settings(form(mode="hg", hg_repos="game", hg_branch="main", hg_picks=f"game={NODE_A}"))
        self.assertEqual({k: settings[k] for k in ui.HG_SETTINGS},
                         {"hg_repos": "game", "hg_branch": "main", "hg_rev": "", "hg_heads": "", "hg_picks": f"game={NODE_A}"})
        html = ui.page()
        for part in ('value="hg"', 'id="hg-fields"', "Show heads", "window.hgValidate", "/preview/hg"):
            self.assertIn(part, html)
        self.assertNotIn("__HG_", html)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def build_two_heads_repo(repo: Path) -> tuple[str, str]:
    """Two open heads on default and no bookmark: the game (r0) and a newer website (r1, the newest)."""
    repo.mkdir(parents=True)
    t.hg(repo, "init")
    t.write(repo, "Source/Game.cs", "public class Game\n{\n    int score;\n}\n")
    game = t.commit(repo, "game", t.ALICE, "2023-01-01")
    t.hg(repo, "update", "-q", "null")
    t.write(repo, "site/app.js", "".join(f"var a{i} = {i};\n" for i in range(50)))
    site = t.commit(repo, "website", t.BOT, "2023-06-01")
    return game, site


@unittest.skipUnless(t.HAVE_HG and t.HAVE_SCC, "Mercurial (requirements-hg.txt) or scc not installed")
class UiWithRepositoriesTests(unittest.TestCase):
    """The real UI server, driven over HTTP as the page does, on a repositories folder with the Unity game and a
    repository whose newest head is not the game."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.repos = cls.root / "hg-repos"
        cls.nodes = t.build_unity_repo(cls.repos / "unity-game")
        cls.game, cls.site = build_two_heads_repo(cls.repos / "two-heads")
        (cls.repos / "not-a-repo").mkdir()
        cls.before = {name: t.snapshot(cls.repos / name) for name in ("unity-game", "two-heads")}
        out = cls.root / "outputs" / "raw-extracts"
        cls.patches = [mock.patch.object(ui, name, value) for name, value in (
            ("DEFAULT_OUTPUT", out), ("SUPPORT_LOG_DIR", out / "support-logs"), ("UI_LOG_PATH", out / "support-logs" / "ui.log"),
            ("STATE_FILE", out / ".ui_state.json"))]
        cls.patches.append(mock.patch.dict(os.environ, {"DEFAULT_HG_REPOS_DIR": str(cls.repos),
                                                        "EXTRACT_COMMIT_DETAIL_LIMIT": "0"}))
        for p in cls.patches:
            p.start()
        ui._HG_PREVIEWED.clear()
        cls.port = _free_port()
        cls.http = ui.LocalHTTPServer(("127.0.0.1", cls.port), ui.Handler,
                                      settings=ui.openai_loc.Settings(mode="disabled"))
        threading.Thread(target=cls.http.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.http.shutdown()
        cls.http.server_close()
        for p in cls.patches:
            p.stop()
        ui._HG_PREVIEWED.clear()
        cls._tmp.cleanup()

    def post(self, path: str, **data: str) -> tuple[int, str]:
        body = urllib.parse.urlencode({"csrf_token": ui.CSRF_TOKEN, **data}).encode()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", body, timeout=300) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read().decode()

    def get(self, path: str) -> str:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=60) as r:
            return r.read().decode()

    def preview(self, **data: str) -> list[dict]:
        status, body = self.post("/preview/hg", **data)
        self.assertEqual(status, 200, body)
        return json.loads(body)["rows"]

    def test_1_list_and_preview(self) -> None:
        status, body = self.post("/discover/hg")
        self.assertEqual(status, 200, body)
        self.assertEqual([i["path"] for i in json.loads(body)["items"]], ["two-heads", "unity-game"])
        unity, two = self.preview(hg_repos="unity-game\ntwo-heads")
        n = self.nodes
        self.assertEqual([(h["rev"], h["node"], h["branch"], h["bookmarks"], h["date"][:10], h["files"], h["measured"])
                          for h in unity["heads"]],
                         [(9, n["r9"], "default", ["release"], "2023-06-25", 19, True),  # 17 files, MiniJSON, .hgtags
                          (6, n["r6"], "dev", [], "2023-07-01", 18, False)])
        self.assertEqual((unity["chosen_by"], unity["needs_confirm"], unity["commits"], unity["pin"]["rev"]),
                         ("only head", False, 10, 10))
        self.assertEqual([(h["node"], h["files"], h["measured"]) for h in two["heads"]],
                         [(self.game, 1, False), (self.site, 1, True)])
        self.assertEqual((two["chosen_by"], two["needs_confirm"]), ("newest head", True))
        self.assertIn("branch default has 2 open heads; the newest", two["warnings"][0])
        # The start is refused until the newest head is confirmed or another picked, and nothing has run.
        status, body = self.post("/start", mode="hg", workers="1", commit_limit="0", hg_repos="unity-game\ntwo-heads")
        self.assertEqual(status, 400, body)
        self.assertIn("two-heads: the head to measure was chosen only for being the newest", body)
        self.assertIn("press Show heads first", self.post("/start", mode="hg", hg_repos="unity-game", hg_branch="dev")[1])
        for bad in ("../outside", "not-a-repo"):
            self.assertEqual(self.post("/preview/hg", hg_repos=bad)[0], 400, bad)
        # A bookmark as the branch, and an older commit.
        row = self.preview(hg_repos="unity-game", hg_branch="release")[0]
        self.assertEqual((row["measured"]["rev"], row["chosen_by"]), (9, "bookmark release given"))
        row = self.preview(hg_repos="unity-game", hg_rev="4")[0]
        self.assertEqual((row["measured"]["rev"], row["chosen_by"], row["commits"]), (4, "commit given", 5))
        self.assertIn("approximate", row["warnings"][0])
        for name, before in self.before.items():
            self.assertEqual(t.snapshot(self.repos / name), before)  # the preview changed nothing
        self.assertEqual(list(Path(tempfile.gettempdir()).glob("lh2-hg-preview-*")), [])  # and left nothing

    def test_2_full_run_from_the_ui(self) -> None:
        self.assertIn('id="hg-fields"', self.get("/"))
        picks = f"two-heads={self.game}"  # the user picks the game, not the newest head (the website)
        rows = self.preview(hg_repos="unity-game\ntwo-heads", hg_picks=picks)
        self.assertEqual([(r["name"], r["measured"]["node"], r["chosen_by"], r["needs_confirm"]) for r in rows],
                         [("unity-game", self.nodes["r9"], "only head", False), ("two-heads", self.game, "head given", False)])
        status, body = self.post("/start", mode="hg", workers="1", commit_limit="0", hg_repos="unity-game\ntwo-heads",
                                 hg_picks=picks)
        self.assertEqual(status, 200, body)
        deadline = time.monotonic() + 900
        while True:
            state = json.loads(self.get("/status"))
            if not state["running"] and state["phase"] in ("completed", "failed"):
                break
            self.assertLess(time.monotonic(), deadline, "the run did not finish")
            time.sleep(1)
        self.assertEqual(state["phase"], "completed", "\n".join(state["log"]))
        table = json.loads(self.get("/summary"))["rows"]
        got = {r["repo"]: r for r in (dict(zip(table[0], row)) for row in table[1:])}
        self.assertEqual({k: got["unity-game"][k] for k in t.EXPECTED_UNITY_ROW}, t.EXPECTED_UNITY_ROW)
        self.assertEqual({k: got["two-heads"][k] for k in EXPECTED_TWO_HEADS_ROW},
                         {**EXPECTED_TWO_HEADS_ROW, "warnings": EXPECTED_TWO_HEADS_ROW["warnings"].format(
                             game=self.game[:12], site=self.site[:12])})
        self.assertEqual(state["form_settings"]["hg_picks"], picks)
        run = Path(state["run_dir"])
        records = [json.loads(p.read_text(encoding="utf-8")) for p in run.rglob("hg_source.json")]
        record = next(r for r in records if r["repo"] == "two-heads")
        self.assertEqual((record["lines"]["node"], record["lines"]["chosen_by"]), (self.game, "head given"))
        for name, before in self.before.items():
            self.assertEqual(t.snapshot(self.repos / name), before)
        self.assertEqual([p for p in run.rglob("*") if "hgview" in p.name], [])  # no view left
        for path in [*run.rglob("*"), ui.zip_path_for(run)]:
            if path.is_file():
                data = path.read_bytes()
                self.assertNotIn(t.MARKER.encode(), data, path)  # no source code anywhere in the output
                self.assertNotIn(b"var a1 = 1;", data, path)
                self.assertNotIn(b"studio.example", data, path)  # no email


# The picked head r0: one C# file of 4 code lines; commits on every branch (2), alice the one person (buildbot is a
# build account); the website head is still counted in the history.
EXPECTED_TWO_HEADS_ROW = {
    "vcs": "mercurial", "repo": "two-heads", "total_loc": "4", "handwritten_loc": "4", "generated_loc": "0",
    "third_party_loc": "0", "commit_count": "2", "contributor_count": "1", "development_period": "2023-01-01 to 2023-06-01",
    "warnings": "branch default has 2 open heads; the one given, {game} (r0), is measured; the others: {site}", "error": "",
}


if __name__ == "__main__":
    unittest.main()
