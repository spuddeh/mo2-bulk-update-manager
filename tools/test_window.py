"""Checks on the real window, using the PyQt6 that ships inside MO2.

    python tools/test_window.py "D:/path/to/an/MO2/instance"

Needs a Python of the same minor version as that instance's plugin_python
(3.13 for the 2.5.3 betas). Only Qt is borrowed from the instance: MO2 itself
is not started, `mobase` is a stand-in, and nothing in the instance is read or
written. No network.

Widgets, selection, clicks and nested event loops behave as they do in MO2.
What MO2 does in answer to a call is still imitated here, so an install or a
download needs checking in an instance.
"""

import ctypes
import os
import sys
import tempfile
import time
import types
from ctypes import wintypes

if len(sys.argv) != 2:
    sys.exit(__doc__)

_INSTANCE = os.path.abspath(sys.argv[1])
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _folder in (_INSTANCE, os.path.join(_INSTANCE, "dlls")):
    os.add_dll_directory(_folder)
os.environ["QT_QPA_PLATFORM_PLUGIN_PATH"] = os.path.join(_INSTANCE, "platforms")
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

from PyQt6.QtCore import QEvent, QObject, QPoint, Qt, QTimer  # noqa: E402
from PyQt6.QtGui import QKeyEvent, QPixmap  # noqa: E402
from PyQt6.QtWidgets import (  # noqa: E402
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QMainWindow,
    QPushButton,
    QVBoxLayout,
)

from mo2_bulk_update_manager import dialog, downloads, plugin  # noqa: E402
from mo2_bulk_update_manager.scanner import ModEntry  # noqa: E402

app = QApplication([])
user32 = ctypes.WinDLL("user32")
user32.SendMessageW.argtypes = (
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)
FAILURES = []


def check(name, condition, detail=""):
    if condition:
        print(f"  ok    {name}")
    else:
        print(f"  FAIL  {name}   {detail!r}")
        FAILURES.append(name)


class FakeMod:
    def __init__(self, name, mod_id, comments=""):
        self._name, self._id, self._comments = name, mod_id, comments

    def name(self):
        return self._name

    def nexusId(self):
        return self._id

    def version(self):
        return mobase.VersionInfo("1.0.0")

    ignoredVersion = version

    def installationFile(self):
        return ""

    def absolutePath(self):
        return os.path.join(_ROOT, "no-such-folder")

    def comments(self):
        return self._comments

    def notes(self):
        return "<html><body><p>long text</p></body></html>" if self._comments else ""


class FakeOrganizer:
    install = None

    def pluginDataPath(self):
        return os.path.join(_ROOT, "no-such-folder")

    def pluginSetting(self, _plugin, key):
        return False if key == "scan_on_open" else None

    def persistent(self, _plugin, _key, default=None):
        return default

    def basePath(self):
        return os.path.join(_ROOT, "no-such-folder")

    def installMod(self, path, name):
        return self.install(path, name)


def entry(name, status, comments="", mod_id=1):
    made = ModEntry(FakeMod(name, mod_id, comments), "newvegas")
    made.status = status
    made.latest_version = "2.0"
    made.changelog, made.files = {}, []
    if status == ModEntry.DOWNLOADED:
        made.download = downloads.DownloadInfo(
            mod_id, 5, f"{name}.7z", f"{name}.7z", "", "2.0", downloads.READY
        )
    return made


organizer = FakeOrganizer()


def open_window(entries):
    made = dialog.BulkUpdateManagerDialog(organizer, "test")
    made.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    made.show()
    made._entries = entries
    made._populate(entries)
    app.processEvents()
    return made


def row(window, name):
    tree = window._tree
    for i in range(tree.topLevelItemCount()):
        for j in range(tree.topLevelItem(i).childCount()):
            item = tree.topLevelItem(i).child(j)
            if item.text(0) == name:
                return item
    raise KeyError(name)


