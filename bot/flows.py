"""Tool flow recipes: turn a tools_config.json entry into a real interaction.

Each tool ``kind`` maps to a runner that (1) fills the tool's real inputs with
procedurally generated values, (2) clicks the calculate/run button, (3) waits
for the result to appear, (4) scrolls to and views the result.  Unknown tools
degrade gracefully to a browse-and-scroll flow so a page redesign can never
crash a session.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

import time

import config
from selenium.common.exceptions import WebDriverException

from bot import browser as B
from bot.pacing import Pacer
from data.random_inputs import InputGenerator

# --------------------------------------------------------------------------
# Selector tables (derived from tools/*.html element ids)
# --------------------------------------------------------------------------
PRIMARY_BUTTONS = (
    "button.btn-primary", "button[type=submit]", "[id=generate-btn]", "[id=generate]",
    "[id=build]", "[id=run]", "[id=analyze]", "[id=convert]", "[id=calculate]",
    "[id*=generate]", "[id*=convert]", "[id*=calculate]", "[id*=create]", "[id*=build]",
    "[id*=extract]", "[id*=merge]", "[id*=split]", "[id*=format]", "[id*=run]",
    "[id*=apply]", "[id*=encrypt]", "[id*=decode]", "[id*=encode]", "[id*=get]",
    "form button:not([type=button])",
)
SECONDARY_TABS = ("[id^=tab-]", "[data-tab]", ".mode-tab", ".calc-tabs button")
RESULT_SELECTORS = (
    "#result", "#out", "#result-display", "#result-content", "#result-box", "#result-card",
    "[id^=result-]", "[class*=result]", "[class*=output]", "[id^=output]",
    "textarea[readonly]", ".calc-result", ".utility-output", ".suite-result",
)

# ids that must never be typed into (search boxes, uploads, toggles)
SKIP_INPUT_HINTS = ("search", "file", "picker", "accent", "import", "photo", "logo",
                    "scan", "hidden", "seed", "toggle", "copy", "download")

TEXT_BY_TYPE = {
    "url": lambda g, s: g.url(),
    "email": lambda g, s: g.email(),
    "tel": lambda g, s: g.phone(),
    "date": lambda g, s: (g.past_date() if s in {"birth", "from", "start", "date"} else g.future_date()),
    "datetime-local": lambda g, s: g.datetime_local(),
    "time": lambda g, s: f"{g.integer(1, 23):02d}:{g.choice((0, 15, 30, 45)):02d}",
    "month": lambda g, s: f"{g.integer(2019, 2026)}-{g.integer(1, 12):02d}",
    "week": lambda g, s: f"{g.integer(2024, 2026)}-W{g.integer(1, 52):02d}",
    "color": lambda g, s: g.color_hex(),
    "password": lambda g, s: g.password(12),
    "number": None,   # handled by numeric heuristics
    "text": lambda g, s: _smart_text(g, s),
    "search": lambda g, s: g.search_query(),
}

# Semantic hints used to choose a plausible numeric value per field name.
NUMBER_HINTS = (
    (("amount", "principal", "loan", "balance", "price", "cost", "total", "bill", "spend",
      "budget", "salary", "income", "revenue", "earn", "deposit", "limit"), lambda g: g.money(low=500, high=95_000, decimals=0)),
    (("rate", "interest", "apr", "percentage", "percent", "pct", "cpm", "ctr", "tip", "tax", "margin"), lambda g: g.percent(0.5, 28)),
    (("year",), lambda g: g.year()),
    (("month",), lambda g: str(g.integer(1, 12))),
    (("day", "days"), lambda g: str(g.integer(7, 720))),
    (("week",), lambda g: str(g.integer(1, 52))),
    (("hour", "hours"), lambda g: str(g.integer(1, 480))),
    (("minute", "min"), lambda g: str(g.integer(1, 59))),
    (("second", "sec", "duration", "length", "time"), lambda g: g.seconds(5, 600)),
    (("people", "person", "guest", "team", "count", "quantity", "qty", "number", "num", "students", "seats"), lambda g: str(g.integer(2, 240))),
    (("width", "w", "px", "size", "resolution", "dim"), lambda g: g.dimensions()[0]),
    (("height", "h"), lambda g: g.dimensions()[1]),
    (("zoom", "scale", "quality", "slider"), lambda g: str(g.integer(40, 160))),
    (("page", "pages", "chunk"), lambda g: str(g.integer(1, 12))),
    (("lat",), lambda g: f"{random.uniform(-80, 80):.4f}"),
    (("lng", "lon"), lambda g: f"{random.uniform(-180, 180):.4f}"),
    (("score", "grade", "points", "marks"), lambda g: str(g.integer(45, 100))),
    (("views", "views-slider", "subscribers"), lambda g: str(g.integer(400, 900_000))),
)

TEXT_HINTS = (
    (("name", "title", "subject", "headline"), lambda g: g.title_phrase()),
    (("recipient", "customer", "client"), lambda g: g.person_name()),
    (("sender", "from", "business", "company", "organisation", "organization"), lambda g: g.company()),
    (("email",), lambda g: g.email()),
    (("phone", "tel", "mobile"), lambda g: g.phone()),
    (("city", "location", "address"), lambda g: g.city()),
    (("url", "link", "website", "site", "destination"), lambda g: g.url()),
    (("alias", "slug"), lambda g: g.short_alias()),
    (("ssid", "network"), lambda g: g.wifi_ssid()),
    (("number", "invoice", "reference", "id"), lambda g: g.invoice_number()),
    (("query", "search", "keyword"), lambda g: g.search_query()),
    (("job", "role", "position", "occupation"), lambda g: g.job_title()),
    (("author",), lambda g: g.citation_authors()),
    (("signer", "signature", "signed"), lambda g: g.pen_name()),
    (("card",), lambda g: g.card_number()),
    (("video", "youtube", "yt"), lambda g: g.youtube_url()),
)


@dataclass
class FlowResult:
    """What a single tool visit actually accomplished (feeds session logging)."""

    slug: str
    kind: str
    filled: list = field(default_factory=list)
    clicked: list = field(default_factory=list)
    result_seen: bool = False
    scrolled_px: int = 0
    error: str = ""
    uploads: int = 0
    skipped: int = 0

    def as_dict(self) -> dict:
        return {"slug": self.slug, "kind": self.kind, "fields": len(self.filled),
                "clicked": self.clicked, "result_seen": self.result_seen,
                "scrolled_px": self.scrolled_px, "uploads": self.uploads,
                "error": self.error[:160]}


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _smart_text(g: InputGenerator, slug_id: str) -> str:
    for hints, maker in TEXT_HINTS:
        if any(h in slug_id for h in hints):
            return maker(g)
    return g.person_name() if random.random() < 0.4 else g.title_phrase()


def _numeric_value(g: InputGenerator, field_id: str, element) -> str:
    lowered = (field_id or "").lower()
    for hints, maker in NUMBER_HINTS:
        if any(h in lowered for h in hints):
            return maker(g)
    try:
        lo = float(element.get_attribute("min") or "")
        hi = float(element.get_attribute("max") or "")
        if hi > lo:
            return g.slider(lo, hi, float(element.get_attribute("step") or 1))
    except (TypeError, ValueError):
        pass
    return g.money(low=25, high=25_000, decimals=0)


def _should_skip(field_id: str, element) -> bool:
    lowered = (field_id or "").lower()
    if not lowered:
        return False
    if any(h in lowered for h in SKIP_INPUT_HINTS):
        return True
    try:
        if element.get_attribute("readonly") is not None:
            return True
        if element.get_attribute("disabled") is not None:
            return True
    except WebDriverException:
        return True
    return False


def _candidate_inputs(driver, limit: int = 6) -> list:
    """Visible, editable inputs/textareas worth filling, cheapest first."""
    try:
        elements = driver.find_elements(
            "css selector",
            "main input:not([type=hidden]):not([type=file]):not([type=submit]),"
            "main textarea, main select, section input:not([type=hidden]):not([type=file]),"
            "section textarea, section select, form input:not([type=hidden]):not([type=file]),"
            "form textarea, form select")
    except WebDriverException:
        return []
    picked = []
    for element in elements:
        try:
            if not element.is_displayed():
                continue
            if element.size.get("height", 0) < 6:
                continue
        except WebDriverException:
            continue
        field_id = ""
        tag = element.tag_name.lower()
        try:
            field_id = (element.get_attribute("id") or "").lower()
            ftype = (element.get_attribute("type") or "text").lower()
        except WebDriverException:
            continue
        if tag != "select" and _should_skip(field_id, element):
            continue
        picked.append((field_id, tag, ftype, element))
    random.shuffle(picked)
    picked.sort(key=lambda item: 0 if item[1] in {"textarea", "select"} else 1)
    return picked[:limit]


def fill_fields(driver, g: InputGenerator, pacer: Pacer, limit: int = 5,
                result: FlowResult | None = None) -> list[str]:
    """Fill a handful of visible controls with procedurally generated values."""
    filled: list[str] = []
    for field_id, tag, ftype, element in _candidate_inputs(driver, limit=limit + 3):
        if result is not None and len(filled) >= limit:
            break
        key = field_id or f"{tag}:{ftype}"
        try:
            if tag == "select":
                preferred = [h for hints, _ in TEXT_HINTS for h in hints if h in field_id]
                value = B.select_option(driver, element, pacer, preferred or None)
                if value:
                    filled.append(key)
                    continue
            elif ftype == "range":
                lo = float(element.get_attribute("min") or 0)
                hi = float(element.get_attribute("max") or 100)
                value = _numeric_value(g, field_id, element) if field_id else g.slider(lo, hi)
                B.set_range(driver, element, value, pacer)
                filled.append(key)
                continue
            elif ftype == "checkbox":
                B.click(driver, element, pacer)
                filled.append(key)
                pacer.sleep(pacer.think(0.2, 0.9))
                continue
            elif ftype == "radio":
                B.click(driver, element, pacer)
                filled.append(key)
                continue
            elif ftype == "number":
                value = _numeric_value(g, field_id, element)
                B.set_input_value(driver, element, value, pacer)
                filled.append(key)
                continue
            else:
                maker = TEXT_BY_TYPE.get(ftype)
                value = maker(g, field_id) if maker else _smart_text(g, field_id)
                if len(value) > 90:
                    B.set_input_value(driver, element, value, pacer)
                else:
                    B.type_text(driver, element, value, pacer)
                filled.append(key)
        except WebDriverException:
            if result is not None:
                result.skipped += 1
            continue
        pacer.sleep(pacer.think(0.15, 1.1))
    if result is not None:
        result.filled.extend(filled)
    return filled


def click_primary(driver, pacer: Pacer, result: FlowResult | None = None,
                  extra: tuple = ()) -> bool:
    """Click the tool's main action button, recording what was pressed."""
    selectors = tuple(extra) + PRIMARY_BUTTONS
    element = B.find_visible(driver, selectors, timeout=2.5)
    if element is None:
        return False
    label = ""
    try:
        label = (element.text or element.get_attribute("id") or "button").strip()[:40]
    except WebDriverException:
        pass
    if not B.click(driver, element, pacer):
        return False
    if result is not None:
        result.clicked.append(label)
    return True


