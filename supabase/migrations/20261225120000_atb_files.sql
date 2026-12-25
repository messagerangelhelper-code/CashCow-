-- All Things Biblical: paid digital downloads (ringtones). Only the server (service key) reads these;
-- RLS is on with no policies, so the public API can't list or fetch them.
create table if not exists public.atb_files (
  id text primary key,            -- e.g. 'well-done.mp3'
  mime text not null,
  data bytea not null,
  created_at timestamptz not null default now()
);
alter table public.atb_files enable row level security;
revoke all on public.atb_files from anon, authenticated;
