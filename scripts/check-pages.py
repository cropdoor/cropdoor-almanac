#!/usr/bin/env python3
"""The almanac's page check (W spec section 4.3).

Scans docs/**/*.md, README.md and mkdocs.yml for:
  - a fence labelled with anything but mermaid;
  - an email shape outside the reserved example domains;
  - a phone shape, a GUID, an IP address;
  - a loopback, tunnel or environment host. The host rule is default-deny: a host passes only
    when it is the almanac's own address (mkdocs.yml site_url) or on scripts/page-check-allow.txt;
  - a mermaid block that does not parse (scripts/mermaid-parse.mjs, under Node).

Findings are counted per (rule, page) and compared with scripts/page-check-baseline.txt, whose
lines read "rule <tab> page <tab> count <tab> removing part". A PR may only lower a count or
remove a line.

The almanac is public, and so are its CI logs. This script prints a rule, a page and a line
number, never the text it matched.

Usage: python3 scripts/check-pages.py [--self-check] [--root <almanac root>]
Exit:  0 within the baseline (or every self-check fixture passes);
       1 a finding beyond the baseline (or a self-check fixture fails);
       2 cannot run.
"""
from __future__ import annotations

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
from dataclasses import dataclass, field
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
HEX_GROUP = r"[0-9A-Fa-f]{1,4}"
IPV6 = re.compile(
    rf"(?<![0-9A-Za-z:.])(?:{HEX_GROUP}(?::{HEX_GROUP}){{7}}"
    rf"|(?:{HEX_GROUP}(?::{HEX_GROUP}){{0,6}})?::(?:{HEX_GROUP}(?::{HEX_GROUP}){{0,6}})?)"
    r"(?![0-9A-Za-z:])")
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


@dataclass(frozen=True)
class Finding:
    rule: str
    page: str
    line: int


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
    body: list[str] = field(default_factory=list)


@dataclass
class Context:
    own_host: str
    allow: list[tuple[str, str]] = field(default_factory=list)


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
        return 2


def run(root: Path, helper: list[str] | None) -> int:
    pages = list_pages(root)
    context = read_context(root)
    baseline = read_baseline(root)
    findings: list[Finding] = []
    blocks: list[MermaidBlock] = []
    for page, path in pages:
        page_findings, page_blocks = scan_file(page, path, context)
        findings.extend(page_findings)
        blocks.extend(page_blocks)
    print(f"pages: {len(pages)} scanned")
    findings.extend(parse_mermaid(blocks, helper))
    return compare(findings, baseline, {page for page, _ in pages})


def list_pages(root: Path) -> list[tuple[str, Path]]:
    docs = root / "docs"
    if not docs.is_dir():
        raise CannotRun("no docs/ directory under the root")
    pages = [(path.relative_to(docs).as_posix(), path) for path in sorted(docs.rglob("*.md"))]
    if not pages:
        raise CannotRun("no pages under docs/")
    for name in ("README.md", "mkdocs.yml"):
        if (root / name).is_file():
            pages.append((name, root / name))
    return pages


def scan_file(page: str, path: Path, context: Context) -> tuple[list[Finding], list[MermaidBlock]]:
    position = {"line": 0}
    try:
        return scan_text(page, path.read_text(encoding="utf-8"), context, position)
    except Exception as ex:
        raise CannotRun(f"{page}:{position['line']}: {type(ex).__name__} while scanning") from None


