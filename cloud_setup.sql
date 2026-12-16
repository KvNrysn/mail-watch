-- cloud_setup.sql: the private tables for the cloud sender. Paste ONCE in Supabase's SQL editor. Safe to run twice.
-- Row level security is switched on with no policies: only the service-role key (kept in secrets) can read or write.
-- This file holds structure only, never data.

create table if not exists public.cloud_config (          -- 'main' = what the laptop exported; 'pace:<campaign>' = next allowed send time
  id          text primary key,
  value       jsonb not null default '{}'::jsonb,
  updated_at  timestamptz not null default now()
);

create table if not exists public.cloud_queue (           -- one row per email still to send (the laptop writes it, the cloud reads it)
  key            text primary key,                         -- lead_id:step
  campaign_id    text not null,
  lead_id        text not null,
  step           int  not null,
  ord            int  not null default 0,
  to_email       text not null,
  subject        text not null default '',
  first_subject  text not null default '',
  body           text not null default '',
  delay_days     int  not null default 0,
  thread_account text,
  lead_key       text not null default '',
  channel_id     text not null default '',
  prev_sent_at   double precision,
  prev_mid       text,
  first_mid      text,
  cleared_at     double precision not null,
  row_hash       text not null default '',
  updated_at     timestamptz not null default now()
);
create index if not exists cloud_queue_campaign on public.cloud_queue (campaign_id, ord);

create table if not exists public.cloud_ledger (          -- the lock: nobody sends an email without first inserting its row here
  id          bigserial primary key,
  lead_id     text not null,
  step        int  not null,
  to_email    text not null,
  campaign_id text,
  state       text not null check (state in ('claimed', 'sent', 'blocked')),
  who         text not null check (who in ('laptop', 'cloud')),
  account_id  text,
  mid         text,
  claimed_at  double precision not null,
  sent_at     double precision,
  test        boolean not null default false,
  note        text
);
create unique index if not exists cloud_ledger_lead_step on public.cloud_ledger (lead_id, step, to_email, test);
create unique index if not exists cloud_ledger_addr_step on public.cloud_ledger (to_email, step) where not test;   -- the same address never gets the same step twice
create index if not exists cloud_ledger_sent on public.cloud_ledger (sent_at);

create table if not exists public.cloud_lease (           -- 'laptop' and 'cloud' heartbeats, and 'owner' (who may send now)
  id       text primary key,
  holder   text,
  epoch    bigint not null default 0,
  info     jsonb  not null default '{}'::jsonb,
  beat_at  timestamptz not null default now()
);

create or replace function public.cloud_lease_touch() returns trigger language plpgsql as $$
begin
  new.beat_at := now();                                    -- the database's clock, so a laptop with a wrong clock cannot fake a heartbeat
  return new;
end $$;
drop trigger if exists cloud_lease_touch on public.cloud_lease;
create trigger cloud_lease_touch before insert or update on public.cloud_lease for each row execute function public.cloud_lease_touch();

insert into public.cloud_lease (id, holder, epoch) values ('owner', 'laptop', 0) on conflict (id) do nothing;

alter table public.cloud_config enable row level security;
alter table public.cloud_queue  enable row level security;
alter table public.cloud_ledger enable row level security;
alter table public.cloud_lease  enable row level security;
