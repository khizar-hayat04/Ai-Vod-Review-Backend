"""Windows: latest downloaded League replay -> silent normal-speed MP4."""
import argparse
import base64
import configparser
import csv
import ctypes
from ctypes import wintypes
import datetime
import http.client
import io
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import sys
import time

import league_replay_test as capture
from vp9_export import export_vp9_mp4
from follow_camera import FollowCamera as ReviewCamera

BASE = Path(__file__).resolve().parent
DEFAULT_INSTALL = r"C:\Riot Games\Riot Games\lol\League of Legends"


def load_settings():
    settings = json.loads((BASE / "settings.json").read_text(encoding="utf-8-sig"))
    if not 30 <= int(settings.get("load_timeout_seconds", 240)) <= 600:
        raise RuntimeError("load_timeout_seconds must be between 30 and 600.")
    return settings


def process_rows():
    result = subprocess.run(["tasklist.exe", "/FO", "CSV", "/NH"],
                            capture_output=True, text=True, errors="replace", timeout=20)
    if result.returncode:
        raise RuntimeError("Could not check running games. Close any game/replay and retry.")
    return [row for row in csv.reader(io.StringIO(result.stdout)) if len(row) >= 2]


def game_pids():
    return {int(row[1]) for row in process_rows()
            if row[0].lower() == "league of legends.exe" and row[1].isdigit()}


def discover_install(settings):
    candidates = [Path(settings.get("league_install") or DEFAULT_INSTALL)]
    # Read executable paths only, never command lines containing authentication.
    script = ("Get-Process -Name LeagueClient,LeagueClientUx -ErrorAction SilentlyContinue | "
              "Select-Object -ExpandProperty Path -Unique | ConvertTo-Json -Compress")
    try:
        result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", script],
                                capture_output=True, text=True, errors="replace", timeout=20)
        if result.stdout.strip():
            found = json.loads(result.stdout)
            if isinstance(found, str):
                found = [found]
            candidates = [Path(x).parent for x in found if x] + candidates
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    candidates += [Path(r"C:\Riot Games\League of Legends"),
                   Path(r"E:\Riot Games\Riot Games\League of Legends")]
    for directory in dict.fromkeys(candidates):
        if (directory / "lockfile").is_file() and (directory / "Game" / "League of Legends.exe").is_file():
            return directory
    raise RuntimeError("Open League CLIENT and sign in, then run START_VODLY.bat again. "
                       "If it is already open, set league_install in settings.json to its installation folder.")


class ClientAPI:
    """Local authenticated client API, with Riot's bundled certificate."""
    def __init__(self, install):
        fields = (install / "lockfile").read_text(encoding="utf-8").strip().split(":")
        if len(fields) != 5 or fields[4] != "https":
            raise RuntimeError("Unexpected League client lockfile format.")
        self.port = int(fields[2])
        if not 1 <= self.port <= 65535:
            raise RuntimeError("Invalid League client port.")
        self.authorization = "Basic " + base64.b64encode(("riot:" + fields[3]).encode()).decode()
        self.context = ssl.create_default_context(cafile=str(BASE / "riotgames.pem"))
        # Riot's local client cert is for riotclient, while the socket uses loopback.
        self.context.check_hostname = False

    def call(self, path, data=None):
        allowed = {"/lol-gameflow/v1/gameflow-phase", "/lol-replays/v1/rofls/path",
                   "/lol-replays/v1/rofls/scan"}
        if path not in allowed and not re.fullmatch(r"/lol-replays/v1/rofls/[0-9]+/watch", path):
            raise ValueError("Unsupported client API path")
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.context, timeout=15)
        try:
            conn.request("POST" if data is not None else "GET", path,
                         json.dumps(data) if data is not None else None,
                         {"Authorization": self.authorization, "Content-Type": "application/json"})
            response = conn.getresponse()
            raw = response.read()
            if response.status >= 300:
                # Never include credentials or the lockfile in diagnostics.
                message = raw.decode(errors="replace").replace(self.authorization, "[redacted]")
                raise RuntimeError(f"League client {path}: HTTP {response.status}: {message[:600]}")
            return json.loads(raw) if raw else None
        finally:
            conn.close()


def latest_replay(folder):
    files = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".rofl"]
    if not files:
        raise RuntimeError(f"No .rofl files in {folder}. Download a replay in League first.")
    return max(files, key=lambda p: (p.stat().st_mtime_ns, p.name))


