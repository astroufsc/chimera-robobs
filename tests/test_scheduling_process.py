# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-robobs authors

"""Slot-allocation (process()) tests for the scheduling algorithms."""

import datetime as dt
import json
import math

import pytest

from chimera_robobs.scheduling import model
from chimera_robobs.scheduling.algorithms import build_algorithms
from chimera_robobs.scheduling.dates import MJD_JD_OFFSET, jd_from_datetime

from .fakes import UT, FakeSite, RotatingSite

#: night start such that a target at RA 10 h is on the meridian at sunset
NIGHT_START_LST_HOURS = 10.0


@pytest.fixture
def session_factory(tmp_path):
    return model.open_database(str(tmp_path / "robobs.db"))


@pytest.fixture
def site():
    return RotatingSite(
        latitude=0.0, lst_rads=NIGHT_START_LST_HOURS * math.pi / 12.0, ut_now=UT
    )


@pytest.fixture
def algorithms(session_factory, site):
    return build_algorithms(session_factory, site)


def _add_block(
    session,
    ra_hours,
    blockid,
    pid="P01",
    sched_algorithm=0,
    max_airmass=5.0,
    exptime=30.0,
    observed_days_ago=None,
):
    target = model.Target(name=f"tgt{blockid}", target_ra=ra_hours, target_dec=0.0)
    session.add(target)
    session.commit()
    blockpar = model.BlockPar(bid=blockid, pid=pid)
    blockpar.max_airmass = max_airmass
    blockpar.sched_algorithm = sched_algorithm
    session.add(blockpar)
    session.commit()
    block = model.ObsBlock(
        target_id=target.id, blockid=blockid, pid=pid, block_par_id=blockpar.id
    )
    block.actions.append(model.Expose(frames=1, exptime=exptime))
    if observed_days_ago is not None:
        block.observed = True
        block.last_observation = UT.replace(tzinfo=None) - dt.timedelta(
            days=observed_days_ago
        )
    session.add(block)
    session.commit()
    return block


def _query(session, pid="P01"):
    from sqlalchemy import desc

    return (
        session.query(model.ObsBlock, model.BlockPar, model.Target)
        .join(model.BlockPar, model.ObsBlock.block_par_id == model.BlockPar.id)
        .join(model.Target, model.ObsBlock.target_id == model.Target.id)
        .filter(model.ObsBlock.pid == pid)
        .order_by(desc(model.Target.target_ah))
    )


NIGHT_HOURS = 2.0


def _window():
    jd_start = jd_from_datetime(UT)
    return jd_start, jd_start + NIGHT_HOURS / 24.0


def test_higher_allocates_highest_and_removes_selected(
    session_factory, algorithms, site
):
    session = session_factory()
    # RA 10 h culminates at night start; RA 11 h one hour later
    _add_block(session, ra_hours=10.0, blockid=1)
    _add_block(session, ra_hours=11.0, blockid=2)

    obs_start, obs_end = _window()
    slots = algorithms[0].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={"slot_len": 3600.0},
    )

    # first slot: RA 10 h is at the zenith; second slot: it was removed from
    # the candidate pool, so RA 11 h (now culminating) is chosen
    scheduled = [b for b in slots["blockid"] if b > 0]
    assert scheduled == [1, 2]


def test_a_slot_whose_block_runs_past_the_night_end_is_dropped(
    session_factory, algorithms, site
):
    """Slots are laid on a fixed cadence and only their START was bounded by
    the observing window, so a slot_len longer than the block put a block
    that ends after dawn on the queue. It could never run: check_conditions
    rejected it on every poll for the rest of the night ('Block finish @
    08:22:03. Night end is @ 08:18:54!'), the project's queue never
    emptied, and a process-queue preview of a fully booked night reported
    0.00 h of open shutter (opd-40 2026-07-27, EXOPL 19/19)."""
    session = session_factory()
    for blockid, ra_hours in ((1, 10.0), (2, 11.0)):
        block = _add_block(session, ra_hours=ra_hours, blockid=blockid)
        block.length = 1.5 * 3600.0  # longer than the slot cadence
    session.commit()

    obs_start, obs_end = _window()  # 2 h, so two 1 h slots
    slots = algorithms[0].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={"slot_len": 3600.0},
    )

    # the second slot starts 1 h in: its 1.5 h block would end 30 min after
    # the night does
    scheduled = [b for b in slots["blockid"] if b > 0]
    assert scheduled == [1]


def test_timesequence_keeps_selected_target(session_factory, algorithms, site):
    session = session_factory()
    _add_block(session, ra_hours=10.5, blockid=1, sched_algorithm=4)
    _add_block(session, ra_hours=18.0, blockid=2, sched_algorithm=4)

    obs_start, obs_end = _window()
    slots = algorithms[4].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={"slot_len": 3600.0},
    )

    # the same (higher) target is selected in every slot: a time sequence
    scheduled = [b for b in slots["blockid"] if b > 0]
    assert len(scheduled) >= 2 and set(scheduled) == {1}


def test_higher_max_sched_blocks(session_factory, algorithms, site):
    session = session_factory()
    _add_block(session, ra_hours=10.0, blockid=1)
    _add_block(session, ra_hours=11.0, blockid=2)

    obs_start, obs_end = _window()
    slots = algorithms[0].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={"slot_len": 3600.0, "max_sched_blocks": 1},
    )
    assert list(slots["blockid"]).count(1) + list(slots["blockid"]).count(2) == 1


def test_higher_moon_distance_veto(session_factory, site):
    factory = session_factory
    session = factory()
    _add_block(session, ra_hours=10.0, blockid=1)
    blockpar = session.query(model.BlockPar).one()
    blockpar.min_moon_distance = 60.0  # moon fake sits at RA 12 h (~30 deg)
    session.commit()

    algorithms = build_algorithms(factory, site)
    obs_start, obs_end = _window()
    slots = algorithms[0].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={"slot_len": 3600.0},
    )
    assert set(slots["blockid"]) == {-1}


def test_higher_airmass_veto(session_factory, site):
    factory = session_factory
    session = factory()
    # RA 22 h is ~30 deg below the horizon at LST 10 h
    _add_block(session, ra_hours=22.0, blockid=1, max_airmass=1.5)

    algorithms = build_algorithms(factory, site)
    obs_start, obs_end = _window()
    slots = algorithms[0].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={"slot_len": 3600.0},
    )
    assert set(slots["blockid"]) == {-1}


