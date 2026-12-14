#!/usr/bin/env python3
"""
espn_discord_rpc.py
===================
Shows live soccer scores and league logos from ESPN as a Discord Rich
Presence ("Watching ...") with a system tray icon and two buttons.

Features
    * Auto-picks the best match (live > upcoming > finished) or lets you PIN
      a specific match (tray -> "Pick Match...", or paste an ESPN match ID /
      match URL in Settings).
    * Live goal / card / substitution alerts.

Install:
    pip install requests pypresence pystray pillow

Build a standalone exe:
    pyinstaller --noconsole --onefile espn_discord_rpc.py

League codes (league_id in config.json; blank = all of these):
    eng.1 Premier League   esp.1 LaLiga       ita.1 Serie A
    ger.1 Bundesliga       fra.1 Ligue 1      usa.1 MLS
    mex.1 Liga MX          uefa.champions     uefa.europa
Any other ESPN soccer code (e.g. eng.2) works too.

ESPN's feed is unofficial and can change without notice.
"""

import datetime as dt
import io
import json
import math
import os
import queue
import re
import sys
import threading
import time
import traceback
import urllib.parse
import webbrowser
from concurrent.futures import ThreadPoolExecutor

import requests
from PIL import Image, ImageDraw, ImageTk
import pystray
from pystray import Menu, MenuItem
from pypresence import Presence

try:
    from pypresence import ActivityType
except ImportError:  # very old pypresence
    ActivityType = None

import tkinter as tk
from tkinter import messagebox, ttk

PIPE_DIR = "\\\\?\\pipe"


def _find_discord_pipe(pipe=None):
    """Find Discord's named pipe by listing, without opening it."""
    prefix = "discord-ipc-" + ("" if pipe is None else str(pipe))
    names = sorted(n for n in os.listdir(PIPE_DIR) if n.startswith(prefix))
    return PIPE_DIR + "\\" + names[0] if names else None


if sys.platform == "win32":
    # pypresence "tests" the pipe by opening it before the real connection,
    # which can fail with [Errno 22] and stop it from connecting at all.
    try:
        import pypresence.baseclient as _baseclient
        if hasattr(_baseclient, "get_ipc_path"):
            _baseclient.get_ipc_path = _find_discord_pipe
    except ImportError:
        pass

# --------------------------------------------------------------------------
# Paths / constants
# --------------------------------------------------------------------------

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
LOG_PATH = os.path.join(BASE_DIR, "espn_rpc.log")

PLACEHOLDER_CLIENT_ID = "YOUR_DISCORD_APPLICATION_ID"
MIN_REFRESH = 15          # Discord RPC rate limit is roughly one update per 15s
MIN_HIGHLIGHT = 15

ESPN = "https://www.espn.com"
ESPN_API = "https://site.api.espn.com/apis/site/v2/sports/soccer"
MATCH_PAGE_URL = ESPN + "/soccer/match/_/gameId/{id}"

# No browser-imitating headers: a plain request is all the JSON feed needs.
HEADERS = {"Accept": "application/json"}

ALL_EVENT_TYPES = ["goal", "yellow", "red", "sub"]

LEAGUE_NAMES = {
    "eng.1": "Premier League", "esp.1": "LaLiga", "ita.1": "Serie A",
    "ger.1": "Bundesliga", "fra.1": "Ligue 1", "usa.1": "MLS",
    "mex.1": "Liga MX", "uefa.champions": "UEFA Champions League",
    "uefa.europa": "UEFA Europa League",
}

# Numbers used by the old config.json -> ESPN codes
OLD_LEAGUE_IDS = {
    "47": "eng.1", "87": "esp.1", "55": "ita.1", "54": "ger.1", "53": "fra.1",
    "130": "usa.1", "230": "mex.1", "42": "uefa.champions",
}

DEFAULT_CONFIG = {
    "client_id": "1581864915734364353",
    "source": "espn",
    "league_id": "eng.1",               # None = all listed leagues
    "team_filter": "",
    "match_id": None,                   # None = automatic; or an ESPN match ID
    "watch_url": "",
    "refresh_seconds": 20,
    "rpc_enabled": True,
    "event_alerts": True,               # switch status on goals/cards
    "event_types": ["goal", "yellow", "red"],   # add "sub" for substitutions
    "event_highlight_seconds": 60,      # how long an event stays on your status
    "custom_on": False,                 # show your own made-up match instead
    "custom_match": {},
}

CUSTOM_DEFAULTS = {
    "home": "Home", "away": "Away", "competition": "Custom match",
    "home_score": 0, "away_score": 0, "status": "Live", "minute": "1",
    "home_pens": 0, "away_pens": 0, "image_url": "",
    "home_kicks": "", "away_kicks": "",
}
CUSTOM_STATUSES = ["Not started", "Live", "Half time", "Extra time", "Penalties",
                   "Full time", "After extra time", "Won on penalties"]


def log(msg):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
    except Exception:
        pass


_last_logged = {}


def log_once(key, msg):
    """Log a message only when it differs from the last one for this key,
    so a persistent error doesn't fill the log every refresh."""
    if _last_logged.get(key) != msg:
        _last_logged[key] = msg
        log(msg)


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

class Config:
    def __init__(self):
        self._lock = threading.Lock()
        self.data = dict(DEFAULT_CONFIG)
        self.load()

    def load(self):
        with self._lock:
            if os.path.exists(CONFIG_PATH):
                try:
                    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        self.data.update(loaded)
                        if loaded.get("source") != "espn":
                            # old config: its match IDs mean nothing to ESPN
                            old = str(loaded.get("league_id"))
                            self.data.update(
                                source="espn", match_id=None,
                                league_id=OLD_LEAGUE_IDS.get(old))
                            self._write()
                except Exception:
                    log("Could not read config.json:\n" + traceback.format_exc())
            else:
                self._write()

    def _write(self):
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=4)
        except Exception:
            log("Could not write config.json:\n" + traceback.format_exc())

    def save(self):
        with self._lock:
            self._write()

    def get(self, key):
        with self._lock:
            return self.data.get(key, DEFAULT_CONFIG.get(key))

    def update(self, **kwargs):
        with self._lock:
            self.data.update(kwargs)
            self._write()

    def snapshot(self):
        with self._lock:
            return dict(self.data)


def parse_league_id(value):
    if value is None:
        return None
    s = str(value).strip().lower()
    if s in ("", "none", "null", "all"):
        return None
    s = OLD_LEAGUE_IDS.get(s, s)
    if not re.fullmatch(r"[a-z0-9_]+(\.[a-z0-9_]+)+", s):
        raise ValueError("League must be an ESPN code such as eng.1")
    return s


def parse_match_id(value):
    """Accepts a number, or an ESPN match URL such as
    https://www.espn.com/soccer/match/_/gameId/123456 ."""
    if value is None:
        return None
    s = str(value).strip()
    if s.lower() in ("", "none", "null", "auto", "automatic"):
        return None
    if s.isdigit():
        return int(s)
    m = re.search(r"(?:gameId[/=]|event=)(\d+)", s, re.I)
    if m:
        return int(m.group(1))
    raise ValueError("Could not find a match ID in that text")


# --------------------------------------------------------------------------
# ESPN fetching
# --------------------------------------------------------------------------

def _get_json(url, params):
    r = requests.get(url, params=params, headers=HEADERS, timeout=10)
    r.raise_for_status()
    return r.json()


def _local_date(iso):
    try:
        t = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        return t.astimezone().date()
    except ValueError:
        return None


