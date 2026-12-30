import unittest
from unittest.mock import patch

import web_app

STUDENT = '123e4567-e89b-42d3-a456-426614174002'
OTHER = '123e4567-e89b-42d3-a456-426614174004'
COACH = '123e4567-e89b-42d3-a456-426614174001'
COACH_2 = '123e4567-e89b-42d3-a456-426614174005'
SUBMISSION = '123e4567-e89b-42d3-a456-426614174007'
UPLOAD_REF = '123e4567e89b42d3a456426614174006'


class Query:
    def __init__(self, rows):
        self.rows = rows
        self.operation = 'select'

    def select(self, *_args, **_kwargs): return self
    def eq(self, *_args, **_kwargs): return self
    def limit(self, *_args, **_kwargs): return self
    def update(self, *_args, **_kwargs): self.operation = 'update'; return self
    def insert(self, *_args, **_kwargs): self.operation = 'insert'; return self
    def execute(self):
        return type('Response', (), {'data': self.rows if self.operation == 'select' else []})()


class Client:
    def __init__(self, uploads=None):
        self.uploads = uploads or []

    def table(self, name):
        return Query(self.uploads if name == 'gameplay_r2_uploads' else [])


class AccessQuery:
    def __init__(self, rows): self.rows = rows
    def select(self, *_args, **_kwargs): return self
    def eq(self, *_args, **_kwargs): return self
    def limit(self, *_args, **_kwargs): return self
    def execute(self): return type('Response', (), {'data': self.rows})()


class PlaybackClient:
    def table(self, name):
        if name == 'gameplay_submissions':
            return AccessQuery([{'id': SUBMISSION, 'student_id': STUDENT, 'coach_id': COACH,
                                 'storage_path': 'r2://vodly-videos/private/clip.mp4'}])
        return AccessQuery([{'role': 'coach'}])


def upload(owner=STUDENT, coaches=None, status='object_ready'):
    return {
        'id': UPLOAD_REF, 'owner_id': owner, 'bucket_name': 'vodly-videos',
        'object_key': f'owners/{owner}/gameplay/{UPLOAD_REF}.mp4',
        'r2_upload_id': 'multipart-id', 'original_filename': 'clip.mp4',
        'file_size': 32, 'content_type': 'video/mp4', 'gameplay_id': 'a' * 64,
        'coach_ids': coaches or [COACH, COACH_2], 'duration_seconds': 12.0, 'status': status,
    }


