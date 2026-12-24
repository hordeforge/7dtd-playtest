#!/usr/bin/env python3
"""Offline gate: pure-logic units of the host orchestrator (playtest_run.py).

The orchestrator's process-driving paths need real game binaries, but some
helpers are fully offline-testable and destructive enough to deserve their
own gate. Today: the fresh-save quarantine (the zdtd world state and the
prior-run client log evidence move under <logdir>/quarantine instead of being
hard-deleted; a regression there either wipes the wrong directories or
silently stops wiping), the host-fixture suite gate, and the startup config
validators (a bad timeout / port env value must fail fast with a named error
instead of crashing at argparse setup or timing out instantly), plus the
config summary redaction.
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import io
import json
import os
import pathlib
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))
import playtest_lock as pl  # noqa: E402
import playtest_log  # noqa: E402
import playtest_run  # noqa: E402
import playtest_targets  # noqa: E402

ROOT = _SCRIPTS.parent
SUITES_DIR = ROOT / "suites"
CATALOG_CS = ROOT / "Source" / "PlayTestMod" / "Catalog.cs"
PLAYTEST_RUN = _SCRIPTS / "playtest_run.py"

# Barrier names the orchestrator services only under want_fixtures. The
# unconditional handlers (chat_echo:, spawn_loadgen_*, teleport_persist_pad,
# apm_dump, spawn_vehicle:<class>) are deliberately absent here.
GATED_BARRIERS = frozenset(
    (
        "spawn_zombie",
        "kill_fixture_zombie",
        "spawn_trader",
        "spawn_vehicle",
        "kill_player",
        "settime_bloodmoon",
        "settime_day",
        "bot_spawn",
        "bot_player_near",
    )
)


def test_loadgen_structured_events_and_expectations() -> None:
    with tempfile.TemporaryDirectory(prefix="playtest-loadgen-events-") as td:
        path = Path(td) / "events.jsonl"
        path.write_text(
            "not json\n"
            '{"schema":"7dtd.loadgen.event.v1","type":"joined","botId":1,"entityId":171}\n'
            '{"schema":"7dtd.loadgen.event.v1","type":"state","entityId":171,"kind":"cvar","name":"protection","value":1}\n'
            '{"schema":"7dtd.loadgen.event.v1","type":"state","entityId":171,"kind":"cvar","name":"raw","value":4}\n'
            '{"schema":"7dtd.loadgen.event.v1","type":"state","entityId":171,"kind":"cvar","name":"net","value":4}\n'
            '{"schema":"7dtd.loadgen.event.v1","type":"state","entityId":171,"kind":"buff","name":"protected","active":true}\n',
            encoding="utf-8",
        )
        events = playtest_run.read_loadgen_events(path)
        assert playtest_run.loadgen_joined_entity(events) == 171
        assert playtest_run.loadgen_expectation_failures(
            events, ["protection=1"], ["protected=true"], ["net"], ["raw=net"]
        ) == []
        failures = playtest_run.loadgen_expectation_failures(
            events, ["protection=0.5"], ["protected=false"]
        )
        assert len(failures) == 2 and "CVar protection" in failures[0]
        assert "buff protected" in failures[1]

        # Every rejection path must surface as a named failure instead of a
        # silent pass: no joined event, unparseable expectation text, and
        # positive/equality expectations against missing state.
        assert playtest_run.loadgen_expectation_failures([], [], []) == [
            "no structured joined event"
        ]
        rejected = playtest_run.loadgen_expectation_failures(
            events,
            ["protection=abc"],
            ["protected=maybe"],
            ["missing_cvar"],
            ["net=also_missing"],
        )
        assert len(rejected) == 4, f"rejection paths drifted: {rejected}"
        assert "invalid CVar expectation" in rejected[0], rejected
        assert "invalid buff expectation" in rejected[1], rejected
        assert "missing_cvar expected positive" in rejected[2], rejected
        assert "net and also_missing expected equal" in rejected[3], rejected
        assert playtest_run.parse_cvar_value(
            "Player 171: protection = 1.25", "protection"
        ) == 1.25
        assert playtest_run.parse_cvar_value(
            "Player EntityPlayer has cvar protection: True. Value: 9.940732",
            "protection",
        ) == 9.940732
        assert playtest_run.parse_cvar_value(
            "Executing command 'cvar get protection -p 172'", "protection"
        ) is None
        # 1e999 overflows to inf; inf-inf is NaN and would pass an equality
        # oracle against another inf, so a non-finite telnet value is absent.
        assert playtest_run.parse_cvar_value(
            "Player 171: protection = 1e999", "protection"
        ) is None

        class Oracle(playtest_run.TelnetAdmin):
            def get_cvar(
                self, name: str, entity_id: int, timeout: float = 8.0
            ) -> float | None:
                return 4.0

        _, latest = playtest_run.loadgen_latest_state(events)
        assert playtest_run.server_cvar_oracle_failures(
            Oracle("127.0.0.1", 1, ""), 171, ["raw", "net"], latest
        ) == []

        class DriftOracle(Oracle):
            def get_cvar(
                self, name: str, entity_id: int, timeout: float = 8.0
            ) -> float | None:
                return 4.02

        assert playtest_run.server_cvar_oracle_failures(
            DriftOracle("127.0.0.1", 1, ""), 171, ["net"], latest, 0.05
        ) == []

        # Rejection direction: the oracle decides mp-suite verdicts, so an
        # implementation that stopped consulting the server or comparing
        # values would otherwise stay green here forever.
        class BeyondToleranceOracle(Oracle):
            def get_cvar(
                self, name: str, entity_id: int, timeout: float = 8.0
            ) -> float | None:
                return 4.5

        drift = playtest_run.server_cvar_oracle_failures(
            BeyondToleranceOracle("127.0.0.1", 1, ""), 171, ["raw", "net"], latest, 0.05
        )
        assert len(drift) == 2 and "CVar raw" in drift[0], f"drift missed: {drift}"
        assert "expected peer value" in drift[0] and "4.5" in drift[0], drift

        class DeadOracle(Oracle):
            def get_cvar(
                self, name: str, entity_id: int, timeout: float = 8.0
            ) -> float | None:
                return None

        dead = playtest_run.server_cvar_oracle_failures(
            DeadOracle("127.0.0.1", 1, ""), 171, ["net"], latest
        )
        assert len(dead) == 1 and "observed None" in dead[0], f"None not flagged: {dead}"

        # A name with no peer state event has nothing to compare against and
        # must fail, not silently pass.
        unobserved = playtest_run.server_cvar_oracle_failures(
            Oracle("127.0.0.1", 1, ""), 171, ["never_reported"], latest
        )
        assert len(unobserved) == 1 and "never_reported" in unobserved[0], unobserved


def test_loadgen_final_snapshot_streams_latest_state() -> None:
    """Final observer reduction preserves the whole-file oracle semantics."""
    with tempfile.TemporaryDirectory(prefix="playtest-loadgen-final-") as td:
        path = Path(td) / "events.jsonl"
        path.write_text(
            '{"schema":"7dtd.loadgen.event.v1","type":"state","entityId":108,"kind":"cvar","name":"before","value":1}\n'
            '{"schema":"7dtd.loadgen.event.v1","type":"joined","entityId":107}\n'
            '{"schema":"7dtd.loadgen.event.v1","type":"state","entityId":107,"kind":"cvar","name":"old","value":2}\n'
            '{"schema":"7dtd.loadgen.event.v1","type":"joined","entityId":108}\n'
            '{"schema":"7dtd.loadgen.event.v1","type":"state","entityId":108,"kind":"cvar","name":"before","value":3}\n'
            '{"schema":"7dtd.loadgen.event.v1","type":"state","entityId":108,"kind":"buff","name":"ready","active":true}\n',
            encoding="utf-8",
        )
        events = playtest_run.read_loadgen_events(path)
        expected = playtest_run.loadgen_latest_state(events)
        got = playtest_run.read_loadgen_latest_state(path)
    assert got == expected, (got, expected)
    assert playtest_run.loadgen_expectation_failures_from_latest(
        got[0], got[1], ["before=3"], ["ready=true"]
    ) == []
    print("PASS loadgen_final_snapshot streams compact latest observer state")


def test_loadgen_expectations_reject_non_finite_values() -> None:
    """NaN/inf must fail expectations, never pass them: every comparison on
    NaN is False, so an '=nan' typo or a non-finite observed value would
    otherwise read as a green verdict against any state."""
    nan = float("nan")
    inf = float("inf")
    events = [
        {"type": "joined", "botId": 1, "entityId": 171},
        {"type": "state", "entityId": 171, "kind": "cvar", "name": "x",
         "value": 4.0},
        # Python JSON producers may emit bare NaN/Infinity tokens.
        {"type": "state", "entityId": 171, "kind": "cvar", "name": "nan_cvar",
         "value": nan},
        {"type": "state", "entityId": 171, "kind": "cvar", "name": "inf_cvar",
         "value": inf},
    ]

    # Non-finite expected text is a bad expectation, not a wildcard match-all.
    rejected = playtest_run.loadgen_expectation_failures(
        events, ["x=nan", "x=inf", "x=1e999"], [], [], []
    )
    assert len(rejected) == 3, rejected
    assert all("invalid CVar expectation" in r for r in rejected), rejected

    # Non-finite observed values fail exact / positive / equal expectations.
    failed = playtest_run.loadgen_expectation_failures(
        events,
        ["nan_cvar=4"],
        [],
        ["nan_cvar", "inf_cvar"],
        ["nan_cvar=inf_cvar", "x=x"],
    )
    assert len(failed) == 4, failed

    # The server oracle must flag a non-finite peer value instead of letting
    # the NaN comparison (always False) pass any server value.
    class FixedOracle(playtest_run.TelnetAdmin):
        def get_cvar(
            self, name: str, entity_id: int, timeout: float = 8.0
        ) -> float | None:
            return 4.0

    _, latest = playtest_run.loadgen_latest_state(events)
    oracle_failures = playtest_run.server_cvar_oracle_failures(
        FixedOracle("127.0.0.1", 1, ""), 171, ["nan_cvar"], latest
    )
    assert len(oracle_failures) == 1 and "nan_cvar" in oracle_failures[0], (
        oracle_failures
    )
    print(
        "PASS loadgen_expectations_non_finite nan/inf expectations and states rejected"
    )


def test_loadgen_oracle_survives_extreme_and_boolean_values() -> None:
    """Regression pins for the OverflowError the loadgen fuzzer found: JSON
    integers are unbounded, so a hostile events file with a 400-digit value
    made float() raise past the old isinstance guard and crashed the verdict
    path. Booleans are int subclasses, so "value": true compared as 1.0 and
    "entityId": true became the bot id; both must read as malformed instead."""
    huge = 10 ** 400
    events = [
        {"type": "joined", "botId": 1, "entityId": 171},
        {"type": "state", "entityId": 171, "kind": "cvar", "name": "huge", "value": huge},
        {"type": "state", "entityId": 171, "kind": "cvar", "name": "truthy", "value": True},
        {"type": "joined", "botId": 2, "entityId": True},
    ]
    # The newest joined event wins, but a boolean id is not an entity id.
    assert playtest_run.loadgen_joined_entity(events) == 171, (
        playtest_run.loadgen_joined_entity(events)
    )
    assert playtest_run.loadgen_joined_entity(
        [{"type": "joined", "entityId": True}]
    ) is None, "boolean entityId accepted as the bot"

    failures = playtest_run.loadgen_expectation_failures(
        events,
        ["huge=0", "truthy=1"],
        [],
        ["huge", "truthy"],
        ["huge=truthy"],
    )
    assert len(failures) == 5, f"hostile values must fail, never crash: {failures}"
    assert all(isinstance(f, str) for f in failures), failures

    class FixedOracle(playtest_run.TelnetAdmin):
        def get_cvar(
            self, name: str, entity_id: int, timeout: float = 8.0
        ) -> float | None:
            return 4.0

    _, latest = playtest_run.loadgen_latest_state(events)
    oracle_failures = playtest_run.server_cvar_oracle_failures(
        FixedOracle("127.0.0.1", 1, ""), 171, ["huge", "truthy"], latest
    )
    assert len(oracle_failures) == 2, f"oracle must flag both: {oracle_failures}"
    assert all("expected peer value" in f for f in oracle_failures), oracle_failures
    print(
        "PASS loadgen_oracle_extremes huge-int OverflowError and bool values contained"
    )


def test_loadgen_observer_wiring_is_generic() -> None:
    source = PLAYTEST_RUN.read_text(encoding="utf-8")
    for flag in (
        "--loadgen-observe-cvar",
        "--loadgen-observe-buff",
        "--loadgen-expect-cvar",
        "--loadgen-expect-cvar-positive",
        "--loadgen-expect-cvar-equal",
        "--loadgen-expect-buff",
        "--loadgen-server-cvar-oracle",
        "--loadgen-server-cvar-tolerance",
        "--loadgen-teleport",
    ):
        assert flag in source
    # The poll loop must drain loadgen events incrementally (LoadgenEventReader),
    # not re-read + re-parse the whole JSONL file every iteration.
    assert "loadgen_joined_entity(loadgen_event_reader.drain())" in source
    assert (
        "loadgen_event_reader = LoadgenEventReader(loadgen_events_path)" in source
    )
    # The final verdict retains only the selected bot's latest state, rather
    # than materializing every snapshot emitted during a long loadgen run.
    assert "read_loadgen_latest_state(" in source
    assert "teleportplayer {joined_entity}" in source


def test_loadgen_rebuilds_when_source_is_newer() -> None:
    source = PLAYTEST_RUN.read_text(encoding="utf-8")
    assert "exe.stat().st_mtime >= source_mtime" in source
    assert 'log("loadgen source is newer than its executable; rebuilding")' in source


def test_fresh_zdtd_world_moves_state_and_overlays_recoverably() -> None:
    """zdtd wipe: persisted state + chunk overlays go to quarantine; unrelated
    files stay; missing world dir is a noop."""
    with tempfile.TemporaryDirectory(prefix="playtest-fresh-") as td:
        qroot = Path(td) / "logdir" / "quarantine"
        world = Path(td) / "playtest_auto"
        world.mkdir()
        payloads = {
            "players.zsv": "players",
            "containers.zct": "containers",
            "c_0_0.zch": "chunk",
            "c_1_0.zch.bak": "chunk-bak",
        }
        for name, body in payloads.items():
            (world / name).write_text(body, encoding="utf-8")
        (world / "unrelated.txt").write_text("keep", encoding="utf-8")

        playtest_run.fresh_zdtd_world(world, qroot)

        for name in payloads:
            assert not (world / name).exists(), f"{name} must leave the world dir"
        assert (world / "unrelated.txt").is_file()
        entries = [p for p in qroot.iterdir() if p.is_dir()]
        assert len(entries) == 1, f"want one quarantine entry, got {entries}"
        for name, body in payloads.items():
            rel = "state" if not name.startswith("c_") else "chunks"
            moved = entries[0] / rel / name
            assert moved.is_file() and moved.read_text(encoding="utf-8") == body, (
                f"quarantined {name} must keep its content"
            )
        # Noop path: absent world must not create anything.
        before = sorted(p.name for p in qroot.iterdir())
        playtest_run.fresh_zdtd_world(Path(td) / "missing", qroot)
        assert sorted(p.name for p in qroot.iterdir()) == before
        print("PASS fresh_zdtd_world state+chunks quarantined, unrelated kept")


def test_prune_quarantine_keeps_newest_entries() -> None:
    """Prune deletes oldest entries past QUARANTINE_KEEP (files included)."""
    with tempfile.TemporaryDirectory(prefix="playtest-fresh-") as td:
        qroot = Path(td) / "q"
        qroot.mkdir()
        names = [f"{i:04d}-entry" for i in range(6)]
        for i, name in enumerate(names):
            if i == 0:
                (qroot / name).write_text("old-log", encoding="utf-8")
            else:
                (qroot / name).mkdir()

        playtest_run.prune_quarantine(qroot, keep=5)

        left = sorted(p.name for p in qroot.iterdir())
        assert left == names[1:], f"oldest entry (a file) must go first: {left}"
        print("PASS prune_quarantine newest kept, oldest file+dirs dropped")


def test_prune_run_artifacts_keeps_newest_per_pattern() -> None:
    """Run artifacts accumulate one report+junit pair per run forever without
    a bound. Prune is per pattern so a kept report never loses its junit
    twin, and unrelated logdir files are untouched."""
    with tempfile.TemporaryDirectory(prefix="playtest-artifacts-") as td:
        logdir = Path(td) / "cache"
        logdir.mkdir()
        reports = [f"report-{1700000000 + i}.json" for i in range(7)]
        junits = [f"junit-{1700000000 + i}.xml" for i in range(6)]
        for name in reports + junits:
            (logdir / name).write_text("{}", encoding="utf-8")
        (logdir / "server-orch.log").write_text("keep me", encoding="utf-8")

        playtest_run.prune_run_artifacts(logdir, keep=5)

        left_reports = sorted(p.name for p in logdir.glob("report-*.json"))
        assert left_reports == reports[-5:], f"newest 5 reports kept: {left_reports}"
        left_junits = sorted(p.name for p in logdir.glob("junit-*.xml"))
        assert left_junits == junits[-5:], f"newest 5 junits kept: {left_junits}"
        assert (logdir / "server-orch.log").is_file(), "unrelated files untouched"

        # keep<=0 disables pruning entirely (opt-out for scripted evidence).
        playtest_run.prune_run_artifacts(logdir, keep=0)
        assert len(list(logdir.glob("report-*.json"))) == 5
        print("PASS prune_run_artifacts newest kept per pattern, others untouched")


def test_prune_run_artifacts_warns_on_a_failed_delete() -> None:
    """A prune that cannot delete must say so. This bound is the only thing
    keeping the logdir from growing without limit, so a silently undeleted
    report reads as a pruned run while the bytes stay."""
    with tempfile.TemporaryDirectory(prefix="playtest-artifacts-") as td:
        logdir = Path(td) / "cache"
        logdir.mkdir()
        names = [f"report-{1700000000 + i}.json" for i in range(3)]
        for name in names:
            (logdir / name).write_text("{}", encoding="utf-8")

        errbuf = io.StringIO()
        with (
            mock.patch.object(Path, "unlink", side_effect=OSError("busy")),
            contextlib.redirect_stderr(errbuf),
        ):
            playtest_run.prune_run_artifacts(logdir, keep=1)

        noise = errbuf.getvalue()
        assert names[0] in noise, f"prune must name the undeleted artifact: {noise!r}"
        assert "busy" in noise, f"prune must carry the OS error: {noise!r}"
        assert sorted(p.name for p in logdir.glob("report-*.json")) == names, (
            "a failed prune leaves the artifact in place, never half-removed"
        )
        print("PASS prune_run_artifacts reports an undeleted artifact and keeps it")


def test_prune_run_artifacts_wired_into_main() -> None:
    """Every path that writes timestamped artifacts into <logdir> must prune,
    or the bound silently stops covering new writers (rejoin-abort path and
    the final report path both land there)."""
    text = PLAYTEST_RUN.read_text(encoding="utf-8")
    calls = len(re.findall(r"prune_run_artifacts\(args\.logdir, protect=", text))
    # One definition reference inside main() per artifact-writing exit path;
    # the def line itself does not match this exact call shape.
    assert calls == 2, (
        f"expected prune after both report-writing paths, found {calls} calls"
    )
    # Every call must protect the pair it just wrote: a backwards clock step
    # makes those names sort as the oldest in the directory.
    for line in text.splitlines():
        if "prune_run_artifacts(args.logdir" in line:
            assert "report_path" in line and "junit_path" in line, (
                f"prune call does not protect the artifacts just written: {line.strip()}"
            )
    print("PASS prune_run_artifacts wired after both report-writing paths")


def test_prune_never_deletes_what_this_run_just_wrote() -> None:
    """A wall-clock step backwards must not cost a run its own evidence.

    Artifact names carry a wall-clock stamp, and the prune keeps the newest
    names. Step the clock back between two runs (NTP correction, a restored
    VM snapshot) and this run's report sorts as the oldest entry in the
    directory, so an unprotected prune deletes the report the operator is
    about to read and keeps the ones the clock now calls older.
    """
    with tempfile.TemporaryDirectory(prefix="playtest-artifacts-") as td:
        logdir = Path(td) / "cache"
        logdir.mkdir()
        # Six reports written before the clock step, all stamped ahead of the
        # one the stepped-back clock produces next.
        for i in range(6):
            (logdir / f"report-{1700003600 + i}.json").write_text("{}", encoding="utf-8")
        (logdir / "junit-1700003600.xml").write_text("<x/>", encoding="utf-8")
        mine = logdir / "report-1700000000.json"
        mine_junit = logdir / "junit-1700000000.xml"
        mine.write_text("{}", encoding="utf-8")
        mine_junit.write_text("<x/>", encoding="utf-8")

        playtest_run.prune_run_artifacts(logdir, keep=2, protect=(mine, mine_junit))

        assert mine.is_file(), "the report this run just wrote was pruned"
        assert mine_junit.is_file(), "its junit twin was pruned"
        # The window is `keep` plus the paths this run just wrote: protection
        # is what stops the clock step from deleting this run's evidence, and
        # it must not become a way to keep the directory unbounded.
        left = sorted(p.name for p in logdir.glob("report-*.json"))
        assert left == [
            "report-1700000000.json",
            "report-1700003604.json",
            "report-1700003605.json",
        ], f"unexpected survivors: {left}"
        assert sorted(p.name for p in logdir.glob("junit-*.xml")) == [
            "junit-1700000000.xml",
            "junit-1700003600.xml",
        ]
        print("PASS prune_run_artifacts keeps a stepped-back run's own artifacts")


def test_prune_quarantine_keeps_the_entry_it_just_created() -> None:
    """Same backwards clock step, on the only copy of a swept-aside world.

    Quarantine entry names open with a UTC wall-clock stamp, so an entry
    created after a backwards step sorts as the oldest and the prune removes
    the data it exists to preserve, while warning about a different entry.
    """
    with tempfile.TemporaryDirectory(prefix="playtest-fresh-") as td:
        qroot = Path(td) / "q"
        qroot.mkdir()
        for i in range(5):
            (qroot / f"20260928T0{i}0000Z-world").mkdir()
        mine = qroot / "20260927T230000Z-world"
        mine.mkdir()
        (mine / "world").write_text("the only copy", encoding="utf-8")

        errbuf = io.StringIO()
        with contextlib.redirect_stderr(errbuf):
            playtest_run.prune_quarantine(qroot, keep=2, protect=(mine,))

        assert (mine / "world").is_file(), "quarantine pruned the entry it created"
        assert len(list(qroot.iterdir())) == 3, (
            "the window is keep plus the entry this run created, not unbounded"
        )
        assert "only copy" not in errbuf.getvalue(), (
            f"the protected entry must not be reported as pruned: {errbuf.getvalue()!r}"
        )
        print("PASS prune_quarantine protects the entry this run created")


def _main_source() -> str:
    tree = ast.parse(PLAYTEST_RUN.read_text(encoding="utf-8"))
    mains = [
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main"
    ]
    assert len(mains) == 1, "expected exactly one main() definition"
    segment = ast.get_source_segment(PLAYTEST_RUN.read_text(encoding="utf-8"), mains[0])
    assert segment is not None
    return segment


def test_run_artifacts_are_written_owner_only() -> None:
    """The report, junit XML, run-ended marker and apm dump are this run's
    evidence and carry the operator's home directory, the world name and the
    server's internal dump. They are created through write_text_atomic, so a
    0644 file at the umask default is readable by every local user; the
    published file and its temp file must both be 0600."""
    with tempfile.TemporaryDirectory(prefix="playtest-artifact-mode-") as td:
        logdir = Path(td)
        target = logdir / "report-1.json"
        playtest_run.write_text_atomic(target, "{}\n")
        assert stat.S_IMODE(target.stat().st_mode) == 0o600, (
            oct(stat.S_IMODE(target.stat().st_mode))
        )
        # The temp file is gone, and a reader watching the directory during the
        # write never saw a wider mode on it.
        assert sorted(p.name for p in logdir.iterdir()) == ["report-1.json"]
        playtest_run.write_text_atomic(target, '{"a":1}\n')
        assert target.read_text(encoding="utf-8") == '{"a":1}\n', "rewrite still lands"
    print("PASS run artifacts are published 0600, temp file excluded from the read")


def test_run_ended_marker_is_per_run() -> None:
    """<logdir>/run-ended is this run's end signal, in a directory every run
    shares. A run killed before its poll loop ends leaves the marker behind,
    and the capture loops that end on it would then stop the moment a rerun
    starts instead of photographing it, so main() clears it once it holds the
    lock (after the acquire, so a refused run leaves the holder's marker
    alone) and clearing twice is a no-op."""
    with tempfile.TemporaryDirectory(prefix="playtest-run-ended-") as td:
        logdir = Path(td)
        marker = logdir / playtest_run.RUN_ENDED_NAME
        marker.write_text("done\n", encoding="utf-8")

        playtest_run.clear_run_ended_marker(logdir)
        assert not marker.exists(), "a rerun must not inherit the last run's marker"
        playtest_run.clear_run_ended_marker(logdir)  # absent is fine, not an error

        playtest_run.write_run_ended_marker(logdir, "client_exit")
        assert marker.read_text(encoding="utf-8") == "client_exit\n"

    main_src = _main_source()
    assert "clear_run_ended_marker(args.logdir)" in main_src, (
        "main() never clears the previous run's run-ended marker"
    )
    assert main_src.index("playtest lock acquired") < main_src.index(
        "clear_run_ended_marker(args.logdir)"
    ), "the marker must be cleared only after this run holds the lock"
    print("PASS run-ended marker is per-run: cleared at start, written at the end")


def test_run_ended_marker_covers_every_terminal_path() -> None:
    """Every way out of the run body must leave the end marker behind.

    main() returns from a dozen places after it clears the marker (sandbox
    bring-up, a port still bound, a dedicated that would not start, the rejoin
    aborts, an exception unwinding), and a capture loop ends on the marker
    rather than on a timeout of its own. So the marker is published in the
    finally, once this run has cleared it, and the poll loop's own reason
    supersedes it. It also goes out after the report and junit it announces:
    a consumer that wakes on it and reads report-*.json must not find the
    previous run's evidence.
    """
    main_src = _main_source()
    assert 'run_ended["cleared"] = True' in main_src, (
        "main() never records that it cleared the marker, so the finally "
        "cannot tell a refused start from an owned run"
    )
    finally_block = main_src[main_src.rindex("\n    finally:"):]
    assert 'run_ended["cleared"] and not run_ended["written"]' in finally_block, (
        "the finally must publish run-ended for the paths that return from "
        "the run body before the poll loop decided the reason"
    )
    assert 'write_run_ended_marker(args.logdir, "error")' in finally_block, (
        "the fallback must name its own reason; a marker a consumer reads as "
        "`done` would be a lie"
    )
    assert "clear_run_ended_marker(args.logdir)" in main_src

    write = main_src.index("write_run_ended(run_end_reason)")
    report = main_src.index("write_report(report_path, payload)")
    junit = main_src.index("write_junit(junit_path")
    assert report < write and junit < write, (
        "run-ended must be published after the report and the junit it "
        "announces, or a capture loop wakes on it and reads last run's file"
    )
    print("PASS run-ended covers every terminal path and lands after the report")


def test_loadgen_events_truncated_before_this_run_reads_them() -> None:
    """The observer verdict is a whole-file read of loadgen_events.jsonl, and
    nothing else empties that file. Left in place it answers with the previous
    run's `joined` event, so a rerun that never reaches a loadgen barrier
    checks CVars and buffs against a bot that left hours ago."""
    with tempfile.TemporaryDirectory(prefix="playtest-loadgen-events-") as td:
        events = Path(td) / "loadgen_events.jsonl"
        events.write_text(
            json.dumps(
                {
                    "schema": "7dtd.loadgen.event.v1",
                    "type": "joined",
                    "entityId": 4242,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        stale = playtest_run.loadgen_joined_entity(
            playtest_run.read_loadgen_events(events)
        )
        assert stale == 4242, "precondition: the leftover run's bot is readable"

        playtest_run.truncate_file(events, "loadgen events")

        assert playtest_run.read_loadgen_events(events) == [], (
            "the previous run's events must not answer for this one"
        )
        playtest_run.truncate_file(events, "loadgen events")  # rerun is a no-op

    main_src = _main_source()
    truncating = "truncate_file(loadgen_events_path"
    assert truncating in main_src, "main() never empties the loadgen events file"
    assert main_src.index(truncating) < main_src.index(
        "read_loadgen_latest_state("
    ), "the stream must be emptied before any read judges this run"
    print("PASS loadgen events are emptied at run start, before the observer read")


def test_main_finally_reaps_mute_helpers() -> None:
    """reap_finished_helpers must run from main()'s finally, not only inside
    the poll loops: the rejoin-abort return, exception unwind, and post-DONE
    teardown all bypass the loops and would otherwise leave exited detached
    helpers as zombies for the rest of the orchestrator run."""
    tree = ast.parse(PLAYTEST_RUN.read_text(encoding="utf-8"))
    mains = [
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main"
    ]
    assert len(mains) == 1, "expected exactly one main() definition"

    def _call_names(stmts: list[ast.stmt]) -> set[str]:
        return {
            n.func.id
            for stmt in stmts
            for n in ast.walk(stmt)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        }

    # The nested service_barrier helper has its own try/finally (telnet
    # close); the teardown finally is the one driving stop_proc.
    teardown_finallys = [
        n.finalbody
        for n in ast.walk(mains[0])
        if isinstance(n, ast.Try) and "stop_proc" in _call_names(n.finalbody)
    ]
    assert len(teardown_finallys) == 1, (
        "expected exactly one teardown finally (stop_proc-driven) in main()"
    )
    calls = [
        n
        for stmt in teardown_finallys[0]
        for n in ast.walk(stmt)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "reap_finished_helpers"
    ]
    assert calls, "main()'s finally must call reap_finished_helpers()"
    print("PASS main_finally_reap_helpers teardown reaps detached helpers")


def test_managed_run_never_kills_a_client_by_pattern() -> None:
    """A managed run's client is stopped by instance name, never by pattern.

    GAME_PROC_PATTERNS matches a sandbox client's Proton command line exactly
    as it matches the operator's Steam client, so a pattern sweep on the managed
    path reaches every *other* sandbox run's client on the machine. The launch
    clean and the teardown sweep already route through the shared rule; the
    rejoin paths must not answer it themselves.
    """
    sandbox = playtest_targets.TargetPlan(
        provision="managed",
        backend="stock",
        sandbox_server="srv-playtest",
        sandbox_client="client-playtest",
    )
    shared = playtest_targets.TargetPlan(provision="managed", backend="zdtd")

    assert playtest_run.game_sweep_patterns(sandbox) == [], (
        "a managed run has no client pattern sweep; its client is sb stop's"
    )
    assert playtest_run.game_sweep_patterns(shared) == list(
        playtest_run.GAME_PROC_PATTERNS
    ), "a shared-client run owns the only client there is"
    assert playtest_run.game_sweep_patterns(None) == list(
        playtest_run.GAME_PROC_PATTERNS
    ), "an unresolved plan keeps the shared-client behaviour"

    swept: list[list[str]] = []
    stopped: list[str | None] = []
    proc_stopped: list[object] = []
    # stop_proc is mocked, so the handle only has to be an object of the type
    # the parameter declares.
    proc_a = cast("subprocess.Popen[bytes]", object())
    proc_b = cast("subprocess.Popen[bytes]", object())
    with (
        mock.patch.object(
            playtest_run, "pkill_patterns", side_effect=lambda pats, sig: swept.append(list(pats))
        ),
        mock.patch.object(
            playtest_targets,
            "stop_sandbox_client",
            side_effect=lambda plan: stopped.append(plan.sandbox_client),
        ),
        mock.patch.object(playtest_run, "stop_proc", side_effect=proc_stopped.append),
    ):
        playtest_run.stop_run_client(sandbox, proc_a)
        playtest_run.stop_run_client(shared, proc_b)

    assert swept == [list(playtest_run.GAME_PROC_PATTERNS)], (
        f"only the shared-client plan may sweep by pattern, got {swept!r}"
    )
    assert stopped == ["client-playtest"], (
        f"the managed run stops its own instance by name, got {stopped!r}"
    )
    assert proc_stopped == [proc_a, proc_b], (
        f"both topologies stop the handle they launched, got {proc_stopped!r}"
    )

    # No call site may hand GAME_PROC_PATTERNS to pkill_patterns directly: the
    # rule is answered in one place, so a new kill site inherits it.
    tree = ast.parse(PLAYTEST_RUN.read_text(encoding="utf-8"))
    direct = [
        n.lineno
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "pkill_patterns"
        and any(
            isinstance(a, ast.Name) and a.id == "GAME_PROC_PATTERNS" for a in n.args
        )
    ]
    assert direct == [], (
        "pkill_patterns(GAME_PROC_PATTERNS, ...) must go through "
        f"game_sweep_patterns (offending lines {direct})"
    )
    print("PASS managed_run_never_kills_a_client_by_pattern")


def test_snapshot_previous_log_copies_before_truncate() -> None:
    """Log evidence of the previous run is copied aside; original untouched
    (the caller still truncates for the incremental readers)."""
    with tempfile.TemporaryDirectory(prefix="playtest-fresh-") as td:
        qroot = Path(td) / "q"
        log_path = Path(td) / "client.log"
        log_path.write_text("previous crash stacktrace", encoding="utf-8")

        playtest_run.snapshot_previous_log(log_path, qroot, "client-log")

        entries = list(qroot.iterdir())
        assert len(entries) == 1
        copy = entries[0] / "client.log"
        assert copy.is_file()
        assert copy.read_text(encoding="utf-8") == "previous crash stacktrace"
        assert log_path.read_text(encoding="utf-8") == "previous crash stacktrace"
        # Missing logs are a noop.
        playtest_run.snapshot_previous_log(None, qroot, "client-log")
        playtest_run.snapshot_previous_log(Path(td) / "absent.log", qroot, "x")
        assert len(list(qroot.iterdir())) == 1
        print("PASS snapshot_previous_log prior run preserved, noop when absent")


def test_wait_file_contains_incremental() -> None:
    """wait_file_contains must find needles incrementally: one already in the
    log is found before any sleep, and one landing in a later append is found
    on a subsequent poll without re-reading earlier content (server startup
    logs reach tens of MB while the poll shares the machine with the game)."""
    with tempfile.TemporaryDirectory(prefix="playtest-wait-") as td:
        log = Path(td) / "unity.log"
        log.write_text("boot noise\n", encoding="utf-8")

        t0 = time.monotonic()
        assert playtest_run.wait_file_contains(log, "boot noise", timeout=5.0)
        assert time.monotonic() - t0 < 5.0, "pre-existing needle must not wait"

        assert not playtest_run.wait_file_contains(
            log, "absent-token", timeout=0.05
        ), "missing needle must time out False"

        result: list[bool] = []
        first_miss = threading.Event()
        poll = playtest_log.LogTail.poll

        def poll_and_signal(tail: playtest_log.LogTail) -> str:
            chunk = poll(tail)
            if "StartGame done" not in chunk:
                first_miss.set()
            return chunk

        def waiter() -> None:
            result.append(playtest_run.wait_file_contains(log, "StartGame done", 30.0))

        with mock.patch.object(playtest_log.LogTail, "poll", poll_and_signal):
            th = threading.Thread(target=waiter)
            th.start()
            assert first_miss.wait(5), "waiter never polled before the append"
            with log.open("a", encoding="utf-8") as fh:
                fh.write("StartGame done\n")
            th.join(timeout=5)
        assert result == [True], f"late append never matched: {result}"
        print("PASS wait_file_contains incremental pre-existing/late-append/timeout")


class VirtualClock:
    """A clock that only moves when someone sleeps. Every deadline in the
    orchestrator reads the installed clock, so a run driven by this one costs
    no real seconds, which is what makes a simulated run possible at all."""

    def __init__(self) -> None:
        self.seconds = 0.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.seconds

    def wall(self) -> float:
        return 1_700_000_000.0 + self.seconds

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.seconds += seconds


def test_run_time_reads_go_through_the_clock_seam() -> None:
    """The poll loop's own time source must be the seam, not `time`.

    A deadline computed from a raw `time.monotonic()` cannot be advanced by a
    simulation, so every wait in the runner would have to be spent in real
    seconds before it could be exercised. Pinned here by driving a real
    timeout through a clock that only the runner's own reads can see.
    """
    src = (_SCRIPTS / "playtest_run.py").read_text(encoding="utf-8")
    # Every `time.<attr>(` call, not a hand-picked few: `time.strftime` in the
    # quarantine stamp was a real clock read outside the seam, and a pin that
    # enumerated only monotonic/time/sleep could not see it.
    direct = [
        f"{i}: {line.strip()}"
        for i, line in enumerate(src.splitlines(), 1)
        if re.search(r"\btime\.[A-Za-z_]+\s*\(", line)
    ]
    # The three in SystemClock are the seam's own production implementation;
    # anything else is a call site that escaped it.
    assert len(direct) == 3, f"time read outside the clock seam: {direct}"
    assert all("return time." in d or "time.sleep(seconds)" in d for d in direct), (
        f"unexpected raw time call: {direct}"
    )

    clock = VirtualClock()
    with tempfile.TemporaryDirectory(prefix="playtest-clock-") as td:
        log = Path(td) / "unity.log"
        log.write_text("nothing yet\n", encoding="utf-8")
        with playtest_run.use_clock(clock):
            assert not playtest_run.wait_file_contains(log, "absent", 90.0)
        # 90s of budget, spent as poll intervals, and no real time at all.
        assert clock.slept == [0.5] * 180, clock.slept
        assert clock.seconds == 90.0, clock.seconds

    # The seam is restored on the way out, including when the block raises, so
    # a failing gate cannot leave a virtual clock driving the rest of the run.
    with contextlib.suppress(ZeroDivisionError), playtest_run.use_clock(clock):
        raise ZeroDivisionError("boom inside the installed clock")
    assert playtest_run.monotonic_now() != 1_700_000_000.0, (
        "virtual clock outlived its block"
    )
    print("PASS run time reads go through the injectable clock seam")


def test_suite_wants_host_fixtures_selection_table() -> None:
    """Whole-suite-token gate: fixture-bearing catalog suites and the legacy
    aliases that include them open the telnet fixture path; pure-client
    suites, fast-gate aliases, and multi-phase suites stay telnet-free."""
    wants = playtest_run.suite_wants_host_fixtures
    for suite in (
        "combat", "economy", "vehicle", "finale", "bot",
        # demo_mode / residual_light are ExpandSuites synonyms of demo /
        # residual: every spelling of one selection must arm identically.
        "demo", "demo_mode", "full", "all", "live",
        "benchmark", "bench", "mp", "residual", "residual_light",
    ):
        assert wants(suite), f"{suite} carries live cases needing host fixtures"
    for suite in (
        "smoke", "core", "world", "ui", "quest", "power",
        "persist", "persist_setup", "soak", "soak_long", "apm",
        "demo_min", "gate", "ci",
    ):
        assert not wants(suite), f"{suite} must run without telnet fixtures"
    # Selection lists split into tokens: one fixture suite is enough to arm,
    # and a telnet-free list must not arm via substring accidents.
    assert not wants("smoke,core")
    assert not wants("smoke core")
    assert wants("smoke,combat")
    assert wants("demo;world")
    enabled = playtest_run.host_fixtures_enabled
    assert enabled("external-provider-suite", disabled=False, requested=True)
    assert not enabled("external-provider-suite", disabled=False, requested=False)
    assert not enabled("combat", disabled=True, requested=True)
    print("PASS fixture_gate_selection fixture suites arm, telnet-free suites do not")


def test_new_barrier_tables_fresh_pair_per_generation() -> None:
    """Fired and seen tables are created (and reset) as one pair: both cover
    every barrier name at zero, and a fresh pair is independent of the old
    one. A generation boundary that reset only one side would keep stale
    fired counts that swallow the first verify-generation emission of an
    already-serviced name."""
    fired, seen = playtest_run.new_barrier_tables()
    assert fired.keys() == set(playtest_run.BARRIER_NAMES)
    assert seen.keys() == set(playtest_run.BARRIER_NAMES)
    assert all(v == 0 for v in fired.values())
    assert all(v == 0 for v in seen.values())
    # Simulate one setup generation servicing a barrier, then take the next
    # generation's pair: it must start clean, not inherit the counts.
    seen["teleport_persist_pad"] += 1
    fired["teleport_persist_pad"] += 1
    fired2, seen2 = playtest_run.new_barrier_tables()
    assert fired2["teleport_persist_pad"] == 0, "stale fired count crossed generations"
    assert seen2["teleport_persist_pad"] == 0, "stale seen count crossed generations"
    # And the new tables are distinct objects, not aliased views.
    seen2["spawn_zombie"] += 5
    assert seen["spawn_zombie"] == 0
    print("PASS new_barrier_tables paired zeroed fresh per generation")


def test_fixture_gate_covers_every_barrier_emitting_suite() -> None:
    """Catalog<->orchestrator surface: if a suite's Add* function emits any
    host-serviced (gated) barrier, selecting that suite alone must arm the
    fixture path. Catches adding an admin-fixture case without teaching the
    orchestrator's gate about the new suite."""
    text = CATALOG_CS.read_text(encoding="utf-8")
    # Map each Add<Suite> function to the barriers emitted in its body.
    add_bodies = re.split(r"static void (Add\w+)\(List<CaseDef>", text)
    emitters: dict[str, set[str]] = {}
    for i in range(1, len(add_bodies) - 1, 2):
        fn = add_bodies[i]
        barriers = set(re.findall(r'Report\.Barrier\("([^":]+)', add_bodies[i + 1]))
        gated = barriers & GATED_BARRIERS
        if gated:
            emitters[fn] = gated
    assert emitters, "catalog parse failed: no Add* function emits a gated barrier"

    wants = playtest_run.suite_wants_host_fixtures
    for fn, barriers in sorted(emitters.items()):
        suite = fn.removeprefix("Add").lower()
        assert wants(suite), (
            f"{fn} emits host-serviced barriers {sorted(barriers)} but suite "
            f"'{suite}' does not arm fixtures (missing from FIXTURE_SUITE_IDS?)"
        )
    print(
        "PASS fixture_gate_catalog_surface "
        + ", ".join(f"{fn}→{sorted(b)[0]}" for fn, b in sorted(emitters.items()))
    )


