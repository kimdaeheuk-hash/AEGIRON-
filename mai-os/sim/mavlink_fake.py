"""A MAVLink vehicle that speaks just enough ArduPilot to exercise MavlinkAdapter.

It is NOT a physics simulator and not ArduPilot. It stands in for SITL where SITL cannot be
installed (CI, this sandbox): heartbeat and telemetry streams, the MISSION_* upload protocol,
DO_SET_MODE, arm/disarm, data-stream requests, and a straight-line flight along the mission.
Run `python -m sim.mavlink_fake --help` to use it by hand against a live MAI-OS server.
"""

from __future__ import annotations

import argparse
import math
import threading
import time
from typing import Any

from adapters.mavlink.geo import LocalFrame

ROVER_MODES = {"MANUAL": 0, "HOLD": 4, "AUTO": 10, "RTL": 11}
SUB_MODES = {"MANUAL": 19, "POSHOLD": 16, "AUTO": 3}  # ArduSub has no HOLD and no RTL
MAV_TYPE_ROVER, MAV_TYPE_SUB = 10, 12


class FakeMavVehicle:
    def __init__(
        self,
        connection: str,
        origin: tuple[float, float],
        start_enu: tuple[float, float] = (0.0, 0.0),
        system_id: int = 1,
        speed_mps: float = 8.0,
        rate_hz: float = 10.0,
        battery_pct: int = 90,
    ) -> None:
        from pymavlink import mavutil

        self.mavutil = mavutil
        self.conn = mavutil.mavlink_connection(
            connection, source_system=system_id, source_component=1
        )
        self.frame = LocalFrame(*origin)
        self.system_id = system_id
        self.e, self.n = start_enu
        self.speed_mps = speed_mps
        self.rate_hz = rate_hz
        self.battery_pct = battery_pct
        self.heading_deg = 0.0
        self.u = 0.0
        self.home = start_enu
        self.fs_gcs = 2  # like ArduSub: disarm when the ground station is lost
        self.track: list[tuple[float, float, float]] = []
        self.mode = "HOLD"
        self.armed = False
        self.alive = True
        self.mission: list[tuple[int, int, int, int, float]] = []  # seq, cmd, lat_e7, lon_e7, alt
        self.missions_received = 0
        self.stream_requests = 0
        self.drop_next_count_messages = 0  # test hook: ignore MISSION_COUNT this many times
        self.reject_missions = False
        self.reject_arm = False  # like a failed pre-arm check
        self.is_sub = False  # ArduSub's modes, and its habit of "reaching" points while disarmed
        self._incoming: dict[int, tuple[int, int, int, int, float]] = {}
        self._expected = 0
        self._target_seq = 1
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="fake-mav")

    def start(self) -> FakeMavVehicle:
        self._thread.start()
        return self

    def stop(self) -> None:
        """Go silent, as if SITL had been killed."""
        self.alive = False
        self._stop.set()
        self._thread.join(timeout=2.0)
        self.conn.close()

    # --- the vehicle's loop -----------------------------------------------------------
    def _run(self) -> None:
        dt = 1.0 / self.rate_hz
        next_hb = 0.0
        last = time.monotonic()
        while not self._stop.is_set():
            now = time.monotonic()
            if now >= next_hb:
                next_hb = now + 1.0
                self._heartbeat()
            self._handle_incoming()
            self._fly(now - last)
            last = now
            self._telemetry()
            self._stop.wait(dt)

    def _modes(self) -> dict[str, int]:
        return SUB_MODES if self.is_sub else ROVER_MODES

    def _heartbeat(self) -> None:
        m = self.mavutil.mavlink
        base = 1 | (128 if self.armed else 0)
        self.conn.mav.heartbeat_send(
            MAV_TYPE_SUB if self.is_sub else MAV_TYPE_ROVER,
            m.MAV_AUTOPILOT_ARDUPILOTMEGA,
            base,
            self._modes()[self.mode],
            4,
        )

    def _telemetry(self) -> None:
        lat, lon = self.frame.to_geo(self.e, self.n)
        hdg = round(self.heading_deg * 100) % 36000
        moving = self.armed and self.mode in ("AUTO", "RTL")
        self.conn.mav.global_position_int_send(
            int(time.monotonic() * 1000) & 0xFFFFFFFF, round(lat * 1e7), round(lon * 1e7),
            0, round(self.u * 1000), 0, 0, 0, hdg,
        )  # fmt: skip
        self.conn.mav.vfr_hud_send(
            self.speed_mps if moving else 0.0, self.speed_mps if moving else 0.0,
            round(self.heading_deg) % 360, 50, 0.0, 0.0,
        )  # fmt: skip
        self.conn.mav.sys_status_send(0, 0, 0, 500, 12000, -1, self.battery_pct, 0, 0, 0, 0, 0, 0)

    def _toward(self, e: float, n: float, u: float, step: float) -> None:
        d = math.dist((e, n, u), (self.e, self.n, self.u))
        k = 1.0 if d <= step else step / d
        self.e += (e - self.e) * k
        self.n += (n - self.n) * k
        self.u += (u - self.u) * k

    def _fly(self, dt: float) -> None:
        if not self.armed and not self.is_sub:  # like ArduRover: home drifts along
            self.home = (self.e, self.n)
        if self.armed and self.mode == "RTL":
            self._toward(*self.home, 0.0, self.speed_mps * dt)
        if not (self.armed and self.mode == "AUTO") or self._target_seq >= len(self.mission):
            return
        _, command, lat_e7, lon_e7, alt = self.mission[self._target_seq]
        te, tn = self.frame.to_enu(lat_e7 / 1e7, lon_e7 / 1e7)
        if self.is_sub:
            self.track.append((self.e, self.n, self.u))
            self._toward(te, tn, alt, self.speed_mps * dt)
            if command == self.mavutil.mavlink.MAV_CMD_NAV_LOITER_UNLIM:
                return
            if abs(alt - self.u) > 0.5:
                return
        d = math.hypot(te - self.e, tn - self.n)
        step = self.speed_mps * dt
        if d <= max(step, 0.5):
            self.e, self.n = te, tn
            self.conn.mav.mission_item_reached_send(self._target_seq)
            self._target_seq += 1
            self.conn.mav.mission_current_send(min(self._target_seq, len(self.mission) - 1))
            return
        self.heading_deg = math.degrees(math.atan2(te - self.e, tn - self.n)) % 360.0
        self.e += (te - self.e) / d * step
        self.n += (tn - self.n) / d * step

    # --- inbound messages -------------------------------------------------------------
    def _handle_incoming(self) -> None:
        while (msg := self.conn.recv_match(blocking=False)) is not None:
            handler = getattr(self, f"_on_{msg.get_type().lower()}", None)
            if handler is not None:
                handler(msg)

    def _on_mission_count(self, msg: Any) -> None:
        if self.drop_next_count_messages > 0:
            self.drop_next_count_messages -= 1
            return
        m = self.mavutil.mavlink
        if self.reject_missions:
            self.conn.mav.mission_ack_send(255, 0, m.MAV_MISSION_DENIED, m.MAV_MISSION_TYPE_MISSION)
            return
        self._expected, self._incoming = int(msg.count), {}
        self.conn.mav.mission_request_int_send(255, 0, 0, m.MAV_MISSION_TYPE_MISSION)

    def _on_mission_item_int(self, msg: Any) -> None:
        m = self.mavutil.mavlink
        self._incoming[int(msg.seq)] = (
            int(msg.seq),
            int(msg.command),
            int(msg.x),
            int(msg.y),
            float(msg.z),
        )
        if len(self._incoming) < self._expected:
            self.conn.mav.mission_request_int_send(
                255, 0, int(msg.seq) + 1, m.MAV_MISSION_TYPE_MISSION
            )
            return
        self.mission = [self._incoming[i] for i in sorted(self._incoming)]
        self.missions_received += 1  # like ArduPilot, the current item number is kept
        self.conn.mav.mission_ack_send(255, 0, m.MAV_MISSION_ACCEPTED, m.MAV_MISSION_TYPE_MISSION)

    def _on_mission_clear_all(self, msg: Any) -> None:
        m = self.mavutil.mavlink
        self.mission, self._target_seq = [], 1
        self.conn.mav.mission_ack_send(255, 0, m.MAV_MISSION_ACCEPTED, m.MAV_MISSION_TYPE_MISSION)

    def _on_mission_set_current(self, msg: Any) -> None:
        self._target_seq = int(msg.seq)
        self.conn.mav.mission_current_send(self._target_seq)

    def _skip_through(self) -> None:
        """What ArduSub does in AUTO when it is not armed: every point counts as reached."""
        while self._target_seq < len(self.mission):
            self.conn.mav.mission_item_reached_send(self._target_seq)
            self._target_seq += 1

    def failsafe_disarm(self) -> None:
        """Test hook: disarm without being asked; the heartbeat says so only later."""
        self.armed = False
        self._skip_through()

    def _on_request_data_stream(self, msg: Any) -> None:
        self.stream_requests += 1

    def _on_command_int(self, msg: Any) -> None:
        m = self.mavutil.mavlink
        ok = msg.command == m.MAV_CMD_DO_SET_HOME
        if ok:
            self.home = self.frame.to_enu(msg.x / 1e7, msg.y / 1e7)
        self.conn.mav.command_ack_send(
            msg.command, m.MAV_RESULT_ACCEPTED if ok else m.MAV_RESULT_UNSUPPORTED
        )

    def _on_param_request_read(self, msg: Any) -> None:
        self.conn.mav.param_value_send(b"FS_GCS_ENABLE", float(self.fs_gcs), 2, 1, 0)

    def _on_param_set(self, msg: Any) -> None:
        self.fs_gcs = int(msg.param_value)
        self._on_param_request_read(msg)

    def _on_command_long(self, msg: Any) -> None:
        m = self.mavutil.mavlink
        result = m.MAV_RESULT_ACCEPTED
        if msg.command == m.MAV_CMD_DO_SET_MODE:
            names = {v: k for k, v in self._modes().items()}
            if int(msg.param2) in names:
                self.mode = names[int(msg.param2)]
                self._heartbeat()  # like ArduPilot: announce a mode change at once
                if self.is_sub and self.mode == "AUTO" and not self.armed:
                    self._skip_through()
            else:
                result = m.MAV_RESULT_DENIED
        elif msg.command == m.MAV_CMD_REQUEST_MESSAGE and int(msg.param1) == 242:
            lat, lon = self.frame.to_geo(*self.home)
            self.conn.mav.home_position_send(
                round(lat * 1e7), round(lon * 1e7), 0, 0, 0, 0, [1, 0, 0, 0], 0, 0, 0
            )
        elif msg.command == m.MAV_CMD_COMPONENT_ARM_DISARM:
            if msg.param1 >= 0.5 and self.reject_arm:
                result = m.MAV_RESULT_FAILED
                self.conn.mav.statustext_send(m.MAV_SEVERITY_CRITICAL, b"PreArm: fake check failed")
            else:
                self.armed = msg.param1 >= 0.5
                if self.armed:  # like ArduPilot: here is home now
                    self.home = (self.e, self.n)
                self._heartbeat()
        else:
            result = m.MAV_RESULT_UNSUPPORTED
        self.conn.mav.command_ack_send(msg.command, result)


def main() -> None:
    p = argparse.ArgumentParser(description="Fake ArduPilot-like vehicle for MAI-OS (not SITL).")
    p.add_argument("--connection", default="udpout:127.0.0.1:14550")
    p.add_argument("--origin", default="35.0777,129.0836", help="lat,lon of the local frame")
    p.add_argument("--start", default="0,-120", help="start position east,north in metres")
    p.add_argument("--system-id", type=int, default=1)
    p.add_argument("--speed", type=float, default=8.0)
    a = p.parse_args()
    lat, lon = (float(x) for x in a.origin.split(","))
    e, n = (float(x) for x in a.start.split(","))
    v = FakeMavVehicle(a.connection, (lat, lon), (e, n), a.system_id, a.speed).start()
    print(f"fake vehicle {a.system_id} on {a.connection}; Ctrl-C to stop")
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        v.stop()


if __name__ == "__main__":
    main()
