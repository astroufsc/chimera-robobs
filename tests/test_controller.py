# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-robobs authors

"""RobObs controller tests: machine states, event reactions and the
scheduler-idle handling — all without a bus (fake proxies, temp databases)."""

import math
import threading
import time

import pytest
from chimera.controllers.scheduler import model as chimera_model
from chimera.controllers.scheduler.states import State as SchedState
from chimera.controllers.scheduler.status import SchedulerStatus
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from chimera_robobs.controllers.robobs import (
    EMPTY_QUEUE_RETRY,
    PENDING_RETRY,
    RAN,
    Machine,
    MachineState,
    RobObs,
    RobState,
)
from chimera_robobs.scheduling import model
from chimera_robobs.scheduling.algorithms import build_algorithms
from chimera_robobs.scheduling.engine import RobObsEngine

from .fakes import FakeSchedulerProxy, FakeSite, FakeTelescopeProxy


@pytest.fixture
def chimera_session(tmp_path, monkeypatch):
    """Point the chimera scheduler model at a temp database (its module-level
    Session would otherwise write to ~/.chimera/scheduler.db)."""
    engine = create_engine(f"sqlite:///{tmp_path / 'scheduler.db'}")
    chimera_model.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(chimera_model, "Session", factory)
    return factory


@pytest.fixture
def rob(tmp_path, chimera_session):
    """A RobObs wired up with fakes, machine not started."""
    controller = RobObs()
    controller._session = model.open_database(str(tmp_path / "robobs.db"))
    controller._site = FakeSite(latitude=0.0, lst_rads=10.0 * math.pi / 12.0)
    controller._algorithms = build_algorithms(controller._session, controller._site)
    controller.engine = RobObsEngine(
        controller._session,
        controller._site,
        log=controller.log,
        algorithms=controller._algorithms,
    )
    controller._fake_scheduler = FakeSchedulerProxy()
    controller.get_scheduler = lambda: controller._fake_scheduler
    controller._fake_telescope = FakeTelescopeProxy()
    controller.get_proxy = lambda location=None: controller._fake_telescope
    controller.machine = Machine(controller)
    return controller


def _populate_program(controller, slew_at=0.0):
    session = controller._session()
    target = model.Target(name="tgt", target_ra=10.0, target_dec=0.0)
    session.add(target)
    session.commit()
    blockpar = model.BlockPar(bid=1, pid="P01")
    blockpar.sched_algorithm = 0
    session.add(blockpar)
    session.commit()
    block = model.ObsBlock(
        target_id=target.id, blockid=1, pid="P01", block_par_id=blockpar.id
    )
    block.actions.append(model.Expose(frames=1, exptime=1.0))
    session.add(block)
    session.commit()
    program = model.Program(
        target_id=target.id,
        name=target.name,
        priority=1,
        slew_at=slew_at,
        pid="P01",
        obsblock_id=block.id,
        blockpar_id=blockpar.id,
    )
    session.add(program)
    session.commit()
    return program


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_state_string(rob):
    assert rob.state() == "robstate=OFF machine=OFF"
    rob.rob_state = RobState.ON
    assert rob.state().startswith("robstate=ON")


def test_is_running_follows_start_and_stop(rob, chimera_session):
    rob.machine.start()
    try:
        assert rob.is_running() is False
        rob.start()
        assert rob.is_running() is True
        rob.stop()
        assert rob.is_running() is False
    finally:
        rob.machine.state(MachineState.SHUTDOWN)
        rob.machine.join(timeout=5.0)


def test_is_running_is_false_after_robobs_stops_itself(rob, chimera_session):
    rob["max_consecutive_errors"] = 1
    rob.machine.start()
    try:
        rob.start()
        _populate_program(rob)
        rob._handle_scheduler_idle()
        cid = chimera_session().query(chimera_model.Program).one().id
        rob._watch_program_begin(cid)
        rob._watch_program_complete(cid, SchedulerStatus.ERROR, "x")
        assert rob.is_running() is False
    finally:
        rob.machine.state(MachineState.SHUTDOWN)
        rob.machine.join(timeout=5.0)


def test_is_running_is_false_when_the_machine_thread_ended(rob, chimera_session):
    rob.start()
    # switched on, but no machine thread hands over programs
    assert rob.is_running() is False
    rob.machine.start()
    assert rob.is_running() is True
    rob.machine.state(MachineState.SHUTDOWN)
    rob.machine.join(timeout=5.0)
    assert rob.is_running() is False


def test_machine_start_walk(rob):
    rob.machine.start()
    try:
        assert rob.machine.state() == MachineState.OFF

        # a wake with robobs OFF must NOT start the chimera scheduler:
        # it would replay stale queued programs (the 2026-07-20 daytime
        # exposures with the dome closed)
        rob.wake()
        assert _wait_for(lambda: rob.machine.state() == MachineState.OFF)
        assert "start" not in rob._fake_scheduler.calls

        rob.rob_state = RobState.ON
        rob.wake()
        assert _wait_for(lambda: "start" in rob._fake_scheduler.calls)
        assert _wait_for(lambda: rob.machine.state() == MachineState.BUSY)
    finally:
        rob.machine.state(MachineState.SHUTDOWN)
        rob.machine.join(timeout=5.0)
        assert not rob.machine.is_alive()


def test_handle_scheduler_idle_submits_program(rob, chimera_session):
    _populate_program(rob)
    rob.rob_state = RobState.ON

    assert rob._handle_scheduler_idle() == 0.0

    # the program (with actions) landed on the chimera scheduler queue
    csession = chimera_session()
    cprogram = csession.query(chimera_model.Program).one()
    assert cprogram.name == "tgt"
    assert len(cprogram.actions) == 1

    # bookkeeping on the robobs side
    session = rob._session()
    assert session.query(model.Program).one().finished is True
    assert rob._handed


