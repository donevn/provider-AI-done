# AI Provider cho Done

Phần mềm tự cài trên máy chủ của bạn. Nó chạy Claude Code CLI và Codex CLI bằng tài khoản AI của bạn, rồi mở ra một API kiểu OpenAI để nhập vào mục AI tuỳ chỉnh trong Done. Bạn chọn một tài khoản làm AI chính và bao nhiêu AI backup tuỳ ý: AI chính lỗi hoặc hết hạn mức thì chuyển ngay sang backup, khi AI chính dùng lại được thì tự quay về.

> **Trước khi dùng:** phần mềm này không phải sản phẩm của Anthropic hay OpenAI. Bạn tự chịu trách nhiệm về tài khoản AI, chi phí và việc tuân thủ điều khoản của hai hãng. Claude: nên dùng **API key Anthropic**; gói Pro, Max chỉ dành cho chính bạn dùng, và tài khoản có thể bị khoá nếu dùng sai điều khoản. Xem [điều khoản sử dụng](LICENSE).

## Cần có

- Một máy chủ Ubuntu 22.04 trở lên hoặc Debian 12 trở lên, chip Intel/AMD hoặc ARM, tối thiểu 2 GB RAM (nên 4 GB) và 10 GB ổ đĩa trống. Mỗi lượt Claude đang chạy hoặc đang chờ công cụ tốn khoảng 200-300 MB RAM.
- Một tên miền, ví dụ `ai.ten-mien.com`.
- API key Anthropic, hoặc tài khoản Claude hay ChatGPT **của chính bạn**.

## Cài đặt

Chạy trên máy chủ:

```bash
curl -fsSL https://raw.githubusercontent.com/donevn/provider-AI-done/main/deploy/deploy.sh -o deploy.sh && sudo bash deploy.sh
```

Script tự làm hết, bạn chỉ trả lời vài câu hỏi:

1. Cài Docker nếu thiếu.
2. Hỏi tên miền và kiểu kết nối Cloudflare, hướng dẫn từng bước, tóm tắt lại rồi mới cài.
3. Tải app, cơ sở dữ liệu PostgreSQL và Claude Code (khoảng 1 GB), rồi chạy.
4. Mở thử web từ Internet. Chưa được thì chỉ ra chỗ cần sửa, sửa xong bấm Enter để thử lại.
5. In mã thiết lập.

Mở tên miền, nhập mã thiết lập, tạo tài khoản chủ sở hữu rồi bật **xác thực 2 bước**.

**Chép ngay file `/etc/ai-provider/secrets/master_key` về nơi khác máy chủ.** Mất nó thì token đã lưu và mọi bản sao lưu đều không giải mã được.

## Chọn kiểu kết nối

| | `dns` | `proxy` | `tunnel` |
|---|---|---|---|
| Cloudflare | Chỉ trỏ IP (đám mây xám) | Đám mây màu cam | Cloudflare Tunnel |
| Cổng mở ra internet | 80, 443 | 443, chỉ nhận từ Cloudflare | Không mở cổng nào |
| IP máy chủ | Lộ | Ẩn | Ẩn |
| Chứng chỉ HTTPS | Tự xin, tự gia hạn | Cloudflare Origin CA | Cloudflare lo |
| Một request chạy tối đa | 300 giây | 120 giây | 120 giây |

Chưa biết chọn gì thì dùng `tunnel`: kín nhất, và chạy được cả khi máy đã có web khác dùng cổng 80, 443. Nếu Done cần chờ model quá 120 giây (phân tích dài) thì chọn `dns`, vì Cloudflare tự cắt request sau 125 giây ở hai kiểu kia.

Không cần chuẩn bị gì trước trong Cloudflare: script hướng dẫn từng bước đúng với kiểu bạn chọn. Đổi kiểu lúc nào cũng được, dữ liệu giữ nguyên.

### Cài không cần hỏi đáp

```bash
# Tunnel
sudo bash deploy.sh install --yes --mode tunnel --domain ai.ten-mien.com --tunnel-token-file token.txt
# Đám mây cam
sudo bash deploy.sh install --yes --mode proxy --domain ai.ten-mien.com --origin-cert cert.pem --origin-key key.pem
# Chỉ trỏ IP
sudo bash deploy.sh install --yes --mode dns --domain ai.ten-mien.com
```

