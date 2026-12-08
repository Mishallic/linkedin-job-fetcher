"""Job sources besides LinkedIn, the same as Job Watch's (android/.../RemoteBoards.kt, JobSites.kt, Places.kt).

Remote job boards, through their official feeds: We Work Remotely, Himalayas, Remote OK, Jobicy and
Remotive, plus the posts in Hacker News's monthly "Who is hiring?" thread (through its official
search API). They keep jobs whose title names one of your positions and that are open worldwide
or to the places in your searches (or to EMEA, the Middle East or the GCC). The boards' terms ask
apps to link to the original listing and name the board, so every job keeps its URL and source.
Each board is read only as often as its terms allow.

Job sites that search by position and place, like LinkedIn: ReliefWeb (UN OCHA; no key) and Jooble
(with your own free API key), each read at most hourly. Their jobs are filed under the search
they answer. A job already found elsewhere isn't announced again.

Nothing here keeps state of its own or opens connections itself. A check takes what it needs from
checker.State, reads through the http object it's given, and returns the new jobs with a function
that records the read in the state, so reads can run side by side with LinkedIn's and the tests
can use canned answers.
"""

import json
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from urllib.parse import quote

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) JobWatch-Desktop"
BOARDS_LABEL = "Remote job boards"
UNLIMITED = 10 * 60  # boards with no limit of their own: every 10 minutes
SITE_GAP = 60 * 60  # ReliefWeb asks feed readers to wait an hour; Jooble, one search per hour each
FIRST_CHECK_DAYS = 7  # the first read shows the past week's jobs
MAX_AGE_DAYS = 14
DAY = 86400
HN_SEARCH = "https://hn.algolia.com/api/v1/search_by_date"
RELIEFWEB = "ReliefWeb"
JOOBLE = "Jooble"
JOOBLE_KEY_PAGE = "https://jooble.org/api/about"

# A board's listing qualifies when it's open to everyone, to a region that includes yours,
# or names a place from your searches.
OPEN_TO_ALL = ["worldwide", "anywhere", "global", "emea", "middle east", "mena", "gcc"]
ALIASES = {"united arab emirates": ["uae"], "saudi arabia": ["ksa"]}

COUNTRIES = {
    "Jordan": ["jordan", "amman", "irbid", "zarqa", "aqaba"],
    "United Arab Emirates": ["united arab emirates", "uae", "emirates", "dubai", "abu dhabi", "sharjah", "ajman",
                             "al ain", "ras al khaimah", "fujairah", "umm al quwain"],
    "Saudi Arabia": ["saudi arabia", "saudi", "ksa", "riyadh", "jeddah", "dammam", "khobar", "al khobar", "dhahran",
                     "jubail", "mecca", "makkah", "medina", "madinah", "tabuk", "neom"],
    "Qatar": ["qatar", "doha"],
    "Kuwait": ["kuwait"],
    "Bahrain": ["bahrain", "manama"],
    "Oman": ["oman", "muscat"],
    "Egypt": ["egypt", "cairo", "alexandria", "giza"],
    "Lebanon": ["lebanon", "beirut"],
}
NOT_PLACES = {"remote", "anywhere", "worldwide", "global"}
QUERY_WORDS = {"and", "or", "not"}


@dataclass
class Listing:
    id: str
    title: str
    company: str
    where: str
    posted_at: float  # epoch seconds; 0 = unknown
    url: str
    source: str


# ---------- text, times and places ----------

def clean_text(html):
    """Text from a bit of HTML: tags dropped, entities decoded, spaces collapsed."""
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html or ""))).strip()


def parse_time(value):
    """The boards use ISO dates with and without offsets, epoch seconds, and RSS dates. 0 = unknown."""
    text = str(value or "").strip()
    if not text:
        return 0.0
    if text.lstrip("-").isdigit():
        n = int(text)
        return n / 1000 if n >= 100_000_000_000 else float(n)
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            moment = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def title_matches(title, position):
    """Every word of the position appears in the title: "data analyst" matches "Senior Data Analyst"."""
    words = [w for w in position.lower().split() if len(w) > 1]
    text = title.lower()
    return bool(words) and all(w in text for w in words)


def places_of(searches):
    """The places named in your searches: "Amman, Jordan" gives "amman" and "jordan"."""
    places = []
    for search in searches:
        for part in search.location.lower().split(","):
            part = part.strip()
            if part:
                places += [part] + ALIASES.get(part, [])
    return list(dict.fromkeys(places))


