"""Bulk downloader for dokumen.pub  -  V2 with stuck-mirror fallback.

V2 vs V1: when the compress-pdf mirror is stuck for more than 6 minutes (the
mirror's queue silently dies sometimes), V2 abandons that path and falls back
to dokumen.pub's *own* download endpoint, which works but requires a one-click
captcha. The user is prompted in the console to tick "I'm not a robot" and
press DOWNLOAD ORIGINAL PDF in the open Chrome window; the script polls the
download folder and resumes once the file lands.

Workflow per book:
  1. Open the canonical book page.
  2. Skip if <title> or filename already in state.titles / on disk.
  3. Queue suggestion cards (h6.text-primary).
  4. Follow DOWNLOAD FILE -> /qdownload/<slug>.html, remember the URL.
  5. Read DOWNLOAD PDF button -> compress-pdf mirror.
  6. PRIMARY: navigate to the mirror, poll for the green DOWNLOAD button.
       6 min timeout (was 15 min in V1).
  7. SECONDARY (if primary times out or hits a recaptcha):
       - Navigate back to the qdownload URL.
       - Trigger the DOWNLOAD PDF link via JS so the page starts its own
         ~120 s queue (without leaving the page).
       - Wait for the DOWNLOAD ORIGINAL PDF button to render.
       - Print a console prompt; user solves the captcha + clicks the button.
       - Poll pdfs/ until the file finishes.
  8. Rename to <title>.pdf, dedup against disk + state.titles.
  9. Sleep 3 min before the next book (mirror rate-limit avoidance).

Run:
    python dokumen_downloader-V2.py [seed_url]

State is shared with V1 (state.json + pdfs/), so the two scripts can be
swapped without losing dedup history.
"""

import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

from selenium import webdriver
from selenium.common.exceptions import (
    InvalidSessionIdException,
    NoSuchElementException,
    NoSuchWindowException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

PROJECT_DIR = Path(__file__).parent.resolve()
PDF_DIR = PROJECT_DIR / "pdfs"
STATE_FILE = PROJECT_DIR / "state.json"

# ===== Acesta este link-ul de la care am pornit =====
# Schimba-l aici daca vrei sa pornesti dintr-o alta carte. Poti suprascrie si
# de la linia de comanda:  python dokumen_downloader.py "https://dokumen.pub/..."
DEFAULT_SEED = "https://dokumen.pub/oxford-handbook-of-emergency-medicine.html"

# Polling / timeout knobs
PAGE_LOAD_TIMEOUT = 60
# Primary path: the compress-pdf mirror. We give up at 6 minutes because
# beyond that the mirror's queue is almost certainly dead and we should
# fall back to the dokumen.pub-direct path.
COMPRESS_TIMEOUT = 360       # 6 min (was 900 in V1)
DOWNLOAD_TIMEOUT = 900       # up to 15 min for big PDFs
COMPRESS_POLL_INTERVAL = 3
# 3 minutes between books — dokumen.pub's compress mirrors trip a recaptcha
# when downloads come in too fast. Slowing the cadence is the workaround;
# faster than this triggers the captcha and the whole run has to stop.
PAUSE_BETWEEN_BOOKS = 180

# Secondary (fallback) path: dokumen.pub's own download endpoint. The page
# auto-processes for ~120 s, then exposes a recaptcha + DOWNLOAD ORIGINAL PDF
# button. We give the user a generous window to solve the captcha and start
# the download, after which `wait_for_download_complete` takes over.
FALLBACK_BUTTON_WAIT  = 240  # 4 min for the page to expose the button
FALLBACK_USER_ACTION  = 600  # 10 min for the user to tick captcha + click

PDF_DIR.mkdir(exist_ok=True)


# ---------- state ----------

def load_state():
    """Read state.json. Tolerates BOM-prefixed files (e.g. produced by PowerShell)."""
    if STATE_FILE.exists():
        try:
            # utf-8-sig transparently strips a UTF-8 BOM if present
            data = json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
        except (json.JSONDecodeError, OSError) as e:
            print(f"WARNING: state.json unreadable ({e}); refusing to overwrite. "
                  f"Backing up and starting fresh.", flush=True)
            try:
                STATE_FILE.replace(STATE_FILE.with_suffix(".unreadable.bak.json"))
            except OSError:
                pass
            data = {}
    else:
        data = {}
    data.setdefault("processed", [])
    data.setdefault("queue", [])
    data.setdefault("failed", [])
    data.setdefault("downloaded_files", [])
    # `titles` keeps normalized <title> tags we have already downloaded, so the
    # same book under a different URL slug is skipped instead of producing a
    # duplicate file (e.g. "...Emergency Medicine.pdf" vs "...Emergency Medicine (1).pdf").
    data.setdefault("titles", [])
    # de-duplicate while preserving order
    data["processed"] = list(dict.fromkeys(data["processed"]))
    data["queue"] = list(dict.fromkeys(data["queue"]))
    data["titles"] = list(dict.fromkeys(data["titles"]))
    return data


def save_state(state):
    tmp = STATE_FILE.with_suffix(".json.tmp")
    # utf-8 (no BOM) — keeps the file portable for both Python and PowerShell readers
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_FILE)


