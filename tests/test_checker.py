"""The desktop app's checks (checker.py), run on a simulated clock against a fake LinkedIn.

Run from the repository root:  python -m unittest discover -s tests
"""

import unittest

from checker import (INTERVAL, MESSAGE_GAP, PAGE_SIZE, PAUSE, SPACING, TOLERANCE, Search, SlowDown, State,
                     next_search, next_tick_at, tick, window_seconds)

T0 = 1_800_000_000.0  # any fixed moment; the checks only compare times


def jobs(*ids):
    return [{"job_id": str(i), "title": f"Job {i}", "company": "", "location": "", "posted": "", "url": ""}
            for i in ids]


class FakeLinkedIn:
    """Answers each request from `answer(search, seconds, start, now)` and records it."""

    def __init__(self, answer=lambda search, seconds, start, now: []):
        self.answer = answer
        self.requests = []  # (now, label, seconds, start)
        self.now = T0

    def __call__(self, search, seconds, start):
        self.requests.append((self.now, search.label, seconds, start))
        return self.answer(search, seconds, start, self.now)


def make_state(*labels, last_check=T0):
    """LinkedIn only: the boards and sites have their own tests."""
    return State(searches=[Search(label, "", last_check=last_check) for label in labels],
                 remote_on=False, sites_on=False)


def run(state, linkedin, until, start=T0, messaging=False):
    """Run ticks at the times the app would (next_tick_at) from start until until. Returns the results."""
    now, results = start, []
    while now < until:
        linkedin.now = now
        results.append((now, tick(state, now, linkedin, messaging=messaging)))
        now = next_tick_at(state, now)
    return results


class SpacingTest(unittest.TestCase):
    def test_one_request_a_minute_and_each_search_every_five_minutes(self):
        state, linkedin = make_state("a", "b", "c", "d"), FakeLinkedIn()
        run(state, linkedin, until=T0 + 3600)

        times = [r[0] for r in linkedin.requests]
        self.assertGreaterEqual(min(b - a for a, b in zip(times, times[1:])), SPACING - TOLERANCE)
        for label in "abcd":
            mine = [r[0] for r in linkedin.requests if r[1] == label]
            gaps = [b - a for a, b in zip(mine, mine[1:])]
            self.assertTrue(all(abs(g - INTERVAL) <= TOLERANCE for g in gaps), (label, gaps))
        # 4 searches, each every 5 minutes, for an hour: 48 requests, not a burst of 4 every 10 minutes.
        self.assertEqual(len(linkedin.requests), 48)

    def test_check_now_keeps_the_spacing(self):
        state, linkedin = make_state("a", "b"), FakeLinkedIn()
        tick(state, T0, linkedin)
        result = tick(state, T0 + 20, linkedin, force=True)
        self.assertFalse(result.asked)
        self.assertIn("one search a minute", result.message)
        self.assertTrue(tick(state, T0 + SPACING, linkedin, force=True).asked)

    def test_check_now_asks_even_before_a_search_is_due(self):
        state, linkedin = make_state("a"), FakeLinkedIn()
        tick(state, T0, linkedin)
        self.assertFalse(tick(state, T0 + 2 * SPACING, linkedin).asked)  # not due for 5 minutes
        self.assertTrue(tick(state, T0 + 2 * SPACING, linkedin, force=True).asked)

    def test_a_new_search_goes_first(self):
        state = make_state("a", "b", "c")
        self.assertEqual(next_search(state.searches, T0, prefer="c").label, "c")

    def test_a_clock_set_back_does_not_stop_the_checks(self):
        state, linkedin = make_state("a"), FakeLinkedIn()
        tick(state, T0 + 86400, linkedin)  # saved under a clock a day ahead
        self.assertLessEqual(next_tick_at(state, T0), T0 + max(SPACING, INTERVAL))


class SlowDownTest(unittest.TestCase):
    def test_a_refusal_leaves_linkedin_alone_for_ten_minutes(self):
        refused_until = T0 + 15 * 60

        def answer(search, seconds, start, now):
            if now < refused_until:
                raise SlowDown()
            return []

        state, linkedin = make_state("a", "b", "c", "d"), FakeLinkedIn(answer)
        run(state, linkedin, until=T0 + 3600)
        refused = [r for r in linkedin.requests if r[0] < refused_until]
        # Before this change one refused round sent 16 requests, some 30 seconds apart.
        self.assertEqual([r[0] - T0 for r in refused], [0, PAUSE])
        self.assertGreater(len(linkedin.requests), 30, "checks carry on once LinkedIn answers")

    def test_a_refusal_keeps_the_window_and_page(self):
        calls = []

        def answer(search, seconds, start, now):
            calls.append((now - seconds, start))
            if len(calls) == 2:
                raise SlowDown()
            return jobs(*range(start, start + PAGE_SIZE))

        state = make_state("a", last_check=T0 - 3600)
        linkedin = FakeLinkedIn(answer)
        for now in (T0, T0 + SPACING, T0 + SPACING + PAUSE):
            linkedin.now = now
            tick(state, now, linkedin)
        self.assertEqual([start for _, start in calls], [0, PAGE_SIZE, PAGE_SIZE], "page 2 is asked for again")
        self.assertEqual(len({since for since, _ in calls}), 1, "the window still starts where it did")
        self.assertIn("20 new so far", state.searches[0].status)

    def test_check_now_may_try_again_during_the_pause(self):
        def answer(search, seconds, start, now):
            raise SlowDown()

        state, linkedin = make_state("a"), FakeLinkedIn(answer)
        tick(state, T0, linkedin)
        self.assertFalse(tick(state, T0 + 2 * SPACING, linkedin).asked)
        self.assertTrue(tick(state, T0 + 2 * SPACING, linkedin, force=True).asked)


