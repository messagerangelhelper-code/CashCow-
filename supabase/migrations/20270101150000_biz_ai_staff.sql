-- CashCow AI Staff: which AI workers each business has on the job, and the morning report log.

create table if not exists public.biz_ai_staff (
  owner_id uuid not null,
  worker text not null check (worker in ('billing', 'manager', 'social')),
  status text not null default 'on' check (status in ('on', 'paused')),
  settings jsonb not null default '{}'::jsonb,
  hired_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  primary key (owner_id, worker)
);
alter table public.biz_ai_staff enable row level security;

create table if not exists public.biz_ai_report_log (
  owner_id uuid not null,
  day date not null,
  sent_at timestamptz not null default now(),
  primary key (owner_id, day)
);
alter table public.biz_ai_report_log enable row level security;

-- Only the server (service_role) reads and writes these tables.
revoke all on public.biz_ai_staff from anon, authenticated;
revoke all on public.biz_ai_report_log from anon, authenticated;
