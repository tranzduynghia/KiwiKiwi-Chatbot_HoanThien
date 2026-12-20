# Weather integration — technical research

**Ngày ghi nhận:** 2026-12-19  
**Trạng thái:** Research note kèm implementation compatibility addendum (2026-12-20).  
**Phạm vi:** Tổng hợp evidence hiện có và giới hạn xác minh; Gemini `/ask` implementation note nằm ở mục 6.

## 1. Kết luận nhanh

- Runtime container của ứng dụng là Python 3.12; workflow CI hiện cài Python 3.11. Đây là mismatch có thể làm CI không đại diện cho runtime triển khai.
- Dependency được khai báo bằng lower bound, không khóa phiên bản chính xác: `discord.py>=2.4.0` và `google-genai>=3.2.0`.
- Research handoff về Google SDK ghi nhận SDK README hiện còn hỗ trợ Generate Content cũ, đồng thời khuyến nghị Interactions cho code mới. Handoff cũng ghi nhận async Generate Content, khai báo function thủ công và introspection cục bộ `google-genai 3.6.1` trên Python 3.14. Các chi tiết này không chứng minh phiên bản được resolve trong Docker/CI.
- Tích hợp `/ask` hiện dùng `GenerateContentConfig` và async Generate Content; TOS được chuyển sang manual allowlisted dispatcher trong addendum mục 6. Không tự ý đổi API sang Interactions trong thay đổi weather.
- Không có xác minh web thành công cho Open-Meteo, `zoneinfo` hoặc tài liệu Discord trong research subtask. Network không khả dụng. Vì vậy mọi trường dữ liệu hiện hành, giới hạn postcode, hạn mức/điều khoản/attribution, public limits của Discord và phiên bản SDK Discord hiện hành đều **UNVERIFIED**.
- Không giả định cần Open-Meteo API key. URL endpoint Open-Meteo cụ thể chưa có trong handoff hiện tại, nên không được suy đoán hoặc coi là đã xác minh.

## 2. Evidence và phương pháp xác minh

### 2.1. Kiểm tra repository tại ngày ghi nhận

Các mục dưới đây được kiểm tra trực tiếp trong workspace; đây là bằng chứng nội bộ, không phải xác minh tài liệu dịch vụ bên ngoài.

| Finding | Evidence | Phương pháp / phạm vi |
|---|---|---|
| Container base image là `python:3.12-slim-bookworm`; image cài dependency từ requirements. | [`Dockerfile`](../Dockerfile:1), [`Dockerfile`](../Dockerfile:11) | Đọc file cấu hình trong repository. Không build image trong research này. |
| CI setup-python đang dùng Python 3.11. | [`.github/workflows/ci.yml`](../.github/workflows/ci.yml:15) | Đọc workflow hiện có; xác nhận mismatch với Docker base image. |
| Dependency khai báo `discord.py>=2.4.0` và `google-genai>=3.2.0`. | [`requirements.txt`](../requirements.txt:1) | Đọc manifest. Đây là lower bound, không phải phiên bản cài đặt thực tế hoặc phiên bản mới nhất. |
| Tại snapshot research, Gemini service tạo `types.GenerateContentConfig`, đăng ký callable TOS, và gọi async Generate Content. | [`gemini_service.py`](../app/features/chat/gemini_service.py:151), [`gemini_service.py`](../app/features/chat/gemini_service.py:153), [`gemini_service.py`](../app/features/chat/gemini_service.py:171) | Historical repository evidence; implementation hiện hành được mô tả ở mục 6. Google Search được thêm bằng `types.Tool` khi bật cấu hình. |
| Kiến trúc dự án đặt các feature theo vertical slice, composition root ở `app/main.py`, chạy bot và web trong ứng dụng Python; các ràng buộc vận hành gồm RAM giới hạn và không dùng Redis/message queue. | [`AGENTS.md`](../AGENTS.md) | Đọc quy tắc dự án được cung cấp; không chạy profiling hoặc xác minh hạ tầng production. |

### 2.2. Kết quả Google SDK được bàn giao

> **Nguồn gốc:** Research subtask trước đó, được người yêu cầu tóm tắt trong brief. Không truy cập lại web trong lượt viết tài liệu này.

- SDK README chính thức được báo cáo đã đọc và vẫn mô tả legacy Generate Content, nhưng khuyến nghị Interactions cho code mới.
- Async call được báo cáo là `client.aio.models.generate_content(...)`.
- Manual function calling được báo cáo dùng `types.FunctionDeclaration` / `types.Tool` và `Part.from_function_response(...)`.
- Introspection local được báo cáo: `google-genai 3.6.1` trên Python 3.14. Đây là kết quả trong môi trường research subtask, không phải version pin trong repository.
- Tại thời điểm research, code gọi [`generate_content()`](../app/features/chat/gemini_service.py:172) với [`types.GenerateContentConfig`](../app/features/chat/gemini_service.py:151) và đăng ký [`get_tos_policy_links`](../app/features/chat/gemini_service.py:153) dưới dạng callable; trạng thái hiện tại đã đổi sang manual dispatcher như mục 6.

