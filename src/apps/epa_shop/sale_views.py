# apps/epa_shop/sale_views.py

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.utils import timezone
from django.http import JsonResponse
from django.db import transaction
from apps.companies.models import Branch
from .models import Phone, Electronic, Accessory, Unit, Sale, SaleItem, Customer, Owner, ReturnItem
from django.contrib.contenttypes.models import ContentType
from django.db import models
from .utils import record_stock_movement
from decimal import Decimal
from decimal import Decimal, ROUND_HALF_UP
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from apps.companies.support_utils import (
    get_active_company,
)
import json
from datetime import timedelta
from django.db.models import Sum, Q
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_POST
from apps.mpesa.models import MpesaTransaction
from django.http import Http404
import openpyxl
from openpyxl.styles import Font, PatternFill
from django.http import HttpResponse



# ============================================
# HELPER FUNCTION - User Role Checks
# ============================================

def is_admin_or_manager(user):
    """Check if user is admin, manager, or super admin"""
    return user.role in ['super_admin', 'company_admin', 'company_manager']


def get_user_branch(user):
    """Get the user's branch"""
    return user.branch if user else None


def calculate_tax(company, subtotal):
    """
    Return (tax_amount, net_amount) based on the company's Payment Settings.

    TAX-INCLUSIVE model (Kenyan retail):
        The subtotal IS the price the customer pays.
        Tax is extracted from it, not added on top.

        VAT = subtotal × rate / (100 + rate)
        net = subtotal   (unchanged — customer pays exactly the shelf price)

    If tax is disabled or rate is 0, returns (Decimal('0'), subtotal).
    """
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

    # Tax-INCLUSIVE extraction:  tax = subtotal × rate / (100 + rate)
    tax = (subtotal * rate / (Decimal('100') + rate)).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP
    )
    net = subtotal   # ← customer pays exactly what's on the shelf
    return tax, net


def _snapshot_cogs(product, unit_price, quantity):
    """
    Return (unit_cost, line_cogs) for a sale line — frozen at sale time.

    Used by every sale-creation path so historical COGS is immutable.
    Never called at report-time (that would re-introduce the bug).
    """
    if getattr(product, 'purchase_price', None):
        unit_cost = Decimal(str(product.purchase_price))
    else:
        unit_cost = Decimal(str(unit_price)) * Decimal('0.7')
    unit_cost = unit_cost.quantize(Decimal('0.01'))
    line_cogs = (unit_cost * Decimal(quantity)).quantize(Decimal('0.01'))
    return unit_cost, line_cogs

# ============================================
# PROCESS SALE
# ============================================

class SaleError(Exception):
    """Raised to abort a sale cleanly inside transaction.atomic()."""
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def _resolve_product(company, product_code):
    """
    Look up a product across the three models by product_code.
    Returns (product, category_type, sku) or (None, None, None).
    """
    # Phone
    p = Phone.objects.filter(company=company, product_code=product_code).first()
    if p:
        return p, 'Phone', (p.model or '')

    # Electronic
    p = Electronic.objects.filter(company=company, product_code=product_code).first()
    if p:
        return p, 'Electronic', (p.model_number or '')

    # Accessory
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

