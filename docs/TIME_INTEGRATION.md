# Time Integration trong Discord /ask

## Sử dụng

- «Hôm nay là thứ mấy?» dùng múi giờ mặc định (ban đầu là `Asia/Ho_Chi_Minh`).
- «Mấy giờ ở Tokyo, London và Sydney?» xem các đồng hồ tại cùng một thời điểm UTC.
- «Mấy giờ ở Mỹ?» trả New York, Chicago, Denver, Los Angeles, Anchorage và Honolulu; embed ghi rõ đây là danh sách tiêu biểu. «Cho xem tất cả múi giờ hiện tại của Mỹ» dùng bảng lãnh thổ của IANA và ghi cờ riêng cho lãnh thổ hải ngoại có múi giờ trong dữ liệu. Có thể yêu cầu loại trừ lãnh thổ.
- «New York hiện tại là hôm qua hay hôm nay so với Việt Nam?» dùng Việt Nam làm mốc so sánh ngày thay vì mặc định. Có thể hỏi `UTC`, `UTC+05:30` hoặc một mã như `Asia/Kathmandu`.
- Với tên trùng, nêu tỉnh/bang và quốc gia, ví dụ `Springfield, Illinois, US`. Với `CST`, hãy nhập `America/Chicago`, `Asia/Shanghai` hoặc độ lệch UTC mong muốn. Một số tên trong ví dụ (như `London`, `Perth`) là ánh xạ mặc định có chủ đích; thêm định danh để tra nơi trùng tên khác.

Mỗi lần gọi tool nhận tối đa 8 địa điểm, với ngân sách tối đa 40 dòng giờ cho lượt trả lời. Nếu tổng số múi giờ vượt giới hạn, bot báo địa điểm cần tách sang lượt khác. Khu vực chưa có ánh xạ đáng tin cậy cần được chỉ rõ bằng tên thành phố hoặc IANA, thay vì dùng múi giờ tại tâm khu vực.

## Cấu hình Dashboard

Trong tab **Cấu hình /ask → Time Integration**, admin có thể bật/tắt tool, đặt múi giờ mặc định và chọn nguồn thời gian. Thay đổi cần Step-up Auth, dùng cùng luồng đồng bộ cấu hình lên Atlas và có audit log. Nếu Atlas chưa ghi xong hoặc chưa kết nối, Dashboard báo đã áp dụng trong phiên chạy nhưng chưa lưu bền vững. Đây là cấu hình toàn cục, không ghi đè cấu hình Weather hay cấu hình riêng của server.

## Nguồn dữ liệu và độ chính xác

- Backend Python dùng đồng hồ hệ thống UTC và `zoneinfo`, tương ứng với việc dùng Date và Intl trên JavaScript nhưng không thêm tiến trình Node vào bot. DST và UTC offset được tính cho thời điểm tra cứu, không tra bảng offset tĩnh.
- `tzdata` cung cấp bảng IANA `zone.tab`; CLDR (Babel) cung cấp tên nước và lãnh thổ tiếng Việt/Anh. Tra cứu ngoài danh mục cục bộ dùng Open-Meteo Geocoding (GeoNames) qua client/cache Weather dùng chung. Chỉ một kết quả khớp tên và định danh mới được sử dụng. Dữ liệu geocoding có giới hạn; dùng IANA nếu không tìm được nơi cần hỏi.
- Nguồn `system` không cần mạng để đọc giờ. Tra cứu địa danh chưa có sẵn vẫn có thể cần mạng. Khuyến nghị đồng bộ NTP trên **host chạy bot** (`timedatectl status` trên Linux dùng systemd, hoặc `w32tm /query /status` trên Windows) trước khi triển khai. Container dùng đồng hồ của host; bot không tự thay đổi cấu hình NTP.
- Nguồn tùy chọn `timeapi` dùng duy nhất endpoint `https://timeapi.io/api/Time/current/zone`, gửi một múi giờ IANA đã xác thực qua query params và giới hạn 2 giây. Payload lỗi, sai múi giờ, quá 4 KiB, có thời điểm DST không xác định, hoặc chênh quá 60 giây với đồng hồ máy chủ sẽ bị bỏ qua. Khi đó bot dùng giờ hệ thống và ghi chú trong embed. Mọi dòng chuyển đổi từ cùng một timestamp, không gọi API riêng cho từng thành phố.
- Tool được bắt buộc ở lượt đầu với mẫu hỏi giờ/ngày rõ ràng; các cách diễn đạt khác và câu hỏi nối tiếp dùng chế độ chọn tool tự động kèm chính sách không suy đoán. Kết quả tool được trả lại Gemini; embed lấy giờ/ngày trực tiếp từ backend. Chưa xác minh độ bao phủ tất cả cách diễn đạt bằng Gemini thật.

## Xác minh triển khai

Chạy `pytest -q tests/test_world_time.py tests/test_gemini_time_tools.py tests/test_time_dashboard_api.py` và tùy chọn `node tests/time_dashboard_browser.cjs` khi đã cài Playwright và Chromium. Sau khi triển khai, bật Time Integration và chạy một lượt Discord thật cho câu hỏi so sánh, câu hỏi trùng địa danh và một câu hỏi kết hợp giờ/thời tiết. Xác nhận trạng thái đồng bộ NTP, quyền Step-up Dashboard và provider TimeAPI nếu bật. Kiểm thử dùng mock không xác minh các dịch vụ production.