def stable_latest(folder, timeout=120):
    deadline = time.monotonic() + timeout
    previous = None
    same_since = None
    while time.monotonic() < deadline:
        replay = latest_replay(folder)
        stat = replay.stat()
        signature = (replay, stat.st_size, stat.st_mtime_ns)
        if stat.st_size > 0 and signature == previous:
            if same_since is not None and time.monotonic() - same_since >= 8:
                return replay
        else:
            same_since = time.monotonic()
        previous = signature
        time.sleep(2)
    raise RuntimeError("The newest replay is still changing or empty. Let its download finish and retry.")


def replay_id(path):
    match = re.fullmatch(r"[A-Za-z0-9]+-([0-9]+)\.rofl", path.name, re.IGNORECASE)
    if not match:
        raise RuntimeError("Replay must retain its League download filename, e.g. ME1-22026394.rofl.")
    return match.group(1)


def patched_config(text):
    """Preserve unrelated lines/comments; replace only required section settings."""
    updates = {"General": {"EnableReplayApi": "1", "WindowMode": "2", "EnableAudio": "0"},
               "Replay": {"EnableDirectedCamera": "0", "ShowReplayScoreboard": "1"}}
    remaining = {s: dict(v) for s, v in updates.items()}
    result = []
    section = None
    for line in text.splitlines():
        header = re.fullmatch(r"\s*\[([^]]+)\]\s*", line)
        if header:
            if section in remaining:
                result.extend(f"{k}={v}" for k, v in remaining.pop(section).items())
            section = header.group(1)
            result.append(line)
            continue
        key = line.split("=", 1)[0].strip() if "=" in line else None
        # Remove stray copies of EnableReplayApi outside General as well.
        if key == "EnableReplayApi" and section != "General":
            continue
        if section in updates and key in updates[section]:
            # Keep only one copy per section.
            if key in remaining.get(section, {}):
                result.append(f"{key}={remaining[section].pop(key)}")
            continue
        result.append(line)
    if section in remaining:
        result.extend(f"{k}={v}" for k, v in remaining.pop(section).items())
    for name, values in remaining.items():
        result += ["", f"[{name}]"] + [f"{k}={v}" for k, v in values.items()]
    return "\r\n".join(result) + "\r\n"


def prepare_config(install, folder):
    cfg = install / "Config" / "game.cfg"
    original = cfg.read_bytes()
    text = original.decode("utf-8-sig")
    # Duplicate sections need human review rather than guessing which wins.
    parser = configparser.ConfigParser(strict=True, interpolation=None)
    parser.optionxform = str
    try:
        parser.read_string(text)
    except configparser.Error as error:
        raise RuntimeError("game.cfg contains duplicate/invalid settings; no changes made.") from error
    changed = patched_config(text).encode("utf-8")
    backup = folder / "game.cfg.before"
    backup.write_bytes(original)
    if original != changed:
        temporary = cfg.with_name("game.cfg.vodly.tmp")
        with temporary.open("xb") as handle:
            handle.write(changed)
        try:
            temporary.replace(cfg)
        finally:
            temporary.unlink(missing_ok=True)
    return {"path": str(cfg), "backup": str(backup), "settings": {
        "EnableReplayApi": 1, "WindowMode": 2, "EnableAudio": 0,
        "EnableDirectedCamera": 0, "ShowReplayScoreboard": 1}}


def wait_for_replay(api, timeout, before_pids):
    deadline = time.monotonic() + timeout
    last_error = "not ready"
    last_print = 0
    while time.monotonic() < deadline:
        try:
            game = api.call("/replay/game")
            pid = int(game.get("processID", 0))
            playback = api.call("/replay/playback")
            length = float(playback.get("length", 0))
            if pid > 0 and pid not in before_pids and length > 5 and not playback.get("seeking"):
                if pid not in game_pids():
                    raise RuntimeError("Replay API process is not the newly opened League game.")
                api.call("/replay/playback", {"paused": True})
                return pid
        except ssl.SSLCertVerificationError:
            raise
        except (OSError, ValueError, RuntimeError, http.client.HTTPException) as error:
            last_error = str(error)
        if time.monotonic() - last_print >= 15:
            print("Waiting for the replay to load...", flush=True)
            last_print = time.monotonic()
        time.sleep(2)
    raise RuntimeError("Replay did not become ready. Check League for an outdated replay or launch error. "
                       "Last API response: " + last_error[:400])


