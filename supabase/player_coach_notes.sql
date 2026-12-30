-- Run in the Supabase SQL Editor once (after profiles exists).
-- Player-private reflections about training with one coach.
-- The coach must never be able to read these — RLS is the only gate.

create table if not exists public.player_coach_notes (
  player_id uuid not null references public.profiles(id) on delete cascade,
  coach_id uuid not null references public.profiles(id) on delete cascade,
  notes text,
  updated_at timestamptz not null default now(),
  primary key (player_id, coach_id)
);

alter table public.player_coach_notes enable row level security;

drop policy if exists "player_coach_notes_all_own" on public.player_coach_notes;
create policy "player_coach_notes_all_own"
  on public.player_coach_notes for all
  to authenticated
  using (auth.uid() = player_id)
  with check (auth.uid() = player_id);

notify pgrst, 'reload schema';
