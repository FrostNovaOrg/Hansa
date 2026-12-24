"""Coordinator-only transport; private must be beneath the worker-denied desk state.
One exclusive owner per instance. New owners must reset before start/connect: never
adopt uncertain execution. Keep this barrier and strict pins while guests run code.
Build calls prepare, then pin with the trusted two-field Ed25519 public key;
rebuild uses a fresh private directory. No scanning or automatic key replacement.
"""
import base64
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import select
import stat
import subprocess
import sys
import threading
import time

INSTANCE = "hansa-bench"
PURGE = """import os, shutil
p='/var/lib/hansa-bench'
if not os.path.ismount(p): raise RuntimeError('bench storage is not mounted')
for entry in os.scandir(p):
    if entry.is_dir(follow_symlinks=False): shutil.rmtree(entry.path)
    else: os.unlink(entry.path)
os.chmod(p, 0o700); shutil.chown(p, 'bench', 'bench'); os.sync()
"""


class LimaCalledProcessError(subprocess.CalledProcessError):
    # step: the last "step: ..." marker line seen (None if none); tail: the redacted 64 KiB memory tail.
    step, tail, omitted = None, "", False

    def __str__(self):
        return super().__str__() + "\n" + self.stderr.decode("utf-8", errors="replace")


class LimaTimeoutExpired(subprocess.TimeoutExpired):
    step, tail, omitted = None, "", False

    def __str__(self):
        return super().__str__() + "\n" + self.stderr.decode("utf-8", errors="replace")


class _Tail(bytearray):
    """The bounded tail, plus the last complete "step: ..." marker line, seen however long ago."""
    step = None
    omitted = False


@contextmanager
def _stderr_tail():
    """Drain continuously into bounded memory, never an unbounded disk spool."""
    reader, writer = os.pipe()
    tail, done, line = _Tail(), threading.Event(), bytearray()
    def markers(data):
        *complete, rest = data.split(b"\n")
        for piece in complete:
            line.extend(piece)
            if line.startswith(b"step: ") and len(line) <= 200:
                tail.step = line[6:].decode("utf-8", errors="replace").strip()
            line.clear()
        line.extend(rest)
        del line[256:]  # A longer line is no marker; only its start matters.
    def drain():
        grace = 65536
        partial = False
        while not done.is_set() or grace > 0:
            if not select.select([reader], [], [], 0.05)[0]:
                if done.is_set() and not select.select([reader], [], [], 0)[0]: break
                continue
            after_done = done.is_set()  # A read may let the writer finish.
            data = os.read(reader, 8192)
            if not data: break
            markers(data)
            tail.extend(data)
            if len(tail) > 65536:
                partial = tail[-65537] != ord("\n")
                del tail[:-65536]
            if after_done: grace -= len(data)
        if partial:  # A key split at the cut would escape redaction.
            end = tail.find(b"\n")
            if end < 0 or end == len(tail) - 1:
                tail[:] = b"Hansa left out a line longer than 64 KiB."
                tail.omitted = True
            else:
                del tail[:end + 1]
    with os.fdopen(writer, "wb", buffering=0) as errors:
        thread = threading.Thread(target=drain)
        thread.start()
        try:
            yield errors, tail
        finally:
            errors.close()
            done.set()
            thread.join()
            os.close(reader)


def _private(path, directory=False):
    if directory:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)
            or (not directory and info.st_nlink != 1)):
        raise ValueError("bench identity must be private, owned and unlinked")


