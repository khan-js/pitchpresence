# FotMob Discord RPC

Shows live soccer scores and league logos from [FotMob](https://www.fotmob.com) as a Discord Rich Presence ("Watching ..."), with a Windows system tray icon and two buttons: **View on FotMob** and **Where to Watch**.

## Features

- Live score, minute, kickoff time, or full-time result in your Discord status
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
| `watch_url` | `""` | Custom URL for the "Where to Watch" button. If blank, the FotMob match TV section (or a Google search) is used |
| `refresh_seconds` | `20` | Update interval (minimum 15 because of Discord's rate limit) |
| `rpc_enabled` | `true` | Toggle Rich Presence on/off |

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

- FotMob has no official public API. If it changes or blocks requests, the app falls back to parsing the website's embedded data, but it may still break.
- Errors are logged to `fotmob_rpc.log` next to the app.
- Not affiliated with FotMob or Discord.
