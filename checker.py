"""When and how the desktop app asks LinkedIn: the same rules as Job Watch (android/.../Checker.kt).

The checks run one "tick" at a time. A tick sends LinkedIn at most one request: the next page
of the search whose turn it is. Requests are at least SPACING seconds apart whatever starts the
tick (the timer, "Check now", a new search), so each of up to MAX_SEARCHES searches is checked
every INTERVAL seconds, one turn after another. A search with more new jobs than one page holds
reads one page per turn.

Each check looks back to when that search's previous check began (plus an overlap), so jobs
posted while the app was closed or the PC asleep are still found, up to a day back. When LinkedIn
asks to slow down (HTTP 429 or 999), it is left alone for PAUSE seconds instead of being asked
again; the search's window and page stay where they were, so nothing is missed.

A tick also reads the remote job boards and job sites that are due (sources.py), side by side
with LinkedIn: other sites, with limits of their own. Every tick goes into the history
(State.rounds) when it starts and again when it ends, so one cut short shows as unfinished.

Email and WhatsApp go at most every MESSAGE_GAP seconds, all together, or at once for a check
you asked for.

Nothing here touches Tk, files or the network: the app passes in the time and a function that
reads one page, so the tests can run hours of checks in a moment.
"""

import threading
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime

import sources

SPACING = 60  # LinkedIn gets at most one request per this many seconds
MAX_SEARCHES = 5
INTERVAL = MAX_SEARCHES * SPACING  # each search's turn comes round this often
PAUSE = 10 * 60  # after a "slow down", timer checks leave LinkedIn alone this long
MESSAGE_GAP = 10 * 60  # email and WhatsApp go at most this often
TOLERANCE = 5  # timers and clocks are a little out; don't miss a turn over it

MIN_WINDOW = 15 * 60
OVERLAP = 5 * 60
MAX_WINDOW = 24 * 3600
PAGE_SIZE = 10  # LinkedIn returns 10 jobs a page; a shorter page is the last one
MAX_PAGES = 40  # safety stop only

WAITING = "Waiting: LinkedIn asked to slow down"
KEEP_ROUNDS = 100
LATE = 60  # a timer tick starting this much after it was due ran late (the PC was asleep or busy)

# What started a tick, as the history shows it.
TRIGGER_TIMER = "Scheduled check"
TRIGGER_CHECK_NOW = "Check now button"
TRIGGER_ADDED = "Search added"


class SlowDown(Exception):
    """LinkedIn answered 429 (or its 999 bot block): it wants fewer requests from this connection."""

    def __init__(self):
        super().__init__("LinkedIn asked to slow down")


def label_of(keywords, location=""):
    return f"{keywords} @ {location}" if location else keywords


@dataclass
class Search:
    keywords: str
    location: str = ""
    # Jobs are covered up to this moment (epoch seconds). Starting it when the search is added
    # means that if the first check fails, the next one still looks back to then.
    last_check: float = 0.0
    found: int = 0
    status: str = "Not checked yet"
    last_try: float = 0.0  # when LinkedIn was last asked for this search; its next turn is INTERVAL later
    cursor: int = 0  # a check reading several pages: where its next page starts; 0 when none is under way
    check_started_at: float = 0.0  # when the check under way began; the next check looks back to it
    check_new: int = 0  # new jobs the check under way has found so far
    last_page_ids: list = field(default_factory=list)  # to notice LinkedIn repeating a page instead of ending

    @property
    def label(self):
        return label_of(self.keywords, self.location)

    @classmethod
    def from_dict(cls, data, now):
        """Read a saved search; ones saved by earlier versions (keywords and location only) start now."""
        known = {f.name for f in fields(cls)}
        search = cls(**{k: v for k, v in data.items() if k in known})
        if not search.last_check:
            search.last_check = now
        return search

    def to_dict(self):
        return asdict(self)


