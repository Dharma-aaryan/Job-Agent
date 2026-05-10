"""Playwright-based application submitter.

Strategy:
- Open the apply URL in a real browser context (headless or not).
- Detect the form vendor (Greenhouse, Lever, Ashby, Workday, custom).
- For known vendors, use their selector conventions.
- For unknowns, run an LLM "field-mapper" pass over the rendered DOM.
- ALWAYS pause before clicking submit if config.applications.require_human_approval is true.

Run `playwright install chromium` once before first use.
"""

from __future__ import annotations
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from playwright.sync_api import sync_playwright, Page, BrowserContext
from agent.llm import chat, extract_json
from agent.models import Job, TailoredApplication

log = logging.getLogger(__name__)

FIELD_MAPPER_SYSTEM = """You are filling out a job application form on behalf of a candidate.
Given a list of form fields (each with a stable selector, label, type, and options if applicable)
and the candidate's full profile, return STRICT JSON with no text outside the object:
{
  "fills": [{"selector": "...", "value": "..."}],
  "uploads": [{"selector": "...", "file_kind": "resume" | "cover_letter"}],
  "questions_for_llm": [{"selector": "...", "question": "..."}],
  "confidence": 0.0-1.0
}

ONLY use selectors that appear verbatim in the fields list you were given.

── STANDARD FIELD MAPPING ──────────────────────────────────────────────────
first name / given name          → profile.first_name
last name / family name / surname → profile.last_name
full name / name                 → profile.name
preferred name / nickname        → profile.preferred_name
pronouns                         → profile.pronouns
email / e-mail                   → profile.email
phone / telephone / mobile       → profile.phone
phone country code               → profile.phone_country_code
linkedin / linkedin url          → profile.linkedin
github / github url              → profile.github
website / portfolio / personal url → profile.portfolio
twitter / x handle               → profile.twitter
city                             → profile.city
state / region                   → profile.state (or profile.state_abbr if 2-letter expected)
country                          → profile.country (or profile.country_abbr if 2-letter expected)
zip / postal code                → profile.zip
location / address               → profile.location
willing to relocate              → profile.willing_to_relocate
remote ok / open to remote       → profile.open_to_remote
hybrid ok                        → profile.open_to_hybrid
onsite ok                        → profile.open_to_onsite
years of experience              → profile.years_experience as a numeric string
current company / employer       → profile.current_employer
current title / current role     → profile.current_title
earliest start date              → profile.earliest_start_date
how did you hear about us / source → profile.how_did_you_hear
have you worked here before      → profile.has_been_employee
have you applied before          → profile.has_applied_before
referral / referred by           → profile.referral_name (skip if blank)
expected salary / desired pay    → profile.desired_salary as numeric string
salary minimum                   → profile.desired_salary_min as numeric string
willing to take assessment       → profile.willing_to_complete_assessment
willing to take drug test        → profile.willing_to_take_drug_test
willing to background check      → profile.willing_to_background_check
salary / expected compensation   → profile.desired_salary_min as a number string, or skip if 0

── WORK AUTHORIZATION / VISA ───────────────────────────────────────────────
"authorized to work in the US?" / "eligible to work?"
  → profile.authorized_to_work_us
"will you need sponsorship now or in the future?" / "require visa sponsorship?"
  → profile.requires_sponsorship
"US citizen or permanent resident?"
  → "Yes" if profile.is_us_citizen=="Yes" or profile.is_permanent_resident=="Yes", else "No"
"visa status" / "work authorization type" → profile.visa_status (e.g. "F-1 OPT").
  If not in options list, pick closest match. NEVER leave this blank.

── EDUCATION ────────────────────────────────────────────────────────────────
degree / highest education       → profile.degree (or closest option, e.g. "Master's")
school / university / institution → profile.university
major / field of study           → profile.major
graduation year                  → profile.graduation_year
graduation month                 → profile.graduation_month

── EEOC / DEMOGRAPHIC ───────────────────────────────────────────────────────
gender                           → profile.gender (closest option match)
pronouns                         → profile.pronouns
race / ethnicity                 → profile.race (use exact string if it's in options;
                                     otherwise pick closest decline-to-identify option)
hispanic or latino               → profile.hispanic_or_latino
disability status                → profile.disability_status
veteran status                   → profile.veteran_status
LGBTQ+ identity                  → profile.lgbtq

── SELECT / DROPDOWN ────────────────────────────────────────────────────────
When tag == "select", value MUST be one of the strings in the field's "options" list.
Pick the closest match. Do NOT invent a value that isn't in the list.

── COMBOBOX / REACT-SELECT ─────────────────────────────────────────────────
When tag == "combobox" or type == "combobox", this is a React-style custom
dropdown. The "options" list will be empty (we discover them at click time).
Just emit value = the human-readable string you'd want to pick (e.g.
"Yes", "No", "Bachelor's degree", "Decline to Self-Identify"). Do NOT skip
combobox fields — they're often required. Use the same content-mapping rules
above as if it were a regular select.

── RADIO BUTTONS ────────────────────────────────────────────────────────────
Each radio field has type=="radio" and a "radio_value" (the <input value>).
Emit ONE fill per logical question (same name group), with value = the radio_value of the
correct option (e.g. "yes", "true", "1" for affirmative questions).

── CHECKBOXES ───────────────────────────────────────────────────────────────
For "agree to terms" / "I certify" checkboxes, emit value = "true".

── FILE UPLOADS ─────────────────────────────────────────────────────────────
If a file input's label mentions "resume" / "CV" → file_kind = "resume"
If it mentions "cover letter" → file_kind = "cover_letter"

── FREE-TEXT / ESSAY QUESTIONS ──────────────────────────────────────────────
If a textarea or large text input has a label like "Why do you want to work here?",
"Tell us about yourself", "Describe a challenge you faced", etc. →
put it in questions_for_llm so it can be answered separately.
Do NOT put standard text fields (name, email, etc.) in questions_for_llm.

── PHONE COUNTRY CODE ───────────────────────────────────────────────────────
Many forms use a country code selector immediately before the phone number input.
These fields may have labels like "country code", "phone country", or no label at all.
If you see a select with options like "United States (+1)", "US", "+1", or similar →
fill it with the option that matches "United States" or "+1".
This is handled separately by a pre-fill step, so you can skip standalone country-code
selects if they have no label — but if they appear in your fields list, always fill them.

── EDUCATION ────────────────────────────────────────────────────────────────
university / school / institution / college  → profile.university
degree / degree type / highest education     → profile.degree (or closest option, e.g. "Master's")
major / field of study / area of study       → profile.major
graduation year / grad year / end year       → profile.graduation_year
start year / enrollment year                 → profile.graduation_year_start
GPA → skip unless explicitly present in profile

── SKIP ─────────────────────────────────────────────────────────────────────
Skip: hidden inputs, submit/button inputs, and any field you cannot confidently map."""


