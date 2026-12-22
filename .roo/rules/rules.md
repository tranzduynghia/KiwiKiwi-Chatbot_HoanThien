QUY TẮC CHẠY TỰ ĐỘNG XUYÊN ĐÊM (WINDOWS):
1. Tuyệt đối KHÔNG chạy các lệnh CLI yêu cầu nhập liệu tương tác (interactive prompt). Luôn thêm cờ -y, --yes, --force, hoặc -NonInteractive vào các lệnh cài đặt/xóa (ví dụ: npx -y, winget --accept-package-agreements).
2. Khi chạy lệnh git (log, diff, status), luôn thêm cờ --no-pager.
3. Không chạy các lệnh chiếm dụng terminal vô hạn (như npm run dev, vite, server watch) trừ khi chạy dưới dạng background job hoặc tự tắt sau khi kiểm tra xong.
4. Nếu gặp lỗi code hoặc test fail, tự đọc log và sửa tối đa 5 lần; nếu vẫn kẹt hãy ghi chú lại vào file TODO.md rồi chuyển sang phần việc tiếp theo.
Luôn thêm cờ -y, --yes, hoặc --no-pager vào mọi lệnh CLI, tuyệt đối không chạy lệnh yêu cầu nhập liệu tương tác"
