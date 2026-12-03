#!/usr/bin/env python3
"""Stanford Navigator class seat notifier.

Checks classes on navigator.stanford.edu and texts you (via T-Mobile's
email-to-SMS gateway) when seats open up.

Seat rule:
  - Class with one code (e.g. EE 108): open seats = section capacity - enrolled
  - Class combined with other codes (e.g. EE 117 + EE 217):
    open seats = combined capacity - combined enrolled

Usage:
  python3 notifier.py            # check forever, every `check_interval_minutes`
  python3 notifier.py --once     # check once and print results (no texts)
  python3 notifier.py --once EE180  # spot-check any class
  python3 notifier.py --check    # check once and text if a seat opened (used by GitHub Actions)
  python3 notifier.py --test-sms # send a test text and exit
"""

import json
import os
import smtplib
import sys
import time
import urllib.request
from datetime import datetime
from email.mime.text import MIMEText

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "state.json")
ENV_PATH = os.path.join(HERE, ".env")

NAVIGATOR = "https://navigator.stanford.edu"
ALGOLIA_APP_ID = "RXGHAPCKOF"
ALGOLIA_URL = f"https://{ALGOLIA_APP_ID}-dsn.algolia.net/1/indexes/classes/query"
HEADERS = {
    "Referer": NAVIGATOR + "/",
    "Origin": NAVIGATOR,
    "User-Agent": "Mozilla/5.0 (class-seat-notifier)",
    "Content-Type": "application/json",
}

# The per-class endpoint often returns a glitched all-zero response, so we
# retry it and skip responses that contradict the search index.
DETAIL_ATTEMPTS = 20
# A class must look open this many checks in a row before we text you.
CONFIRMATIONS_NEEDED = 1


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def http_json(url, data=None, extra_headers=None, method=None):
    body = json.dumps(data).encode() if data is not None else None
    method = method or ("POST" if data is not None else "GET")
    req = urllib.request.Request(url, data=body, headers={**HEADERS, **(extra_headers or {})}, method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.load(resp)


def load_env(path):
    """Read private settings from environment variables (GitHub secrets),
    falling back to KEY=value lines in a local .env file."""
    env = {k: os.environ[k] for k in ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "SMS_TO") if os.environ.get(k)}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except FileNotFoundError:
        pass
    return env


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_json(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f, indent=2)


# ---------- data fetching ----------

def get_search_key():
    return http_json(NAVIGATOR + "/api/generate-key", method="POST")["securedApiKey"]


def find_sections(key, course, term):
    """Return the primary (lecture) sections of e.g. 'EE108' for the given term."""
    subject = "".join(c for c in course if c.isalpha()).upper()
    catalog = course[len(subject):].strip().upper()
    res = http_json(ALGOLIA_URL, {
        "query": f"{subject}{catalog}",
        "filters": f'termOffered:"{term}"',
        "hitsPerPage": 50,
    }, extra_headers={"X-Algolia-Application-Id": ALGOLIA_APP_ID, "X-Algolia-API-Key": key})
    return [
        h for h in res.get("hits", [])
        if h.get("subject", "").upper() == subject
        and str(h.get("catalogNbr", "")).upper() == catalog
        and h.get("primaryComponentFlag") == "Y"
    ]


def get_detail(hit):
    """Fetch the per-class detail, skipping glitched responses. Returns None if none were valid."""
    url = f"{NAVIGATOR}/api/classes/{hit['strm']}/{hit['classNbr']}"
    for _ in range(DETAIL_ATTEMPTS):
        try:
            d = http_json(url)
        except Exception as e:
            log(f"  detail fetch error: {e}")
            time.sleep(1)
            continue
        # Glitched responses report 0 enrolled even though the search index says otherwise.
        glitched = d.get("sectionTotalEnrollment") == 0 and hit.get("enrlTot", 0) > 0
        # A combined total can never be smaller than one of its own sections.
        for g in d.get("combinedSections") or []:
            if any(s.get("cmbndclassEnrlTot", 0) > g.get("combinedEnrlTot", 0) for s in g.get("sections", [])):
                glitched = True
        if not glitched:
            return d
        time.sleep(1)
    return None