# ---------- url + name helpers ----------

def normalize_url(url):
    """Map any /download/, /qdownload/, /cdownload/ variant to the canonical /<slug>.html."""
    if not url:
        return url
    p = urlparse(url)
    if not p.netloc:
        return url
    path = re.sub(r"^/(download|qdownload|cdownload)/", "/", p.path)
    # strip query/fragment from canonical book pages
    return f"{p.scheme}://{p.netloc}{path}"


def url_slug(url):
    """Extract the book slug from a dokumen.pub URL.

    Example:
        https://dokumen.pub/the-oxford-handbook-of-ecclesiology-...-0199645833.html
        -> the-oxford-handbook-of-ecclesiology-...-0199645833
    """
    if not url:
        return ""
    p = urlparse(url)
    name = p.path.rstrip("/").split("/")[-1]
    return re.sub(r"\.html?$", "", name, flags=re.IGNORECASE).lower()


# ISBN-13 (97[89] + 10 digits) and ISBN-10 (9 digits + check digit/X)
_ISBN13_RE = re.compile(r"97[89]\d{10}")
_ISBN10_RE = re.compile(r"\d{9}[\dx]")


def book_signature(text):
    """Return the set of ISBN-like identifiers found in `text`.

    Two URL/filename pairs that share at least one ISBN are the same book even
    if the rest of the slug differs (suggestion variants, manual downloads,
    different listing IDs, etc.).
    """
    if not text:
        return set()
    s = text.lower()
    return set(_ISBN13_RE.findall(s)) | set(_ISBN10_RE.findall(s))


def _strip_dokumen_filename_decorations(stem):
    """Trim site-added prefixes/suffixes from a downloaded filename's stem.

    Matches both the script's renamed files and manually-downloaded files like
    `dokumen.pub_<slug>.pdf` or `<slug>_compress.pdf`.
    """
    s = stem.lower()
    s = re.sub(r"^dokumen\.pub_", "", s)
    s = re.sub(r"_compress(_partea\d+)?$", "", s)
    return s


def find_existing_pdf_for_url(pdf_dir, canonical_url):
    """If any PDF in pdf_dir is for the same book as canonical_url, return
    (path, reason). Otherwise return None.

    Match strategies in descending order of confidence:
      1. ISBN overlap between URL slug and any filename — most reliable.
      2. Full URL slug appears as substring in a filename — catches manual
         downloads saved as `dokumen.pub_<slug>.pdf`.
      3. A filename's slug appears as substring in the URL slug — catches
         the case where we already have the canonical short URL on disk and
         we're now seeing a longer suggestion variant of the same book.
    """
    canon_slug = url_slug(canonical_url)
    canon_isbns = book_signature(canon_slug)

    for p in pdf_dir.glob("*.pdf"):
        name_lower = p.name.lower()
        stem_clean = _strip_dokumen_filename_decorations(p.stem)

        if canon_isbns and (canon_isbns & book_signature(stem_clean)):
            return p, "ISBN match"

        # require ≥20 chars on the URL slug to avoid generic-substring traps
        if canon_slug and len(canon_slug) >= 20 and canon_slug in name_lower:
            return p, "URL slug in filename"

        # likewise on the filename side; only trust long, specific stems
        if stem_clean and len(stem_clean) >= 30 and stem_clean in canon_slug:
            return p, "filename slug in URL"

    return None


