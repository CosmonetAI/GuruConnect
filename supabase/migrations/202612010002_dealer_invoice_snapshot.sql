begin;

-- Keep the lightweight Dealer invoice list in Supabase. Zoho remains the
-- source of truth for detail/edit/download operations, but the list and KPI
-- views should not call Zoho for every row.
alter table public.dealer_invoice_references
  add column if not exists invoice_number text,
  add column if not exists invoice_status text,
  add column if not exists invoice_date date,
  add column if not exists invoice_total numeric(18,2),
  add column if not exists invoice_balance numeric(18,2),
  add column if not exists invoice_is_editable boolean;

create index if not exists dealer_invoice_references_updated_listing
  on public.dealer_invoice_references(organisation_id, dealer_id, updated_at desc);

-- Protect the timestamp contract even if a future write forgets to set it.
create or replace function public.touch_dealer_invoice_reference_updated_at()
returns trigger
language plpgsql
as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

drop trigger if exists dealer_invoice_references_updated_at on public.dealer_invoice_references;
create trigger dealer_invoice_references_updated_at
before update on public.dealer_invoice_references
for each row execute function public.touch_dealer_invoice_reference_updated_at();

commit;