class Presses(QObject):
    """What Qt received for one click, to tell a lost key from a real failure.

    Windows can reset this thread's key state from the physical keyboard in
    the middle of a run. Every check after that would be about a different
    click from the one that was asked for, so the run stops instead.
    """

    def __init__(self, viewport):
        super().__init__(viewport)
        self._viewport, self._seen = viewport, []
        viewport.installEventFilter(self)

    def eventFilter(self, _watched, event):
        if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            self._seen.append(
                (event.type(), event.modifiers(), app.keyboardModifiers(),
                 event.position().toPoint())
            )
        return False

    def expect(self, key, spot):
        self._viewport.removeEventFilter(self)
        wanted = {
            0: Qt.KeyboardModifier.NoModifier,
            SHIFT: Qt.KeyboardModifier.ShiftModifier,
            CTRL: Qt.KeyboardModifier.ControlModifier,
        }[key]
        good = len(self._seen) == 1 and self._seen[0][:3] == (
            QEvent.Type.MouseButtonPress, wanted, wanted
        ) and (self._seen[0][3] - spot).manhattanLength() <= 2
        if not good:
            print(f"INTERRUPTED: wanted {wanted} at {spot}, Qt received {self._seen}")
            print("Real mouse or keyboard input got in. Run it again.")
            sys.stdout.flush()
            os._exit(2)


def click(window, name, modifiers=0, checkbox=False):
    """Click a row through Windows messages, as a real mouse would.

    Qt reads Ctrl and Shift from the keyboard state as well as from the event,
    so an event built by hand is not enough. SetKeyboardState changes that
    state for this thread only and presses nothing anywhere else.
    """
    tree = window._tree
    rect = tree.visualItemRect(row(window, name))
    local = QPoint(rect.left() + (8 if checkbox else 60), rect.center().y())
    ratio = window.devicePixelRatioF()
    spot = tree.viewport().mapTo(window, local)
    where = int(spot.y() * ratio) << 16 | int(spot.x() * ratio)

    keys = (ctypes.c_ubyte * 256)()
    if modifiers:
        keys[modifiers] = 0x80
    handle = wintypes.HWND(int(window.winId()))
    watcher = Presses(tree.viewport())
    for message, button in ((0x0201, 1), (0x0202, 0)):  # WM_LBUTTONDOWN, UP
        keys[0x01] = 0x80 if button else 0
        user32.SetKeyboardState(keys)
        user32.SendMessageW(handle, message, button, where)
        app.processEvents()
    user32.SetKeyboardState((ctypes.c_ubyte * 256)())
    watcher.expect(modifiers, local)
    # Apart by more than a double click.
    until = time.monotonic() + app.doubleClickInterval() / 1000 + 0.05
    while time.monotonic() < until:
        app.processEvents()


def selected(window):
    return [e.display_name for e in window._selected_entries()]


def ticked(window):
    return [e.display_name for e in window._checked_entries()]


SHIFT, CTRL = 0x10, 0x11  # VK_SHIFT, VK_CONTROL

print("selecting several rows")
names = ["Alpha", "Bravo", "Charlie", "Delta"]
entries = [entry(n, ModEntry.UPDATE, mod_id=i + 1) for i, n in enumerate(names)]
entries.append(entry("Echo", ModEntry.DELISTED, "match vr", mod_id=9))
window = open_window(entries)

click(window, "Alpha")
check("a plain click selects one row", selected(window) == ["Alpha"], selected(window))
click(window, "Charlie", SHIFT)
check("Shift selects the range", selected(window) == names[:3], selected(window))
check("the last row clicked drives the details pane",
      window._current_entry().display_name == "Charlie")
click(window, "Bravo", CTRL)
check("Ctrl removes one", selected(window) == ["Alpha", "Charlie"], selected(window))
check("selecting ticks nothing", ticked(window) == [], ticked(window))

click(window, "Alpha", checkbox=True)
check("one checkbox ticks the whole selection",
      ticked(window) == ["Alpha", "Charlie"], ticked(window))
check("and keeps it selected", selected(window) == ["Alpha", "Charlie"], selected(window))
check("the download button notices", window._download_btn.isEnabled())
click(window, "Charlie", checkbox=True)
check("the same click clears it again", ticked(window) == [], ticked(window))

click(window, "Delta", checkbox=True)
check("a checkbox outside the selection ticks only its own row",
      ticked(window) == ["Delta"], ticked(window))

click(window, "Alpha")
click(window, "Bravo", SHIFT)
for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
    app.sendEvent(window._tree, QKeyEvent(
        kind, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier, " "))
check("Space ticks the selection too",
      ticked(window) == ["Alpha", "Bravo", "Delta"], ticked(window))

click(window, "Echo", CTRL)
click(window, "Alpha", checkbox=True)
check("a row with no checkbox is left alone",
      row(window, "Echo").data(0, Qt.ItemDataRole.CheckStateRole) is None)

before = selected(window), ticked(window)
window._populate(window._entries)
check("selection and ticks survive a rebuild",
      (selected(window), ticked(window)) == before, (selected(window), ticked(window)))