@dataclass
class State:
    searches: list = field(default_factory=list)
    seen: set = field(default_factory=set)
    last_linkedin_at: float = 0.0  # when LinkedIn was last asked, for the spacing
    paused_until: float = 0.0  # LinkedIn asked to slow down: timer checks leave it alone until then
    last_run: float = 0.0  # when the last tick ran
    alert_queue: list = field(default_factory=list)  # jobs waiting for the next email/WhatsApp
    last_alert_at: float = 0.0
    rounds: list = field(default_factory=list)  # the last ticks, newest first (see start_round)
    remote_on: bool = True  # also read the remote job boards
    remote_last_check: float = 0.0
    remote_status: str = ""
    board_checks: dict = field(default_factory=dict)  # board name -> when it was last read
    hn: dict = field(default_factory=dict)  # Hacker News's "Who is hiring?" thread and when it was looked up
    sites_on: bool = True  # also read the job sites (ReliefWeb; Jooble with a key)
    jooble_key: str = ""
    site_checks: dict = field(default_factory=dict)  # "ReliefWeb", or "Jooble|search" -> when it was last read
    site_status: dict = field(default_factory=dict)  # site -> how its last read went

    # What is saved between runs besides the searches (which keep their own file) and seen ids.
    SAVED = ("last_linkedin_at", "paused_until", "last_run", "alert_queue", "last_alert_at", "rounds",
             "remote_on", "remote_last_check", "remote_status", "board_checks", "hn", "sites_on", "jooble_key",
             "site_checks", "site_status")

    def globals_dict(self):
        return {key: getattr(self, key) for key in self.SAVED}

    def load_globals(self, data):
        for key in self.SAVED:
            if key in data:
                setattr(self, key, data[key])


@dataclass
class TickResult:
    jobs: list  # new jobs this tick found (dicts with a "search" key)
    note: str  # one line for the log
    message: str  # one line for the screen
    send: list  # jobs to email/WhatsApp now
    asked: bool  # whether LinkedIn was asked


def clock_text(ts):
    return f"{datetime.fromtimestamp(ts):%H:%M}" if ts > 0 else "never"


def window_seconds(last_check, now):
    """Seconds to look back: since the last check began, plus the overlap, within bounds."""
    since = max(0, now - last_check) + OVERLAP
    return int(min(max(since, MIN_WINDOW), MAX_WINDOW))


def next_search(searches, now, anyway=False, prefer=None):
    """The search whose turn it is: one still reading its pages, or the one asked longest ago once
    its interval is up; prefer (a search just added) goes first when it's among them. With anyway
    ("Check now"), the one asked longest ago even before its interval is up."""
    due = [s for s in searches if s.cursor > 0 or now - min(s.last_try, now) >= INTERVAL - TOLERANCE]
    candidates = due or (list(searches) if anyway else [])
    for s in candidates:
        if s.label == prefer:
            return s
    return min(candidates, key=lambda s: s.last_try, default=None)


def ready_at(state, now, force=False):
    """The soonest LinkedIn may be asked: one spacing after the last request and, unless force,
    not before a slow-down pause ends. Times saved under a clock later set back count as now."""
    spaced = min(state.last_linkedin_at, now) + SPACING
    paused = 0 if force else min(state.paused_until, now + PAUSE)
    return max(spaced, paused)


def next_tick_at(state, now):
    """When the next tick should run: the next search's turn (once LinkedIn may be asked) or the next
    board or site read, whichever comes first, and never sooner than one spacing after the last tick."""
    turns = [0 if s.cursor > 0 else min(s.last_try, now) + INTERVAL for s in state.searches]
    linkedin = max(min(turns), ready_at(state, now)) if turns else None
    due = [t for t in (linkedin, sources.boards_next_due(state), sources.sites_next_due(state)) if t is not None]
    return max(min(due, default=now + INTERVAL), min(state.last_run, now) + SPACING, now + 1)


