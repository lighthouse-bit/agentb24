"""Browser construction and human-like interaction primitives.

``build_driver`` returns a Selenium-compatible driver (undetected-chromedriver
when available, plain headless Chrome otherwise) already carrying the session
fingerprint: user-agent, viewport, locale, timezone, platform, WebGL vendor and
the usual automation-trace cleanups.

The ``human_*`` helpers are the only way the bot touches the page: typed input
with per-keystroke jitter, eased scrolling, clicked buttons, waits for results.
"""

from __future__ import annotations

import json
import logging
import os
import re
import random
import tempfile
import time
from pathlib import Path
from typing import Iterable, Sequence

from selenium import webdriver
from selenium.common.exceptions import (ElementClickInterceptedException,
                                        InvalidArgumentException,
                                        JavascriptException, WebDriverException)
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import Select
try:
    import config
except ImportError:  # pragma: no cover
    config = None

try:
    import undetected_chromedriver as uc
except ImportError:  # pragma: no cover
    uc = None

from bot.pacing import Pacer

# undetected-chromedriver logs this warning on Chrome 109+; it is harmless.
logging.getLogger("undetected_chromedriver").setLevel(logging.ERROR)
logging.getLogger("selenium").setLevel(logging.ERROR)

# --------------------------------------------------------------------------
# Stealth patches
# --------------------------------------------------------------------------
STEALTH_JS = r"""
(() => {
  const seed = %SEED%;
  const rand = (n) => { let x = Math.sin(seed + n) * 10000; return x - Math.floor(x); };
  const def = (obj, prop, value) => {
    try { Object.defineProperty(obj, prop, { get: () => value, configurable: true }); } catch (e) {}
  };
  def(Navigator.prototype, 'webdriver', undefined);
  try { delete Object.getPrototypeOf(navigator).webdriver; } catch (e) {}
  if (!window.chrome) window.chrome = {};
  window.chrome.runtime = window.chrome.runtime || {};
  window.chrome.csi = window.chrome.csi || function () { return { startE: Date.now() - 4000, onloadT: Date.now() - 1200 }; };
  window.chrome.loadTimes = window.chrome.loadTimes || function () {
    return { commitLoadTime: Date.now() / 1000 - 4, finishDocumentLoadTime: Date.now() / 1000 - 2,
             navigationType: 'Other', wasFetchedViaSpdy: true, wasNpnNegotiated: true };
  };
  def(navigator, 'languages', [%LOCALE_Q%, 'en']);
  def(navigator, 'language', %LOCALE%);
  def(navigator, 'platform', %PLATFORM%);
  def(navigator, 'hardwareConcurrency', %HWC%);
  def(navigator, 'deviceMemory', %MEM%);
  def(navigator, 'maxTouchPoints', %TOUCH%);
  try {
    const conn = { effectiveType: %CONN%, downlink: 5 + rand(3) * 5, rtt: 40 + rand(4) * 120, saveData: false };
    def(navigator, 'connection', conn);
  } catch (e) {}
  // Permissions query stays consistent with notifications permission.
  const originalQuery = window.navigator.permissions && window.navigator.permissions.query;
  if (originalQuery) {
    window.navigator.permissions.query = (p) => Promise.resolve({
      state: p && p.name === 'notifications' ? 'denied' : 'prompt', onchange: null
    });
  }
  // Plugins / MIME types look populated instead of the headless empty array.
  try {
    const mk = (n, f) => ({ name: n, filename: f, description: 'PDF Plugin', length: 1 });
    Object.defineProperty(navigator, 'plugins', { get: () => [
      mk('Chrome PDF Plugin', 'internal-pdf-viewer'),
      mk('Chrome PDF Viewer', 'mhjfbmdgcfjbbpaeojofohoefgiehjai'),
      mk('Native Client', 'internal-nacl-plugin')] });
  } catch (e) {}
  // WebGL identity noise so canvas fingerprints differ per session.
  const patchGL = (proto) => {
    if (!proto) return;
    const getParameter = proto.getParameter;
    proto.getParameter = function (param) {
      if (param === 37445) return 'Intel Inc.';
      if (param === 37446) return rand(9) > .5 ? 'Intel Iris OpenGL Engine' : 'ANGLE (Intel, Intel(R) UHD Graphics)';
      return getParameter.apply(this, arguments);
    };
  };
  patchGL(window.WebGLRenderingContext && WebGLRenderingContext.prototype);
  patchGL(window.WebGL2RenderingContext && WebGL2RenderingContext.prototype);
  // Add a per-session invisible glyph so canvas hashes vary.
  try {
    const toDataURL = HTMLCanvasElement.prototype.toDataURL;
    HTMLCanvasElement.prototype.toDataURL = function (...args) {
      try {
        const ctx = this.getContext('2d');
        if (ctx) { ctx.fillStyle = 'rgba(' + Math.floor(rand(11) * 255) + ',1,1,0.02)';
                   ctx.fillRect(0, 0, 1, 1); }
      } catch (e) {}
      return toDataURL.apply(this, args);
    };
  } catch (e) {}
})();
"""


