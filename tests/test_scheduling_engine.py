# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-robobs authors

import logging
import math

import pytest

from chimera_robobs.scheduling import model
from chimera_robobs.scheduling.engine import RobObsEngine

from .fakes import FakeSite

LOG = logging.getLogger("test-engine")


@pytest.fixture
def session_factory(tmp_path):
    return model.open_database(str(tmp_path / "robobs.db"))


def _add_program(session, pid, priority, slew_at, ra=10.0, dec=0.0, max_airmass=2.5):
    target = model.Target(name=f"tgt-{pid}-{priority}", target_ra=ra, target_dec=dec)
    session.add(target)
    session.commit()
    blockpar = model.BlockPar(bid=priority, pid=pid)
    blockpar.max_airmass = max_airmass
    blockpar.sched_algorithm = 0  # Higher
    session.add(blockpar)
    session.commit()
    block = model.ObsBlock(
        target_id=target.id, blockid=priority, pid=pid, block_par_id=blockpar.id
    )
    block.actions.append(model.Expose(frames=2, exptime=30.0, image_type="OBJECT"))
    session.add(block)
    session.commit()
    program = model.Program(
        target_id=target.id,
        name=target.name,
        priority=priority,
        slew_at=slew_at,
        pid=pid,
        obsblock_id=block.id,
        blockpar_id=blockpar.id,
    )
    session.add(program)
    session.commit()
    return program


def _engine(session_factory, ra_hours=10.0):
    # site with the target of ra_hours crossing the meridian "now"
    site = FakeSite(latitude=0.0, lst_rads=ra_hours * math.pi / 12.0)
    return RobObsEngine(session_factory, site, log=LOG), site


def test_priority_list(session_factory):
    session = session_factory()
    _add_program(session, "P01", 1, 61000.0)
    _add_program(session, "P02", 3, 61000.0)
    engine, _ = _engine(session_factory)
    assert engine.get_priority_list() == [1, 3]


def test_get_program_and_reschedule(session_factory):
    session = session_factory()
    program = _add_program(session, "P01", 1, slew_at=61000.0)

    engine, site = _engine(session_factory)
    now = site.mjd()

    chosen, length = engine.get_program(now, 1)
    assert chosen is not None
    assert chosen[0].id == program.id
    assert length == pytest.approx(60.0)  # 2 x 30 s exposures

    selected = engine.reschedule(now)
    assert selected is not None
    assert selected[0].id == program.id


def test_reschedule_empty_queue(session_factory):
    engine, site = _engine(session_factory)
    assert engine.reschedule(61000.0) is None


def test_check_conditions_airmass(session_factory):
    session = session_factory()
    _add_program(session, "P01", 1, slew_at=61000.0)
    engine, site = _engine(session_factory)  # target at zenith, airmass 1.0

    rows = (
        session.query(model.Program, model.BlockPar, model.ObsBlock, model.Target)
        .join(model.BlockPar, model.Program.blockpar_id == model.BlockPar.id)
        .join(model.ObsBlock, model.Program.obsblock_id == model.ObsBlock.id)
        .join(model.Target, model.Program.target_id == model.Target.id)
        .one()
    )

    assert engine.check_conditions(rows, 61000.0)
    # with a program length the end-of-block airmass is also checked
    assert engine.check_conditions(rows, 61000.0, program_length=60.0)

    # a max_airmass below 1 rejects even a target at the zenith (the legacy
    # code had a FIXME fall-through in the end-of-block branch)
    rows[1].max_airmass = 0.5
    session.commit()
    assert not engine.check_conditions(rows, 61000.0)


def test_check_conditions_moon_distance(session_factory):
    session = session_factory()
    _add_program(session, "P01", 1, slew_at=61000.0)
    engine, site = _engine(session_factory)
    site._moon = (10.5, 5.0)  # ~9 degrees from the target (above horizon)

    rows = (
        session.query(model.Program, model.BlockPar, model.ObsBlock, model.Target)
        .join(model.BlockPar, model.Program.blockpar_id == model.BlockPar.id)
        .join(model.ObsBlock, model.Program.obsblock_id == model.ObsBlock.id)
        .join(model.Target, model.Program.target_id == model.Target.id)
        .one()
    )

    rows[1].min_moon_distance = 30.0
    session.commit()
    assert not engine.check_conditions(rows, 61000.0)

    rows[1].min_moon_distance = 2.0
    session.commit()
    assert engine.check_conditions(rows, 61000.0)


