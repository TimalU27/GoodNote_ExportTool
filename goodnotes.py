"""Goodnotes Web automation engine (Playwright, sync API).

Same flow as the original Node script, with the fixes discovered during
debugging:
- folders AND notebooks need DOUBLE-CLICK to open (single click only selects)
- cycle protection (visited paths), max depth, navigation signature check
- exports wait for UI readiness (timeouts are ceilings), not fixed sleeps
- consecutive notebooks in the same folder reuse the open folder view
"""
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

BASE_URL = "https://web.goodnotes.com/home"
LOGIN_URL = "https://web.goodnotes.com/login"

DOCUMENT_SELECTOR = "[id^='libraryDocumentNotebookId-'], [id^='libraryDocumentFolderId-']"
NOTEBOOK_SELECTOR = "[id^='libraryDocumentNotebookId-']"
FOLDER_SELECTOR = "[id^='libraryDocumentFolderId-']"
GRID_SELECTOR = "[data-testid='libraryViewDocumentGrid']"
LOADING_SELECTOR = "[data-testid='libraryViewLoadingView']"
BACK_BUTTON = "#libraryBreadcrumbsBackButton"
SHARE_BUTTON = "#exportAndShareButton"
EXPORT_PDF_BUTTON = "#exportAsPdf"
EDITOR_BACK_BUTTON = "#editorBackButton"

TIMEOUT_GENERAL = 3_600_000  # 1h per download (large notebooks)
TIMEOUT_LOGIN = 180_000
TIMEOUT_LONG = 120_000
TIMEOUT_SHORT = 5_000

# Goodnotes Web selectors for the "Export All Pages" dialog. The dialog
# container uses an id; its controls use data-testid.
PDF_DIALOG = "#pdf-export-dialog"
PDF_FILE_NAME = "[data-testid='pdf-export-file-name']"
PDF_PAGE_RANGE_ROW = "[data-testid='pdf-export-page-range-row']"
PDF_PAGE_ALL_RADIO = "input[name='export-page-range-mode'][value='all']"
PDF_PAGE_APPLY = "[data-testid='pdf-export-page-range-apply']"
PDF_QUALITY_ROW = "[data-testid='pdf-export-file-quality-row']"
PDF_QUALITY_BACK = "[data-testid='pdf-export-file-quality-back']"
PDF_FORMAT_ROW = "[data-testid='pdf-export-format']"
PDF_FORMAT_BACK = "[data-testid='pdf-export-format-back']"
PDF_SEARCHABLE = "[data-testid='pdf-export-searchable-handwriting']"
PDF_EXPORT_BUTTON = "[data-testid='pdf-export-confirm']"
PDF_CANCEL = "[data-testid='pdf-export-cancel']"

FILE_QUALITY_LABELS = {"best": "Best", "medium": "Medium", "lowest": "Lowest"}
PDF_FORMAT_LABELS = {"flattened": "Flattened", "editable": "Editable"}

# Fixed waits are only used by the scanner. Export navigation is event-driven
# with these timeouts acting as ceilings, not minimum sleeps.
WAIT_HOME_LOAD = 10      # scan/fallback re-navigation only
WAIT_FOLDER_LOAD = 5     # fallback re-navigation only
WAIT_SCAN_LOAD = 3       # scan folder transition only
LIBRARY_READY_TIMEOUT = 60_000
FOLDER_OPEN_TIMEOUT = 15_000
EDITOR_READY_TIMEOUT = 30_000
SHARE_MENU_TIMEOUT = 5_000
FOLDER_REUSE_TIMEOUT = 30_000

LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--disable-setuid-sandbox",
]
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# --- Fail-safe for wedged exports -----------------------------------------
# Goodnotes sometimes leaves an export half-done (dialog closed, no download,
# page unresponsive). Playwright calls then block forever, so the browser is
# recycled from a watchdog thread instead of waiting for a timeout that never
# comes. "Progress" is either a step boundary (touch) or bytes growing in
# Playwright's downloads folder, so a slow-but-working export is never killed.
DEFAULT_STALL_TIMEOUT = 120.0   # seconds without progress -> recycle browser
STALL_POLL_INTERVAL = 2.0       # how often the watchdog looks
STALL_KILL_GRACE = 90.0         # after the kill, wait this long for Playwright to unwind
MAX_STALL_RETRIES = 2           # extra attempts for one notebook after a stall
MAX_CONSECUTIVE_FAILURES = 3    # failures in a row -> recycle browser


def sanitize_filename(name: str) -> str:
    """Make a notebook title safe as a Windows file name."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip()
    cleaned = cleaned.rstrip(". ")  # Windows dislikes trailing dots/spaces
    return cleaned or "Untitled"


def _launch_context(p, user_data_dir: str, downloads_path: str | None = None):
    kwargs = {}
    if downloads_path:
        Path(downloads_path).mkdir(parents=True, exist_ok=True)
        kwargs["downloads_path"] = str(downloads_path)
    return p.chromium.launch_persistent_context(
        user_data_dir,
        headless=False,
        args=LAUNCH_ARGS,
        user_agent=USER_AGENT,
        viewport={"width": 1366, "height": 768},
        accept_downloads=True,
        **kwargs,
    )


def _browser_pids(user_data_dir: str) -> list[int]:
    """PIDs of the Chromium processes using this profile directory."""
    if os.name != "nt":
        try:
            out = subprocess.run(
                ["pgrep", "-f", str(user_data_dir)],
                capture_output=True, text=True, timeout=20,
            ).stdout
            return [int(x) for x in out.split() if x.strip().isdigit()]
        except Exception:
            return []
    # Match on the profile path: Playwright starts Chrome with
    # --user-data-dir=<profile>, so this never touches the user's own Chrome.
    pattern = "*" + str(user_data_dir).replace("'", "''") + "*"
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
        f"Where-Object {{ $_.CommandLine -like '{pattern}' }} | "
        "Select-Object -ExpandProperty ProcessId"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True, text=True, timeout=30,
        ).stdout
    except Exception:
        return []
    return [int(x) for x in out.split() if x.strip().isdigit()]


def _kill_browser(user_data_dir: str) -> None:
    """Force-kill the browser that is using this profile (no-op if gone)."""
    for pid in _browser_pids(user_data_dir):
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True, timeout=20)
            else:
                subprocess.run(["kill", "-9", str(pid)],
                               capture_output=True, timeout=20)
        except Exception:
            pass


def _download_bytes(downloads_path) -> int:
    """Total size of files in Playwright's downloads folder (0 if unreadable)."""
    if not downloads_path:
        return 0
    total = 0
    try:
        for entry in Path(downloads_path).iterdir():
            try:
                total += entry.stat().st_size
            except OSError:
                pass
    except OSError:
        pass
    return total