def test_handle_scheduler_idle_when_off_does_nothing(rob, chimera_session):
    _populate_program(rob)
    rob.rob_state = RobState.OFF
    assert rob._handle_scheduler_idle() is None
    assert chimera_session().query(chimera_model.Program).count() == 0


def test_handle_scheduler_idle_empty_queue_backs_off_without_moving(
    rob, chimera_session
):
    """An empty queue must not move the telescope.

    This used to enqueue a SAFETY program pointing at a fixed alt/az park
    position, so a routine gap between programs dragged the mount off the
    sky - and on a night where nothing was currently observable it did so
    on every retry. Parking is the supervisor's end-of-night job.
    """
    rob.rob_state = RobState.ON

    assert rob._handle_scheduler_idle() == 0.0
    assert chimera_session().query(chimera_model.Program).count() == 0
    assert rob._no_program_on_queue is True

    # afterwards: simply back off
    assert rob._handle_scheduler_idle() == EMPTY_QUEUE_RETRY
    assert chimera_session().query(chimera_model.Program).count() == 0


def test_state_changed_event_runs_reschedule_on_machine_thread(rob):
    _populate_program(rob)
    rob.rob_state = RobState.ON
    rob.machine.start()
    try:
        # only IDLE -> OFF triggers; anything else is ignored
        rob._watch_state_changed(SchedState.BUSY, SchedState.IDLE)
        time.sleep(0.05)
        assert not rob._handed

        started = time.monotonic()
        rob._watch_state_changed(SchedState.OFF, SchedState.IDLE)
        elapsed = time.monotonic() - started
        # the event handler must return immediately (work happens on the
        # machine thread, not on the caller/bus thread)
        assert elapsed < 0.5
        assert _wait_for(lambda: bool(rob._handed))
        assert _wait_for(lambda: "start" in rob._fake_scheduler.calls)
    finally:
        rob.machine.state(MachineState.SHUTDOWN)
        rob.machine.join(timeout=5.0)


def test_a_wake_between_the_state_read_and_the_wait_is_not_lost(rob):
    """The loop reads OFF, a wake() sets START and notifies, then the loop
    waits: it must not sleep through the lost notify."""
    rob.machine.state(MachineState.START)  # the wake, after the loop read OFF
    started = time.monotonic()
    rob.machine._sleep(unless_left=MachineState.OFF)
    assert time.monotonic() - started < 1.0


def test_a_wake_after_the_start_check_is_not_lost(rob, monkeypatch):
    """The loop finds no START and no pending pass, and a wake() lands before
    it sleeps: the loop must act on the wake, not sleep through it."""
    take = rob.machine._take_reschedule_request
    woken = []

    def take_then_wake():
        if not woken:
            woken.append(True)
            rob.wake()  # after the loop's START check, before its sleep
            return False
        return take()

    monkeypatch.setattr(rob.machine, "_take_reschedule_request", take_then_wake)
    rob.rob_state = RobState.ON
    rob.machine.start()
    try:
        assert _wait_for(lambda: "start" in rob._fake_scheduler.calls, timeout=2.0)
    finally:
        rob.machine.state(MachineState.SHUTDOWN)
        rob.machine.join(timeout=5.0)


def test_a_shutdown_during_a_pass_ends_the_thread(rob):
    """SHUTDOWN lands while the loop starts the scheduler: the BUSY that the
    loop sets next must not replace it."""
    in_start = threading.Event()
    release = threading.Event()
    start = rob._fake_scheduler.start

    def slow_start():
        in_start.set()
        release.wait(timeout=5.0)
        return start()

    rob._fake_scheduler.start = slow_start
    rob.rob_state = RobState.ON
    rob.machine.start()
    try:
        rob.wake()
        assert in_start.wait(timeout=2.0)
        rob.machine.state(MachineState.SHUTDOWN)
        release.set()
        rob.machine.join(timeout=2.0)
        assert not rob.machine.is_alive()
    finally:
        release.set()
        rob.machine.state(MachineState.SHUTDOWN)
        rob.machine.join(timeout=5.0)


def test_stop_ends_the_machine_when_unsubscribing_fails(rob):
    def fail():
        raise RuntimeError("scheduler gone")

    rob._disconnect_scheduler_events = fail
    rob.machine.start()
    try:
        with pytest.raises(RuntimeError):
            rob.__stop__()
        rob.machine.join(timeout=2.0)
        assert not rob.machine.is_alive()
    finally:
        rob.machine.state(MachineState.SHUTDOWN)
        rob.machine.join(timeout=5.0)


def test_a_wake_hands_over_one_program_and_waits_for_the_scheduler(
    rob, chimera_session
):
    """One program at a time."""
    _populate_program(rob)
    _populate_program(rob)
    rob.rob_state = RobState.ON
    rob.machine.start()
    try:
        rob.wake()
        assert _wait_for(lambda: len(rob._handed) == 1)
        time.sleep(0.3)
        assert len(rob._handed) == 1, "handed over again without an idle event"
        # an idle event while the first program is still queued: nothing more
        rob._watch_state_changed(SchedState.OFF, SchedState.IDLE)
        time.sleep(0.3)
        assert len(rob._handed) == 1, "a second program queued behind the first"
        assert chimera_session().query(chimera_model.Program).count() == 1

        # the scheduler ran it and went idle: the next one goes over
        (first,) = rob._handed
        rob._watch_program_begin(first)
        csession = chimera_session()
        csession.get(
            chimera_model.Program, first
        ).status = chimera_model.ProgramStatus.DONE
        csession.commit()
        rob._watch_program_complete(first, SchedulerStatus.OK)
        rob._watch_state_changed(SchedState.OFF, SchedState.IDLE)
        assert _wait_for(lambda: len(rob._handed) == 1 and first not in rob._handed)
        assert chimera_session().query(chimera_model.Program).count() == 2
    finally:
        rob.machine.state(MachineState.SHUTDOWN)
        rob.machine.join(timeout=5.0)