def tick(state, now, fetch_page, force=False, prefer=None, messaging=False, http=None,
         trigger=TRIGGER_TIMER, due=0.0, on_start=None, clock=None):
    """One tick: LinkedIn's next page for the search whose turn it is, if LinkedIn may be asked yet,
    and, given http, the job boards and sites that are due. Updates state (new jobs go into seen and
    the alert queue, the tick into the history) and returns what happened.

    fetch_page(search, window_seconds, start) returns the page's jobs (dicts with job_id), None
    when LinkedIn says there are no more pages, or raises SlowDown. A check you asked for (force)
    needn't wait out a slow-down pause, but still keeps the spacing. due is when a timer tick was
    due, to see how late it ran. on_start(state) is called once the tick and its request are noted,
    before anything is read, so they can be saved. clock() gives the time the tick ends."""
    ready = ready_at(state, now, force)
    search = next_search(state.searches, now, anyway=force, prefer=prefer) if now >= ready - TOLERANCE else None
    state.last_run = now
    state.rounds = ([{"started_at": now, "trigger": trigger, "due_at": due, "finished_at": 0.0, "result": ""}]
                    + state.rounds)[:KEEP_ROUNDS]
    if search is not None:
        # Note the request before making it, so the spacing holds whatever happens next.
        state.last_linkedin_at = now
        search.last_try = now
    if on_start:
        on_start(state)

    # The boards and the sites, read side by side with LinkedIn. Each is prepared here, on this
    # thread (noting its reads in state), and then read on its own thread without touching state.
    reads, threads = [], []
    if http is not None:
        def run(name, read):
            try:
                reads.append(read())
            except Exception as exc:  # a source's bug mustn't stop the check
                reads.append(([], f"{name} failed: {exc}", lambda s: None))
        for name, check in (("Job boards", sources.check_boards), ("Job sites", sources.check_sites)):
            read = check(state, now, http)
            if read is not None:
                threads.append(threading.Thread(target=run, args=(name, read), daemon=True))
                threads[-1].start()
    if search is None:
        paused = not force and now < min(state.paused_until, now + PAUSE) - TOLERANCE
        note, message = _no_request(state, now, ready, paused)
        jobs = []
    else:
        jobs, note, message = _ask(state, search, now, fetch_page)
    for t in threads:
        t.join()

    notes = [note]
    for found, read_note, apply in reads:
        apply(state)
        if read_note:
            notes.append(read_note)
        for job in found:
            dup = job.pop("_dup")
            if job["job_id"] in state.seen or dup in state.seen:
                continue  # the other source found it in this same tick
            state.seen.update((job["job_id"], dup))
            jobs.append(job)
    send = _queue(state, jobs, now, immediate=force, messaging=messaging)
    if jobs:
        message = f"{len(jobs)} new job{'' if len(jobs) == 1 else 's'}"
    finish_round(state, now, " · ".join(notes), (clock or (lambda: now))())
    return TickResult(jobs, " · ".join(notes), message, send, asked=search is not None)


def finish_round(state, started_at, result, finished_at):
    for round_ in state.rounds:
        if round_["started_at"] == started_at:
            round_.update(finished_at=finished_at, result=result)


def describe_round(round_, running=False):
    """(started, trigger, took, result, late) for the history's table."""
    started = datetime.fromtimestamp(round_["started_at"])
    if round_["finished_at"]:
        took = f"{max(0.0, round_['finished_at'] - round_['started_at']):.0f} s"
        result = round_["result"]
    elif running:
        took, result = "running", ""
    else:
        took, result = "unfinished", "The app was closed before this check finished"
    late = round_.get("due_at", 0) > 0 and round_["started_at"] - round_["due_at"] >= LATE
    trigger = round_["trigger"] + (f" ({(round_['started_at'] - round_['due_at']) / 60:.0f} min late)" if late else "")
    return f"{started:%Y-%m-%d %H:%M:%S}", trigger, took, result, late