URL chính thức được cung cấp nguyên văn trong handoff:

- Google Gen AI SDK README — Function calling: <https://github.com/googleapis/python-genai/blob/main/README.md#function-calling>

Brief có nhắc “Google docs URLs” nhưng không chứa các URL cụ thể. Không tái dựng URL hoặc gán nội dung cho các trang Google docs chưa được cung cấp trong handoff này.

### 2.3. Nguồn chưa xác minh do không có network

Research subtask về Open-Meteo, Python `zoneinfo` và Discord docs ghi nhận không truy cập được web. Network cũng không khả dụng trong lượt lập tài liệu này. Do đó:

- Open-Meteo endpoints được xem là yêu cầu do người dùng cung cấp, không phải endpoints đã được kiểm tra theo tài liệu hiện hành. Các URL cụ thể không xuất hiện trong brief hiện tại.
- Không khẳng định tên/ý nghĩa field hiện hành, hỗ trợ postcode theo quốc gia, giới hạn truy vấn, giới hạn forecast, rate limit, điều khoản sử dụng, chính sách attribution, hoặc yêu cầu API key của Open-Meteo.
- Không khẳng định hành vi hiện hành của Python `zoneinfo` ngoài việc ghi nhận dependency `tzdata` có trong requirements; cách phân phối dữ liệu timezone trên runtime cần được xác minh theo môi trường triển khai.
- Không khẳng định public limits hiện hành của Discord, giới hạn message/command/API, hay phiên bản `discord.py` mới nhất. `discord.py>=2.4.0` chỉ là dependency floor trong repository.
- Không có Open-Meteo API key nào được giả định hoặc yêu cầu trong nghiên cứu này.

## 3. Ma trận xác minh trước implementation

| Chủ đề | Trạng thái | Cần xác minh trước khi chốt thiết kế |
|---|---|---|
| Open-Meteo endpoint và tham số request | **UNVERIFIED** | URL chính thức chính xác; endpoint geocoding/forecast mà yêu cầu sản phẩm cần; query params và encoding. Không suy ra từ URL hoặc snippet không kiểm chứng. |
| Current/hourly/daily fields và units | **UNVERIFIED** | Tên field, đơn vị mặc định/tuỳ chọn, trường bắt buộc và khả năng field vắng mặt. Ánh xạ vào response chỉ sau khi đối chiếu tài liệu chính thức. |
| Postcode và geocoding | **UNVERIFIED** | Quốc gia được hỗ trợ, định dạng/độ dài, mã bưu chính trùng lặp, dữ liệu thiếu và quy tắc disambiguation. Không đặt validation cứng trước khi kiểm chứng. |
| Timezone trong dữ liệu thời tiết | **UNVERIFIED** | Giá trị timezone được API trả về, tùy chọn yêu cầu timezone, ranh giới ngày địa phương và semantics của timestamp. |
| Rate limits, terms, attribution, cache | **UNVERIFIED** | Hạn mức theo endpoint/IP, quy tắc cache, attribution bắt buộc, điều khoản thương mại và nghĩa vụ hiển thị nguồn. |
| API key | **UNVERIFIED / không giả định** | Xác nhận endpoint thực sự có cần key hay không trước khi thêm secret/config. |
| Python `zoneinfo` trong Docker | **UNVERIFIED** | Tra cứu timezone database trên Python 3.12 slim image, fallback/tzdata behavior và xử lý timezone không hợp lệ. |
| Discord public limits và SDK compatibility | **UNVERIFIED** | Tài liệu chính thức hiện hành cho response length, interaction timing, rate limits và hành vi của `discord.py` đã resolve. |
| Google SDK compatibility | **PARTIALLY VERIFIED** | Handoff có README chính thức và introspection local; cần test lại trên Python 3.12 cùng đúng dependency được cài từ requirements/image. |
| CI/runtime parity | **CONFIRMED IN REPOSITORY** | CI dùng 3.11, Docker dùng 3.12. Quyết định có đồng bộ CI hay bổ sung ma trận phiên bản là việc riêng trước khi dựa vào CI để chứng nhận runtime. |

## 4. Hệ quả và ràng buộc cho implementation

