# /// script
# requires-python = ">=3.10"
# dependencies = ["pyside6-essentials>=6.7", "keyring>=25", "pytest"]
# ///
"""Run with:  uv run test_torn_widget.py      (uses a local fake Torn server, never the real one)"""
import json
import os
import plistlib
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import keyring
import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

import torn_widget as tw

KEY = "abcdEFGH12345678"


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def server():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            srv.seen.append((self.path, self.headers.get("Authorization")))
            reply = srv.reply
            if "/torn/" in self.path:
                reply = {"items": [{"id": 1, "name": "Crowbar"}]}
            elif "/user/races" in self.path:
                reply = {"error": {"code": 16, "error": "Access"}} if srv.old_key else srv.races
            elif "/racing/tracks" in self.path:
                reply = {"tracks": [{"id": 1, "title": "Docks", "description": ""}]}
            elif "racingrecords" in self.path:
                reply = {"racingrecords": [{"track": {"id": 1, "name": "Docks"}, "records": [
                    {"car_id": 10, "car_name": "Sample Car A", "lap_time": 100}]}]}
            elif "/user/2/basic" in self.path:
                reply = {"profile": {"id": 2, "name": "Speedy"}}
            elif srv.old_key and "virus" in self.path:
                reply = {"error": {"code": 16, "error": "Access level"}}
            body = json.dumps(reply).encode() if reply is not None else b"<html>"
            self.send_response(srv.code)
            if srv.code == 302:
                self.send_header("Location", f"http://127.0.0.1:{srv.server_port}/elsewhere")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    srv.seen, srv.reply, srv.code, srv.old_key = [], tw.demo_payload(), 200, False
    srv.races = {"races": []}
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


class MemoryStore:
    def __init__(self, key=None):
        self.key = key

    def load(self):
        return self.key

    def save(self, key):
        self.key = key
        return "memory"

    def clear(self):
        self.key = None


@pytest.fixture
def make(app, server, tmp_path):
    made = []

    def build(key=None, startup=None):
        store = MemoryStore(key)
        w = tw.Widget(store, tw.TornClient(f"http://127.0.0.1:{server.server_port}/v2/user"),
                      QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat), startup=startup)
        w.start()
        w.show()
        made.append(w)
        return w, store
    yield build
    for w in made:
        w.timer.stop()
        w.close()


def wait(app, cond, timeout=5):
    end = time.time() + timeout
    while not cond():
        assert time.time() < end, "timed out"
        app.processEvents()
        time.sleep(0.005)


def enter_key(w, key=KEY):
    w.setup.input.setText(key)
    w.setup.save.click()


def test_countdown():
    assert [tw.countdown(100 + n, 100) for n in (0, 5, 245, 3723, 97200)] == \
        ["", "0:05", "4:05", "1:02:03", "1d 3h"]
    assert tw.countdown(None, 100) == tw.countdown(50, 100) == ""


def test_deadline_accepts_duration_or_timestamp():
    now = 1_800_000_000
    assert tw.deadline(60, now) == tw.deadline(now + 60, now) == now + 60
    assert tw.deadline(0, now) is tw.deadline(None, now) is tw.deadline(now - 1, now) is None


@pytest.mark.parametrize("state,desc,until,where", [
    ("Okay", "Okay", None, "In Torn City"),
    ("Hospital", "In hospital for 12 mins", 720, "In hospital"),
    ("Hospital", "In a Mexican hospital for 1 hrs 2 mins", 3720, "In a Mexican hospital"),
    ("Jail", "In jail for 5 mins", 300, "In jail"),
    ("Abroad", "In Mexico", None, "In Mexico"),
    ("SomethingNew", "Doing a new thing", None, "Doing a new thing"),
])
def test_where(state, desc, until, where):
    now, data = time.time(), tw.demo_payload()
    data["profile"]["status"].update(state=state, description=desc, details="By <a href='x'>Bob</a>",
                                     until=int(now) + until if until else None)
    s = tw.parse_status(data, now)
    assert (s.where, s.detail) == (where, "By Bob")
    assert (s.until is not None) == bool(until)


def test_chain_states():
    now, data = 1_800_000_000, tw.demo_payload()
    chain = data["bars"]["chain"]
    text = lambda: tw.chain_text(tw.parse_status(data, now), now)
    assert text() == ("137/250  ×1.5  3:34", "ok")
    chain["timeout"] = 30
    assert text()[1] == "warn"
    chain["cooldown"] = now + 600
    assert text() == ("Cooldown 10:00", "idle")
    data["bars"]["chain"] = None
    assert text() == ("No active chain", "idle")