def focus_game(pid):
    """Only bring windows belonging to the replay PID into view."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.GetForegroundWindow.restype = wintypes.HWND
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    windows = []
    @callback_type
    def enum(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            windows.append(hwnd)
        return True
    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.EnumWindows(enum, 0)
    if not windows:
        raise RuntimeError("No visible replay window found; recording not started.")
    user32.ShowWindow(windows[0], 9)  # SW_RESTORE
    user32.SetForegroundWindow(windows[0])
    time.sleep(1)
    owner = wintypes.DWORD()
    user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), ctypes.byref(owner))
    return owner.value == pid


def prevent_sleep(enable):
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
        kernel32.SetThreadExecutionState.restype = wintypes.DWORD
        kernel32.SetThreadExecutionState(0x80000003 if enable else 0x80000000)


def close_owned_replay(api, pid):
    """Graceful window close, only if the replay API still confirms our PID."""
    if pid not in game_pids():
        return "already_closed"
    try:
        if int(api.call("/replay/game").get("processID", 0)) != pid:
            return "left_open_identity_changed"
    except Exception:
        return "left_open_identity_unconfirmed"
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    @callback_type
    def enum(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE, no force kill
        return True
    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.EnumWindows(enum, 0)
    return "close_requested_for_launched_replay_only"


def run_job(settings, folder, report, source=None):
    ffmpeg = capture.find_ffmpeg()
    install = discover_install(settings)
    client = ClientAPI(install)
    before = game_pids()
    if before:
        raise RuntimeError("Close the existing League game/replay first. Leave League CLIENT open.")
    phase = client.call("/lol-gameflow/v1/gameflow-phase")
    if phase not in {"None", "Lobby"}:
        raise RuntimeError(f"League is busy ({phase}). Return to the client home screen first.")
    replay_folder = client.call("/lol-replays/v1/rofls/path")
    if not isinstance(replay_folder, str) or not Path(replay_folder).is_dir():
        raise RuntimeError("League did not return an accessible replay folder.")
    print("Replay folder:", replay_folder, flush=True)
    if source is None:
        print("Finding the newest completed download...", flush=True)
        source = stable_latest(Path(replay_folder))
    game_id = replay_id(source)
    report.update(source_rofl=str(source), selected_game_id=game_id,
                  source_size_bytes=source.stat().st_size, league_install=str(install),
                  camera="Native selection-offset camera track", status="preparing")
    print("Selected replay:", source.name, flush=True)
    if shutil.disk_usage(folder).free < 2 * 1024**3:
        raise RuntimeError("Less than 2 GiB free. Free space for the capture and MP4 before starting.")
    report["config"] = prepare_config(install, folder)
    capture.save_report(folder, report)
    # Ask the signed-in client to scan its own folder and launch this exact game ID.
    client.call("/lol-replays/v1/rofls/scan", {})
    if game_pids() or client.call("/lol-gameflow/v1/gameflow-phase") not in {"None", "Lobby"}:
        raise RuntimeError("A game or another client activity started; no replay launched.")
    print("Opening replay through League...", flush=True)
    if not settings.get("select_player"):
        print("When it opens, Alt+Tab back to this console to choose the student.", flush=True)
    client.call(f"/lol-replays/v1/rofls/{game_id}/watch", {"componentType": "replay-button_match-history"})
    report["status"] = "loading_replay"
    capture.save_report(folder, report)
    api = capture.ReplayAPI()
    pid = wait_for_replay(api, int(settings.get("load_timeout_seconds", 240)), before)
    report["launched_game_pid"] = pid
    # The freshly opened replay is paused while the user selects the student.
    api.call("/replay/playback", {"paused": True})
    controller = ReviewCamera(api, folder, settings, report)
    controller.progress_callback = settings.get("capture_progress")
    controller.prepare()
    capture.save_report(folder, report)
    # Fresh process + selected client watch request ties the capture to this launch.
    print("Replay loaded. Bringing its window forward...", flush=True)
    if not focus_game(pid):
        if settings.get("select_player"):
            raise RuntimeError("Windows could not focus the replay window. Unlock the desktop and retry.")
        print("Windows did not focus League automatically. Click its replay window now; waiting up to 30 seconds.", flush=True)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if focus_game(pid):
                break
        else:
            raise RuntimeError("Could not focus the replay. Nothing was recorded.")
    prevent_sleep(True)
    print("Checking camera motion first. Keep League visible and do not move the camera.", flush=True)
    try:
        controller.check_motion()
        if settings.get("camera_check_only"):
            report["status"] = "camera_motion_check_passed_needs_visual_review"
            capture.save_report(folder, report)
            print("Camera movement check passed. No video recorded. Close this replay before another run.", flush=True)
            return
        capture.run(api, folder, 180, True, report, speed=2, fps=60, ffmpeg=ffmpeg,
                    full_match=True, view_controller=controller, limit_seconds=settings.get("test_seconds"))
        controller.metrics["status"] = "capture_completed_needs_visual_review"
    finally:
        if not (settings.get("camera_check_only") and
                report.get("status") == "camera_motion_check_passed_needs_visual_review"):
            controller.restore()
    try:
        report["replay_close"] = close_owned_replay(api, pid)
    except Exception as error:
        report["replay_close"] = "left_open: " + str(error)
    if settings.get("phase_callback"):
        settings["phase_callback"]("finalizing")
    report["conversions"] = []
    for name in report["output_files"]:
        silent = Path(name)
        normal = silent.with_name(silent.stem + "_normal_speed.webm")
        converted = capture.make_normal_speed(ffmpeg, silent, normal, report["seconds_requested"])
        report["conversions"].append(converted)
        report["status"] = "exporting_mp4"
        capture.save_report(folder, report)
        print("Copying VP9 video into MP4 without re-encoding...", flush=True)
        destination = folder / (source.stem + "_normal_speed_VP9.mp4")
        converted["mp4"] = export_vp9_mp4(ffmpeg, normal, destination,
                                          converted["output_packets"], converted["normal_duration_seconds"])
        print("\nMP4 READY:", destination, flush=True)
        if converted.get("duration_warning"):
            print("REVIEW:", converted["duration_warning"])
    report["output_retimed"] = True
    report["status"] = "completed_needs_visual_review"
    if report.get("warning") or report.get("api_end_unconfirmed") or any(x.get("duration_warning") for x in report["conversions"]):
        report["status"] = "completed_with_warnings_needs_review"
    if settings.get("select_player"):
        return destination
    # Open the output folder only after capture and conversion finish.
    try:
        os.startfile(str(folder))
    except OSError:
        print("Open the MP4 path printed above; the output folder could not be opened automatically.")


def main():
    if os.name != "nt":
        raise RuntimeError("Run START_VODLY.bat on your Windows gaming PC.")
    import msvcrt
    lock = (BASE / ".job.lock").open("a+b")
    lock.seek(0)
    if lock.read(1) == b"":
        lock.write(b"0")
        lock.flush()
    lock.seek(0)
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        lock.close()
        raise RuntimeError("Another automatic job is already running from this folder.")
    parser = argparse.ArgumentParser(description="Native VP9 recording with champion-follow and scoreboard")
    parser.add_argument("--test-seconds", type=int, choices=range(20, 601), metavar="20..600")
    parser.add_argument("--camera-check-only", action="store_true")
    args = parser.parse_args()
    settings = load_settings()
    settings["test_seconds"] = args.test_seconds
    settings["camera_check_only"] = args.camera_check_only
    root = Path(settings.get("output_folder") or BASE / "output").expanduser().resolve()
    folder = root / datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    folder.mkdir(parents=True)
    report = {"script_version": "11.0-native-selection-track", "video_codec": "vp9", "export_reencoded": False, "status": "starting", "speed_requested": 2,
              "fps_requested": 60, "enforce_frame_rate": True, "output_retimed": False}
    print("VODly: latest .rofl -> native 2x capture -> normal-speed silent VP9 MP4.", flush=True)
    print("Keep the same sound-off setting in League CLIENT as your successful tests.", flush=True)
    started = time.monotonic()
    exit_code = 0
    try:
        run_job(settings, folder, report)
    except KeyboardInterrupt:
        report.update(status="cancelled", error="Cancelled by user; existing files preserved.")
        print("Cancelled. Close the replay if it is still open.")
        exit_code = 1
    except Exception as error:
        report.update(status="failed", error=f"{type(error).__name__}: {error}")
        print("\nERROR:", report["error"])
        print("Existing files were kept. Send report.json and the error above.")
        exit_code = 1
    finally:
        prevent_sleep(False)
        report["total_seconds"] = round(time.monotonic() - started, 2)
        capture.save_report(folder, report)
        print("Diagnostic report:", folder / "report.json")
        print(f"Total job time: {report['total_seconds'] / 60:.2f} minutes.")
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        lock.close()
    return exit_code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print("ERROR:", error)
        sys.exit(1)
