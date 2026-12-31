#!/usr/bin/env python3
"""aip: cài đặt, cập nhật, sao lưu AI Provider trên máy chủ. Chạy bằng root, chỉ dùng thư viện chuẩn.

Bộ cài       /opt/ai-provider             (git, luôn đứng ở một phiên bản vX.Y.Z)
Cấu hình     /etc/ai-provider             (config.env, secrets/)
Trạng thái   /var/lib/ai-provider         (control/in: app ghi yêu cầu, control/out: app đọc kết quả, claude/: Claude Code)
Sao lưu      /var/backups/ai-provider

App trong container không có quyền gì với Docker hay máy chủ. Nó chỉ gửi được yêu cầu "kiểm tra" hoặc "cập nhật lên
phiên bản X" hay "tải lại Claude Code"; tiến trình `aip daemon` tự quyết định có làm hay không, và chỉ nhận phiên bản mới hơn có trong repo.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import fcntl
import getpass
import hashlib
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path("/opt/ai-provider")
ETC = Path("/etc/ai-provider")
STATE = Path("/var/lib/ai-provider")
BACKUPS = Path("/var/backups/ai-provider")
UNIT = Path("/etc/systemd/system/ai-provider-updater.service")
COMMAND = Path("/usr/local/bin/aip")

PROJECT = "ai-provider"
APP_FILTER = ["--filter", f"label=com.docker.compose.project={PROJECT}", "--filter", "label=com.docker.compose.service=app"]
APP_UID = 10001
MODES = {
    "dns": "Cloudflare chỉ trỏ IP (DNS only, đám mây xám), hoặc DNS của nhà cung cấp bất kỳ",
    "proxy": "Cloudflare proxy (đám mây màu cam), giấu IP máy chủ",
    "tunnel": "Cloudflare Tunnel, máy chủ không mở cổng nào",
}
VERSION_RE = re.compile(r"(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})")
DOMAIN_RE = re.compile(r"(?=.{4,253}\Z)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")
CHECK_EVERY_S = 6 * 3600
BACKUP_EVERY_S = 24 * 3600
HEARTBEAT_S = 60
MANUAL_WAIT_S = 1800  # lệnh gõ tay chờ được qua một lần sao lưu và nạp thử
PREPARE_S = 1800  # bản mới được phép tải thêm Claude Code trong chừng này
REQUEST_TTL_S = 120  # app cũng coi yêu cầu là mất sau chừng này, xem backend/app/core/updates.py
MIN_FREE_BYTES = 3 * 1024**3
# đủ để giữ 14 bản hằng ngày; bản do người dùng tự tạo thì không bao giờ tự xoá
KEEP = {"auto": 14, "update": 5, "loi": 3}
CLOUDFLARE_V4 = [ipaddress.ip_network(n) for n in (
    "173.245.48.0/20 103.21.244.0/22 103.22.200.0/22 103.31.4.0/22 141.101.64.0/18 108.162.192.0/18 190.93.240.0/20 "
    "188.114.96.0/20 197.234.240.0/22 198.41.128.0/17 162.158.0.0/15 104.16.0.0/13 104.24.0.0/14 172.64.0.0/13 "
    "131.0.72.0/22").split()]


class Fail(Exception):
    """Lỗi có câu giải thích cho người dùng."""


class Busy(Fail):
    """Việc khác đang giữ khoá."""


class NoInput(Fail):
    """Hết người trả lời, hỏi lại cũng vô ích."""


def say(text: str = "", file=None) -> None:
    # rớt SSH giữa chừng thì không in được nữa, nhưng việc đang làm vẫn phải xong
    with contextlib.suppress(OSError):
        print(text, file=file or sys.stdout, flush=True)


# --- chạy lệnh -------------------------------------------------------------------------------------------------------

def clean_env(**extra: str) -> dict[str, str]:
    home = STATE / "home"
    return {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": str(home), "LANG": "C.UTF-8",
            "GIT_TERMINAL_PROMPT": "0", "DEBIAN_FRONTEND": "noninteractive", **extra}


def run(cmd: list[str], what: str, *, timeout: float = 120, ok: tuple[int, ...] = (0,), **kw) -> str:
    """Chạy lệnh, trả về stdout. Lỗi thì ghi chi tiết vào log và ném Fail với câu ngắn."""
    kw.setdefault("env", clean_env())
    if "stdin" not in kw and "input" not in kw:
        kw["stdin"] = subprocess.DEVNULL
    kw.setdefault("stdout", subprocess.PIPE)
    try:
        done = subprocess.run(cmd, stderr=subprocess.PIPE, timeout=timeout, **kw)
    except subprocess.TimeoutExpired:
        raise Fail(f"{what}: quá {int(timeout)} giây chưa xong.") from None
    except OSError as exc:
        raise Fail(f"{what}: không chạy được {cmd[0]} ({exc.strerror}).") from None
    out = done.stdout or b""
    if done.returncode not in ok:
        detail = (done.stderr or out).decode("utf-8", "replace").strip()
        say(f"[lỗi] {what} (mã {done.returncode})\n{detail[-4000:]}", sys.stderr)
        lines = [line for line in detail.splitlines() if line.strip()]
        reason = next((line for line in lines if re.search(r"error|fatal", line, re.I)), lines[-1] if lines else "")
        raise Fail(f"{what} không thành công: {reason[:300] or f'mã {done.returncode}'}")
    return out.decode("utf-8", "replace") if isinstance(out, bytes) else out


def git(*args: str, timeout: float = 120) -> str:
    return run(["git", "-C", str(REPO), "-c", "core.hooksPath=/dev/null", *args], f"git {args[0]}", timeout=timeout)


def checkout(ref: str) -> None:
    # máy tắt đúng lúc git đang ghi thì file khoá nằm lại và chặn mọi lần sau. Thư mục này chỉ aip dùng, đang giữ lock()
    for name in ("index.lock", "HEAD.lock"):
        (REPO / ".git" / name).unlink(missing_ok=True)
    git("checkout", "--quiet", "--force", "--detach", ref)


def app_memory() -> str:
    """Để lại một phần RAM cho PostgreSQL và hệ thống: app ngốn hết RAM thì chỉ app bị dừng."""
    total = int(re.search(r"MemTotal:\s+(\d+)", Path("/proc/meminfo").read_text())[1]) // 1024
    return f"{max(1024, total - 768)}m"


def compose_command(config: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    env = clean_env(**config, STATE_DIR=str(STATE), CONFIG_DIR=str(ETC), APP_MEMORY=app_memory())
    return ["docker", "compose", "--project-name", PROJECT, "--project-directory", str(REPO), "--env-file", "/dev/null",
            "-f", str(REPO / "docker-compose.yml"), "-f", str(REPO / f"deploy/compose.{config['EDGE_MODE']}.yml")], env


def compose(*args: str, what: str = "", timeout: float = 300, config: dict[str, str] | None = None, **kw) -> str:
    cmd, env = compose_command(config or read_config())
    return run([*cmd, *args], what or f"docker compose {args[0]}", timeout=timeout, env=env, **kw)


# --- file, cấu hình, trạng thái ---------------------------------------------------------------------------------------

def write_file(path: Path, data: str | bytes, mode: int) -> None:
    """Ghi nguyên tử, đúng quyền ngay từ đầu."""
    raw = data.encode() if isinstance(data, str) else data
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            os.fchmod(handle.fileno(), mode)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def read_config() -> dict[str, str]:
    try:
        text = (ETC / "config.env").read_text(encoding="utf-8")
    except FileNotFoundError:
        raise Fail("Máy chủ này chưa cài AI Provider. Chạy: sudo bash deploy/deploy.sh") from None
    config = dict(line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#"))
    check_config(config)
    return config


def check_config(config: dict[str, str]) -> None:
    """Mọi giá trị đi vào docker compose đều phải qua đây."""
    if not DOMAIN_RE.fullmatch(config.get("DOMAIN", "")):
        raise Fail("Tên miền không hợp lệ. Ví dụ đúng: ai.example.com.")
    if config.get("EDGE_MODE") not in MODES:
        raise Fail(f"Kiểu kết nối phải là một trong: {', '.join(MODES)}.")
    if not VERSION_RE.fullmatch(config.get("APP_VERSION", "")):
        raise Fail("APP_VERSION không hợp lệ.")
    prefix = config.get("NETWORK_PREFIX", "")
    try:
        private = ipaddress.ip_network(f"{prefix}.0/24").is_private
    except ValueError:
        private = False
    if not private:
        raise Fail("Dải mạng nội bộ phải là 3 số đầu của một dải riêng, ví dụ 10.213.77.")
    clean_ips(config.get("ADMIN_ALLOWED_IPS", ""))


def write_config(config: dict[str, str]) -> None:
    check_config(config)
    names = ("DOMAIN", "EDGE_MODE", "ADMIN_ALLOWED_IPS", "NETWORK_PREFIX", "APP_VERSION")
    write_file(ETC / "config.env", "# Do lệnh aip quản lý. Đổi bằng: aip setup\n"
               + "".join(f"{name}={config.get(name, '')}\n" for name in names), 0o600)


def private_file(path: Path):
    """File khoá: 0600, nếu không thì người dùng bất kỳ trên máy cũng giữ khoá được."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)
    return os.fdopen(fd, "r+")


@contextlib.contextmanager
def lock(wait_s: float = 0):
    """Mỗi lúc chỉ một việc đổi hệ thống được chạy (cài, cập nhật, sao lưu, khôi phục)."""
    STATE.mkdir(mode=0o755, parents=True, exist_ok=True)
    with private_file(STATE / "lock") as handle:
        started = time.monotonic()
        deadline = started + wait_s
        told = False
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Busy("Đang có việc khác chạy (cập nhật hoặc sao lưu). Thử lại sau ít phút.") from None
                if not told and time.monotonic() - started > 2:
                    told = True
                    say("Đang chờ việc khác chạy xong (cập nhật hoặc sao lưu)...")
                time.sleep(0.5)
        yield


_state_lock = threading.Lock()


def update_state(**values) -> dict:
    """Sửa state.json cho app đọc. File khoá riêng vì cả daemon lẫn lệnh tay đều ghi."""
    path = STATE / "control/out/state.json"
    with _state_lock, private_file(STATE / "state.lock") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {"schema": 1, "current": "", "latest": "", "checked_at": 0, "check_error": "", "heartbeat": 0,
                     "versions": [], "backup": {"at": 0, "error": ""}, "job": None}
        state.update(values)
        write_file(path, json.dumps(state, ensure_ascii=False), 0o644)
        return state


class Job:
    """Việc đang chạy, hiện trên giao diện web."""

    def __init__(self, job_id: str, version: str) -> None:
        self.data = {"id": job_id, "action": "update", "version": version, "phase": "queued", "message": "",
                     "started_at": int(time.time()), "finished_at": None}
        update_state(job=self.data)

    def phase(self, name: str, message: str = "") -> None:
        self.data.update(phase=name, message=message[:500])
        if name in {"done", "failed", "rolled_back"}:
            self.data["finished_at"] = int(time.time())
        update_state(job=self.data)
        say(f"[{name}] {message}" if message else f"[{name}]")


# --- phiên bản -------------------------------------------------------------------------------------------------------

def version_key(version: str) -> tuple[int, ...]:
    if not VERSION_RE.fullmatch(version):
        raise Fail("Phiên bản không hợp lệ.")
    return tuple(int(part) for part in version.split("."))


def parse_changelog(text: str) -> dict[str, tuple[str, str]]:
    """{phiên bản: (ngày, ghi chú)} từ CHANGELOG.md với tiêu đề dạng `## 1.2.0 - 2026-12-30`."""
    result: dict[str, tuple[str, str]] = {}
    parts = re.split(r"^## +(\S+)(?: +- +(\d{4}-\d{2}-\d{2}))? *$", text, flags=re.M)
    for version, date, notes in zip(parts[1::3], parts[2::3], parts[3::3], strict=True):
        if VERSION_RE.fullmatch(version):
            result[version] = (date or "", notes.strip()[:4000])
    return result


def newer_versions(current: str) -> list[str]:
    tags = [line[1:] for line in git("tag", "--list", "v*").split() if VERSION_RE.fullmatch(line[1:])]
    return sorted((v for v in tags if version_key(v) > version_key(current)), key=version_key, reverse=True)


def check() -> dict:
    """Hỏi repo xem có phiên bản mới không."""
    current = read_config()["APP_VERSION"]
    try:
        git("fetch", "--quiet", "--force", "--prune", "origin", "+refs/tags/v*:refs/tags/v*")
        found = newer_versions(current)[:20]
        notes = parse_changelog(git("show", f"v{found[0]}:CHANGELOG.md")) if found else {}
    except Fail as exc:
        return update_state(current=current, checked_at=int(time.time()), check_error=str(exc)[:300])
    versions = [{"version": v, "date": notes.get(v, ("", ""))[0], "notes": notes.get(v, ("", ""))[1]} for v in found]
    return update_state(current=current, latest=found[0] if found else current, checked_at=int(time.time()),
                        check_error="", versions=versions)


# --- sao lưu ---------------------------------------------------------------------------------------------------------

def psql(sql: str, timeout: float = 300) -> str:
    return compose("exec", "-T", "db", "psql", "-U", "postgres", "-d", "postgres", "-qAtX", "-v", "ON_ERROR_STOP=1",
                   what="Lệnh cơ sở dữ liệu", timeout=timeout, input=sql.encode())


def reset_role() -> None:
    """App không phải chủ database nên không khoá hay xoá được nó, nhưng vẫn đổi được cài đặt và mật khẩu của chính role
    mình. Trả về như lúc cài trước mỗi lần cần tới."""
    psql("\\set password `cat /run/secrets/db_password`\n"
         "ALTER ROLE aiprovider RESET ALL;\nALTER ROLE aiprovider IN DATABASE aiprovider RESET ALL;\n"
         "ALTER ROLE aiprovider LOGIN PASSWORD :'password';\n")


