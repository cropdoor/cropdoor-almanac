#!/usr/bin/env python3
"""The almanac's page check. The rules for pages are on the almanac's contributing page; this header
lists exactly what the check finds.

Scans every file git would ship (tracked, or untracked and not ignored, so a page is checked before
its first commit), classified by the file table below; any file the table does not classify stops
the run. Markdown files get every rule; other text files get the value and host rules:
  - a fence labelled with anything but mermaid, or a fence never closed;
  - an email shape outside the reserved example domains (example.com, example.org, example.net);
  - a phone shape: + or 00 then 10 to 15 digits, 233 then 12 digits in all, or a national 0[2-5]
    number of 10 digits, grouped by spaces, dots, hyphens, brackets or slashes;
  - a GUID; an IP address; a URL that carries a user or password (credential in URL);
  - a secret shape: sk_ or pk_ live or test keys, GitHub tokens, cloud access key ids, JWTs and
    private keys, each with a length floor;
  - a loopback or private, tunnel or environment host. The host rule is default-deny: a host passes
    only when it is mkdocs.yml's site_url host, under a reserved example domain, or on
    scripts/page-check-allow.txt;
  - a mermaid block that does not parse (scripts/mermaid-parse.mjs, under Node).

Findings are counted per (page, rule) and compared with scripts/page-check-baseline.txt, whose
lines read "rule <tab> page <tab> count <tab> removing part". A page is a markdown file's path under
docs/, or any other file's path from the root. The baseline can only shrink: a count above its line
fails, and so does a line with slack (a lower count, or no finding left), so the change that fixes
a finding lowers its line. With --base <git ref> (CI passes the PR's base, or the push's previous
commit) the baseline may not grow against the base's (a raised count or a new line fails; a line
renamed with its renamed page passes), any finding on a line the change adds or edits fails
whatever the baseline says, and new allowlist entries are named, by host, for review.

The almanac is public, and so are its CI logs. This script prints a rule, a page and a line
number, never the text it matched.

With --build <site dir> it runs mkdocs build --strict instead and prints each warning as its doc file
and a kind only, never mkdocs' text, which quotes link targets.

Usage: python3 scripts/check-pages.py [--self-check] [--root <almanac root>] [--base <git ref>]
       python3 scripts/check-pages.py --build <site dir>
Exit:  0 within the baseline (or every self-check fixture passes, or the build is clean);
       1 a finding beyond the baseline, slack in it, a finding on a changed line, a baseline that
         grew against the base (or a self-check fixture fails, or the build fails);
       2 cannot run.
"""
import argparse
import contextlib
import html
import importlib.util
import io
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
HELPER = SCRIPT_DIR / "mermaid-parse.mjs"
NODE_MODULES = SCRIPT_DIR / "node_modules"
BASELINE = "scripts/page-check-baseline.txt"
ALLOWLIST = "scripts/page-check-allow.txt"
DRIFT_LISTS = ("scripts/drift-baseline.txt", "scripts/drift-pending.txt")
MARKER = "ZQXMARK"

LABELLED_FENCE = "labelled fence"
EMAIL = "email shape"
PHONE = "phone shape"
GUID = "GUID"
IP_ADDRESS = "IP address"
LOOPBACK = "loopback host"
TUNNEL = "tunnel host"
ENVIRONMENT = "environment host"
MERMAID = "mermaid does not parse"
UNCLOSED_FENCE = "unclosed fence"
CREDENTIAL = "credential in URL"
SECRET = "secret shape"
RULES = (LABELLED_FENCE, EMAIL, PHONE, GUID, IP_ADDRESS, LOOPBACK, TUNNEL, ENVIRONMENT, MERMAID,
         UNCLOSED_FENCE, CREDENTIAL, SECRET)

FENCE_OPEN = re.compile(r"^(?P<indent>[ \t]*)(?P<marks>`{3,}|~{3,})(?P<info>.*)$")
FENCE_CLOSE = re.compile(r"^[ \t]*(?P<marks>`{3,}|~{3,})[ \t]*$")

PLACEHOLDER = r"<[\w.-]*>|\{[\w.-]*\}|\$\{[\w.-]*\}"
URL = re.compile(
    r"[A-Za-z][A-Za-z0-9+.-]*://"
    r"(?:(?P<userinfo>[^\s/?#@<>()\[\]`'\"]*)@)?"
    rf"(?P<host>\[[0-9A-Fa-f:.]+\]|(?:[A-Za-z0-9._~%-]|{PLACEHOLDER})+)"
    rf"(?::(?:\d+|{PLACEHOLDER}))?")
URL_PATH = re.compile(r"/[^\s?#<>()\[\]`'\"]*")
EMAIL_SHAPE = re.compile(
    r"(?<![A-Za-z0-9.%+-])[A-Za-z0-9._%+-]+@"
    r"(?P<domain>[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})(?![A-Za-z0-9-])")
EXAMPLE_DOMAINS = ("example.com", "example.org", "example.net")
IPV4 = re.compile(r"(?<![A-Za-z0-9.])\d{1,3}(?:\.\d{1,3}){3}(?![A-Za-z0-9]|\.\d)")
IPV6_CANDIDATE = re.compile(r"(?<![A-Za-z0-9:.])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?![A-Za-z0-9:])")
GUID_SHAPE = re.compile(
    r"(?<![0-9A-Za-z])[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
    r"(?![0-9A-Za-z])")
SECRET_SHAPE = re.compile(
    r"(?<![A-Za-z0-9-])(?:[sp]k_(?:live|test)_[A-Za-z0-9]{20,}|gh[po]_[A-Za-z0-9]{20,}|github_pat_\w{20,}"
    r"|AKIA[A-Z0-9]{16}|eyJ[\w-]+\.eyJ[\w-]+\.[\w-]+|-----BEGIN [A-Z ]*PRIVATE KEY-----)(?![A-Za-z0-9-])")
PORT_HOST = re.compile(
    r"(?<![A-Za-z0-9_.%+:/{-])(?P<host>[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*):(?P<port>[1-9]\d{0,4})"
    r"(?![A-Za-z0-9:]|[.-]\d)")
FILE_EXTENSIONS = frozenset(
    ("java", "kt", "py", "sh", "js", "mjs", "ts", "md", "yml", "yaml", "json", "xml", "sql",
     "properties", "txt", "html", "css"))
HOST_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9_-]*[A-Za-z0-9])?"
BARE_HOST = re.compile(rf"(?<![A-Za-z0-9.@%+-])(?P<host>{HOST_LABEL}(?:\.{HOST_LABEL})+)(?![A-Za-z0-9-])")
BARE_HOST_LABELS = frozenset(
    ("com", "net", "org", "io", "dev", "app", "co", "cloud", "ai", "gh", "invalid", "local", "localhost",
     "internal", "lan", "corp", "arpa"))
PRIVATE_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".corp")
JAVA_PACKAGE_ROOTS = frozenset(("com", "org", "net", "io"))
TUNNEL_SUFFIXES = (
    "ngrok-free.app", "ngrok-free.dev", "ngrok.app", "ngrok.dev", "ngrok.io",
    "trycloudflare.com", "loca.lt")
HOST_NAME = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+")
HELPER_LINE = re.compile(r"(?P<page>.+?):(?P<line>\d+): mermaid does not parse( \(block line \d+\))?")
BLOCKQUOTE = re.compile(r"^(\s*>)+ ?")
FENCE_RUN = re.compile(r"`{3,}|~{3,}")
MARKDOWN_ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")

MARKDOWN_SUFFIXES = (".md", ".markdown", ".mdown", ".mkdn", ".mkd")
TEXT_SUFFIXES = (".css", ".html", ".svg", ".yml", ".yaml", ".txt", ".json", ".mjs")
TEXT_NAMES = ("CNAME", ".gitignore")
BINARY_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".woff", ".woff2", ".ttf", ".otf", ".pdf")
SKIPPED_FILES = {
    "scripts/check-pages.py": "its self-check fixtures plant value shapes on purpose",
    "scripts/package-lock.json": "generated by npm; it names only the registry's and the packages' funding hosts",
}
ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
WARNING_KINDS = (
    (re.compile(r"Doc file '(?P<file>[^']+)' contains a link '.*', but the doc '.*' does not contain an anchor"),
     "unknown anchor"),
    (re.compile(r"Doc file '(?P<file>[^']+)' contains (?:a link '.*', but the target|an unrecognized relative link)"),
     "unresolved link"),
    (re.compile(r"Doc file '(?P<file>[^']+)' contains "), "other"),
)
OMITTED_FILES = "The following pages exist in the docs directory, but are not included in the"
HUNK = re.compile(r"@@ -\d+(?:,\d+)? \+(?P<start>\d+)(?:,(?P<count>\d+))? @@")
GIT_REF = re.compile(r"[\w./^~@{}-]+")
SITE_URL = re.compile(r"^site_url:[ \t]*['\"]?(?P<url>[^'\"\s#]+)", re.MULTILINE)
PHONE_DIGIT = r"[ .()/-]*\d"
PHONE_SHAPE = re.compile(
    rf"(?<![A-Za-z0-9+])\+\d(?:{PHONE_DIGIT}){{9,14}}(?!\d)"
    rf"|(?<![A-Za-z0-9.+-])(?:00\d(?:{PHONE_DIGIT}){{9,14}}|233(?:{PHONE_DIGIT}){{9}}"
    rf"|\(?0[2-5](?:{PHONE_DIGIT}){{8}})(?!\d)")