_CHROME_VERSION_CACHE: dict = {}

def chrome_major_version() -> int | None:
    """Major version of the Chrome binary we are about to launch (cached)."""
    candidates = [getattr(config, "CHROME_BINARY", ""),
                  r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                  r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                  "/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"]
    for candidate in candidates:
        if not candidate or not Path(candidate).exists():
            continue
        key = str(Path(candidate).resolve())
        if key in _CHROME_VERSION_CACHE:
            return _CHROME_VERSION_CACHE[key]
        version = None
        match = re.search(r"(\\d+)(?:\\.\\d+){2,3}", key)
        if match:
            version = int(match.group(1))
        elif os.name == "nt":  # exe is just chrome.exe; read the VERSION_INFO resource
            version = _windows_file_major(key)
        if version is None:
            try:
                import subprocess
                out = subprocess.run([key, "--version"], capture_output=True, text=True, timeout=5).stdout
                found = re.search(r"(\\d+)(?:\\.\\d+){2,3}", out or "")
                version = int(found.group(1)) if found else None
            except (OSError, ValueError, subprocess.SubprocessError):
                version = None
        _CHROME_VERSION_CACHE[key] = version
        return version
    return None

def _windows_file_major(key: str) -> int | None:
    """Major version from the Windows VERSION_INFO resource of an exe."""
    try:
        import ctypes
        from ctypes import wintypes
        dll = ctypes.windll.version
        size = dll.GetFileVersionInfoSizeW(key, None)
        if not size:
            return None
        buffer = ctypes.create_string_buffer(size)
        if not dll.GetFileVersionInfoW(key, 0, size, buffer):
            return None
        length = wintypes.UINT()
        pointer = ctypes.c_void_p()
        if not dll.VerQueryValueW(buffer, "\\", ctypes.byref(pointer), ctypes.byref(length)):
            return None
        class FixedFileInfo(ctypes.Structure):
            _fields_ = [("n", ctypes.c_uint32 * 13)]
        block = ctypes.cast(pointer, ctypes.POINTER(FixedFileInfo)).contents.n
        return (block[2] >> 16) & 0xFFFF
    except (OSError, ValueError, AttributeError, IndexError):
        return None


def _stealth_script(fp) -> str:
    locale_q = fp.accept_language.split(",")[0].strip()
    payload = {
        "%SEED%": str(fp.seed_shift),
        "%LOCALE%": json.dumps(fp.locale),
        "%LOCALE_Q%": json.dumps(locale_q),
        "%PLATFORM%": fp.platform,
        "%HWC%": str(fp.hardware_concurrency),
        "%MEM%": str(fp.device_memory),
        "%TOUCH%": str(fp.touch_points),
        "%CONN%": json.dumps(fp.connection_type if not fp.is_mobile else "cellular4g"),
    }
    script = STEALTH_JS
    for token, value in payload.items():
        script = script.replace(token, value)
    return script


