#!/usr/bin/env bash
# Cài và quản lý AI Provider trên VPS (Docker + PostgreSQL + Cloudflare). Ubuntu 22.04+, Debian 12+.
#
#   sudo bash deploy.sh             chưa cài thì cài từng bước, đã cài thì mở menu
#   sudo bash deploy.sh help        xem mọi lệnh
#
# File này chỉ lo phần đầu: Docker, tải bộ cài về /opt/ai-provider. Mọi việc sau đó do deploy/aip.py
# làm, và sau khi cài thì gọi được bằng lệnh `aip`. Đặt AIP_REPO nếu dùng repo khác.
set -euo pipefail
umask 022
export GIT_CONFIG_GLOBAL=/dev/null # cấu hình git riêng của root không áp dụng cho dịch vụ cập nhật, nên lúc cài cũng bỏ qua

REPO_URL="${AIP_REPO:-https://github.com/donevn/provider-AI-done.git}"
DIR=/opt/ai-provider
ETC=/etc/ai-provider
KEY="$ETC/deploy_key"
# https://api.github.com/meta
GITHUB_HOST_KEY='github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl'

die() { printf '\nLỗi: %s\n' "$*" >&2; exit 1; }
say() { printf '%s\n' "$*"; }

usage() {
  cat <<'HELP'
Cách dùng: sudo bash deploy.sh [LỆNH]        (cài xong thì dùng: aip [LỆNH])

  (không ghi lệnh)          chưa cài thì cài từng bước, đã cài thì mở menu
  install                   cài đặt, hoặc đổi tên miền, kiểu kết nối, token, chứng chỉ
      --domain TÊN_MIỀN       địa chỉ của web
      --mode dns              Cloudflare chỉ trỏ IP (đám mây xám), app tự xin chứng chỉ HTTPS
      --mode proxy            Cloudflare proxy (đám mây cam), kèm --origin-cert FILE --origin-key FILE
      --mode tunnel           Cloudflare Tunnel, kèm --tunnel-token-file FILE
      --admin-ips IP,IP       chỉ cho các IP này vào trang quản trị
      --firewall              bật ufw, chỉ mở SSH và cổng web
      --yes                   không hỏi
  status                    tình trạng app, cơ sở dữ liệu, sao lưu, ổ đĩa
  check                     mở thử web từ Internet, sai thì chỉ ra chỗ cần sửa
  update [PHIÊN_BẢN]        cập nhật, hỏng thì tự quay về bản cũ kèm dữ liệu cũ
  backup                    sao lưu ngay
  restore [FILE]            khôi phục, không ghi file thì chọn trong danh sách
  logs [-f] [app|db|caddy|cloudflared|updater]
  setup-code                xem lại mã tạo tài khoản chủ sở hữu
  reset-password EMAIL      đặt lại mật khẩu
  disable-2fa EMAIL         tắt xác thực 2 bước
  import-sqlite THƯ_MỤC --master-key-file FILE    nhập dữ liệu từ bản cũ dùng SQLite
  restart | stop | start
  uninstall [--purge]       gỡ app. Thêm --purge để xoá cả dữ liệu
HELP
}

AIP="$DIR/deploy/aip.py"
ASKED=0 # 1 = người dùng gọi thẳng lệnh install, không mở menu
case "${1:-}" in
  help | -h | --help) usage; exit 0 ;;
  install | setup) ASKED=1; shift ;;
  "" | --*) ;; # chỉ có tuỳ chọn thì hiểu là cài đặt
  *)
    [ "$(id -u)" = 0 ] || die "Cần quyền root. Chạy lại: sudo bash deploy.sh $1"
    [ -f "$ETC/config.env" ] && [ -f "$AIP" ] || die "Máy này chưa cài. Chạy: sudo bash deploy.sh"
    exec /usr/bin/python3 -I "$AIP" "$@"
    ;;
esac

