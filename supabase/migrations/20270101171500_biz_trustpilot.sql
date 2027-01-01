-- Trustpilot as a review destination for the CashCow Business review booster.
alter table public.biz_accounts add column if not exists trustpilot_review_url text not null default '';
