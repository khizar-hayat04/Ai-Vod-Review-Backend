"""Full-match League Replay API test. Python 3.10+ and FFmpeg helper required."""
import argparse
import datetime
import http.client
import json
import math
import re
import statistics
from pathlib import Path
import ssl
import shutil
import subprocess
import sys
import time

BASE = Path(__file__).resolve().parent


class ReplayAPI:
    def __init__(self, insecure=False):
        self.context = ssl.create_default_context(cafile=str(BASE / "riotgames.pem"))
        if insecure:
            # Explicit opt-in, ONLY for this fixed loopback connection.
            self.context.check_hostname = False
            self.context.verify_mode = ssl.CERT_NONE

    def call(self, path, data=None):
        if path not in {"/swagger/v3/openapi.json", "/replay/game", "/replay/render", "/replay/sequence",
                        "/liveclientdata/playerlist", "/replay/playback", "/replay/recording"}:
            raise ValueError("Unexpected API path")
        conn = http.client.HTTPSConnection("127.0.0.1", 2999,
                                           context=self.context, timeout=8)
        try:
            body = None if data is None else json.dumps(data)
            conn.request("GET" if data is None else "POST", path, body,
                         {"Content-Type": "application/json"})
            response = conn.getresponse()
            raw = response.read()
            if response.status >= 300:
                raise RuntimeError(f"{path}: HTTP {response.status}: "
                                   + raw.decode(errors="replace")[:500])
            return json.loads(raw) if raw else {}
        finally:
            conn.close()


def find_ffmpeg():
    try:
        import imageio_ffmpeg
        executable = imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        executable = shutil.which("ffmpeg")
    if not executable:
        raise RuntimeError("FFmpeg helper missing. Run START_TEST.bat for local setup.")
    check = subprocess.run([executable, "-version"], capture_output=True, timeout=15)
    if check.returncode:
        raise RuntimeError("FFmpeg could not start. Run START_TEST.bat to check setup.")
    return executable


def remove_audio(ffmpeg, source, destination):
    if destination.exists():
        raise RuntimeError("Silent output already exists; refusing to overwrite it.")
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
               "-i", str(source), "-map", "0:v:0", "-an", "-c:v", "copy",
               str(destination)]
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=1800)
        if result.returncode or not destination.exists() or destination.stat().st_size == 0:
            raise RuntimeError("Audio removal failed; original capture kept. " + result.stderr[-1200:])
    except BaseException:
        if destination.exists():
            destination.unlink()
        raise