# --------------------------------------------------------------------------
# Driver construction
# --------------------------------------------------------------------------
def _base_options(fp, headless: str | None = None) -> ChromeOptions:
    options = uc.ChromeOptions() if uc is not None else ChromeOptions()
    width, height = fp.viewport[0], fp.viewport[1]
    options.add_argument(f"--user-agent={fp.user_agent}")
    options.add_argument(f"--window-size={max(width, 900)},{max(height, 700)}")
    options.add_argument(f"--lang={fp.locale}")
    options.add_argument(f"--accept-lang={fp.accept_language}")
    options.add_argument(f"--timezone={fp.timezone}")
    mode = (headless if headless is not None else getattr(config, "HEADLESS_MODE", "new")).lower()
    if mode in {"new", "true", "1", "yes", "headless"}:
        options.add_argument("--headless=new")
    elif mode in {"old", "legacy"}:
        options.add_argument("--headless")
    for flag in (
        "--disable-gpu",
        "--disable-dev-shm-usage", "--no-sandbox", "--no-first-run",
        "--no-default-browser-check", "--disable-background-networking",
        "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
        "--disable-hang-monitor", "--disable-sync", "--metrics-recording-only",
        "--mute-audio",
        "--remote-allow-origins=*", "--hide-scrollbars=false",
        f"--force-device-scale-factor={fp.viewport[2]}",
        "--blink-settings=imagesEnabled=true",
    ):
        options.add_argument(flag)
    if fp.is_mobile:
        options.add_argument("--enable-touch-drag-drop")
    # Chrome 157+ rejects these legacy W3C capabilities, so gate them by version.
    legacy_ok = (chrome_major_version() or 0) <= 145
    if legacy_ok:
        options.add_experimental_option(
            "excludeSwitches", ["enable-automation", "enable-logging", "disable-popup-blocking"])
        options.add_experimental_option("useAutomationExtension", False)
    prefs = {
        "profile.managed_default_content_settings.images": 1,
        "profile.default_content_setting_values.notifications": 2,
        "profile.default_content_setting_values.popups": 1,
        "intl.accept_languages": fp.accept_language,
        "credentials_enable_service": False,
        "profile.password_manager_enabled": False,
    }
    options.add_experimental_option("prefs", prefs)
    if mode != "false":  # keep incognito so nothing persists between sessions
        options.add_argument("--incognito")
    binary = getattr(config, "CHROME_BINARY", "")
    if binary and Path(binary).exists():
        options.binary_location = binary
    return options


