"""只在临时目录内运行打包和安装逻辑，模拟 SSH、systemd、Linux 进程和 HTTP。"""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import types
import unittest
from unittest import mock


DEPLOY = Path(__file__).resolve().parents[1] / "吃瓜雷达" / "deploy"


def installer():
    script = (DEPLOY / "install.sh").read_text("utf-8")
    source = script.split("<<'PYTHON'\n", 1)[1].split("\nPYTHON\n", 1)[0]
    module = types.ModuleType("guatan_install")
    exec(compile(source, "install.sh", "exec"), module.__dict__)
    return module


class DeploymentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.package = subprocess.check_output(["bash", DEPLOY / "install.sh", "--pack"])

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.tmp = Path(work.name).resolve()
        self.bundle = self.tmp / "package"
        self.bundle.write_bytes(self.package)
        self.mod = installer()
        self.mod.PROC = self.tmp / "proc"
        self.mod.UNIT = self.tmp / "guatan.service"
        self.main_pid = 0
        self.enabled = False
        self.mod.systemctl = mock.Mock(side_effect=self.systemctl)
        (self.mod.PROC / "self").mkdir(parents=True)
        (self.mod.PROC / "self/stat").touch()
        (self.mod.PROC / "net").mkdir()
        (self.mod.PROC / "net/tcp").write_text("header\n")
        self.mod.http = mock.Mock()
        self.mod.signal = mock.Mock(SIGTERM=signal.SIGTERM)
        self.mod.select = mock.Mock(POLLIN=1)
        self.mod.select.poll.return_value.poll.return_value = [(10, 1)]
        self.mod.os = mock.Mock(wraps=os, O_RDONLY=os.O_RDONLY, O_CREAT=os.O_CREAT, O_DIRECTORY=os.O_DIRECTORY,
                                O_EXCL=os.O_EXCL, O_WRONLY=os.O_WRONLY,
                                O_NOFOLLOW=os.O_NOFOLLOW, O_NONBLOCK=os.O_NONBLOCK)
        self.mod.os.path = os.path
        self.mod.os.getgrouplist = mock.Mock(return_value=[47002])
        self.mod.os.chown = mock.Mock()
        self.mod.os.fchown = mock.Mock()
        self.mod.os.pidfd_open = mock.Mock(side_effect=lambda pid: os.open(self.bundle, os.O_RDONLY))
        self.mod.pwd = mock.Mock()
        self.mod.grp = mock.Mock()
        self.mod.pwd.getpwnam.return_value.pw_uid = 47001
        self.mod.grp.getgrnam.return_value.gr_gid = 47002
        self.root = self.tmp / "自定义 ' 目录 50% $x"
        self.deploy = self.mod.Deployment(self.root, self.bundle, 9876, "radar", "datausers")
        self.deploy.systemd = True
        self.deploy.drop_privileges = None
        self.mod.subprocess = mock.Mock(wraps=subprocess, PIPE=subprocess.PIPE)
        self.mod.subprocess.Popen = mock.Mock()

    def systemctl(self, action, *args, **kwargs):
        unit = self.mod.UNIT
        if action == "show":
            if "--value" in args:
                return mock.Mock(stdout=str(self.main_pid))
            properties = {
                "ActiveState": "active" if self.main_pid else "inactive", "MainPID": self.main_pid,
                "LoadState": "loaded" if unit.exists() else "not-found",
                "FragmentPath": str(unit) if unit.exists() else "",
                "UnitFileState": "enabled" if self.enabled else "disabled",
            }
            return mock.Mock(returncode=0, stdout="\n".join(f"{key}={value}" for key, value in properties.items()))
        if action == "stop":
            if self.main_pid:
                (self.mod.PROC / str(self.main_pid)).rename(self.tmp / f"stopped-{self.main_pid}")
            self.main_pid = 0
        if action in ("enable", "disable"):
            self.enabled = action == "enable"
        return mock.Mock(returncode=0)

    def install(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.deploy.install()

    def test_concurrent_pack_interrupted_transfer_and_retry(self):
        # 模拟登录 shell 的参数拼接，远端只允许接收包、核对环境和清理临时文件。
        local = self.tmp / "local"
        remote = self.tmp / "remote"
        for directory in (local, remote):
            directory.mkdir()
            for binary in ("cat", "dirname", "gzip", "rm", "rmdir", "sed", "tar"):
                (directory / binary).symlink_to(shutil.which(binary))
        (local / "bash").symlink_to("/bin/bash")

        def script(path, body):
            path.write_text("#!/bin/bash\nset -eu\n" + body, encoding="utf-8")
            path.chmod(0o700)

        script(local / "mktemp", r"""
path=$(/usr/bin/mktemp "$@")
echo "$path" >> "$TEST_DIR/local.log"
echo "$path"
""")
        script(local / "ssh", r"""
while [ "$1" != -- ]; do shift; done
shift 2
if [ "$INTERRUPT" = 1 ]; then exit 77; fi
export PATH="$TEST_DIR/remote"
export work="$TEST_DIR/remote"
exec /bin/sh -c "$*"
""")
        script(remote / "mktemp", r"""
test "$1" = -d
test "$2" = /tmp/guatan-deploy.XXXXXX
path=$(/usr/bin/mktemp -d "$TEST_DIR/remote/guatan-deploy.XXXXXX")
echo "$path" >> "$TEST_DIR/remote.log"
echo "$path"
""")
        script(remote / "bash", r"""
if [ "$1" = -c ]; then exec /bin/bash "$@"; fi
test "$APP_DIR" = "$EXPECTED_DIR"
test "$PORT" = 9876
test "$SERVICE_USER" = radar
test "$SERVICE_GROUP" = datausers
test -s "$1"
test -s "$2"
tar -tzf "$2" >/dev/null
""")

        def deploy(interrupted):
            env = {"PATH": str(local), "APP_DIR": str(self.root),
                   "EXPECTED_DIR": str(self.root), "TMPDIR": str(local), "TEST_DIR": str(self.tmp),
                   "SERVICE_USER": "radar", "SERVICE_GROUP": "datausers",
                   "APP_PORT": "9876", "INTERRUPT": str(interrupted)}
            return subprocess.run(["/bin/bash", DEPLOY / "deploy.sh", "offline.invalid"],
                                  env=env, capture_output=True, text=True, timeout=30)

        with ThreadPoolExecutor(max_workers=2) as pool:
            runs = list(pool.map(deploy, (0, 0)))
        self.assertEqual(deploy(1).returncode, 77)
        runs.append(deploy(0))
        for result in runs:
            self.assertEqual(result.returncode, 0, result.stderr)
        for side, count in (("local", 4), ("remote", 3)):
            paths = (self.tmp / (side + ".log")).read_text().splitlines()
            self.assertEqual(len(set(paths)), count)
            for path in paths:
                self.assertNotIn("XXXXXX", path)
                self.assertFalse(Path(path).exists())

    def test_flat_upgrade_preserves_data_and_pins_the_release(self):
        # 用临时目录的真实用户模拟两端文件所属账号，所有 chown 均为桩。
        self.deploy.uid = os.geteuid()
        self.deploy.data.mkdir(parents=True)
        old = {"app.py": b"old", "data/guatan.env": b"secret",
               "data/results/2026/proof.json": b"{}", "custom.txt": b"custom"}
        for name, content in old.items():
            path = self.root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(content)
        database = self.deploy.data / "guatan.db"
        with contextlib.closing(sqlite3.connect(database)) as db:
            db.execute("CREATE TABLE sample (item TEXT)")
        old["data/guatan.db"] = database.read_bytes()
        self.deploy.wait_ready = mock.Mock()
        with contextlib.redirect_stdout(io.StringIO()):
            self.deploy.install()
            first = self.deploy.current.resolve(strict=True)
            self.deploy.install()
        second = self.deploy.current.resolve(strict=True)
        self.assertNotEqual(first, second)
        self.assertEqual(first.parent, self.deploy.releases)
        self.assertEqual((second / ".previous").read_text(), str(first))
        self.assertFalse((second / "data").exists())
        self.assertEqual(self.deploy.data.stat().st_mode & 0o777, 0o700)
        for release in (first, second):
            for name in ("server.py", "app.py", "deploy/install.sh", "deploy/deploy.sh", "web/js/main.js"):
                self.assertEqual((release / name).stat().st_uid, os.geteuid())
                self.assertFalse((release / name).stat().st_mode & 0o022)
        for name, content in old.items():
            self.assertEqual((self.root / name).read_bytes(), content)
        unit = self.mod.UNIT.read_text()
        self.assertIn("User=radar\nGroup=datausers\n", unit)
        self.assertIn("WorkingDirectory=" + str(self.root).replace("%", "%%") + "/current", unit)
        self.assertIn("50%% $$x/data/guatan.db", unit)
        self.assertIn('"--port" "9876"', unit)
        self.assertNotIn("/opt/guatan/", unit)

    def test_bad_archive_does_not_switch(self):
        self.deploy.uid = os.geteuid()
        prior = self.deploy.releases / "existing"
        prior.mkdir(parents=True)
        self.deploy.current.symlink_to(prior)
        for name in ("web/../evil", str(self.tmp / "escape"), "web/index.html", "data/guatan.db", "web/js/main.js"):
            with self.subTest(name=name), tarfile.open(self.bundle, "w:gz") as package:
                item = tarfile.TarInfo(name)
                if name == "web/index.html":
                    item.type = tarfile.SYMTYPE
                    item.linkname = "../data"
                package.addfile(item)
            with self.assertRaises((RuntimeError, OSError)), contextlib.redirect_stdout(io.StringIO()):
                self.deploy.install()
            self.assertEqual(self.deploy.current.resolve(), prior)
            self.assertFalse(self.deploy.data.exists())
            self.assertFalse((self.tmp / "escape").exists())
            self.mod.systemctl.assert_not_called()

    def test_missing_lookup_and_dynamic_import_fail_before_takeover(self):
        self.root.mkdir(mode=0o700)
        for missing in ("web/lookup.webp", "web/js/lottery.js"):
            with tarfile.open(fileobj=io.BytesIO(self.package), mode="r:gz") as source:
                with tarfile.open(self.bundle, "w:gz") as output:
                    for item in source:
                        if item.name != missing:
                            output.addfile(item, source.extractfile(item) if item.isfile() else None)
            with self.subTest(missing=missing), self.assertRaisesRegex(RuntimeError, missing):
                self.install()
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        self.mod.os.fchown.assert_not_called()
        self.mod.systemctl.assert_not_called()

    def test_conflicts_are_checked_before_ownership_or_stop(self):
        self.deploy.uid = os.geteuid()
        self.deploy.data.mkdir(parents=True)
        self.root.chmod(0o700)
        (self.root / "app.py").write_text('VERSION = "v1"')
        (self.root / "app.py").chmod(0o600)
        (self.deploy.data / "guatan.pid").write_text("42")
        proc = self.mod.PROC / "42"
        proc.mkdir()
        for systemd in (False, True):
            self.deploy.systemd = systemd
            with self.assertRaisesRegex(RuntimeError, "缺少启动时间"):
                self.install()
        (self.deploy.data / "guatan.pid").write_text("43")
        (proc / "cmdline").write_bytes(b"python\0--db=" + os.fsencode(self.deploy.data / "guatan.db") + b"\0")
        with self.assertRaisesRegex(RuntimeError, "同一数据库"):
            self.install()
        (proc / "cmdline").write_bytes(b"other\0")
        (self.mod.PROC / "net/tcp").write_text("header\n 0: 00000000:2694 0 0A\n")
        with self.assertRaisesRegex(RuntimeError, "端口 9876"):
            self.install()
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.root / "app.py").stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.deploy.releases.exists())
        self.mod.os.fchown.assert_not_called()
        self.mod.signal.pidfd_send_signal.assert_not_called()
        self.assertTrue(all(call.args[0] == "show" for call in self.mod.systemctl.call_args_list))

    def test_rejects_foreign_or_privileged_unit(self):
        original = self.flat_service()
        for before, after in ((b"User=radar", b"User=root"), (b"WorkingDirectory=", b"WorkingDirectory=/other")):
            self.mod.UNIT.write_bytes(original.replace(before, after))
            with self.assertRaisesRegex(RuntimeError, "拒绝覆盖"):
                self.install()
        self.assertEqual(self.main_pid, 42)
        self.mod.os.fchown.assert_not_called()
        self.assertTrue(all(call.args[0] == "show" for call in self.mod.systemctl.call_args_list))

    def test_rejects_symlinked_management_paths(self):
        self.root.mkdir()
        outside = self.tmp / "outside"
        outside.mkdir()
        self.deploy.data.symlink_to(outside)
        with self.assertRaisesRegex(RuntimeError, "data"):
            self.deploy.install()
        self.assertEqual(list(outside.iterdir()), [])
        self.mod.os.fchown.assert_not_called()

    def test_ownership_migration_skips_links(self):
        data = self.deploy.data
        data.mkdir(parents=True)
        outside = self.tmp / "outside"
        outside.write_bytes(b"private")
        (data / "symbolic").symlink_to(outside)
        os.link(outside, data / "hard")
        (data / "guatan.db").write_bytes(b"db")
        self.mod.transfer_tree(data, os.geteuid(), self.deploy.uid, self.deploy.gid)
        self.mod.os.fchown.assert_called_once_with(mock.ANY, 47001, 47002)
        self.mod.os.chown.assert_called_once_with("guatan.db", 47001, 47002, dir_fd=mock.ANY,
                                                 follow_symlinks=False)
        self.assertEqual(outside.read_bytes(), b"private")

    def test_data_takeover_rechecks_children_and_rejects_unsafe_database(self):
        self.deploy.data.mkdir(parents=True)
        database = self.deploy.data / "guatan.db"
        database.write_bytes(b"test")
        # 模拟上次只转交了 data 目录，里面的 0600 数据库仍归部署账号。
        database.chmod(0o600)
        original_stat = Path.stat

        def partial(path, *args, **kwargs):
            info = original_stat(path, *args, **kwargs)
            if path == self.deploy.data:
                return types.SimpleNamespace(st_mode=info.st_mode, st_uid=self.deploy.uid)
            return info

        with mock.patch.object(Path, "stat", partial):
            self.deploy.migrate(None)
        self.mod.os.chown.assert_called_once_with("guatan.db", self.deploy.uid, self.deploy.gid,
                                                 dir_fd=mock.ANY, follow_symlinks=False)
        os.link(database, self.tmp / "alias")
        with self.assertRaisesRegex(RuntimeError, "guatan.db"):
            self.install()
        self.assertEqual(database.read_bytes(), b"test")
        self.mod.systemctl.assert_not_called()

    def test_unit_lock_spans_different_install_roots(self):
        self.deploy.uid = os.geteuid()
        other = self.mod.Deployment(self.tmp / "other", self.bundle, 8888, "radar", "datausers")
        other.systemd = True

        def concurrent_install(*args):
            with self.assertRaisesRegex(RuntimeError, "正在部署"):
                other.install()
            self.assertFalse(other.current.exists())

        self.deploy.wait_ready = concurrent_install
        self.install()
        self.assertIn(str(self.root).replace("%", "%%"), self.mod.UNIT.read_text())

    def test_concurrent_activation_keeps_the_existing_lock(self):
        self.root.mkdir()
        directory = os.open(self.root, os.O_DIRECTORY)
        try:
            self.mod.fcntl.flock(directory, self.mod.fcntl.LOCK_EX)
            with self.assertRaisesRegex(RuntimeError, "正在部署"):
                self.deploy.install()
            self.assertEqual(list(self.root.iterdir()), [])
        finally:
            os.close(directory)

    def flat_service(self):
        self.deploy.uid = os.geteuid()
        self.deploy.data.mkdir(parents=True)
        (self.root / "app.py").write_text('VERSION = "v1"\n')
        (self.root / "server.py").write_text("# 旧版入口\n")
        (self.root / "gossip").mkdir(mode=0o700)
        (self.root / "gossip/db.py").write_text("# 旧版数据库\n")
        for name in ("server.py", "app.py", "gossip/db.py"):
            (self.root / name).chmod(0o600)
        command = self.deploy.command(8000, sys.executable, flat=True)
        args = " ".join('"' + word.replace("%", "%%").replace("$", "$$") + '"' for word in command)
        unit = ("[Service]\nUser=radar\nGroup=datausers\nWorkingDirectory="
                + str(self.root).replace("%", "%%") + "\nExecStart=" + args + "\n")
        self.mod.UNIT.write_text(unit)
        self.mod.UNIT.chmod(0o600)
        self.enabled = True
        self.mod.healthy = mock.Mock(return_value=True)
        self.serve(42, self.root, 8000)
        return unit.encode()

    def serve(self, pid, release, port):
        self.main_pid = pid
        proc = self.mod.PROC / str(pid)
        (proc / "net").mkdir(parents=True)
        (proc / "fd").mkdir()
        boot = self.mod.PROC / "sys/kernel/random/boot_id"
        boot.parent.mkdir(parents=True, exist_ok=True)
        boot.write_text("boot-A\n")
        (proc / "status").write_text("Uid: " + " ".join([str(self.deploy.uid)] * 4) + "\n")
        (proc / "stat").write_text(f"{pid} (python ) test) S " + "0 " * 18 + "12345 0\n")
        (proc / "exe").symlink_to(os.path.realpath(sys.executable))
        (proc / "cwd").symlink_to(release)
        command = self.deploy.command(port, sys.executable, self.deploy.systemd and release == self.root)
        (proc / "cmdline").write_bytes(b"\0".join(map(os.fsencode, command)) + b"\0")
        (proc / "net/tcp").write_text(f"header\n 0: 0100007F:{port:04X} 0 0A 0 0 0 47001 0 111\n")
        (proc / "fd/5").symlink_to("socket:[111]")

    def test_failed_first_restart_restores_flat_install(self):
        original = self.flat_service()

        def run(action, *args, **kwargs):
            if action == "start":
                if self.deploy.current.exists():
                    self.assertFalse((self.mod.PROC / "42").exists())
                    raise RuntimeError("启动失败")
                self.assertEqual(self.mod.UNIT.read_bytes(), original)
                self.serve(44, self.root, 8000)
            return self.systemctl(action, *args, **kwargs)

        self.mod.systemctl.side_effect = run
        with self.assertRaisesRegex(RuntimeError, "启动失败"):
            self.install()
        self.assertFalse(os.path.lexists(self.deploy.current))
        self.assertFalse(self.deploy.pending.exists())
        self.assertEqual(self.mod.UNIT.read_bytes(), original)
        self.assertEqual(self.mod.UNIT.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.main_pid, 44)
        self.assertEqual(self.mod.healthy.call_args_list, [mock.call(8000, "v1")] * 2)
        for name, mode in (("server.py", 0o640), ("app.py", 0o640), ("gossip", 0o750), ("gossip/db.py", 0o640)):
            self.assertEqual((self.root / name).stat().st_mode & 0o777, mode)

    def test_failed_stop_never_switches_or_launches_another_service(self):
        original = self.flat_service()

        def fail(action, *args, **kwargs):
            if action == "stop":
                raise RuntimeError("停服失败")
            return self.systemctl(action, *args, **kwargs)

        self.mod.systemctl.side_effect = fail
        with self.assertRaisesRegex(RuntimeError, "停服失败"):
            self.install()
        self.assertEqual(self.main_pid, 42)
        self.assertFalse(self.deploy.current.exists())
        self.assertEqual(self.mod.UNIT.read_bytes(), original)
        self.assertFalse(self.deploy.pending.exists())
        self.assertNotIn("start", [call.args[0] for call in self.mod.systemctl.call_args_list])

    def test_unsafe_flat_program_is_rejected_before_stopping(self):
        original = self.flat_service()
        (self.root / "gossip/other").symlink_to(self.bundle)
        with self.assertRaises(OSError):
            self.install()
        self.assertEqual(self.main_pid, 42)
        self.assertEqual(self.mod.UNIT.read_bytes(), original)
        self.mod.os.fchown.assert_not_called()
        self.mod.systemctl.assert_not_called()

    def test_inactive_disabled_unit_is_restored_after_partial_enable(self):
        original = self.flat_service()
        self.systemctl("stop")
        self.enabled = False

        def fail(action, *args, **kwargs):
            result = self.systemctl(action, *args, **kwargs)
            if action == "enable":
                raise RuntimeError("启用失败")
            return result

        self.mod.systemctl.side_effect = fail
        self.deploy.wait_ready = mock.Mock()
        with self.assertRaisesRegex(RuntimeError, "启用失败"):
            self.install()
        self.assertFalse(self.enabled)
        self.assertFalse(self.deploy.pending.exists())
        self.assertFalse(self.deploy.current.exists())
        self.assertEqual(self.mod.UNIT.read_bytes(), original)
        self.assertEqual([c.args[0] for c in self.mod.systemctl.call_args_list].count("start"), 1)

    def test_failed_candidate_stop_keeps_its_link_and_marker_until_retry(self):
        original = self.flat_service()

        def run(action, *args, **kwargs):
            if action == "start":
                if self.deploy.current.exists():
                    self.serve(43, self.deploy.current.resolve(), 9876)
                else:
                    self.serve(44, self.root, 8000)
            if action == "stop" and self.main_pid == 43:
                return mock.Mock(returncode=0)
            return self.systemctl(action, *args, **kwargs)

        self.mod.systemctl.side_effect = run
        ready = self.deploy.wait_ready
        self.deploy.wait_ready = mock.Mock(side_effect=RuntimeError("自检失败"))
        with self.assertRaisesRegex(RuntimeError, "未停止"):
            self.install()
        self.assertEqual(self.main_pid, 43)
        self.assertTrue(self.deploy.pending.exists())
        self.assertEqual(self.deploy.current.resolve(), Path(os.readlink(self.mod.PROC / "43/cwd")))
        self.assertNotEqual(self.mod.UNIT.read_bytes(), original)
        # 重试时存活候选已通过完整自检。先确认上次激活，新的坏包仍然要拒绝。
        self.deploy.wait_ready = ready
        self.bundle.write_bytes(b"invalid")
        with self.assertRaises(tarfile.ReadError):
            self.install()
        self.assertFalse(self.deploy.pending.exists())
        self.assertEqual(self.main_pid, 43)
        self.assertEqual([c.args[0] for c in self.mod.systemctl.call_args_list].count("stop"), 2)

    def test_interrupted_switch_retries_against_the_original_flat_unit(self):
        original = self.flat_service()
        first = []

        def interrupt(action, *args, **kwargs):
            if action == "daemon-reload":
                first.append(self.deploy.current.resolve())
                raise RuntimeError("模拟中断")
            return self.systemctl(action, *args, **kwargs)

        self.mod.systemctl.side_effect = interrupt
        # 跳过当次异常回退，模拟外部中断导致清理处理器来不及运行。
        with mock.patch.object(self.deploy, "restore", side_effect=SystemExit(77)), self.assertRaises(SystemExit):
            self.install()
        self.assertTrue(self.deploy.pending.exists())
        self.assertEqual(self.deploy.current.resolve(), first[0])
        self.assertNotEqual(self.mod.UNIT.read_bytes(), original)
        self.mod.UNIT.write_bytes(b"external change")
        with self.assertRaisesRegex(RuntimeError, "其他操作修改"):
            self.install()
        self.assertEqual(self.mod.UNIT.read_bytes(), b"external change")
        self.mod.UNIT.write_bytes((first[0] / ".candidate.service").read_bytes())
        restored = []

        def retry(action, *args, **kwargs):
            if action == "start":
                if self.deploy.current.exists():
                    self.assertNotEqual(self.deploy.current.resolve(), first[0])
                    raise RuntimeError("第二次启动失败")
                self.assertEqual(self.mod.UNIT.read_bytes(), original)
                restored.append(44 + len(restored))
                self.serve(restored[-1], self.root, 8000)
            return self.systemctl(action, *args, **kwargs)

        self.mod.systemctl.side_effect = retry
        with self.assertRaisesRegex(RuntimeError, "第二次启动失败"):
            self.install()
        self.assertEqual(restored, [44, 45])
        self.assertFalse(self.deploy.pending.exists())
        self.assertFalse(os.path.lexists(self.deploy.current))
        self.assertEqual(self.mod.UNIT.read_bytes(), original)

    def test_rollback_must_pass_health_and_can_resume_without_duplicate_start(self):
        self.flat_service()

        def run(action, *args, **kwargs):
            if action == "start":
                if self.deploy.current.exists():
                    raise RuntimeError("候选启动失败")
                self.serve(44, self.root, 8000)
            return self.systemctl(action, *args, **kwargs)

        self.mod.systemctl.side_effect = run
        self.mod.time = mock.Mock(wraps=self.mod.time)
        self.mod.time.monotonic.side_effect = [0, 0, 21]
        self.mod.time.sleep = mock.Mock()
        self.mod.healthy.side_effect = [True, False]
        with self.assertRaisesRegex(RuntimeError, "8000 健康检查失败"):
            self.install()
        self.assertEqual(self.main_pid, 44)
        self.assertEqual(json.loads(self.deploy.pending.read_text())["phase"], "restarting")
        self.mod.time.monotonic.side_effect = [0, 0]
        self.mod.healthy.side_effect = None
        self.bundle.write_bytes(b"invalid")
        with self.assertRaises(tarfile.ReadError):
            self.install()
        self.assertFalse(self.deploy.pending.exists())
        self.assertEqual([c.args[0] for c in self.mod.systemctl.call_args_list].count("start"), 2)

    def test_systemd_failure_restores_service_and_link(self):
        self.deploy.uid = os.geteuid()
        previous = self.deploy.releases / "old"
        previous.mkdir(parents=True)
        self.mod.unpack(self.bundle, previous)
        self.deploy.current.symlink_to(previous)
        original = self.deploy.unit(previous) + b"# previous\n"
        self.mod.UNIT.write_bytes(original)
        self.mod.UNIT.chmod(0o600)
        self.serve(42, previous, 9876)
        self.mod.healthy = mock.Mock(return_value=True)
        candidates = []

        def run(action, *args, **kwargs):
            if action == "start":
                release = self.deploy.current.resolve()
                if release != previous:
                    candidates.append(release)
                    self.assertNotEqual(self.mod.UNIT.read_bytes(), original)
                    self.serve(43, release, 9876)
                else:
                    self.assertFalse((self.mod.PROC / "43").exists())
                    self.serve(44, previous, 9876)
            return self.systemctl(action, *args, **kwargs)

        self.mod.systemctl.side_effect = run
        ready = self.deploy.wait_ready

        def fail(release, *args):
            if release != previous:
                raise RuntimeError("自检失败")
            ready(release, *args)

        self.deploy.wait_ready = fail
        with self.assertRaisesRegex(RuntimeError, "自检失败"):
            self.install()
        self.assertEqual(self.deploy.current.resolve(), previous)
        self.assertEqual(self.mod.UNIT.read_bytes(), original)
        self.assertEqual(self.mod.UNIT.stat().st_mode & 0o777, 0o600)
        self.assertEqual((candidates[0] / ".previous.service").read_bytes(), original)
        self.assertFalse(self.enabled)
        calls = [c.args[0] for c in self.mod.systemctl.call_args_list if c.args[0] != "show"]
        self.assertEqual(calls, ["stop", "daemon-reload", "start", "stop",
                                 "daemon-reload", "start", "is-active"])

    def test_non_systemd_rollback_uses_old_port_and_interpreter(self):
        self.deploy.systemd = False
        self.deploy.uid = os.geteuid()
        old = self.deploy.releases / "old"
        old.mkdir(parents=True)
        self.deploy.current.symlink_to(old)
        self.mod.unpack(self.bundle, old)
        self.serve(42, old, 8000)
        self.mod.healthy = mock.Mock(return_value=True)
        record = dict(self.mod.birth(42), port=8000, python=sys.executable, version="v1")
        (old / ".guatan-process.json").write_text(json.dumps(record))
        self.mod.signal.pidfd_send_signal.side_effect = lambda *_: self.systemctl("stop")
        child = mock.Mock()
        child.poll.return_value = None
        self.deploy.start = mock.Mock(side_effect=[child, mock.Mock()])
        self.deploy.wait_ready = mock.Mock(side_effect=[RuntimeError("自检失败"), None])
        with self.assertRaisesRegex(RuntimeError, "自检失败"):
            self.install()
        self.assertEqual(self.deploy.current.resolve(), old)
        child.terminate.assert_called_once_with()
        child.wait.assert_called_once_with(timeout=15)
        self.assertEqual(self.deploy.start.call_args, mock.call(old, 8000, sys.executable, "v1"))
        self.assertEqual(self.deploy.wait_ready.call_args.args[1], "v1")
        self.mod.systemctl.assert_not_called()

    def old_database(self):
        path = self.deploy.data / "guatan.db"
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA wal_autocheckpoint=0;
            CREATE TABLE threads (tid INTEGER PRIMARY KEY, participants INTEGER);
            CREATE TABLE floors (tid, floor, sub_id, user_id, user_name, deleted, ts,
                                 is_op, likes, sub_count, images, starred, content);
            CREATE TABLE alerts (id INTEGER PRIMARY KEY, rule_id, delivery_status, delivery_note,
                                 created_at, read, dedupe_key);
            INSERT INTO threads VALUES (101, 7);
            INSERT INTO floors(tid, floor, sub_id, user_id, user_name, deleted, ts)
                VALUES (101, 2, 0, 123, '', 0, 0);
            INSERT INTO alerts(id, delivery_status) VALUES (1, 'email_pending');
        """)
        self.assertTrue((self.deploy.data / "guatan.db-wal").stat().st_size)
        return db

    def assert_original_database(self, db):
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT * FROM threads").fetchall(), [(101, 7)])
        self.assertEqual(db.execute("SELECT delivery_status FROM alerts").fetchone()[0], "email_pending")

    def test_wal_preflight_and_rollback_never_migrate_the_original(self):
        self.flat_service()
        db = self.old_database()
        versions = []

        def run(action, *args, **kwargs):
            if action == "start":
                if self.deploy.current.exists():
                    versions.append(self.deploy.current.resolve())
                    raise RuntimeError("启动失败")
                self.serve(44, self.root, 8000)
            return self.systemctl(action, *args, **kwargs)

        self.mod.systemctl.side_effect = run
        with self.assertRaisesRegex(RuntimeError, "启动失败"):
            self.install()
        backup = versions[0] / ".previous.db"
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        with contextlib.closing(sqlite3.connect(backup.as_uri() + "?immutable=1", uri=True)) as snapshot:
            self.assert_original_database(snapshot)
        self.assert_original_database(db)
        self.assertEqual(self.main_pid, 44)
        self.assertFalse(self.deploy.pending.exists())

    def test_newer_database_is_rejected_before_switch(self):
        original = self.flat_service()
        db = self.old_database()
        db.execute("PRAGMA user_version=999")

        def run(action, *args, **kwargs):
            if action == "start":
                self.assertFalse(self.deploy.current.exists())
                self.serve(44, self.root, 8000)
            return self.systemctl(action, *args, **kwargs)

        self.mod.systemctl.side_effect = run
        with self.assertRaisesRegex(RuntimeError, "拒绝降级"):
            self.install()
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 999)
        self.assertEqual(self.mod.UNIT.read_bytes(), original)
        self.assertFalse(self.deploy.pending.exists())

    def test_new_business_writes_block_automatic_rollback_and_retry(self):
        original = self.flat_service()
        db = self.old_database()

        def fail(release, *args):
            self.assertNotEqual(release, self.root)
            self.assertEqual(self.main_pid, 0)
            self.serve(43, release, 9876)
            # 模拟候选程序已完成真实 Db 初始化、邮件恢复并收到一条新业务写入。
            code = """