def _names_in(names, text):
    text = text.lower()
    return any(re.search(rf"\b{re.escape(name)}\b", text) for name in names)


def is_open_to(where, places):
    return _names_in(OPEN_TO_ALL + list(places), where)


def duplicate_key(title, company):
    """The same job is often on several boards and sites: this matches them up."""
    return "dup:" + re.sub(r"[^a-z0-9|]", "", f"{title}|{company}".lower())


def _parts(place):
    return [p.strip() for p in place.lower().split(",") if p.strip()]


def country_of(place):
    """The country a search's place is in: "Amman, Jordan" and "Amman" both give Jordan. None for no place.
    A place it doesn't know is taken as a country name as typed."""
    parts = _parts(place)
    if not parts or parts[-1] in NOT_PLACES:
        return None
    for country, names in COUNTRIES.items():
        if any(p in names for p in parts):
            return country
    return " ".join(w[:1].upper() + w[1:] for w in parts[-1].split(" "))


def in_place(location, place):
    """Whether a job's location is in a search's place: it names a part of the place, its country,
    or one of that country's cities. A search without a place takes jobs anywhere."""
    names = _parts(place)
    if not names:
        return True
    return _names_in(names + COUNTRIES.get(country_of(place), []), location)


def positions_of(searches):
    """The positions your searches look for, e.g. "software engineer" and "data analyst"."""
    return list(dict.fromkeys(s.keywords.strip().lower() for s in searches if s.keywords.strip()))


def posted_date(ts):
    return datetime.fromtimestamp(ts, timezone.utc).date().isoformat() if ts > 0 else ""


# ---------- reading the feeds ----------

def rss_items(rss):
    """Each <item> of an RSS feed as {tag: text}, entities decoded. Lenient like a pull parser:
    undeclared namespaces and stray markup in a feed don't stop it."""
    items = []
    for body in re.findall(r"<item\b[^>]*>(.*?)</item>", rss, re.S):
        fields = {}
        for tag, text in re.findall(r"<([\w:]+)\b[^>]*>(.*?)</\1>", body, re.S):
            text = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", text, flags=re.S)
            fields.setdefault(tag, unescape(text))
        items.append(fields)
    return items


def parse_remotive(text):
    return [Listing(f"remotive:{j.get('id')}", j.get("title", ""), j.get("company_name", ""),
                    j.get("candidate_required_location", ""), parse_time(j.get("publication_date")), j.get("url", ""),
                    "Remotive") for j in json.loads(text)["jobs"]]


def parse_remote_ok(text):
    return [Listing(f"remoteok:{j.get('id')}", j.get("position", ""), j.get("company", ""), j.get("location", ""),
                    parse_time(j.get("date")), j.get("url", ""), "Remote OK")
            for j in json.loads(text) if isinstance(j, dict) and "position" in j]


def parse_himalayas(text):
    listings = []
    for j in json.loads(text)["jobs"]:
        places = ", ".join(j.get("locationRestrictions") or [])
        listings.append(Listing(f"himalayas:{j.get('guid') or j.get('applicationLink', '')}", j.get("title", ""),
                                j.get("companyName", ""), places or "Worldwide",  # no restriction = worldwide
                                parse_time(j.get("pubDate")), j.get("applicationLink", ""), "Himalayas"))
    return listings


def parse_jobicy(text):
    return [Listing(f"jobicy:{j.get('id')}", j.get("jobTitle", ""), j.get("companyName", ""), j.get("jobGeo", ""),
                    parse_time(j.get("pubDate")), j.get("url", ""), "Jobicy") for j in json.loads(text).get("jobs") or []]


def parse_we_work_remotely(rss):
    """RSS where each title reads "Company: Role"."""
    listings = []
    for item in rss_items(rss):
        company, _, role = item.get("title", "").strip().partition(": ")
        if not role:
            company, role = "", company
        link = item.get("link", "").strip()
        listings.append(Listing(f"wwr:{item.get('guid', '').strip() or link}", role, company,
                                item.get("region", "").strip(), parse_time(item.get("pubDate")), link,
                                "We Work Remotely"))
    return listings


def parse_hiring_thread(text):
    """The newest "Who is hiring?" thread among the latest posts of the account that opens them."""
    for hit in json.loads(text).get("hits") or []:
        if "who is hiring" in hit.get("title", "").lower():
            return str(hit.get("objectID"))
    return None