def _ask(state, search, now, fetch_page):
    started_at = now if search.cursor == 0 else search.check_started_at
    page = search.cursor // PAGE_SIZE + 1
    where = f"LinkedIn, {search.label}"
    try:
        listed = fetch_page(search, window_seconds(search.last_check, now), search.cursor)
    except SlowDown:
        # Leave LinkedIn alone for a while. The window and page stay where they were, so nothing is missed.
        state.paused_until = now + PAUSE
        search.status = WAITING
        until = clock_text(state.paused_until)
        return ([], f"{where}: asked to slow down, LinkedIn left alone until {until}",
                f"LinkedIn asked to slow down. Trying again at {until}; nothing posted meanwhile is missed.")
    except Exception as exc:
        # Start this search's check over at its next turn; its window is kept, so nothing is missed.
        why = str(exc) or type(exc).__name__
        search.status = f"Error at {clock_text(now)}: {why}"
        search.cursor, search.check_started_at, search.check_new, search.last_page_ids = 0, 0.0, 0, []
        return [], f"{where}: error: {why}", f"Couldn't check {search.label}: {why}"

    state.paused_until = 0.0  # LinkedIn answered again
    unique = list({job["job_id"]: job for job in listed or []}.values())
    # LinkedIn sometimes answers a page past the end with the last page again.
    repeated = search.cursor > 0 and unique and all(j["job_id"] in search.last_page_ids for j in unique)
    fresh = [] if repeated else [{**j, "search": search.label, "source": "LinkedIn"}
                                 for j in unique if j["job_id"] not in state.seen]
    done = (listed is None or len(listed) < PAGE_SIZE or repeated
            or search.cursor + len(listed) >= MAX_PAGES * PAGE_SIZE)
    total = search.check_new + len(fresh)
    state.seen.update(j["job_id"] for j in fresh)
    # So a job site doesn't announce a job already found here (see sources.py).
    state.seen.update(sources.duplicate_key(j["title"], j["company"]) for j in fresh)
    search.found += len(fresh)
    if done:
        # The next check looks back to when this one began, so nothing posted meanwhile is missed.
        search.last_check = started_at
        search.cursor, search.check_started_at, search.check_new, search.last_page_ids = 0, 0.0, 0, []
        search.status = f"Checked at {clock_text(now)}: {total} new"
    else:
        search.cursor += len(listed)
        search.check_started_at, search.check_new = started_at, total
        search.last_page_ids = [j["job_id"] for j in unique]
        search.status = f"Checking at {clock_text(now)}: {total} new so far, more pages to read"
    note = f"{where}: " + (f"page {page}, " if page > 1 else "") + (
        f"{total} new" if done else f"{total} new so far, more to read")
    return fresh, note, f"No new jobs for {search.label}."


def _no_request(state, now, ready, paused):
    """Why this tick doesn't ask LinkedIn: (note, message)."""
    if not state.searches:
        return "LinkedIn: no searches", "Add a search to check LinkedIn."
    if now >= ready - TOLERANCE:
        return ("LinkedIn: no search due",
                f"Every search was checked in the last {INTERVAL // 60} minutes.")
    if paused:
        return (f"LinkedIn: left alone until {clock_text(ready)} after it asked to slow down",
                f"LinkedIn asked to slow down. Trying again at {clock_text(ready)}.")
    return (f"LinkedIn: next search at {clock_text(ready)}, one a minute",
            f"LinkedIn gets one search a minute. Next one at {clock_text(ready)}.")


def _queue(state, jobs, now, immediate, messaging):
    """Queue jobs for email and WhatsApp; return what to send now. Everything queued goes together
    once MESSAGE_GAP has passed since the last message, or at once when immediate."""
    if not messaging:
        state.alert_queue = []
        return []
    known = {j["job_id"] for j in state.alert_queue}
    state.alert_queue += [j for j in jobs if j["job_id"] not in known]
    if not state.alert_queue:
        return []
    if not immediate and now - min(state.last_alert_at, now) < MESSAGE_GAP - TOLERANCE:
        return []
    send, state.alert_queue, state.last_alert_at = state.alert_queue, [], now
    return send
