#!/usr/bin/env python3
"""Standalone Gemini gameplay-review CLI; intentionally independent of the app."""

from __future__ import annotations

import argparse
import json
import math
import mimetypes
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping


DEFAULT_MODEL = "gemini-2.5-flash"
MAX_ANALYSIS_SECONDS = 10 * 60
RETRY_DELAYS_SECONDS = (1, 2)
POLL_INTERVAL_SECONDS = 5

RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "findings": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "start_s": {"type": "NUMBER"},
                    "end_s": {"type": "NUMBER"},
                    "category": {"type": "STRING"},
                    "severity": {"type": "INTEGER", "minimum": 1, "maximum": 3},
                    "confidence": {"type": "NUMBER", "minimum": 0, "maximum": 1},
                    "evidence": {"type": "STRING"},
                    "mistake": {"type": "STRING"},
                    "improvement": {"type": "STRING"},
                },
                "required": [
                    "start_s",
                    "end_s",
                    "category",
                    "severity",
                    "confidence",
                    "evidence",
                    "mistake",
                    "improvement",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["findings"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class Chunk:
    index: int
    start_s: float
    end_s: float


class ReviewError(Exception):
    """An expected, user-facing review error."""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Review one player's League or Valorant gameplay with Gemini."
    )
    parser.add_argument("--video", required=True, type=Path, help="Local video file")
    parser.add_argument("--game", required=True, choices=("league", "valorant"))
    parser.add_argument("--champion", help="Student-provided League champion")
    parser.add_argument("--agent", help="Student-provided Valorant agent")
    parser.add_argument("--role", required=True, help="Student-provided role")
    parser.add_argument("--player-name", help="Optional student-provided name")
    parser.add_argument("--chunk-seconds", type=float, default=180)
    parser.add_argument("--overlap-seconds", type=float, default=10)
    parser.add_argument("--fps", type=float, default=1)
    parser.add_argument("--resolution", choices=("default", "low"), default="default")
    parser.add_argument("--start", type=float, help="Start time in seconds (default: 0)")
    parser.add_argument("--end", type=float, help="End time in seconds (default: video end)")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("video_review.json"),
        help="Output JSON path (default: ./video_review.json)",
    )
    parser.add_argument(
        "--calibrate",
        action="store_true",
        help="Analyze exactly 120-180 seconds and print unmodified returned timestamps",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow analysis ranges longer than 10 minutes",
    )
    return parser


def validate_arguments(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.game == "league":
        if not args.champion or not args.champion.strip() or args.agent:
            parser.error("League requires --champion and does not accept --agent.")
    elif not args.agent or not args.agent.strip() or args.champion:
        parser.error("Valorant requires --agent and does not accept --champion.")
    if not args.role.strip():
        parser.error("--role must not be empty.")

    if not math.isfinite(args.chunk_seconds) or args.chunk_seconds <= 0:
        parser.error("--chunk-seconds must be a finite number greater than zero.")
    if (
        not math.isfinite(args.overlap_seconds)
        or args.overlap_seconds < 0
        or args.overlap_seconds >= args.chunk_seconds
    ):
        parser.error("--overlap-seconds must be non-negative and less than --chunk-seconds.")
    if not math.isfinite(args.fps) or args.fps <= 0:
        parser.error("--fps must be a finite number greater than zero.")
    for option in ("start", "end"):
        value = getattr(args, option)
        if value is not None and (not math.isfinite(value) or value < 0):
            parser.error(f"--{option} must be a finite, non-negative number.")
    if args.start is not None and args.end is not None and args.end <= args.start:
        parser.error("--end must be greater than --start.")
    if args.calibrate and (args.start is not None or args.end is not None):
        parser.error("--calibrate always uses 120-180 seconds; omit --start and --end.")
    if not args.video.is_file():
        parser.error(f"Video file does not exist or is not a file: {args.video}")


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values

    allowed = {
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
        "PRICE_IN_PER_M",
        "PRICE_OUT_PER_M",
    }
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].lstrip()
        if "=" not in stripped:
            continue
        name, raw_value = stripped.split("=", 1)
        name = name.strip()
        if name not in allowed:
            continue

        value = raw_value.strip()
        if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
            value = value[1:-1]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        values[name] = value
    return values


def parse_price(config: Mapping[str, str], name: str) -> float | None:
    value = config.get(name, "").strip()
    if not value:
        return None
    try:
        price = float(value)
    except ValueError as exc:
        raise ReviewError(f"{name} in the backend .env must be a number.") from exc
    if not math.isfinite(price) or price < 0:
        raise ReviewError(f"{name} in the backend .env must be a finite, non-negative number.")
    return price