class _StallWatch:
    """Recycle the browser when an export stops making progress.

    The watchdog thread watches two signals:

    - ``touch()`` calls from the export loop (one per navigation/export step)
    - the size of Playwright's downloads folder (a download that is still
      being written counts as progress)

    When neither moves for ``stall`` seconds the browser process tree is
    killed. That makes the blocked Playwright call raise instead of hanging
    forever; ``export_selection`` then launches a fresh browser and retries the
    notebook. If even the kill fails to unblock Playwright, ``on_fatal`` (when
    given) is called so the caller can stop cleanly instead of hanging.
    """

    def __init__(
        self,
        user_data_dir,
        downloads_path,
        log=print,
        stall: float = DEFAULT_STALL_TIMEOUT,
        poll: float = STALL_POLL_INTERVAL,
        kill=None,
        clock=time.monotonic,
        grace: float = STALL_KILL_GRACE,
        on_fatal=None,
    ):
        self._user_data_dir = str(user_data_dir)
        self._downloads_path = downloads_path
        self._log = log
        self._stall = float(stall)
        self._poll = max(0.01, float(poll))
        self._kill = kill or _kill_browser
        self._clock = clock
        self._grace = float(grace)
        self._on_fatal = on_fatal
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._last = self._clock()
        self._bytes = _download_bytes(self._downloads_path)
        self.stalled = False

    # -- signals from the export thread
    def touch(self, why: str = "") -> None:
        with self._lock:
            self._last = self._clock()

    def reset(self) -> None:
        """Start a fresh window (new notebook / new browser)."""
        with self._lock:
            self._last = self._clock()
            self._bytes = _download_bytes(self._downloads_path)
            self.stalled = False

    def idle_seconds(self) -> float:
        with self._lock:
            return self._clock() - self._last

    # -- lifecycle
    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="export-stall-watch", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        killed_at = None
        while not self._stop.wait(self._poll):
            current = _download_bytes(self._downloads_path)
            with self._lock:
                if current != self._bytes:
                    self._bytes = current
                    self._last = self._clock()
                idle = self._clock() - self._last
                already = self.stalled
            if idle < self._stall:
                killed_at = None
                continue
            if not already:
                with self._lock:
                    self.stalled = True
                self._log(
                    f"STALL: no export progress for {idle:.0f}s "
                    f"(limit {self._stall:.0f}s) - closing the browser"
                )
                try:
                    self._kill(self._user_data_dir)
                except Exception as exc:
                    self._log(f"  could not close the browser: {exc}")
                killed_at = self._clock()
                continue
            if killed_at is not None and self._clock() - killed_at > self._grace:
                self._log(
                    "STALL: the browser is gone but Playwright is still blocked; "
                    "this export cannot recover inside the app."
                )
                killed_at = None
                if self._on_fatal is not None:
                    self._on_fatal()
                return


def _get_title(element) -> str | None:
    title_el = element.query_selector("p[title]")
    if title_el:
        return title_el.get_attribute("title")
    return None


_FIND_BY_TITLE_JS = """
([selector, title]) => {
  for (const el of document.querySelectorAll(selector)) {
    const titleEl = el.querySelector('p[title]');
    if (!titleEl || titleEl.getAttribute('title') !== title) continue;
    const rect = el.getBoundingClientRect();
    const style = getComputedStyle(el);
    if (rect.width > 0 && rect.height > 0 &&
        style.visibility !== 'hidden' && style.display !== 'none') {
      return el.id || null;
    }
  }
  return null;
}
"""


def _find_by_title(
    page,
    selector: str,
    title: str,
    timeout=TIMEOUT_LONG,
    pause_event=None,
    stop_event=None,
):
    """Find a library item by its exact title without CSS interpolation.

    Titles may contain quotes or other CSS-special chars, so instead of
    building ``:has(p[title="..."])`` selectors (which break on such titles),
    match in JavaScript over all cards in one round trip. Looping over every
    card from Python is very slow in folders with dozens of notebooks.
    """
    deadline = time.time() + timeout / 1000
    while True:
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("stopped")
        if pause_event is not None and pause_event.is_set():
            if not _wait_if_paused(pause_event, stop_event):
                raise InterruptedError("stopped")
        try:
            element_id = page.evaluate(_FIND_BY_TITLE_JS, [selector, title])
        except Exception:
            element_id = None
        if element_id:
            el = page.query_selector(f"[id='{element_id}']")
            if el is not None:
                return el
        if time.time() >= deadline:
            raise TimeoutError(f"item not visible: {title!r}")
        time.sleep(0.15)


_FOLDER_SIGNATURE_JS = """
selector => Array.from(document.querySelectorAll(selector))
  .map(el => el.id || '')
  .sort()
  .join('|')
"""


def _folder_signature(page) -> str:
    try:
        return page.evaluate(_FOLDER_SIGNATURE_JS, DOCUMENT_SELECTOR)
    except Exception:
        return ""


@dataclass
class _LibraryState:
    crumb: str = ""
    loading: bool = False
    grid: bool = False
    cards: int = 0


def _read_library_state(page) -> _LibraryState:
    data = page.evaluate(
        """() => {
          const back = document.querySelector('#libraryBreadcrumbsBackButton');
          const title = back?.parentElement?.querySelector('h5');
          const cardSel = "[id^='libraryDocumentNotebookId-'], [id^='libraryDocumentFolderId-']";
          return {
            crumb: title ? title.textContent.replace(/\\s+/g, ' ').trim() : '',
            loading: !!document.querySelector('[data-testid=libraryViewLoadingView]'),
            grid: !!document.querySelector('[data-testid=libraryViewDocumentGrid]'),
            cards: document.querySelectorAll(cardSel).length,
          };
        }"""
    )
    return _LibraryState(**data)


def _current_folder_name(page) -> str:
    """Name shown in the library breadcrumb ('' at the root)."""
    try:
        return _read_library_state(page).crumb
    except Exception:
        return ""


def _library_is_loading(page) -> bool:
    try:
        return _read_library_state(page).loading
    except Exception:
        return False


_DOCUMENT_TITLES_JS = """
selector => Array.from(new Set(
  Array.from(document.querySelectorAll(selector))
    .map(el => {
      const titleEl = el.querySelector('p[title]');
      return titleEl ? titleEl.getAttribute('title') : null;
    })
    .filter(t => t && t.trim())
))
"""

