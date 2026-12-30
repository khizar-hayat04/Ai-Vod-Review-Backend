-- Soft-hide sessions per role (player remove must not erase coach history).
alter table public.sessions
  add column if not exists hidden_from_player boolean not null default false;

alter table public.sessions
  add column if not exists hidden_from_coach boolean not null default false;