def result_appeared(driver, timeout: int | None = None) -> bool:
    """True once any result container has visible content."""
    js = (
        "const sel = arguments[0];"
        "for (const s of sel) {"
        "  for (const el of document.querySelectorAll(s)) {"
        "    const t = (el.innerText || el.value || '').trim();"
        "    const r = el.getBoundingClientRect();"
        "    if (t.length > 2 && r.width > 20 && r.height > 8) return true;"
        "  }"
        "}"
        "return false;"
    )

    deadline = time.time() + (timeout or int(getattr(config, "RESULT_WAIT_SECONDS", 12)))
    while time.time() < deadline:
        try:
            if driver.execute_script(js, list(RESULT_SELECTORS)):
                return True
        except WebDriverException:
            return False
        time.sleep(0.3)
    return False


def view_result(driver, g: InputGenerator, pacer: Pacer, result: FlowResult) -> None:
    """Scroll to the result and linger on it like a reader would."""
    target = B.find_visible(driver, RESULT_SELECTORS, timeout=1.2)
    if target is not None:
        try:
            driver.execute_script("arguments[0].scrollIntoView({block:'center', behavior:'smooth'});", target)
            result.scrolled_px += 400
        except WebDriverException:
            result.scrolled_px += B.scroll_to_bottom(driver, pacer)
    else:
        result.scrolled_px += B.scroll_to_bottom(driver, pacer)
    pacer.sleep(pacer.think(1.2, 4.5))
    if random.random() < 0.4:
        result.scrolled_px += B.human_scroll(driver, pacer, ticks=random.randint(1, 3))
    B.move_mouse(driver, pacer, steps=random.randint(2, 4))


