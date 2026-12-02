#!/usr/bin/env python3
"""
RemindMe - schedule, due dates & pop-up reminders for Ubuntu/Linux.

How it works
  * remindme.py gui      -> the app window (add / edit / search / done tasks)
  * remindme.py daemon   -> tiny background process that watches your tasks and
                            pops a window on your screen when a reminder is due.
                            It keeps running when the app window is CLOSED and
                            auto-starts when you log in (after `install`).
  * remindme.py add "Submit report @tomorrow 5pm !high #school r0,30,1d"
  * remindme.py list | done ID | snooze ID 30 | status | install | uninstall

Quick-add syntax (works in the app's top bar and in `add`):
  @when     @tomorrow 5pm   @fri 14:30   @in 2h   @dec 5 3pm   @2026-12-05 09:00
  !high / !med / !low         priority
  #name                       category
  ~daily / ~weekly / ~monthly / ~yearly   repeat
  r0,30,1d                    remind me at these times BEFORE the due time
                              (minutes, or with m/h/d/w suffix). 0 = at due time.
"""
import calendar
import fcntl
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import ttk, messagebox
except ImportError:  # daemon/CLI still work without tkinter
    tk = None

APP = "remindme"
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / APP
DB_PATH = DATA_DIR / "tasks.db"
LOCK_PATH = DATA_DIR / "daemon.lock"
SELF = Path(__file__).resolve()

FMT = "%Y-%m-%d %H:%M"
TS = "%Y-%m-%d %H:%M:%S"
DEFAULT_OFFSETS = [0, 15]  # minutes before due time
PRIORITY_NAMES = {0: "Low", 1: "Medium", 2: "High"}
PRIORITY_COLORS = {0: "#1a73e8", 1: "#f29900", 2: "#d93025"}
SNOOZES = {"5 minutes": 5, "10 minutes": 10, "30 minutes": 30,
           "1 hour": 60, "3 hours": 180, "Tomorrow": 1440}
REPEATS = ["", "daily", "weekly", "monthly", "yearly"]


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
def db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    c.executescript("""
    CREATE TABLE IF NOT EXISTS tasks(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        notes TEXT DEFAULT '',
        category TEXT DEFAULT '',
        priority INTEGER DEFAULT 1,
        due TEXT,
        repeat TEXT DEFAULT '',
        offsets TEXT DEFAULT '0,15',
        status TEXT DEFAULT 'pending',
        created TEXT
    );
    CREATE TABLE IF NOT EXISTS reminders(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER,
        fire_at TEXT,
        fired INTEGER DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_rem ON reminders(fired, fire_at);
    """)
    return c


def now_s():
    return datetime.now().strftime(TS)


def to_minutes(tok):
    tok = tok.strip().lower()
    m = re.fullmatch(r"(\d+)\s*(m|min|mins|h|hr|hrs|d|day|days|w|wk|wks)?", tok)
    if not m:
        raise ValueError(f"Bad reminder time: '{tok}'")
    n, unit = int(m.group(1)), (m.group(2) or "m")
    mult = {"m": 1, "min": 1, "mins": 1, "h": 60, "hr": 60, "hrs": 60,
            "d": 1440, "day": 1440, "days": 1440, "w": 10080, "wk": 10080, "wks": 10080}
    return n * mult[unit]


def parse_offsets(s):
    if isinstance(s, (list, tuple)):
        return sorted(set(int(x) for x in s), reverse=True)
    toks = [t for t in re.split(r"[,\s]+", (s or "").strip()) if t]
    return sorted(set(to_minutes(t) for t in toks), reverse=True)


def rebuild(c, tid):
    """Recreate the not-yet-fired reminders of a task from its due date + offsets."""
    c.execute("DELETE FROM reminders WHERE task_id=? AND fired=0", (tid,))
    t = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if not t or t["status"] != "pending" or not t["due"]:
        return
    due = datetime.strptime(t["due"], FMT)
    for o in parse_offsets(t["offsets"]):
        fire = due - timedelta(minutes=o)
        if fire >= datetime.now() - timedelta(minutes=1):
            c.execute("INSERT INTO reminders(task_id,fire_at) VALUES(?,?)",
                      (tid, fire.strftime(TS)))