def load_dump(dump: Path, name: str, timeout: int = 1500) -> None:
    """Nạp file dump vào một database mới, phân quyền giống init.sh."""
    psql(f"DROP DATABASE IF EXISTS {name} WITH (FORCE);\nCREATE DATABASE {name};\n"
         f"REVOKE ALL ON DATABASE {name} FROM PUBLIC;\nGRANT CONNECT ON DATABASE {name} TO aiprovider, aibackup;\n"
         f"\\connect {name}\nGRANT CREATE ON SCHEMA public TO aiprovider;\n")
    with open(dump, "rb") as source:
        # bằng role của app: hàm hay trigger cài trong bản sao lưu không chạy được với quyền superuser
        compose("exec", "-T", "db", "timeout", str(timeout), "pg_restore", "-U", "aiprovider", "-d", name,
                "--no-owner", "--no-privileges", "--exit-on-error", "--single-transaction",
                what="Nạp cơ sở dữ liệu", timeout=timeout + 300, stdin=source)


def swap_database(name: str) -> None:
    """Đưa database `name` vào thay database đang dùng, trong một giao dịch."""
    psql("DROP DATABASE IF EXISTS aiprovider_old WITH (FORCE);\n"
         f"SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity WHERE datname IN ('aiprovider', '{name}');\n"
         "BEGIN;\nALTER DATABASE aiprovider RENAME TO aiprovider_old;\n"
         f"ALTER DATABASE {name} RENAME TO aiprovider;\nGRANT CONNECT ON DATABASE aiprovider TO aiprovider, aibackup;\nCOMMIT;\n")


def drop_database(name: str) -> None:
    try:
        psql(f"DROP DATABASE IF EXISTS {name} WITH (FORCE);\n")
    except Fail as exc:
        say(f"[cảnh báo] Chưa xoá được dữ liệu tạm {name}, lần sau sẽ xoá: {exc}")


def snapshot() -> None:
    """Chép nguyên database khi app đã dừng, để quay lui. Không chạy mã nào trong database, nên dù app cố tình tạo thứ
    không nạp lại được từ file sao lưu thì vẫn quay lui được."""
    psql("DROP DATABASE IF EXISTS aiprovider_prev WITH (FORCE);\n")
    size = int(psql("SELECT pg_database_size('aiprovider');\n"))
    if shutil.disk_usage("/var/lib").free < size + MIN_FREE_BYTES // 3:
        raise Fail(f"Ổ đĩa không đủ chỗ để chép dữ liệu trước khi cập nhật (cần thêm {size // 1024**2 + 1024} MB trống).")
    psql("SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity WHERE datname='aiprovider';\n"
         "CREATE DATABASE aiprovider_prev TEMPLATE aiprovider STRATEGY FILE_COPY;\n"
         "REVOKE ALL ON DATABASE aiprovider_prev FROM PUBLIC;\n", timeout=1800)


def swap_back() -> None:
    """Về lại bản chép của snapshot(). Không còn bản chép nghĩa là lần trước đã đổi xong rồi mới bị ngắt."""
    compose("up", "-d", "--wait", "db", what="Bật PostgreSQL")
    if psql("SELECT 1 FROM pg_database WHERE datname='aiprovider_prev';\n").strip():
        swap_database("aiprovider_prev")
    drop_database("aiprovider_old")


PACK_DATA = """
cd /data
[ -d accounts ] || exec tar czf - -T /dev/null
[ "$(du -sk --apparent-size accounts | cut -f1)" -lt 1048576 ] || { echo "Thư mục accounts lớn hơn 1 GB" >&2; exit 3; }
exec timeout 600 tar czf - --ignore-failed-read accounts
"""
# giải nén xong hết rồi mới thay thư mục đang dùng
UNPACK_DATA = """
set -e
cd /data
rm -rf .new && mkdir .new
timeout 600 tar xzf - -C .new --no-same-owner
chown -R 10001:10001 .new
"""
SWAP_DATA = """
set -e
cd /data
if [ -d .new/accounts ]; then rm -rf .old; [ ! -e accounts ] || mv accounts .old; mv .new/accounts accounts; fi
rm -rf .new .old
"""
DATA_CAPS = ("DAC_OVERRIDE", "CHOWN", "FOWNER")


def data_shell(script: str, access: str, *caps: str) -> list[str]:
    """Chạy một đoạn sh trên thư mục dữ liệu của app, trong container không mạng."""
    return ["docker", "run", "--rm", "-i", "--network", "none", "--read-only", "--cap-drop", "ALL",
            *(f"--cap-add={cap}" for cap in caps), "--security-opt", "no-new-privileges:true", "--user", "0:0",
            "-v", f"{PROJECT}_data:/data:{access}", "--entrypoint", "sh", app_image(), "-c", script]