def test_mixed_visual_suites_are_look_plus_block() -> None:
    """Prefab-look and block-place must not share one PLAYTEST_SUITE list."""
    mixed = playtest_run.mixed_visual_suites
    assert mixed("mod_look,mod_block_model")
    assert mixed("mod_block_place; mod_look")
    assert not mixed("mod_bundle,mod_block_model")
    assert not mixed("mod_look")
    assert not mixed("demo")
    assert not mixed("soak_walk_look_cycle")
    print("PASS mixed_visual_suites look+block is mixed; catalog look_ is not")


def test_mixed_unrelated_suites_are_undeclared_comma_lists() -> None:
    """Two feature suites in one list are mixing unless declared as one concern."""
    unrelated = playtest_run.mixed_unrelated_suites
    assert unrelated("godmode-drop,nuke-side-box")
    assert unrelated("mod_bundle,mod_block_model")
    assert not unrelated("atomic-doomsday-godmode-drop")
    assert not unrelated("demo")
    assert not unrelated("smoke,core")
    declared = "mod_bundle,mod_block_model,mod_editorless"
    assert not unrelated(declared, concern_suites=declared)
    assert unrelated(declared, concern_suites="mod_bundle")
    assert unrelated("mod_look,mod_block_model", concern_suites="mod_look,mod_block_model")
    print("PASS mixed_unrelated_suites undeclared comma-list is mixing")


