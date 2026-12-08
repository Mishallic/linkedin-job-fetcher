"""LinkedIn requests and the jobs file (linkedin_jobs.py), without the network."""

import csv
import shutil
import tempfile
import unittest
from pathlib import Path

import linkedin_jobs as lj
from checker import Search, SlowDown

CARD = ('<li><div data-entity-urn="urn:li:jobPosting:{id}"><h3 class="base-search-card__title">{title}</h3>'
        '<h4 class="base-search-card__subtitle">Acme</h4><span class="job-search-card__location">Dubai</span>'
        '<time datetime="2026-12-08">1 minute ago</time></div></li>')


class Response:
    def __init__(self, status, text=""):
        self.status_code, self.text = status, text


class FakeSession:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def get(self, url, params, timeout):
        self.calls.append(params)
        return self.responses.pop(0)


class FetchPageTest(unittest.TestCase):
    def test_a_refusal_is_one_request_not_four(self):
        for status in (429, 999):
            session = FakeSession(Response(status), Response(200))
            with self.assertRaises(SlowDown):
                lj.fetch_page(session, {"start": 0})
            self.assertEqual(len(session.calls), 1)

    def test_past_the_last_page(self):
        self.assertEqual(lj.fetch_page(FakeSession(Response(400)), {"start": 10}), "")

    def test_other_errors_say_what_linkedin_answered(self):
        with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
            lj.fetch_page(FakeSession(Response(503)), {"start": 0})

    def test_page_reader_asks_for_the_window_and_page(self):
        html = CARD.format(id=42, title="Data Analyst")
        session = FakeSession(Response(200, html), Response(400))
        read = lj.page_reader(session)
        jobs = read(Search("data analyst", "Dubai"), 3900, 0)
        self.assertEqual([(j["job_id"], j["title"]) for j in jobs], [("42", "Data Analyst")])
        self.assertEqual(session.calls[0]["f_TPR"], "r3900")
        self.assertEqual(session.calls[0]["start"], 0)
        self.assertIsNone(read(Search("data analyst", "Dubai"), 3900, 10))


class JobsFileTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "jobs.csv"

    def tearDown(self):
        shutil.rmtree(self.dir)

    def read(self):
        with self.path.open(newline="", encoding="utf-8-sig") as f:
            return list(csv.DictReader(f))

    def write_mixed_file(self):
        """A file like the one found on the PC: the old 7-column header, old rows, then 8-column rows."""
        with self.path.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["found_at", "job_id", "title", "company", "location", "posted", "url"])
            w.writerow(["2026-10-15 14:40:01", "1", "Old job", "Fuse", "Dubai", "2026-10-15", "u1"])
            w.writerow(["2026-10-15 15:25", "data analyst @ uae", "2", "New job", "Vertiv", "UAE", "2026-10-15", "u2"])

    def test_rows_written_after_the_search_column_was_added_read_right(self):
        self.write_mixed_file()
        self.assertEqual(lj.repair_csv(self.path), 2)
        rows = self.read()
        self.assertEqual([(r["job_id"], r["title"], r["search"]) for r in rows],
                         [("1", "Old job", ""), ("2", "New job", "data analyst @ uae")])

    def test_a_file_from_before_the_source_column_is_read_right(self):
        self.write_mixed_file()
        lj.repair_csv(self.path)  # now 8 columns: what the last release wrote
        with self.path.open("r", newline="", encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))
        rows[0] = rows[0][:8]
        rows = [r[:8] for r in rows]
        with self.path.open("w", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerows(rows)
        lj.append_csv(self.path, [{"job_id": "3", "title": "Remote", "company": "", "location": "", "posted": "",
                                   "url": "u3", "source": "Remotive"}], "2026-12-08 12:00", "Remote job boards")
        self.assertEqual([(r["job_id"], r["search"], r["source"]) for r in self.read()],
                         [("1", "", ""), ("2", "data analyst @ uae", ""), ("3", "Remote job boards", "Remotive")])

    def test_repair_is_done_once(self):
        self.write_mixed_file()
        lj.repair_csv(self.path)
        self.assertEqual(lj.repair_csv(self.path), 0)

    def test_appending_repairs_first(self):
        self.write_mixed_file()
        job = {"job_id": "3", "title": "Newest", "company": "", "location": "", "posted": "", "url": "u3",
               "search": "x"}
        lj.append_csv(self.path, [job], "2026-12-08 12:00", "x")
        self.assertEqual([r["title"] for r in self.read()], ["Old job", "New job", "Newest"])

    def test_a_missing_file_is_left_alone(self):
        self.assertEqual(lj.repair_csv(self.path), 0)
        self.assertFalse(self.path.exists())


class BuildParamsTest(unittest.TestCase):
    def test_seconds_override_the_named_window(self):
        self.assertEqual(lj.build_params("a", "b", "15m", seconds=3600)["f_TPR"], "r3600")
        self.assertEqual(lj.build_params("a", "b", "15m")["f_TPR"], "r900")


if __name__ == "__main__":
    unittest.main()