window._filter_box.setText("alpha")
check("a filtered-out row is not acted on", selected(window) == ["Alpha"], selected(window))
window._filter_box.setText("")

print("right-click with several rows selected")


def right_click(window, name, choose=""):
    """Open the menu on a row. Returns its entries, after choosing one."""
    texts = []

    def pick():
        menu = app.activePopupWidget()
        texts.extend(a.text() for a in menu.actions() if a.text())
        for action in menu.actions():
            if choose and action.text().startswith(choose):
                menu.setActiveAction(action)
                app.sendEvent(menu, QKeyEvent(
                    QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier))
                return
        menu.close()

    QTimer.singleShot(100, pick)
    window._on_context_menu(window._tree.visualItemRect(row(window, name)).center())
    app.processEvents()
    return texts


window._select_all.click()
window._select_all.click()
click(window, "Alpha")
click(window, "Bravo", SHIFT)
click(window, "Echo", CTRL)
sent = []
window._download_entries = lambda rows: sent.extend(e.display_name for e in rows)
texts = right_click(window, "Alpha", choose="Download")
check("counts only the rows each action applies to",
      texts == ["Download 2 mod(s)", "Tick 2 mod(s)", "Untick 2 mod(s)",
                "Open 3 page(s) on Nexus"], texts)
check("download gets the selection", sent == ["Alpha", "Bravo"], sent)
ticks = set(ticked(window))
right_click(window, "Alpha", choose="Tick")
check("tick adds to what was ticked", set(ticked(window)) == ticks | {"Alpha", "Bravo"}, ticked(window))
right_click(window, "Alpha", choose="Untick")
check("untick clears them", not {"Alpha", "Bravo"} & set(ticked(window)), ticked(window))
texts = right_click(window, "Delta")
check("a row outside the selection gets its own menu", "Open on Nexus" in texts, texts)
check("and becomes the selection", selected(window) == ["Delta"], selected(window))

print("MO2 notes")
check("the note is in its own column", row(window, "Echo").text(dialog.COL_MO2_NOTES) == "match vr",
      row(window, "Echo").text(dialog.COL_MO2_NOTES))
tip = row(window, "Echo").toolTip(dialog.COL_MO2_NOTES)
check("hovering shows both, the long one formatted",
      tip == "<p><i>match vr</i></p><html><body><p>long text</p></body></html>", tip)
check("no icon outside MO2, where the resource is missing",
      row(window, "Echo").icon(dialog.COL_MO2_NOTES).isNull())
with tempfile.TemporaryDirectory() as folder:
    dialog._MO2_NOTE_ICON = os.path.join(folder, "note.png")
    picture = QPixmap(16, 16)
    picture.fill()
    picture.save(dialog._MO2_NOTE_ICON)
    window._populate(entries)
check("the icon marks a mod with a long note",
      not row(window, "Echo").icon(dialog.COL_MO2_NOTES).isNull())
check("and no other", row(window, "Alpha").icon(dialog.COL_MO2_NOTES).isNull())
window._filter_box.setText("match long")
check("the filter finds it", row(window, "Echo").parent().isHidden() is False
      and row(window, "Alpha").isHidden())
window._filter_box.setText("")
window._populate(entries[:4])
check("the column stays when no mod has one", not window._tree.isColumnHidden(dialog.COL_MO2_NOTES))

print("sorting")


def order(window, group=0):
    parent = window._tree.topLevelItem(group)
    return [parent.child(j).text(0) for j in range(parent.childCount())]


def groups(window):
    tree = window._tree
    return [tree.topLevelItem(i).data(0, dialog._GROUP_ROLE)[0]
            for i in range(tree.topLevelItemCount())]


for rank, made in enumerate(reversed(entries)):
    made.priority = rank
window._populate(entries)
before = groups(window)
check("opens sorted by name", order(window) == sorted(order(window), key=str.lower), order(window))
window._tree.sortByColumn(dialog.COL_PRIORITY, Qt.SortOrder.AscendingOrder)
by_priority = [e.display_name for e in sorted(entries, key=lambda e: e.priority)
               if e.status == ModEntry.UPDATE]
check("priority sorts inside the group", order(window) == by_priority, order(window))
check("the priority shows", row(window, by_priority[0]).text(dialog.COL_PRIORITY) == "1",
      row(window, by_priority[0]).text(dialog.COL_PRIORITY))
