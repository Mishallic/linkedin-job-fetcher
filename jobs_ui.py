"""Simple desktop UI for linkedin_jobs.py.

Add up to five searches (position + location). LinkedIn is asked about one
search a minute at most, so each search comes round every 5 minutes, and each
check reads everything posted since that search's last one, even across
restarts (see checker.py). The remote job boards and job sites are read too, each
as often as its terms allow (see sources.py; "Sources..." turns them off).

New jobs appear at the top of the list with a filled dot; a read one has an
empty circle. Click the dot to switch it, or double-click the job to open it in
your browser (which marks it read). Select several to mark them or delete them,
with Undo for a few seconds. The list is kept in jobs.json; every job found is
also logged to jobs.csv. "Recent checks..." shows the last 100 checks.

Click "Notifications..." to also get new jobs by email and/or WhatsApp, at most
every 10 minutes (settings are saved in settings.json next to this file).

Click "Phone..." for a QR code that opens the phone version (served by
mobile_server.py over your Wi-Fi) on your iPhone.

Run:  pythonw jobs_ui.py    (or `python jobs_ui.py` to keep a console window)
"""

import ctypes
import json
import queue
import sys
import threading
import time
import tkinter as tk
import webbrowser
from datetime import datetime
from tkinter import messagebox, ttk

import qrcode
import requests

import checker
import mobile_server
import sources
from checker import MAX_SEARCHES, Search, State, clock_text, describe_round, next_tick_at, tick
from jobs_store import JobList
from linkedin_jobs import HEADERS, HERE, append_csv, load_seen, page_reader, repair_csv, save_seen
from notify import DEFAULT_SETTINGS, send_enabled

SEARCHES_FILE = HERE / "searches.json"
JOB_LIST_FILE = HERE / "jobs.json"  # the list as shown: new or read, deleted ones gone
STATE_FILE = HERE / "checker_state.json"  # LinkedIn's spacing and pause, and jobs waiting for a message
JOBS_FILE = HERE / "jobs.csv"
SEEN_FILE = HERE / "seen_jobs.json"
SETTINGS_FILE = HERE / "settings.json"
APP_TITLE = "LinkedIn Jobs"
SAMPLE_JOB = {"job_id": "0", "title": "Test job - your notifications work!", "company": "LinkedIn Jobs app",
              "location": "Anywhere", "posted": "", "url": "https://www.linkedin.com/jobs/", "search": "Test",
              "source": "LinkedIn"}
NEW, READ = "\u25cf", "\u25cb"  # filled dot, empty circle
UNDO_SECONDS = 8
TRIGGERS = {"timer": checker.TRIGGER_TIMER, "check": checker.TRIGGER_CHECK_NOW, "add": checker.TRIGGER_ADDED}