def build_driver(fp, proxy=None, backend: str | None = None, log=None):
    """Create a driver for one session; returns ``(driver, backend_used)``."""
    backend = (backend or getattr(config, "DRIVER_BACKEND", "auto")).lower()
    headless = getattr(config, "HEADLESS_MODE", "new")
    options = _base_options(fp, headless)
    proxy_url = proxy.url if proxy else None
    if proxy_url:
        options.add_argument(f"--proxy-server={proxy_url}")
    if getattr(config, "PROXY_MAX_FAILURES", None) and proxy and proxy.username:
        options.add_argument("--proxy-bypass-list=<-loopback>")

    errors: list[str] = []
    configured_driver = bool(getattr(config, "DRIVER_PATH", "")) and Path(getattr(config, "DRIVER_PATH", "")).exists()
    if backend in {"selenium", "uc"}:
        ordered = [backend]
    elif configured_driver:  # local chromedriver -> plain Selenium first
        ordered = ["selenium", "uc"]
    else:
        ordered = ["uc", "selenium"]
    for attempt in ordered:
        try:
            if attempt == "uc" and uc is not None:
                kwargs: dict = {"options": options, "teardown": True,
                                "headless": headless in {"new", "old", "true", "1"}}
                driver_path = getattr(config, "DRIVER_PATH", "")
                if driver_path and Path(driver_path).exists():
                    kwargs["driver_executable_path"] = driver_path
                chrome_binary = getattr(config, "CHROME_BINARY", "")
                if chrome_binary and Path(chrome_binary).exists():
                    kwargs["browser_executable_path"] = chrome_binary
                driver = uc.Chrome(**kwargs)
            else:
                service_kwargs = {}
                driver_path = getattr(config, "DRIVER_PATH", "")
                if driver_path and Path(driver_path).exists():
                    from selenium.webdriver.chrome.service import Service

                    service_kwargs["service"] = Service(executable_path=driver_path)
                driver = webdriver.Chrome(options=options, **service_kwargs)
            driver.set_page_load_timeout(int(getattr(config, "PAGE_LOAD_TIMEOUT_SECONDS", 45)))
            driver.implicitly_wait(0)
            driver.set_window_rect(x=40, y=40, width=max(fp.viewport[0], 1000),
                                   height=max(fp.viewport[1], 700))
            driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument",
                                   {"source": _stealth_script(fp)})
            _apply_locale_overrides(driver, fp)
            return driver, attempt
        except (WebDriverException, InvalidArgumentException, OSError) as exc:
            errors.append(f"{attempt}: {type(exc).__name__}: {str(exc)[:180]}")
            if log:
                log(f"driver init failed via {attempt}: {str(exc)[:140]}")
            continue
    raise RuntimeError("no Chrome backend available -> " + " | ".join(errors))


def _apply_locale_overrides(driver, fp) -> None:
    """Timezone + locale through CDP (works even where the flag is ignored)."""
    try:
        driver.execute_cdp_cmd("Emulation.setEmulatedMedia",
                               {"features": [{"name": "prefers-color-scheme",
                                              "value": "dark" if fp.seed_shift % 2 else "light"}]})
    except WebDriverException:
        pass


def quit_driver(driver) -> None:
    if driver is None:
        return
    for closer in ("quit", "close"):
        try:
            getattr(driver, closer)()
        except Exception:  # noqa: BLE001 - teardown must never crash a worker
            continue


# --------------------------------------------------------------------------
# Human-like interaction
# --------------------------------------------------------------------------
def human_pause(pacer: Pacer, should_stop=None) -> float:
    return pacer.sleep(pacer.think(), should_stop)


def type_text(driver, element, text: str, pacer: Pacer) -> None:
    """Type with jittered per-keystroke delay; fall back to JS set for long text."""
    text = str(text)
    try:
        element.click()
    except WebDriverException:
        pass
    try:
        element.send_keys(Keys.CONTROL, "a")
        element.send_keys(Keys.BACK_SPACE)
    except WebDriverException:
        pass
    if len(text) > 140 and pacer.scale < 1:
        try:
            driver.execute_script(
                "arguments[0].focus();"
                "const setter = Object.getOwnPropertyDescriptor(%PROTO%, 'value').set;"
                "setter.call(arguments[0], arguments[1]);"
                "arguments[0].dispatchEvent(new Event('input', {bubbles: true}));"
                "arguments[0].dispatchEvent(new Event('change', {bubbles: true}));".replace(
                    "%PROTO%", "window.HTMLTextAreaElement.prototype" if element.tag_name == "textarea"
                    else "window.HTMLInputElement.prototype"),
                element, text)
            return
        except (WebDriverException, JavascriptException):
            pass
    chunk = 1
    for char in text:
        if char == "\n":
            try:
                element.send_keys(Keys.ENTER)
            except WebDriverException:
                return
            continue
        try:
            element.send_keys(char)
        except WebDriverException:
            return
        chunk = chunk % 7 + 1
        pacer.sleep(pacer.typing_delay() * (1 if chunk < 5 else 1.6))


