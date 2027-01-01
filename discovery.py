"""Observe public storefront requests; never click claim or purchase buttons."""
import json
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from checkin import fetch_candidate_activity_ids, fetch_gift_codes

HOME = 'https://store.topheroes.com/tw'

def observed_id(url):
    p = urlparse(url)
    if p.scheme != 'https' or p.hostname != 'store.topheroes.com' or p.path != '/api/v2/store/sale/biz/sign-in-list':
        return None
    v = parse_qs(p.query).get('activity_id', [''])[0]
    return int(v) if v.isdigit() and 6 <= len(v) <= 8 else None

def main():
    result = {'candidate_ids': [], 'observed_ids': [], 'browser_ok': False}
    ids = set()
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            with p.chromium.launch(headless=True) as browser:
                page = browser.new_page(locale='zh-TW', service_workers='block')
                def observe(req):
                    aid = observed_id(req.url)
                    if req.method == 'GET' and aid is not None:
                        ids.add(aid)
                page.on('request', observe)
                response = page.goto(HOME, wait_until='domcontentloaded', timeout=45000)
                page.wait_for_timeout(15000)
                result['browser_ok'] = bool(response and response.ok)
    except Exception as exc:
        print('Browser discovery failed:', type(exc).__name__)
    result['observed_ids'] = sorted(ids)
    result['candidate_ids'] = list(dict.fromkeys([*sorted(ids), *fetch_candidate_activity_ids()]))
    # Existing gift-code source and first-ten policy remain unchanged.
    codes, _ = fetch_gift_codes()
    result['gift_codes'] = codes
    Path('discovery.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print('Discovery:', result)

if __name__ == '__main__':
    main()