def test_check_conditions_night_end(session_factory):
    session = session_factory()
    _add_program(session, "P01", 1, slew_at=61000.0)
    engine, site = _engine(session_factory)
    site._night_length = 0.001  # night ends (almost) right away

    rows = (
        session.query(model.Program, model.BlockPar, model.ObsBlock, model.Target)
        .join(model.BlockPar, model.Program.blockpar_id == model.BlockPar.id)
        .join(model.ObsBlock, model.Program.obsblock_id == model.ObsBlock.id)
        .join(model.Target, model.Program.target_id == model.Target.id)
        .one()
    )

    now = site.mjd()
    # a one-hour block does not fit before the end of the night
    assert not engine.check_conditions(rows, now, program_length=3600.0)


def test_check_conditions_seeing(session_factory):
    session = session_factory()
    _add_program(session, "P01", 1, slew_at=61000.0)
    site = FakeSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0)
    engine = RobObsEngine(session_factory, site, log=LOG, seeing=lambda: 5.0)

    rows = (
        session.query(model.Program, model.BlockPar, model.ObsBlock, model.Target)
        .join(model.BlockPar, model.Program.blockpar_id == model.BlockPar.id)
        .join(model.ObsBlock, model.Program.obsblock_id == model.ObsBlock.id)
        .join(model.Target, model.Program.target_id == model.Target.id)
        .one()
    )
    assert not engine.check_conditions(rows, 61000.0)  # max_seeing default is 2.0

    engine.seeing = lambda: 1.0
    assert engine.check_conditions(rows, 61000.0)


def test_earlier_observation_uses_earliest_feasible_candidate(session_factory):
    """Regression for the deep-refactor fix: when a Higher program's slew_at
    is in the future but conditions are already fine now, the engine moves
    slew_at to the *earliest* feasible time (the legacy loop kept the last
    candidate, nullifying the feature)."""
    session = session_factory()
    engine, site = _engine(session_factory)
    now = site.mjd()
    _add_program(session, "P01", 1, slew_at=now + 0.05)  # ~1.2 h in the future

    program, _ = engine.get_program(now, 1)
    assert program is not None
    # target is at the zenith the whole (fake) night: observable right away
    assert program[0].slew_at == pytest.approx(now)


def test_lower_priority_program_fills_wait_slot(session_factory):
    """A lower-priority program that fits inside the higher-priority
    program's wait time is selected instead."""
    session = session_factory()
    engine, site = _engine(session_factory)
    now = site.mjd()

    # high-priority program far in the future with a timed constraint so the
    # engine cannot move it earlier
    high = _add_program(session, "PHI", 1, slew_at=now + 0.2)
    blockpar = session.query(model.BlockPar).filter(model.BlockPar.pid == "PHI").one()
    blockpar.sched_algorithm = 2  # Timed: slew_at is a hard constraint
    session.add(model.TimedDB(pid="PHI", execute_at=now + 0.2))
    session.commit()

    # low-priority program observable right now
    low = _add_program(session, "PLO", 5, slew_at=0.0)

    selected = engine.reschedule(now)
    assert selected is not None
    assert selected[0].id == low.id
    assert selected[0].id != high.id


def test_moon_brightness_bounds_are_inclusive(session_factory):
    """Recovered 2018 fix (mysql branch): with the common min/max of exactly
    0/100, a new-moon (0%) or full-moon (100%) brightness must pass."""
    session = session_factory()
    _add_program(session, "P01", 1, slew_at=61000.0)
    site = FakeSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0)
    site._moon = (10.5, 5.0)  # moon above the horizon, far enough away
    site._moon_phase = 0.0  # new moon: brightness exactly 0.0
    engine = RobObsEngine(session_factory, site, log=LOG)

    rows = (
        session.query(model.Program, model.BlockPar, model.ObsBlock, model.Target)
        .join(model.BlockPar, model.Program.blockpar_id == model.BlockPar.id)
        .join(model.ObsBlock, model.Program.obsblock_id == model.ObsBlock.id)
        .join(model.Target, model.Program.target_id == model.Target.id)
        .one()
    )
    rows[1].min_moon_distance = 2.0
    session.commit()

    assert engine.check_conditions(rows, 61000.0)  # 0.0 is within [0, 100]

    site._moon_phase = 1.0  # full moon: brightness exactly 100.0
    assert engine.check_conditions(rows, 61000.0)


