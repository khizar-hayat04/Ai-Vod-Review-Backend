"""Copy the already corrected native VP9 into MP4. No video encoder is used."""
from pathlib import Path
import re
import shutil
import subprocess
import time

import league_replay_test as capture


def source_is_vp9(ffmpeg, source):
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostdin", "-i", str(source), "-map", "0:v:0",
         "-frames:v", "1", "-an", "-c:v", "copy", "-f", "null", "-"],
        capture_output=True, text=True, errors="replace", timeout=60)
    header = result.stderr.split("Output #", 1)[0]
    return result.returncode == 0 and bool(re.search(r"Video:\s*vp9\b", header))


def export_vp9_mp4(ffmpeg, source, destination, frames, duration):
    source, destination = Path(source), Path(destination)
    if destination.exists():
        raise RuntimeError("MP4 already exists; refusing to overwrite: " + str(destination))
    if not source.is_file() or frames < 1 or duration <= 0:
        raise ValueError("Missing source or invalid expected timing")
    if not source_is_vp9(ffmpeg, source):
        raise RuntimeError("Expected League's native VP9 recording; no encoding fallback was attempted.")
    if shutil.disk_usage(destination.parent).free < source.stat().st_size * 1.02 + 64 * 1024**2:
        raise RuntimeError("Not enough free space for a separate MP4; normal-speed WebM kept.")
    temporary = destination.with_name(destination.stem + ".partial.mp4")
    if temporary.exists():
        raise RuntimeError("A partial MP4 already exists; choose a new output folder.")
    progress = destination.with_suffix(".progress.txt")
    log = destination.with_suffix(".export.log")
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-xerror", "-nostdin", "-n",
               "-nostats", "-progress", str(progress), "-i", str(source),
               "-map", "0:v:0", "-an", "-map_metadata", "-1", "-map_metadata:s:v", "-1",
               "-c:v", "copy", "-movflags", "+faststart", str(temporary)]
    started = time.monotonic()
    process = None
    try:
        with log.open("w", encoding="utf-8") as errors:
            process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=errors)
            printed = 0
            while process.poll() is None:
                now = time.monotonic()
                if now - started > max(180, duration * 2):
                    raise RuntimeError("MP4 copy timed out; WebM kept. See " + str(log))
                if now - printed > 5:
                    if shutil.disk_usage(destination.parent).free < 64 * 1024**2:
                        raise RuntimeError("Low disk space; normal-speed WebM kept.")
                    if progress.exists():
                        values = capture.parse_progress(progress.read_text(errors="replace"))
                        video_seconds = max(0, int(values.get("out_time_us", "0"))) / 1e6
                        print(f"MP4 copy: {min(100, video_seconds / duration * 100):.1f}%", flush=True)
                    printed = now
                time.sleep(.1)
        copy_seconds = time.monotonic() - started
        if process.returncode or not temporary.is_file() or temporary.stat().st_size == 0:
            raise RuntimeError("MP4 copy failed; see " + str(log) + "\n" + log.read_text(errors="replace")[-1200:])
        check_start = time.monotonic()
        checked = capture.packet_stats(ffmpeg, temporary, max(180, duration * 2))
        if checked["packets"] != frames or abs(checked["duration_seconds"] - duration) > .1:
            raise RuntimeError("MP4 frame count/duration mismatch; normal-speed WebM kept.")
        if destination.exists():
            raise RuntimeError("Destination appeared during export; refusing overwrite.")
        temporary.rename(destination)
        return {"path": str(destination), "codec": "vp9", "container": "mp4",
                "mode": "streamcopy", "reencoded": False, "audio": False,
                "copy_seconds": round(copy_seconds, 3),
                "validation_seconds": round(time.monotonic() - check_start, 3),
                "seconds": round(time.monotonic() - started, 3),
                "size_bytes": destination.stat().st_size,
                "nominal_duration_seconds": duration, "stats": checked,
                "visual_review_required": True}
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        temporary.unlink(missing_ok=True)