@login_required
def process_sale(request):
    """Process a sale from the POS using product_code."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    # ============================================
    # SUPPORT MODE: Get active company
    # ============================================
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return JsonResponse(
                {'error': 'Please select a company in support mode'},
                status=400,
            )
        return JsonResponse({'error': 'No company assigned'}, status=400)

    # ============================================
    # Parse JSON
    # ============================================
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON data'}, status=400)

    branch_id        = data.get('branch_id')
    customer_name    = (data.get('customer_name') or 'Walk-in Customer').strip()
    customer_phone   = (data.get('customer_phone') or '').strip()
    customer_email   = (data.get('customer_email') or '').strip()
    items            = data.get('items', []) or []
    payment_method   = data.get('payment_method', 'cash')
    payment_status   = data.get('payment_status', 'paid')
    payment_reference = (data.get('payment_reference') or '').strip() or None

    # ============================================
    # Basic top-level validation (cheap, no DB writes)
    # ============================================
    if not branch_id:
        return JsonResponse({'error': 'Branch is required'}, status=400)

    if not items:
        return JsonResponse({'error': 'No items in cart'}, status=400)

    if payment_status not in ('paid', 'pending'):
        return JsonResponse({'error': 'Invalid payment status'}, status=400)

    branch = Branch.objects.filter(id=branch_id, company=company).first()
    if not branch:
        return JsonResponse({'error': 'Branch not found'}, status=404)

    # ============================================
    # PHASE 1 + PHASE 2 inside one atomic block
    # ============================================
    try:
        with transaction.atomic():

            # ------------------------------------------------
            # PHASE 1 — VALIDATE EVERY LINE (no writes yet)
            # ------------------------------------------------
            subtotal = 0
            sale_items_data = []

            for idx, item in enumerate(items, start=1):
                product_code    = (item.get('product_code') or '').strip()
                quantity        = int(item.get('quantity', 1) or 1)
                price           = Decimal(str(item.get('price', 0) or 0))
                unit_identifier = item.get('unit_identifier') or None

                if not product_code:
                    raise SaleError(f'Row {idx}: product code is required.')

                if quantity <= 0:
                    raise SaleError(f'Row {idx}: quantity must be greater than 0.')

                if price < 0:
                    raise SaleError(f'Row {idx}: price cannot be negative.')

                # Resolve product
                product, category_type, sku = _resolve_product(company, product_code)
                if not product:
                    raise SaleError(
                        f'Product with code "{product_code}" not found.',
                        status=404,
                    )

                # ---- Resolve & validate unit for tracked products ----
                unit = None
                
                if category_type in ['Phone', 'Electronic']:
                    if unit_identifier:
                        filter_kwargs = {'identifier': unit_identifier, 'status': 'available'}
                        if category_type == 'Phone':
                            filter_kwargs['phone'] = product
                        else:
                            filter_kwargs['electronic'] = product

                        unit = Unit.objects.filter(**filter_kwargs).first()
                        if not unit:
                            raise SaleError(
                                f'{"IMEI" if category_type == "Phone" else "Serial"} "{unit_identifier}" is not available.'
                            )
                    
                    # Count available units
                    available_stock = product.units.filter(status='available').count()
                    if available_stock < quantity:
                        raise SaleError(
                            f'Insufficient stock for "{product.name}". Available: {available_stock}'
                        )

                elif category_type == 'Accessory':
                    if product.total_quantity_in_stock < quantity:
                        raise SaleError(
                            f'Insufficient stock for "{product.name}". Available: {product.total_quantity_in_stock}'
                        )

                subtotal += price * quantity
                sale_items_data.append({
                    'product':         product,
                    'product_code':    product_code,
                    'product_name':    product.name,
                    'sku':             sku,
                    'category_type':   category_type,
                    'quantity':        quantity,
                    'unit_price':      price,
                    'total_price':     price * quantity,
                    'unit':            unit,
                    'unit_identifier': unit_identifier,
                })

            # ------------------------------------------------
            # PHASE 2 — WRITE EVERYTHING (validation passed)
            # ------------------------------------------------

            # Tax
            tax_amount, net_amount = calculate_tax(company, subtotal)

            # Customer (create or reuse) — inside the atomic block
            customer = None
            if customer_phone:
                customer = Customer.objects.filter(
                    phone_number=customer_phone, company=company
                ).first()
                if not customer:
                    customer = Customer.objects.create(
                        company=company,
                        full_name=customer_name,
                        phone_number=customer_phone,
                        email=customer_email,
                        is_active=True,
                    )

            # Sale
            sale = Sale.objects.create(
                company=company,
                branch=branch,
                customer=customer,
                customer_name=customer_name,
                customer_phone=customer_phone,
                customer_email=customer_email,
                total_amount=subtotal,
                discount=0,
                tax=tax_amount,
                net_amount=net_amount,
                payment_status=payment_status,
                payment_method=payment_method,
                sold_by=request.user,
                sale_date=timezone.now(),
            )

            # Link the M-Pesa transaction to this sale
            if payment_method == 'm-pesa' and payment_reference:
                MpesaTransaction.objects.filter(
                    company=company,
                    mpesa_code__iexact=payment_reference,
                ).update(sale=sale)

            # Sale items + unit/stock mutations
            running_cogs = Decimal('0.00')
            for item_data in sale_items_data:
                product  = item_data['product']
                unit     = item_data['unit']
                qty      = item_data['quantity']
                cat_type = item_data['category_type']

                # Get previous quantity
                if cat_type in ['Phone', 'Electronic']:
                    previous_quantity = product.units.filter(status='available').count()
                else:
                    previous_quantity = product.total_quantity_in_stock

                # Mark unit as sold (Phone / Electronic)
                if unit is not None:
                    unit.status = 'sold'
                    unit.sold_date = timezone.now()
                    unit.owner_name = customer_name
                    unit.owner_phone = customer_phone
                    unit.save()

                # Decrement stock on the product
                if cat_type in ['Phone', 'Electronic']:
                    product.total_quantity_in_stock = product.units.filter(status='available').count()
                else:
                    product.total_quantity_in_stock -= qty
                
                product.save()

                # ─────────────────────────────────────────────
                # 👇 NEW: Decrement the branch-specific stock record
                # This is what the Product Details page reads
                # ─────────────────────────────────────────────
                from apps.epa_shop.models import BranchStock
                from django.contrib.contenttypes.models import ContentType

                ct = ContentType.objects.get_for_model(product.__class__)
                branch_stock, _ = BranchStock.objects.get_or_create(
                    company=company,
                    branch=branch,
                    content_type=ct,
                    object_id=product.id,
                    defaults={'quantity_in_stock': 0},
                )
                branch_stock.quantity_in_stock = max(0, branch_stock.quantity_in_stock - qty)
                branch_stock.save()

                # Snapshot historical COGS for this line
                unit_cost, line_cogs = _snapshot_cogs(
                    product, item_data['unit_price'], qty
                )

                # Create SaleItem
                SaleItem.objects.create(
                    sale=sale,
                    content_type=_content_type_for(product),
                    object_id=product.id,
                    item=product,
                    item_name=item_data['product_name'],
                    item_sku=item_data['product_code'],
                    quantity=qty,
                    unit_price=item_data['unit_price'],
                    total_price=item_data['total_price'],
                    unit=unit,
                    unit_cost=unit_cost,
                    cogs_amount=line_cogs,
                )

                running_cogs += line_cogs

                # Stock movement
                record_stock_movement(
                    product=product,
                    movement_type='sale',
                    quantity=-qty,
                    previous_quantity=previous_quantity,
                    new_quantity=product.total_quantity_in_stock,
                    branch=branch,
                    unit=unit,
                    notes=f"Sale ({payment_status}) - {customer_name}",
                    performed_by=request.user,
                )

            # ── Roll up the frozen COGS total on the sale ──
            sale.cogs_amount = running_cogs
            sale.save(update_fields=['cogs_amount'])

            # Customer stats — only count PAID sales toward purchases
            if customer and payment_status == 'paid':
#                 customer.total_purchases += net_amount
#                 customer.visit_count += 1
#                 customer.last_visit = timezone.now()
                customer.save()

            # ------------------------------------------------
            # SUCCESS
            # ------------------------------------------------
            return JsonResponse({
                'success': True,
                'message': (
                    'Sale completed successfully!'
                    if payment_status == 'paid'
                    else 'Sale saved as PENDING.'
                ),
                'sale_id': sale.id,
                'sale_number': sale.company_sale_id,
                'payment_status': payment_status,
                'subtotal': float(subtotal),
                'tax': float(tax_amount),
                'total': float(net_amount),
                'items_count': len(sale_items_data),
                'customer': customer_name,
            })

    except SaleError as e:
        return JsonResponse({'error': e.message}, status=e.status)

    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'error': str(e)}, status=500)




# ============================================
# FIELD-MAPPING HELPERS - FIX YA FieldError
# Customer / Owner zinaweza kuwa na majina tofauti ya field
# (full_name vs name, phone_number vs phone, national_id vs id_number)
# Hii helper inaangalia model yenyewe na inachagua field iliyopo
# ============================================

def _model_fields(model):
    return {f.name for f in model._meta.get_fields()}

def _pick_field(model, candidates):
    """Rudisha jina la field la kwanza lililopo kwenye model."""
    fields = _model_fields(model)
    for c in candidates:
        if c in fields:
            return c
    return None

def _customer_kwargs(customer_name, customer_phone, customer_email, customer_id_number, next_of_keen_name, next_of_keen_phone):
    """Tengeneza kwargs za Customer.create() zinazofanya kazi na model halisi."""
    kwargs = {}
    # name
    f = _pick_field(Customer, ['full_name', 'name'])
    if f: kwargs[f] = customer_name
    # phone
    f = _pick_field(Customer, ['phone_number', 'phone'])
    if f: kwargs[f] = customer_phone
    # email
    if 'email' in _model_fields(Customer):
        kwargs['email'] = customer_email
    # id
    f = _pick_field(Customer, ['national_id', 'id_number'])
    if f: kwargs[f] = customer_id_number
    # next of kin
    f = _pick_field(Customer, ['next_of_kin_name', 'next_of_keen_name'])
    if f: kwargs[f] = next_of_keen_name
    f = _pick_field(Customer, ['next_of_kin_phone', 'next_of_keen_phone'])
    if f: kwargs[f] = next_of_keen_phone
    # address / location / notes
    f = _pick_field(Customer, ['address', 'location', 'notes'])
    if f:
        kwargs[f] = f"ID: {customer_id_number} | Next of Keen: {next_of_keen_name} | NOK Phone: {next_of_keen_phone}"
    if 'is_active' in _model_fields(Customer):
        kwargs['is_active'] = True
    return kwargs

def _owner_kwargs(customer_name, customer_phone, customer_email, customer_id_number, next_of_keen_name, next_of_keen_phone):
    """Tengeneza kwargs za Owner.create() - Owner hana 'name'/'phone'/'id_number'/'address'."""
    kwargs = {}
    f = _pick_field(Owner, ['full_name', 'name'])
    if f: kwargs[f] = customer_name
    f = _pick_field(Owner, ['phone_number', 'phone'])
    if f: kwargs[f] = customer_phone
    if 'email' in _model_fields(Owner):
        kwargs['email'] = customer_email
    f = _pick_field(Owner, ['national_id', 'id_number'])
    if f: kwargs[f] = customer_id_number
    f = _pick_field(Owner, ['next_of_kin_name', 'next_of_keen_name'])
    if f: kwargs[f] = next_of_keen_name
    f = _pick_field(Owner, ['next_of_kin_phone', 'next_of_keen_phone'])
    if f: kwargs[f] = next_of_keen_phone
    f = _pick_field(Owner, ['location', 'address', 'notes'])
    if f:
        kwargs[f] = f"ID: {customer_id_number} | Next of Keen: {next_of_keen_name}"
    if 'is_active' in _model_fields(Owner):
        kwargs['is_active'] = True
    return kwargs

def _lookup_customer(company, phone):
    """Tafuta Customer kwa phone - jaribu phone_number kwanza, halafu phone."""
    fields = _model_fields(Customer)
    if 'phone_number' in fields:
        obj = Customer.objects.filter(company=company, phone_number=phone).first()
        if obj: return obj
    if 'phone' in fields:
        return Customer.objects.filter(company=company, phone_number=phone).first()
    return None

def _lookup_owner(company, phone):
    """Tafuta Owner kwa phone_number (Owner hana 'phone')."""
    fields = _model_fields(Owner)
    if 'phone_number' in fields:
        obj = Owner.objects.filter(company=company, phone_number=phone).first()
        if obj: return obj
    if 'phone' in fields:
        return Owner.objects.filter(company=company, phone_number=phone).first()
    return None

def _safe_order_customers(qs):
    """Order customers bila kuvunja - tumia full_name kama ipo, vinginevyo -created_at."""
    fields = _model_fields(Customer)
    if 'full_name' in fields:
        return qs.order_by('full_name')
    if 'name' in fields:
        return qs.order_by('name')
    return qs.order_by('-created_at')

# ============================================
# SINGLE ITEM SALE - Create Page
# ============================================

@login_required
def sale_create_single(request):
    """Create a single item sale page"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    branches = Branch.objects.filter(company=company, is_active=True)
    # FIX: usi-order na 'name' moja kwa moja - tumia helper inayochagua field iliyopo
    customers = _safe_order_customers(
        Customer.objects.filter(company=company, is_active=True)
    )[:50]

    context = {
        'company': company,
        'branches': branches,
        'customers': customers,
        'is_viewing_company': is_viewing_company,
        'page_title': 'Create Single Sale',
        'page_subtitle': 'Sell an item by scanning IMEI/Serial',
    }
    return render(request, 'epa_shop/sale_create_single.html', context)

# ============================================
# PRODUCT SEARCH - Autocomplete (Filtered by Company & Branch)
# ============================================

