"""Private R2 transfer and queue control for League replay jobs."""
import hmac
import json
import struct
import os
import re
import uuid
from datetime import datetime, timedelta, timezone

from flask import Blueprint, jsonify, request
from botocore.exceptions import ClientError

import r2_storage as storage

routes = Blueprint("replay_jobs", __name__, url_prefix="/api/replays")
PART = 16 * 1024 * 1024
NAME = re.compile(r"[A-Za-z0-9]+-[0-9]+\.rofl", re.IGNORECASE)


def core():
    return application_module


def body():
    value = request.get_json(silent=True)
    return value if isinstance(value, dict) else {}


def fail(message, status):
    return jsonify(error=message), status


@routes.errorhandler(Exception)
def report_error(error):
    # SDK errors can contain request details. Keep raw storage requests out of logs.
    from werkzeug.exceptions import HTTPException
    if isinstance(error, HTTPException):
        return fail(error.description, error.code)
    core().app.logger.error("Replay request failed (%s)", type(error).__name__)
    return fail("Replay service could not complete this request. Retry if the job is still active.", 503)


def get_job(db, job_id):
    return next(iter(db.table("replay_jobs").select("*").eq("id", str(job_id)).limit(1).execute().data or []), None)


def user_job(job_id):
    app = core()
    db = app.get_supabase()
    user = app.authenticated_user_id(db)
    if not user:
        return db, None, fail("Sign in to access this replay.", 401)
    job = get_job(db, job_id)
    if not job or job["owner_id"] != user:
        return db, None, fail("Replay job not found.", 404)
    return db, job, None


def now():
    return datetime.now(timezone.utc)


def expired(job):
    value = job.get("lease_until")
    return bool(value and datetime.fromisoformat(value.replace("Z", "+00:00")) <= now())


def status(job):
    state = job["status"]
    if expired(job) and state not in ("ready", "failed", "cancelled", "queued"):
        state = "interrupted"
    return {**{k: job.get(k) for k in ("id", "filename", "source_size", "roster", "chosen_player", "progress", "error")},
            "status": state, "chunk_size": PART}


def session_row(db, sid):
    fields = ("id,coach_id,player_id,session_type,status,video_url,gameplay_game,"
              "replay_job_id,recorded_media_owner,student_upload_requested")
    return next(iter(db.table("sessions").select(fields).eq("id", str(sid)).limit(1).execute().data or []), None)


@routes.route("/sessions/<uuid:sid>", methods=["GET", "PATCH", "POST"])
def preparation(sid):
    app = core()
    db = app.get_supabase()
    user = app.authenticated_user_id(db)
    if not user:
        return fail("Sign in to prepare or join the session.", 401)
    session = session_row(db, sid)
    if not session or session["session_type"] not in ("live", "solo_recording"):
        return fail("Session not found.", 404)
    coach = session["coach_id"] == user
    if not coach and session.get("player_id") != user:
        student, problem = app.authenticated_connection_user(db, "player")
        if problem:
            return problem
        if session.get("player_id"):
            return fail("This session already has a student.", 403)
        if session["session_type"] == "live" and session["status"] in ("uploading", "awaiting_coach_accept", "live"):
            if request.method == "POST":
                db.table("sessions").update({"player_id": student}).eq("id", str(sid)).is_("player_id", "null").execute()
                session = session_row(db, sid)
                if session.get("player_id") != student:
                    return fail("This session already has a student.", 403)
        else:
            problem = app.upload_link_problem(str(sid))
            if problem:
                return problem
    if request.method == "PATCH":
        if not coach:
            return fail("Only the coach can change the game.", 403)
        game = body().get("game")
        if game not in ("league", "other"):
            return fail("Choose a game.", 400)
        changed = (db.table("sessions").update({"gameplay_game": game})
                   .eq("id", str(sid)).eq("status", "uploading")
                   .is_("replay_job_id", "null").is_("recorded_media_owner", "null")
                   .is_("video_url", "null").execute().data)
        if not changed:
            return fail("The session already has a media source.", 409)
        session = session_row(db, sid)
    job = get_job(db, session["replay_job_id"]) if session.get("replay_job_id") else None
    owner = job["owner_id"] if job else session.get("recorded_media_owner")
    return jsonify(game=session["gameplay_game"], job=status(job) if job and owner == user else None,
                   preparing=bool(owner and owner != user and not session["video_url"]),
                   ready=bool(session["video_url"]), state=session["status"],
                   coach=coach)


