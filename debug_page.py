"""Standalone diagnostic — opens an apply URL, dismisses cookies,
follows gh_jid redirect if present, then dumps every form field it
finds. No LLM, no filling. Just inspection.

Usage:
    python debug_page.py https://www.sofi.com/careers/job/?gh_jid=7581360003
"""

from __future__ import annotations
import json
import sys
import time
from urllib.parse import urlparse, parse_qs
from playwright.sync_api import sync_playwright


COOKIE_SELECTORS = [
    "#onetrust-accept-btn-handler",
    "#CybotCookiebotDialogBodyButtonAccept",
    "#truste-consent-button",
    "button:has-text('Accept All Cookies')",
    "button:has-text('Accept All')",
    "button:has-text('Accept Cookies')",
]


EXTRACT_JS = """() => {
    const SKIP_TYPES = new Set(['hidden', 'submit', 'button', 'reset', 'image', 'search']);
    const els = Array.from(document.querySelectorAll('input, textarea, select'))
        .filter(el => !SKIP_TYPES.has((el.type || '').toLowerCase()));
    const out = [];
    els.forEach((el, i) => {
        let label = '';
        if (el.labels && el.labels[0]) label = el.labels[0].innerText.trim();
        if (!label) label = el.getAttribute('aria-label') || el.placeholder || el.name || '';
        if (!label) {
            let p = el.parentElement;
            for (let k = 0; k < 5 && p; k++, p = p.parentElement) {
                const lbl = p.querySelector('label, legend, [class*="label"], [class*="Label"]');
                if (lbl && !lbl.contains(el)) { label = lbl.innerText.trim(); break; }
            }
        }
        out.push({
            idx: i,
            tag: el.tagName.toLowerCase(),
            type: el.type || '',
            name: el.name || '',
            id: el.id || '',
            label: label.slice(0, 200),
            visible: el.offsetParent !== null,
            options: el.tagName === 'SELECT'
                ? Array.from(el.options).map(o => o.text.trim()).filter(Boolean).slice(0, 30)
                : undefined,
        });
    });

    // Also count React-select / combobox elements
    const combos = document.querySelectorAll(
        'div[role="combobox"], button[aria-haspopup="listbox"], div[aria-haspopup="listbox"], div[class*="-control"]'
    );
    return {fields: out, combobox_count: combos.length};
}"""


def main(url: str) -> None:
    print(f"\n=== DEBUGGING {url} ===\n")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        ctx = browser.new_context()
        page = ctx.new_page()

        # 1. Load the URL
        print(f"[1] Loading {url}")
        page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        time.sleep(2)
        print(f"    Final URL after load: {page.url}")

        # 2. Dismiss cookies
        for sel in COOKIE_SELECTORS:
            try:
                btn = page.query_selector(sel)
                if btn and btn.is_visible():
                    print(f"[2] Clicked cookie button: {sel}")
                    btn.click()
                    time.sleep(2)
                    break
            except Exception:
                continue
        else:
            print("[2] No cookie banner found")

        # 3. First-pass extraction
        time.sleep(3)
        result = page.evaluate(EXTRACT_JS)
        fields = result["fields"]
        combo_count = result["combobox_count"]
        print(f"[3] First-pass extraction:")
        print(f"    {len(fields)} native form fields")
        print(f"    {combo_count} React-select/combobox-style elements")

        # 4. If no fields, try the gh_jid redirect
        if not fields:
            parsed = urlparse(url)
            qs = parse_qs(parsed.query)
            gh_jid = (qs.get("gh_jid") or [None])[0]
            if gh_jid:
                # Try to guess company token from URL host
                host_parts = parsed.netloc.replace("www.", "").split(".")
                company_token = host_parts[0]
                direct = f"https://boards.greenhouse.io/{company_token}/jobs/{gh_jid}"
                print(f"[4] No fields — jumping to direct GH URL: {direct}")
                try:
                    page.goto(direct, wait_until="domcontentloaded", timeout=30_000)
                    time.sleep(3)
                    result = page.evaluate(EXTRACT_JS)
                    fields = result["fields"]
                    print(f"    After GH jump: {len(fields)} fields, {result['combobox_count']} combos")
                    print(f"    Final URL: {page.url}")
                except Exception as e:
                    print(f"    GH jump failed: {e}")

        # 5. If still no fields, try clicking an Apply button
        if not fields:
            print("[5] Still no fields — trying Apply button selectors")
            for sel in [
                "a[href*='greenhouse.io']",
                "a[href*='/apply']",
                "a:has-text('Apply for this Job')",
                "a:has-text('Apply Now')",
                "button:has-text('Apply Now')",
            ]:
                try:
                    btn = page.query_selector(sel)
                    if btn and btn.is_visible():
                        href = btn.get_attribute("href") or "(button)"
                        print(f"    Clicking {sel} -> {href}")
                        btn.click()
                        page.wait_for_load_state("domcontentloaded", timeout=15_000)
                        time.sleep(3)
                        result = page.evaluate(EXTRACT_JS)
                        fields = result["fields"]
                        print(f"    After click: {len(fields)} fields, URL={page.url}")
                        if fields:
                            break
                except Exception as e:
                    print(f"    {sel} failed: {e}")

        # 6. Print every field we found
        print(f"\n=== FIELDS FOUND: {len(fields)} ===")
        for f in fields:
            print(json.dumps(f, indent=2)[:500])
            print("---")

        # 7. Screenshot
        page.screenshot(path="data/screenshots/debug_page.png", full_page=True)
        print("\nFull-page screenshot saved to data/screenshots/debug_page.png")
        print("\nBrowser staying open for 30 seconds so you can inspect manually...")
        time.sleep(30)
        browser.close()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python debug_page.py <url>")
        sys.exit(1)
    main(sys.argv[1])