def test_a_lost_failure_does_not_hold_the_next_handover(rob, chimera_session):
    """The row of a failed program is neither done nor expired. If its
    completion event is lost, robobs stops waiting on it once the scheduler
    no longer runs it."""
    _populate_program(rob)
    _populate_program(rob)
    rob.rob_state = RobState.ON
    assert rob._handle_scheduler_idle() == 0.0
    (first,) = rob._handed
    csession = chimera_session()

    # queued and not started yet: wait
    assert rob._pending_handover(csession) == first
    # started and running: wait
    rob._watch_program_begin(first)
    rob._fake_scheduler.running_program = {"id": first}
    assert rob._pending_handover(csession) == first

    # the scheduler cannot say what it runs: wait, as a begun program may run
    def unreachable():
        raise RuntimeError("bus down")

    rob._fake_scheduler.current_program = unreachable
    assert rob._pending_handover(csession) == first
    del rob._fake_scheduler.current_program

    # it failed (its row is not done), no completion event came, and
    # the scheduler went idle: the next program goes over
    rob._fake_scheduler.running_program = None
    assert csession.get(chimera_model.Program, first).status not in RAN
    assert rob._pending_handover(csession) is None
    assert rob._handle_scheduler_idle() == 0.0
    assert len(rob._handed) == 2


def test_state_changed_ignored_when_off(rob):
    _populate_program(rob)
    rob.rob_state = RobState.OFF
    rob.machine.start()
    try:
        rob._watch_state_changed(SchedState.OFF, SchedState.IDLE)
        time.sleep(0.1)
        assert not rob._handed
        assert rob._fake_scheduler.calls == []
    finally:
        rob.machine.state(MachineState.SHUTDOWN)
        rob.machine.join(timeout=5.0)


def test_empty_queue_wait_is_interruptible(rob, monkeypatch):
    """The 5-minute empty-queue backoff must not block shutdown."""
    rob.rob_state = RobState.ON
    rob.machine.start()
    try:
        # empty robobs queue: park once, then a timed wait
        rob._watch_state_changed(SchedState.OFF, SchedState.IDLE)
        assert _wait_for(lambda: rob._no_program_on_queue)
        rob._watch_state_changed(SchedState.OFF, SchedState.IDLE)
        time.sleep(0.1)

        started = time.monotonic()
        rob.machine.state(MachineState.SHUTDOWN)
        rob.machine.join(timeout=5.0)
        assert not rob.machine.is_alive()
        assert time.monotonic() - started < 5.0
    finally:
        if rob.machine.is_alive():
            rob.machine.state(MachineState.SHUTDOWN)
            rob.machine.join(timeout=5.0)


def test_program_complete_ok_marks_observed(rob, chimera_session):
    program = _populate_program(rob)
    rob.rob_state = RobState.ON
    assert rob._handle_scheduler_idle() == 0.0
    assert rob._handed

    csession = chimera_session()
    cprogram = csession.query(chimera_model.Program).one()

    rob._watch_program_begin(cprogram.id)
    rob._watch_program_complete(cprogram.id, "OK")

    assert not rob._handed
    session = rob._session()
    block = session.query(model.ObsBlock).one()
    assert block.observed is True
    log_entries = session.query(model.ObservingLog).all()
    assert any("Program End" in entry.action for entry in log_entries)
    assert session.query(model.Program).get(program.id).finished is True


def test_single_program_error_does_not_stop_robobs(rob, chimera_session):
    """One failed program costs one program, not the night. The old
    self-stop turned every failed focus into a stop/recover/re-hand churn
    and, once recovered, several catch-up runs (2026-07-26)."""
    _populate_program(rob)
    rob.rob_state = RobState.ON
    rob._handle_scheduler_idle()
    cprogram = chimera_session().query(chimera_model.Program).one()

    rob._watch_program_complete(cprogram.id, "ERROR", "boom")

    assert rob.rob_state == RobState.ON  # still driving
    assert rob._consecutive_errors == 1
    assert not rob._handed  # the failed program's link is dropped, not retried


def test_a_failed_program_leaves_the_queue(rob, chimera_session):
    """The scheduler's reschedule() puts a failed row back in the queue, so
    a failed row left there runs again with the next hand-over, next to it."""
    _populate_program(rob)
    _populate_program(rob)
    rob.rob_state = RobState.ON
    assert rob._handle_scheduler_idle() == 0.0
    (first,) = rob._handed
    failed_id = rob._handed[first][0].id
    rob._watch_program_begin(first)
    rob._watch_program_complete(first, "ERROR", "boom")

    assert rob._handle_scheduler_idle() == 0.0
    assert chimera_session().query(chimera_model.Program).count() == 1

    # the attempt is spent: a queue clean does not offer it again
    rob.stop()
    assert rob._session().get(model.Program, failed_id).finished is True


def test_a_pending_handover_is_checked_again(rob, chimera_session):
    """While a hand-over is pending, the pass asks for a retry. A program
    that fails before its program_begin callback runs leaves no idle event
    for robobs, and only the retry hands over the next one."""
    _populate_program(rob)
    _populate_program(rob)
    rob.rob_state = RobState.ON
    assert rob._handle_scheduler_idle() == 0.0
    (first,) = rob._handed
    failed_id = rob._handed[first][0].id

    # the pass for the scheduler's idle event runs before the callbacks
    assert rob._handle_scheduler_idle() == PENDING_RETRY
    rob._watch_program_complete(first, "ERROR", "boom")
    # the retry
    assert rob._handle_scheduler_idle() == 0.0
    # sqlite may give the freed id to the new row: compare robobs programs
    handed = [info[0].id for info in rob._handed.values()]
    assert len(handed) == 1 and handed[0] != failed_id


