"""The window (jobs_ui.py), driven through its own methods with the checks and the phone page stubbed:
new and read, delete with undo, a tick's jobs arriving, and the Sources and Recent checks windows."""

import queue
import shutil
import tempfile
import tkinter as tk
from tkinter import ttk
import unittest
from pathlib import Path
from unittest import mock

import checker
import jobs_ui
from jobs_store import JobList


def job(i, **extra):
    return {"job_id": str(i), "title": f"Job {i}", "company": "Acme", "location": "Dubai", "posted": "",
            "url": f"https://example.com/{i}", "search": "s", "source": "LinkedIn", **extra}


def tk_available():
    try:
        tk.Tk().destroy()
        return True
    except tk.TclError:
        return False


@unittest.skipUnless(tk_available(), "needs a display")
class WindowTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        files = {"SEARCHES_FILE": "searches.json", "JOB_LIST_FILE": "jobs.json", "STATE_FILE": "state.json",
                 "JOBS_FILE": "jobs.csv", "SEEN_FILE": "seen.json", "SETTINGS_FILE": "settings.json"}
        patches = [mock.patch.object(jobs_ui, name, self.dir / file) for name, file in files.items()]
        patches += [mock.patch.object(jobs_ui.JobsApp, "worker", lambda app: None),  # no checks, no network
                    mock.patch.object(jobs_ui.mobile_server, "start", side_effect=OSError("not in tests")),
                    mock.patch.object(jobs_ui.webbrowser, "open")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        JobList(self.dir / "jobs.json").add([job(3), job(2), job(1)], "2026-12-08 10:00")
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = jobs_ui.JobsApp(self.root)
        self.tree = self.app.job_tree

    def tearDown(self):
        self.root.destroy()
        shutil.rmtree(self.dir)

    def dots(self):
        return [self.tree.set(iid, "dot") for iid in self.tree.get_children()]

    def saved(self):
        return JobList(self.dir / "jobs.json").jobs

    def test_jobs_show_newest_first_with_their_dots_and_source(self):
        self.assertEqual(list(self.tree.get_children()), ["3", "2", "1"])
        self.assertEqual(self.dots(), [jobs_ui.NEW] * 3)
        self.assertEqual(self.tree.set("3", "source"), "LinkedIn")
        self.assertEqual(self.app.count_var.get(), "3 jobs, 3 new")

    def test_mark_read_and_new(self):
        self.tree.selection_set(["3", "1"])
        self.app.mark_selected(False)
        self.assertEqual(self.dots(), [jobs_ui.READ, jobs_ui.NEW, jobs_ui.READ])
        self.assertEqual([j["is_new"] for j in self.saved()], [False, True, False])
        self.app.select_all()
        self.app.mark_selected(True)
        self.assertEqual(self.app.count_var.get(), "3 jobs, 3 new")

    def test_opening_a_job_marks_it_read(self):
        self.app.set_new({"2"}, True)
        with mock.patch.object(self.tree, "identify_row", return_value="2"), \
                mock.patch.object(self.tree, "identify_column", return_value="#3"):
            self.app.open_job(mock.Mock(x=0, y=0))
        jobs_ui.webbrowser.open.assert_called_once_with("https://example.com/2")
        self.assertEqual(self.tree.set("2", "dot"), jobs_ui.READ)

    def test_clicking_the_dot_switches_it(self):
        with mock.patch.object(self.tree, "identify_row", return_value="1"), \
                mock.patch.object(self.tree, "identify_column", return_value="#1"):
            self.assertEqual(self.app.click_job(mock.Mock(x=0, y=0)), "break")
        self.assertEqual(self.tree.set("1", "dot"), jobs_ui.READ)

    def test_delete_then_undo(self):
        self.tree.selection_set(["2"])
        self.app.delete_selected()
        self.assertEqual(list(self.tree.get_children()), ["3", "1"])
        self.assertEqual(self.app.undo_var.get(), "Deleted 1 job.")
        self.assertEqual([j["job_id"] for j in self.saved()], ["3", "1"])
        self.app.undo_delete()
        self.assertEqual(list(self.tree.get_children()), ["3", "2", "1"])
        self.assertEqual(self.app.undo_var.get(), "")

    def test_a_ticks_jobs_go_on_top_as_new(self):
        result = checker.TickResult([job(5, source="Remotive"), job(4)], "note", "2 new jobs", [], True)
        self.app.done.put((result, {**self.app.snapshot, "rows": [], "next_at": 0}))
        with mock.patch.object(self.root, "after"), mock.patch.object(self.root, "bell"):
            self.app.poll_results()
        self.assertEqual(list(self.tree.get_children())[:3], ["5", "4", "3"])
        self.assertEqual(self.tree.set("5", "source"), "Remotive")
        self.assertIn("2 new jobs", self.app.message_var.get())

    def test_sources_window_sends_its_settings_to_the_checks(self):
        self.app.commands = queue.Queue()
        self.app.open_sources()
        win = self.root.winfo_children()[-1]
        save = next(w for w in all_widgets(win) if isinstance(w, ttk.Button) and w.cget("text") == "Save")
        save.invoke()
        kind, settings = self.app.commands.get_nowait()
        self.assertEqual(kind, "sources")
        self.assertEqual(settings, {"remote_on": True, "sites_on": True, "jooble_key": ""})

    def test_recent_checks_shows_late_and_unfinished_checks(self):
        t = 1_800_000_000.0
        self.app.snapshot["rounds"] = [
            {"started_at": t + 400, "trigger": checker.TRIGGER_TIMER, "due_at": t + 280, "finished_at": t + 402,
             "result": "LinkedIn, a: 0 new"},
            {"started_at": t, "trigger": checker.TRIGGER_CHECK_NOW, "due_at": 0, "finished_at": 0, "result": ""},
        ]
        self.app.open_rounds()
        rows = [self.app.rounds_tree.item(i) for i in self.app.rounds_tree.get_children()]
        self.assertEqual([r["values"][2] for r in rows], ["2 s", "unfinished"])
        self.assertIn("2 min late", rows[0]["values"][1])
        self.assertTrue(all("odd" in r["tags"] for r in rows))


def all_widgets(widget):
    for child in widget.winfo_children():
        yield child
        yield from all_widgets(child)


if __name__ == "__main__":
    unittest.main()
