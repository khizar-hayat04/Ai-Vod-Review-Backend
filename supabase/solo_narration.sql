-- Run this migration in the Supabase SQL editor before enabling solo narration.
-- Canonical migration lives in VOD-Project-FE/supabase/migrations/20260911000000_solo_narration.sql.

alter table public.sessions
  add column if not exists narration_video_url text null,
  add column if not exists narration_duration_seconds numeric null,
  add column if not exists narration_status text null;

alter table public.sessions drop constraint if exists sessions_narration_status_check;
alter table public.sessions add constraint sessions_narration_status_check
  check (narration_status is null or narration_status in ('recording', 'processing', 'ready', 'failed'));

drop table if exists public.session_narration_timeline;
alter table public.sessions drop column if exists narration_audio_url;

notify pgrst, 'reload schema';