#
# ABOUT
# Local HTTP control API for artisan scope
#
# LICENSE
# This program or module is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Local HTTP control API.

Exposes a small JSON API that lets a local client read the current roast state,
move the four event sliders, drive Artisan's PID (on/off and set value) and mark
roast events, exactly as if the user had done it in the UI. All writes are routed
through existing queued Qt signals so they execute in the GUI thread and fire the
configured actions (e.g. Kaleido, MODBUS, Hottop, ...), making the API device-agnostic.

Two levels of control:
  * actuators: the event sliders (heat, fan, drum, ...)
  * setpoint: Artisan's PID layer, which forwards the SV to a hardware PID (MODBUS,
    S7, TC4, Kaleido) or runs Artisan's software PID on a slider. This suits a client
    with seconds of latency: the PID closes the fast loop, the client moves the target.

Endpoints (all JSON):
  GET  /api/v1/state                         current snapshot
  GET  /api/v1/wait?timeout=30&until=event   long-poll; returns on event, next sample or timeout
  POST /api/v1/slider   {"slider": 0..3, "value": n}
  POST /api/v1/sv       {"value": n}          PID set value (manual SV mode only)
  POST /api/v1/pid      {"on": bool, "mode": "manual"|"background", "lookahead": s}
                        PID on/off, SV mode, lookahead (any subset; "on": false alone is always accepted)
  POST /api/v1/background {"shift_temp": n, "shift_time": s}
                        move the background profile (with the PID following it: move the target curve)
  POST /api/v1/event    {"event": "CHARGE"|"DRY"|"FCs"|"FCe"|"SCs"|"SCe"|"DROP"|"COOL"}
  POST /api/v1/stop     emergency stop: PID off + fallback slider value, then locked (always accepted)
  POST /api/v1/release  clears a manual-override, watchdog or stop lock

Safety:
  * binds to 127.0.0.1 by default
  * optional bearer token
  * slider values clamped to the slider min/max and snapped to the slider step size;
    SV clamped to the PID's SV slider min/max
  * minimum interval between writes (per slider, SV, PID) and optional maximum step sizes
  * manual override: if a slider, the SV or the PID state is changed by anything other
    than the API (the user, a quantifier following the machine, a ramp/soak program),
    writes are refused until /release is called
  * watchdog: if armed and no request arrives within the timeout, an optional
    fallback slider value is applied, optionally the PID is switched off, and writes
    are locked until /release