# --------------------------------------------------------------------------
# Per-kind runners
# --------------------------------------------------------------------------
def run_textarea_tool(driver, g: InputGenerator, pacer: Pacer, tool: dict, result: FlowResult) -> None:
    """Paste-generative tools: word counter, case converter, base64, json, csv."""
    area = B.find_visible(driver, ("main textarea", "textarea"), timeout=2)
    if area is not None:
        payload = g.article(*sorted((random.randint(180, 900), random.randint(220, 1_200))))
        if tool["slug"] in {"json-formatter"}:
            payload = g.json_payload()
        elif tool["slug"] in {"csv-to-json"}:
            payload = g.csv_payload()
        elif tool["slug"] in {"sql-formatter"}:
            payload = g.sql_payload()
        elif tool["slug"] in {"markdown-preview"}:
            payload = g.markdown_payload()
        B.set_input_value(driver, area, payload, pacer)
        result.filled.append("textarea")
    fill_fields(driver, g, pacer, limit=random.randint(1, 2), result=result)
    click_primary(driver, pacer, result)


def run_numbers_tool(driver, g: InputGenerator, pacer: Pacer, tool: dict, result: FlowResult) -> None:
    """Calculator-style tools driven mostly by numeric fields."""
    fill_fields(driver, g, pacer, limit=random.randint(2, 5), result=result)
    click_primary(driver, pacer, result)


