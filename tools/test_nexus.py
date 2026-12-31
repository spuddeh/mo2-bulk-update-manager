"""Checks on the Nexus client and a whole scan, against a simulated Nexus.

    python tools/test_nexus.py "D:/path/to/an/MO2/instance"

Uses the PyQt6 that ships inside the instance, like test_window.py, and has the
same Python version requirement. Timers and signals are Qt's own. The network is
simulated, because the instance's Qt loses HTTP replies in a script outside MO2,
with or without the plugin's code. No credentials are read.

What the fake Nexus refuses, and when, is an assumption. Only a live scan shows
what the real one does.
"""

import json
import os
import re
import sys
import tempfile
import time
import types

if len(sys.argv) != 2:
    sys.exit(__doc__)

_INSTANCE = os.path.abspath(sys.argv[1])
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _folder in (_INSTANCE, os.path.join(_INSTANCE, "dlls")):
    os.add_dll_directory(_folder)
sys.path.append(os.path.join(_INSTANCE, "plugins", "plugin_python", "libs"))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qt_stub  # noqa: E402

mobase = types.ModuleType("mobase")
mobase.VersionInfo = qt_stub.VersionInfo
mobase.IOrganizer = object
mobase.IPluginTool = object
mobase.ModState = types.SimpleNamespace(active=1)
mobase.ReleaseType = types.SimpleNamespace(FINAL=3)
sys.modules["mobase"] = mobase

from PyQt6.QtCore import QCoreApplication, QObject, QTimer, pyqtSignal  # noqa: E402
from PyQt6.QtNetwork import QNetworkReply  # noqa: E402

from mo2_bulk_update_manager import nexus, updater  # noqa: E402
from mo2_bulk_update_manager.cache import ScanCache  # noqa: E402
from mo2_bulk_update_manager.credentials import Auth  # noqa: E402
from mo2_bulk_update_manager.scanner import ModEntry  # noqa: E402

app = QCoreApplication([])
FAILURES = []
GAME = 7


def check(name, condition, detail=""):
    if condition:
        print(f"  ok    {name}")
    else:
        print(f"  FAIL  {name}   {detail!r}")
        FAILURES.append(name)


class FakeNexus:
    """Answers like Nexus, refusing whatever `refuse` says to refuse."""

    def __init__(self):
        self.reset()

    def reset(self, refuse=None, hourly=2000, headers=None, retired=()):
        self.refuse = refuse or (lambda path, number: False)
        self.hourly = hourly
        self.headers = headers or {}
        self.retired = retired
        self.log = []  # (time, path, status)

    def answer(self, path, body):
        number = len(self.log) + 1
        status = 429 if self.refuse(path, number) else 200
        self.log.append((time.monotonic(), path, status))
        if status == 200 and "graphql" not in path:
            self.hourly -= 1
        headers = {
            "x-rl-hourly-remaining": self.hourly,
            "x-rl-hourly-limit": 2000,
            "x-rl-daily-remaining": 15000,
            "x-rl-daily-limit": 20000,
        }
        if status == 429:
            return status, {**headers, **self.headers}, {}
        return status, headers, self.data(path, body)

    def data(self, path, body):
        if "graphql" in path:
            rows = [
                {"modId": i["modId"], "updatedAt": "2020-01-01T00:00:00Z", "version": "1"}
                for i in body["variables"]["ids"]
            ]
            return {"data": {"legacyModsByDomain": {"nodes": rows}}}
        if path.endswith("/mods/batch"):
            rows = [{"id": i, "status": "published", "name": "m"} for i in body["mod_ids"]]
            return {"data": {"mods": rows}}
        if path.endswith("/mod-file-versions/batch"):
            rows = [
                {"id": i, "mod_file_id": str(int(i) - (GAME << 32)), "position": 1, "name": "f"}
                for i in body["version_ids"]
            ]
            return {"data": {"versions": rows}}
        chain = re.search(r"/mod-files/(\d+)/versions", path)
        if chain:
            number = int(chain.group(1))
            category = "old_version" if number in self.retired else "main"
            return {"data": {"versions": [
                {"id": str(number), "game_scoped_id": str(number), "name": "f",
                 "version": "1", "position": 1, "category": category}
            ]}}
        if path.endswith("/files.json"):
            return {"files": []}
        return {}

    def count(self, status=None):
        return sum(1 for row in self.log if status in (None, row[2]))


