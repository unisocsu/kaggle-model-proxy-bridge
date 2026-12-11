# Kaggle Bridge installer for OpenCode

מתקין EXE שמחבר את OpenCode למודלים של Kaggle דרך גשר מקומי, בלי להפעיל ידנית
את הגשר בכל פעם.

## מה הוא עושה

1. מעתיק את קבצי הגשר לתיקיית התקנה (`%LOCALAPPDATA%\KaggleBridge` כברירת מחדל).
2. יוצר `.venv` ומתקין `kaggle`, `openai`, `python-dotenv`.
3. שומר את טוקן Kaggle ב-`~/.kaggle/access_token`.
4. מריץ `kaggle benchmarks init -y` כדי להפיק מפתחות Model Proxy ל-`.env`.
5. מגלה את המודלים הזמינים לרישום וכותב אותם ל-`~/.config/opencode/opencode.json`
   תחת `providers.kaggle`.
6. יוצר משימה מתוזמנת בשם `KaggleBridge` שמופעלת בהתחברות ל-Windows ומריצה את
   `bridge_daemon.py` ברקע (ללא חלון).
7. מפעיל את הגשר מיד בסוף ההתקנה.
8. מוסיף את הפקודה `/kaggle-quota` ל-OpenCode ואת קיצור הדרך `Kaggle Quota` לתפריט Start.

מכאן והלאה: פותחים את OpenCode, בוחרים `/models` ומודל `kaggle/...`. אין צורך
להפעיל את הגשר בנפרד.

## מכסת Model Proxy

אפשר לראות כמה מהמכסה נשארה (יומית וחודשית) מכמה מקומות:

- **בתוך OpenCode:** הקלד `/kaggle-quota`.
- **מתפריט Start:** קיצור הדרך `Kaggle Quota`.
- **מהשורת פקודה:** `<install>\.venv\Scripts\python.exe <install>\quota_tool.py`
- **דרך HTTP:** `http://127.0.0.1:8766/quota` (מוגש על ידי הגשר עצמו).
- **בסיום ההתקנה:** המסך האחרון מציג את המכסה הנותרת.

הנתונים מגיעים ישירות מ-`kaggle benchmarks quota` (אותו טוקן), לא דרך מודל,
כך שבדיקת המכסה עצמה אינה צורכת מכסה. שים לב שפקודת `/kaggle-quota` בתוך
OpenCode שולחת את הפלט למודל כפרומפט, ולכן היא כן צורכת קריאה קטנה; הקיצור
בתפריט Start וקריאת ה-HTTP לא צורכים כלום.


## בנייה

```powershell
cd "C:\Users\runneradmin\Documents\Default Project\kaggle-bridge"
powershell -ExecutionPolicy Bypass -File .\build_bridge_installer.ps1
```

הפלט: `dist\KaggleBridgeSetup.exe`.

## בדיקות פנימיות

```powershell
# בדיקת שלמות החבילה (במצב מקור)
python .\installer\setup_bridge.py --selftest "$env:TEMP\kb_selftest"
python .\installer\setup_bridge.py --check

# בדיקת שלמות ה-EXE הבנוי
.\dist\KaggleBridgeSetup.exe --selftest "$env:TEMP\kb_exe_selftest"
```

## הפעלה ידנית / פתרון תקלות

- לוג הדמון: `<install>\logs\bridge-daemon.log`
- לוג הגשר: `<install>\logs\bridge.log`
- בדיקת בריאות: <http://127.0.0.1:8766/health>
- הפעלה מחדש: קיצור הדרך `Restart Kaggle Bridge` בתפריט Start.
- הסרה: קיצור הדרך `Uninstall Kaggle Bridge` בתפריט Start, או
  `powershell -ExecutionPolicy Bypass -File <install>\uninstall.ps1`.

## הערה על "הפעלה עם OpenCode"

Windows Task Scheduler לא יודע להפעיל משימה "כשתהליך opencode עולה" באופן
אמין (במיוחד כשה-CLI רץ בתוך `node.exe` או כשמדובר באפליקציית הדסקטופ).
לכן ההתקנה משתמשת בטריגר **בהתחברות ל-Windows**: הגשר עולה פעם אחת ברקע ונשאר
זמין, כך שכל פתיחה של OpenCode כבר מוצאת אותו. זה שקול מבחינת המשתמש, בלי
להריץ ידנית שני תהליכים.

אם רוצים שהגשר ירוץ **רק** כש-OpenCode פתוח, אפשר להחליף את המשימה בטריגר
אירוע/פלאגין של OpenCode; זו התאמה נקודתית, לא ברירת המחדל.

## דרישות

- Windows 10/11
- Python 3.10+ זמין (`py -3` או `python`)
- חיבור לאינטרנט (להתקנת חבילות ולהפקת מפתחות Kaggle)
