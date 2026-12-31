# Nhật ký thay đổi

Trang **Cập nhật** trong web hiện nội dung này.

## 1.4.2 - 2026-12-31

- **Kiểu tunnel:** mở bằng `http://` nay được chuyển sang `https://`. Nếu **Base URL** trong Done đang ghi `http://` thì sửa thành `https://`. Nên bật thêm **Always Use HTTPS** trong Cloudflare.
- Claude Code hoặc Codex bị treo lúc nhận hội thoại dài thì app chuyển sang AI backup, không còn kẹt và mất suất chạy.
- Trang **Tài khoản AI** hiện model nào đang hết hạn mức riêng. Nút **Dùng lại ngay** gỡ được cả hạn mức này.
- Thay token mới thì lượt đang chạy bằng token cũ không còn làm tài khoản bị nghỉ theo.
- Khi mọi tài khoản hết hạn mức, Done được hẹn gọi lại đúng lúc hơn.
- Codex hết hạn mức không còn lúc bị hiểu nhầm là máy chủ quá tải.
- Request có quá nhiều phần tử (trên 300.000) hoặc sai kiểu dữ liệu nay trả mã `400`, không còn làm chậm cả app.
- Claude Code dừng đột ngột thì nội dung hội thoại không còn lọt vào nhật ký.
- Không đóng được hộp thoại khi đang tạo API key hoặc đang bật xác thực 2 bước, để không mất key và mã dự phòng.
- `aip restore` bị ngắt vì mất điện thì tự làm nốt hoặc giữ dữ liệu cũ, rồi chạy lại app.

## 1.4.1 - 2026-12-30

- Trang **Tài khoản AI**: nút bật/tắt và nút **…** thẳng hàng ở mọi dòng, kể cả tài khoản chưa có số liệu hạn mức.

## 1.4.0 - 2026-12-30

- Cài đặt và cập nhật nhanh hơn: máy chủ tải bản đóng gói sẵn, không phải tự dựng.
- Claude Code được máy chủ tự tải từ Anthropic lúc cài và lúc cập nhật. Tải lỗi thì tự thử lại, hoặc bấm **Tải lại** ở trang **Cập nhật**.
- Thêm tài khoản Claude: API key là cách khuyên dùng. Vẫn đăng nhập được bằng gói Pro, Max, Team.
- Người dùng phải đọc và đồng ý **tuyên bố từ chối trách nhiệm** rồi mới dùng được trang quản trị. API cho Done không bị ảnh hưởng.
- Sửa lỗi bấm **Kiểm tra** bản mới có lúc báo máy chủ chưa nhận yêu cầu dù đã kiểm tra xong.
