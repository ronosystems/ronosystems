# apps/epa_shop/services/sale_service.py
"""
Single source of truth for sale creation.

Used by:
  - process_sale()         (cart POS web view)
  - sale_process_single()  (single-item scan web view)
  - SaleCreateSerializer   (DRF API)
  - sync_sale()            (offline sync API — Step 3)

DO NOT duplicate sale logic anywhere else. If you need a new sale
entry point, call create_sale() with a SaleInput dataclass.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import List, Optional

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.companies.models import Branch
from apps.mpesa.models import MpesaTransaction
from apps.epa_shop.models import (
    Phone, Electronic, Accessory, Unit, Sale, SaleItem,
    Customer, Owner, BranchStock,
)
from apps.epa_shop.utils import record_stock_movement


# ============================================================
# Input dataclasses
# ============================================================

@dataclass
class SaleLineInput:
    product_kind: str              # 'phone' | 'electronic' | 'accessory'
    product_code: str              # stable key, e.g. "F000001"
    quantity: int
    unit_price: Decimal
    unit_identifier: Optional[str] = None   # IMEI/serial for tracked units


@dataclass
class SaleInput:
    company: object
    branch: Branch
    user: object
    customer_name: str
    customer_phone: str
    customer_email: str
    payment_method: str
    payment_status: str            # 'paid' | 'pending' | 'partially_paid'
    lines: List[SaleLineInput]
    payment_reference: Optional[str] = None
    client_uuid: Optional[str] = None
    local_receipt_number: str = ''
    sale_date: Optional[datetime] = None
    created_offline: bool = False
    customer_id_number: str = ''
    next_of_keen_name: str = ''
    next_of_keen_phone: str = ''


class SaleCreationError(Exception):
    """Raised to abort a sale cleanly inside transaction.atomic()."""
    def __init__(self, message, status=400):
        self.message = message
        self.status = status
        super().__init__(message)


# ============================================================
# Helpers
# ============================================================

def _resolve_product(company, product_code):
    p = Phone.objects.filter(company=company, product_code=product_code).first()
    if p:
        return p, 'Phone', (p.model or '')
    p = Electronic.objects.filter(company=company, product_code=product_code).first()
    if p:
        return p, 'Electronic', (p.model_number or '')
    p = Accessory.objects.filter(company=company, product_code=product_code).first()
    if p:
        return p, 'Accessory', (p.model or '')
    return None, None, None


def _content_type_for(product):
    if isinstance(product, Phone):
        return ContentType.objects.get_for_model(Phone)
    if isinstance(product, Electronic):
        return ContentType.objects.get_for_model(Electronic)
    if isinstance(product, Accessory):
        return ContentType.objects.get_for_model(Accessory)
    return None


def _snapshot_cogs(product, unit_price, quantity):
    if getattr(product, 'purchase_price', None):
        unit_cost = Decimal(str(product.purchase_price))
    else:
        unit_cost = Decimal(str(unit_price)) * Decimal('0.7')
    unit_cost = unit_cost.quantize(Decimal('0.01'))
    line_cogs = (unit_cost * Decimal(quantity)).quantize(Decimal('0.01'))
    return unit_cost, line_cogs


def calculate_tax(company, subtotal):
    """Tax-INCLUSIVE extraction — see original sale_views.py docstring."""
    from apps.companies.settings_views import get_company_settings
    try:
        company_settings = get_company_settings(company)
        payment = company_settings.get('payment', {})
    except Exception:
        return Decimal('0'), Decimal(str(subtotal))

    enable_tax = payment.get('enable_tax', False)
    try:
        rate = Decimal(str(payment.get('default_tax_rate', 0) or 0))
    except Exception:
        rate = Decimal('0')

    subtotal = Decimal(str(subtotal))
    if not enable_tax or rate <= 0:
        return Decimal('0'), subtotal

    tax = (subtotal * rate / (Decimal('100') + rate)).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP
    )
    return tax, subtotal


def _lookup_customer(company, phone):
    return Customer.objects.filter(company=company, phone_number=phone).first()


def _lookup_owner(company, phone):
    return Owner.objects.filter(company=company, phone=phone).first()


# ============================================================
# THE function
# ============================================================

@transaction.atomic
def create_sale(data: SaleInput) -> Sale:
    """
    Creates a Sale + SaleItems + stock movements + COGS snapshot.
    Atomic: all-or-nothing.

    Idempotency: if data.client_uuid is provided and a Sale with that
    UUID already exists, returns the existing Sale WITHOUT creating a
    duplicate.
    """
    # --- 0. Idempotency ---
    if data.client_uuid:
        existing = Sale.objects.filter(client_uuid=data.client_uuid).first()
        if existing:
            return existing

    # --- 1. Resolve + validate all lines (no writes yet) ---
    resolved = []
    subtotal = Decimal('0')
    for idx, line in enumerate(data.lines, start=1):
        if line.quantity <= 0:
            raise SaleCreationError(f'Row {idx}: quantity must be > 0')
        if line.unit_price < 0:
            raise SaleCreationError(f'Row {idx}: price cannot be negative')

        product, kind, sku = _resolve_product(data.company, line.product_code)
        if not product:
            raise SaleCreationError(
                f'Row {idx}: product "{line.product_code}" not found', status=404
            )

        unit = None
        if kind in ('Phone', 'Electronic'):
            if line.unit_identifier:
                filter_kwargs = {
                    'identifier': line.unit_identifier,
                    'status': 'available',
                }
                if kind == 'Phone':
                    filter_kwargs['phone'] = product
                else:
                    filter_kwargs['electronic'] = product
                # Lock the unit row so two concurrent terminals can't both
                # claim it. select_for_update() is a no-op on SQLite but
                # prevents double-sell on Postgres/MySQL.
                unit = (
                    Unit.objects.select_for_update()
                    .filter(**filter_kwargs)
                    .first()
                )
                if not unit:
                    label = 'IMEI' if kind == 'Phone' else 'Serial'
                    raise SaleCreationError(
                        f'{label} "{line.unit_identifier}" is not available'
                    )

            available = product.units.filter(status='available').count()
            if not line.unit_identifier and available < line.quantity:
                raise SaleCreationError(
                    f'Insufficient stock for "{product.name}". Available: {available}'
                )
        elif kind == 'Accessory':
            if product.total_quantity_in_stock < line.quantity:
                raise SaleCreationError(
                    f'Insufficient stock for "{product.name}". '
                    f'Available: {product.total_quantity_in_stock}'
                )

            # Also check the branch has enough — the POS only sees this
            # branch's stock, so a cashier shouldn't be able to sell
            # another branch's units by accident.
            ct = _content_type_for(product)
            bs = BranchStock.objects.filter(
                company=data.company,
                branch=data.branch,
                content_type=ct,
                object_id=product.id,
            ).select_for_update().first()
            if bs and bs.quantity_in_stock < line.quantity:
                raise SaleCreationError(
                    f'Branch "{data.branch.name}" has only '
                    f'{bs.quantity_in_stock} of "{product.name}" in stock.'
                )

        resolved.append({
            'product': product,
            'kind': kind,
            'sku': sku,
            'line': line,
            'unit': unit,
        })
        subtotal += line.unit_price * line.quantity

    # --- 2. Tax ---
    tax_amount, net_amount = calculate_tax(data.company, subtotal)

    # --- 3. Customer ---
    customer = None
    if data.customer_phone:
        customer = _lookup_customer(data.company, data.customer_phone)
        if not customer:
            customer = Customer.objects.create(
                company=data.company,
                full_name=data.customer_name,
                phone_number=data.customer_phone,
                email=data.customer_email,
                is_active=True,
            )

    # --- 4. Sale (Sale.save() assigns sale_number/company_sale_id/barcode) ---
    sale = Sale.objects.create(
        company=data.company,
        branch=data.branch,
        customer=customer,
        customer_name=data.customer_name,
        customer_phone=data.customer_phone,
        customer_email=data.customer_email,
        total_amount=subtotal,
        discount=Decimal('0'),
        tax=tax_amount,
        net_amount=net_amount,
        payment_status=data.payment_status,
        payment_method=data.payment_method,
        sold_by=data.user,
        sale_date=data.sale_date or timezone.now(),
        client_uuid=data.client_uuid,
        local_receipt_number=data.local_receipt_number or '',
        created_offline=data.created_offline,
    )

    # --- 5. M-Pesa link ---
    if data.payment_method in ('m-pesa', 'mpesa') and data.payment_reference:
        MpesaTransaction.objects.filter(
            company=data.company,
            mpesa_code__iexact=data.payment_reference,
        ).update(sale=sale)

    # --- 6. Items + unit + stock + movement + COGS ---
    running_cogs = Decimal('0.00')
    for entry in resolved:
        product = entry['product']
        kind = entry['kind']
        line = entry['line']
        unit = entry['unit']

        # Snapshot the pre-sale quantity for the StockMovement log.
        if kind in ('Phone', 'Electronic'):
            previous_quantity = product.units.filter(status='available').count()
        else:
            previous_quantity = product.total_quantity_in_stock

        # --- 6a. Unit-tracked products: mark the specific unit sold ---
        if unit is not None:
            unit.status = 'sold'
            unit.sold_date = data.sale_date or timezone.now()
            unit.owner_name = data.customer_name
            unit.owner_phone = data.customer_phone
            unit.save(update_fields=[
                'status', 'sold_date', 'owner_name', 'owner_phone',
            ])

        # --- 6b. Decrement product-level total_quantity_in_stock ---
        if kind in ('Phone', 'Electronic'):
            # Recompute from the actual available-unit count (authoritative).
            product.total_quantity_in_stock = (
                product.units.filter(status='available').count()
            )
            product.save(update_fields=['total_quantity_in_stock'])
        else:
            # Accessories: use F() for an atomic, race-free decrement.
            Accessory.objects.filter(pk=product.pk).update(
                total_quantity_in_stock=F('total_quantity_in_stock') - line.quantity
            )
            product.refresh_from_db(fields=['total_quantity_in_stock'])

        # --- 6c. Decrement BranchStock for THIS branch ---
        ct = _content_type_for(product)
        branch_stock = (
            BranchStock.objects.select_for_update()
            .filter(
                company=data.company,
                branch=data.branch,
                content_type=ct,
                object_id=product.id,
            )
            .first()
        )
        if unit is not None:
            # Single-unit sale — the unit was already validated as available
            # in Step 1. BranchStock is a quantity cache; keep it in sync if
            # the row exists, but don't raise on missing/stale cache.
            if branch_stock and branch_stock.quantity_in_stock > 0:
                branch_stock.quantity_in_stock -= 1
                branch_stock.save(update_fields=['quantity_in_stock'])
        else:
            # Quantity-based sale (accessories, non-unit phone/electronic) —
            # enforce the branch stock count.
            if not branch_stock:
                branch_stock = BranchStock.objects.create(
                    company=data.company,
                    branch=data.branch,
                    content_type=ct,
                    object_id=product.id,
                    quantity_in_stock=0,
                )
                if line.quantity > 0:
                    raise SaleCreationError(
                        f'No BranchStock row for "{product.name}" at '
                        f'"{data.branch.name}". Create the stock record first.'
                    )

            if branch_stock.quantity_in_stock < line.quantity:
                raise SaleCreationError(
                    f'Branch "{data.branch.name}" has only '
                    f'{branch_stock.quantity_in_stock} of "{product.name}" '
                    f'(needed {line.quantity}).'
                )
            branch_stock.quantity_in_stock -= line.quantity
            branch_stock.save(update_fields=['quantity_in_stock'])

        # --- 6d. COGS snapshot ---
        unit_cost, line_cogs = _snapshot_cogs(product, line.unit_price, line.quantity)

        # --- 6e. SaleItem ---
        SaleItem.objects.create(
            sale=sale,
            content_type=ct,
            object_id=product.id,
            item=product,
            item_name=product.display_name,
            item_sku=product.product_code,
            quantity=line.quantity,
            unit_price=line.unit_price,
            total_price=line.unit_price * line.quantity,
            unit=unit,
            unit_cost=unit_cost,
            cogs_amount=line_cogs,
        )
        running_cogs += line_cogs

        # --- 6f. StockMovement audit row ---
        record_stock_movement(
            product=product,
            movement_type='sale',
            quantity=-line.quantity,
            previous_quantity=previous_quantity,
            new_quantity=product.total_quantity_in_stock,
            branch=data.branch,
            unit=unit,
            reference_id=f"SALE-{sale.id}",
            reference_model='Sale',
            notes=f"Sale ({data.payment_status}) - {data.customer_name}",
            performed_by=data.user,
        )

    # --- 7. Write cogs_amount WITHOUT triggering post_save ---
    # `sale.save(update_fields=['cogs_amount'])` would fire
    # sale_post_save_handler → update_cogs_from_sale → which can
    # overwrite stock values we just decremented above. Use
    # QuerySet.update() instead: it writes the column directly,
    # bypassing model.save() and therefore bypassing the signal.
    sale.cogs_amount = running_cogs
    Sale.objects.filter(pk=sale.pk).update(cogs_amount=running_cogs)
    sale.refresh_from_db(fields=['cogs_amount'])

    # --- 8. Credit COGS exactly once, now that items exist ---
    # The Sale post_save signal fires BEFORE SaleItems are created,
    # so it can't do this. Do it explicitly here, after everything
    # else is committed.
    if sale.payment_status == 'paid' and not sale.cogs_transactions.exists():
        try:
            from apps.epa_shop.finance_views import update_cogs_from_sale
            update_cogs_from_sale(sale)
        except Exception:
            # COGS accounting should not fail an otherwise-complete sale.
            import traceback
            traceback.print_exc()

    return sale