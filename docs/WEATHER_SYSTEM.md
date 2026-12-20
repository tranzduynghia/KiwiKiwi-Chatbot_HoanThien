# Weather System — triển khai và vận hành

> Tài liệu này mô tả implementation hiện có trong repository, không phải cam kết về availability hoặc schema hiện hành của dịch vụ ngoài. Các kết quả kiểm thử bên dưới là kết quả đã được báo cáo; tài liệu này không tuyên bố rằng full suite đã pass.

## 1. Phạm vi và trạng thái

Weather System là một vertical slice được lắp ghép trong cùng tiến trình bot/web. Nó hỗ trợ lệnh Discord, các tool thời tiết trong `/ask`, cấu hình global trong Dashboard và override theo Discord guild. Implementation gọi Open-Meteo qua HTTPX; các hành vi của API ngoài chưa được xác minh trực tiếp theo tài liệu hiện hành.

| Trạng thái | Phạm vi |
|---|---|
| **Implemented; earlier focused-tested** | Weather-focused run trước đó báo cáo **36 passed**; Gemini `/ask` focused run trước đó báo cáo **83 passed, 8 warnings**. Cả hai lần chạy đều diễn ra trước các thay đổi behavior/test mới nhất, nên chỉ là kết quả lịch sử, không phải bằng chứng test cho toàn bộ code hiện tại. |
| **Earlier code checks; not evidence for the latest patch** | Các thay đổi trước patch geocoding text-safety mới nhất trong [`commands.py`](../app/features/weather/commands.py:686), [`service.py`](../app/features/weather/service.py:244) và [`gemini_service.py`](../app/features/chat/gemini_service.py:278) đã qua `py_compile` với Python 3.12 và Git whitespace check. Các checks đó không xác minh patch mới hoặc behavior runtime. |
| **Latest geocoding text-safety patch; implemented, not runtime-tested** | Service giới hạn và chuẩn hóa text từ geocoder; regression tests đã được thêm nhưng chưa chạy trong latest run vì không có OS sandbox và `pytest` bị thiếu trong interpreter được dùng. `pytest` có thể sẵn có trong interpreter khác. |
| **Not live-verified** | Chưa xác minh live Open-Meteo API hoặc live Gemini call, gồm cả tổ hợp Google Search với manual tools. Cần deployment smoke test trước khi kết luận tích hợp live-ready. |
| **Not implemented** | Dashboard chưa có user-to-guild mapping hoặc giao diện chọn guild, nên chưa hỗ trợ cài đặt Weather theo từng guild. Dashboard chỉ cấu hình global defaults/policy. |

Không có kết quả nào ở đây chứng nhận full pytest suite pass hoặc xác nhận behavior của thay đổi mới nhất bằng pytest. Patch geocoding text-safety mới chưa được xác minh runtime; `py_compile` và Git whitespace check không thay thế kiểm thử runtime.

## 2. Kiến trúc và điểm nối chính

| Thành phần | Vai trò |
|---|---|
| [`app/main.py`](../app/main.py:212) | Composition root tạo [`httpx.AsyncClient`](../app/main.py:212), [`WeatherService`](../app/features/weather/service.py:239) và [`WeatherConfigRepository`](../app/features/weather/repository.py:249), sau đó truyền các dependency vào Gemini service và container. Không có client weather ẩn được tạo trong feature module. |
| [`app/features/weather/service.py`](../app/features/weather/service.py:239) | Lớp service gọi các endpoint provider theo allowlist; tìm địa điểm, phát hành/kiểm tra opaque location ID, lấy hiện tại/dự báo/chất lượng không khí và chuyển thời gian theo timezone hợp lệ. Ba URL được khai báo tại [`service.py`](../app/features/weather/service.py:45); chúng chưa được live-verified. |
| [`app/features/weather/cache.py`](../app/features/weather/cache.py:1) | Cache TTL có giới hạn số entry; service sở hữu các cache và registry nhưng không sở hữu lifecycle HTTP client. |
| [`app/features/weather/repository.py`](../app/features/weather/repository.py:249) | Đọc/ghi cấu hình global qua [`ConfigService`](../app/features/config/service.py:1) và lưu override guild trong collection [`weather_guild_config`](../app/features/weather/repository.py:26). Khi MongoDB unavailable, override mới chỉ có thể tồn tại trong bounded process-local cache. |
| [`app/features/weather/commands.py`](../app/features/weather/commands.py:623) | Đăng ký `/weather` và group `/weatherconfig`; location do người dùng chọn được geocode rồi mới cấp ID nội bộ. |
| [`app/features/chat/gemini_service.py`](../app/features/chat/gemini_service.py:107) | Khai báo allowlist function cho Gemini; dispatcher kiểm tra feature policy, chứng cứ location trong lời người dùng và opaque ID trước khi gọi service. |
| [`app/features/config/router.py`](../app/features/config/router.py:142) | Các API Weather cho Dashboard; projection được redacted và không nhận scope guild. |
| [`static/spa/dashboard.html`](../static/spa/dashboard.html:1244) và [`static/js/features/config/weatherConfig.js`](../static/js/features/config/weatherConfig.js:10) | Giao diện Weather Integration trong phần cấu hình `/ask`: tải cấu hình, tìm/chọn địa điểm đã xác minh và lưu mặc định toàn cục. |
| [`app/bot/client.py`](../app/bot/client.py:286) | Hook đăng ký lệnh Discord bằng các dependency từ container; [`close()`](../app/bot/client.py:544) đóng HTTP client khi bot shutdown. |