def get_field(value: Any, name: str) -> Any:
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)


def get_file_state(file_resource: Any) -> str:
    state = get_field(file_resource, "state")
    state_name = get_field(state, "name")
    return str(state_name if state_name is not None else state or "").split(".")[-1].upper()


def wait_for_active_file(client: Any, uploaded_file: Any) -> Any:
    name = get_field(uploaded_file, "name")
    if not name:
        raise ReviewError("The Files API upload returned no file name; cannot poll or delete it.")

    current = uploaded_file
    while True:
        state = get_file_state(current)
        if state == "ACTIVE":
            return current
        if state == "FAILED":
            raise ReviewError("Gemini failed to process the uploaded video.")
        print(f"Waiting for video processing (state: {state or 'unknown'})...")
        time.sleep(POLL_INTERVAL_SECONDS)
        current = client.files.get(name=name)


def parse_duration_seconds(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        duration = float(value)
        return duration if math.isfinite(duration) and duration >= 0 else None
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)s\s*", value)
    if not match:
        return None
    duration = float(match.group(1))
    return duration if math.isfinite(duration) and duration >= 0 else None


def get_video_duration(file_resource: Any) -> float | None:
    metadata = get_field(file_resource, "video_metadata")
    duration = get_field(metadata, "video_duration")
    return parse_duration_seconds(duration)


def format_seconds(value: float) -> str:
    total = max(0, int(value))
    return f"{total // 60:02d}:{total % 60:02d}"


def format_offset(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".") + "s"


def make_chunks(start_s: float, end_s: float, chunk_seconds: float, overlap_seconds: float) -> list[Chunk]:
    chunks: list[Chunk] = []
    start = start_s
    while start < end_s:
        end = min(start + chunk_seconds, end_s)
        chunks.append(Chunk(index=len(chunks) + 1, start_s=start, end_s=end))
        if end >= end_s:
            break
        next_start = end - overlap_seconds
        if next_start <= start:
            raise ReviewError("Chunk settings do not advance the analysis range.")
        start = next_start
    return chunks


def read_prompt(game: str, champion: str | None, agent: str | None, role: str, player_name: str) -> str:
    prompt_path = Path(__file__).resolve().parent / "prompts" / f"{game}.txt"
    try:
        template = prompt_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReviewError(f"Could not read prompt file: {prompt_path}") from exc
    substitutions = {
        "champion": champion or "",
        "agent": agent or "",
        "role": role,
        "player_name": player_name or "not provided",
    }
    try:
        return template.format_map(substitutions)
    except KeyError as exc:
        raise ReviewError(f"Prompt file contains an unknown placeholder: {exc.args[0]}") from exc


def require_finite_number(value: Any, field: str, finding_index: int) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"finding {finding_index}: {field} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"finding {finding_index}: {field} must be finite")
    return number


def parse_findings(
    text: str,
    chunk_duration: float,
    calibrate: bool = False,
) -> list[dict[str, Any]]:
    payload = json.loads(text)
    if not isinstance(payload, dict) or not isinstance(payload.get("findings"), list):
        raise ValueError("JSON response must contain a findings array")

    findings: list[dict[str, Any]] = []
    expected_strings = ("category", "evidence", "mistake", "improvement")
    for index, raw in enumerate(payload["findings"], start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"finding {index} must be an object")

        start_s = require_finite_number(raw.get("start_s"), "start_s", index)
        end_s = require_finite_number(raw.get("end_s"), "end_s", index)
        confidence = require_finite_number(raw.get("confidence"), "confidence", index)
        severity = raw.get("severity")
        if type(severity) is not int or severity not in (1, 2, 3):
            raise ValueError(f"finding {index}: severity must be 1, 2, or 3")
        if not 0 <= confidence <= 1:
            raise ValueError(f"finding {index}: confidence must be between 0 and 1")
        if start_s < 0 or end_s < start_s or (not calibrate and end_s > chunk_duration):
            raise ValueError(
                f"finding {index}: timestamps must be non-negative and ordered"
                + (" and within the chunk" if not calibrate else "")
            )

        finding: dict[str, Any] = {
            "start_s": start_s,
            "end_s": end_s,
            "severity": severity,
            "confidence": confidence,
        }
        for field in expected_strings:
            value = raw.get(field)
            if not isinstance(value, str):
                raise ValueError(f"finding {index}: {field} must be a string")
            finding[field] = value
        findings.append(finding)
    return findings


