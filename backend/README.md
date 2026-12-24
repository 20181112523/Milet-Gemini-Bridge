# Local Assistant (`backend/`)

## Installation

For one-click installation (provisions an isolated Python 3.11+ environment, downloads `cloudflared`, and pre-registers the browser Native Messaging host):

- **Windows (PowerShell)**: `irm https://raw.githubusercontent.com/20181112523/Milet-Gemini-Bridge/main/scripts/bootstrap.ps1 | iex` (set `$env:GEMINI_BRIDGE_WEB = '1'` to include the optional Web Preview plugin).
- **Linux / macOS**: `curl -fsSL https://raw.githubusercontent.com/20181112523/Milet-Gemini-Bridge/main/scripts/bootstrap.sh | bash` (append `-s -- --web --godot` for optional plugins).

For manual installation from a repository checkout (requires Python 3.11+):

- **Linux / macOS**:
  ```bash
  bash scripts/install.sh              # core CLI + Native Host
  bash scripts/install.sh --web        # + optional headless web preview plugin
  bash scripts/install.sh --godot      # + optional Godot plugin (combinable with --web)
  ```
- **Windows (built-in `powershell` or `pwsh`)**:
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1 -Desktop -Shortcut
  powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1 -Web -Desktop -Shortcut
  ```

Both install scripts automatically register **Firefox** (`gemini-bridge@geminibridge.local`) and the fixed default **Chromium** Extension ID (`emacdnjklablpggjeffmmnmjpfdjieal` from `extension/manifest.chromium.json`)—no manual `--chrome-id` copying is needed unless you removed/customized the manifest key or want to register extra extension IDs (`--chrome-id <ID>` / `-ChromeId <ID>`, repeatable).

## Managing Projects

While the service is running, you can add or remove workspace directories live from the browser extension or Desktop Companion UI (via Native Messaging `projects.add` / `projects.remove` and native folder picker `projects.pick`) without restarting.

From the CLI (CLI edits take the instance lock, so run them when the service is stopped):

- `gemini-bridge add /path/to/project [--name ID] [--default] [--replace] [--tasks-file /path/to/tasks.json]`
- `gemini-bridge projects` — print registered projects as JSON
- `gemini-bridge remove PROJECT_ID` — unregister a project (does not delete files on disk)

Example `tasks.json` for owner-chosen preset commands:

```json
{"test":{"argv":["python3","-m","unittest"],"timeout":120}}
```

## Service Modes & CLI Commands

Choose one service start mode:

- **`gemini-bridge tunnel`** — starts the loopback MCP service together with a public HTTPS tunnel:
  - Temporary URLs use Cloudflare Quick Tunnel. Install `cloudflared` before starting. Both `--tunnel-provider auto` and `--tunnel-provider cloudflare` use Cloudflare only.
  - For [Tailscale Funnel](https://tailscale.com/docs/features/tailscale-funnel), sign in to the Tailscale client and run `gemini-bridge tunnel --tunnel-provider tailscale`. The same flag works with `app`. On a headless system, finish `tailscale up` yourself first. Open the official authorization link if prompted. The CLI must support foreground Funnel and JSON Serve status. Bridge checks for existing routes on Tailscale HTTPS port 443 and leaves them intact. To keep using your own existing Funnel, use `serve --origin` instead.
  - The environment variable `GEMINI_BRIDGE_TUNNEL_PROVIDER` also accepts `tailscale`. Cloudflare credentials and cooldowns are ignored while Funnel is selected. Stopping Bridge ends its foreground Funnel session. The device stays signed in to Tailscale.
  - Use a permanent custom domain via Cloudflare Named Tunnel with `--tunnel-token <TOKEN> --origin https://your-domain.example` (or env vars `GEMINI_BRIDGE_TUNNEL_TOKEN` and `GEMINI_BRIDGE_ORIGIN`; see [docs/CLOUDFLARE_NAMED_TUNNEL.md](../docs/CLOUDFLARE_NAMED_TUNNEL.md)).
  - Use the printed endpoint ending in `/mcp` (or `/mcp/<secret>` with `--auth secret-url`) when linking Gemini.
- **`gemini-bridge serve`** — runs the loopback MCP server (default `127.0.0.1:47645`). For your own HTTPS reverse proxy or Tailscale Funnel, pass `--origin https://your-domain.example`; TLS and the configured OAuth origin must match the URL clients see.
- **`gemini-bridge app`** — launches the all-in-one standalone Desktop Companion (Windows) together with the managed `tunnel` or `serve` service and system tray. Supports `--mode tunnel|serve`, `--auth oauth|secret-url`, `--tunnel-token`, `--origin`, `--port`, `--approval-wait`, `--no-autostart`, `--no-tray`, and `--start-hidden`.
- **`gemini-bridge desktop`** — launches the standalone Desktop Companion UI attached to an existing service (`--no-tray`, `--start-hidden`).

Common flags for `serve`, `tunnel`, and `app`:

- `--port PORT` (or `GEMINI_BRIDGE_PORT`): choose a specific loopback port (default `47645`; falls back to an ephemeral port if the default is busy and no explicit port was set).
- `--auth oauth|secret-url`: standard OAuth 2.1 (default) or 256-bit secret-URL mode for direct linking without external browser OAuth redirects.
- `--approval-wait SECONDS` (or `GEMINI_BRIDGE_APPROVAL_WAIT_SECONDS`): wait `0–45` seconds for a quick local approval decision before returning `status="pending"` in the same MCP round-trip.
- `--plugin NAME` (repeatable) / `--no-plugins`: control which installed optional plugins are loaded.
- `--enable-power`: enable the optional Linux `logind` power tools (60-second countdown).

Other CLI subcommands:

- `gemini-bridge approve CODE`: approve the OAuth pairing code shown in your browser, then return to the browser and continue; new connections have no project permissions until granted in the extension or Desktop Companion.
- `gemini-bridge reply [REPLY_ID] "message" [--from SENDER] [--state-dir DIR]`: send a completion or blocker receipt from a local command/script back to the originating Gemini chat (defaults to the `GEMINI_BRIDGE_REPLY_ID` environment variable inherited by `run_command` subprocesses).
- `gemini-bridge install-host [--chrome-id ID]`: re-register the user-level browser Native Messaging host manifests.
- `gemini-bridge init`: initialize the local state directory (`GEMINI_BRIDGE_STATE_DIR` overrides the OS default).

For plugin OS prerequisites, see [plugins/web/README.md](../plugins/web/README.md) and [plugins/godot/README.md](../plugins/godot/README.md).

## Testing & Verification

From the repository root, run the full verification suite (backend unit tests, frontend tests, dual extension builds, and ZIP validation):

```sh
python scripts/check.py
```

Or run backend unit tests directly:

```sh
python -m unittest discover -s backend/tests -v
```

Run the isolated end-to-end smoke regression with the same installed Python environment as the service:

```sh
python backend/tests/smoke.py core
python backend/tests/smoke.py disabled
python backend/tests/smoke.py godot
python backend/tests/smoke.py godot --record
```

The last two commands require the installed Godot plugin and Godot; recording additionally requires Linux Xvfb and capture dependencies.