### Luồng dữ liệu

1. Người dùng nhập địa điểm. Service chuẩn hóa input và truy vấn geocoder qua endpoint cố định; các candidate trả về được giới hạn và lưu như kết quả có thể xác minh.
2. Chỉ candidate trả về từ lần tìm kiếm hợp lệ mới được [`register_location()`](../app/features/weather/service.py:414) cấp ID ngẫu nhiên opaque. Coordinates, timezone và provider URL không được model tự tạo để gọi tool.
3. [`/weather`](../app/features/weather/commands.py:655) hoặc dispatcher của Gemini resolve ID về [`WeatherLocation`](../app/features/weather/schemas.py:38) trong registry bounded trước khi gọi current, forecast hoặc air quality.
4. Weather config global ở nhánh [`weather`](../app/core/settings.py:249) của [`bot_config`](../app/core/settings.py:219); override guild lưu độc lập theo guild. Các giá trị khác nhau được kế thừa theo từng field trong command.

## 3. Sử dụng Discord commands

### [`/weather`](../app/features/weather/commands.py:655)

[`/weather`](../app/features/weather/commands.py:655) có các tham số:

- [`location`](../app/features/weather/commands.py:663): tên thành phố/khu vực hoặc mã bưu chính, tối đa theo range của command. Nếu kết quả geocoding có nhiều candidate, người gọi chọn một kết quả trong selector ephemeral, gắn với user đã gọi.
- [`view`](../app/features/weather/commands.py:664): `current`, `forecast` hoặc `both`; mặc định là `both` theo declaration của command.
- [`unit`](../app/features/weather/commands.py:665): `celsius` hoặc `fahrenheit`; nếu bỏ trống, dùng guild override rồi global default.

Kết quả `/weather` hiển thị công khai trong kênh. Bộ chọn địa điểm trùng tên, thông báo lỗi và phản hồi `/weatherconfig` chỉ hiển thị cho người gọi. Bản tin hiện tại nhóm riêng điều kiện, chất lượng không khí (nếu có dữ liệu) và giờ mặt trời; mỗi ngày dự báo có một mục riêng.

Nếu không truyền `location`, thứ tự vị trí là địa điểm đã đặt cho server, địa điểm mặc định toàn cục trong Dashboard, rồi thành phố dự phòng. Fallback mặc định là TP. Hồ Chí Minh; Admin có thể đổi sang Hà Nội. Thứ tự này **không áp dụng cho địa điểm trong `/ask`**.

### [`/weatherconfig`](../app/features/weather/commands.py:778)

Group [`/weatherconfig`](../app/features/weather/commands.py:778) chỉ chạy trong guild. Các lệnh con:

- [`set_location`](../app/features/weather/commands.py:783): Admin Discord tìm và lưu một location mặc định cho guild; nếu có nhiều candidate thì phải chọn một kết quả.
- [`set_language`](../app/features/weather/commands.py:868): đặt ngôn ngữ override cho guild.
- [`view`](../app/features/weather/commands.py:911): hiển thị effective guild settings hiện hành; nếu guild chưa đặt location, nhãn hiển thị theo cùng thứ tự kế thừa với [`/weather`](../app/features/weather/commands.py:655): global default location rồi global fallback city.
- [`reset`](../app/features/weather/commands.py:961): xóa override guild để trở lại global defaults.

