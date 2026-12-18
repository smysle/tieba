#!/usr/bin/env bash
# 在可信源码目录或扁平安装包中执行 bash deploy/install.sh，远程部署传入已上传的包。
set -euo pipefail
umask 022

pack() {
  local radar repo
  radar="$(cd "$(dirname "$0")/.." && pwd)"
  repo="$radar"
  if [ ! -f "$repo/server.py" ]; then
    repo="$(cd "$radar/.." && pwd)"
  fi
  COPYFILE_DISABLE=1 tar -czf - \
    --exclude='__pycache__' --exclude='*.pyc' --exclude='data' \
    --exclude='docs' --exclude='tests' --exclude='results' \
    -C "$repo" server.py lottery.py tieba_parse.py report.py toolbox web README.md \
    -C "$radar" app.py gossip tools deploy requirements.txt
}

if [ "${1:-}" = --pack ]; then
  pack
  exit
fi

APP_DIR="${APP_DIR:-/opt/guatan}"
PY="${PY:-python3}"
SERVICE_USER="${SERVICE_USER:-guatan}"
SERVICE_GROUP="${SERVICE_GROUP:-guatan}"
PORT="${PORT:-8788}"

if ! [[ "$PORT" =~ ^[0-9]{1,5}$ ]] || (( 10#$PORT < 1 || 10#$PORT > 65535 )); then
  echo "错误：PORT 必须是 1..65535 之间的整数。" >&2
  exit 1
fi
if [[ "$APP_DIR" != /* || "$APP_DIR" =~ [[:cntrl:]] || "$APP_DIR" == / ]]; then
  echo "错误：APP_DIR 必须是独立应用目录的绝对路径。" >&2
  exit 1
fi
if ! [[ "$SERVICE_USER" =~ ^[a-zA-Z_][a-zA-Z0-9_.-]*$ && "$SERVICE_GROUP" =~ ^[a-zA-Z_][a-zA-Z0-9_.-]*$ ]]; then
  echo "错误：请使用有效的服务用户和组名。" >&2
  exit 1
fi
if [ "$(id -u)" -ne 0 ]; then
  echo "错误：请用 root 部署，以便分离程序和数据的所有权。" >&2
  exit 1
fi

BUNDLE="${1:-}"
if [ -z "$BUNDLE" ]; then
  BUNDLE="$(mktemp "${TMPDIR:-/tmp}/guatan-deploy.XXXXXX")"
  trap 'rm -f "$BUNDLE"' EXIT
  pack > "$BUNDLE"
fi

if ! command -v "$PY" >/dev/null 2>&1; then
  if [ "$PY" = python3 ] && command -v apt-get >/dev/null 2>&1; then
    apt-get update -y
    apt-get install -y python3
  else
    echo "缺少依赖：$PY，请先安装 Python 3。" >&2
    exit 1
  fi
fi

if ! getent group "$SERVICE_GROUP" >/dev/null; then
  if command -v groupadd >/dev/null; then
    groupadd --system "$SERVICE_GROUP"
  else
    addgroup --system "$SERVICE_GROUP"
  fi
fi
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  nologin=/usr/sbin/nologin
  [ -x "$nologin" ] || nologin=/sbin/nologin
  [ -x "$nologin" ] || nologin=/bin/false
  if command -v useradd >/dev/null; then
    useradd --system --gid "$SERVICE_GROUP" --home-dir "$APP_DIR" \
      --no-create-home --shell "$nologin" "$SERVICE_USER"
  else
    adduser --system --ingroup "$SERVICE_GROUP" --home "$APP_DIR" \
      --no-create-home --shell "$nologin" "$SERVICE_USER"
  fi
fi

# 用目标机的标准库完成部署。隔离安装进程的导入路径，避免从旧目录导入模块。
"$PY" -IB - "$APP_DIR" "$BUNDLE" "$PORT" "$SERVICE_USER" "$SERVICE_GROUP" <<'PYTHON'
import fcntl
import filecmp
import grp
import http.client
import json
import os
from pathlib import Path
import pwd
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time

PROC = Path("/proc")
UNIT = Path("/etc/systemd/system/guatan.service")
PROGRAMS = {"server.py", "app.py", "lottery.py", "tieba_parse.py", "report.py",
            "toolbox", "web", "gossip", "tools", "deploy", "README.md", "requirements.txt"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def unpack(bundle, release):
    # 仅复制普通文件的内容，不接受链接、设备、父目录跳转或归档里的所有权和权限。
    with tarfile.open(bundle, "r:gz") as archive:
        for item in archive:
            path = Path(item.name)
            require(path.parts and path.parts[0] in PROGRAMS
                    and not {"..", "data", "results", "__pycache__"}.intersection(path.parts)
                    and path.suffix != ".pyc", f"拒绝包内路径：{path}")
            dest = release / path
            if item.isdir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            require(item.isfile(), f"拒绝非常规文件：{path}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(item) as src, dest.open("xb") as out:
                shutil.copyfileobj(src, out)
            dest.chmod(0o755 if path.suffix == ".sh" else 0o644)
    required = ["server.py", "app.py", "deploy/install.sh", "deploy/deploy.sh",
                "deploy/guatan.service", "web/index.html", "web/style.css", "web/lookup.webp", "web/js/main.js"]
    main = (release / "web/js/main.js").read_text("utf-8")
    imports = re.findall(r"""(?:from\s+|import\(\s*)['"]\./([\w.-]+\.js)['"]""", main)
    required += ["web/js/" + name for name in set(imports)]
    for name in required:
        file = release / name
        require(file.is_file() and file.stat().st_size, f"缺少程序或静态资源：{name}")
    release.chmod(0o755)


def atomic_write(path, content, mode):
    with tempfile.TemporaryDirectory(dir=path.parent) as work:
        staged = Path(work) / "file"
        with staged.open("wb") as output:
            output.write(content)
            output.flush()
            os.fchmod(output.fileno(), mode)
            os.fsync(output.fileno())
        os.replace(staged, path)
        sync_dir(path.parent)


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def switch(link, target):
    if target is None:
        # 仅在本次首次激活失败时撤销新建的链接。
        link.unlink(missing_ok=True)
        sync_dir(link.parent)
        return
    with tempfile.TemporaryDirectory(dir=link.parent) as work:
        staged = Path(work) / "link"
        staged.symlink_to(target)
        os.replace(staged, link)
        sync_dir(link.parent)


def transfer_tree(path, source_uid, uid, gid):
    # 最后才转交父目录。中断重试时仍逐项检查，保留软链接及多重硬链接的原归属。
    for _, _, files, directory in os.fwalk(path, topdown=False, follow_symlinks=False):
        for name in files:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == source_uid:
                os.chown(name, uid, gid, dir_fd=directory, follow_symlinks=False)
        if os.fstat(directory).st_uid == source_uid:
            os.fchown(directory, uid, gid)


def protect_program(path, uid, gid, check_only, parent=None):
    # 旧版可能按 0700/0600 安装。先保护每级目录，部署者持有，服务组始终可读、可遍历。
    fd = os.open(path if parent is None else path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                 dir_fd=parent)
    try:
        info = os.fstat(fd)
        directory = stat.S_ISDIR(info.st_mode)
        require(directory or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1),
                f"旧程序含不安全的链接或特殊文件：{path}")
        require(info.st_uid in (uid, os.geteuid()), f"请核实旧程序所有者：{path}")
        if not check_only:
            os.fchown(fd, os.geteuid(), gid)
            os.fchmod(fd, 0o750 if directory or info.st_mode & 0o111 else 0o640)
        if directory:
            for name in os.listdir(fd):
                protect_program(path / name, uid, gid, check_only, fd)
    finally:
        os.close(fd)


def positive_pid(value):
    require(re.fullmatch(r"[1-9][0-9]{0,9}", str(value)) and 1 < int(value) < 2**31,
            "PID 记录无效，请核实旧进程")
    return int(value)


def birth(pid):
    # comm 可包含空格和右括号。末个右括号后从第 3 列起算，第 22 列是启动时钟计数。
    proc = PROC / str(pid)
    fields = (proc / "stat").read_bytes().rsplit(b")", 1)[1].split()
    require(fields[0] != b"Z", f"进程 {pid} 已退出")
    return {"pid": pid, "start": int(fields[19]),
            "boot": (PROC / "sys/kernel/random/boot_id").read_text().strip()}


def identity(pid, uid, release, command):
    proc = PROC / str(pid)
    live = birth(pid)
    owner = next(line for line in (proc / "status").read_text().splitlines() if line.startswith("Uid:"))
    args = (proc / "cmdline").read_bytes().split(b"\0")
    require(owner.split()[1:] == [str(uid)] * 4
            and os.readlink(proc / "exe") == os.path.realpath(command[0])
            and os.readlink(proc / "cwd") == str(release)
            and args == [os.fsencode(arg) for arg in command] + [b""],
            f"进程 {pid} 的用户、程序、目录或参数不符")
    return live


def owns_listener(pid, port):
    proc = PROC / str(pid)
    endpoint = f"0100007F:{port:04X}"
    sockets = set()
    for line in (proc / "net/tcp").read_text().splitlines()[1:]:
        row = line.split()
        if row[1] == endpoint and row[3] == "0A":
            sockets.add(f"socket:[{row[9]}]")
    return any(os.readlink(fd) in sockets for fd in (proc / "fd").iterdir())


def healthy(port, version):
    # 直接连接回环地址，拒绝代理、重定向、普通 200 页面和其他版本的响应。
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", "/api/health")
        response = conn.getresponse()
        if response.status != 200:
            return False
        body = json.loads(response.read(8192))
        return isinstance(body, dict) and body.get("ok") is True and body.get("version") == version
    finally:
        conn.close()


def systemctl(*args, check=True):
    return subprocess.run(["systemctl", *args], check=check, stdout=subprocess.PIPE, text=True)


def unit_status():
    fields = "LoadState,FragmentPath,DropInPaths,ActiveState,MainPID,UnitFileState,NeedDaemonReload"
    result = systemctl("show", "guatan.service", "--property=" + fields, check=False)
    status = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    require((status.get("LoadState") == "not-found" or
             (status.get("LoadState") == "loaded" and result.returncode == 0))
            and status.get("FragmentPath", "") in ("", str(UNIT))
            and not status.get("DropInPaths"), "同名服务来源或覆盖配置不明，请核实 guatan.service")
    return status


def unit_content():
    if not os.path.lexists(UNIT):
        return None
    info = UNIT.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
            and not info.st_mode & 0o022, "已有服务单元不可信")
    return UNIT.read_bytes()


def check_conflicts(database, ports, allowed=None):
    # 同库不同端口也会同时写入。只读本机进程表，避免连接到未知监听者。
    db = os.fsencode(database)
    for entry in PROC.iterdir():
        if not entry.name.isdecimal() or int(entry.name) == allowed:
            continue
        try:
            args = (entry / "cmdline").read_bytes().split(b"\0")
            if os.path.basename(args[0]).startswith(b"python"):
                for arg in args[1:]:
                    if os.path.basename(arg) in (b"server.py", b"app.py"):
                        script = Path(os.readlink(entry / "cwd")) / os.fsdecode(arg)
                        root = database.parent.parent
                        require(script.parent != root and script.parent.parent != root / "releases",
                                f"进程 {entry.name} 仍在使用本应用，请先核实并停服")
        except (FileNotFoundError, ProcessLookupError):
            continue
        require(db not in args and b"--db=" + db not in args,
                f"进程 {entry.name} 使用同一数据库，请先核实并停服")
    for filename in ("tcp", "tcp6"):
        path = PROC / "net" / filename
        if filename == "tcp6" and not path.exists():
            continue
        for line in path.read_text().splitlines()[1:]:
            row = line.split()
            address, number = row[1].split(":")
            port = int(number, 16)
            if row[3] == "0A" and port in ports and (address == "0100007F" or not int(address, 16)):
                raise RuntimeError(f"端口 {port} 已被占用，请核实旧服务")


DATABASE_CHECK = """
import os, shutil, sqlite3, sys, tempfile
from contextlib import closing, ExitStack
from pathlib import Path
source = Path(sys.argv[1])
if not os.access(source.parent, os.R_OK | os.W_OK | os.X_OK):
    raise RuntimeError('服务账号无法访问 data')
with tempfile.TemporaryDirectory() as work, ExitStack() as locks:
    copy = Path(work) / 'guatan.db'
    if source.exists():
        # 用独立连接取得写锁，备份连接读取含 WAL 的已提交快照。仅副本运行迁移。
        guard = locks.enter_context(closing(sqlite3.connect(source.as_uri() + '?mode=rw', uri=True, timeout=2)))
        guard.execute('BEGIN IMMEDIATE')
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as db:
            with closing(sqlite3.connect(str(copy))) as snapshot:
                db.backup(snapshot)
        with copy.open('rb') as stream:
            shutil.copyfileobj(stream, sys.stdout.buffer)
    if sys.argv[2] == 'test':
        sys.path.insert(0, os.getcwd())
        from gossip.db import Db
        if source.exists():
            with closing(Db(str(Path(work) / 'empty.db'))) as fresh:
                supported = fresh.conn.execute('PRAGMA user_version').fetchone()[0]
            if guard.execute('PRAGMA user_version').fetchone()[0] > supported:
                raise RuntimeError('现库版本高于候选程序支持的版本，拒绝降级')
        with closing(Db(str(copy))) as migrated:
            migrated.recover_pending_emails()
            if migrated.conn.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise RuntimeError('迁移副本完整性检查失败')
"""


class Deployment:
    def __init__(self, root, bundle, port, user, group):
        self.root = Path(root)
        self.bundle = bundle
        self.port = int(port)
        self.user = user
        self.group = group
        self.uid = pwd.getpwnam(user).pw_uid
        self.gid = grp.getgrnam(group).gr_gid
        require(self.uid != 0 and self.gid != 0, "服务账号和组必须与 root 分离")
        require(self.root.is_absolute() and not self.root.is_symlink(), "请指定真实应用目录")
        self.root = self.root.resolve()
        require(self.root != Path("/") and not re.search(r"[\x00-\x1f\x7f]", str(self.root)),
                "APP_DIR 路径无效")
        # 若服务账号能改名父目录中的部署树，仅保护版本文件仍会留下可替换的入口。
        groups = os.getgrouplist(user, self.gid)
        for parent in self.root.parents:
            if not parent.exists():
                continue
            info = parent.stat()
            writable = info.st_mode & 0o002 or (info.st_gid in groups and info.st_mode & 0o020)
            require(info.st_uid != self.uid and (not writable or info.st_mode & stat.S_ISVTX),
                    f"服务账号可替换应用路径，请保护父目录 {parent}")
        self.data = self.root / "data"
        self.releases = self.root / "releases"
        self.current = self.root / "current"
        self.pending = self.releases / ".pending.json"
        self.systemd = Path("/run/systemd/system").is_dir()
        require(not self.systemd or shutil.which("systemctl"), "检测到 systemd，但缺少 systemctl")

    def inspect_paths(self, directory):
        deployer = os.geteuid()
        info = os.fstat(directory)
        require(os.path.samestat(info, self.root.lstat()), "应用目录已被替换")
        flat = (self.root / "app.py").is_file() and self.data.is_dir()
        require(not info.st_mode & stat.S_ISVTX and
                (info.st_uid == deployer or (flat and info.st_uid == self.uid)),
                "请核实应用目录的所有权")
        if os.path.lexists(self.data):
            data = self.data.lstat()
            require(stat.S_ISDIR(data.st_mode) and data.st_uid in (deployer, self.uid),
                    "data 必须是部署账号或服务账号持有的真实目录")
            self.check_data()
        if os.path.lexists(self.releases):
            info = self.releases.lstat()
            require(stat.S_ISDIR(info.st_mode) and info.st_uid == deployer and not info.st_mode & 0o022,
                    "releases 必须是部署账号独占写入的真实目录")
        if os.path.lexists(self.current):
            require(self.current.is_symlink() and self.current.lstat().st_uid == deployer,
                    "current 已被占用，请核实后再部署")
            return self.release_path(self.current.resolve(strict=True))
        return None

    def release_path(self, path):
        info = path.lstat()
        require(path.parent == self.releases and stat.S_ISDIR(info.st_mode)
                and info.st_uid == os.geteuid() and not info.st_mode & 0o022, "版本路径不可信")
        return path

    def check_data(self):
        for name in ("guatan.db", "guatan.db-wal", "guatan.db-shm", "guatan.db-journal",
                     "guatan.env", "server.out", "guatan.pid", "results"):
            path = self.data / name
            if os.path.lexists(path):
                info = path.lstat()
                regular = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                require((stat.S_ISDIR(info.st_mode) if name == "results" else regular)
                        and info.st_uid in (os.geteuid(), self.uid), f"请核实数据文件类型及归属：{path}")

    def prepare(self, directory, previous):
        # 到这里包、进程和单元已通过预检。先保护根目录，再复查服务账号原先可改名的路径。
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022 or not info.st_mode & 0o001:
            os.fchown(directory, os.geteuid(), self.gid)
            os.fchmod(directory, 0o750)
        require(self.inspect_paths(directory) == previous, "预检期间 current 已变化")
        self.releases.mkdir(mode=0o755, exist_ok=True)

    def flat_programs(self, previous, check_only):
        if previous is None and (self.root / "app.py").is_file():
            for name in sorted(PROGRAMS | {"static"}):
                path = self.root / name
                if os.path.lexists(path):
                    protect_program(path, self.uid, self.gid, check_only)

    def migrate(self, previous):
        self.data.mkdir(mode=0o700, exist_ok=True)
        self.check_data()
        transfer_tree(self.data, os.geteuid(), self.uid, self.gid)
        require(self.data.stat().st_uid == self.uid, "请核对 data 的服务账号和所有权")
        self.data.chmod(0o700)
        self.flat_programs(previous, check_only=False)

    def drop_privileges(self):
        os.initgroups(self.user, self.gid)
        os.setgid(self.gid)
        os.setuid(self.uid)
        os.umask(0o077)

    def environment(self):
        return {"HOME": str(self.root), "USER": self.user, "LOGNAME": self.user,
                "PATH": "/usr/local/bin:/usr/bin:/bin", "TZ": "Asia/Shanghai",
                "PYTHONUNBUFFERED": "1", "LANG": "C.UTF-8"}

    def validate(self, release):
        # 实际用服务账号编译源码并导入统一入口，检查工具箱加载和资源访问权限。
        check = """
import os, sys
from pathlib import Path
sys.path.insert(0, os.getcwd())
for path in Path().rglob('*.py'):
    compile(path.read_bytes(), str(path), 'exec')
import server, app
server.build_parser().format_help()
if not app.TOOLBOX_AVAILABLE or not Path(app.STATIC_DIR, 'index.html').is_file():
    raise RuntimeError('工具箱或静态资源不可用')
print(app.VERSION)
"""
        return subprocess.check_output([sys.executable, "-IB", "-c", check], cwd=release,
                                       env=self.environment(), preexec_fn=self.drop_privileges,
                                       text=True, timeout=30).strip()

    def database_snapshot(self, release, target, test=False):
        self.check_data()
        database = self.data / "guatan.db"
        require(database.exists() or not any(self.data.glob("guatan.db-*")), "数据库主文件缺失，请核实日志文件")
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as output:
            check = subprocess.run([sys.executable, "-IB", "-c", DATABASE_CHECK, str(database),
                                    "test" if test else "compare"], cwd=release, env=self.environment(),
                                   preexec_fn=self.drop_privileges, stdout=output, stderr=subprocess.PIPE,
                                   text=True, timeout=180)
            if check.returncode:
                detail = check.stderr.strip().splitlines()
                raise RuntimeError("数据库快照或迁移检查失败：" + (detail[-1] if detail else str(check.returncode)))
            os.fsync(output.fileno())
        sync_dir(target.parent)

    def command(self, port, python, flat=False):
        entry = [str(self.root / "server.py")] if flat else ["-B", "server.py"]
        return [python, *entry, "--host", "127.0.0.1", "--port", str(port),
                "--db", str(self.data / "guatan.db"), "--results-dir", str(self.data / "results")]

    def unit(self, release):
        def quoted(value):
            return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'

        text = (release / "deploy/guatan.service").read_text("utf-8")
        root = str(self.root).replace("%", "%%")
        args = [quoted(arg).replace("$", "$$") for arg in self.command(self.port, sys.executable)]
        values = {"User": self.user, "Group": self.group, "WorkingDirectory": root + "/current",
                  "EnvironmentFile": "-" + root + "/data/guatan.env", "ExecStart": " ".join(args),
                  "ReadWritePaths": quoted(str(self.data))}
        if root.startswith(("/home/", "/root/")):
            values["ProtectHome"] = "read-only"
        if root.startswith(("/tmp/", "/var/tmp/")):
            values["PrivateTmp"] = "false"
        lines = []
        for line in text.splitlines():
            key = line.partition("=")[0]
            if key in values:
                line = key + "=" + values.pop(key)
            lines.append(line)
        require(not values, "服务单元缺少必要配置")
        return ("\n".join(lines) + "\n").encode()

    def process_path(self, release):
        if release == self.root:
            return self.releases / ".flat-process.json"
        return release / ".guatan-process.json"

    def legacy_pid(self):
        # 历史裸 PID 没有启动时间，只用于发现冲突，绝不据此发送信号。
        path = self.data / "guatan.pid"
        if not os.path.lexists(path):
            return False
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            require(stat.S_ISREG(os.fstat(fd).st_mode), "旧 PID 文件类型异常")
            pid = positive_pid(stream.read(64).decode("ascii").strip())
        require(not (PROC / str(pid)).exists(),
                f"旧 PID {pid} 缺少启动时间，请人工核实并停服后重试")
        return True

    def verify_process(self, release, record):
        pid = positive_pid(record["pid"])
        command = self.command(record["port"], record["python"], self.systemd and release == self.root)
        live = identity(pid, self.uid, release, command)
        require(live["boot"] == record["boot"] and live["start"] == record["start"],
                f"PID {pid} 已复用，取消替换")
        return record

    def managed_process(self, release):
        state = self.process_path(release)
        if not os.path.lexists(state):
            return None
        info = state.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and not info.st_mode & 0o022, "旧进程身份记录不可信")
        record = json.loads(state.read_text("utf-8"))
        pid = positive_pid(record["pid"])
        if not (PROC / str(pid)).exists():
            return None
        return self.verify_process(release, record)

    def previous_unit(self, previous, content):
        status = unit_status()
        require(status.get("NeedDaemonReload", "no") == "no"
                and status["ActiveState"] in ("inactive", "active", "failed"),
                "系统单元正在变更，请稍后重试")
        if content is None:
            require(status["LoadState"] == "not-found" and status["ActiveState"] == "inactive",
                    "存在其他来源的 guatan.service")
            return None, False
        settings = dict(line.split("=", 1) for line in content.decode().splitlines()
                        if "=" in line and not line.startswith("#"))
        working = self.current if previous else self.root
        require(status.get("FragmentPath") == str(UNIT) and status.get("UnitFileState") in ("enabled", "disabled")
                and settings.get("User") == self.user and settings.get("Group") == self.group
                and settings.get("WorkingDirectory", "").replace("%%", "%") == str(working),
                "已有 guatan.service 属于其他目录、账号或启动方式，拒绝覆盖")
        command = shlex.split(settings.get("ExecStart", "").replace("%%", "%").replace("$$", "$"))
        require("--port" in command and os.path.isabs(command[0]), "旧单元启动命令不完整")
        port = int(command[command.index("--port") + 1])
        require(1 <= port <= 65535 and command == self.command(port, command[0], previous is None),
                "旧单元启动参数不匹配，拒绝覆盖")
        enabled = status["UnitFileState"] == "enabled"
        pid = int(status.get("MainPID", 0))
        if status["ActiveState"] != "active":
            require(pid == 0, "旧服务尚未退出")
            return None, enabled
        record = identity(positive_pid(pid), self.uid, previous or self.root, command)
        record.update(port=port, python=command[0])
        return record, enabled

    def preflight(self, previous):
        require((PROC / "self/stat").exists(), "需要 Linux /proc 来核实进程归属")
        old_dir = previous or self.root
        # 先检查平铺程序树，避免停服后才发现无法接管的链接。
        self.flat_programs(previous, check_only=True)
        old = self.managed_process(old_dir)
        legacy = not old and previous is None and self.legacy_pid()
        unit = None
        enabled = False
        if self.systemd:
            require(not old, "检测到独立运行的旧进程，请先核实并停服")
            unit = unit_content()
            old, enabled = self.previous_unit(previous, unit)
        elif old:
            require(hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"),
                    "当前平台缺少 pidfd，请人工核实并停服后重试")
        elif legacy and (self.root / "app.py").is_file():
            # 人工停妥的平铺版没有可信启动参数，以本次明确指定的解释器和端口恢复。
            old = {"port": self.port, "python": sys.executable}

        ports = {self.port}
        allowed = None
        if old:
            require((old_dir / "server.py").is_file() and (old_dir / "app.py").is_file(),
                    "缺少可恢复的旧程序")
            if "version" not in old:
                match = re.search(r"""(?m)^VERSION\s*=\s*['"]([^'"]+)['"]""",
                                  (old_dir / "app.py").read_text("utf-8"))
                require(match, "无法确认旧服务版本")
                old["version"] = match.group(1)
            allowed = old.get("pid")
            if allowed:
                require(owns_listener(allowed, old["port"]) and healthy(old["port"], old["version"]),
                        "旧服务监听或健康响应不符，拒绝替换")
                self.verify_process(old_dir, old)
                ports.discard(old["port"])
        check_conflicts(self.data / "guatan.db", ports, allowed)
        return old, unit, enabled

    def stop_previous(self, previous, expected=None):
        release = previous or self.root
        record = self.managed_process(release)
        if not record:
            if previous is None:
                self.legacy_pid()
            return None
        require(expected is None or record == expected, "进程身份记录已变化，取消替换")
        pid = record["pid"]
        require(hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"),
                "当前平台缺少 pidfd，请人工核实并停服后重试")
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            return None
        try:
            # 绑定描述符后再验一次。即使随后 PID 被回收，也不会误伤其他进程。
            self.verify_process(release, record)
            try:
                signal.pidfd_send_signal(fd, signal.SIGTERM)
            except ProcessLookupError:
                return None
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            exited = any(events & select.POLLIN for _, events in poller.poll(15000))
            require(exited, f"旧进程 {pid} 未退出，取消替换")
            return record
        finally:
            os.close(fd)

    def stop_unit(self, release, record):
        status = unit_status()
        pid = int(status.get("MainPID", 0))
        if pid:
            require("pid" not in record or record["pid"] == pid, "系统服务 PID 已变化")
            command = self.command(record["port"], record["python"], release == self.root)
            live = identity(positive_pid(pid), self.uid, release, command)
            if "pid" in record:
                self.verify_process(release, record)
        if pid or status["ActiveState"] not in ("failed", "inactive"):
            systemctl("stop", "guatan")
        status = unit_status()
        require(status["ActiveState"] in ("inactive", "failed") and not int(status.get("MainPID", 0)),
                "系统服务未停止，取消替换")
        if pid and (PROC / str(pid)).exists():
            require(birth(pid) != live, f"进程 {pid} 未退出，取消替换")

    def start(self, release, port, python, version):
        # 先降权，再由服务用户读取历史环境文件并打开日志。exec 使记录的 PID 就是 Python。
        launch = """
set -e
read -r ready
test "$ready" = start
data=$1
shift
if [ -f "$data/guatan.env" ]; then
    set -a
    . "$data/guatan.env"
    set +a
fi
exec "$@" </dev/null >> "$data/server.out" 2>&1
"""
        child = subprocess.Popen(["/bin/sh", "-c", launch, "guatan", str(self.data),
                                  *self.command(port, python)], cwd=release, start_new_session=True,
                                 stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.STDOUT, env=self.environment(),
                                 preexec_fn=self.drop_privileges)
        # 子进程只在身份落盘后才允许 exec。安装进程提前退出时管道 EOF 令它自行退出。
        with child.stdin:
            record = dict(birth(child.pid), port=port, python=python, version=version)
            atomic_write(self.process_path(release), json.dumps(record).encode(), 0o600)
            child.stdin.write(b"start\n")
        return child

    def wait_ready(self, release, version, child, port, python, expected=None):
        def main_pid():
            if child is not None:
                require(child.poll() is None, "新进程已退出，请检查 data/server.out")
                return child.pid
            if not self.systemd:
                return expected["pid"]
            return int(systemctl("show", "guatan", "--property=MainPID", "--value").stdout)

        command = self.command(port, python, self.systemd and release == self.root)
        deadline = time.monotonic() + 20
        error = "未发现匹配的监听进程或健康响应"
        while time.monotonic() < deadline:
            pid = main_pid()
            try:
                if pid > 1 and owns_listener(pid, port):
                    live = identity(pid, self.uid, release, command)
                    if expected:
                        require(all(expected[k] == value for k, value in live.items()), "恢复时进程身份变化")
                    if (healthy(port, version) and main_pid() == pid
                            and identity(pid, self.uid, release, command) == live
                            and owns_listener(pid, port)):
                        if self.systemd and child is None:
                            systemctl("is-active", "--quiet", "guatan")
                        else:
                            live.update(port=port, python=python, version=version)
                            atomic_write(self.process_path(release), json.dumps(live).encode(), 0o600)
                        return
            except (OSError, ValueError, http.client.HTTPException) as exc:
                error = str(exc)
            time.sleep(0.5)
        raise RuntimeError(f"127.0.0.1:{port} 健康检查失败，{error}")

    def mark(self, state, phase):
        state["phase"] = phase
        atomic_write(self.pending, json.dumps(state).encode(), 0o600)

    def finish(self):
        self.pending.unlink()
        sync_dir(self.releases)

    def launch(self, release, record):
        child = None
        if self.systemd:
            systemctl("start", "guatan")
        else:
            child = self.start(release, record["port"], record["python"], record["version"])
        return child

    def ready(self, release, record, child=None, expected=None):
        self.wait_ready(release, record["version"], child, record["port"], record["python"], expected)

    def restore(self, state, current, child=None, interrupted=False):
        # 每个阶段都先落盘再执行。重入时仅接受这次事务保存的原版本和候选版本。
        require(state["systemd"] == self.systemd and state["account"] == [self.uid, self.gid],
                "上次部署的服务方式或账号不同，请核实恢复记录")
        release = self.release_path(self.releases / state["release"])
        previous = self.release_path(self.releases / state["previous"]) if state["previous"] else None
        require(current in (release, previous), "current 已被其他操作修改，保留恢复记录")
        phase = state["phase"]
        old, new = state["old"], state["new"]
        old_dir = previous or self.root
        ports = {new["port"]}
        if old:
            ports.add(old["port"])
        if self.systemd:
            saved = release / ".previous.service"
            require(saved.exists() == ("mode" in state), "原服务单元备份与恢复记录不一致")
            original = saved.read_bytes() if saved.exists() else None
            candidate = (release / ".candidate.service").read_bytes()
            require(unit_content() in (original, candidate), "服务单元已被其他操作修改，保留恢复记录")

        if phase == "starting":
            require(current == release, "启动阶段版本链接异常")
            if self.systemd:
                require(unit_content() == candidate, "启动阶段服务单元异常")
            if interrupted:
                # 可能只差最后一次写标记。确认在用版本确实健康，避免中断已接收新数据的服务。
                if self.systemd:
                    pid = int(unit_status().get("MainPID", 0))
                    running = birth(positive_pid(pid)) if pid else None
                else:
                    running = self.managed_process(release)
                if running and owns_listener(running["pid"], new["port"]):
                    self.verify_process(release, dict(running, **new))
                    if healthy(new["port"], new["version"]):
                        self.ready(release, new, expected=running)
                        if self.systemd and not state["enabled"]:
                            systemctl("enable", "guatan")
                        self.finish()
                        return
            if self.systemd:
                self.stop_unit(release, new)
            elif child is not None:
                if child.poll() is None:
                    child.terminate()
                child.wait(timeout=15)
            else:
                self.stop_previous(release)
        if phase in ("starting", "switching", "restoring"):
            check_conflicts(self.data / "guatan.db", ports)
            if self.systemd:
                status = unit_status()
                require(not int(status.get("MainPID", 0)) and status["ActiveState"] in ("inactive", "failed"),
                        "系统服务尚未停妥，保留恢复记录")
            # 新程序启动可能已迁移表、恢复邮件或接收请求。只比较停写快照，绝不覆盖业务库。
            backup = release / ".previous.db"
            if old or previous or backup.stat().st_size:
                with tempfile.TemporaryDirectory(dir=release) as work:
                    check = Path(work) / "current.db"
                    self.database_snapshot(release, check)
                    require(filecmp.cmp(backup, check, shallow=False),
                            f"数据库已有变化，已停服并保留现库。请离线核对 {backup} 与 {self.pending} 后再恢复")
            self.mark(state, "restoring")
            if current == release:
                switch(self.current, previous)
            if self.systemd:
                if not state["enabled"] and status.get("UnitFileState") == "enabled":
                    systemctl("disable", "guatan")
                if original is None:
                    UNIT.unlink(missing_ok=True)
                else:
                    atomic_write(UNIT, original, state["mode"])
                systemctl("daemon-reload")
        else:
            require(current == previous and phase in ("stopping", "migrating", "restarting"),
                    "恢复阶段或版本链接异常")
            if self.systemd:
                require(unit_content() == original, "原服务单元已变化")
            if phase == "migrating":
                self.migrate(previous)

        if old:
            # 包括停服失败后仍存活的旧进程，以及恢复旧进程后再次中断的情形。
            self.mark(state, "restarting")
            running = None
            if self.systemd:
                status = unit_status()
                pid = int(status.get("MainPID", 0))
                if pid:
                    running = identity(positive_pid(pid), self.uid, old_dir,
                                       self.command(old["port"], old["python"], previous is None))
                else:
                    require(status["ActiveState"] in ("inactive", "failed"), "旧服务处于过渡状态")
            else:
                running = self.managed_process(old_dir)
            if running:
                self.ready(old_dir, old, expected=running)
            else:
                check_conflicts(self.data / "guatan.db", {old["port"]})
                restored = self.launch(old_dir, old)
                self.ready(old_dir, old, restored)
        self.finish()

    def activate(self, release, version, previous, plan):
        old, original, enabled = plan
        new = {"port": self.port, "python": sys.executable, "version": version}
        state = {"release": release.name, "previous": previous.name if previous else None,
                 "systemd": self.systemd, "account": [self.uid, self.gid],
                 "old": old, "new": new, "enabled": enabled}
        if previous:
            atomic_write(release / ".previous", os.fsencode(previous), 0o600)
        if self.systemd:
            require(unit_content() == original, "预检后服务单元已变化")
            if original is not None:
                state["mode"] = stat.S_IMODE(UNIT.stat().st_mode)
                atomic_write(release / ".previous.service", original, 0o600)
            unit = self.unit(release)
            atomic_write(release / ".candidate.service", unit, 0o600)

        child = None
        self.mark(state, "stopping")
        try:
            ports = {self.port}
            if old and "pid" in old:
                ports.add(old["port"])
                if self.systemd:
                    self.stop_unit(previous or self.root, old)
                else:
                    self.stop_previous(previous, old)
            check_conflicts(self.data / "guatan.db", ports)
            self.mark(state, "migrating")
            self.migrate(previous)
            self.database_snapshot(release, release / ".previous.db", test=True)
            check_conflicts(self.data / "guatan.db", ports)
            self.mark(state, "switching")
            switch(self.current, release)
            if self.systemd:
                require(unit_content() == original, "服务单元已变化，拒绝替换")
                atomic_write(UNIT, unit, 0o644)
                systemctl("daemon-reload")
            self.mark(state, "starting")
            child = self.launch(release, new)
            self.ready(release, new, child)
            if self.systemd and not enabled:
                systemctl("enable", "guatan")
        except BaseException:
            print(f"激活失败，正在核实回退条件。恢复记录：{self.pending}", file=sys.stderr)
            current = self.current.resolve(strict=True) if self.current.is_symlink() else None
            self.restore(state, current, child)
            raise
        self.finish()

    def install(self):
        self.root.mkdir(parents=True, exist_ok=True)
        directory = os.open(self.root, os.O_DIRECTORY | os.O_NOFOLLOW)
        locks = [directory]
        try:
            if self.systemd:
                # 不同 APP_DIR 也共用同一系统单元，锁必须独立于原子替换的单元文件。
                lock = UNIT.with_name(".guatan.service.lock")
                locks.append(os.open(lock, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600))
            for fd in locks:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError("此目录或 guatan.service 正在部署，请稍后重试")
            previous = self.inspect_paths(directory)
            if os.path.lexists(self.pending):
                info = self.pending.lstat()
                root = os.fstat(directory)
                require(root.st_uid == os.geteuid() and not root.st_mode & 0o022
                        and stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                        and not info.st_mode & 0o077, "恢复记录不可信")
                self.restore(json.loads(self.pending.read_text("utf-8")), previous, interrupted=True)
                previous = self.inspect_paths(directory)

            # 在旧服务不可改名的临时目录验证，坏包或旧 PID 冲突不会改变平铺安装权限。
            with tempfile.TemporaryDirectory(prefix=".guatan-", dir=self.root.parent) as work:
                staged = Path(work) / self.root.name
                staged.mkdir()
                unpack(self.bundle, staged)
                Path(work).chmod(0o711)
                version = self.validate(staged)
                plan = self.preflight(previous)
                self.prepare(directory, previous)
                name = time.strftime("%Y%m%d-%H%M%S-") + Path(work).name[len(".guatan-"):]
                release = self.releases / name
                require(not os.path.lexists(release), "候选版本目录冲突")
                shutil.move(str(staged), release)
            self.release_path(release)
            print(f"候选版本 {release}，原版本 {previous or '扁平目录或首次安装'}", flush=True)
            self.activate(release, version, previous, plan)
            print(f"服务已就绪，监听 127.0.0.1:{self.port}，版本 {release}")
        finally:
            for fd in locks:
                os.close(fd)


if __name__ == "__main__":
    try:
        Deployment(*sys.argv[1:]).install()
    except Exception as exc:
        sys.exit(f"安装失败：{exc}")
PYTHON

echo "请通过 SSH 隧道（ssh -L ${PORT}:127.0.0.1:${PORT} user@host）或带 HTTPS 鉴权的反向代理访问。"