class JobsApp:
    def __init__(self, root):
        self.root = root
        self.settings = self.load_settings()
        # The checks' state belongs to the worker thread once it starts; the window learns of
        # changes through self.done and asks for them through self.commands.
        self.state = self.load_state()
        # ("add", Search) / ("delete", labels) / ("check", None) / ("sources", {...}) for the worker
        self.commands = queue.Queue()
        self.done = queue.Queue()  # (TickResult or None, snapshot dict) from the worker
        self.ui_calls = queue.Queue()  # callables from background threads, run on the UI thread
        self.snapshot = {"rounds": list(self.state.rounds), "remote_status": self.state.remote_status,
                         "site_status": dict(self.state.site_status), "remote_on": self.state.remote_on,
                         "sites_on": self.state.sites_on, "jooble_key": self.state.jooble_key}
        repair_csv(JOBS_FILE)
        self.jobs = JobList(JOB_LIST_FILE, JOBS_FILE)  # touched only on the UI thread
        self.undo_after = None
        self.undone = []  # what the last Delete removed, for Undo
        self.rounds_window = None

        self.build_ui()
        self.render_jobs()
        for search in self.state.searches:
            self.add_search_row(search)

        try:
            self.phone_url, self.phone_error = mobile_server.start(self), None
        except OSError as exc:
            self.phone_url, self.phone_error = None, str(exc)

        threading.Thread(target=self.worker, daemon=True).start()
        self.poll_results()

    # ---------- layout ----------

    def build_ui(self):
        self.root.title(APP_TITLE)
        self.root.geometry("1100x680")
        self.root.minsize(800, 500)

        form = ttk.Frame(self.root, padding=(10, 10, 10, 0))
        form.pack(fill="x")
        ttk.Label(form, text="Position").grid(row=0, column=0, sticky="w")
        ttk.Label(form, text="Location").grid(row=0, column=1, sticky="w")
        self.keywords_entry = ttk.Entry(form, width=35)
        self.keywords_entry.grid(row=1, column=0, padx=(0, 8))
        self.location_entry = ttk.Entry(form, width=35)
        self.location_entry.grid(row=1, column=1, padx=(0, 8))
        ttk.Button(form, text="Add search", command=self.add_search).grid(row=1, column=2)
        # LinkedIn can misread a bare country name ("Jordan" matched Danville, PA in testing).
        ttk.Label(form, text='Tip: "City, Country" works best for location, e.g. "Amman, Jordan"',
                  foreground="#666").grid(row=1, column=3, padx=10)
        for entry in (self.keywords_entry, self.location_entry):
            entry.bind("<Return>", self.add_search)
        self.keywords_entry.focus()

        searches = ttk.LabelFrame(self.root, text="Searches", padding=8)
        searches.pack(fill="x", padx=10, pady=10)
        self.search_tree = self.make_tree(searches, height=4, columns=[
            ("position", "Position", 220), ("location", "Location", 180),
            ("status", "Status", 380), ("found", "New jobs", 80),
        ])
        self.search_tree.pack(fill="x")
        buttons = ttk.Frame(searches)
        buttons.pack(fill="x", pady=(6, 0))
        ttk.Button(buttons, text="Remove selected", command=self.remove_search).pack(side="left")
        ttk.Button(buttons, text="Check now", command=self.check_all).pack(side="left", padx=6)
        ttk.Button(buttons, text="Notifications...", command=self.open_settings).pack(side="left")
        ttk.Button(buttons, text="Phone...", command=self.open_phone).pack(side="left", padx=6)
        ttk.Button(buttons, text="Sources...", command=self.open_sources).pack(side="left")
        ttk.Button(buttons, text="Recent checks...", command=self.open_rounds).pack(side="left", padx=6)
        self.notify_var = tk.StringVar(value=self.describe_notifications())
        ttk.Label(buttons, textvariable=self.notify_var).pack(side="left", padx=10)
        self.next_check_var = tk.StringVar(value="Starting...")
        ttk.Label(buttons, textvariable=self.next_check_var).pack(side="right")
        self.message_var = tk.StringVar(value="LinkedIn gets one search a minute; each search comes round "
                                              f"every {checker.INTERVAL // 60} minutes.")
        ttk.Label(searches, textvariable=self.message_var, foreground="#555").pack(anchor="w", pady=(6, 0))

        jobs = ttk.LabelFrame(self.root, padding=8,
                              text="Jobs (double-click to open; click the dot to mark new or read)")
        jobs.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        bar = ttk.Frame(jobs)
        bar.pack(side="bottom", fill="x", pady=(6, 0))
        ttk.Button(bar, text="Mark as read", command=lambda: self.mark_selected(False)).pack(side="left")
        ttk.Button(bar, text="Mark as new", command=lambda: self.mark_selected(True)).pack(side="left", padx=6)
        ttk.Button(bar, text="Select all", command=self.select_all).pack(side="left")
        ttk.Button(bar, text="Delete", command=self.delete_selected).pack(side="left", padx=6)
        self.undo_button = ttk.Button(bar, text="Undo", command=self.undo_delete)
        self.undo_var = tk.StringVar()
        ttk.Label(bar, textvariable=self.undo_var).pack(side="left", padx=(10, 6))
        self.count_var = tk.StringVar()
        ttk.Label(bar, textvariable=self.count_var, foreground="#555").pack(side="right")
        self.job_tree = self.make_tree(jobs, height=15, columns=[
            ("dot", "", 28), ("found", "Found", 120), ("title", "Title", 290), ("company", "Company", 170),
            ("location", "Location", 180), ("posted", "Posted", 85), ("source", "Source", 120),
            ("search", "Search", 160),
        ])
        self.job_tree.column("dot", anchor="center", stretch=False)
        self.job_tree.tag_configure("new", background="#dff0d8")
        scrollbar = ttk.Scrollbar(jobs, orient="vertical", command=self.job_tree.yview)
        self.job_tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.job_tree.pack(fill="both", expand=True)
        self.job_tree.bind("<Double-1>", self.open_job)
        self.job_tree.bind("<Button-1>", self.click_job, add=True)
        self.job_tree.bind("<Delete>", lambda _e: self.delete_selected())
        self.job_tree.bind("<Control-a>", lambda _e: self.select_all() or "break")

    @staticmethod
    def make_tree(parent, height, columns):
        tree = ttk.Treeview(parent, columns=[c[0] for c in columns], show="headings", height=height)
        for key, heading, width in columns:
            tree.heading(key, text=heading, anchor="w")
            tree.column(key, width=width, anchor="w", stretch=key not in ("found", "posted"))
        return tree

    # ---------- searches ----------

    def add_search(self, _event=None):
        error = self.create_search(self.keywords_entry.get(), self.location_entry.get())
        if error:
            messagebox.showwarning(APP_TITLE, error)
            return
        self.keywords_entry.delete(0, "end")
        self.location_entry.delete(0, "end")

    def create_search(self, keywords, location):
        """Add a search and check it as soon as LinkedIn may be asked. Returns an error message, or None."""
        search = Search(keywords.strip(), location.strip(), last_check=time.time())
        if not search.keywords:
            return "Enter a position to search for."
        if self.search_tree.exists(search.label):
            return "That search is already in the list."
        if len(self.search_tree.get_children()) >= MAX_SEARCHES:
            return (f"The app takes at most {MAX_SEARCHES} searches, so each one is checked every "
                    f"{checker.INTERVAL // 60} minutes. Remove one first.")
        self.add_search_row(search)
        self.commands.put(("add", search))
        return None

    def add_search_row(self, search):
        self.search_tree.insert("", "end", iid=search.label, values=(
            search.keywords, search.location or "Anywhere", search.status, search.found))

    def remove_search(self):
        self.delete_searches(self.search_tree.selection())

    def delete_searches(self, labels):
        labels = {label for label in labels if self.search_tree.exists(label)}
        if not labels:
            return
        self.search_tree.delete(*labels)
        self.commands.put(("delete", labels))

    # ---------- checking ----------

    @staticmethod
    def load_state():
        now = time.time()
        try:
            saved = json.loads(SEARCHES_FILE.read_text(encoding="utf-8"))
        except FileNotFoundError:
            saved = []
        state = State(searches=[Search.from_dict(s, now) for s in saved][:MAX_SEARCHES], seen=load_seen(SEEN_FILE))
        try:
            state.load_globals(json.loads(STATE_FILE.read_text(encoding="utf-8")))
        except FileNotFoundError:
            pass
        return state

    def save_state(self, _state=None):
        write_json(SEARCHES_FILE, [s.to_dict() for s in self.state.searches])
        write_json(STATE_FILE, self.state.globals_dict())
        save_seen(SEEN_FILE, self.state.seen)

    def check_all(self):
        """"Check now": the next search at once, unless LinkedIn was asked less than a minute ago."""
        self.commands.put(("check", None))

    def worker(self):
        """Background thread: runs each tick when it's due, or when the window asks, so the window
        never waits on LinkedIn. It alone touches self.state."""
        session = requests.Session()
        session.headers.update(HEADERS)
        read = page_reader(session)
        http = sources.Http(requests.Session())  # the boards and sites: no LinkedIn headers or cookies
        self.publish(None)
        while True:
            now = time.time()
            due = next_tick_at(self.state, now)
            try:
                kind, arg = self.commands.get(timeout=max(0.0, due - now))
            except queue.Empty:
                kind, arg = "timer", None
            force, prefer = kind != "timer", None
            if kind == "add":
                self.state.searches.append(arg)
                prefer = arg.label
            elif kind in ("delete", "sources"):
                if kind == "delete":
                    self.state.searches = [s for s in self.state.searches if s.label not in arg]
                else:
                    self.state.remote_on, self.state.sites_on = arg["remote_on"], arg["sites_on"]
                    self.state.jooble_key = arg["jooble_key"]
                self.save_state()
                self.publish(None)
                continue
            messaging = self.settings["email_enabled"] or self.settings["whatsapp_enabled"]
            try:
                result = tick(self.state, time.time(), read, force=force, prefer=prefer, messaging=messaging,
                              http=http, trigger=TRIGGERS[kind], due=due if kind == "timer" else 0.0,
                              on_start=self.save_state, clock=time.time)
                found_at = f"{datetime.now():%Y-%m-%d %H:%M}"
                for label in dict.fromkeys(j["search"] for j in result.jobs):
                    append_csv(JOBS_FILE, [j for j in result.jobs if j["search"] == label], found_at, label)
                self.save_state()
            except Exception as exc:  # keep the worker alive whatever goes wrong
                result = checker.TickResult([], f"error: {exc}", f"The check stopped: {exc}", [], False)
            self.publish(result)

    def publish(self, result):
        """Hand the window what a tick did and where everything stands (called on the worker)."""
        st = self.state
        self.done.put((result, {
            "rows": [(s.label, s.status, s.found) for s in st.searches],
            "next_at": next_tick_at(st, time.time()), "rounds": [dict(r) for r in st.rounds],
            "remote_status": st.remote_status, "site_status": dict(st.site_status), "remote_on": st.remote_on,
            "sites_on": st.sites_on, "jooble_key": st.jooble_key,
        }))

    def poll_results(self):
        while True:
            try:
                result, snapshot = self.done.get_nowait()
            except queue.Empty:
                break
            self.snapshot = snapshot
            for label, status, found in snapshot["rows"]:
                if self.search_tree.exists(label):
                    self.search_tree.set(label, "status", status)
                    self.search_tree.set(label, "found", found)
            self.next_check_var.set(f"Next check: {clock_text(snapshot['next_at'])}")
            self.fill_rounds()
            if result is None:
                continue
            added = self.jobs.add(result.jobs, f"{datetime.now():%Y-%m-%d %H:%M}")
            for job in reversed(added):  # results come newest first; keep that order on top
                self.insert_job_row(job, 0)
            self.update_count()
            self.message_var.set(f"{datetime.now():%H:%M} {result.message}")
            if result.jobs:
                self.root.bell()
            if result.send:
                self.send_batch(result.send)
        while True:
            try:
                self.ui_calls.get_nowait()()
            except queue.Empty:
                break
        self.root.after(200, self.poll_results)

    # ---------- phone ----------

    def run_on_ui(self, fn, timeout=10):
        """Run fn on the Tk thread and return its result (used by the phone server's threads)."""
        box = queue.Queue(maxsize=1)

        def call():
            try:
                box.put((fn(), None))
            except Exception as exc:
                box.put((None, exc))

        self.ui_calls.put(call)
        try:
            result, error = box.get(timeout=timeout)
        except queue.Empty:
            raise RuntimeError("The PC app didn't answer. Close any open window on the PC and try again.")
        if error:
            raise error
        return result

    def web_state(self):
        """Everything the phone page shows, as plain data."""
        searches = []
        for label in self.search_tree.get_children():
            searches.append({"label": label, "keywords": str(self.search_tree.set(label, "position")),
                             "location": str(self.search_tree.set(label, "location")),
                             "status": str(self.search_tree.set(label, "status")),
                             "found": int(self.search_tree.set(label, "found"))})
        jobs = [{"found": j["found_at"], "title": j["title"], "company": j["company"], "location": j["location"],
                 "posted": j["posted"], "search": j["search"], "url": j["url"], "new": j["is_new"],
                 "source": j.get("source", "LinkedIn")} for j in self.jobs.jobs[:300]]
        return {"searches": searches, "jobs": jobs,
                "next_check": self.next_check_var.get(), "notify": self.notify_var.get()}

    def open_phone(self):
        win = tk.Toplevel(self.root)
        win.title("Use on your iPhone")
        win.transient(self.root)
        win.resizable(False, False)
        frame = ttk.Frame(win, padding=16)
        frame.pack()
        if not self.phone_url:
            ttk.Label(frame, text=f"The phone page couldn't start:\n{self.phone_error}\n\n"
                                  f"Another program may be using port {mobile_server.DEFAULT_PORT}.",
                      wraplength=380).pack()
            return

        qr = qrcode.QRCode(border=3)
        qr.add_data(self.phone_url)
        qr.make(fit=True)
        matrix = qr.get_matrix()
        cell = max(4, 270 // len(matrix))
        canvas = tk.Canvas(frame, width=cell * len(matrix), height=cell * len(matrix),
                           background="white", highlightthickness=0)
        for y, row in enumerate(matrix):
            for x, dark in enumerate(row):
                if dark:
                    canvas.create_rectangle(x * cell, y * cell, (x + 1) * cell, (y + 1) * cell,
                                            fill="black", width=0)
        canvas.pack()

        link = ttk.Entry(frame, width=52)
        link.insert(0, self.phone_url)
        link.configure(state="readonly")
        link.pack(pady=(12, 10))
        ttk.Label(frame, justify="left", wraplength=400, text=(
            "1. Connect your iPhone to the same Wi-Fi as this PC.\n"
            "2. Point the iPhone Camera at the code and tap the link.\n"
            "3. In Safari, tap Share, then \"Add to Home Screen\".\n\n"
            "This PC must be on with this app open. If Windows asks whether to allow "
            "Python on the network, allow it on private networks."
        )).pack(anchor="w")

    # ---------- notifications ----------

    def send_batch(self, jobs, settings=None, on_done=None):
        settings = dict(settings or self.settings)
        if not (settings["email_enabled"] or settings["whatsapp_enabled"]):
            return

        def run():
            results = send_enabled(settings, jobs)
            self.ui_calls.put(lambda: (on_done or self.show_send_results)(results, len(jobs)))

        self.notify_var.set("Sending...")
        threading.Thread(target=run, daemon=True).start()

    def show_send_results(self, results, count):
        now = f"{datetime.now():%H:%M}"
        sent = [channel for channel, error in results.items() if error is None]
        parts = [f"Sent {count} job(s) by {' + '.join(sent)} at {now}"] if sent else []
        parts += [f"{channel} failed at {now}: {error}" for channel, error in results.items() if error]
        self.notify_var.set(". ".join(parts))

    def describe_notifications(self):
        channels = [name for name, key in (("Email", "email_enabled"), ("WhatsApp", "whatsapp_enabled"))
                    if self.settings[key]]
        return f"Notifications: {' + '.join(channels)}" if channels else "Notifications: off"

    def load_settings(self):
        try:
            return {**DEFAULT_SETTINGS, **json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))}
        except FileNotFoundError:
            return dict(DEFAULT_SETTINGS)

    def open_settings(self):
        win = tk.Toplevel(self.root)
        win.title("Notifications")
        win.transient(self.root)
        win.resizable(False, False)
        win.grab_set()
        frame = ttk.Frame(win, padding=14)
        frame.pack(fill="both")
        fields = {key: (tk.BooleanVar if isinstance(value, bool) else tk.StringVar)(value=self.settings[key])
                  for key, value in DEFAULT_SETTINGS.items()}
        row = 0

        def add(widget, **grid):
            nonlocal row
            widget.grid(**{"sticky": "w", "pady": 2, **grid, "row": row})
            row += 1

        def field(label, key, hidden=False):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(18, 8))
            add(ttk.Entry(frame, textvariable=fields[key], width=40, show="*" if hidden else ""), column=1)

        def hint(text):
            add(ttk.Label(frame, text=text, foreground="#666", wraplength=430), column=0, columnspan=2, padx=(18, 0))

        add(ttk.Checkbutton(frame, text="Email me new jobs (at most every 10 minutes)",
                            variable=fields["email_enabled"]),
            column=0, columnspan=2)
        field("Send to", "email_to")
        field("SMTP server", "smtp_host")
        field("Port", "smtp_port")
        field("Sender email", "smtp_user")
        field("Password", "smtp_password", hidden=True)
        hint("Gmail: turn on 2-Step Verification and use an App Password "
             "(myaccount.google.com/apppasswords), not your normal password.")
        add(ttk.Separator(frame), column=0, columnspan=2, pady=10, sticky="ew")

        add(ttk.Checkbutton(frame, text="WhatsApp me new jobs (via CallMeBot, at most every 10 minutes)",
                            variable=fields["whatsapp_enabled"]), column=0, columnspan=2)
        field("Your number", "whatsapp_phone")
        field("API key", "whatsapp_apikey", hidden=True)
        hint("Number with country code, e.g. +971501234567. To get a free API key, send "
             "\"I allow callmebot to send me messages\" on WhatsApp to the number listed at "
             "callmebot.com/blog/free-api-whatsapp-messages")

        def collect():
            values = {key: var.get() for key, var in fields.items()}
            values = {key: v.strip() if isinstance(v, str) else v for key, v in values.items()}
            problems = []
            if values["email_enabled"] and not (all(values[k] for k in ("email_to", "smtp_host", "smtp_user",
                                                                         "smtp_password"))
                                                and values["smtp_port"].isdigit()):
                problems.append("Fill in all the email fields (port must be a number).")
            if values["whatsapp_enabled"] and not (values["whatsapp_phone"] and values["whatsapp_apikey"]):
                problems.append("Fill in your WhatsApp number and API key.")
            if problems:
                messagebox.showwarning(APP_TITLE, "\n".join(problems), parent=win)
                return None
            return values

        def send_test():
            values = collect()
            if values is None:
                return
            if not (values["email_enabled"] or values["whatsapp_enabled"]):
                messagebox.showinfo(APP_TITLE, "Tick email and/or WhatsApp first.", parent=win)
                return

            def report(results, _count):
                self.notify_var.set(self.describe_notifications())
                if win.winfo_exists():
                    test_button.configure(text="Send test", state="normal")
                lines = [f"{channel}: {'sent' if error is None else 'failed - ' + error}"
                         for channel, error in results.items()]
                show = messagebox.showerror if any(results.values()) else messagebox.showinfo
                show(APP_TITLE, "\n".join(lines), parent=win if win.winfo_exists() else self.root)

            test_button.configure(text="Sending...", state="disabled")
            self.send_batch([SAMPLE_JOB], values, on_done=report)

        def save():
            values = collect()
            if values is None:
                return
            self.settings = values
            SETTINGS_FILE.write_text(json.dumps(values, indent=2), encoding="utf-8")
            self.notify_var.set(self.describe_notifications())
            win.destroy()

        buttons = ttk.Frame(frame)
        add(buttons, column=0, columnspan=2, pady=(12, 0))
        test_button = ttk.Button(buttons, text="Send test", command=send_test)
        test_button.pack(side="left")
        ttk.Button(buttons, text="Save", command=save).pack(side="left", padx=6)
        ttk.Button(buttons, text="Cancel", command=win.destroy).pack(side="left")

    # ---------- jobs list ----------

    def render_jobs(self):
        self.job_tree.delete(*self.job_tree.get_children())
        for job in self.jobs.jobs:
            self.insert_job_row(job, "end")
        self.update_count()

    def insert_job_row(self, job, index):
        if self.job_tree.exists(job["job_id"]):
            return
        self.job_tree.insert("", index, iid=job["job_id"], tags=("new",) if job["is_new"] else (), values=(
            NEW if job["is_new"] else READ, job["found_at"], job["title"], job["company"], job["location"],
            job["posted"], job.get("source", "LinkedIn"), job["search"]))

    def update_count(self):
        new = sum(job["is_new"] for job in self.jobs.jobs)
        self.count_var.set(f"{len(self.jobs.jobs)} jobs, {new} new")

    def set_new(self, ids, is_new):
        ids = {i for i in ids if self.job_tree.exists(i)}
        if not ids:
            return
        self.jobs.set_new(ids, is_new)
        for iid in ids:
            self.job_tree.set(iid, "dot", NEW if is_new else READ)
            self.job_tree.item(iid, tags=("new",) if is_new else ())
        self.update_count()

    def mark_selected(self, is_new):
        self.set_new(self.job_tree.selection(), is_new)

    def select_all(self):
        self.job_tree.selection_set(self.job_tree.get_children())

    def click_job(self, event):
        """A click on the dot switches the job between new and read."""
        row = self.job_tree.identify_row(event.y)
        if row and self.job_tree.identify_column(event.x) == "#1":
            self.set_new({row}, not self.job_tree.tag_has("new", row))
            return "break"
        return None

    def open_job(self, event):
        row = self.job_tree.identify_row(event.y)
        if row and self.job_tree.identify_column(event.x) != "#1":
            job = next((j for j in self.jobs.jobs if j["job_id"] == row), None)
            if job:
                webbrowser.open(job["url"])
                self.set_new({row}, False)

    def delete_selected(self):
        """Delete the selected jobs, with Undo for a few seconds. They don't come back as new."""
        ids = set(self.job_tree.selection())
        if not ids:
            return
        removed = self.jobs.delete(ids)
        self.job_tree.delete(*ids)
        self.update_count()
        self.undone = removed
        self.undo_var.set(f"Deleted {len(removed)} job{'' if len(removed) == 1 else 's'}.")
        self.undo_button.pack(side="left")
        if self.undo_after:
            self.root.after_cancel(self.undo_after)
        self.undo_after = self.root.after(UNDO_SECONDS * 1000, self.hide_undo)

    def undo_delete(self):
        self.jobs.restore(self.undone)
        self.render_jobs()
        self.hide_undo()

    def hide_undo(self):
        self.undo_after = None
        self.undo_var.set("")
        self.undo_button.pack_forget()

    # ---------- sources and recent checks ----------

    def open_sources(self):
        win = tk.Toplevel(self.root)
        win.title("Job boards and job sites")
        win.transient(self.root)
        win.resizable(False, False)
        win.grab_set()
        frame = ttk.Frame(win, padding=14)
        frame.pack(fill="both")
        snap = self.snapshot
        remote_on = tk.BooleanVar(value=snap["remote_on"])
        sites_on = tk.BooleanVar(value=snap["sites_on"])
        key = tk.StringVar(value=snap["jooble_key"])
        names = ", ".join(b.name for b in sources.BOARDS[:-1]) + " and " + sources.BOARDS[-1].name

        def hint(text, **pack):
            ttk.Label(frame, text=text, foreground="#666", wraplength=460, justify="left").pack(
                anchor="w", padx=(22, 0), **pack)

        ttk.Checkbutton(frame, text="Remote job boards", variable=remote_on).pack(anchor="w")
        hint(f"{names}: jobs with one of your positions in the title, open worldwide, to EMEA, the Middle "
             "East or the GCC, or to the places in your searches. Each board is read only as often as its "
             "terms allow, and each job names the board it came from.")
        hint(snap["remote_status"] or "Not read yet.", pady=(4, 10))

        ttk.Checkbutton(frame, text="Job sites", variable=sites_on).pack(anchor="w")
        hint("ReliefWeb (UN and NGO jobs; no key) and Jooble (needs a free API key) look for your positions "
             "in the places of your searches. Each is read at most hourly.")
        row = ttk.Frame(frame)
        row.pack(anchor="w", padx=(22, 0), pady=4)
        ttk.Label(row, text="Jooble API key").pack(side="left")
        ttk.Entry(row, textvariable=key, width=40, show="*").pack(side="left", padx=6)
        link = ttk.Label(row, text="Get a key", foreground="#0645ad", cursor="hand2")
        link.pack(side="left")
        link.bind("<Button-1>", lambda _e: webbrowser.open(sources.JOOBLE_KEY_PAGE))
        for site in (sources.RELIEFWEB, sources.JOOBLE):
            hint(f"{site}: {snap['site_status'].get(site, 'Not read yet.')}")

        def save():
            self.commands.put(("sources", {"remote_on": remote_on.get(), "sites_on": sites_on.get(),
                                           "jooble_key": key.get().strip()}))
            win.destroy()

        buttons = ttk.Frame(frame)
        buttons.pack(pady=(12, 0))
        ttk.Button(buttons, text="Save", command=save).pack(side="left")
        ttk.Button(buttons, text="Cancel", command=win.destroy).pack(side="left", padx=6)

    def open_rounds(self):
        if self.rounds_window and self.rounds_window.winfo_exists():
            self.rounds_window.lift()
            return
        win = self.rounds_window = tk.Toplevel(self.root)
        win.title("Recent checks")
        win.geometry("980x420")
        frame = ttk.Frame(win, padding=10)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, foreground="#555", wraplength=940, justify="left", text=(
            "The last 100 checks: when each started, what started it, how long it took and what it found. "
            "One shown as unfinished was cut short when the app closed; a scheduled one marked late started "
            "a minute or more after it was due (the PC was asleep or busy).")).pack(anchor="w", pady=(0, 6))
        self.rounds_tree = self.make_tree(frame, height=15, columns=[
            ("started", "Started", 140), ("trigger", "Started by", 170), ("took", "Took", 80),
            ("result", "Result", 560)])
        self.rounds_tree.tag_configure("odd", foreground="#b00020")
        self.rounds_tree.pack(fill="both", expand=True)
        self.fill_rounds()

    def fill_rounds(self):
        if not (self.rounds_window and self.rounds_window.winfo_exists()):
            return
        tree = self.rounds_tree
        tree.delete(*tree.get_children())
        for round_ in self.snapshot["rounds"]:
            started, trigger, took, result, late = describe_round(round_)
            odd = late or took == "unfinished"
            tree.insert("", "end", values=(started, trigger, took, result), tags=("odd",) if odd else ())


def write_json(path, data):
    """Write through a temporary file, so a crash mid-write can't leave half a file."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def already_running():
    """True if another copy of the app is open (two copies would send every job twice)."""
    if sys.platform != "win32":
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW(None, False, "LinkedInJobsApp")  # released when this process exits
    return ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS


def main():
    root = tk.Tk()
    if already_running():
        root.withdraw()
        messagebox.showinfo(APP_TITLE, "LinkedIn Jobs is already open. Look for it on the taskbar.")
        root.destroy()
        return
    JobsApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
