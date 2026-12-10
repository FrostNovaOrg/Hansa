"""Check local Markdown links and Chinese translations without network requests."""
import ast
import html
import inspect
from itertools import zip_longest
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import textwrap
import unicodedata
import unittest
import unittest.mock
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parent.parent
INLINE_CODE = re.compile(r"(?<![\\`])(`+)(?!`)([\s\S]*?)(?<!`)\1(?!`)")
LINK_START = re.compile(r"(?<!!)\[(?:\\.|[^\]\\])*\]\(\s*")


def blank(text):
    """Hide syntax while preserving offsets and line numbers."""
    return re.sub(r"[^\n]", " ", text)


def fenced_blocks(text):
    """Yield (opening line, language, exact source) for backtick and tilde fences."""
    fence = None
    for number, line in enumerate(text.splitlines(keepends=True), 1):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence is not None:
            block.append(line)
            if (marker and marker[1][0] == fence[0] and
                    len(marker[1]) >= len(fence) and not marker[2].strip()):
                yield opening, language, "".join(block)
                fence = None
        elif marker:
            fence = marker[1]
            opening, block = number, [line]
            language = marker[2].strip().split()[0] if marker[2].strip() else ""
    if fence is not None:  # Markdown permits an unclosed fence extending to EOF.
        yield opening, language, "".join(block)


def without_fences(text):
    lines = text.splitlines(keepends=True)
    for opening, _, block in fenced_blocks(text):
        start = opening - 1
        end = start + len(block.splitlines(keepends=True))
        lines[start:end] = [blank(line) for line in lines[start:end]]
    return "".join(lines)


def links(text):
    """Yield (line, destination) for inline links, including balanced path parentheses."""
    visible = INLINE_CODE.sub(lambda match: blank(match[0]), without_fences(text))
    for match in LINK_START.finditer(visible):
        start = end = match.end()
        if visible[start:start + 1] == "<":
            end = visible.find(">", start + 1)
            if end == -1:
                continue
            destination = visible[start + 1:end]
            end += 1
        else:
            depth = 0
            while end < len(visible):
                char = visible[end]
                if char == "\\" and end + 1 < len(visible):
                    end += 2
                    continue
                if char == "(":
                    depth += 1
                elif char == ")":
                    if depth == 0:
                        break
                    depth -= 1
                elif char.isspace():
                    break
                end += 1
            destination = visible[start:end]
        # A destination may be followed by an optional Markdown link title.
        if re.match(r'''\s*(?:"[^"\n]*"|'[^'\n]*'|\([^\n]*?\))?\s*\)''', visible[end:]):
            destination = html.unescape(re.sub(r"\\([!\"#$%&'()*+,\-./:;<=>?@\[\]\\^_`{|}~])",
                                               r"\1", destination))
            yield visible.count("\n", 0, match.start()) + 1, destination


def headings(text):
    """Yield (line, level, title), ignoring fenced and inline code examples."""
    text = without_fences(text)
    visible = INLINE_CODE.sub(lambda match: blank(match[0]), text)
    lines = text.splitlines()
    visible_lines = visible.splitlines()
    for index, line in enumerate(lines):
        heading = (re.match(r"^ {0,3}#{1,6}(?:[ \t]+(.*?)|[ \t]*)$", line)
                   if re.match(r"^ {0,3}#{1,6}(?:[ \t]|$)", visible_lines[index]) else None)
        if heading:
            title = re.sub(r"[ \t]+#+[ \t]*$", "", heading[1] or "")
            level = len(line.lstrip().split()[0])
        elif (index + 1 < len(lines) and visible_lines[index].strip() and
              re.fullmatch(r" {0,3}(?:=+|-+)[ \t]*", visible_lines[index + 1])):
            title = line.strip()
            level = 1 if visible_lines[index + 1].lstrip().startswith("=") else 2
        else:
            continue
        yield index + 1, level, title


def heading_slugs(text):
    """Return GitHub-style heading slugs in document order."""
    used, slugs = set(), []
    for _, _, title in headings(text):
        # Render text relevant to a heading's slug: keep code/link labels, drop HTML.
        title = INLINE_CODE.sub(lambda match: match[2], title)
        title = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", title)
        title = html.unescape(re.sub(r"<[^>]*>", "", title)).strip().lower()
        base = "".join("-" if char.isspace() else char for char in title
                       if char in "_-" or char.isspace() or
                       unicodedata.category(char)[0] in "LMN")
        slug, suffix = base, 0
        while slug in used:
            suffix += 1
            slug = f"{base}-{suffix}"
        used.add(slug)
        slugs.append(slug)
    return slugs


def anchors(text):
    visible = INLINE_CODE.sub(lambda match: blank(match[0]), without_fences(text))
    found = set()
    for match in re.finditer(r'''<a\s+[^>]*\bname\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))[^>]*>''',
                             visible, re.IGNORECASE):
        found.add(html.unescape(next(value for value in match.groups() if value is not None)))
    found.update(heading_slugs(text))
    return found


def inline_code(text):
    """Yield inline code spans outside fenced code blocks."""
    for match in INLINE_CODE.finditer(without_fences(text)):
        yield match[2]


def translation_error(english, chinese):
    """Return the first structural drift; translated wording is reviewed by people."""
    for index, (expected, actual) in enumerate(zip_longest(headings(english), headings(chinese)), 1):
        if expected is None or actual is None or expected[1] != actual[1]:
            def describe(heading):
                if heading is None:
                    return "missing"
                line, level, title = heading
                return f"H{level} {title!r} (line {line})"
            return f"heading {index} differs: English {describe(expected)}; Chinese {describe(actual)}"

    english_blocks, chinese_blocks = list(fenced_blocks(english)), list(fenced_blocks(chinese))
    expected_blocks = [block for block in english_blocks if block[1] != "mermaid"]
    actual_blocks = [block for block in chinese_blocks if block[1] != "mermaid"]
    for index, (expected, actual) in enumerate(zip_longest(expected_blocks, actual_blocks), 1):
        if expected is None:
            return f"fenced code block {index} differs: absent in English; Chinese line {actual[0]}"
        if actual is None:
            return f"fenced code block {index} differs: English line {expected[0]}; missing in Chinese"
        if expected[2] != actual[2]:
            for line, (left, right) in enumerate(zip_longest(expected[2].splitlines(keepends=True),
                                                           actual[2].splitlines(keepends=True)), 1):
                if left != right:
                    return (f"fenced code block {index}, line {line} differs: "
                            f"English {left!r}; Chinese {right!r}")

    expected_mermaid = sum(block[1] == "mermaid" for block in english_blocks)
    actual_mermaid = sum(block[1] == "mermaid" for block in chinese_blocks)
    if expected_mermaid != actual_mermaid:
        return (f"mermaid block {min(expected_mermaid, actual_mermaid) + 1} differs: "
                f"English has {expected_mermaid}; Chinese has {actual_mermaid}")
    return None


def _normalize_link(destination):
    url = urlsplit(destination)
    if url.scheme or url.netloc:
        return destination
    fragment = unquote(url.fragment)
    return f"{url.path}#{fragment}" if fragment else url.path


def _readme_link_target(destination, self_slugs, doc_slugs):
    """Map a README.zh-CN.md link target to the README.md link target it corresponds to."""
    url = urlsplit(destination)
    if url.scheme or url.netloc:
        return destination
    path, fragment = url.path, unquote(url.fragment)
    if path == "README.md" and not fragment:
        return "README.zh-CN.md"
    if not path:
        return f"#{self_slugs.get(fragment, fragment)}" if fragment else ""
    if path.startswith("docs/zh-CN/"):
        en_path = "docs/" + path[len("docs/zh-CN/"):]
        if fragment:
            fragment = doc_slugs(en_path, path).get(fragment, fragment)
            return f"{en_path}#{fragment}"
        return en_path
    return f"{path}#{fragment}" if fragment else path