def run(api, folder, seconds, record, report, speed=2, fps=60, ffmpeg=None, full_match=False,
        view_controller=None, limit_seconds=None):
    schema = api.call("/swagger/v3/openapi.json")
    (folder / "openapi.json").write_text(json.dumps(schema, indent=2), encoding="utf-8")
    paths = schema.get("paths", {})
    for endpoint in ("/replay/playback", "/replay/recording"):
        if not {"get", "post"}.issubset(paths.get(endpoint, {})):
            raise RuntimeError("Replay endpoints unavailable. EnableReplayApi=1, then reopen a replay.")
    report["game"] = api.call("/replay/game")
    original = api.call("/replay/playback")
    previous_recorder = api.call("/replay/recording")
    report["initial_playback"] = original
    report["initial_recording"] = previous_recorder
    print("Connected to League's Replay API.")
    if not record:
        print("Connection check complete. To record: py league_replay_test.py --record")
        return
    if previous_recorder.get("recording"):
        raise RuntimeError("A recording is already running. Finish it before this test.")
    if original.get("seeking"):
        raise RuntimeError("Replay is seeking. Wait a few seconds and retry.")
    for key in ("time", "length", "paused", "speed"):
        if key not in original:
            raise RuntimeError(f"Playback field missing: {key}. Share the diagnostic report.")
    for key in ("recording", "path", "codec", "startTime", "endTime",
                "currentTime", "framesPerSecond", "enforceFrameRate"):
        if key not in previous_recorder:
            raise RuntimeError(f"Recorder field missing: {key}. Share the diagnostic report.")
    if speed != 1 and "replaySpeed" not in previous_recorder:
        raise RuntimeError("This client does not expose recording replaySpeed.")
    length = float(original["length"])
    if not math.isfinite(length) or length <= 5:
        raise RuntimeError("Replay length is unavailable; wait for the replay to load fully.")
    start = 0.0 if full_match else float(original["time"]) + 2
    end = length if full_match else start + seconds
    if limit_seconds is not None:
        if not full_match or not 20 <= float(limit_seconds) <= 600:
            raise ValueError("Short camera tests require a 20..600 second limit from match start.")
        end = min(end, float(limit_seconds))
    seconds = end - start
    report["seconds_requested"] = seconds
    report["replay_length_seconds"] = length
    report["full_match"] = full_match and limit_seconds is None
    report["camera_test_limit_seconds"] = limit_seconds
    if not full_match and end + 2 >= length:
        raise RuntimeError("Not enough replay remaining for the requested segment.")
    free = shutil.disk_usage(folder).free
    report["disk_free_bytes_at_start"] = free
    print(f"Replay length: {length / 60:.2f} minutes. Free disk space: {free / 1024**3:.1f} GiB.")
    if free < 512 * 1024**2:
        raise RuntimeError("Less than 512 MiB free; choose a drive with several GB available.")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required for silent output. Use START_TEST.bat.")
    output = folder / "capture"
    output.mkdir()
    request = {"recording": True, "path": str(output), "codec": "webm",
               "startTime": start, "endTime": end, "framesPerSecond": fps,
               "enforceFrameRate": True}
    if "replaySpeed" in previous_recorder:
        request["replaySpeed"] = speed
    report["request"] = request
    touched_playback = False
    attempted_recording = False
    finished = False
    start_wall = time.monotonic()
    try:
        touched_playback = True
        if full_match:
            print("Seeking to the beginning of the match...", flush=True)
            api.call("/replay/playback", {"paused": True, "time": 0, "speed": 1})
            seek_deadline = time.monotonic() + 120
            while time.monotonic() < seek_deadline:
                position = api.call("/replay/playback")
                if not position.get("seeking") and float(position.get("time", 999)) <= 0.5:
                    break
                time.sleep(0.5)
            else:
                raise RuntimeError("Replay did not seek to the beginning; no recording started.")
        if view_controller is not None:
            view_controller.before_recording(start)
        api.call("/replay/playback", {"paused": False, "speed": speed})
        attempted_recording = True
        initial = api.call("/replay/recording", request)
        report["start_response"] = initial
        if initial.get("width", 1280) < 32 or initial.get("height", 720) < 32:
            raise RuntimeError("Invalid recording dimensions. Keep League visible in Borderless mode, then retry.")
        if initial.get("enforceFrameRate") is not True:
            raise RuntimeError("Client did not confirm enforced frame rate. Share report.json.")
        seen_active = bool(initial.get("recording"))
        samples = report["samples"] = []
        print(f"Recording {seconds}s at {speed}x / {fps} requested FPS, game time {start:.1f} to {end:.1f}.")
        print("Enforced frame rate ON. Capture may take longer to preserve frames.")
        print("Keep the replay open; do not seek or change its speed. Ctrl+C cancels.")
        deadline = time.monotonic() + max(180, seconds * 4)
        checkpoint_at = time.monotonic()
        api_failures = 0
        last_state = initial
        last_progress = float(initial.get("currentTime", start))
        last_progress_at = time.monotonic()
        while time.monotonic() < deadline:
            try:
                state = api.call("/replay/recording")
                api_failures = 0
            except Exception as error:
                api_failures += 1
                if api_failures < 3:
                    time.sleep(1)
                    continue
                if seen_active and float(last_state.get("currentTime", -999)) >= end - 2:
                    report["api_end_unconfirmed"] = str(error)
                    print("API closed near replay end; checking the saved video before accepting coverage.")
                    state = dict(last_state)
                    state["recording"] = False
                    finished = True
                    break
                raise RuntimeError("Replay API disconnected before the end. Partial capture retained.") from error
            last_state = dict(state)
            now = time.monotonic()
            current = float(state.get("currentTime", start))
            if state.get("recording") and getattr(view_controller, "progress_callback", None):
                view_controller.progress_callback(current, start, end)
            if view_controller is not None and state.get("recording"):
                view_controller.on_recording(current)
            if abs(current - last_progress) > 0.01:
                last_progress, last_progress_at = current, now
            elif now - last_progress_at > 120:
                raise RuntimeError("Replay progress stalled for two minutes; requesting recording stop.")
            if now >= checkpoint_at:
                if shutil.disk_usage(folder).free < 256 * 1024**2:
                    raise RuntimeError("Disk space is critically low; stopped to preserve the partial capture.")
                report["status"] = "recording_in_progress"
                save_report(folder, report)
                checkpoint_at = now + 15
            state["elapsed_wall_seconds"] = round(time.monotonic() - start_wall, 4)
            samples.append(state)
            seen_active = seen_active or bool(state.get("recording"))
            if seen_active and not state.get("recording"):
                finished = True
                break
            if not seen_active and time.monotonic() - start_wall > 15:
                raise RuntimeError("The recorder did not start. Share report.json.")
            print(f"\rRecording position: {float(state.get('currentTime', 0)):.1f}s", end="", flush=True)
            time.sleep(0.5)
        print()
        report["elapsed_seconds"] = round(time.monotonic() - start_wall, 2)
        if not finished:
            raise RuntimeError("Recording timed out; requesting stop. Share report.json.")
        report["final_recording"] = state
        print(f"Request to recorder stop: {report['elapsed_seconds']:.2f}s (includes startup/seeking).")
        moving = [v for v in samples if v.get("recording") and
                  start <= float(v.get("currentTime", -1)) <= end]
        if len(moving) >= 2:
            game_delta = moving[-1]["currentTime"] - moving[0]["currentTime"]
            wall_delta = moving[-1]["elapsed_wall_seconds"] - moving[0]["elapsed_wall_seconds"]
            if game_delta >= seconds * 0.5 and wall_delta > 0:
                observed = game_delta / wall_delta
                report["observed_timeline_speed"] = round(observed, 3)
                report["measured_game_span_seconds"] = round(game_delta, 3)
                report["measured_wall_span_seconds"] = round(wall_delta, 3)
                print(f"Observed timeline progress during capture: approximately {observed:.2f}x.")
        report["ideal_capture_seconds_excluding_overhead"] = seconds / speed
        # Wait briefly for the recorder to flush a nonempty, stable WebM.
        returned = Path(state.get("path") or output)
        last_sizes = None
        stable_count = 0
        candidates = []
        for _ in range(120):
            candidates = list(output.rglob("*.webm"))
            if returned.is_file() and returned.suffix.lower() == ".webm" and returned not in candidates:
                candidates.append(returned)
            sizes = {str(p): p.stat().st_size for p in candidates}
            stable_count = stable_count + 1 if sizes and sizes == last_sizes and all(sizes.values()) else 0
            if stable_count >= 3:
                break
            last_sizes = sizes
            time.sleep(1)
        report["output_files"] = sizes
        if not candidates or stable_count < 3:
            raise RuntimeError("Recorder stopped, but no stable WebM was found. Check the reported path.")
        report["manual_review_required"] = True
        if float(state.get("currentTime", 0)) < end - 1:
            report["warning"] = "Recorder position stopped before the requested end; inspect the full clip."
            print("WARNING: recorder position is short of the requested end.")
        print("Removing audio without re-encoding video...")
        report["raw_capture_files"] = [str(p) for p in candidates]
        silent_dir = folder / "video"
        silent_dir.mkdir()
        silent_files = []
        remux_start = time.monotonic()
        for item in candidates:
            # Only remove recordings created inside this run's private capture folder.
            if not item.resolve().is_relative_to(output.resolve()):
                raise RuntimeError("Recorder returned a file outside this run's capture folder; left untouched.")
            silent = silent_dir / (item.stem + "_silent.webm")
            remove_audio(ffmpeg, item, silent)
            silent_files.append(silent)
            try:
                item.unlink()
            except OSError as error:
                report.setdefault("cleanup_warnings", []).append(str(error))
                print("Silent output created, but the temporary source could not be removed:", item)
        report["audio_removal_seconds"] = round(time.monotonic() - remux_start, 3)
        report["audio_removed"] = True
        report["output_files"] = {str(p): p.stat().st_size for p in silent_files}
        candidates = silent_files
        print("Silent video created. Open it to check duration and motion:")
        for item in candidates:
            print(item)
        print(f"Captured interval requested: {seconds}s of GAME time at {speed}x.")
        if speed == 1:
            print(f"Expected output: approximately {seconds}s at normal speed.")
        else:
            print(f"Raw video may be about {seconds / speed:g}s sped up, or {seconds}s normal speed.")
            print("Check actual duration, first/last game timestamps, smoothness.")
            print("No retiming has been applied. This test does not prove normal-speed export.")
        print("Capture complete. Next: rebuild normal-speed timing, then export MP4.")
    finally:
        if attempted_recording and not finished:
            try:
                api.call("/replay/recording", {"recording": False})
            except Exception as error:
                report["stop_error"] = str(error)
                print("Could not stop recording via API. Stop it in League or close the replay.")
        if touched_playback:
            try:
                api.call("/replay/playback", {"paused": original["paused"], "speed": original["speed"]})
            except Exception as error:
                report["restore_error"] = str(error)
                print("Could not restore playback speed/pause state.")