_SCROLL_GRID_JS = """
(selector) => {
  const card = document.querySelector(selector);
  if (!card) return null;
  // Goodnotes' virtualized grid has an inner scrollable ancestor.
  let scroller = null;
  for (let n = card.parentElement; n && n !== document.body; n = n.parentElement) {
    const s = getComputedStyle(n);
    if ((s.overflowY === 'auto' || s.overflowY === 'scroll') &&
        n.scrollHeight > n.clientHeight + 5) {
      scroller = n;
      break;
    }
  }
  if (!scroller) return {atEnd: true, count: 0};
  const before = scroller.scrollTop;
  const max = scroller.scrollHeight - scroller.clientHeight;
  // Scroll by most of a viewport so no row is skipped, then wait for the
  // virtual list to mount the newly exposed cards.
  scroller.scrollTop = Math.min(before + Math.max(100, scroller.clientHeight * 0.8), max);
  return {
    atEnd: scroller.scrollTop >= max - 1,
    count: document.querySelectorAll(selector).length,
    before,
    after: scroller.scrollTop,
  };
}
"""


def _scroll_grid_down(page, selector: str):
    """Scroll the library grid one page down; return its scroll info or None."""
    try:
        return page.evaluate(_SCROLL_GRID_JS, selector)
    except Exception:
        return None


def _wait_for_grid_settled(
    page, timeout_ms: int, stop_event=None, min_stable: bool = True,
    require_cards: bool = False, expected_crumb: str | None = None,
):
    """Wait until the loading spinner is gone and the view stops changing.

    - With ``min_stable`` the grid must hold still for a short moment so React
      has finished mounting cards.
    - With ``require_cards`` an empty grid does not count as ready; this is
      used when navigating, because Goodnotes briefly shows an empty grid
      (or stale cards of the previous folder) between the spinner and the new
      folder's cards. Without it no card is ever clicked by mistake.
    - ``expected_crumb`` additionally requires the breadcrumb to have moved to
      that folder name before the wait can succeed.
    """
    deadline = time.time() + timeout_ms / 1000
    last_sig = None
    stable_since = time.time()
    while time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            return
        try:
            st = _read_library_state(page)
        except Exception:
            time.sleep(0.15)
            continue
        if st.loading:
            last_sig = None
            stable_since = time.time()
        elif not min_stable:
            return
        elif expected_crumb is not None and st.crumb != expected_crumb:
            last_sig = None
            stable_since = time.time()
        elif require_cards and st.cards == 0:
            last_sig = None
            stable_since = time.time()
        else:
            sig = _folder_signature(page)
            if sig == last_sig:
                if time.time() - stable_since >= 0.35:
                    return
            else:
                last_sig = sig
                stable_since = time.time()
        time.sleep(0.1)


def _find_by_title_scrolled(
    page,
    selector: str,
    title: str,
    timeout=TIMEOUT_SHORT,
    stop_event=None,
):
    """Find an exact-titled item in the current folder, scrolling if needed.

    Returns the element handle, or None. Raises InterruptedError if stopped.
    """
    try:
        return _find_by_title(
            page, selector, title, timeout=min(timeout, 800), stop_event=stop_event
        )
    except TimeoutError:
        pass
    deadline = time.time() + timeout / 1000
    while time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("stopped")
        info = _scroll_grid_down(page, DOCUMENT_SELECTOR)
        if not info or info.get("after") == info.get("before"):
            break
        time.sleep(0.2)
        try:
            return _find_by_title(page, selector, title, timeout=400, stop_event=stop_event)
        except TimeoutError:
            continue
    return None


def _wait_if_paused(pause_event, stop_event) -> bool:
    """Block while paused. Returns False if stopped."""
    while pause_event is not None and pause_event.is_set():
        if stop_event is not None and stop_event.is_set():
            return False
        time.sleep(0.2)
    if stop_event is not None and stop_event.is_set():
        return False
    return True


def _wait_for_condition(
    predicate,
    timeout_ms: int,
    label: str,
    pause_event=None,
    stop_event=None,
    interval: float = 0.1,
):
    """Poll ``predicate`` until it is true or ``timeout_ms`` elapses.

    Unlike a fixed sleep this returns as soon as the UI is ready, so healthy
    exports are fast while genuinely slow loads still get the full timeout.
    """
    deadline = time.time() + timeout_ms / 1000
    while True:
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("stopped")
        if pause_event is not None and pause_event.is_set():
            if not _wait_if_paused(pause_event, stop_event):
                raise InterruptedError("stopped")
        try:
            if predicate():
                return
        except Exception:
            pass  # page may be mid-render; poll again
        if time.time() >= deadline:
            raise TimeoutError(
                f"timed out after {timeout_ms / 1000:.0f}s waiting for {label}"
            )
        time.sleep(interval)


def _wait_for_library(page, pause_event=None, stop_event=None):
    def ready():
        st = _read_library_state(page)
        return not st.loading and st.cards > 0 and st.crumb == ""

    _wait_for_condition(
        ready, LIBRARY_READY_TIMEOUT, "the library to load", pause_event, stop_event
    )


def _open_folder(page, name, pause_event=None, stop_event=None):
    """Double-click a folder and wait until its contents are fully loaded."""
    before_crumb = _current_folder_name(page)

    def finder():
        return _find_by_title(
            page,
            FOLDER_SELECTOR,
            name,
            timeout=TIMEOUT_SHORT,
            pause_event=pause_event,
            stop_event=stop_event,
        )

    def click_card(el):
        # Bring the card into view first (it may be a just-below-fold item).
        el.scroll_into_view_if_needed()
        time.sleep(0.15)
        el.dblclick()

    def navigated():
        st = _read_library_state(page)
        return st.crumb == name

    try:
        el = finder()
    except TimeoutError:
        el = _find_by_title_scrolled(
            page, FOLDER_SELECTOR, name, timeout=15_000, stop_event=stop_event
        )
        if el is None:
            raise TimeoutError(f"folder not found: {name!r}")

    click_card(el)
    # Give the SPA a moment to change route before deciding it ignored us,
    # otherwise the fallback double-click would hit the card a second time
    # and open one of its child folders instead.
    try:
        _wait_for_condition(
            lambda: _current_folder_name(page) != before_crumb
            or _library_is_loading(page),
            1_200,
            "the folder route to change",
            pause_event,
            stop_event,
        )
    except TimeoutError:
        pass

    try:
        # The breadcrumb changes as soon as the route switches; the cards may
        # still be loading (spinner) or not mounted yet after that.
        _wait_for_condition(
            navigated,
            FOLDER_OPEN_TIMEOUT,
            f"folder {name!r} to open",
            pause_event,
            stop_event,
        )
    except TimeoutError:
        # A double-click can be swallowed while the grid is re-rendering.
        try:
            el = finder()
        except TimeoutError:
            el = _find_by_title_scrolled(
                page, FOLDER_SELECTOR, name, timeout=15_000, stop_event=stop_event
            )
            if el is None:
                raise TimeoutError(f"folder not found: {name!r}")
        click_card(el)
        _wait_for_condition(
            navigated,
            FOLDER_OPEN_TIMEOUT,
            f"folder {name!r} to open",
            pause_event,
            stop_event,
        )

    # Wait for this folder's cards (not stale cards from the parent) so the
    # scanner never reads or clicks the previous folder's contents. We just
    # observed the route change, so this is an ongoing navigation and the
    # full open timeout applies even if the spinner isn't visible yet.
    _wait_for_grid_settled(
        page, FOLDER_OPEN_TIMEOUT, stop_event, require_cards=True,
        expected_crumb=name,
    )