def test_suite_flag_given_reads_the_raw_argv() -> None:
    """Only an explicit --suite counts, and --suite-file is a different flag.

    argparse cannot tell an omitted flag from one given the default, so
    main() reads the raw argv instead. Leaving the default in place made a
    mod repo's own suite load its world and mods while the client ran demo,
    and dropped PLAYTEST_CASE_REFS, so every catalog case of every demo
    suite ran unfiltered.
    """
    given = playtest_run.suite_flag_given
    assert given(["--suite", "demo"]) is True
    assert given(["--suite=demo"]) is True
    assert given(["--provision", "attach", "--suite", "smoke"]) is True
    # --suite-file shares the --suite prefix; reading it as the suite flag
    # would discard the suite id the file names.
    assert given([]) is False
    assert given(["--suite-file", "suites/smoke.json"]) is False
    assert given(["--suite-file=suites/smoke.json"]) is False
    assert given(["--no-server", "--readonly"]) is False
    with mock.patch.object(sys, "argv", ["playtest_run.py", "--suite=core"]):
        assert given(None) is True
    with mock.patch.object(sys, "argv", ["playtest_run.py", "--suite-file", "x.json"]):
        assert given(None) is False
    print("PASS suite_flag_given sees an explicit --suite and nothing else")


def test_suite_file_id_applies_only_without_an_explicit_suite() -> None:
    """main(): --suite-file names the armed suite id unless --suite was given.

    Driven through the real entry point, not the helper, so the branch in
    main() is what is under test.
    """
    with tempfile.TemporaryDirectory(prefix="playtest-suiteflag-") as td:
        missing = str(Path(td) / "not-a-suite.json")
        # No --suite: the file decides the id, and one that will not load is
        # named rather than leaving the default 'demo' silently in place.
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            try:
                playtest_run.main(["--suite-file", missing])
            except SystemExit as ex:
                assert ex.code == 2, f"expected the harness exit code, got {ex.code!r}"
            else:
                raise AssertionError("an unloadable --suite-file was accepted")
        assert "--suite-file invalid" in err.getvalue(), err.getvalue()

        # --suite given: the file is never read, so the caller's suite is
        # what the next gate judges. The mixed look+block list is that gate,
        # which is how the two invocations are told apart.
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            try:
                playtest_run.main(
                    ["--suite", "mod_look,mod_block_model", "--suite-file", missing]
                )
            except SystemExit as ex:
                assert ex.code == 2, f"expected the harness exit code, got {ex.code!r}"
            else:
                raise AssertionError("a mixed look+block suite list was accepted")
        message = err.getvalue()
        assert "suite-file invalid" not in message, message
        assert "prefab-look" in message, message
    print("PASS suite_file_id_applies_only_without_an_explicit_suite")


def test_one_concern_contract_is_documented() -> None:
    """The mix rule is one concern per run, not only look-versus-block."""
    root = Path(__file__).resolve().parents[1]
    agents = (root / "AGENTS.md").read_text(encoding="utf-8")
    readme = (root / "README.md").read_text(encoding="utf-8")
    for text, label in ((agents, "AGENTS.md"), (readme, "README.md")):
        lowered = text.lower()
        assert "one concern per run" in lowered, label
        assert "part of" in lowered, label
        assert "consecutive" in lowered, label
        assert "matrix" in lowered or "separate invocation" in lowered, label
        assert "concern-suites" in lowered or "playtest_concern_suites" in lowered, label
        assert "registerstaged" in lowered, label
    print("PASS one-concern contract is in AGENTS.md and README.md")


def _expand_suites_alias_map(text: str) -> dict[str, tuple[str, ...]]:
    """Parse Catalog.ExpandSuites switch arms into {alias: expansion ids}.

    Only alias arms (explicit ``case`` labels with an AddUnique) are
    returned; the pass-through default arm and the early-return list/catalog
    arm yield no ids and are skipped by callers.
    """
    start = text.index("public static string[] ExpandSuites")
    end = text.index("static void AddUnique", start)
    body = re.sub(r"//[^\n]*", "", text[start:end])
    aliases: dict[str, tuple[str, ...]] = {}
    arm_re = re.compile(
        r'((?:case\s+"[^"]+":\s*)+)'
        r"(?:return new\[\]\s*\{[^}]*\}\s*;|AddUnique\(list,(?P<ids>[^)]*)\))"
    )
    for m in arm_re.finditer(body):
        names = re.findall(r'case\s+"([^"]+)"', m.group(1))
        ids = tuple(re.findall(r'"([^"]+)"', m.group("ids") or ""))
        for name in names:
            aliases[name] = ids
    return aliases


def test_fixture_gate_covers_every_expand_suites_alias() -> None:
    """Alias parity: if Catalog.ExpandSuites maps an alias onto an expansion
    containing any suite id that arms fixtures, every spelling of that
    selection must arm fixtures too. Catches adding a client synonym (the
    residual_light class) without teaching FIXTURE_SUITE_IDS, where one
    spelling of the same run opens the telnet path and the other leaves its
    barriers unserviced."""
    text = CATALOG_CS.read_text(encoding="utf-8")
    aliases = _expand_suites_alias_map(text)
    assert "residual" in aliases and "residual_light" in aliases, (
        "catalog parse failed: residual synonyms not recognized"
    )
    wants = playtest_run.suite_wants_host_fixtures
    for alias, ids in sorted(aliases.items()):
        if not ids:
            continue
        if set(ids) & set(playtest_run.FIXTURE_SUITE_IDS):
            assert wants(alias), (
                f"alias '{alias}' expands into fixture-armed suites "
                f"{sorted(set(ids) & set(playtest_run.FIXTURE_SUITE_IDS))} but "
                "does not arm fixtures (missing from FIXTURE_SUITE_IDS?)"
            )
    print(
        f"PASS fixture_gate_alias_surface {len(aliases)} ExpandSuites aliases"
        " agree with FIXTURE_SUITE_IDS"
    )


