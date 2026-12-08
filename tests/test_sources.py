"""The remote job boards and job sites (sources.py): their real feeds, saved for Job Watch's tests and
read here too, which jobs are kept, how often each is read, and how they ride along on the checks."""

import json
import re
import threading
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

import sources
from checker import SPACING, Search, State, describe_round, next_tick_at, tick
from sources import country_of, in_place, is_open_to, parse_time, places_of, title_matches

SAMPLES = Path(__file__).resolve().parent.parent / "android" / "app" / "src" / "test" / "resources" / "remote"
NOW = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)
T = NOW.timestamp()
STARTING = [("software engineer", "Amman, Jordan"), ("software engineer", "United Arab Emirates"),
            ("data analyst", "United Arab Emirates"), ("software engineer", "Saudi Arabia"),
            ("data analyst", "Saudi Arabia")]


def sample(name):
    return (SAMPLES / name).read_text(encoding="utf-8")


def state_with(searches=STARTING, **kwargs):
    return State(searches=[Search(k, p, last_check=T) for k, p in searches], **kwargs)


class FakeHttp:
    """Answers from get_answer(url) / post_answer(url, body); records every request."""

    def __init__(self, get_answer=lambda url: (200, ""), post_answer=None):
        self.get_answer, self.post_answer = get_answer, post_answer
        self.requests, self.posts = [], []
        self.lock = threading.Lock()  # the boards are read side by side

    def get(self, url, headers=None):
        with self.lock:
            self.requests.append(url)
        return self.get_answer(url)

    def post(self, url, body, headers=None):
        with self.lock:
            self.posts.append((url, body))
        if self.post_answer is None:
            raise AssertionError(f"unexpected POST {url}")
        return self.post_answer(url, body)


def read(check, state, now, http):
    """Prepare and run a source's read the way tick does, and apply it."""
    run = check(state, now, http)
    if run is None:
        return [], None
    jobs, note, apply = run()
    apply(state)
    for job in jobs:
        state.seen.update((job["job_id"], job.pop("_dup")))
    return jobs, note