def parse_hacker_news(text, thread, positions):
    """The thread's posts, not the replies to them. By the thread's rules a post's first line reads
    "Company | Role | Location | ...": the role is the part naming one of your positions."""
    listings = []
    for hit in json.loads(text).get("hits") or []:
        if str(hit.get("parent_id")) != thread:
            continue
        first = clean_text((hit.get("comment_text") or "").split("<p>")[0])
        parts = [p.strip() for p in first.split("|") if p.strip()]
        if len(parts) < 2:
            continue
        role = next((p for p in parts[1:] if any(title_matches(p, pos) for pos in positions)), parts[1])
        company = re.sub(r"\(?https?://\S+\)?", "", parts[0]).strip()
        where = " · ".join(p for p in parts[1:] if p != role and not p.startswith("http"))
        hid = str(hit.get("objectID"))
        listings.append(Listing(f"hn:{hid}", role, company, where, float(hit.get("created_at_i") or 0),
                                f"https://news.ycombinator.com/item?id={hid}", "Hacker News"))
    return listings


def parse_reliefweb(rss):
    """ReliefWeb's RSS: the country and organization are lines in each item's description."""
    listings = []
    for item in rss_items(rss):
        link = item.get("link", "").strip()
        description = item.get("description", "")

        def line(label):
            match = re.search(label + r": ([^<]+)", description)
            return match.group(1).strip() if match else ""

        match = re.search(r"/job/(\d+)", link)
        listings.append(Listing(f"reliefweb:{match.group(1) if match else link}", item.get("title", "").strip(),
                                line("Organi[sz]ation"), line("Countr(?:y|ies)"), parse_time(item.get("pubDate")),
                                link, RELIEFWEB))
    return listings


def parse_jooble(text):
    """Jooble's answer: {"totalCount": n, "jobs": [{"id", "title", "company", "location", "link", "updated"}]}."""
    listings = []
    for j in json.loads(text).get("jobs") or []:
        link = j.get("link", "")
        jid = j.get("id")
        jid = str(jid) if jid not in (None, "") else link
        listings.append(Listing(f"jooble:{jid}", j.get("title", ""), j.get("company", ""), j.get("location", ""),
                                parse_time(j.get("updated")), link, JOOBLE))
    return listings


# ---------- the boards ----------

def _get(http, url):
    status, text = http.get(url, {"User-Agent": USER_AGENT})
    if status != 200:
        raise RuntimeError(f"HTTP {status}")
    return text


@dataclass
class Board:
    name: str
    gap: int  # the least time its terms allow between two reads, in seconds
    read: object  # read(http, positions, since, hn) -> [Listing]


def _read_hacker_news(http, positions, since, hn, now):
    """This month's thread's posts since the last read (with an hour's overlap, in case a read failed).
    hn caches the thread, looked up at most once a day: {"thread", "looked_up"}."""
    if not hn.get("thread") or not 0 <= now - hn.get("looked_up", 0) < DAY:
        thread = parse_hiring_thread(_get(http, f"{HN_SEARCH}?tags=story,author_whoishiring&hitsPerPage=3"))
        if not thread:
            raise RuntimeError('no "Who is hiring?" thread')
        hn.update(thread=thread, looked_up=now)
    start = int(max(since - 3600, now - FIRST_CHECK_DAYS * DAY))
    url = f"{HN_SEARCH}?tags=comment,story_{hn['thread']}&hitsPerPage=1000&numericFilters=created_at_i>{start}"
    return parse_hacker_news(_get(http, url), hn["thread"], positions)


BOARDS = [
    Board("We Work Remotely", UNLIMITED,
          lambda http, pos, since, hn, now: parse_we_work_remotely(_get(http, "https://weworkremotely.com/remote-jobs.rss"))),
    Board("Himalayas", UNLIMITED, lambda http, pos, since, hn, now: [
        listing for p in pos
        for listing in parse_himalayas(_get(http, f"https://himalayas.app/jobs/api/search?q={quote(p)}&worldwide=true"))]),
    Board("Remote OK", UNLIMITED, lambda http, pos, since, hn, now: parse_remote_ok(_get(http, "https://remoteok.com/api"))),
    Board("Jobicy", 3600,
          lambda http, pos, since, hn, now: parse_jobicy(_get(http, "https://jobicy.com/api/v2/remote-jobs?count=100"))),
    Board("Remotive", 6 * 3600,
          lambda http, pos, since, hn, now: parse_remotive(_get(http, "https://remotive.com/api/remote-jobs?limit=150"))),
    Board("Hacker News", 3600, _read_hacker_news),  # new posts trickle in; hourly is plenty
]