def parse_match(event, slug):
    """One ESPN scoreboard event -> the small dict the rest of the app uses."""
    comp = event["competitions"][0]
    sides = {c.get("homeAway"): c for c in comp["competitors"]}
    status = event.get("status") or comp.get("status") or {}
    kind = status.get("type") or {}
    state, name = kind.get("state"), str(kind.get("name") or "")

    def side(key):
        c = sides[key]
        team = c.get("team") or {}
        return {"id": str(team.get("id")), "name": team.get("displayName") or key,
                "score": c.get("score"), "pens": c.get("shootoutScore"),
                "logo": team.get("logo") or ((team.get("logos") or [{}])[0] or {}).get("href")}

    detail = f"{name} {kind.get('shortDetail') or ''}".lower()
    if state == "post":
        if "pen" in detail:
            label = "FT (pens)"
        elif "aet" in detail or "extra" in detail:
            label = "AET"
        else:
            label = "FT"
    else:
        label = ""

    if name == "STATUS_HALFTIME":
        clock = "HT"
    else:
        clock = status.get("displayClock") or kind.get("shortDetail") or "LIVE"
    return {
        "id": int(event["id"]),
        "slug": slug,
        "home": side("home"),
        "away": side("away"),
        "status": {
            "started": state in ("in", "post"),
            "finished": state == "post",
            "label": label,
            "shootout": ("SHOOTOUT" in name or label == "FT (pens)" or
                         any(c.get("shootoutScore") is not None for c in sides.values())),
            "cancelled": any(x in name for x in ("CANCEL", "POSTPONED", "ABANDON")),
            "utcTime": event.get("date"),
            "liveTime": {"short": clock},
        },
    }


def fetch_league(slug, start, end):
    # ESPN rejects date ranges (HTTP 400), so ask for one day at a time.
    info, events = {}, {}
    day = start
    while day <= end:
        data = _get_json(f"{ESPN_API}/{slug}/scoreboard",
                         {"dates": f"{day:%Y%m%d}", "limit": 200})
        info = info or (data.get("leagues") or [{}])[0]
        for event in data.get("events") or []:
            events[event.get("id")] = event     # drops duplicates
        day += dt.timedelta(days=1)
    logos = info.get("logos") or [{}]
    matches = []
    for event in events.values():
        try:
            matches.append(parse_match(event, slug))
        except (KeyError, IndexError, TypeError, ValueError) as e:
            log_once("parse", f"Skipped a match in {slug}: {e!r}")
    return {"id": slug, "name": LEAGUE_NAMES.get(slug) or info.get("name") or slug,
            "logo": logos[0].get("href"), "matches": matches}


def fetch_leagues(slugs, include_tomorrow=False):
    """Matches for today (your local date) plus anything live, and optionally
    tomorrow. ESPN files dates by US time, so ask for a day either side."""
    today = dt.datetime.now().astimezone().date()
    day = dt.timedelta(days=1)
    wanted = {today, today + day} if include_tomorrow else {today}

    def one(slug):
        try:
            return fetch_league(slug, today - day, today + day), None
        except (requests.RequestException, ValueError) as e:
            return None, f"{slug}: {e}"

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(one, slugs))
    leagues = [lg for lg, _ in results if lg]
    errors = [err for _, err in results if err]
    if errors:
        log_once("league", "League fetch failed: " + "; ".join(errors))
    if not leagues:
        raise RuntimeError("; ".join(errors) or "no leagues requested")
    for lg in leagues:
        lg["matches"] = [
            m for m in lg["matches"]
            if _local_date(m["status"]["utcTime"]) in wanted
            or (m["status"]["started"] and not m["status"]["finished"])
        ]
    return leagues


def slugs_for(league_id, everything=False):
    if league_id and not everything:
        return [league_id]
    slugs = list(LEAGUE_NAMES)
    if league_id and league_id not in slugs:
        slugs.append(league_id)
    return slugs


def fetch_match_events(m):
    data = _get_json(f"{ESPN_API}/{m['slug']}/summary", {"event": m["id"]})
    events = data.get("keyEvents")
    if events is None:
        raise ValueError("No keyEvents in match summary")
    return events


def parse_shootout(raw, home, away):
    """ESPN's shootout list -> {"home": "1101", "away": "111"} (1 = scored)."""
    kicks = {}
    for entry in raw or []:
        for key, team in (("home", home), ("away", away)):
            if str(entry.get("id")) == team["id"] or entry.get("team") == team["name"]:
                shots = sorted(entry.get("shots") or [], key=lambda x: x.get("shotNumber") or 0)
                kicks[key] = "".join("1" if x.get("didScore") else "0" for x in shots)
    return kicks


def fetch_shootout(m):
    data = _get_json(f"{ESPN_API}/{m['slug']}/summary", {"event": m["id"]})
    return parse_shootout(data.get("shootout"), m["home"], m["away"])


def kick_line(home, away, kicks):
    """'Arsenal \u2705\u274c | Chelsea \u2705' (long shootouts keep the latest 8)."""
    parts = []
    for name, side in ((home, "home"), (away, "away")):
        taken = str(kicks.get(side) or "")[-8:]
        if taken:
            icons = "".join("\u2705" if k == "1" else "\u274c" for k in taken)
            parts.append(f"{name[:18]} {icons}")
    return " | ".join(parts)


# --------------------------------------------------------------------------
# Events -> status text
# --------------------------------------------------------------------------

def normalize_events(raw, home, away):
    """ESPN keyEvents -> small, uniform dicts (goal/yellow/red/sub).
    `home` and `away` are the match's team dicts."""
    teams = {home["id"]: home["name"], away["id"]: away["name"]}
    out = []
    for ev in raw or []:
        if not isinstance(ev, dict) or ev.get("shootout"):
            continue
        t = ev.get("type") or {}
        slug = f"{t.get('type') or ''} {t.get('text') or ''}".lower()
        people = [(p.get("athlete") or {}).get("displayName")
                  for p in ev.get("participants") or []]
        people = [p for p in people if p]
        team = ev.get("team") or {}
        team_name = teams.get(str(team.get("id"))) or team.get("displayName") or "?"

        extra = {}
        if ev.get("scoringPlay"):
            kind = "goal"
            extra["own_goal"] = "own" in slug or bool(ev.get("ownGoal"))
            extra["penalty"] = "penalty" in slug or bool(ev.get("penaltyKick"))
            solo = extra["own_goal"] or extra["penalty"]
            extra["assist"] = people[1] if len(people) > 1 and not solo else ""
        elif re.search(r"\bred[- ]card", slug) or ev.get("redCard"):
            kind = "red"
            extra["second_yellow"] = "yellow" in slug
        elif re.search(r"\byellow[- ]card", slug) or ev.get("yellowCard"):
            kind = "yellow"
        elif "substitution" in slug:
            kind = "sub"
            extra["names"] = people
        else:
            continue

        minute = str((ev.get("clock") or {}).get("displayValue") or "")
        key = str(ev.get("id") or f"{kind}|{minute}|{team_name}|{people}")
        out.append({"key": key, "kind": kind, "team": team_name,
                    "player": people[0] if people else "Unknown",
                    "minute": minute, **extra})
    return out


def event_text(e):
    m = f" {e['minute']}" if e["minute"] else ""
    kind = e["kind"]
    if kind == "goal":
        if e.get("own_goal"):
            text = f"\u26bd Own goal: {e['player']}{m}"
        else:
            pen = " (pen)" if e.get("penalty") else ""
            text = f"\u26bd GOAL! {e['player']} ({e['team']}){pen}{m}"
            if e.get("assist"):
                text += f" - assist {e['assist']}"
    elif kind == "yellow":
        text = f"\U0001F7E8 Yellow card: {e['player']} ({e['team']}){m}"
    elif kind == "red":
        label = "Red card (2nd yellow)" if e.get("second_yellow") else "Red card"
        text = f"\U0001F7E5 {label}: {e['player']} ({e['team']}){m}"
    else:  # sub
        names = e.get("names") or []
        if len(names) >= 2:
            text = f"\U0001F501 {e['team']} sub: {names[0]} \u2194 {names[1]}{m}"
        else:
            text = f"\U0001F501 {e['team']} substitution{m}"
    return text[:128]