def add_task(c, title, due, notes="", category="", priority=1, repeat="", offsets=None):
    offsets = DEFAULT_OFFSETS if offsets is None else offsets
    cur = c.execute(
        "INSERT INTO tasks(title,notes,category,priority,due,repeat,offsets,created) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (title, notes, category, priority, due.strftime(FMT) if due else None,
         repeat, ",".join(str(o) for o in offsets), now_s()))
    tid = cur.lastrowid
    rebuild(c, tid)
    c.commit()
    return tid


def step(d, rep):
    if rep == "daily":
        return d + timedelta(days=1)
    if rep == "weekly":
        return d + timedelta(days=7)
    if rep == "monthly":
        y, m = (d.year + (d.month // 12), d.month % 12 + 1)
        return d.replace(year=y, month=m, day=min(d.day, calendar.monthrange(y, m)[1]))
    if rep == "yearly":
        try:
            return d.replace(year=d.year + 1)
        except ValueError:  # Feb 29
            return d.replace(year=d.year + 1, day=28)
    return d


def complete(c, tid):
    t = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if not t:
        return
    if t["repeat"] and t["due"]:
        due = step(datetime.strptime(t["due"], FMT), t["repeat"])
        while due <= datetime.now():
            due = step(due, t["repeat"])
        c.execute("UPDATE tasks SET due=? WHERE id=?", (due.strftime(FMT), tid))
        rebuild(c, tid)
    else:
        c.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
        c.execute("DELETE FROM reminders WHERE task_id=? AND fired=0", (tid,))
    c.commit()


def snooze(c, tid, minutes):
    fire = datetime.now() + timedelta(minutes=minutes)
    c.execute("INSERT INTO reminders(task_id,fire_at) VALUES(?,?)", (tid, fire.strftime(TS)))
    c.commit()


# --------------------------------------------------------------------------- #
# Natural-language date parsing
# --------------------------------------------------------------------------- #
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
TIME_RE = re.compile(r"\b(\d{1,2}(?::\d{2})?\s*(?:am|pm)|\d{1,2}:\d{2}|noon|midnight)\b")


def _parse_time(tok):
    tok = tok.strip().lower()
    if tok == "noon":
        return 12, 0
    if tok == "midnight":
        return 0, 0
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", tok)
    if not m:
        raise ValueError(f"Can't read time '{tok}'")
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    if h > 23 or mi > 59:
        raise ValueError(f"Invalid time '{tok}'")
    return h, mi


def parse_when(text, now=None):
    """'tomorrow 5pm', 'fri 14:30', 'in 2h', 'dec 5 3pm', '2026-12-05 09:00', '17:30'..."""
    now = now or datetime.now()
    s = text.strip().lower()
    if not s:
        raise ValueError("Empty date")
    s = s.replace(" at ", " ").replace(",", " ")

    m = re.fullmatch(r"in\s+(\d+)\s*(m|min|mins|minutes?|h|hr|hrs|hours?|d|days?|w|weeks?)", s)
    if m:
        n, u = int(m.group(1)), m.group(2)[0]
        delta = {"m": timedelta(minutes=n), "h": timedelta(hours=n),
                 "d": timedelta(days=n), "w": timedelta(weeks=n)}[u]
        return (now + delta).replace(second=0, microsecond=0)

    tm = TIME_RE.search(s)
    hm = None
    if tm:
        hm = _parse_time(tm.group(1))
        s = (s[:tm.start()] + " " + s[tm.end():]).strip()
    s = re.sub(r"\s+", " ", s)
    h, mi = hm if hm else (9, 0)

    def at(d):
        return datetime(d.year, d.month, d.day, h, mi)

    today = now.date()
    if s == "":
        if not hm:
            raise ValueError("Couldn't understand that date")
        d = at(today)
        return d if d > now else d + timedelta(days=1)
    if s == "today":
        return at(today)
    if s in ("tomorrow", "tmr", "tom"):
        return at(today + timedelta(days=1))

    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return at(datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date())

    m = re.fullmatch(r"(?:(next)\s+)?([a-z]{3})[a-z]*", s)
    if m and m.group(2) in WEEKDAYS:
        wd = WEEKDAYS.index(m.group(2))
        ahead = (wd - today.weekday()) % 7
        if ahead == 0 and (m.group(1) or at(today) <= now):
            ahead = 7
        return at(today + timedelta(days=ahead))

    m = (re.fullmatch(r"([a-z]{3})[a-z]*\.?\s+(\d{1,2})(?:\s+(\d{4}))?", s)
         or re.fullmatch(r"(\d{1,2})\s+([a-z]{3})[a-z]*\.?(?:\s+(\d{4}))?", s))
    if m:
        a, b, yr = m.group(1), m.group(2), m.group(3)
        mon, day = (a, b) if a.isalpha() else (b, a)
        if mon[:3] in MONTHS:
            mon_i, day_i = MONTHS.index(mon[:3]) + 1, int(day)
            year = int(yr) if yr else today.year
            d = datetime(year, mon_i, day_i)
            if not yr and at(d.date()) < now:
                d = datetime(year + 1, mon_i, day_i)
            return at(d.date())

    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?", s)  # M/D[/YYYY]
    if m:
        mon_i, day_i = int(m.group(1)), int(m.group(2))
        yr = m.group(3)
        year = (int(yr) + (2000 if len(yr) == 2 else 0)) if yr else today.year
        d = datetime(year, mon_i, day_i)
        if not yr and at(d.date()) < now:
            d = datetime(year + 1, mon_i, day_i)
        return at(d.date())

    raise ValueError(f"Couldn't understand date '{text}'")


def parse_quick(text):
    """Split 'Title @when !high #cat ~weekly r0,30' into fields."""
    pr, cat, rep, offs, when = 1, "", "", None, None

    m = re.search(r"@(.+?)(?=\s+[!#~]|\s+r\d|$)", text)
    if m:
        when = m.group(1).strip()
        text = text[:m.start()] + text[m.end():]
    m = re.search(r"(?:^|\s)!(high|h|med|medium|m|low|l)\b", text, re.I)
    if m:
        pr = {"h": 2, "m": 1, "l": 0}[m.group(1)[0].lower()]
        text = text[:m.start()] + " " + text[m.end():]
    m = re.search(r"(?:^|\s)#(\w[\w-]*)", text)
    if m:
        cat = m.group(1)
        text = text[:m.start()] + " " + text[m.end():]
    m = re.search(r"(?:^|\s)~(daily|weekly|monthly|yearly)\b", text, re.I)
    if m:
        rep = m.group(1).lower()
        text = text[:m.start()] + " " + text[m.end():]
    m = re.search(r"(?:^|\s)r(\d[\w,]*)(?=\s|$)", text)
    if m:
        offs = parse_offsets(m.group(1))
        text = text[:m.start()] + " " + text[m.end():]
    title = re.sub(r"\s+", " ", text).strip()
    due = parse_when(when) if when else None
    return dict(title=title, due=due, priority=pr, category=cat, repeat=rep, offsets=offs)


# --------------------------------------------------------------------------- #
# Notifications / sound
# --------------------------------------------------------------------------- #
def notify(title, body):
    if shutil.which("notify-send"):
        subprocess.Popen(["notify-send", "-a", "RemindMe", "-u", "critical",
                          "-i", "appointment-soon", title, body],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def beep():
    if not shutil.which("paplay"):
        return
    for p in ("/usr/share/sounds/freedesktop/stereo/alarm-clock-elapsed.oga",
              "/usr/share/sounds/freedesktop/stereo/complete.oga",
              "/usr/share/sounds/freedesktop/stereo/bell.oga"):
        if os.path.exists(p):
            subprocess.Popen(["paplay", p], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return


def rel_text(due_s):
    if not due_s:
        return ""
    secs = int((datetime.strptime(due_s, FMT) - datetime.now()).total_seconds())
    past, secs = secs < 0, abs(secs)
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    mi = rem // 60
    if d:
        txt = f"{d}d {h}h"
    elif h:
        txt = f"{h}h {mi}m"
    else:
        txt = f"{mi}m"
    return f"overdue {txt}" if past else f"in {txt}"


def pretty_due(due_s):
    if not due_s:
        return "No due date"
    return datetime.strptime(due_s, FMT).strftime("%a %d %b %Y, %H:%M")


# --------------------------------------------------------------------------- #
# Background daemon
# --------------------------------------------------------------------------- #
def daemon_running():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    f = open(LOCK_PATH, "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(f, fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        f.close()


def start_daemon_detached():
    if daemon_running():
        return
    subprocess.Popen([sys.executable, str(SELF), "daemon"], start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def check_due(c, running):
    rows = c.execute(
        "SELECT r.id rid, r.task_id tid FROM reminders r JOIN tasks t ON t.id=r.task_id "
        "WHERE r.fired=0 AND r.fire_at<=? AND t.status='pending' ORDER BY r.fire_at",
        (now_s(),)).fetchall()
    if not rows:
        return
    c.executemany("UPDATE reminders SET fired=1 WHERE id=?", [(r["rid"],) for r in rows])
    c.commit()
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    for tid in dict.fromkeys(r["tid"] for r in rows):  # one popup per task
        p = running.get(tid)
        if p and p.poll() is None:
            continue
        t = c.execute("SELECT title, due FROM tasks WHERE id=?", (tid,)).fetchone()
        notify("⏰ " + t["title"], f"{pretty_due(t['due'])}  ({rel_text(t['due'])})")
        beep()
        running[tid] = subprocess.Popen([sys.executable, str(SELF), "popup", str(tid)],
                                        env=env, start_new_session=True)
        time.sleep(0.6)


def daemon():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(LOCK_PATH, "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("RemindMe daemon is already running.")
        return
    lock.seek(0)
    lock.truncate()
    lock.write(str(os.getpid()))
    lock.flush()

    c = db()
    today = datetime.now().strftime("%Y-%m-%d")
    pend = c.execute("SELECT due FROM tasks WHERE status='pending' AND due IS NOT NULL").fetchall()
    n_today = sum(1 for r in pend if r["due"].startswith(today))
    n_over = sum(1 for r in pend if r["due"] < datetime.now().strftime(FMT))
    if n_today or n_over:
        notify("RemindMe", f"{n_today} due today, {n_over} overdue")

    running = {}
    while True:
        try:
            check_due(c, running)
        except sqlite3.Error:
            try:
                c = db()
            except Exception:
                pass
        except Exception as e:  # never die
            print("daemon error:", e, file=sys.stderr)
        time.sleep(10)


# --------------------------------------------------------------------------- #
# Pop-up window
# --------------------------------------------------------------------------- #
def popup(task_id):
    c = db()
    t = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not t or t["status"] != "pending":
        return
    color = PRIORITY_COLORS.get(t["priority"], "#f29900")
    root = tk.Tk()
    root.title("⏰ Reminder")
    root.configure(bg="white")
    root.resizable(False, False)

    head = tk.Frame(root, bg=color)
    head.pack(fill="x")
    tk.Label(head, text="⏰  REMINDER  ·  " + PRIORITY_NAMES[t["priority"]].upper(),
             bg=color, fg="white", font=("Ubuntu", 10, "bold"), pady=8).pack()

    body = tk.Frame(root, bg="white", padx=22, pady=14)
    body.pack(fill="both")
    tk.Label(body, text=t["title"], bg="white", font=("Ubuntu", 17, "bold"),
             wraplength=400, justify="left").pack(anchor="w")
    tk.Label(body, text=f"{pretty_due(t['due'])}   ·   {rel_text(t['due'])}", bg="white",
             fg=color, font=("Ubuntu", 11, "bold")).pack(anchor="w", pady=(6, 0))
    if t["category"]:
        tk.Label(body, text="#" + t["category"], bg="white", fg="#666").pack(anchor="w")
    if t["notes"]:
        tk.Label(body, text=t["notes"], bg="white", fg="#333", wraplength=400,
                 justify="left", pady=8).pack(anchor="w")

    def act_done():
        complete(db(), task_id)
        root.destroy()

    def act_snooze():
        snooze(db(), task_id, SNOOZES[snz.get()])
        root.destroy()

    row = tk.Frame(body, bg="white")
    row.pack(fill="x", pady=(16, 0))
    tk.Button(row, text="✔ Done", command=act_done, bg="#188038", fg="white",
              activebackground="#137333", activeforeground="white", relief="flat",
              padx=16, pady=6, font=("Ubuntu", 11, "bold")).pack(side="left")
    snz = tk.StringVar(value="10 minutes")
    ttk.Combobox(row, textvariable=snz, values=list(SNOOZES), width=10,
                 state="readonly").pack(side="left", padx=(14, 4))
    tk.Button(row, text="Snooze", command=act_snooze, relief="flat", bg="#e8eaed",
              padx=12, pady=6).pack(side="left")
    tk.Button(row, text="Dismiss", command=root.destroy, relief="flat", bg="#e8eaed",
              padx=12, pady=6).pack(side="right")

    root.update_idletasks()
    w, h = max(460, root.winfo_reqwidth()), root.winfo_reqheight()
    x, y = (root.winfo_screenwidth() - w) // 2, (root.winfo_screenheight() - h) // 3
    root.geometry(f"{w}x{h}+{x}+{y}")

    def keep_on_top():
        root.attributes("-topmost", True)
        root.lift()
        root.after(3000, keep_on_top)

    keep_on_top()
    root.focus_force()
    root.mainloop()


# --------------------------------------------------------------------------- #
# Main application window
# --------------------------------------------------------------------------- #
class TaskDialog:
    def __init__(self, parent, task=None, on_save=None):
        self.task, self.on_save = task, on_save
        w = self.win = tk.Toplevel(parent)
        w.title("Edit task" if task else "New task")
        w.transient(parent)
        w.grab_set()
        pad = dict(padx=8, pady=5)
        f = ttk.Frame(w, padding=14)
        f.pack(fill="both", expand=True)
        f.columnconfigure(1, weight=1)

        ttk.Label(f, text="Title").grid(row=0, column=0, sticky="w", **pad)
        self.title = ttk.Entry(f, width=48)
        self.title.grid(row=0, column=1, columnspan=2, sticky="ew", **pad)

        ttk.Label(f, text="Due").grid(row=1, column=0, sticky="w", **pad)
        self.due = ttk.Entry(f)
        self.due.grid(row=1, column=1, sticky="ew", **pad)
        self.preview = ttk.Label(f, text="", foreground="#188038", width=24)
        self.preview.grid(row=1, column=2, sticky="w")
        self.due.bind("<KeyRelease>", lambda e: self.update_preview())

        ttk.Label(f, text="Category").grid(row=2, column=0, sticky="w", **pad)
        self.cat = ttk.Entry(f)
        self.cat.grid(row=2, column=1, sticky="ew", **pad)

        ttk.Label(f, text="Priority").grid(row=3, column=0, sticky="w", **pad)
        self.pri = ttk.Combobox(f, values=["Low", "Medium", "High"], state="readonly", width=12)
        self.pri.grid(row=3, column=1, sticky="w", **pad)

        ttk.Label(f, text="Repeat").grid(row=4, column=0, sticky="w", **pad)
        self.rep = ttk.Combobox(f, values=["never", "daily", "weekly", "monthly", "yearly"],
                                state="readonly", width=12)
        self.rep.grid(row=4, column=1, sticky="w", **pad)

        ttk.Label(f, text="Remind me").grid(row=5, column=0, sticky="w", **pad)
        self.offs = ttk.Entry(f)
        self.offs.grid(row=5, column=1, sticky="ew", **pad)
        ttk.Label(f, text="before due (e.g. 0, 15, 1h, 1d)", foreground="#666").grid(
            row=5, column=2, sticky="w")

        ttk.Label(f, text="Notes").grid(row=6, column=0, sticky="nw", **pad)
        self.notes = tk.Text(f, height=5, width=40, wrap="word")
        self.notes.grid(row=6, column=1, columnspan=2, sticky="ew", **pad)

        bar = ttk.Frame(f)
        bar.grid(row=7, column=0, columnspan=3, sticky="e", pady=(10, 0))
        ttk.Button(bar, text="Cancel", command=w.destroy).pack(side="right", padx=4)
        ttk.Button(bar, text="Save", command=self.save).pack(side="right")

        if task:
            self.title.insert(0, task["title"])
            self.due.insert(0, task["due"] or "")
            self.cat.insert(0, task["category"] or "")
            self.pri.set(PRIORITY_NAMES[task["priority"]])
            self.rep.set(task["repeat"] or "never")
            self.offs.insert(0, task["offsets"])
            self.notes.insert("1.0", task["notes"] or "")
        else:
            d = datetime.now() + timedelta(hours=1)
            d = d.replace(minute=(d.minute // 5) * 5, second=0, microsecond=0)
            self.due.insert(0, d.strftime(FMT))
            self.pri.set("Medium")
            self.rep.set("never")
            self.offs.insert(0, ",".join(str(o) for o in DEFAULT_OFFSETS))
        self.update_preview()
        self.title.focus_set()
        w.bind("<Escape>", lambda e: w.destroy())

    def update_preview(self):
        s = self.due.get().strip()
        if not s:
            self.preview.config(text="(no due date)", foreground="#666")
            return
        try:
            self.preview.config(text="→ " + parse_when(s).strftime("%a %d %b, %H:%M"),
                                foreground="#188038")
        except Exception:
            self.preview.config(text="? can't read date", foreground="#d93025")

    def save(self):
        title = self.title.get().strip()
        if not title:
            messagebox.showwarning("RemindMe", "Please enter a title.", parent=self.win)
            return
        try:
            due = parse_when(self.due.get()) if self.due.get().strip() else None
            offs = parse_offsets(self.offs.get())
        except ValueError as e:
            messagebox.showerror("RemindMe", str(e), parent=self.win)
            return
        rep = self.rep.get()
        data = dict(title=title, due=due, notes=self.notes.get("1.0", "end").strip(),
                    category=self.cat.get().strip().lstrip("#"),
                    priority={"Low": 0, "Medium": 1, "High": 2}[self.pri.get()],
                    repeat="" if rep == "never" else rep, offsets=offs)
        self.win.destroy()
        self.on_save(self.task["id"] if self.task else None, data)


class App:
    FILTERS = ["Upcoming", "Today", "Overdue", "Done", "All"]

    def __init__(self):
        self.c = db()
        r = self.root = tk.Tk()
        r.title("RemindMe")
        r.geometry("900x560")
        r.minsize(720, 420)
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Treeview", rowheight=28)

        top = ttk.Frame(r, padding=(10, 10, 10, 4))
        top.pack(fill="x")
        self.quick = ttk.Entry(top, font=("Ubuntu", 11))
        self.quick.pack(side="left", fill="x", expand=True, ipady=4)
        self.quick.bind("<Return>", lambda e: self.quick_add())
        ttk.Button(top, text="Add", command=self.quick_add).pack(side="left", padx=6)
        ttk.Button(top, text="+ Detailed…", command=self.new_task).pack(side="left")
        ttk.Label(r, foreground="#666", padding=(12, 0, 0, 6),
                  text="Quick add:  Pay rent @fri 5pm !high #home r0,1d     "
                       "(@when  !priority  #category  ~repeat  rMINUTES-BEFORE)").pack(anchor="w")

        bar = ttk.Frame(r, padding=(10, 0, 10, 6))
        bar.pack(fill="x")
        self.flt = tk.StringVar(value="Upcoming")
        for name in self.FILTERS:
            ttk.Radiobutton(bar, text=name, value=name, variable=self.flt,
                            command=self.refresh).pack(side="left", padx=4)
        self.search = tk.StringVar()
        self.search.trace_add("write", lambda *a: self.refresh())
        ttk.Entry(bar, textvariable=self.search, width=22).pack(side="right")
        ttk.Label(bar, text="Search:").pack(side="right", padx=4)

        cols = ("title", "due", "in", "prio", "cat", "rep")
        self.tree = ttk.Treeview(r, columns=cols, show="headings", selectmode="browse")
        for col, text, w, anc in [("title", "Task", 340, "w"), ("due", "Due", 150, "w"),
                                  ("in", "When", 110, "w"), ("prio", "Priority", 70, "w"),
                                  ("cat", "Category", 90, "w"), ("rep", "Repeat", 70, "w")]:
            self.tree.heading(col, text=text)
            self.tree.column(col, width=w, anchor=anc)
        self.tree.tag_configure("overdue", foreground="#d93025")
        self.tree.tag_configure("today", foreground="#e37400")
        self.tree.tag_configure("done", foreground="#999999")
        self.tree.pack(fill="both", expand=True, padx=10)
        self.tree.bind("<Double-1>", lambda e: self.edit_task())
        self.tree.bind("<Delete>", lambda e: self.delete_task())
        self.tree.bind("<Return>", lambda e: self.edit_task())

        btns = ttk.Frame(r, padding=10)
        btns.pack(fill="x")
        for text, cmd in [("✔ Done", self.mark_done), ("Snooze 1h", self.snooze_1h),
                          ("Edit", self.edit_task), ("Delete", self.delete_task)]:
            ttk.Button(btns, text=text, command=cmd).pack(side="left", padx=3)
        self.status = ttk.Label(btns, text="")
        self.status.pack(side="right")

        r.bind("<Control-n>", lambda e: self.new_task())
        r.bind("<Control-f>", lambda e: self.quick.focus_set())
        self.quick.focus_set()
        self.refresh()
        self.tick()

    # -- data ---------------------------------------------------------------
    def rows(self):
        now = datetime.now().strftime(FMT)
        today = datetime.now().strftime("%Y-%m-%d")
        f = self.flt.get()
        q = self.search.get().strip().lower()
        out = []
        for t in self.c.execute("SELECT * FROM tasks ORDER BY due IS NULL, due, id"):
            if f == "Done":
                ok = t["status"] == "done"
            elif f == "All":
                ok = True
            else:
                ok = t["status"] == "pending"
                if ok and f == "Today":
                    ok = bool(t["due"]) and t["due"].startswith(today)
                elif ok and f == "Overdue":
                    ok = bool(t["due"]) and t["due"] < now
            if ok and q and q not in (t["title"] + " " + (t["category"] or "") + " " +
                                      (t["notes"] or "")).lower():
                ok = False
            if ok:
                out.append(t)
        if f == "Done":
            out.reverse()
        return out

    def refresh(self):
        sel = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        now = datetime.now().strftime(FMT)
        today = datetime.now().strftime("%Y-%m-%d")
        for t in self.rows():
            tags = ()
            if t["status"] == "done":
                tags = ("done",)
            elif t["due"] and t["due"] < now:
                tags = ("overdue",)
            elif t["due"] and t["due"].startswith(today):
                tags = ("today",)
            self.tree.insert("", "end", iid=str(t["id"]), tags=tags, values=(
                t["title"], t["due"] or "—", "" if t["status"] == "done" else rel_text(t["due"]),
                PRIORITY_NAMES[t["priority"]], t["category"] or "", t["repeat"] or ""))
        if sel and self.tree.exists(sel[0]):
            self.tree.selection_set(sel[0])
        up = self.c.execute("SELECT COUNT(*) FROM tasks WHERE status='pending'").fetchone()[0]
        ov = self.c.execute("SELECT COUNT(*) FROM tasks WHERE status='pending' AND due<?",
                            (now,)).fetchone()[0]
        alive = daemon_running()
        self.status.config(
            text=f"{up} pending · {ov} overdue    " +
                 ("● Reminders running in background" if alive else "○ Background reminder service OFF"),
            foreground="#188038" if alive else "#d93025")

    def tick(self):
        if not daemon_running():
            start_daemon_detached()
        self.refresh()
        self.root.after(30000, self.tick)

    def selected(self):
        s = self.tree.selection()
        return int(s[0]) if s else None

    # -- actions ------------------------------------------------------------
    def quick_add(self):
        text = self.quick.get().strip()
        if not text:
            return
        try:
            p = parse_quick(text)
        except ValueError as e:
            messagebox.showerror("RemindMe", str(e))
            return
        if not p["title"]:
            messagebox.showwarning("RemindMe", "Add a title too.")
            return
        add_task(self.c, p["title"], p["due"], category=p["category"], priority=p["priority"],
                 repeat=p["repeat"], offsets=p["offsets"])
        self.quick.delete(0, "end")
        self.refresh()

    def new_task(self):
        TaskDialog(self.root, None, self.save)

    def edit_task(self):
        tid = self.selected()
        if tid is None:
            return
        t = self.c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        TaskDialog(self.root, t, self.save)

    def save(self, tid, d):
        if tid is None:
            add_task(self.c, d["title"], d["due"], d["notes"], d["category"], d["priority"],
                     d["repeat"], d["offsets"])
        else:
            self.c.execute(
                "UPDATE tasks SET title=?,notes=?,category=?,priority=?,due=?,repeat=?,offsets=? "
                "WHERE id=?",
                (d["title"], d["notes"], d["category"], d["priority"],
                 d["due"].strftime(FMT) if d["due"] else None, d["repeat"],
                 ",".join(str(o) for o in d["offsets"]), tid))
            rebuild(self.c, tid)
            self.c.commit()
        self.refresh()

    def mark_done(self):
        tid = self.selected()
        if tid is not None:
            complete(self.c, tid)
            self.refresh()

    def snooze_1h(self):
        tid = self.selected()
        if tid is not None:
            snooze(self.c, tid, 60)
            messagebox.showinfo("RemindMe", "You'll be reminded again in 1 hour.")

    def delete_task(self):
        tid = self.selected()
        if tid is None:
            return
        if messagebox.askyesno("RemindMe", "Delete this task?"):
            self.c.execute("DELETE FROM reminders WHERE task_id=?", (tid,))
            self.c.execute("DELETE FROM tasks WHERE id=?", (tid,))
            self.c.commit()
            self.refresh()


def gui():
    if tk is None:
        sys.exit("tkinter missing. Run: sudo apt install python3-tk")
    start_daemon_detached()
    App().root.mainloop()


# --------------------------------------------------------------------------- #
# Install / CLI
# --------------------------------------------------------------------------- #
def install():
    autostart = Path.home() / ".config/autostart"
    apps = Path.home() / ".local/share/applications"
    autostart.mkdir(parents=True, exist_ok=True)
    apps.mkdir(parents=True, exist_ok=True)
    py = shutil.which("python3") or sys.executable
    (autostart / "remindme-daemon.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=RemindMe Reminder Service\n"
        f"Exec={py} {SELF} daemon\nX-GNOME-Autostart-enabled=true\nNoDisplay=true\n")
    (apps / "remindme.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=RemindMe\nComment=Schedule & reminders\n"
        f"Exec={py} {SELF} gui\nIcon=appointment-new\nTerminal=false\n"
        "Categories=Office;Utility;\n")
    bindir = Path.home() / ".local/bin"
    bindir.mkdir(parents=True, exist_ok=True)
    link = bindir / "remindme"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(SELF)
    SELF.chmod(0o755)
    start_daemon_detached()
    print("Installed.\n - Reminder service auto-starts at login and is running now.\n"
          " - Open 'RemindMe' from your app menu, or run: remindme gui\n"
          " - Quick add from terminal: remindme add \"Call mom @tomorrow 6pm\"")


def uninstall():
    for p in (Path.home() / ".config/autostart/remindme-daemon.desktop",
              Path.home() / ".local/share/applications/remindme.desktop",
              Path.home() / ".local/bin/remindme"):
        if p.is_symlink() or p.exists():
            p.unlink()
    subprocess.run(["pkill", "-f", f"{SELF} daemon"])
    print("Uninstalled (your tasks are kept in", DB_PATH, ")")


def cli(argv):
    cmd = argv[0] if argv else "gui"
    c = None
    if cmd == "gui":
        gui()
    elif cmd == "daemon":
        daemon()
    elif cmd == "popup":
        popup(int(argv[1]))
    elif cmd == "install":
        install()
    elif cmd == "uninstall":
        uninstall()
    elif cmd == "status":
        print("daemon:", "running" if daemon_running() else "NOT running")
    elif cmd == "add" and len(argv) > 1:
        p = parse_quick(" ".join(argv[1:]))
        c = db()
        tid = add_task(c, p["title"], p["due"], category=p["category"], priority=p["priority"],
                       repeat=p["repeat"], offsets=p["offsets"])
        print(f"Added #{tid}: {p['title']}  [{p['due'].strftime(FMT) if p['due'] else 'no date'}]")
    elif cmd == "list":
        c = db()
        for t in c.execute("SELECT * FROM tasks WHERE status='pending' ORDER BY due IS NULL, due"):
            print(f"#{t['id']:<4} {t['due'] or '—':<17} {rel_text(t['due']):<16} "
                  f"{PRIORITY_NAMES[t['priority']]:<7} {t['title']}")
    elif cmd == "done" and len(argv) > 1:
        complete(db(), int(argv[1]))
        print("Done.")
    elif cmd == "snooze" and len(argv) > 2:
        snooze(db(), int(argv[1]), to_minutes(argv[2]))
        print("Snoozed.")
    else:
        print(__doc__)


if __name__ == "__main__":
    cli(sys.argv[1:])