Các lệnh thay đổi yêu cầu quyền Administrator của Discord và kiểm tra lại quyền trước khi ghi. Những slash commands này vẫn đi qua maintenance/ToS gates theo lifecycle hiện tại. Chúng không yêu cầu Dashboard Step-up Auth; Step-up áp dụng cho thao tác ghi từ Dashboard.

Các embed thời tiết giới hạn văn bản từng component và áp dụng một ngân sách tổng bảo thủ nội bộ để giảm nguy cơ payload quá lớn. Đây là giới hạn triển khai của ứng dụng, không phải xác nhận tài liệu Discord hiện hành.

## 4. Dashboard Weather và API

Trong Dashboard, mở **Cấu hình [`/ask`](../app/features/chat/commands.py:223) → Weather Integration**. Section này điều khiển:

- Bật/tắt weather tools trong `/ask` và bật riêng current, forecast, air quality.
- Ngôn ngữ mặc định, nhiệt độ, số ngày forecast, global fallback city.
- Global default location cho `/weather` (có thể xóa để trở lại fallback city).

Quản trị viên có thể xem cấu hình ngay khi mở tab. Chọn **Xác thực để chỉnh sửa** trước khi thay đổi hoặc tìm địa điểm. Chọn một kết quả tìm kiếm chỉ xác minh địa điểm; bấm **Lưu Weather Integration** để áp dụng.

**Phạm vi quan trọng:** Dashboard chỉ lưu global defaults/policy. Không có mapping từ Dashboard user sang Discord guild hoặc giao diện chọn guild; router từ chối query parameter `guild_id`. Repository có các trường override guild cho location, language, unit và forecast-days, nhưng `/weatherconfig` hiện chỉ có lệnh đặt location và language. Không có setter guild cho unit hoặc forecast-days trong slash commands. Lệnh [`/weather`](../app/features/weather/commands.py:686) vẫn cho phép chọn unit riêng theo từng request. Global toggle của `/ask` không tắt lệnh standalone `/weather`.

| Method / endpoint | Tác dụng trong implementation | Quyền |
|---|---|---|
| [`GET /api/config/weather`](../app/features/config/router.py:142) | Trả projection đã redacted của global weather config; response đặt [`Cache-Control: no-store`](../app/features/config/router.py:152). | Admin |
| [`PUT /api/config/weather`](../app/features/config/router.py:155) | Ghi một phần global policy/defaults qua repository và ConfigService. | Admin + Step-up Auth |
| [`POST /api/config/weather/location-search`](../app/features/config/router.py:195) | Tìm location, trả tối đa 10 candidate đã redacted; lựa chọn được giữ bounded, phía server và có thời hạn. | Admin + Step-up Auth |
| [`POST /api/config/weather/location-resolve`](../app/features/config/router.py:231) | Dùng candidate token đã lưu phía server để đăng ký một location và trả opaque service ID. | Admin + Step-up Auth |

Các endpoint không được tài liệu này mở rộng thành request/response schema mới. Whitelist payload hiện nằm trong [`app/features/config/schemas.py`](../app/features/config/schemas.py:76); tọa độ hoặc [`guild_id`](../app/features/config/router.py:76) không phải dữ liệu client được chấp nhận trong global update payload.

CSRF được kiểm tra tập trung trên `POST`, `PUT`, `PATCH` và `DELETE`, gồm cả logout. Middleware kiểm tra Origin/host, từ chối `Origin: null` hoặc origin không khớp và yêu cầu CSRF token hợp lệ; do đó các POST/PUT Weather không phải endpoint ngoại lệ. Chi tiết nằm trong [`app/web/app.py`](../app/web/app.py:290).

## 5. Gemini tools trong `/ask`

Gemini sử dụng manual function declarations trong luồng Generate Content hiện có; không có migration SDK/API trong thay đổi Weather. Các tool thời tiết được expose theo từng feature đang bật:

