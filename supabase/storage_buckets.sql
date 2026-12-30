-- Public buckets for gameplay VODs, coach explanation audio, and team logos.
-- Run once in the Supabase SQL editor (or via migration).
-- Flask uploads with the service role key (bypasses RLS); clients play via public URLs.

insert into storage.buckets (id, name, public)
values
  ('gameplay-videos', 'gameplay-videos', true),
  ('explanation-audio', 'explanation-audio', true),
  ('team-logos', 'team-logos', true)
on conflict (id) do update
set public = excluded.public;

-- Public read for playback (video_url / audio_url stored on sessions & explanations).
-- Inserts are performed by Flask with SUPABASE_SERVICE_ROLE_KEY (bypasses RLS).
drop policy if exists "gameplay_videos_public_read" on storage.objects;
create policy "gameplay_videos_public_read"
  on storage.objects
  for select
  using (bucket_id = 'gameplay-videos');

drop policy if exists "explanation_audio_public_read" on storage.objects;
create policy "explanation_audio_public_read"
  on storage.objects
  for select
  using (bucket_id = 'explanation-audio');

drop policy if exists "team_logos_public_read" on storage.objects;
create policy "team_logos_public_read"
  on storage.objects
  for select
  using (bucket_id = 'team-logos');

drop policy if exists "team_logos_coach_insert" on storage.objects;
create policy "team_logos_coach_insert"
  on storage.objects
  for insert to authenticated
  with check (
    bucket_id = 'team-logos'
    and public.is_team_coach((storage.foldername(name))[1]::uuid, auth.uid())
  );

drop policy if exists "team_logos_coach_update" on storage.objects;
create policy "team_logos_coach_update"
  on storage.objects
  for update to authenticated
  using (
    bucket_id = 'team-logos'
    and public.is_team_coach((storage.foldername(name))[1]::uuid, auth.uid())
  )
  with check (
    bucket_id = 'team-logos'
    and public.is_team_coach((storage.foldername(name))[1]::uuid, auth.uid())
  );