Thêm `--firewall` để bật `ufw`, `--admin-ips IP,IP` để giới hạn trang quản trị.

## Quản trị trên máy chủ

Gõ `aip` để mở menu, hoặc gọi thẳng từng lệnh:

| Lệnh | Việc |
|---|---|
| `aip status` | Tình trạng app, sao lưu, ổ đĩa, có bản mới không |
| `aip check` | Mở thử web từ Internet, sai thì chỉ ra chỗ cần sửa |
| `aip logs` | Log của app. Thêm `caddy`, `db`, `cloudflared` hoặc `updater` để xem phần khác, `-f` để xem liên tục |
| `aip setup` | Đổi tên miền, kiểu kết nối, token, chứng chỉ, IP được vào trang quản trị |
| `aip update` | Cập nhật lên bản mới nhất |
| `aip backup` | Sao lưu ngay |
| `aip restore` | Khôi phục, chọn bản trong danh sách. Hoặc ghi rõ file: `aip restore FILE` |
| `aip setup-code` | Xem lại mã tạo tài khoản chủ sở hữu, khi chưa có tài khoản nào |
| `aip reset-password EMAIL` | Quên mật khẩu |
| `aip disable-2fa EMAIL` | Mất điện thoại và mã dự phòng |
| `aip restart` | Khởi động lại |
| `aip stop`, `aip start` | Dừng hẳn, chạy lại. Đang dừng thì không tự cập nhật và sao lưu |
| `aip uninstall` | Gỡ app, giữ dữ liệu. Cài lại bằng `aip setup` |
| `aip uninstall --purge` | Xoá cả dữ liệu, chỉ giữ các bản sao lưu và khoá giải mã. Phải gõ lại tên miền để xác nhận |

## Thêm tài khoản AI

Vào trang **Tài khoản AI**.

**Claude bằng API key (khuyên dùng):** bấm **Thêm Claude**, đặt tên, dán key `sk-ant-api...` tạo ở trang quản lý API của Anthropic. Tính tiền theo lượng dùng.

**Claude bằng gói Pro, Max, Team:** bấm **Thêm Claude**, chọn **Đăng nhập gói Claude**, mở trang Claude, bấm **Authorize**, chép mã hiện ra rồi dán vào app. Mỗi lần đăng nhập dùng được khoảng 1 năm. Gói này chỉ dành cho chính bạn dùng.

**Codex:** bấm **Thêm Codex**, mở đường dẫn hiện ra, đăng nhập ChatGPT và nhập mã. Nếu trang đó báo tài khoản chưa cho phép đăng nhập bằng mã thiết bị, bật mục này trong phần bảo mật của ChatGPT rồi làm lại. Không dùng một gói để phục vụ hay bán lại cho người khác.

**AI chính và backup:** bấm nhãn **AI chính** hoặc **Backup** cạnh tên tài khoản để chọn vị trí. Claude và Codex xếp chung một danh sách, thêm bao nhiêu backup cũng được. AI chính báo lỗi thì chạy ngay Backup 1, rồi Backup 2. AI chính chỉ đang bận thì chờ tối đa 20 giây rồi mới chuyển.

## Kết nối với Done

1. Trang **API**: tạo API key. Key chỉ hiện một lần.
2. Bấm **Kiểm tra** ở phần *Kiểm tra như Done*. Phải đạt cả 6 bước.
3. Trong Done, thêm kết nối mới, chọn **AI khác (OpenAI-compatible)**, để Provider là **Custom**, rồi chép **Base URL**, **API Key**, **Model** từ trang này. Bấm **Test** trong Done.

Ba tên model có sẵn, khuyên dùng vì có AI backup:

| Tên | Dùng cho | Khi tới lượt Claude | Khi tới lượt Codex |
|---|---|---|---|
| `done-fast` | Báo cáo ngắn, tóm tắt | Claude Haiku | GPT-6 Luna |
| `done-agent` | Agent, trợ lý có công cụ | Claude Sonnet | GPT-6 Luna |
| `done-phantich` | Phân tích sâu, chậm hơn | Claude Opus | GPT-6.3 Astra |