"""

import math
import re
import time
import asyncio
import logging
import json
from contextlib import suppress
from threading import Thread, Lock
from dataclasses import dataclass, field
from typing import Final, Any, Protocol, TYPE_CHECKING

from aiohttp import web

if TYPE_CHECKING:
    from artisanlib.main import ApplicationWindow # pylint: disable=unused-import


_log: Final[logging.Logger] = logging.getLogger(__name__)

API_VERSION: Final[int] = 1
EVENT_NAMES: Final[tuple[str, ...]] = ('CHARGE', 'DRY', 'FCs', 'FCe', 'SCs', 'SCe', 'DROP', 'COOL')
MAX_WAIT_TIMEOUT: Final[float] = 120.0
MANUAL_OVERRIDE_GRACE: Final[float] = 3.0 # seconds to wait for a queued slider move to land before comparing
SV_TOLERANCE: Final[float] = 0.5 # SV differences below this are not considered an external change
# For this long after an API SV write, an SV the PID settles on by itself (a hardware PID rounding the
# target to its own resolution, or still reporting the previous value) is adopted as the expected SV
# instead of being taken as a takeover, as long as it stays near the old or the requested value.
SV_SETTLE_WINDOW: Final[float] = 15.0 # seconds
SV_SETTLE_SLACK: Final[float] = 2.0 # times the PID's sv_tolerance
SV_MODES: Final[tuple[str, ...]] = ('manual', 'ramp_soak', 'background')
SETTABLE_SV_MODES: Final[tuple[str, ...]] = ('manual', 'background') # ramp/soak needs a program set up in the PID dialog
MAX_LOOKAHEAD: Final[int] = 60 # seconds
MAX_BACKGROUND_TIME_SHIFT: Final[int] = 120 # seconds per request
# largest PID target change one background move may cause if max_sv_step is not set (F / C)
DEFAULT_MAX_TARGET_JUMP: Final[dict[str, float]] = {'F': 20.0, 'C': 11.0}
FALLBACK_NONE: Final[int] = -1  # watchdog_slider: no fallback slider
FALLBACK_AUTO: Final[int] = -2  # watchdog_slider: the PID's heat slider (positive target), set to its minimum
# while stopped/tripped, the fallback value is re-sent this often until the machine confirms it, or for
# FALLBACK_RESEND_UNCONFIRMED seconds if the machine does not report it (a single command can get lost)
FALLBACK_RESEND: Final[float] = 3.0
FALLBACK_RESEND_UNCONFIRMED: Final[float] = 30.0


class ArtisanAdapter(Protocol):
    """The minimal interface the API needs from Artisan. Implemented by AppAdapter;
    replaced by a fake in unit tests."""
    def snapshot(self) -> dict[str, Any]: ...
    def event_signature(self) -> tuple[int, ...]: ...
    def slider_count(self) -> int: ...
    def slider_value(self, n:int) -> int: ...
    def slider_limits(self, n:int) -> tuple[int, int]: ...
    def slider_step(self, n:int) -> int: ...
    def slider_tolerance(self, n:int) -> int: ...
    def heat_slider(self) -> int|None: ...
    def set_slider(self, n:int, value:int, force:bool = False, record:bool = True) -> None: ...
    def slider_machine_value(self, n:int) -> float|None: ...
    def pid_info(self) -> dict[str, Any]: ...
    def set_sv(self, value:float) -> None: ...
    def set_pid(self, on:bool) -> None: ...
    def set_pid_mode(self, mode:str) -> None: ...
    def set_pid_lookahead(self, seconds:int) -> None: ...
    def background_info(self) -> dict[str, Any]: ...
    def background_targets(self, time_s:int) -> tuple[float, float|None]|None: ...
    def shift_background(self, temp:int, time_s:int) -> None: ...
    def is_recording(self) -> bool: ...
    def mark_event(self, name:str) -> None: ...


@dataclass
class WebAPIConfig:
    host: str = '127.0.0.1'
    port: int = 8081
    token: str = ''                 # empty: no auth
    min_interval: float = 1.0       # minimum seconds between writes to the same slider (0: off)
    max_step: int = 0               # maximum slider change per write (0: unlimited)
    max_sv_step: float = 0.0        # maximum SV change per write, in temperature units (0: unlimited)
    watchdog_timeout: float = 0.0   # seconds without any request before the watchdog trips (0: off)
    # fallback slider set on watchdog trip and on /stop: FALLBACK_AUTO (the PID's heat slider at its
    # minimum), FALLBACK_NONE, or an explicit slider 0..3 set to watchdog_value
    watchdog_slider: int = FALLBACK_AUTO
    watchdog_value: int = 0         # value applied to an explicit watchdog_slider
    watchdog_pid_off: bool = False  # switch the PID off on trip


@dataclass
class ControlState:
    expected: dict[int, int] = field(default_factory=dict) # last value set via the API per slider
    last_write: dict[int, float] = field(default_factory=dict) # time of last write per slider
    expected_sv: float|None = None  # last SV set via the API (or the value the PID settled on after it)
    last_sv_write: float|None = None
    sv_settle_range: tuple[float, float]|None = None # SVs adopted while settling after the last write
    expected_pid: bool|None = None  # last PID state set via the API
    last_pid_write: float|None = None
    expected_mode: str|None = None  # last PID SV mode set via the API
    expected_shift: tuple[int, int]|None = None # (temp, time) background shift after the last API move
    last_shift_write: float|None = None
    # Artisan re-aligns the background in time by itself on START and on events (CHARGE, ...);
    # time shifts seen around such a change are re-baselined instead of taken as a takeover
    align_signature: tuple[Any, ...]|None = None
    align_changed: float|None = None
    override: bool = False
    override_reason: str = ''
    # sliders that are not the heat slider (e.g. the fan) the user moved by hand since the client last wrote them.
    # A hand move there is not a takeover: nothing is locked or refused, the client sees the user's value and keeps
    # adjusting from it (its next write removes the slider from this set). A heat/SV/PID takeover still locks everything
    manual_sliders: set[int] = field(default_factory=set)
    # sliders the user set in Artisan's UI (drag released / value typed), as {slider: (value, seq)}. Unlike the
    # slider values this tells a user's touch apart from a PID or quantifier moving the slider, e.g. the heat slider
    # while the PID drives it. seq grows with every touch, so a client sees each one. Reported, never locks.
    hand_moves: dict[int, tuple[int, int]] = field(default_factory=dict)
    hand_sv: tuple[float, int]|None = None   # the user's last SV from Artisan's UI (value, seq)
    hand_seq: int = 0
    watchdog_armed: bool = False
    watchdog_tripped: bool = False
    stopped: bool = False           # set by /stop until /release
    fallback_locked_at: float|None = None # when /stop or the watchdog applied the fallback
    last_recording: bool|None = None # recording state seen by the last override check
    last_fallback_send: float|None = None
    last_seen: float = field(default_factory=time.monotonic)
    active_waits: int = 0


class WebAPI:

    def __init__(self, adapter:ArtisanAdapter, config:WebAPIConfig) -> None:
        self._adapter = adapter
        self._config = config
        self._control = ControlState()
        self._lock = Lock() # guards _control across the GUI and asyncio threads
        self._loop: asyncio.AbstractEventLoop|None = None
        self._thread: Thread|None = None
        self._runner: web.AppRunner|None = None
        self._sample_event: asyncio.Event|None = None
        self._watchdog_task: asyncio.Task[None]|None = None
        self._closing = False # set on stop() to end pending long-polls before the server shuts down
        self.app = self.create_app()

    # ---------------------------------------------------------------- app

    def create_app(self) -> web.Application:
        app = web.Application(middlewares=[self._auth_middleware])
        app.add_routes([
            web.get('/api/v1/state', self.handle_state),
            web.get('/api/v1/wait', self.handle_wait),
            web.post('/api/v1/slider', self.handle_slider),
            web.post('/api/v1/sv', self.handle_sv),
            web.post('/api/v1/pid', self.handle_pid),
            web.post('/api/v1/background', self.handle_background),
            web.post('/api/v1/event', self.handle_event),
            web.post('/api/v1/stop', self.handle_stop),
            web.post('/api/v1/release', self.handle_release),
        ])
        app.on_startup.append(self._on_startup)
        app.on_cleanup.append(self._on_cleanup)
        return app

    async def _on_startup(self, _app:web.Application) -> None:
        self._sample_event = asyncio.Event()
        self._watchdog_task = asyncio.create_task(self._watchdog_loop())

    async def _on_cleanup(self, _app:web.Application) -> None:
        if self._watchdog_task is not None:
            self._watchdog_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._watchdog_task

    @web.middleware
    async def _auth_middleware(self, request:web.Request, handler:Any) -> web.StreamResponse:
        if self._config.token:
            auth = request.headers.get('Authorization', '')
            if auth != f'Bearer {self._config.token}':
                return self._error(401, 'unauthorized')
        with self._lock:
            self._control.last_seen = time.monotonic()
        try:
            res:web.StreamResponse = await handler(request)
            return res
        finally:
            with self._lock:
                self._control.last_seen = time.monotonic()

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _json(data:dict[str, Any], status:int = 200) -> web.Response:
        return web.json_response(data, status=status, dumps=lambda d: json.dumps(d, separators=(',', ':')))

    @classmethod
    def _error(cls, status:int, message:str) -> web.Response:
        return cls._json({'error': message}, status)

    def _control_info(self) -> dict[str, Any]:
        fallback = self.fallback()
        confirmed = self.fallback_confirmed() if fallback is not None else None
        with self._lock:
            return {
                'override': self._control.override,
                'override_reason': self._control.override_reason,
                'manual_sliders': sorted(self._control.manual_sliders),
                'hand_moves': {**{str(n): {'value': v, 'seq': q} for n, (v, q) in sorted(self._control.hand_moves.items())},
                               **({'sv': {'value': self._control.hand_sv[0], 'seq': self._control.hand_sv[1]}}
                                  if self._control.hand_sv is not None else {})},
                'watchdog_armed': self._control.watchdog_armed,
                'watchdog_tripped': self._control.watchdog_tripped,
                'watchdog_timeout': self._config.watchdog_timeout,
                'stopped': self._control.stopped,
                # machine_confirmed: the machine reports the fallback value (True), another value (False),
                # or does not report it (None); while stopped/tripped False means the heat may still be on
                'fallback': {'slider': fallback[0], 'value': fallback[1], 'machine_confirmed': confirmed}
                            if fallback is not None else None,
            }

    def _state(self) -> dict[str, Any]:
        self._check_manual_override()
        state = self._adapter.snapshot()
        state['api_version'] = API_VERSION
        state['control'] = self._control_info()
        return state

    def _check_manual_override(self) -> None:
        """Engage the override if a slider, the SV or the PID state the API set has since
        been changed by something else (user, quantifier following the machine, ramp/soak)."""
        now = time.monotonic()
        with self._lock:
            c = self._control
            if c.override:
                return
            recording = self._adapter.is_recording()
            if recording != c.last_recording:
                if c.last_recording is not None:
                    # a roast started or ended: what the API set before (e.g. in a test) no longer applies,
                    # and alarms or the user may set things up for the new roast
                    self._forget_expectations()
                c.last_recording = recording
            if recording and self._dropped():
                # after DROP the user's DROP button / alarms take the machine (e.g. PID off): that is the normal
                # end of the roast, not a takeover; forget what the API set so its own cleanup writes still work
                self._forget_expectations()
                return
            reason = ''
            pid_slider = self._pid_driven_slider()
            if pid_slider is not None:
                # the PID owns its heat slider now; whatever the API set (or a release recorded) there
                # before is stale and would be mistaken for a takeover once the PID lets go of it
                c.expected.pop(pid_slider, None)
            heat = self._adapter.heat_slider()
            for n, expected in list(c.expected.items()):
                if now - c.last_write.get(n, 0.0) < MANUAL_OVERRIDE_GRACE:
                    continue
                actual = self._adapter.slider_value(n)
                # a quantifier rounds machine readings to its step; smaller differences are not a takeover
                if abs(actual - expected) >= self._adapter.slider_tolerance(n):
                    if heat is not None and n != heat:
                        # a slider known not to be the heat (e.g. the fan): a hand move is a correction the client
                        # builds on, not a takeover; report it, lock nothing.
                        # Without a configured heat slider any takeover still locks everything.
                        c.manual_sliders.add(n)
                        del c.expected[n]
                        _log.info('WebAPI: slider %s moved by hand (%s -> %s); no lock', n, expected, actual)
                        continue
                    reason = f'slider {n} moved externally ({expected} -> {actual})'
                    break
            if not reason and (c.expected_sv is not None or c.expected_pid is not None):
                pid = self._adapter.pid_info()
                if c.expected_sv is not None and now - (c.last_sv_write or 0.0) >= MANUAL_OVERRIDE_GRACE:
                    sv = pid.get('sv')
                    if pid.get('mode') != 'manual':
                        reason = f"SV mode changed to {pid.get('mode')}"
                    elif sv is None:
                        reason = 'SV changed externally (no SV)'
                    elif abs(sv - c.expected_sv) >= float(pid.get('sv_tolerance', SV_TOLERANCE)):
                        settle = c.sv_settle_range
                        if (settle is not None and now - (c.last_sv_write or 0.0) < SV_SETTLE_WINDOW
                                and settle[0] <= sv <= settle[1]):
                            _log.debug('WebAPI: PID settled on SV %s (requested %s)', sv, c.expected_sv)
                            c.expected_sv = float(sv)
                        else:
                            reason = f'SV changed externally ({c.expected_sv} -> {sv})'
                if not reason and c.expected_pid is not None and now - (c.last_pid_write or 0.0) >= MANUAL_OVERRIDE_GRACE:
                    active = bool(pid.get('active'))
                    if active != c.expected_pid:
                        reason = f"PID switched {'on' if active else 'off'} externally"
            if not reason and c.expected_mode is not None and now - (c.last_pid_write or 0.0) >= MANUAL_OVERRIDE_GRACE:
                mode = self._adapter.pid_info().get('mode')
                if mode != c.expected_mode:
                    reason = f'SV mode changed externally ({c.expected_mode} -> {mode})'
            if not reason and c.expected_shift is not None:
                bg = self._adapter.background_info()
                shift = (int(bg.get('shift_temp', 0)), int(bg.get('shift_time', 0)))
                signature = (bg.get('title'), self._adapter.is_recording(), self._adapter.event_signature())
                if signature != c.align_signature:
                    if c.align_signature is not None and signature[0] != c.align_signature[0]:
                        # another background was loaded: the API's moves applied to the old one
                        c.expected_shift = None
                    c.align_signature = signature
                    c.align_changed = now
                if (c.expected_shift is not None and c.align_changed is not None
                        and now - c.align_changed < MANUAL_OVERRIDE_GRACE and shift[1] != c.expected_shift[1]):
                    # Artisan aligned the background to START or a new event; only time moves
                    c.expected_shift = (c.expected_shift[0], shift[1])
                if (c.expected_shift is not None and shift != c.expected_shift
                        and now - (c.last_shift_write or 0.0) >= MANUAL_OVERRIDE_GRACE):
                    reason = f'background moved externally (temp, time {c.expected_shift} -> {shift})'
            if reason:
                c.override = True
                c.override_reason = reason
                # the user has the machine now: a client going quiet is expected, and a watchdog fallback (e.g. heat
                # to 0) would undo what the user is doing (2026-12-13 #32: tripped while Kenneth heated by hand)
                c.watchdog_armed = False
                _log.info('WebAPI manual override: %s', reason)

    def _forget_expectations(self) -> None:
        """Forget everything the API set (and which sliders the user took). Call with self._lock held."""
        c = self._control
        c.expected.clear()
        c.expected_sv = None
        c.sv_settle_range = None
        c.expected_pid = None
        c.expected_mode = None
        c.expected_shift = None
        c.manual_sliders.clear()
        c.hand_moves.clear()
        c.hand_sv = None

    def note_user_slider(self, n:int, value:int) -> None:
        """Called by Artisan when the user sets slider n in the UI (drag released or value typed)."""
        with self._lock:
            c = self._control
            c.hand_seq += 1
            c.hand_moves[n] = (int(value), c.hand_seq)
            if n == self._adapter.heat_slider():
                # touching the heat slider switches the PID off (seen on the Kaleido M2, 2026-12-13): that is the
                # user's nudge, not a takeover; the client may switch the PID back on
                c.expected_pid = None

    def note_user_sv(self, value:float) -> None:
        """Called by Artisan when the user sets the SV in the UI (SV slider released or value typed).
        A nudge, not a takeover: the user's SV becomes the expected one and is reported in hand_moves['sv']."""
        with self._lock:
            c = self._control
            c.hand_seq += 1
            c.hand_sv = (float(value), c.hand_seq)
            if c.expected_sv is not None:
                c.expected_sv = float(value)
                slack = SV_SETTLE_SLACK * SV_TOLERANCE  # the M2 rounds SVs to whole deg C
                c.sv_settle_range = (float(value) - slack, float(value) + slack)
                c.last_sv_write = time.monotonic()

    def _pid_driven_slider(self) -> int|None:
        """The heat slider while the PID is active (the PID moves it), else None."""
        heat = self._adapter.heat_slider()
        if heat is None or not self._adapter.pid_info().get('active'):
            return None
        return heat

    def _write_lock_error(self) -> web.Response|None:
        """Returns an error response if writes are currently locked. Call with self._lock held."""
        if self._control.stopped:
            return self._error(409, 'stopped; POST /api/v1/release to resume')
        if self._control.watchdog_tripped:
            return self._error(409, 'watchdog tripped; POST /api/v1/release to resume')
        if self._control.override:
            return self._error(409, f'manual override active ({self._control.override_reason}); POST /api/v1/release to resume')
        return None

    def _too_soon(self, last:float|None, now:float) -> bool:
        return self._config.min_interval > 0 and last is not None and now - last < self._config.min_interval

    def _dropped(self) -> bool:
        """True once DROP is marked in the current roast (the beans are out; cooling may still be recorded)."""
        sig = self._adapter.event_signature()
        return len(sig) > 6 and sig[6] > 0

    def _arm_watchdog(self) -> None:
        """Call with self._lock held after a successful write."""
        if self._adapter.is_recording() and not self._dropped():
            self._control.watchdog_armed = self._config.watchdog_timeout > 0

    @staticmethod
    async def _read_json(request:web.Request) -> dict[str, Any]|None:
        try:
            data = await request.json()
            return data if isinstance(data, dict) else None
        except Exception: # pylint: disable=broad-except
            return None

    # ---------------------------------------------------------------- handlers

    async def handle_state(self, _request:web.Request) -> web.Response:
        return self._json(self._state())

    async def handle_wait(self, request:web.Request) -> web.Response:
        try:
            timeout = min(max(float(request.query.get('timeout', '30')), 0.0), MAX_WAIT_TIMEOUT)
        except ValueError:
            return self._error(400, 'timeout must be a number')
        until = request.query.get('until', 'event')
        if until not in {'event', 'sample'}:
            return self._error(400, "until must be 'event' or 'sample'")

        start_sig = self._adapter.event_signature()
        deadline = time.monotonic() + timeout
        reason = 'timeout'
        with self._lock:
            self._control.active_waits += 1
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if self._closing:
                    reason = 'shutdown'
                    break
                event = self._sample_event
                if event is None:
                    await asyncio.sleep(min(remaining, 1.0))
                    continue
                try:
                    await asyncio.wait_for(event.wait(), remaining)
                except TimeoutError:
                    break
                if self._closing:
                    reason = 'shutdown'
                    break
                if self._adapter.event_signature() != start_sig:
                    reason = 'event'
                    break
                if until == 'sample':
                    reason = 'sample'
                    break
        finally:
            with self._lock:
                self._control.active_waits -= 1
        return self._json({'reason': reason, 'state': self._state()})

    async def handle_slider(self, request:web.Request) -> web.Response:
        data = await self._read_json(request)
        if data is None:
            return self._error(400, 'expected a JSON object')
        n = data.get('slider')
        value = data.get('value')
        if not isinstance(n, int) or isinstance(n, bool) or not 0 <= n < self._adapter.slider_count():
            return self._error(400, f'slider must be an integer 0..{self._adapter.slider_count() - 1}')
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return self._error(400, 'value must be a number')

        if n == self._pid_driven_slider():
            return self._error(409, f'slider {n} is driven by the active PID; change the SV or switch the PID off')
        self._check_manual_override()
        now = time.monotonic()
        lo, hi = self._adapter.slider_limits(n)
        step = max(1, self._adapter.slider_step(n))
        # snap to the slider's step size as a drag in the UI would, then clamp
        target = int(min(max(round(value / step) * step, lo), hi))
        with self._lock:
            locked = self._write_lock_error()
            if locked is not None:
                return locked
            if self._too_soon(self._control.last_write.get(n), now):
                return self._error(429, f'slider {n} written less than {self._config.min_interval}s ago')
            current = self._adapter.slider_value(n)
            if 0 < self._config.max_step < abs(target - current):
                return self._error(422, f'step {abs(target - current)} exceeds max_step {self._config.max_step}')
            self._control.expected[n] = target
            self._control.manual_sliders.discard(n)
            self._control.last_write[n] = now
            self._arm_watchdog()
        self._adapter.set_slider(n, target)
        return self._json({'slider': n, 'requested': value, 'value': target, 'clamped': target != value})

    async def handle_sv(self, request:web.Request) -> web.Response:
        data = await self._read_json(request)
        if data is None:
            return self._error(400, 'expected a JSON object')
        value = data.get('value')
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
            return self._error(400, 'value must be a number')
        pid = self._adapter.pid_info()
        if not pid.get('available'):
            return self._error(409, 'no PID configured in Artisan')
        if pid.get('mode') != 'manual':
            return self._error(409, f"SV is driven by {pid.get('mode')} mode; switch the PID to manual SV mode")

        self._check_manual_override()
        now = time.monotonic()
        target = round(min(max(float(value), float(pid['sv_min'])), float(pid['sv_max'])), 1)
        # Lifting the SV to its maximum while the PID is off only removes a cap: some machines (Kaleido) run manual
        # heat only while BT < SV. A client handing the heat back to the user must be able to do that even after a
        # takeover locked it out (2026-12-13: SV 351 < BT 359 after the PID was switched off -> no heat before FC).
        uncap = target >= float(pid['sv_max']) and not pid.get('active')
        with self._lock:
            locked = self._write_lock_error()
            if locked is not None and not (uncap and not self._control.stopped and not self._control.watchdog_tripped):
                return locked
            if self._too_soon(self._control.last_sv_write, now):
                return self._error(429, f'SV written less than {self._config.min_interval}s ago')
            current = pid.get('sv')
            if (not uncap and self._config.max_sv_step > 0 and current is not None
                    and abs(target - current) > self._config.max_sv_step):
                return self._error(422, f'SV step {abs(target - current):.1f} exceeds max_sv_step {self._config.max_sv_step}')
            self._control.expected_sv = target
            self._control.last_sv_write = now
            slack = SV_SETTLE_SLACK * float(pid.get('sv_tolerance', SV_TOLERANCE))
            low, high = (target, target) if current is None else (min(target, current), max(target, current))
            self._control.sv_settle_range = (low - slack, high + slack)
            if uncap:
                # lifting the cap with the PID off is how a client hands the heat to the user: stand the watchdog down
                self._control.watchdog_armed = False
            else:
                self._arm_watchdog()
        self._adapter.set_sv(target)
        return self._json({'requested': value, 'sv': target, 'clamped': target != value})

    async def handle_pid(self, request:web.Request) -> web.Response:
        data = await self._read_json(request)
        if data is None:
            return self._error(400, 'expected a JSON object')
        on = data.get('on')
        mode = data.get('mode')
        lookahead = data.get('lookahead')
        if on is None and mode is None and lookahead is None:
            return self._error(400, 'expected at least one of on, mode, lookahead')
        if on is not None and not isinstance(on, bool):
            return self._error(400, 'on must be true or false')
        if mode is not None and mode not in SETTABLE_SV_MODES:
            return self._error(400, f"mode must be one of {', '.join(SETTABLE_SV_MODES)}")
        if lookahead is not None and (not isinstance(lookahead, int) or isinstance(lookahead, bool) or not 0 <= lookahead <= MAX_LOOKAHEAD):
            return self._error(400, f'lookahead must be an integer 0..{MAX_LOOKAHEAD} (seconds)')
        if not self._adapter.pid_info().get('available'):
            return self._error(409, 'no PID configured in Artisan')
        if mode == 'background' and not self._adapter.background_info().get('loaded'):
            return self._error(409, 'no background profile loaded and shown')
        # switching off (alone) is the safe direction: accepted even when locked or rate limited
        only_off = on is False and mode is None and lookahead is None
        if not only_off:
            self._check_manual_override()
        now = time.monotonic()
        with self._lock:
            if not only_off:
                locked = self._write_lock_error()
                if locked is not None:
                    return locked
                if self._too_soon(self._control.last_pid_write, now):
                    return self._error(429, f'PID changed less than {self._config.min_interval}s ago')
                self._arm_watchdog()
            if on is not None:
                self._control.expected_pid = on
            if mode is not None:
                self._control.expected_mode = mode
                if mode != 'manual':
                    self._control.expected_sv = None # the SV now follows the mode
            self._control.last_pid_write = now
        if on is False:
            self._adapter.set_pid(False) # off first
        if lookahead is not None:
            self._adapter.set_pid_lookahead(lookahead)
        if mode is not None:
            self._adapter.set_pid_mode(mode) # before on, so the PID starts in the requested mode
        if on is True:
            self._adapter.set_pid(True)
        result:dict[str, Any] = {}
        for key, val in (('pid', on), ('mode', mode), ('lookahead', lookahead)):
            if val is not None:
                result[key] = val
        return self._json(result)

    async def handle_background(self, request:web.Request) -> web.Response:
        """Shift the background profile: temperature (up +) and/or time (later +). With the PID
        following the background, this moves the target curve, e.g. 'run 5F hotter from here'."""
        data = await self._read_json(request)
        if data is None:
            return self._error(400, 'expected a JSON object')
        temp = data.get('shift_temp', 0)
        time_s = data.get('shift_time', 0)
        for name, val in (('shift_temp', temp), ('shift_time', time_s)):
            if not isinstance(val, int) or isinstance(val, bool):
                return self._error(400, f'{name} must be an integer')
        if temp == 0 and time_s == 0:
            return self._error(400, 'expected a non-zero shift_temp and/or shift_time')
        if abs(time_s) > MAX_BACKGROUND_TIME_SHIFT:
            return self._error(422, f'shift_time exceeds {MAX_BACKGROUND_TIME_SHIFT}s')
        bg = self._adapter.background_info()
        if not bg.get('loaded'):
            return self._error(409, 'no background profile loaded and shown')
        # a move must not make the PID target jump: a time shift can land the lookup point in a very
        # different part of the curve (e.g. before the background's CHARGE, at charge temperature)
        limit = self._config.max_sv_step if self._config.max_sv_step > 0 else DEFAULT_MAX_TARGET_JUMP.get(str(bg.get('unit')), 11.0)
        if abs(temp) > limit:
            return self._error(422, f'shift_temp {abs(temp)} exceeds the target jump limit {limit}')
        if time_s:
            targets = self._adapter.background_targets(time_s)
            if targets is not None:
                current, shifted = targets
                if shifted is None:
                    return self._error(422, 'shift_time would move the target outside the background profile')
                if abs(shifted + temp - current) > limit:
                    return self._error(422, f'shift would move the PID target from {current:.1f} to {shifted + temp:.1f} '
                                            f'(limit {limit}); use smaller steps')

        self._check_manual_override()
        now = time.monotonic()
        with self._lock:
            locked = self._write_lock_error()
            if locked is not None:
                return locked
            if self._too_soon(self._control.last_shift_write, now):
                return self._error(429, f'background moved less than {self._config.min_interval}s ago')
            shift = (int(bg.get('shift_temp', 0)) + temp, int(bg.get('shift_time', 0)) + time_s)
            self._control.expected_shift = shift
            self._control.last_shift_write = now
            if self._control.align_signature is None or self._control.align_signature[0] != bg.get('title'):
                self._control.align_signature = (bg.get('title'), self._adapter.is_recording(), self._adapter.event_signature())
                self._control.align_changed = None
            self._arm_watchdog()
        self._adapter.shift_background(temp, time_s)
        return self._json({'shift_temp': shift[0], 'shift_time': shift[1]})

    async def handle_event(self, request:web.Request) -> web.Response:
        data = await self._read_json(request)
        if data is None:
            return self._error(400, 'expected a JSON object')
        name = data.get('event')
        if name not in EVENT_NAMES:
            return self._error(400, f"event must be one of {', '.join(EVENT_NAMES)}")
        if not self._adapter.is_recording():
            return self._error(409, 'not recording')
        self._adapter.mark_event(name)
        return self._json({'event': name})

    async def handle_stop(self, _request:web.Request) -> web.Response:
        """Emergency stop: PID off and the fallback slider value applied (e.g. heat to 0),
        then all writes locked until /release. Always accepted."""
        with self._lock:
            self._control.stopped = True
            plan = self._plan_fallback(bool(self._adapter.pid_info().get('available')))
        _log.warning('WebAPI stop requested')
        self._apply_fallback(*plan)
        pid_off, n, value = plan
        actions = (['pid off'] if pid_off else []) + ([f'slider {n} = {value}'] if n >= 0 else [])
        result:dict[str, Any] = {'actions': actions, 'control': self._control_info()}
        if not actions:
            result['warning'] = 'no PID and no fallback slider configured; writes locked but nothing was changed'
        elif n < 0:
            result['warning'] = 'no fallback slider configured; only the PID was switched off'
        return self._json(result)

    async def handle_release(self, _request:web.Request) -> web.Response:
        with self._lock:
            self._control.override = False
            self._control.override_reason = ''
            self._control.manual_sliders.clear()
            self._control.watchdog_tripped = False
            self._control.stopped = False
            self._control.fallback_locked_at = None
            # re-baseline expectations against the current slider positions / PID state
            for n in list(self._control.expected):
                self._control.expected[n] = self._adapter.slider_value(n)
            if self._control.expected_sv is not None or self._control.expected_pid is not None:
                pid = self._adapter.pid_info()
                if self._control.expected_sv is not None:
                    sv = pid.get('sv')
                    # SV not in manual mode or unknown: stop tracking until the API sets it again
                    self._control.expected_sv = sv if sv is not None and pid.get('mode') == 'manual' else None
                if self._control.expected_pid is not None:
                    self._control.expected_pid = bool(pid.get('active'))
            if self._control.expected_mode is not None:
                self._control.expected_mode = self._adapter.pid_info().get('mode')
            if self._control.expected_shift is not None:
                bg = self._adapter.background_info()
                self._control.expected_shift = (int(bg.get('shift_temp', 0)), int(bg.get('shift_time', 0)))
        return self._json({'control': self._control_info()})

    # ---------------------------------------------------------------- watchdog

    def watchdog_tick(self) -> bool:
        """Checks the watchdog; returns True if it tripped on this tick. Exposed for tests."""
        with self._lock:
            c = self._control
            recording = self._adapter.is_recording()
            if c.watchdog_tripped and not c.stopped and not recording:
                # the roast it guarded has ended and its fallback was applied: a trip must not carry over
                # into the next roast (an explicit /stop still needs /release)
                c.watchdog_tripped = False
                c.fallback_locked_at = None
                _log.info('WebAPI watchdog trip cleared: roast ended')
                return False
            if not c.watchdog_armed or c.watchdog_tripped or c.active_waits > 0 or self._config.watchdog_timeout <= 0:
                return False
            if not recording or self._dropped():
                # nothing to guard after DROP: a client that exits at DROP must not trip it during cooling
                c.watchdog_armed = False
                return False
            if time.monotonic() - c.last_seen < self._config.watchdog_timeout:
                return False
            c.watchdog_tripped = True
            plan = self._plan_fallback(self._config.watchdog_pid_off and bool(self._adapter.pid_info().get('active')))
        _log.warning('WebAPI watchdog tripped after %ss without requests', self._config.watchdog_timeout)
        self._apply_fallback(*plan)
        return True

    def _plan_fallback(self, pid_off:bool) -> tuple[bool, int, int]:
        """Records the fallback (PID off, fallback slider value) as the expected state so it is
        not mistaken for a manual override. Call with self._lock held; then call _apply_fallback."""
        c = self._control
        now = time.monotonic()
        if pid_off:
            c.expected_pid = False
            c.last_pid_write = now
        fallback = self.fallback()
        if fallback is None:
            return pid_off, -1, 0
        n, value = fallback
        c.expected[n] = value
        c.last_write[n] = now
        c.fallback_locked_at = now
        return pid_off, n, value

    def fallback(self) -> tuple[int, int]|None:
        """The (slider, value) applied by /stop and the watchdog, or None if there is none."""
        n = self._config.watchdog_slider
        if n == FALLBACK_AUTO:
            heat = self._adapter.heat_slider()
            if heat is None or not 0 <= heat < self._adapter.slider_count():
                return None
            return heat, self._adapter.slider_limits(heat)[0]
        if 0 <= n < self._adapter.slider_count():
            lo, hi = self._adapter.slider_limits(n)
            return n, int(min(max(self._config.watchdog_value, lo), hi))
        return None

    def _apply_fallback(self, pid_off:bool, n:int, value:int) -> None:
        # PID off first, so a hardware PID does not override the fallback slider value
        if pid_off:
            self._adapter.set_pid(False)
        if n >= 0:
            # force: send even if the slider already shows the value (an earlier command may have been lost)
            self._adapter.set_slider(n, value, force=True)
            with self._lock:
                self._control.last_fallback_send = time.monotonic()

    def fallback_confirmed(self) -> bool|None:
        """True if the machine confirmed the fallback value, False if it reports another value,
        None if the machine does not report it (or there is no fallback)."""
        fb = self.fallback()
        if fb is None:
            return None
        actual = self._adapter.slider_machine_value(fb[0])
        if actual is None:
            return None
        return abs(actual - fb[1]) < 0.5

    def fallback_resend_tick(self) -> bool:
        """While stopped or tripped, re-sends the fallback value every FALLBACK_RESEND seconds until the
        machine confirms it once (or, if it cannot confirm, for FALLBACK_RESEND_UNCONFIRMED seconds).
        Never re-sends while the PID is on, nor after the first confirmation (seen 2026-11-22: re-sending
        Burner 0 fought the user's PID preheat while the API was still locked).
        Returns True if it re-sent. Exposed for tests."""
        with self._lock:
            c = self._control
            if not (c.stopped or c.watchdog_tripped) or c.last_fallback_send is None or c.fallback_locked_at is None:
                return False
            now = time.monotonic()
            if now - c.last_fallback_send < FALLBACK_RESEND:
                return False
            locked_for = now - c.fallback_locked_at
        fb = self.fallback()
        if fb is None:
            return False
        if self._adapter.pid_info().get('active'):
            # someone switched the PID on: they are heating on purpose; never fight that
            return False
        confirmed = self.fallback_confirmed()
        if confirmed:
            # the cut is in effect; after this, a different machine value is the user's doing (e.g. a manual
            # heat-up while still locked), so stop re-sending for this lock
            with self._lock:
                self._control.fallback_locked_at = None
            return False
        if confirmed is None and locked_for > FALLBACK_RESEND_UNCONFIRMED:
            return False
        if confirmed is False:
            _log.warning('WebAPI: machine still reports %s for slider %s; re-sending fallback %s',
                         self._adapter.slider_machine_value(fb[0]), fb[0], fb[1])
        self._adapter.set_slider(fb[0], fb[1], force=True, record=False)
        with self._lock:
            self._control.last_fallback_send = time.monotonic()
        return True

    async def _watchdog_loop(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            try:
                self.watchdog_tick()
                self.fallback_resend_tick()
            except Exception as e: # pylint: disable=broad-except
                _log.exception(e)

    # ---------------------------------------------------------------- sampling hook

    def notify_sample(self) -> None:
        """Called from the GUI thread after each sample; wakes long-poll waiters."""
        loop = self._loop
        if loop is not None:
            with suppress(RuntimeError): # loop closed
                loop.call_soon_threadsafe(self._pulse)

    def _pulse(self) -> None:
        event = self._sample_event
        if event is not None:
            event.set()
            # waiters woken by this set() re-check and then wait on the new event
            self._sample_event = asyncio.Event()

    # ---------------------------------------------------------------- lifecycle

    async def _startup(self) -> None:
        self._runner = web.AppRunner(self.app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self._config.host, self._config.port)
        await asyncio.wait_for(site.start(), 0.7)

    @staticmethod
    def _run_loop(loop:asyncio.AbstractEventLoop) -> None:
        asyncio.set_event_loop(loop)
        try:
            loop.run_forever()
            for task in asyncio.all_tasks(loop):
                task.cancel()
            for t in [t for t in asyncio.all_tasks(loop) if not (t.done() or t.cancelled())]:
                with suppress(asyncio.CancelledError):
                    loop.run_until_complete(t)
        except Exception as e: # pylint: disable=broad-except
            _log.exception(e)
        finally:
            loop.close()

    def start(self) -> bool:
        _log.info('start WebAPI on %s:%s', self._config.host, self._config.port)
        self._loop = asyncio.new_event_loop()
        self._thread = Thread(target=self._run_loop, args=(self._loop,), daemon=True)
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self._startup(), self._loop).result()
        return True

    def stop(self) -> None:
        _log.info('stop WebAPI')
        loop = self._loop
        if loop is not None:
            # end pending long-polls first; aiohttp's shutdown does not cope well with handlers still waiting
            self._closing = True
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(self._pulse)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with self._lock:
                    if self._control.active_waits == 0:
                        break
                time.sleep(0.02)
            if self._runner is not None:
                with suppress(Exception):
                    asyncio.run_coroutine_threadsafe(self._runner.cleanup(), loop).result(2)
            loop.call_soon_threadsafe(loop.stop)
            self._loop = None
        if self._thread is not None:
            self._thread.join()
            self._thread = None