def test_first_run_connects_and_saves(app, server, make):
    w, store = make()
    assert w.setup.isVisible() and not w.page.isVisible()
    enter_key(w)
    wait(app, lambda: w.page.isVisible())
    path, auth = server.seen[0]
    assert auth == f"ApiKey {KEY}" and KEY not in path
    assert store.key == KEY and not w.setup.isVisible() and not w.setup.input.text()
    assert w.title.text() == "Duke [42]" and w.page.cash.text() == "$1,284,650"
    assert w.page.rows["medical"].text() == "Ready"
    assert w.page.rows["drug"].text().startswith("4:15:")
    assert w.page.bars["happy"][0].text() == "4,820/4,525"


def test_bank_virus_and_crime_rows(app, server, make):
    w, _ = make(KEY)
    wait(app, lambda: w.item_names)
    w._tick()
    rows = {k: v.text() for k, v in w.page.rows.items()}
    assert rows["bank"].startswith("$2b  12d") and rows["virus"].startswith("14:26:")
    assert rows["crime"] == "3/4 joined  1d 12h"
    assert w.page.missing.text() == "Open: Muscle #2\nYou need Crowbar\nBo needs Crowbar"
    assert w.page.crime_name.text() == "Sample Crime (level 6)"


def test_item_names_are_asked_for_once(app, server, make):
    w, _ = make(KEY)
    wait(app, lambda: w.item_names)
    w.next_fetch = 1
    wait(app, lambda: sum("/user/races" in p for p, _ in server.seen) == 2)
    assert [p for p, _ in server.seen if "/torn/" in p] == ["/v2/torn/1/items"]


def test_older_key_still_works_without_extras(app, server, make):
    server.old_key = True
    for k in ("virus", "organizedCrime"):
        del server.reply[k]
    w, _ = make(KEY)
    wait(app, lambda: w.page.isVisible())
    assert w.page.rows["virus"].text() == w.page.rows["crime"].text() == "Needs a new key"
    assert w.page.rows["bank"].text().startswith("$2b")
    w.next_fetch = 1
    main = lambda: [p for p, _ in server.seen if "selections" in p]
    wait(app, lambda: len(main()) == 3 and not w.client.reply)
    assert "virus" not in main()[2]  # doesn't keep asking for what was refused
    assert sum("/user/races" in p for p, _ in server.seen) == 1
    assert w.page.race_state.text() == "Needs a new key"
    server.old_key, server.reply = False, tw.demo_payload()
    w._show_setup(True)
    enter_key(w, KEY[::-1])
    wait(app, lambda: w.page.rows["virus"].text() != "Needs a new key")


def test_crime_states():
    now, data = 1_800_000_000, tw.demo_payload()
    oc = data["organizedCrime"]
    parse = lambda: tw.parse_status(data, now)
    text = lambda: tw.crime_text(parse(), now)
    oc.update(status="Planning", ready_at=now + 3600)
    del oc["slots"][1]
    assert text() == ("1:00:00", "ok")
    oc["ready_at"] = now - 5
    assert text() == ("Waiting on tools", "warn")
    for s in oc["slots"]:
        s["item_requirement"] = None
    assert text() == ("Ready", "ready") and not tw.crime_missing(parse().crime, {})
    oc["status"] = "Failure"
    assert text() == ("Failure", "warn")
    data["organizedCrime"] = {"code": 27, "error": "Must be migrated"}
    assert text() == ("Faction isn't on OC 2.0", "idle")
    data["organizedCrime"] = None
    assert text() == ("Not in a crime", "idle")


def test_bank_and_virus_when_idle_or_done():
    now, data = 1_800_000_000, tw.demo_payload()
    data["virus"] = None
    data["money"]["city_bank"]["until"] = now - 5
    s = tw.parse_status(data, now)
    assert tw.virus_text(s, now) == ("Ready", "ready")
    assert tw.bank_text(s, now) == ("$2b  Ready", "ready")
    data["money"]["city_bank"] = None
    assert tw.bank_text(tw.parse_status(data, now), now) == ("No investment", "idle")
    assert [tw.short_money(n) for n in (950, 1500, 1_999_999_999)] == ["$950", "$1.5k", "$1.99b"]


def test_unset_rows_are_hidden(app, server, make):
    server.reply["virus"] = server.reply["money"]["city_bank"] = None
    w, _ = make(KEY)
    wait(app, lambda: w.page.isVisible() and any("/user/races" in p for p, _ in server.seen))
    for key in ("virus", "bank"):
        assert not w.page.rows[key].isVisible() and not w.page.row_titles[key].isVisible()
    assert w.page.rows["drug"].isVisible() and not w.page.race_box.isVisible()


