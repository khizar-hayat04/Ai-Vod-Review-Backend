-- Already applied in Supabase. Kept here as the source of truth for the table;
-- safe to re-run on a fresh project.
--
-- Generic link between a player and their account in an external game.
-- One row per player per game: Riot ID today, Steam/Activision/etc. later.
--
--   game        lowercase key, e.g. 'valorant', 'league_of_legends', 'cs2'
--   handle      the account handle as the player types it, e.g. 'Name#TAG'
--   external_id stable provider id (Riot PUUID, SteamID64) once resolved
--   metadata    provider extras (region, shard, last sync) without new columns
--   verified    set once account ownership has been proven
--
-- external_id, metadata and verified are reserved: nothing writes them yet.

create table if not exists public.player_game_accounts (
  player_id uuid not null references public.profiles(id) on delete cascade,
  game text not null,
  handle text not null,
  external_id text null,
  metadata jsonb not null default '{}'::jsonb,
  verified boolean not null default false,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  primary key (player_id, game)
);

create index if not exists player_game_accounts_game_idx
  on public.player_game_accounts (game);

-- Lets a future stat job look a player up by resolved provider id.
create index if not exists player_game_accounts_external_id_idx
  on public.player_game_accounts (game, external_id)
  where external_id is not null;

alter table public.player_game_accounts enable row level security;

-- Players manage their own links.
drop policy if exists "player_game_accounts_all_own" on public.player_game_accounts;
create policy "player_game_accounts_all_own"
  on public.player_game_accounts for all
  to authenticated
  using (auth.uid() = player_id)
  with check (auth.uid() = player_id);

-- A coach may read a player's game account only if they have actually had a
-- session together — not any coach on the platform.
drop policy if exists "player_game_accounts_select_coach" on public.player_game_accounts;
create policy "player_game_accounts_select_coach"
  on public.player_game_accounts for select
  to authenticated
  using (
    exists (
      select 1 from public.sessions s
      where s.player_id = player_game_accounts.player_id
        and s.coach_id = auth.uid()
    )
  );

notify pgrst, 'reload schema';