def read_usage(response: Any) -> tuple[int, int]:
    usage = get_field(response, "usage_metadata")
    input_tokens = get_field(usage, "prompt_token_count")
    output_tokens = get_field(usage, "candidates_token_count")
    return (
        input_tokens if type(input_tokens) is int and input_tokens >= 0 else 0,
        output_tokens if type(output_tokens) is int and output_tokens >= 0 else 0,
    )


def redact_error(error: Exception, api_key: str) -> str:
    message = str(error) or "No additional error details"
    if api_key:
        message = message.replace(api_key, "[REDACTED]")
    return f"{type(error).__name__}: {message}"


def generate_chunk(
    client: Any,
    types: Any,
    model: str,
    file_uri: str,
    mime_type: str,
    prompt: str,
    chunk: Chunk,
    fps: float,
    resolution: str,
    api_key: str,
    calibrate: bool,
) -> tuple[list[dict[str, Any]], int, int, float, int]:
    video_part = types.Part(
        file_data=types.FileData(file_uri=file_uri, mime_type=mime_type),
        video_metadata=types.VideoMetadata(
            start_offset=format_offset(chunk.start_s),
            end_offset=format_offset(chunk.end_s),
            fps=fps,
        ),
    )
    config_values: dict[str, Any] = {
        "response_mime_type": "application/json",
        "response_schema": RESPONSE_SCHEMA,
    }
    if resolution == "low":
        config_values["media_resolution"] = "MEDIA_RESOLUTION_LOW"
    config = types.GenerateContentConfig(**config_values)
    contents = [
        types.Content(
            role="user",
            parts=[types.Part(text=prompt), video_part],
        )
    ]

    input_tokens = 0
    output_tokens = 0
    latency_s = 0.0
    last_error: Exception | None = None
    for attempt in range(1, 4):
        print(f"Chunk {chunk.index}: attempt {attempt}/3 ({format_seconds(chunk.start_s)}-{format_seconds(chunk.end_s)})")
        started = time.monotonic()
        try:
            response = client.models.generate_content(
                model=model,
                contents=contents,
                config=config,
            )
            attempt_input, attempt_output = read_usage(response)
            input_tokens += attempt_input
            output_tokens += attempt_output
            response_text = get_field(response, "text")
            if not isinstance(response_text, str) or not response_text.strip():
                raise ValueError("Gemini returned an empty text response")
            findings = parse_findings(
                response_text,
                chunk.end_s - chunk.start_s,
                calibrate=calibrate,
            )
            latency_s += time.monotonic() - started
            return findings, input_tokens, output_tokens, latency_s, attempt
        except Exception as error:
            latency_s += time.monotonic() - started
            last_error = error
            print(f"Chunk {chunk.index} attempt {attempt} failed: {redact_error(error, api_key)}", file=sys.stderr)
            if attempt < 3:
                time.sleep(RETRY_DELAYS_SECONDS[attempt - 1])

    raise ChunkRetryError(
        message=redact_error(last_error or RuntimeError("Unknown chunk error"), api_key),
        attempts=3,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        latency_s=latency_s,
    )


class ChunkRetryError(Exception):
    def __init__(
        self,
        message: str,
        attempts: int,
        input_tokens: int,
        output_tokens: int,
        latency_s: float,
    ) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.latency_s = latency_s


def merge_findings(chunk_findings: list[tuple[int, dict[str, Any]]]) -> list[dict[str, Any]]:
    ordered = sorted(
        chunk_findings,
        key=lambda item: (item[1]["start_s"], -item[1]["confidence"]),
    )
    merged: list[tuple[int, dict[str, Any]]] = []
    for chunk_index, candidate in ordered:
        matches = [
            index
            for index, (existing_chunk, existing) in enumerate(merged)
            if existing_chunk != chunk_index
            and existing["category"].strip().casefold() == candidate["category"].strip().casefold()
            and abs(existing["start_s"] - candidate["start_s"]) <= 8
        ]
        if not matches:
            merged.append((chunk_index, candidate))
            continue

        group = [merged[index] for index in matches] + [(chunk_index, candidate)]
        winner = max(group, key=lambda item: item[1]["confidence"])
        for index in reversed(matches):
            merged.pop(index)
        merged.append(winner)
    merged.sort(key=lambda item: item[1]["start_s"])
    return [finding for _, finding in merged]


def atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        temporary_path.replace(path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def print_findings(findings: list[dict[str, Any]], calibration: bool) -> None:
    if calibration:
        print("\nCalibration raw timestamps (not offset or converted):")
        time_heading = "Raw seconds"
    else:
        print("\nGameplay review findings:")
        time_heading = "Time"
    print(f"{time_heading:<22} {'Category':<20} {'Severity':<9} {'Confidence':<11} Advice")
    print("-" * 100)
    for finding in findings:
        advice = finding["improvement"].replace("\n", " ").strip()
        if calibration:
            time_label = f"{finding['start_s']:g}-{finding['end_s']:g}"
        else:
            time_label = format_seconds(finding["start_s"])
        print(
            f"{time_label:<22.22} "
            f"{finding['category']:<20.20} "
            f"{finding['severity']:<9} "
            f"{finding['confidence']:<11.2f} "
            f"{advice}"
        )
    if not findings:
        print("No clear mistakes found.")


def report_cost(
    input_tokens: int,
    output_tokens: int,
    price_in_per_m: float | None,
    price_out_per_m: float | None,
) -> None:
    print(f"Total tokens: input={input_tokens}, output={output_tokens}")
    if price_in_per_m is not None and price_out_per_m is not None:
        cost = (input_tokens * price_in_per_m + output_tokens * price_out_per_m) / 1_000_000
        print(f"Estimated cost: ${cost:.6f}")
    elif price_in_per_m is not None or price_out_per_m is not None:
        print("Estimated cost unavailable: set both PRICE_IN_PER_M and PRICE_OUT_PER_M in .env.")


def run_review(args: argparse.Namespace, api_key: str, config: Mapping[str, str]) -> int:
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise ReviewError(
            "google-genai is not installed. Install it with: "
            "python -m pip install -r requirements-dev.txt"
        ) from exc

    model = config.get("GEMINI_MODEL", "").strip() or DEFAULT_MODEL
    price_in = parse_price(config, "PRICE_IN_PER_M")
    price_out = parse_price(config, "PRICE_OUT_PER_M")
    game_identity = args.champion if args.game == "league" else args.agent
    prompt = read_prompt(
        args.game,
        args.champion,
        args.agent,
        args.role,
        args.player_name or "not provided",
    )
    video_path = args.video.expanduser().resolve()
    guessed_mime_type, _ = mimetypes.guess_type(video_path.name)
    if not guessed_mime_type or not guessed_mime_type.startswith("video/"):
        raise ReviewError(f"Could not determine a video MIME type from: {video_path.name}")

    output_path = args.out.expanduser()
    if not output_path.is_absolute():
        output_path = Path.cwd() / output_path

    client = genai.Client(api_key=api_key)
    uploaded_file: Any = None
    uploaded_name: str | None = None
    chunk_findings: list[tuple[int, dict[str, Any]]] = []
    result: dict[str, Any] = {
        "model": model,
        "game": args.game,
        "identity": game_identity,
        "role": args.role,
        "player_name": args.player_name or "not provided",
        "resolution": args.resolution,
        "fps": args.fps,
        "findings": [],
        "chunks": [],
        "totals": {"input_tokens": 0, "output_tokens": 0, "latency_s": 0.0},
        "errors": [],
    }
    run_failed = False
    cleanup_failed = False

    try:
        print(f"Uploading video once: {video_path.name}")
        uploaded_file = client.files.upload(file=str(video_path))
        uploaded_name = get_field(uploaded_file, "name")
        active_file = wait_for_active_file(client, uploaded_file)
        duration = get_video_duration(active_file)

        if args.calibrate:
            start_s, end_s = 120.0, 180.0
            if duration is None:
                raise ReviewError(
                    "Gemini did not return the video's duration; cannot validate the calibration range."
                )
            if duration < end_s:
                raise ReviewError("Calibration requires a video at least 180 seconds long.")
        else:
            start_s = 0.0 if args.start is None else args.start
            if args.end is not None:
                end_s = args.end
            elif duration is not None:
                end_s = duration
            else:
                raise ReviewError(
                    "Gemini did not return the video's duration; pass --end to specify "
                    "an explicit analysis range."
                )
            if end_s <= start_s:
                raise ReviewError("--end must be greater than the selected start time.")
            if duration is not None and end_s > duration:
                raise ReviewError(f"--end ({end_s:g}s) exceeds the video duration ({duration:g}s).")

        selected_duration = end_s - start_s
        if selected_duration > MAX_ANALYSIS_SECONDS and not args.force:
            raise ReviewError(
                "The requested range exceeds 10 minutes. Narrow it with --start/--end "
                "or pass --force to continue."
            )

        if args.calibrate:
            chunks = [Chunk(index=1, start_s=start_s, end_s=end_s)]
        else:
            chunks = make_chunks(
                start_s,
                end_s,
                args.chunk_seconds,
                args.overlap_seconds,
            )

        active_uri = get_field(active_file, "uri")
        mime_type = get_field(active_file, "mime_type") or guessed_mime_type
        if not active_uri:
            raise ReviewError("The Files API did not return a reusable video URI.")

        result["range"] = {"start_s": start_s, "end_s": end_s}
        result["uploaded_file"] = video_path.name
        result["total_chunks"] = len(chunks)
        atomic_write_json(output_path, result)

        for chunk in chunks:
            chunk_record: dict[str, Any] = {
                "index": chunk.index,
                "start_s": chunk.start_s,
                "end_s": chunk.end_s,
            }
            try:
                findings, input_tokens, output_tokens, latency_s, attempts = generate_chunk(
                    client=client,
                    types=types,
                    model=model,
                    file_uri=active_uri,
                    mime_type=mime_type,
                    prompt=prompt,
                    chunk=chunk,
                    fps=args.fps,
                    resolution=args.resolution,
                    api_key=api_key,
                    calibrate=args.calibrate,
                )
                chunk_record.update(
                    {
                        "status": "completed",
                        "attempts": attempts,
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                        "latency_s": round(latency_s, 3),
                    }
                )
                for finding in findings:
                    absolute = dict(finding)
                    if not args.calibrate:
                        absolute["start_s"] += chunk.start_s
                        absolute["end_s"] += chunk.start_s
                    chunk_findings.append((chunk.index, absolute))
            except ChunkRetryError as error:
                run_failed = True
                chunk_record.update(
                    {
                        "status": "failed",
                        "attempts": error.attempts,
                        "input_tokens": error.input_tokens,
                        "output_tokens": error.output_tokens,
                        "latency_s": round(error.latency_s, 3),
                        "error": str(error),
                    }
                )
                result["errors"].append(
                    {"chunk": chunk.index, "error": str(error)}
                )

            result["chunks"].append(chunk_record)
            result["totals"]["input_tokens"] += chunk_record.get("input_tokens", 0)
            result["totals"]["output_tokens"] += chunk_record.get("output_tokens", 0)
            result["totals"]["latency_s"] = round(
                result["totals"]["latency_s"] + chunk_record.get("latency_s", 0.0),
                3,
            )
            result["findings"] = (
                [finding for _, finding in chunk_findings]
                if args.calibrate
                else merge_findings(chunk_findings)
            )
            atomic_write_json(output_path, result)
            print(
                f"Chunk {chunk.index}/{len(chunks)}: {chunk_record['status']}; "
                f"input={chunk_record.get('input_tokens', 0)}, "
                f"output={chunk_record.get('output_tokens', 0)}, "
                f"latency={chunk_record.get('latency_s', 0.0):.3f}s"
            )

        print_findings(result["findings"], args.calibrate)
        report_cost(
            result["totals"]["input_tokens"],
            result["totals"]["output_tokens"],
            price_in,
            price_out,
        )
        print(f"Total model-call latency: {result['totals']['latency_s']:.3f}s")
        print(f"Results written to: {output_path}")
    finally:
        if uploaded_name:
            try:
                client.files.delete(name=uploaded_name)
                print("Deleted uploaded Gemini file.")
            except Exception as error:
                cleanup_failed = True
                message = redact_error(error, api_key)
                print(f"Could not delete uploaded Gemini file: {message}", file=sys.stderr)
                result["cleanup_error"] = message
                try:
                    atomic_write_json(output_path, result)
                except OSError as write_error:
                    print(
                        f"Could not save cleanup status: {redact_error(write_error, api_key)}",
                        file=sys.stderr,
                    )
        try:
            client.close()
        except Exception as error:
            cleanup_failed = True
            print(
                f"Could not close Gemini client: {redact_error(error, api_key)}",
                file=sys.stderr,
            )

    return 1 if run_failed or cleanup_failed else 0


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    validate_arguments(parser, args)

    backend_root = Path(__file__).resolve().parents[1]
    env_path = backend_root / ".env"
    config = parse_env_file(env_path)
    api_key = config.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print(
            f"Error: GEMINI_API_KEY is missing from {env_path}. Add it to the backend .env file.",
            file=sys.stderr,
        )
        return 2

    try:
        return run_review(args, api_key, config)
    except ReviewError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except Exception as error:
        print(f"Error: {redact_error(error, api_key)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