- [`resolve_location`](../app/features/chat/gemini_service.py:119) chỉ nhận địa điểm đã xuất hiện trong nội dung do user viết ở hội thoại hiện tại hoặc trước đó. Nếu chưa có location, [`/ask`](../app/features/chat/commands.py:223) phải hỏi người dùng; **không đọc [`default_location`](../app/core/settings.py:206), không dùng fallback city và không đoán location**.
- Khi geocoding trả đúng một candidate, service phát hành opaque location ID. Khi kết quả mơ hồ, phản hồi làm rõ giữ tối đa 5 candidate labels (tên, administrative area và quốc gia), yêu cầu người dùng chọn địa điểm cụ thể rồi cho Gemini một lượt trả lời cuối không có tool; không gọi current, forecast hoặc air-quality cho kết quả mơ hồ.
- Trước khi giữ candidate, service chuẩn hóa text provider bằng Unicode NFKC, đổi control/format/surrogate characters thành khoảng trắng rồi gộp whitespace. Tên, administrative area và quốc gia bị giới hạn 128 ký tự mỗi trường; country code tối đa 3 ký tự và timezone tối đa 64. Nếu một trường vượt giới hạn, service loại toàn bộ candidate đó trước khi đưa vào geocoding cache hoặc verified-candidate registry; nếu response chỉ có candidate quá dài, service không cache kết quả rỗng. Chi tiết nằm trong [`service.py`](../app/features/weather/service.py:237).
- [`get_current_weather`](../app/features/chat/gemini_service.py:135), [`get_weather_forecast`](../app/features/chat/gemini_service.py:146) và [`get_air_quality`](../app/features/chat/gemini_service.py:160) chỉ nhận ID đã được service cấp, không nhận tọa độ hay URL. ID hết hạn hoặc không được cấp trong registry sẽ bị từ chối. Nếu Gemini bỏ `days` khi gọi forecast, dispatcher đọc `forecast_days` hiện tại từ global Weather Dashboard config; nếu config không hợp lệ/không đọc được, fallback nội bộ là 7 ngày. Số ngày rõ ràng do người dùng yêu cầu được ưu tiên và vẫn phải nằm trong khoảng 1–7.
- Global enable switch cùng các feature flags được đọc khi tạo tool declarations và được kiểm tra lại mỗi lần dispatch. Nếu config/service không sẵn sàng hoặc không đọc được config, weather tools bị fail-closed. Đây là implementation trong [`app/features/chat/gemini_service.py`](../app/features/chat/gemini_service.py:272) và [`app/features/chat/gemini_service.py`](../app/features/chat/gemini_service.py:309).

Gemini-generated replies trong `/ask` tiếp tục theo ngôn ngữ hội thoại/người dùng; trường `weather.language` điều khiển nhãn của lệnh standalone `/weather`, không cấu hình ngôn ngữ của Gemini. Deterministic service-error fallbacks dùng copy cố định của ứng dụng. `forecast_days` đọc bởi `/ask` là global setting. Dashboard chưa có user-to-guild mapping hoặc giao diện chọn guild, nên guild override của `/weatherconfig` không được áp dụng vào `/ask`.

TOS function hiện cũng nằm trong manual allowlist. Local tests không chứng minh rằng live Gemini chấp nhận tổ hợp manual functions với Google Search trong runtime đang deploy.

## 6. Timezone

Timezone trong implementation có hai bước liên quan nhưng không đồng nhất:

1. Khi candidate geocoding được đăng ký, HCMC/Hanoi chỉ nhận timezone cố định [`Asia/Ho_Chi_Minh`](../app/features/weather/repository.py:27) khi country code hoặc country name xác nhận Việt Nam và metadata không mâu thuẫn. Nếu thiếu metadata quốc gia hoặc metadata chỉ ra nước khác, dùng timezone hợp lệ do geocoder cung cấp; nếu timezone đó thiếu/không hợp lệ thì từ chối đăng ký với lỗi rõ ràng, không đoán theo timezone host hay mặc định Việt Nam.
2. Các request dữ liệu thời tiết gửi tham số [`timezone=auto`](../app/features/weather/service.py:509); parser dùng timezone hợp lệ trong response của provider để parse timestamp. Response thiếu hoặc chứa timezone không hợp lệ bị xem là payload lỗi; không chuyển qua timezone máy chủ để đoán giờ.

Global fallback city được chuẩn hóa riêng và repository yêu cầu timezone [`Asia/Ho_Chi_Minh`](../app/features/weather/repository.py:27). Có [`tzdata`](../requirements.txt:6) trong dependencies không tự chứng minh timezone database hoạt động trên Docker/runtime cụ thể; kiểm tra timezone trên đúng image là một phần deployment smoke test.

## 7. HTTP client, cache, timeout và shutdown