1. **Giữ nguyên integration seam hiện tại.** Thêm weather theo luồng Generate Content đang dùng; không gộp migration sang Interactions vào feature thời tiết. Giữ `system_instruction` tách khỏi nội dung user và giữ đúng semantics/URLs của TOS. Regression test kiểm tra tool declaration và TOS response.
2. **Tránh trộn auto-callable với manual dispatch.** TOS và weather đều dùng manual `FunctionDeclaration`/dispatcher; lời gọi async, thought-signature candidate content và function-response ID/name được kiểm thử cục bộ. Google Search tool configuration được giữ lại nhưng live request không được xác minh do network unavailable.
3. **Theo cấu trúc dự án và giới hạn tài nguyên.** Đặt logic weather trong vertical slice/service phù hợp, wire dependency từ composition root, tránh hidden module globals, client đồng bộ chặn event loop, cache không giới hạn hoặc tải dữ liệu forecast lớn vào RAM. Reuse HTTP client hiện có nếu lifecycle/ownership phù hợp; nếu không, thiết kế client có timeout và đóng đúng lifecycle.
4. **Chỉ chốt input schema sau khi xác minh Open-Meteo.** Cần phân biệt tên địa điểm và postcode theo quy tắc được tài liệu xác nhận; giới hạn chiều dài input, xử lý kết quả mơ hồ/không tìm thấy và không đưa user input trực tiếp vào URL/path không được kiểm soát.
5. **Xác minh timezone end-to-end.** Xác định timezone nguồn và timezone hiển thị, xử lý DST/invalid zone, và kiểm thử ranh giới ngày. Có `tzdata` trong requirements không tự nó chứng minh timezone lookup đã hoạt động trên image production.
6. **Giữ phản hồi Discord nhỏ và an toàn.** Xác minh giới hạn Discord hiện hành trước khi quyết định định dạng cuối. Khi implementation, ưu tiên nội dung gọn và dùng cơ chế chia đoạn hiện có của dự án; không xem research này là nguồn xác nhận public limit.
7. **Không thêm secret hoặc dependency theo suy đoán.** Requirements đã có `httpx[socks]`, nhưng chưa xác nhận client dùng chung/lifecycle phù hợp. Không thêm API key hoặc pin version mới cho đến khi có tài liệu nguồn và kiểm thử tương thích.
8. **Kiểm thử theo seam.** Trước khi merge cần có test cho tool routing (bao gồm TOS), request/response mapping theo field đã xác minh, timeout/network failure, input invalid/ambiguous, timezone/DST và giới hạn độ dài output. Chạy test dưới Python 3.12; CI hiện tại chạy Python 3.11 nên cần xử lý mismatch để CI phản ánh runtime.

## 5. Nguồn và giới hạn trích dẫn

- Repository evidence: [`Dockerfile`](../Dockerfile:1), [`.github/workflows/ci.yml`](../.github/workflows/ci.yml:15), [`requirements.txt`](../requirements.txt:1), [`app/features/chat/gemini_service.py`](../app/features/chat/gemini_service.py:151).
- Google SDK source URL được cung cấp: <https://github.com/googleapis/python-genai/blob/main/README.md#function-calling>.
- Không có URL Open-Meteo, Python `zoneinfo`, hoặc Discord docs nào được xác minh thành công trong research handoff. Những claim liên quan các nguồn này vẫn **UNVERIFIED**, không phải kết luận về tài liệu hiện hành.

## 6. Addendum — Gemini `/ask` function calling

- Weather function calling is integrated only into the existing `/ask` Generate Content path. No SDK/API migration, dependency upgrade, standalone `/weather` command, or Dashboard UI change is part of this integration.
- To avoid mixing SDK auto-callable Python functions with manually dispatched weather declarations, `get_tos_policy_links` is now an allowlisted manual declaration/dispatcher. Its returned URL dictionary remains the direct result of the existing helper. Existing `GoogleSearch` tool configuration is retained.
- Offline tests verify local SDK config construction, conditional declarations, serial function-response parts (including call IDs), tool limits, and mocked dispatch. They do **not** verify a live Gemini request or external service behavior; network was unavailable. In particular, this addendum does not claim new external documentation evidence for combining manual declarations with Google Search.
- Local workspace introspection during implementation reported `google-genai 3.12.0` in `.venv`; this is different from the separate research handoff's `3.6.1` observation and does not establish the version resolved in Docker/CI. `requirements.txt` remains at `google-genai>=3.2.0`.
- Weather declarations use only `WeatherService` opaque IDs issued after successful geocoding; the `/ask` path does not read `default_location` or fallback-city configuration. Missing/ambiguous locations are returned as structured tool errors for clarification.

**Trạng thái sẵn sàng:** Gemini integration changes are covered by offline tests only. Open-Meteo behavior and any live Gemini/tool-combination behavior remain subject to the external-network limitations above; no new external documentation or provider contract is claimed as verified.