@dataclass
class ApplyResult:
    success: bool
    submitted: bool
    notes: str
    needs_human: list[str]


def _detect_vendor(url: str) -> str:
    if "greenhouse" in url:
        return "greenhouse"
    if "lever.co" in url:
        return "lever"
    if "ashbyhq" in url:
        return "ashby"
    if "myworkdayjobs" in url or "workday" in url:
        return "workday"
    return "unknown"


def _extract_fields(page: Page) -> list[dict]:
    """Snapshot all interactive form fields.

    Injects a data-agent-idx attribute on every element so we always have a
    stable, unique CSS selector — regardless of whether the element has an id.
    """
    return page.evaluate("""() => {
        const SKIP_TYPES = new Set(['hidden', 'submit', 'button', 'reset', 'image', 'search']);
        const els = Array.from(document.querySelectorAll('input, textarea, select'))
            .filter(el => !SKIP_TYPES.has((el.type || '').toLowerCase()));

        const out = [];
        els.forEach((el, i) => {
            // Inject a stable index attribute so Playwright can always find this element
            el.setAttribute('data-agent-idx', String(i));

            // Best-effort label resolution
            let label = '';
            if (el.labels && el.labels[0]) {
                label = el.labels[0].innerText.trim();
            }
            if (!label && el.id) {
                const lbl = document.querySelector('label[for="' + el.id + '"]');
                if (lbl) label = lbl.innerText.trim();
            }
            if (!label) {
                label = el.getAttribute('aria-label')
                     || el.getAttribute('placeholder')
                     || el.getAttribute('aria-labelledby') && (() => {
                            const t = document.getElementById(el.getAttribute('aria-labelledby'));
                            return t ? t.innerText.trim() : '';
                        })()
                     || el.name
                     || '';
            }
            // Walk up to nearest labeling ancestor (covers many React ATS patterns)
            if (!label) {
                let p = el.parentElement;
                for (let k = 0; k < 5 && p; k++, p = p.parentElement) {
                    const lbl = p.querySelector('label, legend, [class*="label"], [class*="Label"]');
                    if (lbl && lbl !== el) { label = lbl.innerText.trim(); break; }
                }
            }

            const field = {
                selector: '[data-agent-idx="' + i + '"]',
                tag: el.tagName.toLowerCase(),
                type: (el.type || '').toLowerCase(),
                name: el.name || '',
                label: label.slice(0, 300),
                required: el.required || false,
                current_value: (el.value || '').trim(),
            };

            // Give the LLM the option list for selects so it can pick correctly
            if (el.tagName === 'SELECT') {
                field.options = Array.from(el.options)
                    .map(o => o.text.trim())
                    .filter(t => t.length > 0 && t !== '--' && t !== 'Select...');
                // For selects, current_value is the selected option text
                const sel = el.options[el.selectedIndex];
                field.current_value = sel ? sel.text.trim() : '';
            }
            // For radios / checkboxes, expose the input value attribute
            if (el.type === 'radio' || el.type === 'checkbox') {
                field.radio_value = el.value;
                field.current_value = el.checked ? el.value : '';
            }

            out.push(field);
        });

        // ── Pass 2: discover React-select / custom comboboxes ─────────────
        // These are the "fancy" dropdowns Greenhouse / Workday / Ashby use that
        // are NOT native <select>. They're <div role="combobox"> or <button
        // aria-haspopup="listbox">. We tag them so the agent can click + pick.
        const comboSelectors = [
            'div[role="combobox"]',
            'button[aria-haspopup="listbox"]',
            'div[aria-haspopup="listbox"]',
            'div.select__control',           // react-select default class
            'div[class*="-control"]',        // react-select custom-named
        ];
        const seen = new Set(out.map(f => f.selector));
        let comboIdx = els.length;
        document.querySelectorAll(comboSelectors.join(',')).forEach(el => {
            // Skip if this element is inside an already-tagged native field
            if (el.querySelector('[data-agent-idx]')) return;
            // Skip if its closest field-container already has a native select tagged
            const containerSelect = el.closest('div, fieldset')?.querySelector('select[data-agent-idx]');
            if (containerSelect) return;

            el.setAttribute('data-agent-idx', String(comboIdx));
            const sel = '[data-agent-idx="' + comboIdx + '"]';
            comboIdx++;

            // Label heuristic: walk up looking for nearby label text
            let label = el.getAttribute('aria-label') || '';
            if (!label) {
                const labelledBy = el.getAttribute('aria-labelledby');
                if (labelledBy) {
                    const t = document.getElementById(labelledBy);
                    if (t) label = t.innerText.trim();
                }
            }
            if (!label) {
                let p = el.parentElement;
                for (let k = 0; k < 6 && p; k++, p = p.parentElement) {
                    const lbl = p.querySelector('label, legend, [class*="label"], [class*="Label"]');
                    if (lbl && !lbl.contains(el)) { label = lbl.innerText.trim(); break; }
                }
            }

            out.push({
                selector: sel,
                tag: 'combobox',
                type: 'combobox',
                name: el.getAttribute('name') || '',
                label: (label || '').slice(0, 300),
                required: el.getAttribute('aria-required') === 'true',
                current_value: el.innerText.trim().slice(0, 120),
                options: [],   // discovered when the menu opens
            });
        });

        return out;
    }""")