def test_finished_race_until_cleared(app, server, make):
    server.races = tw.demo_races()
    w, _ = make(KEY)
    wait(app, lambda: w.player_names and w.track_names)
    w._tick()
    assert w.page.race_state.text() == "2nd of 3" and w.page.race_clear.isVisible()
    assert w.page.race_info.text().splitlines() == [
        "Sample Race", "Docks · 5 laps · Sample Car A", "Winner: Speedy",
        "Your best lap: 1:11.01", "Pot: $3,000,000 in entry fees"]
    w.page.race_clear.click()
    assert not w.page.race_box.isVisible()
    w._on_races(server.races)  # stays cleared on the next update
    assert not w.page.race_box.isVisible()
    server.races["races"][0]["id"] += 1
    w._on_races(server.races)
    assert w.page.race_box.isVisible()


def test_running_race_estimates_lap(app, server, make):
    server.races = tw.demo_races()
    race = server.races["races"][0]
    race.update(status="in_progress")
    race["schedule"].update(start=int(time.time()) - 250, end=None)
    for r in race["results"]:
        r.update(position=None, best_lap_time=None, has_crashed=None)
    w, _ = make(KEY)
    wait(app, lambda: w.usual_laps)
    w._tick()
    assert w.page.race_state.text() == "Lap ~3/5" and not w.page.race_clear.isVisible()
    assert "Winner" not in w.page.race_info.text()


def test_race_choice_and_wording():
    now, base = time.time(), tw.demo_races()["races"][0]
    make_race = lambda id, status, start, end=None: {
        **base, "id": id, "status": status, "schedule": {"start": int(now + start), "end": end}}
    pick = lambda *r, cleared=0: getattr(tw.pick_race(list(r), 1, now, cleared), "id", None)
    old, new = (make_race(i, "finished", -9000, int(now - ago)) for i, ago in ((1, 5000), (2, 60)))
    soon, later = make_race(3, "open", 60), make_race(4, "open", 600)
    assert pick(later, soon, old, new) == 3 and pick(soon, make_race(5, "in_progress", -5)) == 5
    assert pick(old, new) == 2 and pick(old, new, cleared=2) is None and pick() is None
    assert pick(make_race(6, "finished", -200000, int(now - 100000))) is None
    race = tw.pick_race([soon], 1, now, 0)
    assert tw.race_text(race, now, None)[0].startswith("Starts in ")
    race.status = "in_progress"
    assert tw.race_text(replace(race, best_lap=None), now, None)[0] == "Racing, 5 laps"
    race.status, race.place = "finished", 1
    assert tw.race_text(race, now, None) == ("1st of 3", "ready")
    race.crashed = True
    assert tw.race_text(race, now, None) == ("Crashed", "warn")
    assert [tw.ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 112)] == \
        ["1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "112th"]


def test_malformed_key_never_sent(server, make):
    w, store = make()
    enter_key(w, "nope")
    assert w.setup.message.isVisible() and not server.seen and store.key is None


def test_rejected_key_not_saved(app, server, make):
    server.reply = {"error": {"code": 2, "error": "Incorrect key"}}
    w, store = make()
    enter_key(w)
    wait(app, lambda: w.setup.message.isVisible())
    assert store.key is None and w.setup.save.isEnabled()


def test_saved_key_that_stops_working_stops_polling(app, server, make):
    server.reply = {"error": {"code": 16, "error": "Access level"}}
    w, _ = make(KEY)
    wait(app, lambda: w.setup.isVisible())
    assert w.next_fetch is None and "Limited" in w.setup.message.text()


def test_rate_limit_backs_off_and_blocks_manual_refresh(app, server, make):
    server.reply = {"error": {"code": 5, "error": "Too many requests"}}
    w, _ = make(KEY)
    wait(app, lambda: "Too many" in w.footer.text())
    assert w.next_fetch - time.time() > 50
    w.last_fetch = 0
    w.refresh_now()
    app.processEvents()
    assert len(server.seen) == 1


def test_outage_keeps_old_data_then_recovers(app, server, make):
    w, _ = make(KEY)
    wait(app, lambda: w.page.isVisible())
    server.reply, server.code = None, 502
    w.next_fetch = 1
    wait(app, lambda: "Can't reach" in w.footer.text())
    assert w.page.isVisible()
    w._tick()
    assert "Can't reach" in w.footer.text()
    server.reply, server.code = tw.demo_payload(), 200
    w.next_fetch = 1
    wait(app, lambda: "Updated" in w.footer.text())


def test_redirect_does_not_forward_key(app, server, make):
    server.code, server.reply = 302, None
    w, _ = make(KEY)
    wait(app, lambda: "Will retry" in w.footer.text())
    assert len(server.seen) == 1


def test_forget(app, server, make):
    w, store = make(KEY)
    wait(app, lambda: w.page.isVisible())
    w._forget()
    assert store.key is None and w.setup.isVisible() and w.next_fetch is None


def test_file_fallback_is_private(monkeypatch, tmp_path):
    def broken(*a):
        raise keyring.errors.NoKeyringError()
    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(keyring, name, broken)
    store = tw.KeyStore()
    store.file = tmp_path / "cfg" / "api-key"
    assert store.load() is None
    assert "no credential store" in store.save(KEY) and store.load() == KEY
    if os.name == "posix":
        assert stat.S_IMODE(store.file.stat().st_mode) == 0o600
    store.clear()
    assert store.load() is None


UV = os.path.abspath("/some dir/uv")
SCRIPT = str(tw.Path(tw.__file__).resolve())


@pytest.fixture(params=["win32", "darwin", "linux"])
def startup(request, monkeypatch, tmp_path):
    """Writes to a scratch registry key or folder, never the real sign-in entries."""
    monkeypatch.setattr(tw.shutil, "which", lambda name: UV)
    s = tw.Startup(request.param)
    s.file = tmp_path / "new folder" / s.file.name
    if request.param != "win32":
        yield s
        return
    winreg = pytest.importorskip("winreg")
    s.RUN_KEY = rf"Software\torn-widget-test-{uuid.uuid4()}"
    yield s
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, s.RUN_KEY)
    except FileNotFoundError:
        pass


