# Kaggle Bridge for OpenCode

🌐 **[English](#english)** | **[עברית](#עברית)**

<a id="english"></a>
## English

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
| `KAGGLE_BRIDGE_KEY` | Local bearer token clients must send; auth is off only when this is unset | `local` |
| `KAGGLE_BRIDGE_TLS_RELAX` | `auto` (relax only where Python 3.13+ strict X.509 breaks inspecting roots), `0` to keep stock TLS checks, `1` to force the fix | `auto` |
| `MODEL_PROXY_URL`, `MODEL_PROXY_API_KEY` | Filled by `kaggle benchmarks init -y` in `.env` | — |

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | `{ok, models, count, expiry}` |
| GET | `/quota` | daily/monthly quota balances (cached 60 s) |
| GET | `/v1/models` | OpenAI-style model list |
| POST | `/v1/chat/completions` | chat completions, streaming or not |

**Local-only access.** Requests carrying a non-local `Origin` are refused, and when
`KAGGLE_BRIDGE_KEY` is set every request must send it as `Authorization: Bearer ...`.
This stops any website you visit from spending your quota through the local bridge.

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
| `chat.py` | interactive multi-turn REPL behind `proxy_client.py --chat` |
| `bridge_daemon.py` | supervisor: restart bridge, refresh models, single instance |
| `setup_agent.py` | probe models, merge `providers.kaggle` into OpenCode config |
| `quota_tool.py` | daily/monthly quota report |
| `auto_update_models.py` | refresh the model list periodically |
| `netfix.py`, `sitecustomize.py` | TLS fix for SSL-inspecting networks |
| `installer/setup_bridge.py` | Tk installer wizard |
| `build_bridge_installer.ps1` | PyInstaller build |

---

<a id="עברית"></a>
## עברית

גשר מקומי, תואם-OpenAI, שמאפשר ל-[OpenCode](https://opencode.ai) (וכל סוכן שמדבר
בפרוטוקול OpenAI) להשתמש במודלים שמאחורי **Kaggle Model Proxy** — במקום ממשק
האתר של Kaggle.

מריצים דמון קטן ברקע; OpenCode פונה ל-`http://127.0.0.1:8766/v1` עם מפתח API
כלשהו, והגשר מעביר את הבקשות ל-Kaggle עם המפתח האמיתי שלכם.

```
OpenCode  ──HTTP──▶  kaggle_bridge.py (127.0.0.1:8766/v1)  ──▶  Kaggle Model Proxy
                            ▲
                       bridge_daemon.py  (הפעלה אוטומטית, רענון מפתחות ומודלים)
```

### מה זה עושה

- **מפיק ומחדש מפתחות Model Proxy.** `kaggle benchmarks init -y` רץ מחדש כ-3
  דקות לפני `MODEL_PROXY_EXPIRY_TIME`, ועוד פעם אם מתקבל 401/403 מהשרת.
- **רושם את ה-provider ב-OpenCode.** `setup_agent.py` בודק כל מודל שהטוקן
  מאפשר לקרוא לו, וכותב את אלו שעובדים ל-`providers.kaggle` בקובץ
  `~/.config/opencode/opencode.json` (עם גיבוי מתוייג-זמן לקובץ הקודם).
- **סטרימינג ותמיכה בכלים.** מקטעי SSE מועברים כמו שהם, ו-`tools`,
  `tool_choice`, `parallel_tool_calls` מועברים גם הם — כך שסוכנים שומרים על
  יכולת function calling.
- **דיווח מכסה.** `GET /quota` (או `quota_tool.py`, או `/kaggle-quota` בתוך
  OpenCode) מחזיר כמה נשאר מהמכסה היומית והחודשית.
- **שורד הפעלות מחדש.** `bridge_daemon.py` מפעיל מחדש את הגשר אם הוא נופל,
  מרענן את רשימת המודלים כל 6 שעות, ומוגן ע"י מוטקס בשם ייחודי
  (`Local\KaggleBridgeDaemon`) כדי שלא ירוץ פעמיים.
- **מתקין את עצמו.** `KaggleBridgeSetup.exe` מבקש טוקן Kaggle, מתקין את ה-venv
  של פייתון, כותב את הגדרות ה-provider, ורושם משימה מתוזמנת של Windows
  (`KaggleBridge`, בהתחברות) כדי שלא יהיה צורך להפעיל שום דבר ידנית.

### דרישות

- Windows 10/11
- Python 3.10+‏ (`py -3` או `python`)
- חיבור לאינטרנט (התקנת חבילות, הפקת טוקן Kaggle, הסקת מודלים)

### התחלה מהירה (עם המתקין)

1. מורידים או בונים את `KaggleBridgeSetup.exe`.
2. מריצים אותו, ומדביקים טוקן API של Kaggle מתוך
   [kaggle.com/settings/api](https://www.kaggle.com/settings/api).
3. פותחים את OpenCode, מריצים `/models`, בוחרים מודל `kaggle/...`.
4. מקלידים `/kaggle-quota` בתוך OpenCode כדי לראות כמה מכסה נשארה.

המתקין יוצר:

```
%LOCALAPPDATA%\KaggleBridge\        האפליקציה + .venv + לוגים
~/.config/opencode/opencode.json    רשומת providers.kaggle (ממוזגת, עם גיבוי)
~/.config/opencode/commands/        kaggle-quota.md
```

בתפריט Start: **Restart Kaggle Bridge**, **Kaggle Quota**, **Uninstall Kaggle Bridge**.

### הרצה ידנית (בלי מתקין)

```powershell
py -3 -m venv .venv
.\.venv\Scripts\pip install -r requirements-bridge.txt

# חד-פעמי: שמירת הטוקן והפקת מפתחות proxy
$env:KAGGLE_API_TOKEN = "KGAT_..."
.\.venv\Scripts\python -m kaggle benchmarks init -y

# רישום ה-provider ב-OpenCode
.\.venv\Scripts\python setup_agent.py

# הרצת הגשר (או bridge_daemon.py כדי שישאר חי)
.\.venv\Scripts\python kaggle_bridge.py
```

משתני סביבה שהגשר מכיר:

| משתנה | משמעות | ברירת מחדל |
| --- | --- | --- |
| `KAGGLE_BRIDGE_PORT` | הפורט המקומי | `8766` |
| `KAGGLE_BRIDGE_URL` | כתובת הבסיס שנכתבת ל-OpenCode | `http://127.0.0.1:8766/v1` |
| `KAGGLE_BRIDGE_KEY` | טוקן Bearer מקומי שהקליינטים חייבים לשלוח; האימות כבוי רק כשהוא ריק | `local` |
| `KAGGLE_BRIDGE_TLS_RELAX` | `auto` (הקלה רק כשה-X.509 המחמיר של Python 3.13+ שובר roots של סינון), `0` לשמירה על בדיקות TLS רגילות, `1` לכפיית התיקון | `auto` |
| `MODEL_PROXY_URL`, `MODEL_PROXY_API_KEY` | נכתבים ע"י `kaggle benchmarks init -y` לתוך `.env` | — |

### נקודות קצה (Endpoints)

| שיטה | נתיב | מטרה |
| --- | --- | --- |
| GET | `/health` | `{ok, models, count, expiry}` |
| GET | `/quota` | יתרות מכסה יומית/חודשית (מוזכרות ל-60 שנ') |
| GET | `/v1/models` | רשימת מודלים בפורמט OpenAI |
| POST | `/v1/chat/completions` | שיחה, עם או בלי סטרימינג |

**גישה מקומית בלבד.** בקשות עם `Origin` שאינו מקומי נדחות, וכש-`KAGGLE_BRIDGE_KEY`
מוגדר כל בקשה חייבת לשלוח אותו כ-`Authorization: Bearer ...`. זה מונע מאתרים
שתבקרו בהם לשרוף את המכסה דרך הגשר המקומי.

### מכסה

```powershell
.\.venv\Scripts\python quota_tool.py          # קריא לבני אדם
.\.venv\Scripts\python quota_tool.py --json   # פורמט JSON
```

הנתונים מגיעים ישירות מהקריאה `kaggle benchmarks quota` של Kaggle (עם הטוקן
שלכם), כך שבדיקת המכסה עצמה לא צורכת ממנה. קריאה ל-`/kaggle-quota` **בתוך**
OpenCode כן שולחת את הפלט כפרומפט למודל, ולכן צורכת קריאה קטנה — הקיצור
בתפריט Start וקריאת ה-HTTP חינמיים.

### בניית המתקין

```powershell
powershell -ExecutionPolicy Bypass -File .\build_bridge_installer.ps1
# -> dist\KaggleBridgeSetup.exe
```

בדיקות פנימיות:

```powershell
python .\installer\setup_bridge.py --selftest "$env:TEMP\kb_selftest"
.\dist\KaggleBridgeSetup.exe --selftest "$env:TEMP\kb_exe_selftest"
```

### פתרון תקלות

- לוג הגשר: `<install>\logs\bridge.log`
- לוג הדמון: `<install>\logs\bridge-daemon.log`
- בדיקת בריאות: <http://127.0.0.1:8766/health>
- הפעלה מחדש: קיצור הדרך `Restart Kaggle Bridge` בתפריט Start
- הסרה: קיצור הדרך `Uninstall Kaggle Bridge` בתפריט Start

אם OpenCode כבר היה פתוח כשההתקנה הסתיימה — יש להפעיל אותו מחדש כדי שיקרא את
`KAGGLE_BRIDGE_KEY`.

### למה טריגר "בהתחברות" ולא "כש-OpenCode נפתח"

Windows Task Scheduler לא יודע להפעיל משימה באופן אמין כשתהליך שרירותי עולה —
ה-CLI של OpenCode לרוב רץ בתוך `node.exe`, וניטור יצירת תהליכים הוא פולשני
מדי. לכן הגשר מופעל בהתחברות, נשאר רדום ברקע, וכבר מאזין עד שנפתח OpenCode.

### מבנה הפרויקט

| קובץ | תפקיד |
| --- | --- |
| `kaggle_bridge.py` | שרת HTTP, רוטציית מפתחות, העברת SSE, `/quota` |
| `proxy_client.py` | קליינט OpenAI דק כלפי ה-proxy של Kaggle |
| `chat.py` | REPL שיחה אינטראקטיבי מאחורי `proxy_client.py --chat` |
| `bridge_daemon.py` | מפקח: הפעלה מחדש של הגשר, רענון מודלים, מופע יחיד |
| `setup_agent.py` | בדיקת מודלים, מיזוג `providers.kaggle` לתוך OpenCode |
| `quota_tool.py` | דוח מכסה יומית/חודשית |
| `auto_update_models.py` | רענון תקופתי של רשימת המודלים |
| `netfix.py`, `sitecustomize.py` | תיקון TLS לרשתות עם בדיקת SSL |
| `installer/setup_bridge.py` | אשף ההתקנה (Tk) |
| `build_bridge_installer.ps1` | בניית ה-EXE עם PyInstaller |