def parse_progress(text):
    values = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key.strip()] = value.strip()
    return values


def decoded_frame_stats(ffmpeg, source, timeout):
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-xerror", "-nostdin",
               "-nostats", "-progress", "pipe:1", "-i", str(source), "-map", "0:v:0",
               "-an", "-fps_mode", "passthrough", "-f", "null", "-"]
    result = subprocess.run(command, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=timeout)
    values = parse_progress(result.stdout)
    if result.returncode or values.get("progress") != "end":
        raise RuntimeError("Video decode/check failed: " + result.stderr[-1200:])
    frames = int(values.get("frame", "0"))
    duration = int(values.get("out_time_us", "0")) / 1000000
    if frames <= 0 or duration <= 0:
        raise RuntimeError("Could not measure decoded frames and video duration.")
    return {"frames": frames, "duration_seconds": duration,
            "measured_frames_per_second": frames / duration}


def save_report(folder, report):
    temporary = folder / "report.tmp"
    temporary.write_text(json.dumps(report, indent=2), encoding="utf-8")
    temporary.replace(folder / "report.json")


def packet_stats(ffmpeg, source, timeout):
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-xerror", "-nostdin",
               "-nostats", "-progress", "pipe:1", "-i", str(source), "-map", "0:v:0",
               "-an", "-c:v", "copy", "-f", "null", "-"]
    result = subprocess.run(command, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=timeout)
    values = parse_progress(result.stdout)
    if result.returncode or values.get("progress") != "end":
        raise RuntimeError("Video packet check failed: " + result.stderr[-1200:])
    count = int(values.get("frame", "0"))
    duration = int(values.get("out_time_us", "0")) / 1000000
    if count <= 0 or duration <= 0:
        raise RuntimeError("Could not measure video packet count and duration.")
    return {"packets": count, "duration_seconds": duration,
            "measured_packets_per_second": count / duration,
            "method": "streamcopy_packet_scan_not_full_decode"}


