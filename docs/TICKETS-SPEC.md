# tickets — spec

Multi-writer ticket board: append-only per-writer event logs + a deterministic
fold. Deploys standalone (OneDrive-synced shared folders, non-technical
colleagues driving it through their own Claude sessions) as one stdlib-only
python file.

## Constraints

- **One file per writer, forever.** OneDrive conflict-copies corrupt
  multi-writer files; a single-writer file can only sync late, never fork.
  Locally, several processes append to one writer's file, so each append
  holds an OS lock (`events.lock` beside the events folder): plain append
  mode is not atomic between processes on Windows and loses or tears lines.
- **Writer id is derived, never manually set.** Basename of the user profile
  dir (`C:\Users\jsmith` → `jsmith`). `TICKETS_WRITER` env may override
  (agents), but nothing ever *requires* setting it.
  A command run inside a Claude Code session (`CLAUDE_CODE_SESSION_ID` set) writes as `claude`, never as
  the account it runs under, and its action carries the session id in `session`; the log shows it as
  `claude (3f7eb37d)`.
- **Single stdlib-only python file** (`tickets.py`, py3.10+), deployed by
  copying the file. No git dependency in any code path.
- **Closure is never silent about evidence.** `close` hard-requires
  `--source`: free text — a document NAME is fine (no path needed), a commit,
  a url, a conversation description — or the explicit attestation fallback
  `person:<writer>` ("the person closing is the source"). The error message
  on a missing source explains exactly this. `close` reports a ticket closed
  only when the board, folded again after the write, shows it closed;
  otherwise it exits non-zero saying what the board shows instead. A map
  can't be closed while a ticket on it is still open: the error names them
  (close them, or move them off with `edit --map ""`).
- **Any character prints.** The CLI writes its output as UTF-8 whatever the
  system code page, so a ticket's text with characters outside cp1252 (a
  star, an approximately-equals sign) prints on Windows when the output goes
  to a pipe or a file, without `PYTHONIOENCODING`. A program reading it
  decodes UTF-8 (e.g. `subprocess.run(..., encoding="utf-8")`), not the code
  page.
- **Dates are external deadlines** (client, filing, a person waiting), never
  a schedule for agent work. Say so in `--due` help text.
- **Plain words in every human-facing output** (board, page, errors): readers
  are non-technical; no jargon, no internal type names.

## Store

```
<root>/config.json          {"prefix": "ACME-DOC", "name": "Acme TP documentation"}
<root>/events/<writer>.jsonl
<root>/board.md, board.html, board.csv   (generated only — never hand-edited)
```

Root: `--root DIR` or `TICKETS_ROOT` env; error with a plain explanation if
neither set or config.json missing. `tickets init --root DIR --prefix P
--name N` creates it. **Prefix is required and must be meaningful** — the
specific engagement/project (a client with three engagements = three roots,
three prefixes), never generic.

