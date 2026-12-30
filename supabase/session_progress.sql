-- Run in the Supabase SQL Editor once (after sessions exists).
-- Per-player playback position, used to resume Review Mode and to decide
-- whether a session is still "NEW" (no row = never opened).

create table if not exists public.session_progress (
  session_id uuid not null references public.sessions(id) on delete cascade,
  player_id uuid not null references public.profiles(id) on delete cascade,
  last_position numeric not null default 0,
  viewed_at timestamptz not null default now(),
  primary key (session_id, player_id)
);

create index if not exists session_progress_player_id_idx
  on public.session_progress (player_id);

alter table public.session_progress enable row level security;

drop policy if exists "session_progress_all_own" on public.session_progress;
create policy "session_progress_all_own"
  on public.session_progress for all
  to authenticated
  using (auth.uid() = player_id)
  with check (auth.uid() = player_id);

notify pgrst, 'reload schema';