# --------------------------------------------------------------------------
# Match selection / formatting
# --------------------------------------------------------------------------

def _league_ids(league):
    return {league.get("id")}


def select_match(leagues, league_id, team_filter, match_id=None):
    """Return (match, league, note). A pinned match_id wins; otherwise the
    priority is live > upcoming > finished."""
    note = None
    if match_id is not None:
        for league in leagues:
            for m in league.get("matches", []) or []:
                if str(m.get("id")) == str(match_id):
                    return m, league, None
        note = "Pinned match not found (today/tomorrow only) - using auto"

    team_filter = (team_filter or "").strip().lower()
    live, upcoming, finished = [], [], []
    for league in leagues:
        if league_id is not None and league_id not in _league_ids(league):
            continue
        for m in league.get("matches", []) or []:
            status = m.get("status") or {}
            if status.get("cancelled"):
                continue
            home = (m.get("home") or {}).get("name", "")
            away = (m.get("away") or {}).get("name", "")
            if team_filter and team_filter not in home.lower() and team_filter not in away.lower():
                continue
            started = bool(status.get("started"))
            fin = bool(status.get("finished"))
            kickoff = status.get("utcTime") or m.get("time") or ""
            entry = (str(kickoff), m, league)
            if started and not fin:
                live.append(entry)
            elif not started:
                upcoming.append(entry)
            elif fin:
                finished.append(entry)

    if live:
        live.sort(key=lambda e: e[0])
        return live[0][1], live[0][2], note
    if upcoming:
        upcoming.sort(key=lambda e: e[0])
        return upcoming[0][1], upcoming[0][2], note
    if finished:
        finished.sort(key=lambda e: e[0], reverse=True)  # most recent first
        return finished[0][1], finished[0][2], note
    return None, None, note


def _score(m):
    h = (m.get("home") or {}).get("score")
    a = (m.get("away") or {}).get("score")
    return f"{h if h is not None else 0}-{a if a is not None else 0}"


def _kickoff_local(m):
    status = m.get("status") or {}
    raw = status.get("utcTime") or m.get("time")
    if not raw:
        return "TBD"
    try:
        if isinstance(raw, (int, float)):
            t = dt.datetime.fromtimestamp(raw / 1000, dt.timezone.utc)
        else:
            t = dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=dt.timezone.utc)
        t = t.astimezone()
        today = dt.datetime.now().astimezone().date()
        if t.date() == today:
            return t.strftime("%H:%M")
        return t.strftime("%a %H:%M")
    except Exception:
        return str(raw)[:16]


def _live_time(m):
    status = m.get("status") or {}
    lt = status.get("liveTime") or {}
    if isinstance(lt, dict):
        return lt.get("short") or lt.get("long") or "LIVE"
    return str(lt) if lt else "LIVE"


def _match_url(m):
    return MATCH_PAGE_URL.format(id=m["id"])


def match_phase(m):
    status = m.get("status") or {}
    started = bool(status.get("started"))
    fin = bool(status.get("finished"))
    if started and not fin:
        return "live"
    if fin:
        return "finished"
    return "upcoming"


def build_view(m, league, cfg, highlight=None):
    """Turn a match into everything the RPC and tray need. `highlight` is an
    event text (goal/card) that temporarily replaces the details line."""
    home = (m.get("home") or {}).get("name", "Home")
    away = (m.get("away") or {}).get("name", "Away")
    phase = match_phase(m)
    league_name = league.get("name") or "Football"

    if phase == "live":
        score_line = f"{home} {_score(m)} {away} ({_live_time(m)})"
    elif phase == "finished":
        score_line = f"{home} {_score(m)} {away} ({m['status'].get('label') or 'FT'})"
    else:
        score_line = f"{home} vs {away} ({_kickoff_local(m)})"

    if highlight and phase == "live":
        details, state = highlight, score_line
        tray_text = f"{highlight}  |  {score_line}"
    else:
        details, state = score_line, league_name
        tray_text = score_line

    if m["status"].get("shootout"):
        kicks = m.get("kicks") or {}
        hp, ap = (int(m[k]["pens"]) if m[k].get("pens") is not None
                  else str(kicks.get(k) or "").count("1") for k in ("home", "away"))
        tag = "FT, pens" if phase == "finished" else "Pens"
        details = f"\U0001F945 {home} {_score(m)} {away} ({tag} {hp}-{ap})"
        state = kick_line(home, away, kicks) or league_name
        tray_text = details

    match_url = _match_url(m)

    watch = (cfg.get("watch_url") or "").strip()
    if not watch:
        q = urllib.parse.quote_plus(f"{home} vs {away} where to watch")
        watch = f"https://www.google.com/search?q={q}"

    return {
        "details": details[:128],
        "state": state[:128],
        "large_image": league.get("logo"),
        "large_text": league_name[:128],
        "match_url": match_url,
        "watch_url": watch,
        "phase": phase,
        "tray_text": tray_text,
    }


