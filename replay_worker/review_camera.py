"""Replay API champion-follow and timed spectator scoreboard controls."""
import json
import math
import time


def champion_aliases(player):
    names = []
    raw = player.get("rawChampionName", "")
    if isinstance(raw, str) and raw.startswith("game_character_displayname_"):
        names.append(raw[len("game_character_displayname_"):])
    name = player.get("championName")
    if isinstance(name, str) and name.strip():
        names.append(name.strip())
    return list(dict.fromkeys(names))


def identity(player):
    return str(player.get("riotId") or player.get("summonerName") or "unknown player")


def player_aliases(player):
    """Known roster identities; the render API may return a name without #tag."""
    names = []
    for key in ("riotId", "riotIdGameName", "summonerName"):
        value = player.get(key)
        if isinstance(value, str) and value.strip():
            value = value.strip()
            names.append(value)
            if "#" in value:
                names.append(value.rsplit("#", 1)[0].strip())
    return list(dict.fromkeys(n for n in names if n))


def verified_readback_names(selected, players):
    candidates = champion_aliases(selected) + player_aliases(selected)
    others = {n.casefold() for p in players if p is not selected
              for n in champion_aliases(p) + player_aliases(p)}
    # A shared game name without its tag cannot identify the selected student.
    return list(dict.fromkeys(n for n in candidates if n.casefold() not in others))


def record_roster_selection(selected, players, report):
    aliases = champion_aliases(selected)
    if any(p is not selected and set(n.casefold() for n in aliases).intersection(
            n.casefold() for n in champion_aliases(p)) for p in players):
        raise RuntimeError("Duplicate champion names are unsupported in this camera test.")
    report["selected_student"] = {
        "player": identity(selected),
        "champion": selected.get("championName", aliases[0]),
        "team": selected.get("team"),
        "selection_names": aliases,
        "roster_verified": True,
        "accepted_readback_names": verified_readback_names(selected, players),
    }
    return aliases


def choose_target(api, configured, report, select_player=None):
    players = []
    try:
        value = api.call("/liveclientdata/playerlist")
        if isinstance(value, list):
            players = [p for p in value if isinstance(p, dict) and champion_aliases(p)]
        elif isinstance(value, dict) and isinstance(value.get("allPlayers"), list):
            players = [p for p in value["allPlayers"] if isinstance(p, dict) and champion_aliases(p)]
    except Exception as error:
        report["roster_unavailable"] = str(error)
    # Roster availability during replays varies. Never map a guessed keyboard slot.
    if select_player is not None:
        if not players:
            raise RuntimeError("League did not provide a replay roster. Retry with a compatible replay.")
        choice = select_player(players)
        if type(choice) is not int or not 1 <= choice <= len(players):
            raise RuntimeError("The selected player is not in the replay roster.")
        return record_roster_selection(players[choice - 1], players, report)
    if players:
        print("\nChoose the STUDENT to follow:", flush=True)
        for index, player in enumerate(players, 1):
            print(f" {index}. {player.get('championName', champion_aliases(player)[0])} | "
                  f"{identity(player)} | {player.get('team', '')}", flush=True)
    else:
        print("\nReplay player list is unavailable. Enter the student's champion name", flush=True)
        print("exactly as shown in League (for example, Ahri). Q cancels.", flush=True)
    pending = configured.strip() if isinstance(configured, str) else ""
    while True:
        value = pending or input("Student number or champion name: ").strip()
        pending = ""
        if value.lower() == "q":
            raise RuntimeError("Cancelled before recording.")
        if not value or len(value) > 80 or any(ord(c) < 32 for c in value):
            print("Enter a champion name or a number from the list.")
            continue
        selected = None
        if players:
            if value.isdigit() and 1 <= int(value) <= len(players):
                selected = players[int(value)-1]
            else:
                matches = [p for p in players if value.casefold() in [n.casefold() for n in champion_aliases(p)]]
                if len(matches) == 1:
                    selected = matches[0]
                elif len(matches) > 1:
                    raise RuntimeError("Multiple players have this champion. The Replay API selects by name; "
                                       "this test cannot safely distinguish duplicate champions.")
            if selected is None:
                print("No matching student in the replay list. Choose a listed number or champion.")
                continue
            return record_roster_selection(selected, players, report)
        if value.isdigit():
            print("The roster is unavailable; enter the champion NAME rather than a number.")
            continue
        report["selected_student"] = {"champion": value, "selection_names": [value],
                                       "roster_verified": False, "accepted_readback_names": [value]}
        return [value]