def run_slider_tool(driver, g: InputGenerator, pacer: Pacer, tool: dict, result: FlowResult) -> None:
    """Slider-first tools (YouTube money calc, colour picker, image quality)."""
    try:
        sliders = [e for e in driver.find_elements("css selector", "input[type=range]") if e.is_displayed()]
    except WebDriverException:
        sliders = []
    for slider in sliders[: random.randint(1, min(3, max(1, len(sliders))))]:
        try:
            lo = float(slider.get_attribute("min") or 0)
            hi = float(slider.get_attribute("max") or 100)
            B.set_range(driver, slider, g.slider(lo, hi, float(slider.get_attribute("step") or 1)), pacer)
            result.filled.append("slider")
        except WebDriverException:
            continue
        pacer.sleep(pacer.think(0.3, 1.4))
    fill_fields(driver, g, pacer, limit=random.randint(1, 3), result=result)
    click_primary(driver, pacer, result)


def run_fields_tool(driver, g: InputGenerator, pacer: Pacer, tool: dict, result: FlowResult) -> None:
    """Form tools with no calculable output requirement (url shortener, temp mail)."""
    if tool["slug"] == "temp-mail":
        click_primary(driver, pacer, result, extra=("[id=new-address-btn]", "[id=refresh-btn]"))
        return
    fill_fields(driver, g, pacer, limit=random.randint(2, 5), result=result)
    click_primary(driver, pacer, result)


