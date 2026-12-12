# Contributing

How to write or update an almanac page.

Committing to `cropdoor-backend` or `granary` rather than the almanac? The PR-title rules and what each commit type does to the version are in [Release versioning & commit conventions](../operations/release-versioning.md).

The almanac is markdown. Add a file under `docs/<section>/`, add it to `mkdocs.yml`'s `nav` (the strict build refuses a page left out of it), and link it from the section's `index.md`. Run `mkdocs serve` locally and check the rendered output before opening a PR.

The local checks need `pip install -r requirements.txt` and Node 22. Run them before opening a PR, and before any push to `main`: `npm ci --ignore-scripts --prefix scripts`, `python3 scripts/check-pages.py --self-check`, `python3 scripts/check-pages.py --base origin/main` and `python3 scripts/check-pages.py --build site`. CI runs the same checks. On a PR its base is the PR's base; on `main` it is the last commit deployed.

## Conventions

- **One page, one topic.** If a page grows past ~800 lines, split it.
- **Lead with the why.** Open with one or two paragraphs explaining what the subsystem is for and the load-bearing constraints. Save the reference detail for later sections.
- **Link to code.** Reference files and classes by their actual path: `service/platform/AuditEmitterImpl.java`, not "the audit emitter class somewhere."
- **Mark current-vs-planned.** When a section describes a roadmap surface (e.g. in-app disputes, drivers/delivery, reviews), say so explicitly — readers should never have to guess whether what's documented is shipped.
- **Use Mermaid for state and sequence.** Order lifecycle, member lifecycle, auth flows — all candidates for diagrams. See [Mermaid docs](https://mermaid.js.org/) for syntax.
- **Admonitions for emphasis.** Material supports `note`, `warning`, `info`, `tip`, `example`. Use sparingly — every page tagged "warning" makes none of them warnings.
- **Mermaid or unlabelled fences only.** The almanac is public. A fenced block is either mermaid, or a block with no language label, used only for pseudocode, a formula or a key pattern.
- **No values on a page.** A page never holds a credential, a login, a phone, an email outside the three reserved example domains (`example.com`, `example.org` and `example.net`), a GUID, an IP address or an environment host. Environments are named by role, and a link to a private CropDoor repository says "private". `scripts/check-pages.py` checks every text file in the repository except the check's own script and npm's lock file; its header lists the exact rules. The strict build (`--build`) checks internal links and anchors, and that every page is in `nav`. Review checks the rest: that an unlabelled fence holds only pseudocode, a formula or a key pattern; credentials and phones beyond those shapes; logins; and the "private" label.
- **The lists in `scripts/` only shrink.** `page-check-baseline.txt`, `drift-baseline.txt` and `drift-pending.txt` record known gaps, each with the part that removes it. A PR may lower a count or remove a line, never add one; the drift baseline's totals line is the one line a PR may edit. With `--base`, the page check fails a list that grew, and any finding on a line the PR adds or changes, whatever the baseline says. A new entry in `page-check-allow.txt` is named for review.

## Architecture Decision Record (ADR) template

```markdown
# <Title — what was decided, not what was considered>

- **Status:** Accepted | Superseded by [<other Architecture Decision Record>](...) | Deprecated
- **Date:** YYYY-MM-DD
- **Deciders:** <names or roles>

## Context

What problem were we solving? What constraints applied? What did the codebase look like before?

## Decision

What did we decide? State it as a directive, not a discussion.

## Alternatives considered

- **Option A** — why rejected
- **Option B** — why rejected
- **Option C** — why rejected

## Consequences

- What gets easier?
- What gets harder?
- What new invariants does this introduce? (If any are ArchUnit-pinned, link the test.)
- What follow-up work does this create?
```

## Adding a new section

1. Create `docs/<section>/index.md` with the section overview + planned-pages list.
2. Add the section to `mkdocs.yml` under `nav:`.
3. Add a card to `docs/index.md` so the new section shows on the landing page.

## Style notes

- British English.
- Backticks for `code`, `paths`, and `Permission codes`.
- Sentence case in headings (not Title Case).
- Avoid emoji unless illustrating a UI element.