import os, sys
sys.path.insert(0, os.getcwd())
from gossip.db import Db
db = Db(sys.argv[1])
db.recover_pending_emails()
with db.conn:
    db.conn.execute("INSERT INTO threads(tid, participants) VALUES (102, 99)")
db.close()
"""
            subprocess.run([sys.executable, "-IB", "-c", code, self.deploy.data / "guatan.db"],
                           cwd=release, check=True, timeout=10)
            raise RuntimeError("新程序自检失败")

        self.deploy.wait_ready = fail
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "数据库已有变化"):
                self.install()
            self.assertEqual(self.main_pid, 0)
            self.assertTrue(self.deploy.pending.exists())
            self.assertNotEqual(self.mod.UNIT.read_bytes(), original)
            self.assertEqual(db.execute("SELECT tid, participants FROM threads ORDER BY tid").fetchall(),
                             [(101, 1), (102, 99)])
            self.assertEqual(db.execute("SELECT delivery_status FROM alerts").fetchone()[0], "email_unknown")
        backup = self.deploy.current.resolve() / ".previous.db"
        with contextlib.closing(sqlite3.connect(backup.as_uri() + "?immutable=1", uri=True)) as saved:
            self.assert_original_database(saved)
        self.assertEqual([c.args[0] for c in self.mod.systemctl.call_args_list].count("start"), 1)

    def test_interruption_during_rollback_rechecks_database_before_restarting(self):
        self.flat_service()
        db = self.old_database()
        original_switch = self.mod.switch

        def interrupt(link, target):
            if target is None:
                raise SystemExit(77)
            original_switch(link, target)

        self.deploy.wait_ready = mock.Mock(side_effect=RuntimeError("候选自检失败"))
        with mock.patch.object(self.mod, "switch", interrupt), self.assertRaises(SystemExit):
            self.install()
        self.assertEqual(json.loads(self.deploy.pending.read_text())["phase"], "restoring")
        with db:
            db.execute("INSERT INTO threads VALUES (102, 99)")
        with self.assertRaisesRegex(RuntimeError, "数据库已有变化"):
            self.install()
        self.assertEqual(db.execute("SELECT participants FROM threads WHERE tid=102").fetchone()[0], 99)
        self.assertTrue(self.deploy.pending.exists())
        self.assertEqual(self.main_pid, 0)
        self.assertEqual([c.args[0] for c in self.mod.systemctl.call_args_list].count("start"), 1)

    def test_non_systemd_shell_runs_only_after_identity_is_saved(self):
        self.deploy.systemd = False
        self.deploy.data.mkdir(parents=True)
        (self.deploy.data / "guatan.env").write_text("TEST_LOCAL='空格 50% $x'\n")
        release = self.deploy.releases / "offline"
        release.mkdir(parents=True)
        # 假入口只把参数写到临时日志，运行后立即退出。
        (release / "server.py").write_text("""