def run_upload_tool(driver, g: InputGenerator, pacer: Pacer, tool: dict, result: FlowResult) -> None:
    """Upload tools: feed a small generated sample file, then run the flow."""
    slug = tool["slug"]
    kind = "pdf" if slug.startswith(("pdf", "docs", "image-to-pdf")) else (
        "audio" if any(k in slug for k in ("audio", "silence", "volume", "bpm")) else (
            "video" if "video" in slug else "image"))
    try:
        inputs = [e for e in driver.find_elements("css selector", "input[type=file]") if e.tag_name == "input"]
    except WebDriverException:
        inputs = []
    for element in inputs[: random.randint(1, min(2, max(1, len(inputs))))]:
        filename, payload = g.sample_file_bytes(kind)
        if B.upload_sample(driver, element, filename, payload, pacer):
            result.uploads += 1
        pacer.sleep(pacer.think(0.6, 2.4))
    fill_fields(driver, g, pacer, limit=random.randint(1, 3), result=result)
    click_primary(driver, pacer, result)


def run_js_suite_tool(driver, g: InputGenerator, pacer: Pacer, tool: dict, result: FlowResult) -> None:
    """Suite tools whose form is injected by assets/js/*-extra-tools.js."""
    B.wait_for(driver, "document.querySelectorAll('#tool-root input, #tool-root textarea,"
                       " #tool-root select, .suite-card input, .suite-card textarea').length > 0",
               timeout=8, pacer=pacer)
    fill_fields(driver, g, pacer, limit=random.randint(2, 4), result=result)
    if not click_primary(driver, pacer, result):
        click_primary(driver, pacer, result, extra=(".utility-toolbar button", ".suite-card button"))


def run_browse_tool(driver, g: InputGenerator, pacer: Pacer, tool: dict, result: FlowResult) -> None:
    """Hub/guide pages: read the section, open a tab, scroll the list."""
    tab = B.find_visible(driver, SECONDARY_TABS, timeout=1.0)
    if tab is not None and random.random() < 0.6:
        B.click(driver, tab, pacer)
        result.clicked.append("tab")
        pacer.sleep(pacer.think(0.6, 2.2))
    fill_fields(driver, g, pacer, limit=random.randint(0, 2), result=result)
    result.scrolled_px += B.human_scroll(driver, pacer, ticks=random.randint(3, 7))


KIND_RUNNERS = {
    "textarea": run_textarea_tool,
    "numbers": run_numbers_tool,
    "slider": run_slider_tool,
    "fields": run_fields_tool,
    "upload": run_upload_tool,
    "js_developer": run_js_suite_tool,
    "js_media": run_js_suite_tool,
    "js_education": run_js_suite_tool,
    "js_image": run_js_suite_tool,
    "browse": run_browse_tool,
}


def run_tool_flow(driver, g: InputGenerator, pacer: Pacer, tool: dict, should_stop=None) -> FlowResult:
    """Execute the complete flow for one tool page (already loaded)."""
    result = FlowResult(slug=tool["slug"], kind=tool.get("kind", "browse"))
    runner = KIND_RUNNERS.get(tool.get("kind", "browse"), run_browse_tool)
    try:
        runner(driver, g, pacer, tool, result)
    except (WebDriverException, KeyError, IndexError, TypeError, ValueError) as exc:
        result.error = f"{type(exc).__name__}: {exc}"
    if not result.error:
        try:  # Objective 1/4: wait for the real result, then actually look at it
            result.result_seen = result_appeared(driver)
        except WebDriverException as exc:
            result.error = str(exc)[:160]
        view_result(driver, g, pacer, result)
    return result
