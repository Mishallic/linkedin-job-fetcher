"""The desktop app's list of jobs, as Job Watch keeps it (android/.../Store.kt): newest first, each
new (a filled dot) or read (an empty circle), and deletable with undo.

It's saved in jobs.json. Deleted jobs leave the list but their ids stay with the checks' seen ids,
so they don't come back. jobs.csv stays as a log of every job found, which this list starts from
the first time.
"""

import csv
import json

KEEP = 500


class JobList:
    def __init__(self, path, csv_path=None):
        self.path = path
        try:
            self.jobs = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.jobs = self.from_csv(csv_path) if csv_path else []
            self.save()

    @staticmethod
    def from_csv(csv_path):
        """The jobs found before this list existed, newest first, all read."""
        try:
            with csv_path.open(newline="", encoding="utf-8-sig") as f:
                rows = list(csv.DictReader(f))
        except FileNotFoundError:
            return []
        jobs = {}
        for row in reversed(rows):
            if row.get("job_id") and row["job_id"] not in jobs:
                jobs[row["job_id"]] = {
                    "job_id": row["job_id"], "title": row.get("title", ""), "company": row.get("company", ""),
                    "location": row.get("location", ""), "posted": row.get("posted", ""), "url": row.get("url", ""),
                    "search": row.get("search", ""), "source": row.get("source") or "LinkedIn",
                    "found_at": (row.get("found_at") or "")[:16], "is_new": False}
        return list(jobs.values())[:KEEP]

    def save(self):
        self.jobs = self.jobs[:KEEP]
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.jobs, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def ids(self):
        return {job["job_id"] for job in self.jobs}

    def add(self, jobs, found_at):
        """Put new jobs on top, in the order given (newest first). Returns those added."""
        known = self.ids()
        added = [{**job, "found_at": found_at, "is_new": True} for job in jobs if job["job_id"] not in known]
        self.jobs = added + self.jobs
        self.save()
        return added

    def set_new(self, ids, is_new):
        """Mark jobs as new (dot) or read (no dot)."""
        for job in self.jobs:
            if job["job_id"] in ids:
                job["is_new"] = is_new
        self.save()

    def delete(self, ids):
        """Take jobs off the list. Returns them with their places, for restore."""
        removed = [(i, job) for i, job in enumerate(self.jobs) if job["job_id"] in ids]
        self.jobs = [job for job in self.jobs if job["job_id"] not in ids]
        self.save()
        return removed

    def restore(self, removed):
        """Undo delete: put the jobs back where they were."""
        known = self.ids()
        for index, job in sorted(removed, key=lambda r: r[0]):
            if job["job_id"] not in known:
                self.jobs.insert(min(index, len(self.jobs)), job)
                known.add(job["job_id"])
        self.save()
