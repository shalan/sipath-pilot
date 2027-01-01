# Working on SiPath Pilot

This page fixes how a change moves from a branch to `main`. It applies to every change, including documentation and this page.

## Roles

| Role | Does |
| --- | --- |
| Owner | Approves scope and phases. Decides when a pull request is merged. |
| Author | Implements the change, opens the pull request and answers every review finding. |
| Reviewer | Reviews and tests the pull request independently and posts findings on it. |

The author and the reviewer are never the same party for one pull request.

## Rules

1. **Everything reaches `main` through a pull request.** Nothing is pushed to `main` directly.
2. **Every pull request targets `main`.** A pull request is not based on another feature branch.
3. **One branch per pull request.** It is cut from `main` and named for its content, for example `phase-a/a2-engine`.
4. **The branch is deleted after the merge**, on the remote and locally. A branch that exists has an open pull request.
5. **The review happens on the pull request.** Findings, answers and decisions are posted there, so the record stays with the change.

## Life of a pull request

### 1. Open

The author opens the pull request against `main` with a description that a reader can act on without other context:

- what is in scope and what is not;
- how to reproduce the results, as commands;
- the tests added and the results obtained, with versions;
- known limitations;
- decisions the plan left open and that the reviewer should rule on.

CI must pass before review is requested.

### 2. Review

The reviewer reproduces the results independently, then posts findings on the pull request. Each finding has:

- an identifier, unique within the pull request;
- a priority;
- the observed behaviour and how to reproduce it;
- the correction requested.

| Priority | Meaning | Must be resolved |
| --- | --- | --- |
| P1 | A contract or result can be wrong in a way later work depends on. | Before anything builds on the change. |
| P2 | Incorrect or inconsistent behaviour. | Before merge. |
| P3 | Documentation or example inconsistency. | Before merge, unless the reviewer agrees to defer it to a tracked issue. |

### 3. Respond

The author answers every finding on the pull request with one disposition:

| Disposition | Content |
| --- | --- |
| Fixed | The commit that fixes it and the regression test that would have caught it. |
| Fixed differently | What was done instead of the requested correction, and why. |
| Declined | Why the existing behaviour is intended, with reference to the plan. The reviewer decides whether that stands. |

Fixes are pushed to the same branch as new commits, grouped by topic. The branch is not force-pushed once review has started, so the reviewer can see exactly what changed since the reviewed commit. Every fix comes with a regression test that fails on the reviewed commit.

### 4. Retest

The reviewer retests the revised pull request, including the tests used to find the original problems, and either approves it or posts further findings. Steps 2 to 4 repeat until no finding is open.

### 5. Merge

A pull request is merged when all of these hold:

- the reviewer has approved it;
- no finding is open;
- CI passes on the head commit;
- the owner has said to merge.

It is merged with a merge commit, which keeps the reviewed commits as they were reviewed.

### 6. After the merge

- The branch is deleted.
- Work that depended on it is updated from `main`.

## Dependent work

When a change needs another that is not merged yet:

- Its pull request still targets `main`. It says at the top which pull request it depends on.
- Until the dependency is merged, its diff against `main` includes the dependency's commits. The description says which commits are its own.
- It is not merged before its dependency. Once the dependency is merged, the author updates the branch from `main`, and the diff then shows only its own changes.
- If review of the dependency changes a contract, the dependent branch is brought up to the revised contract before it is reviewed.

## Contract changes

The record contracts in `schemas/v1` are provisional until the Phase A acceptance report. A pull request that changes a schema also adds a revision entry, as [`docs/contracts.md`](docs/contracts.md#revisions-while-v1-is-provisional) describes, and lists the change in its description. CI fails if a schema changes without one.

## Upstream gaps

A capability missing from SiPath, SiFT or SiPath Lab is reported as an issue against the repository that owns it. It is not worked around in this repository without saying so in the pull request.