@pytest.mark.parametrize("event", ["wake", "shutdown", "idle"])
def test_a_timed_sleep_ends_on_an_event_during_the_pass(rob, monkeypatch, event):
    """A wake(), a shutdown or a scheduler idle event that lands while the
    pass runs ends the retry sleep at once: it does not wait the full
    EMPTY_QUEUE_RETRY."""
    passes = []

    def handle():
        passes.append(event)
        if len(passes) == 1:
            if event == "wake":
                rob.wake()
            elif event == "shutdown":
                rob.machine.state(MachineState.SHUTDOWN)
            else:
                rob.machine.request_reschedule()
        return EMPTY_QUEUE_RETRY

    monkeypatch.setattr(rob, "_handle_scheduler_idle", handle)
    rob.rob_state = RobState.ON
    rob.machine.start()
    try:
        rob._watch_state_changed(SchedState.OFF, SchedState.IDLE)
        if event == "wake":
            assert _wait_for(lambda: "start" in rob._fake_scheduler.calls, 2.0)
        elif event == "shutdown":
            rob.machine.join(timeout=2.0)
            assert not rob.machine.is_alive()
        else:
            assert _wait_for(lambda: len(passes) >= 2, 2.0)
    finally:
        rob.machine.state(MachineState.SHUTDOWN)
        rob.machine.join(timeout=5.0)


def test_consecutive_errors_eventually_stop_robobs(rob, chimera_session):
    """A RUN of errors (camera/dome unusable) still stops robobs at the
    configured threshold; an OK in between resets the count."""
    rob["max_consecutive_errors"] = 3
    rob.rob_state = RobState.ON

    def run_once(status):
        _populate_program(rob)
        rob._handle_scheduler_idle()
        cid = (
            chimera_session()
            .query(chimera_model.Program)
            .order_by(chimera_model.Program.id.desc())
            .first()
            .id
        )
        rob._watch_program_begin(cid)
        rob._watch_program_complete(cid, status, "x")

    run_once("ERROR")
    run_once("ERROR")
    assert rob.rob_state == RobState.ON  # 2 < 3, still going
    run_once("OK")
    assert rob._consecutive_errors == 0  # OK reset the streak
    run_once("ERROR")
    run_once("ERROR")
    assert rob.rob_state == RobState.ON
    run_once("ERROR")  # third in a row
    assert rob.rob_state == RobState.OFF


def test_program_begin_writes_observing_log(rob, chimera_session):
    _populate_program(rob)
    rob.rob_state = RobState.ON
    rob._handle_scheduler_idle()
    cprogram = chimera_session().query(chimera_model.Program).one()

    rob._watch_program_begin(cprogram.id)

    session = rob._session()
    entries = session.query(model.ObservingLog).all()
    assert any("Program Started" in entry.action for entry in entries)

    # unknown ids must not blow up
    rob._watch_program_begin(99999)


def test_start_cleans_stale_scheduler_queue(rob, chimera_session):
    """Switching robobs on wipes programs left over in the chimera scheduler
    queue."""
    csession = chimera_session()
    stale = chimera_model.Program(name="STALE", pi="OLD", priority=1)
    stale.actions.append(chimera_model.Expose(frames=1, exptime=1))
    csession.add(stale)
    csession.commit()

    assert rob.start() is True
    csession = chimera_session()
    assert csession.query(chimera_model.Program).count() == 0
    assert csession.query(chimera_model.Action).count() == 0

    # configurable: with the option off the queue is preserved
    rob["clean_scheduler_on_start"] = False
    csession.add(chimera_model.Program(name="KEEP", pi="OLD", priority=1))
    csession.commit()
    rob.start()
    assert chimera_session().query(chimera_model.Program).count() == 1


def test_start_while_already_on_keeps_the_running_queue(rob, chimera_session):
    """A second start() must not wipe the queue: it holds the program the
    executor is running, and deleting its rows kills the scheduler-program
    thread with ObjectDeletedError the moment it touches the next action
    (opd-40 2026-07-26, twice on a focus program that had already begun)."""
    assert rob.start() is True

    csession = chimera_session()
    running = chimera_model.Program(name="RUNNING", pi="ME", priority=1)
    running.actions.append(chimera_model.Expose(frames=1, exptime=1))
    csession.add(running)
    csession.commit()

    assert rob.start() is True

    csession = chimera_session()
    assert csession.query(chimera_model.Program).count() == 1
    assert csession.query(chimera_model.Action).count() == 1
    # a deliberate reset still wipes it
    rob.stop()
    assert chimera_session().query(chimera_model.Program).count() == 0


def test_program_complete_leaves_tracking_to_the_scheduler(rob, chimera_session):
    """robobs must not touch tracking: the stop belongs to the scheduler, which
    issues it inline at program end.  Stopping it from here raced the next
    program's slew and untracked the target it had just acquired."""
    _populate_program(rob)
    rob.rob_state = RobState.ON
    rob._handle_scheduler_idle()
    cprogram = chimera_session().query(chimera_model.Program).one()

    rob._watch_program_begin(cprogram.id)
    rob._watch_program_complete(cprogram.id, "OK")
    time.sleep(0.1)
    assert rob._fake_telescope.calls == []


def _populate_timed_program(controller):
    """A timed (algorithm 2) program with one due occurrence."""
    session = controller._session()
    target = model.Target(name="tgt", target_ra=10.0, target_dec=0.0)
    session.add(target)
    session.commit()
    blockpar = model.BlockPar(bid=1, pid="P01")
    blockpar.sched_algorithm = 2
    session.add(blockpar)
    session.commit()
    block = model.ObsBlock(
        target_id=target.id, blockid=1, pid="P01", block_par_id=blockpar.id
    )
    block.actions.append(model.Expose(frames=1, exptime=1.0))
    session.add(block)
    session.commit()
    program = model.Program(
        target_id=target.id,
        name=target.name,
        priority=1,
        slew_at=controller._site.mjd(),
        pid="P01",
        obsblock_id=block.id,
        blockpar_id=blockpar.id,
    )
    session.add(program)
    session.add(
        model.TimedDB(pid="P01", execute_at=controller._site.mjd(), min_gap=0.0)
    )
    session.commit()
    return program


