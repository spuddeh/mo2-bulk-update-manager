"""The Bulk Update Manager window."""

from __future__ import annotations

import ctypes
import html
import os
import re
import time
from typing import Optional

try:
    from PyQt5.QtCore import QEvent, QItemSelectionModel, QRect, Qt, QTimer, QUrl
    from PyQt5.QtGui import (
        QBrush,
        QDesktopServices,
        QFont,
        QGuiApplication,
        QIcon,
    )
    from PyQt5.QtWidgets import (
        QAbstractItemView,
        QApplication,
        QCheckBox,
        QComboBox,
        QDialog,
        QGridLayout,
        QHBoxLayout,
        QHeaderView,
        QInputDialog,
        QLabel,
        QLineEdit,
        QMenu,
        QMessageBox,
        QProgressBar,
        QPushButton,
        QSplitter,
        QStyle,
        QTabWidget,
        QTextBrowser,
        QTreeWidget,
        QTreeWidgetItem,
        QVBoxLayout,
        QWidget,
    )
except ImportError:
    from PyQt6.QtCore import QEvent, QItemSelectionModel, QRect, Qt, QTimer, QUrl
    from PyQt6.QtGui import (
        QBrush,
        QDesktopServices,
        QFont,
        QGuiApplication,
        QIcon,
    )
    from PyQt6.QtWidgets import (
        QAbstractItemView,
        QApplication,
        QCheckBox,
        QComboBox,
        QDialog,
        QGridLayout,
        QHBoxLayout,
        QHeaderView,
        QInputDialog,
        QLabel,
        QLineEdit,
        QMenu,
        QMessageBox,
        QProgressBar,
        QPushButton,
        QSplitter,
        QStyle,
        QTabWidget,
        QTextBrowser,
        QTreeWidget,
        QTreeWidgetItem,
        QVBoxLayout,
        QWidget,
    )

import mobase

from . import downloads as downloads_index
from ._version import VERSION
from .cache import ScanCache
from .credentials import resolve_auth
from .log import get_logger, log_exception, tag
from .nexus import NexusClient
from .scanner import (
    FORCE_SETTING,
    NOTE_SETTING,
    NOTE_VERSION_SETTING,
    ModEntry,
    clear_ignored_version,
    collect_mods,
    is_ignored,
    versions_match,
)
from .theme import Theme
from .updater import UpdateScan, note_download

_ICON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.svg")


def mo2_version(organizer: mobase.IOrganizer) -> str:
    """MO2's own version as text, on 2.5.2 and on the 2.5.3 betas.

    2.5.2 only has `appVersion()`. 2.5.3 adds `version()` and logs a
    deprecation warning on every `appVersion()` call, so `version()` is
    preferred where it exists.
    """
    if hasattr(organizer, "version"):
        return str(organizer.version())
    return str(organizer.appVersion())


class _OtherGameDownload(Exception):
    """MO2 2.5.2 would ask the wrong Nexus page for this file."""


def _start_nexus_download(
    organizer, manager, domain: str, mod_id: int, file_id: int
) -> Optional[int]:
    """Queue a Nexus file in MO2's downloads.

    Returns MO2's download id on 2.5.3, where 0 means MO2 declined it. Returns
    None on 2.5.2: its `startDownloadNexusFile` always queues, and returns the
    Downloads tab's row count at the time of the call, which every download in
    one batch shares and which is not the row the download ends up on
    (downloadmanager.cpp:1910 in 2.5.2). It also always uses the managed
    game's `gameNexusName()`, so a file from any other page raises
    `_OtherGameDownload` there instead of fetching the wrong mod.

    The comparison is with that raw name, not with `nexus_domain`, which fills
    in a domain where the game plugin has none. Tale of Two Wastelands, Skyrim
    VR and Fallout 4 VR all report an empty name, and 2.5.2 then requests
    `/games//mods/...`, gets a 404 and drops the download.
    """
    if hasattr(manager, "startDownloadNexusFileForGame"):
        return manager.startDownloadNexusFileForGame(domain, mod_id, file_id)
    game = organizer.managedGame()
    managed = (game.gameNexusName() or "") if game is not None else ""
    if domain.lower() != managed.lower():
        raise _OtherGameDownload(domain)
    manager.startDownloadNexusFile(mod_id, file_id)
    return None

# The window is a five-column list beside a detail pane, so it needs width more
# than height and it needs to stay usable on a laptop. Below this it starts
# eliding mod names, so it is the floor rather than a preference.
_MIN_SIZE = (1040, 640)
# Default size as a share of the screen's *available* area -- what is left once
# the taskbar is taken out. A share rather than a pixel size because the same
# 1600x1000 that is comfortable on 1440p is off-screen on a 1366x768 laptop and
# postage-stamp sized on 4K. Deliberately short of full screen: this is a tool
# window opened over MO2, and it should still read as sitting on top of it.
_DEFAULT_SCREEN_SHARE = (0.72, 0.78)
# Where the user's own size and position are kept. `setPersistent` rather than
# `setPluginSetting`: MO2 only reloads plugin settings it finds in `settings()`
# (`settings.cpp:registerPlugin`), so an undeclared key would be written to
# ModOrganizer.ini and then never read back. `[PluginPersistance]` has no such
# rule, and this does not belong in the settings dialog anyway.
_GEOMETRY_KEY = "window_geometry"

# How long the selection has to sit still before its changelog and file list
# are fetched. Long enough that arrowing through the list costs nothing, short
# enough that clicking a row still feels immediate.
_DETAILS_DELAY_MS = 300
_log = get_logger("ui")

_ENTRY_ROLE = Qt.ItemDataRole.UserRole
# On a group row: (status, title, member count), so the filter can rewrite the
# heading without re-deriving what the group is.
_GROUP_ROLE = Qt.ItemDataRole.UserRole + 1

# The mod list's columns, left to right.
COL_NAME = 0
COL_PRIORITY = 1
COL_FILE = 2
COL_INSTALLED = 3
COL_LATEST = 4
COL_NOTES = 5
COL_MO2_NOTES = 6
_COLUMN_TITLES = ("Mod", "Priority", "File", "Installed", "Latest", "Notes", "MO2 notes")

# What the `default_sort` setting accepts, and the column each word sorts by.
SORT_COLUMNS = {
    "name": COL_NAME,
    "priority": COL_PRIORITY,
    "file": COL_FILE,
    "installed": COL_INSTALLED,
    "latest": COL_LATEST,
}


def parse_sort(text) -> tuple:
    """Read the `default_sort` setting as `(column, descending)`.

    One of the words in SORT_COLUMNS, optionally followed by "descending" (or
    "desc"), as in "priority descending". Anything else sorts by name, A to Z.
    """
    words = str(text or "").lower().replace(",", " ").split()
    if not words or words[0] not in SORT_COLUMNS:
        return COL_NAME, False
    return SORT_COLUMNS[words[0]], any(w in ("descending", "desc") for w in words[1:])


def sort_key(entry, column: int) -> tuple:
    """What a row sorts on in one column. Ties fall back to the mod name."""
    name = (entry.display_name or "").lower()
    if column == COL_PRIORITY:
        primary = (int(entry.priority),)
    elif column == COL_FILE:
        primary = (entry.row_label.lower(),)
    elif column == COL_INSTALLED:
        primary = _version_key((entry.installed_version or "").lstrip("vV"))
    elif column == COL_LATEST:
        primary = _version_key((entry.latest_version or "").lstrip("vV"))
    elif column == COL_NOTES:
        primary = (_notes_cell(entry).lower(),)
    elif column == COL_MO2_NOTES:
        primary = ((entry.mo2_comment or "").lower(),)
    else:
        primary = ()
    return (primary, name)


_GROUPS = (
    (ModEntry.DOWNLOADING, "Downloading"),
    (ModEntry.DOWNLOADED, "Downloaded, waiting to be installed"),
    (ModEntry.UPDATE, "Updates available"),
    (ModEntry.SUPERSEDED, "Superseded on Nexus -- your call"),
    (ModEntry.DELISTED, "No longer on Nexus"),
    (ModEntry.HIDDEN, "Hidden or unavailable"),
    (ModEntry.IGNORED, "Ignored in MO2"),
    (ModEntry.ERROR, "Could not be checked"),
    (ModEntry.UNCHECKED, "Not checked"),
    (ModEntry.CURRENT, "Up to date"),
)

_GROUP_TITLES = dict(_GROUPS)
_GROUP_RANK = {status: rank for rank, (status, _) in enumerate(_GROUPS)}

# Groups whose rows get a checkbox, and what the checked rows are for.
_DOWNLOADABLE = (ModEntry.UPDATE, ModEntry.SUPERSEDED)
_INSTALLABLE = (ModEntry.DOWNLOADED,)
_CHECKABLE = _DOWNLOADABLE + _INSTALLABLE

# What "Select all" reaches. Superseded rows are deliberately left out: the
# whole point of that group is that nobody knows whether the file named on it
# is a successor, so it is a row-by-row decision and never a sweep.
_SWEEPABLE = (ModEntry.UPDATE, ModEntry.DOWNLOADED)

# Groups that start collapsed: nothing here needs the user to act.
_COLLAPSED = (ModEntry.CURRENT, ModEntry.IGNORED)

# Groups whose rows carry a coloured mark; the rest read as ordinary text.
_MARKED = (
    ModEntry.DOWNLOADING,
    ModEntry.DOWNLOADED,
    ModEntry.UPDATE,
    ModEntry.SUPERSEDED,
    ModEntry.DELISTED,
    ModEntry.HIDDEN,
)

# Nexus file categories, best-first, for picking a default download.
_CATEGORY_RANK = {
    "MAIN": 0,
    "UPDATE": 1,
    "OPTIONAL": 2,
    "MISCELLANEOUS": 3,
    "OLD_VERSION": 9,
    "ARCHIVED": 9,
}

# Categories that are never the right default download.
_SUPERSEDED = ("OLD_VERSION", "ARCHIVED")

# Every category Nexus uses, and which of them are worth listing by default.
_ALL_CATEGORIES = ("MAIN", "UPDATE", "OPTIONAL", "MISCELLANEOUS", "OLD_VERSION", "ARCHIVED")
DEFAULT_FILE_CATEGORIES = "MAIN,UPDATE,OPTIONAL,MISCELLANEOUS"


# Nexus fields named "_html" are not reliably HTML. `changelog_html` on a file
# record is frequently plain text with newline separators, and a QTextBrowser
# collapses those into one paragraph -- which is how a tidy bullet list on the
# website arrives here as a wall of text.
_HTML_TAG = re.compile(r"<\s*(br|p|ul|ol|li|b|i|em|strong|a|div|span|h[1-6])\b", re.I)


def _split_lines(text: str) -> list:
    """Break a value into display lines, whether it is HTML or plain text."""
    text = (text or "").strip()
    if not text:
        return []
    if _HTML_TAG.search(text):
        # Real markup: hand it over intact rather than second-guessing it.
        return [text]
    return [line.strip() for line in text.splitlines() if line.strip()]


def _as_paragraph(text: str) -> str:
    lines = _split_lines(text)
    if not lines:
        return ""
    if len(lines) == 1 and _HTML_TAG.search(lines[0]):
        return lines[0]
    return "<p>" + "<br>".join(html.escape(line) for line in lines) + "</p>"


def _as_list(text: str) -> str:
    lines = _split_lines(text)
    if not lines:
        return ""
    if len(lines) == 1:
        return lines[0] if _HTML_TAG.search(lines[0]) else f"<p>{html.escape(lines[0])}</p>"
    return "<ul>" + "".join(f"<li>{html.escape(line)}</li>" for line in lines) + "</ul>"


def _make_scrollable(tree) -> None:
    """Let a tree's columns size to their content and scroll sideways.

    Stretching the first column to fill the viewport means a long mod name is
    squeezed or elided and there is never anything to scroll to. Sizing every
    column to its content instead, with no stretch on the last one, lets the
    row take the width it actually needs.
    """
    header = tree.header()
    header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    header.setStretchLastSection(False)
    header.setSectionsMovable(True)
    tree.setTextElideMode(Qt.TextElideMode.ElideNone)
    tree.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)


def _autofit(tree) -> None:
    """Size every column to its widest cell, header included."""
    for column in range(tree.columnCount()):
        tree.resizeColumnToContents(column)


def _timestamp(value) -> str:
    try:
        value = int(value)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return time.strftime("%Y-%m-%d", time.localtime(value))


def _size(kb) -> str:
    try:
        kb = float(kb)
    except (TypeError, ValueError):
        return ""
    if kb >= 1024 * 1024:
        return f"{kb / (1024 * 1024):.1f} GB"
    if kb >= 1024:
        return f"{kb / 1024:.1f} MB"
    return f"{kb:.0f} KB"


# The smallest a confirmation is allowed to be, and the share of the screen it
# is allowed to grow to. Both matter for the same reason: the list inside it is
# as long as the user's plan, which on a large modlist is hundreds of rows.
_CONFIRM_MIN_SIZE = (560, 320)
_CONFIRM_SCREEN_SHARE = (0.62, 0.66)
# Roughly one table row, for guessing a height before the tree has been laid
# out. Only the guess is approximate; the cap above is not.
_CONFIRM_ROW_HEIGHT = 22

# How often to check whether MO2 has opened an installer over this window.
# Short enough that the FOMOD dialog is in front before the user has looked
# away, long enough to cost nothing across a batch of several hundred.
_INSTALLER_FOCUS_MS = 120

# What to do when MO2 finds that the mod being installed already exists. The
# keys other than "ask" map to the object name of the button that does it on
# MO2's own "Mod Exists" window (queryoverwritedialog.ui, the same in 2.5.2 and
# the 2.5.3 betas).
_OVERWRITE_DIALOG = "QueryOverwriteDialog"
_OVERWRITE_BUTTONS = {"merge": "mergeBtn", "replace": "replaceBtn"}
_OVERWRITE_OPTIONS = (
    ("ask", "Ask for each mod"),
    ("merge", "Merge all"),
    ("replace", "Replace all"),
)
# MO2's "Quick Install" window, which only asks for the mod's name
# (simpleinstalldialog.ui). The other installers ask for the name on a window
# that also holds real choices, so they are always left to the user.
_QUICK_INSTALL_DIALOG = "SimpleInstallDialog"
_QUICK_INSTALL_BUTTON = "okBtn"
_NAME_OPTIONS = (
    ("ask", "Ask for each mod"),
    ("keep", "Keep every mod's current name"),
)
# The mod name field, named the same in every installer MO2 ships.
_INSTALLER_NAME_FIELD = "nameCombo"

# The icon MO2's mod list puts on a mod with a long note (modflagicondelegate.cpp).
# It is compiled into MO2, so any plugin can load it by this path.
_MO2_NOTE_ICON = ":/MO/gui/emblem_notes"

# More pages than this in one go asks first.
_MANY_PAGES = 10

# The columns every "which files" confirmation shows, so the download plan and
# the free-account page list read as the same table.
_FILE_HEADERS = ("Mod", "File", "Version", "Size", "Note")