YES=0
for arg in "$@"; do if [ "$arg" = --yes ]; then YES=1; fi; done
confirm() {
  [ "$YES" = 1 ] && return 0
  [ -t 0 ] || die "$1 Chạy lại với --yes nếu đồng ý."
  read -r -p "$1 (c/k) [c]: " answer
  case "${answer:-c}" in c | C | co | y | Y | yes) return 0 ;; *) return 1 ;; esac
}

[ "$(id -u)" = 0 ] || die "Cần quyền root. Chạy lại: sudo bash deploy.sh"
if [ $# = 0 ] && [ "$ASKED" = 0 ] && [ -f "$ETC/config.env" ] && [ -f "$AIP" ]; then
  exec /usr/bin/python3 -I "$AIP"
fi
command -v systemctl >/dev/null && [ -d /run/systemd/system ] || die "Máy chủ phải dùng systemd."
# shellcheck source=/dev/null
. /etc/os-release
case "${ID:-}" in
  ubuntu) CODENAME="${UBUNTU_CODENAME:-$VERSION_CODENAME}" ;;
  debian) CODENAME="$VERSION_CODENAME" ;;
  *) die "Chỉ hỗ trợ Ubuntu và Debian, máy này là ${PRETTY_NAME:-không rõ}." ;;
esac
case "$(uname -m)" in x86_64 | aarch64) ;; *) die "Chỉ hỗ trợ x86_64 và arm64." ;; esac

