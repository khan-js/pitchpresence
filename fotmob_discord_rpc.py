#!/usr/bin/env python3
"""
fotmob_discord_rpc.py
=====================
Shows live soccer scores and league logos from FotMob as a Discord Rich
Presence ("Watching ...") with a Windows system tray icon and two buttons.

Features
    * Auto-picks the best match (live > upcoming > finished) or lets you PIN
      a specific match (tray -> "Pick Match...", or paste a match ID / FotMob
      match URL in Settings).
    * Live event alerts: when a goal, yellow card or red card happens in the
      tracked match, your status switches to that event (e.g. "Red card:
      Ramos (Real Madrid) 78'") for a configurable time, with the score kept
      on the second line, then returns to the normal score line.

Install:
    pip install requests pypresence pystray pillow

Build a standalone exe:
    pyinstaller --noconsole --onefile fotmob_discord_rpc.py

Common FotMob league IDs (league_id in config.json; null/blank = all leagues):
    47  Premier League          87  LaLiga
    55  Serie A                 54  Bundesliga
    53  Ligue 1                 130 MLS
    230 Liga MX                 42  UEFA Champions League
"""

import datetime as dt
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

import requests
from PIL import Image, ImageDraw
import pystray
from pystray import Menu, MenuItem
from pypresence import Presence

try:
    from pypresence import ActivityType
except ImportError:  # very old pypresence
    ActivityType = None

import tkinter as tk
from tkinter import messagebox, ttk

# --------------------------------------------------------------------------
# Paths / constants
# --------------------------------------------------------------------------

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
LOG_PATH = os.path.join(BASE_DIR, "fotmob_rpc.log")

PLACEHOLDER_CLIENT_ID = "YOUR_DISCORD_APPLICATION_ID"
MIN_REFRESH = 15          # Discord RPC rate limit is roughly one update per 15s
MIN_HIGHLIGHT = 15

FOTMOB = "https://www.fotmob.com"
# FotMob moved its JSON endpoints from /api/ to /api/data/; try the new path
# first and keep the old one as a fallback.
API_BASES = [FOTMOB + "/api/data", FOTMOB + "/api"]
MATCH_PAGE_URL = FOTMOB + "/match/{id}"
LOGO_URL = "https://images.fotmob.com/image_resources/logo/leaguelogo/{id}.png"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": FOTMOB + "/",
}
HTML_HEADERS = {**HEADERS, "Accept": "text/html,application/xhtml+xml"}

# ESPN's public scoreboard feed, used automatically when FotMob is unavailable.
ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports/soccer"
ESPN_HEADERS = {"User-Agent": HEADERS["User-Agent"], "Accept": "application/json"}
ESPN_SLUGS = {            # FotMob league ID -> ESPN league slug
    47: "eng.1", 87: "esp.1", 55: "ita.1", 54: "ger.1",
    53: "fra.1", 130: "usa.1", 230: "mex.1", 42: "uefa.champions",
}
FOTMOB_RETRY_SECONDS = 300   # after a FotMob failure, go straight to ESPN for a while

ALL_EVENT_TYPES = ["goal", "yellow", "red", "sub"]

LEAGUE_NAMES = {
    47: "Premier League", 87: "LaLiga", 55: "Serie A", 54: "Bundesliga",
    53: "Ligue 1", 130: "MLS", 230: "Liga MX", 42: "UEFA Champions League",
}

DEFAULT_CONFIG = {
    "client_id": "1581864915734364353",
    "league_id": 47,                    # None = all leagues
    "team_filter": "",
    "match_id": None,                   # None = automatic; or a FotMob match ID
    "watch_url": "",
    "refresh_seconds": 20,
    "rpc_enabled": True,
    "event_alerts": True,               # switch status on goals/cards
    "event_types": ["goal", "yellow", "red"],   # add "sub" for substitutions
    "event_highlight_seconds": 60,      # how long an event stays on your status
    "data_source": "auto",              # "auto" (FotMob, then ESPN), "fotmob" or "espn"
    "espn_league": "",                  # optional ESPN slug override, e.g. "eng.2"
}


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
    return int(s)


