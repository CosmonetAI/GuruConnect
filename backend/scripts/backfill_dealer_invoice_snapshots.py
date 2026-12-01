"""Backfill Dealer invoice list snapshots for rows created before the cache migration.

Run from the backend directory after the Supabase snapshot migration is applied:

    python scripts/backfill_dealer_invoice_snapshots.py

The script reads each existing Zoho invoice once and stores only the list
snapshot. Normal invoice page loads remain Supabase-only.
"""

import argparse
import asyncio
import logging

from sqlalchemy import text

from app.db import require_db, row_dict
from app.dealer_routes import _cache_invoice_reference
from app.zoho import set_member_id, set_organisation_id, zoho

log = logging.getLogger("dealer_invoice_backfill")


def rows_to_backfill(organisation_id=None, dealer_id=None):
    filters = [
        "zoho_invoice_id is not null",
        "(invoice_number is null or invoice_status is null or invoice_date is null "
        "or invoice_total is null or invoice_balance is null "
        "or invoice_is_editable is null)",
    ]
    params = {}
    if organisation_id:
        filters.append("organisation_id=cast(:org as uuid)")
        params["org"] = organisation_id
    if dealer_id:
        filters.append("dealer_id=cast(:dealer as uuid)")
        params["dealer"] = dealer_id
    with require_db() as db:
        return [row_dict(row) for row in db.execute(text(f"""
            select id,organisation_id,dealer_id,account_member_id,zoho_invoice_id
            from dealer_invoice_references
            where {' and '.join(filters)}
            order by created_at
        """), params).all()]


def unresolved_rows(organisation_id=None, dealer_id=None):
    filters = ["state in ('creating','replacing','void_pending','uncertain','cleanup_pending')"]
    params = {}
    if organisation_id:
        filters.append("organisation_id=cast(:org as uuid)")
        params["org"] = organisation_id
    if dealer_id:
        filters.append("dealer_id=cast(:dealer as uuid)")
        params["dealer"] = dealer_id
    with require_db() as db:
        return [row_dict(row) for row in db.execute(text(f"""
            select id,organisation_id,dealer_id,account_member_id,action_key,
                   zoho_invoice_id,previous_zoho_invoice_id,state
            from dealer_invoice_references
            where {' and '.join(filters)}
            order by created_at
        """), params).all()]


async def reconcile_unresolved(organisation_id=None, dealer_id=None, fail_unmatched=False):
    """Resolve an unconfirmed create when Zoho proves the exact action reference."""
    rows = unresolved_rows(organisation_id, dealer_id)
    reconciled = 0
    for row in rows:
        if row.get("previous_zoho_invoice_id"):
            log.warning("skip replacement action=%s: manual replacement reconciliation required", row["action_key"])
            continue
        org = str(row["organisation_id"])
        member = str(row["account_member_id"])
        set_organisation_id(org)
        set_member_id(member)
        with require_db() as db:
            connection = db.execute(text("""
                select organization_id
                from zoho_connections
                where organisation_id=cast(:org as uuid)
                  and member_id=cast(:member as uuid)
                  and refresh_token is not null
                limit 1
            """), {"org": org, "member": member}).first()
        if not connection or not connection[0]:
            continue
        invoice_id = str(row.get("zoho_invoice_id") or "")
        expected_reference = f"GC-{row['action_key']}"
        try:
            if not invoice_id:
                result = await zoho.search_invoices(str(connection[0]), expected_reference, page=1, per_page=200)
                candidates = result.get("invoices", result.get("data", [])) if isinstance(result, dict) else []
                candidate = next((item for item in candidates
                                  if str(item.get("reference_number") or "") == expected_reference), None)
                invoice_id = str(candidate.get("invoice_id") or "") if candidate else ""
            if not invoice_id:
                log.warning("no Zoho invoice found for action=%s", row["action_key"])
                if fail_unmatched:
                    with require_db() as db:
                        db.execute(text("""
                            update dealer_invoice_references
                            set state='failed',updated_at=now()
                            where id=cast(:id as uuid)
                              and state in ('creating','uncertain','cleanup_pending')
                              and zoho_invoice_id is null
                        """), {"id": str(row["id"])})
                        db.commit()
                    log.info("marked unmatched action=%s as failed", row["action_key"])
                continue
            result = await zoho.books_invoice(str(connection[0]), invoice_id)
            invoice = result.get("invoice") or {}
            if str(invoice.get("reference_number") or "") != expected_reference:
                log.warning("reference mismatch for action=%s", row["action_key"])
                continue
            state = "voided" if str(invoice.get("status") or "").lower() in {"void", "cancelled", "canceled"} else "active"
            with require_db() as db:
                db.execute(text("""
                    update dealer_invoice_references
                    set zoho_invoice_id=:invoice,state=:state,updated_at=now()
                    where id=cast(:id as uuid)
                      and state in ('creating','uncertain','cleanup_pending')
                """), {"invoice": invoice_id, "state": state, "id": str(row["id"])})
                db.commit()
            _cache_invoice_reference(row["id"], invoice)
            reconciled += 1
            log.info("reconciled action=%s invoice=%s", row["action_key"], invoice_id)
        except Exception as error:
            log.warning("reconciliation failed action=%s error=%s", row["action_key"], type(error).__name__)
    return len(rows), reconciled


async def backfill(organisation_id=None, dealer_id=None, fail_unmatched=False):
    rows = rows_to_backfill(organisation_id, dealer_id)
    updated = 0
    failed = 0
    for row in rows:
        org = str(row["organisation_id"])
        member = str(row["account_member_id"])
        set_organisation_id(org)
        set_member_id(member)
        with require_db() as db:
            connection = db.execute(text("""
                select organization_id
                from zoho_connections
                where organisation_id=cast(:org as uuid)
                  and member_id=cast(:member as uuid)
                  and refresh_token is not null
                limit 1
            """), {"org": org, "member": member}).first()
        if not connection or not connection[0]:
            log.warning("skip invoice=%s: Zoho account is not connected", row["zoho_invoice_id"])
            failed += 1
            continue
        try:
            result = await zoho.books_invoice(str(connection[0]), str(row["zoho_invoice_id"]))
            invoice = result.get("invoice") or {}
            if not invoice:
                raise RuntimeError("Zoho returned no invoice payload")
            _cache_invoice_reference(row["id"], invoice)
            updated += 1
            log.info("cached invoice=%s", row["zoho_invoice_id"])
        except Exception as error:
            failed += 1
            log.warning("failed invoice=%s error=%s", row["zoho_invoice_id"], type(error).__name__)
    unresolved_total, reconciled = await reconcile_unresolved(organisation_id, dealer_id, fail_unmatched)
    return len(rows), updated, failed, unresolved_total, reconciled


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--organisation", help="Limit the backfill to one organisation UUID")
    parser.add_argument("--dealer", help="Limit the backfill to one Dealer UUID")
    parser.add_argument("--fail-unmatched", action="store_true",
                        help="Mark an unresolved action failed only after Zoho returns no exact reference match")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    total, updated, failed, unresolved_total, reconciled = asyncio.run(
        backfill(args.organisation, args.dealer, args.fail_unmatched)
    )
    print(f"Processed {total}; cached {updated}; unresolved {unresolved_total}; reconciled {reconciled}; failed {failed}.")


if __name__ == "__main__":
    main()
