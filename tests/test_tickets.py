"""Tests for tickets.py — the multi-writer ticket board.

Roots live under tmp_path; the writer id is controlled with the TICKETS_WRITER
environment variable (monkeypatched) so tests never depend on the machine's
real user account. Each test guards a mistake an edit could plausibly make that
nothing cheaper (reading the code, opening the page) would catch.
"""

import contextlib
import http.client
import json
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tickets  # noqa: E402


# --------------------------------------------------------------------------- #
# Helpers                                                                      #
# --------------------------------------------------------------------------- #


def run(*argv):
    """Run the CLI, return the exit code (raises SystemExit on error paths)."""
    return tickets.main(list(argv))


def as_writer(monkeypatch, name):
    monkeypatch.setenv("TICKETS_WRITER", name)


def make_board(tmp_path, monkeypatch, writer="alice", prefix="ACME-DOC",
               name="Acme documentation 2026"):
    root = str(tmp_path / "board")
    as_writer(monkeypatch, writer)
    run("init", "--root", root, "--prefix", prefix, "--name", name)
    return root


def write_raw(root, writer, events):
    """Write events straight to a writer's file (bypassing the CLI) so tests
    can stage exact timestamps and orderings."""
    os.makedirs(os.path.join(root, "events"), exist_ok=True)
    path = os.path.join(root, "events", f"{writer}.jsonl")
    with open(path, "a", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev) + "\n")


def _keys(root, prefix="ACME-DOC"):
    b = tickets.board_state(root)
    return {t["id"]: tickets.key_of(prefix, t) for t in b.values()}


def _ticket_by_n(root, n):
    for t in tickets.board_state(root).values():
        if t["n"] == n:
            return t
    raise AssertionError(f"no ticket {n}")


def _events(root, writer):
    path = os.path.join(root, "events", f"{writer}.jsonl")
    return [json.loads(line) for line in open(path, encoding="utf-8")]


def _read_forward_reverse(root, monkeypatch):
    """Fold the board with the events read in both directions; assert the
    keys are identical (determinism) and return them once."""
    real_listdir = os.listdir
    monkeypatch.setattr(tickets.os, "listdir",
                        lambda p: sorted(real_listdir(p)))
    forward = _keys(root)
    monkeypatch.setattr(tickets.os, "listdir",
                        lambda p: sorted(real_listdir(p), reverse=True))
    reverse = _keys(root)
    assert forward == reverse
    return forward


def _open_ev(ts, writer, tid, n, prefix=None, title="t"):
    ev = {"ts": ts, "writer": writer, "verb": "open", "id": tid,
          "title": title, "propose_n": n}
    if prefix:
        ev["prefix"] = prefix
    return ev


# --------------------------------------------------------------------------- #
# init, root, writer                                                           #
# --------------------------------------------------------------------------- #


def test_init_creates_config_events_dir_and_windowless_launcher(
        tmp_path, monkeypatch):
    root = make_board(tmp_path, monkeypatch)
    cfg = json.load(open(os.path.join(root, "config.json"), encoding="utf-8"))
    assert cfg == {"prefix": "ACME-DOC", "name": "Acme documentation 2026"}
    assert os.path.isdir(os.path.join(root, "events"))
    text = open(os.path.join(root, "Open board.cmd"), encoding="utf-8").read()
    assert "serve" in text and "pythonw" in text and "%~dp0" in text


def test_root_missing_or_not_a_board_is_a_plain_error(tmp_path, monkeypatch,
                                                       capsys):
    monkeypatch.delenv("TICKETS_ROOT", raising=False)
    as_writer(monkeypatch, "alice")
    with pytest.raises(SystemExit):
        run("board")
    empty = str(tmp_path / "empty")
    os.makedirs(empty)
    with pytest.raises(SystemExit):
        run("board", "--root", empty)
    assert "not a board yet" in capsys.readouterr().err


def test_root_from_env(tmp_path, monkeypatch, capsys):
    root = make_board(tmp_path, monkeypatch)
    monkeypatch.setenv("TICKETS_ROOT", root)
    run("open", "from env ticket")
    assert "ACME-DOC-1" in capsys.readouterr().out


def test_a_command_inside_a_claude_session_writes_as_claude_with_its_session(monkeypatch, tmp_path):
    root = make_board(tmp_path, monkeypatch)
    monkeypatch.delenv("TICKETS_WRITER", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "3f7eb37d-aaaa")
    assert tickets.writer_id() == "claude"
    t = tickets.act_open(root, title="x")
    ev = [e for e in tickets.sorted_events(root) if e.get("id") == t["id"]][0]
    assert ev["writer"] == "claude" and ev["session"] == "3f7eb37d-aaaa"


