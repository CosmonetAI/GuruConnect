"""Member-scoped, idempotent Books documents and native Zoho Books delivery."""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import math
from typing import Literal
from uuid import UUID, NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Header
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from .sales_pdf import render_demo_sales_pdf
from .document_email import EmailDeliveryError, delivery_fingerprint, send_document_email


log = logging.getLogger(__name__)


class SalesLine(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    item_id: str = Field(min_length=1, max_length=100)
    quantity: float = Field(gt=0, le=100000, strict=True)
    rate: float = Field(gt=0, le=1000000000, strict=True)
    discount: float = Field(default=0, ge=0, le=1000000000, strict=True)
    discount_type: Literal['percentage', 'fixed'] = 'percentage'
    description: str = Field(default='', max_length=2000)
    tax_id: str | None = Field(default=None, max_length=100)


class DocumentEmailInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_id: UUID
    recipient: str = Field(default='', max_length=320)
    subject: str = Field(default='', max_length=240)
    message: str = Field(default='', max_length=10000)


class SalesDocumentInput(DocumentEmailInput):
    type: Literal['invoice', 'quote', 'sales-order', 'purchase-order']
    customer_type: Literal['customer', 'vendor'] = 'customer'
    delivery: Literal['email', 'download'] = 'download'
    line_items: list[SalesLine] = Field(min_length=1, max_length=50)
    source_document_id: str | None = Field(default=None, min_length=1, max_length=100)
    source_document_number: str | None = Field(default=None, min_length=1, max_length=100)
    # When a document is created from a registered session, keep the exact
    # local enquiry link so the existing CRM lead can be updated in place.
    enquiry_id: UUID | None = None


def signature(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str).encode()).hexdigest()


def _timestamp():
    return datetime.now(ZoneInfo('UTC')).isoformat()


def _catalogue_number(value):
    """Read provider numeric facts without coercing unknown values to zero."""
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    return result if result.is_finite() else None