@login_required
def sale_search_units(request):
    """Search for units by identifier (IMEI/Serial) OR product name/brand/code/model - Autocomplete"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        return JsonResponse({'error': 'No company assigned'}, status=400)

    query = request.GET.get('q', '').strip()

    if len(query) < 1:
        return JsonResponse({'results': []})

    is_admin = (
        is_viewing_company or
        request.user.is_company_admin or
        request.user.is_company_manager or
        request.user.is_super_admin or
        request.user.is_superuser or
        request.user.is_staff
    )

    # Tafuta kwa chochote: IMEI/Serial AU jina/brand/code/model
    q_filter = (
        models.Q(identifier__icontains=query)
        | models.Q(phone__name__icontains=query)
        | models.Q(phone__brand__icontains=query)
        | models.Q(phone__model__icontains=query)
        | models.Q(phone__product_code__icontains=query)
        | models.Q(electronic__name__icontains=query)
        | models.Q(electronic__brand__icontains=query)
        | models.Q(electronic__model_number__icontains=query)
        | models.Q(electronic__product_code__icontains=query)
    )

    # MUHIMU: branch iko kwenye Unit, sio kwenye Phone/Electronic
    # company iko kwenye Phone/Electronic
    if not is_admin and getattr(request.user, 'branch', None):
        units = Unit.objects.filter(
            q_filter, status='available', branch=request.user.branch
        ).select_related('phone', 'electronic', 'branch')[:20]
    else:
        units = Unit.objects.filter(
            q_filter, status='available'
        ).filter(
            models.Q(phone__company=company) | models.Q(electronic__company=company)
        ).select_related('phone', 'electronic', 'branch')[:20]

    results = []
    for unit in units:
        # branch kutoka kwenye Unit, sio product
        branch_name = unit.branch.name if getattr(unit, 'branch', None) else ''
        if unit.phone:
            product = unit.phone
            product_type = 'Phone'
            product_info = {
                'name': product.display_name,
                'brand': product.brand,
                'model': product.model,
                'product_code': product.product_code,
                'selling_price': float(product.selling_price or 0),
                'specs': f"{product.ram} RAM, {product.storage_capacity} Storage",
                'branch_name': branch_name,
            }
        elif unit.electronic:
            product = unit.electronic
            product_type = 'Electronic'
            product_info = {
                'name': product.display_name,
                'brand': product.brand,
                'model': product.model_number,
                'product_code': product.product_code,
                'selling_price': float(product.selling_price or 0),
                'specs': f"{product.ram} RAM, {product.storage} Storage",
                'branch_name': branch_name,
            }
        else:
            continue

        results.append({
            'unit_id': unit.id,
            'identifier': unit.identifier,
            'unit_type': unit.unit_type,
            'product_type': product_type,
            'product': product_info,
            'display': f"{unit.identifier} - {product_info['brand']} {product_info['name']}",
            'status': unit.status,
        })

    return JsonResponse({'results': results})


# ============================================
# SINGLE ITEM SALE - Process
# ============================================

@login_required
def sale_process_single(request):
    """Process a single item sale."""
    company, is_viewing_company = get_active_company(request)

    if not company:
        return JsonResponse({'error': 'No company assigned'}, status=400)

    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    unit_id = (request.POST.get('unit_id') or '').strip()
    customer_name = (request.POST.get('customer_name') or '').strip()
    customer_phone = (request.POST.get('customer_phone') or '').strip()
    customer_id_number = (request.POST.get('customer_id_number') or '').strip()
    customer_email = (request.POST.get('customer_email') or '').strip()
    next_of_keen_name = (request.POST.get('next_of_keen_name') or '').strip()
    next_of_keen_phone = (request.POST.get('next_of_keen_phone') or '').strip()
    sale_price_raw = request.POST.get('sale_price', '0')
    sale_type = (request.POST.get('sale_type') or 'cash').strip()
    branch_id = (request.POST.get('branch_id') or '').strip()
    payment_reference = (request.POST.get('payment_reference') or '').strip() or None

    if not unit_id:
        return JsonResponse({'error': 'Please scan or enter a unit identifier'}, status=400)
    if not customer_name:
        return JsonResponse({'error': 'Customer name is required'}, status=400)
    if not customer_phone:
        return JsonResponse({'error': 'Customer phone number is required'}, status=400)
    if not customer_id_number:
        return JsonResponse({'error': 'Customer ID number is required'}, status=400)
    if not sale_type:
        return JsonResponse({'error': 'Please select a sale type'}, status=400)

    try:
        sale_price = Decimal(str(sale_price_raw))
        if sale_price <= 0:
            return JsonResponse({'error': 'Sale price must be greater than 0'}, status=400)
    except (ValueError, TypeError, ArithmeticError):
        return JsonResponse({'error': 'Invalid sale price'}, status=400)

    try:
        with transaction.atomic():
            unit = Unit.objects.filter(id=unit_id).select_related(
                'phone', 'electronic', 'branch',
            ).first()
            if not unit:
                raise SaleError(f'Unit "{unit_id}" not found.', status=404)
            if unit.status != 'available':
                raise SaleError(f'Unit "{unit.identifier}" is not available.')

            if unit.phone:
                product = unit.phone
            elif unit.electronic:
                product = unit.electronic
            else:
                raise SaleError('Invalid product attached to this unit.')

            if product.company_id != company.id:
                raise SaleError('Product does not belong to this company.', status=403)

            branch = None
            if branch_id:
                branch = Branch.objects.filter(id=branch_id, company=company).first()
                if not branch:
                    raise SaleError('Branch not found.', status=404)
            if not branch:
                branch = unit.branch
            if not branch:
                raise SaleError('No branch assigned to this product.')

            tax_amount, net_amount = calculate_tax(company, sale_price)

            # --- Create or reuse customer (field-safe) ---
            customer = _lookup_customer(company, customer_phone)
            if not customer:
                c_kwargs = _customer_kwargs(
                    customer_name, customer_phone, customer_email,
                    customer_id_number, next_of_keen_name, next_of_keen_phone,
                )
                c_kwargs['company'] = company
                if 'branch' in _model_fields(Customer):
                    c_kwargs['branch'] = branch
                customer = Customer.objects.create(**c_kwargs)
            else:
                # Merge - tumia field iliyopo tu
                c_fields = _model_fields(Customer)
                name_f = _pick_field(Customer, ['full_name', 'name'])
                if name_f and customer_name and getattr(customer, name_f) != customer_name:
                    setattr(customer, name_f, customer_name)
                if 'email' in c_fields and customer_email and not customer.email:
                    customer.email = customer_email
                id_f = _pick_field(Customer, ['national_id', 'id_number'])
                if id_f and customer_id_number and getattr(customer, id_f) != customer_id_number:
                    setattr(customer, id_f, customer_id_number)
                nok_n = _pick_field(Customer, ['next_of_kin_name', 'next_of_keen_name'])
                if nok_n and next_of_keen_name and getattr(customer, nok_n) != next_of_keen_name:
                    setattr(customer, nok_n, next_of_keen_name)
                nok_p = _pick_field(Customer, ['next_of_kin_phone', 'next_of_keen_phone'])
                if nok_p and next_of_keen_phone and getattr(customer, nok_p) != next_of_keen_phone:
                    setattr(customer, nok_p, next_of_keen_phone)
                customer.save()

            # --- Create or reuse owner (field-safe - Owner hana 'name'/'phone') ---
            owner = _lookup_owner(company, customer_phone)
            if not owner:
                o_kwargs = _owner_kwargs(
                    customer_name, customer_phone, customer_email,
                    customer_id_number, next_of_keen_name, next_of_keen_phone,
                )
                o_kwargs['company'] = company
                if 'branch' in _model_fields(Owner):
                    o_kwargs['branch'] = branch
                # Owner anaweza kuhitaji 'user' - kama ni required, usiweke (itakuwa null)
                owner = Owner.objects.create(**o_kwargs)
            else:
                o_fields = _model_fields(Owner)
                name_f = _pick_field(Owner, ['full_name', 'name'])
                if name_f and customer_name and getattr(owner, name_f) != customer_name:
                    setattr(owner, name_f, customer_name)
                if 'email' in o_fields and customer_email and not owner.email:
                    owner.email = customer_email
                id_f = _pick_field(Owner, ['national_id', 'id_number'])
                if id_f and customer_id_number and not getattr(owner, id_f):
                    setattr(owner, id_f, customer_id_number)
                owner.save()

            paid_methods = {'cash', 'm-pesa', 'mpesa', 'bank_transfer', 'card'}
            payment_status = 'paid' if sale_type in paid_methods else 'pending'

            sale = Sale.objects.create(
                company=company,
                branch=branch,
                customer=customer,
                customer_name=customer_name,
                customer_phone=customer_phone,
                customer_email=customer_email,
                total_amount=sale_price,
                discount=Decimal('0'),
                tax=tax_amount,
                net_amount=net_amount,
                payment_status=payment_status,
                payment_method=sale_type,
                sold_by=request.user,
                sale_date=timezone.now(),
            )

            if sale_type in ('m-pesa', 'mpesa') and payment_reference:
                MpesaTransaction.objects.filter(
                    company=company, mpesa_code__iexact=payment_reference,
                ).update(sale=sale)

            unit_cost, line_cogs = _snapshot_cogs(product, sale_price, 1)

            content_type = ContentType.objects.get_for_model(product)
            SaleItem.objects.create(
                sale=sale,
                content_type=content_type,
                object_id=product.id,
                item=product,
                item_name=product.display_name,
                item_sku=product.product_code,
                quantity=1,
                unit_price=sale_price,
                total_price=sale_price,
                unit=unit,
                unit_cost=unit_cost,
                cogs_amount=line_cogs,
            )

            sale.cogs_amount = line_cogs
            sale.save(update_fields=['cogs_amount'])

            unit.status = 'sold'
            unit.owner = owner
            unit.owner_name = customer_name
            unit.owner_phone = customer_phone
            unit.sold_date = timezone.now()
            unit.save()

            # Stock - tumia field iliyopo (quantity_in_stock vs total_quantity_in_stock)
            stock_field = 'quantity_in_stock' if 'quantity_in_stock' in _model_fields(product.__class__) else 'total_quantity_in_stock'
            previous_quantity = getattr(product, stock_field, 0) or 0
            if previous_quantity > 0:
                setattr(product, stock_field, previous_quantity - 1)
                product.save()

            # Customer stats - tu kama fields zipo
            if payment_status == 'paid':
                c_fields = _model_fields(Customer)
                updated = []
                if 'total_purchases' in c_fields:
                    customer.total_purchases = (customer.total_purchases or 0) + net_amount
                    updated.append('total_purchases')
                if 'visit_count' in c_fields:
                    customer.visit_count = (customer.visit_count or 0) + 1
                    updated.append('visit_count')
                if 'last_visit' in c_fields:
                    customer.last_visit = timezone.now()
                    updated.append('last_visit')
                if updated:
                    customer.save(update_fields=updated)
                # Owner hana hizo stats - usijaribu ku-update

            record_stock_movement(
                product=product,
                movement_type='sale',
                quantity=-1,
                previous_quantity=previous_quantity,
                new_quantity=getattr(product, stock_field, 0) or 0,
                branch=branch,
                unit=unit,
                reference_id=f"SALE-{sale.id}",
                reference_model='Sale',
                notes=f"Sale #{sale.id} ({payment_status}) - {customer_name} ({customer_phone})",
                performed_by=request.user,
            )

            return JsonResponse({
                'success': True,
                'sale_id': sale.id,
                'payment_status': payment_status,
                'message': (
                    f'Sale completed successfully! Receipt #{sale.company_sale_id}'
                    if payment_status == 'paid'
                    else f'Sale saved as PENDING. Ref #{sale.company_sale_id}'
                ),
                'redirect_url': f'/epa_shop/sale/receipt/{sale.id}/',
            })

    except SaleError as e:
        return JsonResponse({'error': e.message}, status=e.status)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'error': str(e)}, status=500)







# ============================================
# SALE RECEIPT
# ============================================
@login_required
@xframe_options_sameorigin
def sale_receipt(request, pk):
    """Generate and return sale receipt HTML page"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    try:
        if isinstance(pk, str) and not pk.isdigit():
            sale = get_object_or_404(Sale, company_sale_id=pk, company=company)
        else:
            sale = get_object_or_404(Sale, pk=int(pk), company=company)
    except (ValueError, TypeError):
        sale = get_object_or_404(Sale, company_sale_id=str(pk), company=company)

    # Check branch access (skip in support mode)
    if not is_viewing_company and not is_admin_or_manager(request.user):
        user_branch = get_user_branch(request.user)
        if user_branch and sale.branch and sale.branch.id != user_branch.id:
            messages.error(request, 'You do not have permission to view receipts from other branches.')
            return redirect('/epa_shop/sales/')

    items = sale.items.all()

    # Load receipt settings (merged with defaults) so the template
    # can honour every toggle from the Receipt Settings page.
    from apps.companies.settings_views import get_company_settings
    company_settings = get_company_settings(company)
    receipt_settings = company_settings.get('receipt', {})

    context = {
        'company': company,
        'sale': sale,
        'items': items,
        'is_viewing_company': is_viewing_company,
        'receipt_settings': receipt_settings,
        'page_title': f'Receipt #{sale.company_sale_id}',
        'page_subtitle': 'Sale receipt',
        'is_embed': request.GET.get('embed') == '1',
        'is_receipt': True,
    }
    return render(request, 'epa_shop/sale_receipt.html', context)