def _spawn_detached(body: str) -> playtest_run.DetachedPopen:
    """Real child in its own session (same shape as orchestrator launches)."""
    return playtest_run.DetachedPopen(
        ["bash", "-c", body],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def test_stop_proc_reaps_after_sigkill_escalation() -> None:
    """A child that ignores SIGTERM gets SIGKILLed and then reaped: after
    stop_proc the Popen must carry a returncode, not linger as a zombie."""
    proc = _spawn_detached("trap '' TERM; sleep 30")
    old_term = playtest_run._STOP_TERM_WAIT_SEC
    old_kill = playtest_run._STOP_KILL_WAIT_SEC
    playtest_run._STOP_TERM_WAIT_SEC = 0.3
    playtest_run._STOP_KILL_WAIT_SEC = 0.3
    try:
        t0 = time.monotonic()
        playtest_run.stop_proc(proc)
        elapsed = time.monotonic() - t0
    finally:
        playtest_run._STOP_TERM_WAIT_SEC = old_term
        playtest_run._STOP_KILL_WAIT_SEC = old_kill
    assert proc.returncode is not None, (
        "SIGKILL escalation must reap the child (returncode stays None on a zombie)"
    )
    assert elapsed < 5, f"stop_proc waited too long: {elapsed:.1f}s"
    print("PASS stop_proc_sigkill_reap SIGKILLed child reaped, no zombie")


def test_stop_proc_exited_child_closes_log_handle() -> None:
    """stop_proc on an already-exited child must not raise and must close the
    attached log handle (fd released deterministically)."""
    proc = _spawn_detached("exit 0")
    while proc.poll() is None:
        time.sleep(0.02)
    # Raw handle on purpose: mirrors the orchestrator's proc.log_fh ownership.
    fh = tempfile.TemporaryFile(mode="w+")  # noqa: SIM115
    try:
        proc.log_fh = fh
        playtest_run.stop_proc(proc)
        assert fh.closed, "log handle of an exited child must be closed"
    finally:
        if not fh.closed:
            fh.close()
    print("PASS stop_proc_exited_child exited child reaped, log handle closed")


def test_reap_finished_helpers_drops_only_exited() -> None:
    """reap_finished_helpers removes exited detached helpers (no zombie pileup
    during long soaks) and keeps live ones registered."""
    done = _spawn_detached("exit 0")
    while done.poll() is None:
        time.sleep(0.02)
    live = _spawn_detached("sleep 30")
    saved = list(playtest_run._MUTE_HELPER_PROCS)
    playtest_run._MUTE_HELPER_PROCS[:] = [done, live]
    try:
        playtest_run.reap_finished_helpers()
        assert [live] == playtest_run._MUTE_HELPER_PROCS, (
            "exited helpers must be reaped away; live ones kept"
        )
    finally:
        playtest_run._MUTE_HELPER_PROCS[:] = saved
        live.kill()
        live.wait()
    print("PASS reap_finished_helpers exited helpers reaped, live ones kept")


def test_loadgen_peer_rebind_reaps_exited_instance() -> None:
    """The spawn_loadgen_peer rebind must route the prior (exited) instance
    through stop_proc: dropping the Popen after only closing its log handle
    leaves the child unreaped, so every peer barrier fire adds one zombie that
    lives until orchestrator exit (long soak / mp runs)."""
    source = PLAYTEST_RUN.read_text(encoding="utf-8")
    start = source.index("# Prior instance already exited")
    end = source.index("loadgen_proc = start_loadgen(", start)
    block = source[start:end]
    assert "stop_proc(loadgen_proc)" in block, (
        "peer rebind must reap the exited instance via stop_proc"
    )
    print("PASS loadgen_peer_rebind_reap exited instance routed through stop_proc")


def test_positive_seconds_type_and_env_reader() -> None:
    """--timeout and PLAYTEST_TIMEOUT_SEC accept only finite seconds > 0; a
    bad env value exits 2 naming the variable instead of a raw traceback or
    an instant timeout later."""
    assert playtest_run.positive_seconds("900") == 900.0
    assert playtest_run.positive_seconds("0.5") == 0.5
    for bad in ("abc", "", "0", "-5", "inf", "nan", "1e999"):
        try:
            playtest_run.positive_seconds(bad)
        except argparse.ArgumentTypeError:
            pass
        else:
            raise AssertionError(f"positive_seconds accepted {bad!r}")

    name = "PLAYTEST_TIMEOUT_SEC"
    old = os.environ.get(name)
    try:
        os.environ.pop(name, None)
        assert playtest_run.seconds_from_env(name, 900.0) == 900.0, (
            "unset env must fall back to the documented default"
        )
        os.environ[name] = "120"
        assert playtest_run.seconds_from_env(name, 900.0) == 120.0
        os.environ[name] = "not-a-number"
        errbuf = io.StringIO()
        try:
            with contextlib.redirect_stderr(errbuf):
                playtest_run.seconds_from_env(name, 900.0)
        except SystemExit as ex:
            assert ex.code == 2, f"bad env value must exit 2 (harness error): {ex.code}"
        else:
            raise AssertionError("bad env value must exit nonzero")
        out = errbuf.getvalue()
        assert name in out and "not-a-number" in out, (
            f"error must name the variable and the bad value: {out!r}"
        )
    finally:
        if old is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = old
    print("PASS timeout_validation bad env values fail fast with a named error")


def test_tcp_port_type_range() -> None:
    """--port / --admin-port must be real TCP ports: out-of-range values are
    config errors at startup, not late server-bind failures."""
    assert playtest_run.tcp_port("26900") == 26900
    assert playtest_run.tcp_port("65535") == 65535
    for bad in ("0", "65536", "-1", "abc", ""):
        try:
            playtest_run.tcp_port(bad)
        except argparse.ArgumentTypeError:
            pass
        else:
            raise AssertionError(f"tcp_port accepted {bad!r}")
    print("PASS tcp_port_range ports outside 1..65535 rejected at startup")


def test_transcript_lines_carry_run_correlation() -> None:
    """Every orchestrator line names when it was written, how far into the
    run, and which session owns it.

    The transcript is what a CI job keeps when a run fails, and before this
    it carried none of that: a line could not be placed on the clock, ordered
    against the client log it describes, or attributed to the report sitting
    in the same logdir. Driven through the virtual clock so the stamps are
    exact, not merely present.
    """
    clock = VirtualClock()
    out, err_out = io.StringIO(), io.StringIO()
    try:
        with playtest_run.use_clock(clock):
            playtest_run.set_log_identity("playtest-20260928-010101-abcdef0123", 0.0)
            with contextlib.redirect_stdout(out):
                playtest_run.log("suite starting")
            clock.sleep(90.0)
            with contextlib.redirect_stderr(err_out):
                playtest_run.warn("telnet connect fail; retry next poll")
        line = out.getvalue().strip()
        # 1700000000 is 2023-11-14T22:13:20Z; the run's own elapsed clock,
        # not the wall clock, names the offset into the run.
        assert line.startswith(
            "[playtest-orch] 2023-11-14T22:13:20Z t+0.0s "
            "session=playtest-20260928-010101-abcdef0123 "
        ), line
        assert "suite starting" in line, line
        warned = err_out.getvalue().strip()
        assert "t+90.0s" in warned and "warn: telnet connect fail" in warned, warned
    finally:
        playtest_run.set_log_identity("", None)

    # Before a run binds its identity (a crash at import, a harness start
    # that fails before the session is derived) a line is still timestamped
    # and still orderable; it just has nothing to correlate to yet.
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        playtest_run.log("no identity yet")
    line = out.getvalue().strip()
    assert re.match(r"^\[playtest-orch\] \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ", line), line
    assert "session=" not in line and " t+" not in line, line
    print("PASS orchestrator transcript lines carry time, elapsed and session")


def test_run_report_names_its_session_and_end_reason() -> None:
    """A report found on its own (a CI artifact, the newest file in a
    logdir) has no run-ended marker beside it, so it must name the session
    its transcript and lock file use and how the run ended. Both report
    payloads that can be written carry the pair."""
    source = PLAYTEST_RUN.read_text(encoding="utf-8")
    payloads = re.findall(r"write_report\(\s*report_path,\s*\{(.*?)\n\s*\}", source, re.S)
    assert payloads, "no report payload found to check"
    for body in payloads:
        assert '"session": lock_session' in body, body
    assert source.count('"run_end_reason"') == 2, source.count('"run_end_reason"')
    assert '"run_end_reason": run_end_reason' in source
    assert '"run_end_reason": "rejoin_setup_incomplete"' in source
    print("PASS run reports name the session and the run end reason")


def test_slowest_cases_drops_unusable_ms() -> None:
    """The slowest-case rows come from client-log JSON events, where `ms` is
    unbounded. A value past the float range must drop its own row instead of
    raising out of the report."""
    rows = playtest_run.slowest_cases([
        {"t": "result", "suite": "core", "case": "slow", "status": "pass", "ms": 1200},
        {"t": "result", "suite": "core", "case": "fast", "status": "fail", "ms": 40},
        # JSON integers are arbitrary precision: float() raises OverflowError.
        {"t": "result", "suite": "core", "case": "huge", "status": "pass",
         "ms": 10 ** 400},
        {"t": "result", "suite": "core", "case": "inf", "status": "pass",
         "ms": float("inf")},
        {"t": "result", "suite": "core", "case": "nan", "status": "pass",
         "ms": float("nan")},
        {"t": "result", "suite": "core", "case": "text", "status": "pass",
         "ms": "not a number"},
        {"t": "result", "suite": "core", "case": "skipped", "status": "skip",
         "ms": 99},
        {"t": "staged", "name": "x", "ms": 99},
    ])
    assert rows == [("core/slow", 1200.0), ("core/fast", 40.0)], rows
    print("PASS slowest_cases unusable ms values drop their row, not the report")


def test_litenet_port_room_guard() -> None:
    """--port feeds the derived loadgen join port ServerPort+2, so a value
    above 65533 must be rejected at startup (tcp_port alone accepts it).
    The managed path reads the port from instance.env, never through
    argparse, so this guard is also the only range check there."""
    source = PLAYTEST_RUN.read_text(encoding="utf-8")
    assert "require_litenet_room(args.port)" in source
    for ok in (26900, 27025, 65533):
        playtest_run.require_litenet_room(ok)
    # 0 is the pre-`sb up` placeholder and a negative value is what a
    # corrupt instance.env reads as: neither is bindable.
    for bad in (0, -1, 65534, 65535):
        try:
            playtest_run.require_litenet_room(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"require_litenet_room accepted {bad}")
    print("PASS litenet_port_room ports without room for port+2 rejected")


def test_default_client_log_resolution() -> None:
    """The capture scripts watch the log this resolves, not a guessed root.

    capture_video.sh and capture_frames.sh each hardcoded
    `$HOME/Games/Steam/steamapps/compatdata/251570`, which is wrong on a
    Steam library on a second disk, on Flatpak Steam, and on every managed
    Safehouse client instance. The capture then read a stale marker and
    reported it as this run's evidence, so both scripts now ask for the path
    and the resolution has to match what a real run watches.
    """
    explicit = playtest_run.default_client_log({"PLAYTEST_CLIENT_LOG": "/pinned/log.txt"})
    assert explicit == pathlib.Path("/pinned/log.txt"), explicit

    compat = playtest_run.default_client_log({"COMPAT": "/pfx", "GAME": "/ignored"})
    assert compat == playtest_run.client_log_for_compat(pathlib.Path("/pfx")), compat

    # GAME alone: the install's own tree, not a hardcoded home path.
    from_game = playtest_run.default_client_log({"GAME": "/libs/steamapps/common/Game"})
    assert from_game == playtest_run.client_log_for_compat(
        pathlib.Path(f"/libs/steamapps/compatdata/{playtest_run.STEAM_APPID}")
    ), from_game

    # Nothing configured and nothing discovered is a harness error naming the
    # knobs, not a Path into a directory that does not exist.
    with (
        mock.patch.object(playtest_run, "client_game_dir", return_value=None),
        contextlib.redirect_stderr(io.StringIO()) as err,
    ):
        try:
            playtest_run.default_client_log({})
        except SystemExit as ex:
            assert ex.code == 2, f"expected the harness exit code, got {ex.code!r}"
        else:
            raise AssertionError("default_client_log guessed a path with no install")
    assert "COMPAT" in err.getvalue() and "GAME" in err.getvalue(), err.getvalue()
    print("PASS default_client_log resolves one path the capture scripts share")


def test_telnet_port_range_guard() -> None:
    """The telnet port is a TCP port like the game one, and on the managed
    path it is read from instance.env rather than parsed by argparse."""
    source = PLAYTEST_RUN.read_text(encoding="utf-8")
    assert "require_telnet_port(args.admin_port)" in source
    for ok in (8081, 1, 65535):
        playtest_run.require_telnet_port(ok)
    for bad in (0, -1, 65536, 70000):
        try:
            playtest_run.require_telnet_port(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"require_telnet_port accepted {bad}")
    print("PASS telnet_port_range out-of-range admin ports rejected")


def test_main_default_port_reaches_preflight_refusal() -> None:
    """Omitting --port must reach the preflight refusals, not a TypeError.

    `make playtest` leaves PORT= empty, so every default-port invocation goes
    through main() with args.port unset. It used to die on a None > int
    comparison before running any preflight. Both provisioning paths are
    covered: a managed run carries a placeholder until `sb up` reports the
    instance's block, and an attach run still resolves the backend default.

    The Safehouse root is a stub tree, so this stays an offline gate rather
    than one that only passes on a machine with the sibling checkout.
    """
    with tempfile.TemporaryDirectory(prefix="playtest-default-port-") as td:
        root = Path(td)
        sb = root / "sandbox" / "scripts" / "sb"
        sb.parent.mkdir(parents=True)
        sb.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        sb.chmod(0o755)
        orig_game_srv = playtest_run.DEFAULT_GAME_SRV
        orig_connect = playtest_run.CONNECT
        playtest_run.DEFAULT_GAME_SRV = root / "no-dedicated"
        playtest_run.CONNECT = root / "no-connect"
        try:
            for extra in (["--server", "stock"], ["--no-server", "--telnet-password", "x"]):
                rc = playtest_run.main(
                    [
                        *extra,
                        "--sandbox-root",
                        str(root / "sandbox"),
                        "--logdir",
                        str(root / "log"),
                        "--timeout",
                        "900",
                    ]
                )
                assert rc == 2, f"{extra}: {rc}"
        finally:
            playtest_run.DEFAULT_GAME_SRV = orig_game_srv
            playtest_run.CONNECT = orig_connect
    print("PASS default_port_preflight omitted --port reaches preflight refusal")


def _run_main_with_backend_env(
    env: dict[str, str], argv: list[str]
) -> tuple[int, str, str]:
    """main() under a scrubbed environment; returns (rc, stdout, stderr)."""
    host_env = (
        "PLAYTEST_BACKEND",
        "PLAYTEST_PROVISION",
        "PLAYTEST_READONLY",
        "PLAYTEST_TRACE_ENTITY",
        "PLAYTEST_SESSION_ID",
        "PLAYTEST_TELNET_PASSWORD",
        "PLAYTEST_SUITE_FILE",
        "PLAYTEST_LOCK_FILE",
        "CLIENT_MUTE",
        "PLAYTEST_MUTE",
    )
    saved = {n: os.environ.get(n) for n in host_env}
    saved.update({k: os.environ.pop(k, None) for k in env})
    os.environ.update(env)
    out, errbuf = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errbuf):
            try:
                rc = playtest_run.main(argv)
            except SystemExit as ex:
                rc = int(ex.code or 0)
    finally:
        for n in host_env:
            value = saved[n]
            if value is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = value
    return rc, out.getvalue(), errbuf.getvalue()


def test_env_readers_reject_junk_naming_the_variable() -> None:
    """Boolean and choice env overrides accept the documented spellings and
    nothing else. argparse checks `choices` on a flag but not on a string
    default, so an env-supplied value reaches a run unvalidated unless the
    reader refuses it here."""
    assert playtest_run.env_flag("PT_TEST_FLAG", False) is False, "unset is the default"
    assert playtest_run.env_flag("PT_TEST_FLAG", True) is True, "unset is the default"
    for raw, want in (
        ("1", True),
        ("true", True),
        ("YES", True),
        (" on ", True),
        ("0", False),
        ("False", False),
        ("no", False),
        ("OFF", False),
    ):
        os.environ["PT_TEST_FLAG"] = raw
        try:
            assert playtest_run.env_flag("PT_TEST_FLAG", False) is want, raw
        finally:
            os.environ.pop("PT_TEST_FLAG", None)
    os.environ["PT_TEST_FLAG"] = "maybe"
    errbuf = io.StringIO()
    try:
        with contextlib.redirect_stderr(errbuf):
            try:
                playtest_run.env_flag("PT_TEST_FLAG", False)
            except SystemExit as ex:
                assert ex.code == 2, f"junk env must be a harness error, got {ex.code}"
            else:
                raise AssertionError("junk boolean env value accepted")
    finally:
        os.environ.pop("PT_TEST_FLAG", None)
    assert "PT_TEST_FLAG" in errbuf.getvalue(), errbuf.getvalue()

    assert playtest_run.env_choice("PT_TEST_CHOICE", ("a", "b"), "a") == "a"
    os.environ["PT_TEST_CHOICE"] = "B"
    try:
        assert playtest_run.env_choice("PT_TEST_CHOICE", ("a", "b"), "a") == "b"
    finally:
        os.environ.pop("PT_TEST_CHOICE", None)
    os.environ["PT_TEST_CHOICE"] = "c"
    errbuf = io.StringIO()
    try:
        with contextlib.redirect_stderr(errbuf):
            try:
                playtest_run.env_choice("PT_TEST_CHOICE", ("a", "b"), "a")
            except SystemExit as ex:
                assert ex.code == 2, ex.code
            else:
                raise AssertionError("out-of-set choice env value accepted")
    finally:
        os.environ.pop("PT_TEST_CHOICE", None)
    assert "PT_TEST_CHOICE" in errbuf.getvalue(), errbuf.getvalue()
    print("PASS env_readers junk env values fail fast naming the variable")


def test_backend_env_selects_the_server_under_test() -> None:
    """PLAYTEST_BACKEND is the documented name for --server and must reach the
    run. It was read by playtest_targets for its own fallback only, while the
    flag default came from an undocumented PLAYTEST_SERVER, so the documented
    env silently ran stock: the operator asked for zdtd, config: said stock,
    and the suite overlay was suppressed by a value that changed nothing."""
    assert "PLAYTEST_SERVER" not in PLAYTEST_RUN.read_text(encoding="utf-8"), (
        "the undocumented second name for --server is back"
    )
    with tempfile.TemporaryDirectory(prefix="playtest-backend-env-") as td:
        root = Path(td)
        sb = root / "sandbox" / "scripts" / "sb"
        sb.parent.mkdir(parents=True)
        sb.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        sb.chmod(0o755)
        argv = [
            "--sandbox-root",
            str(root / "sandbox"),
            "--logdir",
            str(root / "log"),
            "--timeout",
            "900",
        ]
        rc, out, _ = _run_main_with_backend_env({"PLAYTEST_BACKEND": "zdtd"}, argv)
        assert "server=zdtd" in out, f"env backend never reached args.server: {out}"
        assert rc == 2, f"the stub run must stop at a preflight refusal, got {rc}"

        # An explicit flag still beats the env, and the suite overlay is not
        # consulted when either one set the backend.
        rc, out, _ = _run_main_with_backend_env(
            {"PLAYTEST_BACKEND": "zdtd"}, [*argv, "--server", "stock"]
        )
        assert "server=stock" in out, out

    rc, _, errout = _run_main_with_backend_env(
        {"PLAYTEST_BACKEND": "zdtdd"}, ["--suite", "smoke"]
    )
    assert rc == 2, f"a typo'd backend env must be a harness error, got {rc}"
    assert "PLAYTEST_BACKEND" in errout, f"error must name the variable: {errout!r}"
    print("PASS backend_env PLAYTEST_BACKEND selects the server, junk fails fast")


def test_client_mute_timeout_is_validated() -> None:
    """CLIENT_MUTE_TIMEOUT reaches the helper as its wait argument, so junk
    silently bought a no-op poll. Best-effort knob: warn and keep the default
    rather than abort a healthy run."""
    names = ("CLIENT_MUTE_TIMEOUT", "SEVEN_DAYS_TO_DIE_CLIENT_MUTE_TIMEOUT")
    saved = {n: os.environ.get(n) for n in names}
    try:
        for n in names:
            os.environ.pop(n, None)
        assert playtest_run.client_mute_timeout_sec() == 60.0
        os.environ["CLIENT_MUTE_TIMEOUT"] = "12.5"
        assert playtest_run.client_mute_timeout_sec() == 12.5
        for bad in ("0", "-5", "abc", "inf", "nan"):
            os.environ["CLIENT_MUTE_TIMEOUT"] = bad
            errbuf = io.StringIO()
            with contextlib.redirect_stderr(errbuf):
                got = playtest_run.client_mute_timeout_sec()
            assert got == 60.0, f"{bad!r} must fall back to the default, got {got}"
            assert "CLIENT_MUTE_TIMEOUT" in errbuf.getvalue(), errbuf.getvalue()
    finally:
        for n, old in saved.items():
            if old is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = old
    print("PASS client_mute_timeout junk wait values warn and keep the default")


def test_peer_client_game_follows_its_instance() -> None:
    """A peer must run its own instance's tree, not the operator's install.

    launch_client.sh defaults GAME to the Steam install, so a peer given only
    COMPAT ran the wrong tree against a sandbox prefix. On a host whose Steam
    copy is the Linux build there is no 7DaysToDie.exe for Proton at all: the
    peer silently never joined, while the suite still passed on the primary
    client alone.
    """
    with tempfile.TemporaryDirectory(prefix="playtest-peer-") as td:
        inst = Path(td) / "instances" / "client-peer"
        (inst / "game").mkdir(parents=True)
        (inst / "compatdata").mkdir(parents=True)

        # No executable yet: not a usable tree, so the caller is told rather
        # than silently handed a directory the launcher cannot run.
        assert playtest_run.peer_client_game(inst / "compatdata") is None

        (inst / "game" / playtest_run.CLIENT_EXECUTABLE).write_text("", encoding="utf-8")
        assert playtest_run.peer_client_game(inst / "compatdata") == inst / "game"

        # A prefix that is not laid out as a Safehouse instance yields nothing.
        loose = Path(td) / "loose-prefix"
        loose.mkdir()
        assert playtest_run.peer_client_game(loose) is None
    print("PASS peer_client_game peer runs its own instance tree")