FAKE = FakeNexus()


class FakeReply(QObject):
    finished = pyqtSignal()

    def __init__(self, parent, status, headers, data):
        super().__init__(parent)
        self._status, self._headers = status, headers
        self._raw = json.dumps(data).encode()
        self._error = QNetworkReply.NetworkError.NoError
        self._done = False
        QTimer.singleShot(2, self._end)

    def _end(self):
        if not self._done:
            self._done = True
            self.finished.emit()

    def abort(self):
        self._error = QNetworkReply.NetworkError.OperationCanceledError
        self._end()

    def rawHeader(self, name):
        return str(self._headers.get(name.decode(), "")).encode()

    def attribute(self, _name):
        return self._status

    def readAll(self):
        return self._raw

    def error(self):
        return self._error

    def errorString(self):
        return ""


class FakeNetwork(QObject):
    def get(self, request):
        return self.post(request, b"null")

    def post(self, request, payload):
        return FakeReply(self, *FAKE.answer(request.url().path(), json.loads(payload)))


# Short waits, and no pacing except where pacing is what is being checked.
nexus.SLOW_DOWN_DELAYS = (0.3, 0.6)
nexus.GIVE_UP_SECONDS = 1.5
nexus.REQUESTS_PER_SECOND = 100000


def new_client():
    client = nexus.NexusClient(Auth("apikey", "test", "test"), "2.5")
    client._nam = FakeNetwork()
    return client


def ask(client, how_many):
    """Queue requests, returning the list their answers will be added to."""
    answers = []
    for number in range(how_many):
        client.chain_versions("game", number + 1, answers.append)
    return answers


def wait_for(condition, seconds=15):
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        app.processEvents()
        time.sleep(0.002)
    return condition()


print("a refusal while the hour has requests left")
resume = [0.0]


def busy_for_a_moment(_path, number):
    if number == 101:
        resume[0] = time.monotonic() + 0.5
    return number > 100 and time.monotonic() < resume[0]


FAKE.reset(busy_for_a_moment)
client = new_client()
waits = []
if hasattr(client, "slowedDown"):
    client.slowedDown.connect(waits.append)
got = ask(client, 400)
check("every request is answered", wait_for(lambda: len(got) == 400), len(got))
check("and every answer is the real one", all(r.ok for r in got),
      sum(not r.ok for r in got))
check("few requests are wasted on refusals", FAKE.count(429) <= 10, FAKE.count(429))
check("the window is told about the waits", len(waits) in (1, 2), waits)

print("Nexus keeps refusing")
FAKE.reset(lambda _path, number: number > 20)
client = new_client()
got = ask(client, 300)
check("every request is answered", wait_for(lambda: len(got) == 300), len(got))
check("what arrived first is kept", sum(r.ok for r in got) == 20, sum(r.ok for r in got))
check("it stops asking", FAKE.count() <= 40, FAKE.count())
check("the reason is not the hourly limit",
      all("slow down" in r.error for r in got if not r.ok), got[-1].error)
sent = FAKE.count()
late = ask(client, 3)
check("a later request fails at once", len(late) == 3 and FAKE.count() == sent, len(late))
FAKE.refuse = lambda _path, _number: False
wait_for(lambda: False, nexus.GIVE_UP_SECONDS)
late = ask(client, 3)
check("and works again after a while",
      wait_for(lambda: len(late) == 3, 3) and all(r.ok for r in late), late)

print("the hourly limit")
FAKE.reset(hourly=60)
client = new_client()
got = ask(client, 200)
check("every request is answered", wait_for(lambda: len(got) == 200), len(got))
check("some are left for MO2", FAKE.hourly >= 1, FAKE.hourly)
reasons = {r.error for r in got if not r.ok}
check("the reason is the hourly limit", all("hourly limit" in r for r in reasons), reasons)
late = ask(client, 2)
check("a later request is answered too", wait_for(lambda: len(late) == 2, 1), len(late))

print("Retry-After")
FAKE.reset(lambda _path, number: number == 1, headers={"Retry-After": "1"})
client = new_client()
got = ask(client, 1)
wait_for(lambda: len(got) == 1, 5)
gap = FAKE.log[-1][0] - FAKE.log[0][0]
check("the wait Nexus asks for is used", got and got[0].ok and gap >= 0.99, gap)
FAKE.reset(lambda _path, number: number == 1, headers={"Retry-After": "3600"})
client = new_client()
got = ask(client, 5)
check("an hour is not waited for", wait_for(lambda: len(got) == 5, 2), len(got))