def _catalogue_boolean(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in {'true', 'false'}:
        return value.strip().lower() == 'true'
    return None


def _stock_tracked(item):
    # Books distinguishes inventory from sales-only goods and services. A
    # service's zero-valued stock placeholder does not make it unavailable.
    # Contradictory metadata stays subject to the stricter inventory check.
    tracking = _catalogue_boolean(item.get('track_inventory'))
    item_type = str(item.get('item_type') or '').strip().lower()
    product_type = str(item.get('product_type') or '').strip().lower()
    if tracking is True or item_type == 'inventory':
        return True
    if tracking is False or product_type in {'service', 'digital_service', 'capital_service'} or item_type in {'sales', 'sales_and_purchases'}:
        return False
    return None


def _available_quantity(item):
    # Prefer available-for-sale facts over physical on-hand totals. A negative
    # or malformed available value cannot be replaced by a positive on-hand
    # value; that would conceal reservations or inconsistent inventory.
    for field in ('available_stock', 'available_for_sale_stock', 'actual_available_stock', 'stock_on_hand'):
        value = item.get(field)
        if value is not None and (not isinstance(value, str) or value.strip()):
            return _catalogue_number(value)
    return None


def _catalogue_review(code, message):
    return HTTPException(409, {'code': code, 'document_started': False, 'message': message})


def _zoho_document_rejection(error):
    response = getattr(error, 'response', None)
    if response is None or not 400 <= response.status_code < 500:
        return None
    try:
        payload = response.json()
    except Exception:
        payload = {}
    provider_message = str(payload.get('message') or '').strip() if isinstance(payload, dict) else ''
    provider_code = str(payload.get('code') or '').strip() if isinstance(payload, dict) else ''
    lowered = provider_message.lower()
    if 'gst' in lowered and ('not registered' in lowered or 'enable gst' in lowered or 'tax settings' in lowered):
        return 'Zoho Books has tax rules, but GST is not enabled for this organization. Enable GST in Zoho Books under Settings → Taxes, complete the GST registration details, then refresh the GST rules here.'
    if provider_code == '1016' or 'specified tax is not allowed' in lowered:
        return 'This GST rule is not available for Zoho Books sales documents. Refresh the GST rules and choose a GST group marked for intra-state or inter-state use, rather than an individual CGST/SGST component.'
    # A definitive Zoho 4xx validation response means the provider rejected the
    # request before creation. Surface it as a safe, retryable form error so it
    # is not incorrectly shown as an uncertain document creation.
    if provider_message:
        return f'Zoho Books rejected this document: {provider_message}'
    return 'Zoho Books rejected this document. Review the selected customer, items, and tax rules, then try again.'


class DocumentRepository:
    """One durable state record per request, using either SQLite or PostgreSQL."""
    def __init__(self, scope, *, local_store=None, database_factory=None):
        self.scope, self.local_store, self.database_factory = scope, local_store, database_factory

    def _matches(self, row):
        return row and all(str(row.get(key)) == str(self.scope[key]) for key in ('organisation_id', 'member_id', 'session_id'))

    def get(self, identity):
        if self.local_store:
            row = self.local_store.get('sales_documents', str(identity))
        else:
            with self.database_factory() as db:
                result = db.execute(text('''select data from voice_sales_documents where id=cast(:id as uuid)
                  and organisation_id=cast(:organisation_id as uuid) and member_id=cast(:member_id as uuid)
                  and session_id=cast(:session_id as uuid)'''), {**self.scope, 'id': str(identity)}).first()
                row = result[0] if result else None
        return row if self._matches(row) else None

    def claim(self, row):
        if self.local_store:
            from recorder.local_store import encoded
            with self.local_store.transaction() as db:
                result = db.execute("insert into records values('sales_documents',?,?) on conflict(table_name,id) do nothing", (row['id'], encoded(row)))
                fresh = result.rowcount == 1
        else:
            with self.database_factory() as db:
                fresh = db.execute(text('''insert into voice_sales_documents(id,organisation_id,member_id,session_id,request_id,data)
                  values(cast(:id as uuid),cast(:organisation_id as uuid),cast(:member_id as uuid),cast(:session_id as uuid),cast(:request_id as uuid),cast(:data as jsonb))
                  on conflict(id) do nothing returning id'''), {**row, 'data': json.dumps(row)}).first() is not None
                db.commit()
        return self.get(row['id']), fresh

    def patch(self, identity, updates, expected=None):
        if self.local_store:
            from recorder.local_store import encoded
            with self.local_store.transaction() as db:
                found = db.execute("select data from records where table_name='sales_documents' and id=?", (str(identity),)).fetchone()
                row = json.loads(found['data']) if found else None
                if not self._matches(row):
                    raise HTTPException(404, 'Sales document not found')
                if any(row.get(key) != value for key, value in (expected or {}).items()):
                    raise HTTPException(409, 'Document processing is already in progress. Retry the same action to check its result.')
                row.update(updates, updated_at=_timestamp())
                db.execute("update records set data=? where table_name='sales_documents' and id=?", (encoded(row), str(identity)))
        else:
            with self.database_factory() as db:
                found = db.execute(text('''select data from voice_sales_documents where id=cast(:id as uuid)
                  and organisation_id=cast(:organisation_id as uuid) and member_id=cast(:member_id as uuid)
                  and session_id=cast(:session_id as uuid) for update'''), {**self.scope, 'id': str(identity)}).first()
                row = found[0] if found else None
                if not self._matches(row):
                    raise HTTPException(404, 'Sales document not found')
                if any(row.get(key) != value for key, value in (expected or {}).items()):
                    raise HTTPException(409, 'Document processing is already in progress. Retry the same action to check its result.')
                row.update(updates, updated_at=_timestamp())
                db.execute(text('update voice_sales_documents set data=cast(:data as jsonb),updated_at=now() where id=cast(:id as uuid)'), {'id': str(identity), 'data': json.dumps(row)})
                db.commit()
        return row

    def discard(self, identity, expected=None):
        """Remove a locally recorded request that the provider definitely rejected."""
        if self.local_store:
            with self.local_store.transaction() as db:
                row = db.execute("select data from records where table_name='sales_documents' and id=?", (str(identity),)).fetchone()
                current = json.loads(row['data']) if row else None
                if self._matches(current) and all(current.get(key) == value for key, value in (expected or {}).items()):
                    db.execute("delete from records where table_name='sales_documents' and id=?", (str(identity),))
            return
        with self.database_factory() as db:
            row = db.execute(text('''select data from voice_sales_documents where id=cast(:id as uuid)
              and organisation_id=cast(:organisation_id as uuid) and member_id=cast(:member_id as uuid)
              and session_id=cast(:session_id as uuid) for update'''), {**self.scope, 'id': str(identity)}).first()
            current = row[0] if row else None
            if self._matches(current) and all(current.get(key) == value for key, value in (expected or {}).items()):
                db.execute(text('delete from voice_sales_documents where id=cast(:id as uuid)'), {'id': str(identity)})
                db.commit()


class SalesDocumentService:
    TYPES = {'invoice': ('create_invoice', 'update_invoice', 'invoice', 'invoice_id', 'invoice_number'),
             'quote': ('create_estimate', 'update_estimate', 'estimate', 'estimate_id', 'estimate_number'),
             'sales-order': ('create_sales_order', 'update_sales_order', 'salesorder', 'salesorder_id', 'salesorder_number'),
             'purchase-order': ('create_purchase_order', 'update_purchase_order', 'purchaseorder', 'purchaseorder_id', 'purchaseorder_number')}

    def __init__(self, repository, customer, *, zoho=None, settings=None, demo=False, sender=None, document_sync=None):
        self.repository, self.customer, self.zoho = repository, customer, zoho
        self.settings, self.demo, self.sender, self.document_sync = settings, demo, sender or send_document_email, document_sync

    async def _sync_document(self, row, body):
        if not self.document_sync or row.get('demo'):
            return
        try:
            await self.document_sync(row, body)
        except Exception as error:
            # Books creation and delivery remain successful even if the CRM
            # provider is temporarily unavailable. The next document retry or
            # reconciliation can safely update the same lead again.
            log.warning('session_document_crm_sync_failed document_id=%s exception_type=%s', row.get('id'), type(error).__name__)

    async def options(self):
        if not self.demo:
            status = await asyncio.to_thread(self.zoho.status)
            if not status.get('connected') or not status.get('organization_id'):
                raise HTTPException(409, 'Connect the salesperson’s Zoho Books account and select an organization first.')
        if self.demo:
            document_types = list(self.TYPES)
            create_types = list(self.TYPES)
            edit_types = list(self.TYPES)
        else:
            from .db import current_workspace, document_permission
            current_workspace()
            document_types = [document_type for document_type in self.TYPES
                              if document_permission(document_type, 'create') or document_permission(document_type, 'edit')]
            create_types = [document_type for document_type in self.TYPES if document_permission(document_type, 'create')]
            edit_types = [document_type for document_type in self.TYPES if document_permission(document_type, 'edit')]
        taxes = []
        taxes_updated_at = None
        if not self.demo:
            status = await asyncio.to_thread(self.zoho.status)
            tax_loader = getattr(self.zoho, 'taxes_for_documents', None)
            tax_payload = await tax_loader(status.get('organization_id')) if tax_loader else {}
            taxes = tax_payload.get('taxes', []) if isinstance(tax_payload, dict) else []
            taxes_updated_at = tax_payload.get('updated_at') if isinstance(tax_payload, dict) else None
        return {'mode': 'local-demo' if self.demo else 'zoho', 'customer': self.customer,
                'customer_type': 'customer', 'document_types': document_types,
                'document_create_types': create_types, 'document_edit_types': edit_types,
                'taxes': taxes, 'taxes_updated_at': taxes_updated_at,
                'email': {'provider': 'zoho_books', 'configured': not self.demo}}

    async def _lines(self, lines, org):
        if self.demo:
            from recorder.demo_catalogue import ITEMS
            catalogue = {item['item_id']: item for item in ITEMS}
        else:
            gate = asyncio.Semaphore(3)
            async def fetch(item_id):
                async with gate:
                    result = await self.zoho.request('GET', f'/books/v3/items/{item_id}', params={'organization_id': org})
                return item_id, result.get('item') or {}
            if any(not line.item_id.isdigit() for line in lines):
                raise HTTPException(422, 'Select products from the connected Zoho Books catalogue.')
            catalogue = dict(await asyncio.gather(*(fetch(item_id) for item_id in dict.fromkeys(line.item_id for line in lines))))
        quantities = {}
        for line in lines:
            quantities[line.item_id] = quantities.get(line.item_id, Decimal(0)) + Decimal(str(line.quantity))
        clean = []
        for line in lines:
            item = catalogue.get(line.item_id)
            status = str((item or {}).get('status') or '').strip().lower()
            if (not item or str(item.get('item_id')) != line.item_id or status not in {'', 'active', 'enabled'}
                    or _catalogue_boolean(item.get('can_be_sold')) is False or str(item.get('item_type') or '').strip().lower() == 'purchases'):
                raise _catalogue_review('catalogue_item_unavailable', 'An item is unavailable. Refresh the catalogue and review the cart.')
            current_price = _catalogue_number(item.get('rate'))
            price = float(current_price) if current_price is not None else 0
            if current_price is None or not math.isfinite(price) or price <= 0 or item.get('price_status') not in (None, '', 'known'):
                raise _catalogue_review('catalogue_price_unconfirmed', 'An item has no usable catalogue price. Confirm its positive selling price in Zoho Books before creating a document.')
            if abs(current_price - Decimal(str(line.rate))) > Decimal('0.005'):
                raise _catalogue_review('catalogue_price_changed', 'A catalogue price changed. Refresh the cart before creating the document.')
            if _stock_tracked(item) is not False:
                available = _available_quantity(item)
                if (available is not None and available <= 0) or item.get('availability_status') == 'out_of_stock':
                    raise _catalogue_review('catalogue_out_of_stock', 'An item is out of stock. Refresh the catalogue and review the cart.')
                if available is None or item.get('availability_status') == 'needs_review':
                    raise _catalogue_review('catalogue_stock_unconfirmed', 'Current stock could not be confirmed for an inventory item. Review its stock in Zoho Books before creating a document.')
                if quantities[line.item_id] > available:
                    raise _catalogue_review('catalogue_stock_insufficient', 'The requested quantity exceeds current available stock. Refresh the catalogue and review the cart.')
            amount = price * line.quantity
            if (line.discount_type == 'percentage' and line.discount > 100) or (line.discount_type == 'fixed' and line.discount > amount):
                raise HTTPException(422, 'A line discount exceeds its price.')
            # Use Books' documented percentage syntax for both cart modes.
            # A line-level fixed amount has an equivalent percentage, avoiding
            # ambiguity between a unit discount and a whole-line discount.
            percentage = Decimal(str(line.discount)) if line.discount_type == 'percentage' else (
                Decimal(str(line.discount)) * 100 / (Decimal(str(price)) * Decimal(str(line.quantity))) if amount else Decimal(0))
            discount = f'{percentage.quantize(Decimal("0.000000000001")).normalize():f}%'
            selected_tax_id = line.tax_id or item.get('tax_id')
            clean.append({'item_id': line.item_id, 'name': item.get('name') or item.get('item_name'),
                          'sku': item.get('sku') or '', 'rate': price, 'quantity': line.quantity,
                          'discount': discount, 'discount_amount': line.discount if line.discount_type == 'fixed' else amount * line.discount / 100,
                          'description': line.description or item.get('description') or '',
                          **({'tax_id': selected_tax_id} if selected_tax_id and not self.demo else {})})
        return clean

    async def create(self, body: SalesDocumentInput):
        scope = self.repository.scope
        identity = str(uuid5(NAMESPACE_URL, f"guruconnect:sales-document:{scope['organisation_id']}:{scope['member_id']}:{scope['session_id']}:{body.request_id}"))
        request_payload = body.model_dump(mode='json')
        # Keep retries for documents created before the enquiry link was
        # added idempotent. A missing optional link is not part of the old
        # request signature; an explicit link remains part of new requests.
        if request_payload.get('enquiry_id') is None:
            request_payload.pop('enquiry_id', None)
        hashed = signature(request_payload)
        existing = await asyncio.to_thread(self.repository.get, identity)
        if existing:
            if existing['request_hash'] != hashed:
                raise HTTPException(409, 'This action key belongs to a different document. Review the cart and start a new action.')
            if body.delivery == 'email' and existing.get('state') == 'created' and existing['delivery']['status'] == 'not_requested':
                await self._sync_document(existing, body)
                return await self.email(identity, DocumentEmailInput(**{key: getattr(body, key) for key in ('request_id', 'recipient', 'subject', 'message')}))
            await self._sync_document(existing, body)
            return await self._response(existing)
        if body.delivery == 'email':
            self._email_available(body.recipient)
            self._mail_content(body.subject, body.message)
        status = {} if self.demo else await asyncio.to_thread(self.zoho.status)
        org = status.get('organization_id')
        if not self.demo and (not status.get('connected') or not org):
            raise HTTPException(409, 'Connect Zoho Books and select an organization first.')
        lines = await self._lines(body.line_items, org)
        if body.type == 'purchase-order' and body.customer_type != 'vendor':
            raise HTTPException(422, 'Purchase orders are available only for vendors.')
        if body.type != 'purchase-order' and body.customer_type == 'vendor':
            raise HTTPException(422, 'Vendors can only receive purchase orders.')
        row = {**scope, 'id': identity, 'request_id': str(body.request_id), 'request_hash': hashed,
               'type': body.type, 'state': 'creating', 'demo': self.demo, 'books_org': org,
               'enquiry_id': str(body.enquiry_id) if body.enquiry_id else None,
               'customer': self.customer, 'lines': lines, 'currency': status.get('currency') or 'INR',
               'delivery': {'status': 'not_requested', 'provider': 'zoho_books'},
               'created_at': _timestamp(), 'updated_at': _timestamp()}
        row, fresh = await asyncio.to_thread(self.repository.claim, row)
        if not fresh:
            if row['request_hash'] != hashed:
                raise HTTPException(409, 'This action key belongs to a different document.')
            return await self._response(row)
        try:
            if self.demo:
                document = {'external_id': None, 'number': f'SAMPLE-{body.type.upper()}-{identity[:8]}'}
            else:
                contact = await self.zoho.ensure_books_contact(org, name=self.customer['name'], email=self.customer.get('email') or None,
                                                             phone=self.customer.get('phone'), contact_type=body.customer_type)
                contact_id = contact.get('contact_id') or contact.get('id')
                if not contact_id:
                    raise RuntimeError('books_contact_missing')
                create_method, update_method, key, id_key, number_key = self.TYPES[body.type]
                zone = ZoneInfo(getattr(self.settings, 'app_timezone', None) or 'Asia/Kolkata')
                source_id = body.source_document_id
                party_key = 'vendor_id' if body.type == 'purchase-order' else 'customer_id'
                payload = {party_key: contact_id,
                    'date': datetime.now(zone).date().isoformat(),
                    'discount_type': 'item_level', 'is_discount_before_tax': True,
                    'line_items': [{k: v for k, v in item.items() if k not in {'name', 'sku', 'discount_amount'}} for item in lines],
                    'notes': 'Updated from ConnectCosmos customer session' if source_id else 'Created from ConnectCosmos customer session'}
                if not source_id:
                    payload['reference_number'] = f'GC-{identity}'
                if source_id:
                    payload['reason'] = 'Updated from ConnectCosmos customer session'
                    result = await getattr(self.zoho, update_method)(org, source_id, payload)
                else:
                    result = await getattr(self.zoho, create_method)(org, payload)
                created = result.get(key) or {}
                if source_id and not created.get(id_key):
                    created[id_key] = source_id
                if not created.get(id_key):
                    raise RuntimeError('books_document_identity_missing')
                expected_total = sum(Decimal(str(line['rate'])) * Decimal(str(line['quantity'])) - Decimal(str(line['discount_amount'])) for line in lines)
                # Confirm Books preserved the reviewed line totals before any
                # email is submitted. Tax remains authoritative in Books.
                returned_lines = created.get('line_items') or []
                pricing_review = False
                if returned_lines and all(item.get('item_total') is not None for item in returned_lines):
                    actual_total = sum(Decimal(str(item['item_total'])) for item in returned_lines)
                    pricing_review = abs(actual_total - expected_total) > Decimal('0.01') * len(lines)
                document = {'external_id': str(created[id_key]), 'number': created.get(number_key) or body.source_document_number or str(created[id_key]),
                            'updated_existing': bool(source_id),
                            'pricing_review': pricing_review,
                            'total': created.get('total'), 'tax_total': created.get('tax_total'), 'currency_code': created.get('currency_code')}
            row = await asyncio.to_thread(self.repository.patch, identity, {**document, 'state': 'created'}, {'state': 'creating'})
        except Exception as error:
            rejection = _zoho_document_rejection(error)
            if rejection:
                await asyncio.to_thread(self.repository.discard, identity, {'state': 'creating'})
                raise HTTPException(422, {'code': 'zoho_document_rejected', 'document_started': False, 'message': rejection}) from None
            # A network failure may happen after Books accepted creation. Never
            # repeat it under this key; the reference lets an admin reconcile.
            await asyncio.to_thread(self.repository.patch, identity, {'state': 'creation_uncertain'})
            raise HTTPException(502, {'code': 'document_creation_uncertain', 'document_started': True, 'document_id': identity,
                'message': f'Document creation needs review in Zoho Books using reference GC-{identity}. Retrying will not create a duplicate.'}) from None
        await self._sync_document(row, body)
        if body.delivery == 'email':
            return await self.email(identity, DocumentEmailInput(**{key: getattr(body, key) for key in ('request_id', 'recipient', 'subject', 'message')}))
        return await self._response(row)

    def _email_available(self, recipient):
        import re
        if self.demo:
            raise HTTPException(409, 'Demo documents can be downloaded as samples. Email is available for real Zoho Books documents.')
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', recipient):
            raise HTTPException(422, 'Enter a valid recipient email or choose Create & download.')

    def _mail_content(self, subject, message):
        """Validate optional overrides without requiring them.

        Zoho Books uses the organization's configured template when subject
        and body are omitted. ConnectCosmos currently sends only the recipient,
        but keep validation for older callers that still provide overrides.
        """
        subject = str(subject or '').strip()
        message = str(message or '').strip()
        if subject and any(value in subject for value in '\r\n\0'):
            raise HTTPException(422, {'code': 'email_invalid_subject', 'document_started': False,
                'message': 'The email subject contains invalid characters.'})
        if message and '\0' in message:
            raise HTTPException(422, {'code': 'email_invalid_message', 'document_started': False,
                'message': 'The email message contains an invalid character.'})
        if bool(subject) != bool(message):
            raise HTTPException(422, {'code': 'email_invalid_message', 'document_started': False,
                'message': 'Provide both an email subject and message, or leave both blank to use the Zoho Books template.'})
        return subject, message

    async def _pdf(self, row):
        if row.get('demo'):
            # The renderer consumes line-level flat discounts, not Books' per-
            # unit wire representation used above.
            lines = [{**item, 'discount': item['discount_amount'], 'discount_type': 'fixed'} for item in row['lines']]
            return render_demo_sales_pdf(row['type'], row['customer'], lines, row.get('currency') or 'INR')
        status = await asyncio.to_thread(self.zoho.status)
        if str(status.get('organization_id')) != str(row['books_org']):
            raise HTTPException(409, {'code': 'document_pdf_unavailable', 'document_started': True, 'document_id': row['id'],
                'message': 'Select the Zoho Books organization used to create this document.'})
        return await self.zoho.download_sales_document(row['books_org'], row['type'], row['external_id'])

    async def _response(self, row, pdf=None):
        if not row:
            raise HTTPException(404, 'Sales document not found')
        if row['state'] != 'created':
            raise HTTPException(409, {'code': 'document_processing_pending', 'document_started': True, 'document_id': row['id'],
                'message': f'Document creation is in progress or needs review. Check Zoho reference GC-{row["id"]} before starting a different action.'})
        if row.get('pricing_review'):
            raise HTTPException(409, {'code': 'document_pricing_review', 'document_started': True, 'document_id': row['id'],
                'message': f'Zoho calculated different line totals. Review document {row.get("number")} in Books before sending. No email was submitted.'})
        filename = f"{row['type']}-{row['id'][:8]}.pdf"
        try:
            pdf = pdf if pdf is not None else await self._pdf(row)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(502, {'code': 'document_pdf_unavailable', 'document_started': True, 'document_id': row['id'],
                'message': 'The document was created, but its PDF is temporarily unavailable. Retry the same action; it will reuse the existing document.'}) from None
        return {'document': {key: row.get(key) for key in ('id', 'external_id', 'number', 'type', 'demo', 'updated_existing', 'total', 'tax_total', 'currency_code')},
                'delivery': row['delivery'], 'pdf': {'filename': filename, 'mime_type': 'application/pdf', 'base64': base64.b64encode(pdf).decode()}}

    async def email(self, identity, body: DocumentEmailInput):
        self._email_available(body.recipient)
        subject, message = self._mail_content(body.subject, body.message)
        row = await asyncio.to_thread(self.repository.get, str(identity))
        if not row or row['state'] != 'created':
            raise HTTPException(404, 'Created sales document not found')
        if row.get('pricing_review'):
            return await self._response(row)
        prior = row['delivery']
        action_hash = signature(body.model_dump(mode='json'))
        if prior.get('request_id') == str(body.request_id):
            if prior.get('request_hash') != action_hash:
                raise HTTPException(409, 'This delivery action belongs to different email details.')
            return await self._response(row)
        if prior['status'] in {'accepted', 'sending', 'uncertain'}:
            raise HTTPException(409, 'The previous email was submitted or needs delivery review. It will not be sent twice.')
        pdf = await self._pdf(row)
        delivery = {'provider': 'zoho_books', 'status': 'sending', 'request_id': str(body.request_id), 'request_hash': action_hash,
                    'fingerprint': delivery_fingerprint(recipient=body.recipient, subject=subject, message=message,
                        pdf_bytes=pdf, filename=f'{row["type"]}-{row["id"][:8]}.pdf')}
        row = await asyncio.to_thread(self.repository.patch, str(identity), {'delivery': delivery}, {'delivery': prior})
        try:
            if self.demo or self.sender is not send_document_email:
                receipt = await self.sender(recipient=body.recipient, subject=body.subject, message=body.message,
                    pdf_bytes=pdf, filename=f'{row["type"]}-{row["id"][:8]}.pdf',
                    delivery_key=f'{identity}:{body.request_id}', settings_override=self.settings)
            else:
                email_methods = {
                    'invoice': self.zoho.email_invoice,
                    'quote': self.zoho.email_estimate,
                    'sales-order': self.zoho.email_sales_order,
                }
                method = email_methods[row['type']]
                # An empty JSON body makes Zoho Books use the organization's
                # default email template. The recipient is the only input we
                # need from the salesperson.
                payload = {'to_mail_ids': [body.recipient]}
                if subject and message:
                    payload.update({'subject': subject, 'body': message})
                receipt = await method(row['books_org'], row['external_id'], payload)
            delivery.update({'provider_response': receipt.get('message') if isinstance(receipt, dict) else None}, status='accepted', message='Submitted to Zoho Books for delivery.')
        except EmailDeliveryError as error:
            delivery.update(status='uncertain' if error.uncertain else 'failed',
                message='Email delivery needs review before resending.' if error.uncertain else 'Zoho Books did not accept the email. Download the PDF or retry email delivery.')
        except Exception:
            delivery.update(status='uncertain', message='Email submission could not be confirmed. Check Zoho Books before resending.')
        row = await asyncio.to_thread(self.repository.patch, str(identity), {'delivery': delivery})
        return await self._response(row, pdf)


def install_sales_document_routes(app, service_factory):
    async def service(session_id):
        return await asyncio.to_thread(service_factory, str(session_id))

    @app.get('/api/voice-sessions/{session_id}/sales-documents/options')
    async def options(session_id: UUID):
        return await (await service(session_id)).options()

    @app.post('/api/voice-sessions/{session_id}/sales-documents')
    async def create(session_id: UUID, body: SalesDocumentInput, idempotency_key: str | None = Header(default=None)):
        if idempotency_key and idempotency_key != str(body.request_id):
            raise HTTPException(409, 'The action key does not match this request.')
        workflow = await service(session_id)
        if not workflow.demo:
            from .db import require_document_permission
            require_document_permission(body.type, 'edit' if body.source_document_id else 'create')
        return await workflow.create(body)

    @app.post('/api/voice-sessions/{session_id}/sales-documents/{document_id}/email')
    async def email(session_id: UUID, document_id: UUID, body: DocumentEmailInput):
        return await (await service(session_id)).email(str(document_id), body)

    @app.get('/api/voice-sessions/{session_id}/sales-documents/{document_id}')
    async def saved(session_id: UUID, document_id: UUID):
        workflow = await service(session_id)
        row = await asyncio.to_thread(workflow.repository.get, str(document_id))
        return await workflow._response(row)