def timing_stats(ffmpeg, source, timeout):
    """Inspect native packet spacing; overall duration can hide timestamp gaps."""
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "info", "-debug_ts", "-nostdin",
         "-nostats", "-i", str(source), "-map", "0:v:0", "-an", "-c:v", "copy",
         "-f", "null", "-"], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout)
    if result.returncode:
        raise RuntimeError("Timestamp inspection failed: " + result.stderr[-1200:])
    pts = []
    for line in result.stderr.splitlines():
        if "demuxer ->" in line and "type:video" in line:
            found = re.search(r"pkt_pts_time:([-+0-9.eE]+)", line)
            if found:
                pts.append(float(found.group(1)))
    if len(pts) < 3:
        raise RuntimeError("Could not inspect native timestamps; source left untouched.")
    deltas = [b - a for a, b in zip(pts, pts[1:])]
    positive = [d for d in deltas if d > 0]
    if not positive:
        raise RuntimeError("No increasing video timestamps; source left untouched.")
    return {"packets_inspected": len(pts), "first_pts": pts[0], "last_pts": pts[-1],
            "median_spacing_seconds": statistics.median(positive),
            "largest_spacing_seconds": max(positive),
            "nonincreasing_timestamps": sum(d <= 0 for d in deltas),
            "spacing_over_50ms": sum(d > 0.05 for d in deltas)}