def readme_errors(english, chinese, root=None):
    """Return every drift of README.zh-CN.md from README.md: headings/fences, link targets and inline code."""
    errors = []
    structural = translation_error(english, chinese)
    if structural:
        errors.append(structural)

    self_slugs = dict(zip(heading_slugs(chinese), heading_slugs(english)))
    slug_cache = {}

    def doc_slugs(en_path, zh_path):
        if zh_path not in slug_cache:
            if root is not None and (root / en_path).is_file() and (root / zh_path).is_file():
                slug_cache[zh_path] = dict(zip(
                    heading_slugs((root / zh_path).read_text(encoding="utf-8")),
                    heading_slugs((root / en_path).read_text(encoding="utf-8")),
                ))
            else:
                slug_cache[zh_path] = {}
        return slug_cache[zh_path]

    english_links = list(dict.fromkeys(_normalize_link(dest) for _, dest in links(english)))
    chinese_links = {_readme_link_target(dest, self_slugs, doc_slugs) for _, dest in links(chinese)}
    for target in english_links:
        if target not in chinese_links:
            errors.append(f"missing link target {target!r}")

    english_code = list(dict.fromkeys(inline_code(english)))
    chinese_code = set(inline_code(chinese))
    for span in english_code:
        if span not in chinese_code:
            errors.append(f"missing inline code {span!r}")

    return errors


def check_translations(root):
    errors = []
    chinese_docs = root / "docs/zh-CN"
    for chinese in sorted(chinese_docs.rglob("*")):
        if not chinese.is_file():
            continue
        english = root / "docs" / chinese.relative_to(chinese_docs)
        if not english.is_file():
            error = f"missing English document {english.relative_to(root).as_posix()}"
        else:
            error = translation_error(english.read_text(encoding="utf-8"),
                                      chinese.read_text(encoding="utf-8"))
        if error:
            errors.append(f"{chinese.relative_to(root).as_posix()}: {error}")
    return errors


def check_links(root):
    """Return the count and all diagnostics for Git-tracked Markdown sources."""
    tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=root).decode("utf-8")
    paths = [Path(name) for name in tracked.split("\0") if name and
             Path(name).suffix.lower() in (".md", ".markdown") and
             not name.startswith(("tests/", "contrib/codex/tests/", "contrib/antigravity/tests/"))]
    errors, checked, cache = [], 0, {}
    for path in paths:
        source = root / path
        for line, destination in links(source.read_text(encoding="utf-8")):
            url = urlsplit(destination)
            if url.scheme or url.netloc or url.path.startswith("/"):
                continue
            checked += 1
            target = source.parent / unquote(url.path) if url.path else source
            reason = None
            if not target.exists():
                reason = "missing file or folder"
            elif (url.fragment and target.is_file() and
                  target.suffix.lower() in (".md", ".markdown")):
                if target not in cache:
                    cache[target] = anchors(target.read_text(encoding="utf-8"))
                if unquote(url.fragment) not in cache[target]:
                    reason = "missing anchor"
            if reason:
                errors.append(f"{path.as_posix()}:{line}: {destination!r}: {reason}")
    return checked, errors