window._tree.sortByColumn(dialog.COL_PRIORITY, Qt.SortOrder.DescendingOrder)
check("descending reverses it", order(window) == by_priority[::-1], order(window))
check("groups keep their order either way", groups(window) == before, groups(window))
window._populate(entries)
check("a rebuild keeps the chosen sort", order(window) == by_priority[::-1], order(window))


class ModExists(QDialog):
    """MO2's queryoverwritedialog.ui, as far as object names go."""

    def __init__(self):
        super().__init__()
        self.setObjectName("QueryOverwriteDialog")
        self.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.pressed = ""
        layout = QVBoxLayout(self)
        self.backup = QCheckBox("Keep Backup")
        self.backup.setChecked(True)
        layout.addWidget(self.backup)
        for name in ("mergeBtn", "replaceBtn", "renameBtn", "cancelBtn"):
            button = QPushButton(name)
            button.setObjectName(name)
            button.clicked.connect(lambda _=False, n=name: self._press(n))
            layout.addWidget(button)

    def _press(self, name):
        self.pressed = name
        self.accept()


def ask_exists():
    """Show the window as MO2 does; whoever is not answered gives up after 1s."""
    box = ModExists()
    QTimer.singleShot(1000, box.reject)
    box.exec()
    return box


names_seen = []
saves = []


class Installed:
    """The mod `installMod` hands back. Bravo has a note of the user's."""

    def __init__(self, name):
        self._name = name

    def name(self):
        return self._name

    def pluginSettings(self, _plugin):
        return {"note": "keep me"} if self._name == "Bravo" else {}

    def setPluginSetting(self, _plugin, key, value):
        saves.append((self._name, key, value))


def run_installs(option, typed=None, name_choice="ask", window="SimpleInstallDialog"):
    """Install two archives. Returns the button pressed for each."""
    pressed = []
    names_seen.clear()
    saves.clear()

    def install(_path, name):
        installer = QDialog()
        installer.setObjectName(window)
        installer.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        field = QComboBox(installer)
        field.setObjectName("nameCombo")
        field.setEditable(True)
        field.setCurrentText(typed or name)
        button = QPushButton("OK", installer)
        button.setObjectName("okBtn")
        answered = []
        button.clicked.connect(lambda: (answered.append(True), installer.accept()))
        QTimer.singleShot(400, installer.accept)
        installer.exec()
        names_seen.append((bool(answered), field.currentText()))
        box = ask_exists()
        check("Keep Backup is left as it was", box.backup.isChecked())
        pressed.append(box.pressed)
        check("the install before this one is already saved",
              len(saves) == sum(map(bool, pressed[:-1])), saves)
        return Installed(name) if box.pressed else None

    organizer.install = install
    shown = []

    def confirm():
        box = app.activeModalWidget()
        shown.append((box.option("name"), box.option("overwrite")))
        for field, value in (("name", name_choice), ("overwrite", option)):
            combo = box._options[field]
            combo.setCurrentIndex(combo.findData(value))
        box._pick("install")

    made = open_window([
        entry("Alpha", ModEntry.DOWNLOADED, mod_id=1),
        entry("Bravo", ModEntry.DOWNLOADED, mod_id=2),
    ])
    made._start_scan = lambda deep: None
    made._confirm_list = lambda *args, **kwargs: "close"
    QTimer.singleShot(100, confirm)
    made._install_entries(made._entries)
    check("both choices start on Ask", shown == [("ask", "ask")], shown)
    return pressed


print("answering MO2's Mod Exists window")
got = run_installs("ask")
check("Ask leaves both to the user", got == ["", ""], got)
check("and the name window too", names_seen == [(False, "Alpha"), (False, "Bravo")], names_seen)
got = run_installs("merge")
check("Merge all", got == ["mergeBtn", "mergeBtn"], got)
check("each mod is saved, with its note as it was",
      saves == [("Alpha", "note", ""), ("Bravo", "note", "keep me")], saves)
got = run_installs("replace", name_choice="keep")
check("keeping names answers Quick Install",
      names_seen == [(True, "Alpha"), (True, "Bravo")], names_seen)
check("and Replace all still follows", got == ["replaceBtn", "replaceBtn"], got)
got = run_installs("merge", typed="Suggested From Archive", name_choice="keep")
check("a different suggested name is put back",
      names_seen == [(True, "Alpha"), (True, "Bravo")], names_seen)
