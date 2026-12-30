import unittest
from unittest.mock import patch

from botocore.exceptions import ClientError

import web_app


SESSION_ID = '123e4567-e89b-42d3-a456-426614174000'
COACH_ID = '123e4567-e89b-42d3-a456-426614174001'
PLAYER_ID = '123e4567-e89b-42d3-a456-426614174002'
UPLOAD_ID = '123e4567-e89b-42d3-a456-426614174003'
OTHER_PLAYER_ID = '123e4567-e89b-42d3-a456-426614174004'


class FakeQuery:
    def __init__(self, client, table):
        self.client = client
        self.table_name = table
        self.operation = 'select'

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, *_args, **_kwargs):
        return self

    def lt(self, *_args, **_kwargs):
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def is_(self, *_args, **_kwargs):
        return self

    def update(self, *_args, **_kwargs):
        self.operation = 'update'
        return self

    def insert(self, *_args, **_kwargs):
        self.operation = 'insert'
        return self

    def execute(self):
        if self.operation != 'select':
            return type('Response', (), {'data': []})()
        data = self.client.rows.get(self.table_name, [])
        return type('Response', (), {'data': data})()


class FakeSupabase:
    def __init__(self, session, role, upload=None):
        self.rows = {
            'sessions': [session],
            'profiles': [{'role': role}],
            'r2_video_uploads': [upload] if upload else [],
            'session_participants': [],
        }

    def table(self, name):
        return FakeQuery(self, name)


def session_row(**values):
    row = {
        'id': SESSION_ID,
        'coach_id': COACH_ID,
        'player_id': None,
        'session_type': 'solo_recording',
        'status': 'uploading',
        'video_url': None,
        'student_upload_requested': True,
        'link_shared_at': '2026-12-22T00:00:00+00:00',
        'hidden_from_coach': False,
        'hidden_from_player': False,
    }
    row.update(values)
    return row


def upload_row(**values):
    row = {
        'id': UPLOAD_ID,
        'session_id': SESSION_ID,
        'owner_id': COACH_ID,
        'bucket_name': 'vodly-videos',
        'object_key': f'owners/{COACH_ID}/uploads/{UPLOAD_ID}.mp4',
        'r2_upload_id': 'r2-multipart-id',
        'original_filename': 'ranked-game.mp4',
        'file_size': 16 * 1024 * 1024,
        'content_type': 'video/mp4',
        'status': 'uploading',
    }
    row.update(values)
    return row