def parse_match_id(value):
    """Accepts a number, or a FotMob match URL such as
    https://www.fotmob.com/matches/team-vs-team/abc123#4506324 ."""
    if value is None:
        return None
    s = str(value).strip()
    if s.lower() in ("", "none", "null", "auto", "automatic"):
        return None
    if s.isdigit():
        return int(s)
    for pattern in (r"#(\d{4,})", r"/match/(\d{4,})", r"matchId=(\d{4,})"):
        m = re.search(pattern, s)
        if m:
            return int(m.group(1))
    raise ValueError("Could not find a match ID in that text")


# --------------------------------------------------------------------------
# FotMob fetching
# --------------------------------------------------------------------------

def _dig(obj, *keys):
    for k in keys:
        if isinstance(obj, dict):
            obj = obj.get(k)
        else:
            return None
    return obj


def _next_data(html):
    m = re.search(
        r'<script id="__NEXT_DATA__" type="application/json"[^>]*>(.*?)</script>',
        html,
        re.S,
    )
    if not m:
        raise ValueError("__NEXT_DATA__ not found")
    return json.loads(m.group(1))


def _find_leagues(obj, depth=0):
    """Recursively look for a 'leagues' list (used for __NEXT_DATA__)."""
    if depth > 6:
        return None
    if isinstance(obj, dict):
        lg = obj.get("leagues")
        if isinstance(lg, list) and lg and isinstance(lg[0], dict) and "matches" in lg[0]:
            return lg
        for v in obj.values():
            found = _find_leagues(v, depth + 1)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj[:50]:
            found = _find_leagues(v, depth + 1)
            if found:
                return found
    return None


_preferred_base = [None]


def _api_get_json(path, params):
    """GET <base>/<path>, trying each API base until one returns JSON."""
    bases = list(API_BASES)
    if _preferred_base[0] in bases:
        bases.remove(_preferred_base[0])
        bases.insert(0, _preferred_base[0])
    problems = []
    for base in bases:
        try:
            r = requests.get(f"{base}/{path}", params=params, headers=HEADERS, timeout=10)
        except requests.RequestException as e:
            problems.append(f"{base}: {type(e).__name__}")
            continue
        if r.status_code != 200:
            problems.append(f"{base}: HTTP {r.status_code}")
            continue
        try:
            data = r.json()
        except ValueError:
            ctype = (r.headers.get("Content-Type") or "unknown").split(";")[0]
            problems.append(f"{base}: not JSON ({ctype})")
            continue
        _preferred_base[0] = base
        return data
    raise RuntimeError("; ".join(problems))


def fetch_leagues_api(date_str):
    data = _api_get_json("matches", {"date": date_str, "timezone": "UTC", "ccode3": "USA"})
    leagues = data.get("leagues") if isinstance(data, dict) else None
    if isinstance(leagues, list):
        return leagues
    found = _find_leagues(data)
    if found:
        return found
    raise ValueError("No 'leagues' list in API response")


def fetch_leagues_html():
    r = requests.get(FOTMOB + "/", headers=HTML_HEADERS, timeout=15)
    r.raise_for_status()
    data = _next_data(r.text)
    page_props = _dig(data, "props", "pageProps") or {}
    leagues = _find_leagues(page_props.get("fallback")) or _find_leagues(page_props)
    if not leagues:
        raise ValueError("No leagues in __NEXT_DATA__")
    return leagues


_fotmob_retry_at = [0.0]