class FeedsTest(unittest.TestCase):
    def test_reads_each_boards_real_feed(self):
        boards = {
            "Remotive": sources.parse_remotive(sample("remotive.json")),
            "Remote OK": sources.parse_remote_ok(sample("remoteok.json")),
            "Himalayas": sources.parse_himalayas(sample("himalayas.json")),
            "Jobicy": sources.parse_jobicy(sample("jobicy.json")),
            "We Work Remotely": sources.parse_we_work_remotely(sample("weworkremotely.xml")),
        }
        for board, listings in boards.items():
            with self.subTest(board):
                self.assertTrue(listings)
                self.assertTrue(all(li.title.strip() and li.url.startswith("http") and li.source == board
                                    for li in listings))
                self.assertGreaterEqual(sum(li.posted_at > 0 for li in listings), len(listings) * 9 // 10)
                self.assertEqual(len(listings), len({li.id for li in listings}))
        self.assertTrue(all(li.company and ": " not in li.title for li in boards["We Work Remotely"]))

    def test_reads_reliefwebs_real_feed(self):
        listings = sources.parse_reliefweb(sample("reliefweb.xml"))
        self.assertEqual(len(listings), 3)
        self.assertTrue(all(re.fullmatch(r"reliefweb:\d+", li.id) and li.url.startswith("https://reliefweb.int/job/")
                            for li in listings))
        self.assertTrue(all(li.source == "ReliefWeb" and "Jordan" in li.where and li.company and li.posted_at > 0
                            for li in listings))
        self.assertEqual(listings[0].title, "Senior Research Officer - MSNA - Global, Based in Amman")
        self.assertEqual(listings[0].company, "IMPACT Initiatives")

    def test_reads_hacker_news_hiring_posts(self):
        self.assertEqual(sources.parse_hiring_thread(sample("hackernews-threads.json")), "49922569")
        posts = sources.parse_hacker_news(sample("hackernews.json"), "49922569", ["software engineer", "data analyst"])
        self.assertEqual(len(posts), 6, "the posts, not the replies to them")
        enveritas = next(p for p in posts if p.company.startswith("Enveritas"))
        self.assertEqual(enveritas.title, "Backend Software Engineer")
        self.assertEqual(enveritas.where, "Remote (Global)")
        self.assertEqual(enveritas.url, "https://news.ycombinator.com/item?id=" + enveritas.id.removeprefix("hn:"))
        self.assertTrue(all(p.source == "Hacker News" and p.posted_at > 0 for p in posts))


class RulesTest(unittest.TestCase):
    def test_matching_rules(self):
        self.assertTrue(title_matches("Senior Data Analyst (Remote)", "data analyst"))
        self.assertTrue(title_matches("Staff Software Engineer, Infrastructure", "software engineer"))
        self.assertFalse(title_matches("Data Analytics Engineer", "data analyst"))

        places = places_of([Search("a", "Amman, Jordan"), Search("b", "United Arab Emirates"), Search("c", "")])
        self.assertEqual(places, ["amman", "jordan", "united arab emirates", "uae"])
        self.assertTrue(is_open_to("Anywhere in the World", places))
        self.assertTrue(is_open_to("EMEA", places))
        self.assertTrue(is_open_to("UAE, Saudi Arabia", places))
        self.assertFalse(is_open_to("USA Only", places))
        self.assertFalse(is_open_to("", places))

    def test_times(self):
        self.assertEqual(parse_time("1792145168"), 1_792_145_168)
        self.assertEqual(parse_time("2026-10-16T07:31:07Z"), parse_time("Fri, 16 Oct 2026 07:31:07 +0000"))
        self.assertEqual(parse_time("2026-10-11T20:17:27+00:00"), parse_time("2026-10-11T20:17:27"))
        self.assertEqual(parse_time("soon"), 0)

    def test_places_know_their_country_and_cities(self):
        self.assertEqual(country_of("Amman, Jordan"), "Jordan")
        self.assertEqual(country_of("Amman"), "Jordan")
        self.assertEqual(country_of("Dubai"), "United Arab Emirates")
        self.assertEqual(country_of("saudi arabia"), "Saudi Arabia")
        self.assertEqual(country_of("berlin, germany"), "Germany", "a place it doesn't know is taken as a country")
        self.assertIsNone(country_of(""))
        self.assertIsNone(country_of("Remote"))
        self.assertTrue(in_place("Riyadh", "Saudi Arabia"))
        self.assertTrue(in_place("Abu Dhabi, UAE", "United Arab Emirates"))
        self.assertFalse(in_place("Dubai", "Saudi Arabia"))
        self.assertTrue(in_place("London", ""), "a search without a place takes jobs anywhere")


class BoardsTest(unittest.TestCase):
    def test_finds_your_remote_jobs_once_and_credits_the_board(self):
        an_hour_ago = (NOW - timedelta(hours=1)).replace(tzinfo=None).isoformat()  # Remotive's dates have no offset
        two_hours_ago = format_datetime(NOW - timedelta(hours=2))
        remotive = json.dumps({"jobs": [
            {"id": 1, "title": "Senior Software Engineer", "company_name": "Initech",
             "candidate_required_location": "Worldwide", "publication_date": an_hour_ago,
             "url": "https://remotive.com/remote-jobs/1"},
            {"id": 2, "title": "Software Engineer", "company_name": "Globex",
             "candidate_required_location": "USA Only", "publication_date": an_hour_ago,
             "url": "https://remotive.com/remote-jobs/2"},
            {"id": 3, "title": "Marketing Manager", "company_name": "Hooli",
             "candidate_required_location": "Worldwide", "publication_date": an_hour_ago,
             "url": "https://remotive.com/remote-jobs/3"}]})
        wwr = f"""<rss><channel>
            <item><title>Initech: Senior Software Engineer</title><region>Anywhere in the World</region>
              <pubDate>{two_hours_ago}</pubDate><link>https://weworkremotely.com/remote-jobs/initech</link></item>
            <item><title>Umbrella: Data Analyst</title><region>EMEA</region>
              <pubDate>{two_hours_ago}</pubDate><link>https://weworkremotely.com/remote-jobs/umbrella</link></item>
            </channel></rss>"""

        def answer(url):
            if "remotive.com" in url:
                return 200, remotive
            if "weworkremotely.com" in url:
                return 200, wwr
            if "remoteok.com" in url:
                return 200, '[{"legal": "API terms"}]'
            if "jobicy.com" in url:
                return 200, '{"jobs": []}'
            return 503, ""  # Himalayas (and Hacker News) are down this time

        state, http = state_with(), FakeHttp(answer)
        found, _ = read(sources.check_boards, state, T, http)
        # Globex is US-only, Hooli isn't one of your positions, and Initech's job is on two boards.
        self.assertEqual({f"{j['title']} @ {j['company']} via {j['source']}" for j in found},
                         {"Senior Software Engineer @ Initech via Remotive", "Data Analyst @ Umbrella via We Work Remotely"})
        self.assertTrue(all(j["search"] == sources.BOARDS_LABEL and j["url"].startswith("https://") for j in found))
        self.assertEqual(sum("remotive.com" in u for u in http.requests), 1, "Remotive: one request per read")
        self.assertIn("2 new", state.remote_status)
        self.assertIn("couldn't reach Himalayas", state.remote_status)

        later = T + 6 * 3600  # every board is due again
        self.assertEqual(read(sources.check_boards, state, later, http)[0], [], "the same listings aren't announced twice")
        self.assertEqual(sum("remotive.com" in u for u in http.requests), 2)

    def test_each_board_is_read_as_often_as_its_terms_allow(self):
        state, http = state_with(), FakeHttp()

        def boards_read(now):
            http.requests.clear()
            read(sources.check_boards, state, now, http)
            return {urlparse(u).hostname.removeprefix("www.") for u in http.requests}

        unlimited = {"weworkremotely.com", "himalayas.app", "remoteok.com"}
        hourly = {"jobicy.com", "hn.algolia.com"}
        everything = unlimited | hourly | {"remotive.com"}
        self.assertEqual(boards_read(T), everything, "the first read reads every board")
        self.assertEqual(boards_read(T + 1), set(), "and none again straight away")
        self.assertEqual(boards_read(T + 600), unlimited, "ten minutes on: the boards without a limit")
        self.assertEqual(boards_read(T + 3600), unlimited | hourly, "an hour on: Jobicy and Hacker News too")
        self.assertEqual(boards_read(T + 6 * 3600), everything, "six hours on: Remotive too")

    def test_hacker_news_posts_open_to_your_region_and_later_reads_ask_only_for_newer_ones(self):
        posts = re.sub(r'"created_at_i": \d+', f'"created_at_i": {int(T - 3600)}', sample("hackernews.json"))

        def answer(url):
            if "author_whoishiring" in url:
                return 200, sample("hackernews-threads.json")
            if "story_49922569" in url:
                return 200, posts
            return 200, ""  # the other boards have nothing this time

        state, http = state_with(), FakeHttp(answer)
        found = [j for j in read(sources.check_boards, state, T, http)[0] if j["source"] == "Hacker News"]
        # Buoyant and All Gravy hire in Europe, NeuralFrame in the US; Treat Health and Irash Tech aren't your positions.
        self.assertEqual([f"{j['title']} @ {j['company']}" for j in found],
                         ["Backend Software Engineer @ Enveritas (YC S18, non-profit)"])

        read(sources.check_boards, state, T + 3600, http)
        self.assertEqual(sum("author_whoishiring" in u for u in http.requests), 1, "the thread is looked up once a day")
        first, second = [int(re.search(r"created_at_i>(\d+)", u).group(1)) for u in http.requests if "story_49922569" in u]
        self.assertGreater(second - first, 5 * 86400, "the first read looks back a week, the next only past the last")

    def test_turned_off_sends_no_requests(self):
        state = state_with(remote_on=False)
        self.assertIsNone(sources.check_boards(state, T, FakeHttp()))
        self.assertIsNone(sources.boards_next_due(state))


class SitesTest(unittest.TestCase):
    def reliefweb(self):
        an_hour_ago = format_datetime(NOW - timedelta(hours=1))
        return re.sub(r"<pubDate>[^<]*</pubDate>", f"<pubDate>{an_hour_ago}</pubDate>", sample("reliefweb.xml"))

    def jooble(self):
        return sample("jooble.json").replace("UPDATED", (NOW - timedelta(hours=1)).replace(tzinfo=None).isoformat())

    def test_reliefweb_is_asked_only_for_your_positions_in_your_countries(self):
        url = sources.reliefweb_url(state_with().searches)
        self.assertEqual(unquote(url.split("search=", 1)[1]),
                         'country.exact:("Jordan" OR "United Arab Emirates" OR "Saudi Arabia") AND '
                         'title:((software AND engineer) OR (data AND analyst))')
        self.assertIsNone(sources.reliefweb_url([Search("data analyst", "")]), "no place, no ReliefWeb")

    def test_reliefweb_jobs_are_filed_under_the_search_they_match_and_read_hourly(self):
        state = state_with([("research officer", "Amman, Jordan"), ("finance officer", "Jordan"),
                            ("software engineer", "Dubai")], remote_on=False)
        http = FakeHttp(lambda url: (200, self.reliefweb() if "reliefweb.int" in url else ""))
        found, _ = read(sources.check_sites, state, T, http)
        self.assertEqual({j["title"]: j["search"] for j in found}, {
            "Senior Research Officer - MSNA - Global, Based in Amman": "research officer @ Amman, Jordan",
            "Finance Officer-National position": "finance officer @ Jordan",
            "Senior Research Monitoring Evaluation and Learning Officer": "research officer @ Amman, Jordan",
        })
        self.assertTrue(all(j["source"] == "ReliefWeb" for j in found))
        self.assertEqual(len(http.requests), 1)
        self.assertIn("3 new of 3 found", state.site_status["ReliefWeb"])

        self.assertEqual(read(sources.check_sites, state, T + 60, http)[0], [], "read at most hourly")
        self.assertEqual(len(http.requests), 1)
        self.assertEqual(read(sources.check_sites, state, T + 3600, http)[0], [], "nothing is announced twice")
        self.assertEqual(len(http.requests), 2)

    def test_jooble_needs_a_key_and_is_asked_for_one_search_per_check(self):
        state = state_with([("software engineer", "United Arab Emirates"), ("data analyst", "Saudi Arabia")],
                           remote_on=False)
        state.seen.add(sources.duplicate_key("Senior Software Engineer", "Acme"))  # found on LinkedIn already
        http = FakeHttp(lambda url: (200, "<rss><channel></channel></rss>"),
                        lambda url, body: (200, self.jooble()))
        read(sources.check_sites, state, T, http)
        self.assertEqual(http.posts, [], "no key, no Jooble")

        state.jooble_key = "KEY-123"
        state.site_checks.clear()
        found, _ = read(sources.check_sites, state, T, http)
        self.assertEqual(len(http.posts), 1)
        self.assertEqual(http.posts[0][0], "https://jooble.org/api/KEY-123")
        body = json.loads(http.posts[0][1])
        self.assertEqual((body["keywords"], body["location"]), ("software engineer", "United Arab Emirates"))
        # Acme's job is on LinkedIn already, Globex's is in Riyadh, and Hooli's isn't a software engineer's.
        self.assertEqual([f"{j['title']} @ {j['company']}, {j['location']}" for j in found],
                         ["Software Engineer (Backend) @ Initech, Abu Dhabi"])
        self.assertEqual((found[0]["search"], found[0]["source"]), ("software engineer @ United Arab Emirates", "Jooble"))

        read(sources.check_sites, state, T + 60, http)
        self.assertEqual(len(http.posts), 2, "the next check asks for the other search")
        self.assertEqual(json.loads(http.posts[1][1])["keywords"], "data analyst")
        read(sources.check_sites, state, T + 120, http)
        self.assertEqual(len(http.posts), 2, "both were asked within the hour")

    def test_a_key_jooble_refuses_is_reported(self):
        state = state_with(jooble_key="WRONG", remote_on=False)
        http = FakeHttp(lambda url: (200, "<rss><channel></channel></rss>"), lambda url, body: (403, ""))
        self.assertEqual(read(sources.check_sites, state, T, http)[0], [])
        self.assertIn("didn't accept the API key", state.site_status["Jooble"])

    def test_turned_off_nothing_is_read(self):
        state = state_with(sites_on=False, jooble_key="KEY")
        self.assertIsNone(sources.check_sites(state, T, FakeHttp()))
        self.assertIsNone(sources.sites_next_due(state))


class RideAlongTest(unittest.TestCase):
    def test_the_boards_and_sites_ride_along_on_the_checks(self):
        state, http = state_with(), FakeHttp()
        result = tick(state, T, lambda search, seconds, start: [], http=http)
        self.assertTrue(result.asked)
        self.assertTrue(any("reliefweb.int" in u for u in http.requests), "a check reads ReliefWeb when it's due")
        self.assertTrue(any("remoteok.com" in u for u in http.requests), "and the boards")
        self.assertIn("Job boards: 0 new", result.note)
        self.assertIn("Job sites: 0 new", result.note)
        self.assertEqual(sources.sites_next_due(state), T + 3600, "ReliefWeb is due again an hour later")
        self.assertLessEqual(next_tick_at(state, T), T + 5 * 60)

    def test_a_job_found_on_linkedin_is_not_announced_again_from_a_site(self):
        state = state_with([("software engineer", "United Arab Emirates")], remote_on=False, jooble_key="K")
        linkedin = [{"job_id": "41", "title": "Senior Software Engineer", "company": "Acme", "location": "Dubai",
                     "posted": "", "url": "https://www.linkedin.com/jobs/view/41/"}]
        tick(state, T, lambda search, seconds, start: linkedin, http=FakeHttp())  # LinkedIn finds Acme's job
        state.site_checks.clear()
        http = FakeHttp(lambda url: (200, "<rss><channel></channel></rss>"), lambda url, body: (200, self_jooble()))
        result = tick(state, T + SPACING, lambda search, seconds, start: [], http=http)
        self.assertEqual([j["company"] for j in result.jobs], ["Initech"])

    def test_every_tick_is_in_the_history(self):
        state = state_with(remote_on=False, sites_on=False)
        tick(state, T, lambda *a: [], trigger="Check now button", clock=lambda: T + 3)
        tick(state, T + 400, lambda *a: [], due=T + 300)
        newest, oldest = state.rounds
        self.assertEqual((oldest["trigger"], oldest["finished_at"] - oldest["started_at"]), ("Check now button", 3))
        self.assertIn("LinkedIn, software engineer @ Amman, Jordan", oldest["result"])
        self.assertTrue(describe_round(newest)[4], "a timer check that ran 100 s late is marked late")
        self.assertIn("2 min late", describe_round(newest)[1])
        self.assertEqual(describe_round({**newest, "finished_at": 0})[2], "unfinished")


def self_jooble():
    return sample("jooble.json").replace("UPDATED", (NOW - timedelta(hours=1)).replace(tzinfo=None).isoformat())


if __name__ == "__main__":
    unittest.main()