class GameplayR2UploadTests(unittest.TestCase):
    def setUp(self):
        self.http = web_app.app.test_client()

    def test_selected_coaches_are_validated_as_a_set_and_size_limit_applies(self):
        gameplay_id = web_app.gameplay_source_identifier('clip.mp4', 33, 4)
        metadata, problem = web_app.valid_gameplay_metadata({
            'filename': 'clip.mp4', 'size': 33, 'last_modified': 4,
            'source_path': 'clip.mp4', 'gameplay_id': gameplay_id,
            'coach_ids': [COACH, COACH_2, COACH],
        }, STUDENT)
        self.assertIsNone(problem)
        self.assertEqual(metadata['coach_ids'], [COACH, COACH_2])

    def test_part_signing_is_bound_to_upload_owner(self):
        client = Client([upload(owner=OTHER)])
        with patch.object(web_app, 'gameplay_submission_student_context', return_value=(client, STUDENT, None)), \
             patch.object(web_app.r2_storage, 'sign_part') as sign:
            response = self.http.post(
                f'/api/gameplay-r2-uploads/{UPLOAD_REF}/upload/sign-part',
                json={'upload_id': UPLOAD_REF, 'part_number': 1},
            )
        self.assertEqual(response.status_code, 403)
        sign.assert_not_called()

    def test_unconnected_coach_selection_is_rejected_before_multipart_creation(self):
        source_path = 'clip.mp4'
        gameplay_id = web_app.gameplay_source_identifier(source_path, 32, 4)
        client = Client()
        with patch.object(web_app, 'gameplay_submission_student_context', return_value=(client, STUDENT, None)), \
             patch.object(web_app, 'gameplay_submission_connection_problem', return_value=('', 403)), \
             patch.object(web_app.r2_storage, 'initiate_multipart') as initiate:
            response = self.http.post(
                f'/api/gameplay-r2-uploads/{UPLOAD_REF}/upload/init',
                json={'filename': 'clip.mp4', 'size': 32, 'last_modified': 4,
                      'source_path': source_path, 'gameplay_id': gameplay_id,
                      'coach_ids': [COACH, COACH_2]},
            )
        self.assertEqual(response.status_code, 403)
        initiate.assert_not_called()

    def test_repeated_completion_reuses_one_object_for_each_selected_coach(self):
        item = upload()
        client = Client([item])
        record = {'status': 'submitted', 'submission_id': '123e4567-e89b-42d3-a456-426614174011',
                  'submitted_at': '2026-01-01T00:00:00Z'}
        with patch.object(web_app, 'gameplay_submission_student_context', return_value=(client, STUDENT, None)), \
             patch.object(web_app, 'gameplay_submission_connection_problem', return_value=None), \
             patch.object(web_app, 'create_gameplay_submission_record', return_value=record) as create, \
             patch.object(web_app.r2_storage, 'head_object', return_value={
                 'ContentLength': 32, 'ContentType': 'video/mp4',
                 'Metadata': {'owner-id': STUDENT, 'upload-id': UPLOAD_REF},
             }), \
             patch.object(web_app.r2_storage, 'read_object_prefix', return_value=b'\0\0\0\0ftypisom'), \
             patch.object(web_app.r2_storage, 'finish_multipart') as finish:
            first = self.http.post(f'/api/gameplay-r2-uploads/{UPLOAD_REF}/upload/complete')
            second = self.http.post(f'/api/gameplay-r2-uploads/{UPLOAD_REF}/upload/complete')
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(first.get_json()['submissions']), 2)
        self.assertEqual(create.call_count, 4)
        finish.assert_not_called()

    def test_upload_limit_is_checked_before_multipart_creation(self):
        source_path = 'clip.mp4'
        gameplay_id = web_app.gameplay_source_identifier(source_path, 11, 4)
        with patch.object(web_app, 'gameplay_submission_student_context', return_value=(Client(), STUDENT, None)), \
             patch.object(web_app, 'gameplay_submission_connection_problem', return_value=None), \
             patch.dict('os.environ', {'R2_MAX_UPLOAD_BYTES': '10'}), \
             patch.object(web_app.r2_storage, 'initiate_multipart') as initiate:
            response = self.http.post(
                f'/api/gameplay-r2-uploads/{UPLOAD_REF}/upload/init',
                json={'filename': 'clip.mp4', 'size': 11, 'last_modified': 4,
                      'source_path': source_path, 'gameplay_id': gameplay_id, 'coach_ids': [COACH]},
            )
        self.assertEqual(response.status_code, 413)
        initiate.assert_not_called()

    def test_database_finalization_failure_keeps_completed_r2_object(self):
        client = Client([upload()])
        with patch.object(web_app, 'gameplay_submission_student_context', return_value=(client, STUDENT, None)), \
             patch.object(web_app, 'gameplay_submission_connection_problem', return_value=None), \
             patch.object(web_app, 'create_gameplay_submission_record', side_effect=RuntimeError('db unavailable')), \
             patch.object(web_app.r2_storage, 'head_object', return_value={
                 'ContentLength': 32, 'ContentType': 'video/mp4',
                 'Metadata': {'owner-id': STUDENT, 'upload-id': UPLOAD_REF},
             }), \
             patch.object(web_app.r2_storage, 'read_object_prefix', return_value=b'\0\0\0\0ftypisom'), \
             patch.object(web_app.r2_storage, 'finish_multipart') as finish, \
             patch.object(web_app.r2_storage, 'cancel_multipart') as cancel:
            response = self.http.post(f'/api/gameplay-r2-uploads/{UPLOAD_REF}/upload/complete')
        self.assertEqual(response.status_code, 503)
        finish.assert_not_called()
        cancel.assert_not_called()

    def test_unrelated_user_cannot_get_submission_playback_url(self):
        with patch.object(web_app, 'get_supabase', return_value=PlaybackClient()), \
             patch.object(web_app, 'authenticated_user_id', return_value=OTHER), \
             patch.object(web_app.r2_storage, 'signed_get_url') as sign:
            response = self.http.get(f'/api/gameplay-submissions/{SUBMISSION}/video-access')
        self.assertEqual(response.status_code, 403)
        sign.assert_not_called()


if __name__ == '__main__':
    unittest.main()
