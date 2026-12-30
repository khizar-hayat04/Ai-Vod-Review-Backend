-- Stream Review session type (run in Supabase SQL Editor).
-- Live, unrecorded-upload reviews: coach + player join a shared room directly.
-- Safe to re-run.

alter table public.sessions drop constraint if exists sessions_session_type_check;
alter table public.sessions add constraint sessions_session_type_check
  check (session_type in ('live', 'solo_recording', 'stream_review'));

-- Additive SELECT: any authenticated user can read an unclaimed stream_review
-- link (status=live, player_id null). Existing coach/player policies stay intact.
drop policy if exists "sessions_select_unclaimed_stream_review" on public.sessions;
create policy "sessions_select_unclaimed_stream_review"
  on public.sessions
  for select
  to authenticated
  using (
    session_type = 'stream_review'
    and status = 'live'
    and player_id is null
  );

-- Additive UPDATE: first opener may claim player_id on that same unclaimed row.
-- USING allows the UPDATE to see the row; WITH CHECK requires they become player_id.
drop policy if exists "sessions_update_claim_stream_review" on public.sessions;
create policy "sessions_update_claim_stream_review"
  on public.sessions
  for update
  to authenticated
  using (
    session_type = 'stream_review'
    and status = 'live'
    and player_id is null
  )
  with check (
    session_type = 'stream_review'
    and status = 'live'
    and auth.uid() = player_id
  );

-- ---------------------------------------------------------------------------
-- Verify (run after applying):
--   select policyname, cmd, qual, with_check
--   from pg_policies
--   where tablename = 'sessions'
--   order by policyname;
-- ---------------------------------------------------------------------------