def test_stop_recovers_handed_but_unrun_programs(rob, chimera_session):
    """A stop wipes the chimera queue, but handed-over programs that never
    RAN must come back: the robobs side had already marked them finished,
    so nothing re-offered them and only a full replan rebuilt the night
    (2026-07-22, twice, 55 programs lost)."""
    _populate_timed_program(rob)
    rob.rob_state = RobState.ON
    assert rob._handle_scheduler_idle() == 0.0

    session = rob._session()
    handed = session.query(model.Program).one()
    assert handed.finished is True
    assert handed.chimera_id is not None
    assert (
        session.query(model.TimedDB)
        .filter(model.TimedDB.scheduled == True)  # noqa: E712
        .count()
        == 1
    )

    rob.stop()

    session = rob._session()
    recovered = session.query(model.Program).one()
    assert recovered.finished is False
    assert recovered.chimera_id is None
    # the timed occurrence the commit consumed is released too
    assert (
        session.query(model.TimedDB)
        .filter(model.TimedDB.scheduled == True)  # noqa: E712
        .count()
        == 0
    )
    assert chimera_session().query(chimera_model.Program).count() == 0

    # and the next start re-offers the same program
    rob.rob_state = RobState.ON
    assert rob._handle_scheduler_idle() == 0.0
    assert chimera_session().query(chimera_model.Program).count() == 1


def test_stop_keeps_completed_programs_finished(rob, chimera_session):
    """Only handed-but-UNRUN programs are recovered: one whose chimera row
    is finished already ran and must stay finished or it would repeat."""
    _populate_timed_program(rob)
    rob.rob_state = RobState.ON
    rob._handle_scheduler_idle()
    csession = chimera_session()
    cprogram = csession.query(chimera_model.Program).one()
    cprogram.status = chimera_model.ProgramStatus.DONE
    csession.commit()

    rob.stop()

    session = rob._session()
    assert session.query(model.Program).one().finished is True


def _populate_skyflat_program(controller):
    """A sky-flat (algorithm 5) program whose block configures R x 9."""
    session = controller._session()
    target = model.Target(name="flat", target_ra=0.0, target_dec=0.0)
    session.add(target)
    session.commit()
    blockpar = model.BlockPar(bid=1, pid="CAL")
    blockpar.sched_algorithm = 5
    session.add(blockpar)
    session.commit()
    block = model.ObsBlock(
        target_id=target.id, blockid=1, pid="CAL", block_par_id=blockpar.id
    )
    block.actions.append(model.AutoFlat(filter="R", frames=9))
    session.add(block)
    session.commit()
    program = model.Program(
        target_id=target.id,
        name="skyflat",
        priority=0,
        slew_at=controller._site.mjd(),
        pid="CAL",
        obsblock_id=block.id,
        blockpar_id=blockpar.id,
    )
    session.add(program)
    session.commit()
    return program


def test_program_complete_ledgers_actual_flat_frames(rob, chimera_session):
    """The skyflat ledger must record what the controller actually TOOK
    (per its expose_complete events): the fallback filter walk switches
    filters mid-set, so the block's configured count is neither the
    filters nor the frames that ran."""
    _populate_skyflat_program(rob)
    rob._site._sun_alt = -10.0  # inside the coarse twilight gate
    rob.rob_state = RobState.ON
    assert rob._handle_scheduler_idle() == 0.0
    cprogram = chimera_session().query(chimera_model.Program).one()

    rob._watch_program_begin(cprogram.id)
    for i in range(3):
        rob._watch_flat_expose_complete("R", i + 1, 10.0, 25000.0)
    for i in range(2):
        rob._watch_flat_expose_complete("CLEAR", i + 4, 5.0, 24000.0)
    rob._watch_program_complete(cprogram.id, "OK")

    session = rob._session()
    ledger = {e.filter: e.frames for e in session.query(model.SkyFlatDB).all()}
    assert ledger == {"R": 3, "CLEAR": 2}

    # counts must not leak into the next program
    assert rob._flat_frames == {}


def test_program_complete_attributes_by_chimera_id(rob, chimera_session):
    """With several programs handed over at once, a completion must credit
    the robobs program it belongs to, not the last one handed. Live on
    2026-07-23 02:21: the first focus completion of the night marked a
    just-handed OPOP block observed instead of the focus."""
    session = rob._session()
    blockpar = model.BlockPar(bid=1, pid="P01")
    blockpar.sched_algorithm = 2
    session.add(blockpar)
    session.commit()
    now = rob._site.mjd()
    for i, ra in enumerate((10.0, 10.5)):
        target = model.Target(name=f"tgt{i}", target_ra=ra, target_dec=0.0)
        session.add(target)
        session.commit()
        block = model.ObsBlock(
            target_id=target.id, blockid=i + 1, pid="P01", block_par_id=blockpar.id
        )
        block.actions.append(model.Expose(frames=1, exptime=1.0))
        session.add(block)
        session.commit()
        session.add(
            model.Program(
                target_id=target.id,
                name=target.name,
                priority=1,
                slew_at=now,
                pid="P01",
                obsblock_id=block.id,
                blockpar_id=blockpar.id,
            )
        )
        session.add(model.TimedDB(pid="P01", execute_at=now + i * 0.0007, min_gap=0.0))
    session.commit()

    rob.rob_state = RobState.ON
    # two programs on the queue at once, e.g. one kept across a stop and start
    rob._pending_handover = lambda csession: None
    assert rob._handle_scheduler_idle() == 0.0
    assert rob._handle_scheduler_idle() == 0.0
    assert len(rob._handed) == 2

    csession = chimera_session()
    first = (
        csession.query(chimera_model.Program).order_by(chimera_model.Program.id).first()
    )
    rob._watch_program_begin(first.id)
    rob._watch_program_complete(first.id, "OK")

    session = rob._session()
    occurrences = session.query(model.TimedDB).order_by(model.TimedDB.execute_at).all()
    # the FIRST program's occurrence is done; the still-queued one is not
    assert occurrences[0].finished is True
    assert occurrences[0].observed_at > 0
    assert occurrences[1].finished is False
    assert len(rob._handed) == 1


