# /// script
# requires-python = ">=3.10"
# dependencies = ["pyside6-essentials>=6.7", "keyring>=25"]
# ///
"""Torn status widget: a small always-on-top card showing your current state in Torn.

Run with:  uv run torn_widget.py          (--demo shows sample data, no key needed)
"""
from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import keyring
from PySide6.QtCore import QObject, QSettings, QStandardPaths, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import (
    QApplication, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMenu,
    QProgressBar, QPushButton, QToolButton, QVBoxLayout, QWidget,
)

APP = "torn-widget"
API_URL = "https://api.torn.com/v2/user"
SELECTIONS = "basic,bars,cooldowns,money,travel"
EXTRA_SELECTIONS = "virus,organizedcrime"  # left out if the key doesn't allow them
NEW_KEY_URL = (
    "https://www.torn.com/preferences.php#tab=api?step=addNewKey"
    f"&title=Desktop%20widget&user={SELECTIONS},{EXTRA_SELECTIONS},races,racingrecords&torn=items&racing=tracks"
)
POLL_SECONDS = 30
MIN_REFRESH_SECONDS = 5
RACE_RESULT_SECONDS = 24 * 3600  # how long a finished race stays up if not cleared

# Torn error codes that retrying can't fix. Repeating a bad key can get an IP banned.
KEY_ERRORS = {
    1: "No API key was sent.",
    2: "Torn doesn't recognise that key.",
    10: "Key owner is in federal jail.",
    13: "Key disabled: owner has been inactive.",
    16: "Key needs Limited access, or a custom key.",
    18: "This key is paused in Torn's settings.",
}
BACKOFF_SECONDS = {5: 60, 8: 900, 9: 300}


# ---------------------------------------------------------------- data model

@dataclass
class Bar:
    current: int
    maximum: int
    full_at: float | None


@dataclass
class Crime:
    """The organized crime you're in. Lists are only filled while it can still be fixed."""
    name: str
    difficulty: int
    status: str
    ready_at: float | None
    filled: int
    slots: int
    open_roles: list[str]
    missing_tools: list[tuple[str, int]]  # (who, item id)


@dataclass
class Race:
    id: int
    title: str
    track_id: int
    status: str  # open, in_progress or finished
    laps: int
    start: int
    drivers: int
    max_drivers: int
    pot: int  # entry fees added up; Torn doesn't report the actual prize
    car: str
    car_item_id: int | None
    best_lap: float | None
    place: int | None
    crashed: bool
    winner_id: int | None


@dataclass
class Status:
    name: str
    level: int
    state: str
    where: str
    detail: str
    until: float | None
    wallet: int
    bars: dict[str, Bar]
    chain_current: int
    chain_max: int
    chain_modifier: float
    chain_breaks_at: float | None
    chain_cooldown_until: float | None
    cooldowns: dict[str, float | None] = field(default_factory=dict)
    bank_amount: int | None = None
    bank_profit: int = 0
    bank_until: float | None = None
    has_extras: bool = False  # False: the key can't read virus and organized crime
    virus_name: str = ""
    virus_until: float | None = None
    crime: Crime | None = None
    crime_note: str = "Not in a crime"


def deadline(value: int | None, now: float) -> float | None:
    """Turn seconds-remaining or a unix timestamp into a timestamp; None if passed."""
    if not value or value < 0:
        return None
    at = value if value > 1_000_000_000 else now + value
    return at if at > now else None


def parse_crime(oc: dict, my_id: int, now: float) -> Crime:
    open_roles, missing_tools = [], []
    if oc["status"] in ("Recruiting", "Planning"):
        for slot in oc["slots"]:
            user, item = slot["user"], slot["item_requirement"]
            role, tag = slot["position"], slot["position_info"]["label"]
            role = tag if role in tag else f"{role} {tag}".strip()
            if not user:
                open_roles.append(role)
            elif item and not item["is_available"]:
                who = "You" if user["id"] == my_id else user["name"]
                missing_tools.append((who, item["id"]))
    return Crime(
        name=oc["name"], difficulty=oc["difficulty"], status=oc["status"],
        ready_at=deadline(oc["ready_at"], now),
        filled=sum(1 for slot in oc["slots"] if slot["user"]), slots=len(oc["slots"]),
        open_roles=open_roles, missing_tools=missing_tools,
    )


