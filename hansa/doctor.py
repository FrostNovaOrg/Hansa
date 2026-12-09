"""Read-only installation checks, independent of any desk or saved credentials."""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile

from . import without_session
from .desk import claude_bin, coordinator_adapter_kind, listed_desks, program, provider_entry
from .menu import language


PYTHON_MIN = (3, 9)
CLAUDE_MIN = (2, 1, 306)
NODE_MIN = (22, 12, 0)
SRT_VERSION = "0.0.79"
TIMEOUT = 15
GUIDE = "docs/getting-started.md"


def guide_path(lang=None):
    root = Path(__file__).resolve().parent.parent
    chinese = "docs/zh-CN/getting-started.md"
    if language(lang) == "zh" and (root / chinese).is_file():
        return str(root / chinese)
    if (root / GUIDE).is_file():
        return str(root / GUIDE)
    return "https://github.com/FrostNovaOrg/Hansa/blob/main/" + GUIDE


def version_text(version):
    return ".".join(map(str, version))


def package_version(executable):
    """Follow npm's executable link to its own package, never srt's CLI version."""
    try:
        for folder in Path(executable).resolve().parents:
            package = folder / "package.json"
            if package.is_file():
                data = json.loads(package.read_text(encoding="utf-8"))
                if data.get("name") == "@anthropic-ai/sandbox-runtime":
                    value = data.get("version")
                    return value if isinstance(value, str) else ""
    except (OSError, ValueError, RuntimeError, AttributeError):
        pass
    return ""


def _desk_uses_claude(settings: dict, coordinator) -> bool:
    """Return True if the desk's coordinator or any lane uses a Claude-based provider."""
    try:
        if not coordinator_adapter_kind(coordinator):
            return True
        for lane in (settings.get("lanes") or {}).values():
            if not isinstance(lane, dict):
                continue
            raw_provs = lane.get("providers") or []
            for item in raw_provs:
                pname = item if isinstance(item, str) else (item.get("provider") if isinstance(item, dict) else "")
                if not pname:
                    continue
                p = provider_entry(settings, pname)
                if isinstance(p, dict) and p.get("kind") in (None, "", "subscription", "compatible"):
                    return True
        return False
    except Exception:
        return True


