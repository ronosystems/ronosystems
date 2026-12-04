# apps/epa_shop/orders_views.py
"""
Orders module — submit a multi-item order with "Pay Now" or "Pay Later".
"""

import json
from decimal import Decimal, ROUND_HALF_UP

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Sum, Q
from django.http import JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.companies.models import Branch
from apps.companies.support_utils import get_active_company
from apps.mpesa.models import MpesaTransaction

from .models import (
    Phone,
    Electronic,
    Accessory,
    Unit,
    Sale,
    SaleItem,
    Customer,
    Owner,
    BranchStock,
)
from .sale_views import (
    SaleError,
    calculate_tax,
    _snapshot_cogs,
    _resolve_product,
    _content_type_for,
    _lookup_customer,
    _lookup_owner,
    _customer_kwargs,
    _owner_kwargs,
    _pick_field,
    _model_fields,
    is_admin_or_manager,
    get_user_branch,
)
from .utils import record_stock_movement


# ============================================
# CONSTANTS
# ============================================

PAID_METHODS = {
    'cash',
    'm-pesa',
    'mpesa',
    'card',
    'bank_transfer',
}

ALLOWED_PAYMENT_MODES = {'now', 'later'}


# ============================================
# SESSION-BACKED ORDER DRAFT
# ============================================

def _draft_key(company_id):
    return f'epa_shop_order_drafts_{company_id}'


def _get_drafts(request, company_id):
    return request.session.get(_draft_key(company_id), [])


def _save_drafts(request, company_id, drafts):
    request.session[_draft_key(company_id)] = drafts
    request.session.modified = True


# ============================================
# ORDER CREATE PAGE
# ============================================

@login_required
def order_create(request):
    """
    Render the "Create Order" page.
    """
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    branches = Branch.objects.filter(company=company, is_active=True).order_by('name')

    # Cashiers can only use their own branch
    if not is_admin_or_manager(request.user) and request.user.branch:
        branches = branches.filter(id=request.user.branch.id)

    context = {
        'company': company,
        'branches': branches,
        'is_viewing_company': is_viewing_company,
        'drafts': _get_drafts(request, company.id),
        'page_title': 'Create Order',
        'page_subtitle': 'Submit a multi-item order',
    }
    return render(request, 'epa_shop/orders/create.html', context)


# ============================================
# ORDER SEARCH — product autocomplete (FIXED FOR CASHIERS)
# ============================================