def test_recurrent_process_filters_by_recurrence(session_factory, site):
    factory = session_factory
    session = factory()
    _add_block(session, ra_hours=10.0, blockid=1, sched_algorithm=3)  # never
    _add_block(
        session, ra_hours=10.5, blockid=2, sched_algorithm=3, observed_days_ago=2
    )  # too recent
    _add_block(
        session, ra_hours=11.0, blockid=3, sched_algorithm=3, observed_days_ago=30
    )  # old enough
    # observed but with no last_observation date (simulation leftover):
    # must stay eligible (recovered 2018 fix, mysql branch)
    simulated = _add_block(session, ra_hours=11.5, blockid=4, sched_algorithm=3)
    simulated.observed = True
    session.commit()

    algorithms = build_algorithms(factory, site)
    obs_start, obs_end = _window()
    slots = algorithms[3].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={"recurrence": 7, "pid": "P01", "slot_len": 3600.0},
        today=UT,
    )

    scheduled = {b for b in slots["blockid"] if b > 0}
    assert 2 not in scheduled  # observed 2 days ago, recurrence is 7
    assert scheduled == {1, 3, 4}


def test_recurrent_process_with_every_block_too_recent(session_factory, site):
    """Recurrent filtering out every block leaves an empty plan, not an
    IndexError in Higher.process (legacy crashed the same way)."""
    session = session_factory()
    _add_block(
        session, ra_hours=10.0, blockid=1, sched_algorithm=3, observed_days_ago=2
    )

    algorithms = build_algorithms(session_factory, site)
    obs_start, obs_end = _window()
    slots = algorithms[3].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={"recurrence": 7, "pid": "P01", "slot_len": 3600.0},
        today=UT,
    )

    assert len(slots) == 0


def test_recurrent_process_requires_recurrence(session_factory, algorithms):
    from chimera_robobs.scheduling.algorithms.base import RecurrentError

    with pytest.raises(RecurrentError):
        algorithms[3].process(obs_start=0.0, obs_end=1.0, query=None, config={})


def test_timed_process_stores_execute_times(session_factory, site):
    factory = session_factory
    session = factory()
    _add_block(session, ra_hours=10.0, blockid=1, sched_algorithm=2)

    algorithms = build_algorithms(factory, site)
    obs_start, obs_end = _window()
    algorithms[2].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={"times": [1.0], "pid": "P01", "slot_len": 3600.0},
    )

    session = factory()
    timed = session.query(model.TimedDB).one()
    assert timed.pid == "P01"
    assert timed.execute_at == pytest.approx(obs_start - MJD_JD_OFFSET + 1.0 / 24.0)


def test_timed_next_overrides_slew_at(session_factory, site):
    factory = session_factory
    session = factory()
    block = _add_block(session, ra_hours=10.0, blockid=1, sched_algorithm=2)
    target = session.query(model.Target).one()
    blockpar = session.query(model.BlockPar).one()
    program = model.Program(
        target_id=target.id,
        name=target.name,
        priority=1,
        slew_at=61000.0,
        pid="P01",
        obsblock_id=block.id,
        blockpar_id=blockpar.id,
    )
    session.add(program)
    session.add(model.TimedDB(pid="P01", execute_at=61000.25))
    session.commit()

    algorithms = build_algorithms(factory, site)
    chosen = algorithms[2].next(61000.0, [(program, blockpar, block, target)])
    assert chosen is not None
    # the override must land on the CALLER's row, not only in the database
    # (a merged copy left the caller holding the stale slot time)
    assert chosen[0].slew_at == pytest.approx(61000.25)

    # observed() marks the timed request as done
    algorithms[2].observed(61000.25, (program, blockpar, block, target), soft=True)
    session = factory()
    assert session.query(model.TimedDB).one().finished is True

    # with all requests finished there is nothing left to do
    assert algorithms[2].next(61000.3, [(program, blockpar, block, target)]) is None


def test_extinction_monitor_process_allocates_airmass_ladder(session_factory, site):
    factory = session_factory
    session = factory()
    # target past culmination at night start: airmass increases monotonically
    _add_block(session, ra_hours=9.0, blockid=1, sched_algorithm=1, max_airmass=2.5)

    algorithms = build_algorithms(factory, site)
    jd_start = jd_from_datetime(UT)
    slots = algorithms[1].process(
        obs_start=jd_start,
        obs_end=jd_start + 6.0 / 24.0,
        query=_query(session),
        config={"n_stars": 1, "n_airmass": 2, "slot_len": 300.0},
    )

    assert len(slots) == 2  # one star at two different airmasses
    assert set(slots["blockid"]) == {1}
    assert slots["start"][0] != slots["start"][1]


def test_extinction_monitor_next_skips_covered_levels(session_factory, site):
    factory = session_factory
    session = factory()
    # slightly past the meridian: exactly at the zenith the target sits
    # above the algorithm's max-altitude cut (the legacy 0.999*ra quirk)
    block = _add_block(session, ra_hours=9.8, blockid=1, sched_algorithm=1)
    target = session.query(model.Target).one()
    blockpar = session.query(model.BlockPar).one()
    blockpar.max_airmass = 2.5
    program = model.Program(
        target_id=target.id,
        name=target.name,
        priority=1,
        slew_at=0.0,  # in the past
        pid="P01",
        obsblock_id=block.id,
        blockpar_id=blockpar.id,
    )
    session.add(program)
    session.commit()

    algorithms = build_algorithms(factory, site)
    extmoni = algorithms[1]
    now_mjd = site.mjd()

    # not in the bookkeeping table yet: skipped
    assert extmoni.next(now_mjd, [(program, blockpar, block, target)]) is None

    extmoni.add((block, blockpar, target))
    chosen = extmoni.next(now_mjd, [(program, blockpar, block, target)])
    assert chosen is not None

    # observing it covers the current altitude level...
    extmoni.observed(now_mjd, (program, blockpar, block, target), soft=True)
    session = factory()
    info = session.query(model.ExtMoniDB).one()
    assert len(info.observed_am) == 1

    # ...so the same altitude is not selected again
    assert extmoni.next(now_mjd, [(program, blockpar, block, target)]) is None


def test_past_meridian_only_selects_setting_targets(session_factory, site):
    """Recovered mysql-branch feature: with past_meridian_only the west
    (setting) target is chosen even though the east one is higher."""
    factory = session_factory
    session = factory()
    # at night start LST is 10 h: RA 9 h is 1 h past the meridian (setting),
    # RA 10.2 h is still east of it (and higher in the sky)
    _add_block(session, ra_hours=9.0, blockid=1)
    _add_block(session, ra_hours=10.2, blockid=2)

    algorithms = build_algorithms(factory, site)
    obs_start = jd_from_datetime(UT)
    obs_end = obs_start + 0.5 / 24.0  # single slot

    slots = algorithms[0].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={"slot_len": 1800.0, "past_meridian_only": True},
    )
    scheduled = [b for b in slots["blockid"] if b > 0]
    assert scheduled and scheduled[0] == 1  # the setting target wins

    # without the flag, the higher (east) target wins the first slot
    slots = algorithms[0].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={"slot_len": 1800.0},
    )
    scheduled = [b for b in slots["blockid"] if b > 0]
    assert scheduled and scheduled[0] == 2