Đổi hoặc thêm tên ở trang **Model**. Tên cũ `done-nhanh` vẫn chạy, là `done-fast`.

Gọi thẳng model thật như `sonnet` hoặc `gpt-6.3-astra` thì chỉ chuyển giữa các tài khoản cùng loại, không sang loại kia.

**Model mặc định:** ghi ô **Model** của kết nối trong Done là `default`. Khi đó ai để **Mặc định** trong Done sẽ chạy model bạn chọn ở đầu trang **Model**. Ghi tên khác thì **Mặc định** luôn chạy đúng tên đó.

**Thời gian chờ:** mỗi request được chờ tối đa 120 giây. Việc lâu hơn vẫn chạy tiếp, Done tự gọi lại để nhận kết quả. Thường không cần đổi số này trong **Cài đặt**.

### Đường lấy danh sách model

Dùng đúng Base URL và API Key của kết nối, thêm `/models`:

```bash
curl https://ai.ten-mien.com/v1/models -H "Authorization: Bearer API_KEY"
```

```json
{"object": "list", "data": [
  {"id": "done-fast", "name": "done-fast (khuyên dùng)", "recommended": true, "object": "model", "created": 1766534400, "owned_by": "ai-provider"},
  {"id": "sonnet", "name": "Claude - Sonnet", "recommended": false, "object": "model", "created": 1766534400, "owned_by": "claude"}
]}
```

- `name` là tên để hiện cho người dùng. `recommended` cho biết có nên gắn chữ khuyên dùng không.
- Thứ tự đã xếp sẵn: `done-fast`, `done-agent`, `done-phantich`, rồi tới các tên khác. Giữ nguyên, đừng xếp lại theo chữ cái.
- `id` là giá trị gửi lại ở trường `model` khi gọi `/chat/completions`. Giữ nguyên từng chữ.
- `owned_by` là `ai-provider` với tên đặt ở trang **Model** (có model dự phòng, nên ưu tiên), `claude` hoặc `codex` với model thật.
- Chỉ có tên đang bật và model của tài khoản đang bật. Thêm hoặc tắt trên web thì lần gọi sau thấy ngay, nên hãy gọi lại mỗi khi người dùng chọn kết nối.
- Trả lời ngay, không tốn hạn mức model. Key sai trả `401`, IP không được phép trả `403`.
- Gọi từ máy chủ của Done, không gọi từ trình duyệt, để không lộ API Key.
- Không lọc `id` theo tiền tố như `gpt-` hay `claude-`: các tên `done-...` sẽ bị mất.

Khi Done chưa đọc `name`, có thể bật **Hiện tên đầy đủ ngay trong Done** ở cuối trang **API**: tên đầy đủ được đưa vào `id`, ba tên khuyên dùng có số 1, 2, 3 để luôn đứng đầu. Model đã chọn trước đó vẫn chạy, nhưng Done có thể hiện lại là Mặc định ở những nơi đã lưu. Nếu Done không còn hiện model Codex thì tắt đi.

## Xem token và chi phí

Trang **Token và chi phí** cho biết mỗi model, tài khoản và API key đã dùng bao nhiêu token vào, token ra, đọc cache, ghi cache, và tương đương bao nhiêu $.

- Chi phí tính theo giá API chính hãng tại lúc dùng. Nếu dùng gói cước (Claude Pro, Max, ChatGPT) thì đây là số quy đổi để so sánh, không phải tiền bị trừ thêm.
- Lượt lỗi và lượt thử lại vẫn tốn token nên vẫn được tính.
- Hãng đổi giá hoặc có model mới thì sửa ở nút **Bảng giá**. Giá mới chỉ áp dụng cho lượt gọi về sau, trừ model trước đó chưa có giá.

## Cập nhật

Phiên bản đang chạy và nút kiểm tra nằm cuối menu bên trái (điện thoại: trong **Menu**). Có bản mới thì chỗ đó hiện nút **Cập nhật** cho chủ sở hữu, còn trang **Cập nhật** cho xem có gì mới. Máy chủ tải bản mới trước, sau đó dừng app chừng 10 đến 60 giây để sao lưu và chuyển bản. Bản mới không tải được thì app vẫn chạy bản cũ; bản mới không chạy được thì máy chủ tự quay về bản cũ với dữ liệu cũ.

