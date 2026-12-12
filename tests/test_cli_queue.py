# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-robobs authors

"""End-to-end make-queue / process-queue tests (fake site, no bus)."""

import datetime as dt
import math

import pytest

from chimera_robobs.cli import robobs as cli
from chimera_robobs.scheduling import model
from chimera_robobs.scheduling.dates import jd_from_datetime

from .fakes import UT, FakeBus, RotatingSite

PROJECT_YAML = """\
project:
  pid: P01
  pi: "A. Investigator"
  abstract: "queue test project"
  url: "http://example.org/p01"
  priority: 1

observing_blocks:
  block1:
    id: 1
    pid: P01
    max_airmass: 5.0
    scheduling_algorithm: higher

scheduling:
  slot_len: 3600.0
"""

TARGETS_CSV = """\
RA,DEC,NAME
10:00:00,+00:00:00,T10
11:00:00,+00:00:00,T11
"""

BLOCK_YAML = """\
post_actions:
  - action: expose
    filter: R
    frames: 1
    exptime: 30
    image_type: OBJECT
    object_name: "{name}"
    filename: "{pid}-{name}"
"""


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "robobs.db")


def _run(db, *argv):
    return cli.main(["--database", db, *argv])


def _session(db):
    return model.open_database(db)()


@pytest.fixture
def populated(db, tmp_path):
    project = tmp_path / "p.yaml"
    project.write_text(PROJECT_YAML)
    targets = tmp_path / "t.csv"
    targets.write_text(TARGETS_CSV)
    block = tmp_path / "block.yaml"
    block.write_text(BLOCK_YAML)

    assert _run(db, "add-project", "-f", str(project)) == 0
    assert _run(db, "add-targets", "-f", str(targets)) == 0

    session = _session(db)
    lines = []
    for i, target in enumerate(session.query(model.Target), start=1):
        lines.append(f"P01 {i} {target.id} {block} 1\n")
    blocks = tmp_path / "blocks.list"
    blocks.write_text("".join(lines))
    assert _run(db, "add-observing-block", "-f", str(blocks)) == 0
    return db


@pytest.fixture
def fake_connect(monkeypatch):
    site = RotatingSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0, ut_now=UT)
    bus = FakeBus()
    monkeypatch.setattr(cli, "_connect", lambda args, location: (bus, site))
    return bus, site


def _window_args():
    jd_start = jd_from_datetime(UT)
    return [
        "--jd-start",
        str(jd_start),
        "--jd-end",
        str(jd_start + 2.0 / 24.0),
        "--lst-start",
        "9.0",
        "--lst-end",
        "13.0",
    ]


def test_make_queue_end_to_end(populated, fake_connect):
    db = populated
    bus, _ = fake_connect

    assert _run(db, "make-queue", "--pid", "P01", *_window_args()) == 0
    assert bus.shutdown_called

    session = _session(db)
    programs = session.query(model.Program).order_by(model.Program.slew_at).all()
    assert len(programs) == 2
    assert {p.pid for p in programs} == {"P01"}
    # the project's PI reaches the queue, and from there the PROG_PI header
    assert {p.pi for p in programs} == {"A. Investigator"}
    assert programs[0].name == "T10"  # culminates first
    assert programs[1].name == "T11"

    # blocks are marked as scheduled
    for block in session.query(model.ObsBlock):
        assert block.scheduled is True

    # re-running refuses to double-schedule
    assert _run(db, "make-queue", "--pid", "P01", *_window_args()) == 0
    session = _session(db)
    assert session.query(model.Program).count() == 2


def test_make_queue_lst_options_are_the_cut(populated, fake_connect):
    """--lst-start/--lst-end are the selection cut as given: not widened by
    the 2 h the computed night range gets, and the hour angles stay those of
    the night start (LST 10 h here), not of the cut."""
    db = populated
    jd_start = jd_from_datetime(UT)
    window = ["--jd-start", str(jd_start), "--jd-end", str(jd_start + 2.0 / 24.0)]
    cut = ["--lst-start", "9.5", "--lst-end", "10.5"]

    assert _run(db, "make-queue", "--pid", "P01", *window, *cut) == 0

    session = _session(db)
    assert [p.name for p in session.query(model.Program)] == ["T10"]  # T11 is RA 11 h
    t10 = session.query(model.Target).filter(model.Target.name == "T10").one()
    assert t10.target_ah == pytest.approx(0.0, abs=1e-6)


