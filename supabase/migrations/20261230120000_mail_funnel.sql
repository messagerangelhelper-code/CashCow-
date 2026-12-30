-- Email funnels: follow-up emails sent a few days after someone confirms (LatticeHub first).
alter table public.mail_subscribers add column if not exists funnel_step int not null default 0;
alter table public.mail_subscribers add column if not exists funnel_at timestamptz;

create or replace function public.mail_confirm(p_token text, p_ip text) returns json
language plpgsql as $$
declare r public.mail_subscribers%rowtype; was_confirmed boolean;
begin
  select consent_at is not null into was_confirmed from public.mail_subscribers where token = p_token;
  update public.mail_subscribers
     set consent_at = case when status = 'subscribed' then coalesce(consent_at, now()) else now() end,
         consent_ip = case when status = 'subscribed' and consent_ip is not null then consent_ip else left(p_ip, 60) end,
         status = 'subscribed', updated_at = now(),
         funnel_at = case when not coalesce(was_confirmed, false) then now() else funnel_at end
   where token = p_token and status in ('pending', 'subscribed', 'unsubscribed')
   returning * into r;
  if r.id is null then return json_build_object('ok', false); end if;
  return json_build_object('ok', true, 'email', r.email, 'name', r.name, 'token', r.token, 'tags', r.tags,
                           'first', not coalesce(was_confirmed, false));
end $$;

-- Subscribed people with this tag whose next funnel email is due (step = emails already sent after the welcome).
create or replace function public.mail_funnel_due(p_tag text, p_steps int, p_days int[]) returns json
language sql stable as $$
  select coalesce(json_agg(json_build_object('id', s.id, 'email', s.email, 'name', s.name, 'token', s.token,
                                             'step', s.funnel_step)), '[]'::json)
    from public.mail_subscribers s
   where s.status = 'subscribed' and p_tag = any(s.tags) and s.funnel_at is not null
     and s.funnel_step < p_steps
     and s.funnel_at + make_interval(days => p_days[s.funnel_step + 1]) <= now()
   limit 200
$$;

-- Marks one funnel email as sent; only moves forward, so a retry can't send it twice.
create or replace function public.mail_funnel_mark(p_id uuid, p_step int) returns boolean
language sql as $$
  update public.mail_subscribers set funnel_step = p_step + 1, updated_at = now()
   where id = p_id and funnel_step = p_step
  returning true
$$;

revoke all on function public.mail_funnel_due(text, int, int[]) from public, anon, authenticated;
revoke all on function public.mail_funnel_mark(uuid, int) from public, anon, authenticated;
grant execute on function public.mail_funnel_due(text, int, int[]) to service_role;
grant execute on function public.mail_funnel_mark(uuid, int) to service_role;