class DocsTest(unittest.TestCase):
    def test_coordinator_guide_covers_account_handoff_and_inbox_retry(self):
        guide = (ROOT / "docs/antigravity-coordinator.md").read_text(encoding="utf-8")
        for term in ("/login", "/reconnect", "/handoff [last|<id>]", "--continue", "--resume",
                     "automatic local handoff", "fresh Principal approval", "front of the queue", "backoff"):
            with self.subTest(term=term):
                self.assertIn(term, guide)

    def test_coordinator_guide_covers_live_web_settings_and_resume(self):
        guide = (ROOT / "docs/antigravity-coordinator.md").read_text(encoding="utf-8")
        sync = guide.split("### Live web settings sync", 1)[1].split("\n### ", 1)[0]
        for term in ("same provider", "between turns", "`/model`", "`/effort`", "immediately",
                     "Switching providers", "Clearing effort", "provider's effort", "legacy model suffix",
                     "model stays the same", "next coordinator start", "effort `agy` reports", "sends no update",
                     "manual `/effort` choice", "`workers_may_not_read`", "flush its approval caches", "`desk_name`",
                     "TUI header"):
            with self.subTest(term=term):
                self.assertIn(term, sync)
        resume = guide.split("### Resume at startup", 1)[1].split("\n### ", 1)[0]
        for term in ("`hansa up`", "`--resume`", "`--continue`", "`settings.json`", "`--model`", "`--effort`",
                     "override", "`/resume`", "target session's own model and effort", "logs a notice"):
            with self.subTest(term=term):
                self.assertIn(term, resume)

    def test_coordinator_guide_describes_running_and_next_start_compaction_limits(self):
        guide = (ROOT / "docs/antigravity-coordinator.md").read_text(encoding="utf-8")
        sync = guide.split("### Live web settings sync", 1)[1].split("\n### ", 1)[0]
        compaction = next(line for line in sync.splitlines() if line.startswith("- **Compaction.**"))
        for term in ("`coordinator_compact`", "re-evaluate the idle timer", "loaded at startup", "`hansa status`",
                     "current snapshot for that process", "limits are unknown", "next start selects Antigravity",
                     "policy problem", "refuses to start"):
            with self.subTest(term=term):
                self.assertIn(term, compaction)

    def test_coordinator_guide_scopes_steer_and_queue_to_pi_tui_and_states_tab_expansion(self):
        guide = (ROOT / "docs/antigravity-coordinator.md").read_text(encoding="utf-8")
        lines = {line.split(" — ", 1)[0]: line for line in guide.splitlines() if line.startswith("- `/")}
        self.assertIn("(pi-tui only)", lines["- `/steer <text>` (pi-tui only)"])
        queue = next(line for key, line in lines.items() if key.startswith("- `/queue`"))
        self.assertIn("(pi-tui only)", queue)
        self.assertIn("does not offer the `/steer` or `/queue` commands", queue)
        # the plain CLI does queue prompts internally (tui.py); the guide must not say otherwise
        self.assertNotIn("no background queue", guide)
        steer = lines["- `/steer <text>` (pi-tui only)"]
        for term in ("leading spaces", "interior spaces", "blank lines", "trailing spaces or newlines",
                     "pasted literal tab", "four spaces", "keeps literal tabs", "Tab key runs completion"):
            with self.subTest(term=term):
                self.assertIn(term, steer)
        # only pasted tabs are expanded: the Tab key completes, it never types a tab
        self.assertNotIn("typed or pasted", guide)
        self.assertNotIn("first-line indentation, inner indentation", guide)  # the old, tab-blind promise
        alt_enter = next(line for line in guide.splitlines() if line.startswith("- **Send guidance from the editor.**"))
        for term in ("`Alt+Enter`", "untrimmed", "pasted literal tabs into spaces", "`/tmp/example`"):
            with self.subTest(term=term):
                self.assertIn(term, alt_enter)
        # /paste-image and /approve last stay documented for both frontends
        paste = lines["- `/paste-image`"]
        self.assertIn("The plain CLI prints the path", paste)
        self.assertIn("pi-tui inserts its path at the editor cursor", paste)
        approve = next(line for key, line in lines.items() if key.startswith("- `/approve <id>`"))
        self.assertIn("`/approve last`", approve)
        self.assertIn("Both forms work in pi-tui and in the plain CLI", approve)
        # what the pre-grant text may leave out or reshape is said, not promised away
        approval = next(line for key, line in lines.items() if key.startswith("- `/approval`"))
        for term in ("a note line under the arguments", "how many values were replaced", "how many characters they hid",
                     "shown re-serialised", "nested more than 12 levels deep are left out", "refuses to grant",
                     "`\\uXXXX` escapes", "challenge's own ID"):
            with self.subTest(term=term):
                self.assertIn(term, approval)
        for promise in ("every argument in full", "nothing is cut", "are removed"):
            with self.subTest(promise=promise):
                self.assertNotIn(promise, approval)
        self.assertIn("never a tool call ID", approve)
        self.assertIn("unless the text notes that nesting was cut", approve)

    def test_coordinator_guide_covers_concurrent_and_background_helpers(self):
        guide = (ROOT / "docs/antigravity-coordinator.md").read_text(encoding="utf-8")
        helpers = guide.split("### Concurrent and background helpers", 1)[1].split("\n### ", 1)[0]
        for term in ("`hansa_helper`", "concurrently", "same role", "`background=true`", "non-blocking",
                     "`run_id` immediately", "idle", "wakeup", "untrusted `[hansa]`", "session that launched",
                     "drops the result", "background by default", "`background=false`", "inline", "refused",
                     "180-second MCP tool timeout", "not raw `git`", "desk root", "`hansa diff`"):
            with self.subTest(term=term):
                self.assertIn(term, helpers)
        # the coordinator's runtime prompt says the same: background is the default, background=false the opt-in
        from hansa.coord_antigravity import antigravity_runtime_delta_prompt
        from hansa.desk import Desk

        prompt = antigravity_runtime_delta_prompt(Desk(ROOT))
        for term in ("background by default", "`background=false`", "inline", "no raw `git`", "desk root"):
            with self.subTest(prompt_term=term):
                self.assertIn(term, prompt)
        self.assertNotIn("Pass `background=true` to run", prompt)
        self.assertLess(len((ROOT / "docs/map/antigravity.md").read_bytes()), 6000)
        progress = next(line for line in guide.splitlines() if line.startswith("- **Live helper progress.**"))
        for term in ("pi-tui", "intermediate tool calls", "out of the main transcript", "one compact tool block",
                     "activity line", "while the coordinator is idle", "submit prompts", "`(bg)`"):
            with self.subTest(term=term):
                self.assertIn(term, progress)

    def test_coordinator_guide_and_map_describe_the_approval_floor_and_principal_grant(self):
        guide = (ROOT / "docs/antigravity-coordinator.md").read_text(encoding="utf-8")
        section = guide.split("#### Hard floor and challengeable denials", 1)[1].split("\n## ", 1)[0]
        for term in ("never create a challenge", "`always_ask_patterns`", "`/approve <id>`", "`CLAUDE.md`",
                     "`AGENTS.md`", "untrusted", "`settings.json`", "`antigravity-coordinator.json`", "`git push`",
                     "single quotes", "double quotes", "hansa/cli.py::permissions", "symbolic link", "hardlinked file",
                     "`worktrees/`", "shell commands", "in-place `sed`", "Ordinary read-only commands are not affected", "before every Tier-0 approval",
                     "Hansa's own MCP tools", "scout and reviewer reads", "trips lockdown", "`/autoreview unlock`",
                     "`';'`", "stands alone", "`--why`", "`--verify-note`", "`--` ends the options",
                     "`env -C DIR`", "`git branch -a`", "`grep '>' FILE`", "Inline interpreter code",
                     "hard-denied as a precaution", "checked before `always_ask_patterns`",
                     "the active conversation's tool output", "file-tool write to a symbolic link or to a hardlinked file",
                     "through a symlinked folder inside the desk or a lane repository",
                     "is not on the hard floor", "`allow_command_prefixes`", "`env -iC DIR`", "`pushd`", "`xargs`",
                     "`git branch --list --sort -committerdate`", "`hansa gaps -- mark ...`", "fail closed",
                     "after the matched command and subcommand"):
            with self.subTest(term=term):
                self.assertIn(term, section)
        # reads of an unprotected in-root link stay allowed: the guide must not say every linked target is refused
        self.assertNotIn("symlinked or hardlinked targets", section)
        self.assertNotIn("Every word after `--` is checked", section)
        self.assertNotIn("a write through any symbolic link is denied", section)
        # deployment: only the built-in publish/deploy commands are on the hard floor, not every deploy
        self.assertNotIn("publishing, and deploying are denied", section)
        for term in ("`git push` and the built-in publish/deploy commands", "`mvn deploy`", "`gradle publish`",
                     "`twine upload`", "`gem`/`docker`/`podman push`", "Other deploy tools go to review"):
            with self.subTest(term=term):
                self.assertIn(term, section)
        self.assertIn("Reading an unprotected symbolic link", section)
        # a hardlinked file is protected for reading too, and a path counts where the system opens it
        self.assertNotIn("Reading an unprotected link or hardlink", section)
        for term in ("`link/../file`", "written in other letter case", "more than one link counts as protected",
                     "any command that names it", "Files on a read-only volume are not counted"):
            with self.subTest(term=term):
                self.assertIn(term, section)
        approve = next(line for line in guide.splitlines() if line.startswith("- `/approve <id>`"))
        for term in ("`principal_approve`", "never cached", "without another classifier review"):
            with self.subTest(term=term):
                self.assertIn(term, approve)
        mapped = (ROOT / "docs/map/antigravity.md").read_text(encoding="utf-8")
        for term in ("Tier0Verdict.challengeable", "hard floor", "_principal_grant_approval"):
            with self.subTest(term=term):
                self.assertIn(term, mapped)

    def test_coordinator_guide_describes_the_daily_review_budget(self):
        guide = (ROOT / "docs/antigravity-coordinator.md").read_text(encoding="utf-8")
        budget = next((line for line in guide.splitlines() if line.startswith("- **Daily review budget")), "")
        for term in ("`auto_approve.max_usd_per_day`", "`0` means no limit", "`auto_approve.enabled` to `false`", "`agy_acp`",
                     "not in Hansa's cost totals", "estimated stop threshold", "may cross it", "survives a restart",
                     "`.hansa/auto-review-spend.json`", "`0600`", "local date", "new local day starts from 0",
                     "cautious estimate", "without a verdict", "malformed", "names the file"):
            with self.subTest(term=term):
                self.assertIn(term, budget)

    def test_workers_sandbox_help_explains_the_session_checklist_on_2_1_329(self):
        from hansa.cli import topic_text
        topic = topic_text("workers-sandbox")
        paragraph = next((p for p in topic.split("\n\n") if "keep their checklist with `TodoWrite`" in p), "")
        for word in ("2.1.329", "TaskCreate", "TaskGet", "TaskList", "TaskUpdate", "CLAUDE_CODE_TASK_LIST_ID",
                     "CLAUDE_CODE_ENABLE_TASKS=0", "another\nsession"):
            with self.subTest(word=word):
                self.assertIn(word, paragraph)

    def test_alerts_help_describes_command_visibility(self):
        from hansa.cli import topic_text
        text = " ".join(topic_text("alerts").split())
        summary = text.split("The Alerts summary", 1)[1].split("The `coordinator` alert", 1)[0]
        for words in ("command's value is withheld", "this summary", "settings history",
                      "`hansa explain history`", "page's History view", "changed (values withheld)",
                      "principal can view and edit", "Settings, Alerts"):
            with self.subTest(words=words):
                self.assertIn(words, summary)

    def test_settings_changes_docs_describe_alert_values(self):
        from hansa.cli import topic_text
        texts = ((topic_text("settings-changes"),
                  ("without storing either value", "older records")),
                 ((ROOT / "docs/zh-CN/concepts.md").read_text(encoding="utf-8"),
                  ("不保存旧值或新值", "旧记录")))
        for text, words in texts:
            paragraph = next((p for p in text.split("\n\n") if "`alert.command`" in p), "")
            for word in ("`alert.command`", "`alert`", "changed (values withheld)", *words):
                with self.subTest(language=words, word=word):
                    self.assertIn(word, paragraph)

    def test_release_range_docs_qualify_single_remote_rule_and_order_example(self):
        text = " ".join((ROOT / "docs/releases.md").read_text(encoding="utf-8").split())
        with self.subTest(rule="single remote"):
            rule = text.split("commits that go out (", 1)[1].split(") and the files", 1)[0]
            self.assertIn("one remote or none", rule)
            self.assertLess(rule.index("one remote or none"), rule.index("on no remote-tracking branch"))
        with self.subTest(rule="remote order"):
            example = re.search(r"for example, `([^`]+)`", text)[1]
            self.assertRegex(example, r"0 not on remote mirror,\s*3 not on remote public")

    def test_concepts_close_includes_finished_failed_and_blocked_tasks_and_verifications(self):
        for name, words in (("concepts.md", ("finished, failed or blocked", "task or verification", "without merging",
                                             "once its to-do is closed")),
                            ("zh-CN/concepts.md", ("已完成、失败或已拦下", "任务或核验", "不合并", "待办关闭后"))):
            with self.subTest(name=name):
                text = (ROOT / "docs" / name).read_text(encoding="utf-8")
                row = next(line for line in text.splitlines() if "`hansa close ID`" in line)
                for word in words:
                    self.assertIn(word, row)

    def test_chinese_docs_match_english(self):
        errors = check_translations(ROOT)
        self.assertFalse(errors, "Chinese documentation drift:\n" + "\n".join(errors))

    def test_chinese_readme_matches_english(self):
        errors = readme_errors(
            (ROOT / "README.md").read_text(encoding="utf-8"),
            (ROOT / "README.zh-CN.md").read_text(encoding="utf-8"),
            root=ROOT,
        )
        self.assertFalse(errors, "README.zh-CN.md drift:\n" + "\n".join(errors))

    def test_readme_checker_detects_drift(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "docs/zh-CN").mkdir(parents=True)
            (root / "docs/guide.md").write_text("# Guide\n## First step\n", encoding="utf-8")
            (root / "docs/zh-CN/guide.md").write_text("# 指南\n## 第一步\n", encoding="utf-8")
            english = (
                "# Hansa\n"
                "[简体中文](README.zh-CN.md)\n"
                "## Quick start\n"
                "See [`hansa doctor`](#quick-start), [Guide](docs/guide.md), "
                "[Step](docs/guide.md#first-step) and [Antigravity](docs/antigravity.md).\n"
                "Use `agy` and `hansa serve --host outside:ADDRESS`.\n"
                "```sh\nhansa init ~/shop/desk\n```\n"
                "```mermaid\nflowchart LR\nA[\"You\"] --> B[\"Done\"]\n```\n"
            )
            chinese = (
                "# Hansa\n"
                "[English](README.md)\n"
                "## 快速开始\n"
                "已有中文版：[指南](docs/zh-CN/guide.md)、[额外](docs/zh-CN/extra.md)，可用 `extra-cmd`。\n"
                "见 [`hansa doctor`](#快速开始)、[步骤](docs/zh-CN/guide.md#第一步) 和 "
                "[Antigravity（英文）](docs/antigravity.md)。\n"
                "使用 `agy` 和 `hansa serve --host outside:ADDRESS`。\n"
                "```sh\nhansa init ~/shop/desk\n```\n"
                "```mermaid\nflowchart LR\nA[\"你\"] --> B[\"完成\"]\n```\n"
            )
            self.assertEqual(readme_errors(english, chinese, root=root), [])

            cases = [
                (chinese.replace("## 快速开始\n", ""), ("heading 2", "Quick start")),
                (chinese.replace("hansa init ~/shop/desk", "hansa doctor"), ("fenced code block 1", "hansa doctor")),
                (chinese.replace("[Antigravity（英文）](docs/antigravity.md)", "Antigravity"),
                 ("missing link target", "docs/antigravity.md")),
                (chinese.replace("docs/zh-CN/guide.md#第一步", "docs/zh-CN/guide.md"),
                 ("missing link target", "docs/guide.md#first-step")),
                (chinese.replace("`hansa serve --host outside:ADDRESS`", "`hansa serve --host`"),
                 ("missing inline code", "hansa serve --host outside:ADDRESS")),
                (chinese.replace("`agy`", "agy"), ("missing inline code", "agy")),
            ]
            for changed, words in cases:
                with self.subTest(words=words):
                    errors = readme_errors(english, changed, root=root)
                    self.assertTrue(errors)
                    joined = "\n".join(errors)
                    for word in words:
                        self.assertIn(word, joined)

    def test_translation_checker_detects_drift(self):
        english = ("# Guide\n## Install\n### Run\n"
                   "````sh\n# A code comment\n```\nhansa doctor\n````\n"
                   "~~~text\noutput /some/path\n~~~\n"
                   "```mermaid\ngraph LR\nA[Start] --> B[End]\n```\n")
        chinese = english.replace("# Guide", "# 指南").replace("## Install", "## 安装")
        chinese = chinese.replace("### Run", "### 运行").replace("[Start]", "[开始]")
        self.assertIsNone(translation_error(english, chinese))
        # Setext headings count at the same levels as ATX headings.
        self.assertIsNone(translation_error("# Guide\n## Install\n", "指南\n====\n安装\n----\n"))
        # Multiline inline-code examples cannot introduce a heading.
        self.assertIsNone(translation_error("# Guide\n", "# 指南\n`example\n## hidden\n`\n"))
        cases = [
            (chinese.replace("## 安装\n", ""), ("heading 2", "H2", "H3")),
            (chinese.replace("## 安装\n### 运行", "### 运行\n## 安装"), ("heading 2", "H2", "H3")),
            (chinese + "## 多余\n", ("heading 4", "missing", "多余")),
            (chinese.replace("hansa doctor", "hansa status"), ("fenced code block 1", "line 4", "hansa status")),
            (chinese.replace("output /some/path", "输出 /some/path"), ("fenced code block 2", "输出")),
            (chinese.replace("~~~text", "~~~sh"), ("fenced code block 2", "line 1")),
            (chinese.replace("~~~text\noutput /some/path\n~~~\n", ""), ("fenced code block 2", "missing")),
            (chinese + "```sh\nextra\n```\n", ("fenced code block 3", "absent in English")),
            (chinese.replace("```mermaid\ngraph LR\nA[开始] --> B[End]\n```\n", ""), ("mermaid block 1", "English has 1", "Chinese has 0")),
            (chinese + "~~~mermaid\ngraph LR\n~~~\n", ("mermaid block 2", "English has 1", "Chinese has 2")),
        ]
        for changed, words in cases:
            with self.subTest(words=words):
                error = translation_error(english, changed)
                self.assertIsNotNone(error)
                for word in words:
                    self.assertIn(word, error)
        # Fences with no language, an indented fence, and a fence ending at EOF.
        self.assertIsNone(translation_error("  ~~~\nvalue\n", "  ~~~\nvalue\n"))
        self.assertIn("fenced code block 1", translation_error("```\na\n```\n", "```\nb\n```\n"))
        # Neither a language change nor an unmatched delimiter may hide drift.
        self.assertIn("fenced code block 1", translation_error("```sh\na\n```\n", "```mermaid\na\n```\n"))
        self.assertIn("fenced code block 1", translation_error("~~~\na\n~~~\n", "~~~\na\n~~\n"))

    def test_translation_checker_detects_drift_in_unclosed_fence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "docs/zh-CN").mkdir(parents=True)
            (root / "docs/guide.md").write_text(
                "# Guide\n```sh\nhansa doctor", encoding="utf-8")
            (root / "docs/zh-CN/guide.md").write_text(
                "# 指南\n```sh\nhansa status", encoding="utf-8")
            errors = check_translations(root)
            self.assertEqual(len(errors), 1, errors)
            for word in ("docs/zh-CN/guide.md", "fenced code block 1", "line 2",
                         "hansa doctor", "hansa status"):
                self.assertIn(word, errors[0])

    def test_translation_checker_names_files_and_requires_english(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "docs/zh-CN/nested").mkdir(parents=True)
            (root / "docs/nested").mkdir()
            (root / "docs/zh-CN/missing.md").write_text("# 缺失\n", encoding="utf-8")
            (root / "docs/nested/guide.md").write_text("# Guide\n## Install\n", encoding="utf-8")
            (root / "docs/zh-CN/nested/guide.md").write_text("# 指南\n", encoding="utf-8")
            errors = check_translations(root)
            self.assertEqual(len(errors), 2, errors)
            self.assertIn("docs/zh-CN/missing.md: missing English document docs/missing.md", errors[0])
            self.assertIn("docs/zh-CN/nested/guide.md: heading 2", errors[1])
            self.assertIn("missing", errors[1])

    def test_repository_links(self):
        checked, errors = check_links(ROOT)
        self.assertFalse(errors, "Broken Markdown links:\n" + "\n".join(errors))
        print(f"Checked {checked} relative Markdown links.", flush=True)

    def test_link_checker_ignores_broken_link_in_unclosed_fence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "README.md").write_text(
                "# Guide\n```md\n[example](missing.md)", encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            checked, errors = check_links(root)
            self.assertFalse(errors, errors)
            self.assertEqual(checked, 0)

    def test_checker_detects_broken_links(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "guide").mkdir()
            (root / "tests").mkdir()
            (root / "contrib/codex/tests").mkdir(parents=True)
            (root / "guide/page.md").write_text(
                "# Repeat!   \n## Repeat!\n## Repeat!\n## Repeat-1\n"
                "## 快速开始\n## `Code` & *words*?\n"
                '<a name="custom"></a>\n'
                "Underlined heading\n==================\n"
                "```md\n## Hidden\n```\n"
                '`<a name="fake"></a>`\n'
                '`multi-line code\n## Also hidden\n`\n', encoding="utf-8")
            (root / "guide/data (v1).txt").write_text("data", encoding="utf-8")
            (root / "README.md").write_text(
                "# Home\n"
                "[missing](guide/missing.md)\n"
                "[moved](guide/page.md#gone)\n"
                "[file](guide/page.md) [folder](guide/) [self](#home)\n"
                "[one](guide/page.md#repeat) [two](guide/page.md#repeat-1)\n"
                "[three](guide/page.md#repeat-2) [collision](guide/page.md#repeat-1-1)\n"
                "[Chinese](guide/page.md#快速开始)\n"
                "[encoded](guide/page.md#%E5%BF%AB%E9%80%9F%E5%BC%80%E5%A7%8B)\n"
                "[code heading](guide/page.md#code--words)\n"
                "[explicit](guide/page.md#custom) [setext](guide/page.md#underlined-heading)\n"
                '[title](guide/page.md "A title") [angle](<guide/data (v1).txt>)\n'
                "[parentheses](guide/data%20(v1).txt)\n"
                "[web](https://example.invalid) [http](http://example.invalid)\n"
                "[email](mailto:nobody@example.invalid)\n"
                "`[inline](missing)` ``[inline ` tick](missing)``\n"
                "````md\n[example](missing)\n```\n[still code](missing)\n````\n"
                "~~~md\n[example](missing)\n~~~\n", encoding="utf-8")
            for name in ("tests/fixture.md", "contrib/codex/tests/fixture.md"):
                (root / name).write_text("[excluded](missing)\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            (root / "untracked.md").write_text("[untracked](missing)\n", encoding="utf-8")
            checked, errors = check_links(root)
            self.assertEqual(checked, 17)
            self.assertEqual(len(errors), 2, errors)
            self.assertIn("README.md:2:", errors[0])
            self.assertIn("guide/missing.md", errors[0])
            self.assertIn("missing file", errors[0])
            self.assertIn("README.md:3:", errors[1])
            self.assertIn("guide/page.md#gone", errors[1])
            self.assertIn("missing anchor", errors[1])
            page_anchors = anchors((root / "guide/page.md").read_text(encoding="utf-8"))
            for hidden in ("hidden", "also-hidden", "fake"):
                self.assertNotIn(hidden, page_anchors)


def doc_section(name, heading):
    """docs/NAME's section under the heading `heading` (any level), to the next heading of its level or above."""
    lines = (ROOT / "docs" / name).read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if re.fullmatch(rf"(#+) {re.escape(heading)}", line))
    level = len(lines[start]) - len(lines[start].lstrip("#"))
    end = next((i for i in range(start + 1, len(lines))
                if re.match(rf"#{{1,{level}}} ", lines[i])), len(lines))
    return "\n".join(lines[start + 1:end])


def table_names(text):
    """The `name` in the first cell of each row of each Markdown table in text, one list per table."""
    tables, rows = [], None
    for line in text.splitlines() + [""]:
        if line.startswith("|"):
            rows = [] if rows is None else rows
            m = re.match(r"\| `([a-z_]+)` \|", line)
            if m:
                rows.append(m[1])
        elif rows is not None:
            tables.append(rows)
            rows = None
    return tables


def _js_string_end(src, i):
    """The index after the JavaScript string literal that starts at i, template substitutions included."""
    quote, i = src[i], i + 1
    while src[i] != quote:
        if src[i] == "\\":
            i += 2
        elif quote == "`" and src.startswith("${", i):
            i = _js_block_end(src, i + 2)
        else:
            i += 1
    return i + 1


def _js_block_end(src, i):
    """The index after the bracket that closes the code starting at i."""
    depth = 0
    while True:
        c = src[i]
        if c in "\"'`":
            i = _js_string_end(src, i)
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                return i + 1
            depth -= 1
        i += 1


def page_tables(name):
    """The keys of every `name:{...}` object literal in hansa/ui.html, in order, one list per literal (one per
    language)."""
    src = (ROOT / "hansa" / "ui.html").read_text(encoding="utf-8")
    tables = []
    for start in re.finditer(rf"\b{name}:\{{", src):
        keys, i, depth, at_key = [], start.end(), 0, True
        while True:
            c = src[i]
            if c in "\"'`":
                i, at_key = _js_string_end(src, i), False
                continue
            if depth == 0 and at_key and not c.isspace():
                key = re.compile(r"(\w+)\s*:").match(src, i)
                if key:
                    keys.append(key[1])
                    i, at_key = key.end(), False
                    continue
            if c in "([{":
                depth += 1
            elif c in ")]}":
                if depth == 0:
                    break
                depth -= 1
            elif c == "," and depth == 0:
                at_key = True
                i += 1
                continue
            if not c.isspace():
                at_key = False
            i += 1
        tables.append(keys)
    return tables


def possible_values(expr, names=None, keys=None):
    """The strings expr can be, read from its source: a constant, either side of `a if c else b`, each side of `or`,
    the values (and default) of a literal dict's .get, what a name is assigned (names: {name: [expressions]}), and a
    subscript X["k"] as what the dict literals in keys ({"k": [expressions]}) hold. Anything else fails, so a new
    way of making a value is followed here by hand, not missed."""
    names, keys = names or {}, keys or {}
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return {expr.value}
    if isinstance(expr, ast.IfExp):
        return possible_values(expr.body, names, keys) | possible_values(expr.orelse, names, keys)
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or):
        return set().union(*(possible_values(x, names, keys) for x in expr.values))
    if (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "get"
            and isinstance(expr.func.value, ast.Dict)):
        return set().union(*(possible_values(x, names, keys) for x in [*expr.func.value.values, *expr.args[1:]]))
    if isinstance(expr, ast.Name) and expr.id in names:
        return set().union(*(possible_values(x, names, keys) for x in names[expr.id]))
    if (isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Constant)
            and expr.slice.value in keys):
        return set().union(*(possible_values(x, names, keys) for x in keys[expr.slice.value]))
    raise AssertionError(f"cannot tell what values {ast.unparse(expr)!r} has (line {expr.lineno}): follow it in "
                         "possible_values")


