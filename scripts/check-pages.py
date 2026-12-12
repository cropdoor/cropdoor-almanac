#!/usr/bin/env python3
"""The almanac's page check (W spec section 4.3).

Scans docs/**/*.md, README.md and mkdocs.yml for:
  - a fence labelled with anything but mermaid;
  - an email shape outside the reserved example domains;
  - a phone shape, a GUID, an IP address;
  - a loopback, tunnel or environment host. The host rule is default-deny: a host passes only
    when it is the almanac's own address (mkdocs.yml site_url) or on scripts/page-check-allow.txt;
  - a mermaid block that does not parse (scripts/mermaid-parse.mjs, under Node).

Findings are counted per (page, rule) and compared with scripts/page-check-baseline.txt, whose
lines read "rule <tab> page <tab> count <tab> removing part". A PR may only lower a count or
remove a line.

The almanac is public, and so are its CI logs. This script prints a rule, a page and a line
number, never the text it matched.

Usage: python3 scripts/check-pages.py [--self-check] [--root <almanac root>]
Exit:  0 within the baseline (or every self-check fixture passes);
       1 a finding beyond the baseline (or a self-check fixture fails);
       2 cannot run.
"""
import argparse
import contextlib
import io
import ipaddress
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
HELPER = SCRIPT_DIR / "mermaid-parse.mjs"
NODE_MODULES = SCRIPT_DIR / "node_modules"
BASELINE = "scripts/page-check-baseline.txt"
ALLOWLIST = "scripts/page-check-allow.txt"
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
RULES = (LABELLED_FENCE, EMAIL, PHONE, GUID, IP_ADDRESS, LOOPBACK, TUNNEL, ENVIRONMENT, MERMAID)

FENCE_OPEN = re.compile(r"^(?P<indent>[ \t]*)(?P<marks>`{3,}|~{3,})(?P<info>.*)$")
FENCE_CLOSE = re.compile(r"^[ \t]*(?P<marks>`{3,}|~{3,})[ \t]*$")

PLACEHOLDER = r"<[\w.-]*>|\{[\w.-]*\}|\$\{[\w.-]*\}"
URL = re.compile(
    r"[A-Za-z][A-Za-z0-9+.-]*://"
    r"(?:[^\s/?#@<>()\[\]`'\"]*@)?"
    rf"(?P<host>\[[0-9A-Fa-f:.]+\]|(?:[A-Za-z0-9._~%-]|{PLACEHOLDER})+)"
    rf"(?::(?:\d+|{PLACEHOLDER}))?")
URL_PATH = re.compile(r"/[^\s?#<>()\[\]`'\"]*")
EMAIL_SHAPE = re.compile(
    r"(?<![\w.%+-])[A-Za-z0-9._%+-]+@"
    r"(?P<domain>[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})(?![\w-])")
EXAMPLE_DOMAINS = ("example.com", "example.org", "example.net")
IPV4 = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?!\w|\.\d)")
IPV6_CANDIDATE = re.compile(r"(?<![\w:.])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?![\w:])")
GUID_SHAPE = re.compile(
    r"(?<![0-9A-Za-z])[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
    r"(?![0-9A-Za-z])")
BARE_HOST = re.compile(
    r"(?<![\w.@%+-])(?P<host>[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+|(?i:localhost))(?![\w-])")
BARE_HOST_LABELS = frozenset(
    ("com", "net", "org", "io", "dev", "app", "co", "cloud", "ai", "gh", "invalid", "local", "localhost"))
JAVA_PACKAGE_ROOTS = frozenset(("com", "org", "net", "io"))
TUNNEL_SUFFIXES = (
    "ngrok-free.app", "ngrok-free.dev", "ngrok.app", "ngrok.dev", "ngrok.io",
    "trycloudflare.com", "loca.lt")
HOST_NAME = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+")
HELPER_LINE = re.compile(r"(?P<page>[^:\s]+):(?P<line>\d+): mermaid does not parse( \(block line \d+\))?")
SITE_URL = re.compile(r"^site_url:[ \t]*['\"]?(?P<url>[^'\"\s#]+)", re.MULTILINE)
PHONE_SHAPE = re.compile(
    r"(?<![\w+])(?<!\d[ -])\+\d(?:[ -]?\d){9,14}(?![ -]?\d)(?!\w)"
    r"|(?<![\w.+-])(?<!\d[ -])0[2-5](?:[ -]?\d){8}(?![ -]?\d)(?!\w)")


class CannotRun(Exception):
    """A reason to exit 2. Its message is composed here and never quotes page text."""


@dataclass(frozen=True, order=True)
class Finding:
    page: str
    line: int
    rule: str


@dataclass(frozen=True)
class MermaidBlock:
    page: str
    line: int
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