class CannotRun(Exception):
    """A reason to exit 2. Its message is composed here and never quotes page text."""


@dataclass(frozen=True, order=True)
class Finding:
    """A rule broken on a page, from line to last (a fence's span; 0 when it is one line)."""
    page: str
    line: int
    rule: str
    last: int = 0


@dataclass(frozen=True)
class MermaidBlock:
    page: str
    line: int
    last: int
    body: str


@dataclass
class Fence:
    mark: str
    length: int
    indent: int
    line: int
    info: str
    body: list[str]


@dataclass
class Context:
    own_host: str
    allow: list[tuple[str, str]]
    used: set[tuple[str, str]]


@dataclass
class History:
    """What the base says: its baseline (None when it has none), its allowlist entries, the lines this
    change adds or edits by page, the pages it renames (new page to old page), the pages not yet
    added to git, every line of which is new, and the lines the drift lists gained."""
    baseline: dict[tuple[str, str], int] | None
    allow: set[tuple[str, str]]
    changed: dict[str, set[int]]
    renamed: dict[str, str]
    untracked: set[str]
    drift_added: list[str]


def main(argv: list[str] | None = None, helper: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="check-pages.py",
        usage="python3 scripts/check-pages.py [--self-check] [--root <almanac root>] [--base <git ref>]"
              " | --build <site dir>")
    parser.add_argument("--self-check", action="store_true")
    parser.add_argument("--root")
    parser.add_argument("--base")
    parser.add_argument("--build")
    args = parser.parse_args(argv)
    if args.self_check:
        return self_check()
    root = Path(args.root).resolve() if args.root else SCRIPT_DIR.parent
    try:
        if args.build:
            return build(root, Path(args.build).resolve())
        return run(root, helper, args.base)
    except CannotRun as reason:
        print(f"cannot run: {reason}")
    except Exception as ex:
        print(f"cannot run: unexpected {type(ex).__name__}")
    return 2


def run(root: Path, helper: list[str] | None, base: str | None) -> int:
    files = list_files(root)
    context = read_context(root)
    baseline = parse_baseline(read_tab_file(root, BASELINE), BASELINE)
    history = read_history(root, base) if base else None
    findings: list[Finding] = []
    blocks: list[MermaidBlock] = []
    for page, path, markdown, references in files:
        scan_context = context if path != ALLOWLIST else replace(context, used=set())
        page_findings, page_blocks = scan_text(page, read_text(root, path), scan_context, markdown, references)
        findings.extend(page_findings)
        blocks.extend(page_blocks)
    print(f"files: {len(files)} scanned")
    findings.extend(parse_mermaid(blocks, helper))
    for host, prefix in context.allow:
        if (host, prefix) not in context.used:
            print(f"allowlist: unused {host}{prefix}")
        if history is not None and (host, prefix) not in history.allow:
            print(f"allowlist: new {host}{prefix} (for review)")
    return compare(findings, baseline, {page for page, _, _, _ in files}, history)


def build(root: Path, site: Path) -> int:
    """Runs mkdocs build --strict and prints, for each warning, only "<doc file>: <kind>" (unresolved
    link, unknown anchor, omitted file or other), never mkdocs' text: its warnings quote link targets,
    emails and hosts included. Exits with mkdocs' result. The child runs isolated only when this
    process is, so the check for mkdocs here sees what the child sees; COLUMNS and LINES are removed
    from its environment so its log never wraps."""
    if importlib.util.find_spec("mkdocs") is None:
        raise CannotRun("the build needs mkdocs: pip install -r requirements.txt")
    isolation = ["-I"] if sys.flags.isolated else []
    environment = {name: value for name, value in os.environ.items() if name not in ("COLUMNS", "LINES")}
    try:
        result = subprocess.run(
            [sys.executable, *isolation, "-m", "mkdocs", "build", "--strict", "--config-file",
             str(root / "mkdocs.yml"), "--site-dir", str(site)], capture_output=True, encoding="utf-8",
            errors="replace", cwd=root, env=environment, timeout=600, check=False)
    except (OSError, subprocess.TimeoutExpired) as ex:
        raise CannotRun(f"mkdocs failed ({type(ex).__name__})") from None
    warnings = []
    listing_omitted = False
    for line in split_lines(ANSI_ESCAPE.sub("", result.stdout + result.stderr)):
        if listing_omitted and line.startswith("  - "):
            warnings.append(f"{line[4:].strip()}: omitted file")
            continue
        listing_omitted = False
        level, separator, message = line.partition(" -  ")
        if not separator or level.strip() not in ("WARNING", "ERROR"):
            continue
        if message.startswith(OMITTED_FILES):
            listing_omitted = True
            continue
        warnings.append(warning_kind(message))
    for warning in warnings:
        print(warning)
    print(f"build: mkdocs exit {result.returncode}, {len(warnings)} warning(s)")
    return result.returncode


def warning_kind(message: str) -> str:
    for pattern, kind in WARNING_KINDS:
        found = pattern.match(message)
        if found:
            return f"{found['file']}: {kind}"
    return "mkdocs: other"


def list_files(root: Path) -> list[tuple[str, str, bool, bool]]:
    """Each file to scan: its page name, its path from the root, whether it is markdown, and whether
    HTML character references are decoded in it (markdown and HTML)."""
    listing = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if listing.returncode != 0:
        raise CannotRun("not a git checkout: the page check scans the files git would ship")
    files = []
    names: dict[str, str] = {}
    for path in sorted(set(filter(None, listing.stdout.decode("utf-8", "replace").split("\0")))):
        kind = file_kind(path)
        if kind is None:
            raise CannotRun(f"{path}: not in the page check's file table")
        if kind in ("binary", "skipped") or not (root / path).is_file():
            continue
        page = page_name(path)
        if page in names:
            raise CannotRun(f"{path}: the same page name as {names[page]}")
        names[page] = path
        files.append((page, path, kind == "markdown", kind == "markdown" or path.lower().endswith(".html")))
    return files


def page_name(path: str) -> str:
    return path.removeprefix("docs/") if Path(path).suffix.lower() in MARKDOWN_SUFFIXES else path