def test_past_meridian_only_handles_ra_wrap(session_factory):
    """The legacy ``lst > ra`` comparison misclassified targets near RA 0;
    the hour-angle test must not."""
    factory = session_factory
    session = factory()
    # LST 23.9 h: RA 23.5 h crossed the meridian 0.4 h ago (eligible);
    # RA 0.1 h is 0.2 h EAST of the meridian (legacy lst>ra wrongly
    # classified it as past meridian)
    _add_block(session, ra_hours=23.5, blockid=1)
    _add_block(session, ra_hours=0.1, blockid=2)

    site = RotatingSite(latitude=0.0, lst_rads=23.9 * math.pi / 12.0, ut_now=UT)
    algorithms = build_algorithms(factory, site)
    obs_start = jd_from_datetime(UT)

    slots = algorithms[0].process(
        obs_start=obs_start,
        obs_end=obs_start + 0.25 / 24.0,  # single slot
        query=_query(session),
        config={"slot_len": 1800.0, "past_meridian_only": True},
    )
    scheduled = [b for b in slots["blockid"] if b > 0]
    # RA 0.1 h is higher in the sky but still east: RA 23.5 h must win
    assert scheduled and scheduled[0] == 1


def test_timed_next_falls_back_when_candidate_fails_conditions(session_factory):
    """Recovered-from-live improvement: if the closest candidate is not
    observable at execute_at (e.g. inside its moon limit), Timed tries the
    next one instead of giving the request up for the night."""
    from chimera_robobs.scheduling.engine import RobObsEngine

    factory = session_factory
    session = factory()
    # fake moon sits at RA 12 h, dec 0: the RA 12.2 h target is ~3 deg away
    # (fails min_moon_distance 30), the RA 9 h target is ~45 deg away
    near_moon = _add_block(session, ra_hours=12.2, blockid=1, sched_algorithm=2)
    far_moon = _add_block(session, ra_hours=9.0, blockid=2, sched_algorithm=2)
    for blockpar in session.query(model.BlockPar):
        blockpar.min_moon_distance = 30.0
    session.commit()

    site = RotatingSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0, ut_now=UT)
    now = site.mjd()
    execute_at = now + 0.02

    programs = []
    for i, block in enumerate((near_moon, far_moon)):
        target = session.query(model.Target).get(block.target_id)
        blockpar = session.query(model.BlockPar).get(block.block_par_id)
        program = model.Program(
            target_id=target.id,
            name=target.name,
            priority=1,
            # the near-moon target's slot is closest to "now": the legacy
            # behavior would commit to it and fail
            slew_at=now + i * 0.01,
            pid="P01",
            obsblock_id=block.id,
            blockpar_id=blockpar.id,
        )
        session.add(program)
        programs.append(program)
    session.add(model.TimedDB(pid="P01", execute_at=execute_at))
    session.commit()

    engine = RobObsEngine(factory, site, algorithms=build_algorithms(factory, site))

    chosen, _ = engine.get_program(now, 1)
    assert chosen is not None
    # the far-from-moon target won although the near one was closer in time
    assert chosen[0].id == programs[1].id
    assert chosen[0].slew_at == pytest.approx(execute_at)

    # bookkeeping follows the actually-chosen candidate
    session = factory()
    timed = session.query(model.TimedDB).one()
    assert timed.target_id == far_moon.target_id
    assert timed.block_id == far_moon.id

    # and when NO candidate is observable, the request yields nothing
    for blockpar in session.query(model.BlockPar):
        blockpar.min_moon_distance = 179.0
    session.commit()
    chosen, _ = engine.get_program(now, 1)
    assert chosen is None


def _overdue_setup(session, factory, site, hours_overdue, ra_hours):
    """A single pending occurrence ``hours_overdue`` in the past, plus one
    TIMED program per entry in ``ra_hours`` (ordered so the first is the
    closest to now and would be tried first)."""
    now = site.mjd()
    execute_at = now - hours_overdue / 24.0

    programs = []
    for i, ra in enumerate(ra_hours):
        block = _add_block(
            session, ra_hours=ra, blockid=i + 1, sched_algorithm=2, max_airmass=2.0
        )
        program = model.Program(
            target_id=block.target_id,
            name=f"tgt{i + 1}",
            priority=1,
            slew_at=now + i * 0.01,
            pid="P01",
            obsblock_id=block.id,
            blockpar_id=block.block_par_id,
        )
        session.add(program)
        programs.append(program)
    session.add(model.TimedDB(pid="P01", execute_at=execute_at, min_gap=0.0))
    session.commit()
    return now, execute_at, programs


def test_timed_overdue_occurrence_is_judged_against_the_current_sky(session_factory):
    """An occurrence missed while the dome was shut must be served with a
    target that is up NOW, not the one that suited its nominal time.

    Live on opd-40 2026-07-26: the dome opened 6.7 h after the night's first
    focus slot. Selection judged candidates at the stale execute_at, so the
    22:52 standard kept winning; the engine then re-checked it at the real
    time, found it below the horizon and skipped it. Because a candidate had
    "passed", the occurrence was never expired either, so every poll repeated
    the same dead choice and no focus ran all night.
    """
    from chimera_robobs.scheduling.engine import RobObsEngine

    factory = session_factory
    session = factory()
    site = RotatingSite(
        latitude=0.0, lst_rads=NIGHT_START_LST_HOURS * math.pi / 12.0, ut_now=UT
    )
    # LST is 10 h now, so it was 3.3 h when the occurrence was due:
    #   RA 3.3 h  - on the meridian back then, ~100 deg east of it now
    #   RA 9.5 h  - just past the meridian now, far below it back then
    now, execute_at, programs = _overdue_setup(
        session, factory, site, hours_overdue=6.7, ra_hours=(3.3, 9.5)
    )

    engine = RobObsEngine(factory, site, algorithms=build_algorithms(factory, site))
    chosen, plen = engine.get_program(now, 1)

    assert chosen is not None
    # the currently-observable target wins, although the stale one was both
    # closer in time and the one that suited the nominal instant
    assert chosen[0].id == programs[1].id
    # nominal slot time is preserved (a late run stays visibly late), and the
    # engine's own current-time re-check now agrees with the selection
    assert chosen[0].slew_at == pytest.approx(execute_at)
    assert engine.check_conditions(chosen, max(now, chosen[0].slew_at), plen)