def test_queue_clean_clears_every_stale_link(rob, chimera_session):
    """sqlite reuses program ids once the queue table empties, so a link
    surviving a wipe can match a NEW queue's ids: the recovery then
    un-finishes a program that RAN (8 recovered vs 7 removed, 2026-07-23
    02:39 - a completed focus went back into the pool). After a clean, no
    robobs program may keep a chimera_id."""
    _populate_timed_program(rob)
    rob.rob_state = RobState.ON
    assert rob._handle_scheduler_idle() == 0.0
    csession = chimera_session()
    cprogram = csession.query(chimera_model.Program).one()
    rob._watch_program_begin(cprogram.id)
    rob._watch_program_complete(cprogram.id, "OK")
    # the chimera scheduler's own bookkeeping on success
    cprogram.status = chimera_model.ProgramStatus.DONE
    csession.commit()

    session = rob._session()
    ran = session.query(model.Program).one()
    assert ran.finished is True
    assert ran.chimera_id is not None  # the link survives completion

    rob.stop()

    session = rob._session()
    ran = session.query(model.Program).one()
    assert ran.finished is True, "a program that ran was spuriously recovered"
    assert ran.chimera_id is None, "stale link survived the queue wipe"


def test_queue_clean_keeps_the_program_the_scheduler_is_running(rob, chimera_session):
    """Deleting the row of the program being executed kills the
    scheduler-program thread (ObjectDeletedError as it logs the abort it
    just handled - every operator lock during a program, opd-40
    2026-07-28) and frees its rowid for the next handover, which is how a
    completion ends up credited to a different target."""
    _populate_timed_program(rob)
    rob.rob_state = RobState.ON
    assert rob._handle_scheduler_idle() == 0.0
    cprogram = chimera_session().query(chimera_model.Program).one()
    rob._watch_program_begin(cprogram.id)
    rob._fake_scheduler.running_program = {"id": cprogram.id, "name": cprogram.name}

    rob.stop()

    csession = chimera_session()
    assert csession.query(chimera_model.Program).count() == 1, (
        "the running program's row was deleted under the executor"
    )
    # and the robobs side keeps the link, so the completion still lands
    session = rob._session()
    handed = session.query(model.Program).one()
    assert handed.chimera_id == cprogram.id
    assert rob._handed  # the in-memory record survives too

    # once it is no longer running, the next clean removes it as usual
    rob._fake_scheduler.running_program = None
    rob.stop()
    assert chimera_session().query(chimera_model.Program).count() == 0


def test_an_aborted_program_is_recovered_instead_of_being_lost(rob, chimera_session):
    """An abort is an operator decision, not a program failure: it must not
    count towards max_consecutive_errors, and the program - which never
    ran - must come back on offer instead of staying finished with a dead
    chimera link (2026-07-26: BRUCH's 3.4 h block consumed without a
    single frame)."""
    _populate_timed_program(rob)
    rob.rob_state = RobState.ON
    assert rob._handle_scheduler_idle() == 0.0
    cprogram = chimera_session().query(chimera_model.Program).one()
    rob._watch_program_begin(cprogram.id)

    rob._watch_program_complete(cprogram.id, "ABORTED", "Aborted by user.")

    assert rob._consecutive_errors == 0
    assert not rob._handed
    # its row leaves the queue, so a scheduler start() does not run it again
    assert chimera_session().query(chimera_model.Program).count() == 0
    # the handover is still open, so the next queue clean re-offers it
    rob.stop()
    session = rob._session()
    recovered = session.query(model.Program).one()
    assert recovered.finished is False
    assert recovered.handed_at is None
    assert (
        session.query(model.TimedDB)
        .filter(model.TimedDB.scheduled == True)  # noqa: E712
        .count()
        == 0
    )


def test_a_completion_for_a_program_that_never_started_is_not_credited(
    rob, chimera_session
):
    """The rowid-reuse misattribution (2026-07-26): a hand-loaded bias run
    was executing when robobs wiped the queue, sqlite handed its freed id
    to the eta Car program handed over 1 s later, and the bias run's
    completion marked eta Car observed - `observinglog`, `obsblock` and
    all - without the telescope ever pointing at it."""
    _populate_timed_program(rob)
    rob.rob_state = RobState.ON
    assert rob._handle_scheduler_idle() == 0.0
    cprogram = chimera_session().query(chimera_model.Program).one()

    # the completion of the program that HELD this id before, arriving for a
    # program that never emitted program_begin
    rob._watch_program_complete(cprogram.id, "OK")

    session = rob._session()
    assert session.query(model.ObsBlock).one().observed is False
    assert session.query(model.TimedDB).one().finished is False, (
        "the occurrence was consumed by another program's completion"
    )
    assert rob._handed, "the program is still queued and must stay handed"


def test_a_program_dropped_before_it_ran_goes_back_on_offer(rob, chimera_session):
    """Same guard, the other shape: the scheduler finished the program
    without executing it ('Program not valid anymore'), so its row is gone
    from the queue. Crediting it would record an observation that never
    happened; the program must be re-offered instead."""
    _populate_timed_program(rob)
    rob.rob_state = RobState.ON
    assert rob._handle_scheduler_idle() == 0.0
    csession = chimera_session()
    cprogram = csession.query(chimera_model.Program).one()
    program_id = cprogram.id
    csession.delete(cprogram)
    csession.commit()

    rob._watch_program_complete(program_id, "OK")

    session = rob._session()
    program = session.query(model.Program).one()
    assert session.query(model.ObsBlock).one().observed is False
    assert program.finished is False
    assert program.handed_at is None
    assert (
        session.query(model.TimedDB)
        .filter(model.TimedDB.scheduled == True)  # noqa: E712
        .count()
        == 0
    ), "the occurrence must be released with the program"
    assert not rob._handed