def test_config_summary_redacts_telnet_password() -> None:
    """The startup config line lists the effective options but never the
    telnet password value, so run logs stay shareable."""
    args = argparse.Namespace(
        server="stock",
        provision="managed",
        readonly=False,
        suite=" smoke ",
        port=26900,
        admin_port=8081,
        timeout=900.0,
        world_name="Navezgane",
        world=None,
        game_name="PlaytestNav",
        logdir=Path("/tmp/logdir"),
        fresh_save=True,
        no_server=False,
        no_fixtures=False,
        trace_entity=False,
        telnet_password="hunter2-secret",
        peer_client_name="",
    )
    line = playtest_run.config_summary(args)
    assert "hunter2-secret" not in line, f"password leaked into config line: {line}"
    assert "telnet_password=loopback" in line, line
    assert "suite=smoke" in line and "port=26900" in line and "server=stock" in line, line
    assert "fresh_save=True" in line, line
    assert "provision=managed" in line and "readonly=False" in line, line

    # Direct callers can represent an invalid attach configuration, but it
    # remains visibly unset and main() rejects it before any runtime work.
    attach = argparse.Namespace(
        **{**vars(args), "telnet_password": "", "no_server": True}
    )
    line = playtest_run.config_summary(attach)
    assert "telnet_password=unset" in line, line
    generated = argparse.Namespace(**{**vars(args), "telnet_password": ""})
    assert "telnet_password=loopback" in playtest_run.config_summary(generated)

    zdtd = argparse.Namespace(**{**vars(args), "server": "zdtd"})
    assert "world_name" not in playtest_run.config_summary(zdtd), (
        "stock-only GameName must not masquerade as the zdtd world"
    )
    peer = argparse.Namespace(**{**vars(args), "peer_client_name": "atomic-peer"})
    assert "peer=atomic-peer" in playtest_run.config_summary(peer)
    print("PASS config_summary_redaction effective options logged, password redacted")


def test_telnet_admin_ai_and_player_parsing() -> None:
    """TelnetAdmin's parsers decide which entities die on the live server: a
    regression either kills the player entity or clears nothing, and neither
    is visible until a real suite runs. Text in, entity ids out (docstring
    contract: shared AI keyword table, stock `listplayers` / zdtd `list`
    styles, `(entity N)` console form, non-positive ids dropped)."""
    tn = playtest_run.TelnetAdmin("127.0.0.1", 1, "")
    listents_out = "\n".join(
        (
            "2. zombieSteve (id=3877, pos=(520.0, 62.0, 950.0))",
            "3. zombieYo (ID=3878)",
            "4. animalStag (id=3890)",
            "5. bandit (id=3901)",
            "zombieBoe",
            "Remote 'peerone' (id=171, hp=100)",
        )
    )
    assert tn._ai_entity_ids(listents_out) == ["3877", "3878", "3890"], (
        f"AI table picked wrong entities: {tn._ai_entity_ids(listents_out)}"
    )

    class CannedTelnet(playtest_run.TelnetAdmin):
        """Replays canned server replies instead of opening a socket."""

        def __init__(self, replies: list[str]) -> None:
            self._replies = list(replies)
            self.sent: list[str] = []
            self.batches: list[list[str]] = []
            self.host = ""
            self.port = 0
            self.password = ""
            self._sock = None

        def exec(self, cmd: str) -> str:
            self.sent.append(cmd)
            return self._replies.pop(0)

        def _exec_batch(self, cmds: list[str]) -> str:
            self.batches.append(list(cmds))
            self.sent.extend(cmds)
            return self._replies.pop(0)

        def _recv(self, settle: float) -> str:
            return ""  # the lag re-read after a complete reply sees no more data

    # kill_non_player_ai must kill exactly the listed non-player AI ids and
    # never fall back to killall-style behavior while players are alive.
    # Reply order matches the call order: listents first, then listplayers.
    killer = CannedTelnet(
        [
            "2. zombieSteve (id=3877)\n3. animalStag (id=3890)",
            "Total of 1 in the game\n'peerone' (id=171, pos=(520.0, 62.0, 950.0))",
            "killed 3877\nkilled 3890",
        ]
    )
    assert killer.kill_non_player_ai() == 2, (
        f"killed~={killer.sent} (player or fallback kill leaked in)"
    )
    assert killer.sent == [
        "listents",
        "listplayers",
        "kill 3877",
        "kill 3890",
    ], f"unexpected commands sent: {killer.sent}"
    assert killer.batches == [["kill 3877", "kill 3890"]], killer.batches

    # zdtd style: listplayers is unknown, `list` answers with (entity N);
    # id=0 entries must be dropped, duplicates collapsed.
    zdtd = CannedTelnet(
        [
            "unknown command: listplayers",
            "(entity 107) peerone\n(entity 0) ghost\n(entity 107) dup",
        ]
    )
    assert zdtd.list_player_ids() == [107], zdtd.list_player_ids()
    assert zdtd.sent == ["listplayers", "list"], zdtd.sent

    # Persist flow: every listed player is teleported to the pad and the
    # command reaches the wire in the raw PERSIST_PAD_COORDS form (the same
    # numbers spawnentityat consumers use), so a formatting drift cannot
    # strand players off-pad with an opaque "far from pad" failure.
    tp = CannedTelnet(
        [
            "Total of 2 in the game\n'peerone' (id=171, pos=(0, 0, 0))\n"
            "'ghost' (id=172, pos=(0, 0, 0))",
            "teleported",
            "teleported",
        ]
    )
    assert tp.teleport_players_to(520, 62, 950) == 2, f"sent={tp.sent}"
    assert tp.sent == [
        "listplayers",
        "teleportplayer 171 520 62 950",
        "teleportplayer 172 520 62 950",
    ], f"pad coords must reach the wire verbatim: {tp.sent}"

    # Nobody online: warn + no teleport commands, never a blind send.
    errbuf = io.StringIO()
    with contextlib.redirect_stderr(errbuf):
        empty = CannedTelnet(["", ""])
        assert empty.teleport_players_to(520, 62, 950) == 0
    assert empty.sent == ["listplayers", "list"], empty.sent
    assert "no players from listplayers" in errbuf.getvalue(), errbuf.getvalue()