def test_timed_overdue_occurrence_expires_when_nothing_is_up_now(session_factory):
    """Same setup, but with no target observable at the current time: the
    overdue occurrence must expire instead of being retried forever, so the
    project can move on to the night's later occurrences."""
    from chimera_robobs.scheduling.engine import RobObsEngine

    factory = session_factory
    session = factory()
    site = RotatingSite(
        latitude=0.0, lst_rads=NIGHT_START_LST_HOURS * math.pi / 12.0, ut_now=UT
    )
    # both targets were up when the occurrence was due; both are ~100 deg
    # east of the meridian now
    now, execute_at, _ = _overdue_setup(
        session, factory, site, hours_overdue=6.7, ra_hours=(3.3, 3.5)
    )

    engine = RobObsEngine(factory, site, algorithms=build_algorithms(factory, site))
    chosen, _ = engine.get_program(now, 1)

    assert chosen is None
    session = factory()
    occurrence = session.query(model.TimedDB).one()
    assert occurrence.finished is True
    # expired, not run: observed_at stays 0 so the min_gap window of the
    # night's later occurrences is not anchored on it
    assert occurrence.observed_at == 0


def _timed_setup(factory, site, times_hours, expire_overdue):
    """One target/block plus TimedDB requests at now + times_hours."""
    session = factory()
    block = _add_block(session, ra_hours=10.0, blockid=1, sched_algorithm=2)
    target = session.query(model.Target).one()
    blockpar = session.query(model.BlockPar).one()
    program = model.Program(
        target_id=target.id,
        name=target.name,
        priority=1,
        slew_at=site.mjd(),
        pid="P01",
        obsblock_id=block.id,
        blockpar_id=blockpar.id,
    )
    session.add(program)

    now = site.mjd()
    previous = None
    for hours in times_hours:
        execute_at = now + hours / 24.0
        min_gap = (
            (execute_at - previous)
            if (expire_overdue and previous is not None)
            else 0.0
        )
        previous = execute_at
        session.add(model.TimedDB(pid="P01", execute_at=execute_at, min_gap=min_gap))
    session.commit()
    return program, blockpar, block, target


def test_timed_expire_overdue_absorbs_next_occurrence(session_factory):
    """The attached-plot scenario: the 2 h occurrence executes late (pushed
    by a long block) and would be followed 30 min later by the 4 h one;
    with expire_overdue the late run absorbs it."""
    site = FakeSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0)
    factory = session_factory
    row = _timed_setup(factory, site, [0.0, 2.0, 4.0, 6.0], expire_overdue=True)
    algorithms = build_algorithms(factory, site)
    timed = algorithms[2]
    now = site.mjd()

    # dusk occurrence runs on time
    chosen = timed.next(now, [row])
    assert chosen is not None
    timed.observed(now, row, soft=True)

    # the 2 h occurrence executes 1.5 h LATE (at +3.5 h)
    late = now + 3.5 / 24.0
    chosen = timed.next(late, [row])
    assert chosen[0].slew_at == pytest.approx(now + 2.0 / 24.0)
    timed.observed(late, row, soft=True)

    # the 4 h occurrence (30 min after the late run) is absorbed: the next
    # request offered is the 6 h one
    chosen = timed.next(late + 0.01, [row])
    assert chosen is not None
    assert chosen[0].slew_at == pytest.approx(now + 6.0 / 24.0)

    session = factory()
    expired = (
        session.query(model.TimedDB)
        .filter(model.TimedDB.finished == True, model.TimedDB.observed_at == 0)  # noqa: E712
        .all()
    )
    assert len(expired) == 1
    assert expired[0].execute_at == pytest.approx(now + 4.0 / 24.0)


def test_timed_expire_overdue_collapses_backlog(session_factory):
    """A long blockage self-collapses: at +5 h the 2 h and 4 h occurrences
    are both due, so the CURRENT slot (4 h) runs and the stale 2 h expires;
    then 6 h is absorbed and 8 h survives."""
    site = FakeSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0)
    factory = session_factory
    row = _timed_setup(factory, site, [2.0, 4.0, 6.0, 8.0], expire_overdue=True)
    algorithms = build_algorithms(factory, site)
    timed = algorithms[2]
    now = site.mjd()

    # blocked until +5 h; the most recent due slot (4 h) runs there, not the
    # stale 2 h one (backlog collapse serves the current cadence point)
    chosen = timed.next(now + 5.0 / 24.0, [row])
    assert chosen[0].slew_at == pytest.approx(now + 4.0 / 24.0)
    timed.observed(now + 5.0 / 24.0, row, soft=True)

    # 6 h is absorbed (within the chain); 8 h survives
    chosen = timed.next(now + 5.1 / 24.0, [row])
    assert chosen is not None
    assert chosen[0].slew_at == pytest.approx(now + 8.0 / 24.0)


def test_timed_without_expire_overdue_keeps_all_occurrences(session_factory):
    """Option off (min_gap 0): the legacy behavior — every occurrence runs,
    even back to back."""
    site = FakeSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0)
    factory = session_factory
    row = _timed_setup(factory, site, [2.0, 4.0], expire_overdue=False)
    algorithms = build_algorithms(factory, site)
    timed = algorithms[2]
    now = site.mjd()

    chosen = timed.next(now + 3.5 / 24.0, [row])
    assert chosen[0].slew_at == pytest.approx(now + 2.0 / 24.0)
    timed.observed(now + 3.5 / 24.0, row, soft=True)

    chosen = timed.next(now + 3.6 / 24.0, [row])
    assert chosen is not None
    assert chosen[0].slew_at == pytest.approx(now + 4.0 / 24.0)


def test_timed_process_stores_min_gap(session_factory, site):
    factory = session_factory
    session = factory()
    _add_block(session, ra_hours=10.0, blockid=1, sched_algorithm=2)

    algorithms = build_algorithms(factory, site)
    obs_start, obs_end = _window()
    algorithms[2].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={
            "times": [0, 0.5, 1.5],
            "pid": "P01",
            "slot_len": 3600.0,
            "expire_overdue": True,
        },
    )

    session = factory()
    gaps = [
        t.min_gap
        for t in session.query(model.TimedDB).order_by(model.TimedDB.execute_at)
    ]
    assert gaps[0] == pytest.approx(0.0)  # first occurrence never expires
    assert gaps[1] == pytest.approx(0.5 / 24.0)
    assert gaps[2] == pytest.approx(1.0 / 24.0)


class _FixedDuskSite(RotatingSite):
    """A site whose evening twilight is a known instant, as a real Site
    reports it for a night already in progress."""

    def __init__(self, dusk, **kwargs):
        super().__init__(**kwargs)
        self._dusk = dusk

    def sunset_twilight_end(self, date=None):
        return self._dusk


