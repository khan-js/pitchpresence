# FotMob Discord RPC

Shows live soccer scores and league logos from [FotMob](https://www.fotmob.com) as a Discord Rich Presence ("Watching ..."), with a Windows system tray icon and two buttons: **View on FotMob** and **Where to Watch**.

## Features

- Live score, minute, kickoff time, or full-time result in your Discord status
- **Pin a specific match** (tray -> *Pick Match...*), or let the app choose automatically (live > upcoming > finished)
- **Live event alerts:** when a goal, yellow card or red card happens, your status switches to it (for example `Red card: Ramos (Real Madrid) 78'`) for a set time, with the score on the second line, then goes back to normal
- League logo as the large image
- Tray menu: open the match, find where to watch, pause/resume presence, settings, quit
- Filter by league and/or team
- Optional custom streaming URL for the "Where to Watch" button
- Single file, packages to a standalone `.exe`

## Quick start

1. Create a Discord application and copy its **Application ID** (see below).
2. Install and run:

   ```
   pip install -r requirements.txt
   python fotmob_discord_rpc.py
   ```

3. Settings opens on first run. Paste the Application ID into **Client ID** and save.

Discord must be running on the same computer. Your own profile won't show the buttons to you; other people will see them.

## Getting a Client ID

1. Go to <https://discord.com/developers/applications> and click **New Application**.
2. Name it. This name appears in your status as "Watching *name*", so something like `FotMob` or `Football` works well.
3. On **General Information**, copy the **Application ID**.
4. No images or extra setup are needed. The app uses FotMob's logo URLs directly.

## Configuration

Settings are stored in `config.json` next to the script or exe (created on first run).

| Key | Default | Description |
| --- | --- | --- |
| `client_id` | `YOUR_DISCORD_APPLICATION_ID` | Discord Application ID |
| `league_id` | `47` | FotMob league ID, or `null` for all leagues |
| `team_filter` | `""` | Only show matches whose team name contains this text |
| `match_id` | `null` | Pin one FotMob match by ID (or use *Pick Match...*). `null` = automatic. Pinned matches must be on today's or tomorrow's schedule (UTC) |
| `watch_url` | `""` | Custom URL for the "Where to Watch" button. If blank, the FotMob match TV section (or a Google search) is used |
| `refresh_seconds` | `20` | Update interval (minimum 15 because of Discord's rate limit) |
| `rpc_enabled` | `true` | Toggle Rich Presence on/off |
| `event_alerts` | `true` | Switch your status to goals/cards as they happen |
| `event_types` | `["goal","yellow","red"]` | Which events to show. Add `"sub"` for substitutions |
| `event_highlight_seconds` | `60` | How long an event stays on your status (minimum 15) |

### Picking a match

Right-click the tray icon -> **Pick Match...**, choose a game from today/tomorrow and click **Track selected match** (or double-click it). Choose **Use automatic match** to go back to auto-selection. You can also paste a match ID or a FotMob match URL into *Settings -> Match ID*. The ID is the number after `#` in a FotMob match link.

### Event alerts

Events are read from FotMob's match data every refresh cycle, so an event can take up to one refresh interval (20s by default) to appear. Events that already happened when the app starts are ignored; only new ones trigger a status change. Alerts only apply while the tracked match is live.

### Common league IDs

| ID | League |
| --- | --- |
| 47 | Premier League |
| 87 | LaLiga |
| 55 | Serie A |
| 54 | Bundesliga |
| 53 | Ligue 1 |
| 130 | MLS |
| 230 | Liga MX |
| 42 | UEFA Champions League |

## Build an executable

Locally:

```
pip install pyinstaller
pyinstaller --noconsole --onefile fotmob_discord_rpc.py
```

The exe is created in `dist/`. Or let GitHub build it: run the **Build Windows EXE** workflow from the Actions tab, or push a tag such as `v1.0.0` to publish the exe as a release.

## Notes

- Event alerts depend on FotMob's unofficial match data format, which can change without notice. If events stop appearing, check `fotmob_rpc.log`; the normal score display keeps working.
- FotMob has no official public API. If it changes or blocks requests, the app falls back to parsing the website's embedded data, but it may still break.
- Errors are logged to `fotmob_rpc.log` next to the app.
- Not affiliated with FotMob or Discord.
