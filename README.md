# Claude Code ↔ Bale — `claude-code-bale`

**Remote-control [Claude Code](https://claude.com/product/claude-code) from [Bale](https://ble.ir) (the Iranian messenger) — no VPN required.**
**کنترل Claude Code روی سیستم خودت از داخل پیام‌رسان بله — بدون نیاز به VPN.**

This repository is a modified fork of [`overwirehq/claude-code-telegram`](https://github.com/overwirehq/claude-code-telegram) **v1.9.0**
with a Bale compatibility layer and features for controlling Claude Code sessions that are already running on your machine.

---

## English

### Why this fork?

* **Bale, not Telegram.** Bale's Bot API (`https://tapi.bale.ai/bot<TOKEN>/…`) is compatible with the Telegram Bot API and is
  reachable from Iran directly, so the bot works without a proxy or VPN. The upstream code only needed a base-URL change plus a
  small compatibility layer for Bale's differences.
* **Control the sessions you already have.** The upstream bot only knew the sessions it created itself. This fork can list the
  Claude Code sessions stored on the machine (`~/.claude/projects/<project>/<session-id>.jsonl`), attach to any of them and
  continue it from Bale, read its full history, and follow it live.

### Features

* **Chat with Claude Code from Bale** — text, photos and files are sent to Claude Code through the Claude Agent SDK
  (`claude-agent-sdk`, bundled Claude Code CLI). Includes progress updates, a Stop button, and **Allow / Deny** buttons in Bale
  before risky tool calls (`Bash`, `Write`, `Edit`).
* **Attach to existing sessions** — `/sessions` lists Claude Code sessions on this machine (desktop app or CLI) with title,
  project, age, short id and a 🟢 live badge for sessions that are open right now; tap a button or use `/attach <id|prefix>`.
  The bot adopts that session and continues it with the SDK's `resume`, so messages sent from Bale are appended to the same
  session transcript and show up in the desktop UI too. The attachment survives bot restarts.
* **Full history from Bale** — `/history` replays the last messages of the current (or any other) session as plain text:
  your prompts, Claude's replies **in full (no truncation)** and compact one-line tool calls (`⚙ Bash: git status`). Long
  output is split into numbered Bale messages (≤ 3600 chars each); nothing is clipped or capped.
* **Live watch** — `/watch` follows a session in real time: Claude's text replies written by the desktop app / CLI are
  pushed to Bale as they appear (~1.5 s poll), followed by a **separate notice when the turn finishes** ("the work is done —
  waiting for your next instruction") and a **final notice when the session's window/process closes** ("completely
  finished"). The watch position is persisted, so restarting the bot neither duplicates nor loses messages.
* **Button menu** — a persistent bottom keyboard (sessions, new session, history, watch, model, effort, status, repo, help,
  restart) so you rarely type a command. Button taps run the command only; they are never forwarded to Claude.
* **New session in a chosen folder** — `/new` shows the project folders under `APPROVED_DIRECTORY` as buttons (or
  `/new <folder>`); the next message starts a fresh session there.
* **Live sessions at a glance** — `/sessions` starts with a "running now" block (⚡ busy / 💤 idle, folder, last activity)
  read from `~/.claude/sessions/*.json`, with a 👁 button that starts a live watch on that session.
* **Sessions from Bale appear in the desktop app** — on Windows with the Claude desktop app, a session started from the bot
  gets a sidebar record in `%LOCALAPPDATA%\Claude-3p\claude-code-sessions\…\local_<uuid>.json` (linked by
  `cliSessionId`; existing records are never modified). It shows up after the desktop app restarts.
  `CLAUDE_DESKTOP_SESSION_SYNC=false` turns this off.
* **Follows the desktop app's gateway and models** — with `CLAUDE_DYNAMIC_GATEWAY=true` (Windows), before each turn the bot
  reads the gateway key/URL from the desktop app's running Claude Code processes and falls back to `.env`. `/model` lists the
  gateway's Claude models as buttons; the choice is saved in `app/data/model_override.json`.
* **Stays up without a console window** — `install-autostart.ps1` registers a per-user scheduled task (at logon + every
  minute) that runs `bot-watchdog.py` with `pythonw.exe` (no console window ever appears) and restarts the bot if it died.
  `stop-bot.ps1` pauses it on purpose; `start-bot.ps1` resumes.
* **`/restart` that works on Windows** — spawns a detached replacement process before exiting instead of dying silently.
* **No per-request cost cap** — `max_budget_usd` is not sent to the SDK. A resumed session reports a *cumulative* session
  cost, so any per-request cap would trip immediately on a large existing session.

### Commands (agentic mode, the default)

| Command | What it does |
|---|---|
| `/start` | Welcome message and current working directory |
| `/new [folder]` | Start a fresh session (folder picker buttons, or a folder name/path) and forget a persisted `/sessions` attachment |
| `/status` | Current directory, active session (first 8 chars), effort, cost estimate |
| `/verbose [0\|1\|2]` | How much progress Claude shows while working |
| `/effort [level]` | Set Claude reasoning effort (buttons without an argument) |
| `/model [id\|default\|list]` | Pick a Claude model offered by the gateway (buttons without an argument) |
| `/repo` | List repositories under `APPROVED_DIRECTORY` / switch workspace |
| `/sessions [word]` | List the 10 newest Claude Code sessions (or search all by word) with attach buttons; 🟢 = live right now |
| `/attach <id or prefix>` | Attach this chat to an existing session |
| `/history [N]` | Last N messages of the active session (default 20, max 100), full text, no truncation |
| `/history <id or prefix> [N]` | Same for any other session, without attaching to it |
| `/watch` | Live-follow the active session's replies in Bale |
| `/watch <id or prefix>` | Live-follow a specific session |
| `/watch off` | Stop the live watch |
| `/menu` / `/help` | Show the button menu and a short guide |
| `/restart` | Restart the bot process |

A message that is not a command is sent to Claude as the next prompt of the active session.

### Requirements

* **Windows** for the included `start-bot.ps1` / `stop-bot.ps1` launchers (the Python app itself is cross-platform — on
  Linux/macOS run `python -m src.main` from `app/`).
* **Python 3.11+** (tested on 3.13).
* **Claude Code** installed and logged in on the machine (`claude` CLI), or an `ANTHROPIC_API_KEY`.
* A **Bale bot token**: talk to [@BotFather on Bale](https://ble.ir/botfather) and create a bot.
* Your **numeric Bale user ID** (the bot tells it to you on the first `/start`).

### Setup

```powershell
git clone https://github.com/amirerfaniranshad-alt/claude-code-bale.git
cd claude-code-bale

cd app
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\pip.exe install -e .
cd ..

copy app\.env.example app\.env
notepad app\.env      # fill in the values below
```

Edit `app/.env`:

| Setting | Meaning |
|---|---|
| `TELEGRAM_BOT_TOKEN` | **Secret.** The Bale bot token from BotFather. Stays in `app/.env` only (git-ignored). |
| `TELEGRAM_BOT_USERNAME` | Bot username without `@` |
| `APPROVED_DIRECTORY` | Absolute path of the folder Claude may work in (e.g. `D:/Projects`). Sessions outside it are never attached, shown or watched. |
| `ALLOWED_USERS` | Comma-separated numeric Bale user IDs allowed to use the bot. Leave `0` on the first run, send `/start` to the bot, read `Your Telegram ID: <id>` from its reply, put the id here and restart. |
| `INTERACTIVE_TOOL_APPROVAL` | `true` = ask Allow/Deny in Bale before Bash/Write/Edit (`INTERACTIVE_TOOL_APPROVAL_TOOLS`, timeout `180 s`, default action `deny`) |
| `CLAUDE_MAX_TURNS`, `CLAUDE_TIMEOUT_SECONDS` | Limits for one Claude run |
| `ENVIRONMENT` | Keep `local`: an unknown name means no development/production overrides are applied |

Then start the bot:

```powershell
.\start-bot.ps1               # run in this terminal (Ctrl+C to stop)
.\start-bot.ps1 -Background   # hidden process; logs in app\logs\, PID in app\logs\bot.pid
.\stop-bot.ps1                # stop the background bot (and pause the watchdog)
.\install-autostart.ps1       # keep it running: scheduled task at logon + every minute (-Status / -Uninstall)
```

Check that it is alive in Bale: send `/start`, then `/sessions`, `/attach <id>`, `/history`, `/watch`.

The bot adds `tapi.bale.ai` to `NO_PROXY` itself at startup, so the system `HTTPS_PROXY` keeps working for Claude traffic
while Bale traffic goes direct. (`TELEGRAM_PROXY` is optional and only used for Bot API calls if you ever need it.)

### How it works

* `python-telegram-bot` talks to Bale through `Application.builder().base_url(...)` / `base_file_url(...)` — the Bot API is
  wire-compatible.
* Claude runs through `claude-agent-sdk` (`ClaudeSDKClient`), which bundles the same Claude Code CLI the desktop app uses.
  A resumed session is just `ClaudeAgentOptions(resume=<session-id>, cwd=<session cwd>)`.
* Claude Code stores every conversation in `~/.claude/projects/<encoded-cwd>/<session-id>.jsonl`; the SDK reads that with
  `list_sessions()`, `get_session_info()` and `get_session_messages()`. `/history` uses `get_session_messages()`; the live
  watcher tail-reads the same file from its last byte offset.
* The desktop app registers open sessions in `~/.claude/sessions/<pid>.json` (`sessionId`, `status`, `updatedAt`). The
  watcher uses that registry to mark 🟢 live sessions and to detect when a session is closed for good.
* Runtime state lives in `app/data/` (git-ignored): `bot.db` (SQLite), `attached_sessions.json` (the `/sessions` attachment
  restored at startup), `watch_sessions.json` (active watches and their file offsets). Logs are in `app/logs/`.

### What changed vs upstream v1.9.0

| File | Change |
|---|---|
| `app/src/bot/bale.py` *(new)* | Bale compatibility layer: flattens Telegram HTML (`<b>`, `<code>`, `<a href>`, …) to plain text and drops `parse_mode` (Bale has no `parse_mode` and always renders its own Markdown); neutralises `sendMessageDraft`; converts captions of media groups; adds Bale hosts to `NO_PROXY`. |
| `app/src/config/settings.py` | New settings: `telegram_api_base_url`, `telegram_file_base_url` (default `https://tapi.bale.ai/...`) and `telegram_proxy` (proxy only for Bot API calls, empty = direct). |
| `app/src/bot/core.py` | Installs the Bale layer and the direct-host rule, uses the configurable base URLs, never picks up the system `HTTPS_PROXY` for Bale, tolerates `setMyCommands` failing, restores `/sessions` attachments after restart, and starts/stops the session watcher. |
| `app/src/claude/external_sessions.py` *(new)* | Discover Claude Code sessions on disk (`list_sessions`, prefix lookup), approved-directory checks, live-session registry, attach-state persistence, and the `/history` renderer/chunker (`read_session_history`, `format_session_entry`, `chunk_text`). |
| `app/src/claude/session_watcher.py` *(new)* | `SessionWatcher`: background task that tail-reads watched transcripts, pushes new assistant text to Bale, sends turn-finished and session-closed notices, persists watch offsets. |
| `app/src/claude/session.py` | `SessionManager` can adopt an existing session (with an ownership guard so one user can never adopt another user's session). |
| `app/src/claude/sdk_integration.py` | No per-request budget cap (`max_budget_usd=None`). |
| `app/src/bot/orchestrator.py` | New commands and handlers: `/sessions`, `/attach` (with `sess:<id>` inline buttons), `/history`, `/watch`; shared `_resolve_current_session`; menu entries. |
| `app/src/bot/commands.py` | `_relaunch_self_windows()`: `/restart` on Windows starts a detached replacement process before terminating itself. |
| `tests/` | New: `test_claude/test_external_sessions.py`, `test_claude/test_session_watcher.py`, `test_history_command.py`; updated: `test_orchestrator.py`, `test_bot/test_core_proxy.py`, `test_claude/test_sdk_integration.py`, `boundary/test_sdk_boundary.py`. |

### Bale API notes (what is different from Telegram)

* No `parse_mode`: all text is always rendered as Bale Markdown. HTML tags sent by the upstream code would show up raw — the
  `bale.py` layer converts them to plain text first.
* `sendMessageDraft`, `sendRichMessage` and `setMessageReaction` are not available.
* Limits: message text 4096 characters, upload 50 MB, `getFile` download 20 MB, `deleteMessage` within 48 h.
* `setMyCommands` accepts scope / language_code but ignores them.
* `getMe` returns only `id`, `is_bot`, `first_name`, `username`.

### Notes and limitations

* `/watch` pushes only Claude's **text** replies (no tool calls, thinking blocks or your own prompts), at the granularity of
  completed assistant messages, not token by token. Entries written by the bot's own SDK runs (`entrypoint == "sdk-py"`) are
  skipped so replies that already arrived via the bot are not duplicated.
* A live session (like the desktop window you are watching) can also be continued from Bale, but doing both at the same time
  may conflict — the desktop UI and the SDK both append to the same transcript.
* `/history` shows message text in full; only the one-line tool summaries are clipped (300 characters). Very large histories
  arrive as several numbered messages, paced by the bot's rate limiter (20 messages/minute per chat by default).
* `/watch` starts from the moment you run it; use `/history` for anything earlier. Closing the session window/app removes the
  watch; run `/watch` again if you reopen it.
* Sessions whose working directory is outside `APPROVED_DIRECTORY` are never listed, attached, shown or watched.
* **Tests:** the test suite is the upstream one plus tests for the fork. Run it with `PYTHONUTF8=1` on Windows. With the
  versions installed from PyPI today (`claude-agent-sdk 0.2.200` / `mcp 2.4.0`, newer than `poetry.lock`) a handful of
  upstream `test_sdk_integration.py` tests and one boundary test fail for reasons unrelated to this fork.
  Last run: 809 unit tests passing (depending on the installed SDK version, up to 6 of those upstream tests can fail).

### Project layout

```
claude-code-bale/
├── start-bot.ps1          # Windows launcher (foreground / -Background)
├── stop-bot.ps1           # stop the background bot (pauses the watchdog)
├── bot-watchdog.py        # restarts the bot if it is not running (run by the scheduled task with pythonw.exe)
├── install-autostart.ps1  # register / remove the scheduled task
├── LICENSE                # MIT (with upstream attribution)
└── app/                   # fork of claude-code-telegram v1.9.0
    ├── .env.example       # configuration example (copy to app/.env)
    ├── pyproject.toml
    ├── src/               # bot + Claude integration (see "What changed vs upstream")
    └── tests/             # unit, boundary and live tests
```

### Credits and license

This project is based on [`overwirehq/claude-code-telegram`](https://github.com/overwirehq/claude-code-telegram) v1.9.0 by
Richard Atkinson and contributors (MIT, as stated in its README and `pyproject.toml`). The Bale compatibility layer and the
remote-session features (attach, history, live watch) are additions of this fork. Both are released under the MIT License —
see [LICENSE](LICENSE).

---

## فارسی

### چرا این فورک؟

* **بله، نه تلگرام.** API ربات بله (`https://tapi.bale.ai/bot<TOKEN>/…`) با API ربات تلگرام سازگار است و از داخل ایران
  مستقیم (بدون پروکسی و VPN) در دسترس است؛ برای همین کد upstream فقط به تغییر آدرس پایه و یک لایهٔ سازگاری کوچک نیاز داشت.
* **کنترل همان سشن‌هایی که از قبل داری.** ربات upstream فقط سشن‌هایی را می‌شناخت که خودش می‌ساخت. این فورک می‌تواند
  سشن‌های Claude Code روی سیستم (`~/.claude/projects/<project>/<session-id>.jsonl`) را لیست کند، به هر کدام وصل شود و از بله
  ادامه‌اش بدهد، تاریخچهٔ کاملش را نشان دهد و به‌صورت زنده دنبالش کند.

### قابلیت‌ها

* **گفت‌وگو با Claude Code از بله** — متن، عکس و فایل از طریق Claude Agent SDK (همراه با CLI باندل‌شدهٔ Claude Code) به
  Claude می‌رسد؛ همراه با نمایش پیشرفت، دکمهٔ توقف و دکمه‌های **تأیید / رد** در بله برای ابزارهای حساس (`Bash`، `Write`، `Edit`).
* **اتصال به سشن‌های موجود** — `/sessions` سشن‌های Claude Code روی این سیستم (دسکتاپ یا CLI) را با عنوان، پروژه، زمان،
  شناسهٔ کوتاه و نشان 🟢 برای سشن‌های بازِ همین حالا نشان می‌دهد؛ با دکمه یا `/attach <id|prefix>` وصل شو. ربات همان سشن را
  می‌پذیرد و با `resume` ادامه می‌دهد، پس پیام‌های بله به همان فایل سشن اضافه می‌شوند و در UI دسکتاپ هم دیده می‌شوند.
  اتصال بعد از ری‌استارت ربات هم می‌ماند.
* **تاریخچهٔ کامل از بله** — `/history` پیام‌های قبلی سشن فعال (یا هر سشن دیگر) را به‌صورت متن ساده نشان می‌دهد:
  پیام‌های تو، پاسخ‌های Claude **کامل و بدون بریدن**، و خلاصهٔ یک‌خطی فراخوانی ابزارها (`⚙ Bash: git status`). خروجی طولانی
  به پیام‌های شماره‌دار بله (هر کدام ≤ ۳۶۰۰ کاراکتر) شکسته می‌شود؛ هیچ متنی کوتاه یا حذف نمی‌شود.
* **واچ زنده** — `/watch` یک سشن را زنده دنبال می‌کند: پاسخ‌های متنی Claude که دسکتاپ/CLI می‌نویسد همان لحظه (پول هر ۱٫۵ ثانیه)
  به بله می‌آید؛ بعد یک **اعلان جدا برای پایان نوبت** («کار تمام شد — منتظر دستور بعدی توست») و یک **اعلان نهایی وقتی
  پنجره/پروسهٔ سشن بسته می‌شود** («کاملاً تمام شد»). جایگاه واچ ذخیره می‌شود، پس ری‌استارت ربات نه پیام تکراری می‌دهد و نه
  پیامی گم می‌کند.
* **منوی دکمه‌ای** — کیبورد ثابت پایین صفحه (سشن‌ها، سشن جدید، تاریخچه، واچ، مدل، افورت، وضعیت، ریپو، راهنما، ری‌استارت) تا
  کمتر دستور تایپ کنی. لمس دکمه فقط همان دستور را اجرا می‌کند و هرگز به Claude فرستاده نمی‌شود.
* **سشن جدید در پوشهٔ دلخواه** — `/new` پوشه‌های پروژهٔ زیر `APPROVED_DIRECTORY` را دکمه‌ای نشان می‌دهد (یا `/new <پوشه>`)؛
  پیام بعدی یک سشن تازه در همان پوشه شروع می‌کند.
* **سشن‌های در حال اجرا با یک نگاه** — `/sessions` با بخش «در حال اجرا» شروع می‌شود (⚡ مشغول / 💤 بیکار، پوشه، آخرین فعالیت)
  از `~/.claude/sessions/*.json`، با دکمهٔ 👁 که واچ زندهٔ همان سشن را روشن می‌کند.
* **سشن‌های بله در اپ دسکتاپ دیده می‌شوند** — روی ویندوز با اپ دسکتاپ Claude، سشنی که از ربات شروع شود یک رکورد سایدبار در
  `%LOCALAPPDATA%\Claude-3p\claude-code-sessions\…\local_<uuid>.json` می‌گیرد (با `cliSessionId`؛ رکوردهای موجود هرگز تغییر
  نمی‌کنند) و بعد از ری‌استارت اپ دسکتاپ دیده می‌شود. با `CLAUDE_DESKTOP_SESSION_SYNC=false` خاموش می‌شود.
* **پیروی از گیت‌وی و مدل‌های اپ دسکتاپ** — با `CLAUDE_DYNAMIC_GATEWAY=true` (ویندوز) ربات قبل از هر نوبت کلید/آدرس گیت‌وی را
  از پردازه‌های Claude Code اپ دسکتاپ می‌خواند و اگر نبود سراغ `.env` می‌رود. `/model` مدل‌های Claude گیت‌وی را دکمه‌ای نشان
  می‌دهد و انتخاب در `app/data/model_override.json` ذخیره می‌شود.
* **روشن ماندن بدون پنجرهٔ کنسول** — `install-autostart.ps1` یک تسک زمان‌بندی‌شدهٔ کاربری (هنگام ورود + هر دقیقه) ثبت می‌کند
  که `bot-watchdog.py` را با `pythonw.exe` اجرا می‌کند (هیچ پنجره‌ای باز نمی‌شود) و اگر ربات افتاده بود دوباره بالا می‌آوردش.
  `stop-bot.ps1` عمداً متوقفش می‌کند و `start-bot.ps1` دوباره راهش می‌اندازد.
* **`/restart` روی ویندوز** — قبل از خروج، یک پردازهٔ جایگزین detached می‌سازد (به‌جای مردن بی‌صدا).
* **بدون سقف هزینهٔ هر درخواست** — `max_budget_usd` به SDK داده نمی‌شود؛ چون سشن resume‌شده هزینهٔ تجمعی گزارش می‌کند و هر
  سقفی روی سشن بزرگ فوراً خطا می‌داد.

### دستورها (حالت agentic، پیش‌فرض)

| دستور | کار |
|---|---|
| `/start` | پیام خوش‌آمد و پوشهٔ کاری فعلی |
| `/new [پوشه]` | شروع سشن تازه (انتخاب پوشه با دکمه، یا نام/مسیر پوشه) و فراموش‌کردن اتصال ذخیره‌شدهٔ `/sessions` |
| `/status` | پوشهٔ فعلی، سشن فعال (۸ کاراکتر اول)، effort، برآورد هزینه |
| `/verbose [0\|1\|2]` | میزان نمایش پیشرفت Claude |
| `/effort [level]` | تنظیم effort استدلال Claude (بدون آرگومان: دکمه‌ها) |
| `/model [id\|default\|list]` | انتخاب مدل Claude از فهرست گیت‌وی (بدون آرگومان: دکمه‌ها) |
| `/repo` | لیست ریپوهای داخل `APPROVED_DIRECTORY` / تغییر فضای کاری |
| `/sessions [کلمه]` | ۱۰ سشن آخر Claude Code (یا جست‌وجو در همه با کلمه) + دکمهٔ اتصال؛ 🟢 = همین حالا live |
| `/attach <id یا پیشوند>` | اتصال این چت به یک سشن موجود |
| `/history [N]` | N پیام آخر سشن فعال (پیش‌فرض ۲۰، حداکثر ۱۰۰)، متن کامل بدون بریدن |
| `/history <id یا پیشوند> [N]` | همان، برای هر سشن دیگر، بدون اتصال به آن |
| `/watch` | واچ زنده روی پاسخ‌های سشن فعال در بله |
| `/watch <id یا پیشوند>` | واچ زنده روی یک سشن مشخص |
| `/watch off` | خاموش‌کردن واچ |
| `/menu` / `/help` | نمایش منوی دکمه‌ای و راهنمای کوتاه |
| `/restart` | ری‌استارت پردازهٔ ربات |

هر پیامی که دستور نباشد به‌عنوان پرامپت بعدی به Claude در سشن فعال فرستاده می‌شود.

### پیش‌نیازها

* **ویندوز** برای اسکریپت‌های `start-bot.ps1` / `stop-bot.ps1` (خود برنامه پایتون چندسکویی است — روی لینوکس/مک از داخل
  پوشهٔ `app/` دستور `python -m src.main` را اجرا کن).
* **Python 3.11 به بالا** (تست‌شده روی ۳٫۱۳).
* **Claude Code** نصب و لاگین‌شده روی سیستم (CLI `claude`) یا `ANTHROPIC_API_KEY`.
* **توکن ربات بله** از [BotFather در بله](https://ble.ir/botfather).
* **شناسهٔ عددی کاربری بله** (ربات در اولین `/start` آن را به تو می‌گوید).

### راه‌اندازی

```powershell
git clone https://github.com/amirerfaniranshad-alt/claude-code-bale.git
cd claude-code-bale

cd app
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\pip.exe install -e .
cd ..

copy app\.env.example app\.env
notepad app\.env      # مقادیر جدول پایین را پر کن
```

تنظیمات مهم `app/.env`:

| تنظیم | معنی |
|---|---|
| `TELEGRAM_BOT_TOKEN` | **محرمانه.** توکن ربات بله از BotFather؛ فقط در `app/.env` می‌ماند (در git نیست). |
| `TELEGRAM_BOT_USERNAME` | نام کاربری ربات بدون `@` |
| `APPROVED_DIRECTORY` | مسیر مطلق پوشه‌ای که Claude اجازهٔ کار در آن را دارد (مثلاً `D:/Projects`). سشن‌های بیرون آن هرگز attach، نمایش یا واچ نمی‌شوند. |
| `ALLOWED_USERS` | شناسه‌های عددی بله (با کاما) که اجازهٔ استفاده دارند. بار اول `0` بگذار، به ربات `/start` بده، از جوابش `Your Telegram ID: <id>` را بردار، اینجا بگذار و ری‌استارت کن. |
| `INTERACTIVE_TOOL_APPROVAL` | `true` = قبل از Bash/Write/Edit در بله Allow/Deny بپرس (ابزارها در `INTERACTIVE_TOOL_APPROVAL_TOOLS`، تایم‌اوت ۱۸۰ ثانیه، پیش‌فرض رد) |
| `CLAUDE_MAX_TURNS`، `CLAUDE_TIMEOUT_SECONDS` | سقف یک اجرای Claude |
| `ENVIRONMENT` | `local` بماند: نام ناشناخته یعنی هیچ override توسعه/تولیدی اعمال نمی‌شود |

اجرای ربات:

```powershell
.\start-bot.ps1               # در همین ترمینال (Ctrl+C برای توقف)
.\start-bot.ps1 -Background   # پردازهٔ مخفی؛ لاگ‌ها در app\logs\ و PID در app\logs\bot.pid
.\stop-bot.ps1                # توقف ربات پس‌زمینه (و مکث نگهبان)
.\install-autostart.ps1       # همیشه روشن: تسک زمان‌بندی‌شده هنگام ورود + هر دقیقه (-Status / -Uninstall)
```

برای تست از بله: `/start`، بعد `/sessions`، `/attach <id>`، `/history`، `/watch`.

ربات هنگام بالا آمدن خودش `tapi.bale.ai` را به `NO_PROXY` اضافه می‌کند؛ پس `HTTPS_PROXY` سیستم برای ترافیک Claude دست‌نخورده
می‌ماند و ترافیک بله مستقیم می‌رود. (`TELEGRAM_PROXY` اختیاری است و فقط برای درخواست‌های Bot API استفاده می‌شود.)

### چطور کار می‌کند

* `python-telegram-bot` از طریق `Application.builder().base_url(...)` / `base_file_url(...)` با بله حرف می‌زند — Bot API
  بله سازگار است.
* Claude از طریق `claude-agent-sdk` (`ClaudeSDKClient`) اجرا می‌شود که همان CLI نسخهٔ دسکتاپ را همراه دارد. ادامه‌دادن یک
  سشن یعنی `ClaudeAgentOptions(resume=<session-id>, cwd=<session cwd>)`.
* Claude Code هر گفت‌وگو را در `~/.claude/projects/<encoded-cwd>/<session-id>.jsonl` ذخیره می‌کند؛ SDK با
  `list_sessions()`، `get_session_info()` و `get_session_messages()` آن را می‌خواند. `/history` از `get_session_messages()`
  استفاده می‌کند و واچر زنده همان فایل را از آخرین offset خوانده‌شده tail می‌کند.
* اپ دسکتاپ سشن‌های باز را در `~/.claude/sessions/<pid>.json` ثبت می‌کند (`sessionId`، `status`، `updatedAt`). واچر از این
  ثبت برای نشان 🟢 و تشخیص بسته‌شدن کامل سشن استفاده می‌کند.
* وضعیت اجرا در `app/data/` است (در git نیست): `bot.db` (SQLite)، `attached_sessions.json` (اتصال `/sessions` که در استارت
  بازیابی می‌شود)، `watch_sessions.json` (واچ‌های فعال و offset فایل‌ها). لاگ‌ها در `app/logs/`.

### تفاوت‌ها با upstream v1.9.0

| فایل | تغییر |
|---|---|
| `app/src/bot/bale.py` *(جدید)* | لایهٔ سازگاری بله: HTML تلگرامی (`<b>`، `<code>`، `<a href>`، …) را به متن ساده تبدیل و `parse_mode` را حذف می‌کند (بله `parse_mode` ندارد و همیشه Markdown خودش را رندر می‌کند)؛ `sendMessageDraft` را بی‌اثر می‌کند؛ captionهای media group را تبدیل می‌کند؛ میزبان‌های بله را به `NO_PROXY` اضافه می‌کند. |
| `app/src/config/settings.py` | تنظیمات جدید: `telegram_api_base_url`، `telegram_file_base_url` (پیش‌فرض `https://tapi.bale.ai/...`) و `telegram_proxy` (پروکسی فقط برای Bot API؛ خالی = مستقیم). |
| `app/src/bot/core.py` | نصب لایهٔ بله و قانون اتصال مستقیم، استفاده از آدرس‌های پایهٔ تنظیم‌پذیر، نادیده‌گرفتن `HTTPS_PROXY` سیستم برای بله، تحمل خطای `setMyCommands`، بازیابی اتصال `/sessions` بعد از ری‌استارت و شروع/توقف واچر. |
| `app/src/claude/external_sessions.py` *(جدید)* | پیدا‌کردن سشن‌های Claude Code روی دیسک (`list_sessions`، جست‌وجو با پیشوند)، بررسی `APPROVED_DIRECTORY`، ثبت سشن‌های live، ذخیرهٔ اتصال و رندر/تکه‌کردن `/history` (`read_session_history`، `format_session_entry`، `chunk_text`). |
| `app/src/claude/session_watcher.py` *(جدید)* | `SessionWatcher`: تسک پس‌زمینه که ترنسکریپت سشن‌های واچ‌شده را tail می‌کند، متن پاسخ‌های تازهٔ assistant را به بله می‌فرستد، اعلان پایان نوبت و بسته‌شدن سشن می‌دهد و offset را ذخیره می‌کند. |
| `app/src/claude/session.py` | `SessionManager` می‌تواند یک سشن موجود را adopt کند (با محافظت مالکیت تا یک کاربر هرگز سشن کاربر دیگر را adopt نکند). |
| `app/src/claude/sdk_integration.py` | بدون سقف بودجهٔ هر درخواست (`max_budget_usd=None`). |
| `app/src/bot/orchestrator.py` | دستورها و هندلرهای جدید: `/sessions`، `/attach` (با دکمه‌های `sess:<id>`) `/history`، `/watch`؛ تابع مشترک `_resolve_current_session`؛ ثبت در منوی ربات. |
| `app/src/bot/commands.py` | `_relaunch_self_windows()`: `/restart` روی ویندوز قبل از خروج یک پردازهٔ جایگزین detached می‌سازد. |
| `tests/` | جدید: `test_claude/test_external_sessions.py`، `test_claude/test_session_watcher.py`، `test_history_command.py`؛ به‌روزشده: `test_orchestrator.py`، `test_bot/test_core_proxy.py`، `test_claude/test_sdk_integration.py`، `boundary/test_sdk_boundary.py`. |

### نکته‌های API بله (تفاوت با تلگرام)

* بدون `parse_mode`: همهٔ متن‌ها همیشه با Markdown بله رندر می‌شوند؛ تگ‌های HTML کد upstream خام نمایش داده می‌شدند — لایهٔ
  `bale.py` اول آن‌ها را به متن ساده تبدیل می‌کند.
* `sendMessageDraft`، `sendRichMessage` و `setMessageReaction` وجود ندارند.
* سقف‌ها: متن پیام ۴۰۹۶ کاراکتر، آپلود ۵۰ مگابایت، دانلود `getFile` ۲۰ مگابایت، `deleteMessage` تا ۴۸ ساعت.
* `setMyCommands` پارامترهای scope و language_code را می‌پذیرد ولی نادیده می‌گیرد.
* `getMe` فقط `id`، `is_bot`، `first_name` و `username` را برمی‌گرداند.

### نکته‌ها و محدودیت‌ها

* `/watch` فقط پاسخ‌های **متنی** Claude را می‌فرستد (نه فراخوانی ابزار، نه thinking و نه پیام‌های خودت) و دانه‌بندی‌اش پیام‌های
  کامل assistant است، نه کلمه‌به‌کلمه. خط‌هایی که خود ربات با SDK نوشته (`entrypoint == "sdk-py"`) رد می‌شوند تا پاسخ‌هایی که
  از خود بله آمده‌اند دوباره تکرار نشوند.
* سشن live (مثل پنجرهٔ باز دسکتاپ) را می‌شود هم‌زمان از بله هم ادامه داد، ولی هم‌زمانی ممکن است تداخل کند — UI دسکتاپ و SDK
  هر دو به یک ترنسکریپت می‌نویسند.
* `/history` متن پیام‌ها را کامل نشان می‌دهد؛ فقط خلاصهٔ یک‌خطی ابزارها کوتاه می‌شود (۳۰۰ کاراکتر). تاریخچهٔ خیلی بزرگ به‌صورت
  چند پیام شماره‌دار می‌رسد و محدودکنندهٔ نرخ ربات (پیش‌فرض ۲۰ پیام در دقیقه برای هر چت) سرعتش را تنظیم می‌کند.
* `/watch` از لحظهٔ اجرا به بعد را می‌فرستد؛ برای قبلش `/history` بزن. بستن پنجره/اپ سشن، واچ را حذف می‌کند؛ اگر دوباره بازش کردی
  `/watch` را دوباره بزن.
* سشن‌هایی که پوشهٔ کاری‌شان بیرون `APPROVED_DIRECTORY` است هرگز لیست، attach، نمایش یا واچ نمی‌شوند.
* **تست‌ها:** مجموعهٔ تست همان تست‌های upstream به‌علاوهٔ تست‌های این فورک است. روی ویندوز با `PYTHONUTF8=1` اجرا کن. با
  نسخه‌های فعلی PyPI (`claude-agent-sdk 0.2.200` / `mcp 2.4.0`، جدیدتر از `poetry.lock`) چند تست upstream در
  `test_sdk_integration.py` و یک تست boundary به دلیلی نامرتبط با این فورک شکست می‌خورند؛ آخرین اجرا: ۸۰۹ تست واحد پاس (بسته به نسخهٔ SDK نصب‌شده، تا ۶
  تست upstream ممکن است شکست بخورد).

### ساختار پروژه

```
claude-code-bale/
├── start-bot.ps1          # اجرا در ویندوز (عادی / -Background)
├── stop-bot.ps1           # توقف ربات پس‌زمینه (مکث نگهبان)
├── bot-watchdog.py        # اگر ربات نبود روشنش می‌کند (تسک با pythonw.exe اجرایش می‌کند)
├── install-autostart.ps1  # ثبت / حذف تسک زمان‌بندی‌شده
├── LICENSE                # MIT (با ذکر upstream)
└── app/                   # فورک claude-code-telegram v1.9.0
    ├── .env.example       # نمونهٔ تنظیمات (به app/.env کپی کن)
    ├── pyproject.toml
    ├── src/               # ربات + اتصال Claude (بخش «تفاوت‌ها با upstream»)
    └── tests/             # تست‌های unit، boundary و live
```

### اعتبار و لایسنس

این پروژه بر پایهٔ [`overwirehq/claude-code-telegram`](https://github.com/overwirehq/claude-code-telegram) v1.9.0 ساختهٔ
Richard Atkinson و همکاران است (MIT، طبق README و `pyproject.toml` خودش). لایهٔ سازگاری بله و قابلیت‌های سشن از راه دور
(attach، history، watch زنده) اضافه‌های این فورک‌اند. هر دو با لایسنس MIT منتشر می‌شوند — فایل [LICENSE](LICENSE) را ببین.