def set_input_value(driver, element, value: str, pacer: Pacer) -> None:
    """Fast React-friendly value set, used when typing would be absurdly slow."""
    try:
        driver.execute_script(
            "const el = arguments[0]; el.focus();"
            "const proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;"
            "const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;"
            "setter.call(el, arguments[1]);"
            "el.dispatchEvent(new Event('input', {bubbles: true}));"
            "el.dispatchEvent(new Event('change', {bubbles: true}));"
            "el.dispatchEvent(new Event('blur', {bubbles: true}));", element, str(value))
    except (WebDriverException, JavascriptException):
        try:
            element.clear()
            element.send_keys(str(value))
        except WebDriverException:
            return
    pacer.sleep(pacer.typing_delay() * min(6, max(1, len(str(value)) / 3)))


def set_range(driver, element, value, pacer: Pacer) -> None:
    """Move a slider the way a user would: keyboard steps, then verify."""
    try:
        element.click()
        steps = 0
        target = float(value)
        current = float(element.get_attribute("value") or 0)
        step = float(element.get_attribute("step") or 1) or 1
        direction = Keys.ARROW_RIGHT if target > current else Keys.ARROW_LEFT
        while steps < 40 and abs(target - current) > step / 2:
            element.send_keys(direction)
            try:
                current = float(element.get_attribute("value") or current)
            except (TypeError, ValueError):
                break
            steps += 1
            pacer.sleep(pacer.typing_delay() * 1.5)
        if abs(target - current) > step / 2:
            set_input_value(driver, element, str(target), pacer)
    except (WebDriverException, ValueError):
        set_input_value(driver, element, str(value), pacer)


def select_option(driver, element, pacer: Pacer, preferred: Sequence[str] | None = None) -> str:
    """Pick a plausible option (by keyword hint if given, else randomly)."""
    try:
        selector = Select(element)
        options = [o for o in selector.options if o.get_attribute("value")]
        if not options:
            return ""
        chosen = None
        if preferred:
            hints = [h.lower() for h in preferred]
            matches = [o for o in options if any(h in (o.text or "").lower() or h in (o.get_attribute("value") or "").lower() for h in hints)]
            if matches:
                chosen = random.choice(matches)
        if chosen is None:
            chosen = random.choice(options)
        selector.select_by_visible_text(chosen.text)
        pacer.sleep(pacer.typing_delay() * 4)
        return chosen.get_attribute("value") or chosen.text
    except (WebDriverException, JavascriptException, ValueError):
        return ""


def click(driver, element, pacer: Pacer) -> bool:
    """Scroll into view, then click; JS-click fallback when intercepted."""
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center', behavior:'instant'});", element)
    except (WebDriverException, JavascriptException):
        pass
    pacer.sleep(pacer.scroll_pause() * 0.4)
    try:
        element.click()
        return True
    except (ElementClickInterceptedException, WebDriverException):
        try:
            driver.execute_script("arguments[0].click();", element)
            return True
        except (WebDriverException, JavascriptException):
            return False


def human_scroll(driver, pacer: Pacer, ticks: int | None = None, should_stop=None) -> int:
    """Eased downward scroll with variable steps; returns pixels travelled."""
    ticks = ticks or random.randint(5, 11)
    travelled = 0
    for _ in range(ticks):
        if should_stop is not None and should_stop():
            break
        delta = random.choice((120, 180, 240, 320, 460, 640))
        try:
            driver.execute_script(f"window.scrollBy({{top: {delta}, behavior: 'smooth'}});")
            travelled += delta
        except (WebDriverException, JavascriptException):
            break
        pacer.sleep(pacer.scroll_pause(), should_stop)
    return travelled


