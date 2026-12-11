"""Maya adapter with main-thread host calls and a reconnecting socket worker."""
import json
import math
import os
import queue
import re
import sqlite3
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from fractions import Fraction
from contextlib import closing, contextmanager
from .client import (Client, EndpointUnavailable, InstanceSelectionRequired, OpenFrameError,
                     discover_endpoints, endpoint_directory, endpoint_process_exited, validate_timeout)
from .paths import local_path
from .capture import CaptureResult, CaptureSettings, TimelineSound, MAX_SEQUENCE_FRAMES, VIEWER_PANES

_DIRECTIONS = {"off", "maya_to_openframe", "openframe_to_maya", "bidirectional"}


@dataclass(frozen=True)
class SyncMapping:
    offset: float = 0.0
    multiplier: float = 1.0
    from_range_start: bool = False

    def __post_init__(self):
        if not math.isfinite(self.offset) or abs(self.offset) > 1e9:
            raise ValueError("Offset must be finite and within +/-1e9")
        if not math.isfinite(self.multiplier) or not 0 < abs(self.multiplier) <= 1000:
            raise ValueError("Multiplier must be nonzero, finite and within +/-1000")
        if type(self.from_range_start) is not bool:
            raise ValueError("from_range_start must be boolean")

    def to_review(self, maya_frame, review_range_start=0):
        anchor = 1.0 if self.from_range_start else 0.0
        base = review_range_start if self.from_range_start else 0.0
        result = (maya_frame - anchor) * self.multiplier + base + self.offset
        # Explicit nearest frame, ties away from zero (not Python banker rounding).
        return int(math.floor(result + 0.5) if result >= 0 else math.ceil(result - 0.5))

    def to_maya(self, review_frame, review_range_start=0):
        anchor = 1.0 if self.from_range_start else 0.0
        base = review_range_start if self.from_range_start else 0.0
        return (review_frame - base - self.offset) / self.multiplier + anchor


@dataclass
class _CaptureImport:
    path: str
    method: str
    params: dict
    target: dict
    callback: object
    instance: str
    submitted: bool = False
    source_id: str = None