def fetch_leagues(include_tomorrow=False, league_id=None, espn_slug="", source="auto"):
    """Today's matches (UTC). Also yesterday shortly after UTC midnight so
    matches that straddle midnight are still found, and optionally tomorrow
    (needed to pin a match that hasn't kicked off yet).

    source: "auto" tries FotMob and falls back to ESPN, "fotmob" or "espn"
    forces one of them."""
    now = dt.datetime.now(dt.timezone.utc)
    dates = [now.strftime("%Y%m%d")]
    if now.hour < 5:
        dates.append((now - dt.timedelta(days=1)).strftime("%Y%m%d"))
    if include_tomorrow:
        dates.append((now + dt.timedelta(days=1)).strftime("%Y%m%d"))

    source = (source or "auto").strip().lower()
    fotmob_err = None
    if source != "espn":
        if source == "fotmob" or time.time() >= _fotmob_retry_at[0]:
            try:
                leagues = []
                for d in dates:
                    leagues.extend(fetch_leagues_api(d))
                _fotmob_retry_at[0] = 0.0
                return leagues
            except Exception as api_err:
                try:
                    leagues = fetch_leagues_html()
                    _fotmob_retry_at[0] = 0.0
                    return leagues
                except Exception as html_err:
                    fotmob_err = f"API failed [{api_err}]; HTML fallback failed [{html_err}]"
            _fotmob_retry_at[0] = time.time() + FOTMOB_RETRY_SECONDS
            if source == "fotmob":
                raise RuntimeError(fotmob_err)
        else:
            fotmob_err = "FotMob failed recently, retrying later"

    try:
        leagues = fetch_leagues_espn(dates, league_id, espn_slug)
    except Exception as espn_err:
        raise RuntimeError(f"{fotmob_err or 'FotMob skipped'}; ESPN failed [{espn_err}]")
    if fotmob_err:
        log_once("espn", f"FotMob unavailable ({fotmob_err}); using ESPN data")
    return leagues


# ---- ESPN fallback ---------------------------------------------------------

def _espn_scoreboard(slug, dates_param):
    r = requests.get(f"{ESPN_BASE}/{slug}/scoreboard", params={"dates": dates_param},
                     headers=ESPN_HEADERS, timeout=10)
    if r.status_code != 200:
        raise RuntimeError(f"{slug}: HTTP {r.status_code}")
    try:
        return r.json()
    except ValueError:
        raise RuntimeError(f"{slug}: not JSON")


def espn_event_to_match(ev):
    """ESPN scoreboard event -> the FotMob-style match dict the app uses."""
    comp = (ev.get("competitions") or [{}])[0]
    comps = comp.get("competitors") or []
    home = next((c for c in comps if c.get("homeAway") == "home"), comps[0] if comps else None)
    away = next((c for c in comps if c.get("homeAway") == "away"),
                comps[1] if len(comps) > 1 else None)
    if not home or not away:
        return None

    def tname(c):
        t = c.get("team") or {}
        return t.get("displayName") or t.get("name") or t.get("shortDisplayName") or "Team"

    st = comp.get("status") or ev.get("status") or {}
    stype = st.get("type") or {}
    state = stype.get("state")                     # pre / in / post
    sname = stype.get("name") or ""
    started = state in ("in", "post")
    finished = state == "post" or bool(stype.get("completed"))
    cancelled = sname in ("STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_CANCELLED",
                          "STATUS_ABANDONED")
    if sname == "STATUS_HALFTIME":
        live_short = "HT"
    else:
        live_short = st.get("displayClock") or stype.get("shortDetail") or "LIVE"

    hs, as_ = home.get("score"), away.get("score")
    status = {
        "started": started,
        "finished": finished,
        "cancelled": cancelled,
        "utcTime": ev.get("date") or comp.get("date"),
        "liveTime": {"short": live_short},
    }
    if started and hs is not None and as_ is not None:
        status["scoreStr"] = f"{hs} - {as_}"

    link = None
    for l in ev.get("links") or []:
        if l.get("href"):
            link = l["href"]
            if "summary" in (l.get("rel") or []):
                break

    eid = ev.get("id")
    return {
        "id": int(eid) if str(eid).isdigit() else eid,
        "home": {"name": tname(home), "score": hs},
        "away": {"name": tname(away), "score": as_},
        "status": status,
        "_source": "espn",
        "_url": link,
        "_details": comp.get("details") or [],
        "_home_team_id": str(_dig(home, "team", "id") or ""),
    }


