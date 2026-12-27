#!/usr/bin/env python3
"""A long step keeps talking, and the page can read how far a run is."""

from __future__ import annotations

import logging
import time
import unittest
from unittest import mock

import game_ui as ui
import progress


class StepTests(unittest.TestCase):
    def lines(self, act) -> list[str]:
        log = logging.getLogger("steps-test")
        with mock.patch.multiple(progress, QUICK=0.05, SLOW=0.05), self.assertLogs(log, "INFO") as seen:
            act(progress.Steps(log, "game"))
        return [r.getMessage() for r in seen.records]

    def test_a_busy_step_reports_until_it_ends(self) -> None:
        def act(steps):
            steps.start(1, "Reading")
            time.sleep(0.3)
            steps.start(2, "Saving")
            steps.tick(1200, 3000, "commits")
            time.sleep(0.3)
            steps.start(4, "Downloading", lambda: "5 of 9 files")
            time.sleep(0.3)
            steps.close()
            time.sleep(0.2)

        got = self.lines(act)
        self.assertEqual(got[0], "[game] step 1/6 Reading")
        self.assertIn("[game] step 1/6 Reading: still working, 0s so far", got)
        self.assertIn("[game] step 1/6 Reading: finished in 0s", got)
        self.assertIn("[game] step 2/6 Saving: 1,200 of 3,000 commits, 0s so far", got)
        self.assertIn("[game] step 4/6 Downloading: 5 of 9 files, 0s so far", got)
        self.assertEqual(got[-1], "[game] step 4/6 Downloading: finished in 0s")  # silent once closed

    def test_a_failed_step_is_not_called_finished_and_a_broken_status_is_harmless(self) -> None:
        def act(steps):
            steps.start(4, "Downloading", lambda: 1 / 0)
            time.sleep(0.2)
            steps.close(finished=False)

        got = self.lines(act)
        self.assertIn("[game] step 4/6 Downloading: still working, 0s so far", got)
        self.assertFalse([line for line in got if "finished" in line])


class PageTests(unittest.TestCase):
    LOG = ["INFO Extracting 2 repos", "INFO [h/a] step 1/6 Reading", "INFO [h/b] step 1/6 Reading",
           "INFO [h/a] step 4/6 Downloading: 5 of 9 files, 20s so far"]

    def test_steps_move_the_bar_before_a_project_is_done(self) -> None:
        got = ui.compute_progress(self.LOG)
        self.assertEqual((got["percent"], got["done"]), (25, 0))
        self.assertEqual(got["steps"][0], {"project": "h/a", "text": "Step 4 of 6: Downloading: 5 of 9 files, 20s so far"})

    def test_finished_and_failed_projects_have_no_step(self) -> None:
        got = ui.compute_progress([*self.LOG, "INFO OK h/a: total_loc=1", "ERROR FAIL h/b [network]: gone"])
        self.assertEqual((got["percent"], got["steps"]), (100, []))


if __name__ == "__main__":
    unittest.main()
