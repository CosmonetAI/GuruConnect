import hashlib
import json
import logging
import re
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from .db import current_workspace, require_db, row_dict
from .zoho import get_member_id, set_member_id, zoho

router = APIRouter()
log = logging.getLogger("sales.dealers")


class CartLine(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: str = Field(min_length=1, max_length=100)
    quantity: Decimal = Field(gt=0, le=100000)


class DealerCart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action_key: UUID
    lines: list[CartLine] = Field(min_length=1, max_length=50)


class DealerMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_member_id: UUID
    discount_percent: Decimal = Field(ge=0, le=100)
    gst_group_id: str | None = Field(default=None, max_length=100)


def _scope():
    context = current_workspace()
    return context, str(context.id), str(context.member_id)


def _set_account(member_id):
    previous = get_member_id()
    set_member_id(str(member_id))
    return previous


def _mapping(dealer_id):
    context, org, _ = _scope()
    with require_db() as db:
        row = db.execute(text("""select d.dealer_id,d.account_member_id,d.books_contact_id,
                d.discount_percent,d.gst_group_id,m.role as account_role,
                coalesce(p.display_name, u.email, 'Account') as account_name,
                u.email as account_email
            from dealer_account_mappings d
            join members m on m.organisation_id=d.organisation_id and m.user_id=d.account_member_id and m.status='active'
            join auth.users u on u.id=m.user_id
            left join profiles p on p.id=m.user_id
            where d.organisation_id=cast(:org as uuid) and d.dealer_id=cast(:dealer as uuid)"""),
            {"org": org, "dealer": str(dealer_id)}).mappings().first()
    if not row:
        raise HTTPException(409, "Dealer account mapping is not configured")
    return dict(row)


def _dealer_access():
    context, org, dealer_id = _scope()
    if context.role != "dealer":
        raise HTTPException(403, "Open a Dealer workspace to use this action")
    mapping = _mapping(dealer_id)
    return context, org, dealer_id, mapping


def _account_access(dealer_id):
    context, org, _ = _scope()
    if context.actor_role not in {"owner", "salesperson"}:
        raise HTTPException(403, "Dealer setup is available to the Owner or assigned Sales Rep")
    with require_db() as db:
        dealer = db.execute(text("""select 1 from members
            where organisation_id=cast(:org as uuid) and user_id=cast(:dealer as uuid)
              and role='dealer' and status='active'"""),
            {"org": org, "dealer": str(dealer_id)}).first()
        existing = db.execute(text("""select account_member_id from dealer_account_mappings
            where organisation_id=cast(:org as uuid) and dealer_id=cast(:dealer as uuid)"""),
            {"org": org, "dealer": str(dealer_id)}).first()
    if not dealer:
        raise HTTPException(404, "Dealer not found")
    if context.actor_role == "salesperson" and (not existing or str(existing[0]) != str(context.user.id)):
        raise HTTPException(403, "Only the assigned Sales Rep can configure this Dealer")
    return context, org


def _account_status(member_id):
    _, org, _ = _scope()
    with require_db() as db:
        member = db.execute(text("""select role from members
            where organisation_id=cast(:org as uuid) and user_id=cast(:member as uuid) and status='active'"""),
            {"org": org, "member": str(member_id)}).first()
    if not member or member[0] not in {"owner", "salesperson"}:
        raise HTTPException(422, "Select an active Owner or Sales Rep in this workspace")
    previous = _set_account(member_id)
    try:
        status = zoho.status()
    finally:
        set_member_id(previous)
    if not status.get("connected") or not status.get("organization_id"):
        raise HTTPException(409, "Connect Zoho Books and select an organization for the assigned account")
    return status


async def _catalogue_item(org, item_id):
    if not re.fullmatch(r"[0-9]{1,64}", item_id):
        raise HTTPException(422, "Select a valid Zoho Books product")
    response = await zoho.books_item(org, item_id)
    item = response.get("item") or response.get("data") or {}
    if str(item.get("item_id") or "") != item_id or str(item.get("status") or "active").lower() not in {"active", "enabled"}:
        raise HTTPException(409, "A selected product is no longer available")
    try:
        rate = Decimal(str(item.get("rate")))
    except Exception:
        raise HTTPException(409, "A selected product has no valid Zoho Books price") from None
    if not rate.is_finite() or rate <= 0:
        raise HTTPException(409, "A selected product has no valid Zoho Books price")
    return item, rate


def _tax_percent(group):
    try:
        return Decimal(str(group.get("tax_percentage")))
    except Exception:
        return Decimal(0)


async def _invoice_payload(org, mapping, cart):
    rows = []
    preview_lines = []
    tax_group = None
    if mapping.get("gst_group_id"):
        taxes = await zoho.taxes_for_documents(org)
        tax_group = next((tax for tax in taxes.get("taxes", [])
                          if str(tax.get("tax_id")) == str(mapping["gst_group_id"])), None)
        if not tax_group:
            raise HTTPException(409, "The configured GST Group is no longer available in Zoho Books")
    for line in cart.lines:
        item, rate = await _catalogue_item(org, line.item_id)
        rows.append({
            "item_id": line.item_id,
            "quantity": float(line.quantity),
            "rate": float(rate),
            "discount": f'{Decimal(str(mapping["discount_percent"]))}%',
            **({"tax_id": str(mapping["gst_group_id"])} if mapping.get("gst_group_id") else {}),
        })
        line_subtotal = rate * line.quantity
        line_discount = (line_subtotal * Decimal(str(mapping["discount_percent"])) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        line_taxable = line_subtotal - line_discount
        line_gst = (line_taxable * _tax_percent(tax_group) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if tax_group else Decimal(0)
        preview_lines.append({"item_id": line.item_id, "name": item.get("name") or item.get("item_name") or "Product",
                              "quantity": float(line.quantity), "rate": float(rate),
                              "discount_percent": float(mapping["discount_percent"]),
                              "subtotal": float(line_subtotal), "discount": float(line_discount), "gst": float(line_gst),
                              "total": float(line_taxable + line_gst)})
    payload = {
        "customer_id": str(mapping["books_contact_id"]),
        "reference_number": f"GC-{cart.action_key}",
        "line_items": rows,
    }
    subtotal = sum((Decimal(str(row["rate"])) * Decimal(str(row["quantity"])) for row in rows), Decimal(0))
    discount = (subtotal * Decimal(str(mapping["discount_percent"])) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    taxable = subtotal - discount
    tax = (taxable * _tax_percent(tax_group) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if tax_group else Decimal(0)
    return payload, {"lines": preview_lines, "subtotal": float(subtotal), "discount": float(discount), "gst": float(tax),
                     "total": float(taxable + tax), "gst_group": tax_group}


def _action_hash(cart):
    content = json.dumps([{"item_id": line.item_id, "quantity": str(line.quantity)} for line in cart.lines],
                         sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(content.encode()).hexdigest()


def _dealer_identity(dealer):
    with require_db() as db:
        identity = db.execute(text("""select coalesce(nullif(p.display_name, ''), u.email) as name, u.email,
                coalesce(nullif(p.phone, ''), '') as phone
            from auth.users u left join profiles p on p.id=u.id
            where u.id=cast(:dealer as uuid)"""), {"dealer": dealer}).mappings().first()
    if not identity or not identity.get("email"):
        raise HTTPException(409, "The Dealer needs an email address before a Zoho Books customer can be linked.")
    return dict(identity)


def _dealer_invoice_enquiry_key(dealer, invoice_id):
    return f"dealer-invoice:{dealer}:{invoice_id}"


def _dealer_invoice_enquiry_data(dealer, mapping, identity, invoice_id, cart, preview):
    name = str(identity.get("name") or identity.get("email") or "Dealer").strip()[:200]
    phone = str(identity.get("phone") or "").strip()
    if not 7 <= len(phone) <= 20:
        phone = "Not provided"
    preview = preview if isinstance(preview, dict) else {}
    preview_lines = preview.get("lines") if isinstance(preview.get("lines"), list) else []
    products = []
    for line in preview_lines:
        if not isinstance(line, dict):
            continue
        products.append({
            "item_id": str(line.get("item_id") or ""),
            "name": str(line.get("name") or "Product"),
            "quantity": line.get("quantity"),
            "rate": line.get("rate"),
            "discount": line.get("discount"),
            "gst": line.get("gst"),
            "total": line.get("total"),
        })
    if not products:
        products = [{"item_id": line.item_id, "quantity": float(line.quantity)} for line in cart.lines]
    product_text = ", ".join(
        f"{item.get('name') or item.get('item_id')} x {item.get('quantity')}" for item in products
    )
    amount = preview.get("total")
    notes = f"Dealer invoice {invoice_id} generated from Dealer ordering."
    if product_text:
        notes += f" Products: {product_text}."
    if amount not in (None, ""):
        notes += f" Total: {amount}."
    data = {
        "customerName": name,
        "phone": phone,
        "email": str(identity.get("email") or "").strip(),
        "channel": "Dealer invoice",
        "branch": "Dealer ordering",
        "assignedExecutive": str(mapping.get("account_name") or "Owner / Sales Rep"),
        "assignedSalespersonEmail": str(mapping.get("account_email") or ""),
        "dealerId": str(dealer),
        "dealerInvoiceId": str(invoice_id),
        "source": "dealer_invoice",
        "products": products,
        "notes": notes,
    }
    for key in ("subtotal", "discount", "gst", "total"):
        if preview.get(key) not in (None, ""):
            data[key] = preview[key]
    return data, name, phone


def _record_dealer_invoice_enquiry(org, dealer, mapping, identity, invoice_id, cart, preview, idempotency_invoice_id=None):
    """Put a Dealer invoice in the mapped account's internal New enquiry queue."""
    payload, name, phone = _dealer_invoice_enquiry_data(dealer, mapping, identity, invoice_id, cart, preview)
    owner_id = str(mapping["account_member_id"])
    idempotency_key = _dealer_invoice_enquiry_key(dealer, idempotency_invoice_id or invoice_id)
    payload_hash = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    with require_db() as db:
        existing = db.execute(text("""select id,payload from guruconnect_enquiries
            where organisation_id=cast(:org as uuid) and owner_id=cast(:owner as uuid)
              and idempotency_key=:key"""),
            {"org": org, "owner": owner_id, "key": idempotency_key}).mappings().first()
        if existing:
            previous_payload = existing.get("payload") if isinstance(existing.get("payload"), dict) else {}
            merged_payload = {**previous_payload, **payload}
            merged_hash = hashlib.sha256(json.dumps(merged_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
            db.execute(text("""update guruconnect_enquiries set payload=cast(:payload as jsonb),
                    payload_hash=:payload_hash,customer_name=:name,phone=:phone,assigned_to=cast(:owner as uuid),
                    unread=true,books_contact_id=coalesce(:books_contact,books_contact_id)
                where id=cast(:id as uuid) and organisation_id=cast(:org as uuid)"""),
                {"payload": json.dumps(merged_payload, ensure_ascii=False), "payload_hash": merged_hash,
                 "name": name, "phone": phone, "owner": owner_id,
                 "books_contact": str(mapping.get("books_contact_id") or "") or None,
                 "id": str(existing["id"]), "org": org})
            db.commit()
            return str(existing["id"]), False
        row = db.execute(text("""insert into guruconnect_enquiries
            (organisation_id,owner_id,conversation_id,idempotency_key,payload_hash,payload,
             customer_name,phone,channel,branch,assigned_to,stage,unread,books_contact_id)
            values(cast(:org as uuid),cast(:owner as uuid),null,:key,:payload_hash,
                   cast(:payload as jsonb),:name,:phone,'Dealer invoice','Dealer ordering',
                   cast(:owner as uuid),'new',true,:books_contact)
            returning id"""),
            {"org": org, "owner": owner_id, "key": idempotency_key, "payload_hash": payload_hash,
             "payload": json.dumps(payload, ensure_ascii=False), "name": name, "phone": phone,
             "books_contact": str(mapping.get("books_contact_id") or "") or None}).mappings().first()
        db.commit()
    return str(row["id"]), True


def _attach_dealer_invoice_to_pipeline(result, org, dealer, mapping, cart, previous_invoice_id=None):
    """Best-effort pipeline handoff after Zoho confirms the Dealer invoice."""
    invoice_id = str(result.get("invoice_id") or "")
    if not invoice_id:
        return result
    try:
        identity = _dealer_identity(dealer)
        # A replacement keeps the original New enquiry idempotency key so an
        # invoice edit updates the existing lead instead of creating another.
        enquiry_id, created = _record_dealer_invoice_enquiry(
            org, dealer, mapping, identity, invoice_id, cart, result.get("preview"),
            idempotency_invoice_id=str(previous_invoice_id or invoice_id),
        )
        log.info("dealer_invoice_pipeline_handoff invoice_id=%s enquiry_id=%s action=%s",
                 invoice_id, enquiry_id, "created" if created else "updated")
    except Exception as error:
        log.exception("dealer_invoice_pipeline_handoff_failed invoice_id=%s exception_type=%s", invoice_id, type(error).__name__)
    return result


def _decimal_value(value):
    try:
        amount = Decimal(str(value))
    except (TypeError, ValueError, ArithmeticError):
        return None
    return amount if amount.is_finite() else None


def _invoice_has_payment(invoice):
    status = str(invoice.get("status") or "").lower()
    if status in {"paid", "partially_paid"}:
        return True
    for key in ("payment_made", "amount_paid", "paid_amount"):
        amount = _decimal_value(invoice.get(key))
        if amount is not None and amount > 0:
            return True
    total = _decimal_value(invoice.get("total"))
    balance = _decimal_value(invoice.get("balance"))
    return total is not None and balance is not None and total > balance


def _invoice_can_update(invoice):
    status = str(invoice.get("status") or "").lower()
    return status in {"draft", "sent", "due", "overdue", "unpaid"} \
        and invoice.get("is_editable", True) is not False \
        and not _invoice_has_payment(invoice)


def _invoice_snapshot(invoice, status_override=None, invoice_id=None):
    """Return the small provider snapshot needed by the Dealer list/KPIs."""
    invoice = invoice if isinstance(invoice, dict) else {}
    total = _decimal_value(invoice.get("total"))
    balance = _decimal_value(invoice.get("balance"))
    editable = invoice.get("is_editable")
    if editable is None:
        # Zoho does not return a reliable editability field. A cached invoice
        # with a provider ID can be opened through the detail route, where the
        # real invoice and line items are fetched before editing. The list
        # route still applies its existing status/payment guards.
        editable = bool(str(invoice_id or invoice.get("invoice_id") or ""))
    return {
        "invoice_number": str(invoice.get("invoice_number") or "") or None,
        "invoice_status": status_override or str(invoice.get("status") or "") or None,
        "invoice_date": str(invoice.get("date") or invoice.get("invoice_date") or "") or None,
        "invoice_total": total,
        "invoice_balance": balance,
        "invoice_is_editable": bool(editable),
    }


def _creation_invoice_snapshot(invoice, preview):
    """Complete a create response with values already calculated for the order."""
    snapshot = dict(invoice) if isinstance(invoice, dict) else {}
    preview = preview if isinstance(preview, dict) else {}
    if snapshot.get("total") in (None, "") and preview.get("total") not in (None, ""):
        snapshot["total"] = preview["total"]
    if snapshot.get("balance") in (None, "") and snapshot.get("total") not in (None, ""):
        snapshot["balance"] = snapshot["total"]
    if snapshot.get("status") in (None, ""):
        snapshot["status"] = "draft"
    if snapshot.get("is_editable") is None:
        snapshot["is_editable"] = True
    return snapshot


def _cache_invoice_reference(reference_id, invoice, status_override=None):
    """Persist provider figures without overwriting values absent in a partial response."""
    values = _invoice_snapshot(invoice, status_override, invoice.get("invoice_id") if isinstance(invoice, dict) else None)
    with require_db() as db:
        db.execute(text("""update dealer_invoice_references set
                invoice_number=coalesce(:invoice_number,invoice_number),
                invoice_status=coalesce(:invoice_status,invoice_status),
                invoice_date=coalesce(cast(:invoice_date as date),invoice_date),
                invoice_total=coalesce(:invoice_total,invoice_total),
                invoice_balance=coalesce(:invoice_balance,invoice_balance),
                invoice_is_editable=coalesce(:invoice_is_editable,invoice_is_editable)
            where id=cast(:id as uuid)
              and (invoice_number is distinct from coalesce(:invoice_number,invoice_number)
                or invoice_status is distinct from coalesce(:invoice_status,invoice_status)
                or invoice_date is distinct from coalesce(cast(:invoice_date as date),invoice_date)
                or invoice_total is distinct from coalesce(:invoice_total,invoice_total)
                or invoice_balance is distinct from coalesce(:invoice_balance,invoice_balance)
                or invoice_is_editable is distinct from coalesce(:invoice_is_editable,invoice_is_editable))"""),
            {**values, "id": str(reference_id)})
        db.commit()


def _cache_invoice_by_id(org, dealer, invoice_id, invoice, status_override=None):
    """Refresh an existing cached invoice only when a real Zoho read occurs."""
    values = _invoice_snapshot(invoice, status_override, invoice_id)
    with require_db() as db:
        db.execute(text("""update dealer_invoice_references set
                invoice_number=coalesce(:invoice_number,invoice_number),
                invoice_status=coalesce(:invoice_status,invoice_status),
                invoice_date=coalesce(cast(:invoice_date as date),invoice_date),
                invoice_total=coalesce(:invoice_total,invoice_total),
                invoice_balance=coalesce(:invoice_balance,invoice_balance),
                invoice_is_editable=coalesce(:invoice_is_editable,invoice_is_editable)
            where organisation_id=cast(:org as uuid) and dealer_id=cast(:dealer as uuid)
              and zoho_invoice_id=:invoice
              and (invoice_number is distinct from coalesce(:invoice_number,invoice_number)
                or invoice_status is distinct from coalesce(:invoice_status,invoice_status)
                or invoice_date is distinct from coalesce(cast(:invoice_date as date),invoice_date)
                or invoice_total is distinct from coalesce(:invoice_total,invoice_total)
                or invoice_balance is distinct from coalesce(:invoice_balance,invoice_balance)
                or invoice_is_editable is distinct from coalesce(:invoice_is_editable,invoice_is_editable))"""),
            {**values, "org": org, "dealer": dealer, "invoice": str(invoice_id)})
        db.commit()


_UNRESOLVED_INVOICE_STATES = {"creating", "replacing", "void_pending", "uncertain", "cleanup_pending"}
_VOID_INVOICE_STATUSES = {"void", "cancelled", "canceled"}


def _invoice_is_voided(invoice):
    return str(invoice.get("status") or "").lower() in _VOID_INVOICE_STATUSES


async def _fetch_reconciliation_invoice(books_org, row):
    """Find and verify a Zoho invoice for an unresolved local action."""
    action_key = str(row.get("action_key") or "")
    expected_reference = f"GC-{action_key}" if action_key else ""
    invoice_id = str(row.get("zoho_invoice_id") or "")

    if not invoice_id:
        if not expected_reference:
            return None
        result = await zoho.search_invoices(books_org, expected_reference, page=1, per_page=200)
        candidates = result.get("invoices", result.get("data", [])) if isinstance(result, dict) else []
        candidate = next((item for item in candidates
                          if str(item.get("reference_number") or "") == expected_reference), None)
        invoice_id = str(candidate.get("invoice_id") or "") if candidate else ""
        if not invoice_id:
            return None

    result = await zoho.books_invoice(books_org, invoice_id)
    invoice = result.get("invoice") or {}
    if not invoice:
        return None
    actual_reference = str(invoice.get("reference_number") or "")
    # A stored Zoho ID is strong evidence, but an action reference is required
    # when recovering an invoice discovered by search so another invoice can
    # never be attached to this local action.
    if expected_reference and actual_reference and actual_reference != expected_reference:
        log.warning("dealer_invoice_reconcile_reference_mismatch invoice_id=%s", invoice_id)
        return None
    return invoice_id, invoice


async def _reconcile_invoice_reference(row, org, dealer):
    """Reconcile one unresolved local action from Zoho, if it is provable."""
    if row.get("state") not in _UNRESOLVED_INVOICE_STATES or not row.get("id"):
        return
    previous_member = _set_account(row["account_member_id"])
    try:
        connection = _account_status(row["account_member_id"])
        current = await _fetch_reconciliation_invoice(connection["organization_id"], row)
        if not current:
            return
        invoice_id, invoice = current
        previous_id = str(row.get("previous_zoho_invoice_id") or "")

        if not previous_id:
            state = "voided" if _invoice_is_voided(invoice) else "active"
            with require_db() as db:
                db.execute(text("""update dealer_invoice_references
                    set zoho_invoice_id=:invoice,state=:state,updated_at=now()
                    where id=cast(:id as uuid) and state in ('creating','replacing','uncertain','cleanup_pending')"""),
                           {"invoice": invoice_id, "state": state, "id": str(row["id"])})
                db.commit()
            _cache_invoice_reference(row["id"], invoice)
            row["zoho_invoice_id"] = invoice_id
            row["state"] = state
            log.info("dealer_invoice_reconciled invoice_id=%s state=%s", invoice_id, state)
            return

        previous_result = await zoho.books_invoice(connection["organization_id"], previous_id)
        previous_invoice = previous_result.get("invoice") or {}
        if not previous_invoice:
            return

        if _invoice_is_voided(invoice):
            # The replacement was found but is already voided. The previous
            # invoice remains the usable document if Zoho confirms it exists.
            state = "failed"
        elif _invoice_is_voided(previous_invoice):
            state = "active"
        else:
            # Zoho has the replacement, but the old invoice is still active;
            # keep the safety lock until the void operation is confirmed.
            state = "void_pending"

        with require_db() as db:
            if _invoice_is_voided(previous_invoice):
                db.execute(text("""update dealer_invoice_references set state='voided',invoice_status='void',invoice_balance=0,updated_at=now()
                    where organisation_id=cast(:org as uuid) and dealer_id=cast(:dealer as uuid)
                      and zoho_invoice_id=:previous and state='active'"""),
                           {"org": org, "dealer": dealer, "previous": previous_id})
            db.execute(text("""update dealer_invoice_references
                set zoho_invoice_id=:invoice,state=:state,updated_at=now()
                where id=cast(:id as uuid) and state in ('replacing','void_pending','uncertain','cleanup_pending')"""),
                       {"invoice": invoice_id, "state": state, "id": str(row["id"])})
            db.commit()
        _cache_invoice_reference(row["id"], invoice)
        row["zoho_invoice_id"] = invoice_id
        row["state"] = state
        log.info("dealer_invoice_reconciled invoice_id=%s state=%s previous_invoice_id=%s",
                 invoice_id, state, previous_id)
    except Exception as error:
        log.warning("dealer_invoice_reconcile_failed invoice_id=%s exception_type=%s",
                    row.get("zoho_invoice_id"), type(error).__name__)
    finally:
        set_member_id(previous_member)


async def _ensure_dealer_contact(org, dealer, mapping, books_org, identity):
    if mapping.get("books_contact_id"):
        return str(mapping["books_contact_id"])
    contact = await zoho.ensure_books_contact(books_org, name=identity["name"], email=identity["email"])
    contact_id = str(contact.get("contact_id") or "")
    if not contact_id:
        raise HTTPException(502, "Zoho Books did not return a customer ID for the Dealer.")
    with require_db() as db:
        updated = db.execute(text("""update dealer_account_mappings
            set books_contact_id=:contact, updated_at=now()
            where organisation_id=cast(:org as uuid) and dealer_id=cast(:dealer as uuid)
              and account_member_id=cast(:account as uuid) and books_contact_id=''"""),
            {"contact": contact_id, "org": org, "dealer": dealer, "account": str(mapping["account_member_id"])})
        if updated.rowcount != 1:
            raise HTTPException(409, "Dealer account mapping changed while linking the Zoho Books customer. Refresh and try again.")
        db.commit()
    return contact_id


def _existing_action(org, dealer, cart, previous_invoice_id=None):
    with require_db() as db:
        row = db.execute(text("""select * from dealer_invoice_references
            where organisation_id=cast(:org as uuid) and dealer_id=cast(:dealer as uuid)
              and action_key=cast(:action as uuid)"""),
            {"org": org, "dealer": dealer, "action": str(cart.action_key)}).mappings().first()
    if not row:
        return None
    if row["request_hash"] != _action_hash(cart) or str(row.get("previous_zoho_invoice_id") or "") != str(previous_invoice_id or ""):
        raise HTTPException(409, "This order action key was already used for a different order")
    if row["state"] == "active":
        return dict(row)
    raise HTTPException(409, "This invoice action is still being reconciled. Do not submit it again.")


def _claim_action(org, dealer, account, cart, previous_invoice_id=None):
    digest = _action_hash(cart)
    with require_db() as db:
        db.execute(text("select pg_advisory_xact_lock(hashtext(:key))"),
                   {"key": f"dealer-invoice:{org}:{dealer}"})
        existing = db.execute(text("""select * from dealer_invoice_references
            where organisation_id=cast(:org as uuid) and dealer_id=cast(:dealer as uuid)
              and action_key=cast(:action as uuid) for update"""),
            {"org": org, "dealer": dealer, "action": str(cart.action_key)}).mappings().first()
        if existing:
            db.commit()
            if existing["request_hash"] != digest or str(existing.get("previous_zoho_invoice_id") or "") != str(previous_invoice_id or ""):
                raise HTTPException(409, "This order action key was already used for a different order")
            if existing["state"] == "active":
                return dict(existing), False
            raise HTTPException(409, "This invoice action is still being reconciled. Do not submit it again.")
        if not previous_invoice_id:
            unresolved = db.execute(text("""select 1 from dealer_invoice_references
                where organisation_id=cast(:org as uuid) and dealer_id=cast(:dealer as uuid)
                  and previous_zoho_invoice_id is null and state in ('creating','uncertain','cleanup_pending')
                limit 1"""), {"org": org, "dealer": dealer}).first()
            if unresolved:
                raise HTTPException(409, "A previous invoice action is unresolved. Reconcile it before creating another invoice.")
        else:
            eligible = db.execute(text("""select 1 from dealer_invoice_references
                where organisation_id=cast(:org as uuid) and dealer_id=cast(:dealer as uuid)
                  and zoho_invoice_id=:previous and account_member_id=cast(:account as uuid) and state='active'"""),
                {"org": org, "dealer": dealer, "previous": previous_invoice_id, "account": str(account)}).first()
            if not eligible:
                raise HTTPException(409, "This invoice is no longer available for updating. Refresh and try again.")
            replacement = db.execute(text("""select 1 from dealer_invoice_references
                where organisation_id=cast(:org as uuid) and dealer_id=cast(:dealer as uuid)
                  and previous_zoho_invoice_id=:previous
                  and state in ('creating','replacing','void_pending','uncertain','cleanup_pending')
                limit 1"""), {"org": org, "dealer": dealer, "previous": previous_invoice_id}).first()
            if replacement:
                raise HTTPException(409, "This invoice already has an update in progress.")
        row = db.execute(text("""insert into dealer_invoice_references
            (organisation_id,dealer_id,account_member_id,action_key,request_hash,previous_zoho_invoice_id,state)
            values(cast(:org as uuid),cast(:dealer as uuid),cast(:account as uuid),cast(:action as uuid),
                   :hash,:previous,:state) returning *"""),
            {"org": org, "dealer": dealer, "account": str(account), "action": str(cart.action_key),
             "hash": digest, "previous": previous_invoice_id,
             "state": "replacing" if previous_invoice_id else "creating"}).mappings().first()
        db.commit()
    return dict(row), True


async def _create_and_record(org, dealer, mapping, cart, previous_invoice_id=None):
    existing = _existing_action(org, dealer, cart, previous_invoice_id)
    if existing:
        return {"invoice_id": existing["zoho_invoice_id"] or existing["previous_zoho_invoice_id"], "duplicate_request": True}
    identity = _dealer_identity(dealer)
    previous_account = _set_account(mapping["account_member_id"])
    try:
        connection = _account_status(mapping["account_member_id"])
        payload, preview = await _invoice_payload(connection["organization_id"], mapping, cart)
        action, fresh = _claim_action(org, dealer, mapping["account_member_id"], cart, previous_invoice_id)
        if not fresh:
            return {"invoice_id": action["zoho_invoice_id"] or action["previous_zoho_invoice_id"], "duplicate_request": True}
        try:
            payload["customer_id"] = await _ensure_dealer_contact(org, dealer, mapping, connection["organization_id"], identity)
        except Exception as error:
            with require_db() as db:
                db.execute(text("""update dealer_invoice_references set state='uncertain',updated_at=now()
                    where id=cast(:id as uuid) and state in ('creating','replacing')"""), {"id": str(action["id"])})
                db.commit()
            log.error("dealer_customer_link_uncertain action_id=%s exception_type=%s", action["id"], type(error).__name__)
            raise HTTPException(502, "The Zoho Books customer could not be linked. No invoice was submitted; reconcile the customer and order action before retrying.") from error
        try:
            response = await zoho.create_invoice(connection["organization_id"], payload)
        except Exception as error:
            with require_db() as db:
                db.execute(text("""update dealer_invoice_references set state='uncertain',updated_at=now()
                    where id=cast(:id as uuid) and state in ('creating','replacing')"""), {"id": str(action["id"])})
                db.commit()
            log.error("dealer_invoice_action_uncertain action_id=%s exception_type=%s", action["id"], type(error).__name__)
            raise HTTPException(502, "Zoho invoice creation could not be confirmed. The action is locked to prevent a duplicate invoice.") from error
        invoice = _creation_invoice_snapshot(response.get("invoice") or {}, preview)
        invoice_id = str(invoice.get("invoice_id") or "")
        if not invoice_id:
            with require_db() as db:
                db.execute(text("update dealer_invoice_references set state='uncertain',updated_at=now() where id=cast(:id as uuid)"),
                           {"id": str(action["id"])})
                db.commit()
            raise HTTPException(502, "Zoho created an invoice but did not return its ID. Further actions are blocked until reconciliation.")
        with require_db() as db:
            db.execute(text("""update dealer_invoice_references set zoho_invoice_id=:invoice,state=:state,updated_at=now()
                where id=cast(:id as uuid)"""),
                {"invoice": invoice_id, "state": "void_pending" if previous_invoice_id else "active", "id": str(action["id"])})
            db.commit()
        _cache_invoice_reference(action["id"], invoice)
        if previous_invoice_id:
            try:
                await zoho.void_invoice(connection["organization_id"], previous_invoice_id)
            except Exception:
                try:
                    await zoho.delete_invoice(connection["organization_id"], invoice_id)
                except Exception:
                    try:
                        await zoho.void_invoice(connection["organization_id"], invoice_id)
                    except Exception:
                        with require_db() as db:
                            db.execute(text("update dealer_invoice_references set state='cleanup_pending',updated_at=now() where id=cast(:id as uuid)"),
                                       {"id": str(action["id"])})
                            db.commit()
                        raise HTTPException(502, "Zoho could not void the previous or replacement invoice. Further changes are blocked until reconciliation.")
                with require_db() as db:
                    db.execute(text("update dealer_invoice_references set state='failed',updated_at=now() where id=cast(:id as uuid)"),
                               {"id": str(action["id"])})
                    db.commit()
                raise HTTPException(502, "Zoho could not void the previous invoice. The replacement was removed; the previous invoice remains active.")
            with require_db() as db:
                db.execute(text("""update dealer_invoice_references set state='voided',invoice_status='void',invoice_balance=0,updated_at=now()
                    where organisation_id=cast(:org as uuid) and dealer_id=cast(:dealer as uuid)
                      and zoho_invoice_id=:previous"""), {"org": org, "dealer": dealer, "previous": previous_invoice_id})
                db.execute(text("update dealer_invoice_references set state='active',updated_at=now() where id=cast(:id as uuid)"),
                           {"id": str(action["id"])})
                db.commit()
        email_status = "accepted"
        send_status = "skipped"
        try:
            await zoho.email_invoice(connection["organization_id"], invoice_id, {"to_mail_ids": [identity["email"]]})
            send_status = "accepted"
            try:
                await zoho.send_invoice(connection["organization_id"], invoice_id)
                _cache_invoice_reference(action["id"], invoice, status_override="sent")
            except Exception as error:
                send_status = "failed"
                log.warning("dealer_invoice_send_status_failed invoice_id=%s exception_type=%s", invoice_id, type(error).__name__)
        except Exception as error:
            email_status = "failed"
            log.warning("dealer_invoice_email_failed invoice_id=%s exception_type=%s", invoice_id, type(error).__name__)
        return {"invoice_id": invoice_id, "preview": preview, "email_status": email_status, "send_status": send_status}
    finally:
        set_member_id(previous_account)


@router.get("/api/dealer/config")
def dealer_configuration():
    _, org, dealer, mapping = _dealer_access()
    return {"account_member_id": str(mapping["account_member_id"]), "account_name": mapping["account_name"],
            "books_contact_id": mapping["books_contact_id"], "discount_percent": float(mapping["discount_percent"]),
            "gst_group_id": mapping["gst_group_id"]}


@router.get("/api/dealer/{dealer_id}/mapping")
def read_dealer_mapping(dealer_id: UUID):
    context, org = _account_access(dealer_id)
    with require_db() as db:
        row = db.execute(text("""select dealer_id,account_member_id,books_contact_id,discount_percent,gst_group_id
            from dealer_account_mappings where organisation_id=cast(:org as uuid) and dealer_id=cast(:dealer as uuid)"""),
            {"org": org, "dealer": str(dealer_id)}).mappings().first()
    if not row:
        return {"configured": False}
    return {"configured": True, **dict(row)}


@router.get("/api/dealer/products")
async def dealer_products(search: str = ""):
    _, _, _, mapping = _dealer_access()
    status = _account_status(mapping["account_member_id"])
    result = await zoho.search_books_items(status["organization_id"], search.strip()[:100], page=1)
    return {"items": result.get("items", result.get("data", []))}


@router.get("/api/dealer/products/{item_id}/image")
async def dealer_product_image(item_id: str):
    if not re.fullmatch(r"[0-9]{1,64}", item_id):
        raise HTTPException(422, "Select a valid Zoho Books product")
    _, org, _, _ = _dealer_access()
    response = await zoho.download_books_item_image(org, item_id)
    return Response(response.content, media_type=response.headers.get("content-type") or "application/octet-stream",
                    headers={"Cache-Control": "private, max-age=300"})


@router.get("/api/dealer/gst-groups")
async def dealer_gst_groups():
    _, _, _, mapping = _dealer_access()
    status = _account_status(mapping["account_member_id"])
    result = await zoho.taxes_for_documents(status["organization_id"])
    return {"taxes": result.get("taxes", [])}


@router.get("/api/dealer/invoices")
async def dealer_invoices():
    _, org, dealer, mapping = _dealer_access()
    with require_db() as db:
        rows = [row_dict(row) for row in db.execute(text("""select id,action_key,zoho_invoice_id,account_member_id,
              previous_zoho_invoice_id,state,invoice_number,invoice_status,invoice_date,
              invoice_total,invoice_balance,invoice_is_editable,created_at,updated_at
              from dealer_invoice_references
            where organisation_id=cast(:org as uuid) and dealer_id=cast(:dealer as uuid)
              order by updated_at desc"""),
            {"org": org, "dealer": dealer}).all()]
    blocked_updates = {row["previous_zoho_invoice_id"] for row in rows
                       if row["previous_zoho_invoice_id"] and row["state"] in {"creating", "replacing", "void_pending", "uncertain", "cleanup_pending"}}
    # This is intentionally a Supabase-only read. Provider-backed data is
    # refreshed by the detail/edit/download routes, then written back here.
    invoices = []
    for row in rows:
        if not row["zoho_invoice_id"]:
            continue
        cached_invoice = {
            "status": row.get("invoice_status"),
            "total": row.get("invoice_total"),
            "balance": row.get("invoice_balance"),
            "is_editable": row.get("invoice_is_editable", True),
        }
        invoices.append({
            "invoice_id": row["zoho_invoice_id"],
            "invoice_number": row.get("invoice_number"),
            "status": row.get("invoice_status") or ("Reconciliation required" if row["state"] in _UNRESOLVED_INVOICE_STATES else "Unavailable"),
            "updated_at": row.get("updated_at"),
            "total": row.get("invoice_total"),
            "balance": row.get("invoice_balance"),
            "state": row["state"],
            "previous_invoice_id": row["previous_zoho_invoice_id"],
            "can_update": _invoice_can_update(cached_invoice) and row["state"] == "active"
                and str(row["account_member_id"]) == str(mapping["account_member_id"])
                and row["zoho_invoice_id"] not in blocked_updates,
        })
    unresolved = sum(1 for row in rows if row["state"] in {"creating", "replacing", "void_pending", "uncertain", "cleanup_pending"})
    return {"items": invoices, "unresolved_count": unresolved}


@router.get("/api/dealer/invoices/{invoice_id}")
async def dealer_invoice_detail(invoice_id: str):
    _, org, dealer, _ = _dealer_access()
    with require_db() as db:
        row = db.execute(text("""select account_member_id from dealer_invoice_references
            where organisation_id=cast(:org as uuid) and dealer_id=cast(:dealer as uuid)
              and zoho_invoice_id=:invoice"""),
            {"org": org, "dealer": dealer, "invoice": invoice_id}).first()
    if not row:
        raise HTTPException(404, "Invoice not found")
    previous = _set_account(row[0])
    try:
        status = _account_status(row[0])
        result = await zoho.books_invoice(status["organization_id"], invoice_id)
        invoice = result.get("invoice") or {}
        _cache_invoice_by_id(org, dealer, invoice_id, invoice)
        return {"invoice": invoice}
    finally:
        set_member_id(previous)


@router.post("/api/dealer/invoices")
async def create_dealer_invoice(cart: DealerCart):
    _, org, dealer, mapping = _dealer_access()
    result = await _create_and_record(org, dealer, mapping, cart)
    return _attach_dealer_invoice_to_pipeline(result, org, dealer, mapping, cart)


@router.post("/api/dealer/preview")
async def preview_dealer_order(cart: DealerCart):
    _, _, _, mapping = _dealer_access()
    status = _account_status(mapping["account_member_id"])
    _, preview = await _invoice_payload(status["organization_id"], mapping, cart)
    return preview


@router.post("/api/dealer/invoices/{invoice_id}/replace")
async def replace_dealer_invoice(invoice_id: str, cart: DealerCart):
    _, org, dealer, mapping = _dealer_access()
    existing = _existing_action(org, dealer, cart, invoice_id)
    if existing:
        return {"invoice_id": existing["zoho_invoice_id"] or existing["previous_zoho_invoice_id"], "duplicate_request": True}
    with require_db() as db:
        previous = db.execute(text("""select account_member_id,state from dealer_invoice_references
            where organisation_id=cast(:org as uuid) and dealer_id=cast(:dealer as uuid)
              and zoho_invoice_id=:invoice"""),
            {"org": org, "dealer": dealer, "invoice": invoice_id}).mappings().first()
    if not previous or previous["state"] != "active":
        raise HTTPException(404, "Eligible invoice not found")
    if str(previous["account_member_id"]) != str(mapping["account_member_id"]):
        raise HTTPException(409, "This invoice belongs to a previous Dealer account mapping")
    account_previous = _set_account(mapping["account_member_id"])
    try:
        status = _account_status(mapping["account_member_id"])
        detail = await zoho.books_invoice(status["organization_id"], invoice_id)
        invoice = detail.get("invoice") or {}
        _cache_invoice_by_id(org, dealer, invoice_id, invoice)
        invoice_status = str(invoice.get("status") or "").lower()
        if not _invoice_can_update(invoice):
            raise HTTPException(409, "Only editable unpaid Draft, Sent, Due, or Overdue invoices can be updated")
        if invoice_status == "draft":
            payload, preview = await _invoice_payload(status["organization_id"], mapping, cart)
            customer_id = str(invoice.get("customer_id") or "")
            if not customer_id:
                raise HTTPException(409, "The invoice has no Zoho Books customer; contact your administrator")
            payload["customer_id"] = customer_id
            action, fresh = _claim_action(org, dealer, mapping["account_member_id"], cart, invoice_id)
            if not fresh:
                return {"invoice_id": action["zoho_invoice_id"] or action["previous_zoho_invoice_id"], "duplicate_request": True}
            try:
                latest = (await zoho.books_invoice(status["organization_id"], invoice_id)).get("invoice") or {}
            except Exception as error:
                with require_db() as db:
                    db.execute(text("update dealer_invoice_references set state='failed',updated_at=now() where id=cast(:id as uuid)"),
                               {"id": str(action["id"])})
                    db.commit()
                log.warning("dealer_invoice_update_check_failed action_id=%s exception_type=%s", action["id"], type(error).__name__)
                raise HTTPException(502, "Could not verify the invoice before updating. Refresh and try again.") from error
            if str(latest.get("status") or "").lower() != "draft" or latest.get("is_editable", True) is False:
                with require_db() as db:
                    db.execute(text("update dealer_invoice_references set state='failed',updated_at=now() where id=cast(:id as uuid)"),
                               {"id": str(action["id"])})
                    db.commit()
                raise HTTPException(409, "The invoice is no longer an editable Draft. Refresh and try again.")
            if str(latest.get("customer_id") or "") != customer_id:
                with require_db() as db:
                    db.execute(text("update dealer_invoice_references set state='failed',updated_at=now() where id=cast(:id as uuid)"),
                               {"id": str(action["id"])})
                    db.commit()
                raise HTTPException(409, "The invoice customer changed. Refresh and try again.")
            try:
                result = await zoho.update_invoice(status["organization_id"], invoice_id, payload)
                if str((result.get("invoice") or {}).get("invoice_id") or "") != invoice_id:
                    raise ValueError("Zoho did not confirm the updated invoice")
            except Exception as error:
                with require_db() as db:
                    db.execute(text("update dealer_invoice_references set state='uncertain',updated_at=now() where id=cast(:id as uuid)"),
                               {"id": str(action["id"])})
                    db.commit()
                log.error("dealer_invoice_update_uncertain action_id=%s exception_type=%s", action["id"], type(error).__name__)
                raise HTTPException(502, "The invoice update could not be confirmed. Reconcile it in Zoho Books before retrying.") from error
            with require_db() as db:
                db.execute(text("update dealer_invoice_references set state='active',updated_at=now() where id=cast(:id as uuid)"),
                           {"id": str(action["id"])})
                db.commit()
            _cache_invoice_by_id(org, dealer, invoice_id, result.get("invoice") or latest)
            result = {"invoice_id": invoice_id, "preview": preview}
            return _attach_dealer_invoice_to_pipeline(result, org, dealer, mapping, cart, invoice_id)
        result = await _create_and_record(org, dealer, mapping, cart, invoice_id)
        return _attach_dealer_invoice_to_pipeline(result, org, dealer, mapping, cart, invoice_id)
    finally:
        set_member_id(account_previous)


@router.get("/api/dealer/invoices/{invoice_id}/pdf")
async def dealer_invoice_pdf(invoice_id: str):
    _, org, dealer, _ = _dealer_access()
    with require_db() as db:
        row = db.execute(text("""select account_member_id from dealer_invoice_references
            where organisation_id=cast(:org as uuid) and dealer_id=cast(:dealer as uuid)
              and zoho_invoice_id=:invoice"""),
            {"org": org, "dealer": dealer, "invoice": invoice_id}).first()
    if not row:
        raise HTTPException(404, "Invoice not found")
    previous = _set_account(row[0])
    try:
        status = _account_status(row[0])
        detail = await zoho.books_invoice(status["organization_id"], invoice_id)
        _cache_invoice_by_id(org, dealer, invoice_id, detail.get("invoice") or {})
        content = await zoho.download_sales_document(status["organization_id"], "invoice", invoice_id)
        return Response(content, media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="invoice-{invoice_id}.pdf"'})
    finally:
        set_member_id(previous)


@router.get("/api/dealer/accounts")
def dealer_accounts():
    context, org, _ = _scope()
    if context.actor_role != "owner":
        raise HTTPException(403, "Only the Owner can assign Dealer accounts")
    with require_db() as db:
        rows = [row_dict(row) for row in db.execute(text("""select m.user_id as member_id,m.role,
                coalesce(p.display_name,u.email,'Account') as name
            from members m join auth.users u on u.id=m.user_id left join profiles p on p.id=m.user_id
            where m.organisation_id=cast(:org as uuid) and m.role in ('owner','salesperson') and m.status='active'
            order by m.role,p.display_name"""), {"org": org}).all()]
    accounts = []
    for row in rows:
        try:
            status = _account_status(row["member_id"])
            accounts.append({**row, "connected": True, "organization_id": status.get("organization_id")})
        except Exception:
            accounts.append({**row, "connected": False})
    return {"items": accounts}


@router.get("/api/dealer/{dealer_id}/accounts/{account_member_id}/contacts")
async def dealer_account_contacts(dealer_id: UUID, account_member_id: UUID, search: str = ""):
    context, org = _account_access(dealer_id)
    if context.actor_role == "salesperson" and str(account_member_id) != str(context.user.id):
        raise HTTPException(403, "A Sales Rep can only access their own connected account")
    status = _account_status(account_member_id)
    previous = _set_account(account_member_id)
    try:
        result = await zoho.search_books_customers(status["organization_id"], search.strip()[:100], page=1)
        return {"items": result.get("contacts", [])}
    finally:
        set_member_id(previous)


@router.get("/api/dealer/{dealer_id}/accounts/{account_member_id}/gst-groups")
async def dealer_account_gst_groups(dealer_id: UUID, account_member_id: UUID):
    context, _ = _account_access(dealer_id)
    if context.actor_role == "salesperson" and str(account_member_id) != str(context.user.id):
        raise HTTPException(403, "A Sales Rep can only access their own connected account")
    status = _account_status(account_member_id)
    previous = _set_account(account_member_id)
    try:
        result = await zoho.taxes_for_documents(status["organization_id"])
        return {"items": result.get("taxes", [])}
    finally:
        set_member_id(previous)


@router.put("/api/dealer/{dealer_id}/mapping")
async def save_dealer_mapping(dealer_id: UUID, body: DealerMapping):
    context, org = _account_access(dealer_id)
    if context.actor_role != "owner" and str(body.account_member_id) != str(context.user.id):
        raise HTTPException(403, "A Sales Rep can only assign their own connected account")
    status = _account_status(body.account_member_id)
    if body.gst_group_id:
        previous = _set_account(body.account_member_id)
        try:
            taxes = await zoho.taxes_for_documents(status["organization_id"])
            if not any(str(tax.get("tax_id")) == body.gst_group_id for tax in taxes.get("taxes", [])):
                raise HTTPException(422, "Select an active GST Group from the connected Zoho Books account")
        finally:
            set_member_id(previous)
    with require_db() as db:
        db.execute(text("""insert into dealer_account_mappings
            (organisation_id,dealer_id,account_member_id,books_contact_id,discount_percent,gst_group_id,updated_at)
            values(cast(:org as uuid),cast(:dealer as uuid),cast(:account as uuid),'',
                   :discount,:gst,now())
            on conflict (organisation_id,dealer_id) do update set
              books_contact_id=case when dealer_account_mappings.account_member_id=excluded.account_member_id
                                    then dealer_account_mappings.books_contact_id else '' end,
              account_member_id=excluded.account_member_id,
              discount_percent=excluded.discount_percent,gst_group_id=excluded.gst_group_id,updated_at=now()"""),
            {"org": org, "dealer": str(dealer_id), "account": str(body.account_member_id),
             "discount": body.discount_percent, "gst": body.gst_group_id})
        db.commit()
    return {"saved": True}