@routes.post("/jobs")
def create():
    app = core()
    db = app.get_supabase()
    owner = app.authenticated_user_id(db)
    if not owner:
        return fail("Sign in to upload a replay.", 401)
    data = body()
    filename = data.get("filename")
    size = data.get("size")
    limit = int(os.environ.get("REPLAY_MAX_UPLOAD_BYTES", str(128 * 1024**2)))
    if not isinstance(filename, str) or len(filename) > 100 or not NAME.fullmatch(filename):
        return fail("Choose a replay with its original League filename, such as NA1-123456.rofl.", 400)
    if type(size) is not int or size < 288 or size > limit:
        return fail(f"Choose a replay between 288 and {limit} bytes.", 400)
    sid = data.get("session_id")
    game_id = None
    coaches = None
    if sid:
        if not isinstance(sid, str) or not app.UUID_PATTERN.fullmatch(sid):
            return fail("Invalid session ID.", 400)
        session = session_row(db, sid)
        if not session or session["gameplay_game"] != "league" or session["session_type"] not in ("live", "solo_recording"):
            return fail("Replay upload is only available for a League session.", 409)
        if session["coach_id"] != owner:
            student, problem = app.authenticated_connection_user(db, "player")
            if problem:
                return problem
            if session.get("player_id") not in (None, student):
                return fail("This session belongs to another student.", 403)
            problem = app.upload_link_problem(sid)
            if problem:
                return problem
            if session["session_type"] == "live" and session.get("player_id") != student:
                return fail("Open the session invitation before uploading.", 403)
            problem = app.confirm_guest_upload_share(sid)
            if problem:
                return problem
        if session.get("replay_job_id"):
            existing = get_job(db, session["replay_job_id"])
            if existing and existing["owner_id"] == owner:
                if existing["filename"] != filename or existing["source_size"] != size:
                    return fail("Resume the existing replay or release its reservation first.", 409)
                return jsonify(status(existing))
            return fail("The session already has a replay.", 409)
    else:
        student, problem = app.authenticated_connection_user(db, "player")
        if problem:
            return problem
        if data.get("game") != "league":
            return fail("Choose League of Legends first.", 400)
        selected = data.get("coach_ids")
        if not isinstance(selected, list) or not 1 <= len(selected) <= 50 or any(
                not isinstance(c, str) or not app.UUID_PATTERN.fullmatch(c) for c in selected):
            return fail("Select connected coaches.", 400)
        coaches = sorted(set(selected))
        for coach in coaches:
            problem = app.gameplay_submission_connection_problem(db, coach, student)
            if problem:
                return problem
        modified = data.get("last_modified")
        if type(modified) is not int or modified < 0:
            return fail("Invalid replay file metadata.", 400)
        game_id = app.gameplay_source_identifier(filename, size, modified)
        previous = (db.table("replay_jobs").select("*").eq("owner_id", owner)
                    .eq("gameplay_id", game_id).neq("status", "cancelled").limit(1).execute().data or [])
        if previous:
            if sorted(previous[0]["coach_ids"]) != coaches:
                return fail("This replay already has a send with a different coach selection.", 409)
            return jsonify(status(previous[0]))
    jid = str(uuid.uuid4())
    key = f"replays/{owner}/{jid}/source.rofl"
    upload = storage.initiate_multipart(key, "application/octet-stream", {"job-id": jid})
    try:
        job = db.table("replay_jobs").insert({
            "id": jid, "owner_id": owner, "session_id": sid, "gameplay_id": game_id,
            "coach_ids": coaches, "filename": filename, "source_size": size,
            "source_key": key, "source_upload": upload,
        }).execute().data[0]
    except Exception:
        storage.cancel_multipart(key, upload)
        return fail("This replay or session already has an upload. Refresh to resume it.", 409)
    return jsonify(status(job)), 201