export DEBIAN_FRONTEND=noninteractive
missing=()
for pair in ca-certificates:/etc/ssl/certs/ca-certificates.crt curl:curl git:git python3:python3 openssl:openssl openssh-client:ssh-keygen; do
  need="${pair#*:}"
  case "$need" in /*) [ -e "$need" ] ;; *) command -v "$need" >/dev/null ;; esac || missing+=("${pair%%:*}")
done
if [ "${#missing[@]}" -gt 0 ]; then
  say "Cài gói cần thiết: ${missing[*]}"
  apt-get update -q >/dev/null
  apt-get install -y -q "${missing[@]}" >/dev/null
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || die "Cần Python 3.10 trở lên."

if ! command -v docker >/dev/null; then
  confirm "Máy chưa có Docker. Cài Docker từ kho chính thức của Docker?" || die "Cần Docker để chạy."
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL "https://download.docker.com/linux/$ID/gpg" -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  cat > /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/$ID
Suites: $CODENAME
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF
  say "Đang cài Docker..."
  apt-get update -q >/dev/null
  apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-compose-plugin >/dev/null
fi
systemctl enable --now docker >/dev/null 2>&1 || true
docker info >/dev/null 2>&1 || die "Docker không chạy. Xem: systemctl status docker"
docker compose version >/dev/null 2>&1 || die "Docker thiếu plugin compose v2. Cài gói docker-compose-plugin."

memory=$(awk '/^(MemTotal|SwapTotal):/ {sum += $2} END {print int(sum / 1024)}' /proc/meminfo)
if [ "$memory" -lt 3000 ] && [ ! -e /swapfile ]; then
  if confirm "Máy có ${memory} MB bộ nhớ, hơi ít để chạy nhiều lượt AI cùng lúc. Tạo thêm 2 GB swap?"; then
    if fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap -q /swapfile && swapon /swapfile; then
      grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
    else
      rm -f /swapfile
      say "Không tạo được swap, vẫn cài tiếp."
    fi
  fi
fi

# Chỉ khi AIP_REPO là repo riêng tư: máy chủ dùng một khoá chỉ đọc được đúng repo này, không cần mật khẩu hay token GitHub của bạn.
# Khoá đăng ký xong thì in ra lệnh ssh cho git, repo đọc được mà không cần khoá thì in rỗng.
grant_access() { # grant_access <chủ/tên repo>
  local path="$1" problem ssh_command
  if GIT_TERMINAL_PROMPT=0 git -c credential.helper= ls-remote -q "https://github.com/$path.git" HEAD >/dev/null 2>&1; then
    return 0
  fi
  [ -f "$KEY" ] || ssh-keygen -q -t ed25519 -N '' -C "ai-provider@$(hostname)" -f "$KEY"
  printf '%s\n' "$GITHUB_HOST_KEY" > "$ETC/known_hosts"
  ssh_command="ssh -i $KEY -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$ETC/known_hosts"
  until problem=$(GIT_SSH_COMMAND="$ssh_command" git ls-remote -q "git@github.com:$path.git" HEAD 2>&1 >/dev/null); do
    {
      say ""
      say "Máy chủ cần quyền ĐỌC repo để tải mã và cập nhật. Mở trang này trên máy của bạn:"
      say "  https://github.com/$path/settings/keys/new"
      say "Title gõ tên bất kỳ, ô Key dán cả dòng dưới đây, KHÔNG tick \"Allow write access\", rồi bấm Add key:"
      say ""
      say "  $(cat "$KEY.pub")"
      say ""
      say "(GitHub đang trả lời: $(printf '%s' "$problem" | head -n 1))"
    } >&2
    [ -t 0 ] || die "Thêm khoá trên vào GitHub rồi chạy lại script."
    read -r -p "Thêm xong thì bấm Enter để thử lại (Ctrl C để dừng): " _
  done
  printf '%s' "$ssh_command"
}

install -d -m 0700 "$ETC"
if [ ! -f "$ETC/config.env" ] || [ ! -d "$DIR/.git" ]; then
  url="$REPO_URL"
  # `git config -f` chỉ đọc file, không chạy gì trong thư mục có thể do người dùng khác tạo
  if [ -f "$DIR/.git/config" ] && url=$(git config -f "$DIR/.git/config" remote.origin.url); then
    if [ "$(git config -f "$DIR/.git/config" aip.managed || true)" != true ]; then
      # bạn tự git clone: chỉ lấy địa chỉ repo rồi tải bản sạch. Bản của bạn có thể có token GitHub, file sửa dở,
      # file của người dùng thường, trong khi root sẽ chạy mã ở đây
      old="$DIR.cu-$(date +%Y%m%d-%H%M%S)"
      mv -T "$DIR" "$old"
      say "Đã đổi tên thư mục bạn clone thành $old, xoá được khi không cần nữa."
    fi
  elif [ -e "$DIR" ] && [ -n "$(ls -A "$DIR")" ]; then
    die "$DIR đã có thứ khác, không ghi đè."
  fi
  ssh_command=""
  shopt -s nocasematch
  if [[ "$url" =~ ^(https://([^@/]*@)?(www\.)?github\.com/|git@github\.com:|ssh://git@github\.com/)([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/?$ ]]; then
    path="${BASH_REMATCH[4]%.git}"
    ssh_command=$(grant_access "$path") || exit 1
    # không giữ token cá nhân trong địa chỉ repo: nó có quyền rộng hơn khoá chỉ đọc nhiều
    url="https://github.com/$path.git"
    [ -z "$ssh_command" ] || url="git@github.com:$path.git"
  fi
  shopt -u nocasematch
  say "Đang tải bộ cài..."
  if [ -d "$DIR/.git" ]; then # lần cài trước bị ngắt giữa chừng
    rm -f "$DIR/.git/index.lock"
    git -C "$DIR" remote set-url origin "$url"
    if [ -n "$ssh_command" ]; then git -C "$DIR" config core.sshCommand "$ssh_command"; fi
    git -C "$DIR" -c core.hooksPath=/dev/null fetch -q --force origin '+refs/tags/v*:refs/tags/v*'
  else
    git clone -q --no-checkout ${ssh_command:+-c core.sshCommand="$ssh_command"} -c aip.managed=true "$url" "$DIR"
  fi
  tag=$(git -C "$DIR" tag --list 'v[0-9]*' --sort=-v:refname | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -n 1 || true)
  [ -n "$tag" ] || die "Repo chưa có bản phát hành nào (tag dạng v1.0.0)."
  git -C "$DIR" -c core.hooksPath=/dev/null -c advice.detachedHead=false checkout -q --force --detach "$tag"
  say "Đã tải bản $tag."
fi

exec /usr/bin/python3 -I "$AIP" setup "$@"