class AppAdapter:
    """Binds the API to the running Artisan ApplicationWindow.

    Reads happen on the API thread against lists the sampling/GUI threads append to;
    each read takes a length snapshot first so an append mid-read is harmless.
    Writes go through queued Qt signals and therefore execute in the GUI thread."""

    def __init__(self, aw:'ApplicationWindow') -> None:
        self.aw = aw

    def slider_count(self) -> int: # pylint: disable=no-self-use
        return 4

    def slider_value(self, n:int) -> int:
        return int(self.aw.eventslidervalues[n])

    def slider_limits(self, n:int) -> tuple[int, int]:
        return int(self.aw.eventslidermin[n]), int(self.aw.eventslidermax[n])

    def slider_step(self, n:int) -> int:
        return int(self.aw.eventSliderStepSize(n))

    def slider_tolerance(self, n:int) -> int:
        # with an active quantifier the slider follows a (machine) reading rounded to the quantifier step
        if self.aw.eventquantifieractive[n]:
            return {1: 10, 2: 5}.get(int(self.aw.eventquantifiercoarse[n]), 1)
        return 1

    def heat_slider(self) -> int|None:
        # the slider Artisan's PID drives as heat (pidPositiveTarget: 0 none, 1..4 sliders)
        target = int(self.aw.pidcontrol.pidPositiveTarget)
        return target - 1 if 1 <= target <= 4 else None

    def pid_info(self) -> dict[str, Any]:
        aw = self.aw
        pc = aw.pidcontrol
        # Fuji PIDs (device 0) are driven through a different code path and are not supported (yet)
        external = pc.externalPIDControl()
        available = aw.qmc.device != 0 and (external in {1, 2, 3} or bool(aw.qmc.Controlbuttonflag))
        mode = SV_MODES[pc.svMode] if 0 <= pc.svMode < len(SV_MODES) else str(pc.svMode)
        source = {1: 'BT', 2: 'ET'}.get(pc.pidSource, 'extra')
        kind = ('software', 'modbus', 's7', 'tc4', 'kaleido')[external] if 0 <= external <= 4 else 'unknown'
        # The Kaleido keeps its target in whole degrees C and Artisan syncs the SV back from the
        # machine, rounded to whole display units; a requested SV can settle up to ~1C lower.
        sv_tolerance = (3.0 if aw.qmc.mode == 'F' else 1.5) if kind == 'kaleido' else SV_TOLERANCE
        return {
            'available': available,
            'active': bool(pc.pidActive),
            'sv': self._r(pc.sv),
            'sv_min': float(pc.svSliderMin),
            'sv_max': float(pc.svSliderMax),
            'mode': mode,
            'source': source,
            'kind': kind,
            'sv_tolerance': sv_tolerance,
            'lookahead': int(pc.svLookahead),
        }

    def set_sv(self, value:float) -> None:
        self.aw.setSVSignal.emit(float(value))

    def set_pid_mode(self, mode:str) -> None:
        self.aw.pidModeSignal.emit(SV_MODES.index(mode))

    def set_pid_lookahead(self, seconds:int) -> None:
        self.aw.pidLookaheadSignal.emit(int(seconds))

    def background_info(self) -> dict[str, Any]:
        qmc = self.aw.qmc
        loaded = bool(qmc.background) and len(qmc.timeB) > 0 # PID follow mode needs it shown
        return {
            'loaded': loaded,
            'title': str(qmc.titleB) if loaded else None,
            'charged': loaded and qmc.timeindexB[0] > -1,
            'shift_temp': int(qmc.backgroundprofile_moved_y),
            'shift_time': int(qmc.backgroundprofile_moved_x),
            'unit': str(qmc.mode),
        }

    def background_targets(self, time_s:int) -> tuple[float, float|None]|None:
        """The background-follow target now and after moving the background time_s later, both at the
        PID's lookup point (absolute time + lookahead, as PIDcontrol.calcSV). None if not applicable
        (not recording after CHARGE, or no current target)."""
        qmc = self.aw.qmc
        pc = self.aw.pidcontrol
        if not qmc.flagstart or qmc.timeindex[0] < 0 or not qmc.timex:
            return None
        at = qmc.backgroundSmoothedETat if pc.pidSource == 2 else qmc.backgroundSmoothedBTat
        t = qmc.timex[-1] + pc.svLookahead
        current = at(t)
        if current == -1:
            return None
        shifted = at(t - time_s) # moving the background later by s shows its value from s earlier
        return float(current), (None if shifted == -1 else float(shifted))

    def shift_background(self, temp:int, time_s:int) -> None:
        sig = self.aw.qmc.moveBackgroundSignal
        if temp:
            sig.emit('up' if temp > 0 else 'down', abs(temp))
        if time_s:
            sig.emit('right' if time_s > 0 else 'left', abs(time_s))

    def set_pid(self, on:bool) -> None:
        if on:
            self.aw.pidOnSignal.emit()
        else:
            self.aw.pidOffSignal.emit()

    def is_recording(self) -> bool:
        return bool(self.aw.qmc.flagstart)

    def event_signature(self) -> tuple[int, ...]:
        return tuple(self.aw.qmc.timeindex)

    def set_slider(self, n:int, value:int, force:bool = False, record:bool = True) -> None:
        # value, etype, record, fire_slider_action, force (resend even if the slider already shows the value)
        self.aw.addEventSignal.emit(value, n, record, True, force)

    def slider_machine_value(self, n:int) -> float|None:
        """The value the machine last confirmed for slider n, if its action is a Kaleido command
        (e.g. kaleido(HP,{}) -> HP); None if unknown or not confirmable."""
        kaleido = getattr(self.aw, 'kaleido', None)
        if kaleido is None or not 0 <= n < len(self.aw.eventslidercommands):
            return None
        m = re.match(r'\s*kaleido\(\s*(\w+)\s*,', str(self.aw.eventslidercommands[n]))
        if m is None:
            return None
        v = kaleido.get_state(m.group(1))
        return float(v) if isinstance(v, (int, float)) and v != -1 else None

    def mark_event(self, name:str) -> None:
        qmc = self.aw.qmc
        signals = {
            'CHARGE': qmc.markChargeSignal,
            'DRY': qmc.markDRYSignal,
            'FCs': qmc.markFCsSignal,
            'FCe': qmc.markFCeSignal,
            'SCs': qmc.markSCsSignal,
            'SCe': qmc.markSCeSignal,
            'DROP': qmc.markDropSignal,
            'COOL': qmc.markCoolSignal,
        }
        signals[name].emit(False) # noaction=False: fire the configured button actions as a user click would

    @staticmethod
    def _r(v:float|None, digits:int = 1) -> float|None:
        if v is None or v == -1 or math.isnan(v): # None, Artisan's -1 'no value', NaN
            return None
        return round(float(v), digits)

    def snapshot(self) -> dict[str, Any]:
        aw = self.aw
        qmc = aw.qmc
        recording = bool(qmc.flagstart)
        timex = qmc.timex if recording else qmc.on_timex
        temp1 = qmc.temp1 if recording else qmc.on_temp1
        temp2 = qmc.temp2 if recording else qmc.on_temp2
        length = min(len(timex), len(temp1), len(temp2))
        timeindex = list(qmc.timeindex)
        charge_idx = timeindex[0]
        charged = recording and -1 < charge_idx < length
        t0 = timex[charge_idx] if charged else (timex[0] if length else 0.0)

        state:dict[str, Any] = {
            'unit': qmc.mode,
            'monitoring': bool(qmc.flagon),
            'recording': recording,
            'charged': charged,
            # roast time: since CHARGE, or since START before CHARGE; None while only monitoring
            # (the on_* buffers are a rolling window, so their span is meaningless)
            'time': round(timex[length - 1] - t0, 1) if recording and length else None,
            'bt': self._r(temp2[length - 1]) if length else None,
            'et': self._r(temp1[length - 1]) if length else None,
            'bt_ror': self._r(qmc.rateofchange2),
            'et_ror': self._r(qmc.rateofchange1),
            'bt_background': None,
        }
        if charged and qmc.background and length:
            with suppress(Exception):
                # relative=True: align to the background's own CHARGE, not its file start
                state['bt_background'] = self._r(qmc.backgroundSmoothedBTat(timex[length - 1] - t0, relative=True))

        events:dict[str, Any] = {}
        if recording:
            for i, name in enumerate(EVENT_NAMES):
                idx = timeindex[i] if i < len(timeindex) else 0
                is_set = (-1 < idx < length) if i == 0 else (0 < idx < length)
                events[name] = {'time': round(timex[idx] - t0, 1), 'bt': self._r(temp2[idx])} if is_set and charged else None
        state['events'] = events

        state['sliders'] = [
            {
                'slider': n,
                'name': str(qmc.etypes[n]),
                'value': int(aw.eventslidervalues[n]),
                'min': int(aw.eventslidermin[n]),
                'max': int(aw.eventslidermax[n]),
                'step': self.slider_step(n),
                'visible': bool(aw.eventslidervisibilities[n]),
            } for n in range(4)
        ]
        state['pid'] = self.pid_info()
        state['background'] = self.background_info()
        kaleido = getattr(aw, 'kaleido', None)
        if kaleido is not None:
            # raw machine state as last reported by the Kaleido: heating (HS), auto heating / PID (AH),
            # heater power (HP), fan (FC), drum (RC); -1 if not reported yet
            state['machine'] = {var: kaleido.get_state(var) for var in ('HS', 'AH', 'HP', 'FC', 'RC')}
        return state