- Composition root tạo một [`httpx.AsyncClient`](../app/main.py:212) dùng chung với profile timeout mặc định 10 giây, connect 3 giây, read 8 giây, write 5 giây và pool 2 giây. Mỗi request Weather truyền timeout 8 giây cho HTTPX; đây là timeout của HTTPX, không phải deadline wall-clock tổng cho toàn lượt. Service cho phép tối đa 4 request Weather đồng thời và giới hạn response body 512 KiB.
- Client có connection limit 8, tối đa 4 keep-alive connections. Service chỉ sử dụng endpoint cố định trong allowlist, stream body và kiểm tra giới hạn trước khi parse JSON.
- Cache bounded: geocoding 24 giờ; current 10 phút; forecast và air quality 30 phút. Cache dữ liệu tối đa 256 entries cho mỗi cache; registry location đã xác minh tối đa 512 entries và ID có TTL 24 giờ.
- [`WeatherService`](../app/features/weather/service.py:239) không đóng client. Khi bot shutdown qua [`close()`](../app/bot/client.py:544), lifecycle của bot gọi [`aclose()`](../app/bot/client.py:555) cho client weather. Không tạo một client khác trong command hoặc Gemini dispatcher.

Các con số trên là cấu hình trong source hiện tại, không phải xác nhận rate limit hoặc cache policy của Open-Meteo.

## 8. Cài đặt, deploy và smoke test

### Dependency và cấu hình

Weather không thêm biến môi trường, Open-Meteo API key hoặc dependency mới. App vẫn dùng các biến hiện có như [`DISCORD_TOKEN`](../README.md:105) và [`GEMINI_API_KEY`](../README.md:106); config Weather được lưu trong MongoDB/config service. Dependency floor hiện vẫn nằm trong [`requirements.txt`](../requirements.txt:1), gồm [`discord.py>=2.4.0`](../requirements.txt:1), [`google-genai>=3.2.0`](../requirements.txt:2), [`tzdata`](../requirements.txt:6) và [`httpx[socks]>=0.27.0`](../requirements.txt:10); không xem các lower bound này là phiên bản đã resolve trong Docker/CI.

