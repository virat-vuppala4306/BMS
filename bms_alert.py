#!/usr/bin/env python3
"""
BookMyShow multi-movie, multi-date alert.

Reads watchlist.json, checks each movie/date page, and sends a push
notification (via ntfy.sh) when your theatre (and format) shows up.
Remembers what it already alerted in state.json so you only get pinged once.

    python bms_alert.py --topic YOUR_TOPIC --test     # test the phone alert
    python bms_alert.py --topic YOUR_TOPIC            # one pass (GitHub Actions / cron)
    python bms_alert.py --topic YOUR_TOPIC --loop     # keep running (home PC / Pi)
"""
import argparse
import json
import os
import random
import sys
import time
from datetime import date, datetime
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
HERE = Path(__file__).parent
WATCH_FILE = HERE / "watchlist.json"
STATE_FILE = HERE / "state.json"


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def notify(topic, title, message, url=None, urgent=True):
    headers = {"Title": title, "Priority": "5" if urgent else "3", "Tags": "movie_camera"}
    if url:
        headers["Click"] = url
    try:
        requests.post(f"https://ntfy.sh/{topic}", data=message.encode("utf-8"),
                      headers=headers, timeout=15)
    except requests.RequestException as e:
        print(f"[!] Notification failed: {e}")


def build_url(m, d):
    city = m.get("city", "hyderabad").lower()
    lang = m.get("language", "english").lower()
    code = m["event_code"]
    return (f"https://in.bookmyshow.com/movies/{city}/{m['slug']}/buytickets/{code}/{d}"
            f"?etCodes=*&language={lang}&refEventCode={code}")


def fetch_text(page, url):
    """Returns (status, lowercase page text). status: OK, BLOCKED, ERROR."""
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        text = page.inner_text("body").lower()
    except Exception as e:
        return "ERROR", str(e)[:120]
    if any(s in text for s in ("access denied", "verify you are human", "captcha")):
        return "BLOCKED", "bot check"
    return "OK", text


def run_pass(topic, page, watches, state):
    meta = state.setdefault("_meta", {})
    ok = bad = 0
    today = date.today()

    for m in watches:
        theatre = m.get("theatre", "prasads").lower()
        fmt = m.get("format", "pcx").lower()
        for d in m.get("dates", []):
            try:
                day = datetime.strptime(d, "%Y%m%d").date()
            except ValueError:
                print(f"[!] Bad date '{d}' for {m.get('name')} (use YYYYMMDD)")
                continue
            if day < today:
                continue

            url = build_url(m, d)
            key = f"{m['event_code']}:{d}"
            status, text = fetch_text(page, url)
            stamp = datetime.now().strftime("%H:%M:%S")

            if status != "OK":
                bad += 1
                print(f"[{stamp}] {m['name']} {d}: {status} ({text})")
            else:
                ok += 1
                st = state.setdefault(key, {})
                has_t = theatre in text
                has_f = bool(fmt) and fmt in text
                pretty = day.strftime("%a %d %b")
                print(f"[{stamp}] {m['name']} {d}: theatre={has_t} format={has_f}")

                if has_t and not st.get("theatre"):
                    st["theatre"] = True
                    st["format"] = has_f
                    extra = (f" and {fmt.upper()} is showing" if has_f else
                             f". {fmt.upper()} not seen yet, check the screens" if fmt else "")
                    notify(topic, f"TICKETS OPEN: {m['name']}",
                           f"{pretty}: {theatre.title()} is listed{extra}. Book now!", url)
                elif has_t and has_f and not st.get("format"):
                    st["format"] = True
                    notify(topic, f"{fmt.upper()} NOW LISTED: {m['name']}",
                           f"{pretty}: {fmt.upper()} shows just appeared at {theatre.title()}.", url)

            time.sleep(random.uniform(4, 8))  # be gentle between pages

    # One alert if everything is being blocked; reset once a check succeeds again
    if ok > 0:
        meta["blocked_alerted"] = False
    elif bad > 0 and not meta.get("blocked_alerted"):
        notify(topic, "Alert script blocked",
               "BookMyShow is blocking the checker. Use the app's Notify me as backup.",
               urgent=False)
        meta["blocked_alerted"] = True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--topic", default=os.environ.get("NTFY_TOPIC"))
    ap.add_argument("--loop", action="store_true", help="Keep running instead of one pass")
    ap.add_argument("--interval", type=int, default=120, help="Seconds between passes (--loop)")
    ap.add_argument("--test", action="store_true")
    args = ap.parse_args()

    if not args.topic:
        sys.exit("--topic (or NTFY_TOPIC env var) is required")
    if args.test:
        notify(args.topic, "Test alert", "If you see this, alerts work.")
        print("Test notification sent.")
        return

    watches = load_json(WATCH_FILE, [])
    if not watches:
        sys.exit("watchlist.json is missing or empty")
    state = load_json(STATE_FILE, {})

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_context(user_agent=UA, locale="en-IN",
                                   viewport={"width": 1366, "height": 900}).new_page()
        try:
            while True:
                watches = load_json(WATCH_FILE, watches)  # pick up edits in loop mode
                run_pass(args.topic, page, watches, state)
                STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True))
                if not args.loop:
                    break
                time.sleep(args.interval + random.randint(-20, 20))
        finally:
            browser.close()
            STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