def test_get_program_prefers_stored_block_length(session_factory):
    """Recovered 2018 fix (bugfix/block_length): the length stored at ingest
    (with readout/focus overheads) wins over the bare exposure sum."""
    session = session_factory()
    _add_program(session, "P01", 1, slew_at=61000.0)
    block = session.query(model.ObsBlock).one()
    block.length = 84.0  # 2 x (30 s + 12 s readout)
    session.commit()

    engine, site = _engine(session_factory)
    _, length = engine.get_program(site.mjd(), 1)
    assert length == pytest.approx(84.0)


def test_check_conditions_rejects_daytime(session_factory):
    """Night-window guard: the sun being up (next dusk before next dawn)
    rejects regardless of airmass/moon — closes the daylight-execution gap
    the 2018 ab7ecd3 branch worked around by stopping robobs."""
    session = session_factory()
    _add_program(session, "P01", 1, slew_at=61000.0)

    rows = (
        session.query(model.Program, model.BlockPar, model.ObsBlock, model.Target)
        .join(model.BlockPar, model.Program.blockpar_id == model.BlockPar.id)
        .join(model.ObsBlock, model.Program.obsblock_id == model.ObsBlock.id)
        .join(model.Target, model.Program.target_id == model.Target.id)
        .one()
    )

    day_site = FakeSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0, daytime=True)
    engine = RobObsEngine(session_factory, day_site, log=LOG)
    assert not engine.check_conditions(rows, 61000.0)

    night_site = FakeSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0)
    engine = RobObsEngine(session_factory, night_site, log=LOG)
    assert engine.check_conditions(rows, 61000.0)


def test_night_guard_tolerates_dusk_boundary_jitter(session_factory):
    """Seen live: schedules start exactly at dusk and the MJD round trip
    loses microseconds, putting the evaluation 1 us before the dusk
    instant — that must still count as night."""
    import datetime as dt

    from chimera_robobs.scheduling.dates import mjd_from_datetime

    from .fakes import UT

    dusk = UT

    class BoundarySite(FakeSite):
        """Absolute twilight times: dusk at UT, dawn 10 h later."""

        def sunset_twilight_end(self, date=None):
            date = self._parse(date)
            return dusk if date < dusk else dusk + dt.timedelta(hours=24)

        def sunrise_twilight_begin(self, date=None):
            date = self._parse(date)
            dawn = dusk + dt.timedelta(hours=10)
            return dawn if date < dawn else dawn + dt.timedelta(hours=24)

    session = session_factory()
    _add_program(session, "P01", 1, slew_at=61000.0)
    rows = (
        session.query(model.Program, model.BlockPar, model.ObsBlock, model.Target)
        .join(model.BlockPar, model.Program.blockpar_id == model.BlockPar.id)
        .join(model.ObsBlock, model.Program.obsblock_id == model.ObsBlock.id)
        .join(model.Target, model.Program.target_id == model.Target.id)
        .one()
    )

    site = BoundarySite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0)
    engine = RobObsEngine(session_factory, site, log=LOG)

    just_before_dusk = mjd_from_datetime(dusk - dt.timedelta(microseconds=1))
    assert engine.check_conditions(rows, just_before_dusk)

    # a genuinely daytime instant (hours before dusk) still rejects
    afternoon = mjd_from_datetime(dusk - dt.timedelta(hours=4))
    assert not engine.check_conditions(rows, afternoon)