def _open_notebook(page, title, pause_event=None, stop_event=None):
    """Open a notebook in the current folder, scrolling the grid if needed."""
    try:
        el = _find_by_title(
            page,
            NOTEBOOK_SELECTOR,
            title,
            timeout=TIMEOUT_SHORT,
            pause_event=pause_event,
            stop_event=stop_event,
        )
    except TimeoutError:
        el = _find_by_title_scrolled(
            page, NOTEBOOK_SELECTOR, title, timeout=10_000, stop_event=stop_event
        )
        if el is None:
            raise TimeoutError(f"item not visible: {title!r}")
    el.scroll_into_view_if_needed()
    time.sleep(0.15)
    el.dblclick()
    _wait_for_editor(page, title, pause_event, stop_event)


def _wait_for_editor(page, title, pause_event=None, stop_event=None):
    def ready():
        btn = page.query_selector(SHARE_BUTTON)
        return btn is not None and btn.is_visible() and btn.is_enabled()

    _wait_for_condition(
        ready,
        EDITOR_READY_TIMEOUT,
        f"notebook {title!r} to open",
        pause_event,
        stop_event,
    )


def _open_export_menu(page, pause_event=None, stop_event=None):
    page.locator(SHARE_BUTTON).click()

    def ready():
        btn = page.query_selector(EXPORT_PDF_BUTTON)
        return btn is not None and btn.is_visible()

    _wait_for_condition(
        ready, SHARE_MENU_TIMEOUT, "the Share menu", pause_event, stop_event
    )


def _dismiss_export_dialog(page):
    """Close the export dialog if a previous attempt left it open."""
    if page.locator(f"{PDF_DIALOG}:visible").count() == 0:
        return
    cancel = page.locator(PDF_CANCEL)
    if cancel.count() and cancel.first.is_visible():
        cancel.first.click()
    else:
        page.keyboard.press("Escape")
    try:
        _wait_for_condition(
            lambda: page.locator(f"{PDF_DIALOG}:visible").count() == 0,
            TIMEOUT_SHORT,
            "the export dialog to close",
        )
    except TimeoutError:
        pass


def _return_to_folder(
    page, next_title, folder_path, pause_event=None, stop_event=None, log=None
):
    """Leave the editor and wait for the folder cards to return.

    Lets consecutive notebooks in the same folder skip reloading the library
    and re-opening every folder level. History back is much faster than the
    editor's animated back button and restores the folder view in place.
    """
    started = time.time()
    _dismiss_export_dialog(page)
    after_dialog = time.time()
    if page.locator(EDITOR_BACK_BUTTON).count() == 0:
        raise RuntimeError("not in the notebook editor")
    page.go_back()
    after_back = time.time()
    expected = folder_path[-1] if folder_path else ""
    if folder_path:
        _wait_for_condition(
            lambda: _current_folder_name(page) == expected
            and not _library_is_loading(page),
            FOLDER_REUSE_TIMEOUT,
            f"folder {expected!r}",
            pause_event,
            stop_event,
        )
    else:
        _wait_for_condition(
            lambda: _current_folder_name(page) == ""
            and not _library_is_loading(page),
            FOLDER_REUSE_TIMEOUT,
            "the library root",
            pause_event,
            stop_event,
        )
    # Goodnotes briefly shows an empty / stale grid after returning from the
    # editor; wait until this folder's cards are mounted before looking one up.
    _wait_for_grid_settled(
        page, FOLDER_REUSE_TIMEOUT, stop_event, require_cards=True,
        expected_crumb=expected,
    )
    _scroll_grid_to_top(page)
    _wait_for_grid_settled(page, 2_000, stop_event, require_cards=True,
                           expected_crumb=expected)
    after_cards = time.time()
    # The next notebook may be below the fold in a virtualized grid.
    found = _find_by_title_scrolled(
        page, NOTEBOOK_SELECTOR, next_title, timeout=FOLDER_REUSE_TIMEOUT,
        stop_event=stop_event,
    )
    if found is None:
        raise TimeoutError(f"item not visible: {next_title!r}")
    after_find = time.time()
    if log is not None and after_find - started >= 2:
        log(
            "  folder return: "
            f"dialog {after_dialog - started:.1f}s, "
            f"back {after_back - after_dialog:.1f}s, "
            f"cards {after_cards - after_back:.1f}s, "
            f"find {after_find - after_cards:.1f}s"
        )


# ---------------------------------------------------------------- login
def login(user_data_dir: str, log=print):
    """Open a persistent browser so the user can log in manually once."""
    with sync_playwright() as p:
        context = _launch_context(p, user_data_dir)
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(LOGIN_URL)
        log("Browser open at Goodnotes login. Please log in manually.")
        try:
            page.wait_for_url("**/home*", timeout=TIMEOUT_LOGIN)
            log("Login successful. Session saved.")
            time.sleep(2)
        except Exception as e:
            log(f"Login timed out or failed: {e}")
            raise
        finally:
            context.close()


