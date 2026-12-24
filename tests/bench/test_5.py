"""Execute the recipe with fake system tools and redirected guest paths; no VM/network."""
import errno
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

REPO = Path(__file__).resolve().parents[2]
RECIPE = REPO / "contrib/bench"
FAKE = '''import hashlib, json, os, pathlib, shutil, sys
name, a = pathlib.Path(sys.argv[0]).name, sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as log: log.write(json.dumps([name, *a]) + "\\n")
if name == os.environ.get("FAKE_FAIL"): sys.exit(1)
if name == "id":
    if a == ["-u", "bench"] and not (os.environ.get("BENCH_EXISTS") or pathlib.Path(os.environ["FAKE_LOG"] + ".account").exists()): sys.exit(1)
    print(1234 if a == ["-u", "bench"] else os.environ["FAKE_UID"])
elif name == "useradd": pathlib.Path(os.environ["FAKE_LOG"] + ".account").touch()
elif name == "dirname": print(pathlib.Path(a[-1]).parent)
elif name == "cat": sys.stdout.write(sys.stdin.read())
elif name == "python3":
    import types
    stub = types.SimpleNamespace(version_info=(3, int(os.environ["PY_MINOR"])), exit=sys.exit)
    exec(a[-1].replace("import sys;", "").strip(), {"sys": stub})
elif name == "install":
    mode, paths = int(a[a.index("-m") + 1], 8), a[a.index("-m") + 2:]
    if "-d" in a:
        for p in paths: pathlib.Path(p).mkdir(parents=True, exist_ok=True); os.chmod(p, mode)
    else:
        for p in paths[:-1]:
            dest = pathlib.Path(paths[-1]); dest = dest / pathlib.Path(p).name if dest.is_dir() else dest
            shutil.copyfile(p, dest); os.chmod(dest, mode)
elif name == "chmod": os.chmod(a[1], int(a[0], 8))
elif name == "grep": sys.exit(a[-2] not in pathlib.Path(a[-1]).read_text().splitlines())
elif name == "mountpoint": sys.exit(not pathlib.Path(os.environ["FAKE_LOG"] + ".mounted").exists())
elif name == "mount":
    pathlib.Path(a[-1], "lost+found").mkdir()
    pathlib.Path(os.environ["FAKE_LOG"] + ".mounted").touch()
elif name == "rmdir": pathlib.Path(a[-1]).rmdir()
elif name == "dpkg-query":
    for p in a[2:]: print(p + "\\tfixture-version")
elif name == "sha256sum":
    for p in a: print(hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest() + "  " + p)
'''


def run(command, **options):
    """Run a script this process just wrote. A thread forking meanwhile hands its child our
    write descriptor until that child execs (O_CLOEXEC), so our exec briefly fails with
    ETXTBSY. Retry it: once one exec succeeds no writer remains, and none reopens the file."""
    for attempt in range(100):
        try:
            return subprocess.run(command, capture_output=True, text=True, timeout=300, **options)
        except OSError as error:
            if error.errno != errno.ETXTBSY or attempt == 99:
                raise
            time.sleep(0.05)


