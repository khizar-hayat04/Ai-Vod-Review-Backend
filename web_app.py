import hashlib
import hmac
import json
import math
import os
import re
import secrets
import tempfile
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import quote, unquote, urlencode, urlsplit

import requests
from flask import Flask, abort, jsonify, request
from flask_cors import CORS
from supabase import Client, create_client
from werkzeug.datastructures import FileStorage
from werkzeug.utils import secure_filename

import r2_storage

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / '.env'
if load_dotenv:
    load_dotenv(ENV_PATH)

app = Flask(__name__)


def configured_cors_origins() -> List[str]:
    configured = os.environ.get('CORS_ALLOWED_ORIGINS')
    if configured is None:
        return ['http://localhost:4200']
    return [origin.strip().rstrip('/') for origin in configured.split(',') if origin.strip()]


CORS(app, resources={r'/api/*': {'origins': configured_cors_origins()}})


@app.get('/api/health')
def health():
    return jsonify({'status': 'ok'}), 200

SESSION_ID_PATTERN = re.compile(
    r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$'
)
UUID_PATTERN = re.compile(
    r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
)
CONNECTED_SESSION_TYPES = {
    'live': 'live',
    'recorded': 'solo_recording',
    'stream_review': 'stream_review',
}
CONNECTED_SESSION_TITLES = {
    'live': 'Live session',
    'recorded': 'Recorded session',
    'stream_review': 'Stream Review',
}

DAILY_API_KEY = os.environ.get('DAILY_API_KEY')
DAILY_API_BASE = 'https://api.daily.co/v1'
# Room lifetime for a live review session.
VOICE_ROOM_TTL_SEC = 6 * 60 * 60

# Valorant stats come from the HenrikDev API. tracker.gg is not an option here:
# their public developer API only covers Apex, CS:GO, Division 2 and Splitgate,
# and they explicitly disallow use of the internal endpoints behind their
# Valorant site.
HENRIK_API_KEY = os.environ.get('HENRIK_API_KEY')
HENRIK_API_BASE = 'https://api.henrikdev.xyz/valorant'
VALORANT_CACHE_TTL_SEC = 60 * 60
# Aggregate K/D, win rate and agent form over this many competitive matches...
VALORANT_MATCH_SAMPLE = 20
# ...but only list this many of them in the coach's panel.
VALORANT_RECENT_MATCHES = 10

SUPABASE_URL = os.environ.get('SUPABASE_URL', '').rstrip('/')
SUPABASE_SERVICE_ROLE_KEY = os.environ.get('SUPABASE_SERVICE_ROLE_KEY', '')

GAMEPLAY_VIDEOS_BUCKET = 'gameplay-videos'
EXPLANATION_AUDIO_BUCKET = 'explanation-audio'

# Chunked / resumable gameplay uploads.
# Parts + meta live in Supabase Storage (same gameplay bucket under a prefix)
# so Vercel serverless instances can complete uploads across requests.
CHUNK_UPLOAD_PREFIX = '_chunk_uploads'
CHUNK_SIZE_DEFAULT = 2 * 1024 * 1024  # 2 MiB
CHUNK_UPLOAD_TTL_SEC = 6 * 60 * 60
MAX_PENDING_SOLO_UPLOADS = 3
EXPIRY_HOURS = 48
WARN_HOURS = 6

_supabase_client: Optional[Client] = None


def is_saved_for_later_solo_session(row: Dict[str, Any], now: datetime) -> bool:
    state = row.get('review_state') or {}
    if (
        state.get('pauseUsed') is not True
        or state.get('sessionPaused') is not True
        or not state.get('continueLaterSavedAt')
        or not str(row.get('narration_video_url') or '').strip()
        or state.get('continuedTo')
        or state.get('continuedFrom')
        or state.get('partNumber') == 2
        or state.get('endedAt')
    ):
        return False
    return pause_deadline_is_future(state, now)


def pause_deadline_is_future(state: Dict[str, Any], now: datetime) -> bool:
    deadline = state.get('pauseExpiresAt')
    if not deadline:
        return False
    try:
        expires_at = datetime.fromisoformat(str(deadline).replace('Z', '+00:00'))
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return False
    return expires_at > now


def count_pending_solo_sessions(
    client: Client,
    coach_id: str,
    *,
    exclude_session_id: Optional[str] = None,
) -> int:
    rows = (
        client.table('sessions')
        .select(
            'id, status, video_url, narration_video_url, video_uploaded_at, player_id, '
            'student_upload_requested, link_shared_at, review_state'
        )
        .eq('coach_id', coach_id)
        .eq('session_type', 'solo_recording')
        .in_('status', ['uploading', 'live'])
        .execute()
        .data
        or []
    )
    now = datetime.now(timezone.utc)
    pending_session_ids = set()
    for row in rows:
        session_id = row.get('id')
        if not session_id or session_id == exclude_session_id:
            continue
        state = row.get('review_state') or {}
        if state.get('sessionPaused') is True:
            if (
                row.get('status') == 'live'
                and not state.get('endedAt')
                and not state.get('continuedTo')
                and not state.get('continuedFrom')
                and state.get('partNumber') != 2
                and pause_deadline_is_future(state, now)
                and (
                    is_saved_for_later_solo_session(row, now)
                    or not state.get('continueLaterSavedAt')
                )
            ):
                pending_session_ids.add(session_id)
            continue

        if state.get('startedAt') or state.get('endedAt'):
            continue

        if row.get('student_upload_requested') is True:
            if (
                row.get('status') == 'uploading'
                and row.get('link_shared_at')
                and not str(row.get('video_url') or '').strip()
                and row.get('video_uploaded_at') is None
                and row.get('player_id') is None
            ):
                pending_session_ids.add(session_id)
            elif (
                row.get('status') == 'live'
                and str(row.get('video_url') or '').strip()
                and row.get('player_id') is not None
            ):
                pending_session_ids.add(session_id)

    return len(pending_session_ids)


def pending_solo_cap_message() -> str:
    return (
        f'You can have up to {MAX_PENDING_SOLO_UPLOADS} pending solo sessions at a time. '
        'Start, cancel, or finish one to create another.'
    )


def pending_solo_cap_error():
    return jsonify({'error': pending_solo_cap_message()}), 409


def solo_session_is_unready_share(row: Dict[str, Any]) -> bool:
    state = row.get('review_state') or {}
    return (
        row.get('session_type') == 'solo_recording'
        and row.get('student_upload_requested') is True
        and row.get('status') == 'uploading'
        and not str(row.get('video_url') or '').strip()
        and row.get('video_uploaded_at') is None
        and row.get('player_id') is None
        and not state.get('startedAt')
        and not state.get('endedAt')
    )