# ============================================
# SALE RECEIPT BY ID
# ============================================

@login_required
@xframe_options_sameorigin
def sale_receipt_by_id(request, company_sale_id):
    """Generate and return sale receipt data using company_sale_id"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    sale = get_object_or_404(Sale, company_sale_id=company_sale_id, company=company)

    # Check branch access (skip in support mode)
    if not is_viewing_company and not is_admin_or_manager(request.user):
        user_branch = get_user_branch(request.user)
        if user_branch and sale.branch and sale.branch.id != user_branch.id:
            messages.error(request, 'You do not have permission to view receipts from other branches.')
            return redirect('/epa_shop/sales/')

    items = sale.items.all()

    # Load receipt settings (merged with defaults)
    from apps.companies.settings_views import get_company_settings
    company_settings = get_company_settings(company)
    receipt_settings = company_settings.get('receipt', {})

    context = {
        'company': company,
        'sale': sale,
        'items': items,
        'is_viewing_company': is_viewing_company,
        'receipt_settings': receipt_settings,
        'page_title': f'Receipt #{sale.company_sale_id}',
        'page_subtitle': 'Sale receipt',
        'is_embed': request.GET.get('embed') == '1',
        'is_receipt': True,
    }
    return render(request, 'epa_shop/sale_receipt.html', context)









# ============================================
# GET BRANCHES FOR POS
# ============================================

@login_required
def get_branches(request):
    """Get branches for POS dropdown"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        return JsonResponse({'error': 'No company assigned'}, status=400)

    branches = Branch.objects.filter(company=company, is_active=True)
    data = []
    for branch in branches:
        data.append({
            'id': branch.id,
            'name': branch.name,
            'code': branch.code,
            'city': branch.city,
            'country': branch.country,
            'currency': branch.currency_symbol or 'KSh'
        })

    return JsonResponse({'branches': data})


# ============================================
# SALE HISTORY
# ============================================

@login_required
def sale_history(request):
    """View sale history"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    sales = Sale.objects.filter(company=company).order_by('-sale_date')

    context = {
        'sales': sales,
        'total_count': sales.count(),
        'total_revenue': sales.aggregate(total=models.Sum('net_amount'))['total'] or 0,
        'page_title': 'Sales History',
        'page_subtitle': 'All completed sales',
    }
    return render(request, 'epa_shop/sale_history.html', context)


# ============================================
# SALE LIST
# ============================================

@login_required
def sale_list(request):
    """List all sales with pagination + branch filter + live stats"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    # ---------- Role flags ----------
    can_view_all = (
        is_viewing_company or
        request.user.is_super_admin or
        request.user.is_company_admin or
        request.user.is_superuser or
        request.user.is_staff
    )

    is_admin = (
        is_viewing_company or
        request.user.is_company_admin or
        request.user.is_company_manager or
        request.user.is_super_admin or
        request.user.is_superuser or
        request.user.is_staff
    )

    # ---------- Base queryset ----------
    sales_queryset = Sale.objects.filter(company=company)

    # Non-admins default to their own branch
    if not is_admin and request.user.branch:
        sales_queryset = sales_queryset.filter(branch=request.user.branch)

    # Non-privileged users see only TODAY
    if not can_view_all:
        today = timezone.localdate()
        sales_queryset = sales_queryset.filter(sale_date__date=today)

    # ---------- Branch filter (from querystring) ----------
    branch_id = request.GET.get('branch', '').strip()
    selected_branch = None
    if branch_id and branch_id.isdigit():
        selected_branch = Branch.objects.filter(id=int(branch_id), company=company).first()
        if selected_branch:
            sales_queryset = sales_queryset.filter(branch=selected_branch)

    # ---------- Date-range filter (optional) ----------
    date_from = request.GET.get('from', '').strip()
    date_to   = request.GET.get('to', '').strip()
    if date_from:
        sales_queryset = sales_queryset.filter(sale_date__date__gte=date_from)
    if date_to:
        sales_queryset = sales_queryset.filter(sale_date__date__lte=date_to)

    # ---------- Search ----------
    search_query = request.GET.get('search', '').strip()
    if search_query:
        sales_queryset = sales_queryset.filter(
            Q(customer_name__icontains=search_query) |
            Q(company_sale_id__icontains=search_query) |
            Q(payment_method__icontains=search_query) |
            Q(payment_status__icontains=search_query)
        )

    # ---------- Stats (computed on filtered queryset) ----------
    # IMPORTANT: use timezone.localdate() so "today" matches the
    # company's local calendar day — timezone.now().date() returns
    # the UTC date which is one day behind in EAT (UTC+3).
    today = timezone.localdate()
    week_start = today - timedelta(days=today.weekday())          # Monday
    month_start = today.replace(day=1)

    stats = {
        'total_revenue': sales_queryset.aggregate(s=Sum('net_amount'))['s'] or 0,
        'today_revenue': sales_queryset.filter(
            sale_date__date=today
        ).aggregate(s=Sum('net_amount'))['s'] or 0,
        'week_revenue': sales_queryset.filter(
            sale_date__date__gte=week_start
        ).aggregate(s=Sum('net_amount'))['s'] or 0,
        'month_revenue': sales_queryset.filter(
            sale_date__date__gte=month_start
        ).aggregate(s=Sum('net_amount'))['s'] or 0,
        'total_sales_count': sales_queryset.count(),
    }

    # ---------- Order & count ----------
    sales_queryset = sales_queryset.order_by('-sale_date')
    total_count = sales_queryset.count()

    # ---------- Pagination ----------
    per_page = request.GET.get('per_page', '10')
    if per_page == 'all':
        per_page = total_count or 10
    else:
        try:
            per_page = int(per_page)
        except ValueError:
            per_page = 10

    paginator = Paginator(sales_queryset, per_page)
    page = request.GET.get('page', 1)
    try:
        sales = paginator.page(page)
    except PageNotAnInteger:
        sales = paginator.page(1)
    except EmptyPage:
        sales = paginator.page(paginator.num_pages)

    # ---------- Branch dropdown options ----------
    branches = Branch.objects.filter(company=company, is_active=True).order_by('name')

    # ---------- Preserve query params for pagination links ----------
    qs = request.GET.copy()
    qs.pop('page', None)
    querystring = qs.urlencode()

    context = {
        'sales': sales,
        'page_obj': sales,
        'total_count': total_count,
        'per_page': per_page,
        'search_query': search_query,
        'is_admin_or_manager': is_admin,
        'is_viewing_company': is_viewing_company,
        'can_view_all_sales': can_view_all,
        'stats': stats,
        'branches': branches,
        'selected_branch': selected_branch,
        'branch_id': branch_id,
        'date_from': date_from,
        'date_to': date_to,
        'querystring': querystring,
        'page_title': 'Sales',
        'page_subtitle': 'Sales history',
    }
    return render(request, 'epa_shop/sales.html', context)


@login_required
def sale_lookup_by_barcode(request):
    """Look up a sale by its scannable barcode number."""
    company, is_viewing_company = get_active_company(request)

    if not company:
        return JsonResponse({'success': False, 'error': 'No active company.'}, status=400)

    code = (request.GET.get('q') or '').strip()
    if not code:
        return JsonResponse({'success': False, 'error': 'No code provided.'}, status=400)

    sale = Sale.objects.filter(
        company=company,
        barcode_number__iexact=code,
    ).select_related('branch', 'customer').first()

    if not sale:
        return JsonResponse({
            'success': False,
            'error': f'No sale found for barcode "{code}".',
        }, status=404)

    # Branch access check
    if not is_viewing_company and not is_admin_or_manager(request.user):
        user_branch = get_user_branch(request.user)
        if user_branch and sale.branch and sale.branch.id != user_branch.id:
            return JsonResponse({
                'success': False,
                'error': 'This sale belongs to a different branch.',
            }, status=403)

    return JsonResponse({
        'success': True,
        'sale': {
            'id': sale.id,
            'company_sale_id': sale.company_sale_id,
            'barcode_number': sale.barcode_number,
            'customer_name': sale.customer_name,
            'customer_phone': sale.customer_phone,
            'net_amount': float(sale.net_amount),
            'payment_method': sale.payment_method,
            'payment_status': sale.payment_status,
            'sale_date': sale.sale_date.isoformat(),
            'branch_name': sale.branch.name if sale.branch else '',
            'receipt_url': f'/epa_shop/sale/receipt/{sale.id}/',
        },
    })