def git(root: Path, *arguments: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(["git", "-C", str(root), "-c", "core.quotepath=off", *arguments],
                              capture_output=True, check=False)
    except OSError as ex:
        raise CannotRun(f"git is needed ({type(ex).__name__})") from None


def read_history(root: Path, base: str) -> History:
    """Reads the base's baseline and allowlist, and the changed lines and renames between the merge
    base and the working tree, so a local run counts edits not yet committed."""
    if base.startswith("-") or not GIT_REF.fullmatch(base) or git(
            root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}").returncode != 0:
        raise CannotRun("--base: the ref names no commit in this checkout")
    baseline_text = show_at(root, base, BASELINE)
    allow_text = show_at(root, base, ALLOWLIST)
    baseline = None
    if baseline_text is None:
        print(f"base: no {BASELINE} at the base; the growth check is skipped")
    else:
        baseline = parse_baseline(tab_lines(baseline_text), f"base:{BASELINE}")
    allow = set(parse_allow(tab_lines(allow_text), f"base:{ALLOWLIST}")) if allow_text is not None else set()
    merge_base = git(root, "merge-base", base, "HEAD")
    if merge_base.returncode != 0:
        raise CannotRun("--base: the ref shares no history with HEAD")
    point = merge_base.stdout.decode("ascii").strip()
    diff = git(root, "diff", "--text", "--unified=0", "--no-color", "--no-ext-diff", "-M",
               "--src-prefix=a/", "--dst-prefix=b/", point)
    names = git(root, "diff", "--name-status", "-z", "-M", point)
    untracked = git(root, "ls-files", "-z", "--others", "--exclude-standard")
    if diff.returncode != 0 or names.returncode != 0 or untracked.returncode != 0:
        raise CannotRun("--base: git cannot diff the base with the working tree")
    return History(baseline, allow, changed_lines(diff.stdout.decode("utf-8", "replace")),
                   renames(names.stdout.decode("utf-8", "replace")),
                   {page_name(path) for path in untracked.stdout.decode("utf-8", "replace").split("\0") if path},
                   [added for name in DRIFT_LISTS for added in drift_growth(root, base, name)])


def drift_growth(root: Path, base: str, name: str) -> list[str]:
    """The lines a drift list gained against the base, by number; comments (the totals line among
    them) and a list the base did not have are not compared. Lines are split as the backend's drift
    script splits them (str.splitlines), so a carriage return cannot hide an entry inside a comment."""
    before = show_at(root, base, name)
    if before is None or not (root / name).is_file():
        return []
    kept = {line.rstrip() for line in before.splitlines() if line.strip() and not line.startswith("#")}
    return [f"drift list grew: {name} line {number}: a PR may only remove lines"
            for number, line in enumerate(read_text(root, name).splitlines(), 1)
            if line.strip() and not line.startswith("#") and line.rstrip() not in kept]


def renames(name_status: str) -> dict[str, str]:
    """Reads "git diff --name-status -z": a status, then one path, or two for a rename or copy."""
    fields = name_status.split("\0")
    renamed = {}
    index = 0
    while index < len(fields) and fields[index]:
        status = fields[index]
        if status[0] in "RC":
            if status[0] == "R":
                renamed[page_name(fields[index + 2])] = page_name(fields[index + 1])
            index += 3
        else:
            index += 2
    return renamed


def show_at(root: Path, base: str, name: str) -> str | None:
    if git(root, "cat-file", "-e", f"{base}:{name}").returncode != 0:
        return None
    try:
        return git(root, "show", f"{base}:{name}").stdout.decode("utf-8")
    except UnicodeDecodeError:
        raise CannotRun(f"base:{name}: unreadable (UnicodeDecodeError)") from None


def changed_lines(diff: str) -> dict[str, set[int]]:
    """The new-side line numbers of every hunk, by page; a deletion marks the lines around it. A file's
    header runs from "diff --git" to its first hunk, so an added line that starts with "+++" is never
    taken for a header."""
    changed: dict[str, set[int]] = {}
    path = None
    in_header = False
    for line in split_lines(diff):
        if line.startswith("diff --git "):
            path, in_header = None, True
            continue
        if in_header and line.startswith("+++ "):
            target = line[4:].removesuffix("\t")
            if target.startswith('"'):
                raise CannotRun("--base: the diff quotes a file name; rename the file")
            path = None if target == "/dev/null" else page_name(target.removeprefix("b/"))
            continue
        hunk = HUNK.match(line)
        if hunk is None:
            continue
        in_header = False
        if path is not None:
            start, count = int(hunk["start"]), int(hunk["count"] or 1)
            lines = range(start, start + count) if count else (start, start + 1)
            changed.setdefault(path, set()).update(lines)
    return changed


def file_kind(path: str) -> str | None:
    """The file table: markdown, text, binary, skipped (by name, with the reason in SKIPPED_FILES),
    or None for a file the table does not classify."""
    if path in SKIPPED_FILES:
        return "skipped"
    name = path.rsplit("/", 1)[-1]
    suffix = Path(name).suffix.lower()
    if name in TEXT_NAMES:
        return "text"
    if suffix in MARKDOWN_SUFFIXES:
        return "markdown"
    if suffix in TEXT_SUFFIXES:
        return "text"
    if suffix in BINARY_SUFFIXES:
        return "binary"
    return None


def read_text(root: Path, name: str) -> str:
    """The file as it is, line endings untouched, so its lines can be numbered as git numbers them."""
    try:
        with open(root / name, encoding="utf-8", newline="") as handle:
            return handle.read()
    except (OSError, UnicodeDecodeError) as ex:
        raise CannotRun(f"{name}: unreadable ({type(ex).__name__})") from None


def split_lines(text: str) -> list[str]:
    """Splits as git counts lines: on a newline only, each line without a trailing carriage return."""
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return [line.removesuffix("\r") for line in lines]


def scan_text(page: str, text: str, context: Context, markdown: bool,
              references: bool) -> tuple[list[Finding], list[MermaidBlock]]:
    """Scans every line, fenced or not, for values, after removing markdown's backslash escapes and,
    on markdown and HTML, decoding HTML character references. On a markdown file it also tracks
    fences; a fence still open at the end is an unclosed fence."""
    findings: list[Finding] = []
    blocks: list[MermaidBlock] = []
    fence: Fence | None = None
    lines = split_lines(text)
    for number, line in enumerate(lines, 1):
        if "\0" in line:
            raise CannotRun(f"{page}:{number}: a NUL byte; a text file must not hold one")
        try:
            if markdown:
                fence = track_fence(page, number, line, fence, findings, blocks)
            value_line = MARKDOWN_ESCAPE.sub(r"\1", line)
            findings.extend(scan_values(page, number, html.unescape(value_line) if references else value_line, context))
        except CannotRun:
            raise
        except Exception as ex:
            raise CannotRun(f"{page}:{number}: {type(ex).__name__} while scanning") from None
    if fence is not None:
        if fence.info not in ("", "mermaid"):
            findings.append(Finding(page, fence.line, LABELLED_FENCE, len(lines)))
        findings.append(Finding(page, fence.line, UNCLOSED_FENCE, len(lines)))
    return findings, blocks


def track_fence(page: str, number: int, line: str, fence: Fence | None,
                findings: list[Finding], blocks: list[MermaidBlock]) -> Fence | None:
    """Tracks ``` and ~~~ fences at any indentation, inside blockquotes too, as superfences does.

    A fence closes on the same character, with at least as many marks and no info string. An
    opening fence with any info string but "mermaid" is a labelled fence, found when it closes so the
    finding spans the whole fence. A closed mermaid block is kept, with the fence's indentation
    removed, for the parse. Outside a fence, any other line with three or more backticks or tildes
    stops the run rather than be guessed at.
    """
    content = BLOCKQUOTE.sub("", line, count=1)
    if fence is None:
        opened = open_fence(content, number)
        if opened is None:
            if FENCE_RUN.search(content):
                raise CannotRun(f"{page}:{number}: three or more backticks or tildes outside a fence line")
            return None
        return opened
    if closes(fence, content):
        if fence.info == "mermaid":
            blocks.append(MermaidBlock(page, fence.line, number, "\n".join(fence.body)))
        elif fence.info:
            findings.append(Finding(page, fence.line, LABELLED_FENCE, number))
        return None
    fence.body.append(content[min(fence.indent, len(content) - len(content.lstrip(" \t"))):])
    return fence


def open_fence(line: str, number: int) -> Fence | None:
    opening = FENCE_OPEN.match(line)
    if opening is None or (opening["marks"][0] == "`" and "`" in opening["info"]):
        return None
    return Fence(opening["marks"][0], len(opening["marks"]), len(opening["indent"]), number,
                 opening["info"].strip(), [])


def closes(fence: Fence, line: str) -> bool:
    closing = FENCE_CLOSE.match(line)
    return (closing is not None and closing["marks"][0] == fence.mark
            and len(closing["marks"]) >= fence.length)


def scan_values(page: str, number: int, line: str, context: Context) -> list[Finding]:
    """Classifies each span of a line once, by the most specific rule; a match consumes its characters.

    The order: a URL's scheme, user information and host (its path stays for the later steps), a
    secret, an email, a bare IPv4 address, a bare IPv6 address, a token with a port, a bare host,
    then a GUID and a phone on what remains. A judge returns the rules a match breaks, () for a
    match that is consumed without a finding, or None for one that is left for the later steps.
    """
    steps = (
        (URL, lambda match: judge_url(match, line, context)),
        (SECRET_SHAPE, lambda match: (SECRET,)),
        (EMAIL_SHAPE, judge_email),
        (IPV4, judge_ip),
        (IPV6_CANDIDATE, judge_ip),
        (PORT_HOST, lambda match: judge_port_host(match, line, context)),
        (BARE_HOST, lambda match: judge_bare_host(match, line, context)),
        (GUID_SHAPE, lambda match: (GUID,)),
        (PHONE_SHAPE, lambda match: (PHONE,)),
    )
    work = line
    findings = []
    for pattern, judge in steps:
        spans = []
        for match in pattern.finditer(work):
            rules = judge(match)
            if rules is not None:
                spans.append(match.span())
                findings.extend(Finding(page, number, rule) for rule in rules)
        for start, end in spans:
            work = work[:start] + "\0" * (end - start) + work[end:]
    return findings


def judge_url(match: re.Match[str], line: str, context: Context) -> tuple[str, ...]:
    """A URL's host, and its user information when it has any, which is a credential in the URL."""
    credential = (CREDENTIAL,) if match["userinfo"] else ()
    host = match["host"].lower()
    literal = host[1:-1] if host.startswith("[") else host
    try:
        return credential + ip_rule(ipaddress.ip_address(literal))
    except ValueError:
        if host.startswith("["):
            return credential + (ENVIRONMENT,)
    return credential + classify_host(host.rstrip("."), line, match.end(), context)


def judge_email(match: re.Match[str]) -> tuple[str, ...]:
    return () if within(match["domain"].lower(), EXAMPLE_DOMAINS) else (EMAIL,)


def judge_ip(match: re.Match[str]) -> tuple[str, ...] | None:
    """Any candidate that ipaddress accepts, except a bare "::"."""
    if match[0] == "::":
        return None
    try:
        return ip_rule(ipaddress.ip_address(match[0]))
    except ValueError:
        return None


def ip_rule(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> tuple[str, ...]:
    return (LOOPBACK,) if address.is_loopback or address.is_unspecified else (IP_ADDRESS,)


def judge_port_host(match: re.Match[str], line: str, context: Context) -> tuple[str, ...] | None:
    """A token followed by a port (1 to 65535) is a host whatever its labels, unless it has no letter,
    or its last label is a file extension (a file and line reference such as Order.java:120)."""
    host = match["host"].lower()
    if (not re.search(r"[a-z]", host) or int(match["port"]) > 65535
            or host.rsplit(".", 1)[-1] in FILE_EXTENSIONS and "." in host):
        return None
    return classify_host(host, line, match.end(), context)


def judge_bare_host(match: re.Match[str], line: str, context: Context) -> tuple[str, ...] | None:
    """A dotted token is a host when its last label is on BARE_HOST_LABELS and it is no Java package."""
    labels = match["host"].lower().split(".")
    if labels[-1] not in BARE_HOST_LABELS or (labels[0] in JAVA_PACKAGE_ROOTS and len(labels) >= 3):
        return None
    return classify_host(".".join(labels), line, match.end(), context)


def classify_host(host: str, line: str, end: int, context: Context) -> tuple[str, ...]:
    """Loopback or private, then tunnel, then the almanac's own address, then the reserved example
    domains, then the allowlist; anything else is an environment host. An allowlist prefix matches
    the path after the host only at a / boundary, and never a path with a . or .. segment (split on
    / and \, %2e decoded), which could climb out of it."""
    if host == "localhost" or host.endswith(PRIVATE_SUFFIXES):
        return (LOOPBACK,)
    if within(host, TUNNEL_SUFFIXES):
        return (TUNNEL,)
    if host == context.own_host or within(host, EXAMPLE_DOMAINS):
        return ()
    path_match = URL_PATH.match(line, end)
    path = path_match[0] if path_match else ""
    if any(segment in (".", "..") for segment in re.split(r"[/\\]", re.sub("%2e", ".", path, flags=re.IGNORECASE))):
        path = ""
    for allowed, prefix in context.allow:
        if host == allowed and (not prefix or path == prefix or path.startswith(prefix + "/")):
            context.used.add((allowed, prefix))
            return ()
    return (ENVIRONMENT,)


def within(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def read_context(root: Path) -> Context:
    """The almanac's own host, from mkdocs.yml's site_url, and the allowlist's entries."""
    site = SITE_URL.search(read_text(root, "mkdocs.yml"))
    own = URL.match(site["url"]) if site else None
    if own is None:
        raise CannotRun("mkdocs.yml: no site_url with a host")
    allow = parse_allow(read_tab_file(root, ALLOWLIST), ALLOWLIST)
    return Context(own_host=own["host"].lower().rstrip("."), allow=allow, used=set())


def parse_allow(lines: list[tuple[int, list[str]]], label: str) -> list[tuple[str, str]]:
    """Reads "host or host/path-prefix <tab> kind <tab> where it is linked" lines."""
    allow = []
    for number, fields in lines:
        host, slash, prefix = fields[0].partition("/")
        if (len(fields) != 3 or not HOST_NAME.fullmatch(host.lower()) or not fields[1] or not fields[2]
                or (slash and (not prefix or prefix.endswith("/") or "//" in prefix))):
            raise CannotRun(f"{label}:{number}: malformed line "
                            "(host or host/path-prefix <tab> kind <tab> where it is linked)")
        allow.append((host.lower(), "/" + prefix if slash else ""))
    return allow


def parse_baseline(lines: list[tuple[int, list[str]]], label: str) -> dict[tuple[str, str], int]:
    """Reads "rule <tab> page <tab> count <tab> removing part" lines, keyed by (page, rule)."""
    baseline: dict[tuple[str, str], int] = {}
    for number, fields in lines:
        if (len(fields) != 4 or fields[0] not in RULES or not fields[1]
                or not fields[2].isdigit() or int(fields[2]) < 1 or not fields[3]):
            raise CannotRun(f"{label}:{number}: malformed line "
                            "(rule <tab> page <tab> count <tab> removing part)")
        key = (fields[1], fields[0])
        if key in baseline:
            raise CannotRun(f"{label}:{number}: repeats a rule and page")
        baseline[key] = int(fields[2])
    return baseline


def read_tab_file(root: Path, name: str) -> list[tuple[int, list[str]]]:
    if not (root / name).is_file():
        raise CannotRun(f"{name}: missing")
    return tab_lines(read_text(root, name))


def tab_lines(text: str) -> list[tuple[int, list[str]]]:
    """Each line's number and tab-separated fields; '#' starts a comment."""
    return [(number, [field.strip() for field in line.split("\t")])
            for number, line in enumerate(split_lines(text), 1)
            if line.strip() and not line.lstrip().startswith("#")]


def parse_mermaid(blocks: list[MermaidBlock], helper: list[str] | None) -> list[Finding]:
    """Hands every block to the Node helper and relays only lines of its fixed pattern.

    Any other stdout or stderr line, a byte that is not UTF-8, an exit other than 0 or 1, an exit
    that does not match the lines, or a line naming a block that was not sent exits 2 without the
    helper's text: its messages could quote a block. A missing node or node_modules exits 2 too;
    the parse is never skipped.
    """
    if helper is None:
        node = shutil.which("node")
        if node is None or not (NODE_MODULES / "mermaid").is_dir() or not (NODE_MODULES / "jsdom").is_dir():
            raise CannotRun("the mermaid parse needs node and scripts/node_modules: "
                            "run npm ci --ignore-scripts --prefix scripts")
        helper = [node, str(HELPER)]
    failures = []
    if blocks:
        request = json.dumps([{"page": block.page, "line": block.line, "body": block.body}
                              for block in blocks])
        try:
            result = subprocess.run(helper, input=request, capture_output=True, encoding="utf-8",
                                    errors="replace", timeout=600, check=False)
        except (OSError, subprocess.TimeoutExpired) as ex:
            raise CannotRun(f"the mermaid helper failed ({type(ex).__name__})") from None
        failures = [HELPER_LINE.fullmatch(line) for line in split_lines(result.stdout)]
        sent = {(block.page, block.line): block.last for block in blocks}
        if (result.returncode not in (0, 1) or result.stderr.strip() or not all(failures)
                or any((failure["page"], int(failure["line"])) not in sent for failure in failures)
                or (result.returncode == 1) != bool(failures)):
            raise CannotRun(f"the mermaid helper failed (exit {result.returncode})")
    print(f"mermaid: {len(blocks) - len(failures)} parsed, {len(failures)} failed")
    return [Finding(failure["page"], int(failure["line"]), MERMAID, sent[(failure["page"], int(failure["line"]))])
            for failure in failures]


def compare(findings: list[Finding], baseline: dict[tuple[str, str], int], present: set[str],
            history: History | None) -> int:
    """Lists every failing finding (beyond its baseline count, or on a changed line), then each
    problem: a count beyond its line, a finding on a changed line, slack in a line, and with a base,
    a baseline that grew against it."""
    counts = Counter((finding.page, finding.rule) for finding in findings)
    beyond = {key for key, count in counts.items() if count > baseline.get(key, 0)}
    changed = {finding for finding in findings if history is not None and on_changed_line(finding, history)}
    for finding in sorted(findings):
        if (finding.page, finding.rule) in beyond or finding in changed:
            print(f"{finding.page}:{finding.line}: {finding.rule}")
    problems = []
    for page, rule in sorted(beyond):
        problems.append(f"beyond the baseline: {rule}, {page}: {counts[(page, rule)]} found, "
                        f"baseline {baseline.get((page, rule), 0)}")
    problems.extend(f"on a changed line: {finding.rule}, {finding.page}:{finding.line}" for finding in sorted(changed))
    for (page, rule), allowed in sorted(baseline.items()):
        if page not in present:
            problems.append(f"fixed: remove: {rule}, {page}: the page is gone; remove the line")
        elif counts[(page, rule)] == 0:
            problems.append(f"fixed: remove: {rule}, {page}: no finding left; remove the line")
        elif counts[(page, rule)] < allowed:
            problems.append(f"fixed: lower: {rule}, {page}: {counts[(page, rule)]} found, baseline {allowed}; "
                            "lower the line")
    if history is not None:
        problems.extend(growth(baseline, history))
        problems.extend(history.drift_added)
    for line in problems:
        print(line)
    print(f"baseline: {len(baseline)} line(s)")
    if problems:
        print(f"{len(problems)} problem(s): fix the findings, or bring the baseline down to them")
        return 1
    print("within baseline")
    return 0


def on_changed_line(finding: Finding, history: History) -> bool:
    lines = history.changed.get(finding.page, set())
    return finding.page in history.untracked or any(
        number in lines for number in range(finding.line, max(finding.line, finding.last) + 1))


def growth(baseline: dict[tuple[str, str], int], history: History) -> list[str]:
    """A raised count or a new line against the base's baseline; a line renamed with its page passes,
    named. A renamed page whose old name is still on the baseline is named too."""
    problems = []
    for new, old in sorted(history.renamed.items()):
        if any(page == old for page, _ in baseline):
            problems.append(f"page renamed: {old} -> {new}; rename its baseline line(s) to the new page")
    if history.baseline is None:
        return problems
    for (page, rule), count in sorted(baseline.items()):
        before = history.baseline.get((page, rule))
        old = history.renamed.get(page)
        if before is None and old is not None and (old, rule) in history.baseline:
            before = history.baseline[(old, rule)]
            if count <= before:
                print(f"baseline line renamed: {rule}, {old} -> {page}")
                continue
        if before is None:
            problems.append(f"baseline line added: {rule}, {page}: a PR may only lower a count or remove a line")
        elif count > before:
            problems.append(f"baseline raised: {rule}, {page}: {before} at the base, {count} now")
    return problems


@dataclass(frozen=True)
class Fixture:
    """One self-check case: a file (docs/<name>.md unless path says otherwise) holding text, the exit
    and findings it must give ((rule, line), or (rule, line, page) for another page), and optional
    output it must contain, baseline lines, extra files, a fake mermaid helper's Python source,
    whether the file is left out of git's index, a base commit's files (None leaves one out), and
    edits written to the working tree after the commits."""
    name: str
    title: str
    text: str
    exit_code: int = 0
    findings: tuple[tuple, ...] = ()
    output: tuple[str, ...] = ()
    baseline: tuple[str, ...] = ()
    helper: str = ""
    path: str = ""
    files: tuple[tuple[str, str], ...] = ()
    staged: bool = True
    base: tuple[tuple[str, str | None], ...] | None = None
    base_ref: str = ""
    edits: tuple[tuple[str, str], ...] = ()
    build: bool = False
    environment: tuple[tuple[str, str], ...] = ()

    @property
    def file(self) -> str:
        return self.path or f"docs/{self.name.lower()}.md"

    @property
    def page(self) -> str:
        return self.file.removeprefix("docs/") if self.file.endswith(MARKDOWN_SUFFIXES) else self.file


FIXTURE_SITE = "site_url: https://almanac.fixture.invalid/\n"
FIXTURE_ALLOW = "# fixture allowlist\ngit.fixture.invalid/acme\tfixture code host\tn5.md\n"
FIXTURE_GIT = ("git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.com",
               "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
               "-c", "init.defaultBranch=main")
FIXTURE_BASELINE = "# rule <tab> page <tab> count <tab> removing part\n"
FENCED_PYTHON = f"```python\nprint('{MARKER}')\n```\n"
MERMAID_BLOCK = f"```mermaid\nflowchart TD\n  A[{MARKER}] --> B\n```\n"
TWO_FENCES = FENCED_PYTHON + "\n" + FENCED_PYTHON
DRIFT_BASELINE_TEXT = "# report\tpage\titem\n# totals\tmappings=1\nroutes\tapi/one.md\tGET /v1/one\n"
DRIFT_PENDING_TEXT = "# page\tpart\napi/one.md\tW9\n"
SWAP_BEFORE = (f"```mermaid\nflowchart TD\n  A[{MARKER} --> B\n```\n\n"
               "```mermaid\nsequenceDiagram\n  participant P\n  activate P\n  deactivate P\n```\n")
SWAP_AFTER = (f"```mermaid\nflowchart TD\n  A[{MARKER}] --> B\n```\n\n"
              "```mermaid\nsequenceDiagram\n  participant P\n  deactivate P\n```\n")
BUILD_SITE = ("site_name: Fixture\nsite_url: https://almanac.fixture.invalid/\nvalidation:\n  omitted_files: warn\n"
              "  absolute_links: warn\n  unrecognized_links: warn\n  anchors: warn\n")


def fake_helper(*statements: str) -> str:
    return "import sys\nsys.stdin.read()\n" + "".join(statement + "\n" for statement in statements)


FIXTURES = [
    Fixture("P1", "a fence labelled with a language", FENCED_PYTHON, 1, ((LABELLED_FENCE, 1),)),
    Fixture("P2", "a ~~~ fence with a label, indented inside a list",
            f"- step {MARKER}\n\n    ~~~yaml\n    key: {MARKER}\n    ~~~\n", 1, ((LABELLED_FENCE, 3),)),
    Fixture("P3", "an email at a non-example domain",
            f"Mail {MARKER}.ops@zqxmark-mail.invalid today.\n", 1, ((EMAIL, 1),)),
    Fixture("P4", "an E.164 phone, grouped", f"Call +233 22 222 2222 ({MARKER}).\n", 1, ((PHONE, 1),)),
    Fixture("P5", "a national phone", f"Call 022 222 2222 ({MARKER}).\n", 1, ((PHONE, 1),)),
    Fixture("P6", "a GUID", f"Id 00000000-0000-0000-0000-000000000000 {MARKER}\n", 1, ((GUID, 1),)),
    Fixture("P7", "a bare non-loopback IPv4 address", f"Server 192.0.2.10 {MARKER}\n", 1, ((IP_ADDRESS, 1),)),
    Fixture("P8", "localhost in a URL", f"Open http://localhost:8080/{MARKER}\n", 1, ((LOOPBACK, 1),)),
    Fixture("P8b", "a bare localhost with a port, no scheme",
            f"POST to localhost:8080/{MARKER}\n", 1, ((LOOPBACK, 1),)),
    Fixture("P9", "a bare loopback IP", f"Bind 127.0.0.1 {MARKER}\n", 1, ((LOOPBACK, 1),)),
    Fixture("P10", "a .local host", f"Use {MARKER}.local for the stand-in.\n", 1, ((LOOPBACK, 1),)),
    Fixture("P11", "a tunnel host", f"Set https://{MARKER}.ngrok-free.app/hook\n", 1, ((TUNNEL, 1),)),
    Fixture("P12", "a URL host that is neither the almanac's own nor allowlisted",
            f"See https://{MARKER}.invalid/page\n", 1, ((ENVIRONMENT, 1),)),
    Fixture("P13", "a look-alike organisation on the allowlisted code host (the / boundary)",
            f"See https://git.fixture.invalid/acme{MARKER}/repo\n", 1, ((ENVIRONMENT, 1),)),
    Fixture("P13b", "a .. segment under the allowlisted prefix",
            f"See https://git.fixture.invalid/acme/../{MARKER}\n", 1, ((ENVIRONMENT, 1),)),
    Fixture("P13c", "an encoded .. segment under the allowlisted prefix",
            f"See https://git.fixture.invalid/acme/%2e%2e/{MARKER}\nSee https://git.fixture.invalid/acme/%2E%2E/{MARKER}\n",
            1, ((ENVIRONMENT, 1), (ENVIRONMENT, 2))),
    Fixture("P13d", "backslash .. segments under the allowlisted prefix",
            f"See https://git.fixture.invalid/acme/x\\\\..\\\\..\\\\{MARKER}\n", 1, ((ENVIRONMENT, 1),)),
    Fixture("P14", "a flowchart with an unclosed bracket",
            f"```mermaid\nflowchart TD\n  A[{MARKER} --> B\n```\n", 1, ((MERMAID, 1),)),
    Fixture("P14b", "an unknown diagram type, with the marker in the block",
            f"```mermaid\n{MARKER}diagram\n  A --> B\n```\n", 1, ((MERMAID, 1),)),
    Fixture("P14c", "a sequence diagram deactivating an inactive participant named by the marker",
            f"```mermaid\nsequenceDiagram\n  participant {MARKER}\n  deactivate {MARKER}\n```\n",
            1, ((MERMAID, 1),)),
    Fixture("P15", "a bare cloud-style hostname",
            f"Store {MARKER}.cloudapp.invalid holds it.\n", 1, ((ENVIRONMENT, 1),)),
    Fixture("P16", "a bare IPv6 address", f"Server 2001:db8::10 {MARKER}\n", 1, ((IP_ADDRESS, 1),)),
    Fixture("P17", "a URL whose host is a non-loopback IP (one finding)",
            f"Open http://198.51.100.7:8080/{MARKER}\n", 1, ((IP_ADDRESS, 1),)),
    Fixture("N1", "a mermaid fence", MERMAID_BLOCK),
    Fixture("N2", "a language-less fence", f"```\npseudocode {MARKER}\n```\n"),
    Fixture("N3", "an email at an example domain", f"Mail {MARKER}@example.com\n"),
    Fixture("N4", "the almanac's own address, from site_url", f"Home https://almanac.fixture.invalid/{MARKER}/\n"),
    Fixture("N5", "an allowlisted host under its prefix", f"Code https://git.fixture.invalid/acme/{MARKER}\n"),
    Fixture("N6", "a CVE identifier", f"Fixed CVE-2026-0322222222 ({MARKER}).\n"),
    Fixture("N7", "a card-shaped 16-digit number in four groups", f"Test card 4000 0222 2222 2222 ({MARKER}).\n"),
    Fixture("N8", "a property key with .org. inside it", f"Key spring.{MARKER}.org.enabled\n"),
    Fixture("N9", "a version number", f"Version 1.6.1 {MARKER}\n"),
    Fixture("N10", "a Java package name", f"Package com.cropdoor.backend.app {MARKER}\n"),
    Fixture("N11", "log.info", f"Call log.info {MARKER}\n"),
    Fixture("N12", "index.md", f"See index.md {MARKER}\n"),
    Fixture("N13", "check-pages.py", f"Run check-pages.py {MARKER}\n"),
    Fixture("N14", "a permission code", f"Code `PLATFORM::FEE::DELETE` {MARKER}\n"),
    Fixture("N15", "a time of day", f"At 09:30 or 12:45:00 {MARKER}\n"),
    Fixture("O2", "a count above the baseline fails", FENCED_PYTHON + "\n" + FENCED_PYTHON, 1,
            ((LABELLED_FENCE, 1), (LABELLED_FENCE, 5)), baseline=("labelled fence\to2.md\t1\tW0",)),
    Fixture("O3", "a count equal to the baseline passes", FENCED_PYTHON, output=("within baseline",),
            baseline=("labelled fence\to3.md\t1\tW0",)),
    Fixture("O4", "a lower count fails with fixed: lower", FENCED_PYTHON, 1, output=("fixed: lower",),
            baseline=("labelled fence\to4.md\t2\tW0",)),
    Fixture("O5", "a baseline line for a missing page fails with fixed: remove", f"Plain {MARKER}\n", 1,
            output=("fixed: remove",), baseline=("labelled fence\tgone.md\t1\tW0",)),
    Fixture("O6", "a malformed baseline line exits 2", f"Plain {MARKER}\n", 2,
            output=("page-check-baseline.txt:2",), baseline=("labelled fence\to6.md\tmany\tW0",)),
    Fixture("O7", "a loopback IP inside a URL counts once",
            f"Open http://127.0.0.1:8000/{MARKER}\n", 1, ((LOOPBACK, 1),)),
    Fixture("O8", "an email's domain is not counted again as a host",
            f"Write to <{MARKER}@{MARKER}.invalid>.\n", 1, ((EMAIL, 1),)),
    Fixture("O9a", "a helper byte that is not UTF-8 exits 2, unrelayed", MERMAID_BLOCK, 2,
            output=("the mermaid helper failed (exit 0)",),
            helper=fake_helper(f"sys.stdout.buffer.write(b'\\xff {MARKER}\\n')")),
    Fixture("O9b", "a helper stdout line off the fixed pattern exits 2, unrelayed", MERMAID_BLOCK, 2,
            output=("the mermaid helper failed (exit 1)",),
            helper=fake_helper(f"print('{MARKER} leaked block text')", "sys.exit(1)")),
    Fixture("O9c", "helper output on stderr exits 2, unrelayed", MERMAID_BLOCK, 2,
            output=("the mermaid helper failed (exit 0)",),
            helper=fake_helper(f"print('{MARKER} leaked block text', file=sys.stderr)")),
    Fixture("O9d", "a helper exit 1 with no failure line exits 2", MERMAID_BLOCK, 2,
            output=("the mermaid helper failed (exit 1)",), helper=fake_helper("sys.exit(1)")),
    Fixture("O9e", "a helper exit other than 0 or 1 exits 2", MERMAID_BLOCK, 2,
            output=("the mermaid helper failed (exit 3)",), helper=fake_helper("sys.exit(3)")),
    Fixture("O9f", "a helper line naming a block that was not sent exits 2", MERMAID_BLOCK, 2,
            output=("the mermaid helper failed (exit 1)",),
            helper=fake_helper("print('other.md:9: mermaid does not parse')", "sys.exit(1)")),
    Fixture("O10", "an allowlist entry no finding used is named", f"Plain {MARKER}\n",
            output=("allowlist: unused git.fixture.invalid/acme",)),
    Fixture("C1", "a host in a stylesheet", f"body {{ background: url(https://{MARKER}.cloudapp.invalid/x.png); }}\n",
            1, ((ENVIRONMENT, 1),), path="docs/stylesheets/c1.css"),
    Fixture("C2", "an IP address in a theme override", f"<meta content=\"198.51.100.9\"> <!-- {MARKER} -->\n",
            1, ((IP_ADDRESS, 1),), path="overrides/c2.html"),
    Fixture("C3", "a labelled fence on a .markdown page", FENCED_PYTHON, 1, ((LABELLED_FENCE, 1),),
            path="docs/c3.markdown"),
    Fixture("C4", "a host in CNAME", f"{MARKER}.cloudapp.invalid\n", 1, ((ENVIRONMENT, 1),), path="docs/CNAME"),
    Fixture("C5", "a file the file table does not classify exits 2", f"{MARKER}\n", 2,
            output=("docs/c5.rst: not in the page check's file table",), path="docs/c5.rst"),
    Fixture("C6", "a binary file is skipped", f"198.51.100.9 {MARKER}\n", path="docs/assets/c6.png"),
    Fixture("C7", "a labelled fence inside a blockquote", f"> {MARKER}\n>\n> ```python\n> x = 1\n> ```\n",
            1, ((LABELLED_FENCE, 3),)),
    Fixture("C8", "an unclosed fence", f"Text\n\n```\n{MARKER} never closed\n", 1, ((UNCLOSED_FENCE, 3),)),
    Fixture("C9", "a run of backticks outside a fence line exits 2", f"Use ```{MARKER}``` inline\n", 2,
            output=("c9.md:1: three or more backticks or tildes outside a fence line",)),
    Fixture("C10", "a host written with markdown escapes", f"Store {MARKER}\\.cloudapp\\.invalid here.\n",
            1, ((ENVIRONMENT, 1),)),
    Fixture("C11", "a page not yet added to git is scanned", f"Server 192.0.2.11 {MARKER}\n", 1,
            ((IP_ADDRESS, 1),), staged=False),
    Fixture("C12", "a file git ignores is not scanned", FENCED_PYTHON,
            files=((".gitignore", "docs/c12.md\n"),)),
    Fixture("D1", "a user and password in a URL", f"Use https://user:{MARKER}@api.example.com/v1\n",
            1, ((CREDENTIAL, 1),)),
    Fixture("D2", "a live secret key", f"Key sk_live_{MARKER}0000000000000\n", 1, ((SECRET, 1),)),
    Fixture("D3", "a test public key", f"Key pk_test_{MARKER}0000000000000\n", 1, ((SECRET, 1),)),
    Fixture("D4", "a GitHub token", f"Token ghp_{MARKER}0000000000000\n", 1, ((SECRET, 1),)),
    Fixture("D5", "a GitHub fine-grained token", f"Token github_pat_{MARKER}_0000000000000\n", 1, ((SECRET, 1),)),
    Fixture("D6", "a cloud access key id", f"Key AKIA{MARKER}000000000\n", 1, ((SECRET, 1),)),
    Fixture("D7", "a three-part JWT", f"Bearer eyJ{MARKER}.eyJ{MARKER}.{MARKER}\n", 1, ((SECRET, 1),)),
    Fixture("D8", "a private key's first line", f"-----BEGIN RSA PRIVATE KEY----- {MARKER}\n", 1, ((SECRET, 1),)),
    Fixture("D9", "a token with a port, whatever its labels", f"Connect to {MARKER}-db:5432 first.\n",
            1, ((ENVIRONMENT, 1),)),
    Fixture("D10", "an .internal host", f"Use {MARKER}.internal here.\n", 1, ((LOOPBACK, 1),)),
    Fixture("D11", "a .home.arpa host", f"Use {MARKER}.home.arpa here.\n", 1, ((LOOPBACK, 1),)),
    Fixture("D12", "a .lan host", f"Use {MARKER}.lan here.\n", 1, ((LOOPBACK, 1),)),
    Fixture("D13", "a .corp host", f"Use {MARKER}.corp here.\n", 1, ((LOOPBACK, 1),)),
    Fixture("D14", "a national phone grouped by dots", f"Call 022.222.2222 ({MARKER}).\n", 1, ((PHONE, 1),)),
    Fixture("D15", "a national phone with its area code in brackets", f"Call (022) 222 2222 ({MARKER}).\n",
            1, ((PHONE, 1),)),
    Fixture("D16", "an international phone with a 00 prefix", f"Call 00233 22 222 2222 ({MARKER}).\n",
            1, ((PHONE, 1),)),
    Fixture("D17", "an E.164 phone grouped by dots", f"Call +233.22.222.2222 ({MARKER}).\n", 1, ((PHONE, 1),)),
    Fixture("N16", "a test key under the length floor", f"Key sk_test_dummy ({MARKER})\n"),
    Fixture("N17", "a host under a reserved example domain", f"See https://api.example.com/{MARKER}\n"),
    Fixture("N18", "a property placeholder with a default port", f"Port ${{SERVER_PORT:8080}} ({MARKER})\n"),
    Fixture("N19", "a file and line reference", f"See Order.java:120 ({MARKER})\n"),
    Fixture("U1", "an IPv4 address inside _ and __", f"_192.0.2.12_ {MARKER}\n__192.0.2.13__ {MARKER}\n",
            1, ((IP_ADDRESS, 1), (IP_ADDRESS, 2))),
    Fixture("U2", "an email inside _ and __", f"_{MARKER}@zqx-mail.invalid_\n__{MARKER}@zqx-mail.invalid__\n",
            1, ((EMAIL, 1), (EMAIL, 2))),
    Fixture("U3", "a host with a port inside _ and __", f"_{MARKER}-db:5432_\n__{MARKER}-db:5432__\n",
            1, ((ENVIRONMENT, 1), (ENVIRONMENT, 2))),
    Fixture("U4", "a bare host inside _ and __", f"_{MARKER}.cloudapp.invalid_\n__{MARKER}.cloudapp.invalid__\n",
            1, ((ENVIRONMENT, 1), (ENVIRONMENT, 2))),
    Fixture("U5", "a phone inside _ and __", f"_022 222 2222_ {MARKER}\n__022 222 2222__ {MARKER}\n",
            1, ((PHONE, 1), (PHONE, 2))),
    Fixture("U6", "an IPv6 address inside _ and __", f"_2001:db8::11_ {MARKER}\n__2001:db8::12__ {MARKER}\n",
            1, ((IP_ADDRESS, 1), (IP_ADDRESS, 2))),
    Fixture("U7", "a secret inside _ and __", f"_sk_live_{MARKER}0000000000000_\n__sk_live_{MARKER}0000000000000__\n",
            1, ((SECRET, 1), (SECRET, 2))),
    Fixture("H12", "a host, an IP address and an email written with HTML character references",
            f"Host {MARKER}&#46;cloudapp&#46;invalid\nServer 198&#46;51&#46;100&#46;30 {MARKER}\n"
            f"Mail {MARKER}&#64;zqx-mail.invalid\n", 1, ((ENVIRONMENT, 1), (IP_ADDRESS, 2), (EMAIL, 3))),
    Fixture("M1", "a broken mermaid block on a page whose name has a space",
            f"```mermaid\nflowchart TD\n  A[{MARKER} --> B\n```\n", 1, ((MERMAID, 1),), path="docs/m1 page.md"),
    Fixture("H1", "two phones joined by a slash", f"Call 022 222 2222 / 033 333 3333 ({MARKER}).\n",
            1, ((PHONE, 1), (PHONE, 1))),
    Fixture("H2", "a phone after a list number", f"1. 022 222 2222 ({MARKER})\n", 1, ((PHONE, 1),)),
    Fixture("H3", "a phone after a date", f"12/12/2026 022 222 2222 ({MARKER})\n", 1, ((PHONE, 1),)),
    Fixture("H4", "a phone before a year", f"Call 022 222 2222 2026 ({MARKER})\n", 1, ((PHONE, 1),)),
    Fixture("H5", "an E.164 phone in brackets", f"Call (+233 22 222 2222) ({MARKER})\n", 1, ((PHONE, 1),)),
    Fixture("H6", "an E.164 phone after Tel.", f"Tel.+233222222222 ({MARKER})\n", 1, ((PHONE, 1),)),
    Fixture("H7", "a 233 phone without the +", f"Call 233 22 222 2222 ({MARKER})\n", 1, ((PHONE, 1),)),
    Fixture("H8", "a phone after a slash", f"Chat on wa.me/233222222222 ({MARKER})\n", 1, ((PHONE, 1),)),
    Fixture("H9", "a user, a host and a port, with a domain", f"deploy@zqx-db.invalid:5432 ({MARKER})\n",
            1, ((EMAIL, 1),)),
    Fixture("H10", "a user, a host and a port, without a domain", f"deploy@zqx-db:5432 ({MARKER})\n",
            1, ((ENVIRONMENT, 1),)),
    Fixture("H11", "a bare host and port", f"zqx-db:5432 ({MARKER})\n", 1, ((ENVIRONMENT, 1),)),
    Fixture("B1", "a baseline line whose page has no finding left fails", f"Plain {MARKER}\n", 1,
            output=("fixed: remove: labelled fence, b1.md",), baseline=("labelled fence\tb1.md\t1\tW0",)),
    Fixture("B2", "--base: a count raised above the base's fails", TWO_FENCES, 1,
            output=("baseline raised: labelled fence, b2.md: 1 at the base, 2 now",),
            baseline=("labelled fence\tb2.md\t2\tW0",),
            base=(("docs/b2.md", TWO_FENCES), (BASELINE, FIXTURE_BASELINE + "labelled fence\tb2.md\t1\tW0\n"))),
    Fixture("B3", "--base: a baseline line the base did not have fails", FENCED_PYTHON, 1,
            output=("baseline line added: labelled fence, b3.md",), baseline=("labelled fence\tb3.md\t1\tW0",),
            base=(("docs/b3.md", FENCED_PYTHON),)),
    Fixture("B4", "--base: a new allowlist entry is named, by host, for review", f"Plain {MARKER}\n",
            output=("allowlist: new docs.fixture.invalid (for review)",),
            files=((ALLOWLIST, FIXTURE_ALLOW + "docs.fixture.invalid\tfixture documentation\tb4.md\n"),),
            base=(("docs/b4.md", f"Plain {MARKER}\n"),)),
    Fixture("B5", "--base: a finding on a changed line fails whatever the baseline (the swap)",
            f"Server gone {MARKER}\nText 198.51.100.20\n", 1, ((IP_ADDRESS, 2),),
            output=("on a changed line: IP address, b5.md:2",), baseline=("IP address\tb5.md\t1\tW0",),
            base=(("docs/b5.md", f"Server 192.0.2.10 {MARKER}\nText\n"),
                  (BASELINE, FIXTURE_BASELINE + "IP address\tb5.md\t1\tW0\n"))),
    Fixture("B6", "--base: a renamed page with its baseline line renamed passes", FENCED_PYTHON,
            output=("baseline line renamed: labelled fence, b6-old.md -> b6.md",),
            baseline=("labelled fence\tb6.md\t1\tW0",),
            base=(("docs/b6-old.md", FENCED_PYTHON), (BASELINE, FIXTURE_BASELINE + "labelled fence\tb6-old.md\t1\tW0\n"))),
    Fixture("B7", "--base: a renamed page whose baseline line was not renamed fails, and says so",
            FENCED_PYTHON, 1, ((LABELLED_FENCE, 1),),
            output=("page renamed: b7-old.md -> b7.md; rename its baseline line(s) to the new page",),
            baseline=("labelled fence\tb7-old.md\t1\tW0",),
            base=(("docs/b7-old.md", FENCED_PYTHON), (BASELINE, FIXTURE_BASELINE + "labelled fence\tb7-old.md\t1\tW0\n"))),
    Fixture("B8", "--base naming no commit exits 2", f"Plain {MARKER}\n", 2,
            output=("--base: the ref names no commit in this checkout",), base=(), base_ref="no-such-ref"),
    Fixture("B9", "--base with no baseline at the base skips the growth check, not the changed lines",
            f"Plain {MARKER}\nServer 198.51.100.21\n", 1, ((IP_ADDRESS, 2),),
            output=("base: no scripts/page-check-baseline.txt at the base; the growth check is skipped",
                    "on a changed line: IP address, b9.md:2"),
            base=(("docs/b9.md", f"Plain {MARKER}\n"), (BASELINE, None))),
    Fixture("L1", "lines are numbered as git numbers them (a lone CR and U+2028 stay inside a line)",
            f"Intro\r{MARKER}\u2028more\nServer 192.0.2.14 {MARKER}\n", 1, ((IP_ADDRESS, 2),)),
    Fixture("L2", "--base: a changed line after a form feed is found on git's line", 
            f"Intro\x0cmore {MARKER}\nServer gone\nServer 198.51.100.22\n", 1, ((IP_ADDRESS, 3),),
            output=("on a changed line: IP address, l2.md:3",), baseline=("IP address\tl2.md\t1\tW0",),
            base=(("docs/l2.md", f"Intro\x0cmore {MARKER}\nServer 192.0.2.17\n"),
                  (BASELINE, FIXTURE_BASELINE + "IP address\tl2.md\t1\tW0\n"))),
    Fixture("F1", "--base: a changed line inside a labelled fence counts for the fence",
            f"```python\nprint('{MARKER}', 2)\n```\n", 1, ((LABELLED_FENCE, 1),),
            output=("on a changed line: labelled fence, f1.md:1",), baseline=("labelled fence\tf1.md\t1\tW0",),
            base=(("docs/f1.md", FENCED_PYTHON), (BASELINE, FIXTURE_BASELINE + "labelled fence\tf1.md\t1\tW0\n"))),
    Fixture("F2", "--base: a changed line inside a mermaid block that does not parse counts for the block",
            f"```mermaid\nflowchart TD\n  A[{MARKER} --> C\n```\n", 1, ((MERMAID, 1),),
            output=("on a changed line: mermaid does not parse, f2.md:1",),
            baseline=("mermaid does not parse\tf2.md\t1\tW0",),
            base=(("docs/f2.md", f"```mermaid\nflowchart TD\n  A[{MARKER} --> B\n```\n"),
                  (BASELINE, FIXTURE_BASELINE + "mermaid does not parse\tf2.md\t1\tW0\n"))),
    Fixture("F3", "--base: a line added inside an unclosed fence counts for it",
            f"Text\n\n```\n{MARKER} never closed\nmore\n", 1, ((UNCLOSED_FENCE, 3),),
            output=("on a changed line: unclosed fence, f3.md:3",), baseline=("unclosed fence\tf3.md\t1\tW0",),
            base=(("docs/f3.md", f"Text\n\n```\n{MARKER} never closed\n"),
                  (BASELINE, FIXTURE_BASELINE + "unclosed fence\tf3.md\t1\tW0\n"))),
    Fixture("F4", "--base: a changed line on a page whose name has a space",
            f"Server gone {MARKER}\nText 198.51.100.23\n", 1, ((IP_ADDRESS, 2),), path="docs/f4 page.md",
            output=("on a changed line: IP address, f4 page.md:2",), baseline=("IP address\tf4 page.md\t1\tW0",),
            base=(("docs/f4 page.md", f"Server 192.0.2.18 {MARKER}\nText\n"),
                  (BASELINE, FIXTURE_BASELINE + "IP address\tf4 page.md\t1\tW0\n"))),
    Fixture("F5", "--base: an edit not yet committed counts as changed",
            f"Server 192.0.2.19 {MARKER}\nText\n", 1, ((IP_ADDRESS, 2),),
            output=("on a changed line: IP address, f5.md:2",), baseline=("IP address\tf5.md\t1\tW0",),
            base=(("docs/f5.md", f"Server 192.0.2.19 {MARKER}\nText\n"),
                  (BASELINE, FIXTURE_BASELINE + "IP address\tf5.md\t1\tW0\n")),
            edits=(("docs/f5.md", f"Server gone {MARKER}\nText 198.51.100.24\n"),)),
    Fixture("F6", "--base: every line of a page not yet added to git counts as changed",
            f"Anchor {MARKER}\n", 1, ((IP_ADDRESS, 1, "f6.md"),), path="docs/f6-anchor.md",
            output=("on a changed line: IP address, f6.md:1",), baseline=("IP address\tf6.md\t1\tW0",),
            base=((BASELINE, FIXTURE_BASELINE + "IP address\tf6.md\t1\tW0\n"),),
            edits=(("docs/f6.md", f"Server 192.0.2.20 {MARKER}\n"),)),
    Fixture("R1", "--base: a line added to the drift baseline fails", f"Plain {MARKER}\n", 1,
            output=("drift list grew: scripts/drift-baseline.txt line 4",),
            files=(("scripts/drift-baseline.txt", DRIFT_BASELINE_TEXT + "routes\tapi/two.md\tGET /v1/two\n"),),
            base=(("scripts/drift-baseline.txt", DRIFT_BASELINE_TEXT),)),
    Fixture("R2", "--base: a line added to the pending list fails", f"Plain {MARKER}\n", 1,
            output=("drift list grew: scripts/drift-pending.txt line 3",),
            files=(("scripts/drift-pending.txt", DRIFT_PENDING_TEXT + "api/two.md\tW9\n"),),
            base=(("scripts/drift-pending.txt", DRIFT_PENDING_TEXT),)),
    Fixture("R4", "--base: a pending entry hidden after a CR in a comment line fails", f"Plain {MARKER}\n", 1,
            output=("drift list grew: scripts/drift-pending.txt line 4",),
            files=(("scripts/drift-pending.txt", DRIFT_PENDING_TEXT + "# hidden\rapi/two.md\tW9\n"),),
            base=(("scripts/drift-pending.txt", DRIFT_PENDING_TEXT),)),
    Fixture("R3", "--base: a changed totals line and a removed line pass", f"Plain {MARKER}\n",
            output=("within baseline",),
            files=(("scripts/drift-baseline.txt", "# report\tpage\titem\n# totals\tmappings=2\n"),),
            base=(("scripts/drift-baseline.txt", DRIFT_BASELINE_TEXT),)),
    Fixture("K1", "--build: unresolvable links fail the strict build, their targets unprinted",
            f"# K1\n\n[mail](person@{MARKER}.invalid) and [env]({MARKER}-staging.invalid/x)\n", 1,
            output=("k1.md: unresolved link", "build: mkdocs exit 1, 2 warning(s)"),
            files=(("mkdocs.yml", BUILD_SITE),), build=True),
    Fixture("K2", "--build: a page left out of nav and an unknown anchor, unprinted",
            f"# K2\n\n{MARKER}\n", 1, output=("k2.md: omitted file", "index.md: unknown anchor"),
            files=(("mkdocs.yml", BUILD_SITE + "nav:\n  - index.md\n"),
                   ("docs/index.md", f"# Home\n\n[k2](k2.md#{MARKER})\n")), build=True),
    Fixture("K4", "--build: a narrow COLUMNS does not wrap mkdocs' warnings past the parser",
            f"# K4\n\n[mail](person@{MARKER}.invalid) and [env]({MARKER}-staging.invalid/x)\n", 1,
            output=("k4.md: unresolved link", "build: mkdocs exit 1, 2 warning(s)"),
            files=(("mkdocs.yml", BUILD_SITE),), build=True, environment=(("COLUMNS", "40"), ("LINES", "10"))),
    Fixture("K3", "--build: a clean build passes", f"# K3\n\nPlain {MARKER}\n",
            output=("build: mkdocs exit 0, 0 warning(s)",), files=(("mkdocs.yml", BUILD_SITE),), build=True),
    Fixture("G1", "--base: a line deleted inside a mermaid block counts for the block (a swap between two blocks)",
            SWAP_AFTER, 1, ((MERMAID, 6),), output=("on a changed line: mermaid does not parse, g1.md:6",),
            baseline=("mermaid does not parse\tg1.md\t1\tW0",),
            base=(("docs/g1.md", SWAP_BEFORE), (BASELINE, FIXTURE_BASELINE + "mermaid does not parse\tg1.md\t1\tW0\n"))),
    Fixture("G2", "a NUL byte in a text file stops the run", f"Plain {MARKER}\nNul \x00 here\n", 2,
            output=("g2.md:2: a NUL byte; a text file must not hold one",)),
    Fixture("G3", "--base: a changed line on a page git would diff as binary",
            f"Server gone {MARKER}\nText 198.51.100.25\n", 1, ((IP_ADDRESS, 2),),
            output=("on a changed line: IP address, g3.md:2",), baseline=("IP address\tg3.md\t1\tW0",),
            files=((".git/info/attributes", "*.md -diff\n"),),
            base=(("docs/g3.md", f"Server 192.0.2.21 {MARKER}\nText\n"), (".git/info/attributes", "*.md -diff\n"),
                  (BASELINE, FIXTURE_BASELINE + "IP address\tg3.md\t1\tW0\n"))),
]


def run_fixture(fixture: Fixture) -> tuple[int, str]:
    """Builds the fixture's almanac as a git repository in a temporary directory and runs main() on it,
    capturing the output. A fake helper is written beside the almanac, never inside it."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "almanac"
        root.mkdir()
        fixture_git(root, "init", "-q")
        defaults = {"mkdocs.yml": FIXTURE_SITE, ALLOWLIST: FIXTURE_ALLOW,
                    BASELINE: FIXTURE_BASELINE + "".join(line + "\n" for line in fixture.baseline)}
        arguments = ["--root", str(root)] + (["--build", str(Path(directory) / "site")] if fixture.build else [])
        if fixture.base is not None:
            write_files(root, {**defaults, BASELINE: FIXTURE_BASELINE, **dict(fixture.base)})
            fixture_git(root, "add", "-A")
            fixture_git(root, "commit", "-q", "-m", "base")
            arguments += ["--base", fixture.base_ref or fixture_git(root, "rev-parse", "HEAD").strip()]
        write_files(root, {**defaults, fixture.file: fixture.text, **dict(fixture.files)})
        fixture_git(root, "add", "-A")
        if fixture.base is not None:
            fixture_git(root, "commit", "-q", "--allow-empty", "-m", "head")
        if not fixture.staged:
            fixture_git(root, "rm", "-q", "--cached", "--", fixture.file)
        for path, text in fixture.edits:
            (root / path).write_text(text, encoding="utf-8")
        helper = None
        if fixture.helper:
            fake = Path(directory) / "fake-helper.py"
            fake.write_text(fixture.helper, encoding="utf-8")
            helper = [sys.executable, "-I", str(fake)]
        captured = io.StringIO()
        saved = {name: os.environ.get(name) for name, _ in fixture.environment}
        os.environ.update(dict(fixture.environment))
        try:
            with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
                code = main(arguments, helper)
        finally:
            for name, value in saved.items():
                os.environ.pop(name) if value is None else os.environ.__setitem__(name, value)
        return code, captured.getvalue()


def fixture_git(root: Path, *arguments: str) -> str:
    return subprocess.run([*FIXTURE_GIT, "-C", str(root), *arguments], check=True, capture_output=True,
                          encoding="utf-8").stdout


def write_files(root: Path, files: dict[str, str | None]) -> None:
    """Replaces the tree's files (all but .git) with these; a file given None is left out."""
    for path in sorted(root.rglob("*"), reverse=True):
        if ".git" not in path.relative_to(root).parts:
            path.unlink() if path.is_file() else path.rmdir()
    for path, text in files.items():
        if text is not None:
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(text, encoding="utf-8")


def reported_findings(output: str) -> list[tuple[str, int, str]]:
    findings = []
    for line in output.splitlines():
        page, separator, rest = line.partition(":")
        number, separator_two, rule = rest.partition(": ")
        if separator and separator_two and number.isdigit() and rule in RULES:
            findings.append((page, int(number), rule))
    return sorted(findings)


def check_fixture(fixture: Fixture, code: int, output: str) -> list[str]:
    expected = sorted((item[2] if len(item) > 2 else fixture.page, item[1], item[0]) for item in fixture.findings)
    problems = []
    if code != fixture.exit_code:
        problems.append(f"exit {code}, expected {fixture.exit_code}")
    if reported_findings(output) != expected:
        problems.append(f"findings {reported_findings(output)}, expected {expected}")
    problems.extend(f"no line containing '{text}'" for text in fixture.output if text not in output)
    return problems


def self_check() -> int:
    """Runs every fixture, isolated from the user's and the system's git configuration."""
    os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
    os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
    failures = 0
    leaking = []
    for fixture in FIXTURES:
        code, output = run_fixture(fixture)
        if MARKER in output:
            leaking.append(fixture.name)
        problems = check_fixture(fixture, code, output)
        if problems:
            failures += 1
            print(f"FAIL {fixture.name}: {fixture.title}: {'; '.join(problems)}")
        else:
            print(f"PASS {fixture.name}: {fixture.title}")
    if leaking:
        failures += 1
        print(f"FAIL O1: no marker in any output: it appeared for {', '.join(leaking)}")
    else:
        print("PASS O1: no marker in any output, for every fixture")
    total = len(FIXTURES) + 1
    print(f"self-check: {total} fixtures, {total - failures} passed, {failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
