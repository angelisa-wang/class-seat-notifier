#!/usr/bin/env python3
"""Stanford Navigator class seat notifier.

Checks classes on navigator.stanford.edu and notifies you (ntfy push +
T-Mobile email-to-SMS) whenever open seats or the waitlist change.

Seat rule:
  - Class with one code (e.g. EE 108): open seats = section capacity - enrolled
  - Class combined with other codes (e.g. EE 117 + EE 217):
    open seats = combined capacity - combined enrolled

Usage:
  python3 notifier.py                 # watch forever, every `check_interval_minutes`
  python3 notifier.py --watch-for 340 # watch for 340 minutes (used by GitHub Actions)
  python3 notifier.py --once          # check once and print results (no texts)
  python3 notifier.py --once EE180    # spot-check any class
  python3 notifier.py --check         # check once and text about any changes
  python3 notifier.py --test-sms      # send a test text and exit
"""

import json
import os
import smtplib
import sys
import time
import urllib.request
from datetime import datetime
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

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
GROUP_REFRESH_SECONDS = 60 * 60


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
    env = {k: os.environ[k] for k in ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "SMS_TO", "NTFY_TOPIC")
           if os.environ.get(k)}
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


def find_by_class_nbrs(key, strm, class_nbrs):
    """Look up specific sections in the search index by class number."""
    nbrs = " OR ".join(f"classNbr={n}" for n in class_nbrs)
    res = http_json(ALGOLIA_URL, {
        "filters": f"strm:{strm} AND ({nbrs})",
        "hitsPerPage": 50,
    }, extra_headers={"X-Algolia-Application-Id": ALGOLIA_APP_ID, "X-Algolia-API-Key": key})
    return {h["classNbr"]: h for h in res.get("hits", [])}


def seat_status(hit, state, key):
    """Return a dict describing open seats for one section, or None if unknown this round.

    The detail endpoint tells us which codes are combined and their shared capacity,
    but its enrollment counts lag behind the page. So enrollment and waitlist
    counts always come from the search index (what the page shows).
    """
    class_id = f"{hit['strm']}-{hit['classNbr']}"
    groups = state.setdefault("groups", {})
    cached = groups.get(class_id)

    # Which codes are combined rarely changes, so only re-check it about once an hour.
    if cached is None or time.time() - cached["checked_at"] > GROUP_REFRESH_SECONDS:
        detail = get_detail(hit)
        if detail is not None:
            cs = detail.get("combinedSections") or []
            group = None  # single code
            if cs:
                g = cs[0]
                group = {
                    "class_nbrs": [s["cmbndclassClassNbr"] for s in g.get("sections", [])],
                    "cap": g["combinedEnrlCap"],
                    "wait_cap": g["combinedWaitCap"],
                }
            cached = groups[class_id] = {"group": group, "checked_at": time.time()}
    if cached is None:
        # Never got a trustworthy detail for this class, so we don't know if it's
        # combined. Skip rather than guess.
        return None

    group = cached["group"]
    if group:
        parts = find_by_class_nbrs(key, hit["strm"], group["class_nbrs"])
        if len(parts) != len(group["class_nbrs"]):
            return None  # a combined code is missing from the index this round
        tot = sum(p["enrlTot"] for p in parts.values())
        wait_tot = sum(p["waitTot"] for p in parts.values())
        return {
            "open": max(group["cap"] - tot, 0),
            "cap": group["cap"], "tot": tot,
            "wait_tot": wait_tot, "wait_cap": group["wait_cap"],
            "desc": "combined " + " + ".join(
                f"{p['courseCode']} {p['enrlTot']}/{p['enrlCap']}" for p in parts.values()),
        }
    return {
        "open": max(hit["enrlCap"] - hit["enrlTot"], 0),
        "cap": hit["enrlCap"], "tot": hit["enrlTot"],
        "wait_tot": hit["waitTot"], "wait_cap": hit["waitCap"],
        "desc": "single code",
    }


# ---------- notifications ----------

