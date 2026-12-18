"""Offline startup and session tests. No API keys or network required."""

import io
import os
import runpy
import sqlite3
import sys
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd


APP = Path(__file__).with_name("app.py").resolve()


class State(SimpleNamespace):
    def __contains__(self, key):
        return hasattr(self, key)


class Stop(Exception):
    pass


class AppTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        # The test copy cannot load credentials from a developer's .env.
        Path("app.py").write_bytes(APP.read_bytes())
        self.ui = MagicMock()
        self.ui.session_state = State()
        self.ui.columns.return_value = (MagicMock(), MagicMock())
        self.ui.button.return_value = False
        self.ui.file_uploader.return_value = []
        self.ui.stop.side_effect = self.ui.rerun.side_effect = Stop
        self.crew = MagicMock()
        self.crew.Crew.return_value.kickoff.return_value.raw = "offline response"
        self.tools = MagicMock()
        self.tools.tool.side_effect = lambda name: lambda func: func
        self.enterContext(patch.dict(sys.modules, {
            "streamlit": self.ui, "crewai": self.crew, "crewai.tools": self.tools,
            "requests": MagicMock(),
        }))
        self.enterContext(patch.dict(os.environ, {"OPENAI_API_KEY": "test", "SERPER_API_KEY": "test"}))

    def launch(self):
        return runpy.run_path("app.py")

    def test_no_key_stops_before_database_or_model(self):
        del os.environ["OPENAI_API_KEY"]
        with self.assertRaises(Stop):
            self.launch()
        self.ui.error.assert_called_once_with("Missing API keys")
        self.assertFalse(Path("sentinel.db").exists())
        self.crew.Crew.assert_not_called()

    def test_upload_does_not_read_or_append_legacy_alerts(self):
        with sqlite3.connect("sentinel.db") as db:
            db.execute("CREATE TABLE alerts (message TEXT)")
            db.execute("INSERT INTO alerts VALUES ('unrelated')")
        csv = io.BytesIO(b"Serial,Device_ID,Status,Return_Date\n,A,,\nX,A,,")
        csv.name = "test.csv"
        self.ui.file_uploader.return_value = [csv]
        app = self.launch()
        self.assertIn("CSV: 2 rows x 4 cols\nColumns:", app["file_context"])
        self.assertEqual([a["type"] for a in app["all_alerts"]], ["MISSING_SERIAL", "DUPLICATE_ID"])
        self.ui.metric.assert_any_call("Alerts in current files", 2)
        self.ui.session_state = State()
        self.ui.file_uploader.return_value = []
        self.assertEqual(self.launch()["all_alerts"], [])
        with sqlite3.connect("sentinel.db") as db:
            self.assertEqual(db.execute("SELECT * FROM alerts").fetchall(), [("unrelated",)])
        self.assertNotIn("unrelated", str(self.ui.mock_calls))

    def test_excel_orphan_keeps_sheet_context(self):
        stream = io.BytesIO()
        stream.name = "fixture.xlsx"
        with pd.ExcelWriter(stream, engine="openpyxl") as book:
            for sheet, value in [("Main_Data", "A"), ("Damaged_Lost", "B")]:
                pd.DataFrame({"Device_ID": [value]}).to_excel(book, sheet_name=sheet, index=False)
        self.ui.file_uploader.return_value = [stream]
        app = self.launch()
        self.assertIn("Sheet 'Damaged_Lost': 1 rows x 1 cols\nColumns:", app["file_context"])
        self.assertEqual([a["type"] for a in app["all_alerts"]], ["ORPHAN_RECORD"])

    def test_malformed_upload_stops_before_ai(self):
        stream = io.BytesIO(b"not a workbook")
        stream.name = "invalid.xlsx"
        self.ui.file_uploader.return_value = [stream]
        with self.assertRaises(Stop):
            self.launch()
        self.ui.error.assert_called_once()
        self.crew.Crew.assert_not_called()

    def test_clear_rotates_widget_keys_and_isolates_history(self):
        app = self.launch()
        old = app["sid"]
        app["save_conv"]("query", "answer", old)
        self.ui.button.side_effect = lambda label, **kwargs: label == "Clear Session"
        with self.assertRaises(Stop):
            self.launch()
        self.ui.button.side_effect = None
        new = self.launch()["sid"]
        self.assertNotEqual(new, old)
        self.assertFalse(app["get_history"](new))
        self.assertEqual(self.ui.file_uploader.call_args.kwargs["key"], "uploads_" + new)
        self.assertEqual(self.ui.text_area.call_args.kwargs["key"], "directive_" + new)

    def test_search_only_tool_and_no_host_code_execution(self):
        app = self.launch()
        self.tools.tool.assert_called_once_with("search")
        self.assertNotIn("execute_python", app)
        for directive in ["Write Python code", "Analyze data"]:
            app["sentinel"](directive, session_id=app["sid"])
            researcher = self.crew.Agent.call_args_list[-3].kwargs
            self.assertEqual(researcher["tools"], [app["search_tool"]])
            self.assertFalse(researcher["verbose"])
        fixture = {"from_cache": True, "results": [
            {"title": "Example", "link": "https://example.org", "score": 10, "snippet": "ok"}
        ]}
        with patch.dict(app["search_tool"].__globals__, {"deep_search": lambda *a, **kw: fixture}):
            self.assertEqual(app["search_tool"]("topic"),
                             "Search (cached: True)\n- [10pts] Example: https://example.org\n  ok")

    def test_report_and_upload_never_enables_web_search(self):
        self.ui.button.side_effect = lambda label, **kwargs: "Execute" in label
        self.ui.text_area.return_value = "Analyze file"
        stream = io.BytesIO(b"sample")
        stream.name = "file.txt"
        self.ui.file_uploader.return_value = [stream]
        self.launch()
        self.ui.error.assert_not_called()
        self.assertEqual(self.crew.Agent.call_args_list[1].kwargs["tools"], [])
        self.assertIn("[FILES]\n\n[FILE: file.txt]\nsample", self.crew.Task.call_args_list[0].kwargs["description"])
        self.assertIn("## Answer\noffline response", self.ui.download_button.call_args.args[1])

    def test_model_error_keeps_details_out_of_ui(self):
        self.ui.button.side_effect = lambda label, **kwargs: "Execute" in label
        self.ui.text_area.return_value = "test"
        self.crew.Crew.return_value.kickoff.side_effect = RuntimeError("private details")
        self.launch()
        self.ui.error.assert_called_once()
        self.assertNotIn("private details", str(self.ui.mock_calls))
        self.ui.download_button.assert_not_called()


if __name__ == "__main__":
    unittest.main()
