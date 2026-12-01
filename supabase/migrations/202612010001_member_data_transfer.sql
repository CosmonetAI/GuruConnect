-- Member deletion transfers workspace-owned leads and recordings to the owner.
-- The API performs the transfer in one transaction with SET CONSTRAINTS ... DEFERRED.
begin;

do $$
declare
  item record;
begin
  -- Existing migrations created these FKs as immediate constraints. Make the
  -- conversation ownership links deferrable so parent and child owner IDs can
  -- be changed atomically during member deletion.
  for item in
    select child_ns.nspname as child_schema,
           child.relname as child_table,
           constraint_item.conname as constraint_name
      from pg_constraint constraint_item
      join pg_class child on child.oid=constraint_item.conrelid
      join pg_namespace child_ns on child_ns.oid=child.relnamespace
      join pg_class parent on parent.oid=constraint_item.confrelid
      join pg_namespace parent_ns on parent_ns.oid=parent.relnamespace
     where constraint_item.contype='f'
       and constraint_item.condeferrable=false
       and parent_ns.nspname='public'
       and parent.relname='conversations'
       and ((child_ns.nspname='public' and child.relname in ('guruconnect_enquiries','guruconnect_walkin_recordings'))
            or (child_ns.nspname='recorder_private' and child.relname='conversation_requests'))
  loop
    execute format('alter table %I.%I alter constraint %I deferrable initially deferred',
                   item.child_schema, item.child_table, item.constraint_name);
  end loop;
end $$;

commit;