# ---------------------------------------------------------------- scan
def scan_library(user_data_dir: str, log=print, stop_event=None, folders=None):
    """Walk all folders (double-click navigation) and return metadata list.

    Each entry: {"path": [...folders...], "title": str, "exported": False}

    ``folders`` optionally limits the scan to those folder paths (each a list
    of folder names from the library root). Without it, the whole library is
    scanned. Folder walks use the real open-folder/back navigation, scrolling
    each virtualized grid so cards below the fold are included.
    """
    results: list[dict] = []
    visited: set[str] = set()
    seen: set[tuple[tuple[str, ...], str]] = set()

    with sync_playwright() as p:
        context = _launch_context(p, user_data_dir)
        page = context.pages[0] if context.pages else context.new_page()
        try:
            page.goto(BASE_URL)
            log(f"Waiting {WAIT_HOME_LOAD}s for Goodnotes to load...")
            time.sleep(WAIT_HOME_LOAD)
            try:
                page.wait_for_selector(DOCUMENT_SELECTOR, timeout=TIMEOUT_LONG)
            except Exception:
                log("Login may have expired (no documents found).")
                raise RuntimeError("No library found - please log in again.")

            if folders:
                for folder in folders:
                    if stop_event is not None and stop_event.is_set():
                        break
                    parts = list(folder)
                    try:
                        for part in parts:
                            _open_folder(page, part, stop_event=stop_event)
                    except InterruptedError:
                        break
                    except Exception as exc:
                        log(f"Could not open {' / '.join(parts)}: {exc}")
                        page.goto(BASE_URL)
                        time.sleep(WAIT_HOME_LOAD)
                        continue
                    _collect(page, parts, results, visited, seen, len(parts), log, stop_event)
                    # Return to root for the next requested folder.
                    try:
                        guard = 0
                        while _read_library_state(page).crumb and guard < 40:
                            guard += 1
                            _navigate_back(page, [""], stop_event=stop_event)
                    except InterruptedError:
                        break
                    except Exception:
                        page.goto(BASE_URL)
                        time.sleep(WAIT_HOME_LOAD)
            else:
                _collect(page, [], results, visited, seen, 0, log, stop_event)
        finally:
            context.close()
    return results


def _navigate_back(page, folder_path, stop_event=None):
    """Go up one folder level and wait until that parent folder is usable."""
    page.click(BACK_BUTTON, timeout=TIMEOUT_LONG)
    parent_name = folder_path[-1] if folder_path else ""
    if parent_name:
        _wait_for_condition(
            lambda: _read_library_state(page).crumb == parent_name
            and not _read_library_state(page).loading,
            FOLDER_REUSE_TIMEOUT,
            f"folder {parent_name!r}",
            stop_event=stop_event,
        )
    else:
        # Root: wait for the top-level cards again.
        _wait_for_condition(
            lambda: _read_library_state(page).crumb == ""
            and not _read_library_state(page).loading
            and _read_library_state(page).cards > 0,
            FOLDER_REUSE_TIMEOUT,
            "the library root",
            stop_event=stop_event,
        )
    # Wait for the parent's cards to be non-empty and stable again, otherwise
    # the next _open_folder could click one of the old child folder's cards.
    _wait_for_grid_settled(
        page, FOLDER_OPEN_TIMEOUT, stop_event, require_cards=True,
        expected_crumb=parent_name,
    )
    _scroll_grid_to_top(page)
    _wait_for_grid_settled(page, 2_000, stop_event, require_cards=False)


def _collect(page, folder_path, results, visited, seen, depth, log, stop_event):
    """Scan the currently open folder and, recursively, all folders inside it.

    Goodnotes' document grid is virtualized: only the cards near the viewport
    are in the DOM. Reading the DOM once misses everything below the fold, so
    each folder is read by scrolling through the grid and recording titles.
    """
    if stop_event is not None and stop_event.is_set():
        return
    if depth > 20:
        log(f"Max depth reached at /{' / '.join(folder_path)}. Stopping.")
        return
    key = "/".join(folder_path)
    if key in visited:
        log(f"Already visited /{key or 'ROOT'} - skipping (cycle protection).")
        return
    visited.add(key)

    label = " / ".join(folder_path) or "ROOT"
    log(f"Scanning: {label}")
    _wait_for_grid_settled(page, FOLDER_OPEN_TIMEOUT, stop_event)
    time.sleep(0.3)

    notebook_titles: list[str] = []
    folder_names: list[str] = []
    _collect_folder_contents(
        page, tuple(folder_path), notebook_titles, folder_names,
        log=log, stop_event=stop_event,
    )
    if stop_event is not None and stop_event.is_set():
        return

    for title in notebook_titles:
        dedup_key = (tuple(folder_path), title)
        if dedup_key not in seen:
            seen.add(dedup_key)
            results.append({"path": list(folder_path), "title": title, "exported": False})
            log(f"  found notebook: {title}")

    for name in folder_names:
        if stop_event is not None and stop_event.is_set():
            return
        child = [*folder_path, name]
        if "/".join(child) in visited:
            log(f"  skipping '{name}' (already visited).")
            continue
        log(f"  entering folder: {name}")
        try:
            _open_folder(page, name, stop_event=stop_event)
        except InterruptedError:
            return
        except Exception as exc:
            log(f"  could not open folder '{name}' ({exc}) - skipping.")
            try:
                _navigate_back(page, folder_path, stop_event=stop_event)
            except Exception:
                _renavigate(page, folder_path, stop_event)
            continue

        _collect(page, child, results, visited, seen, depth + 1, log, stop_event)

        log(f"  back to: {label}")
        try:
            _navigate_back(page, folder_path, stop_event=stop_event)
        except Exception:
            log("  back-button click failed; re-navigating from home.")
            _renavigate(page, folder_path, stop_event)

    return results


def _collect_folder_contents(
    page,
    folder_path: tuple[str, ...],
    notebook_titles: list[str],
    folder_names: list[str],
    log,
    stop_event=None,
    max_pages: int = 60,
):
    """Scroll through the open folder and collect notebook and folder titles."""
    nb_seen: set[str] = set(notebook_titles)
    folder_seen: set[str] = set(folder_names)

    def grab():
        try:
            nbs = page.evaluate(_DOCUMENT_TITLES_JS, NOTEBOOK_SELECTOR)
            flds = page.evaluate(_DOCUMENT_TITLES_JS, FOLDER_SELECTOR)
        except Exception:
            return 0
        added = 0
        for t in nbs:
            if t not in nb_seen:
                nb_seen.add(t)
                notebook_titles.append(t)
                added += 1
        for t in flds:
            if t not in folder_seen:
                folder_seen.add(t)
                folder_names.append(t)
                added += 1
        return added

    _scroll_grid_to_top(page)
    _wait_for_grid_settled(page, FOLDER_OPEN_TIMEOUT, stop_event)
    grab()

    for _ in range(max_pages):
        if stop_event is not None and stop_event.is_set():
            return
        prev_sig = _folder_signature(page)
        info = _scroll_grid_down(page, DOCUMENT_SELECTOR)
        if not info:
            break
        # Scrolling a virtualized grid usually swaps a few cards, not the
        # whole set. Wait briefly for the list to mount the newly exposed cards
        # (don't require a signature change, which would waste the full wait
        # when a page step only shifts cards that were already mounted).
        deadline = time.time() + 1.5
        while time.time() < deadline and not (stop_event and stop_event.is_set()):
            time.sleep(0.1)
            if _folder_signature(page) != prev_sig:
                break
        _wait_for_grid_settled(page, 1_500, stop_event)
        grab()
        if info.get("atEnd"):
            break

    if stop_event is not None and stop_event.is_set():
        return
    # Restore the top so subsequent _find_by_title / _open_folder start clean.
    _scroll_grid_to_top(page)
    _wait_for_grid_settled(page, 2_000, stop_event)
    grab()


