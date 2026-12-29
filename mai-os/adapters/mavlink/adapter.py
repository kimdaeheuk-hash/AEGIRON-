"""MAVLinkAdapter: ArduPilot vehicles (SITL or real) seen through the platform-adapter contract.

One connection and one worker thread per vehicle (pymavlink blocks). The thread
  * turns telemetry into Observations (see telemetry.py) and queues them for the runtime,
  * runs commands: ASSIGN_TASK/CANCEL_TASK change the planned lanes and the whole mission is
    uploaded again (MISSION_COUNT -> MISSION_REQUEST_INT -> MISSION_ITEM_INT -> MISSION_ACK);
    HOLD, RETURN_HOME and RESUME change the flight mode; SET_REPORT_INTERVAL the data rate.
    ArduSub has no return mode, so a sub gets its way home as a mission: straight up or down to
    the ordered depth first (a slanted path could meet a rising seabed), then level to its home
    position, where it stays. The lanes are loaded again by RESUME.
A command is acknowledged to the core (an `ack` observation) only when the vehicle confirmed it.
One that the vehicle refused is reported as FAILED with the reason. One that was interrupted by a
broken or silent link is tried again when the vehicle is heard, until it expires.

Safety: the adapter never arms a vehicle or starts a mission unless that vehicle is configured
with auto_start, or a RESUME or RETURN_HOME was approved that says so (params: arm). Even then
an ordered HOLD or RETURN_HOME stands: a changed plan is uploaded but not started until a RESUME
or someone switching the vehicle to AUTO. Cancelling a lane never starts a vehicle.
Re-uploading a mission restarts the lane that was in progress.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import queue
import threading
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

from adapters.mavlink.geo import LocalFrame
from adapters.mavlink.mission import MissionItem, MissionPlan, build_items, build_way_home
from adapters.mavlink.telemetry import Row, Telemetry
from maios.clock import Clock
from maios.integration import Capabilities, DeliveryResult
from maios.schema.models import AssetKind, Command, Observation

log = logging.getLogger("maios.mavlink")

HEARTBEAT_TIMEOUT_S = 5.0  # no heartbeat for this long = link down
SILENT_S = 2.5  # heartbeats come every second: after this the link is in doubt
STEP_TIMEOUT_S = 1.0  # wait for one reply of a protocol exchange
EXCHANGE_TRIES = 4  # attempts for one request/reply exchange
SETTLE_TIMEOUT_S = 3.0  # an accepted mode or arm change shows in a heartbeat within this time
REOPEN_DELAY_S = 1.0  # pause before opening a lost or refused connection again
GCS_SYSTEM_ID = 255
DISARMED = "the vehicle is disarmed, and the order does not say to arm it"
HOME_KEPT_M = 2.0
FS_PARAM = "FS_GCS_ENABLE"  # ArduSub: what it does when it loses the ground station
FS_WARN_ONLY, FS_DISARM = 1, 2
KEEP_FAILURES = 100
HOLD_MODES = ("HOLD", "POSHOLD")  # Rover, Sub: the first one the vehicle has is used


@dataclass(frozen=True)
class VehicleConfig:
    asset_id: str
    kind: AssetKind
    connection: str  # e.g. udpin:0.0.0.0:14550, tcp:127.0.0.1:5760, /dev/ttyUSB0
    system_id: int = 1
    component_id: int = 1
    alt_m: float = 0.0  # waypoint altitude relative to home (negative = depth for a sub)
    return_depth_m: float | None = None  # a sub comes home at this depth unless told otherwise
    keep_going_without_link: bool = False  # sub: sets FS_GCS_ENABLE so that it does not disarm
    nav_sigma_m: float = 3.0  # 1-sigma horizontal position error of the vehicle's own fix
    auto_start: bool = False  # arm and switch to AUTO after a mission upload


STOP_COMMANDS = ("HOLD", "RETURN_HOME")  # done before everything else that is waiting
PLAN_COMMANDS = ("ASSIGN_TASK", "CANCEL_TASK")
ConnectionFactory = Callable[[VehicleConfig], Any]


def _default_factory(cfg: VehicleConfig) -> Any:
    from pymavlink import mavutil

    return mavutil.mavlink_connection(
        cfg.connection, source_system=GCS_SYSTEM_ID, autoreconnect=True, retries=1
    )


class _Link:
    """One vehicle. Everything below `run` happens on the link's own thread."""

    def __init__(
        self,
        cfg: VehicleConfig,
        frame: LocalFrame,
        clock: Clock,
        out: queue.SimpleQueue[Observation],
        factory: ConnectionFactory,
    ) -> None:
        self.cfg = cfg
        self.clock = clock
        self.out = out
        self.conn: Any = None  # opened by the link's thread, reopened when it breaks
        self._factory = factory
        self.frame = frame
        self.tel = Telemetry(cfg.kind, frame, cfg.nav_sigma_m)
        self.plan = MissionPlan()
        self.jobs: queue.SimpleQueue[Command] = queue.SimpleQueue()
        self._todo: list[Command] = []  # taken from jobs, neither confirmed nor refused yet
        self.last_heartbeat: float | None = None
        self.failures: deque[str] = deque(maxlen=KEEP_FAILURES)
        self.problems: queue.SimpleQueue[str] = queue.SimpleQueue()  # for the operator
        self._stop_ordered = False  # HOLD or RETURN_HOME: stands until someone selects AUTO
        self._link_loss: int | None = None  # the vehicle's FS_GCS_ENABLE, once it told us
        self._link_loss_sets = 0
        self._link_loss_told = False
        self._off_lane = False  # an ordered return took it away from the lane it was on
        self._last_text = ""  # latest STATUSTEXT from the vehicle (pre-arm reasons)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self.run, name=f"mav-{cfg.asset_id}", daemon=True)
        self._next_gcs_heartbeat = 0.0
        self._next_launch_ask = 0.0

    # --- control from outside ----------------------------------------------------------
    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=3.0)
        self._close()

    def _close(self) -> None:
        conn, self.conn = self.conn, None
        with contextlib.suppress(Exception):
            conn.close()

    def alive(self) -> bool:
        hb = self.last_heartbeat
        return hb is not None and self.clock.now() - hb <= HEARTBEAT_TIMEOUT_S

    # --- the thread --------------------------------------------------------------------
    def run(self) -> None:
        """A TCP vehicle that restarts or is not there yet must not end the link: keep trying."""
        last_error = ""
        while not self._stop.is_set():
            try:
                self._drop_expired()  # also while there is no connection
                if self.conn is None:
                    self.conn = self._factory(self.cfg)
                    last_error = ""
                self._send_gcs_heartbeat()
                self._run_jobs()
                self._learn_launch()
                self._watch_return()
                self._pump(0.1)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                if error != last_error:  # once per outage, not once per attempt
                    last_error = error
                    expected = isinstance(exc, OSError)
                    log.warning("%s: link lost", self.cfg.asset_id, exc_info=not expected)
                    self._problem(f"link lost: {error}")
                self._close()
                self.last_heartbeat = None  # not reachable until it is heard again
                self._stop.wait(REOPEN_DELAY_S)

    def _send_gcs_heartbeat(self) -> None:
        now = time.monotonic()
        if now >= self._next_gcs_heartbeat:
            self._next_gcs_heartbeat = now + 1.0
            from pymavlink import mavutil

            m = mavutil.mavlink
            self.conn.mav.heartbeat_send(m.MAV_TYPE_GCS, m.MAV_AUTOPILOT_INVALID, 0, 0, 0)

    def _pump(self, timeout: float) -> Any | None:
        msg = self.conn.recv_match(blocking=True, timeout=timeout)
        if msg is None or msg.get_type() == "BAD_DATA":
            return None
        if msg.get_srcSystem() != self.cfg.system_id:
            return None
        if msg.get_srcComponent() != self.cfg.component_id:
            return None  # a gimbal or companion computer: its heartbeat is not the autopilot's
        self._on_message(msg)
        return msg

    def _wait(self, types: set[str], timeout: float) -> Any | None:
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0 and not self._stop.is_set():
            self._send_gcs_heartbeat()  # a slow exchange must not look like a lost ground station
            msg = self._pump(min(left, 0.2))
            if msg is not None and msg.get_type() in types:
                return msg
        return None

    def _on_message(self, msg: Any) -> None:
        t = self.clock.now()
        if msg.get_type() == "STATUSTEXT":
            self._last_text = str(msg.text).strip()
        if msg.get_type() == "HEARTBEAT":
            first_or_back = not self.alive()
            self.last_heartbeat = t
            if first_or_back:
                self._request_streams()
                self._link_loss, self._link_loss_sets = None, 0  # it may have been restarted
            self._ask_link_loss()
        if msg.get_type() == "PARAM_VALUE" and msg.param_id == FS_PARAM:
            self._on_link_loss(int(msg.param_value))
        was_auto = self.tel.mode == "AUTO"
        for kind, value, sigma in self.tel.on_message(msg, t):
            self._emit(kind, value, sigma, t)
        if self.tel.mode == "AUTO" and not was_auto and not self.tel.home_mission:
            self._stop_ordered = False  # someone started it again

    def _emit(
        self, kind: str, value: dict[str, float | str], sigma: dict[str, float], t: float
    ) -> None:
        self.out.put(
            Observation(
                obs_id=uuid.uuid4(),
                asset_id=self.cfg.asset_id,
                kind=kind,
                value=value,
                sigma=sigma,
                t_observed=t,
                t_received=t,
                source="mavlink",
            )
        )

    def _ack(self, cmd: Command) -> None:
        t = self.clock.now()
        self._emit("ack", {"command_id": str(cmd.command_id)}, {}, t)
        self._forget(cmd)

    def _refuse(self, cmd: Command, reason: str, result: str = "FAILED") -> None:
        """Tell the core that this command will not be carried out, and why."""
        self._fail(f"{cmd.type} {str(cmd.command_id)[:8]}: {reason}")
        value: dict[str, float | str] = {
            "command_id": str(cmd.command_id),
            "result": result,
            "reason": reason,
        }
        self._emit("ack", value, {}, self.clock.now())
        self._forget(cmd)

    def _forget(self, cmd: Command) -> None:
        self._todo = [c for c in self._todo if c.command_id != cmd.command_id]

    # --- commands ----------------------------------------------------------------------
    def _silent(self) -> bool:
        hb = self.last_heartbeat
        return hb is None or self.clock.now() - hb > SILENT_S

    def _take_jobs(self) -> None:
        with contextlib.suppress(queue.Empty):
            while True:
                new = self.jobs.get_nowait()
                if new.type in STOP_COMMANDS:  # a resume given before this stop is void
                    for old in [c for c in self._todo if c.type == "RESUME"]:
                        self._refuse(old, "a newer stop order came in")
                self._todo.append(new)
        self._todo.sort(key=lambda c: c.type not in STOP_COMMANDS)  # stable: stops come first

    def _drop_expired(self) -> None:
        self._take_jobs()
        now = self.clock.now()
        for cmd in [c for c in self._todo if now > c.expires_t]:
            self._refuse(cmd, "expired before the vehicle confirmed it", "EXPIRED")

    def _run_jobs(self) -> None:
        """Work through _todo in order. A command leaves it only when it was confirmed or refused,
        so one that is interrupted by a broken link is still there afterwards."""
        while self._todo and not self._silent() and not self._stop.is_set():
            group = self._todo[:1]
            if group[0].type in PLAN_COMMANDS:  # neighbouring plan changes are uploaded together
                n = 1
                while n < len(self._todo) and self._todo[n].type in PLAN_COMMANDS:
                    n += 1
                group = self._todo[:n]
            try:
                if group[0].type in PLAN_COMMANDS:
                    self._flush_plan(group)
                else:
                    self._run_simple(group[0])
            except OSError:
                raise  # the connection broke: again after the reconnect
            except Exception as exc:  # e.g. bad parameters: trying again would not help
                log.exception("%s: command failed", self.cfg.asset_id)
                for cmd in group:
                    self._refuse(cmd, f"{type(exc).__name__}: {exc}")
            self._take_jobs()  # a stop may have come in meanwhile

    def _refuse_unless_silent(self, group: list[Command], reason: str) -> None:
        """No answer because the vehicle went quiet is not a refusal: keep those for later."""
        if self._silent():
            self._fail(f"{reason}: no answer, will try again")
            return
        for cmd in group:
            self._refuse(cmd, reason)

    def _flush_plan(self, batch: list[Command]) -> None:
        new_work = False
        plan = MissionPlan([x for x in self.plan.lanes if x[0] not in self.tel.done])
        for cmd in batch:
            tid = str(cmd.params["task_id"])
            if cmd.type == "ASSIGN_TASK":
                if tid not in self.tel.done:
                    new_work = True
                    plan.add(tid, [(float(p[0]), float(p[1])) for p in cmd.params["lane"]])
            else:
                plan.remove(tid)
        if self.tel.home_mission:  # do not disturb the way home: RESUME loads the lanes
            self.plan = plan
            self.tel.set_plan(plan)
            self._emit_progress()
            for cmd in list(batch):
                self._ack(cmd)
            if new_work:
                self._problem("new lanes are kept here: they are loaded when the vehicle resumes")
            return
        # ArduPilot keeps its current item number across an upload, which would point at the wrong
        # lane of the new mission. So a running vehicle holds, and resumes at the first item.
        running = self.tel.armed and self.tel.mode == "AUTO"
        if running and not self._hold():
            self._refuse_unless_silent(
                batch, "mission not changed: the running vehicle did not accept a hold mode"
            )
            return
        if self._upload(plan):
            self._set_plan(plan)
            self._emit_progress()
            if plan.lanes:
                self.conn.mav.mission_set_current_send(self.cfg.system_id, self.cfg.component_id, 1)
            for cmd in list(batch):  # the vehicle has the plan, whatever happens to the start
                self._ack(cmd)
            if plan.lanes:
                self._start_after_upload(running, new_work)
        else:
            held = "; the vehicle holds" if running else ""
            self._refuse_unless_silent(batch, f"mission upload failed{held}")

    def _start_after_upload(self, running: bool, new_work: bool) -> None:
        if self._stop_ordered:
            if new_work:
                self._problem("new lanes are loaded, but the ordered stop stands: not started")
        elif running:
            if not self._set_mode("AUTO"):
                self._problem("the vehicle holds: it did not go back to AUTO")
        elif self.cfg.auto_start and new_work and (why := self._auto_start()):
            self._problem(f"auto_start: {why}")

    def _run_simple(self, cmd: Command) -> None:
        ok = False
        if cmd.type == "HOLD":
            self._stop_ordered = True
            ok = self._hold()
        elif cmd.type == "RETURN_HOME":
            self._stop_ordered = True
            depth = cmd.params.get("depth_m", self.cfg.return_depth_m)
            arm = bool(cmd.params.get("arm"))
            if why := self._return_home(None if depth is None else float(depth), arm):
                self._refuse_unless_silent([cmd], why)
                return
            ok = True
        elif cmd.type == "RESUME":
            if why := self._resume(bool(cmd.params.get("arm"))):
                self._stop_ordered = True
                self._refuse_unless_silent([cmd], why)
                return
            ok = True
        elif cmd.type == "SET_REPORT_INTERVAL":
            self.tel.report_interval_s = max(float(cmd.params["seconds"]), 0.1)
            self._request_streams()
            ok = True
        if ok:
            self._ack(cmd)
        else:
            self._refuse_unless_silent([cmd], f"{cmd.type} was not accepted")

    # --- return and resume: each returns why it did not work, or "" ---------------------
    def _return_home(self, depth_m: float | None, arm: bool) -> str:
        is_sub = "RTL" not in (self.conn.mode_mapping() or {})
        if is_sub and depth_m is None:
            return "no depth was given for the way home"
        was_armed = self.tel.armed
        if not was_armed and self.tel.launch is None and (arm or self.cfg.auto_start):
            return "it is not known where this vehicle was launched; it was not armed"
        if is_sub and not self._hold():  # it must be still while its mission is replaced
            return "the vehicle did not accept a hold mode"
        if why := self._ensure_armed(arm):
            return why
        if not is_sub:
            if self._set_mode("RTL"):
                self._request_home()  # only to see the arrival
            else:
                why = "RETURN_HOME was not accepted"
        elif not self._request_home() or self.tel.last_geo is None:
            why = "the vehicle did not tell its home position; it holds"
        else:
            why = self._start_way_home(-abs(depth_m or 0.0))
        if why:
            if not was_armed:
                self._disarm()
            return why
        self._off_lane = True
        self._emit_progress()
        return ""

    def _start_way_home(self, alt_m: float) -> str:
        """Both legs go to the vehicle as a mission, so it needs no link to finish them."""
        home, here = self.tel.home_geo, self.tel.last_geo
        assert home is not None and here is not None
        self.tel.home_mission = True  # from now on nobody knows that the lanes are on board
        self.tel.home_alt_m = alt_m
        if not self._send_items(build_way_home(here, home, alt_m)):
            return "the vehicle did not accept the way home; it holds"
        self.conn.mav.mission_set_current_send(self.cfg.system_id, self.cfg.component_id, 1)
        if not self._set_mode("AUTO"):
            held = "it holds" if self._hold() else "it did not accept a hold mode either"
            return f"the vehicle did not start the way home; {held}"
        return ""

    def _learn_launch(self) -> None:
        now = time.monotonic()
        if self.tel.armed and self.tel.launch is None and now >= self._next_launch_ask:
            self._next_launch_ask = now + 1.0
            self._send_home_request()  # telemetry takes the answer

    def _watch_return(self) -> None:
        if self.tel.going_home() and not self.tel.arrived and self.tel.at_home():
            self.tel.arrived = True
            self._emit_progress()

    def _resume(self, arm: bool) -> str:
        if self.tel.mode == "AUTO" and self.tel.armed and not self.tel.home_mission:
            return ""
        pending = [t for t in self.plan.task_ids() if t not in self.tel.done]
        if not pending:
            return "no unfinished lane on the vehicle"
        may_arm = arm or self.cfg.auto_start
        if not self.tel.armed and not may_arm:
            return DISARMED
        m = self.conn.mav
        if self.tel.home_mission:  # the way home took the place of the lanes
            if self.tel.mode == "AUTO" and not self._hold():
                return "the vehicle did not accept a hold mode"
            plan = MissionPlan([x for x in self.plan.lanes if x[0] in pending])
            if not self._upload(plan):
                return "the lanes could not be loaded again"
            self._set_plan(plan)
            m.mission_set_current_send(self.cfg.system_id, self.cfg.component_id, 1)
        elif self._off_lane:
            # going on to the lane's next waypoint would leave a gap in the survey
            at = self.plan.locate(self.tel.current_seq)
            lane = at[0] if at is not None and at[0] in pending else pending[0]
            seq = self.plan.first_seq(lane)
            m.mission_set_current_send(self.cfg.system_id, self.cfg.component_id, seq)
            if not self._settled(lambda: self.tel.current_seq == seq):
                return "the vehicle did not go back to the start of its lane"
        self._stop_ordered = False
        if not self.tel.armed:
            why = self._auto_start()
        else:
            why = "" if self._set_mode("AUTO") else "the vehicle did not accept AUTO mode"
        if not why:
            self._off_lane = False
        return why

    def _set_plan(self, plan: MissionPlan) -> None:
        """The vehicle has these lanes, and nothing else, as its mission."""
        self.plan = plan
        self.tel.set_plan(plan)
        self.tel.home_mission = False

    def _ensure_armed(self, allowed: bool) -> str:
        """A vehicle that is armed again out at sea gets its launch site back as its home."""
        if self.tel.armed:
            return ""
        if not (allowed or self.cfg.auto_start):
            return DISARMED
        if self.tel.mode not in HOLD_MODES:
            self._hold()
        launch = self.tel.launch
        self._last_text = ""
        self.tel.keep_launch = launch is not None
        try:
            armed = self._arm()
        finally:
            self.tel.keep_launch = False
        if armed:
            if launch is None or self._restore_home(launch):
                return ""
            self._disarm()
            return "the vehicle did not keep its home position; it was disarmed again"
        self._wait(set(), 0.4)  # the reason (STATUSTEXT) can trail the refusal
        return f"the vehicle refused to arm{f': {self._last_text}' if self._last_text else ''}"

    def _restore_home(self, launch: tuple[float, float, float]) -> bool:
        from pymavlink import mavutil

        m = mavutil.mavlink
        lat, lon, amsl_m = launch
        ok: bool | None = None
        for _ in range(EXCHANGE_TRIES):
            self.conn.mav.command_int_send(
                self.cfg.system_id, self.cfg.component_id, m.MAV_FRAME_GLOBAL,
                m.MAV_CMD_DO_SET_HOME, 0, 0, 0, 0, 0, 0,
                round(lat * 1e7), round(lon * 1e7), amsl_m,
            )  # fmt: skip
            if (ok := self._acked(m.MAV_CMD_DO_SET_HOME)) is not None:
                break
        if not ok or not self._request_home() or self.tel.home_geo is None:
            return False
        return self.frame.distance_m((lat, lon), self.tel.home_geo) <= HOME_KEPT_M

    def _emit_progress(self) -> None:
        kind, value, sigma = self.tel.progress_row()
        self._emit(kind, value, sigma, self.clock.now())

    def _send_home_request(self) -> None:
        from pymavlink import mavutil

        m = mavutil.mavlink
        self.conn.mav.command_long_send(
            self.cfg.system_id, self.cfg.component_id, m.MAV_CMD_REQUEST_MESSAGE, 0,
            m.MAVLINK_MSG_ID_HOME_POSITION, 0, 0, 0, 0, 0, 0,
        )  # fmt: skip

    def _request_home(self) -> bool:
        self.tel.home_geo = None  # ask again: the vehicle moves it when it is armed
        for _ in range(EXCHANGE_TRIES):
            self._send_home_request()
            if self._settled(lambda: self.tel.home_geo is not None):
                return True
        return False

    def _auto_start(self) -> str:
        """Arm, then switch to AUTO. The order matters: ArduSub runs the mission as soon as it
        is in AUTO, and while disarmed it skips through the waypoints as "reached".
        The mission is already on the vehicle either way; a refusal (ArduPilot's pre-arm
        checks) is returned with the vehicle's own reason, never hidden."""
        was_armed = self.tel.armed
        if why := self._ensure_armed(True):
            return why
        if self._stop_ordered:  # it came in while the vehicle was arming
            if not was_armed:
                self._disarm()
            return ""
        if not self._set_mode("AUTO"):
            if not was_armed:
                self._disarm()  # do not leave it armed with nothing to do
            return "the vehicle did not accept AUTO mode"
        return ""

    def _fail(self, why: str) -> None:
        log.warning("%s: %s", self.cfg.asset_id, why)
        self.failures.append(why)

    def _problem(self, why: str) -> None:
        """A failure that belongs to no single command: the operator sees it in the feed."""
        self._fail(why)
        self.problems.put(why)

    def _ask_link_loss(self) -> None:
        """An ArduSub disarms by default when it loses the ground station: it would drift off
        instead of finishing its mission or its way home."""
        if self._link_loss is None and "RTL" not in (self.conn.mode_mapping() or {}):
            sysid, comp = self.cfg.system_id, self.cfg.component_id
            self.conn.mav.param_request_read_send(sysid, comp, FS_PARAM.encode(), -1)

    def _on_link_loss(self, value: int) -> None:
        from pymavlink import mavutil

        self._link_loss = value
        if value < FS_DISARM:
            self._link_loss_told = False
            return
        if self.cfg.keep_going_without_link and self._link_loss_sets < EXCHANGE_TRIES:
            self._link_loss_sets += 1
            self.conn.mav.param_set_send(
                self.cfg.system_id, self.cfg.component_id, FS_PARAM.encode(),
                float(FS_WARN_ONLY), mavutil.mavlink.MAV_PARAM_TYPE_INT8,
            )  # fmt: skip
            self._link_loss = None  # ask again: did it take the new value?
        elif not self._link_loss_told:
            self._link_loss_told = True
            what = "disarms and drifts" if value == FS_DISARM else "breaks off what it is doing"
            self._problem(
                f"when the link is lost this vehicle {what} instead of coming home "
                f"({FS_PARAM}={value}); set keep_going_without_link to change that"
            )

    def _request_streams(self) -> None:
        """Ask for data twice as often as it is reported, so that no report is a cycle late."""
        from pymavlink import mavutil

        m = mavutil.mavlink
        hz = min(20, max(1, round(2.0 / self.tel.report_interval_s)))
        for stream in (
            m.MAV_DATA_STREAM_EXTENDED_STATUS,
            m.MAV_DATA_STREAM_POSITION,
            m.MAV_DATA_STREAM_EXTRA2,
        ):
            self.conn.mav.request_data_stream_send(
                self.cfg.system_id, self.cfg.component_id, stream, hz, 1
            )

    def _command_long(self, command: int, *params: float) -> bool:
        p = [*params, *([0.0] * (7 - len(params)))]
        for _ in range(EXCHANGE_TRIES):
            self.conn.mav.command_long_send(
                self.cfg.system_id, self.cfg.component_id, command, 0, *p
            )
            if (ok := self._acked(command)) is not None:
                return ok
        return False

    def _acked(self, command: int) -> bool | None:
        """The vehicle's answer to one command, or None when it did not answer."""
        deadline = time.monotonic() + STEP_TIMEOUT_S
        while (left := deadline - time.monotonic()) > 0:
            msg = self._wait({"COMMAND_ACK"}, left)
            if msg is not None and msg.command == command:
                return bool(msg.result == 0)  # MAV_RESULT_ACCEPTED
        return None

    def _set_mode(self, name: str) -> bool:
        from pymavlink import mavutil

        mapping = self.conn.mode_mapping() or {}
        if name not in mapping:
            return False
        ok = self._command_long(mavutil.mavlink.MAV_CMD_DO_SET_MODE, 1, float(mapping[name]))
        return ok and self._settled(lambda: self.tel.mode == name)

    def _settled(self, cond: Callable[[], bool]) -> bool:
        """Wait for the heartbeat that shows an accepted change; the next step depends on it."""
        deadline = time.monotonic() + SETTLE_TIMEOUT_S
        while not cond() and time.monotonic() < deadline and not self._stop.is_set():
            self._wait({"HEARTBEAT"}, 0.2)
        return cond()

    def _hold(self) -> bool:
        mapping = self.conn.mode_mapping() or {}
        return any(self._set_mode(name) for name in HOLD_MODES if name in mapping)

    def _disarm(self) -> bool:
        from pymavlink import mavutil

        return self._command_long(mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0)

    def _arm(self) -> bool:
        from pymavlink import mavutil

        ok = self._command_long(mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1)
        return ok and self._settled(lambda: self.tel.armed)

    # --- mission upload ----------------------------------------------------------------
    def _upload(self, plan: MissionPlan) -> bool:
        from pymavlink import mavutil

        m = mavutil.mavlink
        sysid, comp = self.cfg.system_id, self.cfg.component_id
        points = plan.waypoints()
        if not points:
            for _ in range(EXCHANGE_TRIES):
                self.conn.mav.mission_clear_all_send(sysid, comp, m.MAV_MISSION_TYPE_MISSION)
                ack = self._wait({"MISSION_ACK"}, STEP_TIMEOUT_S)
                if ack is not None:
                    return bool(ack.type == m.MAV_MISSION_ACCEPTED)
            return False
        home = self.tel.last_geo or (self.frame.lat0, self.frame.lon0)
        return self._send_items(build_items(self.frame, points, self.cfg.alt_m, home))

    def _send_items(self, items: list[MissionItem]) -> bool:
        from pymavlink import mavutil

        m = mavutil.mavlink
        sysid, comp = self.cfg.system_id, self.cfg.component_id
        for _ in range(EXCHANGE_TRIES):
            self.conn.mav.mission_count_send(sysid, comp, len(items), m.MAV_MISSION_TYPE_MISSION)
            deadline = time.monotonic() + STEP_TIMEOUT_S
            while (left := deadline - time.monotonic()) > 0:
                msg = self._wait({"MISSION_REQUEST_INT", "MISSION_REQUEST", "MISSION_ACK"}, left)
                if msg is None:
                    break  # silence: send the count again
                if msg.get_type() == "MISSION_ACK":
                    return bool(msg.type == m.MAV_MISSION_ACCEPTED)
                if 0 <= msg.seq < len(items):
                    it = items[msg.seq]
                    self.conn.mav.mission_item_int_send(
                        sysid, comp, it.seq, it.frame, it.command, 0, 1, 0, 0, 0, 0,
                        it.lat_e7, it.lon_e7, it.alt_m, m.MAV_MISSION_TYPE_MISSION,
                    )  # fmt: skip
                    deadline = time.monotonic() + STEP_TIMEOUT_S
        return False


