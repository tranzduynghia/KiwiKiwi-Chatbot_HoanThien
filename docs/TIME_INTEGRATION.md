# Time Integration trong Discord /ask

## Sử dụng

- «Hôm nay là thứ mấy?» hoặc «Mấy giờ rồi?» dùng múi giờ mặc định (ban đầu là `Asia/Ho_Chi_Minh`). Bot không suy múi giờ từ ngôn ngữ hay lịch sử. Có thể hỏi trực tiếp `UTC`, `UTC+05:30` hoặc một mã như `Asia/Kathmandu`.
- «Thời tiết và mấy giờ ở Sài Gòn?» dùng một địa điểm đã xác minh cho cả hai công cụ. Mỗi câu hỏi chuẩn hóa chỉ tra cứu một địa điểm. Để so sánh nhiều thành phố hay xem giờ trong một nước có nhiều múi giờ, hãy hỏi từng thành phố hoặc múi giờ cụ thể.
- Với tên trùng, nêu tỉnh/bang và quốc gia, ví dụ `Springfield, Illinois, US`. Nếu chưa rõ, bot đưa ra tối đa 5 lựa chọn. Menu chỉ nhận thao tác từ người chạy lệnh và hết hạn sau tối đa 40 giây. Một thành phố nổi trội như London (Anh) hoặc New York (bang New York) có thể được chọn ngay nếu không có định danh khác trong câu hỏi.

Khi bước chuẩn hóa thất bại, bot quay về luồng cũ. Tool ở luồng cũ vẫn có giới hạn tối đa 8 địa điểm và 40 dòng giờ mỗi lượt; luồng chuẩn hóa mới không tự đổi địa điểm nếu Geocoding không tìm thấy kết quả.

## Cấu hình Dashboard

Trong tab **Cấu hình /ask → Time Integration**, admin có thể bật/tắt tool, đặt múi giờ mặc định và chọn nguồn thời gian. Thay đổi cần Step-up Auth, dùng cùng luồng đồng bộ cấu hình lên Atlas và có audit log. Nếu Atlas chưa ghi xong hoặc chưa kết nối, Dashboard báo đã áp dụng trong phiên chạy nhưng chưa lưu bền vững. Đây là cấu hình toàn cục, không ghi đè cấu hình Weather hay cấu hình riêng của server.

## Nguồn dữ liệu và độ chính xác

- Backend Python dùng đồng hồ hệ thống UTC và `zoneinfo`, tương ứng với việc dùng Date và Intl trên JavaScript nhưng không thêm tiến trình Node vào bot. DST và UTC offset được tính cho thời điểm tra cứu, không tra bảng offset tĩnh.
- `tzdata` cung cấp bảng IANA `zone.tab`; CLDR (Babel) cung cấp tên nước và lãnh thổ tiếng Việt/Anh. Tra cứu ngoài danh mục cục bộ dùng Open-Meteo Geocoding (GeoNames) qua client/cache Weather dùng chung. Chỉ một kết quả khớp tên và định danh mới được sử dụng. Dữ liệu geocoding có giới hạn; dùng IANA nếu không tìm được nơi cần hỏi.
- Nguồn `system` không cần mạng để đọc giờ. Tra cứu địa danh chưa có sẵn vẫn có thể cần mạng. Khuyến nghị đồng bộ NTP trên **host chạy bot** (`timedatectl status` trên Linux dùng systemd, hoặc `w32tm /query /status` trên Windows) trước khi triển khai. Container dùng đồng hồ của host; bot không tự thay đổi cấu hình NTP.
- Nguồn tùy chọn `timeapi` dùng duy nhất endpoint `https://timeapi.io/api/Time/current/zone`, gửi một múi giờ IANA đã xác thực qua query params và giới hạn 2 giây. Payload lỗi, sai múi giờ, quá 4 KiB, có thời điểm DST không xác định, hoặc chênh quá 60 giây với đồng hồ máy chủ sẽ bị bỏ qua. Khi đó bot dùng giờ hệ thống và ghi chú trong embed. Mọi dòng chuyển đổi từ cùng một timestamp, không gọi API riêng cho từng thành phố.
- Gemini phân tích câu hỏi hiện tại bằng JSON Schema trước khi bật Function Calling (tối đa 2 lần thử trong 10 giây). Với yêu cầu tra cứu trực tiếp, backend ràng buộc tọa độ hoặc múi giờ đã xác minh, không dùng Google Search thay thế dữ liệu tool. Embed lấy giờ/ngày trực tiếp từ backend. Log theo ID lượt hỏi, không ghi nguyên văn câu hỏi hoặc tên địa điểm. Chưa xác minh độ bao phủ tất cả cách diễn đạt bằng Gemini thật.

## Xác minh triển khai

Chạy `pytest -q tests/test_ask_normalization.py tests/test_world_time.py tests/test_gemini_time_tools.py tests/test_time_dashboard_api.py` và tùy chọn `node tests/time_dashboard_browser.cjs` khi đã cài Playwright và Chromium. Sau khi triển khai, bật Time Integration và kiểm tra trên Discord: câu hỏi so sánh được yêu cầu tách, tên trùng không nổi trội có menu, và câu hỏi kết hợp giờ/thời tiết chỉ xác minh địa điểm một lần. Xác nhận trạng thái đồng bộ NTP, quyền Step-up Dashboard và provider TimeAPI nếu bật. Kiểm thử dùng mock không xác minh các dịch vụ production.