def test_stop_recovers_a_handed_program_whose_chimera_row_vanished(
    rob, chimera_session
):
    """`finished` doubles as the handed marker, so a handed-but-unrun
    program whose chimera row was wiped (a `chimera-sched --new`, a queue
    rebuild) used to be left finished=1, chimera_id=NULL and never offered
    again: BRUCH and four focus runs died that way on 2026-07-26, with the
    night logging 'No program found' for 50 minutes."""
    _populate_timed_program(rob)
    rob.rob_state = RobState.ON
    assert rob._handle_scheduler_idle() == 0.0
    # somebody rebuilt scheduler.db underneath us
    csession = chimera_session()
    for program in csession.query(chimera_model.Program).all():
        csession.delete(program)
    csession.commit()
    rob._handed.clear()  # as a robobs restart would leave it

    rob.stop()

    session = rob._session()
    recovered = session.query(model.Program).one()
    assert recovered.finished is False, "handed-but-unrun program lost for good"
    assert recovered.chimera_id is None
    assert recovered.handed_at is None
    assert (
        session.query(model.TimedDB)
        .filter(model.TimedDB.scheduled == True)  # noqa: E712
        .count()
        == 0
    )


def _populate_timesequence_program(controller, slew_at):
    """A monitoring (TIMESEQUENCE) program, whose start time is not pinned."""
    session = controller._session()
    target = model.Target(name="WASP-145A", target_ra=10.0, target_dec=0.0)
    session.add(target)
    session.commit()
    blockpar = model.BlockPar(bid=1, pid="EXOPL")
    blockpar.sched_algorithm = 4  # TIMESEQUENCE
    session.add(blockpar)
    session.commit()
    block = model.ObsBlock(
        target_id=target.id, blockid=1, pid="EXOPL", block_par_id=blockpar.id
    )
    block.actions.append(model.Expose(frames=1, exptime=1.0))
    session.add(block)
    session.commit()
    program = model.Program(
        target_id=target.id,
        name=target.name,
        priority=25,
        slew_at=slew_at,
        pid="EXOPL",
        obsblock_id=block.id,
        blockpar_id=blockpar.id,
    )
    session.add(program)
    session.commit()
    return program


def test_unpinned_program_is_queued_without_a_start_at_when_due(rob, chimera_session):
    """A monitoring visit runs as soon as the telescope is free: no start_at,
    so the scheduler cannot hold it for a slot time computed from an
    estimated block length (opd-40 2026-07-27: 8.6 min idle per 25 min slot)."""
    _populate_timesequence_program(rob, slew_at=rob._site.mjd() - 0.01)  # overdue
    rob.rob_state = RobState.ON

    assert rob._handle_scheduler_idle() == 0.0

    cprogram = chimera_session().query(chimera_model.Program).one()
    assert cprogram.name == "WASP-145A"
    assert not cprogram.start_at  # chimera's "no constraint" sentinel


def test_a_monitoring_visit_with_a_future_slot_is_pulled_forward(rob, chimera_session):
    """The point of the pair (timed_constraint=False + pin_start_time=False):
    the engine re-times the visit to the earliest instant that passes the
    conditions, so it is queued NOW rather than at its nominal slot. Under
    the half-fix this idled for slot_len minus the block duration - 337 s on
    opd-40 2026-07-28."""
    _populate_timesequence_program(rob, slew_at=rob._site.mjd() + 600.0 / 86400.0)
    rob.rob_state = RobState.ON

    assert rob._handle_scheduler_idle() == 0.0

    cprogram = chimera_session().query(chimera_model.Program).one()
    assert cprogram.name == "WASP-145A"
    assert not cprogram.start_at  # and chimera will not hold it either


def test_an_unpinned_program_the_engine_could_not_re_time_is_not_queued_early(
    rob, chimera_session, monkeypatch
):
    """The guard still matters when the engine leaves slew_at in the future
    (nothing observable earlier): queueing then would start a block whose
    conditions were only checked for the later time, because without a
    start_at the scheduler runs it the moment it is queued."""
    program = _populate_timesequence_program(rob, slew_at=rob._site.mjd())
    session = rob._session()
    row = (
        session.merge(program),
        session.query(model.BlockPar).one(),
        session.query(model.ObsBlock).one(),
        session.query(model.Target).one(),
    )
    # the engine hands back a program it did NOT manage to pull earlier
    row[0].slew_at = rob._site.mjd() + 120.0 / 86400.0
    monkeypatch.setattr(rob.engine, "reschedule", lambda *a, **k: row)
    rob.rob_state = RobState.ON

    delay = rob._handle_scheduler_idle()

    assert delay == pytest.approx(120.0, abs=5.0)
    assert chimera_session().query(chimera_model.Program).count() == 0
    assert not rob._handed


def test_pinned_program_is_still_queued_early_with_its_start_at(rob, chimera_session):
    """The unpinned path must not change the ordinary one: a timed program
    is handed over ahead of time and held by the scheduler's start_at."""
    slew_at = rob._site.mjd() + 900.0 / 86400.0
    _populate_program(rob, slew_at=slew_at)
    rob.rob_state = RobState.ON

    assert rob._handle_scheduler_idle() == 0.0

    cprogram = chimera_session().query(chimera_model.Program).one()
    assert cprogram.start_at == pytest.approx(slew_at)