def test_timed_numeric_times_count_from_dusk_not_from_the_window_start(
    session_factory,
):
    """`times: [0, 1.5]` means 0 h and 1.5 h AFTER DUSK. Replanning
    mid-night moves the window start (--tonight sets it to now), and
    anchoring there rebased the whole cadence: on 2026-07-28 a 04:00 UT
    replan of `[0, 3, 6, 10]` produced 04:00/07:00/10:00/14:00, i.e. two
    runs after dawn and none of the intended ones."""
    factory = session_factory
    session = factory()
    _add_block(session, ra_hours=10.0, blockid=1, sched_algorithm=2)

    dusk = UT  # the night opened an hour before this plan was built
    site = _FixedDuskSite(
        dusk,
        latitude=0.0,
        lst_rads=NIGHT_START_LST_HOURS * math.pi / 12.0,
        ut_now=UT + dt.timedelta(hours=1),
    )
    obs_start = jd_from_datetime(dusk) + 1.0 / 24.0  # replanning mid-night
    obs_end = jd_from_datetime(dusk) + NIGHT_HOURS / 24.0

    build_algorithms(factory, site)[2].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={"times": [0, 1.5], "pid": "P01", "slot_len": 3600.0},
    )

    session = factory()
    stored = [t.execute_at for t in session.query(model.TimedDB)]
    # 0 h after dusk has passed and is dropped; 1.5 h after dusk stands
    assert len(stored) == 1
    assert stored[0] == pytest.approx(
        jd_from_datetime(dusk) + 1.5 / 24.0 - MJD_JD_OFFSET
    )


class _TwilightSite(_FixedDuskSite):
    """Also a known twilight dusk, 30 min before the night's."""

    def sunset_twilight_begin(self, date=None):
        return self._dusk - dt.timedelta(minutes=30)


def _twilight_plan(session_factory, boundary, obs_start_offset_h, times):
    """Plan one timed project on a night whose dusk is UT; returns the
    stored occurrences as hours from dusk."""
    factory = session_factory
    session = factory()
    _add_block(session, ra_hours=10.0, blockid=1, sched_algorithm=2)
    site = _TwilightSite(
        UT,
        latitude=0.0,
        lst_rads=NIGHT_START_LST_HOURS * math.pi / 12.0,
        ut_now=UT - dt.timedelta(hours=1),
    )
    dusk = jd_from_datetime(UT)
    build_algorithms(factory, site)[2].process(
        obs_start=dusk + obs_start_offset_h / 24.0,
        obs_end=dusk + NIGHT_HOURS / 24.0,
        query=_query(session),
        config={
            "times": times,
            "pid": "P01",
            "slot_len": 600.0,
            "night_boundary": boundary,
        },
    )
    session = factory()
    return sorted(
        round((t.execute_at + MJD_JD_OFFSET - dusk) * 24.0, 6)
        for t in session.query(model.TimedDB)
    )


def test_timed_twilight_project_runs_a_negative_entry_before_the_night(
    session_factory,
):
    """A twilight project's window opens at the twilight's dusk, but its
    numbers still count from the night's dusk: -0.25 is 15 min before the
    night (M2 calibrated right before it, in no dark time), 1 is an hour
    into it."""
    assert _twilight_plan(session_factory, "twilight", -0.5, [-0.25, 1]) == [
        -0.25,
        1.0,
    ]


def test_timed_twilight_project_replanned_in_the_twilight_keeps_the_cadence(
    session_factory,
):
    """--tonight during the twilight starts the window at now, which still
    must not move the numbers off the night's dusk."""
    assert _twilight_plan(session_factory, "twilight", -0.1, [-0.25, -0.05, 1]) == [
        -0.05,
        1.0,
    ]


def test_timed_night_project_drops_a_negative_entry(session_factory):
    """A night project's window opens at the night's dusk: before it is
    daytime for that project, so the entry is dropped as before."""
    assert _twilight_plan(session_factory, "night", 0.0, [-0.25, 1]) == [1.0]


def test_timed_process_drops_occurrences_outside_the_night(session_factory, site):
    """Nothing should generate work that provably cannot run: an occurrence
    past the end of the night sat in `timeddb` unrunnable - and, with no
    later occurrence to supersede it, unexpirable - until the next replan
    (opd-40 2026-07-28: two of four focus runs placed after dawn)."""
    factory = session_factory
    session = factory()
    _add_block(session, ra_hours=10.0, blockid=1, sched_algorithm=2)

    obs_start, obs_end = _window()  # a 2 h window
    build_algorithms(factory, site)[2].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={"times": [0, 1, 6], "pid": "P01", "slot_len": 3600.0},
    )

    session = factory()
    stored = [t.execute_at for t in session.query(model.TimedDB)]
    assert len(stored) == 2, "an occurrence after dawn was queued anyway"


# ----------------------------------------------------------------------
# Timed: absolute UT times and target-bound occurrences
# ----------------------------------------------------------------------


def test_parse_time_entry_forms():
    from chimera_robobs.scheduling.algorithms.base import TimedError
    from chimera_robobs.scheduling.algorithms.timed import parse_time_entry

    obs_start, obs_end = _window()

    # number: hours after the evening twilight
    mjd, name = parse_time_entry(1.0, obs_start, obs_end)
    assert mjd == pytest.approx(obs_start - MJD_JD_OFFSET + 1.0 / 24.0)
    assert name is None

    # absolute UT string inside the window
    at = UT + dt.timedelta(hours=1)
    mjd, name = parse_time_entry(at.isoformat(), obs_start, obs_end)
    assert mjd == pytest.approx(jd_from_datetime(at) - MJD_JD_OFFSET)
    assert name is None

    # PyYAML hands unquoted timestamps over as datetimes already
    mjd, _ = parse_time_entry(at.replace(tzinfo=None), obs_start, obs_end)
    assert mjd == pytest.approx(jd_from_datetime(at) - MJD_JD_OFFSET)

    # absolute UT outside the window: not tonight
    tomorrow = UT + dt.timedelta(days=1)
    assert parse_time_entry(tomorrow.isoformat(), obs_start, obs_end) is None

    # target binding
    mjd, name = parse_time_entry(
        {"target": "occ1", "at": at.isoformat()}, obs_start, obs_end
    )
    assert name == "occ1"
    assert mjd == pytest.approx(jd_from_datetime(at) - MJD_JD_OFFSET)

    for bad in ("not a date", True, {"target": "x"}, {"at": 1.0, "oops": 2}, [1.0]):
        with pytest.raises(TimedError):
            parse_time_entry(bad, obs_start, obs_end)


def test_timed_process_absolute_ut_times(session_factory, site):
    factory = session_factory
    session = factory()
    _add_block(session, ra_hours=10.0, blockid=1, sched_algorithm=2)

    algorithms = build_algorithms(factory, site)
    obs_start, obs_end = _window()
    tonight = UT + dt.timedelta(hours=1)
    next_week = UT + dt.timedelta(days=7)
    algorithms[2].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={
            "times": [tonight.isoformat(), next_week.isoformat()],
            "pid": "P01",
            "slot_len": 3600.0,
        },
    )

    session = factory()
    timed = session.query(model.TimedDB).one()  # off-night entry dropped
    assert timed.execute_at == pytest.approx(jd_from_datetime(tonight) - MJD_JD_OFFSET)
    assert timed.bound is False


