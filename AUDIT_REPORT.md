\# Security \& Logic Audit Report — KiwiKiwi-Chatbot\_HoanThien



\- \*\*Repository:\*\* `tranzduynghia/KiwiKiwi-Chatbot\_HoanThien`

\- \*\*Version:\*\* `BOT\_VERSION = 2026.11.24-dashboard-atlas`

\- \*\*Audit Date:\*\* 2026-11-29

\- \*\*Runtime:\*\* Python 3.12, `discord.py>=2.4.0`, `google-genai>=3.2.0`, `FastAPI>=0.115.0` + `Uvicorn`, `pymongo>=4.13.0` (MongoDB Atlas, 11 collections), `wgcf 2.3.1`, `wireproxy 1.1.3`, `cloudflared`, \~488 MB RAM container.

\- \*\*Totals:\*\* \*\*23 findings\*\* — \*\*13 Security\*\* (0 Critical, 4 High, 5 Medium, 4 Low) + \*\*10 Logic \& Concurrency\*\* (2 Critical, 2 High, 4 Medium, 2 Low); 20 `\[CONFIRMED]`, 3 `\[POTENTIAL]`.



\## Chained Risk Summary

1\. \*\*Chain 1 (Proxy / Rate Limit Bypass):\*\* Missing `CLOUDFLARE\_TUNNEL\_SECRET\_HEADER` behind a trusted PaaS proxy allows spoofed `CF-Connecting-IP` headers to bypass `tunnel\_only\_inbound` and defeat `SlidingWindowRateLimiter` (`\[SEC-02]`).

2\. \*\*Chain 2 (Blacklisted Operator -> Bot DoS \& Prompt Poisoning):\*\* Blacklisted Discord Operators still pass `get\_current\_user()` (`\[SEC-03]`) and can call `PUT /api/config/presence` (`status="dnd"`, locking out all regular users) and `PUT /api/config/prompt` (`\[SEC-04]`).



\---



\## Detailed Findings (Critical -> Low)



\### Critical



\#### `\[LOGIC-01]` Config Write-Behind Race Condition \& Atlas Rollback `\[CONFIRMED]`

\- \*\*Files:\*\* `app/features/config/repository.py:75-82, 115-120`, `app/features/config/atlas\_watcher.py:176-208`

\- \*\*Cause:\*\* `flush\_pending()` clears `self.\_pending\_config = None` after `await replace\_one(V1)` even if `stage\_config(V2)` wrote a newer version mid-flight. `AtlasConfigWatcher.poll\_once()` does not re-check `pending\_count > 0` after `await fetch\_remote\_doc()`, overwriting RAM with stale Atlas config.

\- \*\*Fix:\*\* Track monotonic `\_pending\_seq` in `ConfigRepository`; clear `\_pending\_config` only when `\_pending\_seq == seq`. Re-check `pending\_count > 0` right before `apply\_external\_config()` in `atlas\_watcher.py:207`.



\#### `\[LOGIC-02]` Nested Gemini Retry/Fallback Timeout Multiplication (>22 min) `\[CONFIRMED]`

\- \*\*Files:\*\* `app/features/chat/gemini\_service.py:90-142, 164-184`, `app/features/chat/commands.py:239-290`

\- \*\*Cause:\*\* 4 nested retry layers (`ThinkingConfig` downgrade, HTTP 500/503 retries, `disconnect\_retry`, `proxy\_fallback\_used`) inside `call\_with\_fallback()` (3-model `auto\_chain`) with 170s per call can exceed 1,360s (>22 min), expiring Discord's 15-min interaction webhook while holding `UserLockManager` and `DynamicSemaphore`.

\- \*\*Fix:\*\* Thread `deadline = time.monotonic() + total\_timeout\_sec` (`<= 600.0`) through `call\_with\_fallback()` and `call\_model()`. Abort with `asyncio.TimeoutError` if remaining budget `< 10.0s`, and cap every `asyncio.wait\_for` to `min(timeout, remaining)`.



\---



\### High



\#### `\[SEC-01]` 256 KB Body Limit Bypassed via `Transfer-Encoding: chunked` (OOM) `\[CONFIRMED]`

\- \*\*Files:\*\* `app/web/app.py:215-231` (`security\_and\_tunnel\_middleware`)

\- \*\*Cause:\*\* Without `Content-Length`, `await request.body()` buffers an unbounded stream in RAM before checking `MAX\_REQUEST\_BODY\_BYTES`, risking OOMKilled on a 488 MB container.