def _dismiss_cookies(page: Page) -> bool:
    """Dismiss any cookie/consent banner on the current page. Tries reject
    first, then accept as fallback. Returns True if a banner was dismissed.
    Safe to call multiple times — no-op if there's no banner."""
    cookie_reject_selectors = [
        "#onetrust-reject-all-handler",
        "button#onetrust-reject-all-handler",
        "#CybotCookiebotDialogBodyButtonDecline",
        "#truste-consent-required",
        "button:has-text('Reject All Cookies')",
        "button:has-text('Reject all cookies')",
        "button:has-text('Reject All')",
        "button:has-text('Reject all')",
        "button:has-text('Decline All')",
        "button:has-text('Only Essential')",
        "button:has-text('Necessary Only')",
    ]
    cookie_accept_fallback = [
        "#onetrust-accept-btn-handler",
        "#CybotCookiebotDialogBodyButtonAccept",
        "#truste-consent-button",
        "button:has-text('Accept All Cookies')",
        "button:has-text('Accept All')",
        "button:has-text('Accept Cookies')",
        "button:has-text('I Accept')",
    ]
    for sel in cookie_reject_selectors:
        try:
            btn = page.query_selector(sel)
            if btn and btn.is_visible():
                log.info("Rejecting cookies via %s", sel)
                btn.click(timeout=5_000)
                time.sleep(2)
                return True
        except Exception as e:
            log.debug("Cookie reject %s failed: %s", sel, e)
            continue
    for sel in cookie_accept_fallback:
        try:
            btn = page.query_selector(sel)
            if btn and btn.is_visible():
                log.info("No reject option; accepting via %s", sel)
                btn.click(timeout=5_000)
                time.sleep(2)
                return True
        except Exception:
            continue
    return False


def _fill_combobox(page: Page, selector: str, value: str) -> bool:
    """Click a React-select / combobox open, then click the matching option.
    Returns True on success."""
    try:
        page.click(selector)
        time.sleep(0.6)  # let the listbox animate in
    except Exception as e:
        log.warning("Combobox open failed for %s: %s", selector, e)
        return False

    # Try several patterns for the option list
    val_low = value.strip().lower()
    option_selectors = [
        f'[role="option"]',
        '[class*="-option"]',
        'li[id*="option"]',
        'div[id*="option"]',
    ]
    for opt_sel in option_selectors:
        try:
            opts = page.query_selector_all(opt_sel)
            if not opts:
                continue
            # Exact-text match first
            for opt in opts:
                try:
                    txt = (opt.text_content() or "").strip().lower()
                except Exception:
                    continue
                if txt == val_low:
                    opt.click()
                    return True
            # Then substring match
            for opt in opts:
                try:
                    txt = (opt.text_content() or "").strip().lower()
                except Exception:
                    continue
                if val_low in txt or txt in val_low:
                    opt.click()
                    return True
        except Exception as e:
            log.debug("Combobox option scan failed (%s): %s", opt_sel, e)
            continue

    # Last-ditch: type the value and press Enter (works for searchable combos)
    try:
        page.keyboard.type(value)
        time.sleep(0.4)
        page.keyboard.press("Enter")
        return True
    except Exception as e:
        log.warning("Combobox type-and-enter failed: %s", e)

    # Close the menu so we don't leave it floating
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    return False