def boards_next_due(state):
    """When the next board is due, or None while the boards aren't being read."""
    if not state.remote_on or not positions_of(state.searches):
        return None
    return min(state.board_checks.get(b.name, state.remote_last_check) + b.gap for b in BOARDS)


def _side_by_side(calls):
    """Run each call on its own thread; return [(result, error)] in order."""
    results = [(None, None)] * len(calls)

    def run(i, call):
        try:
            results[i] = (call(), None)
        except Exception as exc:
            results[i] = (None, exc)

    threads = [threading.Thread(target=run, args=(i, c), daemon=True) for i, c in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def check_boards(state, now, http):
    """Prepare a read of the boards that are due: notes the reads in state and takes what the read
    needs, so the read can run on another thread while LinkedIn is asked. Returns None when no board
    is due, else read(), which returns (jobs, note, apply); apply(state) records how the read went."""
    positions = positions_of(state.searches)
    if not state.remote_on or not positions:
        return None
    due = [b for b in BOARDS if now - state.board_checks.get(b.name, state.remote_last_check) >= b.gap]
    if not due:
        return None
    since = {b.name: state.board_checks.get(b.name, 0) for b in due}
    # Note the reads before making them, so each board's limit holds even if this one is cut short.
    state.board_checks.update({b.name: now for b in due})
    places, seen, first = places_of(state.searches), set(state.seen), state.remote_last_check == 0
    hn = dict(state.hn)
    return lambda: _read_boards(due, http, positions, since, hn, now, places, seen, first)


def _read_boards(due, http, positions, since, hn, now, places, seen, first):
    results = _side_by_side([lambda b=b: b.read(http, positions, since[b.name], hn, now) for b in due])
    failed = [b.name for b, (_, error) in zip(due, results) if error is not None]
    listings = [listing for found, _ in results for listing in found or []]

    oldest = now - (FIRST_CHECK_DAYS if first else MAX_AGE_DAYS) * DAY
    fresh = []
    for listing in sorted(listings, key=lambda li: -li.posted_at):
        title, company = clean_text(listing.title), clean_text(listing.company)
        dup = duplicate_key(title, company)
        if (listing.id in seen or dup in seen or not listing.url.startswith("http")
                or 0 < listing.posted_at < oldest or not any(title_matches(title, p) for p in positions)
                or not is_open_to(listing.where, places)):
            continue
        seen.update((listing.id, dup))
        fresh.append({"job_id": listing.id, "title": title, "company": company,
                      "location": listing.where or "Remote", "posted": posted_date(listing.posted_at),
                      "url": listing.url, "search": BOARDS_LABEL, "source": listing.source,
                      "_dup": dup})
    unreachable = f" (couldn't reach {', '.join(failed)}; trying again later)" if failed else ""

    def apply(s):
        s.remote_last_check = now
        s.remote_status = f"Checked at {_hhmm(now)}: {len(fresh)} new{unreachable}"
        s.hn = hn
    note = f"Job boards: {len(fresh)} new" + (f" (couldn't reach {', '.join(failed)})" if failed else "")
    return fresh, note, apply


# ---------- the job sites ----------

def _query_words(position):
    """A position's words for ReliefWeb's search: "data analyst" gives data AND analyst."""
    return [w for w in re.split(r"[^\w]+", position.lower()) if len(w) > 1 and w not in QUERY_WORDS]


def reliefweb_url(searches):
    """ReliefWeb's job feed, asked only for your positions in your searches' countries, so its answer is
    small. None when no search names a place."""
    countries = list(dict.fromkeys(c for c in (country_of(s.location) for s in searches) if c))
    positions = []
    for s in searches:
        words = _query_words(s.keywords)
        if words and words not in positions:
            positions.append(words)
    if not countries or not positions:
        return None
    query = ("country.exact:(" + " OR ".join(f'"{c}"' for c in countries) + ") AND title:("
             + " OR ".join("(" + " AND ".join(p) + ")" for p in positions) + ")")
    return "https://reliefweb.int/jobs/rss.xml?search=" + quote(query, safe="")


def _jooble_key(search):
    return f"{JOOBLE}|{search.label}"


def _site_due(state, key, now):
    return now - min(state.site_checks.get(key, 0), now) >= SITE_GAP


def sites_next_due(state):
    """When the next site read is due, or None while the sites aren't being read."""
    if not state.sites_on or not state.searches:
        return None
    keys = ([RELIEFWEB] if reliefweb_url(state.searches) else []) + (
        [_jooble_key(s) for s in state.searches] if state.jooble_key.strip() else [])
    return min((state.site_checks.get(k, 0) + SITE_GAP for k in keys), default=None)


def _read_reliefweb(http, searches):
    listings = parse_reliefweb(_get(http, reliefweb_url(searches)))
    found = []
    for listing in listings:
        match = next((s for s in searches if title_matches(listing.title, s.keywords)
                      and in_place(listing.where, s.location)), None)
        if match:
            found.append((match, listing))
    return found


def _read_jooble(http, key, search):
    body = json.dumps({"keywords": search.keywords, "location": search.location})
    status, text = http.post(f"https://jooble.org/api/{quote(key.strip(), safe='')}", body,
                             {"Content-Type": "application/json", "User-Agent": USER_AGENT})
    if status in (401, 403):
        raise RuntimeError(f"Jooble didn't accept the API key (HTTP {status})")
    if status != 200:
        raise RuntimeError(f"HTTP {status}")
    try:
        return [(search, listing) for listing in parse_jooble(text)]
    except (ValueError, AttributeError):
        raise RuntimeError("Jooble's answer wasn't in the format its API documents")


def check_sites(state, now, http):
    """Prepare a read of the sites that are due: ReliefWeb, and Jooble for the search it read longest
    ago. Returns None or read(), like check_boards."""
    if not state.sites_on or not state.searches:
        return None
    searches = list(state.searches)
    due = []  # (key, site, search or None, read)
    if reliefweb_url(searches) and _site_due(state, RELIEFWEB, now):
        due.append((RELIEFWEB, RELIEFWEB, None, lambda: _read_reliefweb(http, searches)))
    key = state.jooble_key.strip()
    if key:
        waiting = [s for s in searches if _site_due(state, _jooble_key(s), now)]
        if waiting:
            s = min(waiting, key=lambda s: state.site_checks.get(_jooble_key(s), 0))
            due.append((_jooble_key(s), JOOBLE, s, lambda s=s: _read_jooble(http, key, s)))
    if not due:
        return None
    first = {k: k not in state.site_checks for k, *_ in due}
    state.site_checks.update({k: now for k, *_ in due})  # before reading: each site's hour holds
    return lambda: _read_sites(due, now, first, set(state.seen))


def _read_sites(due, now, first, seen):
    results = _side_by_side([read for *_, read in due])

    fresh, status, failed = [], {}, []
    for (key_, site, search, _), (found, error) in zip(due, results):
        where = f", {search.label}" if search else ""
        if error is not None:
            failed.append(site)
            status[site] = f"Couldn't read it at {_hhmm(now)}{where}: {error}"
            continue
        oldest = now - (FIRST_CHECK_DAYS if first[key_] else MAX_AGE_DAYS) * DAY
        added = 0
        for s, listing in sorted(found, key=lambda f: -f[1].posted_at):
            title, company = clean_text(listing.title), clean_text(listing.company)
            dup = duplicate_key(title, company)
            if (listing.id in seen or dup in seen or not listing.url.startswith("http")
                    or 0 < listing.posted_at < oldest or not title_matches(title, s.keywords)
                    or not in_place(listing.where, s.location)):
                continue
            seen.update((listing.id, dup))
            added += 1
            fresh.append({"job_id": listing.id, "title": title, "company": company,
                          "location": listing.where or (s.location or "Anywhere"),
                          "posted": posted_date(listing.posted_at), "url": listing.url, "search": s.label,
                          "source": listing.source, "_dup": dup})
        status[site] = f"Checked at {_hhmm(now)}{where}: {added} new of {len(found)} found"

    def apply(s):
        s.site_status.update(status)
    note = f"Job sites: {len(fresh)} new" + (f" (couldn't read {', '.join(failed)})" if failed else "")
    return fresh, note, apply


def _hhmm(ts):
    return f"{datetime.fromtimestamp(ts):%H:%M}"


class Http:
    """GET and POST through a requests session, as (status, text)."""

    def __init__(self, session):
        self.session = session

    def get(self, url, headers=None):
        response = self.session.get(url, headers=headers, timeout=15)
        return response.status_code, response.text

    def post(self, url, body, headers=None):
        response = self.session.post(url, data=body.encode(), headers=headers, timeout=15)
        return response.status_code, response.text