def test_hard_timed_program_is_not_delayed_by_long_alternate(session_factory):
    """A BOUND timed program (occultation) must not be scheduled behind an
    alternate that ends after its instant, even though the target would
    still be condition-observable then.  Slippable timed programs (focus)
    keep the old behavior (test above)."""
    session = session_factory()
    engine, site = _engine(session_factory)
    now = site.mjd()

    occ = _add_program(session, "OPOP", 1, slew_at=now + 0.05)
    blockpar = session.query(model.BlockPar).filter(model.BlockPar.pid == "OPOP").one()
    blockpar.sched_algorithm = 2
    occ_row = session.query(model.ObsBlock).filter(model.ObsBlock.pid == "OPOP").one()
    session.add(
        model.TimedDB(
            pid="OPOP",
            execute_at=now + 0.05,
            bound=True,
            target_id=occ.target_id,
            block_id=occ_row.id,
        )
    )
    session.commit()

    # low-priority alternate observable right now but LONGER than the wait
    long_block = _add_program(session, "PLO", 5, slew_at=0.0)
    block = session.query(model.ObsBlock).filter(model.ObsBlock.pid == "PLO").one()
    block.length = 0.1 * 86400.0  # 2.4 h >> 1.2 h wait
    session.commit()

    selected = engine.reschedule(now)
    assert selected is not None
    assert selected[0].id == occ.id
    assert selected[0].id != long_block.id


def test_hard_timed_program_still_backfilled_by_short_alternate(session_factory):
    """An alternate that FITS before the bound program's instant is still
    selected to fill the wait."""
    session = session_factory()
    engine, site = _engine(session_factory)
    now = site.mjd()

    occ = _add_program(session, "OPOP", 1, slew_at=now + 0.05)
    blockpar = session.query(model.BlockPar).filter(model.BlockPar.pid == "OPOP").one()
    blockpar.sched_algorithm = 2
    occ_row = session.query(model.ObsBlock).filter(model.ObsBlock.pid == "OPOP").one()
    session.add(
        model.TimedDB(
            pid="OPOP",
            execute_at=now + 0.05,
            bound=True,
            target_id=occ.target_id,
            block_id=occ_row.id,
        )
    )
    session.commit()

    short = _add_program(session, "PLO", 5, slew_at=0.0)  # 60 s block

    selected = engine.reschedule(now)
    assert selected is not None
    assert selected[0].id == short.id


def test_hard_timed_deadline_survives_reference_replacement(session_factory):
    """The occultation's instant must keep protecting the slot after a
    fitting alternate replaces it as the comparison baseline.  Seen in
    simulation: FOCUS (fits) replaced the occultation as reference, then a
    3.4 h block cut in front of FOCUS via the observable-later branch and
    the occultation was acquired 33 min late."""
    session = session_factory()
    engine, site = _engine(session_factory)
    now = site.mjd()

    occ = _add_program(session, "OPOP", 1, slew_at=now + 0.1)  # 2.4 h away
    blockpar = session.query(model.BlockPar).filter(model.BlockPar.pid == "OPOP").one()
    blockpar.sched_algorithm = 2
    occ_block = session.query(model.ObsBlock).filter(model.ObsBlock.pid == "OPOP").one()
    session.add(
        model.TimedDB(
            pid="OPOP",
            execute_at=now + 0.1,
            bound=True,
            target_id=occ.target_id,
            block_id=occ_block.id,
        )
    )
    session.commit()

    # slippable timed FOCUS that fits before the occultation (60 s block,
    # slew in ~15 min): replaces the occultation as reference
    focus = _add_program(session, "FOCUS", 2, slew_at=now + 0.01)
    blockpar = session.query(model.BlockPar).filter(model.BlockPar.pid == "FOCUS").one()
    blockpar.sched_algorithm = 2
    session.add(model.TimedDB(pid="FOCUS", execute_at=now + 0.01))
    session.commit()

    # long low-priority block: ends past the occultation instant, and FOCUS
    # (the current reference by then) is happily observable later
    long_block = _add_program(session, "PLO", 5, slew_at=0.0)
    block = session.query(model.ObsBlock).filter(model.ObsBlock.pid == "PLO").one()
    block.length = 0.2 * 86400.0  # 4.8 h
    session.commit()

    selected = engine.reschedule(now)
    assert selected is not None
    assert selected[0].id == focus.id  # back-fill, not the 4.8 h block
    assert selected[0].id != long_block.id


