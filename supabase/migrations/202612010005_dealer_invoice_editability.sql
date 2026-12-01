begin;

alter table public.dealer_invoice_references
  alter column invoice_is_editable set default false;

update public.dealer_invoice_references
set invoice_is_editable = case when zoho_invoice_id is not null then true else false end
where invoice_is_editable is null;

commit;
