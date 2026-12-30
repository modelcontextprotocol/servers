---
name: work-milestone
description: "Run a milestone's weekly work: triage, closure review, approval and a tracker per server, then a PR for each open issue, a machine-sized number at a time, each merged once its Copilot review has converged and its CI is green."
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

An issue being worked costs a worktree with its own `node_modules`, an agent,
and gate runs, so the number depends on the machine, not on the milestone. In
order:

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

### 4. A tracker per server

Every server with an open issue in the milestone gets one tracker, and those
issues become its sub-issues. A server with a single issue still gets one; a
server with none gets none. Repository-wide issues (no `server-…` label) go
under `Tracker: Chores <milestone>`, which has no scope label.

Search for existing trackers first (`Tracker: … <milestone>`): an issue
approved later joins the tracker that is already there. File a new one with
`issue-create`:

- **Title**: `Tracker: <Server> <milestone>`, with the server's display name:
  Everything, Filesystem, Memory, Sequential Thinking, Fetch, Git, Time.
- **Labels**: `v2`, `enhancement`, and the server's scope label.
- **Milestone**: this one. **Status** `Todo`, **Priority** `Medium`.
- **Body**:

  ```markdown
  ## Summary

  Tracks the `<server>` server work that ships in **<milestone>**.

  ## Sub-issues

  - #<N> <title>
  ```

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

