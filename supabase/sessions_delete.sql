-- Allow coach or player on a session to delete it (workspace cleanup).
-- Notes/explanations cascade via FK on delete.

drop policy if exists "sessions_delete_participants" on public.sessions;
create policy "sessions_delete_participants"
  on public.sessions
  for delete
  to authenticated
  using (
    auth.uid() = coach_id
    or auth.uid() = player_id
  );