def parse_status(data: dict, now: float) -> Status:
    profile, bars, travel = data["profile"], data["bars"], data["travel"]
    status = profile["status"]
    chain = bars.get("chain") or {}
    state = status["state"]
    bank = data["money"].get("city_bank") or {}
    virus = data.get("virus") or {}
    oc = data.get("organizedCrime") or {}

    where, until = status["description"], deadline(status.get("until"), now)
    if state == "Okay":
        where = "In Torn City"
    elif state in ("Hospital", "Jail") and where.lower().startswith("in "):
        # "In hospital for 12 mins" goes stale; the live countdown replaces the time.
        where = re.sub(r"\s+for\s+\d.*$", "", where)
    elif state == "Traveling":
        until = deadline(travel.get("arrival_at"), now) or deadline(travel["time_left"], now)

    return Status(
        name=profile["name"],
        level=profile["level"],
        state=state,
        where=where,
        detail=re.sub(r"<[^>]*>", "", status.get("details") or ""),
        until=until,
        wallet=data["money"]["wallet"],
        bars={
            k: Bar(bars[k]["current"], bars[k]["maximum"], deadline(bars[k]["full_time"], now))
            for k in ("energy", "nerve", "happy", "life")
        },
        chain_current=chain.get("current", 0),
        chain_max=chain.get("max", 0),
        chain_modifier=chain.get("modifier", 1),
        chain_breaks_at=deadline(chain.get("timeout"), now),
        chain_cooldown_until=deadline(chain.get("cooldown"), now),
        cooldowns={k: deadline(data["cooldowns"][k], now) for k in ("drug", "medical", "booster")},
        bank_amount=bank.get("amount"),
        bank_profit=bank.get("profit", 0),
        bank_until=deadline(bank.get("until"), now),
        has_extras="virus" in data and "organizedCrime" in data,
        virus_name=virus["item"]["name"] if virus else "",
        virus_until=deadline(virus.get("until"), now),
        # Factions still on the old crime system get an error object here instead.
        crime=parse_crime(oc, profile["id"], now) if "slots" in oc else None,
        crime_note="Faction isn't on OC 2.0" if oc.get("code") == 27 else "Not in a crime",
    )


def pick_race(races: list[dict], my_id: int, now: float, cleared: int) -> Race | None:
    """The race to show: running, else next to start, else the latest recent result."""
    def when(r: dict) -> int:
        return r["schedule"]["end"] or r["schedule"]["start"]

    running = [r for r in races if r["status"] == "in_progress"]
    waiting = sorted((r for r in races if r["status"] == "open"), key=lambda r: r["schedule"]["start"])
    done = sorted((r for r in races if r["status"] == "finished"), key=when, reverse=True)
    # Only the latest result counts, so clearing it doesn't bring back an older one.
    done = [r for r in done[:1] if r["id"] != cleared and now - when(r) < RACE_RESULT_SECONDS]
    for r in running + waiting + done:
        me = next((x for x in r["results"] if x["driver_id"] == my_id), {})
        return Race(
            id=r["id"], title=r["title"], track_id=r["track_id"], status=r["status"],
            laps=r["laps"], start=r["schedule"]["start"], drivers=r["participants"]["current"],
            max_drivers=r["participants"]["maximum"],
            pot=(r["requirements"]["join_fee"] or 0) * r["participants"]["current"],
            car=me.get("car_item_name", ""), car_item_id=me.get("car_item_id"),
            best_lap=me.get("best_lap_time"), place=me.get("position"),
            crashed=bool(me.get("has_crashed")),
            winner_id=next((x["driver_id"] for x in r["results"] if x["position"] == 1), None),
        )
    return None


def countdown(at: float | None, now: float) -> str:
    """'' once passed, else 4:05, 1:02:03 or 2d 3h."""
    left = int(at - now) if at else 0
    if left <= 0:
        return ""
    if left >= 86400:
        return f"{left // 86400}d {left % 86400 // 3600}h"
    h, m, s = left // 3600, left % 3600 // 60, left % 60
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


def chain_text(s: Status, now: float) -> tuple[str, str]:
    """(text, tone) where tone is one of idle, ok, warn."""
    if cd := countdown(s.chain_cooldown_until, now):
        return f"Cooldown {cd}", "idle"
    left = countdown(s.chain_breaks_at, now)
    if not s.chain_current or not left:
        return "No active chain", "idle"
    text = f"{s.chain_current:,}/{s.chain_max:,}  ×{s.chain_modifier:g}  {left}"
    return text, "warn" if s.chain_breaks_at - now < 60 else "ok"


def short_money(n: int) -> str:
    for size, unit in ((10**12, "t"), (10**9, "b"), (10**6, "m"), (10**3, "k")):
        if n >= size:
            return f"${int(n / size * 100) / 100:g}{unit}"
    return f"${n}"


def bank_text(s: Status, now: float) -> tuple[str, str]:
    if not s.bank_amount:
        return "No investment", "idle"
    left = countdown(s.bank_until, now)
    return f"{short_money(s.bank_amount)}  {left or 'Ready'}", "ok" if left else "ready"


def virus_text(s: Status, now: float) -> tuple[str, str]:
    if not s.has_extras:
        return "Needs a new key", "idle"
    left = countdown(s.virus_until, now)
    return left or "Ready", "ok" if left else "ready"


def crime_text(s: Status, now: float) -> tuple[str, str]:
    if not s.has_extras:
        return "Needs a new key", "idle"
    c = s.crime
    if not c:
        return s.crime_note, "idle"
    if c.status not in ("Recruiting", "Planning"):
        return c.status, "ready" if c.status == "Successful" else "warn"
    left = countdown(c.ready_at, now)
    if c.open_roles:
        return f"{c.filled}/{c.slots} joined" + (f"  {left}" if left else ""), "ok"
    if left:
        return left, "ok"
    return ("Waiting on tools", "warn") if c.missing_tools else ("Ready", "ready")


def ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def lap_time(seconds: float) -> str:
    hundredths = round(seconds * 100)
    return f"{hundredths // 6000}:{hundredths // 100 % 60:02}.{hundredths % 100:02}"


