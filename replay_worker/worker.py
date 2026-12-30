"""Outbound Windows worker. Run in the signed-in League desktop session."""
import contextlib
import ctypes
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import threading
import time
import uuid

import requests

import auto_replay as recorder
from review_camera import champion_aliases, identity
from vp9_export import source_is_vp9


WORKER_DIRECTORY = Path(__file__).resolve().parent
DEFAULT_WORK_DIRECTORY = r"E:\VODly_Worker_Data"
GIB = 1024**3
RECORDING_HEADROOM_BYTES = 2 * GIB


def resolve_worker_path(value):
    path = Path(value).expanduser()
    if path.anchor and not path.is_absolute():
        raise ValueError("Use a full drive path or a path relative to the worker folder.")
    return (WORKER_DIRECTORY / path).resolve()


def byte_count(value):
    return f"{value:,} bytes ({value / GIB:.3f} GiB)"


def recording_location(config_path, folder):
    return f"Host: {socket.gethostname()}. Config: {config_path}. Recording: {folder} (drive {folder.drive})."


def identical(first, second):
    if first.stat().st_size != second.stat().st_size:
        return False
    with first.open("rb") as a, second.open("rb") as b:
        while True:
            block = a.read(1024 * 1024)
            if block != b.read(1024 * 1024):
                return False
            if not block:
                return True


class WorkerError(RuntimeError):
    pass


class Backend:
    def __init__(self, config):
        self.base = config["backend_url"].rstrip("/") + "/api/replays/worker/"
        self.headers = {"Authorization": "Bearer " + config["worker_token"]}

    def call(self, action, **values):
        for attempt in range(3):
            try:
                with requests.post(self.base + action, json=values, headers=self.headers,
                                   timeout=(10, 45), allow_redirects=False) as response:
                    if response.ok:
                        return response.json()
                    if response.status_code < 500 and response.status_code not in (408, 429):
                        try:
                            payload = response.json()
                            message = (
                                payload.get("error", "Worker request rejected.")
                                if isinstance(payload, dict)
                                else "Worker request rejected."
                            )
                        except ValueError:
                            message = "Worker request rejected."
                        raise WorkerError(message)
            except WorkerError:
                raise
            except (requests.RequestException, ValueError):
                pass
            if attempt < 2:
                time.sleep(2 ** attempt)
        raise WorkerError(f"The backend could not process {action}. Try again when it is reachable.")