def custom_minute(c):
    """The minute to show; counts up if 'run clock' is on."""
    text = str(c.get("minute") or "").strip().rstrip("'")
    if c.get("run_clock") and text.isdigit() and c.get("status") in ("Live", "Extra time"):
        text = str(int(text) + int((time.time() - c.get("since", time.time())) // 60))
    return f"{text}'" if text else ""


def build_custom_view(c, cfg, highlight=None):
    c = {**CUSTOM_DEFAULTS, **c}
    status, minute = c["status"], custom_minute(c)
    score = f"{c['home']} {c['home_score']}-{c['away_score']} {c['away']}"
    pens = f"{c['home_pens']}-{c['away_pens']}"
    if status == "Not started":
        line = f"{c['home']} vs {c['away']}"
    else:
        tag = {"Live": minute or "LIVE", "Half time": "HT",
               "Extra time": f"ET {minute}".strip(), "Penalties": f"Pens {pens}",
               "Full time": "FT", "After extra time": "AET",
               "Won on penalties": f"FT, pens {pens}"}.get(status, status)
        line = f"{score} ({tag})"
    competition = str(c["competition"] or "Custom match")
    details, state = (highlight, line) if highlight else (line, competition)
    if status in ("Penalties", "Won on penalties"):
        details = f"\U0001F945 {line}"
        state = kick_line(c["home"], c["away"],
                          {"home": c["home_kicks"], "away": c["away_kicks"]}) or competition
        line = details
    image = str(c["image_url"]).strip()
    return {"details": details[:128], "state": state[:128],
            "large_image": image if image.startswith("http") else None,
            "large_text": competition[:128], "match_url": None,
            "watch_url": (cfg.get("watch_url") or "").strip() or None,
            "tray_text": line}


# --------------------------------------------------------------------------
# Shared state + background RPC worker
# --------------------------------------------------------------------------

class AppState:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.status_text = "Starting..."
        self.match_url = None
        self.watch_url = None
        self.stop_event = threading.Event()
        self.refresh_event = threading.Event()

    def set_status(self, text, match_url=None, watch_url=None):
        with self.lock:
            self.status_text = text[:120]
            self.match_url = match_url
            self.watch_url = watch_url


class RpcWorker(threading.Thread):
    def __init__(self, state):
        super().__init__(daemon=True, name="rpc-worker")
        self.state = state
        self.cfg = state.cfg
        self.rpc = None
        self.connected_id = None
        self.last_payload = None
        # event tracking
        self.ev_match_id = None
        self.ev_seen = set()
        self.ev_primed = False
        self.highlight_text = None
        self.highlight_until = 0.0
        self.logos = {}
        self.connect_error = ""
        self.custom_prev = None

    # -- Discord helpers ---------------------------------------------------
    def _valid_client_id(self, cid):
        return bool(cid) and cid != PLACEHOLDER_CLIENT_ID and str(cid).isdigit()

    def _connect(self, cid):
        if self.rpc and self.connected_id == cid:
            return True
        self._disconnect()
        errors = []
        for pipe in range(10):          # Discord uses discord-ipc-0 to -9
            rpc = None
            try:
                rpc = Presence(str(cid), pipe=pipe)
                rpc.connect()
            except Exception as e:
                name = type(e).__name__
                if name not in ("DiscordNotFound", "InvalidPipe"):
                    errors.append(f"pipe {pipe}: {name}: {e}")
                loop = getattr(rpc, "loop", None)
                if loop is not None and not loop.is_running():
                    loop.close()
                continue
            self.rpc = rpc
            self.connected_id = cid
            self.last_payload = None
            log(f"Connected to Discord (pipe {pipe})")
            return True
        self.connect_error = errors[0] if errors else "no Discord pipe found"
        log_once("connect", "Discord connect failed: " + ("; ".join(errors) or self.connect_error))
        return False

    def _disconnect(self, clear=True):
        if self.rpc:
            try:
                if clear:
                    self.rpc.clear()
            except Exception:
                pass
            try:
                self.rpc.close()
            except Exception:
                pass
        self.rpc = None
        self.connected_id = None
        self.last_payload = None

    def _clear(self):
        if self.rpc:
            try:
                self.rpc.clear()
            except Exception:
                self._disconnect(clear=False)
        self.last_payload = None

    def _update(self, view):
        payload = {
            "details": view["details"],
            "state": view["state"],
            "large_text": view["large_text"],
        }
        buttons = [{"label": label, "url": url[:512]} for label, url in
                   (("View on ESPN", view["match_url"]),
                    ("Where to Watch", view["watch_url"])) if url]
        if buttons:
            payload["buttons"] = buttons
        if view["large_image"]:
            payload["large_image"] = view["large_image"]
        self._send(payload)

    def _update_idle(self, league_id):
        """Shown when there is no match to display."""
        team = (self.cfg.get("team_filter") or "").strip()
        if team:
            state = f"Following {team}"
        else:
            state = LEAGUE_NAMES.get(league_id) or league_id or "Soccer"
        payload = {
            "details": "Looking for a match...",
            "state": state[:128],
            "large_text": state[:128],
            "buttons": [{"label": "Open ESPN", "url": ESPN + "/soccer/"}],
        }
        if self.logos.get(league_id):
            payload["large_image"] = self.logos[league_id]
        self._send(payload)

    def _send(self, payload):
        if ActivityType is not None:
            payload["activity_type"] = ActivityType.WATCHING

        key = json.dumps({k: v for k, v in payload.items() if k != "activity_type"}, sort_keys=True)
        # Send every cycle, even if unchanged: after a Discord restart this is
        # what notices the dead connection and puts the status back.
        try:
            self.rpc.update(**payload)
            if key != self.last_payload:
                log(f"Presence sent: {payload.get('details')}")
            self.last_payload = key
        except Exception as e:
            log(f"RPC update failed: {e}")
            self._disconnect(clear=False)

    # -- live events -------------------------------------------------------
    def _reset_events(self, match_id=None):
        self.ev_match_id = match_id
        self.ev_seen = set()
        self.ev_primed = False
        self.highlight_text = None
        self.highlight_until = 0.0

    def _check_events(self, m):
        """Detect new goals/cards in the tracked live match and set a
        temporary highlight. Existing events at startup are ignored."""
        mid = m.get("id")
        if mid != self.ev_match_id:
            self._reset_events(mid)
        if not self.cfg.get("event_alerts") or match_phase(m) != "live":
            return
        try:
            events = normalize_events(fetch_match_events(m), m["home"], m["away"])
        except Exception as e:
            log_once("events", f"Event fetch failed: {e}")
            return

        keys = {e["key"] for e in events}
        if not self.ev_primed:
            self.ev_seen = keys
            self.ev_primed = True
            return

        new = [e for e in events if e["key"] not in self.ev_seen]
        self.ev_seen |= keys
        wanted_types = set(self.cfg.get("event_types") or [])
        wanted = [e for e in new if e["kind"] in wanted_types]
        if wanted:
            try:
                secs = max(MIN_HIGHLIGHT, int(self.cfg.get("event_highlight_seconds")))
            except (TypeError, ValueError):
                secs = 60
            self.highlight_text = event_text(wanted[-1])
            self.highlight_until = time.time() + secs
            log(f"Event: {self.highlight_text}")

    def _active_highlight(self):
        if self.highlight_text and time.time() < self.highlight_until:
            return self.highlight_text
        return None

    # -- your own match ----------------------------------------------------
    def _league_logo(self, name):
        """Logo URL if the typed league is one we know, else None."""
        wanted = str(name).strip().lower()
        slug = next((k for k, v in LEAGUE_NAMES.items() if v.lower() == wanted), None)
        if slug and slug not in self.logos:
            try:
                data = _get_json(f"{ESPN_API}/{slug}/scoreboard", {})
                info = (data.get("leagues") or [{}])[0]
                self.logos[slug] = (info.get("logos") or [{}])[0].get("href")
            except (requests.RequestException, ValueError) as e:
                log_once("logo", f"League logo fetch failed: {e}")
        return self.logos.get(slug)

    def _custom_cycle(self, enabled, cid):
        c = {**CUSTOM_DEFAULTS, **(self.cfg.get("custom_match") or {})}
        now = (c["home"], c["away"], c["home_score"], c["away_score"])
        old, self.custom_prev = self.custom_prev, now
        if old and (old[:2] != now[:2] or now[2] < old[2] or now[3] < old[3]):   # new teams or a corrected score
            self.highlight_text = None
        elif old and c["status"] in ("Live", "Extra time") and self.cfg.get("event_alerts"):
            for i, team in ((2, c["home"]), (3, c["away"])):
                if now[i] > old[i]:
                    self.highlight_text = f"\u26bd GOAL! {team} {custom_minute(c)}"[:128]
                    try:
                        secs = int(self.cfg.get("event_highlight_seconds"))
                    except (TypeError, ValueError):
                        secs = 60
                    self.highlight_until = time.time() + max(MIN_HIGHLIGHT, secs)
        live = c["status"] in ("Live", "Extra time")
        view = build_custom_view(c, self.cfg, self._active_highlight() if live else None)
        if not view["large_image"]:
            view["large_image"] = self._league_logo(c["competition"])
        label = "Custom: " + view["tray_text"]
        self.state.set_status(label if enabled else "Paused - " + label,
                              None, view["watch_url"])
        if not enabled:
            self._disconnect(clear=True)
        elif not self._valid_client_id(cid):
            self.state.set_status("Set Client ID in Settings")
        elif not self._connect(cid):
            self.state.set_status(f"Discord: {self.connect_error}")
        else:
            self._update(view)

    # -- main loop ---------------------------------------------------------
    def run(self):
        while not self.state.stop_event.is_set():
            try:
                self._cycle()
            except Exception:
                log("Worker cycle error:\n" + traceback.format_exc())
                self.state.set_status("Error - see espn_rpc.log")
            try:
                refresh = max(MIN_REFRESH, int(self.cfg.get("refresh_seconds")))
            except (TypeError, ValueError):
                refresh = 20
            self.state.refresh_event.wait(refresh)
            self.state.refresh_event.clear()
        self._disconnect(clear=True)

    def _cycle(self):
        enabled = bool(self.cfg.get("rpc_enabled"))
        cid = str(self.cfg.get("client_id") or "").strip()

        if self.cfg.get("custom_on"):
            self._custom_cycle(enabled, cid)
            return
        self.custom_prev = None

        try:
            league_id = parse_league_id(self.cfg.get("league_id"))
        except ValueError:
            league_id = None
        try:
            match_id = parse_match_id(self.cfg.get("match_id"))
        except ValueError:
            match_id = None

        try:
            pinned = match_id is not None
            leagues = fetch_leagues(slugs_for(league_id, everything=pinned),
                                    include_tomorrow=pinned)
            self.logos.update({lg["id"]: lg["logo"] for lg in leagues})
        except Exception as e:
            log_once("fetch", f"Fetch failed: {e}")
            self.state.set_status("Can't reach ESPN - see espn_rpc.log")
            return

        match, league, note = select_match(
            leagues, league_id, self.cfg.get("team_filter"), match_id)
        if not match:
            self._reset_events()
            if not enabled:
                self.state.set_status("Paused - looking for a match...")
                self._disconnect(clear=True)
                return
            if not self._valid_client_id(cid):
                self.state.set_status("Set Client ID in Settings")
                return
            if not self._connect(cid):
                self.state.set_status(f"Discord: {self.connect_error}")
                return
            self.state.set_status("Looking for a match...")
            self._update_idle(league_id)
            return

        self._check_events(match)
        if match["status"].get("shootout"):
            try:
                match["kicks"] = fetch_shootout(match)
            except (requests.RequestException, ValueError) as e:
                log_once("shootout", f"Shootout fetch failed: {e}")
        highlight = self._active_highlight() if match_phase(match) == "live" else None
        view = build_view(match, league, self.cfg, highlight)

        label = view["tray_text"]
        if note:
            label = f"{label}  ({note})"
        if not enabled:
            label = f"Paused - {label}"
        self.state.set_status(label, view["match_url"], view["watch_url"])

        if not enabled:
            self._disconnect(clear=True)
            return
        if not self._valid_client_id(cid):
            self.state.set_status("Set Client ID in Settings", view["match_url"], view["watch_url"])
            return
        if not self._connect(cid):
            self.state.set_status(f"Discord: {self.connect_error}",
                                  view["match_url"], view["watch_url"])
            return
        self._update(view)


# --------------------------------------------------------------------------
# Tray icon (generated with Pillow)
# --------------------------------------------------------------------------

def make_icon(size=64):
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = 2
    d.ellipse([pad, pad, size - pad, size - pad], fill="white", outline=(20, 20, 20), width=3)

    c = size / 2

    def pent(radius, rot=-90):
        return [
            (c + radius * math.cos(math.radians(rot + i * 72)),
             c + radius * math.sin(math.radians(rot + i * 72)))
            for i in range(5)
        ]

    inner = pent(size * 0.17)
    d.polygon(inner, fill=(20, 20, 20))
    outer = pent(size * 0.40)
    for p_in, p_out in zip(inner, outer):
        d.line([p_in, p_out], fill=(20, 20, 20), width=2)
    for p in outer:
        d.ellipse([p[0] - 4, p[1] - 4, p[0] + 4, p[1] + 4], fill=(20, 20, 20))
    return img


# --------------------------------------------------------------------------
# Settings + match picker windows (one dedicated Tk thread)
# --------------------------------------------------------------------------

LOGO_CACHE = {}
_logo_lock = threading.Lock()


def fetch_logo_image(url):
    """Download a logo (any thread). Cached. Returns a PIL image or None."""
    if not url:
        return None
    with _logo_lock:
        if url in LOGO_CACHE:
            return LOGO_CACHE[url]
    img = None
    try:
        r = requests.get(url, timeout=10)
        r.raise_for_status()
        img = Image.open(io.BytesIO(r.content)).convert("RGBA")
        img.thumbnail((36, 36))
    except Exception:
        img = None
    with _logo_lock:
        LOGO_CACHE[url] = img
    return img


def _scroll_box(parent):
    canvas = tk.Canvas(parent, highlightthickness=0, background="#f4f4f4")
    sb = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
    inner = tk.Frame(canvas, background="#f4f4f4")
    inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
    win_id = canvas.create_window((0, 0), window=inner, anchor="nw")
    canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win_id, width=e.width))
    canvas.configure(yscrollcommand=sb.set)
    canvas.pack(side="left", fill="both", expand=True)
    sb.pack(side="right", fill="y")

    def wheel(e):
        canvas.yview_scroll(int(-e.delta / 120), "units")
    canvas.bind("<Enter>", lambda e: canvas.bind_all("<MouseWheel>", wheel))
    canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))
    return canvas, inner