def race_text(r: Race, now: float, usual_lap: float | None) -> tuple[str, str]:
    if r.status == "open":
        left = countdown(r.start, now)
        return f"Starts in {left}" if left else "Waiting to start", "ok"
    if r.status == "in_progress":
        # Torn doesn't report the current lap, so estimate it from a known lap time.
        lap = r.best_lap or usual_lap
        if not lap:
            return f"Racing, {r.laps} laps", "ok"
        return f"Lap ~{min(r.laps, int(max(0, now - r.start) / lap) + 1)}/{r.laps}", "ok"
    if r.crashed:
        return "Crashed", "warn"
    if not r.place:
        return "Finished", "ok"
    return f"{ordinal(r.place)} of {r.drivers}", "ready" if r.place == 1 else "ok"


def race_lines(r: Race, my_id: int, tracks: dict[int, str], names: dict[int, str]) -> list[str]:
    about = [tracks.get(r.track_id, ""), f"{r.laps} laps" if r.laps != 1 else "1 lap", r.car]
    lines = [r.title, " · ".join(x for x in about if x)]
    if r.status == "open":
        lines.append(f"{r.drivers}/{r.max_drivers} joined")
    if r.status == "finished" and r.winner_id:
        winner = "You" if r.winner_id == my_id else names.get(r.winner_id, f"[{r.winner_id}]")
        lines.append(f"Winner: {winner}")
    if r.best_lap:
        lines.append(f"Your best lap: {lap_time(r.best_lap)}")
    if r.pot:
        lines.append(f"Pot: ${r.pot:,} in entry fees")
    return lines


def crime_missing(c: Crime | None, item_names: dict[int, str]) -> list[str]:
    if not c:
        return []
    lines = [f"Open: {', '.join(c.open_roles)}"] if c.open_roles else []
    return lines + [f"{who} {'need' if who == 'You' else 'needs'} "
                    f"{item_names.get(item) or f'item #{item}'}" for who, item in c.missing_tools]


# --------------------------------------------------------------- key storage

class KeyStore:
    """OS credential store, falling back to an owner-only file if there isn't one."""

    def __init__(self) -> None:
        base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericConfigLocation)
        self.file = Path(base) / APP / "api-key"

    def load(self) -> str | None:
        try:
            if key := keyring.get_password(APP, "api-key"):
                return key
        except Exception:  # backends raise their own unrelated exception types
            pass
        try:
            return self.file.read_text().strip() or None
        except OSError:
            return None

    def save(self, key: str) -> str:
        """Store the key and return a description of where it went."""
        try:
            keyring.set_password(APP, "api-key", key)
            self.file.unlink(missing_ok=True)
            return "your system's credential store"
        except Exception:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            self.file.unlink(missing_ok=True)
            fd = os.open(self.file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(key)
            return f"{self.file} (no credential store found)"

    def clear(self) -> None:
        try:
            keyring.delete_password(APP, "api-key")
        except Exception:
            pass
        self.file.unlink(missing_ok=True)


# ---------------------------------------------------------- start at sign-in

class Startup:
    """Per-user sign-in entry: a Run value on Windows, a LaunchAgent on macOS, XDG autostart on Linux."""

    RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

    def __init__(self, platform: str = sys.platform) -> None:
        self.platform = platform
        if platform == "darwin":
            self.file = Path.home() / "Library" / "LaunchAgents" / f"{APP}.plist"
        else:
            base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
            self.file = Path(base) / "autostart" / f"{APP}.desktop"

    def command(self) -> list[str]:
        # Not sys.executable: under uv that is a cached environment that can be cleaned up.
        # uvw is uv without a console window; only Windows has it.
        uv = (self.platform == "win32" and shutil.which("uvw")) or shutil.which("uv") or os.environ.get("UV")
        if not uv:
            raise FileNotFoundError("uv not found")
        return [os.path.abspath(uv), "run", "--gui-script", str(Path(__file__).resolve())]

    def enabled(self) -> bool:
        if self.platform != "win32":
            return self.file.exists()
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.RUN_KEY) as k:
                return bool(winreg.QueryValueEx(k, APP)[0])
        except OSError:
            return False

    def set(self, on: bool) -> None:
        """Raises OSError if uv is missing or the entry can't be changed."""
        if self.platform == "win32":
            self._set_run_value(subprocess.list2cmdline(self.command()) if on else None)
        elif on:
            data = self._plist() if self.platform == "darwin" else self._desktop_entry()
            self.file.parent.mkdir(parents=True, exist_ok=True)
            self.file.write_bytes(data)
        else:
            self.file.unlink(missing_ok=True)

    def _set_run_value(self, command: str | None) -> None:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, self.RUN_KEY) as k:
            if command:
                winreg.SetValueEx(k, APP, 0, winreg.REG_SZ, command)
            else:
                try:
                    winreg.DeleteValue(k, APP)
                except FileNotFoundError:
                    pass

    def _plist(self) -> bytes:
        return plistlib.dumps({"Label": APP, "ProgramArguments": self.command(), "RunAtLoad": True})

    def _desktop_entry(self) -> bytes:
        # The spec escapes twice: once inside the quotes, then every backslash in the value.
        args = (re.sub(r'(["`$\\])', r"\\\1", a).replace("\\", "\\\\").replace("%", "%%")
                for a in self.command())
        line = " ".join(f'"{a}"' for a in args)
        return f"[Desktop Entry]\nType=Application\nName=Torn status\nExec={line}\n".encode()


# ---------------------------------------------------------------- API client