def test_make_queue_unknown_project(db, fake_connect):
    assert _run(db, "make-queue", "--pid", "NOPE") == 1


def test_process_queue_simulation(populated, fake_connect):
    db = populated
    assert _run(db, "make-queue", "--pid", "P01", *_window_args()) == 0
    assert _run(db, "process-queue", *_window_args()) == 0

    session = _session(db)
    entries = session.query(model.ObservingLog).all()
    starts = [e for e in entries if e.action == "Simulation: Acquisition Start"]
    ends = [e for e in entries if e.action == "Simulation: Acquisition End"]
    assert len(starts) == 2
    assert len(ends) == 2

    # the simulation bookkeeping is reset afterwards so the queue can be
    # executed for real
    for program in session.query(model.Program):
        assert program.finished is False


def test_every_subcommand_has_help():
    for command in (
        "add-project",
        "delete-project",
        "clean-project",
        "add-targets",
        "clean-targets",
        "add-observing-block",
        "clean-observing-blocks",
        "delete-observing-block",
        "make-queue",
        "clean-queue",
        "process-queue",
        "observing-log",
        "plot-log",
        "start",
        "stop",
        "wake",
        "monitor",
    ):
        with pytest.raises(SystemExit) as excinfo:
            cli.main([command, "--help"])
        assert excinfo.value.code == 0


def test_plot_log_simulation(populated, fake_connect, tmp_path):
    """plot-log resurrects the legacy altitude chart with the mysql-branch
    improvements (aborted dashed, moon annotations, -f output)."""
    db = populated
    assert _run(db, "make-queue", "--pid", "P01", *_window_args()) == 0
    assert _run(db, "process-queue", *_window_args()) == 0

    # add an aborted program: a start with no matching end
    session = _session(db)
    target = session.query(model.Target).first()
    session.add(
        model.ObservingLog(
            time=session.query(model.ObservingLog).first().time,
            target_id=target.id,
            name=target.name,
            priority=1,
            action="Simulation: Acquisition Start",
        )
    )
    session.commit()

    out = tmp_path / "plot.png"
    assert _run(db, "plot-log", "--simulation", "-f", str(out), *_window_args()) == 0
    assert out.exists() and out.stat().st_size > 0

    # without entries in the window the command fails cleanly
    empty = tmp_path / "empty.png"
    assert _run(db, "plot-log", "-f", str(empty), *_window_args()) == 1
    assert not empty.exists()


def test_pair_observing_log_marks_aborted(tmp_path):
    import datetime as dt

    from chimera_robobs.cli.robobs import _pair_observing_log

    factory = model.open_database(str(tmp_path / "robobs.db"))
    session = factory()
    target = model.Target(name="tgt", target_ra=10.0, target_dec=0.0)
    session.add(target)
    session.commit()

    t0 = dt.datetime(2026, 7, 6, 1, 0, 0)

    def entry(minutes, action):
        return model.ObservingLog(
            time=t0 + dt.timedelta(minutes=minutes),
            target_id=target.id,
            name=target.name,
            action=action,
        )

    entries = [
        entry(0, "ROBOBS: Program Started"),  # aborted (no end before next)
        entry(10, "ROBOBS: Program Started"),
        entry(20, "ROBOBS: Program End with status OK(None)"),
        entry(30, "ROBOBS: Program Started"),  # trailing aborted
    ]
    programs = _pair_observing_log(session, entries, "Program Started", "Program End")
    assert [p["aborted"] for p in programs] == [True, False, True]
    assert programs[0]["end"] == entries[1].time  # closed at the next start
    assert programs[2]["end"] == entries[3].time + dt.timedelta(minutes=1)


