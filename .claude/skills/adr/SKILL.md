---
name: adr
description: Record an architecture or design decision as an ADR (Architecture Decision Record) in docs/decisions/. Use when a significant technical choice is made, revisited or reversed — the language and framework, the conversation pipeline and its models, storage, hosting, authentication — or when the user asks to write down a decision or to explain why something was chosen.
---

# Recording a decision (ADR)

1. Decide where it belongs:
   - the cloud alone: here, in `docs/decisions/`;
   - more than one repository, such as a protocol, or something a device or the app must do: in ai-platform's `docs/decisions/`, with its own `adr` checklist. Link it from here.
2. Read `docs/decisions/README.md` to get the next number and check for related ADRs, here and in ai-platform.
3. Copy `docs/decisions/0000-template.md` to `docs/decisions/NNNN-short-title.md` (four digits, kebab-case).
4. Fill in Context → Decision → Alternatives considered (with why each was rejected) → Consequences (positive and negative) → References. Keep it short; include numbers and sources where available, dated.
5. Status: `Proposed` while under discussion, `Accepted` only once the people responsible for the decision have explicitly agreed. Never accept a decision on your own.
6. **Never rewrite an accepted ADR's text.** A later change takes one of three forms, each recorded in the ADR's header, in its status or a line under its date, and named in its row of the table in `docs/decisions/README.md`:
   - **Superseded:** a decision changed or reversed, wholly or in part, takes a new ADR, whose `Supersedes:` line names the old one, and its decisions when not all, as ADR-0015's names ADR-0014's decisions 10 to 13. The old one's status becomes `Superseded by NNNN`, or names the part that is, as ADR-0014's does.
   - **Amended by a new ADR:** a new decision that adds to one that still stands, such as a case that it left open or a bound on one of its rules, or that changes some of its details, without replacing it, is a new ADR too. Its `Amends:` line names the older one and what changes there, and the older one gains an `Amended by:` line that says the same, as ADR-0012 and ADR-0013 amend ADR-0011. adr-tools links two ADRs alike, each naming the other (`adr new -l "5:Amends:Amended by"`, [`src/adr-new`](https://github.com/npryce/adr-tools/blob/master/src/adr-new), read 2026-12-14). A `Proposed` ADR that would amend one, such as ADR-0007, is named in the older one only once it is accepted.
   - **Revised:** a detail of a decision that stands changes, with no new decision: a value or a rule that it quotes from a protocol's new minor, as the cloud link 3.11 revised ADR-0012, or a refinement accepted after a review, as ADR-0015's logs were. The ADR gains a dated item in its `Revised:` line, `YYYY-MM-DD, for <the version or the review>: what changes`, and the dev log's entry of that date says more. The text that no longer holds stays as it was, and the item says what replaces it. More than a detail is a new decision, which takes a new ADR.

   This repository marks only its own ADRs. One here that amends or supersedes an ADR of another repository, such as ai-platform's, names it in its `Amends:` or `Supersedes:` line, and that repository marks its own, by a pull request there; one there that amends or supersedes an ADR here is named in this one's `Amended by:` line or status, by a pull request here. A link whose target has moved may be pointed at its new place, which changes nothing that the ADR says. A `Proposed` ADR is simply edited, and its Date line may say when and why, as ADR-0001's and ADR-0013's do.
7. Add a row to the table in `docs/decisions/README.md`, and name each later change in the row of the ADR that it changes.
8. Commit with the scope `docs`, e.g. `docs(decisions): add ADR-0001 on the stack`.