def fetch_leagues_espn(dates, league_id, slug_override=""):
    dates = sorted(dates)
    dparam = dates[0] if dates[0] == dates[-1] else f"{dates[0]}-{dates[-1]}"
    slug = (slug_override or "").strip() or ESPN_SLUGS.get(league_id)
    reverse = {v: k for k, v in ESPN_SLUGS.items()}

    payloads, errors = [], []
    for sl in ([slug] if slug else ["all"]):
        try:
            payloads.append((sl, _espn_scoreboard(sl, dparam)))
        except Exception as e:
            errors.append(str(e))
    if not payloads and not slug:            # 'all' unavailable: use the main leagues
        for sl in ESPN_SLUGS.values():
            try:
                payloads.append((sl, _espn_scoreboard(sl, dparam)))
            except Exception as e:
                errors.append(str(e))
    if not payloads:
        raise RuntimeError("; ".join(errors))

    by_league = {}
    for sl, data in payloads:
        metas = data.get("leagues") or [{}]
        meta = (metas[0] if sl != "all" else {}) or {}
        fid = reverse.get(sl) or league_id
        logo = next((lg.get("href") for lg in meta.get("logos") or [] if lg.get("href")), None)
        for ev in data.get("events") or []:
            m = espn_event_to_match(ev)
            if not m:
                continue
            lname = (_dig(ev, "league", "name") or meta.get("name")
                     or ("Soccer" if sl == "all" else sl))
            entry = by_league.setdefault(lname, {
                "id": fid, "primaryId": fid, "name": lname, "matches": [], "_logo": logo})
            entry["matches"].append(m)
    return list(by_league.values())


def normalize_espn_events(m, home, away):
    """Goals/cards/subs from an ESPN match's `details` list."""
    out = []
    for d in m.get("_details") or []:
        if not isinstance(d, dict):
            continue
        ttxt = str(_dig(d, "type", "text") or "").lower()
        team_id = str(_dig(d, "team", "id") or "")
        team = home if team_id and team_id == m.get("_home_team_id") else away
        athletes = [a for a in (d.get("athletesInvolved") or []) if isinstance(a, dict)]
        names = [a.get("displayName") or a.get("shortName") or "" for a in athletes]
        player = names[0] if names and names[0] else "Unknown"
        minute = str(_dig(d, "clock", "displayValue") or "")

        kind, extra = None, {}
        if (d.get("scoringPlay") or ttxt.startswith("goal") or "own goal" in ttxt
                or "penalty - scored" in ttxt):
            kind = "goal"
            extra["own_goal"] = bool(d.get("ownGoal")) or "own goal" in ttxt
            extra["penalty"] = bool(d.get("penaltyKick")) or "penalty" in ttxt
            extra["assist"] = ""
        elif d.get("redCard") or "red card" in ttxt:
            kind = "red"
            extra["second_yellow"] = "yellow" in ttxt
        elif d.get("yellowCard") or "yellow card" in ttxt:
            kind = "yellow"
        elif "substitution" in ttxt:
            kind = "sub"
            extra["names"] = [n for n in names if n]
        if not kind:
            continue
        key = f"espn|{ttxt}|{minute}|{player}|{team_id}"
        out.append({"key": key, "kind": kind, "team": team, "player": player,
                    "minute": minute, **extra})
    return out