def test_timed_process_all_times_off_night(session_factory, site):
    factory = session_factory
    session = factory()
    _add_block(session, ra_hours=10.0, blockid=1, sched_algorithm=2)

    algorithms = build_algorithms(factory, site)
    obs_start, obs_end = _window()
    slots = algorithms[2].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={
            "times": [(UT + dt.timedelta(days=3)).isoformat()],
            "pid": "P01",
            "slot_len": 3600.0,
        },
    )

    assert len(slots) == 0
    assert factory().query(model.TimedDB).count() == 0


def test_timed_process_bound_target(session_factory, site):
    factory = session_factory
    session = factory()
    _add_block(session, ra_hours=10.0, blockid=1, sched_algorithm=2)
    block2 = _add_block(session, ra_hours=10.5, blockid=2, sched_algorithm=2)

    algorithms = build_algorithms(factory, site)
    obs_start, obs_end = _window()
    at = UT + dt.timedelta(hours=1)
    slots = algorithms[2].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={
            "times": [{"target": "tgt2", "at": at.isoformat()}],
            "pid": "P01",
            "slot_len": 3600.0,
        },
    )

    # no Higher selection at all: one synthetic slot for tgt2 at the
    # requested time (tgt1 culminates then and Higher would have chosen it)
    assert list(slots["blockid"]) == [2]
    assert slots["start"][0] == pytest.approx(jd_from_datetime(at))

    session = factory()
    timed = session.query(model.TimedDB).one()
    assert timed.bound is True
    assert timed.target_id == block2.target_id
    assert timed.block_id == block2.id


def test_timed_process_bound_unknown_target_skipped(session_factory, site):
    factory = session_factory
    session = factory()
    _add_block(session, ra_hours=10.0, blockid=1, sched_algorithm=2)

    algorithms = build_algorithms(factory, site)
    obs_start, obs_end = _window()
    at = UT + dt.timedelta(hours=1)
    slots = algorithms[2].process(
        obs_start=obs_start,
        obs_end=obs_end,
        query=_query(session),
        config={
            "times": [{"target": "nonexistent", "at": at.isoformat()}],
            "pid": "P01",
            "slot_len": 3600.0,
        },
    )

    assert len(slots) == 0
    assert factory().query(model.TimedDB).count() == 0


def _bound_next_setup(factory):
    """Two targets/blocks/programs; a bound TimedDB request for the second."""
    session = factory()
    rows = []
    for blockid in (1, 2):
        block = _add_block(session, ra_hours=10.0, blockid=blockid, sched_algorithm=2)
        target = session.query(model.Target).filter_by(id=block.target_id).one()
        blockpar = session.query(model.BlockPar).filter_by(id=block.block_par_id).one()
        program = model.Program(
            target_id=target.id,
            name=target.name,
            priority=1,
            slew_at=61000.0 + 0.001 * blockid,
            pid="P01",
            obsblock_id=block.id,
            blockpar_id=blockpar.id,
        )
        session.add(program)
        session.commit()
        rows.append((program, blockpar, block, target))
    session.add(
        model.TimedDB(
            pid="P01",
            execute_at=61000.25,
            bound=True,
            target_id=rows[1][3].id,
            block_id=rows[1][2].id,
        )
    )
    session.commit()
    return rows


def test_timed_next_bound_returns_exact_target(session_factory, site):
    factory = session_factory
    rows = _bound_next_setup(factory)

    algorithms = build_algorithms(factory, site)
    # program 1 is closer to now, but the request is bound to target 2
    chosen = algorithms[2].next(61000.0, rows)
    assert chosen is rows[1]
    assert chosen[0].slew_at == pytest.approx(61000.25)


def test_timed_next_bound_expires_on_failed_check(session_factory, site):
    factory = session_factory
    rows = _bound_next_setup(factory)
    # a later unbound request must not stay wedged behind the doomed one
    session = factory()
    session.add(model.TimedDB(pid="P01", execute_at=61000.30))
    session.commit()

    algorithms = build_algorithms(factory, site)
    # bound target fails the check -> occurrence expired, and next() falls
    # through to the later unbound request
    chosen = algorithms[2].next(
        61000.0, rows, check=lambda row, mjd, length: mjd != 61000.25
    )
    session = factory()
    bound_row = session.query(model.TimedDB).filter(model.TimedDB.bound).one()
    assert bound_row.finished is True
    assert bound_row.observed_at == 0.0  # expired, never ran
    assert chosen is not None
    assert chosen[0].slew_at == pytest.approx(61000.30)


def _add_project(session, pid, scheduling):
    session.add(model.Project(pid=pid, scheduling=json.dumps(scheduling)))
    session.commit()


def test_timed_skips_candidates_east_of_the_meridian(session_factory):
    """past_meridian_only is applied by Higher at each SLOT's LST, but the
    winning candidate is re-timed to the occurrence. Without a re-check the
    night's first focus was scheduled 1.4 h BEFORE the meridian - a pier
    flip mid-run on a GEM."""
    # LST 9 h, target at RA 10 h -> hour angle -1 h: still rising
    site = FakeSite(latitude=0.0, lst_rads=9.0 * math.pi / 12.0)
    factory = session_factory
    row = _timed_setup(factory, site, [0.0], expire_overdue=False)
    _add_project(factory(), "P01", {"past_meridian_only": True})
    timed = build_algorithms(factory, site)[2]

    assert timed.next(site.mjd(), [row]) is None


def test_timed_accepts_candidates_past_the_meridian(session_factory):
    """Control: the same target once it has crossed."""
    # LST 11 h, target at RA 10 h -> hour angle +1 h
    site = FakeSite(latitude=0.0, lst_rads=11.0 * math.pi / 12.0)
    factory = session_factory
    row = _timed_setup(factory, site, [0.0], expire_overdue=False)
    _add_project(factory(), "P01", {"past_meridian_only": True})
    timed = build_algorithms(factory, site)[2]

    assert timed.next(site.mjd(), [row]) is not None


def test_timed_past_meridian_only_off_keeps_rising_targets(session_factory):
    """Without the option a rising target is still selectable."""
    site = FakeSite(latitude=0.0, lst_rads=9.0 * math.pi / 12.0)
    factory = session_factory
    row = _timed_setup(factory, site, [0.0], expire_overdue=False)
    _add_project(factory(), "P01", {})
    timed = build_algorithms(factory, site)[2]

    assert timed.next(site.mjd(), [row]) is not None