class TornClient(QObject):
    ok = Signal(object)
    failed = Signal(int, str)  # Torn error code (0 for network trouble), message

    def __init__(self, url: str = API_URL, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.url = url
        self.net = QNetworkAccessManager(self)
        self.reply: QNetworkReply | None = None
        self.key = ""
        self.extras = True

    def fetch(self, key: str) -> None:
        self.cancel()
        if key != self.key:
            self.key, self.extras = key, True
        wanted = f"{SELECTIONS},{EXTRA_SELECTIONS}" if self.extras else SELECTIONS
        # A changing timestamp skips Torn's 29s response cache so countdowns are accurate.
        reply = self.reply = self._get(f"{self.url}?selections={wanted}&timestamp={int(time.time())}")
        reply.finished.connect(lambda: self._done(reply))

    def lookup(self, path: str, use, denied=lambda: None) -> None:
        """Fetch secondary data and pass it to use(). Failures are silent, because the
        widget works without it; denied() runs if the key lacks permission."""
        key, reply = self.key, self._get(f"{self.url.rsplit('/', 1)[0]}/{path}")

        def done() -> None:
            reply.deleteLater()
            if key != self.key:
                return  # the key was changed meanwhile
            try:
                data = json.loads(reply.readAll().data())
                if "error" not in data:
                    use(data)
                elif data["error"]["code"] == 16:
                    denied()
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
        reply.finished.connect(done)

    def _get(self, url: str) -> QNetworkReply:
        req = QNetworkRequest(QUrl(url))
        req.setRawHeader(b"Authorization", f"ApiKey {self.key}".encode())
        req.setHeader(QNetworkRequest.KnownHeaders.UserAgentHeader, f"{APP}/1.0")
        # Never forward the key to wherever a redirect points.
        req.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                         QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        req.setTransferTimeout(15000)
        return self.net.get(req)

    def cancel(self) -> None:
        if self.reply:
            reply, self.reply = self.reply, None
            reply.abort()

    def _done(self, reply: QNetworkReply) -> None:
        reply.deleteLater()
        if reply is not self.reply:
            return  # cancelled or superseded
        self.reply = None
        try:
            data = json.loads(reply.readAll().data())
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            err = data["error"]
            code = err.get("code", 0)
            if code == 16 and self.extras:
                self.extras = False  # one disallowed selection fails them all
                self.fetch(self.key)
                return
            self.failed.emit(code, KEY_ERRORS.get(code) or str(err.get("error", "Torn API error")))
        elif reply.error() != QNetworkReply.NetworkError.NoError:
            self.failed.emit(0, "Can't reach Torn")
        elif not isinstance(data, dict):
            self.failed.emit(0, "Unexpected reply from Torn")
        else:
            self.ok.emit(data)


# ------------------------------------------------------------------------ UI

COLORS = {"energy": "#7cc152", "nerve": "#e0704f", "happy": "#e3c04b", "life": "#5b9be0"}
STATE_COLORS = {"Okay": "#7cc152", "Hospital": "#ef6a5a", "Jail": "#e39a4b", "Federal": "#ef6a5a",
                "Traveling": "#5b9be0", "Abroad": "#5b9be0"}
TONES = {"idle": "#8b919c", "ok": "#e8eaed", "warn": "#ef6a5a", "ready": "#7cc152"}

STYLE = """
#card { background: #1b1d22; border: 1px solid #33363e; border-radius: 12px; }
QLabel { color: #e8eaed; font-size: 12px; }
QLabel#name { font-size: 15px; font-weight: 600; }
QLabel#cash { font-size: 20px; font-weight: 600; }
QLabel[dim="true"] { color: #8b919c; }
QFrame#line { background: #2b2e35; max-height: 1px; min-height: 1px; border: none; }
QToolButton { color: #8b919c; background: transparent; border: none; font-size: 15px;
              min-width: 22px; min-height: 22px; border-radius: 5px; }
QToolButton:hover, QToolButton:focus { color: #e8eaed; background: #2b2e35; }
QToolButton::menu-indicator { image: none; }
QLineEdit { color: #e8eaed; background: #121317; border: 1px solid #3b3f48; border-radius: 6px;
            padding: 7px; font-size: 13px; }
QLineEdit:focus { border-color: #7cc152; }
QPushButton { color: #e8eaed; background: #2b2e35; border: 1px solid #3b3f48; border-radius: 6px;
              padding: 7px 10px; font-size: 12px; }
QPushButton:hover, QPushButton:focus { border-color: #8b919c; }
QPushButton#primary { color: #10130d; background: #7cc152; border-color: #7cc152; font-weight: 600; }
QPushButton:disabled { color: #8b919c; background: #2b2e35; border-color: #3b3f48; }
QMenu { color: #e8eaed; background: #23262c; border: 1px solid #3b3f48; padding: 4px; }
QMenu::item { padding: 6px 18px; border-radius: 4px; }
QMenu::item:selected { background: #363a43; }
"""


def label(text: str = "", name: str = "", dim: bool = False) -> QLabel:
    w = QLabel(text)
    w.setTextFormat(Qt.TextFormat.PlainText)  # API text is never rendered as HTML
    w.setObjectName(name)
    w.setProperty("dim", dim)
    return w


def line() -> QFrame:
    w = QFrame()
    w.setObjectName("line")
    return w


def set_color(w: QLabel, color: str) -> None:
    css = f"color: {color};"
    if w.styleSheet() != css:
        w.setStyleSheet(css)


class SetupPage(QWidget):
    submitted = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 4, 0, 0)
        box.setSpacing(10)
        intro = label("Paste your Torn API key. It's stored on this computer and only sent to Torn.")
        intro.setWordWrap(True)
        self.input = QLineEdit(placeholderText="16-character API key")
        self.input.setAccessibleName("Torn API key")
        self.input.setEchoMode(QLineEdit.EchoMode.Password)
        self.message = label()
        self.message.setWordWrap(True)
        set_color(self.message, TONES["warn"])
        self.message.hide()
        create = QPushButton("Create a key")
        create.setToolTip("Opens Torn with only the permissions this widget needs")
        create.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(NEW_KEY_URL)))
        self.save = QPushButton("Connect")
        self.save.setObjectName("primary")
        self.save.clicked.connect(self._submit)
        self.input.returnPressed.connect(self._submit)
        row = QHBoxLayout()
        row.addWidget(create)
        row.addWidget(self.save)
        for w in (intro, self.input, self.message):
            box.addWidget(w)
        box.addLayout(row)

    def _submit(self) -> None:
        key = self.input.text().strip()
        if not self.save.isEnabled():
            return
        if not re.fullmatch(r"[A-Za-z0-9]{16}", key):
            self.show_error("A Torn key is 16 letters and numbers.")
            return
        self.message.hide()
        self.set_busy(True)
        self.submitted.emit(key)

    def set_busy(self, busy: bool) -> None:
        self.save.setEnabled(not busy)
        self.save.setText("Checking…" if busy else "Connect")

    def show_error(self, text: str) -> None:
        self.set_busy(False)
        self.message.setText(text)
        self.message.show()


