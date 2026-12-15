\# AGENTS.md — Engineering Rules for KiwiKiwi-Chatbot\_HoanThien



\## 1. Architecture \& Runtime Constraints

\- \*\*Process model:\*\* Single-process `asyncio` app running Discord Bot (`discord.py`), Google Gemini AI (`google-genai`), Web Admin Dashboard (`FastAPI` + `Uvicorn`), and two network subprocesses (`cloudflared`, `wireproxy`) on Python 3.12.

\- \*\*Hard RAM limit (\~488 MB):\*\* No external Redis or message queue. Uses bounded in-memory caches, Write-Behind sync to MongoDB Atlas (11 collections), and `MemoryWatchdog`. Never buffer unbounded payloads or full collections in RAM.

\- \*\*Structure (Vertical Slice + DI):\*\*

&#x20; - `app/main.py`: Single Composition Root. Wire all dependencies here; avoid hidden module-level globals.

&#x20; - `app/bot/`: Bot lifecycle, `DndCommandTree`, `MaintenanceGate`, `TosConsentGate`, `LifecycleController`.

&#x20; - `app/core/`: Shared infra (`settings`, `database`, `security`, `sync`, `concurrency`, `memory\_watchdog`, `cloudflare\_tunnel`, `warp\_proxy`, `utils`).

&#x20; - `app/web/`: FastAPI app, security middleware, SSR pages, static asset serving.

&#x20; - `app/features/`: Vertical slices (`chat`, `sessions`, `auth`, `config`, `models`, `permissions`, `legal`, `audit`, `monitoring`).

&#x20; - `tests/`: Pytest + `pytest-asyncio` suite.



\## 2. Security Invariants (Do Not Break)

\- \*\*HTTP boundary \& OOM protection (`app/web/app.py`):\*\*

&#x20; - Never call unbounded `await request.body()` on chunked requests. Stream via `request.stream()` and abort with HTTP 413 immediately once bytes exceed `MAX\_REQUEST\_BODY\_BYTES` (256 KB).

&#x20; - Enforce centralized CSRF checks on all state-changing methods (`POST`, `PUT`, `PATCH`, `DELETE`, including `/auth/logout`), rejecting `Origin: null` and mismatched `Origin`/`Host`.

&#x20; - Only trust `CF-Connecting-IP` from loopback (`cloudflared`) or when `CLOUDFLARE\_TUNNEL\_SECRET\_HEADER/VALUE` matches.

\- \*\*Auth \& RBAC (`app/features/auth/`, `config/`, `permissions/`):\*\*

&#x20; - Preserve HMAC-SHA256 `PASSWORD\_PEPPER` + `scrypt(n=16384, r=8, p=1)` bounded by `\_SCRYPT\_SEMAPHORE=2` and `hmac.compare\_digest`.

&#x20; - Enforce `blacklist\_repo` in both `AuthDependencies.get\_current\_user()` and `auth\_discord\_callback()`.

&#x20; - Restrict system-wide actions (`status="dnd"`, `system\_prompt` edits, core config, blacklist add/remove) to Admins (with Step-up Auth where required).

\- \*\*Subprocesses \& Secrets (`app/core/`):\*\*

&#x20; - Always use `asyncio.create\_subprocess\_exec` (`shell=False`), minimal allowlisted env, pass tokens via env (never argv), and validate inputs against flag injection.

&#x20; - Keep `redact\_secrets` and `sanitize\_config\_for\_response`. Encrypt sensitive tokens (`cf\_tunnel\_token`) at rest before writing to MongoDB.

\- \*\*Discord, Legal CMS, Files \& DB:\*\*

&#x20; - Always pass `allowed\_mentions=discord.AllowedMentions.none()` on Discord replies and keep `system\_instruction` separate from user prompts.

&#x20; - Preserve Discord gate order: `Blacklist O(1) RAM -> DND -> ToS`.

&#x20; - Always `re.escape()` user inputs for MongoDB `$regex`, cap length, and avoid loading full `messages` arrays for list/search previews.

&#x20; - Keep `target.is\_relative\_to(resolved\_root)` + extension allowlist in `static\_assets.py`; validate both size and magic bytes in `attachments.py`; sanitize legal HTML with an HTML5-compliant sanitizer (`nh3`).



\## 3. Concurrency, Sync \& Reliability Invariants

\- \*\*Config RAM <-> Atlas sync (`app/features/config/`):\*\*

&#x20; - Use a monotonic `\_pending\_seq` counter in `ConfigRepository.stage\_config()` / `flush\_pending()` so concurrent edits during `await replace\_one` are never dropped.

&#x20; - Re-check `pending\_count > 0` in `AtlasConfigWatcher.poll\_once()` right before `apply\_external\_config()`.

\- \*\*Session write-behind (`app/features/sessions/repository.py`):\*\*

&#x20; - Guard `flush\_pending\_bulk()` with `asyncio.Lock` (`\_flush\_lock`), use `ordered=True`, track `archive\_done` per entry, and remove flushed entries by object identity (`id(item)`), never by length slicing.

\- \*\*Failure isolation \& metrics (`app/core/sync.py`, `monitoring/stats.py`):\*\*

&#x20; - Wrap each repository flush inside its own `try/except` in `WriteBehindSyncCoordinator`.

&#x20; - In `UsageStats.flush\_pending()`, clear `\_dirty` only if `self.total` did not change during `await`; flush periodically and before Soft Restart.

\- \*\*Timeouts \& network clients (`chat/gemini\_service.py`, `core/warp\_proxy.py`, `app/main.py`):\*\*

&#x20; - Enforce a total deadline (`<= 600s`, below Discord's 15-minute webhook limit) across all retry and model-fallback loops.

&#x20; - Never immediately `aclose()`/`close()` an old `genai.Client` while parallel requests are in flight; drain safely via a tracked background task and clean up on `bot.close()`.

&#x20; - Keep `DynamicSemaphore` (`asyncio.Condition`) and `UserLockManager` (`WeakValueDictionary`) semantics intact.

\- \*\*Data boundaries \& lifecycle (`history.py`, `utils.py`, `memory\_watchdog.py`, `lifecycle.py`, `tos\_gate.py`):\*\*

&#x20; - `history\_to\_contents()` must alternate roles and end with `model` before appending the new `user` turn.

&#x20; - `chunk\_text()` must never exceed Discord's 2000-character limit (including fenced code block markers).

&#x20; - In `reload\_command\_modules()`, call `clear\_commands` only after all modules reload cleanly.

&#x20; - `MemoryWatchdog` must re-trigger purge on repeated RSS spikes above `trigger\_mb` after cooldown even while in `released\_waiting\_recovery`.



\## 4. Workflow for Agents

1\. Keep diffs strictly scoped to the assigned items in `AUDIT\_REPORT.md`.

2\. Add or update targeted `pytest` tests in `tests/` for every fixed item.

3\. Run `pytest` and ensure 100% pass before marking any checklist item `\[x]`.