def object_head(key):
    try:
        return storage.head_object(key)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in ("404", "NoSuchKey", "NotFound"):
            raise
        return None


def cleanup_source_uploads(db):
    """Release abandoned browser uploads without deleting completed replay objects."""
    cutoff = (now() - timedelta(hours=6)).isoformat()
    jobs = (db.table("replay_jobs").select("id,session_id,source_key,source_upload")
            .eq("status", "uploading").lt("created_at", cutoff).limit(100).execute().data or [])
    for job in jobs:
        if object_head(job["source_key"]):
            continue
        try:
            storage.cancel_multipart(job["source_key"], job["source_upload"])
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") not in ("NoSuchUpload", "404", "NotFound"):
                continue
            if object_head(job["source_key"]):
                continue
        changed = (db.table("replay_jobs").update({"status": "cancelled"}).eq("id", job["id"])
                   .eq("status", "uploading").execute().data)
        if changed and job["session_id"]:
            db.table("sessions").update({"replay_job_id": None}).eq("id", job["session_id"]).eq(
                "replay_job_id", job["id"]).execute()


def part_count(size):
    return (size + PART - 1) // PART


def finish(key, upload, size, jid, content_type):
    head = object_head(key)
    if head is None:
        parts = sorted(storage.list_parts(key, upload), key=lambda p: p["PartNumber"])
        if [p["PartNumber"] for p in parts] != list(range(1, part_count(size) + 1)):
            return False
        if any(p["Size"] != min(PART, size - (p["PartNumber"] - 1) * PART) for p in parts):
            return False
        try:
            storage.finish_multipart(key, upload, [{"PartNumber": p["PartNumber"], "ETag": p["ETag"]} for p in parts])
        except ClientError:
            if object_head(key) is None:
                raise
        head = storage.head_object(key)
    return (head.get("ContentLength") == size and head.get("ContentType") == content_type
            and head.get("Metadata", {}).get("job-id") == jid)


def valid_replay_object(key, size):
    """Check known ROFL metadata layouts with bounded R2 range reads."""
    header = storage.read_object_prefix(key, 288)
    if len(header) != 288 or header[:4] != b"RIOT":
        return False
    if header[4:6] == b"\0\0":
        header_size, declared, offset, length = struct.unpack_from("<HIII", header, 262)
        if header_size < 288 or declared != size or offset < header_size:
            return False
    elif header[4:6] == b"\x02\0":
        length = int.from_bytes(storage.read_object_range(key, size - 4, 4), "little")
        offset = size - 4 - length
        if offset < 288:
            return False
    else:
        return False
    if not 2 <= length <= 2 * 1024**2 or offset + length > size:
        return False
    try:
        metadata = json.loads(storage.read_object_range(key, offset, length))
        return (isinstance(metadata, dict) and type(metadata.get("gameLength")) is int
                and metadata["gameLength"] > 0 and isinstance(metadata.get("statsJson"), str))
    except (ValueError, RecursionError):
        return False


@routes.get("/jobs/<uuid:jid>")
def read(jid):
    _, job, problem = user_job(jid)
    return problem or jsonify(status(job))


@routes.get("/gameplay")
def gameplay_jobs():
    app = core()
    db = app.get_supabase()
    user = app.authenticated_user_id(db)
    if not user:
        return fail("Sign in to see your replays.", 401)
    rows = (db.table("replay_jobs").select("*").eq("owner_id", user).is_("session_id", "null")
            .neq("status", "cancelled").neq("status", "ready").order("created_at", desc=True)
            .limit(25).execute().data or [])
    return jsonify([status(job) for job in rows])


