---
name: work-milestone
description: "Run a milestone's weekly work: triage, closure review, approval and trackers, then a merged PR for each open issue in Priority order, a machine-sized number at a time. Issues that share a tracker go through a manager agent that proves their PRs together; an issue that stands alone is worked by itself."
disable-model-invocation: true
---

# Working a milestone

Each week's milestone is worked the same way: set it up, then turn every issue
in it into a merged PR. This skill holds the order of that work, what runs in
parallel, and where a maintainer decides. The steps themselves belong to other
skills, and **each is loaded when its step comes up**: `issue-triage`,
`issue-create`, `board-ops`, `pr-flow`, `pre-push-gate`. The rules are in
[`AGENTS.md`](../../../AGENTS.md).

It is started by name only (`/work-milestone`), because its second half starts
many agents and merges their PRs, which is never something to begin by
inference.

## What was asked for

| Request | Do |
| --- | --- |
| `/work-milestone setup` | [Part 1](#part-1--set-up), then stop |
| `/work-milestone work` | [Part 2](#part-2--work-the-issues) |
| `/work-milestone` alone | Part 1, then **ask** before starting Part 2 |

A number in the request (`work 5`) is how many issues to work at once, and a
milestone name (`work v2.11.0`) is the milestone. Without a name it is the
**current** one: the open `v2.x` milestone with the nearest due date
(`issue-create` step 2 has the query).

**Asking for Part 2 authorizes merging the PRs it opens**, under the conditions
in [Merge](#5-merge-one-at-a-time). It authorizes nothing else to merge, and
Part 1 on its own authorizes no merge at all. The release that follows is the
`release` skill, started separately.

## How many at once

Each issue being worked costs an agent, builds and gate runs, so the number
depends on the machine, not on the milestone. It is the total **across every
tracker**, not a number for each. In order:

1. the number in the request;
2. `SERVERS_MILESTONE_WORKERS`, exported from the machine's shell profile;
3. **3**, which suits a laptop.

```sh
echo "workers=${SERVERS_MILESTONE_WORKERS:-3} gate slots=${SERVERS_GATE_LEASE_SLOTS:-1}"
```

A Mac Studio works 20. Say the number and where it came from before starting,
and never raise it because the machine looks idle.

**The gate is a separate limit.** However many issues are in progress, only
`SERVERS_GATE_LEASE_SLOTS` gates run at once, and the rest queue. A waiter
gives up after 45 minutes, so a high worker count with one slot can fail gates
that never ran: `gave up after 45m` means run the gate again, not that the
change is bad. If it keeps happening, tell the maintainer; how to choose a slot
count is in [`docs/quality-gate.md`](../../../docs/quality-gate.md#lease-slots).

## Part 1 — Set up

Four steps, in order. Steps 2 and 3 each stop for the maintainer, since
closing someone's issue and approving work are their decisions.

### 1. Triage

Run `issue-triage` over every unboarded issue ("triage new issues"), including
its board audit. The result is an `Incoming` column in which every issue has
its labels, a Priority and a score comment.

### 2. Review what can be closed

Go through `Incoming` and propose the issues that can be closed **defensibly**:
for a reason the reporter could read and accept. Good reasons:

- The need is already met by something that exists, named.
- It asks for a feature `CONTRIBUTING.md` is selective about, and the report's
  own numbers show little gain.
- The fault is in another project, or in configuration this repository does not
  hold.
- Its premise is wrong, shown from the code on `v2/main`.

A reproducible bug is not closable for being rare or minor: that is a Low
Priority. **Check each reason against the code or the README before proposing
it.** Present a table of issue, reason and how strong the case is, say which
you would keep, and **close nothing until the maintainer names the issues**.

Then, for each one named: a comment giving that issue's own reason, close it as
`not planned`, and delete its card (`board-ops`, Delete a card).

### 3. Approve

Ask which of the remaining issues ship in this milestone. The maintainer's
answer is the approval that `issue-triage` calls pass 2. For each approved
issue, set the milestone, then move its card to `Todo` (`board-ops`), paced, using
one board listing for the whole batch:

```sh
gh issue edit <N> --repo modelcontextprotocol/servers --milestone "$MILESTONE"
```

An issue they do not approve stays in `Incoming` with no milestone. Point out a
milestone that looks too full for its due date, and which Lows could move to
the next one.

### 4. Trackers

Sort the milestone's open issues into groups, each issue into exactly one,
taking the first row that fits. The `Release vX.Y.Z` issue joins none: it stays
open until the release is published, and would hold its tracker open with it.

| Group | Holds | Extra label on its tracker |
| --- | --- | --- |
| **Guidance** | Work on how agents and maintainers work here: `AGENTS.md`, skills, their docs (the `agent guidance` label) | `agent guidance` |
| **A server**, by name | Issues with that server's scope label and no other server's | `server-<name>` |
| **Chores** | Everything else: dependencies, CI, scripts, release tooling, and an issue that spans several servers | None |

**A group gets a tracker only when it holds more than one issue**, which then
become the tracker's sub-issues. A group of one gets none: its issue is worked
on its own, and a tracker would add a card that says nothing.

Search for existing trackers first (`Tracker: … <milestone>`): an issue
approved later joins the tracker that is already there, and a group that grows
to two issues gets its tracker then. File a new one with `issue-create`:

- **Title**: `Tracker: <Group> <milestone>`, with the group's display name:
  Everything, Filesystem, Memory, Sequential Thinking, Fetch, Git, Time, Chores
  or Guidance.
- **Labels**: `v2`, `enhancement`, and the group's extra label.
- **Milestone**: this one. **Status** `Todo`, **Priority** `Medium`.
- **Body**:

  ```markdown
  ## Summary

  Tracks the `<server>` server work that ships in **<milestone>**.

  ## Sub-issues

  - #<N> <title>
  ```

  For Chores and Guidance, name the work instead of a server: "Tracks the
  repository maintenance work" or "Tracks the agent guidance work".

Then link each issue. The list in the body is only text; the sub-issue link is
what GitHub tracks, so an issue that joins or leaves the milestone changes both.

```sh
TRACKER_ID=$(gh issue view <TRACKER> --repo modelcontextprotocol/servers --json id --jq .id)
ISSUE_ID=$(gh issue view <N> --repo modelcontextprotocol/servers --json id --jq .id)
gh api graphql -f parent="$TRACKER_ID" -f child="$ISSUE_ID" -f query='
  mutation($parent:ID!,$child:ID!){
    addSubIssue(input:{issueId:$parent, subIssueId:$child}){ subIssue { number } }}'
```

An issue has at most one parent. If it already has another, say so rather than
moving it.

## Part 2 — Work the issues

Issues are worked **in Priority order across the whole milestone**, whether they
stand alone or share a tracker:

- **An issue that stands alone** (no tracker, since nothing else in the
  milestone is like it) is worked by itself: one worker, one PR, merged once
  its review has converged and its CI is green.
- **Issues that share a tracker** are worked in parallel under a manager, which
  keeps their PRs from conflicting. **None of them merges until the manager has
  shown that all of them pass the gate together.** Each is green alone long
  before that, and green alone is how `v2/main` was broken before (#5569).

| | Does | Never |
| --- | --- | --- |
| **Coordinator** (this session) | Asks the maintainer, decides which issue starts next, starts the managers and the workers of standalone issues, does **every merge** | Works an issue itself |
| **Manager**, one per tracker | Plans its tracker so its PRs do not conflict, starts and directs its workers, proves the PRs work [together](#4-prove-the-tracker-together) | Writes the fixes, or merges into `v2/main` |
| **Worker**, one per issue (or per stack of issues) | Takes its issue from branch to converged review, and fixes its own PR when it conflicts | Merges, touches the board, starts agents |

### 1. List the work

```sh
MILESTONE=<vX.Y.Z>
# Every open issue, filtered here: GitHub's search index can lag a milestone
# that was only just set. Captured first: jq exits 0 on the empty output of a
# failed call, which would read as a milestone with no work.
OPEN=$(gh api graphql --paginate --slurp -f query='query($endCursor:String){
  repository(owner:"modelcontextprotocol",name:"servers"){
    issues(states:OPEN,first:100,after:$endCursor){
      pageInfo{hasNextPage endCursor}
      nodes{number title milestone{title}
        assignees(first:10){nodes{login}} labels(first:20){nodes{name}}
        parent{number} subIssues(first:1){totalCount}
        closedByPullRequestsReferences(first:10){nodes{number state}}
        projectItems(first:20){nodes{project{number owner{... on Organization{login}}}
          status:fieldValueByName(name:"Status"){... on ProjectV2ItemFieldSingleSelectValue{name}}
          priority:fieldValueByName(name:"Priority"){... on ProjectV2ItemFieldSingleSelectValue{name}}}}}}}}') \
  && jq -r --arg m "$MILESTONE" 'def dash: if . == "" then "-" else . end;
    .[].data.repository.issues.nodes[]
    | select(.milestone.title == $m and .subIssues.totalCount == 0)
    | select(.title | test("^(Tracker: |Release v|\\[GHSA-)") | not)
    | ([.projectItems.nodes[] | select(.project.number == 43
         and .project.owner.login == "modelcontextprotocol")][0]) as $card
    | [("T#\(.parent.number // "none")"), .number, ($card.status.name // "NO CARD"), ($card.priority.name // "-"),
       ([.labels.nodes[].name | select(startswith("server-"))] | join(",") | dash),
       ([.assignees.nodes[].login] | join(",") | dash),
       ([.closedByPullRequestsReferences.nodes[] | select(.state == "OPEN")
         | "PR#\(.number)"] | join(",") | dash),
       .title] | @tsv' <<<"$OPEN" \
  || echo "LISTING FAILED: this says nothing about what is left" >&2
```

The first column is the issue's tracker. `T#none` is right only for an issue
alone in its group; two or more of one group need their tracker first (Part 1,
[step 4](#4-trackers)).

The listing leaves out trackers, the release issue, and anything titled `[GHSA-`,
which this skill does not handle. From what is listed:

- **`Todo`, unassigned, no open PR**: work it.
- **`In Progress`, `In Review`, assigned, or an open PR**: someone, or another
  session, may have it. Leave it alone and name it in the report, unless the
  maintainer says to take it over.
- **It needs a decision before it can be coded** (two acceptable designs, a
  question to the maintainer): read each issue with its comments to find these,
  and ask about all of them at once, before starting. Work the others
  meanwhile.

### 2. Start the work, by Priority

**Start a manager for each tracker**, to plan and nothing more yet. Planning
holds no place. Each reports its plan: which issues are stacked, and on what.

**Then keep one queue for the whole milestone**, standalone issues and tracker
issues together:

- Urgent first, then High, Medium and Low. Equal Priorities are spread across
  servers, then taken oldest first.
- An issue stacked on another waits for that one's review to converge, and the
  one below it moves up to the higher of the two Priorities.

Whenever a place is free, start the next issue in the queue: a worker of the
coordinator's own for a standalone issue, or a message to the tracker's manager
naming the issue to start. A tracker has no claim to a place: a Low in one
waits while a Medium anywhere is still to start.

An issue holds a place **from when its worker starts until its Copilot review
has converged**. It does not hold one while it waits for the rest of its
tracker, or a tracker with more issues than places could never finish. A
worker called back to fix a conflict takes the next free place, ahead of the
queue, since finished work is waiting on it.

**Guidance is worked by Priority like the rest, but merges last**, once nothing
else is left to merge: it changes the rules and skills this session is
following, so each of its merges can [end the
session](#5-merge-one-at-a-time).

**For a standalone issue the coordinator does what a manager would**: the card,
the worker's brief and the check of its report, all in [step
3](#3-the-manager-runs-its-workers). There is nothing to prove it together
with, so step 4 does not apply.

Tell the maintainer the number of places and the queue, then start; it is
information, not a question. Each manager is a background agent whose brief
holds:

- the tracker and its issues to work, and that it plans first, then starts an
  issue only when the coordinator names it;
- "read `AGENTS.md` and the `work-milestone` and `pr-flow` skills in full; you
  are the manager in Part 2, steps 3 and 4";
- the maintainer's answers, and the scope settled in triage;
- the write wrapper below, and its rules;
- what to report: its plan, each issue whose review has converged (which frees
  a place), [ready](#4-prove-the-tracker-together), or what is stopping it.

**GitHub's limits are per account, so every agent in the run shares
them.** Each one pacing itself is not enough, since they would still write at
the same time. Before the first manager starts, make one wrapper that every
GitHub write goes through:

```sh
GHW=$(mktemp -d)/gh-write
cat > "$GHW" <<'SH'
#!/bin/sh
# Runs one GitHub write at a time across every agent on this machine, then
# waits 8 s before letting the next one go, which stays inside the limits in
# AGENTS.md, "Pacing GitHub calls". The lock is the kernel's, so an agent that
# is killed releases it.
exec perl -MFcntl=:flock -e '
  my $path = shift;
  open(my $lock, ">>", $path) or die "cannot open $path: $!";
  flock($lock, LOCK_EX) or die "cannot lock $path: $!";
  my $rc = system(@ARGV);
  sleep 8;
  exit($rc == 0 ? 0 : (($rc >> 8) & 255) || 1);
' "${TMPDIR:-/tmp}/servers-gh-write.lock" "$@"
SH
chmod +x "$GHW"; echo "$GHW"
```

Every agent uses it, the coordinator included. Each manager's brief gives its
path and these rules, and the manager passes them to its workers:

- Put it in front of **every** `gh` command that writes, those in the other
  skills' recipes included: `<GHW> gh pr comment …`,
  `<GHW> gh api graphql -f query='mutation…'`. Reads and `git push` go without
  it.
- After a refusal, wait as `AGENTS.md` **Pacing GitHub calls** says, and look
  before retrying.
- Never list the board. A manager moves its own issues' cards by looking each
  one up from its issue (`board-ops`, Move an existing card); workers do not
  touch the board.
- With more than 10 workers, poll for reviews and checks every 60 s, not 30.

### 3. The manager runs its workers

**Plan first.** Read every issue in the tracker, comments
included, and the code each will change, and settle for each one the files and
functions it touches. Then:

- **Issues that change different code** go to separate workers, in parallel.
- **Issues that substantially change the same code go to one worker**, which
  makes both PRs. It knows both changes, so it can write them to fit. It takes
  them in turn, cutting the second branch from the first (`pr-flow` step 2,
  **Stacking**), and every issue still gets its own PR.
- **A small overlap** (neighbouring lines, one shared helper) can stay with
  separate workers. Tell each what the other is changing there.
- **A change to the server's configuration** (a language floor, lint settings,
  a dependency major) goes first, and the tracker's other branches are stacked
  on it, since it changes what every one of them is checked against.
- **A shared file with room for both** (a README, a test file) is fine in
  parallel. Tell each worker which part is its own.

The plan also fixes the **merge order**: a stack from the bottom up, then the
rest by Priority. Report the plan to the coordinator.

For each issue the coordinator names, assign it and move its card to **In Progress**, then start its
worker with a brief that holds:

- the issue number, and "read it in full, comments included";
- "read `AGENTS.md` and `.claude/skills/pr-flow/SKILL.md` in your worktree, and
  do its steps 2 to 9": branch, signed-off commits, tests, the gate, client
  evidence, the PR, and the Copilot loop until it converges;
- its base branch, the code that is its own, and what the workers beside it are
  changing;
- what it must **not** do: merge, change the board, close the issue, work on
  anything outside the issue and its [follow-ons](#follow-ons-do-them-in-place),
  file an issue, or start agents of its own;
- the follow-ons section below, in full;
- the wrapper and its rules;
- what to report: the PR number, its worktree, the head commit, which exit
  ended the Copilot loop, each follow-on it did in place or proposes to
  file, and   anything it could not do.

A worker that needs code another one owns, or finds its issue wrong, already
fixed, or in need of a decision, stops and reports that instead of guessing.
The manager then changes the plan and tells every worker it affects.

**Check each report rather than trusting it**: the PR's base is `v2/main` (or
the branch below it in a stack), its first line is `Closes #<N>`, it is linked
to the issue, every review thread has a reply, and the last round is one of the
three exits in `pr-flow` step 9. Where something is missing, send the worker
back. Move the card to **In Review** once the PR is open.

### Follow-ons: do them in place

A **follow-on** is work an issue turns up that the issue did not ask for: found
in the code, or raised by Copilot. **Assume it is trivial and do it in the same
PR.** An issue of its own costs a worktree, a gate, a review loop, CI and a
catch-up merge, usually many times what the change costs, and a pile of small
follow-up issues costs the maintainer an evening.

Take the first row that fits:

| The follow-on | Do |
| --- | --- |
| Is not worth doing at all: a matter of taste, or a case that cannot happen | Decline it, with the reason in its thread |
| Is small next to the cost of an issue: it needs no decision, and the PR stays one change a reviewer can follow | **Do it in place**, whatever kind of work it is |
| Is too big for that, **and** makes the server safer (heading off a future advisory, say), makes it more robust, or removes the need for a dependency | **Propose an issue** |
| Is too big for that, and does none of those three | Decline it, with the reason in its thread |

Unsure whether it is small: do it in place. Unsure whether it earns an issue:
it does not. "Worth doing someday" is not a reason to file one.

- **In place means finished**: tests, README and changeset with it, and a line
  in the PR's Description saying what was added beyond the issue. Do the ones
  you find yourself before asking for the first review, and a round's together
  in one push, so they do not each cost a round.
- **Only the coordinator files issues.** A worker reports the proposal to its
  manager, which checks it against the table and against its other issues,
  since another worker may be the one to absorb it, and passes up what is left:
  the problem, why it is too big to do in place, which of the three reasons it
  meets, and the code it touches. A standalone issue's worker reports straight
  to the coordinator, which makes the same check.
- **What is filed is worked in this run.** The coordinator files it with
  `issue-create` in **this milestone**, scores its Priority, adds it to the
  **same tracker** (the sub-issue link and the body's list), puts it in the
  queue, and tells the manager, which adds it to its plan. The tracker is not
  ready until it is done too. If it came from a standalone issue still
  unmerged, the two are now a group and get a tracker ([Trackers](#4-trackers));
  if that issue has merged, it is worked alone.
- **Never put a follow-on in the next milestone.** That only defers work the
  maintainer will have to pull back.
- **A hole someone could exploit today is never filed or described in public.**
  Tell the maintainer in the session, and leave it out of PRs and comments.

### 4. Prove the tracker together

When every PR in the tracker has converged, the manager merges them all into a
**throwaway branch** and runs the gate on the result. The branch exists only to
find conflicts: it is never pushed, never gets a PR, and nothing is fixed on it.

```sh
# From the primary checkout. <group> names the tracker: git, chores, …
git fetch origin
git worktree add --no-track "../$(basename "$PWD")-together-<group>" \
  -b throwaway/<milestone>-<group> origin/v2/main
cd "../$(basename "$PWD")-together-<group>" && npm install

# One PR at a time, in merge order.
git merge --no-ff --no-edit origin/<PR branch> \
  || { git diff --name-only --diff-filter=U; git merge --abort; }

# When every PR is in:
npm install && npm run local:gate; echo "EXIT=$?"
```

Then loop:

1. **A merge that conflicts** prints the files and is undone, so note which PRs
   met there and go on to the next PR. **A red gate** with every PR in is a
   conflict git could not see: find which PRs cause it from the failing stage
   and what each one changed.
2. **The workers of those PRs fix it on their own branches**, never here. Send
   each the conflict, the other PR's branch, and what the combined code must
   still do for both issues. Continue the original workers with `SendMessage` (load
   it with `ToolSearch` if it is not listed), since they know the change; when
   two are involved, name the one that edits. Where both PRs must change the
   same lines, the **later** in merge order merges the earlier one's branch into
   its own and resolves it there, which stacks it: from then on it merges after
   that PR.
3. **A fix is a change to the PR**, so its worker runs the gate, pushes, and
   takes the PR through Copilot again (`pr-flow` steps 4, 8 and 9).
4. **Merge the changed PRs' new heads into the throwaway branch** and run the
   gate again.

The tracker is **ready** when all of these hold at once: every PR has
converged, the throwaway branch holds every PR's **current head**, and the gate
exits 0 on it. A push after the last gate run, a Copilot fix included, means
another turn of the loop. This prints each PR the branch lacks:

```sh
git fetch origin
for B in <PR branches>; do
  git merge-base --is-ancestor "origin/$B" HEAD || echo "not in: $B"
done
```

If a PR is dropped after it was merged here, start the throwaway branch again
from `origin/v2/main` without it; its code cannot be taken back out reliably.

Report ready with the PRs **in merge order**, each with its head commit and
worktree, then remove the throwaway worktree and its branch.

### 5. Merge, one at a time

Only the coordinator merges, and never two at once: each merge moves `v2/main`
under all the others. A standalone PR is ready once it has converged, a tracker
once its manager reports it. When several are ready, take the highest Priority
first (a tracker counts as its highest unmerged issue). Finish a tracker before
starting anything else, unless it is sent back, and follow its manager's merge
order. For each PR:

1. **Check that every unmerged PR in the ready report still has the head
   reported**, not only this one (for a standalone PR, just its own). A parked
   PR is not in the report, so it holds nothing up. The gate proved those heads together, so if any has moved,
   the tracker is no longer ready: merge nothing more from it, and send it back
   to its manager.

2. **Catch up if `v2/main` has moved at all.** Run `pr-flow` step 10, **Catch
   up**, in the PR's worktree, whenever this prints anything:

   ```sh
   git fetch origin v2/main "refs/pull/<PR>/head"
   git log --oneline "$(gh pr view <PR> --repo modelcontextprotocol/servers \
     --json headRefOid --jq .headRefOid)..origin/v2/main"
   ```

   `pr-flow` lets a PR skip this when what landed cannot interact with it. Here
   it is always done: with several PRs merging in a row, one gate run costs
   less than finding out which of them broke `v2/main`. A conflict or a red
   gate here comes from another tracker's work. It goes back to the PR's
   manager (or straight to its worker, with no tracker), who has it fixed, and
   **the tracker is no longer ready**: the
   fix is new code that the other PRs were never tested with. A catch-up that
   merges cleanly and passes the gate leaves it ready.

3. **Wait for green CI on the head that will merge**, with one backgrounded
   command (`pr-flow` step 10).

4. **Check once more that `v2/main` has not moved** (the command above). If it
   has, go back to 2.

5. **Merge that exact head.** The base must be `v2/main` by now (GitHub
   retargets a stacked PR when the branch below it is deleted; check it).
   `--match-head-commit` refuses if anything was pushed after the checks
   passed:

   ```sh
   <GHW> gh pr merge <PR> --repo modelcontextprotocol/servers --merge \
     --match-head-commit <HEAD_SHA>
   ```

6. **Close out** (`pr-flow` step 10, **After the merge**): close the issue as
   completed, move its card to `Done`, remove the worktree and local branch.

7. **Check that this session's instructions are still current**, from the
   revision the session started at (`AGENTS.md`, **Issue-driven work style**;
   the `SessionStart` hook printed the command). Any PR can change them, not
   only a Guidance one. On `STALE` with work left, stop: merge nothing more,
   let workers already running finish and report, and hand over. Tell the
   maintainer which PRs have converged, their merge order, and what is
   unfinished, and ask for `/work-milestone work` in a session started in a
   fresh worktree, which [resumes from GitHub](#if-the-session-ends-partway).

**A tracker sent back** goes through [step 4](#4-prove-the-tracker-together)
again for the PRs it has left, on a new throwaway branch cut from the current
`origin/v2/main`, which holds the ones already merged. A PR that changed
converges again first. Meanwhile, merge from another tracker that is ready.

A PR waiting its turn is left alone. Catching up all of them after every merge
runs a gate and CI for each, and the next merge undoes it.

Never merge past a red or missing check, with `--admin`, or by changing a
ruleset. A check that fails for a reason unrelated to the PR is reported, with
the failing run, and a flaky test gets an issue of its own.

### When one gets stuck

**Park** an issue that cannot go on without someone: a decision only the
maintainer can make, a red gate or CI the worker could not fix, a Copilot loop
that ended in silent rounds. Comment on its PR (or its issue, if it has no PR)
with what is blocking it, leave its card where it is, and give its place to the
next issue. Tell the maintainer when it happens, not only at the end.

A parked issue must not hold up its tracker. The manager leaves its PR, and any
stacked on it, out of the throwaway branch, and reports the tracker ready
without them. Two PRs that still conflict after three turns of the loop are a
question about the design: park the later one and ask.

### 6. Finish

When nothing is left to start or merge:

1. **Close each tracker whose sub-issues are all closed**, as completed, and
   move its card to `Done`. A tracker with an open sub-issue stays open.
2. **Check `v2/main` itself is green** on its latest commit.
3. **Report**: what merged (issue and PR), what is parked and what it needs,
   what was skipped because someone else had it, the follow-ons done in place
   (one line each), any follow-up issue filed with the reason it earned one, and
   what is still open in the milestone.

Stop there. Moving unfinished issues to the next milestone, and starting the
release, are the maintainer's.

### If the session ends partway

Nothing is lost, because the state is on GitHub: run the listing in step 1
again. Rebuild a throwaway branch from scratch rather than trusting one that was
left behind, and **prove every tracker with unmerged PRs again** before merging
from it: a ready report does not outlive the session it was made to. An issue `In Progress` or `In Review` with a branch or PR from the
earlier session is resumed from there, not started over. Ask the maintainer
before taking over any that you cannot tell came from it.