def test_timed_run_duration_does_not_expire_the_next_occurrence(session_factory):
    """min_gap is the FULL nominal spacing and observed_at is recorded at
    completion, so any run duration used to push the boundary past the next
    occurrence - silently halving the cadence (6 focus requests 2 h apart,
    3 served)."""
    site = FakeSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0)
    factory = session_factory
    row = _timed_setup(factory, site, [0.0, 2.0], expire_overdue=True)

    row[2].length = 613.0  # a real focus block
    block_days = 613.0 / 86400.0

    timed = build_algorithms(factory, site)[2]
    now = site.mjd()

    # the first occurrence runs on time and takes the block's length
    assert timed.next(now, [row]) is not None
    timed.observed(now + block_days, row, soft=True)

    # the 2 h occurrence is only a run-duration late: it must survive
    chosen = timed.next(now + 2.0 / 24.0, [row])
    assert chosen is not None
    assert chosen[0].slew_at == pytest.approx(now + 2.0 / 24.0)


def test_timed_does_not_expire_future_occurrences(session_factory):
    """next() walks pending occurrences in time order, so an occurrence
    hours away gets tested against today's queue. Expiring it there burned
    5 of 6 focus runs in one night."""
    # LST 9 h vs target RA 10 h: rising, so past_meridian_only rejects it
    site = FakeSite(latitude=0.0, lst_rads=9.0 * math.pi / 12.0)
    factory = session_factory
    row = _timed_setup(factory, site, [4.0], expire_overdue=False)
    _add_project(factory(), "P01", {"past_meridian_only": True})
    timed = build_algorithms(factory, site)[2]

    # asked 4 h before the occurrence is due
    assert timed.next(site.mjd(), [row]) is None

    session = factory()
    request = session.query(model.TimedDB).one()
    assert not request.finished, "a future occurrence must stay pending"


def test_timed_expires_overdue_unservable_occurrence(session_factory):
    """The wedge guard still applies once the occurrence is actually due."""
    site = FakeSite(latitude=0.0, lst_rads=9.0 * math.pi / 12.0)
    factory = session_factory
    row = _timed_setup(factory, site, [0.0], expire_overdue=False)
    _add_project(factory(), "P01", {"past_meridian_only": True})
    timed = build_algorithms(factory, site)[2]

    assert timed.next(site.mjd() + 1.0 / 24.0, [row]) is None

    session = factory()
    request = session.query(model.TimedDB).one()
    assert request.finished, "an overdue unservable occurrence must expire"


def test_skyflat_not_offered_in_the_deep_night(session_factory):
    """The engine waived EVERY condition for twilight calibrations, so sky
    flats looked observable at sun -46 deg: robobs served them ahead of
    everything, the telescope slewed to the flat position, and the sky-flat
    controller only then declined. Twelve round trips in one night."""
    from chimera_robobs.scheduling.siteadapter import SiteAdapter

    site = SiteAdapter(FakeSite(latitude=0.0, sun_alt=-46.5))
    algorithms = build_algorithms(session_factory, site)
    assert not algorithms[5].in_twilight_window(site.mjd())


def test_skyflat_offered_during_twilight(session_factory):
    """Control: inside the coarse window it is still offered."""
    from chimera_robobs.scheduling.siteadapter import SiteAdapter

    for sun_alt in (-4.0, -12.0, -19.0):
        site = SiteAdapter(FakeSite(latitude=0.0, sun_alt=sun_alt))
        algorithms = build_algorithms(session_factory, site)
        assert algorithms[5].in_twilight_window(site.mjd()), f"sun {sun_alt}"


def test_site_adapter_never_reads_sunpos():
    """The sun altitude comes from Site.sun_altitude() (chimera#275), never
    from sunpos().

    sunpos() answers with a Position, which msgspec cannot encode: reading
    it through a proxy logs "won't work on remote buses" on every call and
    only works at all because robobs shares a bus with the site. The engine
    asks on every twilight-window check, so it flooded the log (opd-40
    2026-07-30). A site whose sunpos() explodes proves it is never called.
    """
    from chimera_robobs.scheduling.siteadapter import SiteAdapter

    class FloatSite:
        def sun_altitude(self, date=None):
            return -8.25

        def sunpos(self, date=None):
            raise AssertionError("sunpos() must never cross the bus")

    assert SiteAdapter(FloatSite()).sun_altitude() == pytest.approx(-8.25)
    assert SiteAdapter(FloatSite()).sun_altitude(UT) == pytest.approx(-8.25)


def test_unobservable_top_priority_does_not_hide_alternates(session_factory):
    """A reference program that cannot be observed must not veto the queue.

    The highest-priority program was only condition-checked at the END of
    reschedule(), which returned None on failure - discarding alternates
    already validated. Live on 2026-07-22: a CAL sky flat outside its
    twilight window became the reference (slew_at in the past, so waittime
    0) and every focus run was found "Target OK" and then thrown away.
    """
    site = FakeSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0, sun_alt=-46.0)
    factory = session_factory
    session = factory()

    # a CAL sky-flat block (higher priority) and an ordinary target
    flat = _add_block(session, ra_hours=10.0, blockid=1, pid="CAL", sched_algorithm=5)
    good = _add_block(session, ra_hours=10.0, blockid=2, pid="P01", sched_algorithm=0)
    for pid, block, priority in (("CAL", flat, 1), ("P01", good, 2)):
        target = (
            session.query(model.Target).filter(model.Target.id == block.target_id).one()
        )
        session.add(
            model.Program(
                target_id=target.id,
                name=target.name,
                priority=priority,
                slew_at=site.mjd() - 0.01,  # in the past: waittime 0
                pid=pid,
                obsblock_id=block.id,
                blockpar_id=block.block_par_id,
            )
        )
    session.commit()

    from chimera_robobs.scheduling.engine import RobObsEngine

    engine = RobObsEngine(factory, site, algorithms=build_algorithms(factory, site))
    chosen = engine.reschedule()

    assert chosen is not None, "the observable alternate was discarded"
    assert chosen[0].pid == "P01"


def test_timed_offer_is_free_but_commit_consumes(session_factory):
    """next() is a peek; only committed() consumes the occurrence.

    The engine polls every priority queue while choosing a program, so a
    next() that consumed on offer lost one occurrence per poll FOCUS did
    not win - six focus occurrences eaten in six reschedules on
    2026-07-22, none executed, and the night plan showed no focus at all.
    """
    site = FakeSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0)
    factory = session_factory
    row = _timed_setup(factory, site, [0.0, 2.0], expire_overdue=False)
    timed = build_algorithms(factory, site)[2]
    now = site.mjd()

    # three polls without a commit: the SAME occurrence is offered each
    # time and nothing is consumed
    offers = [timed.next(now, [row]) for _ in range(3)]
    assert all(o is not None for o in offers)
    # the same row object is re-timed in place: capture the value per poll
    slews = [timed.next(now, [row])[0].slew_at for _ in range(2)]
    first_slew = slews[-1]
    assert len(set(slews)) == 1, f"peeks consumed occurrences: {slews}"

    session = factory()
    assert (
        session.query(model.TimedDB)
        .filter(model.TimedDB.scheduled == True)  # noqa: E712
        .count()
        == 0
    ), "a peek consumed an occurrence"

    # the engine takes the offer: NOW it is consumed and the next poll
    # advances to the following occurrence
    timed.committed(offers[-1])
    after = timed.next(now, [row])
    assert after is not None
    assert after[0].slew_at != first_slew
    assert (
        session.query(model.TimedDB)
        .filter(model.TimedDB.scheduled == True)  # noqa: E712
        .count()
        == 1
    )

    # both consumed: nothing left
    timed.committed(after)
    assert timed.next(now, [row]) is None