@routes.route("/jobs/<uuid:jid>/<action>", methods=["POST"])
def user_action(jid, action):
    db, job, problem = user_job(jid)
    if problem:
        return problem
    state, data = job["status"], body()
    query = db.table("replay_jobs")
    if action == "parts" and state == "uploading":
        if object_head(job["source_key"]):
            return jsonify(parts=[], object_ready=True)
        parts = storage.list_parts(job["source_key"], job["source_upload"])
        return jsonify(parts=[{"number": p["PartNumber"], "size": p["Size"]} for p in parts])
    if action == "sign" and state == "uploading":
        number = data.get("part")
        if type(number) is not int or not 1 <= number <= part_count(job["source_size"]):
            return fail("Invalid replay upload part.", 400)
        return jsonify(url=storage.sign_part(job["source_key"], job["source_upload"], number))
    if action == "complete":
        if state != "uploading":
            return jsonify(status(job))
        key = job["source_key"]
        if not finish(key, job["source_upload"], job["source_size"], str(jid), "application/octet-stream"):
            return fail("The replay upload is incomplete.", 409)
        if not valid_replay_object(key, job["source_size"]):
            query.update({"status": "failed", "error": "The replay container is invalid or uses an unsupported format."}).eq("id", str(jid)).execute()
            return fail("This file does not have a League replay header.", 400)
        query.update({"status": "queued"}).eq("id", str(jid)).eq("status", "uploading").execute()
        return jsonify(status(get_job(db, jid)))
    if action == "choose" and state in ("awaiting_player_selection", "choose_player") and not expired(job):
        player = data.get("player")
        if type(player) is not int or player not in [p["id"] for p in job["roster"] or []]:
            return fail("Choose a player from this replay.", 400)
        updated = (query.update({"chosen_player": player})
                   .eq("id", str(jid)).eq("lease", job["lease"]).eq("status", state)
                   .execute().data)
        if not updated:
            return fail("The replay state changed. Refresh and choose again if selection is still needed.", 409)
        return jsonify(ok=True)
    if action == "choose" and job.get("chosen_player") == body().get("player"):
        player = body().get("player")
        if type(player) is int and player in [p["id"] for p in job.get("roster") or []]:
            return jsonify(ok=True)
    if action == "retry" and (state in ("failed", "interrupted") or expired(job)):
        if not object_head(job["source_key"]) or not valid_replay_object(job["source_key"], job["source_size"]):
            return fail("Release this replay and select a valid file.", 409)
        retry = query.update({"status": "queued", "lease": None, "lease_until": None, "roster": None,
                              "chosen_player": None, "error": None, "progress": {}}).eq("id", str(jid)).eq("status", state)
        if state not in ("failed", "interrupted"):
            retry = retry.lte("lease_until", now().isoformat())
        if not retry.execute().data:
            return fail("The recording worker reconnected. Refresh to see the current job.", 409)
        return jsonify(ok=True)
    if action == "cancel" and state in ("uploading", "queued", "failed", "interrupted", "cancelled"):
        if state != "cancelled":
            updated = query.update({"status": "cancelled"}).eq("id", str(jid)).eq("status", state).execute().data
            if not updated:
                return fail("The replay changed state. Refresh before cancelling.", 409)
            if state == "uploading" and not object_head(job["source_key"]):
                try:
                    storage.cancel_multipart(job["source_key"], job["source_upload"])
                except ClientError as exc:
                    if exc.response.get("Error", {}).get("Code") != "NoSuchUpload":
                        raise
        if job["session_id"]:
            db.table("sessions").update({"replay_job_id": None}).eq("id", job["session_id"]).eq("replay_job_id", str(jid)).execute()
        return jsonify(ok=True)
    return fail("This action is unavailable for the current replay state.", 409)