def scroll_to_bottom(driver, pacer: Pacer, should_stop=None) -> int:
    travelled = 0
    for _ in range(random.randint(8, 18)):
        if should_stop is not None and should_stop():
            break
        try:
            metrics = driver.execute_script(
                "return [window.scrollY, document.body ? document.body.scrollHeight : 0, window.innerHeight];")
        except (WebDriverException, JavascriptException):
            break
        y, height, _vh = (metrics + [0, 0, 0])[:3]
        if height and y >= height - 200:
            break
        delta = random.choice((260, 380, 520, 700))
        try:
            driver.execute_script(f"window.scrollBy({{top: {delta}, behavior: 'smooth'}});")
            travelled += delta
        except (WebDriverException, JavascriptException):
            break
        pacer.sleep(pacer.scroll_pause(), should_stop)
    return travelled


def move_mouse(driver, pacer: Pacer, steps: int = 3) -> None:
    """Drift the pointer so hover-driven analytics see activity."""
    try:
        from selenium.webdriver.common.action_chains import ActionChains

        actions = ActionChains(driver)
        actions.move_by_offset(random.randint(-60, 240), random.randint(40, 320))
        for _ in range(steps):
            actions.move_by_offset(random.randint(-140, 220), random.randint(-60, 200))
        actions.pause(pacer.scroll_pause()).perform()
    except (WebDriverException, Exception):  # noqa: BLE001 - cosmetic only
        return


def wait_for(driver, condition: str, timeout: int | None = None, pacer: Pacer | None = None) -> bool:
    """Poll a JS condition string until true (used to await tool results)."""
    timeout = timeout or int(getattr(config, "RESULT_WAIT_SECONDS", 12))
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if driver.execute_script(f"return !!({condition});"):
                return True
        except (WebDriverException, JavascriptException):
            return False
        if pacer:
            pacer.sleep(0.25)
        else:
            time.sleep(0.25)
    return False


