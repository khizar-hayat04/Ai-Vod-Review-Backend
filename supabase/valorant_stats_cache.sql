-- Server-side cache for a player's Valorant stats.
--
-- The Flask endpoint GET /api/players/<player_id>/valorant-stats reads this
-- first and only calls the upstream stats API when the row is missing or
-- older than one hour, which keeps us well inside the provider's rate limit.
--
--   stats       the normalised payload the endpoint returns to the client
--   fetched_at  when that payload was pulled from the provider

create table if not exists public.valorant_stats_cache (
  player_id uuid primary key references public.profiles(id) on delete cascade,
  stats jsonb not null,
  fetched_at timestamptz not null default now()
);

-- Lets a future sweep job find rows that need refreshing.
create index if not exists valorant_stats_cache_fetched_at_idx
  on public.valorant_stats_cache (fetched_at);

alter table public.valorant_stats_cache enable row level security;

-- No policies on purpose: only the Flask backend touches this table, and it
-- uses the service role key, which bypasses RLS. Enabling RLS with no policy
-- means no browser client can read or write the cache directly.

notify pgrst, 'reload schema';