One session coordinates. It chooses the issues, gives each to a background
agent (a **worker**), makes every board change, and does every merge. A worker
takes **one issue** from branch to converged review and never merges.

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
        subIssues(first:1){totalCount}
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
    | [.number, ($card.status.name // "NO CARD"), ($card.priority.name // "-"),
       ([.labels.nodes[].name | select(startswith("server-"))] | join(",") | dash),
       ([.assignees.nodes[].login] | join(",") | dash),
       ([.closedByPullRequestsReferences.nodes[] | select(.state == "OPEN")
         | "PR#\(.number)"] | join(",") | dash),
       .title] | @tsv' <<<"$OPEN" \
  || echo "LISTING FAILED: this says nothing about what is left" >&2
```

That leaves out trackers, the release issue, and anything titled `[GHSA-`,
which this skill does not handle. From what is listed:

- **`Todo`, unassigned, no open PR**: work it.
- **`In Progress`, `In Review`, assigned, or an open PR**: someone, or another
  session, may have it. Leave it alone and name it in the report, unless the
  maintainer says to take it over.
- **It needs a decision before it can be coded** (two acceptable designs, a
  question to the maintainer): read each issue with its comments to find these,
  and ask about all of them at once, before starting. Work the others
  meanwhile.

### 2. Order it

Highest Priority first, with two adjustments:

- **Issues that change the same code run one after the other.** Two fixes in
  one function would conflict, and the second PR would be reviewed against code
  about to change. Start the second when the first has merged.
- **A change to a server's configuration** (a language floor, lint settings, a
  dependency major) runs alone for that server, first or last (`pr-flow` step
  10, **Fan-outs**).

Otherwise spread the issues in progress across servers. Tell the maintainer the
order and the worker count, then start; it is information, not a question.

### 3. Start workers

Keep up to the worker count in progress. **An issue counts from the moment its
worker starts until its PR merges or it is [parked](#when-one-gets-stuck)**, so
a finished worker's place is free only once its PR has merged: PRs piling up
unmerged is what makes every later catch-up slower.

Before each worker starts, assign the issue and move its card to **In
Progress**. Then start a background agent with a brief that holds:

- the issue number, and "read it in full, comments included";
- "read `AGENTS.md` and `.claude/skills/pr-flow/SKILL.md` in your worktree, and
  do its steps 2 to 9": branch, signed-off commits, tests, the gate, client
  evidence, the PR, and the Copilot loop until it converges;
- what the coordinator has already decided: the maintainer's answers, the scope
  settled in triage, and which other issues in progress touch the same server;
- what it must **not** do: merge, change the board, close the issue, work on
  anything outside the issue, or start agents of its own;
- what to report: the PR number, its worktree, the head commit, which exit
  ended the Copilot loop, anything declined that deserves its own issue, and
  anything it could not do.

A worker that finds the issue wrong, already fixed, or in need of a decision
stops and reports that instead of guessing.

**GitHub's limits are per account, so the workers and the coordinator share
them.** Each one pacing itself is not enough, since they would still write at
the same time. Before the first worker starts, make one wrapper that every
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

The coordinator uses it for its own writes, and each worker's brief gives its
path and these rules:

- Put it in front of **every** `gh` command that writes, those in the other
  skills' recipes included: `<GHW> gh pr comment …`,
  `<GHW> gh api graphql -f query='mutation…'`. Reads and `git push` go without
  it.
- After a refusal, wait as `AGENTS.md` **Pacing GitHub calls** says, and look
  before retrying.
- Never list the board. Only the coordinator reads or writes it.
- With more than 10 workers, poll for reviews and checks every 60 s, not 30.

### 4. When a worker reports

Move the card to **In Review** when its PR opens, or now if that was missed.
Then **check the report rather than trust it**: the PR targets `v2/main`, its
first line is `Closes #<N>`, it is linked to the issue, every review thread has
a reply, and the last round is one of the three exits in `pr-flow` step 9.
Where something is missing, send the worker back to finish it.

File what it declined and thought worth doing as new issues (`issue-create`).
They go in the **next** milestone, unless the maintainer puts them in this one:
a milestone that grows while it is worked never finishes.

### 5. Merge, one at a time

Merges are never parallel: each one moves `v2/main` under all the others. Take
converged PRs in the order they converged, and for each:

1. **Catch up if `v2/main` has moved at all.** Run `pr-flow` step 10, **Catch
   up**, whenever this prints anything:

   ```sh
   git fetch origin v2/main "refs/pull/<PR>/head"
   git log --oneline "$(gh pr view <PR> --repo modelcontextprotocol/servers \
     --json headRefOid --jq .headRefOid)..origin/v2/main"
   ```

   `pr-flow` lets a PR skip this when what landed cannot interact with it. Here
   it is always done: with several PRs merging in a row, one gate run costs
   less than finding out which of them broke `v2/main`.

2. **Wait for green CI on the head that will merge**, with one backgrounded
   command (`pr-flow` step 10). If the catch-up needed a conflict resolved or a
   fix, the PR changed, so it also needs another Copilot round first.

3. **Check once more that `v2/main` has not moved** (the command above). If it
   has, go back to 1.

4. **Merge that exact head.** `--match-head-commit` refuses if anything was
   pushed after the checks passed:

   ```sh
   <GHW> gh pr merge <PR> --repo modelcontextprotocol/servers --merge \
     --match-head-commit <HEAD_SHA>
   ```

5. **Close out** (`pr-flow` step 10, **After the merge**): close the issue as
   completed, move its card to `Done`, remove the worktree and local branch.
   Then start the next issue in the place it frees.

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

### 6. Finish

When nothing is left to start or merge:

1. **Close each tracker whose sub-issues are all closed**, as completed, and
   move its card to `Done`. A tracker with an open sub-issue stays open.
2. **Check `v2/main` itself is green** on its latest commit.
3. **Report**: what merged (issue and PR), what is parked and what it needs,
   what was skipped because someone else had it, the new issues filed, and what
   is still open in the milestone.

Stop there. Moving unfinished issues to the next milestone, and starting the
release, are the maintainer's.

### If the session ends partway

Nothing is lost, because the state is on GitHub: run the listing in step 1
again. An issue `In Progress` or `In Review` with a branch or PR from the
earlier session is resumed from there, not started over. Ask the maintainer
before taking over any that you cannot tell came from it.