class ReviewCamera:
    def __init__(self, api, folder, settings, report, clock=time.monotonic, sleeper=time.sleep):
        self.api, self.folder, self.settings, self.report = api, folder, settings, report
        self.clock, self.sleep = clock, sleeper
        self.aliases = []
        self.accepted_readback_names = set()
        self.target = None
        self.last_check = -math.inf
        self.last_scoreboard = None
        self.failures = 0
        self.initial = None
        self.waiting_respawn = False
        self.metrics = {"status": "initializing", "events": [], "checks": 0, "repairs": 0,
                        "verification": "API state checks; visual review still required"}
        report["camera_review"] = self.metrics
        self.period = float(settings.get("scoreboard_period_game_seconds", 60))
        self.visible = float(settings.get("scoreboard_visible_game_seconds", 10))
        self.mode = settings.get("scoreboard_mode", "periodic")
        if self.mode not in {"periodic", "always", "off"}:
            raise ValueError("scoreboard_mode must be periodic, always, or off")
        if not (math.isfinite(self.period) and math.isfinite(self.visible)
                and 10 <= self.period <= 600 and 1 <= self.visible <= self.period):
            raise ValueError("Invalid scoreboard period or visible duration")

    def save(self):
        (self.folder / "camera_report.json").write_text(json.dumps(self.metrics, indent=2), encoding="utf-8")

    def event(self, name, **values):
        self.metrics["events"].append({"event": name, **values})
        self.save()

    def scoreboard_at(self, game_time):
        if self.mode == "always":
            return True
        if self.mode == "off":
            return False
        return max(0.0, game_time) % self.period < self.visible

    def prepare(self):
        schema = self.api.call("/swagger/v3/openapi.json")
        (self.folder / "camera_openapi.json").write_text(json.dumps(schema, indent=2), encoding="utf-8")
        endpoint = schema.get("paths", {}).get("/replay/render", {})
        props = schema.get("components", {}).get("schemas", {}).get("Render", {}).get("properties", {})
        required = {"selectionName", "cameraMode", "cameraAttached", "interfaceAll", "interfaceScoreboard"}
        if not {"get", "post"}.issubset(endpoint) or not required.issubset(props):
            raise RuntimeError("This Replay API lacks required camera controls. See camera_openapi.json; no recording started.")
        modes = schema.get("components", {}).get("schemas", {}).get("HudCameraMode", {}).get("enum", [])
        if "focus" not in modes:
            raise RuntimeError("Focus camera mode is unavailable; no recording started.")
        self.initial = self.api.call("/replay/render")
        self.metrics["initial_render"] = self.initial
        self.aliases = choose_target(self.api, self.settings.get("student_champion", ""), self.report,
                                     self.settings.get("select_player"))
        self.metrics["selected_student"] = self.report["selected_student"]
        self.accepted_readback_names = {n.casefold() for n in
                                       self.report["selected_student"]["accepted_readback_names"]}
        self.metrics["scoreboard_schedule"] = {"mode": self.mode, "period_game_seconds": self.period,
                                                "visible_game_seconds": self.visible}
        self.metrics["status"] = "student_selected"
        self.save()

    def desired(self, game_time):
        return {"cameraMode": "focus", "cameraAttached": True, "selectionName": self.target,
                "interfaceAll": True, "interfaceScoreboard": self.scoreboard_at(game_time)}

    def mismatches(self, state, desired):
        mismatches = []
        for key, value in desired.items():
            actual = state.get(key)
            if key == "selectionName":
                if not isinstance(actual, str) or actual.strip().casefold() not in self.accepted_readback_names:
                    mismatches.append(key)
            elif actual != value:
                mismatches.append(key)
        return mismatches

    def before_recording(self, game_time):
        # Full-match seek happens first, because seeking can reset selection.
        errors = []
        for name in self.aliases:
            self.target = name
            # Choose the unit first, then enable focus/attachment. No free-camera offsets.
            self.api.call("/replay/render", {"selectionName": name})
            desired = self.desired(game_time)
            self.api.call("/replay/render", desired)
            for _ in range(5):
                state = self.api.call("/replay/render")
                missing = self.mismatches(state, desired)
                if not missing:
                    self.metrics.update(status="following", target_name=self.target,
                                        returned_selection_name=state.get("selectionName"),
                                        verified_before_recording=state)
                    self.last_scoreboard = desired["interfaceScoreboard"]
                    self.last_check = self.clock()
                    self.event("follow_verified", game_time=game_time, target=self.target,
                               scoreboard_visible=self.last_scoreboard)
                    print(f"Camera target set to {self.target}. Scoreboard: {self.mode}.", flush=True)
                    return
                self.sleep(.2)
            errors.append({"name": name, "mismatches": missing, "render": state})
        self.metrics.update(status="selection_failed", selection_errors=errors)
        self.save()
        raise RuntimeError("League did not confirm champion selection/follow. Nothing recorded. "
                           "Send camera_report.json; do not assume the selected name worked.")

    def on_recording(self, game_time):
        if not math.isfinite(game_time) or game_time < 0:
            return
        now = self.clock()
        desired = self.desired(game_time)
        due_score = desired["interfaceScoreboard"] != self.last_scoreboard
        if not due_score and now - self.last_check < 2:
            return
        self.last_check = now
        try:
            if due_score:
                self.api.call("/replay/render", {"interfaceScoreboard": desired["interfaceScoreboard"]})
            state = self.api.call("/replay/render")
            missing = self.mismatches(state, desired)
            self.metrics["checks"] += 1
            if missing:
                self.api.call("/replay/render", desired)
                state = self.api.call("/replay/render")
                remaining = self.mismatches(state, desired)
                self.metrics["repairs"] += 1
                self.event("camera_or_hud_reapplied", game_time=game_time, fields=missing,
                           remaining_mismatches=remaining)
                if remaining:
                    raise RuntimeError("Camera/HUD state not confirmed: " + ", ".join(remaining))
            if due_score:
                self.last_scoreboard = desired["interfaceScoreboard"]
                self.event("scoreboard", game_time=game_time, visible=self.last_scoreboard)
            self.failures = 0
        except Exception as error:
            self.failures += 1
            self.event("control_error", game_time=game_time, error=str(error), consecutive=self.failures)
            if self.failures >= 3:
                self.metrics["status"] = "stopped_camera_unconfirmed"
                self.save()
                raise RuntimeError("Champion-follow could not be maintained. Stopping recording; "
                                   "partial files kept. See camera_report.json.") from error

    def target_is_dead(self):
        try:
            players = self.api.call("/liveclientdata/playerlist")
            if isinstance(players, dict):
                players = players.get("allPlayers", [])
            matches = [p for p in players if isinstance(p, dict) and
                       self.target.casefold() in [n.casefold() for n in champion_aliases(p)]]
            return len(matches) == 1 and matches[0].get("isDead") is True
        except Exception:
            return False

    def restore(self):
        if self.initial is None:
            return
        fields = {k: self.initial[k] for k in ("cameraMode", "cameraAttached", "selectionName",
                                               "interfaceAll", "interfaceScoreboard") if k in self.initial}
        try:
            self.api.call("/replay/render", fields)
            self.metrics["restored"] = True
        except Exception as error:
            self.metrics["restore_error"] = str(error)
        self.save()
