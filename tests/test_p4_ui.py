#!/usr/bin/env python3
"""The Perforce mode of the browser UI: building the command, keeping the password out of everything, and the real
HTTP UI against a throw-away ``p4d`` (browse, history preview, one full run). The server tests are skipped when
``p4`` / ``p4d`` / ``scc`` are not installed; ``test.Dockerfile`` has them."""
from __future__ import annotations

import json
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
from tests import test_p4_metrics as t

SECRET = "UI-Secret-Pass-77"


def form(**values: str) -> dict[str, list[str]]:
    return {k: [v] for k, v in values.items()}


class CommandTests(unittest.TestCase):
    def build(self, resume: bool = False, workspaces_dir: str = "/nowhere", **values: str) -> tuple[str, list[str], dict]:
        command, env = ["profiler"], {}
        error = ui.p4_add_to_command(form(**values), command, env, resume=resume, workspaces_dir=workspaces_dir)
        return error, command[1:], env

    def test_command_and_password(self) -> None:
        error, command, env = self.build(
            p4_port="ssl:p4.example.com:1666", p4_user="alice", p4_password=SECRET,
            p4_paths="//depot/Game/Main\n//Game/main/...\n", p4_history="//depot/Game/Main=//depot/Game/Main",
            p4_changelist="1234", p4_fingerprint="AA:BB", p4_client_prefix="ci-", p4_tree_source="full")
        self.assertEqual(error, "")
        self.assertEqual(command, [
            "--p4-port", "ssl:p4.example.com:1666", "--p4-user", "alice", "--p4-path", "//depot/Game/Main/...",
            "--p4-path", "//Game/main/...", "--p4-history-path", "//depot/Game/Main/...=//depot/Game/Main/...",
            "--p4-changelist", "1234", "--p4-fingerprint", "AA:BB", "--p4-client-prefix", "ci-", "--p4-full-download"])
        self.assertEqual(env, {"P4_PASSWORD": SECRET})  # the environment only
        self.assertNotIn(SECRET, " ".join(command))
        error, command, env = self.build(resume=True, p4_password=SECRET)
        self.assertEqual((error, command, env), ("", [], {"P4_PASSWORD": SECRET}))  # a resume needs it again

    def test_local_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "studio-ws").mkdir()
            base = dict(p4_port="h:1666", p4_user="u", p4_paths="//depot/Game/Main", p4_tree_source="local")
            error, command, _ = self.build(workspaces_dir=d, **base, p4_local_dir="studio-ws", p4_workspace="studio")
            self.assertEqual(error, "")
            self.assertEqual(command[-4:], ["--p4-local-dir", f"//depot/Game/Main/...={(Path(d) / 'studio-ws').resolve()}",
                                            "--p4-workspace", "studio"])
            error, command, _ = self.build(workspaces_dir=d, **base)
            self.assertEqual(command[-2:], ["--p4-local-root", d])
            self.assertIn("inside the workspaces folder", self.build(workspaces_dir=d, **base, p4_local_dir="../x")[0])
            self.assertIn("one depot path", self.build(workspaces_dir=d, **{**base, "p4_paths": "//a/b\n//a/c"},
                                                       p4_local_dir="studio-ws")[0])
            self.assertIn("Workspaces folder not found", self.build(**base)[0])

    def test_refused_input(self) -> None:
        for values in (dict(p4_port="h:1", p4_paths="//d/x"), dict(p4_port="h:1", p4_user="u"),
                       dict(p4_port="h:1", p4_user="u", p4_paths="depot/x"),
                       dict(p4_port="h:1", p4_user="u", p4_paths="//d/x", p4_changelist="-3"),
                       dict(p4_port="h:1", p4_user="u", p4_paths="//d/x", p4_history="//d/x")):
            self.assertNotEqual(self.build(**values)[0], "", values)

    def test_password_is_never_kept(self) -> None:
        fields = form(mode="p4", p4_port="h:1666", p4_user="u", p4_password=SECRET, p4_paths="//d/x")
        settings = ui.extract_form_settings(fields)
        self.assertNotIn(SECRET, json.dumps(settings))
        self.assertEqual(settings["p4_port"], "h:1666")
        self.assertNotIn(ui.P4_PASSWORD_FIELD, ui.safe_form_settings_for_logs({**settings, "p4_password": SECRET}))
        self.assertNotIn("p4_password", ui.P4_SETTINGS)

    def test_page_has_the_perforce_mode(self) -> None:
        html = ui.page()
        for part in ('value="p4"', 'id="p4-fields"', 'name="p4_password" id="p4-password" type="password"',
                     "Show history paths", "window.p4Validate"):
            self.assertIn(part, html)
        self.assertNotIn("__P4_", html)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(t.HAVE_P4 and t.HAVE_SCC, "p4, p4d or scc not installed")