def test_add_targets_appends_and_never_touches_the_old_rows(db, tmp_path):
    """The target table is append-only: a reload adds a fresh set and leaves
    the ids the observing log already refers to exactly as they were."""
    targets = tmp_path / "t.csv"
    targets.write_text(TARGETS_CSV)

    assert _run(db, "add-targets", "-f", str(targets)) == 0
    session = _session(db)
    before = {
        t.id: (t.name, t.target_ra, t.target_dec) for t in session.query(model.Target)
    }
    assert len(before) == 2

    # the same project reloaded, with one coordinate edited
    targets.write_text(TARGETS_CSV.replace("11:00:00,+00:00:00", "11:30:00,+05:00:00"))
    assert _run(db, "add-targets", "-f", str(targets)) == 0

    session = _session(db)
    rows = {
        t.id: (t.name, t.target_ra, t.target_dec) for t in session.query(model.Target)
    }
    assert len(rows) == 4, "a reload appends rather than replacing"
    for old_id, old_values in before.items():
        assert rows[old_id] == old_values, "an existing target must not be rewritten"
    fresh = sorted(set(rows) - set(before))
    assert rows[fresh[1]][1] == pytest.approx(11.5)
    assert rows[fresh[1]][2] == pytest.approx(5.0)


def test_add_targets_keeps_same_named_targets_apart(db, tmp_path):
    """Names are not unique - two projects may each have a 'std' - so a name
    collision must never merge two targets."""
    first = tmp_path / "a.csv"
    first.write_text("RA,DEC,NAME\n10:00:00,+00:00:00,std\n")
    second = tmp_path / "b.csv"
    second.write_text("RA,DEC,NAME\n22:00:00,-30:00:00,std\n")

    assert _run(db, "add-targets", "-f", str(first)) == 0
    assert _run(db, "add-targets", "-f", str(second)) == 0

    session = _session(db)
    std = session.query(model.Target).filter(model.Target.name == "std").all()
    assert len(std) == 2
    assert sorted(round(t.target_ra, 3) for t in std) == [10.0, 22.0]


def test_pair_observing_log_recovers_a_legacy_orphaned_target(tmp_path):
    """Legacy databases carry log rows whose target was deleted by the old
    clean-targets reload; resolve them by name rather than dropping the
    whole pre-reload night. Delete this with the fallback itself."""
    import datetime as dt

    from chimera_robobs.cli.robobs import _pair_observing_log

    factory = model.open_database(str(tmp_path / "robobs.db"))
    session = factory()
    old = model.Target(name="tgt", target_ra=10.0, target_dec=0.0)
    session.add(old)
    session.commit()
    stale_id = old.id

    # what robobs_load_inputs.sh does: delete every target, add them back.
    # The id is explicit because sqlite would otherwise hand the fresh row
    # the rowid it just freed, which is exactly the case that never broke.
    session.delete(old)
    session.commit()
    session.add(
        model.Target(id=stale_id + 100, name="tgt", target_ra=10.0, target_dec=0.0)
    )
    session.commit()
    assert (
        session.query(model.Target).filter(model.Target.id == stale_id).first() is None
    )

    t0 = dt.datetime(2026, 7, 6, 1, 0, 0)
    entries = [
        model.ObservingLog(
            time=t0 + dt.timedelta(minutes=m),
            target_id=stale_id,
            name="tgt",
            action=action,
        )
        for m, action in (
            (0, "ROBOBS: Program Started"),
            (10, "ROBOBS: Program End with status OK(None)"),
        )
    ]
    programs = _pair_observing_log(session, entries, "Program Started", "Program End")
    assert len(programs) == 1
    assert programs[0]["name"] == "tgt"
    assert programs[0]["ra"] == 10.0


def test_pair_observing_log_drops_an_orphan_whose_name_is_ambiguous(tmp_path):
    """Target names are not unique across projects, so the by-name recovery of
    an orphaned entry must refuse to guess: drawing the entry at another
    target's altitude is worse than leaving it off the plot. Delete this with
    the fallback itself."""
    import datetime as dt

    from chimera_robobs.cli.robobs import _pair_observing_log

    factory = model.open_database(str(tmp_path / "robobs.db"))
    session = factory()
    old = model.Target(name="std", target_ra=10.0, target_dec=0.0)
    session.add(old)
    session.commit()
    stale_id = old.id
    session.delete(old)
    session.commit()

    # two projects, each with a target called "std" — the shape the fallback
    # cannot tell apart, at opposite sides of the sky
    session.add(
        model.Target(id=stale_id + 100, name="std", target_ra=10.0, target_dec=0.0)
    )
    session.add(
        model.Target(id=stale_id + 101, name="std", target_ra=200.0, target_dec=-40.0)
    )
    session.commit()

    t0 = dt.datetime(2026, 7, 6, 1, 0, 0)
    entries = [
        model.ObservingLog(
            time=t0 + dt.timedelta(minutes=m),
            target_id=stale_id,
            name="std",
            action=action,
        )
        for m, action in (
            (0, "ROBOBS: Program Started"),
            (10, "ROBOBS: Program End with status OK(None)"),
        )
    ]
    programs = _pair_observing_log(session, entries, "Program Started", "Program End")
    assert programs == []