def _add_timed(session, pid, priority, slew_at, *, bound=False):
    """A TIMED (algorithm 2) program, bound (immovable) or slippable.

    Anything with no timed constraint is pulled forward to ``now`` by
    ``get_program()``, so only TIMED programs can hold a future ``slew_at``
    and leave a wait for alternates to compete over.
    """
    program = _add_program(session, pid, priority, slew_at=slew_at)
    blockpar = session.query(model.BlockPar).filter(model.BlockPar.pid == pid).one()
    blockpar.sched_algorithm = 2
    entry = model.TimedDB(pid=pid, execute_at=slew_at)
    if bound:
        block = session.query(model.ObsBlock).filter(model.ObsBlock.pid == pid).one()
        entry.bound = True
        entry.target_id = program.target_id
        entry.block_id = block.id
    session.add(entry)
    session.commit()
    return program


def test_hard_timed_deadline_armed_when_promoted_from_the_alternates(session_factory):
    """The occultation need not be the priority-0 reference to protect its
    instant, and the protection must survive a back-fill in front of it.

    opd-40, night of 2026-07-30 simulated against the production database:
    CAL's morning flats were the priority-1 reference (slippable, so no
    deadline was armed), OPOP was promoted over them as a fitting alternate
    WITHOUT arming its instant, BAPT then back-filled in front of OPOP —
    leaving a slippable program as the baseline — and BRUCH's 3.4 h block
    took the observable-later branch against a vacuously-true
    ``ends_before_deadline``.  The occultation was acquired 02:10 UT
    against a 01:34:51 bound instant: 36 min late, 23 min after the event
    was over.

    The back-fill chain is what makes this bite; with OPOP alone as the
    selection the long block is already refused, because that branch will
    not displace a hard-timed program.
    """
    session = session_factory()
    engine, site = _engine(session_factory)
    now = site.mjd()

    # priority-1 reference, slippable, far enough away to leave a long wait
    _add_timed(session, "CAL", 1, now + 0.4)  # 9.6 h away

    # the occultation: only ever a promoted alternate here, never reference
    occ = _add_timed(session, "OPOP", 2, now + 0.1, bound=True)  # 2.4 h away

    # the back-fill: 60 s block ~30 min out, fits comfortably before the
    # occultation and replaces it as the comparison baseline
    backfill = _add_timed(session, "BAPT", 3, now + 0.02)

    # the 3.4 h block: observable right now, ends well past the occultation
    long_block = _add_program(session, "PLO", 5, slew_at=0.0)
    block = session.query(model.ObsBlock).filter(model.ObsBlock.pid == "PLO").one()
    block.length = 0.2 * 86400.0  # 4.8 h
    session.commit()

    selected = engine.reschedule(now)
    assert selected is not None
    assert selected[0].id != long_block.id  # would swallow the occultation
    assert selected[0].id == backfill.id  # back-fill in front is still fine
    # and what was selected does end before the occultation's instant
    assert selected[0].slew_at + 60.0 / 86400.0 <= occ.slew_at


def test_trivially_earlier_alternate_does_not_delay_a_higher_priority_program(
    session_factory,
):
    """The observable-later branch must not trade a big delay for a small
    gain: a marginally earlier start does not justify displacing a much
    higher-priority program by far longer."""
    session = session_factory()
    engine, site = _engine(session_factory)
    now = site.mjd()

    # reference far off, so both alternates have a real wait to compete over
    _add_timed(session, "P01", 1, now + 0.4)

    # the ranked program: short block, starts in 24 min
    ranked = _add_timed(session, "TOP", 3, now + 24 * 60 / 86400.0)
    session.query(model.ObsBlock).filter(
        model.ObsBlock.pid == "TOP"
    ).one().length = 125.0
    # the filler: 52 s earlier, but a 28 min block that pushes TOP well back
    filler = _add_timed(session, "FILL", 90, now + (24 * 60 - 52) / 86400.0)
    session.query(model.ObsBlock).filter(
        model.ObsBlock.pid == "FILL"
    ).one().length = 1680.0
    session.commit()

    selected = engine.reschedule(now)

    assert selected is not None
    assert selected[0].id == ranked.id, (
        "a 28 min filler displaced a higher-priority program to start 52 s sooner"
    )
    assert selected[0].id != filler.id