class SettingsUI(threading.Thread):
    def __init__(self, state):
        super().__init__(daemon=True, name="tk-ui")
        self.state = state
        self.cfg = state.cfg
        self.requests = queue.Queue()
        self.picker_q = queue.Queue()
        self.root = None
        self.window = None
        self.picker = None
        self.custom = None
        self.match_var = None

    def open(self):
        self.requests.put("open")

    def open_picker(self):
        self.requests.put("picker")

    def open_custom(self):
        self.requests.put("custom")

    def shutdown(self):
        self.requests.put("quit")

    def run(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.after(150, self._poll)
        self.root.mainloop()

    def _poll(self):
        try:
            while True:
                req = self.requests.get_nowait()
                if req == "quit":
                    self.root.destroy()
                    return
                if req == "open":
                    self._show()
                elif req == "picker":
                    self._show_picker()
                elif req == "custom":
                    self._show_custom()
        except queue.Empty:
            pass
        self.root.after(150, self._poll)

    def _sync_match_var(self):
        try:
            if self.match_var is not None:
                mid = self.cfg.get("match_id")
                self.match_var.set("" if mid is None else str(mid))
        except Exception:
            pass

    # -- settings ----------------------------------------------------------
    def _show(self):
        if self.window is not None and self.window.winfo_exists():
            self.window.deiconify()
            self.window.lift()
            self.window.focus_force()
            return

        win = tk.Toplevel(self.root)
        self.window = win
        win.title("ESPN Discord RPC - Settings")
        win.resizable(False, False)
        win.attributes("-topmost", True)

        cfg = self.cfg.snapshot()
        frm = ttk.Frame(win, padding=12)
        frm.grid(sticky="nsew")

        ttk.Label(frm, text=self.state.status_text, foreground="#555",
                  wraplength=420).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))

        def val(key, default=""):
            v = cfg.get(key, DEFAULT_CONFIG.get(key, default))
            return "" if v is None else v

        fields = [
            ("Client ID", "client_id"),
            ("League code (blank = all)", "league_id"),
            ("Team filter", "team_filter"),
            ("Match ID or ESPN URL (blank = auto)", "match_id"),
            ("Custom watch URL", "watch_url"),
            ("Refresh (seconds, min 15)", "refresh_seconds"),
            ("Event status duration (seconds)", "event_highlight_seconds"),
        ]
        vars_ = {}
        r = 1
        for label, key in fields:
            ttk.Label(frm, text=label).grid(row=r, column=0, sticky="w", pady=3, padx=(0, 10))
            v = tk.StringVar(value=str(val(key)))
            ttk.Entry(frm, textvariable=v, width=36).grid(row=r, column=1, pady=3)
            vars_[key] = v
            if key == "match_id":
                self.match_var = v
                ttk.Button(frm, text="Pick...", width=7,
                           command=self.open_picker).grid(row=r, column=2, padx=(6, 0))
            r += 1

        # event alert checkboxes
        ttk.Label(frm, text="Event alerts").grid(row=r, column=0, sticky="w", pady=(8, 3))
        box = ttk.Frame(frm)
        box.grid(row=r, column=1, columnspan=2, sticky="w", pady=(8, 3))
        alerts_var = tk.BooleanVar(value=bool(cfg.get("event_alerts")))
        ttk.Checkbutton(box, text="On", variable=alerts_var).pack(side="left", padx=(0, 10))
        chosen = set(cfg.get("event_types") or [])
        type_vars = {}
        for key, label in (("goal", "Goals"), ("yellow", "Yellow"), ("red", "Red"), ("sub", "Subs")):
            tv = tk.BooleanVar(value=key in chosen)
            ttk.Checkbutton(box, text=label, variable=tv).pack(side="left", padx=(0, 6))
            type_vars[key] = tv
        r += 1

        hint = ("League codes: eng.1 Premier League, esp.1 LaLiga, ita.1 Serie A,\n"
                "ger.1 Bundesliga, fra.1 Ligue 1, usa.1 MLS, uefa.champions")
        ttk.Label(frm, text=hint, foreground="#777").grid(
            row=r, column=0, columnspan=3, sticky="w", pady=(8, 8))
        r += 1

        def save():
            try:
                league = parse_league_id(vars_["league_id"].get())
            except ValueError as e:
                messagebox.showerror("Invalid value", str(e), parent=win)
                return
            try:
                match = parse_match_id(vars_["match_id"].get())
            except ValueError as e:
                messagebox.showerror("Invalid value", str(e), parent=win)
                return
            try:
                refresh = max(MIN_REFRESH, int(vars_["refresh_seconds"].get().strip()))
                dur = max(MIN_HIGHLIGHT, int(vars_["event_highlight_seconds"].get().strip()))
            except ValueError:
                messagebox.showerror("Invalid value", "Seconds fields must be whole numbers.", parent=win)
                return
            self.cfg.update(
                client_id=vars_["client_id"].get().strip() or PLACEHOLDER_CLIENT_ID,
                league_id=league,
                team_filter=vars_["team_filter"].get().strip(),
                match_id=match,
                watch_url=vars_["watch_url"].get().strip(),
                refresh_seconds=refresh,
                event_highlight_seconds=dur,
                event_alerts=bool(alerts_var.get()),
                event_types=[k for k in ALL_EVENT_TYPES if type_vars[k].get()],
            )
            self.state.refresh_event.set()
            win.destroy()

        def on_close():
            self.match_var = None
            win.destroy()

        btns = ttk.Frame(frm)
        btns.grid(row=r, column=0, columnspan=3, sticky="e")
        ttk.Button(btns, text="Cancel", command=on_close).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="Save", command=save).pack(side="right")

        win.protocol("WM_DELETE_WINDOW", on_close)
        win.bind("<Destroy>", lambda e: setattr(self, "match_var", None) if e.widget is win else None)
        win.lift()
        win.focus_force()

    # -- make your own match -----------------------------------------------
    def _show_custom(self):
        if self.custom is not None and self.custom.winfo_exists():
            self.custom.deiconify()
            self.custom.lift()
            self.custom.focus_force()
            return

        win = tk.Toplevel(self.root)
        self.custom = win
        win.title("Make a match")
        win.resizable(False, False)
        win.attributes("-topmost", True)
        frm = ttk.Frame(win, padding=12)
        frm.grid()

        saved = {**CUSTOM_DEFAULTS, **(self.cfg.get("custom_match") or {})}
        v = {k: tk.StringVar(value=str(saved[k])) for k in CUSTOM_DEFAULTS}
        clock = tk.BooleanVar(value=bool(saved.get("run_clock")))

        for col, text in enumerate(("", "Team name", "Score", "Penalties")):
            ttk.Label(frm, text=text).grid(row=0, column=col, sticky="w", padx=4)
        for row, side in ((1, "home"), (2, "away")):
            ttk.Label(frm, text=side.title()).grid(row=row, column=0, sticky="w", pady=3)
            ttk.Entry(frm, textvariable=v[side], width=24).grid(row=row, column=1, padx=4)
            for col, key in ((2, f"{side}_score"), (3, f"{side}_pens")):
                ttk.Spinbox(frm, from_=0, to=99, width=5,
                            textvariable=v[key]).grid(row=row, column=col, padx=4)

        ttk.Label(frm, text="Status").grid(row=3, column=0, sticky="w", pady=3)
        ttk.Combobox(frm, textvariable=v["status"], values=CUSTOM_STATUSES,
                     state="readonly", width=22).grid(row=3, column=1, sticky="w", padx=4)
        ttk.Label(frm, text="Minute").grid(row=4, column=0, sticky="w", pady=3)
        ttk.Entry(frm, textvariable=v["minute"], width=10).grid(row=4, column=1, sticky="w", padx=4)
        ttk.Checkbutton(frm, text="Run clock", variable=clock).grid(
            row=4, column=2, columnspan=2, sticky="w")
        ttk.Label(frm, text="League").grid(row=5, column=0, sticky="w", pady=3)
        ttk.Combobox(frm, textvariable=v["competition"], values=list(LEAGUE_NAMES.values()),
                     width=42).grid(row=5, column=1, columnspan=3, sticky="w", padx=4)
        ttk.Label(frm, text="Image URL").grid(row=6, column=0, sticky="w", pady=3)
        ttk.Entry(frm, textvariable=v["image_url"], width=44).grid(
            row=6, column=1, columnspan=3, sticky="w", padx=4)

        def apply():
            c = {k: var.get().strip() for k, var in v.items()}
            try:
                for k in ("home_score", "away_score", "home_pens", "away_pens"):
                    c[k] = max(0, int(c[k] or 0))
            except ValueError:
                messagebox.showerror("Invalid value", "Scores must be whole numbers.", parent=win)
                return
            c["home"] = c["home"] or "Home"
            c["away"] = c["away"] or "Away"
            c["run_clock"] = bool(clock.get())
            old = self.cfg.get("custom_match") or {}
            # keep the clock running if the minute and status weren't edited
            same = old.get("run_clock") and all(old.get(k) == c[k] for k in ("minute", "status"))
            c["since"] = old.get("since", time.time()) if same else time.time()
            self.cfg.update(custom_match=c, custom_on=True)
            self.state.refresh_event.set()

        def goal(side):
            var = v[f"{side}_score"]
            try:
                var.set(str(int(var.get() or 0) + 1))
            except ValueError:
                var.set("1")
            apply()

        kicks_text = tk.StringVar()

        def show_kicks():
            kicks_text.set("\n".join(
                f"{v[side].get()}: " + (" ".join(
                    "\u2705" if k == "1" else "\u274c" for k in v[f"{side}_kicks"].get())
                    or "no kicks yet") for side in ("home", "away")))

        def set_kicks(side, taken):
            v[f"{side}_kicks"].set(taken)
            v[f"{side}_pens"].set(str(taken.count("1")))
            if v["status"].get() != "Won on penalties":
                v["status"].set("Penalties")
            show_kicks()
            apply()

        def clear_kicks():
            for side in ("home", "away"):
                v[f"{side}_kicks"].set("")
                v[f"{side}_pens"].set("0")
            show_kicks()
            apply()

        shootout = ttk.LabelFrame(frm, text="Penalty shootout", padding=8)
        shootout.grid(row=8, column=0, columnspan=4, sticky="we", pady=(4, 4))
        for row, side in enumerate(("home", "away")):
            taken = v[f"{side}_kicks"]
            ttk.Button(shootout, text=f"{side.title()} scores \u2705",
                       command=lambda s_=side, t=taken: set_kicks(s_, t.get() + "1")).grid(row=row, column=0, padx=3, pady=2)
            ttk.Button(shootout, text=f"{side.title()} misses \u274c",
                       command=lambda s_=side, t=taken: set_kicks(s_, t.get() + "0")).grid(row=row, column=1, padx=3, pady=2)
            ttk.Button(shootout, text="Undo",
                       command=lambda s_=side, t=taken: set_kicks(s_, t.get()[:-1])).grid(row=row, column=2, padx=3, pady=2)
        ttk.Button(shootout, text="Clear kicks", command=clear_kicks).grid(row=0, column=3, rowspan=2, padx=(10, 0))
        ttk.Label(shootout, textvariable=kicks_text).grid(row=2, column=0, columnspan=4, sticky="w", pady=(6, 0))
        show_kicks()

        def stop():
            self.cfg.update(custom_on=False)
            self.state.refresh_event.set()
            win.destroy()

        goals = ttk.Frame(frm)
        goals.grid(row=7, column=0, columnspan=4, pady=(10, 4))
        ttk.Button(goals, text="+ Home goal", command=lambda: goal("home")).pack(side="left", padx=4)
        ttk.Button(goals, text="+ Away goal", command=lambda: goal("away")).pack(side="left", padx=4)
        btns = ttk.Frame(frm)
        btns.grid(row=10, column=0, columnspan=4, sticky="e", pady=(6, 0))
        ttk.Button(btns, text="Close", command=win.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="Show on Discord", command=apply).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="Back to real matches", command=stop).pack(side="right")
        win.lift()
        win.focus_force()

    # -- match picker: all leagues, then one league's matches ---------------
    def _show_picker(self):
        if self.picker is not None and self.picker.winfo_exists():
            self.picker.deiconify()
            self.picker.lift()
            self.picker.focus_force()
            return

        while not self.picker_q.empty():       # drop stale results
            try:
                self.picker_q.get_nowait()
            except queue.Empty:
                break

        win = tk.Toplevel(self.root)
        self.picker = win
        win.title("Pick a match")
        win.geometry("860x580")
        win.attributes("-topmost", True)

        data = {"leagues": [], "open": None, "sel": self.cfg.get("match_id")}
        photos = {}          # url -> PhotoImage (must be made on the Tk thread)
        row_widgets = {}     # match id -> row frame
        dirty = [False]
        info = tk.StringVar(value="Loading leagues...")
        title_var = tk.StringVar(value="Leagues")
        search = tk.StringVar()

        # bottom bar first, so it keeps its space when the window is resized
        btns = ttk.Frame(win, padding=(10, 4, 10, 10))
        btns.pack(fill="x", side="bottom")
        ttk.Button(btns, text="Close", command=win.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="Track selected match",
                   command=lambda: use_selected()).pack(side="right")
        ttk.Button(btns, text="Use automatic match",
                   command=lambda: use_auto()).pack(side="left")

        top = ttk.Frame(win, padding=(10, 10, 10, 4))
        top.pack(fill="x")
        back_btn = ttk.Button(top, text="< Leagues", command=lambda: show_leagues())
        back_btn.pack(side="left")
        ttk.Label(top, textvariable=title_var, font=("Segoe UI", 12, "bold")).pack(side="left", padx=10)
        ttk.Button(top, text="Reload", command=lambda: load()).pack(side="right")
        ttk.Entry(top, textvariable=search, width=24).pack(side="right", padx=6)
        ttk.Label(top, text="Search:").pack(side="right")
        ttk.Label(win, textvariable=info, foreground="#555").pack(anchor="w", padx=10)

        body = ttk.Frame(win, padding=(10, 4))
        body.pack(fill="both", expand=True)
        leagues_view = ttk.Frame(body)
        lg_canvas, lg_inner = _scroll_box(leagues_view)
        matches_view = ttk.Frame(body)
        mt_canvas, mt_inner = _scroll_box(matches_view)

        def find_league(slug):
            for lg in data["leagues"]:
                if lg["id"] == slug:
                    return lg
            return {"id": slug, "name": LEAGUE_NAMES.get(slug, slug),
                    "logo": None, "matches": []}

        def all_slugs():
            slugs = list(LEAGUE_NAMES)
            for lg in data["leagues"]:
                if lg["id"] not in slugs:
                    slugs.append(lg["id"])
            return slugs

        def logo_or_gap(parent, url, bg):
            img = photos.get(url) if url else None
            if img is not None:
                return tk.Label(parent, image=img, background=bg, borderwidth=0)
            return tk.Label(parent, text="", width=4, background=bg)

        # -- page 1: all leagues --
        def fill_grid():
            for w in lg_inner.winfo_children():
                w.destroy()
            needle = search.get().strip().lower()
            shown = 0
            total = 0
            for slug in all_slugs():
                lg = find_league(slug)
                total += len(lg["matches"])
                if needle and needle not in (lg["name"] or "").lower() and needle not in slug:
                    continue
                n = len(lg["matches"])
                card = tk.Frame(lg_inner, relief="ridge", bd=1, background="#ffffff",
                                cursor="hand2", padx=14, pady=12)
                card.grid(row=shown // 3, column=shown % 3, padx=8, pady=8, sticky="nsew")
                logo_or_gap(card, lg["logo"], "#ffffff").pack()
                tk.Label(card, text=lg["name"], font=("Segoe UI", 10, "bold"),
                         background="#ffffff").pack(pady=(6, 0))
                count = (f"{n} match{'es' if n != 1 else ''} today/tomorrow"
                         if n else "No matches today/tomorrow")
                tk.Label(card, text=count, foreground="#555", background="#ffffff").pack()
                for w in [card] + card.winfo_children():
                    w.bind("<Button-1>", lambda e, s_=slug: show_matches(s_))
                shown += 1
            if not shown:
                ttk.Label(lg_inner, text="No leagues match that search.").grid(
                    row=0, column=0, padx=10, pady=10)
            info.set(f"{total} matches today and tomorrow. Click a league to see its matches.")

        # -- page 2: matches of one league --
        def paint(widget, color):
            try:
                widget.configure(background=color)
            except tk.TclError:
                pass
            for child in widget.winfo_children():
                paint(child, color)

        def paint_selection():
            for mid, row in row_widgets.items():
                chosen = str(mid) == str(data["sel"])
                paint(row, "#dbeafe" if chosen else "#ffffff")

        def select(mid):
            data["sel"] = mid
            paint_selection()

        def add_row(m):
            mid = m["id"]
            phase = match_phase(m)
            if phase == "live":
                centre = f"{_score(m)}\n{_live_time(m)}"
            elif phase == "finished":
                centre = f"{_score(m)}\n{m['status'].get('label') or 'FT'}"
                if m["home"].get("pens") is not None:
                    centre = (f"{_score(m)}\nPens {int(m['home']['pens'])}-"
                              f"{int(m['away'].get('pens') or 0)}")
            else:
                centre = _kickoff_local(m)
            row = tk.Frame(mt_inner, background="#ffffff", cursor="hand2", padx=8, pady=6)
            row.pack(fill="x", pady=1)
            row.columnconfigure(1, weight=1)
            row.columnconfigure(3, weight=1)
            logo_or_gap(row, m["home"].get("logo"), "#ffffff").grid(row=0, column=0, padx=4)
            tk.Label(row, text=m["home"]["name"], background="#ffffff", anchor="e").grid(
                row=0, column=1, sticky="e")
            tk.Label(row, text=centre, background="#ffffff", width=12,
                     font=("Segoe UI", 10, "bold")).grid(row=0, column=2, padx=10)
            tk.Label(row, text=m["away"]["name"], background="#ffffff", anchor="w").grid(
                row=0, column=3, sticky="w")
            logo_or_gap(row, m["away"].get("logo"), "#ffffff").grid(row=0, column=4, padx=4)
            for w in [row] + list(row.winfo_children()):
                w.bind("<Button-1>", lambda e, mid=mid: select(mid))
                w.bind("<Double-1>", lambda e, mid=mid: use_selected(mid))
            row_widgets[mid] = row

        def render_matches():
            for w in mt_inner.winfo_children():
                w.destroy()
            row_widgets.clear()
            lg = find_league(data["open"])
            needle = search.get().strip().lower()
            order = {"live": 0, "upcoming": 1, "finished": 2}
            rows = []
            for m in lg["matches"]:
                text = f"{m['home']['name']} {m['away']['name']}".lower()
                if needle and needle not in text:
                    continue
                rows.append((order[match_phase(m)], str(m["status"].get("utcTime") or ""), m))
            rows.sort(key=lambda r: (r[0], r[1]))
            if not rows:
                ttk.Label(mt_inner, text="No matches for this league today or tomorrow.").pack(
                    pady=20, padx=10)
            for _, _, m in rows:
                add_row(m)
            paint_selection()
            cur = "automatic" if data["sel"] is None else f"match {data['sel']}"
            info.set(f"{len(rows)} match(es) in {lg['name']}. Tracking: {cur}. "
                     "Double-click a match to track it.")

        def refresh_view():
            if data["open"] is None:
                fill_grid()
            else:
                render_matches()

        def show_leagues():
            data["open"] = None
            title_var.set("Leagues")
            back_btn.state(["disabled"])
            matches_view.pack_forget()
            leagues_view.pack(fill="both", expand=True)
            fill_grid()

        def show_matches(slug):
            data["open"] = slug
            title_var.set(find_league(slug)["name"])
            back_btn.state(["!disabled"])
            leagues_view.pack_forget()
            matches_view.pack(fill="both", expand=True)
            render_matches()

        # -- choosing --
        def use_selected(mid=None):
            if mid is not None:
                data["sel"] = mid
            if data["sel"] is None:
                return
            self.cfg.update(match_id=int(data["sel"]), custom_on=False)
            self.state.refresh_event.set()
            self._sync_match_var()
            win.destroy()

        def use_auto():
            self.cfg.update(match_id=None, custom_on=False)
            self.state.refresh_event.set()
            self._sync_match_var()
            win.destroy()

        # -- loading (background threads only put items on the queue) --
        def load():
            info.set("Loading matches...")

            def work():
                try:
                    self.picker_q.put(("ok", fetch_leagues(
                        slugs_for(None, everything=True), include_tomorrow=True)))
                except Exception as e:
                    self.picker_q.put(("err", str(e)))
            threading.Thread(target=work, daemon=True).start()

        def start_logos():
            urls = set()
            for lg in data["leagues"]:
                if lg.get("logo"):
                    urls.add(lg["logo"])
                for m in lg["matches"]:
                    for side in ("home", "away"):
                        if m[side].get("logo"):
                            urls.add(m[side]["logo"])

            def work():
                for u in urls:
                    self.picker_q.put(("logo", (u, fetch_logo_image(u))))
            threading.Thread(target=work, daemon=True).start()

        def poll():
            if not win.winfo_exists():
                return
            try:
                while True:
                    kind, payload = self.picker_q.get_nowait()
                    if kind == "ok":
                        data["leagues"] = payload
                        start_logos()
                        dirty[0] = True
                    elif kind == "logo":
                        url, img = payload
                        if img is not None and url not in photos:
                            photos[url] = ImageTk.PhotoImage(img)
                        dirty[0] = True
                    else:
                        info.set(f"Could not load matches: {payload}")
            except queue.Empty:
                pass
            if dirty[0]:          # redraw once per batch, not once per logo
                dirty[0] = False
                refresh_view()
            win.after(200, poll)

        search.trace_add("write", lambda *_: refresh_view())
        show_leagues()
        load()
        poll()
        win.lift()
        win.focus_force()


# --------------------------------------------------------------------------
# Main / tray
# --------------------------------------------------------------------------

def main():
    cfg = Config()
    state = AppState(cfg)
    worker = RpcWorker(state)
    ui = SettingsUI(state)

    def open_url(url):
        if url:
            try:
                webbrowser.open(url)
            except Exception:
                log("Could not open browser:\n" + traceback.format_exc())

    def on_open_match(icon, item):
        open_url(state.match_url)

    def on_watch(icon, item):
        open_url(state.watch_url)

    def on_pick(icon, item):
        ui.open_picker()

    def on_custom(icon, item):
        ui.open_custom()

    def on_auto(icon, item):
        cfg.update(match_id=None, custom_on=False)
        state.refresh_event.set()
        icon.update_menu()

    def on_toggle(icon, item):
        cfg.update(rpc_enabled=not cfg.get("rpc_enabled"))
        state.refresh_event.set()
        icon.update_menu()

    def on_toggle_events(icon, item):
        cfg.update(event_alerts=not cfg.get("event_alerts"))
        state.refresh_event.set()
        icon.update_menu()

    def on_settings(icon, item):
        ui.open()

    def on_quit(icon, item):
        state.stop_event.set()
        state.refresh_event.set()
        worker.join(timeout=5)   # worker clears + closes RPC on exit
        ui.shutdown()
        icon.stop()

    menu = Menu(
        MenuItem(lambda item: state.status_text, None, enabled=False),
        Menu.SEPARATOR,
        MenuItem("Open Match on ESPN", on_open_match,
                 enabled=lambda item: bool(state.match_url)),
        MenuItem("Find Where to Watch", on_watch,
                 enabled=lambda item: bool(state.watch_url)),
        Menu.SEPARATOR,
        MenuItem("Pick Match...", on_pick),
        MenuItem("Make a Match...", on_custom),
        MenuItem("Use Automatic Match", on_auto,
                 enabled=lambda item: cfg.get("match_id") is not None or bool(cfg.get("custom_on"))),
        MenuItem("Event Alerts (goals/cards)", on_toggle_events,
                 checked=lambda item: bool(cfg.get("event_alerts"))),
        Menu.SEPARATOR,
        MenuItem("Toggle Rich Presence", on_toggle,
                 checked=lambda item: bool(cfg.get("rpc_enabled"))),
        MenuItem("Settings...", on_settings),
        Menu.SEPARATOR,
        MenuItem("Quit", on_quit),
    )

    icon = pystray.Icon("espn_rpc", make_icon(), "ESPN Discord RPC", menu)

    # Refresh the tray tooltip/menu text whenever status changes.
    def ticker():
        last = None
        while not state.stop_event.is_set():
            current = state.status_text
            if current != last:
                last = current
                try:
                    icon.title = ("ESPN RPC: " + current)[:127]
                    icon.update_menu()
                except Exception:
                    pass
            state.stop_event.wait(2)

    ui.start()
    worker.start()
    threading.Thread(target=ticker, daemon=True, name="tray-ticker").start()

    # First run with a missing client ID: open Settings automatically.
    if str(cfg.get("client_id")) == PLACEHOLDER_CLIENT_ID:
        ui.open()

    icon.run()  # blocks until Quit


if __name__ == "__main__":
    main()