def test_pid_config_overrides_stored_scheduling(populated, fake_connect, tmp_path):
    """--pid-config is a per-night override on top of the project's stored
    scheduling section."""
    db = populated
    override = tmp_path / "override.yaml"
    # the stored scheduling (slot_len 3600) schedules both targets; the
    # override caps the run at a single block
    override.write_text("max_sched_blocks: 1\n")

    assert (
        _run(
            db,
            "make-queue",
            "--pid",
            "P01",
            "--pid-config",
            str(override),
            *_window_args(),
        )
        == 0
    )
    session = _session(db)
    assert session.query(model.Program).count() == 1


def test_process_queue_never_mutates_the_live_database(populated, fake_connect):
    """The simulation must not touch the queue the observatory is serving.

    It walks the night by MARKING PROGRAMS OBSERVED and used to undo that
    with `for p in query(finished == True): p.finished = False` - which is
    not an undo: `finished` is also robobs' HANDOVER marker, so the loop
    un-handed every program already given to the chimera scheduler and made
    it re-offerable, and resurrected anything legitimately finished earlier
    in the night. Running on a snapshot removes the question entirely.
    """
    db = populated
    assert _run(db, "make-queue", "--pid", "P01", *_window_args()) == 0

    session = _session(db)
    # a program handed over to the chimera scheduler earlier tonight, and a
    # block already observed: both must survive the simulation untouched
    handed = session.query(model.Program).order_by(model.Program.slew_at).first()
    handed.finished = True
    handed.chimera_id = 4242
    block = session.query(model.ObsBlock).first()
    block.observed = True
    session.commit()
    handed_id = handed.id

    before = {
        p.id: (p.finished, p.chimera_id) for p in _session(db).query(model.Program)
    }

    assert _run(db, "process-queue", *_window_args()) == 0

    session = _session(db)
    after = {p.id: (p.finished, p.chimera_id) for p in session.query(model.Program)}
    assert after == before, "the simulation rewrote the live queue"
    assert after[handed_id] == (True, 4242), (
        "the handover marker was cleared - the program is now re-offerable"
    )
    assert session.query(model.ObsBlock).get(block.id).observed is True

    # ...while still producing the plan the plot is drawn from
    sim = [
        e
        for e in session.query(model.ObservingLog)
        if e.action.startswith("Simulation")
    ]
    assert sim, "no simulated night was recorded for plot-log --simulation"


def test_process_queue_ignores_a_queue_left_from_an_earlier_night(
    populated, fake_connect, tmp_path
):
    """A stale program must not drag the simulated clock into a dead night.

    The clock was widened to min(slew_at) over every unfinished program, so
    a queue left over from a previous night started the simulation there and
    the whole phantom night was walked before tonight was reached. On opd-40
    2026-07-30 a RUP147 program from 07-29 22:15 pulled it back ~24 h, EXOPL
    was consumed against that dead night and vanished from the plan - while
    the live scheduler offered it all night. The plan then disagreed with
    what the telescope actually did.
    """
    db = populated
    assert _run(db, "make-queue", "--pid", "P01", *_window_args()) == 0

    session = _session(db)
    tonight = min(p.slew_at for p in session.query(model.Program))
    # one leftover from a night a week ago, still unfinished
    stale = model.Program(
        name="last-week", pid="OLD", priority=1, slew_at=tonight - 7.0, finished=False
    )
    session.add(stale)
    session.commit()

    assert _run(db, "process-queue", *_window_args()) == 0

    session = _session(db)
    sim = [
        e
        for e in session.query(model.ObservingLog)
        if e.action.startswith("Simulation")
    ]
    assert sim, "the simulation produced nothing at all"
    earliest = min(e.time for e in sim)
    # everything simulated belongs to the requested window, not to the
    # week-old leftover's night
    from chimera_robobs.scheduling.dates import datetime_from_jd

    window_start = datetime_from_jd(jd_from_datetime(UT)).replace(tzinfo=None)
    assert earliest >= window_start - dt.timedelta(hours=6), (
        f"simulation reached back to {earliest}, before the window at {window_start}"
    )
