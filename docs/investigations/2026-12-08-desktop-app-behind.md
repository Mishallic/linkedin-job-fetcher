# Desktop app stuck on "Checking..." (and behind Job Watch)

**Summary.** On 2026-12-08 the desktop app (`jobs_ui.py`) sat on "Checking..." for every search
while LinkedIn answered HTTP 429. The desktop code hadn't changed since the first commit
(2026-10-16), while Job Watch had moved on to 1.14. Three problems came from that: each refusal
was retried 3 more times, which kept LinkedIn's limit in place; each check asked for only the last
15 minutes, so jobs posted while the PC was off were missed; and 102 of the 135 rows in `jobs.csv`
were read one column off. The desktop app now uses Job Watch's rules, in `checker.py`, tested on a
simulated clock.

## Symptom

The app opened at 11:27. Four minutes later all four searches still read "Checking...". Log:

```
[11:27:40] LinkedIn returned HTTP 429; retrying in 30s
[11:28:10] LinkedIn returned HTTP 429; retrying in 60s
[11:29:15] LinkedIn returned HTTP 429; retrying in 30s
[11:29:50] LinkedIn returned HTTP 429; retrying in 30s
```

Some rows in the jobs list showed a job id under Title and the title under Company.

## Causes

| # | Cause | Evidence |
| --- | --- | --- |
| 1 | `fetch_page` retried every 429 up to 4 times (waits of 30, 60, 120 and 240 s), search after search | Measured with a fake LinkedIn that always refuses: **16 requests in one round, as little as 30 s apart; the round took 30 minutes**, three times the 10-minute interval |
| 2 | Every check asked for a fixed 15 minutes (`f_TPR=r900`), whatever the time since the last one | Simulation below: all 16 jobs posted while the PC was closed were missed |
| 3 | All searches asked back to back every 10 minutes | Up to 10 minutes' wait for a search's turn; a burst of requests every round |
| 4 | `jobs.csv` was started by a version without the `search` column; `append_csv` added it to each row but never to the header | 102 of 135 rows had 8 columns under a 7-column header |

The README said the desktop app "stops the current round after one request" when refused. The
code did not.

## Fix

`checker.py` ports Job Watch 1.14's `Checker` without Tk, files or network, so it can be tested:

- One LinkedIn request a minute at most, whatever starts it (the timer, **Check now**, a new
  search). Up to 5 searches, so each comes round every 5 minutes. A search with more than a page
  of new jobs reads one page per turn.
- Each check looks back to when the search's previous check began, plus 5 minutes, up to 24 hours.
  The searches' timing is saved in `searches.json`, so this holds across restarts.
- A refusal is not retried: LinkedIn is left alone for 10 minutes, keeping the search's window
  and page so nothing is missed. **Check now** may try again after a minute.
- Email and WhatsApp go at most every 10 minutes, all together, or at once after **Check now**.
- `repair_csv` rewrites a file with the old header once, before reading or appending.

The window talks to a worker thread through queues, and only the worker touches the checks'
state, so the window never waits on LinkedIn.

## Measurements

`tests/test_delivery.py` simulates a day: 4 searches, 225 jobs posted at random (one every
7 minutes on average), each listed by LinkedIn 0 to 4 minutes after posting, and the PC closed
from 12:00 to 14:00. The old schedule is modelled from the old code.

| | Posted to found, median | 9 in 10 within | Missed while open | Missed while closed |
| --- | --- | --- | --- | --- |
| Before | 6.7 min | 10.9 min | 3 | 16 of 16 |
| After | 4.8 min | 7.9 min | 0 | 0 of 16 |

The "after" figures include the jobs found on reopening, about 2 hours after they were posted.

While refused: **before**, 16 requests a round, as little as 30 s apart. **After**, one request,
then none for 10 minutes (`SlowDownTest`).

## Verification

- 30 tests (`python -m unittest discover -s tests`), run by the new `Desktop` workflow on every
  push and pull request.
- The app was run against the real LinkedIn on 2026-12-08. The first search was checked at
  11:36 (answered, 0 new). The next, a minute later, was refused: the app showed "LinkedIn asked
  to slow down. Trying again at 11:47; nothing posted meanwhile is missed" and sent nothing more
  until then, where the old code had sent 4 requests in the first 2.5 minutes. `jobs.csv` was
  repaired (135 rows, every job id under `job_id`), and the timing was saved to `searches.json`
  and `checker_state.json`.

## Follow-up: the rest of Job Watch (PR #4)

The second pull request brought over what was left:

- **Remote job boards and job sites** (`sources.py`, ported from `RemoteBoards.kt`, `JobSites.kt`
  and `Places.kt`). They're read on the same ticks as LinkedIn, side by side with its request, each
  as often as its terms allow. Each is prepared on the tick's thread (noting its reads in the state
  and taking a copy of what it needs) and then read on its own thread without touching the state,
  so the reads can't race the LinkedIn request. The tests use the same saved feeds as Job Watch's.
  A job already found on LinkedIn isn't announced again from a board or site.
- **New and read, delete with undo** (`jobs_store.py`). The list is kept in `jobs.json`, started
  from `jobs.csv` the first time; deleted jobs stay among the seen ids, so they don't come back.
- **Recent checks.** Every tick is noted, and saved, when it starts and again when it ends, so
  one cut short when the app closed shows as unfinished, and a scheduled one that started a
  minute or more late is marked.
- `jobs.csv` gained a `source` column. The repair now reads each row by its length, so files
  from every earlier layout read right.

Field check on 2026-12-08, in a copy of the app with the same searches: the first tick took 15 s
and found 11 board jobs (Jobicy 7, Himalayas 3, Hacker News 1). ReliefWeb was read (0 new), and
We Work Remotely answered "503 Application Error", which the app reported as "couldn't reach We
Work Remotely; trying again later". The next three ticks, a minute apart, checked one LinkedIn
search each and found 4 jobs.

Left out on purpose: Job Watch's background-checks switch and its mobile-data rule are about
phones; Delivery times is not ported yet.
