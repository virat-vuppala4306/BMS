#!/usr/bin/env python3
"""
BookMyShow multi-movie, multi-date alert.

Reads watchlist.json and, for every movie/date, looks at the shows listed for
your theatre (optionally only those whose label contains your format, e.g.
"pcx screen"). You get a push notification (ntfy.sh) when:
  - a NEW show appears, or
  - a show that was greyed out / unavailable becomes available.
What it has already seen is remembered in state.json.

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

# Runs inside the page. Finds the theatre's block, then every show-time card in
# it, and reports each card's time, label, and whether it looks available
# (available cards have a coloured left bar, greyed-out ones have a grey bar).
EXTRACT_JS = r"""
([theatre, fmt]) => {
  const timeRe = /^\d{1,2}:\d{2}\s?(AM|PM)$/i;
  const low = s => (s || "").toLowerCase();
  const all = Array.from(document.querySelectorAll("body *"));
  const leavesIn = root => Array.from(root.querySelectorAll("*")).filter(
    e => e.children.length === 0 && timeRe.test((e.textContent || "").trim()));

  // deepest elements whose text mentions the theatre
  const heads = all.filter(e => low(e.textContent).includes(theatre) &&
    low(e.textContent).length < 120 &&
    Array.from(e.children).every(c => !low(c.textContent).includes(theatre)));

  const blocks = new Set();
  for (const h of heads) {
    let b = h;
    while (b && b !== document.body && leavesIn(b).length === 0) b = b.parentElement;
    if (b && b !== document.body) blocks.add(b);
  }

  const out = [], seen = new Set();
  for (const b of blocks) {
    for (const el of leavesIn(b)) {
      let card = el, found = false;
      for (let i = 0; i < 5 && card; i++, card = card.parentElement) {
        if (parseFloat(getComputedStyle(card).borderLeftWidth) >= 2) { found = true; break; }
      }
      if (!found) card = el.parentElement;
      const time = el.textContent.trim().toUpperCase().replace(/\s+/g, " ");
      const label = (card.innerText || "").replace(el.textContent.trim(), " ")
        .replace(/\s+/g, " ").trim();
      if (fmt && !low(label).includes(fmt)) continue;

      let available = true;
      if (found) {
        const m = getComputedStyle(card).borderLeftColor.match(/\d+/g);
        if (m) {
          const [r, g, bl] = m.map(Number);
          available = (Math.max(r, g, bl) - Math.min(r, g, bl)) > 60;
        }
      }
      const k = time + "|" + label;
      if (seen.has(k)) continue;
      seen.add(k);
      out.push({ time, label, available });
    }
  }
  return out;
}
"""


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


def fetch_shows(page, url, theatre, fmt):
    """Returns (status, shows, note). status: OK, BLOCKED, ERROR."""
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        text = page.inner_text("body").lower()
        if any(s in text for s in ("access denied", "verify you are human", "captcha")):
            return "BLOCKED", [], "bot check"
        shows = page.evaluate(EXTRACT_JS, [theatre, fmt])
    except Exception as e:
        return "ERROR", [], str(e)[:120]

    if not shows and theatre in text and (not fmt or fmt in text):
        # Couldn't read individual cards, but the keywords are on the page
        shows = [{"time": "?", "label": f"{fmt or theatre} (shows detected on page)",
                  "available": True}]
    return "OK", shows, ""


def run_pass(topic, page, watches, state):
    meta = state.setdefault("_meta", {})
    ok = bad = 0
    today = date.today()

    for m in watches:
        theatre = m.get("theatre", "prasads").lower()
        fmt = m.get("format", "").lower()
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
            status, shows, note = fetch_shows(page, url, theatre, fmt)
            stamp = datetime.now().strftime("%H:%M:%S")

            if status != "OK":
                bad += 1
                print(f"[{stamp}] {m['name']} {d}: {status} ({note})")
            else:
                ok += 1
                known = state.setdefault(key, {}).setdefault("shows", {})
                print(f"[{stamp}] {m['name']} {d}: {len(shows)} matching show(s)")
                new_lines, any_available = [], False

                for s in shows:
                    sk = f"{s['time']} | {s['label']}"
                    cur = "available" if s["available"] else "unavailable"
                    prev = known.get(sk)
                    print(f"      {sk} -> {cur}")
                    if prev is None:
                        new_lines.append(f"NEW {s['time']} {s['label']} ({cur})")
                        any_available |= s["available"]
                    elif prev == "unavailable" and cur == "available":
                        new_lines.append(f"NOW AVAILABLE {s['time']} {s['label']}")
                        any_available = True
                    known[sk] = cur

                if new_lines:
                    pretty = day.strftime("%a %d %b")
                    notify(topic, f"SHOWS: {m['name']}",
                           f"{pretty} at {theatre.title()}:\n" + "\n".join(new_lines),
                           url, urgent=any_available)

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