def normalize_title(title):
    """Lowercase + collapse whitespace + strip punctuation so two URL slugs of
    the same book compare equal regardless of formatting (the page <title> can
    have stray whitespace, NBSPs, or punctuation differences between mirrors)."""
    if not title:
        return ""
    s = title.replace(" ", " ").lower()
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def get_page_title_tag(driver):
    """Return the raw <title>...</title> contents of the current page.

    `driver.title` is what the user asked us to track (their words: "<titlul>.*</title>
    din pagina"). The h1 we grab elsewhere is for the *filename*; this is the
    dedup key.
    """
    try:
        return (driver.title or "").strip()
    except WebDriverException:
        return ""


def slugify_filename(name, max_len=180):
    name = re.sub(r"\s+", " ", name or "").strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = name.rstrip(". ")
    return name[:max_len] or "untitled"


# ---------- driver ----------

def make_driver():
    options = Options()
    options.add_argument("--start-maximized")
    options.add_argument("--disable-popup-blocking")
    options.add_experimental_option(
        "prefs",
        {
            "download.default_directory": str(PDF_DIR),
            "download.prompt_for_download": False,
            "download.directory_upgrade": True,
            "safebrowsing.enabled": True,
            "plugins.always_open_pdf_externally": True,
            "profile.default_content_setting_values.automatic_downloads": 1,
        },
    )
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)
    driver = webdriver.Chrome(options=options)
    driver.set_page_load_timeout(PAGE_LOAD_TIMEOUT)
    return driver


def goto(driver, url):
    try:
        driver.get(url)
    except TimeoutException:
        # let the page keep loading what it has
        try:
            driver.execute_script("window.stop();")
        except WebDriverException:
            pass
    WebDriverWait(driver, 30).until(
        lambda d: d.execute_script("return document.readyState") in ("interactive", "complete")
    )


# ---------- page scraping ----------

def get_book_title(driver):
    for sel in ("h1", "h2.font-weight-bold", "h2"):
        try:
            t = driver.find_element(By.CSS_SELECTOR, sel).text.strip()
            if t:
                return t
        except NoSuchElementException:
            continue
    return (driver.title or "").strip()


def collect_suggestions(driver):
    """Find suggested book URLs. Each suggestion card wraps an <h6 class=text-primary> in an <a>."""
    out, seen = [], set()
    for h in driver.find_elements(By.CSS_SELECTOR, "h6.text-primary"):
        try:
            link = h.find_element(By.XPATH, "./ancestor::a[1]")
        except NoSuchElementException:
            continue
        href = link.get_attribute("href") or ""
        if "dokumen.pub" not in href:
            continue
        href = normalize_url(href)
        if href in seen:
            continue
        seen.add(href)
        out.append(href)
    return out


def get_download_file_href(driver):
    """The DOWNLOAD FILE button on the canonical book page -> /download/<slug>.html link."""
    btn = WebDriverWait(driver, 15).until(
        EC.presence_of_element_located(
            (By.CSS_SELECTOR, "a.btn.btn-primary.btn-block")
        )
    )
    return btn.get_attribute("href")


COMPRESS_HOST_HINTS = ("compress-pdf", "obar.info", "rovea.info", "qoli.info", "tlum.info")


def get_compress_pdf_href(driver):
    """On the qdownload page, return the DOWNLOAD PDF button's href.

    The page can contain several `a.btn.btn-lg.btn-primary` elements (some pages
    re-use that styling for self-referential dokumen.pub links). The real
    DOWNLOAD PDF button is the one that points at a known compress-pdf mirror.
    Fall back to a "DOWNLOAD PDF" text match, then to the first candidate.
    """
    WebDriverWait(driver, 30).until(
        EC.presence_of_element_located(
            (By.CSS_SELECTOR, "a.btn.btn-lg.btn-primary")
        )
    )
    candidates = driver.find_elements(By.CSS_SELECTOR, "a.btn.btn-lg.btn-primary")
    text_match = None
    for el in candidates:
        href = el.get_attribute("href") or ""
        if any(h in href for h in COMPRESS_HOST_HINTS):
            return href
        if text_match is None and "DOWNLOAD PDF" in (el.text or "").upper():
            text_match = href
    if text_match:
        return text_match
    return candidates[0].get_attribute("href") if candidates else None