class StatusPage(QWidget):
    race_cleared = Signal()

    def __init__(self) -> None:
        super().__init__()
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(9)

        self.where, self.until = label(), label()
        self.where.setWordWrap(True)
        top = QHBoxLayout()
        top.addWidget(self.where, 1)
        top.addWidget(self.until, 0, Qt.AlignmentFlag.AlignTop)
        self.detail = label(dim=True)
        self.detail.setWordWrap(True)
        self.cash = label(name="cash")
        self.cash.setToolTip("Cash on hand")
        box.addLayout(top)
        box.addWidget(self.detail)
        box.addWidget(self.cash)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(3)
        grid.setColumnStretch(1, 1)
        self.bars: dict[str, tuple[QLabel, QLabel, QProgressBar]] = {}
        for i, (key, color) in enumerate(COLORS.items()):
            value, full, bar = label(), label(dim=True), QProgressBar()
            bar.setTextVisible(False)
            bar.setFixedHeight(5)
            bar.setAccessibleName(key.title())
            bar.setStyleSheet(
                "QProgressBar { background: #2b2e35; border: none; border-radius: 2px; }"
                f"QProgressBar::chunk {{ background: {color}; border-radius: 2px; }}")
            grid.addWidget(label(key.title()), i * 2, 0)
            grid.addWidget(full, i * 2, 1, Qt.AlignmentFlag.AlignRight)
            grid.addWidget(value, i * 2, 2, Qt.AlignmentFlag.AlignRight)
            grid.addWidget(bar, i * 2 + 1, 0, 1, 3)
            self.bars[key] = (value, full, bar)
        box.addLayout(grid)
        box.addWidget(line())

        rows = QGridLayout()
        rows.setVerticalSpacing(5)
        rows.setColumnStretch(1, 1)
        self.rows: dict[str, QLabel] = {}
        self.row_titles: dict[str, QLabel] = {}
        for i, (key, title) in enumerate((("chain", "Chain"), ("drug", "Drug cooldown"),
                                          ("medical", "Medical cooldown"),
                                          ("booster", "Booster cooldown"),
                                          ("virus", "Virus"), ("bank", "City bank"),
                                          ("crime", "Organized crime"))):
            value = self.rows[key] = label()
            name = self.row_titles[key] = label(title, dim=True)
            rows.addWidget(name, i, 0)
            rows.addWidget(value, i, 1, Qt.AlignmentFlag.AlignRight)
        box.addLayout(rows)
        self.crime_name = label(dim=True)
        self.missing = label()
        set_color(self.missing, "#e39a4b")
        for w in (self.crime_name, self.missing):
            w.setWordWrap(True)
            box.addWidget(w)

        self.race_box = QWidget()
        race = QVBoxLayout(self.race_box)
        race.setContentsMargins(0, 0, 0, 0)
        race.setSpacing(5)
        self.race_state, self.race_info = label(), label(dim=True)
        self.race_info.setWordWrap(True)
        self.race_clear = QToolButton(text="×", toolTip="Clear this result")
        self.race_clear.setAccessibleName("Clear race result")
        self.race_clear.clicked.connect(self.race_cleared)
        head = QHBoxLayout()
        head.addWidget(label("Race"), 1)
        head.addWidget(self.race_state)
        head.addWidget(self.race_clear)
        race.addWidget(line())
        race.addLayout(head)
        race.addWidget(self.race_info)
        self.race_box.hide()
        box.addWidget(self.race_box)

    def render_race(self, state: tuple[str, str] | None, lines: list[str], clearable: bool) -> None:
        self.race_box.setVisible(state is not None)
        if state:
            self.race_state.setText(state[0])
            set_color(self.race_state, TONES[state[1]])
            self.race_info.setText("\n".join(lines))
            self.race_info.setVisible(bool(lines))
            self.race_clear.setVisible(clearable)

    def render(self, s: Status, now: float, item_names: dict[int, str]) -> None:
        self.where.setText(s.where)
        set_color(self.where, STATE_COLORS.get(s.state, TONES["ok"]))
        self.until.setText(countdown(s.until, now))
        self.detail.setText(s.detail)
        self.detail.setVisible(bool(s.detail))
        self.cash.setText(f"${s.wallet:,}")
        for key, (value, full, bar) in self.bars.items():
            b = s.bars[key]
            value.setText(f"{b.current:,}/{b.maximum:,}")
            left = "" if b.current >= b.maximum else countdown(b.full_at, now)
            full.setText(f"full in {left}" if left else "")
            bar.setRange(0, max(b.maximum, 1))
            bar.setValue(min(b.current, bar.maximum()))  # happy can go over its maximum
        for key, describe in (("chain", chain_text), ("virus", virus_text),
                              ("bank", bank_text), ("crime", crime_text)):
            text, tone = describe(s, now)
            self.rows[key].setText(text)
            set_color(self.rows[key], TONES[tone])
        for key, shown in (("virus", bool(s.virus_until) or not s.has_extras),
                           ("bank", bool(s.bank_amount))):
            self.rows[key].setVisible(shown)
            self.row_titles[key].setVisible(shown)
        hint = "" if s.has_extras else "Use ⋯ → Change API key, then Create a key"
        self.rows["virus"].setToolTip(hint or s.virus_name)
        self.rows["crime"].setToolTip(hint)
        self.rows["bank"].setToolTip(f"${s.bank_amount:,} + ${s.bank_profit:,} profit"
                                     if s.bank_amount else "")
        self.crime_name.setText(f"{s.crime.name} (level {s.crime.difficulty})" if s.crime else "")
        self.crime_name.setVisible(bool(s.crime))
        missing = crime_missing(s.crime, item_names)
        self.missing.setText("\n".join(missing))
        self.missing.setVisible(bool(missing))
        for key, at in s.cooldowns.items():
            left = countdown(at, now)
            self.rows[key].setText(left or "Ready")
            set_color(self.rows[key], TONES["ok" if left else "ready"])