def confirm_solo_session_share(
    client: Client,
    session_id: str,
    coach_id: str,
    *,
    cap_error: str,
):
    rows = (
        client.table('sessions')
        .select(
            'id, coach_id, session_type, status, video_url, video_uploaded_at, player_id, '
            'student_upload_requested, link_shared_at, review_state'
        )
        .eq('id', session_id)
        .eq('coach_id', coach_id)
        .limit(1)
        .execute()
        .data
        or []
    )
    if not rows:
        return jsonify({'error': 'Session not found or not owned by this coach.'}), 404
    row = rows[0]
    if (
        row.get('link_shared_at')
        and row.get('session_type') == 'solo_recording'
        and row.get('student_upload_requested') is True
    ):
        return None
    if not solo_session_is_unready_share(row):
        return jsonify({'error': "This session can't be shared."}), 409

    confirmed_at = datetime.now(timezone.utc).isoformat()
    updated = (
        client.table('sessions')
        .update({'link_shared_at': confirmed_at})
        .eq('id', session_id)
        .eq('coach_id', coach_id)
        .eq('session_type', 'solo_recording')
        .eq('status', 'uploading')
        .eq('student_upload_requested', True)
        .is_('link_shared_at', 'null')
        .is_('video_url', 'null')
        .is_('video_uploaded_at', 'null')
        .is_('player_id', 'null')
        .filter('review_state->>startedAt', 'is', 'null')
        .filter('review_state->>endedAt', 'is', 'null')
        .select('id')
        .execute()
    )
    if not updated.data:
        latest = (
            client.table('sessions')
            .select(
                'id, session_type, status, video_url, video_uploaded_at, player_id, '
                'student_upload_requested, link_shared_at, review_state'
            )
            .eq('id', session_id)
            .eq('coach_id', coach_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        if latest and solo_session_is_unready_share(latest[0]) and latest[0].get('link_shared_at'):
            return None
        return jsonify({'error': "This session can't be shared."}), 409

    try:
        over_cap = count_pending_solo_sessions(client, coach_id) > MAX_PENDING_SOLO_UPLOADS
    except Exception:
        try:
            (
                client.table('sessions')
                .update({'link_shared_at': None})
                .eq('id', session_id)
                .eq('coach_id', coach_id)
                .eq('link_shared_at', confirmed_at)
                .execute()
            )
        except Exception:
            app.logger.exception(
                'Failed to roll back share confirmation after count failure for session=%s',
                session_id,
            )
        raise
    if over_cap:
        (
            client.table('sessions')
            .update({'link_shared_at': None})
            .eq('id', session_id)
            .eq('coach_id', coach_id)
            .eq('link_shared_at', confirmed_at)
            .execute()
        )
        return jsonify({'error': cap_error}), 409
    return None


VIDEO_CONTENT_TYPES = {
    '.mp4': 'video/mp4',
    '.webm': 'video/webm',
    '.mov': 'video/quicktime',
    '.mkv': 'video/x-matroska',
    '.avi': 'video/x-msvideo',
}

AUDIO_CONTENT_TYPES = {
    '.webm': 'audio/webm',
    '.ogg': 'audio/ogg',
    '.mp3': 'audio/mpeg',
    '.m4a': 'audio/mp4',
    '.mp4': 'audio/mp4',
    '.wav': 'audio/wav',
    '.aac': 'audio/aac',
}


def get_supabase() -> Client:
    """Server-side Supabase client (service role). Never expose this key to the FE."""
    global _supabase_client
    if _supabase_client is not None:
        return _supabase_client

    # Re-read on each cold miss so Vercel dashboard env vars always win over
    # any empty module-level snapshot from import time.
    supabase_url = (os.environ.get('SUPABASE_URL') or SUPABASE_URL or '').rstrip('/')
    service_role = os.environ.get('SUPABASE_SERVICE_ROLE_KEY') or SUPABASE_SERVICE_ROLE_KEY or ''

    if not supabase_url or not service_role:
        raise RuntimeError(
            'SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be configured on the server '
            '(Vercel Project → Settings → Environment Variables). '
            'Use the service_role key, not the anon key.'
        )

    _supabase_client = create_client(supabase_url, service_role)
    return _supabase_client


def validate_session_id(session_id: str) -> None:
    if not SESSION_ID_PATTERN.fullmatch(session_id):
        abort(400, description='Invalid session id')


def authenticated_user_id(client: Client) -> Optional[str]:
    authorization = request.headers.get('Authorization', '')
    scheme, _, token = authorization.partition(' ')
    if scheme.lower() != 'bearer' or not token.strip():
        return None
    try:
        user = client.auth.get_user(jwt=token.strip()).user
    except Exception:  # noqa: BLE001
        app.logger.warning('Supabase access-token validation failed', exc_info=True)
        return None
    return str(getattr(user, 'id', '') or '') or None


R2_UPLOAD_PART_SIZE = 16 * 1024 * 1024
R2_MAX_UPLOAD_BYTES_DEFAULT = 2 * 1024 * 1024 * 1024
R2_VIDEO_REFERENCE_PREFIX = 'r2://'


def r2_max_upload_bytes() -> int:
    try:
        value = int(os.environ.get('R2_MAX_UPLOAD_BYTES', R2_MAX_UPLOAD_BYTES_DEFAULT))
    except (TypeError, ValueError):
        raise RuntimeError('R2_MAX_UPLOAD_BYTES must be an integer')
    if value <= 0:
        raise RuntimeError('R2_MAX_UPLOAD_BYTES must be greater than zero')
    return value


def cleanup_abandoned_r2_multipart_uploads(client: Client) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
    rows = (
        client.table('r2_video_uploads')
        .select('id, object_key, r2_upload_id')
        .eq('status', 'uploading')
        .lt('created_at', cutoff)
        .execute()
        .data
        or []
    )
    aborted = 0
    for row in rows:
        try:
            r2_storage.head_object(row['object_key'])
            continue
        except Exception as exc:
            code = str(getattr(exc, 'response', {}).get('Error', {}).get('Code', ''))
            if code not in ('404', 'NoSuchKey', 'NotFound'):
                app.logger.exception('Could not inspect stale R2 upload id=%s', row['id'])
                continue
        try:
            r2_storage.cancel_multipart(row['object_key'], row['r2_upload_id'])
        except Exception as exc:
            code = str(getattr(exc, 'response', {}).get('Error', {}).get('Code', ''))
            if code not in ('NoSuchUpload', '404', 'NotFound'):
                app.logger.exception('Could not abort stale R2 upload id=%s', row['id'])
                continue
        client.table('r2_video_uploads').update({'status': 'aborted'}).eq(
            'id', row['id']
        ).eq('status', 'uploading').execute()
        aborted += 1
    gameplay_rows = (
        client.table('gameplay_r2_uploads')
        .select('id, object_key, r2_upload_id')
        .eq('status', 'uploading')
        .lt('created_at', cutoff)
        .execute()
        .data
        or []
    )
    for row in gameplay_rows:
        try:
            r2_storage.head_object(row['object_key'])
            continue
        except Exception as exc:
            code = str(getattr(exc, 'response', {}).get('Error', {}).get('Code', ''))
            if code not in ('404', 'NoSuchKey', 'NotFound'):
                app.logger.exception('Could not inspect stale gameplay upload id=%s', row['id'])
                continue
        try:
            r2_storage.cancel_multipart(row['object_key'], row['r2_upload_id'])
        except Exception as exc:
            code = str(getattr(exc, 'response', {}).get('Error', {}).get('Code', ''))
            if code not in ('NoSuchUpload', '404', 'NotFound'):
                app.logger.exception('Could not abort stale gameplay upload id=%s', row['id'])
                continue
        client.table('gameplay_r2_uploads').update({'status': 'aborted'}).eq(
            'id', row['id']
        ).eq('status', 'uploading').execute()
        aborted += 1
    return aborted


def r2_session_context(session_id: str, *, allow_session_participants: bool = False):
    try:
        client = get_supabase()
    except RuntimeError:
        app.logger.exception('R2 video service is unavailable')
        return None, None, None, (jsonify({'error': 'Video storage is unavailable.'}), 503)

    user_id = authenticated_user_id(client)
    if not user_id:
        return None, None, None, (jsonify({'error': 'Authentication required'}), 401)

    try:
        rows = (
            client.table('sessions')
            .select(
                'id, coach_id, player_id, session_type, status, video_url, '
                'student_upload_requested, link_shared_at, hidden_from_coach, hidden_from_player'
            )
            .eq('id', session_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        profiles = (
            client.table('profiles')
            .select('role')
            .eq('id', user_id)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception:  # noqa: BLE001
        app.logger.exception('Could not verify R2 session access')
        return None, None, None, (jsonify({'error': 'Could not verify session access.'}), 503)
    if not rows:
        return None, None, None, (jsonify({'error': 'Session not found.'}), 404)
    session = rows[0]
    role = profiles[0].get('role') if profiles else None
    is_coach = role == 'coach' and session.get('coach_id') == user_id
    is_player = role == 'player' and session.get('player_id') == user_id
    if allow_session_participants and role == 'player' and not is_player:
        try:
            participants = (
                client.table('session_participants')
                .select('player_id')
                .eq('session_id', session_id)
                .eq('player_id', user_id)
                .limit(1)
                .execute()
                .data
                or []
            )
            is_player = bool(participants)
        except Exception:  # noqa: BLE001
            app.logger.exception('Could not verify R2 session participant access')
            return None, None, None, (jsonify({'error': 'Could not verify session access.'}), 503)
    is_shared_solo_upload = (
        role == 'player'
        and session.get('session_type') == 'solo_recording'
        and session.get('student_upload_requested') is True
        and session.get('status') == 'uploading'
        and not session.get('video_url')
        and session.get('player_id') in (None, user_id)
    )
    if not (is_coach or is_player or is_shared_solo_upload):
        return None, None, None, (jsonify({'error': 'You do not have access to this session.'}), 403)
    return client, user_id, session, None


def r2_live_watch_confirmation_pending(session: Dict[str, Any], user_id: str) -> bool:
    return (
        session.get('session_type') == 'live_watch'
        and session.get('status') == 'reviewing'
        and session.get('coach_id') == user_id
        and not session.get('video_url')
    )


def valid_r2_video_header(filename: str, header: bytes) -> bool:
    extension = Path(filename).suffix.lower()
    if extension in ('.mp4', '.mov'):
        return len(header) >= 8 and header[4:8] == b'ftyp'
    if extension in ('.webm', '.mkv'):
        return header.startswith(b'\x1aE\xdf\xa3')
    if extension == '.avi':
        return len(header) >= 12 and header[:4] == b'RIFF' and header[8:12] == b'AVI '
    return False


def r2_owned_upload(client: Client, session_id: str, user_id: str, upload_id: str):
    if not UUID_PATTERN.fullmatch(upload_id):
        return None, (jsonify({'error': 'Invalid upload id.'}), 400)
    try:
        rows = (
            client.table('r2_video_uploads')
            .select('*')
            .eq('id', upload_id)
            .eq('session_id', session_id)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception:  # noqa: BLE001
        app.logger.exception('Could not look up R2 upload session=%s', session_id)
        return None, (jsonify({'error': 'Could not verify this upload.'}), 503)
    if not rows:
        return None, (jsonify({'error': 'Upload session not found.'}), 404)
    upload = rows[0]
    if upload.get('owner_id') != user_id:
        return None, (jsonify({'error': 'This upload does not belong to your account.'}), 403)
    return upload, None


def r2_upload_parts(upload: Dict[str, Any]) -> List[Dict[str, Any]]:
    return r2_storage.list_parts(upload['object_key'], upload['r2_upload_id'])


def r2_complete_error(exc: Exception, session_id: str):
    app.logger.exception('R2 multipart completion failed for session=%s', session_id)
    return jsonify({'error': 'Could not verify or complete the R2 upload.'}), 502


def gameplay_r2_upload(client: Client, upload_ref: str, user_id: str):
    rows = (client.table('gameplay_r2_uploads').select('*')
            .eq('id', upload_ref).limit(1).execute().data or [])
    if not rows:
        return None, (jsonify({'error': 'Upload session not found.'}), 404)
    upload = rows[0]
    if upload.get('owner_id') != user_id:
        return None, (jsonify({'error': 'This upload does not belong to your account.'}), 403)
    return upload, None


def valid_gameplay_metadata(body: Dict[str, Any], student_id: str):
    gameplay_id = str(body.get('gameplay_id') or '').strip().lower()
    source_path = str(body.get('source_path') or '')
    if not re.fullmatch(r'[0-9a-f]{64}', gameplay_id):
        return None, (jsonify({'error': 'Invalid gameplay identifier'}), 400)
    try:
        file_size = int(body.get('size') or 0)
        last_modified = int(body.get('last_modified'))
        if not hmac.compare_digest(gameplay_id, gameplay_source_identifier(source_path, file_size, last_modified)):
            return None, (jsonify({'error': 'Gameplay identifier does not match the file metadata'}), 400)
        maximum = r2_max_upload_bytes()
    except (TypeError, ValueError) as exc:
        return None, (jsonify({'error': str(exc) or 'Invalid file metadata'}), 400)
    except RuntimeError:
        return None, (jsonify({'error': 'Video storage upload limits are misconfigured.'}), 503)
    if file_size <= 0:
        return None, (jsonify({'error': 'File size must be greater than zero.'}), 400)
    if file_size > maximum:
        return None, (jsonify({'error': f'File exceeds the {maximum}-byte upload limit.'}), 413)
    filename = str(body.get('filename') or '').replace('\\', '/').rsplit('/', 1)[-1].strip()
    content_type = VIDEO_CONTENT_TYPES.get(Path(filename).suffix.lower())
    if (not filename or len(filename) > 255 or any(ord(c) < 32 for c in filename)
            or not content_type):
        return None, (jsonify({'error': 'Choose a supported video file.'}), 400)
    raw_coaches = body.get('coach_ids')
    if raw_coaches is None and body.get('coach_id'):
        raw_coaches = [body['coach_id']]
    if not isinstance(raw_coaches, list) or not raw_coaches:
        return None, (jsonify({'error': 'Choose at least one connected coach.'}), 400)
    coach_ids = list(dict.fromkeys(str(value).strip() for value in raw_coaches))
    if any(not UUID_PATTERN.fullmatch(value) for value in coach_ids):
        return None, (jsonify({'error': 'Invalid coach selection.'}), 400)
    duration = body.get('duration_seconds')
    try:
        duration = None if duration is None else float(duration)
    except (TypeError, ValueError):
        return None, (jsonify({'error': 'Invalid video duration.'}), 400)
    if duration is not None and (not math.isfinite(duration) or duration < 0):
        return None, (jsonify({'error': 'Invalid video duration.'}), 400)
    return {'gameplay_id': gameplay_id, 'file_size': file_size, 'filename': filename,
            'content_type': content_type, 'coach_ids': coach_ids,
            'duration_seconds': duration or None}, None


@app.post('/api/gameplay-r2-uploads/<upload_ref>/upload/init')
def init_gameplay_r2_upload(upload_ref: str):
    if not re.fullmatch(r'[0-9a-f]{32}', upload_ref):
        return jsonify({'error': 'Invalid upload reference'}), 400
    client, student_id, problem = gameplay_submission_student_context()
    if problem:
        return problem
    body = request.get_json(silent=True) or {}
    metadata, problem = valid_gameplay_metadata(body, student_id)
    if problem:
        return problem
    for coach_id in metadata['coach_ids']:
        problem = gameplay_submission_connection_problem(client, coach_id, student_id)
        if problem:
            return problem
    try:
        existing_uploads = (client.table('gameplay_r2_uploads').select('*')
                            .eq('id', upload_ref).limit(1).execute().data or [])
        if existing_uploads:
            upload = existing_uploads[0]
            if upload.get('owner_id') != student_id:
                return jsonify({'error': 'This upload does not belong to your account.'}), 403
            same_request = (
                upload.get('original_filename') == metadata['filename']
                and int(upload.get('file_size') or 0) == metadata['file_size']
                and upload.get('gameplay_id') == metadata['gameplay_id']
                and list(upload.get('coach_ids') or []) == metadata['coach_ids']
            )
            if not same_request:
                return jsonify({'error': 'This upload reference belongs to a different gameplay send.'}), 409
            if upload.get('status') in ('uploading', 'object_ready', 'finalizing', 'finalized'):
                return jsonify({'upload_id': upload_ref, 'chunk_size': R2_UPLOAD_PART_SIZE,
                                'total_chunks': math.ceil(metadata['file_size'] / R2_UPLOAD_PART_SIZE)}), 200
            return jsonify({'error': 'This upload reference is no longer active.'}), 409
        for coach_id in metadata['coach_ids']:
            existing = (client.table('gameplay_submissions').select('id')
                        .eq('student_id', student_id).eq('coach_id', coach_id)
                        .eq('gameplay_id', metadata['gameplay_id']).limit(1).execute().data or [])
            if existing:
                return jsonify({'error': 'This gameplay has already been sent to a selected coach.'}), 409
        object_key = f"owners/{student_id}/gameplay/{upload_ref}{Path(metadata['filename']).suffix.lower()}"
        r2_upload_id = r2_storage.initiate_multipart(object_key, metadata['content_type'], {
            'owner-id': student_id, 'upload-id': upload_ref,
            'original-filename': quote(metadata['filename'], safe=''),
        })
        try:
            client.table('gameplay_r2_uploads').insert({
                'id': upload_ref, 'owner_id': student_id, 'bucket_name': r2_storage.bucket_name(),
                'object_key': object_key, 'r2_upload_id': r2_upload_id,
                'original_filename': metadata['filename'], 'file_size': metadata['file_size'],
                'content_type': metadata['content_type'], 'gameplay_id': metadata['gameplay_id'],
                'coach_ids': metadata['coach_ids'], 'duration_seconds': metadata['duration_seconds'],
                'status': 'uploading',
            }).execute()
        except Exception:
            r2_storage.cancel_multipart(object_key, r2_upload_id)
            raise
    except Exception:
        app.logger.exception('Could not initialize gameplay R2 upload')
        return jsonify({'error': 'Could not start the R2 upload.'}), 503
    return jsonify({'upload_id': upload_ref, 'chunk_size': R2_UPLOAD_PART_SIZE,
                    'total_chunks': math.ceil(metadata['file_size'] / R2_UPLOAD_PART_SIZE)}), 201


@app.post('/api/gameplay-r2-uploads/<upload_ref>/upload/sign-part')
def sign_gameplay_r2_upload_part(upload_ref: str):
    if not re.fullmatch(r'[0-9a-f]{32}', upload_ref):
        return jsonify({'error': 'Invalid upload reference'}), 400
    client, student_id, problem = gameplay_submission_student_context()
    if problem: return problem
    upload, problem = gameplay_r2_upload(client, upload_ref, student_id)
    if problem: return problem
    body = request.get_json(silent=True) or {}
    try: part_number = int(body.get('part_number') or 0)
    except (TypeError, ValueError): return jsonify({'error': 'Invalid part number.'}), 400
    total = math.ceil(int(upload['file_size']) / R2_UPLOAD_PART_SIZE)
    if upload.get('status') != 'uploading' or not 1 <= part_number <= total:
        return jsonify({'error': 'Invalid or inactive upload part.'}), 400
    try: url = r2_storage.sign_part(upload['object_key'], upload['r2_upload_id'], part_number)
    except Exception:
        app.logger.exception('Could not sign gameplay R2 part')
        return jsonify({'error': 'Could not authorize this upload part.'}), 503
    return jsonify({'url': url, 'part_number': part_number}), 200


@app.get('/api/gameplay-r2-uploads/<upload_ref>/upload/<upload_id>/parts')
def list_gameplay_r2_upload_parts(upload_ref: str, upload_id: str):
    if not re.fullmatch(r'[0-9a-f]{32}', upload_ref) or upload_id != upload_ref:
        return jsonify({'error': 'Invalid upload reference'}), 400
    client, student_id, problem = gameplay_submission_student_context()
    if problem: return problem
    upload, problem = gameplay_r2_upload(client, upload_ref, student_id)
    if problem: return problem
    if upload.get('status') in ('object_ready', 'finalizing'):
        return jsonify({'parts': [], 'object_ready': True}), 200
    if upload.get('status') == 'finalized':
        return jsonify({'parts': [], 'object_ready': True}), 200
    if upload.get('status') != 'uploading': return jsonify({'parts': []}), 200
    try: parts = r2_storage.list_parts(upload['object_key'], upload['r2_upload_id'])
    except Exception:
        app.logger.exception('Could not list gameplay R2 parts')
        return jsonify({'error': 'Could not list uploaded parts.'}), 503
    return jsonify({'parts': [{'part_number': int(p['PartNumber']), 'etag': str(p['ETag']),
                               'size': int(p['Size'])} for p in parts]}), 200


@app.post('/api/gameplay-r2-uploads/<upload_ref>/upload/complete')
def complete_gameplay_r2_upload(upload_ref: str):
    if not re.fullmatch(r'[0-9a-f]{32}', upload_ref):
        return jsonify({'error': 'Invalid upload reference'}), 400
    client, student_id, problem = gameplay_submission_student_context()
    if problem: return problem
    upload, problem = gameplay_r2_upload(client, upload_ref, student_id)
    if problem: return problem
    for coach_id in upload.get('coach_ids') or []:
        problem = gameplay_submission_connection_problem(client, coach_id, student_id)
        if problem: return problem
    try:
        if upload.get('status') == 'uploading':
            object_exists = False
            try:
                r2_storage.head_object(upload['object_key'])
                object_exists = True
            except Exception as exc:
                code = str(getattr(exc, 'response', {}).get('Error', {}).get('Code', ''))
                if code not in ('404', 'NoSuchKey', 'NotFound'):
                    raise
            if not object_exists:
                parts = sorted(r2_storage.list_parts(upload['object_key'], upload['r2_upload_id']),
                               key=lambda p: int(p['PartNumber']))
                expected = math.ceil(int(upload['file_size']) / R2_UPLOAD_PART_SIZE)
                if (len(parts) != expected or [int(p['PartNumber']) for p in parts] != list(range(1, expected + 1))
                        or sum(int(p['Size']) for p in parts) != int(upload['file_size'])):
                    return jsonify({'error': 'Uploaded part sizes do not match the declared file size.'}), 400
                try:
                    r2_storage.finish_multipart(upload['object_key'], upload['r2_upload_id'],
                        [{'PartNumber': int(p['PartNumber']), 'ETag': str(p['ETag'])} for p in parts])
                except Exception as exc:
                    code = str(getattr(exc, 'response', {}).get('Error', {}).get('Code', ''))
                    if code not in ('NoSuchUpload', '404', 'NotFound'):
                        raise
        head = r2_storage.head_object(upload['object_key'])
        metadata = head.get('Metadata') or {}
        if (int(head.get('ContentLength') or 0) != int(upload['file_size'])
                or str(head.get('ContentType') or '').lower() != upload['content_type'].lower()
                or metadata.get('owner-id') != student_id or metadata.get('upload-id') != upload_ref):
            return jsonify({'error': 'The completed object failed metadata validation.'}), 400
        if Path(upload['original_filename']).suffix.lower() == '.mp4' and r2_storage.read_object_prefix(upload['object_key'], 12)[4:8] != b'ftyp':
            return jsonify({'error': 'The completed object is not a valid MP4.'}), 400
        client.table('gameplay_r2_uploads').update({'status': 'object_ready'}).eq('id', upload_ref).eq('owner_id', student_id).execute()
        video_reference = f"{R2_VIDEO_REFERENCE_PREFIX}{upload['bucket_name']}/{upload['object_key']}"
        results = []
        for coach_id in upload.get('coach_ids') or []:
            delivery_ref = hashlib.sha256(f'{upload_ref}:{coach_id}'.encode('utf-8')).hexdigest()[:32]
            record = create_gameplay_submission_record(client, student_id=student_id, coach_id=coach_id,
                gameplay_id=upload['gameplay_id'], upload_ref=delivery_ref, filename=upload['original_filename'],
                storage_path=video_reference, content_type=upload['content_type'], file_size=int(upload['file_size']),
                duration_seconds=upload.get('duration_seconds'))
            if record.get('status') != 'submitted' or not record.get('submission_id'):
                return jsonify({'error': 'Could not finalize all gameplay submissions. Retry to finish sending.'}), 503
            client.table('gameplay_submissions').update({
                'storage_provider': 'r2', 'bucket_name': upload['bucket_name'],
                'object_key': upload['object_key'], 'upload_state': 'ready',
            }).eq('id', record['submission_id']).eq('student_id', student_id).eq('coach_id', coach_id).execute()
            if not record.get('submitted_at'):
                raise RuntimeError('The database did not return the saved submission timestamp.')
            results.append({'submission_id': str(record['submission_id']), 'submitted_at': str(record['submitted_at'])})
        client.table('gameplay_r2_uploads').update({'status': 'finalized'}).eq('id', upload_ref).eq('owner_id', student_id).execute()
        return jsonify({'message': 'Gameplay submitted successfully', 'submission_id': results[0]['submission_id'],
            'submitted_at': results[0]['submitted_at'], 'submissions': results, 'filename': upload['original_filename'],
            'url': video_reference, 'video_url': video_reference, 'storage_provider': 'cloudflare_r2'}), 200
    except Exception:
        app.logger.exception('Gameplay R2 completion/finalization failed ref=%s', upload_ref)
        return jsonify({'error': 'Upload is saved, but submission finalization failed. Retry sending to finish.'}), 503


@app.get('/api/gameplay-submissions/<submission_id>/video-access')
def gameplay_submission_video_access(submission_id: str):
    if not UUID_PATTERN.fullmatch(submission_id):
        return jsonify({'error': 'Invalid submission id.'}), 400
    try:
        client = get_supabase()
    except RuntimeError:
        return jsonify({'error': 'Video storage is unavailable.'}), 503
    user_id = authenticated_user_id(client)
    if not user_id:
        return jsonify({'error': 'Authentication required'}), 401
    try:
        rows = (client.table('gameplay_submissions').select('id, student_id, coach_id, storage_path')
                .eq('id', submission_id).limit(1).execute().data or [])
        profiles = client.table('profiles').select('role').eq('id', user_id).limit(1).execute().data or []
    except Exception:
        app.logger.exception('Could not authorize gameplay submission playback')
        return jsonify({'error': 'Could not verify submission access.'}), 503
    if not rows:
        return jsonify({'error': 'Submission not found.'}), 404
    row = rows[0]
    role = profiles[0].get('role') if profiles else None
    if not ((role == 'player' and row.get('student_id') == user_id)
            or (role == 'coach' and row.get('coach_id') == user_id)):
        return jsonify({'error': 'You do not have access to this submission.'}), 403
    reference = str(row.get('storage_path') or '')
    if not reference.startswith(R2_VIDEO_REFERENCE_PREFIX):
        return jsonify({'error': 'This video is not stored in R2.'}), 404
    try:
        bucket, object_key = reference[len(R2_VIDEO_REFERENCE_PREFIX):].split('/', 1)
        if bucket != r2_storage.bucket_name() or not object_key:
            raise ValueError('Invalid R2 video reference')
        url = r2_storage.signed_get_url(object_key)
    except Exception:
        app.logger.exception('Could not sign gameplay submission playback')
        return jsonify({'error': 'Could not authorize video playback.'}), 503
    return jsonify({'url': url, 'expires_in': 3600}), 200


@app.post('/api/gameplay-submissions/<submission_id>/review-session')
def open_gameplay_submission_review(submission_id: str):
    if not UUID_PATTERN.fullmatch(submission_id):
        return jsonify({'error': 'Invalid submission id.'}), 400
    try:
        client = get_supabase()
    except RuntimeError:
        return jsonify({'error': 'Gameplay review is unavailable.'}), 503
    coach_id, problem = authenticated_connection_user(client, 'coach')
    if problem:
        return problem
    try:
        submissions = (client.table('gameplay_submissions')
                       .select('id, student_id, coach_id, storage_path, duration_seconds, upload_state')
                       .eq('id', submission_id).eq('coach_id', coach_id).limit(1).execute().data or [])
        if not submissions:
            return jsonify({'error': 'Submission not found.'}), 404
        submission = submissions[0]
        if submission.get('upload_state', 'ready') != 'ready' or not submission.get('storage_path'):
            return jsonify({'error': 'This gameplay is still uploading.'}), 409
        existing = (client.table('sessions').select('id').eq('source_submission_id', submission_id)
                    .eq('coach_id', coach_id).limit(1).execute().data or [])
        if existing:
            return jsonify({'session_id': str(existing[0]['id'])}), 200
        created = client.table('sessions').insert({
            'coach_id': coach_id, 'player_id': submission['student_id'],
            'video_url': submission['storage_path'], 'session_type': 'stream_review',
            'status': 'live', 'uploaded_at': datetime.now(timezone.utc).isoformat(),
            'duration_seconds': submission.get('duration_seconds'),
            'source_submission_id': submission_id,
        }).execute().data or []
        if not created or not created[0].get('id'):
            raise RuntimeError('The database did not return the review session.')
        return jsonify({'session_id': str(created[0]['id'])}), 201
    except Exception:
        app.logger.exception('Could not create gameplay submission review session')
        return jsonify({'error': 'Could not open this gameplay for review.'}), 503


@app.delete('/api/gameplay-r2-uploads/<upload_ref>/upload/<upload_id>')
def abort_gameplay_r2_upload(upload_ref: str, upload_id: str):
    if not re.fullmatch(r'[0-9a-f]{32}', upload_ref) or upload_id != upload_ref:
        return jsonify({'error': 'Invalid upload reference'}), 400
    client, student_id, problem = gameplay_submission_student_context()
    if problem: return problem
    upload, problem = gameplay_r2_upload(client, upload_ref, student_id)
    if problem: return problem
    if upload.get('status') != 'uploading':
        return jsonify({'error': 'Completed gameplay cannot be cancelled as an unfinished upload.'}), 409
    try:
        r2_storage.cancel_multipart(upload['object_key'], upload['r2_upload_id'])
        client.table('gameplay_r2_uploads').update({'status': 'aborted'}).eq('id', upload_ref).eq('owner_id', student_id).execute()
    except Exception:
        app.logger.exception('Could not abort gameplay R2 upload')
        return jsonify({'error': 'Could not cancel this upload.'}), 503
    return jsonify({'ok': True}), 200


@app.post('/api/r2/sessions/<session_id>/upload/init')
def init_r2_session_upload(session_id: str):
    validate_session_id(session_id)
    client, user_id, session, problem = r2_session_context(session_id)
    if problem:
        return problem
    pending_live_watch = r2_live_watch_confirmation_pending(session, user_id)
    if session.get('video_url') or (session.get('status') != 'uploading' and not pending_live_watch):
        return jsonify({'error': 'This session is not accepting an upload.'}), 409

    body = request.get_json(silent=True) or {}
    filename = str(body.get('filename') or '').replace('\\', '/').rsplit('/', 1)[-1].strip()
    expected_content_type = VIDEO_CONTENT_TYPES.get(Path(filename).suffix.lower())
    try:
        file_size = int(body.get('size') or 0)
    except (TypeError, ValueError):
        return jsonify({'error': 'Invalid file size.'}), 400
    try:
        maximum = r2_max_upload_bytes()
    except RuntimeError as exc:
        app.logger.error('R2 upload size configuration is invalid: %s', exc)
        return jsonify({'error': 'Video storage upload limits are misconfigured.'}), 503
    provided_content_type = str(body.get('content_type') or '').strip().lower()
    if (
        not filename
        or len(filename) > 255
        or any(ord(char) < 32 for char in filename)
        or expected_content_type is None
        or provided_content_type not in ('', expected_content_type, 'application/octet-stream')
    ):
        return jsonify({'error': 'Choose a supported video file.'}), 400
    content_type = expected_content_type
    if file_size <= 0:
        return jsonify({'error': 'File size must be greater than zero.'}), 400
    if file_size > maximum:
        return jsonify({'error': f'File exceeds the {maximum}-byte upload limit.'}), 413

    if session.get('player_id') and user_id not in (session['player_id'], session['coach_id']):
        return jsonify({'error': 'This session already belongs to another student.'}), 403
    if (
        session.get('session_type') == 'solo_recording'
        and not session.get('student_upload_requested')
        and session.get('coach_id') != user_id
    ):
        return jsonify({'error': 'This session is not accepting student uploads.'}), 409
    if session.get('session_type') == 'solo_recording' and session.get('coach_id') != user_id:
        problem = confirm_guest_upload_share(session_id)
        if problem:
            return problem

    try:
        existing = (
            client.table('r2_video_uploads')
            .select('id, owner_id, original_filename, file_size, status')
            .eq('session_id', session_id)
            .in_('status', ['uploading', 'ready'])
            .limit(1)
            .execute()
            .data
            or []
        )
        if existing:
            current = existing[0]
            if (
                current.get('status') in ('uploading', 'ready')
                and (current.get('status') == 'uploading' or pending_live_watch)
                and current.get('owner_id') == user_id
                and current.get('original_filename') == filename
                and int(current.get('file_size') or 0) == file_size
            ):
                return jsonify({
                    'upload_id': current['id'],
                    'chunk_size': R2_UPLOAD_PART_SIZE,
                    'total_chunks': math.ceil(file_size / R2_UPLOAD_PART_SIZE),
                }), 200
            return jsonify({'error': 'This session already has an upload in progress or completed.'}), 409

        upload_id = str(uuid.uuid4())
        extension = Path(filename).suffix.lower()
        object_key = f'owners/{user_id}/uploads/{upload_id}{extension}'
        r2_upload_id = r2_storage.initiate_multipart(
            object_key,
            content_type,
            {
                'owner-id': user_id,
                'upload-id': upload_id,
                'original-filename': quote(filename, safe=''),
            },
        )
        try:
            client.table('r2_video_uploads').insert({
                'id': upload_id,
                'session_id': session_id,
                'owner_id': user_id,
                'bucket_name': r2_storage.bucket_name(),
                'object_key': object_key,
                'r2_upload_id': r2_upload_id,
                'original_filename': filename,
                'file_size': file_size,
                'content_type': content_type,
                'status': 'uploading',
            }).execute()
        except Exception:
            try:
                r2_storage.cancel_multipart(object_key, r2_upload_id)
            except Exception:
                app.logger.exception('Could not abort untracked R2 upload session=%s', session_id)
            raise
    except Exception:  # noqa: BLE001
        app.logger.exception('Could not initialize R2 upload for session=%s', session_id)
        return jsonify({'error': 'Could not start the R2 upload.'}), 503

    return jsonify({
        'upload_id': upload_id,
        'chunk_size': R2_UPLOAD_PART_SIZE,
        'total_chunks': math.ceil(file_size / R2_UPLOAD_PART_SIZE),
    }), 201


@app.post('/api/r2/sessions/<session_id>/upload/sign-part')
def sign_r2_session_upload_part(session_id: str):
    validate_session_id(session_id)
    client, user_id, _, problem = r2_session_context(session_id)
    if problem:
        return problem
    body = request.get_json(silent=True) or {}
    upload_id = str(body.get('upload_id') or '').strip()
    try:
        part_number = int(body.get('part_number') or 0)
    except (TypeError, ValueError):
        return jsonify({'error': 'Invalid part number.'}), 400
    upload, problem = r2_owned_upload(client, session_id, user_id, upload_id)
    if problem:
        return problem
    total_parts = math.ceil(int(upload['file_size']) / R2_UPLOAD_PART_SIZE)
    if upload.get('status') != 'uploading' or not 1 <= part_number <= total_parts:
        return jsonify({'error': 'Invalid or inactive upload part.'}), 400
    try:
        signed_url = r2_storage.sign_part(upload['object_key'], upload['r2_upload_id'], part_number)
    except Exception:  # noqa: BLE001
        app.logger.exception('Could not sign R2 part for session=%s', session_id)
        return jsonify({'error': 'Could not authorize this upload part.'}), 503
    return jsonify({'url': signed_url, 'part_number': part_number}), 200


@app.get('/api/r2/sessions/<session_id>/upload/<upload_id>/parts')
def list_r2_session_upload_parts(session_id: str, upload_id: str):
    validate_session_id(session_id)
    client, user_id, session, problem = r2_session_context(session_id)
    if problem:
        return problem
    upload, problem = r2_owned_upload(client, session_id, user_id, upload_id)
    if problem:
        return problem
    if upload.get('status') == 'ready' and r2_live_watch_confirmation_pending(session, user_id):
        return jsonify({'parts': [], 'object_ready': True}), 200
    if upload.get('status') != 'uploading':
        return jsonify({'parts': []}), 200
    try:
        parts = r2_upload_parts(upload)
    except Exception:  # noqa: BLE001
        app.logger.exception('Could not list R2 upload parts for session=%s', session_id)
        return jsonify({'error': 'Could not list uploaded parts.'}), 503
    return jsonify({
        'parts': [
            {
                'part_number': int(part['PartNumber']),
                'etag': str(part['ETag']),
                'size': int(part['Size']),
            }
            for part in parts
        ],
    }), 200


@app.post('/api/r2/sessions/<session_id>/upload/complete')
def complete_r2_session_upload(session_id: str):
    validate_session_id(session_id)
    client, user_id, session, problem = r2_session_context(session_id)
    if problem:
        return problem
    body = request.get_json(silent=True) or {}
    upload_id = str(body.get('upload_id') or '').strip()
    upload, problem = r2_owned_upload(client, session_id, user_id, upload_id)
    if problem:
        return problem
    video_reference = f"{R2_VIDEO_REFERENCE_PREFIX}{upload['bucket_name']}/{upload['object_key']}"
    pending_live_watch = r2_live_watch_confirmation_pending(session, user_id)
    if upload.get('status') == 'ready' and (
        session.get('video_url') == video_reference or (pending_live_watch and not session.get('video_url'))
    ):
        return jsonify({
            'filename': upload['original_filename'],
            'url': video_reference,
            'video_url': video_reference,
            'storage_provider': 'cloudflare_r2',
            'session_type': session['session_type'],
        }), 200
    if upload.get('status') != 'uploading':
        return jsonify({'error': 'This upload is no longer active.'}), 409
    if session.get('video_url') and session.get('video_url') != video_reference:
        return jsonify({'error': 'This session already has a different video.'}), 409
    if not session.get('video_url') and session.get('status') != 'uploading' and not pending_live_watch:
        return jsonify({'error': 'This session is not ready to accept the video.'}), 409

    try:
        existing_object = None
        try:
            existing_object = r2_storage.head_object(upload['object_key'])
        except Exception as exc:
            code = str(getattr(exc, 'response', {}).get('Error', {}).get('Code', ''))
            if code not in ('404', 'NoSuchKey', 'NotFound'):
                raise

        if existing_object is None:
            parts = r2_upload_parts(upload)
            expected_parts = math.ceil(int(upload['file_size']) / R2_UPLOAD_PART_SIZE)
            parts.sort(key=lambda item: int(item['PartNumber']))
            if (
                len(parts) != expected_parts
                or [int(part['PartNumber']) for part in parts] != list(range(1, expected_parts + 1))
                or sum(int(part['Size']) for part in parts) != int(upload['file_size'])
            ):
                return jsonify({'error': 'Uploaded part sizes do not match the declared file size.'}), 400
            try:
                r2_storage.finish_multipart(
                    upload['object_key'],
                    upload['r2_upload_id'],
                    [{'PartNumber': int(part['PartNumber']), 'ETag': str(part['ETag'])} for part in parts],
                )
            except Exception as exc:
                code = str(getattr(exc, 'response', {}).get('Error', {}).get('Code', ''))
                if code not in ('NoSuchUpload', '404', 'NotFound'):
                    raise

        head = r2_storage.head_object(upload['object_key'])
        metadata = head.get('Metadata') or {}
        if (
            int(head.get('ContentLength') or 0) != int(upload['file_size'])
            or str(head.get('ContentType') or '').lower() != str(upload['content_type']).lower()
            or metadata.get('owner-id') != user_id
            or metadata.get('upload-id') != upload_id
            or metadata.get('original-filename') != quote(upload['original_filename'], safe='')
            or not valid_r2_video_header(
                upload['original_filename'],
                r2_storage.read_object_prefix(upload['object_key'], 12),
            )
        ):
            return jsonify({'error': 'The completed object failed size, video, or metadata validation.'}), 400

        uploaded_at = datetime.now(timezone.utc).isoformat()
        if not pending_live_watch and session.get('video_url') != video_reference:
            update = {
                'video_url': video_reference,
                'status': 'live' if session.get('session_type') == 'solo_recording' or (session.get('coach_id') == user_id and session.get('session_type') != 'live')
                    else 'awaiting_coach_accept',
                'uploaded_at': uploaded_at,
            }
            if session.get('session_type') == 'solo_recording':
                update['video_uploaded_at'] = uploaded_at
                if session.get('coach_id') != user_id:
                    update['student_upload_requested'] = True
                    update['player_id'] = user_id

            updated = (
                client.table('sessions')
                .update(update)
                .eq('id', session_id)
                .eq('status', 'uploading')
                .is_('video_url', 'null')
                .select('id')
                .execute()
                .data
                or []
            )
            if not updated:
                latest = (
                    client.table('sessions')
                    .select('video_url')
                    .eq('id', session_id)
                    .limit(1)
                    .execute()
                    .data
                    or []
                )
                if not latest or latest[0].get('video_url') != video_reference:
                    return jsonify({'error': 'This session already has a different video.'}), 409

        client.table('r2_video_uploads').update({
            'status': 'ready',
            'completed_at': uploaded_at,
        }).eq('id', upload_id).eq('owner_id', user_id).execute()
    except Exception as exc:  # noqa: BLE001
        return r2_complete_error(exc, session_id)

    return jsonify({
        'filename': upload['original_filename'],
        'url': video_reference,
        'video_url': video_reference,
        'storage_provider': 'cloudflare_r2',
        'session_type': session['session_type'],
    }), 201


@app.delete('/api/r2/sessions/<session_id>/upload/<upload_id>')
def abort_r2_session_upload(session_id: str, upload_id: str):
    validate_session_id(session_id)
    client, user_id, _, problem = r2_session_context(session_id)
    if problem:
        return problem
    upload, problem = r2_owned_upload(client, session_id, user_id, upload_id)
    if problem:
        return problem
    if upload.get('status') == 'ready':
        return jsonify({'error': 'Completed videos cannot be aborted.'}), 409
    if upload.get('status') != 'uploading':
        return jsonify({'ok': True}), 200
    try:
        r2_storage.cancel_multipart(upload['object_key'], upload['r2_upload_id'])
        client.table('r2_video_uploads').update({'status': 'aborted'}).eq(
            'id', upload_id
        ).eq('owner_id', user_id).eq('status', 'uploading').execute()
    except Exception:  # noqa: BLE001
        app.logger.exception('Could not abort R2 upload for session=%s', session_id)
        return jsonify({'error': 'Could not cancel this upload.'}), 503
    return jsonify({'ok': True}), 200


@app.get('/api/r2/sessions/<session_id>/video-access')
def signed_r2_session_video(session_id: str):
    validate_session_id(session_id)
    client, user_id, session, problem = r2_session_context(
        session_id,
        allow_session_participants=True,
    )
    if problem:
        return problem
    if session.get('video_url') and not session['video_url'].startswith(R2_VIDEO_REFERENCE_PREFIX):
        return jsonify({'error': 'This video is not stored in R2.'}), 404
    reference = str(session.get('video_url') or '')
    if not reference.startswith(R2_VIDEO_REFERENCE_PREFIX):
        return jsonify({'error': 'No R2 video is attached to this session.'}), 404
    if (user_id == session.get('coach_id') and session.get('hidden_from_coach')) or (
        user_id == session.get('player_id') and session.get('hidden_from_player')
    ):
        return jsonify({'error': 'You do not have access to this video.'}), 403
    try:
        uploads = (
            client.table('r2_video_uploads')
            .select('owner_id, bucket_name, object_key, status')
            .eq('session_id', session_id)
            .eq('status', 'ready')
            .limit(1)
            .execute()
            .data
            or []
        )
        if not uploads:
            return jsonify({'error': 'Video storage metadata was not found.'}), 404
        upload = uploads[0]
        if user_id not in (
            upload.get('owner_id'),
            session.get('coach_id'),
            session.get('player_id'),
        ):
            participants = (
                client.table('session_participants')
                .select('player_id')
                .eq('session_id', session_id)
                .eq('player_id', user_id)
                .limit(1)
                .execute()
                .data
                or []
            )
            if not participants or session.get('hidden_from_player'):
                return jsonify({'error': 'You do not have access to this video.'}), 403
        signed_url = r2_storage.signed_get_url(upload['object_key'])
    except Exception:  # noqa: BLE001
        app.logger.exception('Could not authorize R2 video playback session=%s', session_id)
        return jsonify({'error': 'Could not authorize video playback.'}), 503
    return jsonify({'url': signed_url, 'expires_in': 3600}), 200


@app.post('/api/coaches/connection-codes')
def create_coach_connection_code():
    """Create a one-time, 24-hour coach connection code; only its hash is stored."""
    try:
        client = get_supabase()
    except RuntimeError:
        app.logger.exception('Connection-code service is unavailable')
        return jsonify({'error': 'Connection-code generation is unavailable.'}), 503

    coach_id = authenticated_user_id(client)
    if not coach_id:
        return jsonify({'error': 'Authentication required'}), 401

    try:
        profiles = (
            client.table('profiles')
            .select('role')
            .eq('id', coach_id)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception:  # noqa: BLE001
        app.logger.exception('Could not verify coach role for connection-code request')
        return jsonify({'error': 'Could not verify coach account.'}), 500

    if not profiles or profiles[0].get('role') != 'coach':
        return jsonify({'error': 'Coach account required.'}), 403

    for _ in range(5):
        code = f'VOD-{secrets.token_urlsafe(16)}'
        code_hash = hashlib.sha256(code.encode('ascii')).hexdigest()
        created_at = datetime.now(timezone.utc)
        expires_at = created_at + timedelta(hours=24)
        try:
            client.table('coach_connection_codes').insert({
                'coach_id': coach_id,
                'code_hash': code_hash,
                'created_at': created_at.isoformat(),
                'expires_at': expires_at.isoformat(),
            }).execute()
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, 'code', None) == '23505' or '23505' in str(exc):
                continue
            app.logger.exception('Connection-code insert failed for coach=%s', coach_id)
            return jsonify({'error': 'Could not create a connection code.'}), 500
        return jsonify({
            'code': code,
            'expires_at': expires_at.isoformat(),
        }), 201

    app.logger.error('Connection-code collision retries exhausted for coach=%s', coach_id)
    return jsonify({'error': 'Could not create a unique connection code. Try again.'}), 503


def authenticated_connection_user(client: Client, required_role: str):
    user_id = authenticated_user_id(client)
    if not user_id:
        return None, (jsonify({'error': 'Authentication required'}), 401)

    try:
        profiles = (
            client.table('profiles')
            .select('role')
            .eq('id', user_id)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception:  # noqa: BLE001
        app.logger.exception('Could not verify role for connection-code request')
        return None, (jsonify({'error': 'Could not verify your account.'}), 500)

    if not profiles or profiles[0].get('role') != required_role:
        label = 'Student' if required_role == 'player' else 'Coach'
        return None, (jsonify({'error': f'{label} account required.'}), 403)
    return user_id, None


def gameplay_source_identifier(source_path: str, file_size: int, last_modified: int) -> str:
    normalized_path = source_path.replace('\\', '/')
    parts = normalized_path.split('/')
    if (
        not normalized_path
        or len(normalized_path) > 1024
        or normalized_path.startswith('/')
        or any(part in ('', '.', '..') for part in parts)
        or any(ord(char) < 32 for char in normalized_path)
    ):
        raise ValueError('Invalid source_path')
    source = f'{normalized_path}\n{file_size}\n{last_modified}'
    return hashlib.sha256(source.encode('utf-8')).hexdigest()


def gameplay_submission_connection_problem(
    client: Client,
    coach_id: str,
    student_id: str,
):
    try:
        connected = client.rpc(
            'are_coach_student_connected',
            {'p_coach_id': coach_id, 'p_student_id': student_id},
        ).execute().data
    except Exception:  # noqa: BLE001
        app.logger.exception(
            'Could not verify gameplay submission connection coach=%s student=%s',
            coach_id,
            student_id,
        )
        return jsonify({'error': 'Could not verify your connection to this coach.'}), 503

    if not connected:
        return jsonify({'error': 'You can only send gameplay to a connected coach.'}), 403
    return None


def gameplay_submission_upload_owner_problem(
    client: Client,
    student_id: str,
    meta: Dict[str, Any],
):
    if meta.get('student_id') != student_id:
        return jsonify({'error': 'This upload does not belong to your account.'}), 403
    coach_id = str(meta.get('coach_id') or '')
    if not UUID_PATTERN.fullmatch(coach_id):
        return jsonify({'error': 'Invalid gameplay submission metadata'}), 400
    return gameplay_submission_connection_problem(
        client,
        coach_id,
        student_id,
    )


def create_gameplay_submission_record(
    client: Client,
    *,
    student_id: str,
    coach_id: str,
    gameplay_id: str,
    upload_ref: str,
    filename: str,
    storage_path: str,
    content_type: str,
    file_size: int,
    duration_seconds: Optional[float],
) -> Dict[str, Any]:
    result = client.rpc(
        'create_gameplay_submission',
        {
            'p_student_id': student_id,
            'p_coach_id': coach_id,
            'p_gameplay_id': gameplay_id,
            'p_upload_ref': upload_ref,
            'p_filename': filename,
            'p_storage_path': storage_path,
            'p_content_type': content_type,
            'p_file_size': file_size,
            'p_duration_seconds': duration_seconds,
        },
    ).execute().data
    if isinstance(result, list) and result:
        result = result[0]
    if not isinstance(result, dict):
        raise RuntimeError('The database returned an invalid gameplay submission result.')
    return result


def gameplay_submission_student_context():
    try:
        client = get_supabase()
    except RuntimeError:
        app.logger.exception('Gameplay submission service is unavailable')
        return None, None, (jsonify({'error': 'Gameplay submission is unavailable.'}), 503)
    student_id, problem = authenticated_connection_user(client, 'player')
    return client, student_id, problem


def connection_code_hash(code: str) -> str:
    return hashlib.sha256(code.encode('utf-8')).hexdigest()


def parse_connection_expiration(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


@app.post('/api/students/connection-codes/preview')
def preview_coach_connection_code():
    try:
        client = get_supabase()
    except RuntimeError:
        app.logger.exception('Connection-code service is unavailable')
        return jsonify({'error': 'Connection-code validation is unavailable.'}), 503

    student_id, auth_error = authenticated_connection_user(client, 'player')
    if auth_error:
        return auth_error

    body = request.get_json(silent=True)
    code = body.get('code', '').strip() if isinstance(body, dict) else ''
    if not code or len(code) > 256:
        return jsonify({'error': 'Enter a valid connection code.'}), 400

    try:
        rows = (
            client.table('coach_connection_codes')
            .select('coach_id, expires_at, used_at')
            .eq('code_hash', connection_code_hash(code))
            .limit(1)
            .execute()
            .data
            or []
        )
        if not rows:
            return jsonify({'error': 'That connection code is invalid or unavailable.'}), 404

        code_row = rows[0]
        if code_row.get('used_at') is not None:
            return jsonify({'error': 'That connection code has already been used.'}), 409
        if (
            parse_connection_expiration(str(code_row.get('expires_at', '')))
            <= datetime.now(timezone.utc)
        ):
            return jsonify({'error': 'That connection code has expired.'}), 410

        coach_id = str(code_row.get('coach_id') or '')
        profiles = (
            client.table('profiles')
            .select('display_name, role')
            .eq('id', coach_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        if not profiles or profiles[0].get('role') != 'coach':
            return jsonify({'error': 'The coach for this code is no longer available.'}), 404

        connections = (
            client.table('coach_student_connections')
            .select('id')
            .eq('coach_id', coach_id)
            .eq('student_id', student_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        if connections:
            return jsonify({'error': 'You are already connected to this coach.'}), 409

        existing_sessions = (
            client.table('sessions')
            .select('id')
            .eq('coach_id', coach_id)
            .eq('player_id', student_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        if existing_sessions:
            return jsonify({'error': 'You are already connected to this coach.'}), 409

        return jsonify({
            'coach': {
                'id': coach_id,
                'display_name': (profiles[0].get('display_name') or '').strip() or 'Coach',
                'username': None,
                'avatar_url': None,
            },
        }), 200
    except Exception:  # noqa: BLE001
        app.logger.exception('Connection-code preview failed for student=%s', student_id)
        return jsonify({'error': 'Could not check this connection code.'}), 500


@app.post('/api/students/connection-codes/redeem')
def redeem_coach_connection_code():
    try:
        client = get_supabase()
    except RuntimeError:
        app.logger.exception('Connection-code service is unavailable')
        return jsonify({'error': 'Connection-code redemption is unavailable.'}), 503

    student_id, auth_error = authenticated_connection_user(client, 'player')
    if auth_error:
        return auth_error

    body = request.get_json(silent=True)
    code = body.get('code', '').strip() if isinstance(body, dict) else ''
    if not code or len(code) > 256:
        return jsonify({'error': 'Enter a valid connection code.'}), 400

    try:
        result = client.rpc(
            'redeem_coach_connection_code',
            {
                'p_code_hash': connection_code_hash(code),
                'p_student_id': student_id,
            },
        ).execute().data
        if isinstance(result, list):
            result = result[0] if result else None
        status = result.get('status') if isinstance(result, dict) else None
    except Exception:  # noqa: BLE001
        app.logger.exception('Connection-code redemption failed for student=%s', student_id)
        return jsonify({'error': 'Could not connect to this coach.'}), 500

    errors = {
        'invalid_code': ('That connection code is invalid or unavailable.', 404),
        'expired': ('That connection code has expired.', 410),
        'used': ('That connection code has already been used.', 409),
        'already_connected': ('You are already connected to this coach.', 409),
        'invalid_student': ('Student account required.', 403),
        'coach_unavailable': ('The coach for this code is no longer available.', 404),
    }
    if status in errors:
        message, status_code = errors[status]
        return jsonify({'error': message}), status_code
    if status != 'connected':
        app.logger.error('Unexpected connection-code redemption result for student=%s', student_id)
        return jsonify({'error': 'Could not connect to this coach.'}), 500

    return jsonify({'connected': True}), 200


def storage_object_path(public_url: Optional[str], bucket: str) -> Optional[str]:
    if not public_url:
        return None
    source = urlsplit(public_url)
    project = urlsplit(SUPABASE_URL)
    prefix = f'/storage/v1/object/public/{bucket}/'
    if source.scheme != project.scheme or source.netloc != project.netloc:
        return None
    if not source.path.startswith(prefix):
        return None
    path = unquote(source.path[len(prefix):])
    return path or None


def cleanup_expired_record_sessions(client: Client, coach_id: Optional[str] = None) -> int:
    session_rows = []
    offset = 0
    page_size = 1000
    while True:
        query = (
            client.table('sessions')
            .select('id, coach_id, review_state, video_url, narration_video_url')
            .eq('session_type', 'solo_recording')
            .eq('status', 'live')
            .filter('review_state->>pauseUsed', 'eq', 'true')
            .filter('review_state->>continueLaterSavedAt', 'is', 'null')
        )
        if coach_id:
            query = query.eq('coach_id', coach_id)
        page = query.range(offset, offset + page_size - 1).execute().data or []
        session_rows.extend(page)
        if len(page) < page_size:
            break
        offset += page_size

    now = datetime.now(timezone.utc)
    expired = []
    for row in session_rows:
        state = row.get('review_state') or {}
        deadline = state.get('pauseExpiresAt')
        if (
            state.get('endedAt')
            or state.get('sessionPaused') is not True
            or state.get('continueLaterSavedAt')
            or not deadline
        ):
            continue
        expires_at = datetime.fromisoformat(str(deadline).replace('Z', '+00:00'))
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= now:
            expired.append(row)

    deleted = 0
    for row in expired:
        session_id = str(row['id'])
        explanations_response = (
            client.table('explanations')
            .select('audio_url')
            .eq('session_id', session_id)
            .execute()
        )
        object_paths = {
            GAMEPLAY_VIDEOS_BUCKET: set(),
            EXPLANATION_AUDIO_BUCKET: set(),
        }
        for url in (row.get('video_url'), row.get('narration_video_url')):
            path = storage_object_path(url, GAMEPLAY_VIDEOS_BUCKET)
            if path:
                object_paths[GAMEPLAY_VIDEOS_BUCKET].add(path)
        for explanation in explanations_response.data or []:
            path = storage_object_path(
                explanation.get('audio_url'),
                EXPLANATION_AUDIO_BUCKET,
            )
            if path:
                object_paths[EXPLANATION_AUDIO_BUCKET].add(path)

        deleted = (
            client.table('sessions')
            .delete()
            .eq('id', session_id)
            .eq('session_type', 'solo_recording')
            .eq('status', 'live')
            .filter('review_state->>pauseUsed', 'eq', 'true')
            .filter('review_state->>sessionPaused', 'eq', 'true')
            .filter('review_state->>endedAt', 'is', 'null')
            .filter('review_state->>continueLaterSavedAt', 'is', 'null')
            .select('id')
            .execute()
        )
        if not deleted.data:
            continue
        client.table('session_notes').delete().eq('session_id', session_id).execute()
        client.table('explanations').delete().eq('session_id', session_id).execute()
        cleanup_session_upload_storage(
            client,
            session_id,
            gameplay_paths=object_paths[GAMEPLAY_VIDEOS_BUCKET],
            explanation_paths=object_paths[EXPLANATION_AUDIO_BUCKET],
        )
        deleted += 1
    return deleted


def guess_content_type(filename: str, fallback: str, mapping: Dict[str, str]) -> str:
    return mapping.get(Path(filename).suffix.lower(), fallback)


def upload_to_storage(*, bucket: str, object_path: str, file: FileStorage, content_type: str) -> str:
    return upload_bytes_to_storage(
        bucket=bucket,
        object_path=object_path,
        file_bytes=file.read(),
        content_type=content_type,
    )


def upload_bytes_to_storage(*, bucket: str, object_path: str, file_bytes: bytes, content_type: str, upsert: bool = False) -> str:
    if not file_bytes:
        raise ValueError('Uploaded file is empty')
    client = get_supabase()
    client.storage.from_(bucket).upload(
        path=object_path,
        file=file_bytes,
        file_options={'content-type': content_type, 'upsert': 'true' if upsert else 'false'},
    )
    public_url = client.storage.from_(bucket).get_public_url(object_path)
    if isinstance(public_url, dict):
        public_url = public_url.get('publicUrl') or public_url.get('publicURL') or ''
    url = str(public_url or '').strip()
    if url.endswith('?'):
        url = url[:-1]
    if not url:
        raise RuntimeError('Supabase Storage did not return a public URL')
    return url


def chunk_meta_object_path(session_id: str, upload_id: str) -> str:
    return f'{CHUNK_UPLOAD_PREFIX}/{session_id}/{upload_id}/meta.json'


def chunk_part_object_path(session_id: str, upload_id: str, chunk_index: int) -> str:
    return f'{CHUNK_UPLOAD_PREFIX}/{session_id}/{upload_id}/{chunk_index:06d}.part'


def read_chunk_meta(session_id: str, upload_id: str) -> Dict[str, Any]:
    raw = get_supabase().storage.from_(GAMEPLAY_VIDEOS_BUCKET).download(
        chunk_meta_object_path(session_id, upload_id)
    )
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    if not isinstance(raw, (bytes, bytearray)):
        abort(404, description='Upload session not found')
    return json.loads(bytes(raw).decode('utf-8'))


def write_chunk_meta(session_id: str, upload_id: str, meta: Dict[str, Any]) -> None:
    upload_bytes_to_storage(
        bucket=GAMEPLAY_VIDEOS_BUCKET,
        object_path=chunk_meta_object_path(session_id, upload_id),
        file_bytes=json.dumps(meta).encode('utf-8'),
        content_type='application/json',
        upsert=True,
    )


def download_chunk_part(session_id: str, upload_id: str, chunk_index: int) -> bytes:
    raw = get_supabase().storage.from_(GAMEPLAY_VIDEOS_BUCKET).download(
        chunk_part_object_path(session_id, upload_id, chunk_index)
    )
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    if not isinstance(raw, (bytes, bytearray)):
        raise FileNotFoundError(f'Missing chunk {chunk_index}')
    return bytes(raw)


def list_received_chunk_indexes(session_id: str, upload_id: str, total_chunks: int) -> List[int]:
    folder = f'{CHUNK_UPLOAD_PREFIX}/{session_id}/{upload_id}'
    found: Set[int] = set()
    listing = get_supabase().storage.from_(GAMEPLAY_VIDEOS_BUCKET).list(folder)
    for item in listing if isinstance(listing, list) else []:
        name = str(item.get('name') if isinstance(item, dict) else item)
        if name.endswith('.part') and name[:-5].isdigit():
            found.add(int(name[:-5]))
    for index in range(total_chunks):
        if index in found:
            continue
        try:
            download_chunk_part(session_id, upload_id, index)
            found.add(index)
        except Exception:
            pass
    return sorted(found)


def cleanup_chunk_upload(session_id: str, upload_id: str) -> None:
    """Best-effort delete of meta + part objects for a resumable upload."""
    try:
        client = get_supabase()
        folder = f'{CHUNK_UPLOAD_PREFIX}/{session_id}/{upload_id}'
        names = list_storage_names(client, GAMEPLAY_VIDEOS_BUCKET, folder)
        if not names:
            # Always try meta in case list is empty / unsupported.
            names = ['meta.json']
        paths = [f'{folder}/{name}' for name in names]
        client.storage.from_(GAMEPLAY_VIDEOS_BUCKET).remove(paths)
    except Exception:  # noqa: BLE001
        app.logger.exception(
            'Failed to cleanup chunk upload session=%s upload=%s', session_id, upload_id
        )


def list_storage_names(client: Client, bucket: str, folder: str) -> List[str]:
    storage = client.storage.from_(bucket)
    names: List[str] = []
    offset = 0
    page_size = 1000
    while True:
        listing = storage.list(folder, options={'limit': page_size, 'offset': offset})
        page = listing if isinstance(listing, list) else []
        for item in page:
            name = item.get('name') if isinstance(item, dict) else item
            if name:
                names.append(str(name))
        if len(page) < page_size:
            return names
        offset += page_size


def cleanup_session_upload_storage(
    client: Client,
    session_id: str,
    gameplay_paths: Optional[Set[str]] = None,
    explanation_paths: Optional[Set[str]] = None,
) -> None:
    """Remove uploaded objects and every resumable chunk folder for a session."""
    gameplay = set(gameplay_paths or ())
    explanation = set(explanation_paths or ())

    gameplay_names = list_storage_names(client, GAMEPLAY_VIDEOS_BUCKET, session_id)
    gameplay.update(f'{session_id}/{name}' for name in gameplay_names)
    if gameplay:
        shared_paths = referenced_gameplay_object_paths(client, gameplay)
        gameplay.difference_update(shared_paths)
    if gameplay:
        client.storage.from_(GAMEPLAY_VIDEOS_BUCKET).remove(sorted(gameplay))
    if explanation:
        client.storage.from_(EXPLANATION_AUDIO_BUCKET).remove(sorted(explanation))

    chunk_root = f'{CHUNK_UPLOAD_PREFIX}/{session_id}'
    for upload_id in list_storage_names(client, GAMEPLAY_VIDEOS_BUCKET, chunk_root):
        if re.fullmatch(r'[0-9a-f]{32}', upload_id):
            folder = f'{chunk_root}/{upload_id}'
            names = list_storage_names(client, GAMEPLAY_VIDEOS_BUCKET, folder)
            if names:
                paths = [f'{folder}/{name}' for name in names]
                client.storage.from_(GAMEPLAY_VIDEOS_BUCKET).remove(paths)
            else:
                client.storage.from_(GAMEPLAY_VIDEOS_BUCKET).remove(
                    [f'{folder}/meta.json']
                )


def referenced_gameplay_object_paths(client: Client, candidates: Set[str]) -> Set[str]:
    """Find candidate objects still referenced by any surviving session."""
    referenced: Set[str] = set()
    offset = 0
    page_size = 1000
    while True:
        rows = (
            client.table('sessions')
            .select('video_url, narration_video_url')
            .range(offset, offset + page_size - 1)
            .execute()
            .data
            or []
        )
        for row in rows:
            for url in (row.get('video_url'), row.get('narration_video_url')):
                path = storage_object_path(url, GAMEPLAY_VIDEOS_BUCKET)
                if path in candidates:
                    referenced.add(path)
        if len(rows) < page_size or referenced == candidates:
            break
        offset += page_size
    return referenced


def confirm_guest_upload_share(session_id: str):
    client = get_supabase()
    try:
        rows = (
            client.table('sessions')
            .select(
                'id, coach_id, session_type, status, video_url, video_uploaded_at, player_id, '
                'student_upload_requested, link_shared_at, review_state'
            )
            .eq('id', session_id)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Failed to validate guest upload link confirmation session=%s', session_id)
        return jsonify({'error': f'Could not confirm upload link: {exc}'}), 500
    if not rows:
        return None
    row = rows[0]
    if row.get('link_shared_at'):
        return None
    if (
        authenticated_user_id(client) == row.get('coach_id')
        or not solo_session_is_unready_share(row)
    ):
        return None
    try:
        return confirm_solo_session_share(
            client,
            session_id,
            str(row['coach_id']),
            cap_error=(
                "This coach can't accept more uploads right now. "
                'Please ask them to free up a slot.'
            ),
        )
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Failed to confirm guest upload link session=%s', session_id)
        return jsonify({'error': f'Could not confirm upload link: {exc}'}), 500


def upload_link_problem(session_id: str, *, allow_session_owner: bool = False):
    """Return an API error response if this session no longer accepts uploads."""
    client = get_supabase()
    rows = (
        client
        .table('sessions')
        .select('id, coach_id, session_type, status, video_url, student_upload_requested')
        .eq('id', session_id)
        .limit(1)
        .execute()
        .data
        or []
    )
    if not rows:
        return jsonify({'error': 'This upload link is no longer active.'}), 404

    row = rows[0]
    if allow_session_owner:
        user_id = authenticated_user_id(client)
        if user_id and row.get('coach_id') == user_id:
            return None

    accepts_upload = row.get('status') == 'uploading' and not row.get('video_url')
    if row.get('session_type') == 'solo_recording':
        accepts_upload = accepts_upload and row.get('student_upload_requested') is True
    if not accepts_upload:
        return jsonify({'error': 'This upload link is no longer active.'}), 409
    return None


def cleanup_chunk_upload_if_session_missing(session_id: str, upload_id: str) -> None:
    """Only treat partial chunks as orphaned after their owning row is deleted."""
    rows = (
        get_supabase()
        .table('sessions')
        .select('id')
        .eq('id', session_id)
        .limit(1)
        .execute()
        .data
        or []
    )
    if not rows:
        cleanup_chunk_upload(session_id, upload_id)


def remove_uploaded_object_if_session_missing(session_id: str, object_path: str) -> None:
    client = get_supabase()
    rows = (
        client.table('sessions')
        .select('id')
        .eq('id', session_id)
        .limit(1)
        .execute()
        .data
        or []
    )
    if not rows and object_path not in referenced_gameplay_object_paths(client, {object_path}):
        client.storage.from_(GAMEPLAY_VIDEOS_BUCKET).remove([object_path])


def delete_owned_solo_session(
    client: Client,
    session_id: str,
    coach_id: str,
    *,
    unready_only: bool,
    ready_cancel: bool = False,
    ready_cancel_cutoff: Optional[datetime] = None,
    expired_before: Optional[datetime] = None,
    expired_before_inclusive: bool = False,
):
    """Conditionally delete a coach-owned solo session, then clean attached data."""
    rows = (
        client.table('sessions')
        .select(
            'id, coach_id, session_type, status, video_url, narration_video_url, '
            'student_upload_requested, video_uploaded_at, player_id, review_state'
        )
        .eq('id', session_id)
        .eq('coach_id', coach_id)
        .eq('session_type', 'solo_recording')
        .limit(1)
        .execute()
        .data
        or []
    )
    if not rows:
        if expired_before is not None:
            return jsonify({'deleted': False}), 200
        return jsonify({'error': 'Session not found or not owned by this coach.'}), 404
    row = rows[0]

    if expired_before is not None:
        uploaded_at = row.get('video_uploaded_at')
        try:
            uploaded_at_value = datetime.fromisoformat(str(uploaded_at).replace('Z', '+00:00'))
        except (TypeError, ValueError):
            return jsonify({'deleted': False}), 200
        if uploaded_at_value.tzinfo is None:
            uploaded_at_value = uploaded_at_value.replace(tzinfo=timezone.utc)
        if (
            row.get('student_upload_requested') is not True
            or row.get('status') != 'live'
            or not row.get('video_url')
            or row.get('player_id') is None
            or (row.get('review_state') or {}).get('startedAt')
            or (
                uploaded_at_value > expired_before
                if expired_before_inclusive
                else uploaded_at_value >= expired_before
            )
        ):
            return jsonify({'deleted': False}), 200
    elif unready_only:
        if (
            row.get('video_url')
            or row.get('video_uploaded_at') is not None
            or row.get('player_id') is not None
        ):
            return jsonify({
                'error': "A video was just uploaded to this session, so it can't be cancelled here."
            }), 409
        if (
            row.get('status') != 'uploading'
            or row.get('student_upload_requested') is not True
            or row.get('video_uploaded_at') is not None
            or row.get('player_id') is not None
            or (row.get('review_state') or {}).get('startedAt')
            or (row.get('review_state') or {}).get('endedAt')
        ):
            return jsonify({'error': 'This session is no longer Un-Ready and cannot be cancelled here.'}), 409
    elif ready_cancel:
        state = row.get('review_state') or {}
        if state.get('startedAt') not in (None, ''):
            return jsonify({
                'error': "This session was already started, so it can't be cancelled here."
            }), 409
        try:
            uploaded_at_value = datetime.fromisoformat(
                str(row.get('video_uploaded_at')).replace('Z', '+00:00')
            )
        except (TypeError, ValueError):
            return jsonify({'error': "This session can't be cancelled."}), 409
        if uploaded_at_value.tzinfo is None:
            uploaded_at_value = uploaded_at_value.replace(tzinfo=timezone.utc)
        if (
            row.get('status') != 'live'
            or row.get('student_upload_requested') is not True
            or not row.get('video_url')
            or row.get('player_id') is None
            or row.get('video_uploaded_at') is None
            or ready_cancel_cutoff is None
            or uploaded_at_value < ready_cancel_cutoff
        ):
            return jsonify({'error': "This session can't be cancelled."}), 409
    elif row.get('status') != 'live':
        return jsonify({'error': 'This session can no longer be cancelled.'}), 409

    explanations = (
        client.table('explanations')
        .select('audio_url')
        .eq('session_id', session_id)
        .execute()
        .data
        or []
    )
    gameplay_paths = {
        path
        for url in (row.get('video_url'), row.get('narration_video_url'))
        if (path := storage_object_path(url, GAMEPLAY_VIDEOS_BUCKET))
    }
    explanation_paths = {
        path
        for explanation in explanations
        if (path := storage_object_path(
            explanation.get('audio_url'),
            EXPLANATION_AUDIO_BUCKET,
        ))
    }

    delete_query = (
        client.table('sessions')
        .delete()
        .eq('id', session_id)
        .eq('coach_id', coach_id)
        .eq('session_type', 'solo_recording')
    )
    if expired_before is not None:
        delete_query = (
            delete_query
            .eq('status', 'live')
            .eq('student_upload_requested', True)
            .not_.is_('video_url', 'null')
            .neq('video_url', '')
            .not_.is_('player_id', 'null')
        )
        delete_query = (
            delete_query.lte('video_uploaded_at', expired_before.isoformat())
            if expired_before_inclusive
            else delete_query.lt('video_uploaded_at', expired_before.isoformat())
        )
        delete_query = delete_query.or_(
            'review_state->>startedAt.is.null,review_state->>startedAt.eq.""'
        )
    elif unready_only:
        delete_query = (
            delete_query
            .eq('status', 'uploading')
            .eq('student_upload_requested', True)
            .is_('video_uploaded_at', 'null')
            .is_('player_id', 'null')
            .filter('review_state->>startedAt', 'is', 'null')
            .filter('review_state->>endedAt', 'is', 'null')
            .or_('video_url.is.null,video_url.eq.')
        )
    elif ready_cancel:
        delete_query = (
            delete_query
            .eq('status', 'live')
            .eq('student_upload_requested', True)
            .not_.is_('video_url', 'null')
            .neq('video_url', '')
            .not_.is_('video_uploaded_at', 'null')
            .not_.is_('player_id', 'null')
            .gte('video_uploaded_at', ready_cancel_cutoff.isoformat())
            .or_('review_state->>startedAt.is.null,review_state->>startedAt.eq.""')
        )
    else:
        delete_query = delete_query.eq('status', 'live')

    deleted = delete_query.select('id').execute().data or []
    if not deleted:
        if expired_before is not None:
            return jsonify({'deleted': False}), 200
        current = (
            client.table('sessions')
            .select('status, video_url, video_uploaded_at, player_id, review_state')
            .eq('id', session_id)
            .eq('coach_id', coach_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        if not current:
            return jsonify({'error': 'Session not found or not owned by this coach.'}), 404
        if unready_only and (
            current[0].get('video_url')
            or current[0].get('video_uploaded_at') is not None
            or current[0].get('player_id') is not None
        ):
            return jsonify({
                'error': "A video was just uploaded to this session, so it can't be cancelled here."
            }), 409
        if ready_cancel:
            if (current[0].get('review_state') or {}).get('startedAt') not in (None, ''):
                return jsonify({
                    'error': "This session was already started, so it can't be cancelled here."
                }), 409
            return jsonify({'error': "This session can't be cancelled."}), 409
        return jsonify({'error': 'This session can no longer be cancelled.'}), 409

    try:
        client.table('session_notes').delete().eq('session_id', session_id).execute()
        client.table('explanations').delete().eq('session_id', session_id).execute()
        cleanup_session_upload_storage(
            client,
            session_id,
            gameplay_paths=gameplay_paths,
            explanation_paths=explanation_paths,
        )
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Session resource cleanup failed for session=%s', session_id)
        return jsonify({'error': f'Session was cancelled, but cleanup failed: {exc}'}), 500

    if ready_cancel:
        return jsonify({'deleted': True, 'player_id': row.get('player_id')}), 200
    return jsonify({'deleted': True}), 200


def daily_headers() -> dict:
    key = os.environ.get('DAILY_API_KEY') or DAILY_API_KEY
    if not key:
        return {}
    return {
        'Authorization': f'Bearer {key}',
        'Content-Type': 'application/json',
    }


def fetch_daily_room(room_name: str) -> Optional[Dict[str, Any]]:
    headers = daily_headers()
    if not headers:
        return None
    resp = requests.get(f'{DAILY_API_BASE}/rooms/{room_name}', headers=headers, timeout=20)
    if resp.status_code == 404:
        return None
    if not resp.ok:
        raise RuntimeError(f'Daily GET room failed: {resp.status_code} {resp.text}')
    return resp.json()


def room_properties() -> Dict[str, Any]:
    return {
        'exp': int(time.time()) + VOICE_ROOM_TTL_SEC,
        # The coach shares a screen over this room; the call itself stays
        # audio-only (start_video_off) because nobody sends camera video.
        'enable_screenshare': True,
        'start_video_off': True,
        'start_audio_off': False,
    }


def create_daily_room(room_name: str) -> Dict[str, Any]:
    headers = daily_headers()
    if not headers.get('Authorization'):
        raise RuntimeError('DAILY_API_KEY is not configured')

    payload = {
        'name': room_name,
        # Public rooms can be joined with URL only (no meeting token).
        'privacy': 'public',
        'properties': room_properties(),
    }
    resp = requests.post(
        f'{DAILY_API_BASE}/rooms',
        headers=headers,
        data=json.dumps(payload),
        timeout=20,
    )
    # 400 with "already exists" — fall back to GET + settings repair.
    if resp.status_code in (400, 409):
        existing = fetch_daily_room(room_name)
        if existing:
            return ensure_daily_room_settings(existing)
    if not resp.ok:
        raise RuntimeError(f'Daily CREATE room failed: {resp.status_code} {resp.text}')
    return resp.json()


def ensure_daily_room_settings(room: Dict[str, Any]) -> Dict[str, Any]:
    """Repair a pre-existing room that was created with outdated settings.

    Rooms are reused across a session's lifetime, so one made before screen
    sharing was enabled (or while rooms were still private) has to be updated
    in place — otherwise the coach's share is rejected by Daily.
    """
    config = room.get('config') or {}
    if room.get('privacy') == 'public' and config.get('enable_screenshare') is True:
        return room

    headers = daily_headers()
    room_name = room.get('name')
    if not room_name or not headers.get('Authorization'):
        return room

    app.logger.info(
        'Daily room %s needs repair (privacy=%s screenshare=%s); updating',
        room_name,
        room.get('privacy'),
        config.get('enable_screenshare'),
    )
    payload = {
        'privacy': 'public',
        'properties': room_properties(),
    }
    resp = requests.post(
        f'{DAILY_API_BASE}/rooms/{room_name}',
        headers=headers,
        data=json.dumps(payload),
        timeout=20,
    )
    if resp.ok:
        return resp.json()

    # Fallback: delete and recreate with the current properties.
    app.logger.warning(
        'Daily room update failed for %s (%s); recreating room',
        room_name,
        resp.status_code,
    )
    del_resp = requests.delete(
        f'{DAILY_API_BASE}/rooms/{room_name}',
        headers=headers,
        timeout=20,
    )
    if not del_resp.ok and del_resp.status_code != 404:
        raise RuntimeError(
            f'Daily DELETE room failed while fixing settings: {del_resp.status_code} {del_resp.text}'
        )
    return create_daily_room(room_name)


@app.post('/api/sessions')
def create_session():
    """Validate/align a session id for uploads (storage is Supabase, not local disk).

    Accepts an optional JSON body ``{"session_id": "<uuid>"}`` so the Angular
    host can align uploads with a Supabase ``sessions.id``. Student share-upload
    creation also validates the coach's pending-solo-session cap.
    """
    body = request.get_json(silent=True) or {}
    requested_id = body.get('session_id')
    student_upload_requested = body.get('student_upload_requested') is True

    if requested_id:
        validate_session_id(requested_id)
        session_id = requested_id
    else:
        if student_upload_requested:
            return jsonify({'error': 'A session id is required for a share-upload session'}), 400
        session_id = str(uuid.uuid4())

    if student_upload_requested:
        client = get_supabase()
        coach_id = authenticated_user_id(client)
        if not coach_id:
            return jsonify({'error': 'Authentication required'}), 401

        try:
            session_result = (
                client.table('sessions')
                .select('id, coach_id, session_type, status, video_url, student_upload_requested')
                .eq('id', session_id)
                .limit(1)
                .execute()
            )
            session_row = (session_result.data or [None])[0]
            if not session_row or session_row.get('coach_id') != coach_id:
                return jsonify({'error': 'Session not found or not owned by this coach'}), 404
            if (
                session_row.get('session_type') != 'solo_recording'
                or session_row.get('status') != 'uploading'
                or session_row.get('video_url')
                or session_row.get('student_upload_requested') is not True
            ):
                return jsonify({'error': 'Invalid student-upload session'}), 409

            if (
                count_pending_solo_sessions(
                    client,
                    coach_id,
                    exclude_session_id=session_id,
                )
                >= MAX_PENDING_SOLO_UPLOADS
            ):
                return pending_solo_cap_error()
        except Exception as exc:  # noqa: BLE001
            app.logger.exception('Failed to validate pending solo upload cap for coach=%s', coach_id)
            return jsonify({'error': f'Could not verify pending solo sessions: {exc}'}), 500

    return jsonify({'session_id': session_id, 'status': 'created'}), 201


@app.post('/api/sessions/<session_id>/confirm-share')
def confirm_solo_upload_share(session_id: str):
    validate_session_id(session_id)
    client = get_supabase()
    coach_id = authenticated_user_id(client)
    if not coach_id:
        return jsonify({'error': 'Authentication required'}), 401
    try:
        result = confirm_solo_session_share(
            client,
            session_id,
            coach_id,
            cap_error=pending_solo_cap_message(),
        )
        if result:
            return result
        return jsonify({'confirmed': True}), 200
    except Exception as exc:  # noqa: BLE001
        app.logger.exception(
            'Solo upload link confirmation failed for coach=%s session=%s',
            coach_id,
            session_id,
        )
        return jsonify({'error': f'Could not confirm upload link: {exc}'}), 500


@app.get('/api/sessions/pending-count')
def get_pending_solo_session_count():
    client = get_supabase()
    coach_id = authenticated_user_id(client)
    if not coach_id:
        return jsonify({'error': 'Authentication required'}), 401
    try:
        return jsonify({
            'count': count_pending_solo_sessions(client, coach_id),
            'max': MAX_PENDING_SOLO_UPLOADS,
        }), 200
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Pending solo session count failed for coach=%s', coach_id)
        return jsonify({'error': f'Could not load pending sessions: {exc}'}), 500


@app.get('/api/sessions/<session_id>/connected-students')
def list_connected_students_for_session(session_id: str):
    validate_session_id(session_id)
    session_type = request.args.get('session_type', '')
    if session_type not in CONNECTED_SESSION_TYPES:
        return jsonify({'error': 'A valid session_type is required.'}), 400
    try:
        client = get_supabase()
    except RuntimeError:
        app.logger.exception('Connected-student invite service is unavailable')
        return jsonify({'error': 'Session invites are unavailable.'}), 503

    coach_id, auth_error = authenticated_connection_user(client, 'coach')
    if auth_error:
        return auth_error

    try:
        session_rows = (
            client.table('sessions')
            .select('id, coach_id, session_type, status, player_id')
            .eq('id', session_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        session_row = session_rows[0] if session_rows else None
        if not session_row or session_row.get('coach_id') != coach_id:
            return jsonify({'error': 'Session not found or not owned by this coach.'}), 404
        if session_row.get('session_type') != CONNECTED_SESSION_TYPES[session_type]:
            return jsonify({'error': 'Session type does not match this session.'}), 409
        allowed_statuses = {
            'live': ('uploading', 'awaiting_coach_accept', 'live'),
            'recorded': ('reviewing', 'completed'),
            'stream_review': ('live',),
        }
        if session_row.get('status') not in allowed_statuses[session_type]:
            return jsonify({'error': 'This session is no longer available for invites.'}), 409

        connections = (
            client.table('coach_student_connections')
            .select('student_id')
            .eq('coach_id', coach_id)
            .execute()
            .data
            or []
        )
        active_invites = (
            client.table('session_invites')
            .select('id, student_id, status')
            .eq('session_id', session_id)
            .eq('session_type', session_type)
            .in_('status', ['pending', 'accepted'])
            .execute()
            .data
            or []
        )
        if len(active_invites) > 1:
            app.logger.error(
                'Multiple active connected-student invites found for session=%s',
                session_id,
            )
            return jsonify({'error': 'Invite state is inconsistent for this session.'}), 500

        student_ids = {
            str(row.get('student_id'))
            for row in connections
            if row.get('student_id')
        }
        active_by_student = {
            str(invite.get('student_id')): invite
            for invite in active_invites
            if invite.get('student_id')
        }
        claimed_student_id = session_row.get('player_id')
        if claimed_student_id and not active_by_student:
            active_by_student[str(claimed_student_id)] = {
                'id': None,
                'status': 'accepted',
            }
        student_ids.update(active_by_student)
        if not student_ids:
            return jsonify({'students': []}), 200

        profiles = (
            client.table('profiles')
            .select('id, display_name')
            .in_('id', list(student_ids))
            .execute()
            .data
            or []
        )
        students = []
        for profile in profiles:
            student_id = str(profile.get('id'))
            invite = active_by_student.get(student_id)
            students.append({
                'student_id': student_id,
                'display_name': (profile.get('display_name') or '').strip() or 'Student',
                'username': None,
                'avatar_url': None,
                'invite_status': invite.get('status') if invite else 'none',
                'invite_id': invite.get('id') if invite else None,
            })
        students.sort(key=lambda student: student['display_name'].casefold())
        return jsonify({'students': students}), 200
    except Exception as exc:  # noqa: BLE001
        app.logger.exception(
            'Connected-student invite list failed for coach=%s session=%s',
            coach_id,
            session_id,
        )
        return jsonify({'error': f'Could not load connected students: {exc}'}), 500


@app.post('/api/sessions/<session_id>/invite')
def create_connected_student_session_invite(session_id: str):
    validate_session_id(session_id)
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({'error': 'A JSON request body is required.'}), 400
    session_type = body.get('session_type')
    student_id = body.get('student_id')
    if session_type not in CONNECTED_SESSION_TYPES:
        return jsonify({'error': 'A valid session_type is required.'}), 400
    if not isinstance(student_id, str) or not UUID_PATTERN.fullmatch(student_id):
        return jsonify({'error': 'A valid student_id is required.'}), 400

    try:
        client = get_supabase()
    except RuntimeError:
        app.logger.exception('Connected-student invite service is unavailable')
        return jsonify({'error': 'Session invites are unavailable.'}), 503

    coach_id, auth_error = authenticated_connection_user(client, 'coach')
    if auth_error:
        return auth_error

    try:
        session_rows = (
            client.table('sessions')
            .select('id, coach_id, session_type, status, player_id')
            .eq('id', session_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        session_row = session_rows[0] if session_rows else None
        if not session_row or session_row.get('coach_id') != coach_id:
            return jsonify({'error': 'Session not found or not owned by this coach.'}), 404
        if session_row.get('session_type') != CONNECTED_SESSION_TYPES[session_type]:
            return jsonify({'error': 'Session type does not match this session.'}), 409
        allowed_statuses = {
            'live': ('uploading', 'awaiting_coach_accept', 'live'),
            'recorded': ('reviewing', 'completed'),
            'stream_review': ('live',),
        }
        if session_row.get('status') not in allowed_statuses[session_type]:
            return jsonify({'error': 'This session is no longer available for invites.'}), 409
        if session_row.get('player_id') and session_row.get('player_id') != student_id:
            return jsonify({'error': 'Another student already has access to this session.'}), 409

        connected = (
            client.table('coach_student_connections')
            .select('id')
            .eq('coach_id', coach_id)
            .eq('student_id', student_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        if not connected:
            return jsonify({'error': 'This student is not connected to your coach account.'}), 403

        active_invites = (
            client.table('session_invites')
            .select('id, student_id, status, session_id, session_type, coach_id')
            .eq('session_id', session_id)
            .eq('session_type', session_type)
            .in_('status', ['pending', 'accepted'])
            .limit(1)
            .execute()
            .data
            or []
        )
        if active_invites:
            active = active_invites[0]
            if active.get('student_id') == student_id:
                return jsonify({'invite': active}), 200
            return jsonify({
                'error': 'This session already has a pending or accepted student invite.'
            }), 409

        existing_rows = (
            client.table('session_invites')
            .select('id')
            .eq('session_id', session_id)
            .eq('player_id', student_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        now = datetime.now(timezone.utc).isoformat()
        invite_fields = {
            'player_id': student_id,
            'student_id': student_id,
            'coach_id': coach_id,
            'session_type': session_type,
            'status': 'pending',
            'invited_at': now,
            'responded_at': None,
            'updated_at': now,
        }
        if existing_rows:
            result = (
                client.table('session_invites')
                .update(invite_fields)
                .eq('id', existing_rows[0]['id'])
                .select('id, session_id, session_type, coach_id, student_id, status, created_at, updated_at')
                .execute()
            )
            invite = (result.data or [None])[0]
        else:
            invite_fields.update({
                'session_id': session_id,
                'created_at': now,
            })
            result = (
                client.table('session_invites')
                .insert(invite_fields)
                .select('id, session_id, session_type, coach_id, student_id, status, created_at, updated_at')
                .execute()
            )
            invite = (result.data or [None])[0]
        if not invite:
            return jsonify({'error': 'Could not create the session invite.'}), 500
        return jsonify({'invite': invite}), 201
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, 'code', None) == '23505' or '23505' in str(exc):
            return jsonify({
                'error': 'This session already has a pending or accepted student invite.'
            }), 409
        app.logger.exception(
            'Connected-student invite creation failed for coach=%s session=%s student=%s',
            coach_id,
            session_id,
            student_id,
        )
        return jsonify({'error': f'Could not create the session invite: {exc}'}), 500


@app.delete('/api/sessions/<session_id>/invite/<invite_id>')
def revoke_connected_student_session_invite(session_id: str, invite_id: str):
    validate_session_id(session_id)
    if not UUID_PATTERN.fullmatch(invite_id):
        return jsonify({'error': 'Invalid invite id.'}), 400
    try:
        client = get_supabase()
    except RuntimeError:
        app.logger.exception('Connected-student invite service is unavailable')
        return jsonify({'error': 'Session invites are unavailable.'}), 503

    coach_id, auth_error = authenticated_connection_user(client, 'coach')
    if auth_error:
        return auth_error

    try:
        session_rows = (
            client.table('sessions')
            .select('id, coach_id, session_type')
            .eq('id', session_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        session_row = session_rows[0] if session_rows else None
        if not session_row or session_row.get('coach_id') != coach_id:
            return jsonify({'error': 'Session not found or not owned by this coach.'}), 404
        if session_row.get('session_type') not in CONNECTED_SESSION_TYPES.values():
            return jsonify({'error': 'This session type does not support connected-student invites.'}), 409

        now = datetime.now(timezone.utc).isoformat()
        result = (
            client.table('session_invites')
            .update({
                'status': 'revoked',
                'responded_at': now,
                'updated_at': now,
            })
            .eq('id', invite_id)
            .eq('session_id', session_id)
            .eq('coach_id', coach_id)
            .eq('status', 'pending')
            .in_('session_type', list(CONNECTED_SESSION_TYPES))
            .select('id, status')
            .execute()
        )
        if result.data:
            return jsonify({'invite': result.data[0]}), 200

        invite_rows = (
            client.table('session_invites')
            .select('status')
            .eq('id', invite_id)
            .eq('session_id', session_id)
            .eq('coach_id', coach_id)
            .in_('session_type', list(CONNECTED_SESSION_TYPES))
            .limit(1)
            .execute()
            .data
            or []
        )
        if invite_rows and invite_rows[0].get('status') == 'accepted':
            return jsonify({'error': 'An accepted invite cannot be canceled.'}), 409
        return jsonify({'error': 'Pending invite not found.'}), 404
    except Exception as exc:  # noqa: BLE001
        app.logger.exception(
            'Connected-student invite revoke failed for coach=%s session=%s invite=%s',
            coach_id,
            session_id,
            invite_id,
        )
        return jsonify({'error': f'Could not cancel the session invite: {exc}'}), 500


@app.get('/api/student/session-invites')
def list_connected_session_invites_for_student():
    try:
        client = get_supabase()
    except RuntimeError:
        app.logger.exception('Connected-student invite service is unavailable')
        return jsonify({'error': 'Session invites are unavailable.'}), 503

    student_id, auth_error = authenticated_connection_user(client, 'player')
    if auth_error:
        return auth_error

    try:
        invite_rows = (
            client.table('session_invites')
            .select('id, session_id, session_type, coach_id, student_id, status, created_at')
            .eq('student_id', student_id)
            .eq('status', 'pending')
            .in_('session_type', list(CONNECTED_SESSION_TYPES))
            .order('created_at', desc=True)
            .execute()
            .data
            or []
        )
        if not invite_rows:
            return jsonify({'invites': []}), 200

        session_ids = list({str(invite['session_id']) for invite in invite_rows})
        coach_ids = list({str(invite['coach_id']) for invite in invite_rows})
        sessions = (
            client.table('sessions')
            .select('id, session_type, status, created_at, video_url, youtube_video_id')
            .in_('id', session_ids)
            .execute()
            .data
            or []
        )
        coaches = (
            client.table('profiles')
            .select('id, display_name')
            .in_('id', coach_ids)
            .execute()
            .data
            or []
        )
        session_by_id = {str(session['id']): session for session in sessions}
        coach_by_id = {str(coach['id']): coach for coach in coaches}
        invites = []
        for invite in invite_rows:
            session_id = str(invite['session_id'])
            session = session_by_id.get(session_id)
            coach = coach_by_id.get(str(invite['coach_id']), {})
            session_type = invite['session_type']
            if not session:
                continue
            invites.append({
                'id': invite['id'],
                'session_id': session_id,
                'session_type': session_type,
                'coach_id': invite['coach_id'],
                'coach_name': (coach.get('display_name') or '').strip() or 'Coach',
                'coach_avatar_url': None,
                'session_title': CONNECTED_SESSION_TITLES[session_type],
                'session_metadata': {
                    'status': session.get('status'),
                    'created_at': session.get('created_at'),
                    'has_video': bool(session.get('video_url') or session.get('youtube_video_id')),
                },
            })
        return jsonify({'invites': invites}), 200
    except Exception as exc:  # noqa: BLE001
        app.logger.exception(
            'Connected session invites load failed for student=%s',
            student_id,
        )
        return jsonify({'error': f'Could not load session invites: {exc}'}), 500


@app.post('/api/student/session-invites/<invite_id>/respond')
def respond_to_connected_session_invite(invite_id: str):
    if not UUID_PATTERN.fullmatch(invite_id):
        return jsonify({'error': 'Invalid invite id.'}), 400
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or body.get('action') not in ('accept', 'decline'):
        return jsonify({'error': 'Choose accept or decline.'}), 400

    try:
        client = get_supabase()
    except RuntimeError:
        app.logger.exception('Connected-student invite service is unavailable')
        return jsonify({'error': 'Session invites are unavailable.'}), 503

    student_id, auth_error = authenticated_connection_user(client, 'player')
    if auth_error:
        return auth_error

    try:
        result = client.rpc(
            'respond_connected_session_invite',
            {
                'p_invite_id': invite_id,
                'p_student_id': student_id,
                'p_action': body['action'],
            },
        ).execute()
        response = result.data
        if isinstance(response, list):
            response = response[0] if response else None
        if not isinstance(response, dict):
            raise RuntimeError('Session invite response was empty.')

        status = response.get('status')
        if status == 'not_found':
            return jsonify({'error': 'Pending invite not found.'}), 404
        if status == 'already_responded':
            return jsonify({'error': 'This invite has already been answered.'}), 409
        if status == 'session_unavailable':
            return jsonify({'error': 'This session is no longer available.'}), 409
        if status == 'session_already_claimed':
            return jsonify({'error': 'Another student already has access to this session.'}), 409
        if status not in ('accepted', 'declined'):
            return jsonify({'error': 'Could not respond to this invite.'}), 500

        if status == 'declined':
            return jsonify({'status': 'declined'}), 200
        session_id = str(response['session_id'])
        target_route = (
            f'/upload/{session_id}'
            if (
                response['session_type'] == 'live'
                and response.get('session_status') in ('uploading', 'awaiting_coach_accept')
            )
            else f'/session/{session_id}/watch'
        )
        return jsonify({
            'status': 'accepted',
            'session_id': session_id,
            'route': target_route,
        }), 200
    except Exception as exc:  # noqa: BLE001
        app.logger.exception(
            'Connected session invite response failed for student=%s invite=%s',
            student_id,
            invite_id,
        )
        return jsonify({'error': f'Could not respond to this invite: {exc}'}), 500


@app.post('/api/sessions/expire-paused')
def expire_paused_solo_sessions():
    """Delete expired unfinished Record sessions for the authenticated coach."""
    client = get_supabase()
    user_id = authenticated_user_id(client)
    if not user_id:
        return jsonify({'error': 'Authentication required'}), 401

    try:
        deleted = cleanup_expired_record_sessions(client, user_id)
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Expired Record session cleanup failed for coach=%s', user_id)
        return jsonify({'error': f'Expired session cleanup failed: {exc}'}), 500

    return jsonify({'deleted_count': deleted}), 200


@app.delete('/api/sessions/<session_id>/dismiss-expired-ready')
def dismiss_expired_ready_solo_session(session_id: str):
    """Dismiss one expired, unstarted student-upload session owned by the coach."""
    validate_session_id(session_id)
    client = get_supabase()
    user_id = authenticated_user_id(client)
    if not user_id:
        return jsonify({'error': 'Authentication required'}), 401

    try:
        rows = (
            client.table('sessions')
            .select(
                'id, coach_id, player_id, '
                'coach:profiles!coach_id(display_name)'
            )
            .eq('id', session_id)
            .eq('coach_id', user_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        row = rows[0] if rows else None
        cutoff = datetime.now(timezone.utc) - timedelta(hours=EXPIRY_HOURS)
        result, status = delete_owned_solo_session(
            client,
            session_id,
            user_id,
            unready_only=False,
            expired_before=cutoff,
            expired_before_inclusive=True,
        )
        if status >= 500:
            return result, status

        deleted = result.get_json().get('deleted') is True
        if not deleted:
            still_exists = (
                client.table('sessions')
                .select('coach_id')
                .eq('id', session_id)
                .limit(1)
                .execute()
                .data
                or []
            )
            if still_exists:
                if still_exists[0].get('coach_id') != user_id:
                    return jsonify({'error': 'Session not found or not owned by this coach.'}), 404
                return jsonify({'error': "This session can't be dismissed."}), 409

        if deleted and row and row.get('player_id'):
            coach_profile = row.get('coach')
            if isinstance(coach_profile, list):
                coach_profile = coach_profile[0] if coach_profile else None
            coach_name = (
                coach_profile.get('display_name', '').strip()
                if isinstance(coach_profile, dict)
                and isinstance(coach_profile.get('display_name'), str)
                else ''
            ) or 'Your coach'
            try:
                client.table('notifications').insert({
                    'user_id': row['player_id'],
                    'type': 'solo_session_expired',
                    'payload': {'coach_name': coach_name},
                }).execute()
            except Exception:
                app.logger.exception(
                    'Expired solo session notification failed for player=%s session=%s',
                    row['player_id'],
                    session_id,
                )

        for notification_type in ('solo_upload_ready', 'solo_session_expiring'):
            client.table('notifications').update({
                'read_at': datetime.now(timezone.utc).isoformat(),
            }).eq(
                'user_id', user_id
            ).eq(
                'type', notification_type
            ).contains(
                'payload', {'session_id': session_id}
            ).execute()
    except Exception as exc:  # noqa: BLE001
        app.logger.exception(
            'Expired Ready session dismissal failed for coach=%s session=%s',
            user_id,
            session_id,
        )
        return jsonify({'error': f'Could not dismiss this session: {exc}'}), 500

    return jsonify({'deleted': True}), 200


@app.delete('/api/sessions/<session_id>/discard-paused')
def discard_paused_solo_session(session_id: str):
    """Delete one unfinished paused Record session owned by the authenticated coach."""
    validate_session_id(session_id)
    client = get_supabase()
    user_id = authenticated_user_id(client)
    if not user_id:
        return jsonify({'error': 'Authentication required'}), 401

    try:
        rows = (
            client.table('sessions')
            .select('id, coach_id, session_type, status, review_state, video_url, narration_video_url')
            .eq('id', session_id)
            .eq('coach_id', user_id)
            .eq('session_type', 'solo_recording')
            .eq('status', 'live')
            .filter('review_state->>pauseUsed', 'eq', 'true')
            .filter('review_state->>sessionPaused', 'eq', 'true')
            .limit(1)
            .execute()
            .data
            or []
        )
        if not rows:
            return jsonify({'error': 'Paused Record session not found'}), 404

        row = rows[0]
        state = row.get('review_state') or {}
        if state.get('continueLaterSavedAt'):
            return jsonify({
                'error': "This session was saved for later and can't be discarded."
            }), 409
        if state.get('endedAt') or state.get('sessionPaused') is not True:
            return jsonify({'error': 'Only unfinished paused Record sessions can be discarded'}), 409

        explanations = (
            client.table('explanations')
            .select('audio_url')
            .eq('session_id', session_id)
            .execute()
            .data
            or []
        )
        gameplay_paths = {
            path
            for url in (row.get('video_url'), row.get('narration_video_url'))
            if (path := storage_object_path(url, GAMEPLAY_VIDEOS_BUCKET))
        }
        explanation_paths = {
            path
            for explanation in explanations
            if (path := storage_object_path(
                explanation.get('audio_url'),
                EXPLANATION_AUDIO_BUCKET,
            ))
        }
        deleted = client.rpc(
            'discard_paused_solo_record_session',
            {'p_session_id': session_id, 'p_coach_id': user_id},
        ).execute().data
        if deleted is not True:
            return jsonify({'error': 'Paused Record session not found'}), 404

        cleanup_session_upload_storage(
            client,
            session_id,
            gameplay_paths=gameplay_paths,
            explanation_paths=explanation_paths,
        )
    except Exception as exc:  # noqa: BLE001
        app.logger.exception(
            'Paused Record session discard failed for coach=%s session=%s',
            user_id,
            session_id,
        )
        return jsonify({'error': f'Could not discard paused Record session: {exc}'}), 500

    return jsonify({'deleted': True}), 200


@app.get('/api/cron/expire-paused-sessions')
def cron_expire_paused_solo_sessions():
    """Scheduled cleanup; only sessions already past their stored deadline qualify."""
    cron_secret = os.environ.get('CRON_SECRET', '')
    if not cron_secret or not hmac.compare_digest(
        request.headers.get('Authorization', ''),
        f'Bearer {cron_secret}',
    ):
        return jsonify({'error': 'Authentication required'}), 401
    try:
        client = get_supabase()
        deleted = cleanup_expired_record_sessions(client)
        abandoned_uploads = cleanup_abandoned_r2_multipart_uploads(client)
        replay_jobs.cleanup_source_uploads(client)
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Scheduled session and R2 multipart cleanup failed')
        return jsonify({'error': f'Scheduled cleanup failed: {exc}'}), 500
    return jsonify({
        'deleted_count': deleted,
        'aborted_r2_upload_count': abandoned_uploads,
    }), 200


@app.post('/internal/discard-expired-solo-sessions')
def discard_expired_solo_sessions():
    cron_secret = os.environ.get('CRON_SECRET', '')
    supplied_secret = request.headers.get('X-Cron-Secret', '')
    if not cron_secret or not hmac.compare_digest(supplied_secret, cron_secret):
        return jsonify({'error': 'Authentication required'}), 401

    dry_run_value = request.args.get('dry_run', 'true').strip().lower()
    if dry_run_value not in ('true', 'false'):
        return jsonify({'error': 'dry_run must be true or false'}), 400
    dry_run = dry_run_value == 'true'
    client = get_supabase()
    cutoff = datetime.now(timezone.utc) - timedelta(hours=EXPIRY_HOURS)
    eligible = list_solo_sessions_for_expiry(client, uploaded_before=cutoff)

    if dry_run:
        return jsonify({
            'dry_run': True,
            'eligible_count': len(eligible),
            'sessions': [
                {'id': row['id'], 'video_uploaded_at': row['video_uploaded_at']}
                for row in eligible
            ],
        }), 200

    deleted_count = 0
    failed_count = 0
    for row in eligible:
        session_id = str(row['id'])
        notification_id = None
        try:
            coach_profile = row.get('coach')
            if isinstance(coach_profile, list):
                coach_profile = coach_profile[0] if coach_profile else None
            coach_name = (
                coach_profile.get('display_name', '').strip()
                if isinstance(coach_profile, dict)
                and isinstance(coach_profile.get('display_name'), str)
                else ''
            ) or 'Your coach'
            try:
                notification = (
                    client.table('notifications')
                    .insert({
                        'user_id': row['player_id'],
                        'type': 'solo_session_expired',
                        'payload': {'coach_name': coach_name},
                    })
                    .select('id')
                    .single()
                    .execute()
                )
                notification_id = (notification.data or {}).get('id')
            except Exception:
                app.logger.exception(
                    'Expired solo session notification failed for player=%s session=%s',
                    row.get('player_id'),
                    session_id,
                )

            result = delete_owned_solo_session(
                client,
                session_id,
                str(row['coach_id']),
                unready_only=False,
                expired_before=cutoff,
            )
            response, status = result
            if status >= 500:
                failed_count += 1
            elif response.get_json().get('deleted') is True:
                deleted_count += 1
            elif notification_id:
                client.table('notifications').delete().eq('id', notification_id).execute()
        except Exception:
            failed_count += 1
            app.logger.exception('Expired solo session discard failed for session=%s', session_id)

    return jsonify({
        'dry_run': False,
        'deleted_count': deleted_count,
        'failed_count': failed_count,
    }), 200


def list_solo_sessions_for_expiry(
    client: Client,
    uploaded_after: Optional[datetime] = None,
    uploaded_before: Optional[datetime] = None,
    uploaded_before_inclusive: bool = False,
) -> List[Dict[str, Any]]:
    """Return up to 50 unstarted Ready student-upload sessions in an upload-time window."""
    eligible: List[Dict[str, Any]] = []
    offset = 0
    page_size = 200
    while len(eligible) < 50:
        query = (
            client.table('sessions')
            .select(
                'id, coach_id, player_id, video_url, video_uploaded_at, review_state, '
                'student_upload_requested, session_type, status, '
                'coach:profiles!coach_id(display_name), player:profiles!player_id(display_name)'
            )
            .eq('session_type', 'solo_recording')
            .eq('student_upload_requested', True)
            .eq('status', 'live')
            .not_.is_('video_url', 'null')
            .neq('video_url', '')
            .not_.is_('player_id', 'null')
            .not_.is_('video_uploaded_at', 'null')
        )
        if uploaded_after is not None:
            query = query.gt('video_uploaded_at', uploaded_after.isoformat())
        if uploaded_before is not None:
            before_value = uploaded_before.isoformat()
            query = (
                query.lte('video_uploaded_at', before_value)
                if uploaded_before_inclusive
                else query.lt('video_uploaded_at', before_value)
            )
        rows = (
            query.range(offset, offset + page_size - 1)
            .execute()
            .data
            or []
        )
        for row in rows:
            if (row.get('review_state') or {}).get('startedAt') not in (None, ''):
                continue
            eligible.append(row)
            if len(eligible) == 50:
                break
        if len(rows) < page_size:
            break
        offset += page_size
    return eligible


@app.post('/internal/warn-expiring-solo-sessions')
def warn_expiring_solo_sessions():
    cron_secret = os.environ.get('CRON_SECRET', '')
    supplied_secret = request.headers.get('X-Cron-Secret', '')
    if not cron_secret or not hmac.compare_digest(supplied_secret, cron_secret):
        return jsonify({'error': 'Authentication required'}), 401

    dry_run_value = request.args.get('dry_run', 'true').strip().lower()
    if dry_run_value not in ('true', 'false'):
        return jsonify({'error': 'dry_run must be true or false'}), 400
    dry_run = dry_run_value == 'true'
    client = get_supabase()
    now = datetime.now(timezone.utc)
    warning_window_start = now - timedelta(hours=EXPIRY_HOURS)
    warning_window_end = now - timedelta(hours=EXPIRY_HOURS - WARN_HOURS)
    eligible = list_solo_sessions_for_expiry(
        client,
        uploaded_after=warning_window_start,
        uploaded_before=warning_window_end,
        uploaded_before_inclusive=True,
    )

    warned_count = 0
    failed_count = 0
    eligible_ids = []
    for row in eligible:
        session_id = str(row['id'])
        try:
            existing = (
                client.table('notifications')
                .select('id')
                .eq('type', 'solo_session_expiring')
                .contains('payload', {'session_id': session_id})
                .limit(1)
                .execute()
                .data
                or []
            )
            if existing:
                continue
            eligible_ids.append(session_id)
            if dry_run:
                continue

            uploaded_at = datetime.fromisoformat(
                str(row['video_uploaded_at']).replace('Z', '+00:00')
            )
            if uploaded_at.tzinfo is None:
                uploaded_at = uploaded_at.replace(tzinfo=timezone.utc)
            hours_left = max(
                1,
                math.ceil(
                    (
                        uploaded_at
                        + timedelta(hours=EXPIRY_HOURS)
                        - now
                    ).total_seconds()
                    / 3600
                ),
            )
            player_profile = row.get('player')
            if isinstance(player_profile, list):
                player_profile = player_profile[0] if player_profile else None
            student_name = (
                player_profile.get('display_name', '').strip()
                if isinstance(player_profile, dict)
                and isinstance(player_profile.get('display_name'), str)
                else ''
            ) or 'Student'
            client.table('notifications').insert({
                'user_id': row['coach_id'],
                'type': 'solo_session_expiring',
                'payload': {
                    'session_id': session_id,
                    'student_name': student_name,
                    'hours_left': hours_left,
                },
            }).execute()
            warned_count += 1
        except Exception:
            failed_count += 1
            app.logger.exception(
                'Expiring solo session notification failed for session=%s',
                session_id,
            )

    if dry_run:
        return jsonify({
            'dry_run': True,
            'eligible_count': len(eligible_ids),
            'session_ids': eligible_ids,
        }), 200
    return jsonify({
        'dry_run': False,
        'warned_count': warned_count,
        'failed_count': failed_count,
    }), 200


@app.post('/internal/expire-saved-solo-sessions')
def expire_saved_solo_sessions():
    cron_secret = os.environ.get('CRON_SECRET', '')
    supplied_secret = request.headers.get('X-Cron-Secret', '')
    if not cron_secret or not hmac.compare_digest(supplied_secret, cron_secret):
        return jsonify({'error': 'Authentication required'}), 401

    dry_run_value = request.args.get('dry_run', 'true').strip().lower()
    if dry_run_value not in ('true', 'false'):
        return jsonify({'error': 'dry_run must be true or false'}), 400
    dry_run = dry_run_value == 'true'
    client = get_supabase()
    now = datetime.now(timezone.utc)

    eligible = []
    offset = 0
    page_size = 200
    while len(eligible) < 50:
        rows = (
            client.table('sessions')
            .select(
                'id, status, session_type, review_state, video_url, narration_video_url, '
                'duration_seconds'
            )
            .eq('session_type', 'solo_recording')
            .filter('review_state->>sessionPaused', 'eq', 'true')
            .not_.is_('narration_video_url', 'null')
            .neq('narration_video_url', '')
            .range(offset, offset + page_size - 1)
            .execute()
            .data
            or []
        )
        for row in rows:
            state = row.get('review_state') or {}
            deadline = state.get('pauseExpiresAt')
            if (
                state.get('sessionPaused') is not True
                or not state.get('continueLaterSavedAt')
                or not row.get('narration_video_url')
                or state.get('continuedTo')
                or state.get('endedAt')
                or not deadline
            ):
                continue
            try:
                expires_at = datetime.fromisoformat(str(deadline).replace('Z', '+00:00'))
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                app.logger.warning(
                    'Invalid saved solo session expiry for session=%s',
                    row.get('id'),
                )
                continue
            if expires_at <= now:
                eligible.append(row)
                if len(eligible) == 50:
                    break
        if len(rows) < page_size:
            break
        offset += page_size

    if dry_run:
        return jsonify({
            'dry_run': True,
            'eligible_count': len(eligible),
            'session_ids': [str(row['id']) for row in eligible],
        }), 200

    expired_count = 0
    failed_count = 0
    cleanup_failed_count = 0
    for row in eligible:
        session_id = str(row['id'])
        state = dict(row.get('review_state') or {})
        deadline = str(state['pauseExpiresAt'])
        marker = str(state['continueLaterSavedAt'])
        try:
            duration_seconds = max(0.0, float(state.get('durationSeconds') or 0))
            finished_at = now.isoformat()
            finished_state = {
                **state,
                'sessionPaused': False,
                'playing': False,
                'endedAt': finished_at,
                'durationSeconds': duration_seconds,
            }
            update_query = (
                client.table('sessions')
                .update({
                    'status': 'reviewing',
                    'review_state': finished_state,
                    'duration_seconds': max(0, math.floor(duration_seconds)),
                })
                .eq('id', session_id)
                .eq('session_type', 'solo_recording')
                .eq('status', row['status'])
                .eq('narration_video_url', row['narration_video_url'])
                .filter('review_state->>sessionPaused', 'eq', 'true')
                .filter('review_state->>continueLaterSavedAt', 'eq', marker)
                .filter('review_state->>pauseExpiresAt', 'eq', deadline)
            )
            for field in ('continuedTo', 'endedAt'):
                if state.get(field) is None:
                    update_query = update_query.filter(
                        f'review_state->>{field}',
                        'is',
                        'null',
                    )
                else:
                    update_query = update_query.filter(
                        f'review_state->>{field}',
                        'eq',
                        '',
                    )
            update = update_query.select('id').execute()
            if not update.data:
                continue
            expired_count += 1
        except Exception:
            failed_count += 1
            app.logger.exception(
                'Saved solo session expiry update failed for session=%s',
                session_id,
            )
            continue

        try:
            gameplay_path = storage_object_path(
                row.get('video_url'),
                GAMEPLAY_VIDEOS_BUCKET,
            )
            if gameplay_path:
                referenced = referenced_gameplay_object_paths(client, {gameplay_path})
                if gameplay_path not in referenced:
                    client.storage.from_(GAMEPLAY_VIDEOS_BUCKET).remove([gameplay_path])
                else:
                    app.logger.info(
                        'Preserving gameplay video still referenced by session=%s',
                        session_id,
                    )
        except Exception:
            cleanup_failed_count += 1
            app.logger.exception(
                'Saved solo session gameplay cleanup failed for session=%s',
                session_id,
            )

    return jsonify({
        'dry_run': False,
        'expired_count': expired_count,
        'failed_count': failed_count,
        'cleanup_failed_count': cleanup_failed_count,
    }), 200


@app.delete('/api/sessions/<session_id>/cancel-unready')
def cancel_unready_solo_session(session_id: str):
    """Cancel an Un-Ready student-upload solo session owned by the coach."""
    validate_session_id(session_id)
    client = get_supabase()
    coach_id = authenticated_user_id(client)
    if not coach_id:
        return jsonify({'error': 'Authentication required'}), 401

    try:
        return delete_owned_solo_session(
            client,
            session_id,
            coach_id,
            unready_only=True,
        )
    except Exception as exc:  # noqa: BLE001
        app.logger.exception(
            'Un-Ready solo session cancellation failed for coach=%s session=%s',
            coach_id,
            session_id,
        )
        return jsonify({'error': f'Could not cancel session: {exc}'}), 500


@app.delete('/api/sessions/<session_id>/cancel')
def cancel_live_solo_session(session_id: str):
    """Cancel an active solo session, or a Ready upload when given a reason."""
    validate_session_id(session_id)
    client = get_supabase()
    coach_id = authenticated_user_id(client)
    if not coach_id:
        return jsonify({'error': 'Authentication required'}), 401

    body = request.get_json(silent=True) or {}
    ready_cancel = isinstance(body, dict) and 'reason' in body
    reason = body.get('reason') if ready_cancel else None
    if ready_cancel:
        if not isinstance(reason, str):
            return jsonify({'error': 'Reason must be between 1 and 300 characters.'}), 400
        reason = reason.strip()
        if not 1 <= len(reason) <= 300:
            return jsonify({'error': 'Reason must be between 1 and 300 characters.'}), 400

    try:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=EXPIRY_HOURS)
        response, status = delete_owned_solo_session(
            client,
            session_id,
            coach_id,
            unready_only=False,
            ready_cancel=ready_cancel,
            ready_cancel_cutoff=cutoff if ready_cancel else None,
        )
        if not ready_cancel or status != 200 or response.get_json().get('deleted') is not True:
            return response, status

        player_id = response.get_json().get('player_id')
        notified = False
        if player_id:
            coach_name = 'Your coach'
            try:
                coach_profile = (
                    client.table('profiles')
                    .select('display_name')
                    .eq('id', coach_id)
                    .maybe_single()
                    .execute()
                    .data
                )
                if isinstance(coach_profile, dict):
                    coach_name = (coach_profile.get('display_name') or '').strip() or coach_name
            except Exception:
                app.logger.exception(
                    'Ready solo cancellation coach name lookup failed for coach=%s session=%s',
                    coach_id,
                    session_id,
                )

            try:
                client.table('notifications').insert({
                    'user_id': player_id,
                    'type': 'solo_session_cancelled',
                    'payload': {'coach_name': coach_name, 'reason': reason},
                }).execute()
                notified = True
            except Exception:
                app.logger.exception(
                    'Ready solo cancellation notification failed for player=%s session=%s',
                    player_id,
                    session_id,
                )

        for notification_type in ('solo_upload_ready', 'solo_session_expiring'):
            try:
                client.table('notifications').update({
                    'read_at': datetime.now(timezone.utc).isoformat(),
                }).eq(
                    'user_id', coach_id
                ).eq(
                    'type', notification_type
                ).contains(
                    'payload', {'session_id': session_id}
                ).execute()
            except Exception:
                app.logger.exception(
                    'Ready solo cancellation coach notification read failed for coach=%s session=%s type=%s',
                    coach_id,
                    session_id,
                    notification_type,
                )

        return jsonify({'deleted': True, 'notified': notified}), 200
    except Exception as exc:  # noqa: BLE001
        app.logger.exception(
            'Solo session cancellation failed for coach=%s session=%s',
            coach_id,
            session_id,
        )
        return jsonify({'error': f'Could not cancel session: {exc}'}), 500


@app.get('/api/sessions/<session_id>/upload/status')
def upload_link_status(session_id: str):
    """Check whether a shared upload link still points to an accepting session."""
    validate_session_id(session_id)
    problem = upload_link_problem(session_id)
    if problem:
        return problem
    return jsonify({'active': True}), 200


@app.post('/api/sessions/<session_id>/upload')
def upload_video(session_id: str):
    validate_session_id(session_id)
    problem = upload_link_problem(session_id)
    if problem:
        return problem

    if 'file' not in request.files:
        return jsonify({'error': 'No file part'}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': 'No selected file'}), 400

    original_name = secure_filename(file.filename)
    extension = Path(original_name).suffix.lower()
    safe_filename = f'{uuid.uuid4().hex}{extension}'
    object_path = f'{session_id}/{safe_filename}'
    content_type = (
        (file.mimetype or '').strip()
        or guess_content_type(safe_filename, 'application/octet-stream', VIDEO_CONTENT_TYPES)
    )

    problem = confirm_guest_upload_share(session_id)
    if problem:
        return problem

    try:
        public_url = upload_to_storage(
            bucket=GAMEPLAY_VIDEOS_BUCKET,
            object_path=object_path,
            file=file,
            content_type=content_type,
        )
        problem = upload_link_problem(session_id)
        if problem:
            get_supabase().storage.from_(GAMEPLAY_VIDEOS_BUCKET).remove([object_path])
            return problem
    except RuntimeError as exc:
        problem = upload_link_problem(session_id)
        if problem:
            get_supabase().storage.from_(GAMEPLAY_VIDEOS_BUCKET).remove([object_path])
            return problem
        app.logger.exception('Supabase config/upload error for video session=%s', session_id)
        return jsonify({'error': str(exc)}), 503
    except Exception as exc:  # noqa: BLE001
        problem = upload_link_problem(session_id)
        if problem:
            get_supabase().storage.from_(GAMEPLAY_VIDEOS_BUCKET).remove([object_path])
            return problem
        app.logger.exception('Gameplay video upload failed for session=%s', session_id)
        return jsonify({'error': f'Upload failed: {exc}'}), 502

    return jsonify({
        'message': 'File uploaded successfully',
        'filename': safe_filename,
        'url': public_url,
        'video_url': public_url,
    }), 201


@app.post('/api/gameplay-submissions/<upload_ref>/upload/init')
def init_gameplay_submission_upload(upload_ref: str):
    """Initialize an authenticated student's resumable gameplay submission."""
    if not re.fullmatch(r'[0-9a-f]{32}', upload_ref):
        return jsonify({'error': 'Invalid upload reference'}), 400
    client, student_id, problem = gameplay_submission_student_context()
    if problem:
        return problem

    body = request.get_json(silent=True) or {}
    coach_id = str(body.get('coach_id') or '').strip()
    gameplay_id = str(body.get('gameplay_id') or '').strip().lower()
    source_path = str(body.get('source_path') or '')
    if not UUID_PATTERN.fullmatch(coach_id):
        return jsonify({'error': 'A valid coach_id is required'}), 400
    if not re.fullmatch(r'[0-9a-f]{64}', gameplay_id):
        return jsonify({'error': 'Invalid gameplay identifier'}), 400
    try:
        file_size = int(body.get('size') or 0)
        last_modified = int(body.get('last_modified'))
    except (TypeError, ValueError):
        return jsonify({'error': 'Invalid file metadata'}), 400
    if file_size <= 0 or last_modified < 0:
        return jsonify({'error': 'Invalid file metadata'}), 400
    try:
        expected_gameplay_id = gameplay_source_identifier(source_path, file_size, last_modified)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if not hmac.compare_digest(gameplay_id, expected_gameplay_id):
        return jsonify({'error': 'Gameplay identifier does not match the file metadata'}), 400

    problem = gameplay_submission_connection_problem(client, coach_id, student_id)
    if problem:
        return problem

    try:
        existing = (
            client.table('gameplay_submissions')
            .select('id')
            .eq('student_id', student_id)
            .eq('coach_id', coach_id)
            .eq('gameplay_id', gameplay_id)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception:  # noqa: BLE001
        app.logger.exception('Could not check duplicate gameplay submission')
        return jsonify({'error': 'Could not check whether this gameplay was already sent.'}), 503
    if existing:
        return jsonify({'error': 'This gameplay has already been sent to this coach.'}), 409

    original_filename = str(body.get('filename') or '').strip()
    filename = original_filename.replace('\\', '/').rsplit('/', 1)[-1]
    extension = Path(filename).suffix.lower()
    if (
        not filename
        or len(filename) > 255
        or any(ord(char) < 32 for char in filename)
        or extension not in VIDEO_CONTENT_TYPES
    ):
        return jsonify({'error': 'Choose a supported video file.'}), 400
    content_type = VIDEO_CONTENT_TYPES[extension]
    duration_value = body.get('duration_seconds')
    try:
        duration_seconds = None if duration_value is None else float(duration_value)
    except (TypeError, ValueError):
        return jsonify({'error': 'Invalid video duration'}), 400
    if duration_seconds is not None and (not math.isfinite(duration_seconds) or duration_seconds < 0):
        return jsonify({'error': 'Invalid video duration'}), 400
    if duration_seconds == 0:
        duration_seconds = None

    chunk_size = int(body.get('chunk_size') or CHUNK_SIZE_DEFAULT)
    chunk_size = max(256 * 1024, min(chunk_size, 8 * 1024 * 1024))
    total_chunks = (file_size + chunk_size - 1) // chunk_size
    upload_id = uuid.uuid4().hex
    meta = {
        'upload_id': upload_id,
        'upload_ref': upload_ref,
        'student_id': student_id,
        'coach_id': coach_id,
        'gameplay_id': gameplay_id,
        'filename': filename,
        'size': file_size,
        'content_type': content_type,
        'duration_seconds': duration_seconds,
        'chunk_size': chunk_size,
        'total_chunks': total_chunks,
        'received': [],
        'created_at': time.time(),
    }
    try:
        write_chunk_meta(upload_ref, upload_id, meta)
    except RuntimeError as exc:
        app.logger.exception('Supabase config error initializing gameplay submission')
        return jsonify({'error': str(exc)}), 503
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Failed to initialize gameplay submission')
        return jsonify({'error': f'Could not start upload: {exc}'}), 502

    return jsonify({
        'upload_id': upload_id,
        'chunk_size': chunk_size,
        'total_chunks': total_chunks,
    }), 201


@app.put('/api/gameplay-submissions/<upload_ref>/upload/chunk')
def upload_gameplay_submission_chunk(upload_ref: str):
    """Store one authenticated gameplay submission chunk."""
    if not re.fullmatch(r'[0-9a-f]{32}', upload_ref):
        return jsonify({'error': 'Invalid upload reference'}), 400
    client, student_id, problem = gameplay_submission_student_context()
    if problem:
        return problem
    upload_id = (request.args.get('upload_id') or request.headers.get('X-Upload-Id') or '').strip()
    if not re.fullmatch(r'[0-9a-f]{32}', upload_id):
        return jsonify({'error': 'upload_id is required'}), 400
    try:
        chunk_index = int(request.args.get('chunk_index', request.headers.get('X-Chunk-Index', '-1')))
    except (TypeError, ValueError):
        return jsonify({'error': 'Invalid chunk_index'}), 400

    try:
        meta = read_chunk_meta(upload_ref, upload_id)
    except Exception as exc:  # noqa: BLE001
        app.logger.info('Gameplay upload session unavailable ref=%s upload=%s: %s', upload_ref, upload_id, exc)
        return jsonify({'error': 'Upload session not found'}), 404
    if meta.get('upload_ref') != upload_ref or meta.get('upload_id') != upload_id:
        return jsonify({'error': 'Invalid upload session'}), 404
    problem = gameplay_submission_upload_owner_problem(client, student_id, meta)
    if problem:
        return problem
    if time.time() - float(meta.get('created_at') or 0) > CHUNK_UPLOAD_TTL_SEC:
        cleanup_chunk_upload(upload_ref, upload_id)
        return jsonify({'error': 'Upload session expired'}), 410

    total_chunks = int(meta.get('total_chunks') or 0)
    if chunk_index < 0 or chunk_index >= total_chunks:
        return jsonify({'error': 'chunk_index out of range'}), 400
    raw = request.get_data(cache=False, as_text=False)
    if not raw:
        return jsonify({'error': 'Empty chunk body'}), 400
    try:
        upload_bytes_to_storage(
            bucket=GAMEPLAY_VIDEOS_BUCKET,
            object_path=chunk_part_object_path(upload_ref, upload_id, chunk_index),
            file_bytes=raw,
            content_type='application/octet-stream',
            upsert=True,
        )
        received = set(meta.get('received') or [])
        received.add(chunk_index)
        meta['received'] = sorted(received)
        write_chunk_meta(upload_ref, upload_id, meta)
    except Exception as exc:  # noqa: BLE001
        app.logger.exception(
            'Failed to store gameplay submission chunk ref=%s upload=%s index=%s',
            upload_ref,
            upload_id,
            chunk_index,
        )
        return jsonify({'error': f'Chunk upload failed: {exc}'}), 502

    return jsonify({
        'ok': True,
        'chunk_index': chunk_index,
        'received_count': len(meta['received']),
        'total_chunks': total_chunks,
    }), 200


@app.post('/api/gameplay-submissions/<upload_ref>/upload/complete')
def complete_gameplay_submission_upload(upload_ref: str):
    """Publish a complete uploaded video and atomically create its delivery."""
    if not re.fullmatch(r'[0-9a-f]{32}', upload_ref):
        return jsonify({'error': 'Invalid upload reference'}), 400
    client, student_id, problem = gameplay_submission_student_context()
    if problem:
        return problem
    body = request.get_json(silent=True) or {}
    upload_id = str(body.get('upload_id') or '').strip()
    if not re.fullmatch(r'[0-9a-f]{32}', upload_id):
        return jsonify({'error': 'upload_id is required'}), 400
    try:
        meta = read_chunk_meta(upload_ref, upload_id)
    except Exception as exc:  # noqa: BLE001
        app.logger.info('Gameplay upload session unavailable during completion ref=%s: %s', upload_ref, exc)
        return jsonify({'error': 'Upload session not found'}), 404
    if meta.get('upload_ref') != upload_ref or meta.get('upload_id') != upload_id:
        return jsonify({'error': 'Invalid upload session'}), 404
    problem = gameplay_submission_upload_owner_problem(client, student_id, meta)
    if problem:
        return problem

    if time.time() - float(meta.get('created_at') or 0) > CHUNK_UPLOAD_TTL_SEC:
        cleanup_chunk_upload(upload_ref, upload_id)
        return jsonify({'error': 'Upload session expired'}), 410

    total_chunks = int(meta.get('total_chunks') or 0)
    received = list_received_chunk_indexes(upload_ref, upload_id, total_chunks)
    missing = [index for index in range(total_chunks) if index not in set(received)]
    if missing:
        return jsonify({
            'error': 'Missing chunks',
            'missing': missing[:50],
            'missing_count': len(missing),
            'received_count': len(received),
            'total_chunks': total_chunks,
        }), 400

    expected_size = int(meta.get('size') or 0)
    tmp_path: Optional[Path] = None
    object_path = ''
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix='.partbin') as tmp:
            tmp_path = Path(tmp.name)
            total = 0
            for index in range(total_chunks):
                part = download_chunk_part(upload_ref, upload_id, index)
                tmp.write(part)
                total += len(part)
        if total != expected_size:
            return jsonify({
                'error': f'Assembled size mismatch (got {total}, expected {expected_size})',
            }), 400

        filename = str(meta.get('filename') or '')
        extension = Path(filename).suffix.lower()
        if extension not in VIDEO_CONTENT_TYPES:
            return jsonify({'error': 'Unsupported video file type'}), 400
        gameplay_id = str(meta.get('gameplay_id') or '')
        coach_id = str(meta.get('coach_id') or '')
        if not re.fullmatch(r'[0-9a-f]{64}', gameplay_id) or not UUID_PATTERN.fullmatch(coach_id):
            return jsonify({'error': 'Invalid gameplay submission metadata'}), 400
        object_path = f'{student_id}/{gameplay_id}{extension}'
        content_type = VIDEO_CONTENT_TYPES[extension]
        public_url = upload_bytes_to_storage(
            bucket=GAMEPLAY_VIDEOS_BUCKET,
            object_path=object_path,
            file_bytes=tmp_path.read_bytes(),
            content_type=content_type,
            upsert=True,
        )
        record = create_gameplay_submission_record(
            client,
            student_id=student_id,
            coach_id=coach_id,
            gameplay_id=gameplay_id,
            upload_ref=upload_ref,
            filename=filename,
            storage_path=object_path,
            content_type=content_type,
            file_size=expected_size,
            duration_seconds=meta.get('duration_seconds'),
        )

        status = record.get('status')
        if status == 'coach_not_connected':
            return jsonify({'error': 'You can only send gameplay to a connected coach.'}), 403
        if status != 'submitted':
            return jsonify({'error': 'Could not create this gameplay submission.'}), 409
        submission_id = record.get('submission_id')
        submitted_at = record.get('submitted_at')
        if not submission_id or not submitted_at:
            raise RuntimeError('The database did not return the saved submission.')
    except RuntimeError as exc:
        app.logger.exception('Gameplay submission completion configuration/database error')
        return jsonify({'error': str(exc)}), 503
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Gameplay submission upload failed ref=%s', upload_ref)
        return jsonify({'error': f'Upload failed: {exc}'}), 502
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    cleanup_chunk_upload(upload_ref, upload_id)
    return jsonify({
        'message': 'Gameplay submitted successfully',
        'submission_id': str(submission_id),
        'submitted_at': str(submitted_at),
        'filename': filename,
        'url': public_url,
        'video_url': public_url,
    }), 201


@app.delete('/api/gameplay-submissions/<upload_ref>/upload/<upload_id>')
def abort_gameplay_submission_upload(upload_ref: str, upload_id: str):
    if not re.fullmatch(r'[0-9a-f]{32}', upload_ref) or not re.fullmatch(r'[0-9a-f]{32}', upload_id):
        return jsonify({'error': 'Invalid upload reference'}), 400
    client, student_id, problem = gameplay_submission_student_context()
    if problem:
        return problem
    try:
        meta = read_chunk_meta(upload_ref, upload_id)
    except Exception:
        return jsonify({'ok': True}), 200
    if meta.get('student_id') != student_id or meta.get('upload_ref') != upload_ref:
        return jsonify({'error': 'This upload does not belong to your account.'}), 403
    cleanup_chunk_upload(upload_ref, upload_id)
    return jsonify({'ok': True}), 200


@app.post('/api/students/gameplay-submissions/link')
def link_existing_gameplay_submission():
    """Deliver an already uploaded gameplay asset to another connected coach."""
    client, student_id, problem = gameplay_submission_student_context()
    if problem:
        return problem
    body = request.get_json(silent=True) or {}
    coach_id = str(body.get('coach_id') or '').strip()
    gameplay_id = str(body.get('gameplay_id') or '').strip().lower()
    if not UUID_PATTERN.fullmatch(coach_id):
        return jsonify({'error': 'A valid coach_id is required'}), 400
    if not re.fullmatch(r'[0-9a-f]{64}', gameplay_id):
        return jsonify({'error': 'Invalid gameplay identifier'}), 400
    problem = gameplay_submission_connection_problem(client, coach_id, student_id)
    if problem:
        return problem

    try:
        existing = (
            client.table('gameplay_submissions')
            .select('id, submitted_at')
            .eq('student_id', student_id)
            .eq('coach_id', coach_id)
            .eq('gameplay_id', gameplay_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        if existing:
            return jsonify({
                'submission_id': existing[0]['id'],
                'submitted_at': existing[0]['submitted_at'],
            }), 200
        assets = (
            client.table('gameplay_submissions')
            .select('filename, storage_path, content_type, file_size, duration_seconds, storage_provider, bucket_name, object_key')
            .eq('student_id', student_id)
            .eq('gameplay_id', gameplay_id)
            .order('submitted_at', desc=False)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception:  # noqa: BLE001
        app.logger.exception('Could not locate prior gameplay submission for link')
        return jsonify({'error': 'Could not find the previously uploaded gameplay.'}), 503
    if not assets:
        return jsonify({'error': 'Send this gameplay once before sharing it with another coach.'}), 404

    asset = assets[0]
    upload_ref = uuid.uuid4().hex
    try:
        record = create_gameplay_submission_record(
            client,
            student_id=student_id,
            coach_id=coach_id,
            gameplay_id=gameplay_id,
            upload_ref=upload_ref,
            filename=str(asset['filename']),
            storage_path=str(asset['storage_path']),
            content_type=str(asset['content_type']),
            file_size=int(asset['file_size']),
            duration_seconds=asset.get('duration_seconds'),
        )
    except Exception:  # noqa: BLE001
        app.logger.exception('Could not create linked gameplay submission')
        return jsonify({'error': 'Could not send this gameplay to the selected coach.'}), 503
    if record.get('status') == 'coach_not_connected':
        return jsonify({'error': 'You can only send gameplay to a connected coach.'}), 403
    if record.get('status') != 'submitted' or not record.get('submission_id'):
        return jsonify({'error': 'Could not create this gameplay submission.'}), 409
    if asset.get('storage_provider') == 'r2' and asset.get('bucket_name') and asset.get('object_key'):
        client.table('gameplay_submissions').update({
            'storage_provider': 'r2', 'bucket_name': asset['bucket_name'],
            'object_key': asset['object_key'], 'upload_state': 'ready',
        }).eq('id', record['submission_id']).eq('student_id', student_id).eq('coach_id', coach_id).execute()
    return jsonify({
        'submission_id': str(record['submission_id']),
        'submitted_at': str(record['submitted_at']),
    }), 201


@app.post('/api/sessions/<session_id>/upload/init')
def init_chunked_upload(session_id: str):
    """Start a resumable gameplay upload; returns upload_id + chunk_size."""
    validate_session_id(session_id)
    problem = upload_link_problem(session_id, allow_session_owner=True)
    if problem:
        return problem
    body = request.get_json(silent=True) or {}
    filename = secure_filename(str(body.get('filename') or 'video.mp4'))
    if not filename:
        return jsonify({'error': 'filename is required'}), 400
    try:
        size = int(body.get('size') or 0)
    except (TypeError, ValueError):
        return jsonify({'error': 'Invalid size'}), 400
    if size <= 0:
        return jsonify({'error': 'size must be > 0'}), 400

    content_type = str(body.get('content_type') or '').strip() or guess_content_type(
        filename, 'application/octet-stream', VIDEO_CONTENT_TYPES
    )
    chunk_size = int(body.get('chunk_size') or CHUNK_SIZE_DEFAULT)
    chunk_size = max(256 * 1024, min(chunk_size, 8 * 1024 * 1024))
    total_chunks = (size + chunk_size - 1) // chunk_size

    problem = confirm_guest_upload_share(session_id)
    if problem:
        return problem

    upload_id = uuid.uuid4().hex
    try:
        write_chunk_meta(
            session_id,
            upload_id,
            {
                'upload_id': upload_id,
                'session_id': session_id,
                'filename': filename,
                'size': size,
                'content_type': content_type,
                'chunk_size': chunk_size,
                'total_chunks': total_chunks,
                'received': [],
                'created_at': time.time(),
            },
        )
        problem = upload_link_problem(session_id, allow_session_owner=True)
        if problem:
            cleanup_chunk_upload_if_session_missing(session_id, upload_id)
            return problem
    except RuntimeError as exc:
        app.logger.exception('Supabase config error initiating chunked upload')
        return jsonify({'error': str(exc)}), 503
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Failed to init chunked upload session=%s', session_id)
        return jsonify({'error': f'Could not start upload: {exc}'}), 502

    return jsonify({
        'upload_id': upload_id,
        'chunk_size': chunk_size,
        'total_chunks': total_chunks,
    }), 201


@app.put('/api/sessions/<session_id>/upload/chunk')
def upload_chunk(session_id: str):
    """Store one chunk in Supabase. Safe to retry the same chunk_index after Stop."""
    validate_session_id(session_id)
    upload_id = (request.args.get('upload_id') or request.headers.get('X-Upload-Id') or '').strip()
    if not upload_id or not re.fullmatch(r'[0-9a-f]{32}', upload_id):
        return jsonify({'error': 'upload_id is required'}), 400
    try:
        chunk_index = int(request.args.get('chunk_index', request.headers.get('X-Chunk-Index', '-1')))
    except (TypeError, ValueError):
        return jsonify({'error': 'Invalid chunk_index'}), 400

    problem = upload_link_problem(session_id, allow_session_owner=True)
    if problem:
        cleanup_chunk_upload_if_session_missing(session_id, upload_id)
        return problem
    try:
        meta = read_chunk_meta(session_id, upload_id)
    except Exception as exc:  # noqa: BLE001
        problem = upload_link_problem(session_id, allow_session_owner=True)
        if problem:
            cleanup_chunk_upload_if_session_missing(session_id, upload_id)
            return problem
        app.logger.warning(
            'Chunk upload metadata unavailable session=%s upload=%s: %s',
            session_id,
            upload_id,
            exc,
        )
        return jsonify({'error': 'Upload session not found'}), 404

    if time.time() - float(meta.get('created_at') or 0) > CHUNK_UPLOAD_TTL_SEC:
        cleanup_chunk_upload(session_id, upload_id)
        return jsonify({'error': 'Upload session expired'}), 410

    total_chunks = int(meta['total_chunks'])
    if chunk_index < 0 or chunk_index >= total_chunks:
        return jsonify({'error': 'chunk_index out of range'}), 400

    raw = request.get_data(cache=False, as_text=False)
    if not raw:
        return jsonify({'error': 'Empty chunk body'}), 400

    try:
        upload_bytes_to_storage(
            bucket=GAMEPLAY_VIDEOS_BUCKET,
            object_path=chunk_part_object_path(session_id, upload_id, chunk_index),
            file_bytes=raw,
            content_type='application/octet-stream',
            upsert=True,
        )
        problem = upload_link_problem(session_id, allow_session_owner=True)
        if problem:
            cleanup_chunk_upload_if_session_missing(session_id, upload_id)
            return problem
    except RuntimeError as exc:
        problem = upload_link_problem(session_id, allow_session_owner=True)
        if problem:
            cleanup_chunk_upload_if_session_missing(session_id, upload_id)
            return problem
        app.logger.exception('Supabase config error storing chunk')
        return jsonify({'error': str(exc)}), 503
    except Exception as exc:  # noqa: BLE001
        problem = upload_link_problem(session_id, allow_session_owner=True)
        if problem:
            cleanup_chunk_upload_if_session_missing(session_id, upload_id)
            return problem
        app.logger.exception(
            'Failed to store chunk session=%s upload=%s index=%s',
            session_id,
            upload_id,
            chunk_index,
        )
        return jsonify({'error': f'Chunk upload failed: {exc}'}), 502

    received = set(meta.get('received') or [])
    received.add(chunk_index)
    meta['received'] = sorted(received)
    try:
        write_chunk_meta(session_id, upload_id, meta)
    except Exception:  # noqa: BLE001
        # Part already stored — complete discovers .part objects directly.
        app.logger.exception(
            'Chunk meta update failed after part store session=%s upload=%s index=%s',
            session_id,
            upload_id,
            chunk_index,
        )

    problem = upload_link_problem(session_id, allow_session_owner=True)
    if problem:
        cleanup_chunk_upload_if_session_missing(session_id, upload_id)
        return problem

    return jsonify({
        'ok': True,
        'chunk_index': chunk_index,
        'received_count': len(meta['received']),
        'total_chunks': total_chunks,
    }), 200


@app.post('/api/sessions/<session_id>/upload/complete')
def complete_chunked_upload(session_id: str):
    """Assemble received chunks from Supabase and publish the final video object."""
    validate_session_id(session_id)
    problem = upload_link_problem(session_id, allow_session_owner=True)
    if problem:
        return problem
    body = request.get_json(silent=True) or {}
    upload_id = str(body.get('upload_id') or '').strip()
    if not upload_id or not re.fullmatch(r'[0-9a-f]{32}', upload_id):
        return jsonify({'error': 'upload_id is required'}), 400

    try:
        meta = read_chunk_meta(session_id, upload_id)
    except Exception as exc:  # noqa: BLE001
        problem = upload_link_problem(session_id, allow_session_owner=True)
        if problem:
            cleanup_chunk_upload_if_session_missing(session_id, upload_id)
            return problem
        app.logger.warning(
            'Chunk upload metadata unavailable during finalize session=%s upload=%s: %s',
            session_id,
            upload_id,
            exc,
        )
        return jsonify({'error': 'Upload session not found'}), 404

    total_chunks = int(meta['total_chunks'])
    # Source of truth = actual .part objects (meta.received can race across Vercel instances).
    received = list_received_chunk_indexes(session_id, upload_id, total_chunks)
    problem = upload_link_problem(session_id, allow_session_owner=True)
    if problem:
        cleanup_chunk_upload_if_session_missing(session_id, upload_id)
        return problem
    missing = [i for i in range(total_chunks) if i not in set(received)]
    if missing:
        return jsonify({
            'error': 'Missing chunks',
            'missing': missing[:50],
            'missing_count': len(missing),
            'received_count': len(received),
            'total_chunks': total_chunks,
        }), 400

    expected_size = int(meta['size'])
    tmp_path: Optional[Path] = None
    public_url = ''
    safe_filename = ''
    object_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix='.partbin') as tmp:
            tmp_path = Path(tmp.name)
            total = 0
            for i in range(total_chunks):
                part = download_chunk_part(session_id, upload_id, i)
                tmp.write(part)
                total += len(part)
        if total != expected_size:
            return jsonify({
                'error': f'Assembled size mismatch (got {total}, expected {expected_size})',
            }), 400

        original_name = secure_filename(str(meta.get('filename') or 'video.mp4'))
        extension = Path(original_name).suffix.lower()
        safe_filename = f'{uuid.uuid4().hex}{extension}'
        object_path = f'{session_id}/{safe_filename}'
        content_type = str(meta.get('content_type') or '').strip() or guess_content_type(
            safe_filename, 'application/octet-stream', VIDEO_CONTENT_TYPES
        )

        file_bytes = tmp_path.read_bytes()
        public_url = upload_bytes_to_storage(
            bucket=GAMEPLAY_VIDEOS_BUCKET,
            object_path=object_path,
            file_bytes=file_bytes,
            content_type=content_type,
        )
        problem = upload_link_problem(session_id, allow_session_owner=True)
        if problem:
            remove_uploaded_object_if_session_missing(session_id, object_path)
            cleanup_chunk_upload_if_session_missing(session_id, upload_id)
            return problem
    except RuntimeError as exc:
        problem = upload_link_problem(session_id, allow_session_owner=True)
        if problem:
            if object_path:
                remove_uploaded_object_if_session_missing(session_id, object_path)
            cleanup_chunk_upload_if_session_missing(session_id, upload_id)
            return problem
        app.logger.exception('Supabase config/upload error for chunked session=%s', session_id)
        return jsonify({'error': str(exc)}), 503
    except Exception as exc:  # noqa: BLE001
        problem = upload_link_problem(session_id, allow_session_owner=True)
        if problem:
            if object_path:
                remove_uploaded_object_if_session_missing(session_id, object_path)
            cleanup_chunk_upload_if_session_missing(session_id, upload_id)
            return problem
        app.logger.exception('Chunked gameplay upload failed for session=%s', session_id)
        return jsonify({'error': f'Upload failed: {exc}'}), 502
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    cleanup_chunk_upload(session_id, upload_id)

    return jsonify({
        'message': 'File uploaded successfully',
        'filename': safe_filename,
        'url': public_url,
        'video_url': public_url,
    }), 201


@app.delete('/api/sessions/<session_id>/upload/<upload_id>')
def abort_chunked_upload(session_id: str, upload_id: str):
    """Discard an unfinished resumable upload."""
    validate_session_id(session_id)
    if not re.fullmatch(r'[0-9a-f]{32}', upload_id):
        return jsonify({'error': 'Invalid upload_id'}), 400
    cleanup_chunk_upload(session_id, upload_id)
    return jsonify({'ok': True}), 200


@app.post('/api/sessions/<session_id>/explanations/audio')
def upload_explanation_audio(session_id: str):
    """Upload a coach explanation audio clip to Supabase Storage."""
    validate_session_id(session_id)

    if 'file' not in request.files:
        return jsonify({'error': 'No file part'}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': 'No selected file'}), 400

    client = get_supabase()
    coach_id, problem = authenticated_connection_user(client, 'coach')
    if problem:
        return problem
    try:
        owned_session = (
            client.table('sessions')
            .select('id')
            .eq('id', session_id)
            .eq('coach_id', coach_id)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception:  # noqa: BLE001
        app.logger.exception('Could not verify explanation audio session=%s', session_id)
        return jsonify({'error': 'Could not verify session access.'}), 503
    if not owned_session:
        return jsonify({'error': 'Session not found or not owned by this coach.'}), 404

    original_name = secure_filename(file.filename) or 'explanation.webm'
    extension = Path(original_name).suffix.lower() or '.webm'
    if extension not in AUDIO_CONTENT_TYPES:
        extension = '.webm'
    safe_filename = f'explanation-{uuid.uuid4().hex}{extension}'
    object_path = f'{session_id}/{safe_filename}'
    content_type = (
        (file.mimetype or '').strip()
        or AUDIO_CONTENT_TYPES.get(extension, 'audio/webm')
    )

    try:
        public_url = upload_to_storage(
            bucket=EXPLANATION_AUDIO_BUCKET,
            object_path=object_path,
            file=file,
            content_type=content_type,
        )
    except RuntimeError as exc:
        app.logger.exception('Supabase config/upload error for audio session=%s', session_id)
        return jsonify({'error': str(exc)}), 503
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Explanation audio upload failed for session=%s', session_id)
        return jsonify({'error': f'Upload failed: {exc}'}), 502

    return jsonify({
        'message': 'Explanation audio uploaded successfully',
        'filename': safe_filename,
        'url': public_url,
        'audio_url': public_url,
    }), 201


@app.post('/api/sessions/<session_id>/narration/audio')
def upload_narration_audio(session_id: str):
    """Upload the finalized mic-only narration for a solo recording."""
    validate_session_id(session_id)
    if 'file' not in request.files:
        return jsonify({'error': 'No file part'}), 400
    file = request.files['file']
    if not file.filename:
        return jsonify({'error': 'No selected file'}), 400
    safe_filename = f'narration-{uuid.uuid4().hex}.webm'
    try:
        public_url = upload_to_storage(
            bucket=EXPLANATION_AUDIO_BUCKET,
            object_path=f'{session_id}/{safe_filename}',
            file=file,
            content_type=(file.mimetype or 'audio/webm').strip(),
        )
    except RuntimeError as exc:
        app.logger.exception('Supabase narration upload configuration error')
        return jsonify({'error': str(exc)}), 503
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Narration audio upload failed for session=%s', session_id)
        return jsonify({'error': f'Upload failed: {exc}'}), 502
    return jsonify({'message': 'Narration audio uploaded successfully', 'audio_url': public_url}), 201


@app.post('/api/sessions/<session_id>/narration/init')
def init_narration_upload(session_id: str):
    """Create a Supabase-backed upload session for continuous narration chunks."""
    validate_session_id(session_id)
    body = request.get_json(silent=True) or {}
    upload_id = uuid.uuid4().hex
    try:
        write_chunk_meta(
            session_id,
            upload_id,
            {
                'upload_id': upload_id,
                'session_id': session_id,
                'content_type': str(body.get('content_type') or 'audio/webm'),
                'received': [],
                'narration': True,
                'created_at': time.time(),
            },
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({'error': f'Could not initialize narration upload: {exc}'}), 502
    return jsonify({'upload_id': upload_id}), 201


@app.put('/api/sessions/<session_id>/narration/chunk')
def upload_narration_chunk(session_id: str):
    """Persist one narration chunk immediately so a long review is recoverable."""
    validate_session_id(session_id)
    upload_id = (request.args.get('upload_id') or '').strip()
    try:
        chunk_index = int(request.args.get('chunk_index', '-1'))
    except (TypeError, ValueError):
        return jsonify({'error': 'Invalid chunk_index'}), 400
    if not upload_id or not re.fullmatch(r'[0-9a-f]{32}', upload_id) or chunk_index < 0:
        return jsonify({'error': 'Valid upload_id and chunk_index are required'}), 400
    meta = read_chunk_meta(session_id, upload_id)
    if not meta.get('narration'):
        return jsonify({'error': 'Not a narration upload'}), 400
    raw = request.get_data(cache=False, as_text=False)
    if not raw:
        return jsonify({'error': 'Empty chunk body'}), 400
    try:
        upload_bytes_to_storage(
            bucket=GAMEPLAY_VIDEOS_BUCKET,
            object_path=chunk_part_object_path(session_id, upload_id, chunk_index),
            file_bytes=raw,
            content_type='application/octet-stream',
            upsert=True,
        )
        received = set(meta.get('received') or [])
        received.add(chunk_index)
        meta['received'] = sorted(received)
        write_chunk_meta(session_id, upload_id, meta)
    except Exception as exc:  # noqa: BLE001
        return jsonify({'error': f'Narration chunk upload failed: {exc}'}), 502
    return jsonify({'ok': True, 'chunk_index': chunk_index}), 200


@app.post('/api/sessions/<session_id>/narration/complete')
def complete_narration_upload(session_id: str):
    """Join uploaded narration chunks and publish the final audio object."""
    validate_session_id(session_id)
    body = request.get_json(silent=True) or {}
    upload_id = str(body.get('upload_id') or '').strip()
    if not upload_id or not re.fullmatch(r'[0-9a-f]{32}', upload_id):
        return jsonify({'error': 'upload_id is required'}), 400
    meta = read_chunk_meta(session_id, upload_id)
    # Metadata updates can race while multiple 5-second chunks upload. The
    # actual Storage objects are the source of truth, just like gameplay uploads.
    indexes = list_received_chunk_indexes(session_id, upload_id, 0)
    if not indexes:
        return jsonify({'error': 'No narration chunks were uploaded'}), 400
    if indexes != list(range(indexes[-1] + 1)):
        return jsonify({'error': 'Narration chunks are incomplete'}), 400
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix='.webm') as tmp:
            tmp_path = Path(tmp.name)
            for index in indexes:
                tmp.write(download_chunk_part(session_id, upload_id, index))
        with tmp_path.open('rb') as audio_file:
            public_url = upload_to_storage(
                bucket=EXPLANATION_AUDIO_BUCKET,
                object_path=f'{session_id}/narration-{uuid.uuid4().hex}.webm',
                file=audio_file,
                content_type=str(body.get('content_type') or meta.get('content_type') or 'audio/webm'),
            )
    except Exception as exc:  # noqa: BLE001
        return jsonify({'error': f'Narration finalize failed: {exc}'}), 502
    finally:
        if tmp_path:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    cleanup_chunk_upload(session_id, upload_id)
    return jsonify({'message': 'Narration audio uploaded successfully', 'audio_url': public_url}), 201


@app.post('/api/sessions/<session_id>/voice-room')
def create_voice_room(session_id: str):
    """Create or return an existing Daily.co audio room for this session."""
    validate_session_id(session_id)

    if not (os.environ.get('DAILY_API_KEY') or DAILY_API_KEY):
        return jsonify({
            'error': 'DAILY_API_KEY is not configured on the server',
        }), 503

    room_name = f'session-{session_id}'

    try:
        room = fetch_daily_room(room_name)
        if room:
            room = ensure_daily_room_settings(room)
            app.logger.info(
                'Daily voice-room reuse session_id=%s name=%s privacy=%s url=%s',
                session_id,
                room.get('name'),
                room.get('privacy'),
                room.get('url'),
            )
        else:
            room = create_daily_room(room_name)
            app.logger.info(
                'Daily voice-room created session_id=%s name=%s privacy=%s url=%s',
                session_id,
                room.get('name'),
                room.get('privacy'),
                room.get('url'),
            )
    except Exception as exc:  # noqa: BLE001 — surface Daily errors to the client
        app.logger.exception('Daily voice-room error for %s', session_id)
        return jsonify({'error': str(exc)}), 502

    url = room.get('url')
    if not url:
        return jsonify({'error': 'Daily room response missing url'}), 502

    return jsonify({
        'session_id': session_id,
        'name': room.get('name', room_name),
        'url': url,
        'privacy': room.get('privacy'),
    })


def create_daily_meeting_token(
    *,
    room_name: str,
    is_owner: bool,
    user_name: Optional[str] = None,
    allow_screenshare: bool = True,
) -> str:
    """Mint a Daily meeting token. Coach tokens are room owners with canAdmin."""
    headers = daily_headers()
    if not headers.get('Authorization'):
        raise RuntimeError('DAILY_API_KEY is not configured')

    properties: Dict[str, Any] = {
        'room_name': room_name,
        'exp': int(time.time()) + VOICE_ROOM_TTL_SEC,
        # Keep screenshare capability available; canSend gates actual send until coach grants.
        'enable_screenshare': True,
        'start_video_off': True,
        'start_audio_off': False,
    }
    if user_name:
        properties['user_name'] = user_name
    if is_owner:
        properties['is_owner'] = True
        properties['permissions'] = {
            'canAdmin': ['participants'],
        }
    elif not allow_screenshare:
        # Team Review players: audio only until coach grants screenVideo via updateParticipant.
        properties['permissions'] = {
            'canSend': ['audio'],
        }

    resp = requests.post(
        f'{DAILY_API_BASE}/meeting-tokens',
        headers=headers,
        data=json.dumps({'properties': properties}),
        timeout=20,
    )
    if not resp.ok:
        raise RuntimeError(f'Daily meeting-token failed: {resp.status_code} {resp.text}')
    data = resp.json()
    token = data.get('token')
    if not token:
        raise RuntimeError('Daily meeting-token response missing token')
    return str(token)


@app.post('/api/sessions/<session_id>/voice-token')
def create_voice_token(session_id: str):
    """Return a Daily meeting token (owner for coach, regular for players)."""
    validate_session_id(session_id)

    if not (os.environ.get('DAILY_API_KEY') or DAILY_API_KEY):
        return jsonify({
            'error': 'DAILY_API_KEY is not configured on the server',
        }), 503

    body = request.get_json(silent=True) or {}
    requested_user_id = str(body.get('user_id') or '').strip()
    user_name = str(body.get('user_name') or '').strip() or None

    try:
        client = get_supabase()
        user_id = authenticated_user_id(client)
        if not user_id:
            return jsonify({'error': 'Authentication required'}), 401
        if requested_user_id and requested_user_id != user_id:
            return jsonify({'error': 'The requested user does not match the signed-in user.'}), 403
        sess_res = (
            client.table('sessions')
            .select('coach_id, player_id, session_type')
            .eq('id', session_id)
            .limit(1)
            .execute()
        )
        rows = sess_res.data or []
        if not rows:
            return jsonify({'error': 'Session not found'}), 404
        session_row = rows[0]
        coach_id = str(session_row.get('coach_id') or '')
        player_id = str(session_row.get('player_id') or '') if session_row.get('player_id') else ''

        is_coach = user_id == coach_id
        is_player = False
        if is_coach:
            pass
        elif player_id and user_id == player_id:
            is_player = True
        else:
            part_res = (
                client.table('session_participants')
                .select('player_id')
                .eq('session_id', session_id)
                .eq('player_id', user_id)
                .limit(1)
                .execute()
            )
            is_player = bool(part_res.data)

        if not is_coach and not is_player:
            return jsonify({'error': 'Not a participant of this session'}), 403

        room_name = f'session-{session_id}'
        room = fetch_daily_room(room_name)
        if room:
            room = ensure_daily_room_settings(room)
        else:
            room = create_daily_room(room_name)

        url = room.get('url')
        if not url:
            return jsonify({'error': 'Daily room response missing url'}), 502

        session_type = str(session_row.get('session_type') or '')
        # Team Review players join without screenVideo until coach grants "Allow to Stream".
        allow_screenshare = is_coach or session_type != 'team_review'

        token = create_daily_meeting_token(
            room_name=room.get('name') or room_name,
            is_owner=is_coach,
            user_name=user_name,
            allow_screenshare=allow_screenshare,
        )
    except RuntimeError as exc:
        app.logger.exception('voice-token config error for %s', session_id)
        return jsonify({'error': str(exc)}), 503
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('voice-token error for %s', session_id)
        return jsonify({'error': str(exc)}), 502

    return jsonify({
        'session_id': session_id,
        'name': room.get('name', room_name),
        'url': url,
        'token': token,
        'is_owner': is_coach,
        'role': 'coach' if is_coach else 'player',
    })


class ValorantUnavailable(RuntimeError):
    """Upstream stats could not be fetched, so the panel shows its fallback."""


def henrik_get(path: str, params: Optional[Dict[str, Any]] = None) -> Any:
    """GET a HenrikDev endpoint and return its ``data`` payload."""
    key = os.environ.get('HENRIK_API_KEY') or HENRIK_API_KEY
    if not key:
        raise ValorantUnavailable('HENRIK_API_KEY is not configured on the server')

    request_url = f'{HENRIK_API_BASE}{path}'
    if params:
        request_url = f'{request_url}?{urlencode(params)}'
    app.logger.info('HenrikDev request url=%s', request_url)

    try:
        resp = requests.get(
            request_url,
            headers={'Authorization': key, 'Accept': 'application/json'},
            timeout=20,
        )
    except requests.RequestException as exc:
        app.logger.warning('HenrikDev request failed before response url=%s error=%s', request_url, exc)
        raise ValorantUnavailable(f'stats provider unreachable: {exc}') from exc

    app.logger.info('HenrikDev response url=%s status=%s', request_url, resp.status_code)
    if not resp.ok:
        app.logger.warning(
            'HenrikDev failure body url=%s status=%s body=%s',
            request_url,
            resp.status_code,
            resp.text[:1000],
        )

    if resp.status_code == 404:
        raise ValorantUnavailable('Riot ID not found on the stats provider')
    if resp.status_code == 429:
        raise ValorantUnavailable('stats provider rate limit reached')
    if resp.status_code in (401, 403):
        raise ValorantUnavailable('stats provider rejected the API key')
    if not resp.ok:
        raise ValorantUnavailable(f'stats provider returned {resp.status_code}')

    try:
        body = resp.json()
    except ValueError as exc:
        raise ValorantUnavailable('stats provider returned a non-JSON body') from exc
    return body.get('data')


def split_riot_id(handle: str) -> Optional[Tuple[str, str]]:
    """Split a stored 'Name#Tag' handle. Names may contain '#', tags may not."""
    name, sep, tag = (handle or '').strip().rpartition('#')
    name, tag = name.strip(), tag.strip()
    if not sep or not name or not tag:
        return None
    return name, tag


def _ratio(numerator: float, denominator: float) -> Optional[float]:
    if not denominator:
        return None
    return round(numerator / denominator, 2)


def summarise_valorant_matches(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Fold stored competitive matches into totals, per-agent form and a recent list."""
    kills = deaths = assists = score = 0
    wins = losses = draws = 0
    head = body = leg = 0
    agents: Dict[str, Dict[str, Any]] = {}
    recent: List[Dict[str, Any]] = []

    for row in rows:
        stats = (row or {}).get('stats') or {}
        meta = (row or {}).get('meta') or {}
        teams = (row or {}).get('teams') or {}

        side = str(stats.get('team') or '').strip().lower()
        own_score = teams.get(side)
        other_score = teams.get('blue' if side == 'red' else 'red')

        result = None
        if isinstance(own_score, int) and isinstance(other_score, int):
            if own_score > other_score:
                result, wins = 'win', wins + 1
            elif own_score < other_score:
                result, losses = 'loss', losses + 1
            else:
                result, draws = 'draw', draws + 1

        m_kills = int(stats.get('kills') or 0)
        m_deaths = int(stats.get('deaths') or 0)
        m_assists = int(stats.get('assists') or 0)
        kills += m_kills
        deaths += m_deaths
        assists += m_assists
        score += int(stats.get('score') or 0)

        shots = stats.get('shots') or {}
        head += int(shots.get('head') or 0)
        body += int(shots.get('body') or 0)
        leg += int(shots.get('leg') or 0)

        agent = ((stats.get('character') or {}).get('name') or '').strip() or 'Unknown'
        bucket = agents.setdefault(
            agent, {'agent': agent, 'matches': 0, 'wins': 0, 'kills': 0, 'deaths': 0}
        )
        bucket['matches'] += 1
        bucket['kills'] += m_kills
        bucket['deaths'] += m_deaths
        if result == 'win':
            bucket['wins'] += 1

        recent.append({
            'match_id': meta.get('id'),
            'map': ((meta.get('map') or {}).get('name') or '').strip() or None,
            'mode': meta.get('mode'),
            'started_at': meta.get('started_at'),
            'result': result,
            'score': (
                f'{own_score}-{other_score}'
                if isinstance(own_score, int) and isinstance(other_score, int)
                else None
            ),
            'agent': agent,
            'kills': m_kills,
            'deaths': m_deaths,
            'assists': m_assists,
        })

    decided = wins + losses + draws
    total_shots = head + body + leg
    played = len(rows)

    top_agents = sorted(
        (
            {
                'agent': a['agent'],
                'matches': a['matches'],
                'wins': a['wins'],
                'win_rate': (
                    round(a['wins'] / a['matches'] * 100, 1) if a['matches'] else None
                ),
                'kd': _ratio(a['kills'], a['deaths']) if a['deaths'] else float(a['kills']),
            }
            for a in agents.values()
        ),
        key=lambda a: (-a['matches'], -(a['win_rate'] or 0), a['agent']),
    )[:4]

    return {
        'performance': {
            'matches': played,
            'kills': kills,
            'deaths': deaths,
            'assists': assists,
            'kd': _ratio(kills, deaths) if deaths else (float(kills) if kills else None),
            'wins': wins,
            'losses': losses,
            'draws': draws,
            'win_rate': round(wins / decided * 100, 1) if decided else None,
            'headshot_pct': round(head / total_shots * 100, 1) if total_shots else None,
            'avg_score': round(score / played) if played else None,
        },
        'matches': recent[:VALORANT_RECENT_MATCHES],
        'agents': top_agents,
    }


def fetch_valorant_stats(name: str, tag: str) -> Dict[str, Any]:
    """Build the panel payload from the account, MMR and stored-match endpoints."""
    enc_name, enc_tag = quote(name, safe=''), quote(tag, safe='')

    account = henrik_get(f'/v2/account/{enc_name}/{enc_tag}') or {}
    # The account lookup resolves the region for us, so players never have to
    # pick one in Settings.
    region = str(account.get('region') or '').strip() or 'na'

    mmr = henrik_get(f'/v2/mmr/{region}/{enc_name}/{enc_tag}') or {}
    current = mmr.get('current_data') or {}
    peak = mmr.get('highest_rank') or {}
    images = current.get('images') or {}

    matches = henrik_get(
        f'/v1/stored-matches/{region}/{enc_name}/{enc_tag}',
        {'mode': 'competitive', 'size': VALORANT_MATCH_SAMPLE},
    )
    summary = summarise_valorant_matches(matches if isinstance(matches, list) else [])

    payload = {
        'account': {
            'name': account.get('name') or name,
            'tag': account.get('tag') or tag,
            'riot_id': f"{account.get('name') or name}#{account.get('tag') or tag}",
            'region': region.upper(),
            'level': account.get('account_level'),
        },
        'rank': {
            'tier': current.get('currenttierpatched'),
            'tier_id': current.get('currenttier'),
            'rr': current.get('ranking_in_tier'),
            'elo': current.get('elo'),
            'last_change': current.get('mmr_change_to_last_game'),
            'icon': images.get('large') or images.get('small'),
            'peak_tier': peak.get('patched_tier'),
        },
        'sample_size': VALORANT_MATCH_SAMPLE,
    }
    payload.update(summary)
    return payload


def read_valorant_cache(client: Client, player_id: str) -> Optional[Dict[str, Any]]:
    res = (
        client.table('valorant_stats_cache')
        .select('stats, fetched_at')
        .eq('player_id', player_id)
        .limit(1)
        .execute()
    )
    rows = res.data or []
    return rows[0] if rows else None


def cache_age_seconds(fetched_at: Any) -> Optional[float]:
    if not fetched_at:
        return None
    try:
        stamp = datetime.fromisoformat(str(fetched_at).replace('Z', '+00:00'))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stamp).total_seconds()


def build_valorant_stats_payload(client: Client, player_id: str) -> Dict[str, Any]:
    """Resolve Valorant stats for a player (service-role). Same shape as the HTTP route."""
    try:
        account_rows = (
            client.table('player_game_accounts')
            .select('handle')
            .eq('player_id', player_id)
            .eq('game', 'valorant')
            .limit(1)
            .execute()
        ).data or []
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Riot ID lookup failed for player=%s', player_id)
        raise RuntimeError(f'Could not read the linked Riot ID: {exc}') from exc

    handle = (account_rows[0].get('handle') if account_rows else '') or ''
    if not handle.strip():
        return {'linked': False}

    riot_id = split_riot_id(handle)
    if not riot_id:
        app.logger.warning(
            'Player %s has a Riot ID that is not Name#Tag: %r', player_id, handle
        )
        return {
            'linked': True,
            'available': False,
            'reason': 'The saved Riot ID is not in Name#Tag form.',
        }

    cached = None
    try:
        cached = read_valorant_cache(client, player_id)
    except Exception:  # noqa: BLE001 — a cache miss must never break the panel
        app.logger.exception('Valorant cache read failed for player=%s', player_id)

    age = cache_age_seconds(cached.get('fetched_at')) if cached else None
    if cached and age is not None and age < VALORANT_CACHE_TTL_SEC:
        app.logger.info(
            'Valorant stats cache HIT player=%s age=%ss (no upstream call)',
            player_id,
            int(age),
        )
        return {
            'linked': True,
            'available': True,
            'cached': True,
            'fetched_at': cached.get('fetched_at'),
            **(cached.get('stats') or {}),
        }

    app.logger.info(
        'Valorant stats cache MISS player=%s age=%s; calling provider',
        player_id,
        int(age) if age is not None else 'none',
    )
    started = time.perf_counter()
    try:
        stats = fetch_valorant_stats(*riot_id)
    except ValorantUnavailable as exc:
        app.logger.warning('Valorant stats unavailable for player=%s: %s', player_id, exc)
        # Stale beats empty: show the old numbers rather than a dead panel.
        if cached and cached.get('stats'):
            return {
                'linked': True,
                'available': True,
                'cached': True,
                'stale': True,
                'fetched_at': cached.get('fetched_at'),
                **cached['stats'],
            }
        return {'linked': True, 'available': False, 'reason': str(exc)}
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Valorant stats fetch crashed for player=%s', player_id)
        return {'linked': True, 'available': False, 'reason': str(exc)}

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    fetched_at = datetime.now(timezone.utc).isoformat()
    try:
        client.table('valorant_stats_cache').upsert(
            {'player_id': player_id, 'stats': stats, 'fetched_at': fetched_at},
            on_conflict='player_id',
        ).execute()
    except Exception:  # noqa: BLE001 — serve the fresh data even if caching fails
        app.logger.exception('Valorant cache write failed for player=%s', player_id)

    app.logger.info(
        'Valorant stats fetched player=%s riot_id=%s#%s in %sms',
        player_id,
        riot_id[0],
        riot_id[1],
        elapsed_ms,
    )
    return {
        'linked': True,
        'available': True,
        'cached': False,
        'fetched_at': fetched_at,
        **stats,
    }


def _baseline_exists(client: Client, coach_id: str, player_id: str) -> bool:
    rows = (
        client.table('coach_student_baselines')
        .select('coach_id')
        .eq('coach_id', coach_id)
        .eq('player_id', player_id)
        .limit(1)
        .execute()
    ).data or []
    return bool(rows)


def _count_pair_sessions(client: Client, coach_id: str, player_id: str) -> int:
    res = (
        client.table('sessions')
        .select('id', count='exact')
        .eq('coach_id', coach_id)
        .eq('player_id', player_id)
        .execute()
    )
    if res.count is not None:
        return int(res.count)
    return len(res.data or [])


def _coerce_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _coerce_numeric(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not (number == number):  # NaN
        return None
    return number


def try_capture_baseline(
    client: Client,
    coach_id: str,
    player_id: str,
    *,
    only_if_single_session: bool,
) -> Dict[str, Any]:
    """Insert a fixed baseline for a coach–player pair when missing.

    Never overwrites an existing row. Skips silently when the player has no
    linked Valorant account or stats cannot be resolved.
    """
    try:
        if _baseline_exists(client, coach_id, player_id):
            return {'captured': False, 'reason': 'already_exists'}
    except Exception as exc:  # noqa: BLE001
        app.logger.exception(
            'Baseline exists-check failed coach=%s player=%s', coach_id, player_id
        )
        return {'captured': False, 'reason': f'lookup_failed: {exc}'}

    try:
        session_count = _count_pair_sessions(client, coach_id, player_id)
    except Exception as exc:  # noqa: BLE001
        app.logger.exception(
            'Baseline session-count failed coach=%s player=%s', coach_id, player_id
        )
        return {'captured': False, 'reason': f'session_lookup_failed: {exc}'}

    if session_count < 1:
        return {'captured': False, 'reason': 'no_session'}
    if only_if_single_session and session_count != 1:
        return {'captured': False, 'reason': 'not_first_session'}

    try:
        payload = build_valorant_stats_payload(client, player_id)
    except Exception as exc:  # noqa: BLE001
        app.logger.exception(
            'Baseline Valorant fetch failed coach=%s player=%s', coach_id, player_id
        )
        return {'captured': False, 'reason': f'stats_failed: {exc}'}

    if not payload.get('linked'):
        return {'captured': False, 'reason': 'not_linked'}
    if not payload.get('available'):
        return {'captured': False, 'reason': 'stats_unavailable'}

    rank = payload.get('rank') or {}
    perf = payload.get('performance') or {}
    row = {
        'coach_id': coach_id,
        'player_id': player_id,
        'rank_tier': _coerce_int(rank.get('tier_id')),
        'rr': _coerce_int(rank.get('rr')),
        'kd': _coerce_numeric(perf.get('kd')),
        'win_rate': _coerce_numeric(perf.get('win_rate')),
        'headshot_pct': _coerce_numeric(perf.get('headshot_pct')),
    }

    try:
        client.table('coach_student_baselines').insert(row).execute()
    except Exception as exc:  # noqa: BLE001 — race on PK → treat as already captured
        message = str(exc).lower()
        if 'duplicate' in message or 'unique' in message or '23505' in message:
            return {'captured': False, 'reason': 'already_exists'}
        app.logger.exception(
            'Baseline insert failed coach=%s player=%s', coach_id, player_id
        )
        return {'captured': False, 'reason': f'insert_failed: {exc}'}

    app.logger.info(
        'Baseline captured coach=%s player=%s rank_tier=%s kd=%s',
        coach_id,
        player_id,
        row.get('rank_tier'),
        row.get('kd'),
    )
    return {'captured': True, 'baseline': row}


@app.post('/api/baselines/ensure')
def ensure_baseline():
    """Capture a baseline for one coach–player pair if this is their first session."""
    body = request.get_json(silent=True) or {}
    coach_id = str(body.get('coach_id') or '').strip()
    player_id = str(body.get('player_id') or '').strip()

    if not coach_id or not UUID_PATTERN.fullmatch(coach_id):
        return jsonify({'error': 'Valid coach_id is required'}), 400
    if not player_id or not UUID_PATTERN.fullmatch(player_id):
        return jsonify({'error': 'Valid player_id is required'}), 400

    try:
        client = get_supabase()
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 503

    result = try_capture_baseline(
        client, coach_id, player_id, only_if_single_session=True
    )
    return jsonify(result)


@app.post('/api/baselines/backfill-player')
def backfill_player_baselines():
    """After a player links Riot ID, capture baselines for coach pairs still missing one."""
    body = request.get_json(silent=True) or {}
    player_id = str(body.get('player_id') or '').strip()

    if not player_id or not UUID_PATTERN.fullmatch(player_id):
        return jsonify({'error': 'Valid player_id is required'}), 400

    try:
        client = get_supabase()
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 503

    try:
        session_rows = (
            client.table('sessions')
            .select('coach_id')
            .eq('player_id', player_id)
            .execute()
        ).data or []
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Baseline backfill session list failed player=%s', player_id)
        return jsonify({'error': f'Could not list sessions: {exc}'}), 502

    coach_ids = sorted({
        str(row['coach_id']).strip()
        for row in session_rows
        if row.get('coach_id') and UUID_PATTERN.fullmatch(str(row['coach_id']).strip())
    })

    results = []
    captured = 0
    for coach_id in coach_ids:
        outcome = try_capture_baseline(
            client, coach_id, player_id, only_if_single_session=False
        )
        if outcome.get('captured'):
            captured += 1
        results.append({'coachId': coach_id, **outcome})

    return jsonify({
        'playerId': player_id,
        'coachCount': len(coach_ids),
        'capturedCount': captured,
        'results': results,
    })


# HenrikDev competitive tier ids → display labels (Iron 1 … Radiant).
VALORANT_TIER_NAMES: Dict[int, str] = {
    0: 'Unranked',
    3: 'Iron 1',
    4: 'Iron 2',
    5: 'Iron 3',
    6: 'Bronze 1',
    7: 'Bronze 2',
    8: 'Bronze 3',
    9: 'Silver 1',
    10: 'Silver 2',
    11: 'Silver 3',
    12: 'Gold 1',
    13: 'Gold 2',
    14: 'Gold 3',
    15: 'Platinum 1',
    16: 'Platinum 2',
    17: 'Platinum 3',
    18: 'Diamond 1',
    19: 'Diamond 2',
    20: 'Diamond 3',
    21: 'Ascendant 1',
    22: 'Ascendant 2',
    23: 'Ascendant 3',
    24: 'Immortal 1',
    25: 'Immortal 2',
    26: 'Immortal 3',
    27: 'Radiant',
}


def _tier_label(tier_id: Optional[int], fallback_name: Optional[str] = None) -> Optional[str]:
    if fallback_name and str(fallback_name).strip():
        return str(fallback_name).strip()
    if tier_id is None:
        return None
    return VALORANT_TIER_NAMES.get(int(tier_id), f'Tier {tier_id}')


def build_coach_improvement(client: Client, coach_id: str) -> Dict[str, Any]:
    """Aggregate rank-up stats vs baselines for one coach.

    Y = students with a baseline row. X = those whose current tier_id > baseline.
    Graph entries are only positive proof points (tier improved), sorted by delta.
    """
    try:
        baseline_rows = (
            client.table('coach_student_baselines')
            .select(
                'player_id, rank_tier, rr, kd, win_rate, headshot_pct, captured_at'
            )
            .eq('coach_id', coach_id)
            .execute()
        ).data or []
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Improvement baselines failed coach=%s', coach_id)
        raise RuntimeError(f'Could not load baselines: {exc}') from exc

    player_ids = [
        str(row['player_id'])
        for row in baseline_rows
        if row.get('player_id') and UUID_PATTERN.fullmatch(str(row['player_id']))
    ]

    name_by_id: Dict[str, str] = {}
    if player_ids:
        try:
            profile_rows = (
                client.table('profiles')
                .select('id, display_name')
                .in_('id', player_ids)
                .execute()
            ).data or []
            for prow in profile_rows:
                pid = str(prow.get('id') or '')
                if pid:
                    name_by_id[pid] = (prow.get('display_name') or '').strip() or 'Student'
        except Exception:  # noqa: BLE001 — names are optional for public
            app.logger.exception('Improvement name lookup failed coach=%s', coach_id)

    students_with_baseline = len(baseline_rows)
    ranked_up = 0
    improved: List[Dict[str, Any]] = []
    # Full named roster for the coach workspace (every baseline row).
    roster: List[Dict[str, Any]] = []

    for row in baseline_rows:
        player_id = str(row.get('player_id') or '')
        if not player_id:
            continue

        baseline_tier = _coerce_int(row.get('rank_tier'))
        display_name = name_by_id.get(player_id, 'Student')
        entry: Dict[str, Any] = {
            'playerId': player_id,
            'displayName': display_name,
            'baselineRankTier': baseline_tier,
            'currentRankTier': None,
            'rankDelta': None,
            'baselineRankLabel': _tier_label(baseline_tier) if baseline_tier is not None else None,
            'currentRankLabel': None,
            'baselineKd': _coerce_numeric(row.get('kd')),
            'currentKd': None,
            'baselineWinRate': _coerce_numeric(row.get('win_rate')),
            'currentWinRate': None,
            'baselineRr': _coerce_int(row.get('rr')),
            'currentRr': None,
            'statsAvailable': False,
        }

        try:
            payload = build_valorant_stats_payload(client, player_id)
        except Exception:  # noqa: BLE001
            app.logger.exception(
                'Improvement Valorant fetch failed coach=%s player=%s',
                coach_id,
                player_id,
            )
            roster.append(entry)
            continue

        if not payload.get('linked') or not payload.get('available'):
            roster.append(entry)
            continue

        rank = payload.get('rank') or {}
        perf = payload.get('performance') or {}
        current_tier = _coerce_int(rank.get('tier_id'))
        entry['statsAvailable'] = True
        entry['currentRankTier'] = current_tier
        entry['currentRankLabel'] = _tier_label(
            current_tier, rank.get('tier') if isinstance(rank.get('tier'), str) else None
        )
        entry['currentKd'] = _coerce_numeric(perf.get('kd'))
        entry['currentWinRate'] = _coerce_numeric(perf.get('win_rate'))
        entry['currentRr'] = _coerce_int(rank.get('rr'))

        if baseline_tier is not None and current_tier is not None:
            delta = current_tier - baseline_tier
            entry['rankDelta'] = delta
            if delta > 0:
                ranked_up += 1
                improved.append({**entry})

        roster.append(entry)

    improved.sort(
        key=lambda item: (
            -int(item.get('rankDelta') or 0),
            -int(item.get('currentRankTier') or 0),
        )
    )
    roster.sort(
        key=lambda item: (
            0 if item.get('rankDelta') is not None else 1,
            -int(item.get('rankDelta') or 0),
            -int(item.get('currentRankTier') or 0),
            str(item.get('displayName') or ''),
        )
    )

    return {
        'studentsWithBaseline': students_with_baseline,
        'studentsRankedUp': ranked_up,
        'headline': (
            f'{ranked_up} of {students_with_baseline} students ranked up '
            f'while training with this coach'
            if students_with_baseline > 0
            else 'No baseline stats captured yet'
        ),
        'improved': improved,
        'roster': roster,
    }


def _coach_workspace_counts(client: Client, coach_id: str) -> Dict[str, int]:
    """Distinct students + session count for reviewing/completed (not hidden from coach)."""
    try:
        session_rows = (
            client.table('sessions')
            .select('id, player_id')
            .eq('coach_id', coach_id)
            .in_('status', ['reviewing', 'completed'])
            .eq('hidden_from_coach', False)
            .execute()
        ).data or []
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Coach session counts failed coach=%s', coach_id)
        raise RuntimeError(f'Could not load sessions: {exc}') from exc

    player_ids = {
        str(row['player_id'])
        for row in session_rows
        if row.get('player_id')
    }
    return {
        'totalStudents': len(player_ids),
        'totalSessions': len(session_rows),
    }


@app.get('/api/coaches/<coach_id>/public-profile')
def get_coach_public_profile(coach_id: str):
    """Public coach card — bio/games, counts, anonymized improvement proof points."""
    if not UUID_PATTERN.fullmatch(coach_id):
        abort(400, description='Invalid coach id')

    try:
        client = get_supabase()
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 503

    try:
        profile_rows = (
            client.table('profiles')
            .select('id, display_name, role, bio, games, coach_status')
            .eq('id', coach_id)
            .limit(1)
            .execute()
        ).data or []
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Public coach profile lookup failed coach=%s', coach_id)
        return jsonify({'error': f'Could not load profile: {exc}'}), 502

    if not profile_rows:
        return jsonify({'error': 'Coach not found'}), 404

    profile = profile_rows[0]
    if (profile.get('role') or '').lower() != 'coach':
        return jsonify({'error': 'Coach not found'}), 404

    try:
        counts = _coach_workspace_counts(client, coach_id)
        improvement = build_coach_improvement(client, coach_id)
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 502

    # Public graphs: top 5 improvers, anonymous labels only.
    public_graphs = []
    for index, item in enumerate((improvement.get('improved') or [])[:5]):
        label = f'Student {chr(ord("A") + index)}'
        public_graphs.append({
            'label': label,
            'baselineRankTier': item.get('baselineRankTier'),
            'currentRankTier': item.get('currentRankTier'),
            'rankDelta': item.get('rankDelta'),
            'baselineRankLabel': item.get('baselineRankLabel'),
            'currentRankLabel': item.get('currentRankLabel'),
            'baselineKd': item.get('baselineKd'),
            'currentKd': item.get('currentKd'),
            'baselineWinRate': item.get('baselineWinRate'),
            'currentWinRate': item.get('currentWinRate'),
        })

    games = profile.get('games') or []
    if not isinstance(games, list):
        games = []

    return jsonify({
        'coachId': coach_id,
        'displayName': (profile.get('display_name') or '').strip() or 'Coach',
        'bio': (profile.get('bio') or '').strip() or None,
        'games': [str(g) for g in games if g],
        'coachStatus': profile.get('coach_status'),
        'totalStudents': counts['totalStudents'],
        'totalSessions': counts['totalSessions'],
        'studentsWithBaseline': improvement['studentsWithBaseline'],
        'studentsRankedUp': improvement['studentsRankedUp'],
        'headline': improvement['headline'],
        'improvedGraphs': public_graphs,
    })


@app.get('/api/coaches/<coach_id>/improvement')
def get_coach_improvement(coach_id: str):
    """Named improvement stats for the coach's own workspace dashboard."""
    if not UUID_PATTERN.fullmatch(coach_id):
        abort(400, description='Invalid coach id')

    try:
        client = get_supabase()
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 503

    try:
        profile_rows = (
            client.table('profiles')
            .select('id, role')
            .eq('id', coach_id)
            .limit(1)
            .execute()
        ).data or []
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Coach improvement profile lookup failed coach=%s', coach_id)
        return jsonify({'error': f'Could not load profile: {exc}'}), 502

    if not profile_rows or (profile_rows[0].get('role') or '').lower() != 'coach':
        return jsonify({'error': 'Coach not found'}), 404

    try:
        improvement = build_coach_improvement(client, coach_id)
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 502

    return jsonify(improvement)


@app.get('/api/players/<player_id>/valorant-stats')
def get_valorant_stats(player_id: str):
    """Valorant stats for one player, cached for an hour.

    Reads the Riot ID with the service role because RLS hides
    player_game_accounts rows from every client except the player themselves.
    """
    if not UUID_PATTERN.fullmatch(player_id):
        abort(400, description='Invalid player id')

    try:
        client = get_supabase()
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 503

    try:
        return jsonify(build_valorant_stats_payload(client, player_id))
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 502


@app.get('/api/players/<player_id>/public-profile')
def get_public_profile(player_id: str):
    """Public-safe player card data — no auth required.

    Aggregates only: display name, session stats, endorsement counts,
    featured testimonials, verified flag, and Valorant summary. Never returns
    email, private notes, or unfeatured testimonials.
    """
    if not UUID_PATTERN.fullmatch(player_id):
        abort(400, description='Invalid player id')

    try:
        client = get_supabase()
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 503

    try:
        profile_rows = (
            client.table('profiles')
            .select('id, display_name, role')
            .eq('id', player_id)
            .limit(1)
            .execute()
        ).data or []
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Public profile lookup failed for player=%s', player_id)
        return jsonify({'error': f'Could not load profile: {exc}'}), 502

    if not profile_rows:
        return jsonify({'error': 'Player not found'}), 404

    profile = profile_rows[0]
    if (profile.get('role') or '').lower() != 'player':
        return jsonify({'error': 'Player not found'}), 404

    display_name = (profile.get('display_name') or '').strip() or 'Player'

    try:
        session_rows = (
            client.table('sessions')
            .select('created_at, duration_seconds')
            .eq('player_id', player_id)
            .in_('status', ['reviewing', 'completed'])
            .eq('hidden_from_player', False)
            .order('created_at', desc=False)
            .execute()
        ).data or []
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Public profile sessions failed for player=%s', player_id)
        return jsonify({'error': f'Could not load sessions: {exc}'}), 502

    training_seconds = 0.0
    for row in session_rows:
        try:
            duration = float(row.get('duration_seconds') or 0)
        except (TypeError, ValueError):
            duration = 0.0
        if duration > 0:
            training_seconds += duration

    training_since = session_rows[0].get('created_at') if session_rows else None

    try:
        endorsement_rows = (
            client.table('player_endorsements')
            .select('tag')
            .eq('player_id', player_id)
            .execute()
        ).data or []
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Public profile endorsements failed for player=%s', player_id)
        return jsonify({'error': f'Could not load endorsements: {exc}'}), 502

    skill_counts: Counter[str] = Counter()
    for row in endorsement_rows:
        tag = (row.get('tag') or '').strip()
        if tag:
            skill_counts[tag] += 1
    top_skills = [
        {'tag': tag, 'count': count}
        for tag, count in skill_counts.most_common(5)
    ]

    try:
        testimonial_rows = (
            client.table('player_testimonials')
            .select('id, text, created_at, coach:profiles!coach_id(display_name)')
            .eq('player_id', player_id)
            .eq('is_featured', True)
            .order('created_at', desc=True)
            .limit(3)
            .execute()
        ).data or []
    except Exception as exc:  # noqa: BLE001
        app.logger.exception('Public profile testimonials failed for player=%s', player_id)
        return jsonify({'error': f'Could not load testimonials: {exc}'}), 502

    featured = []
    for row in testimonial_rows:
        coach = row.get('coach')
        if isinstance(coach, list):
            coach = coach[0] if coach else None
        coach_name = ''
        if isinstance(coach, dict):
            coach_name = (coach.get('display_name') or '').strip()
        featured.append({
            'id': row.get('id'),
            'text': row.get('text') or '',
            'coachName': coach_name or 'Coach',
            'createdAt': row.get('created_at'),
        })

    verified = False
    try:
        account_rows = (
            client.table('player_game_accounts')
            .select('verified')
            .eq('player_id', player_id)
            .eq('game', 'valorant')
            .limit(1)
            .execute()
        ).data or []
        if account_rows:
            verified = bool(account_rows[0].get('verified'))
    except Exception:  # noqa: BLE001 — verified is optional on the card
        app.logger.exception('Public profile verified lookup failed for player=%s', player_id)

    valorant: Dict[str, Any] = {'linked': False}
    try:
        valorant = build_valorant_stats_payload(client, player_id)
    except Exception:  # noqa: BLE001 — card still works without Valorant
        app.logger.exception('Public profile Valorant failed for player=%s', player_id)

    teams: List[Dict[str, str]] = []
    try:
        team_member_rows = (
            client.table('team_members')
            .select(
                'team_id, team:teams!team_id(id, team_name, coach_id, coach:profiles!coach_id(display_name))'
            )
            .eq('player_id', player_id)
            .eq('status', 'accepted')
            .execute()
        ).data or []
        for row in team_member_rows:
            team = row.get('team')
            if isinstance(team, list):
                team = team[0] if team else None
            if not isinstance(team, dict):
                continue
            coach = team.get('coach')
            if isinstance(coach, list):
                coach = coach[0] if coach else None
            coach_name = ''
            if isinstance(coach, dict):
                coach_name = (coach.get('display_name') or '').strip()
            teams.append({
                'teamId': team.get('id') or row.get('team_id'),
                'teamName': (team.get('team_name') or '').strip() or 'Team',
                'coachDisplayName': coach_name or 'Coach',
            })
    except Exception:  # noqa: BLE001 — card still works without teams
        app.logger.exception('Public profile teams failed for player=%s', player_id)

    return jsonify({
        'playerId': player_id,
        'displayName': display_name,
        'sessionCount': len(session_rows),
        'trainingSeconds': training_seconds,
        'trainingSince': training_since,
        'verified': verified,
        'topSkills': top_skills,
        'featuredTestimonials': featured,
        'valorant': valorant,
        'teams': teams,
    })


def _normalize_mistake_text(text: Any) -> str:
    if text is None:
        return ''
    return str(text).strip()


def _similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a.lower(), b.lower()).ratio()


def cluster_mistake_texts(
    mistakes: List[Dict[str, Any]],
    threshold: float = 0.6,
    min_count: int = 2,
) -> List[Dict[str, Any]]:
    """Group similarly worded notes with difflib (no external API).

    min_count=2 keeps only recurring patterns (Top Mistakes); pass 1 to list
    every group, including one-offs (Good Plays).
    """
    groups: List[Dict[str, Any]] = []

    for raw in mistakes:
        text = _normalize_mistake_text(raw.get('text'))
        if not text:
            continue

        occurrence = {
            'text': text,
            'session_date': raw.get('session_date') or '',
            'session_number': raw.get('session_number'),
            'timestamp': raw.get('timestamp'),
            'player_id': raw.get('player_id'),
            'player_name': raw.get('player_name'),
        }

        best_idx: Optional[int] = None
        best_ratio = 0.0
        for idx, group in enumerate(groups):
            ratio = _similarity(text, group['label'])
            if ratio >= threshold and ratio > best_ratio:
                best_ratio = ratio
                best_idx = idx

        if best_idx is None:
            groups.append({
                'label': text,
                'occurrences': [occurrence],
                '_text_counts': Counter([text]),
            })
            continue

        group = groups[best_idx]
        group['occurrences'].append(occurrence)
        group['_text_counts'][text] += 1
        group['label'] = group['_text_counts'].most_common(1)[0][0]

    qualifying: List[Dict[str, Any]] = []
    for group in groups:
        count = len(group['occurrences'])
        if count < min_count:
            continue
        player_counts = Counter(
            (item.get('player_name') or item.get('player_id') or 'Team')
            for item in group['occurrences']
        )
        qualifying.append({
            'label': group['label'],
            'count': count,
            'occurrences': group['occurrences'],
            'player_breakdown': [
                {'player_name': name, 'count': player_count}
                for name, player_count in sorted(
                    player_counts.items(), key=lambda pair: (-pair[1], str(pair[0]).lower())
                )
            ],
        })

    qualifying.sort(key=lambda g: (-g['count'], g['label'].lower()))
    return qualifying


@app.post('/api/mistakes/cluster')
def cluster_mistakes():
    """Fuzzy-group recurring session notes via difflib.SequenceMatcher."""
    body = request.get_json(silent=True) or {}
    mistakes = body.get('mistakes')
    if not isinstance(mistakes, list):
        return jsonify({'error': 'Body must include a "mistakes" array'}), 400

    try:
        min_count = max(1, int(body.get('min_count', 2)))
    except (TypeError, ValueError):
        min_count = 2

    cleaned: List[Dict[str, Any]] = []
    for item in mistakes:
        if not isinstance(item, dict):
            continue
        cleaned.append({
            'text': item.get('text'),
            'session_date': item.get('session_date'),
            'session_number': item.get('session_number'),
            'timestamp': item.get('timestamp'),
            'player_id': item.get('player_id'),
            'player_name': item.get('player_name'),
        })

    groups = cluster_mistake_texts(cleaned, threshold=0.6, min_count=min_count)
    return jsonify({'groups': groups})


RECURRING_LOOKBACK = 5
# Scan this many prior sessions when hunting for ones that actually have notes
# (recent empty sessions must not hide older recurring mistakes).
RECURRING_SCAN_LIMIT = 40
RECURRING_THRESHOLD = 0.6
# Include live so an in-progress prior session with notes still counts; current
# session is always excluded by id.
WORKSPACE_SESSION_STATUSES = ('live', 'reviewing', 'completed')


def _match_text_against_history(
    text: str,
    historical: List[Dict[str, Any]],
    threshold: float = RECURRING_THRESHOLD,
) -> Dict[str, Any]:
    """Match one note text against prior-session mistake rows.

    historical entries: {text, session_id, session_number, session_date}
    """
    normalized = _normalize_mistake_text(text)
    empty = {
        'recurring': False,
        'label': normalized,
        'prior_sessions': [],
        'prior_session_count': 0,
    }
    if not normalized:
        return empty

    matched_by_session: Dict[str, Dict[str, Any]] = {}
    label_counts: Counter = Counter()

    for row in historical:
        hist_text = _normalize_mistake_text(row.get('text'))
        if not hist_text:
            continue
        if _similarity(normalized, hist_text) < threshold:
            continue
        session_id = str(row.get('session_id') or '')
        if not session_id or session_id in matched_by_session:
            if session_id:
                label_counts[hist_text] += 1
            continue
        matched_by_session[session_id] = {
            'session_id': session_id,
            'session_number': row.get('session_number'),
            'session_date': row.get('session_date') or '',
        }
        label_counts[hist_text] += 1

    if not matched_by_session:
        return empty

    label = label_counts.most_common(1)[0][0] if label_counts else normalized
    prior_sessions = sorted(
        matched_by_session.values(),
        key=lambda s: (s.get('session_number') is None, s.get('session_number') or 0),
    )
    return {
        'recurring': True,
        'label': label,
        'prior_sessions': prior_sessions,
        'prior_session_count': len(prior_sessions),
    }


def _load_prior_mistake_history(
    *,
    coach_id: str,
    player_id: str,
    current_session_id: str,
) -> List[Dict[str, Any]]:
    """Mistake notes from up to the last N prior sessions that have mistakes.

    Empty recent sessions are skipped so older recurring notes still surface.
    Session numbers use the full coach–player history (oldest = Session 1),
    including Team Review sessions this player joined.
    """
    client = get_supabase()
    result = (
        client.table('sessions')
        .select('id, created_at, status, player_id')
        .eq('coach_id', coach_id)
        .eq('player_id', player_id)
        .in_('status', list(WORKSPACE_SESSION_STATUSES))
        .order('created_at', desc=True)
        .execute()
    )
    rows = list(result.data or [])
    one_to_one_ids = {
        str(row['id']) for row in rows if row.get('id')
    }

    try:
        participant_result = (
            client.table('session_participants')
            .select('session_id')
            .eq('player_id', player_id)
            .execute()
        )
        team_session_ids = [
            str(row['session_id'])
            for row in (participant_result.data or [])
            if row.get('session_id')
        ]
    except Exception as exc:  # pragma: no cover
        print(f'[recurring-check] team participant lookup failed: {exc}')
        team_session_ids = []

    team_ids: Set[str] = set()
    if team_session_ids:
        team_result = (
            client.table('sessions')
            .select('id, created_at, status, player_id')
            .eq('coach_id', coach_id)
            .eq('session_type', 'team_review')
            .in_('status', list(WORKSPACE_SESSION_STATUSES))
            .in_('id', team_session_ids)
            .execute()
        )
        for row in team_result.data or []:
            sid = str(row.get('id') or '')
            if not sid or sid in one_to_one_ids:
                continue
            rows.append(row)
            team_ids.add(sid)

    rows.sort(key=lambda r: r.get('created_at') or '', reverse=True)

    # Oldest = Session 1 across the full history (workspace convention).
    oldest_first = list(reversed(rows))
    number_by_id = {
        str(row['id']): index + 1
        for index, row in enumerate(oldest_first)
        if row.get('id')
    }

    prior_candidates: List[Dict[str, Any]] = []
    for row in rows:
        sid = str(row.get('id') or '')
        if not sid or sid == current_session_id:
            continue
        prior_candidates.append(row)
        if len(prior_candidates) >= RECURRING_SCAN_LIMIT:
            break

    if not prior_candidates:
        print(
            f'[recurring-check] no prior sessions coach={coach_id[:8]} '
            f'player={player_id[:8]} current={current_session_id[:8]}'
        )
        return []

    candidate_ids = [str(row['id']) for row in prior_candidates if row.get('id')]
    notes_result = (
        client.table('session_notes')
        .select('session_id, text, video_timestamp, player_id')
        .eq('category', 'mistake')
        .in_('session_id', candidate_ids)
        .execute()
    )

    notes_by_session: Dict[str, List[Dict[str, Any]]] = {}
    for note in notes_result.data or []:
        text = _normalize_mistake_text(note.get('text'))
        if not text:
            continue
        session_id = str(note.get('session_id') or '')
        if not session_id:
            continue
        if session_id in team_ids:
            note_player = str(note.get('player_id') or '')
            if note_player != player_id:
                continue
        notes_by_session.setdefault(session_id, []).append(note)

    # Newest-first candidates; keep only sessions that have mistake text, up to lookback.
    selected_ids: List[str] = []
    for row in prior_candidates:
        sid = str(row['id'])
        if sid not in notes_by_session:
            continue
        selected_ids.append(sid)
        if len(selected_ids) >= RECURRING_LOOKBACK:
            break

    date_by_id = {
        str(row['id']): row.get('created_at') or '' for row in prior_candidates
    }
    historical: List[Dict[str, Any]] = []
    for session_id in selected_ids:
        for note in notes_by_session.get(session_id, []):
            text = _normalize_mistake_text(note.get('text'))
            if not text:
                continue
            historical.append({
                'text': text,
                'session_id': session_id,
                'session_number': number_by_id.get(session_id),
                'session_date': date_by_id.get(session_id, ''),
            })

    print(
        f'[recurring-check] coach={coach_id[:8]} player={player_id[:8]} '
        f'candidates={len(candidate_ids)} with_notes={len(notes_by_session)} '
        f'selected={len(selected_ids)} hist_notes={len(historical)}'
    )
    return historical


@app.post('/api/mistakes/recurring-check')
def recurring_mistake_check():
    """Fuzzy-match note text(s) against prior coach–player mistake history."""
    body = request.get_json(silent=True) or {}
    coach_id = str(body.get('coach_id') or '').strip()
    player_id = str(body.get('player_id') or '').strip()
    current_session_id = str(body.get('current_session_id') or '').strip()

    if not coach_id or not UUID_PATTERN.fullmatch(coach_id):
        return jsonify({'error': 'Valid coach_id is required'}), 400
    if not player_id or not UUID_PATTERN.fullmatch(player_id):
        return jsonify({'error': 'Valid player_id is required'}), 400
    if not current_session_id or not UUID_PATTERN.fullmatch(current_session_id):
        return jsonify({'error': 'Valid current_session_id is required'}), 400

    texts_raw = body.get('texts')
    single_text = body.get('text')
    texts: List[str] = []
    if isinstance(texts_raw, list):
        texts = [str(t) for t in texts_raw if t is not None and str(t).strip()]
    elif single_text is not None and str(single_text).strip():
        texts = [str(single_text)]
    else:
        return jsonify({'error': 'Body must include "text" or a non-empty "texts" array'}), 400

    try:
        historical = _load_prior_mistake_history(
            coach_id=coach_id,
            player_id=player_id,
            current_session_id=current_session_id,
        )
    except Exception as exc:  # pragma: no cover
        print(f'[recurring-check] history load failed: {exc}')
        return jsonify({'error': 'Failed to load session history'}), 500

    if len(texts) == 1 and not isinstance(texts_raw, list):
        match = _match_text_against_history(texts[0], historical)
        print(
            f'[recurring-check] text={texts[0]!r:.40} recurring={match["recurring"]} '
            f'prior={match["prior_session_count"]}'
        )
        return jsonify(match)

    matches: Dict[str, Any] = {}
    for text in texts:
        matches[text] = _match_text_against_history(text, historical)
    return jsonify({'matches': matches})


import sys
import replay_jobs
replay_jobs.application_module = sys.modules[__name__]
app.register_blueprint(replay_jobs.routes)


if __name__ == '__main__':
    debug = os.environ.get('FLASK_DEBUG', '').strip().lower() in {'1', 'true', 'yes'}
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', '5000')), debug=debug, threaded=True)