def scan_text(page: str, text: str, context: Context,
              position: dict[str, int]) -> tuple[list[Finding], list[MermaidBlock]]:
    """Tracks ``` and ~~~ fences at any indentation; every line, fenced or not, is scanned for values.

    A fence closes on the same character, with at least as many marks and no info string. An
    opening fence with any info string but "mermaid" is a labelled fence. Mermaid bodies are kept,
    with the fence's indentation removed, for the parse.
    """
    findings: list[Finding] = []
    blocks: list[MermaidBlock] = []
    fence: Fence | None = None
    for number, line in enumerate(text.splitlines(), 1):
        position["line"] = number
        if fence is None:
            fence = open_fence(line, number)
            if fence is not None and fence.info not in ("", "mermaid"):
                findings.append(Finding(LABELLED_FENCE, page, number))
        elif closes(fence, line):
            if fence.info == "mermaid":
                blocks.append(MermaidBlock(page, fence.line, "\n".join(fence.body)))
            fence = None
        else:
            fence.body.append(line[min(fence.indent, len(line) - len(line.lstrip(" \t"))):])
        findings.extend(scan_values(page, number, line, context))
    if fence is not None and fence.info == "mermaid":
        blocks.append(MermaidBlock(page, fence.line, "\n".join(fence.body)))
    return findings, blocks


def open_fence(line: str, number: int) -> Fence | None:
    opening = FENCE_OPEN.match(line)
    if opening is None or (opening["marks"][0] == "`" and "`" in opening["info"]):
        return None
    return Fence(opening["marks"][0], len(opening["marks"]), len(opening["indent"]), number,
                 opening["info"].strip())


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
        (IPV6, judge_ip),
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
                    findings.append(Finding(rule, page, number))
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
    path = URL_PATH.match(line, match.end())
    return classify_host(host.rstrip("."), path[0] if path else "", context)


def judge_email(match: re.Match[str]) -> str:
    domain = match["domain"].lower()
    if any(domain == example or domain.endswith("." + example) for example in EXAMPLE_DOMAINS):
        return ""
    return EMAIL


def judge_ip(match: re.Match[str]) -> str | None:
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
    path = URL_PATH.match(line, match.end())
    return classify_host(".".join(labels), path[0] if path else "", context)


def classify_host(host: str, path: str, context: Context) -> str:
    """Loopback, then tunnel, then the almanac's own address, then the allowlist; anything else is
    an environment host. An allowlist prefix matches only at a / boundary."""
    if host == "localhost" or host.endswith((".localhost", ".local")):
        return LOOPBACK
    if any(host == suffix or host.endswith("." + suffix) for suffix in TUNNEL_SUFFIXES):
        return TUNNEL
    if host == context.own_host:
        return ""
    for allowed, prefix in context.allow:
        if host == allowed and (not prefix or path == prefix or path.startswith(prefix + "/")):
            return ""
    return ENVIRONMENT