def make_normal_speed(ffmpeg, source, destination, game_seconds, deep_check=False):
    if destination.exists():
        raise RuntimeError("Normal-speed file exists; refusing to overwrite it.")
    timeout = max(180, game_seconds * 2)
    check_started = time.monotonic()
    print("Checking captured video packets...", flush=True)
    raw = packet_stats(ffmpeg, source, timeout)
    timing = timing_stats(ffmpeg, source, timeout)
    diagnostics = {"source_stats": raw, "source_timing": timing,
                   "game_seconds": game_seconds, "target_fps": 30,
                   "predicted_output_seconds": raw["packets"] / 30,
                   "status": "inspected_not_converted"}
    diagnostic_path = destination.with_suffix(".timing.json")
    diagnostic_path.write_text(json.dumps(diagnostics, indent=2), encoding="utf-8")
    check_seconds = time.monotonic() - check_started
    # This path is ONLY for native 2x / enforced 60 FPS recordings.
    # Validate the typical packet interval, not count divided by final timestamp.
    if abs(timing["median_spacing_seconds"] - 1 / 60) > 0.003:
        raise RuntimeError("Typical packet spacing is not near 60 FPS. Inspect the .timing.json; source preserved.")
    if abs(raw["packets"] / 30 - game_seconds) > max(2, game_seconds * 0.02):
        raise RuntimeError("Frame count differs substantially from expected match coverage. Inspect the .timing.json; source preserved.")
    if shutil.disk_usage(destination.parent).free < source.stat().st_size * 1.1 + 64 * 1024**2:
        raise RuntimeError("Not enough free space for a separate output; source preserved.")
    # Assign a fresh timestamp to each saved packet in order. Do NOT scale
    # existing timestamps: a gap near the end would be doubled as well.
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-xerror", "-nostdin", "-n",
               "-i", str(source), "-map", "0:v:0", "-an", "-map_metadata", "-1",
               "-map_metadata:s:v", "-1", "-c:v", "copy", "-r", "30",
               "-bsf:v", "setts=ts=N/(30*TB):duration=1/(30*TB)", str(destination)]
    print(f"Rebuilding timing at 30 FPS: approximately {raw['packets'] / 30:.2f}s. Source kept.", flush=True)
    convert_started = time.monotonic()
    decoded = None
    deep_seconds = 0
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=timeout)
        conversion_seconds = time.monotonic() - convert_started
        if result.returncode or not destination.exists() or destination.stat().st_size == 0:
            raise RuntimeError("Normal-speed remux failed; silent source kept. " + result.stderr[-1200:])
        check_started = time.monotonic()
        normal = packet_stats(ffmpeg, destination, timeout)
        check_seconds += time.monotonic() - check_started
        if normal["packets"] != raw["packets"]:
            raise RuntimeError("Packet count differs from source; source kept for review.")
        if abs(normal["measured_packets_per_second"] - 30) > 0.2:
            raise RuntimeError("Output did not validate near 30 FPS; source kept for review.")
        if abs(normal["duration_seconds"] - raw["packets"] / 30) > 0.1:
            raise RuntimeError("Output duration does not match rebuilt frame timing.")
        if deep_check:
            print("Running optional full decode check...", flush=True)
            deep_started = time.monotonic()
            decoded = decoded_frame_stats(ffmpeg, destination, max(300, game_seconds * 4))
            deep_seconds = time.monotonic() - deep_started
            if decoded["frames"] != raw["packets"]:
                raise RuntimeError("Decoded frames do not match the source packet count.")
    except BaseException:
        if destination.exists():
            destination.unlink()
        raise
    duration = normal["duration_seconds"]
    warning = None
    if abs(duration - game_seconds) > 1:
        warning = f"Replay interval is {game_seconds:.2f}s but output is {duration:.2f}s. Inspect game-clock coverage."
    diagnostics.update(status="converted_needs_visual_review", output_stats=normal)
    diagnostic_path.write_text(json.dumps(diagnostics, indent=2), encoding="utf-8")
    return {"source": str(source), "normal_speed_webm": str(destination),
            "source_timing": timing, "retiming_method": "packet_sequence_30fps",
            "source_stats": raw, "output_packets": normal["packets"],
            "output_fps_target": 30, "normal_duration_seconds": round(duration, 6),
            "duration_warning": warning, "audio_stream_selected": False,
            "conversion_seconds": round(conversion_seconds, 3),
            "validation_seconds": round(check_seconds, 3),
            "deep_check_seconds": round(deep_seconds, 3), "decoded_check": decoded,
            "output_bytes": destination.stat().st_size,
            "visual_review_required": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record", action="store_true", help="Record, validate and convert; otherwise check connection only")
    parser.add_argument("--full-match", action="store_true", help="Seek to zero and record to reported replay end")
    parser.add_argument("--deep-check", action="store_true", help="Also decode every final frame; adds processing time")
    parser.add_argument("--seconds", type=int, default=180, choices=range(20, 301), metavar="20-300")
    parser.add_argument("--speed", type=int, default=2, choices=[2])
    parser.add_argument("--fps", type=int, choices=[60], default=60,
                        help="This test uses enforced 60 FPS at requested 2x speed")
    parser.add_argument("--countdown", type=int, default=5, choices=range(0, 16), metavar="0-15")
    parser.add_argument("--insecure-localhost", action="store_true",
                        help="Skip TLS verification only for 127.0.0.1:2999, if Riot's supplied certificate fails")
    args = parser.parse_args()
    folder = BASE / "results" / datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    folder.mkdir(parents=True)
    fps = args.fps if args.fps is not None else 30 * args.speed
    report = {"test": f"{args.speed}x enforced silent capture", "script_version": "4.1",
              "seconds_requested": args.seconds, "speed_requested": args.speed,
              "fps_requested": fps, "output_retimed": False, "enforce_frame_rate": True, "audio_removed": False}
    status = 0
    try:
        if args.insecure_localhost:
            print("Local test: TLS verification disabled for 127.0.0.1:2999 only.")
        ffmpeg = find_ffmpeg() if args.record else None
        if args.record:
            print("Keep the replay in BORDERLESS mode, select your champion and pause.")
            print("Return to League now. Do not minimize it during capture.")
            for left in range(args.countdown, 0, -1):
                print(f"Starting in {left}...", flush=True)
                time.sleep(1)
        pipeline_started = time.monotonic()
        run(ReplayAPI(args.insecure_localhost), folder, args.seconds, args.record, report,
            speed=args.speed, fps=fps, ffmpeg=ffmpeg, full_match=args.full_match)
        if args.record:
            report["conversions"] = []
            for name in report["output_files"]:
                source = Path(name)
                destination = source.with_name(source.stem + "_normal_speed.webm")
                result = make_normal_speed(ffmpeg, source, destination, report["seconds_requested"], deep_check=args.deep_check)
                report["conversions"].append(result)
                print("Normal-speed WebM:", destination)
                print(f"Video packets preserved: {result['output_packets']}; duration: {result['normal_duration_seconds']:.2f}s; 30 FPS; no audio.")
                if result["duration_warning"]:
                    print("WARNING:", result["duration_warning"])
            report["output_retimed"] = True
            report["total_processing_seconds"] = round(time.monotonic() - pipeline_started, 3)
            conversion_time = sum(x["conversion_seconds"] for x in report["conversions"])
            checks_time = sum(x["validation_seconds"] for x in report["conversions"])
            print(f"Capture request to stop: {report['elapsed_seconds']:.2f}s")
            print(f"Normal-speed remux: {conversion_time:.2f}s; packet checks: {checks_time:.2f}s")
            print(f"TOTAL recording + file processing: {report['total_processing_seconds']:.2f}s (excludes setup/countdown/upload)")
            print("Watch the normal-speed WebM at normal player speed. Share report.json first and describe any stutter or missing sections.")
        has_warning = report.get("api_end_unconfirmed") or report.get("warning") or any(
            x.get("duration_warning") for x in report.get("conversions", []))
        report["status"] = ("completed_with_warnings_needs_review" if has_warning else
                            "completed_needs_visual_review") if args.record else "connected"
    except KeyboardInterrupt:
        status = 1
        report["status"] = "cancelled"
        report["error"] = "Cancelled by user"
        print("\nCancelled.")
    except Exception as error:
        status = 1
        report["status"] = "failed"
        report["error"] = f"{type(error).__name__}: {error}"
        print("\nERROR:", report["error"])
        if isinstance(error, ssl.SSLCertVerificationError):
            print("For this local test, retry with --insecure-localhost. See README.txt.")
        elif isinstance(error, (ConnectionError, TimeoutError, OSError)):
            print("Open a replay in League on THIS PC; enable Replay API and reopen it if necessary.")
    finally:
        save_report(folder, report)
        print("Diagnostic report:", folder / "report.json")
    return status


if __name__ == "__main__":
    sys.exit(main())