class WindowTest(unittest.TestCase):
    def test_window_reaches_back_to_the_last_check(self):
        self.assertEqual(window_seconds(T0 - 3 * 3600, T0), 3 * 3600 + 5 * 60)
        self.assertEqual(window_seconds(T0 - 60, T0), 15 * 60)
        self.assertEqual(window_seconds(T0 - 5 * 86400, T0), 86400)

    def test_jobs_posted_while_the_app_was_closed_are_asked_for(self):
        state, linkedin = make_state("a", last_check=T0 - 3 * 3600), FakeLinkedIn()
        tick(state, T0, linkedin)
        self.assertEqual(linkedin.requests[0][2], 3 * 3600 + 5 * 60)
        self.assertEqual(state.searches[0].last_check, T0)

    def test_a_failed_check_keeps_the_window(self):
        def answer(search, seconds, start, now):
            raise ConnectionError("no network")

        state, linkedin = make_state("a", last_check=T0 - 3600), FakeLinkedIn(answer)
        tick(state, T0, linkedin)
        self.assertEqual(state.searches[0].last_check, T0 - 3600)
        self.assertIn("no network", state.searches[0].status)


class PagingTest(unittest.TestCase):
    def test_one_page_per_turn_until_the_last(self):
        def answer(search, seconds, start, now):
            return jobs(*range(start, min(start + PAGE_SIZE, 23)))

        state, linkedin = make_state("a", "b"), FakeLinkedIn(answer)
        found = []
        now = T0
        for _ in range(6):  # both searches read their pages, taking turns
            linkedin.now = now
            found += tick(state, now, linkedin).jobs
            now += SPACING
        a = [r for r in linkedin.requests if r[1] == "a"]
        self.assertEqual([r[3] for r in a], [0, 10, 20])
        self.assertEqual(len({j["job_id"] for j in found if j["search"] == "a"}), 23)
        self.assertEqual(state.searches[0].last_check, T0, "the next check looks back to the first page")
        self.assertEqual(state.searches[0].cursor, 0)

    def test_a_repeated_page_ends_the_check(self):
        def answer(search, seconds, start, now):
            return jobs(*range(10))  # LinkedIn repeating its last page

        state, linkedin = make_state("a"), FakeLinkedIn(answer)
        tick(state, T0, linkedin)
        result = tick(state, T0 + SPACING, linkedin)
        self.assertEqual(result.jobs, [])
        self.assertEqual(state.searches[0].cursor, 0)

    def test_jobs_already_seen_are_not_repeated(self):
        state = make_state("a")
        state.seen = {"1"}
        linkedin = FakeLinkedIn(lambda *a: jobs(1, 2))
        self.assertEqual([j["job_id"] for j in tick(state, T0, linkedin).jobs], ["2"])
        self.assertEqual(state.searches[0].found, 1)


class MessagesTest(unittest.TestCase):
    def test_messages_go_at_most_every_ten_minutes(self):
        counter = iter(range(10**6))
        state = make_state("a", "b", "c", "d")
        linkedin = FakeLinkedIn(lambda *a: jobs(next(counter)))
        results = run(state, linkedin, until=T0 + 3600, messaging=True)
        sends = [(now, r.send) for now, r in results if r.send]
        times = [now for now, _ in sends]
        self.assertGreaterEqual(min(b - a for a, b in zip(times, times[1:])), MESSAGE_GAP - TOLERANCE)
        sent = [j["job_id"] for _, send in sends for j in send]
        found = [j["job_id"] for _, r in results for j in r.jobs]
        self.assertEqual(sent, found[:len(sent)], "every job is sent once, in order")
        self.assertLessEqual(len(found) - len(sent), 10, "only the last 10 minutes are still queued")

    def test_check_now_sends_at_once(self):
        state = make_state("a", "b")
        linkedin = FakeLinkedIn(lambda search, *a: jobs(search.label))
        tick(state, T0, linkedin, messaging=True)
        self.assertEqual(len(tick(state, T0 + SPACING, linkedin, messaging=True).send), 0)
        state.alert_queue.append(jobs("x")[0])
        result = tick(state, T0 + 2 * SPACING, linkedin, force=True, messaging=True)
        self.assertEqual([j["job_id"] for j in result.send], ["b", "x"], "everything queued goes at once")
        self.assertEqual(state.alert_queue, [])

    def test_nothing_is_queued_while_messages_are_off(self):
        state = make_state("a")
        tick(state, T0, FakeLinkedIn(lambda *a: jobs(1)), messaging=False)
        self.assertEqual(state.alert_queue, [])


class SavedStateTest(unittest.TestCase):
    def test_a_search_saved_by_an_earlier_version_starts_now(self):
        search = Search.from_dict({"keywords": "data analyst", "location": "Dubai"}, T0)
        self.assertEqual((search.label, search.last_check, search.cursor), ("data analyst @ Dubai", T0, 0))

    def test_a_search_round_trips(self):
        search = Search("a", "b", last_check=T0, last_try=T0, cursor=10, last_page_ids=["1"])
        self.assertEqual(Search.from_dict(search.to_dict(), T0 + 99), search)

    def test_globals_round_trip(self):
        state = State(last_linkedin_at=T0, paused_until=T0 + PAUSE, alert_queue=jobs(1), jooble_key="K",
                      board_checks={"Jobicy": T0}, rounds=[{"started_at": T0}])
        copy = State()
        copy.load_globals(state.globals_dict())
        self.assertEqual(copy.globals_dict(), state.globals_dict())


if __name__ == "__main__":
    unittest.main()