def read_context(root: Path) -> Context:
    """The almanac's own host, from mkdocs.yml's site_url, and the allowlist's entries."""
    try:
        site = SITE_URL.search((root / "mkdocs.yml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as ex:
        raise CannotRun(f"mkdocs.yml: unreadable ({type(ex).__name__})") from None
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
    return Context(own_host=own["host"].lower().rstrip("."), allow=allow)


def read_baseline(root: Path) -> dict[tuple[str, str], int]:
    """Reads "rule <tab> page <tab> count <tab> removing part" lines; '#' starts a comment."""
    baseline: dict[tuple[str, str], int] = {}
    for number, fields in read_tab_file(root, BASELINE):
        if (len(fields) != 4 or fields[0] not in RULES or not fields[1]
                or not fields[2].isdigit() or int(fields[2]) < 1 or not fields[3]):
            raise CannotRun(f"{BASELINE}:{number}: malformed line "
                            "(rule <tab> page <tab> count <tab> removing part)")
        key = (fields[0], fields[1])
        if key in baseline:
            raise CannotRun(f"{BASELINE}:{number}: repeats a rule and page")
        baseline[key] = int(fields[2])
    return baseline


def read_tab_file(root: Path, name: str) -> list[tuple[int, list[str]]]:
    path = root / name
    if not path.is_file():
        raise CannotRun(f"{name}: missing")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as ex:
        raise CannotRun(f"{name}: unreadable ({type(ex).__name__})") from None
    return [(number, [field.strip() for field in line.split("\t")])
            for number, line in enumerate(lines, 1)
            if line.strip() and not line.lstrip().startswith("#")]


def parse_mermaid(blocks: list[MermaidBlock], helper: list[str] | None) -> list[Finding]:
    """Hands every block to the Node helper and relays only lines of its fixed pattern.

    Any other stdout or stderr line, an exit other than 0 or 1, or a line naming a block that was
    not sent exits 2 without the helper's text: its messages could quote a block. A missing node or
    node_modules exits 2 too; the parse is never skipped.
    """
    if helper is None:
        node = shutil.which("node")
        if node is None or not (NODE_MODULES / "mermaid").is_dir() or not (NODE_MODULES / "jsdom").is_dir():
            raise CannotRun("cannot run the mermaid parse: run npm ci --prefix scripts")
        helper = [node, str(HELPER)]
    if not blocks:
        print("mermaid: 0 parsed, 0 failed")
        return []
    request = json.dumps([{"page": block.page, "line": block.line, "body": block.body} for block in blocks])
    try:
        result = subprocess.run(helper, input=request, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=600, check=False)
    except (OSError, subprocess.TimeoutExpired) as ex:
        raise CannotRun(f"the mermaid helper failed ({type(ex).__name__})") from None
    lines = result.stdout.splitlines()
    sent = {(block.page, block.line) for block in blocks}
    failures = [HELPER_LINE.fullmatch(line) for line in lines]
    if (result.returncode not in (0, 1) or result.stderr.strip() or not all(failures)
            or any((failure["page"], int(failure["line"])) not in sent for failure in failures)
            or (result.returncode == 1) != bool(failures)):
        raise CannotRun(f"the mermaid helper failed (exit {result.returncode})")
    print(f"mermaid: {len(blocks) - len(failures)} parsed, {len(failures)} failed")
    return [Finding(MERMAID, failure["page"], int(failure["line"])) for failure in failures]


def compare(findings: list[Finding], baseline: dict[tuple[str, str], int], present: set[str]) -> int:
    """Lists every finding of a (rule, page) above its baseline count, then what got better."""
    counts = Counter((finding.rule, finding.page) for finding in findings)
    beyond = {key for key, count in counts.items() if count > baseline.get(key, 0)}
    for finding in sorted(findings, key=lambda item: (item.page, item.line, item.rule)):
        if (finding.rule, finding.page) in beyond:
            print(f"{finding.page}:{finding.line}: {finding.rule}")
    for rule, page in sorted(beyond, key=lambda key: (key[1], key[0])):
        print(f"beyond the baseline: {rule}, {page}: {counts[(rule, page)]} found, "
              f"baseline {baseline.get((rule, page), 0)}")
    for (rule, page), allowed in sorted(baseline.items(), key=lambda item: (item[0][1], item[0][0])):
        if page not in present:
            print(f"fixed: remove: {rule}, {page}: the page is gone; remove the line")
        elif counts[(rule, page)] < allowed:
            print(f"fixed: lower: {rule}, {page}: {counts[(rule, page)]} found, baseline {allowed}")
    print(f"baseline: {len(baseline)} line(s)")
    if beyond:
        print(f"{sum(counts[key] for key in beyond)} finding(s) on {len(beyond)} rule and page "
              "pair(s) beyond the baseline")
        return 1
    print("within baseline")
    return 0


@dataclass(frozen=True)
class Fixture:
    name: str
    what: str
    pages: dict[str, str]
    exit_code: int
    findings: list[tuple[str, str, int]] | None = None
    output: tuple[str, ...] = ()
    baseline: tuple[str, ...] = ()
    fake_helper: bool = False


FIXTURE_SITE = "site_url: https://almanac.example.org/\n"
FIXTURE_ALLOW = "# fixture allowlist\ngit.example.org/acme\tfixture code host\tn5.md\n"
FIXTURE_BASELINE = "# rule <tab> page <tab> count <tab> removing part\n"
FAKE_HELPER = (
    "import sys\n"
    "sys.stdin.read()\n"
    "sys.stdout.buffer.write(b'\\xff not utf-8\\n')\n"
    "sys.stdout.flush()\n"
    "print('" + MARKER + " leaked block text')\n"
    "print('" + MARKER + " leaked block text', file=sys.stderr)\n"
    "sys.exit(1)\n")
FENCED_PYTHON = "```python\nprint('" + MARKER + "')\n```\n"


def found(rule: str, page: str, line: int = 1) -> list[tuple[str, str, int]]:
    return [(rule, page, line)]


FIXTURES = [
    Fixture("P1", "a fence labelled with a language",
            {"p1.md": FENCED_PYTHON}, 1, found(LABELLED_FENCE, "p1.md")),
    Fixture("P2", "a ~~~ fence with a label, indented inside a list",
            {"p2.md": "- step ZQXMARK\n\n    ~~~yaml\n    key: ZQXMARK\n    ~~~\n"},
            1, found(LABELLED_FENCE, "p2.md", 3)),
    Fixture("P3", "an email at a non-example domain",
            {"p3.md": "Mail ZQXMARK.ops@zqxmark-mail.invalid today.\n"}, 1, found(EMAIL, "p3.md")),
    Fixture("P4", "an E.164 phone, grouped",
            {"p4.md": "Call +233 22 222 2222 (ZQXMARK).\n"}, 1, found(PHONE, "p4.md")),
    Fixture("P5", "a national phone",
            {"p5.md": "Call 022 222 2222 (ZQXMARK).\n"}, 1, found(PHONE, "p5.md")),
    Fixture("P6", "a GUID",
            {"p6.md": "Id 00000000-0000-0000-0000-000000000000 ZQXMARK\n"}, 1, found(GUID, "p6.md")),
    Fixture("P7", "a bare non-loopback IPv4 address",
            {"p7.md": "Server 192.0.2.10 ZQXMARK\n"}, 1, found(IP_ADDRESS, "p7.md")),
    Fixture("P8", "localhost in a URL",
            {"p8.md": "Open http://localhost:8080/ZQXMARK\n"}, 1, found(LOOPBACK, "p8.md")),
    Fixture("P8b", "a bare localhost with a port, no scheme",
            {"p8b.md": "POST to localhost:8080/ZQXMARK\n"}, 1, found(LOOPBACK, "p8b.md")),
    Fixture("P9", "a bare loopback IP",
            {"p9.md": "Bind 127.0.0.1 ZQXMARK\n"}, 1, found(LOOPBACK, "p9.md")),
    Fixture("P10", "a .local host",
            {"p10.md": "Use ZQXMARK.local for the stand-in.\n"}, 1, found(LOOPBACK, "p10.md")),
    Fixture("P11", "a tunnel host",
            {"p11.md": "Set https://ZQXMARK.ngrok-free.app/hook\n"}, 1, found(TUNNEL, "p11.md")),
    Fixture("P12", "a URL host that is neither the almanac's own nor allowlisted",
            {"p12.md": "See https://ZQXMARK.invalid/page\n"}, 1, found(ENVIRONMENT, "p12.md")),
    Fixture("P13", "a look-alike organisation on the allowlisted code host (the / boundary)",
            {"p13.md": "See https://git.example.org/acmeZQXMARK/repo\n"}, 1, found(ENVIRONMENT, "p13.md")),
    Fixture("P14", "a flowchart with an unclosed bracket",
            {"p14.md": "```mermaid\nflowchart TD\n  A[ZQXMARK --> B\n```\n"}, 1, found(MERMAID, "p14.md")),
    Fixture("P14b", "an unknown diagram type, with the marker in the block",
            {"p14b.md": "```mermaid\nZQXMARKdiagram\n  A --> B\n```\n"}, 1, found(MERMAID, "p14b.md")),
    Fixture("P14c", "a sequence diagram deactivating an inactive participant named by the marker",
            {"p14c.md": "```mermaid\nsequenceDiagram\n  participant ZQXMARK\n  deactivate ZQXMARK\n```\n"},
            1, found(MERMAID, "p14c.md")),
    Fixture("P15", "a bare cloud-style hostname",
            {"p15.md": "Store ZQXMARK.cloudapp.invalid holds it.\n"}, 1, found(ENVIRONMENT, "p15.md")),
    Fixture("P16", "a bare IPv6 address",
            {"p16.md": "Server 2001:db8::10 ZQXMARK\n"}, 1, found(IP_ADDRESS, "p16.md")),
    Fixture("P17", "a URL whose host is a non-loopback IP (one finding)",
            {"p17.md": "Open http://198.51.100.7:8080/ZQXMARK\n"}, 1, found(IP_ADDRESS, "p17.md")),
    Fixture("N1", "a mermaid fence",
            {"n1.md": "```mermaid\nflowchart TD\n  A[ZQXMARK] --> B\n```\n"}, 0, []),
    Fixture("N2", "a language-less fence", {"n2.md": "```\npseudocode ZQXMARK\n```\n"}, 0, []),
    Fixture("N3", "an email at an example domain", {"n3.md": "Mail ZQXMARK@example.com\n"}, 0, []),
    Fixture("N4", "the almanac's own address, from site_url",
            {"n4.md": "Home https://almanac.example.org/ZQXMARK/\n"}, 0, []),
    Fixture("N5", "an allowlisted host under its prefix",
            {"n5.md": "Code https://git.example.org/acme/ZQXMARK\n"}, 0, []),
    Fixture("N6", "a CVE identifier", {"n6.md": "Fixed CVE-2026-0322222222 (ZQXMARK).\n"}, 0, []),
    Fixture("N7", "a card-shaped 16-digit number in four groups",
            {"n7.md": "Test card 4000 0222 2222 2222 (ZQXMARK).\n"}, 0, []),
    Fixture("N8", "a property key with .org. inside it",
            {"n8.md": "Key spring.ZQXMARK.org.enabled\n"}, 0, []),
    Fixture("N9", "a version number", {"n9.md": "Version 1.6.1 ZQXMARK\n"}, 0, []),
    Fixture("N10", "a Java package name", {"n10.md": "Package com.cropdoor.backend.app ZQXMARK\n"}, 0, []),
    Fixture("N11", "log.info", {"n11.md": "Call log.info ZQXMARK\n"}, 0, []),
    Fixture("N12", "index.md", {"n12.md": "See index.md ZQXMARK\n"}, 0, []),
    Fixture("N13", "check-pages.py", {"n13.md": "Run check-pages.py ZQXMARK\n"}, 0, []),
    Fixture("N14", "a permission code", {"n14.md": "Code `PLATFORM::FEE::DELETE` ZQXMARK\n"}, 0, []),
    Fixture("N15", "a time of day", {"n15.md": "At 09:30 or 12:45:00 ZQXMARK\n"}, 0, []),
    Fixture("O2", "a count above the baseline fails",
            {"o2.md": FENCED_PYTHON + "\n" + FENCED_PYTHON}, 1,
            [(LABELLED_FENCE, "o2.md", 1), (LABELLED_FENCE, "o2.md", 5)],
            baseline=("labelled fence\to2.md\t1\tW0",)),
    Fixture("O3", "a count equal to the baseline passes",
            {"o3.md": FENCED_PYTHON}, 0, [], ("within baseline",),
            baseline=("labelled fence\to3.md\t1\tW0",)),
    Fixture("O4", "a lower count prints fixed: lower",
            {"o4.md": FENCED_PYTHON}, 0, [], ("fixed: lower",),
            baseline=("labelled fence\to4.md\t2\tW0",)),
    Fixture("O5", "a baseline line for a missing page prints fixed: remove",
            {"o5.md": "Plain ZQXMARK\n"}, 0, [], ("fixed: remove",),
            baseline=("labelled fence\tgone.md\t1\tW0",)),
    Fixture("O6", "a malformed baseline line exits 2",
            {"o6.md": "Plain ZQXMARK\n"}, 2, None, ("page-check-baseline.txt:2",),
            baseline=("labelled fence\to6.md\tmany\tW0",)),
    Fixture("O7", "a loopback IP inside a URL counts once",
            {"o7.md": "Open http://127.0.0.1:8000/ZQXMARK\n"}, 1, found(LOOPBACK, "o7.md")),
    Fixture("O8", "an email's domain is not counted again as a host",
            {"o8.md": "Write to <ZQXMARK@ZQXMARK.invalid>.\n"}, 1, found(EMAIL, "o8.md")),
    Fixture("O9", "a helper line off the fixed pattern exits 2, without relaying it",
            {"o9.md": "```mermaid\nflowchart TD\n  A[ZQXMARK] --> B\n```\n"}, 2, None,
            ("the mermaid helper failed (exit 1)",), fake_helper=True),
]


def run_fixture(fixture: Fixture) -> tuple[int, str]:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "docs").mkdir()
        (root / "scripts").mkdir()
        (root / "mkdocs.yml").write_text(FIXTURE_SITE, encoding="utf-8")
        (root / ALLOWLIST).write_text(FIXTURE_ALLOW, encoding="utf-8")
        (root / BASELINE).write_text(
            FIXTURE_BASELINE + "".join(line + "\n" for line in fixture.baseline), encoding="utf-8")
        for page, text in fixture.pages.items():
            (root / "docs" / page).write_text(text, encoding="utf-8")
        helper = None
        if fixture.fake_helper:
            fake = root / "fake-helper.py"
            fake.write_text(FAKE_HELPER, encoding="utf-8")
            helper = [sys.executable, "-I", str(fake)]
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            try:
                code = main(["--root", str(root)], helper)
            except SystemExit as stop:
                code = stop.code if isinstance(stop.code, int) else 2
        return code, captured.getvalue()


def reported_findings(output: str) -> list[tuple[str, str, int]]:
    findings = []
    for line in output.splitlines():
        page, separator, rest = line.partition(":")
        number, separator_two, rule = rest.partition(": ")
        if separator and separator_two and number.isdigit() and rule in RULES:
            findings.append((rule, page, int(number)))
    return sorted(findings)


def check_fixture(fixture: Fixture, code: int, output: str) -> list[str]:
    problems = []
    if code != fixture.exit_code:
        problems.append(f"exit {code}, expected {fixture.exit_code}")
    if fixture.findings is not None and reported_findings(output) != sorted(fixture.findings):
        problems.append(f"findings {reported_findings(output)}, expected {sorted(fixture.findings)}")
    problems.extend(f"no line containing '{text}'" for text in fixture.output if text not in output)
    if MARKER in output:
        problems.append("the marker appears in the output")
    return problems


def self_check() -> int:
    failures = 0
    marker_seen = False
    for fixture in FIXTURES:
        code, output = run_fixture(fixture)
        marker_seen = marker_seen or MARKER in output
        problems = check_fixture(fixture, code, output)
        if problems:
            failures += 1
            print(f"FAIL {fixture.name}: {fixture.what}: {'; '.join(problems)}")
        else:
            print(f"PASS {fixture.name}: {fixture.what}")
    if marker_seen:
        failures += 1
        print("FAIL O1: no marker in any output: the marker appeared")
    else:
        print("PASS O1: no marker in any output, for every fixture")
    total = len(FIXTURES) + 1
    print(f"self-check: {total} fixtures, {total - failures} passed, {failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