\- \*\*Fix:\*\* Stream via `async for chunk in request.stream():`, abort immediately with HTTP 413 `{"ok": False, "code": "PAYLOAD\_TOO\_LARGE"}` if `total > MAX\_REQUEST\_BODY\_BYTES`, else assign `request.\_body = b"".join(chunks)`.



\#### `\[SEC-02]` `tunnel\_only\_inbound` Bypass \& IP Spoofing Defeating Rate Limiter `\[POTENTIAL]`

\- \*\*Files:\*\* `app/web/app.py:61-86, 177-212`, `app/features/auth/router.py:60-70`

\- \*\*Cause:\*\* Without `CLOUDFLARE\_TUNNEL\_SECRET\_HEADER/VALUE`, `\_has\_valid\_cloudflare\_headers()` accepts `Cf-Ray` OR `CF-Connecting-IP`. Behind a trusted PaaS proxy, spoofed `CF-Connecting-IP` bypasses `tunnel\_only\_inbound` and rotates client IP to evade `SlidingWindowRateLimiter`.

\- \*\*Fix:\*\* Require `ray\_valid and ip\_valid`, warn at startup if `tunnel\_only\_inbound=True` without secret header, and trust `CF-Connecting-IP` only from loopback (`127.0.0.1`/`::1`) or when the secret header matches.



\#### `\[SEC-03]` Blacklisted Discord Operator Still Logs In \& Calls Dashboard APIs `\[CONFIRMED]`

\- \*\*Files:\*\* `app/features/auth/dependencies.py:269-288`, `app/features/auth/router.py:413-460`

\- \*\*Cause:\*\* `blacklist\_repo` is only checked on `/api/me` and `/me`, not in `AuthDependencies.get\_current\_user()` or `auth\_discord\_callback()`.

\- \*\*Fix:\*\* Inject `blacklist\_repo` into `AuthDependencies`; return `None` in `get\_current\_user()` and reject login in `auth\_discord\_callback()` whenever `blacklist\_repo.get\_reason\_fast(uid) is not None`.



\#### `\[SEC-04]` Over-Privileged Operator Role Can Enable DND \& Edit System Prompt `\[CONFIRMED]`

\- \*\*Files:\*\* `app/features/config/router.py:58-157`, `app/features/models/router.py:37`

\- \*\*Cause:\*\* `PUT /api/config/presence`, `/prompt`, `/ask`, and `/models` only require `require\_user`, letting non-admin Operators enable `status="dnd"` (bot-wide DoS) or alter global `system\_prompt` / `ocr\_instruction`.

\- \*\*Fix:\*\* Reject `status == "dnd"` unless `user.get("is\_admin")`, and elevate `PUT /api/config/prompt`, `/ask`, and `/models` to `require\_admin` (or `require\_admin\_section\_unlocked(...)`).



\#### `\[LOGIC-03]` Lost, Reordered \& Duplicated Chat Turns in `SessionRepository` `\[CONFIRMED]`

\- \*\*Files:\*\* `app/features/sessions/repository.py:68-102, 301-354`

\- \*\*Cause:\*\* `flush\_pending\_bulk()` lacks an `asyncio.Lock` (concurrent flushes duplicate `$push`/`$inc`), uses `ordered=False` (reorders messages), slices `self.\_pending\_turns\[len(pending):]` (drops new turns when capped at 200), and re-queues `archive\_update` in `save\_turn()` even after `archives\_col` succeeded.

\- \*\*Fix:\*\* Guard `flush\_pending\_bulk()` with `self.\_flush\_lock = asyncio.Lock()`, switch to `ordered=True`, track `archive\_done` per entry, and remove flushed entries by `id(item)`.



\#### `\[LOGIC-04]` WARP Stuck in Direct Forever \& In-Flight `genai.Client` Closed Abruptly `\[CONFIRMED]`

\- \*\*Files:\*\* `app/core/warp\_proxy.py:963-976`, `app/main.py:430-451`

\- \*\*Cause:\*\* After `fallback\_to\_direct()`, no background probe restores WARP when `127.0.0.1:40000` recovers. `\_swap\_gemini\_client\_route()` calls `old\_client.aio.aclose()` immediately, aborting concurrent `/ask` requests.

\- \*\*Fix:\*\* Drain `old\_client` asynchronously in a tracked background task (cancelled/closed cleanly on `bot.close()`) and add a periodic 60s background probe to reconnect WARP when enabled and healthy.



