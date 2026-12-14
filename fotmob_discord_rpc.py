#!/usr/bin/env python3
"""
fotmob_discord_rpc.py
=====================
Shows live soccer scores and league logos from FotMob as a Discord Rich
Presence ("Watching ...") with a Windows system-tray icon and two buttons.

Install:
    pip install requests pypresence pystray pillow

Build a standalone exe:
    pyinstaller --noconsole --onefile fotmob_discord_rpc.py

Setup:
    1. Create an application at https://discord.com/developers/applications
       and copy its Application ID.
    2. Run the app, right-click the tray icon -> Settings..., paste the
       Application ID into "Client ID" and save.

Common FotMob league IDs (league_id in config.json; leave blank / null = all):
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
MIN_REFRESH = 15  # Discord RPC rate limit is roughly one update per 15s

FOTMOB = "https://www.fotmob.com"
API_URL = FOTMOB + "/api/matches?date={date}&timezone=UTC&ccode3=USA"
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

DEFAULT_CONFIG = {
    "client_id": "1581864915734364353",
    "league_id": 47,          # None = all leagues
    "team_filter": "",
    "watch_url": "",
    "refresh_seconds": 20,
    "rpc_enabled": True,
}


def log(msg):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
    except Exception:
        pass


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


# --------------------------------------------------------------------------
# FotMob fetching
# --------------------------------------------------------------------------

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


def fetch_leagues_api(date_str):
    r = requests.get(API_URL.format(date=date_str), headers=HEADERS, timeout=10)
    r.raise_for_status()
    leagues = r.json().get("leagues")
    if not isinstance(leagues, list):
        raise ValueError("No 'leagues' list in API response")
    return leagues


def fetch_leagues_html():
    r = requests.get(FOTMOB + "/", headers={**HEADERS, "Accept": "text/html"}, timeout=15)
    r.raise_for_status()
    m = re.search(
        r'<script id="__NEXT_DATA__" type="application/json"[^>]*>(.*?)</script>',
        r.text,
        re.S,
    )
    if not m:
        raise ValueError("__NEXT_DATA__ not found")
    data = json.loads(m.group(1))
    page_props = (data.get("props") or {}).get("pageProps") or {}
    leagues = _find_leagues(page_props.get("fallback")) or _find_leagues(page_props)
    if not leagues:
        raise ValueError("No leagues in __NEXT_DATA__")
    return leagues


def fetch_leagues():
    """Today's matches (UTC). Also yesterday shortly after UTC midnight so
    matches that straddle midnight are still found."""
    now = dt.datetime.now(dt.timezone.utc)
    dates = [now.strftime("%Y%m%d")]
    if now.hour < 5:
        dates.append((now - dt.timedelta(days=1)).strftime("%Y%m%d"))
    leagues = []
    try:
        for d in dates:
            leagues.extend(fetch_leagues_api(d))
        return leagues
    except Exception as e:
        log(f"Primary API failed ({e}); trying HTML fallback")
    return fetch_leagues_html()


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


def select_match(leagues, league_id, team_filter):
    """Return (match, league) with priority live > upcoming > finished."""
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
        return live[0][1], live[0][2]
    if upcoming:
        upcoming.sort(key=lambda e: e[0])
        return upcoming[0][1], upcoming[0][2]
    if finished:
        finished.sort(key=lambda e: e[0], reverse=True)  # most recent first
        return finished[0][1], finished[0][2]
    return None, None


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
    page = m.get("pageUrl")
    if not page:
        mid = m.get("id")
        return f"{FOTMOB}/match/{mid}" if mid else FOTMOB
    if page.startswith("http"):
        return page
    return FOTMOB + page


def build_view(m, league, cfg):
    """Turn a match into everything the RPC and tray need."""
    home = (m.get("home") or {}).get("name", "Home")
    away = (m.get("away") or {}).get("name", "Away")
    status = m.get("status") or {}
    started = bool(status.get("started"))
    fin = bool(status.get("finished"))

    if started and not fin:
        details = f"{home} {_score(m)} {away} ({_live_time(m)})"
        phase = "live"
    elif fin:
        details = f"{home} {_score(m)} {away} (FT)"
        phase = "finished"
    else:
        details = f"{home} vs {away} ({_kickoff_local(m)})"
        phase = "upcoming"

    league_name = league.get("name") or "Football"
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
        "state": league_name[:128],
        "large_image": LOGO_URL.format(id=lid) if lid else None,
        "large_text": league_name[:128],
        "match_url": match_url,
        "watch_url": watch,
        "phase": phase,
        "tray_text": details,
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
                {"label": "View on FotMob", "url": view["match_url"][:512]},
                {"label": "Where to Watch", "url": view["watch_url"][:512]},
            ],
        }
        if view["large_image"]:
            payload["large_image"] = view["large_image"]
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
            leagues = fetch_leagues()
        except Exception as e:
            log(f"Fetch failed: {e}")
            self.state.set_status("Can't reach FotMob")
            return

        match, league = select_match(leagues, league_id, self.cfg.get("team_filter"))
        if not match:
            self.state.set_status("No matches found")
            self._clear()
            return

        view = build_view(match, league, self.cfg)
        label = view["tray_text"] if enabled else f"Paused - {view['tray_text']}"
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
# Settings window (runs in one dedicated Tk thread)
# --------------------------------------------------------------------------

class SettingsUI(threading.Thread):
    def __init__(self, state):
        super().__init__(daemon=True, name="tk-ui")
        self.state = state
        self.cfg = state.cfg
        self.requests = queue.Queue()
        self.root = None
        self.window = None

    def open(self):
        self.requests.put("open")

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
        except queue.Empty:
            pass
        self.root.after(150, self._poll)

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

        status_var = tk.StringVar(value=self.state.status_text)
        ttk.Label(frm, textvariable=status_var, foreground="#555",
                  wraplength=360).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))

        fields = [
            ("Client ID", "client_id", cfg.get("client_id", "")),
            ("League ID (blank = all)", "league_id",
             "" if cfg.get("league_id") is None else cfg.get("league_id")),
            ("Team filter", "team_filter", cfg.get("team_filter", "")),
            ("Custom watch URL", "watch_url", cfg.get("watch_url", "")),
            ("Refresh (seconds, min 15)", "refresh_seconds", cfg.get("refresh_seconds", 20)),
        ]
        vars_ = {}
        for i, (label, key, val) in enumerate(fields, start=1):
            ttk.Label(frm, text=label).grid(row=i, column=0, sticky="w", pady=3, padx=(0, 10))
            v = tk.StringVar(value=str(val))
            ttk.Entry(frm, textvariable=v, width=38).grid(row=i, column=1, pady=3)
            vars_[key] = v

        hint = ("League IDs: 47 Premier League, 87 LaLiga, 55 Serie A, 54 Bundesliga,\n"
                "53 Ligue 1, 130 MLS, 230 Liga MX, 42 Champions League")
        ttk.Label(frm, text=hint, foreground="#777").grid(
            row=len(fields) + 1, column=0, columnspan=2, sticky="w", pady=(6, 8))

        def save():
            try:
                league = parse_league_id(vars_["league_id"].get())
            except ValueError:
                messagebox.showerror("Invalid value", "League ID must be a number or blank.", parent=win)
                return
            try:
                refresh = max(MIN_REFRESH, int(vars_["refresh_seconds"].get().strip()))
            except ValueError:
                messagebox.showerror("Invalid value", "Refresh must be a whole number of seconds.", parent=win)
                return
            self.cfg.update(
                client_id=vars_["client_id"].get().strip() or PLACEHOLDER_CLIENT_ID,
                league_id=league,
                team_filter=vars_["team_filter"].get().strip(),
                watch_url=vars_["watch_url"].get().strip(),
                refresh_seconds=refresh,
            )
            self.state.refresh_event.set()
            win.destroy()

        btns = ttk.Frame(frm)
        btns.grid(row=len(fields) + 2, column=0, columnspan=2, sticky="e")
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="Save", command=save).pack(side="right")

        win.protocol("WM_DELETE_WINDOW", win.destroy)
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

    def on_toggle(icon, item):
        cfg.update(rpc_enabled=not cfg.get("rpc_enabled"))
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

    # First run with the placeholder client ID: open Settings automatically.
    if str(cfg.get("client_id")) == PLACEHOLDER_CLIENT_ID:
        ui.open()

    icon.run()  # blocks until Quit


if __name__ == "__main__":
    main()
