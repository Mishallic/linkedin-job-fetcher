"""The desktop app's job list (jobs_store.py): new and read, delete with undo, and its start from jobs.csv."""

import csv
import shutil
import tempfile
import unittest
from pathlib import Path

from jobs_store import JobList
from linkedin_jobs import CSV_FIELDS


def job(i, **extra):
    return {"job_id": str(i), "title": f"Job {i}", "company": "Acme", "location": "Dubai", "posted": "",
            "url": f"https://example.com/{i}", "search": "s", "source": "LinkedIn", **extra}


class JobListTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "jobs.json"

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_new_jobs_go_on_top_marked_new_and_are_kept_between_runs(self):
        jobs = JobList(self.path)
        jobs.add([job(1)], "2026-12-08 10:00")
        jobs.add([job(3), job(2), job(1)], "2026-12-08 10:05")
        self.assertEqual([j["job_id"] for j in jobs.jobs], ["3", "2", "1"])
        self.assertTrue(all(j["is_new"] for j in jobs.jobs))
        self.assertEqual(JobList(self.path).jobs, jobs.jobs)

    def test_mark_read_and_new(self):
        jobs = JobList(self.path)
        jobs.add([job(1), job(2)], "t")
        jobs.set_new({"1"}, False)
        self.assertEqual([j["is_new"] for j in JobList(self.path).jobs], [False, True])
        jobs.set_new({"1", "2"}, True)
        self.assertTrue(all(j["is_new"] for j in jobs.jobs))

    def test_delete_and_undo_put_jobs_back_where_they_were(self):
        jobs = JobList(self.path)
        jobs.add([job(i) for i in range(1, 6)], "t")
        removed = jobs.delete({"2", "4"})
        self.assertEqual([j["job_id"] for j in JobList(self.path).jobs], ["1", "3", "5"])
        jobs.restore(removed)
        self.assertEqual([j["job_id"] for j in jobs.jobs], ["1", "2", "3", "4", "5"])

    def test_undo_after_a_check_found_more_brings_everything_back(self):
        jobs = JobList(self.path)
        jobs.add([job(i) for i in range(1, 6)], "t")
        removed = jobs.delete({"2", "4"})
        jobs.add([job(9)], "t2")  # a check finds a job before you click Undo
        jobs.restore(removed)
        self.assertEqual(sorted(j["job_id"] for j in jobs.jobs), ["1", "2", "3", "4", "5", "9"])
        self.assertEqual(jobs.jobs[0]["job_id"], "9")

    def test_starts_from_the_jobs_found_before(self):
        csv_path = self.dir / "jobs.csv"
        with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            w.writeheader()
            w.writerow({"found_at": "2026-10-15 14:40:01", "search": "a", "job_id": "1", "title": "Older",
                        "company": "", "location": "", "posted": "", "url": "u1"})
            w.writerow({"found_at": "2026-10-15 15:25", "search": "a", "job_id": "2", "title": "Newer",
                        "company": "", "location": "", "posted": "", "url": "u2", "source": "Remotive"})
        jobs = JobList(self.path, csv_path)
        self.assertEqual([(j["title"], j["is_new"], j["source"], j["found_at"]) for j in jobs.jobs],
                         [("Newer", False, "Remotive", "2026-10-15 15:25"), ("Older", False, "LinkedIn", "2026-10-15 14:40")])
        self.assertTrue(self.path.exists())


if __name__ == "__main__":
    unittest.main()