def _set_scheduling(session, pid, **keys):
    """Write a project's scheduling config the way add-project does."""
    import json

    project = session.query(model.Project).filter(model.Project.pid == pid).first()
    if project is None:
        project = model.Project(pid=pid, pi="t", abstract="t", url="t", priority=1)
        session.add(project)
    project.scheduling = json.dumps(keys)
    session.commit()


def test_night_boundary_defaults_to_the_site_night(session_factory):
    """No key, and an unknown value, both fall back to the night bracket."""
    session = session_factory()
    _add_program(session, "P01", 1, slew_at=61000.0)
    engine, site = _engine(session_factory)

    assert engine._night_boundary("P01") == "night"
    _set_scheduling(session, "P01", night_boundary="midnight")
    engine._boundary_cache.clear()
    assert engine._night_boundary("P01") == "night"


def test_night_boundary_twilight_widens_the_observable_night(session_factory):
    """In the band between the two brackets, a twilight-bracket project is
    observable and a default one is not."""
    import datetime as dt

    class BandSite(FakeSite):
        """Next-event semantics inside the twilight bracket only: its dawn
        comes first, the night bracket's dusk is still ahead."""

        def sunset_twilight_end(self, date=None):  # -18 dusk, still ahead
            return self._parse(date) + dt.timedelta(hours=1)

        def sunrise_twilight_begin(self, date=None):  # -18 dawn, after it
            return self._parse(date) + dt.timedelta(hours=13)

        def sunset_twilight_begin(
            self, date=None
        ):  # -12 dusk: passed, next is tomorrow
            return self._parse(date) + dt.timedelta(hours=24)

        def sunrise_twilight_end(self, date=None):  # -12 dawn: comes first
            return self._parse(date) + dt.timedelta(hours=12)

    session = session_factory()
    _add_program(session, "PWIDE", 1, slew_at=61000.0)
    _add_program(session, "PNARROW", 2, slew_at=61000.0)
    _set_scheduling(session, "PWIDE", night_boundary="twilight")
    _set_scheduling(session, "PNARROW")

    site = BandSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0)
    engine = RobObsEngine(session_factory, site, log=LOG)

    def rows(pid):
        return (
            session.query(model.Program, model.BlockPar, model.ObsBlock, model.Target)
            .join(model.BlockPar, model.Program.blockpar_id == model.BlockPar.id)
            .join(model.ObsBlock, model.Program.obsblock_id == model.ObsBlock.id)
            .join(model.Target, model.Program.target_id == model.Target.id)
            .filter(model.Program.pid == pid)
            .one()
        )

    assert not engine.check_conditions(rows("PNARROW"), 61000.0)
    assert engine.check_conditions(rows("PWIDE"), 61000.0)


def test_night_boundary_never_waives_the_other_checks(session_factory):
    """It moves the night, it does not excuse the block."""
    session = session_factory()
    _add_program(session, "PWIDE", 1, slew_at=61000.0, max_airmass=0.5)
    _set_scheduling(session, "PWIDE", night_boundary="twilight")

    site = FakeSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0, daytime=True)
    engine = RobObsEngine(session_factory, site, log=LOG)
    rows = (
        session.query(model.Program, model.BlockPar, model.ObsBlock, model.Target)
        .join(model.BlockPar, model.Program.blockpar_id == model.BlockPar.id)
        .join(model.ObsBlock, model.Program.obsblock_id == model.ObsBlock.id)
        .join(model.Target, model.Program.target_id == model.Target.id)
        .one()
    )
    assert not engine.check_conditions(rows, 61000.0)


class _DuskSite(FakeSite):
    """Absolute times around ``now`` (UT): the night's dusk, its dawn 10 h
    later, and the sunset before it."""

    def __init__(self, dusk, sunset, **kwargs):
        super().__init__(latitude=0.0, lst_rads=10.0 * math.pi / 12.0, **kwargs)
        self._dusk = dusk
        self._sunset = sunset

    @staticmethod
    def _next(event, date):
        import datetime as dt

        return event if date < event else event + dt.timedelta(hours=24)

    def sunset_twilight_end(self, date=None):
        return self._next(self._dusk, self._parse(date))

    def sunrise_twilight_begin(self, date=None):
        import datetime as dt

        return self._next(self._dusk + dt.timedelta(hours=10), self._parse(date))

    def sunset(self, date=None):
        return self._next(self._sunset, self._parse(date))