def function(tree, name):
    return next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)


def rest_values_written(source, names=None):
    """Read rest kinds and hows from helper calls and direct writes, using the field builder for omitted hows."""
    from hansa.rests import rest_fields

    tree = ast.parse(source)
    written = {"rest_how": set(), "rest_kind": set()}
    # Scan direct writes outside the field builders. Blank values clear a saved rest.
    for statement in tree.body:
        if isinstance(statement, ast.FunctionDef) and statement.name in ("rest_fields", "ended_fields"):
            continue
        for n in ast.walk(statement):
            if isinstance(n, ast.keyword) and n.arg in written:
                written[n.arg].update(x.value for x in ast.walk(n.value)
                                      if isinstance(x, ast.Constant) and x.value != "")
    # The wrapper's call to rest_fields forwards its arguments from the starts counted here.
    tree.body = [n for n in tree.body if not isinstance(n, ast.FunctionDef) or n.name != "start_rest"]
    positions = {"start_rest": 2, "rest_fields": 0}
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call) or not isinstance(n.func, (ast.Name, ast.Attribute)):
            continue
        called = n.func.id if isinstance(n.func, ast.Name) else n.func.attr
        if called not in positions:
            continue
        keywords = {k.arg: k.value for k in n.keywords}
        kind = keywords["kind"] if "kind" in keywords else n.args[positions[called]]
        kinds = possible_values(kind, names)
        how = keywords.get("how", ast.Constant(None))
        written["rest_kind"].update(kinds)
        if isinstance(how, ast.Constant) and how.value is None:
            written["rest_how"].update(rest_fields(k, "")["rest_how"] for k in kinds)
        else:
            written["rest_how"].update(possible_values(how, names))
    return written