def main(argv: list[str] | None = None, helper: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="check-pages.py",
        usage="python3 scripts/check-pages.py [--self-check] [--root <almanac root>]")
    parser.add_argument("--self-check", action="store_true")
    parser.add_argument("--root")
    args = parser.parse_args(argv)
    if args.self_check:
        return self_check()
    root = Path(args.root).resolve() if args.root else SCRIPT_DIR.parent
    try:
        return run(root, helper)
    except CannotRun as reason:
        print(f"cannot run: {reason}")
    except Exception as ex:
        print(f"cannot run: unexpected {type(ex).__name__}")
    return 2


def run(root: Path, helper: list[str] | None) -> int:
    pages = list_pages(root)
    context = read_context(root)
    baseline = read_baseline(root)
    findings: list[Finding] = []
    blocks: list[MermaidBlock] = []
    for page, name in pages:
        page_findings, page_blocks = scan_text(page, read_text(root, name), context)
        findings.extend(page_findings)
        blocks.extend(page_blocks)
    print(f"pages: {len(pages)} scanned")
    findings.extend(parse_mermaid(blocks, helper))
    for host, prefix in context.allow:
        if (host, prefix) not in context.used:
            print(f"allowlist: unused {host}{prefix}")
    return compare(findings, baseline, {page for page, _ in pages})


def list_pages(root: Path) -> list[tuple[str, str]]:
    """Each page's name (relative to docs/, or to the root outside it) and its path from the root."""
    docs = root / "docs"
    if not docs.is_dir():
        raise CannotRun("no docs/ directory under the root")
    pages = [(path.relative_to(docs).as_posix(), path.relative_to(root).as_posix())
             for path in sorted(docs.rglob("*.md"))]
    if not pages:
        raise CannotRun("no pages under docs/")
    pages.extend((name, name) for name in ("README.md", "mkdocs.yml") if (root / name).is_file())
    return pages


def read_text(root: Path, name: str) -> str:
    try:
        return (root / name).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as ex:
        raise CannotRun(f"{name}: unreadable ({type(ex).__name__})") from None