@routes.post("/worker/<action>")
def worker_action(action):
    secret = os.environ.get("REPLAY_WORKER_TOKEN", "")
    presented = request.headers.get("Authorization", "")
    if len(secret) < 32 or not hmac.compare_digest(presented.encode(), ("Bearer " + secret).encode()):
        return fail("Worker authentication required.", 401)
    db = core().get_supabase()
    if action == "claim":
        jobs = db.rpc("claim_replay_job", {}).execute().data or []
        if not jobs:
            return jsonify(job=None)
        j = jobs[0]
        return jsonify(job={k: j[k] for k in ("id", "lease", "filename", "source_size")})
    data = body()
    jid = data.get("id")
    lease = data.get("lease")
    if not all(isinstance(v, str) and core().UUID_PATTERN.fullmatch(v) for v in (jid, lease)):
        return fail("Invalid job lease.", 400)
    job = get_job(db, jid)
    if not job or job["lease"] != lease or (job["status"] != "ready" and expired(job)):
        return fail("The worker lease is no longer active.", 409)
    state = job["status"]
    if state == "ready" and action == "complete":
        return jsonify(ok=True)
    if state in ("ready", "cancelled", "interrupted", "failed"):
        return fail("This replay job is no longer active.", 409)

    def update(values):
        return (db.table("replay_jobs").update(values).eq("id", jid).eq("lease", lease)
                .eq("status", state).gt("lease_until", now().isoformat()).execute().data)

    key = f"replays/{job['owner_id']}/{jid}/video.mp4"
    if action == "heartbeat":
        if not update({"lease_until": (now() + timedelta(seconds=90)).isoformat()}):
            return fail("The worker lease changed.", 409)
        return jsonify(chosen_player=get_job(db, jid)["chosen_player"])
    if action == "download":
        return jsonify(url=storage.signed_get_url(job["source_key"]))
    if action == "progress":
        target = data.get("status")
        if target not in ("busy", "opening", "awaiting_player_selection", "choose_player",
                          "camera", "recording", "finalizing", "video_upload", "failed"):
            return fail("Invalid worker status.", 400)
        values = {"status": target, "progress": data.get("progress") or {}}
        if target in ("awaiting_player_selection", "choose_player"):
            values.update(roster=data.get("roster"), chosen_player=None)
        if target == "failed":
            values["error"] = str(data.get("error") or "Replay conversion failed.")[:500]
        if not update(values):
            return fail("The worker lease changed.", 409)
        return jsonify(ok=True)
    if action == "video-init" and state == "video_upload":
        size = data.get("size")
        if type(size) is not int or not 1 <= size <= core().r2_max_upload_bytes():
            return fail("The exported video exceeds the configured upload limit or is empty.", 413)
        if not job["video_upload"]:
            upload = storage.initiate_multipart(key, "video/mp4", {"job-id": jid})
            if not update({"video_upload": upload, "video_size": size}):
                storage.cancel_multipart(key, upload)
                return fail("The worker lease changed.", 409)
            job = get_job(db, jid)
        if job["video_size"] != size:
            return fail("The recovery video differs from the original export.", 409)
        head = object_head(key)
        parts = [] if head else storage.list_parts(key, job["video_upload"])
        return jsonify(chunk_size=PART, object_ready=bool(head), parts=[p["PartNumber"] for p in parts])
    if action == "video-sign" and state == "video_upload" and job["video_upload"]:
        number = data.get("part")
        if type(number) is not int or not 1 <= number <= part_count(job["video_size"]):
            return fail("Invalid video part.", 400)
        return jsonify(url=storage.sign_part(key, job["video_upload"], number))
    if action == "complete" and state == "video_upload" and job["video_upload"]:
        if (not finish(key, job["video_upload"], job["video_size"], jid, "video/mp4")
                or storage.read_object_prefix(key, 12)[4:8] != b"ftyp"):
            return fail("The completed export failed MP4 verification.", 409)
        result = db.rpc("finalize_replay_job", {"p_id": jid, "p_lease": lease,
                        "p_bucket": storage.bucket_name(), "p_key": key}).execute().data
        if not result:
            return fail("The worker lease changed or the session no longer accepts the replay.", 409)
        return jsonify(ok=True)
    return fail("This worker action is unavailable.", 409)