class BenchRecipeTest(unittest.TestCase):
    def test_no_host_shares(self):
        text = (RECIPE / "lima.yaml").read_text()
        config = json.loads("\n".join(line for line in text.splitlines() if not line.startswith("#")))
        self.assertEqual(config["minimumLimaVersion"], "2.2.1")
        self.assertEqual([config[k] for k in ("vmType", "os", "arch", "cpus", "memory", "disk")],
                         ["vz", "Linux", "aarch64", 2, "2GiB", "20GiB"])
        self.assertEqual(config["images"], [{
            "location": "https://cloud.debian.org/images/cloud/trixie/20261001-2618/"
                        "debian-13-genericcloud-arm64-20261001-2618.qcow2",
            "arch": "aarch64",
            "digest": "sha512:d8470b8c6c38fead046c794b5800a5a7b96672d5bcf543cc230ceb0c4b8ace05ed"
                      "341a0c8928045422243fde26b2f1f2f58e99244c65709ffda2e3d4b674dd5a",
        }])
        self.assertTrue(config["plain"])
        self.assertEqual(config["mounts"], [])
        self.assertFalse(any(config["ssh"].values()))
        self.assertFalse(any(config["containerd"].values()))
        self.assertFalse(config["propagateProxyEnv"])
        self.assertEqual(config["portForwards"], [dict(guestIP="0.0.0.0", guestPortRange=[1, 65535],
                                                     proto="any", ignore=True)])

    def provision(self, fail="", exists=False, minor=13, uid=0, args=(),
                  key="ssh-ed25519 fixture-public-key\n", runs=1):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        bundle, binary = root / "bundle", root / "bin"
        shutil.copytree(RECIPE, bundle)
        binary.mkdir()
        (root / "etc/ssh").mkdir(parents=True)
        (root / "etc/fstab").write_text("# guest filesystems\n")
        (root / "etc/ssh/sshd_config").write_text("# existing Lima admin configuration\n")
        for name in ("guest.py", "archive.py"):
            shutil.copyfile(REPO / "hansa/bench" / name, bundle / name)
        if key is not None:
            (bundle / "submission.pub").write_text(key)
        script = (bundle / "provision.sh").read_text()
        for prefix in ("/etc/", "/usr/local/", "/var/lib/"):
            script = script.replace(prefix, str(root) + prefix)
        (bundle / "provision.sh").write_text(script)
        fake = binary / "fake"
        fake.write_text("#!" + sys.executable + "\n" + FAKE)
        fake.chmod(0o755)
        run([str(fake)], env=dict(FAKE_LOG=os.devnull))  # One exec succeeds: provision.sh's cannot be busy.
        for name in ("id dirname apt-get python3 node useradd usermod passwd install cat chown chmod "
                     "dpkg-query sha256sum sysctl nft systemctl sshd sync truncate mkfs.ext4 grep mountpoint mount rmdir").split():
            (binary / name).symlink_to(fake)
        (root / "log").touch()
        env = dict(PATH=str(binary), FAKE_LOG=str(root / "log"), FAKE_FAIL=fail,
                   BENCH_EXISTS="1" if exists else "", PY_MINOR=str(minor), FAKE_UID=str(uid),
                   # Apple's Python keeps its compiled library under HOME: without it each fake compiles it again
                   **({"PYTHONPYCACHEPREFIX": sys.pycache_prefix} if sys.pycache_prefix else {}))
        for _ in range(runs):
            result = run(["/bin/sh", str(bundle / "provision.sh"), *args], env=env)
        calls = [json.loads(line) for line in (root / "log").read_text().splitlines()]
        return root, calls, result

    def test_shared_disk_limit(self):
        root, calls, result = self.provision(runs=2)
        self.assertEqual(result.returncode, 0, result.stderr)
        disk, slots = str(root / "var/lib/hansa-bench.img"), str(root / "var/lib/hansa-bench")
        order = [["install", "-d", "-o", "root", "-g", "root", "-m", "0700", slots],
                 ["truncate", "-s", "4G", disk], ["mkfs.ext4", "-F", "-m", "0", disk], ["mount", slots],
                 ["rmdir", slots + "/lost+found"],
                 ["install", "-d", "-o", "bench", "-g", "bench", "-m", "0700", slots]]
        self.assertEqual(sorted(calls.index(c) for c in order), [calls.index(c) for c in order])
        for c in order[1:5]: self.assertEqual(calls.count(c), 1)
        self.assertEqual(Path(disk).stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(Path(slots).iterdir()), [])
        self.assertEqual((root / "etc/fstab").read_text().splitlines(),
                         ["# guest filesystems", disk + " " + slots + " ext4 loop,discard,nosuid,nodev 0 0"])
        for failure in ("truncate", "mkfs.ext4", "mount"):
            _, stopped, result = self.provision(fail=failure)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(any(c[0] == "install" and "bench" in c for c in stopped))
            self.assertNotIn(["systemctl", "reload", "ssh.service"], stopped)

    def test_provision_syncs_last(self):
        _, calls, result = self.provision()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls[-1], ["sync"])
        self.assertEqual((RECIPE / "provision.sh").read_text().splitlines()[-1], "sync")

    def test_provision_checks_node_before_cleaning(self):
        node = ["node", "-e", ""]
        _, calls, result = self.provision()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(node, calls[:calls.index(["apt-get", "clean"])])

        _, stopped, result = self.provision(fail="node")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(stopped[-1], node)
        self.assertIn("step: check Python and Node.js", result.stdout.splitlines()[-1])

    def test_submission_key_required_before_install(self):
        for key in (None, ""):
            with self.subTest(key=key):
                root, calls, result = self.provision(key=key)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("submission.pub", result.stderr)
                self.assertIn("missing or empty", result.stderr)
                self.assertFalse(any(c[0] in ("apt-get", "install") for c in calls))
                self.assertFalse((root / "usr/local").exists())

    def test_forced_account_keeps_admin(self):
        root, calls, result = self.provision()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(["useradd", "-m", "-s", "/bin/sh", "bench"], calls)
        self.assertIn(["usermod", "-G", "", "-s", "/bin/sh", "bench"], calls)
        self.assertIn(["passwd", "-l", "bench"], calls)
        mask = ["systemctl", "mask", "user@1234.service"]
        self.assertLess(calls.index(["useradd", "-m", "-s", "/bin/sh", "bench"]), calls.index(mask))
        self.assertEqual((root / "etc/ssh/sshd_config").read_text(), "# existing Lima admin configuration\n")
        packages = ("bubblewrap nftables tmux chromium fontconfig fonts-dejavu-core fonts-wqy-microhei "
                    "git python3 nodejs openssh-server e2fsprogs").split()
        self.assertIn(["apt-get", "install", "-y", "--no-install-recommends", *packages], calls)
        match = (root / "etc/ssh/sshd_config.d/50-bench.conf").read_text().splitlines()
        self.assertEqual((match[0], match[-1]), ("Match User bench", "Match all"))
        options = dict(line.strip().split(" ", 1) for line in match[1:-1])
        for name in ("PermitTTY AllowTcpForwarding AllowStreamLocalForwarding AllowAgentForwarding "
                     "X11Forwarding PermitTunnel PermitUserRC PasswordAuthentication KbdInteractiveAuthentication").split():
            self.assertEqual(options[name], "no")
        self.assertEqual(options["AuthenticationMethods"], "publickey")
        self.assertEqual(options["AuthorizedKeysFile"], str(root / "etc/ssh/bench/authorized_keys"))
        launcher = Path(options["ForceCommand"])
        # Exercise the installed gateway and shared module, including Python's isolated imports.
        launcher.write_text(launcher.read_text().replace("/usr/bin/python3", shlex.quote(sys.executable)))
        # Execute it as sshd does, so its #! line is checked too.
        refused = run([str(launcher)], env=dict(SSH_ORIGINAL_COMMAND="echo forbidden"))
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("gateway infrastructure failure", refused.stderr)
        for path, mode in (("etc/ssh/bench/authorized_keys", "0644"), ("var/lib/hansa-bench", "0700")):
            self.assertEqual((root / path).stat().st_mode & 0o777, int(mode, 8))
            self.assertTrue(any(c[0] == "install" and mode in c and str(root / path) in c for c in calls))
        for call in (c for c in calls if c[0] == "install"):
            self.assertEqual(int(call[call.index("-m") + 1], 8) & 0o022, 0, call)
            if str(root / "var/lib/hansa-bench") not in call:
                self.assertEqual(call[call.index("-o") + 1], "root")
                self.assertEqual(call[call.index("-g") + 1], "root")
        self.assertIn(["chown", "root:root", str(launcher)], calls)
        self.assertIn(["chmod", "0755", str(launcher)], calls)
        self.assertIn("ssh_deletekeys: false", (root / "etc/cloud/cloud.cfg.d/99-bench-keep-host-keys.cfg").read_text())
        self.assertIn("ssh_genkeytypes: []", (root / "etc/cloud/cloud.cfg.d/99-bench-keep-host-keys.cfg").read_text())
        self.assertEqual((root / "var/lib/hansa-bench-build/packages.tsv").read_text().splitlines(),
                         [f"{package}\tfixture-version" for package in packages])
        self.assertIn("lima.yaml", (root / "var/lib/hansa-bench-build/recipe.sha256").read_text())
        self.assertLess(calls.index(["sshd", "-t"]), calls.index(["systemctl", "reload", "ssh.service"]))
        _, again, result = self.provision(exists=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c[0] == "useradd" for c in again))
        self.assertIn(mask, again)
        _, stopped, result = self.provision(minor=12)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(c[0] == "useradd" for c in stopped))
        for options in (dict(uid=1000), dict(args=("unexpected",))):
            _, stopped, result = self.provision(**options)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(any(c[0] == "apt-get" for c in stopped))

    def test_bench_drop_first(self):
        root, calls, result = self.provision()
        self.assertEqual(result.returncode, 0, result.stderr)
        edge = (root / "etc/nftables.conf").read_text()
        self.assertIn("table inet bench_edge", edge)
        self.assertLess(edge.index("flush ruleset"), edge.index("table inet bench_edge"))
        self.assertIn("type filter hook output priority 0; policy accept;", edge)
        rules = [line.strip() for line in edge.splitlines() if line.strip().endswith(("drop", "accept"))]
        self.assertEqual(rules[:3], ['meta skuid "bench" counter drop', 'oifname "lo" accept',
                                    'ct state established,related accept'])
        self.assertEqual(rules[3:7], ['ip daddr 192.168.5.2 udp dport 53 accept',
                                    'ip daddr 192.168.5.2 tcp dport 53 accept', 'udp sport 68 udp dport 67 accept',
                                    'ip daddr 192.168.5.2 drop'])
        for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
                     "169.254.0.0/16", "224.0.0.0/3"):
            self.assertIn(cidr, rules[7])
        self.assertEqual(rules[-1], "meta nfproto ipv6 drop")
        self.assertNotIn("198.18", edge)
        self.assertEqual((root / "etc/sysctl.d/90-hansa-bench.conf").read_text().splitlines(),
                         ["net.ipv6.conf.all.disable_ipv6 = 1", "net.ipv6.conf.default.disable_ipv6 = 1"])
        order = [["nft", "-c", "-f", str(root / "etc/nftables.conf")],
                 ["nft", "-f", str(root / "etc/nftables.conf")], ["systemctl", "enable", "--now", "nftables.service"],
                 ["sshd", "-t"], ["systemctl", "reload", "ssh.service"]]
        self.assertEqual(sorted(calls.index(c) for c in order), [calls.index(c) for c in order])
        for failure in ("python3", "sysctl", "nft", "systemctl", "sshd"):
            _, stopped, result = self.provision(fail=failure)
            self.assertNotEqual(result.returncode, 0, failure)
            self.assertNotIn(["systemctl", "reload", "ssh.service"], stopped)