class MavlinkAdapter:
    adapter_id = "mavlink"

    def __init__(
        self,
        vehicles: list[VehicleConfig],
        frame: LocalFrame,
        clock: Clock,
        connection_factory: ConnectionFactory = _default_factory,
    ) -> None:
        self.vehicles = {v.asset_id: v for v in vehicles}
        self.frame = frame
        self.clock = clock
        self._factory = connection_factory
        self._out: queue.SimpleQueue[Observation] = queue.SimpleQueue()
        self.links: dict[str, _Link] = {}

    async def connect(self) -> None:
        def open_all() -> None:
            for aid, cfg in self.vehicles.items():
                if aid not in self.links:
                    link = _Link(cfg, self.frame, self.clock, self._out, self._factory)
                    self.links[aid] = link
                    link.start()

        await asyncio.to_thread(open_all)

    async def close(self) -> None:
        def stop_all() -> None:
            for link in self.links.values():
                link.stop()

        await asyncio.to_thread(stop_all)
        self.links.clear()

    def drain(self) -> list[Observation]:
        out: list[Observation] = []
        while True:
            try:
                out.append(self._out.get_nowait())
            except queue.Empty:
                return out

    def drain_problems(self) -> list[tuple[str, str]]:
        """(asset_id, what went wrong) since the last call, for the operator."""
        out: list[tuple[str, str]] = []
        for aid, link in self.links.items():
            with contextlib.suppress(queue.Empty):
                while True:
                    out.append((aid, link.problems.get_nowait()))
        return out

    async def observations(self) -> AsyncIterator[Observation]:
        while True:
            for o in self.drain():
                yield o
            await asyncio.sleep(0.05)

    async def send(self, cmd: Command) -> DeliveryResult:
        return self.send_now(cmd)

    def send_now(self, cmd: Command) -> DeliveryResult:
        """Hand a command to the vehicle's thread. SENT means queued for the wire, not ACKED."""
        now = self.clock.now()

        def result(status: str, detail: str = "") -> DeliveryResult:
            return DeliveryResult(
                command_id=str(cmd.command_id),
                status=status,
                t=now,
                detail=detail,
                permanent=status == "FAILED",
            )

        link = self.links.get(cmd.target)
        if link is None:
            return result("FAILED", "unknown vehicle")
        if now > cmd.expires_t:
            return result("EXPIRED")  # a vehicle never acts on a command that arrives too late
        if cmd.type not in self.capabilities().command_types:
            return result("FAILED", f"unsupported command {cmd.type}")
        if not link.alive():
            return result("UNREACHABLE", "no heartbeat")
        link.jobs.put(cmd)
        if cmd.type in STOP_COMMANDS:
            link._stop_ordered = True  # counts from now: an upload in progress must not start it
        return result("SENT")

    def capabilities(self) -> Capabilities:
        return Capabilities(
            command_types=[
                "ASSIGN_TASK",
                "CANCEL_TASK",
                "SET_REPORT_INTERVAL",
                "RETURN_HOME",
                "HOLD",
                "RESUME",
            ],
            observation_kinds=[
                "position",
                "heading",
                "speed",
                "depth",
                "battery",
                "task_progress",
                "ack",
            ],
        )

    def link_alive(self, asset_id: str) -> bool:
        link = self.links.get(asset_id)
        return link is not None and link.alive()

    def failures(self) -> dict[str, list[str]]:
        return {a: list(link.failures) for a, link in self.links.items() if link.failures}


__all__ = ["MavlinkAdapter", "VehicleConfig", "Row"]