def send_ntfy(env, message, title="Class seat alert", priority="high"):
    req = urllib.request.Request(
        f"https://ntfy.sh/{env['NTFY_TOPIC']}",
        data=message.encode(),
        headers={"Title": title, "Priority": priority, "Tags": "school",
                 "Click": NAVIGATOR},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


def send_alert(env, message):
    """Send to every configured channel. Raises only if all of them failed."""
    channels = []
    if env.get("NTFY_TOPIC"):
        channels.append(("ntfy", send_ntfy))
    if all(env.get(k) for k in ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "SMS_TO")):
        channels.append(("sms", send_sms))
    errors = []
    for name, send in channels:
        try:
            send(env, message)
        except Exception as e:
            errors.append(f"{name}: {e}")
            log(f"  {name} failed: {e}")
    if len(errors) == len(channels):
        raise RuntimeError("; ".join(errors) or "no notification channel configured")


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
    summary = []  # one short line per class, for the heartbeat message
    for course in config["classes"]:
        try:
            hits = find_sections(key, course, term)
        except Exception as e:
            log(f"{course}: search failed: {e}")
            summary.append(f"{course}: search failed")
            continue
        if not hits:
            log(f"{course}: not found for {term}")
            summary.append(f"{course}: not found")
            continue
        for hit in hits:
            label = f"{hit['courseCode']} sec {hit['classSection']} (#{hit['classNbr']})"
            st = seat_status(hit, state, key)
            if st is None:
                log(f"{label}: couldn't get reliable data this round, will retry")
                summary.append(f"{hit['courseCode']}: no data")
                continue
            log(f"{label}: {st['tot']}/{st['cap']} enrolled, {st['open']} open seats, "
                f"waitlist {st['wait_tot']}/{st['wait_cap']} [{st['desc']}]")
            summary.append(f"{hit['courseCode']}: {st['open']} open ({st['tot']}/{st['cap']}), "
                           f"wl {st['wait_tot']}/{st['wait_cap']}")

            # Text whenever open seats or the waitlist changes since the last check.
            class_id = f"{hit['strm']}-{hit['classNbr']}"
            last = state.setdefault("last", {})
            prev = last.get(class_id)
            now = {"open": st["open"], "wait_tot": st["wait_tot"]}
            if prev == now:
                continue
            if prev is None:
                text = (f"Now watching {hit['courseCode']}: {st['open']} open ({st['tot']}/{st['cap']}), "
                        f"waitlist {st['wait_tot']}/{st['wait_cap']}")
            else:
                parts = []
                if prev["open"] != now["open"]:
                    parts.append(f"open seats {prev['open']}->{now['open']} ({st['tot']}/{st['cap']})")
                if prev["wait_tot"] != now["wait_tot"]:
                    parts.append(f"waitlist {prev['wait_tot']}->{now['wait_tot']} (of {st['wait_cap']})")
                text = f"{hit['courseCode']}: " + ", ".join(parts)
            if not notify:
                last[class_id] = now
                continue
            try:
                send_alert(env, text)
                last[class_id] = now
                log(f"  -> texted: {text}")
            except Exception as e:
                # Leave the old value so we retry this text on the next check.
                log(f"  -> FAILED to send text: {e}")
    save_json(STATE_PATH, state)

    # Optional "I'm alive" message after every check. ntfy only: at one check every
    # 2 minutes this would blow past Gmail's daily sending limit.
    if notify and config.get("heartbeat") and env.get("NTFY_TOPIC"):
        when = datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%-I:%M %p")
        try:
            send_ntfy(env, f"Checked at {when}\n" + "\n".join(summary), title="Check ran", priority="low")
        except Exception as e:
            log(f"  heartbeat failed: {e}")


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
    if not env.get("NTFY_TOPIC") and not env.get("SMS_TO"):
        sys.exit(f"Set NTFY_TOPIC and/or the Gmail + SMS_TO settings in {ENV_PATH}")
    if "--test-sms" in sys.argv:
        send_alert(env, "Test from your Stanford class notifier. Notifications are working!")
        log("Test notification sent")
        return
    if "--check" in sys.argv:
        # One check that can send texts
        check_all(config, env, state)
        return

    # --watch-for MINUTES stops after that long (GitHub Actions jobs max out at 6 hours);
    # without it, watch forever.
    stop_at = None
    if "--watch-for" in sys.argv:
        stop_at = time.time() + float(sys.argv[sys.argv.index("--watch-for") + 1]) * 60

    interval = max(float(config.get("check_interval_minutes", 2)), 1) * 60
    log(f"Watching {', '.join(config['classes'])} for {config['term']} every {interval / 60:g} min")
    while stop_at is None or time.time() < stop_at:
        try:
            check_all(config, env, state)
        except Exception as e:
            log(f"check failed: {e}")
        time.sleep(interval)
    log("Watch period over")


if __name__ == "__main__":
    main()