got = run_installs("merge", name_choice="keep", window="FomodInstallerDialog")
check("a FOMOD is never answered", names_seen == [(False, "Alpha"), (False, "Bravo")], names_seen)
got = run_installs("replace", typed="Suggested From Archive", name_choice="keep",
                   window="FomodInstallerDialog")
check("but its name is filled with the mod's own",
      names_seen == [(False, "Alpha"), (False, "Bravo")], names_seen)
check("so Replace all answers Mod Exists after it", got == ["replaceBtn", "replaceBtn"], got)
got = run_installs("replace", typed="Suggested From Archive", window="FomodInstallerDialog")
check("without Keep name, a FOMOD's own suggestion is left alone",
      names_seen == [(False, "Suggested From Archive")] * 2 and got == ["", ""], (names_seen, got))
got = run_installs("replace")
check("Replace all", got == ["replaceBtn", "replaceBtn"], got)
got = run_installs("replace", typed="Some Other Mod")
check("a mod renamed in its installer is left to the user", got == ["", ""], got)

print("MO2 beside the window")


def off_screen(widget):
    """Really shown, so that Windows orders it, without taking the focus."""
    widget.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
    widget.move(-6000, -6000)
    widget.show()
    app.processEvents()
    return widget


def wait(ms):
    until = time.monotonic() + ms / 1000
    while time.monotonic() < until:
        app.processEvents()


def close_from_outside(widget):
    """What the X button sends."""
    user32.SendMessageW(wintypes.HWND(int(widget.winId())), 0x0010, 0, 0)
    app.processEvents()


class MO2Window(QMainWindow):
    closes = 0

    def closeEvent(self, event):
        self.closes += 1
        event.ignore()


class ListedMod(FakeMod):
    installed = "1.0.0"

    def version(self):
        return mobase.VersionInfo(self.installed)

    def isBackup(self):
        return False


class FakeModList:
    def __init__(self, names):
        self.mods = {n: ListedMod(n, i + 1) for i, n in enumerate(names)}

    def allMods(self):
        return list(self.mods)

    def getMod(self, name):
        return self.mods.get(name)

    def priority(self, name):
        return list(self.mods).index(name)

    def state(self, _name):
        return 1


mo2 = off_screen(MO2Window())
tool = plugin.BulkUpdateManagerPlugin()
tool.init(organizer)
tool.setParentWidget(mo2)
organizer.managedGame = lambda: None
organizer.appVersion = lambda: mobase.VersionInfo("2.5.3")
organizer.version = organizer.appVersion

tool.display()
beside = tool._dialog
beside.move(-6000, -6000)
app.processEvents()
check("opening it returns to MO2 at once", beside.isVisible())
check("and MO2 is not blocked", app.activeModalWidget() is None)
close_from_outside(mo2)
check("so MO2 takes input", mo2.closes == 1, mo2.closes)
user32.GetWindow.restype = ctypes.c_void_p
check("MO2 can be put in front of it",
      not user32.GetWindow(wintypes.HWND(int(beside.winId())), 4))  # GW_OWNER
tool.display()
check("opening it again reuses the window", tool._dialog is beside)

names = ["Alpha", "Bravo", "Charlie"]
mod_list = FakeModList(names)
organizer.modList = lambda: mod_list
organizer.profileName = lambda: "Default"
beside._entries = [entry(n, ModEntry.DOWNLOADED, mod_id=i + 1) for i, n in enumerate(names)]
for i, made in enumerate(beside._entries):
    made.priority = i
beside._known_mods, beside._scanned_profile = set(names), "Default"
beside._populate(beside._entries)
beside._status_label.setText("untouched")
beside._sync_with_mo2()
check("nothing changed, nothing said", beside._status_label.text() == "untouched",
      beside._status_label.text())
kept_mod = mod_list.mods.pop("Alpha")
mod_list.mods["Alpha renamed"] = ListedMod("Alpha renamed", 1)
mod_list.mods["Bravo"].installed = "2.0.0"
gone_row = beside._entries[0]
beside._sync_with_mo2()
check("a renamed mod's row goes", [e.display_name for e in beside._entries] == names[1:],
      [e.display_name for e in beside._entries])
check("the order is read again", [e.priority for e in beside._entries] == [0, 1],
      [e.priority for e in beside._entries])
