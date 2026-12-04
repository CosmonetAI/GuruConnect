begin;

create or replace function recorder_private.immutable_identity()
returns trigger
language plpgsql
set search_path=''
as $$
begin
  if (new.id,new.organisation_id,new.owner_id,new.customer_id)
       is distinct from (old.id,old.organisation_id,old.owner_id,old.customer_id)
     and current_setting('recorder.allow_conversation_owner_transfer', true) is distinct from 'on' then
    raise exception 'immutable_conversation_identity' using errcode='23514';
  end if;
  return new;
end
$$;

commit;
