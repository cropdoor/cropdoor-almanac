# Contributing

How to write or update an almanac page.

Committing to `cropdoor-backend` or `granary` rather than the almanac? The PR-title rules and what each commit type does to the version are in [Release versioning & commit conventions](../operations/release-versioning.md).

The almanac is markdown. Add a file under `docs/<section>/`, and link it from the section's `index.md` (and from `mkdocs.yml` `nav` if it's a top-level entry). Run `mkdocs serve` locally and check the rendered output before opening a PR. Then run the local checks: `npm ci --ignore-scripts --prefix scripts`, `python3 scripts/check-pages.py --self-check`, `python3 scripts/check-pages.py --base origin/main` and `mkdocs build --strict`. CI runs the same checks, with the PR's base as `--base`.

## Conventions

- **One page, one topic.** If a page grows past ~800 lines, split it.
- **Lead with the why.** Open with one or two paragraphs explaining what the subsystem is for and the load-bearing constraints. Save the reference detail for later sections.
- **Link to code.** Reference files and classes by their actual path: `service/platform/AuditEmitterImpl.java`, not "the audit emitter class somewhere."
- **Mark current-vs-planned.** When a section describes a roadmap surface (e.g. in-app disputes, drivers/delivery, reviews), say so explicitly — readers should never have to guess whether what's documented is shipped.
- **Use Mermaid for state and sequence.** Order lifecycle, member lifecycle, auth flows — all candidates for diagrams. See [Mermaid docs](https://mermaid.js.org/) for syntax.
- **Admonitions for emphasis.** Material supports `note`, `warning`, `info`, `tip`, `example`. Use sparingly — every page tagged "warning" makes none of them warnings.
- **Mermaid or unlabelled fences only.** The almanac is public. A fenced block is either mermaid, or a block with no language label, used only for pseudocode, a formula or a key pattern.
- **No values on a page.** A page never holds a credential, a login, a phone, an email outside the reserved example domains, a GUID, an IP address or an environment host. Environments are named by role, and a link to a private CropDoor repository says "private". `scripts/check-pages.py` checks every file the site ships for fences, emails, phones, GUIDs, IP addresses, hosts, URLs that carry a user or password, and keys and tokens of known shapes; the strict build checks the links. Review checks the rest: credentials beyond those shapes, logins, and the "private" label.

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