import json, os, sys
from pathlib import Path
record = json.loads(Path(".guatan-process.json").read_text())
print(json.dumps([os.getpid(), record["pid"], os.environ["TEST_LOCAL"], sys.argv[1:]]))
""")
        self.mod.subprocess = subprocess
        self.mod.birth = lambda pid: dict(pid=pid, start=12345, boot="offline")
        child = self.deploy.start(release, 9876, sys.executable, "v1")
        self.assertEqual(child.wait(timeout=10), 0)
        result = json.loads((self.deploy.data / "server.out").read_text())
        self.assertEqual(result, [child.pid, child.pid, "空格 50% $x", self.deploy.command(9876, sys.executable)[3:]])

    def test_manually_stopped_flat_service_can_restart_without_systemd(self):
        self.deploy.systemd = False
        self.deploy.uid = os.geteuid()
        self.deploy.data.mkdir(parents=True)
        (self.root / "app.py").write_text('VERSION = "v1"\n')
        (self.root / "server.py").write_text("# 旧入口\n")
        (self.deploy.data / "guatan.pid").write_text("42\n")
        self.mod.healthy = mock.Mock(return_value=True)
        children = []

        def start(args, cwd, **kwargs):
            child = mock.Mock(pid=43 + len(children))
            self.serve(child.pid, cwd, 9876)
            child.stdin = io.BytesIO()
            child.poll.return_value = 1 if cwd != self.root else None
            child.wait.side_effect = lambda **options: self.systemctl("stop")
            children.append(child)
            return child

        self.mod.subprocess.Popen.side_effect = start
        with self.assertRaisesRegex(RuntimeError, "进程已退出"):
            self.install()
        self.assertEqual(len(children), 2)
        self.assertFalse(os.path.lexists(self.deploy.current))
        self.assertEqual(self.deploy.managed_process(self.root)["pid"], 44)
        self.assertEqual((self.deploy.data / "guatan.pid").read_text(), "42\n")
        self.assertFalse(self.deploy.pending.exists())
        self.mod.signal.pidfd_send_signal.assert_not_called()
        self.mod.systemctl.assert_not_called()
        self.mod.healthy.assert_called_once_with(9876, "v1")

    def make_process(self):
        self.release = self.deploy.releases / "running"
        self.release.mkdir(parents=True)
        self.serve(42, self.release, self.deploy.port)
        self.proc = self.mod.PROC / "42"
        self.record = {"pid": 42, "boot": "boot-A", "start": 12345, "port": 9876,
                       "python": sys.executable, "version": "v1"}
        self.state = self.release / ".guatan-process.json"
        self.state.write_text(json.dumps(self.record))

    def test_legacy_invalid_stale_and_unverified_pids(self):
        self.deploy.data.mkdir(parents=True)
        path = self.deploy.data / "guatan.pid"
        for value in ("", "0", "-1", "1", "bad", "42\n43", "2147483648"):
            path.write_text(value)
            with self.assertRaisesRegex(RuntimeError, "PID"):
                self.deploy.stop_previous(None)
        path.write_text("42\n")
        self.assertIsNone(self.deploy.stop_previous(None))
        self.make_process()
        with self.assertRaisesRegex(RuntimeError, "缺少启动时间"):
            self.deploy.stop_previous(None)
        self.mod.os.pidfd_open.assert_not_called()
        self.mod.signal.pidfd_send_signal.assert_not_called()

    def test_reused_pid_and_identity_mismatch_never_receive_a_signal(self):
        self.make_process()
        for change in ({"start": 12344}, {"boot": "boot-B"}, {"port": 9877}, {"python": "/other/python"}):
            self.state.write_text(json.dumps(dict(self.record, **change)))
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.deploy.stop_previous(self.release)
        self.state.write_text(json.dumps(self.record))
        (self.proc / "status").write_text("Uid: 47001 0 47001 47001\n")
        with self.assertRaisesRegex(RuntimeError, "不符"):
            self.deploy.stop_previous(self.release)
        self.mod.signal.pidfd_send_signal.assert_not_called()

    def test_only_verified_pidfd_receives_term_and_timeout_aborts(self):
        self.make_process()
        self.assertEqual(self.deploy.stop_previous(self.release), self.record)
        self.mod.os.pidfd_open.assert_called_once_with(42)
        self.mod.signal.pidfd_send_signal.assert_called_once_with(mock.ANY, signal.SIGTERM)
        self.mod.select.poll.return_value.poll.return_value = []
        with self.assertRaisesRegex(RuntimeError, "未退出"):
            self.deploy.stop_previous(self.release)
        self.assertEqual(self.mod.signal.pidfd_send_signal.call_count, 2)
        self.mod.os.pidfd_open.side_effect = ProcessLookupError
        self.assertIsNone(self.deploy.stop_previous(self.release))
        self.assertEqual(self.mod.signal.pidfd_send_signal.call_count, 2)

    def test_health_requires_the_new_listener_and_expected_json(self):
        self.make_process()
        connection = self.mod.http.client.HTTPConnection.return_value
        response = connection.getresponse.return_value
        for status, body in ((302, b'{"ok":true,"version":"v1"}'), (200, b'{"ok":false}'),
                             (200, b'{"ok":true,"version":"other"}'), (200, b'{"ok":1,"version":"v1"}')):
            response.status = status
            response.read.return_value = body
            self.assertFalse(self.mod.healthy(9876, "v1"))
        response.read.return_value = b'{"ok":true,"version":"v1"}'
        child = mock.Mock(pid=42)
        child.poll.return_value = None
        self.deploy.wait_ready(self.release, "v1", child, 9876, sys.executable)
        self.assertEqual(json.loads(self.state.read_text()), self.record)
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        self.mod.http.client.HTTPConnection.reset_mock()
        (self.proc / "net/tcp").write_text("header\n 0: 0100007F:2694 0 0A 0 0 0 47001 0 999\n")
        self.mod.time = mock.Mock()
        self.mod.time.monotonic.side_effect = [0, 0, 21]
        with self.assertRaisesRegex(RuntimeError, "健康检查失败"):
            self.deploy.wait_ready(self.release, "v1", child, 9876, sys.executable)
        self.mod.http.client.HTTPConnection.assert_not_called()

    def test_systemd_pid_change_during_probe_is_not_success(self):
        self.make_process()
        self.mod.systemctl.side_effect = [mock.Mock(stdout="42"), mock.Mock(stdout="43")]
        self.mod.healthy = mock.Mock(return_value=True)
        self.mod.time = mock.Mock()
        self.mod.time.monotonic.side_effect = [0, 0, 21]
        with self.assertRaisesRegex(RuntimeError, "健康检查失败"):
            self.deploy.wait_ready(self.release, "v1", None, 9876, sys.executable)
        self.mod.healthy.assert_called_once_with(9876, "v1")