Claude Code không nằm trong app. Máy chủ tự tải đúng bản chính thức từ Anthropic và kiểm tra file trước khi dùng. Tải lỗi thì máy chủ thử lại mỗi 10 phút, hoặc bấm **Tải lại** ở trang **Cập nhật**.

## Bảo mật

- Trang quản trị: bật xác thực 2 bước cho mọi người dùng. Có IP cố định thì chạy `aip setup` và điền IP được phép vào trang quản trị; API cho Done không bị ảnh hưởng.
- API key: xin Done danh sách IP rồi điền vào mục "Chỉ nhận từ các IP này" của key.
- Kiểu `tunnel`: vào Cloudflare, mục SSL/TLS > Edge Certificates, bật **Always Use HTTPS**. Base URL nhập trong Done luôn phải bắt đầu bằng `https://`, nếu không API key đi qua Internet không mã hoá.
- App không có quyền gì với Docker hay máy chủ. Nó chỉ gửi được yêu cầu kiểm tra bản mới, cập nhật hoặc tải lại Claude Code; dịch vụ `ai-provider-updater` trên máy chủ tự kiểm tra rồi mới làm.
- PostgreSQL nằm trong mạng nội bộ, không mở cổng, không ra được internet.
- Docker mở cổng mà không qua `ufw`. Muốn chặn cổng 80, 443 theo IP thì dùng tường lửa của nhà cung cấp VPS.

## Sao lưu

Máy chủ tự sao lưu mỗi ngày vào `/var/backups/ai-provider`, giữ 14 bản, và trước mỗi lần cập nhật. Bản tạo bằng `aip backup` không bị tự xoá. Các file này nằm cùng máy chủ, nên hãy định kỳ chép ra nơi khác.

File sao lưu chứa đăng nhập Codex ở dạng đọc được, hãy cất như cất mật khẩu. Để khôi phục sang máy mới: chép `master_key` cũ vào `/etc/ai-provider/secrets/` rồi mới chạy `deploy.sh`, sau đó chạy `aip restore FILE`.

## Khi có trục trặc

Web không mở được từ ngoài thì chạy `aip check` trước, nó chỉ ra đúng chỗ sai.

| Thấy gì | Làm gì |
|---|---|
| Done báo 401 | Key sai hoặc đang tắt. Xem trang Nhật ký. |
| Done báo 403 | IP của Done không nằm trong danh sách IP được phép của key. |
| Done báo 404 `model_not_found` | Tên model trong Done không khớp trang Model. |
| Done báo 429 | Mọi tài khoản đều hết hạn mức hoặc đang quá tải. Trang Tài khoản AI ghi giờ dùng lại được. |
| Done báo 503 | Không còn tài khoản nào đăng nhập được. Vào Tài khoản AI, bấm Đăng nhập lại. |
| Done báo 504 hoặc hết giờ | Model trả lời chậm hơn thời gian Done chờ. Dùng `done-fast`, hoặc nâng thời gian chờ ở cả hai bên. |
| Không vào được HTTPS | Tên miền chưa trỏ về VPS, hoặc cổng 80/443 bị chặn. Xem `aip logs caddy`. |
| Docker báo `Pool overlaps with other one` | Chạy `aip setup --network-prefix 10.214.77`. |
| Cloudflare báo 502 hoặc 1033 (kiểu tunnel) | Xem `aip logs cloudflared`. Service URL trong tunnel phải là `http://caddy:80`. |
| Cloudflare báo 526 (kiểu proxy) | Chứng chỉ Origin không khớp tên miền hoặc hết hạn. Tạo lại rồi chạy `aip setup`, chọn thay chứng chỉ. |
| Tài khoản Claude báo máy chủ chưa có chương trình claude | Máy chủ chưa tải được Claude Code. Bấm **Tải lại** ở trang Cập nhật, xem lỗi bằng `aip logs updater`. |
| Trang Cập nhật báo dịch vụ không chạy | Xem `aip logs updater`, bật lại bằng `aip start`. |

Log của app: `aip logs`. Nhật ký không lưu nội dung hội thoại.