Tạo môi trường Python 3.12 theo hướng dẫn repository, sau đó cài runtime và test dependencies:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt -r requirements-dev.txt
```

README mô tả các secrets hiện có và quy trình chạy local tại [`README.md`](../README.md:60). Weather không yêu cầu thêm env value ngoài cấu hình app sẵn có. Nếu không có MongoDB, các global/guild changes có thể không bền vững theo cơ chế lưu trữ hiện có.

### Docker deploy

Docker image hiện dùng Python 3.12 và cài dependencies từ [`requirements.txt`](../requirements.txt:1), theo [`Dockerfile`](../Dockerfile:1). Build và chạy theo hướng dẫn repository:

```powershell
docker build -t kiwikiwi-bot .
docker run --name kiwikiwi-bot --restart unless-stopped -p 10000:10000 --env-file .env kiwikiwi-bot
```

Không đưa secret vào Git hoặc tài liệu. Nền tảng phải cho phép outbound HTTP(S) tới dịch vụ thời tiết cùng outbound Discord/Gemini/MongoDB theo cấu hình app.

### Deployment smoke test — bắt buộc trước khi kết luận live-ready

Do không có xác minh network/live API trong research, chạy các bước sau trên deployed runtime (ưu tiên đúng Python 3.12 image):

1. Xác nhận bot đăng nhập, slash commands đã sync và `Asia/Ho_Chi_Minh` khởi tạo được trong runtime.
2. Trong guild thử `/weather` với một location cụ thể, lần lượt current/forecast/both; kiểm tra response từ provider và xử lý lỗi timeout/unavailable. Thử một tên mơ hồ để xác nhận selector hoạt động.
3. Dùng Discord Admin chạy `/weatherconfig view`, đặt location bằng `set_location`, xác nhận `/weather` không truyền location dùng override; chạy `reset` để kiểm tra kế thừa global defaults.
4. Đăng nhập Dashboard bằng Admin. Nếu session chưa có Step-up grant hợp lệ, xác thực Step-up trước các thao tác search/resolve/save. Mở Weather Integration, tìm và chọn location, rồi lưu. Xác nhận UI báo global default/policy; đây không phải kiểm tra guild override.
5. Trong `/ask`, hỏi thời tiết cho một thành phố được nêu rõ trong câu hỏi và kiểm tra dữ liệu được trả về. Sau đó hỏi chung chung không nêu location, xác nhận bot hỏi lại thay vì dùng global default/fallback. Thử tắt từng feature để xác nhận enforcement.

Đây là kiểm thử môi trường triển khai và provider thật; kết quả không thể suy ra từ offline unit tests.

## 9. Kiểm thử và giới hạn kết quả hiện có

### Lệnh focused để chạy lại sau khi cài pytest

Chạy các lệnh dưới đây trong Python 3.12 environment có pytest. Regression tests cho giới hạn text geocoding mới đã được thêm nhưng chưa chạy trong latest run: không có OS sandbox, và `pytest` bị thiếu trong interpreter được dùng (pytest availability có thể khác theo interpreter). Vì vậy, các lệnh này là hướng dẫn chạy lại, không phải nguồn của kết quả lịch sử bên dưới:

```powershell
python -m pytest -q tests/test_weather_dashboard_api.py tests/test_weather_config_repository.py tests/test_weather_service.py tests/test_weather_commands.py
python -m pytest -q tests/test_gemini_weather_tools.py
```

Để kiểm tra cú pháp lại cho các module có thay đổi gần nhất, dùng lệnh sau trong Python 3.12. Lệnh này không chạy test hoặc xác minh behavior:

```powershell
py -3.12 -m py_compile app/features/weather/commands.py app/features/weather/service.py app/features/chat/gemini_service.py
```

Chạy toàn bộ suite chỉ sau khi chọn đúng Python 3.12 và chấp nhận mức sử dụng tài nguyên của repository:

```powershell
python -m pytest -q
```

### Kết quả lịch sử và giới hạn của lần cập nhật mới nhất

- Weather-focused run trước đó báo cáo **36 passed**, trước các thay đổi behavior/test mới nhất. Đây không phải kết quả focused pytest mới nhất.
- Gemini-focused run trước đó báo cáo **83 passed, 8 warnings**, cũng trước các thay đổi behavior/test mới nhất. Không tính hai kết quả lịch sử này là test evidence cho code hiện tại.
- Các thay đổi trước patch geocoding text-safety mới nhất trong [`commands.py`](../app/features/weather/commands.py:686), [`service.py`](../app/features/weather/service.py:244) và [`gemini_service.py`](../app/features/chat/gemini_service.py:278) đã qua Python 3.12 `py_compile` và Git whitespace check. Patch geocoding mới đã được implement và regression tests đã được thêm, nhưng latest run không thực thi tests do không có OS sandbox và `pytest` bị thiếu trong interpreter được dùng; patch này chưa được runtime-test.
- Regression run rộng hơn trước đó, gồm 12 test files, báo cáo **106 passed, 10 failed**. Giữ kết quả này như số liệu lịch sử, không phải bằng chứng cho code mới nhất hoặc tuyên bố full suite pass.
- Báo cáo full-suite trước đó ghi nhận tiến trình dừng ở khoảng **55%**; suite không hoàn tất và không có kết luận pass.

Không tuyên bố suite xanh. Không gộp các focused pass lịch sử thành kết quả test cho code mới nhất; `py_compile` không xác minh runtime behavior, và mock/offline tests không chứng minh API live hoạt động.

## 10. Tài liệu bên ngoài và giới hạn xác minh

[`WEATHER_TECHNICAL_RESEARCH.md`](WEATHER_TECHNICAL_RESEARCH.md:1) ghi nhận network tool không khả dụng để xác minh live tài liệu Open-Meteo, Python `zoneinfo` và Discord/`discord.py`. Vì vậy không có claim ở đây về field schema hiện hành, postcode coverage, quota/rate limit, provider terms/attribution, Discord public limits hoặc phiên bản dependency mới nhất. URL dưới đây chỉ là điểm tham khảo; **tất cả đều chưa được xác minh live trong research/implementation report**:

- Open-Meteo geocoding docs — **UNVERIFIED**: <https://open-meteo.com/en/docs/geocoding-api>
- Open-Meteo forecast docs — **UNVERIFIED**: <https://open-meteo.com/en/docs>
- Open-Meteo air-quality docs — **UNVERIFIED**: <https://open-meteo.com/en/docs/air-quality-api>
- Python `zoneinfo` docs — **UNVERIFIED**: <https://docs.python.org/3/library/zoneinfo.html>
- `discord.py` interactions docs — **UNVERIFIED**: <https://discordpy.readthedocs.io/en/stable/interactions/api.html>
- Google Gen AI SDK function-calling README URL được research handoff cung cấp, nhưng không được mở lại/live-check trong lượt này — **UNVERIFIED HERE**: <https://github.com/googleapis/python-genai/blob/main/README.md#function-calling>

Không thêm dependency/API key theo suy đoán. Trước khi dựa vào chính sách provider trong production, cần đối chiếu tài liệu chính thức hiện hành và hoàn tất smoke test thực tế.
