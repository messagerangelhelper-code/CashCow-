-- Morning report: one short daily email to the CashCow admin with what happened since yesterday.

create table if not exists public.cc_report_log (
  day date primary key,
  sent_at timestamptz not null default now()
);
alter table public.cc_report_log enable row level security;

-- Claims today's report; returns true only for the first caller, so a restart can't send it twice.
create or replace function public.cc_report_claim(p_day date) returns boolean
language sql as $$
  insert into public.cc_report_log(day) values (p_day) on conflict do nothing returning true
$$;

-- Lets a failed send try again later the same morning.
create or replace function public.cc_report_release(p_day date) returns void
language sql as $$
  delete from public.cc_report_log where day = p_day
$$;

-- Counts and short lists since p_since.
create or replace function public.cc_morning_report(p_since timestamptz) returns json
language sql stable as $$
  select json_build_object(
    'subscribers', (select count(*) from public.mail_subscribers where created_at >= p_since and status = 'subscribed'),
    'subscribers_by_tag', (select coalesce(json_object_agg(t, n), '{}'::json) from (
        select t, count(*) n from public.mail_subscribers, unnest(tags) t
         where created_at >= p_since and status = 'subscribed' group by t) x),
    'subscribers_total', (select count(*) from public.mail_subscribers where status = 'subscribed'),
    'inbox_new', (select count(*) from public.mail_inbox where status = 'new'),
    'inbox', (select coalesce(json_agg(x), '[]'::json) from (
        select from_name, from_addr, subject, verdict from public.mail_inbox
         where received_at >= p_since order by received_at desc limit 8) x),
    'leads', (select coalesce(json_agg(x), '[]'::json) from (
        select name, source, topic, grade from public.cashcow_leads
         where created_at >= p_since order by created_at desc limit 8) x),
    'purchases', (select coalesce(json_agg(x), '[]'::json) from (
        select app, plan, mode from public.cashcow_entitlements
         where created_at >= p_since order by created_at desc limit 15) x),
    'calls', (select count(*) from public.ap_conversations where created_at >= p_since),
    'calls_urgent', (select count(*) from public.ap_conversations where created_at >= p_since and urgent),
    'appointments', (select count(*) from public.ap_appointments where created_at >= p_since),
    'problems_open', (select count(*) from public.problem_reports where resolved_at is null)
  )
$$;

revoke all on function public.cc_report_claim(date) from public, anon, authenticated;
revoke all on function public.cc_report_release(date) from public, anon, authenticated;
revoke all on function public.cc_morning_report(timestamptz) from public, anon, authenticated;
grant execute on function public.cc_report_claim(date) to service_role;
grant execute on function public.cc_report_release(date) to service_role;
grant execute on function public.cc_morning_report(timestamptz) to service_role;