class R2SessionUploadTests(unittest.TestCase):
    def setUp(self):
        self.client = web_app.app.test_client()

    def test_upload_and_playback_require_authentication(self):
        with patch.object(web_app, 'get_supabase', return_value=FakeSupabase(session_row(), 'player')), \
             patch.object(web_app, 'authenticated_user_id', return_value=None):
            upload_response = self.client.post(
                f'/api/r2/sessions/{SESSION_ID}/upload/init',
                json={'filename': 'clip.mp4', 'size': 100, 'content_type': 'video/mp4'},
            )
            playback_response = self.client.get(
                f'/api/r2/sessions/{SESSION_ID}/video-access'
            )

        self.assertEqual(upload_response.status_code, 401)
        self.assertEqual(playback_response.status_code, 401)

    def test_another_user_cannot_initiate_an_upload(self):
        client = FakeSupabase(
            session_row(player_id=PLAYER_ID, student_upload_requested=False),
            'player',
        )
        with patch.object(web_app, 'get_supabase', return_value=client), \
             patch.object(web_app, 'authenticated_user_id', return_value=OTHER_PLAYER_ID):
            response = self.client.post(
                f'/api/r2/sessions/{SESSION_ID}/upload/init',
                json={'filename': 'clip.mp4', 'size': 100, 'content_type': 'video/mp4'},
            )

        self.assertEqual(response.status_code, 403)

    def test_oversized_file_is_rejected_before_starting_multipart_upload(self):
        client = FakeSupabase(session_row(), 'coach')
        with patch.object(web_app, 'get_supabase', return_value=client), \
             patch.object(web_app, 'authenticated_user_id', return_value=COACH_ID), \
             patch.dict('os.environ', {'R2_MAX_UPLOAD_BYTES': '10'}), \
             patch.object(web_app.r2_storage, 'initiate_multipart') as initiate:
            response = self.client.post(
                f'/api/r2/sessions/{SESSION_ID}/upload/init',
                json={'filename': 'clip.mp4', 'size': 11, 'content_type': 'video/mp4'},
            )

        self.assertEqual(response.status_code, 413)
        initiate.assert_not_called()

    def test_completed_part_size_mismatch_is_rejected(self):
        client = FakeSupabase(session_row(), 'coach', upload_row())
        not_found = ClientError({'Error': {'Code': '404'}}, 'HeadObject')
        with patch.object(web_app, 'get_supabase', return_value=client), \
             patch.object(web_app, 'authenticated_user_id', return_value=COACH_ID), \
             patch.object(web_app.r2_storage, 'head_object', side_effect=not_found), \
             patch.object(
                 web_app.r2_storage,
                 'list_parts',
                 return_value=[{'PartNumber': 1, 'ETag': '"etag"', 'Size': 5}],
             ), \
             patch.object(web_app.r2_storage, 'finish_multipart') as finish:
            response = self.client.post(
                f'/api/r2/sessions/{SESSION_ID}/upload/complete',
                json={'upload_id': UPLOAD_ID},
            )

        self.assertEqual(response.status_code, 400)
        finish.assert_not_called()

    def test_owner_can_cancel_multipart_upload(self):
        client = FakeSupabase(session_row(), 'coach', upload_row())
        with patch.object(web_app, 'get_supabase', return_value=client), \
             patch.object(web_app, 'authenticated_user_id', return_value=COACH_ID), \
             patch.object(web_app.r2_storage, 'cancel_multipart') as cancel:
            response = self.client.delete(
                f'/api/r2/sessions/{SESSION_ID}/upload/{UPLOAD_ID}',
                headers={'Authorization': 'Bearer test-token'},
            )

        self.assertEqual(response.status_code, 200)
        cancel.assert_called_once_with(upload_row()['object_key'], 'r2-multipart-id')

    def test_user_cannot_cancel_another_users_multipart_upload(self):
        client = FakeSupabase(session_row(), 'player', upload_row(owner_id=COACH_ID))
        with patch.object(web_app, 'get_supabase', return_value=client), \
             patch.object(web_app, 'authenticated_user_id', return_value=PLAYER_ID), \
             patch.object(web_app.r2_storage, 'cancel_multipart') as cancel:
            response = self.client.delete(
                f'/api/r2/sessions/{SESSION_ID}/upload/{UPLOAD_ID}',
                headers={'Authorization': 'Bearer test-token'},
            )

        self.assertEqual(response.status_code, 403)
        cancel.assert_not_called()

    def test_cleanup_never_aborts_or_removes_completed_objects(self):
        client = FakeSupabase(session_row(), 'coach', upload_row())
        with patch.object(
            web_app.r2_storage,
            'head_object',
            return_value={'ContentLength': 16 * 1024 * 1024},
        ), patch.object(web_app.r2_storage, 'cancel_multipart') as cancel:
            aborted = web_app.cleanup_abandoned_r2_multipart_uploads(client)

        self.assertEqual(aborted, 0)
        cancel.assert_not_called()

    def test_duplicate_completion_returns_existing_ready_video(self):
        reference = f"r2://vodly-videos/{upload_row()['object_key']}"
        client = FakeSupabase(
            session_row(
                player_id=PLAYER_ID,
                status='live',
                video_url=reference,
            ),
            'player',
            upload_row(owner_id=PLAYER_ID, status='ready'),
        )
        with patch.object(web_app, 'get_supabase', return_value=client), \
             patch.object(web_app, 'authenticated_user_id', return_value=PLAYER_ID), \
             patch.object(web_app.r2_storage, 'head_object') as head, \
             patch.object(web_app.r2_storage, 'finish_multipart') as finish:
            response = self.client.post(
                f'/api/r2/sessions/{SESSION_ID}/upload/complete',
                json={'upload_id': UPLOAD_ID},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['video_url'], reference)
        head.assert_not_called()
        finish.assert_not_called()

    def test_private_playback_rejects_non_session_users(self):
        client = FakeSupabase(
            session_row(video_url=f'r2://vodly-videos/{upload_row()["object_key"]}'),
            'player',
            upload_row(),
        )
        with patch.object(web_app, 'get_supabase', return_value=client), \
             patch.object(web_app, 'authenticated_user_id', return_value=PLAYER_ID), \
             patch.object(web_app.r2_storage, 'signed_get_url') as sign:
            response = self.client.get(
                f'/api/r2/sessions/{SESSION_ID}/video-access',
                headers={'Authorization': 'Bearer test-token'},
            )

        self.assertEqual(response.status_code, 403)
        sign.assert_not_called()

    def test_authorized_session_player_receives_temporary_playback_url(self):
        object_key = upload_row()['object_key']
        reference = f'r2://vodly-videos/{object_key}'
        client = FakeSupabase(
            session_row(player_id=PLAYER_ID, status='live', video_url=reference),
            'player',
            upload_row(owner_id=PLAYER_ID, status='ready'),
        )
        with patch.object(web_app, 'get_supabase', return_value=client), \
             patch.object(web_app, 'authenticated_user_id', return_value=PLAYER_ID), \
             patch.object(
                 web_app.r2_storage,
                 'signed_get_url',
                 return_value='https://r2.example/temporary',
             ) as sign:
            response = self.client.get(
                f'/api/r2/sessions/{SESSION_ID}/video-access',
                headers={'Authorization': 'Bearer test-token'},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['expires_in'], 3600)
        sign.assert_called_once_with(object_key)

    def test_legacy_video_source_is_not_rewritten_as_r2(self):
        client = FakeSupabase(
            session_row(
                player_id=PLAYER_ID,
                video_url='https://legacy-storage.example/video.mp4',
            ),
            'player',
        )
        with patch.object(web_app, 'get_supabase', return_value=client), \
             patch.object(web_app, 'authenticated_user_id', return_value=PLAYER_ID), \
             patch.object(web_app.r2_storage, 'signed_get_url') as sign:
            response = self.client.get(
                f'/api/r2/sessions/{SESSION_ID}/video-access',
                headers={'Authorization': 'Bearer test-token'},
            )

        self.assertEqual(response.status_code, 404)
        sign.assert_not_called()


if __name__ == '__main__':
    unittest.main()