@login_required
def order_search_products(request):
    """
    Autocomplete for the order builder.
    
    Returns BOTH tracked units (Phone/Electronic) AND accessories.
    Cashiers see only units and accessories in their branch.
    """
    company, is_viewing_company = get_active_company(request)
    if not company:
        return JsonResponse({'error': 'No company assigned'}, status=400)

    query = (request.GET.get('q') or '').strip()
    if len(query) < 1:
        return JsonResponse({'results': []})

    results = []

    # ---- Determine branch filter for cashiers ----
    user_branch = None
    if not is_admin_or_manager(request.user) and request.user.branch:
        user_branch = request.user.branch

    # ---- Tracked units (Phone + Electronic) ----
    unit_q = (
        Q(identifier__icontains=query)
        | Q(phone__name__icontains=query)
        | Q(phone__brand__icontains=query)
        | Q(phone__model__icontains=query)
        | Q(phone__product_code__icontains=query)
        | Q(electronic__name__icontains=query)
        | Q(electronic__brand__icontains=query)
        | Q(electronic__model_number__icontains=query)
        | Q(electronic__product_code__icontains=query)
    )

    units = (
        Unit.objects
        .filter(unit_q, status='available')
        .filter(Q(phone__company=company) | Q(electronic__company=company))
        .select_related('phone', 'electronic', 'branch')
    )

    # Cashier branch guard — include units in their branch OR unassigned units
    if user_branch:
        units = units.filter(
            Q(branch=user_branch) | Q(branch__isnull=True)
        )

    units = units[:20]

    for unit in units:
        if unit.phone:
            product = unit.phone
            category = 'Phone'
            name = f"{product.brand} {product.name}"
            sku = product.product_code
            price = float(product.selling_price or 0)
            spec = f"{product.ram} RAM, {product.storage_capacity} Storage"
        elif unit.electronic:
            product = unit.electronic
            category = 'Electronic'
            name = f"{product.brand} {product.name}"
            sku = product.product_code
            price = float(product.selling_price or 0)
            spec = f"{product.ram} RAM, {product.storage} Storage"
        else:
            continue

        results.append({
            'kind': 'unit',
            'unit_id': unit.id,
            'unit_identifier': unit.identifier,
            'product_code': sku,
            'category': category,
            'name': name,
            'spec': spec,
            'price': price,
            'branch_name': unit.branch.name if unit.branch else '',
            'display': f"{unit.identifier} — {name}",
        })

    # ---- Accessories ----
    accessory_q = (
        Q(name__icontains=query)
        | Q(brand__icontains=query)
        | Q(model__icontains=query)
        | Q(product_code__icontains=query)
    )
    accessories = (
        Accessory.objects
        .filter(accessory_q, company=company)
        .filter(total_quantity_in_stock__gt=0)[:20]
    )

    for acc in accessories:
        # If cashier, only include accessories with stock in their branch
        if user_branch:
            stock_obj = acc.stock_at(user_branch)
            if not stock_obj or stock_obj.quantity_in_stock <= 0:
                continue

        results.append({
            'kind': 'accessory',
            'product_code': acc.product_code,
            'category': 'Accessory',
            'name': f"{acc.brand} {acc.name}" if acc.brand else acc.name,
            'spec': acc.model or '',
            'price': float(acc.selling_price or 0),
            'stock': acc.total_quantity_in_stock,
            'display': f"{acc.name} — stock {acc.total_quantity_in_stock}",
        })

    return JsonResponse({'results': results})


# ============================================
# QUICK "LOOK UP BY CODE" — one-shot (FIXED FOR CASHIERS)
# ============================================

@login_required
def order_lookup_by_code(request):
    """
    Fast path used when the operator scans a product barcode.
    Returns the same shape as order_search_products, one item.
    """
    company, _ = get_active_company(request)
    if not company:
        return JsonResponse({'error': 'No company assigned'}, status=400)

    code = (request.GET.get('code') or '').strip()
    if not code:
        return JsonResponse({'error': 'No code provided.'}, status=400)

    user_branch = None
    if not is_admin_or_manager(request.user) and request.user.branch:
        user_branch = request.user.branch

    # Try tracked unit first
    unit = (
        Unit.objects
        .filter(identifier=code, status='available')
        .filter(Q(phone__company=company) | Q(electronic__company=company))
        .select_related('phone', 'electronic', 'branch')
        .first()
    )
    if unit:
        # Cashier branch check
        if user_branch and unit.branch and unit.branch != user_branch:
            return JsonResponse({
                'success': False,
                'error': 'This unit belongs to a different branch.'
            }, status=403)

        if unit.phone:
            product = unit.phone
            category = 'Phone'
            name = f"{product.brand} {product.name}"
            price = float(product.selling_price or 0)
        elif unit.electronic:
            product = unit.electronic
            category = 'Electronic'
            name = f"{product.brand} {product.name}"
            price = float(product.selling_price or 0)
        else:
            return JsonResponse({'error': 'Invalid product attached to unit.'}, status=400)

        return JsonResponse({
            'success': True,
            'kind': 'unit',
            'unit_id': unit.id,
            'unit_identifier': unit.identifier,
            'product_code': product.product_code,
            'category': category,
            'name': name,
            'price': price,
            'branch_name': unit.branch.name if unit.branch else '',
        })

    # Try accessory by product_code or barcode
    acc = (
        Accessory.objects
        .filter(company=company)
        .filter(Q(product_code=code) | Q(barcode=code))
        .first()
    )
    if acc:
        # Cashier branch check
        if user_branch:
            stock_obj = acc.stock_at(user_branch)
            if not stock_obj or stock_obj.quantity_in_stock <= 0:
                return JsonResponse({
                    'success': False,
                    'error': 'This accessory is out of stock in your branch.'
                }, status=403)

        return JsonResponse({
            'success': True,
            'kind': 'accessory',
            'product_code': acc.product_code,
            'category': 'Accessory',
            'name': f"{acc.brand} {acc.name}" if acc.brand else acc.name,
            'price': float(acc.selling_price or 0),
            'stock': acc.total_quantity_in_stock,
        })

    return JsonResponse(
        {'success': False, 'error': f'No product or unit found for "{code}".'},
        status=404,
    )