class _Row(QTreeWidgetItem):
    """A row of the mod list that sorts inside its group.

    Qt sorts every level of a tree, top-level items included. The groups keep
    their fixed order whichever column and direction is chosen, so a group row
    compares by its place in _GROUPS, flipped when sorting descending because
    Qt then asks the question the other way round.
    """

    def __lt__(self, other):
        tree = self.treeWidget()
        column = tree.sortColumn() if tree is not None else COL_NAME
        mine = self.data(0, _GROUP_ROLE)
        theirs = other.data(0, _GROUP_ROLE)
        if mine is not None and theirs is not None:
            descending = (
                tree is not None
                and tree.header().sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
            )
            a, b = _GROUP_RANK.get(mine[0], 0), _GROUP_RANK.get(theirs[0], 0)
            return a > b if descending else a < b
        left = self.data(0, _ENTRY_ROLE)
        right = other.data(0, _ENTRY_ROLE)
        if left is None or right is None:
            return super().__lt__(other)
        return sort_key(left, column) < sort_key(right, column)


class ModTree(QTreeWidget):
    """The mod list: extended selection that survives clicking a checkbox.

    Qt reduces a selection to one row on an ordinary press, checkbox included,
    before the tick changes. Holding the selection for a press on the checkbox
    of a selected row lets that tick apply to every selected row.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._holding = False

    def mousePressEvent(self, event):
        self._hold_for(event)
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        self._hold_for(event)
        super().mouseDoubleClickEvent(event)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        self._holding = False

    def selectionCommand(self, index, event=None):
        # Qt asks more than once per press, and not always with the event, so
        # the decision is made once in _hold_for.
        if self._holding:
            return QItemSelectionModel.SelectionFlag.NoUpdate
        return super().selectionCommand(index, event)

    def _hold_for(self, event) -> None:
        index = self.indexAt(event.pos())
        self._holding = (
            event.button() == Qt.MouseButton.LeftButton
            and event.modifiers() == Qt.KeyboardModifier.NoModifier
            and self._on_checkbox(index, event.pos())
            and self.selectionModel().isSelected(index)
        )

    def _on_checkbox(self, index, pos) -> bool:
        if not index.isValid() or index.column() != 0:
            return False
        if index.data(Qt.ItemDataRole.CheckStateRole) is None:
            return False
        style = self.style()
        width = style.pixelMetric(
            QStyle.PixelMetric.PM_IndicatorWidth, None, self
        ) + 2 * (
            style.pixelMetric(QStyle.PixelMetric.PM_FocusFrameHMargin, None, self) + 1
        )
        left = self.visualRect(index).left()
        return left <= pos.x() < left + width


class ConfirmListDialog(QDialog):
    """A confirmation whose list scrolls instead of growing the window.

    QMessageBox lays its text out as a single block and sizes itself to fit it,
    so a plan covering 906 archives pushed its own buttons off the bottom of
    the screen and left the user nothing to click. Here the question is a
    summary line, the rows go in a table that scrolls, and the window is capped
    to the screen it opens on, so the number of rows stops mattering.

    ``choices`` are ``(key, text)`` pairs, left to right. `choice` is the key
    of the button that was pressed, or the empty string if the window was
    closed, so a caller with three buttons reads the same way as one with two.

    ``options`` are ``(name, label, tooltip, pairs)``, one drop-down each, where
    ``pairs`` are ``(key, text)`` and the first one starts selected.
    ``option(name)`` is the key showing when the window closed.
    """

    def __init__(
        self,
        parent,
        title: str,
        summary: str,
        headers,
        rows,
        footer: str = "",
        choices=(),
        default: str = "",
        options=(),
    ):
        super().__init__(parent)
        self._choice = ""
        self._options: dict = {}
        self.setWindowTitle(title)
        self.setWindowIcon(QIcon(_ICON_PATH))
        self.setSizeGripEnabled(True)

        rows = list(rows)
        layout = QVBoxLayout(self)

        heading = QLabel(summary)
        heading.setWordWrap(True)
        layout.addWidget(heading)

        self._tree = QTreeWidget()
        self._tree.setHeaderLabels(list(headers))
        self._tree.setRootIsDecorated(False)
        self._tree.setUniformRowHeights(True)
        self._tree.setAlternatingRowColors(True)
        self._tree.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        _make_scrollable(self._tree)
        for row in rows:
            values = [str(value or "") for value in row]
            item = QTreeWidgetItem(values)
            for column, value in enumerate(values):
                # The cells hold whole mod names, file names and notes, and the
                # columns are sized to content rather than stretched, so a wide
                # row scrolls. The tooltip is for the row that is off to the
                # right rather than for one that was shortened.
                item.setToolTip(column, value)
            self._tree.addTopLevelItem(item)
        _autofit(self._tree)
        layout.addWidget(self._tree, 1)

        if options:
            grid = QGridLayout()
            for line, (name, text, tip, pairs) in enumerate(options):
                label = QLabel(text)
                label.setToolTip(tip)
                grid.addWidget(label, line, 0)
                box = QComboBox()
                box.setToolTip(tip)
                for key, choice in pairs:
                    box.addItem(choice, key)
                grid.addWidget(box, line, 1)
                self._options[name] = box
            grid.setColumnStretch(2, 1)
            layout.addLayout(grid)

        if footer:
            note = QLabel(footer)
            note.setWordWrap(True)
            layout.addWidget(note)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        for key, text in choices:
            button = QPushButton(text)
            button.clicked.connect(lambda _checked=False, k=key: self._pick(k))
            if key == default:
                button.setDefault(True)
                button.setAutoDefault(True)
            buttons.addWidget(button)
        layout.addLayout(buttons)

        self._size_to_screen(len(rows))

    def choice(self) -> str:
        return self._choice

    def option(self, name: str) -> str:
        return str(self._options[name].currentData())

    def _pick(self, key: str) -> None:
        self._choice = key
        self.accept()

    def _size_to_screen(self, row_count: int) -> None:
        """Open wide enough for the table, and never wider than the screen."""
        width = sum(
            self._tree.columnWidth(column)
            for column in range(self._tree.columnCount())
        ) + 80
        height = 180 + _CONFIRM_ROW_HEIGHT * max(row_count, 4)

        screen = None
        parent = self.parentWidget()
        if parent is not None:
            screen = parent.screen()
        if screen is None:
            screen = self.screen() or QGuiApplication.primaryScreen()
        rect = screen.availableGeometry() if screen is not None else None
        if rect is None:
            self.resize(max(width, _CONFIRM_MIN_SIZE[0]), max(height, _CONFIRM_MIN_SIZE[1]))
            return

        width, height = fit_confirmation(
            rect.width(), rect.height(), width, height
        )
        self.resize(width, height)
        self.move(
            rect.x() + max(0, (rect.width() - width) // 2),
            rect.y() + max(0, (rect.height() - height) // 2),
        )


class BulkUpdateManagerDialog(QDialog):
    """The window. It is open beside MO2, which stays usable except in an install.

    It has no Qt parent on purpose. Windows keeps an owned window in front of
    its owner, so as a child of MO2's window it would always cover the mod list
    the user went to look at. `mo2_window` is only used to pick a screen and to
    tell when MO2 is covering an installer.
    """

    def __init__(self, organizer: mobase.IOrganizer, plugin_name: str, mo2_window=None):
        super().__init__(None, Qt.WindowType.Window)
        self._mo2_window = mo2_window
        # Holds MO2 still while an install runs. See _lock_mo2.
        self._install_lock: Optional[QDialog] = None
        self._busy = False
        # MO2's mod names and profile at the last scan, and the mods already
        # reported as changed since. See _sync_with_mo2.
        self._known_mods: set = set()
        self._scanned_profile = ""
        self._reported: set = set()
        self._organizer = organizer
        self._plugin_name = plugin_name
        self._entries: list[ModEntry] = []
        self._client: Optional[NexusClient] = None
        self._scan: Optional[UpdateScan] = None
        self._cache = ScanCache(organizer.pluginDataPath())
        self._loading_details: set = set()
        self._skipped_count = 0
        self._disabled_count = 0
        self._account = ""
        # None until Nexus answers `validate`. False disables the direct
        # download path -- see _queue_downloads.
        self._premium: Optional[bool] = None
        self._downloads: dict = {}
        self._theme: Optional[Theme] = None
        # MO2 download id -> (entry, file record) for downloads this window
        # started, so their rows can move on their own instead of waiting for
        # the user to rescan.
        self._in_flight: dict = {}
        # Nexus file id -> (entry, file record), on MO2 2.5.2 only. That
        # version hands back no usable download id, so a finished download is
        # matched to its row by the file it fetched instead. See _claim.
        self._in_flight_by_file: dict = {}
        self._refresh_pending = False
        self._closed = False
        # The installer window most recently brought to the front, so it is
        # raised once rather than on every tick. See _raise_installer_window.
        self._raised_window = None
        # The installer window last written to the log. See _log_installer_window.
        self._logged_window = None
        # What to answer MO2's own windows for the install in progress. See
        # _answer_installer.
        self._answers = InstallAnswers()
        # The row whose changelog and file list are wanted once the selection
        # stops moving. See _on_selection_changed.
        self._pending_details: Optional[ModEntry] = None
        self._details_timer = QTimer(self)
        self._details_timer.setSingleShot(True)
        self._details_timer.timeout.connect(self._on_details_due)
        # Lowercased words the mod list is filtered down to; empty shows all.
        self._filter_terms: list = []
        # Mods whose MO2 "ignored" flag this window cleared. MO2 holds its own
        # copy of every meta.ini, so touching one again would hand the stale
        # value back -- see _write_back_versions.
        self._unignored: set = set()
        # mod name -> the Nexus file id this window just installed into it.
        # See _seed_installed_ids.
        self._just_installed: dict = {}

        self.setWindowTitle(f"Bulk Update Manager v{VERSION}")
        if os.path.exists(_ICON_PATH):
            self.setWindowIcon(QIcon(_ICON_PATH))
        self.setMinimumSize(*_MIN_SIZE)
        self._build_ui()
        self._restore_geometry()
        self._watch_downloads()
        # MO2 quits without closing this window, and a widget that outlives the
        # application can crash the exit.
        QApplication.instance().aboutToQuit.connect(self.reject)
        if self._flag("scan_on_open", True):
            self._start_scan(deep=False)
        else:
            self._status_label.setText(
                "Ready. Press Rescan to check Nexus, or Deep scan for a full sweep."
            )

    # -- construction ------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        header = QHBoxLayout()
        self._status_label = QLabel("Starting...")
        self._status_label.setWordWrap(True)
        header.addWidget(self._status_label, 1)
        self._rate_label = QLabel("")
        self._rate_label.setToolTip(
            "How much of your Nexus API allowance is left. The allowance depends "
            "on the account: 100 an hour on a free one, 2000 on Premium."
        )
        header.addWidget(self._rate_label, 0)
        layout.addLayout(header)

        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("Filter:"), 0)
        self._filter_box = QLineEdit()
        self._filter_box.setPlaceholderText(
            "Type part of a mod name. Several words all have to match."
        )
        self._filter_box.setClearButtonEnabled(True)
        self._filter_box.setToolTip(
            "Matches the mod name, the file line, the Nexus page name, the note "
            "on the row, any note you wrote yourself and the mod's MO2 notes.\n"
            "Ticks you have already made survive filtering, so a hidden row that "
            "is ticked still downloads."
        )
        self._filter_box.textChanged.connect(self._on_filter_typed)
        filter_row.addWidget(self._filter_box, 1)
        self._filter_label = QLabel("")
        filter_row.addWidget(self._filter_label, 0)
        layout.addLayout(filter_row)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        self._tree = ModTree()
        self._tree.setColumnCount(len(_COLUMN_TITLES))
        self._tree.setHeaderLabels(list(_COLUMN_TITLES))
        self._tree.headerItem().setToolTip(
            COL_PRIORITY, "Where the mod sits in MO2's mod list for this profile."
        )
        # Clicking a heading sorts every group by that column until the window
        # closes. The `default_sort` setting decides where it starts.
        column, descending = parse_sort(self._setting("default_sort", "name"))
        self._tree.header().setSortIndicator(
            column,
            Qt.SortOrder.DescendingOrder if descending else Qt.SortOrder.AscendingOrder,
        )
        self._tree.setSortingEnabled(True)
        self._tree.setRootIsDecorated(True)
        self._tree.setAlternatingRowColors(True)
        _make_scrollable(self._tree)
        self._tree.itemSelectionChanged.connect(self._on_selection_changed)
        self._tree.itemDoubleClicked.connect(lambda *_: self._open_page())
        self._tree.itemChanged.connect(self._on_item_changed)
        self._tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._tree.customContextMenuRequested.connect(self._on_context_menu)
        # Column widths only measure visible rows, so a group that starts
        # collapsed needs a refit once its contents appear.
        self._tree.itemExpanded.connect(lambda *_: _autofit(self._tree))
        splitter.addWidget(self._tree)

        self._tabs = QTabWidget()

        self._changelog_view = QTextBrowser()
        self._changelog_view.setOpenExternalLinks(True)
        self._tabs.addTab(self._changelog_view, "Changelog")

        files_page = QWidget()
        files_layout = QVBoxLayout(files_page)
        files_layout.setContentsMargins(0, 0, 0, 0)
        self._files_tree = QTreeWidget()
        self._files_tree.setColumnCount(5)
        self._files_tree.setHeaderLabels(
            ["File", "Version", "Category", "Size", "Uploaded"]
        )
        _make_scrollable(self._files_tree)
        self._files_tree.itemSelectionChanged.connect(self._on_file_selected)
        self._files_tree.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu
        )
        self._files_tree.customContextMenuRequested.connect(
            self._on_file_context_menu
        )
        files_layout.addWidget(self._files_tree, 3)
        self._file_desc = QTextBrowser()
        self._file_desc.setOpenExternalLinks(True)
        files_layout.addWidget(self._file_desc, 2)

        files_controls = QHBoxLayout()
        self._show_all_files = QCheckBox("Show every file")
        self._show_all_files.setToolTip(
            "Include categories hidden by the 'file_categories' plugin setting, "
            "such as old versions and archived uploads."
        )
        self._show_all_files.toggled.connect(self._on_show_all_files)
        files_controls.addWidget(self._show_all_files)
        self._files_hidden_label = QLabel("")
        files_controls.addWidget(self._files_hidden_label, 1)
        self._use_file_btn = QPushButton("Download this file instead")
        self._use_file_btn.setEnabled(False)
        self._use_file_btn.clicked.connect(self._on_use_file)
        files_controls.addWidget(self._use_file_btn)
        files_layout.addLayout(files_controls)

        self._tabs.addTab(files_page, "Files")

        self._details_view = QTextBrowser()
        self._details_view.setOpenExternalLinks(True)
        self._tabs.addTab(self._details_view, "Details")

        splitter.addWidget(self._tabs)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, 1)

        self._progress = QProgressBar()
        self._progress.setTextVisible(False)
        self._progress.hide()
        layout.addWidget(self._progress)

        controls = QHBoxLayout()
        self._select_all = QCheckBox("Select all")
        self._select_all.setToolTip(
            "Tick every update and every pending install the filter is showing.\n"
            "Superseded rows are left alone -- each one is a judgement call.\n"
            "To tick a few, select them with Ctrl or Shift and click one checkbox."
        )
        # Tristate so it can show "some" while rows move between groups on
        # their own. `clicked` rather than `stateChanged`, so that programmatic
        # syncing never looks like the user asking for something.
        self._select_all.setTristate(True)
        self._select_all.clicked.connect(self._on_select_all_clicked)
        controls.addWidget(self._select_all)
        controls.addStretch(1)

        self._rescan_btn = QPushButton("Rescan")
        self._rescan_btn.setToolTip("Quick check using Nexus' recently-updated feed.")
        self._rescan_btn.clicked.connect(lambda: self._start_scan(deep=False))
        controls.addWidget(self._rescan_btn)

        self._deep_btn = QPushButton("Deep scan")
        self._deep_btn.setToolTip(
            "Re-read every mod's update chain, not just the ones Nexus reports as "
            "changed. Slower and uses far more of the hourly API budget."
        )
        self._deep_btn.clicked.connect(self._confirm_deep_scan)
        controls.addWidget(self._deep_btn)

        self._open_btn = QPushButton("Open on Nexus")
        self._open_btn.clicked.connect(self._open_page)
        self._open_btn.setEnabled(False)
        controls.addWidget(self._open_btn)

        self._install_btn = QPushButton("Install selected")
        self._install_btn.setToolTip(
            "Install the ticked archives that are already in MO2's downloads folder."
        )
        self._install_btn.clicked.connect(self._on_install)
        self._install_btn.setEnabled(False)
        controls.addWidget(self._install_btn)

        self._download_btn = QPushButton("Download selected")
        self._download_btn.setDefault(True)
        self._download_btn.clicked.connect(self._on_download)
        self._download_btn.setEnabled(False)
        controls.addWidget(self._download_btn)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.reject)
        controls.addWidget(close_btn)

        layout.addLayout(controls)

    # -- window size -------------------------------------------------------

    def _available_rect(self):
        """The usable area of the screen this window is opening on.

        Prefers MO2's screen, so on a multi-monitor setup the window sizes to
        the monitor MO2 is on rather than to the primary one.
        """
        screen = None
        if self._mo2_window is not None:
            screen = self._mo2_window.screen()
        if screen is None:
            screen = self.screen() or QGuiApplication.primaryScreen()
        return screen.availableGeometry() if screen is not None else None

    def _restore_geometry(self) -> None:
        """Reopen at the size and place the user last left, or a sensible default."""
        rect = self._available_rect()
        saved = self._saved_geometry()
        if saved is not None and rect is not None:
            x, y, width, height = saved
            width = max(width, _MIN_SIZE[0])
            height = max(height, _MIN_SIZE[1])
            # A monitor that has since been unplugged would otherwise put the
            # window somewhere the user cannot reach it.
            visible = rect.intersected(QRect(x, y, width, height))
            if visible.width() >= 120 and visible.height() >= 60:
                self.setGeometry(x, y, width, height)
                return

        if rect is None:
            self.resize(*_MIN_SIZE)
            return
        width, height = fit_to_screen(rect.width(), rect.height())
        self.resize(width, height)
        self.move(
            rect.x() + max(0, (rect.width() - width) // 2),
            rect.y() + max(0, (rect.height() - height) // 2),
        )

    def _saved_geometry(self) -> Optional[tuple]:
        try:
            raw = self._organizer.persistent(self._plugin_name, _GEOMETRY_KEY, "")
        except Exception:
            return None
        return parse_geometry(raw)

    def _save_geometry(self) -> None:
        if self.isMaximized() or self.isMinimized():
            # normalGeometry is what the window returns to, which is the size
            # worth remembering; a maximised window would otherwise be restored
            # as an un-maximised window filling the screen.
            rect = self.normalGeometry()
        else:
            rect = self.geometry()
        value = f"{rect.x()},{rect.y()},{rect.width()},{rect.height()}"
        try:
            self._organizer.setPersistent(self._plugin_name, _GEOMETRY_KEY, value)
        except Exception as exc:
            _log.debug(tag(f"Could not remember the window size: {exc}"))

    # -- scanning ----------------------------------------------------------

    def _setting(self, key, fallback):
        value = self._organizer.pluginSetting(self._plugin_name, key)
        return fallback if value is None else value

    def _flag(self, key, fallback: bool) -> bool:
        """A boolean plugin setting, tolerant of MO2 handing it back as text."""
        value = self._setting(key, fallback)
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")

    def _start_scan(self, deep: bool) -> None:
        auth, note = resolve_auth(str(self._setting("api_key", "")))
        if auth is None:
            _log.error(tag(f"Cannot scan: {note}"))
            self._status_label.setText(note)
            self._set_busy(False)
            QMessageBox.warning(self, "No Nexus credentials", note)
            return

        if self._client is not None:
            self._client.cancel()

        # A rescan builds fresh ModEntry objects, so anything still in flight
        # would be pointing at rows that no longer exist. The rescan re-reads
        # the downloads folder anyway, which is what those rows would have
        # become.
        self._in_flight.clear()
        self._in_flight_by_file.clear()

        self._client = NexusClient(auth, mo2_version(self._organizer), self)
        self._client.rateLimitChanged.connect(self._on_rate_limit)
        self._client.slowedDown.connect(self._on_slowed_down)

        self._entries, skipped, self._disabled_count = collect_mods(
            self._organizer,
            self._plugin_name,
            include_disabled=self._flag("check_disabled_mods", True),
        )
        self._skipped_count = len(skipped)
        self._known_mods = self._mod_names()
        self._scanned_profile = self._profile_name()
        self._reported.clear()
        self._seed_installed_ids()
        for entry in self._entries:
            if entry.internal_name in self._unignored:
                # MO2 answers `ignoredVersion()` from the copy it read at
                # startup, so a mod un-ignored in this session would come back
                # into the Ignored group on the next Rescan. Disk says
                # otherwise; follow disk.
                entry.ignored_version = ""
        # Cheap and local: knowing what is already downloaded turns a wasted
        # download into a one-click install.
        self._downloads = downloads_index.scan(self._organizer.downloadsPath())
        _log.info(
            tag(
                f"Collected {len(self._entries)} Nexus mod(s); {self._skipped_count} "
                f"skipped without a Nexus id, {self._disabled_count} disabled skipped; "
                f"{len(self._downloads)} archive(s) indexed in the downloads folder"
            )
        )

        self._scan = UpdateScan(self._client, self._cache, self)
        self._scan.progress.connect(self._on_progress)
        self._scan.finished.connect(self._on_scan_finished)
        self._scan.failed.connect(self._on_scan_failed)
        self._scan.identified.connect(self._on_identified)

        self._set_busy(True)
        self._tree.clear()
        self._status_label.setText(
            (note + " " if note else "")
            + f"Signed in as: {auth.source}. Scanning {len(self._entries)} Nexus mod(s)..."
        )
        self._scan.start(
            self._entries,
            deep=deep,
            recheck_days=int(self._setting("recheck_days", 30)),
            downloads=self._downloads,
        )

    def _seed_installed_ids(self) -> None:
        """Tell the scan which file this window just installed, ahead of disk.

        Installing triggers a rescan, and `read_installed_file_ids` reads the
        mod's meta.ini off disk -- but MO2 has only set `[installedFiles]` in
        memory at that point and flushes it a moment later. The rescan starts a
        millisecond after `installMod` returns and loses that race, so the mod
        looks like one MO2 never recorded a file id for. On a page hosting one
        chain that resolves anyway; on a page hosting two -- Cyberpunk Ultra
        Plus and Ultra Skin share page 10490 -- there is nothing solid left to
        pick with, and a mod that was just correctly updated lands in "Not
        checked" until the next scan.

        No timing is needed to fix it. This window chose the file id it asked
        MO2 to download and install, so it can simply say so. The record is
        dropped once the disk copy agrees.
        """
        if not self._just_installed:
            return
        for entry in self._entries:
            file_id = self._just_installed.get(entry.internal_name)
            if not file_id:
                continue
            if file_id in entry.installed_file_ids:
                self._just_installed.pop(entry.internal_name, None)
                continue
            # First, because `find_in_chain` takes the first id that matches
            # and a stale entry left on disk would otherwise win.
            entry.installed_file_ids.insert(0, int(file_id))
            _log.info(
                tag(
                    f"MO2 has not written {entry.display_name}'s meta.ini yet; "
                    f"using file {file_id} from this session's install"
                )
            )

    def _on_identified(self, user: dict) -> None:
        name = NexusClient.user_name(user)
        self._premium = NexusClient.is_premium(user)
        tier = "Premium" if self._premium else "Free"
        self._account = f"{name} ({tier})" if name else tier
        if not self._premium:
            # Relabel rather than disable: the page hand-off still works, it
            # just needs a click on Nexus that this window cannot make.
            self._download_btn.setText("Open download pages")
            self._download_btn.setToolTip(
                "Nexus only hands direct download links to Premium accounts, so "
                "this opens each mod's file on Nexus instead. Click 'Mod Manager "
                "Download' there and MO2 picks it up from the browser."
            )
            _log.info(
                tag(
                    "Free Nexus account: downloads open the mod page instead of "
                    "being queued directly."
                )
            )

    def _confirm_deep_scan(self) -> None:
        count = len(self._entries) or len(
            collect_mods(
                self._organizer,
                self._plugin_name,
                include_disabled=self._flag("check_disabled_mods", True),
            )[0]
        )
        budget = ""
        if self._client is not None and self._client.hourly_remaining is not None:
            budget = (
                f"\n\nYou have {self._client.hourly_remaining} Nexus request(s) left "
                "this hour."
            )
        answer = QMessageBox.question(
            self,
            "Deep scan",
            f"A deep scan re-reads the update chain of every mod ({count} in this "
            "profile) instead of only the ones Nexus reports as changed."
            f"{budget}\n\nContinue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._start_scan(deep=True)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._rescan_btn.setEnabled(not busy)
        self._deep_btn.setEnabled(not busy)
        if busy:
            self._download_btn.setEnabled(False)
            self._install_btn.setEnabled(False)
        else:
            self._on_item_changed()
        self._progress.setVisible(busy)

    def _on_progress(self, message: str, done: int, total: int) -> None:
        self._status_label.setText(message)
        if total > 0:
            self._progress.setRange(0, total)
            self._progress.setValue(done)
        else:
            self._progress.setRange(0, 0)

    def _on_rate_limit(self, hourly, daily) -> None:
        client = self._client
        parts = []
        if hourly is not None:
            limit = getattr(client, "hourly_limit", None)
            parts.append(f"{hourly} of {limit} left this hour" if limit else f"{hourly} left this hour")
        if daily is not None:
            limit = getattr(client, "daily_limit", None)
            parts.append(f"{daily} of {limit} today" if limit else f"{daily} today")
        self._rate_label.setText("Nexus API: " + ", ".join(parts) if parts else "")

    def _on_slowed_down(self, seconds: int) -> None:
        # Outside a scan the status line holds the scan's summary.
        if self._busy:
            self._status_label.setText(
                "Nexus asked the plugin to slow down. "
                f"Trying again in {seconds} second(s)..."
            )

    def _on_scan_failed(self, error: str) -> None:
        if self._closed:
            # Closing cancels the scan, which reports that as a failure. A
            # message box here would hold up MO2's exit.
            return
        _log.error(tag(f"Scan failed: {error}"))
        self._set_busy(False)
        self._status_label.setText(error)
        QMessageBox.warning(self, "Nexus check failed", error)

    def _on_scan_finished(self, entries: list, note: str) -> None:
        if self._closed:
            return
        self._set_busy(False)
        self._entries = entries
        self._populate(entries)
        self._write_back_versions(entries)

        counts = {}
        for entry in entries:
            counts[entry.status] = counts.get(entry.status, 0) + 1

        parts = [
            (counts.get(ModEntry.UPDATE, 0), "to download"),
            (counts.get(ModEntry.DOWNLOADED, 0), "downloaded, ready to install"),
            (counts.get(ModEntry.SUPERSEDED, 0), "superseded, needing a look"),
            (counts.get(ModEntry.DELISTED, 0), "removed from Nexus"),
            (counts.get(ModEntry.HIDDEN, 0), "hidden"),
            (counts.get(ModEntry.IGNORED, 0), "ignored"),
            (counts.get(ModEntry.CURRENT, 0), "up to date"),
        ]
        summary = ", ".join(f"{n} {label}" for n, label in parts if n) + "."
        if self._skipped_count:
            summary += f" {self._skipped_count} mod(s) have no Nexus id and were skipped."
        if self._disabled_count:
            summary += f" {self._disabled_count} disabled mod(s) were skipped."
        if self._account:
            summary = f"[{self._account}]  " + summary
        self._status_label.setText(summary + ("  " + note if note else ""))
        # The mod list may have changed while the scan ran.
        self._sync_with_mo2()

    # -- changes made in MO2 -----------------------------------------------

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            QTimer.singleShot(0, self._sync_with_mo2)

    def _mod_names(self) -> set:
        try:
            return set(self._organizer.modList().allMods())
        except Exception as exc:
            _log.debug(tag(f"Could not read MO2's mod list: {exc}"))
            return set()

    def _profile_name(self) -> str:
        try:
            return str(self._organizer.profileName())
        except Exception:
            return ""

    def _sync_with_mo2(self) -> None:
        """Catch up with what the user did in MO2 since the scan.

        MO2 is usable while this window is open, so a mod can be removed,
        renamed, reordered or updated there. A row installs under the name it
        was scanned with, so installing one whose mod was renamed creates a
        second mod. Those rows are dropped.
        Order and enabled state are read again. Anything that needs Nexus is
        only reported, since a rescan is the user's to start.

        MO2 has no signal for a rename, so this compares names whenever the
        window is activated rather than listening for changes.
        """
        if self._closed or self._busy or self._install_lock is not None:
            return
        names = self._mod_names()
        if not names:
            return

        mod_list = self._organizer.modList()
        kept, changed, redraw = [], set(), False
        for entry in self._entries:
            name = entry.internal_name
            mod = mod_list.getMod(name) if name in names else None
            if mod is None:
                continue
            kept.append(entry)
            priority = mod_list.priority(name)
            enabled = bool(mod_list.state(name) & mobase.ModState.active)
            if (priority, enabled) != (entry.priority, entry.enabled):
                entry.priority, entry.enabled = priority, enabled
                redraw = True
            if mod.version().canonicalString() != entry.installed_version:
                changed.add(name)

        for name in names - self._known_mods:
            mod = mod_list.getMod(name)
            if mod is not None and not mod.isBackup() and mod.nexusId() > 0:
                changed.add(name)
        self._known_mods = names

        gone = len(self._entries) - len(kept)
        fresh = changed - self._reported
        self._reported |= changed
        profile = self._profile_name()
        switched = profile != self._scanned_profile
        self._scanned_profile = profile

        if gone or redraw:
            self._entries = kept
            self._populate(kept)

        parts = []
        if gone:
            parts.append(f"{gone} mod(s) removed or renamed in MO2 left this list.")
        if fresh:
            parts.append(f"{len(fresh)} mod(s) were added or updated in MO2.")
        if switched and not self._flag("check_disabled_mods", True):
            parts.append("MO2 is on another profile, with other mods enabled.")
        if parts:
            text = " ".join(parts) + " Press Rescan to check again."
            _log.info(tag(text))
            self._status_label.setText(text)

    def _write_back_versions(self, entries: list) -> None:
        """Tell MO2 about newer versions so its own modlist shows the flag too."""
        if not bool(self._setting("write_back_versions", True)):
            return
        mod_list = self._organizer.modList()
        for entry in entries:
            if entry.status != ModEntry.UPDATE or not entry.latest_version:
                continue
            if entry.internal_name in self._unignored:
                # This mod's meta.ini was edited from under MO2, which still
                # holds the old ignoredVersion in memory. `setNewestVersion`
                # marks the mod changed, and a changed mod gets written back
                # from memory at shutdown (`modinforegular.cpp:68`) -- which
                # would put the ignore flag straight back. One missing update
                # arrow in MO2's own list is the cheaper loss.
                continue
            mod = mod_list.getMod(entry.internal_name)
            if mod is None:
                continue
            try:
                version = mobase.VersionInfo(entry.latest_version)
                if version.isValid():
                    mod.setNewestVersion(version)
            except Exception:
                continue

    # -- tree --------------------------------------------------------------

    # -- live download state -----------------------------------------------

    def _watch_downloads(self) -> None:
        """Follow the downloads this window starts, through MO2's own signals.

        There is no way to unregister these handlers, so every one of them has
        to survive being called after the window is gone -- hence the guard on
        `_closed` before anything touches a widget.
        """
        try:
            manager = self._organizer.downloadManager()
            manager.onDownloadComplete(self._on_download_complete)
            manager.onDownloadFailed(self._on_download_failed)
            manager.onDownloadPaused(self._on_download_paused)
        except Exception:
            # Losing live updates is a downgrade to "press Rescan", not a
            # reason to fail opening the window.
            pass

    def _claim(self, download_id, release: bool = False) -> Optional[tuple]:
        """The (entry, file record) this window queued as `download_id`.

        `release` also stops following it. On 2.5.2 the id MO2 signals with is
        a row in its Downloads tab, unrelated to anything returned when the
        download was queued, so the row's archive is read to find the file:
        its meta file once complete, otherwise its name.
        """
        if self._closed:
            return None
        try:
            download_id = int(download_id)
        except (TypeError, ValueError):
            return None

        if download_id in self._in_flight:
            if release:
                return self._in_flight.pop(download_id)
            return self._in_flight[download_id]
        if not self._in_flight_by_file:
            return None

        try:
            path = self._organizer.downloadManager().downloadPath(download_id)
        except Exception:
            return None
        if not path:
            return None

        file_id = downloads_index.meta_file_id(path + ".meta")
        if file_id not in self._in_flight_by_file:
            name = os.path.basename(path).lower()
            if name.endswith(".unfinished"):
                name = name[: -len(".unfinished")]
            file_id = next(
                (
                    key
                    for key, (_, info) in self._in_flight_by_file.items()
                    if str(info.get("file_name") or "").lower() == name
                ),
                0,
            )
        if file_id not in self._in_flight_by_file:
            return None
        if release:
            return self._in_flight_by_file.pop(file_id)
        return self._in_flight_by_file[file_id]

    def _on_download_complete(self, download_id) -> None:
        claimed = self._claim(download_id, release=True)
        if claimed is None:
            return
        entry, info = claimed

        path = ""
        try:
            path = self._organizer.downloadManager().downloadPath(int(download_id))
        except Exception:
            path = ""

        # MO2 writes the meta file immediately before signalling completion
        # (downloadmanager.cpp:1686), so the archive is ready to install.
        record = downloads_index.DownloadInfo(
            entry.mod_id,
            info.get("file_id"),
            os.path.basename(path) if path else str(info.get("file_name") or ""),
            path,
            path + ".meta" if path else "",
            str(info.get("version") or ""),
            downloads_index.READY,
        )
        entry.download = record
        self._downloads[(entry.mod_id, info.get("file_id"))] = record
        entry.status = ModEntry.DOWNLOADED
        entry.message = "Just downloaded, not installed."
        _log.info(tag(f"Download {download_id} finished: {entry.display_name}"))
        self._schedule_refresh()

    def _on_download_failed(self, download_id) -> None:
        claimed = self._claim(download_id, release=True)
        if claimed is None:
            return
        entry, _ = claimed
        entry.status = ModEntry.UPDATE
        entry.message = "Download failed. Check MO2's Downloads tab."
        _log.warning(tag(f"Download {download_id} failed: {entry.display_name}"))
        self._schedule_refresh()

    def _on_download_paused(self, download_id) -> None:
        claimed = self._claim(download_id)
        if claimed is None:
            return
        entry, _ = claimed
        entry.message = "Paused in MO2's Downloads tab."
        self._schedule_refresh()

    def _schedule_refresh(self) -> None:
        """Coalesce rebuilds: a batch of downloads finishing lands as one."""
        if self._refresh_pending or self._closed:
            return
        self._refresh_pending = True
        QTimer.singleShot(250, self._refresh_rows)

    def _refresh_rows(self) -> None:
        self._refresh_pending = False
        if self._closed:
            return
        try:
            self._populate(self._entries)
        except RuntimeError:
            # The dialog was torn down between the timer and its callback.
            self._closed = True

    def _get_theme(self) -> Theme:
        """Category colours resolved against the tree's real palette.

        Built on first use rather than in __init__: MO2's stylesheet only
        reaches a widget's effective palette once Qt has polished it.
        """
        if self._theme is None:
            self._theme = Theme(self._tree)
        return self._theme

    def _populate(self, entries: list) -> None:
        # A rebuild can happen mid-session now that download rows move on their
        # own, so anything the user has set by hand has to survive it.
        current = self._current_entry()
        selected = {id(e) for e in self._selected_entries(visible_only=False)}
        ticked = {id(e) for e in self._checked_entries()}

        # Building the tree emits itemChanged for every cell; on a large modlist
        # that would re-walk the whole tree thousands of times.
        self._tree.blockSignals(True)
        try:
            self._populate_tree(entries)
            self._restore_state(current, selected, ticked)
        finally:
            self._tree.blockSignals(False)
        self._on_item_changed()

    def _restore_state(self, current, selected: set, ticked: set) -> None:
        for item in self._update_items():
            entry = item.data(0, _ENTRY_ROLE)
            if entry is not None and id(entry) in ticked:
                item.setCheckState(0, Qt.CheckState.Checked)

        rows = []
        for i in range(self._tree.topLevelItemCount()):
            group = self._tree.topLevelItem(i)
            for j in range(group.childCount()):
                child = group.child(j)
                entry = child.data(0, _ENTRY_ROLE)
                if entry is current and current is not None:
                    # Reduces the selection to this row, so it comes before the
                    # rest of the selection is put back.
                    self._tree.setCurrentItem(child)
                    self._tree.scrollToItem(child)
                if id(entry) in selected:
                    rows.append(child)
        for child in rows:
            child.setSelected(True)

    def _populate_tree(self, entries: list) -> None:
        # A sorted tree places each new row as it is added; sorting once at the
        # end is much cheaper on a thousand rows.
        self._tree.setSortingEnabled(False)
        try:
            self._fill_tree(entries)
        finally:
            self._tree.setSortingEnabled(True)

        # Filtering only has work to do when a filter is on: every row here was
        # just created, so none of them is hidden and every heading already
        # carries its full count. Skipping it spares a thousand setHidden calls
        # on each of the rebuilds that happen while downloads land.
        if self._filter_terms:
            self._apply_filter()  # ends by refitting the columns itself
        else:
            self._autofit_soon()

    def _fill_tree(self, entries: list) -> None:
        self._tree.clear()

        theme = self._get_theme()
        bold = QFont()
        bold.setBold(True)
        muted = QBrush(theme.muted())

        note_icon = QIcon(_MO2_NOTE_ICON)

        hidden_groups = set()
        if not self._flag("show_up_to_date", True):
            hidden_groups.add(ModEntry.CURRENT)
        if not self._flag("show_ignored", True):
            hidden_groups.add(ModEntry.IGNORED)

        for status, title in _GROUPS:
            if status in hidden_groups:
                continue
            members = [e for e in entries if e.status == status]
            if not members:
                continue

            group = _Row(
                self._tree,
                [f"{title} ({len(members)})"] + [""] * (len(_COLUMN_TITLES) - 1),
            )
            group.setFont(0, bold)
            group.setForeground(0, QBrush(theme.colour(status)))
            group.setFlags(Qt.ItemFlag.ItemIsEnabled)
            group.setExpanded(status not in _COLLAPSED)
            group.setData(0, _GROUP_ROLE, (status, title, len(members)))
            if status == ModEntry.IGNORED:
                group.setToolTip(
                    0,
                    "Right-click a mod here to download its update anyway, or to "
                    "clear MO2's ignore flag.",
                )

            for entry in members:
                item = _Row(
                    group,
                    [
                        entry.display_name,
                        str(entry.priority) if entry.priority >= 0 else "",
                        entry.row_label,
                        entry.installed_version or "-",
                        entry.latest_version or "-",
                        _notes_cell(entry),
                        _shorten(entry.mo2_comment),
                    ],
                )
                item.setData(0, _ENTRY_ROLE, entry)
                if entry.note:
                    # The cell is shortened to keep the column narrow, so the
                    # whole note has to be reachable without opening a tab.
                    item.setToolTip(COL_NOTES, entry.note)
                if entry.mo2_note:
                    item.setToolTip(COL_MO2_NOTES, _mo2_tooltip(entry))
                if entry.mo2_notes_html:
                    if note_icon.availableSizes():
                        item.setIcon(COL_MO2_NOTES, note_icon)
                    elif not entry.mo2_comment:
                        item.setText(COL_MO2_NOTES, "(long note)")
                # The name keeps the theme's own text colour so it stays
                # readable; the category shows as a mark beside it.
                if status in _MARKED:
                    item.setIcon(0, theme.dot(status))
                for column in (COL_PRIORITY, COL_FILE, COL_NOTES, COL_MO2_NOTES):
                    item.setForeground(column, muted)
                if status in _CHECKABLE:
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    item.setCheckState(0, Qt.CheckState.Unchecked)

    def _autofit_soon(self) -> None:
        """Size the columns now, and again once Qt has laid the tree out.

        `resizeColumnToContents` measures the rows the view can see. A rebuild
        that runs inside another event loop -- a context menu still unwinding,
        a modal dialog closing -- measures a tree that has not been laid out
        yet, and every column comes back at the header's default width. With
        elision off, that quietly clips the Notes column: the note the user
        just wrote is there in the row, just past the right-hand edge of a
        100-pixel column.

        Asking again from the event loop is the half that is reliable. The
        immediate call only avoids a visible flicker in the ordinary case.
        """
        _autofit(self._tree)
        QTimer.singleShot(0, self._refit_columns)

    def _refit_columns(self) -> None:
        if self._closed:
            return
        try:
            _autofit(self._tree)
        except RuntimeError:
            # The window was torn down between the timer and its callback.
            self._closed = True

    # -- filtering ---------------------------------------------------------

    def _on_filter_typed(self, text: str) -> None:
        # Splitting on whitespace and requiring every word makes "cet frame"
        # find "CET Frame Generation" without caring about word order, which is
        # what people type when they half-remember a name.
        self._filter_terms = [word for word in str(text).lower().split() if word]
        self._apply_filter()

    def _apply_filter(self) -> None:
        """Hide rows that do not match, and keep the group headings honest.

        A hidden row is still a row: it keeps its tick, and `_checked_entries`
        still finds it, so filtering never quietly drops something the user
        already chose. What it must not do is let "Select all" reach rows that
        are not on screen -- see `_update_items`.
        """
        terms = self._filter_terms

        # A thousand setHidden calls, each repainting, is visibly slow to type
        # against on a large profile. One repaint at the end is not -- and the
        # expanding this does would otherwise fire itemExpanded, and so a full
        # column refit, on every keystroke.
        self._tree.setUpdatesEnabled(False)
        blocked = self._tree.blockSignals(True)
        try:
            shown, total = self._filter_groups(terms)
        finally:
            self._tree.blockSignals(blocked)
            self._tree.setUpdatesEnabled(True)

        if terms:
            self._filter_label.setText(f"Showing {shown} of {total}")
        else:
            self._filter_label.clear()
        # Filtering opens groups that normally start collapsed, so it can bring
        # rows into view that were never measured -- the widest mod name on the
        # list may well be one of the thousand up-to-date ones.
        self._autofit_soon()
        # The master checkbox describes what is on screen, so it moves with the
        # filter even though no tick changed.
        self._sync_select_all()

    def _filter_groups(self, terms: list) -> tuple:
        shown = total = 0
        for i in range(self._tree.topLevelItemCount()):
            group = self._tree.topLevelItem(i)
            meta = group.data(0, _GROUP_ROLE)
            if meta is None:
                continue
            status, title, count = meta
            total += count

            if not terms:
                for j in range(group.childCount()):
                    group.child(j).setHidden(False)
                group.setHidden(False)
                group.setText(0, f"{title} ({count})")
                group.setExpanded(status not in _COLLAPSED)
                shown += count
                continue

            visible = 0
            for j in range(group.childCount()):
                child = group.child(j)
                match = _matches(child.data(0, _ENTRY_ROLE), terms)
                child.setHidden(not match)
                visible += 1 if match else 0

            shown += visible
            group.setHidden(visible == 0)
            group.setText(0, f"{title} ({visible} of {count})")
            # A match inside a group that starts collapsed -- "Up to date" holds
            # most of a large profile -- would otherwise be invisible.
            if visible:
                group.setExpanded(True)

        return shown, total

    def _on_item_changed(self, item=None, column: int = 0):
        if item is not None and column == 0:
            self._spread_tick(item)
        self._download_btn.setEnabled(bool(self._checked_entries(_DOWNLOADABLE)))
        self._install_btn.setEnabled(bool(self._checked_entries(_INSTALLABLE)))
        self._sync_select_all()

    def _spread_tick(self, item) -> None:
        """Copy a tick made on one selected row to the rest of the selection."""
        rows = self._selected_items()
        if len(rows) < 2 or not any(row is item for row in rows):
            return
        self._set_ticks(rows, item.checkState(0))

    def _set_ticks(self, items: list, state) -> None:
        """Tick or clear these rows, leaving alone any that has no checkbox."""
        blocked = self._tree.blockSignals(True)
        try:
            for item in items:
                entry = item.data(0, _ENTRY_ROLE)
                if entry is not None and entry.status in _CHECKABLE:
                    item.setCheckState(0, state)
        finally:
            self._tree.blockSignals(blocked)
        # Blocked signals also skip the view's own repaint.
        self._tree.viewport().update()

    def _sync_select_all(self) -> None:
        """Make the master checkbox describe the rows rather than lead them.

        Rows move between groups on their own now -- a ticked update becomes an
        untickable Downloading row the moment it is queued -- so "select all"
        would otherwise sit there checked with nothing checked beneath it.
        """
        items = self._update_items(_SWEEPABLE, visible_only=True)
        checked = sum(
            1 for item in items if item.checkState(0) == Qt.CheckState.Checked
        )

        if not items or checked == 0:
            state = Qt.CheckState.Unchecked
        elif checked == len(items):
            state = Qt.CheckState.Checked
        else:
            state = Qt.CheckState.PartiallyChecked

        blocked = self._select_all.blockSignals(True)
        self._select_all.setCheckState(state)
        self._select_all.setEnabled(bool(items))
        self._select_all.blockSignals(blocked)

    def _on_select_all_clicked(self, *_) -> None:
        items = self._update_items(_SWEEPABLE, visible_only=True)
        if not items:
            self._sync_select_all()
            return

        # Decide from the rows, not from whatever state the click left the
        # checkbox in -- a tristate box cycles through "partial" on its own.
        all_checked = all(
            item.checkState(0) == Qt.CheckState.Checked for item in items
        )
        target = Qt.CheckState.Unchecked if all_checked else Qt.CheckState.Checked
        # One update at the end rather than one per row: each itemChanged would
        # otherwise re-walk the whole tree.
        blocked = self._tree.blockSignals(True)
        for item in items:
            item.setCheckState(0, target)
        self._tree.blockSignals(blocked)
        self._on_item_changed()

    def _update_items(self, statuses=_CHECKABLE, visible_only: bool = False) -> list:
        """Tickable rows. ``visible_only`` stops at what the filter is showing.

        The two callers want different things. "Select all" must only reach
        rows on screen, or a filtered list would tick a thousand invisible mods.
        `_checked_entries` must reach every row, or typing in the filter box
        would silently drop ticks the user had already made.
        """
        items = []
        for i in range(self._tree.topLevelItemCount()):
            group = self._tree.topLevelItem(i)
            if visible_only and group.isHidden():
                continue
            for j in range(group.childCount()):
                child = group.child(j)
                if visible_only and child.isHidden():
                    continue
                entry = child.data(0, _ENTRY_ROLE)
                if entry is not None and entry.status in statuses:
                    items.append(child)
        return items

    def _checked_entries(self, statuses=_CHECKABLE) -> list:
        return [
            item.data(0, _ENTRY_ROLE)
            for item in self._update_items(statuses)
            if item.checkState(0) == Qt.CheckState.Checked
        ]

    def _selected_items(self, visible_only: bool = True) -> list:
        """Selected mod rows, top to bottom.

        Qt keeps a row selected after the filter hides it or its group is
        collapsed. ``visible_only`` drops those, so an action on the selection
        never reaches a mod that is not on screen.
        """
        rows = []
        for i in range(self._tree.topLevelItemCount()):
            group = self._tree.topLevelItem(i)
            if visible_only and (group.isHidden() or not group.isExpanded()):
                continue
            for j in range(group.childCount()):
                child = group.child(j)
                if child.isSelected() and not (visible_only and child.isHidden()):
                    rows.append(child)
        return rows

    def _selected_entries(self, visible_only: bool = True) -> list:
        return [
            item.data(0, _ENTRY_ROLE) for item in self._selected_items(visible_only)
        ]

    def _current_entry(self) -> Optional[ModEntry]:
        item = self._tree.currentItem()
        return item.data(0, _ENTRY_ROLE) if item is not None else None

    # -- overriding MO2's ignore flag --------------------------------------

    def _on_context_menu(self, pos) -> None:
        item = self._tree.itemAt(pos)
        entry = item.data(0, _ENTRY_ROLE) if item is not None else None
        if entry is None:
            return
        rows = self._selected_items()
        if len(rows) > 1 and item.isSelected():
            self._on_selection_menu(pos, rows)
            return
        self._tree.setCurrentItem(item)

        menu = QMenu(self._tree)
        menu.setToolTipsVisible(True)
        chosen: dict = {}

        def add(handler, text: str, tip: str = ""):
            action = menu.addAction(text)
            if tip:
                action.setToolTip(tip)
            chosen[action] = handler

        add(self._open_page, "Open on Nexus")

        # One row, through the same code the buttons use, so a single download
        # or install cannot drift from the bulk one. Both are worded for what
        # will actually happen: on a free account nothing is queued, a page is
        # opened -- see _queue_downloads.
        if entry.status in _DOWNLOADABLE:
            wanted = entry.latest_file or _file_by_id(
                entry.files, entry.picked_file_id
            )
            local = downloads_index.installable(
                self._downloads,
                entry.mod_id,
                (wanted or {}).get("file_id") if wanted else None,
            )
            if local is not None:
                add(
                    lambda: self._install_from_disk(entry, wanted or {}, local),
                    f"Install {local.file_name} from disk",
                    "That archive is already in your downloads folder"
                    + (
                        ", hidden by MO2 after an earlier install. "
                        "Installing from here does not need it unhidden."
                        if local.hidden
                        else "."
                    ),
                )
            if self._premium is False:
                add(
                    lambda: self._download_entries([entry]),
                    "Open this mod's download page",
                    "Your account is not Premium, so this opens the file on "
                    "Nexus for you to click 'Mod Manager Download'.",
                )
            else:
                add(
                    lambda: self._download_entries([entry]),
                    (
                        f"Download {entry.latest_version or 'the latest file'}"
                        if local is None
                        else f"Re-download {entry.latest_version or 'it'}"
                    ),
                    "Send just this mod to MO2's downloads, without ticking it.",
                )
        elif entry.status in _INSTALLABLE and entry.download is not None:
            add(
                lambda: self._install_entries([entry]),
                f"Install {entry.download.file_name}",
                "Run MO2's installer on the archive already in your downloads "
                "folder.",
            )

        add(
            lambda: self._edit_note(entry),
            "Edit note..." if entry.note else "Add a note...",
            "Why you left this mod the way it is, in your own words. Kept on the "
            "mod itself, so it is still there next time.",
        )

        forced = bool(entry.forced_version) and entry.status != ModEntry.IGNORED
        if entry.status == ModEntry.IGNORED:
            menu.addSeparator()
            add(
                lambda: self._force_update(entry),
                f"Download {entry.latest_version} anyway",
                "Offer this update here without changing anything in MO2.",
            )
        elif forced:
            menu.addSeparator()
            add(
                lambda: self._unforce_update(entry),
                "Respect MO2's ignore flag again",
            )

        ignored_version = (entry.ignored_version or "").strip()
        if ignored_version:
            # MO2's ignore flag names one *specific* version, so a flag left
            # over from an older release is not hiding anything -- Cyberpunk
            # Ultra Plus carries ignoredVersion=6.2.2.0 while its page is on
            # 9.1.5.0, and the row is correctly an update. Offering "clear the
            # ignore flag" there with no qualifier reads as though the update
            # were being suppressed, so say which of the two this is.
            if ignore_is_spent(entry):
                text = f"Clear MO2's stale ignore flag ({ignored_version})"
                tip = (
                    f"This flag names {ignored_version}, which is older than "
                    f"{entry.latest_version or 'the current release'}, so it is "
                    "not hiding this update. Clearing it only tidies up."
                )
            else:
                text = f"Clear MO2's ignore flag ({ignored_version})"
                tip = (
                    "MO2 is hiding this update. Clearing it makes MO2's own "
                    "modlist show it too."
                )
            add(lambda: self._unignore(entry), text, tip)

        handler = chosen.get(menu.exec(self._tree.viewport().mapToGlobal(pos)))
        if handler is None:
            return
        # Run it from the event loop rather than from a slot connected to the
        # action. Every one of these opens a modal dialog and then rebuilds the
        # list, and doing that while the menu's own exec() is still unwinding
        # rebuilds a tree Qt has not finished laying out -- which is how a saved
        # note stayed invisible until the window was reopened.
        QTimer.singleShot(0, handler)

    def _on_selection_menu(self, pos, rows: list) -> None:
        """Right-click with several rows selected: act on all of them.

        Each action goes to the rows it can apply to and is worded with that
        number, so a mixed selection never claims to do more than it will.
        """
        entries = [row.data(0, _ENTRY_ROLE) for row in rows]
        downloadable = [e for e in entries if e.status in _DOWNLOADABLE]
        installable = [
            e for e in entries if e.status in _INSTALLABLE and e.download is not None
        ]
        checkable = [
            row for row, e in zip(rows, entries) if e.status in _CHECKABLE
        ]

        menu = QMenu(self._tree)
        menu.setToolTipsVisible(True)
        chosen: dict = {}

        def add(handler, text: str, tip: str = ""):
            action = menu.addAction(text)
            if tip:
                action.setToolTip(tip)
            chosen[action] = handler

        if downloadable:
            count = len(downloadable)
            if self._premium is False:
                add(
                    lambda: self._download_entries(downloadable),
                    f"Open {count} download page(s)",
                    "Your account is not Premium, so this opens each file on "
                    "Nexus for you to click 'Mod Manager Download'.",
                )
            else:
                add(
                    lambda: self._download_entries(downloadable),
                    f"Download {count} mod(s)",
                    "Send these to MO2's downloads, whatever is ticked.",
                )
        if installable:
            add(
                lambda: self._install_entries(installable),
                f"Install {len(installable)} downloaded mod(s)",
                "Run MO2's installer on each archive already in your downloads "
                "folder.",
            )
        if checkable:
            menu.addSeparator()
            add(
                lambda: self._tick_entries(checkable, Qt.CheckState.Checked),
                f"Tick {len(checkable)} mod(s)",
            )
            add(
                lambda: self._tick_entries(checkable, Qt.CheckState.Unchecked),
                f"Untick {len(checkable)} mod(s)",
            )
        menu.addSeparator()
        add(
            lambda: self._open_pages(entries),
            f"Open {len(_page_urls(entries))} page(s) on Nexus",
        )

        handler = chosen.get(menu.exec(self._tree.viewport().mapToGlobal(pos)))
        # From the event loop, for the reason given in _on_context_menu.
        if handler is not None:
            QTimer.singleShot(0, handler)

    def _tick_entries(self, items: list, state) -> None:
        try:
            self._set_ticks(items, state)
        except RuntimeError:
            # A finished download rebuilt the list between the menu and this.
            return
        self._on_item_changed()

    def _mod_of(self, entry: ModEntry):
        try:
            return self._organizer.modList().getMod(entry.internal_name)
        except Exception:
            return None

    def _remember(self, entry: ModEntry, values: dict) -> Optional[str]:
        """Store plugin settings on a mod, through MO2. Returns an error, or None.

        MO2 keeps these in the mod's own meta.ini and writes them itself, so
        nothing here goes behind its back and the choices survive a restart.
        """
        mod = self._mod_of(entry)
        if mod is None:
            return f"MO2 no longer has a mod called {entry.internal_name}."
        try:
            for key, value in values.items():
                mod.setPluginSetting(self._plugin_name, key, value)
        except Exception as exc:
            log_exception(
                _log, f"Could not store settings on {entry.display_name}", exc
            )
            return f"MO2 refused to store this on the mod: {exc}"

        if entry.internal_name in self._unignored:
            # Storing a setting makes MO2 rewrite the whole meta.ini from
            # memory, and its memory still holds the ignoredVersion this window
            # cleared earlier in the session. Clear it again rather than let a
            # note quietly bring the ignore flag back.
            error = clear_ignored_version(mod.absolutePath())
            if error:
                _log.warning(tag(f"Could not re-clear the ignore flag: {error}"))
        return None

    def _set_force(self, entry: ModEntry, version: str) -> Optional[str]:
        """Record that this version is wanted whatever MO2's ignore flag says."""
        error = self._remember(entry, {FORCE_SETTING: version})
        if error is None:
            entry.forced_version = version
        return error

    def _set_note(self, entry: ModEntry, note: str) -> Optional[str]:
        """Record why the user decided whatever they decided about this mod."""
        error = self._remember(
            entry,
            {NOTE_SETTING: note, NOTE_VERSION_SETTING: entry.latest_version if note else ""},
        )
        if error is None:
            entry.note = note
            entry.note_version = entry.latest_version if note else ""
        return error

    def _edit_note(self, entry: ModEntry) -> None:
        note, ok = QInputDialog.getMultiLineText(
            self,
            "Note",
            f"Why does {entry.display_name} look the way it does?\n"
            "Leave it empty to remove the note.",
            entry.note,
        )
        if not ok:
            return

        note = note.strip()
        error = self._set_note(entry, note)
        if error:
            QMessageBox.warning(self, "Could not save the note", error)
            return

        if note:
            _log.info(
                tag(
                    f"Note on {entry.display_name} (at {entry.latest_version or '?'}): "
                    f"{note}"
                )
            )
            self._status_label.setText(f"Saved a note on {entry.display_name}.")
        else:
            _log.info(tag(f"Removed the note on {entry.display_name}"))
            self._status_label.setText(f"Removed the note on {entry.display_name}.")
        self._populate(self._entries)
        self._render_details(entry)

    def _reclassify_ignore(self, entry: ModEntry) -> None:
        """Re-answer "is this ignored?" for one row, without a rescan.

        The same two branches the scan takes (`UpdateScan._note_download`), so
        a row changed by hand ends up wherever a fresh scan would have put it --
        including the install queue, when the archive is already downloaded.
        """
        entry.download = None
        if is_ignored(entry):
            entry.status = ModEntry.IGNORED
            entry.message = f"Update to {entry.latest_version} ignored in MO2."
            return

        entry.status = ModEntry.UPDATE
        entry.message = ""
        note_download(entry, self._downloads)
        if entry.status == ModEntry.UPDATE and (entry.ignored_version or "").strip():
            entry.message = (
                f"MO2 ignores {entry.ignored_version}; offered here anyway."
            )

    def _force_update(self, entry: ModEntry) -> None:
        error = self._set_force(entry, entry.latest_version)
        if error:
            QMessageBox.warning(self, "Could not override the ignore flag", error)
            return
        _log.info(
            tag(
                f"Offering {entry.display_name} {entry.latest_version} despite MO2's "
                f"ignore flag ({entry.ignored_version})"
            )
        )
        self._reclassify_ignore(entry)
        self._populate(self._entries)
        self._status_label.setText(
            f"{entry.display_name} moved to updates. MO2 still ignores "
            f"{entry.ignored_version}; only this window offers it."
        )

    def _unforce_update(self, entry: ModEntry) -> None:
        error = self._set_force(entry, "")
        if error:
            QMessageBox.warning(self, "Could not clear the override", error)
            return
        _log.info(tag(f"Respecting MO2's ignore flag again for {entry.display_name}"))
        self._reclassify_ignore(entry)
        self._populate(self._entries)
        self._status_label.setText(
            f"{entry.display_name} follows MO2's ignore flag again."
        )

    def _unignore(self, entry: ModEntry) -> None:
        mod = self._mod_of(entry)
        path = mod.absolutePath() if mod is not None else ""
        # A flag naming an older version is not suppressing this update; the
        # menu says so and the confirmation has to agree, or the advice below
        # sends the user to an override that would override nothing.
        if ignore_is_spent(entry):
            why = (
                f"That flag names {entry.ignored_version}, which is older than "
                f"{entry.latest_version or 'the current release'}, so it is not "
                "hiding anything -- this update is already being offered here. "
                "Clearing it only tidies up."
            )
        else:
            why = (
                "Use 'Download ... anyway' instead if you only want the update "
                "offered here and would rather leave MO2 alone."
            )
        answer = QMessageBox.question(
            self,
            "Clear MO2's ignore flag",
            f"Clear the ignored version ({entry.ignored_version}) on "
            f"{entry.display_name}?\n\n"
            "MO2 offers no way for a plugin to set this, so the flag is cleared "
            "in the mod's meta.ini directly. MO2 keeps its own copy of that file "
            "in memory, so its modlist will only agree once you restart it.\n\n"
            f"{why}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        # Make MO2 flush this mod's meta *before* editing it, by storing a
        # plugin setting on it: `setPluginSetting` writes the whole file from
        # memory and then clears the mod's changed flag
        # (`modinforegular.cpp:1009`). That does two things. It drops any
        # override -- with the ignore flag gone there is nothing left to
        # override -- and it leaves the mod unchanged as far as MO2 is
        # concerned, so the write below is not undone at shutdown. Doing this
        # after the edit instead would restore the flag immediately.
        self._set_force(entry, "")

        error = clear_ignored_version(path)
        if error:
            _log.warning(tag(f"Could not un-ignore {entry.display_name}: {error}"))
            QMessageBox.warning(
                self,
                "Could not clear the ignore flag",
                f"{entry.display_name}: {error}",
            )
            return

        _log.info(
            tag(
                f"Cleared ignoredVersion={entry.ignored_version} in "
                f"{entry.display_name}'s meta.ini"
            )
        )
        self._unignored.add(entry.internal_name)
        entry.ignored_version = ""
        self._reclassify_ignore(entry)
        self._populate(self._entries)
        self._status_label.setText(
            f"Cleared MO2's ignore flag on {entry.display_name}. Restart MO2 for "
            "its own modlist to agree."
        )

    # -- detail panes ------------------------------------------------------

    def _on_selection_changed(self) -> None:
        entry = self._current_entry()
        self._open_btn.setEnabled(entry is not None)
        if entry is None:
            return

        self._render_details(entry)

        if entry.changelog is None or entry.files is None:
            # Two requests -- changelog and file list -- for every row the
            # selection lands on. Holding the down arrow through a thousand-row
            # list would fire them for every row it passes, and on a free Nexus
            # account the whole hourly allowance is a hundred. Wait for the
            # selection to settle, so only the row actually being read costs
            # anything.
            self._pending_details = entry
            self._details_timer.start(_DETAILS_DELAY_MS)
        else:
            self._pending_details = None
            self._details_timer.stop()
            self._render_changelog(entry)
            self._render_files(entry)

    def _on_details_due(self) -> None:
        entry, self._pending_details = self._pending_details, None
        # The row may have been left behind while the timer ran, or the whole
        # list rebuilt under it by a finished download.
        if entry is None or self._current_entry() is not entry:
            return
        if entry.changelog is None or entry.files is None:
            self._request_details(entry)

    def _request_details(self, entry: ModEntry) -> None:
        if entry.key in self._loading_details or self._client is None:
            return
        if entry.status == ModEntry.DELISTED:
            self._changelog_view.setHtml(
                "<p><i>This mod is no longer on Nexus, so there is nothing to show.</i></p>"
            )
            self._files_tree.clear()
            return

        self._loading_details.add(entry.key)
        self._changelog_view.setHtml("<p><i>Loading changelog...</i></p>")
        self._files_tree.clear()
        self._file_desc.clear()

        def on_changelog(response, e=entry):
            e.changelog = response.data if response.ok else {}
            if not response.ok and not response.missing:
                e.changelog = {"": [response.error]}
            self._loading_details.discard(e.key)
            if self._current_entry() is e:
                self._render_changelog(e)

        def on_files(response, e=entry):
            e.files = (response.data or {}).get("files", []) if response.ok else []
            if self._current_entry() is e:
                self._render_files(e)

        self._client.changelogs(entry.domain, entry.mod_id, on_changelog)
        self._client.mod_files(entry.domain, entry.mod_id, on_files)

    def _render_details(self, entry: ModEntry) -> None:
        rows = [
            ("MO2 mod", entry.display_name),
            ("Nexus page", entry.nexus_name or "-"),
            ("File line", entry.file_line or "not matched"),
            ("Installed from", entry.installation_file or "-"),
            ("Game", entry.domain),
            ("Mod id", str(entry.mod_id)),
            ("Installed version", entry.installed_version or "-"),
            ("Latest version", entry.latest_version or "-"),
            ("Last updated", _timestamp(entry.latest_file_update) or "-"),
            ("Status", _GROUP_TITLES.get(entry.status, entry.status)),
        ]
        if entry.ignored_version:
            # Say whether the flag is still doing anything, so this pane and the
            # context menu tell the same story about a leftover ignore.
            spent = ignore_is_spent(entry)
            rows.append(
                (
                    "Ignored version",
                    entry.ignored_version
                    + (" (older than the current release; not hiding it)" if spent else ""),
                )
            )
        if entry.forced_version:
            rows.append(("Offered anyway", entry.forced_version))
        if entry.note:
            rows.append(("Your note" + _note_age(entry), entry.note))
        if entry.mo2_note:
            rows.append(("MO2 notes", entry.mo2_note))
        if entry.download is not None:
            rows.append(("Already downloaded", entry.download.file_name))

        theme = self._get_theme()
        label = theme.muted(0.35).name()
        accent = theme.colour(entry.status).name()
        body = "".join(
            f"<tr><td style='padding-right:12px;color:{label}'>{html.escape(k)}</td>"
            # A note is free text and can be several lines; everything else here
            # is a single value, so escaping then restoring the breaks is safe.
            f"<td>{html.escape(v).replace(chr(10), '<br>')}</td></tr>"
            for k, v in rows
        )
        link = html.escape(entry.page_url)
        note = (
            f"<p style='color:{accent}'>{html.escape(entry.message)}</p>"
            if entry.message
            else ""
        )
        self._details_view.setHtml(
            f"<table>{body}</table>{note}<p><a href='{link}'>{link}</a></p>"
        )

    def _render_changelog(self, entry: ModEntry) -> None:
        changelog = entry.changelog or {}
        if not changelog:
            self._changelog_view.setHtml(
                "<p><i>The author has not published a changelog for this mod.</i></p>"
            )
            return

        installed = (entry.installed_version or "").strip().lstrip("vV")
        accent = self._get_theme().colour(ModEntry.UPDATE).name()
        blocks = []
        for version in _sorted_versions(changelog.keys()):
            lines = changelog.get(version) or []
            newer = _is_after(installed, version)
            heading = html.escape(version or "Notes")
            marker = f" <span style='color:{accent}'>(new)</span>" if newer else ""
            # An entry can itself be a multi-line block rather than one bullet.
            entries = [part for line in lines for part in _split_lines(str(line))]
            items = "".join(
                f"<li>{part if _HTML_TAG.search(part) else html.escape(part)}</li>"
                for part in entries
            )
            blocks.append(f"<h3>{heading}{marker}</h3><ul>{items}</ul>")

        self._changelog_view.setHtml("".join(blocks))

    def _visible_categories(self) -> set:
        raw = str(self._setting("file_categories", DEFAULT_FILE_CATEGORIES))
        chosen = {part.strip().upper() for part in raw.split(",") if part.strip()}
        # An empty or unrecognisable setting should not blank the list.
        return chosen or set(_ALL_CATEGORIES)

    def _on_show_all_files(self) -> None:
        entry = self._current_entry()
        if entry is not None and entry.files is not None:
            self._render_files(entry)

    def _render_files(self, entry: ModEntry) -> None:
        self._files_tree.clear()
        self._files_hidden_label.clear()
        files = entry.files or []
        if not files:
            self._use_file_btn.setEnabled(False)
            return

        if entry.picked_file_id is None:
            best = _pick_file(files, entry.latest_version, entry.file_line)
            if best is not None:
                entry.picked_file_id = best.get("file_id")

        installed_ids = set(entry.installed_file_ids)
        if not self._show_all_files.isChecked():
            allowed = self._visible_categories()
            keep = set(installed_ids)
            keep.add(entry.picked_file_id)
            visible = [
                info
                for info in files
                if str(info.get("category_name") or "").upper() in allowed
                # Never hide the file you have or the one about to download,
                # whatever category they happen to sit in.
                or info.get("file_id") in keep
            ]
            if len(visible) < len(files):
                self._files_hidden_label.setText(
                    f"{len(files) - len(visible)} file(s) hidden by category."
                )
            files = visible

        for info in sorted(files, key=_file_sort_key):
            item = QTreeWidgetItem(
                self._files_tree,
                [
                    str(info.get("name") or ""),
                    str(info.get("version") or ""),
                    str(info.get("category_name") or ""),
                    _size(info.get("size_kb")),
                    _timestamp(info.get("uploaded_timestamp")),
                ],
            )
            item.setData(0, _ENTRY_ROLE, info)
            if info.get("file_id") in installed_ids:
                item.setText(0, "• " + item.text(0))
                item.setToolTip(0, "This is the file currently installed.")
            if info.get("file_id") == entry.picked_file_id:
                item.setText(0, "✓ " + item.text(0))
                self._files_tree.setCurrentItem(item)

        _autofit(self._files_tree)

    def _on_file_selected(self) -> None:
        item = self._files_tree.currentItem()
        if item is None:
            self._file_desc.clear()
            self._use_file_btn.setEnabled(False)
            return
        info = item.data(0, _ENTRY_ROLE) or {}
        parts = []
        description = _as_paragraph(str(info.get("description") or ""))
        if description:
            parts.append(description)
        changelog = _as_list(str(info.get("changelog_html") or ""))
        if changelog:
            parts.append(f"<h4>File changelog</h4>{changelog}")
        self._file_desc.setHtml(
            "".join(parts) or "<p><i>No description for this file.</i></p>"
        )
        self._use_file_btn.setEnabled(True)

    def _on_file_context_menu(self, pos) -> None:
        """Right-click a row in the Files tab: download that exact file.

        The button beside the list only *marks* a file as the one to use, so
        the download still comes from the mod list. Downloading straight from
        here skips that round trip -- and passes the file record itself to
        `_queue_downloads`, so an old or optional file the picker would never
        have chosen is the one that gets queued.
        """
        item = self._files_tree.itemAt(pos)
        entry = self._current_entry()
        if item is None or entry is None:
            return
        info = item.data(0, _ENTRY_ROLE) or {}
        if not info.get("file_id"):
            return
        self._files_tree.setCurrentItem(item)

        menu = QMenu(self._files_tree)
        menu.setToolTipsVisible(True)
        chosen: dict = {}

        def add(handler, text: str, tip: str = ""):
            action = menu.addAction(text)
            if tip:
                action.setToolTip(tip)
            chosen[action] = handler

        name = str(info.get("name") or "this file")
        # Say up front whether this file is already on disk. Offering
        # "Download" and then answering "it is already downloaded" leaves the
        # user to find it in MO2's Downloads tab themselves, which for anyone
        # who hides downloads after installing means unhiding them first.
        local = downloads_index.installable(
            self._downloads, entry.mod_id, info.get("file_id")
        )
        if local is not None:
            where = (
                "It is hidden from MO2's Downloads tab, and installing from "
                "here does not need it unhidden."
                if local.hidden
                else "It is already in your downloads folder."
            )
            add(
                lambda: self._install_from_disk(entry, info, local),
                f"Install {local.file_name} from disk",
                f"{where} MO2 runs its normal installer, so any FOMOD still "
                "asks the usual questions.",
            )

        if self._premium is False:
            add(
                lambda: self._open_download_pages([(entry, info)]),
                "Open this file's page on Nexus"
                if local is None
                else "Open this file's page on Nexus to fetch it again",
                "Your account is not Premium, so this opens the file on Nexus "
                "for you to click 'Mod Manager Download'.",
            )
        else:
            add(
                lambda: self._queue_downloads([(entry, info)], force=True),
                f"Download {name}" if local is None else f"Re-download {name}",
                "Send this exact file to MO2's downloads, whatever the mod list "
                "would otherwise have picked."
                if local is None
                else "Fetch it again even though a copy is already on disk.",
            )
        if info.get("file_id") != entry.picked_file_id:
            add(
                self._on_use_file,
                "Use this file for the update",
                "Mark it as the file the mod list downloads when this row is "
                "ticked, without downloading anything now.",
            )

        handler = chosen.get(menu.exec(self._files_tree.viewport().mapToGlobal(pos)))
        if handler is None:
            return
        # Same reason as the mod list's menu: these open a modal dialog and
        # then repaint, which must not happen inside the menu's own exec().
        QTimer.singleShot(0, handler)

    def _on_use_file(self) -> None:
        entry = self._current_entry()
        item = self._files_tree.currentItem()
        if entry is None or item is None:
            return
        info = item.data(0, _ENTRY_ROLE) or {}
        entry.picked_file_id = info.get("file_id")
        self._render_files(entry)

    # -- actions -----------------------------------------------------------

    def _open_page(self) -> None:
        entry = self._current_entry()
        if entry is not None:
            QDesktopServices.openUrl(QUrl(entry.page_url))

    def _open_pages(self, entries: list) -> None:
        urls = _page_urls(entries)
        if len(urls) > _MANY_PAGES:
            answer = QMessageBox.question(
                self,
                "Open on Nexus",
                f"Open {len(urls)} pages in your browser?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        for url in urls:
            QDesktopServices.openUrl(QUrl(url))

    def _on_install(self) -> None:
        self._install_entries(self._checked_entries(_INSTALLABLE))

    def _install_entries(self, entries: list) -> None:
        """Install these rows' already-downloaded archives.

        Split out of `_on_install` so the context menu can install one row
        through exactly the same confirmation, hide-after-install rule and
        `_just_installed` bookkeeping as the button does. A single row that
        skipped any of that would be a second, quietly different install path.
        """
        self._sync_with_mo2()
        listed = {id(e) for e in self._entries}
        targets = [e for e in entries if e.download is not None and id(e) in listed]
        if not targets:
            return

        box = ConfirmListDialog(
            self,
            "Install downloaded archives",
            f"Install {len(targets)} archive(s) already in your downloads folder?",
            ("Mod", "Archive", "Note"),
            [(e.display_name, e.download.file_name, _note_line(e)) for e in targets],
            footer=(
                "MO2 runs its normal installer for each one, so any FOMOD will "
                "still ask you the usual questions."
            ),
            choices=(("install", "Install"), ("cancel", "Cancel")),
            default="install",
            options=(
                (
                    "name",
                    "Mod name:",
                    "Answers MO2's 'Quick Install' window for every mod in this "
                    "list, keeping the name the mod has now.\n"
                    "A FOMOD or any other installer with choices to make still "
                    "opens, with that name already filled in.",
                    _NAME_OPTIONS,
                ),
                (
                    "overwrite",
                    "If the mod already exists:",
                    "Answers MO2's 'Mod Exists' window for every mod in this list.\n"
                    "Merge writes the new files over the old ones and keeps the "
                    "rest.\n"
                    "Replace deletes everything in the mod's folder first, "
                    "including files you added yourself.\n"
                    "MO2's 'Keep Backup' tick stays as you last left it.\n"
                    "If you rename a mod in its installer, MO2 asks as usual.",
                    _OVERWRITE_OPTIONS,
                ),
            ),
        )
        box.exec()
        if box.choice() != "install":
            return
        overwrite, name_choice = box.option("overwrite"), box.option("name")
        _log.info(
            tag(
                f"Installing {len(targets)} archive(s); mod name: {name_choice}, "
                f"mod exists: {overwrite}"
            )
        )

        hide_after = self._hide_downloads_after_install()
        installed, hidden, failed = 0, 0, []
        # Both cover the whole batch, including the gaps between two installs.
        self._lock_mo2()
        focus = self._watch_for_installer_window()
        try:
            for entry in targets:
                self._answers = InstallAnswers(
                    overwrite, name_choice == "keep", entry.display_name
                )
                try:
                    result = self._organizer.installMod(
                        entry.download.path, entry.display_name
                    )
                except Exception as exc:
                    log_exception(_log, f"Install failed for {entry.display_name}", exc)
                    failed.append((entry.display_name, str(exc)))
                    continue
                if result is None:
                    _log.info(tag(f"Install cancelled for {entry.display_name}"))
                    failed.append((entry.display_name, "Installation was cancelled."))
                    continue

                installed += 1
                self._save_installed_mod(result)
                # Remembered because the rescan below reads meta.ini off disk and
                # MO2 has not written this file id there yet. See _seed_installed_ids.
                # Keyed on the mod MO2 says it created, not on the row's own name:
                # its installer lets the user rename, and the rescan will find it
                # under whatever name it now carries.
                if entry.download.file_id:
                    try:
                        name = result.name() or entry.internal_name
                    except Exception:
                        name = entry.internal_name
                    self._just_installed[name] = int(entry.download.file_id)
                _log.info(
                    tag(f"Installed {entry.display_name} from {entry.download.file_name}")
                )
                if hide_after and not entry.download.hidden:
                    # Installing from disk usually means the archive was hidden by
                    # an earlier install already. Rewriting the meta to say so
                    # again would count it as newly hidden in the tally below.
                    error = downloads_index.hide(entry.download)
                    if error:
                        _log.warning(tag(f"Could not hide download: {error}"))
                        failed.append((entry.display_name, f"Installed, but {error}"))
                    else:
                        hidden += 1

        finally:
            focus.stop()
            self._unlock_mo2()
            self._raised_window = None
            self._answers = InstallAnswers()

        # MO2's own installer windows bring MO2 forward with them.
        self.bring_to_front()

        if failed:
            self._confirm_list(
                "Some installs did not finish",
                f"Installed {installed} archive(s). {len(failed)} did not finish.",
                ("Mod", "What happened"),
                failed,
                choices=(("close", "Close"),),
                default="close",
            )
        else:
            note = f"Installed {installed} archive(s)."
            if hidden:
                note += f" Hid {hidden} download(s), as MO2's settings ask."
            self._status_label.setText(note)

        if installed:
            self._start_scan(deep=False)

    def _save_installed_mod(self, mod) -> None:
        """Have MO2 write a mod's meta.ini as soon as it is installed.

        `installMod` returns with the new Nexus file id in memory only
        (organizercore.cpp, installArchive). The next install re-reads every
        mod from disk, and if that comes before MO2's own save the id is lost
        for good. Storing a plugin setting saves the whole file at once
        (modinforegular.cpp, setPluginSetting), so the note is stored again
        unchanged.
        """
        try:
            note = mod.pluginSettings(self._plugin_name).get(NOTE_SETTING)
            mod.setPluginSetting(self._plugin_name, NOTE_SETTING, note or "")
        except Exception as exc:
            _log.warning(tag(f"Could not save an installed mod's meta.ini: {exc}"))

    def _install_from_disk(self, entry, info: dict, found) -> None:
        """Install one archive already on disk, without a download or a rescan first.

        The point of the whole plugin is to save a round trip, and the round
        trip this removes is the worst one left: find the mod, discover the
        file is already downloaded, close the window, open MO2's Downloads tab,
        unhide the archive MO2 hid when it was installed, and find it again.
        `installMod` takes a path, so none of that is necessary.
        """
        entry.download = found
        entry.picked_file_id = info.get("file_id")
        if info:
            entry.latest_file = info
        _log.info(
            tag(
                f"Installing {found.file_name} from disk for {entry.display_name}"
                + (" (hidden in MO2's Downloads tab)" if found.hidden else "")
            )
        )
        self._install_entries([entry])

    def _reuse_downloaded(self, plan: list) -> list:
        """Offer the copy on disk before fetching a file again.

        The scan already does this for the file it picked itself, through
        `note_download`. It cannot do it for a file chosen by hand afterwards:
        picking an older or optional upload in the Files tab and downloading it
        asks for an exact file id the scan never looked up, and MO2's downloads
        folder is indexed by exactly that. So check here, where every path that
        queues anything passes through.

        Returns what is left to download. Anything reused is moved onto the
        install queue instead, which is where a scan would have put it.
        """
        if not self._downloads:
            return plan

        local, remaining = partition_by_local_copy(plan, self._downloads)
        if not local:
            return plan

        rows = []
        for e, info, found in local:
            state = ""
            if found.hidden:
                state = "Hidden by MO2 after an earlier install"
            elif not found.usable:
                state = "MO2 has installed this archive before"
            rows.append((e.display_name, found.file_name, state, _note_line(e)))

        choice = self._confirm_list(
            "Already in your downloads",
            f"{len(local)} of these file(s) are already on disk. Install them "
            "from there instead of downloading again?",
            ("Mod", "Archive", "State", "Note"),
            rows,
            choices=(
                ("install", "Install from disk"),
                ("download", "Download again"),
                ("cancel", "Cancel"),
            ),
            default="install",
        )
        if choice == "download":
            return plan
        if choice != "install":
            return []

        targets = []
        for entry, info, found in local:
            entry.download = found
            entry.picked_file_id = info.get("file_id")
            entry.latest_file = info
            targets.append(entry)
            _log.info(
                tag(
                    f"Installing {found.file_name} from disk for "
                    f"{entry.display_name} rather than downloading it again"
                )
            )
        self._install_entries(targets)
        return remaining

    def _open_download_pages(self, plan: list) -> None:
        """Free-account path: open each file's Nexus page in the browser.

        Deep-links the Files tab and the file itself, so the user lands on the
        row with the 'Mod Manager Download' button rather than on the
        description. Clicking it hands MO2 an ``nxm://`` link carrying the key
        and expiry that a free account's download needs -- the same route MO2's
        own "Query info" uses, and the only one it accepts without Premium.
        """
        choice = self._confirm_list(
            "Open download pages",
            "Your Nexus account is not Premium, so Nexus will not hand this "
            f"window a download link. Open {len(plan)} mod page(s) in your "
            "browser instead?",
            _FILE_HEADERS,
            _file_rows(plan),
            footer=(
                "On each page, click 'Mod Manager Download'. MO2 catches the "
                "link and this window follows the download from there, exactly "
                "as it would for a Premium account."
            ),
            choices=(("open", "Open pages"), ("cancel", "Cancel")),
            default="open",
        )
        if choice != "open":
            return

        for entry, info in plan:
            url = entry.page_url
            file_id = info.get("file_id")
            if file_id:
                url = f"{url}?tab=files&file_id={int(file_id)}"
            _log.info(
                tag(f"Opening {url} for {entry.display_name} (free account)")
            )
            QDesktopServices.openUrl(QUrl(url))

        self._status_label.setText(
            f"Opened {len(plan)} page(s). Click 'Mod Manager Download' on each; "
            "this window picks the download up from MO2."
        )

    def _hide_downloads_after_install(self) -> bool:
        """Whether to hide a download once this window installs it.

        MO2 applies its own preference only on the Downloads-tab install path
        (``organizercore.cpp:911``). The archive install that plugins get goes
        through ``installArchive``, which marks the download installed but
        never hides it -- so decide here, following MO2 unless the plugin
        setting overrides it.
        """
        choice = str(self._setting("hide_downloads_after_install", "auto")).lower()
        if choice == "always":
            return True
        if choice == "never":
            return False

        path = os.path.join(self._organizer.basePath(), "ModOrganizer.ini")
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                section = ""
                for line in handle:
                    stripped = line.strip()
                    if stripped.startswith("["):
                        section = stripped.lower()
                        continue
                    if section != "[settings]" or "=" not in stripped:
                        continue
                    key, _, value = stripped.partition("=")
                    if key.strip().lower() == "autohide_downloads":
                        return value.strip().strip('"').lower() == "true"
        except OSError:
            return False
        return False

    def _on_download(self) -> None:
        self._download_entries(self._checked_entries(_DOWNLOADABLE))

    def _download_entries(self, targets: list) -> None:
        """Download the newest wanted file for each of these rows.

        Split out of `_on_download` for the context menu, which hands in one
        row. The file-list fetch below is the reason a row cannot just call
        `_start_downloads`: a mod the user never selected has no `files` yet.
        """
        if not targets:
            return

        missing = [e for e in targets if e.files is None]
        if missing:
            self._status_label.setText(
                f"Fetching file lists for {len(missing)} mod(s)..."
            )
            self._set_busy(True)
            remaining = {"count": len(missing)}

            def on_files(response, entry=None):
                _, _, mod_id = response.tag
                for candidate in missing:
                    if candidate.mod_id == mod_id:
                        candidate.files = (
                            (response.data or {}).get("files", []) if response.ok else []
                        )
                remaining["count"] -= 1
                if remaining["count"] <= 0:
                    self._set_busy(False)
                    self._start_downloads(targets)

            for entry in missing:
                self._client.mod_files(entry.domain, entry.mod_id, on_files)
            return

        self._start_downloads(targets)

    def _start_downloads(self, targets: list) -> None:
        plan = []
        skipped = []
        for entry in targets:
            info = (
                _file_by_id(entry.files, entry.picked_file_id)
                or entry.latest_file
                or _pick_file(entry.files, entry.latest_version, entry.file_line)
            )
            if info is None:
                skipped.append(entry.display_name)
                continue
            plan.append((entry, info))

        self._queue_downloads(plan, skipped)

    def _queue_downloads(self, plan: list, skipped: list = (), force: bool = False) -> None:
        """Confirm and hand a list of (entry, file record) pairs to MO2.

        Takes the pairs rather than the rows so the Files tab can queue one
        *named* file -- picking a file there and downloading it are the same
        action, and routing that through `_start_downloads` would re-derive the
        choice from `picked_file_id` and hand back whatever it preferred.
        """
        skipped = list(skipped)
        if not plan:
            QMessageBox.information(
                self,
                "Nothing to download",
                "No downloadable files were found for the selected mods.",
            )
            return

        # `force` comes from a menu item that already said "Re-download", so
        # asking again would be asking twice. Emptying the plan otherwise means
        # every file was already on disk and has been dealt with, which
        # `_reuse_downloaded` reports itself; falling through would claim
        # nothing was found.
        if not force:
            plan = self._reuse_downloaded(plan)
            if not plan:
                return

        # Nexus hands direct download links to Premium accounts only. MO2 asks
        # for one anyway and, when the account is free and no nxm:// key came
        # with the request, logs a warning and returns without starting or
        # failing anything (`nexusinterface.cpp:955`) -- the reserved download
        # sits pending forever and this window is never told. So on a free
        # account do not queue at all: send the user to the page, which is the
        # only way MO2 ever gets a usable key.
        if self._premium is False:
            self._open_download_pages(plan)
            return

        # The note earns its keep here more than anywhere else: a mod ignored
        # for a reason comes back into Updates the moment the author ships
        # anything newer, and this is the last screen before it downloads.
        choice = self._confirm_list(
            "Start downloads",
            f"Send {len(plan)} download(s) to MO2?",
            _FILE_HEADERS,
            _file_rows(plan),
            footer=(
                f"No file could be chosen for: {', '.join(skipped)}"
                if skipped
                else ""
            ),
            choices=(("download", "Download"), ("cancel", "Cancel")),
            default="download",
        )
        if choice != "download":
            return

        manager = self._organizer.downloadManager()
        started, failed = 0, []
        for entry, info in plan:
            file_id = info.get("file_id")
            try:
                download_id = _start_nexus_download(
                    self._organizer, manager, entry.domain, int(entry.mod_id), int(file_id)
                )
            except _OtherGameDownload:
                failed.append(
                    (
                        entry.display_name,
                        f"MO2 2.5.2 cannot fetch files from the {entry.domain} Nexus "
                        "page for a plugin in this instance. Use 'Open on Nexus' and "
                        "click 'Mod Manager Download', or update to MO2 2.5.3.",
                    )
                )
                continue
            except Exception as exc:
                log_exception(_log, f"Download failed to start for {entry.display_name}", exc)
                failed.append((entry.display_name, str(exc)))
                continue

            if download_id is None:
                _log.info(
                    tag(
                        f"Queued download: {entry.display_name} -> {info.get('name')} "
                        f"({entry.domain}/{entry.mod_id} file {file_id})"
                    )
                )
                started += 1
                entry.status = ModEntry.DOWNLOADING
                entry.message = "Queued in MO2's Downloads tab."
                self._in_flight_by_file[int(file_id)] = (entry, info)
                continue

            # MO2 returns 0 when the download never got queued -- a collection
            # link, or a file for a different game (downloadmanager.cpp:745).
            if not download_id:
                _log.warning(
                    tag(
                        f"MO2 declined to queue {entry.domain}/{entry.mod_id} file "
                        f"{file_id} for {entry.display_name}"
                    )
                )
                failed.append((entry.display_name, "MO2 did not queue the download."))
                continue

            _log.info(
                tag(
                    f"Queued download {download_id}: {entry.display_name} -> "
                    f"{info.get('name')} ({entry.domain}/{entry.mod_id} file {file_id})"
                )
            )
            started += 1
            entry.status = ModEntry.DOWNLOADING
            entry.message = "Queued in MO2's Downloads tab."
            self._in_flight[int(download_id)] = (entry, info)

        self._populate(self._entries)

        if failed:
            self._confirm_list(
                "Some downloads did not start",
                f"Started {started} download(s). {len(failed)} did not start.",
                ("Mod", "What happened"),
                failed,
                footer=(
                    "If your Nexus account is not Premium, use 'Open on Nexus' "
                    "and click 'Mod Manager Download' instead."
                ),
                choices=(("close", "Close"),),
                default="close",
            )
        else:
            self._status_label.setText(
                f"Sent {started} download(s) to MO2. This window follows them from here."
            )

    # -- confirmations -----------------------------------------------------

    def _confirm_list(
        self,
        title: str,
        summary: str,
        headers,
        rows,
        footer: str = "",
        choices=(),
        default: str = "",
    ) -> str:
        """Ask, listing the rows in a table that scrolls. Returns the key pressed."""
        box = ConfirmListDialog(
            self, title, summary, headers, rows, footer, choices, default
        )
        box.exec()
        return box.choice()

    # -- installer focus ---------------------------------------------------

    def bring_to_front(self) -> None:
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()

    def _lock_mo2(self) -> None:
        """Block MO2's window and this one until `_unlock_mo2`.

        `installMod` runs MO2's event loop, and MO2 rebuilds its mod list after
        each install, so a mod removed or a profile switched part way through a
        batch would change what the rest of it installs into. A modal window
        that is never drawn blocks both. MO2's installers open after it, so
        they still take input.
        """
        lock = QDialog(self)
        lock.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        lock.setWindowModality(Qt.WindowModality.ApplicationModal)
        lock.show()
        self._install_lock = lock

    def _unlock_mo2(self) -> None:
        lock, self._install_lock = self._install_lock, None
        if lock is not None:
            lock.hide()
            lock.deleteLater()

    def _watch_for_installer_window(self) -> QTimer:
        """Raise MO2's installer for as long as `installMod` is running.

        MO2 constructs the FOMOD dialog with no parent
        (`installer_fomod/src/installerfomod.cpp:218`) and shows it with
        `exec()`, so nothing keeps it in front of MO2 or of this window. If
        either ends up over it, neither can be used until it is answered. `exec()` runs a nested event loop, so a timer
        started here keeps firing while `installMod` blocks, and by the time it
        does the installer is the application's modal widget.

        The caller stops it. Every window MO2 opens during an install is worth
        raising, not only the FOMOD one, so it runs across the whole batch.
        """
        timer = QTimer(self)
        timer.setInterval(_INSTALLER_FOCUS_MS)
        timer.timeout.connect(self._raise_installer_window)
        timer.start()
        return timer

    def _raise_installer_window(self) -> None:
        """Bring MO2's installer to the front, and back there if it gets covered."""
        window = QApplication.activeModalWidget()
        if window is None or window is self or window is self._install_lock:
            return
        if self._answer_installer(window):
            return
        # Raising on every tick would fight the user, who is entitled to put a
        # screenshot or a readme in front of the installer while deciding. MO2
        # and this window are different: both are locked, so neither is any use
        # in front of it.
        if window is self._raised_window and not self._is_covered(window):
            return
        self._raised_window = window
        try:
            window.raise_()
            window.activateWindow()
        except Exception as exc:
            _log.debug(tag(f"Could not raise the installer window: {exc}"))

    def _is_covered(self, window) -> bool:
        """Whether MO2 or this window is over the installer while the user is in MO2."""
        try:
            blocked = {
                int(w.winId()) for w in (self, self._mo2_window) if w is not None
            }
            handle = int(window.winId())
            # The installer can hold the focus and still be out of sight.
            return _foreground_window() in blocked | {handle} and _is_below(
                handle, blocked
            )
        except Exception as exc:
            _log.debug(tag(f"Could not read the window order: {exc}"))
            return False

    def _answer_installer(self, window) -> bool:
        """Press the chosen button on MO2's name and "Mod Exists" windows.

        `installMod` takes neither choice, so the window's own button is the
        only way to give one. Anything not recognised is left on screen for the
        user to answer.
        """
        try:
            if window.objectName() == _OVERWRITE_DIALOG:
                button_name = self._answers.take_overwrite()
                button = (
                    window.findChild(QPushButton, button_name) if button_name else None
                )
            else:
                field = window.findChild(QComboBox, _INSTALLER_NAME_FIELD)
                if field is None:
                    return False
                button = None
                # Filled on every installer, so that Replace or Merge can answer
                # the "Mod Exists" window that follows. Only Quick Install is
                # pressed: the others hold choices that are the user's to make.
                name = self._answers.take_name()
                if name:
                    field.setCurrentText(name)
                    if window.objectName() == _QUICK_INSTALL_DIALOG:
                        button = window.findChild(QPushButton, _QUICK_INSTALL_BUTTON)
                self._answers.saw_name(field.currentText())

            self._log_installer_window(window, button)
            if button is None:
                return False
            button.click()
            return True
        except Exception as exc:
            _log.warning(tag(f"Could not answer MO2's installer window: {exc}"))
            return False

    def _log_installer_window(self, window, button) -> None:
        """Record each MO2 window met during an install once, and what it got."""
        if window is self._logged_window:
            return
        self._logged_window = window
        kind = window.objectName() or type(window).__name__
        answers = self._answers
        if button is not None:
            outcome = f"pressed {button.objectName()}"
        elif kind == _OVERWRITE_DIALOG and answers.wanted_overwrite:
            outcome = (
                f"left to the user: the installer showed the name "
                f"'{answers.seen_name}'"
            )
        else:
            outcome = "left to the user"
        _log.info(
            tag(f"Installing {answers.expected_name}: MO2 opened {kind}, {outcome}")
        )

    # -- teardown ----------------------------------------------------------

    def reject(self):
        if self._closed:
            return
        # MO2's download handlers cannot be unregistered, so mark the window
        # gone and let them return early rather than touch dead widgets.
        self._closed = True
        self._save_geometry()
        self._in_flight.clear()
        self._in_flight_by_file.clear()
        if self._client is not None:
            self._client.cancel()
        self._cache.save()
        super().reject()
        self.deleteLater()


# -- helpers ---------------------------------------------------------------


def _foreground_window() -> int:
    """The handle of the window the user is in, in any program."""
    user32 = ctypes.WinDLL("user32")
    user32.GetForegroundWindow.restype = ctypes.c_void_p
    return user32.GetForegroundWindow() or 0


def _is_below(handle: int, others: set) -> bool:
    """Whether any of `others` is in front of `handle` on the desktop."""
    user32 = ctypes.WinDLL("user32")
    user32.GetWindow.argtypes = (ctypes.c_void_p, ctypes.c_uint)
    user32.GetWindow.restype = ctypes.c_void_p
    above = user32.GetWindow(handle, 3)  # GW_HWNDPREV
    while above:
        if above in others:
            return True
        above = user32.GetWindow(above, 3)
    return False


class InstallAnswers:
    """What to answer MO2's own windows during one install.

    Replace deletes a mod's folder, and that window does not say which mod it
    is about. Every installer lets the user type another name, so the last name
    seen in one has to be the mod this install was started for. If it is not,
    the answer was given about a different mod and the user is asked.

    Each is given once: a second window in the same install means the first
    answer did not settle it.
    """

    def __init__(
        self, overwrite: str = "ask", keep_name: bool = False, mod_name: str = ""
    ):
        self._overwrite_choice = overwrite
        self._button = _OVERWRITE_BUTTONS.get(overwrite, "")
        self._keep_name = keep_name
        self._expected = mod_name
        self._seen = mod_name

    def saw_name(self, name: str) -> None:
        self._seen = str(name)

    @property
    def expected_name(self) -> str:
        return self._expected

    @property
    def seen_name(self) -> str:
        return self._seen

    @property
    def wanted_overwrite(self) -> bool:
        """Whether an answer for "Mod Exists" was chosen at all."""
        return bool(_OVERWRITE_BUTTONS.get(self._overwrite_choice, ""))

    def take_name(self) -> str:
        """The name to accept on the Quick Install window, or '' to ask."""
        keep, self._keep_name = self._keep_name, False
        return self._expected if keep else ""

    def take_overwrite(self) -> str:
        """The button to press on the "Mod Exists" window, or '' to ask."""
        button, self._button = self._button, ""
        if self._seen.strip().lower() != self._expected.strip().lower():
            return ""
        return button


def _page_urls(entries: list) -> list:
    """Each Nexus page once, since several mods can come from the same one."""
    return list(dict.fromkeys(entry.page_url for entry in entries))


# A note the user wrote, marked so it is not read as something the scan said.
_NOTE_MARK = "✎"
# Notes are free text and the columns size to their widest cell, so one essay
# would widen the Notes column for all thousand rows. The full text is on the
# row's tooltip and in the Details pane.
_NOTE_LIMIT = 70


def partition_by_local_copy(plan: list, downloads: dict) -> tuple:
    """Split (entry, file record) pairs by whether the archive is already on disk.

    Returns ``(local, remaining)``. The split is on whether there is an archive
    to install, not on whether MO2 considers it pending. An archive MO2 marked
    installed and then hid is still on disk and still installable, and for
    anyone who hides downloads after installing that is the usual state rather
    than the exception.
    """
    local, remaining = [], []
    for entry, info in plan:
        found = downloads_index.installable(
            downloads, entry.mod_id, info.get("file_id")
        )
        if found is None:
            remaining.append((entry, info))
        else:
            local.append((entry, info, found))
    return local, remaining


def ignore_is_spent(entry) -> bool:
    """True when a mod carries an ignore flag that is no longer hiding anything.

    MO2's flag names one *specific* version, so `is_ignored` stops honouring it
    the moment the page moves past it -- Cyberpunk Ultra Plus sits at
    ``ignoredVersion=6.2.2.0`` with the page on 9.1.5.0 and is correctly listed
    as an update. Offering "clear the ignore flag" on that row with no
    qualifier reads as though the update were being suppressed, which is the
    bug this answers.

    A flag the user has overridden with 'Download ... anyway' is *not* spent:
    it would still apply if the override were dropped, and 'Respect MO2's
    ignore flag again' drops it.
    """
    if not (entry.ignored_version or "").strip():
        return False
    if (entry.forced_version or "").strip():
        return False
    return entry.status != ModEntry.IGNORED


def fit_to_screen(available_width: int, available_height: int) -> tuple:
    """The default window size for a screen with this much usable room.

    A share of the screen rather than a pixel size: 1600x1000 is comfortable at
    1440p, off-screen on a 1366x768 laptop and postage-stamp sized on 4K. The
    minimum still wins on a screen too small for it -- a window that cannot
    show its columns is worse than one that overhangs, and Qt lets the user
    move that.
    """
    wide, tall = _DEFAULT_SCREEN_SHARE
    width = max(_MIN_SIZE[0], int(available_width * wide))
    height = max(_MIN_SIZE[1], int(available_height * tall))
    return (
        min(width, max(available_width, _MIN_SIZE[0])),
        min(height, max(available_height, _MIN_SIZE[1])),
    )


def fit_confirmation(
    available_width: int,
    available_height: int,
    wanted_width: int,
    wanted_height: int,
) -> tuple:
    """A confirmation's size: what its list asks for, inside what the screen has.

    The floor is applied first and the screen's share second, so on a screen
    too small for the floor the screen still wins. That order matters: a
    confirmation that overhangs loses its buttons, which sit at the bottom
    edge.
    """
    wide, tall = _CONFIRM_SCREEN_SHARE
    width = max(wanted_width, _CONFIRM_MIN_SIZE[0])
    height = max(wanted_height, _CONFIRM_MIN_SIZE[1])
    return (
        min(width, max(int(available_width * wide), 1)),
        min(height, max(int(available_height * tall), 1)),
    )


def parse_geometry(raw) -> Optional[tuple]:
    """``"x,y,w,h"`` back into four ints, or None if it is not that."""
    parts = str(raw or "").split(",")
    if len(parts) != 4:
        return None
    try:
        return tuple(int(part.strip()) for part in parts)
    except ValueError:
        return None


def _note_age(entry) -> str:
    """" on <version>", when the note was written about something else.

    Saying which release a note was written about matters most exactly when it
    no longer matches: "needs another mod I don't want" was true of 2.0 and
    says nothing about the 2.1 that has since replaced it.
    """
    if not entry.note_version or not entry.latest_version:
        return ""
    if versions_match(entry.note_version, entry.latest_version):
        return ""
    return f" on {entry.note_version}"


def _note_label(entry) -> str:
    """The user's note as one line, marked, and dated when it has gone stale."""
    if not entry.note:
        return ""

    return f"{_NOTE_MARK}{_note_age(entry)} {_shorten(entry.note)}"


def _mo2_tooltip(entry) -> str:
    """What MO2's mod list shows on hover: the short note, then the long one.

    The long note keeps its formatting, as it does there (modlist.cpp,
    FLAG_NOTES). The short one is plain text, so it is escaped.
    """
    short = f"<p><i>{html.escape(entry.mo2_comment)}</i></p>" if entry.mo2_comment else ""
    return short + entry.mo2_notes_html


def _mo2_line(entry) -> str:
    """MO2's notes on one line, with a bar where each line ended."""
    return " | ".join(entry.mo2_note.split("\n"))


def _shorten(note: str) -> str:
    """A note as one line, cut to what a column can hold."""
    text = " ".join(note.split())
    if len(text) > _NOTE_LIMIT:
        text = text[: _NOTE_LIMIT - 1].rstrip() + "…"
    return text


def _file_rows(plan: list) -> list:
    """`_FILE_HEADERS` rows for a list of (entry, file record) pairs."""
    return [
        (
            entry.display_name,
            info.get("name") or "",
            info.get("version") or "?",
            _size(info.get("size_kb")),
            _note_line(entry),
        )
        for entry, info in plan
    ]


def _note_line(entry) -> str:
    """The user's note and MO2's, as one whole line, for a confirmation list.

    Not shortened the way the Notes column is: a confirmation sizes its columns
    to their content and scrolls sideways, and this is the last chance to read
    the reason before acting against it.
    """
    parts = []
    if entry.note:
        parts.append(f"{_NOTE_MARK}{_note_age(entry)} {' '.join(entry.note.split())}")
    if entry.mo2_note:
        parts.append(f"MO2: {_mo2_line(entry)}")
    return "   ".join(parts)


def _notes_cell(entry) -> str:
    """The Notes column: what the user wrote, then what the scan found.

    The user's words come first because the scan's are boilerplate -- every row
    in the Ignored group says the same sentence -- and a column you skim is one
    where the distinctive part has to be at the left edge.
    """
    return "   ".join(part for part in (_note_label(entry), entry.message) if part)


def _matches(entry, terms: list) -> bool:
    """Whether a row answers to every word typed in the filter box.

    Searches everything on the row that carries words -- the mod name, the file
    line, the Nexus page name, the scan's own note, the user's and MO2's. Versions are
    deliberately left out: typing "1.2" to find a mod would otherwise match
    every row that happens to sit on that version.
    """
    if entry is None:
        return False
    haystack = " ".join(
        (
            entry.display_name,
            entry.row_label,
            entry.message,
            entry.nexus_name,
            entry.note,
            entry.mo2_note,
        )
    ).lower()
    return all(term in haystack for term in terms)


def _version_key(version: str) -> tuple:
    parts = []
    for chunk in str(version).replace("-", ".").replace("_", ".").split("."):
        digits = "".join(c for c in chunk if c.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts) or (0,)


def _sorted_versions(versions) -> list:
    return sorted(versions, key=lambda v: _version_key(v.lstrip("vV")), reverse=True)


def _is_after(installed: str, version: str) -> bool:
    if not installed:
        return True
    return _version_key(version.lstrip("vV")) > _version_key(installed)


def _file_sort_key(info: dict) -> tuple:
    return (
        _CATEGORY_RANK.get(str(info.get("category_name") or "").upper(), 5),
        -int(info.get("uploaded_timestamp") or 0),
    )


def _file_by_id(files, file_id):
    if not files or file_id is None:
        return None
    for info in files:
        if info.get("file_id") == file_id:
            return info
    return None


def _pick_file(files, latest_version: str, file_line: str = ""):
    """Best guess at the file to offer.

    When the mod's file line is known, stay inside it -- downloading the page's
    main file for a mod installed from an addon would be wrong.
    """
    if not files:
        return None

    if file_line:
        in_line = [f for f in files if str(f.get("name") or "") == file_line]
        if in_line:
            files = in_line

    usable = [
        f
        for f in files
        if str(f.get("category_name") or "").upper() not in _SUPERSEDED
    ] or list(files)

    exact = [
        f
        for f in usable
        if latest_version
        and str(f.get("version") or "").lstrip("vV") == str(latest_version).lstrip("vV")
    ]
    pool = exact or usable

    primary = [f for f in pool if f.get("is_primary")]
    if primary:
        return sorted(primary, key=_file_sort_key)[0]

    return sorted(pool, key=_file_sort_key)[0]
