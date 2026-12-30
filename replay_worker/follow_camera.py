"""Native per-frame selection-offset track, with a real camera-motion preflight."""
import math
import time

from review_camera import ReviewCamera


def movement_span(samples):
    usable = [s for s in samples if isinstance(s.get("position"), dict)]
    if len(usable) < 2:
        return 0.0
    origin = usable[0]["position"]
    # Horizontal movement only; zoom/height changes do not count as following.
    return max(math.hypot(s["position"]["x"] - origin["x"],
                          s["position"]["z"] - origin["z"]) for s in usable)


class FollowCamera(ReviewCamera):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.original_sequence = None
        self.sequence = None
        self.track_last_check = -math.inf
        self.height = float(self.settings.get("camera_height", 1800))
        self.preview_start = float(self.settings.get("preview_start_game_seconds", 90))
        self.preview_duration = float(self.settings.get("preview_duration_game_seconds", 12))
        if not (math.isfinite(self.height) and 1000 <= self.height <= 2600):
            raise ValueError("camera_height must be 1000..2600")
        if not (math.isfinite(self.preview_start) and self.preview_start >= 0
                and math.isfinite(self.preview_duration) and 5 <= self.preview_duration <= 30):
            raise ValueError("Invalid camera preview timing")
        self.rotation = {"x": 0.0, "y": 56.0, "z": 0.0}
        self.offset = {"x": 0.0, "y": self.height,
                       "z": -self.height / math.tan(math.radians(56))}

    def prepare(self):
        super().prepare()
        schema = self.api.call("/swagger/v3/openapi.json")
        components = schema.get("components", {}).get("schemas", {})
        sequence_fields = components.get("Sequence", {}).get("properties", {})
        render_fields = components.get("Render", {}).get("properties", {})
        if ("selectionOffset" not in sequence_fields or "selectionOffset" not in render_fields
                or "fps" not in components.get("HudCameraMode", {}).get("enum", [])
                or not {"get", "post"}.issubset(schema.get("paths", {}).get("/replay/sequence", {}))):
            raise RuntimeError("This client lacks the native selection-offset sequence controls.")
        self.original_sequence = self.api.call("/replay/sequence")
        if not isinstance(self.original_sequence, dict):
            raise RuntimeError("Unexpected sequence response; no camera track changed.")
        length = float(self.api.call("/replay/playback")["length"])
        if not math.isfinite(length) or length <= 5:
            raise RuntimeError("Replay length is unavailable.")
        self.sequence = {"selectionOffset": [
            {"time": 0.0, "value": dict(self.offset), "blend": "linear"},
            {"time": length + 5, "value": dict(self.offset), "blend": "linear"}]}
        self.metrics.update(strategy="native_selection_offset_track", original_sequence=self.original_sequence,
                            sequence=self.sequence, rotation=self.rotation)
        self.save()

    def desired(self, game_time):
        return {"cameraMode": "fps", "cameraAttached": False, "selectionName": self.target,
                "cameraRotation": dict(self.rotation), "interfaceAll": True,
                "interfaceScoreboard": self.scoreboard_at(game_time)}

    def mismatches(self, state, desired):
        scalar = {k: v for k, v in desired.items() if k != "cameraRotation"}
        missing = super().mismatches(state, scalar)
        if "cameraRotation" in desired:
            actual = state.get("cameraRotation", {})
            if any(not isinstance(actual.get(k), (int, float)) or
                   not math.isfinite(actual[k]) or abs(actual[k]-v) > .01
                   for k, v in desired["cameraRotation"].items()):
                missing.append("cameraRotation")
        return missing

    def track_matches(self, sequence):
        if not isinstance(sequence, dict):
            return False
        frames = sequence.get("selectionOffset", [])
        if not isinstance(frames, list) or len(frames) != 2:
            return False
        for actual, expected in zip(frames, self.sequence["selectionOffset"]):
            if not isinstance(actual, dict) or not isinstance(actual.get("value"), dict):
                return False
            try:
                actual_time = float(actual["time"])
                if not math.isfinite(actual_time) or abs(actual_time-expected["time"]) > .05:
                    return False
                if any(not math.isfinite(float(actual["value"][k])) or
                       abs(float(actual["value"][k])-v) > .05 for k, v in self.offset.items()):
                    return False
            except (KeyError, TypeError, ValueError):
                return False
        return True

    def install_track(self):
        self.api.call("/replay/sequence", self.sequence)
        returned = self.api.call("/replay/sequence")
        if not self.track_matches(returned):
            self.metrics["unexpected_sequence_response"] = returned
            self.save()
            raise RuntimeError("League did not confirm the relative camera track; no recording started.")
        self.track_last_check = self.clock()

    def before_recording(self, game_time):
        # Native sequence evaluates selectionOffset inside the game each frame.
        # The script never pans the camera at its slow polling interval.
        super().before_recording(game_time)
        self.install_track()
        self.api.call("/replay/render", {"selectionOffset": dict(self.offset)})
        self.metrics["status"] = "camera_track_installed_needs_motion_check"
        self.save()

    def seek(self, game_time):
        self.api.call("/replay/playback", {"paused": True, "time": game_time, "speed": 1})
        deadline = self.clock() + 120
        while self.clock() < deadline:
            state = self.api.call("/replay/playback")
            if not state.get("seeking") and abs(float(state.get("time", -100))-game_time) <= .5:
                return
            self.sleep(.25)
        raise RuntimeError("Camera preview seek timed out; no recording started.")

    def check_motion(self):
        length = float(self.api.call("/replay/playback")["length"])
        start = min(self.preview_start, max(0, length-self.preview_duration-2))
        duration = min(self.preview_duration, length-start-1)
        samples = []
        check = {"start_game_seconds": start, "duration_game_seconds": duration,
                 "samples": samples, "status": "running", "visual_confirmation_required": True}
        self.metrics["motion_check"] = check
        self.save()
        print(f"Camera preview: watch {self.target or self.aliases[0]} for {duration:g}s. "
              "Do not touch the camera. Nothing is being recorded yet.", flush=True)
        try:
            self.seek(start)
            self.before_recording(start)
            self.api.call("/replay/playback", {"paused": False, "speed": 1})
            deadline = self.clock() + max(30, duration*3)
            last_time = start
            while self.clock() < deadline:
                playback = self.api.call("/replay/playback")
                game_time = float(playback.get("time", start))
                state = self.api.call("/replay/render")
                expected = self.desired(game_time)
                # Scoreboard schedule is irrelevant to the movement check.
                expected.pop("interfaceScoreboard")
                if self.mismatches(state, expected):
                    raise RuntimeError("Camera mode or student changed during preview.")
                position = state.get("cameraPosition", {})
                if (isinstance(position, dict) and all(isinstance(position.get(k), (int,float))
                    and math.isfinite(position[k]) for k in ("x", "y", "z")) and game_time >= start+1):
                    samples.append({"game_time": game_time, "position": dict(position),
                                    "selectionName": state.get("selectionName")})
                last_time = game_time
                if game_time >= start+duration:
                    break
                self.sleep(.25)
            span = movement_span(samples)
            check.update(horizontal_movement_units=span, last_game_seconds=last_time)
            if last_time < start+duration-.5 or len(samples) < 5 or span < 25:
                check["status"] = "movement_not_verified"
                raise RuntimeError("Camera movement was not verified. No video recorded. "
                                   "The champion may be stationary/dead, or the camera may still be stuck. "
                                   "Send camera_report.json; this is not a confirmed follow result.")
            check["status"] = "camera_movement_observed"
            self.metrics["status"] = "motion_observed_visual_review_required"
            print(f"Camera movement observed ({span:.1f} world units). Preview finished.", flush=True)
        except BaseException as error:
            check["error"] = str(error)
            if check["status"] == "running":
                check["status"] = "failed"
            raise
        finally:
            try:
                self.api.call("/replay/playback", {"paused": True, "speed": 1})
            except Exception as error:
                check["pause_error"] = str(error)
            self.save()

    def on_recording(self, game_time):
        super().on_recording(game_time)
        if self.clock()-self.track_last_check >= 10:
            self.track_last_check = self.clock()
            if not self.track_matches(self.api.call("/replay/sequence")):
                self.install_track()
                self.event("relative_track_reapplied", game_time=game_time)

    def restore(self):
        if self.original_sequence is not None:
            try:
                self.api.call("/replay/sequence", self.original_sequence)
            except Exception as error:
                self.metrics["sequence_restore_error"] = str(error)
        super().restore()
        if self.initial is not None:
            data = {k:self.initial[k] for k in ("cameraRotation", "cameraPosition") if k in self.initial}
            try:
                self.api.call("/replay/render", data)
            except Exception as error:
                self.metrics["position_restore_error"] = str(error)
        self.save()