def _is_at_grid_top(page) -> bool:
    try:
        return page.evaluate(
            """() => {
              const el = document.querySelector('[data-testid=libraryViewDocumentGrid]');
              if (!el) return true;
              for (const n of [el, ...el.querySelectorAll('*')]) {
                const s = getComputedStyle(n);
                if ((s.overflowY === 'auto' || s.overflowY === 'scroll') &&
                    n.scrollHeight > n.clientHeight + 5) return n.scrollTop <= 0;
              }
              return true;
            }"""
        )
    except Exception:
        return False


def _scroll_grid_to_top(page):
    try:
        page.evaluate(
            """() => {
              const el = document.querySelector('[data-testid=libraryViewDocumentGrid]');
              if (!el) return;
              for (const n of [el, ...el.querySelectorAll('*')]) {
                const s = getComputedStyle(n);
                if ((s.overflowY === 'auto' || s.overflowY === 'scroll') &&
                    n.scrollHeight > n.clientHeight + 5) n.scrollTop = 0;
              }
            }"""
        )
    except Exception:
        pass


# ---------------------------------------------------------------- export
@dataclass(frozen=True)
class ExportOptions:
    """Settings applied in Goodnotes' "Export All Pages" dialog.

    Defaults match Goodnotes' defaults (and the settings this tool used
    before the export dialog gained configurable options). Page range is
    intentionally not configurable: this tool always exports all pages.
    """

    file_quality: str = "best"          # best | medium | lowest
    pdf_format: str = "flattened"       # flattened | editable
    searchable_handwriting: bool = True  # only applies to flattened PDFs

    def __post_init__(self):
        if self.file_quality not in FILE_QUALITY_LABELS:
            raise ValueError(f"Unsupported file quality: {self.file_quality!r}")
        if self.pdf_format not in PDF_FORMAT_LABELS:
            raise ValueError(f"Unsupported PDF format: {self.pdf_format!r}")
        if not isinstance(self.searchable_handwriting, bool):
            raise ValueError("searchable_handwriting must be True or False")


def _row_has_value(row, row_label: str, value: str) -> bool:
    """True when a dialog row shows ``value`` next to ``row_label``.

    Goodnotes renders the label and value as adjacent elements with no
    whitespace between them, so ``inner_text()`` can be e.g.
    "File QualityBest" rather than "File Quality Best".
    """
    text = " ".join(row.inner_text().split())
    label = " ".join(row_label.split())
    if text.startswith(label):
        return text[len(label):].strip() == value
    return text == value or text.endswith(" " + value)


def _ensure_page_range_all(dialog):
    """Goodnotes normally starts at All, but a previous manual export may not."""
    row = dialog.locator(PDF_PAGE_RANGE_ROW)
    row.wait_for(state="visible", timeout=TIMEOUT_LONG)
    if _row_has_value(row, "Page Range", "All"):
        return

    row.click()
    all_radio = dialog.locator(PDF_PAGE_ALL_RADIO)
    all_radio.wait_for(state="attached", timeout=TIMEOUT_LONG)
    all_radio.check(force=True)
    expect(all_radio).to_be_checked(timeout=TIMEOUT_SHORT)

    apply_btn = dialog.locator(PDF_PAGE_APPLY)
    apply_btn.wait_for(state="visible", timeout=TIMEOUT_LONG)
    expect(apply_btn).to_be_enabled(timeout=TIMEOUT_LONG)  # page list may still load
    apply_btn.click()

    row = dialog.locator(PDF_PAGE_RANGE_ROW)
    row.wait_for(state="visible", timeout=TIMEOUT_LONG)
    expect(row).to_contain_text("All", timeout=TIMEOUT_SHORT)


def _ensure_file_quality(dialog, quality: str, log):
    """Select a file quality. The row can be hidden when Goodnotes locks Best."""
    label = FILE_QUALITY_LABELS[quality]
    row = dialog.locator(PDF_QUALITY_ROW)
    try:
        row.wait_for(state="visible", timeout=TIMEOUT_SHORT)
    except Exception as exc:
        if quality == "best":
            log("File Quality is fixed to Best by Goodnotes (selector not shown).")
            return
        raise RuntimeError(
            f"Goodnotes did not show the File Quality option; cannot select {label}."
        ) from exc

    if _row_has_value(row, "File Quality", label):
        return

    row.click()
    back_btn = dialog.locator(PDF_QUALITY_BACK)
    back_btn.wait_for(state="visible", timeout=TIMEOUT_LONG)
    radio = dialog.locator(
        f"input[type='radio'][aria-labelledby='pdf-export-file-quality-{quality}-label']"
    )
    radio.wait_for(state="attached", timeout=TIMEOUT_LONG)
    radio.check(force=True)  # the real input is an invisible overlay
    expect(radio).to_be_checked(timeout=TIMEOUT_SHORT)
    back_btn.click()

    row = dialog.locator(PDF_QUALITY_ROW)
    row.wait_for(state="visible", timeout=TIMEOUT_LONG)
    expect(row).to_contain_text(label, timeout=TIMEOUT_SHORT)


def _ensure_pdf_format(dialog, pdf_format: str):
    label = PDF_FORMAT_LABELS[pdf_format]
    row = dialog.locator(PDF_FORMAT_ROW)
    row.wait_for(state="visible", timeout=TIMEOUT_LONG)
    if _row_has_value(row, "PDF Format", label):
        return

    row.click()
    back_btn = dialog.locator(PDF_FORMAT_BACK)
    back_btn.wait_for(state="visible", timeout=TIMEOUT_LONG)
    radio = dialog.locator(f"[data-testid='pdf-export-format-{pdf_format}']")
    radio.wait_for(state="attached", timeout=TIMEOUT_LONG)
    radio.check(force=True)
    expect(radio).to_be_checked(timeout=TIMEOUT_SHORT)
    back_btn.click()

    row = dialog.locator(PDF_FORMAT_ROW)
    row.wait_for(state="visible", timeout=TIMEOUT_LONG)
    expect(row).to_contain_text(label, timeout=TIMEOUT_SHORT)


