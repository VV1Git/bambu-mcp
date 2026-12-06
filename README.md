# bambu-mcp

An MCP server that lets Claude set up, edit and slice Bambu Studio projects for a Bambu Lab
P1S, and read the printer's live status. You keep using Bambu Studio and the printer normally.

> **Scope.** macOS only (it drives the Bambu Studio app and reads its config). Built and tested
> against a P1S; other Bambu printers may mostly work but aren't tested. It never modifies your
> source files, Bambu Studio's settings, or the printer beyond a print you explicitly confirm.
>
> **Not affiliated with, endorsed by, or supported by Bambu Lab.** "Bambu Lab", "Bambu Studio"
> and "P1S" are trademarks of their owner. This is an independent, unofficial tool that drives the
> publicly available Bambu Studio app; use it at your own risk.

## What it can do

| Area | Tools |
|---|---|
| Projects | `new_project`, `import_project`, `add_models`, `remove_object`, `rename_object`, `list_projects`, `project_summary`, `undo`, `export_project` |
| Layout | `move_object`, `rotate_object`, `scale_object`, `lay_flat`, `auto_orient` (all or chosen objects), `auto_arrange` |
| Settings | `list_presets`, `get_settings`, `set_settings` (whole plate), `set_object_settings` (per object, incl. AMS slot) |
| Supports | `paint_supports` (by overhang angle / height / region), `add_support_modifier` (enforcer/blocker box or cylinder), `remove_modifier` |
| Output | `render_preview`, `slice`, `sliced_thumbnail`, `open_in_bambu_studio`, `start_print` (preflight + explicit yes; tries Bambu's cloud MQTT broker with your account, then falls back to the printer's SD card) |
| Printer (read-only) | `discover_printers`, `printer_status` (state, progress, temps, AMS spools, errors), `printer_camera` |

## What it will not touch

- **Your model files and .3mf projects** are only read. Work happens on copies in `projects/`.
  `export_project` refuses to overwrite unless told to.
- **Bambu Studio's settings and presets** (`~/Library/Application Support/BambuStudio`) are only read.
  Slicing runs a separate headless Bambu Studio process; your open window is unaffected.
- **The printer**: status and camera are read-only. `start_print` is two-step: a preflight summary
  with a one-time code, then the actual start only after you say yes. It refuses while the printer is busy
  or in error, if the project changed since slicing, or if spool materials don't match. To actually start
  the print it tries Bambu's cloud MQTT broker using your own Bambu account — the same channel Bambu Handy
  uses, so Bambu Studio, cloud printing and Handy all keep working untouched. **Current P1S firmware rejects
  it** (HMS 0500-0500-0001-0007: print commands must be signed by Bambu's own client), so in practice the
  file is uploaded to the printer's SD card and you start it from the touchscreen, or from
  `open_in_bambu_studio` by pressing Print. Never stops, pauses or moves anything.
- **Your Bambu account password**: never collected, typed, or seen by Claude. One-time setup for the cloud
  route above: run `scripts/bambu_cloud_login.py` yourself, in your own terminal (never ask Claude to run
  it) — it logs into your account directly and saves only the resulting access token, to
  `.cache/cloud_auth.json` (mode 600). The login lasts as long as Bambu says (the script prints it, ~90 days per community docs, possibly ~24h); re-run the script when it expires.

- **Bambu Studio windows**: `open_in_bambu_studio` never starts a second Studio (Studio spawns a new app
  instance for every file it is asked to open while a project is loaded, which used to pile up windows). If
  Studio is running it loads the file through that window's own File > Open Project dialog, whatever tab you
  are on, reusing a file chooser left over from an earlier attempt. It reports `already_open` without touching
  anything when that project is already on screen, and confirms a load by the window title actually changing.
  If Studio is asking you something (e.g. save changes) it stops, names the prompt and leaves it for you —
  nothing is ever answered on your behalf. If the File menu won't accept the command it says what is in the
  way; if Studio can't be driven at all it reveals the file in Finder. Needs macOS Accessibility permission
  for the Claude app, and briefly brings Studio to the front.

- **Starting a print without Bambu Studio does not currently work** (settled 2026-12-05). P1S firmware only
  accepts print commands signed by Bambu's own client, and that signing key lives only inside the running
  Bambu Studio process. Both attempts to get around that — driving Studio's GUI, and an in-Studio signing
  add-on — were tried and dropped; their code is kept out of this repo (local `attic/` only), inert. The working flow is
  `slice` → `open_in_bambu_studio` → you press Print. There is no `try_direct_start` config flag.

## Setup

You need: macOS, [Bambu Studio](https://bambulab.com/en/download/studio) installed at
`/Applications/BambuStudio.app`, and [uv](https://docs.astral.sh/uv/) (`brew install uv`).

```bash
git clone <this-repo-url> bambu-mcp
cd bambu-mcp
uv sync                      # installs deps into .venv
cp config.json.example config.json
```

Then edit `config.json` (it is git-ignored, so your IP/serial/code never get committed):

- `printer.ip` — on the printer screen: Settings > Network (WLAN). Leave blank to auto-discover on the LAN.
- `printer.serial` — optional; read from Bambu Studio if blank.
- `printer.access_code` — Settings > Network on the printer screen. **Or** set
  `"use_bambu_studio_access_code": true` and leave this blank, to reuse the code Bambu Studio already
  saved on this Mac (it is read locally and never shown).
- `model_dir` — optional; the folder that bare model paths (ones you type without a leading `/`) resolve
  against. Defaults to `~/Documents/3d printing`. Can also be set with the `BAMBU_MODEL_DIR` env var.

Everything the server writes stays inside its own folder: `projects/` (your working copies and undo
history), `.cache/` (logs, camera frames, and — only if you set up the cloud route below — your account
token). All three are git-ignored.

## Register it with Claude

**Claude Code** (CLI):

```bash
claude mcp add bambu -- uv --directory /ABSOLUTE/PATH/TO/bambu-mcp run bambu-mcp
```

**Claude Desktop** — add to `~/Library/Application Support/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "bambu": {
      "command": "uv",
      "args": ["--directory", "/ABSOLUTE/PATH/TO/bambu-mcp", "run", "bambu-mcp"]
    }
  }
}
```

Restart Claude after adding it. Use the absolute path to wherever you cloned the repo.

## Optional: the cloud print route

`start_print` will try Bambu's cloud (the channel Bambu Handy uses) before falling back to the SD card.
To enable it, run the login **yourself** once — never ask Claude to run it:

```bash
uv run python scripts/bambu_cloud_login.py
```

Your email and password go straight to Bambu's login server and are never written to disk or seen by
Claude; only the resulting token is saved to `.cache/cloud_auth.json` (mode 600). This uses a
reverse-engineered, third-party description of Bambu's cloud API, not official docs, and may break if
Bambu changes their login flow. Current P1S firmware rejects the cloud *start* anyway (see above), so in
practice this just uploads the file and you press Print in Studio — the login is not required for normal use.

## Known limits

- Multi-plate projects: objects and plates are listed, but moves assume plate 1 coordinates.
- Support painting is whole-triangle (by rule), not freehand brush strokes.
- Object ids can change after auto-arrange/orient; refer to objects by name.
- Starting a print still ends with you pressing Print in Bambu Studio (firmware signing requirement).

## License

MIT — see [LICENSE](LICENSE).