CONSENT_XPATHS = [
    "//p[@class='fc-button-label' and normalize-space(.)='Consent']/ancestor::button[1]",
    "//button[contains(@class,'fc-cta-consent')]",
    "//button[.//p[normalize-space(.)='Consent']]",
    "//button[normalize-space(.)='Consent']",
]

AD_CLOSE_SELECTORS = [
    "#dismiss-button-element",
    ".close-button#dismiss-button-element",
    "div.close-button",  # last resort; only used if visible
]


def dismiss_popups(driver):
    """Click any consent / ad-close overlays that appeared on the compress page.

    The compress mirrors (obar.info, rovea.info, qoli.info) sometimes show:
      - a Funding Choices consent dialog with <p class='fc-button-label'>Consent</p>
      - a Google vignette ad with <div class='close-button' id='dismiss-button-element'>
    Both block interactions until dismissed. Try main document first, then iframes.
    Returns the count of overlays dismissed in this pass.
    """
    dismissed = 0

    def try_click(elem):
        try:
            if not elem.is_displayed():
                return False
        except WebDriverException:
            return False
        try:
            elem.click()
            return True
        except WebDriverException:
            try:
                driver.execute_script("arguments[0].click();", elem)
                return True
            except WebDriverException:
                return False

    def scan_current_context():
        nonlocal dismissed
        # consent
        for xp in CONSENT_XPATHS:
            for el in driver.find_elements(By.XPATH, xp):
                if try_click(el):
                    dismissed += 1
                    time.sleep(0.5)
                    break
            if dismissed:
                break
        # ad close
        for sel in AD_CLOSE_SELECTORS:
            for el in driver.find_elements(By.CSS_SELECTOR, sel):
                if try_click(el):
                    dismissed += 1
                    time.sleep(0.5)
                    break

    # main document
    try:
        scan_current_context()
    except WebDriverException:
        pass

    # iframes (Funding Choices often renders inside an iframe)
    try:
        frames = driver.find_elements(By.CSS_SELECTOR, "iframe")
    except WebDriverException:
        frames = []
    for fr in frames:
        try:
            driver.switch_to.frame(fr)
        except WebDriverException:
            continue
        try:
            scan_current_context()
        except WebDriverException:
            pass
        finally:
            try:
                driver.switch_to.default_content()
            except WebDriverException:
                pass
        if dismissed:
            # don't keep clicking once we've dismissed something
            break

    return dismissed


class CaptchaDetected(Exception):
    """Raised when the compress page shows a reCAPTCHA challenge.

    The site triggers it when downloads come in too fast. We can't solve it
    programmatically, so the run aborts; the user should wait, then restart.
    """


CAPTCHA_SELECTORS = [
    ".recaptcha-checkbox-border",
    ".g-recaptcha",
    "iframe[src*='recaptcha']",
    "iframe[title*='recaptcha' i]",
    "iframe[title*='captcha' i]",
]


def is_captcha_present(driver):
    """Return True if a reCAPTCHA widget is rendered on the page (any frame)."""

    def visible_in_current():
        for sel in CAPTCHA_SELECTORS:
            for el in driver.find_elements(By.CSS_SELECTOR, sel):
                try:
                    if el.is_displayed():
                        return True
                except WebDriverException:
                    continue
        return False

    try:
        if visible_in_current():
            return True
    except WebDriverException:
        return False

    # also check any iframe that isn't the captcha frame itself (e.g. consent
    # frame chrome). Cheap because there are usually 0-3 frames on this page.
    try:
        frames = driver.find_elements(By.CSS_SELECTOR, "iframe")
    except WebDriverException:
        frames = []
    for fr in frames:
        try:
            driver.switch_to.frame(fr)
        except WebDriverException:
            continue
        try:
            if visible_in_current():
                driver.switch_to.default_content()
                return True
        except WebDriverException:
            pass
        finally:
            try:
                driver.switch_to.default_content()
            except WebDriverException:
                pass
    return False