\---



\### Medium



\#### `\[SEC-05]` Tailwind Play CDN Without SRI \& `style-src 'unsafe-inline'` `\[CONFIRMED]`

\- \*\*Files:\*\* `app/web/app.py:47-58`, `templates/legal\_page.html:20`

\- \*\*Fix:\*\* Serve compiled static CSS locally, remove `https://cdn.tailwindcss.com` from `DASHBOARD\_CSP` to narrow `script-src 'self'`.



\#### `\[SEC-06]` Incomplete CSRF Protection \& `Origin: null` Bypass `\[CONFIRMED]`

\- \*\*Files:\*\* `app/features/permissions/router.py:16-25`, `app/features/legal/router.py:34-43`, `app/web/app.py`

\- \*\*Cause:\*\* `\_validate\_csrf\_origin()` is missing on `/api/config/\*`, `/api/system/\*`, `/auth/logout`, and silently allows missing `Origin` or `Origin: null`.

\- \*\*Fix:\*\* Enforce centralized CSRF validation in `security\_and\_tunnel\_middleware` for `POST`/`PUT`/`PATCH`/`DELETE`: reject `Origin: null` and mismatched `Origin`/`Referer` vs `Host`.



\#### `\[SEC-07]` Host Header Poisoning in Discord OAuth Redirect Fallback `\[POTENTIAL]`

\- \*\*Files:\*\* `app/features/auth/oauth.py:30-58` (`DiscordOAuthService.resolve\_config`)

\- \*\*Cause:\*\* Falls back to untrusted `Host` header when `DASHBOARD\_PUBLIC\_URL` and `DISCORD\_REDIRECT\_URI` are empty.

\- \*\*Fix:\*\* Restrict fallback strictly to `localhost`/`127.0.0.1`; require explicit public URL config in production.



\#### `\[SEC-08]` Plaintext `cf\_tunnel\_token` in MongoDB Atlas (`bot\_config`) `\[CONFIRMED]`

\- \*\*Files:\*\* `app/features/config/router.py:241, 266`, `app/core/settings.py:171`

\- \*\*Fix:\*\* AEAD-encrypt `cf\_tunnel\_token` (key derived from `CONFIG\_ENCRYPTION\_KEY`, fallback `SESSION\_SECRET`, prefix `enc:v1:`) before DB persistence, with backward-compatible plaintext read support.



\#### `\[SEC-09]` Custom `html.parser` Sanitizer + Post-Jinja Regex Comment Stripping (mXSS) `\[CONFIRMED]`

\- \*\*Files:\*\* `app/web/pages.py:53-67, 111-115`, `app/features/legal/sanitizer.py:165-244`

\- \*\*Fix:\*\* Replace `\_AllowlistHTMLSanitizer` with `nh3` (HTML5-compliant), also sanitize on read (`get\_doc`), block `//` and `/\\` in `href`, and remove `\_strip\_html\_comments` post-processing.



\#### `\[LOGIC-05]` Unisolated Repository Errors in `WriteBehindSyncCoordinator` `\[CONFIRMED]`

\- \*\*Files:\*\* `app/core/sync.py:85-109` (`flush\_pending\_with\_counts`)

\- \*\*Cause:\*\* Single `try/except` around the repo loop allows an early repo failure to block flushing `dashboard\_users` and `audit\_logs`.

\- \*\*Fix:\*\* Wrap each repository's flush in an independent `try/except` and record per-repo errors.



\#### `\[LOGIC-06]` Soft Restart Drops `UsageStats` / Truncates Shutdown; Unsafe Hot-Reload Order `\[CONFIRMED]`

\- \*\*Files:\*\* `app/bot/lifecycle.py:149-182, 304-325`, `app/bot/client.py:412-430`

\- \*\*Cause:\*\* Soft Restart skips `usage\_stats.flush\_pending()`, uses a 6s `bot.close()` timeout shorter than sequential Tunnel/WARP/Web teardown, and `reload\_command\_modules()` calls `clear\_commands` before `importlib.reload` succeeds.

\- \*\*Fix:\*\* Flush `UsageStats` before exit, raise close timeout to 15s with parallel `asyncio.gather` teardown for Tunnel/WARP, and only `clear\_commands` after all modules reload successfully.



\#### `\[LOGIC-07]` `UsageStats` Race on `\_dirty` Flag \& Counter Reset After Restart `\[CONFIRMED]`