# ============================================
# SALE EXCEL EXPORT
# ============================================

@login_required
def sale_export_excel(request):
    """Export the filtered sales list to an Excel (.xlsx) file with Profit."""
    company, is_viewing_company = get_active_company(request)

    if not company:
        messages.error(request, 'No company assigned.')
        return redirect('/dashboard/')

    # Apply the same branch/filter logic used in sale_list
    is_admin = (
        is_viewing_company or
        request.user.is_company_admin or
        request.user.is_company_manager or
        request.user.is_super_admin or
        request.user.is_superuser or
        request.user.is_staff
    )

    sales_queryset = Sale.objects.filter(company=company)
    if not is_admin and request.user.branch:
        sales_queryset = sales_queryset.filter(branch=request.user.branch)

    # Apply optional filters from the URL (branch, date range)
    branch_id = request.GET.get('branch', '').strip()
    if branch_id and branch_id.isdigit():
        sales_queryset = sales_queryset.filter(branch_id=int(branch_id))

    date_from = request.GET.get('from', '').strip()
    date_to   = request.GET.get('to', '').strip()
    if date_from:
        sales_queryset = sales_queryset.filter(sale_date__date__gte=date_from)
    if date_to:
        sales_queryset = sales_queryset.filter(sale_date__date__lte=date_to)

    # Prefetch items and their generic products to avoid N+1 queries
    sales_queryset = sales_queryset.select_related('branch', 'sold_by').prefetch_related('items').order_by('-sale_date')

    # Create an in-memory workbook
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sales"

    # Define Headers (Added Profit Amount)
    headers = [
        'Sale ID', 'Customer Name', 'Customer Phone', 'Items',
        'Total Amount', 'Tax', 'Net Amount', 'Profit Amount', 'Payment Method',
        'Payment Status', 'Sale Date', 'Sold By', 'Branch'
    ]
    ws.append(headers)

    # Style the header row
    header_font = Font(bold=True)
    header_fill = PatternFill(start_color="87CEEB", end_color="87CEEB", fill_type="solid")
    for cell in ws[1]:
        cell.font = header_font
        cell.fill = header_fill

    # Write data
    for sale in sales_queryset:
        sold_by_name = ""
        if sale.sold_by:
            sold_by_name = sale.sold_by.get_full_name() or sale.sold_by.username

        # ── Use the FROZEN per-sale COGS (price-change-proof) ──
        total_cost = sale.cogs_amount or Decimal('0.00')

        # Legacy safety: if frozen value is somehow zero, sum per-item snapshots
        if total_cost == 0:
            for item in sale.items.all():
                line_cogs = getattr(item, 'cogs_amount', None)
                if line_cogs is not None and line_cogs > 0:
                    total_cost += line_cogs
                else:
                    # Final fallback — never reads purchase_price
                    total_cost += (
                        item.unit_price * Decimal('0.7') * item.quantity
                    ).quantize(Decimal('0.01'))

        # Profit = Revenue - Cost (both frozen values)
        profit = float(sale.net_amount) - float(total_cost)

        ws.append([
            sale.company_sale_id,
            sale.customer_name,
            sale.customer_phone,
            sale.item_count,
            float(sale.total_amount),
            float(sale.tax),
            float(sale.net_amount),
            profit,
            sale.payment_method.title(),
            sale.payment_status.title(),
            sale.sale_date.strftime("%Y-%m-%d %H:%M"),
            sold_by_name,
            sale.branch.name if sale.branch else ''
        ])

    # Auto-adjust column widths
    for col in ws.columns:
        max_length = 0
        column = col[0].column_letter
        for cell in col:
            try:
                if len(str(cell.value)) > max_length:
                    max_length = len(str(cell.value))
            except:
                pass
        ws.column_dimensions[column].width = max_length + 2

    # Setup response headers
    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="Sales_Export_{timezone.now().strftime("%Y%m%d_%H%M")}.xlsx"'

    wb.save(response)
    return response


# ============================================
# SALE DETAIL
# ============================================

@login_required
def sale_detail(request, pk):
    """View sale details"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    sale = get_object_or_404(Sale, pk=pk, company=company)
    items = sale.items.all()

    context = {
        'sale': sale,
        'items': items,
        'page_title': f'Sale #{sale.id}',
        'page_subtitle': 'Sale details',
    }
    return render(request, 'epa_shop/sale_detail.html', context)


# ============================================
# GET UNIT BY IDENTIFIER (Quick Scan) - Filtered
# ============================================

@login_required
def sale_get_unit_by_identifier(request):
    """Get unit details by identifier (IMEI/Serial) - Quick lookup"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        return JsonResponse({'error': 'No company assigned'}, status=400)

    identifier = request.GET.get('identifier', '').strip()

    if not identifier:
        return JsonResponse({'error': 'Identifier is required'}, status=400)

    try:
        is_admin = (
            is_viewing_company or
            request.user.is_company_admin or
            request.user.is_company_manager or
            request.user.is_super_admin or
            request.user.is_superuser or
            request.user.is_staff
        )

        unit = Unit.objects.filter(
            identifier=identifier
        ).select_related(
            'phone', 'electronic', 'branch'
        ).first()

        if not unit:
            return JsonResponse({'error': f'Unit "{identifier}" not found'}, status=404)

        unit_company = None
        unit_branch = None

        if unit.phone:
            unit_company = unit.phone.company
            unit_branch = unit.branch  # <--- FIXED
        elif unit.electronic:
            unit_company = unit.electronic.company
            unit_branch = unit.branch  # <--- FIXED
        else:
            return JsonResponse({'error': 'Invalid product type'}, status=400)

        if not unit_company or unit_company.id != company.id:
            return JsonResponse({'error': 'Unit not found in your company'}, status=404)

        # Branch check (skip in support mode)
        if not is_admin:
            user_branch = request.user.branch
            if user_branch and unit_branch:
                if unit_branch.id != user_branch.id:
                    return JsonResponse({
                        'error': 'You do not have access to units from other branches'
                    }, status=403)

        if unit.status != 'available':
            return JsonResponse({
                'error': f'Unit "{identifier}" is already {unit.status}',
                'status': unit.status
            }, status=400)

        product = None
        product_type = None
        product_data = {}

        if unit.phone:
            product = unit.phone
            product_type = 'Phone'
            product_data = {
                'product_code': product.product_code,
                'name': product.display_name,
                'brand': product.brand,
                'model': product.model,
                'specs': f"{product.ram} RAM, {product.storage_capacity} Storage",
                'color': product.color,
                'selling_price': float(product.selling_price),
                'purchase_price': float(product.purchase_price),
                'branch_id': unit.branch_id if unit else None,
                'branch_name': unit.branch.name if getattr(unit, 'branch', None) else '',
                'stock': 1,  # It's a specific serialized unit being sold
                'image': product.image.url if product.image else None,
            }
        elif unit.electronic:
            product = unit.electronic
            product_type = 'Electronic'
            product_data = {
                'product_code': product.product_code,
                'name': product.display_name,
                'brand': product.brand,
                'model': product.model_number,
                'specs': f"{product.ram} RAM, {product.storage} Storage",
                'color': product.color,
                'selling_price': float(product.selling_price),
                'purchase_price': float(product.purchase_price),
                'branch_id': unit.branch_id if unit else None,
                'branch_name': unit.branch.name if getattr(unit, 'branch', None) else '',
                'stock': 1,  # It's a specific serialized unit being sold
                'image': product.image.url if product.image else None,
            }
        else:
            return JsonResponse({'error': 'Invalid product type'}, status=400)

        owner_history = None
        if unit.owner:
            owner_history = {
                'name': unit.owner.name,
                'phone': unit.owner.phone,
                'email': unit.owner.email,
                'total_purchases': float(unit.owner.total_purchases) if unit.owner.total_purchases else 0,
                'purchase_count': unit.owner.purchase_count,
            }

        return JsonResponse({
            'success': True,
            'unit': {
                'id': unit.id,
                'identifier': unit.identifier,
                'status': unit.status,
                'unit_type': unit.unit_type,
                'is_available': unit.status == 'available',
                'sold_date': unit.sold_date,
            },
            'product': product_data,
            'product_type': product_type,
            'owner_history': owner_history,
        })

    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'error': str(e)}, status=500)


# ============================================
# CREATE SALE FROM UNIT (Legacy)
# ============================================