def waiting_codes_given(source):
    """{"result": codes, "reason": codes}: every code hansa/run_providers.py's waiting_detail (given its source) can pass to
    its result (waiting_code) and to its reason (the lanes' and providers' reasons). A code can come from a name
    assigned in waiting_detail (the provider code map) or from a dict that waiting_looks builds (the resource
    codes, resource["code"])."""
    tree = ast.parse(source)
    detail, looks = function(tree, "waiting_detail"), function(tree, "waiting_looks")
    names, keys = {}, {}
    for n in ast.walk(detail):
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            names.setdefault(n.targets[0].id, []).append(n.value)
    for n in ast.walk(looks):
        if isinstance(n, ast.Dict):
            for k, v in zip(n.keys, n.values):
                if isinstance(k, ast.Constant):
                    keys.setdefault(k.value, []).append(v)
    given = {"result": set(), "reason": set()}
    for n in ast.walk(detail):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in given:
            given[n.func.id] |= possible_values(n.args[0], names, keys)
    return given


def release_states_written(source):
    """Every state hansa/release.py (given its source) writes into a release request: a dict literal's "state"
    (a request record, or the fields a change sets), a .update(state=...) and an x["state"] = .... Left out by
    name, as they are no request's state: a watch run's own state (the dict under "watch_run", and the fields given
    to _watch_change, which go there), and stop_release's replies to the command line (its returns, as
    watch_stopping and stopping), which nothing records."""
    tree = ast.parse(source)
    skipped = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Dict):
            for k, v in zip(n.keys, n.values):
                if isinstance(k, ast.Constant) and k.value == "watch_run":
                    skipped |= {id(x) for x in ast.walk(v)}
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_watch_change":
            skipped |= {id(x) for arg in n.args for x in ast.walk(arg)}
    for n in ast.walk(function(tree, "stop_release")):
        if isinstance(n, ast.Return) and n.value is not None:
            skipped |= {id(x) for x in ast.walk(n.value)}
    written = set()
    for n in ast.walk(tree):
        if id(n) in skipped:
            continue
        if isinstance(n, ast.Dict):
            written.update(*(possible_values(v) for k, v in zip(n.keys, n.values)
                             if isinstance(k, ast.Constant) and k.value == "state"))
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "update":
            written.update(*(possible_values(k.value) for k in n.keywords if k.arg == "state"))
        elif isinstance(n, ast.Assign):
            written.update(*(possible_values(n.value) for x in n.targets if isinstance(x, ast.Subscript)
                             and isinstance(x.slice, ast.Constant) and x.slice.value == "state"))
    return written