def wait_for_compress_complete(driver, timeout):
    """Poll the compress page until the green DOWNLOAD button (.btn-success) is visible.

    Dismisses any consent dialog or interstitial ad that appears during the wait.
    Raises CaptchaDetected if a recaptcha widget appears (run should stop).
    """
    deadline = time.time() + timeout
    last_log = 0
    while time.time() < deadline:
        # opportunistically dismiss any overlay that may have appeared
        try:
            dropped = dismiss_popups(driver)
            if dropped:
                print(f"      dismissed {dropped} popup/ad")
        except WebDriverException:
            pass
        # bail out if a captcha appears — there's nothing we can do programmatically
        try:
            if is_captcha_present(driver):
                raise CaptchaDetected(
                    "reCAPTCHA appeared on the compress page; aborting run "
                    "(downloads are coming in too fast for the site)"
                )
        except WebDriverException:
            pass
        try:
            btn = driver.find_element(By.CSS_SELECTOR, "a.btn.btn-success")
            if btn.is_displayed():
                return btn
        except NoSuchElementException:
            pass
        elapsed = int(time.time() - (deadline - timeout))
        if elapsed - last_log >= 30:
            print(f"      ...still compressing ({elapsed}s elapsed)")
            last_log = elapsed
        time.sleep(COMPRESS_POLL_INTERVAL)
    raise TimeoutException("compress page did not finish in time")


# ---------- download tracking ----------

def list_pdfs(d):
    return {p.name for p in d.glob("*.pdf")}


def has_pending_download(d):
    return any(d.glob("*.crdownload")) or any(d.glob("*.tmp"))


def wait_for_download_complete(d, prev_files, timeout):
    deadline = time.time() + timeout
    new_file = None
    while time.time() < deadline:
        if not has_pending_download(d):
            current = list_pdfs(d)
            new = current - prev_files
            if new:
                new_file = next(iter(new))
                break
        time.sleep(1)
    if not new_file:
        raise TimeoutException("download did not finish in time")
    # let the writer finish flushing
    path = d / new_file
    last_size = -1
    for _ in range(15):
        try:
            size = path.stat().st_size
        except OSError:
            size = -1
        if size > 0 and size == last_size:
            break
        last_size = size
        time.sleep(1)
    return new_file


# ---------- fallback: dokumen.pub direct (manual captcha) ----------

DOWNLOAD_ORIGINAL_PDF_XPATHS = [
    "//button[normalize-space(.)='DOWNLOAD ORIGINAL PDF']",
    "//button[contains(., 'DOWNLOAD ORIGINAL PDF')]",
    "//button[contains(@class,'btn-block') and contains(., 'ORIGINAL')]",
]


def find_download_original_pdf_button(driver):
    """Return the visible DOWNLOAD ORIGINAL PDF <button> if present, else None."""
    for xp in DOWNLOAD_ORIGINAL_PDF_XPATHS:
        try:
            for el in driver.find_elements(By.XPATH, xp):
                try:
                    if el.is_displayed():
                        return el
                except WebDriverException:
                    continue
        except WebDriverException:
            continue
    return None


def trigger_qdownload_processing(driver):
    """On the qdownload page, click the DOWNLOAD PDF link via JS so the page
    starts its own ~120 s queue (which leads to the captcha + DOWNLOAD ORIGINAL
    PDF button). The link has target=_blank, so a click would open a stray tab
    and steal focus. We strip the target before clicking; if a tab still opens,
    we close it.
    """
    found = False
    try:
        for el in driver.find_elements(By.CSS_SELECTOR, "a.btn.btn-lg.btn-primary"):
            href = el.get_attribute("href") or ""
            txt = (el.text or "").upper()
            if any(h in href for h in COMPRESS_HOST_HINTS) or "DOWNLOAD PDF" in txt:
                try:
                    driver.execute_script(
                        "arguments[0].removeAttribute('target');"
                        "arguments[0].click();",
                        el,
                    )
                    found = True
                except WebDriverException:
                    pass
                break
    except WebDriverException:
        pass

    # Close any extra tabs the click may have produced and stay on the qdownload tab.
    try:
        windows = driver.window_handles
        if len(windows) > 1:
            primary = windows[0]
            for w in windows[1:]:
                try:
                    driver.switch_to.window(w)
                    driver.close()
                except WebDriverException:
                    pass
            driver.switch_to.window(primary)
    except WebDriverException:
        pass
    return found