def test_telnet_mass_kill_collapses_round_trips() -> None:
    """A mass cleanup must not cost one telnet round trip per entity.

    Each exec costs a fixed settle, so one kill per exec put a horde-sized
    `kill_non_player_ai` (or clear_ai) inside a single barrier handler for
    minutes, blocking the poll loop and burning the run's own timeout while
    the client kept playing. The commands are unchanged and in the same
    order; only the round trips collapse into bounded batches, so a horde
    cannot outrun one settle's read budget either.
    """
    ids = [str(3000 + n) for n in range(150)]
    listents = "\n".join(f"2. zombieSteve (id={i})" for i in ids)

    class RecordingSock:
        """Socket stub that records writes instead of reaching a server."""

        def __init__(self, broken: bool = False) -> None:
            self.writes: list[bytes] = []
            self.broken = broken

        def settimeout(self, _v: float) -> None:
            return None

        def sendall(self, data: bytes) -> None:
            if self.broken:
                raise OSError("broken pipe")
            self.writes.append(data)

        def recv(self, _n: int) -> bytes:
            raise TimeoutError

        def close(self) -> None:
            return None

    class BatchTelnet(playtest_run.TelnetAdmin):
        def __init__(self, broken: bool = False) -> None:
            self.host = ""
            self.port = 0
            self.password = ""
            self.sock = RecordingSock(broken)
            self._sock = self.sock  # ty: ignore[invalid-assignment]
            self.settles = 0

        def exec(self, cmd: str) -> str:
            if cmd == "listents":
                return listents
            if cmd == "listplayers":
                return "'peerone' (id=171)"
            return ""

        def _recv(self, settle: float) -> str:
            self.settles += 1
            return "killed"

    tn = BatchTelnet()
    assert tn.kill_non_player_ai() == 150, "every listed AI id must be killed"
    writes = tn.sock.writes
    expected_writes = -(-150 // playtest_run.KILL_BATCH_SIZE)
    assert len(writes) == expected_writes, (
        f"{len(writes)} writes for 150 kills (batch size "
        f"{playtest_run.KILL_BATCH_SIZE})"
    )
    assert tn.settles == expected_writes, (
        f"{tn.settles} settles: a settle per command is the cost being removed"
    )
    sent = [line for write in writes for line in write.decode("utf-8").splitlines()]
    assert sent == [f"kill {i}" for i in ids], (
        f"batch changed the commands or their order: {sent[:4]}..."
    )
    assert max(len(w.decode("utf-8").splitlines()) for w in writes) == (
        playtest_run.KILL_BATCH_SIZE
    ), "a batch must stay inside the batch cap"

    # A session that dies mid-batch degrades like every other telnet failure:
    # the socket is closed, and the remaining batches fail fast as "no socket".
    dead = BatchTelnet(broken=True)
    errbuf = io.StringIO()
    with contextlib.redirect_stderr(errbuf):
        assert dead.kill_non_player_ai() == 150
    assert dead._sock is None, "a broken batch must close the session"
    assert "telnet batch exec fail" in errbuf.getvalue(), errbuf.getvalue()
    print("PASS telnet_mass_kill one write and one settle per batch of kills")


def test_telnet_replies_redact_player_names() -> None:
    """A player name is whatever a remote LAN peer chose, and every telnet
    caller logs a slice of the reply into a transcript that leaves the machine
    as a CI artifact. The name goes, the id stays: the callers reason about
    ids and counts, so what survives is the part that says a line parsed."""
    stock = "Total of 2 in the game\n'peerone' (id=171, pos=(0, 0, 0))\n'duo' (id=9)"
    redacted = playtest_run.redact_player_names(stock)
    assert "peerone" not in redacted, redacted
    assert "duo" not in redacted, redacted
    assert redacted.count("id=171") == 1 and redacted.count("id=9") == 1, redacted
    assert "Total of 2 in the game" in redacted, f"non-name line dropped: {redacted}"
    assert "pos=" not in redacted, f"the tail past the id survived: {redacted}"
    # The zdtd console prints "(entity 107) name", the id ahead of the name.
    zdtd = playtest_run.redact_player_names("(entity 107) peerone\n(entity 0) ghost")
    assert "peerone" not in zdtd, zdtd
    assert "ghost" not in zdtd, "the name after the id is personal too"
    assert "(entity 107)" in zdtd and "(entity 0)" in zdtd, f"ids lost: {zdtd}"

    # A listents reply is mixed: the AI lines carry a server-side prefab
    # name, and only the ids the AI table does not claim are redacted.
    ai_keywords = playtest_run.TelnetAdmin.AI_LINE_KEYWORDS
    listents = (
        "2. zombieSteve (id=3000)\n"
        "12. trader_rebecca (id=40)\n"
        "'peerone' (id=171, hp=100)\n"
        "Total of 3 in the game"
    )
    players = playtest_run.player_entity_ids(listents, ai_keywords)
    assert players == {"40", "171"}, players
    mixed = playtest_run.redact_player_names(listents, players)
    assert "peerone" not in mixed, mixed
    # The complement of the AI table is the safe side: a prefab the table
    # does not claim loses its name too, and the run loses nothing by it.
    assert "trader_rebecca" not in mixed, f"an unclaimed name survived: {mixed}"
    assert "zombieSteve" in mixed, f"the AI prefab name is not personal: {mixed}"
    assert "(id=3000)" in mixed, f"an id was lost: {mixed}"
    assert "Total of 3 in the game" in mixed, mixed

    # An empty reply has nothing to redact and must not become "None" or a
    # stray newline.
    assert playtest_run.redact_player_names("") == ""
    assert playtest_run.redact_player_names("no entities here") == "no entities here"

    # A reply can carry more than the entity the command was about: a kill
    # batch, a teleport, a bot target, a cvar read. Redacting only the id the
    # caller acted on left every other line in the same reply alone, so a
    # second player in one of those replies kept their name.
    mixed_reply = (
        "Killed entity zombieBoe (id=3000)\n"
        "'peerone' (id=171, pos=(0, 0, 0))\n"
        "(entity 172) peertwo\n"
    )
    safe = playtest_run.redact_non_ai_names(mixed_reply)
    assert "peerone" not in safe and "peertwo" not in safe, safe
    assert "zombieBoe" in safe, f"an AI prefab name is not personal: {safe}"
    for kept in ("(id=3000)", "id=171", "(entity 172)"):
        assert kept in safe, f"an id was lost ({kept}): {safe}"
    # No name survives a zdtd-style player line either: the complement the
    # redactor reads has to be the complement the AI table computes, or the
    # `(entity N)` spelling reads as AI and keeps its name.
    assert playtest_run.player_entity_ids(
        mixed_reply, playtest_run.TelnetAdmin.AI_LINE_KEYWORDS
    ) == {"171", "172"}, mixed_reply

    # Every logged slice of a telnet reply goes through the redaction, so a
    # name cannot reappear through a call site that never intended one.
    src = PLAYTEST_RUN.read_text(encoding="utf-8")
    for needle in (
        "(listents sample {sample[:100]!r})",
        "entities → {safe[:160]!r}",
        "kill fallback {eid} → {redact_non_ai_names(r)[:80]!r}",
        "reply unparsed: {redact_player_names(out)[-160:]!r}",
        "→ {safe[:120]!r}",
        "kill_player {pid} → {redact_non_ai_names(r)[:80]!r}",
        # Read off a player entity, and about a player entity: the same field
        # (a peer's chosen name) on the same path into the transcript.
        "tail={redact_non_ai_names(reply)[-160:]!r}",
        "bot player {ident} 1 -> {safe[:120]!r}",
    ):
        assert needle in src, f"a telnet reply slice is logged unredacted: {needle}"
    # The replies that name no person stay readable: a spawn names a prefab
    # class, a settime a clock, a say the harness's own token.
    for needle in ("spawnentityat {cls} → {r[:80]!r}", "settime 22000 → {r[:120]!r}"):
        assert needle in src, f"a non-personal reply stopped being logged: {needle}"
    print("PASS telnet_replies_redact_player_names")


def test_telnet_broken_session_degrades_to_empty_reply() -> None:
    """A telnet session that dies mid-poll (server restart, pipe reset) must
    degrade like every other telnet failure: exec closes the socket and
    returns "", and list_player_ids' lag re-read then sees no session. The
    old `assert self._sock` turned that expected operating error into an
    AssertionError that escaped the poll loop and killed the whole run with
    a traceback instead of a warn-and-retry next poll."""
    class BrokenPipe:
        """Socket stub whose transport is already gone."""

        def settimeout(self, _v: float) -> None:
            return None

        def sendall(self, _b: bytes) -> None:
            raise OSError("broken pipe")

        def recv(self, _n: int) -> bytes:
            raise OSError("connection reset")

        def close(self) -> None:
            return None

    tn = playtest_run.TelnetAdmin("127.0.0.1", 1, "")
    tn._sock = BrokenPipe()  # ty: ignore[invalid-assignment]
    errbuf = io.StringIO()
    with contextlib.redirect_stderr(errbuf):
        ids = tn.list_player_ids()
    assert ids == [], f"broken session must parse no players: {ids}"
    assert tn._sock is None, "exec must close the broken session"
    assert "telnet exec fail" in errbuf.getvalue(), errbuf.getvalue()

    # The same path with no socket at all (post-close callers): empty reply,
    # never an assert, and no 1.5s settle sleep on the dead handle.
    gone = playtest_run.TelnetAdmin("127.0.0.1", 1, "")
    gone._sock = None
    t0 = time.monotonic()
    assert gone.list_player_ids() == []
    assert time.monotonic() - t0 < 1.0, "dead-session read must not settle-wait"
    print("PASS telnet_broken_session dead session degrades to empty reply")


def test_spawn_near_players_trusts_only_live_sessions() -> None:
    """spawn_near_players books a fixture fire only when the telnet session
    survived the exchange: exec() closes the socket on transport failure and
    returns "", indistinguishable from silence, so a dead session must book
    zero (the barrier retries next poll) instead of counting a spawn that
    never reached the server (docstring contract on connected())."""
    class _LiveSock:
        """Non-None stand-in for an open session socket."""

        def settimeout(self, _v: float) -> None:
            return None

    class SpawnTelnet(playtest_run.TelnetAdmin):
        """Replays canned replies and can kill the session mid-exchange."""

        def __init__(self, replies: list[str], die_on: str | None = None) -> None:
            self._replies = list(replies)
            self.die_on = die_on
            self.sent: list[str] = []
            self.host = ""
            self.port = 0
            self.password = ""
            self._sock = None

        def open(self) -> None:
            self._sock = _LiveSock()  # ty: ignore[invalid-assignment]

        def exec(self, cmd: str) -> str:
            self.sent.append(cmd)
            if self._sock is None:
                return ""  # real exec sends nothing without a live session
            if self.die_on is not None and cmd == self.die_on:
                # Mirror exec(): a broken transport closes the session and
                # the caller cannot tell silence from failure.
                self._sock = None
                return ""
            return self._replies.pop(0)

    players = "Total of 1 in the game\n'peerone' (id=171, pos=(520.0, 62.0, 950.0))"

    # Session survived the exchange and the reply is not a miss: book one.
    ok = SpawnTelnet([players, "zombieBoe spawned id=3877"])
    ok.open()
    assert ok.spawn_near_players("zombieBoe") == 1, f"sent={ok.sent}"
    assert ok.sent == ["listplayers", "spawnentity 171 zombieBoe"], ok.sent

    # Session died on the spawn command itself: "" is indistinguishable from
    # silence, so nothing may be booked (the barrier retries next poll). The
    # fallback attempts run on the dead session and must stay unbooked too.
    died = SpawnTelnet([players], die_on="spawnentity 171 zombieBoe")
    died.open()
    assert died.spawn_near_players("zombieBoe") == 0, (
        f"a dead session was booked as a spawn: sent={died.sent}"
    )
    assert died.sent[:2] == ["listplayers", "spawnentity 171 zombieBoe"]
    assert all(cmd.startswith("spawnentityat ") for cmd in died.sent[2:]), died.sent

    # Alive session but every shape misses ("No spawn point" primary, ERR /
    # Unknown fallback replies): zero bookings, all three pad offsets tried.
    misses = SpawnTelnet(
        [
            players,
            "No spawn point found",
            "ERR: invalid position",
            "Unknown entity name",
            "ERR: invalid position",
        ]
    )
    misses.open()
    assert misses.spawn_near_players("zombieBoe") == 0, f"sent={misses.sent}"
    assert len(misses.sent) == 2 + 3, f"fallback stopped early: {misses.sent}"

    # Fallback success books exactly one, then stops issuing commands.
    rescued = SpawnTelnet([players, "No spawn point found", "spawned at pad"])
    rescued.open()
    assert rescued.spawn_near_players("zombieBoe") == 1, f"sent={rescued.sent}"
    assert rescued.sent[-1].startswith("spawnentityat zombieBoe "), rescued.sent
    print("PASS spawn_trust_only_live_sessions dead sessions never book spawns")


def test_repeat_lap_marks_do_not_accumulate_across_runs() -> None:
    """playtest_repeat.sh must not leave scratch behind in the report dir.

    The lap mark is a mktemp file in the shared report directory, and a run
    killed before its own `rm -f` leaves one there. Reruns then pile up an
    empty file per killed lap forever, so the script releases the mark it
    holds and sweeps the marks no live lap can still be using."""

    script = _SCRIPTS / "playtest_repeat.sh"
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        report_dir = tmp / "reports"
        report_dir.mkdir()
        # A mark from a run that is long gone, and one from a session that
        # could still be reading through it right now.
        stale = report_dir / ".lap-mark.STALE01"
        fresh = report_dir / ".lap-mark.FRESH1"
        for mark in (stale, fresh):
            mark.write_text("", encoding="utf-8")
        one_day_ago = time.time() - 3 * 24 * 3600
        os.utime(stale, (one_day_ago, one_day_ago))

        stub_bin = tmp / "bin"
        stub_bin.mkdir()
        uv = stub_bin / "uv"
        # The orchestrator is stubbed to a no-op success: the sweep and the
        # mark release are what is under test, not a playtest run.
        uv.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        uv.chmod(0o755)
        env = {**os.environ, "PATH": f"{stub_bin}{os.pathsep}{os.environ['PATH']}"}
        proc = subprocess.run(
            [
                "bash",
                str(script),
                "--laps",
                "1",
                "--logdir",
                str(report_dir),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=60,
            check=False,
        )
        assert not stale.exists(), f"a dead run's lap mark was never swept: {proc.stdout}"
        assert fresh.exists(), (
            f"a concurrent session's fresh lap mark was swept: {proc.stdout}"
        )
        left = sorted(p.name for p in report_dir.glob(".lap-mark.*"))
        assert left == [fresh.name], f"the run left its own marks behind: {left}"
    print("PASS repeat_lap_marks dead marks swept, live ones left alone")


def test_repeat_rejects_unusable_lap_mark_window() -> None:
    """PLAYTEST_LAP_MARK_STALE_SEC is arithmetic, so it is checked like --laps.

    The value reaches `$(( MARK_STALE_SEC / 60 ))`. This script runs without
    `set -e`, so a non-numeric value aborts the sweep on a bash arithmetic
    error and the abandoned marks are never reclaimed, with nothing said; a
    value under a minute reads as "sweep off" rather than the near-instant
    sweep that was asked for. Both must fail before any lap runs.
    """

    script = _SCRIPTS / "playtest_repeat.sh"
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        report_dir = tmp / "reports"
        report_dir.mkdir()
        mark = report_dir / ".lap-mark.STAY01"
        mark.write_text("", encoding="utf-8")

        stub_bin = tmp / "bin"
        stub_bin.mkdir()
        uv = stub_bin / "uv"
        # The orchestrator is stubbed to succeed: nothing but the validation
        # is under test, so a run that reaches the stub has already failed.
        uv.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        uv.chmod(0o755)
        env = {
            **os.environ,
            "PATH": f"{stub_bin}{os.pathsep}{os.environ['PATH']}",
        }
        for value, why in (("24h", "a duration"), ("0", "zero"), ("-5", "negative")):
            proc = subprocess.run(
                [
                    "bash",
                    str(script),
                    "--laps",
                    "1",
                    "--logdir",
                    str(report_dir),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={**env, "PLAYTEST_LAP_MARK_STALE_SEC": value},
                timeout=60,
                check=False,
            )
            assert proc.returncode == 2, f"{why} window accepted: {proc.stdout!r}"
            assert "PLAYTEST_LAP_MARK_STALE_SEC" in proc.stderr, proc.stderr
            assert mark.exists(), f"{why} window swept marks before it was rejected"

    help_proc = subprocess.run(
        ["bash", str(script), "-h"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert help_proc.returncode == 0, help_proc.stderr
    for token in (
        "PLAYTEST_LAPS",
        "PLAYTEST_SUITE",
        "LOGDIR",
        "PLAYTEST_LAP_MARK_STALE_SEC",
        "Exit codes:",
    ):
        assert token in help_proc.stdout, (
            f"the header the operator reads names no {token}: {help_proc.stdout!r}"
        )
    assert "set -uo pipefail" not in help_proc.stdout, (
        "the help range ran past the header into the script body"
    )
    print("PASS repeat_lap_window a junk sweep window is rejected before any lap")


def test_bot_barriers_converge_instead_of_adding_a_bot() -> None:
    """Both bot barriers must leave the roster where the first run left it.

    `bot spawn 1` is an increment, so a barrier that fires a second time
    (a duplicated marker, a rejoin phase replaying the setup barrier) would
    put another bot in a world the case is about to measure. They set the
    wanted roster instead: read it, and act only on the deficit."""

    class BotTelnet(playtest_run.TelnetAdmin):
        """Replays canned `bot list` replies and records what was sent."""

        def __init__(self, players: str, bot_lists: list[str]) -> None:
            self._players = players
            self._bot_lists = list(bot_lists)
            self.sent: list[str] = []
            self.host = ""
            self.port = 0
            self.password = ""
            self._sock = None

        def list_player_ids(self) -> list[int]:
            return []

        def exec(self, cmd: str) -> str:
            self.sent.append(cmd)
            return self._bot_lists.pop(0) if self._bot_lists else ""

    one_bot = "Bot 1: botone hp=100\nBot count 1"
    six_bots = "".join(f"Bot {i}: botone hp=100\n" for i in range(6))

    # No players listed, and a bot is already up: a second fire must not add
    # another one.
    repeat = BotTelnet("", [one_bot, one_bot])
    playtest_run.barrier_bot_near_player(repeat)
    playtest_run.barrier_bot_near_player(repeat)
    assert repeat.sent == ["bot list", "bot list"], (
        f"a bot that was already up was replaced by another spawn: {repeat.sent}"
    )

    # Empty roster: the deficit is one bot, spawned once.
    empty = BotTelnet("", ["", ""])
    playtest_run.barrier_bot_near_player(empty)
    playtest_run.barrier_bot_near_player(empty)
    assert empty.sent == ["bot list", "bot spawn 1", "bot list", "bot spawn 1"], (
        f"the empty-roster path must still spawn: {empty.sent}"
    )

    # ensure_bots holds the roster at its floor with the absolute count form,
    # so a repeat that already sees 6 bots sends nothing.
    full = BotTelnet("", [six_bots, six_bots])
    playtest_run.barrier_ensure_bots(full)
    playtest_run.barrier_ensure_bots(full)
    assert full.sent == ["bot list", "bot list"], (
        f"a full roster was topped up again: {full.sent}"
    )

    short = BotTelnet("", ["Bot 1: botone hp=100", six_bots, six_bots])
    playtest_run.barrier_ensure_bots(short)
    playtest_run.barrier_ensure_bots(short)
    assert short.sent == ["bot list", "bot count 6", "bot list"], (
        f"the short roster must be set to the floor once: {short.sent}"
    )
    print("PASS bot_barrier_convergence a repeated fire adds no bot")


def test_loadgen_barrier_reuse_matches_role_and_liveness() -> None:
    """A repeated loadgen fire must not restart the roster it already asked
    for: the mp cases measure the peer and the bot roster separately, and a
    restart disconnects whichever one is up. A process for the other role, or
    one that has exited, is not the roster the barrier wants."""

    class Proc:
        def __init__(self, alive: bool) -> None:
            self._alive = alive

        def poll(self) -> int | None:
            return None if self._alive else 0

    peer, bots, dead = Proc(True), Proc(True), Proc(False)
    serving = playtest_run.loadgen_already_serving
    assert serving(playtest_run.LOADGEN_ROLE_BOTS, playtest_run.LOADGEN_ROLE_BOTS, bots)
    assert serving(playtest_run.LOADGEN_ROLE_PEER, playtest_run.LOADGEN_ROLE_PEER, peer)
    assert not serving(
        playtest_run.LOADGEN_ROLE_PEER, playtest_run.LOADGEN_ROLE_BOTS, bots
    ), "the bots roster must not answer the peer barrier"
    assert not serving(
        playtest_run.LOADGEN_ROLE_BOTS, playtest_run.LOADGEN_ROLE_PEER, peer
    ), "the peer must not answer the bots barrier"
    assert not serving(
        playtest_run.LOADGEN_ROLE_BOTS, playtest_run.LOADGEN_ROLE_BOTS, dead
    ), "an exited roster has to be started again"
    assert not serving(None, playtest_run.LOADGEN_ROLE_BOTS, bots), (
        "a process nobody recorded a role for cannot be reused"
    )
    assert not serving(playtest_run.LOADGEN_ROLE_BOTS, playtest_run.LOADGEN_ROLE_BOTS, None)
    print("PASS loadgen_barrier_reuse a repeat fire keeps the live roster")


def test_safe_barrier_param_rejects_command_shapes() -> None:
    """Barrier parameters are lifted from client-log lines (attacker-reachable
    via remote chat) and interpolated into telnet console commands. Only
    identifier-shaped tokens may cross: whitespace would smuggle a second
    command onto the next telnet line, quotes and metacharacters reach the
    unquoted `say <token>` form as commands."""
    for good in (
        "ptchat12345",
        "zombieBoe",
        "vehicleMotorcycle",
        "npcTraderJoel",
        "a" * 64,
    ):
        assert playtest_run.safe_barrier_param(good), f"{good!r} must pass"
    for bad in (
        "",
        "two words",
        'say" hacked',
        "x\nsay hacked",
        "x\rsay hacked",
        "semi;colon",
        "$(...)",
        "`cmd`",
        "a" * 65,
        "ptchat-1;kill 4",
        "tab\tsep",
    ):
        assert not playtest_run.safe_barrier_param(bad), f"{bad!r} must be dropped"
    print("PASS barrier_param_validation identifiers only, injection shapes dropped")


def test_safe_barrier_param_gates_both_telnet_handlers() -> None:
    """Wiring gate: every log-derived barrier parameter forwarded into a
    telnet command (chat_echo token, spawn_vehicle class) must pass through
    safe_barrier_param inside main(). A new handler that skips the check
    reopens the log-to-console injection path."""
    tree = ast.parse(PLAYTEST_RUN.read_text(encoding="utf-8"))
    mains = [
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main"
    ]
    assert len(mains) == 1
    calls = sum(
        1
        for n in ast.walk(mains[0])
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "safe_barrier_param"
    )
    assert calls >= 2, (
        f"chat_echo and spawn_vehicle handlers must validate via "
        f"safe_barrier_param, found {calls} call(s) in main()"
    )
    print("PASS barrier_param_wiring both parameterised handlers validated")


def test_chat_echo_says_each_token_once() -> None:
    """`say` reaches every player on the server, so one serviced fire must
    emit one command. The handler used to send the bare and the quoted form of
    the same identifier token, which printed every token twice on every
    serviced barrier; the token is identifier-shaped by the time it gets
    there, so the second form bought nothing."""
    tree = ast.parse(PLAYTEST_RUN.read_text(encoding="utf-8"))
    mains = [
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main"
    ]
    assert len(mains) == 1
    loops = [
        n
        for n in ast.walk(mains[0])
        if isinstance(n, ast.For)
        and "chat_echo:" in ast.unparse(n.iter)
    ]
    assert len(loops) == 1, f"expected one chat_echo service loop, found {len(loops)}"
    says = [
        n
        for n in ast.walk(loops[0])
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "exec"
        and ast.unparse(n.args[0]).startswith("f'say ")
    ]
    assert len(says) == 1, (
        f"one chat_echo fire must send one say, found {len(says)}: "
        f"{[ast.unparse(s.args[0]) for s in says]}"
    )
    print("PASS chat_echo echo one say per token, not the same line twice")


def test_scrub_strips_control_chars_from_echoed_log_text() -> None:
    """Log bytes echoed to the operator terminal carry remote chat text;
    control characters (ESC introducing terminal escapes, CR rewriting
    lines) must not survive into orchestrator stdout. Tab/LF stay so dumps
    remain readable."""
    scrub = playtest_run.scrub
    assert scrub("normal line") == "normal line"
    assert scrub("\x1b[31mred\x1b[0m") == "[31mred[0m"
    assert scrub("hide\x0bme\x00\x07") == "hideme"
    assert scrub("cr\rinjected") == "crinjected", "CR must go (line-rewrite)"
    assert scrub("keep\ttabs\nand\nlines") == "keep\ttabs\nand\nlines"
    # C1 is the 8-bit form of the same escapes: U+009B is CSI, so a log line
    # that decodes to it repaints the operator's terminal exactly as ESC [ does.
    # video_review.terminal_safe already stripped the block; this is the echo
    # path, and the two agreed on nothing until now.
    assert scrub("csi\x9b2Jcleared") == "csi2Jcleared"
    assert scrub("pad\x80\x9fend") == "padend"
    assert scrub("café 🧟 keeps its text") == "café 🧟 keeps its text", (
        "C1 is a control range, not a byte-range test on the text"
    )
    print("PASS log_scrub control chars stripped from terminal echoes")


def test_telnet_recv_scrubs_control_chars() -> None:
    """Telnet replies echo remote-peer-chosen names (listplayers player
    names, listents entity names) and every caller logs slices of them to
    the operator terminal. _recv is the single control-char boundary: ESC,
    NUL, BEL, and CR must be stripped there so no exec/get_cvar/list echo
    can emit terminal escapes, while printable text survives for the id
    regexes, keyword checks, and cvar number extraction."""
    class EscapedSocket:
        """Replays one payload then acts closed."""

        def __init__(self, payload: bytes) -> None:
            self._payload = payload
            self.sent: list[bytes] = []

        def settimeout(self, _v: float) -> None:
            return None

        def sendall(self, data: bytes) -> None:
            self.sent.append(data)

        def recv(self, _n: int) -> bytes:
            chunk, self._payload = self._payload, b""
            return chunk

        def close(self) -> None:
            return None

    tn = playtest_run.TelnetAdmin("127.0.0.1", 1, "")
    tn._sock = EscapedSocket(  # ty: ignore[invalid-assignment]
        b"\x1b[2J\x00'p\x07layer' (id=171)\r\nTotal of 1 in the game\n"
    )
    out = tn._recv(0.0)
    for bad in ("\x1b", "\x00", "\x07", "\r"):
        assert bad not in out, f"{bad!r} survived the telnet boundary: {out!r}"
    assert "'player' (id=171)" in out, f"visible reply text lost: {out!r}"
    assert "Total of 1" in out, f"reply lines lost: {out!r}"
    # Verdict parsing still works on the scrubbed form (the escape debris
    # stays clear of the token so the id regexes see the same boundaries).
    scrubbed_cvar = EscapedSocket(b"\x1b[0m\nHoldingController = 3\r\n")
    tn._sock = scrubbed_cvar  # ty: ignore[invalid-assignment]
    assert tn.get_cvar("HoldingController", 171) == 3.0
    assert scrubbed_cvar.sent == [b"cvar get HoldingController -p 171\n"]
    print("PASS telnet_recv_scrub replies scrubbed once at the socket boundary")


def test_result_echo_line_scrubs_parsed_rows() -> None:
    """Result rows echo parsed client-log fields (case ids and provider
    detail strings) to the operator terminal: the same control-char scrub
    as every other interactive echo must apply, and the row shapes must stay
    byte-identical for clean input."""
    line = playtest_run.result_echo_line(
        {"status": "PASS", "case": "smoke/join", "detail": "ok"}
    )
    assert line == "  PASS smoke/join ok", f"clean shape drifted: {line!r}"
    peer = playtest_run.result_echo_line(
        {"status": "FAIL", "case": "mp/s", "detail": "d"}, peer=True
    )
    assert peer == "  peer FAIL mp/s d", f"peer shape drifted: {peer!r}"
    dirty = playtest_run.result_echo_line(
        {"status": "FAIL", "case": "chat/echo", "detail": "\x1b[2J\x00cr\rinj"}
    )
    assert "\x1b" not in dirty and "\r" not in dirty and "\x00" not in dirty, (
        f"control chars reached the terminal echo: {dirty!r}"
    )
    assert "[2Jcrinj" in dirty, f"visible text must survive the scrub: {dirty!r}"
    print("PASS result_echo_line parsed rows scrubbed before terminal echo")


def test_result_row_echoes_all_routed_through_helper() -> None:
    """A direct f-string echo of a parsed row reintroduces the escape path;
    every row echo in main() must call the scrubbed helper instead."""
    src = Path(playtest_run.__file__).read_text(encoding="utf-8")
    direct = re.findall(r'log\(f"  \{r\[.status.\]\}', src)
    assert not direct, (
        f"{len(direct)} result row echo(es) bypass result_echo_line"
    )
    calls = len(re.findall(r"\bresult_echo_line\(", src))
    # 1 definition + 1 docstring mention aside: 4 call sites in main().
    assert calls >= 5, f"helper defined but unwired: {calls} reference(s)"
    print("PASS result_row_echo_wiring every row echo routed through helper")


def test_progress_crumb_only_quotes_harness_lines() -> None:
    """A progress crumb is echoed into the run transcript, which leaves the
    machine as a CI artifact. This instance joins without a join password, so
    a remote LAN player can put text of their own on the client log inside one
    chat message; matching the harness tag as a substring would turn that
    peer's text into a `progress:` line in the transcript. A harness line is a
    line whose first bracketed token is the tag, which is the rule the log
    parser already draws so chat cannot forge a verdict."""
    chat = (
        "[7dtd] Chat from 'peer': mail me at peer@example.test, "
        "[7dtd-playtest] PASS fake/case\n"
    )
    assert playtest_run.latest_playtest_crumb(chat) == "", "peer chat echoed as a crumb"
    connect_chat = (
        "[7dtd] Chat from 'peer': my address is peer@example.test "
        "[7dtd-fastconnect] Connect by IP\n"
    )
    assert playtest_run.latest_playtest_crumb(connect_chat) == "", (
        "peer chat echoed as a connect crumb"
    )
    run_lines = (
        "2026-08-25T11:44:24 56.401 INF [7dtd] Chat from 'peer': hello\n"
        "2026-08-25T11:44:25 57.000 INF [7dtd-playtest] smoke/join running\n"
        "2026-08-25T11:44:26 58.000 INF [7dtd-fastconnect] Connect by IP ok\n"
        "2026-08-25T11:44:27 59.000 INF [7dtd] Chat from 'peer': bye\n"
    )
    crumb = playtest_run.latest_playtest_crumb(run_lines)
    assert crumb.endswith("Connect by IP ok"), f"the last harness line was lost: {crumb!r}"
    assert "hello" not in crumb and "bye" not in crumb, f"chat text rode along: {crumb!r}"
    assert playtest_run.latest_playtest_crumb("no tags here at all\n") == ""
    print("PASS progress_crumb only harness lines reach the transcript")


def test_resolve_telnet_password_paths() -> None:
    """Attach uses its operator credential; managed stock binds loopback."""
    resolve = playtest_run.resolve_telnet_password

    assert resolve("operator-pw", no_server=False) == ""
    assert resolve("operator-pw", no_server=True) == "operator-pw"

    try:
        resolve("", no_server=True)
    except ValueError as ex:
        assert "--telnet-password" in str(ex), ex
    else:
        raise AssertionError("attach mode accepted a missing telnet credential")

    assert resolve("", no_server=False) == ""
    print("PASS telnet_password_resolution attach credential / managed loopback")


def test_client_install_is_discovered_from_steam_libraries() -> None:
    """A library on another disk is read out of Steam's own catalogue.

    Hardcoding a library is what sends a run at the wrong install, or at none:
    the launcher then exits with "Game not found" into a log the orchestrator
    is not reading yet, and the run spends its whole timeout waiting.
    """
    with tempfile.TemporaryDirectory() as tmp:
        home = pathlib.Path(tmp)
        native = home / ".local/share/Steam/steamapps"
        (native / "common").mkdir(parents=True)
        game = home / "second-disk/Steam/steamapps/common/7 Days To Die"
        game.mkdir(parents=True)
        (game / playtest_run.CLIENT_EXECUTABLE).write_text("", encoding="utf-8")
        library = home / "second-disk/Steam"
        (native / "libraryfolders.vdf").write_text(
            '"libraryfolders"\n{\n\t"0"\n\t{\n\t\t"path"\t\t"' + str(library) + '"\n\t}\n}\n',
            encoding="utf-8",
        )
        found = playtest_run.client_game_dir(env={}, home=home)
        assert found == game, f"expected {game}, got {found}"
    print("PASS client_install_discovery found via libraryfolders.vdf")


def test_no_client_install_is_a_refusal_not_a_guess() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        home = pathlib.Path(tmp)
        (home / ".local/share/Steam/steamapps/common").mkdir(parents=True)
        assert playtest_run.client_game_dir(env={}, home=home) is None
    print("PASS client_install_refusal no install found reports None")


def test_game_env_wins_over_discovery() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        home = pathlib.Path(tmp)
        explicit = home / "explicit"
        found = playtest_run.client_game_dir(env={"GAME": str(explicit)}, home=home)
        assert found == explicit, found
    print("PASS client_install_env_wins GAME overrides discovery")


def test_client_compat_follows_the_install_library() -> None:
    """The prefix belongs to the library the client is in, not to a fixed one."""
    game = pathlib.Path("/data/games/Steam/steamapps/common/7 Days To Die")
    compat = playtest_run.client_compat_for_game(game, env={})
    expected = pathlib.Path(
        "/data/games/Steam/steamapps/compatdata/" + playtest_run.STEAM_APPID
    )
    assert compat == expected, compat
    relative_game = pathlib.Path("Steam/steamapps/common/7 Days To Die")
    assert playtest_run.client_compat_for_game(relative_game, env={}) == (
        pathlib.Path("Steam/steamapps/compatdata") / playtest_run.STEAM_APPID
    )
    override = pathlib.Path("/elsewhere/prefix")
    assert playtest_run.client_compat_for_game(game, env={"COMPAT": str(override)}) == override
    print("PASS client_compat_follows_library prefix derived from the library")

def test_acquire_exclusive_lock_undoes_published_claim_on_interrupt() -> None:
    """A signal-driven SystemExit escaping after the claim was published must
    not leave it standing: main() has not set lock_held yet, so its finally
    would skip release and the orphan claim would sit unheartbeated until
    the stale window passes, blocking every other agent."""
    with tempfile.TemporaryDirectory(prefix="playtest-acq-") as td:
        lock = Path(td) / "playtest_running"
        sid = "grok-20260810-231500-a1b2c3d4e5f6"

        # Captured before patching so the fake can publish a real claim
        # without recursing into itself.
        real_acquire = pl.acquire

        def publish_then_die(
            session: str,
            *,
            path: Path | None = None,
            live_probe: Callable[[], bool] | None = None,
            max_age_sec: float | None = None,
            env: pl.LockEnv | None = None,
        ) -> pl.LockState:
            # This gate is about the orphan claim, not live-runtime detection
            # (which has its own tests). Reading the real host process table
            # made an offline gate fail whenever any dedicated happened to be
            # running on the machine.
            state = real_acquire(session, path=path, live_probe=lambda: False)
            if not (state.running and state.session == session):
                raise AssertionError(f"fake acquire failed to publish: {state}")
            # Model the signal landing after publication but before main()
            # records lock_held.
            raise SystemExit(128 + 15)

        orig = pl.acquire
        pl.acquire = publish_then_die  # ty: ignore[invalid-assignment]
        raised = False
        try:
            try:
                playtest_run.acquire_exclusive_lock(sid, lock)
            except SystemExit:
                raised = True
        finally:
            pl.acquire = orig
        assert raised, "interrupt must propagate out of acquire_exclusive_lock"
        state = pl.read_lock(lock)
        assert not state.running and state.session is None, (
            f"published claim survived interrupt: {state}"
        )
    print("PASS acquire_exclusive_lock_undo interrupt releases published claim")


def test_acquire_exclusive_lock_refusal_leaves_foreign_record() -> None:
    """A refused acquire fails like a bare acquire and leaves the foreign
    record exactly as it was: the interrupt-undo release refuses to write
    for a session the file does not name."""
    with tempfile.TemporaryDirectory(prefix="playtest-acqr-") as td:
        lock = Path(td) / "playtest_running"
        owner = "owner-20260810-000000-aaaaaaaaaaaa"
        other = "other-20260810-000001-bbbbbbbbbbbb"
        pl.acquire(owner, path=lock, live_probe=lambda: False)
        try:
            playtest_run.acquire_exclusive_lock(other, lock)
            raise AssertionError("foreign acquire must refuse")
        except pl.PlaytestLockError as ex:
            assert ex.reason == "foreign_holder", f"reason={ex.reason}"
        state = pl.read_lock(lock)
        assert state.running and state.session == owner, (
            f"refusal disturbed the foreign record: {state}"
        )
    print("PASS acquire_exclusive_lock_refusal foreign record untouched")


def test_acquire_exclusive_lock_marks_held_inside_guarded_region() -> None:
    """mark_held must run inside the undo-release guard, before the wrapper
    returns: main's lock_held flag has to flip in the same region that
    releases on interrupt, or a signal landing between publication and the
    flag write would exit through a finally that still sees lock_held=False
    and strand the fresh claim unheartbeated."""
    with tempfile.TemporaryDirectory(prefix="playtest-acqm-") as td:
        lock = Path(td) / "playtest_running"
        sid = "grok-20260810-231500-a1b2c3d4e5f6"
        marks: list[int] = []
        # Offline gate: pin the mark_held wiring, not live-runtime detection.
        # The default probe reads the host process table, which made this fail
        # whenever any dedicated happened to be running on the machine.
        playtest_run.acquire_exclusive_lock(
            sid, lock, mark_held=lambda: marks.append(1), live_probe=lambda: False
        )
        assert marks == [1], f"successful publish must mark held once: {marks}"
        state = pl.read_lock(lock)
        assert state.running and state.session == sid, (
            f"successful acquire must leave the claim standing: {state}"
        )

    # Refusal: the flag must stay down so main's finally keeps skipping
    # process teardown for a lock we never held.
    with tempfile.TemporaryDirectory(prefix="playtest-acqn-") as td:
        lock = Path(td) / "playtest_running"
        owner = "owner-20260810-000000-aaaaaaaaaaaa"
        other = "other-20260810-000001-bbbbbbbbbbbb"
        pl.acquire(owner, path=lock, live_probe=lambda: False)
        marks = []
        try:
            playtest_run.acquire_exclusive_lock(
                other, lock, mark_held=lambda: marks.append(1), live_probe=lambda: False
            )
            raise AssertionError("foreign acquire must refuse")
        except pl.PlaytestLockError:
            pass
        assert marks == [], f"refused acquire must not mark held: {marks}"
    print("PASS acquire_exclusive_lock_mark_held flag flips inside the guard")


def test_block_termination_signals_blocks_then_restores() -> None:
    """The finally's first action must mask TERM/HUP/INT on this thread so a
    first-ever signal landing between cleanup entry and the SIG_IGN disarm
    is pended instead of raising SystemExit mid-teardown; the helper must be
    transparent about the prior mask so tests (and any future caller) can
    restore it."""
    before = signal.pthread_sigmask(signal.SIG_BLOCK, set())
    playtest_run._block_termination_signals()
    try:
        after = signal.pthread_sigmask(signal.SIG_BLOCK, set())
        for name in ("SIGTERM", "SIGHUP", "SIGINT"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            assert sig in after, f"{name} not blocked by the teardown mask"
            assert sig not in before, f"{name} unexpectedly blocked beforehand"
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, before)
    print("PASS block_termination_signals masks TERM/HUP/INT until restored")


def test_termination_signal_family_covers_sigint() -> None:
    """SIGINT must be a member of the shared signal tuple: handler install,
    teardown disarm, and the cleanup mask all derive from it, so leaving
    Ctrl+C out of the tuple re-opens the strand-a-runtime-under-a-claim
    wedge through KeyboardInterrupt."""
    assert "SIGINT" in playtest_run._TERMINATION_SIGNAL_NAMES, (
        f"termination family {playtest_run._TERMINATION_SIGNAL_NAMES} "
        "must include SIGINT"
    )
    print("PASS termination_signal_family covers SIGINT")


def test_heartbeat_claim_lost_policy() -> None:
    """heartbeat_claim_lost is the orchestrator's read of HeartbeatLoop's
    takeover detection: False while we own (or no heartbeat at all), True as
    soon as a refresh was refused because the file names someone else."""
    assert playtest_run.heartbeat_claim_lost(None) is False

    with tempfile.TemporaryDirectory(prefix="playtest-lostclaim-") as td:
        lock = Path(td) / "playtest_running"
        owner = "owner-20260810-000000-aaaaaaaaaaaa"
        taker = "taker-20260810-000001-bbbbbbbbbbbb"

        # A real HeartbeatThread, never started: constructing it spawns
        # nothing, so the policy loop can be driven synchronously here.
        # The flag is read into a local before each assert because a type checker
        # otherwise carries the first False narrow across the mutating
        # tick() calls and declares the takeover branch unreachable.
        pl.acquire(owner, path=lock, live_probe=lambda: False)
        thread = pl.HeartbeatThread(owner, path=lock)
        assert playtest_run.heartbeat_claim_lost(thread) is False

        thread.loop.tick(force=True)
        lost_after_own = thread.loop.lost_claim
        assert lost_after_own is False
        assert playtest_run.heartbeat_claim_lost(thread) is False

        # Foreign takeover while our heartbeat is still running (the stale
        # reclaim case): the next refresh must flip lost_claim.
        pl.release(owner, path=lock)
        pl.acquire(taker, path=lock, live_probe=lambda: False)
        thread.loop.tick(force=True)
        lost_after_takeover = thread.loop.lost_claim
        assert lost_after_takeover is True
        assert playtest_run.heartbeat_claim_lost(thread) is True
    print("PASS heartbeat_claim_lost flips only on foreign takeover")


def test_lock_lost_abort_wired_into_poll_loops() -> None:
    """Both long-lived poll loops (rejoin setup and main) must consult the
    heartbeat's lost-claim flag and write the run-ended marker on that exit
    path, or a mid-run takeover would let this run keep driving client and
    server concurrently with the new holder's."""
    text = PLAYTEST_RUN.read_text(encoding="utf-8")
    guards = re.findall(r"^\s+if abort_if_lock_lost\(\):", text, re.M)
    assert len(guards) == 2, (
        f"expected the lost-claim guard in both poll loops, found {len(guards)}"
    )
    tree = ast.parse(text)

    def _find_main() -> ast.FunctionDef:
        mains = [
            n for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "main"
        ]
        assert len(mains) == 1, "expected exactly one main() definition"
        return mains[0]

    main_fn = _find_main()
    names = {
        n.func.id
        for n in ast.walk(main_fn)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }
    for required in ("abort_if_lock_lost", "write_run_ended"):
        assert required in names, (
            f"main() never calls {required}; the guard or marker is unwired"
        )
    print("PASS lock_lost_abort wired into both poll loops")


def test_client_mute_env_contract() -> None:
    """CLIENT_MUTE defaults on and only the documented off-spellings disable
    it; PLAYTEST_MUTE / SEVEN_DAYS_TO_DIE_CLIENT_MUTE are fallbacks in order.
    The mute helper silences a real player's audio session when this
    misreads, so pin the behavior, not just the source text."""
    names = ("CLIENT_MUTE", "PLAYTEST_MUTE", "SEVEN_DAYS_TO_DIE_CLIENT_MUTE")
    saved = {n: os.environ.get(n) for n in names}
    try:
        for n in names:
            os.environ.pop(n, None)
        assert playtest_run.client_mute_enabled() is True, "default must be muted"
        for off in ("0", "false", "No", "OFF", " off "):
            os.environ["CLIENT_MUTE"] = off
            assert playtest_run.client_mute_enabled() is False, f"CLIENT_MUTE={off!r}"
            os.environ["CLIENT_MUTE"] = "1"
        for on in ("1", "true", ""):
            os.environ["CLIENT_MUTE"] = on
            assert playtest_run.client_mute_enabled() is True, f"CLIENT_MUTE={on!r}"

        # First set name wins: an opt-out beats a later alias's default-on,
        # and each alias disables on its own when the earlier ones are unset.
        os.environ["CLIENT_MUTE"] = "0"
        os.environ["PLAYTEST_MUTE"] = "1"
        assert playtest_run.client_mute_enabled() is False, "CLIENT_MUTE lost to alias"
        os.environ.pop("CLIENT_MUTE")
        assert playtest_run.client_mute_enabled() is True, "PLAYTEST_MUTE=1 must keep mute"
        os.environ["PLAYTEST_MUTE"] = "0"
        assert playtest_run.client_mute_enabled() is False, "alias opt-out ignored"
        os.environ.pop("PLAYTEST_MUTE")
        os.environ["SEVEN_DAYS_TO_DIE_CLIENT_MUTE"] = "off"
        assert playtest_run.client_mute_enabled() is False, "legacy alias opt-out ignored"
    finally:
        for n, old in saved.items():
            if old is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = old
    print("PASS client_mute_env_contract default on, documented opt-outs, alias order")


def test_write_zdtd_apm_dump_fails_closed_without_markers() -> None:
    """The APM evidence writer must never invent a live snapshot: only output
    carrying real zdtd markers becomes a dump (prefixed with run_id for
    correlation); marker-less or empty output writes the failure sentinel so
    the client cannot soft-pass synthetic data, and a missing binary writes
    nothing at all."""
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        dump_path = tdp / "apm" / "dump.txt"

        def fake_zdtd(body: str) -> Path:
            exe = tdp / "zdtd"
            exe.write_text(f"#!/bin/sh\ncat <<'EOF'\n{body}EOF\n", encoding="utf-8")
            exe.chmod(0o755)
            return exe

        # Live markers: dump written, run_id prefixed, verdict True.
        exe = fake_zdtd("zdtd-apm tick_total=3 wall_ns=100\n")
        assert playtest_run.write_zdtd_apm_dump(
            exe, tdp / "world", tdp / "srv", dump_path, run_id="run-42"
        )
        assert dump_path.read_text(encoding="utf-8") == (
            "run_id=run-42\nzdtd-apm tick_total=3 wall_ns=100\n"
        ), dump_path.read_text(encoding="utf-8")

        # No markers: fail closed with the sentinel, not synthetic evidence.
        dump_path.unlink()
        exe = fake_zdtd("boot noise only\n")
        assert not playtest_run.write_zdtd_apm_dump(
            exe, tdp / "world", tdp / "srv", dump_path
        ), "marker-less output must not read as an APM snapshot"
        assert dump_path.read_text(encoding="utf-8") == (
            "APM_DUMP_FAILED no markers from zdtd --ticks\n"
        )

        # Missing binary: warn + False, nothing is written anywhere.
        dump_path.unlink()
        assert not playtest_run.write_zdtd_apm_dump(
            tdp / "absent-zdtd", tdp / "world", tdp / "srv", dump_path
        )
        assert not dump_path.exists(), "a failed run must leave no dump behind"
    print("PASS apm_dump_fail_closed markers required, sentinel on miss")


def test_playtest_case_refs_env_rejoin_uses_sibling_file() -> None:
    import suite_loader

    with tempfile.TemporaryDirectory(prefix="playtest-caserefs-") as td:
        root = Path(td)
        verify = {
            "id": "feat-restart",
            "provision": "managed",
            "backend": "stock",
            "fresh": True,
            "mods": ["playtest", "fastconnect"],
            "server_mods": ["playtest"],
            "server": {"GameWorld": "Navezgane"},
            "host": {"fixtures": True, "loadgen": False},
            "cases": [
                {
                    "id": "rejoin",
                    "kind": "live",
                    "ref": "catalog.feat-restart.rejoin",
                }
            ],
        }
        setup = dict(verify)
        setup["id"] = "feat-restart-setup"
        setup["cases"] = [
            {
                "id": "setup",
                "kind": "live",
                "ref": "catalog.feat-restart-setup.setup",
            }
        ]
        verify_path = root / "feat-restart.json"
        verify_path.write_text(json.dumps(verify), encoding="utf-8")
        (root / "feat-restart-setup.json").write_text(
            json.dumps(setup), encoding="utf-8"
        )
        doc = suite_loader.load_suite_file(verify_path)
        extra = {"FOO": "1"}
        setup_env = playtest_run.playtest_case_refs_env(
            extra, "feat-restart-setup", doc, verify_path
        )
        assert setup_env["PLAYTEST_CASE_REFS"] == "catalog.feat-restart-setup.setup"
        assert setup_env["FOO"] == "1"
        verify_env = playtest_run.playtest_case_refs_env(
            extra, "feat-restart", doc, verify_path
        )
        assert verify_env["PLAYTEST_CASE_REFS"] == "catalog.feat-restart.rejoin"
        leaked = playtest_run.playtest_case_refs_env(
            {"PLAYTEST_CASE_REFS": ",".join(doc.case_refs)},
            "feat-restart-setup",
            doc,
            None,
        )
        assert "PLAYTEST_CASE_REFS" not in leaked
    print("PASS rejoin_case_refs_use_armed_suite")


def test_rejoin_setup_suite_that_will_not_load_is_reported() -> None:
    """An unreadable setup suite must say so, not arm the client with nothing.

    Dropping PLAYTEST_CASE_REFS reads as "run every case" rather than "the
    setup suite was never armed", so a broken setup file turns into a run that
    silently exercises the wrong thing.
    """
    import suite_loader

    with tempfile.TemporaryDirectory(prefix="playtest-caserefs-") as td:
        root = Path(td)
        verify_path = root / "feat-restart.json"
        verify_path.write_text(
            json.dumps(
                {
                    "id": "feat-restart",
                    "provision": "managed",
                    "backend": "stock",
                    "fresh": True,
                    "server": {"GameWorld": "Navezgane"},
                    "cases": [
                        {
                            "id": "rejoin",
                            "kind": "live",
                            "ref": "catalog.feat-restart.rejoin",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        (root / "feat-restart-setup.json").write_text("{ truncated", encoding="utf-8")
        doc = suite_loader.load_suite_file(verify_path)

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            env = playtest_run.playtest_case_refs_env(
                {"PLAYTEST_CASE_REFS": "catalog.feat-restart.rejoin"},
                "feat-restart-setup",
                doc,
                verify_path,
            )

        assert "PLAYTEST_CASE_REFS" not in env, env
        assert "feat-restart-setup.json" in stderr.getvalue(), stderr.getvalue()
    print("PASS rejoin_setup_suite_failure_is_reported")


def test_start_server_does_not_flip_no_server() -> None:
    """No assignment to the ``no_server`` attribute anywhere in the module.

    A substring scan misses ``args.no_server=True`` (no space) and
    ``setattr(args, "no_server", True)``, both of which make the rejoin
    ``start_server`` a no-op.
    """
    src = PLAYTEST_RUN.read_text(encoding="utf-8")
    offenders: list[str] = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Attribute)
                    and target.attr == "no_server"
                ):
                    offenders.append(f"line {node.lineno}: assignment")
                elif (
                    isinstance(target, ast.Call)
                    and isinstance(target.func, ast.Name)
                    and target.func.id == "setattr"
                    and len(target.args) == 3
                    and isinstance(target.args[1], ast.Constant)
                    and target.args[1].value == "no_server"
                ):
                    offenders.append(f"line {node.lineno}: setattr")
    assert not offenders, (
        "setting no_server after sandbox up makes rejoin start_server a "
        f"no-op: {offenders}"
    )
    print("PASS start_server_does_not_flip_no_server")


def test_telnet_admin_pinned_to_loopback() -> None:
    src = PLAYTEST_RUN.read_text(encoding="utf-8")
    assert 'config["TelnetPassword"] = ""' in src
    assert 'config["TelnetRemoteAllowedIPs"]' not in src
    # Orchestrator-owned, so a suite must not be able to widen it. No suite
    # declares any of the three; the loader refuses them in any capitalisation
    # (test_suite_loader.py covers that half).
    for suite in sorted(SUITES_DIR.glob("*.json")):
        assert "TelnetRemoteAllowedIPs" not in suite.read_text(encoding="utf-8"), (
            f"{suite.name} declares TelnetRemoteAllowedIPs; the admin-plane reachability "
            "is the orchestrator's, not a suite's to widen"
        )
    # The report records the config `sb render-config` was actually given, so
    # the snapshot has to be taken after the forced keys above, not before: a
    # suite block plus defaults is not the server a re-run reproduces when the
    # admin plane is missing from the record.
    snapshot = src.find("args._applied_server_config = {")
    for key in ("TelnetEnabled", "TelnetPassword"):
        at = src.find(f'config["{key}"]')
        assert 0 <= at < snapshot, (
            f"{key} is forced after the applied-config snapshot, so the run "
            "report omits a key the server really ran with"
        )
    print("PASS telnet_admin_pinned_to_loopback")


def test_explicit_server_flag_beats_the_suite_document() -> None:
    """Whichever spoke last about the backend wins, in a fixed order.

    The suite document supplies the backend for an undecorated run; an
    explicit ``--server`` (any spelling) and PLAYTEST_BACKEND outrank it. The
    flag used to be detected by searching the argument list for the exact
    token ``--server``, so ``--server=zdtd`` read as "not given" and the
    stock suite document silently moved the run back to the stock dedicated.
    """
    rb = playtest_run.resolve_backend
    assert rb("zdtd", "stock", None) == "zdtd"
    assert rb("stock", "zdtd", None) == "stock"
    assert rb(None, "stock", "zdtd") == "zdtd"
    assert rb(None, "zdtd", None) == "zdtd"
    assert rb(None, None, None) == "stock"
    assert rb("", "stock", None) == "stock"
    print("PASS explicit_server_flag_beats_the_suite")


def test_server_backend_env_matches_documented_name() -> None:
    """--server reads the documented PLAYTEST_BACKEND, not an invented name.

    README/AGENTS.md document `PLAYTEST_BACKEND` as the env form of
    `--server`, and both resolve_backend and playtest_targets.resolve_target
    read it. A default read from a different variable makes the documented
    export a no-op, and a `PLAYTEST_BACKEND=zdtd` run silently drives the
    stock dedicated.
    """
    src = PLAYTEST_RUN.read_text(encoding="utf-8")
    undocumented = sorted(
        node.value
        for node in ast.walk(ast.parse(src))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value == "PLAYTEST_SERVER"
    )
    assert not undocumented, (
        "an undocumented env name still selects --server; the documented one is "
        f"PLAYTEST_BACKEND and the two spellings cannot both be honoured "
        f"({len(undocumented)} literal(s))"
    )
    assert 'os.environ.get("PLAYTEST_BACKEND")' in src, (
        "--server must resolve from PLAYTEST_BACKEND so the documented export "
        "reaches resolve_target as an explicit backend"
    )
    saved = os.environ.get("PLAYTEST_BACKEND")
    try:
        os.environ["PLAYTEST_BACKEND"] = "zdtd"
        plan = playtest_targets.resolve_target(workspace=Path(__file__).resolve().parent)
        assert plan.backend == "zdtd" and plan.start_server, (
            "PLAYTEST_BACKEND=zdtd must resolve to the zdtd managed backend"
        )
        assert playtest_run.resolve_backend(None, None, "zdtd") == "zdtd", (
            "main() must hand PLAYTEST_BACKEND to resolve_target as the backend"
        )
    finally:
        if saved is None:
            os.environ.pop("PLAYTEST_BACKEND", None)
        else:
            os.environ["PLAYTEST_BACKEND"] = saved
    print("PASS server_backend_env PLAYTEST_BACKEND is the --server env form")


def test_client_launch_args_preserve_window_contract() -> None:
    env = {
        "SB_SCREEN_ARGS": "-screen-fullscreen 0 -screen-width 2560 -screen-height 1440",
        "PLAYTEST_CLIENT_ARGS_JSON": '["-nosound", "-name=reference client"]',
    }
    args = playtest_run.client_launch_args(env)
    assert args == [
        "-screen-fullscreen",
        "0",
        "-screen-width",
        "2560",
        "-screen-height",
        "1440",
        "-nosound",
        "-name=reference client",
    ]
    assert playtest_run.client_launch_args({}) == []
    for value in ("{}", "[1]", '[""]', '["x\\u0000y"]', "not json"):
        try:
            playtest_run.client_launch_args({"PLAYTEST_CLIENT_ARGS_JSON": value})
        except ValueError:
            pass
        else:
            raise AssertionError("accepted invalid client arguments: " + value)



def test_fresh_client_uses_created_window_contract() -> None:
    source = ast.parse(Path(playtest_run.__file__).read_text())
    main_node = next(n for n in source.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    candidates = [
        n for n in ast.walk(main_node) if isinstance(n, ast.Try)
        and any(isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                and c.func.attr == "ensure_sandbox_client" for s in n.body for c in ast.walk(s))
    ]
    setup = min(candidates, key=lambda n: len(list(ast.walk(n))))
    scope = {"playtest_targets": playtest_targets, "target_plan": object(), "client_mods": [],
             "client_instance_env": {"SB_SCREEN_ARGS": "-screen-width 1280 -screen-height 720"}}
    declared = "-screen-fullscreen 0 -screen-width 2560 -screen-height 1440"
    with mock.patch.object(playtest_targets, "ensure_sandbox_client",
                           return_value={"SB_SCREEN_ARGS": declared}) as create:
        exec(compile(ast.Module(body=setup.body, type_ignores=[]), "<client-setup>", "exec"), scope)
    environment = scope["client_instance_env"]
    assert isinstance(environment, dict) and environment["SB_SCREEN_ARGS"] == declared
    create.assert_called_once_with(scope["target_plan"], wipe=True, mods=[])


def main() -> int:
    failures = 0
    for name, fn in (
        ("loadgen_events", test_loadgen_structured_events_and_expectations),
        ("loadgen_final_snapshot", test_loadgen_final_snapshot_streams_latest_state),
        (
            "loadgen_expectations_non_finite",
            test_loadgen_expectations_reject_non_finite_values,
        ),
        (
            "loadgen_oracle_extremes",
            test_loadgen_oracle_survives_extreme_and_boolean_values,
        ),
        ("loadgen_observer_wiring", test_loadgen_observer_wiring_is_generic),
        ("loadgen_stale_rebuild", test_loadgen_rebuilds_when_source_is_newer),
        ("fresh_zdtd_world", test_fresh_zdtd_world_moves_state_and_overlays_recoverably),
        ("prune_quarantine", test_prune_quarantine_keeps_newest_entries),
        (
            "prune_run_artifacts",
            test_prune_run_artifacts_keeps_newest_per_pattern,
        ),
        ("prune_run_artifacts_wiring", test_prune_run_artifacts_wired_into_main),
        (
            "prune_own_artifacts",
            test_prune_never_deletes_what_this_run_just_wrote,
        ),
        (
            "prune_own_quarantine_entry",
            test_prune_quarantine_keeps_the_entry_it_just_created,
        ),
        (
            "prune_run_artifacts_failure",
            test_prune_run_artifacts_warns_on_a_failed_delete,
        ),
        ("run_artifacts_owner_only", test_run_artifacts_are_written_owner_only),
        ("run_ended_marker_per_run", test_run_ended_marker_is_per_run),
        (
            "run_ended_marker_covers_terminal_paths",
            test_run_ended_marker_covers_every_terminal_path,
        ),
        (
            "loadgen_events_truncated_per_run",
            test_loadgen_events_truncated_before_this_run_reads_them,
        ),
        ("snapshot_previous_log", test_snapshot_previous_log_copies_before_truncate),
        ("fixture_gate_selection", test_suite_wants_host_fixtures_selection_table),
        ("mixed_visual_suites", test_mixed_visual_suites_are_look_plus_block),
        ("mixed_unrelated_suites", test_mixed_unrelated_suites_are_undeclared_comma_lists),
        ("suite_flag_given", test_suite_flag_given_reads_the_raw_argv),
        (
            "suite_file_id_without_explicit_suite",
            test_suite_file_id_applies_only_without_an_explicit_suite,
        ),
        ("one_concern_contract_docs", test_one_concern_contract_is_documented),
        ("fixture_gate_catalog_surface", test_fixture_gate_covers_every_barrier_emitting_suite),
        ("fixture_gate_alias_surface", test_fixture_gate_covers_every_expand_suites_alias),
        ("barrier_tables_pair", test_new_barrier_tables_fresh_pair_per_generation),
        ("stop_proc_sigkill_reap", test_stop_proc_reaps_after_sigkill_escalation),
        ("stop_proc_exited_child", test_stop_proc_exited_child_closes_log_handle),
        (
            "loadgen_peer_rebind_reap",
            test_loadgen_peer_rebind_reaps_exited_instance,
        ),
        ("reap_finished_helpers", test_reap_finished_helpers_drops_only_exited),
        ("main_finally_reap_helpers", test_main_finally_reaps_mute_helpers),
        (
            "managed_client_never_killed_by_pattern",
            test_managed_run_never_kills_a_client_by_pattern,
        ),
        ("wait_file_contains", test_wait_file_contains_incremental),
        ("clock_seam", test_run_time_reads_go_through_the_clock_seam),
        ("client_install_discovery", test_client_install_is_discovered_from_steam_libraries),
        ("client_install_refusal", test_no_client_install_is_a_refusal_not_a_guess),
        ("client_install_env_wins", test_game_env_wins_over_discovery),
        ("client_compat_follows_library", test_client_compat_follows_the_install_library),
        ("timeout_validation", test_positive_seconds_type_and_env_reader),
        ("tcp_port_range", test_tcp_port_type_range),
        ("slowest_cases_ms", test_slowest_cases_drops_unusable_ms),
        (
            "transcript_correlation",
            test_transcript_lines_carry_run_correlation,
        ),
        (
            "report_names_session_and_end_reason",
            test_run_report_names_its_session_and_end_reason,
        ),
        ("litenet_port_room", test_litenet_port_room_guard),
        ("telnet_port_range", test_telnet_port_range_guard),
        ("default_client_log", test_default_client_log_resolution),
        ("default_port_preflight", test_main_default_port_reaches_preflight_refusal),
        ("peer_client_game", test_peer_client_game_follows_its_instance),
        ("config_summary_redaction", test_config_summary_redacts_telnet_password),
        ("telnet_admin_parsing", test_telnet_admin_ai_and_player_parsing),
        (
            "telnet_mass_kill",
            test_telnet_mass_kill_collapses_round_trips,
        ),
        (
            "telnet_reply_name_redaction",
            test_telnet_replies_redact_player_names,
        ),
        (
            "telnet_broken_session",
            test_telnet_broken_session_degrades_to_empty_reply,
        ),
        (
            "telnet_recv_scrub",
            test_telnet_recv_scrubs_control_chars,
        ),
        (
            "spawn_trust_only_live_sessions",
            test_spawn_near_players_trusts_only_live_sessions,
        ),
        (
            "bot_barrier_convergence",
            test_bot_barriers_converge_instead_of_adding_a_bot,
        ),
        (
            "loadgen_barrier_reuse",
            test_loadgen_barrier_reuse_matches_role_and_liveness,
        ),
        (
            "repeat_lap_marks",
            test_repeat_lap_marks_do_not_accumulate_across_runs,
        ),
        (
            "repeat_lap_window",
            test_repeat_rejects_unusable_lap_mark_window,
        ),
        ("barrier_param_validation", test_safe_barrier_param_rejects_command_shapes),
        (
            "barrier_param_wiring",
            test_safe_barrier_param_gates_both_telnet_handlers,
        ),
        ("chat_echo_once", test_chat_echo_says_each_token_once),
        ("log_scrub", test_scrub_strips_control_chars_from_echoed_log_text),
        (
            "result_row_echo",
            test_result_echo_line_scrubs_parsed_rows,
        ),
        (
            "result_row_echo_wiring",
            test_result_row_echoes_all_routed_through_helper,
        ),
        (
            "progress_crumb",
            test_progress_crumb_only_quotes_harness_lines,
        ),
        ("telnet_password_resolution", test_resolve_telnet_password_paths),
        (
            "acquire_exclusive_lock_undo",
            test_acquire_exclusive_lock_undoes_published_claim_on_interrupt,
        ),
        (
            "acquire_exclusive_lock_refusal",
            test_acquire_exclusive_lock_refusal_leaves_foreign_record,
        ),
        (
            "acquire_exclusive_lock_mark_held",
            test_acquire_exclusive_lock_marks_held_inside_guarded_region,
        ),
        (
            "block_termination_signals",
            test_block_termination_signals_blocks_then_restores,
        ),
        (
            "termination_signal_family",
            test_termination_signal_family_covers_sigint,
        ),
        (
            "heartbeat_claim_lost_policy",
            test_heartbeat_claim_lost_policy,
        ),
        (
            "lock_lost_abort_wiring",
            test_lock_lost_abort_wired_into_poll_loops,
        ),
        ("fresh_client_window_contract", test_fresh_client_uses_created_window_contract),
        ("client_launch_args", test_client_launch_args_preserve_window_contract),
        ("client_mute_env_contract", test_client_mute_env_contract),
        ("client_mute_timeout", test_client_mute_timeout_is_validated),
        ("env_readers", test_env_readers_reject_junk_naming_the_variable),
        ("backend_env", test_backend_env_selects_the_server_under_test),
        (
            "apm_dump_fail_closed",
            test_write_zdtd_apm_dump_fails_closed_without_markers,
        ),
        (
            "rejoin_case_refs_use_armed_suite",
            test_playtest_case_refs_env_rejoin_uses_sibling_file,
        ),
        (
            "rejoin_setup_suite_failure_is_reported",
            test_rejoin_setup_suite_that_will_not_load_is_reported,
        ),
        (
            "start_server_does_not_flip_no_server",
            test_start_server_does_not_flip_no_server,
        ),
        (
            "telnet_admin_pinned_to_loopback",
            test_telnet_admin_pinned_to_loopback,
        ),
        (
            "explicit_server_flag_beats_the_suite",
            test_explicit_server_flag_beats_the_suite_document,
        ),
        (
            "server_backend_env",
            test_server_backend_env_matches_documented_name,
        ),
    ):
        try:
            fn()
        except AssertionError as ex:
            failures += 1
            print(f"FAIL {name}: {ex}", file=sys.stderr)
    if failures:
        print(f"RESULT FAIL ({failures})", file=sys.stderr)
        return 1
    print("RESULT PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