def test_writer_from_home_basename_and_filename_safe(monkeypatch):
    monkeypatch.delenv("TICKETS_WRITER", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(os.path, "expanduser", lambda p: r"C:\Users\jsmith")
    assert tickets.writer_id() == "jsmith"
    monkeypatch.setenv("TICKETS_WRITER", "j smith/2")
    assert "/" not in tickets.writer_id() and " " not in tickets.writer_id()


def test_each_writer_gets_own_file(tmp_path, monkeypatch):
    root = make_board(tmp_path, monkeypatch, writer="alice")
    run("open", "alice ticket", "--root", root)
    as_writer(monkeypatch, "bob")
    run("open", "bob ticket", "--root", root)
    files = sorted(os.listdir(os.path.join(root, "events")))
    assert files == ["alice.jsonl", "bob.jsonl"]


# --------------------------------------------------------------------------- #
# the fold: determinism and number clashes                                     #
# --------------------------------------------------------------------------- #


def test_fold_deterministic_under_shuffled_read_order(tmp_path, monkeypatch):
    root = make_board(tmp_path, monkeypatch)
    write_raw(root, "alice", [
        _open_ev("2026-08-16T09:00:00", "alice", "aaaaaa", 1),
        _open_ev("2026-08-16T09:05:00", "alice", "cccccc", 3),
    ])
    write_raw(root, "bob", [_open_ev("2026-08-16T09:02:00", "bob", "bbbbbb", 2)])
    real_listdir = os.listdir
    monkeypatch.setattr(tickets.os, "listdir", lambda p: sorted(real_listdir(p)))
    b1 = {t["id"]: t["n"] for t in tickets.board_state(root).values()}
    monkeypatch.setattr(tickets.os, "listdir",
                        lambda p: sorted(real_listdir(p), reverse=True))
    b2 = {t["id"]: t["n"] for t in tickets.board_state(root).values()}
    assert b1 == b2 == {"aaaaaa": 1, "bbbbbb": 2, "cccccc": 3}


def test_propose_collision_gets_letter_suffix_no_renumber(tmp_path, monkeypatch):
    root = make_board(tmp_path, monkeypatch)
    # Ticket #1 exists; two writers both, unaware of each other, propose #2.
    write_raw(root, "seed", [_open_ev("2026-08-16T08:00:00", "seed", "111111", 1)])
    # Same timestamp -> tie broken by writer name: alice < bob.
    write_raw(root, "alice", [_open_ev("2026-08-16T09:00:00", "alice", "aaaaaa", 2)])
    write_raw(root, "bob", [_open_ev("2026-08-16T09:00:00", "bob", "bbbbbb", 2)])
    keys = _keys(root)
    assert keys["111111"] == "ACME-DOC-1"
    assert keys["aaaaaa"] == "ACME-DOC-2"   # winner keeps the plain number
    assert keys["bbbbbb"] == "ACME-DOC-2b"  # loser keeps the number + letter


def test_late_sync_never_cascades(tmp_path, monkeypatch):
    """alice opens A (#1), bob opens B (#2); then carol's ticket from
    yesterday — also proposing #1 — syncs in late. Carol wins the plain #1
    (earlier timestamp), A becomes 1b, and B is untouched: a clash between two
    tickets can never move a third."""
    root = make_board(tmp_path, monkeypatch)
    write_raw(root, "alice", [_open_ev("2026-08-16T09:00:00", "alice", "aaaaaa", 1)])
    write_raw(root, "bob", [_open_ev("2026-08-16T09:05:00", "bob", "bbbbbb", 2)])
    before = _keys(root)
    assert before["aaaaaa"] == "ACME-DOC-1"
    assert before["bbbbbb"] == "ACME-DOC-2"
    write_raw(root, "carol", [_open_ev("2026-08-15T17:00:00", "carol", "cccccc", 1)])
    after = _keys(root)
    assert after["cccccc"] == "ACME-DOC-1"
    assert after["aaaaaa"] == "ACME-DOC-1b"  # only the collider is touched
    assert after["bbbbbb"] == "ACME-DOC-2"   # bystander never moves


def test_clash_is_per_prefix(tmp_path, monkeypatch):
    """Two offline opens into the same prefix both proposing 5 clash (5, 5b);
    the same number under a different prefix is no clash at all."""
    root = make_board(tmp_path, monkeypatch)
    write_raw(root, "alice", [_open_ev("2026-08-16T09:00:00", "alice", "aaaaaaaa", 5, "WEB")])
    write_raw(root, "bob", [_open_ev("2026-08-16T09:01:00", "bob", "bbbbbbbb", 5, "WEB")])
    write_raw(root, "carol", [_open_ev("2026-08-16T09:02:00", "carol", "cccccccc", 5, "SIDE")])
    keys = _keys(root)
    assert keys == {"aaaaaaaa": "WEB-5", "bbbbbbbb": "WEB-5b",
                    "cccccccc": "SIDE-5"}
    board = tickets.board_state(root)
    assert tickets.resolve_ticket(board, "ACME-DOC", "WEB-5b")["id"] == "bbbbbbbb"


def test_suffixed_key_resolves_on_the_board_prefix(tmp_path, monkeypatch):
    root = make_board(tmp_path, monkeypatch)
    write_raw(root, "alice", [_open_ev("2026-08-16T09:00:00", "alice", "aaaaaaaa", 5)])
    write_raw(root, "bob", [_open_ev("2026-08-16T09:01:00", "bob", "bbbbbbbb", 5)])
    board = tickets.board_state(root)
    assert tickets.resolve_ticket(board, "ACME-DOC", "5")["id"] == "aaaaaaaa"
    assert tickets.resolve_ticket(board, "ACME-DOC", "5b")["id"] == "bbbbbbbb"
    assert tickets.resolve_ticket(
        board, "ACME-DOC", "ACME-DOC-5b")["id"] == "bbbbbbbb"


def test_duplicate_id_across_writers_warns_not_silent(tmp_path, monkeypatch,
                                                      capsys):
    root = make_board(tmp_path, monkeypatch)
    write_raw(root, "alice", [_open_ev("2026-08-16T09:00:00", "alice", "aaaaaaaa", 1, title="alice's")])
    write_raw(root, "bob", [_open_ev("2026-08-16T09:01:00", "bob", "aaaaaaaa", 2, title="bob's")])
    board = tickets.board_state(root)
    err = capsys.readouterr().err
    assert board["aaaaaaaa"]["title"] == "alice's"   # first one kept
    assert "same id" in err and "bob" in err          # loss is loud, not silent


def test_an_edit_in_the_same_second_as_its_open_by_another_writer_is_kept(tmp_path, monkeypatch):
    """2026-11-26: the router set needs=pc on a ticket opened that second by tod; "router" sorted before "tod",
    the edit replayed before the open and was lost, and the job went to the cloud."""
    root = make_board(tmp_path, monkeypatch)
    write_raw(root, "tod", [_open_ev("2026-11-26T21:06:16", "tod", "aaaaaa", 1)])
    write_raw(root, "router", [{"ts": "2026-11-26T21:06:16", "writer": "router", "verb": "edit",
                                "id": "aaaaaa", "needs": "pc"}])
    assert tickets.board_state(root)["aaaaaa"]["needs"] == "pc"


def test_old_board_wide_log_folds_to_unchanged_keys(tmp_path, monkeypatch):
    """A log written under the old board-wide rule (propose_n = max-known+1
    across every prefix) folds to exactly the same keys under the per-prefix
    rule: events are never rewritten."""
    root = make_board(tmp_path, monkeypatch)
    write_raw(root, "legacy", [
        _open_ev("2026-08-16T09:00:00", "legacy", "d0000001", 1),
        _open_ev("2026-08-16T09:01:00", "legacy", "d0000002", 2, "WEB"),
        _open_ev("2026-08-16T09:02:00", "legacy", "d0000003", 3),
        _open_ev("2026-08-16T09:03:00", "legacy", "d0000004", 4, "WEB"),
        _open_ev("2026-08-16T09:04:00", "legacy", "d0000005", 5, "SIDE"),
    ])
    assert _keys(root) == {
        "d0000001": "ACME-DOC-1",
        "d0000002": "WEB-2",
        "d0000003": "ACME-DOC-3",
        "d0000004": "WEB-4",
        "d0000005": "SIDE-5",
    }


# Edits that move a ticket into another prefix must run through the same
# per-slot accounting as opens, or two offline writers can each drop a ticket
# into the same (prefix, number) slot and the board shows one key twice.


def test_two_offline_moves_into_same_slot_suffix(tmp_path, monkeypatch):
    """Each mover saw WEB-5 free, so neither edit carries a propose_n. The
    later mover (by replay order) takes the suffix; no third ticket moves."""
    root = make_board(tmp_path, monkeypatch)
    write_raw(root, "seed", [_open_ev("2026-08-16T08:00:00", "seed", "cccccccc", 7, "WEB")])
    write_raw(root, "alice", [
        _open_ev("2026-08-16T09:00:00", "alice", "aaaaaaaa", 5, "FOO"),
        {"ts": "2026-08-16T10:00:00", "writer": "alice", "verb": "edit",
         "id": "aaaaaaaa", "prefix": "WEB"},
    ])
    write_raw(root, "bob", [
        _open_ev("2026-08-16T09:00:00", "bob", "bbbbbbbb", 5, "BAR"),
        {"ts": "2026-08-16T10:01:00", "writer": "bob", "verb": "edit",
         "id": "bbbbbbbb", "prefix": "WEB"},
    ])
    keys = _read_forward_reverse(root, monkeypatch)
    assert keys["aaaaaaaa"] == "WEB-5"
    assert keys["bbbbbbbb"] == "WEB-5b"
    assert keys["cccccccc"] == "WEB-7"


@pytest.mark.parametrize("move_ts, open_ts, move_key, open_key", [
    ("2026-08-16T10:00:00", "2026-08-16T09:00:00", "WEB-5b", "WEB-5"),
    ("2026-08-16T09:00:00", "2026-08-16T10:00:00", "WEB-5", "WEB-5b"),
])
def test_open_and_move_into_same_slot_later_one_takes_the_suffix(
        tmp_path, monkeypatch, move_ts, open_ts, move_key, open_key):
    root = make_board(tmp_path, monkeypatch)
    write_raw(root, "carol", [_open_ev(open_ts, "carol", "cccccccc", 5, "WEB")])
    write_raw(root, "alice", [
        _open_ev("2026-08-16T08:00:00", "alice", "aaaaaaaa", 5, "FOO"),
        {"ts": move_ts, "writer": "alice", "verb": "edit",
         "id": "aaaaaaaa", "prefix": "WEB"},
    ])
    keys = _read_forward_reverse(root, monkeypatch)
    assert keys["aaaaaaaa"] == move_key
    assert keys["cccccccc"] == open_key


# --------------------------------------------------------------------------- #
# id resolution                                                                #
# --------------------------------------------------------------------------- #


def test_resolve_by_number_key_and_hash(tmp_path, monkeypatch):
    root = make_board(tmp_path, monkeypatch)
    run("open", "resolve me", "--root", root)
    tk = tickets.board_state(root)
    tid = _ticket_by_n(root, 1)["id"]
    for ref in ("1", "ACME-DOC-1", tid, "acme-doc-1"):
        assert tickets.resolve_ticket(tk, "ACME-DOC", ref)["id"] == tid
    with pytest.raises(SystemExit):
        tickets.resolve_ticket(tk, "ACME-DOC", "99")


def test_bare_number_across_prefixes(tmp_path, monkeypatch):
    """A bare number prefers the board's own prefix, accepts a number unique
    elsewhere, and dies naming every candidate when it is ambiguous."""
    root = make_board(tmp_path, monkeypatch)
    run("open", "board one", "--root", root)                     # ACME-DOC-1
    run("open", "web one", "--root", root, "--prefix", "web")    # WEB-1
    run("open", "web two", "--root", root, "--prefix", "web")    # WEB-2
    run("open", "side one", "--root", root, "--prefix", "side")  # SIDE-1
    run("open", "side two", "--root", root, "--prefix", "side")  # SIDE-2
    run("open", "side three", "--root", root, "--prefix", "side")  # SIDE-3
    tk = tickets.board_state(root)
    assert tickets.resolve_ticket(tk, "ACME-DOC", "1")["title"] == "board one"
    assert tickets.resolve_ticket(tk, "ACME-DOC", "3")["title"] == "side three"
    with pytest.raises(SystemExit) as excinfo:
        tickets.resolve_ticket(tk, "ACME-DOC", "2")
    assert "WEB-2" in str(excinfo.value) and "SIDE-2" in str(excinfo.value)


# --------------------------------------------------------------------------- #
# status: claim / block / close / reopen / edit                                #
# --------------------------------------------------------------------------- #


def test_claim_owner_defaults_to_writer_and_open_with_owner_is_claimed(
        tmp_path, monkeypatch):
    root = make_board(tmp_path, monkeypatch, writer="alice")
    run("open", "claim test", "--root", root)
    run("open", "owned at open", "--root", root, "--owner", "dana")
    run("open", "assigned", "--root", root)
    as_writer(monkeypatch, "bob")
    run("claim", "--root", root, "--ticket", "1")
    run("claim", "--root", root, "--ticket", "3", "--owner", "carol")
    t1, t2, t3 = (_ticket_by_n(root, n) for n in (1, 2, 3))
    assert (t1["owner"], t1["status"]) == ("bob", tickets.STATUS_CLAIMED)
    assert t2["status"] == tickets.STATUS_CLAIMED
    assert t3["owner"] == "carol"


def test_block_and_reopen_keep_notes_and_restore_status(tmp_path, monkeypatch):
    root = make_board(tmp_path, monkeypatch)
    run("open", "owned", "--root", root, "--owner", "alice",
        "--notes", "context from open")
    run("block", "--root", root, "--ticket", "1", "waiting on client")
    t = _ticket_by_n(root, 1)
    assert t["status"] == tickets.STATUS_BLOCKED
    assert t["notes"] == "context from open"        # never clobbered
    assert t["blocked_reason"] == "waiting on client"
    run("reopen", "--root", root, "--ticket", "1")
    t = _ticket_by_n(root, 1)
    # It had an owner, so reopening returns it to in-progress (claimed).
    assert t["status"] == tickets.STATUS_CLAIMED and t["blocked_reason"] == ""
    run("open", "unowned", "--root", root)
    run("close", "--root", root, "--ticket", "2", "--source", "done doc")
    run("reopen", "--root", root, "--ticket", "2")
    assert _ticket_by_n(root, 2)["status"] == tickets.STATUS_OPEN


def test_close_needs_a_source_and_keeps_it(tmp_path, monkeypatch, capsys):
    root = make_board(tmp_path, monkeypatch)
    run("open", "needs proof", "--root", root)
    with pytest.raises(SystemExit):
        run("close", "--root", root, "--ticket", "1")
    err = capsys.readouterr().err
    assert "source" in err.lower()
    assert "person:" in err          # the explicit attestation fallback
    run("close", "--root", root, "--ticket", "1",
        "--source", "Acme master file v3")
    t = _ticket_by_n(root, 1)
    assert t["status"] == tickets.STATUS_CLOSED
    assert t["source"] == "Acme master file v3"


def test_close_after_block_from_a_clock_ahead_still_closes(
        tmp_path, monkeypatch, capsys):
    """A block stamped by a machine whose clock runs ahead (a UTC cloud session
    beside a local-time PC) must not outrank the close written after it."""
    root = make_board(tmp_path, monkeypatch)
    run("open", "blocked then closed", "--root", root)
    tid = next(iter(tickets.board_state(root)))
    write_raw(root, "claude", [{"ts": "2999-01-01T10:00:00", "writer": "claude",
                                "verb": "block", "id": tid, "reason": "x"}])
    run("close", "-t", "1", "--root", root, "--source", "proof doc")
    assert tickets.board_state(root)[tid]["status"] == "closed"
    assert "Closed" in capsys.readouterr().out
    run("reopen", "-t", "1", "--root", root)
    assert tickets.board_state(root)[tid]["status"] == "open"


def test_close_that_does_not_land_is_an_error_not_a_proof_line(
        tmp_path, monkeypatch, capsys):
    root = make_board(tmp_path, monkeypatch)
    run("open", "raced", "--root", root)
    tid = next(iter(tickets.board_state(root)))
    real = tickets.append_event

    def append_then_race(r, ev):
        real(r, ev)
        if ev["verb"] == "close":   # someone's block lands after it
            write_raw(r, "zed", [{"ts": ev["ts"], "writer": "zed",
                                  "verb": "block", "id": tid, "reason": "y"}])
    monkeypatch.setattr(tickets, "append_event", append_then_race)
    with pytest.raises(SystemExit) as e:
        run("close", "-t", "1", "--root", root, "--source", "proof")
    assert e.value.code == 1
    out = capsys.readouterr()
    assert "proof:" not in out.out
    assert "still shows" in out.err


def test_edit_later_wins_per_field(tmp_path, monkeypatch):
    root = make_board(tmp_path, monkeypatch)
    run("open", "first title", "--root", root, "--due", "2026-09-01")
    run("edit", "--root", root, "--ticket", "1", "--title", "second title")
    run("edit", "--root", root, "--ticket", "1", "--title", "third title")
    t = _ticket_by_n(root, 1)
    assert t["title"] == "third title"
    assert t["due"] == "2026-09-01"   # untouched field survives


@pytest.mark.parametrize("field, first, second, bad", [
    ("priority", "must", "later", "urgent"),
    ("stage", "build", "play", "review"),
    # The pipeline treats an unjudged ticket as needing Studio, so `none` must
    # survive as its own value, and input is tidied before it is checked.
    ("needs", "none", " Studio ", "gpu"),
])
def test_choice_fields_set_change_clear_and_refuse_unknown(
        tmp_path, monkeypatch, field, first, second, bad):
    root = make_board(tmp_path, monkeypatch)
    run("open", "--root", root, f"--{field}", first, "a")

    def value():
        return _ticket_by_n(root, 1)[field]

    assert value() == first
    run("edit", "--root", root, "--ticket", "1", f"--{field}", second)
    assert value() == second.strip().lower()
    run("edit", "--root", root, "--ticket", "1", f"--{field}", "")
    assert value() == ""
    with pytest.raises(SystemExit):
        run("edit", "--root", root, "--ticket", "1", f"--{field}", bad)


# --------------------------------------------------------------------------- #
# the latest-status field (an append-only log; the board shows the newest)     #
# --------------------------------------------------------------------------- #


def test_update_latest_wins_history_kept_empty_refused(tmp_path, monkeypatch,
                                                       capsys):
    root = make_board(tmp_path, monkeypatch)
    run("open", "track me", "--root", root)
    with pytest.raises(SystemExit):
        run("update", "--root", root, "--ticket", "1", "   ")
    assert _ticket_by_n(root, 1)["update"] is None
    run("update", "--root", root, "--ticket", "1", "drafting section 2")
    run("update", "--root", root, "--ticket", "1", "sent for review")
    run("claim", "--root", root, "--ticket", "1", "--owner", "alice")
    run("comment", "--root", root, "--ticket", "1", "made progress")
    run("close", "--root", root, "--ticket", "1", "--source", "final doc")
    t = _ticket_by_n(root, 1)
    assert t["update"]["text"] == "sent for review"
    assert t["update"]["writer"] == "alice"
    capsys.readouterr()
    run("log", "--root", root, "--ticket", "1")
    out = capsys.readouterr().out
    for line in ("opened it", "drafting section 2", "sent for review",
                 "made progress", "closed it", "final doc"):
        assert line in out


# --------------------------------------------------------------------------- #
# board / page / export / view                                                 #
# --------------------------------------------------------------------------- #


def test_board_page_and_export_show_the_board(tmp_path, monkeypatch, capsys):
    root = make_board(tmp_path, monkeypatch)
    run("open", "late one", "--root", root, "--due", "2000-01-01")
    run("open", "hidden when closed", "--root", root)
    run("open", "danger <script> & co", "--root", root)
    run("open", "=2+5|cmd", "--root", root, "--owner", "@dana")
    run("close", "--root", root, "--ticket", "2", "--source", "proof")
    run("update", "--root", root, "--ticket", "1", "waiting on the client")
    capsys.readouterr()

    run("board", "--root", root)
    out = capsys.readouterr().out
    assert "late one" in out and "hidden when closed" not in out
    assert "past its deadline" in out
    assert "waiting on the client" in out
    run("board", "--root", root, "--all")
    assert "hidden when closed" in capsys.readouterr().out

    run("page", "--root", root)
    assert os.path.exists(os.path.join(root, "board.md"))
    html = open(os.path.join(root, "board.html"), encoding="utf-8").read()
    assert "late one" in html and "waiting on the client" in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    for bad in ("http://", "https://", "src=", "<link"):  # nothing from the net
        assert bad not in html

    run("export", "--root", root)
    raw = open(os.path.join(root, "board.csv"), "rb").read()
    assert raw.startswith(b"\xef\xbb\xbf")   # UTF-8 BOM for Excel
    text = raw.decode("utf-8-sig")
    assert "key,title,owner,due,status,latest update,as of,proof,id" in text
    assert "waiting on the client" in text
    assert "'=2+5|cmd" in text and "'@dana" in text   # formulas defused
    assert ",=2+5" not in text


def test_view_writes_current_page_to_temp_never_the_root(tmp_path, monkeypatch):
    root = make_board(tmp_path, monkeypatch)
    run("open", "fresh ticket", "--root", root)
    tmp = str(tmp_path / "faketemp")
    os.makedirs(tmp)
    import tempfile
    monkeypatch.setattr(tempfile, "gettempdir", lambda: tmp)
    run("view", "--root", root, "--no-open")
    page = os.path.join(tmp, "ticket-board-ACME-DOC.html")
    assert "fresh ticket" in open(page, encoding="utf-8").read()
    assert not os.path.exists(os.path.join(root, "board.html"))


def test_show_writes_characters_outside_the_code_page(tmp_path, monkeypatch):
    """Output to a pipe on Windows is cp1252; a star in the notes crashed show."""
    import io
    root = make_board(tmp_path, monkeypatch)
    run("open", "star", "--root", root, "--notes", "rated ★, ≈ 3 days")
    buf = io.BytesIO()
    pipe = io.TextIOWrapper(buf, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", pipe)
    assert run("show", "-t", "1", "--root", root) == 0
    sys.stdout.flush()
    assert "rated ★, ≈ 3 days" in buf.getvalue().decode("utf-8")


# --------------------------------------------------------------------------- #
# per-ticket prefixes (multi-project boards)                                   #
# --------------------------------------------------------------------------- #
# A ticket can carry its own short code. Each code numbers from 1 in its own
# space; the same number under two codes is not a clash and takes no letter.


def test_each_prefix_counts_independently(tmp_path, monkeypatch):
    root = make_board(tmp_path, monkeypatch)
    # Interleave the two spaces to prove the count is per-prefix, not order.
    run("open", "acme one", "--root", root)
    run("open", "web one", "--root", root, "--prefix", "  web ")  # tidied
    run("open", "acme two", "--root", root)
    run("open", "web two", "--root", root, "--prefix", "web")
    assert set(_keys(root).values()) == {"ACME-DOC-1", "ACME-DOC-2",
                                         "WEB-1", "WEB-2"}


def test_edit_prefix_keeps_number_when_free(tmp_path, monkeypatch, capsys):
    root = make_board(tmp_path, monkeypatch)
    run("open", "will move", "--root", root)       # ACME-DOC-1
    run("open", "stays put", "--root", root)       # ACME-DOC-2
    capsys.readouterr()
    run("edit", "--root", root, "--ticket", "1", "--prefix", "web")
    assert "WEB-1" in capsys.readouterr().out      # the new key is printed
    assert set(_keys(root).values()) == {"WEB-1", "ACME-DOC-2"}
    moved = _ticket_by_n(root, 1)
    assert moved["nsfx"] == ""
    # The old key's bare number and the new key both find the same ticket.
    tk = tickets.board_state(root)
    assert tickets.resolve_ticket(tk, "ACME-DOC", "WEB-1")["id"] == moved["id"]
    assert tickets.resolve_ticket(tk, "ACME-DOC", "1")["id"] == moved["id"]
    # A blank prefix goes back to the board's own code.
    run("edit", "--root", root, "--ticket", "1", "--prefix", "")
    assert set(_keys(root).values()) == {"ACME-DOC-1", "ACME-DOC-2"}


def test_edit_prefix_renumbers_on_collision(tmp_path, monkeypatch, capsys):
    root = make_board(tmp_path, monkeypatch)
    run("open", "acme one", "--root", root)                     # ACME-DOC-1
    run("open", "web one", "--root", root, "--prefix", "web")   # WEB-1
    capsys.readouterr()
    # Move ACME-DOC-1 into WEB, where 1 is taken — it takes the next free (2).
    run("edit", "--root", root, "--ticket", "ACME-DOC-1", "--prefix", "web")
    assert "WEB-2" in capsys.readouterr().out
    assert set(_keys(root).values()) == {"WEB-1", "WEB-2"}
    moved = tickets.resolve_ticket(tickets.board_state(root), "ACME-DOC", "WEB-2")
    assert moved["title"] == "acme one"
    assert moved["n"] == 2 and moved["nsfx"] == ""


# --------------------------------------------------------------------------- #
# maps and waits                                                               #
# --------------------------------------------------------------------------- #


def test_waiting_ticket_is_ready_once_what_it_waits_on_closes(
        tmp_path, monkeypatch, capsys):
    root = make_board(tmp_path, monkeypatch)
    run("open", "Gear rework", "--kind", "map", "--root", root)
    run("open", "Which metals?", "--kind", "grilling", "--map", "1",
        "--root", root)
    run("open", "Armour parts", "--map", "1", "--after", "2", "--root", root)
    capsys.readouterr()
    run("ready", "--map", "1", "--root", root)
    out = capsys.readouterr().out
    assert "Which metals?" in out and "Armour parts" not in out
    run("close", "-t", "2", "--source", "decisions/gear.md", "--root", root)
    capsys.readouterr()
    run("ready", "--root", root)
    out = capsys.readouterr().out
    assert "Armour parts" in out and "Gear rework" not in out  # maps never ready
    run("map", "-t", "1", "--root", root)
    out = capsys.readouterr().out
    assert "Decided:" in out and "decisions/gear.md" in out


def test_wait_loops_and_non_map_parents_are_refused(tmp_path, monkeypatch):
    root = make_board(tmp_path, monkeypatch)
    run("open", "A", "--root", root)
    run("open", "B", "--after", "1", "--root", root)
    with pytest.raises(SystemExit):
        run("edit", "-t", "1", "--after", "2", "--root", root)
    with pytest.raises(SystemExit):
        run("edit", "-t", "1", "--after", "1", "--root", root)
    with pytest.raises(SystemExit):
        run("open", "C", "--map", "1", "--root", root)  # 1 is not a map
    a = next(t for t in tickets.board_state(root).values() if t["title"] == "A")
    assert a["after"] == []


def test_close_map_with_open_tickets_refused(tmp_path, monkeypatch, capsys):
    root = make_board(tmp_path, monkeypatch)
    run("open", "the map", "--kind", "map", "--root", root)
    run("open", "on it", "--map", "1", "--root", root)
    run("open", "done on it", "--map", "1", "--root", root)
    run("close", "-t", "3", "--root", root, "--source", "doc")
    with pytest.raises(SystemExit):
        run("close", "-t", "1", "--root", root, "--source", "doc")
    err = capsys.readouterr().err
    assert "ACME-DOC-2" in err and "ACME-DOC-3" not in err
    assert _ticket_by_n(root, 1)["status"] != "closed"
    run("close", "-t", "2", "--root", root, "--source", "doc")
    assert run("close", "-t", "1", "--root", root, "--source", "doc") == 0


# --------------------------------------------------------------------------- #
# appends from several processes                                               #
# --------------------------------------------------------------------------- #


def test_concurrent_appends_from_several_processes_lose_no_line(tmp_path):
    """HUB-48: plain append mode is not atomic between processes on Windows; lines were lost and torn."""
    import subprocess
    from pathlib import Path
    here = Path(__file__).resolve().parent.parent
    target = tmp_path / "w.jsonl"
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from _common import append_with_retry\n"
            "for i in range(50): append_with_retry(sys.argv[2], 'x' * 300 + str(i) + chr(10))")
    procs = [subprocess.Popen([sys.executable, "-c", code, str(here), str(target)]) for _ in range(3)]
    assert all(p.wait() == 0 for p in procs)
    lines = target.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 150 and all(len(ln) >= 301 for ln in lines)


# --------------------------------------------------------------------------- #
# serve — the interactive local board                                          #
# --------------------------------------------------------------------------- #
# All writes go through the same append path the CLI uses; the server binds
# 127.0.0.1 on a free port. Tests run it in a background thread against a temp
# root, polling fast so stopping it costs no half-second wait.


@contextlib.contextmanager
def running_board(root):
    server = tickets.make_server(root)
    thread = threading.Thread(target=server.serve_forever,
                              kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield server, server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def api(port, method, path, token="__use__", origin=None, body=None,
        server=None):
    """One HTTP request to the board. Returns (status, parsed-json-or-bytes)."""
    conn = http.client.HTTPConnection("127.0.0.1", port)
    headers = {}
    if token == "__use__":
        token = server.token if server is not None else None
    if token is not None:
        headers["X-Tickets-Token"] = token
    if origin is not None:
        headers["Origin"] = origin
    payload = None
    if body is not None:
        payload = json.dumps(body)
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=payload, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    try:
        return resp.status, json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return resp.status, raw


def test_serve_page_board_and_log_reads(tmp_path, monkeypatch):
    root = make_board(tmp_path, monkeypatch, writer="fred")
    run("open", "gather data", "--root", root, "--owner", "bob",
        "--due", "2026-09-30")
    run("update", "--root", root, "--ticket", "1", "first pass done")
    with running_board(root) as (server, port):
        page_status, raw = api(port, "GET", "/", token=None)
        status, body = api(port, "GET", "/api/board", server=server,
                           origin=f"http://127.0.0.1:{port}")
        log_status, log = api(port, "GET", "/api/log?ticket=1", server=server)
        bad, err = api(port, "GET", "/api/log?ticket=99", server=server)
    # The page carries this run's token for its own JS, and fetches nothing
    # from the internet.
    assert page_status == 200
    html = raw.decode("utf-8")
    assert server.token in html
    for bad_bit in ("http://", "https://", "src=\"", "<link"):
        assert bad_bit not in html
    assert status == 200 and body["name"] == "Acme documentation 2026"
    t = body["active"][0]
    assert (t["key"], t["title"], t["owner"], t["due"]) == (
        "ACME-DOC-1", "gather data", "bob", "2026-09-30")
    for field in ("id", "status", "blocked_reason", "notes", "source",
                  "comments", "update"):
        assert field in t
    assert log_status == 200 and log["key"] == "ACME-DOC-1"
    joined = "\n".join(log["lines"])
    assert "opened it" in joined and "first pass done" in joined
    assert bad == 400 and "error" in err


def test_serve_refuses_a_missing_token_and_a_foreign_origin(tmp_path,
                                                            monkeypatch):
    root = make_board(tmp_path, monkeypatch, writer="alice")
    run("open", "existing", "--root", root)
    comment = {"verb": "comment", "ticket": "1", "text": "x"}
    with running_board(root) as (server, port):
        assert api(port, "GET", "/api/board", token=None)[0] == 403
        assert api(port, "GET", "/api/log?ticket=1", token=None)[0] == 403
        assert api(port, "POST", "/api/act", token=None, body=comment)[0] == 403
        assert api(port, "POST", "/api/act", server=server, body=comment,
                   origin="http://evil.example")[0] == 403
    assert [e["verb"] for e in _events(root, "alice")] == ["open"]


def test_serve_actions_land_in_the_servers_writers_file(tmp_path, monkeypatch):
    root = make_board(tmp_path, monkeypatch, writer="carol")
    with running_board(root) as (server, port):
        # A browser-side "writer" is ignored — the server derives it.
        assert api(port, "POST", "/api/act", server=server,
                   body={"verb": "open", "title": "do the thing",
                         "writer": "mallory"})[0] == 200
        for payload in (
            {"verb": "claim", "ticket": "1"},
            {"verb": "edit", "ticket": "1", "due": "2026-10-01",
             "owner": "harry", "prefix": "side"},
            {"verb": "block", "ticket": "1", "reason": "waiting on numbers"},
            {"verb": "reopen", "ticket": "1"},
            {"verb": "comment", "ticket": "1", "text": "made a start"},
            {"verb": "update", "ticket": "1", "text": "halfway"},
        ):
            assert api(port, "POST", "/api/act", server=server,
                       body=payload)[0] == 200
        status, body = api(port, "POST", "/api/act", server=server,
                           body={"verb": "close", "ticket": "1",
                                 "source": "master file v3"})
    assert status == 200
    assert os.listdir(os.path.join(root, "events")) == ["carol.jsonl"]
    verbs = [e["verb"] for e in _events(root, "carol")]
    assert verbs == ["open", "claim", "edit", "block", "reopen",
                     "comment", "update", "close"]
    t = _ticket_by_n(root, 1)
    assert (t["status"], t["source"]) == (tickets.STATUS_CLOSED, "master file v3")
    assert (t["owner"], t["due"]) == ("harry", "2026-10-01")
    assert tickets.key_of("ACME-DOC", t) == "SIDE-1"
    assert t["update"]["writer"] == "carol"
    # The reply carries the rebuilt board so the page redraws at once.
    assert "board" in body


def test_serve_bad_actions_are_400_with_a_plain_message(tmp_path, monkeypatch):
    root = make_board(tmp_path, monkeypatch, writer="alice")
    run("open", "keep me", "--root", root)
    with running_board(root) as (server, port):
        def act(**body):
            return api(port, "POST", "/api/act", server=server, body=body)
        cases = [
            (act(verb="claim"), "ticket"),                  # no ticket at all
            (act(verb="close", ticket="1"), "person:"),     # no source
            (act(verb="edit", ticket="1", title="  "), ""),
            (act(verb="update", ticket="1", text=""), "empty"),
        ]
    for (status, body), says in cases:
        assert status == 400 and says in body["error"]
    t = _ticket_by_n(root, 1)
    assert t["title"] == "keep me" and t["status"] == tickets.STATUS_OPEN


def test_serve_concurrent_opens_mint_distinct_tickets(tmp_path, monkeypatch):
    root = make_board(tmp_path, monkeypatch, writer="alice")
    results = []
    with running_board(root) as (server, port):
        def hit(i):
            results.append(api(port, "POST", "/api/act", server=server,
                               body={"verb": "open", "title": f"racer {i}"}))
        threads = [threading.Thread(target=hit, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
    assert all(status == 200 for status, _ in results)
    board = tickets.board_state(root)
    assert len(board) == 8                               # nothing dropped
    assert len({t["id"] for t in board.values()}) == 8   # all ids distinct
    assert len(_events(root, "alice")) == 8              # no torn lines



def test_serve_heartbeats_goodbye_and_idle_exit(tmp_path, monkeypatch):
    """Pings keep the server alive, the closing tab's goodbye puts it on a
    short fuse, and once the beats stop the watchdog shuts it down. Times are
    checked on the server's clock rather than waited out."""
    root = make_board(tmp_path, monkeypatch, writer="alice")
    monkeypatch.setenv("TICKETS_SERVE_IDLE", "15")
    monkeypatch.setenv("TICKETS_SERVE_GRACE", "0")
    server = tickets.make_server(root)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever,
                              kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    watchdog = tickets.start_idle_watchdog(server)
    try:
        server.last_seen -= 10
        assert api(port, "GET", "/api/ping", server=server)[0] == 200
        assert time.monotonic() - server.last_seen < 1     # the ping counted
        # The beacon carries its token in the query, like sendBeacon sends it.
        api(port, "POST", f"/api/goodbye?token={server.token}", token=None)
        fuse = server.last_seen + server.idle_limit - time.monotonic()
        assert 0 < fuse <= 3
        assert watchdog.is_alive()
        server.last_seen = time.monotonic() - server.idle_limit - 1  # fuse out
        watchdog.join(timeout=5)
        assert not watchdog.is_alive()
        thread.join(timeout=5)
        assert not thread.is_alive()       # serve_forever returned
    finally:
        server.server_close()