print("pacing")
nexus.REQUESTS_PER_SECOND, nexus.REQUEST_BURST = 50, 10
FAKE.reset()
client = new_client()
got = ask(client, 60)
check("every request is answered", wait_for(lambda: len(got) == 60), len(got))
took = FAKE.log[-1][0] - FAKE.log[0][0]
check("requests after the burst keep to the rate", 0.9 <= took <= 2.5, took)
nexus.REQUESTS_PER_SECOND, nexus.REQUEST_BURST = 100000, 40

print("closing during a wait")
FAKE.reset(lambda _path, _number: True)
client = new_client()
got = ask(client, 50)
wait_for(lambda: FAKE.count() >= 1 and client._active == 0, 1)
client.cancel()
sent = FAKE.count()
wait_for(lambda: False, 1)
check("nothing more is sent", FAKE.count() == sent, FAKE.count() - sent)


class FakeMod:
    def __init__(self, number):
        self._number = number

    def name(self):
        return f"mod {self._number}"

    def nexusId(self):
        return self._number

    def version(self):
        return mobase.VersionInfo("1")

    def ignoredVersion(self):
        return mobase.VersionInfo("")

    def installationFile(self):
        return ""

    def absolutePath(self):
        return os.path.join(_ROOT, "no-such-folder")

    def comments(self):
        return ""

    notes = comments


def scan(folder, count):
    """Run a real scan. Returns (statuses by mod id, closing note, ended)."""
    cache = ScanCache(folder)
    cache.put_game_id("game", GAME)
    entries = []
    for number in range(1, count + 1):
        entry = ModEntry(FakeMod(number), "game")
        entry.installed_file_ids = [number]
        cache.put_installed("game", number, {
            "mod_file_id": str(number), "position": 1, "name": "f",
        })
        entries.append(entry)
    ended = []
    run = updater.UpdateScan(new_client(), cache)
    run.finished.connect(lambda _entries, note: ended.append(note))
    run.failed.connect(lambda error: ended.append("FAILED " + error))
    run.start(entries, deep=False)
    wait_for(lambda: ended, 10)
    scan.entries = entries
    return {e.mod_id: e.status for e in entries}, ended[0] if ended else "", bool(ended)


print("a first scan that Nexus slows down")
with tempfile.TemporaryDirectory() as folder:
    FAKE.reset(busy_for_a_moment)
    statuses, note, ended = scan(folder, 300)
    check("the scan ends", ended)
    check("every mod is checked",
          list(statuses.values()).count(ModEntry.CURRENT) == 300,
          {s: list(statuses.values()).count(s) for s in set(statuses.values())})

print("a first scan that Nexus stops")
with tempfile.TemporaryDirectory() as folder:
    FAKE.reset(lambda _path, number: number > 150)
    statuses, note, ended = scan(folder, 300)
    first = list(statuses.values()).count(ModEntry.CURRENT)
    check("the scan ends", ended)
    check("part of it is done", 100 <= first < 300, first)
    check("the summary says why", "slow down" in note, note)
    FAKE.reset()
    statuses, note, ended = scan(folder, 300)
    asked = sum("/versions" in row[1] and "batch" not in row[1] for row in FAKE.log)
    check("the next scan asks only for the rest", asked == 300 - first, asked)
    check("and completes the list",
          list(statuses.values()).count(ModEntry.CURRENT) == 300)

print("a scan of retired files that reaches the hourly limit")
with tempfile.TemporaryDirectory() as folder:
    FAKE.reset(hourly=100, retired=range(1, 301))
    _statuses, note, ended = scan(folder, 300)
    check("the scan ends", ended)
    empty = sum("nothing live" in e.message for e in scan.entries)
    unasked = sum("could not be asked" in e.message for e in scan.entries)
    answered = sum("/files.json" in row[1] for row in FAKE.log)
    check("only a page that answered is called empty",
          empty == answered and unasked > 0, (empty, answered, unasked))
    check("the summary says why", "hourly limit" in note, note)


print()
print("FAILED: " + ", ".join(FAILURES) if FAILURES else "all checks passed")
sys.exit(1 if FAILURES else 0)
