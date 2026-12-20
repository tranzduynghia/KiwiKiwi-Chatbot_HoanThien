# KiwiKiwi — Discord Gemini Bot & Web Dashboard

[![License: AGPL v3](https://img.shields.io/badge/License-AGPLv3-blue.svg)](LICENSE)
[![Custom Exception](https://img.shields.io/badge/License-Custom%20Exception-orange.svg)](LICENSE-EXCEPTION.md)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](CONTRIBUTING.md)
[![CI](https://github.com/tranzduynghia/KiwiKiwi-Chatbot_HoanThien/actions/workflows/ci.yml/badge.svg)](https://github.com/tranzduynghia/KiwiKiwi-Chatbot_HoanThien/actions/workflows/ci.yml)

Bot Discord dùng Google Gemini, đi kèm Web Dashboard quản trị bằng FastAPI. Bot, dashboard và các tác vụ nền chạy trong **một tiến trình Python 3.12**; MongoDB Atlas lưu cấu hình, tài khoản quản trị, phiên chat và dữ liệu liên quan khi được cấu hình.

`DISCORD_TOKEN` và `GEMINI_API_KEY` là bắt buộc để chạy bot. `MONGODB_URI` không bắt buộc để khởi động, nhưng cần có nếu muốn dữ liệu và cấu hình được lưu bền vững. Không có MongoDB, một số tính năng lưu trữ/đồng bộ sẽ bị tắt hoặc chỉ tồn tại trong RAM.

## Mục lục

- [Tính năng](#tính-năng)
- [Kiến trúc](#kiến-trúc)
- [Yêu cầu và cài đặt](#yêu-cầu-và-cài-đặt)
- [Cấu hình môi trường](#cấu-hình-môi-trường)
- [Khởi tạo Admin và Discord OAuth2](#khởi-tạo-admin-và-discord-oauth2)
- [Chạy và triển khai](#chạy-và-triển-khai)
- [Dữ liệu MongoDB](#dữ-liệu-mongodb)
- [Bảo mật và giới hạn vận hành](#bảo-mật-và-giới-hạn-vận-hành)
- [Kiểm thử và đóng góp](#kiểm-thử-và-đóng-góp)
- [Giấy phép](#giấy-phép)

## Tính năng

### Discord Bot

- `/ask`: hỏi Gemini với prompt, chọn model hoặc dùng chuỗi model tự động, bật Google Search, mức Thinking và gửi ảnh/PDF. OCR là chế độ riêng cho tệp đính kèm; tệp được kiểm tra kích thước, MIME và chữ ký nội dung trước khi gửi đến Gemini.
- [Time Integration trong /ask](docs/TIME_INTEGRATION.md:1): tra giờ và ngày thực tế, so sánh nhiều múi giờ và quản lý mặc định toàn cục từ Dashboard.
- Model được khám phá từ Gemini Models API, có thể cấu hình tên/tag, ẩn model, model bổ sung và thứ tự fallback. Danh mục runtime được cache và làm mới định kỳ; model lỗi có cooldown.
- Lịch sử trò chuyện theo người dùng được lưu trong MongoDB khi bật lưu trữ. `/session` xem phiên hiện tại; `/refresh` lưu trữ phiên hiện tại và bắt đầu phiên mới.
- `/status` hiển thị trạng thái và thống kê theo quyền Discord. `/config` dành cho Admin để thao tác vòng đời như nạp lại lệnh hoặc soft restart.
- Presence có thể cấu hình từ Dashboard. Chế độ DND là cổng bảo trì; các yêu cầu Discord được kiểm tra Blacklist trước, sau đó DND và đồng thuận ToS.

### Web Dashboard

Dashboard tại `/dashboard` gồm các khu vực giám sát, cấu hình `/ask` và phiên chat, System/OCR Instruction, danh mục model, phân quyền/Blacklist, tìm kiếm phiên đã lưu, Legal CMS, Audit Log và cài đặt bảo mật. Dashboard cũng quản lý Cloudflare Tunnel và định tuyến outbound qua WARP khi các binary/dịch vụ tương ứng khả dụng.

Hỗ trợ đăng nhập bằng tài khoản/mật khẩu và Discord OAuth2. Quyền Dashboard, quyền Admin và quyền dùng `/status` được quản lý riêng theo Discord User ID. Legal CMS quản lý năm trang công khai (`/toslinks`, `/legal`, `/terms`, `/policies`, `/guidelines`) và cơ chế đồng thuận ToS theo phiên bản.

### Hạ tầng và giám sát

- FastAPI/Uvicorn và Discord Bot dùng chung tiến trình asyncio; `/health` và `/api/health` phục vụ health check của nền tảng triển khai.
- Dashboard giám sát uptime, CPU/RAM, Discord, Gemini API, MongoDB Atlas, thống kê sử dụng, model cooldown, Tunnel/WARP và nhật ký quản trị.
- Atlas config watcher nhận thay đổi từ MongoDB; các kho dữ liệu có write-behind đồng bộ RAM lên Atlas khi kết nối khả dụng.
- Memory Watchdog đọc giới hạn bộ nhớ từ cgroup khi có thể, giữ vùng đệm dự phòng 20 MB và khi chạm ngưỡng sẽ ưu tiên đồng bộ dữ liệu chờ trước khi dọn cache không thiết yếu.
- Có thể dùng `cloudflared` Named Tunnel hoặc Quick Tunnel. Docker image cài sẵn `cloudflared`, `wgcf` và `wireproxy`; outbound WARP có thể chuyển về kết nối trực tiếp nếu không hoạt động.

## Kiến trúc

- [`app/main.py`](app/main.py): composition root, đọc cấu hình và lắp ghép dependency.
- [`app/bot/`](app/bot): Discord client, command tree, gate DND/ToS, lifecycle và presence.
- [`app/core/`](app/core): settings, MongoDB, bảo mật, đồng bộ nền, watchdog bộ nhớ, Cloudflare Tunnel, WARP và tiện ích dùng chung.
- [`app/features/`](app/features): các lát cắt chat, auth, config, sessions, models, permissions, legal, audit và monitoring.
- [`app/web/`](app/web): FastAPI app, middleware, trang SPA và phục vụ tài nguyên tĩnh có kiểm tra đường dẫn/đuôi tệp.
- [`static/`](static): SPA, CSS và JavaScript của Dashboard.
- [`templates/`](templates): các template/partial được lưu cùng dự án; runtime hiện phục vụ shell SPA trong [`static/spa/`](static/spa/).
- [`tests/`](tests): pytest, gồm test unit/async và các kiểm thử bảo mật.

## Yêu cầu và cài đặt

1. Python 3.12.
2. Discord Application/Bot có token và quyền cài slash commands vào server cần dùng.
3. Google Gemini API key.
4. MongoDB Atlas URI nếu cần lưu bền vững cấu hình, tài khoản Dashboard, phiên chat và dữ liệu quản trị.

Tạo virtual environment và cài dependencies:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Ứng dụng **không tự đọc tệp `.env`**. Hãy đặt biến môi trường trong shell hoặc cấu hình ở dịch vụ triển khai. Ví dụ PowerShell cho phiên hiện tại:

```powershell
$env:DISCORD_TOKEN = "<discord-bot-token>"
$env:GEMINI_API_KEY = "<gemini-api-key>"
$env:MONGODB_URI = "mongodb+srv://<user>:<password>@<cluster>/..."
$env:MONGODB_DB = "gemini_bot"
$env:SESSION_SECRET = "<chuỗi-ngẫu-nhiên-ít-nhất-32-ký-tự>"
python bot.py
```

Sinh secret ngẫu nhiên bằng lệnh sau rồi lưu kết quả vào secret store, không commit vào Git:

```powershell
python -c "import secrets; print(secrets.token_hex(32))"
```

Trong PowerShell, các biến `$env:` chỉ tồn tại trong phiên shell hiện tại. Trên Linux/macOS, đặt tương đương bằng `export TEN_BIEN=...`. [`_.env.example`](./_.env.example) là tệp tham khảo; bản thân ứng dụng không nạp tệp này.

Mặc định Dashboard nghe tại `http://localhost:10000`; cổng có thể đổi bằng `PORT`. Endpoint health check là `http://localhost:10000/health`.

## Cấu hình môi trường

Các biến dưới đây được đọc từ môi trường khi khởi động. Một số cấu hình bot cũng có thể được thay đổi trong Dashboard và lưu vào Atlas; giá trị môi trường chủ yếu cung cấp mặc định ban đầu.

### Cốt lõi và Gemini

| Biến | Mặc định / yêu cầu | Ý nghĩa |
|---|---|---|
| `DISCORD_TOKEN` | Bắt buộc | Token đăng nhập Discord Bot. |
| `GEMINI_API_KEY` | Bắt buộc | API key cho Gemini. |
| `MONGODB_URI` | Tuỳ chọn về mặt khởi động | MongoDB Atlas URI. Không đặt biến này sẽ tắt lưu cấu hình động và phiên chat vào Atlas. |
| `MONGODB_DB` | `gemini_bot` | Tên database. |
| `PORT` | `10000` | Cổng Dashboard và health check. |
| `GUILD_ID` | Không đặt | Đồng bộ slash command vào một server để thử nghiệm; bỏ trống để sync global. |
| `GEMINI_API_VERSION` | Mặc định SDK | Phiên bản API Gemini, ví dụ `v1beta`. |
| `GEMINI_BASE_URL`, `CF_AIG_TOKEN` | Không đặt | Tuỳ chọn định tuyến Gemini qua một gateway; token chỉ dùng nếu gateway cần xác thực Cloudflare AI Gateway. |
| `SYSTEM_PROMPT`, `OCR_INSTRUCTION` | Prompt tích hợp sẵn | System/OCR Instruction mặc định khi tạo cấu hình ban đầu. Giữ riêng biệt với prompt người dùng. |
| `USER_COOLDOWN`, `MAX_CONCURRENT`, `MAX_FILE_MB` | `5`, `2`, `10` | Cooldown mỗi người, số request song song và giới hạn tệp cấu hình ban đầu. Tệp có hard cap 25 MB. |
| `GEMINI_TIMEOUT_SECONDS`, `MAX_RETRIES` | `170`, `3` | Timeout/retry ban đầu cho `/ask`; runtime còn áp dụng deadline cho toàn lượt gọi. |
| `DEFAULT_TEXT_MODEL`, `AUTO_MODEL_CHAIN`, `AUTO_LAST_MODEL` | Để trống / mặc định tích hợp | Chọn model ưu tiên và chuỗi model tự động. |
| `HIDDEN_MODELS`, `HIDE_PRO_MODELS`, `EXTRA_MODELS`, `MODEL_REFRESH_HOURS` | Danh sách mặc định, ẩn Pro, refresh `6` giờ (runtime tối đa 30 phút) | Điều khiển gợi ý và cập nhật model catalog; TTL catalog hiện tại giới hạn chu kỳ refresh ở 30 phút. |

### Phiên chat và thống kê

| Biến | Mặc định | Ý nghĩa |
|---|---:|---|
| `SESSION_IDLE_HOURS` | `2` | Thời gian không hoạt động trước khi phiên được lưu trữ. |
| `SESSION_MAX_TURNS` | `500` | Số lượt tối đa trước khi tạo phiên mới. |
| `MAX_HISTORY_MESSAGES` | `20` | Số tin nhắn gần nhất dùng làm ngữ cảnh Gemini. |
| `MAX_HISTORY_CHARS` | `24000` | Ngân sách ký tự lịch sử gửi vào Gemini. |
| `MAX_STORED_CHARS` | `4000` | Giới hạn ký tự lưu cho mỗi tin nhắn. |
| `SWEEP_MINUTES` | `5` | Chu kỳ quét/lưu trữ phiên hết hạn. |
| `RAM_LIMIT_MB` | Tự dò | Tuỳ chọn ghi đè giới hạn RAM hiển thị trên `/status`; không thay đổi giới hạn thật của container. |
| `MONGODB_QUOTA_MB` | `512` | Mốc quota dùng để hiển thị thống kê, không cấu hình quota MongoDB thực tế. |

### Dashboard, phiên đăng nhập và bootstrap quyền

| Biến | Mặc định / yêu cầu | Ý nghĩa |
|---|---|---|
| `SESSION_SECRET` | Khuyến nghị đặt ổn định, ngẫu nhiên ≥32 ký tự | Ký cookie phiên. Nếu bỏ trống, ứng dụng sinh khóa tạm và phiên đăng nhập mất hiệu lực sau restart. |
| `CONFIG_ENCRYPTION_KEY` | Tuỳ chọn; nếu bỏ trống dùng `SESSION_SECRET` | Khóa ổn định để mã hóa Cloudflare Tunnel token trước khi lưu. Không đổi khóa nếu chưa có kế hoạch chuyển đổi ciphertext. |
| `PASSWORD_PEPPER` | Khuyến nghị đặt ổn định, ngẫu nhiên ≥32 ký tự | HMAC-SHA256 tiền băm mật khẩu trước `scrypt`; không lưu vào MongoDB. |
| `SESSION_MAX_AGE_SECONDS` | `86400` (24 giờ) | Tuổi cookie; được giới hạn trong khoảng 300–604800 giây. |
| `SESSION_COOKIE_SECURE` | `auto` | Tuỳ chọn ép chính sách Secure cookie; chỉ tắt cho môi trường HTTP loopback phát triển. HTTPS vẫn giữ Secure. |
| `DASHBOARD_PUBLIC_URL` | Không đặt | URL public không có dấu `/` cuối; dùng để xác định callback OAuth và host hợp lệ. |
| `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET` | Cần khi bật Discord OAuth | Thông tin OAuth2 của Discord Application. |
| `DISCORD_REDIRECT_URI` | Tự suy ra từ public URL | Ghi đè callback OAuth nếu cần; phải khớp chính xác cấu hình Discord Developer Portal. |
| `INITIAL_ADMIN_USERNAME`, `INITIAL_ADMIN_PASSWORD` | Không đặt | Tạo tài khoản Admin ban đầu khi `dashboard_users` chưa có tài khoản. Chỉ dùng bootstrap; xác minh đã ghi Atlas rồi gỡ secret. |
| `INITIAL_ADMIN_DISCORD_IDS` | Không đặt | Discord ID được seed quyền Admin/Dashboard/status khi collection quyền còn trống. |
| `STATUS_ALLOWED_IDS` | Không đặt | Danh sách ID seed quyền status; **nếu `INITIAL_ADMIN_DISCORD_IDS` rỗng, code hiện tại dùng danh sách này làm danh sách Admin thay thế**. Chỉ đặt ID tin cậy và cấu hình danh sách Admin rõ ràng. |
| `ADMIN_DISCORD_ID` | Không đặt | Discord ID Admin bổ sung được phép vượt khóa DND; hỗ trợ danh sách phân tách bằng dấu phẩy/khoảng trắng. |

### Cloudflare Tunnel, proxy và WARP

| Biến | Mặc định / yêu cầu | Ý nghĩa |
|---|---|---|
| `CF_TUNNEL_TOKEN` hoặc `CLOUDFLARE_TUNNEL_TOKEN` | Không đặt | Token cho Named Tunnel. Token được validate và truyền cho subprocess qua environment thay vì argv. |
| `TUNNEL_TOKEN` | Không đặt; Docker entrypoint | Biến riêng của entrypoint: khi đặt, Docker khởi chạy thêm `cloudflared` trực tiếp. Tránh bật đồng thời với Tunnel do Dashboard quản lý nếu không chủ ý chạy hai tiến trình Tunnel. |
| `CF_TUNNEL_MODE` | `named` | `named` hoặc `quick`. Quick Tunnel không cần token; chế độ được quản lý từ cấu hình Tunnel. |
| `CF_TUNNEL_ENABLED` | Tự suy ra | Bật Tunnel lúc khởi động; nếu không đặt, Named bật khi có token, Quick bật khi đặt rõ `CF_TUNNEL_MODE=quick`. |
| `CF_TUNNEL_ONLY` | `false` | Seed chế độ chặn truy cập trực tiếp, chỉ chấp nhận Cloudflare qua reverse proxy tin cậy; `/health` vẫn được miễn kiểm tra này. |
| `TRUST_PROXY_HEADERS` | `false` | Cho phép áp dụng các proxy header từ peer nằm trong dải tin cậy. |
| `TRUSTED_PROXY_IPS` | Loopback | Danh sách IP/CIDR reverse proxy tin cậy, phân tách bằng dấu phẩy hoặc khoảng trắng. Không thêm dải rộng nếu chưa kiểm soát được proxy. |
| `CLOUDFLARE_TUNNEL_SECRET_HEADER`, `CLOUDFLARE_TUNNEL_SECRET_VALUE` | Không đặt | Cặp header bí mật tuỳ chọn để xác minh request Cloudflare/reverse proxy. |
| `OUTBOUND_PROXY_URL` | Không đặt | Proxy outbound tuỳ chỉnh cho Discord và Gemini khi Gemini không được cấu hình qua `GEMINI_BASE_URL`. MongoDB Atlas vẫn kết nối TLS trực tiếp. |
| `WARP_OUTBOUND_ENABLED` hoặc `WARP_ENABLED` | `true` | Bật/tắt định tuyến outbound WARP; biến đầu tiên được ưu tiên. Nếu WARP không khả dụng, ứng dụng có thể fallback Direct. |
| `WARP_PROXY_PORT` | `40000` | Cổng SOCKS5 loopback của wireproxy. |
| `WARP_LICENSE_KEY` hoặc `WGCF_LICENSE_KEY` | Không đặt | WARP+ license tuỳ chọn; chỉ cần cho luồng cập nhật license của `wgcf`. Không đặt token vào README, Git hoặc log. |
| `WARP_STATE_DIR`, `WARP_HTTP_PROXY_PORT` | `/var/lib/warp-proxy`, không bật | Tuỳ chọn vị trí trạng thái WARP và cổng HTTP proxy loopback nếu sử dụng. |
| `CF_ZONE_ID`, `CF_API_TOKEN` | Không đặt | Tuỳ chọn quyền purge cache Cloudflare cho các trang Legal khi Admin cập nhật nội dung. |

## Khởi tạo Admin và Discord OAuth2

### Tài khoản Admin đầu tiên

Có thể seed Admin bằng biến môi trường hoặc dùng CLI. CLI yêu cầu MongoDB Atlas và lấy mật khẩu an toàn qua prompt nếu không truyền `--password`:

```powershell
python init_admin.py --username admin --discord-id 123456789012345678
```

Đặt lại mật khẩu tài khoản hiện có bằng lệnh sau; CLI sẽ hỏi mật khẩu nếu không cung cấp trên command line:

```powershell
python init_admin.py --username admin --reset-password
```

Không giữ `INITIAL_ADMIN_PASSWORD` trong môi trường chạy lâu dài. Sau khi bootstrap, xác nhận tài khoản/permissions được lưu trong Atlas và xoá các biến bootstrap khỏi secret store.

### Đăng nhập Discord OAuth2

1. Tạo OAuth credentials tại [Discord Developer Portal](https://discord.com/developers/applications), mục **OAuth2**.
2. Đặt `DASHBOARD_PUBLIC_URL`, `DISCORD_CLIENT_ID` và `DISCORD_CLIENT_SECRET`.
3. Thêm callback `https://<domain>/auth/discord/callback` vào danh sách Redirects. Local mặc định là `http://localhost:10000/auth/discord/callback`.
4. Cấp quyền Dashboard cho Discord User ID đó trong `discord_permissions`. OAuth không tự cấp quyền chỉ vì người dùng thuộc server của bot.

## Chạy và triển khai

### Chạy local

Sau khi đặt biến môi trường, chạy:

```powershell
python bot.py
```

Truy cập Dashboard tại `http://localhost:10000` hoặc health check tại `http://localhost:10000/health`. Nếu đổi `PORT`, cập nhật đồng thời port mapping của nền tảng/container.

### Docker

Image dùng Python 3.12, cài các binary mạng cần thiết, và chạy ứng dụng dưới user không phải root:

```powershell
docker build -t kiwikiwi-bot .
docker run --name kiwikiwi-bot --restart unless-stopped -p 10000:10000 --env-file .env kiwikiwi-bot
```

`--env-file` của Docker truyền biến môi trường cho container; đây là hành vi của Docker, không phải ứng dụng tự nạp `.env`. Entry point hiện thử tạo WARP profile và chạy `wireproxy` khi các binary có sẵn; `WARP_OUTBOUND_ENABLED` điều khiển việc ứng dụng định tuyến Discord/Gemini qua WARP, không tắt bước bootstrap đó. Lưu trạng thái `/var/lib/warp-proxy` vào volume nếu cần giữ trạng thái WARP qua lần tạo lại container. Nền tảng chạy container phải cho phép outbound tới Discord, Gemini và MongoDB Atlas.

Lưu ý: luồng `TUNNEL_TOKEN` trong [`docker-entrypoint.sh`](docker-entrypoint.sh) truyền token trực tiếp bằng tham số `cloudflared --token`; chỉ bật nếu bạn chấp nhận đặc tính này trên host. Luồng Tunnel được quản lý bởi ứng dụng dùng `CF_TUNNEL_TOKEN` và truyền token qua environment của subprocess.

### Slash commands

Mặc định các slash command được sync global và Discord có thể mất vài phút để cập nhật. Đặt `GUILD_ID` để sync vào một server trong lúc thử nghiệm. Lệnh hiện có: `/ask`, `/session`, `/refresh`, `/status` và `/config` (Admin).

## Dữ liệu MongoDB

Khi `MONGODB_URI` được cấu hình, ứng dụng sử dụng các collection sau trong `MONGODB_DB`:

| Collection | Nội dung |
|---|---|
| `bot_config` | Cấu hình động toàn cục, prompt, model, presence, tunnel và thiết lập ToS. |
| `dashboard_users` | Tài khoản/mật khẩu Dashboard, hash và phiên bản tài khoản. |
| `discord_permissions` | Vai trò Admin, quyền Dashboard và quyền `/status` theo Discord ID. |
| `discord_blacklist` | Discord ID bị chặn và lý do. |
| `sessions`, `archives` | Phiên đang hoạt động và hội thoại được lưu trữ. |
| `bot_metrics` | Thống kê sử dụng và thông tin branding runtime. |
| `audit_logs` | Sự kiện quản trị, thay đổi cấu hình và sự kiện hệ thống. |
| `admin_login_history` | Lịch sử đăng nhập/từ chối; collection có TTL 90 ngày. |
| `legal_documents` | Nội dung các trang Legal CMS. |
| `tos_acceptances` | Phiên bản ToS người dùng đã chấp thuận. |

Các cập nhật được stage trong RAM và đồng bộ nền khi Atlas kết nối. Nếu tiến trình dừng đột ngột trước khi hàng đợi được flush, thay đổi đang chờ có thể chưa được lưu; đây không phải hệ thống giao dịch bền vững thay cho MongoDB.

## Bảo mật và giới hạn vận hành

- Mật khẩu Dashboard được băm bất đồng bộ bằng `scrypt` với salt ngẫu nhiên (`N=16384, r=8, p=1`); `PASSWORD_PEPPER` bổ sung HMAC-SHA256 trước khi băm. Số phép băm đồng thời bị giới hạn để giảm tải RAM. Đăng nhập có rate limit.
- Cookie Dashboard được ký; CSRF được kiểm tra tập trung trên `POST`, `PUT`, `PATCH`, `DELETE`, bao gồm logout. Middleware kiểm tra `Origin`/`Host`, chặn `Origin: null` và giới hạn body của `POST`, `PUT`, `PATCH` ở 256 KiB.
- Quyền được kiểm tra theo route/role. Các mục mặc định cần Step-up gồm phân quyền, phiên và trang nháp; thiết lập Dashboard luôn yêu cầu Step-up. Step-up là grant ngắn hạn riêng, không thay thế cookie đăng nhập chính.
- Khi bật `tunnel_only_inbound`, request ngoài `/health` cần đi qua peer thuộc dải proxy tin cậy và có header Cloudflare hợp lệ (`Cf-Ray` cùng `CF-Connecting-IP`); nếu cấu hình secret header, nó cũng phải khớp. Chỉ gửi header Cloudflare từ client không đáng tin không đủ để trở thành proxy tin cậy.
- Chỉ tin `CF-Connecting-IP` từ loopback hoặc khi cặp header secret hợp lệ. Cấu hình sai `TRUSTED_PROXY_IPS` có thể khiến chặn Tunnel/proxy không hoạt động như mong muốn.
- Cloudflare Tunnel token được lưu dưới dạng AES-256-GCM (`enc:v1:`) khi có `CONFIG_ENCRYPTION_KEY` hoặc `SESSION_SECRET`. Giữ khóa ổn định và backup an toàn; không có khóa cấu hình thì ghi token mới bị từ chối. Hệ thống còn hỗ trợ đọc dữ liệu plaintext cũ.
- OpenAPI/Swagger bị tắt. Legal HTML được sanitize bằng `nh3`; static assets có kiểm tra root path và allowlist. Câu trả lời Gemini của `/ask` gửi với mentions bị vô hiệu hóa; không xem đây là bảo đảm chung cho mọi phản hồi của Discord.
- Audit/log có cơ chế lọc một số trường bí mật, nhưng không thay thế quy trình quản lý secret hoặc rà soát dữ liệu ứng dụng. Không đưa token, URI có mật khẩu hay dữ liệu cá nhân vào log/issue công khai.
- Memory Watchdog dùng giới hạn cgroup nếu có, kích hoạt ở khoảng 90% giới hạn bộ nhớ nhận diện được, flush dữ liệu chờ trong giới hạn thời gian rồi dọn cache. Giới hạn thật và ngưỡng thực tế phụ thuộc môi trường/container; watchdog không thể bảo đảm tránh mọi OOM.

## Kiểm thử và đóng góp

Cài dependencies kiểm thử và chạy pytest:

```powershell
pip install -r requirements.txt -r requirements-dev.txt
pytest -v
```

Chạy test bằng credentials giả/mock, không dùng dịch vụ production. Test pass không xác nhận cấu hình OAuth, firewall, proxy, Atlas hoặc chính sách Cloudflare của môi trường triển khai.

Nếu chỉnh sửa Tailwind class trong SPA/JavaScript, build lại CSS tĩnh trước khi commit:

```powershell
npx tailwindcss@3 -i static/css/tailwind.input.css -o static/css/tailwind.css --minify
```

Xem [CONTRIBUTING.md](CONTRIBUTING.md) trước khi gửi Pull Request.

## Giấy phép

Copyright (c) 2026 tranzduynghia. Dự án được cấp phép theo GNU AGPL v3, kèm các điều khoản bổ sung/ngoại lệ trong [LICENSE](LICENSE) và [LICENSE-EXCEPTION.md](LICENSE-EXCEPTION.md).

- Giữ thông báo bản quyền và ghi rõ nguồn gốc dự án khi fork/phân phối; không dùng tên tác giả hoặc dự án để ám chỉ endorsement, tài trợ hay liên kết chính thức.
- Ngoại lệ file-level chỉ áp dụng cho phân phối độc lập không vận hành như dịch vụ mạng; triển khai bản sửa đổi thành dịch vụ công khai vẫn phải đáp ứng yêu cầu cung cấp toàn bộ Corresponding Source theo AGPL §13.
- Phần mềm được cung cấp “AS IS”, “WHERE IS” và “AS AVAILABLE”, không bảo đảm uptime, bảo mật hoặc phù hợp cho một mục đích cụ thể.

Đọc toàn văn các tệp giấy phép trước khi sử dụng, phân phối hoặc triển khai phiên bản đã sửa đổi.