class UiAgainstP4dTests(unittest.TestCase):
    """The real UI server, driven over HTTP as the page does, against the Unity test depot (run as the read-only
    user ``reader``) plus an empty stream depot to browse."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.srv = t.P4Server(cls.root / "server")
        t.build_game_depot(cls.srv)
        srv = cls.srv
        srv.p4("alice", "depot", "-i", client="", stdin=srv.p4("alice", "depot", "-o", "-t", "stream", "Streams", client=""))
        for name, kind, parent in (("main", "mainline", ""), ("dev", "development", "//Streams/main")):
            spec = srv.p4("alice", "stream", "-o", "-t", kind, *(["-P", parent] if parent else []), f"//Streams/{name}", client="")
            srv.p4("alice", "stream", "-i", stdin=spec, client="")
        srv.secure()
        out = cls.root / "outputs" / "raw-extracts"
        cls.patches = [mock.patch.object(ui, name, value) for name, value in (
            ("DEFAULT_OUTPUT", out), ("SUPPORT_LOG_DIR", out / "support-logs"), ("UI_LOG_PATH", out / "support-logs" / "ui.log"),
            ("STATE_FILE", out / ".ui_state.json"))]
        for p in cls.patches:
            p.start()
        cls.port = _free_port()
        cls.http = ui.LocalHTTPServer(("127.0.0.1", cls.port), ui.Handler,
                                      settings=ui.openai_loc.Settings(mode="disabled"))
        threading.Thread(target=cls.http.serve_forever, daemon=True).start()
        cls.conn = {"p4_port": srv.port, "p4_user": "reader", "p4_password": t.READER_PASSWORD}

    @classmethod
    def tearDownClass(cls) -> None:
        cls.http.shutdown()
        cls.http.server_close()
        for p in cls.patches:
            p.stop()
        cls.srv.stop()
        cls._tmp.cleanup()

    def post(self, path: str, **data: str) -> tuple[int, str]:
        body = urllib.parse.urlencode({"csrf_token": ui.CSRF_TOKEN, **data}).encode()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", body, timeout=120) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def get(self, path: str) -> str:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=60) as r:
            return r.read().decode()

    def browse(self, where: str) -> list[dict]:
        status, body = self.post("/discover/p4", **self.conn, p4_browse=where)
        self.assertEqual(status, 200, body)
        return json.loads(body)["items"]

    def test_browse_depots_streams_and_folders(self) -> None:
        self.assertEqual([(i["path"], i["add"]) for i in self.browse("")],
                         [("//Streams", False), ("//depot", True)])
        self.assertEqual([(i["path"], i["label"]) for i in self.browse("//Streams")],
                         [("//Streams/dev", "//Streams/dev  (development, parent //Streams/main)"),
                          ("//Streams/main", "//Streams/main  (mainline)")])
        self.assertEqual([i["path"] for i in self.browse("//depot")], ["//depot/Game", "//depot/Vendor"])
        self.assertEqual([i["path"] for i in self.browse("//depot/Game")], ["//depot/Game/Dev", "//depot/Game/Main"])
        status, body = self.post("/discover/p4", **{**self.conn, "p4_password": "wrong"})
        self.assertEqual(status, 400)
        self.assertIn("authentication failed for reader@", json.loads(body)["error"])
        self.assertNotIn("wrong", body.replace("authentication failed", ""))

    def test_history_preview_and_change(self) -> None:
        status, body = self.post("/preview/p4", **self.conn, p4_paths="//depot/Game/Main\n//depot/Main\n//nodepot/x")
        self.assertEqual(status, 200, body)
        main, top, bad = json.loads(body)["rows"]
        self.assertEqual((main["path"], main["history"], main["warnings"]), ("//depot/Game/Main/...", ["//depot/Game/..."], []))
        self.assertEqual(top["history"], ["//depot/Main/..."])  # never widened to the whole depot
        self.assertIn("whole depot //depot", top["warnings"][0])
        self.assertIn("there is no depot //nodepot", bad["error"])
        status, body = self.post("/preview/p4", **self.conn, p4_paths="//depot/Game/Main",
                                 p4_history="//depot/Game/Main/...=//depot/Game/Main")
        row = json.loads(body)["rows"][0]
        self.assertEqual((row["history"], row["suggested"], row["override"]),
                         (["//depot/Game/Main/..."], ["//depot/Game/..."], "//depot/Game/Main/..."))

    def test_full_run_from_the_ui(self) -> None:
        self.assertIn('id="p4-fields"', self.get("/"))
        status, body = self.post("/start", mode="p4", workers="2", commit_limit="0", **self.conn,
                                 p4_paths="//depot/Game/Main", p4_client_prefix="ui-", p4_tree_source="download")
        self.assertEqual(status, 200, body)
        deadline = time.monotonic() + 600
        while True:
            state = json.loads(self.get("/status"))
            if not state["running"] and state["phase"] in ("completed", "failed"):
                break
            self.assertLess(time.monotonic(), deadline, "the run did not finish")
            time.sleep(1)
        self.assertEqual(state["phase"], "completed", "\n".join(state["log"]))
        rows = json.loads(self.get("/summary"))["rows"]
        row = dict(zip(rows[0], rows[1]))
        self.assertEqual({k: row[k] for k in t.EXPECTED_ROW}, t.EXPECTED_ROW)
        self.assertEqual(state["form_settings"]["p4_paths"], "//depot/Game/Main")
        self.assertIn("ui-lh2-profiler-", "\n".join(state["log"]))
        self.assertEqual([c for c in self.srv.clients() if "lh2-profiler" in c], [])  # the temporary client is gone
        # The password is nowhere: not in the status, the UI's own files, the run folder or the zip.
        self.assertNotIn(t.READER_PASSWORD, json.dumps(state))
        out = ui.DEFAULT_OUTPUT
        for path in [p for p in out.parent.rglob("*") if p.is_file()]:
            self.assertNotIn(t.READER_PASSWORD.encode(), path.read_bytes(), path)
            self.assertNotIn(t.MARKER.encode(), path.read_bytes(), path)
        self.assertTrue((out / ".ui_state.json").is_file() and ui.UI_LOG_PATH.is_file())
        with mock.patch.dict(ui.STATE, {"run_dir": state["run_dir"]}):
            bundle = ui.build_support_bundle()
        self.assertNotIn(t.READER_PASSWORD.encode(), bundle.read_bytes())


if __name__ == "__main__":
    unittest.main()