@login_required
def sale_create(request):
    """Create a new sale from a unit (IMEI/Serial) - Legacy method"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    unit_id = request.GET.get('unit')
    product_code = request.GET.get('product')

    unit = None
    product = None
    product_type = None

    if unit_id:
        unit = get_object_or_404(Unit, id=unit_id)
        if unit.phone:
            product = unit.phone
            product_type = 'Phone'
        elif unit.electronic:
            product = unit.electronic
            product_type = 'Electronic'

    if not product and product_code:
        from .product_views import get_product_by_code
        product, product_type = get_product_by_code(company, product_code)

    if not product:
        messages.error(request, 'Product not found.')
        return redirect('/epa_shop/products/')

    branches = Branch.objects.filter(company=company, is_active=True)

    is_admin = (
        is_viewing_company or
        request.user.is_company_admin or
        request.user.is_company_manager or
        request.user.is_super_admin or
        request.user.is_superuser or
        request.user.is_staff
    )

    if not is_admin and request.user.branch:
        branches = branches.filter(id=request.user.branch.id)

    if request.method == 'POST':
        try:
            branch_id = request.POST.get('branch_id')
            customer_name = request.POST.get('customer_name', 'Walk-in Customer').strip()
            customer_phone = request.POST.get('customer_phone', '').strip()
            customer_email = request.POST.get('customer_email', '').strip()
            payment_method = request.POST.get('payment_method', 'cash')
            selling_price = float(request.POST.get('selling_price', 0))
            unit_id = request.POST.get('unit_id')

            if not branch_id:
                messages.error(request, 'Please select a branch.')
                return render(request, 'epa_shop/sale_form.html', {
                    'product': product,
                    'product_type': product_type,
                    'unit': unit,
                    'branches': branches,
                    'page_title': 'Create Sale',
                    'page_subtitle': 'Sell a unit',
                    'default_price': product.selling_price if product else 0,
                })

            if selling_price <= 0:
                messages.error(request, 'Please enter a valid selling price.')
                return render(request, 'epa_shop/sale_form.html', {
                    'product': product,
                    'product_type': product_type,
                    'unit': unit,
                    'branches': branches,
                    'page_title': 'Create Sale',
                    'page_subtitle': 'Sell a unit',
                    'default_price': product.selling_price if product else 0,
                })

            branch = get_object_or_404(Branch, id=branch_id, company=company)

            if unit_id:
                unit_to_sell = get_object_or_404(Unit, id=unit_id)
            elif unit:
                unit_to_sell = unit
            else:
                messages.error(request, 'No unit selected for sale.')
                return render(request, 'epa_shop/sale_form.html', {
                    'product': product,
                    'product_type': product_type,
                    'unit': unit,
                    'branches': branches,
                    'page_title': 'Create Sale',
                    'page_subtitle': 'Sell a unit',
                    'default_price': product.selling_price if product else 0,
                })

            customer = None
            if customer_phone:
                customer = Customer.objects.filter(phone_number=customer_phone, company=company).first()
                if not customer:
                    customer = Customer.objects.create(
                        company=company,
                        full_name=customer_name,
                        phone_number=customer_phone,
                        email=customer_email,
                        is_active=True
                    )

            with transaction.atomic():
                sale = Sale.objects.create(
                    company=company,
                    branch=branch,
                    customer=customer,
                    customer_name=customer_name,
                    customer_phone=customer_phone,
                    customer_email=customer_email,
                    total_amount=selling_price,
                    discount=0,
                    tax=0,
                    net_amount=selling_price,
                    payment_status='paid',
                    payment_method=payment_method,
                    sold_by=request.user,
                    sale_date=timezone.now()
                )

                unit_to_sell.status = 'sold'
                unit_to_sell.sold_date = timezone.now()
                unit_to_sell.owner_name = customer_name
                unit_to_sell.owner_phone = customer_phone
                unit_to_sell.save()

                previous_quantity = product.quantity_in_stock
                product.quantity_in_stock -= 1
                product.save()

                record_stock_movement(
                    product=product,
                    movement_type='sale',
                    quantity=-1,
                    previous_quantity=previous_quantity,
                    new_quantity=product.quantity_in_stock,
                    branch=branch,
                    unit=unit_to_sell,
                    notes=f"Sale - {customer_name}",
                    performed_by=request.user
                )

                # ── Snapshot historical COGS ──
                unit_cost, line_cogs = _snapshot_cogs(product, selling_price, 1)

                content_type = ContentType.objects.get_for_model(product)
                SaleItem.objects.create(
                    sale=sale,
                    content_type=content_type,
                    object_id=product.id,
                    item=product,
                    item_name=product.display_name,
                    item_sku=product.product_code,
                    quantity=1,
                    unit_price=Decimal(str(selling_price)),
                    total_price=Decimal(str(selling_price)),
                    unit=unit_to_sell,
                    unit_cost=unit_cost,        # ← NEW
                    cogs_amount=line_cogs,      # ← NEW
                )

                # ── Freeze the sale's COGS total ──
                sale.cogs_amount = line_cogs
                sale.save(update_fields=['cogs_amount'])

                if customer:
#                     customer.total_purchases += selling_price
#                     customer.visit_count += 1
#                     customer.last_visit = timezone.now()
                    customer.save()

                messages.success(request, f'Sale completed successfully! Receipt #{sale.company_sale_id}')
                return redirect(f'/epa_shop/sale/receipt/{sale.id}/')

        except Exception as e:
            messages.error(request, f'Error processing sale: {str(e)}')

    context = {
        'product': product,
        'product_type': product_type,
        'unit': unit,
        'branches': branches,
        'page_title': 'Create Sale',
        'page_subtitle': 'Sell a unit',
        'default_price': product.selling_price if product else 0,
    }
    return render(request, 'epa_shop/sale_form.html', context)


# ============================================
# SALE EDIT - Update Sale Details
# ============================================

@login_required
def sale_edit(request, pk):
    """Edit sale details (Admin & Manager only)"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    is_authorized = (
        is_viewing_company or
        request.user.is_company_admin or
        request.user.is_company_manager or
        request.user.is_super_admin or
        request.user.is_superuser or
        request.user.is_staff
    )

    if not is_authorized:
        messages.error(request, 'You do not have permission to edit sales.')
        return redirect('/epa_shop/sales/')

    sale = get_object_or_404(Sale, pk=pk, company=company)

    branches = Branch.objects.filter(company=company, is_active=True)

    if not is_authorized and request.user.branch:
        branches = branches.filter(id=request.user.branch.id)

    sale_items = sale.items.all()

    if request.method == 'POST':
        try:
            branch_id = request.POST.get('branch_id')
            customer_name = request.POST.get('customer_name', '').strip()
            customer_phone = request.POST.get('customer_phone', '').strip()
            customer_email = request.POST.get('customer_email', '').strip()
            payment_method = request.POST.get('payment_method', 'cash')
            payment_status = request.POST.get('payment_status', 'pending')
            selling_price = request.POST.get('selling_price', 0)

            if not branch_id:
                messages.error(request, 'Please select a branch.')
                return render(request, 'epa_shop/sale_form.html', {
                    'sale': sale,
                    'sale_items': sale_items,
                    'branches': branches,
                    'page_title': f'Edit Sale #{sale.company_sale_id}',
                    'page_subtitle': 'Update sale details',
                })

            try:
                selling_price = float(selling_price)
                if selling_price <= 0:
                    messages.error(request, 'Please enter a valid selling price.')
                    return render(request, 'epa_shop/sale_form.html', {
                        'sale': sale,
                        'sale_items': sale_items,
                        'branches': branches,
                        'page_title': f'Edit Sale #{sale.company_sale_id}',
                        'page_subtitle': 'Update sale details',
                    })
            except ValueError:
                messages.error(request, 'Invalid selling price.')
                return render(request, 'epa_shop/sale_form.html', {
                    'sale': sale,
                    'sale_items': sale_items,
                    'branches': branches,
                    'page_title': f'Edit Sale #{sale.company_sale_id}',
                    'page_subtitle': 'Update sale details',
                })

            if not customer_name:
                messages.error(request, 'Customer name is required.')
                return render(request, 'epa_shop/sale_form.html', {
                    'sale': sale,
                    'sale_items': sale_items,
                    'branches': branches,
                    'page_title': f'Edit Sale #{sale.company_sale_id}',
                    'page_subtitle': 'Update sale details',
                })

            branch = get_object_or_404(Branch, id=branch_id, company=company)

            sale.branch = branch
            sale.customer_name = customer_name
            sale.customer_phone = customer_phone
            sale.customer_email = customer_email
            sale.payment_method = payment_method
            sale.payment_status = payment_status
            sale.total_amount = Decimal(str(selling_price))
            sale.net_amount = Decimal(str(selling_price))
            sale.save()

            for item in sale_items:
                item.unit_price = Decimal(str(selling_price))
                item.total_price = Decimal(str(selling_price))
                item.save()

            if sale.customer:
                sale.customer.name = customer_name
                sale.customer.phone = customer_phone
                if customer_email:
                    sale.customer.email = customer_email
                sale.customer.save()

            messages.success(request, f'Sale #{sale.company_sale_id} updated successfully!')
            return redirect(f'/epa_shop/sale/receipt/{sale.id}/')

        except Exception as e:
            messages.error(request, f'Error updating sale: {str(e)}')
            import traceback
            print(traceback.format_exc())

    default_price = sale.net_amount

    context = {
        'sale': sale,
        'sale_items': sale_items,
        'branches': branches,
        'default_price': default_price,
        'page_title': f'Edit Sale #{sale.company_sale_id}',
        'page_subtitle': 'Update sale details',
    }
    return render(request, 'epa_shop/sale_form.html', context)


# ============================================
# SALE COMPLETE - Mark Sale as Completed
# ============================================


