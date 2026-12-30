# Dùng chung cho ba kiểu kết nối. Tham số: IP thật của người truy cập.
(app) {
	encode zstd gzip
	header Strict-Transport-Security "max-age=31536000"
	header -Server
	request_body {
		max_size 11MB
	}
	# chỉ dành cho kiểm tra nội bộ của Docker
	respond /healthz 404
	reverse_proxy app:8080 {
		# Ghi đè thay vì nối thêm: người truy cập không tự khai được IP của mình
		header_up X-Forwarded-For {args[0]}
		header_up X-Forwarded-Proto https
		transport http {
			# Model có thể chạy lâu: không cắt trước 300 giây (thời gian chờ tối đa của Done)
			response_header_timeout 330s
			read_timeout 330s
		}
	}
}