def fallback_direct_download(driver, qdownload_url, prev_files,
                             button_wait=FALLBACK_BUTTON_WAIT,
                             user_wait=FALLBACK_USER_ACTION):
    """Run the dokumen.pub-direct download path with manual captcha.

    Steps:
      1. Navigate to the qdownload URL.
      2. Trigger the page's own queue (click DOWNLOAD PDF without leaving).
      3. Poll up to `button_wait` for the DOWNLOAD ORIGINAL PDF button.
      4. Print a console prompt and poll the pdfs/ folder until a new file
         appears (up to `user_wait`).

    Returns the new filename, or raises TimeoutException if the user does
    not solve the captcha in time / the button never appears.
    """
    print()
    print("    " + "=" * 66)
    print("    PRIMARY MIRROR STUCK -> falling back to dokumen.pub direct")
    print("    " + "=" * 66)
    print(f"    going back to: {qdownload_url}")
    goto(driver, qdownload_url)

    if trigger_qdownload_processing(driver):
        print("    triggered qdownload self-queue (the page's own ~120s wait)")
    else:
        print("    qdownload self-queue link not found; the page may already be ready")

    # Poll for the DOWNLOAD ORIGINAL PDF button to render.
    deadline = time.time() + button_wait
    last_log = 0
    btn = None
    print(f"    waiting up to {button_wait}s for the captcha+button to render...")
    while time.time() < deadline:
        # opportunistically dismiss consent overlays during the wait
        try:
            dismiss_popups(driver)
        except WebDriverException:
            pass
        btn = find_download_original_pdf_button(driver)
        if btn is not None:
            break
        elapsed = int(time.time() - (deadline - button_wait))
        if elapsed - last_log >= 30:
            print(f"      ...still waiting for button ({elapsed}s)")
            last_log = elapsed
        time.sleep(2)

    if btn is None:
        raise TimeoutException("DOWNLOAD ORIGINAL PDF button never appeared")

    print()
    print("    " + "*" * 66)
    print("    >>> ACTION REQUIRED IN THE CHROME WINDOW <<<")
    print("    1. Tick 'I'm not a robot' (the captcha checkbox)")
    print("    2. Click the 'DOWNLOAD ORIGINAL PDF' button")
    print(f"    Waiting up to {user_wait}s for the file to land in pdfs/ ...")
    print("    (Press Ctrl+C in this terminal to skip this book.)")
    print("    " + "*" * 66)
    print()

    return wait_for_download_complete(PDF_DIR, prev_files, user_wait)


# ---------- main per-book flow ----------

