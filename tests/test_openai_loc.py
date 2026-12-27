"""OpenAI contract tests. These use simulated HTTPS and never contact OpenAI."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import game_metrics as gm
import game_profiler as gp
import game_ui as ui
import openai_loc as api
import profiler_config as config


def answer(*pairs):
    text = json.dumps({"ranges": [{"first": a, "last": b} for a, b in pairs]})
    return {
        "status": "completed",
        "output": [
            {"type": "message", "content": [{"type": "output_text", "text": text}]}
        ],
    }


class SettingsTests(unittest.TestCase):
    def test_defaults_and_precedence(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict("os.environ", {}, clear=True),
        ):
            path = Path(tmp) / ".env"
            with patch.object(config, "_FILE", config.read_file(path)):
                self.assertEqual(api.Settings.load(), api.Settings())
            path.write_text(
                "LLM_MODE=required\nOPENAI_MODEL='alternate-model' # note\nOPENAI_API_KEY=secret-value\nEXTRACT_WORKERS=3\n"
            )
            with patch.object(config, "_FILE", config.read_file(path)):
                settings = api.Settings.load()
                self.assertEqual(settings.model, "alternate-model")
                self.assertEqual(settings.select_key(False), "secret-value")
                self.assertEqual(config.integer("EXTRACT_WORKERS", 4), 3)
                self.assertNotIn("secret-value", repr(settings))
                self.assertNotIn("secret-value", ui.page(settings))
                with patch.dict(
                    "os.environ", {"OPENAI_MODEL": "override", "LLM_MODE": "optional"}
                ):
                    optional = api.Settings.load()
                    self.assertEqual(optional.model, "override")
                    self.assertEqual(optional.select_key(False), "")
                    self.assertEqual(optional.select_key(True), "secret-value")
                    self.assertEqual(optional.select_key(False, "entered"), "entered")
                    self.assertIn('name="use_openai"', ui.page(optional))

    def test_disabled_and_invalid(self):
        disabled = api.Settings("disabled")
        self.assertNotIn('id="openai-key"', ui.page(disabled))
        self.assertEqual(disabled.select_key(False), "")
        with self.assertRaises(ValueError):
            disabled.select_key(False, "entered")
        with self.assertRaises(ValueError):
            api.Settings("required").select_key(False)
        with (
            patch.dict("os.environ", {"LLM_MODE": "typo"}),
            self.assertRaises(ValueError),
        ):
            api.Settings.load()
        with (
            patch.dict("os.environ", {"EXTRACT_WORKERS": "0"}),
            self.assertRaises(SystemExit),
        ):
            config.integer("EXTRACT_WORKERS", 4)

    @patch("openai_loc.http.client.HTTPSConnection")
    def test_alternate_model_payload(self, connect):
        response = connect.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps(answer()).encode()
        api.classify([(0, "py", "hello()")], "fake", model="alternate-model")
        payload = json.loads(connect.return_value.request.call_args.args[2])
        self.assertEqual(payload["model"], "alternate-model")
        self.assertNotIn("reasoning", payload)


class ModelTests(unittest.TestCase):
    def test_only_key_for_this_run_and_no_persisted_key(self):
        key = "sk-TEST_NOT_A_REAL_API_KEY"
        settings = ui.extract_form_settings({"openai_api_key": [key]})
        self.assertNotIn(key, str(settings))
        self.assertNotIn(
            key, str(ui.safe_form_settings_for_logs({"openai_api_key": key}))
        )
        self.assertNotIn(key, gp.redact_secrets("Example " + key))
        with tempfile.TemporaryDirectory() as tmp:
            gp.JobCheckpoint.load_or_create(Path(tmp), 1, api.MODEL)
            with self.assertRaises(SystemExit):
                gp.JobCheckpoint.load_or_create(Path(tmp), 1, "local")

    @patch("openai_loc.http.client.HTTPSConnection")
    def test_transport(self, connect):
        response = connect.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps(answer((1, 1))).encode()
        self.assertEqual(api.classify([(0, "js", "1,2,3")], "example-key"), {0: 1})
        connect.assert_called_once_with("api.openai.com", timeout=90)
        method, endpoint, body, headers = connect.return_value.request.call_args.args
        self.assertEqual((method, endpoint), ("POST", "/v1/responses"))
        self.assertEqual(headers["Authorization"], "Bearer example-key")
        request = json.loads(body)
        self.assertIs(request["store"], False)
        self.assertEqual(request["model"], api.MODEL)
        self.assertTrue(request["text"]["format"]["strict"])

    @patch("openai_loc.time.sleep")
    @patch("openai_loc.http.client.HTTPSConnection")
    def test_retry_and_non_retryable_failure(self, connect, sleep):
        first = MagicMock(status=429)
        second = MagicMock(status=200)
        second.read.return_value = json.dumps(answer()).encode()
        denied = MagicMock(status=401)
        denied.read.return_value = b"private details"
        connect.return_value.getresponse.side_effect = [first, second, denied]
        self.assertEqual(api.classify([(0, "c", "int x;")], "example"), {})
        sleep.assert_called_once()
        with self.assertRaisesRegex(api.AnalysisError, "401") as err:
            api.classify([(0, "c", "int x;")], "example")
        self.assertNotIn("private details", str(err.exception))
        self.assertEqual(gp.classify_error(err.exception), "openai")
        denied.read.assert_not_called()

    def test_reject_cross_file_overlap_invalid_or_incomplete(self):
        records = [[1, 0, "cs", "1,"], [2, 1, "cs", "2,"]]
        for response in [
            answer((1, 2)),
            answer((1, 1), (1, 1)),
            answer((0, 1)),
            answer((1, 3)),
            answer((True, 1)),
            {"status": "incomplete"},
            {},
            answer((2, 1)),
        ]:
            with self.subTest(response=response), self.assertRaises(api.AnalysisError):
                api._parse(response, records)

    @patch("openai_loc.MAX_ROWS", 2)
    @patch("openai_loc._request")
    def test_bounded_batches_and_masking(self, ask):
        ask.side_effect = [answer((1, 2)), answer((1, 1)), answer()]
        sources = [
            (0, "cpp", "1,\n\n2,\n3,\n// comment\n"),
            (1, "js", 'password="secret-value";'),
        ]
        rows = {}
        self.assertEqual(api.classify(sources, "abc-def", data_rows=rows), {0: 3})
        self.assertEqual(rows, {0: {1, 3, 4}})
        self.assertEqual(ask.call_count, 3)
        self.assertNotIn("secret-value", str(ask.call_args_list))
        with self.assertRaises(api.AnalysisError):
            api.classify([(0, "js", "x" * api.MAX_BYTES)], "abc-def")

    @unittest.skipUnless(shutil.which("scc"), "scc not installed")
    @patch(
        "embedded_data.numeric_rows",
        side_effect=AssertionError("local splitter called"),
    )
    @patch("openai_loc._request")
    def test_provenance_precedes_model(self, ask, local):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "vendor").mkdir()
            (root / "vendor/lib.c").write_text("int outside;\n")
            (root / "auto.g.cs").write_text("int generated;\n")
            (root / "config.json").write_text('{"someData": 1}\n')
            (root / "own.c").write_text(
                'char *messages[] = {\n"one",\n"two",\n"three"\n};\n'
            )
            ask.return_value = answer((2, 4))
            tree = gm.classify(root, openai_key="example")
            self.assertEqual([tree.loc(k) for k in gm.BUCKETS], [2, 4, 1, 1])
            self.assertEqual(tree.loc(), 8)
            self.assertEqual(gm.report(tree)["data_analysis"], api.MODEL)
            for token in ("outside", "generated", "someData", "own.c"):
                self.assertNotIn(token, str(ask.call_args))
            local.assert_not_called()
            ask.side_effect = api.AnalysisError("invalid result")
            with self.assertRaises(api.AnalysisError):
                gm.classify(root, openai_key="example")