\- \*\*Files:\*\* `app/features/monitoring/stats.py:89-141`, `app/bot/client.py:349-361`

\- \*\*Cause:\*\* `flush\_pending()` unconditionally sets `self.\_dirty = False` after `await update\_one`, is not called periodically by `config\_sync\_worker`, and resets DB daily stats to 0 on restart.

\- \*\*Fix:\*\* Compare `snapshot\_total = self.total` before clearing `\_dirty`, flush every 60s in `config\_sync\_worker`, and restore daily counters in `attach\_db`.



\#### `\[LOGIC-08]` Unpaired Roles in `history\_to\_contents` \& Discord 2000-Char Overflow in `chunk\_text` `\[CONFIRMED]`

\- \*\*Files:\*\* `app/features/sessions/history.py:24-38`, `app/core/utils.py:20-40`

\- \*\*Cause:\*\* `history\_to\_contents()` can end with `user` (producing consecutive `user` turns on append); `chunk\_text()` appends code-block fences (` ``` `) after slicing, exceeding 2000 chars when limit is 1993-2000.

\- \*\*Fix:\*\* Pop trailing `user` and merge consecutive same-role messages in `history\_to\_contents()`; clamp `safe\_limit = min(limit, 1988)` in `chunk\_text()`.



\---



\### Low



\#### `\[SEC-10]` Missing Static Asset Extension Allowlist `\[CONFIRMED]`

\- \*\*Files:\*\* `app/web/static\_assets.py:340-395`

\- \*\*Fix:\*\* Enforce explicit allowlist (`.js`, `.mjs`, `.css`, `.png`, `.jpg`, `.jpeg`, `.webp`, `.svg`, `.ico`, `.woff2`, `.json`) and return 404 for unknown extensions (e.g., `.map`, `.bak`).



\#### `\[SEC-11]` Blacklist Step-Up Mismatch \& Silent Empty `PASSWORD\_PEPPER` `\[CONFIRMED]`

\- \*\*Files:\*\* `app/features/permissions/router.py:126, 155`, `app/core/security.py:81-82`, `.env.example`, `\_.env.example`

\- \*\*Fix:\*\* Require `require\_admin\_step\_up` on `DELETE /api/permissions/blacklist/{discord\_user\_id}`, log `WARNING` when `PASSWORD\_PEPPER` is empty or `< 32` chars, and consolidate `.env.example` with `\_.env.example`.



\#### `\[SEC-12]` Unpinned Supply Chain in `Dockerfile` \& Relative `git` Exec `\[CONFIRMED]`

\- \*\*Files:\*\* `Dockerfile:19, 35-39, 46`, `app/web/pages.py:32-41`

\- \*\*Fix:\*\* Drop `--upgrade --upgrade-strategy eager --force-reinstall`, pin `cloudflared` version, add SHA-256 verification args for `wgcf`/`wireproxy`, and read `BUILD\_SHA` from env before falling back to `shutil.which("git")`.



\#### `\[SEC-13]` MongoDB `$regex` COLLSCAN, Missing Attachment Magic Bytes \& `.innerHTML` `\[CONFIRMED]`

\- \*\*Files:\*\* `app/features/sessions/repository.py:424-430`, `app/features/chat/attachments.py:23-37`, `static/js/features/`

\- \*\*Fix:\*\* Add rate limit + lightweight projection/Text Index for `/api/sessions/search`, validate file magic bytes in `read\_attachment()`, and replace unsafe `.innerHTML` with `textContent` / guaranteed `escapeHtml` for Discord fields and `user\_agent`.



\#### `\[LOGIC-09]` `MemoryWatchdog` Ignores Second RSS Spike in `released\_waiting\_recovery` `\[POTENTIAL]`

\- \*\*Files:\*\* `app/core/memory\_watchdog.py:280-295` (`check\_once`)

\- \*\*Fix:\*\* While in `released\_waiting\_recovery`, if `rss\_mb > self.trigger\_mb` and >= 30s elapsed since last purge, re-run Sync-Before-Purge + GC.



\#### `\[LOGIC-10]` Double-Click Race on `TosConsentView.accept\_button` `\[CONFIRMED]`

\- \*\*Files:\*\* `app/bot/tos\_gate.py:51-89`

\- \*\*Fix:\*\* Guard with `self.\_accepted` flag and disable button before `await self.\_legal\_service.accept\_current\_tos(...)`.



\---



\## Verified Safe (Preserve During Fixes)

\- Password hashing: HMAC-SHA256 `PASSWORD\_PEPPER` + `scrypt` under `\_SCRYPT\_SEMAPHORE=2` + `hmac.compare\_digest` (`app/core/security.py:78-176`).

\- Subprocess execution: `create\_subprocess\_exec` (`shell=False`), filtered env, tokens passed via env, regex flag guards (`cloudflare\_tunnel.py`, `warp\_proxy.py`).

\- Non-root container (`USER botuser`), `redact\_secrets`, `sanitize\_config\_for\_response`, `0600`/`umask 077` on WARP files.

\- Discord safety: `AllowedMentions.none()`, isolated `system\_instruction`, gate order `Blacklist -> DND -> ToS`, `re.escape()` on MongoDB regex, `is\_relative\_to` on static files.

\- Concurrency primitives: `DynamicSemaphore` (`asyncio.Condition`) and `UserLockManager` (`WeakValueDictionary` with local strong ref).



\---



\## Remediation Checklist (P0 / P1 / P2)



\### P0 — Blocker (Fix First)

\- \[x] `\[SEC-01]` Stream-limit POST/PUT/PATCH body at 256 KB in `app/web/app.py`

\- \[x] `\[SEC-03]` Enforce `blacklist\_repo` in `get\_current\_user()` and `auth\_discord\_callback()`

\- \[x] `\[SEC-04]` Block non-admin DND and restrict `/api/config/prompt`, `/ask`, `/models` to Admin

\- \[x] `\[LOGIC-01]` Add `\_pending\_seq` in `ConfigRepository` \& re-check `pending\_count` in `AtlasConfigWatcher`

\- \[x] `\[LOGIC-02]` Enforce `<= 600s` total deadline across `GeminiChatService` retries and fallback chain

\- \[x] `\[LOGIC-03]` Lock `flush\_pending\_bulk()`, set `ordered=True`, track `archive\_done`, remove by `id(item)`



\### P1 — Short-Term

\- \[x] `\[SEC-02]` Require `ray\_valid and ip\_valid`, warn without tunnel secret header, trust `CF-Connecting-IP` only from loopback/secret

\- \[x] `\[SEC-06]` Centralize CSRF middleware for all mutating routes (reject `Origin: null`, cover `/auth/logout`)

\- \[x] `\[SEC-07]` Restrict OAuth `Host` fallback to `localhost`/`127.0.0.1`

\- \[x] `\[LOGIC-04]` Drain old `genai.Client` safely \& add 60s WARP auto-recovery probe

\- \[x] `\[LOGIC-05]` Isolate per-repo `try/except` in `WriteBehindSyncCoordinator`

\- \[x] `\[LOGIC-06]` Flush `UsageStats` before Soft Restart, 15s parallel teardown, safe Hot-Reload order

\- \[x] `\[LOGIC-07]` Guard `UsageStats.\_dirty` with `snapshot\_total`, periodic 60s flush, restore on startup

\- \[x] `\[LOGIC-08]` Ensure `history\_to\_contents()` ends with `model` \& clamp `chunk\_text()` to `<= 2000` chars

\- \[x] `\[LOGIC-09]` Re-run `MemoryWatchdog` purge on repeated RSS spikes after 30s cooldown

\- \[x] `\[LOGIC-10]` Prevent double-click duplicate writes in `TosConsentView.accept\_button`



\### P2 — Long-Term \& Supply Chain

\- \[x] `\[SEC-05]` Replace Tailwind Play CDN with static local CSS and tighten `script-src 'self'`

\- \[x] `\[SEC-08]` AEAD-encrypt `cf\_tunnel\_token` at rest in MongoDB `bot\_config`

\- \[x] `\[SEC-09]` Replace custom HTML sanitizer with `nh3` (write + read) and drop `\_strip\_html\_comments`

\- \[x] `\[SEC-10]` Add static asset extension allowlist in `serve\_sanitized\_static`

\- \[x] `\[SEC-11]` Require `require\_admin\_step\_up` on `DELETE` blacklist, warn on weak/empty pepper, merge `.env.example`

\- \[x] `\[SEC-12]` Pin `Dockerfile` dependencies/binaries + SHA-256 checks \& env-first `BUILD\_SHA`

\- \[x] `\[SEC-13]` Add attachment magic-byte checks, rate limit/projection on `/api/sessions/search`, harden `.innerHTML`