def test_a_program_from_a_finished_night_is_expired_not_observed(rob, chimera_session):
    """A queue left from an earlier night must not open tonight.

    Left in the queue - a project make_queue skipped, or a planning run that
    failed part way - a stale program stays eligible forever: unpinned it
    reaches the chimera scheduler with start_at 0.0, which reads as "ready
    now", so it wins any instant when nothing else is due yet. On opd-40
    2026-07-30 seventeen RUP147 programs left from 07-29 opened the night at
    21:58:40 ahead of ETACAR and BRUCH, whose start_at was twenty seconds
    away - and RUP147 is the LOWEST priority in the ladder.
    """
    yesterday = rob._site.mjd() - 1.0  # same slot, one night ago
    _populate_program(rob, slew_at=yesterday)
    rob.rob_state = RobState.ON

    rob._handle_scheduler_idle()
    assert not rob._handed, "a program from a finished night was handed over"

    session = rob._session()
    assert all(p.finished for p in session.query(model.Program)), (
        "the stale program should be expired, not left to win the next slot"
    )


def test_an_unscheduled_program_is_never_stale(rob, chimera_session):
    """slew_at 0 is the 'no constraint' sentinel, not a date in 1858."""
    _populate_program(rob, slew_at=0.0)
    rob.rob_state = RobState.ON

    rob._handle_scheduler_idle()
    assert rob._handed, "an unpinned program was mistaken for a stale one"


class _ConfigSite(dict):
    """A site proxy as far as its config goes: ``site["time_speedup"]``."""


def test_site_adapter_reads_the_speedup():
    from chimera_robobs.scheduling.siteadapter import SiteAdapter

    assert SiteAdapter(_ConfigSite(time_speedup=10.0)).speedup() == 10.0
    assert SiteAdapter(_ConfigSite(time_speedup=1.0)).speedup() == 1.0


def test_waits_on_a_fast_site_clock_are_shortened(rob, monkeypatch):
    """At 10x, the 300 s empty-queue back-off sleeps 30 wall seconds."""
    assert rob._wall_seconds(EMPTY_QUEUE_RETRY) == EMPTY_QUEUE_RETRY  # a real night
    rob._site.speedup = lambda: 10.0
    assert rob._wall_seconds(EMPTY_QUEUE_RETRY) == EMPTY_QUEUE_RETRY / 10

    slept = []
    original = rob.machine._sleep

    def record(timeout=None, **kwargs):
        if timeout is not None:
            slept.append(timeout)
        original(timeout=0.01 if timeout is not None else None, **kwargs)

    monkeypatch.setattr(rob.machine, "_sleep", record)
    rob.rob_state = RobState.ON
    rob.machine.start()
    try:
        rob._watch_state_changed(SchedState.OFF, SchedState.IDLE)
        assert _wait_for(lambda: rob._no_program_on_queue)
        rob._watch_state_changed(SchedState.OFF, SchedState.IDLE)
        assert _wait_for(lambda: bool(slept))
        assert slept[0] == EMPTY_QUEUE_RETRY / 10
    finally:
        rob.machine.state(MachineState.SHUTDOWN)
        rob.machine.join(timeout=5.0)


def _hand_over_and_begin(rob, chimera_session):
    """Hand one program over and let it begin: the row RUNNING and the
    scheduler naming it as its current program."""
    _populate_program(rob)
    assert rob._handle_scheduler_idle() == 0.0
    csession = chimera_session()
    cprogram = csession.query(chimera_model.Program).one()
    cprogram.status = chimera_model.ProgramStatus.RUNNING
    csession.commit()
    rob._watch_program_begin(cprogram.id)
    rob._fake_scheduler.running_program = {"id": cprogram.id}
    return cprogram.id


def test_abort_stops_the_program_and_goes_on_with_the_next(rob, chimera_session):
    rob.rob_state = RobState.ON
    cid = _hand_over_and_begin(rob, chimera_session)

    assert rob.abort("tracking stopped: ERROR") is True
    assert rob._fake_scheduler.calls.count("stop") == 1
    assert rob.state().endswith("last_abort=tracking stopped: ERROR")

    # a second call while the stop runs does not stop the scheduler again
    assert rob.abort("tracking stopped: ERROR") is True
    assert rob._fake_scheduler.calls.count("stop") == 1

    # the scheduler aborts the program
    csession = chimera_session()
    csession.get(
        chimera_model.Program, cid
    ).status = chimera_model.ProgramStatus.ABORTED
    csession.commit()
    rob._watch_program_complete(cid, SchedulerStatus.ABORTED, "Aborted by user.")

    entries = [entry.action for entry in rob._session().query(model.ObservingLog)]
    assert "ROBOBS: Program End with status ABORTED(tracking stopped: ERROR)" in (
        entries
    )
    # an abort, not an error, and robobs asks for its next program
    assert rob._consecutive_errors == 0
    assert not rob._handed
    assert rob.machine.state() == MachineState.START

    # the scheduler still names the aborted program, which has ended
    assert rob.abort("tracking stopped: ERROR") is False
    assert rob._fake_scheduler.calls.count("stop") == 1


def test_abort_with_no_program_running_does_nothing(rob, chimera_session):
    rob.rob_state = RobState.ON
    assert rob.abort("tracking stopped: ERROR") is False
    assert "stop" not in rob._fake_scheduler.calls
    assert rob.state() == "robstate=ON machine=OFF"


def test_abort_of_a_program_robobs_did_not_hand_over(rob, chimera_session):
    """The program stops, but robobs does not start the scheduler again: its
    next start would run the aborted row once more."""
    rob.rob_state = RobState.ON
    csession = chimera_session()
    manual = chimera_model.Program(name="MANUAL", pi="OP", priority=1)
    manual.status = chimera_model.ProgramStatus.RUNNING
    csession.add(manual)
    csession.commit()
    rob._fake_scheduler.running_program = {"id": manual.id}

    assert rob.abort("tracking stopped: ERROR") is True
    assert rob._fake_scheduler.calls.count("stop") == 1

    rob._watch_program_complete(manual.id, SchedulerStatus.ABORTED, "Aborted by user.")
    assert rob.machine.state() == MachineState.OFF