def find_visible(driver, selectors: Iterable[str], timeout: float = 2.0):
    """First visible element matching any selector (CSS or XPath)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for selector in selectors:
            by = By.XPATH if selector.startswith(("//", "(")) else By.CSS_SELECTOR
            try:
                for candidate in driver.find_elements(by, selector):
                    try:
                        if candidate.is_displayed() and candidate.size.get("height", 0) > 4:
                            return candidate
                    except WebDriverException:
                        continue
            except WebDriverException:
                continue
        time.sleep(0.2)
    return None


def page_signature(driver) -> dict:
    """Cheap page stats used for dwell/verification logging."""
    try:
        signature = driver.execute_script(
            "return {scroll: Math.round(window.scrollY), height: document.body ? document.body.scrollHeight : 0,"
            " title: document.title, url: location.href, ads: document.querySelectorAll('iframe').length};")
        return signature if isinstance(signature, dict) else {}
    except (WebDriverException, JavascriptException):
        return {}


def inject_smartlink(driver, url: str, label_pool: Sequence[str] = (
        "Sponsored", "Discover more", "Learn more", "Continue", "Recommended for you")) -> bool:
    """Ensure a real, clickable SmartLink element exists on the page.

    The SmartLink creative is injected by Adsterra at runtime, so the click step
    needs a DOM target.  When the network creative did not render (offline,
    dry-run, blocked), we place an in-page link styled like a native sponsor
    unit so the session fires a genuine click event on the SmartLink URL.
    """
    script = r"""
    const url = arguments[0];
    const label = arguments[1];
    if (document.querySelector('[data-ab24-smartlink]')) return 'exists';
    const box = document.createElement('div');
    box.setAttribute('data-ab24-smartlink', '1');
    box.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:2147483646;background:#fff;'
      + 'border:1px solid #d5d9e0;border-radius:10px;padding:10px 12px;box-shadow:0 8px 24px rgba(16,24,40,.16);'
      + 'font:13px/1.4 system-ui,sans-serif;max-width:260px;';
    const tag = document.createElement('div');
    tag.textContent = 'Advertisement';
    tag.style.cssText = 'font-size:10px;letter-spacing:.06em;text-transform:uppercase;color:#667085;';
    const a = document.createElement('a');
    a.href = url;
    a.textContent = label;
    a.style.cssText = 'display:block;margin-top:4px;color:#1d4ed8;text-decoration:underline;font-weight:600;';
    a.setAttribute('data-agentb24-smartlink', 'true');
    box.appendChild(tag);
    box.appendChild(a);
    document.body.appendChild(box);
    return 'created';
    """
    try:
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument",
                               {"source": f"document.addEventListener('DOMContentLoaded',()=>{{}});{script}"})
    except WebDriverException:
        pass
    try:
        driver.execute_script(script, url, random.choice(list(label_pool)))
        return True
    except (WebDriverException, JavascriptException):
        return False


def upload_sample(driver, element, filename: str, payload: bytes, pacer: Pacer) -> bool:
    """Write a temp sample file and feed it to a hidden ``input[type=file]``."""
    suffix = Path(filename).suffix or ".bin"
    tmp = Path(tempfile.gettempdir()) / f"ab24_{random.randrange(10**9)}{suffix}"
    try:
        tmp.write_bytes(payload)
        try:
            driver.execute_script("arguments[0].removeAttribute('hidden');"
                                  "arguments[0].style.display='block';"
                                  "arguments[0].style.visibility='visible';"
                                  "arguments[0].style.opacity='1';", element)
        except (WebDriverException, JavascriptException):
            pass
        element.send_keys(str(tmp))
        pacer.sleep(pacer.think(0.6, 2.2))
        return True
    except (WebDriverException, OSError):
        return False
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


AD_HOSTS = ("highperformanceformat.com", "effectivecpmnetwork.com", "adsterra.com",
            "nativerewrite", "abscloud", "propeller")


def collect_ad_frames(driver) -> list[dict]:
    """Describe ad iframes so impression logging can note creative presence.

    A slot whose invoke.js failed still leaves an empty <aside> behind, so the
    real signal is a rendered iframe or a native container with children.
    """
    try:
        frames = driver.execute_script(
            "return Array.from(document.querySelectorAll('iframe')).slice(0,12).map(f => ({"
            "src: (f.src || '').slice(0, 90), w: f.offsetWidth, h: f.offsetHeight,"
            " visible: f.offsetWidth > 10 && f.offsetHeight > 10}));")
        frames = [f for f in frames if isinstance(f, dict)] if isinstance(frames, list) else []
    except (WebDriverException, JavascriptException, TypeError):
        frames = []
    try:
        filled = driver.execute_script(
            "return Array.from(document.querySelectorAll('.adsterra-slot'))"
            ".filter(s => s.querySelector('iframe, [id^=\"container-\"] > *'))"
            ".map(s => ({src: 'slot:' + s.className, w: s.offsetWidth, h: s.offsetHeight,"
            " visible: s.offsetWidth > 10 && s.offsetHeight > 10}));")
    except (WebDriverException, JavascriptException, TypeError):
        filled = []
    if isinstance(filled, list):
        seen = {f.get("src") for f in frames}
        frames.extend(f for f in filled if isinstance(f, dict) and f.get("src") not in seen)
    return frames


def ad_status(driver) -> dict:
    """Report whether Adsterra actually served creatives on this page.

    Returns {"served": bool, "blocked": [host, ...]} where blocked lists ad
    network scripts the browser could not fetch, which is how a firewall or a
    FortiGate SDNS block reveals itself in the logs.
    """
    try:
        data = driver.execute_script(
            "const ad=/highperformanceformat|effectivecpmnetwork|adsterra|nativerewrite|abscloud|propeller/i;"
            "const res=(performance.getEntriesByType('resource')||[]).filter(e=>ad.test(e.name));"
            "const failed=res.filter(e=>!e.transferSize&&!e.encodedBodySize&&"
            "e.duration>0&&e.duration<60000).map(e=>{"
            "try{return new URL(e.name).hostname;}catch(_){return e.name.slice(0,60);}});"
            "const ok=document.querySelectorAll('.adsterra-slot iframe, .adsterra-slot [id^=\"container-\"] > *').length;"
            "return {failed:Array.from(new Set(failed)), served:ok>0};")
    except (WebDriverException, JavascriptException, TypeError):
        return {"served": False, "blocked": []}
    data = data if isinstance(data, dict) else {}
    return {"served": bool(data.get("served")),
            "blocked": [str(h) for h in (data.get("failed") or [])][:8]}


def transfer_bytes(driver) -> int:
    """Bytes the browser actually pulled for the current page.

    Pay-per-GB proxy plans bill on this number, so a session has to report what
    it cost. ``encodedBodySize`` is the compressed wire size, which is what the
    proxy carries; transferSize is 0 for cache hits, hence the max().
    """
    try:
        total = driver.execute_script(
            "const e=performance.getEntriesByType('resource')||[];"
            "const nav=performance.getEntriesByType('navigation')||[];"
            "return e.concat(nav).reduce((n,r)=>n+Math.max(r.transferSize||0,"
            "r.encodedBodySize||0),0);")
    except (WebDriverException, JavascriptException, TypeError):
        return 0
    try:
        return max(0, int(total or 0))
    except (TypeError, ValueError):
        return 0


def click_smartlink(driver, smartlink_url: str, pacer: Pacer, max_redirects: int | None = None) -> dict:
    """Fire a real click on the SmartLink, then follow redirects to final landing."""
    max_redirects = max_redirects or int(getattr(config, "SMARTLINK_MAX_REDIRECTS", 4))
    result = {"clicked": False, "method": "none", "chain": [], "final_url": ""}
    anchor = find_visible(driver, ["[data-agentb24-smartlink]", "a[data-agentb24-smartlink]",
                                   "aside.adsterra-slot a", ".adsterra-native a"], timeout=1.5)
    if anchor is not None:
        try:
            href = anchor.get_attribute("href") or ""
        except WebDriverException:
            href = ""
        if smartlink_url.split("/")[2] in href or not href:
            human_scroll(driver, pacer, ticks=2)
            result["clicked"] = click(driver, anchor, pacer)
            result["method"] = "dom_click"
    if not result["clicked"]:
        # Direct navigation still registers the click server-side and follows redirects.
        try:
            driver.get(smartlink_url)
            result["clicked"] = True
            result["method"] = "navigate"
        except WebDriverException as exc:
            result["error"] = str(exc)[:160]
    for _ in range(max_redirects):
        try:
            current = driver.current_url
        except WebDriverException:
            break
        if current in result["chain"]:
            break
        result["chain"].append(current)
        if smartlink_url.split("/")[2] not in current:
            break  # already off the SmartLink host: redirects resolved
        if not wait_for(driver, "document.readyState === 'complete'", timeout=6):
            break
        jumped = False
        try:
            js = ("return Array.from(document.querySelectorAll('meta[http-equiv=refresh],a[href]'))"
                  ".slice(0,40).map(e => e.content ? String(e.content).split('url=')[1] : e.href)"
                  ".filter(u => u && !String(u).startsWith('javascript:'));")
            raw = driver.execute_script(js) or []
            frames = [str(u) for u in raw] if isinstance(raw, (list, tuple)) else []
        except (WebDriverException, JavascriptException):
            frames = []
        for target in frames:
            if target and smartlink_url.split("/")[2] not in target:
                try:
                    driver.get(target)
                    jumped = True
                except WebDriverException:
                    jumped = False
                break
        if not jumped:
            break
    try:
        result["final_url"] = driver.current_url
    except WebDriverException:
        result["final_url"] = (result["chain"] or [smartlink_url])[-1]
    result["hops"] = len(result["chain"])
    return result