def _ensure_searchable_handwriting(dialog, enabled: bool, pdf_format: str):
    # Goodnotes only offers this switch for Flattened PDFs.
    if pdf_format != "flattened":
        return
    toggle = dialog.locator(PDF_SEARCHABLE)
    toggle.wait_for(state="visible", timeout=TIMEOUT_LONG)
    expected = "true" if enabled else "false"
    if toggle.get_attribute("aria-checked") != expected:
        toggle.click()
    expect(toggle).to_have_attribute("aria-checked", expected, timeout=TIMEOUT_SHORT)


def _configure_export_dialog(dialog, options: ExportOptions, filename: str, log):
    """Apply, then independently verify, every setting before exporting."""
    _ensure_page_range_all(dialog)
    _ensure_file_quality(dialog, options.file_quality, log)
    _ensure_pdf_format(dialog, options.pdf_format)
    _ensure_searchable_handwriting(
        dialog, options.searchable_handwriting, options.pdf_format
    )

    # Always set this per notebook; Goodnotes' default may be an old title or
    # may include an inherited extension such as ".pptx".
    file_input = dialog.locator(PDF_FILE_NAME)
    file_input.wait_for(state="visible", timeout=TIMEOUT_LONG)
    file_input.fill(filename)
    expect(file_input).to_have_value(filename, timeout=TIMEOUT_SHORT)

    # A final read-back guards against a setting being reset while another
    # option was changed.
    expect(dialog.locator(PDF_PAGE_RANGE_ROW)).to_contain_text(
        "All", timeout=TIMEOUT_SHORT
    )
    quality_row = dialog.locator(PDF_QUALITY_ROW)
    if quality_row.is_visible():
        expect(quality_row).to_contain_text(
            FILE_QUALITY_LABELS[options.file_quality], timeout=TIMEOUT_SHORT
        )
    elif options.file_quality != "best":
        raise RuntimeError(
            "File Quality option disappeared before export; cannot verify "
            f"{FILE_QUALITY_LABELS[options.file_quality]}."
        )
    expect(dialog.locator(PDF_FORMAT_ROW)).to_contain_text(
        PDF_FORMAT_LABELS[options.pdf_format], timeout=TIMEOUT_SHORT
    )
    if options.pdf_format == "flattened":
        expect(dialog.locator(PDF_SEARCHABLE)).to_have_attribute(
            "aria-checked",
            "true" if options.searchable_handwriting else "false",
            timeout=TIMEOUT_SHORT,
        )


def _target_path(target_dir: Path, base: str) -> Path:
    """Pick a non-colliding .pdf path."""
    file_path = target_dir / f"{base}.pdf"
    n = 1
    while file_path.exists():
        n += 1
        file_path = target_dir / f"{base} ({n}).pdf"
    return file_path