class Widget(QWidget):
    def __init__(self, store: KeyStore, client: TornClient, settings: QSettings,
                 demo: bool = False, startup: Startup | None = None) -> None:
        super().__init__()
        self.store, self.client, self.settings, self.demo = store, client, settings, demo
        self.startup = startup  # None: not offered
        self.key: str | None = None
        self.pending_key: str | None = None
        self.status: Status | None = None
        self.updated_at = 0.0
        self.last_fetch = 0.0
        self.next_fetch: float | None = None  # None: polling is off
        self.item_names: dict[int, str] = {}
        self.track_names: dict[int, str] = {}
        self.player_names: dict[int, str] = {}
        self.usual_laps: dict[tuple[int, int], float] = {}  # (track, car) -> my record
        self.my_id = 0
        self.race: Race | None = None
        self.race_denied = False
        self.asked: set[str] = set()

        self.setWindowTitle("Torn status")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        on_top = settings.value("on_top", True, bool)
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, on_top)
        self.setStyleSheet(STYLE)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSizeConstraint(QVBoxLayout.SizeConstraint.SetFixedSize)
        card = QFrame()
        card.setObjectName("card")
        card.setFixedWidth(290)
        outer.addWidget(card)
        box = QVBoxLayout(card)
        box.setContentsMargins(14, 10, 14, 12)
        box.setSpacing(8)

        self.title = label("Torn status", "name")
        self.refresh_btn = QToolButton(text="↻", toolTip="Refresh now")
        self.refresh_btn.setAccessibleName("Refresh now")
        self.refresh_btn.clicked.connect(self.refresh_now)
        menu_btn = QToolButton(text="⋯", toolTip="Menu")
        menu_btn.setAccessibleName("Menu")
        menu_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.menu = self._build_menu(on_top)
        menu_btn.setMenu(self.menu)
        head = QHBoxLayout()
        head.setSpacing(2)
        head.addWidget(self.title, 1)
        head.addWidget(self.refresh_btn)
        head.addWidget(menu_btn)
        box.addLayout(head)

        self.setup, self.page = SetupPage(), StatusPage()
        self.page.race_cleared.connect(self._clear_race)
        self.setup.submitted.connect(self._try_key)
        self.footer = label(dim=True)
        self.footer.setWordWrap(True)
        for w in (self.setup, self.page, self.footer):
            box.addWidget(w)

        client.ok.connect(self._on_data)
        client.failed.connect(self._on_error)
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self._tick)

        if (pos := settings.value("pos")) and any(
                s.availableGeometry().contains(pos) for s in QApplication.screens()):
            self.move(pos)

    def start(self) -> None:
        if self.demo:
            self.item_names[1] = "Sample Tool"
            self.track_names[1], self.player_names[2] = "Sample Track", "Bo"
            self._on_data(demo_payload())
            self._on_races(demo_races())
        elif key := self.store.load():
            self.key = key
            self._show_setup(False)
            self.page.hide()
            self.footer.setText("Loading…")
            self._fetch()
        else:
            self._show_setup(True)
        self.timer.start()

    # -- actions

    def _build_menu(self, on_top: bool) -> QMenu:
        menu = QMenu(self)
        menu.addAction("Open Torn", lambda: QDesktopServices.openUrl(QUrl("https://www.torn.com/")))
        pin = QAction("Keep on top", menu, checkable=True, checked=on_top)
        pin.toggled.connect(self._set_on_top)
        menu.addAction(pin)
        if self.startup:
            self.at_sign_in = QAction("Start at sign-in", menu, checkable=True)
            self.at_sign_in.triggered.connect(self._set_startup)  # not toggled: setChecked would fire it
            menu.aboutToShow.connect(lambda: self.at_sign_in.setChecked(self.startup.enabled()))
            menu.addAction(self.at_sign_in)
        menu.addSeparator()
        menu.addAction("Change API key…", lambda: self._show_setup(True))
        menu.addAction("Forget API key", self._forget)
        menu.addSeparator()
        menu.addAction("Quit", self.close)
        return menu

    def _set_on_top(self, on: bool) -> None:
        self.settings.setValue("on_top", on)
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, on)
        self.show()  # changing flags hides the window

    def _set_startup(self, on: bool) -> None:
        try:
            self.startup.set(on)
        except OSError as e:
            message = f"Couldn't change start at sign-in: {e.strerror or e}"
            if self.setup.isVisible():
                self.setup.show_error(message)
            else:
                set_color(self.footer, TONES["warn"])  # stays until the next update
                self.footer.setText(message)
        self.at_sign_in.setChecked(self.startup.enabled())

    def _forget(self) -> None:
        self.client.cancel()
        self.store.clear()
        self.key = self.pending_key = self.status = self.next_fetch = None
        self.title.setText("Torn status")
        self._show_setup(True)

    def _show_setup(self, on: bool) -> None:
        self.setup.setVisible(on)
        self.page.setVisible(not on and self.status is not None)
        self.footer.setVisible(not on)
        self.refresh_btn.setVisible(not on)
        if on:
            self.client.cancel()
            self.pending_key = self.next_fetch = None
            self.setup.set_busy(False)
            self.setup.message.hide()
            self.setup.input.clear()
            self.setup.input.setFocus()
        else:
            self.setFocus()  # so no button starts out highlighted

    def _try_key(self, key: str) -> None:
        self.pending_key = key
        self.asked.clear()  # the new key may be allowed more
        self.race, self.race_denied = None, False
        self.client.fetch(key)

    def _fetch(self) -> None:
        self.last_fetch = time.time()
        self.next_fetch = self.last_fetch + POLL_SECONDS
        self.client.fetch(self.key)

    def refresh_now(self) -> None:
        # next_fetch further out than one poll means Torn asked us to back off.
        now = time.time()
        backing_off = self.next_fetch and self.next_fetch > now + POLL_SECONDS
        if self.key and not backing_off and now - self.last_fetch >= MIN_REFRESH_SECONDS:
            self._fetch()

    # -- results

    def _on_data(self, data: dict) -> None:
        now = time.time()
        try:
            status = parse_status(data, now)
        except (KeyError, TypeError, AttributeError):
            self._on_error(0, "Unexpected reply from Torn")
            return
        if self.pending_key:
            self.key, self.pending_key = self.pending_key, None
            self.footer.setToolTip(f"Key saved in {self.store.save(self.key)}")
            self.next_fetch = now + POLL_SECONDS
            self.setup.input.clear()
        self.status, self.updated_at = status, now
        self._show_setup(False)
        self.title.setText(f"{status.name} [{status.level}]")
        self.my_id = data["profile"]["id"]
        for item in {i for _, i in status.crime.missing_tools} if status.crime else ():
            if item not in self.item_names:
                self._ask_once(f"torn/{item}/items", lambda d: self.item_names.update(
                    {i["id"]: i["name"] for i in d["items"]}))
        if not self.demo and not self.race_denied:
            self.client.lookup(f"user/races?limit=5&sort=DESC&timestamp={int(now)}",
                               self._on_races, self._deny_races)
        set_color(self.footer, TONES["idle"])
        self._tick()

    def _ask_once(self, path: str, use) -> None:
        if not self.demo and path not in self.asked:
            self.asked.add(path)
            self.client.lookup(path, use)

    def _on_races(self, data: dict) -> None:
        cleared = self.settings.value("cleared_race", 0, int)
        self.race = r = pick_race(data["races"], self.my_id, time.time(), cleared)
        if r:
            self._ask_once("racing/tracks", lambda d: self.track_names.update(
                {t["id"]: t["title"] for t in d["tracks"]}))
            if r.status == "in_progress":
                self._ask_once(f"user/racingrecords?timestamp={r.id}", lambda d: self.usual_laps.update(
                    {(t["track"]["id"], c["car_id"]): c["lap_time"]
                     for t in d["racingrecords"] for c in t["records"]}))
            if r.status == "finished" and r.winner_id not in (None, self.my_id, *self.player_names):
                self._ask_once(f"user/{r.winner_id}/basic", lambda d: self.player_names.update(
                    {d["profile"]["id"]: d["profile"]["name"]}))
        self._tick()

    def _deny_races(self) -> None:
        self.race_denied = True
        self._tick()

    def _clear_race(self) -> None:
        if self.race:
            self.settings.setValue("cleared_race", self.race.id)
            self.race = None
            self._tick()

    def _render_race(self, now: float) -> None:
        if r := self.race:
            usual = self.usual_laps.get((r.track_id, r.car_item_id))
            self.page.render_race(race_text(r, now, usual),
                                  race_lines(r, self.my_id, self.track_names, self.player_names),
                                  r.status == "finished")
        else:
            self.page.render_race(("Needs a new key", "idle") if self.race_denied else None, [], False)

    def _on_error(self, code: int, message: str) -> None:
        if self.pending_key:
            self.pending_key = None
            self.setup.show_error(message)
        elif code in KEY_ERRORS:
            self._show_setup(True)  # also stops polling
            self.setup.show_error(message)
        else:
            wait = BACKOFF_SECONDS.get(code, POLL_SECONDS)
            self.next_fetch = time.time() + wait
            set_color(self.footer, TONES["warn"])
            old = f", showing data from {time.strftime('%H:%M:%S', time.localtime(self.updated_at))}"
            self.footer.setText(f"{message}{old if self.status else ''}. Will retry.")

    def _tick(self) -> None:
        now = time.time()
        if self.status and self.page.isVisibleTo(self):
            self.page.render(self.status, now, self.item_names)
            self._render_race(now)
            if self.footer.styleSheet() != f"color: {TONES['warn']};":
                self.footer.setText("Sample data" if self.demo else
                                    f"Updated {max(0, int(now - self.updated_at))}s ago")
        if self.next_fetch and now >= self.next_fetch and self.key:
            self._fetch()

    # -- window behaviour

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.windowHandle().startSystemMove()

    def contextMenuEvent(self, event) -> None:
        self.menu.popup(event.globalPos())

    def closeEvent(self, event) -> None:
        self.settings.setValue("pos", self.pos())
        super().closeEvent(event)