def backup(kind: str, check: bool = False) -> Path:
    """Một file .tar gồm cơ sở dữ liệu, thư mục đăng nhập Codex và phiên bản. Không kèm khoá giải mã.

    App có thể đã bị chiếm: đọc DB bằng role aibackup (đọc được mọi bảng, không ghi, không phải superuser) nên app
    không chặn được, và thứ lạ trong thư mục dữ liệu không được làm hỏng việc sao lưu hay cập nhật.
    `check`: nạp thử vào database tạm. Hỏng thì vẫn giữ file nhưng đặt tên khác, để không đẩy bản tốt đi."""
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    version = read_config()["APP_VERSION"]
    if shutil.disk_usage(BACKUPS).free < MIN_FREE_BYTES // 3:
        raise Fail("Ổ đĩa sắp đầy (còn dưới 1 GB), không sao lưu được.")
    with tempfile.TemporaryDirectory(dir=BACKUPS, prefix=".tmp-") as tmp:
        dump, data = Path(tmp) / "db.dump", Path(tmp) / "data.tar.gz"
        reset_role()
        with open(dump, "wb") as out:
            compose("exec", "-T", "db", "timeout", "1500", "pg_dump", "-U", "aibackup", "-Fc",
                    "--lock-wait-timeout=60s", "--no-large-objects", "aiprovider",
                    what="Sao lưu cơ sở dữ liệu", timeout=1800, stdout=out)
        try:
            with open(data, "wb") as out:
                run(data_shell(PACK_DATA, "ro", "DAC_READ_SEARCH"), "Sao lưu đăng nhập Codex", timeout=900, ok=(0, 1),
                    stdout=out)
        except Fail as exc:
            say(f"[cảnh báo] {exc} Bản sao lưu này không có đăng nhập Codex.")
            data.unlink(missing_ok=True)
        broken = warning = ""
        size = int(psql("SELECT pg_database_size('aiprovider');\n")) if check else 0
        if check and shutil.disk_usage("/var/lib").free < 2 * size + MIN_FREE_BYTES // 3:
            # nạp thử tốn thêm cỡ cả database và WAL, trên cùng ổ với database đang chạy
            warning = "Đã sao lưu nhưng chưa nạp thử vì ổ đĩa còn ít chỗ trống."
            say(f"[cảnh báo] {warning}")
        elif check:
            try:
                load_dump(dump, "aiprovider_check", timeout=600)
            except Fail as exc:
                kind, broken = "loi", str(exc)
            drop_database("aiprovider_check")
        meta = json.dumps({"version": version, "created_at": int(time.time()),
                           "key": key_mark(ETC / "secrets/master_key")}).encode()
        while (BACKUPS / (name := f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}-{version}.tar")).exists():
            time.sleep(0.2)  # hai bản trong cùng một giây không được đè nhau
        partial = Path(tmp) / name
        with tarfile.open(partial, "w") as tar:
            info = tarfile.TarInfo("meta.json")
            info.size = len(meta)
            tar.addfile(info, io.BytesIO(meta))
            tar.add(dump, "db.dump")
            if data.exists():
                tar.add(data, "data.tar.gz")
        partial.chmod(0o600)
        target = BACKUPS / name
        os.replace(partial, target)
    for old_kind, keep in KEEP.items():
        for old in sorted(BACKUPS.glob(f"{old_kind}-*.tar"))[:-keep]:
            old.unlink()
    if broken:
        raise Fail(f"Đã ghi {target.name} nhưng nạp thử không được: {broken}")
    update_state(backup={"at": int(time.time()), "error": warning})
    return target


def backup_failed(exc: BaseException) -> None:
    """Báo lên web. Giữ nguyên lúc sao lưu tốt gần nhất."""
    reason = str(exc) if isinstance(exc, Fail) else type(exc).__name__
    update_state(backup={"at": 0, **(update_state().get("backup") or {}), "error": reason[:300]})


def restoring_copy() -> Path:
    """Bản chép của file sao lưu nằm ở nơi khác. Tên không có đuôi .tar nên không bị tính là một bản sao lưu."""
    return BACKUPS / ".restoring"


@contextlib.contextmanager
def within_reach(path: Path):
    """Đưa file sao lưu vào nơi dịch vụ nền đọc được: nó không thấy /root, /home, /tmp, mà máy tắt ngang lúc khôi phục
    thì chính nó phải làm nốt. Lệnh gõ tay kết thúc kiểu nào thì bản chép cũng không còn cần nữa."""
    require_no_journal()  # việc dở có thể đang cần chính bản chép này
    copy = restoring_copy()
    try:
        if not path.is_relative_to(BACKUPS.resolve()):
            try:
                copy.unlink(missing_ok=True)
                if shutil.disk_usage(BACKUPS).free < path.stat().st_size + MIN_FREE_BYTES // 3:
                    raise Fail(f"Ổ đĩa không đủ chỗ để chép thêm file sao lưu. Chuyển hẳn file đó vào {BACKUPS} rồi khôi phục lại.")
                with open(path, "rb") as source, open(os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
                    shutil.copyfileobj(source, out, 1024**2)
                    out.flush()
                    os.fsync(out.fileno())
            except OSError as exc:
                raise Fail(f"Không chép được file sao lưu vào {BACKUPS}: {exc}") from exc
            path = copy
        yield path
    finally:
        copy.unlink(missing_ok=True)


def restore(path: Path, journal: dict) -> None:
    """Khôi phục khi app đang dừng. DB cũ chỉ bị thay khi bản mới nạp xong trọn vẹn. Chạy lại lần nữa vẫn đúng.
    Báo lỗi nghĩa là DB cũ còn nguyên, trừ khi không hỏi được PostgreSQL. Còn lại swap_codex()."""
    with tarfile.open(path) as tar, tempfile.TemporaryDirectory(dir=BACKUPS, prefix=".tmp-") as tmp:
        names = [name for name in ("db.dump", "data.tar.gz") if name in tar.getnames()]
        for name in names:
            member = tar.extractfile(name)
            if member is None:
                raise Fail("File sao lưu bị hỏng.")
            with open(Path(tmp) / name, "wb") as out:
                shutil.copyfileobj(member, out)
        if "data.tar.gz" in names:
            with open(Path(tmp) / "data.tar.gz", "rb") as source:
                run(data_shell(UNPACK_DATA, "rw", *DATA_CAPS), "Đọc đăng nhập Codex", timeout=900, stdin=source)
        compose("up", "-d", "--wait", "db", what="Bật PostgreSQL")
        reset_role()
        load_dump(Path(tmp) / "db.dump", "aiprovider_new")
        journal.update(swapping=True, codex="data.tar.gz" in names)
        save_journal(journal)
        try:
            swap_database("aiprovider_new")
        except Fail:
            if not swapped(journal):
                raise


def swapped(journal: dict) -> bool:
    """DB đã là bản trong file sao lưu chưa. Hỏi thẳng PostgreSQL, vì có thể bị ngắt đúng lúc đã đổi mà chưa kịp ghi lại.
    Đổi là một giao dịch: xong thì không còn database tên aiprovider_new, chưa xong thì nó còn đó."""
    if journal["restored"] or not journal.get("swapping"):
        return journal["restored"]
    compose("up", "-d", "--wait", "db", what="Bật PostgreSQL")
    # lệnh đổi của lần bị ngắt có thể vẫn chạy tiếp trong container: cắt nó trước, để câu trả lời không đổi nữa
    psql("SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
         "WHERE datname='postgres' AND usename='postgres' AND pid<>pg_backend_pid();\n")
    return not psql("SELECT 1 FROM pg_database WHERE datname='aiprovider_new';\n").strip()


def swap_codex(journal: dict) -> str:
    """Đổi nốt thư mục đăng nhập Codex đã giải nén sẵn, không cần tới file sao lưu nữa. DB đã đổi rồi nên lỗi ở đây chỉ
    báo lại chứ không dừng: app vẫn chạy được, chỉ có Codex phải đăng nhập lại."""
    if not journal.get("codex"):
        return ""
    try:
        run(data_shell(SWAP_DATA, "rw", *DATA_CAPS), "Nạp lại đăng nhập Codex", timeout=300)
    except (Fail, OSError) as exc:
        return (f"Dữ liệu đã khôi phục nhưng đăng nhập Codex thì chưa: {exc} Hãy khôi phục lại lần nữa, hoặc đăng nhập "
                "lại Codex trên web.")
    return ""


def backup_meta(path: Path) -> dict:
    try:
        with tarfile.open(path) as tar:
            meta = json.loads(tar.extractfile("meta.json").read(4096))
        version_key(meta["version"])
    except (tarfile.TarError, KeyError, ValueError, TypeError, AttributeError, OSError):
        raise Fail(f"Không đọc được file sao lưu {path}.") from None
    return meta


def backup_version(path: Path) -> str:
    return backup_meta(path)["version"]


def key_mark(path: Path) -> str:
    """Vài ký tự để nhận ra khoá giải mã, không đủ để suy ngược ra khoá."""
    return hashlib.sha256(b"backup:" + path.read_bytes().strip()).hexdigest()[:12]


def check_backup_key(path: Path) -> None:
    """Khác khoá thì vẫn nạp được dữ liệu, nhưng mọi token và mã 2 bước trong đó đều hỏng."""
    wanted, current = backup_meta(path).get("key"), ETC / "secrets/master_key"
    if wanted in (None, key_mark(current)):  # bản 1.0.0 không ghi khoá
        return
    found = next((f for f in BACKUPS.glob("master_key*") if key_mark(f) == wanted), None)
    raise Fail("File này được mã hoá bằng một master_key khác với khoá đang dùng. "
               + (f"Khoá đúng là {found}. Chạy: cp {found} {current} rồi khôi phục lại." if found else
                  f"Tìm lại khoá của lần cài đó, chép đè vào {current} rồi khôi phục lại.")
               + " Dữ liệu đang có trên máy sẽ không đọc được nữa, nên chép khoá hiện tại ra nơi khác nếu còn cần.")


# --- bật, tắt, cập nhật ----------------------------------------------------------------------------------------------

def stop_app() -> None:
    """Dừng app rồi cắt các phiên nó để lại trong DB: câu lệnh đang chạy vẫn giữ khoá bảng và chỗ kết nối dù app đã tắt."""
    # tìm theo nhãn chứ không qua file compose: khi quay lui, file đó có thể đang thiếu vì git bị ngắt giữa chừng
    found = run(["docker", "ps", "-q", *APP_FILTER], "Tìm container của app").split()
    if found:
        run(["docker", "stop", *found], "Dừng app", timeout=300)
    with contextlib.suppress(Fail):  # PostgreSQL đang tắt thì không còn phiên nào
        psql("SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity WHERE usename='aiprovider';\n")


def start_app(timeout: int = 240) -> None:
    """Bật DB và app theo cấu hình hiện tại, chờ tới khi app khoẻ."""
    compose("up", "-d", "--wait", "--wait-timeout", str(timeout), "db", what="Khởi động PostgreSQL", timeout=timeout + 60)
    reset_role()
    compose("up", "-d", "--remove-orphans", "--wait", "--wait-timeout", str(timeout), "app",
            what="Khởi động app", timeout=timeout + 60)


def edge_firewall() -> None:
    """Quy tắc cho cổng do Docker mở (ufw không chạm tới được chúng), mất khi khởi động lại máy nên daemon đặt lại.

    Kiểu proxy: IP ngoài Cloudflare không bắt tay TLS được, vì chứng chỉ có ghi tên miền nên sẽ lộ IP máy chủ.
    Mọi kiểu: container không gọi được địa chỉ metadata của nhà cung cấp VPS, nơi có thể chứa khoá của máy chủ."""
    config = read_config()
    subnet = f"{config['NETWORK_PREFIX']}.0/24"

    def iptables(*args: str, **kw) -> str:
        return run(["iptables", "-w", "10", *args], "Đặt quy tắc mạng", **kw)

    # iptables -S in ra đúng thứ tự này, nên so được từng chữ. Nhãn để không đụng quy tắc chủ máy tự đặt.
    label = "-m comment --comment ai-provider"
    wanted = [f"-s {subnet} -d 169.254.169.254/32 -p tcp -m tcp --dport 80 {label} -j DROP"]
    if config["EDGE_MODE"] == "proxy":
        wanted.append(f"-d {config['NETWORK_PREFIX']}.2/32 -p tcp -m tcp --dport 443 {label} -j AIP-EDGE")
    allowed = [f"-A AIP-EDGE -s {net} -j RETURN" for net in (subnet, *CLOUDFLARE_V4)] + ["-A AIP-EDGE -j DROP"]
    current = iptables("-S", "DOCKER-USER").splitlines()
    ours = [line for line in current if "--comment ai-provider " in line]
    chain = iptables("-S", "AIP-EDGE", ok=(0, 1)).splitlines()[1:]
    if sorted(ours) == sorted(f"-A DOCKER-USER {rule}" for rule in wanted) and (len(wanted) == 1 or chain == allowed):
        return
    rules = ["*filter", ":AIP-EDGE - [0:0]", *allowed, *(line.replace("-A", "-D", 1) for line in ours),
             *(f"-I DOCKER-USER {rule}" for rule in wanted), "COMMIT", ""]
    run(["iptables-restore", "-w", "10", "--noflush"], "Đặt quy tắc mạng", input="\n".join(rules).encode())


def remove_edge_firewall() -> None:
    ours = [line for line in run(["iptables", "-w", "10", "-S", "DOCKER-USER"], "Xem quy tắc mạng").splitlines()
            if "--comment ai-provider " in line]
    # khai báo chuỗi là tạo mới hoặc làm rỗng, nên xoá được dù trước đó có hay chưa
    rules = ["*filter", ":AIP-EDGE - [0:0]", *(line.replace("-A", "-D", 1) for line in ours), "-X AIP-EDGE", "COMMIT", ""]
    run(["iptables-restore", "-w", "10", "--noflush"], "Gỡ quy tắc mạng", input="\n".join(rules).encode())


_firewall_problem = ""


def try_firewall() -> None:
    global _firewall_problem
    problem = ""
    try:
        edge_firewall()
    except Fail as exc:
        # Caddy vẫn tự ngắt IP ngoài Cloudflare, chỉ mất lớp giấu IP
        problem = str(exc)
        if problem != _firewall_problem:
            say(f"[cảnh báo] {problem}")
    _firewall_problem = problem


def start_edge(wait_tunnel: bool = False) -> None:
    # Caddy không tự đọc lại cấu hình nên tạo lại cho chắc
    compose("up", "-d", "--no-deps", "--force-recreate", "--wait", "caddy", what="Khởi động Caddy")
    if read_config()["EDGE_MODE"] == "tunnel":
        # tunnel nối được hay không còn tuỳ Cloudflare và token, không nói lên bản app tốt hay hỏng
        wait = ["--wait", "--wait-timeout", "90"] if wait_tunnel else []
        compose("up", "-d", "--no-deps", *wait, "cloudflared", what="Kết nối Cloudflare Tunnel", timeout=150)
    probe_edge()
    try_firewall()


def start(wait_tunnel: bool = False) -> None:
    start_app()
    start_edge(wait_tunnel)


def probe_edge() -> None:
    """Caddy có đọc được cấu hình và có gọi tới được app không."""
    code = ("import socket,sys\ns=socket.create_connection(('caddy',int(sys.argv[1])),5)\ns.close()")
    port = "80" if read_config()["EDGE_MODE"] == "tunnel" else "443"
    for attempt in range(10):
        try:
            compose("exec", "-T", "app", "python", "-c", code, port, what="Kiểm tra Caddy", timeout=20)
            return
        except Fail:
            if attempt == 9:
                raise
            time.sleep(2)


def compose_image(service: str, config: dict[str, str] | None = None) -> str:
    spec = json.loads(compose("config", "--format", "json", what="Đọc docker-compose.yml", config=config))
    return spec["services"][service]["image"]


def pg_major() -> str:
    return re.search(r"postgres:(\d+)", compose_image("db"))[1]


def app_image() -> str:
    return compose_image("app")


def pull_images(config: dict[str, str] | None = None) -> None:
    compose("pull", "--quiet", what="Tải image", timeout=3600, config=config)


def journal_path() -> Path:
    """Có file này nghĩa là một việc đang dở. Mất điện hay bị ngắt thì daemon đọc nó để đưa app chạy lại."""
    return STATE / "journal.json"


def save_journal(journal: dict) -> None:
    write_file(journal_path(), json.dumps(journal), 0o600)


def require_no_journal(setup_ok: bool = False) -> None:
    """`setup_ok`: việc này thay cho lần đổi cấu hình còn dở được, không cần chờ nó xong."""
    try:
        kind = json.loads(journal_path().read_text()).get("kind")
    except FileNotFoundError:
        return
    if kind != "setup":
        raise Fail("Một việc trước đó còn dở, dịch vụ ai-provider-updater đang xử lý. Xem: aip logs updater")
    if not setup_ok:
        raise Fail("Lần đổi cấu hình trước chưa xong và app chưa chạy lại được. Chạy: aip setup")


def installed_mark() -> Path:
    """Có file này nghĩa là app đã từng chạy được trên máy này, tức là có cấu hình cũ để quay về."""
    return STATE / "installed"


def do_update(version: str, job_id: str, wait_s: float = MANUAL_WAIT_S) -> None:
    """Cập nhật lên `version`. Lỗi ở bước nào cũng đưa về đúng bản cũ và dữ liệu cũ."""
    with lock(wait_s=wait_s):
        require_no_journal()
        job = Job(job_id, version)
        try:
            _update(version, job)
        except BaseException as exc:
            if not isinstance(exc, Fail):
                close_stale_job()
            elif job.data["finished_at"] is None:
                job.phase("failed", str(exc))
            raise


def _update(version: str, job: Job) -> None:
    config = read_config()
    current = config["APP_VERSION"]
    old_image, old_claude = app_image(), claude_spec()["version"]
    job.phase("fetch")
    state = check()
    if state["check_error"]:
        raise Fail(state["check_error"])
    if version not in newer_versions(current):
        raise Fail(f"Không có phiên bản {version} mới hơn bản đang chạy ({current}).")
    if git("status", "--porcelain", "--untracked-files=no").strip():
        raise Fail(f"Bộ cài trong {REPO} đã bị sửa tay. Hoàn tác bằng: git -C {REPO} checkout -- . rồi thử lại.")
    if shutil.disk_usage("/var/lib").free < MIN_FREE_BYTES:
        raise Fail("Ổ đĩa còn dưới 3 GB, không đủ chỗ để cập nhật.")
    journal = {"kind": "update", "version": version, "from_version": current, "from_commit": git("rev-parse", "HEAD").strip(),
               "stopped": False, "snapshot": False, "restored": False, "job": job.data}
    save_journal(journal)
    try:
        major = pg_major()
        checkout(git("rev-parse", "--verify", f"refs/tags/v{version}^{{commit}}").strip())
        if (REPO / "VERSION").read_text().strip() != version:
            raise Fail(f"Bản phát hành v{version} ghi sai số phiên bản trong file VERSION.")
        job.phase("build")
        # bản mới tự chuẩn bị thứ nó cần thêm (khoá mới, thư mục mới, dịch vụ hệ thống, Claude Code)
        run([sys.executable, "-I", str(REPO / "deploy/aip.py"), "prepare"], "Chuẩn bị bản mới", timeout=PREPARE_S + 120,
            env=clean_env(AIP_PREPARE_S=str(PREPARE_S)))
        if pg_major() != major:
            raise Fail("Bản mới đổi phiên bản lớn của PostgreSQL, cần làm tay theo ghi chú phát hành.")
        config["APP_VERSION"] = version
        pull_images(config)
        job.phase("backup")
        journal["stopped"] = True
        save_journal(journal)
        stop_app()
        snapshot()
        journal["snapshot"] = True
        save_journal(journal)
        try:
            backup("update")
        except Fail as exc:
            # đã có bản chép để quay lui: app bị chiếm không được chặn bản vá bằng cách làm hỏng sao lưu
            say(f"[cảnh báo] Không ghi được file sao lưu, vẫn cập nhật tiếp: {exc}")
            backup_failed(exc)
        job.phase("switch")
        write_config(config)
        start()
        job.phase("verify")
        time.sleep(15)
        compose("up", "-d", "--no-recreate", "--wait", "--wait-timeout", "60", "app", what="Kiểm tra sau cập nhật")
    except BaseException as exc:
        reason = str(exc) if isinstance(exc, Fail) else f"lỗi {type(exc).__name__}"
        rollback(journal, job, reason)
        if isinstance(exc, Fail):
            raise
        raise Fail(f"Cập nhật dừng giữa chừng: {reason}") from exc
    journal_path().unlink()
    drop_database("aiprovider_prev")
    update_state(current=version)
    check()
    job.phase("done", f"Đang chạy bản {version}.")
    prune_images(old_image, app_image())
    prune_claude({old_claude, claude_spec()["version"]})


def rollback(journal: dict, job: Job, reason: str) -> None:
    say(f"Quay về bản {journal['from_version']}: {reason}")
    reason = reason.rstrip(". ") + "."
    config = read_config()
    config["APP_VERSION"] = journal["from_version"]
    try:
        if journal["stopped"] and not journal["restored"]:
            # trước mọi việc có thể lỗi: bản mới mà còn chạy thì những gì nó nhận thêm sẽ mất khi đổi về dữ liệu cũ
            stop_app()
        checkout(journal["from_commit"])
        with contextlib.suppress(OSError):  # bản 1.3 trở về trước không có file này
            # bước prepare đã báo tình trạng của bản mới, trong khi app vẫn dùng Claude Code của bản cũ
            claude_state(claude_spec()["version"])
        if not journal["stopped"]:
            journal_path().unlink(missing_ok=True)
            job.phase("failed", f"{reason} App vẫn chạy bản cũ, không bị gián đoạn.")
            return
        if journal["snapshot"] and not journal["restored"]:
            write_config(config)
            # không đụng tới đăng nhập Codex: token có thể vừa được đổi mới, bản cũ sẽ không dùng được nữa
            swap_back()
            # từ đây app cũ có thể nhận dữ liệu mới, nên không bao giờ được quay lại thêm lần nữa
            journal["restored"] = True
            save_journal(journal)
        write_config(config)
        start_app()
    except Fail as exc:
        job.phase("failed", f"{reason} Quay về bản cũ chưa được: {exc} Máy chủ sẽ tự thử lại.")
        raise
    journal_path().unlink(missing_ok=True)
    drop_database("aiprovider_prev")  # có thể còn sót khi bị ngắt lúc đang chép
    update_state(current=journal["from_version"])
    with contextlib.suppress(Fail):
        start_edge()
    job.phase("rolled_back", f"{reason} Đã quay về bản {journal['from_version']} với dữ liệu cũ.")


def recover() -> None:
    """Làm nốt việc dở: máy tắt, daemon chết, hoặc lần quay lui trước chưa xong. Gọi khi đang giữ khoá."""
    try:
        journal = json.loads(journal_path().read_text())
    except FileNotFoundError:
        return
    say(f"Có việc dở ({journal['kind']}), đang xử lý...")
    if journal["kind"] == "update":
        job = Job(journal["job"]["id"], journal["version"])
        rollback(journal, job, "Lần cập nhật trước bị ngắt giữa chừng.")
        return
    if journal["kind"] == "restore":
        stop_app()
        try:
            problem = finish_restore(journal)
        except Exception as exc:  # file sao lưu mất, hỏng hay ổ đĩa đầy đều không được để app dừng mãi
            problem = give_up_restore(journal, exc)
        if problem:
            say(f"[lỗi] {problem}")
    elif journal["kind"] == "import":
        finish_import()
    elif journal["kind"] == "setup":
        compose("down", what="Gỡ container")  # có thể đang ở mạng của cấu hình kia
    start()
    journal_path().unlink()
    restoring_copy().unlink(missing_ok=True)


def close_stale_job() -> None:
    """Bị ngắt ở chỗ không cần quay lui: đóng việc lại, nếu không web báo bận mãi. Gọi khi đang giữ khoá."""
    job = update_state()["job"]
    if job and job["finished_at"] is None and not journal_path().exists():
        done = job["version"] == read_config()["APP_VERSION"]
        job.update(phase="done" if done else "failed", finished_at=int(time.time()),
                   message="" if done else "Bị ngắt giữa chừng. App vẫn chạy bản cũ.")
        update_state(job=job)


def prune_images(*keep: str) -> None:
    """Xoá image app của các bản cũ hơn, kể cả loại tự build của bản 1.3 trở về trước. Không đụng image khác."""
    with contextlib.suppress(Fail):
        repos = {app_image().partition("@")[0].rpartition(":")[0], "ai-provider"}
        wanted = {run(["docker", "image", "inspect", "--format", "{{.Id}}", ref], "Xem image").strip() for ref in keep}
        for repo in repos:
            found = run(["docker", "image", "ls", "--no-trunc", "--format", "{{.ID}}", repo], "Liệt kê image").split()
            for image in sorted(set(found) - wanted):
                with contextlib.suppress(Fail):
                    run(["docker", "image", "rm", image], "Xoá image cũ")


# --- Claude Code -----------------------------------------------------------------------------------------------------

class Retry(Exception):
    """Lần tải này hỏng, thử lại có thể được."""


def claude_spec() -> dict[str, str]:
    """Đúng một phiên bản Claude Code đi với bản app này, tải từ nơi phát hành chính thức của Anthropic."""
    data = json.loads((REPO / "deploy/claude.json").read_text(encoding="utf-8"))
    return {"version": data["version"], **data[os.uname().machine]}


def claude_ready(version: str) -> bool:
    return (STATE / "claude" / version / "claude").is_file()


def claude_state(version: str, busy: bool = False, percent: int = 0, error: str = "") -> None:
    update_state(claude={"version": version, "ready": claude_ready(version), "busy": busy, "percent": percent,
                         "error": error[:300], "at": int(time.time())})


def download(url: str, sha512: str, part: Path, deadline: float, progress) -> None:
    """Tải vào `part`, nối tiếp phần đã có từ lần trước. Xong thì nội dung đã đúng chữ ký."""
    digest = hashlib.sha512()
    with open(part, "ab+") as out:
        out.seek(0)
        while chunk := out.read(1 << 20):
            digest.update(chunk)
        have = total = out.tell()
        request = urllib.request.Request(url, headers={"Range": f"bytes={have}-"} if have else {})
        try:
            with urllib.request.urlopen(request, timeout=10) as reply:
                if have and reply.status != 206:
                    out.truncate(0)
                    digest, have = hashlib.sha512(), 0
                total = have + int(reply.headers.get("Content-Length") or 0)
                if total > 1 << 30:
                    raise Retry("file lớn bất thường")
                while chunk := reply.read(1 << 18):
                    out.write(chunk)
                    digest.update(chunk)
                    have += len(chunk)
                    progress(have, total)
                    if time.monotonic() > deadline:
                        raise Fail(f"mạng chậm, mới được {have * 100 // max(total, 1)}%. Làm lại thì tải tiếp từ đó")
        except urllib.error.HTTPError as exc:
            if exc.code != 416:  # 416: phần đã có là đủ cả file
                raise Retry(f"máy chủ tải trả mã {exc.code}") from None
        except OSError as exc:
            raise Retry(f"mất kết nối ({getattr(exc, 'reason', None) or type(exc).__name__})") from None
    if have < total:
        raise Retry("kết nối bị ngắt giữa chừng")
    if base64.b64encode(digest.digest()).decode() != sha512:
        part.unlink()
        raise Retry("file tải về không đúng bản gốc của Anthropic")


def install_claude(wait_s: float, force: bool = False) -> None:
    """Tải Claude Code nếu chưa có. `force`: tải lại dù đã có, bản đang dùng chỉ bị thay khi bản mới tải xong."""
    spec = claude_spec()
    version, folder = spec["version"], STATE / "claude"
    part, deadline = STATE / f"claude-{version}.part", time.monotonic() + wait_s
    with private_file(STATE / "claude.lock") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise Busy("Đang tải Claude Code, thử lại sau ít phút.") from None
                time.sleep(0.5)
        if claude_ready(version) and not force:
            claude_state(version)
            return
        shown = 0.0

        def progress(have: int, total: int) -> None:
            nonlocal shown, failures, moved
            failures, moved = 0, time.monotonic()
            if moved - shown > 3:
                shown = moved
                claude_state(version, busy=True, percent=min(99, have * 100 // max(total, 1)))

        failures = wrong = 0
        moved = time.monotonic()  # lần cuối có thêm dữ liệu
        try:
            for old in folder.glob(".new-*"):  # lần trước bị ngắt lúc đang giải nén, mỗi bản sót hơn 300 MB
                shutil.rmtree(old, ignore_errors=True)
            if shutil.disk_usage(STATE).free < MIN_FREE_BYTES // 3:
                raise Fail("ổ đĩa còn dưới 1 GB")
            claude_state(version, busy=True)
            say(f"Đang tải Claude Code {version} từ Anthropic...")
            while True:
                try:
                    download(spec["url"], spec["sha512"], part, deadline, progress)
                    break
                except Retry as exc:
                    failures += 1
                    wrong += not part.exists()
                    # tường lửa im lặng bỏ gói thì mỗi lần thử mất vài phút, thử đủ 5 lần là bắt người cài chờ nửa giờ
                    stuck = time.monotonic() - moved > 60
                    if stuck or failures >= 5 or wrong >= 3 or time.monotonic() + failures * 3 > deadline:
                        raise Fail(str(exc)) from None
                    time.sleep(failures * 3)
            with tarfile.open(part) as tar, tempfile.TemporaryDirectory(dir=folder, prefix=".new-") as tmp:
                with tar.extractfile("package/claude") as source, open(Path(tmp) / "claude", "wb") as out:
                    shutil.copyfileobj(source, out, 1 << 20)
                    os.fchmod(out.fileno(), 0o755)
                    out.flush()
                    os.fsync(out.fileno())
                (folder / version).mkdir(mode=0o755, exist_ok=True)
                os.replace(Path(tmp) / "claude", folder / version / "claude")
            part.unlink()
        except Exception as exc:
            reason = str(exc) if isinstance(exc, Fail) else type(exc).__name__
            claude_state(version, error=reason)
            raise Fail(f"Chưa tải được Claude Code {version}: {reason}.") from None
        claude_state(version)
        say(f"Đã có Claude Code {version}.")


def prune_claude(keep: set[str]) -> None:
    for path in (STATE / "claude").iterdir():
        if VERSION_RE.fullmatch(path.name) and path.name not in keep:
            shutil.rmtree(path, ignore_errors=True)
    for path in STATE.glob("claude-*.part"):
        if path.stem.removeprefix("claude-") not in keep:
            path.unlink(missing_ok=True)


_claude_job: threading.Thread | None = None


def claude_in_background(force: bool = False) -> None:
    """Tải ở luồng riêng: mạng chậm không được làm chậm việc sao lưu, cập nhật."""
    global _claude_job

    def work() -> None:
        try:
            install_claude(PREPARE_S, force)
        except Exception as exc:
            say(f"[lỗi] {exc if isinstance(exc, Fail) else type(exc).__name__}")

    if _claude_job is None or not _claude_job.is_alive():
        _claude_job = threading.Thread(target=work, daemon=True)
        _claude_job.start()


# --- daemon ----------------------------------------------------------------------------------------------------------

def take_request() -> dict | None:
    """Lấy yêu cầu do app ghi. Thư mục này do container kiểm soát nên không tin gì ở đây: không theo symlink,
    không chờ FIFO, không đọc quá 1 KB."""
    folder = os.open(STATE / "control/in", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fd = os.open("request.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        except FileNotFoundError:
            return None
        except OSError:
            fd = -1
        raw, late = b"", False
        if fd >= 0:
            try:
                info = os.fstat(fd)
                if stat.S_ISREG(info.st_mode):
                    raw, late = os.read(fd, 1025), time.time() - info.st_mtime > REQUEST_TTL_S
            finally:
                os.close(fd)
        try:
            os.unlink("request.json", dir_fd=folder)
        except IsADirectoryError:
            with contextlib.suppress(OSError):
                os.rmdir("request.json", dir_fd=folder)
        except FileNotFoundError:
            pass  # app vừa tự xoá
    finally:
        os.close(folder)
    request = parse_request(raw)
    return {**request, "late": late} if request else None


def parse_request(raw: bytes) -> dict | None:
    if not raw or len(raw) > 1024:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("id"), str) or not re.fullmatch(r"[0-9a-f]{32}", data["id"]):
        return None
    if data.get("action") in ("check", "claude"):
        return {"id": data["id"], "action": data["action"]}
    if data.get("action") == "update" and isinstance(data.get("version"), str) and VERSION_RE.fullmatch(data["version"]):
        return {"id": data["id"], "action": "update", "version": data["version"]}
    return None


def heartbeat() -> None:
    while True:
        with contextlib.suppress(Exception):
            update_state(heartbeat=int(time.time()))
        time.sleep(HEARTBEAT_S)


def last_backup_at() -> float:
    return max((f.stat().st_mtime for f in BACKUPS.glob("*.tar")), default=0.0)


def auto_backup() -> None:
    with lock():
        if not journal_path().exists():
            # sót lại khi lần cập nhật hay khôi phục trước bị ngắt ở bước dọn dẹp
            drop_database("aiprovider_prev")
            restoring_copy().unlink(missing_ok=True)
        try:
            say(f"Đã sao lưu: {backup('auto', check=True)}")
        except Exception as exc:
            backup_failed(exc)
            raise


def refuse(request: dict, reason: str) -> None:
    """Báo cho web biết yêu cầu không được làm. Việc khác đang chạy thì giữ nguyên tiến độ của nó."""
    job = update_state()["job"]
    if job is None or (job["finished_at"] is not None and job["id"] != request["id"]):
        Job(request["id"], request["version"]).phase("failed", reason)


def daemon() -> None:
    prepare()
    installed_mark().touch()  # dịch vụ này chỉ được bật sau khi app đã chạy. Cần cho máy cài từ bản 1.0.0
    threading.Thread(target=heartbeat, daemon=True).start()
    own_version = (REPO / "VERSION").read_text()
    next_check = next_backup = next_recover = 0.0
    last_request = -5.0
    next_firewall = next_stale = next_claude = 0.0
    claude_state(claude_spec()["version"])
    while True:
        now = time.monotonic()
        try:
            if now >= next_stale:
                next_stale = now + 60
                with contextlib.suppress(Fail), lock():
                    close_stale_job()
            if now >= next_firewall and (ETC / "config.env").exists():
                next_firewall = now + 60
                try_firewall()
            if now >= next_claude:
                next_claude = now + 600
                if not claude_ready(claude_spec()["version"]):
                    claude_in_background()
            if journal_path().exists() and now >= next_recover:
                next_recover = now + 300
                with lock():
                    recover()
                next_recover = 0.0  # chỉ lần phục hồi lỗi mới phải chờ, việc dở sau đó là chuyện khác
            # app gửi dồn dập thì yêu cầu nằm chờ, cái sau đè cái trước
            request = take_request() if now - last_request >= 5 else None
            if request:
                last_request = now
            if now >= next_check or (request and request["action"] == "check"):
                next_check = now + CHECK_EVERY_S
                check()
            if request and request["action"] == "claude":
                claude_in_background(force=True)
            if request and request["action"] == "update":
                try:
                    if request["late"]:
                        raise Fail("Máy chủ bận việc khác nên yêu cầu này đã quá hạn. Hãy bấm cập nhật lại.")
                    do_update(request["version"], request["id"], wait_s=60)
                except Fail as exc:
                    refuse(request, str(exc))
                    raise
            if now >= next_backup:
                next_backup = now + 1800
                if time.time() - last_backup_at() >= BACKUP_EVERY_S:
                    auto_backup()
        except Busy:
            # lệnh gõ tay đang chạy: thử lại sớm, đừng bỏ cả lượt sao lưu hay lượt phục hồi
            next_recover, next_backup = min(next_recover, now + 10), min(next_backup, now + 60)
        except Fail as exc:
            say(f"[lỗi] {exc}")
        except Exception as exc:
            # app bày trò trong control/in hoặc hết ổ đĩa cũng không được làm dịch vụ này chết
            say(f"[lỗi] {type(exc).__name__}: {exc}")
        if (REPO / "VERSION").read_text() != own_version:
            say("Bộ cài đã đổi, khởi động lại dịch vụ.")
            return
        time.sleep(2)


UNIT_TEXT = f"""[Unit]
Description=AI Provider: kiem tra phien ban, cap nhat, sao luu
After=docker.service network-online.target
Wants=network-online.target
Requires=docker.service

[Service]
ExecStart=/usr/bin/python3 -I {REPO}/deploy/aip.py daemon
Restart=always
RestartSec=5
UMask=0022
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=yes
ProtectKernelModules=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
RestrictRealtime=yes
LockPersonality=yes

[Install]
WantedBy=multi-user.target
"""


def has_data() -> bool:
    return bool(run(["docker", "volume", "ls", "-q", "--filter", f"name=^{PROJECT}_db$"], "Xem dữ liệu cũ").strip())


def prepare() -> None:
    """Tạo những gì còn thiếu. Chạy lại bao nhiêu lần cũng được, không đổi khoá đã có."""
    for path, mode in ((ETC, 0o700), (ETC / "secrets", 0o700), (STATE, 0o755), (STATE / "home", 0o700), (STATE / "claude", 0o755),
                       (STATE / "control", 0o755), (STATE / "control/in", 0o700), (STATE / "control/out", 0o755),
                       (BACKUPS, 0o700)):
        path.mkdir(mode=mode, parents=True, exist_ok=True)
        path.chmod(mode)
    os.chown(STATE / "control/in", APP_UID, APP_UID)
    new = {"master_key": lambda: secrets.token_hex(32), "setup_code": lambda: secrets.token_urlsafe(12),
           "db_password": lambda: secrets.token_urlsafe(32), "db_admin_password": lambda: secrets.token_urlsafe(32)}
    missing = [name for name in new if not (ETC / "secrets" / name).exists()]
    if {"master_key", "db_password"} & set(missing):
        if has_data():
            raise Fail(f"Máy này đã có dữ liệu nhưng thiếu khoá trong {ETC}/secrets ({', '.join(missing)}). "
                       "Chép lại khoá cũ rồi chạy lại.")
    for name in missing:
        write_secret(name, new[name]())
    write_secret("app_db_password", (ETC / "secrets/db_password").read_text())
    for path in (ETC / "secrets").iterdir():
        path.chmod(secret_mode(path.name))  # người dùng có thể tự chép master_key cũ vào với quyền khác
    write_file(COMMAND, f'#!/bin/sh\nexec /usr/bin/python3 -I {REPO}/deploy/aip.py "$@"\n', 0o755)
    if not UNIT.exists() or UNIT.read_text() != UNIT_TEXT:
        write_file(UNIT, UNIT_TEXT, 0o644)
        run(["systemctl", "daemon-reload"], "Nạp dịch vụ hệ thống")


def secret_mode(name: str) -> int:
    """PostgreSQL và cloudflared không chạy bằng root trong container nên file của chúng phải đọc được bởi user khác.
    Trên máy chủ thì thư mục secrets là 0700 của root, không ai khác vào được."""
    return 0o444 if name in {"db_password", "db_admin_password", "tunnel_token"} else 0o400


def write_secret(name: str, value: str) -> None:
    write_file(ETC / "secrets" / name, value.strip() + "\n", secret_mode(name))


# --- cài đặt ---------------------------------------------------------------------------------------------------------

def ask(question: str, default: str = "") -> str:
    try:
        answer = input(f"{question}{f' [{default}]' if default else ''}: ").strip()
    except EOFError:
        raise NoInput("Thiếu thông tin và không có bàn phím để hỏi. Xem: aip setup --help") from None
    return answer or default


def retry(step):
    """Gọi `step` tới khi người dùng nhập đúng."""
    while True:
        try:
            return step()
        except NoInput:
            raise
        except Fail as exc:
            say(f"  {exc} Thử lại, hoặc Ctrl C để dừng.")


def choose(question: str, options: list[str], default: int = 0) -> int:
    """Số thứ tự được chọn, tính từ 0."""
    say(f"\n{question}")
    for number, option in enumerate(options, 1):
        say(f"  {number}. {option}")
    while True:
        answer = ask(f"Chọn 1-{len(options)}", str(default + 1) if options else "")
        if answer.isascii() and answer.isdigit() and 1 <= int(answer) <= len(options):
            return int(answer) - 1


def confirm(question: str, assume: bool, default: str = "c") -> bool:
    return assume or ask(f"{question} (c/k)", default).lower() in {"c", "co", "có", "y", "yes"}


def clean_domain(text: str) -> str:
    """Nhận cả địa chỉ chép từ trình duyệt."""
    domain = re.sub(r"^https?://", "", text.strip().lower()).split("/")[0].rstrip(".")
    if not DOMAIN_RE.fullmatch(domain):
        raise Fail("Tên miền không hợp lệ. Ví dụ đúng: ai.example.com.")
    return domain


def clean_ips(text: str) -> str:
    text = "" if text.strip() == "-" else ",".join(re.split(r"[\s,]+", text.strip(" ,\t")))
    for item in filter(None, text.split(",")):
        try:
            ipaddress.ip_network(item, strict=False)
        except ValueError:
            raise Fail(f"IP được phép vào trang quản trị không hợp lệ: {item}.") from None
    return text


def read_text(path: str) -> str:
    try:
        return Path(path).read_text()
    except (OSError, UnicodeDecodeError):
        raise Fail(f"Không đọc được file {path}.") from None


def read_pem(label: str, given: str | None) -> str:
    if given:
        return read_text(given)
    say(f"Dán {label} rồi Enter (từ dòng -----BEGIN tới dòng -----END):")
    lines: list[str] = []
    while not (lines and lines[-1].startswith("-----END")):
        try:
            lines.append(input().strip())
        except EOFError:
            raise NoInput(f"Chưa dán đủ {label}.") from None
    text = "\n".join(filter(None, lines))
    if ("PRIVATE KEY" in text) != ("Key" in label):
        raise Fail(f"Đây không phải {label}, hai ô này dễ dán nhầm chỗ cho nhau.")
    return text


def check_certificate(cert: str, key: str, domain: str) -> None:
    def openssl(*args: str, text: str) -> str:
        return run(["openssl", *args], "Kiểm tra chứng chỉ", input=text.encode()).strip()

    public = openssl("x509", "-noout", "-pubkey", text=cert)
    if public != openssl("pkey", "-pubout", text=key):
        raise Fail("Chứng chỉ và khoá riêng không phải một cặp.")
    if "does match" not in openssl("x509", "-noout", "-checkhost", domain, text=cert):
        raise Fail(f"Chứng chỉ không dành cho {domain}.")
    if "will not expire" not in run(["openssl", "x509", "-noout", "-checkend", str(30 * 86400)], "Kiểm tra hạn chứng chỉ",
                                    input=cert.encode(), ok=(0, 1)):
        raise Fail("Chứng chỉ đã hết hạn hoặc sắp hết hạn trong 30 ngày.")


def check_tunnel_token(token: str) -> str:
    # người dùng hay dán cả lệnh "cloudflared service install eyJ..."
    token = token.strip().split()[-1] if token.strip() else ""
    try:
        data = json.loads(base64.b64decode(token + "=" * (-len(token) % 4), validate=True))
        if {"a", "t", "s"} <= set(data):
            return token
    except (ValueError, binascii.Error, TypeError):
        pass
    raise Fail("Token của Tunnel không đúng. Đó là chuỗi dài bắt đầu bằng eyJ trong trang tạo Tunnel của Cloudflare.")


def check_token_unused(token: str) -> str:
    """Hai cloudflared chung một token thì Cloudflare chia lượt truy cập cho cả hai, web nào cũng lúc được lúc không."""
    # container của web này đọc token từ file nên không bị tính ở đây
    ids = run(["docker", "ps", "-q"], "Xem container").split()
    commands = b""
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        with contextlib.suppress(OSError):
            commands += path.read_bytes()
    if token.encode() in commands or (ids and token in run(["docker", "inspect", *ids], "Xem container", ok=(0, 1))):
        raise Fail("Token này là của một tunnel đang chạy trên máy cho web khác. Hãy tạo một tunnel MỚI cho web này.")
    return token


def check_ports(mode: str, old_mode: str = "") -> None:
    ports = {"dns": {80, 443}, "proxy": {443}}
    ours = run(["docker", "ps", "-q", "--filter", f"name=^{PROJECT}-caddy-1$"], "Xem container").strip()
    for port in sorted(ports.get(mode, set()) - (ports.get(old_mode, set()) if ours else set())):
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("0.0.0.0", port))
            except OSError:
                raise Fail(f"Cổng {port} đang có chương trình khác dùng (xem: ss -ltnp). Dừng nó, hoặc chọn kiểu tunnel "
                           "vì kiểu đó không cần mở cổng.") from None


def check_dns(domain: str, mode: str) -> str:
    """Câu cảnh báo nếu DNS chưa khớp với kiểu đã chọn, rỗng nếu ổn."""
    if mode == "tunnel":
        return ""
    try:
        found = {info[4][0] for info in socket.getaddrinfo(domain, 443, type=socket.SOCK_STREAM)}
    except OSError:
        return f"Tên miền {domain} chưa có bản ghi DNS."
    v4 = {ipaddress.ip_address(a) for a in found if ":" not in a}
    behind = bool(v4) and all(any(a in net for net in CLOUDFLARE_V4) for a in v4)
    if mode == "proxy":
        return "" if behind else f"Tên miền {domain} chưa bật đám mây màu cam trong Cloudflare."
    if behind:
        return f"Tên miền {domain} đang bật đám mây màu cam. Kiểu dns cần tắt nó (DNS only)."
    if any(":" in a for a in found):
        return f"Tên miền {domain} có bản ghi AAAA (IPv6). Hãy xoá bản ghi đó, máy chủ chỉ phục vụ IPv4."
    own = own_ip()
    if own and ipaddress.ip_address(own) not in v4:
        return f"Tên miền {domain} trỏ về {', '.join(map(str, v4))}, còn IP máy chủ này là {own}."
    return ""


def own_ip() -> str:
    """IPv4 công khai của máy chủ, rỗng nếu không biết."""
    try:
        with urllib.request.urlopen("https://1.1.1.1/cdn-cgi/trace", timeout=5) as reply:
            own = dict(line.split("=", 1) for line in reply.read(4096).decode().splitlines() if "=" in line)["ip"]
        return str(ipaddress.IPv4Address(own))
    except (OSError, KeyError, ValueError):
        return ""


def firewall_active() -> bool:
    return bool(shutil.which("ufw")) and "Status: active" in run(["ufw", "status"], "Xem tường lửa")


def setup_firewall(mode: str) -> None:
    run(["apt-get", "install", "-y", "-q", "ufw"], "Cài ufw", timeout=600)
    ports = set(re.findall(r"^port (\d+)$", run(["sshd", "-T"], "Đọc cổng SSH"), re.M))
    if connection := os.environ.get("SSH_CONNECTION", "").split():
        ports.add(connection[3])
    if not ports:
        raise Fail("Không xác định được cổng SSH nên không bật tường lửa, tránh khoá bạn ở ngoài.")
    for port in sorted(ports) + (["80", "443"] if mode == "dns" else ["443"] if mode == "proxy" else []):
        run(["ufw", "allow", f"{port}/tcp"], "Mở cổng")
    run(["ufw", "default", "deny", "incoming"], "Đặt tường lửa")
    run(["ufw", "--force", "enable"], "Bật tường lửa")
    say(f"Đã bật tường lửa ufw, SSH ở cổng {', '.join(sorted(ports))} vẫn mở.")


BEFORE = {
    "dns": """
Trong Cloudflare (https://dash.cloudflare.com), mục DNS:
  1. Thêm bản ghi A cho {domain}, trỏ về {ip}.
  2. Để DNS only (đám mây xám). Không tạo bản ghi AAAA.
  3. Nhà cung cấp VPS có tường lửa riêng thì mở cổng 80 và 443.""",
    "proxy": """
Trong Cloudflare (https://dash.cloudflare.com):
  1. Mục DNS: thêm bản ghi A cho {domain}, trỏ về {ip}, bật Proxied (đám mây cam).
  2. SSL/TLS > Overview: chọn Full (strict).
  3. SSL/TLS > Origin Server > Create Certificate: để định dạng PEM, tên miền phải bao gồm {domain}.
     Giữ trang đó lại để dán Origin Certificate và Private Key vào đây.
  4. Nhà cung cấp VPS có tường lửa riêng thì mở cổng 443.""",
    "tunnel": """
Tạo một tunnel MỚI và lấy token:
  1. Mở https://dash.cloudflare.com, vào Networking > Tunnels (giao diện cũ: Zero Trust > Networks > Tunnels).
  2. Bấm Create a tunnel, đặt tên tuỳ ý, chọn Docker.
  3. Chép cả dòng lệnh Cloudflare đưa ra (có đoạn dài bắt đầu bằng eyJ). KHÔNG cần chạy dòng đó.
Đừng dùng token của tunnel đang chạy web khác: các web đó sẽ lúc được lúc không.""",
}
AFTER_TUNNEL = """
Gắn tên miền vào tunnel (https://dash.cloudflare.com, mục Networking > Tunnels):
  1. Bấm vào tên tunnel, mở thẻ Routes (giao diện cũ: Public Hostname).
  2. Add route > Published application.
  3. Chọn Domain trong danh sách, phần còn lại gõ vào Subdomain, ghép lại đúng thành {domain}
  4. Service URL:  http://caddy:80
  5. Lưu lại. Nếu báo tên này đã có bản ghi DNS thì xoá bản ghi cũ trong mục DNS trước.
  6. Mở tên miền đó trong Cloudflare, vào SSL/TLS > Edge Certificates, bật Always Use HTTPS. Không bật thì ai gõ nhầm
     http:// sẽ gửi mật khẩu hay API key không mã hoá."""


def read_edge_secrets(args: argparse.Namespace, mode: str, domain: str, old: dict[str, str], interactive: bool) -> dict[str, str]:
    """Chứng chỉ hoặc token mà kiểu kết nối này cần. Rỗng nghĩa là dùng tiếp thứ đang có."""
    folder = ETC / "secrets"

    def guide() -> None:
        if interactive:
            ip = "" if mode == "tunnel" else own_ip()
            say(BEFORE[mode].format(domain=domain, ip=ip or "IP của máy chủ này"))
            say()

    def certificate() -> dict[str, str]:
        cert = read_pem("Origin Certificate của Cloudflare", args.origin_cert)
        key = read_pem("Private Key đi kèm", args.origin_key)
        check_certificate(cert, key, domain)
        return {"origin_cert": cert, "origin_key": key}

    def token() -> dict[str, str]:
        if args.tunnel_token_file:
            return {"tunnel_token": check_token_unused(check_tunnel_token(read_text(args.tunnel_token_file)))}
        try:
            pasted = getpass.getpass("Dán vào đây rồi Enter (không hiện ra màn hình): ")
        except EOFError:
            raise NoInput("Chưa có token của Tunnel.") from None
        return {"tunnel_token": check_token_unused(check_tunnel_token(pasted))}

    if mode == "dns":
        if domain != old.get("DOMAIN") or old.get("EDGE_MODE") != mode:
            guide()
        return {}
    given = args.origin_cert or args.origin_key if mode == "proxy" else args.tunnel_token_file
    if mode == "proxy":
        ready = False
        with contextlib.suppress(Fail, OSError):  # chưa có, hết hạn, hoặc của tên miền khác thì phải lấy cái mới
            check_certificate((folder / "origin_cert").read_text(), (folder / "origin_key").read_text(), domain)
            ready = True
    else:
        ready = (folder / "tunnel_token").exists()
    read = certificate if mode == "proxy" else token
    if given:
        return read()
    if ready and not (interactive and confirm(
            f"Đang có sẵn {'chứng chỉ' if mode == 'proxy' else 'token của Tunnel'}. Thay bằng cái khác?", False, "k")):
        return {}
    guide()
    return retry(read) if interactive else read()


def setup(args: argparse.Namespace) -> None:
    old: dict[str, str] = {}
    with contextlib.suppress(Fail):
        old = read_config()
    interactive = sys.stdin.isatty() and not args.yes
    names = list(MODES)

    def pick(value: str | None, name: str, question: str, clean) -> str:
        if value is not None or not interactive:
            return clean(value if value is not None else old.get(name, ""))
        return retry(lambda: clean(ask(question, old.get(name, ""))))

    domain = pick(args.domain, "DOMAIN", "Tên miền của web, ví dụ ai.example.com", clean_domain)
    old_mode = old.get("EDGE_MODE", "")

    def pick_mode() -> str:
        mode = args.mode or old_mode
        if args.mode is None and interactive:
            mode = names[choose("Nối web ra Internet bằng cách nào?", list(MODES.values()), names.index(mode or "tunnel"))]
        if mode not in MODES:
            raise Fail(f"Thiếu --mode ({', '.join(MODES)}).")
        check_ports(mode, old_mode)
        return mode

    mode = retry(pick_mode) if interactive and args.mode is None else pick_mode()
    new = read_edge_secrets(args, mode, domain, old, interactive)
    allowed = pick(args.admin_ips, "ADMIN_ALLOWED_IPS",
                   "\nChỉ cho các IP này vào trang quản trị (cách nhau bằng dấu phẩy, bỏ trống là mọi nơi, '-' để xoá)", clean_ips)
    firewall = args.firewall or (interactive and not firewall_active()
                                 and confirm("Bật tường lửa ufw? Chỉ còn SSH và cổng của web này mở được từ ngoài, web khác chạy "
                                             "trên máy sẽ bị chặn.", False, "k"))
    warning = check_dns(domain, mode)
    if interactive:
        say(f"\nSẽ cài như sau:\n  Địa chỉ web       https://{domain}\n  Nối ra Internet   {MODES[mode]}\n"
            f"  Trang quản trị    {f'chỉ mở cho {allowed}' if allowed else 'mở từ mọi nơi, cần đăng nhập'}\n"
            "  Cơ sở dữ liệu     PostgreSQL trong Docker, không mở ra ngoài")
    if warning:
        say(f"\nLưu ý: {warning}")
    if interactive and not confirm("\nBắt đầu?", False):
        raise Fail("Đã dừng, chưa thay đổi gì.")
    with lock(wait_s=MANUAL_WAIT_S):
        require_no_journal(setup_ok=True)
        if old:
            old = read_config()  # có thể vừa được cập nhật từ web trong lúc hỏi đáp
        ran = bool(old) and installed_mark().exists()  # lần cài trước hỏng thì không có gì để quay về
        config = {"DOMAIN": domain, "EDGE_MODE": mode, "ADMIN_ALLOWED_IPS": allowed,
                  "NETWORK_PREFIX": args.network_prefix or old.get("NETWORK_PREFIX", "10.213.77"),
                  "APP_VERSION": (REPO / "VERSION").read_text().strip()}
        check_config(config)
        prepare()
        say("\nĐang tải và khởi động, lần đầu mất vài phút...")
        pull_images(config)  # app cũ vẫn chạy với cấu hình cũ trong lúc này
        try:
            if not ran:  # app đã chạy thì dịch vụ nền lo, đổi token hay tên miền không phải chờ mạng tới npm
                install_claude(PREPARE_S)
        except Fail as exc:
            # chưa có Claude Code thì web và Codex vẫn chạy
            say(f"[cảnh báo] {exc} Vẫn cài tiếp, máy chủ sẽ tự tải lại sau.")
        if firewall:
            setup_firewall(mode)
        folder = ETC / "secrets"
        previous = {name: (folder / name).read_text() for name in new if (folder / name).exists()}
        if ran:
            save_journal({"kind": "setup"})  # máy tắt ngang thì dịch vụ nền bật lại app
        try:
            for name, value in new.items():
                write_secret(name, value)
            write_config(config)
            if old and old["NETWORK_PREFIX"] != config["NETWORK_PREFIX"]:
                compose("down", what="Gỡ mạng cũ", config=old)
            start(wait_tunnel=True)
        except BaseException:  # kể cả Ctrl C
            if ran:
                say("Không chạy được với cấu hình mới, đang quay lại cấu hình cũ...")
                for name, value in previous.items():
                    write_secret(name, value)
                if old["NETWORK_PREFIX"] != config["NETWORK_PREFIX"]:
                    compose("down", what="Gỡ mạng mới")
                write_config(old)
                start()  # hỏng nữa thì nhật ký còn đó, dịch vụ nền thử tiếp
                journal_path().unlink()
            raise
        journal_path().unlink(missing_ok=True)
        installed_mark().touch()
    update_state(current=config["APP_VERSION"])
    run(["systemctl", "enable", "ai-provider-updater"], "Bật dịch vụ cập nhật")
    run(["systemctl", "restart", "ai-provider-updater"], "Bật dịch vụ cập nhật")
    say("App đã chạy.")
    try:
        finish_public(config, interactive)
    except KeyboardInterrupt:
        say("\nBỏ qua bước kiểm tra. Kiểm tra sau bằng: aip check")
    say(f"\nXong. Địa chỉ web: https://{config['DOMAIN']}")
    show_setup_code(config)
    say("Mở menu quản lý bất cứ lúc nào bằng lệnh: aip")


def show_setup_code(config: dict[str, str]) -> None:
    if user_count():
        say("Đã có tài khoản chủ sở hữu, đăng nhập như bình thường.")
        return
    say(f"Mã thiết lập để tạo tài khoản chủ sở hữu: {(ETC / 'secrets/setup_code').read_text().strip()}\n"
        f"Mở https://{config['DOMAIN']}, nhập mã này và tạo tài khoản NGAY. Đừng gửi mã cho ai.\n\n"
        f"QUAN TRỌNG: chép file {ETC}/secrets/master_key về nơi khác. Mất nó thì bản sao lưu không dùng được.")


# --- kiểm tra từ internet ----------------------------------------------------------------------------------------------

def fetch_public(domain: str, *options: str) -> tuple[int, str, str, str]:
    """(mã thoát của curl, mã HTTP, header, thân) của một địa chỉ mà chỉ app này trả lời đúng."""
    done = subprocess.run(["curl", "-sS", "-i", "--max-time", "15", *options, "-w", "\n%{http_code}", f"https://{domain}/v1/models"],
                          capture_output=True, stdin=subprocess.DEVNULL, env=clean_env())
    raw, _, status = done.stdout.decode("utf-8", "replace").rpartition("\n")
    head, _, body = raw.partition("\r\n\r\n")
    return done.returncode, status, head.lower(), body


def instance_id() -> str:
    """Dấu của riêng bản cài này, app gửi kèm trong header X-Instance (backend/app/main.py)."""
    password = (ETC / "secrets/db_password").read_text().strip()
    return hashlib.sha256(f"instance:{password}".encode()).hexdigest()[:16]


def explain_public(mode: str, domain: str, instance: str, code: int, status: str, head: str, body: str) -> tuple[str, str]:
    """("ok" | "wait" | "bad", câu giải thích). "wait": chờ thêm chút có thể được."""
    cloudflare = "\ncf-ray:" in head
    # hai kiểu này luôn gặp Cloudflare trước, không gặp thì bản ghi DNS sai chứ không phải máy chủ
    direct = {"dns": "", "proxy": "Kiểm tra bản ghi DNS đã bật Proxied (đám mây cam) chưa.",
              "tunnel": "Nếu còn bản ghi DNS cũ của tên này thì xoá đi rồi gắn lại vào tunnel."}[mode]
    if code == 6:
        return "bad", f"Chưa tìm thấy {domain}. Tên miền chưa được thêm, hoặc vừa thêm nên phải chờ một hai phút."
    if code in (35, 51, 60):
        if mode == "dns":
            return "wait", (f"{domain} chưa có chứng chỉ HTTPS. App tự xin, thường mất dưới một phút. Lâu hơn thì tên miền chưa trỏ "
                            "về máy chủ này, hoặc tường lửa của nhà cung cấp VPS chặn cổng 80. Xem: aip logs caddy")
        return "wait", (f"{domain} chưa có chứng chỉ HTTPS dùng được. Mới thêm vào Cloudflare thì chờ vài phút. Tên hai cấp như "
                        f"a.b.ten-mien.com không có chứng chỉ miễn phí, hãy dùng tên một cấp. {direct}")
    if code:
        return "bad", f"Không nối được tới {domain} (curl mã {code}). {direct or 'Kiểm tra tường lửa của nhà cung cấp VPS.'}"
    if mode == "dns" and cloudflare:
        return "bad", f"{domain} đang bật đám mây màu cam. Kiểu này cần tắt nó (DNS only)."
    if mode != "dns" and not cloudflare:
        return "bad", f"{domain} không đi qua Cloudflare. {direct}"
    if status == "401" and '"invalid_api_key"' in body:
        if f"\nx-instance: {instance}" not in head:
            return "bad", (f"{domain} đang mở vào một máy chủ khác cũng cài app này. Bản ghi DNS hoặc tunnel còn trỏ về máy cũ.")
        return "ok", f"https://{domain} mở được từ Internet, và không có API key thì không dùng được."
    if "cf-mitigated:" in head or status in {"301", "302", "303", "307", "308", "403"}:
        return "bad", (f"Có lớp chặn đứng trước app (mã {status}). Done cũng sẽ bị chặn. Trong Cloudflare, tắt Bot Fight Mode, "
                       "Under Attack, Cloudflare Access hoặc quy tắc chuyển hướng cho tên miền này.")
    if status == "400" and "CF-Connecting-IP" in body:
        return "bad", "Cloudflare không gửi IP người truy cập. Tắt tuỳ chọn xoá header IP trong Rules > Settings (Managed Transforms)."
    if status == "530":
        return "bad", (f"Cloudflare không thấy tunnel nào đang chạy cho {domain} (mã 530 hoặc 1033). Có thể tên miền gắn nhầm vào tunnel "
                       "khác, hoặc còn bản ghi DNS cũ. Xem: aip logs cloudflared")
    if mode == "tunnel" and status == "404":
        return "bad", f"Tunnel chưa có tên miền {domain}, hoặc bạn thêm nhầm vào tunnel khác."
    if mode == "tunnel" and status in {"502", "504"}:
        return "bad", f"Tunnel không tới được app (mã {status}). Service URL phải đúng là http://caddy:80"
    if mode == "tunnel" and re.fullmatch(r"52\d", status):
        return "bad", f"{domain} còn trỏ thẳng về một máy chủ, chưa qua tunnel (mã {status}). Xoá bản ghi DNS cũ rồi gắn lại."
    if status in {"525", "526"}:
        return "bad", (f"Cloudflare không chấp nhận chứng chỉ của máy chủ (mã {status}). Chứng chỉ Origin không khớp tên miền hoặc hết "
                       "hạn. Tạo lại rồi chạy: aip setup")
    if re.fullmatch(r"52\d", status):
        return "bad", (f"Cloudflare không nối được tới máy chủ (mã {status}). Bản ghi A phải trỏ đúng IP máy chủ này, và tường lửa của "
                       "nhà cung cấp VPS phải mở cổng 443.")
    if status in {"502", "503", "504"}:
        return "bad", f"App chưa trả lời (mã {status}). Xem: aip logs"
    if status == "200":
        return "bad", f"{domain} đang mở ra một trang khác, không phải app này."
    return "bad", f"{domain} trả mã {status or 'lạ'}, không phải câu trả lời của app này."


def public_state(config: dict[str, str]) -> tuple[str, str]:
    mode, domain, instance = config["EDGE_MODE"], config["DOMAIN"], instance_id()
    found = fetch_public(domain)
    if found[0] == 6:  # DNS của máy chủ có thể còn nhớ "chưa có tên này"
        found = fetch_public(domain, "--doh-url", "https://1.1.1.1/dns-query")
    state, message = explain_public(mode, domain, instance, *found)
    if mode == "dns" and found[0] in (7, 28):
        # nhiều VPS không tự gọi được vào IP công khai của chính nó
        inside = explain_public(mode, domain, instance, *fetch_public(domain, "--resolve", f"{domain}:443:127.0.0.1"))
        if inside[0] == "ok":
            message = (f"Trên máy chủ thì app trả lời đúng, nhưng chưa nối được qua IP công khai. Hãy thử mở https://{domain} bằng điện "
                       "thoại. Không mở được thì tường lửa của nhà cung cấp VPS đang chặn cổng 443.")
    if state != "ok" and found[0] != 6 and "đám mây" not in message and (hint := check_dns(domain, mode)):
        message += f" {hint}"
    return state, message


def finish_public(config: dict[str, str], interactive: bool) -> None:
    """Mở thử web như người ngoài. Có người ngồi trước máy thì chỉ chỗ sai rồi thử lại tới khi được."""
    say(f"Mở thử https://{config['DOMAIN']} từ Internet...")
    deadline = time.monotonic() + 90
    state, message = public_state(config)
    while state == "wait" and time.monotonic() < deadline:
        time.sleep(5)
        state, message = public_state(config)
    if state != "ok" and interactive and config["EDGE_MODE"] == "tunnel":
        say(AFTER_TUNNEL.format(domain=config["DOMAIN"]))
    while state != "ok" and interactive:
        say(f"\n  Chưa được: {message}")
        if ask("  Sửa xong thì bấm Enter để thử lại (gõ b để bỏ qua)").lower() == "b":
            break
        state, message = public_state(config)
    if state == "ok":
        say(f"Đạt: {message}")
        return
    if not interactive:
        say(f"Chưa được: {message}")
        if config["EDGE_MODE"] == "tunnel":
            say(AFTER_TUNNEL.format(domain=config["DOMAIN"]))
    say("Sửa xong thì kiểm tra lại bằng: aip check")


# --- lệnh tay --------------------------------------------------------------------------------------------------------

def require_db() -> None:
    if not compose("ps", "-q", "--status", "running", "db", what="Xem PostgreSQL").strip():
        raise Fail("App đang dừng. Chạy trước: aip start")


def app_state() -> str:
    line = run(["docker", "ps", "-a", *APP_FILTER, "--format", "{{.State}} {{.Status}}"], "Xem app").strip()
    if not line:
        return "chưa chạy"
    if not line.startswith("running"):
        return "đang dừng" if line.startswith(("exited", "created")) else "đang lỗi, khởi động lại liên tục"
    return "chạy tốt" if "(healthy)" in line else "đang lỗi" if "(unhealthy)" in line else "đang khởi động"


def updater_active() -> bool:
    return run(["systemctl", "is-active", "ai-provider-updater"], "Xem dịch vụ", ok=(0, 3, 4)).strip() == "active"


def cmd_status() -> None:
    config = read_config()
    say(f"Phiên bản {config['APP_VERSION']}, kiểu {config['EDGE_MODE']}, https://{config['DOMAIN']}\n")
    say(compose("ps", "--all", "--format", "table {{.Service}}\t{{.Status}}"))
    say(f"App: {app_state()}")
    claude = claude_spec()["version"]
    say(f"Claude Code {claude}: {'đã có' if claude_ready(claude) else 'chưa tải được, máy chủ đang tự thử lại (aip logs updater)'}")
    say(f"Dịch vụ cập nhật và sao lưu tự động: {'đang chạy' if updater_active() else 'đang dừng (bật lại: aip start)'}")
    state = update_state()
    if state["versions"]:
        say(f"Có bản mới: {state['latest']} (cập nhật bằng: aip update, hoặc trong web)")
    if at := last_backup_at():
        say(f"Sao lưu gần nhất: {time.strftime('%d/%m/%Y %H:%M', time.localtime(at))} trong {BACKUPS}")
    if error := state["backup"]["error"]:
        say(f"[cảnh báo] Lần sao lưu tự động gần nhất bị lỗi: {error}")
    if journal_path().exists():
        say("[cảnh báo] Có một việc còn dở, dịch vụ nền đang xử lý. Xem: aip logs updater")
    say(f"Ổ đĩa còn trống: {shutil.disk_usage('/var/lib').free / 1024**3:.1f} GB")


def cmd_check() -> None:
    state, message = public_state(read_config())
    if state != "ok":
        raise Fail(message)
    say(f"Đạt: {message}")


def cmd_logs(service: str, follow: bool) -> None:
    if service == "updater":
        command, env = ["journalctl", "-u", "ai-provider-updater", "-n", "200", *(["-f"] if follow else ["--no-pager"])], clean_env()
    else:
        command, env = compose_command(read_config())
        command += ["logs", "--tail", "200", *(["-f"] if follow else ["--no-color"]), service]
    signal.signal(signal.SIGHUP, signal.SIG_DFL)  # rớt SSH thì thôi xem, đừng để lại chương trình chạy mãi
    os.execvpe(command[0], command, env)


def cmd_start() -> None:
    with lock(wait_s=MANUAL_WAIT_S):
        prepare()  # sau khi gỡ cài đặt thì dịch vụ nền không còn
        if journal_path().exists():
            recover()
        else:
            start(wait_tunnel=True)
        installed_mark().touch()
    update_state(current=read_config()["APP_VERSION"])
    run(["systemctl", "enable", "--now", "ai-provider-updater"], "Bật dịch vụ cập nhật")
    say("App đã chạy.")


def cmd_stop() -> None:
    """Dừng hẳn, kể cả sau khi khởi động lại máy. Dùng trước khi chuyển sang máy chủ khác."""
    with lock(wait_s=MANUAL_WAIT_S):
        require_no_journal(setup_ok=True)
        run(["systemctl", "disable", "--now", "ai-provider-updater"], "Tắt dịch vụ cập nhật")
        compose("stop", what="Dừng app")
        journal_path().unlink(missing_ok=True)
    say("Đã dừng. Không cập nhật và sao lưu tự động cho tới khi chạy: aip start")


def cmd_uninstall(yes: bool, purge: bool) -> None:
    config = read_config()
    if purge:
        say(f"Sẽ xoá app, toàn bộ cơ sở dữ liệu, đăng nhập AI và cấu hình. Chỉ giữ lại các file trong {BACKUPS}.")
        # không có đường tắt bằng --yes: xoá rồi thì chỉ còn bản sao lưu
        if ask("Gõ lại tên miền của web để xác nhận") != config["DOMAIN"]:
            raise Fail("Tên miền không khớp, chưa xoá gì.")
    elif not confirm("Gỡ app khỏi máy này? Dữ liệu, khoá và bản sao lưu được giữ lại.", yes, "k"):
        return
    with lock(wait_s=MANUAL_WAIT_S):
        if purge:
            try:
                if not has_data():
                    raise Fail("Không còn dữ liệu nào để sao lưu.")
                compose("up", "-d", "--wait", "db", what="Bật PostgreSQL")  # có thể đang dừng
                say(f"Đã sao lưu lần cuối: {backup('manual', check=True)}")
            except Fail as exc:
                say(f"Không sao lưu được lần cuối: {exc}")
                if not confirm("Vẫn xoá?", False, "k"):
                    raise
            # thiếu khoá này thì mọi bản sao lưu đều không giải mã được
            source, target = ETC / "secrets/master_key", BACKUPS / "master_key"
            if source.exists():  # lần xoá trước bị ngắt giữa chừng thì khoá đã được chép rồi
                if target.exists() and target.read_bytes() != source.read_bytes():
                    # khoá của lần cài trước, bản sao lưu cũ vẫn cần nó
                    target = BACKUPS / f"master_key-{time.strftime('%Y%m%d-%H%M%S')}"
                write_file(target, source.read_bytes(), 0o600)
        else:
            require_no_journal(setup_ok=True)
        run(["systemctl", "disable", "--now", "ai-provider-updater"], "Tắt dịch vụ cập nhật", ok=(0, 1, 5))
        compose("down", "--remove-orphans", *(["--volumes"] if purge else []), what="Gỡ container")
        journal_path().unlink(missing_ok=True)
        with contextlib.suppress(Fail):
            remove_edge_firewall()
        UNIT.unlink(missing_ok=True)
        run(["systemctl", "daemon-reload"], "Nạp dịch vụ hệ thống")
        if purge:
            prune_images()
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            # mất config.env là lệnh này không chạy lại được nữa, nên để nó và bộ cài sau cùng
            for folder in (ETC / "secrets", STATE, ETC, REPO):
                shutil.rmtree(folder, ignore_errors=not folder.exists())
            COMMAND.unlink(missing_ok=True)
    if purge:
        say(f"Đã xoá. Bản sao lưu và khoá giải mã còn ở {BACKUPS}, hãy chép đi nơi khác rồi tự xoá thư mục đó.\n"
            "Nhớ gỡ tunnel hoặc bản ghi DNS trên Cloudflare.")
    else:
        say("Đã gỡ, dữ liệu còn nguyên. Cài lại bằng: aip setup. Xoá hẳn dữ liệu bằng: aip uninstall --purge")


def cmd_update(version: str | None, yes: bool = False) -> None:
    state = check()
    if state["check_error"]:
        raise Fail(state["check_error"])
    if not state["versions"]:
        say(f"Đang ở bản mới nhất ({state['current']}).")
        return
    version = version or state["latest"]
    if sys.stdin.isatty() and not yes:
        for item in state["versions"]:
            say(f"\n{item['version']} {item['date']}\n{item['notes']}")
        if not confirm(f"\nCập nhật từ {state['current']} lên {version}? App dừng khoảng 10 đến 60 giây lúc chuyển bản.", False):
            return
    do_update(version, secrets.token_hex(16))


def pick_backup() -> Path:
    if not sys.stdin.isatty():
        raise Fail(f"Thiếu file sao lưu. Xem trong {BACKUPS}.")
    files = []
    for path in sorted(BACKUPS.glob("*.tar"), key=lambda f: f.stat().st_mtime, reverse=True):
        with contextlib.suppress(Fail):  # file lạ hoặc hỏng thì bỏ qua
            files.append((path, backup_version(path)))
        if len(files) == 15:
            break
    if not files:
        raise Fail(f"Chưa có bản sao lưu nào trong {BACKUPS}.")
    kinds = {"auto": "tự động", "manual": "tự tạo", "update": "trước khi cập nhật", "loi": "nạp thử bị lỗi"}
    return files[choose("Khôi phục từ bản nào (mới nhất ở trên)?", [
        f"{time.strftime('%d/%m/%Y %H:%M', time.localtime(f.stat().st_mtime))}  bản {version}, "
        f"{kinds.get(f.name.split('-')[0], f.name)}, {f.stat().st_size / 1024**2:.1f} MB" for f, version in files])][0]


def cmd_restore(path: Path | None, yes: bool, force: bool = False) -> None:
    path = (path or pick_backup()).resolve()
    current = read_config()["APP_VERSION"]
    if version_key(backup_version(path)) > version_key(current):
        raise Fail(f"File này của bản {backup_version(path)}, mới hơn bản đang chạy ({current}). Cập nhật trước.")
    check_backup_key(path)
    if not confirm("Dữ liệu hiện tại sẽ được sao lưu rồi thay bằng dữ liệu trong file. Tiếp tục?", yes):
        return
    if not force:
        require_db()  # đang dừng thì không sao lưu được dữ liệu hiện tại
    with lock(wait_s=MANUAL_WAIT_S), within_reach(path) as path:
        journal, problem = {"kind": "restore", "backup": "", "restored": False}, ""
        save_journal(journal)
        stop_app()
        try:
            try:
                say(f"Đã sao lưu dữ liệu hiện tại: {backup('manual')}")
            except Fail as exc:
                say(f"Không sao lưu được dữ liệu hiện tại: {exc}")
                if not force and not confirm("Vẫn khôi phục, bỏ dữ liệu hiện tại?", False, "k"):
                    raise
            journal["backup"] = str(path)
            save_journal(journal)
            problem = finish_restore(journal)
        except BaseException as exc:
            outcome = give_up_restore(journal, exc)
            if isinstance(exc, Exception):
                raise Fail(outcome) from exc
            say(f"[lỗi] {outcome}")
            raise
        finally:
            start()
            journal_path().unlink()
    if problem:
        raise Fail(problem)
    say("Đã khôi phục.")


def give_up_restore(journal: dict, exc: BaseException) -> str:
    """finish_restore() lỗi hoặc bị ngắt: giữ nguyên dữ liệu cũ, hoặc làm cho xong nếu DB đã đổi rồi. Trả về câu nói rõ
    app đang dùng dữ liệu nào. Không hỏi được PostgreSQL thì cũng báo lỗi, việc dở còn đó để lần sau xử lý tiếp."""
    # app sắp chạy lại và nhận dữ liệu mới, nên từ đây không bao giờ được tự nạp lại file nữa
    journal["backup"] = ""
    with contextlib.suppress(OSError):
        save_journal(journal)
    reason = str(exc)
    if isinstance(exc, (OSError, tarfile.TarError, EOFError)):
        reason = f"không đọc được file sao lưu, hoặc ổ đĩa đầy hay lỗi ({exc})."
    elif not isinstance(exc, Fail):
        reason = f"bị ngắt ({type(exc).__name__})."
    if not swapped(journal):
        return f"Khôi phục không thành công, giữ dữ liệu cũ: {reason}"
    return finish_restore(journal) or f"Dữ liệu trong file sao lưu đã được đưa vào, nhưng có lỗi sau đó: {reason}"


def finish_restore(journal: dict) -> str:
    """Làm nốt việc khôi phục, trả về điều cần báo. Có lỗi thì gọi give_up_restore()."""
    if not swapped(journal):
        if not journal["backup"]:
            return ""
        restore(Path(journal["backup"]), journal)
    journal["restored"] = True
    with contextlib.suppress(OSError):  # hết ổ đĩa cũng không sao: swapped() vẫn hỏi lại được PostgreSQL
        save_journal(journal)
    problem = swap_codex(journal)
    drop_database("aiprovider_old")
    return problem


def user_count() -> int:
    """Số người dùng trong DB, 0 nếu app chưa tạo bảng."""
    def ask_db(sql: str) -> str:
        return compose("exec", "-T", "db", "psql", "-U", "aiprovider", "-d", "aiprovider", "-qAtX", "-c", sql,
                       what="Đếm người dùng").strip()

    return int(ask_db("SELECT count(*) FROM users")) if ask_db("SELECT to_regclass('public.users')") else 0


def finish_import() -> None:
    """DB có người dùng nghĩa là đã nhập xong, khi đó phải dùng khoá của bản cũ. Nhập là một giao dịch nên không có
    trạng thái ở giữa."""
    key = ETC / "secrets/import_key"
    if user_count() and key.exists():
        write_secret("master_key", key.read_text())
    key.unlink(missing_ok=True)


def cmd_import(folder: Path, master_key: Path) -> None:
    """`folder` là thư mục dữ liệu của bản cũ: app.db, app.db-wal (nếu có) và accounts/."""
    if not (folder / "app.db").is_file():
        raise Fail(f"Không thấy app.db trong {folder}.")
    key = read_text(str(master_key)).strip()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", key):
        raise Fail("File MASTER_KEY phải chứa đúng 64 ký tự hex của bản cũ.")
    with lock(wait_s=MANUAL_WAIT_S), tempfile.TemporaryDirectory(dir=STATE, prefix="import-") as tmp:
        require_no_journal()
        if user_count():
            raise Fail("Web này đã có tài khoản. Chỉ nhập được vào bản cài mới, trước khi tạo tài khoản chủ sở hữu.")
        # container chạy import bằng user của app nên phải đọc được bản chép này
        os.chmod(tmp, 0o700)
        mounts = []
        # bản cũ chạy chế độ WAL: dữ liệu mới nhất có thể còn nằm trong app.db-wal
        for name in ("app.db", "app.db-wal"):
            if (folder / name).is_file():
                copy = Path(tmp) / name
                shutil.copyfile(folder / name, copy)
                copy.chmod(0o444)
                mounts += ["-v", f"{copy}:/{name.replace('app', 'import', 1)}:ro"]
        write_secret("import_key", key)
        save_journal({"kind": "import"})
        stop_app()
        try:
            say(compose("run", "--rm", "--no-TTY", *mounts, "-v", f"{ETC}/secrets/import_key:/run/secrets/import_key:ro",
                        "-e", "MASTER_KEY_FILE=/run/secrets/import_key", "app", "python", "/app/run.py", "import_sqlite",
                        "/import.db", what="Nhập dữ liệu cũ", timeout=1800))
            if (folder / "accounts").is_dir():
                # đăng nhập Codex nằm ở file, không nằm trong cơ sở dữ liệu
                pack = Path(tmp) / "accounts.tar.gz"
                with tarfile.open(pack, "w:gz") as tar:
                    tar.add(folder / "accounts", "accounts",
                            filter=lambda item: item if item.isfile() or item.isdir() else None)
                with open(pack, "rb") as source:
                    run(data_shell(UNPACK_DATA, "rw", *DATA_CAPS), "Chép đăng nhập Codex", timeout=900, stdin=source)
                run(data_shell(SWAP_DATA, "rw", *DATA_CAPS), "Chép đăng nhập Codex", timeout=300)
        finally:
            finish_import()
            start()
            journal_path().unlink()
    say("Đã nhập dữ liệu cũ. Xoá thư mục nguồn khi không cần nữa vì nó chứa đăng nhập.")


def app_admin(*args: str) -> None:
    require_db()
    say(compose("exec", "-T", "app", "python", "-I", "/app/entrypoint.py", "python", "/app/run.py", "admin", *args, what="Lệnh quản trị"))
    say("Nếu trang đăng nhập vẫn báo sai quá nhiều lần, chạy aip restart để vào được ngay.")


def menu() -> None:
    """Mỗi việc chạy trong tiến trình riêng: lỗi hay Ctrl C giữa chừng thì vẫn còn menu."""
    def aip(*args: str) -> None:
        say()
        # hàm rỗng chứ không phải SIG_IGN: lệnh con vẫn nhận Ctrl C như thường, còn menu thì ở lại
        signal.signal(signal.SIGINT, lambda *_: None)
        subprocess.run([sys.executable, "-I", __file__, *args])
        signal.signal(signal.SIGINT, signal.default_int_handler)

    def by_email(command: str) -> None:
        if email := ask("Email của tài khoản"):
            aip(command, "--", email)

    def logs() -> None:
        names = ["app", "caddy", "db", *(["cloudflared"] if read_config()["EDGE_MODE"] == "tunnel" else []), "updater"]
        service = names[choose("Xem log của phần nào? (Ctrl C để dừng xem)", names)]
        aip("logs", "-f", service)

    while True:
        config = read_config()
        running = app_state()
        stopped = running in {"đang dừng", "chưa chạy"}
        items = [("Xem tình trạng", lambda: aip("status")),
                 ("Kiểm tra web từ Internet", lambda: aip("check")),
                 ("Cập nhật bản mới", lambda: aip("update")),
                 ("Đổi tên miền, kiểu Cloudflare, token, chứng chỉ, IP quản trị", lambda: aip("setup")),
                 ("Sao lưu ngay", lambda: aip("backup")),
                 ("Khôi phục từ bản sao lưu", lambda: aip("restore")),
                 ("Xem log", logs),
                 ("Xem mã thiết lập tài khoản chủ sở hữu", lambda: aip("setup-code")),
                 ("Đặt lại mật khẩu cho một tài khoản", lambda: by_email("reset-password")),
                 ("Tắt xác thực 2 bước cho một tài khoản", lambda: by_email("disable-2fa")),
                 ("Khởi động lại", lambda: aip("restart")),
                 ("Chạy lại app", lambda: aip("start")) if stopped else ("Dừng app", lambda: aip("stop")),
                 ("Gỡ cài đặt", lambda: aip("uninstall"))]
        say(f"\nAI Provider {config['APP_VERSION']}  https://{config['DOMAIN']}\nApp: {running}. Kiểu kết nối: {config['EDGE_MODE']}.\n")
        for number, (text, _) in enumerate(items, 1):
            say(f"  {number:>2}. {text}")
        say("   0. Thoát")
        try:
            answer = ask("\nChọn")
            if answer == "0":
                return
            if not (answer.isascii() and answer.isdigit() and 1 <= int(answer) <= len(items)):
                continue
            items[int(answer) - 1][1]()
            ask("\nBấm Enter để về menu")
        except NoInput:
            return
        if (REPO / "VERSION").read_text().strip() != config["APP_VERSION"]:
            os.execv(sys.executable, [sys.executable, "-I", __file__])  # vừa cập nhật, menu cũng có thể đã đổi


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="aip", description="Quản trị AI Provider trên máy chủ này. Không ghi lệnh thì mở menu.")
    sub = root.add_subparsers(dest="command", metavar="LỆNH")
    p = sub.add_parser("setup", aliases=["install"], help="cài đặt, hoặc đổi tên miền / kiểu kết nối / token / chứng chỉ")
    p.add_argument("--mode", choices=list(MODES))
    p.add_argument("--domain")
    p.add_argument("--admin-ips", help="chỉ cho các IP này vào trang quản trị, cách nhau bằng dấu phẩy, '-' để xoá")
    p.add_argument("--origin-cert", help="kiểu proxy: file Origin Certificate")
    p.add_argument("--origin-key", help="kiểu proxy: file Private Key")
    p.add_argument("--tunnel-token-file", help="kiểu tunnel: file chứa token")
    p.add_argument("--network-prefix", help="dải mạng nội bộ, mặc định 10.213.77")
    p.add_argument("--firewall", action="store_true", help="bật ufw, chỉ mở SSH và cổng web")
    p.add_argument("--yes", action="store_true", help="không hỏi, dùng giá trị đã cho")
    sub.add_parser("status", help="xem tình trạng")
    sub.add_parser("check", help="mở thử web từ Internet, sai thì chỉ ra chỗ cần sửa")
    p = sub.add_parser("logs", help="xem log")
    p.add_argument("service", nargs="?", default="app", choices=["app", "db", "caddy", "cloudflared", "updater"])
    p.add_argument("-f", "--follow", action="store_true", help="xem liên tục, Ctrl C để dừng")
    p = sub.add_parser("update", help="cập nhật lên bản mới nhất, hoặc bản chỉ định")
    p.add_argument("version", nargs="?")
    p.add_argument("--yes", action="store_true", help="không hỏi")
    sub.add_parser("backup", help=f"sao lưu ngay vào {BACKUPS}")
    p = sub.add_parser("restore", help="khôi phục từ file sao lưu, không ghi file thì chọn trong danh sách")
    p.add_argument("file", type=Path, nargs="?")
    p.add_argument("--yes", action="store_true", help="không hỏi")
    p.add_argument("--force", action="store_true", help="vẫn khôi phục khi không sao lưu được dữ liệu hiện tại")
    p = sub.add_parser("import-sqlite", help="nhập dữ liệu từ bản cũ dùng SQLite (chỉ khi chưa có tài khoản nào)")
    p.add_argument("folder", type=Path, help="thư mục dữ liệu cũ, trong đó có app.db")
    p.add_argument("--master-key-file", type=Path, required=True)
    sub.add_parser("setup-code", help="xem lại mã tạo tài khoản chủ sở hữu, khi chưa có tài khoản nào")
    p = sub.add_parser("reset-password", help="đặt mật khẩu mới ngẫu nhiên cho một người dùng")
    p.add_argument("email")
    p = sub.add_parser("disable-2fa", help="gỡ xác thực 2 bước của một người dùng")
    p.add_argument("email")
    sub.add_parser("restart", help="khởi động lại")
    sub.add_parser("stop", help="dừng hẳn app và mọi việc tự động")
    sub.add_parser("start", help="chạy lại sau khi dừng")
    p = sub.add_parser("uninstall", help="gỡ app, giữ dữ liệu")
    p.add_argument("--yes", action="store_true", help="không hỏi")
    p.add_argument("--purge", action="store_true", help="xoá cả dữ liệu, chỉ giữ bản sao lưu. Luôn hỏi lại")
    sub.add_parser("prepare")
    sub.add_parser("daemon")
    return root


def main() -> None:
    os.umask(0o022)
    args = parser().parse_args()
    if os.geteuid() != 0:
        raise Fail("Cần quyền root. Chạy lại với sudo.")
    if args.command != "daemon":
        # rớt SSH thì vẫn làm cho xong; bị dừng bằng SIGTERM thì dọn dẹp như khi có lỗi
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    match args.command:
        case None:
            if not sys.stdin.isatty():
                parser().print_help()
                return
            read_config()
            if installed_mark().exists():
                menu()
            else:
                setup(parser().parse_args(["setup"]))  # lần cài đầu chưa xong
        case "setup" | "install":
            setup(args)
        case "status":
            cmd_status()
        case "check":
            cmd_check()
        case "logs":
            cmd_logs(args.service, args.follow)
        case "update":
            cmd_update(args.version, args.yes)
        case "backup":
            with lock(wait_s=MANUAL_WAIT_S):
                require_db()
                say(f"Đã sao lưu: {backup('manual', check=True)}")
        case "restore":
            cmd_restore(args.file, args.yes, args.force)
        case "import-sqlite":
            cmd_import(args.folder, args.master_key_file)
        case "reset-password" | "disable-2fa":
            app_admin(args.command, args.email)
        case "setup-code":
            require_db()
            show_setup_code(read_config())
        case "start":
            cmd_start()
        case "stop":
            cmd_stop()
        case "uninstall":
            cmd_uninstall(args.yes, args.purge)
        case "restart":
            with lock(wait_s=MANUAL_WAIT_S):
                require_no_journal()
                stop_app()
                start()
        case "prepare":
            prepare()
            # bản 1.3 trở về trước chỉ chờ lệnh này 120 giây
            limit = int(os.environ.get("AIP_PREPARE_S", "90"))

            def late(*_) -> None:
                # không dùng TimeoutError: socket coi đó là một địa chỉ hỏng rồi thử tiếp địa chỉ sau
                raise Fail("mạng tới npm bị chặn hoặc quá chậm")

            # tự dừng và nói lý do, trước khi bị bản cũ giết mà không kịp nói gì
            signal.signal(signal.SIGALRM, late)
            signal.alarm(limit + 15)
            install_claude(limit)
            signal.alarm(0)
        case "daemon":
            daemon()


if __name__ == "__main__":
    try:
        main()
    except Fail as exc:
        say(f"\nLỗi: {exc}", sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
