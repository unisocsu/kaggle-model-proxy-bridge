# Kaggle Bridge for OpenCode

A local, OpenAI-compatible bridge that lets [OpenCode](https://opencode.ai) (and any
agent that speaks the OpenAI API) use the models behind **Kaggle Model Proxy** —
instead of the Kaggle web UI.

You run one small background daemon; OpenCode talks to `http://127.0.0.1:8766/v1`
with any API key and the bridge forwards requests to Kaggle with your real proxy key.

```
OpenCode  ──HTTP──▶  kaggle_bridge.py (127.0.0.1:8766/v1)  ──▶  Kaggle Model Proxy
                            ▲
                       bridge_daemon.py  (autostart, keeps keys fresh, refreshes models)
```

## What it does

- **Mints and rotates proxy keys.** `kaggle benchmarks init -y` is re-run ~3 minutes
  before `MODEL_PROXY_EXPIRY_TIME`, and once more on a 401/403 from the upstream.
- **Registers the provider in OpenCode.** `setup_agent.py` probes every model the
  token can call and writes the working ones to `providers.kaggle` in
  `~/.config/opencode/opencode.json`, with a timestamped backup of the old file.
- **Streams and preserves tools.** SSE chunks are forwarded as-is and `tools`,
  `tool_choice`, `parallel_tool_calls` are passed through, so agents keep function
  calling.
- **Reports quota.** `GET /quota` (or `quota_tool.py`, or `/kaggle-quota` inside
  OpenCode) returns the remaining daily and monthly Model Proxy budget.
- **Survives reboots.** `bridge_daemon.py` restarts the bridge if it dies, refreshes
  the OpenCode model list every 6 hours, and is single-instance guarded by a named
  mutex (`Local\KaggleBridgeDaemon`).
- **Installs itself.** `KaggleBridgeSetup.exe` asks for a Kaggle token, installs the
  Python venv, writes the provider config, and registers a Windows scheduled task
  (`KaggleBridge`, at logon) so nothing has to be started by hand.

## Requirements

- Windows 10/11
- Python 3.10+ (`py -3` or `python`)
- Internet access (package install, Kaggle token minting, inference)

## Quick start (installer)

1. Build or download `KaggleBridgeSetup.exe`.
2. Run it, paste a Kaggle API token from
   [kaggle.com/settings/api](https://www.kaggle.com/settings/api).
3. Open OpenCode, run `/models`, pick a `kaggle/...` model.
4. Type `/kaggle-quota` inside OpenCode to see the remaining budget.

The installer creates:

```
%LOCALAPPDATA%\KaggleBridge\        app + .venv + logs
~/.config/opencode/opencode.json    providers.kaggle entry (merged, backed up)
~/.config/opencode/commands/        kaggle-quota.md
```

Start Menu: **Restart Kaggle Bridge**, **Kaggle Quota**, **Uninstall Kaggle Bridge**.

## Manual run (no installer)

```powershell
py -3 -m venv .venv
.\.venv\Scripts\pip install -r requirements-bridge.txt

# one-time: save the token and mint proxy keys
$env:KAGGLE_API_TOKEN = "KGAT_..."
.\.venv\Scripts\python -m kaggle benchmarks init -y

# register the provider in OpenCode
.\.venv\Scripts\python setup_agent.py

# run the bridge (or bridge_daemon.py to keep it alive)
.\.venv\Scripts\python kaggle_bridge.py
```

Environment variables the bridge understands:

| Variable | Meaning | Default |
| --- | --- | --- |
| `KAGGLE_BRIDGE_PORT` | Local port | `8766` |
| `KAGGLE_BRIDGE_URL` | Base URL written into OpenCode | `http://127.0.0.1:8766/v1` |
| `KAGGLE_BRIDGE_KEY` | Any value; the bridge ignores it | `local` |
| `MODEL_PROXY_URL`, `MODEL_PROXY_API_KEY` | Filled by `kaggle benchmarks init -y` in `.env` | — |

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | `{ok, models, count, expiry}` |
| GET | `/quota` | daily/monthly quota balances (cached 60 s) |
| GET | `/v1/models` | OpenAI-style model list |
| POST | `/v1/chat/completions` | chat completions, streaming or not |

## Quota

```powershell
.\.venv\Scripts\python quota_tool.py          # human readable
.\.venv\Scripts\python quota_tool.py --json   # machine readable
```

Readings come from Kaggle's own `kaggle benchmarks quota` call with your token, so
checking the quota does not consume any. Calling `/kaggle-quota` *inside* OpenCode
does submit the output as a prompt, so that one path costs a tiny completion — the
Start Menu shortcut and `GET /quota` are free.

## Building the installer

```powershell
powershell -ExecutionPolicy Bypass -File .\build_bridge_installer.ps1
# -> dist\KaggleBridgeSetup.exe
```

Internal checks:

```powershell
python .\installer\setup_bridge.py --selftest "$env:TEMP\kb_selftest"
.\dist\KaggleBridgeSetup.exe --selftest "$env:TEMP\kb_exe_selftest"
```

## Troubleshooting

- Bridge log: `<install>\logs\bridge.log`
- Daemon log: `<install>\logs\bridge-daemon.log`
- Health: <http://127.0.0.1:8766/health>
- Restart: `Restart Kaggle Bridge` in the Start Menu
- Uninstall: `Uninstall Kaggle Bridge` in the Start Menu

If OpenCode was already open when the install finished, restart it so it picks up
`KAGGLE_BRIDGE_KEY`.

## Why a logon task and not "when OpenCode starts"

Windows Task Scheduler cannot reliably trigger on an arbitrary process start —
the OpenCode CLI often runs inside `node.exe`, and process-creation auditing is
invasive. The bridge therefore starts at logon, stays idle in the background, and
is already listening by the time OpenCode opens.

## Layout

| File | Role |
| --- | --- |
| `kaggle_bridge.py` | HTTP server, key rotation, SSE passthrough, `/quota` |
| `proxy_client.py` | thin OpenAI client for the Kaggle proxy |
| `bridge_daemon.py` | supervisor: restart bridge, refresh models, single instance |
| `setup_agent.py` | probe models, merge `providers.kaggle` into OpenCode config |
| `quota_tool.py` | daily/monthly quota report |
| `auto_update_models.py` | refresh the model list periodically |
| `netfix.py`, `sitecustomize.py` | TLS fix for SSL-inspecting networks |
| `installer/setup_bridge.py` | Tk installer wizard |
| `build_bridge_installer.ps1` | PyInstaller build |
