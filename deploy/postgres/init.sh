#!/bin/sh
# Chạy một lần khi tạo dữ liệu mới. App dùng role thường, không phải superuser.
set -eu
psql -v ON_ERROR_STOP=1 -U postgres -d postgres <<'SQL'
\set password `cat /run/secrets/db_password`
-- app không phải chủ database: chủ database khoá hoặc xoá được nó, làm hỏng sao lưu và khôi phục.
-- Giới hạn kết nối để app không chiếm hết chỗ của việc sao lưu (app cần khoảng 15).
CREATE ROLE aiprovider LOGIN CONNECTION LIMIT 40 PASSWORD :'password';
CREATE DATABASE aiprovider;
REVOKE ALL ON DATABASE aiprovider FROM PUBLIC;
GRANT CONNECT ON DATABASE aiprovider TO aiprovider;
REVOKE CONNECT ON DATABASE postgres, template1 FROM PUBLIC;
-- chỉ để sao lưu: đọc mọi bảng kể cả khi app tự thu quyền, không ghi được, không có mật khẩu nên chỉ dùng từ trong container
CREATE ROLE aibackup LOGIN BYPASSRLS IN ROLE pg_read_all_data;
GRANT CONNECT ON DATABASE aiprovider TO aibackup;
\connect aiprovider
GRANT CREATE ON SCHEMA public TO aiprovider;
SQL