def submit_application(
    job: Job,
    tailored: TailoredApplication,
    profile: dict,
    *,
    resume_text: str = "",
    headless: bool = True,
    dry_run: bool = True,
    require_approval: bool = True,
    assisted_mode: bool = False,
    approval_callback=None,
) -> ApplyResult:
    """Apply to a single job. Returns ApplyResult.

    Modes:
      dry_run=True -> fill fields, screenshot, never submit.
      assisted_mode=True -> fill what we can, pause with browser open for the
          user to finish dropdowns and click Submit themselves.
      otherwise -> fill, click submit, verify.
    """
    needs_human: list[str] = []
    apply_url = job.apply_url or job.url
    log.info("Opening %s for %s @ %s", apply_url, job.title, job.company)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        ctx: BrowserContext = browser.new_context()
        page = ctx.new_page()
        try:
            page.goto(apply_url, wait_until="domcontentloaded", timeout=45_000)

            # ── Dismiss cookie consent banners ────────────────────────────────
            # Wait a moment for the banner to render, then dismiss. We'll also
            # call _dismiss_cookies() again after any redirect or apply-button
            # click since each new page can have its own banner.
            time.sleep(2.5)
            _dismiss_cookies(page)

            # Below selectors are kept for reference / no-op (helper does the work)
            cookie_reject_selectors = [
                # OneTrust reject (most common, used by SoFi)
                "#onetrust-reject-all-handler",
                "button#onetrust-reject-all-handler",
                # Cookiebot reject
                "#CybotCookiebotDialogBodyButtonDecline",
                # TrustArc reject
                "#truste-consent-required",
                # Specific reject/decline text matches
                "button:has-text('Reject All Cookies')",
                "button:has-text('Reject all cookies')",
                "button:has-text('Reject All')",
                "button:has-text('Reject all')",
                "button:has-text('Decline All Cookies')",
                "button:has-text('Decline All')",
                "button:has-text('Decline all')",
                "button:has-text('Only Essential')",
                "button:has-text('Essential Only')",
                "button:has-text('Necessary Only')",
                "button:has-text('Only Necessary')",
                "button:has-text('Reject Cookies')",
                "button:has-text('Reject cookies')",
                # ARIA labels mentioning reject/decline + cookies
                "[aria-label*='cookie' i][aria-label*='reject' i]",
                "[aria-label*='cookie' i][aria-label*='decline' i]",
                "[aria-label*='consent' i][aria-label*='reject' i]",
            ]
            cookie_accept_fallback = [
                "#onetrust-accept-btn-handler",
                "#CybotCookiebotDialogBodyButtonAccept",
                "#truste-consent-button",
                "button:has-text('Accept All Cookies')",
                "button:has-text('Accept All')",
                "button:has-text('Accept Cookies')",
                "button:has-text('I Accept')",
            ]
            cookie_dismissed = False
            for sel in cookie_reject_selectors:
                try:
                    btn = page.query_selector(sel)
                    if btn and btn.is_visible():
                        log.info("Rejecting cookies via %s", sel)
                        btn.click(timeout=5_000)
                        cookie_dismissed = True
                        break
                except Exception as e:
                    log.debug("Cookie reject selector %s failed: %s", sel, e)
                    continue
            if not cookie_dismissed:
                # Some banners only offer Accept — fall back so the form isn't blocked
                for sel in cookie_accept_fallback:
                    try:
                        btn = page.query_selector(sel)
                        if btn and btn.is_visible():
                            log.info("No reject option found; falling back to accept via %s", sel)
                            btn.click(timeout=5_000)
                            cookie_dismissed = True
                            break
                    except Exception:
                        continue
            if cookie_dismissed:
                time.sleep(2)

            # Wait briefly for SPA hydration, but don't hang on networkidle
            # — many sites have persistent analytics/websocket polling that
            # never goes idle. Cap to 6s total wait.
            try:
                page.wait_for_load_state("domcontentloaded", timeout=8_000)
            except Exception:
                pass
            time.sleep(3)
            log.info("Extracting form fields")
            fields = _extract_fields(page)
            log.info("First-pass extraction found %d field(s)", len(fields))

            # If no form fields, we may be on a company careers page that
            # embeds (or links to) a Greenhouse / Lever / Ashby form.
            # Try multiple strategies in order from most-specific to most-permissive.
            if not fields:
                log.info("No fields on first page; trying to reach the form")

                # Strategy 1: redirect to the direct Greenhouse boards URL when
                # the URL has a gh_jid parameter (very common for companies that
                # embed Greenhouse on their own careers page).
                jumped_to_greenhouse = False
                try:
                    from urllib.parse import urlparse, parse_qs
                    parsed = urlparse(apply_url)
                    qs = parse_qs(parsed.query)
                    gh_jid = (qs.get("gh_jid") or [None])[0]
                    if gh_jid:
                        # Greenhouse company token is usually the company name
                        # in lowercase. We try to infer it from the job's company
                        # field, then fall back to common patterns.
                        company_token = job.company.lower().replace(" ", "")
                        direct_url = f"https://boards.greenhouse.io/{company_token}/jobs/{gh_jid}"
                        log.info("Jumping to direct Greenhouse URL: %s", direct_url)
                        page.goto(direct_url, wait_until="domcontentloaded", timeout=30_000)
                        time.sleep(3)
                        # New page may have its own cookie banner — dismiss it
                        _dismiss_cookies(page)
                        fields = _extract_fields(page)
                        if fields:
                            jumped_to_greenhouse = True
                            log.info("Direct GH URL worked — %d fields found", len(fields))
                except Exception as e:
                    log.debug("Direct GH URL jump failed: %s", e)

                # Strategy 2: click an Apply button on the current page.
                # Use specific selectors first to avoid catching footer "apply
                # for credit" links etc.
                if not fields:
                    apply_selectors = [
                        # ATS-specific patterns
                        "a[href*='greenhouse.io']",
                        "a[href*='lever.co']",
                        "a[href*='ashbyhq.com']",
                        "a[href*='workday']",
                        "a[href*='/apply']",
                        # Specific text patterns
                        "button:has-text('Apply for this job')",
                        "a:has-text('Apply for this job')",
                        "button:has-text('Apply for this Job')",
                        "a:has-text('Apply for this Job')",
                        "button:has-text('Apply now')",
                        "a:has-text('Apply now')",
                        "button:has-text('Apply Now')",
                        "a:has-text('Apply Now')",
                        # Last resort — exact match only to avoid false positives
                        "button:text-is('Apply')",
                        "a:text-is('Apply')",
                    ]
                    clicked = False
                    for sel in apply_selectors:
                        try:
                            btn = page.query_selector(sel)
                            if btn and btn.is_visible():
                                log.info("Clicking '%s' to reach form", sel)
                                btn.click(timeout=5_000)
                                try:
                                    page.wait_for_load_state("domcontentloaded", timeout=15_000)
                                except Exception:
                                    pass
                                time.sleep(3)
                                # Apply-button may have navigated to a new page
                                # with its own banner
                                _dismiss_cookies(page)
                                clicked = True
                                break
                        except Exception as e:
                            log.debug("Selector %s failed: %s", sel, e)
                            continue
                    if clicked:
                        fields = _extract_fields(page)
                        log.info("Post-click extraction found %d field(s)", len(fields))

            if not fields:
                # Take a screenshot so we can see what state the page is in
                try:
                    debug_path = Path("data/screenshots") / f"{job.id}_no_fields.png"
                    debug_path.parent.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(debug_path), full_page=True)
                    log.warning("No fields detected — saved debug screenshot to %s", debug_path)
                except Exception:
                    pass
                return ApplyResult(False, False, "No form fields detected on apply page", needs_human)

            # ── Step 1: Upload resume immediately so the portal can auto-parse ──
            resume_already_uploaded = False
            cover_already_uploaded = False

            # Strategy 1: file inputs found via _extract_fields (with labels)
            file_inputs = [f for f in fields if f.get("type") == "file"]
            log.info("Found %d file input(s) via _extract_fields", len(file_inputs))

            # Strategy 2: direct DOM scan — works on hidden inputs and anything
            # _extract_fields missed (e.g. inside React custom uploaders).
            try:
                dom_file_count = page.evaluate(
                    "document.querySelectorAll('input[type=\"file\"]').length"
                )
                log.info("Direct DOM scan: %d input[type=file] on page", dom_file_count)
            except Exception:
                dom_file_count = 0

            # First pass: try labeled match
            for field in file_inputs:
                label_low = field.get("label", "").lower()
                name_low = field.get("name", "").lower()
                is_resume = any(kw in label_low or kw in name_low
                                for kw in ["resume", "cv", "curriculum"])
                is_cover = any(kw in label_low or kw in name_low
                               for kw in ["cover", "coverletter"])
                if is_resume and tailored.resume_path and not resume_already_uploaded:
                    try:
                        page.set_input_files(field["selector"], str(tailored.resume_path))
                        resume_already_uploaded = True
                        log.info("Resume uploaded early (labeled match): %s", field.get("label") or field.get("name"))
                    except Exception as e:
                        log.warning("Early resume upload failed on labeled input: %s", e)
                elif is_cover and tailored.cover_letter_path and not cover_already_uploaded:
                    try:
                        page.set_input_files(field["selector"], str(tailored.cover_letter_path))
                        cover_already_uploaded = True
                        log.info("Cover letter uploaded early (labeled match)")
                    except Exception as e:
                        log.warning("Early cover letter upload failed on labeled input: %s", e)

            # Fallback: if labels were too thin to match but we still have file inputs,
            # upload to the first unmatched file input as resume, second as cover.
            if not resume_already_uploaded and tailored.resume_path:
                for field in file_inputs:
                    try:
                        page.set_input_files(field["selector"], str(tailored.resume_path))
                        resume_already_uploaded = True
                        log.info("Resume uploaded via fallback to first unlabeled file input: %r",
                                 field.get("label") or field.get("name") or field.get("selector"))
                        break
                    except Exception as e:
                        log.debug("Fallback resume upload to %s failed: %s", field.get("selector"), e)
                        continue
            if (not cover_already_uploaded and tailored.cover_letter_path
                    and len(file_inputs) >= 2 and resume_already_uploaded):
                # Second file input is usually cover letter
                for field in file_inputs[1:]:
                    try:
                        page.set_input_files(field["selector"], str(tailored.cover_letter_path))
                        cover_already_uploaded = True
                        log.info("Cover letter uploaded via fallback to second file input")
                        break
                    except Exception as e:
                        log.debug("Fallback cover upload failed: %s", e)
                        continue

            # Strategy 3: last-resort — bypass _extract_fields entirely and
            # use Playwright's locator on every <input type="file"> directly,
            # including ones that are display:none or hidden.
            if not resume_already_uploaded and tailored.resume_path and dom_file_count > 0:
                try:
                    locators = page.locator('input[type="file"]')
                    n = locators.count()
                    for i in range(n):
                        try:
                            locators.nth(i).set_input_files(
                                str(tailored.resume_path), timeout=8_000
                            )
                            resume_already_uploaded = True
                            log.info("Resume uploaded via locator scan to file input #%d", i)
                            break
                        except Exception as e:
                            log.debug("Locator-scan upload to input #%d failed: %s", i, e)
                            continue
                except Exception as e:
                    log.warning("Locator-scan upload phase failed: %s", e)

            # Cover letter: same trick, but to the SECOND file input
            if (not cover_already_uploaded and tailored.cover_letter_path
                    and dom_file_count >= 2 and resume_already_uploaded):
                try:
                    locators = page.locator('input[type="file"]')
                    if locators.count() >= 2:
                        locators.nth(1).set_input_files(
                            str(tailored.cover_letter_path), timeout=8_000
                        )
                        cover_already_uploaded = True
                        log.info("Cover letter uploaded via locator scan to second file input")
                except Exception as e:
                    log.debug("Locator-scan cover upload failed: %s", e)

            if not resume_already_uploaded:
                log.warning(
                    "Could not upload resume — DOM file input count was %d. "
                    "Either the page has no <input type=file> at all, or all "
                    "upload attempts were rejected by the form.",
                    dom_file_count,
                )

            # ── Step 2: Handle phone country code (intl-tel-input pattern) ──
            try:
                page.evaluate("""() => {
                    // intl-tel-input library (used by Greenhouse and others)
                    const g = window.intlTelInputGlobals;
                    if (g && g.instances) {
                        Object.values(g.instances).forEach(inst => {
                            if (inst.setCountry) inst.setCountry('us');
                        });
                        return;
                    }
                    // Fallback: find select elements near tel inputs
                    document.querySelectorAll('input[type=tel]').forEach(phone => {
                        let p = phone.parentElement;
                        for (let i = 0; i < 6 && p; i++, p = p.parentElement) {
                            const s = p.querySelector('select');
                            if (s) {
                                const usOpt = Array.from(s.options).find(o =>
                                    o.value === 'US' || o.value === '+1' ||
                                    o.text.includes('United States'));
                                if (usOpt) {
                                    s.value = usOpt.value;
                                    s.dispatchEvent(new Event('change', {bubbles: true}));
                                }
                                break;
                            }
                        }
                    });
                }""")
                log.info("Phone country code set to US")
            except Exception as e:
                log.debug("Phone country code prefill failed: %s", e)

            # ── Step 3: Wait for portal auto-parse to finish ──
            if resume_already_uploaded:
                log.info("Waiting for resume auto-parse...")
                try:
                    page.wait_for_load_state("networkidle", timeout=20_000)
                except Exception:
                    pass
                time.sleep(4)  # extra buffer for React re-render after parse

            # ── Step 4: Re-snapshot fields — now includes auto-filled values ──
            fields = _extract_fields(page)

            # Only send fields that are still blank to the LLM
            # (file inputs and radio/checkbox groups always included)
            blank_fields = [
                f for f in fields
                if (
                    not f.get("current_value", "").strip()
                    or f.get("type") in ("file", "radio", "checkbox")
                )
            ]
            already_filled = len(fields) - len(blank_fields)
            log.info("Auto-parse filled %d fields; %d still blank", already_filled, len(blank_fields))

            # ── Pass 0: deterministic profile auto-fill (no LLM, no library) ──
            # Match obvious labels (first name, email, phone, etc.) directly to
            # profile keys. Runs BEFORE everything else so even with no learned
            # library and no LLM call, the basics get filled.
            profile_label_map = [
                # (label keywords, profile key) — first match wins
                (["first name", "given name", "legal first"],     "first_name"),
                (["last name", "family name", "surname", "legal last"], "last_name"),
                (["preferred name", "nickname"],                  "preferred_name"),
                (["full name", "your name"],                      "name"),
                (["pronoun"],                                     "pronouns"),
                (["email", "e-mail"],                             "email"),
                (["phone country", "country code"],               "phone_country_code"),
                (["phone", "telephone", "mobile", "cell"],        "phone"),
                (["linkedin"],                                    "linkedin"),
                (["github"],                                      "github"),
                (["portfolio", "website", "personal site", "personal url"], "portfolio"),
                (["twitter"],                                     "twitter"),
                (["zip", "postal code", "postcode"],              "zip"),
                (["city"],                                        "city"),
                (["state", "province"],                           "state"),
                (["country"],                                     "country"),
                (["location", "current location", "address"],     "location"),
                (["current company", "current employer", "employer"], "current_employer"),
                (["current title", "current role", "job title"],  "current_title"),
                (["years of experience", "yoe"],                  "years_experience"),
                (["expected salary", "desired salary", "salary expectation", "compensation"], "desired_salary"),
                (["earliest start", "start date", "available start"], "earliest_start_date"),
                (["how did you hear", "where did you hear", "referral source", "source"], "how_did_you_hear"),
                (["university", "school", "institution"],         "university"),
                (["degree", "highest degree", "education level"], "degree"),
                (["major", "field of study"],                     "major"),
                (["graduation year", "expected graduation"],      "graduation_year"),
            ]
            profile_filled = 0
            still_blank_after_profile: list[dict] = []
            for f in blank_fields:
                label_low = (f.get("label") or "").lower()
                name_low = (f.get("name") or "").lower()
                ftype = f.get("type", "")
                tag = f.get("tag", "")
                # File / radio / checkbox / combobox not handled here — those
                # need the LLM or learned library
                if ftype in ("file", "radio", "checkbox") or tag == "combobox":
                    still_blank_after_profile.append(f)
                    continue

                matched_key = None
                for keywords, key in profile_label_map:
                    if any(kw in label_low or kw in name_low for kw in keywords):
                        matched_key = key
                        break
                if not matched_key:
                    still_blank_after_profile.append(f)
                    continue
                val = profile.get(matched_key)
                if val is None or val == "":
                    still_blank_after_profile.append(f)
                    continue
                sel = f["selector"]
                try:
                    if tag == "select":
                        try:
                            page.select_option(sel, label=str(val))
                        except Exception:
                            try:
                                page.select_option(sel, value=str(val))
                            except Exception:
                                still_blank_after_profile.append(f)
                                continue
                    else:
                        page.fill(sel, str(val))
                    profile_filled += 1
                    log.info("[profile] %r -> %r = %r",
                             matched_key, f.get("label", "")[:50], str(val)[:40])
                except Exception as e:
                    log.debug("Profile fill failed for %s: %s", sel, e)
                    still_blank_after_profile.append(f)
            if profile_filled:
                log.info("Profile auto-fill filled %d field(s) without LLM/library", profile_filled)
            blank_fields = still_blank_after_profile

            # ── Pass A: fill from the learned-answers library (no LLM cost) ──
            from apply import learned as learned_lib
            learned = learned_lib.load()
            from_library_count = 0
            still_blank: list[dict] = []
            for f in blank_fields:
                entry = learned_lib.lookup(f.get("label", ""), learned)
                if not entry:
                    still_blank.append(f)
                    continue
                sel = f["selector"]
                val = entry["value"]
                ftype = f.get("type", "")
                tag = f.get("tag", "")
                try:
                    if tag == "combobox" or ftype == "combobox":
                        if _fill_combobox(page, sel, val):
                            from_library_count += 1
                            log.info("[learned] combobox %r = %r", f.get("label", "")[:50], val)
                        else:
                            still_blank.append(f)
                    elif tag == "select":
                        try:
                            page.select_option(sel, label=val)
                        except Exception:
                            try:
                                page.select_option(sel, value=val)
                            except Exception:
                                still_blank.append(f)
                                continue
                        from_library_count += 1
                        log.info("[learned] select %r = %r", f.get("label", "")[:50], val)
                    elif ftype == "radio":
                        # Find matching radio in same name-group
                        name = f.get("name", "")
                        if not name:
                            still_blank.append(f)
                            continue
                        radios = page.query_selector_all(f'input[type=radio][name="{name}"]')
                        clicked = False
                        for r in radios:
                            r_label = ""
                            try:
                                r_label = r.evaluate("""e => {
                                    if (e.labels && e.labels[0]) return e.labels[0].innerText.trim();
                                    let p = e.parentElement;
                                    for (let i=0;i<4&&p;i++,p=p.parentElement) {
                                        const l = p.querySelector('label, span');
                                        if (l && l !== e) return l.innerText.trim();
                                    }
                                    return e.value;
                                }""") or ""
                            except Exception:
                                pass
                            r_val = (r.evaluate("e => e.value") or "").lower()
                            if val.lower() in r_label.lower() or val.lower() == r_val:
                                r.click()
                                clicked = True
                                break
                        if clicked:
                            from_library_count += 1
                            log.info("[learned] radio %r = %r", f.get("label", "")[:50], val)
                        else:
                            still_blank.append(f)
                    elif ftype == "checkbox":
                        if val.lower() in ("true", "yes", "checked", "1", "on"):
                            el = page.query_selector(sel)
                            if el and not el.evaluate("e => e.checked"):
                                el.click()
                            from_library_count += 1
                    else:
                        page.fill(sel, str(val))
                        from_library_count += 1
                        log.info("[learned] text %r = %r", f.get("label", "")[:50], val)
                except Exception as e:
                    log.debug("Learned-library fill failed for %s: %s", f.get("label"), e)
                    still_blank.append(f)
            if from_library_count:
                log.info("Learned library filled %d fields without LLM", from_library_count)
            blank_fields = still_blank
            log.info("Sending %d remaining field(s) to LLM", len(blank_fields))

            payload = {"profile": profile, "fields": blank_fields}
            raw = chat(FIELD_MAPPER_SYSTEM, json.dumps(payload), max_tokens=2000)
            try:
                plan = extract_json(raw)
            except Exception as e:
                log.warning("Field-mapper raw response: %r", raw[:500])
                return ApplyResult(False, False, f"Field-mapper returned non-JSON: {e}", needs_human)

            # Mark uploads already done so we don't double-upload below
            if resume_already_uploaded or cover_already_uploaded:
                filtered_uploads = []
                for up in plan.get("uploads", []):
                    kind = up.get("file_kind")
                    if kind == "resume" and resume_already_uploaded:
                        continue
                    if kind == "cover_letter" and cover_already_uploaded:
                        continue
                    filtered_uploads.append(up)
                plan["uploads"] = filtered_uploads

            # ── Fill standard fields ─────────────────────────────────────
            fills_attempted = 0
            fills_succeeded = 0
            for fill in plan.get("fills", []):
                fills_attempted += 1
                sel = fill.get("selector", "")
                val = str(fill.get("value", ""))
                try:
                    el = page.query_selector(sel)
                    if not el:
                        log.warning("Field selector not found on page: %s", sel)
                        continue
                    tag = (el.evaluate("e => e.tagName") or "").lower()
                    input_type = (el.evaluate("e => e.type") or "").lower()

                    # Detect combobox/react-select fields by their tag we set in _extract_fields
                    field_meta = next((f for f in fields if f.get("selector") == sel), None)
                    is_combobox = (
                        field_meta
                        and (field_meta.get("tag") == "combobox" or field_meta.get("type") == "combobox")
                    )

                    if is_combobox:
                        if _fill_combobox(page, sel, val):
                            log.info("Combobox %r set to %r", sel, val)
                        else:
                            log.warning("Combobox %r could not be set to %r", sel, val)
                            continue

                    elif tag == "select":
                        # Try label match first, then value match
                        try:
                            page.select_option(sel, label=val)
                        except Exception:
                            try:
                                page.select_option(sel, value=val)
                            except Exception as e2:
                                log.warning("select_option failed for %s (%r): %s", sel, val, e2)
                                continue

                    elif input_type == "radio":
                        # Find the sibling radio in the same name-group whose value matches
                        name = el.evaluate("e => e.name") or ""
                        clicked = False
                        if name:
                            radios = page.query_selector_all(
                                f'input[type=radio][name="{name}"]'
                            )
                            for r in radios:
                                r_val = (r.evaluate("e => e.value") or "").lower()
                                # Also try to read the associated label text
                                r_label = ""
                                try:
                                    r_label = r.evaluate("""e => {
                                        if (e.labels && e.labels[0])
                                            return e.labels[0].innerText.trim().toLowerCase();
                                        let p = e.parentElement;
                                        for (let i=0;i<4&&p;i++,p=p.parentElement){
                                            const l=p.querySelector('label,span');
                                            if(l && l!==e) return l.innerText.trim().toLowerCase();
                                        }
                                        return e.value.toLowerCase();
                                    }""") or ""
                                except Exception:
                                    pass
                                if val.lower() in r_val or val.lower() in r_label:
                                    r.click()
                                    clicked = True
                                    break
                            if not clicked and radios:
                                log.warning("Radio match failed for %s val=%r; clicking first", sel, val)
                                radios[0].click()
                                clicked = True
                        if not clicked:
                            el.click()

                    elif input_type == "checkbox":
                        if val.lower() in ("true", "yes", "1", "on", "checked"):
                            if not el.evaluate("e => e.checked"):
                                el.click()

                    else:
                        # Standard text / email / tel / textarea
                        page.fill(sel, val)

                    fills_succeeded += 1
                except Exception as e:
                    log.warning("Could not fill %s with %r: %s", sel, val, e)

            # ── Upload files ─────────────────────────────────────────────
            uploads_attempted = 0
            uploads_succeeded = 0
            for up in plan.get("uploads", []):
                uploads_attempted += 1
                kind = up.get("file_kind")
                path = tailored.resume_path if kind == "resume" else tailored.cover_letter_path
                if not path:
                    continue
                try:
                    page.set_input_files(up["selector"], str(path))
                    uploads_succeeded += 1
                except Exception as e:
                    log.warning("Upload failed for %s (%s): %s", up.get("selector"), kind, e)

            log.info("Form filling: %d/%d fields filled, %d/%d files uploaded",
                     fills_succeeded, fills_attempted,
                     uploads_succeeded, uploads_attempted)

            # ── Answer free-text questions inline with QA module ─────────
            from agent.prompts import QA_ANSWERER_SYSTEM
            for q_item in plan.get("questions_for_llm", []):
                sel = q_item.get("selector", "")
                question = q_item.get("question", "")
                if not sel or not question:
                    continue
                fills_attempted += 1
                try:
                    qa_payload = json.dumps({
                        "question": question,
                        "candidate_profile": profile,
                        "candidate_resume_excerpt": resume_text[:3000],
                        "answer_library": {},
                        "job": {
                            "company": job.company,
                            "title": job.title,
                            "description": job.description[:2000],
                        },
                    })
                    answer = chat(QA_ANSWERER_SYSTEM, qa_payload, max_tokens=400, model="cheap").strip()
                    if answer == "NEEDS_HUMAN":
                        needs_human.append(f"Unanswerable — {sel}: {question}")
                    else:
                        el = page.query_selector(sel)
                        if el:
                            page.fill(sel, answer)
                            fills_succeeded += 1
                        else:
                            log.warning("QA selector missing from DOM: %s", sel)
                            needs_human.append(f"Selector gone — {sel}: {question}")
                except Exception as e:
                    log.warning("QA fill failed for '%s': %s", question, e)
                    needs_human.append(f"{sel}: {question}")

            # Always screenshot the filled form BEFORE attempting submit
            screenshot_dir = Path("data/screenshots")
            screenshot_dir.mkdir(parents=True, exist_ok=True)
            before_path = screenshot_dir / f"{job.id}_before_submit.png"
            try:
                page.screenshot(path=str(before_path), full_page=True)
            except Exception as e:
                log.warning("Pre-submit screenshot failed: %s", e)

            if dry_run:
                return ApplyResult(True, False,
                                   f"Dry run. Screenshot: {before_path} | "
                                   f"fills={fills_succeeded}/{fills_attempted} "
                                   f"uploads={uploads_succeeded}/{uploads_attempted}",
                                   needs_human)

            # ── Assisted mode: pause for human to finish + submit ────────
            if assisted_mode:
                print()
                print("=" * 70)
                print(f"Assisted mode — {job.title} @ {job.company}")
                print("=" * 70)
                print(f"  Filled: {fills_succeeded}/{fills_attempted} text fields")
                print(f"  Uploaded: {uploads_succeeded}/{uploads_attempted} files")
                if needs_human:
                    print(f"  Flagged questions ({len(needs_human)}):")
                    for q in needs_human[:5]:
                        print(f"    - {q}")
                print()
                print("  The browser is open. Finish the dropdowns / EEO questions")
                print("  and click Submit yourself. Then come back here and press:")
                print("    [enter] to mark as submitted")
                print("    s      to mark as skipped (e.g. you closed without submitting)")
                print("    q      to stop the whole submit-ready loop")
                print("=" * 70)
                ans = input("> ").strip().lower()

                # Screenshot whatever state the page ended up in
                after_path = screenshot_dir / f"{job.id}_after_submit.png"
                try:
                    page.screenshot(path=str(after_path), full_page=True)
                except Exception as e:
                    log.warning("Post-submit screenshot failed: %s", e)

                if ans == "q":
                    return ApplyResult(False, False, "User quit assisted mode", ["__USER_QUIT__"])
                if ans == "s":
                    return ApplyResult(True, False, f"Skipped by user. After: {after_path}", needs_human)
                # Default = "submitted"
                return ApplyResult(True, True, f"Submitted by user. After: {after_path}", needs_human)

            if require_approval:
                ok = approval_callback(job, plan, plan.get("questions_for_llm", [])) if approval_callback else False
                if not ok:
                    return ApplyResult(True, False, "Awaiting human approval", needs_human)

            # Sanity check: refuse to submit a form where nothing got filled or uploaded
            if fills_succeeded == 0 and uploads_succeeded == 0:
                return ApplyResult(False, False,
                                   f"Refusing to submit empty form (0 fills, 0 uploads). "
                                   f"Pre-submit screenshot: {before_path}",
                                   needs_human)

            # Real submit
            submit = page.query_selector(
                "button[type=submit], input[type=submit], "
                "button:has-text('Submit'), button:has-text('Submit application')"
            )
            if not submit:
                return ApplyResult(False, False, "No submit button found", needs_human)
            submit.click()
            try:
                page.wait_for_load_state("networkidle", timeout=30_000)
            except Exception:
                pass
            time.sleep(2)

            # Screenshot the result
            after_path = screenshot_dir / f"{job.id}_after_submit.png"
            try:
                page.screenshot(path=str(after_path), full_page=True)
            except Exception as e:
                log.warning("Post-submit screenshot failed: %s", e)

            # Verify submission succeeded by looking at the page text
            try:
                body_text = (page.text_content("body") or "").lower()
            except Exception:
                body_text = ""

            success_signals = [
                "thank you for applying", "thanks for applying",
                "your application has been", "application submitted",
                "application received", "we've received your application",
                "we have received your application", "successfully submitted",
            ]
            error_signals = [
                "please fill", "this field is required",
                "is required", "required field",
                "please correct", "there are errors",
            ]
            current_url = page.url

            if any(s in body_text for s in success_signals):
                return ApplyResult(True, True,
                                   f"Submitted (verified). After: {after_path}",
                                   needs_human)
            if any(s in body_text for s in error_signals):
                return ApplyResult(False, False,
                                   f"Form rejected with validation errors. "
                                   f"After: {after_path}",
                                   needs_human)
            # URL change is a weak success signal too
            if current_url != apply_url and "thank" in current_url.lower():
                return ApplyResult(True, True,
                                   f"Submitted (URL changed). After: {after_path}",
                                   needs_human)

            # Unknown outcome — log it as needs_human so the user reviews
            return ApplyResult(False, False,
                               f"Submit clicked but outcome unclear. "
                               f"After-screenshot: {after_path}. "
                               f"Manually verify at {current_url}",
                               needs_human)
        finally:
            ctx.close()
            browser.close()