@login_required
def sale_complete(request, sale_id=None, company_sale_id=None):
    """Mark a sale as completed — with payment method and amount tendered."""

    # --------------------------------------------------
    # Resolve identifier from either URL pattern
    # --------------------------------------------------
    sale_identifier = (
        sale_id if sale_id is not None else company_sale_id
    )

    if sale_identifier is None:
        raise Http404("No sale ID was supplied.")

    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'error': 'No company assigned'}, status=400)

        messages.error(request, 'No company assigned.')
        return redirect('epa_shop:web-dashboard')

    # --------------------------------------------------
    # Find sale by database ID or company sale reference
    # --------------------------------------------------
    sale = None

    if str(sale_identifier).isdigit():
        sale = Sale.objects.filter(
            id=int(sale_identifier),
            company=company
        ).first()

    if not sale:
        sale = Sale.objects.filter(
            company_sale_id=str(sale_identifier),
            company=company
        ).first()

    if not sale:
        raise Http404(f'Sale "{sale_identifier}" not found.')

    # --------------------------------------------------
    # Authorization
    # --------------------------------------------------
    is_authorized = (
        is_viewing_company
        or request.user.is_company_admin
        or request.user.is_company_manager
        or request.user.is_super_admin
        or request.user.is_superuser
        or request.user.is_staff
        or request.user.role in ('company_cashier', 'stock_controller') 
    )

    if not is_authorized:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({
                'error': 'Unauthorized. Only Company Admins and Managers can complete sales.'
            }, status=403)

        messages.error(request, 'You do not have permission to complete sales.')
        return redirect('/epa_shop/sales/')

    # --------------------------------------------------
    # Verification page helper
    # --------------------------------------------------
    def verification_page():
        return render(request, 'epa_shop/sale_verify.html', {
            'sale': sale,
            'page_title': 'Verify Sale',
            'page_subtitle': f'Verify and complete sale #{sale.company_sale_id}',
        })

    # --------------------------------------------------
    # Process payment
    # --------------------------------------------------
    if request.method == 'POST':
        try:
            payment_method = (
                request.POST.get('payment_method') or ''
            ).strip().lower()

            amount_tendered_raw = (
                request.POST.get('amount_tendered') or ''
            ).strip()

            payment_reference = (
                request.POST.get('payment_reference') or ''
            ).strip() or None

            allowed_methods = {
                'cash',
                'mpesa',
                'card',
                'bank_transfer'
            }

            if payment_method not in allowed_methods:
                messages.error(request, 'Please choose a valid payment method.')
                return verification_page()

            # Validate amount tendered
            try:
                amount_tendered = Decimal(amount_tendered_raw)

                if not amount_tendered.is_finite():
                    raise InvalidOperation

            except (InvalidOperation, ValueError, TypeError):
                messages.error(request, 'Invalid amount tendered.')
                return verification_page()

            total_due = Decimal(str(sale.net_amount))

            if amount_tendered <= 0:
                messages.error(
                    request,
                    'Amount tendered must be greater than zero.'
                )
                return verification_page()

            # Cash may exceed total due
            if payment_method == 'cash':
                if amount_tendered < total_due:
                    messages.error(
                        request,
                        f'Amount tendered (KSh {amount_tendered}) is less than '
                        f'total due (KSh {total_due}).'
                    )
                    return verification_page()

            # Other payment methods must equal total due
            else:
                if amount_tendered != total_due:
                    messages.error(
                        request,
                        f'For {payment_method.replace("_", " ").title()}, '
                        f'the amount must equal the total due (KSh {total_due}).'
                    )
                    return verification_page()

            # --------------------------------------------------
            # Complete sale inside database transaction
            # --------------------------------------------------
            with transaction.atomic():

                locked_sale = Sale.objects.select_for_update().get(
                    id=sale.id,
                    company=company
                )

                # Prevent processing the same sale twice
                if locked_sale.payment_status == 'paid':
                    already_paid = True
                else:
                    already_paid = False

                    locked_sale.payment_status = 'paid'
                    locked_sale.payment_method = payment_method

                    # Save payment reference if the model supports it
                    if hasattr(locked_sale, 'payment_reference'):
                        locked_sale.payment_reference = payment_reference

                    locked_sale.save()

                    # Update customer purchase statistics
                    if locked_sale.customer:
                        customer = locked_sale.customer

#                         customer.total_purchases = (
#                             (customer.total_purchases or Decimal('0.00'))
#                             + locked_sale.net_amount
#                         )

#                         customer.visit_count = (
#                             (customer.visit_count or 0) + 1
#                         )

#                         customer.last_visit = timezone.now()
                        customer.save()

                    # Update unit owner purchase statistics
                    for item in locked_sale.items.all():

                        if item.unit and item.unit.owner:
                            owner = item.unit.owner

                            owner.total_purchases = (
                                (owner.total_purchases or Decimal('0.00'))
                                + item.total_price
                            )

                            owner.purchase_count = (
                                (owner.purchase_count or 0) + 1
                            )

                            owner.last_purchase_date = timezone.now()
                            owner.save()

            # --------------------------------------------------
            # Already completed
            # --------------------------------------------------
            receipt_url = f'/epa_shop/sale/receipt/{sale.id}/'

            if already_paid:
                message = f'Sale #{sale.company_sale_id} has already been completed.'

                if (
                    request.headers.get('x-requested-with') == 'XMLHttpRequest'
                    or request.content_type == 'application/json'
                ):
                    return JsonResponse({
                        'success': True,
                        'message': message,
                        'sale_id': sale.id,
                        'redirect_url': receipt_url,
                    })

                messages.warning(request, message)
                return redirect(receipt_url)

            # --------------------------------------------------
            # Success response
            # --------------------------------------------------
            success_message = (
                f'Sale #{sale.company_sale_id} marked as completed '
                f'({payment_method.replace("_", " ").title()}).'
            )

            if (
                request.headers.get('x-requested-with') == 'XMLHttpRequest'
                or request.content_type == 'application/json'
            ):
                return JsonResponse({
                    'success': True,
                    'message': success_message,
                    'sale_id': sale.id,
                    'redirect_url': receipt_url,
                })

            messages.success(request, success_message)
            return redirect(receipt_url)

        except Exception as e:
            import traceback
            traceback.print_exc()

            if (
                request.headers.get('x-requested-with') == 'XMLHttpRequest'
                or request.content_type == 'application/json'
            ):
                return JsonResponse({'error': str(e)}, status=500)

            messages.error(request, f'Error completing sale: {str(e)}')
            return redirect('/epa_shop/sales/')

    # --------------------------------------------------
    # GET: Display verification page
    # --------------------------------------------------
    return verification_page()


@login_required
def pos_pending_payments(request):
    """List pending sales for the POS Pending Payments tab."""
    company, _ = get_active_company(request)
    if not company:
        return JsonResponse({'pending': []})

    qs = Sale.objects.filter(
        company=company,
        payment_status='pending',
    ).select_related('branch').order_by('-sale_date')

    # Cashiers see only their own branch
    if request.user.role == 'company_cashier' and request.user.branch:
        qs = qs.filter(branch=request.user.branch)

    # Slice LAST, after all filters
    qs = qs[:50]

    return JsonResponse({'pending': [{
        'id': s.id,
        'company_sale_id': s.company_sale_id,
        'customer_name': s.customer_name,
        'customer_phone': s.customer_phone,
        'net_amount': float(s.net_amount),
        'sale_date': s.sale_date.isoformat(),
        'receipt_url': f'/epa_shop/sale/receipt/{s.id}/',
    } for s in qs]})


# ============================================
# PENDING SALES LIST
# ============================================