class MayaHost:
    """Small public-Maya-API boundary, replaced by FakeMaya in CI."""
    def __init__(self):
        import maya.cmds as cmds
        import maya.utils as utils
        from maya.api import OpenMaya
        self.cmds, self.utils, self.api = cmds, utils, OpenMaya

    @staticmethod
    def assert_main_thread():
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError("Maya operations must run on the main thread")

    def snapshot(self):
        self.assert_main_thread()
        return {"frame": float(self.cmds.currentTime(query=True)),
                "range_start": float(self.cmds.playbackOptions(query=True, minTime=True)),
                "range_end": float(self.cmds.playbackOptions(query=True, maxTime=True))}

    def schedule(self, callback):
        # Only callables are supplied. No string-based Python/MEL execution.
        self.utils.executeDeferred(callback)

    def set_time(self, value):
        self.assert_main_thread()
        self.cmds.currentTime(float(value), edit=True)

    def set_range(self, first, last):
        self.assert_main_thread()
        self.cmds.playbackOptions(minTime=float(first), maxTime=float(last))

    def add_time_callback(self, callback):
        self.assert_main_thread()
        return self.api.MDGMessage.addTimeChangeCallback(
            lambda value, _: callback(value.asUnits(self.api.MTime.uiUnit())))

    def remove_callback(self, callback_id):
        self.assert_main_thread()
        self.api.MMessage.removeCallback(callback_id)

    def playblast_range(self):
        """Read capture selection without changing the scene's playback range."""
        self.assert_main_thread()
        controls = self.cmds.lsUI(type="timeControl", long=True) or []
        if len(controls) > 1:
            raise OpenFrameError("Cannot identify a unique Maya Time Slider")
        if controls and self.cmds.timeControl(controls[0], query=True, rangeVisible=True):
            selected = self.cmds.timeControl(controls[0], query=True, rangeArray=True)
            if not isinstance(selected, (tuple, list)) or len(selected) != 2:
                raise OpenFrameError("Maya returned an invalid highlighted range")
            first, end_exclusive = map(float, selected)
            last = end_exclusive - 1.0
        else:
            first = float(self.cmds.playbackOptions(query=True, minTime=True))
            last = float(self.cmds.playbackOptions(query=True, maxTime=True))
        if not math.isfinite(first) or not math.isfinite(last) or last < first:
            raise OpenFrameError("Maya playblast range is invalid")
        return first, last

    def frame_rate(self):
        self.assert_main_thread()
        seconds = self.api.MTime(1.0, self.api.MTime.uiUnit()).asUnits(self.api.MTime.kSeconds)
        if not math.isfinite(seconds) or seconds <= 0:
            raise OpenFrameError("Maya returned an invalid time unit")
        rate = Fraction(1.0 / seconds).limit_denominator(1000000)
        if not 0.001 <= rate <= 1000 or rate.numerator > 1000000:
            raise OpenFrameError("Maya frame rate is outside the capture limits")
        return rate.numerator, rate.denominator

    def sound_snapshot(self, node=None):
        self.assert_main_thread()
        controls = self.cmds.lsUI(type="timeControl", long=True) or []
        if node is None:
            if len(controls) > 1:
                raise OpenFrameError("Cannot identify a unique Maya Time Slider; choose an audio source explicitly")
            if not controls:
                return None
            node = self.cmds.timeControl(controls[0], query=True, sound=True)
            if not node:
                return None
        elif not isinstance(node, str) or not node or not self.cmds.objExists(node) or self.cmds.nodeType(node) != "audio":
            raise OpenFrameError("The selected Maya audio source no longer exists")
        # Typed queries return state only; no scene node or preference is changed.
        path = local_path(self.cmds.sound(node, query=True, file=True))
        timing = {key: float(self.cmds.sound(node, query=True, **{key: True}))
                  for key in ("offset", "sourceStart", "sourceEnd", "endTime")}
        return TimelineSound(node, path, timing["offset"], timing["sourceStart"],
                             timing["sourceEnd"], timing["endTime"],
                             bool(self.cmds.sound(node, query=True, mute=True)),
                             bool(controls and self.cmds.timeControl(controls[0], query=True, displaySound=True)))

    def capture(self, path, first, last, settings, sound):
        self.assert_main_thread()
        options = {"filename": path, "startTime": first, "endTime": last,
                   "widthHeight": (settings.width, settings.height), "percent": settings.percent,
                   "quality": settings.quality,
                   "viewer": False, "forceOverwrite": False, "clearCache": False,
                   "showOrnaments": settings.show_ornaments, "offScreen": settings.off_screen,
                   "throwOnError": True, "format": settings.format_name,
                   "useTraxSounds": False, "combineSound": False}
        # Maya 2024 treats sound="" as a sound-loading error, including when no
        # timeline sound exists. Omitting this optional flag captures silently.
        if settings.include_sound and settings.format_name != "image" and sound is not None and not sound.muted:
            options["sound"] = sound.node
        if settings.encoding is not None:
            options["compression"] = settings.encoding
        if settings.format_name == "image":
            options.update(framePadding=settings.padding, indexFromZero=True, rawFrameNumbers=False)
        return self.cmds.playblast(**options)