def fetch_match_events(match_id):
    """Raw FotMob event list for one match. Tries the JSON API first, then
    the match page's embedded __NEXT_DATA__."""
    try:
        data = _api_get_json("matchDetails", {"matchId": match_id})
        events = _dig(data, "content", "matchFacts", "events", "events")
        if isinstance(events, list):
            return events
    except Exception as e:
        log_once("matchdetails", f"matchDetails API failed ({e}); trying match page")
    r = requests.get(MATCH_PAGE_URL.format(id=match_id), headers=HTML_HEADERS,
                     timeout=15, allow_redirects=True)
    r.raise_for_status()
    data = _next_data(r.text)
    events = _dig(data, "props", "pageProps", "content", "matchFacts", "events", "events")
    if not isinstance(events, list):
        raise ValueError("No events in match page")
    return events


# --------------------------------------------------------------------------
# Events -> status text
# --------------------------------------------------------------------------

def _clean_assist(value):
    s = str(value or "").strip()
    s = re.sub(r"^\s*assist(ed by)?\s*[:\-]?\s*", "", s, flags=re.I)
    return s.strip()


def normalize_events(raw, home, away):
    """FotMob event dicts -> small, uniform dicts (goal/yellow/red/sub)."""
    out = []
    for ev in raw or []:
        if not isinstance(ev, dict):
            continue
        etype = str(ev.get("type") or "").lower()
        team = home if ev.get("isHome") else away
        player = (ev.get("nameStr") or _dig(ev, "player", "name")
                  or ev.get("fullName") or ev.get("playerName") or "Unknown")

        t = ev.get("timeStr") if ev.get("timeStr") not in (None, "") else ev.get("time")
        over = ev.get("overloadTime")
        if t in (None, ""):
            minute = ""
        elif over and "+" not in str(t):
            minute = f"{t}+{over}'"
        else:
            minute = f"{str(t).rstrip(chr(39))}'"

        kind, extra = None, {}
        if etype == "goal":
            kind = "goal"
            desc = str(ev.get("goalDescription") or "").lower()
            extra["own_goal"] = bool(ev.get("ownGoal")) or "own" in desc
            extra["penalty"] = "pen" in desc
            extra["assist"] = _clean_assist(ev.get("assistStr") or ev.get("assistPlayerName"))
        elif etype == "card":
            card = str(ev.get("card") or ev.get("cardType") or "").lower()
            if "red" in card:
                kind = "red"
                extra["second_yellow"] = "yellow" in card or "second" in card
            elif "yellow" in card:
                kind = "yellow"
        elif etype in ("substitution", "sub"):
            kind = "sub"
            swap = ev.get("swap") or []
            extra["names"] = [str(s.get("name")) for s in swap
                              if isinstance(s, dict) and s.get("name")]
        if not kind:
            continue

        key = "|".join(str(x) for x in (
            ev.get("eventId") or "", etype, ev.get("time"), over,
            ev.get("playerId") or player, ev.get("card"), ev.get("newScore"),
        ))
        out.append({"key": key, "kind": kind, "team": team, "player": str(player),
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
    ids = set()
    for k in ("id", "primaryId", "parentLeagueId"):
        v = league.get(k)
        if v is not None:
            try:
                ids.add(int(v))
            except (TypeError, ValueError):
                pass
    return ids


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
    status = m.get("status") or {}
    s = status.get("scoreStr")
    if s:
        return s.replace(" - ", "-").strip()
    h = (m.get("home") or {}).get("score")
    a = (m.get("away") or {}).get("score")
    if h is not None and a is not None:
        return f"{h}-{a}"
    return "0-0"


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
    if m.get("_url"):
        return m["_url"]
    page = m.get("pageUrl")
    if not page:
        mid = m.get("id")
        return f"{FOTMOB}/match/{mid}" if mid else FOTMOB
    if page.startswith("http"):
        return page
    return FOTMOB + page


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
        score_line = f"{home} {_score(m)} {away} (FT)"
    else:
        score_line = f"{home} vs {away} ({_kickoff_local(m)})"

    if highlight and phase == "live":
        details, state = highlight, score_line
        tray_text = f"{highlight}  |  {score_line}"
    else:
        details, state = score_line, league_name
        tray_text = score_line

    lid = league.get("primaryId") or league.get("id")
    match_url = _match_url(m)

    custom = (cfg.get("watch_url") or "").strip()
    if custom:
        watch = custom
    elif m.get("pageUrl"):
        watch = match_url.split("#")[0] + "#tv"
    else:
        q = urllib.parse.quote_plus(f"{home} vs {away} live")
        watch = f"https://www.google.com/search?q={q}"

    return {
        "details": details[:128],
        "state": state[:128],
        "large_image": LOGO_URL.format(id=lid) if lid else league.get("_logo"),
        "large_text": league_name[:128],
        "match_url": match_url,
        "watch_url": watch,
        "phase": phase,
        "source": m.get("_source", "fotmob"),
        "tray_text": tray_text,
    }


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

    # -- Discord helpers ---------------------------------------------------
    def _valid_client_id(self, cid):
        return bool(cid) and cid != PLACEHOLDER_CLIENT_ID and str(cid).isdigit()

    def _connect(self, cid):
        if self.rpc and self.connected_id == cid:
            return True
        self._disconnect()
        try:
            self.rpc = Presence(str(cid))
            self.rpc.connect()
            self.connected_id = cid
            self.last_payload = None
            log("Connected to Discord")
            return True
        except Exception as e:
            log(f"Discord connect failed: {e}")
            self.rpc = None
            self.connected_id = None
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
            "buttons": [
                {"label": "View on ESPN" if view.get("source") == "espn" else "View on FotMob",
                 "url": view["match_url"][:512]},
                {"label": "Where to Watch", "url": view["watch_url"][:512]},
            ],
        }
        if view["large_image"]:
            payload["large_image"] = view["large_image"]
        self._send(payload)

    def _update_idle(self, league_id):
        """Shown when there is no match to display."""
        team = (self.cfg.get("team_filter") or "").strip()
        if team:
            state = f"Following {team}"
        else:
            state = LEAGUE_NAMES.get(league_id, "FotMob")
        payload = {
            "details": "Looking for a match...",
            "state": state[:128],
            "large_text": state[:128],
            "buttons": [{"label": "Open FotMob", "url": FOTMOB}],
        }
        if league_id:
            payload["large_image"] = LOGO_URL.format(id=league_id)
        self._send(payload)

    def _send(self, payload):
        if ActivityType is not None:
            payload["activity_type"] = ActivityType.WATCHING

        key = json.dumps({k: v for k, v in payload.items() if k != "activity_type"}, sort_keys=True)
        if key == self.last_payload:
            return
        try:
            self.rpc.update(**payload)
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
        home = (m.get("home") or {}).get("name", "Home")
        away = (m.get("away") or {}).get("name", "Away")
        try:
            if m.get("_source") == "espn":
                events = normalize_espn_events(m, home, away)
            else:
                events = normalize_events(fetch_match_events(mid), home, away)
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

    # -- main loop ---------------------------------------------------------
    def run(self):
        while not self.state.stop_event.is_set():
            try:
                self._cycle()
            except Exception:
                log("Worker cycle error:\n" + traceback.format_exc())
                self.state.set_status("Error - see fotmob_rpc.log")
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

        try:
            league_id = parse_league_id(self.cfg.get("league_id"))
        except ValueError:
            league_id = None
        try:
            match_id = parse_match_id(self.cfg.get("match_id"))
        except ValueError:
            match_id = None

        try:
            leagues = fetch_leagues(
                include_tomorrow=match_id is not None,
                league_id=league_id,
                espn_slug=self.cfg.get("espn_league"),
                source=self.cfg.get("data_source"),
            )
        except Exception as e:
            log_once("fetch", f"Fetch failed: {e}")
            self.state.set_status("Can't reach FotMob - see fotmob_rpc.log")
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
                self.state.set_status("Discord not running - looking for a match...")
                return
            self.state.set_status("Looking for a match...")
            self._update_idle(league_id)
            return

        self._check_events(match)
        highlight = self._active_highlight() if match_phase(match) == "live" else None
        view = build_view(match, league, self.cfg, highlight)

        label = view["tray_text"]
        if match.get("_source") == "espn":
            label += "  (via ESPN)"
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
            self.state.set_status("Discord not running - " + view["tray_text"],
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
        self.match_var = None

    def open(self):
        self.requests.put("open")

    def open_picker(self):
        self.requests.put("picker")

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
        win.title("FotMob Discord RPC - Settings")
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
            ("League ID (blank = all)", "league_id"),
            ("Team filter", "team_filter"),
            ("Match ID or FotMob URL (blank = auto)", "match_id"),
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

        hint = ("League IDs: 47 Premier League, 87 LaLiga, 55 Serie A, 54 Bundesliga,\n"
                "53 Ligue 1, 130 MLS, 230 Liga MX, 42 Champions League")
        ttk.Label(frm, text=hint, foreground="#777").grid(
            row=r, column=0, columnspan=3, sticky="w", pady=(8, 8))
        r += 1

        def save():
            try:
                league = parse_league_id(vars_["league_id"].get())
            except ValueError:
                messagebox.showerror("Invalid value", "League ID must be a number or blank.", parent=win)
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

    # -- match picker ------------------------------------------------------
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
        win.geometry("760x470")
        win.attributes("-topmost", True)

        data = {"leagues": []}
        search = tk.StringVar()
        limit = tk.BooleanVar(value=False)
        info = tk.StringVar(value="Loading matches...")

        top = ttk.Frame(win, padding=(10, 10, 10, 4))
        top.pack(fill="x")
        ttk.Label(top, text="Search:").pack(side="left")
        ttk.Entry(top, textvariable=search, width=26).pack(side="left", padx=6)
        ttk.Checkbutton(top, text="Only my league/team filter", variable=limit,
                        command=lambda: refill()).pack(side="left", padx=6)
        ttk.Button(top, text="Reload", command=lambda: load()).pack(side="right")
        ttk.Label(win, textvariable=info, foreground="#555").pack(anchor="w", padx=10)

        mid_frame = ttk.Frame(win, padding=(10, 4))
        mid_frame.pack(fill="both", expand=True)
        cols = ("time", "match", "league", "status")
        tree = ttk.Treeview(mid_frame, columns=cols, show="headings", selectmode="browse")
        for col, text, width in (("time", "Kick-off", 90), ("match", "Match", 260),
                                 ("league", "Competition", 200), ("status", "Status", 140)):
            tree.heading(col, text=text)
            tree.column(col, width=width, anchor="w")
        sb = ttk.Scrollbar(mid_frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        def refill(*_):
            tree.delete(*tree.get_children())
            needle = search.get().strip().lower()
            lid, tf = None, ""
            if limit.get():
                try:
                    lid = parse_league_id(self.cfg.get("league_id"))
                except ValueError:
                    lid = None
                tf = (self.cfg.get("team_filter") or "").strip().lower()
            rows, seen = [], set()
            order = {"live": 0, "upcoming": 1, "finished": 2}
            for league in data["leagues"]:
                if lid is not None and lid not in _league_ids(league):
                    continue
                lname = league.get("name") or "Football"
                for m in league.get("matches", []) or []:
                    status = m.get("status") or {}
                    mid = m.get("id")
                    if status.get("cancelled") or mid is None or mid in seen:
                        continue
                    home = (m.get("home") or {}).get("name", "")
                    away = (m.get("away") or {}).get("name", "")
                    if tf and tf not in home.lower() and tf not in away.lower():
                        continue
                    if needle and needle not in f"{home} {away} {lname}".lower():
                        continue
                    phase = match_phase(m)
                    if phase == "live":
                        st = f"LIVE {_score(m)} {_live_time(m)}"
                    elif phase == "finished":
                        st = f"FT {_score(m)}"
                    else:
                        st = "Upcoming"
                    seen.add(mid)
                    rows.append((order[phase], str(status.get("utcTime") or ""), mid,
                                 _kickoff_local(m), f"{home} vs {away}", lname, st))
            rows.sort(key=lambda x: (x[0], x[1]))
            current = self.cfg.get("match_id")
            for _, _, mid, tlabel, name, lname, st in rows:
                tree.insert("", "end", iid=str(mid), values=(tlabel, name, lname, st))
                if current is not None and str(current) == str(mid):
                    tree.selection_set(str(mid))
                    tree.see(str(mid))
            cur = "automatic" if current is None else f"match {current}"
            info.set(f"{len(rows)} matches (today + tomorrow). Currently tracking: {cur}")

        def load():
            info.set("Loading matches...")

            def work():
                try:
                    self.picker_q.put(("ok", fetch_leagues(
                        include_tomorrow=True,
                        espn_slug=self.cfg.get("espn_league"),
                        source=self.cfg.get("data_source"))))
                except Exception as e:
                    self.picker_q.put(("err", str(e)))
            threading.Thread(target=work, daemon=True).start()

        def poll():
            if not win.winfo_exists():
                return
            try:
                while True:
                    kind, payload = self.picker_q.get_nowait()
                    if kind == "ok":
                        data["leagues"] = payload
                        refill()
                    else:
                        info.set(f"Could not load matches: {payload}")
            except queue.Empty:
                pass
            win.after(200, poll)

        def use_selected(*_):
            sel = tree.selection()
            if not sel:
                return
            self.cfg.update(match_id=int(sel[0]))
            self.state.refresh_event.set()
            self._sync_match_var()
            win.destroy()

        def use_auto():
            self.cfg.update(match_id=None)
            self.state.refresh_event.set()
            self._sync_match_var()
            win.destroy()

        search.trace_add("write", refill)
        tree.bind("<Double-1>", use_selected)

        btns = ttk.Frame(win, padding=(10, 4, 10, 10))
        btns.pack(fill="x")
        ttk.Button(btns, text="Close", command=win.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="Track selected match", command=use_selected).pack(side="right")
        ttk.Button(btns, text="Use automatic match", command=use_auto).pack(side="left")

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

    def on_auto(icon, item):
        cfg.update(match_id=None)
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
        MenuItem("Open Match on FotMob", on_open_match,
                 enabled=lambda item: bool(state.match_url)),
        MenuItem("Find Where to Watch", on_watch,
                 enabled=lambda item: bool(state.watch_url)),
        Menu.SEPARATOR,
        MenuItem("Pick Match...", on_pick),
        MenuItem("Use Automatic Match", on_auto,
                 enabled=lambda item: cfg.get("match_id") is not None),
        MenuItem("Event Alerts (goals/cards)", on_toggle_events,
                 checked=lambda item: bool(cfg.get("event_alerts"))),
        Menu.SEPARATOR,
        MenuItem("Toggle Rich Presence", on_toggle,
                 checked=lambda item: bool(cfg.get("rpc_enabled"))),
        MenuItem("Settings...", on_settings),
        Menu.SEPARATOR,
        MenuItem("Quit", on_quit),
    )

    icon = pystray.Icon("fotmob_rpc", make_icon(), "FotMob Discord RPC", menu)

    # Refresh the tray tooltip/menu text whenever status changes.
    def ticker():
        last = None
        while not state.stop_event.is_set():
            current = state.status_text
            if current != last:
                last = current
                try:
                    icon.title = ("FotMob RPC: " + current)[:127]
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
