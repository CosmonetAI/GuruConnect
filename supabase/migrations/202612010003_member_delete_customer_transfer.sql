begin;

-- Member deletion transfers customer ownership and conversation ownership in
-- one transaction. Defer this composite link so both sides can change before
-- PostgreSQL validates the final owner/customer pair.
alter table public.conversations
  alter constraint conversations_customer_id_organisation_id_owner_id_fkey
  deferrable initially deferred;

commit;