class AlreadyDownloaded(Exception):
    """Raised to skip a book that we've already pulled in a prior run.

    Carries the matching key so the caller can log a clear reason. The URL
    still goes into `processed` so we don't keep re-evaluating it.
    """

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def process_book(driver, url, state):
    canonical = normalize_url(url)
    print(f"\n=== {canonical}")

    # ---- EARLIEST DEDUP: scan pdfs/ by URL slug + ISBN ----
    # Catches files dropped into pdfs/ outside the script (manual downloads
    # named like `dokumen.pub_<slug>.pdf`, files copied from another machine,
    # etc.) so we never re-download something already on disk. Done before
    # opening Chrome on the page, to save the page-load.
    existing = find_existing_pdf_for_url(PDF_DIR, canonical)
    if existing is not None:
        path_existing, reason = existing
        raise AlreadyDownloaded(f"{reason}: {path_existing.name}")

    goto(driver, canonical)

    title = get_book_title(driver)         # h1, used for the filename
    page_title = get_page_title_tag(driver)  # raw <title>...</title>, the dedup key
    title_key = normalize_title(page_title)
    print(f"    title:      {title}")
    print(f"    page <title>: {page_title}")

    # ---- DEDUP: same book under a different URL ----
    # The user's rule: do not download the same file twice, ever — even across
    # sessions. We compare both the page <title> tag (after normalization) and
    # the slugified filename against state + disk.
    if title_key and title_key in state.get("titles", []):
        raise AlreadyDownloaded(f"<title> already downloaded: {page_title!r}")
    safe_for_filename = slugify_filename(title)
    target_path = PDF_DIR / f"{safe_for_filename}.pdf"
    if target_path.exists():
        raise AlreadyDownloaded(f"file already on disk: {target_path.name}")

    suggestions = collect_suggestions(driver)
    added = 0
    for s in suggestions:
        if s == canonical:
            continue
        if s in state["processed"] or s in state["queue"]:
            continue
        state["queue"].append(s)
        added += 1
    print(f"    suggestions: {len(suggestions)} found, {added} new -> queue")
    save_state(state)

    download_href = get_download_file_href(driver)
    print(f"    DOWNLOAD FILE -> {download_href}")
    goto(driver, download_href)
    # After the redirect from /download/ to /qdownload/, current_url is the
    # qdownload page. Remember it so the fallback path can come back here.
    qdownload_url = driver.current_url
    print(f"    qdownload   -> {qdownload_url}")

    compress_href = get_compress_pdf_href(driver)
    if not compress_href or not any(h in compress_href for h in COMPRESS_HOST_HINTS):
        # No compress mirror link on this page -> dokumen.pub doesn't expose a
        # downloadable compressed copy for this book. Skip rather than spin in
        # the compress-wait loop on a self-referential URL.
        raise RuntimeError(f"no compress-pdf mirror link on page (got {compress_href!r})")
    print(f"    DOWNLOAD PDF  -> {compress_href[:90]}{'...' if len(compress_href) > 90 else ''}")

    prev_files = list_pdfs(PDF_DIR)
    goto(driver, compress_href)
    print(f"    waiting for compress mirror (max {COMPRESS_TIMEOUT}s = {COMPRESS_TIMEOUT//60} min)...")
    new_file = None
    try:
        green_btn = wait_for_compress_complete(driver, COMPRESS_TIMEOUT)
        # The green button has target="_blank" on some variants; clicking opens
        # a new tab whose download Selenium can't easily track. Navigating
        # directly to the href in the same tab triggers the download reliably.
        click_href = green_btn.get_attribute("href")
        print(f"    compress complete -> navigating to download URL ({click_href})")
        if click_href:
            try:
                driver.get(click_href)
            except (TimeoutException, WebDriverException):
                # Chrome aborts navigation on a direct file download with
                # TimeoutException or net::ERR_ABORTED; that's expected — the
                # file is being saved.
                try:
                    driver.execute_script("window.stop();")
                except WebDriverException:
                    pass
        else:
            green_btn.click()
        print("    waiting for the PDF to finish writing...")
        new_file = wait_for_download_complete(PDF_DIR, prev_files, DOWNLOAD_TIMEOUT)
    except (TimeoutException, CaptchaDetected) as primary_err:
        # Primary path stuck or captcha-walled -> fall back to dokumen.pub
        # direct download with manual captcha.
        print(f"    primary path failed: {type(primary_err).__name__}: {primary_err}")
        new_file = fallback_direct_download(driver, qdownload_url, prev_files)

    print(f"    downloaded: {new_file}")

    safe = slugify_filename(title)
    src = PDF_DIR / new_file
    target = PDF_DIR / f"{safe}.pdf"
    final_name = new_file
    if target == src:
        # Already named correctly, nothing to do
        pass
    elif target.exists():
        # Hard rule: never produce "Foo (1).pdf". If the canonical name is
        # already taken, this download is a duplicate of an earlier one — drop
        # the freshly downloaded copy and keep the original on disk.
        try:
            src.unlink()
            print(f"    DUPLICATE: {target.name} already exists; deleted fresh copy")
        except OSError as e:
            print(f"    DUPLICATE: {target.name} already exists; could not remove fresh copy ({e})")
        final_name = target.name
    else:
        try:
            src.rename(target)
            final_name = target.name
            print(f"    renamed: {final_name}")
        except OSError as e:
            print(f"    rename failed ({e}); kept original name")

    if final_name not in state["downloaded_files"]:
        state["downloaded_files"].append(final_name)
    if title_key and title_key not in state["titles"]:
        state["titles"].append(title_key)
    state["processed"].append(canonical)
    save_state(state)
    return True