def test_startup_on_and_off(startup):
    assert not startup.enabled()
    startup.set(False)  # already off is fine
    startup.set(True)
    startup.set(True)
    assert startup.enabled()
    startup.set(False)
    assert not startup.enabled()


def test_startup_quoting(startup, monkeypatch):
    args = [UV, "run", "--gui-script", SCRIPT]
    assert startup.command() == args
    if startup.platform == "win32":
        import winreg
        startup.set(True)
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, startup.RUN_KEY) as k:
            value = winreg.QueryValueEx(k, tw.APP)[0]
        assert value == subprocess.list2cmdline(args) and value.startswith(f'"{UV}" run')
    elif startup.platform == "darwin":
        startup.set(True)
        entry = plistlib.loads(startup.file.read_bytes())
        assert entry["ProgramArguments"] == args and entry["RunAtLoad"] is True
    else:
        monkeypatch.setattr(startup, "command", lambda: ["/a b/uv", r'/50%/$x`"\y'])
        startup.set(True)
        exec_line = startup.file.read_text().splitlines()[-1]
        assert exec_line == r'Exec="/a b/uv" "/50%%/\\$x\\`\\"\\\\y"'


def test_startup_without_uv(startup, monkeypatch):
    monkeypatch.setattr(tw.shutil, "which", lambda name: None)
    monkeypatch.delenv("UV", raising=False)
    with pytest.raises(OSError, match="uv not found"):
        startup.set(True)
    assert not startup.enabled()


def test_startup_menu(app, server, make, startup, monkeypatch):
    w, _ = make(KEY, startup)
    wait(app, lambda: w.page.isVisible())
    item = w.at_sign_in
    assert not item.isChecked()
    item.trigger()
    assert item.isChecked() and startup.enabled()

    startup.set(False)  # changed outside the widget
    calls = []
    monkeypatch.setattr(startup, "set", calls.append)
    w.menu.aboutToShow.emit()
    assert not item.isChecked() and not calls

    def fail(on):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(startup, "set", fail)
    item.trigger()
    w._tick()
    assert not item.isChecked() and "Permission denied" in w.footer.text()

    w._show_setup(True)
    item.trigger()
    assert not item.isChecked() and "Permission denied" in w.setup.message.text()


def test_startup_not_offered_by_default(app, server, make):
    w, _ = make()
    assert "Start at sign-in" not in [a.text() for a in w.menu.actions()]


@pytest.mark.skipif(os.name != "posix", reason="needs POSIX signals")
def test_ctrl_c_quits(tmp_path):
    p = subprocess.Popen([sys.executable, tw.__file__, "--demo"], stderr=subprocess.PIPE, text=True,
                         env={**os.environ, "XDG_CONFIG_HOME": str(tmp_path)})
    try:
        time.sleep(2)
        assert p.poll() is None
        p.send_signal(signal.SIGINT)
        _, err = p.communicate(timeout=5)
    finally:
        p.kill()
    assert p.returncode == 0 and "Traceback" not in err


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q", "-p", "no:cacheprovider", *sys.argv[1:]]))