# ============================================
# ORDER PROCESS — Pay Now / Pay Later (UNCHANGED)
# ============================================

@login_required
@require_POST
def order_process(request):
    """Submit a multi-item order."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    company, is_viewing_company = get_active_company(request)
    if not company:
        if request.user.role == 'super_admin':
            return JsonResponse(
                {'error': 'Please select a company in support mode'}, status=400
            )
        return JsonResponse({'error': 'No company assigned'}, status=400)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON data'}, status=400)

    branch_id        = data.get('branch_id')
    customer_name    = (data.get('customer_name') or 'Walk-in Customer').strip()
    customer_phone   = (data.get('customer_phone') or '').strip()
    customer_email   = (data.get('customer_email') or '').strip()
    items            = data.get('items', []) or []
    payment_mode     = (data.get('payment_mode') or 'now').strip().lower()
    payment_method   = (data.get('payment_method') or 'cash').strip().lower()
    payment_reference = (data.get('payment_reference') or '').strip() or None
    notes            = (data.get('notes') or '').strip()

    if not branch_id:
        return JsonResponse({'error': 'Branch is required'}, status=400)
    if not items:
        return JsonResponse({'error': 'No items in order'}, status=400)
    if payment_mode not in ALLOWED_PAYMENT_MODES:
        return JsonResponse(
            {'error': 'payment_mode must be "now" or "later"'}, status=400
        )

    branch = Branch.objects.filter(id=branch_id, company=company).first()
    if not branch:
        return JsonResponse({'error': 'Branch not found'}, status=404)

    # Cashier branch guard
    if (
        not is_admin_or_manager(request.user)
        and request.user.branch
        and branch.id != request.user.branch.id
    ):
        return JsonResponse(
            {'error': 'You can only create orders for your branch.'}, status=403
        )

    if payment_mode == 'now':
        if payment_method not in PAID_METHODS:
            return JsonResponse(
                {'error': 'Invalid payment method for "Pay Now".'}, status=400
            )
        payment_status = 'paid'
    else:
        payment_status = 'pending'
        payment_method = payment_method or 'cash'

    try:
        with transaction.atomic():
            # PHASE 1 — validate lines
            subtotal = Decimal('0')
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

                product, category_type, sku = _resolve_product(company, product_code)
                if not product:
                    raise SaleError(
                        f'Product with code "{product_code}" not found.',
                        status=404,
                    )

                unit = None

                if category_type in ('Phone', 'Electronic'):
                    if unit_identifier:
                        filter_kwargs = {
                            'identifier': unit_identifier,
                            'status': 'available',
                        }
                        if category_type == 'Phone':
                            filter_kwargs['phone'] = product
                        else:
                            filter_kwargs['electronic'] = product

                        unit = Unit.objects.filter(**filter_kwargs).first()
                        if not unit:
                            raise SaleError(
                                f'{"IMEI" if category_type == "Phone" else "Serial"} '
                                f'"{unit_identifier}" is not available.'
                            )

                    available = product.units.filter(status='available').count()
                    if available < quantity:
                        raise SaleError(
                            f'Insufficient stock for "{product.name}". '
                            f'Available: {available}'
                        )
                else:
                    if product.total_quantity_in_stock < quantity:
                        raise SaleError(
                            f'Insufficient stock for "{product.name}". '
                            f'Available: {product.total_quantity_in_stock}'
                        )

                line_total = (price * Decimal(quantity)).quantize(Decimal('0.01'))
                subtotal += line_total

                sale_items_data.append({
                    'product':         product,
                    'product_code':    product_code,
                    'product_name':    product.name,
                    'sku':             sku,
                    'category_type':   category_type,
                    'quantity':        quantity,
                    'unit_price':      price,
                    'total_price':     line_total,
                    'unit':            unit,
                    'unit_identifier': unit_identifier,
                })

            # PHASE 2 — write
            tax_amount, net_amount = calculate_tax(company, subtotal)

            customer = None
            if customer_phone:
                customer = _lookup_customer(company, customer_phone)
                if not customer:
                    c_kwargs = _customer_kwargs(
                        customer_name, customer_phone, customer_email,
                        '', '', '',
                    )
                    c_kwargs['company'] = company
                    if 'branch' in _model_fields(Customer):
                        c_kwargs['branch'] = branch
                    customer = Customer.objects.create(**c_kwargs)

            sale = Sale.objects.create(
                company=company,
                branch=branch,
                customer=customer,
                customer_name=customer_name,
                customer_phone=customer_phone,
                customer_email=customer_email,
                total_amount=subtotal,
                discount=Decimal('0'),
                tax=tax_amount,
                net_amount=net_amount,
                payment_status=payment_status,
                payment_method=payment_method,
                sold_by=request.user,
                sale_date=timezone.now(),
            )

            if payment_status == 'paid' and payment_method in ('m-pesa', 'mpesa') and payment_reference:
                MpesaTransaction.objects.filter(
                    company=company,
                    mpesa_code__iexact=payment_reference,
                ).update(sale=sale)

            running_cogs = Decimal('0.00')

            for item_data in sale_items_data:
                product  = item_data['product']
                unit     = item_data['unit']
                qty      = item_data['quantity']
                cat_type = item_data['category_type']

                if cat_type in ('Phone', 'Electronic'):
                    previous_quantity = product.units.filter(status='available').count()
                else:
                    previous_quantity = product.total_quantity_in_stock

                if unit is not None:
                    unit.status = 'sold'
                    unit.sold_date = timezone.now()
                    unit.owner_name = customer_name
                    unit.owner_phone = customer_phone
                    unit.save()

                if cat_type in ('Phone', 'Electronic'):
                    product.total_quantity_in_stock = product.units.filter(
                        status='available'
                    ).count()
                else:
                    product.total_quantity_in_stock -= qty
                product.save()

                ct = ContentType.objects.get_for_model(product.__class__)
                branch_stock, _ = BranchStock.objects.get_or_create(
                    company=company,
                    branch=branch,
                    content_type=ct,
                    object_id=product.id,
                    defaults={'quantity_in_stock': 0},
                )
                branch_stock.quantity_in_stock = max(
                    0, branch_stock.quantity_in_stock - qty
                )
                branch_stock.save()

                unit_cost, line_cogs = _snapshot_cogs(
                    product, item_data['unit_price'], qty
                )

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

                record_stock_movement(
                    product=product,
                    movement_type='sale',
                    quantity=-qty,
                    previous_quantity=previous_quantity,
                    new_quantity=product.total_quantity_in_stock,
                    branch=branch,
                    unit=unit,
                    notes=(
                        f"Order ({payment_status}) - {customer_name}"
                        + (f" — {notes}" if notes else "")
                    ),
                    performed_by=request.user,
                )

            sale.cogs_amount = running_cogs
            sale.save(update_fields=['cogs_amount'])

            return JsonResponse({
                'success': True,
                'message': (
                    'Order submitted and paid successfully!'
                    if payment_status == 'paid'
                    else 'Order saved as PENDING — collect payment later.'
                ),
                'sale_id': sale.id,
                'sale_number': sale.company_sale_id,
                'payment_status': payment_status,
                'payment_mode': payment_mode,
                'subtotal': float(subtotal),
                'tax': float(tax_amount),
                'total': float(net_amount),
                'items_count': len(sale_items_data),
                'customer': customer_name,
                'redirect_url': f'/epa_shop/sale/receipt/{sale.id}/',
            })

    except SaleError as e:
        return JsonResponse({'error': e.message}, status=e.status)

    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'error': str(e)}, status=500)


# ============================================
# DRAFTS — save / list / delete
# ============================================

@login_required
@require_POST
def order_save_draft(request):
    company, _ = get_active_company(request)
    if not company:
        return JsonResponse({'error': 'No company assigned'}, status=400)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    drafts = _get_drafts(request, company.id)
    draft = {
        'id': int(timezone.now().timestamp() * 1000),
        'branch_id': data.get('branch_id'),
        'customer_name': (data.get('customer_name') or '').strip(),
        'customer_phone': (data.get('customer_phone') or '').strip(),
        'customer_email': (data.get('customer_email') or '').strip(),
        'payment_mode': (data.get('payment_mode') or 'later').strip(),
        'payment_method': (data.get('payment_method') or 'cash').strip(),
        'items': data.get('items') or [],
        'notes': (data.get('notes') or '').strip(),
        'created_at': timezone.now().isoformat(),
    }
    drafts.append(draft)
    _save_drafts(request, company.id, drafts)

    return JsonResponse({'success': True, 'draft_id': draft['id']})


@login_required
def order_list_drafts(request):
    company, _ = get_active_company(request)
    if not company:
        return JsonResponse({'drafts': []})
    return JsonResponse({'drafts': _get_drafts(request, company.id)})


@login_required
@require_POST
def order_delete_draft(request, draft_id):
    company, _ = get_active_company(request)
    if not company:
        return JsonResponse({'error': 'No company assigned'}, status=400)

    drafts = _get_drafts(request, company.id)
    remaining = [d for d in drafts if int(d.get('id', 0)) != int(draft_id)]
    _save_drafts(request, company.id, remaining)
    return JsonResponse({'success': True})


# ============================================
# ORDER LIST PAGE
# ============================================

@login_required
def order_list(request):
    company, is_viewing_company = get_active_company(request)

    if not company:
        if request.user.role == 'super_admin':
            return redirect('/api/support/select/')
        messages.warning(request, 'You are not assigned to any company.')
        return redirect('/dashboard/')

    is_admin = (
        is_viewing_company
        or request.user.is_company_admin
        or request.user.is_company_manager
        or request.user.is_super_admin
        or request.user.is_superuser
        or request.user.is_staff
    )

    qs = Sale.objects.filter(company=company)

    if not is_admin and request.user.branch:
        qs = qs.filter(branch=request.user.branch)

    status = (request.GET.get('status') or '').strip()
    if status in ('pending', 'paid', 'refunded'):
        qs = qs.filter(payment_status=status)

    branch_id = (request.GET.get('branch') or '').strip()
    if branch_id.isdigit():
        qs = qs.filter(branch_id=int(branch_id))

    date_from = (request.GET.get('from') or '').strip()
    date_to   = (request.GET.get('to') or '').strip()
    if date_from:
        qs = qs.filter(sale_date__date__gte=date_from)
    if date_to:
        qs = qs.filter(sale_date__date__lte=date_to)

    search = (request.GET.get('search') or '').strip()
    if search:
        qs = qs.filter(
            Q(customer_name__icontains=search)
            | Q(customer_phone__icontains=search)
            | Q(company_sale_id__icontains=search)
        )

    qs = qs.order_by('-sale_date')

    stats = {
        'count': qs.count(),
        'total_value': qs.aggregate(s=Sum('net_amount'))['s'] or 0,
        'pending_count': qs.filter(payment_status='pending').count(),
        'pending_value': qs.filter(
            payment_status='pending'
        ).aggregate(s=Sum('net_amount'))['s'] or 0,
        'paid_count': qs.filter(payment_status='paid').count(),
        'paid_value': qs.filter(
            payment_status='paid'
        ).aggregate(s=Sum('net_amount'))['s'] or 0,
    }

    context = {
        'orders': qs,
        'stats': stats,
        'status': status,
        'search_query': search,
        'date_from': date_from,
        'date_to': date_to,
        'branch_id': branch_id,
        'branches': Branch.objects.filter(
            company=company, is_active=True
        ).order_by('name'),
        'is_viewing_company': is_viewing_company,
        'page_title': 'Orders',
        'page_subtitle': 'Submitted orders',
    }
    return render(request, 'epa_shop/orders/list.html', context)