def demo_payload() -> dict:
    now = int(time.time())

    def bar(cur, top, full):
        return {"current": cur, "maximum": top, "increment": 5, "interval": 600,
                "tick_time": 120, "full_time": full}

    def slot(role, tag, user, has_tool=True):
        return {"position": role, "position_info": {"id": "P1", "label": tag},
                "item_requirement": {"id": 1, "is_reusable": True, "is_available": has_tool},
                "user": {"id": len(user), "name": user} if user else None,
                "checkpoint_pass_rate": 70}
    return {
        "profile": {"id": 1, "name": "Duke", "level": 42, "status": {
            "description": "Traveling to Japan", "details": None, "state": "Traveling",
            "color": "blue", "until": None}},
        "bars": {"energy": bar(85, 150, 7800), "nerve": bar(31, 60, 8700),
                 "happy": bar(4820, 4525, 0), "life": bar(1840, 2300, 5400),
                 "chain": {"id": 1, "current": 137, "max": 250, "timeout": 214, "modifier": 1.5,
                           "cooldown": 0, "start": now - 3000, "end": now + 214}},
        "cooldowns": {"drug": 15342, "medical": 0, "booster": 93000},
        "money": {"wallet": 1284650, "city_bank": {
            "amount": 2000000000, "profit": 254000000, "duration": 90, "interest_rate": 51.5,
            "until": now + 1050000, "invested_at": now - 6726000}},
        "virus": {"item": {"id": 2, "name": "Sample Virus"}, "until": now + 52000},
        "organizedCrime": {
            "id": 1, "name": "Sample Crime", "difficulty": 6, "status": "Recruiting",
            "ready_at": now + 130000, "expired_at": now + 300000,
            "slots": [slot("Muscle", "#1", "A", False), slot("Muscle", "#2", ""),
                      slot("Hacker", "", "Bo", False), slot("Lookout", "", "Cat")]},
        "travel": {"destination": "Japan", "method": "Airstrip", "departed_at": now - 3000,
                   "arrival_at": now + 6420, "time_left": 6420},
    }


