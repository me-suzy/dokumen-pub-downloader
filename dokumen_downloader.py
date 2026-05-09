"""Bulk downloader for dokumen.pub via compress-pdf.qoli.info.

Workflow per book (replicates the manual flow described by the user):
  1. Open the canonical book page, e.g.
     https://dokumen.pub/oxford-handbook-of-emergency-medicine.html
  2. Read the suggestion cards (h6.text-primary) and queue their URLs.
  3. Follow the "DOWNLOAD FILE" button -> /qdownload/<slug>.html
  4. Read the "DOWNLOAD PDF" button href (compress-pdf-free.obar.info -> qoli.info).
  5. Navigate to the compress URL, poll until the green DOWNLOAD button appears.
  6. Click DOWNLOAD, wait for the .pdf to finish in pdfs/, rename it to the book title.
  7. Mark the canonical URL as processed in state.json so it is never retried,
     even across days or fresh runs.

Run:
    python dokumen_downloader.py [seed_url]

Default seed is the Oxford Handbook of Emergency Medicine page.

State files (created next to the script):
    state.json        persistent queue + processed list (cross-session dedup)
    pdfs/             downloaded PDF files

Tested with Chrome via Selenium Manager (no manual chromedriver needed).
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
COMPRESS_TIMEOUT = 900       # up to 15 min for slow queues
DOWNLOAD_TIMEOUT = 900       # up to 15 min for big PDFs
COMPRESS_POLL_INTERVAL = 3
# 3 minutes between books — dokumen.pub's compress mirrors trip a recaptcha
# when downloads come in too fast. Slowing the cadence is the workaround;
# faster than this triggers the captcha and the whole run has to stop.
PAUSE_BETWEEN_BOOKS = 180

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

    compress_href = get_compress_pdf_href(driver)
    if not compress_href or not any(h in compress_href for h in COMPRESS_HOST_HINTS):
        # No compress mirror link on this page -> dokumen.pub doesn't expose a
        # downloadable compressed copy for this book. Skip rather than spin in
        # the compress-wait loop on a self-referential URL.
        raise RuntimeError(f"no compress-pdf mirror link on page (got {compress_href!r})")
    print(f"    DOWNLOAD PDF  -> {compress_href[:90]}{'...' if len(compress_href) > 90 else ''}")

    prev_files = list_pdfs(PDF_DIR)
    goto(driver, compress_href)
    print("    waiting for compress-pdf.qoli.info...")
    green_btn = wait_for_compress_complete(driver, COMPRESS_TIMEOUT)
    # The green button has target="_blank" on some variants; clicking opens a new tab
    # whose download Selenium can't easily track. Navigating directly to the href in
    # the same tab triggers the download reliably and keeps tab management simple.
    download_href = green_btn.get_attribute("href")
    print(f"    compress complete -> navigating to download URL ({download_href})")
    if download_href:
        try:
            driver.get(download_href)
        except (TimeoutException, WebDriverException):
            # Chrome aborts navigation on a direct file download with TimeoutException
            # or net::ERR_ABORTED; that's expected — the file is being saved.
            try:
                driver.execute_script("window.stop();")
            except WebDriverException:
                pass
    else:
        green_btn.click()

    print("    waiting for the PDF to finish writing...")
    new_file = wait_for_download_complete(PDF_DIR, prev_files, DOWNLOAD_TIMEOUT)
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