def check(lang=None, *, desk=None, antigravity=False):
    lang = language(lang)
    guide = guide_path(lang)
    env = without_session(os.environ)
    rows = []

    ag_mode = bool(antigravity)
    ag_provider = None
    claude_needed = worker_tools_needed = True
    if desk is not None:
        try:
            s = desk.settings()
            coord_p = provider_entry(s, (s.get("coordinator") or {}).get("provider", ""))
            claude_needed = _desk_uses_claude(s, coord_p)
            if coordinator_adapter_kind(coord_p) and coord_p.get("kind") == "antigravity":
                ag_mode = True
                ag_provider = coord_p
                worker_tools_needed = bool(s.get("lanes"))
        except Exception:
            pass

    def tr(en, zh):
        return zh if lang == "zh" else en

    def which(name):
        return shutil.which(name, path=env.get("PATH", os.defpath)) or ""

    def fix(name):
        if name == "claude":
            return "npm install -g @anthropic-ai/claude-code@" + version_text(CLAUDE_MIN)
        if name == "srt":
            return "npm install -g @anthropic-ai/sandbox-runtime@" + SRT_VERSION
        if sys.platform == "darwin":
            command = "brew install " + name
            if which("brew"):
                return command
            return tr("Homebrew (brew) is not on PATH; install it from https://brew.sh, then run: ",
                      "PATH 中未找到 Homebrew（brew）；先从 https://brew.sh 安装，再运行：") + command
        if name == "node":
            minimum = version_text(NODE_MIN)
            return tr(f"Install Node {minimum} or newer: https://nodejs.org/en/download",
                      f"安装 Node {minimum} 或更新版本：https://nodejs.org/en/download")
        if which("apt-get"):
            return "sudo apt-get install " + {"python": "python3"}.get(name, name)
        return tr("See ", "参阅 ") + guide

    def row(name, state, found, need, repair=""):
        rows.append(dict(name=name, state=state, found=found, need=need, fix=repair if state != "ok" else ""))

    def run(argv, *, quiet=False, cwd=None, child_env=None):
        try:
            with subprocess.Popen(argv, env=child_env or env, cwd=cwd, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL if quiet else subprocess.PIPE,
                                  stderr=subprocess.DEVNULL if quiet else subprocess.STDOUT,
                                  text=True, errors="replace", start_new_session=True) as process:
                try:
                    output, _ = process.communicate(timeout=TIMEOUT)
                except subprocess.TimeoutExpired:
                    # srt starts children; kill the group, then bound the drain too:
                    # a child can leave the group while keeping the output pipe open.
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        process.kill()
                    try:
                        output, _ = process.communicate(timeout=1)
                    except subprocess.TimeoutExpired as e:
                        output = e.output or b""
                        if isinstance(output, bytes):
                            output = output.decode("utf-8", errors="replace")
                    return False, tr(f"no answer in {TIMEOUT} s", f"{TIMEOUT} 秒内未响应"), output or ""
            output = (output or "").strip()
            if process.returncode:
                return False, tr(f"exit {process.returncode}", f"退出码 {process.returncode}"), output
            return True, "", output
        except OSError as e:
            return False, tr(f"cannot start: {e}", f"无法启动：{e}"), ""

    def located(name):
        if name == "claude" and env.get("HANSA_CLAUDE"):
            return claude_bin(env), False
        path = which(name)
        return path or program(name, env), not bool(path)

    def path_note(path):
        return tr(f"; {path} is outside PATH; hansa serve needs it on its PATH",
                  f"；{path} 不在 PATH 中；请把这个工具所在目录加入 hansa serve 的 PATH")

    def path_fix(path):
        return "export PATH=" + shlex.quote(str(Path(path).absolute().parent)) + ':"$PATH"'

    # Compare targets without running a possibly older copy. Ignore inaccessible
    # PATH entries and dangling links so they cannot prevent the remaining checks.
    search_path = os.pathsep.join(p or os.curdir for p in env.get("PATH", os.defpath).split(os.pathsep)
                                  if os.access(p or os.curdir, os.R_OK | os.X_OK))
    first = shutil.which("hansa", path=search_path, mode=os.R_OK | os.X_OK)
    target = Path(__file__).resolve().parent.parent / "bin/hansa"
    if first and os.path.realpath(first) != os.path.realpath(target):
        first = os.path.abspath(first)
        desks = []
        for root, rec in listed_desks(include_missing=True):
            command = rec.get("hansa")
            if isinstance(command, str) and command and os.path.realpath(command) == os.path.realpath(first):
                desks.append(str(root))
        found = tr(f"{first} comes first on PATH and is another installation",
                   f"{first} 在 PATH 中优先找到，指向另一处安装")
        need = tr(f"hansa on PATH resolves to {target}", f"PATH 中的 hansa 指向 {target}")
        if desks:
            folders = ", ".join(desks)
            row("hansa PATH", "note",
                tr(f"{first} comes first on PATH; it is the installation of desk {folders}",
                   f"{first} 在 PATH 中优先找到；它是工作台 {folders} 的安装"),
                need,
                tr(f"Plain hansa runs that installation; run this one by its full path {target}; hansa up --all "
                   "and the menu start each desk with its own installation.",
                   f"直接运行 hansa 会使用该安装；请通过完整路径 {target} 运行当前安装；hansa up --all 和菜单会使用"
                   "各自的安装启动每个工作台。"))
        elif os.path.islink(first):
            row("hansa PATH", "fails", found, need,
                tr(f"Point the link {first} at {target} or remove the link, then open a new terminal.",
                   f"请将链接 {first} 指向 {target}，或删除该链接，然后打开新终端。"))
        else:
            folder = os.path.dirname(first)
            row("hansa PATH", "fails", found, need,
                tr(f"Remove {folder} from PATH in your shell profile, or put ~/.local/bin before it, then open a new terminal.",
                   f"请在 shell 配置文件中从 PATH 移除 {folder}，或将 ~/.local/bin 放在它前面，然后打开新终端。"))

    current = tuple(sys.version_info[:3])
    row("Python", "ok" if current >= PYTHON_MIN else "fails", f"{version_text(current)} ({sys.executable})",
        ">= " + version_text(PYTHON_MIN), fix("python"))

    claude = ""
    for name, label, args, minimum in (("git", "Git", ["--version"], None),
                                       ("node", "Node", ["--version"], NODE_MIN),
                                       ("claude", "Claude Code", ["--version"], CLAUDE_MIN),
                                       ("tmux", "tmux", ["-V"], None)):
        try:
            path, extra = located(name)
        except RuntimeError as e:
            row(label, "fails", str(e), ">= " + version_text(minimum), str(e))
            continue
        if name == "claude":
            claude = path
        need = ">= " + version_text(minimum) if minimum else tr("present", "已安装")
        if name == "tmux":
            need = tr("recommended; hansa up needs it to start the coordinator",
                      "建议安装；hansa up 需要它来启动协调员")
        if not path:
            found = tr("missing", "未找到")
            if name == "tmux":
                found += tr("; hansa up cannot start the coordinator without tmux",
                            "；没有 tmux，hansa up 无法启动协调员")
            row(label, "note" if name == "tmux" else "fails", found, need, fix(name))
            continue
        ok, error, output = run([path, *args])
        state = "ok" if ok else "fails"
        found = f"{output} ({path})" if ok else f"{path}: {error}"
        if ok and minimum:
            match = re.search(r"(?<!\d)(\d+)\.(\d+)\.(\d+)\b", output)
            if not match or tuple(map(int, match.groups())) < minimum:
                state = "fails"
        repair = fix(name)
        if extra:
            found += path_note(path)
            if state == "ok":
                state = "note"
                repair = path_fix(path)
            else:
                repair += "; " + path_fix(path)
        row(label, state, found, need, repair)

    login_fix = tr("Run claude auth login yourself (the principal).",
                   "请负责人亲自运行 claude auth login。")
    if claude:
        ok, error, _ = run([claude, "auth", "status"], quiet=True)
        row("Claude login", "ok" if ok else "fails", tr("logged in", "已登录") if ok else error,
            tr("logged in", "已登录"), login_fix)
    else:
        row("Claude login", "fails", tr("Claude Code missing", "未找到 Claude Code"),
            tr("logged in", "已登录"), fix("claude") + "; " + login_fix)

    srt = which("srt")
    need = tr(f"present; package {SRT_VERSION} recommended", f"已安装；建议使用软件包 {SRT_VERSION}")
    if srt:
        version = package_version(srt)
        row("srt", "ok" if version == SRT_VERSION else "note",
            f"{version or tr('package version unknown', '软件包版本未知')} ({srt})", need, fix("srt"))
    else:
        row("srt", "fails", tr("missing", "未找到"), need, fix("srt"))

    if sys.platform.startswith("linux"):
        for name, executable in (("bubblewrap", "bwrap"), ("socat", "socat")):
            path = which(executable)
            row(name, "ok" if path else "fails", path or tr("missing", "未找到"),
                tr("present on Linux", "Linux 上必须安装"), fix(name))
        path = which("rg")
        row("rg", "ok" if path else "note", path or
            tr("missing; srt skips scanning for nested settings folders to keep from workers",
               "未找到；srt 会跳过扫描需要向工作智能体屏蔽的嵌套设置文件夹"),
            tr("recommended on Linux for srt's nested settings scan",
               "Linux 上建议安装，供 srt 扫描嵌套设置文件夹"), fix("ripgrep"))

    need = tr("srt runs /usr/bin/true in a sandbox", "srt 在沙箱中运行 /usr/bin/true")
    if not srt:
        row("Sandbox", "skipped", tr("srt missing", "未找到 srt"), need, fix("srt"))
    else:
        prerequisites = [r["fix"] for r in rows if r["state"] == "fails"
                         and r["name"] in ("Node", "bubblewrap", "socat")]
        section = "#安装所需工具" if guide.endswith("/zh-CN/getting-started.md") else "#install-the-tools"
        repair = "; ".join([*prerequisites, tr("See ", "参阅 ") + guide + section])
        try:
            with tempfile.TemporaryDirectory(prefix="hansa-doctor-") as temporary:
                folder = Path(temporary).resolve()
                settings = folder / "settings.json"
                settings.write_text(json.dumps({"network": {"allowedDomains": [], "deniedDomains": []},
                                                "filesystem": {"allowWrite": [str(folder)], "denyWrite": [],
                                                               "denyRead": []}}), encoding="utf-8")
                ok, error, output = run([srt, "--settings", str(settings), "--", "/usr/bin/true"], cwd=str(folder),
                                        child_env={**env, "TMPDIR": str(folder), "CLAUDE_CODE_TMPDIR": str(folder)})
                found = tr("ran /usr/bin/true", "成功运行 /usr/bin/true") if ok else error
                if not ok and output:
                    found += "\n" + "\n".join(output.splitlines()[-8:])
                row("Sandbox", "ok" if ok else "fails", found, need, repair)
        except OSError as e:
            row("Sandbox", "fails", str(e), need, repair)

    for r in rows:
        if r["state"] != "fails":
            continue
        if not claude_needed and r["name"] in ("Claude Code", "Claude login"):
            r["state"] = "note"
            r["need"] = tr("only needed if you add Claude or Anthropic-compatible workers",
                           "仅在配置 Claude 或 Anthropic 兼容工作智能体时需要")
        if not worker_tools_needed and r["name"] in ("Node", "srt", "Sandbox", "bubblewrap", "socat"):
            r["state"] = "note"
            r["need"] = (tr("used by worker lanes or the optional pi-tui", "工作线或可选的 pi-tui 需要")
                         if r["name"] == "Node" else tr("used by worker lanes", "工作线需要"))

    if ag_mode:
        from . import acp_host, coord_antigravity

        ag_fix = tr("Install or update Antigravity CLI (`agy`), or set provider antigravity_path / HANSA_ANTIGRAVITY_BIN",
                    "安装或更新 Antigravity CLI（agy），或配置服务商 antigravity_path / HANSA_ANTIGRAVITY_BIN")
        ag_need = tr("present (`agy acp` coordinator)", "已安装（用于 `agy acp` 协调席）")
        try:
            ag_bin = coord_antigravity.resolve_antigravity_bin(ag_provider, env=env)
        except RuntimeError:
            ag_bin = ""
        if not ag_bin:
            row("Antigravity (agy)", "fails", tr("missing", "未找到"), ag_need, ag_fix)
        elif not os.path.isabs(ag_bin):
            # A relative path would be found through the folder doctor runs from: do not run it.
            row("Antigravity (agy)", "fails", tr(f"{ag_bin}: not a full path", f"{ag_bin}：不是完整路径"),
                ag_need, ag_fix)
        else:
            # Start agy in a new empty folder, not the one doctor was run from, as the srt probe is.
            with tempfile.TemporaryDirectory(prefix="hansa-doctor-agy-") as neutral:
                ok, error, output = run([ag_bin, "--version"], cwd=neutral)
                help_ok, help_error, help_text = run([ag_bin, "acp", "--help"], cwd=neutral) if ok else (False, "", "")
            found = f"{output} ({ag_bin})" if ok else f"{ag_bin}: {error}"
            if ok:
                ok = help_ok and bool(re.search(r"(?im)^\s*usage:\s+(?:\S+\s+)?acp(?:\s|$)", help_text))
                if ok:
                    found += tr("; ACP subcommand available", "；支持 ACP 子命令")
                else:
                    found += tr("; `agy acp --help` did not confirm ACP support", "；`agy acp --help` 未确认支持 ACP")
                    if help_error:
                        found += f" ({help_error})"
            row("Antigravity (agy)", "ok" if ok else "fails", found, ag_need, ag_fix)

        req_fix = tr(
            "uv venv --seed --python 3.13 .venv && .venv/bin/pip install -r requirements-antigravity.txt",
            "在仓库目录下创建 Python 3.10–3.15 虚拟环境：uv venv --seed --python 3.13 .venv && .venv/bin/pip install -r requirements-antigravity.txt",
        )
        # `-c` puts the working folder first on the child's path, so run the import from a new empty folder and
        # with -E (no PYTHON* variables); a module of that name in the folder doctor was run from is never run.
        # The user site and no-site choices follow hansa's own interpreter.
        python_flags = ["-E", *(["-s"] if sys.flags.no_user_site else []), *(["-S"] if sys.flags.no_site else [])]
        with tempfile.TemporaryDirectory(prefix="hansa-doctor-acp-") as neutral:
            acp_ok, acp_error, _ = run([sys.executable, *python_flags, "-c", "import acp"], quiet=True, cwd=neutral)
        row("Antigravity ACP SDK",
            "ok" if acp_ok else "fails",
            tr("agent-client-protocol imports successfully", "可导入 agent-client-protocol") if acp_ok
            else tr(f"cannot import agent-client-protocol ({acp_error})", f"无法导入 agent-client-protocol（{acp_error}）"),
            tr("required for Antigravity ACP coordinator", "Antigravity ACP 协调席必需"),
            req_fix)

        pi_ok = acp_host.pi_tui_available()
        textual_ok = acp_host.textual_available()
        tui_ok = pi_ok or textual_ok
        pi_fix = tr(
            "npm --prefix hansa/acp_host/pi_tui install",
            "安装推荐的 MIT pi-tui 前端：npm --prefix hansa/acp_host/pi_tui install（或保留 Textual）",
        )
        if pi_ok:
            tui_found = tr("@earendil-works/pi-tui (MIT) installed", "已安装 @earendil-works/pi-tui (MIT)")
        elif textual_ok:
            tui_found = tr(
                "textual installed (optional: install pi-tui for native scroll/IME)",
                "已安装 textual（可选安装 pi-tui 以获得原生滚动和中文输入法体验）",
            )
        else:
            tui_found = tr(
                "no TUI frontend installed (will fall back to --plain CLI)",
                "未安装 TUI 前端（将自动回退到 --plain 纯终端模式）",
            )
        row("Antigravity TUI",
            "ok" if tui_ok else "note",
            tui_found,
            tr("recommended for rich terminal TUI", "建议安装，用于交互式终端 TUI"),
            pi_fix if not pi_ok else req_fix)

        if desk is not None:
            load_err = coord_antigravity.policy_load_problem(desk)
            if load_err:
                row("Antigravity policy", "fails", load_err,
                    tr("valid .hansa/antigravity-coordinator.json", "有效的 .hansa/antigravity-coordinator.json"),
                    tr(f"Fix {coord_antigravity.policy_path(desk)}", f"请修正 {coord_antigravity.policy_path(desk)}"))
            else:
                pol = coord_antigravity.load_policy(desk)
                probs = coord_antigravity.validate_policy(pol)
                ctx = pol.get("context") if isinstance(pol.get("context"), dict) else {}
                aa = pol.get("auto_approve") if isinstance(pol.get("auto_approve"), dict) else {}
                if probs:
                    row("Antigravity policy", "fails", "; ".join(probs),
                        tr("valid .hansa/antigravity-coordinator.json", "有效的 .hansa/antigravity-coordinator.json"),
                        tr(f"Fix {coord_antigravity.policy_path(desk)}", f"请修正 {coord_antigravity.policy_path(desk)}"))
                else:
                    idle_k = int(ctx.get("idle_compact_tokens") if ctx.get("idle_compact_tokens") is not None else 320_000) // 1000
                    work_k = int(ctx.get("working_compact_tokens") if ctx.get("working_compact_tokens") is not None else 380_000) // 1000
                    rot_k = int(ctx.get("hard_rotate_tokens") if ctx.get("hard_rotate_tokens") is not None else 440_000) // 1000
                    summary = tr(
                        f"backend={aa.get('backend', 'agy_acp')}, ctx={idle_k}k/{work_k}k/{rot_k}k",
                        f"分类器后端={aa.get('backend', 'agy_acp')}，上下文阈值={idle_k}k/{work_k}k/{rot_k}k",
                    )
                    row("Antigravity policy", "ok", summary,
                        tr("valid .hansa/antigravity-coordinator.json", "有效的 .hansa/antigravity-coordinator.json"))

    # Keep installation order stable for both people and agents.
    order = [
        "hansa PATH", "Python", "Git", "Node", "Claude Code", "Claude login",
        "srt", "tmux", "bubblewrap", "socat", "rg", "Sandbox",
        "Antigravity (agy)", "Antigravity ACP SDK", "Antigravity TUI", "Antigravity policy",
    ]
    rows.sort(key=lambda r: order.index(r["name"]))
    return {"ok": not any(r["state"] == "fails" for r in rows), "rows": rows}


def text(result, lang=None):
    zh = language(lang) == "zh"
    states = {"ok": "正常", "note": "提示", "fails": "失败", "skipped": "跳过"} if zh else {}
    lines = ["hansa doctor · 只读检查" if zh else "hansa doctor · read-only checks"]
    for row in result["rows"]:
        lines.append(f"[{states.get(row['state'], row['state'])}] {row['name']}: {row['found']}")
        lines.append(f"  {'需要' if zh else 'Need'}: {row['need']}")
        if row["fix"]:
            lines.append(f"  {'修复' if zh else 'Fix'}: {row['fix']}")
    return "\n".join(lines)
