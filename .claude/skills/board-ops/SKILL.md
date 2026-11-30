---
name: board-ops
description: "gh recipes for the Servers V2 project board (#43): add an issue's card, move its Status, set or change its Priority, delete a card, and recover from a deleted single-select option. Use when moving a card between columns; when setting Status or Priority; when an option ID is rejected; before editing a board field's options; or when cards lost their Status or Priority."
disable-model-invocation: false
---

# Board operations

The rules about _what_ a card's Status and Priority should be live in
[`AGENTS.md`](../../../AGENTS.md) under **Issue-driven work style**. This skill is
the _mechanics_: the exact `gh` calls, the IDs, and the ways the board can be
damaged.

Related: `/issue-create` (the create flow, which boards a new issue through the
add-card recipe below).

**This file is the only place the board's IDs are written down.** Every other
skill and document names a column or a field and points here. Two copies of an
ID are worse than one, because the stale copy is indistinguishable from the live
one.

## The board

| Board | Owner | Fields this workflow uses |
| --- | --- | --- |
| [Servers V2 (#43)](https://github.com/orgs/modelcontextprotocol/projects/43) | `modelcontextprotocol` | Status, Priority |

There is one board. It is an **org** project, so every `gh project` command
takes `--owner modelcontextprotocol`. The board is **private**: treat a dump of
its items as private data (see the snapshot section below).

**Only issues go on the board, never PRs, never draft cards.** A PR is tracked
through the card of the issue it closes. The one exception is a security
advisory's `[GHSA-…]` draft card; see
[Advisory draft cards](#advisory-draft-cards).

## IDs

The project node id and the field ids are stable:

| Thing | ID |
| --- | --- |
| Project node ID | `PVT_kwDOCt2Azc4BcZgq` |
| Status field ID | `PVTSSF_lADOCt2Azc4BcZgqzhXCpm0` |
| Priority field ID | `PVTSSF_lADOCt2Azc4BcZgqzhjiM9M` |

The **option** ids are **not** stable. They are regenerated whenever a
single-select field's option list is edited (see the hazard below), so **this
skill does not list them. Resolve an option id by its name, at run time,
every time**:

```sh
# The board's fields, once per session. Refuses to go on from a failed call.
FIELDS=$(gh project field-list 43 --owner modelcontextprotocol --format json) || FIELDS=
# opt <Field> <Option name> → the option's current id, or nothing.
# The arguments reach jq through --args, never as shell positional parameters:
# Claude Code rewrites those in a skill invoked with arguments (#5160).
opt() {
  jq -r '$ARGS.positional as [$f, $o]
    | .fields[] | select(.name == $f) | .options[] | select(.name == $o) | .id' \
    --args "$@" <<<"$FIELDS"
}

STATUS_OPT=$(opt Status "Todo")
PRIORITY_OPT=$(opt Priority "Medium")
[ -n "$STATUS_OPT" ] && [ -n "$PRIORITY_OPT" ] \
  || echo "option not found — check the name against the list below" >&2
```

The option **names** are what the workflow depends on:

| Field | Options, in board order |
| --- | --- |
| Status | `Incoming`, `Todo`, `In Progress`, `In Review`, `Done` |
| Priority | `Urgent`, `High`, `Medium`, `Low` |

What each Status means:

| Status | Means |
| --- | --- |
| Incoming | Arrived unboarded, awaiting review — **no milestone** |
| Todo | Approved (a milestone was assigned) |
| In Progress | Active work |
| In Review | A PR is open |
| Done | **Shipped** — a merged PR, or a parent whose last sub-issue closed |

If a name above no longer resolves, list what the field actually holds rather
than guessing:

```sh
# Swap "Status" for "Priority" to see the other field's options.
gh project field-list 43 --owner modelcontextprotocol --format json \
  | jq '.fields[] | select(.name=="Status") | .options'
```

A renamed option is a change to this table, made in the same change that
renames it.

## Finding a card without trusting `--limit`

⚠️ **`gh project item-list --limit N` truncates silently.** Past `N` it returns
the first `N` items with no error and no warning, so a `select` over the result
matches nothing and a card that exists reads as missing. A limit is a guess
about the board's size; don't make the recipes depend on it being right.

- **An issue's card is looked up from the issue**, which is independent of board
  size — see [Move an existing card](#move-an-existing-card).
- **A whole-board dump** (the snapshot and the recovery dump below) genuinely
  needs the full listing. Those recipes use a limit with headroom **and**
  compare the result's `.items | length` against the `.totalCount` that
  `item-list --format json` also returns, so a truncated listing fails loudly
  instead of passing as complete. The check also catches a failed `gh` call,
  whose empty output has neither key. Where a later step reads the dump from a
  file, an incomplete dump is deleted, so that step fails on the missing file
  rather than running on partial data.

### One listing per batch

The whole-board listing is the costliest read these recipes make (about 50
GraphQL points), so **a batch takes it once and every lookup in the batch
reads that one result**, as `AGENTS.md` **Pacing GitHub calls** says. Never
re-list per item, and never re-list to test whether a refusal has lifted.

```sh
# board_list → BOARD holds the complete listing, or is empty and the call fails.
board_list() {
  BOARD=$(gh project item-list 43 --owner modelcontextprotocol --format json --limit 2000) || BOARD=
  jq -e '(.items | length) == .totalCount' <<<"$BOARD" >/dev/null 2>&1 \
    || { echo "item-list incomplete or failed — raise --limit; not concluding anything" >&2
         BOARD=; return 1; }
}

# issue_item <N> → the item id of this repo's issue N in BOARD, or nothing.
# Arguments reach jq through --args, never as shell positional parameters (#5160).
issue_item() {
  jq -r '($ARGS.positional[0] | tonumber) as $n | .items[]
    | select(.content.type=="Issue" and .content.repository=="modelcontextprotocol/servers"
             and .content.number==$n) | .id' --args "$@" <<<"$BOARD"
}

board_list    # once, at the start of the batch
```

Every lookup below that needs the listing runs `[ -n "$BOARD" ] || board_list`
first, so it reuses a listing it is given and fetches only when there is none.
A listing is a snapshot: it holds no card added after it was taken, so take a
fresh one for the next batch, not for the next item. For a batch of issues,
`issue_item` replaces the per-issue lookup in
[Move an existing card](#move-an-existing-card); for one issue, that lookup is
cheaper than a listing.

## Recipes

Every recipe below assumes `FIELDS` and `opt` from [IDs](#ids) are defined in
the same shell.

### Add a card and set its fields

```sh
# Resolve both options FIRST, so a failed field lookup or a renamed option
# never leaves a card on the board with no Status or Priority.
STATUS_OPT=$(opt Status "Todo")       # an issue you filed through the create flow is approved by definition
PRIORITY_OPT=$(opt Priority "Medium")
ITEM_ID=
if [ -n "$STATUS_OPT" ] && [ -n "$PRIORITY_OPT" ]; then
  # Prints the item id (PVTI_…); capture it.
  ITEM_ID=$(gh project item-add 43 --owner modelcontextprotocol --url <issue-url> \
    --format json --jq '.id') || ITEM_ID=
fi

if [ -n "$ITEM_ID" ] && [ -n "$STATUS_OPT" ] && [ -n "$PRIORITY_OPT" ]; then
  # Chained: a failed Status edit stops before Priority, and the failure shows.
  gh project item-edit --project-id PVT_kwDOCt2Azc4BcZgq --id "$ITEM_ID" \
    --field-id PVTSSF_lADOCt2Azc4BcZgqzhXCpm0 --single-select-option-id "$STATUS_OPT" \
  && gh project item-edit --project-id PVT_kwDOCt2Azc4BcZgq --id "$ITEM_ID" \
    --field-id PVTSSF_lADOCt2Azc4BcZgqzhjiM9M --single-select-option-id "$PRIORITY_OPT" \
  || echo "item-edit FAILED — card $ITEM_ID may be half set; read it back" >&2
else
  echo "missing option id (nothing added) or item-add failed — nothing edited" >&2
fi
```

Each `item-edit` sets **one** field, so setting both takes two calls; there is
no combined form. `item-add` on an issue that already has a card returns the
existing card's id rather than adding a second one.

For an issue swept in at triage, the only difference is Status → **Incoming**
and that you do **not** set a milestone.

### Move an existing card

Look the item id up **from the issue** rather than re-adding it. An issue's
`projectItems` lists the cards it has on every board, so the lookup does not
depend on how many items the board holds (see [Finding a card without trusting
`--limit`](#finding-a-card-without-trusting---limit)). Select the card by the
board's **node id**, not its number: project numbers are per-owner, and an issue
can also sit on a user-owned project that happens to be numbered 43. Querying
through the repository also means the issue number cannot match another repo's
issue.

The mutation runs only on a non-empty id: `item-edit --id ""` fails with an
opaque node-resolution error rather than saying the card was not found. The
`|| ITEM_ID=` matters too: on a GraphQL error (a number that is a PR, not an
issue; a rate limit) `gh api` still prints the raw error JSON to stdout, which
would otherwise land in `ITEM_ID` as a non-empty "id". `first:100` is the
connection's maximum page; it counts the boards one issue is on, not the cards
on a board, so it has no board-size exposure.

```sh
N=<ISSUE_NUMBER>
ITEM_ID=$(gh api graphql -F n="$N" -f query='query($n:Int!){
  repository(owner:"modelcontextprotocol",name:"servers"){issue(number:$n){
    projectItems(first:100){nodes{id project{id}}}}}}' \
  --jq '.data.repository.issue.projectItems.nodes[]
        | select(.project.id=="PVT_kwDOCt2Azc4BcZgq") | .id') || ITEM_ID=
[ -n "$ITEM_ID" ] || echo "#$N has no card on #43 (or the lookup failed)" >&2
```

Then edit it. For example, Status → In Review, when its PR opens:

```sh
STATUS_OPT=$(opt Status "In Review")
if [ -n "$ITEM_ID" ] && [ -n "$STATUS_OPT" ]; then
  gh project item-edit --project-id PVT_kwDOCt2Azc4BcZgq --id "$ITEM_ID" \
    --field-id PVTSSF_lADOCt2Azc4BcZgqzhXCpm0 --single-select-option-id "$STATUS_OPT"
else
  echo "no ITEM_ID or option id — nothing edited" >&2
fi
```

Setting Priority is the same call with `opt Priority "<level>"` and the Priority
field id `PVTSSF_lADOCt2Azc4BcZgqzhjiM9M`.

### Read a card back

To confirm what a card holds, read it from the issue:

```sh
N=<ISSUE_NUMBER>
gh api graphql -F n="$N" -f query='query($n:Int!){
  repository(owner:"modelcontextprotocol",name:"servers"){issue(number:$n){
    projectItems(first:100){nodes{project{id number}
      fieldValues(first:20){nodes{... on ProjectV2ItemFieldSingleSelectValue{
        name field{... on ProjectV2SingleSelectField{name}}}}}}}}}}' \
  --jq '.data.repository.issue.projectItems.nodes[]
        | select(.project.id=="PVT_kwDOCt2Azc4BcZgq")
        | [.fieldValues.nodes[] | select(.field) | {(.field.name): .name}] | add'
```

### Delete a card

**`Done` means the work shipped.** An issue closed as duplicate / won't fix /
not planned / obsolete / superseded shipped nothing, so its card is **deleted**,
not parked in Done:

```sh
# ITEM_ID from the issue-side LOOKUP block in "Move an existing card" above —
# the lookup only, not the item-edit that follows it.
if [ -n "$ITEM_ID" ]; then
  gh project item-delete 43 --owner modelcontextprotocol --id "$ITEM_ID"
else
  echo "no ITEM_ID — nothing deleted" >&2
fi
```

Deleting the card removes it from the board only. **The issue itself is
untouched**: it keeps its labels and comments, and stays searchable and linkable
forever. Nothing is lost; the board simply stops claiming the work was
delivered. Done is read as the record of what a milestone actually delivered, so
a duplicate sitting there makes that record wrong in a way nobody can detect
later.

The close **reason** is the machine-readable form of the same distinction.
`gh issue close --reason` accepts only `completed` and `not planned`, so
**`duplicate` must be set through the API**:

```sh
gh api repos/modelcontextprotocol/servers/issues/<N> -X PATCH \
  -f state=closed -f state_reason=duplicate
```

(or "Mark as duplicate" in the web UI, which additionally records a
duplicate-of link).

### Advisory draft cards

A private security advisory is tracked by a **draft card** titled with the bare
id, `[GHSA-xxxx-yyyy-zzzz]`, because a real issue would disclose it before a fix
exists. No summary goes in the title until the advisory is published. What goes on the card, and when it moves, is the
`/security-advisory` flow; these are only the mechanics.

An advisory can also have a **follow-up card**, titled
`[GHSA-xxxx-yyyy-zzzz follow-up]`, for work its fix leaves open. The recipes
below handle it with one change: put `[$GHSA follow-up]` wherever they have
`[$GHSA]`, both in the lookup's `--arg p` and in `item-create`'s `--title`.
The advisory card's own lookup matches up to the closing bracket, so it never
finds the follow-up.

⚠️ **A draft card has no repository and no issue number**, so the issue-side
lookup above cannot find one. Look it up by its **bracketed GHSA id** in the
complete listing from [One listing per batch](#one-listing-per-batch), then
feed that item id to `item-edit` or `item-delete` exactly as usual. Over
several advisories, run this block once per GHSA against the same `BOARD`:

```sh
GHSA=GHSA-xxxx-yyyy-zzzz   # the advisory's real id
ITEM_ID=   # never let an earlier lookup's id survive a failed one
LOOKED=    # set only by a lookup over a COMPLETE listing
[ -n "$BOARD" ] || board_list   # reuse the batch's listing; fetch only if there is none
# Re-check what was handed in: a BOARD from another recipe may be truncated.
if jq -e '(.items | length) == .totalCount' <<<"$BOARD" >/dev/null 2>&1; then
  ITEM_ID=$(jq -r --arg p "[$GHSA]" '.items[] | select(.content.type=="DraftIssue")
        | select(.content.title | startswith($p)) | .id' <<<"$BOARD") && LOOKED=1
  [ -n "$ITEM_ID" ] || echo "no draft card titled [$GHSA] on #43" >&2
else
  echo "BOARD incomplete or failed — run board_list again; not concluding anything" >&2
fi
```

**Create** one only when that lookup ran over a complete listing **and** found
none (a second card for the same advisory is a duplicate). Run it in the same
shell, straight after the lookup: it refuses on a missing `LOOKED` or a found
`ITEM_ID`. It is the add-card recipe with `item-create` in place of `item-add`,
Status `Incoming`, and the provisional Priority:

```sh
STATUS_OPT=$(opt Status "Incoming")
PRIORITY_OPT=$(opt Priority "<provisional level>")
if [ "$LOOKED" != 1 ] || [ -n "$ITEM_ID" ]; then
  echo "lookup incomplete, or [$GHSA] already has a card ($ITEM_ID) — not creating" >&2
elif [ -n "$STATUS_OPT" ] && [ -n "$PRIORITY_OPT" ]; then
  ITEM_ID=$(gh project item-create 43 --owner modelcontextprotocol \
    --title "[$GHSA]" --body "<link and triage lines only>" \
    --format json --jq '.id') || ITEM_ID=
fi
# Then the two chained item-edit calls from "Add a card and set its fields".
```

A card this creates is not in `BOARD`, which predates it, so a batch never
runs the lookup and create a second time for the same GHSA against one
listing: it would find nothing and create a duplicate.

**Convert** it to an issue when its fix is ready to merge, keeping its opaque
title; a follow-up card converts only after the advisory is **published**. When
each happens, and what the issue gets, is the `/security-advisory` flow. The web
UI has "Convert to issue" on the card; the API equivalent is:

```sh
REPO_ID=$(gh api repos/modelcontextprotocol/servers --jq .node_id) || REPO_ID=
[ -n "$ITEM_ID" ] && [ -n "$REPO_ID" ] && gh api graphql \
  -f item="$ITEM_ID" -f repo="$REPO_ID" -f query='mutation($item:ID!,$repo:ID!){
    convertProjectV2DraftIssueItemToIssue(input:{itemId:$item,repositoryId:$repo}){
      item{id content{... on Issue{number url}}}}}'
```

The card keeps its place and its field values; the new issue takes the card's
title and body.

## When GraphQL is exhausted: the REST endpoints

The GraphQL quota is per account, so concurrent sessions can exhaust it
together (`AGENTS.md` **Pacing GitHub calls**). Then every `gh project`
command fails with `unknown owner type`, because its first owner lookup is
refused. Confirm it before doing anything else:

```sh
gh api rate_limit --jq '.resources | {graphql, core}'
```

Projects v2 also has REST endpoints, which draw on the separate **core**
quota. They cover listing the fields and items, adding an issue, and setting
Status or Priority, under the same pacing. They do **not** cover editing a
draft card's body, which still needs GraphQL. REST uses **numeric** ids for
fields and items, not the `PVTSSF_…` / `PVTI_…` node ids above; option ids are
the same short ids `opt` returns.

```sh
P=/orgs/modelcontextprotocol/projectsV2/43
RFIELDS=$(gh api "$P/fields") || RFIELDS=   # once per session, like FIELDS
# rfield <Field> → its numeric REST id; ropt <Field> <Option> → the option id.
rfield() { jq -r '.[] | select(.name == $ARGS.positional[0]) | .id' --args "$@" <<<"$RFIELDS"; }
ropt() {
  jq -r '$ARGS.positional as [$f, $o] | .[] | select(.name == $f)
    | .options[] | select(.name.raw == $o) | .id' --args "$@" <<<"$RFIELDS"
}
STATUS_FID=$(rfield Status); PRIORITY_FID=$(rfield Priority)

# The whole board with Status and Priority, once per batch. Captured before
# jq, so a failed page empties RBOARD instead of hiding behind jq's status.
RBOARD=$(gh api --paginate --slurp \
  "$P/items?per_page=100&fields=$STATUS_FID,$PRIORITY_FID") \
  && RBOARD=$(jq 'add' <<<"$RBOARD") || RBOARD=

# This repo's issue N → its card's numeric item id, from that one listing.
N=<ISSUE_NUMBER>
RITEM=$(jq -r --argjson n "$N" '.[] | select(.content_type=="Issue"
    and .content.number==$n
    and (.content.repository_url | endswith("/modelcontextprotocol/servers")))
  | .id' <<<"$RBOARD")

# Set one field: Status here; Priority is the same call with PRIORITY_FID.
STATUS_OPT=$(ropt Status "In Review")
if [ -n "$RITEM" ] && [ -n "$STATUS_FID" ] && [ -n "$STATUS_OPT" ]; then
  jq -n --argjson f "$STATUS_FID" --arg v "$STATUS_OPT" '{fields: [{id: $f, value: $v}]}' \
    | gh api -X PATCH "$P/items/$RITEM" --input -
else
  echo "no item, field or option id — nothing edited" >&2
fi

# Add an issue's card: by the issue's numeric id, not its number. The
# response's .id is the new item's numeric id; set its fields as above.
ISSUE_DBID=$(gh api repos/modelcontextprotocol/servers/issues/"$N" --jq .id) || ISSUE_DBID=
[ -n "$ISSUE_DBID" ] && jq -n --argjson i "$ISSUE_DBID" '{type: "Issue", id: $i}' \
  | gh api -X POST "$P/items" --input - --jq .id
```

## ⚠️ The option-deletion hazard

This section and its two subsections are copied verbatim from the MCP
Inspector's `board-ops`. Only the board number, the IDs, one cross-repo issue
reference and one link to a skill this repo does not have were changed, plus
two fixes to the recovery recipe from this repo's review: step 1 restores only
cards that held the deleted option, and step 3 stops on a failed edit. The
closing paragraph also no longer quotes the Inspector's option ids. The
incidents they describe happened on the Inspector's board; the mechanism is
GitHub's and applies to #43 unchanged. The option-id tables they mention are
the Inspector's; here, option ids are resolved by name (see [IDs](#ids)), so
there is no table to update, but any option id pasted into an issue, PR or
script is invalidated all the same.

**Never add, rename, or remove an option on a single-select board field (Status
or Priority) with the `updateProjectV2Field` GraphQL mutation unless you pass
every existing option's `id`.** That mutation does a **full replace** of the
option list: resending options by name/color/description without their `id`s
makes GitHub **delete all existing options and mint new ones**, which **orphans
that field's value on every card on the board** *and* invalidates every option
id in the tables above. This has happened once, on Status (~197 items
reconstructed by inference).

Safe alternatives, in order of preference:

1. **Add or rename an option in the GitHub web UI** (Project → the field's
   settings). This preserves the ids of untouched options.
   ⚠️ **Deleting is different, in the UI as much as in the API**: removing an
   option blanks that field's value on every card that held it, with no undo and
   no warning that says so.
2. If you must script it, first `gh api graphql` the current options **with their
   `id`s**, then call `updateProjectV2Field` echoing back every existing option
   **including its `id`**, appending only the new one.
   `ProjectV2SingleSelectFieldOptionInput.id` is an optional `String`, so a mixed
   list works. Verify afterward that no card lost its value — snapshot
   `gh project item-list … --format json --limit 2000` before and after, check
   each is complete the way the snapshot below does, and diff; don't just
   spot-check. Send those dumps to `$BOARD_TMP` too, for the reason above.

Both the `Incoming` Status option and the Urgent/High/Medium/Low Priority
options were added this way (modelcontextprotocol/inspector#1891), with the
before/after diff confirming all 264 cards kept their Status.

`gh project item-add` and `gh project item-edit` are always safe — they set a
card's value and never touch the field schema.

### Always snapshot before touching a field's options

One command, and it is the difference between a five-minute restore and
reconstructing statuses by inference:

⚠️ **Write it outside the repo.** The board is private, so a snapshot is a full
dump of item IDs and every card's Status and Priority. Left in the working tree
it is one `git add -A` away from being published in a PR (Copilot).

```sh
BOARD_TMP=$(mktemp -d)
gh project item-list 43 --owner modelcontextprotocol --format json --limit 2000 \
  > "$BOARD_TMP/board-snapshot.json"
# A truncated snapshot cannot restore the cards it dropped — refuse to proceed on one.
jq -e '(.items | length) == .totalCount' "$BOARD_TMP/board-snapshot.json" >/dev/null \
  && echo "snapshot: $BOARD_TMP/board-snapshot.json" \
  || { echo "SNAPSHOT INCOMPLETE — raise --limit and retake it before editing options" >&2
       rm -f "$BOARD_TMP/board-snapshot.json"; false; }
```

Note the printed path; you need it to recover.

### Recovering from a deleted option

This has happened twice — once via the API (~197 items, reconstructed by
inference) and once via the UI (the `Done` column, 247 items, restored from a
snapshot in minutes). With a snapshot the recovery is mechanical.

The recipe below is written for a deleted **Status** option. For a deleted
**Priority** option it is the same three steps with two substitutions: read
`.priority` instead of `.status` (`gh project item-list --format json` exposes
each single-select field under its lowercased name, so both keys are present),
and pass the Priority field id `PVTSSF_lADOCt2Azc4BcZgqzhjiM9M`.

```sh
# 0. Same temp dir the snapshot went to — keep every dump out of the worktree.
BOARD_TMP=${BOARD_TMP:-$(mktemp -d)}

# 1. Which cards lost their value? lost-ids.json holds ONLY the cards that are
#    blank now AND held the deleted option in the snapshot, and it is written
#    only when both dumps are complete. A card that was already blank, or that
#    someone cleared by hand, is listed and left alone. Step 3 refuses to run
#    without the file, so neither a truncated dump nor a missing snapshot can
#    turn into a silent no-op or an unconfirmed re-apply.
DELETED="<name of the deleted option>"   # e.g. Done
rm -f "$BOARD_TMP/lost-ids.json"
gh project item-list 43 --owner modelcontextprotocol --format json --limit 2000 \
  > "$BOARD_TMP/board-broken.json"
if ! jq -e '(.items | length) == .totalCount' "$BOARD_TMP/board-broken.json" >/dev/null; then
  echo "board-broken.json INCOMPLETE — raise --limit and re-run step 1" >&2
  rm -f "$BOARD_TMP/board-broken.json"
elif ! jq -e '(.items | length) == .totalCount' "$BOARD_TMP/board-snapshot.json" >/dev/null; then
  echo "no usable snapshot — cannot confirm what these cards held; not re-applying" >&2
else
  jq -n --slurpfile B "$BOARD_TMP/board-broken.json" \
        --slurpfile S "$BOARD_TMP/board-snapshot.json" --arg d "$DELETED" '
    ($S[0].items | map({key: .id, value: .status}) | from_entries) as $was
    | [$B[0].items[] | select(.status == null) | .id] as $blank
    | {lost:  [$blank[] | select($was[.] == $d)],
       other: [$blank[] | select($was[.] != $d) | {id: ., was: ($was[.] // "(none)")}]}' \
    > "$BOARD_TMP/blank.json" || rm -f "$BOARD_TMP/blank.json"
  if [ -s "$BOARD_TMP/blank.json" ]; then
    jq -r --arg d "$DELETED" '"to restore to \($d): \(.lost | length)",
      "blank but NOT restored: \(.other | length)", (.other[] | "  \(.id) was \(.was)")' \
      "$BOARD_TMP/blank.json"
    jq '.lost' "$BOARD_TMP/blank.json" > "$BOARD_TMP/lost-ids.json" \
      || rm -f "$BOARD_TMP/lost-ids.json"
  fi
fi

# 2. Recreate the option, echoing every surviving option's id (see above).
#    NOTE: the recreated option gets a NEW id — the deleted one never comes back.

# 3. Re-apply it to the orphaned cards.
if [ -s "$BOARD_TMP/lost-ids.json" ]; then
  for id in $(jq -r '.[]' "$BOARD_TMP/lost-ids.json"); do
    gh project item-edit --project-id PVT_kwDOCt2Azc4BcZgq --id "$id" \
      --field-id PVTSSF_lADOCt2Azc4BcZgqzhXCpm0 --single-select-option-id <NEW_OPTION_ID> \
      || { echo "item-edit failed on $id — stopping; re-run step 1 to see what is left" >&2; break; }
    sleep 8   # a sustained loop: see AGENTS.md "Pacing GitHub calls"
  done
else
  echo "no lost-ids.json — step 1 did not complete; nothing re-applied" >&2
fi
```

Step 3 is a sustained loop, so it sleeps 8 s between edits, long enough to stay
inside every limit in `AGENTS.md` **Pacing GitHub calls** for as long as it
runs: a restore of 250 cards takes about 35 minutes.

Step 1's join is the safety check: only a card that held the deleted option in
the snapshot is re-applied, so you don't overwrite a card that was already blank
or that someone legitimately cleared in the meantime. Read its "NOT restored"
list before running step 3.

Because the recreated option carries a **new id**, every reference to the old
id must be updated in the same change — `grep` the old id across the repo. This
skill resolves option ids by name and so holds none, but a script, issue or PR
that pasted one does.

## ⚠️ Two different "Priority" fields

An issue page shows two fields named Priority, and they are unrelated. **Ours is
the one under _Projects → Servers V2_.**

| Where it appears | What it is | Ours? |
| --- | --- | --- |
| **Projects → Servers V2 → Priority** | The **project board** field on #43 (`PVTSSF_lADOCt2Azc4BcZgqzhjiM9M`) | ✅ Yes |
| **Fields → Priority** (above _Projects_) | A GitHub **issue field**, `IFSS_kgDOAdAWeg`, defined at the **org** level and shared by every repo in it | ❌ No |

Nothing syncs them, in either direction, and they will happily disagree.
**Never delete the org-level field**: it belongs to the whole org. Don't set it
either; a value there is a _reporter's_ opinion, not the board's Priority.