class Job:
    def __init__(self, backend, job, config, config_path):
        self.backend, self.job, self.config = backend, job, config
        self.config_path = config_path
        self.folder = Path(config["work_directory"]) / str(uuid.UUID(job["id"]))
        self.done = threading.Event()
        self.last_heartbeat = time.monotonic()
        self.player = None
        self.report = {"status": "starting", "speed_requested": 2, "fps_requested": 60,
                       "enforce_frame_rate": True, "video_codec": "vp9", "export_reencoded": False}
        self.last_progress = 0
        self.samples = []

    def call(self, action, **data):
        return self.backend.call(action, id=self.job["id"], lease=self.job["lease"], **data)

    def heartbeat(self):
        while not self.done.is_set():
            try:
                response = self.call("heartbeat")
                self.player = response["chosen_player"]
                self.last_heartbeat = time.monotonic()
            except WorkerError:
                pass
            self.done.wait(5)

    def check_lease(self):
        if time.monotonic() - self.last_heartbeat > 75:
            raise WorkerError("The recording PC lost its lease. Retry when it is back online.")

    def progress(self, status, progress=None, **data):
        self.check_lease()
        self.call("progress", status=status, progress=progress or {}, **data)

    def choose(self, players):
        if not players:
            raise WorkerError("League did not provide a replay roster. Retry with a compatible replay.")
        self.player = None
        roster = [{"id": i, "champion": champion_aliases(player)[0], "name": identity(player),
                   "team": str(player.get("team") or "")}
                  for i, player in enumerate(players, 1)]
        self.progress("awaiting_player_selection", roster=roster)
        deadline = time.monotonic() + int(self.config.get("player_selection_timeout_seconds", 300))
        while self.player is None:
            self.check_lease()
            if time.monotonic() >= deadline:
                raise WorkerError("Player selection timed out. Retry and choose a player on the website.")
            time.sleep(1)
        self.progress("camera")
        return self.player

    def capture_progress(self, current, start, end):
        self.check_lease()
        stamp = time.monotonic()
        if stamp - self.last_progress < 3:
            return
        self.last_progress = stamp
        self.samples = [(t, p) for t, p in self.samples if stamp - t < 25]
        self.samples.append((stamp, current))
        t0, p0 = self.samples[0]
        speed = (current - p0) / (stamp - t0) if stamp - t0 >= 3 else 0
        payload = {"percent": min(99, max(0, 100 * (current-start) / max(end-start, 1)))}
        if speed > 0:
            payload.update(speed=speed, eta=max(0, end-current)/speed)
        try:
            self.progress("recording", payload)
        except WorkerError:
            self.check_lease()

    def download(self, path):
        self.check_recording_space()
        link = self.call("download")["url"]
        temporary = path.with_suffix(".part")
        try:
            with requests.get(link, timeout=(15, 60), stream=True, allow_redirects=False) as response:
                if response.status_code != 200:
                    raise WorkerError("R2 refused the replay download. Retry the job.")
                with temporary.open("wb") as output:
                    for block in response.iter_content(1024 * 1024):
                        self.check_lease()
                        output.write(block)
            if temporary.stat().st_size != self.job["source_size"]:
                raise WorkerError("The downloaded replay size does not match the job.")
            temporary.replace(path)
        except requests.RequestException:
            raise WorkerError("The replay download from R2 was interrupted.") from None

    def check_recording_space(self):
        replay_size = self.job["source_size"]
        required = replay_size + RECORDING_HEADROOM_BYTES
        sizes = f"Required: {byte_count(required)}. Replay: {byte_count(replay_size)}."
        location = recording_location(self.config_path, self.folder)
        try:
            free = shutil.disk_usage(self.folder).free
        except OSError as error:
            raise WorkerError(
                f"Could not measure recording disk space: {error.strerror or type(error).__name__}. "
                f"{location} Free: unavailable. {sizes}"
            ) from None
        details = f"{location} Free: {byte_count(free)}. {sizes}"
        if free < required:
            raise WorkerError(f"Insufficient recording disk space. {details}")
        print(f"Recording disk check. {details}", flush=True)

    @contextlib.contextmanager
    def stage(self, source, league_folder):
        destination = league_folder / source.name
        gid = recorder.replay_id(source)
        matches = [p for p in league_folder.glob("*.rofl")
                   if p.stem.rsplit("-", 1)[-1] == gid]
        if matches:
            if len(matches) != 1 or not identical(matches[0], source):
                raise WorkerError("A different or ambiguous replay for this match already exists in League’s replay folder.")
            yield matches[0]
            return
        # Publish only after the copy is complete. Windows rename refuses to overwrite.
        temp = league_folder / f".vodly-{self.job['id']}-{uuid.uuid4().hex}.tmp"
        owns_temp = False
        try:
            with temp.open("xb") as output:
                owns_temp = True
                with source.open("rb") as input_file:
                    shutil.copyfileobj(input_file, output)
            created = temp.stat()
            (self.folder / "staged-replay.json").write_text(json.dumps({
                "path": str(destination), "size": created.st_size, "mtime_ns": created.st_mtime_ns,
                "inode": created.st_ino,
            }), encoding="utf-8")
            temp.rename(destination)
        finally:
            if owns_temp:
                temp.unlink(missing_ok=True)
        try:
            yield destination
        finally:
            if not recorder.game_pids() and destination.is_file():
                current = destination.stat()
                if (current.st_ino, current.st_size, current.st_mtime_ns) == (
                        created.st_ino, created.st_size, created.st_mtime_ns):
                    destination.unlink()
                    (self.folder / "staged-replay.json").unlink(missing_ok=True)

    def record(self, source):
        while True:
            self.check_lease()
            try:
                install = recorder.discover_install(self.config)
                lcu = recorder.ClientAPI(install)
                if not recorder.game_pids() and lcu.call("/lol-gameflow/v1/gameflow-phase") in {"None", "Lobby"}:
                    break
            except (OSError, RuntimeError):
                pass
            self.progress("busy")
            time.sleep(10)
        self.progress("opening")
        self.download(source)
        league_folder = Path(lcu.call("/lol-replays/v1/rofls/path"))
        settings = {**self.config, "test_seconds": None, "camera_check_only": False,
                    "select_player": self.choose, "capture_progress": self.capture_progress,
                    "phase_callback": self.progress, "scoreboard_mode": "periodic",
                    "scoreboard_period_game_seconds": 60, "scoreboard_visible_game_seconds": 10}
        with self.stage(source, league_folder) as staged:
            try:
                return recorder.run_job(settings, self.folder, self.report, source=staged)
            finally:
                pid = self.report.get("launched_game_pid")
                if pid:
                    with contextlib.suppress(Exception):
                        recorder.close_owned_replay(recorder.capture.ReplayAPI(), pid)
                        deadline = time.monotonic() + 15
                        while pid in recorder.game_pids() and time.monotonic() < deadline:
                            time.sleep(1)

    def upload(self, output):
        size = output.stat().st_size
        self.progress("video_upload")
        info = self.call("video-init", size=size)
        if info["object_ready"]:
            self.call("complete")
            return
        chunk_size = info["chunk_size"]
        existing = set(info["parts"])
        completed = sum(min(chunk_size, size-(i-1)*chunk_size) for i in existing)
        sent_here = 0
        started = time.monotonic()
        with output.open("rb") as file:
            for part in range(1, (size+chunk_size-1)//chunk_size+1):
                data = file.read(chunk_size)
                if part in existing:
                    continue
                for attempt in range(3):
                    self.check_lease()
                    link = self.call("video-sign", part=part)["url"]
                    try:
                        with requests.put(link, data=data, timeout=(15, 120), allow_redirects=False) as response:
                            if 200 <= response.status_code < 300:
                                break
                    except requests.RequestException:
                        pass
                    time.sleep(2 ** attempt)
                else:
                    raise WorkerError("R2 video upload failed. Retry to use the saved MP4.")
                completed += len(data)
                sent_here += len(data)
                speed = sent_here / max(time.monotonic()-started, .1)
                self.progress("video_upload", {"percent": min(99, 100*completed/size),
                                              "speed": speed, "eta": (size-completed)/speed})
        self.call("complete")

    def run(self):
        thread = threading.Thread(target=self.heartbeat, daemon=True)
        thread.start()
        try:
            try:
                self.folder.mkdir(parents=True, exist_ok=True)
                self.folder = self.folder.resolve(strict=True)
            except OSError as error:
                raise WorkerError(
                    f"Could not prepare the recording directory: {error.strerror or type(error).__name__}. "
                    f"{recording_location(self.config_path, self.folder)}"
                ) from None
            source = self.folder / self.job["filename"]
            marker = self.folder / "export.complete"
            output = self.folder / (source.stem + "_normal_speed_VP9.mp4")
            if marker.is_file() and not output.is_file():
                raise WorkerError("The export marker exists but the MP4 is missing. The worker will not record over it.")
            if output.is_file():
                if not marker.is_file():
                    ffmpeg = recorder.capture.find_ffmpeg()
                    with output.open("rb") as exported_file:
                        header = exported_file.read(12)
                    timeout = max(600, min(3600, int(output.stat().st_size / 5_000_000 * 2)))
                    if (
                        len(header) < 12
                        or header[4:8] != b"ftyp"
                        or not source_is_vp9(ffmpeg, output)
                    ):
                        raise WorkerError(
                            "An existing MP4 could not be validated. It was preserved; inspect it before retrying."
                        )
                    recorder.capture.packet_stats(ffmpeg, output, timeout)
                    marker.write_text("complete", encoding="utf-8")
            else:
                output = self.record(source)
                marker.write_text("complete", encoding="utf-8")
            self.upload(output)
            self.report["worker_status"] = "ready"
            source.unlink(missing_ok=True)
        except Exception as exc:
            message = str(exc) if isinstance(exc, (WorkerError, RuntimeError)) else "Recorder failed. See report.json on the recording PC."
            print(message, flush=True)
            # Transfer exceptions can embed request URLs. Store only the exception class for those.
            detail = type(exc).__name__ if isinstance(exc, requests.RequestException) else str(exc)
            self.report.update(worker_status="failed", worker_error=detail)
            with contextlib.suppress(WorkerError):
                self.progress("failed", error=message)
        finally:
            self.done.set()
            thread.join(timeout=2)
            recorder.prevent_sleep(False)
            if self.folder.is_dir():
                try:
                    recorder.capture.save_report(self.folder, self.report)
                except OSError as error:
                    print(f"Could not save the job report: {error.strerror or type(error).__name__}.", flush=True)


def cleanup_staged(config):
    """Clean only copies journaled by the worker once League is idle."""
    try:
        if recorder.game_pids():
            return
        client = recorder.ClientAPI(recorder.discover_install(config))
        replay_folder = Path(client.call("/lol-replays/v1/rofls/path")).resolve()
        if client.call("/lol-gameflow/v1/gameflow-phase") not in {"None", "Lobby"}:
            return
    except (OSError, RuntimeError, ValueError):
        return
    for journal in Path(config["work_directory"]).glob("*/staged-replay.json"):
        try:
            entry = json.loads(journal.read_text(encoding="utf-8"))
            staged = Path(entry["path"])
            if staged.resolve().parent != replay_folder or staged.suffix.lower() != ".rofl":
                continue
            if staged.exists():
                stat = staged.stat()
                if (stat.st_ino, stat.st_size, stat.st_mtime_ns) != (
                        entry["inode"], entry["size"], entry["mtime_ns"]):
                    continue
                if recorder.game_pids():
                    return
                staged.unlink()
            journal.unlink()
        except (KeyError, OSError, ValueError):
            continue


def main():
    if os.name != "nt":
        raise SystemExit("Run this worker on the Windows gaming PC.")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
    mutex = kernel.CreateMutexW(None, True, r"Global\VODlyReplayWorker")
    if not mutex or ctypes.get_last_error() == 183:
        raise SystemExit("A VODly recording worker is already running on this PC.")
    config_path = resolve_worker_path(sys.argv[1] if len(sys.argv) > 1 else "worker.local.json")
    try:
        config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (ValueError, OSError):
        raise SystemExit(f"Could not read a valid worker config at {config_path}.") from None
    if len(config["worker_token"]) < 32 or not config["backend_url"].startswith("https://"):
        raise SystemExit("Use the HTTPS backend URL and a dedicated worker token of at least 32 characters.")
    try:
        work_directory = resolve_worker_path(config.get("work_directory", DEFAULT_WORK_DIRECTORY))
        if config.get("league_install"):
            config["league_install"] = str(resolve_worker_path(config["league_install"]))
    except (ValueError, TypeError, OSError) as error:
        raise SystemExit(f"Invalid directory setting in {config_path}: {type(error).__name__}.") from None
    try:
        work_directory.mkdir(parents=True, exist_ok=True)
        work_directory = work_directory.resolve(strict=True)
    except OSError as error:
        raise SystemExit(
            f"Could not create the recording directory: {error.strerror or type(error).__name__}. "
            f"{recording_location(config_path, work_directory)}"
        ) from None
    config["work_directory"] = str(work_directory)
    service = Backend(config)
    print(recording_location(config_path, work_directory), flush=True)
    print("VODly recording worker is polling the backend.", flush=True)
    idle_delay = 5
    while True:
        try:
            cleanup_staged(config)
            claimed = service.call("claim")["job"]
            if claimed:
                idle_delay = 5
                Job(service, claimed, config, config_path).run()
                continue
            idle_delay = min(60, idle_delay * 2)
        except WorkerError as error:
            print(str(error), flush=True)
            idle_delay = min(60, idle_delay * 2)
        time.sleep(idle_delay)


if __name__ == "__main__":
    main()