def seat_status(hit, state):
    """Return a dict describing open seats for one section, or None if unknown this round."""
    class_id = f"{hit['strm']}-{hit['classNbr']}"
    known = state.setdefault("combined", {})
    detail = get_detail(hit)

    combined = None
    if detail is not None:
        groups = detail.get("combinedSections") or []
        if groups:
            g = groups[0]
            codes = [f"{s['cmbndclassSubject']} {s['cmbndclassCatalogNbr']}" for s in g.get("sections", [])]
            combined = {"cap": g["combinedEnrlCap"], "tot": g["combinedEnrlTot"], "codes": codes}
        known[class_id] = combined is not None
    elif known.get(class_id, True):
        # No trustworthy detail this round, and the class is (or might be) combined:
        # we can't compute the combined total, so skip rather than guess.
        return None

    if combined:
        return {
            "open": max(combined["cap"] - combined["tot"], 0),
            "cap": combined["cap"], "tot": combined["tot"],
            "desc": f"combined {' + '.join(combined['codes'])}",
        }
    return {
        "open": max(hit["enrlCap"] - hit["enrlTot"], 0),
        "cap": hit["enrlCap"], "tot": hit["enrlTot"],
        "desc": "single code",
    }


# ---------- notifications ----------

def send_sms(env, message):
    msg = MIMEText(message)
    msg["From"] = env["GMAIL_ADDRESS"]
    msg["To"] = env["SMS_TO"]
    msg["Subject"] = "Class seat"
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(env["GMAIL_ADDRESS"], env["GMAIL_APP_PASSWORD"].replace(" ", ""))
        s.send_message(msg)


# ---------- main loop ----------

def check_all(config, env, state, notify=True):
    key = get_search_key()
    term = config["term"]
    for course in config["classes"]:
        try:
            hits = find_sections(key, course, term)
        except Exception as e:
            log(f"{course}: search failed: {e}")
            continue
        if not hits:
            log(f"{course}: not found for {term}")
            continue
        for hit in hits:
            label = f"{hit['courseCode']} sec {hit['classSection']} (#{hit['classNbr']})"
            st = seat_status(hit, state)
            if st is None:
                log(f"{label}: couldn't get reliable data this round, will retry")
                continue
            log(f"{label}: {st['tot']}/{st['cap']} enrolled, {st['open']} open seats [{st['desc']}]")

            class_id = f"{hit['strm']}-{hit['classNbr']}"
            streaks = state.setdefault("open_streak", {})
            notified = state.setdefault("notified", {})
            if st["open"] > 0:
                streaks[class_id] = streaks.get(class_id, 0) + 1
                if notify and streaks[class_id] >= CONFIRMATIONS_NEEDED and not notified.get(class_id):
                    text = (f"{hit['courseCode']} has {st['open']} open seat(s) "
                            f"({st['tot']}/{st['cap']}) for {term}. navigator.stanford.edu")
                    try:
                        send_sms(env, text)
                        notified[class_id] = True
                        log(f"  -> texted: {text}")
                    except Exception as e:
                        log(f"  -> FAILED to send text: {e}")
            else:
                streaks[class_id] = 0
                notified[class_id] = False  # re-arm so we alert again if it reopens
    save_json(STATE_PATH, state)


def main():
    config = load_json(CONFIG_PATH, None)
    if config is None:
        sys.exit(f"Missing {CONFIG_PATH}")
    env = load_env(ENV_PATH)
    state = load_json(STATE_PATH, {})

    if "--once" in sys.argv:
        # Optional class codes after --once override config.json, e.g. --once EE180
        extra = [a for a in sys.argv[1:] if not a.startswith("--")]
        if extra:
            config = {**config, "classes": extra}
        check_all(config, env, state, notify=False)
        return
    missing = [k for k in ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "SMS_TO") if not env.get(k)]
    if missing:
        sys.exit(f"Fill in {', '.join(missing)} in {ENV_PATH}")
    if "--test-sms" in sys.argv:
        send_sms(env, "Test from your Stanford class notifier. Texts are working!")
        log(f"Test text sent to {env['SMS_TO']}")
        return
    if "--check" in sys.argv:
        # One check that can send texts (used by the GitHub Actions schedule)
        check_all(config, env, state)
        return

    interval = max(float(config.get("check_interval_minutes", 5)), 1) * 60
    log(f"Watching {', '.join(config['classes'])} for {config['term']} every {interval / 60:g} min")
    while True:
        try:
            check_all(config, env, state)
        except Exception as e:
            log(f"check failed: {e}")
        time.sleep(interval)


if __name__ == "__main__":
    main()
