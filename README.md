# KiwiKiwi Gemini Discord Bot + Web Dashboard (MongoDB Atlas)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPLv3-blue.svg)](./LICENSE)
[![Custom Exception](https://img.shields.io/badge/License-Custom%20Exception-orange.svg)](./LICENSE-EXCEPTION.md)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](./CONTRIBUTING.md)
[![CI][![CI](https://github.com/tranzduynghia/KiwiKiwi-Chatbot_HoanThien/actions/workflows/ci.yml/badge.svg)](https://github.com/tranzduynghia/KiwiKiwi-Chatbot_HoanThien/actions/workflows/ci.yml)

Phiên bản Rust hoá sắp ra mắt, bạn có thể tham khảo ở: https://github.com/tranzduynghia/KiwiKiwi_Canary

Bot Discord AI sử dụng Gemini API kết hợp **Web Dashboard quản trị thời gian thực** (FastAPI + Tailwind CSS tĩnh cục bộ) chạy chung tiến trình bot và đồng bộ hoàn toàn qua **MongoDB Atlas**.

## Tính năng nổi bật

- **Cấu hình động trên MongoDB Atlas**: Cấu hình `/ask`, phiên chat, System Instruction, OCR Instruction, Bot Presence, Cloudflare Tunnel, model Gemini và phân quyền được giữ trong cấu hình ứng dụng và đồng bộ với MongoDB Atlas. Dashboard stage thay đổi trong RAM rồi đồng bộ nền; thay đổi từ Atlas được phát hiện bởi `AtlasConfigWatcher`. Thời điểm áp dụng phụ thuộc vào trạng thái kết nối và việc áp dụng thành công của từng tích hợp; không bảo đảm mọi thay đổi có hiệu lực ngay lập tức.
- **Xác thực kép (Dual Auth) & quản lý phiên**:
  1. Đăng nhập truyền thống bằng **Username & Mật khẩu** (băm bất đồng bộ bằng `scrypt` + random salt, giới hạn đồng thời tránh nghẽn event loop / tràn RAM, hỗ trợ `session_version` thu hồi cookie ngay khi đổi mật khẩu hoặc xóa tài khoản).
  2. **Login with Discord (OAuth2)**: kiểm tra OAuth `state` qua cookie đã ký và chỉ cho phép truy cập nếu Discord User ID có quyền Dashboard hiện hành, không bị blacklist.
  3. **Step-up Auth**: một grant ngắn hạn gắn với tài khoản và SID, có thể yêu cầu lại cho các mục quản trị được khóa. Lệnh khóa thu hồi grant Step-up của SID; đây không phải cơ chế thu hồi cookie phiên đăng nhập chính.
- **Cloudflare Tunnel (`cloudflared`) tích hợp sẵn**:
  - Hỗ trợ cả **Named Tunnel** (truyền token qua biến môi trường cô lập `TUNNEL_TOKEN`, không lộ trên CLI `argv`) và **Quick Tunnel** (`trycloudflare.com`).
  - Tùy chọn `tunnel_only_inbound`: khóa truy cập trực tiếp bằng kiểm tra biên tin cậy reverse proxy (`TRUSTED_PROXY_IPS`) kết hợp đồng thời cả hai header Cloudflare (`Cf-Ray` và `CF-Connecting-IP`) cùng tùy chọn header bí mật nội bộ (luôn giữ mở `/health`).
- **Memory Watchdog (Container 488MB RAM)**: Duy trì vùng đệm dự phòng 20MB và tự động thực thi quy trình 4 bước *Sync-Before-Purge* khi RAM chạm ngưỡng 464MB.
- **Bảo mật**:
  - Các API được bảo vệ theo từng route bằng kiểm tra phiên, vai trò và/hoặc Step-up; các thao tác thay đổi trạng thái đi qua kiểm tra CSRF tập trung. Login có giới hạn thử sai; body HTTP bị giới hạn ở 256 KB. Tài liệu OpenAPI bị tắt; nội dung Legal CMS được làm sạch bằng `nh3`; middleware thêm các HTTP security headers. Các route công khai như đăng nhập, OAuth, health và trang Legal không yêu cầu cùng dependency với các API quản trị.
  - `cf_tunnel_token` được mã hóa AEAD (`AES-256-GCM`, tiền tố `enc:v1:`) trước khi ghi xuống MongoDB Atlas. Cần cấu hình `CONFIG_ENCRYPTION_KEY` hoặc `SESSION_SECRET`; nếu không có khóa, thao tác ghi token bị từ chối. Giữ ổn định khóa mã hóa để đọc dữ liệu đã mã hóa. API có các bộ lọc bí mật và DTO theo quyền, nhưng không nên coi mọi API, HTML hoặc audit event là một cam kết tổng quát rằng mọi dữ liệu nhạy cảm đều bị loại khỏi mọi bề mặt.
  - Step-up là thời hạn nhàn rỗi ngắn, dùng chung trong cùng phiên; các GET polling không gia hạn grant. Các route ghi chịu kiểm tra CSRF, gồm đăng xuất.
- **Giám sát trạng thái trực tiếp & Audit Log**: Online/Offline, Ping Discord, Uptime, RAM container/RSS, CPU, số server, tình trạng Gemini API + chuỗi Auto + cooldown, MongoDB Atlas ping/storage/sessions, tra cứu phiên chat và nhật ký chỉnh sửa `audit_logs`.

## 1. Biến môi trường cần bổ sung (`.env`)

Sao chép `_.env.example` thành `.env` (hoặc cấu hình trong Environment Variables của Northflank/Render):

| Biến môi trường | Bắt buộc | Mô tả |
|---|---|---|
| `DISCORD_TOKEN` | Có | Token của Discord Bot |
| `GEMINI_API_KEY` | Có | API Key của Google Gemini |
| `MONGODB_URI` | Có | Connection string MongoDB Atlas (`mongodb+srv://...`) |
| `MONGODB_DB` | Không | Tên database (mặc định `gemini_bot`) |
| `PORT` | Không | Cổng chạy Web Dashboard & `/health` (mặc định `10000`) |
| `SESSION_SECRET` | Nên đặt | Chuỗi bí mật >= 32 ký tự để ký HMAC-SHA256 cookie phiên. Tạo bằng: `python -c "import secrets; print(secrets.token_hex(32))"` |
| `CONFIG_ENCRYPTION_KEY` | Khuyến nghị | Khóa bí mật mã hóa AEAD (`AES-256-GCM`) cho `cf_tunnel_token` trong MongoDB. Nếu không đặt, ứng dụng dùng `SESSION_SECRET`; phải có ít nhất một trong hai khóa để ghi token. Không đổi khóa khi chưa có kế hoạch chuyển đổi dữ liệu đã mã hóa. |
| `PASSWORD_PEPPER` | Nên đặt | Khóa bí mật tiền băm mật khẩu bằng HMAC-SHA256 trước khi đưa vào `scrypt` (tự động nâng cấp mượt hash cũ khi đăng nhập, không lưu vào MongoDB). Tạo bằng: `python -c "import secrets; print(secrets.token_hex(32))"` |
| `SESSION_MAX_AGE_SECONDS` | Không | Thời hạn cookie phiên tính bằng giây (mặc định `86400` = 24 giờ, kẹp trong `300..604800`) |
| `DASHBOARD_PUBLIC_URL` | Khi dùng OAuth2 | URL công khai của Dashboard (VD: `https://bot.northflank.app`, không có `/` ở cuối) |
| `DISCORD_CLIENT_ID` | Khi dùng OAuth2 | Client ID trong Discord Developer Portal → **OAuth2** |
| `DISCORD_CLIENT_SECRET` | Khi dùng OAuth2 | Client Secret trong Discord Developer Portal → **OAuth2** |
| `DISCORD_REDIRECT_URI` | Tuỳ chọn | Mặc định tự ghép `${DASHBOARD_PUBLIC_URL}/auth/discord/callback` |
| `CF_TUNNEL_TOKEN` / `CLOUDFLARE_TUNNEL_TOKEN` | Không | Token Cloudflare Named Tunnel nạp sẵn lúc khởi động container (khi MongoDB chưa có token đã lưu) |
| `CF_TUNNEL_MODE` | Không | Chế độ Tunnel mặc định: `named` hoặc `quick` (mặc định `named`) |
| `CF_TUNNEL_ONLY` | Không | `true` = bật sẵn khóa `tunnel_only_inbound` (chỉ nhận truy cập qua Cloudflare Tunnel, giữ mở `/health`) |
| `TRUST_PROXY_HEADERS` | Không | `true` = bật sẵn đọc `X-Forwarded-Proto` / `X-Forwarded-For` / `CF-Connecting-IP` từ proxy tin cậy |
| `TRUSTED_PROXY_IPS` | Không | Danh sách IP/CIDR reverse proxy tin cậy cách nhau dấu phẩy (mặc định chỉ loopback `127.0.0.1/8`, `::1/128` cho `cloudflared` nội bộ) |
| `CLOUDFLARE_TUNNEL_SECRET_HEADER` / `CLOUDFLARE_TUNNEL_SECRET_VALUE` | Không | Cặp tên/giá trị header bí mật bổ sung do Cloudflare Transform Rule chèn khi bật `tunnel_only_inbound` |
| `OUTBOUND_PROXY_URL` | Không | Ghi đè URL proxy outbound cho Discord & Gemini SDK (mặc định tự phát hiện WARP tại `socks5h://127.0.0.1:40000`) |
| `WARP_ENABLED` / `WARP_OUTBOUND_ENABLED` | Không | Bật/tắt Cloudflare WARP User-Space Proxy (`127.0.0.1:40000`) khi khởi động container và mặc định trên Dashboard (mặc định `true`, tự động fallback Direct nếu không kết nối được; MongoDB Atlas luôn giữ TLS trực tiếp) |
| `WARP_PROXY_PORT` | Không | Cổng cục bộ của WARP user-space proxy (mặc định `40000`) |
| `WARP_LICENSE_KEY` / `WARP_CONNECTOR_TOKEN` | Tuỳ chọn | License key WARP+ hoặc Zero Trust WARP Connector token (chỉ đọc lúc container khởi động, không bao giờ lưu DB hay lộ qua API) |
| `INITIAL_ADMIN_USERNAME` | Khởi tạo/cứu hộ | Tên tài khoản bootstrap; chỉ cấu hình trong môi trường tin cậy và gỡ sau khi đã xác nhận tài khoản khởi tạo được lưu bền vững. Không dùng thay cho quy trình xác nhận trạng thái Atlas. |
| `INITIAL_ADMIN_PASSWORD` | Khởi tạo/cứu hộ | Mật khẩu bootstrap (tối thiểu 6 ký tự); là bí mật đặc quyền, không giữ lâu dài sau khi khởi tạo đã được xác minh. |
| `INITIAL_ADMIN_DISCORD_IDS` | Khởi tạo lần đầu | Các Discord User ID được seed quyền ban đầu (cách nhau bằng dấu phẩy). Xác nhận danh sách Admin riêng; không giả định danh sách chỉ có quyền Status là Admin Dashboard. |

## 2. Cấu hình Login with Discord (OAuth2)

1. Mở [Discord Developer Portal](https://discord.com/developers/applications) → chọn Application của bot → tab **OAuth2**.
2. Copy **Client ID** và **Client Secret** vào `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`.
3. Ở mục **Redirects**, thêm đúng URL callback:
   - Chạy local: `http://localhost:10000/auth/discord/callback`
   - Deploy Northflank/Render: `https://<domain-cua-ban>/auth/discord/callback`
4. Lưu thay đổi.

## 3. Khởi tạo tài khoản Admin đầu tiên

Bạn có **2 cách** (chọn 1 trong 2):

### Cách 1: Tự động qua biến môi trường `.env` (khuyên dùng khi deploy Northflank/Render)
Đặt 3 biến sau trong `.env` / Secret Group rồi khởi động bot:
```env
INITIAL_ADMIN_USERNAME=admin
INITIAL_ADMIN_PASSWORD=MatKhauManhCuaBan123!
INITIAL_ADMIN_DISCORD_IDS=1240503090185109536
```
Các biến bootstrap là nguồn cấp quyền đặc biệt. Chỉ dùng trong môi trường tin cậy; xác minh tài khoản/quyền đã được ghi và có thể đăng nhập trước khi gỡ các biến khỏi môi trường. Không đưa ví dụ mật khẩu thật vào tệp cấu hình hoặc lịch sử shell.

### Cách 2: Dùng script CLI `init_admin.py` (khi chạy local hoặc muốn reset mật khẩu)
```bash
pip install -r requirements.txt
export MONGODB_URI="mongodb+srv://..."
python init_admin.py --username admin --password "MatKhauManh123!" --discord-id 1240503090185109536
```
Nếu tài khoản đã tồn tại và bạn quên mật khẩu, thêm cờ `--reset-password`:
```bash
python init_admin.py --username admin --password "MatKhauMoi123!" --reset-password
```

## 4. Cấu trúc Collections trên MongoDB Atlas

Bot tự tạo và quản lý các collection sau trong database `MONGODB_DB`:
- `bot_config`: cấu hình động toàn cục (`_id: "global"`) cho `/ask`, phiên chat, System Instruction, Presence, Cloudflare Tunnel và Model Gemini.
- `dashboard_users`: tài khoản đăng nhập truyền thống (mật khẩu mã hóa `scrypt` + `session_version`).
- `discord_permissions`: phân quyền theo từng Discord User ID (`is_admin`, `can_dashboard`, `can_status`).
- `audit_logs`: nhật ký kiểm toán thay đổi cấu hình, phân quyền và sự kiện hệ thống (tự che tuyệt đối mọi trường bí mật).
- `bot_metrics`: ảnh chụp thống kê sử dụng và nhận diện bot (`runtime_snapshot`).
- `sessions` & `archives`: giữ nguyên cấu trúc phiên chat và lưu trữ vĩnh viễn.

## 5. Chạy Local, Kiểm thử & Deploy

```bash
pip install -r requirements.txt
python bot.py
```
Truy cập Web Dashboard tại `http://localhost:10000` (endpoint `/health` vẫn giữ nguyên cho Northflank/Render/UptimeRobot).

Chạy bộ kiểm thử tự động (bao gồm kiểm thử bảo mật):
```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest -v
```

Chạy test trong môi trường cô lập, không dùng credential hoặc dịch vụ production. Các test có thể mock Atlas, Discord, Gemini, Tunnel hoặc WARP; kết quả test không xác nhận cấu hình proxy, firewall, OAuth callback hay chính sách Cloudflare của môi trường triển khai.

Nếu bạn chỉnh sửa class Tailwind trong `templates/` hoặc `static/js/`, biên dịch lại tệp CSS tĩnh trước khi commit:
```bash
npx tailwindcss@3 -i static/css/tailwind.input.css -o static/css/tailwind.css --minify
```
## Contributing

Contributions are welcome via **GitHub Flow**! Please read our [Contributing Guidelines](CONTRIBUTING.md) before submitting a Pull Request (includes our Contributor License Agreement).
## Acknowledgments & Third-Party Libraries

This project uses open-source libraries including `discord.py`, `FastAPI`, `PyMongo`, and `Google GenAI`. See [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md) for the complete list of dependencies, authors, and their respective licenses.
## License & Attribution

Copyright (c) 2026 **tranzduynghia**.

This project is licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** in [LICENSE](LICENSE), subject to the **Additional Terms & File-Level Exception** detailed in [LICENSE-EXCEPTION.md](LICENSE-EXCEPTION.md):

* **Attribution:** If you fork or build upon this project, you must retain the copyright notice and clearly state: *"A Project Forked From KiwiKiwi-Chatbot_HoanThien by tranzduynghia"*.
* **No Endorsement / Sponsorship:** You may not use the author's name or project name to endorse, sponsor, solicit donations, or imply official affiliation.
* **Source Disclosure:** Modifying original files requires disclosing those modified files; deploying a modified version as a network service/bot requires disclosing the complete source code (`AGPL-3.0`).
* **Disclaimer:** Provided **"AS IS"**, **"WHERE IS"**, AND **"AS AVAILABLE"** without warranty of any kind.

See [LICENSE](LICENSE) and [LICENSE-EXCEPTION.md](LICENSE-EXCEPTION.md) for full legal terms.