**Per-ticket prefix** (multi-project boards, e.g. the hub): a ticket may
carry its own short code (`open --prefix`, `edit --prefix`; blank reverts to
the board's), stored on the event, uppercased for display. A board whose
tickets all read the same prefix disambiguates nothing. **Each prefix numbers
from 1 independently.** A ticket's effective prefix is its own when set, else
the board's; `propose_n` at `open` = max number among live+closed tickets
*sharing that effective prefix*, + 1. So the first ticket under a new code is
`CODE-1` even on a board that already holds tickets under other codes.
`edit --prefix` keeps the ticket's number when that number is free in the
target code's space, otherwise the event carries the next free number there
and the fold applies it (the CLI prints the resulting key either way). The
permanent hex id never changes and is the reference that always resolves.
Resolution: a full key `PREFIX-n` matches within that prefix's space; a bare
`n` matches the board's own prefix first, then — if unique board-wide — any
single ticket carrying it, and errors with the candidate keys when several
prefixes share the number.

## Events

One JSON object per line: `{"ts": ISO-8601 seconds, "writer": str,
"verb": str, "id": hash, ...}` where `id` is the canonical ticket identity —
8 lowercase hex chars, random at `open`, carried by every later event (two
writers minting offline must not collide; if a collision ever happens anyway
the fold warns loudly and keeps the first — silent loss is never allowed).

Verbs: `open` (title, propose_n, optional owner/due/notes/prefix/kind/map/after/priority/stage/needs), `claim`
(owner ← writer unless `--owner`), `block` (reason), `reopen`, `close`
(source REQUIRED, optional note), `edit` (any of
title/owner/due/notes/prefix/kind/map/after/priority/stage/needs; `after` replaces the whole list), `update` (text — the ticket's one-line
"where this stands"; only the latest shows on board/page/csv, every earlier
one stays recoverable in the log because updates are appended events like
everything else), `comment` (text).

`ts` is the writing machine's local clock, so two machines' stamps can be
hours apart (a UTC cloud session beside a local-time PC). An action on an
existing ticket is therefore stamped now, or one second after that ticket's
latest action when that one is stamped at or after now: it always replays
after everything its writer saw, whichever clock wrote the earlier action.
Stored actions are never rewritten; this needs no migration.

## Maps and waits

For efforts too big for one session (the `wayfinder` skill). `kind` is empty
(plain work), `map`, `grilling` (a decision talked through with the person
who decides) or `design` (a question answered by a design doc; ccdesk's
`ccdesk work` runs it through its built-in design chain, so a kind audit keeps it). A `map` ticket charts one effort: its notes hold the
destination, the fog (not yet specified) and what is out of scope. `map` on another ticket is the map's
permanent id (the map must have kind `map`; a map with tickets on it can't
change kind). `after` is a list of permanent ids the ticket waits on; a
ticket can't wait on itself and a loop of waits is refused at write time.
Ids, never keys, are stored, so a prefix move never breaks a link.

Derived, never stored: a ticket **waits** while any `after` ticket is not
closed; it is **ready** when active (open or claimed, not blocked), not a map,
and waiting on nothing.

## Fold (deterministic — the board is computed, never stored)

Replay all events from all writer files, ordered by `(ts, opens first,
writer, line-number)`: an edit written in the same second as its ticket's
open, by another writer, replays after the open. Display number: honor `propose_n` (creator writes the next
free number in the ticket's effective-prefix space); if two tickets proposed
the same number **under the same prefix**, the later one (by replay order)
keeps the number **with a letter suffix** (`5` and `5b`) — nothing is ever
renumbered to a different number, so a clash between two tickets can never
move a third (next-free assignment would cascade through every later ticket
as late-syncing arrivals land; suffixes make the blast radius exactly the
colliding ticket, and even it keeps its numeral). The same number under two
different prefixes is not a clash and takes no suffix; an old board numbered
board-wide folds to identical keys under the per-prefix rule. Residual,
documented: a ticket's key can *gain* a suffix when a colliding earlier
ticket syncs in late; mutating verbs echo the resolved key + title so a
mis-typed key is visible. Status derivation: open → claimed (has owner) →
blocked / closed; `block` records its reason in a dedicated field (never
clobbering notes), `reopen` clears it. Later `edit` wins per field.

## CLI

`open, claim, close, block, reopen, edit, update, comment, show, board, ready,
map, view, serve, page, export, log, init`. Every ticket argument accepts bare `n`,
`PREFIX-n`, or the hash. `board`: terminal table (key, title, owner, due,
status), sorted due-first with overdue flagged, closed hidden unless `--all`.
`board` shows a waiting ticket's status as `waiting`. `ready [--map M]
[--prefix P] [--free]`: the ready tickets. `map`: every map with decided/total
and ready counts; `map -t M`: the map's notes, then its tickets under Decided
(with each close source), Ready, Waiting (on which) and Blocked (why).
`view`: open the up-to-date board in a browser. `page`: fully regenerate
`board.md` + `board.html` (self-contained inline CSS, no external assets,
readable on any machine). `export`: `board.csv`, Excel-friendly (UTF-8 BOM;
cells starting `=`/`+`/`-`/`@` get a leading apostrophe so Excel never runs
them as formulas). `log TICKET`: the event history, human-readable.

### serve (the interactive board)

Tiny web server on this machine only (127.0.0.1): per-run token in the URL +
Origin allowlist, writer derived server-side, all writes through the same
action core as the CLI, one action at a time across parallel browser threads.
Full read/write parity with the CLI: every verb is a button/form, and a
per-ticket History view (`GET /api/log?ticket=`) renders the same lines as
`tickets log`. Self-closing: the page heartbeats `/api/ping`, says goodbye on
tab close, and an idle watchdog shuts the server down when the last tab goes
quiet. `--no-open` suppresses auto-opening the browser.

## Tests + gate

`tests/test_tickets.py` (pytest): the fold (determinism under shuffled read
order, number clashes and moves suffix only the later ticket), id resolution,
status verbs, close's source rule, board/page/export output, maps and waits,
cross-process appends, and the local server (token and origin guard, actions,
idle exit). Each test guards a mistake nothing cheaper catches; the suite runs
in a few seconds. Gate: `python -m pytest tests/ -q`.

## Priority

`priority` says how much a ticket matters if it sits: `must` (something real stops or breaks if it is ignored), `later` (worth doing, nothing depends on it), or empty (not sorted yet; readers treat it as `must`, so nothing is hidden by accident). An edit with an empty value clears it.

`needs` says what the ticket's next run needs that only some machines have: `studio` (Roblox Studio, so the run cannot go to a machine without it), `pc` (this PC's own tools, such as `ccdesk gemini`, another local repo's tools or the review pages, but not Studio: the run stays on this PC and takes no Studio slot), `tod` (the work is done with Tod in an interactive session: no run is launched on it, and the session clears it when it hands the ticket back), comma-separated when there are several, `none` (judged: it needs none of them), or empty (not judged yet; the Roblox pipeline starts such a build or check in the cloud, which hands on with `NEEDS:` when it needs more). A game ticket is `none` unless Studio is the only way (a place file, a Studio-only API, physics play) or it needs this PC. Anything else is refused. An edit with an empty value clears it.

## Title and notes

`title` is the ticket's name, read in lists: asked to be under 100 characters (`TITLE_MAX`, said in `open --help`) and never refused for length: a retry costs more than a long title (Tod, 2026-11-28). Everything else about the ticket (what is wrong, where, the plan, the file to read) goes in `notes`.

## Stage

`stage` says where a piece of work stands on its way to shipped: `build`, `check`, `play`, in that order, or empty (the ticket is not on the pipeline). A ticket may enter at any stage and skip stages (a bug starts at `build`); whoever finishes a stage moves it with `edit --stage`. `play` (try the built thing) is the stage that waits on the board's owner, not on a session: a reader gathers every ticket at it into a single ask per project. `close` ends the pipeline; the stage a closed ticket last held stays on it. `map -t M` shows a ticket's stage in place of its kind.