class Adapter:
    MAX_SYNC_HZ = 60

    def __init__(self, endpoint_path=None, *, host=None, client_factory=None, poll_interval=1 / 60,
                 timeout=0.75, pin_instance=False, preferred_instance=None, temp_directory=None):
        if not 1 / 60 <= poll_interval <= 5:
            raise ValueError("poll_interval must be between 1/60 and 5 seconds")
        timeout = validate_timeout(timeout)
        self.host = host or MayaHost()
        self.session_id = str(uuid.uuid4())
        self.name = "Maya {}".format(os.getpid())
        self._pin_instance = pin_instance
        self._endpoint_path = endpoint_path
        self._pinned_instance = None
        self._client_factory = client_factory or (lambda: Client(
            self._endpoint_path, cancel_event=self._stop, strict_selection=self._pin_instance,
            preferred_instance=preferred_instance))
        self._client = None
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._callback = None
        self._interval = poll_interval
        self._snapshot = {"frame": 1.0, "range_start": 1.0, "range_end": 120.0}
        self._sequence = 0
        self._sent_sequence = -1
        self._generation = 0
        self._applying = False
        self._suspended = 0
        self._pending_remote = None
        self._remote_scheduled = False
        self._last_remote_revision = None
        self._config = {"direction": "bidirectional", "offset": 0.0, "multiplier": 1.0,
                        "fromRangeStart": False, "timeoutSeconds": timeout}
        self._config_revision = -1
        self._config_pending = False
        self._commands = queue.Queue(maxsize=64)
        self._state = {"connected": False, "error": "", "status": {}, "running": False,
                       "phase": "disconnected", "endpoint": None}
        self.temp_directory = temp_directory
        self._history_path = None
        self._imports = deque()

    @property
    def state(self):
        with self._lock:
            return dict(self._state, config=dict(self._config))

    def start(self, direction="bidirectional", mapping=None):
        self.host.assert_main_thread()
        if self._thread and self._thread.is_alive():
            if self._stop.is_set():
                raise OpenFrameError("Previous adapter worker is still stopping")
            self.configure(direction=direction, mapping=mapping)
            return self
        self.configure(direction=direction, mapping=mapping)
        self._snapshot = self.host.snapshot()
        self._stop.clear()
        self._generation += 1
        self._callback = self.host.add_time_callback(self._time_changed)
        with self._lock:
            self._state.update(running=True, phase="connecting", error="")
        self._thread = threading.Thread(target=self._run, name="OpenFrame-Maya-" + self.session_id[:8], daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self.host.assert_main_thread()
        with self._lock:
            self._stop.set()
            self._generation += 1
            client = self._client
        self._wake.set()
        if client is not None:
            client.close()
        if self._callback is not None:
            self.host.remove_callback(self._callback)
            self._callback = None
        # The worker never blocks waiting for Maya; joining cannot depend on idle.
        thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._lock:
            self._pending_remote = None
            self._remote_scheduled = False
            self._state.update(running=False, connected=False, phase="disconnected")

    def configure(self, *, direction=None, mapping=None, timeout=None):
        if direction is not None and direction not in _DIRECTIONS:
            raise ValueError("Unknown synchronization direction")
        if mapping is not None and not isinstance(mapping, SyncMapping):
            raise TypeError("mapping must be SyncMapping")
        if timeout is not None:
            timeout = validate_timeout(timeout)
        client = None
        with self._lock:
            if direction is not None:
                self._config["direction"] = direction
            if mapping is not None:
                self._config.update(offset=mapping.offset, multiplier=mapping.multiplier,
                                    fromRangeStart=mapping.from_range_start)
            if timeout is not None and timeout != self._config["timeoutSeconds"]:
                self._config["timeoutSeconds"] = timeout
                self._generation += 1
                self._pending_remote = None
                self._remote_scheduled = False
                client = self._client
            self._config_pending = True
            self._sequence += 1
        if client is not None:
            client.close()
        self._wake.set()

    def _time_changed(self, frame=None):
        self.host.assert_main_thread()
        if frame is None:  # Hosts using the original no-argument callback.
            frame = self.host.snapshot()["frame"]
        with self._lock:
            self._snapshot["frame"] = frame
            if self._applying or self._suspended or self._config["direction"] not in ("maya_to_openframe", "bidirectional"):
                return
            self._pending_remote = None
            self._sequence += 1
        self._wake.set()

    def _queue_remote(self, frame, sequence=None):
        with self._lock:
            if self._config["direction"] == "bidirectional" and sequence is not None and sequence != self._sequence:
                return  # Maya moved while the status request was in flight.
            self._pending_remote = frame
            if self._remote_scheduled:
                return
            self._remote_scheduled = True
            generation = self._generation

        def apply():
            self.host.assert_main_thread()
            with self._lock:
                if generation != self._generation or self._stop.is_set():
                    return
                frame = self._pending_remote
                self._pending_remote = None
                self._remote_scheduled = False
                if self._suspended or frame is None:
                    return
                if self._config["direction"] not in ("openframe_to_maya", "bidirectional"):
                    return
                self._applying = True
            try:
                self.host.set_time(frame)
                with self._lock:
                    self._snapshot = self.host.snapshot()
            except Exception as error:
                with self._lock:
                    self._state["error"] = "Maya time update failed: {}".format(error)
            finally:
                with self._lock:
                    self._applying = False
        self.host.schedule(apply)

    def request(self, method, callback=None, **params):
        """Queue an API operation. Optional result/error callback runs on Maya main thread."""
        if self._stop.is_set() or not self._thread or not self._thread.is_alive():
            raise OpenFrameError("Adapter is not running")
        self._commands.put_nowait((method, params, callback))
        self._wake.set()

    def _complete(self, callback, result=None, error=None, generation=None):
        if callback:
            generation = self._generation if generation is None else generation
            def deliver():
                if generation == self._generation and not self._stop.is_set():
                    callback(result, error)
            self.host.schedule(deliver)

    def _run(self):
        backoff = 0.1
        while not self._stop.is_set():
            try:
                if self._client is None:
                    with self._lock:
                        if self._stop.is_set():
                            break
                        self._client = self._client_factory()
                        config = dict(self._config)
                        snapshot = dict(self._snapshot)
                        generation = self._generation
                        self._client.timeout = config["timeoutSeconds"]
                    handshake = self._client.connect()
                    if self._pin_instance:
                        if self._pinned_instance is not None and handshake["instance"] != self._pinned_instance:
                            raise InstanceSelectionRequired("The selected instance was replaced. Press Connect to select it again.")
                        self._pinned_instance = handshake["instance"]
                        self._endpoint_path = self._client.endpoint_path
                    status = self._client.call("maya.register", sessionId=self.session_id, name=self.name,
                                               pid=os.getpid(), mayaRangeStart=snapshot["range_start"], **config)
                    self._last_remote_revision = None
                    self._sent_sequence = -1
                    with self._lock:
                        if generation != self._generation or self._stop.is_set():
                            raise OpenFrameError("Connection was superseded")
                        self._state.update(connected=True, phase="connected", error="", status=status,
                                           endpoint=self._endpoint_path, instance=self._pinned_instance)
                    backoff = 0.1
                self._wake.clear()
                started = time.monotonic()
                if self._cycle():
                    # Coalesce a burst, but let the first change after idle wake the worker.
                    if self._stop.wait(max(0, started + 1 / self.MAX_SYNC_HZ - time.monotonic())):
                        break
                self._wake.wait(max(0, started + self._interval - time.monotonic()))
            except (OSError, ValueError, OpenFrameError) as error:
                with self._lock:
                    self._generation += 1
                    self._pending_remote = None
                    self._remote_scheduled = False
                    self._config_revision = -1
                    if isinstance(error, InstanceSelectionRequired):
                        phase = "selection"
                    elif isinstance(error, EndpointUnavailable) or self._pinned_instance is not None:
                        phase = "waiting"
                    else:
                        phase = "error"
                    self._state.update(connected=False, phase=phase, error=str(error))
                if self._client:
                    self._client.close()
                    self._client = None
                if self._stop.wait(backoff):
                    break
                backoff = min(5.0, backoff * 2)
        if self._client:
            # TCP disconnect marks this session offline; never wait for a final
            # unregister response after stop has cancelled the transport.
            self._client.close()
            self._client = None
        while True:
            try:
                _, _, callback = self._commands.get_nowait()
            except queue.Empty:
                break
            self._complete(callback, error=OpenFrameError("Adapter stopped"))
        while self._imports:
            self._finish_import(None, OpenFrameError("Adapter stopped"))

    def _cycle(self):
        with self._lock:
            generation = self._generation
            config = dict(self._config)
            pending_config = self._config_pending
            self._config_pending = False
        if pending_config:
            try:
                self._client.call("maya.configure", sessionId=self.session_id, config=config)
            except (OpenFrameError, OSError):
                with self._lock:
                    self._config_pending = True
                raise
        # Bounded drain keeps synchronization responsive during queued UI work.
        for _ in range(8):
            try:
                method, params, callback = self._commands.get_nowait()
            except queue.Empty:
                break
            try:
                result = self._client.call(method, **params)
                self._complete(callback, result=result, generation=generation)
            except OpenFrameError as error:
                self._complete(callback, error=error, generation=generation)
                if not self._client.connected:
                    raise
        with self._lock:
            config = dict(self._config)
            snapshot, sequence = dict(self._snapshot), self._sequence
            suspended = self._suspended
        send_frame = (not suspended and config["direction"] in ("maya_to_openframe", "bidirectional")
                      and sequence != self._sent_sequence)
        params = {"sessionId": self.session_id}
        if send_frame:
            params["mayaFrame"] = snapshot["frame"]
        # The server applies its current direction/mapping/range atomically;
        # no stale client-side offset can move the frame after a UI config edit.
        status = self._client.call("maya.sync", **params)
        server_config = status.get("maya", {})
        with self._lock:
            if generation != self._generation or self._stop.is_set():
                raise OpenFrameError("Synchronization was superseded")
            revision = server_config.get("configRevision", -1)
            if revision != self._config_revision and not self._config_pending:
                candidate = {key: server_config.get(key, self._config[key]) for key in self._config}
                SyncMapping(candidate["offset"], candidate["multiplier"], candidate["fromRangeStart"])
                candidate["timeoutSeconds"] = validate_timeout(candidate["timeoutSeconds"])
                if candidate["direction"] not in _DIRECTIONS:
                    raise OpenFrameError("Invalid server sync direction")
                if candidate != self._config:
                    self._sequence += 1
                self._config = candidate
                self._config_revision = revision
            config = dict(self._config)
            self._client.timeout = config["timeoutSeconds"]
            self._state.update(connected=True, status=status, error="")
        mapping = SyncMapping(config["offset"], config["multiplier"], config["fromRangeStart"])
        if suspended:
            return
        direction = config["direction"]
        if send_frame and status.get("syncFrameApplied"):
            self._sent_sequence = sequence
        remote_revision = status.get("frameRevision")
        if direction in ("openframe_to_maya", "bidirectional") and remote_revision != self._last_remote_revision:
            if not (send_frame and status.get("syncFrameApplied")) and status.get("frameOrigin") != self.session_id:
                frame = mapping.to_maya(status["frame"], status.get("rangeIn", 0))
                self._queue_remote(frame, sequence)
        self._last_remote_revision = remote_revision
        self._advance_import(status)
        return send_frame

    def send_range(self):
        """Explicitly copy Maya range to OpenFrame; never automatic scene edits."""
        self.host.assert_main_thread()
        snapshot = self.host.snapshot()
        with self._lock:
            config = dict(self._config)
            range_start = self._state["status"].get("rangeIn", 0)
        mapping = SyncMapping(config["offset"], config["multiplier"], config["fromRangeStart"])
        frames = sorted((mapping.to_review(snapshot["range_start"], range_start),
                         mapping.to_review(snapshot["range_end"], range_start)))
        self.request("range.set", first=max(0, frames[0]), last=max(0, frames[1]))

    def receive_range(self):
        """Explicitly copy the latest OpenFrame range to Maya."""
        self.host.assert_main_thread()
        with self._lock:
            status = dict(self._state["status"])
            config = dict(self._config)
        if not self._state["connected"] or status.get("rangeOut", -1) < 0:
            raise OpenFrameError("OpenFrame has no finite connected range")
        mapping = SyncMapping(config["offset"], config["multiplier"], config["fromRangeStart"])
        first = mapping.to_maya(status["rangeIn"], status["rangeIn"])
        last = mapping.to_maya(status["rangeOut"], status["rangeIn"])
        self.host.set_range(min(first, last), max(first, last))

    @staticmethod
    def default_temp_directory():
        return os.path.join(os.path.dirname(endpoint_directory()), "playblasts")

    def playblast_directory(self):
        self.host.assert_main_thread()
        if not self.temp_directory:
            root = self.default_temp_directory()
            for directory in (os.path.dirname(root), root):
                os.makedirs(local_path(directory, output=True, directory=True), exist_ok=True)
            self.temp_directory = root
        return local_path(self.temp_directory, directory=True)

    @contextmanager
    def _capture_history(self):
        if self._history_path is None:
            directory = local_path(os.path.dirname(endpoint_directory()), output=True, directory=True)
            os.makedirs(directory, exist_ok=True)
            self._history_path = os.path.join(directory, "capture-history.sqlite")
        with closing(sqlite3.connect(local_path(self._history_path, output=True))) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS captures "
                       "(root TEXT, name TEXT, identity TEXT, PRIMARY KEY(root, name))")
            yield db

    @staticmethod
    def _identity(path, directory=False):
        info = os.stat(local_path(path, output=True, directory=directory), follow_symlinks=False)
        identity = (info.st_dev, info.st_ino)
        return identity if directory else identity + (info.st_size, info.st_mtime_ns)

    def _legacy_captures(self, root):
        # Older releases used playblasts/<session UUID>/<capture UUID> without an index.
        # Only their exact generated names in the original private folder are eligible.
        if os.path.normcase(root) != os.path.normcase(self.default_temp_directory()):
            return
        for session in os.scandir(root):
            if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", session.name):
                continue
            try:
                yield session.path, self._identity(session.path, True)
                for item in os.scandir(session.path):
                    capture_id, extension = os.path.splitext(item.name)
                    if not re.fullmatch(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}", capture_id):
                        continue
                    if extension in (".avi", ".webm"):
                        yield item.path, self._identity(item.path)
                    elif not extension:
                        yield item.path, self._identity(item.path, True)
                        for frame in os.scandir(item.path):
                            if re.fullmatch(r"frame\.[0-9]{1,12}\.(png|jpg|bmp|tif)", frame.name):
                                yield frame.path, self._identity(frame.path)
            except (OSError, ValueError):
                continue

    def _remember_capture(self, root, paths, sequence):
        entries = []
        for path in paths:
            try:
                entries.append((path, self._identity(path)))
            except (OSError, ValueError):
                continue  # A failed playblast can leave a partial sequence.
        if sequence:
            directory = os.path.dirname(paths[0])
            entries.append((directory, self._identity(directory, True)))
        with self._capture_history() as db:
            db.executemany("INSERT OR REPLACE INTO captures VALUES (?, ?, ?)",
                           ((os.path.normcase(root), os.path.relpath(path, root), json.dumps(identity))
                            for path, identity in entries))

    def _query_capture_references(self, targets, callback):
        """Check every open player, including when the Maya window is disconnected."""
        if not targets:
            callback(set(), None)
            return

        def query():
            protected = set()
            try:
                endpoints = discover_endpoints()
                if self.state["connected"] and self._endpoint_path and self._endpoint_path not in endpoints:
                    endpoints.append(self._endpoint_path)
                for endpoint in endpoints:
                    if endpoint_process_exited(endpoint):
                        continue
                    client = Client(endpoint, strict_selection=True, timeout=4)
                    try:
                        client.connect()
                    except EndpointUnavailable:
                        continue
                    try:
                        for path, directory in targets.items():
                            result = client.call("media.pathReferenced", **{"directory" if directory else "path": path})
                            if not isinstance(result, dict) or type(result.get("referenced")) is not bool:
                                raise OpenFrameError("Invalid path-reference response")
                            if result["referenced"]:
                                protected.add(path)
                            if len(targets) > 100:
                                time.sleep(.01)  # Stay within the API's 120 requests per second.
                    finally:
                        client.close()
            except (OSError, ValueError, OpenFrameError) as error:
                self.host.schedule(lambda error=error: callback(set(), error))
            else:
                self.host.schedule(lambda: callback(protected, None))
        threading.Thread(target=query, name="OpenFrame-Capture-References", daemon=True).start()

    def clear_playblasts(self, *, confirm, callback=None):
        """Clear owned, unchanged captures in the selected folder after confirmation."""
        self.host.assert_main_thread()
        if not callable(confirm):
            raise TypeError("A callable confirmation is required")
        root = self.playblast_directory()
        key = os.path.normcase(root)
        with self._capture_history() as db:
            owned = {os.path.join(root, name): tuple(json.loads(identity))
                     for name, identity in db.execute("SELECT name, identity FROM captures WHERE root=?", (key,))
                     if not os.path.isabs(name) and ".." not in name.replace("\\", "/").split("/")
                     and not os.path.splitdrive(name)[0]}
        owned.update(self._legacy_captures(root))

        def finish(result=None, error=None):
            if callback:
                callback(result, error)

        def target(path):
            parent = os.path.dirname(path)
            return parent if os.path.basename(path).startswith("frame.") and parent in owned else path

        def unchanged(path):
            return self._identity(path, len(owned[path]) == 2) == owned[path]

        # Check paths before asking a player about them. A manually removed file
        # must not make the reference query for every other capture fail.
        candidates, preserved, missing = [], [], []
        for path in owned:
            try:
                if unchanged(path):
                    candidates.append(path)
                else:
                    preserved.append(path)
            except FileNotFoundError:
                missing.append(path)
            except (ValueError, OSError):
                preserved.append(path)
        missing_dirs = {p for p in missing if len(owned[p]) == 2}
        missing.extend(p for p in preserved if target(p) in missing_dirs)
        preserved = [p for p in preserved if target(p) not in missing_dirs]
        changed = set(preserved)
        preserved.extend(p for p in candidates if target(p) in changed)
        candidates = [p for p in candidates if target(p) not in changed]
        candidates.sort(key=lambda p: (len(owned[p]) == 2, -p.count(os.sep)))

        def references(paths, done):
            self._query_capture_references({target(p): len(owned[target(p)]) == 2 for p in paths}, done)

        def checked(protected, error):
            if error:
                return finish(error=error)
            eligible = [path for path in candidates if target(path) not in protected]
            preserved.extend(path for path in candidates if target(path) in protected)
            if eligible and confirm(eligible, preserved) is not True:
                return finish({"removed": [], "preserved": preserved + eligible, "cancelled": True})

            def remove(referenced, error):
                if error:
                    return finish(error=error)
                removed = []
                for path in eligible:
                    try:
                        if target(path) in referenced or not unchanged(path):
                            preserved.append(path)
                            continue
                        if len(owned[path]) == 2:
                            os.rmdir(path)  # A directory containing unrelated files stays in place.
                        else:
                            os.unlink(path)
                        removed.append(path)
                    except (OSError, ValueError):
                        preserved.append(path)
                with self._capture_history() as db:
                    db.executemany("DELETE FROM captures WHERE root=? AND name=? AND identity=?",
                                   ((key, os.path.relpath(p, root), json.dumps(owned[p])) for p in removed + missing))
                finish({"removed": removed, "preserved": preserved, "cancelled": False})
            references(eligible, remove)
        references(candidates, checked)

    def playblast(self, path=None, *, viewer="A", width=CaptureSettings.width, height=CaptureSettings.height,
                  format_name="avi", timecode_offset=False, include_sound=True, callback=None):
        """Movie compatibility entry point: still returns the captured filename."""
        if format_name not in ("avi", "webm"):
            raise ValueError("Movie playblast supports AVI and WebM")
        result = self.capture(path, settings=CaptureSettings(format_name=format_name, width=width,
                              height=height, include_sound=include_sound), viewer=viewer,
                              timecode_offset=timecode_offset, callback=callback)
        return result.paths[0]

    def playblast_sequence(self, directory=None, *, viewer="A", width=CaptureSettings.width, height=CaptureSettings.height,
                           image_format="png", padding=4, timecode_offset=False, callback=None):
        """Capture into a new directory; return a typed result and import ONE source."""
        return self.capture(directory, settings=CaptureSettings(format_name="image",
                            compression=image_format, width=width, height=height, padding=padding,
                            include_sound=False), viewer=viewer, timecode_offset=timecode_offset,
                            callback=callback)

    def capture(self, path=None, *, settings=None, viewer="A", first=None, last=None,
                timecode_offset=False, callback=None, sound_node=None):
        """Capture on the main thread, then enqueue asynchronous import.

        For image capture path is a NEW directory, not a filename prefix. Movie
        path is an exact filename. Omitted path allocates a session-owned output.
        The return value describes completed files; callback reports import.
        """
        self.host.assert_main_thread()
        settings = settings if settings is not None else CaptureSettings()
        if not isinstance(settings, CaptureSettings):
            raise TypeError("settings must be CaptureSettings")
        if viewer != "None" and viewer not in VIEWER_PANES:
            raise ValueError("viewer must be A, B, C, D or None")
        if type(timecode_offset) is not bool:
            raise ValueError("timecode_offset must be boolean")
        if callback is not None and not callable(callback):
            raise TypeError("callback must be callable")
        if self._stop.is_set() or not self._thread or not self._thread.is_alive():
            raise OpenFrameError("Adapter is not running")
        with self._lock:
            if self._suspended:
                raise OpenFrameError("A capture is already in progress")
        if (first is None) != (last is None):
            raise ValueError("first and last must be provided together")
        snapshot = self.host.snapshot()
        capture_first, capture_last = self.host.playblast_range() if first is None else (first, last)
        for value in (capture_first, capture_last):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or abs(value) > 1e9:
                raise ValueError("Capture frames must be finite and within +/-1e9")
        if capture_last < capture_first:
            raise ValueError("Capture range is reversed")
        sequence = settings.format_name == "image"
        if sequence and (int(capture_first) != capture_first or int(capture_last) != capture_last
                         or capture_last - capture_first >= MAX_SEQUENCE_FRAMES):
            raise ValueError("Image capture needs 1..100000 consecutive integer frames")
        fps_num, fps_den = self.host.frame_rate()
        sound = (self.host.sound_snapshot(sound_node) if sound_node is not None else self.host.sound_snapshot()) if settings.include_sound and not sequence else None
        if sound is not None:
            if not isinstance(sound, TimelineSound):
                raise TypeError("Maya sound snapshot must be TimelineSound")
            local_path(sound.path)
        temp_root = self.playblast_directory() if path is None else None
        if sequence:
            if temp_root:
                path = os.path.join(temp_root, uuid.uuid4().hex)
            directory = local_path(path, output=True, directory=True)
            if os.path.exists(directory):
                raise FileExistsError("Image capture requires a new output directory")
            expected = tuple(os.path.join(directory, "frame.{}.{}".format(str(index).zfill(settings.padding), settings.encoding))
                             for index in range(int(capture_last - capture_first) + 1))
            if sum(len(item) * 2 for item in expected) > 16 * 1024 * 1024:
                raise ValueError("Sequence paths exceed the 16 MiB enumeration budget")
            path = os.path.join(directory, "frame")
            descriptor = {"directory": directory, "baseName": "frame", "first": 0,
                          "last": len(expected) - 1, "padding": settings.padding,
                          "extension": settings.encoding, "fpsNum": fps_num, "fpsDen": fps_den}
            os.mkdir(directory)
            directory = local_path(directory, directory=True)
        else:
            if temp_root:
                path = os.path.join(temp_root, uuid.uuid4().hex + "." + settings.format_name)
            path = local_path(path, output=True)
            if not path.lower().endswith("." + settings.format_name):
                raise ValueError("Output extension must match the playblast format")
            expected = (path,)
        for item in expected:
            checked = local_path(item, output=True)
            if os.path.exists(checked):
                raise FileExistsError("Playblast refuses to overwrite existing files")
        with self._lock:
            if self._suspended:
                raise OpenFrameError("A capture is already in progress")
            self._suspended += 1
            self._pending_remote = None
        captured = False
        try:
            produced = self.host.capture(path, capture_first, capture_last, settings, sound)
            if not sequence and os.path.normcase(local_path(produced or path)) != os.path.normcase(path):
                raise OpenFrameError("Maya returned an unexpected playblast filename")
            for item in expected:
                checked = local_path(item)
                if os.stat(checked, follow_symlinks=False).st_size <= 0:
                    raise OpenFrameError("Maya produced an empty capture file")
            captured = True
        finally:
            try:
                # Public v1.4.4 behavior: successful capture ends on its first frame.
                # A failed capture restores the original position instead.
                self.host.set_time(capture_first if captured else snapshot["frame"])
                if temp_root:
                    self._remember_capture(temp_root, expected, sequence)
            finally:
                with self._lock:
                    self._suspended -= 1
                    self._pending_remote = None
                    self._snapshot = self.host.snapshot()
                    self._sequence += 1
        result = CaptureResult("sequence" if sequence else "movie", expected, capture_first,
                               capture_last, fps_num, fps_den, sound)
        self._import_capture(result, viewer, timecode_offset, callback,
                             descriptor if sequence else None)
        return result

    def _import_capture(self, result, viewer, timecode_offset, callback, descriptor=None):
        path = result.paths[0]
        target = {}
        if viewer != "None":
            target["pane"] = VIEWER_PANES.index(viewer)
        if timecode_offset:
            target["timecodeOffset"] = int(result.first)
        self._imports.append(_CaptureImport(
            path, "media.sequenceDescriptor" if descriptor else "media.import",
            descriptor if descriptor else {"paths": [path]}, target, callback,
            self.state["status"].get("instance")))
        self._wake.set()

    def _advance_import(self, status):
        if not self._imports:
            return
        job = self._imports[0]
        source = error = None
        try:
            if job.instance and job.instance != status["instance"]:
                raise OpenFrameError("The OpenFrame instance changed during playblast import")
            if status["busy"]:
                return
            call = self._client.call
            if not job.submitted:
                job.instance = status["instance"]
                params = dict(job.params)
                if status.get("importTarget"):
                    params["target"] = job.target
                # The player may accept the file even if the reply is lost.
                job.submitted = True
                try:
                    reply = call(job.method, **params)
                except OpenFrameError as exc:
                    if exc.code == -32010 and str(exc) == "The session is busy":
                        job.submitted = False
                        return
                    raise
                job.source_id = reply.get("sourceId")
                return

            if job.source_id:
                source = call("object.get", id=job.source_id)
            else:
                sources = call("objects.list", type="source")
                source = next((s for s in reversed(sources) if os.path.normcase(os.path.abspath(s["path"]))
                               == os.path.normcase(job.path)), None)
            if not source:
                raise OpenFrameError("Playblast import failed: " + (status.get("lastError") or job.path))
            if not status.get("importTarget"):
                if "timecodeOffset" in job.target:
                    call("timecode.set", id=source["id"], offset=job.target["timecodeOffset"], enabled=True)
                if "pane" in job.target:
                    try:
                        call("viewer.assign", id=source["id"], pane=job.target["pane"], show=True)
                    except OpenFrameError as exc:
                        if exc.code != -32602 or str(exc) != "Unknown parameter: show":
                            raise
                        call("viewer.assign", id=source["id"], pane=job.target["pane"])
            call("window.activate")
        except OpenFrameError as exc:
            if not self._client.connected:
                raise  # Reconcile this job after reconnecting to the same player.
            source, error = None, exc
        self._finish_import(source, error)

    def _finish_import(self, source, error):
        callback = self._imports.popleft().callback
        if callback:
            self.host.schedule(lambda: callback(source, error))