def main():
    seed = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_SEED
    seed = normalize_url(seed)

    state = load_state()
    if seed not in state["processed"] and seed not in state["queue"]:
        state["queue"].insert(0, seed)
        save_state(state)

    print(f"project : {PROJECT_DIR}")
    print(f"pdf dir : {PDF_DIR}")
    print(
        f"state   : processed={len(state['processed'])} "
        f"queue={len(state['queue'])} failed={len(state['failed'])}"
    )

    driver = make_driver()
    session_restarts = 0
    try:
        while state["queue"]:
            url = normalize_url(state["queue"].pop(0))
            if url in state["processed"]:
                save_state(state)
                continue
            downloaded_this_iter = False
            try:
                process_book(driver, url, state)
                downloaded_this_iter = True
            except CaptchaDetected as e:
                # Site is flagging us. There's nothing we can solve in code;
                # put the URL back, leave the queue intact, and exit so the
                # user can wait and resume later.
                print(f"    CAPTCHA: {e}")
                print("    aborting run; restart later (queue is preserved).")
                state["queue"].insert(0, url)
                save_state(state)
                break
            except AlreadyDownloaded as e:
                # Same book under a different URL slug, or file already on disk.
                # Mark processed (so we don't keep re-evaluating it) and skip
                # the inter-book pause — we did no work.
                print(f"    SKIP: {e.reason}")
                if url not in state["processed"]:
                    state["processed"].append(url)
                save_state(state)
                continue
            except KeyboardInterrupt:
                print("\ninterrupted by user; re-queuing current url")
                state["queue"].insert(0, url)
                save_state(state)
                break
            except (InvalidSessionIdException, NoSuchWindowException) as e:
                # Chrome was closed by the user or crashed mid-flow. Re-queue
                # the current url, restart the driver, and keep going.
                print(f"    ERROR Chrome session died ({type(e).__name__}); restarting driver")
                state["queue"].insert(0, url)
                save_state(state)
                try:
                    driver.quit()
                except Exception:
                    pass
                session_restarts += 1
                if session_restarts > 5:
                    print("    too many session restarts; giving up")
                    break
                time.sleep(3)
                driver = make_driver()
            except Exception as e:
                msg = str(e)
                # selenium sometimes wraps the dead session as a plain WebDriverException
                if "invalid session id" in msg.lower() or "no such window" in msg.lower():
                    print(f"    ERROR Chrome session died; restarting driver")
                    state["queue"].insert(0, url)
                    save_state(state)
                    try:
                        driver.quit()
                    except Exception:
                        pass
                    session_restarts += 1
                    if session_restarts > 5:
                        print("    too many session restarts; giving up")
                        break
                    time.sleep(3)
                    driver = make_driver()
                    continue
                print(f"    ERROR {type(e).__name__}: {e}")
                if url not in state["failed"]:
                    state["failed"].append(url)
                if url not in state["processed"]:
                    state["processed"].append(url)
                save_state(state)
            # Only honour the inter-book throttle when we actually triggered a
            # download — skips/errors don't hit the compress mirrors so they
            # don't move us closer to a captcha.
            if downloaded_this_iter and state["queue"]:
                print(f"    sleeping {PAUSE_BETWEEN_BOOKS}s before next book "
                      f"(captcha avoidance)")
                time.sleep(PAUSE_BETWEEN_BOOKS)
    finally:
        try:
            driver.quit()
        except Exception:
            pass

    state = load_state()
    print(
        f"\ndone. processed={len(state['processed'])} "
        f"queue={len(state['queue'])} failed={len(state['failed'])} "
        f"files={len(state['downloaded_files'])}"
    )


if __name__ == "__main__":
    main()