def demo_races() -> dict:
    now = int(time.time())

    def result(driver, car, place, lap):
        return {"driver_id": driver, "position": place, "car_id": driver, "car_item_id": 10,
                "car_item_name": car, "car_class": "A", "has_crashed": False,
                "best_lap_time": lap, "race_time": lap * 5, "time_ended": now - 600}
    return {"races": [{
        "id": 77, "title": "Sample Race", "track_id": 1, "creator_id": 2, "status": "finished",
        "laps": 5, "participants": {"minimum": 2, "maximum": 6, "current": 3},
        "schedule": {"join_from": now - 3600, "join_until": now - 1200, "start": now - 1200,
                     "end": now - 600},
        "requirements": {"join_fee": 1000000}, "is_official": False, "skill_gain": 0.01,
        "results": [result(2, "Sample Car B", 1, 70.5), result(1, "Sample Car A", 2, 71.01),
                    result(3, "Sample Car C", 3, 75.0)]}]}


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName(APP)
    app.setDesktopFileName(APP)  # becomes the window class on Linux
    demo = "--demo" in sys.argv
    widget = Widget(KeyStore(), TornClient(), QSettings(APP, APP), demo, None if demo else Startup())
    # Qt's loop hides Ctrl+C; Python sees it when the one-second timer next fires.
    signal.signal(signal.SIGINT, lambda *_: widget.close())
    widget.start()
    widget.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