def scan_text(page: str, text: str, context: Context) -> tuple[list[Finding], list[MermaidBlock]]:
    """Tracks ``` and ~~~ fences at any indentation; every line, fenced or not, is scanned for values.

    A fence closes on the same character, with at least as many marks and no info string. An
    opening fence with any info string but "mermaid" is a labelled fence. Mermaid bodies are kept,
    with the fence's indentation removed, for the parse.
    """
    findings: list[Finding] = []
    blocks: list[MermaidBlock] = []

    def finish(fence: Fence) -> None:
        if fence.info == "mermaid":
            blocks.append(MermaidBlock(page, fence.line, "\n".join(fence.body)))

    fence: Fence | None = None
    for number, line in enumerate(text.splitlines(), 1):
        try:
            if fence is None:
                fence = open_fence(line, number)
                if fence is not None and fence.info not in ("", "mermaid"):
                    findings.append(Finding(page, number, LABELLED_FENCE))
            elif closes(fence, line):
                finish(fence)
                fence = None
            else:
                fence.body.append(line[min(fence.indent, len(line) - len(line.lstrip(" \t"))):])
            findings.extend(scan_values(page, number, line, context))
        except Exception as ex:
            raise CannotRun(f"{page}:{number}: {type(ex).__name__} while scanning") from None
    if fence is not None:
        finish(fence)
    return findings, blocks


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

    The order: a URL's scheme and host (its path stays for the later steps), an email, a bare IPv4
    address, a bare IPv6 address, a bare host, then a GUID and a phone on what remains.
    """
    steps = (
        (URL, lambda match: judge_url(match, line, context)),
        (EMAIL_SHAPE, judge_email),
        (IPV4, judge_ip),
        (IPV6_CANDIDATE, judge_ip),
        (BARE_HOST, lambda match: judge_bare_host(match, line, context)),
        (GUID_SHAPE, lambda match: GUID),
        (PHONE_SHAPE, lambda match: PHONE),
    )
    work = line
    findings = []
    for pattern, judge in steps:
        spans = []
        for match in pattern.finditer(work):
            rule = judge(match)
            if rule is not None:
                spans.append(match.span())
                if rule:
                    findings.append(Finding(page, number, rule))
        for start, end in spans:
            work = work[:start] + "\0" * (end - start) + work[end:]
    return findings


def judge_url(match: re.Match[str], line: str, context: Context) -> str:
    host = match["host"].lower()
    literal = host[1:-1] if host.startswith("[") else host
    try:
        return ip_rule(ipaddress.ip_address(literal))
    except ValueError:
        if host.startswith("["):
            return ENVIRONMENT
    return classify_host(host.rstrip("."), line, match.end(), context)


def judge_email(match: re.Match[str]) -> str:
    return "" if within(match["domain"].lower(), EXAMPLE_DOMAINS) else EMAIL


def judge_ip(match: re.Match[str]) -> str | None:
    """Any candidate that ipaddress accepts, except a bare "::"."""
    if match[0] == "::":
        return None
    try:
        return ip_rule(ipaddress.ip_address(match[0]))
    except ValueError:
        return None


def ip_rule(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    return LOOPBACK if address.is_loopback or address.is_unspecified else IP_ADDRESS


def judge_bare_host(match: re.Match[str], line: str, context: Context) -> str | None:
    """A dotted token is a host when its last label is on BARE_HOST_LABELS and it is no Java package.
    A lone localhost is a host too (gap 2: the local webhook recipe's localhost:8080)."""
    labels = match["host"].lower().split(".")
    if labels[-1] not in BARE_HOST_LABELS or (labels[0] in JAVA_PACKAGE_ROOTS and len(labels) >= 3):
        return None
    return classify_host(".".join(labels), line, match.end(), context)


def classify_host(host: str, line: str, end: int, context: Context) -> str:
    """Loopback, then tunnel, then the almanac's own address, then the allowlist; anything else is
    an environment host. An allowlist prefix matches the path after the host only at a / boundary."""
    if host == "localhost" or host.endswith((".localhost", ".local")):
        return LOOPBACK
    if within(host, TUNNEL_SUFFIXES):
        return TUNNEL
    if host == context.own_host:
        return ""
    path_match = URL_PATH.match(line, end)
    path = path_match[0] if path_match else ""
    for allowed, prefix in context.allow:
        if host == allowed and (not prefix or path == prefix or path.startswith(prefix + "/")):
            context.used.add((allowed, prefix))
            return ""
    return ENVIRONMENT


def within(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def read_context(root: Path) -> Context:
    """The almanac's own host, from mkdocs.yml's site_url, and the allowlist's entries."""
    site = SITE_URL.search(read_text(root, "mkdocs.yml"))
    own = URL.match(site["url"]) if site else None
    if own is None:
        raise CannotRun("mkdocs.yml: no site_url with a host")
    allow = []
    for number, fields in read_tab_file(root, ALLOWLIST):
        host, slash, prefix = fields[0].partition("/")
        if (len(fields) != 3 or not HOST_NAME.fullmatch(host.lower()) or not fields[1] or not fields[2]
                or (slash and (not prefix or prefix.endswith("/") or "//" in prefix))):
            raise CannotRun(f"{ALLOWLIST}:{number}: malformed line "
                            "(host or host/path-prefix <tab> kind <tab> where it is linked)")
        allow.append((host.lower(), "/" + prefix if slash else ""))
    return Context(own_host=own["host"].lower().rstrip("."), allow=allow, used=set())


def read_baseline(root: Path) -> dict[tuple[str, str], int]:
    """Reads "rule <tab> page <tab> count <tab> removing part" lines, keyed by (page, rule)."""
    baseline: dict[tuple[str, str], int] = {}
    for number, fields in read_tab_file(root, BASELINE):
        if (len(fields) != 4 or fields[0] not in RULES or not fields[1]
                or not fields[2].isdigit() or int(fields[2]) < 1 or not fields[3]):
            raise CannotRun(f"{BASELINE}:{number}: malformed line "
                            "(rule <tab> page <tab> count <tab> removing part)")
        key = (fields[1], fields[0])
        if key in baseline:
            raise CannotRun(f"{BASELINE}:{number}: repeats a rule and page")
        baseline[key] = int(fields[2])
    return baseline


def read_tab_file(root: Path, name: str) -> list[tuple[int, list[str]]]:
    """Each line's number and tab-separated fields; '#' starts a comment."""
    if not (root / name).is_file():
        raise CannotRun(f"{name}: missing")
    return [(number, [field.strip() for field in line.split("\t")])
            for number, line in enumerate(read_text(root, name).splitlines(), 1)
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
        failures = [HELPER_LINE.fullmatch(line) for line in result.stdout.splitlines()]
        sent = {(block.page, block.line) for block in blocks}
        if (result.returncode not in (0, 1) or result.stderr.strip() or not all(failures)
                or any((failure["page"], int(failure["line"])) not in sent for failure in failures)
                or (result.returncode == 1) != bool(failures)):
            raise CannotRun(f"the mermaid helper failed (exit {result.returncode})")
    print(f"mermaid: {len(blocks) - len(failures)} parsed, {len(failures)} failed")
    return [Finding(failure["page"], int(failure["line"]), MERMAID) for failure in failures]


def compare(findings: list[Finding], baseline: dict[tuple[str, str], int], present: set[str]) -> int:
    """Lists every finding of a (page, rule) above its baseline count, then what got better."""
    counts = Counter((finding.page, finding.rule) for finding in findings)
    beyond = {key for key, count in counts.items() if count > baseline.get(key, 0)}
    for finding in sorted(findings):
        if (finding.page, finding.rule) in beyond:
            print(f"{finding.page}:{finding.line}: {finding.rule}")
    for page, rule in sorted(beyond):
        print(f"beyond the baseline: {rule}, {page}: {counts[(page, rule)]} found, "
              f"baseline {baseline.get((page, rule), 0)}")
    for (page, rule), allowed in sorted(baseline.items()):
        if page not in present:
            print(f"fixed: remove: {rule}, {page}: the page is gone; remove the line")
        elif counts[(page, rule)] < allowed:
            print(f"fixed: lower: {rule}, {page}: {counts[(page, rule)]} found, baseline {allowed}")
    print(f"baseline: {len(baseline)} line(s)")
    if beyond:
        print(f"{sum(counts[key] for key in beyond)} finding(s) on {len(beyond)} rule and page "
              "pair(s) beyond the baseline")
        return 1
    print("within baseline")
    return 0


@dataclass(frozen=True)
class Fixture:
    """One self-check case: a page (docs/<name>.md) holding text, the exit and findings it must give,
    and optional output it must contain, baseline lines and a fake mermaid helper's Python source."""
    name: str
    title: str
    text: str
    exit_code: int = 0
    findings: tuple[tuple[str, int], ...] = ()
    output: tuple[str, ...] = ()
    baseline: tuple[str, ...] = ()
    helper: str = ""

    @property
    def page(self) -> str:
        return f"{self.name.lower()}.md"


FIXTURE_SITE = "site_url: https://almanac.example.org/\n"
FIXTURE_ALLOW = "# fixture allowlist\ngit.example.org/acme\tfixture code host\tn5.md\n"
FIXTURE_BASELINE = "# rule <tab> page <tab> count <tab> removing part\n"
FENCED_PYTHON = f"```python\nprint('{MARKER}')\n```\n"
MERMAID_BLOCK = f"```mermaid\nflowchart TD\n  A[{MARKER}] --> B\n```\n"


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
            f"See https://git.example.org/acme{MARKER}/repo\n", 1, ((ENVIRONMENT, 1),)),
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
    Fixture("N4", "the almanac's own address, from site_url", f"Home https://almanac.example.org/{MARKER}/\n"),
    Fixture("N5", "an allowlisted host under its prefix", f"Code https://git.example.org/acme/{MARKER}\n"),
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
    Fixture("O4", "a lower count prints fixed: lower", FENCED_PYTHON, output=("fixed: lower",),
            baseline=("labelled fence\to4.md\t2\tW0",)),
    Fixture("O5", "a baseline line for a missing page prints fixed: remove", f"Plain {MARKER}\n",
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
            output=("allowlist: unused git.example.org/acme",)),
]


def run_fixture(fixture: Fixture) -> tuple[int, str]:
    """Builds the fixture's almanac in a temporary directory and runs main() on it, capturing the output.
    A fake helper is written beside the almanac, never inside it."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "almanac"
        (root / "docs").mkdir(parents=True)
        (root / "scripts").mkdir()
        (root / "mkdocs.yml").write_text(FIXTURE_SITE, encoding="utf-8")
        (root / ALLOWLIST).write_text(FIXTURE_ALLOW, encoding="utf-8")
        (root / BASELINE).write_text(
            FIXTURE_BASELINE + "".join(line + "\n" for line in fixture.baseline), encoding="utf-8")
        (root / "docs" / fixture.page).write_text(fixture.text, encoding="utf-8")
        helper = None
        if fixture.helper:
            fake = Path(directory) / "fake-helper.py"
            fake.write_text(fixture.helper, encoding="utf-8")
            helper = [sys.executable, "-I", str(fake)]
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            code = main(["--root", str(root)], helper)
        return code, captured.getvalue()


def reported_findings(output: str) -> list[tuple[str, int, str]]:
    findings = []
    for line in output.splitlines():
        page, separator, rest = line.partition(":")
        number, separator_two, rule = rest.partition(": ")
        if separator and separator_two and number.isdigit() and rule in RULES:
            findings.append((page, int(number), rule))
    return sorted(findings)


def check_fixture(fixture: Fixture, code: int, output: str) -> list[str]:
    expected = sorted((fixture.page, line, rule) for rule, line in fixture.findings)
    problems = []
    if code != fixture.exit_code:
        problems.append(f"exit {code}, expected {fixture.exit_code}")
    if reported_findings(output) != expected:
        problems.append(f"findings {reported_findings(output)}, expected {expected}")
    problems.extend(f"no line containing '{text}'" for text in fixture.output if text not in output)
    return problems


def self_check() -> int:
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
