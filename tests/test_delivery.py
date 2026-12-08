"""How long jobs take to be found, and how many are missed: the old desktop schedule against the new.

A simulated day: 4 searches, a job posted every 7 minutes on average (spread over the searches),
LinkedIn listing each job 0 to 4 minutes after it's posted, and the PC closed from 12:00 to 14:00.

The old schedule is modelled as it was in jobs_ui.py before this change: every 10 minutes, every
search, each asking for the last 15 minutes (f_TPR=r900). The new one is checker.tick.
"""

import random
import statistics
import unittest

from checker import PAGE_SIZE, State, Search, next_tick_at, tick

DAY = 24 * 3600
T0 = 1_800_000_000.0
SEARCHES = ["a", "b", "c", "d"]
CLOSED = (T0 + 12 * 3600, T0 + 14 * 3600)
OLD_INTERVAL, OLD_WINDOW = 600, 900


def make_postings(seed=7):
    rng = random.Random(seed)
    postings, t, n = [], T0, 0
    while t < T0 + DAY - 3600:
        t += rng.expovariate(1 / 420)
        n += 1
        postings.append({"job_id": str(n), "search": rng.choice(SEARCHES), "posted_at": t,
                         "listed_at": t + rng.uniform(0, 240)})
    return postings


class FakeLinkedIn:
    def __init__(self, postings):
        self.postings = postings

    def page(self, label, seconds, start, now):
        listed = [p for p in self.postings
                  if p["search"] == label and p["listed_at"] <= now and p["posted_at"] >= now - seconds]
        listed.sort(key=lambda p: -p["posted_at"])  # newest first
        return [{"job_id": p["job_id"], "title": "", "company": "", "location": "", "posted": "", "url": ""}
                for p in listed[start:start + PAGE_SIZE]]


def is_open(now):
    return not CLOSED[0] <= now < CLOSED[1]


def simulate_old(linkedin):
    found, now = {}, T0
    while now < T0 + DAY:
        if is_open(now):
            for label in SEARCHES:
                start = 0
                while True:
                    page = linkedin.page(label, OLD_WINDOW, start, now)
                    for job in page:
                        found.setdefault(job["job_id"], now)
                    if len(page) < PAGE_SIZE:
                        break
                    start += PAGE_SIZE
            now += OLD_INTERVAL
        else:
            now = CLOSED[1]  # the app is opened again and checks at once
    return found


def simulate_new(linkedin):
    found = {}
    state = State(searches=[Search(label, last_check=T0) for label in SEARCHES], remote_on=False, sites_on=False)
    now = T0
    while now < T0 + DAY:
        if is_open(now):
            current = now
            result = tick(state, now, lambda s, seconds, start: linkedin.page(s.label, seconds, start, current) or None)
            for job in result.jobs:
                found.setdefault(job["job_id"], now)
            now = next_tick_at(state, now)
        else:
            now = CLOSED[1]  # state was saved; the app opens again and carries on
    return found


def measure(postings, found):
    delays = sorted((found[p["job_id"]] - p["posted_at"]) / 60 for p in postings if p["job_id"] in found)
    open_jobs = [p for p in postings if is_open(p["posted_at"])]
    closed_jobs = [p for p in postings if not is_open(p["posted_at"])]
    return {
        "median": statistics.median(delays),
        "p90": delays[int(0.9 * (len(delays) - 1))],
        "missed_open": sum(p["job_id"] not in found for p in open_jobs),
        "missed_closed": sum(p["job_id"] not in found for p in closed_jobs),
        "closed_total": len(closed_jobs),
        "total": len(postings),
    }


class DeliveryTest(unittest.TestCase):
    def test_new_schedule_finds_jobs_sooner_and_misses_none(self):
        postings = make_postings()
        linkedin = FakeLinkedIn(postings)
        old = measure(postings, simulate_old(linkedin))
        new = measure(postings, simulate_new(linkedin))
        print(f"\n  {old['total']} jobs; {old['closed_total']} posted while the PC was closed")
        for name, m in (("before", old), ("after", new)):
            print(f"  {name:6}  posted to found: median {m['median']:.1f} min, 9 in 10 within {m['p90']:.1f} min;"
                  f" missed {m['missed_open']} while open, {m['missed_closed']} of {m['closed_total']} while closed")

        self.assertEqual(new["missed_open"], 0)
        self.assertEqual(new["missed_closed"], 0, "jobs posted while the PC was closed are found on reopening")
        self.assertGreater(old["missed_closed"], 0, "the old fixed 15-minute window missed them")
        self.assertLess(new["median"], old["median"])


if __name__ == "__main__":
    unittest.main()