def goal_counts_given(source):
    """Every count hansa/goals.py's summaries (given its source) gives a goal: the keys of the dict under "counts",
    those of a dict spread into it (a count given only when it is not 0), and the names its .update adds."""
    given = set()
    for n in ast.walk(function(ast.parse(source), "summaries")):
        if isinstance(n, ast.Dict):
            for k, v in zip(n.keys, n.values):
                if isinstance(k, ast.Constant) and k.value == "counts":
                    given |= {x.value for d in ast.walk(v) if isinstance(d, ast.Dict)
                              for x in d.keys if isinstance(x, ast.Constant)}
        elif (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "update"
              and isinstance(n.func.value, ast.Subscript) and isinstance(n.func.value.slice, ast.Constant)
              and n.func.value.slice.value == "counts"):
            given |= {k.arg for k in n.keywords}
    return given


def verdict_copies(source, verdicts):
    """The lines where source writes out two or more of the verdicts by hand: in a tuple, list or set literal,
    among a dict literal's keys, or in a string as verdict lines (VERDICT: x) or a pattern's alternatives (x|y).
    The assignment to VERDICTS itself is the one place they are written."""
    tree = ast.parse(source)
    own = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Assign)
           and any(isinstance(x, ast.Name) and x.id == "VERDICTS" for x in n.targets)}
    lines = []
    for n in ast.walk(tree):
        if id(n) in own:
            continue
        if isinstance(n, (ast.Tuple, ast.List, ast.Set)):
            named = {x.value for x in n.elts if isinstance(x, ast.Constant)} & set(verdicts)
        elif isinstance(n, ast.Dict):
            named = {x.value for x in n.keys if isinstance(x, ast.Constant)} & set(verdicts)
        elif isinstance(n, ast.Constant) and isinstance(n.value, str):
            named = {v for v in verdicts if f"VERDICT: {v}\n" in n.value
                     or re.search(rf"[(|]{re.escape(v)}[|)]", n.value)}
        else:
            continue
        if len(named) >= 2:
            lines.append(n.lineno)
    return lines