def _save_and_verify_pdf(download, target_dir: Path, base: str) -> Path:
    """Save a download atomically, only accepting a real PDF file."""
    target_dir.mkdir(parents=True, exist_ok=True)
    file_path = _target_path(target_dir, base)
    temp_path = target_dir / f".{file_path.name}.{time.time_ns()}.part"
    try:
        download.save_as(str(temp_path))
        with temp_path.open("rb") as f:
            header = f.read(5)
        if header != b"%PDF-":
            raise RuntimeError(
                "Goodnotes did not return a PDF (unexpected download contents)."
            )
        temp_path.replace(file_path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    return file_path


def _clear_downloads_dir(downloads_dir: Path) -> None:
    """Remove leftovers from earlier runs so byte counts start from zero."""
    try:
        for entry in Path(downloads_dir).iterdir():
            try:
                if entry.is_file():
                    entry.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _export_one(
    page,
    entry: dict,
    download_root: str,
    options: ExportOptions,
    log,
    pause_event=None,
    stop_event=None,
    in_editor: bool = False,
    last_folder=None,
    watch=None,
) -> tuple[bool, tuple | None]:
    """Export one notebook: navigate, open the dialog, download, save the PDF.

    Returns ``(in_editor, last_folder)`` for the next item so consecutive
    notebooks in the same folder can reuse the open folder view. Raises
    InterruptedError when stopped and any other exception on failure.
    """

    def beat(_why: str = ""):
        if watch is not None:
            watch.touch(_why)

    title = entry["title"]
    path_parts = entry.get("path", [])
    item_started = time.time()
    home_seconds = 0.0
    folder_seconds = 0.0
    reused_folder = in_editor and last_folder == tuple(path_parts)

    if reused_folder:
        try:
            _return_to_folder(
                page, title, path_parts, pause_event, stop_event, log=log
            )
            log("  reused the open folder")
        except InterruptedError:
            raise
        except Exception as exc:
            log(f"  folder reuse failed ({exc}); reloading library.")
            reused_folder = False
    beat("folder reuse")

    if not reused_folder:
        in_editor = False
        page.goto(BASE_URL)

        stage_started = time.time()
        _wait_for_library(page, pause_event, stop_event)
        home_seconds = time.time() - stage_started
        beat("library loaded")

        stage_started = time.time()
        for part in path_parts:
            if not _wait_if_paused(pause_event, stop_event):
                raise InterruptedError("stopped")
            _open_folder(page, part, pause_event, stop_event)
        folder_seconds = time.time() - stage_started
        last_folder = tuple(path_parts)
        beat("folder opened")

    if not _wait_if_paused(pause_event, stop_event):
        raise InterruptedError("stopped")
    stage_started = time.time()
    _open_notebook(page, title, pause_event, stop_event)
    editor_seconds = time.time() - stage_started
    in_editor = True
    beat("editor opened")

    nav_seconds = time.time() - item_started
    if nav_seconds >= 5:
        log(
            f"  opened in {nav_seconds:.1f}s (home {home_seconds:.1f}s, "
            f"folders {folder_seconds:.1f}s, editor {editor_seconds:.1f}s)"
        )
    else:
        log(f"  opened in {nav_seconds:.1f}s")

    _open_export_menu(page, pause_event, stop_event)
    beat("export menu")
    pdf_btn = page.locator(EXPORT_PDF_BUTTON)
    pdf_btn.click()

    # Clicking "Export as PDF" now opens a settings dialog; the actual download
    # only starts after its Export button.
    dialog = page.locator(f"{PDF_DIALOG}:visible").last
    try:
        dialog.wait_for(state="visible", timeout=TIMEOUT_LONG)
    except Exception as exc:
        raise RuntimeError(
            "Goodnotes did not open the Export All Pages dialog."
        ) from exc
    beat("dialog opened")

    base = sanitize_filename(title)
    _configure_export_dialog(dialog, options, base, log)
    beat("dialog configured")

    confirm_btn = dialog.locator(PDF_EXPORT_BUTTON)
    confirm_btn.wait_for(state="visible", timeout=TIMEOUT_LONG)
    # Disabled while Goodnotes prepares the page list / PDF.
    expect(confirm_btn).to_be_enabled(timeout=TIMEOUT_LONG)
    beat("confirm enabled")
    if watch is not None:
        # A download that starts is progress even before bytes arrive.
        try:
            page.once("download", lambda _d: beat("download started"))
        except Exception:
            pass
    with page.expect_download(timeout=TIMEOUT_GENERAL) as dl_info:
        confirm_btn.click()
    download = dl_info.value
    beat("download finished")

    target_dir = Path(download_root, *path_parts)
    try:
        file_path = _save_and_verify_pdf(download, target_dir, base)
    finally:
        # Playwright keeps its own copy in .pw_downloads; remove it after
        # saving so a long run does not hold two copies of every notebook.
        try:
            download.delete()
        except Exception:
            pass
    beat("pdf saved")
    log(f"  saved: {file_path}")
    return in_editor, last_folder


def export_selection(
    user_data_dir: str,
    items: list[dict],
    download_root: str,
    log=print,
    progress=None,
    pause_event=None,
    stop_event=None,
    on_item_done=None,
    options: ExportOptions | None = None,
    stall_timeout: float | None = None,
    on_fatal=None,
):
    """Export given metadata entries as PDF. Returns (ok_count, fail_count).

    - progress(idx_1based, total, title, path_str): called when an item starts.
    - on_item_done(entry): called after each item finishes (saved or failed),
      so the caller can persist progress incrementally (crash-safe).
    - pause_event: when set, worker waits between steps (current item finishes).
    - stop_event: when set, current item finishes, then loop exits.
    - options: settings for Goodnotes' Export All Pages dialog; defaults match
      Goodnotes' own defaults (Best / Flattened / searchable handwriting on).
    - stall_timeout: seconds without progress before the browser is closed and
      relaunched (default DEFAULT_STALL_TIMEOUT). Goodnotes occasionally fails
      an export and leaves the page wedged, which would otherwise hang forever.
    - on_fatal: called if even closing the browser cannot unblock Playwright,
      so the caller can stop instead of hanging (e.g. exit and auto-resume).
    """
    options = options or ExportOptions()
    stall_timeout = (
        DEFAULT_STALL_TIMEOUT if stall_timeout is None else float(stall_timeout)
    )
    ok = 0
    fail = 0
    total = len(items)
    downloads_dir = Path(user_data_dir).parent / ".pw_downloads"

    searchable_note = (
        "On" if options.searchable_handwriting else "Off"
    ) if options.pdf_format == "flattened" else "n/a (Editable)"
    log(
        "Export settings: "
        f"Page Range=All, File Quality={FILE_QUALITY_LABELS[options.file_quality]}, "
        f"PDF Format={PDF_FORMAT_LABELS[options.pdf_format]}, "
        f"Searchable handwriting={searchable_note}"
    )
    log(
        f"Fail-safe: if an export makes no progress for {stall_timeout:.0f}s "
        "the browser is closed and relaunched, then the notebook is retried."
    )

    def new_browser(playwright):
        context = _launch_context(
            playwright, user_data_dir, downloads_path=str(downloads_dir)
        )
        page = context.pages[0] if context.pages else context.new_page()
        watcher = _StallWatch(
            user_data_dir, downloads_dir, log,
            stall=stall_timeout, on_fatal=on_fatal,
        )
        watcher.start()
        return context, page, watcher

    def recycle_browser(playwright, context, watcher, reason: str):
        log(f"  {reason} - closing and relaunching the browser")
        watcher.stop()
        try:
            context.close()
        except Exception:
            pass
        _kill_browser(user_data_dir)
        time.sleep(2.0)
        return new_browser(playwright)

    with sync_playwright() as p:
        _clear_downloads_dir(downloads_dir)
        context, page, watch = new_browser(p)
        in_editor = False
        last_folder = None
        consecutive_failures = 0
        try:
            for i, entry in enumerate(items):
                if stop_event is not None and stop_event.is_set():
                    log("Stop requested - finishing (current item done, rest skipped).")
                    break
                if not _wait_if_paused(pause_event, stop_event):
                    log("Stop requested while paused - exiting.")
                    break

                title = entry["title"]
                where = " / ".join(entry.get("path", [])) or "ROOT"
                if progress:
                    progress(i + 1, total, title, where)
                log(f"[{i + 1}/{total}] {title}  ({where})")

                watch.reset()
                exported = False
                stopped = False
                attempts = MAX_STALL_RETRIES + 1
                for attempt in range(1, attempts + 1):
                    try:
                        in_editor, last_folder = _export_one(
                            page, entry, download_root, options, log,
                            pause_event, stop_event, in_editor, last_folder, watch,
                        )
                        exported = True
                        break
                    except InterruptedError:
                        log(f"  stopped before finishing '{title}'.")
                        stopped = True
                        break
                    except Exception as e:
                        log(f"  FAILED '{title}': {e}")
                        in_editor = False
                        if watch.stalled and attempt < attempts:
                            log(
                                "  the export was stuck - relaunching the browser "
                                f"and retrying '{title}' "
                                f"(retry {attempt}/{attempts - 1})"
                            )
                            context, page, watch = recycle_browser(
                                p, context, watch, "stuck export"
                            )
                            continue
                        break

                if stopped:
                    break
                if exported:
                    entry["exported"] = True
                    ok += 1
                    consecutive_failures = 0
                    if on_item_done:
                        on_item_done(entry)
                    continue

                entry["exported"] = False
                fail += 1
                consecutive_failures += 1
                if on_item_done:
                    on_item_done(entry)
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    context, page, watch = recycle_browser(
                        p, context, watch,
                        f"{consecutive_failures} failed exports in a row",
                    )
                    in_editor = False
                    last_folder = None
                    consecutive_failures = 0
        finally:
            watch.stop()
            try:
                context.close()
            except Exception:
                pass
    return ok, fail