class VM:
    def __init__(self, private, *, run=subprocess.run, clock=time.monotonic):
        if sys.platform != "darwin":
            raise RuntimeError("bench requires macOS and Lima")
        self.private, self.run, self.clock = Path(private).absolute(), run, clock
        self.clean, self.port = False, None
        self.redact = None
        _private(self.private, True)
        _private(self.private / "lima", True)
        self.identity, self.known_hosts = self.private / "submission", self.private / "known_hosts"
        self.env = dict(HOME=str(self.private), LIMA_HOME=str(self.private / "lima"),
                        PATH=os.environ.get("PATH", os.defpath), LC_ALL="C")

    def _call(self, command, deadline, *, limit=900, merged=False, **streams):
        """merged: Lima's stdout goes into the same memory tail as its stderr, in the order written."""
        remaining = deadline - self.clock()
        if not math.isfinite(remaining) or remaining <= 0:
            raise TimeoutError("bench deadline")
        options = dict(check=True, timeout=min(remaining, limit), env=self.env,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if command[0] != "limactl":
            return self.run(command, **dict(options, **streams))
        try:
            with _stderr_tail() as (errors, tail):
                merge = dict(stdout=errors) if merged else {}
                return self.run(command, **dict(dict(options, stderr=errors, **merge), **streams))
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            data = bytes(tail)
            if self.redact is not None:
                data = self.redact(data.decode("utf-8", errors="replace")).encode("utf-8")
            if isinstance(error, subprocess.TimeoutExpired):
                failure = LimaTimeoutExpired(command, error.timeout, error.output, data[-4096:])
            else:
                failure = LimaCalledProcessError(error.returncode, command, error.output, data[-4096:])
            failure.step, failure.tail = tail.step, data.decode("utf-8", errors="replace")
            failure.omitted = tail.omitted
            raise failure from error

    def prepare(self, deadline):
        if not os.path.lexists(self.identity):
            self._call(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "",
                        "-f", str(self.identity)], deadline)
        _private(self.identity)

    def pin(self, public_key):
        fields = public_key.split()
        if (len(fields) != 2 or fields[0] != "ssh-ed25519"
                or base64.b64decode(fields[1], validate=True)[:19] != b"\0\0\0\x0bssh-ed25519\0\0\0 "
                or len(base64.b64decode(fields[1], validate=True)) != 51):
            raise ValueError("invalid Ed25519 host key")
        fd = os.open(self.known_hosts, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(INSTANCE + " " + " ".join(fields) + "\n")

    def _info(self, deadline):
        data = self._call(["limactl", "list", "--json", INSTANCE], deadline, stdout=subprocess.PIPE).stdout
        if len(data) > 65536:
            raise ValueError("Lima status limit")
        info = json.loads(data)
        if not isinstance(info, dict) or info.get("name") != INSTANCE:
            raise ValueError("unexpected Lima instance")
        return info

    def _boot(self, deadline):
        self._call(["limactl", "start", "--tty=false", INSTANCE], deadline)
        info = self._info(deadline)
        port = info.get("sshLocalPort")
        if info.get("status") != "Running" or type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Lima is not ready")
        return port

    @contextmanager
    def _failure(self):
        try:
            yield
        except BaseException:
            self.clean = False
            self.stop(self.clock() + 30)  # Independent, bounded teardown grace after request expiry.
            raise

    def start(self, deadline):
        if not self.clean:
            raise RuntimeError("bench closed; reset required")
        self.port = None
        with self._failure():
            self.port = self._boot(deadline)
        return self.port

    def stop(self, deadline):
        self.port = None
        try:
            self._call(["limactl", "stop", "--force", INSTANCE], deadline)
            if self._info(deadline).get("status") != "Stopped":
                raise RuntimeError("VM stop unconfirmed")
        except BaseException:
            self.clean = False
            raise

    def reset(self, deadline):
        """Stop first to kill survivors; boot only for admin purge, then confirm stopped."""
        self.clean, self.port = False, None
        try:
            self.stop(deadline)
            self._boot(deadline)
            self._call(["limactl", "shell", INSTANCE, "sudo", "-n", "--", "python3", "-I", "-c", PURGE], deadline)
        finally:
            self.stop(self.clock() + 30)
        self.clean = True

    def connect(self, source, target, deadline):
        """Blocking executor call. Broker supplies a live input pipe (EOF cancels),
        and drains/caps the output pipe. subprocess.run kills/reaps on timeout.
        """
        if not self.clean or self.port is None:
            raise RuntimeError("bench closed; start after reset required")
        with self._failure():
            _private(self.identity)
            _private(self.known_hosts)
            hosts = str(self.known_hosts).replace("\\", "\\\\").replace('"', '\\"')
            options = ["IdentitiesOnly=yes", "IdentityAgent=none", 'UserKnownHostsFile="' + hosts + '"',
                       "GlobalKnownHostsFile=/dev/null", "BatchMode=yes", "StrictHostKeyChecking=yes",
                       "HostKeyAlias=" + INSTANCE, "UpdateHostKeys=no", "CheckHostIP=no",
                       "ClearAllForwardings=yes", "ForwardAgent=no", "ControlPath=none",
                       "HostKeyAlgorithms=ssh-ed25519", "ConnectTimeout=10"]
            command = ["ssh", "-F", "/dev/null", "-T", "-i", str(self.identity)]
            for option in options:
                command += ["-o", option]
            self._call(command + ["-p", str(self.port), "bench@127.0.0.1", "bench-v1"],
                       deadline, stdin=source, stdout=target)