class VocabularyTest(unittest.TestCase):
    """Fixed lists of names hansa produces, tied to the docs that list them, the page's tables for them and other
    copies in the code, as docs/tasks.md's task states are to views.STATES. Only the names are tied, never the wording
    around them."""

    def test_page_table_reader_finds_the_top_level_keys_only(self):
        with unittest.mock.patch.object(Path, "read_text", return_value=(
                'const T = ZH ? {probe:{a:v => `x ${v.b ? {c:1}.c : "}"}`, "d:e":1, f:(g, h) => g ? h : "i,j:",\n'
                "  k:'}', l:{m:2}}} : {probe:{n:1}};")):
            self.assertEqual(page_tables("probe"), [["a", "f", "k", "l"], ["n"]])

    def test_task_states_on_the_page_are_the_states_a_task_gets(self):
        from hansa.states import STATES
        tables = page_tables("taskStates")
        self.assertEqual(len(tables), 2)
        for language, keys in zip(("zh-CN", "en"), tables):
            with self.subTest(language=language):
                self.assertEqual(sorted(keys), sorted(STATES))

    def test_waiting_codes_in_docs_and_page_are_what_waiting_detail_gives(self):
        from hansa import run
        lists = [run.WAITING_CODES, run.WAITING_LANE_CODES, run.WAITING_PROVIDER_CODES]
        everything = [code for codes in lists for code in codes]
        self.assertEqual(len(everything), len(set(everything)), "a code is in two lists")
        given = waiting_codes_given((ROOT / "hansa" / "run_providers.py").read_text(encoding="utf-8"))
        self.assertLessEqual(given["result"], set(run.WAITING_CODES), "waiting codes missing from WAITING_CODES")
        self.assertLessEqual(given["reason"], set(run.WAITING_LANE_CODES + run.WAITING_PROVIDER_CODES),
                             "reasons missing from WAITING_LANE_CODES and WAITING_PROVIDER_CODES")
        self.assertEqual(given["result"], set(run.WAITING_CODES), "a listed code waiting_detail never gives")
        self.assertEqual(given["reason"], set(run.WAITING_LANE_CODES + run.WAITING_PROVIDER_CODES),
                         "a listed reason waiting_detail never gives")
        self.assertEqual(table_names(doc_section("desk.md", "Why a queued task waits")), [list(x) for x in lists])
        tables = page_tables("waitReasons")
        self.assertEqual(len(tables), 2)  # Chinese, then English
        for language, keys in zip(("zh-CN", "en"), tables):
            with self.subTest(language=language):
                self.assertEqual(sorted(keys), sorted(everything))

    def test_release_states_in_docs_and_page_are_the_states_a_release_gets(self):
        from hansa import release
        self.assertEqual(release.STATES[:len(release.OPEN)], release.OPEN)
        written = release_states_written((ROOT / "hansa" / "release.py").read_text(encoding="utf-8"))
        self.assertLessEqual(written, set(release.STATES), "states hansa/release.py writes that STATES lacks")
        self.assertEqual(written, set(release.STATES), "a listed state nothing writes")
        self.assertEqual(table_names(doc_section("releases.md", "A request's states")), [list(release.STATES)])
        tables = page_tables("goalReleaseStates")
        self.assertEqual(len(tables), 2)
        for language, keys in zip(("zh-CN", "en"), tables):
            with self.subTest(language=language):
                self.assertEqual(keys, list(release.STATES))

    def mutated(self, path, *changes):
        """hansa/PATH's source with each (old, new) made once; old must be there exactly once."""
        source = (ROOT / "hansa" / path).read_text(encoding="utf-8")
        for old, new in changes:
            self.assertEqual(source.count(old), 1, old)
            source = source.replace(old, new)
        return source

    def test_the_waiting_code_scan_finds_a_made_up_code_in_each_place_codes_come_from(self):
        for change, where in (
                (('result("paused", ', 'result("made_up", '), "result"),
                (('result("slot", "waiting for a free slot")', 'result("made_up", "waiting for a free slot")'),
                 "result"),
                (('resource = {"code": "memory", ', 'resource = {"code": "made_up", '), "result"),  # waiting_looks
                (('why.append(reason("busy", ', 'why.append(reason("made_up", '), "reason"),
                (('"no key": "no_key"', '"no key": "made_up"'), "reason"),  # the provider code map
                (('else "unknown"))', 'else "made_up"))'), "reason")):
            with self.subTest(change=change[1]):
                given = waiting_codes_given(self.mutated("run_providers.py", change))
                self.assertIn("made_up", given[where])
        with self.assertRaisesRegex(AssertionError, re.escape("made_up_code()")):
            waiting_codes_given(self.mutated("run_providers.py", ('result("paused", ', 'result(made_up_code(), ')))

    def test_the_release_state_scan_finds_a_made_up_state_and_leaves_out_watches_and_replies(self):
        for change in (('{"state": "refused", ', '{"state": "made_up", '),
                       ('x.update(state="void", ', 'x.update(state="made_up", '),
                       ('"state": "forbidden" if hits else', '"state": "made_up" if hits else'),
                       ('"done" if ok else "failed", "exit"', '"done" if ok else "made_up", "exit"')):
            with self.subTest(change=change[1]):
                self.assertIn("made_up", release_states_written(self.mutated("release.py", change)))
        for change in (('{"watch_run": {"state": "starting", ', '{"watch_run": {"state": "made_up", '),
                       ('_watch_change(desk, rid, {"state": "running", ', '_watch_change(desk, rid, {"state": "made_up", '),
                       ('"state": "watch_stopping"', '"state": "made_up"')):
            with self.subTest(change=change[1]):
                self.assertNotIn("made_up", release_states_written(self.mutated("release.py", change)))

    def test_rest_kinds_in_docs_and_page_are_the_ones_providers_rest_for(self):
        from hansa import rests, run
        self.assertEqual(rests.REST_KINDS[:len(rests.REST_HOWS)], rests.REST_HOWS)
        returned = [n.value for n in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(run.unusable_reason))))
                    if isinstance(n, ast.Return) and isinstance(n.value, ast.Tuple)]
        unusable = set().union(*(possible_values(x.elts[0]) for x in returned)) - {"", "quota"}
        self.assertIn("login", unusable)
        # rest_provider handles model, credit and quota separately, so the forwarded kind is a credential rest.
        names = {"kind": [ast.Constant(kind) for kind in sorted(unusable - {"model", "credit"})]}
        written = {"rest_how": set(), "rest_kind": set()}
        for path in sorted((ROOT / "hansa").glob("*.py")):
            values = rest_values_written(path.read_text(encoding="utf-8"), names if path.name == "run_providers.py" else None)
            for field in written:
                written[field].update(values[field])
        self.assertEqual(written["rest_how"], {"", *rests.REST_HOWS})
        self.assertEqual(written["rest_kind"] | unusable, set(rests.REST_KINDS))
        mutated = self.mutated("run_providers.py", ('start_rest(desk, name, "model",', 'start_rest(desk, name, "made_up",'))
        self.assertIn("made_up", rest_values_written(mutated, names)["rest_kind"])
        mutated = self.mutated("run_providers.py", ('end_rest(desk, name, model=True, quota_checked=checked_rest,',
                                         'end_rest(desk, name, model=True, rest_kind="made_up", '
                                         'rest_how="made_up_how", quota_checked=checked_rest,'))
        values = rest_values_written(mutated, names)
        self.assertIn("made_up", values["rest_kind"])
        self.assertIn("made_up_how", values["rest_how"])
        how = re.search(r"`how`\s+\(([^)]*)\)", doc_section("desk.md", "Why a queued task waits"))
        self.assertEqual(re.findall(r"`([a-z_]+)`", how[1]), list(rests.REST_HOWS))
        page = (ROOT / "hansa" / "ui.html").read_text(encoding="utf-8")
        compared = set(re.findall(r"\bhow === \"([a-z_]*)\"", page))
        self.assertTrue(compared)
        self.assertLessEqual(compared, set(rests.REST_HOWS))


    def test_alert_kinds_in_docs_are_the_kinds_and_urgent_kinds_alerts_have(self):
        from hansa import alert
        self.assertLessEqual(set(alert.URGENT), set(alert.KINDS))
        runs = doc_section("releases.md", "How the alert command runs, and the text it gets")
        kinds = re.search(r"`HANSA_ALERT_KIND` \(([^)]*)\)", runs)
        self.assertEqual(sorted(re.findall(r"`([a-z_]+)`", kinds[1])), sorted(alert.KINDS))
        levels = doc_section("releases.md", "Alert levels, and what each service does with them")
        urgent = re.search(r"^\| `urgent` \| (.*) \|$", levels, re.M)
        self.assertEqual(sorted(re.findall(r"`([a-z_]+)`", urgent[1])), sorted(alert.URGENT))

    def test_ended_states_in_docs_are_the_ones_the_daily_trim_takes(self):
        from hansa import disk, views
        self.assertLessEqual(set(disk.ENDED), set(views.STATES))
        ended = re.search(r"tasks ended \(([^)]*)\)", doc_section("desk.md", "Where a desk's files grow"))
        self.assertEqual(sorted(re.split(r",\s*", ended[1])), sorted(disk.ENDED))

    def test_goal_counts_on_the_page_are_the_counts_a_goal_gets(self):
        given = goal_counts_given((ROOT / "hansa" / "goals.py").read_text(encoding="utf-8"))
        self.assertIn("blocked", given)  # given only when not 0: the page shows 0 for a count it is not given
        tables = page_tables("goalCounts")
        self.assertEqual(len(tables), 2)  # Chinese, then English
        for language, keys in zip(("zh-CN", "en"), tables):
            with self.subTest(language=language):
                self.assertEqual(sorted(keys), sorted(given))

    def test_the_goal_count_scan_finds_a_made_up_count_in_each_place_counts_come_from(self):
        for change in (('"todos": sum(', '"made_up": sum('), ('**({"blocked": n}', '**({"made_up": n}'),
                       ("released=sum(", "made_up=sum(")):
            with self.subTest(change=change[1]):
                self.assertIn("made_up", goal_counts_given(self.mutated("goals.py", change)))

    def test_verdicts_in_docs_and_page_are_the_ones_a_verification_gives(self):
        from hansa import cost, run
        verdicts = set(run.VERDICTS)
        self.assertEqual(len(verdicts), len(run.VERDICTS))
        self.assertLessEqual(set(run.HOLDING_VERDICTS), set(run.DEFINITE_VERDICTS))
        self.assertEqual(verdicts - set(run.DEFINITE_VERDICTS), {"unsure"})
        self.assertEqual(set(run.UNHELD_VERDICTS), verdicts - set(run.HOLDING_VERDICTS))
        self.assertEqual(set(cost.VERDICT_COUNTS), verdicts)
        for verdict in run.VERDICTS:
            with self.subTest(verdict=verdict):
                self.assertIn(f"\nVERDICT: {verdict}\n", run.VERIFY_END)
                self.assertEqual(run.verdict_of(f"Report.\n\nVERDICT: {verdict}"), verdict)
        ends = re.search(r"A verification ends with (.*?)\. ",
                         doc_section("tasks.md", "Merging, the merge check and conflicts"), re.S)
        self.assertEqual(sorted(re.findall(r"`VERDICT: ([^`]+)`", ends[1])), sorted(verdicts))
        counts = re.search(r"Their `verdict` counts as (.*?)\. A missing verdict",
                           doc_section("desk.md", "What Work and cost counts"), re.S)
        self.assertEqual(sorted(set(re.findall(r"`([^`]+)`", counts[1]))), sorted(verdicts))
        page = (ROOT / "hansa" / "ui.html").read_text(encoding="utf-8")
        labels = [a or b for a, b in re.findall(r'(?<![\w".])(?:v_(\w+)|"v_([^"]+)")\s*:', page)]
        # the page's labels beside the verdicts: a verification still running, and one that gave none
        self.assertEqual(sorted(set(labels) - {"running", "none"}), sorted(verdicts))
        self.assertEqual(sorted(labels), sorted([*verdicts, "running", "none"] * 2))  # Chinese and English

    def test_hansa_writes_the_verdicts_out_only_in_verdicts(self):
        from hansa import run
        # Two-verdict literals allowed under hansa/: each says something about those two verdicts rather than
        # writing out the list, and none may appear anywhere else. Keyed by the line the literal starts on.
        allowed = {
            "cost.py": {
                'VERDICT_COUNTS = {**dict.fromkeys(HOLDING_VERDICTS, "held"), "does not hold": "did_not_hold", '
                '"unsure": "unsure"}': "cost.VERDICT_COUNTS gives each unheld verdict its own count name",
            },
            "run_checks.py": {
                'return {"does not hold": "found it does not hold",':
                    "the note about an unverified merge says what each unheld verdict found",
            },
        }
        for path in sorted((ROOT / "hansa").glob("*.py")):
            with self.subTest(path=path.name):
                source = path.read_text(encoding="utf-8")
                lines = source.splitlines()
                flagged = [lines[n - 1].strip() for n in verdict_copies(source, run.VERDICTS)]
                self.assertEqual(sorted(flagged), sorted(allowed.get(path.name, {})), path.name)
        for copy in ('x = ("holds", "does not hold", "unsure")', 'x = {"holds": 1, "holds, with notes": 1, "unsure": 2}',
                     'x = "VERDICT: holds\\nVERDICT: does not hold\\nVERDICT: unsure\\n"',
                     'x = r"(holds|does not hold|unsure)"', 'x = ("does not hold", "unsure")'):
            with self.subTest(copy=copy):
                self.assertEqual(verdict_copies(copy, run.VERDICTS), [1])
        self.assertEqual(verdict_copies('x = ("unsure",)', run.VERDICTS), [])
        self.assertEqual(verdict_copies("VERDICTS = ('holds', 'does not hold', 'unsure')", run.VERDICTS), [])

    def test_task_states_in_chinese_alerts_are_the_task_states(self):
        from hansa import alert, views
        # checking: a phase of running, which run_results.py's task_finished event names as the state it ended in
        # replaced: a replaced task never waits for the coordinator (alert._task_waits), so no alert names its state
        extra, lacking = {"checking"}, {"replaced"}
        self.assertLessEqual(lacking, set(views.STATES))
        self.assertFalse(extra & set(views.STATES))
        self.assertEqual(set(alert.TASK_STATE_ZH), (set(views.STATES) - lacking) | extra)


class ProjectMapTest(unittest.TestCase):
    """docs/map/ (the map, its cards and the file list) against the code, by the kit's own checker
    (contrib/projectmap/check_map.py, with project-map.json at the root)."""

    def test_the_project_map_holds(self):
        # The checker runs the file list's command itself (at most a minute); this leaves it room.
        result = subprocess.run([sys.executable, "-B", str(ROOT / "contrib" / "projectmap" / "check_map.py")],
                                cwd=ROOT, capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, 0, "The project map does not hold; the checker says:\n"
                         + result.stdout + result.stderr)
        self.assertTrue(result.stdout.startswith("project map: ok"), result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