said = beside._status_label.text()
check("and the window says what changed", "1 mod(s) removed" in said and "2 mod(s) were added" in said, said)
beside._status_label.setText("untouched")
beside._sync_with_mo2()
check("once", beside._status_label.text() == "untouched", beside._status_label.text())
calls = []
organizer.install = lambda path, name: calls.append(name)
beside._install_entries([gone_row])
check("a row that is gone cannot be installed", calls == [], calls)

print("MO2 during an install")
seen = {}


def covered(window):
    return dialog._is_below(int(window.winId()), {int(mo2.winId()), int(beside.winId())})


def install_fomod(_path, name):
    # Between MO2's own windows, with none of them open.
    before = mo2.closes
    close_from_outside(mo2)
    close_from_outside(beside)
    seen["blocked"] = mo2.closes == before and beside.isVisible()

    installer = QDialog()
    installer.setObjectName("FomodInstallerDialog")
    installer.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
    installer.move(-6000, -6000)

    def cover(by):
        user32.SetWindowPos(wintypes.HWND(int(by.winId())), None, 0, 0, 0, 0, 0x0013)
        dialog._foreground_window = lambda: int(by.winId())
        return covered(installer)

    def script():
        seen["took input"] = app.activeModalWidget() is installer
        for key, by in (("MO2", mo2), ("this window", beside)):
            was = cover(by)
            wait(400)
            seen[key] = was and not covered(installer)
        was = cover(mo2)
        dialog._foreground_window = lambda: int(installer.winId())
        wait(400)
        seen["focused"] = was and not covered(installer)
        cover(mo2)
        dialog._foreground_window = lambda: 0
        installer.raise_()
        cover_elsewhere = user32.SetWindowPos(
            wintypes.HWND(int(mo2.winId())), None, 0, 0, 0, 0, 0x0013)
        wait(400)
        seen["another program"] = bool(cover_elsewhere) and covered(installer)
        installer.accept()

    QTimer.singleShot(300, script)
    installer.exec()
    return Installed(name)


foreground = dialog._foreground_window
organizer.install = install_fomod
beside._start_scan = lambda deep: None
QTimer.singleShot(100, lambda: app.activeModalWidget()._pick("install"))
beside._install_entries(beside._entries[:1])
dialog._foreground_window = foreground
check("both windows are blocked between installers", seen["blocked"], seen)
check("MO2's installer still takes input", seen["took input"], seen)
check("MO2 cannot stay in front of an installer", seen["MO2"], seen)
check("nor can this window", seen["this window"], seen)
check("nor when the installer has the focus behind it", seen["focused"], seen)
check("while the user is in another program, nothing moves", seen["another program"], seen)
before = mo2.closes
close_from_outside(mo2)
check("MO2 is free again afterwards", mo2.closes == before + 1 and app.activeModalWidget() is None)


def explode(_path, _name):
    raise RuntimeError("no")


organizer.install = explode
beside._confirm_list = lambda *args, **kwargs: "close"
QTimer.singleShot(100, lambda: app.activeModalWidget()._pick("install"))
beside._install_entries(beside._entries[:1])
check("also when an install fails", app.activeModalWidget() is None)

print("Nexus asking for a pause")
window = open_window([entry("Slow", ModEntry.CURRENT)])
before = window._status_label.text()
window._on_slowed_down(5)
check("the summary stays outside a scan", window._status_label.text() == before)
window._busy = True
window._on_slowed_down(5)
check("a scan says it is waiting", "5 second" in window._status_label.text(),
      window._status_label.text())
window._busy = False
window.close()

print("closing")
deleted = []
beside.destroyed.connect(lambda: deleted.append("closed"))
close_from_outside(beside)
wait(50)
check("closing lets the next one open", tool._dialog is None and deleted == ["closed"], deleted)
tool.display()
again = tool._dialog
again.move(-6000, -6000)
check("and it is a new window", again is not beside and again.isVisible())
again.destroyed.connect(lambda: deleted.append("quit"))
# MO2 leaves with exit(), which unlike quit() asks no window to close first.
QTimer.singleShot(50, lambda: app.exit(0))
app.exec()
check("quitting MO2 closes the window with it",
      again._closed and deleted == ["closed", "quit"], deleted)
boxes = []
dialog.QMessageBox.warning = lambda *args: boxes.append(args)
again._on_scan_failed("Cancelled.")
again._on_scan_finished([], "")
check("a scan cut off by closing says nothing", boxes == [], boxes)

print()
print("FAILED: " + ", ".join(FAILURES) if FAILURES else "all checks passed")
sys.stdout.flush()
os._exit(1 if FAILURES else 0)