def test_soft_clean_resets_scheduled(session_factory):
    """A re-simulation must not start with every occurrence already served."""
    site = FakeSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0)
    factory = session_factory
    row = _timed_setup(factory, site, [0.0, 2.0], expire_overdue=False)
    timed = build_algorithms(factory, site)[2]

    assert timed.next(site.mjd(), [row]) is not None
    timed.soft_clean("P01")

    session = factory()
    assert (
        session.query(model.TimedDB)
        .filter(model.TimedDB.scheduled == True)  # noqa: E712
        .count()
        == 0
    )


def test_timed_uncommitted_releases_occurrence(session_factory):
    """Stop recovery: uncommitted() releases the occurrence a
    committed-but-unrun program had consumed, so the next poll re-offers
    it (a stop used to lose it permanently)."""
    site = FakeSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0)
    factory = session_factory
    row = _timed_setup(factory, site, [0.0, 2.0], expire_overdue=False)
    timed = build_algorithms(factory, site)[2]
    now = site.mjd()

    offer = timed.next(now, [row])
    committed_slew = offer[0].slew_at
    timed.committed(offer)
    session = factory()
    scheduled = session.query(model.TimedDB).filter(
        model.TimedDB.scheduled == True  # noqa: E712
    )
    assert scheduled.count() == 1

    # the handed-over program is removed from the queue before running
    timed.uncommitted(offer[0])

    session = factory()
    assert (
        session.query(model.TimedDB)
        .filter(model.TimedDB.scheduled == True)  # noqa: E712
        .count()
        == 0
    )
    again = timed.next(now, [row])
    assert again is not None
    assert again[0].slew_at == pytest.approx(committed_slew)


def test_timed_expire_overdue_full_production_flow(session_factory):
    """expire_overdue end to end through the PRODUCTION flow — offer
    (next), commit (hand-over) and observed (stamped occurrence id) — not
    the soft simulation shortcut the other expire tests use: a run delayed
    into the next occurrence's window absorbs it and the following one is
    still served."""
    site = FakeSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0)
    factory = session_factory
    row = _timed_setup(factory, site, [0.0, 2.0, 4.0, 6.0], expire_overdue=True)
    timed = build_algorithms(factory, site)[2]
    now = site.mjd()

    def run(at, expect_slew):
        offer = timed.next(at, [row])
        assert offer is not None
        assert offer[0].slew_at == pytest.approx(expect_slew)
        timed.committed(offer)
        session = factory()
        # exactly the offered occurrence is consumed (finished occurrences
        # keep their scheduled flag: filter them out)
        assert (
            session.query(model.TimedDB)
            .filter(
                model.TimedDB.scheduled == True,  # noqa: E712
                model.TimedDB.finished == False,  # noqa: E712
            )
            .count()
            == 1
        )
        timed.observed(at, offer)

    run(now, now)  # dusk occurrence on time
    run(now + 3.5 / 24.0, now + 2.0 / 24.0)  # the 2 h occurrence runs late

    # the 4 h occurrence (30 min after the late run) is absorbed; the 6 h
    # one is the next offer
    offer = timed.next(now + 3.6 / 24.0, [row])
    assert offer is not None
    assert offer[0].slew_at == pytest.approx(now + 6.0 / 24.0)

    session = factory()
    expired = (
        session.query(model.TimedDB)
        .filter(model.TimedDB.finished == True, model.TimedDB.observed_at == 0)  # noqa: E712
        .all()
    )
    assert len(expired) == 1
    assert expired[0].execute_at == pytest.approx(now + 4.0 / 24.0)
    # the two runs anchored the expiry window on their ACTUAL times
    ran = (
        session.query(model.TimedDB)
        .filter(model.TimedDB.observed_at > 0)
        .order_by(model.TimedDB.execute_at)
        .all()
    )
    assert [r.observed_at for r in ran] == pytest.approx([now, now + 3.5 / 24.0])


def test_timed_backlog_collapses_without_a_successful_anchor(session_factory):
    """An all-errored overdue backlog must still collapse to ONE due run.

    expire_overdue's last_run gate anchors on observed_at, so when every
    attempt errors (no occurrence ever completes OK) it never fires and the
    whole backlog stays live - focus then drained several runs back-to-back
    once it finally worked (2026-07-26). Backlog collapse expires the
    superseded overdue occurrences regardless of any prior run."""
    site = FakeSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0)
    factory = session_factory
    # three occurrences all in the PAST relative to now: -4 h, -2 h, 0 h
    row = _timed_setup(factory, site, [-4.0, -2.0, 0.0], expire_overdue=True)
    timed = build_algorithms(factory, site)[2]
    now = site.mjd()

    # no occurrence has observed_at (nothing ever ran successfully)
    chosen = timed.next(now, [row])
    assert chosen is not None
    # only the most recent due slot (0 h) is offered
    assert chosen[0].slew_at == pytest.approx(now)

    session = factory()
    finished = {
        round((t.execute_at - now) * 24.0): t.finished
        for t in session.query(model.TimedDB).order_by(model.TimedDB.execute_at)
    }
    # the two stale overdue occurrences expired; the current one is live
    assert finished[-4] is True
    assert finished[-2] is True
    assert finished[0] is False


def test_timed_without_expire_overdue_keeps_the_backlog(session_factory):
    """The collapse is opt-in: without expire_overdue every occurrence still
    runs, back-to-back catch-up included (legacy behaviour)."""
    site = FakeSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0)
    factory = session_factory
    row = _timed_setup(factory, site, [-4.0, -2.0, 0.0], expire_overdue=False)
    timed = build_algorithms(factory, site)[2]
    now = site.mjd()

    chosen = timed.next(now, [row])
    assert chosen is not None
    # earliest overdue occurrence served first; none expired
    assert chosen[0].slew_at == pytest.approx(now - 4.0 / 24.0)
    session = factory()
    assert (
        session.query(model.TimedDB)
        .filter(model.TimedDB.finished == True)  # noqa: E712
        .count()
        == 0
    )