@login_required
def sale_pending_list(request):
    """List all pending sales"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    is_admin = (
        is_viewing_company or
        request.user.is_company_admin or
        request.user.is_company_manager or
        request.user.is_super_admin or
        request.user.is_superuser or
        request.user.is_staff
    )

    pending_sales = Sale.objects.filter(
        company=company,
        payment_status='pending'
    ).select_related('customer', 'sold_by', 'branch').prefetch_related('items', 'items__unit')

    if not is_admin and request.user.branch:
        pending_sales = pending_sales.filter(branch=request.user.branch)

    pending_sales = pending_sales.order_by('-sale_date')

    all_sales = Sale.objects.filter(company=company)
    total_sales = all_sales.count()
    total_pending = pending_sales.count()
    total_completed = all_sales.filter(payment_status='paid').count()

    context = {
        'sales': pending_sales,
        'total_pending': total_pending,
        'total_sales': total_sales,
        'total_completed': total_completed,
        'is_authorized': is_admin,
        'is_viewing_company': is_viewing_company,
        'page_title': 'Pending Sales',
        'page_subtitle': 'Sales awaiting completion verification',
    }
    return render(request, 'epa_shop/sales_pending.html', context)

# ============================================
# SALE DELETE - Pending Sale (admin only)
# ============================================

@login_required
@require_POST
def sale_delete_pending(request, pk):
    """Delete a PENDING sale (Company Admin / Super Admin only)."""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    is_authorized = (
        is_viewing_company or
        request.user.is_company_admin or
        request.user.is_super_admin or
        request.user.is_superuser or
        request.user.is_staff
    )
    # NOTE: intentionally excludes 'company_manager'

    if not is_authorized:
        messages.error(request, 'Only admins can delete pending sales.')
        return redirect('/epa_shop/sales/pending/')

    sale = get_object_or_404(Sale, pk=pk, company=company)

    if sale.payment_status != 'pending':
        messages.error(request, 'Only pending sales can be deleted here.')
        return redirect('/epa_shop/sales/pending/')

    sale_label = sale.company_sale_id or sale.id

    try:
        with transaction.atomic():
            # Release any units tied to this sale back to available
            for item in sale.items.select_related('unit').all():
                if item.unit:
                    unit = item.unit
                    unit.status = 'available'
                    unit.owner = None
                    unit.owner_name = ''
                    unit.owner_phone = ''
                    unit.sold_date = None
                    unit.save()

            # Delete children first (in case FK isn't cascade)
            sale.items.all().delete()
            sale.delete()

        messages.success(request, f'Pending sale #{sale_label} deleted.')
    except Exception as e:
        import traceback
        traceback.print_exc()
        messages.error(request, f'Error deleting sale: {e}')

    return redirect('/epa_shop/sales/pending/')




# ============================================
# SALE COMPLETE JSON
# ============================================
@login_required
@require_POST
def sale_complete_json(request, sale_id):
    """JSON version of sale_complete for POS pending-sales flow."""
    company, is_viewing_company = get_active_company(request)
    if not company:
        return JsonResponse({'success': False, 'error': 'No company assigned'}, status=400)

    sale = Sale.objects.filter(id=sale_id, company=company).first()
    if not sale:
        return JsonResponse({'success': False, 'error': 'Sale not found.'}, status=404)

    if sale.payment_status != 'pending':
        return JsonResponse({
            'success': False,
            'error': f'Sale is already {sale.payment_status}.',
        }, status=400)

    is_authorized = (
        is_viewing_company or
        request.user.is_company_admin or
        request.user.is_company_manager or
        request.user.is_super_admin or
        request.user.is_superuser or
        request.user.is_staff
    )
    if not is_authorized and request.user.role == 'company_cashier':
        if sale.branch_id == getattr(request.user.branch, 'id', None):
            is_authorized = True

    if not is_authorized:
        return JsonResponse({'success': False, 'error': 'Not authorized.'}, status=403)

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)

    method = (payload.get('payment_method') or '').strip().lower()
    amount_raw = payload.get('amount_tendered')

    allowed_methods = {'cash', 'mpesa', 'card', 'bank_transfer'}
    if method not in allowed_methods:
        return JsonResponse({'success': False, 'error': 'Invalid payment method.'}, status=400)

    try:
        amount_tendered = Decimal(str(amount_raw))
    except (ValueError, TypeError, ArithmeticError):
        return JsonResponse({'success': False, 'error': 'Invalid amount.'}, status=400)

    total_due = Decimal(str(sale.net_amount))

    if method == 'cash':
        if amount_tendered < total_due:
            return JsonResponse({
                'success': False,
                'error': f'Tendered KSh {amount_tendered} < total KSh {total_due}.',
            }, status=400)
    else:
        if amount_tendered != total_due:
            return JsonResponse({
                'success': False,
                'error': f'For {method}, amount must equal {total_due}.',
            }, status=400)

    with transaction.atomic():
        sale.payment_status = 'paid'
        sale.payment_method = method
        sale.save(update_fields=['payment_status', 'payment_method'])

        if sale.customer:
#             sale.customer.total_purchases += sale.net_amount
#             sale.customer.visit_count += 1
#             sale.customer.last_visit = timezone.now()
            sale.customer.save()

        for item in sale.items.all():
            if item.unit and item.unit.owner:
                owner = item.unit.owner
                owner.total_purchases += item.total_price
                owner.purchase_count += 1
                owner.last_purchase_date = timezone.now()
                owner.save()

    return JsonResponse({
        'success': True,
        'message': f'Sale #{sale.company_sale_id} completed.',
        'sale_id': sale.id,
        'redirect_url': f'/epa_shop/sale/receipt/{sale.id}/',
    })


# ============================================
# SALE DELETE - Delete a Refunded Sale
# ============================================

@login_required
def sale_delete(request, pk):
    """Delete a refunded sale (Admin & Manager only)"""
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    is_authorized = (
        is_viewing_company or
        request.user.is_company_admin or
        request.user.is_company_manager or
        request.user.is_super_admin or
        request.user.is_superuser or
        request.user.is_staff
    )

    if not is_authorized:
        messages.error(request, 'You do not have permission to delete sales.')
        return redirect('/epa_shop/sales/')

    sale = get_object_or_404(Sale, pk=pk, company=company)

    if sale.payment_status != 'refunded':
        messages.error(request, 'Only refunded sales can be deleted.')
        return redirect('/epa_shop/sales/')

    if request.method == 'POST':
        try:
            sale_id = sale.company_sale_id
            sale.delete()
            messages.success(request, f'Sale #{sale_id} deleted successfully!')
            return redirect('/epa_shop/sales/')
        except Exception as e:
            messages.error(request, f'Error deleting sale: {str(e)}')
            return redirect('/epa_shop/sales/')

    context = {
        'sale': sale,
        'page_title': 'Delete Sale',
        'page_subtitle': f'Confirm deletion of sale #{sale.company_sale_id}',
    }
    return render(request, 'epa_shop/sale_delete_confirm.html', context)


@login_required
def sale_return_data(request, sale_id):
    """Return a sale's items (with already-returned quantities) for the Return modal."""
    company, _ = get_active_company(request)
    if not company:
        return JsonResponse({'success': False, 'error': 'No company assigned.'}, status=400)

    sale = Sale.objects.filter(id=sale_id, company=company).first()
    if not sale:
        return JsonResponse({'success': False, 'error': 'Sale not found.'}, status=404)

    # Build items with returned_qty
    items_out = []
    for item in sale.items.all():
        # Count how much of this item has already been returned
        returned_qty = ReturnItem.objects.filter(sale_item=item).aggregate(
            s=Sum('quantity')
        )['s'] or 0

        items_out.append({
            'id': item.id,
            'item_name': item.item_name,
            'item_sku': item.item_sku,
            'unit_price': float(item.unit_price),
            'quantity': item.quantity,
            'returned_qty': returned_qty,
            'unit_identifier': item.unit.identifier if item.unit else None,
        })

    return JsonResponse({
        'success': True,
        'sale': {
            'id': sale.id,
            'company_sale_id': sale.company_sale_id,
            'customer_name': sale.customer_name,
            'customer_phone': sale.customer_phone,
            'payment_method': sale.payment_method,
            'payment_status': sale.payment_status,
            'net_amount': float(sale.net_amount),
            'sale_date': sale.sale_date.isoformat(),
            'items': items_out,
        },
    })


@login_required
def sale_process_return(request):
    """Process a return against an existing sale."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    company, _ = get_active_company(request)
    if not company:
        return JsonResponse({'error': 'No company assigned'}, status=400)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    sale_id       = data.get('sale_id')
    refund_method = (data.get('refund_method') or 'cash').strip()
    reason        = (data.get('reason') or '').strip()
    items_in      = data.get('items') or []

    if not sale_id:
        return JsonResponse({'error': 'Sale ID is required.'}, status=400)
    if not items_in:
        return JsonResponse({'error': 'No items selected for return.'}, status=400)

    sale = Sale.objects.filter(id=sale_id, company=company).first()
    if not sale:
        return JsonResponse({'error': 'Sale not found.'}, status=404)

    try:
        with transaction.atomic():
            refund_total = Decimal('0')
            created_returns = []

            for entry in items_in:
                sale_item_id = entry.get('sale_item_id')
                qty          = int(entry.get('quantity') or 0)

                sale_item = SaleItem.objects.filter(id=sale_item_id, sale=sale).first()
                if not sale_item:
                    raise SaleError(f'Sale item {sale_item_id} not found on this sale.')
                if qty <= 0:
                    raise SaleError('Return quantity must be greater than 0.')

                already_returned = ReturnItem.objects.filter(
                    sale_item=sale_item
                ).aggregate(s=Sum('quantity'))['s'] or 0
                remaining = sale_item.quantity - already_returned

                if qty > remaining:
                    raise SaleError(
                        f'Cannot return {qty} of "{sale_item.item_name}" — '
                        f'only {remaining} remaining.'
                    )

                # Create ReturnItem
                r = ReturnItem.objects.create(
                    sale=sale,
                    sale_item=sale_item,
                    quantity=qty,
                    unit_price=sale_item.unit_price,
                    refund_method=refund_method,
                    reason=reason,
                    processed_by=request.user,
                )
                created_returns.append(r)

                # Unit goes back to available (only if fully returned AND it's a tracked unit)
                if sale_item.unit and (already_returned + qty >= sale_item.quantity):
                    unit = sale_item.unit
                    unit.status = 'available'
                    unit.owner_name = ''
                    unit.owner_phone = ''
                    unit.sold_date = None
                    unit.save()

                # Restock
                product = sale_item.item  # GFK: the actual Phone/Electronic/Accessory
                if product:
                    previous_qty = product.quantity_in_stock
                    product.quantity_in_stock += qty
                    product.save()

                    record_stock_movement(
                        product=product,
                        movement_type='return',
                        quantity=qty,
                        previous_quantity=previous_qty,
                        new_quantity=product.quantity_in_stock,
                        branch=sale.branch,
                        unit=sale_item.unit,
                        reference_id=f"RETURN-{r.id}",
                        reference_model='ReturnItem',
                        notes=f'Return for Sale #{sale.company_sale_id} — {reason or "no reason"}',
                        performed_by=request.user,
                    )

                refund_total += sale_item.unit_price * qty

            # If ALL items are now fully returned, mark the sale refunded
            all_fully_returned = True
            for item in sale.items.all():
                ret = ReturnItem.objects.filter(sale_item=item).aggregate(s=Sum('quantity'))['s'] or 0
                if ret < item.quantity:
                    all_fully_returned = False
                    break

            if all_fully_returned:
                sale.payment_status = 'refunded'
                sale.save()

            return JsonResponse({
                'success': True,
                'refund_total': float(refund_total),
                'refund_method': refund_method,
                'sale_fully_returned': all_fully_returned,
                'return_receipt_url': f'/epa_shop/sale/return-receipt/{created_returns[0].id}/',
            })

    except SaleError as e:
        return JsonResponse({'error': e.message}, status=e.status)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'error': str(e)}, status=500)