def _evening(session_factory, sunset_h, dusk_h=1 / 3):
    """An overdue priority-8 program and a priority-10 one slotted at dusk,
    ``dusk_h`` hours from now; the sunset ``sunset_h`` hours from now."""
    import datetime as dt

    from chimera_robobs.scheduling.dates import mjd_from_datetime

    from .fakes import UT

    site = _DuskSite(UT + dt.timedelta(hours=dusk_h), UT + dt.timedelta(hours=sunset_h))
    now = site.mjd()
    dusk = mjd_from_datetime(UT + dt.timedelta(hours=dusk_h))
    session = session_factory()
    _add_program(session, "SPLUS", 8, slew_at=now - 0.01)
    _add_program(session, "PRIO2", 10, slew_at=dusk)
    engine = RobObsEngine(session_factory, site, log=LOG)
    return engine, now, dusk


def test_a_program_due_in_the_evening_waits_for_its_night(session_factory):
    """After sunset, before dusk: the overdue priority-8 program is judged at
    dusk and waits for it, instead of being skipped as daytime for the
    priority-10 one (SPLUS-s30s33 and SPLUS-s36s08, replay of 2026-12-14)."""
    engine, now, dusk = _evening(session_factory, sunset_h=-1.0)
    chosen = engine.reschedule(now)
    assert chosen is not None and chosen[0].priority == 8
    assert chosen[0].slew_at == pytest.approx(dusk - 59 / 86400.0, abs=1e-6)


def test_a_program_due_before_sunset_is_not_moved(session_factory):
    """Before sunset (in the morning too) nothing waits for the night."""
    engine, now, _ = _evening(session_factory, sunset_h=2.0, dusk_h=3.5)
    chosen = engine.reschedule(now)
    assert chosen is not None and chosen[0].priority == 10


def test_a_hard_timed_program_keeps_its_instant(session_factory):
    import datetime as dt

    from .fakes import UT

    site = _DuskSite(UT + dt.timedelta(minutes=20), UT - dt.timedelta(hours=1))
    now = site.mjd()
    session = session_factory()
    _add_timed(session, "OPOP", 1, slew_at=now - 0.001, bound=True)
    engine = RobObsEngine(session_factory, site, log=LOG)
    row = (
        session.query(model.Program, model.BlockPar, model.ObsBlock, model.Target)
        .join(model.BlockPar, model.Program.blockpar_id == model.BlockPar.id)
        .join(model.ObsBlock, model.Program.obsblock_id == model.ObsBlock.id)
        .join(model.Target, model.Program.target_id == model.Target.id)
        .one()
    )
    engine._wait_for_night(row, now)
    assert row[0].slew_at == pytest.approx(now - 0.001, abs=1e-6)


def test_a_twilight_calibration_keeps_its_twilight(session_factory):
    """A sky flat due after sunset runs in the twilight, not at dusk."""
    import datetime as dt

    from .fakes import UT

    site = _DuskSite(UT + dt.timedelta(minutes=60), UT - dt.timedelta(minutes=30))
    now = site.mjd()
    session = session_factory()
    _add_program(session, "CAL", 1, slew_at=now - 0.001)
    session.query(model.BlockPar).one().sched_algorithm = 5  # SkyFlat
    session.commit()
    engine = RobObsEngine(session_factory, site, log=LOG)
    row = (
        session.query(model.Program, model.BlockPar, model.ObsBlock, model.Target)
        .join(model.BlockPar, model.Program.blockpar_id == model.BlockPar.id)
        .join(model.ObsBlock, model.Program.obsblock_id == model.ObsBlock.id)
        .join(model.Target, model.Program.target_id == model.Target.id)
        .one()
    )
    engine._wait_for_night(row, now)
    assert row[0].slew_at == pytest.approx(now - 0.001, abs=1e-6)
